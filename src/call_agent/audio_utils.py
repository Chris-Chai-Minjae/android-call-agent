from __future__ import annotations

import array
import asyncio
import math
import struct
from enum import IntEnum
from typing import Any

from livekit import rtc

SAMPLE_RATE = 16000
FRAME_MS = 20
SAMPLES_PER_FRAME = SAMPLE_RATE * FRAME_MS // 1000  # 320
BYTES_PER_SAMPLE = 2
BYTES_PER_MONO_FRAME = SAMPLES_PER_FRAME * BYTES_PER_SAMPLE  # 640
BYTES_PER_STEREO_FRAME = BYTES_PER_MONO_FRAME * 2  # 1280
AEC_FRAME_MS = 10
AEC_SAMPLES_PER_FRAME = SAMPLE_RATE * AEC_FRAME_MS // 1000  # 160
AEC_BYTES_PER_FRAME = AEC_SAMPLES_PER_FRAME * BYTES_PER_SAMPLE  # 320
MAX_WIRE_PAYLOAD_BYTES = 1024 * 1024


class FrameType(IntEnum):
    PCM_DOWNLINK = 0x01
    PCM_UPLINK = 0x02
    CTRL_FLUSH_UPLINK = 0x03
    CTRL_START_STREAM = 0x04
    CTRL_STOP_STREAM = 0x05
    CTRL_PING = 0x06
    EVENT_STATUS = 0x07
    CTRL_AUTH = 0x08


def mono_to_stereo_pcm16(mono: bytes) -> bytes:
    """Duplicate 16-bit little-endian mono samples into stereo L=R interleaved frames."""
    even_len = len(mono) & ~1
    if even_len == 0:
        return b""
    samples = array.array("h")
    samples.frombytes(mono[:even_len])
    stereo = array.array("h", [0] * (len(samples) * 2))
    stereo[0::2] = samples
    stereo[1::2] = samples
    return stereo.tobytes()


