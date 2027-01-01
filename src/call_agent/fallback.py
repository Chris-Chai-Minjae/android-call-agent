"""Auto-fallback multi-store comparison across candidate targets.

Ported from voice-inquiry-mcp (MIT License, see THIRD_PARTY_NOTICES.md).
Adapted for call-agent: accepts an injected `call_fn` for real/mock attempts and
falls back to a safety-guard-only planner when no caller is provided.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from typing import Any

from .extractor import render_sms_receipt
from .models import (
    CallResult,
    ComparisonResult,
    InquiryStatus,
    StoreTarget,
)
from .safety import PreDialGuard, diagnose_sip_error

CallFn = Callable[[StoreTarget, str, str, bool], CallResult | Awaitable[CallResult]]


def _finalize_comparison(
    targets: list[StoreTarget],
    attempts: list[CallResult],
    *,
    item: str,
    caller_lang: str,
    dry_run: bool,
    winner: CallResult | None,
    has_uncertain: bool,
) -> ComparisonResult:
    if winner is not None:
        overall = InquiryStatus.CONFIRMED
        summary = (
            f"Confirmed at {winner.target_name} ({winner.target_number}) "
            f"after {len(attempts)} attempt(s)."
        )
    elif has_uncertain:
        overall = InquiryStatus.UNCERTAIN
        summary = (
            f"No confirmed stock across {len(attempts)} store(s); "
            "at least one result is uncertain and requires follow-up."
        )
    else:
        overall = InquiryStatus.DENIED
        summary = f"All {len(attempts)} store(s) confirmed out of stock."

    tag = "[DRY-RUN] " if dry_run else ""
    lines = [
        f"{tag}Multi-Store Check: {item}",
        f"Overall: {overall.value.upper()} ({len(attempts)}/{len(targets)} called)",
    ]
    for idx, att in enumerate(attempts, start=1):
        detail = (
            f"SIP {att.sip_status}"
            if att.sip_status and att.sip_status != 200
            else att.status.value.upper()
        )
        lines.append(f"{idx}. {att.target_name or att.target_number}: {detail}")
    if winner is not None:
        lines.append(f"Winner: {winner.target_name} ({winner.target_number})")

    return ComparisonResult(
        item=item,
        caller_lang=caller_lang,
        dry_run=dry_run,
        winner=winner.target_name if winner else None,
        winner_number=winner.target_number if winner else None,
        overall_status=overall,
        attempts=attempts,
        summary=summary,
        sms_receipt="\n".join(lines),
    )


def guard_only_attempt(
    guard: PreDialGuard,
    target: StoreTarget,
    item: str,
    caller_lang: str,
    dry_run: bool,
) -> CallResult:
    """Evaluate a target with PreDialGuard only (no real call is placed)."""
    check = guard.check(
        target.phone_number,
        country=target.country,
        dry_run=dry_run,
        consume_quota=False,
    )
    if not check.allowed:
        sip_code = check.diagnostic.code if check.diagnostic else 403
        return CallResult(
            call_id=f"fallback-{target.phone_number}",
            target_name=target.name,
            target_number=check.normalized_number or target.phone_number,
            lang=target.lang,
            item=item,
            dry_run=dry_run,
            status=InquiryStatus.UNCERTAIN,
            confidence=0.0,
            follow_up_needed=True,
            sip_status=sip_code,
            sip_diagnostic=check.diagnostic,
            max_duration_sec=check.max_duration_sec,
            error=check.reason,
        )

    outcome = target.mock_outcome or "uncertain"
    if outcome in ("sip_480", "timeout", "no_answer"):
        code = 480 if outcome in ("sip_480", "no_answer") else 408
        reason = {
            "sip_480": "Temporarily Unavailable",
            "timeout": "Request Timeout",
            "no_answer": "No Answer",
        }[outcome]
        diag = diagnose_sip_error(code, check.normalized_number, reason)
        return CallResult(
            call_id=f"fallback-{target.phone_number}",
            target_name=target.name,
            target_number=check.normalized_number,
            lang=target.lang,
            item=item,
            dry_run=dry_run,
            status=InquiryStatus.UNCERTAIN,
            confidence=0.0,
            follow_up_needed=True,
            sip_status=code,
            sip_diagnostic=diag,
            max_duration_sec=check.max_duration_sec,
            error=diag.explanation,
        )

    status_map = {
        "confirmed": InquiryStatus.CONFIRMED,
        "denied": InquiryStatus.DENIED,
        "uncertain": InquiryStatus.UNCERTAIN,
    }
    status = status_map.get(outcome, InquiryStatus.UNCERTAIN)
    confidence = {"confirmed": 0.9, "denied": 0.88}.get(outcome, 0.3)
    quote = (target.mock_reply or "").strip() or None
    return CallResult(
        call_id=f"fallback-{target.phone_number}",
        target_name=target.name,
        target_number=check.normalized_number,
        lang=target.lang,
        item=item,
        dry_run=dry_run,
        status=status,
        confidence=confidence,
        evidence_quote=quote,
        follow_up_needed=status == InquiryStatus.UNCERTAIN,
        sip_status=200,
        sip_diagnostic=diagnose_sip_error(200, check.normalized_number, "OK"),
        max_duration_sec=check.max_duration_sec,
    )


def check_inventory_fallback(
    targets: list[StoreTarget],
    item: str,
    *,
    caller_lang: str = "ko-KR",
    dry_run: bool = True,
    guard: PreDialGuard | None = None,
    call_fn: CallFn | None = None,
) -> ComparisonResult:
    """Sequentially call candidate stores until one returns `confirmed`.

    Rules:
    - Advances automatically on `denied`, SIP errors (e.g. SIP 480), timeout, no-answer.
    - NEVER treats `uncertain` as `confirmed`; records it and continues checking.
    - Returns structured JSON comparison + concise SMS receipt.
    """
    safety_guard = guard or PreDialGuard()
    attempts: list[CallResult] = []
    winner: CallResult | None = None
    has_uncertain = False

    for target in targets:
        if call_fn is not None:
            result = call_fn(target, item, caller_lang, dry_run)
            if inspect.isawaitable(result):
                raise TypeError("call_fn returned awaitable; use check_inventory_fallback_async")
        else:
            result = guard_only_attempt(safety_guard, target, item, caller_lang, dry_run)
        attempts.append(result)

        if result.status == InquiryStatus.CONFIRMED:
            winner = result
            break
        if result.status == InquiryStatus.UNCERTAIN:
            has_uncertain = True
            if result.error in ("canceled", "call_timeout", "dry_run"):
                break

    return _finalize_comparison(
        targets,
        attempts,
        item=item,
        caller_lang=caller_lang,
        dry_run=dry_run,
        winner=winner,
        has_uncertain=has_uncertain,
    )


async def check_inventory_fallback_async(
    targets: list[StoreTarget],
    item: str,
    *,
    caller_lang: str = "ko-KR",
    dry_run: bool = True,
    guard: PreDialGuard | None = None,
    call_fn: Callable[..., Any] | None = None,
) -> ComparisonResult:
    """Async variant of `check_inventory_fallback` accepting an awaiting `call_fn`."""
    safety_guard = guard or PreDialGuard()
    attempts: list[CallResult] = []
    winner: CallResult | None = None
    has_uncertain = False

    for target in targets:
        if call_fn is not None:
            maybe = call_fn(target, item, caller_lang, dry_run)
            result = await maybe if inspect.isawaitable(maybe) else maybe
        else:
            result = guard_only_attempt(safety_guard, target, item, caller_lang, dry_run)
        attempts.append(result)

        if result.status == InquiryStatus.CONFIRMED:
            winner = result
            break
        if result.status == InquiryStatus.UNCERTAIN:
            has_uncertain = True
            if result.error in ("canceled", "call_timeout", "dry_run"):
                break

    return _finalize_comparison(
        targets,
        attempts,
        item=item,
        caller_lang=caller_lang,
        dry_run=dry_run,
        winner=winner,
        has_uncertain=has_uncertain,
    )
