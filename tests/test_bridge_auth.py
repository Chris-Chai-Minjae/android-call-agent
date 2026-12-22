from __future__ import annotations

import asyncio
from pathlib import Path
import shutil
import subprocess
from typing import Any

import httpx
import pytest

from call_agent import phone_client as pc_mod
from call_agent.audio_utils import FrameType, encode_wire_frame, read_wire_frame
from call_agent.config import BridgeConfig, load_config
from call_agent.phone_client import CallAgentBridgeClient, HttpPhoneClient


def test_frame_type_ctrl_auth_and_wire_roundtrip():
    assert FrameType.CTRL_AUTH == 0x08
    assert HttpPhoneClient is CallAgentBridgeClient


async def test_ctrl_auth_wire_frame_encode_decode():
    wire = encode_wire_frame(FrameType.CTRL_AUTH, b"token-123")
    reader = asyncio.StreamReader()
    reader.feed_data(wire)
    reader.feed_eof()
    ftype, payload = await read_wire_frame(reader)
    assert ftype == FrameType.CTRL_AUTH
    assert payload == b"token-123"


def test_bridge_auth_token_config_and_env_override(monkeypatch):
    cfg = BridgeConfig()
    assert cfg.auth_token == ""

    monkeypatch.delenv("BRIDGE_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("CALL_AGENT_BRIDGE_TOKEN", raising=False)
    monkeypatch.setenv("FLIP4_BRIDGE_TOKEN", "lan-shared-secret")
    loaded = load_config(Path("config.example.yaml"), load_env=False)
    assert loaded.bridge.auth_token == "lan-shared-secret"

    monkeypatch.setenv("BRIDGE_AUTH_TOKEN", "generic-shared-secret")
    loaded_generic = load_config(Path("config.example.yaml"), load_env=False)
    assert loaded_generic.bridge.auth_token == "generic-shared-secret"


def test_deploy_lxc_example_yaml_loads_cleanly():
    lxc_cfg = load_config(Path("deploy/config.lxc.example.yaml"), load_env=False)
    assert lxc_cfg.inbound.mode == "disabled"
    assert lxc_cfg.sms.inbound_reply_mode == "disabled"
    assert lxc_cfg.booking_api.enabled is False
    assert lxc_cfg.booking_api.base_url == "http://127.0.0.1:8080"
    assert lxc_cfg.bridge.adb_serial == "<YOUR_ADB_SERIAL>"
    assert lxc_cfg.bridge.host == "192.168.0.100"
    assert lxc_cfg.bridge.auto_adb_forward is False
    assert lxc_cfg.bridge.auth_token == ""
    assert lxc_cfg.voice_pipeline.realtime.model == "openai/gpt-realtime-2.1"
    assert lxc_cfg.voice_pipeline.realtime.voice == "marin"
    assert lxc_cfg.voice_pipeline.realtime.speed == 1.08


async def test_http_phone_client_attaches_bearer_auth_to_http_ws_and_audio(monkeypatch):
    seen_http_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_http_auth.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"status": "ok"})

    # 1. With auth_token set: HTTP attaches Authorization: Bearer, WS passes additional_headers, TCP sends CTRL_AUTH first
    client = HttpPhoneClient(
        BridgeConfig(
            host="127.0.0.1",
            control_port=18765,
            audio_port=18766,
            auth_token="lan-secret-999",
            auto_adb_forward=False,
        )
    )
    client._http = httpx.AsyncClient(
        base_url=client.base_url,
        headers=client._auth_headers(),
        transport=httpx.MockTransport(handler),
    )
    try:
        health = await client.health()
        assert health == {"status": "ok"}
        assert seen_http_auth == ["Bearer lan-secret-999"]
    finally:
        await client.close()

    ws_connect_calls: list[dict[str, Any]] = []

    class FakeWs:
        async def __aenter__(self) -> "FakeWs":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        def __aiter__(self) -> "FakeWs":
            return self

        async def __anext__(self) -> str:
            raise StopAsyncIteration

    def fake_ws_connect(url: str, **kwargs: Any) -> FakeWs:
        ws_connect_calls.append({"url": url, **kwargs})
        client._closed = True
        return FakeWs()

    monkeypatch.setattr(pc_mod.websockets, "connect", fake_ws_connect)
    client._closed = False
    async for _ in client.events():
        pass
    assert len(ws_connect_calls) == 1
    assert ws_connect_calls[0]["additional_headers"] == {"Authorization": "Bearer lan-secret-999"}

    # TCP audio stream handshake with CTRL_AUTH before CTRL_START_STREAM
    received_frames: list[tuple[FrameType, bytes]] = []
    got_start = asyncio.Event()

    async def handle_audio(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                ftype, payload = await read_wire_frame(reader)
                received_frames.append((ftype, payload))
                if ftype == FrameType.CTRL_START_STREAM:
                    got_start.set()
                if ftype == FrameType.CTRL_STOP_STREAM:
                    break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle_audio, "127.0.0.1", 0)
    audio_port = server.sockets[0].getsockname()[1]
    auth_tcp_client = HttpPhoneClient(
        BridgeConfig(
            host="127.0.0.1",
            control_port=18765,
            audio_port=audio_port,
            auth_token="lan-secret-999",
            auto_adb_forward=False,
        )
    )
    try:
        await auth_tcp_client.start_audio_stream()
        await asyncio.wait_for(got_start.wait(), timeout=2.0)
        assert received_frames[0] == (FrameType.CTRL_AUTH, b"lan-secret-999")
        assert received_frames[1] == (FrameType.CTRL_START_STREAM, b"")
    finally:
        await auth_tcp_client.close()
        server.close()
        await server.wait_closed()


