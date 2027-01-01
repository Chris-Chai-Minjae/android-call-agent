"""IVR DTMF navigator with auto, guided, and preset modes + audit log."""

from __future__ import annotations

import re
from dataclasses import dataclass

from call_agent.models import IvrMode, IvrStep

DEFAULT_MAX_RETRIES = 2

_INTENT_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("inventory", ("inventory", "stock", "availability", "product", "재고", "상품", "在庫", "商品")),
    ("store", ("store", "branch", "counter", "매장", "지점", "店舗", "売り場")),
    ("agent", ("operator", "representative", "staff", "agent", "counselor", "상담원", "직원", "연결", "オペレーター", "担当", "スタッフ")),
)

_RETRY_PROMPT_MARKERS = (
    "invalid",
    "did not understand",
    "didn't understand",
    "try again",
    "unrecognized",
    "잘못",
    "다시 입력",
    "다시 선택",
    "聞き取れ",
    "もう一度",
)

MAX_PROMPT_CHARS = 4096
_CLAUSE_PUNCTUATION = frozenset(".,;!?\n。、！？；")
_GREETING_PREFIXES = (
    "안녕하세요",
    "안녕하십니까",
    "감사합니다",
    "고객센터입니다",
    "전화 주셔서 감사합니다",
    "문의해 주셔서 감사합니다",
    "반갑습니다",
    "こんにちは",
    "こんばんは",
    "おはようございます",
    "お電話ありがとうございます",
    "ありがとうございます",
    "もしもし",
    "お問い合わせありがとうございます",
)
_CLOSING_SUFFIXES = (
    "감사합니다",
    "입니다",
    "주세요",
    "바랍니다",
    "ありがとうございます",
    "お願いします",
    "です",
    "ます",
)
_PRESSING_SUFFIXES = (
    "눌러주세요",
    "눌러 주세요",
    "누르세요",
    "누르십시오",
    "눌러라",
    "눌러",
    "누르",
    "押してください",
    "押して",
    "押します",
    "押す",
    "押せ",
)
_CLAUSE_CONJUNCTIONS = ("또는", "혹은", "または", "もしくは", "あるいは")
_EN_PREFIX_RE = re.compile(
    r"(?:press\s+)?(?<![0-9*#A-Za-z])([0-9*#])(?![0-9*#])\s+(?:for|to)\s+",
    re.IGNORECASE,
)
_EN_PRESS_MARKER_RE = re.compile(r"\bpress\s+([0-9*#])(?![0-9*#])", re.IGNORECASE)
_TRIM_CHARS = " \t\r\n-:—–、。,.;!?！？；"


@dataclass(frozen=True)
class _DigitMarker:
    start: int
    end: int
    digit: str


