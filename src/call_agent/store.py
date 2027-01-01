from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import aiosqlite
from pydantic import BaseModel, Field

from .config import normalize_phone_number

CallDirectionStr = Literal["inbound", "outbound"]
SmsDirectionStr = Literal["inbound", "outbound"]
WebhookStatus = Literal["pending", "sent", "failed", "skipped"]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _coerce_since_iso(since: str | datetime) -> str:
    if isinstance(since, datetime):
        dt = since if since.tzinfo is not None else since.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    return since


class TranscriptTurn(BaseModel):
    id: int | None = None
    call_id: str
    speaker: Literal["caller", "agent", "system"]
    text: str
    created_at: str = Field(default_factory=utc_now_iso)


class CallRecord(BaseModel):
    call_id: str
    direction: CallDirectionStr
    remote_number: str
    contact_name: str = ""
    purpose: str = ""
    context: str = ""
    status: str = "initiated"
    policy_reason: str = ""
    started_at: str = Field(default_factory=utc_now_iso)
    ended_at: str | None = None
    duration_sec: float | None = None
    summary: str = ""
    followup_action: str = ""
    intake_fields: dict[str, Any] = Field(default_factory=dict)
    follow_up_needed: bool = False
    webhook_status: WebhookStatus = "pending"
    webhook_sent_at: str | None = None
    room_name: str = ""
    transport: str = "android"
    language: str = ""
    target_name: str = ""
    result_status: str = ""
    evidence_quote: str | None = None
    ivr_path: list[dict[str, Any]] = Field(default_factory=list)
    sip_status: int | None = None
    etiquette_verified: bool | None = None
    remote_hangup: bool = False
    turns: list[TranscriptTurn] = Field(default_factory=list)


class SmsRecord(BaseModel):
    id: int | None = None
    bridge_sms_id: int | None = None
    direction: SmsDirectionStr
    remote_number: str
    contact_name: str = ""
    body: str
    status: str = "received"
    policy_reason: str = ""
    related_call_id: str | None = None
    reply_to_sms_id: int | None = None
    created_at: str = Field(default_factory=utc_now_iso)


