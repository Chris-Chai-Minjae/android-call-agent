"""Shared Pydantic models for call-agent safety, SIP transport, and IVR/etiquette layers.

Ported from voice-inquiry-mcp (MIT License, see THIRD_PARTY_NOTICES.md).
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


class InquiryStatus(str, Enum):
    CONFIRMED = "confirmed"
    DENIED = "denied"
    UNCERTAIN = "uncertain"


class EtiquetteState(str, Enum):
    IDLE = "idle"
    FAREWELL_PENDING = "farewell_pending"
    READY_TO_HANGUP = "ready_to_hangup"


class HoldState(str, Enum):
    ACTIVE = "active"
    ON_HOLD = "on_hold"
    RESUMED = "resumed"


class IvrMode(str, Enum):
    AUTO = "auto"
    GUIDED = "guided"
    PRESET = "preset"


class WhisperStatus(str, Enum):
    QUEUED = "queued"
    INJECTED = "injected"
    CONSUMED = "consumed"


class EvidenceTurn(BaseModel):
    speaker: Literal["agent", "callee", "ivr", "system"]
    text: str
    lang: str = "ko-KR"
    timestamp_ms: int = 0
    playback_completed: bool = True


class IvrStep(BaseModel):
    prompt: str
    digit_sent: str
    reason: str
    timestamp_ms: int
    attempt: int = Field(ge=1)


class WhisperItem(BaseModel):
    id: str
    call_id: str
    instruction: str
    status: WhisperStatus = WhisperStatus.QUEUED
    created_at_ms: int
    injected_at_ms: int | None = None
    consumed_at_ms: int | None = None


class SipDiagnostic(BaseModel):
    code: int
    reason: str
    number: str
    explanation: str
    action: Literal["ok", "skip", "fallback", "abort"]
    retryable: bool = False


class SafetyCheckResult(BaseModel):
    allowed: bool
    normalized_number: str
    country_hint: str
    reason: str
    rule_triggered: str | None = None
    diagnostic: SipDiagnostic | None = None
    max_duration_sec: int = 180
    dry_run: bool = True


class CallResult(BaseModel):
    call_id: str
    target_name: str = ""
    target_number: str
    lang: str = "ko-KR"
    item: str = ""
    persona: str = "personal"
    dry_run: bool = True
    status: InquiryStatus
    confidence: float = Field(ge=0.0, le=1.0)
    evidence_quote: str | None = None
    translated_quote: str | None = None
    follow_up_needed: bool = False
    ivr_path: list[IvrStep] = Field(default_factory=list)
    etiquette_verified: bool = False
    etiquette_state: EtiquetteState = EtiquetteState.IDLE
    hold_events: list[dict[str, Any]] = Field(default_factory=list)
    whisper_queue: list[WhisperItem] = Field(default_factory=list)
    sip_status: int | None = None
    sip_diagnostic: SipDiagnostic | None = None
    sms_receipt: str = ""
    transcript: list[EvidenceTurn] = Field(default_factory=list)
    duration_sec: float = 0.0
    max_duration_sec: int = 180
    error: str | None = None
    created_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class StoreTarget(BaseModel):
    name: str
    phone_number: str
    lang: str = "ko-KR"
    country: str | None = None
    ivr_mode: IvrMode = IvrMode.AUTO
    preset_digits: list[str] = Field(default_factory=list)
    mock_outcome: Literal["confirmed", "denied", "uncertain", "sip_480", "timeout", "no_answer"] | None = None
    mock_reply: str | None = None


class ComparisonResult(BaseModel):
    item: str
    caller_lang: str = "ko-KR"
    dry_run: bool = True
    winner: str | None = None
    winner_number: str | None = None
    overall_status: InquiryStatus
    attempts: list[CallResult] = Field(default_factory=list)
    summary: str = ""
    sms_receipt: str = ""
