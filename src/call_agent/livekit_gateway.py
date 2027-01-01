from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hmac
import inspect
import json
import logging
import os
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import aiosqlite
from aiohttp import web
import httpx
from livekit import api as lk_api
from livekit import rtc

from .audio_utils import BYTES_PER_MONO_FRAME, PcmFramer, SAMPLE_RATE, WebRtcEchoCanceller, pcm16_stats
from .config import (
    AppConfig,
    InboundConfig,
    OutboundConfig,
    PersonaMode,
    SipConfig,
    SmsConfig,
    TransportMode,
    load_runtime_env,
    normalize_e164,
    normalize_phone_number,
    resolve_language,
    route_transport,
    should_allow_outbound,
    should_answer_inbound,
    should_reply_inbound_sms,
)
from .etiquette import list_etiquette_policies
from .fallback import check_inventory_fallback_async
from .models import CallResult, ComparisonResult, InquiryStatus, StoreTarget
from .safety import PreDialGuard, detect_country, load_safety_policies
from .sip_transport import SipCallError, SipTransport, dtmf_code_for_digit
from .notifier import (
    CallSummaryPayload,
    IntakeFields,
    Notifier,
    build_notifier,
    deliver_admin_webhook,
)
from .phone_client import BridgeEvent, CallDirection, CallEvent, CallStateEnum, PhoneTransport, SmsEvent
from .booking_client import BookingClient
from .sms_responder import SmsResponder
from .store import CallRecord, CallStore, SmsRecord, utc_now_iso

logger = logging.getLogger(__name__)


class OutboundPolicyError(Exception):
    def __init__(self, reason: str, *, status_code: int = 403) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code


def _is_masked_or_empty_number(raw: str | None) -> bool:
    """Return True when a number is empty/blank or contains no ASCII digits '0'..'9'."""
    if not raw:
        return True
    stripped = raw.strip()
    if not stripped:
        return True
    return not any("0" <= ch <= "9" for ch in stripped)


class LiveKitSession(ABC):
    @abstractmethod
    async def connect(
        self,
        *,
        on_uplink_pcm: Callable[[bytes], Awaitable[None]],
        on_end_call: Callable[[str], Awaitable[None]],
        on_flush_uplink: Callable[[], Awaitable[None]],
        on_send_sms: Callable[..., Awaitable[Any]] | None = None,
    ) -> None:
        """Join the LiveKit room and wire bidirectional audio + control callbacks."""

    @abstractmethod
    async def send_downlink_pcm(self, pcm_mono_16k: bytes) -> None:
        """Publish phone downlink PCM audio into the LiveKit room."""

    @abstractmethod
    async def close(self) -> None:
        """Disconnect from the LiveKit room cleanly."""

    async def send_control(self, payload: dict[str, Any]) -> None:
        """Publish a reliable call-control JSON packet to the LiveKit room."""
        return None


class LiveKitConnector(ABC):
    @abstractmethod
    async def create_session(
        self,
        *,
        room_name: str,
        metadata: dict[str, Any],
        agent_name: str,
    ) -> LiveKitSession:
        """Provision a LiveKit room, dispatch the call agent, and return a connected session."""

    async def delete_room(self, room_name: str) -> None:
        """Best-effort delete a provisioned LiveKit room."""
        return None


class LiveKitRoomSession(LiveKitSession):
    """Real LiveKit RTC Room session publishing downlink audio and receiving agent TTS audio."""

    def __init__(
        self,
        *,
        ws_url: str,
        token: str,
        room_name: str,
    ) -> None:
        self._ws_url = ws_url
        self._token = token
        self._room_name = room_name
        self._room = rtc.Room()
        self._source: rtc.AudioSource | None = None
        self._downlink_framer = PcmFramer(BYTES_PER_MONO_FRAME)
        self._audio_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_control_payload: dict[str, Any] | None = None
        self._closed = False

    async def connect(
        self,
        *,
        on_uplink_pcm: Callable[[bytes], Awaitable[None]],
        on_end_call: Callable[[str], Awaitable[None]],
        on_flush_uplink: Callable[[], Awaitable[None]],
        on_send_sms: Callable[..., Awaitable[Any]] | None = None,
    ) -> None:
        loop = asyncio.get_running_loop()
        send_sms_accepts_request_id = False
        if on_send_sms is not None:
            try:
                sig = inspect.signature(on_send_sms)
                params = list(sig.parameters.values())
                send_sms_accepts_request_id = (
                    "request_id" in sig.parameters
                    or len(params) >= 3
                    or any(
                        p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
                        for p in params
                    )
                )
            except (TypeError, ValueError):
                send_sms_accepts_request_id = False

        @self._room.on("track_subscribed")
        def _on_track_subscribed(
            track: rtc.Track,
            publication: rtc.RemoteTrackPublication,
            participant: rtc.RemoteParticipant,
        ) -> None:
            track_sid = str(getattr(track, "sid", None) or getattr(publication, "sid", None) or id(track))
            identity = str(getattr(participant, "identity", None) or "unknown")
            kind = getattr(track, "kind", None)
            logger.info(
                "LiveKit track_subscribed: room=%s participant=%s track_sid=%s kind=%s",
                self._room_name,
                identity,
                track_sid,
                kind,
            )
            if kind == rtc.TrackKind.KIND_AUDIO:
                for old_sid, old_task in list(self._audio_tasks.items()):
                    if not old_task.done():
                        logger.info(
                            "Canceling prior remote audio pump: room=%s old_track_sid=%s new_track_sid=%s",
                            self._room_name,
                            old_sid,
                            track_sid,
                        )
                        old_task.cancel()
                    self._audio_tasks.pop(old_sid, None)
                task = loop.create_task(self._pump_remote_audio(track, on_uplink_pcm))
                self._audio_tasks[track_sid] = task

                def _cleanup_task(done_task: asyncio.Task[None], sid: str = track_sid) -> None:
                    if self._audio_tasks.get(sid) is done_task:
                        self._audio_tasks.pop(sid, None)

                task.add_done_callback(_cleanup_task)

        @self._room.on("track_unsubscribed")
        def _on_track_unsubscribed(
            track: rtc.Track,
            publication: rtc.RemoteTrackPublication,
            participant: rtc.RemoteParticipant,
        ) -> None:
            track_sid = str(getattr(track, "sid", None) or getattr(publication, "sid", None) or id(track))
            identity = str(getattr(participant, "identity", None) or "unknown")
            kind = getattr(track, "kind", None)
            logger.info(
                "LiveKit track_unsubscribed: room=%s participant=%s track_sid=%s kind=%s",
                self._room_name,
                identity,
                track_sid,
                kind,
            )
            task = self._audio_tasks.pop(track_sid, None)
            if task is not None and not task.done():
                task.cancel()

        @self._room.on("data_received")
        def _on_data_received(packet: rtc.DataPacket) -> None:
            topic = getattr(packet, "topic", None)
            if topic and topic != "call-control":
                return
            try:
                payload = json.loads(packet.data.decode("utf-8"))
            except Exception:
                return
            msg_type = payload.get("type")
            if msg_type == "end_call":
                reason = str(payload.get("reason", "agent_end_call"))
                loop.create_task(on_end_call(reason))
            elif msg_type == "flush_uplink":
                loop.create_task(on_flush_uplink())
            elif msg_type == "send_sms" and on_send_sms is not None:
                pkt_call_id = str(payload.get("call_id") or "")
                text = str(payload.get("text") or "")
                request_id = str(payload.get("request_id") or "")
                if send_sms_accepts_request_id:
                    loop.create_task(on_send_sms(pkt_call_id, text, request_id))
                else:
                    loop.create_task(on_send_sms(pkt_call_id, text))

        @self._room.on("participant_connected")
        def _on_participant_connected(participant: rtc.RemoteParticipant) -> None:
            if self._closed or self._active_control_payload is None:
                return
            identity = str(getattr(participant, "identity", None) or "")
            payload = dict(self._active_control_payload)
            loop.create_task(self._resend_active_control(payload, identity))

        await self._room.connect(self._ws_url, self._token)
        source = rtc.AudioSource(SAMPLE_RATE, 1, queue_size_ms=200)
        self._source = source
        local_track = rtc.LocalAudioTrack.create_audio_track("phone-downlink", source)
        opts = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        await self._room.local_participant.publish_track(local_track, opts)

    async def _pump_remote_audio(
        self,
        track: rtc.Track,
        on_uplink_pcm: Callable[[bytes], Awaitable[None]],
    ) -> None:
        stream = rtc.AudioStream(track, sample_rate=SAMPLE_RATE, num_channels=1)
        try:
            async for frame_event in stream:
                if self._closed:
                    break
                pcm = bytes(frame_event.frame.data)
                if pcm:
                    await on_uplink_pcm(pcm)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Remote LiveKit audio stream ended: %s", exc)
        finally:
            await stream.aclose()

    async def send_downlink_pcm(self, pcm_mono_16k: bytes) -> None:
        source = self._source
        if source is None or self._closed or not pcm_mono_16k:
            return
        for frame_bytes in self._downlink_framer.feed(pcm_mono_16k):
            frame = rtc.AudioFrame(
                data=frame_bytes,
                sample_rate=SAMPLE_RATE,
                num_channels=1,
                samples_per_channel=len(frame_bytes) // 2,
            )
            await source.capture_frame(frame)

    async def _resend_active_control(self, payload: dict[str, Any], identity: str) -> None:
        if self._closed:
            return
        try:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            kwargs: dict[str, Any] = {"reliable": True, "topic": "call-control"}
            if identity:
                kwargs["destination_identities"] = [identity]
            await self._room.local_participant.publish_data(data, **kwargs)
        except Exception as exc:
            logger.debug("Failed to resend active control to %s: %s", identity, exc)

    async def send_control(self, payload: dict[str, Any]) -> None:
        if self._closed:
            return
        if payload.get("type") == "call_active":
            self._active_control_payload = dict(payload)
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        await self._room.local_participant.publish_data(
            data,
            reliable=True,
            topic="call-control",
        )

    async def close(self) -> None:
        self._closed = True
        self._active_control_payload = None
        tasks = list(self._audio_tasks.values())
        self._audio_tasks.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        await self._room.disconnect()


class LiveKitRoomConnector(LiveKitConnector):
    def __init__(
        self,
        *,
        ws_url: str | None = None,
        api_key: str | None = None,
        api_secret: str | None = None,
    ) -> None:
        self._ws_url = ws_url
        self._api_key = api_key
        self._api_secret = api_secret

    def _resolve_credentials(self) -> tuple[str, str, str]:
        if not os.getenv("LIVEKIT_URL") or not os.getenv("LIVEKIT_API_KEY") or not os.getenv("LIVEKIT_API_SECRET"):
            load_runtime_env()
        ws_url = self._ws_url or os.getenv("LIVEKIT_URL", "")
        api_key = self._api_key or os.getenv("LIVEKIT_API_KEY", "")
        api_secret = self._api_secret or os.getenv("LIVEKIT_API_SECRET", "")
        if not ws_url or not api_key or not api_secret:
            raise RuntimeError("LIVEKIT_URL, LIVEKIT_API_KEY, and LIVEKIT_API_SECRET must be set")
        return ws_url, api_key, api_secret

    async def create_session(
        self,
        *,
        room_name: str,
        metadata: dict[str, Any],
        agent_name: str,
    ) -> LiveKitSession:
        ws_url, api_key, api_secret = self._resolve_credentials()

        metadata_json = json.dumps(metadata, ensure_ascii=False)
        api_kwargs = {"url": ws_url, "api_key": api_key, "api_secret": api_secret}
        async with lk_api.LiveKitAPI(**api_kwargs) as client:
            await client.room.create_room(
                lk_api.CreateRoomRequest(
                    name=room_name,
                    empty_timeout=60,
                    max_participants=4,
                    metadata=metadata_json,
                )
            )
            await client.agent_dispatch.create_dispatch(
                lk_api.CreateAgentDispatchRequest(
                    agent_name=agent_name,
                    room=room_name,
                    metadata=metadata_json,
                )
            )

        token = (
            lk_api.AccessToken(api_key, api_secret)
            .with_identity("phone-gateway")
            .with_name("Android Phone Gateway")
            .with_grants(
                lk_api.VideoGrants(
                    room_join=True,
                    room=room_name,
                    can_publish=True,
                    can_subscribe=True,
                    can_publish_data=True,
                )
            )
            .to_jwt()
        )
        return LiveKitRoomSession(ws_url=ws_url, token=token, room_name=room_name)

    async def delete_room(self, room_name: str) -> None:
        try:
            ws_url, api_key, api_secret = self._resolve_credentials()
            api_kwargs = {"url": ws_url, "api_key": api_key, "api_secret": api_secret}
            async with lk_api.LiveKitAPI(**api_kwargs) as client:
                await client.room.delete_room(lk_api.DeleteRoomRequest(room=room_name))
        except Exception as exc:
            logger.debug("Best-effort delete_room(%s) failed: %s", room_name, exc)


