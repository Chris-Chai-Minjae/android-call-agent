import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from call_agent.cli import build_parser
from call_agent.config import AppConfig, GatewayConfig, InboundConfig, McpConfig, OutboundConfig
from call_agent.livekit_gateway import CallGateway, LiveKitConnector, LiveKitSession
from call_agent.mcp_server import create_mcp_http_app, create_mcp_server
from call_agent.phone_client import MockPhoneTransport
from call_agent.store import CallStore, TranscriptTurn


class _FakeSession(LiveKitSession):
    async def connect(
        self,
        *,
        on_uplink_pcm,
        on_end_call,
        on_flush_uplink,
        on_send_sms=None,
    ) -> None:
        return None

    async def send_downlink_pcm(self, pcm_mono_16k: bytes) -> None:
        return None

    async def close(self) -> None:
        return None


class _FakeConnector(LiveKitConnector):
    async def create_session(self, *, room_name: str, metadata: dict[str, Any], agent_name: str) -> LiveKitSession:
        return _FakeSession()


async def test_mcp_server_all_19_tools_and_end_to_end(tmp_path: Path):
    db_path = tmp_path / "mcp_calls.db"
    cfg = AppConfig(
        inbound=InboundConfig(mode="disabled"),
        gateway=GatewayConfig(host="127.0.0.1", port=0, db_path=str(db_path)),
    )
    phone = MockPhoneTransport()
    connector = _FakeConnector()
    store = CallStore(db_path)
    gateway = CallGateway(cfg, phone, connector, store)

    await gateway.start(start_http_api=True)
    try:
        assert gateway.bound_port is not None
        gateway_url = f"http://127.0.0.1:{gateway.bound_port}"
        mcp = create_mcp_server(cfg, gateway_url=gateway_url)

        tools = await mcp.list_tools()
        tool_names = {t.name for t in tools}
        expected_tools = {
            "make_call",
            "get_call_status",
            "hangup_call",
            "list_recent_calls",
            "get_call_detail",
            "get_inbound_policy",
            "set_inbound_policy",
            "get_outbound_policy",
            "set_outbound_policy",
            "send_sms",
            "list_sms",
            "get_sms_policy",
            "set_sms_policy",
            "send_dtmf", "whisper_to_call", "get_call_result",
            "check_inventory_fallback", "list_policies", "cancel_call",
        }
        assert expected_tools == tool_names

        def _extract_json(result) -> dict:
            if getattr(result, "structured_content", None) is not None:
                return result.structured_content
            text = result.content[0].text
            return json.loads(text)

        # 1. Check inbound & outbound policy defaults
        pol_res = _extract_json(await mcp.call_tool("get_inbound_policy", {}))
        assert pol_res["mode"] == "disabled"

        out_pol_default = _extract_json(await mcp.call_tool("get_outbound_policy", {}))
        assert out_pol_default["mode"] == "disabled"

        disabled_call = _extract_json(
            await mcp.call_tool(
                "make_call",
                {"phone_number": "010-9999-1111", "purpose": "기본 차단 확인"},
            )
        )
        assert disabled_call["ok"] is False
        assert disabled_call["status_code"] == 403
        assert disabled_call["policy_reason"] == "outbound_disabled"

        # Enable outbound policy for test dialing
        out_all_res = _extract_json(
            await mcp.call_tool("set_outbound_policy", {"mode": "all"})
        )
        assert out_all_res["mode"] == "all"

        policies = _extract_json(await mcp.call_tool("list_policies", {}))
        assert {"US", "KR", "JP"} <= policies["safety"]["countries"].keys()
        assert policies["outbound"]["sip"]["enabled"] is False
        updated = _extract_json(await mcp.call_tool(
            "set_outbound_policy", {"sip_max_call_duration_sec": 90, "sip_dry_run": True}
        ))
        assert updated["sip"]["max_duration_sec"] == 90
        assert gateway.sip_transport.config.max_duration_sec == 90
        number = "+1" + "202" + "555" + "0101"
        preview = _extract_json(await mcp.call_tool("make_call", {
            "phone_number": number, "purpose": "inventory", "dry_run": True,
            "transport": "auto", "ivr_mode": "preset", "preset_digits": ["2"],
            "target_name": "Store", "language": "en", "whisper_instruction": "ask about pickup",
        }))
        assert preview["transport"] == "sip" and preview["language"] == "en-US"
        assert preview["max_duration_sec"] == 90 and preview["preset_digits"] == ["2"]
        target = {"name": "Store", "phone_number": number}
        fallback = _extract_json(await mcp.call_tool("check_inventory_fallback", {
            "targets": [target], "item": "widget"
        }))
        assert fallback["dry_run"] and fallback["overall_status"] == "uncertain"
        duplicate = _extract_json(await mcp.call_tool("check_inventory_fallback", {
            "targets": [target, target], "item": "widget"
        }))
        assert duplicate["error"] == "duplicate_target"
        assert phone.dialed_numbers == []

        # 2. Update inbound policy
        upd_res = _extract_json(
            await mcp.call_tool(
                "set_inbound_policy",
                {"mode": "whitelist", "allowlist": ["010-1234-0000"], "ring_delay_sec": 2},
            )
        )
        assert upd_res["mode"] == "whitelist"
        assert upd_res["allowlist"] == ["01012340000"]

        # 3. Make outbound call via MCP
        make_res = _extract_json(
            await mcp.call_tool(
                "make_call",
                {
                    "phone_number": "010-9999-1111",
                    "purpose": "택배 수령 장소 안내",
                    "context": "문 앞에 놓아달라고 전달",
                    "max_duration_sec": 120,
                },
            )
        )
        call_id = make_res["call_id"]
        assert make_res["phone_number"] == "01099991111"

        # Append a simulated turn directly to DB and check status/detail/recent/hangup
        await store.append_turn(
            TranscriptTurn(call_id=call_id, speaker="caller", text="네 문 앞에 두겠습니다.")
        )

        status_res = _extract_json(await mcp.call_tool("get_call_status", {}))
        assert status_res["active"] is True
        assert status_res["call"]["call_id"] == call_id

        for tool, args in (("send_dtmf", {"digit": "2"}), ("whisper_to_call", {"instruction": "wait"})):
            response = _extract_json(await mcp.call_tool(tool, {"call_id": call_id, **args}))
            assert response["status_code"] == 409
        mismatch = _extract_json(await mcp.call_tool("cancel_call", {"call_id": "wrong"}))
        assert mismatch["error"] == "call_id_mismatch"
        result = _extract_json(await mcp.call_tool("get_call_result", {"call_id": call_id}))
        assert result["transport"] == "android" and result["ivr_path"] == []

        hangup_res = _extract_json(await mcp.call_tool("hangup_call", {"call_id": call_id}))
        assert hangup_res["ok"] is True

        recent_res = _extract_json(await mcp.call_tool("list_recent_calls", {"limit": 5}))
        assert len(recent_res["calls"]) >= 1
        assert recent_res["calls"][0]["call_id"] == call_id

        detail_res = _extract_json(await mcp.call_tool("get_call_detail", {"call_id": call_id}))
        assert detail_res["call_id"] == call_id
        assert len(detail_res["turns"]) == 1
        assert detail_res["turns"][0]["text"] == "네 문 앞에 두겠습니다."

        # 4. Outbound policy & dry_run / blocked structured errors via MCP tools
        dry_res = _extract_json(
            await mcp.call_tool(
                "make_call",
                {
                    "phone_number": "010-8888-7777",
                    "purpose": "예약 안내",
                    "caller_identity": "이영희",
                    "dry_run": True,
                },
            )
        )
        assert dry_res["dry_run"] is True
        assert dry_res["persona_mode"] == "personal"
        assert dry_res["caller_identity"] == "이영희"

        blocked_res = _extract_json(
            await mcp.call_tool(
                "make_call",
                {"phone_number": "112", "purpose": "긴급번호 차단 테스트"},
            )
        )
        assert blocked_res["ok"] is False
        assert blocked_res["status_code"] == 403
        assert blocked_res["policy_reason"] == "emergency_number_blocked"

        upd_out_pol = _extract_json(
            await mcp.call_tool(
                "set_outbound_policy",
                {"mode": "whitelist", "allowlist": ["010-8888-7777"], "max_calls_per_hour": 5},
            )
        )
        assert upd_out_pol["mode"] == "whitelist"
        assert upd_out_pol["allowlist"] == ["01088887777"]
        assert upd_out_pol["max_calls_per_hour"] == 5
    finally:
        await gateway.stop()


