import asyncio
from pathlib import Path
from typing import Any

import pytest

from call_agent.config import (
    AppConfig,
    OutboundConfig,
    SipConfig,
    GatewayConfig,
    normalize_e164,
    resolve_language,
    route_transport,
    transcription_language_for,
)
from call_agent.livekit_gateway import CallGateway, LiveKitConnector, LiveKitSession, OutboundPolicyError
from call_agent.phone_client import MockPhoneTransport
from call_agent.store import CallStore


class _FakeSession(LiveKitSession):
    async def connect(self, *, on_uplink_pcm, on_end_call, on_flush_uplink, on_send_sms=None) -> None:
        return None

    async def send_downlink_pcm(self, pcm_mono_16k: bytes) -> None:
        return None

    async def close(self) -> None:
        return None


class _FakeConnector(LiveKitConnector):
    def __init__(self) -> None:
        self.sessions: list[_FakeSession] = []
        self.deleted_rooms: list[str] = []

    async def create_session(self, *, room_name: str, metadata: dict[str, Any], agent_name: str) -> LiveKitSession:
        sess = _FakeSession()
        self.sessions.append(sess)
        return sess

    async def delete_room(self, room_name: str) -> None:
        self.deleted_rooms.append(room_name)


class _OfflinePhone(MockPhoneTransport):
    async def health(self) -> dict[str, Any]:
        return {"status": "unreachable", "error": "bridge down"}


def _clear_sip_env(monkeypatch):
    for name in (
        "LIVEKIT_SIP_OUTBOUND_TRUNK_ID",
        "SIP_OUTBOUND_TRUNK_ID",
        "SIP_CALLER_NUMBER",
        "CALLER_NUMBER",
        "TWILIO_FROM_NUMBER",
    ):
        monkeypatch.delenv(name, raising=False)


def test_normalize_e164_domestic_and_international():
    assert normalize_e164("010-0000-0000") == "+821000000000"
    assert normalize_e164("02-0000-0000") == "+82200000000"
    assert normalize_e164("031-000-0000") == "+82310000000"
    assert normalize_e164("+82 10-0000-0000") == "+821000000000"
    assert normalize_e164("0082 10 0000 0000") == "+821000000000"
    assert normalize_e164("+1 212 555 0100") == "+12125550100"
    assert normalize_e164("+81 3 0000 0000") == "+81300000000"
    assert normalize_e164("011 81 3 0000 0000") == "+81300000000"
    assert normalize_e164("112") == "112"
    assert normalize_e164("") == ""


def test_route_transport_auto_and_override():
    assert route_transport("010-0000-0000") == ("android", "auto_kr_android")
    assert route_transport("02-0000-0000") == ("android", "auto_kr_android")
    assert route_transport("+82 10-0000-0000") == ("android", "auto_kr_android")
    assert route_transport("+1 212 555 0100") == ("sip", "auto_intl_sip")
    assert route_transport("+81 3 0000 0000") == ("sip", "auto_intl_sip")
    # Explicit overrides always win
    assert route_transport("010-0000-0000", requested="sip") == ("sip", "explicit_override")
    assert route_transport("+1 212 555 0100", requested="android") == ("android", "explicit_override")
    # Policy default applies in auto when explicitly set
    assert route_transport("+1 212 555 0100", default="android") == ("android", "policy_default")
    assert route_transport("010-0000-0000", default="sip") == ("sip", "policy_default")


def test_resolve_language_and_transcription_code():
    assert resolve_language(None, "+821000000000") == "ko-KR"
    assert resolve_language(None, "+81300000000") == "ja-JP"
    assert resolve_language(None, "+12125550100") == "en-US"
    assert resolve_language("ja", "+12125550100") == "ja-JP"
    assert resolve_language("en", "+81300000000") == "en-US"
    assert transcription_language_for("ko-KR") == "ko"
    assert transcription_language_for("ja-JP") == "ja"
    assert transcription_language_for("en-US") == "en"
    assert transcription_language_for("fr-FR") == "ko"
    assert transcription_language_for(None) == "ko"


