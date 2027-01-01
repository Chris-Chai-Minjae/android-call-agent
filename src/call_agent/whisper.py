"""Killer Feature 2: Live Whisper private operator-to-agent instruction queue."""

from __future__ import annotations

import re
import uuid
from typing import Callable

from call_agent.models import WhisperItem, WhisperStatus


class WhisperManager:
    """Queues private instructions for the next agent turn without leaking them verbatim.

    Lifecycle per whisper item:
        queued -> injected -> consumed
    """

    def __init__(self, clock_ms: Callable[[], int] | None = None) -> None:
        self._clock_ms = clock_ms or (lambda: 0)
        self._queues: dict[str, list[WhisperItem]] = {}

    def queue(
        self,
        call_id: str,
        instruction: str,
        *,
        timestamp_ms: int | None = None,
    ) -> WhisperItem:
        clean = (instruction or "").strip()
        if not clean:
            raise ValueError("Whisper instruction cannot be empty.")
        now = self._clock_ms() if timestamp_ms is None else int(timestamp_ms)
        item = WhisperItem(
            id=f"wsp_{uuid.uuid4().hex[:8]}",
            call_id=call_id,
            instruction=clean,
            status=WhisperStatus.QUEUED,
            created_at_ms=now,
        )
        self._queues.setdefault(call_id, []).append(item)
        return item

    def get_queue(self, call_id: str) -> list[WhisperItem]:
        return [item.model_copy() for item in self._queues.get(call_id, [])]

    def inject_pending(
        self,
        call_id: str,
        *,
        timestamp_ms: int | None = None,
    ) -> list[WhisperItem]:
        """Transition all `queued` whispers for `call_id` to `injected`."""
        now = self._clock_ms() if timestamp_ms is None else int(timestamp_ms)
        injected: list[WhisperItem] = []
        for item in self._queues.get(call_id, []):
            if item.status == WhisperStatus.QUEUED:
                item.status = WhisperStatus.INJECTED
                item.injected_at_ms = now
                injected.append(item.model_copy())
        return injected

    def consume_injected(
        self,
        call_id: str,
        *,
        timestamp_ms: int | None = None,
    ) -> list[WhisperItem]:
        """Mark all `injected` whispers for `call_id` as `consumed` after turn generation."""
        now = self._clock_ms() if timestamp_ms is None else int(timestamp_ms)
        consumed: list[WhisperItem] = []
        for item in self._queues.get(call_id, []):
            if item.status == WhisperStatus.INJECTED:
                item.status = WhisperStatus.CONSUMED
                item.consumed_at_ms = now
                consumed.append(item.model_copy())
        return consumed

    @staticmethod
    def build_private_system_note(items: list[WhisperItem]) -> str:
        """Format injected whispers strictly as a private internal directive."""
        if not items:
            return ""
        lines = [
            "[PRIVATE OPERATOR WHISPER - DO NOT READ VERBATIM TO CALLEE]",
        ]
        for item in items:
            lines.append(f"- {item.instruction}")
        return "\n".join(lines)

    @staticmethod
    def sanitize_agent_utterance(utterance: str, items: list[WhisperItem]) -> str:
        """Guardrail ensuring raw whisper text is never spoken verbatim to the callee.

        Handles case-insensitive and whitespace/newline-normalized exact matches.
        Note: paraphrased leaks require LLM-level policy enforcement and are not
        detected by this deterministic string guardrail.
        """
        cleaned = utterance
        for item in items:
            tokens = item.instruction.split()
            if not tokens:
                continue
            pattern = re.compile(r"\s+".join(re.escape(tok) for tok in tokens), re.IGNORECASE)
            cleaned = pattern.sub(" ", cleaned)
        return " ".join(cleaned.split())
