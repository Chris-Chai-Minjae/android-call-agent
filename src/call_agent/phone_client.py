from __future__ import annotations

import asyncio
import json
import logging
import math
import socket
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from enum import Enum
from typing import Any, Literal

import httpx
import websockets
from pydantic import BaseModel

from .audio_utils import (
    AEC_BYTES_PER_FRAME,
    FrameType,
    PcmFramer,
    encode_wire_frame,
    read_wire_frame,
)
from .config import BridgeConfig

logger = logging.getLogger(__name__)


class CallStateEnum(str, Enum):
    IDLE = "IDLE"
    DIALING = "DIALING"
    RINGING = "RINGING"
    ACTIVE = "ACTIVE"
    DISCONNECTED = "DISCONNECTED"


class CallDirection(str, Enum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"
    UNKNOWN = "unknown"


class CallEvent(BaseModel):
    event: str = "call_state"
    state: CallStateEnum = CallStateEnum.IDLE
    number: str = ""
    contact_name: str = ""
    direction: CallDirection = CallDirection.UNKNOWN
    call_id: str = ""
    muted: bool = False
    timestamp_ms: int = 0


class SmsEvent(BaseModel):
    event: Literal["sms_received"] = "sms_received"
    id: int
    transport: str = "sms"
    number: str = ""
    contact_name: str = ""
    body: str = ""
    timestamp_ms: int = 0


BridgeEvent = CallEvent | SmsEvent


def parse_bridge_event(data: dict[str, Any]) -> BridgeEvent:
    """Parse a JSON payload from bridge WS /events into CallEvent or SmsEvent."""
    if data.get("event") == "sms_received":
        return SmsEvent.model_validate(data)
    return CallEvent.model_validate(data)


class PhoneTransport(ABC):
    @abstractmethod
    async def connect(self) -> None:
        """Prepare transport connectivity."""

    @abstractmethod
    async def close(self) -> None:
        """Release all network/device handles."""

    @abstractmethod
    async def health(self) -> dict[str, Any]:
        """Return device/bridge health status."""

    @abstractmethod
    async def get_call_state(self) -> CallEvent:
        """Fetch current call state snapshot."""

    @abstractmethod
    async def dial(self, number: str) -> dict[str, Any]:
        """Initiate an outgoing call."""

    @abstractmethod
    async def answer(self) -> dict[str, Any]:
        """Answer an incoming ringing call."""

    @abstractmethod
    async def hangup(self) -> dict[str, Any]:
        """Hang up or reject the current call."""

    @abstractmethod
    async def reject(self) -> dict[str, Any]:
        """Reject an incoming call."""

    @abstractmethod
    async def set_mute(self, muted: bool) -> dict[str, Any]:
        """Mute or unmute the physical microphone."""

    @abstractmethod
    async def set_audio_params(self, **params: Any) -> dict[str, Any]:
        """Apply Samsung uplink DSP and audio parameters on the bridge."""

    @abstractmethod
    async def play_test_tone(
        self,
        *,
        freq_hz: int = 440,
        duration_ms: int = 1500,
        amplitude: float = 0.35,
        allow_probe_mode: bool = False,
    ) -> dict[str, Any]:
        """Inject a local sine test tone through the bridge uplink path."""

    @abstractmethod
    def events(self) -> AsyncIterator[BridgeEvent]:
        """Yield call state transition and SMS events."""

    @abstractmethod
    async def send_sms(self, phone_number: str, text: str) -> dict[str, Any]:
        """Send an SMS/LMS text message via the Android bridge."""

    @abstractmethod
    async def get_sms_inbox(self, since_id: int = 0, limit: int = 20) -> dict[str, Any]:
        """Fetch inbound SMS messages from the Android bridge."""

    @abstractmethod
    async def start_audio_stream(self) -> None:
        """Start bidirectional 16kHz mono PCM streaming."""

    @abstractmethod
    async def stop_audio_stream(self) -> None:
        """Stop bidirectional PCM streaming."""

    @abstractmethod
    async def send_uplink_pcm(self, pcm_mono_16k: bytes) -> None:
        """Send 16kHz 16-bit mono PCM bytes toward Telephony Tx."""

    @abstractmethod
    async def flush_uplink(self) -> None:
        """Immediately flush queued uplink audio on barge-in."""

    @abstractmethod
    def downlink_frames(self) -> AsyncIterator[bytes]:
        """Yield incoming 16kHz 16-bit mono PCM downlink frames."""


class CallAgentBridgeClient(PhoneTransport):
    """HTTP/WS/TCP client for the rooted Samsung Android (12~14) bridge (USB ADB forward or LAN)."""

    def __init__(self, config: BridgeConfig) -> None:
        self.config = config
        self._http: httpx.AsyncClient | None = None
        self._closed = False
        self._audio_reader: asyncio.StreamReader | None = None
        self._audio_writer: asyncio.StreamWriter | None = None
        self._audio_reader_task: asyncio.Task[None] | None = None
        self._downlink_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=10)
        self._uplink_framer = PcmFramer(AEC_BYTES_PER_FRAME)
        self._write_lock = asyncio.Lock()

    @property
    def base_url(self) -> str:
        return f"http://{self.config.host}:{self.config.control_port}"

    @property
    def ws_url(self) -> str:
        return f"ws://{self.config.host}:{self.config.control_port}/events"

    async def ensure_adb_forward(self) -> None:
        if not self.config.auto_adb_forward:
            return
        serial = self.config.adb_serial.strip()
        adb_prefix = ["adb", "-s", serial] if serial and serial != "<YOUR_ADB_SERIAL>" else ["adb"]
        for port in (self.config.control_port, self.config.audio_port):
            proc = await asyncio.create_subprocess_exec(
                *adb_prefix,
                "forward",
                f"tcp:{port}",
                f"tcp:{port}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0:
                raise RuntimeError(
                    f"adb forward tcp:{port} failed (code={proc.returncode}): "
                    f"{stderr.decode(errors='replace').strip()}"
                )

    def _auth_headers(self) -> dict[str, str]:
        token = self.config.auth_token.strip()
        if not token:
            return {}
        return {"Authorization": f"Bearer {token}"}

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=10.0,
                headers=self._auth_headers(),
            )
        return self._http

    async def connect(self) -> None:
        self._closed = False
        await self.ensure_adb_forward()
        self._client()

    async def close(self) -> None:
        self._closed = True
        await self.stop_audio_stream()
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def health(self) -> dict[str, Any]:
        resp = await self._client().get("/health")
        resp.raise_for_status()
        return resp.json()

    async def get_call_state(self) -> CallEvent:
        resp = await self._client().get("/call/state")
        resp.raise_for_status()
        return CallEvent.model_validate(resp.json())

    async def dial(self, number: str) -> dict[str, Any]:
        resp = await self._client().post("/call/dial", json={"number": number})
        resp.raise_for_status()
        return resp.json()

    async def answer(self) -> dict[str, Any]:
        resp = await self._client().post("/call/answer")
        resp.raise_for_status()
        return resp.json()

    async def hangup(self) -> dict[str, Any]:
        resp = await self._client().post("/call/hangup")
        resp.raise_for_status()
        return resp.json()

    async def reject(self) -> dict[str, Any]:
        resp = await self._client().post("/call/reject")
        resp.raise_for_status()
        return resp.json()

    async def set_mute(self, muted: bool) -> dict[str, Any]:
        resp = await self._client().post("/call/mute", json={"muted": muted})
        resp.raise_for_status()
        return resp.json()

    async def set_audio_params(self, **params: Any) -> dict[str, Any]:
        payload = {k: v for k, v in params.items() if v is not None}
        resp = await self._client().post("/audio/params", json=payload)
        resp.raise_for_status()
        return resp.json()

    async def play_test_tone(
        self,
        *,
        freq_hz: int = 440,
        duration_ms: int = 1500,
        amplitude: float = 0.35,
        allow_probe_mode: bool = False,
    ) -> dict[str, Any]:
        payload = {
            "freq_hz": freq_hz,
            "duration_ms": duration_ms,
            "amplitude": amplitude,
            "allow_probe_mode": allow_probe_mode,
        }
        timeout = max(15.0, duration_ms / 1000.0 + 10.0)
        resp = await self._client().post("/audio/test_tone", json=payload, timeout=timeout)
        resp.raise_for_status()
        return resp.json()

    async def send_sms(self, phone_number: str, text: str) -> dict[str, Any]:
        resp = await self._client().post(
            "/sms/send",
            json={"phone_number": phone_number, "text": text},
            timeout=15.0,
        )
        resp.raise_for_status()
        return resp.json()

    async def get_sms_inbox(self, since_id: int = 0, limit: int = 20) -> dict[str, Any]:
        resp = await self._client().get(
            "/sms/inbox",
            params={"since_id": int(since_id), "limit": int(limit)},
            timeout=10.0,
        )
        resp.raise_for_status()
        return resp.json()

    async def events(self) -> AsyncIterator[BridgeEvent]:
        while not self._closed:
            try:
                headers = self._auth_headers()
                ws_kwargs: dict[str, Any] = {"ping_interval": 20, "ping_timeout": 10}
                if headers:
                    ws_kwargs["additional_headers"] = headers
                async with websockets.connect(self.ws_url, **ws_kwargs) as ws:
                    async for raw_msg in ws:
                        if self._closed:
                            break
                        if isinstance(raw_msg, bytes):
                            raw_msg = raw_msg.decode("utf-8", errors="replace")
                        data = json.loads(raw_msg)
                        yield parse_bridge_event(data)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._closed:
                    break
                logger.warning("Bridge WS /events disconnected (%s); reconnecting...", exc)
                if self.config.auto_adb_forward:
                    try:
                        await self.ensure_adb_forward()
                    except Exception as fwd_exc:
                        logger.debug("adb forward retry failed: %s", fwd_exc)
                await asyncio.sleep(self.config.poll_reconnect_sec)

    async def start_audio_stream(self) -> None:
        await self.stop_audio_stream()
        self._uplink_framer.clear()
        reader, writer = await asyncio.open_connection(self.config.host, self.config.audio_port)
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError as exc:
                logger.debug("Failed to set TCP_NODELAY on audio socket: %s", exc)
        self._audio_reader = reader
        self._audio_writer = writer
        async with self._write_lock:
            token = self.config.auth_token.strip()
            if token:
                writer.write(encode_wire_frame(FrameType.CTRL_AUTH, token.encode("utf-8")))
            writer.write(encode_wire_frame(FrameType.CTRL_START_STREAM))
            await writer.drain()
        self._audio_reader_task = asyncio.create_task(self._read_audio_loop(reader))

    async def stop_audio_stream(self) -> None:
        task = self._audio_reader_task
        self._audio_reader_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

        writer = self._audio_writer
        self._audio_writer = None
        self._audio_reader = None
        if writer is not None:
            try:
                async with self._write_lock:
                    writer.write(encode_wire_frame(FrameType.CTRL_STOP_STREAM))
                    await writer.drain()
            except Exception:
                pass
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
        self._uplink_framer.clear()
        while not self._downlink_queue.empty():
            try:
                self._downlink_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def _read_audio_loop(self, reader: asyncio.StreamReader) -> None:
        try:
            while not self._closed:
                ftype, payload = await read_wire_frame(reader)
                if ftype == FrameType.PCM_DOWNLINK and payload:
                    if self._downlink_queue.full():
                        try:
                            self._downlink_queue.get_nowait()
                        except asyncio.QueueEmpty:
                            pass
                    await self._downlink_queue.put(payload)
                elif ftype == FrameType.EVENT_STATUS and payload:
                    logger.debug("Bridge audio status: %s", payload.decode("utf-8", errors="replace"))
        except asyncio.CancelledError:
            raise
        except (asyncio.IncompleteReadError, ConnectionError, OSError) as exc:
            logger.debug("Bridge audio stream closed: %s", exc)

    async def send_uplink_pcm(self, pcm_mono_16k: bytes) -> None:
        writer = self._audio_writer
        if writer is None or writer.is_closing() or not pcm_mono_16k:
            return
        frames = self._uplink_framer.feed(pcm_mono_16k)
        if not frames:
            return
        async with self._write_lock:
            if self._audio_writer is None or self._audio_writer.is_closing():
                return
            payload = frames[0] if len(frames) == 1 else b"".join(frames)
            self._audio_writer.write(encode_wire_frame(FrameType.PCM_UPLINK, payload))
            await self._audio_writer.drain()

    async def flush_uplink(self) -> None:
        self._uplink_framer.clear()
        writer = self._audio_writer
        if writer is not None and not writer.is_closing():
            async with self._write_lock:
                if self._audio_writer is not None and not self._audio_writer.is_closing():
                    self._audio_writer.write(encode_wire_frame(FrameType.CTRL_FLUSH_UPLINK))
                    await self._audio_writer.drain()
                    return
        resp = await self._client().post("/audio/flush_uplink")
        resp.raise_for_status()

    async def downlink_frames(self) -> AsyncIterator[bytes]:
        while not self._downlink_queue.empty():
            try:
                self._downlink_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        while not self._closed and self._audio_reader_task is not None:
            try:
                frame = await asyncio.wait_for(self._downlink_queue.get(), timeout=0.5)
                yield frame
            except asyncio.TimeoutError:
                if self._audio_reader_task is not None and self._audio_reader_task.done():
                    break


