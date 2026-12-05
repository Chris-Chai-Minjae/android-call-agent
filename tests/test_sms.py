import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
import inspect
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any
import uuid

import httpx
import pytest
from pydantic import ValidationError

from flip4_call_agent import livekit_gateway as gw_mod
from flip4_call_agent.agent_worker import SEND_SMS_RESULT_TIMEOUT_SEC, CallAssistant
from flip4_call_agent.config import (
    AppConfig,
    BookingApiConfig,
    BridgeConfig,
    GatewayConfig,
    InboundConfig,
    PersonaConfig,
    SmsConfig,
    should_reply_inbound_sms,
)
from flip4_call_agent.booking_client import BookingClient
from flip4_call_agent.livekit_gateway import CallGateway, LiveKitConnector, LiveKitRoomSession, LiveKitSession
from flip4_call_agent.mcp_server import create_mcp_server
from flip4_call_agent.phone_client import (
    CallDirection,
    CallEvent,
    CallStateEnum,
    Flip4UsbBridgeClient,
    MockPhoneTransport,
    SmsEvent,
    parse_bridge_event,
)
from flip4_call_agent.sms_responder import SmsResponder, _clean_reply_text, build_sms_system_prompt
from flip4_call_agent.store import CallStore, SmsRecord


class _FakeSmsSession(LiveKitSession):
    def __init__(self, metadata: dict[str, Any], room_name: str = "") -> None:
        self.metadata = metadata
        self.room_name = room_name
        self.connected = False
        self.closed = False
        self.control_packets: list[dict[str, Any]] = []
        self.on_uplink_pcm: Callable[[bytes], Awaitable[None]] | None = None
        self.on_end_call: Callable[[str], Awaitable[None]] | None = None
        self.on_flush_uplink: Callable[[], Awaitable[None]] | None = None
        self.on_send_sms: Callable[..., Awaitable[Any]] | None = None

    async def connect(
        self,
        *,
        on_uplink_pcm: Callable[[bytes], Awaitable[None]],
        on_end_call: Callable[[str], Awaitable[None]],
        on_flush_uplink: Callable[[], Awaitable[None]],
        on_send_sms: Callable[..., Awaitable[Any]] | None = None,
    ) -> None:
        self.connected = True
        self.on_uplink_pcm = on_uplink_pcm
        self.on_end_call = on_end_call
        self.on_flush_uplink = on_flush_uplink
        self.on_send_sms = on_send_sms

    async def send_downlink_pcm(self, pcm_mono_16k: bytes) -> None:
        return None

    async def send_control(self, payload: dict[str, Any]) -> None:
        self.control_packets.append(dict(payload))

    async def close(self) -> None:
        self.closed = True


class _EventSmsRoom:
    def __init__(self, publish_data_fn: Callable[[bytes, bool, str], Awaitable[None]]) -> None:
        self.local_participant = SimpleNamespace(publish_data=publish_data_fn)
        self._handlers: dict[str, list[Callable[..., Any]]] = {}

    def on(self, event_name: str, fn=None):
        def _register(cb):
            self._handlers.setdefault(event_name, []).append(cb)
            return cb

        if fn is not None:
            return _register(fn)
        return _register

    def emit(self, event_name: str, *args: Any) -> None:
        for cb in list(self._handlers.get(event_name, [])):
            cb(*args)


class _FakeSmsConnector(LiveKitConnector):
    def __init__(self) -> None:
        self.sessions: list[_FakeSmsSession] = []

    async def create_session(
        self,
        *,
        room_name: str,
        metadata: dict[str, Any],
        agent_name: str,
    ) -> LiveKitSession:
        sess = _FakeSmsSession(metadata, room_name=room_name)
        self.sessions.append(sess)
        return sess


