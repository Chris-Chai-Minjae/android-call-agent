import asyncio
from collections.abc import Awaitable, Callable
import json
import logging
import math
from pathlib import Path
import socket
import struct
from types import SimpleNamespace
from typing import Any

import httpx
from livekit import rtc

from flip4_call_agent import livekit_gateway as gw_mod
from flip4_call_agent.audio_utils import SAMPLE_RATE, WebRtcEchoCanceller, encode_wire_frame, pcm16_rms, read_wire_frame, FrameType
from flip4_call_agent.config import AppConfig, BridgeConfig, GatewayConfig, InboundConfig, OutboundConfig
from flip4_call_agent.livekit_gateway import (
    CallGateway,
    LiveKitConnector,
    LiveKitRoomSession,
    LiveKitSession,
    _is_masked_or_empty_number,
)
from flip4_call_agent.phone_client import (
    CallDirection,
    CallEvent,
    CallStateEnum,
    Flip4UsbBridgeClient,
    MockPhoneTransport,
)
from flip4_call_agent.store import CallStore


class FakeLiveKitSession(LiveKitSession):
    def __init__(self, metadata: dict[str, Any], room_name: str = "") -> None:
        self.metadata = metadata
        self.room_name = room_name
        self.downlink_chunks: list[bytes] = []
        self.control_packets: list[dict[str, Any]] = []
        self.connected = False
        self.closed = False
        self.on_uplink_pcm: Callable[[bytes], Awaitable[None]] | None = None
        self.on_end_call: Callable[[str], Awaitable[None]] | None = None
        self.on_flush_uplink: Callable[[], Awaitable[None]] | None = None
        self.on_send_sms: Callable[[str, str], Awaitable[None]] | None = None

    async def connect(
        self,
        *,
        on_uplink_pcm: Callable[[bytes], Awaitable[None]],
        on_end_call: Callable[[str], Awaitable[None]],
        on_flush_uplink: Callable[[], Awaitable[None]],
        on_send_sms: Callable[[str, str], Awaitable[None]] | None = None,
    ) -> None:
        self.connected = True
        self.on_uplink_pcm = on_uplink_pcm
        self.on_end_call = on_end_call
        self.on_flush_uplink = on_flush_uplink
        self.on_send_sms = on_send_sms

    async def send_downlink_pcm(self, pcm_mono_16k: bytes) -> None:
        self.downlink_chunks.append(pcm_mono_16k)

    async def send_control(self, payload: dict[str, Any]) -> None:
        self.control_packets.append(dict(payload))

    async def close(self) -> None:
        self.closed = True


class FakeLiveKitConnector(LiveKitConnector):
    def __init__(self) -> None:
        self.sessions: list[FakeLiveKitSession] = []
        self.deleted_rooms: list[str] = []

    async def create_session(
        self,
        *,
        room_name: str,
        metadata: dict[str, Any],
        agent_name: str,
    ) -> LiveKitSession:
        sess = FakeLiveKitSession(metadata, room_name=room_name)
        self.sessions.append(sess)
        return sess

    async def delete_room(self, room_name: str) -> None:
        self.deleted_rooms.append(room_name)


