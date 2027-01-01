import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from livekit import api as lk_api

from call_agent.config import AppConfig, GatewayConfig, OutboundConfig, SipConfig
from call_agent.livekit_gateway import CallGateway, LiveKitConnector, LiveKitSession, OutboundPolicyError
from call_agent.phone_client import MockPhoneTransport
from call_agent.sip_transport import (
    SipCallError,
    SipTransport,
    dtmf_code_for_digit,
    mask_secret_id,
)
from call_agent.store import CallStore


class _FakeSession(LiveKitSession):
    async def connect(self, *, on_uplink_pcm, on_end_call, on_flush_uplink, on_send_sms=None) -> None:
        return None

    async def send_downlink_pcm(self, pcm_mono_16k: bytes) -> None:
        return None

    async def close(self) -> None:
        return None


class _FakeConnector(LiveKitConnector):
    async def create_session(self, *, room_name: str, metadata: dict[str, Any], agent_name: str) -> LiveKitSession:
        return _FakeSession()


class _FakeSipService:
    def __init__(self, response: Any = None, error: Exception | None = None) -> None:
        self.requests: list[Any] = []
        self.response = response or SimpleNamespace(sip_call_id="SC_test_1", participant_id="PA_test_1")
        self.error = error

    async def create_sip_participant(self, request: Any) -> Any:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return self.response


class _FakeRoomService:
    def __init__(self) -> None:
        self.create_rooms: list[Any] = []
        self.deleted: list[str] = []
        self.sent_data: list[Any] = []

    async def create_room(self, request: Any) -> Any:
        self.create_rooms.append(request)
        return None

    async def delete_room(self, request: Any) -> Any:
        self.deleted.append(request.room)
        return None

    async def send_data(self, request: Any) -> Any:
        self.sent_data.append(request)
        return None


class _FakeDispatchService:
    def __init__(self) -> None:
        self.requests: list[Any] = []

    async def create_dispatch(self, request: Any) -> Any:
        self.requests.append(request)
        return None


class _FakeLiveKitApi:
    def __init__(self, sip: _FakeSipService | None = None) -> None:
        self.room = _FakeRoomService()
        self.agent_dispatch = _FakeDispatchService()
        self.sip = sip or _FakeSipService()


class _FakeSipTransport:
    """Gateway-facing stub of SipTransport."""

    def __init__(
        self,
        *,
        fail: SipCallError | None = None,
        preflight_configured: bool = True,
    ) -> None:
        self.fail = fail
        self.preflight_configured = preflight_configured
        self.rooms_created: list[str] = []
        self.dispatches: list[dict[str, Any]] = []
        self.participants: list[dict[str, Any]] = []
        self.deleted_rooms: list[str] = []
        self.sent_controls: list[tuple[str, dict[str, Any]]] = []

    def preflight(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "configured": self.preflight_configured,
            "dry_run": False,
            "trunk_configured": self.preflight_configured,
            "trunk_id_masked": "trunk_..." if self.preflight_configured else "",
            "trunk_env_key": "LIVEKIT_SIP_OUTBOUND_TRUNK_ID" if self.preflight_configured else "",
            "caller_number_configured": True,
            "caller_number_env_key": "SIP_CALLER_NUMBER",
            "livekit_credentials_configured": True,
            "allow_countries": ["US", "JP"],
            "max_duration_sec": 180,
            "max_calls_per_hour": 10,
            "ringing_timeout_sec": 30,
        }

    def dry_run_plan(self, *, call_to: str, room_name: str, max_duration_sec: int, target_name: str = "", language: str = "") -> dict[str, Any]:
        return {
            "transport": "sip",
            "dry_run": True,
            "room_name": room_name,
            "sip_call_to": call_to,
            "target_name": target_name,
            "language": language,
            "trunk_configured": self.preflight_configured,
            "trunk_id_masked": "trunk_...",
            "max_duration_sec": max_duration_sec,
            "ringing_timeout_sec": 30,
            "wait_until_answered": True,
        }

    async def create_room_and_dispatch(self, *, room_name: str, metadata: dict[str, Any], agent_name: str) -> None:
        self.rooms_created.append(room_name)
        self.dispatches.append({"room_name": room_name, "metadata": metadata, "agent_name": agent_name})

    async def create_participant(self, **kwargs: Any) -> dict[str, Any]:
        self.participants.append(kwargs)
        if self.fail is not None:
            raise self.fail
        return {"sip_status": 200, "sip_call_id": "SC_gateway_test", "participant_id": "PA_gateway_test"}

    async def delete_room(self, room_name: str) -> None:
        self.deleted_rooms.append(room_name)

    async def send_control(self, room_name: str, payload: dict[str, Any]) -> bool:
        self.sent_controls.append((room_name, payload))
        return True