async def _wait_until(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("Condition timed out")
        await asyncio.sleep(0.02)


def test_sms_config_defaults_validation_and_policy_filters():
    cfg = SmsConfig()
    assert cfg.enabled is True
    assert cfg.inbound_reply_mode == "disabled"
    assert cfg.ignore_shortcodes is True
    assert cfg.max_outbound_per_hour == 20
    assert cfg.max_replies_per_sender_per_hour == 5
    assert cfg.allow_agent_tool_send is True
    assert cfg.max_agent_sms_per_call == 2
    assert cfg.reply_llm_model == "google/gemma-4-31b-it"

    with pytest.raises(ValidationError):
        SmsConfig(max_outbound_per_hour=0)
    with pytest.raises(ValidationError):
        SmsConfig(max_replies_per_sender_per_hour=51)
    with pytest.raises(ValidationError):
        SmsConfig(max_agent_sms_per_call=11)

    assert should_reply_inbound_sms(SmsConfig(enabled=False, inbound_reply_mode="all"), "01012345678", "안녕하세요") == (
        False,
        "sms_disabled",
    )
    assert should_reply_inbound_sms(SmsConfig(inbound_reply_mode="disabled"), "01012345678", "안녕하세요") == (
        False,
        "inbound_sms_disabled",
    )

    policy_all = SmsConfig(inbound_reply_mode="all", blocklist=["010-9999-0000"], ignore_shortcodes=True)
    assert should_reply_inbound_sms(policy_all, "01012345678", "상담 예약 문의드립니다.") == (True, "all_allowed")
    assert should_reply_inbound_sms(policy_all, "+82 10-1234-5678", "예약 시간 문의합니다.") == (True, "all_allowed")
    assert should_reply_inbound_sms(policy_all, "+821099990000", "문의") == (False, "blocklisted")

    # Shortcodes & non-010 numbers blocked when ignore_shortcodes=True
    for bad_num in ("1588-1234", "15881234", "114", "1234", "02-555-1234", "SKT"):
        assert should_reply_inbound_sms(policy_all, bad_num, "일반 안내 메시지입니다.") == (
            False,
            "shortcode_blocked",
        )

    assert should_reply_inbound_sms(
        SmsConfig(inbound_reply_mode="all", ignore_shortcodes=False),
        "1588-1234",
        "일반 안내 메시지입니다.",
    ) == (True, "all_allowed")

    # Empty & automated/OTP/verification messages blocked
    for empty_body in (None, "", "   "):
        assert should_reply_inbound_sms(policy_all, "01012345678", empty_body) == (False, "empty_body")

    for auto_body in (
        "[Web발신] 택배 배송 안내",
        "[WEB발신] 고객님 알림",
        "본인 인증번호는 [482910]입니다.",
        "Your OTP is 882910.",
        "보안코드 112233을 입력하세요.",
        "본인확인 절차를 완료해 주세요.",
    ):
        assert should_reply_inbound_sms(policy_all, "01012345678", auto_body) == (
            False,
            "filtered_automated_sms",
        )

    # Whitelist & non_contacts
    wl = SmsConfig(inbound_reply_mode="whitelist", allowlist=["+82 10-2222-3333"])
    assert should_reply_inbound_sms(wl, "01022223333", "상담 가능할까요?") == (True, "whitelisted")
    assert should_reply_inbound_sms(wl, "01044445555", "상담 가능할까요?") == (False, "not_in_allowlist")

    nc = SmsConfig(inbound_reply_mode="non_contacts")
    assert should_reply_inbound_sms(nc, "01055556666", "처음 연락드립니다.", "") == (True, "non_contact")
    assert should_reply_inbound_sms(nc, "01055556666", "처음 연락드립니다.", "지인") == (False, "known_contact")


async def test_store_sms_crud_dedup_conversation_and_counts(tmp_path: Path):
    store = CallStore(tmp_path / "sms.db")
    await store.initialize()
    try:
        now = datetime.now(timezone.utc)
        t_old = (now - timedelta(hours=2)).isoformat()
        t_recent_1 = (now - timedelta(minutes=20)).isoformat()
        t_recent_2 = (now - timedelta(minutes=10)).isoformat()
        t_recent_3 = (now - timedelta(minutes=5)).isoformat()

        in1 = await store.record_sms(
            bridge_sms_id=101,
            direction="inbound",
            remote_number="+82 10-1234-5678",
            contact_name="김민지",
            body="상담 예약 방법 알려주세요",
            status="received",
            policy_reason="all_allowed",
            created_at=t_recent_1,
        )
        assert in1.id is not None
        assert in1.remote_number == "01012345678"
        assert await store.has_bridge_sms_id(101) is True
        assert await store.has_bridge_sms_id(999) is False

        # Duplicate bridge_sms_id rejected by SQLite UNIQUE constraint
        with pytest.raises(sqlite3.IntegrityError):
            await store.record_sms(
                bridge_sms_id=101,
                direction="inbound",
                remote_number="01012345678",
                body="중복",
                status="received",
            )

        # Old outbound (>1h ago) should not be counted in 1h window
        await store.record_sms(
            direction="outbound",
            remote_number="01012345678",
            body="오래전 답장",
            status="sent",
            reply_to_sms_id=in1.id,
            created_at=t_old,
        )
        # Recent auto-reply
        await store.record_sms(
            direction="outbound",
            remote_number="01012345678",
            body="네, 예약은 https://example.com/booking 에서 가능합니다.",
            status="sent",
            reply_to_sms_id=in1.id,
            created_at=t_recent_2,
        )
        # Recent manual outbound (no reply_to_sms_id)
        await store.record_sms(
            direction="outbound",
            remote_number="01098765432",
            body="안내 문자입니다.",
            status="sent",
            created_at=t_recent_3,
        )
        # Failed outbound should not count toward sent limits
        await store.record_sms(
            direction="outbound",
            remote_number="01012345678",
            body="전송 실패 문자",
            status="failed",
            reply_to_sms_id=in1.id,
            created_at=t_recent_3,
        )

        cutoff = now - timedelta(hours=1)
        assert await store.count_outbound_sms_since(cutoff) == 2
        assert await store.count_replies_to_sender_since("+82-10-1234-5678", cutoff) == 1

        convo = await store.list_sms_conversation("+82 10-1234-5678", limit=10)
        assert [r.body for r in convo] == [
            "오래전 답장",
            "상담 예약 방법 알려주세요",
            "네, 예약은 https://example.com/booking 에서 가능합니다.",
            "전송 실패 문자",
        ]

        recent_out = await store.list_sms_messages(limit=10, direction="outbound")
        assert len(recent_out) == 4
        assert recent_out[0].remote_number in ("01012345678", "01098765432")
    finally:
        await store.close()


async def test_bridge_client_sms_endpoints_and_ws_event_parsing():
    ev_call = parse_bridge_event(
        {"event": "call_state", "state": "RINGING", "number": "01011112222", "direction": "inbound"}
    )
    assert isinstance(ev_call, CallEvent)
    assert ev_call.state == CallStateEnum.RINGING

    ev_sms = parse_bridge_event(
        {
            "event": "sms_received",
            "id": 42,
            "number": "010-2222-3333",
            "contact_name": "방문자",
            "body": "전화 상담 시간 문의합니다.",
            "timestamp_ms": 1733380000000,
        }
    )
    assert isinstance(ev_sms, SmsEvent)
    assert ev_sms.id == 42
    assert ev_sms.body == "전화 상담 시간 문의합니다."

    seen: list[tuple[str, str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sms/send":
            body = json.loads(request.content.decode("utf-8"))
            seen.append((request.method, request.url.path, body))
            return httpx.Response(200, json={"ok": True, "parts": 2, "phone_number": body["phone_number"], "error": None})
        if request.url.path == "/sms/inbox":
            seen.append((request.method, request.url.path, dict(request.url.params)))
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "since_id": 10,
                    "limit": 5,
                    "messages": [{"id": 11, "address": "01012345678", "body": "문의", "date_ms": 1000, "contact_name": ""}],
                },
            )
        return httpx.Response(404)

    client = Flip4UsbBridgeClient(BridgeConfig())
    client._http = httpx.AsyncClient(base_url=client.base_url, transport=httpx.MockTransport(handler))
    try:
        send_res = await client.send_sms("01012345678", "가" * 50)
        assert send_res["ok"] is True
        assert send_res["parts"] == 2

        inbox_res = await client.get_sms_inbox(since_id=10, limit=5)
        assert inbox_res["ok"] is True
        assert len(inbox_res["messages"]) == 1
        assert seen == [
            ("POST", "/sms/send", {"phone_number": "01012345678", "text": "가" * 50}),
            ("GET", "/sms/inbox", {"since_id": "10", "limit": "5"}),
        ]
    finally:
        await client.close()


async def test_sms_responder_persona_prompt_history_and_no_forbidden_word():
    persona = PersonaConfig()
    sys_prompt = build_sms_system_prompt(persona)
    assert "샘플 상담센터" in sys_prompt
    assert "담당자" in sys_prompt
    assert "02-0000-0000" in sys_prompt
    assert "010-0000-0000" in sys_prompt
    assert "https://example.com/booking" in sys_prompt
    assert "https://example.com/info" in sys_prompt
    assert "AI 상담 도우미" in sys_prompt
    assert "한꺼번에 쏟아내지 마세요" in sys_prompt
    assert "별도 줄" in sys_prompt
    assert "1~3문장" in sys_prompt
    assert "첫 응답" in sys_prompt
    assert "반복하지 말고" not in sys_prompt

    followup_prompt = build_sms_system_prompt(persona, has_prior_assistant_reply=True)
    assert "반복하지 말고" in followup_prompt

    captured: list[tuple[str, list[dict[str, str]]]] = []

    async def fake_llm(system_prompt: str, messages: list[dict[str, str]]) -> str:
        captured.append((system_prompt, messages))
        return (
            '  "안녕하세요, 샘플 상담센터 AI 상담 도우미입니다. '
            '어떤 도움이 필요하신지 편하게 말씀해 주세요.\n온라인 예약: https://example.com/booking"  '
        )

    responder = SmsResponder(persona, llm_fn=fake_llm)
    assert responder.max_reply_chars == 350

    # 1. First turn: no prior assistant reply -> first-turn intro rule, no repeat suppression
    first_reply = await responder.generate_reply(
        incoming_body="안녕하세요 상담원해요",
        history=[],
        sender_number="01012345678",
    )
    assert "AI 상담 도우미" in first_reply
    assert "\n온라인 예약: https://example.com/booking" in first_reply
    assert "https://example.com/booking에서" not in first_reply
    first_prompt, first_msgs = captured[0]
    assert "첫 응답" in first_prompt
    assert "반복하지 말고" not in first_prompt
    assert first_msgs == [{"role": "user", "content": "안녕하세요 상담원해요"}]

    # 2. Failed prior outbound must NOT count as prior assistant reply
    await responder.generate_reply(
        incoming_body="안녕하세요",
        history=[
            SmsRecord(id=1, direction="outbound", remote_number="01012345678", body="실패", status="failed"),
        ],
    )
    assert "첫 응답" in captured[1][0]
    assert "반복하지 말고" not in captured[1][0]

    # 3. Follow-up turn with prior sent assistant reply -> suppresses repeated greeting/intro
    history = [
        SmsRecord(id=1, direction="inbound", remote_number="01012345678", body="운영시간이 어떻게 되나요?", status="received"),
        SmsRecord(id=2, direction="outbound", remote_number="01012345678", body="평일 오전 9시부터 오후 6시까지입니다.", status="sent"),
        SmsRecord(id=3, direction="inbound", remote_number="01012345678", body="예약 링크 알려주세요.", status="received"),
    ]
    reply = await responder.generate_reply(
        incoming_body="예약 링크 알려주세요.",
        history=history,
        sender_number="01012345678",
        contact_name="김서연",
        current_sms_id=3,
    )
    assert "https://example.com/booking" in reply
    prompt_used, msgs_used = captured[2]
    assert "김서연 (01012345678)" in prompt_used
    assert "반복하지 말고" in prompt_used
    assert msgs_used == [
        {"role": "user", "content": "운영시간이 어떻게 되나요?"},
        {"role": "assistant", "content": "평일 오전 9시부터 오후 6시까지입니다."},
        {"role": "user", "content": "예약 링크 알려주세요."},
    ]


async def test_gateway_inbound_sms_flow_dedup_filters_and_rate_limits(tmp_path: Path):
    cfg = AppConfig(
        sms=SmsConfig(
            enabled=True,
            inbound_reply_mode="all",
            ignore_shortcodes=True,
            max_outbound_per_hour=3,
            max_replies_per_sender_per_hour=2,
        ),
        gateway=GatewayConfig(db_path=str(tmp_path / "sms_gw.db")),
    )
    phone = MockPhoneTransport()
    connector = _FakeSmsConnector()
    store = CallStore(tmp_path / "sms_gw.db")

    llm_calls: list[list[dict[str, str]]] = []

    async def fake_llm(_system_prompt: str, messages: list[dict[str, str]]) -> str:
        llm_calls.append(messages)
        return f"샘플 상담센터 AI 상담 도우미입니다. 안내 링크: https://example.com/booking (응답 #{len(llm_calls)})"

    responder = SmsResponder(cfg.persona, llm_fn=fake_llm)
    gateway = CallGateway(cfg, phone, connector, store, sms_responder=responder)

    await gateway.start(start_http_api=False)
    try:
        # 1. Valid inbound SMS -> auto-replied and stored with reply_to_sms_id
        await phone.push_event(
            SmsEvent(id=10, number="+82 10-1234-5678", contact_name="", body="전화 상담 예약 방법 문의합니다.")
        )
        await _wait_until(lambda: len(phone.sent_sms) == 1)
        assert phone.sent_sms[0]["phone_number"] == "01012345678"
        assert "https://example.com/booking" in phone.sent_sms[0]["text"]

        # 2. Duplicate bridge_sms_id=10 -> ignored, no extra DB row or send
        await phone.push_event(
            SmsEvent(id=10, number="+82 10-1234-5678", contact_name="", body="전화 상담 예약 방법 문의합니다.")
        )
        await asyncio.sleep(0.06)
        assert len(phone.sent_sms) == 1

        # 3. Shortcode & automated OTP -> stored as ignored, never replied
        await phone.push_event(SmsEvent(id=11, number="1588-1234", body="카드 결제 안내입니다."))
        await phone.push_event(SmsEvent(id=12, number="01077778888", body="[Web발신] 인증번호 994411"))
        await asyncio.sleep(0.05)
        await _wait_until(lambda: not gateway._sms_tasks)
        assert len(phone.sent_sms) == 1

        # 4. Second valid SMS from same sender -> allowed (per-sender count=2)
        await phone.push_event(SmsEvent(id=13, number="01012345678", body="지방에서도 전화 상담 가능한가요?"))
        await _wait_until(lambda: len(phone.sent_sms) == 2 and not gateway._sms_tasks)
        assert len(llm_calls[1]) == 3  # prior user + prior assistant + new user

        # 5. Third SMS from same sender -> blocked by max_replies_per_sender_per_hour=2
        await phone.push_event(SmsEvent(id=14, number="01012345678", body="추가 질문 있습니다."))
        await asyncio.sleep(0.05)
        await _wait_until(lambda: not gateway._sms_tasks)
        assert len(phone.sent_sms) == 2

        # 6. Different sender -> allowed (total outbound becomes 3 = max_outbound_per_hour)
        await phone.push_event(SmsEvent(id=15, number="01022223333", body="방문 상담 시간 알려주세요."))
        await _wait_until(lambda: len(phone.sent_sms) == 3 and not gateway._sms_tasks)

        # 7. Fourth overall reply from another sender -> blocked by max_outbound_per_hour=3
        await phone.push_event(SmsEvent(id=16, number="01033334444", body="상담 비용 문의합니다."))
        await asyncio.sleep(0.05)
        await _wait_until(lambda: not gateway._sms_tasks)
        assert len(phone.sent_sms) == 3

        all_msgs = await store.list_sms_messages(limit=50)
        by_bridge_id = {m.bridge_sms_id: m for m in all_msgs if m.bridge_sms_id is not None}
        assert set(by_bridge_id.keys()) == {10, 11, 12, 13, 14, 15, 16}
        assert by_bridge_id[11].status == "ignored" and by_bridge_id[11].policy_reason == "shortcode_blocked"
        assert by_bridge_id[12].status == "ignored" and by_bridge_id[12].policy_reason == "filtered_automated_sms"
        assert by_bridge_id[14].status == "ignored" and by_bridge_id[14].policy_reason == "rate_limit_sender_hourly"
        assert by_bridge_id[16].status == "ignored" and by_bridge_id[16].policy_reason == "rate_limit_hourly_total"

        outbound_msgs = [m for m in all_msgs if m.direction == "outbound"]
        assert len(outbound_msgs) == 3
        assert all(m.reply_to_sms_id is not None for m in outbound_msgs)
    finally:
        await gateway.stop()


async def test_in_call_send_sms_tool_and_call_control_limits(tmp_path: Path, monkeypatch):
    # 1. CallAssistant.send_sms_to_caller has no phone_number parameter and waits for send_sms_result
    sig = inspect.signature(CallAssistant.send_sms_to_caller)
    assert list(sig.parameters.keys()) == ["self", "context", "message"]

    published: list[tuple[bytes, bool, str]] = []
    fake_room_holder: list[_EventSmsRoom] = []

    async def fake_publish_data(payload: bytes, *, reliable: bool, topic: str) -> None:
        published.append((payload, reliable, topic))
        req = json.loads(payload.decode("utf-8"))
        ack = json.dumps(
            {
                "type": "send_sms_result",
                "call_id": req["call_id"],
                "request_id": req["request_id"],
                "ok": True,
                "error": "",
            },
            ensure_ascii=False,
        ).encode("utf-8")
        asyncio.get_running_loop().call_soon(
            fake_room_holder[0].emit,
            "data_received",
            SimpleNamespace(topic="call-control", data=ack),
        )

    fake_room = _EventSmsRoom(fake_publish_data)
    fake_room_holder.append(fake_room)
    fake_ctx = SimpleNamespace(room=fake_room)
    assistant = CallAssistant(instructions="테스트", ctx=fake_ctx, call_id="in-call-sms-1")  # type: ignore[arg-type]
    tool_res = await assistant.send_sms_to_caller(SimpleNamespace(), "예약 링크: https://example.com/booking")  # type: ignore[arg-type]
    assert tool_res == "문자를 발송했습니다."
    assert len(published) == 1
    assert published[0][1] is True
    assert published[0][2] == "call-control"
    sent_payload = json.loads(published[0][0].decode("utf-8"))
    assert sent_payload["type"] == "send_sms"
    assert sent_payload["call_id"] == "in-call-sms-1"
    assert sent_payload["text"] == "예약 링크: https://example.com/booking"
    assert str(uuid.UUID(sent_payload["request_id"])) == sent_payload["request_id"]

    # 2. LiveKitRoomSession forwards topic="call-control" send_sms packet (including request_id) to on_send_sms
    lk_sess = LiveKitRoomSession(ws_url="wss://example.test", token="tok", room_name="room-sms")
    forwarded: list[tuple[str, str, str]] = []

    class FakeLocalParticipant:
        async def publish_track(self, track: Any, opts: Any) -> None:
            return None

    async def noop_connect(*args: Any, **kwargs: Any) -> None:
        return None

    async def noop_disconnect() -> None:
        return None

    fake_lp = FakeLocalParticipant()
    monkeypatch.setattr(lk_sess._room, "connect", noop_connect)
    monkeypatch.setattr(lk_sess._room, "disconnect", noop_disconnect)
    monkeypatch.setattr(lk_sess._room, "_local_participant", fake_lp, raising=False)
    monkeypatch.setattr(type(lk_sess._room), "local_participant", property(lambda self: fake_lp))
    monkeypatch.setattr(gw_mod.rtc, "AudioSource", lambda sr, ch, **kw: SimpleNamespace(sr=sr, ch=ch, **kw))
    monkeypatch.setattr(
        gw_mod.rtc.LocalAudioTrack,
        "create_audio_track",
        staticmethod(lambda name, src: SimpleNamespace(name=name, src=src)),
    )

    async def noop_uplink(_pcm: bytes) -> None:
        return None

    async def noop_end(_reason: str) -> None:
        return None

    async def noop_flush() -> None:
        return None

    async def on_send_sms(cid: str, txt: str, req_id: str = "") -> None:
        forwarded.append((cid, txt, req_id))

    await lk_sess.connect(
        on_uplink_pcm=noop_uplink,
        on_end_call=noop_end,
        on_flush_uplink=noop_flush,
        on_send_sms=on_send_sms,
    )
    lk_sess._room.emit(
        "data_received",
        SimpleNamespace(
            topic="call-control",
            data=json.dumps(
                {
                    "type": "send_sms",
                    "call_id": "c-room-1",
                    "request_id": "req-room-1",
                    "text": "02-0000-0000",
                }
            ).encode("utf-8"),
        ),
    )
    await asyncio.sleep(0.02)
    assert forwarded == [("c-room-1", "02-0000-0000", "req-room-1")]
    await lk_sess.close()

    # 3. CallGateway enforces active caller number, call_id match, max_agent_sms_per_call, and emits send_sms_result
    cfg = AppConfig(
        inbound=InboundConfig(mode="all", ring_delay_sec=0.01),
        sms=SmsConfig(allow_agent_tool_send=True, max_agent_sms_per_call=2, max_outbound_per_hour=10),
        gateway=GatewayConfig(db_path=str(tmp_path / "call_sms.db")),
    )
    phone = MockPhoneTransport()
    connector = _FakeSmsConnector()
    store = CallStore(tmp_path / "call_sms.db")
    gateway = CallGateway(cfg, phone, connector, store)

    await gateway.start(start_http_api=False)
    try:
        await phone.push_event(
            CallEvent(
                state=CallStateEnum.RINGING,
                number="+82 10-8888-9999",
                contact_name="상담자",
                direction=CallDirection.INBOUND,
                call_id="in-call-sms-1",
            )
        )
        await _wait_until(lambda: len(connector.sessions) == 1 and gateway.active_call is not None)
        sess = connector.sessions[0]
        assert sess.on_send_sms is not None

        # Mismatched call_id rejected and emits ok=False ack
        await sess.on_send_sms("wrong-call-id", "잘못된 호출", "req-wrong")
        assert phone.sent_sms == []

        # Allowed sends up to max_agent_sms_per_call=2, strictly to active call's remote_number
        await sess.on_send_sms("in-call-sms-1", "예약 링크: https://example.com/booking", "req-1")
        await sess.on_send_sms("in-call-sms-1", "전화번호: 02-0000-0000", "req-2")
        # 3rd send blocked by max_agent_sms_per_call=2
        await sess.on_send_sms("in-call-sms-1", "세번째 문자 차단", "req-3")

        assert len(phone.sent_sms) == 2
        assert phone.sent_sms == [
            {"phone_number": "01088889999", "text": "예약 링크: https://example.com/booking"},
            {"phone_number": "01088889999", "text": "전화번호: 02-0000-0000"},
        ]
        sms_results = [p for p in sess.control_packets if p.get("type") == "send_sms_result"]
        assert sms_results == [
            {
                "type": "send_sms_result",
                "call_id": "wrong-call-id",
                "request_id": "req-wrong",
                "ok": False,
                "error": "call_id_mismatch",
            },
            {
                "type": "send_sms_result",
                "call_id": "in-call-sms-1",
                "request_id": "req-1",
                "ok": True,
                "error": "",
            },
            {
                "type": "send_sms_result",
                "call_id": "in-call-sms-1",
                "request_id": "req-2",
                "ok": True,
                "error": "",
            },
            {
                "type": "send_sms_result",
                "call_id": "in-call-sms-1",
                "request_id": "req-3",
                "ok": False,
                "error": "max_agent_sms_per_call_exceeded",
            },
        ]

        stored = await store.list_sms_messages(limit=10)
        assert len(stored) == 2
        assert all(m.related_call_id == "in-call-sms-1" for m in stored)
        assert all(m.remote_number == "01088889999" for m in stored)
        assert all(m.policy_reason == "agent_call_tool" for m in stored)

        assert sess.on_end_call is not None
        await sess.on_end_call("done")
        await _wait_until(lambda: gateway.active_call is None)
    finally:
        await gateway.stop()


async def test_gateway_http_and_mcp_sms_endpoints(tmp_path: Path):
    db_path = tmp_path / "http_mcp_sms.db"
    cfg = AppConfig(
        sms=SmsConfig(enabled=True, inbound_reply_mode="disabled", max_outbound_per_hour=2),
        gateway=GatewayConfig(host="127.0.0.1", port=0, db_path=str(db_path)),
    )
    phone = MockPhoneTransport()
    connector = _FakeSmsConnector()
    store = CallStore(db_path)
    gateway = CallGateway(cfg, phone, connector, store)

    await gateway.start(start_http_api=True)
    try:
        assert gateway.bound_port is not None
        base_url = f"http://127.0.0.1:{gateway.bound_port}"
        mcp = create_mcp_server(cfg, gateway_url=base_url)

        def _extract_json(result) -> dict[str, Any]:
            if getattr(result, "structured_content", None) is not None:
                return result.structured_content
            return json.loads(result.content[0].text)

        async with httpx.AsyncClient(base_url=base_url) as client:
            # Validation error on empty fields
            r_bad = await client.post("/sms/send", json={"phone_number": "", "text": ""})
            assert r_bad.status_code == 400

            # Send via HTTP API
            r_send = await client.post(
                "/sms/send",
                json={"phone_number": "010-1111-2222", "text": "안녕하세요 예약 안내드립니다."},
            )
            assert r_send.status_code == 200
            send_data = r_send.json()
            assert send_data["ok"] is True
            assert send_data["message"]["remote_number"] == "01011112222"

            # Policy GET & POST
            r_pol_get = await client.get("/sms/policy")
            assert r_pol_get.status_code == 200
            assert r_pol_get.json()["inbound_reply_mode"] == "disabled"

            r_pol_bad = await client.post("/sms/policy", json={"inbound_reply_mode": "invalid_mode"})
            assert r_pol_bad.status_code == 400

            r_pol_set = await client.post(
                "/sms/policy",
                json={"inbound_reply_mode": "whitelist", "allowlist": ["+82 10-3333-4444"]},
            )
            assert r_pol_set.status_code == 200
            assert r_pol_set.json()["inbound_reply_mode"] == "whitelist"
            assert r_pol_set.json()["allowlist"] == ["01033334444"]

            # Messages list HTTP
            r_msgs = await client.get("/sms/messages", params={"remote_number": "010-1111-2222", "direction": "outbound"})
            assert r_msgs.status_code == 200
            assert len(r_msgs.json()["messages"]) == 1

        # MCP tools end-to-end
        mcp_pol = _extract_json(await mcp.call_tool("get_sms_policy", {}))
        assert mcp_pol["inbound_reply_mode"] == "whitelist"

        mcp_upd = _extract_json(
            await mcp.call_tool(
                "set_sms_policy",
                {"inbound_reply_mode": "all", "ignore_shortcodes": True, "max_agent_sms_per_call": 3},
            )
        )
        assert mcp_upd["inbound_reply_mode"] == "all"
        assert mcp_upd["max_agent_sms_per_call"] == 3

        mcp_send = _extract_json(
            await mcp.call_tool("send_sms", {"phone_number": "010-5555-6666", "text": "MCP 문자 발송"})
        )
        assert mcp_send["ok"] is True
        assert len(phone.sent_sms) == 2

        mcp_list = _extract_json(await mcp.call_tool("list_sms", {"limit": 10}))
        assert len(mcp_list["messages"]) == 2

        # 3rd send exceeds max_outbound_per_hour=2 -> HTTP 429
        async with httpx.AsyncClient(base_url=base_url) as client:
            r_limit = await client.post(
                "/sms/send",
                json={"phone_number": "010-7777-8888", "text": "한도 초과 테스트"},
            )
            assert r_limit.status_code == 429
            assert r_limit.json()["error"] == "max_outbound_per_hour_exceeded"
    finally:
        await gateway.stop()


async def test_send_sms_to_caller_waits_for_result_success_failure_and_timeout():
    assert SEND_SMS_RESULT_TIMEOUT_SEC == 6.0

    # 1. Ignores unrelated request_id / call_id, returns success only on matching ok=True
    room_holder: list[_EventSmsRoom] = []
    mode_ref = ["ok"]

    async def fake_publish_data(payload: bytes, *, reliable: bool, topic: str) -> None:
        req = json.loads(payload.decode("utf-8"))
        loop = asyncio.get_running_loop()
        room = room_holder[0]
        if mode_ref[0] == "ok":
            wrong_req = json.dumps(
                {
                    "type": "send_sms_result",
                    "call_id": req["call_id"],
                    "request_id": "other-req",
                    "ok": False,
                    "error": "wrong_request",
                }
            ).encode("utf-8")
            wrong_call = json.dumps(
                {
                    "type": "send_sms_result",
                    "call_id": "other-call",
                    "request_id": req["request_id"],
                    "ok": False,
                    "error": "wrong_call",
                }
            ).encode("utf-8")
            right_ok = json.dumps(
                {
                    "type": "send_sms_result",
                    "call_id": req["call_id"],
                    "request_id": req["request_id"],
                    "ok": True,
                    "error": "",
                }
            ).encode("utf-8")
            loop.call_soon(room.emit, "data_received", SimpleNamespace(topic="call-control", data=wrong_req))
            loop.call_soon(room.emit, "data_received", SimpleNamespace(topic="call-control", data=wrong_call))
            loop.call_soon(room.emit, "data_received", SimpleNamespace(topic="call-control", data=right_ok))
        elif mode_ref[0] == "fail":
            fail_ack = json.dumps(
                {
                    "type": "send_sms_result",
                    "call_id": req["call_id"],
                    "request_id": req["request_id"],
                    "ok": False,
                    "error": "isms_unavailable",
                }
            ).encode("utf-8")
            loop.call_soon(room.emit, "data_received", SimpleNamespace(topic="call-control", data=fail_ack))

    room = _EventSmsRoom(fake_publish_data)
    room_holder.append(room)
    assistant = CallAssistant(
        instructions="테스트",
        ctx=SimpleNamespace(room=room),  # type: ignore[arg-type]
        call_id="call-ack-1",
        sms_result_timeout_sec=0.05,
    )

    res_ok = await assistant.send_sms_to_caller(SimpleNamespace(), "예약 링크 안내")  # type: ignore[arg-type]
    assert res_ok == "문자를 발송했습니다."

    mode_ref[0] = "fail"
    res_fail = await assistant.send_sms_to_caller(SimpleNamespace(), "예약 링크 안내")  # type: ignore[arg-type]
    assert res_fail == "문자 발송에 실패했습니다: isms_unavailable"
    assert "문자를 발송했습니다" not in res_fail

    mode_ref[0] = "timeout"
    res_timeout = await assistant.send_sms_to_caller(SimpleNamespace(), "예약 링크 안내")  # type: ignore[arg-type]
    assert res_timeout.startswith("문자 발송에 실패했습니다:")
    assert assistant._pending_sms_results == {}

    no_room_assistant = CallAssistant(instructions="테스트", ctx=None, call_id="call-no-room")
    res_no_room = await no_room_assistant.send_sms_to_caller(SimpleNamespace(), "안내")  # type: ignore[arg-type]
    assert res_no_room.startswith("문자 발송에 실패했습니다:")


async def test_gateway_on_agent_send_sms_emits_failure_result_on_bridge_error_and_exception(tmp_path: Path):
    cfg = AppConfig(
        inbound=InboundConfig(mode="all", ring_delay_sec=0.01),
        sms=SmsConfig(allow_agent_tool_send=True, max_agent_sms_per_call=2, max_outbound_per_hour=10),
        gateway=GatewayConfig(db_path=str(tmp_path / "sms_err.db")),
    )
    phone = MockPhoneTransport()
    connector = _FakeSmsConnector()
    store = CallStore(tmp_path / "sms_err.db")
    gateway = CallGateway(cfg, phone, connector, store)

    next_behavior: list[Any] = [{"ok": False, "error": "SmsManager NPE"}]

    async def fake_send_sms(phone_number: str, text: str) -> dict[str, Any]:
        behavior = next_behavior[0]
        if isinstance(behavior, Exception):
            raise behavior
        return behavior

    phone.send_sms = fake_send_sms  # type: ignore[method-assign]

    await gateway.start(start_http_api=False)
    try:
        await phone.push_event(
            CallEvent(
                state=CallStateEnum.RINGING,
                number="01012345678",
                contact_name="상담자",
                direction=CallDirection.INBOUND,
                call_id="call-err-1",
            )
        )
        await _wait_until(lambda: len(connector.sessions) == 1 and gateway.active_call is not None)
        sess = connector.sessions[0]
        assert sess.on_send_sms is not None

        res1 = await sess.on_send_sms("call-err-1", "안내 문자 1", "req-err-1")
        assert res1["ok"] is False
        assert gateway.active_call is not None
        assert gateway.active_call.agent_sms_sent == 0

        next_behavior[0] = RuntimeError("binder died")
        res2 = await sess.on_send_sms("call-err-1", "안내 문자 2", "req-err-2")
        assert res2["ok"] is False
        assert gateway.active_call.agent_sms_sent == 0

        sms_results = [p for p in sess.control_packets if p.get("type") == "send_sms_result"]
        assert sms_results == [
            {
                "type": "send_sms_result",
                "call_id": "call-err-1",
                "request_id": "req-err-1",
                "ok": False,
                "error": "SmsManager NPE",
            },
            {
                "type": "send_sms_result",
                "call_id": "call-err-1",
                "request_id": "req-err-2",
                "ok": False,
                "error": "binder died",
            },
        ]
    finally:
        await gateway.stop()


async def test_sms_responder_truncation_and_lms_transport_flow(tmp_path: Path):
    persona = PersonaConfig()
    default_responder = SmsResponder(persona)
    assert default_responder.max_reply_chars == 350

    # 1. Sentence-boundary truncation preserves whole sentences without cutting mid-word
    sentence = "샘플 상담센터 AI 상담 도우미입니다. 편하신 상담 방식을 알려주시면 안내해 드리겠습니다. "
    overlong_text = sentence * 9
    assert len(overlong_text) > 350

    async def fake_overlong_llm(_sys: str, _msgs: list[dict[str, str]]) -> str:
        return overlong_text

    overlong_responder = SmsResponder(persona, llm_fn=fake_overlong_llm)
    truncated = await overlong_responder.generate_reply(incoming_body="상담 문의합니다.")
    assert len(truncated) <= 350
    assert truncated.endswith(".")
    assert truncated == (sentence * 6) + "샘플 상담센터 AI 상담 도우미입니다."

    # 2. _clean_reply_text never splits a URL (e.g. at ".com") or cuts mid-word
    url_tail_text = (
        "전화 상담과 방문 상담 모두 예약제로 진행됩니다.\n"
        "온라인 예약: https://example.com/booking"
    )
    # Force cutoff inside the URL -> must cut cleanly at preceding newline/sentence
    cutoff_inside_url = len("전화 상담과 방문 상담 모두 예약제로 진행됩니다.\n온라인 예약: https://example.com/bo")
    cleaned_url_cut = _clean_reply_text(url_tail_text, cutoff_inside_url)
    assert cleaned_url_cut == "전화 상담과 방문 상담 모두 예약제로 진행됩니다."
    assert "example." not in cleaned_url_cut

    # No sentence/newline boundary -> falls back to whitespace boundary without cutting URL
    no_punct_text = "상담 안내는 홈페이지 확인 https://example.com/booking"
    cleaned_ws = _clean_reply_text(no_punct_text, len("상담 안내는 홈페이지 확인 https://example.co"))
    assert cleaned_ws == "상담 안내는 홈페이지 확인"

    concise_with_url = (
        "샘플 상담센터 AI 상담 도우미입니다. "
        "전화 상담과 방문 상담 중 편하신 방식을 알려주시면 안내해 드리겠습니다.\n"
        "온라인 예약: https://example.com/booking"
    )
    assert len(concise_with_url) <= 350

    async def fake_concise_llm(_sys: str, _msgs: list[dict[str, str]]) -> str:
        return concise_with_url

    concise_responder = SmsResponder(persona, llm_fn=fake_concise_llm)
    preserved = await concise_responder.generate_reply(incoming_body="예약 링크 알려주세요.")
    assert preserved == concise_with_url
    assert "https://example.com/booking" in preserved

    # 3. MockPhoneTransport routes <=80B to sms and >80B / >68 chars to single-part lms
    phone = MockPhoneTransport()
    short_res = await phone.send_sms("01011112222", "단문")
    assert short_res["transport"] == "sms"
    assert short_res["parts"] == 1
    assert short_res["method"] == "single_part:mock"

    lms_res = await phone.send_sms("01011112222", "가" * 41)  # 82 bytes CP949 > 80B
    assert lms_res["transport"] == "lms"
    assert lms_res["parts"] == 1
    assert lms_res["method"] == "lms:mock"

    ascii_lms_res = await phone.send_sms("01011112222", "a" * 69)  # 69 chars > 68 chars
    assert ascii_lms_res["transport"] == "lms"
    assert ascii_lms_res["parts"] == 1
    assert ascii_lms_res["method"] == "lms:mock"
    phone.sent_sms.clear()

    # 4. Flip4UsbBridgeClient preserves single lms transport/method and parts=1
    def lms_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sms/send":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "parts": 1,
                    "transport": "lms",
                    "phone_number": body["phone_number"],
                    "method": "lms:IMms.sendMessage",
                    "error": None,
                },
            )
        return httpx.Response(404)

    bridge_client = Flip4UsbBridgeClient(BridgeConfig())
    bridge_client._http = httpx.AsyncClient(
        base_url=bridge_client.base_url,
        transport=httpx.MockTransport(lms_handler),
    )
    try:
        res = await bridge_client.send_sms("01012345678", concise_with_url)
        assert res["ok"] is True
        assert res["parts"] == 1
        assert res["transport"] == "lms"
        assert res["method"] == "lms:IMms.sendMessage"
    finally:
        await bridge_client.close()

    # 5. CallGateway handles lms:IMms.sendMessage, lms:SmsManager.sendMultimediaMessage, and single_part:SmsManager.sendTextMessage
    cfg = AppConfig(
        inbound=InboundConfig(mode="all", ring_delay_sec=0.01),
        sms=SmsConfig(allow_agent_tool_send=True, max_agent_sms_per_call=2, max_outbound_per_hour=10),
        gateway=GatewayConfig(db_path=str(tmp_path / "lms_gw.db")),
    )
    bridge_responses = iter(
        [
            ("lms", "lms:IMms.sendMessage"),
            ("lms", "lms:SmsManager.sendMultimediaMessage"),
            ("sms", "single_part:SmsManager.sendTextMessage"),
        ]
    )

    async def fake_bridge_send(phone_number: str, text: str) -> dict[str, Any]:
        transport, method = next(bridge_responses)
        return {
            "ok": True,
            "parts": 1,
            "transport": transport,
            "phone_number": phone_number,
            "method": method,
            "error": None,
        }

    phone.send_sms = fake_bridge_send  # type: ignore[method-assign]
    connector = _FakeSmsConnector()
    store = CallStore(tmp_path / "lms_gw.db")
    gateway = CallGateway(cfg, phone, connector, store)

    await gateway.start(start_http_api=False)
    try:
        await phone.push_event(
            CallEvent(
                state=CallStateEnum.RINGING,
                number="01012345678",
                contact_name="방문자",
                direction=CallDirection.INBOUND,
                call_id="call-sp-1",
            )
        )
        await _wait_until(lambda: len(connector.sessions) == 1 and gateway.active_call is not None)
        sess = connector.sessions[0]
        assert sess.on_send_sms is not None

        agent_res = await sess.on_send_sms("call-sp-1", concise_with_url, "req-sp-1")
        assert agent_res["ok"] is True
        assert agent_res["bridge_response"]["transport"] == "lms"
        assert agent_res["bridge_response"]["method"] == "lms:IMms.sendMessage"
        assert agent_res["bridge_response"]["parts"] == 1

        status_code, manual_lms_res = await gateway.send_outbound_sms(
            phone_number="01012345678",
            text=concise_with_url,
            related_call_id="call-sp-1",
        )
        assert status_code == 200
        assert manual_lms_res["ok"] is True
        assert manual_lms_res["bridge_response"]["transport"] == "lms"
        assert manual_lms_res["bridge_response"]["method"] == "lms:SmsManager.sendMultimediaMessage"
        assert manual_lms_res["bridge_response"]["parts"] == 1

        status_code_sms, manual_sms_res = await gateway.send_outbound_sms(
            phone_number="01012345678",
            text="네 확인했습니다.",
            related_call_id="call-sp-1",
        )
        assert status_code_sms == 200
        assert manual_sms_res["ok"] is True
        assert manual_sms_res["bridge_response"]["transport"] == "sms"
        assert manual_sms_res["bridge_response"]["method"] == "single_part:SmsManager.sendTextMessage"
        assert manual_sms_res["bridge_response"]["parts"] == 1

        sms_results = [p for p in sess.control_packets if p.get("type") == "send_sms_result"]
        assert sms_results == [
            {
                "type": "send_sms_result",
                "call_id": "call-sp-1",
                "request_id": "req-sp-1",
                "ok": True,
                "error": "",
            }
        ]
    finally:
        await gateway.stop()


