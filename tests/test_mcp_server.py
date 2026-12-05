import json
from pathlib import Path
from typing import Any

from flip4_call_agent.config import AppConfig, GatewayConfig, InboundConfig
from flip4_call_agent.livekit_gateway import CallGateway, LiveKitConnector, LiveKitSession
from flip4_call_agent.mcp_server import create_mcp_server
from flip4_call_agent.phone_client import MockPhoneTransport
from flip4_call_agent.store import CallStore, TranscriptTurn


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


async def test_mcp_server_all_7_tools_and_end_to_end(tmp_path: Path):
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
            "send_sms",
            "list_sms",
            "get_sms_policy",
            "set_sms_policy",
        }
        assert expected_tools == tool_names

        def _extract_json(result) -> dict:
            if getattr(result, "structured_content", None) is not None:
                return result.structured_content
            text = result.content[0].text
            return json.loads(text)

        # 1. Check inbound policy default
        pol_res = _extract_json(await mcp.call_tool("get_inbound_policy", {}))
        assert pol_res["mode"] == "disabled"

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

        hangup_res = _extract_json(await mcp.call_tool("hangup_call", {"call_id": call_id}))
        assert hangup_res["ok"] is True

        recent_res = _extract_json(await mcp.call_tool("list_recent_calls", {"limit": 5}))
        assert len(recent_res["calls"]) >= 1
        assert recent_res["calls"][0]["call_id"] == call_id

        detail_res = _extract_json(await mcp.call_tool("get_call_detail", {"call_id": call_id}))
        assert detail_res["call_id"] == call_id
        assert len(detail_res["turns"]) == 1
        assert detail_res["turns"][0]["text"] == "네 문 앞에 두겠습니다."
    finally:
        await gateway.stop()
