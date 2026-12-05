import asyncio
import math
import struct

from flip4_call_agent.audio_utils import (
    AEC_BYTES_PER_FRAME,
    BYTES_PER_MONO_FRAME,
    BYTES_PER_STEREO_FRAME,
    FrameType,
    PcmFramer,
    SAMPLE_RATE,
    WebRtcEchoCanceller,
    encode_wire_frame,
    mono_to_stereo_pcm16,
    pcm16_rms,
    pcm16_stats,
    read_wire_frame,
    stereo_to_mono_pcm16,
)


def _synth_voice_band_samples(
    num_samples: int,
    *,
    sample_rate: int = SAMPLE_RATE,
    f0_base: float = 180.0,
    mod_hz: float = 3.7,
    seed: int = 42,
    amplitude: float = 14000.0,
) -> list[int]:
    out: list[int] = []
    state = seed
    for i in range(num_samples):
        t = i / sample_rate
        env = 0.5 + 0.5 * math.sin(2.0 * math.pi * mod_hz * t)
        f0 = f0_base + 35.0 * math.sin(2.0 * math.pi * (mod_hz * 0.51) * t)
        val = 0.0
        for h, amp in ((1, 0.4), (2, 0.3), (3, 0.25), (5, 0.2), (7, 0.15), (11, 0.12), (15, 0.08)):
            val += amp * math.sin(2.0 * math.pi * (f0 * h) * t + h * 0.7)
        state = (state * 1103515245 + 12345) & 0x7FFFFFFF
        noise = (state / 0x7FFFFFFF) - 0.5
        sample = int(env * (0.7 * val + 0.35 * noise) * amplitude)
        out.append(max(-32768, min(32767, sample)))
    return out


def test_mono_to_stereo_and_back():
    mono = struct.pack("<4h", 100, -200, 32767, -32768)
    stereo = mono_to_stereo_pcm16(mono)
    assert len(stereo) == len(mono) * 2
    assert struct.unpack("<8h", stereo) == (100, 100, -200, -200, 32767, 32767, -32768, -32768)
    roundtrip = stereo_to_mono_pcm16(stereo)
    assert roundtrip == mono


def test_pcm_framer_20ms_640_bytes():
    framer = PcmFramer(BYTES_PER_MONO_FRAME)
    assert BYTES_PER_MONO_FRAME == 640
    assert BYTES_PER_STEREO_FRAME == 1280

    assert framer.feed(b"\x01\x02" * 200) == []  # 400 bytes
    frames = framer.feed(b"\x03\x04" * 200)  # +400 = 800 bytes -> 1 frame + 160 remainder
    assert len(frames) == 1
    assert len(frames[0]) == 640
    tail = framer.flush(pad_zero=True)
    assert tail is not None
    assert len(tail) == 640
    assert tail[160:] == b"\x00" * 480


def test_pcm16_rms():
    silence = b"\x00" * 640
    assert pcm16_rms(silence) == 0.0
    loud = struct.pack("<320h", *([16384] * 320))
    assert abs(pcm16_rms(loud) - 0.5) < 0.01


def test_pcm16_stats():
    assert pcm16_stats(b"\x00" * 640) == (0.0, 0)
    clamped = struct.pack("<2h", -32768, 12000)
    rms, peak = pcm16_stats(clamped)
    assert peak == 32767
    assert 0.7 < rms < 0.8


async def test_wire_frame_encode_and_read():
    payload = b"\x11\x22\x33\x44"
    wire = encode_wire_frame(FrameType.PCM_UPLINK, payload)
    reader = asyncio.StreamReader()
    reader.feed_data(wire)
    reader.feed_eof()
    ftype, decoded = await read_wire_frame(reader)
    assert ftype == FrameType.PCM_UPLINK
    assert decoded == payload