async def test_rcs_and_mms_sms_event_parsing_dedup_and_handling(tmp_path: Path):
    ev_legacy = parse_bridge_event(
        {
            "event": "sms_received",
            "id": 1,
            "number": "01012345678",
            "contact_name": "",
            "body": "단문 문의",
            "timestamp_ms": 1796459700000,
        }
    )
    assert isinstance(ev_legacy, SmsEvent)
    assert ev_legacy.id == 1
    assert ev_legacy.transport == "sms"

    ev_rcs = parse_bridge_event(
        {
            "event": "sms_received",
            "id": 1_000_000_001,
            "transport": "rcs",
            "number": "01012345678",
            "contact_name": "",
            "body": "네",
            "timestamp_ms": 1796459703492,
        }
    )
    assert isinstance(ev_rcs, SmsEvent)
    assert ev_rcs.id == 1_000_000_001
    assert ev_rcs.transport == "rcs"
    assert ev_rcs.body == "네"

    ev_mms = parse_bridge_event(
        {
            "event": "sms_received",
            "id": 2_000_000_010,
            "transport": "mms",
            "number": "01012345678",
            "contact_name": "",
            "body": "긴 한국어 LMS 본문입니다. 상담 가능 시간 문의드립니다.",
            "timestamp_ms": 1796387365000,
        }
    )
    assert isinstance(ev_mms, SmsEvent)
    assert ev_mms.id == 2_000_000_010
    assert ev_mms.transport == "mms"

    cfg = AppConfig(
        sms=SmsConfig(
            enabled=True,
            inbound_reply_mode="all",
            ignore_shortcodes=True,
            max_outbound_per_hour=10,
            max_replies_per_sender_per_hour=10,
        ),
        gateway=GatewayConfig(db_path=str(tmp_path / "rcs_mms_gw.db")),
    )
    phone = MockPhoneTransport()
    connector = _FakeSmsConnector()
    store = CallStore(tmp_path / "rcs_mms_gw.db")

    reply_idx = [0]

    async def fake_llm(_system_prompt: str, _messages: list[dict[str, str]]) -> str:
        reply_idx[0] += 1
        return f"샘플 상담센터 AI 상담 도우미입니다. 응답 #{reply_idx[0]}"

    responder = SmsResponder(cfg.persona, llm_fn=fake_llm)
    gateway = CallGateway(cfg, phone, connector, store, sms_responder=responder)

    await gateway.start(start_http_api=False)
    try:
        await phone.push_event(ev_legacy)
        await phone.push_event(ev_rcs)
        await phone.push_event(ev_mms)
        await _wait_until(lambda: len(phone.sent_sms) == 3 and not gateway._sms_tasks)

        assert await store.has_bridge_sms_id(1) is True
        assert await store.has_bridge_sms_id(1_000_000_001) is True
        assert await store.has_bridge_sms_id(2_000_000_010) is True

        # Re-push duplicates for RCS and MMS -> must be deduplicated without extra sends
        await phone.push_event(ev_rcs)
        await phone.push_event(ev_mms)
        await asyncio.sleep(0.06)
        await _wait_until(lambda: not gateway._sms_tasks)
        assert len(phone.sent_sms) == 3

        all_msgs = await store.list_sms_messages(limit=20)
        inbound_ids = {m.bridge_sms_id for m in all_msgs if m.direction == "inbound"}
        outbound_msgs = [m for m in all_msgs if m.direction == "outbound"]
        assert inbound_ids == {1, 1_000_000_001, 2_000_000_010}
        assert len(outbound_msgs) == 3
    finally:
        await gateway.stop()


