from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator

from .safety import DEFAULT_MAX_DURATION_SEC

InboundMode = Literal["disabled", "whitelist", "non_contacts", "all"]
OutboundMode = Literal["disabled", "whitelist", "all"]
PersonaMode = Literal["organization", "personal"]
TransportMode = Literal["auto", "android", "sip"]
TransportKind = Literal["android", "sip"]
SamsungUplinkMode = Literal["translation_tx_mute", "screen_call", "plain"]
DownlinkChannelMode = Literal["auto_rx", "left", "right", "mix"]
DownlinkEchoSuppressMode = Literal["mute_during_uplink", "attenuate", "off"]
RealtimeNoiseReductionMode = Literal["near_field", "far_field", "none"]
RealtimeReasoningEffortMode = Literal["minimal", "low", "medium", "high", "xhigh"]
VoicePipelineMode = Literal["realtime", "pipeline"]
DEFAULT_LIVEKIT_ENV_PATH = Path.home() / ".config" / "android-call-agent" / "livekit.env"


def env_get(name: str, legacy_name: str | None = None, default: str = "") -> str:
    """Return a CALL_AGENT_* environment value with legacy FLIP4_* fallback."""
    value = os.getenv(name, "").strip()
    if value:
        return value
    if legacy_name:
        legacy = os.getenv(legacy_name, "").strip()
        if legacy:
            return legacy
    return default


class InboundConfig(BaseModel):
    mode: InboundMode = "disabled"
    allowlist: list[str] = Field(default_factory=list)
    blocklist: list[str] = Field(default_factory=list)
    ring_delay_sec: float = Field(default=3.0, ge=0.0, le=30.0)
    max_call_duration_sec: int = Field(default=300, ge=15, le=3600)
    sip_enabled: bool = False


class OutboundConfig(BaseModel):
    mode: OutboundMode = "disabled"
    allowlist: list[str] = Field(default_factory=list)
    blocklist: list[str] = Field(default_factory=list)
    max_calls_per_hour: int = Field(default=10, ge=1, le=200)
    max_call_duration_sec: int = Field(default=300, ge=15, le=3600)
    block_emergency_and_paid: bool = True
    default_persona_mode: PersonaMode = "organization"
    transport_default: TransportMode = "auto"


class SipConfig(BaseModel):
    """LiveKit SIP outbound (Twilio Elastic SIP) transport configuration."""

    enabled: bool = False
    dry_run: bool = True
    outbound_trunk_id_env: str = "LIVEKIT_SIP_OUTBOUND_TRUNK_ID"
    outbound_trunk_id_fallback_envs: list[str] = Field(
        default_factory=lambda: ["SIP_OUTBOUND_TRUNK_ID"]
    )
    caller_number_env: str = "SIP_CALLER_NUMBER"
    caller_number_fallback_envs: list[str] = Field(
        default_factory=lambda: ["CALLER_NUMBER", "TWILIO_FROM_NUMBER"]
    )
    max_duration_sec: int = Field(default=DEFAULT_MAX_DURATION_SEC, ge=15, le=3600)
    max_calls_per_hour: int = Field(default=10, ge=1, le=200)
    allow_countries: list[str] = Field(default_factory=lambda: ["US", "JP"])
    allowlist: list[str] = Field(default_factory=list)
    ringing_timeout_sec: int = Field(default=30, ge=5, le=120)

    @field_validator("allow_countries")
    @classmethod
    def normalize_countries(cls, values: list[str]) -> list[str]:
        return [value.strip().upper() for value in values if value.strip()]

    @field_validator("allowlist")
    @classmethod
    def normalize_allowlist(cls, values: list[str]) -> list[str]:
        return [normalize_e164(value) for value in values if value.strip()]

    @field_validator("max_duration_sec")
    @classmethod
    def clamp_duration(cls, seconds: int) -> int:
        return min(seconds, DEFAULT_MAX_DURATION_SEC)


class PersonalPersonaConfig(BaseModel):
    default_intro: str = "안녕하세요, 요청받아 대신 연락드린 AI 비서입니다."
    style: str = (
        "자연스럽고 정중한 한국어 존댓말을 사용합니다. "
        "전화 통화 호흡에 맞게 한 번에 1~2문장으로 짧고 명확하게 말합니다."
    )
    forbidden_topics: list[str] = Field(
        default_factory=lambda: [
            "주민등록번호",
            "계좌번호 및 비밀번호",
            "신용카드 번호 및 CVC",
            "인증번호(OTP) 및 보안카드",
            "임의 결제·송금·계약 확정",
        ]
    )


