from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone, tzinfo
import re
import time
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from .config import BookingApiConfig

ConsultationMode = Literal["phone", "visit"]

_WEEKDAY_KO = ("월", "화", "수", "목", "금", "토", "일")
_WEEKDAY_INDEX = {name: idx for idx, name in enumerate(_WEEKDAY_KO)}

_ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})(?!\d)")
_MONTH_DAY_RE = re.compile(r"(?<!\d)(\d{1,2})\s*월\s*(\d{1,2})\s*일")
_WEEKDAY_FULL_RE = re.compile(r"(이번\s*주|다음\s*주|차주)?\s*([월화수목금토일])요일")
_WEEKDAY_SHORT_RE = re.compile(
    r"(?:^|[\s,(])(이번\s*주\s*|다음\s*주\s*|차주\s*)?([월화수목금토일])(?=$|[\s,).에은는도])"
)


def get_kst_timezone(tz_name: str = "Asia/Seoul") -> tzinfo:
    """Return ZoneInfo for the given timezone name, falling back to fixed UTC+9."""
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=9), name="KST")


KST = get_kst_timezone("Asia/Seoul")


class BookingClient:
    """Read-only HTTP client for external live consultation/booking availability."""

    def __init__(
        self,
        config: BookingApiConfig | None = None,
        *,
        base_url: str | None = None,
        timeout_sec: float | None = None,
        cache_ttl_sec: float | None = None,
        enabled: bool | None = None,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        cfg = config or BookingApiConfig()
        self.enabled: bool = cfg.enabled if enabled is None else bool(enabled)
        resolved_base = base_url if base_url is not None else cfg.base_url
        self.base_url: str = (resolved_base or "https://example.com").strip().rstrip("/")
        self.timeout_sec: float = float(timeout_sec if timeout_sec is not None else cfg.timeout_sec)
        self.cache_ttl_sec: float = float(cache_ttl_sec if cache_ttl_sec is not None else cfg.cache_ttl_sec)
        self._http_client: httpx.AsyncClient | None = http_client
        self._owns_client: bool = http_client is None
        self._transport: httpx.AsyncBaseTransport | None = transport
        self._clock: Callable[[], float] = clock or time.monotonic
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def _get_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            kwargs: dict[str, Any] = {
                "base_url": self.base_url,
                "timeout": self.timeout_sec,
            }
            if self._transport is not None:
                kwargs["transport"] = self._transport
            self._http_client = httpx.AsyncClient(**kwargs)
            self._owns_client = True
        return self._http_client

    async def get_availability(self, mode: ConsultationMode) -> dict[str, Any]:
        """Fetch live consultation slots for mode ('phone' or 'visit') without sending PII."""
        if mode not in ("phone", "visit"):
            raise ValueError(f"Unsupported consultation mode: {mode!r}")
        if not self.enabled:
            raise RuntimeError("booking_api_disabled")

        now_mono = self._clock()
        if self.cache_ttl_sec > 0:
            cached = self._cache.get(mode)
            if cached is not None and (now_mono - cached[0]) < self.cache_ttl_sec:
                return cached[1]

        client = self._get_client()
        resp = await client.get(
            f"{self.base_url}/api/consultation/availability",
            params={"mode": mode},
            headers={"Accept": "application/json"},
            timeout=self.timeout_sec,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("days"), dict):
            raise ValueError("Invalid availability response schema: missing 'days' mapping")

        self._cache[mode] = (now_mono, data)
        return data

    async def aclose(self) -> None:
        """Close the internal HTTP client if owned by this BookingClient."""
        if self._http_client is not None and self._owns_client:
            await self._http_client.aclose()
            self._http_client = None


def _parse_iso_date(raw: Any) -> date | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _parse_date_hint(hint: str, today: date) -> date | None:
    """Parse common Korean date expressions (ISO, M월 D일, 오늘/내일/모레, weekday) relative to KST today."""
    text = (hint or "").strip()
    if not text:
        return None

    m_iso = _ISO_DATE_RE.search(text)
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            pass

    m_md = _MONTH_DAY_RE.search(text)
    if m_md:
        month = int(m_md.group(1))
        day = int(m_md.group(2))
        try:
            candidate = date(today.year, month, day)
            if candidate < today - timedelta(days=1):
                candidate = date(today.year + 1, month, day)
            return candidate
        except ValueError:
            pass

    if "오늘" in text:
        return today
    if "내일" in text:
        return today + timedelta(days=1)
    if "모레" in text:
        return today + timedelta(days=2)
    if "글피" in text:
        return today + timedelta(days=3)

    m_wd = _WEEKDAY_FULL_RE.search(text) or _WEEKDAY_SHORT_RE.search(text)
    if m_wd:
        week_prefix = (m_wd.group(1) or "").replace(" ", "")
        day_char = m_wd.group(2)
        target_wd = _WEEKDAY_INDEX.get(day_char)
        if target_wd is not None:
            if week_prefix in ("다음주", "차주"):
                next_monday = today + timedelta(days=7 - today.weekday())
                return next_monday + timedelta(days=target_wd)
            delta = (target_wd - today.weekday()) % 7
            return today + timedelta(days=delta)

    return None


def _format_date_ko(d: date) -> str:
    return f"{d.month}월 {d.day}일({_WEEKDAY_KO[d.weekday()]})"


def _format_slots(slots: list[str]) -> str:
    if len(slots) <= 6:
        return ", ".join(slots)
    sample = ", ".join(slots[:3])
    return f"{slots[0]}~{slots[-1]} 사이 {len(slots)}건 (예: {sample}, {slots[-1]})"


def _now_in_tz(tz: tzinfo) -> datetime:
    return datetime.now(tz)


def format_availability_summary(
    data: dict[str, Any],
    mode: str,
    date_hint: str = "",
    max_days: int = 3,
    *,
    now: datetime | None = None,
    booking_url: str = "https://example.com/booking",
) -> str:
    """Format /api/consultation/availability JSON into a concise Korean summary."""
    norm_mode = "visit" if str(mode).strip().lower() == "visit" else "phone"
    mode_label = "방문 상담" if norm_mode == "visit" else "전화 상담"
    limit_days = max(1, int(max_days))

    tz_name = str(data.get("timeZone") or "Asia/Seoul").strip() or "Asia/Seoul"
    tz = get_kst_timezone(tz_name)
    to_date = _parse_iso_date(data.get("to"))

    if now is not None:
        aware_now = now.replace(tzinfo=tz) if now.tzinfo is None else now.astimezone(tz)
        today = aware_now.date()
    else:
        today = _now_in_tz(tz).date()
    today_prefix = f"오늘 {_format_date_ko(today)} 기준 "

    raw_days = data.get("days")
    parsed_days: list[tuple[date, list[str]]] = []
    days_by_date: dict[date, list[str]] = {}
    if isinstance(raw_days, dict):
        for raw_day, raw_slots in raw_days.items():
            parsed_d = _parse_iso_date(raw_day)
            if parsed_d is None or not isinstance(raw_slots, list):
                continue
            cleaned_slots = sorted(
                {str(slot).strip() for slot in raw_slots if isinstance(slot, str) and str(slot).strip()}
            )
            days_by_date[parsed_d] = cleaned_slots
            if cleaned_slots:
                parsed_days.append((parsed_d, cleaned_slots))
    parsed_days.sort(key=lambda item: item[0])

    target_date = _parse_date_hint(date_hint, today)
    if target_date is not None:
        target_slots = days_by_date.get(target_date, [])
        if target_slots:
            return f"{today_prefix}{mode_label} {_format_date_ko(target_date)} 가능 시간: {_format_slots(target_slots)}"

        nearby = [(d, s) for d, s in parsed_days if d >= today]
        if not nearby:
            nearby = parsed_days
        picked = nearby[:limit_days]
        out_of_range = to_date is not None and target_date > to_date
        if out_of_range:
            base_msg = f"{mode_label} {_format_date_ko(target_date)}은 온라인 예약 가능 기간 밖입니다."
        else:
            base_msg = f"{mode_label} {_format_date_ko(target_date)}에는 예약 가능한 빈 시간이 없습니다."
        if picked:
            alt_text = " / ".join(f"{_format_date_ko(d)} {_format_slots(slots)}" for d, slots in picked)
            return f"{today_prefix}{base_msg} 가까운 가능 시간: {alt_text}"
        return f"{today_prefix}{base_msg} 온라인 예약({booking_url})에서 확인해 주세요."

    upcoming = [(d, s) for d, s in parsed_days if d >= today]
    picked = (upcoming or parsed_days)[:limit_days]
    if not picked:
        return f"{today_prefix}현재 조회 기간 내 {mode_label} 예약 가능한 빈 시간이 없습니다. 온라인 예약({booking_url})에서 확인해 주세요."

    summary_parts = " / ".join(f"{_format_date_ko(d)} {_format_slots(slots)}" for d, slots in picked)
    return f"{today_prefix}{mode_label} 예약 가능 시간: {summary_parts}"