async def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("Condition timed out")
        await asyncio.sleep(0.02)


def test_dtmf_code_mapping_and_mask():
    assert dtmf_code_for_digit("0") == 0
    assert dtmf_code_for_digit("9") == 9
    assert dtmf_code_for_digit("*") == 10
    assert dtmf_code_for_digit("#") == 11
    with pytest.raises(ValueError):
        dtmf_code_for_digit("12")
    with pytest.raises(ValueError):
        dtmf_code_for_digit("A")
    assert mask_secret_id("trunk_secret_abc123") == "trunk_..."
    assert mask_secret_id("") == ""
    assert mask_secret_id("short") == "..."


def test_env_priority_trunk_and_caller_number():
    env = {
        "LIVEKIT_SIP_OUTBOUND_TRUNK_ID": "canonical-trunk-id-1234",
        "SIP_OUTBOUND_TRUNK_ID": "legacy-trunk-id-1234",
        "SIP_CALLER_NUMBER": "+12125550100",
        "CALLER_NUMBER": "+13125550100",
        "TWILIO_FROM_NUMBER": "+14155550100",
    }
    transport = SipTransport(SipConfig(), env_get=env.get)
    assert transport.resolve_outbound_trunk_id() == (
        "canonical-trunk-id-1234",
        "LIVEKIT_SIP_OUTBOUND_TRUNK_ID",
    )
    assert transport.resolve_caller_number() == ("+12125550100", "SIP_CALLER_NUMBER")

    env_legacy = {
        "SIP_OUTBOUND_TRUNK_ID": "legacy-trunk-id-1234",
        "CALLER_NUMBER": "+13125550100",
        "TWILIO_FROM_NUMBER": "+14155550100",
    }
    transport2 = SipTransport(SipConfig(), env_get=env_legacy.get)
    assert transport2.resolve_outbound_trunk_id() == (
        "legacy-trunk-id-1234",
        "SIP_OUTBOUND_TRUNK_ID",
    )
    assert transport2.resolve_caller_number() == ("+13125550100", "CALLER_NUMBER")

    env_twilio = {"TWILIO_FROM_NUMBER": "+14155550100"}
    transport3 = SipTransport(SipConfig(), env_get=env_twilio.get)
    assert transport3.resolve_outbound_trunk_id() == ("", "")
    assert transport3.resolve_caller_number() == ("+14155550100", "TWILIO_FROM_NUMBER")


def test_preflight_reports_readiness_without_leaking_values(monkeypatch):
    trunk_value = "trunk_secret_value_987654"
    caller_value = "+12125550100"
    env = {
        "LIVEKIT_SIP_OUTBOUND_TRUNK_ID": trunk_value,
        "SIP_CALLER_NUMBER": caller_value,
    }
    monkeypatch.setenv("LIVEKIT_URL", "wss://example.invalid")
    monkeypatch.setenv("LIVEKIT_API_KEY", "key-placeholder")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "secret-placeholder")
    transport = SipTransport(SipConfig(enabled=True, dry_run=True), env_get=env.get)
    preflight = transport.preflight()
    assert preflight["enabled"] is True
    assert preflight["configured"] is True
    assert preflight["dry_run"] is True
    assert preflight["trunk_configured"] is True
    assert preflight["trunk_id_masked"] == "trunk_..."
    assert preflight["caller_number_configured"] is True
    dumped = json.dumps(preflight)
    assert trunk_value not in dumped
    assert caller_value not in dumped
    assert "trunk_secret_value" not in dumped