async def test_gateway_dry_run_routes_kr_to_android_and_intl_to_sip(tmp_path: Path, monkeypatch):
    _clear_sip_env(monkeypatch)
    cfg = AppConfig(outbound=OutboundConfig(mode="all"), gateway=GatewayConfig(db_path=str(tmp_path / "routing.db")))
    phone = MockPhoneTransport()
    connector = _FakeConnector()
    gateway = CallGateway(cfg, phone, connector, CallStore(tmp_path / "routing.db"))

    kr = await gateway.initiate_outbound_call(
        phone_number="010-0000-0000",
        purpose="예약 확인",
        dry_run=True,
    )
    assert kr["transport"] == "android"
    assert kr["phone_number"] == "01000000000"
    assert kr["language"] == "ko-KR"
    assert "sip" not in kr

    us = await gateway.initiate_outbound_call(
        phone_number="+1 212 555 0100",
        purpose="stock check",
        target_name="Example Store",
        dry_run=True,
        whisper_instruction="ask about pickup",
    )
    assert us["dry_run"] is True
    assert us["transport"] == "sip"
    assert us["route_reason"] == "auto_intl_sip"
    assert us["phone_number"] == "+12125550100"
    assert us["language"] == "en-US"
    assert us["target_name"] == "Example Store"
    assert us["whisper_instruction"] == "ask about pickup"
    assert us["sip"]["sip_call_to"] == "+12125550100"
    assert us["sip"]["trunk_configured"] is False
    assert us["sip"]["caller_number_configured"] is False
    assert us["sip"]["wait_until_answered"] is True
    assert us["sip"]["safety_allowed"] is True
    assert us["country_hint"] == "US"
    assert phone.dialed_numbers == []
    assert connector.sessions == []

    jp = await gateway.initiate_outbound_call(
        phone_number="+81 3 0000 0000",
        purpose="在庫確認",
        dry_run=True,
    )
    assert jp["transport"] == "sip"
    assert jp["language"] == "ja-JP"
    assert jp["country_hint"] == "JP"
    await gateway.store.close()


async def test_gateway_explicit_override_and_sip_guard(tmp_path: Path, monkeypatch):
    _clear_sip_env(monkeypatch)
    cfg = AppConfig(outbound=OutboundConfig(mode="all"), gateway=GatewayConfig(db_path=str(tmp_path / "override.db")))
    phone = MockPhoneTransport()
    connector = _FakeConnector()
    gateway = CallGateway(cfg, phone, connector, CallStore(tmp_path / "override.db"))

    # Explicit android override on an international number (dry-run plan)
    res = await gateway.initiate_outbound_call(
        phone_number="+1 212 555 0100",
        purpose="test",
        dry_run=True,
        transport="android",
    )
    assert res["transport"] == "android"
    assert res["route_reason"] == "explicit_override"

    # Explicit sip override on a KR number is blocked by country allowlist (US/JP)
    with pytest.raises(OutboundPolicyError) as exc:
        await gateway.initiate_outbound_call(
            phone_number="010-0000-0000",
            purpose="test",
            dry_run=True,
            transport="sip",
        )
    assert exc.value.reason == "sip_country_not_allowed"
    assert exc.value.status_code == 403

    # JP toll-free 0120 is hard-blocked by pre-dial guard even in dry-run
    with pytest.raises(OutboundPolicyError) as exc2:
        await gateway.initiate_outbound_call(
            phone_number="+81 120 000 000",
            purpose="test",
            dry_run=True,
        )
    assert exc2.value.reason == "blocked_prefix:0120"
    assert exc2.value.status_code == 403

    # US premium 1-900 blocked
    with pytest.raises(OutboundPolicyError) as exc3:
        await gateway.initiate_outbound_call(
            phone_number="+1 900 555 0100",
            purpose="test",
            dry_run=True,
        )
    assert exc3.value.status_code == 403
    await gateway.store.close()


async def test_gateway_sip_not_configured_returns_409(tmp_path: Path, monkeypatch):
    _clear_sip_env(monkeypatch)
    cfg = AppConfig(
        outbound=OutboundConfig(mode="all"),
        gateway=GatewayConfig(db_path=str(tmp_path / "sipcfg.db")),
        sip=SipConfig(enabled=False, dry_run=False, allowlist=["+12125550100"]),
    )
    gateway = CallGateway(
        cfg,
        MockPhoneTransport(),
        _FakeConnector(),
        CallStore(tmp_path / "sipcfg.db"),
    )
    with pytest.raises(OutboundPolicyError) as exc:
        await gateway.initiate_outbound_call(
            phone_number="+1 212 555 0100",
            purpose="stock check",
            dry_run=False,
        )
    assert exc.value.reason == "sip_not_configured"
    assert exc.value.status_code == 409

    # Enabled but trunk env still missing -> still 409 sip_not_configured
    cfg2 = AppConfig(
        outbound=OutboundConfig(mode="all"),
        gateway=GatewayConfig(db_path=str(tmp_path / "sipcfg2.db")),
        sip=SipConfig(enabled=True, dry_run=False, allowlist=["+12125550100"]),
    )
    gateway2 = CallGateway(
        cfg2,
        MockPhoneTransport(),
        _FakeConnector(),
        CallStore(tmp_path / "sipcfg2.db"),
    )
    with pytest.raises(OutboundPolicyError) as exc2:
        await gateway2.initiate_outbound_call(
            phone_number="+1 212 555 0100",
            purpose="stock check",
            dry_run=False,
        )
    assert exc2.value.reason == "sip_not_configured"
    assert exc2.value.status_code == 409
    await gateway.store.close()
    await gateway2.store.close()


