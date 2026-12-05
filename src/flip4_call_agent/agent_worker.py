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
    normalize_phone_number,
)
from .booking_client import BookingClient, format_availability_summary
from .notifier import (
    CallSummaryPayload,
    IntakeFields,
    build_notifier,
    deliver_admin_webhook,
)
from .store import CallRecord, CallStore, TranscriptTurn, utc_now_iso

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


def build_system_instructions(
    metadata: dict[str, Any],
    persona: PersonaConfig,
    personal_persona: PersonalPersonaConfig | None = None,
) -> str:
    """Build compact Korean system instructions from generic PersonaConfig / PersonalPersonaConfig and guardrails."""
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
            f"[종료]대화가 진행 중일 때는 `end_call`을 호출하지 말고, 용건 완료 후 정중히 감사 끝인사를 마친 다음에만 `end_call`을 호출하세요."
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

    def __init__(
        self,
        *,
        instructions: str,
        ctx: JobContext | None = None,
        call_id: str = "",
        end_call_drain_sec: float = 0.8,
        sms_result_timeout_sec: float = SEND_SMS_RESULT_TIMEOUT_SEC,
        prewarm_release_event: asyncio.Event | None = None,
        prewarm_closed_event: asyncio.Event | None = None,
    ) -> None:
        super().__init__(instructions=instructions)
        self._ctx = ctx
        self._call_id = call_id
        self._end_call_drain_sec = max(0.0, float(end_call_drain_sec))
        self._sms_result_timeout_sec = max(0.01, float(sms_result_timeout_sec))
        self._prewarm_release_event = prewarm_release_event
        self._prewarm_closed_event = prewarm_closed_event
        self._pending_sms_results: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._sms_listener_attached = False
        self.end_requested_reason: str | None = None
        self._ensure_sms_result_listener()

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
            if payload.get("type") == "send_sms_result":
                self.handle_sms_result(payload)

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
            yield frame

    @function_tool
    async def end_call(self, context: RunContext, reason: str) -> str:
        """End the active phone call politely once the conversation is finished."""
        self.end_requested_reason = reason
        wait_fn = getattr(context, "wait_for_playout", None)
        if callable(wait_fn):
            try:
                maybe_coro = wait_fn()
                if inspect.isawaitable(maybe_coro):
                    await asyncio.wait_for(maybe_coro, timeout=10.0)
            except asyncio.TimeoutError:
                logger.warning("[%s] end_call wait_for_playout timed out after 10.0s", self._call_id)
            except Exception as exc:
                logger.warning("[%s] end_call wait_for_playout failed: %s", self._call_id, exc)
        if self._end_call_drain_sec > 0:
            await asyncio.sleep(self._end_call_drain_sec)
        if self._ctx is not None and self._ctx.room is not None:
            payload = json.dumps(
                {"type": "end_call", "reason": reason, "call_id": self._call_id},
                ensure_ascii=False,
            ).encode("utf-8")
            try:
                await self._ctx.room.local_participant.publish_data(
                    payload,
                    reliable=True,
                    topic="call-control",
                )
            except Exception as exc:
                logger.warning("Failed to publish end_call data packet: %s", exc)
        return "통화를 종료했습니다."

    @function_tool
    async def send_sms_to_caller(self, context: RunContext, message: str) -> str:
        """상대방이 요청할 때만 현재 통화 번호로 안내 문자를 보냅니다."""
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
    """LiveKit Voice Agent for Android inbound/outbound phone calls."""

    def __init__(
        self,
        *,
        instructions: str,
        ctx: JobContext | None = None,
        call_id: str = "",
        end_call_drain_sec: float = 0.8,
        sms_result_timeout_sec: float = SEND_SMS_RESULT_TIMEOUT_SEC,
        prewarm_release_event: asyncio.Event | None = None,
        prewarm_closed_event: asyncio.Event | None = None,
        booking_client: BookingClient | None = None,
        booking_url: str = "https://example.com/booking",
    ) -> None:
        super().__init__(
            instructions=instructions,
            ctx=ctx,
            call_id=call_id,
            end_call_drain_sec=end_call_drain_sec,
            sms_result_timeout_sec=sms_result_timeout_sec,
            prewarm_release_event=prewarm_release_event,
            prewarm_closed_event=prewarm_closed_event,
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


def build_voice_session(config: AppConfig, *, preloaded_vad: Any | None = None) -> AgentSession:
    """Create a LiveKit Agents v1.x AgentSession from AppConfig."""
    vp = config.voice_pipeline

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
                transcription_lang = vp.realtime.transcription_language.strip()
                if transcription_lang:
                    transcription_kwargs["language"] = transcription_lang
                rt_kwargs["input_audio_transcription"] = AudioTranscription(**transcription_kwargs)
        rt_model = RealtimeModel(vp.realtime.model, **rt_kwargs)
        return AgentSession(
            llm=rt_model,
            turn_handling={"turn_detection": "realtime_llm"},
        )

    # TTS
    voice_id = vp.tts.voice_id or os.getenv("CARTESIA_VOICE_ID", "")
    if vp.tts.provider == "cartesia":
        tts_kwargs: dict[str, Any] = {
            "model": vp.tts.model,
            "language": vp.tts.language,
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
            "language": vp.tts.language,
            "sample_rate": 16000,
        }
        if voice_id:
            inf_tts_kwargs["voice"] = voice_id
        tts_component = inference.TTS(**inf_tts_kwargs)

    # STT
    if vp.stt.provider == "cartesia":
        stt_component: Any = cartesia.STT(
            model=vp.stt.model,
            language=vp.stt.language,
            sample_rate=16000,
        )
    else:
        inf_stt_kwargs: dict[str, Any] = {
            "model": vp.stt.model,
            "language": vp.stt.language,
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
    ) -> None:
        self.call_id = call_id
        self.direction = direction
        self.remote_number = remote_number
        self.contact_name = contact_name
        self.purpose = purpose
        self.metadata = metadata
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

    def on_conversation_item_added(self, ev: Any) -> None:
        if not self.activated:
            return
        item = getattr(ev, "item", None)
        if item is None:
            return
        role, text = _extract_item_text(item)
        if not text:
            return
        speaker = "caller" if role == "user" else ("agent" if role == "assistant" else "system")
        logger.info("[%s] %s: %s", self.call_id, speaker, text)
        turn = TranscriptTurn(call_id=self.call_id, speaker=speaker, text=text)
        self.turns.append(turn)
        self.spawn(self.store.append_turn(turn))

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

            await self.store.update_call(
                self.call_id,
                status="completed",
                ended_at=ended_at_iso,
                duration_sec=duration_sec,
                summary=summary,
                followup_action=followup,
                intake_fields=intake.model_dump(mode="json"),
                follow_up_needed=follow_up_needed,
            )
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


@server.rtc_session(agent_name="flip4-call-agent")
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

    raw_meta = ctx.job.metadata or ctx.room.metadata or "{}"
    metadata = _parse_json_dict(raw_meta)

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
        )

    secondary_notifier = build_notifier(cfg.notifier, include_admin_webhook=False)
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
    )

    instructions = build_system_instructions(metadata, persona, personal_persona=personal_persona)
    booking_client: BookingClient | None = None
    assistant: PersonalCallAssistant
    if persona_mode == "personal":
        assistant = PersonalCallAssistant(
            instructions=instructions,
            ctx=ctx,
            call_id=call_id,
            prewarm_release_event=prewarm_release_event,
            prewarm_closed_event=prewarm_closed_event,
        )
    else:
        booking_client = BookingClient(cfg.booking_api)
        assistant = CallAssistant(
            instructions=instructions,
            ctx=ctx,
            call_id=call_id,
            prewarm_release_event=prewarm_release_event,
            prewarm_closed_event=prewarm_closed_event,
            booking_client=booking_client,
            booking_url=persona.booking_url,
        )
    proc = getattr(ctx, "proc", None)
    userdata = getattr(proc, "userdata", None) if proc is not None else None
    preloaded_vad = userdata.get("vad") if isinstance(userdata, dict) else None
    session = build_voice_session(cfg, preloaded_vad=preloaded_vad)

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
        lifecycle.on_conversation_item_added(ev)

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

    reply_kwargs: dict[str, Any] = {}
    if cfg.voice_pipeline.mode == "pipeline":
        reply_kwargs["allow_interruptions"] = False

    greeting_instructions = _build_initial_greeting_instructions(
        direction,
        persona,
        persona_mode=persona_mode,
        caller_identity=caller_identity,
        personal_persona=personal_persona,
    )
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