def test_preflight_reports_missing_when_env_absent(monkeypatch):
    monkeypatch.setenv("LIVEKIT_ENV_FILE", "/nonexistent-call-agent/livekit.env")
    monkeypatch.delenv("LIVEKIT_URL", raising=False)
    monkeypatch.delenv("LIVEKIT_API_KEY", raising=False)
    monkeypatch.delenv("LIVEKIT_API_SECRET", raising=False)
    monkeypatch.delenv("LIVEKIT_SIP_OUTBOUND_TRUNK_ID", raising=False)
    monkeypatch.delenv("SIP_OUTBOUND_TRUNK_ID", raising=False)
    monkeypatch.delenv("SIP_CALLER_NUMBER", raising=False)
    monkeypatch.delenv("CALLER_NUMBER", raising=False)
    monkeypatch.delenv("TWILIO_FROM_NUMBER", raising=False)
    transport = SipTransport(SipConfig())
    preflight = transport.preflight()
    assert preflight["enabled"] is False
    assert preflight["configured"] is False
    assert preflight["trunk_configured"] is False
    assert preflight["livekit_credentials_configured"] is False


async def test_create_room_dispatch_participant_and_control_requests():
    fake_api = _FakeLiveKitApi()
    env = {
        "LIVEKIT_SIP_OUTBOUND_TRUNK_ID": "trunk_test_value_1234",
        "SIP_CALLER_NUMBER": "+12125550100",
    }
    transport = SipTransport(
        SipConfig(enabled=True, dry_run=False, allowlist=["+12125550100"], max_duration_sec=180, ringing_timeout_sec=30),
        env_get=env.get,
        api_factory=lambda _u, _k, _s: fake_api,
    )
    await transport.create_room_and_dispatch(
        room_name="call-test-room",
        metadata={"call_id": "out-1", "transport": "sip"},
        agent_name="call-agent",
    )
    create_req = fake_api.room.create_rooms[-1]
    assert create_req.name == "call-test-room"
    assert json.loads(create_req.metadata) == {"call_id": "out-1", "transport": "sip"}
    dispatch_req = fake_api.agent_dispatch.requests[-1]
    assert dispatch_req.agent_name == "call-agent"
    assert dispatch_req.room == "call-test-room"

    result = await transport.create_participant(
        room_name="call-test-room",
        call_to="+12125550100",
        participant_identity="sip-callee",
        participant_name="Example Store",
        participant_metadata={"call_id": "out-1"},
        max_duration_sec=120,
    )
    assert result["sip_status"] == 200
    assert result["sip_call_id"] == "SC_test_1"
    request = fake_api.sip.requests[-1]
    assert request.sip_trunk_id == "trunk_test_value_1234"
    assert request.sip_call_to == "+12125550100"
    assert request.room_name == "call-test-room"
    assert request.participant_identity == "sip-callee"
    assert request.participant_name == "Example Store"
    assert request.wait_until_answered is True
    assert request.sip_number == "+12125550100"
    assert request.max_call_duration.seconds == 120
    assert request.ringing_timeout.seconds == 30
    assert json.loads(request.participant_metadata) == {"call_id": "out-1"}

    await transport.delete_room("call-test-room")
    assert fake_api.room.deleted == ["call-test-room"]

    sent = await transport.send_control(
        "call-test-room",
        {"type": "send_dtmf", "call_id": "out-1", "digit": "1"},
    )
    assert sent is True
    data_req = fake_api.room.sent_data[-1]
    assert data_req.room == "call-test-room"
    assert data_req.topic == "call-control"
    assert data_req.kind == lk_api.DataPacket.Kind.RELIABLE
    assert json.loads(data_req.data.decode("utf-8"))["type"] == "send_dtmf"


