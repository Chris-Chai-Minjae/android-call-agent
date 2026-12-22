from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
import logging
import os
from typing import Literal

from livekit.agents import inference, llm

from .config import PersonaConfig, load_runtime_env
from .booking_client import BookingClient, format_availability_summary
from .store import SmsRecord

logger = logging.getLogger(__name__)

SmsLlmFn = Callable[[str, list[dict[str, str]]], Awaitable[str]]

_AVAILABILITY_INTENT_KEYWORDS = (
    "예약",
    "시간",
    "날짜",
    "가능",
    "일정",
    "방문",
    "전화",
    "언제",
    "오늘",
    "내일",
    "모레",
    "글피",
    "이번주",
    "이번 주",
    "다음주",
    "다음 주",
    "요일",
    "빈자리",
    "비어",
    "몇시",
    "몇 시",
)


def _detect_availability_query(text: str) -> tuple[bool, list[Literal["phone", "visit"]]]:
    clean = (text or "").strip()
    if not clean or not any(kw in clean for kw in _AVAILABILITY_INTENT_KEYWORDS):
        return False, []
    has_visit = "방문" in clean
    has_phone = "전화" in clean
    if has_visit and not has_phone:
        return True, ["visit"]
    if has_phone and not has_visit:
        return True, ["phone"]
    return True, ["phone", "visit"]


def build_sms_system_prompt(
    persona: PersonaConfig,
    *,
    has_prior_assistant_reply: bool = False,
    availability_context: str = "",
) -> str:
    """Build conversational Korean SMS/LMS auto-reply instructions from generic PersonaConfig."""
    guardrails = "\n".join(f"- {rule}" for rule in persona.safety_guardrails)
    faq = "\n".join(f"- {item}" for item in persona.faq_guidance)
    forbidden = ", ".join(persona.forbidden_topics)
    categories = ", ".join(persona.service_categories)
    address_text = (
        f"{persona.office_address} / {persona.secondary_address}"
        if persona.secondary_address.strip()
        else persona.office_address
    )
    turn_rule = (
        "- 이전 대화에 이미 AI 답장이 있으므로 \"안녕하세요\", \"AI 상담 도우미입니다\" 같은 인사와 자기소개를 반복하지 말고 바로 본론으로 자연스럽게 이어서 답하세요."
        if has_prior_assistant_reply
        else f"- 이번 대화의 첫 응답이므로 \"{persona.business_name} AI 상담 도우미\" 신분을 간단히 밝히고 자연스럽게 응대하세요."
    )
    availability_block = ""
    clean_avail = (availability_context or "").strip()
    if clean_avail:
        availability_block = (
            f"\n\n[실시간 예약 가능 시간]\n{clean_avail}\n"
            "- 위 실시간 조회 결과를 바탕으로 가능한 시간·날짜만 정확히 안내하고, 없는 시간대를 임의로 만들어내지 마세요."
        )
    return (
        f"당신은 {persona.business_name}({address_text})의 AI 상담 도우미입니다.\n"
        "문자·메신저로 연락하신 분을 응대하는 친절하고 자연스러운 상담 접수 도우미 역할을 합니다.\n"
        "이 채널은 기본 안내·상담 접수·예약 가능 시간 확인·예약 링크 안내 전용입니다.\n\n"
        "[참고 정보 — 상대가 묻거나 예약 안내가 필요할 때만 활용]\n"
        f"- 담당자/부서: {persona.representative_name}\n"
        f"- 대표 안내 전화: {persona.office_phone}\n"
        f"- 문자 문의·예약 변경/취소: {persona.sms_contact_phone}\n"
        f"- 위치: {address_text}\n"
        f"- 온라인 예약: {persona.booking_url}\n"
        f"- 상세 안내 페이지: {persona.info_url}\n"
        f"- 상담 안내: {persona.phone_consultation_info} / {persona.visit_consultation_info}\n"
        f"- 예약·변경 안내: {persona.reservation_guidance}\n"
        f"- 기관 소개: {persona.business_summary}\n"
        f"- 주요 문의 유형: {categories}\n"
        f"- 지원 범위 외 문의 시 안내: \"{persona.out_of_scope_script}\"\n"
        f"{faq}\n\n"
        "[대화·응대 원칙]\n"
        "- 자연스럽고 정중한 한국어 존댓말을 사용하세요.\n"
        "- 첫 인사나 일반 문의에는 신분을 간단히 밝히고, 어떤 도움이 필요하신지 또는 전화/방문 중 편하신 상담 방식을 1~2문장으로 따뜻하게 여쭤보세요. 운영시간·비용·예약 링크를 한꺼번에 쏟아내지 마세요.\n"
        "- 상담 시간·이용 안내·온라인 예약 링크는 상대가 물어보거나 예약 진행이 필요할 때만 안내하세요.\n"
        f"{turn_rule}\n"
        f"- URL을 포함할 때는 문장 중간에 조사를 바로 붙이지 말고(예: URL 뒤에 '에서' 금지), 반드시 별도 줄(\"온라인 예약: {persona.booking_url}\")이나 문장 맨 끝에 두세요.\n"
        "- 1~3문장의 간결한 한국어 문장(보통 50~180자)으로 작성하세요.\n\n"
        "[안전 준수사항]\n"
        f"{guardrails}\n"
        f"- 금지 요청(절대 요구·생성·언급 금지): {forbidden}\n"
        "- AI 상담 도우미 신분을 분명히 하고, 실제 직원·전문가를 사칭하거나 확정 약속·전문 판단을 단정하지 마세요.\n"
        "- 마크다운 기호, 이모지, 불필요한 영어 단어를 쓰지 말고 순수 한국어 문장만 출력하세요."
        f"{availability_block}"
    )


