from __future__ import annotations

import importlib
import subprocess
import sys
from pathlib import Path

from call_agent.cli import build_parser
from call_agent.config import AppConfig, GatewayConfig, env_get, load_config
from call_agent.mcp_server import create_mcp_server
from call_agent.notifier import CallSummaryPayload, format_korean_notification
from call_agent.phone_client import CallAgentBridgeClient, Flip4UsbBridgeClient, HttpPhoneClient

REPO_ROOT = Path(__file__).resolve().parents[1]
LEGACY_MODULES = (
    "agent_worker",
    "audio_utils",
    "booking_client",
    "cli",
    "config",
    "livekit_gateway",
    "mcp_server",
    "notifier",
    "phone_client",
    "sms_responder",
    "store",
)


def test_legacy_package_shim_aliases_call_agent_modules():
    call_agent = importlib.import_module("call_agent")
    legacy_pkg = importlib.import_module("flip4_call_agent")
    assert legacy_pkg.__version__ == call_agent.__version__

    for name in LEGACY_MODULES:
        new_mod = importlib.import_module(f"call_agent.{name}")
        legacy_mod = importlib.import_module(f"flip4_call_agent.{name}")
        assert legacy_mod is new_mod
        assert sys.modules[f"flip4_call_agent.{name}"] is new_mod

    from flip4_call_agent.phone_client import CallAgentBridgeClient as LegacyCallAgentBridgeClient

    assert LegacyCallAgentBridgeClient is CallAgentBridgeClient


def test_bridge_client_dual_alias_identity():
    assert Flip4UsbBridgeClient is CallAgentBridgeClient
    assert HttpPhoneClient is CallAgentBridgeClient