async def _wait_until(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("Condition timed out")
        await asyncio.sleep(0.02)


async def test_inbound_disabled_ignores_ringing_call(tmp_path: Path):
    cfg = AppConfig(inbound=InboundConfig(mode="disabled", ring_delay_sec=0.01))
    phone = MockPhoneTransport()
    connector = FakeLiveKitConnector()
    store = CallStore(tmp_path / "calls.db")
    gateway = CallGateway(cfg, phone, connector, store)

    await gateway.start(start_http_api=False)
    try:
        await phone.push_event(
            CallEvent(
                state=CallStateEnum.RINGING,
                number="01012345678",
                direction=CallDirection.INBOUND,
                call_id="in-disabled-1",
            )
        )
        await asyncio.sleep(0.08)
        assert phone.answer_count == 0
        assert len(connector.sessions) == 0
        rec = await store.get_call("in-disabled-1")
        assert rec is not None and rec.status == "ignored"
    finally:
        await gateway.stop()


async def test_inbound_whitelist_audio_barge_in_and_end_call(tmp_path: Path):
    cfg = AppConfig(
        inbound=InboundConfig(mode="whitelist", allowlist=["01012345678"], ring_delay_sec=0.02),
        bridge=BridgeConfig(mute_mic_during_call=True),
    )
    phone = MockPhoneTransport()
    connector = FakeLiveKitConnector()
    store = CallStore(tmp_path / "calls.db")
    gateway = CallGateway(cfg, phone, connector, store)

    await gateway.start(start_http_api=False)
    try:
        await phone.push_event(
            CallEvent(
                state=CallStateEnum.RINGING,
                number="+82 10-1234-5678",
                contact_name="메인폰",
                direction=CallDirection.INBOUND,
                call_id="in-wl-1",
            )
        )
        await _wait_until(lambda: len(connector.sessions) == 1 and gateway.active_call is not None)
        assert phone.answer_count == 1
        assert phone.muted is True
        assert phone.stream_active is True

        sess = connector.sessions[0]
        assert sess.metadata["direction"] == "inbound"
        assert sess.metadata["caller_number"] == "01012345678"

        # Test bidirectional audio & barge-in flush
        await phone.push_downlink_pcm(b"\x01\x02" * 320)
        await _wait_until(lambda: len(sess.downlink_chunks) == 1)

        assert sess.on_uplink_pcm is not None
        await sess.on_uplink_pcm(b"\x03\x04" * 320)
        assert len(phone.uplink_frames) == 1

        assert sess.on_flush_uplink is not None
        await sess.on_flush_uplink()
        assert phone.flush_count == 1

        # Test agent end_call signal cleanly tears down and unmutes physical mic
        assert sess.on_end_call is not None
        await sess.on_end_call("conversation_done")
        await _wait_until(lambda: gateway.active_call is None)
        assert phone.hangup_count == 1
        assert phone.muted is False
        assert phone.mute_history == [True, False]
        assert phone.stream_active is False
        assert sess.closed is True

        rec = await store.get_call("in-wl-1")
        assert rec is not None and rec.status == "completed"
    finally:
        await gateway.stop()


async def test_mute_mic_during_call_false_default_skips_set_mute(tmp_path: Path):
    cfg = AppConfig(
        inbound=InboundConfig(mode="whitelist", allowlist=["01012345678"], ring_delay_sec=0.01),
    )
    assert cfg.bridge.mute_mic_during_call is False
    phone = MockPhoneTransport()
    connector = FakeLiveKitConnector()
    store = CallStore(tmp_path / "calls.db")
    gateway = CallGateway(cfg, phone, connector, store)

    await gateway.start(start_http_api=False)
    try:
        await phone.push_event(
            CallEvent(
                state=CallStateEnum.RINGING,
                number="01012345678",
                direction=CallDirection.INBOUND,
                call_id="in-nomute-1",
            )
        )
        await _wait_until(lambda: len(connector.sessions) == 1 and gateway.active_call is not None)
        assert phone.muted is False
        assert phone.mute_history == []

        sess = connector.sessions[0]
        assert sess.on_end_call is not None
        await sess.on_end_call("done")
        await _wait_until(lambda: gateway.active_call is None)
        assert phone.muted is False
        assert phone.mute_history == []

        rec = await store.get_call("in-nomute-1")
        assert rec is not None and rec.status == "completed"
    finally:
        await gateway.stop()


async def test_outbound_timeout_and_http_control_api(tmp_path: Path):
    cfg = AppConfig(
        inbound=InboundConfig(mode="disabled", max_call_duration_sec=300),
        outbound=OutboundConfig(mode="all"),
        gateway=GatewayConfig(host="127.0.0.1", port=0, auth_token="secret-tok"),
    )
    phone = MockPhoneTransport()
    connector = FakeLiveKitConnector()
    store = CallStore(tmp_path / "calls.db")
    gateway = CallGateway(cfg, phone, connector, store)

    await gateway.start(start_http_api=True)
    try:
        assert gateway.bound_port is not None
        base_url = f"http://127.0.0.1:{gateway.bound_port}"

        async with httpx.AsyncClient(base_url=base_url) as unauth_client:
            r_unauth = await unauth_client.get("/health")
            assert r_unauth.status_code == 401

        async with httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": "Bearer secret-tok"},
        ) as client:
            r_health = await client.get("/health")
            assert r_health.status_code == 200
            assert r_health.json()["gateway"]["inbound_policy"]["mode"] == "disabled"

            # Trigger outbound call via HTTP control API with short max_duration_sec=1
            # (Bypass min validator in Gateway HTTP endpoint? Gateway uses raw int!)
            r_out = await client.post(
                "/calls/outbound",
                json={
                    "phone_number": "010-5555-7777",
                    "purpose": "회의 일정 확인",
                    "context": "내일 오전 10시",
                    "max_duration_sec": 1,
                },
            )
            assert r_out.status_code == 200
            call_id = r_out.json()["call_id"]

            await _wait_until(lambda: len(connector.sessions) == 1 and gateway.active_call is not None)
            assert connector.sessions[0].metadata["direction"] == "outbound"
            assert connector.sessions[0].metadata["outbound_purpose"] == "회의 일정 확인"

            # Wait for 1s max_duration_sec watchdog to hang up automatically
            await _wait_until(lambda: gateway.active_call is None, timeout=3.0)
            assert phone.muted is False
            rec = await store.get_call(call_id)
            assert rec is not None and rec.status == "timed_out"

            r_pol = await client.put(
                "/policy/inbound",
                json={"mode": "whitelist", "allowlist": ["010-2222-3333"], "ring_delay_sec": 2},
            )
            assert r_pol.status_code == 200
            assert r_pol.json()["allowlist"] == ["01022223333"]
    finally:
        await gateway.stop()


async def test_bridge_client_set_audio_params_and_play_test_tone():
    seen_requests: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append((request.url.path, body))
        if request.url.path == "/audio/params":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "samsung_uplink_mode": body.get("samsung_uplink_mode", "translation_tx_mute"),
                    "applied_dsp_params": ["l_call_translation_mode=on"],
                    "audio_mode": 0,
                    "mic_muted": False,
                    "readback": {"get_parameters": ""},
                },
            )
        if request.url.path == "/audio/test_tone":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "mode": "probe" if body.get("allow_probe_mode") else "live_call",
                    "freq_hz": body["freq_hz"],
                    "duration_ms": body["duration_ms"],
                    "amplitude": body["amplitude"],
                    "frames_written": 60,
                    "bytes_written": 230400,
                    "rms": 0.247,
                    "peak": 11468,
                    "signal_power_peak_db": -12.1,
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    client = Flip4UsbBridgeClient(BridgeConfig())
    client._http = httpx.AsyncClient(
        base_url=client.base_url,
        transport=httpx.MockTransport(handler),
    )
    try:
        res_params = await client.set_audio_params(
            samsung_uplink_mode="translation_tx_mute",
            l_voice_tx_control_mode=1,
            mic_mute=None,
        )
        assert res_params["ok"] is True
        assert res_params["samsung_uplink_mode"] == "translation_tx_mute"

        res_tone = await client.play_test_tone(
            freq_hz=440,
            duration_ms=1200,
            amplitude=0.35,
            allow_probe_mode=True,
        )
        assert res_tone["ok"] is True
        assert res_tone["mode"] == "probe"
        assert res_tone["signal_power_peak_db"] == -12.1

        assert seen_requests == [
            ("/audio/params", {"samsung_uplink_mode": "translation_tx_mute", "l_voice_tx_control_mode": 1}),
            (
                "/audio/test_tone",
                {
                    "freq_hz": 440,
                    "duration_ms": 1200,
                    "amplitude": 0.35,
                    "allow_probe_mode": True,
                },
            ),
        ]
    finally:
        await client.close()


