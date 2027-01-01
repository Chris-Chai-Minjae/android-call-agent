import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

from call_agent.store import CallRecord, CallStore


async def test_legacy_calls_table_migrates_new_transport_columns(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE calls (
            call_id TEXT PRIMARY KEY,
            direction TEXT NOT NULL,
            remote_number TEXT NOT NULL,
            contact_name TEXT NOT NULL DEFAULT '',
            purpose TEXT NOT NULL DEFAULT '',
            context TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            policy_reason TEXT NOT NULL DEFAULT '',
            started_at TEXT NOT NULL,
            ended_at TEXT,
            duration_sec REAL,
            summary TEXT NOT NULL DEFAULT '',
            followup_action TEXT NOT NULL DEFAULT '',
            room_name TEXT NOT NULL DEFAULT ''
        );
        INSERT INTO calls (call_id, direction, remote_number, status, started_at)
        VALUES ('legacy-1', 'outbound', '01000000000', 'completed', '2026-01-01T00:00:00+00:00');
        """
    )
    conn.commit()
    conn.close()

    store = CallStore(db_path)
    await store.initialize()
    try:
        rec = await store.get_call("legacy-1")
        assert rec is not None
        assert rec.transport == "android"
        assert rec.language == ""
        assert rec.target_name == ""
        assert rec.result_status == ""
        assert rec.evidence_quote is None
        assert rec.ivr_path == []
        assert rec.sip_status is None
        assert rec.etiquette_verified is None
        assert rec.remote_hangup is False
    finally:
        await store.close()

    # Migration is idempotent on re-open
    async with aiosqlite.connect(str(db_path)) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("PRAGMA table_info(calls)")
        cols = {row["name"] for row in await cur.fetchall()}
    assert {
        "transport",
        "language",
        "target_name",
        "result_status",
        "evidence_quote",
        "ivr_path_json",
        "sip_status",
        "etiquette_verified",
        "remote_hangup",
    } <= cols

    store2 = CallStore(db_path)
    await store2.initialize()
    try:
        rec2 = await store2.get_call("legacy-1")
        assert rec2 is not None and rec2.status == "completed"
    finally:
        await store2.close()


async def test_call_record_roundtrips_transport_and_result_fields(tmp_path: Path):
    store = CallStore(tmp_path / "transport.db")
    await store.initialize()
    try:
        record = CallRecord(
            call_id="sip-1",
            direction="outbound",
            remote_number="+12125550100",
            contact_name="Example Store",
            purpose="stock check",
            context="widget",
            status="dialing",
            policy_reason="outbound_requested",
            room_name="call-sip-1",
            transport="sip",
            language="en-US",
            target_name="Example Store",
        )
        await store.create_call(record)

        await store.update_call(
            "sip-1",
            status="completed",
            ended_at="2026-01-01T00:05:00+00:00",
            duration_sec=42.5,
            summary="confirmed",
            result_status="confirmed",
            evidence_quote="Yes, we have it in stock.",
            ivr_path=[
                {"prompt": "Press 1 for inventory", "digit_sent": "1", "reason": "matched", "timestamp_ms": 1000, "attempt": 1},
                {"prompt": "Press 2 for floor stock", "digit_sent": "2", "reason": "matched", "timestamp_ms": 2500, "attempt": 1},
            ],
            sip_status=200,
            etiquette_verified=True,
            remote_hangup=True,
        )

        detail = await store.get_call_detail("sip-1")
        assert detail is not None
        assert detail.transport == "sip"
        assert detail.language == "en-US"
        assert detail.target_name == "Example Store"
        assert detail.result_status == "confirmed"
        assert detail.evidence_quote == "Yes, we have it in stock."
        assert [s["digit_sent"] for s in detail.ivr_path] == ["1", "2"]
        assert detail.sip_status == 200
        assert detail.etiquette_verified is True
        assert detail.remote_hangup is True
        assert detail.duration_sec == 42.5

        result = await store.get_call_result("sip-1")
        assert result is not None
        assert result["call_id"] == "sip-1"
        assert result["target_number"] == "+12125550100"
        assert result["target_name"] == "Example Store"
        assert result["transport"] == "sip"
        assert result["language"] == "en-US"
        assert result["result_status"] == "confirmed"
        assert result["evidence_quote"] == "Yes, we have it in stock."
        assert len(result["ivr_path"]) == 2
        assert result["sip_status"] == 200
        assert result["etiquette_verified"] is True
        assert result["remote_hangup"] is True

        missing = await store.get_call_result("missing-id")
        assert missing is None
    finally:
        await store.close()


async def test_call_record_defaults_for_android_archive(tmp_path: Path):
    store = CallStore(tmp_path / "android.db")
    await store.initialize()
    try:
        await store.create_call(
            CallRecord(
                call_id="android-1",
                direction="outbound",
                remote_number="01000000000",
                status="active",
                started_at="2026-01-01T00:00:00+00:00",
            )
        )
        rec = await store.get_call("android-1")
        assert rec is not None
        assert rec.transport == "android"
        assert rec.result_status == ""
        assert rec.evidence_quote is None
        assert rec.ivr_path == []
        assert rec.etiquette_verified is None
        assert rec.remote_hangup is False
        result = await store.get_call_result("android-1")
        assert result is not None
        # Without an extractor status, result_status falls back to status
        assert result["result_status"] == "active"
    finally:
        await store.close()


async def test_create_call_conflict_updates_transport_metadata(tmp_path: Path):
    store = CallStore(tmp_path / "conflict.db")
    await store.initialize()
    try:
        await store.create_call(
            CallRecord(
                call_id="call-x",
                direction="outbound",
                remote_number="01000000000",
                status="dialing",
                started_at="2026-01-01T00:00:00+00:00",
            )
        )
        await store.create_call(
            CallRecord(
                call_id="call-x",
                direction="outbound",
                remote_number="+12125550100",
                status="active",
                started_at="2026-01-01T00:00:00+00:00",
                transport="sip",
                language="en-US",
                target_name="Example Store",
            )
        )
        rec = await store.get_call("call-x")
        assert rec is not None
        assert rec.status == "active"
        assert rec.transport == "sip"
        assert rec.language == "en-US"
        assert rec.target_name == "Example Store"
    finally:
        await store.close()


async def test_count_outbound_calls_since_filters_by_transport(tmp_path: Path):
    store = CallStore(tmp_path / "counts.db")
    await store.initialize()
    try:
        now = datetime.now(timezone.utc).isoformat()
        for idx in range(2):
            await store.create_call(
                CallRecord(
                    call_id=f"sip-{idx}",
                    direction="outbound",
                    remote_number="+12125550100",
                    status="completed",
                    started_at=now,
                    transport="sip",
                )
            )
        for idx in range(3):
            await store.create_call(
                CallRecord(
                    call_id=f"android-{idx}",
                    direction="outbound",
                    remote_number="01000000000",
                    status="completed",
                    started_at=now,
                    transport="android",
                )
            )
        assert await store.count_outbound_calls_since(now) == 5
        assert await store.count_outbound_calls_since(now, transport="sip") == 2
        assert await store.count_outbound_calls_since(now, transport="android") == 3
    finally:
        await store.close()
