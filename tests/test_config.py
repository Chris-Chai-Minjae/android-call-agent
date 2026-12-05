from pathlib import Path

import pytest
from pydantic import ValidationError

from flip4_call_agent.config import (
    AppConfig,
    BridgeConfig,
    GatewayConfig,
    InboundConfig,
    RealtimeConfig,
    STTConfig,
    TurnDetectionConfig,
    VADConfig,
    VoicePipelineConfig,
    load_config,
    normalize_phone_number,
    should_answer_inbound,
)


def test_default_inbound_policy_is_disabled():
    cfg = AppConfig()
    assert cfg.inbound.mode == "disabled"
    assert cfg.inbound.allowlist == []
    assert cfg.sms.enabled is True
    assert cfg.sms.inbound_reply_mode == "disabled"
    assert cfg.sms.allowlist == []
    assert cfg.sms.ignore_shortcodes is True
    assert cfg.sms.max_outbound_per_hour == 20
    assert cfg.sms.max_replies_per_sender_per_hour == 5
    assert cfg.sms.allow_agent_tool_send is True
    assert cfg.sms.max_agent_sms_per_call == 2
    assert cfg.sms.reply_llm_model == "google/gemma-4-31b-it"
    assert cfg.bridge.mute_mic_during_call is False
    assert cfg.bridge.samsung_uplink_mode == "translation_tx_mute"
    assert cfg.bridge.downlink_channel_mode == "auto_rx"
    assert cfg.bridge.downlink_echo_suppress_mode == "off"
    assert cfg.bridge.echo_gate_hangover_ms == 350
    assert cfg.bridge.auth_token == ""
    assert cfg.bridge.adb_serial == ""
    assert cfg.booking_api.enabled is False
    assert cfg.booking_api.base_url == "https://example.com"
    assert cfg.booking_api.timeout_sec == 3.0
    assert cfg.booking_api.cache_ttl_sec == 60.0
    assert cfg.gateway.aec_enabled is True
    assert cfg.gateway.aec_stream_delay_ms == 80
    assert cfg.gateway.aec_noise_suppression is False
    assert cfg.gateway.aec_high_pass_filter is True


def test_bridge_config_samsung_uplink_mode_validation():
    for mode in ("translation_tx_mute", "screen_call", "plain"):
        b = BridgeConfig(samsung_uplink_mode=mode)  # type: ignore[arg-type]
        assert b.samsung_uplink_mode == mode

    with pytest.raises(ValidationError):
        BridgeConfig(samsung_uplink_mode="invalid_mode")  # type: ignore[arg-type]


def test_bridge_config_downlink_channel_and_echo_gate_validation():
    for ch_mode in ("auto_rx", "left", "right", "mix"):
        b = BridgeConfig(downlink_channel_mode=ch_mode)  # type: ignore[arg-type]
        assert b.downlink_channel_mode == ch_mode
    with pytest.raises(ValidationError):
        BridgeConfig(downlink_channel_mode="stereo")  # type: ignore[arg-type]

    for echo_mode in ("mute_during_uplink", "attenuate", "off"):
        b = BridgeConfig(downlink_echo_suppress_mode=echo_mode)  # type: ignore[arg-type]
        assert b.downlink_echo_suppress_mode == echo_mode
    with pytest.raises(ValidationError):
        BridgeConfig(downlink_echo_suppress_mode="invalid")  # type: ignore[arg-type]

    assert BridgeConfig(echo_gate_hangover_ms=0).echo_gate_hangover_ms == 0
    assert BridgeConfig(echo_gate_hangover_ms=1000).echo_gate_hangover_ms == 1000
    with pytest.raises(ValidationError):
        BridgeConfig(echo_gate_hangover_ms=-1)
    with pytest.raises(ValidationError):
        BridgeConfig(echo_gate_hangover_ms=1001)


