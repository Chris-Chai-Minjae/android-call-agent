from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable, Awaitable, Callable
import inspect
import json
import logging
import os
import re
import time
import uuid
from typing import Any

from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    JobContext,
    JobProcess,
    RunContext,
    cli,
    function_tool,
    inference,
    room_io,
)
from livekit.agents.inference.realtime import RealtimeModel
from livekit.plugins import cartesia, silero
from openai.types.realtime.audio_transcription import AudioTranscription
from openai.types.realtime.realtime_audio_input_turn_detection import ServerVad
from openai.types.realtime.realtime_reasoning import RealtimeReasoning

from .config import (
    AppConfig,
    PersonaConfig,
    PersonalPersonaConfig,
    load_config,
    load_runtime_env,
    normalize_e164,
    normalize_phone_number,
    resolve_language,
    should_answer_inbound,
    transcription_language_for,
)
from .etiquette import EtiquetteGate, load_etiquette_policy
from .extractor import extract_evidence, turns_from_call_records
from .booking_client import BookingClient, format_availability_summary
from .hold_detector import HoldDetector
from .ivr import IvrNavigator
from .models import HoldState, IvrMode
from .notifier import (
    CallSummaryPayload,
    IntakeFields,
    build_notifier,
    deliver_admin_webhook,
)
from .safety import PreDialGuard
from .sip_transport import dtmf_code_for_digit
from .store import CallRecord, CallStore, TranscriptTurn, utc_now_iso
from .whisper import WhisperManager

logger = logging.getLogger(__name__)


def prewarm(proc: JobProcess) -> None:
    """Preload Silero VAD once per worker process before LiveKit FFI room connections start."""
    cfg = load_config()
    vp = cfg.voice_pipeline
    if vp.mode == "pipeline" and vp.vad.provider == "silero":
        proc.userdata["vad"] = silero.VAD.load(
            min_speech_duration=vp.vad.min_speech_duration,
            min_silence_duration=vp.vad.min_silence_duration,
            activation_threshold=vp.vad.activation_threshold,
            sample_rate=16000,
        )
        logger.info("Prewarmed silero.VAD in worker process (pid=%s)", os.getpid())


server = AgentServer(setup_fnc=prewarm, num_idle_processes=1, load_threshold=float("inf"))

_PHONE_PATTERN = re.compile(r"(?:\+?82[-\s]?)?0?(?:10|11|16|17|18|19|2|[3-6][1-5]|70)[-\s]?\d{3,4}[-\s]?\d{4}")
_TIME_PATTERN = re.compile(r"(?:오늘|내일|모레|월요일|화요일|수요일|목요일|금요일|토요일|일요일|오전|오후|\d{1,2}시(?:\s*\d{1,2}분)?)")
PREWARM_CALL_ACTIVE_TIMEOUT_SEC: float = 30.0
SEND_SMS_RESULT_TIMEOUT_SEC: float = 6.0
FAREWELL_SPEECH_TIMEOUT_SEC: float = 8.0
_IVR_PROMPT_RE = re.compile(
    r"(?:\bpress\s+[0-9*#]\b|\bfor\s+\w+[,\s]+press\b|눌러주세요|번호를\s*누르|押してください|番を押)",
    re.IGNORECASE,
)


def caller_from_sip_attributes(attributes: dict[str, Any] | None) -> str:
    """Read the caller phone number from LiveKit SIP participant attributes."""
    if not isinstance(attributes, dict):
        return ""
    for key in ("sip.phoneNumber", "sip.callerNumber"):
        value = attributes.get(key)
        if value:
            return str(value).strip()
    return ""


def is_sip_participant(participant: Any) -> bool:
    kind = getattr(participant, "kind", None)
    try:
        from livekit import rtc

        return kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP
    except Exception:
        return kind is not None and "SIP" in str(kind)


def evaluate_inbound_sip_participant(
    config: AppConfig,
    participant: Any,
    *,
    contact_name: str | None = None,
) -> dict[str, Any]:
    """Detect an inbound SIP participant and apply the inbound policy gate."""
    caller = caller_from_sip_attributes(getattr(participant, "attributes", {}))
    if not is_sip_participant(participant):
        return {"is_sip": False, "allowed": False, "caller": "", "policy_reason": "not_sip_participant"}
    if not config.inbound.sip_enabled:
        return {
            "is_sip": True,
            "allowed": False,
            "caller": caller,
            "policy_reason": "inbound_sip_disabled",
        }
    allowed, reason = should_answer_inbound(config.inbound, caller, contact_name)
    norm_caller = normalize_e164(caller) or caller
    return {
        "is_sip": True,
        "allowed": allowed,
        "caller": norm_caller,
        "policy_reason": reason,
        "language": resolve_language(None, norm_caller),
    }


def _looks_like_ivr_prompt(text: str) -> bool:
    return bool(_IVR_PROMPT_RE.search(text or ""))


def _build_multilingual_system_instructions(metadata: dict[str, Any], language: str) -> str:
    """Build compact non-Korean instructions for SIP calls based on the etiquette pack."""
    policy = load_etiquette_policy(language)
    label = {"ja-JP": "日本語", "en-US": "English"}.get(policy.lang, policy.lang)
    direction = str(metadata.get("direction", "outbound"))
    caller_number = str(metadata.get("caller_number", ""))
    target_name = str(metadata.get("target_name") or metadata.get("contact_name") or "")
    purpose = str(metadata.get("outbound_purpose", ""))
    context = str(metadata.get("outbound_context", ""))
    target = target_name or caller_number or "the recipient"
    return (
        f"[LANGUAGE] Speak only in {label}. Do not mix other languages. Keep every turn to 1-2 short sentences.\n"
        f"[CALL] {direction} call to {target} ({caller_number}).\n"
        f"[PURPOSE] {purpose or 'general inquiry'}. Context: {context or 'none'}. Do not invent facts or commitments.\n"
        f"[STYLE] Natural telephone pace, polite and concise. Greeting suggestion: \"{policy.default_greeting}\"\n"
        f"[TOOLS] IVR navigation is managed separately. Do not duplicate automatic or operator `send_dtmf` actions.\n"
        f"[END] When the task is done, say a clear farewell containing {list(policy.required_farewell_phrases)} "
        f"(for example \"{policy.default_farewell}\") and only then call `end_call`."
    )


def build_system_instructions(
    metadata: dict[str, Any],
    persona: PersonaConfig,
    personal_persona: PersonalPersonaConfig | None = None,
) -> str:
    """Build compact system instructions preserving canonical persona and guardrails."""
    metadata_language = str(metadata.get("language") or "").strip()
    if metadata_language and transcription_language_for(metadata_language) != "ko":
        return _build_multilingual_system_instructions(metadata, metadata_language)
    direction = str(metadata.get("direction", "inbound"))
    caller_number = str(metadata.get("caller_number", ""))
    contact_name = str(metadata.get("contact_name", ""))
    purpose = str(metadata.get("outbound_purpose", ""))
    context = str(metadata.get("outbound_context", ""))
    persona_mode = str(metadata.get("persona_mode") or "organization")
    caller_identity = str(metadata.get("caller_identity") or "").strip()

    if persona_mode == "personal":
        p_cfg = personal_persona or PersonalPersonaConfig()
        target = f"{contact_name} ({caller_number})" if contact_name else (caller_number or "상대방")
        if caller_identity:
            intro_rule = (
                f"첫인사에서 '{caller_identity} 측 요청으로 대신 연락드린 AI 비서'라고 자연스럽게 소개하세요."
            )
        else:
            intro_rule = (
                f"첫인사:\"{p_cfg.default_intro}\" (요청자 이름이나 특정 상호·소속을 임의로 지어내거나 언급하지 마세요.)"
            )
        forbidden = "·".join(p_cfg.forbidden_topics)
        return (
            f"{intro_rule}\n"
            f"대상:{target}|목적:{purpose or '안내'}|참고:{context or '없음'}(임의약속 금지)\n"
            f"[신분]AI 비서임을 분명히 밝히고 사람을 사칭하지 마세요.\n"
            f"[어조]{p_cfg.style} 자기소개 반복·느린 발화 금지, 경쾌한 일반 전화 속도로 말하세요.\n"
            f"[언어]한국어 답변에 영어 단어를 섞지 말고 자연스러운 한국어만 사용하세요.\n"
            f"[문자]상대방이 요청할 때만 `send_sms_to_caller` 도구로 안내 문자를 보내세요.\n"
            f"[금지]{forbidden} 등 민감정보 요구·안내 및 임의 결정을 금지합니다.\n"
            f"[종료]대화가 진행 중일 때는 `end_call`을 호출하지 말고, 용건 완료 후 ‘감사합니다’로 정중히 감사 끝인사를 마친 다음에만 `end_call`을 호출하세요."
        )

    farewell = "먼저 감사 끝인사를 마친 다음에만" if direction == "outbound" else "먼저 끝인사를 마친 다음에만"
    categories = ", ".join(persona.service_categories)
    address_text = (
        f"{persona.office_address} / {persona.secondary_address}"
        if persona.secondary_address.strip()
        else persona.office_address
    )
    office_block = (
        f"[기관]{persona.business_name}({address_text}) 담당:{persona.representative_name}|"
        f"대표전화:{persona.office_phone}|문자:{persona.sms_contact_phone}|"
        f"예약:{persona.booking_url}|안내:{persona.info_url}\n"
        f"[상담]{persona.phone_consultation_info}/{persona.visit_consultation_info}\n"
        f"[안내]{persona.reservation_guidance}\n"
        f"[소개]{persona.business_summary}|유형:{categories}\n"
        f"[범위]기본 안내·상담 접수·실시간 예약 가능 시간 조회 전용. 지원 범위 외 문의:\"{persona.out_of_scope_script}\"\n"
        f"[도구]예약 가능 시간·날짜 문의 시 `check_consultation_availability` 호출, 요청 시에만 `send_sms_to_caller`로 예약 링크·주소·번호 발송.\n"
        f"[어조]{persona.style} 자기소개 반복·느린 발화 금지. 1~2문장 이내로 간결하게.\n"
        f"[준수]AI 상담 도우미/AI 비서 신분 고지(실제 직원·전문가 사칭 금지), 확정 약속·전문 판단 단정 금지.\n"
        f"[금지]주민등록번호·계좌번호·비밀번호·신용카드·인증번호(OTP)·상세 집 주소·실시간 위치·송금·결제 요구·생성 금지.\n"
        f"[언어]한국어 답변에 불필요한 영어 단어를 섞지 말고 자연스러운 한국어만 사용하세요.\n"
        f"[연결]담당자 바로 연결 요청 시 AI 비서라 실시간 전화 연결이 어렵고 성함과 연락처를 남겨 주시면 확인 후 회신 안내드리겠다고 답하세요.\n"
        f"[종료]질문·상담 예약 요청·음성 테스트를 진행 중일 때는 절대 `end_call`을 호출하지 마세요. "
        f"종료 확인 후 {farewell} `end_call`을 호출하세요."
    )

    if direction == "outbound":
        target = f"{contact_name} ({caller_number})" if contact_name else (caller_number or "상대방")
        return (
            f"첫인사:\"{persona.outbound_intro}\"\n"
            f"대상:{target}|목적:{purpose or '안내'}|참고:{context or '없음'}(임의약속 금지)\n"
            f"{office_block}"
        )

    caller_label = f"{contact_name} ({caller_number})" if contact_name else (caller_number or "발신자")
    return (
        f"발신:{caller_label}|첫인사:\"{persona.assistant_intro}\"\n"
        f"접수:성함·연락처·방식/시간·문의내용→{persona.representative_name} 전달.\n"
        f"{office_block}"
    )