class SmsConfig(BaseModel):
    enabled: bool = True
    inbound_reply_mode: InboundMode = "disabled"
    allowlist: list[str] = Field(default_factory=list)
    blocklist: list[str] = Field(default_factory=list)
    ignore_shortcodes: bool = True
    max_outbound_per_hour: int = Field(default=20, ge=1, le=200)
    max_replies_per_sender_per_hour: int = Field(default=5, ge=1, le=50)
    allow_agent_tool_send: bool = True
    max_agent_sms_per_call: int = Field(default=2, ge=1, le=10)
    reply_llm_model: str = "google/gemma-4-31b-it"


class PersonaConfig(BaseModel):
    business_name: str = "샘플 상담센터"
    office_address: str = "서울특별시 중구 세종대로 100, 3층 (예시 주소)"
    secondary_address: str = ""
    representative_name: str = "담당자"
    office_phone: str = "02-0000-0000"
    sms_contact_phone: str = "010-0000-0000"
    booking_url: str = "https://example.com/booking"
    info_url: str = "https://example.com/info"
    phone_consultation_info: str = "전화 상담: 평일 09:00–18:00 (예약제)"
    visit_consultation_info: str = "방문 상담: 평일 10:00–17:00 (사전 예약제)"
    reservation_guidance: str = (
        "온라인 예약 페이지에서 희망 일정을 선택해 신청하실 수 있으며, "
        "변경·취소 문의는 문자로 남겨 주시면 담당자가 확인 후 안내해 드립니다."
    )
    business_summary: str = "예약 안내, 기본 문의 응대 및 담당자 회신 접수를 지원하는 상담센터입니다."
    service_categories: list[str] = Field(
        default_factory=lambda: [
            "신규 상담 예약",
            "예약 변경·취소",
            "이용 시간·위치 안내",
            "담당자 회신 요청",
            "기타 일반 문의",
        ]
    )
    assistant_intro: str = (
        "안녕하세요, 샘플 상담센터 AI 상담 도우미입니다. "
        "문의 사항이나 예약 안내가 필요하시면 편하게 말씀해 주세요."
    )
    outbound_intro: str = "안녕하세요, 샘플 상담센터에서 예약 및 일정 안내 차 연락드린 AI 비서입니다."
    out_of_scope_script: str = (
        "죄송하지만 해당 내용은 저희 센터에서 지원하지 않는 업무입니다. "
        "담당자 확인이 필요한 사항이 있으시면 연락처를 남겨 주세요."
    )
    style: str = (
        "차분하고 친절하며 신뢰감 있는 한국어 존댓말을 사용합니다. "
        "전화 통화 호흡에 맞게 한 번에 1~2문장으로 짧고 명확하게 말합니다."
    )
    faq_guidance: list[str] = Field(
        default_factory=lambda: [
            "상담 및 접수 내용은 담당자 확인·회신 목적으로만 안전하게 관리됩니다.",
            "온라인 예약 페이지(https://example.com/booking)에서 24시간 희망 일정을 신청할 수 있습니다.",
            "예약 변경·취소 및 문자 문의는 010-0000-0000 또는 대표 전화(02-0000-0000)로 안내합니다.",
            "운영시간 외 접수된 문의는 다음 영업일 기준 순차적으로 담당자가 연락드립니다.",
        ]
    )
    intake_fields_required: list[str] = Field(
        default_factory=lambda: [
            "성함(또는 원하시는 호칭)",
            "회신 연락처",
            "희망 상담 방식(전화/방문) 및 선호 시간대",
            "간단한 문의 내용",
        ]
    )
    safety_guardrails: list[str] = Field(
        default_factory=lambda: [
            "AI 상담 도우미/AI 비서 신분을 명확히 고지하고 실제 직원이나 자격을 갖춘 대리인을 사칭하지 않습니다.",
            "이 채널은 기본 안내·상담 접수·예약 확인 전용이며, 확정 약속이나 의학적·법률적 판단 등 전문적 결론을 단정하지 않습니다.",
            "민감한 금융·인증 정보를 절대 요구하거나 생성하지 않으며, 확인이 필요한 사항은 담당자 회신으로 연결합니다.",
        ]
    )
    allowed_disclosure: list[str] = Field(
        default_factory=lambda: [
            "센터명, 위치(서울특별시 중구 세종대로 100, 3층), 대표 전화(02-0000-0000), 문자 안내 번호(010-0000-0000), 온라인 예약(https://example.com/booking), 안내 페이지(https://example.com/info)",
            "전화 상담 및 방문 상담 운영시간, 예약 변경·취소 절차, 담당자 회신 접수 안내",
        ]
    )
    forbidden_topics: list[str] = Field(
        default_factory=lambda: [
            "주민등록번호",
            "계좌번호 및 비밀번호",
            "신용카드 번호 및 CVC",
            "인증번호(OTP) 및 보안카드",
            "상세 집 주소 및 실시간 위치",
            "금전 송금·결제·계약 승인",
            "불필요한 민감 개인정보 요구",
        ]
    )