async def test_gateway_applies_samsung_uplink_mode_before_stream_and_logs_telemetry(tmp_path: Path, caplog):
    cfg = AppConfig(
        inbound=InboundConfig(mode="whitelist", allowlist=["01012345678"], ring_delay_sec=0.01),
        bridge=BridgeConfig(
            samsung_uplink_mode="screen_call",
            downlink_channel_mode="right",
            downlink_echo_suppress_mode="attenuate",
            echo_gate_hangover_ms=350,
        ),
        gateway=GatewayConfig(host="127.0.0.1", port=0),
    )
    phone = MockPhoneTransport()
    connector = FakeLiveKitConnector()
    store = CallStore(tmp_path / "calls.db")
    gateway = CallGateway(cfg, phone, connector, store)
    gateway._telemetry_interval_sec = 0.05

    with caplog.at_level(logging.INFO, logger=gw_mod.logger.name):
        await gateway.start(start_http_api=True)
        try:
            assert gateway.bound_port is not None
            base_url = f"http://127.0.0.1:{gateway.bound_port}"
            async with httpx.AsyncClient(base_url=base_url) as client:
                # Idle test-tone without allow_probe_mode -> 409
                r_idle = await client.post("/calls/test-tone", json={})
                assert r_idle.status_code == 409
                assert r_idle.json()["error"] == "no_active_call"

                # Idle test-tone with allow_probe_mode=true -> 200
                r_probe = await client.post(
                    "/calls/test-tone",
                    json={"allow_probe_mode": True, "duration_ms": 1200},
                )
                assert r_probe.status_code == 200
                assert r_probe.json()["mode"] == "probe"

                # Audio params endpoint
                r_ap = await client.post(
                    "/calls/audio-params",
                    json={
                        "samsung_uplink_mode": "screen_call",
                        "downlink_channel_mode": "left",
                        "downlink_echo_suppress_mode": "off",
                        "echo_gate_hangover_ms": 180,
                        "l_voice_tx_control_mode": 1,
                        "ignored_unknown_key": "nope",
                    },
                )
                assert r_ap.status_code == 200
                ap_json = r_ap.json()
                assert ap_json["samsung_uplink_mode"] == "screen_call"
                assert ap_json["downlink_channel_mode"] == "left"
                assert ap_json["downlink_echo_suppress_mode"] == "off"
                assert ap_json["echo_gate_hangover_ms"] == 180
                assert "ignored_unknown_key" not in ap_json["params"]

            phone.method_order.clear()
            await phone.push_event(
                CallEvent(
                    state=CallStateEnum.RINGING,
                    number="01012345678",
                    direction=CallDirection.INBOUND,
                    call_id="in-dsp-1",
                )
            )
            await _wait_until(lambda: len(connector.sessions) == 1 and gateway.active_call is not None)

            assert phone.method_order[:2] == ["set_audio_params", "start_audio_stream"]
            assert phone.audio_params_history[-1] == {
                "samsung_uplink_mode": "screen_call",
                "downlink_channel_mode": "right",
                "downlink_echo_suppress_mode": "attenuate",
                "echo_gate_hangover_ms": 350,
            }

            sess = connector.sessions[0]
            pcm_nonzero = struct.pack("<320h", *([12000] * 320))
            await phone.push_downlink_pcm(pcm_nonzero)
            await _wait_until(lambda: len(sess.downlink_chunks) == 1)

            assert sess.on_uplink_pcm is not None
            await sess.on_uplink_pcm(pcm_nonzero)
            await asyncio.sleep(0.12)

            assert gateway.active_call is not None
            assert gateway.active_call.uplink_stats.frames == 1
            assert gateway.active_call.uplink_stats.nonzero_frames == 1
            assert gateway.active_call.uplink_stats.peak == 12000
            assert gateway.active_call.downlink_stats.frames == 1
            assert gateway.active_call.downlink_stats.nonzero_frames == 1
            assert gateway.active_call.downlink_stats.peak == 12000

            snap = gateway.get_status_snapshot()
            assert snap["call"]["audio_telemetry"]["uplink"]["nonzero_frames"] == 1
            assert snap["call"]["audio_telemetry"]["downlink"]["nonzero_frames"] == 1

            assert sess.on_end_call is not None
            await sess.on_end_call("done")
            await _wait_until(lambda: gateway.active_call is None)
        finally:
            await gateway.stop()

    messages = [r.getMessage() for r in caplog.records]
    assert any("[in-dsp-1] Audio telemetry:" in m and "nonzero=1" in m for m in messages)
    assert any("[in-dsp-1] Call audio summary" in m and "peak=12000" in m for m in messages)