@pytest.mark.parametrize("code", [403, 408, 480, 486])
async def test_create_participant_maps_sip_call_error_status(code):
    error = lk_api.SipCallError("sip_error", "Rejected", status=500,
                               metadata={"sip_status_code": str(code), "sip_status": "Rejected"})
    fake_api = _FakeLiveKitApi(sip=_FakeSipService(error=error))
    transport = SipTransport(
        SipConfig(enabled=True, dry_run=False, allowlist=["+12125550100"]),
        env_get={"LIVEKIT_SIP_OUTBOUND_TRUNK_ID": "trunk_test_value_1234"}.get,
        api_factory=lambda _u, _k, _s: fake_api,
    )
    with pytest.raises(SipCallError) as exc:
        await transport.create_participant(room_name="r", call_to="+12125550100")
    assert exc.value.sip_status == code
    diagnostic = exc.value.diagnostic("+12125550100")
    if code == 480:
        assert diagnostic.action == "fallback"


async def test_create_participant_requires_trunk_id():
    transport = SipTransport(SipConfig(), env_get={}.get, api_factory=lambda *a: _FakeLiveKitApi())
    with pytest.raises(SipCallError) as exc:
        await transport.create_participant(room_name="r", call_to="+12125550100")
    assert exc.value.sip_status == 403


