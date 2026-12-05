from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from .config import NotifierConfig
from .store import CallStore, TranscriptTurn, WebhookStatus, utc_now_iso

logger = logging.getLogger(__name__)


class IntakeFields(BaseModel):
    caller_name: str | None = None
    callback_number: str | None = None
    consultation_type: str | None = None
    preferred_time: str | None = None
    inquiry_category: str | None = None


class AdminWebhookTranscriptEntry(BaseModel):
    speaker: str
    text: str
    created_at: str


class AdminWebhookPayload(BaseModel):
    """Fixed JSON contract (schema_version 1.0) for the external admin webhook."""

    schema_version: Literal["1.0"] = "1.0"
    call_id: str
    direction: Literal["inbound", "outbound"]
    caller_number: str
    contact_name: str | None = None
    started_at: str
    ended_at: str
    duration_sec: float | None = None
    status: str
    summary_ko: str
    intake_fields: IntakeFields = Field(default_factory=IntakeFields)
    follow_up_needed: bool = False
    transcript: list[AdminWebhookTranscriptEntry] = Field(default_factory=list)


class CallSummaryPayload(BaseModel):
    call_id: str
    direction: str
    remote_number: str
    contact_name: str = ""
    purpose: str = ""
    status: str = "completed"
    started_at: str = Field(default_factory=utc_now_iso)
    ended_at: str = Field(default_factory=utc_now_iso)
    duration_sec: float | None = None
    summary: str = ""
    followup_action: str = ""
    intake_fields: IntakeFields = Field(default_factory=IntakeFields)
    follow_up_needed: bool = False
    transcript: list[TranscriptTurn] = Field(default_factory=list)

    def to_admin_webhook_payload(self) -> AdminWebhookPayload:
        direction: Literal["inbound", "outbound"] = (
            "outbound" if self.direction == "outbound" else "inbound"
        )
        contact_name = self.contact_name.strip() if self.contact_name and self.contact_name.strip() else None
        return AdminWebhookPayload(
            schema_version="1.0",
            call_id=self.call_id,
            direction=direction,
            caller_number=self.remote_number,
            contact_name=contact_name,
            started_at=self.started_at,
            ended_at=self.ended_at,
            duration_sec=self.duration_sec,
            status=self.status,
            summary_ko=self.summary,
            intake_fields=self.intake_fields,
            follow_up_needed=self.follow_up_needed,
            transcript=[
                AdminWebhookTranscriptEntry(
                    speaker=turn.speaker,
                    text=turn.text,
                    created_at=turn.created_at,
                )
                for turn in self.transcript
            ],
        )


def format_korean_notification(payload: CallSummaryPayload) -> str:
    direction_label = "수신" if payload.direction == "inbound" else "발신"
    caller_label = payload.remote_number or "발신번호 미확인"
    if payload.contact_name:
        caller_label = f"{payload.contact_name} ({caller_label})"
    duration_label = f"{payload.duration_sec:.1f}초" if payload.duration_sec is not None else "미측정"
    lines = [
        f"[Android Call Agent 통화 요약] {direction_label} · {payload.status}",
        f"- 상대방: {caller_label}",
        f"- 통화ID: {payload.call_id} / 시간: {duration_label}",
    ]
    if payload.purpose:
        lines.append(f"- 목적: {payload.purpose}")
    if payload.summary:
        lines.append(f"- 요약: {payload.summary}")
    if payload.followup_action:
        lines.append(f"- 후속조치: {payload.followup_action}")
    return "\n".join(lines)


class Notifier(ABC):
    @abstractmethod
    async def notify(self, payload: CallSummaryPayload) -> bool:
        """Send call summary notification and return True on success."""


class LocalLogNotifier(Notifier):
    async def notify(self, payload: CallSummaryPayload) -> bool:
        logger.info("%s", format_korean_notification(payload))
        return True


class AdminWebhookNotifier(Notifier):
    """Primary external call summary webhook for the external admin backend (schema v1.0)."""

    def __init__(
        self,
        webhook_url: str,
        bearer_token: str = "",
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._webhook_url = webhook_url
        self._bearer_token = bearer_token
        self._client = client

    async def notify(self, payload: CallSummaryPayload) -> bool:
        if not self._webhook_url:
            return False
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._bearer_token:
            headers["Authorization"] = f"Bearer {self._bearer_token}"
        body: dict[str, Any] = payload.to_admin_webhook_payload().model_dump(mode="json")

        if self._client is not None:
            resp = await self._client.post(self._webhook_url, json=body, headers=headers, timeout=10.0)
            return 200 <= resp.status_code < 300
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(self._webhook_url, json=body, headers=headers)
            return 200 <= resp.status_code < 300


class TelegramNotifier(Notifier):
    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._bot_token = bot_token
        self._chat_id = chat_id
        self._client = client

    async def notify(self, payload: CallSummaryPayload) -> bool:
        if not self._bot_token or not self._chat_id:
            return False
        url = f"https://api.telegram.org/bot{self._bot_token}/sendMessage"
        body = {"chat_id": self._chat_id, "text": format_korean_notification(payload)}
        if self._client is not None:
            resp = await self._client.post(url, json=body, timeout=10.0)
            return 200 <= resp.status_code < 300
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json=body)
            return 200 <= resp.status_code < 300


