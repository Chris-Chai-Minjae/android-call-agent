"""Country safety policy packs, pre-dial guard, rate limiter, and SIP diagnostics.

Ported from voice-inquiry-mcp (MIT License, see THIRD_PARTY_NOTICES.md).
"""

from __future__ import annotations

import json
import re
import time
from collections import deque
from importlib import resources
from typing import Any, Callable

from .models import SafetyCheckResult, SipDiagnostic

DEFAULT_MAX_DURATION_SEC = 180
DEFAULT_MAX_CALLS_PER_HOUR = 10


def load_safety_policies() -> dict[str, Any]:
    """Load bundled country safety policies."""
    pack_dir = resources.files("call_agent.safety_packs")
    return json.loads(pack_dir.joinpath("policies.json").read_text(encoding="utf-8"))


def _strip_dtmf_suffix(number: str) -> str:
    """Return the dialable segment before any DTMF pause/extension marker (`#`, `*`)."""
    raw = (number or "").strip()
    return re.split(r"[#*]", raw, maxsplit=1)[0]


def normalize_phone_number(number: str, *, origin_country: str | None = None) -> str:
    """Strip formatting characters while preserving `+` and distinguishing IDD `010` from KR mobiles.

    Rules for leading `010`:
    - When `origin_country="KR"`, 11-digit (or shorter) `010` numbers are kept as domestic mobile
      prefixes; longer numbers (`len > 11`) still fall through to IDD stripping/blocking.
    - When `origin_country="JP"`, `010` before >2 digits is treated as Japan's IDD exit prefix.
    - When `origin_country` is unset, an 11-digit `010` + 8-digit number is treated as a Korean
      domestic mobile and is NOT stripped.
    """
    raw = _strip_dtmf_suffix(number)
    has_plus = raw.startswith("+")
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return ""
    if has_plus:
        return f"+{digits}"
    for exit_code in ("011", "00"):
        if digits.startswith(exit_code) and len(digits) > len(exit_code) + 2:
            return f"+{digits[len(exit_code):]}"
    if digits.startswith("010"):
        origin = origin_country.upper() if origin_country else None
        if origin == "KR" and len(digits) <= 11:
            return digits
        if origin == "JP":
            if len(digits) > 5:
                return f"+{digits[3:]}"
            return digits
        if len(digits) == 11:
            return digits
        rest = digits[3:]
        if rest[:2] in ("81", "82") and len(rest[2:]) >= 9:
            return f"+{rest}"
        if rest.startswith("1") and len(rest[1:]) >= 9:
            return f"+{rest}"
        if len(digits) < 11 and (
            (rest[:2] in ("81", "82") and len(rest) > 2)
            or (rest.startswith("1") and len(rest) > 1)
        ):
            return f"+{rest}"
    return digits


def _digits_only(number: str) -> str:
    return re.sub(r"\D", "", number or "")


def detect_country(normalized: str, country_hint: str | None = None) -> str:
    if country_hint:
        return country_hint.upper()
    if normalized.startswith("+82"):
        return "KR"
    if normalized.startswith("+81"):
        return "JP"
    if normalized.startswith("+1"):
        return "US"
    if re.fullmatch(r"010\d{8}", normalized):
        return "KR"
    if normalized.startswith("0120") or normalized.startswith("0570"):
        return "JP"
    if normalized.startswith("060"):
        return "KR"
    return "GLOBAL"


def _national_digits(normalized: str, country: str) -> str:
    digits = _digits_only(normalized)
    if country == "KR" and digits.startswith("82"):
        return "0" + digits[2:] if not digits[2:].startswith("0") else digits[2:]
    if country == "JP" and digits.startswith("81"):
        return "0" + digits[2:] if not digits[2:].startswith("0") else digits[2:]
    if country == "US" and digits.startswith("1") and len(digits) == 11:
        return digits
    return digits