async def test_gateway_sip_outbound_flow_endpoints_and_completion(tmp_path: Path):
    db_path = tmp_path / "sip_gateway.db"
    cfg = AppConfig(
        outbound=OutboundConfig(mode="all", transport_default="auto"),
        sip=SipConfig(
            enabled=True,
            dry_run=False,
            allowlist=["+12125550100"],
            allow_countries=["US", "JP"],
        ),
        gateway=GatewayConfig(host="127.0.0.1", port=0, auth_token="gw-tok", db_path=str(db_path)),
    )
    sip = _FakeSipTransport()
    store = CallStore(db_path)
    gateway = CallGateway(
        cfg,
        MockPhoneTransport(),
        _FakeConnector(),
        store,
        sip_transport=sip,  # type: ignore[arg-type]
    )

    await gateway.start(start_http_api=True)
    try:
        res = await gateway.initiate_outbound_call(
            phone_number="+1 212 555 0100",
            purpose="stock check",
            target_name="Example Store",
            language="en-US",
            ivr_mode="preset",
            preset_digits=["1", "2"],
            whisper_instruction="ask about pickup",
        )
        call_id = res["call_id"]
        assert res["transport"] == "sip"
        assert res["phone_number"] == "+12125550100"
        assert res["language"] == "en-US"
        assert res["target_name"] == "Example Store"

        await _wait_until(
            lambda: gateway.active_call is not None and gateway.active_call.sip_status == 200
        )
        assert sip.rooms_created == [res["room_name"]]
        assert sip.dispatches[0]["agent_name"] == "call-agent"
        meta = sip.dispatches[0]["metadata"]
        assert meta["transport"] == "sip"
        assert meta["language"] == "en-US"
        assert meta["target_name"] == "Example Store"
        assert meta["ivr_mode"] == "preset"
        assert meta["preset_digits"] == ["1", "2"]
        assert meta["whisper_instruction"] == "ask about pickup"
        assert sip.participants[0]["call_to"] == "+12125550100"
        assert sip.participants[0]["room_name"] == res["room_name"]
        assert sip.participants[0]["participant_identity"] == "sip-callee"

        rec = await store.get_call(call_id)
        assert rec is not None
        assert rec.transport == "sip"
        assert rec.status == "active"
        assert rec.sip_status == 200
        assert rec.language == "en-US"
        assert rec.target_name == "Example Store"

        # No Android bridge interactions for SIP
        phone = gateway.phone
        assert isinstance(phone, MockPhoneTransport)
        assert phone.dialed_numbers == []
        assert phone.hangup_count == 0

        base_url = f"http://127.0.0.1:{gateway.bound_port}"
        headers = {"Authorization": "Bearer gw-tok"}
        async with httpx.AsyncClient(base_url=base_url, headers=headers) as client:
            r_health = await client.get("/health")
            assert r_health.status_code == 200
            health_sip = r_health.json()["sip"]
            assert health_sip["enabled"] is True
            assert health_sip["configured"] is True
            assert health_sip["dry_run"] is False
            assert "trunk_test_value" not in json.dumps(health_sip)

            r_policies = await client.get("/policies")
            assert r_policies.status_code == 200
            pol = r_policies.json()
            assert pol["outbound"]["sip"]["enabled"] is True
            assert set(pol["safety"]["countries"].keys()) == {"US", "KR", "JP"}
            assert {e["lang"] for e in pol["etiquette"]} >= {"ko-KR", "ja-JP", "en-US"}
            assert pol["sip_ready"]["configured"] is True

            r_get_pol = await client.get("/policy/outbound")
            assert r_get_pol.status_code == 200
            assert r_get_pol.json()["sip"]["enabled"] is True
            assert r_get_pol.json()["transport_default"] == "auto"

            r_put_pol = await client.put(
                "/policy/outbound",
                json={
                    "transport_default": "auto",
                    "sip": {
                        "dry_run": True,
                        "allow_countries": ["us", "jp", "kr"],
                        "allowlist": ["+1 212 555 0100"],
                        "max_calls_per_hour": 5,
                    },
                },
            )
            assert r_put_pol.status_code == 200
            updated = r_put_pol.json()
            assert updated["sip"]["dry_run"] is True
            assert updated["sip"]["allow_countries"] == ["US", "JP", "KR"]
            assert updated["sip"]["allowlist"] == ["+12125550100"]
            assert updated["sip"]["max_calls_per_hour"] == 5

            r_dtmf = await client.post(
                f"/calls/{call_id}/dtmf",
                json={"digit": "1", "reason": "ivr"},
            )
            assert r_dtmf.status_code == 200
            dtmf_body = r_dtmf.json()
            assert dtmf_body["ok"] is True and dtmf_body["digit"] == "1" and dtmf_body["delivered"] is True
            room_name, payload = sip.sent_controls[-1]
            assert room_name == res["room_name"]
            assert payload["type"] == "send_dtmf"
            assert payload["digit"] == "1"

            r_dtmf_bad = await client.post(f"/calls/{call_id}/dtmf", json={"digit": "12"})
            assert r_dtmf_bad.status_code == 400

            r_dtmf_wrong_id = await client.post("/calls/out-nonexistent/dtmf", json={"digit": "1"})
            assert r_dtmf_wrong_id.status_code == 409

            r_whisper = await client.post(
                f"/calls/{call_id}/whisper",
                json={"instruction": "ask if they can hold one"},
            )
            assert r_whisper.status_code == 200
            assert r_whisper.json()["ok"] is True
            assert sip.sent_controls[-1][1]["type"] == "whisper_to_call"
            assert sip.sent_controls[-1][1]["instruction"] == "ask if they can hold one"

            r_whisper_empty = await client.post(f"/calls/{call_id}/whisper", json={"instruction": ""})
            assert r_whisper_empty.status_code == 400

            r_result_mid = await client.get(f"/calls/{call_id}/result")
            assert r_result_mid.status_code == 200
            mid = r_result_mid.json()
            assert mid["transport"] == "sip"
            assert mid["target_number"] == "+12125550100"
            assert mid["target_name"] == "Example Store"

            # Simulate worker finalization writing result fields into calls.db
            await store.update_call(
                call_id,
                status="completed",
                result_status="confirmed",
                evidence_quote="Yes, we have it in stock.",
                ivr_path=[
                    {
                        "prompt": "Press 1 for inventory",
                        "digit_sent": "1",
                        "reason": "matched inventory",
                        "timestamp_ms": 1000,
                        "attempt": 1,
                    }
                ],
                etiquette_verified=True,
                sip_status=200,
                remote_hangup=True,
                summary="confirmed at Example Store",
            )

            await _wait_until(lambda: gateway.active_call is None, timeout=4.0)
            assert res["room_name"] in sip.deleted_rooms

            r_result = await client.get(f"/calls/{call_id}/result")
            assert r_result.status_code == 200
            result = r_result.json()
            assert result["status"] == "completed"
            assert result["result_status"] == "confirmed"
            assert result["evidence_quote"] == "Yes, we have it in stock."
            assert len(result["ivr_path"]) == 1
            assert result["ivr_path"][0]["digit_sent"] == "1"
            assert result["etiquette_verified"] is True
            assert result["remote_hangup"] is True
            assert result["sip_status"] == 200
            assert result["summary"] == "confirmed at Example Store"

            r_missing = await client.get("/calls/out-missing/result")
            assert r_missing.status_code == 404
    finally:
        await gateway.stop()