def extract_intake_fields(
    metadata: dict[str, Any],
    turns: list[TranscriptTurn],
) -> tuple[IntakeFields, bool]:
    """Extract structured intake fields and follow-up flag from caller turns and metadata."""
    caller_turns = [t.text.strip() for t in turns if t.speaker == "caller" and t.text.strip()]
    joined = " ".join(caller_turns)

    contact_name = str(metadata.get("contact_name", "") or "").strip()
    caller_name: str | None = contact_name or None
    if caller_name is None:
        m_name = re.search(r"(?:제\s*이름은|성함은|저는)\s*([가-힣A-Za-z]{2,10})(?:입니다|이에요|예요|라고)", joined)
        if m_name:
            caller_name = m_name.group(1)

    callback_number: str | None = None
    m_phone = _PHONE_PATTERN.search(joined)
    if m_phone:
        callback_number = normalize_phone_number(m_phone.group(0)) or m_phone.group(0)
    else:
        meta_num = normalize_phone_number(str(metadata.get("caller_number", "") or ""))
        callback_number = meta_num or None

    direction = str(metadata.get("direction", "inbound"))
    persona_mode = str(metadata.get("persona_mode") or "organization")

    time_matches = _TIME_PATTERN.findall(joined)
    preferred_time = " ".join(dict.fromkeys(time_matches)) if time_matches else None

    if persona_mode == "personal":
        follow_up_needed = any(k in joined for k in ("전화", "연락", "회신", "콜백", "다시", "부탁"))
        return (
            IntakeFields(
                caller_name=caller_name,
                callback_number=callback_number,
                consultation_type=None,
                preferred_time=preferred_time,
                inquiry_category=None,
            ),
            follow_up_needed,
        )

    consultation_type: str | None = None
    if "방문" in joined:
        consultation_type = "visit"
    elif "전화" in joined:
        consultation_type = "phone"
    elif "온라인" in joined or "홈페이지" in joined:
        consultation_type = "online"

    inquiry_category: str | None = None
    if any(k in joined for k in ("취소", "변경", "일정 변경", "예약 취소")):
        inquiry_category = "예약 변경·취소"
    elif any(k in joined for k in ("예약", "방문", "전화 상담", "상담", "일정")):
        inquiry_category = "상담·예약 문의"
    elif any(k in joined for k in ("위치", "주소", "주차", "운영시간", "영업시간", "비용", "가격", "요금")):
        inquiry_category = "이용 안내 문의"
    elif caller_turns:
        inquiry_category = "일반 문의"

    follow_up_needed = False
    if direction == "inbound" and caller_turns:
        follow_up_needed = True
    elif any(k in joined for k in ("전화", "연락", "회신", "예약", "상담", "콜백", "다시", "부탁")):
        follow_up_needed = True

    return (
        IntakeFields(
            caller_name=caller_name,
            callback_number=callback_number,
            consultation_type=consultation_type,
            preferred_time=preferred_time,
            inquiry_category=inquiry_category,
        ),
        follow_up_needed,
    )


def generate_call_summary(
    metadata: dict[str, Any],
    turns: list[TranscriptTurn],
    *,
    duration_sec: float | None = None,
) -> tuple[str, str]:
    """Generate a structured Korean call summary and follow-up action from transcript turns."""
    direction = "수신" if metadata.get("direction") == "inbound" else "발신"
    caller_number = str(metadata.get("caller_number", "") or "미확인")
    contact_name = str(metadata.get("contact_name", "") or "")
    purpose = str(metadata.get("outbound_purpose", "") or "")
    caller_str = f"{contact_name} ({caller_number})" if contact_name else caller_number

    caller_lines = [t.text.strip() for t in turns if t.speaker == "caller" and t.text.strip()]
    agent_lines = [t.text.strip() for t in turns if t.speaker == "agent" and t.text.strip()]

    key_content = " / ".join(caller_lines[:3]) if caller_lines else (agent_lines[0] if agent_lines else "발화 기록 없음")
    if len(key_content) > 220:
        key_content = key_content[:217] + "..."

    dur_text = f"{duration_sec:.1f}초" if duration_sec is not None else "미측정"
    summary_parts = [
        f"통화유형: {direction} ({dur_text})",
        f"상대방: {caller_str}",
    ]
    if purpose:
        summary_parts.append(f"목적: {purpose}")
    summary_parts.append(f"핵심내용: {key_content}")
    summary = " | ".join(summary_parts)

    _intake, follow_up_needed = extract_intake_fields(metadata, turns)
    persona_mode = str(metadata.get("persona_mode") or "organization")
    if persona_mode == "personal":
        if follow_up_needed and caller_lines:
            followup = f"{caller_str}에게 회신 연락 필요"
        else:
            followup = "개인 발신 결과 확인"
    elif follow_up_needed:
        if any(k in " ".join(caller_lines) for k in ("전화", "연락", "회신", "콜백", "다시", "부탁")):
            followup = f"{caller_str}에게 회신 연락 필요"
        else:
            followup = f"{caller_str} 문의 접수 확인 및 회신 필요"
    elif direction == "발신":
        followup = "발신 결과 확인"
    else:
        followup = "추가 조치 없음"

    return summary, followup