class CallStore:
    """Async SQLite ledger for call metadata, summaries, webhook status, and transcript turns."""

    def __init__(self, db_path: str | Path = "data/calls.db") -> None:
        self.db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        async with self._lock:
            if self._conn is not None:
                return
            if str(self.db_path) != ":memory:":
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = await aiosqlite.connect(str(self.db_path))
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA journal_mode=WAL;")
            await conn.execute("PRAGMA foreign_keys=ON;")
            await conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS calls (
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
                    intake_fields_json TEXT NOT NULL DEFAULT '{}',
                    follow_up_needed INTEGER NOT NULL DEFAULT 0,
                    webhook_status TEXT NOT NULL DEFAULT 'pending',
                    webhook_sent_at TEXT,
                    room_name TEXT NOT NULL DEFAULT '',
                    transport TEXT NOT NULL DEFAULT 'android',
                    language TEXT NOT NULL DEFAULT '',
                    target_name TEXT NOT NULL DEFAULT '',
                    result_status TEXT NOT NULL DEFAULT '',
                    evidence_quote TEXT,
                    ivr_path_json TEXT NOT NULL DEFAULT '[]',
                    sip_status INTEGER,
                    etiquette_verified INTEGER,
                    remote_hangup INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS transcript_turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    call_id TEXT NOT NULL,
                    speaker TEXT NOT NULL,
                    text TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (call_id) REFERENCES calls(call_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS sms_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bridge_sms_id INTEGER UNIQUE,
                    direction TEXT NOT NULL,
                    remote_number TEXT NOT NULL,
                    contact_name TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL,
                    status TEXT NOT NULL,
                    policy_reason TEXT NOT NULL DEFAULT '',
                    related_call_id TEXT,
                    reply_to_sms_id INTEGER,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_calls_started_at ON calls(started_at DESC);
                CREATE INDEX IF NOT EXISTS idx_turns_call_id ON transcript_turns(call_id, id);
                CREATE INDEX IF NOT EXISTS idx_sms_created_at ON sms_messages(created_at DESC, id DESC);
                CREATE INDEX IF NOT EXISTS idx_sms_remote_number ON sms_messages(remote_number, id DESC);
                CREATE INDEX IF NOT EXISTS idx_sms_direction_created ON sms_messages(direction, created_at);
                """
            )
            await self._ensure_columns(conn)
            await conn.commit()
            self._conn = conn

    @staticmethod
    async def _ensure_columns(conn: aiosqlite.Connection) -> None:
        cur = await conn.execute("PRAGMA table_info(calls)")
        rows = await cur.fetchall()
        existing = {row["name"] for row in rows}
        migrations = [
            ("intake_fields_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("follow_up_needed", "INTEGER NOT NULL DEFAULT 0"),
            ("webhook_status", "TEXT NOT NULL DEFAULT 'pending'"),
            ("webhook_sent_at", "TEXT"),
            ("transport", "TEXT NOT NULL DEFAULT 'android'"),
            ("language", "TEXT NOT NULL DEFAULT ''"),
            ("target_name", "TEXT NOT NULL DEFAULT ''"),
            ("result_status", "TEXT NOT NULL DEFAULT ''"),
            ("evidence_quote", "TEXT"),
            ("ivr_path_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("sip_status", "INTEGER"),
            ("etiquette_verified", "INTEGER"),
            ("remote_hangup", "INTEGER NOT NULL DEFAULT 0"),
        ]
        for col, col_def in migrations:
            if col not in existing:
                await conn.execute(f"ALTER TABLE calls ADD COLUMN {col} {col_def}")

    async def close(self) -> None:
        async with self._lock:
            if self._conn is not None:
                await self._conn.close()
                self._conn = None

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("CallStore.initialize() must be awaited before use")
        return self._conn

    async def create_call(self, record: CallRecord) -> CallRecord:
        await self.initialize()
        async with self._lock:
            conn = self._require_conn()
            await conn.execute(
                """
                INSERT INTO calls (
                    call_id, direction, remote_number, contact_name, purpose, context,
                    status, policy_reason, started_at, ended_at, duration_sec,
                    summary, followup_action, intake_fields_json, follow_up_needed,
                    webhook_status, webhook_sent_at, room_name,
                    transport, language, target_name, result_status, evidence_quote,
                    ivr_path_json, sip_status, etiquette_verified, remote_hangup
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(call_id) DO UPDATE SET
                    status=excluded.status,
                    room_name=excluded.room_name,
                    policy_reason=excluded.policy_reason,
                    transport=excluded.transport,
                    language=excluded.language,
                    target_name=excluded.target_name
                """,
                (
                    record.call_id,
                    record.direction,
                    record.remote_number,
                    record.contact_name,
                    record.purpose,
                    record.context,
                    record.status,
                    record.policy_reason,
                    record.started_at,
                    record.ended_at,
                    record.duration_sec,
                    record.summary,
                    record.followup_action,
                    json.dumps(record.intake_fields, ensure_ascii=False),
                    1 if record.follow_up_needed else 0,
                    record.webhook_status,
                    record.webhook_sent_at,
                    record.room_name,
                    record.transport,
                    record.language,
                    record.target_name,
                    record.result_status,
                    record.evidence_quote,
                    json.dumps(record.ivr_path, ensure_ascii=False),
                    record.sip_status,
                    None if record.etiquette_verified is None else (1 if record.etiquette_verified else 0),
                    1 if record.remote_hangup else 0,
                ),
            )
            await conn.commit()
        return record

    async def update_call(
        self,
        call_id: str,
        *,
        status: str | None = None,
        ended_at: str | None = None,
        duration_sec: float | None = None,
        summary: str | None = None,
        followup_action: str | None = None,
        intake_fields: dict[str, Any] | None = None,
        follow_up_needed: bool | None = None,
        webhook_status: WebhookStatus | None = None,
        webhook_sent_at: str | None = None,
        room_name: str | None = None,
        contact_name: str | None = None,
        transport: str | None = None,
        language: str | None = None,
        target_name: str | None = None,
        result_status: str | None = None,
        evidence_quote: str | None = None,
        ivr_path: list[dict[str, Any]] | None = None,
        sip_status: int | None = None,
        etiquette_verified: bool | None = None,
        remote_hangup: bool | None = None,
    ) -> None:
        await self.initialize()
        fields: list[str] = []
        values: list[object] = []
        updates: dict[str, object | None] = {
            "status": status,
            "ended_at": ended_at,
            "duration_sec": duration_sec,
            "summary": summary,
            "followup_action": followup_action,
            "intake_fields_json": json.dumps(intake_fields, ensure_ascii=False)
            if intake_fields is not None
            else None,
            "follow_up_needed": (1 if follow_up_needed else 0) if follow_up_needed is not None else None,
            "webhook_status": webhook_status,
            "webhook_sent_at": webhook_sent_at,
            "room_name": room_name,
            "contact_name": contact_name,
            "transport": transport,
            "language": language,
            "target_name": target_name,
            "result_status": result_status,
            "evidence_quote": evidence_quote if evidence_quote is not None else None,
            "ivr_path_json": json.dumps(ivr_path, ensure_ascii=False) if ivr_path is not None else None,
            "sip_status": sip_status,
            "etiquette_verified": (1 if etiquette_verified else 0)
            if etiquette_verified is not None
            else None,
            "remote_hangup": (1 if remote_hangup else 0) if remote_hangup is not None else None,
        }
        for col, val in updates.items():
            if val is not None:
                fields.append(f"{col} = ?")
                values.append(val)
        if not fields:
            return
        values.append(call_id)
        sql = f"UPDATE calls SET {', '.join(fields)} WHERE call_id = ?"
        async with self._lock:
            conn = self._require_conn()
            await conn.execute(sql, values)
            await conn.commit()

    async def update_webhook_status(
        self,
        call_id: str,
        status: WebhookStatus,
        *,
        sent_at: str | None = None,
    ) -> None:
        await self.initialize()
        async with self._lock:
            conn = self._require_conn()
            await conn.execute(
                "UPDATE calls SET webhook_status = ?, webhook_sent_at = ? WHERE call_id = ?",
                (status, sent_at, call_id),
            )
            await conn.commit()

    async def append_turn(self, turn: TranscriptTurn) -> TranscriptTurn:
        await self.initialize()
        async with self._lock:
            conn = self._require_conn()
            cur = await conn.execute(
                """
                INSERT INTO transcript_turns (call_id, speaker, text, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (turn.call_id, turn.speaker, turn.text, turn.created_at),
            )
            await conn.commit()
            return turn.model_copy(update={"id": cur.lastrowid})

    async def get_call(self, call_id: str) -> CallRecord | None:
        await self.initialize()
        async with self._lock:
            conn = self._require_conn()
            cur = await conn.execute("SELECT * FROM calls WHERE call_id = ?", (call_id,))
            row = await cur.fetchone()
        if row is None:
            return None
        return self._row_to_call(row)

    async def get_turns(self, call_id: str) -> list[TranscriptTurn]:
        await self.initialize()
        async with self._lock:
            conn = self._require_conn()
            cur = await conn.execute(
                "SELECT id, call_id, speaker, text, created_at FROM transcript_turns WHERE call_id = ? ORDER BY id ASC",
                (call_id,),
            )
            rows = await cur.fetchall()
        return [
            TranscriptTurn(
                id=row["id"],
                call_id=row["call_id"],
                speaker=row["speaker"],
                text=row["text"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    async def get_call_detail(self, call_id: str) -> CallRecord | None:
        record = await self.get_call(call_id)
        if record is None:
            return None
        turns = await self.get_turns(call_id)
        return record.model_copy(update={"turns": turns})

    async def list_recent_calls(self, limit: int = 10) -> list[CallRecord]:
        await self.initialize()
        safe_limit = max(1, min(int(limit), 200))
        async with self._lock:
            conn = self._require_conn()
            cur = await conn.execute(
                "SELECT * FROM calls ORDER BY started_at DESC LIMIT ?",
                (safe_limit,),
            )
            rows = await cur.fetchall()
        return [self._row_to_call(r) for r in rows]

    async def count_outbound_calls_since(
        self,
        since: str | datetime,
        *,
        transport: str | None = None,
    ) -> int:
        await self.initialize()
        cutoff = _coerce_since_iso(since)
        async with self._lock:
            conn = self._require_conn()
            if transport:
                cur = await conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM calls
                    WHERE direction = 'outbound' AND started_at >= ? AND transport = ?
                    """,
                    (cutoff, transport),
                )
            else:
                cur = await conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM calls
                    WHERE direction = 'outbound' AND started_at >= ?
                    """,
                    (cutoff,),
                )
            row = await cur.fetchone()
        return int(row["cnt"]) if row is not None else 0

    async def get_call_result(self, call_id: str) -> dict[str, Any] | None:
        """Return structured call result fields (SIP result, evidence, IVR path, etiquette)."""
        record = await self.get_call(call_id)
        if record is None:
            return None
        return {
            "call_id": record.call_id,
            "direction": record.direction,
            "target_number": record.remote_number,
            "target_name": record.target_name,
            "transport": record.transport,
            "language": record.language,
            "status": record.status,
            "result_status": record.result_status or record.status,
            "evidence_quote": record.evidence_quote,
            "ivr_path": record.ivr_path,
            "sip_status": record.sip_status,
            "etiquette_verified": record.etiquette_verified,
            "remote_hangup": record.remote_hangup,
            "summary": record.summary,
            "followup_action": record.followup_action,
            "follow_up_needed": record.follow_up_needed,
            "duration_sec": record.duration_sec,
            "started_at": record.started_at,
            "ended_at": record.ended_at,
            "room_name": record.room_name,
        }

    async def list_pending_webhook_calls(self, limit: int = 50) -> list[CallRecord]:
        """List calls whose admin webhook has not yet succeeded (`pending` or `failed`) for replay."""
        await self.initialize()
        safe_limit = max(1, min(int(limit), 200))
        async with self._lock:
            conn = self._require_conn()
            cur = await conn.execute(
                """
                SELECT * FROM calls
                WHERE webhook_status IN ('pending', 'failed')
                ORDER BY started_at ASC
                LIMIT ?
                """,
                (safe_limit,),
            )
            rows = await cur.fetchall()
        return [self._row_to_call(r) for r in rows]

    @staticmethod
    def _row_to_call(row: aiosqlite.Row) -> CallRecord:
        raw_intake = row["intake_fields_json"] if "intake_fields_json" in row.keys() else "{}"
        try:
            parsed_intake = json.loads(raw_intake or "{}")
            if not isinstance(parsed_intake, dict):
                parsed_intake = {}
        except Exception:
            parsed_intake = {}

        follow_up = bool(row["follow_up_needed"]) if "follow_up_needed" in row.keys() else False
        wh_status = row["webhook_status"] if "webhook_status" in row.keys() else "pending"
        wh_sent_at = row["webhook_sent_at"] if "webhook_sent_at" in row.keys() else None
        keys = set(row.keys())
        raw_ivr = row["ivr_path_json"] if "ivr_path_json" in keys else "[]"
        try:
            parsed_ivr = json.loads(raw_ivr or "[]")
            if not isinstance(parsed_ivr, list):
                parsed_ivr = []
        except Exception:
            parsed_ivr = []
        raw_etiquette = row["etiquette_verified"] if "etiquette_verified" in keys else None
        etiquette_verified = None if raw_etiquette is None else bool(raw_etiquette)

        return CallRecord(
            call_id=row["call_id"],
            direction=row["direction"],
            remote_number=row["remote_number"],
            contact_name=row["contact_name"],
            purpose=row["purpose"],
            context=row["context"],
            status=row["status"],
            policy_reason=row["policy_reason"],
            started_at=row["started_at"],
            ended_at=row["ended_at"],
            duration_sec=row["duration_sec"],
            summary=row["summary"],
            followup_action=row["followup_action"],
            intake_fields=parsed_intake,
            follow_up_needed=follow_up,
            webhook_status=wh_status,
            webhook_sent_at=wh_sent_at,
            room_name=row["room_name"],
            transport=row["transport"] if "transport" in keys else "android",
            language=row["language"] if "language" in keys else "",
            target_name=row["target_name"] if "target_name" in keys else "",
            result_status=row["result_status"] if "result_status" in keys else "",
            evidence_quote=row["evidence_quote"] if "evidence_quote" in keys else None,
            ivr_path=parsed_ivr,
            sip_status=row["sip_status"] if "sip_status" in keys else None,
            etiquette_verified=etiquette_verified,
            remote_hangup=bool(row["remote_hangup"])
            if "remote_hangup" in keys and row["remote_hangup"] is not None
            else False,
        )

    async def record_sms(
        self,
        record: SmsRecord | None = None,
        *,
        bridge_sms_id: int | None = None,
        direction: SmsDirectionStr | None = None,
        remote_number: str | None = None,
        contact_name: str = "",
        body: str | None = None,
        status: str = "received",
        policy_reason: str = "",
        related_call_id: str | None = None,
        reply_to_sms_id: int | None = None,
        created_at: str | None = None,
    ) -> SmsRecord:
        if record is None:
            if direction is None or remote_number is None or body is None:
                raise ValueError("direction, remote_number, and body are required when record is omitted")
            record = SmsRecord(
                bridge_sms_id=bridge_sms_id,
                direction=direction,
                remote_number=remote_number,
                contact_name=contact_name,
                body=body,
                status=status,
                policy_reason=policy_reason,
                related_call_id=related_call_id,
                reply_to_sms_id=reply_to_sms_id,
                created_at=created_at or utc_now_iso(),
            )
        norm_number = normalize_phone_number(record.remote_number) or record.remote_number.strip()
        await self.initialize()
        async with self._lock:
            conn = self._require_conn()
            cur = await conn.execute(
                """
                INSERT INTO sms_messages (
                    bridge_sms_id, direction, remote_number, contact_name, body,
                    status, policy_reason, related_call_id, reply_to_sms_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.bridge_sms_id,
                    record.direction,
                    norm_number,
                    record.contact_name,
                    record.body,
                    record.status,
                    record.policy_reason,
                    record.related_call_id,
                    record.reply_to_sms_id,
                    record.created_at,
                ),
            )
            await conn.commit()
            return record.model_copy(update={"id": cur.lastrowid, "remote_number": norm_number})

    async def has_bridge_sms_id(self, bridge_sms_id: int) -> bool:
        await self.initialize()
        async with self._lock:
            conn = self._require_conn()
            cur = await conn.execute(
                "SELECT 1 FROM sms_messages WHERE bridge_sms_id = ? LIMIT 1",
                (bridge_sms_id,),
            )
            row = await cur.fetchone()
        return row is not None

    async def list_sms_messages(
        self,
        *,
        limit: int = 20,
        remote_number: str | None = None,
        direction: SmsDirectionStr | None = None,
    ) -> list[SmsRecord]:
        await self.initialize()
        safe_limit = max(1, min(int(limit), 200))
        clauses: list[str] = []
        params: list[object] = []
        if remote_number is not None and remote_number.strip():
            norm_number = normalize_phone_number(remote_number) or remote_number.strip()
            clauses.append("remote_number = ?")
            params.append(norm_number)
        if direction is not None:
            clauses.append("direction = ?")
            params.append(direction)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM sms_messages {where} ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(safe_limit)
        async with self._lock:
            conn = self._require_conn()
            cur = await conn.execute(sql, params)
            rows = await cur.fetchall()
        return [self._row_to_sms(r) for r in rows]

    async def list_sms_conversation(self, remote_number: str, limit: int = 10) -> list[SmsRecord]:
        await self.initialize()
        safe_limit = max(1, min(int(limit), 200))
        norm_number = normalize_phone_number(remote_number) or remote_number.strip()
        async with self._lock:
            conn = self._require_conn()
            cur = await conn.execute(
                """
                SELECT * FROM sms_messages
                WHERE remote_number = ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (norm_number, safe_limit),
            )
            rows = await cur.fetchall()
        return [self._row_to_sms(r) for r in reversed(rows)]

    async def count_outbound_sms_since(self, since_iso: str | datetime) -> int:
        await self.initialize()
        cutoff = _coerce_since_iso(since_iso)
        async with self._lock:
            conn = self._require_conn()
            cur = await conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM sms_messages
                WHERE direction = 'outbound' AND status = 'sent' AND created_at >= ?
                """,
                (cutoff,),
            )
            row = await cur.fetchone()
        return int(row["cnt"]) if row is not None else 0

    async def count_replies_to_sender_since(
        self,
        remote_number: str,
        since_iso: str | datetime,
    ) -> int:
        await self.initialize()
        norm_number = normalize_phone_number(remote_number) or remote_number.strip()
        cutoff = _coerce_since_iso(since_iso)
        async with self._lock:
            conn = self._require_conn()
            cur = await conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM sms_messages
                WHERE direction = 'outbound'
                  AND remote_number = ?
                  AND reply_to_sms_id IS NOT NULL
                  AND status = 'sent'
                  AND created_at >= ?
                """,
                (norm_number, cutoff),
            )
            row = await cur.fetchone()
        return int(row["cnt"]) if row is not None else 0

    @staticmethod
    def _row_to_sms(row: aiosqlite.Row) -> SmsRecord:
        return SmsRecord(
            id=row["id"],
            bridge_sms_id=row["bridge_sms_id"],
            direction=row["direction"],
            remote_number=row["remote_number"],
            contact_name=row["contact_name"],
            body=row["body"],
            status=row["status"],
            policy_reason=row["policy_reason"],
            related_call_id=row["related_call_id"],
            reply_to_sms_id=row["reply_to_sms_id"],
            created_at=row["created_at"],
        )