async def test_http_phone_client_without_token_omits_auth_headers_and_ctrl_auth(monkeypatch):
    client = HttpPhoneClient(
        BridgeConfig(host="127.0.0.1", control_port=18765, audio_port=18766, auth_token="", auto_adb_forward=False)
    )
    assert client._auth_headers() == {}

    ws_calls: list[dict[str, Any]] = []

    class FakeWs:
        async def __aenter__(self) -> "FakeWs":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        def __aiter__(self) -> "FakeWs":
            return self

        async def __anext__(self) -> str:
            raise StopAsyncIteration

    def fake_ws_connect(url: str, **kwargs: Any) -> FakeWs:
        ws_calls.append({"url": url, **kwargs})
        client._closed = True
        return FakeWs()

    monkeypatch.setattr(pc_mod.websockets, "connect", fake_ws_connect)
    client._closed = False
    async for _ in client.events():
        pass
    assert "additional_headers" not in ws_calls[0]

    received_frames: list[tuple[FrameType, bytes]] = []
    got_start = asyncio.Event()

    async def handle_audio(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                ftype, payload = await read_wire_frame(reader)
                received_frames.append((ftype, payload))
                if ftype == FrameType.CTRL_START_STREAM:
                    got_start.set()
                if ftype == FrameType.CTRL_STOP_STREAM:
                    break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle_audio, "127.0.0.1", 0)
    audio_port = server.sockets[0].getsockname()[1]
    plain_client = HttpPhoneClient(
        BridgeConfig(host="127.0.0.1", control_port=18765, audio_port=audio_port, auth_token="", auto_adb_forward=False)
    )
    try:
        await plain_client.start_audio_stream()
        await asyncio.wait_for(got_start.wait(), timeout=2.0)
        assert received_frames[0] == (FrameType.CTRL_START_STREAM, b"")
    finally:
        await plain_client.close()
        server.close()
        await server.wait_closed()


def test_bridge_scripts_shell_syntax():
    checks = (
        ("bash", "android-bridge/scripts/build_and_deploy.sh"),
        ("bash", "android-bridge/scripts/enable_battery_protect.sh"),
        ("bash", "android-bridge/scripts/verify_bridge.sh"),
        ("sh", "android-bridge/scripts/magisk_service_flip4_bridge.sh"),
    )
    for shell_bin, script in checks:
        res = subprocess.run([shell_bin, "-n", script], capture_output=True, text=True)
        assert res.returncode == 0, f"{script} syntax check failed: {res.stderr}"


def test_android_bridge_javac_d8_zero_anonymous_classes_and_jvm_self_tests(tmp_path: Path):
    android_jar = Path.home() / "Library/Android/sdk/platforms/android-34/android.jar"
    d8_bin = Path.home() / "Library/Android/sdk/build-tools/34.0.0/d8"
    if not android_jar.is_file() or not d8_bin.is_file() or shutil.which("javac") is None:
        pytest.skip("Android SDK platform/d8 or javac unavailable in environment")

    classes_dir = tmp_path / "classes"
    dex_dir = tmp_path / "dex"
    classes_dir.mkdir(parents=True)
    dex_dir.mkdir(parents=True)

    src_files = sorted(str(p) for p in Path("android-bridge/src").rglob("*.java"))
    test_files = sorted(str(p) for p in Path("android-bridge/test").rglob("*.java"))
    assert src_files and test_files

    # 1. Compile production sources and verify ZERO anonymous inner classes ($1, $2, ...)
    res_javac = subprocess.run(
        [
            "javac",
            "-source",
            "11",
            "-target",
            "11",
            "-Xlint:-options",
            "-classpath",
            str(android_jar),
            "-d",
            str(classes_dir),
            *src_files,
        ],
        capture_output=True,
        text=True,
    )
    assert res_javac.returncode == 0, f"javac src failed: {res_javac.stderr}"

    anon_classes = [p.name for p in classes_dir.rglob("*.class") if "$" in p.stem and p.stem.split("$")[-1].isdigit()]
    assert anon_classes == [], f"Anonymous inner classes break d8: {anon_classes}"

    # 2. Dex production classes with d8 --min-api 31
    prod_class_files = sorted(str(p) for p in classes_dir.rglob("*.class"))
    res_d8 = subprocess.run(
        [
            str(d8_bin),
            "--min-api",
            "31",
            "--lib",
            str(android_jar),
            "--output",
            str(dex_dir),
            *prod_class_files,
        ],
        capture_output=True,
        text=True,
    )
    assert res_d8.returncode == 0, f"d8 failed: {res_d8.stderr}"
    assert (dex_dir / "classes.dex").is_file()

    # 3. Compile pure-JVM test sources and run MmsLmsSelfTest + BridgeAuthSelfTest
    res_javac_tests = subprocess.run(
        [
            "javac",
            "-source",
            "11",
            "-target",
            "11",
            "-Xlint:-options",
            "-classpath",
            f"{classes_dir}:{android_jar}",
            "-d",
            str(classes_dir),
            *test_files,
        ],
        capture_output=True,
        text=True,
    )
    assert res_javac_tests.returncode == 0, f"javac tests failed: {res_javac_tests.stderr}"

    test_anon = [p.name for p in classes_dir.rglob("*.class") if "$" in p.stem and p.stem.split("$")[-1].isdigit()]
    assert test_anon == [], f"Anonymous inner classes in test sources: {test_anon}"

    for main_cls in ("com.flip4.bridge.MmsLmsSelfTest", "com.flip4.bridge.BridgeAuthSelfTest"):
        res_run = subprocess.run(
            ["java", "-cp", f"{classes_dir}:{android_jar}", main_cls],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert res_run.returncode == 0, f"{main_cls} failed:\nstdout={res_run.stdout}\nstderr={res_run.stderr}"
        assert "ALL PASSED" in res_run.stdout