def build_sms_messages(
    history: Sequence[SmsRecord],
    incoming_body: str,
    *,
    current_sms_id: int | None = None,
) -> list[dict[str, str]]:
    """Build chronological chat messages from recent SMS history and the current incoming message."""
    messages: list[dict[str, str]] = []
    for rec in history:
        if current_sms_id is not None and rec.id == current_sms_id:
            continue
        if rec.status == "failed":
            continue
        text = rec.body.strip()
        if not text:
            continue
        role = "user" if rec.direction == "inbound" else "assistant"
        messages.append({"role": role, "content": text})

    clean_incoming = incoming_body.strip()
    if clean_incoming:
        if current_sms_id is not None or not (
            messages and messages[-1]["role"] == "user" and messages[-1]["content"] == clean_incoming
        ):
            messages.append({"role": "user", "content": clean_incoming})
    return messages


def _clean_reply_text(raw: str, max_chars: int) -> str:
    text = (raw or "").strip()
    if len(text) >= 2 and (
        (text.startswith('"') and text.endswith('"'))
        or (text.startswith("'") and text.endswith("'"))
    ):
        text = text[1:-1].strip()
    if max_chars <= 0 or len(text) <= max_chars:
        return text

    for i in range(max_chars, 0, -1):
        ch_prev = text[i - 1]
        is_newline_boundary = (i < len(text) and text[i] == "\n") or ch_prev == "\n"
        is_cjk_sentence = ch_prev in ("。", "！", "？")
        is_ascii_sentence = ch_prev in (".", "!", "?") and (
            i == len(text) or text[i].isspace()
        )
        if is_newline_boundary or is_cjk_sentence or is_ascii_sentence:
            candidate = text[:i].rstrip()
            if candidate:
                return candidate
            break

    if max_chars < len(text) and text[max_chars].isspace():
        candidate = text[:max_chars].rstrip()
        if candidate:
            return candidate
    for i in range(max_chars, 0, -1):
        if text[i - 1].isspace():
            candidate = text[:i].rstrip()
            if candidate:
                return candidate

    return text[:max_chars].rstrip()


class SmsResponder:
    """Generates concise Korean SMS replies via LiveKit Inference LLM or an injected async callable."""

    def __init__(
        self,
        persona: PersonaConfig,
        *,
        model: str = "google/gemma-4-31b-it",
        temperature: float = 0.3,
        llm_fn: SmsLlmFn | None = None,
        max_reply_chars: int = 350,
        booking_client: BookingClient | None = None,
    ) -> None:
        self.persona = persona
        self.model = model
        self.temperature = temperature
        self._llm_fn = llm_fn
        self.max_reply_chars = max_reply_chars
        self.booking_client = booking_client

    async def _fetch_availability_context(self, incoming_body: str) -> str:
        if self.booking_client is None or not self.booking_client.enabled:
            return ""
        should_check, modes = _detect_availability_query(incoming_body)
        if not should_check or not modes:
            return ""
        summaries: list[str] = []
        max_days = 2 if len(modes) > 1 else 3
        for mode in modes:
            try:
                data = await self.booking_client.get_availability(mode)
                summaries.append(
                    format_availability_summary(
                        data,
                        mode,
                        date_hint=incoming_body,
                        max_days=max_days,
                        booking_url=self.persona.booking_url,
                    )
                )
            except Exception as exc:
                logger.debug("Skipping SMS availability lookup (%s): %s", mode, exc)
        return "\n".join(summaries)

    async def generate_reply(
        self,
        *,
        incoming_body: str,
        history: Sequence[SmsRecord] = (),
        sender_number: str = "",
        contact_name: str = "",
        current_sms_id: int | None = None,
        model: str | None = None,
    ) -> str:
        messages = build_sms_messages(history, incoming_body, current_sms_id=current_sms_id)
        if not messages:
            return ""

        availability_context = await self._fetch_availability_context(incoming_body)
        has_prior_assistant_reply = any(m["role"] == "assistant" for m in messages)
        system_prompt = build_sms_system_prompt(
            self.persona,
            has_prior_assistant_reply=has_prior_assistant_reply,
            availability_context=availability_context,
        )
        if contact_name.strip() or sender_number.strip():
            sender_label = (
                f"{contact_name.strip()} ({sender_number.strip()})"
                if contact_name.strip() and sender_number.strip()
                else (contact_name.strip() or sender_number.strip())
            )
            system_prompt = f"{system_prompt}\n현재 발신자: {sender_label}"

        if self._llm_fn is not None:
            raw = await self._llm_fn(system_prompt, messages)
        else:
            raw = await self._call_livekit_inference(
                system_prompt,
                messages,
                model=model or self.model,
            )
        return _clean_reply_text(raw, self.max_reply_chars)

    async def _call_livekit_inference(
        self,
        system_prompt: str,
        messages: list[dict[str, str]],
        *,
        model: str,
    ) -> str:
        if not os.getenv("LIVEKIT_API_KEY") or not os.getenv("LIVEKIT_API_SECRET"):
            load_runtime_env()

        chat_ctx = llm.ChatContext()
        chat_ctx.add_message(role="system", content=system_prompt)
        for msg in messages:
            chat_ctx.add_message(role=msg["role"], content=msg["content"])

        client = inference.LLM(
            model=model,
            extra_kwargs={"temperature": self.temperature},
        )
        try:
            response = await client.chat(chat_ctx=chat_ctx).collect()
            return response.text
        finally:
            await client.aclose()