async def test_gateway_webrtc_aec_integration_and_isolation(tmp_path: Path, caplog):
    cfg = AppConfig(
        inbound=InboundConfig(mode="whitelist", allowlist=["01012345678"], ring_delay_sec=0.01),
        gateway=GatewayConfig(
            db_path=str(tmp_path / "calls.db"),
            aec_enabled=True,
            aec_stream_delay_ms=120,
        ),
    )
    phone = MockPhoneTransport()
    connector = FakeLiveKitConnector()
    store = CallStore(tmp_path / "calls.db")
    gateway = CallGateway(cfg, phone, connector, store)

    with caplog.at_level(logging.INFO, logger=gw_mod.logger.name):
        await gateway.start(start_http_api=False)
        try:
            await phone.push_event(
                CallEvent(
                    state=CallStateEnum.RINGING,
                    number="01012345678",
                    direction=CallDirection.INBOUND,
                    call_id="in-aec-1",
                )
            )
            await _wait_until(lambda: len(connector.sessions) == 1 and gateway.active_call is not None)
            first_aec = gateway.active_call.aec
            assert isinstance(first_aec, WebRtcEchoCanceller)

            sess = connector.sessions[0]
            assert sess.on_uplink_pcm is not None
            assert sess.on_flush_uplink is not None
            assert sess.on_end_call is not None

            # Synthesize 3s voice-band far-end + 120ms delayed 0.7x echo
            total_samples = SAMPLE_RATE * 3
            delay_samples = SAMPLE_RATE * 120 // 1000
            state = 1234
            far_samples: list[int] = []
            for i in range(total_samples):
                t = i / SAMPLE_RATE
                env = 0.5 + 0.5 * math.sin(2.0 * math.pi * 3.5 * t)
                f0 = 190.0 + 30.0 * math.sin(2.0 * math.pi * 1.7 * t)
                val = sum(
                    amp * math.sin(2.0 * math.pi * (f0 * h) * t + h)
                    for h, amp in ((1, 0.4), (2, 0.3), (3, 0.25), (5, 0.2), (9, 0.15))
                )
                state = (state * 1103515245 + 12345) & 0x7FFFFFFF
                noise = (state / 0x7FFFFFFF) - 0.5
                far_samples.append(max(-32768, min(32767, int(env * (0.7 * val + 0.35 * noise) * 14000))))
            echo_samples = [0] * delay_samples + [int(s * 0.7) for s in far_samples[:-delay_samples]]

            chunk_samples = 320  # 20ms
            sent_uplink: list[bytes] = []
            raw_echo_chunks: list[bytes] = []
            for start in range(0, total_samples, chunk_samples):
                up_bytes = struct.pack(f"<{chunk_samples}h", *far_samples[start : start + chunk_samples])
                dn_bytes = struct.pack(f"<{chunk_samples}h", *echo_samples[start : start + chunk_samples])
                sent_uplink.append(up_bytes)
                raw_echo_chunks.append(dn_bytes)
                await sess.on_uplink_pcm(up_bytes)
                await phone.push_downlink_pcm(dn_bytes)
                while len(sess.downlink_chunks) < len(raw_echo_chunks):
                    await asyncio.sleep(0)

            await _wait_until(lambda: len(sess.downlink_chunks) == len(raw_echo_chunks), timeout=5.0)
            # Original uplink PCM passed verbatim to phone
            assert phone.uplink_frames == sent_uplink

            # Converged tail (sec 2..3 = chunks 100..150) has strong ERLE >= 12 dB
            tail_in_rms = pcm16_rms(b"".join(raw_echo_chunks[100:]))
            tail_out_rms = pcm16_rms(b"".join(sess.downlink_chunks[100:]))
            erle_db = 20.0 * math.log10((tail_in_rms + 1e-12) / (tail_out_rms + 1e-12))
            assert erle_db >= 12.0, f"Expected >= 12 dB gateway ERLE, got {erle_db:.2f} dB"

            snap = gateway.get_status_snapshot()
            assert snap["call"]["audio_telemetry"]["aec"]["near_frames_10ms"] == 300
            assert snap["call"]["audio_telemetry"]["aec"]["far_frames_10ms"] == 300

            await sess.on_flush_uplink()
            assert phone.flush_count == 1

            await sess.on_end_call("done")
            await _wait_until(lambda: gateway.active_call is None)

            # Second call receives a completely fresh WebRtcEchoCanceller instance
            await phone.push_event(
                CallEvent(
                    state=CallStateEnum.RINGING,
                    number="01012345678",
                    direction=CallDirection.INBOUND,
                    call_id="in-aec-2",
                )
            )
            await _wait_until(lambda: len(connector.sessions) == 2 and gateway.active_call is not None)
            second_aec = gateway.active_call.aec
            assert isinstance(second_aec, WebRtcEchoCanceller)
            assert second_aec is not first_aec
            assert second_aec.near_frames_10ms == 0
            await connector.sessions[1].on_end_call("done")  # type: ignore[misc]
            await _wait_until(lambda: gateway.active_call is None)
        finally:
            await gateway.stop()

    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "[in-aec-1] Call audio summary" in m
        and "aec_enabled=True" in m
        and "near_in_max_rms=" in m
        and "near_out_max_rms=" in m
        for m in messages
    )


async def test_gateway_aec_disabled_passthrough(tmp_path: Path):
    cfg = AppConfig(
        inbound=InboundConfig(mode="whitelist", allowlist=["01012345678"], ring_delay_sec=0.01),
        gateway=GatewayConfig(db_path=str(tmp_path / "calls.db"), aec_enabled=False),
    )
    phone = MockPhoneTransport()
    connector = FakeLiveKitConnector()
    store = CallStore(tmp_path / "calls.db")
    gateway = CallGateway(cfg, phone, connector, store)

    await gateway.start(start_http_api=False)
    try:
        await phone.push_event(
            CallEvent(
                state=CallStateEnum.RINGING,
                number="01012345678",
                direction=CallDirection.INBOUND,
                call_id="in-no-aec",
            )
        )
        await _wait_until(lambda: len(connector.sessions) == 1 and gateway.active_call is not None)
        assert gateway.active_call.aec is None
        assert gateway.get_status_snapshot()["call"]["audio_telemetry"]["aec"] is None

        raw = struct.pack("<320h", *([8000] * 320))
        await phone.push_downlink_pcm(raw)
        await _wait_until(lambda: len(connector.sessions[0].downlink_chunks) == 1)
        assert connector.sessions[0].downlink_chunks[0] == raw

        await connector.sessions[0].on_end_call("done")  # type: ignore[misc]
        await _wait_until(lambda: gateway.active_call is None)
    finally:
        await gateway.stop()