@dataclass
class PrewarmedCallSession:
    call_id: str
    direction: str
    remote_number: str
    contact_name: str
    room_name: str
    metadata: dict[str, Any]
    task: asyncio.Task[LiveKitSession | None] | None = None
    lk_session: LiveKitSession | None = None
    canceled: bool = False


@dataclass
class PendingOutboundCall:
    call_id: str
    phone_number: str
    purpose: str
    context: str
    max_duration_sec: int
    room_name: str
    persona_mode: PersonaMode = "organization"
    caller_identity: str = ""
    policy_reason: str = "outbound_requested"
    transport: str = "android"
    language: str = ""
    target_name: str = ""
    ivr_mode: str = "auto"
    preset_digits: list[str] = field(default_factory=list)
    whisper_instruction: str = ""


@dataclass
class PcmTelemetryStats:
    frames: int = 0
    nonzero_frames: int = 0
    max_rms: float = 0.0
    last_rms: float = 0.0
    peak: int = 0

    def record(self, pcm: bytes) -> None:
        rms, chunk_peak = pcm16_stats(pcm)
        self.frames += 1
        if chunk_peak > 0:
            self.nonzero_frames += 1
        self.last_rms = rms
        if rms > self.max_rms:
            self.max_rms = rms
        if chunk_peak > self.peak:
            self.peak = chunk_peak

    def as_dict(self) -> dict[str, Any]:
        return {
            "frames": self.frames,
            "nonzero_frames": self.nonzero_frames,
            "max_rms": round(self.max_rms, 6),
            "last_rms": round(self.last_rms, 6),
            "peak": self.peak,
        }


@dataclass
class ActiveCallContext:
    call_id: str
    direction: str
    remote_number: str
    contact_name: str
    purpose: str
    context: str
    room_name: str
    max_duration_sec: int
    persona_mode: PersonaMode = "organization"
    caller_identity: str = ""
    started_monotonic: float = field(default_factory=time.monotonic)
    status: str = "active"
    transport: str = "android"
    language: str = ""
    target_name: str = ""
    ivr_mode: str = "auto"
    preset_digits: list[str] = field(default_factory=list)
    whisper_instruction: str = ""
    sip_status: int | None = None
    sip_call_id: str = ""
    sip_task: asyncio.Task[None] | None = None
    sip_watcher_task: asyncio.Task[None] | None = None
    lk_session: LiveKitSession | None = None
    downlink_task: asyncio.Task[None] | None = None
    timeout_task: asyncio.Task[None] | None = None
    telemetry_task: asyncio.Task[None] | None = None
    uplink_stats: PcmTelemetryStats = field(default_factory=PcmTelemetryStats)
    downlink_stats: PcmTelemetryStats = field(default_factory=PcmTelemetryStats)
    aec: WebRtcEchoCanceller | None = None
    agent_sms_sent: int = 0
    closing: bool = False