def diagnose_sip_error(
    code: int,
    number: str,
    reason: str = "",
    origination_country: str = "US",
) -> SipDiagnostic:
    """Convert raw SIP error codes into structured, actionable diagnostics."""
    norm = normalize_phone_number(number)
    digits = _digits_only(norm)
    country = detect_country(norm)
    national = _national_digits(norm, country)

    if code == 200:
        return SipDiagnostic(
            code=200,
            reason=reason or "OK",
            number=norm,
            explanation="Call connected normally.",
            action="ok",
            retryable=False,
        )

    if code == 480 and (
        national.startswith("0120")
        or digits.startswith("0120")
        or digits.startswith("81120")
        or digits.startswith("810120")
    ):
        return SipDiagnostic(
            code=480,
            reason=reason or "Temporarily Unavailable",
            number=norm,
            explanation=(
                f"SIP 480 on Japanese 0120 toll-free number from {origination_country} "
                "origination: domestic toll-free lines commonly reject international SIP "
                "calls. Skip this number or fall back to a local geographic store line."
            ),
            action="fallback",
            retryable=False,
        )

    if code == 480:
        return SipDiagnostic(
            code=480,
            reason=reason or "Temporarily Unavailable",
            number=norm,
            explanation=(
                "SIP 480 Temporarily Unavailable: destination did not answer, is busy, "
                "or rejected the route. Auto-redial is disabled; proceed to next target."
            ),
            action="fallback",
            retryable=False,
        )

    if code == 403:
        return SipDiagnostic(
            code=403,
            reason=reason or "Forbidden",
            number=norm,
            explanation=(
                "SIP 403 Forbidden: carrier or safety policy rejected the call "
                "(check geo-permissions or allowlist). Do not retry automatically."
            ),
            action="abort",
            retryable=False,
        )

    if code in (408, 504):
        return SipDiagnostic(
            code=code,
            reason=reason or "Request Timeout",
            number=norm,
            explanation=(
                f"SIP {code} timeout waiting for answer. Move to next fallback store."
            ),
            action="fallback",
            retryable=False,
        )

    if code == 486:
        return SipDiagnostic(
            code=486,
            reason=reason or "Busy Here",
            number=norm,
            explanation="Line is busy. Skip and try the next candidate store.",
            action="fallback",
            retryable=False,
        )

    return SipDiagnostic(
        code=code,
        reason=reason or "SIP Error",
        number=norm,
        explanation=f"SIP {code} ({reason or 'error'}). Auto-redial disabled; skip target.",
        action="skip",
        retryable=False,
    )


