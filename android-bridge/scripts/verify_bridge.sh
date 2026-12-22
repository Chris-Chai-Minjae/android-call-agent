#!/usr/bin/env bash
set -euo pipefail

SERIAL="${ADB_SERIAL:-${CALL_AGENT_ADB_SERIAL:-${FLIP4_ADB_SERIAL:-}}}"
CONTROL_PORT="${BRIDGE_CONTROL_PORT:-18765}"
AUDIO_PORT="${BRIDGE_AUDIO_PORT:-18766}"

if [[ -n "$SERIAL" && "$SERIAL" != "<YOUR_ADB_SERIAL>" ]]; then
  ADB=(adb -s "$SERIAL")
else
  ADB=(adb)
fi
"${ADB[@]}" forward "tcp:${CONTROL_PORT}" "tcp:${CONTROL_PORT}"
"${ADB[@]}" forward "tcp:${AUDIO_PORT}" "tcp:${AUDIO_PORT}"

echo "=== 1. GET /health ==="
HEALTH_JSON="$(curl -sf "http://127.0.0.1:${CONTROL_PORT}/health")"
python3 -c '
import json, sys
data = json.loads(sys.argv[1])
print(json.dumps(data, indent=2, ensure_ascii=False))
assert data["status"] == "ok", data
state = data["call"]["state"]
assert state == "IDLE", f"Expected IDLE, got {state}"
assert len(data["telephony_audio_devices"]["telephony_inputs"]) >= 1, "No TYPE_TELEPHONY input found"
assert len(data["telephony_audio_devices"]["telephony_outputs"]) >= 1, "No TYPE_TELEPHONY output found"
' "$HEALTH_JSON"

echo "=== 2. GET /call/state ==="
CALL_JSON="$(curl -sf "http://127.0.0.1:${CONTROL_PORT}/call/state")"
python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print(json.dumps(d,indent=2)); assert d["state"]=="IDLE"' "$CALL_JSON"

echo "=== 3. GET /audio/probe (non-call AudioRecord/AudioTrack initialization probe) ==="
PROBE_JSON="$(curl -sf "http://127.0.0.1:${CONTROL_PORT}/audio/probe")"
python3 -c '
import json, sys
d = json.loads(sys.argv[1])
print(json.dumps(d, indent=2, ensure_ascii=False))
assert d["telephony_in_detected"] is True
assert d["telephony_out_detected"] is True
' "$PROBE_JSON"

echo "=== 4. WS /events & TCP ${AUDIO_PORT} PING ==="
python3 - "$CONTROL_PORT" "$AUDIO_PORT" <<'PYEOF'
import base64
import hashlib
import json
import os
import socket
import struct
import sys

control_port = int(sys.argv[1])
audio_port = int(sys.argv[2])

# Raw RFC6455 WebSocket handshake + first text frame read (stdlib only, no external deps)
key = base64.b64encode(os.urandom(16)).decode()
with socket.create_connection(("127.0.0.1", control_port), timeout=5) as ws:
    req = (
        f"GET /events HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{control_port}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("ascii")
    ws.sendall(req)
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = ws.recv(4096)
        if not chunk:
            raise RuntimeError("WS closed during handshake")
        buf += chunk
    hdr, rest = buf.split(b"\r\n\r\n", 1)
    assert b"101 Switching Protocols" in hdr, hdr
    expected_accept = base64.b64encode(
        hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
    ).decode()
    assert expected_accept.encode() in hdr, hdr

    while len(rest) < 2:
        rest += ws.recv(4096)
    length = rest[1] & 0x7F
    idx = 2
    if length == 126:
        while len(rest) < 4:
            rest += ws.recv(4096)
        length = struct.unpack("!H", rest[2:4])[0]
        idx = 4
    while len(rest) < idx + length:
        rest += ws.recv(4096)
    payload = json.loads(rest[idx:idx + length].decode("utf-8"))
    print("WS /events initial event:", json.dumps(payload))
    assert payload["event"] == "call_state" and payload["state"] == "IDLE"

# Framed TCP audio socket: read initial EVENT_STATUS (0x07), send CTRL_PING (0x06)
with socket.create_connection(("127.0.0.1", audio_port), timeout=5) as sock:
    def read_frame():
        hdr = b""
        while len(hdr) < 5:
            c = sock.recv(5 - len(hdr))
            if not c:
                raise EOFError("Audio socket closed")
            hdr += c
        ftype, flen = struct.unpack("!BI", hdr)
        data = b""
        while len(data) < flen:
            c = sock.recv(flen - len(data))
            if not c:
                raise EOFError("Audio payload truncated")
            data += c
        return ftype, data

    t1, p1 = read_frame()
    print(f"Audio initial frame: type=0x{t1:02x} payload={p1.decode('utf-8')}")
    assert t1 == 0x07
    sock.sendall(struct.pack("!BI", 0x06, 4) + b"ping")
    t2, p2 = read_frame()
    print(f"Audio ping reply: type=0x{t2:02x} payload={p2!r}")
    assert t2 == 0x06 and p2 == b"ping"
PYEOF

echo "=== BRIDGE VERIFICATION PASSED ==="