class PersonalCallAssistant(Agent):
    """LiveKit Voice Agent for personal outbound phone calls without organization tools."""

    def _make_send_dtmf_tool(self) -> Any:
        @function_tool
        async def send_dtmf(digit: str, reason: str = "ivr") -> str:
            """SIP 통화에서 IVR 메뉴 선택을 위해 DTMF 톤을 보냅니다."""
            return await self._send_dtmf_action(digit, reason)

        return send_dtmf

    async def _send_dtmf_action(self, digit: str, reason: str = "ivr") -> str:
        if self._transport != "sip":
            return "DTMF는 SIP(해외) 통화에서만 지원됩니다."
        clean_digit = str(digit).strip()
        try:
            dtmf_code_for_digit(clean_digit)
        except ValueError as exc:
            return str(exc)
        if await self._publish_dtmf(clean_digit, reason=reason or "ivr") is None:
            return "DTMF 전송 실패."
        self._ivr.record_manual_digit(clean_digit, reason=reason or "ivr")
        return f"DTMF '{clean_digit}' 전송 완료."

    def __init__(
        self,
        *,
        instructions: str,
        ctx: JobContext | None = None,
        call_id: str = "",
        end_call_drain_sec: float = 1.2,
        sms_result_timeout_sec: float = SEND_SMS_RESULT_TIMEOUT_SEC,
        prewarm_release_event: asyncio.Event | None = None,
        prewarm_closed_event: asyncio.Event | None = None,
        transport: str = "android",
        language: str = "ko-KR",
        target_name: str = "",
        ivr_mode: str = "auto",
        preset_digits: list[str] | None = None,
        whisper_instruction: str = "",
        sip_hangup_fn: Callable[[str], Awaitable[None]] | None = None,
        post_farewell_wait_sec: float | None = None,
    ) -> None:
        transport_norm = (transport or "android").strip().lower()
        extra_tools: list[Any] = []
        if transport_norm == "sip":
            extra_tools.append(self._make_send_dtmf_tool())
        super().__init__(instructions=instructions, tools=extra_tools or None)
        self._ctx = ctx
        self._call_id = call_id
        self._end_call_drain_sec = max(0.0, float(end_call_drain_sec))
        self._sms_result_timeout_sec = max(0.01, float(sms_result_timeout_sec))
        self._prewarm_release_event = prewarm_release_event
        self._prewarm_closed_event = prewarm_closed_event
        self._pending_sms_results: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._sms_listener_attached = False
        self._background_control_tasks: set[asyncio.Task[Any]] = set()
        self.end_requested_reason: str | None = None
        self._last_agent_utterance: str = ""
        self._end_call_pending: bool = False
        self._end_call_task: asyncio.Task[None] | None = None
        self._transport = transport_norm
        self._language = (language or "ko-KR").strip() or "ko-KR"
        self._target_name = (target_name or "").strip()
        self._sip_hangup_fn = sip_hangup_fn
        self._session: Any | None = None
        self._etiquette = EtiquetteGate(
            lang=self._language,
            post_farewell_wait_sec=post_farewell_wait_sec,
        )
        try:
            ivr_mode_enum = IvrMode((ivr_mode or "auto").strip().lower())
        except ValueError:
            ivr_mode_enum = IvrMode.AUTO
        self._ivr = IvrNavigator(
            mode=ivr_mode_enum,
            preset_digits=list(preset_digits or []),
        )
        self._hold = HoldDetector()
        self._whispers = WhisperManager()
        self._published_dtmf: list[tuple[int, str]] = []
        self._initial_whisper_instruction = (whisper_instruction or "").strip()
        if self._initial_whisper_instruction:
            self._whispers.queue(call_id, self._initial_whisper_instruction)
        self._ensure_sms_result_listener()

    @property
    def transport(self) -> str:
        return self._transport

    @property
    def etiquette_gate(self) -> EtiquetteGate:
        return self._etiquette

    @property
    def ivr_navigator(self) -> IvrNavigator:
        return self._ivr

    @property
    def hold_detector(self) -> HoldDetector:
        return self._hold

    @property
    def whisper_manager(self) -> WhisperManager:
        return self._whispers

    def attach_session(self, session: Any) -> None:
        self._session = session

    def runtime_audit(self) -> dict[str, Any]:
        """Snapshot IVR/etiquette/hold/whisper audit state for the call ledger."""
        return {
            "ivr_path": [step.model_dump() for step in self._ivr.path],
            "etiquette_verified": self._etiquette.verified,
            "etiquette_state": self._etiquette.state.value,
            "remote_hangup": self._etiquette.remote_hangup,
            "hold_events": list(self._hold.events),
            "whisper_queue": [item.model_dump() for item in self._whispers.get_queue(self._call_id)],
        }

    def build_initial_whisper_note(self) -> str:
        """Return the private system note for the initial whisper instruction (if any)."""
        if not self._initial_whisper_instruction:
            return ""
        injected = self._whispers.inject_pending(self._call_id)
        note = self._whispers.build_private_system_note(injected)
        self._whispers.consume_injected(self._call_id)
        return note

    def _ensure_sms_result_listener(self) -> None:
        if self._sms_listener_attached or self._ctx is None or self._ctx.room is None:
            return
        room_on = getattr(self._ctx.room, "on", None)
        if not callable(room_on):
            return

        def _on_sms_data_received(*args: Any) -> None:
            if not args:
                return
            packet = args[0]
            topic = getattr(packet, "topic", None)
            if topic and topic != "call-control":
                return
            raw_data = getattr(packet, "data", b"")
            if isinstance(raw_data, (bytes, bytearray)):
                raw_str = bytes(raw_data).decode("utf-8", errors="ignore")
            elif isinstance(raw_data, str):
                raw_str = raw_data
            else:
                return
            payload = _parse_json_dict(raw_str)
            msg_type = payload.get("type")
            if msg_type == "send_sms_result":
                self.handle_sms_result(payload)
            elif self._transport != "sip" or getattr(packet, "participant", None) is not None:
                return
            elif msg_type == "send_dtmf":
                task = asyncio.create_task(self.handle_send_dtmf_packet(payload))
                self._background_control_tasks.add(task)
                task.add_done_callback(self._background_control_tasks.discard)
            elif msg_type == "whisper_to_call":
                task = asyncio.create_task(self.handle_whisper_packet(payload))
                self._background_control_tasks.add(task)
                task.add_done_callback(self._background_control_tasks.discard)
            elif msg_type == "cancel_call":
                task = asyncio.create_task(self.handle_cancel_call_packet(payload))
                self._background_control_tasks.add(task)
                task.add_done_callback(self._background_control_tasks.discard)

        room_on("data_received", _on_sms_data_received)
        self._sms_listener_attached = True

    def handle_sms_result(self, payload: dict[str, Any]) -> bool:
        if payload.get("type") != "send_sms_result":
            return False
        pkt_call_id = str(payload.get("call_id") or "")
        if self._call_id and pkt_call_id and pkt_call_id != self._call_id:
            return False
        req_id = str(payload.get("request_id") or "")
        if not req_id:
            return False
        fut = self._pending_sms_results.get(req_id)
        if fut is not None and not fut.done():
            fut.set_result(payload)
            return True
        return False

    async def realtime_audio_output_node(
        self,
        audio: AsyncIterable[Any],
        model_settings: Any,
    ) -> AsyncIterable[Any]:
        if self._prewarm_release_event is not None and not self._prewarm_release_event.is_set():
            await self._prewarm_release_event.wait()
        if self._prewarm_closed_event is not None and self._prewarm_closed_event.is_set():
            return
        async for frame in audio:
            if not self._hold.should_suppress_speech:
                yield frame

    def record_conversation_turn(self, speaker: str, text: str) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        if speaker == "caller":
            self._last_agent_utterance = ""
        elif speaker == "agent":
            if self._end_call_pending and self._etiquette.verified:
                return
            self._last_agent_utterance = clean
            self._etiquette.record_agent_turn(
                self._last_agent_utterance,
                playback_completed=False,
            )

    def _collect_agent_text(self, context: Any) -> str:
        parts: list[str] = []
        if self._last_agent_utterance:
            parts.append(self._last_agent_utterance)
        speech_handle = getattr(context, "speech_handle", None)
        chat_items = getattr(speech_handle, "chat_items", None)
        if chat_items is not None:
            try:
                for item in chat_items:
                    role, txt = _extract_item_text(item)
                    if role == "assistant" and txt:
                        parts.append(txt)
            except TypeError:
                pass
        return " ".join(parts)

    async def _publish_control(self, payload: dict[str, Any]) -> bool:
        if self._ctx is None or self._ctx.room is None:
            return False
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            await self._ctx.room.local_participant.publish_data(
                raw,
                reliable=True,
                topic="call-control",
            )
            return True
        except Exception as exc:
            logger.warning(
                "[%s] Failed to publish %s data packet: %s",
                self._call_id,
                payload.get("type"),
                exc,
            )
            return False

    async def _publish_end_call(self, reason: str) -> None:
        if self._prewarm_closed_event is not None and self._prewarm_closed_event.is_set():
            return
        await self._publish_control(
            {"type": "end_call", "reason": reason, "call_id": self._call_id}
        )

    async def _maybe_sip_hangup(self, reason: str) -> None:
        if self._transport != "sip" or self._sip_hangup_fn is None:
            return
        try:
            await self._sip_hangup_fn(reason)
        except Exception as exc:
            logger.warning("[%s] SIP hangup hook failed: %s", self._call_id, type(exc).__name__)

    async def _publish_dtmf(self, digit: str, *, reason: str = "ivr") -> int | None:
        clean_digit = str(digit).strip()
        try:
            code = dtmf_code_for_digit(clean_digit)
            if self._ctx is None or self._ctx.room is None:
                raise RuntimeError("No DTMF connection")
            await self._ctx.room.local_participant.publish_dtmf(code=code, digit=clean_digit)
        except Exception as exc:
            logger.warning("[%s] DTMF publish failed: %s", self._call_id, type(exc).__name__)
            return None
        self._published_dtmf.append((code, clean_digit))
        await self._publish_control(
            {
                "type": "dtmf_sent",
                "call_id": self._call_id,
                "digit": clean_digit,
                "code": code,
                "reason": reason,
            }
        )
        return code

    async def handle_send_dtmf_packet(self, payload: dict[str, Any]) -> dict[str, Any]:
        pkt_call_id = str(payload.get("call_id") or "")
        if self._call_id and pkt_call_id and pkt_call_id != self._call_id:
            return {"type": "dtmf_ack", "ok": False, "error": "call_id_mismatch", "call_id": self._call_id}
        if self._transport != "sip":
            return {
                "type": "dtmf_ack",
                "ok": False,
                "error": "dtmf_not_supported_on_android",
                "call_id": self._call_id,
            }
        digit = str(payload.get("digit", "")).strip()
        reason = str(payload.get("reason", "manual")).strip() or "manual"
        try:
            code = dtmf_code_for_digit(digit)
        except ValueError as exc:
            return {"type": "dtmf_ack", "ok": False, "error": str(exc), "call_id": self._call_id}
        if await self._publish_dtmf(digit, reason=reason) is None:
            return {"type": "dtmf_ack", "ok": False, "error": "dtmf_publish_failed", "call_id": self._call_id}
        self._ivr.record_manual_digit(digit, reason=reason)
        return {"type": "dtmf_ack", "ok": True, "call_id": self._call_id, "digit": digit, "code": code}

    async def handle_whisper_packet(self, payload: dict[str, Any]) -> dict[str, Any]:
        pkt_call_id = str(payload.get("call_id") or "")
        if self._call_id and pkt_call_id and pkt_call_id != self._call_id:
            return {"type": "whisper_ack", "ok": False, "error": "call_id_mismatch", "call_id": self._call_id}
        instruction = str(payload.get("instruction", "")).strip()
        if not instruction:
            return {
                "type": "whisper_ack",
                "ok": False,
                "error": "missing_instruction",
                "call_id": self._call_id,
            }
        item = self._whispers.queue(self._call_id, instruction)
        injected = self._whispers.inject_pending(self._call_id)
        note = self._whispers.build_private_system_note(injected)
        generated = False
        if note and self._session is not None:
            gen = getattr(self._session, "generate_reply", None)
            if callable(gen):
                try:
                    maybe = gen(instructions=note, tool_choice="none")
                    if inspect.iscoroutine(maybe):
                        await maybe
                    generated = True
                except Exception as exc:
                    logger.warning("[%s] whisper generate_reply failed: %s", self._call_id, exc)
        if generated:
            self._whispers.consume_injected(self._call_id)
        ack = {
            "type": "whisper_ack",
            "ok": True,
            "call_id": self._call_id,
            "whisper_id": item.id,
            "status": item.status.value,
            "injected": generated,
        }
        await self._publish_control(ack)
        return ack

    async def handle_cancel_call_packet(self, payload: dict[str, Any]) -> dict[str, Any]:
        pkt_call_id = str(payload.get("call_id") or "")
        if self._call_id and pkt_call_id and pkt_call_id != self._call_id:
            return {"type": "cancel_ack", "ok": False, "error": "call_id_mismatch", "call_id": self._call_id}
        self.end_requested_reason = "cancelled_by_operator"
        decision = self._etiquette.can_end_call(remote_hangup=True)
        await self._publish_end_call("cancelled_by_operator")
        await self._maybe_sip_hangup("cancelled_by_operator")
        return {
            "type": "cancel_ack",
            "ok": True,
            "call_id": self._call_id,
            "cancelled": True,
            "etiquette_state": decision.state.value,
        }

    def handle_remote_hangup(self) -> None:
        self._etiquette.mark_remote_hangup()

    def process_remote_speech(self, text: str) -> tuple[Any, Any]:
        """Feed callee/IVR speech into HoldDetector and (SIP) IvrNavigator."""
        clean = (text or "").strip()
        timestamp_ms = int(time.monotonic() * 1000)
        if not clean:
            return self._hold.observe("", timestamp_ms=timestamp_ms), None
        hold_tx = self._hold.observe(clean, timestamp_ms=timestamp_ms)
        ivr_decision = None
        if self._transport == "sip" and hold_tx.state != HoldState.ON_HOLD:
            if (
                self._ivr.mode == IvrMode.PRESET
                or _looks_like_ivr_prompt(clean)
                or self._ivr.is_retry_prompt(clean)
            ):
                ivr_decision = self._ivr.next_step(clean, timestamp_ms=timestamp_ms, record=False)
        return hold_tx, ivr_decision

    def handle_remote_speech(self, text: str) -> None:
        hold_tx, ivr_decision = self.process_remote_speech(text)
        if ivr_decision is not None and ivr_decision.digit:
            async def _send_dtmf() -> None:
                try:
                    code = await self._publish_dtmf(ivr_decision.digit, reason=ivr_decision.reason)
                    if code is not None and ivr_decision.step is not None:
                        self._ivr.path.append(ivr_decision.step)
                except Exception as exc:
                    logger.warning("[%s] IVR send failed: %s", self._call_id, type(exc).__name__)

            try:
                task = asyncio.get_running_loop().create_task(_send_dtmf())
            except RuntimeError:
                return
            self._background_control_tasks.add(task)
            task.add_done_callback(self._background_control_tasks.discard)

    @function_tool
    async def end_call(self, context: RunContext, reason: str) -> str | None:
        """모든 용건이 끝나고 상대방에게 '감사합니다.' 끝인사를 한 뒤 통화를 종료합니다."""
        if self._end_call_pending:
            return None
        self._end_call_pending = True
        if self._etiquette.remote_hangup:
            self.end_requested_reason = reason
            await self._publish_end_call(reason)
            await self._maybe_sip_hangup(reason)
            return "통화를 종료했습니다."
        playout_ok = False
        wait_fn = getattr(context, "wait_for_playout", None)
        if callable(wait_fn):
            try:
                maybe_coro = wait_fn()
                if inspect.isawaitable(maybe_coro):
                    await asyncio.wait_for(maybe_coro, timeout=10.0)
                playout_ok = True
            except asyncio.TimeoutError:
                logger.warning("[%s] end_call wait_for_playout timed out after 10.0s", self._call_id)
            except Exception as exc:
                logger.warning("[%s] end_call wait_for_playout failed: %s", self._call_id, exc)

        session = getattr(context, "session", None)
        gen_reply = getattr(session, "generate_reply", None)
        gate_decision = None
        needs_farewell = False
        if session is not None:
            agent_text = self._last_agent_utterance or self._collect_agent_text(context)
            gate_decision = self._etiquette.can_end_call(
                last_agent_turn=agent_text,
                playback_completed=playout_ok,
                remote_hangup=self._etiquette.remote_hangup,
            )
            needs_farewell = not gate_decision.allowed
            if needs_farewell and not callable(gen_reply):
                self._end_call_pending = False
                return None

        if needs_farewell and session is not None and callable(gen_reply):
            _set_audio_input_enabled(session, False)
            farewell = "감사합니다." if self._etiquette.policy.lang == "ko-KR" else self._etiquette.policy.default_farewell
            try:
                farewell_handle = gen_reply(
                    instructions=f"Say only this farewell verbatim: {farewell}",
                    tool_choice="none",
                )
            except Exception as exc:
                logger.warning(
                    "[%s] Failed to trigger farewell reply before end_call: %s",
                    self._call_id,
                    exc,
                )
                self._end_call_pending = False
                _set_audio_input_enabled(session, True)
                return None
            else:
                self._etiquette.record_agent_turn(farewell, playback_completed=False)

                async def _wait_farewell_and_hangup() -> None:
                    try:
                        wait_farewell = getattr(farewell_handle, "wait_for_playout", None)
                        if callable(wait_farewell):
                            maybe = wait_farewell()
                            if inspect.isawaitable(maybe):
                                await asyncio.wait_for(maybe, timeout=FAREWELL_SPEECH_TIMEOUT_SEC)
                        elif inspect.isawaitable(farewell_handle):
                            await asyncio.wait_for(farewell_handle, timeout=FAREWELL_SPEECH_TIMEOUT_SEC)
                        else:
                            raise RuntimeError("No farewell playout handle")
                        if getattr(farewell_handle, "interrupted", False):
                            raise RuntimeError("Interrupted farewell")
                        items = getattr(farewell_handle, "chat_items", None)
                        if items is not None:
                            spoken = [
                                text for role, text in map(_extract_item_text, items)
                                if role == "assistant" and text
                            ]
                            self._etiquette.record_agent_turn(
                                spoken[-1] if spoken else "", playback_completed=True,
                            )
                        else:
                            self._etiquette.mark_playback_completed()
                        if not self._etiquette.verified:
                            raise RuntimeError("Farewell phrase missing")
                    except Exception as exc:
                        logger.warning("[%s] farewell not verified: %s", self._call_id, type(exc).__name__)
                        self._end_call_pending = False
                        _set_audio_input_enabled(session, True)
                        return
                    post_wait = self._etiquette.post_farewell_wait_sec
                    if post_wait > 0:
                        await asyncio.sleep(post_wait)
                    if self._end_call_drain_sec > 0:
                        await asyncio.sleep(self._end_call_drain_sec)
                    self.end_requested_reason = reason
                    await self._publish_end_call(reason)
                    await self._maybe_sip_hangup(reason)

                self._end_call_task = asyncio.create_task(_wait_farewell_and_hangup())
                return None

        wait_sec = 0.0
        if gate_decision is not None and gate_decision.allowed:
            wait_sec = gate_decision.wait_sec
        if session is not None:
            _set_audio_input_enabled(session, False)
        if wait_sec > 0:
            await asyncio.sleep(wait_sec)
        if self._end_call_drain_sec > 0:
            await asyncio.sleep(self._end_call_drain_sec)
        self.end_requested_reason = reason
        await self._publish_end_call(reason)
        await self._maybe_sip_hangup(reason)
        if session is None:
            self._end_call_pending = False
        return "통화를 종료했습니다."

    @function_tool
    async def send_sms_to_caller(self, context: RunContext, message: str) -> str:
        """상대방이 요청할 때만 현재 통화 번호로 안내 문자를 보냅니다."""
        if self._transport == "sip":
            return "SMS는 Android 통화에서만 지원됩니다."
        clean = (message or "").strip()
        if not clean:
            return "보낼 문자 내용이 비어 있습니다."
        if self._ctx is None or self._ctx.room is None:
            return "문자 발송에 실패했습니다: 통화방 연결이 없습니다."

        self._ensure_sms_result_listener()
        request_id = str(uuid.uuid4())
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_sms_results[request_id] = fut

        payload = json.dumps(
            {
                "type": "send_sms",
                "call_id": self._call_id,
                "request_id": request_id,
                "text": clean,
            },
            ensure_ascii=False,
        ).encode("utf-8")

        try:
            try:
                await self._ctx.room.local_participant.publish_data(
                    payload,
                    reliable=True,
                    topic="call-control",
                )
            except Exception as exc:
                logger.warning("[%s] Failed to publish send_sms data packet: %s", self._call_id, exc)
                return f"문자 발송에 실패했습니다: {exc}"

            try:
                result = await asyncio.wait_for(fut, timeout=self._sms_result_timeout_sec)
            except asyncio.TimeoutError:
                logger.warning(
                    "[%s] Timed out after %.1fs waiting for send_sms_result (request_id=%s)",
                    self._call_id,
                    self._sms_result_timeout_sec,
                    request_id,
                )
                return "문자 발송에 실패했습니다: 응답 시간이 초과되었습니다."
        finally:
            self._pending_sms_results.pop(request_id, None)

        if bool(result.get("ok")) is True:
            return "문자를 발송했습니다."
        err = str(result.get("error") or "알 수 없는 오류").strip()
        return f"문자 발송에 실패했습니다: {err}"