def test_config_example_yaml_defaults_to_disabled():
    example = Path("config.example.yaml")
    cfg = load_config(example, load_env=False)
    assert cfg.inbound.mode == "disabled"
    assert cfg.inbound.allowlist == []
    assert cfg.sms.enabled is True
    assert cfg.sms.inbound_reply_mode == "disabled"
    assert cfg.sms.ignore_shortcodes is True
    assert cfg.sms.max_outbound_per_hour == 20
    assert cfg.sms.max_replies_per_sender_per_hour == 5
    assert cfg.sms.allow_agent_tool_send is True
    assert cfg.sms.max_agent_sms_per_call == 2
    assert cfg.sms.reply_llm_model == "google/gemma-4-31b-it"
    assert cfg.bridge.mute_mic_during_call is False
    assert cfg.bridge.samsung_uplink_mode == "translation_tx_mute"
    assert cfg.bridge.downlink_channel_mode == "auto_rx"
    assert cfg.bridge.downlink_echo_suppress_mode == "off"
    assert cfg.bridge.echo_gate_hangover_ms == 350
    assert cfg.bridge.auth_token == ""
    assert cfg.bridge.adb_serial == "<YOUR_ADB_SERIAL>"
    assert cfg.booking_api.enabled is False
    assert cfg.booking_api.base_url == "https://example.com"
    assert cfg.booking_api.timeout_sec == 3.0
    assert cfg.booking_api.cache_ttl_sec == 60.0
    assert cfg.gateway.aec_enabled is True
    assert cfg.gateway.aec_stream_delay_ms == 80
    assert cfg.gateway.aec_noise_suppression is False
    assert cfg.gateway.aec_high_pass_filter is True
    assert cfg.voice_pipeline.mode == "realtime"
    assert cfg.voice_pipeline.realtime.provider == "livekit_inference"
    assert cfg.voice_pipeline.realtime.model == "openai/gpt-realtime-2.1"
    assert cfg.voice_pipeline.realtime.voice == "marin"
    assert cfg.voice_pipeline.realtime.speed == 1.08
    assert cfg.voice_pipeline.realtime.vad_threshold == 0.55
    assert cfg.voice_pipeline.realtime.silence_duration_ms == 260
    assert cfg.voice_pipeline.realtime.prefix_padding_ms == 250
    assert cfg.voice_pipeline.realtime.noise_reduction == "near_field"
    assert cfg.voice_pipeline.realtime.reasoning_effort == "minimal"
    assert cfg.voice_pipeline.realtime.transcription_model == "gpt-4o-mini-transcribe"
    assert cfg.voice_pipeline.realtime.transcription_language == "ko"
    assert cfg.voice_pipeline.llm.provider == "livekit_inference"
    assert cfg.voice_pipeline.llm.model == "google/gemma-4-31b-it"
    assert cfg.voice_pipeline.llm.temperature == 0.3
    assert cfg.voice_pipeline.tts.provider == "cartesia"
    assert cfg.voice_pipeline.tts.model == "sonic-3"
    assert cfg.voice_pipeline.tts.language == "ko"
    assert cfg.voice_pipeline.tts.speed == 1.0
    assert cfg.voice_pipeline.stt.provider == "livekit_inference"
    assert cfg.voice_pipeline.stt.model == "deepgram/nova-3"
    assert cfg.voice_pipeline.stt.language == "ko"
    assert cfg.voice_pipeline.vad.activation_threshold == 0.65
    assert cfg.voice_pipeline.vad.min_speech_duration == 0.15
    assert cfg.voice_pipeline.vad.min_silence_duration == 0.35
    assert cfg.voice_pipeline.turn_detection.min_endpointing_delay == 0.15
    assert cfg.voice_pipeline.turn_detection.max_endpointing_delay == 1.5
    assert cfg.voice_pipeline.turn_detection.preemptive_generation is True
    assert cfg.voice_pipeline.turn_detection.preemptive_tts is False
    assert cfg.voice_pipeline.turn_detection.allow_interruptions is True
    assert cfg.voice_pipeline.turn_detection.min_interruption_duration == 0.6
    assert cfg.voice_pipeline.turn_detection.min_interruption_words == 2
    assert cfg.voice_pipeline.turn_detection.false_interruption_timeout == 1.5
    assert cfg.voice_pipeline.turn_detection.resume_false_interruption is True


def test_voice_pipeline_vad_turn_detection_and_stt_defaults_and_validation():
    vad = VADConfig()
    assert vad.activation_threshold == 0.65
    assert vad.min_speech_duration == 0.15
    assert vad.min_silence_duration == 0.35
    assert VADConfig(activation_threshold=0.1).activation_threshold == 0.1
    assert VADConfig(activation_threshold=0.99).activation_threshold == 0.99
    with pytest.raises(ValidationError):
        VADConfig(activation_threshold=0.05)
    with pytest.raises(ValidationError):
        VADConfig(activation_threshold=1.0)

    td = TurnDetectionConfig()
    assert td.min_endpointing_delay == 0.15
    assert td.max_endpointing_delay == 1.5
    assert td.preemptive_generation is True
    assert td.preemptive_tts is False
    assert td.allow_interruptions is True
    assert td.min_interruption_duration == 0.6
    assert td.min_interruption_words == 2
    assert td.false_interruption_timeout == 1.5
    assert td.resume_false_interruption is True
    assert TurnDetectionConfig(min_interruption_words=0, false_interruption_timeout=0.0).min_interruption_words == 0
    assert TurnDetectionConfig(min_endpointing_delay=0.0, max_endpointing_delay=0.0).max_endpointing_delay == 0.0
    with pytest.raises(ValidationError):
        TurnDetectionConfig(min_interruption_words=-1)
    with pytest.raises(ValidationError):
        TurnDetectionConfig(false_interruption_timeout=-0.1)
    with pytest.raises(ValidationError):
        TurnDetectionConfig(min_endpointing_delay=-0.1)
    with pytest.raises(ValidationError):
        TurnDetectionConfig(max_endpointing_delay=-0.1)

    stt = STTConfig()
    assert stt.provider == "livekit_inference"
    assert stt.model == "deepgram/nova-3"
    assert stt.language == "ko"
    cartesia_stt = STTConfig(provider="cartesia", model="ink-whisper", language="ko")
    assert cartesia_stt.provider == "cartesia"
    assert cartesia_stt.model == "ink-whisper"