class CallGateway:
    """Orchestrates Android telephony events, LiveKit rooms, call policies, and control HTTP API."""

    def __init__(
        self,
        config: AppConfig,
        phone: PhoneTransport,
        connector: LiveKitConnector,
        store: CallStore,
        notifier: Notifier | None = None,
        sms_responder: SmsResponder | None = None,
        booking_client: BookingClient | None = None,
        sip_transport: SipTransport | None = None,
    ) -> None:
        self.config = config
        self.phone = phone
        self.connector = connector
        self.store = store
        self.sip_transport = sip_transport or SipTransport(config.sip)
        self.notifier = notifier or build_notifier(config.notifier, include_admin_webhook=False)
        self._owns_booking_client = False
        if sms_responder is not None:
            self.booking_client = booking_client
            self.sms_responder = sms_responder
        else:
            if booking_client is None and config.booking_api.enabled:
                booking_client = BookingClient(config.booking_api)
                self._owns_booking_client = True
            self.booking_client = booking_client
            self.sms_responder = SmsResponder(
                config.persona,
                model=config.sms.reply_llm_model,
                booking_client=booking_client,
            )

        self._running = False
        self._event_task: asyncio.Task[None] | None = None
        self._ring_answer_task: asyncio.Task[None] | None = None
        self._active_call: ActiveCallContext | None = None
        self._pending_outbound: PendingOutboundCall | None = None
        self._prewarm: PrewarmedCallSession | None = None
        self._call_lock = asyncio.Lock()
        self._sms_lock = asyncio.Lock()
        self._sms_tasks: set[asyncio.Task[Any]] = set()
        self._telemetry_interval_sec: float = 2.0

        self._http_runner: web.AppRunner | None = None
        self._http_site: web.TCPSite | None = None
        self.bound_port: int | None = None

    @property
    def active_call(self) -> ActiveCallContext | None:
        return self._active_call

    async def start(self, *, start_http_api: bool = True) -> None:
        await self.store.initialize()
        await self.phone.connect()
        self._running = True
        self._event_task = asyncio.create_task(self._consume_phone_events())
        if start_http_api:
            await self._start_http_server()

    async def stop(self) -> None:
        self._running = False
        self._cancel_ring_answer()
        if self._event_task is not None:
            self._event_task.cancel()
            try:
                await self._event_task
            except asyncio.CancelledError:
                pass
            self._event_task = None
        for sms_task in list(self._sms_tasks):
            if not sms_task.done():
                sms_task.cancel()
        if self._sms_tasks:
            await asyncio.gather(*list(self._sms_tasks), return_exceptions=True)
            self._sms_tasks.clear()
        await self._cleanup_prewarm(delete_room=True)
        active = self._active_call
        if active is not None and active.transport == "sip":
            await self._teardown_sip_call(active, end_reason="gateway_shutdown")
        else:
            await self._teardown_active_call(end_reason="gateway_shutdown")
        await self._stop_http_server()
        await self.phone.close()
        if self._owns_booking_client and self.booking_client is not None:
            await self.booking_client.aclose()
        await self.store.close()

    async def _consume_phone_events(self) -> None:
        try:
            async for event in self.phone.events():
                if not self._running:
                    break
                if isinstance(event, SmsEvent):
                    task = asyncio.create_task(self._handle_sms_event(event))
                    self._sms_tasks.add(task)
                    task.add_done_callback(self._sms_tasks.discard)
                else:
                    await self._handle_phone_event(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Phone event consumer crashed: %s", exc)

    async def _connect_lk_session(self, lk_session: LiveKitSession) -> None:
        kwargs: dict[str, Any] = {
            "on_uplink_pcm": self._on_agent_uplink_pcm,
            "on_end_call": self._on_agent_end_call,
            "on_flush_uplink": self._on_agent_flush_uplink,
        }
        try:
            sig = inspect.signature(lk_session.connect)
            if "on_send_sms" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                kwargs["on_send_sms"] = self._on_agent_send_sms
        except (TypeError, ValueError):
            pass
        await lk_session.connect(**kwargs)

    async def _handle_phone_event(self, event: CallEvent) -> None:
        if self._active_call is not None and self._active_call.transport == "sip":
            logger.debug("Ignoring bridge phone event (%s) during active SIP call", event.state)
            return
        if event.state == CallStateEnum.RINGING:
            await self._handle_ringing(event)
        elif event.state == CallStateEnum.ACTIVE:
            await self._handle_active(event)
        elif event.state in (CallStateEnum.DISCONNECTED, CallStateEnum.IDLE):
            self._cancel_ring_answer()
            if self._active_call is not None:
                await self._teardown_active_call(end_reason="remote_disconnected")
            else:
                if self._pending_outbound is not None:
                    pending = self._pending_outbound
                    self._pending_outbound = None
                    await self.store.update_call(
                        pending.call_id,
                        status="canceled",
                        ended_at=utc_now_iso(),
                        duration_sec=0.0,
                    )
                if self._prewarm is not None:
                    await self._cleanup_prewarm(delete_room=True)

    def _cancel_ring_answer(self) -> None:
        if self._ring_answer_task is not None and not self._ring_answer_task.done():
            self._ring_answer_task.cancel()
        self._ring_answer_task = None

    def _build_room_metadata(
        self,
        *,
        call_id: str,
        direction: str,
        remote_number: str,
        contact_name: str,
        purpose: str,
        context: str,
        prewarm: bool = False,
        persona_mode: PersonaMode = "organization",
        caller_identity: str = "",
        transport: str = "android",
        language: str = "",
        target_name: str = "",
        ivr_mode: str = "auto",
        preset_digits: list[str] | None = None,
        whisper_instruction: str = "",
    ) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "call_id": call_id,
            "direction": direction,
            "caller_number": remote_number,
            "contact_name": contact_name,
            "outbound_purpose": purpose,
            "outbound_context": context,
            "persona_mode": persona_mode,
            "caller_identity": caller_identity,
            "transport": transport,
            "language": language,
            "target_name": target_name,
            "ivr_mode": ivr_mode,
            "preset_digits": list(preset_digits or []),
            "whisper_instruction": whisper_instruction,
            "persona_config": self.config.persona.model_dump(),
            "personal_persona_config": self.config.personal_persona.model_dump(),
        }
        if prewarm:
            metadata["prewarm"] = True
        return metadata

    def _start_prewarm(
        self,
        *,
        call_id: str,
        direction: str,
        remote_number: str,
        contact_name: str,
        purpose: str,
        context: str,
        room_name: str,
        persona_mode: PersonaMode = "organization",
        caller_identity: str = "",
        transport: str = "android",
        language: str = "",
        target_name: str = "",
        ivr_mode: str = "auto",
        preset_digits: list[str] | None = None,
        whisper_instruction: str = "",
    ) -> PrewarmedCallSession:
        metadata = self._build_room_metadata(
            call_id=call_id,
            direction=direction,
            remote_number=remote_number,
            contact_name=contact_name,
            purpose=purpose,
            context=context,
            prewarm=True,
            persona_mode=persona_mode,
            caller_identity=caller_identity,
            transport=transport,
            language=language,
            target_name=target_name,
            ivr_mode=ivr_mode,
            preset_digits=preset_digits,
            whisper_instruction=whisper_instruction,
        )
        prewarm = PrewarmedCallSession(
            call_id=call_id,
            direction=direction,
            remote_number=remote_number,
            contact_name=contact_name,
            room_name=room_name,
            metadata=metadata,
        )

        async def _run() -> LiveKitSession | None:
            lk_session: LiveKitSession | None = None
            try:
                lk_session = await self.connector.create_session(
                    room_name=room_name,
                    metadata=metadata,
                    agent_name=self.config.gateway.agent_name,
                )
                prewarm.lk_session = lk_session
                if prewarm.canceled:
                    await lk_session.close()
                    prewarm.lk_session = None
                    return None
                await self._connect_lk_session(lk_session)
                if prewarm.canceled:
                    await lk_session.close()
                    prewarm.lk_session = None
                    return None
                logger.info("[%s] Prewarmed LiveKit room and session ready (%s)", call_id, room_name)
                return lk_session
            except asyncio.CancelledError:
                if lk_session is not None:
                    try:
                        await lk_session.close()
                    except Exception:
                        pass
                    prewarm.lk_session = None
                raise
            except Exception as exc:
                logger.warning("[%s] LiveKit prewarm failed (%s): %s", call_id, room_name, exc)
                if lk_session is not None:
                    try:
                        await lk_session.close()
                    except Exception:
                        pass
                    prewarm.lk_session = None
                return None

        prewarm.task = asyncio.create_task(_run())
        self._prewarm = prewarm
        return prewarm

    async def _cleanup_prewarm(
        self,
        prewarm: PrewarmedCallSession | None = None,
        *,
        delete_room: bool = True,
    ) -> None:
        target = prewarm if prewarm is not None else self._prewarm
        if target is None:
            return
        if self._prewarm is target:
            self._prewarm = None
        target.canceled = True

        lk_session: LiveKitSession | None = target.lk_session
        if target.task is not None:
            if not target.task.done():
                target.task.cancel()
            try:
                res = await target.task
                if res is not None:
                    lk_session = res
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

        if lk_session is None:
            lk_session = target.lk_session
        target.lk_session = None
        if lk_session is not None:
            try:
                await lk_session.close()
            except Exception as exc:
                logger.debug("Error closing prewarmed LiveKit session (%s): %s", target.room_name, exc)

        if delete_room:
            try:
                await self.connector.delete_room(target.room_name)
            except Exception as exc:
                logger.debug("Error deleting prewarmed LiveKit room (%s): %s", target.room_name, exc)

    async def _handle_ringing(self, event: CallEvent) -> None:
        if self._active_call is not None or self._pending_outbound is not None:
            logger.info("Ignoring ringing event during active/pending call")
            return
        existing = self._prewarm
        if (
            existing is not None
            and existing.direction == "inbound"
            and bool(event.call_id)
            and event.call_id == existing.call_id
            and _is_masked_or_empty_number(event.number)
            and not _is_masked_or_empty_number(existing.remote_number)
        ):
            return
        should_answer, reason = should_answer_inbound(
            self.config.inbound,
            event.number,
            event.contact_name,
        )
        norm_number = normalize_phone_number(event.number) or event.number
        call_id = event.call_id or f"in-{uuid.uuid4().hex[:10]}"
        if not should_answer:
            logger.info("Inbound call ignored (%s): %s", reason, event.number)
            await self.store.create_call(
                CallRecord(
                    call_id=call_id,
                    direction="inbound",
                    remote_number=norm_number,
                    contact_name=event.contact_name,
                    status="ignored",
                    policy_reason=reason,
                    ended_at=utc_now_iso(),
                    duration_sec=0.0,
                )
            )
            return

        existing = self._prewarm
        if existing is not None and existing.direction == "inbound":
            same_call = (
                (bool(event.call_id) and event.call_id == existing.call_id)
                or (not event.call_id and norm_number == existing.remote_number)
            )
            if same_call:
                return

        self._cancel_ring_answer()
        await self._cleanup_prewarm(delete_room=True)

        prewarm = self._start_prewarm(
            call_id=call_id,
            direction="inbound",
            remote_number=norm_number,
            contact_name=event.contact_name,
            purpose="부재중 수신 응대",
            context="",
            room_name=f"call-{call_id}",
        )
        delay = self.config.inbound.ring_delay_sec

        async def _delayed_answer() -> None:
            try:
                if delay > 0:
                    await asyncio.sleep(delay)
                await self.phone.answer()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Failed to answer inbound call: %s", exc)
                await self._cleanup_prewarm(prewarm, delete_room=True)

        self._ring_answer_task = asyncio.create_task(_delayed_answer())

    async def _handle_active(self, event: CallEvent) -> None:
        async with self._call_lock:
            if self._active_call is not None:
                return

            self._cancel_ring_answer()
            pending = self._pending_outbound
            self._pending_outbound = None
            prewarm = self._prewarm
            self._prewarm = None

            if pending is not None:
                call_id = pending.call_id
                direction = "outbound"
                remote_number = pending.phone_number
                contact_name = event.contact_name
                purpose = pending.purpose
                context = pending.context
                max_duration_sec = pending.max_duration_sec
                room_name = pending.room_name
                policy_reason = pending.policy_reason
                persona_mode = pending.persona_mode
                caller_identity = pending.caller_identity
                transport_kind = pending.transport
                language = pending.language
                target_name = pending.target_name
                ivr_mode = pending.ivr_mode
                preset_digits = list(pending.preset_digits)
                whisper_instruction = pending.whisper_instruction
                if prewarm is not None and prewarm.call_id != call_id:
                    await self._cleanup_prewarm(prewarm, delete_room=True)
                    prewarm = None
            else:
                matched_inbound_prewarm = (
                    prewarm is not None
                    and prewarm.direction == "inbound"
                    and event.direction != CallDirection.OUTBOUND
                    and (not event.call_id or event.call_id == prewarm.call_id)
                )
                effective_number = event.number
                contact_name = event.contact_name
                if matched_inbound_prewarm and prewarm is not None:
                    if _is_masked_or_empty_number(effective_number) and not _is_masked_or_empty_number(
                        prewarm.remote_number
                    ):
                        logger.info(
                            "[%s] Preserving prewarmed inbound caller number %s over masked/empty ACTIVE number %r",
                            prewarm.call_id,
                            prewarm.remote_number,
                            event.number,
                        )
                        effective_number = prewarm.remote_number
                    if not contact_name and prewarm.contact_name:
                        contact_name = prewarm.contact_name

                # Defense-in-depth: check inbound policy if manually answered or race occurred
                should_answer, policy_reason = should_answer_inbound(
                    self.config.inbound,
                    effective_number,
                    contact_name,
                )
                if not should_answer and event.direction != CallDirection.OUTBOUND:
                    logger.warning("Active inbound call disallowed by policy (%s); hanging up", policy_reason)
                    if prewarm is not None:
                        await self._cleanup_prewarm(prewarm, delete_room=True)
                    await self.phone.hangup()
                    return
                if matched_inbound_prewarm and prewarm is not None:
                    call_id = prewarm.call_id
                    room_name = prewarm.room_name
                else:
                    if prewarm is not None:
                        await self._cleanup_prewarm(prewarm, delete_room=True)
                        prewarm = None
                    call_id = event.call_id or f"in-{uuid.uuid4().hex[:10]}"
                    room_name = f"call-{call_id}"
                direction = "inbound"
                remote_number = normalize_phone_number(effective_number) or effective_number
                purpose = "부재중 수신 응대"
                context = ""
                max_duration_sec = self.config.inbound.max_call_duration_sec
                persona_mode = "organization"
                caller_identity = ""
                transport_kind = "android"
                language = "ko-KR"
                target_name = ""
                ivr_mode = "auto"
                preset_digits = []
                whisper_instruction = ""

            await self.store.create_call(
                CallRecord(
                    call_id=call_id,
                    direction=direction,
                    remote_number=remote_number,
                    contact_name=contact_name,
                    purpose=purpose,
                    context=context,
                    status="active",
                    policy_reason=policy_reason,
                    room_name=room_name,
                    transport=transport_kind,
                    language=language,
                    target_name=target_name,
                )
            )

            aec: WebRtcEchoCanceller | None = None
            if self.config.gateway.aec_enabled:
                aec = WebRtcEchoCanceller(
                    sample_rate=SAMPLE_RATE,
                    stream_delay_ms=self.config.gateway.aec_stream_delay_ms,
                    noise_suppression=self.config.gateway.aec_noise_suppression,
                    high_pass_filter=self.config.gateway.aec_high_pass_filter,
                )

            ctx = ActiveCallContext(
                call_id=call_id,
                direction=direction,
                remote_number=remote_number,
                contact_name=contact_name,
                purpose=purpose,
                context=context,
                room_name=room_name,
                max_duration_sec=max_duration_sec,
                persona_mode=persona_mode,
                caller_identity=caller_identity,
                transport=transport_kind,
                language=language,
                target_name=target_name,
                ivr_mode=ivr_mode,
                preset_digits=preset_digits,
                whisper_instruction=whisper_instruction,
                aec=aec,
            )
            self._active_call = ctx

            try:
                if self.config.bridge.mute_mic_during_call:
                    await self.phone.set_mute(True)
                try:
                    await self.phone.set_audio_params(
                        samsung_uplink_mode=self.config.bridge.samsung_uplink_mode,
                        downlink_channel_mode=self.config.bridge.downlink_channel_mode,
                        downlink_echo_suppress_mode=self.config.bridge.downlink_echo_suppress_mode,
                        echo_gate_hangover_ms=self.config.bridge.echo_gate_hangover_ms,
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to set audio params (uplink=%s, ch=%s, echo=%s, hangover=%s) for call %s: %s",
                        self.config.bridge.samsung_uplink_mode,
                        self.config.bridge.downlink_channel_mode,
                        self.config.bridge.downlink_echo_suppress_mode,
                        self.config.bridge.echo_gate_hangover_ms,
                        call_id,
                        exc,
                    )
                await self.phone.start_audio_stream()

                lk_session: LiveKitSession | None = None
                if prewarm is not None and prewarm.task is not None:
                    try:
                        lk_session = await prewarm.task
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning("[%s] Prewarm task failed; falling back to fresh session: %s", call_id, exc)
                        lk_session = None

                if lk_session is None:
                    if prewarm is not None:
                        await self._cleanup_prewarm(prewarm, delete_room=True)
                    metadata = self._build_room_metadata(
                        call_id=call_id,
                        direction=direction,
                        remote_number=remote_number,
                        contact_name=contact_name,
                        purpose=purpose,
                        context=context,
                        prewarm=False,
                        persona_mode=persona_mode,
                        caller_identity=caller_identity,
                        transport=transport_kind,
                        language=language,
                        target_name=target_name,
                        ivr_mode=ivr_mode,
                        preset_digits=preset_digits,
                        whisper_instruction=whisper_instruction,
                    )
                    lk_session = await self.connector.create_session(
                        room_name=room_name,
                        metadata=metadata,
                        agent_name=self.config.gateway.agent_name,
                    )
                    ctx.lk_session = lk_session
                    await self._connect_lk_session(lk_session)
                else:
                    ctx.lk_session = lk_session
                    await lk_session.send_control({"type": "call_active", "call_id": call_id})

                ctx.downlink_task = asyncio.create_task(self._pump_downlink_to_livekit(ctx))
                ctx.timeout_task = asyncio.create_task(self._max_duration_watchdog(ctx))
                ctx.telemetry_task = asyncio.create_task(self._audio_telemetry_logger(ctx))
            except Exception as exc:
                logger.exception("Failed to attach LiveKit session for call %s: %s", call_id, exc)
                if prewarm is not None and ctx.lk_session is None:
                    await self._cleanup_prewarm(prewarm, delete_room=True)
                await self._teardown_locked(end_reason=f"setup_error:{exc}")

    async def _on_agent_uplink_pcm(self, pcm: bytes) -> None:
        ctx = self._active_call
        if ctx is not None and not ctx.closing:
            ctx.uplink_stats.record(pcm)
            if ctx.aec is not None:
                ctx.aec.feed_far_end(pcm)
            await self.phone.send_uplink_pcm(pcm)

    async def _on_agent_flush_uplink(self) -> None:
        ctx = self._active_call
        if ctx is not None:
            if ctx.aec is not None:
                ctx.aec.reset_far_end()
            await self.phone.flush_uplink()

    async def _on_agent_end_call(self, reason: str) -> None:
        logger.info("Agent requested end_call (%s)", reason)
        await self.hangup_current_call(end_reason=f"agent_end_call:{reason}")

    def _resolve_sms_lk_session(self) -> LiveKitSession | None:
        if self._active_call is not None and self._active_call.lk_session is not None:
            return self._active_call.lk_session
        if self._prewarm is not None and self._prewarm.lk_session is not None:
            return self._prewarm.lk_session
        return None

    async def _publish_sms_result(
        self,
        lk_session: LiveKitSession | None,
        *,
        call_id: str,
        request_id: str,
        ok: bool,
        error: str = "",
    ) -> None:
        if lk_session is None:
            return
        payload = {
            "type": "send_sms_result",
            "call_id": call_id,
            "request_id": request_id,
            "ok": bool(ok),
            "error": "" if ok else str(error or ""),
        }
        try:
            await lk_session.send_control(payload)
        except Exception as exc:
            logger.warning(
                "[%s] Failed to publish send_sms_result (request_id=%s): %s",
                call_id,
                request_id,
                exc,
            )

    async def _on_agent_send_sms(self, call_id: str, text: str, request_id: str = "") -> dict[str, Any]:
        lk_session = self._resolve_sms_lk_session()
        result: dict[str, Any]
        try:
            clean_text = (text or "").strip()
            if not clean_text:
                result = {"ok": False, "error": "empty_text"}
            else:
                async with self._sms_lock:
                    lk_session = self._resolve_sms_lk_session() or lk_session
                    ctx = self._active_call
                    if not self.config.sms.enabled:
                        result = {"ok": False, "error": "sms_disabled"}
                    elif not self.config.sms.allow_agent_tool_send:
                        result = {"ok": False, "error": "agent_tool_send_disabled"}
                    elif ctx is None or ctx.closing:
                        result = {"ok": False, "error": "no_active_call"}
                    elif not call_id or call_id != ctx.call_id:
                        logger.warning(
                            "Ignoring call-control send_sms for mismatched call_id=%s (active=%s)",
                            call_id,
                            ctx.call_id,
                        )
                        result = {"ok": False, "error": "call_id_mismatch"}
                    else:
                        norm_number = normalize_phone_number(ctx.remote_number) or ctx.remote_number.strip()
                        if not norm_number:
                            result = {"ok": False, "error": "missing_active_caller_number"}
                        elif ctx.agent_sms_sent >= self.config.sms.max_agent_sms_per_call:
                            logger.warning(
                                "[%s] Blocked agent send_sms: max_agent_sms_per_call=%d reached",
                                ctx.call_id,
                                self.config.sms.max_agent_sms_per_call,
                            )
                            result = {"ok": False, "error": "max_agent_sms_per_call_exceeded"}
                        else:
                            cutoff = datetime.now(timezone.utc) - timedelta(hours=1)
                            hourly_sent = await self.store.count_outbound_sms_since(cutoff)
                            if hourly_sent >= self.config.sms.max_outbound_per_hour:
                                logger.warning(
                                    "[%s] Blocked agent send_sms: max_outbound_per_hour=%d reached",
                                    ctx.call_id,
                                    self.config.sms.max_outbound_per_hour,
                                )
                                result = {"ok": False, "error": "max_outbound_per_hour_exceeded"}
                            else:
                                try:
                                    bridge_res = await self.phone.send_sms(norm_number, clean_text)
                                    send_ok = bool(bridge_res.get("ok", True))
                                    err_msg = str(bridge_res.get("error") or "")
                                    if not send_ok and not err_msg:
                                        err_msg = "sms_send_failed"
                                except Exception as exc:
                                    bridge_res = {"ok": False, "error": str(exc)}
                                    send_ok = False
                                    err_msg = str(exc) or type(exc).__name__

                                status = "sent" if send_ok else "failed"
                                policy_reason = "agent_call_tool" if send_ok else f"send_error:{err_msg}"
                                record = await self.store.record_sms(
                                    direction="outbound",
                                    remote_number=norm_number,
                                    contact_name=ctx.contact_name,
                                    body=clean_text,
                                    status=status,
                                    policy_reason=policy_reason,
                                    related_call_id=ctx.call_id,
                                )
                                if send_ok:
                                    ctx.agent_sms_sent += 1
                                    logger.info(
                                        "[call agent SMS 발신(통화중)] call=%s -> %s: %s",
                                        ctx.call_id,
                                        norm_number,
                                        clean_text,
                                    )
                                else:
                                    logger.warning(
                                        "[%s] In-call SMS send failed to %s: %s",
                                        ctx.call_id,
                                        norm_number,
                                        err_msg,
                                    )
                                result = {
                                    "ok": send_ok,
                                    "error": "" if send_ok else err_msg,
                                    "message": record.model_dump(),
                                    "bridge_response": bridge_res,
                                }
        except Exception as exc:
            logger.exception("[%s] Unexpected error in _on_agent_send_sms: %s", call_id, exc)
            result = {"ok": False, "error": str(exc) or type(exc).__name__}

        await self._publish_sms_result(
            lk_session,
            call_id=call_id,
            request_id=request_id,
            ok=bool(result.get("ok")),
            error=str(result.get("error") or ""),
        )
        return result

    async def _handle_sms_event(self, event: SmsEvent) -> None:
        async with self._sms_lock:
            if await self.store.has_bridge_sms_id(event.id):
                logger.debug("Skipping duplicate bridge_sms_id=%s", event.id)
                return

            norm_number = normalize_phone_number(event.number) or event.number.strip()
            should_reply, reason = should_reply_inbound_sms(
                self.config.sms,
                event.number,
                body=event.body,
                contact_name=event.contact_name,
            )
            if should_reply:
                cutoff = datetime.now(timezone.utc) - timedelta(hours=1)
                hourly_total = await self.store.count_outbound_sms_since(cutoff)
                if hourly_total >= self.config.sms.max_outbound_per_hour:
                    should_reply = False
                    reason = "rate_limit_hourly_total"
                else:
                    sender_replies = await self.store.count_replies_to_sender_since(norm_number, cutoff)
                    if sender_replies >= self.config.sms.max_replies_per_sender_per_hour:
                        should_reply = False
                        reason = "rate_limit_sender_hourly"

            try:
                inbound_rec = await self.store.record_sms(
                    bridge_sms_id=event.id,
                    direction="inbound",
                    remote_number=norm_number or event.number,
                    contact_name=event.contact_name,
                    body=event.body,
                    status="received" if should_reply else "ignored",
                    policy_reason=reason,
                )
            except aiosqlite.IntegrityError:
                logger.debug("Duplicate bridge_sms_id=%s ignored on insert", event.id)
                return

            if not should_reply:
                logger.info(
                    "Inbound SMS ignored (%s) id=%s from=%s",
                    reason,
                    event.id,
                    norm_number or event.number,
                )
                return

            history = await self.store.list_sms_conversation(norm_number, limit=10)
            try:
                reply_text = await self.sms_responder.generate_reply(
                    incoming_body=event.body,
                    history=history,
                    sender_number=norm_number,
                    contact_name=event.contact_name,
                    current_sms_id=inbound_rec.id,
                    model=self.config.sms.reply_llm_model,
                )
            except Exception as exc:
                logger.warning("SMS responder failed for bridge_sms_id=%s: %s", event.id, exc)
                return

            reply_text = (reply_text or "").strip()
            if not reply_text:
                logger.warning("SMS responder returned empty reply for bridge_sms_id=%s", event.id)
                return

            try:
                bridge_res = await self.phone.send_sms(norm_number, reply_text)
                send_ok = bool(bridge_res.get("ok", True))
                err_msg = str(bridge_res.get("error") or "")
            except Exception as exc:
                send_ok = False
                err_msg = str(exc)

            outbound_rec = await self.store.record_sms(
                direction="outbound",
                remote_number=norm_number,
                contact_name=event.contact_name,
                body=reply_text,
                status="sent" if send_ok else "failed",
                policy_reason=reason if send_ok else f"send_error:{err_msg}",
                reply_to_sms_id=inbound_rec.id,
            )
            if send_ok:
                logger.info(
                    "[call agent SMS 자동응대] %s (sms_id=%s -> reply_id=%s): %s",
                    norm_number,
                    inbound_rec.id,
                    outbound_rec.id,
                    reply_text,
                )
            else:
                logger.warning("Failed sending auto-reply SMS to %s: %s", norm_number, err_msg)

    async def send_outbound_sms(
        self,
        *,
        phone_number: str,
        text: str,
        related_call_id: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if not self.config.sms.enabled:
            return 403, {"ok": False, "error": "sms_disabled"}
        norm_number = normalize_phone_number(phone_number) or phone_number.strip()
        clean_text = (text or "").strip()
        if not norm_number or not clean_text:
            return 400, {"ok": False, "error": "phone_number and text are required"}

        async with self._sms_lock:
            cutoff = datetime.now(timezone.utc) - timedelta(hours=1)
            hourly_total = await self.store.count_outbound_sms_since(cutoff)
            if hourly_total >= self.config.sms.max_outbound_per_hour:
                return 429, {"ok": False, "error": "max_outbound_per_hour_exceeded"}

            try:
                bridge_res = await self.phone.send_sms(norm_number, clean_text)
                send_ok = bool(bridge_res.get("ok", True))
                err_msg = str(bridge_res.get("error") or "")
            except Exception as exc:
                bridge_res = {"ok": False, "error": str(exc)}
                send_ok = False
                err_msg = str(exc)

            rec = await self.store.record_sms(
                direction="outbound",
                remote_number=norm_number,
                body=clean_text,
                status="sent" if send_ok else "failed",
                policy_reason="manual_api" if send_ok else f"send_error:{err_msg}",
                related_call_id=related_call_id,
            )
            if send_ok:
                logger.info("[call agent SMS 발송] -> %s: %s", norm_number, clean_text)
                return 200, {"ok": True, "message": rec.model_dump(), "bridge_response": bridge_res}
            return 502, {
                "ok": False,
                "error": err_msg or "sms_send_failed",
                "message": rec.model_dump(),
                "bridge_response": bridge_res,
            }

    async def _pump_downlink_to_livekit(self, ctx: ActiveCallContext) -> None:
        try:
            async for frame in self.phone.downlink_frames():
                if ctx.closing or ctx.lk_session is None:
                    break
                ctx.downlink_stats.record(frame)
                out_frame = ctx.aec.process_near_end(frame) if ctx.aec is not None else frame
                if out_frame:
                    await ctx.lk_session.send_downlink_pcm(out_frame)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Downlink pump stopped for %s: %s", ctx.call_id, exc)

    async def _audio_telemetry_logger(self, ctx: ActiveCallContext) -> None:
        try:
            while self._active_call is ctx and not ctx.closing:
                await asyncio.sleep(self._telemetry_interval_sec)
                if self._active_call is not ctx or ctx.closing:
                    break
                up = ctx.uplink_stats
                dn = ctx.downlink_stats
                logger.info(
                    "[%s] Audio telemetry: uplink(frames=%d, nonzero=%d, max_rms=%.6f, peak=%d) "
                    "downlink(frames=%d, nonzero=%d, max_rms=%.6f, peak=%d)",
                    ctx.call_id,
                    up.frames,
                    up.nonzero_frames,
                    up.max_rms,
                    up.peak,
                    dn.frames,
                    dn.nonzero_frames,
                    dn.max_rms,
                    dn.peak,
                )
        except asyncio.CancelledError:
            raise

    async def _max_duration_watchdog(self, ctx: ActiveCallContext) -> None:
        try:
            await asyncio.sleep(ctx.max_duration_sec)
            if self._active_call is ctx and not ctx.closing:
                logger.warning("Call %s reached max duration (%ds); hanging up", ctx.call_id, ctx.max_duration_sec)
                await self.hangup_current_call(end_reason="max_duration_timeout")
        except asyncio.CancelledError:
            raise

    async def _check_android_bridge_ready(self) -> str:
        try:
            health = await self.phone.health()
        except Exception as exc:
            logger.warning("Android bridge health check failed: %s", exc)
            return "android_bridge_unavailable"
        if isinstance(health, dict) and health.get("status") == "ok":
            return ""
        return "android_bridge_unavailable"

    async def _start_sip_outbound_call(
        self,
        *,
        call_id: str,
        room_name: str,
        e164_number: str,
        purpose: str,
        context: str,
        max_duration_sec: int,
        persona_mode: PersonaMode,
        caller_identity: str,
        policy_reason: str,
        route_reason: str,
        language: str,
        target_name: str,
        ivr_mode: str,
        preset_digits: list[str],
        whisper_instruction: str,
    ) -> dict[str, Any]:
        ctx = ActiveCallContext(
            call_id=call_id,
            direction="outbound",
            remote_number=e164_number,
            status="dialing",
            contact_name=target_name,
            purpose=purpose,
            context=context,
            room_name=room_name,
            max_duration_sec=max_duration_sec,
            persona_mode=persona_mode,
            caller_identity=caller_identity,
            transport="sip",
            language=language,
            target_name=target_name,
            ivr_mode=ivr_mode,
            preset_digits=list(preset_digits),
            whisper_instruction=whisper_instruction,
        )
        self._active_call = ctx
        try:
            await self.store.create_call(
                CallRecord(
                    call_id=call_id,
                    direction="outbound",
                    remote_number=e164_number,
                    contact_name=target_name,
                    purpose=purpose,
                    context=context,
                    status="dialing",
                    policy_reason=policy_reason,
                    room_name=room_name,
                    transport="sip",
                    language=language,
                    target_name=target_name,
                )
            )
        except BaseException:
            self._active_call = None
            raise
        metadata = self._build_room_metadata(
            call_id=call_id,
            direction="outbound",
            remote_number=e164_number,
            contact_name=target_name,
            purpose=purpose,
            context=context,
            prewarm=False,
            persona_mode=persona_mode,
            caller_identity=caller_identity,
            transport="sip",
            language=language,
            target_name=target_name,
            ivr_mode=ivr_mode,
            preset_digits=preset_digits,
            whisper_instruction=whisper_instruction,
        )
        if ctx.closing or self._active_call is not ctx:
            return {"call_id": call_id, "transport": "sip", "status": "canceled"}
        ctx.sip_task = asyncio.create_task(self._run_sip_outbound_call(ctx, metadata))
        return {
            "call_id": call_id,
            "room_name": room_name,
            "phone_number": e164_number,
            "e164_number": e164_number,
            "transport": "sip",
            "route_reason": route_reason,
            "language": language,
            "target_name": target_name,
            "ivr_mode": ivr_mode,
            "preset_digits": list(preset_digits),
            "whisper_instruction": whisper_instruction,
            "persona_mode": persona_mode,
            "caller_identity": caller_identity,
            "status": "dialing",
        }

    async def _run_sip_outbound_call(
        self,
        ctx: ActiveCallContext,
        metadata: dict[str, Any],
    ) -> None:
        try:
            await self.sip_transport.create_room_and_dispatch(
                room_name=ctx.room_name,
                metadata=metadata,
                agent_name=self.config.gateway.agent_name,
            )
            result = await self.sip_transport.create_participant(
                room_name=ctx.room_name,
                call_to=ctx.remote_number,
                participant_identity="sip-callee",
                participant_name=ctx.target_name or ctx.contact_name or "callee",
                participant_metadata={"call_id": ctx.call_id, "transport": "sip"},
                max_duration_sec=ctx.max_duration_sec,
                ringing_timeout_sec=self.config.sip.ringing_timeout_sec,
            )
            ctx.sip_status = int(result.get("sip_status", 200))
            ctx.sip_call_id = str(result.get("sip_call_id") or "")
            ctx.started_monotonic = time.monotonic()
            ctx.status = "active"
            await self.store.update_call(
                ctx.call_id,
                status="active",
                sip_status=ctx.sip_status,
            )
            logger.info(
                "[%s] SIP outbound call answered (room=%s, sip_status=%s)",
                ctx.call_id,
                ctx.room_name,
                ctx.sip_status,
            )
            ctx.sip_watcher_task = asyncio.create_task(self._sip_completion_watcher(ctx))
        except asyncio.CancelledError:
            raise
        except SipCallError as exc:
            ctx.sip_status = int(exc.sip_status or 480)
            logger.warning(
                "[%s] SIP outbound call failed: sip_status=%s",
                ctx.call_id,
                ctx.sip_status,
            )
            await self._teardown_sip_call(ctx, end_reason=f"sip_error:{ctx.sip_status}")
        except Exception as exc:
            ctx.sip_status = ctx.sip_status or 480
            logger.warning("[%s] SIP setup failed: %s", ctx.call_id, type(exc).__name__)
            await self._teardown_sip_call(ctx, end_reason="sip_setup_error")

    async def _sip_completion_watcher(self, ctx: ActiveCallContext) -> None:
        deadline = time.monotonic() + ctx.max_duration_sec + 15
        try:
            while self._active_call is ctx and not ctx.closing:
                await asyncio.sleep(0.25)
                if self._active_call is not ctx or ctx.closing:
                    break
                rec = await self.store.get_call(ctx.call_id)
                if rec is not None and rec.status in ("completed", "failed", "timed_out", "canceled"):
                    await self._teardown_sip_call(ctx, end_reason="worker_completed")
                    return
                if time.monotonic() >= deadline:
                    logger.warning(
                        "[%s] SIP call reached max duration (%ds); tearing down",
                        ctx.call_id,
                        ctx.max_duration_sec,
                    )
                    await self._teardown_sip_call(ctx, end_reason="max_duration_timeout")
                    return
        except asyncio.CancelledError:
            raise

    async def _teardown_sip_call(
        self,
        ctx: ActiveCallContext | None = None,
        *,
        end_reason: str = "hangup_requested",
    ) -> None:
        target = ctx if ctx is not None else self._active_call
        if target is None or target.closing:
            return
        target.closing = True
        current = asyncio.current_task()
        for task in (target.sip_watcher_task, target.sip_task):
            if task is not None and task is not current:
                if not task.done():
                    task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
        try:
            duration_sec = (
                round(time.monotonic() - target.started_monotonic, 2)
                if target.status == "active" else 0.0
            )
            ended_at_iso = utc_now_iso()
            try:
                existing = await self.store.get_call(target.call_id)
                already_final = existing is not None and existing.status not in (
                    "initiated",
                    "dialing",
                    "active",
                )
                if end_reason == "max_duration_timeout":
                    final_status = "timed_out"
                elif end_reason in ("hangup_requested", "http_api_hangup", "user_canceled"):
                    final_status = "canceled"
                elif end_reason.startswith("sip_error") or end_reason.startswith("sip_setup"):
                    final_status = "failed"
                else:
                    final_status = "completed"

                if already_final:
                    await self.store.update_call(target.call_id, sip_status=target.sip_status)
                else:
                    await self.store.update_call(
                        target.call_id,
                        status=final_status,
                        result_status="uncertain",
                        ended_at=ended_at_iso,
                        duration_sec=duration_sec,
                        sip_status=target.sip_status,
                    )
            finally:
                await self.sip_transport.delete_room(target.room_name)
            if not already_final:
                summary_text = f"발신 통화 종료 ({end_reason}, {duration_sec:.1f}초)."
                await self.store.update_call(target.call_id, summary=summary_text)
                started_at_iso = existing.started_at if existing is not None else ended_at_iso
                payload = CallSummaryPayload(
                    call_id=target.call_id,
                    direction="outbound",
                    remote_number=target.remote_number,
                    contact_name=target.contact_name,
                    purpose=target.purpose,
                    status=final_status,
                    started_at=started_at_iso,
                    ended_at=ended_at_iso,
                    duration_sec=duration_sec,
                    summary=summary_text,
                    intake_fields=IntakeFields(callback_number=target.remote_number or None),
                    follow_up_needed=final_status in ("failed", "timed_out"),
                    transcript=await self.store.get_turns(target.call_id),
                )
                await deliver_admin_webhook(self.store, self.config.notifier, payload)
                if self.notifier is not None:
                    await self.notifier.notify(payload)
        except Exception as exc:
            logger.warning("[%s] SIP teardown persistence error: %s", target.call_id, type(exc).__name__)
        finally:
            if self._active_call is target:
                self._active_call = None

    async def initiate_outbound_call(
        self,
        *,
        phone_number: str,
        purpose: str,
        context: str = "",
        max_duration_sec: int | None = None,
        persona_mode: PersonaMode | None = None,
        caller_identity: str = "",
        dry_run: bool = False,
        transport: str = "auto",
        language: str | None = None,
        target_name: str = "",
        ivr_mode: str = "auto",
        preset_digits: list[str] | None = None,
        whisper_instruction: str = "",
    ) -> dict[str, Any]:
        eff_mode: PersonaMode = persona_mode or self.config.outbound.default_persona_mode
        if eff_mode not in ("organization", "personal"):
            raise ValueError(f"Unsupported persona_mode: {eff_mode!r}")

        clean_identity = (caller_identity or "").strip()
        if not (phone_number or "").strip():
            raise ValueError("phone_number must not be empty")

        requested_transport = (transport or "auto").strip().lower()
        if requested_transport not in ("auto", "android", "sip"):
            raise ValueError(f"Unsupported transport: {transport!r}")
        ivr_mode_norm = (ivr_mode or "auto").strip().lower()
        if ivr_mode_norm not in ("auto", "guided", "preset"):
            raise ValueError(f"Unsupported ivr_mode: {ivr_mode!r}")
        clean_target_name = (target_name or "").strip()
        whisper = (whisper_instruction or "").strip()
        preset_list = [str(d).strip() for d in (preset_digits or []) if str(d).strip()]
        for digit in preset_list:
            dtmf_code_for_digit(digit)

        e164_number = normalize_e164(phone_number)
        allowed, policy_reason = should_allow_outbound(self.config.outbound, phone_number)
        if allowed and e164_number.startswith("+"):
            allowed, policy_reason = should_allow_outbound(self.config.outbound, e164_number)
        if not allowed:
            raise OutboundPolicyError(policy_reason, status_code=403)

        route, route_reason = route_transport(
            phone_number,
            requested=requested_transport,
            default=self.config.outbound.transport_default,
        )
        norm_number = e164_number
        if route == "android":
            if e164_number.startswith("+82"):
                norm_number = normalize_phone_number(e164_number)
            elif not phone_number.strip().startswith(("+", "00")):
                norm_number = normalize_phone_number(phone_number)
            guard = PreDialGuard().check(e164_number, dry_run=True, android_domestic=True)
            if not guard.allowed:
                raise OutboundPolicyError(guard.rule_triggered or "safety_blocked", status_code=403)
        eff_language = resolve_language(language, e164_number)

        sip_guard: PreDialGuard | None = None
        guard_result = None
        detected_country = ""
        if route == "sip":
            detected_country = detect_country(e164_number)
            allowed_countries = {c.upper() for c in self.config.sip.allow_countries}
            if detected_country not in allowed_countries:
                raise OutboundPolicyError("sip_country_not_allowed", status_code=403)
            sip_dry_run = bool(dry_run) or bool(self.config.sip.dry_run)
            sip_guard = PreDialGuard(
                allowlist=self.config.sip.allowlist,
                max_duration_sec=self.config.sip.max_duration_sec,
                max_calls_per_hour=self.config.sip.max_calls_per_hour,
            )
            guard_result = sip_guard.check(
                e164_number,
                country=detected_country,
                dry_run=sip_dry_run,
                consume_quota=False,
            )
            if not guard_result.allowed:
                raise OutboundPolicyError(
                    guard_result.rule_triggered or "sip_safety_blocked",
                    status_code=403,
                )

        cutoff = datetime.now(timezone.utc) - timedelta(hours=1)
        hourly_used = await self.store.count_outbound_calls_since(cutoff)
        if hourly_used >= self.config.outbound.max_calls_per_hour:
            raise OutboundPolicyError("max_outbound_calls_per_hour_exceeded", status_code=429)

        sip_hourly_used = 0
        if route == "sip":
            sip_hourly_used = await self.store.count_outbound_calls_since(cutoff, transport="sip")
            if sip_hourly_used >= self.config.sip.max_calls_per_hour:
                raise OutboundPolicyError("sip_max_calls_per_hour_exceeded", status_code=429)

        transport_duration_limit = (
            min(self.config.sip.max_duration_sec, self.config.outbound.max_call_duration_sec)
            if route == "sip"
            else self.config.outbound.max_call_duration_sec
        )
        if max_duration_sec is None:
            duration_limit = transport_duration_limit
        else:
            parsed_dur = int(max_duration_sec)
            if parsed_dur <= 0:
                raise ValueError("max_duration_sec must be positive")
            duration_limit = min(parsed_dur, transport_duration_limit)

        if eff_mode == "personal":
            intro_preview = (
                f"안녕하세요, {clean_identity} 대신 연락드린 AI 비서입니다."
                if clean_identity
                else self.config.personal_persona.default_intro
            )
        else:
            intro_preview = self.config.persona.outbound_intro

        effective_dry_run = bool(dry_run) or (route == "sip" and bool(self.config.sip.dry_run))
        if effective_dry_run:
            plan_payload: dict[str, Any] = {
                "dry_run": True,
                "allowed": True,
                "policy_reason": policy_reason,
                "phone_number": norm_number,
                "e164_number": e164_number,
                "transport": route,
                "route_reason": route_reason,
                "language": eff_language,
                "target_name": clean_target_name,
                "ivr_mode": ivr_mode_norm,
                "preset_digits": preset_list,
                "whisper_instruction": whisper,
                "persona_mode": eff_mode,
                "caller_identity": clean_identity,
                "purpose": purpose,
                "context": context,
                "max_duration_sec": duration_limit,
                "hourly_used": hourly_used,
                "hourly_limit": self.config.outbound.max_calls_per_hour,
                "intro_preview": intro_preview,
            }
            if route == "sip":
                sip_plan = self.sip_transport.dry_run_plan(
                    call_to=e164_number,
                    room_name="(plan)",
                    max_duration_sec=duration_limit,
                    target_name=clean_target_name,
                    language=eff_language,
                )
                sip_plan["safety_allowed"] = bool(guard_result and guard_result.allowed)
                sip_plan["safety_reason"] = guard_result.reason if guard_result else ""
                plan_payload["sip"] = sip_plan
                plan_payload["country_hint"] = detected_country
                plan_payload["sip_hourly_used"] = sip_hourly_used
                plan_payload["sip_hourly_limit"] = self.config.sip.max_calls_per_hour
            return plan_payload

        if route == "android":
            android_problem = await self._check_android_bridge_ready()
            if android_problem:
                raise OutboundPolicyError(android_problem, status_code=409)
        else:
            preflight = self.sip_transport.preflight()
            if not (self.config.sip.enabled and preflight.get("configured")):
                raise OutboundPolicyError("sip_not_configured", status_code=409)

        if self._active_call is not None or self._pending_outbound is not None:
            raise RuntimeError("Another call is already active or dialing")

        call_id = f"out-{uuid.uuid4().hex[:10]}"
        room_name = f"call-{call_id}"

        if route == "sip":
            return await self._start_sip_outbound_call(
                call_id=call_id,
                room_name=room_name,
                e164_number=e164_number,
                purpose=purpose,
                context=context,
                max_duration_sec=duration_limit,
                persona_mode=eff_mode,
                caller_identity=clean_identity,
                policy_reason=policy_reason,
                route_reason=route_reason,
                language=eff_language,
                target_name=clean_target_name,
                ivr_mode=ivr_mode_norm,
                preset_digits=preset_list,
                whisper_instruction=whisper,
            )

        pending = PendingOutboundCall(
            call_id=call_id,
            phone_number=norm_number,
            purpose=purpose,
            context=context,
            max_duration_sec=duration_limit,
            room_name=room_name,
            persona_mode=eff_mode,
            caller_identity=clean_identity,
            policy_reason=policy_reason,
            transport=route,
            language=eff_language,
            target_name=clean_target_name,
            ivr_mode=ivr_mode_norm,
            preset_digits=preset_list,
            whisper_instruction=whisper,
        )
        self._pending_outbound = pending
        await self.store.create_call(
            CallRecord(
                call_id=call_id,
                direction="outbound",
                remote_number=norm_number,
                contact_name=clean_target_name,
                purpose=purpose,
                context=context,
                status="dialing",
                policy_reason=policy_reason,
                room_name=pending.room_name,
                transport=route,
                language=eff_language,
                target_name=clean_target_name,
            )
        )
        await self._cleanup_prewarm(delete_room=True)
        prewarm = self._start_prewarm(
            call_id=call_id,
            direction="outbound",
            remote_number=norm_number,
            contact_name="",
            purpose=purpose,
            context=context,
            room_name=pending.room_name,
            persona_mode=eff_mode,
            caller_identity=clean_identity,
            transport=route,
            language=eff_language,
            target_name=clean_target_name,
            ivr_mode=ivr_mode_norm,
            preset_digits=preset_list,
            whisper_instruction=whisper,
        )
        try:
            dial_result = await self.phone.dial(norm_number)
        except Exception:
            if self._pending_outbound is pending:
                self._pending_outbound = None
            await self._cleanup_prewarm(prewarm, delete_room=True)
            await self.store.update_call(call_id, status="dial_failed", ended_at=utc_now_iso(), duration_sec=0.0)
            raise
        return {
            "call_id": call_id,
            "room_name": pending.room_name,
            "phone_number": norm_number,
            "e164_number": e164_number,
            "transport": route,
            "route_reason": route_reason,
            "language": eff_language,
            "target_name": clean_target_name,
            "ivr_mode": ivr_mode_norm,
            "preset_digits": preset_list,
            "whisper_instruction": whisper,
            "persona_mode": eff_mode,
            "caller_identity": clean_identity,
            "status": "dialing",
            "dial_result": dial_result,
        }

    async def hangup_current_call(self, *, end_reason: str = "hangup_requested") -> dict[str, Any]:
        self._cancel_ring_answer()
        active_sip = self._active_call
        if active_sip is not None and active_sip.transport == "sip":
            await self._teardown_sip_call(active_sip, end_reason=end_reason)
            return {
                "ok": True,
                "had_active_call": True,
                "call_id": active_sip.call_id,
                "transport": "sip",
                "reason": end_reason,
                "phone_response": {"ok": True, "transport": "sip"},
            }
        had_pending = self._pending_outbound is not None or self._prewarm is not None
        if self._pending_outbound is not None:
            pending = self._pending_outbound
            self._pending_outbound = None
            await self.store.update_call(
                pending.call_id,
                status="canceled",
                ended_at=utc_now_iso(),
                duration_sec=0.0,
            )
        await self._cleanup_prewarm(delete_room=True)
        active = self._active_call
        try:
            hangup_res = await self.phone.hangup()
        finally:
            await self._teardown_active_call(end_reason=end_reason)
        return {
            "ok": True,
            "had_active_call": active is not None or had_pending,
            "call_id": active.call_id if active is not None else None,
            "reason": end_reason,
            "phone_response": hangup_res,
        }

    async def _teardown_active_call(self, *, end_reason: str) -> None:
        async with self._call_lock:
            await self._teardown_locked(end_reason=end_reason)

    async def _teardown_locked(self, *, end_reason: str) -> None:
        ctx = self._active_call
        if ctx is None or ctx.closing:
            return
        ctx.closing = True
        current_task = asyncio.current_task()

        try:
            if ctx.timeout_task is not None and ctx.timeout_task is not current_task:
                ctx.timeout_task.cancel()
                try:
                    await ctx.timeout_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass

            if ctx.telemetry_task is not None and ctx.telemetry_task is not current_task:
                ctx.telemetry_task.cancel()
                try:
                    await ctx.telemetry_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass

            if ctx.downlink_task is not None and ctx.downlink_task is not current_task:
                ctx.downlink_task.cancel()
                try:
                    await ctx.downlink_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass

            if ctx.lk_session is not None:
                try:
                    await ctx.lk_session.close()
                except Exception as exc:
                    logger.warning("Error closing LiveKit session: %s", exc)

            try:
                await self.phone.stop_audio_stream()
            except Exception as exc:
                logger.warning("Error stopping audio stream: %s", exc)

            if self.config.bridge.mute_mic_during_call:
                try:
                    await self.phone.set_mute(False)
                except Exception as exc:
                    logger.warning("Error unmuting Android phone mic: %s", exc)

            duration_sec = round(time.monotonic() - ctx.started_monotonic, 2)
            up = ctx.uplink_stats
            dn = ctx.downlink_stats
            aec_enabled = ctx.aec is not None
            aec_in_rms = ctx.aec.near_in_max_rms if ctx.aec is not None else 0.0
            aec_out_rms = ctx.aec.near_out_max_rms if ctx.aec is not None else 0.0
            logger.info(
                "[%s] Call audio summary (%s, %.2fs): uplink(frames=%d, nonzero=%d, max_rms=%.6f, peak=%d) "
                "downlink(frames=%d, nonzero=%d, max_rms=%.6f, peak=%d) "
                "aec(aec_enabled=%s, near_in_max_rms=%.6f, near_out_max_rms=%.6f)",
                ctx.call_id,
                end_reason,
                duration_sec,
                up.frames,
                up.nonzero_frames,
                up.max_rms,
                up.peak,
                dn.frames,
                dn.nonzero_frames,
                dn.max_rms,
                dn.peak,
                aec_enabled,
                aec_in_rms,
                aec_out_rms,
            )
            ended_at_iso = utc_now_iso()
            final_status = "timed_out" if end_reason == "max_duration_timeout" else "completed"
            if end_reason.startswith("setup_error"):
                final_status = "failed"

            existing = await self.store.get_call(ctx.call_id)
            turns = await self.store.get_turns(ctx.call_id)
            fallback_summary = ""
            if existing is not None and not existing.summary:
                fallback_summary = (
                    f"{'수신' if ctx.direction == 'inbound' else '발신'} 통화 종료 ({end_reason}, {duration_sec:.1f}초)."
                )
            await self.store.update_call(
                ctx.call_id,
                status=final_status,
                ended_at=ended_at_iso,
                duration_sec=duration_sec,
                summary=fallback_summary if fallback_summary else None,
            )

            if fallback_summary:
                started_at_iso = existing.started_at if existing is not None else ended_at_iso
                summary_payload = CallSummaryPayload(
                    call_id=ctx.call_id,
                    direction=ctx.direction,
                    remote_number=ctx.remote_number,
                    contact_name=ctx.contact_name,
                    purpose=ctx.purpose,
                    status=final_status,
                    started_at=started_at_iso,
                    ended_at=ended_at_iso,
                    duration_sec=duration_sec,
                    summary=fallback_summary,
                    intake_fields=IntakeFields(callback_number=ctx.remote_number or None),
                    follow_up_needed=bool(turns),
                    transcript=turns,
                )
                await deliver_admin_webhook(self.store, self.config.notifier, summary_payload)
                if self.notifier is not None:
                    await self.notifier.notify(summary_payload)
        finally:
            if self._active_call is ctx:
                self._active_call = None

    def get_status_snapshot(self) -> dict[str, Any]:
        active = self._active_call
        pending = self._pending_outbound
        return {
            "active": active is not None,
            "pending_outbound": pending.call_id if pending is not None else None,
            "call": (
                {
                    "call_id": active.call_id,
                    "direction": active.direction,
                    "remote_number": active.remote_number,
                    "contact_name": active.contact_name,
                    "purpose": active.purpose,
                    "room_name": active.room_name,
                    "transport": active.transport,
                    "language": active.language,
                    "target_name": active.target_name,
                    "sip_status": active.sip_status,
                    "elapsed_sec": round(time.monotonic() - active.started_monotonic, 2),
                    "max_duration_sec": active.max_duration_sec,
                    "audio_telemetry": {
                        "uplink": active.uplink_stats.as_dict(),
                        "downlink": active.downlink_stats.as_dict(),
                        "aec": active.aec.stats_dict() if active.aec is not None else None,
                    },
                }
                if active is not None
                else None
            ),
            "inbound_policy": self.config.inbound.model_dump(),
            "outbound_policy": self.config.outbound.model_dump(),
            "sip_policy": self.config.sip.model_dump(),
            "sms_policy": self.config.sms.model_dump(),
        }

    # ---- Local HTTP Control API (127.0.0.1:18780) ----

    def build_http_app(self) -> web.Application:
        @web.middleware
        async def _auth_middleware(
            request: web.Request,
            handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
        ) -> web.StreamResponse:
            token = self.config.gateway.auth_token
            if token:
                auth_header = request.headers.get("Authorization", "")
                if not hmac.compare_digest(auth_header, f"Bearer {token}"):
                    return web.json_response({"error": "unauthorized"}, status=401)
            return await handler(request)

        app = web.Application(middlewares=[_auth_middleware])
        app.router.add_get("/health", self._http_health)
        app.router.add_post("/calls/outbound", self._http_outbound)
        app.router.add_post("/calls/fallback", self._http_fallback)
        app.router.add_get("/calls/status", self._http_status)
        app.router.add_post("/calls/hangup", self._http_hangup)
        app.router.add_post("/calls/{call_id}/dtmf", self._http_dtmf)
        app.router.add_post("/calls/{call_id}/whisper", self._http_whisper)
        app.router.add_get("/calls/{call_id}/result", self._http_call_result)
        app.router.add_post("/calls/test-tone", self._http_test_tone)
        app.router.add_post("/calls/audio-params", self._http_audio_params)
        app.router.add_get("/calls/recent", self._http_recent)
        app.router.add_get("/calls/{call_id}", self._http_detail)
        app.router.add_get("/policies", self._http_policies)
        app.router.add_get("/policy/inbound", self._http_get_policy)
        app.router.add_put("/policy/inbound", self._http_set_policy)
        app.router.add_get("/policy/outbound", self._http_get_outbound_policy)
        app.router.add_put("/policy/outbound", self._http_set_outbound_policy)
        app.router.add_post("/sms/send", self._http_sms_send)
        app.router.add_get("/sms/messages", self._http_sms_messages)
        app.router.add_get("/sms/policy", self._http_get_sms_policy)
        app.router.add_post("/sms/policy", self._http_set_sms_policy)
        app.router.add_put("/sms/policy", self._http_set_sms_policy)
        return app

    async def _start_http_server(self) -> None:
        app = self.build_http_app()
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, self.config.gateway.host, self.config.gateway.port)
        await site.start()
        self._http_runner = runner
        self._http_site = site
        sockets = getattr(site._server, "sockets", None)  # noqa: SLF001
        if sockets:
            self.bound_port = sockets[0].getsockname()[1]
        else:
            self.bound_port = self.config.gateway.port

    async def _stop_http_server(self) -> None:
        if self._http_runner is not None:
            await self._http_runner.cleanup()
            self._http_runner = None
            self._http_site = None
            self.bound_port = None

    async def _http_health(self, request: web.Request) -> web.Response:
        try:
            phone_health = await self.phone.health()
        except Exception as exc:
            phone_health = {"status": "unreachable", "error": str(exc)}
        return web.json_response(
            {
                "status": "ok",
                "gateway": self.get_status_snapshot(),
                "phone_bridge": phone_health,
                "sip": self.sip_transport.preflight(),
            }
        )

    async def _http_outbound(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception as exc:
            return web.json_response({"error": f"invalid JSON: {exc}"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "JSON object required"}, status=400)

        phone_number = str(body.get("phone_number", "")).strip()
        purpose = str(body.get("purpose") or "").strip()
        context = str(body.get("context", "")).strip()
        max_duration_sec = body.get("max_duration_sec")
        persona_mode = body.get("persona_mode")
        caller_identity = str(body.get("caller_identity") or "").strip()
        dry_run = body.get("dry_run", False)
        transport = body.get("transport", "auto")
        language = body.get("language")
        target_name = str(body.get("target_name") or "").strip()
        ivr_mode = body.get("ivr_mode", "auto")
        preset_digits = body.get("preset_digits")
        whisper_instruction = str(body.get("whisper_instruction") or "").strip()
        if not phone_number or not purpose:
            return web.json_response({"error": "phone_number and purpose are required"}, status=400)
        if not isinstance(dry_run, bool):
            return web.json_response({"error": "dry_run must be a boolean"}, status=400)
        if transport is not None and not isinstance(transport, str):
            return web.json_response({"error": "transport must be a string"}, status=400)
        if ivr_mode is not None and not isinstance(ivr_mode, str):
            return web.json_response({"error": "ivr_mode must be a string"}, status=400)
        if preset_digits is not None and not isinstance(preset_digits, list):
            return web.json_response({"error": "preset_digits must be a list"}, status=400)
        if language is not None and not isinstance(language, str):
            return web.json_response({"error": "language must be a string"}, status=400)
        if max_duration_sec is not None and isinstance(max_duration_sec, bool):
            return web.json_response({"error": "max_duration_sec must be an integer"}, status=400)
        try:
            parsed_dur = int(max_duration_sec) if max_duration_sec is not None else None
        except (TypeError, ValueError):
            return web.json_response({"error": "max_duration_sec must be an integer"}, status=400)

        try:
            res = await self.initiate_outbound_call(
                phone_number=phone_number,
                purpose=purpose,
                context=context,
                max_duration_sec=parsed_dur,
                persona_mode=persona_mode,
                caller_identity=caller_identity,
                dry_run=dry_run,
                transport=transport or "auto",
                language=language,
                target_name=target_name,
                ivr_mode=ivr_mode or "auto",
                preset_digits=preset_digits,
                whisper_instruction=whisper_instruction,
            )
            return web.json_response(res)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except OutboundPolicyError as exc:
            return web.json_response({"error": exc.reason, "policy_reason": exc.reason}, status=exc.status_code)
        except RuntimeError as exc:
            return web.json_response({"error": str(exc)}, status=409)

    async def _http_status(self, request: web.Request) -> web.Response:
        call_id = request.query.get("call_id")
        if call_id:
            record = await self.store.get_call_detail(call_id)
            if record is None:
                return web.json_response({"error": "call not found"}, status=404)
            return web.json_response({"call": record.model_dump()})
        return web.json_response(self.get_status_snapshot())

    async def _http_hangup(self, request: web.Request) -> web.Response:
        if request.can_read_body:
            try:
                body = await request.json()
            except ValueError:
                return web.json_response({"error": "invalid JSON"}, status=400)
            if not isinstance(body, dict):
                return web.json_response({"error": "JSON object required"}, status=400)
            current = self._active_call or self._pending_outbound
            if body.get("call_id") and body["call_id"] != getattr(current, "call_id", None):
                return web.json_response({"ok": False, "error": "call_id_mismatch"}, status=409)
        res = await self.hangup_current_call(end_reason="http_api_hangup")
        return web.json_response(res)

    async def _http_recent(self, request: web.Request) -> web.Response:
        limit = int(request.query.get("limit", "10"))
        records = await self.store.list_recent_calls(limit=limit)
        return web.json_response({"calls": [r.model_dump() for r in records]})

    async def _http_detail(self, request: web.Request) -> web.Response:
        call_id = request.match_info["call_id"]
        record = await self.store.get_call_detail(call_id)
        if record is None:
            return web.json_response({"error": "call not found"}, status=404)
        return web.json_response(record.model_dump())

    async def _http_get_policy(self, request: web.Request) -> web.Response:
        return web.json_response(self.config.inbound.model_dump())

    async def _http_set_policy(self, request: web.Request) -> web.Response:
        body = await request.json()
        current = self.config.inbound.model_dump()
        if "mode" in body and body["mode"] is not None:
            current["mode"] = body["mode"]
        if "allowlist" in body and body["allowlist"] is not None:
            current["allowlist"] = [normalize_phone_number(n) or n for n in body["allowlist"]]
        if "blocklist" in body and body["blocklist"] is not None:
            current["blocklist"] = [normalize_phone_number(n) or n for n in body["blocklist"]]
        if "ring_delay_sec" in body and body["ring_delay_sec"] is not None:
            current["ring_delay_sec"] = float(body["ring_delay_sec"])
        if "max_call_duration_sec" in body and body["max_call_duration_sec"] is not None:
            current["max_call_duration_sec"] = int(body["max_call_duration_sec"])
        try:
            updated = InboundConfig.model_validate(current)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        self.config.inbound = updated
        return web.json_response(updated.model_dump())

    async def _http_get_outbound_policy(self, request: web.Request) -> web.Response:
        payload = self.config.outbound.model_dump()
        payload["sip"] = self.config.sip.model_dump()
        return web.json_response(payload)

    async def _http_set_outbound_policy(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception as exc:
            return web.json_response({"error": f"invalid JSON: {exc}"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "JSON object required"}, status=400)

        current = self.config.outbound.model_dump()
        for key in (
            "mode",
            "max_calls_per_hour",
            "max_call_duration_sec",
            "default_persona_mode",
            "transport_default",
        ):
            if key in body and body[key] is not None:
                current[key] = body[key]
        for list_key in ("allowlist", "blocklist"):
            if list_key in body and body[list_key] is not None:
                if not isinstance(body[list_key], list):
                    return web.json_response({"error": f"{list_key} must be a list"}, status=400)
                current[list_key] = [normalize_phone_number(str(n)) or str(n) for n in body[list_key]]
        # Hard guard: block_emergency_and_paid cannot be disabled via HTTP API
        current["block_emergency_and_paid"] = self.config.outbound.block_emergency_and_paid
        try:
            updated = OutboundConfig.model_validate(current)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

        updated_sip = self.config.sip
        raw_sip = body.get("sip")
        if raw_sip is not None:
            if not isinstance(raw_sip, dict):
                return web.json_response({"error": "sip must be a JSON object"}, status=400)
            sip_data = self.config.sip.model_dump()
            for key in (
                "enabled",
                "dry_run",
                "max_duration_sec",
                "max_calls_per_hour",
                "allow_countries",
                "allowlist",
                "ringing_timeout_sec",
            ):
                if key in raw_sip and raw_sip[key] is not None:
                    sip_data[key] = raw_sip[key]
            try:
                updated_sip = SipConfig.model_validate(sip_data)
            except Exception as exc:
                return web.json_response({"error": str(exc)}, status=400)

        self.config.outbound = updated
        self.config.sip = updated_sip
        if isinstance(self.sip_transport, SipTransport):
            self.sip_transport.config = updated_sip
        response_payload = updated.model_dump()
        response_payload["sip"] = updated_sip.model_dump()
        return web.json_response(response_payload)

    async def _http_policies(self, request: web.Request) -> web.Response:
        safety_policies = load_safety_policies()
        countries = safety_policies.get("countries", {})
        return web.json_response(
            {
                "inbound": self.config.inbound.model_dump(),
                "outbound": {
                    **self.config.outbound.model_dump(),
                    "sip": self.config.sip.model_dump(),
                },
                "sms": self.config.sms.model_dump(),
                "safety": {
                    "global_emergency_numbers": safety_policies.get(
                        "global_emergency_numbers", []
                    ),
                    "global_blocked_prefixes": safety_policies.get(
                        "global_blocked_prefixes", []
                    ),
                    "countries": {
                        code: {
                            "label": cfg.get("label", code),
                            "dial_code": cfg.get("dial_code", ""),
                            "blocked_prefixes": cfg.get("blocked_prefixes", []),
                            "max_short_code_len": cfg.get("max_short_code_len", 5),
                        }
                        for code, cfg in countries.items()
                    },
                    "default_max_duration_sec": safety_policies.get(
                        "default_max_duration_sec", 180
                    ),
                    "default_max_calls_per_hour": safety_policies.get(
                        "default_max_calls_per_hour", 10
                    ),
                    "auto_redial_allowed": safety_policies.get("auto_redial_allowed", False),
                },
                "personas": ["personal", "organization"],
                "etiquette": list_etiquette_policies(),
                "sip_ready": self.sip_transport.preflight(),
            }
        )

    async def _http_call_result(self, request: web.Request) -> web.Response:
        call_id = request.match_info["call_id"]
        result = await self.store.get_call_result(call_id)
        if result is None:
            return web.json_response({"error": "call not found"}, status=404)
        return web.json_response(result)

    def _resolve_active_sip_call(self, call_id: str) -> tuple[ActiveCallContext | None, tuple[int, dict[str, Any]] | None]:
        ctx = self._active_call
        if ctx is None or ctx.closing:
            return None, (404, {"ok": False, "error": "no_active_call", "call_id": call_id})
        if call_id and ctx.call_id != call_id:
            return None, (409, {"ok": False, "error": "call_id_mismatch", "call_id": call_id})
        if ctx.transport != "sip":
            return None, (
                409,
                {
                    "ok": False,
                    "error": "dtmf_not_supported_on_android",
                    "call_id": call_id,
                },
            )
        if ctx.status != "active":
            return None, (409, {"ok": False, "error": "not_answered", "call_id": call_id})
        return ctx, None

    async def _http_dtmf(self, request: web.Request) -> web.Response:
        call_id = request.match_info["call_id"]
        try:
            body = await request.json()
        except Exception as exc:
            return web.json_response({"ok": False, "error": f"invalid JSON: {exc}"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "JSON object required"}, status=400)
        digit = str(body.get("digit", "")).strip()
        reason = str(body.get("reason", "manual")).strip() or "manual"
        try:
            code = dtmf_code_for_digit(digit)
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

        ctx, error = self._resolve_active_sip_call(call_id)
        if error is not None:
            status_code, payload = error
            return web.json_response(payload, status=status_code)
        assert ctx is not None
        payload = {
            "type": "send_dtmf",
            "call_id": ctx.call_id,
            "digit": digit,
            "code": code,
            "reason": reason,
        }
        delivered = await self.sip_transport.send_control(ctx.room_name, payload)
        return web.json_response(
            {
                "ok": delivered,
                "call_id": ctx.call_id,
                "transport": "sip",
                "digit": digit,
                "code": code,
                "reason": reason,
                "delivered": delivered,
            }
        )

    async def _http_whisper(self, request: web.Request) -> web.Response:
        call_id = request.match_info["call_id"]
        try:
            body = await request.json()
        except Exception as exc:
            return web.json_response({"ok": False, "error": f"invalid JSON: {exc}"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "JSON object required"}, status=400)
        instruction = str(body.get("instruction", "")).strip()
        if not instruction:
            return web.json_response({"ok": False, "error": "instruction is required"}, status=400)

        ctx = self._active_call
        if ctx is None or ctx.closing:
            return web.json_response(
                {"ok": False, "error": "no_active_call", "call_id": call_id}, status=404
            )
        if call_id and ctx.call_id != call_id:
            return web.json_response(
                {"ok": False, "error": "call_id_mismatch", "call_id": call_id}, status=409
            )
        payload = {
            "type": "whisper_to_call",
            "call_id": ctx.call_id,
            "instruction": instruction,
        }
        if ctx.transport != "sip" or ctx.status != "active":
            return web.json_response({"ok": False, "error": "active_sip_required"}, status=409)
        delivered = await self.sip_transport.send_control(ctx.room_name, payload)
        return web.json_response(
            {
                "ok": delivered,
                "call_id": ctx.call_id,
                "transport": ctx.transport,
                "delivered": delivered,
            }
        )

    async def _http_fallback(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception as exc:
            return web.json_response({"error": f"invalid JSON: {exc}"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "JSON object required"}, status=400)
        raw_targets = body.get("targets")
        item = str(body.get("item") or "").strip()
        if not isinstance(raw_targets, list) or not raw_targets or not item:
            return web.json_response(
                {"error": "targets (non-empty list) and item are required"}, status=400
            )
        caller_lang = str(body.get("caller_lang") or "ko-KR").strip() or "ko-KR"
        dry_run = body.get("dry_run", True)
        if not isinstance(dry_run, bool):
            return web.json_response({"error": "dry_run must be a boolean"}, status=400)
        transport = str(body.get("transport") or "auto").strip().lower()
        if transport not in ("auto", "android", "sip"):
            return web.json_response({"error": "transport must be auto|android|sip"}, status=400)

        try:
            targets = [StoreTarget.model_validate(t) for t in raw_targets]
        except Exception as exc:
            return web.json_response({"error": f"invalid target: {exc}"}, status=400)

        numbers = [normalize_e164(target.phone_number) for target in targets]
        if len(set(numbers)) != len(numbers):
            return web.json_response({"error": "duplicate_target"}, status=400)
        for target, number in zip(targets, numbers):
            if "lang" not in target.model_fields_set:
                target.lang = resolve_language(None, number)
            if dry_run:
                try:
                    await self.initiate_outbound_call(
                        phone_number=target.phone_number, purpose=item, dry_run=True,
                        transport=transport, preset_digits=target.preset_digits,
                    )
                except (OutboundPolicyError, ValueError) as exc:
                    return web.json_response({"error": str(exc)}, status=400)
            elif self.config.sip.dry_run and route_transport(
                target.phone_number, requested=transport, default=self.config.outbound.transport_default
            )[0] == "sip":
                return web.json_response({"error": "sip_dry_run_required"}, status=409)

        guard = PreDialGuard(
            allowlist=self.config.sip.allowlist,
            max_duration_sec=self.config.sip.max_duration_sec,
            max_calls_per_hour=self.config.sip.max_calls_per_hour,
        )

        if dry_run:
            result: ComparisonResult = await check_inventory_fallback_async(
                targets,
                item,
                caller_lang=caller_lang,
                dry_run=True,
                guard=guard,
                call_fn=None,
            )
            return web.json_response(result.model_dump())

        async def _live_call(
            target: StoreTarget,
            call_item: str,
            lang: str,
            _dry_run_flag: bool,
        ) -> Any:
            try:
                started = await self.initiate_outbound_call(
                    phone_number=target.phone_number,
                    purpose=call_item,
                    dry_run=False,
                    transport=transport,
                    language=target.lang,
                    target_name=target.name,
                    ivr_mode=target.ivr_mode.value,
                    preset_digits=list(target.preset_digits),
                )
            except (OutboundPolicyError, ValueError, RuntimeError) as exc:
                return CallResult(
                    call_id="",
                    target_name=target.name,
                    target_number=target.phone_number,
                    lang=target.lang,
                    item=call_item,
                    dry_run=False,
                    status=InquiryStatus.UNCERTAIN,
                    confidence=0.0,
                    follow_up_needed=True,
                    error=str(exc),
                )
            if started.get("dry_run"):
                return CallResult(call_id="", target_number=target.phone_number, dry_run=True,
                                  status=InquiryStatus.UNCERTAIN, confidence=0, error="dry_run")
            call_id = started["call_id"]
            wait_seconds = self.config.outbound.max_call_duration_sec + self.config.sip.ringing_timeout_sec + 30
            deadline = time.monotonic() + wait_seconds
            record = None
            while time.monotonic() < deadline:
                record = await self.store.get_call(call_id)
                if record is not None and record.status in (
                    "completed",
                    "failed",
                    "timed_out",
                    "canceled",
                    "dial_failed",
                ) and getattr(self._active_call, "call_id", None) != call_id:
                    break
                await asyncio.sleep(0.25)
            else:
                current = self._active_call or self._pending_outbound
                if current is not None and current.call_id == call_id:
                    await self.hangup_current_call(end_reason="max_duration_timeout")
                return CallResult(call_id=call_id, target_number=target.phone_number, dry_run=False,
                                  status=InquiryStatus.UNCERTAIN, confidence=0, error="call_timeout")
            result_status = (record.result_status if record is not None else "") or "uncertain"
            try:
                status_enum = InquiryStatus(result_status)
            except ValueError:
                status_enum = InquiryStatus.UNCERTAIN
            return CallResult(
                call_id=call_id,
                target_name=target.name,
                target_number=target.phone_number,
                lang=target.lang,
                item=call_item,
                dry_run=False,
                status=status_enum,
                confidence=0.8 if status_enum != InquiryStatus.UNCERTAIN else 0.3,
                evidence_quote=record.evidence_quote if record is not None else None,
                follow_up_needed=status_enum == InquiryStatus.UNCERTAIN,
                sip_status=record.sip_status if record is not None else None,
                error="canceled" if record.status == "canceled" else None,
            )

        result = await check_inventory_fallback_async(
            targets,
            item,
            caller_lang=caller_lang,
            dry_run=False,
            guard=guard,
            call_fn=_live_call,
        )
        return web.json_response(result.model_dump())

    async def _http_sms_send(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception as exc:
            return web.json_response({"ok": False, "error": f"invalid JSON: {exc}"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "JSON object required"}, status=400)
        phone_number = str(body.get("phone_number", "")).strip()
        text = str(body.get("text", ""))
        related_call_id = body.get("related_call_id")
        status_code, payload = await self.send_outbound_sms(
            phone_number=phone_number,
            text=text,
            related_call_id=str(related_call_id) if related_call_id else None,
        )
        return web.json_response(payload, status=status_code)

    async def _http_sms_messages(self, request: web.Request) -> web.Response:
        raw_limit = request.query.get("limit", "20")
        try:
            limit = int(raw_limit)
        except ValueError:
            return web.json_response({"error": "limit must be an integer"}, status=400)
        remote_number = request.query.get("remote_number") or request.query.get("phone_number")
        direction = request.query.get("direction")
        if direction is not None and direction not in ("inbound", "outbound"):
            return web.json_response({"error": "direction must be inbound or outbound"}, status=400)
        records = await self.store.list_sms_messages(
            limit=limit,
            remote_number=remote_number,
            direction=direction,  # type: ignore[arg-type]
        )
        return web.json_response({"messages": [r.model_dump() for r in records]})

    async def _http_get_sms_policy(self, request: web.Request) -> web.Response:
        return web.json_response(self.config.sms.model_dump())

    async def _http_set_sms_policy(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception as exc:
            return web.json_response({"error": f"invalid JSON: {exc}"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "JSON object required"}, status=400)
        current = self.config.sms.model_dump()
        for key in (
            "enabled",
            "inbound_reply_mode",
            "ignore_shortcodes",
            "max_outbound_per_hour",
            "max_replies_per_sender_per_hour",
            "allow_agent_tool_send",
            "max_agent_sms_per_call",
            "reply_llm_model",
        ):
            if key in body and body[key] is not None:
                current[key] = body[key]
        for list_key in ("allowlist", "blocklist"):
            if list_key in body and body[list_key] is not None:
                current[list_key] = [normalize_phone_number(n) or str(n) for n in body[list_key]]
        try:
            updated = SmsConfig.model_validate(current)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        self.config.sms = updated
        self.sms_responder.model = updated.reply_llm_model
        return web.json_response(updated.model_dump())

    async def _http_test_tone(self, request: web.Request) -> web.Response:
        raw_text = await request.text()
        if raw_text.strip():
            try:
                body = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                return web.json_response({"ok": False, "error": f"invalid JSON: {exc}"}, status=400)
            if not isinstance(body, dict):
                return web.json_response({"ok": False, "error": "JSON object required"}, status=400)
        else:
            body = {}

        raw_freq = body.get("freq_hz", 440)
        raw_dur = body.get("duration_ms", 1500)
        raw_amp = body.get("amplitude", 0.35)
        raw_probe = body.get("allow_probe_mode", False)

        if isinstance(raw_freq, bool) or not isinstance(raw_freq, int):
            return web.json_response({"ok": False, "error": "freq_hz must be an integer"}, status=400)
        if isinstance(raw_dur, bool) or not isinstance(raw_dur, int):
            return web.json_response({"ok": False, "error": "duration_ms must be an integer"}, status=400)
        if isinstance(raw_amp, bool) or not isinstance(raw_amp, (int, float)):
            return web.json_response({"ok": False, "error": "amplitude must be a number"}, status=400)
        if not isinstance(raw_probe, bool):
            return web.json_response({"ok": False, "error": "allow_probe_mode must be a boolean"}, status=400)

        freq_hz = raw_freq
        duration_ms = raw_dur
        amplitude = float(raw_amp)
        if not (100 <= freq_hz <= 4000):
            return web.json_response({"ok": False, "error": "freq_hz must be in [100, 4000]"}, status=400)
        if not (100 <= duration_ms <= 5000):
            return web.json_response({"ok": False, "error": "duration_ms must be in [100, 5000]"}, status=400)
        if not (0.01 <= amplitude <= 0.95):
            return web.json_response({"ok": False, "error": "amplitude must be in [0.01, 0.95]"}, status=400)

        try:
            res = await self.phone.play_test_tone(
                freq_hz=freq_hz,
                duration_ms=duration_ms,
                amplitude=amplitude,
                allow_probe_mode=raw_probe,
            )
        except httpx.HTTPStatusError as exc:
            try:
                err_body = exc.response.json()
            except Exception:
                err_body = {"ok": False, "error": exc.response.text}
            return web.json_response(err_body, status=exc.response.status_code)
        except (httpx.HTTPError, OSError, RuntimeError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=502)

        if isinstance(res, dict) and res.get("ok") is False and res.get("error") == "no_active_call":
            return web.json_response(res, status=409)
        return web.json_response(res)

    async def _http_audio_params(self, request: web.Request) -> web.Response:
        raw_text = await request.text()
        if raw_text.strip():
            try:
                body = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                return web.json_response({"ok": False, "error": f"invalid JSON: {exc}"}, status=400)
            if not isinstance(body, dict):
                return web.json_response({"ok": False, "error": "JSON object required"}, status=400)
        else:
            body = {}

        allowed_keys = (
            "samsung_uplink_mode",
            "downlink_channel_mode",
            "downlink_echo_suppress_mode",
            "echo_gate_hangover_ms",
            "l_voice_tx_control_mode",
            "l_voice_rx_control_mode",
            "l_call_translation_mode",
            "l_screen_call",
            "mic_mute",
        )
        params = {k: body[k] for k in allowed_keys if k in body and body[k] is not None}

        try:
            res = await self.phone.set_audio_params(**params)
        except httpx.HTTPStatusError as exc:
            try:
                err_body = exc.response.json()
            except Exception:
                err_body = {"ok": False, "error": exc.response.text}
            return web.json_response(err_body, status=exc.response.status_code)
        except (httpx.HTTPError, OSError, RuntimeError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=502)
        return web.json_response(res)
