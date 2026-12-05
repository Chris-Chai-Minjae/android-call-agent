from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from flip4_call_agent import booking_client as bc_mod
from flip4_call_agent.booking_client import KST, BookingClient, format_availability_summary
from flip4_call_agent.config import BookingApiConfig, load_config


def _sample_availability_payload(mode: str = "phone") -> dict[str, Any]:
    return {
        "mode": mode,
        "timeZone": "Asia/Seoul",
        "from": "2026-12-07",  # Monday
        "to": "2027-01-03",
        "days": {
            "2026-12-07": ["10:00", "10:30", "14:00"],
            "2026-12-08": [],  # full / unavailable
            "2026-12-09": ["11:00", "11:30", "15:00", "15:30", "16:00", "16:30", "17:00"],
            "2026-12-10": ["13:00", "13:30"],
            "2026-12-14": ["09:30", "10:00"],  # next Monday
        },
    }


def test_booking_api_config_defaults_and_env_override(monkeypatch, tmp_path: Path):
    cfg_default = BookingApiConfig()
    assert cfg_default.enabled is False
    assert cfg_default.base_url == "https://example.com"
    assert cfg_default.timeout_sec == 3.0
    assert cfg_default.cache_ttl_sec == 60.0

    monkeypatch.setenv("BOOKING_API_BASE_URL", "http://127.0.0.1:8080/")
    cfg_loaded = load_config(Path("config.example.yaml"), load_env=False)
    assert cfg_loaded.booking_api.base_url == "http://127.0.0.1:8080"


async def test_booking_client_get_availability_cache_ttl_and_no_pii():
    requests_seen: list[tuple[str, str, dict[str, str]]] = []
    now_clock = [100.0]

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(
            (
                request.method,
                str(request.url),
                {k.lower(): v for k, v in request.headers.items()},
            )
        )
        mode = request.url.params.get("mode", "phone")
        return httpx.Response(200, json=_sample_availability_payload(mode=mode))

    client = BookingClient(
        BookingApiConfig(enabled=True, base_url="http://127.0.0.1:8080", timeout_sec=3.0, cache_ttl_sec=60.0),
        transport=httpx.MockTransport(handler),
        clock=lambda: now_clock[0],
    )
    try:
        data1 = await client.get_availability("phone")
        assert data1["mode"] == "phone"
        assert "2026-12-07" in data1["days"]
        assert len(requests_seen) == 1
        method, full_url, hdrs = requests_seen[0]
        assert method == "GET"
        assert full_url == "http://127.0.0.1:8080/api/consultation/availability?mode=phone"
        assert hdrs.get("accept") == "application/json"

        # Cache hit within 60s TTL
        now_clock[0] = 130.0
        data2 = await client.get_availability("phone")
        assert data2 is data1
        assert len(requests_seen) == 1

        # Distinct mode uses separate cache key
        visit_data = await client.get_availability("visit")
        assert visit_data["mode"] == "visit"
        assert len(requests_seen) == 2

        # Cache expires after TTL
        now_clock[0] = 165.0
        await client.get_availability("phone")
        assert len(requests_seen) == 3
    finally:
        await client.aclose()


async def test_booking_client_validation_and_error_handling():
    def failing_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "unavailable"})

    client = BookingClient(
        BookingApiConfig(enabled=True, base_url="https://example.com"),
        transport=httpx.MockTransport(failing_handler),
    )
    try:
        with pytest.raises(ValueError):
            await client.get_availability("email")  # type: ignore[arg-type]

        with pytest.raises(httpx.HTTPStatusError):
            await client.get_availability("phone")
    finally:
        await client.aclose()

    disabled_client = BookingClient(BookingApiConfig(enabled=False))
    try:
        with pytest.raises(RuntimeError, match="booking_api_disabled"):
            await disabled_client.get_availability("visit")
    finally:
        await disabled_client.aclose()