async def test_sms_responder_injects_live_availability_context_and_falls_back_cleanly(monkeypatch):
    from flip4_call_agent import booking_client as bc_mod

    monkeypatch.setattr(bc_mod, "_now_in_tz", lambda tz: datetime(2026, 12, 7, 10, 0, tzinfo=tz))
    persona = PersonaConfig()
    seen_requests: list[str] = []
    prompts_captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        mode = request.url.params.get("mode", "phone")
        seen_requests.append(mode)
        slots = {"2026-12-07": ["10:30", "11:00"], "2026-12-08": ["14:00"]}
        return httpx.Response(
            200,
            json={
                "mode": mode,
                "timeZone": "Asia/Seoul",
                "from": "2026-12-07",
                "to": "2027-01-03",
                "days": slots,
            },
        )

    async def capture_llm(system_prompt: str, _messages: list[dict[str, str]]) -> str:
        prompts_captured.append(system_prompt)
        return "안내드립니다."

    client = BookingClient(
        BookingApiConfig(enabled=True, base_url="http://127.0.0.1:8080", cache_ttl_sec=0.0),
        transport=httpx.MockTransport(handler),
    )
    responder = SmsResponder(persona, llm_fn=capture_llm, booking_client=client)
    try:
        # 1. Visit availability query -> fetches only visit, injects [실시간 예약 가능 시간]
        await responder.generate_reply(incoming_body="내일 방문 상담 예약 가능 시간 알려주세요")
        assert seen_requests == ["visit"]
        assert "[실시간 예약 가능 시간]" in prompts_captured[0]
        assert "오늘 12월 7일(월) 기준 방문 상담 12월 8일(화) 가능 시간: 14:00" in prompts_captured[0]

        # 2. Both / ambiguous schedule query -> fetches phone and visit
        await responder.generate_reply(incoming_body="오늘 예약 가능한 일정 있나요?")
        assert seen_requests == ["visit", "phone", "visit"]
        assert "오늘 12월 7일(월) 기준 전화 상담 12월 7일(월) 가능 시간: 10:30, 11:00" in prompts_captured[1]
        assert "오늘 12월 7일(월) 기준 방문 상담 12월 7일(월) 가능 시간: 10:30, 11:00" in prompts_captured[1]

        # 3. Non-availability greeting -> skips API call entirely
        await responder.generate_reply(incoming_body="안녕하세요 위치가 어디인가요?")
        assert seen_requests == ["visit", "phone", "visit"]
        assert "[실시간 예약 가능 시간]" not in prompts_captured[2]
    finally:
        await client.aclose()

    # 4. Timeout / error during availability fetch falls back silently without breaking SMS reply
    def timeout_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout")

    failing_client = BookingClient(
        BookingApiConfig(enabled=True, base_url="https://example.com"),
        transport=httpx.MockTransport(timeout_handler),
    )
    fallback_prompts: list[str] = []

    async def capture_fallback_llm(system_prompt: str, _messages: list[dict[str, str]]) -> str:
        fallback_prompts.append(system_prompt)
        return "온라인 예약 페이지를 안내드립니다."

    failing_responder = SmsResponder(persona, llm_fn=capture_fallback_llm, booking_client=failing_client)
    try:
        reply = await failing_responder.generate_reply(incoming_body="내일 전화 상담 가능한가요?")
        assert reply == "온라인 예약 페이지를 안내드립니다."
        assert "[실시간 예약 가능 시간]" not in fallback_prompts[0]
    finally:
        await failing_client.aclose()
