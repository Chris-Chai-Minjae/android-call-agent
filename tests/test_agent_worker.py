import asyncio
import json
import logging
import math
import time
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest
from livekit.agents import AgentServer
from openai.types.realtime.audio_transcription import AudioTranscription
from openai.types.realtime.realtime_audio_input_turn_detection import ServerVad
from openai.types.realtime.realtime_reasoning import RealtimeReasoning

from call_agent import agent_worker as aw_mod
from call_agent.agent_worker import (
    CallAssistant,
    CallSessionLifecycle,
    PersonalCallAssistant,
    _build_initial_greeting_instructions,
    build_system_instructions,
    build_voice_session,
    call_agent_session,
    extract_intake_fields,
    generate_call_summary,
    prewarm,
    server,
)
from call_agent.config import (
    AppConfig,
    BookingApiConfig,
    GatewayConfig,
    PersonaConfig,
    PersonalPersonaConfig,
    RealtimeConfig,
    STTConfig,
    VoicePipelineConfig,
)
from call_agent.booking_client import BookingClient
from call_agent.notifier import LocalLogNotifier
from call_agent.store import CallRecord, CallStore, TranscriptTurn


def test_agent_server_instance():
    assert isinstance(server, AgentServer)
    assert server.setup_fnc is prewarm
    assert server._num_idle_processes == 1
    assert math.isinf(server._load_threshold) and server._load_threshold == float("inf")


def test_build_system_instructions_inbound_and_outbound_guardrails():
    persona = PersonaConfig()
    inbound_prompt = build_system_instructions(
        {
            "direction": "inbound",
            "caller_number": "01012345678",
            "contact_name": "김대리",
        },
        persona,
    )
    assert "샘플 상담센터" in inbound_prompt
    assert "담당:담당자" in inbound_prompt
    assert "세종대로 100" in inbound_prompt
    assert "02-0000-0000" in inbound_prompt
    assert "010-0000-0000" in inbound_prompt
    assert "https://example.com/booking" in inbound_prompt
    assert "https://example.com/info" in inbound_prompt
    assert "AI 상담 도우미" in inbound_prompt
    assert "평일 09:00–18:00" in inbound_prompt
    assert "평일 10:00–17:00" in inbound_prompt
    assert "1~2문장 이내로 간결하게" in inbound_prompt
    assert "check_consultation_availability" in inbound_prompt
    assert "send_sms_to_caller" in inbound_prompt
    assert persona.out_of_scope_script in inbound_prompt
    assert "김대리 (01012345678)" in inbound_prompt
    for sensitive in ("주민등록번호", "계좌번호", "비밀번호", "신용카드", "인증번호(OTP)", "상세 집 주소", "실시간 위치", "송금", "결제"):
        assert sensitive in inbound_prompt
    assert "end_call" in inbound_prompt
    assert "질문·상담 예약 요청·음성 테스트를 진행 중일 때는 절대 `end_call`을 호출하지 마세요" in inbound_prompt
    assert "먼저 끝인사를 마친 다음에만 `end_call`을 호출하세요" in inbound_prompt
    assert "영어 단어" in inbound_prompt
    assert "실시간 전화 연결이 어렵고" in inbound_prompt
    assert len(inbound_prompt) <= 1800

    outbound_prompt = build_system_instructions(
        {
            "direction": "outbound",
            "caller_number": "01098765432",
            "outbound_purpose": "예약 일정 확인",
            "outbound_context": "금요일 오후 2시 방문 상담 확인",
        },
        persona,
    )
    assert persona.outbound_intro in outbound_prompt
    assert "예약 일정 확인" in outbound_prompt
    assert "금요일 오후 2시 방문 상담 확인" in outbound_prompt
    assert "계좌번호" in outbound_prompt
    assert "질문·상담 예약 요청·음성 테스트를 진행 중일 때는 절대 `end_call`을 호출하지 마세요" in outbound_prompt
    assert "먼저 감사 끝인사를 마친 다음에만 `end_call`을 호출하세요" in outbound_prompt
    assert "영어 단어" in outbound_prompt
    assert "실시간 전화 연결이 어렵고" in outbound_prompt
    assert len(outbound_prompt) <= 1800


async def test_call_assistant_check_consultation_availability_tool_success_and_fallback(monkeypatch):
    from datetime import datetime
    import httpx
    from call_agent import booking_client as bc_mod

    monkeypatch.setattr(bc_mod, "_now_in_tz", lambda tz: datetime(2026, 12, 7, 10, 0, tzinfo=tz))
    seen_modes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        mode = request.url.params.get("mode", "phone")
        seen_modes.append(mode)
        return httpx.Response(
            200,
            json={
                "mode": mode,
                "timeZone": "Asia/Seoul",
                "from": "2026-12-07",
                "to": "2027-01-03",
                "days": {
                    "2026-12-07": ["10:00", "11:00"],
                    "2026-12-08": ["15:00", "15:30"],
                },
            },
        )

    client = BookingClient(
        BookingApiConfig(enabled=True, base_url="http://127.0.0.1:8080"),
        transport=httpx.MockTransport(handler),
    )
    assistant = CallAssistant(
        instructions="테스트",
        ctx=None,
        call_id="call-avail-1",
        booking_client=client,
        booking_url="https://example.com/booking",
    )
    try:
        res_visit = await assistant.check_consultation_availability(None, mode="방문", date_hint="내일")  # type: ignore[arg-type]
        assert "오늘 12월 7일(월) 기준 방문 상담 12월 8일(화) 가능 시간: 15:00, 15:30" == res_visit

        res_phone = await assistant.check_consultation_availability(None, mode="phone", date_hint="오늘")  # type: ignore[arg-type]
        assert "오늘 12월 7일(월) 기준 전화 상담 12월 7일(월) 가능 시간: 10:00, 11:00" == res_phone
        assert seen_modes == ["visit", "phone"]
    finally:
        await client.aclose()

    # Failure / error fallback never raises
    def broken_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    failing_client = BookingClient(
        BookingApiConfig(enabled=True, base_url="https://example.com"),
        transport=httpx.MockTransport(broken_handler),
    )
    failing_assistant = CallAssistant(
        instructions="테스트",
        ctx=None,
        call_id="call-avail-err",
        booking_client=failing_client,
    )
    try:
        fallback = await failing_assistant.check_consultation_availability(None, mode="phone", date_hint="내일")  # type: ignore[arg-type]
        assert "https://example.com/booking" in fallback
    finally:
        await failing_client.aclose()

    # Disabled / no client fallback
    no_client_assistant = CallAssistant(instructions="테스트", ctx=None, call_id="call-avail-none")
    disabled_res = await no_client_assistant.check_consultation_availability(None, mode="visit")  # type: ignore[arg-type]
    assert "https://example.com/booking" in disabled_res


async def test_call_assistant_end_call_tool_without_room():
    assistant = CallAssistant(instructions="테스트", ctx=None, call_id="call-test", end_call_drain_sec=0.0)
    res = await assistant.end_call(None, "용건 완료")  # type: ignore[arg-type]
    assert assistant.end_requested_reason == "용건 완료"
    assert res == "통화를 종료했습니다."


async def test_call_assistant_end_call_waits_for_playout_then_publishes():
    events: list[str] = []
    published: list[tuple[bytes, bool, str]] = []

    async def fake_wait_for_playout() -> None:
        events.append("playout_start")
        await asyncio.sleep(0.03)
        events.append("playout_done")

    async def fake_publish_data(payload: bytes, *, reliable: bool, topic: str) -> None:
        events.append("publish_data")
        published.append((payload, reliable, topic))

    ctx = SimpleNamespace(room=SimpleNamespace(local_participant=SimpleNamespace(publish_data=fake_publish_data)))
    run_ctx = SimpleNamespace(wait_for_playout=fake_wait_for_playout)
    assistant = CallAssistant(
        instructions="테스트",
        ctx=ctx,  # type: ignore[arg-type]
        call_id="call-safe-end",
        end_call_drain_sec=0.02,
    )

    t0 = time.monotonic()
    res = await assistant.end_call(run_ctx, "정상 종료")  # type: ignore[arg-type]
    elapsed = time.monotonic() - t0

    assert res == "통화를 종료했습니다."
    assert assistant.end_requested_reason == "정상 종료"
    assert events == ["playout_start", "playout_done", "publish_data"]
    assert elapsed >= 0.04
    assert len(published) == 1
    payload_bytes, reliable, topic = published[0]
    assert reliable is True
    assert topic == "call-control"
    assert json.loads(payload_bytes.decode("utf-8")) == {
        "type": "end_call",
        "reason": "정상 종료",
        "call_id": "call-safe-end",
    }


async def test_call_assistant_end_call_compat_and_error_resilience():
    published: list[dict[str, object]] = []

    async def fake_publish_data(payload: bytes, *, reliable: bool, topic: str) -> None:
        published.append(json.loads(payload.decode("utf-8")))

    ctx = SimpleNamespace(room=SimpleNamespace(local_participant=SimpleNamespace(publish_data=fake_publish_data)))
    assistant = CallAssistant(
        instructions="테스트",
        ctx=ctx,  # type: ignore[arg-type]
        call_id="call-compat",
        end_call_drain_sec=0.0,
    )

    # 1) Mock context without wait_for_playout
    await assistant.end_call(SimpleNamespace(), "no_wait_attr")  # type: ignore[arg-type]
    # 2) Mock context with non-awaitable wait_for_playout
    await assistant.end_call(SimpleNamespace(wait_for_playout=lambda: None), "sync_wait")  # type: ignore[arg-type]

    # 3) Mock context whose wait_for_playout raises an exception
    async def failing_wait() -> None:
        raise RuntimeError("playout error")

    await assistant.end_call(SimpleNamespace(wait_for_playout=failing_wait), "wait_error")  # type: ignore[arg-type]

    assert [p["reason"] for p in published] == ["no_wait_attr", "sync_wait", "wait_error"]