def test_format_availability_summary_korean_date_hints_and_empty_fallbacks():
    now_kst = datetime(2026, 12, 7, 10, 0, tzinfo=KST)  # Monday
    phone_data = _sample_availability_payload("phone")
    visit_data = _sample_availability_payload("visit")

    # 1. Default summary (no hint) shows up to max_days non-empty dates
    default_summary = format_availability_summary(phone_data, "phone", max_days=2, now=now_kst)
    assert default_summary.startswith("오늘 12월 7일(월) 기준 전화 상담 예약 가능 시간:")
    assert "12월 7일(월)" in default_summary
    assert "12월 9일(수)" in default_summary
    assert "12월 8일(화)" not in default_summary
    assert "12월 10일(목)" not in default_summary

    # 2. 오늘 -> 12/07 slots
    today_summary = format_availability_summary(phone_data, "phone", date_hint="오늘 가능할까요?", now=now_kst)
    assert "오늘 12월 7일(월) 기준 전화 상담 12월 7일(월) 가능 시간: 10:00, 10:30, 14:00" == today_summary

    # 3. 내일 -> 12/08 has no slots -> explains empty + suggests nearest alternatives
    tomorrow_summary = format_availability_summary(visit_data, "visit", date_hint="내일 방문 가능한가요", now=now_kst)
    assert tomorrow_summary.startswith("오늘 12월 7일(월) 기준 ")
    assert "방문 상담 12월 8일(화)에는 예약 가능한 빈 시간이 없습니다." in tomorrow_summary
    assert "가까운 가능 시간:" in tomorrow_summary
    assert "12월 9일(수)" in tomorrow_summary

    # 4. 모레 -> 12/09 has 7 slots -> compacted format
    day_after_summary = format_availability_summary(visit_data, "visit", date_hint="모레", now=now_kst)
    assert "오늘 12월 7일(월) 기준 방문 상담 12월 9일(수) 가능 시간: 11:00~17:00 사이 7건" in day_after_summary

    # 5. Weekday ("목요일" -> 12/10, "다음 주 월요일" -> 12/14)
    thu_summary = format_availability_summary(phone_data, "phone", date_hint="이번 주 목요일", now=now_kst)
    assert "12월 10일(목) 가능 시간: 13:00, 13:30" in thu_summary

    next_mon_summary = format_availability_summary(phone_data, "phone", date_hint="다음 주 월요일", now=now_kst)
    assert "12월 14일(월) 가능 시간: 09:30, 10:00" in next_mon_summary

    # 6. M월 D일 & YYYY-MM-DD
    md_summary = format_availability_summary(phone_data, "phone", date_hint="12월 10일", now=now_kst)
    assert "12월 10일(목) 가능 시간: 13:00, 13:30" in md_summary

    iso_summary = format_availability_summary(phone_data, "phone", date_hint="2026-12-09", now=now_kst)
    assert "12월 9일(수) 가능 시간:" in iso_summary

    # 7. Outside range
    far_summary = format_availability_summary(phone_data, "phone", date_hint="2027-02-15", now=now_kst)
    assert "온라인 예약 가능 기간 밖" in far_summary
    assert "가까운 가능 시간:" in far_summary

    # 8. Completely empty schedule fallback
    empty_data = {
        "mode": "visit",
        "timeZone": "Asia/Seoul",
        "from": "2026-12-07",
        "to": "2027-01-03",
        "days": {"2026-12-07": [], "2026-12-08": []},
    }
    empty_summary = format_availability_summary(empty_data, "visit", now=now_kst)
    assert empty_summary.startswith("오늘 12월 7일(월) 기준 ")
    assert "방문 상담 예약 가능한 빈 시간이 없습니다" in empty_summary
    assert "https://example.com/booking" in empty_summary


def test_format_availability_summary_uses_kst_today_when_api_from_is_tomorrow(monkeypatch):
    sat_kst = datetime(2026, 12, 5, 19, 45, tzinfo=KST)  # Saturday
    api_payload = {
        "mode": "visit",
        "timeZone": "Asia/Seoul",
        "from": "2026-12-06",  # API window starts tomorrow (Sunday)
        "to": "2027-01-02",
        "days": {
            "2026-12-06": [],
            "2026-12-07": ["10:00", "10:30", "14:00"],
        },
    }

    monkeypatch.setattr(bc_mod, "_now_in_tz", lambda tz: datetime(2026, 12, 5, 19, 45, tzinfo=tz))

    for summary in (
        format_availability_summary(api_payload, "visit", date_hint="내일", now=sat_kst),
        format_availability_summary(api_payload, "visit", date_hint="내일"),
    ):
        assert summary.startswith("오늘 12월 5일(토) 기준 ")
        assert "방문 상담 12월 6일(일)에는 예약 가능한 빈 시간이 없습니다." in summary
        assert "가까운 가능 시간: 12월 7일(월) 10:00, 10:30, 14:00" in summary
        assert summary.index("12월 6일(일)") < summary.index("12월 7일(월)")