class CallAssistant(PersonalCallAssistant):
    """LiveKit Voice Agent for organization inbound/outbound phone calls."""

    def __init__(
        self,
        *,
        instructions: str,
        ctx: JobContext | None = None,
        call_id: str = "",
        end_call_drain_sec: float = 1.2,
        sms_result_timeout_sec: float = SEND_SMS_RESULT_TIMEOUT_SEC,
        prewarm_release_event: asyncio.Event | None = None,
        prewarm_closed_event: asyncio.Event | None = None,
        booking_client: BookingClient | None = None,
        booking_url: str = "https://example.com/booking",
        transport: str = "android",
        language: str = "ko-KR",
        target_name: str = "",
        ivr_mode: str = "auto",
        preset_digits: list[str] | None = None,
        whisper_instruction: str = "",
        sip_hangup_fn: Callable[[str], Awaitable[None]] | None = None,
        post_farewell_wait_sec: float | None = None,
    ) -> None:
        super().__init__(
            instructions=instructions,
            ctx=ctx,
            call_id=call_id,
            end_call_drain_sec=end_call_drain_sec,
            sms_result_timeout_sec=sms_result_timeout_sec,
            prewarm_release_event=prewarm_release_event,
            prewarm_closed_event=prewarm_closed_event,
            transport=transport,
            language=language,
            target_name=target_name,
            ivr_mode=ivr_mode,
            preset_digits=preset_digits,
            whisper_instruction=whisper_instruction,
            sip_hangup_fn=sip_hangup_fn,
            post_farewell_wait_sec=post_farewell_wait_sec,
        )
        self._booking_client = booking_client
        self._booking_url = (booking_url or "https://example.com/booking").strip()

    @function_tool
    async def check_consultation_availability(
        self,
        context: RunContext,
        mode: str = "phone",
        date_hint: str = "",
    ) -> str:
        """실시간 전화(phone) 또는 방문(visit) 상담 예약 가능 시간을 조회합니다."""
        raw_mode = (mode or "").strip().lower()
        norm_mode: str = "visit" if raw_mode in ("visit", "방문", "방문상담", "방문 상담") else "phone"
        if self._booking_client is None or not self._booking_client.enabled:
            return (
                f"실시간 예약 시간 조회가 현재 비활성화되어 있습니다. "
                f"온라인 예약({self._booking_url})에서 가능한 일정을 확인해 주세요."
            )
        try:
            data = await self._booking_client.get_availability(norm_mode)  # type: ignore[arg-type]
        except Exception as exc:
            logger.warning("[%s] Availability check failed (%s): %s", self._call_id, norm_mode, exc)
            return (
                f"실시간 예약 시간을 확인하지 못했습니다. "
                f"온라인 예약({self._booking_url})에서 직접 확인해 주시거나 성함과 연락처를 남겨 주시면 안내드리겠습니다."
            )
        return format_availability_summary(
            data,
            norm_mode,
            date_hint=date_hint,
            booking_url=self._booking_url,
        )