async def test_livekit_room_session_cancels_pump_on_unsubscribe_and_resubscribe(monkeypatch, caplog):
    session = LiveKitRoomSession(ws_url="wss://example.test", token="tok", room_name="room-1")

    async def noop_connect(*args: Any, **kwargs: Any) -> None:
        return None

    async def noop_disconnect() -> None:
        return None

    class FakeLocalParticipant:
        async def publish_track(self, track: Any, opts: Any) -> None:
            return None

    monkeypatch.setattr(session._room, "connect", noop_connect)
    monkeypatch.setattr(session._room, "disconnect", noop_disconnect)
    monkeypatch.setattr(session._room, "_local_participant", FakeLocalParticipant(), raising=False)
    monkeypatch.setattr(type(session._room), "local_participant", property(lambda self: FakeLocalParticipant()))
    monkeypatch.setattr(gw_mod.rtc, "AudioSource", lambda sr, ch, **kw: SimpleNamespace(sr=sr, ch=ch, **kw))
    monkeypatch.setattr(
        gw_mod.rtc.LocalAudioTrack,
        "create_audio_track",
        staticmethod(lambda name, src: SimpleNamespace(name=name, src=src)),
    )

    canceled_sids: list[str] = []
    started_sids: list[str] = []

    async def fake_pump(track: Any, on_uplink_pcm: Any) -> None:
        started_sids.append(track.sid)
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            canceled_sids.append(track.sid)
            raise

    monkeypatch.setattr(session, "_pump_remote_audio", fake_pump)

    async def noop_uplink(pcm: bytes) -> None:
        return None

    async def noop_end(reason: str) -> None:
        return None

    async def noop_flush() -> None:
        return None

    with caplog.at_level(logging.INFO, logger=gw_mod.logger.name):
        await session.connect(
            on_uplink_pcm=noop_uplink,
            on_end_call=noop_end,
            on_flush_uplink=noop_flush,
        )

        participant = SimpleNamespace(identity="agent-1")
        track1 = SimpleNamespace(sid="TR_1", kind=rtc.TrackKind.KIND_AUDIO)
        pub1 = SimpleNamespace(sid="TR_1")
        session._room.emit("track_subscribed", track1, pub1, participant)
        await asyncio.sleep(0.02)
        assert session._source is not None and session._source.queue_size_ms == 200
        assert started_sids == ["TR_1"]
        assert "TR_1" in session._audio_tasks

        # Subscribing a new audio track cancels the previous pump immediately
        track2 = SimpleNamespace(sid="TR_2", kind=rtc.TrackKind.KIND_AUDIO)
        pub2 = SimpleNamespace(sid="TR_2")
        session._room.emit("track_subscribed", track2, pub2, participant)
        await asyncio.sleep(0.02)
        assert "TR_1" in canceled_sids
        assert "TR_1" not in session._audio_tasks
        assert "TR_2" in session._audio_tasks
        assert started_sids == ["TR_1", "TR_2"]

        # Unsubscribing TR_2 cancels its pump immediately
        session._room.emit("track_unsubscribed", track2, pub2, participant)
        await asyncio.sleep(0.02)
        assert "TR_2" in canceled_sids
        assert session._audio_tasks == {}

        await session.close()

    info_logs = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any("track_subscribed" in m and "agent-1" in m and "TR_1" in m for m in info_logs)
    assert any("track_unsubscribed" in m and "agent-1" in m and "TR_2" in m for m in info_logs)


async def test_bridge_client_audio_stream_tcp_nodelay_10ms_framing_and_downlink_drain(monkeypatch):
    received_frames: list[tuple[FrameType, bytes]] = []
    server_writer_ref: list[asyncio.StreamWriter] = []
    got_two_uplink = asyncio.Event()

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        server_writer_ref.append(writer)
        try:
            while True:
                ftype, payload = await read_wire_frame(reader)
                received_frames.append((ftype, payload))
                if ftype == FrameType.PCM_UPLINK and sum(1 for t, _ in received_frames if t == FrameType.PCM_UPLINK) >= 2:
                    got_two_uplink.set()
                if ftype == FrameType.CTRL_STOP_STREAM:
                    break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    client = Flip4UsbBridgeClient(
        BridgeConfig(host="127.0.0.1", control_port=18765, audio_port=port, auto_adb_forward=False)
    )
    try:
        # Stale pre-connect downlink frame must be drained on downlink_frames() entry
        client._downlink_queue.put_nowait(b"\x99" * 640)
        await client.start_audio_stream()

        sock = client._audio_writer.get_extra_info("socket")  # type: ignore[union-attr]
        assert sock is not None
        assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) != 0

        # 10ms chunk (320B) must flush immediately without waiting for 20ms accumulation
        pcm_10ms = b"\x11\x22" * 160
        await client.send_uplink_pcm(pcm_10ms)
        # 20ms chunk (640B) coalesces into a single wire frame
        pcm_20ms = b"\x33\x44" * 320
        await client.send_uplink_pcm(pcm_20ms)

        await asyncio.wait_for(got_two_uplink.wait(), timeout=2.0)
        uplink_payloads = [p for t, p in received_frames if t == FrameType.PCM_UPLINK]
        assert uplink_payloads == [pcm_10ms, pcm_20ms]

        fresh_downlink = b"\x55\x66" * 320
        assert server_writer_ref
        server_writer_ref[0].write(encode_wire_frame(FrameType.PCM_DOWNLINK, fresh_downlink))
        await server_writer_ref[0].drain()

        async def read_one_downlink() -> bytes:
            async for frame in client.downlink_frames():
                return frame
            raise AssertionError("downlink_frames ended early")

        got = await asyncio.wait_for(read_one_downlink(), timeout=2.0)
        assert got == fresh_downlink

        await client.stop_audio_stream()

        # Verify OSError from setsockopt does not break start_audio_stream()
        orig_open = asyncio.open_connection

        async def wrapped_open(*args: Any, **kwargs: Any):
            reader, writer = await orig_open(*args, **kwargs)
            real_get = writer.get_extra_info

            class BrokenSock:
                def setsockopt(self, *a: Any, **kw: Any) -> None:
                    raise OSError("not supported")

            monkeypatch.setattr(
                writer,
                "get_extra_info",
                lambda name, default=None: BrokenSock() if name == "socket" else real_get(name, default),
            )
            return reader, writer

        monkeypatch.setattr(asyncio, "open_connection", wrapped_open)
        await client.start_audio_stream()
        await client.close()
    finally:
        server.close()
        await server.wait_closed()