Flip4UsbBridgeClient = CallAgentBridgeClient
HttpPhoneClient = CallAgentBridgeClient


class MockPhoneTransport(PhoneTransport):
    """In-memory deterministic phone transport for unit and gateway tests."""

    def __init__(self) -> None:
        self.connected = False
        self.stream_active = False
        self.muted = False
        self.mute_history: list[bool] = []
        self.audio_params: dict[str, Any] = {
            "samsung_uplink_mode": "translation_tx_mute",
            "downlink_channel_mode": "auto_rx",
            "downlink_echo_suppress_mode": "off",
            "echo_gate_hangover_ms": 350,
        }
        self.audio_params_history: list[dict[str, Any]] = []
        self.test_tone_history: list[dict[str, Any]] = []
        self.method_order: list[str] = []
        self.dialed_numbers: list[str] = []
        self.answer_count = 0
        self.hangup_count = 0
        self.reject_count = 0
        self.flush_count = 0
        self.uplink_frames: list[bytes] = []
        self.sent_sms: list[dict[str, Any]] = []
        self.inbox_messages: list[dict[str, Any]] = []
        self.current_state = CallEvent(state=CallStateEnum.IDLE)
        self._events: asyncio.Queue[BridgeEvent | None] = asyncio.Queue()
        self._downlink: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.auto_activate_on_dial = True
        self.auto_activate_on_answer = True

    async def connect(self) -> None:
        self.connected = True

    async def close(self) -> None:
        self.connected = False
        self.stream_active = False
        await self._events.put(None)
        await self._downlink.put(None)

    async def health(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "device": {"model": "SAMSUNG-MOCK", "serial": "MOCK"},
            "call": self.current_state.model_dump(),
        }

    async def get_call_state(self) -> CallEvent:
        return self.current_state

    async def push_event(self, event: BridgeEvent) -> None:
        if isinstance(event, CallEvent):
            self.current_state = event
        await self._events.put(event)

    async def push_downlink_pcm(self, pcm: bytes) -> None:
        await self._downlink.put(pcm)

    async def dial(self, number: str) -> dict[str, Any]:
        self.dialed_numbers.append(number)
        if self.auto_activate_on_dial:
            call_id = f"mock-out-{len(self.dialed_numbers)}"
            await self.push_event(
                CallEvent(
                    state=CallStateEnum.DIALING,
                    number=number,
                    direction=CallDirection.OUTBOUND,
                    call_id=call_id,
                )
            )
            await self.push_event(
                CallEvent(
                    state=CallStateEnum.ACTIVE,
                    number=number,
                    direction=CallDirection.OUTBOUND,
                    call_id=call_id,
                )
            )
        return {"ok": True, "number": number}

    async def answer(self) -> dict[str, Any]:
        self.answer_count += 1
        if self.auto_activate_on_answer:
            await self.push_event(
                CallEvent(
                    state=CallStateEnum.ACTIVE,
                    number=self.current_state.number,
                    contact_name=self.current_state.contact_name,
                    direction=CallDirection.INBOUND,
                    call_id=self.current_state.call_id or "mock-in-1",
                )
            )
        return {"ok": True}

    async def hangup(self) -> dict[str, Any]:
        self.hangup_count += 1
        prev = self.current_state
        if prev.state != CallStateEnum.IDLE:
            await self.push_event(
                CallEvent(
                    state=CallStateEnum.DISCONNECTED,
                    number=prev.number,
                    contact_name=prev.contact_name,
                    direction=prev.direction,
                    call_id=prev.call_id,
                )
            )
            await self.push_event(CallEvent(state=CallStateEnum.IDLE))
        return {"ok": True}

    async def reject(self) -> dict[str, Any]:
        self.reject_count += 1
        return await self.hangup()

    async def set_mute(self, muted: bool) -> dict[str, Any]:
        self.muted = muted
        self.mute_history.append(muted)
        self.method_order.append("set_mute")
        return {"ok": True, "muted": muted}

    async def set_audio_params(self, **params: Any) -> dict[str, Any]:
        clean = {k: v for k, v in params.items() if v is not None}
        self.audio_params.update(clean)
        self.audio_params_history.append(dict(clean))
        self.method_order.append("set_audio_params")
        return {
            "ok": True,
            "samsung_uplink_mode": self.audio_params.get("samsung_uplink_mode", "translation_tx_mute"),
            "downlink_channel_mode": self.audio_params.get("downlink_channel_mode", "auto_rx"),
            "downlink_echo_suppress_mode": self.audio_params.get(
                "downlink_echo_suppress_mode", "off"
            ),
            "echo_gate_hangover_ms": self.audio_params.get("echo_gate_hangover_ms", 350),
            "applied_dsp_params": [],
            "audio_mode": 0,
            "mic_muted": self.muted,
            "readback": {"get_parameters": "", "sec_audio_voice": {}},
            "params": dict(clean),
        }

    async def play_test_tone(
        self,
        *,
        freq_hz: int = 440,
        duration_ms: int = 1500,
        amplitude: float = 0.35,
        allow_probe_mode: bool = False,
    ) -> dict[str, Any]:
        req = {
            "freq_hz": freq_hz,
            "duration_ms": duration_ms,
            "amplitude": amplitude,
            "allow_probe_mode": allow_probe_mode,
        }
        self.test_tone_history.append(req)
        is_live = self.stream_active or self.current_state.state == CallStateEnum.ACTIVE
        if not is_live and not allow_probe_mode:
            return {"ok": False, "error": "no_active_call"}
        frames_written = max(1, (duration_ms + 19) // 20)
        return {
            "ok": True,
            "mode": "live_call" if is_live else "probe",
            "freq_hz": freq_hz,
            "duration_ms": duration_ms,
            "amplitude": amplitude,
            "frames_written": frames_written,
            "bytes_written": frames_written * 3840,
            "rms": round(amplitude / math.sqrt(2.0), 6),
            "peak": int(round(amplitude * 32767)),
        }

    async def send_sms(self, phone_number: str, text: str) -> dict[str, Any]:
        korean_bytes = len(text.encode("cp949", errors="replace"))
        if korean_bytes <= 80 and len(text) <= 68:
            transport = "sms"
            method = "single_part:mock"
        else:
            transport = "lms"
            method = "lms:mock"
        self.sent_sms.append({"phone_number": phone_number, "text": text})
        return {
            "ok": True,
            "parts": 1,
            "transport": transport,
            "phone_number": phone_number,
            "method": method,
            "error": None,
        }

    async def get_sms_inbox(self, since_id: int = 0, limit: int = 20) -> dict[str, Any]:
        filtered = [m for m in self.inbox_messages if int(m.get("id", 0)) > since_id]
        filtered.sort(key=lambda m: int(m.get("id", 0)))
        sliced = filtered[: max(1, min(int(limit), 100))]
        return {
            "ok": True,
            "since_id": since_id,
            "limit": limit,
            "messages": sliced,
        }

    async def events(self) -> AsyncIterator[BridgeEvent]:
        while self.connected:
            ev = await self._events.get()
            if ev is None:
                break
            yield ev

    async def start_audio_stream(self) -> None:
        self.stream_active = True
        self.method_order.append("start_audio_stream")

    async def stop_audio_stream(self) -> None:
        self.stream_active = False

    async def send_uplink_pcm(self, pcm_mono_16k: bytes) -> None:
        self.uplink_frames.append(pcm_mono_16k)

    async def flush_uplink(self) -> None:
        self.flush_count += 1

    async def downlink_frames(self) -> AsyncIterator[bytes]:
        while self.stream_active:
            try:
                frame = await asyncio.wait_for(self._downlink.get(), timeout=0.2)
            except asyncio.TimeoutError:
                continue
            if frame is None:
                break
            yield frame