def build_voice_session(
    config: AppConfig,
    *,
    preloaded_vad: Any | None = None,
    language: str | None = None,
) -> AgentSession:
    """Create a LiveKit Agents v1.x AgentSession from AppConfig.

    `language` (e.g. `ko-KR`, `ja-JP`, `en-US`) overrides the transcription/STT language
    while keeping `openai/gpt-realtime-2.1` + `gpt-4o-mini-transcribe` as the model.
    """
    vp = config.voice_pipeline
    language_override = transcription_language_for(language) if language else ""

    if vp.mode == "realtime":
        rt_kwargs: dict[str, Any] = {
            "voice": vp.realtime.voice,
            "turn_detection": ServerVad(
                type="server_vad",
                threshold=vp.realtime.vad_threshold,
                prefix_padding_ms=vp.realtime.prefix_padding_ms,
                silence_duration_ms=vp.realtime.silence_duration_ms,
                create_response=True,
                interrupt_response=True,
            ),
        }
        if not vp.realtime.model.startswith("google/"):
            rt_kwargs["speed"] = vp.realtime.speed
            if vp.realtime.reasoning_effort is not None:
                rt_kwargs["reasoning"] = RealtimeReasoning(effort=vp.realtime.reasoning_effort)
            if vp.realtime.noise_reduction != "none":
                rt_kwargs["input_audio_noise_reduction"] = vp.realtime.noise_reduction
            transcription_model = vp.realtime.transcription_model.strip()
            if transcription_model:
                transcription_kwargs: dict[str, Any] = {"model": transcription_model}
                transcription_lang = language_override or vp.realtime.transcription_language.strip()
                if transcription_lang:
                    transcription_kwargs["language"] = transcription_lang
                rt_kwargs["input_audio_transcription"] = AudioTranscription(**transcription_kwargs)
        rt_model = RealtimeModel(vp.realtime.model, **rt_kwargs)
        return AgentSession(
            llm=rt_model,
            turn_handling={"turn_detection": "realtime_llm"},
        )

    # TTS
    tts_language = language_override or vp.tts.language
    voice_id = vp.tts.voice_id or os.getenv("CARTESIA_VOICE_ID", "")
    if vp.tts.provider == "cartesia":
        tts_kwargs: dict[str, Any] = {
            "model": vp.tts.model,
            "language": tts_language,
            "sample_rate": 16000,
        }
        if voice_id:
            tts_kwargs["voice"] = voice_id
        if vp.tts.speed != 1.0:
            tts_kwargs["speed"] = vp.tts.speed
        tts_component: Any = cartesia.TTS(**tts_kwargs)
    else:
        model_id = vp.tts.model if "/" in vp.tts.model else f"cartesia/{vp.tts.model}"
        inf_tts_kwargs: dict[str, Any] = {
            "model": model_id,
            "language": tts_language,
            "sample_rate": 16000,
        }
        if voice_id:
            inf_tts_kwargs["voice"] = voice_id
        tts_component = inference.TTS(**inf_tts_kwargs)

    # STT
    stt_language = language_override or vp.stt.language
    if vp.stt.provider == "cartesia":
        stt_component: Any = cartesia.STT(
            model=vp.stt.model,
            language=stt_language,
            sample_rate=16000,
        )
    else:
        inf_stt_kwargs: dict[str, Any] = {
            "model": vp.stt.model,
            "language": stt_language,
            "sample_rate": 16000,
        }
        if "deepgram" in vp.stt.model.lower():
            inf_stt_kwargs["extra_kwargs"] = {"mip_opt_out": True}
        stt_component = inference.STT(**inf_stt_kwargs)

    # LLM
    llm_model = vp.llm.model
    if vp.llm.provider == "openai" and "/" not in llm_model:
        llm_model = f"openai/{llm_model}"
    elif vp.llm.provider == "google" and "/" not in llm_model:
        llm_model = f"google/{llm_model}"
    llm_component = inference.LLM(
        model=llm_model,
        extra_kwargs={"temperature": vp.llm.temperature},
    )

    # VAD
    vad_component = None
    if vp.vad.provider == "silero":
        if preloaded_vad is not None:
            vad_component = preloaded_vad
        else:
            vad_component = silero.VAD.load(
                min_speech_duration=vp.vad.min_speech_duration,
                min_silence_duration=vp.vad.min_silence_duration,
                activation_threshold=vp.vad.activation_threshold,
                sample_rate=16000,
            )

    turn_detection_mode: Any = "vad"
    if vp.turn_detection.enabled and vp.stt.provider == "cartesia" and vp.stt.model == "ink-2":
        turn_detection_mode = "stt"

    return AgentSession(
        stt=stt_component,
        llm=llm_component,
        tts=tts_component,
        vad=vad_component,
        turn_handling={
            "turn_detection": turn_detection_mode if vp.turn_detection.enabled else "manual",
            "endpointing": {
                "mode": "fixed",
                "min_delay": vp.turn_detection.min_endpointing_delay,
                "max_delay": vp.turn_detection.max_endpointing_delay,
            },
            "preemptive_generation": {
                "enabled": vp.turn_detection.preemptive_generation,
                "preemptive_tts": vp.turn_detection.preemptive_tts,
            },
            "interruption": {
                "enabled": vp.turn_detection.allow_interruptions,
                "min_duration": vp.turn_detection.min_interruption_duration,
                "min_words": vp.turn_detection.min_interruption_words,
                "false_interruption_timeout": vp.turn_detection.false_interruption_timeout,
                "resume_false_interruption": vp.turn_detection.resume_false_interruption,
            },
        },
    )


