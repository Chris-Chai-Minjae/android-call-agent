"""Anti-hallucination evidence extractor and SMS proof receipt renderer.

Ported from voice-inquiry-mcp (MIT License, see THIRD_PARTY_NOTICES.md).
Adapted for call-agent transcript turns where the remote speaker is labelled `caller`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .models import EvidenceTurn, InquiryStatus, IvrStep, SipDiagnostic

# Ambiguous / hedging patterns ALWAYS force status=uncertain (never confirmed).
_UNCERTAIN_PATTERNS = (
    "?",
    "？",
    "maybe",
    "might",
    "probably",
    "not sure",
    "let me check",
    "check later",
    "call back",
    "next tuesday",
    "didn't catch",
    "bad connection",
    "hard to hear",
    "another branch",
    "main store has",
    "could be",
    "possibly",
    "i think",
    "we think",
    "usually",
    "normally",
    "should be",
    "believe so",
    "can't confirm",
    "cannot confirm",
    "unable to confirm",
    "hard to say",
    "아마",
    "있을 수도",
    "모르겠",
    "확인해",
    "잘 안 들",
    "본점은 있",
    "다른 지점",
    "다시 전화",
    "나중에",
    "글쎄요",
    "불확실",
    "보통",
    "아닐 수도",
    "같아요",
    "듯해요",
    "확실하지",
    "確認してみます",
    "確認します",
    "かもしれません",
    "たぶん",
    "おそらく",
    "普段は",
    "通常は",
    "分かりかねます",
    "わかりかねます",
    "聞こえにくい",
    "本店には",
    "別店舗",
    "折り返し",
    "と思います",
    "かと思います",
)

_DENIED_PATTERNS = (
    "out of stock",
    "sold out",
    "no stock",
    "don't have",
    "do not have",
    "not in stock",
    "no, it's not",
    "no, it is not",
    "not available",
    "unavailable",
    "none left",
    "discontinued",
    "품절",
    "없습니다",
    "없어요",
    "재고 없",
    "매진",
    "단종",
    "다 나갔",
    "在庫切れ",
    "売り切れ",
    "ございません",
    "ありません",
    "取り扱いなし",
    "完売",
)

_NEGATION_RE = re.compile(
    r"(?:\b(?:not|no|never|don't|doesn't|can't|cannot|won't|isn't|aren't|neither|without)\b|"
    r"않|못|없|아니|ない|なく|ません|かねる)",
    re.IGNORECASE,
)

_CONFIRMED_PATTERNS = (
    "in stock",
    "we have it",
    "we do have",
    "available now",
    "yes, we have",
    "units available",
    "left in stock",
    "ready for pickup",
    "재고 있습니다",
    "재고가 있습니다",
    "구매 가능",
    "수령 가능",
    "재고 있어요",
    "보유 중",
    "남아 있습니다",
    "在庫あります",
    "在庫がございます",
    "ご用意できます",
    "購入可能",
    "取り置きできます",
    "在庫が有ります",
)

_CALLEE_SPEAKERS = frozenset({"callee", "caller"})


@dataclass(frozen=True)
class ExtractionOutput:
    status: InquiryStatus
    confidence: float
    evidence_quote: str | None
    translated_quote: str | None
    follow_up_needed: bool


def _translate_quote(quote: str, source_lang: str, target_lang: str) -> str:
    """Lightweight deterministic summary translation for offline verification."""
    if not quote:
        return ""
    src = (source_lang or "").lower()[:2]
    dst = (target_lang or "").lower()[:2]
    if src == dst or not dst:
        return quote
    lower = quote.lower()
    if any(p in lower for p in _UNCERTAIN_PATTERNS):
        return f"[Uncertain / needs follow-up] {quote}"
    if any(p in lower for p in _DENIED_PATTERNS):
        return f"[Out of stock / denied] {quote}"
    if any(p in lower for p in _CONFIRMED_PATTERNS):
        return f"[In stock / confirmed] {quote}"
    return quote


def _extract_best_callee_quote(transcript: list[Any]) -> tuple[str, str]:
    callee_turns = [
        t
        for t in transcript
        if getattr(t, "speaker", "") in _CALLEE_SPEAKERS and (getattr(t, "text", "") or "").strip()
    ]
    if not callee_turns:
        return "", "en-US"
    greetings = {"hello", "hi", "여보세요", "もしもし", "안녕하세요"}
    substantive = [
        t
        for t in callee_turns
        if t.text.strip().rstrip(".!?,").lower() not in greetings
    ]
    chosen = substantive[-1] if substantive else callee_turns[-1]
    lang = getattr(chosen, "lang", "") or "en-US"
    return chosen.text.strip(), lang


def turns_from_call_records(
    records: list[Any],
    *,
    default_lang: str = "ko-KR",
) -> list[EvidenceTurn]:
    """Convert call-agent transcript turns (`speaker: caller|agent|system`) to EvidenceTurns."""
    turns: list[EvidenceTurn] = []
    for rec in records:
        speaker = str(getattr(rec, "speaker", "") or "system")
        mapped = {
            "caller": "callee",
            "callee": "callee",
            "agent": "agent",
            "ivr": "ivr",
        }.get(speaker, "system")
        text = str(getattr(rec, "text", "") or "")
        if not text.strip():
            continue
        turns.append(
            EvidenceTurn(
                speaker=mapped,  # type: ignore[arg-type]
                text=text,
                lang=default_lang,
            )
        )
    return turns


def extract_evidence(
    transcript: list[Any],
    *,
    caller_lang: str = "en-US",
    sip_status: int | None = 200,
) -> ExtractionOutput:
    """Extract a conservative, anti-hallucination inquiry verdict from a transcript."""
    if sip_status is not None and sip_status != 200:
        return ExtractionOutput(
            status=InquiryStatus.UNCERTAIN,
            confidence=0.1,
            evidence_quote=None,
            translated_quote=None,
            follow_up_needed=True,
        )

    quote, quote_lang = _extract_best_callee_quote(transcript)
    if not quote:
        return ExtractionOutput(
            status=InquiryStatus.UNCERTAIN,
            confidence=0.0,
            evidence_quote=None,
            translated_quote=None,
            follow_up_needed=True,
        )

    lower = quote.lower()

    # Fail closed: uncertainty and mixed/negated answers always become `uncertain`.
    has_uncertain = any(p in lower for p in _UNCERTAIN_PATTERNS)
    has_denied = any(p in lower for p in _DENIED_PATTERNS)
    has_confirmed = any(p in lower for p in _CONFIRMED_PATTERNS)
    has_negation = bool(_NEGATION_RE.search(quote))

    if has_uncertain or (has_denied and has_confirmed) or (has_confirmed and has_negation):
        return ExtractionOutput(
            status=InquiryStatus.UNCERTAIN,
            confidence=0.45 if (has_denied or has_confirmed) else 0.35,
            evidence_quote=quote,
            translated_quote=_translate_quote(quote, quote_lang, caller_lang),
            follow_up_needed=True,
        )

    if has_denied:
        return ExtractionOutput(
            status=InquiryStatus.DENIED,
            confidence=0.88,
            evidence_quote=quote,
            translated_quote=_translate_quote(quote, quote_lang, caller_lang),
            follow_up_needed=False,
        )

    if has_confirmed:
        return ExtractionOutput(
            status=InquiryStatus.CONFIRMED,
            confidence=0.90,
            evidence_quote=quote,
            translated_quote=_translate_quote(quote, quote_lang, caller_lang),
            follow_up_needed=False,
        )

    return ExtractionOutput(
        status=InquiryStatus.UNCERTAIN,
        confidence=0.30,
        evidence_quote=quote,
        translated_quote=_translate_quote(quote, quote_lang, caller_lang),
        follow_up_needed=True,
    )


def render_sms_receipt(
    *,
    target_name: str,
    target_number: str,
    item: str,
    status: InquiryStatus,
    confidence: float,
    evidence_quote: str | None,
    etiquette_verified: bool,
    ivr_path: list[IvrStep] | None = None,
    sip_diagnostic: SipDiagnostic | None = None,
    dry_run: bool = True,
) -> str:
    """Render a concise, human-readable SMS Proof Receipt."""
    tag = "[DRY-RUN] " if dry_run else ""
    label = status.value.upper()
    store = target_name or target_number
    parts = [
        f"{tag}Voice Inquiry Receipt: {store} ({target_number})",
        f"Item: {item or 'N/A'} | Status: {label} ({int(round(confidence * 100))}%)",
    ]
    if evidence_quote:
        parts.append(f'Evidence: "{evidence_quote}"')
    if sip_diagnostic and sip_diagnostic.code != 200:
        parts.append(f"SIP {sip_diagnostic.code}: {sip_diagnostic.action}")
    if ivr_path:
        digits = "->".join(step.digit_sent for step in ivr_path)
        parts.append(f"IVR: {digits}")
    parts.append(f"Etiquette: {'VERIFIED' if etiquette_verified else 'UNVERIFIED'}")
    return "\n".join(parts)