def _clean_label(label: str, *, strip_particles: bool = False) -> str:
    cleaned = re.sub(r"\s+", " ", label).strip(_TRIM_CHARS)
    if strip_particles:
        cleaned = re.sub(r"^(?:은|는|이|가|을|를|は|を|が)\s*", "", cleaned)
        cleaned = re.sub(r"\s*(?:은|는|이|가|을|를|は|を|が)$", "", cleaned)
    cleaned = re.sub(
        r"^(?:or|and|또는|혹은|または|もしくは|か)\s+",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s+(?:and|or)$", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip().lower()


def _normalize_prompt(prompt: str) -> str:
    return re.sub(r"\s+", " ", (prompt or "")[:MAX_PROMPT_CHARS]).strip()


def _split_clauses(text: str) -> list[str]:
    clauses: list[str] = []
    current: list[str] = []
    lower = text.lower()
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch in _CLAUSE_PUNCTUATION:
            if current:
                clause = "".join(current).strip()
                if clause:
                    clauses.append(clause)
                current = []
            i += 1
            continue
        matched = False
        for word in (" or ",):
            if lower.startswith(word, i):
                if current:
                    clause = "".join(current).strip()
                    if clause:
                        clauses.append(clause)
                    current = []
                i += len(word)
                matched = True
                break
        if matched:
            continue
        for word in _CLAUSE_CONJUNCTIONS:
            if text.startswith(word, i):
                if current:
                    clause = "".join(current).strip()
                    if clause:
                        clauses.append(clause)
                    current = []
                i += len(word)
                matched = True
                break
        if matched:
            continue
        if ch == "か":
            prev_non_space = i - 1
            while prev_non_space >= 0 and text[prev_non_space] == " ":
                prev_non_space -= 1
            separate = (i > 0 and text[i - 1] == " ") or i + 1 >= n or text[i + 1] == " "
            after_ban = prev_non_space >= 0 and text[prev_non_space] == "番"
            if after_ban or separate:
                if current:
                    clause = "".join(current).strip()
                    if clause:
                        clauses.append(clause)
                    current = []
                i += 1
                continue
        current.append(ch)
        i += 1
    if current:
        clause = "".join(current).strip()
        if clause:
            clauses.append(clause)
    return clauses


def _find_digit_markers(text: str, suffix: str) -> list[_DigitMarker]:
    markers: list[_DigitMarker] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch in "0123456789*#":
            prev = i - 1
            while prev >= 0 and text[prev] == " ":
                prev -= 1
            prev_is_digit = prev >= 0 and text[prev] in "0123456789*#"
            if not prev_is_digit:
                j = i + 1
                while j < n and text[j] == " ":
                    j += 1
                if j < n and text[j] == suffix:
                    markers.append(_DigitMarker(i, j + 1, ch))
                    i = j + 1
                    continue
        i += 1
    return markers


def _strip_greeting_prefix(text: str) -> str:
    result = text.strip(_TRIM_CHARS)
    changed = True
    while changed:
        changed = False
        for greeting in _GREETING_PREFIXES:
            if result.startswith(greeting):
                result = result[len(greeting):].lstrip(_TRIM_CHARS)
                changed = True
    return result.strip(_TRIM_CHARS)


def _strip_closing_suffix(text: str) -> str:
    result = text.strip(_TRIM_CHARS)
    changed = True
    while changed:
        changed = False
        for verb in _PRESSING_SUFFIXES:
            if result.endswith(verb):
                prefix = result[:-len(verb)].rstrip(_TRIM_CHARS)
                prefix = re.sub(r"(?:을|를|を)\s*$", "", prefix).rstrip(_TRIM_CHARS)
                result = prefix
                changed = True
                break
        if changed:
            continue
        for closing in _CLOSING_SUFFIXES:
            if result.endswith(closing):
                result = result[:-len(closing)].rstrip(_TRIM_CHARS)
                changed = True
                break
        if changed:
            continue
        if result in {"을", "를", "を"}:
            result = ""
            changed = True
    return result.strip(_TRIM_CHARS)


def _parse_cjk_clause(text: str, suffix: str) -> list[tuple[str, str]]:
    markers = _find_digit_markers(text, suffix)
    if not markers:
        return []
    segments: list[str] = []
    last = 0
    for marker in markers:
        segments.append(text[last:marker.start])
        last = marker.end
    segments.append(text[last:])
    leading = _strip_greeting_prefix(segments[0])
    trailing = _strip_closing_suffix(segments[-1])
    digit_first = (not leading) or bool(trailing)
    found: list[tuple[str, str]] = []
    if digit_first:
        for idx, marker in enumerate(markers):
            label = _clean_label(segments[idx + 1], strip_particles=True)
            if label:
                found.append((marker.digit, label))
    else:
        for idx, marker in enumerate(markers):
            label = _clean_label(segments[idx], strip_particles=True)
            if label:
                found.append((marker.digit, label))
    return found


def _strip_leading_for(label: str) -> str:
    cleaned = label.strip()
    if cleaned.lower().startswith("for "):
        cleaned = cleaned[4:].strip()
    return cleaned


def _parse_english_clause(text: str) -> list[tuple[str, str]]:
    stripped = text.strip()
    if not stripped:
        return []
    if stripped.lower().startswith("for "):
        found: list[tuple[str, str]] = []
        previous_end = 0
        for match in _EN_PRESS_MARKER_RE.finditer(stripped):
            label = _strip_leading_for(stripped[previous_end:match.start()])
            label = _clean_label(label)
            if label:
                found.append((match.group(1), label))
            previous_end = match.end()
        if found:
            return found
    matches = list(_EN_PREFIX_RE.finditer(stripped))
    found = []
    for idx, match in enumerate(matches):
        label_start = match.end()
        label_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(stripped)
        label = _clean_label(stripped[label_start:label_end])
        if label:
            found.append((match.group(1), label))
    return found


def _extract_options(prompt: str) -> list[tuple[str, str]]:
    options: list[tuple[str, str]] = []
    for clause in _split_clauses(_normalize_prompt(prompt)):
        if "번" in clause:
            found = _parse_cjk_clause(clause, "번")
        elif "番" in clause:
            found = _parse_cjk_clause(clause, "番")
        else:
            found = _parse_english_clause(clause)
        options.extend(found)
    return options


@dataclass(frozen=True)
class IvrDecision:
    digit: str | None
    reason: str
    escalated: bool = False
    step: IvrStep | None = None


class IvrNavigator:
    """Navigates multi-stage IVR/ARS menus with a strict retry cap and audit trail."""

    def __init__(
        self,
        *,
        mode: IvrMode = IvrMode.AUTO,
        preset_digits: list[str] | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        self.mode = mode
        self.preset_digits = list(preset_digits or [])
        self.max_retries = max(0, int(max_retries))
        self._preset_idx = 0
        self._retries_used = 0
        self.path: list[IvrStep] = []

    def is_retry_prompt(self, prompt: str) -> bool:
        lower = (prompt or "").lower()
        return any(marker in lower for marker in _RETRY_PROMPT_MARKERS)

    def _infer_digit(self, prompt: str) -> tuple[str | None, str]:
        options = _extract_options(prompt)

        for intent, keywords in _INTENT_KEYWORDS:
            for digit, label in options:
                if any(kw in label for kw in keywords):
                    return digit, f"Matched {intent} option '{label}' in prompt."

        # Fallback: check for explicit fallback/operator '0'.
        lower = (prompt or "").lower()
        if "0" in lower and ("operator" in lower or "상담원" in lower or "担当" in lower):
            return "0", "Selected operator fallback digit '0'."

        return None, "No matching menu option found in prompt."

    def next_step(
        self,
        prompt: str,
        *,
        timestamp_ms: int = 0,
        guided_digit: str | None = None,
        guided_reason: str | None = None,
        record: bool = True,
    ) -> IvrDecision:
        """Choose a digit. Live senders defer recording until publication succeeds."""
        is_retry = self.is_retry_prompt(prompt)
        if is_retry:
            self._retries_used += 1
            if self._retries_used > self.max_retries:
                return IvrDecision(
                    digit=None,
                    reason=(
                        f"Max IVR retries exceeded ({self.max_retries}); "
                        "aborting DTMF navigation."
                    ),
                    escalated=True,
                )
        attempt = self._retries_used + 1 if is_retry else 1

        digit: str | None = None
        reason = ""

        if self.mode == IvrMode.PRESET:
            if self._preset_idx < len(self.preset_digits):
                digit = self.preset_digits[self._preset_idx]
                self._preset_idx += 1
                reason = f"Preset sequence digit #{self._preset_idx}."
            else:
                reason = "Preset DTMF sequence exhausted."
        elif self.mode == IvrMode.GUIDED:
            if guided_digit is not None:
                digit = str(guided_digit)
                reason = guided_reason or "Operator-guided DTMF digit."
            else:
                reason = "Waiting for operator-guided DTMF digit."
        else:
            digit, reason = self._infer_digit(prompt)
            if digit is None and not is_retry:
                self._retries_used += 1
                if self._retries_used > self.max_retries:
                    return IvrDecision(
                        digit=None,
                        reason=(
                            f"Max IVR retries exceeded ({self.max_retries}); "
                            "unrecognized menu."
                        ),
                        escalated=True,
                    )
                attempt = self._retries_used

        if digit is None:
            return IvrDecision(digit=None, reason=reason, escalated=False)

        step = IvrStep(
            prompt=prompt.strip(),
            digit_sent=digit,
            reason=reason,
            timestamp_ms=timestamp_ms,
            attempt=attempt,
        )
        if record:
            self.path.append(step)
        return IvrDecision(digit=digit, reason=reason, step=step)

    def record_manual_digit(
        self,
        digit: str,
        *,
        prompt: str = "",
        reason: str = "Manual send_dtmf tool call",
        timestamp_ms: int = 0,
    ) -> IvrStep:
        """Append a manual DTMF input (e.g. from MCP `send_dtmf`) to `path`."""
        step = IvrStep(
            prompt=prompt,
            digit_sent=str(digit),
            reason=reason,
            timestamp_ms=timestamp_ms,
            attempt=max(1, self._retries_used + 1),
        )
        self.path.append(step)
        return step
