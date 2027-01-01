"""3-state EtiquetteGate and multilingual etiquette policy pack loader.

Ported from voice-inquiry-mcp (MIT License, see THIRD_PARTY_NOTICES.md).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from importlib import resources
from typing import Any

from .models import EtiquetteState

VERIFIED_LANGUAGES = ("en-US", "ko-KR", "ja-JP")
_NEGATED_FAREWELL_RE = re.compile(
    r"(?:\bdon't\s+say\b|\bdo\s+not\s+say\b|\bno\s+thank\s+you\b|\bnot\s+thanking\b)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class EtiquettePolicy:
    lang: str
    status: str  # "verified" | "experimental"
    label: str
    required_farewell_phrases: tuple[str, ...]
    default_farewell: str
    default_greeting: str
    post_farewell_wait_sec: float = 1.0
    case_sensitive: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "lang": self.lang,
            "status": self.status,
            "label": self.label,
            "required_farewell_phrases": list(self.required_farewell_phrases),
            "default_farewell": self.default_farewell,
            "default_greeting": self.default_greeting,
            "post_farewell_wait_sec": self.post_farewell_wait_sec,
        }


def _normalize_lang(lang: str | None) -> str:
    if not lang:
        return "default"
    raw = lang.strip().replace("_", "-")
    lower = raw.lower()
    if lower in ("en", "en-us"):
        return "en-US"
    if lower in ("ko", "ko-kr"):
        return "ko-KR"
    if lower in ("ja", "ja-jp"):
        return "ja-JP"
    return raw


def load_etiquette_policy(lang: str | None) -> EtiquettePolicy:
    """Load an etiquette policy pack, falling back to `default` (experimental)."""
    canonical = _normalize_lang(lang)
    pack_dir = resources.files("call_agent.etiquette_packs")
    filename = f"{canonical}.json" if canonical in VERIFIED_LANGUAGES else "default.json"
    data = json.loads(pack_dir.joinpath(filename).read_text(encoding="utf-8"))
    is_verified = canonical in VERIFIED_LANGUAGES
    return EtiquettePolicy(
        lang=canonical if canonical != "default" else "default",
        status="verified" if is_verified else "experimental",
        label=data["label"] if is_verified else f"{canonical or 'default'} (experimental fallback)",
        required_farewell_phrases=tuple(data["required_farewell_phrases"]),
        default_farewell=data["default_farewell"],
        default_greeting=data["default_greeting"],
        post_farewell_wait_sec=float(data.get("post_farewell_wait_sec", 1.0)),
        case_sensitive=bool(data.get("case_sensitive", False)),
    )


def list_etiquette_policies() -> list[dict[str, Any]]:
    """List all bundled etiquette policy packs."""
    return [
        load_etiquette_policy(lang).to_dict()
        for lang in (*VERIFIED_LANGUAGES, "default")
    ]


@dataclass(frozen=True)
class HangupDecision:
    allowed: bool
    state: EtiquetteState
    reason: str
    wait_sec: float = 0.0
    bypassed_by_remote_hangup: bool = False


class EtiquetteGate:
    """Hard code-level gate blocking end_call / SIP BYE until farewell completes.

    State machine:
        IDLE -> FAREWELL_PENDING -> READY_TO_HANGUP

    Rules:
    - Only `last_agent_turn` is evaluated (an earlier thank-you does NOT satisfy hangup).
    - `playback_completed` MUST be True before disconnect (plus `post_farewell_wait_sec`).
    - `remote_hangup=True` gracefully bypasses waiting.
    """

    def __init__(
        self,
        lang: str = "ko-KR",
        post_farewell_wait_sec: float | None = None,
    ) -> None:
        self.policy = load_etiquette_policy(lang)
        self.post_farewell_wait_sec = (
            self.policy.post_farewell_wait_sec
            if post_farewell_wait_sec is None
            else max(0.0, float(post_farewell_wait_sec))
        )
        self.state: EtiquetteState = EtiquetteState.IDLE
        self.last_agent_turn: str = ""
        self.playback_completed: bool = False
        self.remote_hangup: bool = False
        self.verified: bool = False

    def _matches_farewell(self, text: str) -> bool:
        if not text or not text.strip():
            return False
        if _NEGATED_FAREWELL_RE.search(text):
            return False
        haystack = text if self.policy.case_sensitive else text.lower()
        for phrase in self.policy.required_farewell_phrases:
            needle = phrase if self.policy.case_sensitive else phrase.lower()
            if needle in haystack:
                return True
        return False

    def record_agent_turn(self, text: str, playback_completed: bool = False) -> EtiquetteState:
        """Record the latest agent utterance and re-evaluate the gate state."""
        self.last_agent_turn = text
        self.playback_completed = playback_completed
        if self._matches_farewell(text):
            if playback_completed:
                self.state = EtiquetteState.READY_TO_HANGUP
                self.verified = True
            else:
                self.state = EtiquetteState.FAREWELL_PENDING
                self.verified = False
        else:
            self.state = EtiquetteState.IDLE
            self.verified = False
        return self.state

    def mark_playback_completed(self) -> EtiquetteState:
        """Mark the current `last_agent_turn` audio playback as completed."""
        self.playback_completed = True
        if self.state == EtiquetteState.FAREWELL_PENDING and self._matches_farewell(
            self.last_agent_turn
        ):
            self.state = EtiquetteState.READY_TO_HANGUP
            self.verified = True
        return self.state

    def mark_remote_hangup(self) -> EtiquetteState:
        """Record that the remote party disconnected first."""
        self.remote_hangup = True
        self.state = EtiquetteState.READY_TO_HANGUP
        return self.state

    def can_end_call(
        self,
        *,
        last_agent_turn: str | None = None,
        playback_completed: bool | None = None,
        remote_hangup: bool | None = None,
    ) -> HangupDecision:
        """Check whether `end_call` / SIP `BYE` is permitted right now."""
        effective_remote_hangup = self.remote_hangup if remote_hangup is None else remote_hangup
        if effective_remote_hangup:
            self.state = EtiquetteState.READY_TO_HANGUP
            return HangupDecision(
                allowed=True,
                state=self.state,
                reason="Remote party hung up; bypassed farewell wait gracefully.",
                wait_sec=0.0,
                bypassed_by_remote_hangup=True,
            )

        if last_agent_turn is not None:
            self.record_agent_turn(
                last_agent_turn,
                playback_completed=bool(playback_completed)
                if playback_completed is not None
                else False,
            )
        elif playback_completed is True:
            self.mark_playback_completed()
        elif playback_completed is False:
            self.playback_completed = False
            if self._matches_farewell(self.last_agent_turn):
                self.state = EtiquetteState.FAREWELL_PENDING
                self.verified = False

        if not self._matches_farewell(self.last_agent_turn):
            self.state = EtiquetteState.IDLE
            self.verified = False
            required = ", ".join(self.policy.required_farewell_phrases)
            return HangupDecision(
                allowed=False,
                state=self.state,
                reason=(
                    f"Blocked end_call: last_agent_turn does not contain a required "
                    f"{self.policy.lang} farewell ({required})."
                ),
            )

        if not self.playback_completed:
            self.state = EtiquetteState.FAREWELL_PENDING
            self.verified = False
            return HangupDecision(
                allowed=False,
                state=self.state,
                reason=(
                    "Blocked end_call: farewell utterance has not finished playback "
                    "(playback_completed=False)."
                ),
            )

        self.state = EtiquetteState.READY_TO_HANGUP
        self.verified = True
        return HangupDecision(
            allowed=True,
            state=self.state,
            reason=(
                f"Verified {self.policy.lang} farewell completed playback; "
                f"wait {self.post_farewell_wait_sec:.1f}s before SIP BYE."
            ),
            wait_sec=self.post_farewell_wait_sec,
        )