async def test_gateway_sip_participant_failure_records_failed(tmp_path: Path):
    db_path = tmp_path / "sip_fail.db"
    cfg = AppConfig(
        outbound=OutboundConfig(mode="all"),
        sip=SipConfig(enabled=True, dry_run=False, allowlist=["+12125550100"]),
        gateway=GatewayConfig(host="127.0.0.1", port=0, db_path=str(db_path)),
    )
    sip = _FakeSipTransport(
        fail=SipCallError("Temporarily Unavailable", sip_status=480, reason="Temporarily Unavailable")
    )
    store = CallStore(db_path)
    gateway = CallGateway(cfg, MockPhoneTransport(), _FakeConnector(), store, sip_transport=sip)  # type: ignore[arg-type]
    await gateway.start(start_http_api=False)
    try:
        res = await gateway.initiate_outbound_call(
            phone_number="+12125550100",
            purpose="stock check",
        )
        call_id = res["call_id"]
        await _wait_until(lambda: gateway.active_call is None, timeout=3.0)
        rec = await store.get_call(call_id)
        assert rec is not None
        assert rec.status == "failed"
        assert rec.sip_status == 480
        assert rec.transport == "sip"
        assert rec.ended_at is not None
        assert res["room_name"] in sip.deleted_rooms
    finally:
        await gateway.stop()


async def test_gateway_sip_hangup_marks_canceled_and_blocks_second_call(tmp_path: Path):
    db_path = tmp_path / "sip_hangup.db"
    cfg = AppConfig(
        outbound=OutboundConfig(mode="all"),
        sip=SipConfig(enabled=True, dry_run=False, allowlist=["+12125550100"]),
        gateway=GatewayConfig(host="127.0.0.1", port=0, db_path=str(db_path)),
    )
    sip = _FakeSipTransport()
    store = CallStore(db_path)
    gateway = CallGateway(cfg, MockPhoneTransport(), _FakeConnector(), store, sip_transport=sip)  # type: ignore[arg-type]
    await gateway.start(start_http_api=False)
    try:
        res = await gateway.initiate_outbound_call(phone_number="+12125550100", purpose="stock check")
        call_id = res["call_id"]
        await _wait_until(
            lambda: gateway.active_call is not None and gateway.active_call.sip_status == 200
        )
        # Second concurrent call rejected while SIP call is active
        with pytest.raises(RuntimeError):
            await gateway.initiate_outbound_call(phone_number="+12125550100", purpose="second")

        hangup = await gateway.hangup_current_call(end_reason="http_api_hangup")
        assert hangup["ok"] is True
        assert hangup["call_id"] == call_id
        assert hangup["transport"] == "sip"
        assert gateway.active_call is None
        assert res["room_name"] in sip.deleted_rooms
        assert isinstance(gateway.phone, MockPhoneTransport)
        assert gateway.phone.hangup_count == 0
        rec = await store.get_call(call_id)
        assert rec is not None
        assert rec.status == "canceled"
    finally:
        await gateway.stop()