def test_webrtc_echo_canceller_pure_echo_erle_and_immutability():
    assert AEC_BYTES_PER_FRAME == 320
    aec = WebRtcEchoCanceller(stream_delay_ms=120, noise_suppression=True, high_pass_filter=True)

    total_samples = SAMPLE_RATE * 4  # 4 seconds
    delay_samples = SAMPLE_RATE * 120 // 1000
    far_samples = _synth_voice_band_samples(total_samples, f0_base=180.0, mod_hz=3.7, seed=42)
    echo_samples = [0] * delay_samples + [int(s * 0.7) for s in far_samples[:-delay_samples]]

    chunk_samples = 320  # 20ms = 640 bytes
    in_chunks: list[bytes] = []
    out_chunks: list[bytes] = []

    for start in range(0, total_samples, chunk_samples):
        far_bytes = struct.pack(f"<{chunk_samples}h", *far_samples[start : start + chunk_samples])
        far_mutable = bytearray(far_bytes)
        processed_10ms = aec.feed_far_end(far_mutable)
        assert processed_10ms == 2
        assert bytes(far_mutable) == far_bytes  # input must never be mutated in-place

        near_bytes = struct.pack(f"<{chunk_samples}h", *echo_samples[start : start + chunk_samples])
        out_bytes = aec.process_near_end(near_bytes)
        assert len(out_bytes) == len(near_bytes) == BYTES_PER_MONO_FRAME
        in_chunks.append(near_bytes)
        out_chunks.append(out_bytes)

    # Check converged tail (sec 2..4 = chunks 100..200)
    tail_in = b"".join(in_chunks[100:])
    tail_out = b"".join(out_chunks[100:])
    in_rms = pcm16_rms(tail_in)
    out_rms = pcm16_rms(tail_out)
    erle_db = 20.0 * math.log10((in_rms + 1e-12) / (out_rms + 1e-12))

    assert erle_db >= 12.0, f"Expected >= 12 dB pure echo ERLE, got {erle_db:.2f} dB"
    assert aec.far_frames_10ms == 400
    assert aec.near_frames_10ms == 400
    assert aec.near_in_max_rms > aec.near_out_max_rms * 0.5
    assert aec.near_in_peak > 0
    assert aec.near_out_peak >= 0


def test_webrtc_echo_canceller_double_talk_preserves_caller_speech():
    aec = WebRtcEchoCanceller(stream_delay_ms=120, noise_suppression=True, high_pass_filter=True)

    total_samples = SAMPLE_RATE * 5  # 3s pure echo convergence + 2s double-talk
    delay_samples = SAMPLE_RATE * 120 // 1000
    far_samples = _synth_voice_band_samples(total_samples, f0_base=180.0, mod_hz=3.7, seed=42)
    caller_full = _synth_voice_band_samples(total_samples, f0_base=245.0, mod_hz=4.3, seed=999)
    caller_samples = [0] * (SAMPLE_RATE * 3) + caller_full[SAMPLE_RATE * 3 :]

    echo_samples = [0] * delay_samples + [int(s * 0.7) for s in far_samples[:-delay_samples]]
    near_mix = [max(-32768, min(32767, e + c)) for e, c in zip(echo_samples, caller_samples)]

    chunk_samples = 320
    in_chunks: list[bytes] = []
    out_chunks: list[bytes] = []
    for start in range(0, total_samples, chunk_samples):
        far_bytes = struct.pack(f"<{chunk_samples}h", *far_samples[start : start + chunk_samples])
        near_bytes = struct.pack(f"<{chunk_samples}h", *near_mix[start : start + chunk_samples])
        aec.feed_far_end(far_bytes)
        out_bytes = aec.process_near_end(near_bytes)
        in_chunks.append(near_bytes)
        out_chunks.append(out_bytes)

    # Pure echo segment (sec 2..3 = chunks 100..150)
    pure_echo_in_rms = pcm16_rms(b"".join(in_chunks[100:150]))
    pure_echo_out_rms = pcm16_rms(b"".join(out_chunks[100:150]))
    pure_erle_db = 20.0 * math.log10((pure_echo_in_rms + 1e-12) / (pure_echo_out_rms + 1e-12))
    assert pure_erle_db >= 12.0

    # Double-talk segment (sec 3..5 = chunks 150..250)
    caller_ref_rms = pcm16_rms(struct.pack(f"<{SAMPLE_RATE * 2}h", *caller_samples[SAMPLE_RATE * 3 :]))
    dt_out_rms = pcm16_rms(b"".join(out_chunks[150:]))
    assert dt_out_rms >= pure_echo_out_rms * 5.0
    assert dt_out_rms >= caller_ref_rms * 0.2