DEFAULT_CARTESIA_KO_VOICE_ID = "15628352-2ede-4f1b-89e6-ceda0c983fbc"  # Jiwoo - Service Specialist


class TTSConfig(BaseModel):
    provider: Literal["cartesia", "livekit_inference"] = "cartesia"
    model: str = "sonic-3"
    language: str = "ko"
    voice_id: str = DEFAULT_CARTESIA_KO_VOICE_ID
    speed: float = 1.0


class STTConfig(BaseModel):
    provider: Literal["cartesia", "livekit_inference"] = "livekit_inference"
    model: str = "deepgram/nova-3"
    language: str = "ko"


class LLMConfig(BaseModel):
    provider: Literal["livekit_inference", "openai", "google"] = "livekit_inference"
    model: str = "google/gemma-4-31b-it"
    temperature: float = 0.3


class VADConfig(BaseModel):
    provider: Literal["silero", "livekit_inference"] = "silero"
    activation_threshold: float = Field(default=0.65, ge=0.1, le=0.99)
    min_speech_duration: float = 0.15
    min_silence_duration: float = 0.35


class TurnDetectionConfig(BaseModel):
    enabled: bool = True
    min_endpointing_delay: float = Field(default=0.15, ge=0.0)
    max_endpointing_delay: float = Field(default=1.5, ge=0.0)
    preemptive_generation: bool = True
    preemptive_tts: bool = False
    allow_interruptions: bool = True
    min_interruption_duration: float = 0.6
    min_interruption_words: int = Field(default=2, ge=0)
    false_interruption_timeout: float = Field(default=1.5, ge=0.0)
    resume_false_interruption: bool = True


class RealtimeConfig(BaseModel):
    provider: Literal["livekit_inference"] = "livekit_inference"
    model: str = "openai/gpt-realtime-2.1"
    voice: str = "marin"
    speed: float = Field(default=1.08, ge=0.25, le=1.5)
    vad_threshold: float = Field(default=0.55, ge=0.1, le=0.99)
    silence_duration_ms: int = Field(default=260, ge=150, le=2000)
    prefix_padding_ms: int = Field(default=250, ge=0, le=1000)
    noise_reduction: RealtimeNoiseReductionMode = "near_field"
    reasoning_effort: RealtimeReasoningEffortMode | None = "minimal"
    transcription_model: str = "gpt-4o-mini-transcribe"
    transcription_language: str = "ko"


