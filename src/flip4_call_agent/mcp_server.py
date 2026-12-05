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
        name="flip4-call-agent",
        instructions=(
            "루팅된 Samsung Android (12~14) 전화 통화 및 SMS 에이전트 제어용 MCP 서버입니다. "
            "make_call의 기본 발신 모드는 persona_mode='personal'(특정 상호·개인 이름을 노출하지 않는 일반 AI 비서)입니다. "
            "실제 전화 발신 전에는 반드시 사용자에게 수신 번호·통화 목적·페르소나를 확인하거나 dry_run=True로 먼저 검증하세요. "
            "get_outbound_policy / set_outbound_policy로 발신 안전장치와 허용·차단 목록을 관리하고, "
            "get_call_status / list_recent_calls / get_call_detail로 통화 상태와 요약을 조회하며, "
            "get_inbound_policy / set_inbound_policy로 수신 자동응답 정책을 제어하고, "
            "send_sms / list_sms / get_sms_policy / set_sms_policy로 SMS 발송 및 수신 자동응대 정책을 제어합니다."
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
        if http_client is not None:
            resp = await http_client.request(
                method,
                f"{base_url}{path}",
                json=json_body,
                params=params,
                headers=headers,
                timeout=15.0,
            )
        else:
            async with httpx.AsyncClient(base_url=base_url, headers=headers, timeout=15.0) as client:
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
    ) -> dict[str, Any]:
        """Place an outbound phone call via the Android bridge (or preview with dry_run=True)."""
        return await _request(
            "POST",
            "/calls/outbound",
            json_body={
                "phone_number": phone_number,
                "purpose": purpose,
                "context": context,
                "max_duration_sec": max_duration_sec,
                "persona_mode": persona_mode,
                "caller_identity": caller_identity,
                "dry_run": dry_run,
            },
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
        return await _request("POST", "/calls/hangup", json_body=payload)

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
        """Inspect current outbound call safety policy, allowlist, blocklist, and rate limits."""
        try:
            return await _request("GET", "/policy/outbound")
        except httpx.HTTPError:
            return cfg.outbound.model_dump()

    @server.tool()
    async def set_outbound_policy(
        mode: str | None = None,
        allowlist: list[str] | None = None,
        blocklist: list[str] | None = None,
        max_calls_per_hour: int | None = None,
        max_call_duration_sec: int | None = None,
        default_persona_mode: str | None = None,
    ) -> dict[str, Any]:
        """Update live outbound call policy (emergency/paid/shortcode blocks remain enforced)."""
        body: dict[str, Any] = {}
        updates = {
            "mode": mode,
            "allowlist": allowlist,
            "blocklist": blocklist,
            "max_calls_per_hour": max_calls_per_hour,
            "max_call_duration_sec": max_call_duration_sec,
            "default_persona_mode": default_persona_mode,
        }
        for key, val in updates.items():
            if val is not None:
                body[key] = val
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