def test_generate_call_summary_and_intake_extraction():
    turns = [
        TranscriptTurn(call_id="c1", speaker="agent", text="안녕하세요, 샘플 상담센터 AI 상담 도우미입니다."),
        TranscriptTurn(call_id="c1", speaker="caller", text="내일 오후 2시에 전화 상담 부탁드립니다. 저는 이서연입니다."),
    ]
    meta = {"direction": "inbound", "caller_number": "01012345678", "contact_name": ""}
    intake, follow_up = extract_intake_fields(meta, turns)
    assert intake.caller_name == "이서연"
    assert intake.callback_number == "01012345678"
    assert intake.consultation_type == "phone"
    assert intake.preferred_time is not None and "오후 2시" in intake.preferred_time
    assert intake.inquiry_category == "상담·예약 문의"
    assert follow_up is True

    summary, followup = generate_call_summary(
        {"direction": "inbound", "caller_number": "01012345678", "contact_name": "이서연"},
        turns,
        duration_sec=24.2,
    )
    assert "수신" in summary
    assert "이서연 (01012345678)" in summary
    assert "전화 상담 부탁드립니다" in summary
    assert "회신 연락 필요" in followup


async def test_finalize_call_self_in_background_tasks_no_recursion_error(tmp_path: Path, caplog):
    db_path = tmp_path / "calls.db"
    call_id = "out-recursion-check"
    store = CallStore(db_path)
    await store.initialize()
    await store.create_call(
        CallRecord(
            call_id=call_id,
            direction="outbound",
            remote_number="01012345678",
            purpose="테스트 통화",
            status="active",
            room_name=f"call-{call_id}",
        )
    )

    cfg = AppConfig()
    lifecycle = CallSessionLifecycle(
        call_id=call_id,
        direction="outbound",
        remote_number="01012345678",
        contact_name="",
        purpose="테스트 통화",
        metadata={"direction": "outbound", "caller_number": "01012345678", "outbound_purpose": "테스트 통화"},
        started_at_iso="2026-12-04T00:00:00Z",
        started_mono=time.monotonic(),
        cfg=cfg,
        store=store,
        secondary_notifier=LocalLogNotifier(),
    )

    with caplog.at_level(logging.INFO, logger=aw_mod.logger.name):
        lifecycle.on_conversation_item_added(
            SimpleNamespace(item=SimpleNamespace(role="assistant", text_content="안녕하세요 AI 비서입니다."))
        )
        lifecycle.on_conversation_item_added(
            SimpleNamespace(item=SimpleNamespace(role="user", text_content="네, 내일 오후 3시에 전화 주세요."))
        )
        # Spawns finalize into lifecycle.background_tasks so finalize awaits while inside background_tasks
        lifecycle.on_session_close(SimpleNamespace(reason="participant_disconnected"))
        assert len(lifecycle._finalize_tasks) == 1
        spawned_finalize = next(iter(lifecycle._finalize_tasks))
        assert spawned_finalize in lifecycle.background_tasks
        await spawned_finalize
        # Also verify subsequent shutdown callback invocation is a clean no-op
        await lifecycle.finalize("shutdown")

    log_messages = [rec.getMessage() for rec in caplog.records]
    assert f"[{call_id}] agent: 안녕하세요 AI 비서입니다." in log_messages
    assert f"[{call_id}] caller: 네, 내일 오후 3시에 전화 주세요." in log_messages

    verify_store = CallStore(db_path)
    await verify_store.initialize()
    try:
        detail = await verify_store.get_call_detail(call_id)
        assert detail is not None
        assert detail.status == "completed"
        assert detail.summary is not None and "테스트 통화" in detail.summary
        assert len(detail.turns) == 2
        assert detail.turns[0].speaker == "agent"
        assert detail.turns[1].speaker == "caller"
    finally:
        await verify_store.close()


async def test_build_voice_session_realtime_compat_without_deprecation_warnings(monkeypatch):
    rt_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    session_kwargs: list[dict[str, object]] = []
    fake_rt = SimpleNamespace(kind="realtime")
    real_agent_session = aw_mod.AgentSession

    def fake_realtime_model(*args, **kwargs):
        rt_calls.append((args, kwargs))
        return fake_rt

    def capture_agent_session(**kwargs):
        session_kwargs.append(kwargs)
        return real_agent_session(**kwargs)

    def fail_pipeline_component(*args, **kwargs):
        raise AssertionError("pipeline component should not be instantiated in realtime mode")

    monkeypatch.setattr(aw_mod, "RealtimeModel", fake_realtime_model)
    monkeypatch.setattr(aw_mod, "AgentSession", capture_agent_session)
    monkeypatch.setattr(aw_mod.cartesia, "TTS", fail_pipeline_component)
    monkeypatch.setattr(aw_mod.cartesia, "STT", fail_pipeline_component)
    monkeypatch.setattr(aw_mod.inference, "STT", fail_pipeline_component)
    monkeypatch.setattr(aw_mod.inference, "LLM", fail_pipeline_component)
    monkeypatch.setattr(aw_mod.silero.VAD, "load", fail_pipeline_component)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        session = build_voice_session(
            AppConfig(),
            preloaded_vad=SimpleNamespace(kind="unused_vad"),
        )

    dep_warnings = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert dep_warnings == []
    assert rt_calls == [
        (
            ("openai/gpt-realtime-2.1",),
            {
                "voice": "marin",
                "speed": 1.08,
                "reasoning": RealtimeReasoning(effort="minimal"),
                "turn_detection": ServerVad(
                    type="server_vad",
                    threshold=0.55,
                    prefix_padding_ms=250,
                    silence_duration_ms=260,
                    create_response=True,
                    interrupt_response=True,
                ),
                "input_audio_noise_reduction": "near_field",
                "input_audio_transcription": AudioTranscription(
                    model="gpt-4o-mini-transcribe",
                    language="ko",
                ),
            },
        )
    ]
    assert session_kwargs == [
        {
            "llm": fake_rt,
            "turn_handling": {"turn_detection": "realtime_llm"},
        }
    ]
    assert "stt" not in session_kwargs[0]
    assert "tts" not in session_kwargs[0]
    assert "vad" not in session_kwargs[0]
    assert session.llm is fake_rt
    assert session.stt is None
    assert session.tts is None
    assert session.turn_detection == "realtime_llm"

    no_nr_no_reason_cfg = AppConfig(
        voice_pipeline=VoicePipelineConfig(
            mode="realtime",
            realtime=RealtimeConfig(
                speed=1.0,
                vad_threshold=0.82,
                silence_duration_ms=550,
                prefix_padding_ms=300,
                noise_reduction="none",
                reasoning_effort=None,
                transcription_model="",
            ),
        )
    )
    build_voice_session(no_nr_no_reason_cfg)
    assert rt_calls[-1][1] == {
        "voice": "marin",
        "speed": 1.0,
        "turn_detection": ServerVad(
            type="server_vad",
            threshold=0.82,
            prefix_padding_ms=300,
            silence_duration_ms=550,
            create_response=True,
            interrupt_response=True,
        ),
    }

    google_cfg = AppConfig(
        voice_pipeline=VoicePipelineConfig(
            mode="realtime",
            realtime=RealtimeConfig(
                model="google/gemini-3.8-live",
                voice="Kore",
                vad_threshold=0.7,
                silence_duration_ms=400,
            ),
        )
    )
    build_voice_session(google_cfg)
    assert rt_calls[-1] == (
        ("google/gemini-3.8-live",),
        {
            "voice": "Kore",
            "turn_detection": ServerVad(
                type="server_vad",
                threshold=0.7,
                prefix_padding_ms=250,
                silence_duration_ms=400,
                create_response=True,
                interrupt_response=True,
            ),
        },
    )


async def test_build_voice_session_default_pipeline_turn_handling_without_deprecation_warnings(monkeypatch):
    stt_calls: list[dict[str, object]] = []
    llm_calls: list[dict[str, object]] = []
    vad_calls: list[dict[str, object]] = []

    def fake_inf_stt(**kwargs):
        stt_calls.append(kwargs)
        return SimpleNamespace(kind="stt", **kwargs)

    def fake_inf_llm(**kwargs):
        llm_calls.append(kwargs)
        return SimpleNamespace(kind="llm", **kwargs)

    def fake_vad_load(**kwargs):
        vad_calls.append(kwargs)
        return SimpleNamespace(kind="vad", **kwargs)

    def fail_realtime(*args, **kwargs):
        raise AssertionError("RealtimeModel should not be called in pipeline mode")

    monkeypatch.setattr(aw_mod, "RealtimeModel", fail_realtime)
    monkeypatch.setattr(aw_mod.cartesia, "TTS", lambda **kwargs: SimpleNamespace(kind="tts", **kwargs))
    monkeypatch.setattr(aw_mod.inference, "STT", fake_inf_stt)
    monkeypatch.setattr(aw_mod.inference, "LLM", fake_inf_llm)
    monkeypatch.setattr(aw_mod.silero.VAD, "load", fake_vad_load)

    cfg = AppConfig(voice_pipeline=VoicePipelineConfig(mode="pipeline"))
    assert cfg.voice_pipeline.mode == "pipeline"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        session = build_voice_session(cfg)

    dep_warnings = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert dep_warnings == []
    assert stt_calls == [
        {
            "model": "deepgram/nova-3",
            "language": "ko",
            "sample_rate": 16000,
            "extra_kwargs": {"mip_opt_out": True},
        }
    ]
    assert llm_calls == [
        {
            "model": "google/gemma-4-31b-it",
            "extra_kwargs": {"temperature": 0.3},
        }
    ]
    assert vad_calls == [
        {
            "min_speech_duration": 0.15,
            "min_silence_duration": 0.35,
            "activation_threshold": 0.65,
            "sample_rate": 16000,
        }
    ]
    assert session.turn_detection == "vad"
    assert session.options.endpointing["mode"] == "fixed"
    assert session.options.endpointing["min_delay"] == 0.15
    assert session.options.endpointing["max_delay"] == 1.5
    assert session.options.preemptive_generation["enabled"] is True
    assert session.options.preemptive_generation["preemptive_tts"] is False
    assert session.options.interruption["enabled"] is True
    assert session.options.interruption["min_duration"] == 0.6
    assert session.options.interruption["min_words"] == 2
    assert session.options.interruption["false_interruption_timeout"] == 1.5
    assert session.options.interruption["resume_false_interruption"] is True