async def test_outbound_prewarm_and_call_active_signal(tmp_path: Path):
    cfg = AppConfig(
        outbound=OutboundConfig(mode="all"),
        gateway=GatewayConfig(db_path=str(tmp_path / "calls.db")),
    )
    phone = MockPhoneTransport()
    phone.auto_activate_on_dial = False
    connector = FakeLiveKitConnector()
    store = CallStore(tmp_path / "calls.db")
    gateway = CallGateway(cfg, phone, connector, store)

    await gateway.start(start_http_api=False)
    try:
        res = await gateway.initiate_outbound_call(
            phone_number="010-1234-5678",
            purpose="사전 예열 테스트",
        )
        call_id = res["call_id"]
        await _wait_until(lambda: len(connector.sessions) == 1 and connector.sessions[0].connected)

        pre_sess = connector.sessions[0]
        assert gateway.active_call is None
        assert pre_sess.metadata["prewarm"] is True
        assert pre_sess.control_packets == []

        await phone.push_event(
            CallEvent(
                state=CallStateEnum.ACTIVE,
                number="01012345678",
                direction=CallDirection.OUTBOUND,
                call_id=call_id,
            )
        )
        await _wait_until(lambda: gateway.active_call is not None)

        assert len(connector.sessions) == 1
        assert gateway.active_call is not None and gateway.active_call.lk_session is pre_sess
        assert pre_sess.control_packets == [{"type": "call_active", "call_id": call_id}]

        assert pre_sess.on_end_call is not None
        await pre_sess.on_end_call("done")
        await _wait_until(lambda: gateway.active_call is None)
        assert pre_sess.closed is True
    finally:
        await gateway.stop()


async def test_inbound_ringing_prewarm_and_call_active_signal(tmp_path: Path):
    cfg = AppConfig(
        inbound=InboundConfig(mode="all", ring_delay_sec=0.12),
        gateway=GatewayConfig(db_path=str(tmp_path / "calls.db")),
    )
    phone = MockPhoneTransport()
    connector = FakeLiveKitConnector()
    store = CallStore(tmp_path / "calls.db")
    gateway = CallGateway(cfg, phone, connector, store)

    await gateway.start(start_http_api=False)
    try:
        await phone.push_event(
            CallEvent(
                state=CallStateEnum.RINGING,
                number="01099998888",
                direction=CallDirection.INBOUND,
                call_id="in-prewarm-1",
            )
        )
        await _wait_until(lambda: len(connector.sessions) == 1 and connector.sessions[0].connected)
        assert phone.answer_count == 0
        assert gateway.active_call is None
        pre_sess = connector.sessions[0]
        assert pre_sess.metadata["prewarm"] is True
        assert pre_sess.control_packets == []

        # Duplicate RINGING event for same call must keep the active prewarm intact
        await phone.push_event(
            CallEvent(
                state=CallStateEnum.RINGING,
                number="01099998888",
                direction=CallDirection.INBOUND,
                call_id="in-prewarm-1",
            )
        )

        await _wait_until(lambda: gateway.active_call is not None, timeout=2.0)
        assert phone.answer_count == 1
        assert len(connector.sessions) == 1
        assert gateway.active_call is not None and gateway.active_call.lk_session is pre_sess
        assert pre_sess.control_packets == [{"type": "call_active", "call_id": "in-prewarm-1"}]

        assert pre_sess.on_end_call is not None
        await pre_sess.on_end_call("done")
        await _wait_until(lambda: gateway.active_call is None)
    finally:
        await gateway.stop()


async def test_prewarm_cleanup_on_cancel_idle_and_dial_failure(tmp_path: Path):
    cfg = AppConfig(
        inbound=InboundConfig(mode="all", ring_delay_sec=0.5),
        outbound=OutboundConfig(mode="all"),
        gateway=GatewayConfig(db_path=str(tmp_path / "calls.db")),
    )
    phone = MockPhoneTransport()
    phone.auto_activate_on_dial = False
    connector = FakeLiveKitConnector()
    store = CallStore(tmp_path / "calls.db")
    gateway = CallGateway(cfg, phone, connector, store)

    await gateway.start(start_http_api=False)
    try:
        # 1) Outbound disconnected/idle before ACTIVE
        out1 = await gateway.initiate_outbound_call(phone_number="01011112222", purpose="취소 테스트")
        await _wait_until(lambda: len(connector.sessions) == 1 and connector.sessions[0].connected)
        await phone.push_event(CallEvent(state=CallStateEnum.DISCONNECTED, call_id=out1["call_id"]))
        await phone.push_event(CallEvent(state=CallStateEnum.IDLE))
        await _wait_until(lambda: connector.sessions[0].closed and out1["room_name"] in connector.deleted_rooms)
        rec1 = await store.get_call(out1["call_id"])
        assert rec1 is not None and rec1.status == "canceled"

        # 2) Inbound caller hangs up during ring_delay_sec
        await phone.push_event(
            CallEvent(
                state=CallStateEnum.RINGING,
                number="01033334444",
                direction=CallDirection.INBOUND,
                call_id="in-cancel-1",
            )
        )
        await _wait_until(lambda: len(connector.sessions) == 2 and connector.sessions[1].connected)
        await phone.push_event(CallEvent(state=CallStateEnum.IDLE))
        await _wait_until(lambda: connector.sessions[1].closed and "call-in-cancel-1" in connector.deleted_rooms)
        assert phone.answer_count == 0

        # 3) Hangup during outbound dialing
        out2 = await gateway.initiate_outbound_call(phone_number="01044445555", purpose="강제 종료 테스트")
        await _wait_until(lambda: len(connector.sessions) == 3 and connector.sessions[2].connected)
        hangup_res = await gateway.hangup_current_call(end_reason="user_canceled")
        assert hangup_res["had_active_call"] is True
        assert connector.sessions[2].closed is True
        assert out2["room_name"] in connector.deleted_rooms

        # 4) phone.dial raises error after prewarm starts
        async def failing_dial(_number: str) -> dict[str, Any]:
            await asyncio.sleep(0)
            raise RuntimeError("bridge dial error")

        phone.dial = failing_dial  # type: ignore[method-assign]
        try:
            await gateway.initiate_outbound_call(phone_number="01055556666", purpose="발신 실패 테스트")
            raise AssertionError("Expected RuntimeError from failing_dial")
        except RuntimeError:
            pass
        assert len(connector.sessions) == 4
        assert connector.sessions[3].closed is True
        assert connector.sessions[3].room_name in connector.deleted_rooms
        assert len(connector.deleted_rooms) == 4
        recent = await store.list_recent_calls(limit=1)
        assert recent and recent[0].status == "dial_failed"
    finally:
        await gateway.stop()


