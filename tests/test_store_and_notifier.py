import json
from pathlib import Path

import httpx

from flip4_call_agent.config import NotifierConfig
from flip4_call_agent.notifier import (
    CallSummaryPayload,
    IntakeFields,
    deliver_admin_webhook,
)
from flip4_call_agent.store import CallRecord, CallStore, TranscriptTurn

REQUIRED_ADMIN_WEBHOOK_KEYS = {
    "schema_version",
    "call_id",
    "direction",
    "caller_number",
    "contact_name",
    "started_at",
    "ended_at",
    "duration_sec",
    "status",
    "summary_ko",
    "intake_fields",
    "follow_up_needed",
    "transcript",
}


def _sample_payload(call_id: str) -> CallSummaryPayload:
    return CallSummaryPayload(
        call_id=call_id,
        direction="inbound",
        remote_number="01012345678",
        contact_name="",
        status="completed",
        started_at="2026-12-04T13:00:00+00:00",
        ended_at="2026-12-04T13:01:05+00:00",
        duration_sec=65.0,
        summary="수신 상담 접수: 내일 오후 2시 전화 상담 희망",
        followup_action="01012345678 상담 접수 확인 및 회신 필요",
        intake_fields=IntakeFields(
            caller_name="김민지",
            callback_number="01012345678",
            consultation_type="phone",
            preferred_time="내일 오후 2시",
            inquiry_category="상담·예약 문의",
        ),
        follow_up_needed=True,
        transcript=[
            TranscriptTurn(
                call_id=call_id,
                speaker="agent",
                text="안녕하세요, 샘플 상담센터 AI 상담 도우미입니다.",
                created_at="2026-12-04T13:00:01+00:00",
            ),
            TranscriptTurn(
                call_id=call_id,
                speaker="caller",
                text="내일 오후 2시에 전화 상담 부탁드립니다.",
                created_at="2026-12-04T13:00:15+00:00",
            ),
        ],
    )


async def test_admin_webhook_schema_bearer_and_sent_status(tmp_path: Path):
    db_path = tmp_path / "calls.db"
    store = CallStore(db_path)
    await store.initialize()
    try:
        call_id = "call-wh-sent"
        await store.create_call(
            CallRecord(
                call_id=call_id,
                direction="inbound",
                remote_number="01012345678",
                status="completed",
                started_at="2026-12-04T13:00:00+00:00",
            )
        )
        captured: list[tuple[str, dict, dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(
                (
                    str(request.url),
                    dict(request.headers),
                    json.loads(request.content.decode("utf-8")),
                )
            )
            return httpx.Response(200, json={"accepted": True})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            cfg = NotifierConfig(
                admin_webhook_enabled=True,
                admin_webhook_url="https://admin.example.com/api/call-summaries",
                admin_webhook_token="secret-admin-tok",
            )
            status = await deliver_admin_webhook(store, cfg, _sample_payload(call_id), http_client=client)

        assert status == "sent"
        assert len(captured) == 1
        url, headers, body = captured[0]
        assert url == "https://admin.example.com/api/call-summaries"
        assert headers.get("authorization") == "Bearer secret-admin-tok"
        assert headers.get("content-type") == "application/json"
        assert REQUIRED_ADMIN_WEBHOOK_KEYS == set(body.keys())
        assert body["schema_version"] == "1.0"
        assert body["contact_name"] is None
        assert body["follow_up_needed"] is True
        assert body["intake_fields"]["consultation_type"] == "phone"
        assert len(body["transcript"]) == 2

        stored = await store.get_call(call_id)
        assert stored is not None
        assert stored.webhook_status == "sent"
        assert stored.webhook_sent_at is not None
    finally:
        await store.close()


async def test_admin_webhook_failed_and_skipped_preserve_sqlite_ledger(tmp_path: Path):
    db_path = tmp_path / "calls.db"
    store = CallStore(db_path)
    await store.initialize()
    try:
        # 1. Failed webhook (HTTP 500) preserves SQLite call + turns and marks webhook_status="failed"
        await store.create_call(
            CallRecord(
                call_id="call-wh-fail",
                direction="inbound",
                remote_number="01022223333",
                status="completed",
                summary="상담 요약 보존 테스트",
                started_at="2026-12-04T13:10:00+00:00",
            )
        )
        await store.append_turn(
            TranscriptTurn(call_id="call-wh-fail", speaker="caller", text="상담 문의합니다.")
        )

        def fail_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"error": "server error"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as client:
            fail_cfg = NotifierConfig(
                admin_webhook_enabled=True,
                admin_webhook_url="https://admin.example.com/api/call-summaries",
                admin_webhook_token="secret-admin-tok",
            )
            fail_status = await deliver_admin_webhook(
                store,
                fail_cfg,
                _sample_payload("call-wh-fail"),
                http_client=client,
            )

        assert fail_status == "failed"
        failed_rec = await store.get_call_detail("call-wh-fail")
        assert failed_rec is not None
        assert failed_rec.summary == "상담 요약 보존 테스트"
        assert len(failed_rec.turns) == 1
        assert failed_rec.webhook_status == "failed"
        assert failed_rec.webhook_sent_at is None
        pending = await store.list_pending_webhook_calls()
        assert [c.call_id for c in pending] == ["call-wh-fail"]

        # 2. Unset ADMIN_WEBHOOK_URL marks webhook_status="skipped" while preserving SQLite record
        await store.create_call(
            CallRecord(
                call_id="call-wh-skip",
                direction="outbound",
                remote_number="01044445555",
                status="completed",
                summary="로컬 저장 전용",
                started_at="2026-12-04T13:20:00+00:00",
            )
        )
        skip_status = await deliver_admin_webhook(store, NotifierConfig(), _sample_payload("call-wh-skip"))
        assert skip_status == "skipped"
        skipped_rec = await store.get_call("call-wh-skip")
        assert skipped_rec is not None
        assert skipped_rec.webhook_status == "skipped"
        assert skipped_rec.webhook_sent_at is None
    finally:
        await store.close()