class HourlyRateLimiter:
    """Sliding-window per-hour call rate limiter."""

    def __init__(
        self,
        max_calls_per_hour: int = DEFAULT_MAX_CALLS_PER_HOUR,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.max_calls_per_hour = max(1, int(max_calls_per_hour))
        self._clock = clock or time.monotonic
        self._timestamps: deque[float] = deque()

    def _prune(self, now: float) -> None:
        cutoff = now - 3600.0
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()

    def allow(self) -> bool:
        now = self._clock()
        self._prune(now)
        return len(self._timestamps) < self.max_calls_per_hour

    def record(self) -> None:
        now = self._clock()
        self._prune(now)
        self._timestamps.append(now)

    @property
    def count_last_hour(self) -> int:
        self._prune(self._clock())
        return len(self._timestamps)


class PreDialGuard:
    """Hard safety guard run before any call attempt (dry-run or real PSTN).

    Blocks emergency numbers, toll/toll-free/premium prefixes, short codes,
    non-allowlisted numbers on real calls, and rate-limit violations.
    """

    def __init__(
        self,
        *,
        allowlist: list[str] | set[str] | None = None,
        max_duration_sec: int = DEFAULT_MAX_DURATION_SEC,
        max_calls_per_hour: int = DEFAULT_MAX_CALLS_PER_HOUR,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.policies = load_safety_policies()
        self.allowlist = {
            normalize_phone_number(n) for n in (allowlist or []) if n and n.strip()
        }
        self.max_duration_sec = min(int(max_duration_sec), DEFAULT_MAX_DURATION_SEC)
        self.rate_limiter = HourlyRateLimiter(
            max_calls_per_hour=max_calls_per_hour,
            clock=clock,
        )
        self.auto_redial_allowed = False

    def check(
        self,
        number: str,
        *,
        country: str | None = None,
        origin_country: str | None = None,
        android_domestic: bool = False,
        dry_run: bool = True,
        consume_quota: bool = False,
    ) -> SafetyCheckResult:
        norm = normalize_phone_number(number, origin_country=origin_country)
        digits = _digits_only(norm)
        detected = detect_country(norm, country)
        national = _national_digits(norm, detected)

        if not digits:
            return SafetyCheckResult(
                allowed=False,
                normalized_number=norm,
                country_hint=detected,
                reason="Invalid empty or non-numeric destination.",
                rule_triggered="invalid_number",
                max_duration_sec=self.max_duration_sec,
                dry_run=dry_run,
            )

        emergency = set(self.policies.get("global_emergency_numbers", []))
        country_policy = self.policies.get("countries", {}).get(detected, {})
        emergency.update(country_policy.get("emergency_numbers", []))
        emergency_candidates = {digits, national, national.lstrip("0")}
        if detected == "KR" and digits.startswith("82"):
            emergency_candidates.add(digits[2:])
        elif detected == "JP" and digits.startswith("81"):
            emergency_candidates.add(digits[2:])
        elif detected == "US" and digits.startswith("1"):
            emergency_candidates.add(digits[1:])
        if emergency_candidates & emergency:
            return SafetyCheckResult(
                allowed=False,
                normalized_number=norm,
                country_hint=detected,
                reason=f"Hard-blocked emergency number: {norm}.",
                rule_triggered="emergency_number",
                diagnostic=diagnose_sip_error(403, norm, "Emergency Number Blocked"),
                max_duration_sec=self.max_duration_sec,
                dry_run=dry_run,
            )

        max_short = int(country_policy.get("max_short_code_len", 5))
        if len(digits) <= max_short:
            return SafetyCheckResult(
                allowed=False,
                normalized_number=norm,
                country_hint=detected,
                reason=f"Hard-blocked short code ({len(digits)} digits): {norm}.",
                rule_triggered="short_code",
                diagnostic=diagnose_sip_error(403, norm, "Short Code Blocked"),
                max_duration_sec=self.max_duration_sec,
                dry_run=dry_run,
            )

        blocked_prefixes = list(self.policies.get("global_blocked_prefixes", []))
        if android_domestic and detected == "KR":
            # Domestic customer service numbers do not use the SIP toll-free routes.
            blocked_prefixes = ["060", "900", "1900"]
        else:
            blocked_prefixes.extend(country_policy.get("blocked_prefixes", []))
        candidates = {digits, national}
        if digits.startswith("81") and len(digits) > 2:
            tail = digits[2:]
            candidates.add(tail)
            candidates.add("0" + tail if not tail.startswith("0") else tail)
        if digits.startswith("82") and len(digits) > 2:
            tail = digits[2:]
            candidates.add(tail)
            candidates.add("0" + tail if not tail.startswith("0") else tail)

        for prefix in blocked_prefixes:
            for cand in candidates:
                if cand.startswith(prefix):
                    diag = (
                        diagnose_sip_error(480, norm, "Toll-Free Route Blocked")
                        if prefix == "0120"
                        else diagnose_sip_error(403, norm, f"Prefix {prefix} Blocked")
                    )
                    return SafetyCheckResult(
                        allowed=False,
                        normalized_number=norm,
                        country_hint=detected,
                        reason=(
                            f"Hard-blocked toll/premium/toll-free prefix '{prefix}' "
                            f"on number {norm}."
                        ),
                        rule_triggered=f"blocked_prefix:{prefix}",
                        diagnostic=diag,
                        max_duration_sec=self.max_duration_sec,
                        dry_run=dry_run,
                    )

        if not dry_run and norm not in self.allowlist:
            return SafetyCheckResult(
                allowed=False,
                normalized_number=norm,
                country_hint=detected,
                reason=(
                    f"Blocked real PSTN call: {norm} is not in the configured allowlist."
                ),
                rule_triggered="allowlist_required",
                diagnostic=diagnose_sip_error(403, norm, "Not in Allowlist"),
                max_duration_sec=self.max_duration_sec,
                dry_run=dry_run,
            )

        if not self.rate_limiter.allow():
            return SafetyCheckResult(
                allowed=False,
                normalized_number=norm,
                country_hint=detected,
                reason=(
                    f"Rate limit exceeded: max {self.rate_limiter.max_calls_per_hour} "
                    "calls per hour."
                ),
                rule_triggered="rate_limit",
                diagnostic=diagnose_sip_error(403, norm, "Rate Limited"),
                max_duration_sec=self.max_duration_sec,
                dry_run=dry_run,
            )

        if consume_quota:
            self.rate_limiter.record()

        return SafetyCheckResult(
            allowed=True,
            normalized_number=norm,
            country_hint=detected,
            reason=(
                "Dry-run allowed (no real PSTN call placed)."
                if dry_run
                else "Allowed by allowlist and safety policies."
            ),
            rule_triggered=None,
            max_duration_sec=self.max_duration_sec,
            dry_run=dry_run,
        )