async def test_gateway_sip_real_requires_allowlist(tmp_path: Path, monkeypatch):
    for name in (
        "LIVEKIT_SIP_OUTBOUND_TRUNK_ID",
        "SIP_OUTBOUND_TRUNK_ID",
        "SIP_CALLER_NUMBER",
        "CALLER_NUMBER",
        "TWILIO_FROM_NUMBER",
    ):
        monkeypatch.delenv(name, raising=False)
    cfg = AppConfig(
        outbound=OutboundConfig(mode="all"),
        sip=SipConfig(enabled=True, dry_run=False, allowlist=[]),
        gateway=GatewayConfig(db_path=str(tmp_path / "sip_allow.db")),
    )
    gateway = CallGateway(
        cfg,
        MockPhoneTransport(),
        _FakeConnector(),
        CallStore(tmp_path / "sip_allow.db"),
        sip_transport=_FakeSipTransport(),  # type: ignore[arg-type]
    )
    with pytest.raises(OutboundPolicyError) as exc:
        await gateway.initiate_outbound_call(
            phone_number="+12125550100",
            purpose="stock check",
            dry_run=False,
        )
    assert exc.value.reason == "allowlist_required"
    assert exc.value.status_code == 403


@pytest.mark.parametrize("enabled,dry_run", [(False, False), (True, True), (True, False)])
async def test_transport_rechecks_live_policy_before_sdk(enabled, dry_run):
    fake_api = _FakeLiveKitApi()
    transport = SipTransport(
        SipConfig(enabled=enabled, dry_run=dry_run, allowlist=[]),
        env_get={"LIVEKIT_SIP_OUTBOUND_TRUNK_ID": "trunk-placeholder"}.get,
        api_factory=lambda *args: fake_api,
    )
    with pytest.raises(SipCallError) as exc:
        await transport.create_participant(room_name="offline", call_to="+1" + "202" + "555" + "0101")
    assert exc.value.sip_status == 403
    assert not fake_api.sip.requests


@pytest.mark.parametrize("http_status,expected", [(401, 403), (403, 403), (404, 403), (408, 408), (504, 408)])
async def test_non_sip_service_errors(http_status, expected):
    number = "+1" + "202" + "555" + "0100"
    error = lk_api.TwirpError("service_error", "offline", status=http_status)
    fake_api = _FakeLiveKitApi(sip=_FakeSipService(error=error))
    transport = SipTransport(
        SipConfig(enabled=True, dry_run=False, allowlist=[number], allow_countries=["us"]),
        env_get={"LIVEKIT_SIP_OUTBOUND_TRUNK_ID": "trunk-placeholder"}.get,
        api_factory=lambda *args: fake_api,
    )
    with pytest.raises(SipCallError) as exc:
        await transport.create_participant(room_name="test", call_to=number)
    assert exc.value.sip_status == expected
    assert exc.value.diagnostic(number).action == ("abort" if expected == 403 else "fallback")


async def test_yaml_http_and_sdk_destinations_share_normalization(tmp_path):
    from unittest.mock import AsyncMock
    from call_agent.config import load_config
    from call_agent.safety import PreDialGuard

    raw = {"allow_countries": ["us", " jp "], "allowlist": ["010-0000-0000", "0081 3 0000 0000"],
           "enabled": True, "dry_run": False, "max_duration_sec": 3600}
    config_path = tmp_path / "config.yaml"
    config_path.write_text(json.dumps({"sip": raw}))
    cfg = load_config(config_path, load_env=False)
    assert cfg.sip.allow_countries == ["US", "JP"]
    assert cfg.sip.allowlist == ["+82" + "10" + "0" * 8, "+81" + "3" + "0" * 8]
    assert cfg.sip.max_duration_sec == PreDialGuard(max_duration_sec=3600).max_duration_sec == 180
    gateway = CallGateway(AppConfig(), MockPhoneTransport(), _FakeConnector(), CallStore(tmp_path / "test.db"))
    req = SimpleNamespace(json=AsyncMock(return_value={"sip": raw}))
    assert (await gateway._http_set_outbound_policy(req)).status == 200
    assert gateway.config.sip == cfg.sip
    fake_api = _FakeLiveKitApi()
    transport = SipTransport(cfg.sip, env_get={"LIVEKIT_SIP_OUTBOUND_TRUNK_ID": "trunk-placeholder"}.get,
                             api_factory=lambda *args: fake_api)
    for number in ("0081 3 0000 0000", " +81 3 0000 0000 "):
        await transport.create_participant(room_name="test", call_to=number)
        assert fake_api.sip.requests[-1].sip_call_to == cfg.sip.allowlist[1]