def test_voice_pipeline_realtime_defaults_and_mode_validation():
    vp = VoicePipelineConfig()
    assert vp.mode == "realtime"
    assert vp.llm.model == "google/gemma-4-31b-it"
    assert vp.realtime.provider == "livekit_inference"
    assert vp.realtime.model == "openai/gpt-realtime-2.1"
    assert vp.realtime.voice == "marin"

    rt = RealtimeConfig()
    assert rt.provider == "livekit_inference"
    assert rt.model == "openai/gpt-realtime-2.1"
    assert rt.voice == "marin"
    assert rt.speed == 1.08
    assert rt.vad_threshold == 0.55
    assert rt.silence_duration_ms == 260
    assert rt.prefix_padding_ms == 250
    assert rt.noise_reduction == "near_field"
    assert rt.reasoning_effort == "minimal"
    assert rt.transcription_model == "gpt-4o-mini-transcribe"
    assert rt.transcription_language == "ko"

    assert RealtimeConfig(speed=0.25).speed == 0.25
    assert RealtimeConfig(speed=1.5).speed == 1.5
    with pytest.raises(ValidationError):
        RealtimeConfig(speed=0.24)
    with pytest.raises(ValidationError):
        RealtimeConfig(speed=1.51)

    for effort in ("minimal", "low", "medium", "high", "xhigh", None):
        assert RealtimeConfig(reasoning_effort=effort).reasoning_effort == effort  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        RealtimeConfig(reasoning_effort="none")  # type: ignore[arg-type]

    for nr in ("near_field", "far_field", "none"):
        assert RealtimeConfig(noise_reduction=nr).noise_reduction == nr  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        RealtimeConfig(noise_reduction="invalid")  # type: ignore[arg-type]

    assert GatewayConfig(aec_stream_delay_ms=0).aec_stream_delay_ms == 0
    assert GatewayConfig(aec_stream_delay_ms=1000).aec_stream_delay_ms == 1000
    with pytest.raises(ValidationError):
        GatewayConfig(aec_stream_delay_ms=-1)
    with pytest.raises(ValidationError):
        GatewayConfig(aec_stream_delay_ms=1001)

    assert RealtimeConfig(vad_threshold=0.1, silence_duration_ms=150, prefix_padding_ms=0).vad_threshold == 0.1
    assert RealtimeConfig(vad_threshold=0.99, silence_duration_ms=2000, prefix_padding_ms=1000).silence_duration_ms == 2000
    with pytest.raises(ValidationError):
        RealtimeConfig(vad_threshold=0.09)
    with pytest.raises(ValidationError):
        RealtimeConfig(vad_threshold=1.0)
    with pytest.raises(ValidationError):
        RealtimeConfig(silence_duration_ms=149)
    with pytest.raises(ValidationError):
        RealtimeConfig(silence_duration_ms=2001)
    with pytest.raises(ValidationError):
        RealtimeConfig(prefix_padding_ms=-1)
    with pytest.raises(ValidationError):
        RealtimeConfig(prefix_padding_ms=1001)

    assert VoicePipelineConfig(mode="realtime").mode == "realtime"
    assert VoicePipelineConfig(mode="pipeline").mode == "pipeline"

    with pytest.raises(ValidationError):
        VoicePipelineConfig(mode="invalid")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        RealtimeConfig(provider="openai")  # type: ignore[arg-type]


def test_normalize_phone_number():
    assert normalize_phone_number("+82 10-1234-5678") == "01012345678"
    assert normalize_phone_number("821012345678") == "01012345678"
    assert normalize_phone_number("+82-2-555-1212") == "025551212"
    assert normalize_phone_number("010-9876-5432") == "01098765432"
    assert normalize_phone_number("") == ""


def test_should_answer_inbound_modes_and_blocklist():
    disabled = InboundConfig(mode="disabled", allowlist=["01012345678"])
    assert should_answer_inbound(disabled, "01012345678", "지인") == (False, "inbound_disabled")

    whitelist = InboundConfig(
        mode="whitelist",
        allowlist=["+82-10-1111-2222"],
        blocklist=["010-9999-0000"],
    )
    assert should_answer_inbound(whitelist, "01011112222", None) == (True, "whitelisted")
    assert should_answer_inbound(whitelist, "01033334444", "회사") == (False, "not_in_allowlist")
    assert should_answer_inbound(whitelist, "01099990000", "스팸") == (False, "blocklisted")

    non_contacts = InboundConfig(mode="non_contacts", blocklist=["01099990000"])
    assert should_answer_inbound(non_contacts, "01055556666", "") == (True, "non_contact")
    assert should_answer_inbound(non_contacts, "01055556666", "가족") == (False, "known_contact")
    assert should_answer_inbound(non_contacts, "01099990000", "") == (False, "blocklisted")

    allow_all = InboundConfig(mode="all", blocklist=["01099990000"])
    assert should_answer_inbound(allow_all, "01022223333", "누군가") == (True, "all_allowed")
    assert should_answer_inbound(allow_all, "01099990000", None) == (False, "blocklisted")