def test_mcp_http_fail_fast_auth_and_host_checks():
    cfg_no_token = AppConfig(mcp=McpConfig(host="0.0.0.0", auth_token=""))
    with pytest.raises(ValueError, match="auth_token"):
        create_mcp_http_app(cfg_no_token)

    cfg = AppConfig(
        mcp=McpConfig(
            host="0.0.0.0",
            port=18781,
            path="/mcp",
            auth_token="mcp-secret-token",
            allowed_hosts=["call.example.com", "call.example.com:*", "127.0.0.1:*"],
        )
    )
    http_app = create_mcp_http_app(cfg)

    with TestClient(http_app, base_url="http://call.example.com") as client:
        r_health = client.get("/healthz")
        assert r_health.status_code == 200
        assert r_health.json() == {"status": "ok"}

        r_no_auth = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert r_no_auth.status_code == 401
        assert r_no_auth.headers.get("www-authenticate") == "Bearer"

        r_bad_auth = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            headers={
                "Authorization": "Bearer wrong-token",
                "Accept": "application/json, text/event-stream",
            },
        )
        assert r_bad_auth.status_code == 401

        r_bad_host = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            headers={
                "Authorization": "Bearer mcp-secret-token",
                "Host": "evil.example",
                "Accept": "application/json, text/event-stream",
            },
        )
        assert r_bad_host.status_code == 421