def stereo_to_mono_pcm16(stereo: bytes) -> bytes:
    """Downmix 16-bit little-endian stereo interleaved frames to mono by averaging L and R."""
    aligned_len = len(stereo) - (len(stereo) % 4)
    if aligned_len == 0:
        return b""
    samples = array.array("h")
    samples.frombytes(stereo[:aligned_len])
    left = samples[0::2]
    right = samples[1::2]
    mono = array.array("h", ((l_s + r_s) // 2 for l_s, r_s in zip(left, right)))
    return mono.tobytes()


def pcm16_stats(pcm: bytes) -> tuple[float, int]:
    """Calculate (normalized_rms, peak_abs_int16) for 16-bit little-endian PCM."""
    even_len = len(pcm) & ~1
    if even_len == 0:
        return 0.0, 0
    samples = array.array("h")
    samples.frombytes(pcm[:even_len])
    total = 0
    peak = 0
    for s in samples:
        total += s * s
        abs_s = 32767 if s == -32768 else abs(s)
        if abs_s > peak:
            peak = abs_s
    return math.sqrt(total / len(samples)) / 32768.0, peak


def pcm16_rms(pcm: bytes) -> float:
    """Calculate normalized RMS energy in [0.0, 1.0] for 16-bit little-endian PCM."""
    rms, _ = pcm16_stats(pcm)
    return rms


class PcmFramer:
    """Accumulates arbitrary PCM byte chunks and yields fixed-size frames."""

    def __init__(self, frame_bytes: int = BYTES_PER_MONO_FRAME) -> None:
        if frame_bytes <= 0 or frame_bytes % 2 != 0:
            raise ValueError("frame_bytes must be a positive even integer")
        self.frame_bytes = frame_bytes
        self._buf = bytearray()

    def feed(self, chunk: bytes) -> list[bytes]:
        if not chunk:
            return []
        self._buf.extend(chunk)
        frames: list[bytes] = []
        while len(self._buf) >= self.frame_bytes:
            frames.append(bytes(self._buf[: self.frame_bytes]))
            del self._buf[: self.frame_bytes]
        return frames

    def flush(self, *, pad_zero: bool = True) -> bytes | None:
        if not self._buf:
            return None
        rem = bytes(self._buf)
        self._buf.clear()
        if pad_zero and len(rem) < self.frame_bytes:
            rem = rem + b"\x00" * (self.frame_bytes - len(rem))
        return rem

    def clear(self) -> None:
        self._buf.clear()


class WebRtcEchoCanceller:
    """Full-duplex WebRTC AEC3 echo canceller wrapping livekit.rtc.AudioProcessingModule."""

    def __init__(
        self,
        *,
        sample_rate: int = SAMPLE_RATE,
        stream_delay_ms: int = 80,
        noise_suppression: bool = True,
        high_pass_filter: bool = True,
    ) -> None:
        if sample_rate <= 0 or sample_rate % 100 != 0:
            raise ValueError("sample_rate must be a positive multiple of 100 Hz for 10ms AEC frames")
        if stream_delay_ms < 0:
            raise ValueError("stream_delay_ms must be non-negative")
        self.sample_rate = sample_rate
        self.stream_delay_ms = int(stream_delay_ms)
        self.noise_suppression = bool(noise_suppression)
        self.high_pass_filter = bool(high_pass_filter)
        self._samples_per_10ms = sample_rate // 100
        self._bytes_per_10ms = self._samples_per_10ms * BYTES_PER_SAMPLE
        self._far_framer = PcmFramer(self._bytes_per_10ms)
        self._near_framer = PcmFramer(self._bytes_per_10ms)
        self._apm = self._create_apm()
        self.far_frames_10ms: int = 0
        self.near_frames_10ms: int = 0
        self.near_in_max_rms: float = 0.0
        self.near_out_max_rms: float = 0.0
        self.near_in_peak: int = 0
        self.near_out_peak: int = 0

    def _create_apm(self) -> rtc.AudioProcessingModule:
        return rtc.AudioProcessingModule(
            echo_cancellation=True,
            noise_suppression=self.noise_suppression,
            high_pass_filter=self.high_pass_filter,
            auto_gain_control=False,
        )

    def feed_far_end(self, pcm_bytes: bytes | bytearray | memoryview) -> int:
        """Analyze far-end (uplink) 16-bit mono PCM in 10ms frames without mutating caller bytes."""
        if not pcm_bytes:
            return 0
        chunks = self._far_framer.feed(bytes(pcm_bytes))
        for chunk in chunks:
            frame = rtc.AudioFrame(
                data=bytearray(chunk),
                sample_rate=self.sample_rate,
                num_channels=1,
                samples_per_channel=self._samples_per_10ms,
            )
            self._apm.process_reverse_stream(frame)
            self.far_frames_10ms += 1
        return len(chunks)

    def process_near_end(self, pcm_bytes: bytes | bytearray | memoryview) -> bytes:
        """Remove far-end echo from near-end (downlink) 16-bit mono PCM in 10ms frames."""
        if not pcm_bytes:
            return b""
        chunks = self._near_framer.feed(bytes(pcm_bytes))
        if not chunks:
            return b""
        out = bytearray()
        for chunk in chunks:
            in_rms, in_peak = pcm16_stats(chunk)
            if in_rms > self.near_in_max_rms:
                self.near_in_max_rms = in_rms
            if in_peak > self.near_in_peak:
                self.near_in_peak = in_peak

            self._apm.set_stream_delay_ms(self.stream_delay_ms)
            frame = rtc.AudioFrame(
                data=bytearray(chunk),
                sample_rate=self.sample_rate,
                num_channels=1,
                samples_per_channel=self._samples_per_10ms,
            )
            self._apm.process_stream(frame)
            processed = bytes(frame.data)

            out_rms, out_peak = pcm16_stats(processed)
            if out_rms > self.near_out_max_rms:
                self.near_out_max_rms = out_rms
            if out_peak > self.near_out_peak:
                self.near_out_peak = out_peak

            out.extend(processed)
            self.near_frames_10ms += 1
        return bytes(out)

    def reset_far_end(self) -> None:
        """Drop partial buffered far-end tail on uplink flush while keeping the converged AEC filter."""
        self._far_framer.clear()

    def reset(self) -> None:
        """Reset framers, AEC3 state, and telemetry counters."""
        self._far_framer.clear()
        self._near_framer.clear()
        self._apm = self._create_apm()
        self.far_frames_10ms = 0
        self.near_frames_10ms = 0
        self.near_in_max_rms = 0.0
        self.near_out_max_rms = 0.0
        self.near_in_peak = 0
        self.near_out_peak = 0

    def stats_dict(self) -> dict[str, Any]:
        return {
            "stream_delay_ms": self.stream_delay_ms,
            "far_frames_10ms": self.far_frames_10ms,
            "near_frames_10ms": self.near_frames_10ms,
            "near_in_max_rms": round(self.near_in_max_rms, 6),
            "near_out_max_rms": round(self.near_out_max_rms, 6),
            "near_in_peak": self.near_in_peak,
            "near_out_peak": self.near_out_peak,
        }


def encode_wire_frame(frame_type: FrameType | int, payload: bytes = b"") -> bytes:
    """Encode a 5-byte header + payload binary wire frame for TCP 18766."""
    if len(payload) > MAX_WIRE_PAYLOAD_BYTES:
        raise ValueError(f"Payload exceeds maximum wire size: {len(payload)}")
    return struct.pack("!BI", int(frame_type), len(payload)) + payload


async def read_wire_frame(reader: asyncio.StreamReader) -> tuple[FrameType, bytes]:
    """Read one framed message from an asyncio StreamReader."""
    header = await reader.readexactly(5)
    raw_type, length = struct.unpack("!BI", header)
    if length > MAX_WIRE_PAYLOAD_BYTES:
        raise ValueError(f"Wire frame length exceeds cap: {length}")
    payload = await reader.readexactly(length) if length > 0 else b""
    return FrameType(raw_type), payload
