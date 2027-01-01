from __future__ import annotations

import hmac
from typing import Any, Literal

import httpx
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import AppConfig, load_config, load_runtime_env
from .etiquette import list_etiquette_policies
from .fallback import check_inventory_fallback as run_inventory_fallback
from .models import StoreTarget
from .safety import load_safety_policies
from .store import CallStore


def create_mcp_server(
    config: AppConfig | None = None,
    *,
    gateway_url: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> MCPServer:
    """Create and configure the MCPServer exposing Android voice & SMS call tools."""
    cfg = config or load_config()
    base_url = (gateway_url or f"http://{cfg.gateway.host}:{cfg.gateway.port}").rstrip("/")
    headers: dict[str, str] = {}
    if cfg.gateway.auth_token:
        headers["Authorization"] = f"Bearer {cfg.gateway.auth_token}"

    server = MCPServer(
        name="call-agent",
        instructions=(
            "루팅된 Samsung Android (12~14) 전화 통화 및 SMS 에이전트 제어용 MCP 서버입니다. "
            "make_call의 기본 발신 모드는 persona_mode='personal'(특정 상호·개인 이름을 노출하지 않는 일반 AI 비서)입니다. "
            "실제 전화 발신 전에는 반드시 사용자에게 수신 번호·통화 목적·페르소나를 확인하거나 dry_run=True로 먼저 검증하세요. "
            "get_outbound_policy / set_outbound_policy로 발신 안전장치와 허용·차단 목록을 관리하고, "
            "get_call_status / list_recent_calls / get_call_detail로 통화 상태와 요약을 조회하며, "
            "get_inbound_policy / set_inbound_policy로 수신 자동응답 정책을 제어하고, "
            "send_sms / list_sms / get_sms_policy / set_sms_policy로 SMS 발송 및 수신 자동응대 정책을 제어합니다. "
            "발신 전송은 번호에 따라 자동 라우팅됩니다: 국내 표기(010/02/031...) 또는 +82는 Android 브리지(transport='android'), "
            "해외 E.164(+1/+81 등)는 SIP/Twilio(transport='sip'). transport='android'|'sip'로 명시 오버라이드할 수 있으며 "
            "SIP 실발신은 sip.enabled=true, sip.dry_run=false, 안전 allowlist를 모두 만족할 때만 이뤄집니다. "
            "해외/SIP 통화는 dry_run=True로 먼저 계획을 확인하고, 통화 중 DTMF는 send_dtmf, 비공개 지시는 whisper_to_call, "
            "결과 확인은 get_call_result, 다지점 재고 비교는 check_inventory_fallback, 정책 전체 요약은 list_policies를 사용합니다. "
            "cancel_call은 hangup_call의 호환 별칭입니다. 긴급번호·유료·단축번호는 하드 차단되며 자동 재발신은 비활성화되어 있습니다."
        ),
    )

    async def _request(
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        return_error_statuses: set[int] | None = None,
    ) -> dict[str, Any]:
        timeout = None if path == "/calls/fallback" and json_body and not json_body["dry_run"] else 15.0
        if http_client is not None:
            resp = await http_client.request(
                method,
                f"{base_url}{path}",
                json=json_body,
                params=params,
                headers=headers,
                timeout=timeout,
            )
        else:
            async with httpx.AsyncClient(base_url=base_url, headers=headers, timeout=timeout) as client:
                resp = await client.request(method, path, json=json_body, params=params)

        if return_error_statuses and resp.status_code in return_error_statuses:
            try:
                err_json = resp.json()
                if not isinstance(err_json, dict):
                    err_json = {"error": str(err_json)}
            except Exception:
                err_json = {"error": resp.text}
            return {"ok": False, "status_code": resp.status_code, **err_json}

        resp.raise_for_status()
        return resp.json()

    @server.tool()
    async def make_call(
        phone_number: str,
        purpose: str,
        context: str = "",
        max_duration_sec: int = 300,
        persona_mode: Literal["organization", "personal"] = "personal",
        caller_identity: str = "",
        dry_run: bool = False,
        transport: Literal["auto", "android", "sip"] = "auto",
        language: str | None = None,
        target_name: str = "",
        ivr_mode: Literal["auto", "guided", "preset"] = "auto",
        preset_digits: list[str] | None = None,
        whisper_instruction: str = "",
    ) -> dict[str, Any]:
        """Place an outbound phone call via Android bridge (KR) or SIP (intl), or preview with dry_run=True."""
        body: dict[str, Any] = {
            "phone_number": phone_number,
            "purpose": purpose,
            "context": context,
            "max_duration_sec": max_duration_sec,
            "persona_mode": persona_mode,
            "caller_identity": caller_identity,
            "dry_run": dry_run,
            "transport": transport,
            "target_name": target_name,
            "ivr_mode": ivr_mode,
            "whisper_instruction": whisper_instruction,
        }
        if language is not None:
            body["language"] = language
        if preset_digits is not None:
            body["preset_digits"] = preset_digits
        return await _request(
            "POST",
            "/calls/outbound",
            json_body=body,
            return_error_statuses={400, 403, 409, 429},
        )

    @server.tool()
    async def get_call_status(call_id: str | None = None) -> dict[str, Any]:
        """Return current active call status, or the details of a specific call_id."""
        params = {"call_id": call_id} if call_id else None
        try:
            return await _request("GET", "/calls/status", params=params)
        except httpx.HTTPError:
            if not call_id:
                raise
            store = CallStore(cfg.gateway.db_path)
            await store.initialize()
            try:
                rec = await store.get_call_detail(call_id)
                if rec is None:
                    return {"error": "call not found", "call_id": call_id}
                return {"call": rec.model_dump()}
            finally:
                await store.close()

    @server.tool()
    async def hangup_call(call_id: str | None = None) -> dict[str, Any]:
        """Hang up the currently active or dialing phone call."""
        payload = {"call_id": call_id} if call_id else {}
        return await _request("POST", "/calls/hangup", json_body=payload, return_error_statuses={400, 409})

    @server.tool()
    async def list_recent_calls(limit: int = 10) -> dict[str, Any]:
        """List recent inbound and outbound calls with summaries."""
        try:
            return await _request("GET", "/calls/recent", params={"limit": limit})
        except httpx.HTTPError:
            store = CallStore(cfg.gateway.db_path)
            await store.initialize()
            try:
                records = await store.list_recent_calls(limit=limit)
                return {"calls": [r.model_dump() for r in records]}
            finally:
                await store.close()

    @server.tool()
    async def get_call_detail(call_id: str) -> dict[str, Any]:
        """Get full summary and transcript turns for a call_id."""
        try:
            return await _request("GET", f"/calls/{call_id}")
        except httpx.HTTPError:
            store = CallStore(cfg.gateway.db_path)
            await store.initialize()
            try:
                rec = await store.get_call_detail(call_id)
                if rec is None:
                    return {"error": "call not found", "call_id": call_id}
                return rec.model_dump()
            finally:
                await store.close()

    @server.tool()
    async def get_inbound_policy() -> dict[str, Any]:
        """Inspect current inbound auto-answer mode, allowlist, blocklist, and timers."""
        try:
            return await _request("GET", "/policy/inbound")
        except httpx.HTTPError:
            return cfg.inbound.model_dump()

    @server.tool()
    async def set_inbound_policy(
        mode: str,
        allowlist: list[str] | None = None,
        ring_delay_sec: int | None = None,
    ) -> dict[str, Any]:
        """Update live inbound auto-answer policy (disabled | whitelist | non_contacts | all)."""
        body: dict[str, Any] = {"mode": mode}
        if allowlist is not None:
            body["allowlist"] = allowlist
        if ring_delay_sec is not None:
            body["ring_delay_sec"] = ring_delay_sec
        return await _request("PUT", "/policy/inbound", json_body=body)

    @server.tool()
    async def get_outbound_policy() -> dict[str, Any]:
        """Inspect current outbound call safety policy, allowlist, blocklist, rate limits, and SIP section."""
        try:
            return await _request("GET", "/policy/outbound")
        except httpx.HTTPError:
            payload = cfg.outbound.model_dump()
            payload["sip"] = cfg.sip.model_dump()
            return payload

    @server.tool()
    async def set_outbound_policy(
        mode: str | None = None,
        allowlist: list[str] | None = None,
        blocklist: list[str] | None = None,
        max_calls_per_hour: int | None = None,
        max_call_duration_sec: int | None = None,
        default_persona_mode: str | None = None,
        transport_default: Literal["auto", "android", "sip"] | None = None,
        sip_enabled: bool | None = None,
        sip_dry_run: bool | None = None,
        sip_allowlist: list[str] | None = None,
        sip_allow_countries: list[str] | None = None,
        sip_max_calls_per_hour: int | None = None,
        sip_max_call_duration_sec: int | None = None,
        sip_ringing_timeout_sec: int | None = None,
        sip: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update live outbound call policy, including the SIP section (emergency/paid/shortcode blocks remain enforced)."""
        body: dict[str, Any] = {}
        updates = {
            "mode": mode,
            "allowlist": allowlist,
            "blocklist": blocklist,
            "max_calls_per_hour": max_calls_per_hour,
            "max_call_duration_sec": max_call_duration_sec,
            "default_persona_mode": default_persona_mode,
            "transport_default": transport_default,
        }
        for key, val in updates.items():
            if val is not None:
                body[key] = val
        sip_body: dict[str, Any] = dict(sip) if isinstance(sip, dict) else {}
        sip_fields = {
            "enabled": sip_enabled,
            "dry_run": sip_dry_run,
            "allowlist": sip_allowlist,
            "allow_countries": sip_allow_countries,
            "max_calls_per_hour": sip_max_calls_per_hour,
            "max_duration_sec": sip_max_call_duration_sec,
            "ringing_timeout_sec": sip_ringing_timeout_sec,
        }
        for key, val in sip_fields.items():
            if val is not None:
                sip_body[key] = val
        if sip_body:
            body["sip"] = sip_body
        return await _request("PUT", "/policy/outbound", json_body=body)

    @server.tool()
    async def send_sms(phone_number: str, text: str) -> dict[str, Any]:
        """Send an SMS/LMS message to phone_number via the Android bridge."""
        return await _request(
            "POST",
            "/sms/send",
            json_body={"phone_number": phone_number, "text": text},
        )

    @server.tool()
    async def list_sms(
        limit: int = 20,
        phone_number: str | None = None,
        direction: str | None = None,
    ) -> dict[str, Any]:
        """List stored inbound and outbound SMS messages."""
        params: dict[str, Any] = {"limit": limit}
        if phone_number:
            params["remote_number"] = phone_number
        if direction:
            params["direction"] = direction
        try:
            return await _request("GET", "/sms/messages", params=params)
        except httpx.HTTPError:
            store = CallStore(cfg.gateway.db_path)
            await store.initialize()
            try:
                dir_filter = direction if direction in ("inbound", "outbound") else None
                records = await store.list_sms_messages(
                    limit=limit,
                    remote_number=phone_number,
                    direction=dir_filter,  # type: ignore[arg-type]
                )
                return {"messages": [r.model_dump() for r in records]}
            finally:
                await store.close()

    @server.tool()
    async def get_sms_policy() -> dict[str, Any]:
        """Inspect current SMS send and inbound auto-reply policy."""
        try:
            return await _request("GET", "/sms/policy")
        except httpx.HTTPError:
            return cfg.sms.model_dump()

    @server.tool()
    async def set_sms_policy(
        enabled: bool | None = None,
        inbound_reply_mode: str | None = None,
        allowlist: list[str] | None = None,
        blocklist: list[str] | None = None,
        ignore_shortcodes: bool | None = None,
        max_outbound_per_hour: int | None = None,
        max_replies_per_sender_per_hour: int | None = None,
        allow_agent_tool_send: bool | None = None,
        max_agent_sms_per_call: int | None = None,
        reply_llm_model: str | None = None,
    ) -> dict[str, Any]:
        """Update live SMS send and inbound auto-reply policy."""
        body: dict[str, Any] = {}
        updates = {
            "enabled": enabled,
            "inbound_reply_mode": inbound_reply_mode,
            "allowlist": allowlist,
            "blocklist": blocklist,
            "ignore_shortcodes": ignore_shortcodes,
            "max_outbound_per_hour": max_outbound_per_hour,
            "max_replies_per_sender_per_hour": max_replies_per_sender_per_hour,
            "allow_agent_tool_send": allow_agent_tool_send,
            "max_agent_sms_per_call": max_agent_sms_per_call,
            "reply_llm_model": reply_llm_model,
        }
        for key, val in updates.items():
            if val is not None:
                body[key] = val
        return await _request("POST", "/sms/policy", json_body=body)

    @server.tool()
    async def send_dtmf(call_id: str, digit: str, reason: str = "manual") -> dict[str, Any]:
        """Send an RFC 4733 DTMF tone during an active SIP call (IVR menu navigation)."""
        return await _request(
            "POST",
            f"/calls/{call_id}/dtmf",
            json_body={"digit": digit, "reason": reason},
            return_error_statuses={400, 404, 409},
        )

    @server.tool()
    async def whisper_to_call(call_id: str, instruction: str) -> dict[str, Any]:
        """Inject a private operator instruction for the next agent turn (never read verbatim)."""
        return await _request(
            "POST",
            f"/calls/{call_id}/whisper",
            json_body={"instruction": instruction},
            return_error_statuses={400, 404, 409},
        )

    @server.tool()
    async def get_call_result(call_id: str) -> dict[str, Any]:
        """Get structured call result: result_status, evidence_quote, ivr_path, sip_status, etiquette_verified."""
        try:
            return await _request("GET", f"/calls/{call_id}/result")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return {"error": "call not found", "call_id": call_id}
            raise
        except httpx.HTTPError:
            store = CallStore(cfg.gateway.db_path)
            await store.initialize()
            try:
                result = await store.get_call_result(call_id)
                if result is None:
                    return {"error": "call not found", "call_id": call_id}
                return result
            finally:
                await store.close()

    @server.tool()
    async def check_inventory_fallback(
        targets: list[dict[str, Any]],
        item: str,
        caller_lang: str = "ko-KR",
        transport: Literal["auto", "android", "sip"] = "auto",
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """Sequentially compare candidate stores until one confirms stock; uncertain never promotes to confirmed."""
        try:
            return await _request(
                "POST",
                "/calls/fallback",
                json_body={
                    "targets": targets,
                    "item": item,
                    "caller_lang": caller_lang,
                    "transport": transport,
                    "dry_run": dry_run,
                },
                return_error_statuses={400, 409},
            )
        except httpx.HTTPError:
            if not dry_run:
                return {"ok": False, "error": "gateway_unavailable", "status": "unknown"}
            parsed_targets = [StoreTarget.model_validate(t) for t in targets]
            result = run_inventory_fallback(
                parsed_targets,
                item,
                caller_lang=caller_lang,
                dry_run=dry_run,
            )
            return result.model_dump()

    @server.tool()
    async def list_policies() -> dict[str, Any]:
        """Inspect all policies: inbound/outbound(+sip)/sms, safety country packs, etiquette packs, SIP readiness."""
        try:
            return await _request("GET", "/policies")
        except httpx.HTTPError:
            safety_policies = load_safety_policies()
            countries = safety_policies.get("countries", {})
            return {
                "inbound": cfg.inbound.model_dump(),
                "outbound": {**cfg.outbound.model_dump(), "sip": cfg.sip.model_dump()},
                "sms": cfg.sms.model_dump(),
                "safety": {
                    "global_emergency_numbers": safety_policies.get("global_emergency_numbers", []),
                    "global_blocked_prefixes": safety_policies.get("global_blocked_prefixes", []),
                    "countries": {
                        code: {
                            "label": data.get("label", code),
                            "dial_code": data.get("dial_code", ""),
                            "blocked_prefixes": data.get("blocked_prefixes", []),
                            "max_short_code_len": data.get("max_short_code_len", 5),
                        }
                        for code, data in countries.items()
                    },
                    "auto_redial_allowed": safety_policies.get("auto_redial_allowed", False),
                },
                "personas": ["personal", "organization"],
                "etiquette": list_etiquette_policies(),
            }

    @server.tool()
    async def cancel_call(call_id: str | None = None) -> dict[str, Any]:
        """Cancel/hang up the active or dialing call (compatibility alias of hangup_call)."""
        payload = {"call_id": call_id} if call_id else {}
        return await _request("POST", "/calls/hangup", json_body=payload, return_error_statuses={400, 409})

    return server


class BearerAuthASGIMiddleware:
    """ASGI bearer-token authentication wrapper allowing unauthenticated /healthz checks."""

    def __init__(self, app: ASGIApp, *, auth_token: str) -> None:
        self.app = app
        self.auth_token = auth_token
        self.health_path = "/healthz"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if scope.get("method") == "GET" and scope.get("path") == self.health_path:
            resp = JSONResponse({"status": "ok"})
            await resp(scope, receive, send)
            return

        if self.auth_token:
            headers = Headers(scope=scope)
            auth_header = headers.get("authorization", "")
            prefix = "Bearer "
            if not auth_header.startswith(prefix) or not hmac.compare_digest(
                auth_header[len(prefix) :],
                self.auth_token,
            ):
                resp = JSONResponse(
                    {"error": "unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await resp(scope, receive, send)
                return

        await self.app(scope, receive, send)


def create_mcp_http_app(
    config: AppConfig | None = None,
    *,
    gateway_url: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    host: str | None = None,
    path: str | None = None,
    auth_token: str | None = None,
    allowed_hosts: list[str] | None = None,
) -> BearerAuthASGIMiddleware:
    """Create the Streamable HTTP ASGI app protected by Bearer auth and DNS rebinding checks."""
    cfg = config or load_config()
    eff_host = host or cfg.mcp.host
    eff_path = path or cfg.mcp.path
    eff_token = auth_token if auth_token is not None else cfg.mcp.auth_token
    eff_allowed_hosts = allowed_hosts if allowed_hosts is not None else list(cfg.mcp.allowed_hosts)

    if eff_host not in ("127.0.0.1", "localhost", "::1") and not eff_token:
        raise ValueError("MCP auth_token must be configured when binding to a non-loopback host")

    server = create_mcp_server(cfg, gateway_url=gateway_url, http_client=http_client)
    starlette_app = server.streamable_http_app(
        streamable_http_path=eff_path,
        json_response=cfg.mcp.json_response,
        stateless_http=cfg.mcp.stateless_http,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=eff_allowed_hosts,
        ),
        host=eff_host,
    )
    return BearerAuthASGIMiddleware(starlette_app, auth_token=eff_token)


mcp = create_mcp_server()


def run_mcp_server(config: AppConfig | None = None) -> None:
    load_runtime_env()
    server = create_mcp_server(config) if config is not None else mcp
    server.run(transport="stdio")


def run_mcp_http_server(
    config: AppConfig | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
    path: str | None = None,
) -> None:
    load_runtime_env()
    cfg = config or load_config()
    eff_host = host or cfg.mcp.host
    eff_port = port if port is not None else cfg.mcp.port
    app = create_mcp_http_app(cfg, host=eff_host, path=path)
    uvicorn.run(app, host=eff_host, port=eff_port, log_level="info")


if __name__ == "__main__":
    run_mcp_server()