def test_legacy_cli_module_entrypoint_prints_call_agent_usage():
    proc = subprocess.run(
        [sys.executable, "-m", "flip4_call_agent.cli", "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "usage: call-agent" in proc.stdout


def _clear_env(monkeypatch, *names: str) -> None:
    for name in names:
        monkeypatch.delenv(name, raising=False)


def test_env_get_prioritizes_call_agent_and_falls_back_to_flip4(monkeypatch):
    _clear_env(monkeypatch, "CALL_AGENT_ADB_SERIAL", "FLIP4_ADB_SERIAL")
    assert env_get("CALL_AGENT_ADB_SERIAL", "FLIP4_ADB_SERIAL", "fallback") == "fallback"

    monkeypatch.setenv("FLIP4_ADB_SERIAL", "legacy-serial")
    assert env_get("CALL_AGENT_ADB_SERIAL", "FLIP4_ADB_SERIAL") == "legacy-serial"

    monkeypatch.setenv("CALL_AGENT_ADB_SERIAL", "new-serial")
    assert env_get("CALL_AGENT_ADB_SERIAL", "FLIP4_ADB_SERIAL") == "new-serial"


def test_load_config_env_priority_and_legacy_fallback(monkeypatch):
    keys = (
        "CALL_AGENT_CONFIG_PATH",
        "FLIP4_CONFIG_PATH",
        "CALL_AGENT_ADB_SERIAL",
        "FLIP4_ADB_SERIAL",
        "ADB_SERIAL",
        "CALL_AGENT_BRIDGE_TOKEN",
        "BRIDGE_AUTH_TOKEN",
        "FLIP4_BRIDGE_TOKEN",
        "CALL_AGENT_DB_PATH",
        "FLIP4_DB_PATH",
    )
    _clear_env(monkeypatch, *keys)

    monkeypatch.setenv("ADB_SERIAL", "generic-serial")
    cfg = load_config(REPO_ROOT / "config.example.yaml", load_env=False)
    assert cfg.bridge.adb_serial == "generic-serial"

    monkeypatch.setenv("FLIP4_ADB_SERIAL", "legacy-serial")
    monkeypatch.setenv("FLIP4_BRIDGE_TOKEN", "legacy-token")
    monkeypatch.setenv("FLIP4_DB_PATH", "/tmp/legacy.db")
    cfg = load_config(REPO_ROOT / "config.example.yaml", load_env=False)
    assert cfg.bridge.adb_serial == "legacy-serial"
    assert cfg.bridge.auth_token == "legacy-token"
    assert cfg.gateway.db_path == "/tmp/legacy.db"

    monkeypatch.setenv("BRIDGE_AUTH_TOKEN", "generic-token")
    cfg = load_config(REPO_ROOT / "config.example.yaml", load_env=False)
    assert cfg.bridge.auth_token == "generic-token"

    monkeypatch.setenv("CALL_AGENT_ADB_SERIAL", "new-serial")
    monkeypatch.setenv("CALL_AGENT_BRIDGE_TOKEN", "new-token")
    monkeypatch.setenv("CALL_AGENT_DB_PATH", "/tmp/new.db")
    cfg = load_config(REPO_ROOT / "config.example.yaml", load_env=False)
    assert cfg.bridge.adb_serial == "new-serial"
    assert cfg.bridge.auth_token == "new-token"
    assert cfg.gateway.db_path == "/tmp/new.db"


def test_load_config_path_env_priority_and_legacy_fallback(tmp_path: Path, monkeypatch):
    _clear_env(monkeypatch, "CALL_AGENT_CONFIG_PATH", "FLIP4_CONFIG_PATH")
    monkeypatch.chdir(tmp_path)

    legacy_cfg = tmp_path / "legacy.yaml"
    legacy_cfg.write_text("gateway:\n  agent_name: legacy-agent\n", encoding="utf-8")
    new_cfg = tmp_path / "new.yaml"
    new_cfg.write_text("gateway:\n  agent_name: new-agent\n", encoding="utf-8")

    monkeypatch.setenv("FLIP4_CONFIG_PATH", str(legacy_cfg))
    assert load_config(load_env=False).gateway.agent_name == "legacy-agent"

    monkeypatch.setenv("CALL_AGENT_CONFIG_PATH", str(new_cfg))
    assert load_config(load_env=False).gateway.agent_name == "new-agent"


def test_defaults_use_call_agent_identifiers():
    assert GatewayConfig().agent_name == "call-agent"
    assert AppConfig().gateway.agent_name == "call-agent"
    assert load_config(REPO_ROOT / "config.example.yaml", load_env=False).gateway.agent_name == "call-agent"
    assert load_config(REPO_ROOT / "deploy/config.lxc.example.yaml", load_env=False).gateway.agent_name == "call-agent"

    parser = build_parser()
    assert parser.prog == "call-agent"
    assert parser.parse_args(["agent", "--mode", "start"]).mode == "start"

    server = create_mcp_server(AppConfig())
    assert server.name == "call-agent"

    worker_source = (REPO_ROOT / "src/call_agent/agent_worker.py").read_text(encoding="utf-8")
    assert '@server.rtc_session(agent_name="call-agent")' in worker_source


def test_notification_prefix_uses_call_agent():
    payload = CallSummaryPayload(
        call_id="call-1",
        direction="inbound",
        remote_number="01000000000",
        status="completed",
    )
    text = format_korean_notification(payload)
    assert text.startswith("[call agent 통화 요약]")


def test_deploy_units_and_pyproject_keep_dual_names():
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'name = "call-agent"' in pyproject
    assert 'call-agent = "call_agent.cli:main"' in pyproject
    assert 'flip4-call-agent = "call_agent.cli:main"' in pyproject
    assert 'packages = ["src/call_agent", "src/flip4_call_agent"]' in pyproject

    new_units = {
        "call-agent-gateway.service": (
            "User=call-agent",
            "/opt/call-agent",
            "CALL_AGENT_CONFIG_PATH=/etc/call-agent/config.yaml",
            "call-agent --config /etc/call-agent/config.yaml gateway",
        ),
        "call-agent-worker.service": (
            "After=network-online.target call-agent-gateway.service",
            "call-agent --config /etc/call-agent/config.yaml agent --mode start",
        ),
        "call-agent-mcp.service": (
            "call-agent --config /etc/call-agent/config.yaml mcp --transport streamable-http",
        ),
    }
    for filename, snippets in new_units.items():
        text = (REPO_ROOT / "deploy" / filename).read_text(encoding="utf-8")
        for snippet in snippets:
            assert snippet in text

    for legacy in (
        "flip4-gateway.service",
        "flip4-agent.service",
        "flip4-mcp.service",
    ):
        assert (REPO_ROOT / "deploy" / legacy).is_file()