class CallSessionLifecycle:
    """Tracks live transcripts, background DB writes, and idempotent call finalization."""

    def __init__(
        self,
        *,
        call_id: str,
        direction: str,
        remote_number: str,
        contact_name: str,
        purpose: str,
        metadata: dict[str, Any],
        started_at_iso: str,
        started_mono: float,
        cfg: AppConfig,
        store: CallStore,
        secondary_notifier: Any,
        activated: bool = True,
        assistant: Any | None = None,
        publish_event: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self.call_id = call_id
        self.direction = direction
        self.remote_number = remote_number
        self.contact_name = contact_name
        self.purpose = purpose
        self.metadata = metadata
        self.assistant = assistant
        self.publish_event = publish_event
        self.started_at_iso = started_at_iso
        self.started_mono = started_mono
        self.cfg = cfg
        self.store = store
        self.secondary_notifier = secondary_notifier
        self.activated = activated
        self.turns: list[TranscriptTurn] = []
        self.background_tasks: set[asyncio.Task[Any]] = set()
        self._finalize_tasks: set[asyncio.Task[Any]] = set()
        self.finalized = False
        self._finalizing_task: asyncio.Task[Any] | None = None
        self._finalize_done = asyncio.Event()
        self.agent_state: str = "initializing"
        self._last_user_eou_mono: float | None = None

    def mark_activated(self) -> None:
        """Mark a prewarmed call active and reset duration clock to actual call activation."""
        self.activated = True
        self.started_at_iso = utc_now_iso()
        self.started_mono = time.monotonic()

    def spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)
        return task

    def on_agent_state_changed(self, ev: Any) -> None:
        old_state = str(getattr(ev, "old_state", "") or "")
        new_state = str(getattr(ev, "new_state", "") or "")
        logger.info("[%s] agent_state_changed: %s -> %s", self.call_id, old_state, new_state)
        if new_state == "speaking" and self._last_user_eou_mono is not None:
            eou_to_speaking_ms = round((time.monotonic() - self._last_user_eou_mono) * 1000.0, 1)
            self._last_user_eou_mono = None
            logger.info("[%s] turn_latency: eou_to_speaking_ms=%.1f", self.call_id, eou_to_speaking_ms)
        if new_state:
            self.agent_state = new_state

    def on_user_state_changed(
        self,
        ev: Any,
        send_flush_uplink: Callable[[], Awaitable[None]],
    ) -> bool:
        old_state = str(getattr(ev, "old_state", "") or "")
        new_state = str(getattr(ev, "new_state", "") or "")
        if old_state == "speaking" and new_state == "listening":
            self._last_user_eou_mono = time.monotonic()
        elif new_state == "speaking":
            self._last_user_eou_mono = None
        should_flush = new_state == "speaking" and self.agent_state == "speaking"
        logger.info(
            "[%s] user_state_changed: %s -> %s (agent_state=%s, flush_uplink=%s)",
            self.call_id,
            old_state,
            new_state,
            self.agent_state,
            should_flush,
        )
        if should_flush:
            self.spawn(send_flush_uplink())
        return should_flush

    def on_metrics_collected(self, ev: Any) -> None:
        m = getattr(ev, "metrics", ev)
        if m is None:
            return
        mtype = str(getattr(m, "type", "") or type(m).__name__).lower()
        if "realtime" in mtype:
            logger.info(
                "[%s] metrics realtime: ttft=%s duration=%s in_tok=%s out_tok=%s",
                self.call_id,
                _format_ms(getattr(m, "ttft", None)),
                _format_ms(getattr(m, "duration", None)),
                getattr(m, "input_tokens", None),
                getattr(m, "output_tokens", None),
            )
        elif "llm" in mtype:
            tps = getattr(m, "tokens_per_second", None)
            tps_str = f"{tps:.1f}" if isinstance(tps, (int, float)) else "n/a"
            logger.info(
                "[%s] metrics llm: ttft=%s duration=%s prompt_tok=%s completion_tok=%s reasoning_tok=%s tps=%s cancelled=%s",
                self.call_id,
                _format_ms(getattr(m, "ttft", None)),
                _format_ms(getattr(m, "duration", None)),
                getattr(m, "prompt_tokens", None),
                getattr(m, "completion_tokens", None),
                getattr(m, "reasoning_tokens", None),
                tps_str,
                getattr(m, "cancelled", None),
            )
        elif "tts" in mtype:
            logger.info(
                "[%s] metrics tts: ttfb=%s duration=%s audio_dur=%s chars=%s cancelled=%s",
                self.call_id,
                _format_ms(getattr(m, "ttfb", None)),
                _format_ms(getattr(m, "duration", None)),
                _format_ms(getattr(m, "audio_duration", None)),
                getattr(m, "characters_count", None),
                getattr(m, "cancelled", None),
            )
        elif "eou" in mtype:
            logger.info(
                "[%s] metrics eou: eou_delay=%s transcription_delay=%s turn_cb_delay=%s",
                self.call_id,
                _format_ms(getattr(m, "end_of_utterance_delay", None)),
                _format_ms(getattr(m, "transcription_delay", None)),
                _format_ms(getattr(m, "on_user_turn_completed_delay", None)),
            )
        elif "stt" in mtype:
            logger.info(
                "[%s] metrics stt: duration=%s audio_dur=%s streamed=%s",
                self.call_id,
                _format_ms(getattr(m, "duration", None)),
                _format_ms(getattr(m, "audio_duration", None)),
                getattr(m, "streamed", None),
            )
        else:
            logger.debug("[%s] metrics %s: %s", self.call_id, mtype, m)

    def on_conversation_item_added(self, ev: Any) -> tuple[str, str] | None:
        if not self.activated:
            return None
        item = getattr(ev, "item", None)
        if item is None:
            return None
        role, text = _extract_item_text(item)
        if not text:
            return None
        speaker = "caller" if role == "user" else ("agent" if role == "assistant" else "system")
        logger.info("[%s] %s: %s", self.call_id, speaker, text)
        turn = TranscriptTurn(call_id=self.call_id, speaker=speaker, text=text)
        self.turns.append(turn)
        self.spawn(self.store.append_turn(turn))
        return speaker, text

    def on_session_close(self, ev: Any) -> None:
        if self.finalized:
            return
        reason = str(getattr(ev, "reason", "closed"))
        task = self.spawn(self.finalize(reason))
        self._finalize_tasks.add(task)
        task.add_done_callback(self._finalize_tasks.discard)

    async def finalize(self, reason: str = "completed") -> None:
        current_task = asyncio.current_task()
        if self.finalized:
            if current_task is not self._finalizing_task:
                await self._finalize_done.wait()
            return
        self.finalized = True
        self._finalizing_task = current_task

        try:
            if not self.activated:
                logger.info("[%s] Prewarmed session closed before call activation (%s)", self.call_id, reason)
                return
            while True:
                pending = [
                    t
                    for t in list(self.background_tasks)
                    if t is not current_task and t not in self._finalize_tasks and not t.done()
                ]
                if not pending:
                    break
                await asyncio.gather(*pending, return_exceptions=True)

            ended_at_iso = utc_now_iso()
            duration_sec = round(time.monotonic() - self.started_mono, 2)
            summary, followup = generate_call_summary(
                self.metadata, self.turns, duration_sec=duration_sec
            )
            intake, follow_up_needed = extract_intake_fields(self.metadata, self.turns)

            transport = str(self.metadata.get("transport") or "android")
            language = str(self.metadata.get("language") or "")
            target_name = str(self.metadata.get("target_name") or "")
            audit: dict[str, Any] = {}
            if self.assistant is not None and hasattr(self.assistant, "runtime_audit"):
                try:
                    audit = self.assistant.runtime_audit()
                except Exception:
                    audit = {}
            ivr_path = list(audit.get("ivr_path") or [])
            etiquette_verified = audit.get("etiquette_verified")
            remote_hangup = bool(audit.get("remote_hangup") or False)

            evidence_lang = language or "ko-KR"
            evidence_turns = turns_from_call_records(self.turns, default_lang=evidence_lang)
            if transport == "sip":
                existing = await self.store.get_call(self.call_id)
                if existing is None or existing.status != "active":
                    return
            sip_status = 200 if transport == "sip" else None
            extraction = extract_evidence(
                evidence_turns,
                caller_lang=evidence_lang,
                sip_status=sip_status,
            )

            final_status = {
                "cancelled_by_operator": "canceled",
                "canceled": "canceled",
                "inbound_time_limit": "timed_out",
                "max_duration_timeout": "timed_out",
            }.get(reason, "completed")
            result_status = "uncertain" if final_status == "canceled" else extraction.status.value
            await self.store.update_call(
                self.call_id,
                status=final_status,
                ended_at=ended_at_iso,
                duration_sec=duration_sec,
                summary=summary,
                followup_action=followup,
                intake_fields=intake.model_dump(mode="json"),
                follow_up_needed=follow_up_needed,
                transport=transport,
                language=language,
                target_name=target_name,
                result_status=result_status,
                evidence_quote=extraction.evidence_quote,
                ivr_path=ivr_path,
                sip_status=sip_status,
                etiquette_verified=etiquette_verified,
                remote_hangup=remote_hangup,
            )
            if self.publish_event is not None:
                try:
                    await self.publish_event(
                        {
                            "type": "call_result",
                            "call_id": self.call_id,
                            "transport": transport,
                            "language": language,
                            "status": final_status,
                            "result_status": result_status,
                            "evidence_quote": extraction.evidence_quote,
                            "ivr_path": ivr_path,
                            "sip_status": sip_status,
                            "etiquette_verified": etiquette_verified,
                            "remote_hangup": remote_hangup,
                        }
                    )
                except Exception as exc:
                    logger.debug("[%s] call_result publish failed: %s", self.call_id, exc)
            payload = CallSummaryPayload(
                call_id=self.call_id,
                direction=self.direction,
                remote_number=self.remote_number,
                contact_name=self.contact_name,
                purpose=self.purpose,
                status=reason,
                started_at=self.started_at_iso,
                ended_at=ended_at_iso,
                duration_sec=duration_sec,
                summary=summary,
                followup_action=followup,
                intake_fields=intake,
                follow_up_needed=follow_up_needed,
                transcript=list(self.turns),
            )
            await deliver_admin_webhook(self.store, self.cfg.notifier, payload)
            await self.secondary_notifier.notify(payload)
        finally:
            await self.store.close()
            self._finalize_done.set()