async def test_gateway_sip_dry_run_config_forces_plan_even_when_disabled(tmp_path: Path, monkeypatch):
    _clear_sip_env(monkeypatch)
    cfg = AppConfig(
        outbound=OutboundConfig(mode="all"),
        gateway=GatewayConfig(db_path=str(tmp_path / "sipdry.db")),
        sip=SipConfig(enabled=False, dry_run=True),
    )
    gateway = CallGateway(cfg, MockPhoneTransport(), _FakeConnector(), CallStore(tmp_path / "sipdry.db"))
    res = await gateway.initiate_outbound_call(
        phone_number="+1 212 555 0100",
        purpose="stock check",
        dry_run=False,  # sip.dry_run=True still forces plan
    )
    assert res["dry_run"] is True
    assert res["transport"] == "sip"
    assert res["sip"]["enabled"] is False
    await gateway.store.close()


async def test_gateway_android_offline_does_not_fallback_to_sip(tmp_path: Path, monkeypatch):
    _clear_sip_env(monkeypatch)
    cfg = AppConfig(
        outbound=OutboundConfig(mode="all"),
        gateway=GatewayConfig(db_path=str(tmp_path / "offline.db")),
        sip=SipConfig(enabled=True, dry_run=False),
    )
    phone = _OfflinePhone()
    connector = _FakeConnector()
    gateway = CallGateway(cfg, phone, connector, CallStore(tmp_path / "offline.db"))
    with pytest.raises(OutboundPolicyError) as exc:
        await gateway.initiate_outbound_call(
            phone_number="010-0000-0000",
            purpose="예약 확인",
            dry_run=False,
        )
    assert exc.value.reason == "android_bridge_unavailable"
    assert exc.value.status_code == 409
    assert phone.dialed_numbers == []
    assert connector.sessions == []
    await gateway.store.close()


async def test_gateway_invalid_transport_and_duration_validation(tmp_path: Path):
    cfg = AppConfig(outbound=OutboundConfig(mode="all"), gateway=GatewayConfig(db_path=str(tmp_path / "val.db")))
    gateway = CallGateway(cfg, MockPhoneTransport(), _FakeConnector(), CallStore(tmp_path / "val.db"))
    with pytest.raises(ValueError, match="Unsupported transport"):
        await gateway.initiate_outbound_call(phone_number="010-0000-0000", purpose="x", transport="fax")
    with pytest.raises(ValueError, match="Unsupported ivr_mode"):
        await gateway.initiate_outbound_call(phone_number="010-0000-0000", purpose="x", ivr_mode="magic")
    with pytest.raises(ValueError, match="Invalid DTMF digit"):
        await gateway.initiate_outbound_call(
            phone_number="010-0000-0000", purpose="x", dry_run=True, preset_digits=["12"]
        )
    with pytest.raises(ValueError, match="positive"):
        await gateway.initiate_outbound_call(
            phone_number="010-0000-0000", purpose="x", dry_run=True, max_duration_sec=0
        )
    await gateway.store.close()


@pytest.mark.parametrize("prefix", ["1588", "1577", "1544", "1644", "1800", "011", "080"])
async def test_domestic_service_and_legacy_mobile_routing(tmp_path, prefix):
    number = prefix + ("-1234" if len(prefix) == 4 else "-123-4567")
    digits = number.replace("-", "")
    assert normalize_e164(number) == "+82" + digits.removeprefix("0")
    store = CallStore(tmp_path / "routes.db")
    gateway = CallGateway(AppConfig(outbound=OutboundConfig(mode="all")), MockPhoneTransport(), _FakeConnector(), store)
    try:
        for mode in ("auto", "android"):
            plan = await gateway.initiate_outbound_call(
                phone_number=number, purpose="test", dry_run=True, transport=mode,
            )
            assert plan["transport"] == "android"
            assert plan["phone_number"] == digits
        with pytest.raises(OutboundPolicyError) as exc:
            await gateway.initiate_outbound_call(
                phone_number=number, purpose="test", dry_run=True, transport="sip",
            )
        assert exc.value.reason == "sip_country_not_allowed"
    finally:
        await store.close()


def test_carrier_prefixes_and_ambiguous_local_numbers():
    for carrier in ("001", "002", "00700"):
        for destination in ("81" + "3" + "0000" + "0000", "1" + "202" + "555" + "0100"):
            assert normalize_e164(carrier + destination) == "+" + destination
    assert normalize_e164("011-0000-0000").startswith("+8211")
    assert route_transport("2345-6789")[0] == "android"
    assert not normalize_e164("2345-6789").startswith("+")
