"""LiveKit SIP outbound transport (Twilio Elastic SIP -> LiveKit SIP participant).

Places outbound PSTN calls without the Android bridge audio pump:
1. Create a LiveKit room with call metadata.
2. Dispatch the shared `call-agent` worker into the room.
3. `LiveKitAPI.sip.create_sip_participant(...)` joins the callee as a SIP participant.

Environment keys (never logged verbatim):
- Trunk ID: `sip.outbound_trunk_id_env` (default `LIVEKIT_SIP_OUTBOUND_TRUNK_ID`),
  fallbacks `SIP_OUTBOUND_TRUNK_ID`.
- Caller ID: `sip.caller_number_env` (default `SIP_CALLER_NUMBER`),
  fallbacks `CALLER_NUMBER`, `TWILIO_FROM_NUMBER`.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

from livekit import api as lk_api

from .config import SipConfig, load_runtime_env, normalize_e164
from .models import SipDiagnostic
from .safety import PreDialGuard, detect_country, diagnose_sip_error

logger = logging.getLogger(__name__)

_DTMF_CODES: dict[str, int] = {
    **{str(i): i for i in range(10)},
    "*": 10,
    "#": 11,
}


def dtmf_code_for_digit(digit: str) -> int:
    """Convert a DTMF character in `[0-9*#]` to its RFC 4733 event code."""
    clean = str(digit).strip()
    if clean not in _DTMF_CODES:
        raise ValueError(
            f"Invalid DTMF digit '{digit}': must be a single character in [0-9*#]."
        )
    return _DTMF_CODES[clean]


def mask_secret_id(value: str | None) -> str:
    """Return a masked identifier prefix (never the full secret)."""
    text = (value or "").strip()
    if not text:
        return ""
    if len(text) <= 6:
        return "..."
    return f"{text[:6]}..."


class SipCallError(Exception):
    """Raised when a LiveKit SIP participant leg fails."""

    def __init__(self, message: str, *, sip_status: int | None = None, reason: str = "") -> None:
        super().__init__(message)
        self.sip_status = sip_status
        self.reason = reason or message

    def diagnostic(self, number: str) -> SipDiagnostic:
        return diagnose_sip_error(self.sip_status or 480, number, self.reason)


class SipTransport:
    """LiveKit API wrapper for outbound SIP calls, room dispatch, and control packets."""

    def __init__(
        self,
        config: SipConfig,
        *,
        env_get: Callable[[str], str] | None = None,
        api_factory: Callable[[str, str, str], Any] | None = None,
    ) -> None:
        self.config = config
        self._env_get = env_get or (lambda name: os.getenv(name, "").strip())
        self._api_factory = api_factory

    # ---- environment / preflight helpers ----

    def _env_first(self, names: list[str]) -> tuple[str, str]:
        for name in names:
            if not name:
                continue
            value = (self._env_get(name) or "").strip()
            if value:
                return value, name
        return "", ""

    def _trunk_env_names(self) -> list[str]:
        return [self.config.outbound_trunk_id_env, *self.config.outbound_trunk_id_fallback_envs]

    def _caller_env_names(self) -> list[str]:
        return [self.config.caller_number_env, *self.config.caller_number_fallback_envs]

    def resolve_outbound_trunk_id(self) -> tuple[str, str]:
        return self._env_first(self._trunk_env_names())

    def resolve_caller_number(self) -> tuple[str, str]:
        return self._env_first(self._caller_env_names())

    def _livekit_credential_state(self) -> bool:
        if not (
            os.getenv("LIVEKIT_URL")
            and os.getenv("LIVEKIT_API_KEY")
            and os.getenv("LIVEKIT_API_SECRET")
        ):
            load_runtime_env()
        return bool(
            os.getenv("LIVEKIT_URL", "").strip()
            and os.getenv("LIVEKIT_API_KEY", "").strip()
            and os.getenv("LIVEKIT_API_SECRET", "").strip()
        )

    def preflight(self) -> dict[str, Any]:
        """Report SIP readiness without exposing secret values."""
        trunk_id, trunk_env = self.resolve_outbound_trunk_id()
        caller_number, caller_env = self.resolve_caller_number()
        creds_ok = self._livekit_credential_state()
        configured = bool(trunk_id and creds_ok)
        return {
            "enabled": bool(self.config.enabled),
            "configured": configured,
            "dry_run": bool(self.config.dry_run),
            "trunk_configured": bool(trunk_id),
            "trunk_id_masked": mask_secret_id(trunk_id),
            "trunk_env_key": trunk_env,
            "caller_number_configured": bool(caller_number),
            "caller_number_env_key": caller_env,
            "livekit_credentials_configured": creds_ok,
            "allow_countries": list(self.config.allow_countries),
            "max_duration_sec": int(self.config.max_duration_sec),
            "max_calls_per_hour": int(self.config.max_calls_per_hour),
            "ringing_timeout_sec": int(self.config.ringing_timeout_sec),
        }

    def dry_run_plan(
        self,
        *,
        call_to: str,
        room_name: str,
        max_duration_sec: int,
        target_name: str = "",
        language: str = "",
    ) -> dict[str, Any]:
        trunk_id, trunk_env = self.resolve_outbound_trunk_id()
        caller_number, caller_env = self.resolve_caller_number()
        return {
            "transport": "sip",
            "dry_run": True,
            "enabled": bool(self.config.enabled),
            "room_name": room_name,
            "sip_call_to": call_to,
            "target_name": target_name,
            "language": language,
            "trunk_configured": bool(trunk_id),
            "trunk_id_masked": mask_secret_id(trunk_id),
            "trunk_env_key": trunk_env,
            "caller_number_configured": bool(caller_number),
            "caller_number_env_key": caller_env,
            "max_duration_sec": int(max_duration_sec),
            "ringing_timeout_sec": int(self.config.ringing_timeout_sec),
            "wait_until_answered": True,
        }

    # ---- LiveKit client lifecycle ----

    def _resolve_livekit_credentials(self) -> tuple[str, str, str]:
        if not (
            os.getenv("LIVEKIT_URL")
            and os.getenv("LIVEKIT_API_KEY")
            and os.getenv("LIVEKIT_API_SECRET")
        ):
            load_runtime_env()
        url = os.getenv("LIVEKIT_URL", "").strip()
        key = os.getenv("LIVEKIT_API_KEY", "").strip()
        secret = os.getenv("LIVEKIT_API_SECRET", "").strip()
        if not url or not key or not secret:
            raise SipCallError(
                "LIVEKIT_URL, LIVEKIT_API_KEY, and LIVEKIT_API_SECRET must be set",
                sip_status=403,
                reason="livekit_credentials_missing",
            )
        return url, key, secret

    @asynccontextmanager
    async def _client(self) -> AsyncIterator[Any]:
        if self._api_factory is not None:
            yield self._api_factory("", "", "")
            return
        url, key, secret = self._resolve_livekit_credentials()
        async with lk_api.LiveKitAPI(url=url, api_key=key, api_secret=secret) as client:
            yield client

    # ---- room / participant operations ----

    async def create_room_and_dispatch(
        self,
        *,
        room_name: str,
        metadata: dict[str, Any],
        agent_name: str,
    ) -> None:
        metadata_json = json.dumps(metadata, ensure_ascii=False)
        async with self._client() as client:
            await client.room.create_room(
                lk_api.CreateRoomRequest(
                    name=room_name,
                    empty_timeout=60,
                    max_participants=4,
                    metadata=json.dumps({k: metadata[k] for k in ("call_id", "transport") if k in metadata}),
                )
            )
            await client.agent_dispatch.create_dispatch(
                lk_api.CreateAgentDispatchRequest(
                    agent_name=agent_name,
                    room=room_name,
                    metadata=metadata_json,
                )
            )

    async def create_participant(
        self,
        *,
        room_name: str,
        call_to: str,
        participant_identity: str = "sip-callee",
        participant_name: str = "",
        participant_metadata: dict[str, Any] | None = None,
        max_duration_sec: int | None = None,
        ringing_timeout_sec: int | None = None,
    ) -> dict[str, Any]:
        trunk_id, trunk_env = self.resolve_outbound_trunk_id()
        if not trunk_id:
            raise SipCallError(
                "SIP outbound trunk ID is not configured",
                sip_status=403,
                reason="sip_outbound_trunk_missing",
            )
        if not self.config.enabled or self.config.dry_run:
            raise SipCallError("SIP live dialing disabled", sip_status=403)
        guard = PreDialGuard(allowlist=self.config.allowlist)
        check = guard.check(normalize_e164(call_to), dry_run=False)
        call_to = check.normalized_number
        if not check.allowed or detect_country(check.normalized_number) not in {
            c.upper() for c in self.config.allow_countries
        }:
            raise SipCallError("SIP destination blocked", sip_status=403)
        caller_number, _caller_env = self.resolve_caller_number()
        max_duration = min(int(max_duration_sec or self.config.max_duration_sec), self.config.max_duration_sec)
        ringing_timeout = int(ringing_timeout_sec or self.config.ringing_timeout_sec)

        request = lk_api.CreateSIPParticipantRequest(
            sip_trunk_id=trunk_id,
            sip_call_to=call_to,
            room_name=room_name,
            participant_identity=participant_identity,
            participant_name=participant_name,
            participant_metadata=json.dumps(participant_metadata or {}, ensure_ascii=False),
            wait_until_answered=True,
            play_dialtone=False,
            max_call_duration=timedelta(seconds=max_duration),
            ringing_timeout=timedelta(seconds=ringing_timeout),
        )
        if caller_number:
            request.sip_number = caller_number

        response: Any
        async with self._client() as client:
            try:
                response = await client.sip.create_sip_participant(request)
            except lk_api.SipCallError as exc:
                code = exc.sip_status_code or (exc.status if exc.status in (403, 408, 480, 486) else 480)
                reason = f"sip_error_{code}"
                diag = diagnose_sip_error(code, call_to, reason)
                logger.warning(
                    "SIP outbound leg failed: mobile=%s sip_status=%s action=%s",
                    participant_identity,
                    code,
                    diag.action,
                )
                raise SipCallError(diag.explanation, sip_status=code, reason=diag.reason) from exc
            except lk_api.TwirpError as exc:
                code = {401: 403, 403: 403, 404: 403, 408: 408, 504: 408}.get(exc.status, 480)
                raise SipCallError("SIP service error", sip_status=code, reason="service_error") from exc
            except Exception as exc:
                code = 408 if isinstance(exc, TimeoutError) else 480
                raise SipCallError("SIP request failed", sip_status=code, reason="request_failed") from exc

        return {
            "sip_status": 200,
            "sip_call_id": str(getattr(response, "sip_call_id", "") or ""),
            "participant_id": str(getattr(response, "participant_id", "") or ""),
            "trunk_env_key": trunk_env,
        }

    async def delete_room(self, room_name: str) -> None:
        try:
            async with self._client() as client:
                await client.room.delete_room(lk_api.DeleteRoomRequest(room=room_name))
        except Exception as exc:
            logger.debug("Best-effort SIP delete_room(%s) failed: %s", room_name, type(exc).__name__)

    async def send_control(self, room_name: str, payload: dict[str, Any]) -> bool:
        """Publish a reliable call-control JSON packet to a room via RoomService.send_data."""
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            async with self._client() as client:
                await client.room.send_data(
                    lk_api.SendDataRequest(
                        room=room_name,
                        data=data,
                        kind=lk_api.DataPacket.Kind.RELIABLE,
                        topic="call-control",
                    )
                )
            return True
        except Exception as exc:
            logger.debug("Best-effort SIP send_control(%s) failed: %s", room_name, type(exc).__name__)
            return False