def _format_ms(seconds: Any) -> str:
    if isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
        return f"{seconds * 1000.0:.1f}ms"
    return "n/a"


def _extract_item_text(item: Any) -> tuple[str, str]:
    role = str(getattr(item, "role", "") or "")
    text_content = getattr(item, "text_content", None)
    if isinstance(text_content, str) and text_content.strip():
        return role, text_content.strip()
    content = getattr(item, "content", None)
    if isinstance(content, str):
        return role, content.strip()
    if isinstance(content, list):
        parts = [part for part in content if isinstance(part, str) and part.strip()]
        return role, " ".join(parts).strip()
    return role, ""


def _parse_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _set_audio_input_enabled(session: Any, enabled: bool) -> None:
    input_ctrl = getattr(session, "input", None)
    set_fn = getattr(input_ctrl, "set_audio_enabled", None)
    if callable(set_fn):
        set_fn(enabled)


def _build_initial_greeting_instructions(
    direction: str,
    persona: PersonaConfig,
    *,
    persona_mode: str = "organization",
    caller_identity: str = "",
    personal_persona: PersonalPersonaConfig | None = None,
) -> str:
    if persona_mode == "personal" and direction == "outbound":
        p_cfg = personal_persona or PersonalPersonaConfig()
        clean_identity = (caller_identity or "").strip()
        if clean_identity:
            return (
                f"경쾌한 속도로 1~2문장(4~5초 이내), '{clean_identity} 측 요청으로 대신 연락드린 AI 비서' 신분과 통화 목적만 자연스럽게 말하세요."
            )
        return (
            f"경쾌한 속도로 1~2문장(4~5초 이내), '{p_cfg.default_intro}'로 인사한 뒤 통화 목적만 말하세요. "
            "요청자 이름이나 특정 상호를 임의로 지어내지 마세요."
        )
    if direction == "outbound":
        return (
            f"경쾌한 속도로 1~2문장(4~5초 이내), '{persona.business_name} AI 비서' 신분과 통화 목적만 간결히 말하세요."
        )
    return f"첫인사 '{persona.assistant_intro}'를 자연스럽고 경쾌하게 전하세요."


async def _ensure_call_record(
    store: CallStore,
    *,
    call_id: str,
    direction: str,
    remote_number: str,
    contact_name: str,
    purpose: str,
    context_text: str,
    room_name: str,
    transport: str = "android",
    language: str = "",
    target_name: str = "",
) -> str:
    existing = await store.get_call(call_id)
    if existing is not None:
        return existing.started_at
    started_at_iso = utc_now_iso()
    await store.create_call(
        CallRecord(
            call_id=call_id,
            direction="outbound" if direction == "outbound" else "inbound",
            remote_number=remote_number,
            contact_name=contact_name,
            purpose=purpose,
            context=context_text,
            status="active",
            started_at=started_at_iso,
            room_name=room_name,
            transport=transport,
            language=language,
            target_name=target_name,
        )
    )
    return started_at_iso


def _cancel_prewarm_reply(reply_awaitable: Any, prewarm_release_event: asyncio.Event) -> None:
    prewarm_release_event.set()
    if inspect.iscoroutine(reply_awaitable):
        reply_awaitable.close()
        return
    interrupt_fn = getattr(reply_awaitable, "interrupt", None)
    if callable(interrupt_fn):
        try:
            interrupt_fn()
        except Exception:
            pass