async def test_direct_active_without_prewarm_backwards_compat(tmp_path: Path):
    cfg = AppConfig(
        inbound=InboundConfig(mode="all", ring_delay_sec=0.05),
        gateway=GatewayConfig(db_path=str(tmp_path / "calls.db")),
    )
    phone = MockPhoneTransport()
    connector = FakeLiveKitConnector()
    store = CallStore(tmp_path / "calls.db")
    gateway = CallGateway(cfg, phone, connector, store)

    await gateway.start(start_http_api=False)
    try:
        await phone.push_event(
            CallEvent(
                state=CallStateEnum.ACTIVE,
                number="01077778888",
                direction=CallDirection.INBOUND,
                call_id="in-direct-1",
            )
        )
        await _wait_until(lambda: len(connector.sessions) == 1 and gateway.active_call is not None)
        sess = connector.sessions[0]
        assert "prewarm" not in sess.metadata
        assert sess.control_packets == []
        assert sess.on_end_call is not None
        await sess.on_end_call("done")
        await _wait_until(lambda: gateway.active_call is None)
    finally:
        await gateway.stop()


async def test_livekit_room_session_send_control_and_late_participant_resend(monkeypatch):
    session = LiveKitRoomSession(ws_url="wss://example.test", token="tok", room_name="room-ctrl")
    published: list[tuple[bytes, dict[str, Any]]] = []

    class FakeLocalParticipant:
        async def publish_track(self, track: Any, opts: Any) -> None:
            return None

        async def publish_data(self, data: bytes, **kwargs: Any) -> None:
            published.append((data, kwargs))

    async def noop_connect(*args: Any, **kwargs: Any) -> None:
        return None

    async def noop_disconnect() -> None:
        return None

    fake_lp = FakeLocalParticipant()
    monkeypatch.setattr(session._room, "connect", noop_connect)
    monkeypatch.setattr(session._room, "disconnect", noop_disconnect)
    monkeypatch.setattr(session._room, "_local_participant", fake_lp, raising=False)
    monkeypatch.setattr(type(session._room), "local_participant", property(lambda self: fake_lp))
    monkeypatch.setattr(gw_mod.rtc, "AudioSource", lambda sr, ch, **kw: SimpleNamespace(sr=sr, ch=ch, **kw))
    monkeypatch.setattr(
        gw_mod.rtc.LocalAudioTrack,
        "create_audio_track",
        staticmethod(lambda name, src: SimpleNamespace(name=name, src=src)),
    )

    async def noop_uplink(pcm: bytes) -> None:
        return None

    async def noop_end(reason: str) -> None:
        return None

    async def noop_flush() -> None:
        return None

    await session.connect(
        on_uplink_pcm=noop_uplink,
        on_end_call=noop_end,
        on_flush_uplink=noop_flush,
    )
    await session.send_control({"type": "call_active", "call_id": "call-ctrl-1"})
    assert len(published) == 1
    assert json.loads(published[0][0].decode("utf-8")) == {"type": "call_active", "call_id": "call-ctrl-1"}
    assert published[0][1] == {"reliable": True, "topic": "call-control"}

    session._room.emit("participant_connected", SimpleNamespace(identity="agent-late"))
    await asyncio.sleep(0.02)
    assert len(published) == 2
    assert json.loads(published[1][0].decode("utf-8")) == {"type": "call_active", "call_id": "call-ctrl-1"}
    assert published[1][1] == {
        "reliable": True,
        "topic": "call-control",
        "destination_identities": ["agent-late"],
    }

    await session.close()


async def test_inbound_whitelist_preserves_number_when_active_masked(tmp_path: Path):
    assert _is_masked_or_empty_number("") is True
    assert _is_masked_or_empty_number("   ") is True
    assert _is_masked_or_empty_number("***********") is True
    assert _is_masked_or_empty_number("unknown") is True
    assert _is_masked_or_empty_number("01012345678") is False
    assert _is_masked_or_empty_number("+82 10-1234-5678") is False

    cfg = AppConfig(
        inbound=InboundConfig(mode="whitelist", allowlist=["01012345678"], ring_delay_sec=0.02),
        gateway=GatewayConfig(db_path=str(tmp_path / "calls.db")),
    )
    phone = MockPhoneTransport()
    phone.auto_activate_on_answer = False
    connector = FakeLiveKitConnector()
    store = CallStore(tmp_path / "calls.db")
    gateway = CallGateway(cfg, phone, connector, store)

    await gateway.start(start_http_api=False)
    try:
        await phone.push_event(
            CallEvent(
                state=CallStateEnum.RINGING,
                number="01012345678",
                contact_name="테스트 발신자",
                direction=CallDirection.INBOUND,
                call_id="call-666174fe",
            )
        )
        await _wait_until(
            lambda: len(connector.sessions) == 1
            and connector.sessions[0].connected
            and phone.answer_count == 1
        )
        assert gateway.active_call is None
        assert phone.hangup_count == 0
        pre_sess = connector.sessions[0]

        await phone.push_event(
            CallEvent(
                state=CallStateEnum.ACTIVE,
                number="***********",
                contact_name="",
                direction=CallDirection.INBOUND,
                call_id="call-666174fe",
            )
        )
        await _wait_until(lambda: gateway.active_call is not None)

        assert phone.hangup_count == 0
        assert len(connector.sessions) == 1
        assert gateway.active_call is not None
        assert gateway.active_call.call_id == "call-666174fe"
        assert gateway.active_call.remote_number == "01012345678"
        assert gateway.active_call.contact_name == "테스트 발신자"
        assert gateway.active_call.lk_session is pre_sess
        assert pre_sess.control_packets == [{"type": "call_active", "call_id": "call-666174fe"}]

        rec = await store.get_call("call-666174fe")
        assert rec is not None
        assert rec.status == "active"
        assert rec.remote_number == "01012345678"
        assert rec.contact_name == "테스트 발신자"

        assert pre_sess.on_send_sms is not None
        await pre_sess.on_send_sms("call-666174fe", "안내 문자 테스트")
        assert phone.sent_sms == [{"phone_number": "01012345678", "text": "안내 문자 테스트"}]

        assert pre_sess.on_end_call is not None
        await pre_sess.on_end_call("done")
        await _wait_until(lambda: gateway.active_call is None)
        assert phone.hangup_count == 1

        # Defense-in-depth: un-prewarmed ACTIVE event with masked number must still be rejected
        await phone.push_event(
            CallEvent(
                state=CallStateEnum.ACTIVE,
                number="***********",
                direction=CallDirection.INBOUND,
                call_id="call-unapproved",
            )
        )
        await _wait_until(lambda: phone.hangup_count == 2)
        assert gateway.active_call is None
    finally:
        await gateway.stop()


