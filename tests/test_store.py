from pathlib import Path

from flip4_call_agent.store import CallRecord, CallStore, TranscriptTurn


async def test_call_store_crud_and_transcript_ordering(tmp_path: Path):
    db_path = tmp_path / "calls.db"
    store = CallStore(db_path)
    await store.initialize()
    try:
        await store.create_call(
            CallRecord(
                call_id="call-001",
                direction="inbound",
                remote_number="01012345678",
                contact_name="홍길동",
                purpose="부재중 응대",
                status="active",
                started_at="2026-12-04T01:00:00+00:00",
                room_name="call-call-001",
            )
        )
        await store.create_call(
            CallRecord(
                call_id="call-002",
                direction="outbound",
                remote_number="01099998888",
                purpose="예약 확인",
                status="completed",
                started_at="2026-12-04T02:00:00+00:00",
                summary="오후 3시 예약 확정",
                room_name="call-call-002",
            )
        )

        await store.append_turn(TranscriptTurn(call_id="call-001", speaker="agent", text="안녕하세요 AI 비서입니다."))
        await store.append_turn(TranscriptTurn(call_id="call-001", speaker="caller", text="회의 자료 확인 부탁합니다."))
        await store.update_call(
            "call-001",
            status="completed",
            duration_sec=18.5,
            summary="홍길동님 회의 자료 확인 요청",
            followup_action="회신 필요",
        )

        recent = await store.list_recent_calls(limit=10)
        assert [c.call_id for c in recent] == ["call-002", "call-001"]

        detail = await store.get_call_detail("call-001")
        assert detail is not None
        assert detail.status == "completed"
        assert detail.duration_sec == 18.5
        assert detail.summary == "홍길동님 회의 자료 확인 요청"
        assert [t.speaker for t in detail.turns] == ["agent", "caller"]
        assert detail.turns[1].text == "회의 자료 확인 부탁합니다."

        cnt_all = await store.count_outbound_calls_since("2026-12-04T00:00:00+00:00")
        assert cnt_all == 1
        cnt_after = await store.count_outbound_calls_since("2026-12-04T03:00:00+00:00")
        assert cnt_after == 0
    finally:
        await store.close()