async def test_mcp_streamable_http_end_to_end_roundtrip(tmp_path: Path):
    db_path = tmp_path / "mcp_http_calls.db"
    cfg = AppConfig(
        outbound=OutboundConfig(mode="all", default_persona_mode="organization"),
        gateway=GatewayConfig(host="127.0.0.1", port=0, auth_token="gw-tok", db_path=str(db_path)),
        mcp=McpConfig(
            host="0.0.0.0",
            port=18781,
            path="/mcp",
            auth_token="mcp-remote-tok",
            allowed_hosts=["call.example.com", "call.example.com:*"],
            stateless_http=True,
            json_response=True,
        ),
    )
    phone = MockPhoneTransport()
    connector = _FakeConnector()
    store = CallStore(db_path)
    gateway = CallGateway(cfg, phone, connector, store)

    await gateway.start(start_http_api=True)
    try:
        gateway_url = f"http://127.0.0.1:{gateway.bound_port}"
        http_app = create_mcp_http_app(cfg, gateway_url=gateway_url)
        starlette_app = http_app.app

        async with starlette_app.router.lifespan_context(starlette_app):  # type: ignore[attr-defined]
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=http_app),
                base_url="http://call.example.com",
                headers={
                    "Authorization": "Bearer mcp-remote-tok",
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                },
            ) as client:
                r_init = await client.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "pytest-client", "version": "1.0"},
                        },
                    },
                )
                assert r_init.status_code == 200
                init_body = r_init.json()
                assert "result" in init_body

                r_list = await client.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                )
                assert r_list.status_code == 200
                listed_names = {t["name"] for t in r_list.json()["result"]["tools"]}
                assert len(listed_names) == 19
                assert {"send_dtmf", "whisper_to_call", "get_call_result",
                        "check_inventory_fallback", "list_policies", "cancel_call"} <= listed_names
                assert "make_call" in listed_names
                assert "get_outbound_policy" in listed_names
                assert "set_outbound_policy" in listed_names

                r_dry = await client.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "make_call",
                            "arguments": {
                                "phone_number": "010-7777-6666",
                                "purpose": "개인 예약 확인",
                                "caller_identity": "홍길동",
                                "dry_run": True,
                            },
                        },
                    },
                )
                assert r_dry.status_code == 200
                dry_payload = json.loads(r_dry.json()["result"]["content"][0]["text"])
                assert dry_payload["dry_run"] is True
                assert dry_payload["persona_mode"] == "personal"
                assert dry_payload["caller_identity"] == "홍길동"

                r_blk = await client.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "make_call",
                            "arguments": {
                                "phone_number": "112",
                                "purpose": "차단 테스트",
                            },
                        },
                    },
                )
                assert r_blk.status_code == 200
                blk_payload = json.loads(r_blk.json()["result"]["content"][0]["text"])
                assert blk_payload["ok"] is False
                assert blk_payload["status_code"] == 403
                assert blk_payload["policy_reason"] == "emergency_number_blocked"
                assert phone.dialed_numbers == []
    finally:
        await gateway.stop()


def test_cli_mcp_streamable_http_args():
    parser = build_parser()
    args = parser.parse_args(
        ["mcp", "--transport", "streamable-http", "--host", "0.0.0.0", "--port", "18782", "--path", "/remote-mcp"]
    )
    assert args.command == "mcp"
    assert args.transport == "streamable-http"
    assert args.host == "0.0.0.0"
    assert args.port == 18782
    assert args.path == "/remote-mcp"

    default_args = parser.parse_args(["mcp"])
    assert default_args.transport == "stdio"
    assert default_args.host is None
    assert default_args.port is None
    assert default_args.path is None


@pytest.mark.parametrize("dry_run", [True, False])
async def test_inventory_fallback_gateway_offline(dry_run):
    def unavailable(request):
        raise httpx.ConnectError("offline", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(unavailable)) as client:
        mcp = create_mcp_server(AppConfig(), http_client=client)
        response = await mcp.call_tool("check_inventory_fallback", {
            "targets": [{"name": "test", "phone_number": "+1" + "202" + "555" + "0100"}],
            "item": "widget", "dry_run": dry_run,
        })
        data = response.structured_content or json.loads(response.content[0].text)
        if dry_run:
            assert data["dry_run"] and data["overall_status"] == "uncertain"
        else:
            assert data == {"ok": False, "error": "gateway_unavailable", "status": "unknown"}