async def test_outbound_dry_run_safety_guardrails_and_policy_api(tmp_path: Path):
    cfg = AppConfig(
        outbound=OutboundConfig(mode="all", max_calls_per_hour=2, max_call_duration_sec=180),
        gateway=GatewayConfig(host="127.0.0.1", port=0, auth_token="gw-secret", db_path=str(tmp_path / "calls.db")),
    )
    phone = MockPhoneTransport()
    phone.auto_activate_on_dial = False
    connector = FakeLiveKitConnector()
    store = CallStore(tmp_path / "calls.db")
    gateway = CallGateway(cfg, phone, connector, store)

    await gateway.start(start_http_api=True)
    try:
        base_url = f"http://127.0.0.1:{gateway.bound_port}"
        async with httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": "Bearer gw-secret"},
        ) as client:
            # 1) dry_run=True produces no side effects (no dial, no LiveKit session, no DB record)
            r_dry = await client.post(
                "/calls/outbound",
                json={
                    "phone_number": "010-1111-2222",
                    "purpose": "예약 확인",
                    "context": "저녁 7시",
                    "max_duration_sec": 600,
                    "persona_mode": "personal",
                    "caller_identity": "김민수",
                    "dry_run": True,
                },
            )
            assert r_dry.status_code == 200
            dry_json = r_dry.json()
            assert dry_json["dry_run"] is True
            assert dry_json["allowed"] is True
            assert dry_json["phone_number"] == "01011112222"
            assert dry_json["persona_mode"] == "personal"
            assert dry_json["caller_identity"] == "김민수"
            assert dry_json["max_duration_sec"] == 180
            assert "김민수 대신 연락드린 AI 비서입니다" in dry_json["intro_preview"]
            assert phone.dialed_numbers == []
            assert connector.sessions == []
            assert await store.list_recent_calls() == []

            r_dry_anon = await client.post(
                "/calls/outbound",
                json={
                    "phone_number": "010-1111-2222",
                    "purpose": "문의",
                    "persona_mode": "personal",
                    "dry_run": True,
                },
            )
            assert r_dry_anon.status_code == 200
            assert r_dry_anon.json()["intro_preview"] == cfg.personal_persona.default_intro

            # 2) Policy blocks: emergency, 060, shortcode return 403
            for blocked_num, expected_reason in (
                ("112", "emergency_number_blocked"),
                ("060-700-1234", "paid_number_blocked"),
                ("1234", "shortcode_blocked"),
            ):
                r_blk = await client.post(
                    "/calls/outbound",
                    json={"phone_number": blocked_num, "purpose": "테스트", "persona_mode": "personal"},
                )
                assert r_blk.status_code == 403
                assert r_blk.json()["policy_reason"] == expected_reason
            assert phone.dialed_numbers == []

            # 3) GET/PUT /policy/outbound and immutable block_emergency_and_paid
            r_get = await client.get("/policy/outbound")
            assert r_get.status_code == 200
            assert r_get.json()["block_emergency_and_paid"] is True

            r_put = await client.put(
                "/policy/outbound",
                json={
                    "mode": "whitelist",
                    "allowlist": ["010-2222-3333", "010-3333-4444"],
                    "block_emergency_and_paid": False,
                    "default_persona_mode": "personal",
                },
            )
            assert r_put.status_code == 200
            assert r_put.json()["mode"] == "whitelist"
            assert r_put.json()["allowlist"] == ["01022223333", "01033334444"]
            assert r_put.json()["block_emergency_and_paid"] is True
            assert r_put.json()["default_persona_mode"] == "personal"

            r_not_wl = await client.post(
                "/calls/outbound",
                json={"phone_number": "010-9999-8888", "purpose": "차단 확인"},
            )
            assert r_not_wl.status_code == 403
            assert r_not_wl.json()["policy_reason"] == "not_in_allowlist"

            # Status snapshot includes outbound_policy
            r_status = await client.get("/calls/status")
            assert r_status.status_code == 200
            assert r_status.json()["outbound_policy"]["mode"] == "whitelist"

            # 4) Two real outbound calls succeed, 3rd hits hourly limit 429
            r_call1 = await client.post(
                "/calls/outbound",
                json={
                    "phone_number": "010-2222-3333",
                    "purpose": "개인 연락",
                    "caller_identity": "김민수",
                },
            )
            assert r_call1.status_code == 200
            c1 = r_call1.json()
            assert c1["persona_mode"] == "personal"
            assert c1["caller_identity"] == "김민수"
            await _wait_until(lambda: len(connector.sessions) == 1)
            meta1 = connector.sessions[0].metadata
            assert meta1["persona_mode"] == "personal"
            assert meta1["caller_identity"] == "김민수"
            assert meta1["personal_persona_config"]["default_intro"] == cfg.personal_persona.default_intro

            # Finish call 1 before starting call 2
            await client.post("/calls/hangup")
            await _wait_until(lambda: gateway.active_call is None)

            r_call2 = await client.post(
                "/calls/outbound",
                json={"phone_number": "010-3333-4444", "purpose": "두 번째 연락"},
            )
            assert r_call2.status_code == 200
            await client.post("/calls/hangup")

            # 3rd call exceeds max_calls_per_hour=2 -> 429
            r_call3 = await client.post(
                "/calls/outbound",
                json={"phone_number": "010-2222-3333", "purpose": "상한 초과"},
            )
            assert r_call3.status_code == 429
            assert r_call3.json()["policy_reason"] == "max_outbound_calls_per_hour_exceeded"
    finally:
        await gateway.stop()