@server.rtc_session(agent_name="call-agent")
async def call_agent_session(ctx: JobContext) -> None:
    cfg = load_config()

    pre_metadata = _parse_json_dict(getattr(getattr(ctx, "job", None), "metadata", None))
    expected_call_id_ref: list[str] = [str(pre_metadata.get("call_id") or "")]
    call_active_event = asyncio.Event()
    prewarm_closed_event = asyncio.Event()
    prewarm_release_event = asyncio.Event()

    room_on = getattr(ctx.room, "on", None)
    if callable(room_on):

        def _on_room_data_received(*args: Any) -> None:
            if not args:
                return
            packet = args[0]
            topic = getattr(packet, "topic", None)
            if topic and topic != "call-control":
                return
            raw_data = getattr(packet, "data", b"")
            if isinstance(raw_data, bytes):
                raw_str = raw_data.decode("utf-8", errors="ignore")
            elif isinstance(raw_data, str):
                raw_str = raw_data
            else:
                return
            payload = _parse_json_dict(raw_str)
            if payload.get("type") != "call_active":
                return
            pkt_call_id = str(payload.get("call_id") or "")
            expected_id = expected_call_id_ref[0]
            if expected_id and pkt_call_id and pkt_call_id != expected_id:
                return
            if not call_active_event.is_set():
                logger.info("[%s] Received call_active signal", expected_id or pkt_call_id or "unknown")
            call_active_event.set()

        def _on_room_disconnected(*_args: Any) -> None:
            prewarm_closed_event.set()
            prewarm_release_event.set()

        room_on("data_received", _on_room_data_received)
        room_on("disconnected", _on_room_disconnected)

    await ctx.connect()

    metadata = _parse_json_dict(ctx.room.metadata or "{}")
    metadata.update(pre_metadata)

    transport = str(metadata.get("transport") or "android").strip().lower()
    language = str(metadata.get("language") or "").strip()
    target_name = str(metadata.get("target_name") or "").strip()
    ivr_mode = str(metadata.get("ivr_mode") or "auto").strip().lower()
    raw_preset_digits = metadata.get("preset_digits")
    preset_digits = (
        [str(d) for d in raw_preset_digits]
        if isinstance(raw_preset_digits, list)
        else []
    )
    whisper_instruction = str(metadata.get("whisper_instruction") or "").strip()

    if metadata.get("direction") != "outbound":
        remote_participants = getattr(ctx.room, "remote_participants", None) or {}
        participants = (
            remote_participants.values() if hasattr(remote_participants, "values") else []
        )
        sip_hit = None
        for participant in participants:
            result = evaluate_inbound_sip_participant(cfg, participant)
            if result.get("is_sip"):
                sip_hit = result
                break
        if sip_hit is None and (transport == "sip" or "direction" not in metadata):
            from livekit import rtc

            try:
                participant = await asyncio.wait_for(
                    ctx.wait_for_participant(kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP),
                    timeout=15,
                )
            except asyncio.TimeoutError:
                return
            sip_hit = evaluate_inbound_sip_participant(cfg, participant)
        if sip_hit is not None:
            if not sip_hit.get("allowed"):
                logger.info(
                    "[%s] Inbound SIP participant rejected (%s)",
                    ctx.room.name,
                    sip_hit.get("policy_reason"),
                )
                delete_room = getattr(ctx, "delete_room", None)
                if callable(delete_room):
                    try:
                        maybe = delete_room(ctx.room.name)
                        if inspect.isawaitable(maybe):
                            await maybe
                    except Exception:
                        pass
                return
            metadata["direction"] = "inbound"
            metadata["transport"] = "sip"
            metadata["caller_number"] = sip_hit.get("caller") or metadata.get(
                "caller_number", ""
            )
            metadata["language"] = sip_hit.get("language") or metadata.get("language", "")
            transport = "sip"
            language = str(metadata.get("language") or "")

    persona_data = metadata.get("persona_config")
    persona = PersonaConfig.model_validate(persona_data) if isinstance(persona_data, dict) else cfg.persona
    personal_data = metadata.get("personal_persona_config")
    personal_persona = (
        PersonalPersonaConfig.model_validate(personal_data)
        if isinstance(personal_data, dict)
        else cfg.personal_persona
    )
    persona_mode = str(metadata.get("persona_mode") or "organization")
    caller_identity = str(metadata.get("caller_identity") or "").strip()

    call_id = str(metadata.get("call_id") or ctx.room.name or "unknown")
    expected_call_id_ref[0] = call_id
    is_prewarm = bool(metadata.get("prewarm", False))
    if not is_prewarm:
        call_active_event.set()
        prewarm_release_event.set()

    direction = str(metadata.get("direction") or "inbound")
    remote_number = str(metadata.get("caller_number") or "")
    contact_name = str(metadata.get("contact_name") or "")
    purpose = str(metadata.get("outbound_purpose") or "")
    context_text = str(metadata.get("outbound_context") or "")

    store = CallStore(cfg.gateway.db_path)
    await store.initialize()
    if transport == "sip" and direction == "outbound":
        # Dispatch starts before dialing. The gateway records active only after answer.
        deadline = time.monotonic() + 135
        while not prewarm_closed_event.is_set() and time.monotonic() < deadline:
            leg = await store.get_call(call_id)
            if leg is None or leg.status != "dialing":
                if (
                    leg and leg.transport == "sip" and leg.direction == "outbound"
                    and leg.status == "active" and leg.sip_status == 200
                    and leg.remote_number == remote_number
                    and PreDialGuard().check(remote_number, dry_run=True).allowed
                ):
                    break
                await store.close()
                return
            await asyncio.sleep(0.1)
        else:
            await store.close()
            return
    if is_prewarm:
        existing = await store.get_call(call_id)
        started_at_iso = existing.started_at if existing is not None else utc_now_iso()
    else:
        started_at_iso = await _ensure_call_record(
            store,
            call_id=call_id,
            direction=direction,
            remote_number=remote_number,
            contact_name=contact_name,
            purpose=purpose,
            context_text=context_text,
            room_name=ctx.room.name,
            transport=transport,
            language=language,
            target_name=target_name,
        )

    secondary_notifier = build_notifier(cfg.notifier, include_admin_webhook=False)

    async def _publish_lifecycle_event(payload: dict[str, Any]) -> None:
        raw_payload = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        await ctx.room.local_participant.publish_data(
            raw_payload,
            reliable=True,
            topic="call-control",
        )

    lifecycle = CallSessionLifecycle(
        call_id=call_id,
        direction=direction,
        remote_number=remote_number,
        contact_name=contact_name,
        purpose=purpose,
        metadata=metadata,
        started_at_iso=started_at_iso,
        started_mono=time.monotonic(),
        cfg=cfg,
        store=store,
        secondary_notifier=secondary_notifier,
        activated=not is_prewarm,
        publish_event=_publish_lifecycle_event,
    )

    instructions = build_system_instructions(metadata, persona, personal_persona=personal_persona)
    booking_client: BookingClient | None = None
    assistant: PersonalCallAssistant

    async def _sip_hangup(reason: str) -> None:
        try:
            await lifecycle.finalize(reason)
        except Exception as exc:
            logger.warning("[%s] SIP finalize failed: %s", call_id, type(exc).__name__)
        delete_room = getattr(ctx, "delete_room", None)
        if callable(delete_room):
            try:
                maybe = delete_room(ctx.room.name)
                if inspect.isawaitable(maybe):
                    await maybe
            except Exception as exc:
                logger.warning("[%s] SIP delete_room failed: %s", call_id, type(exc).__name__)
        disconnect = getattr(ctx.room, "disconnect", None)
        if callable(disconnect):
            try:
                maybe = disconnect()
                if inspect.isawaitable(maybe):
                    await maybe
            except Exception:
                pass

    assistant_kwargs: dict[str, Any] = {
        "instructions": instructions,
        "ctx": ctx,
        "call_id": call_id,
        "prewarm_release_event": prewarm_release_event,
        "prewarm_closed_event": prewarm_closed_event,
        "transport": transport,
        "language": language or "ko-KR",
        "target_name": target_name,
        "ivr_mode": ivr_mode,
        "preset_digits": preset_digits,
        "whisper_instruction": whisper_instruction,
        "sip_hangup_fn": _sip_hangup if transport == "sip" else None,
    }
    if persona_mode == "personal":
        assistant = PersonalCallAssistant(**assistant_kwargs)
    else:
        booking_client = BookingClient(cfg.booking_api)
        assistant = CallAssistant(
            **assistant_kwargs,
            booking_client=booking_client,
            booking_url=persona.booking_url,
        )
    lifecycle.assistant = assistant
    proc = getattr(ctx, "proc", None)
    userdata = getattr(proc, "userdata", None) if proc is not None else None
    preloaded_vad = userdata.get("vad") if isinstance(userdata, dict) else None
    session = build_voice_session(cfg, preloaded_vad=preloaded_vad, language=language or None)
    assistant.attach_session(session)
    if transport == "sip":
        if direction == "inbound":
            async def _inbound_timeout() -> None:
                await asyncio.sleep(cfg.inbound.max_call_duration_sec)
                await _sip_hangup("inbound_time_limit")

            inbound_timer = asyncio.create_task(_inbound_timeout())

            async def _cancel_inbound_timer(_reason: Any = None) -> None:
                inbound_timer.cancel()

            ctx.add_shutdown_callback(_cancel_inbound_timer)

        room_on = getattr(ctx.room, "on", None)
        if callable(room_on):
            def _on_sip_participant_disconnected(participant: Any) -> None:
                if is_sip_participant(participant) and not assistant.end_requested_reason:
                    assistant.handle_remote_hangup()

            try:
                room_on("participant_disconnected", _on_sip_participant_disconnected)
            except Exception as exc:
                logger.debug("[%s] participant_disconnected hook failed: %s", call_id, exc)

    async def _send_flush_uplink() -> None:
        try:
            payload = json.dumps({"type": "flush_uplink", "call_id": call_id}).encode("utf-8")
            await ctx.room.local_participant.publish_data(payload, reliable=True, topic="call-control")
        except Exception as exc:
            logger.debug("flush_uplink data send failed: %s", exc)

    @session.on("agent_state_changed")
    def _on_agent_state_changed(ev: Any) -> None:
        lifecycle.on_agent_state_changed(ev)

    @session.on("user_state_changed")
    def _on_user_state_changed(ev: Any) -> None:
        lifecycle.on_user_state_changed(ev, _send_flush_uplink)

    @session.on("conversation_item_added")
    def _on_conversation_item_added(ev: Any) -> None:
        recorded = lifecycle.on_conversation_item_added(ev)
        if recorded is not None:
            speaker, text = recorded
            assistant.record_conversation_turn(speaker, text)
            if transport == "sip" and speaker == "caller":
                assistant.handle_remote_speech(text)

    @session.on("metrics_collected")
    def _on_metrics_collected(ev: Any) -> None:
        lifecycle.on_metrics_collected(ev)

    @session.on("close")
    def _on_session_close(ev: Any) -> None:
        prewarm_closed_event.set()
        prewarm_release_event.set()
        lifecycle.on_session_close(ev)

    async def _close_booking_client(_reason: Any = None) -> None:
        if booking_client is not None:
            await booking_client.aclose()

    ctx.add_shutdown_callback(lifecycle.finalize)
    if booking_client is not None:
        ctx.add_shutdown_callback(_close_booking_client)

    # Hold input audio detached during prewarm AND initial greeting so ringing silence/clicks
    # or early "여보세요?" cannot trigger OpenAI ServerVAD cancellation before greeting finishes.
    _set_audio_input_enabled(session, False)
    await session.start(
        agent=assistant,
        room=ctx.room,
        room_options=room_io.RoomOptions(close_on_disconnect=True),
    )

    reply_kwargs: dict[str, Any] = {"tool_choice": "none"}
    if cfg.voice_pipeline.mode == "pipeline":
        reply_kwargs["allow_interruptions"] = False

    greeting_instructions = _build_initial_greeting_instructions(
        direction,
        persona,
        persona_mode=persona_mode,
        caller_identity=caller_identity,
        personal_persona=personal_persona,
    )
    if transcription_language_for(language) != "ko":
        greeting_instructions = (
            f"Speak only in {language}. Greet briefly and "
            + ("state the call purpose." if direction == "outbound" else "ask how you can help.")
        )
    whisper_note = assistant.build_initial_whisper_note()
    if whisper_note:
        greeting_instructions = f"{greeting_instructions}\n{whisper_note}"
    reply_awaitable: Any = None
    if is_prewarm and cfg.voice_pipeline.mode == "realtime" and not prewarm_closed_event.is_set():
        reply_awaitable = session.generate_reply(
            instructions=greeting_instructions,
            **reply_kwargs,
        )

    if is_prewarm and not call_active_event.is_set():
        logger.info("[%s] Prewarm ready; waiting for call_active signal", call_id)
        active_task = asyncio.create_task(call_active_event.wait())
        closed_task = asyncio.create_task(prewarm_closed_event.wait())
        try:
            _, pending = await asyncio.wait(
                {active_task, closed_task},
                timeout=PREWARM_CALL_ACTIVE_TIMEOUT_SEC,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        except BaseException:
            for task in (active_task, closed_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(active_task, closed_task, return_exceptions=True)
            _cancel_prewarm_reply(reply_awaitable, prewarm_release_event)
            raise

        if not call_active_event.is_set():
            if prewarm_closed_event.is_set():
                logger.info("[%s] Prewarm closed before call_active; skipping greeting", call_id)
                _cancel_prewarm_reply(reply_awaitable, prewarm_release_event)
                return
            logger.warning(
                "[%s] Timed out after %.1fs waiting for call_active; proceeding with greeting",
                call_id,
                PREWARM_CALL_ACTIVE_TIMEOUT_SEC,
            )

    if prewarm_closed_event.is_set():
        logger.info("[%s] Room closed before initial greeting; skipping greeting", call_id)
        _cancel_prewarm_reply(reply_awaitable, prewarm_release_event)
        return

    if is_prewarm:
        lifecycle.mark_activated()
    prewarm_release_event.set()

    try:
        if reply_awaitable is None:
            reply_awaitable = session.generate_reply(
                instructions=greeting_instructions,
                **reply_kwargs,
            )
        if is_prewarm:
            await _ensure_call_record(
                store,
                call_id=call_id,
                direction=direction,
                remote_number=remote_number,
                contact_name=contact_name,
                purpose=purpose,
                context_text=context_text,
                room_name=ctx.room.name,
                transport=transport,
                language=language,
                target_name=target_name,
            )
        await reply_awaitable
        reply_awaitable = None
    finally:
        if inspect.iscoroutine(reply_awaitable):
            reply_awaitable.close()
        if not prewarm_closed_event.is_set():
            _set_audio_input_enabled(session, True)


def run_agent_worker() -> None:
    load_runtime_env()
    cli.run_app(server)


if __name__ == "__main__":
    run_agent_worker()