async def test_sip_teardown_includes_turns_and_excludes_ringing(tmp_path):
    from unittest.mock import AsyncMock
    from call_agent.store import TranscriptTurn

    number = "+1" + "202" + "555" + "0100"
    cfg = AppConfig(outbound=OutboundConfig(mode="all"), sip=SipConfig(enabled=True, dry_run=False, allowlist=[number]))
    store = CallStore(tmp_path / "turns.db")
    sip = _FakeSipTransport()
    notifier = SimpleNamespace(notify=AsyncMock())
    gateway = CallGateway(cfg, MockPhoneTransport(), _FakeConnector(), store, notifier=notifier, sip_transport=sip)
    answer = asyncio.Event()

    async def delayed_answer(**kwargs):
        await answer.wait()
        return {"sip_status": 200}

    sip.create_participant = delayed_answer
    try:
        response = await gateway.initiate_outbound_call(phone_number=number, purpose="test")
        gateway.active_call.started_monotonic -= 60
        answer.set()
        await _wait_until(lambda: gateway.active_call.status == "active")
        await store.append_turn(TranscriptTurn(call_id=response["call_id"], speaker="caller", text="hello"))
        await gateway.hangup_current_call()
        payload = notifier.notify.await_args.args[0]
        assert [turn.text for turn in payload.transcript] == ["hello"]
        assert 0 <= payload.duration_sec < 60
        assert gateway.active_call is None
    finally:
        await store.close()


async def test_hangup_during_create_call_prevents_sip_dispatch(tmp_path):
    number = "+1" + "202" + "555" + "0100"
    cfg = AppConfig(outbound=OutboundConfig(mode="all"), sip=SipConfig(enabled=True, dry_run=False, allowlist=[number]))
    store = CallStore(tmp_path / "closing.db")
    sip = _FakeSipTransport()
    gateway = CallGateway(cfg, MockPhoneTransport(), _FakeConnector(), store, sip_transport=sip)
    create = store.create_call

    async def create_then_cancel(record):
        await create(record)
        await gateway.hangup_current_call()

    store.create_call = create_then_cancel
    try:
        result = await gateway.initiate_outbound_call(phone_number=number, purpose="test")
        await asyncio.sleep(0)
        assert result["status"] == "canceled" and gateway.active_call is None
        assert not sip.dispatches and not sip.participants
        assert (await store.get_call(result["call_id"])).duration_sec == 0
    finally:
        await store.close()


async def test_fallback_timeout_releases_only_its_call_and_rejects_null_purpose(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from call_agent import livekit_gateway as gw

    number = "+1" + "202" + "555" + "0100"
    cfg = AppConfig(outbound=OutboundConfig(mode="all"), sip=SipConfig(enabled=True, dry_run=False, allowlist=[number]))
    store = CallStore(tmp_path / "timeout.db")
    sip = _FakeSipTransport()
    gateway = CallGateway(cfg, MockPhoneTransport(), _FakeConnector(), store, sip_transport=sip)
    req = SimpleNamespace(json=AsyncMock(return_value={"phone_number": number, "purpose": None}))
    assert (await gateway._http_outbound(req)).status == 400
    assert gateway.active_call is None
    req.json.return_value = {"item": "test", "targets": [{"name": "store", "phone_number": number}],
                             "dry_run": False}
    monkeypatch.setattr(gw, "time", SimpleNamespace(monotonic=Mock(side_effect=[0, 1000, 1001])))
    try:
        result = json.loads((await gateway._http_fallback(req)).text)
        assert result["attempts"][0]["error"] == "call_timeout"
        assert gateway.active_call is None
        assert (await store.get_call(result["attempts"][0]["call_id"])).status == "timed_out"
    finally:
        await store.close()
