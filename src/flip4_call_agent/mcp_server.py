from __future__ import annotations

from typing import Any

import httpx
from mcp.server.mcpserver import MCPServer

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
            "make_call로 발신하고, get_call_status / list_recent_calls / get_call_detail로 통화 상태와 요약을 조회하며, "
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
            resp.raise_for_status()
            return resp.json()
        async with httpx.AsyncClient(base_url=base_url, headers=headers, timeout=15.0) as client:
            resp = await client.request(method, path, json=json_body, params=params)
            resp.raise_for_status()
            return resp.json()

    @server.tool()
    async def make_call(
        phone_number: str,
        purpose: str,
        context: str = "",
        max_duration_sec: int = 300,
    ) -> dict[str, Any]:
        """Place an outbound phone call via the Android bridge and dispatch the AI voice agent."""
        return await _request(
            "POST",
            "/calls/outbound",
            json_body={
                "phone_number": phone_number,
                "purpose": purpose,
                "context": context,
                "max_duration_sec": max_duration_sec,
            },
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


mcp = create_mcp_server()


def run_mcp_server(config: AppConfig | None = None) -> None:
    load_runtime_env()
    server = create_mcp_server(config) if config is not None else mcp
    server.run(transport="stdio")


if __name__ == "__main__":
    run_mcp_server()