class SlackNotifier(Notifier):
    def __init__(
        self,
        webhook_url: str,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._webhook_url = webhook_url
        self._client = client

    async def notify(self, payload: CallSummaryPayload) -> bool:
        if not self._webhook_url:
            return False
        body = {"text": format_korean_notification(payload)}
        if self._client is not None:
            resp = await self._client.post(self._webhook_url, json=body, timeout=10.0)
            return 200 <= resp.status_code < 300
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(self._webhook_url, json=body)
            return 200 <= resp.status_code < 300


class AgentRelayNotifier(Notifier):
    def __init__(
        self,
        relay_url: str,
        token: str = "",
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._relay_url = relay_url
        self._token = token
        self._client = client

    async def notify(self, payload: CallSummaryPayload) -> bool:
        if not self._relay_url:
            return False
        headers = {}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        body = {
            "event": "call_summary",
            "message": format_korean_notification(payload),
            "payload": payload.to_admin_webhook_payload().model_dump(mode="json"),
        }
        if self._client is not None:
            resp = await self._client.post(self._relay_url, json=body, headers=headers, timeout=10.0)
            return 200 <= resp.status_code < 300
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(self._relay_url, json=body, headers=headers)
            return 200 <= resp.status_code < 300


class CompositeNotifier(Notifier):
    def __init__(self, notifiers: list[Notifier]) -> None:
        self.notifiers = notifiers

    async def notify(self, payload: CallSummaryPayload) -> bool:
        all_ok = True
        for notifier in self.notifiers:
            try:
                ok = await notifier.notify(payload)
                if not ok:
                    all_ok = False
            except Exception as exc:
                logger.warning("Notifier %s failed: %s", type(notifier).__name__, exc)
                all_ok = False
        return all_ok


async def deliver_admin_webhook(
    store: CallStore,
    config: NotifierConfig,
    payload: CallSummaryPayload,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> WebhookStatus:
    """Deliver v1.0 admin webhook if configured and persist webhook_status in SQLite."""
    url = config.admin_webhook_url.strip()
    if not url:
        await store.update_webhook_status(payload.call_id, "skipped", sent_at=None)
        return "skipped"

    notifier = AdminWebhookNotifier(
        url,
        config.admin_webhook_token.strip(),
        client=http_client,
    )
    try:
        ok = await notifier.notify(payload)
    except Exception as exc:
        logger.warning("Admin webhook delivery failed for %s: %s", payload.call_id, exc)
        await store.update_webhook_status(payload.call_id, "failed", sent_at=None)
        return "failed"

    if ok:
        await store.update_webhook_status(payload.call_id, "sent", sent_at=utc_now_iso())
        return "sent"

    logger.warning("Admin webhook returned non-2xx for %s", payload.call_id)
    await store.update_webhook_status(payload.call_id, "failed", sent_at=None)
    return "failed"


def build_notifier(
    config: NotifierConfig,
    *,
    http_client: httpx.AsyncClient | None = None,
    include_admin_webhook: bool = True,
) -> CompositeNotifier:
    items: list[Notifier] = []
    if include_admin_webhook and config.admin_webhook_enabled and config.admin_webhook_url:
        items.append(
            AdminWebhookNotifier(
                config.admin_webhook_url,
                config.admin_webhook_token,
                client=http_client,
            )
        )
    if config.local_log:
        items.append(LocalLogNotifier())
    if config.telegram_enabled and config.telegram_bot_token and config.telegram_chat_id:
        items.append(TelegramNotifier(config.telegram_bot_token, config.telegram_chat_id, client=http_client))
    if config.slack_enabled and config.slack_webhook_url:
        items.append(SlackNotifier(config.slack_webhook_url, client=http_client))
    if config.agent_relay_enabled and config.agent_relay_url:
        items.append(AgentRelayNotifier(config.agent_relay_url, config.agent_relay_token, client=http_client))
    return CompositeNotifier(items)