def test_webrtc_echo_canceller_reset_and_reset_far_end():
    aec = WebRtcEchoCanceller(stream_delay_ms=120)
    assert aec.feed_far_end(b"\x01\x00" * 80) == 0  # partial 5ms
    aec.reset_far_end()
    assert aec.feed_far_end(b"\x01\x00" * 160) == 1  # full 10ms cleanly after clear

    sample_chunk = struct.pack("<320h", *([4000] * 320))
    assert len(aec.process_near_end(sample_chunk)) == 640
    assert aec.far_frames_10ms == 1
    assert aec.near_frames_10ms == 2
    assert aec.near_in_peak == 4000

    aec.reset()
    snap = aec.stats_dict()
    assert snap["far_frames_10ms"] == 0
    assert snap["near_frames_10ms"] == 0
    assert snap["near_in_max_rms"] == 0.0
    assert snap["near_out_max_rms"] == 0.0
    assert snap["near_in_peak"] == 0
    assert snap["near_out_peak"] == 0


def test_webrtc_echo_canceller_delay_80ms_erle_and_double_talk():
    aec = WebRtcEchoCanceller()
    assert aec.stream_delay_ms == 80

    total_samples = SAMPLE_RATE * 5  # 3s pure echo + 2s double-talk
    delay_samples = SAMPLE_RATE * 80 // 1000
    far_samples = _synth_voice_band_samples(total_samples, f0_base=180.0, mod_hz=3.7, seed=42)
    caller_full = _synth_voice_band_samples(total_samples, f0_base=245.0, mod_hz=4.3, seed=999)
    caller_samples = [0] * (SAMPLE_RATE * 3) + caller_full[SAMPLE_RATE * 3 :]

    echo_samples = [0] * delay_samples + [int(s * 0.7) for s in far_samples[:-delay_samples]]
    near_mix = [max(-32768, min(32767, e + c)) for e, c in zip(echo_samples, caller_samples)]

    chunk_samples = 320
    in_chunks: list[bytes] = []
    out_chunks: list[bytes] = []
    for start in range(0, total_samples, chunk_samples):
        far_bytes = struct.pack(f"<{chunk_samples}h", *far_samples[start : start + chunk_samples])
        near_bytes = struct.pack(f"<{chunk_samples}h", *near_mix[start : start + chunk_samples])
        aec.feed_far_end(far_bytes)
        out_bytes = aec.process_near_end(near_bytes)
        in_chunks.append(near_bytes)
        out_chunks.append(out_bytes)

    pure_echo_in_rms = pcm16_rms(b"".join(in_chunks[100:150]))
    pure_echo_out_rms = pcm16_rms(b"".join(out_chunks[100:150]))
    pure_erle_db = 20.0 * math.log10((pure_echo_in_rms + 1e-12) / (pure_echo_out_rms + 1e-12))
    assert pure_erle_db >= 12.0, f"Expected >= 12 dB delay=80ms pure echo ERLE, got {pure_erle_db:.2f} dB"

    caller_ref_rms = pcm16_rms(struct.pack(f"<{SAMPLE_RATE * 2}h", *caller_samples[SAMPLE_RATE * 3 :]))
    dt_out_rms = pcm16_rms(b"".join(out_chunks[150:]))
    assert dt_out_rms >= pure_echo_out_rms * 5.0
    assert dt_out_rms >= caller_ref_rms * 0.2