async def test_build_voice_session_cartesia_and_non_deepgram_stt_variants(monkeypatch):
    cartesia_calls: list[dict[str, object]] = []
    inf_calls: list[dict[str, object]] = []

    monkeypatch.setattr(aw_mod.cartesia, "TTS", lambda **kwargs: SimpleNamespace(kind="tts", **kwargs))
    monkeypatch.setattr(
        aw_mod.cartesia,
        "STT",
        lambda **kwargs: (cartesia_calls.append(kwargs), SimpleNamespace(kind="cartesia_stt", **kwargs))[1],
    )
    monkeypatch.setattr(
        aw_mod.inference,
        "STT",
        lambda **kwargs: (inf_calls.append(kwargs), SimpleNamespace(kind="inf_stt", **kwargs))[1],
    )
    monkeypatch.setattr(aw_mod.inference, "LLM", lambda **kwargs: SimpleNamespace(kind="llm", **kwargs))
    monkeypatch.setattr(aw_mod.silero.VAD, "load", lambda **kwargs: SimpleNamespace(kind="vad", **kwargs))

    cfg_cartesia = AppConfig(voice_pipeline=VoicePipelineConfig(mode="pipeline"))
    cfg_cartesia.voice_pipeline.stt = STTConfig(provider="cartesia", model="ink-whisper", language="ko")
    build_voice_session(cfg_cartesia)
    assert len(cartesia_calls) == 1
    assert cartesia_calls[0]["model"] == "ink-whisper"
    assert inf_calls == []

    cfg_other_inf = AppConfig(voice_pipeline=VoicePipelineConfig(mode="pipeline"))
    cfg_other_inf.voice_pipeline.stt = STTConfig(
        provider="livekit_inference",
        model="assemblyai/universal-streaming",
        language="ko",
    )
    build_voice_session(cfg_other_inf)
    assert len(inf_calls) == 1
    assert "extra_kwargs" not in inf_calls[0]


async def test_prewarm_skips_silero_vad_in_realtime_mode(monkeypatch):
    load_calls: list[dict[str, object]] = []

    def fake_load(**kwargs):
        load_calls.append(kwargs)
        return SimpleNamespace(kind="unexpected_vad")

    monkeypatch.setattr(aw_mod.silero.VAD, "load", fake_load)
    monkeypatch.setattr(aw_mod, "load_config", lambda: AppConfig(voice_pipeline=VoicePipelineConfig(mode="realtime")))

    proc = SimpleNamespace(userdata={})
    prewarm(proc)  # type: ignore[arg-type]
    assert load_calls == []
    assert "vad" not in proc.userdata


async def test_prewarm_reuses_vad_without_reloading(monkeypatch):
    load_calls: list[dict[str, object]] = []
    fake_vad = SimpleNamespace(kind="prewarmed_vad")

    def fake_load(**kwargs):
        load_calls.append(kwargs)
        return fake_vad

    pipeline_cfg = AppConfig(voice_pipeline=VoicePipelineConfig(mode="pipeline"))
    monkeypatch.setattr(aw_mod.silero.VAD, "load", fake_load)
    monkeypatch.setattr(aw_mod.cartesia, "TTS", lambda **kwargs: SimpleNamespace(kind="tts", **kwargs))
    monkeypatch.setattr(aw_mod.inference, "STT", lambda **kwargs: SimpleNamespace(kind="stt", **kwargs))
    monkeypatch.setattr(aw_mod.inference, "LLM", lambda **kwargs: SimpleNamespace(kind="llm", **kwargs))
    monkeypatch.setattr(aw_mod, "load_config", lambda: pipeline_cfg)

    proc = SimpleNamespace(userdata={})
    prewarm(proc)  # type: ignore[arg-type]
    assert proc.userdata["vad"] is fake_vad
    assert len(load_calls) == 1
    assert load_calls[0]["activation_threshold"] == 0.65
    assert load_calls[0]["min_speech_duration"] == 0.15
    assert load_calls[0]["min_silence_duration"] == 0.35

    session = build_voice_session(pipeline_cfg, preloaded_vad=proc.userdata["vad"])
    assert session.vad is fake_vad
    assert len(load_calls) == 1


async def test_flush_uplink_only_sent_when_agent_speaking(tmp_path: Path, caplog):
    store = CallStore(tmp_path / "calls.db")
    await store.initialize()
    try:
        lifecycle = CallSessionLifecycle(
            call_id="call-flush-gate",
            direction="outbound",
            remote_number="01012345678",
            contact_name="",
            purpose="테스트",
            metadata={"direction": "outbound"},
            started_at_iso="2026-12-04T00:00:00Z",
            started_mono=time.monotonic(),
            cfg=AppConfig(),
            store=store,
            secondary_notifier=LocalLogNotifier(),
        )

        flushed = 0

        async def fake_flush() -> None:
            nonlocal flushed
            flushed += 1

        with caplog.at_level(logging.INFO, logger=aw_mod.logger.name):
            # initializing -> not sent
            assert lifecycle.on_user_state_changed(
                SimpleNamespace(old_state="listening", new_state="speaking"), fake_flush
            ) is False

            # listening / thinking / idle -> not sent
            for state in ("listening", "thinking", "idle"):
                lifecycle.on_agent_state_changed(SimpleNamespace(old_state="initializing", new_state=state))
                assert lifecycle.on_user_state_changed(
                    SimpleNamespace(old_state="listening", new_state="speaking"), fake_flush
                ) is False

            # speaking -> sent!
            lifecycle.on_agent_state_changed(SimpleNamespace(old_state="thinking", new_state="speaking"))
            assert lifecycle.on_user_state_changed(
                SimpleNamespace(old_state="listening", new_state="speaking"), fake_flush
            ) is True
            await asyncio.sleep(0.02)

        assert flushed == 1
        logs = [r.getMessage() for r in caplog.records]
        assert any("agent_state_changed: thinking -> speaking" in m for m in logs)
        assert any("user_state_changed: listening -> speaking" in m and "flush_uplink=True" in m for m in logs)
    finally:
        await store.close()


