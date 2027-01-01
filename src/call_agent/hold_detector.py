"""Killer Feature 1: Hold-Music Detector & Auto-Resume state machine."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from call_agent.models import HoldState

_HOLD_MARKERS = (
    "please hold",
    "hold the line",
    "one moment please",
    "your call is important",
    "thank you for holding",
    "music on hold",
    "[hold music]",
    "[music]",
    "잠시만 기다려",
    "잠시만 기다리",
    "연결 중입니다",
    "통화량이 많아",
    "대기 중입니다",
    "そのままお待ち",
    "少々お待ち",
    "ただいまお繋ぎ",
    "お待たせしております",
)

_PICKUP_MARKERS = (
    "hello",
    "hi there",
    "how can i help",
    "speaking",
    "yes, store",
    "여보세요",
    "안녕하세요",
    "무엇을 도와",
    "네,",
    "말씀하세요",
    "もしもし",
    "お待たせいたしました",
    "お待たせしました",
    "はい、",
    "はい ",
    "いらっしゃいませ",
)

_AUTOMATED_MARKERS = (
    "automated system",
    "automated menu",
    "auto attendant",
    "자동응답",
    "自動音声",
)


@dataclass(frozen=True)
class HoldTransition:
    state: HoldState
    suppress_speech: bool
    resumed_now: bool
    event: str | None = None
    timestamp_ms: int = 0


class HoldDetector:
    """Detects hold music / waiting prompts and suppresses inquiry speech until pickup."""

    def __init__(self) -> None:
        self.state: HoldState = HoldState.ACTIVE
        self.events: list[dict[str, Any]] = []
        self._hold_started_ms: int | None = None
        self.hold_prompt_count: int = 0

    @property
    def should_suppress_speech(self) -> bool:
        return self.state == HoldState.ON_HOLD

    def observe(
        self,
        text: str,
        *,
        is_music: bool = False,
        timestamp_ms: int = 0,
    ) -> HoldTransition:
        """Process an incoming audio transcript or music flag."""
        raw = (text or "").strip()
        lower = raw.lower()

        detected_hold = is_music or any(marker in lower for marker in _HOLD_MARKERS)
        is_automated = any(marker in lower for marker in _AUTOMATED_MARKERS)
        detected_pickup = (not is_music) and (not is_automated) and any(
            marker in lower for marker in _PICKUP_MARKERS
        )

        if detected_hold:
            self.hold_prompt_count += 1
            if self.state != HoldState.ON_HOLD:
                self._hold_started_ms = timestamp_ms
                self.state = HoldState.ON_HOLD
                self.events.append(
                    {
                        "type": "hold_started",
                        "timestamp_ms": timestamp_ms,
                        "detail": raw or "[hold music]",
                    }
                )
                return HoldTransition(
                    state=self.state,
                    suppress_speech=True,
                    resumed_now=False,
                    event="hold_started",
                    timestamp_ms=timestamp_ms,
                )
            self.events.append(
                {
                    "type": "hold_continued",
                    "timestamp_ms": timestamp_ms,
                    "detail": raw or "[hold music]",
                }
            )
            return HoldTransition(
                state=self.state,
                suppress_speech=True,
                resumed_now=False,
                event="hold_continued",
                timestamp_ms=timestamp_ms,
            )

        if self.state == HoldState.ON_HOLD and detected_pickup:
            duration_ms = (
                max(0, timestamp_ms - self._hold_started_ms)
                if self._hold_started_ms is not None
                else 0
            )
            self.state = HoldState.RESUMED
            self._hold_started_ms = None
            self.events.append(
                {
                    "type": "human_resumed",
                    "timestamp_ms": timestamp_ms,
                    "hold_duration_ms": duration_ms,
                    "detail": raw,
                }
            )
            return HoldTransition(
                state=self.state,
                suppress_speech=False,
                resumed_now=True,
                event="human_resumed",
                timestamp_ms=timestamp_ms,
            )

        if self.state == HoldState.RESUMED and not detected_hold:
            self.state = HoldState.ACTIVE

        return HoldTransition(
            state=self.state,
            suppress_speech=self.should_suppress_speech,
            resumed_now=False,
            event=None,
            timestamp_ms=timestamp_ms,
        )
