import httpx

from flip4_call_agent.config import NotifierConfig
from flip4_call_agent.notifier import (
    AgentRelayNotifier,
    CallSummaryPayload,
    CompositeNotifier,
    LocalLogNotifier,
    Notifier,
    SlackNotifier,
    TelegramNotifier,
    build_notifier,
)


class _FailingNotifier(Notifier):
    async def notify(self, payload: CallSummaryPayload) -> bool:
        raise RuntimeError("boom")


async def test_notifiers_mock_http_and_composite():
    requests: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        requests.append((str(request.url), json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        cfg = NotifierConfig(
            local_log=True,
            telegram_enabled=True,
            telegram_bot_token="12345:FAKE_TOKEN",
            telegram_chat_id="987654",
            slack_enabled=True,
            slack_webhook_url="https://hooks.slack.test/services/T0/B0/XX",
            agent_relay_enabled=True,
            agent_relay_url="https://relay.test/notify",
            agent_relay_token="relay-tok",
        )
        notifier = build_notifier(cfg, http_client=client)
        payload = CallSummaryPayload(
            call_id="call-99",
            direction="inbound",
            remote_number="01012345678",
            contact_name="김철수",
            status="completed",
            duration_sec=12.3,
            summary="내일 오전 10시 미팅 확인",
            followup_action="캘린더 확인",
        )
        ok = await notifier.notify(payload)
        assert ok is True
        assert len(requests) == 3
        assert "api.telegram.org/bot12345:FAKE_TOKEN/sendMessage" in requests[0][0]
        assert requests[0][1]["chat_id"] == "987654"
        assert "hooks.slack.test" in requests[1][0]
        assert "김철수" in requests[1][1]["text"]
        assert requests[2][0] == "https://relay.test/notify"
        assert requests[2][1]["payload"]["call_id"] == "call-99"

    comp = CompositeNotifier([_FailingNotifier(), LocalLogNotifier()])
    assert await comp.notify(payload) is False