@pytest.mark.parametrize("mode", ["pipeline", "realtime"])
@pytest.mark.parametrize("direction", ["outbound", "inbound"])
async def test_call_agent_session_initial_greeting_interruptions_by_mode(
    mode: str,
    direction: str,
    tmp_path: Path,
    monkeypatch,
    caplog,
):
    cfg = AppConfig(
        gateway=GatewayConfig(db_path=str(tmp_path / f"{mode}_{direction}.db")),
        voice_pipeline=VoicePipelineConfig(mode=mode),  # type: ignore[arg-type]
    )
    reply_calls: list[dict[str, object]] = []
    start_calls: list[dict[str, object]] = []
    shutdown_callbacks: list[object] = []

    class FakeInput:
        def __init__(self) -> None:
            self.audio_enabled = True
            self.history: list[bool] = []

        def set_audio_enabled(self, enabled: bool) -> None:
            self.audio_enabled = enabled
            self.history.append(enabled)

    class FakeSession:
        def __init__(self) -> None:
            self.input = FakeInput()
            self.audio_enabled_during_reply: bool | None = None

        def on(self, event_name: str):
            def decorator(fn):
                return fn
            return decorator

        async def start(self, **kwargs):
            start_calls.append(kwargs)

        async def generate_reply(self, **kwargs):
            self.audio_enabled_during_reply = self.input.audio_enabled
            reply_calls.append(kwargs)

    class FakeRoom:
        def __init__(self, name: str) -> None:
            self.name = name
            self.metadata = ""
            self.local_participant = SimpleNamespace(publish_data=self._publish_data)

        async def _publish_data(self, *args, **kwargs):
            return None

    class FakeCtx:
        def __init__(self) -> None:
            self.job = SimpleNamespace(
                metadata=json.dumps(
                    {
                        "call_id": f"call-{direction}-1",
                        "direction": direction,
                        "caller_number": "01012345678",
                    }
                )
            )
            self.room = FakeRoom(f"room-{direction}-1")
            self.proc = SimpleNamespace(userdata={"vad": SimpleNamespace(kind="prewarmed_vad")})

        async def connect(self) -> None:
            return None

        def add_shutdown_callback(self, cb) -> None:
            shutdown_callbacks.append(cb)

    fake_session = FakeSession()
    monkeypatch.setattr(aw_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(aw_mod, "build_voice_session", lambda *_args, **_kwargs: fake_session)

    ctx = FakeCtx()
    with caplog.at_level(logging.WARNING):
        try:
            await call_agent_session(ctx)  # type: ignore[arg-type]
        finally:
            for cb in shutdown_callbacks:
                await cb("test_cleanup")  # type: ignore[misc]

    assert len(start_calls) == 1
    assert len(reply_calls) == 1
    assert fake_session.input.history == [False, True]
    assert fake_session.audio_enabled_during_reply is False
    assert fake_session.input.audio_enabled is True
    assert not any("allow_interruptions" in r.getMessage() for r in caplog.records)
    if mode == "pipeline":
        assert reply_calls[0]["allow_interruptions"] is False
    else:
        assert "allow_interruptions" not in reply_calls[0]
    assert isinstance(reply_calls[0]["instructions"], str)
    if direction == "outbound":
        assert "1~2문장" in reply_calls[0]["instructions"]
        assert "4~5초 이내" in reply_calls[0]["instructions"]
        assert "샘플 상담센터 AI 비서" in reply_calls[0]["instructions"]


class _EventFakeRoom:
    def __init__(self, name: str) -> None:
        self.name = name
        self.metadata = ""
        self.local_participant = SimpleNamespace(publish_data=self._publish_data)
        self._handlers: dict[str, list[object]] = {}

    def on(self, event_name: str, fn=None):
        def _register(cb):
            self._handlers.setdefault(event_name, []).append(cb)
            return cb

        if fn is not None:
            return _register(fn)
        return _register

    def emit(self, event_name: str, *args) -> None:
        for cb in list(self._handlers.get(event_name, [])):
            cb(*args)  # type: ignore[operator]

    async def _publish_data(self, *args, **kwargs):
        return None


@pytest.mark.parametrize("mode", ["realtime", "pipeline"])
async def test_call_agent_session_prewarm_waits_for_call_active_and_protects_greeting(
    mode: str,
    tmp_path: Path,
    monkeypatch,
):
    db_path = tmp_path / f"prewarm_{mode}.db"
    cfg = AppConfig(
        gateway=GatewayConfig(db_path=str(db_path)),
        voice_pipeline=VoicePipelineConfig(mode=mode),  # type: ignore[arg-type]
    )
    started_event = asyncio.Event()
    reply_started_event = asyncio.Event()
    release_reply_event = asyncio.Event()
    reply_calls: list[dict[str, object]] = []
    shutdown_callbacks: list[object] = []

    class FakeInput:
        def __init__(self) -> None:
            self.audio_enabled = True
            self.history: list[bool] = []

        def set_audio_enabled(self, enabled: bool) -> None:
            self.audio_enabled = enabled
            self.history.append(enabled)

    class FakeSession:
        def __init__(self) -> None:
            self.input = FakeInput()
            self.audio_enabled_during_reply: bool | None = None
            self._handlers: dict[str, list[object]] = {}

        def on(self, event_name: str):
            def decorator(fn):
                self._handlers.setdefault(event_name, []).append(fn)
                return fn
            return decorator

        async def start(self, **kwargs):
            started_event.set()

        async def generate_reply(self, **kwargs):
            self.audio_enabled_during_reply = self.input.audio_enabled
            reply_calls.append(kwargs)
            reply_started_event.set()
            await release_reply_event.wait()

    class FakeCtx:
        def __init__(self) -> None:
            self.job = SimpleNamespace(
                metadata=json.dumps(
                    {
                        "call_id": f"call-prewarm-{mode}",
                        "direction": "outbound",
                        "caller_number": "01012345678",
                        "outbound_purpose": "사전 예열 검증",
                        "prewarm": True,
                    }
                )
            )
            self.room = _EventFakeRoom(f"room-prewarm-{mode}")
            self.proc = SimpleNamespace(userdata={"vad": SimpleNamespace(kind="prewarmed_vad")})

        async def connect(self) -> None:
            return None

        def add_shutdown_callback(self, cb) -> None:
            shutdown_callbacks.append(cb)

    fake_session = FakeSession()
    monkeypatch.setattr(aw_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(aw_mod, "build_voice_session", lambda *_args, **_kwargs: fake_session)

    ctx = FakeCtx()
    task = asyncio.create_task(call_agent_session(ctx))  # type: ignore[arg-type]
    try:
        await asyncio.wait_for(started_event.wait(), timeout=2.0)
        await asyncio.sleep(0.05)
        # During prewarm, audio input is detached and greeting has NOT fired yet
        assert fake_session.input.audio_enabled is False
        assert fake_session.input.history == [False]
        assert reply_calls == []

        # Wrong call_id packet must be ignored
        ctx.room.emit(
            "data_received",
            SimpleNamespace(
                topic="call-control",
                data=json.dumps({"type": "call_active", "call_id": "other-call"}).encode("utf-8"),
            ),
        )
        await asyncio.sleep(0.03)
        assert reply_calls == []

        # Matching call_active triggers greeting immediately
        ctx.room.emit(
            "data_received",
            SimpleNamespace(
                topic="call-control",
                data=json.dumps({"type": "call_active", "call_id": f"call-prewarm-{mode}"}).encode("utf-8"),
            ),
        )
        await asyncio.wait_for(reply_started_event.wait(), timeout=2.0)
        assert fake_session.audio_enabled_during_reply is False
        assert fake_session.input.audio_enabled is False
        if mode == "pipeline":
            assert reply_calls[0]["allow_interruptions"] is False
        else:
            assert "allow_interruptions" not in reply_calls[0]

        release_reply_event.set()
        await asyncio.wait_for(task, timeout=2.0)

        # Immediately after greeting completes, full-duplex barge-in input is enabled
        assert fake_session.input.history == [False, True]
        assert fake_session.input.audio_enabled is True
    finally:
        release_reply_event.set()
        if not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                pass
        for cb in shutdown_callbacks:
            await cb("test_cleanup")  # type: ignore[misc]


async def test_call_agent_session_prewarm_closed_before_active_skips_greeting_and_finalize(
    tmp_path: Path,
    monkeypatch,
):
    db_path = tmp_path / "prewarm_closed.db"
    cfg = AppConfig(gateway=GatewayConfig(db_path=str(db_path)))
    started_event = asyncio.Event()
    reply_calls: list[dict[str, object]] = []
    shutdown_callbacks: list[object] = []

    class FakeInput:
        def __init__(self) -> None:
            self.audio_enabled = True
            self.history: list[bool] = []

        def set_audio_enabled(self, enabled: bool) -> None:
            self.audio_enabled = enabled
            self.history.append(enabled)

    class FakeSession:
        def __init__(self) -> None:
            self.input = FakeInput()

        def on(self, event_name: str):
            def decorator(fn):
                return fn
            return decorator

        async def start(self, **kwargs):
            started_event.set()

        async def generate_reply(self, **kwargs):
            reply_calls.append(kwargs)

    class FakeCtx:
        def __init__(self) -> None:
            self.job = SimpleNamespace(
                metadata=json.dumps(
                    {
                        "call_id": "call-prewarm-canceled",
                        "direction": "inbound",
                        "caller_number": "01012345678",
                        "prewarm": True,
                    }
                )
            )
            self.room = _EventFakeRoom("room-prewarm-canceled")
            self.proc = SimpleNamespace(userdata={})

        async def connect(self) -> None:
            return None

        def add_shutdown_callback(self, cb) -> None:
            shutdown_callbacks.append(cb)

    fake_session = FakeSession()
    monkeypatch.setattr(aw_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(aw_mod, "build_voice_session", lambda *_args, **_kwargs: fake_session)

    ctx = FakeCtx()
    task = asyncio.create_task(call_agent_session(ctx))  # type: ignore[arg-type]
    await asyncio.wait_for(started_event.wait(), timeout=2.0)
    ctx.room.emit("disconnected", "room_deleted")
    await asyncio.wait_for(task, timeout=2.0)
    for cb in shutdown_callbacks:
        await cb("room_deleted")  # type: ignore[misc]

    assert reply_calls == []
    assert fake_session.input.audio_enabled is False
    assert fake_session.input.history == [False]

    verify_store = CallStore(db_path)
    await verify_store.initialize()
    try:
        assert await verify_store.get_call("call-prewarm-canceled") is None
    finally:
        await verify_store.close()


async def test_call_agent_session_prewarm_timeout_fallback(tmp_path: Path, monkeypatch):
    cfg = AppConfig(gateway=GatewayConfig(db_path=str(tmp_path / "prewarm_timeout.db")))
    reply_calls: list[dict[str, object]] = []
    shutdown_callbacks: list[object] = []

    class FakeInput:
        def __init__(self) -> None:
            self.audio_enabled = True
            self.history: list[bool] = []

        def set_audio_enabled(self, enabled: bool) -> None:
            self.audio_enabled = enabled
            self.history.append(enabled)

    class FakeSession:
        def __init__(self) -> None:
            self.input = FakeInput()

        def on(self, event_name: str):
            def decorator(fn):
                return fn
            return decorator

        async def start(self, **kwargs):
            return None

        async def generate_reply(self, **kwargs):
            reply_calls.append(kwargs)

    class FakeCtx:
        def __init__(self) -> None:
            self.job = SimpleNamespace(
                metadata=json.dumps(
                    {
                        "call_id": "call-prewarm-timeout",
                        "direction": "inbound",
                        "caller_number": "01012345678",
                        "prewarm": True,
                    }
                )
            )
            self.room = _EventFakeRoom("room-prewarm-timeout")
            self.proc = SimpleNamespace(userdata={})

        async def connect(self) -> None:
            return None

        def add_shutdown_callback(self, cb) -> None:
            shutdown_callbacks.append(cb)

    fake_session = FakeSession()
    monkeypatch.setattr(aw_mod, "PREWARM_CALL_ACTIVE_TIMEOUT_SEC", 0.05)
    monkeypatch.setattr(aw_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(aw_mod, "build_voice_session", lambda *_args, **_kwargs: fake_session)

    ctx = FakeCtx()
    try:
        await asyncio.wait_for(call_agent_session(ctx), timeout=2.0)  # type: ignore[arg-type]
    finally:
        for cb in shutdown_callbacks:
            await cb("test_cleanup")  # type: ignore[misc]

    assert len(reply_calls) == 1
    assert fake_session.input.history == [False, True]
    assert fake_session.input.audio_enabled is True


async def test_lifecycle_logs_eou_to_speaking_ms_and_metrics_collected(tmp_path: Path, caplog):
    store = CallStore(tmp_path / "calls.db")
    await store.initialize()
    try:
        lifecycle = CallSessionLifecycle(
            call_id="call-latency-metrics",
            direction="inbound",
            remote_number="01012345678",
            contact_name="",
            purpose="",
            metadata={"direction": "inbound"},
            started_at_iso="2026-12-05T00:00:00Z",
            started_mono=time.monotonic(),
            cfg=AppConfig(),
            store=store,
            secondary_notifier=LocalLogNotifier(),
        )

        async def noop_flush() -> None:
            return None

        with caplog.at_level(logging.INFO, logger=aw_mod.logger.name):
            lifecycle.on_user_state_changed(
                SimpleNamespace(old_state="listening", new_state="speaking"), noop_flush
            )
            lifecycle.on_user_state_changed(
                SimpleNamespace(old_state="speaking", new_state="listening"), noop_flush
            )
            await asyncio.sleep(0.02)
            lifecycle.on_agent_state_changed(SimpleNamespace(old_state="thinking", new_state="speaking"))
            # Subsequent speaking transition without new user EOU must not duplicate latency log
            lifecycle.on_agent_state_changed(SimpleNamespace(old_state="listening", new_state="speaking"))

            lifecycle.on_metrics_collected(
                SimpleNamespace(
                    metrics=SimpleNamespace(
                        type="llm_metrics",
                        ttft=0.21,
                        duration=0.45,
                        prompt_tokens=100,
                        completion_tokens=20,
                        reasoning_tokens=0,
                        tokens_per_second=44.4,
                        cancelled=False,
                    )
                )
            )
            lifecycle.on_metrics_collected(
                SimpleNamespace(
                    metrics=SimpleNamespace(
                        type="tts_metrics",
                        ttfb=0.14,
                        duration=0.9,
                        audio_duration=1.2,
                        characters_count=18,
                        cancelled=False,
                    )
                )
            )
            lifecycle.on_metrics_collected(
                SimpleNamespace(
                    metrics=SimpleNamespace(
                        type="eou_metrics",
                        end_of_utterance_delay=0.35,
                        transcription_delay=0.12,
                        on_user_turn_completed_delay=0.01,
                    )
                )
            )
            lifecycle.on_metrics_collected(SimpleNamespace(metrics=SimpleNamespace(type="stt_metrics")))
            lifecycle.on_metrics_collected(SimpleNamespace(metrics=None))

        logs = [r.getMessage() for r in caplog.records]
        eou_logs = [m for m in logs if "turn_latency: eou_to_speaking_ms=" in m]
        assert len(eou_logs) == 1
        assert any("metrics llm: ttft=210.0ms" in m for m in logs)
        assert any("metrics tts: ttfb=140.0ms" in m for m in logs)
        assert any("metrics eou: eou_delay=350.0ms" in m for m in logs)
        assert any("metrics stt: duration=n/a" in m for m in logs)
    finally:
        await store.close()


async def test_call_assistant_realtime_audio_output_node_prewarm_gate(tmp_path: Path):
    release_ev = asyncio.Event()
    closed_ev = asyncio.Event()
    assistant = CallAssistant(
        instructions="테스트",
        ctx=None,
        call_id="call-gate",
        prewarm_release_event=release_ev,
        prewarm_closed_event=closed_ev,
    )

    async def _gen_frames(items: list[str]):
        for item in items:
            yield item

    # 1) Held while release_ev is unset, released in order once set
    yielded: list[str] = []

    async def _consume() -> None:
        async for frame in assistant.realtime_audio_output_node(_gen_frames(["f1", "f2", "f3"]), None):
            yielded.append(frame)

    task = asyncio.create_task(_consume())
    await asyncio.sleep(0.03)
    assert yielded == []
    release_ev.set()
    await asyncio.wait_for(task, timeout=2.0)
    assert yielded == ["f1", "f2", "f3"]

    # 2) Subsequent turn passes straight through when release_ev is already set
    yielded_turn2 = [
        frame async for frame in assistant.realtime_audio_output_node(_gen_frames(["t2_1", "t2_2"]), None)
    ]
    assert yielded_turn2 == ["t2_1", "t2_2"]

    # 3) Closed before release yields zero frames
    release_ev2 = asyncio.Event()
    closed_ev2 = asyncio.Event()
    assistant2 = CallAssistant(
        instructions="테스트",
        ctx=None,
        call_id="call-gate-closed",
        prewarm_release_event=release_ev2,
        prewarm_closed_event=closed_ev2,
    )
    yielded_closed: list[str] = []

    async def _consume_closed() -> None:
        async for frame in assistant2.realtime_audio_output_node(_gen_frames(["c1", "c2"]), None):
            yielded_closed.append(frame)

    task2 = asyncio.create_task(_consume_closed())
    await asyncio.sleep(0.03)
    closed_ev2.set()
    release_ev2.set()
    await asyncio.wait_for(task2, timeout=2.0)
    assert yielded_closed == []

    # 4) CallSessionLifecycle ignores turns while activated=False, records after mark_activated()
    store = CallStore(tmp_path / "gate_turns.db")
    await store.initialize()
    try:
        await store.create_call(
            CallRecord(
                call_id="call-gate-turns",
                direction="outbound",
                remote_number="01012345678",
                status="active",
                room_name="call-gate-turns",
            )
        )
        lifecycle = CallSessionLifecycle(
            call_id="call-gate-turns",
            direction="outbound",
            remote_number="01012345678",
            contact_name="",
            purpose="",
            metadata={"direction": "outbound"},
            started_at_iso="2026-12-05T00:00:00Z",
            started_mono=time.monotonic(),
            cfg=AppConfig(),
            store=store,
            secondary_notifier=LocalLogNotifier(),
            activated=False,
        )
        lifecycle.on_conversation_item_added(
            SimpleNamespace(item=SimpleNamespace(role="assistant", text_content="사전예열 무시"))
        )
        assert lifecycle.turns == []
        lifecycle.mark_activated()
        lifecycle.on_conversation_item_added(
            SimpleNamespace(item=SimpleNamespace(role="assistant", text_content="정상 인사"))
        )
        assert [t.text for t in lifecycle.turns] == ["정상 인사"]
        await lifecycle.finalize("completed")
    finally:
        await store.close()


def test_personal_mode_system_instructions_and_greeting_zero_organization_leakage():
    persona = PersonaConfig()
    personal_cfg = PersonalPersonaConfig()
    forbidden_terms = (
        "샘플 상담센터",
        "상담센터",
        "example.com",
        "02-0000-0000",
        "010-0000-0000",
        "세종대로",
        "check_consultation_availability",
    )

    for caller_identity in ("", "김민수"):
        prompt = build_system_instructions(
            {
                "direction": "outbound",
                "caller_number": "01012345678",
                "outbound_purpose": "식당 예약 확인",
                "outbound_context": "금요일 저녁 7시 2명",
                "persona_mode": "personal",
                "caller_identity": caller_identity,
            },
            persona,
            personal_persona=personal_cfg,
        )
        greeting = _build_initial_greeting_instructions(
            "outbound",
            persona,
            persona_mode="personal",
            caller_identity=caller_identity,
            personal_persona=personal_cfg,
        )
        for text in (prompt, greeting):
            for term in forbidden_terms:
                assert term not in text
        assert "식당 예약 확인" in prompt
        if caller_identity:
            assert caller_identity in prompt
            assert caller_identity in greeting
        else:
            assert personal_cfg.default_intro in prompt
            assert personal_cfg.default_intro in greeting

    # PersonalCallAssistant must NOT expose check_consultation_availability
    personal_assistant = PersonalCallAssistant(instructions="개인 발신", ctx=None, call_id="p-1")
    personal_tool_names = {t.info.name for t in personal_assistant.tools}  # type: ignore[attr-defined]
    assert personal_tool_names == {"end_call", "send_sms_to_caller"}
    assert "check_consultation_availability" not in personal_tool_names

    org_assistant = CallAssistant(instructions="기관", ctx=None, call_id="o-1")
    org_tool_names = {t.info.name for t in org_assistant.tools}  # type: ignore[attr-defined]
    assert {"end_call", "send_sms_to_caller", "check_consultation_availability"} <= org_tool_names


def test_personal_mode_summary_and_intake_skip_organization_heuristics():
    meta = {
        "direction": "outbound",
        "caller_number": "01012345678",
        "outbound_purpose": "병원 예약 변경",
        "persona_mode": "personal",
    }
    turns_no_callback = [
        TranscriptTurn(call_id="p1", speaker="agent", text="안녕하세요, 요청받아 대신 연락드린 AI 비서입니다."),
        TranscriptTurn(call_id="p1", speaker="caller", text="네, 금요일 3시로 변경되었습니다."),
    ]
    intake1, follow_up1 = extract_intake_fields(meta, turns_no_callback)
    assert intake1.inquiry_category is None
    assert intake1.consultation_type is None
    assert follow_up1 is False
    summary1, followup1 = generate_call_summary(meta, turns_no_callback, duration_sec=12.3)
    assert "병원 예약 변경" in summary1
    assert followup1 == "개인 발신 결과 확인"

    turns_with_callback = [
        TranscriptTurn(call_id="p2", speaker="caller", text="확인 후 다시 연락 부탁드립니다."),
    ]
    intake2, follow_up2 = extract_intake_fields(meta, turns_with_callback)
    assert intake2.inquiry_category is None
    assert follow_up2 is True
    _, followup2 = generate_call_summary(meta, turns_with_callback, duration_sec=9.0)
    assert "회신 연락 필요" in followup2


async def test_call_agent_session_personal_mode_uses_personal_assistant(tmp_path: Path, monkeypatch):
    cfg = AppConfig(gateway=GatewayConfig(db_path=str(tmp_path / "personal_session.db")))
    start_calls: list[dict[str, object]] = []
    reply_calls: list[dict[str, object]] = []
    shutdown_callbacks: list[object] = []

    class FakeInput:
        def set_audio_enabled(self, enabled: bool) -> None:
            return None

    class FakeSession:
        def __init__(self) -> None:
            self.input = FakeInput()

        def on(self, _event_name: str):
            def decorator(fn):
                return fn
            return decorator

        async def start(self, **kwargs):
            start_calls.append(kwargs)

        async def generate_reply(self, **kwargs):
            reply_calls.append(kwargs)

    class FakeRoom:
        def __init__(self) -> None:
            self.name = "room-personal-1"
            self.metadata = ""
            self.local_participant = SimpleNamespace(publish_data=self._publish_data)

        async def _publish_data(self, *args, **kwargs):
            return None

    class FakeCtx:
        def __init__(self) -> None:
            self.job = SimpleNamespace(
                metadata=json.dumps(
                    {
                        "call_id": "out-personal-1",
                        "direction": "outbound",
                        "caller_number": "01055556666",
                        "outbound_purpose": "예약 문의",
                        "persona_mode": "personal",
                        "caller_identity": "박지훈",
                    }
                )
            )
            self.room = FakeRoom()
            self.proc = SimpleNamespace(userdata={})

        async def connect(self) -> None:
            return None

        def add_shutdown_callback(self, cb) -> None:
            shutdown_callbacks.append(cb)

    monkeypatch.setattr(aw_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(aw_mod, "build_voice_session", lambda *_args, **_kwargs: FakeSession())

    ctx = FakeCtx()
    try:
        await call_agent_session(ctx)  # type: ignore[arg-type]
    finally:
        for cb in shutdown_callbacks:
            await cb("test_cleanup")  # type: ignore[misc]

    assert len(start_calls) == 1
    agent_obj = start_calls[0]["agent"]
    assert type(agent_obj) is PersonalCallAssistant
    assert not isinstance(agent_obj, CallAssistant)
    assert len(reply_calls) == 1
    assert "박지훈" in str(reply_calls[0]["instructions"])
    assert "샘플 상담센터" not in str(reply_calls[0]["instructions"])
    assert "example.com" not in str(reply_calls[0]["instructions"])


def test_build_system_instructions_multilingual_language_metadata():
    persona = PersonaConfig()
    ja_prompt = build_system_instructions(
        {
            "direction": "outbound",
            "caller_number": "+81300000000",
            "target_name": "Example Store",
            "outbound_purpose": "在庫確認",
            "language": "ja-JP",
            "transport": "sip",
        },
        persona,
    )
    assert "日本語" in ja_prompt
    assert "send_dtmf" in ja_prompt
    assert "ありがとうございます" in ja_prompt
    assert "Example Store" in ja_prompt

    en_prompt = build_system_instructions(
        {
            "direction": "outbound",
            "caller_number": "+12125550100",
            "target_name": "Example Store",
            "outbound_purpose": "stock check",
            "language": "en-US",
        },
        persona,
    )
    assert "English" in en_prompt
    assert "thank you" in en_prompt.lower()

    # Korean default metadata path is unchanged (no multilingual marker)
    ko_prompt = build_system_instructions(
        {
            "direction": "outbound",
            "caller_number": "01000000000",
            "persona_mode": "personal",
            "language": "ko-KR",
            "outbound_purpose": "예약 확인",
        },
        persona,
    )
    assert "[LANGUAGE]" not in ko_prompt
    assert "감사합니다" in ko_prompt


async def test_build_voice_session_language_overrides_transcription_and_stt(monkeypatch):
    rt_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_realtime_model(*args, **kwargs):
        rt_calls.append((args, kwargs))
        return SimpleNamespace(kind="realtime")

    monkeypatch.setattr(aw_mod, "RealtimeModel", fake_realtime_model)
    session_ko = build_voice_session(AppConfig(), language="ko-KR")
    assert session_ko is not None
    assert rt_calls[-1][0] == ("openai/gpt-realtime-2.1",)
    assert rt_calls[-1][1]["input_audio_transcription"] == AudioTranscription(
        model="gpt-4o-mini-transcribe",
        language="ko",
    )

    build_voice_session(AppConfig(), language="ja-JP")
    assert rt_calls[-1][1]["input_audio_transcription"] == AudioTranscription(
        model="gpt-4o-mini-transcribe",
        language="ja",
    )
    build_voice_session(AppConfig(), language="en-US")
    assert rt_calls[-1][1]["input_audio_transcription"] == AudioTranscription(
        model="gpt-4o-mini-transcribe",
        language="en",
    )

    # Pipeline mode overrides STT/TTS language while keeping default prompt models
    stt_calls: list[dict[str, object]] = []
    tts_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        aw_mod.cartesia,
        "TTS",
        lambda **kwargs: (tts_calls.append(kwargs), SimpleNamespace(kind="tts"))[1],
    )
    monkeypatch.setattr(
        aw_mod.inference,
        "STT",
        lambda **kwargs: (stt_calls.append(kwargs), SimpleNamespace(kind="stt"))[1],
    )
    monkeypatch.setattr(aw_mod.inference, "LLM", lambda **kwargs: SimpleNamespace(kind="llm"))
    monkeypatch.setattr(aw_mod.silero.VAD, "load", lambda **kwargs: SimpleNamespace(kind="vad"))
    cfg = AppConfig(voice_pipeline=VoicePipelineConfig(mode="pipeline"))
    build_voice_session(cfg, language="ja-JP")
    assert stt_calls[-1]["language"] == "ja"
    assert tts_calls[-1]["language"] == "ja"


def test_personal_call_assistant_send_dtmf_tool_only_on_sip():
    android_assistant = PersonalCallAssistant(instructions="테스트", ctx=None, call_id="a-1")
    android_tools = {t.info.name for t in android_assistant.tools}  # type: ignore[attr-defined]
    assert android_tools == {"end_call", "send_sms_to_caller"}

    sip_assistant = PersonalCallAssistant(
        instructions="테스트", ctx=None, call_id="s-1", transport="sip", language="en-US"
    )
    sip_tools = {t.info.name for t in sip_assistant.tools}  # type: ignore[attr-defined]
    assert sip_tools == {"end_call", "send_sms_to_caller", "send_dtmf"}


async def test_sip_assistant_dtmf_packet_and_send_dtmf_action():
    published: list[dict[str, object]] = []
    dtmf_calls: list[dict[str, object]] = []

    class FakeLocalParticipant:
        async def publish_data(self, payload: bytes, *, reliable: bool, topic: str) -> None:
            published.append(json.loads(payload.decode("utf-8")))

        async def publish_dtmf(self, *, code: int, digit: str) -> None:
            dtmf_calls.append({"code": code, "digit": digit})

    ctx = SimpleNamespace(room=SimpleNamespace(local_participant=FakeLocalParticipant()))
    assistant = PersonalCallAssistant(
        instructions="테스트",
        ctx=ctx,  # type: ignore[arg-type]
        call_id="sip-dtmf-1",
        transport="sip",
        language="en-US",
        ivr_mode="preset",
        preset_digits=["1", "2"],
    )

    ack = await assistant.handle_send_dtmf_packet(
        {"type": "send_dtmf", "call_id": "sip-dtmf-1", "digit": "2", "reason": "operator"}
    )
    assert ack["ok"] is True
    assert ack["digit"] == "2" and ack["code"] == 2
    assert dtmf_calls[-1] == {"code": 2, "digit": "2"}
    assert [p["type"] for p in published] == ["dtmf_sent"]
    assert assistant.ivr_navigator.path[-1].digit_sent == "2"

    bad = await assistant.handle_send_dtmf_packet(
        {"type": "send_dtmf", "call_id": "sip-dtmf-1", "digit": "12"}
    )
    assert bad["ok"] is False

    mismatch = await assistant.handle_send_dtmf_packet(
        {"type": "send_dtmf", "call_id": "other", "digit": "1"}
    )
    assert mismatch["ok"] is False and mismatch["error"] == "call_id_mismatch"

    tool_result = await assistant._send_dtmf_action("1", "ivr")
    assert "DTMF '1'" in tool_result
    assert dtmf_calls[-1]["digit"] == "1"

    android = PersonalCallAssistant(instructions="테스트", ctx=ctx, call_id="a-dtmf")  # type: ignore[arg-type]
    android_ack = await android.handle_send_dtmf_packet(
        {"type": "send_dtmf", "call_id": "a-dtmf", "digit": "1"}
    )
    assert android_ack["ok"] is False
    assert android_ack["error"] == "dtmf_not_supported_on_android"
    android_tool = await android._send_dtmf_action("1")
    assert "SIP" in android_tool


async def test_sip_assistant_whisper_and_cancel_packets():
    published: list[dict[str, object]] = []
    generated: list[dict[str, object]] = []
    hangup_reasons: list[str] = []

    class FakeLocalParticipant:
        async def publish_data(self, payload: bytes, *, reliable: bool, topic: str) -> None:
            published.append(json.loads(payload.decode("utf-8")))

    class FakeSession:
        def generate_reply(self, **kwargs):
            generated.append(kwargs)
            return None

    async def sip_hangup(reason: str) -> None:
        hangup_reasons.append(reason)

    ctx = SimpleNamespace(room=SimpleNamespace(local_participant=FakeLocalParticipant()))
    assistant = PersonalCallAssistant(
        instructions="테스트",
        ctx=ctx,  # type: ignore[arg-type]
        call_id="sip-ctrl-1",
        transport="sip",
        language="en-US",
        whisper_instruction="ask about pickup",
        sip_hangup_fn=sip_hangup,
    )
    assistant.attach_session(FakeSession())

    note = assistant.build_initial_whisper_note()
    assert "DO NOT READ VERBATIM" in note
    assert "ask about pickup" in note

    ack = await assistant.handle_whisper_packet(
        {"type": "whisper_to_call", "call_id": "sip-ctrl-1", "instruction": "ask if they can hold one"}
    )
    assert ack["ok"] is True and ack["injected"] is True
    assert generated[-1]["tool_choice"] == "none"
    assert "DO NOT READ VERBATIM" in str(generated[-1]["instructions"])
    assert assistant.whisper_manager.get_queue("sip-ctrl-1")[-1].status.value == "consumed"

    empty = await assistant.handle_whisper_packet({"type": "whisper_to_call", "instruction": ""})
    assert empty["ok"] is False

    cancel_ack = await assistant.handle_cancel_call_packet({"type": "cancel_call", "call_id": "sip-ctrl-1"})
    assert cancel_ack["ok"] is True and cancel_ack["cancelled"] is True
    assert any(p.get("type") == "end_call" and p.get("reason") == "cancelled_by_operator" for p in published)
    assert hangup_reasons == ["cancelled_by_operator"]


async def test_end_call_etiquette_gate_waits_farewell_and_remote_hangup_bypasses():
    published: list[dict[str, object]] = []
    farewell_calls: list[dict[str, object]] = []
    hangup_reasons: list[str] = []
    farewell_done = asyncio.Event()

    async def fake_publish_data(payload: bytes, *, reliable: bool, topic: str) -> None:
        published.append(json.loads(payload.decode("utf-8")))

    class FakeSpeechHandle:
        async def wait_for_playout(self) -> None:
            await farewell_done.wait()

    class FakeSession:
        def __init__(self) -> None:
            self.input = SimpleNamespace(set_audio_enabled=lambda _enabled: None)

        def generate_reply(self, **kwargs):
            farewell_calls.append(kwargs)
            return FakeSpeechHandle()

    async def sip_hangup(reason: str) -> None:
        hangup_reasons.append(reason)

    ctx = SimpleNamespace(room=SimpleNamespace(local_participant=SimpleNamespace(publish_data=fake_publish_data)))
    run_ctx = SimpleNamespace(wait_for_playout=lambda: None, session=FakeSession(), speech_handle=None)
    assistant = PersonalCallAssistant(
        instructions="테스트",
        ctx=ctx,  # type: ignore[arg-type]
        call_id="sip-etq-1",
        end_call_drain_sec=0.0,
        post_farewell_wait_sec=0.0,
        transport="sip",
        language="ko-KR",
        sip_hangup_fn=sip_hangup,
        prewarm_closed_event=None,
    )
    assistant.record_conversation_turn("agent", "그럼 확인 부탁드립니다.")

    res = await assistant.end_call(run_ctx, "용건 완료")  # type: ignore[arg-type]
    assert res is None
    assert len(farewell_calls) == 1
    assert published == []
    assert hangup_reasons == []
    assert assistant.etiquette_gate.state.value == "farewell_pending"

    farewell_done.set()
    assert assistant._end_call_task is not None
    await assistant._end_call_task
    assert any(p.get("type") == "end_call" for p in published)
    assert hangup_reasons == ["용건 완료"]
    assert assistant.etiquette_gate.verified is True

    # Remote hangup bypasses the farewell requirement and waits
    published.clear()
    farewell_calls.clear()
    hangup_reasons.clear()
    bypass_assistant = PersonalCallAssistant(
        instructions="테스트",
        ctx=ctx,  # type: ignore[arg-type]
        call_id="sip-etq-2",
        end_call_drain_sec=0.0,
        post_farewell_wait_sec=0.0,
        transport="sip",
        language="ko-KR",
        sip_hangup_fn=sip_hangup,
    )
    bypass_assistant.record_conversation_turn("agent", "그럼 확인 부탁드립니다.")
    bypass_assistant.handle_remote_hangup()
    res2 = await bypass_assistant.end_call(run_ctx, "remote_gone")  # type: ignore[arg-type]
    assert res2 == "통화를 종료했습니다."
    assert farewell_calls == []
    assert any(p.get("type") == "end_call" for p in published)
    assert hangup_reasons == ["remote_gone"]
    assert bypass_assistant.etiquette_gate.remote_hangup is True


async def test_sip_assistant_process_remote_speech_hold_and_ivr():
    published: list[dict[str, object]] = []
    dtmf_calls: list[dict[str, object]] = []

    class FakeLocalParticipant:
        async def publish_data(self, payload: bytes, *, reliable: bool, topic: str) -> None:
            published.append(json.loads(payload.decode("utf-8")))

        async def publish_dtmf(self, *, code: int, digit: str) -> None:
            dtmf_calls.append({"code": code, "digit": digit})

    ctx = SimpleNamespace(room=SimpleNamespace(local_participant=FakeLocalParticipant()))
    assistant = PersonalCallAssistant(
        instructions="테스트",
        ctx=ctx,  # type: ignore[arg-type]
        call_id="sip-ivr-1",
        transport="sip",
        language="en-US",
        ivr_mode="auto",
    )

    hold_tx, decision = assistant.process_remote_speech("Please hold while we transfer your call. [hold music]")
    assert hold_tx.suppress_speech is True
    assert hold_tx.state.value == "on_hold"
    assert decision is None

    resume_tx, decision2 = assistant.process_remote_speech("Hello, how can I help you today?")
    assert resume_tx.resumed_now is True
    assert decision2 is None

    ivr_tx, decision3 = assistant.process_remote_speech("Press 1 for store inventory, press 2 for hours.")
    assert decision3 is not None and decision3.digit == "1"

    assistant.handle_remote_speech("Press 1 for store inventory, press 2 for hours.")
    await asyncio.sleep(0)
    assert dtmf_calls and dtmf_calls[-1]["digit"] == "1"
    assert any(p.get("type") == "dtmf_sent" for p in published)
    assert assistant.ivr_navigator.path[-1].digit_sent == "1"


def test_evaluate_inbound_sip_participant_applies_inbound_policy():
    from livekit import rtc

    from call_agent.config import InboundConfig, SipConfig

    part = SimpleNamespace(
        kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP,
        attributes={"sip.phoneNumber": "+12125550100"},
    )
    cfg_disabled = AppConfig(inbound=InboundConfig(mode="whitelist", allowlist=["+12125550100"]))
    res_disabled = aw_mod.evaluate_inbound_sip_participant(cfg_disabled, part)
    assert res_disabled["is_sip"] is True
    assert res_disabled["allowed"] is False
    assert res_disabled["policy_reason"] == "inbound_sip_disabled"

    cfg_enabled = AppConfig(
        inbound=InboundConfig(mode="whitelist", allowlist=["+12125550100"], sip_enabled=True),
        sip=SipConfig(enabled=True),
    )
    res_allowed = aw_mod.evaluate_inbound_sip_participant(cfg_enabled, part)
    assert res_allowed["is_sip"] is True
    assert res_allowed["allowed"] is True
    assert res_allowed["policy_reason"] == "whitelisted"
    assert res_allowed["language"] == "en-US"
    assert res_allowed["caller"].startswith("+1")

    other = SimpleNamespace(
        kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP,
        attributes={"sip.callerNumber": "+81300000000"},
    )
    res_denied = aw_mod.evaluate_inbound_sip_participant(cfg_enabled, other)
    assert res_denied["allowed"] is False
    assert res_denied["policy_reason"] == "not_in_allowlist"

    not_sip = SimpleNamespace(kind=None, attributes={})
    assert aw_mod.evaluate_inbound_sip_participant(cfg_enabled, not_sip)["is_sip"] is False


@pytest.mark.parametrize("reason,status,result", [
    ("completed", "completed", "confirmed"),
    ("cancelled_by_operator", "canceled", "uncertain"),
    ("canceled", "canceled", "uncertain"),
    ("inbound_time_limit", "timed_out", "confirmed"),
    ("max_duration_timeout", "timed_out", "confirmed"),
])
async def test_lifecycle_finalize_persists_sip_result_and_publishes_event(tmp_path, reason, status, result):
    db_path = tmp_path / "sip_finalize.db"
    store = CallStore(db_path)
    await store.initialize()
    published_events: list[dict[str, object]] = []

    class FakeAssistant:
        def runtime_audit(self) -> dict[str, object]:
            return {
                "ivr_path": [
                    {"prompt": "Press 1", "digit_sent": "1", "reason": "matched", "timestamp_ms": 100, "attempt": 1}
                ],
                "etiquette_verified": True,
                "etiquette_state": "ready_to_hangup",
                "remote_hangup": False,
                "hold_events": [],
                "whisper_queue": [],
            }

    async def publish_event(payload: dict[str, object]) -> None:
        published_events.append(payload)

    cfg = AppConfig(gateway=GatewayConfig(db_path=str(db_path)))
    lifecycle = CallSessionLifecycle(
        call_id="sip-fin-1",
        direction="outbound",
        remote_number="+12125550100",
        contact_name="Example Store",
        purpose="stock check",
        metadata={
            "direction": "outbound",
            "caller_number": "+12125550100",
            "contact_name": "Example Store",
            "target_name": "Example Store",
            "outbound_purpose": "stock check",
            "transport": "sip",
            "language": "en-US",
            "persona_mode": "personal",
        },
        started_at_iso="2026-01-01T00:00:00+00:00",
        started_mono=time.monotonic(),
        cfg=cfg,
        store=store,
        secondary_notifier=LocalLogNotifier(),
        assistant=FakeAssistant(),
        publish_event=publish_event,
    )
    await aw_mod._ensure_call_record(
        store, call_id=lifecycle.call_id, direction=lifecycle.direction,
        remote_number=lifecycle.remote_number, contact_name=lifecycle.contact_name,
        purpose=lifecycle.purpose, context_text="", room_name="sip-test", transport="sip",
    )
    lifecycle.turns.append(
        TranscriptTurn(call_id="sip-fin-1", speaker="caller", text="Yes, we have it in stock and ready for pickup today.")
    )

    if reason == "cancelled_by_operator":
        assistant = PersonalCallAssistant(instructions="test", transport="sip", sip_hangup_fn=lifecycle.finalize)
        await assistant.handle_cancel_call_packet({"type": "cancel_call"})
    else:
        await lifecycle.finalize(reason)

    verify_store = CallStore(db_path)
    await verify_store.initialize()
    try:
        record = await verify_store.get_call("sip-fin-1")
        assert record is not None
        assert record.transport == "sip"
        assert record.language == "en-US"
        assert record.target_name == "Example Store"
        assert record.status == status
        assert record.result_status == result
        assert record.evidence_quote == "Yes, we have it in stock and ready for pickup today."
        assert len(record.ivr_path) == 1
        assert record.sip_status == 200
        assert record.etiquette_verified is True
        assert record.remote_hangup is False
    finally:
        await verify_store.close()

    assert published_events
    event = published_events[-1]
    assert event["type"] == "call_result"
    assert event["result_status"] == result
    assert event["status"] == status
    assert event["transport"] == "sip"
    assert event["sip_status"] == 200
    assert event["etiquette_verified"] is True


async def test_sip_worker_waits_for_answer_and_localizes_greeting(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    cfg = AppConfig(gateway=GatewayConfig(db_path=str(tmp_path / "answered.db")))
    monkeypatch.setattr(aw_mod, "load_config", lambda: cfg)
    session = MagicMock()
    session.start = AsyncMock()
    session.generate_reply = AsyncMock()
    monkeypatch.setattr(aw_mod, "build_voice_session", lambda *a, **kw: session)
    callbacks = []
    number = "+1" + "202" + "555" + "0101"
    ctx = SimpleNamespace(
        room=SimpleNamespace(name="room", metadata=json.dumps({
            "transport": "sip", "language": "ja-JP", "caller_number": number,
        }),
                             local_participant=SimpleNamespace(publish_data=AsyncMock())),
        job=SimpleNamespace(metadata='{"call_id":"leg","direction":"outbound","persona_mode":"personal"}'),
        connect=AsyncMock(), add_shutdown_callback=callbacks.append,
    )
    store = CallStore(cfg.gateway.db_path)
    await store.initialize()
    try:
        await store.create_call(CallRecord(call_id="leg", direction="outbound", remote_number=number,
                                           status="dialing", transport="sip"))
        task = asyncio.create_task(call_agent_session(ctx))
        await asyncio.sleep(0.15)
        session.start.assert_not_awaited()
        await store.update_call("leg", status="active", sip_status=200)
        await asyncio.wait_for(task, timeout=2)
        assert session.start.await_args.kwargs["agent"].transport == "sip"
        assert "ja-JP" in session.generate_reply.await_args.kwargs["instructions"]
        await store.update_call("leg", status="canceled")
        for callback in callbacks:
            await callback("shutdown")
        assert (await store.get_call("leg")).status == "canceled"
    finally:
        await store.close()


async def test_inbound_sip_disabled_rejects_explicit_dispatch(monkeypatch):
    from livekit import rtc
    from unittest.mock import AsyncMock

    monkeypatch.setattr(aw_mod, "load_config", AppConfig)
    participant = SimpleNamespace(kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP, attributes={})
    ctx = SimpleNamespace(
        room=SimpleNamespace(name="inbound", metadata="", remote_participants={"sip": participant}),
        job=SimpleNamespace(metadata='{"direction":"inbound","transport":"sip"}'),
        connect=AsyncMock(), delete_room=AsyncMock(),
    )
    await call_agent_session(ctx)
    ctx.delete_room.assert_awaited_once_with("inbound")


async def test_interrupted_farewell_does_not_verify_or_hang_up():
    from unittest.mock import AsyncMock, MagicMock

    hangup = AsyncMock()
    assistant = PersonalCallAssistant(instructions="test", transport="sip", language="en-US",
                                      sip_hangup_fn=hangup, end_call_drain_sec=0)
    session = MagicMock()
    session.generate_reply.return_value = SimpleNamespace(wait_for_playout=AsyncMock(), interrupted=True)
    await assistant.end_call(SimpleNamespace(session=session, wait_for_playout=AsyncMock()), "done")
    await assistant._end_call_task
    assert "Thank you" in session.generate_reply.call_args.kwargs["instructions"]
    assert not assistant.etiquette_gate.verified
    assert assistant.end_requested_reason is None
    assistant.handle_remote_hangup()
    assert assistant.runtime_audit()["remote_hangup"]
    hangup.assert_not_awaited()


@pytest.mark.parametrize("generate", [True, False])
async def test_verified_farewell_survives_late_turn_and_reentry(generate):
    from unittest.mock import AsyncMock, MagicMock

    hangup = AsyncMock()
    agent = PersonalCallAssistant(instructions="test", transport="sip", sip_hangup_fn=hangup,
                                  post_farewell_wait_sec=0.05, end_call_drain_sec=0)
    session = MagicMock()
    session.generate_reply.return_value = SimpleNamespace(
        wait_for_playout=AsyncMock(), interrupted=False,
        chat_items=[SimpleNamespace(role="assistant", text_content="감사합니다.")],
    )
    context = SimpleNamespace(session=session, wait_for_playout=AsyncMock())
    if not generate:
        agent.record_conversation_turn("agent", "감사합니다.")
    first = asyncio.create_task(agent.end_call(context, "first"))
    for _ in range(20):
        await asyncio.sleep(0)
        if agent.etiquette_gate.verified:
            break
    assert agent.etiquette_gate.verified
    agent.record_conversation_turn("agent", "감사합니다.")
    assert await agent.end_call(context, "duplicate") is None
    await first
    if agent._end_call_task:
        await agent._end_call_task
    assert agent.etiquette_gate.verified
    hangup.assert_awaited_once_with("first")


@pytest.mark.parametrize("failure", ["missing", "exception", "timeout", "wrong_phrase"])
async def test_failed_farewell_allows_remote_hangup(failure):
    from unittest.mock import AsyncMock, MagicMock

    agent = PersonalCallAssistant(instructions="test", transport="sip", end_call_drain_sec=0)
    session = MagicMock()
    if failure == "missing":
        session.generate_reply = None
    elif failure == "exception":
        session.generate_reply.side_effect = RuntimeError("failed")
    else:
        session.generate_reply.return_value = SimpleNamespace(
            wait_for_playout=AsyncMock(side_effect=TimeoutError if failure == "timeout" else None),
            interrupted=False, chat_items=[SimpleNamespace(role="assistant", text_content="잠시만요.")],
        )
    await agent.end_call(SimpleNamespace(session=session, wait_for_playout=AsyncMock()), "done")
    if agent._end_call_task:
        await agent._end_call_task
    assert not agent._end_call_pending and not agent.etiquette_gate.verified
    assert agent.end_requested_reason is None
    agent.handle_remote_hangup()
    assert agent.runtime_audit()["remote_hangup"]


async def test_dtmf_failure_never_records_sent_digit():
    from unittest.mock import AsyncMock

    participant = SimpleNamespace(publish_dtmf=AsyncMock(side_effect=RuntimeError("failed")),
                                  publish_data=AsyncMock())
    agent = PersonalCallAssistant(instructions="test", transport="sip",
                                  ctx=SimpleNamespace(room=SimpleNamespace(local_participant=participant)))
    assert "실패" in await agent._send_dtmf_action("1")
    assert not (await agent.handle_send_dtmf_packet({"digit": "2"}))["ok"]
    agent.handle_remote_speech("Press 1 for store inventory, press 2 for hours.")
    await asyncio.gather(*agent._background_control_tasks)
    assert participant.publish_dtmf.await_count == 3
    assert agent.runtime_audit()["ivr_path"] == []
    assert agent._published_dtmf == []
    participant.publish_data.assert_not_awaited()