class VoicePipelineConfig(BaseModel):
    mode: VoicePipelineMode = "realtime"
    realtime: RealtimeConfig = Field(default_factory=RealtimeConfig)
    tts: TTSConfig = Field(default_factory=TTSConfig)
    stt: STTConfig = Field(default_factory=STTConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    vad: VADConfig = Field(default_factory=VADConfig)
    turn_detection: TurnDetectionConfig = Field(default_factory=TurnDetectionConfig)


class BookingApiConfig(BaseModel):
    enabled: bool = False
    base_url: str = "https://example.com"
    timeout_sec: float = Field(default=3.0, ge=0.5, le=30.0)
    cache_ttl_sec: float = Field(default=60.0, ge=0.0, le=3600.0)


class BridgeConfig(BaseModel):
    adb_serial: str = ""
    host: str = "127.0.0.1"
    control_port: int = 18765
    audio_port: int = 18766
    auth_token: str = ""
    auto_adb_forward: bool = True
    poll_reconnect_sec: float = 2.0
    mute_mic_during_call: bool = False
    samsung_uplink_mode: SamsungUplinkMode = "translation_tx_mute"
    downlink_channel_mode: DownlinkChannelMode = "auto_rx"
    downlink_echo_suppress_mode: DownlinkEchoSuppressMode = "off"
    echo_gate_hangover_ms: int = Field(default=350, ge=0, le=1000)


class GatewayConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 18780
    auth_token: str = ""
    db_path: str = "data/calls.db"
    agent_name: str = "call-agent"
    aec_enabled: bool = True
    aec_stream_delay_ms: int = Field(default=80, ge=0, le=1000)
    aec_noise_suppression: bool = False
    aec_high_pass_filter: bool = True


class McpConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = Field(default=18781, ge=1, le=65535)
    path: str = "/mcp"
    auth_token: str = ""
    allowed_hosts: list[str] = Field(default_factory=lambda: ["127.0.0.1:*", "localhost:*", "[::1]:*"])
    stateless_http: bool = True
    json_response: bool = True


class NotifierConfig(BaseModel):
    local_log: bool = True
    admin_webhook_enabled: bool = False
    admin_webhook_url: str = ""
    admin_webhook_token: str = ""
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    slack_enabled: bool = False
    slack_webhook_url: str = ""
    agent_relay_enabled: bool = False
    agent_relay_url: str = ""
    agent_relay_token: str = ""


class AppConfig(BaseModel):
    inbound: InboundConfig = Field(default_factory=InboundConfig)
    outbound: OutboundConfig = Field(default_factory=OutboundConfig)
    sip: SipConfig = Field(default_factory=SipConfig)
    sms: SmsConfig = Field(default_factory=SmsConfig)
    persona: PersonaConfig = Field(default_factory=PersonaConfig)
    personal_persona: PersonalPersonaConfig = Field(default_factory=PersonalPersonaConfig)
    booking_api: BookingApiConfig = Field(default_factory=BookingApiConfig)
    voice_pipeline: VoicePipelineConfig = Field(default_factory=VoicePipelineConfig)
    bridge: BridgeConfig = Field(default_factory=BridgeConfig)
    gateway: GatewayConfig = Field(default_factory=GatewayConfig)
    mcp: McpConfig = Field(default_factory=McpConfig)
    notifier: NotifierConfig = Field(default_factory=NotifierConfig)


def normalize_phone_number(raw: str | None) -> str:
    """Normalize phone numbers, converting Korean +82 / 82 prefixes to local 0-prefixed digits."""
    if not raw:
        return ""
    cleaned = re.sub(r"[\s\-().]", "", raw.strip())
    if not cleaned:
        return ""
    if cleaned.startswith("0082"):
        cleaned = "+" + cleaned[2:]
    if cleaned.startswith("+82"):
        rest = re.sub(r"\D", "", cleaned[3:])
        if not rest:
            return ""
        return rest if rest.startswith("0") or re.fullmatch(r"1[568]\d{6}", rest) else f"0{rest}"
    digits = re.sub(r"\D", "", cleaned)
    if digits.startswith("82") and len(digits) >= 10:
        rest = digits[2:]
        return rest if rest.startswith("0") or re.fullmatch(r"1[568]\d{6}", rest) else f"0{rest}"
    return digits or cleaned


def normalize_e164(raw: str | None) -> str:
    """Normalize a phone number into E.164-like form (`+<digits>`) for routing/dialing.

    Korean domestic formats (`010...`, `02...`, `031...`) are mapped to `+82...`.
    Short codes / emergency numbers stay as bare digits.
    """
    if not raw:
        return ""
    cleaned = re.sub(r"[\s\-().]", "", raw.strip())
    if not cleaned:
        return ""
    if cleaned.startswith("+"):
        digits = re.sub(r"\D", "", cleaned)
        return f"+{digits}" if digits else ""
    digits = re.sub(r"\D", "", cleaned)
    if not digits:
        return ""
    # Korean carrier selection precedes the international country code.
    for carrier in ("00700", "001", "002"):
        if digits.startswith(carrier) and len(digits) >= len(carrier) + 10:
            # A standard 00 + NANP number has exactly 13 digits.
            if carrier == "001" and len(digits) == 13 and not re.match(r"001[\s.-]", raw.strip()):
                break
            return "+" + digits[len(carrier):]
    if digits.startswith("00") and len(digits) > 4:
        return f"+{digits[2:]}"
    if digits.startswith("011") and len(digits) >= 12:
        return f"+{digits[3:]}"
    if digits.startswith("82") and len(digits) >= 10:
        return f"+{digits}"
    if digits.startswith("0"):
        return f"+82{digits[1:]}"
    if re.fullmatch(r"1[568]\d{6}", digits):
        return f"+82{digits}"
    return digits


def route_transport(
    raw_number: str,
    *,
    requested: str = "auto",
    default: str = "auto",
) -> tuple[TransportKind, str]:
    """Choose the transport (`android` | `sip`) for an outbound number.

    Explicit `android`/`sip` always wins (caller override). Otherwise `default` applies
    when it is explicit. In `auto`, Korean numbers (domestic notation or `+82`) route to
    `android`; other international E.164 numbers route to `sip`.
    """
    req = (requested or "auto").strip().lower()
    if req in ("android", "sip"):
        return req, "explicit_override"  # type: ignore[return-value]
    dflt = (default or "auto").strip().lower()
    if dflt in ("android", "sip"):
        return dflt, "policy_default"  # type: ignore[return-value]
    e164 = normalize_e164(raw_number)
    if e164.startswith("+82"):
        return "android", "auto_kr_android"
    if e164.startswith("+") and len(e164) > 2:
        return "sip", "auto_intl_sip"
    return "android", "auto_domestic_android"


def resolve_language(language: str | None, e164_number: str) -> str:
    """Resolve BCP-47 language tag from explicit value or target country code."""
    if language and language.strip():
        raw = language.strip().replace("_", "-").lower()
        mapping = {"ko": "ko-KR", "ko-kr": "ko-KR", "ja": "ja-JP", "ja-jp": "ja-JP", "en": "en-US", "en-us": "en-US"}
        return mapping.get(raw, language.strip())
    if e164_number.startswith("+81"):
        return "ja-JP"
    if e164_number.startswith("+1"):
        return "en-US"
    return "ko-KR"


def transcription_language_for(language: str | None) -> str:
    """Return the 2-letter transcription/STT language code (defaults to `ko`)."""
    if not language:
        return "ko"
    prefix = language.strip().replace("_", "-").lower()[:2]
    if prefix in ("ko", "ja", "en"):
        return prefix
    return "ko"


def should_answer_inbound(
    policy: InboundConfig,
    number: str | None,
    contact_name: str | None = None,
) -> tuple[bool, str]:
    """Evaluate inbound call policy and return (should_answer, reason)."""
    if policy.mode == "disabled":
        return False, "inbound_disabled"

    norm_number = normalize_phone_number(number)
    norm_blocklist = {normalize_phone_number(n) for n in policy.blocklist if normalize_phone_number(n)}
    if norm_number and norm_number in norm_blocklist:
        return False, "blocklisted"

    if policy.mode == "whitelist":
        norm_allowlist = {normalize_phone_number(n) for n in policy.allowlist if normalize_phone_number(n)}
        if norm_number and norm_number in norm_allowlist:
            return True, "whitelisted"
        return False, "not_in_allowlist"

    if policy.mode == "non_contacts":
        has_contact = bool(contact_name and contact_name.strip())
        if has_contact:
            return False, "known_contact"
        return True, "non_contact"

    if policy.mode == "all":
        return True, "all_allowed"

    return False, f"unsupported_mode:{policy.mode}"


_EMERGENCY_AND_PUBLIC_NUMBERS: frozenset[str] = frozenset(
    {
        "112",
        "119",
        "110",
        "111",
        "113",
        "114",
        "117",
        "118",
        "120",
        "122",
        "125",
        "128",
        "129",
        "1300",
        "1301",
        "1339",
        "1366",
        "1388",
        "182",
        "911",
        "999",
    }
)


def should_allow_outbound(policy: OutboundConfig, number: str | None) -> tuple[bool, str]:
    """Evaluate outbound call safety policy and return (allowed, reason)."""
    raw = (number or "").strip()
    norm_number = normalize_phone_number(raw)
    if not norm_number:
        return False, "missing_number"

    cleaned_raw = re.sub(r"[\s\-().]", "", raw)
    if cleaned_raw.startswith("+"):
        cleaned_raw = cleaned_raw[1:]
    if not cleaned_raw.isdigit() or not norm_number.isdigit():
        return False, "invalid_number"

    if policy.mode == "disabled":
        return False, "outbound_disabled"

    if policy.block_emergency_and_paid:
        if norm_number in _EMERGENCY_AND_PUBLIC_NUMBERS:
            return False, "emergency_number_blocked"
        if norm_number.startswith("060"):
            return False, "paid_number_blocked"
        if len(norm_number) < 8:
            return False, "shortcode_blocked"

    norm_blocklist = {normalize_phone_number(n) for n in policy.blocklist if normalize_phone_number(n)}
    if norm_number in norm_blocklist:
        return False, "blocklisted"

    if policy.mode == "whitelist":
        norm_allowlist = {normalize_phone_number(n) for n in policy.allowlist if normalize_phone_number(n)}
        if norm_number in norm_allowlist:
            return True, "whitelisted"
        return False, "not_in_allowlist"

    if policy.mode == "all":
        return True, "all_allowed"

    return False, f"unsupported_mode:{policy.mode}"


_SMS_AUTO_FILTER_PATTERNS = (
    re.compile(r"\[web발신\]", re.IGNORECASE),
    re.compile(r"인증번호"),
    re.compile(r"(?<![A-Za-z])otp(?![A-Za-z])", re.IGNORECASE),
    re.compile(r"보안코드"),
    re.compile(r"본인확인"),
)


def should_reply_inbound_sms(
    policy: SmsConfig,
    number: str | None,
    body: str | None = None,
    contact_name: str | None = None,
) -> tuple[bool, str]:
    """Evaluate inbound SMS auto-reply policy and return (should_reply, reason)."""
    if not policy.enabled:
        return False, "sms_disabled"
    if policy.inbound_reply_mode == "disabled":
        return False, "inbound_sms_disabled"

    norm_number = normalize_phone_number(number)
    if not norm_number:
        return False, "missing_number"

    norm_blocklist = {normalize_phone_number(n) for n in policy.blocklist if normalize_phone_number(n)}
    if norm_number in norm_blocklist:
        return False, "blocklisted"

    if policy.ignore_shortcodes:
        if not norm_number.isdigit() or len(norm_number) < 10 or not norm_number.startswith("010"):
            return False, "shortcode_blocked"

    text = (body or "").strip()
    if not text:
        return False, "empty_body"

    if any(pat.search(text) for pat in _SMS_AUTO_FILTER_PATTERNS):
        return False, "filtered_automated_sms"

    if policy.inbound_reply_mode == "whitelist":
        norm_allowlist = {normalize_phone_number(n) for n in policy.allowlist if normalize_phone_number(n)}
        if norm_number in norm_allowlist:
            return True, "whitelisted"
        return False, "not_in_allowlist"

    if policy.inbound_reply_mode == "non_contacts":
        has_contact = bool(contact_name and contact_name.strip())
        if has_contact:
            return False, "known_contact"
        return True, "non_contact"

    if policy.inbound_reply_mode == "all":
        return True, "all_allowed"

    return False, f"unsupported_mode:{policy.inbound_reply_mode}"


def load_runtime_env(
    *,
    project_env_path: str | Path | None = None,
    livekit_env_path: str | Path | None = None,
) -> list[Path]:
    """Load env files with priority: process env > project .env > LIVEKIT_ENV_FILE (~/.config/android-call-agent/livekit.env)."""
    loaded_files: list[Path] = []

    proj_env = Path(project_env_path).expanduser() if project_env_path is not None else Path(".env")
    if proj_env.is_file():
        load_dotenv(proj_env, override=False)
        loaded_files.append(proj_env)

    if livekit_env_path is not None:
        lk_env = Path(livekit_env_path).expanduser()
    else:
        env_override = os.getenv("LIVEKIT_ENV_FILE", "").strip()
        lk_env = Path(env_override).expanduser() if env_override else DEFAULT_LIVEKIT_ENV_PATH

    if lk_env.is_file():
        load_dotenv(lk_env, override=False)
        loaded_files.append(lk_env)

    return loaded_files


def load_config(config_path: str | Path | None = None, *, load_env: bool = True) -> AppConfig:
    """Load application configuration from optional YAML file and environment variables."""
    if load_env:
        load_runtime_env()

    raw_data: dict = {}
    chosen_path: Path | None = None
    if config_path is not None:
        chosen_path = Path(config_path)
    else:
        env_path = env_get("CALL_AGENT_CONFIG_PATH", "FLIP4_CONFIG_PATH")
        if env_path:
            chosen_path = Path(env_path)
        elif Path("config.yaml").exists():
            chosen_path = Path("config.yaml")

    if chosen_path is not None and chosen_path.exists():
        loaded = yaml.safe_load(chosen_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw_data = loaded

    cfg = AppConfig.model_validate(raw_data)

    # Apply safe environment overrides without exposing secret values in logs
    env_voice = os.getenv("CARTESIA_VOICE_ID", "").strip()
    if env_voice:
        cfg.voice_pipeline.tts.voice_id = env_voice

    env_serial = (
        env_get("CALL_AGENT_ADB_SERIAL", "FLIP4_ADB_SERIAL")
        or os.getenv("ADB_SERIAL", "").strip()
    )
    if env_serial and env_serial != "<YOUR_ADB_SERIAL>":
        cfg.bridge.adb_serial = env_serial

    env_bridge_token = (
        env_get("CALL_AGENT_BRIDGE_TOKEN")
        or os.getenv("BRIDGE_AUTH_TOKEN", "").strip()
        or os.getenv("FLIP4_BRIDGE_TOKEN", "").strip()
    )
    if env_bridge_token:
        cfg.bridge.auth_token = env_bridge_token

    env_booking_url = os.getenv("BOOKING_API_BASE_URL", "").strip()
    if env_booking_url and env_booking_url.startswith(("http://", "https://")):
        cfg.booking_api.base_url = env_booking_url.rstrip("/")

    env_token = os.getenv("GATEWAY_AUTH_TOKEN", "").strip()
    if env_token:
        cfg.gateway.auth_token = env_token

    env_mcp_token = os.getenv("MCP_AUTH_TOKEN", "").strip()
    if env_mcp_token:
        cfg.mcp.auth_token = env_mcp_token

    env_mcp_host = os.getenv("MCP_HOST", "").strip()
    if env_mcp_host:
        cfg.mcp.host = env_mcp_host

    env_mcp_port = os.getenv("MCP_PORT", "").strip()
    if env_mcp_port:
        try:
            parsed_port = int(env_mcp_port)
            if 1 <= parsed_port <= 65535:
                cfg.mcp.port = parsed_port
        except ValueError:
            pass

    env_mcp_allowed_hosts = os.getenv("MCP_ALLOWED_HOSTS", "").strip()
    if env_mcp_allowed_hosts:
        hosts = [h.strip() for h in env_mcp_allowed_hosts.split(",") if h.strip()]
        if hosts:
            cfg.mcp.allowed_hosts = hosts

    env_db = env_get("CALL_AGENT_DB_PATH", "FLIP4_DB_PATH")
    if env_db:
        cfg.gateway.db_path = env_db

    admin_url = os.getenv("ADMIN_WEBHOOK_URL", "").strip()
    if admin_url:
        cfg.notifier.admin_webhook_url = admin_url
        cfg.notifier.admin_webhook_token = os.getenv("ADMIN_WEBHOOK_TOKEN", "").strip()
        cfg.notifier.admin_webhook_enabled = True

    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if tg_token and tg_chat:
        cfg.notifier.telegram_bot_token = tg_token
        cfg.notifier.telegram_chat_id = tg_chat
        cfg.notifier.telegram_enabled = True

    slack_url = os.getenv("SLACK_WEBHOOK_URL", "").strip()
    if slack_url:
        cfg.notifier.slack_webhook_url = slack_url
        cfg.notifier.slack_enabled = True

    relay_url = os.getenv("AGENT_RELAY_URL", "").strip()
    if relay_url:
        cfg.notifier.agent_relay_url = relay_url
        cfg.notifier.agent_relay_token = os.getenv("AGENT_RELAY_TOKEN", "").strip()
        cfg.notifier.agent_relay_enabled = True

    return cfg
