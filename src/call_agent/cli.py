from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
from typing import Sequence

from .agent_worker import run_agent_worker
from .config import AppConfig, load_config
from .livekit_gateway import CallGateway, LiveKitRoomConnector
from .mcp_server import run_mcp_http_server, run_mcp_server
from .phone_client import CallAgentBridgeClient
from .store import CallStore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="call-agent",
        description="Rooted Samsung Android (12~14) LiveKit + Cartesia bidirectional call agent CLI",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to YAML config file (defaults to CALL_AGENT_CONFIG_PATH (legacy FLIP4_CONFIG_PATH) or ./config.yaml)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("gateway", help="Run Android bridge client, LiveKit gateway, and HTTP control API")

    agent_p = sub.add_parser("agent", help="Run LiveKit AgentServer worker (call-agent)")
    agent_p.add_argument(
        "--mode",
        default="start",
        choices=["start", "dev", "connect"],
        help="LiveKit Agents worker CLI subcommand",
    )

    mcp_p = sub.add_parser("mcp", help="Run MCP server (stdio or Streamable HTTP)")
    mcp_p.add_argument(
        "--transport",
        default="stdio",
        choices=["stdio", "streamable-http"],
        help="MCP transport protocol",
    )
    mcp_p.add_argument("--host", default=None, help="Bind host for streamable-http transport")
    mcp_p.add_argument("--port", type=int, default=None, help="Bind port for streamable-http transport")
    mcp_p.add_argument("--path", default=None, help="Endpoint path for streamable-http transport")

    status_p = sub.add_parser("status", help="Inspect gateway and Android bridge health status")
    status_p.add_argument("--bridge-only", action="store_true", help="Query Android bridge directly")

    calls_p = sub.add_parser("calls", help="List recent calls or view one call's transcript")
    calls_p.add_argument("--limit", type=int, default=10, help="Number of recent calls to show")
    calls_p.add_argument("--detail", default=None, help="Call ID to inspect in full")

    return parser


async def _run_gateway(cfg: AppConfig) -> None:
    phone = CallAgentBridgeClient(cfg.bridge)
    connector = LiveKitRoomConnector()
    store = CallStore(cfg.gateway.db_path)
    gateway = CallGateway(cfg, phone, connector, store)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await gateway.start(start_http_api=True)
    logging.getLogger(__name__).info(
        "Gateway listening on http://%s:%s (bridge %s:%s, inbound.mode=%s)",
        cfg.gateway.host,
        gateway.bound_port,
        cfg.bridge.host,
        cfg.bridge.control_port,
        cfg.inbound.mode,
    )
    try:
        await stop_event.wait()
    finally:
        await gateway.stop()


async def _run_status(cfg: AppConfig, *, bridge_only: bool) -> dict:
    if not bridge_only:
        import httpx

        headers = {"Authorization": f"Bearer {cfg.gateway.auth_token}"} if cfg.gateway.auth_token else {}
        url = f"http://{cfg.gateway.host}:{cfg.gateway.port}/health"
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                return resp.json()
        except Exception:
            pass

    bridge = CallAgentBridgeClient(cfg.bridge)
    await bridge.connect()
    try:
        return {"gateway": "offline", "phone_bridge": await bridge.health()}
    finally:
        await bridge.close()


async def _run_calls(cfg: AppConfig, *, limit: int, detail: str | None) -> dict:
    store = CallStore(cfg.gateway.db_path)
    await store.initialize()
    try:
        if detail:
            rec = await store.get_call_detail(detail)
            return rec.model_dump() if rec is not None else {"error": "call not found", "call_id": detail}
        records = await store.list_recent_calls(limit=limit)
        return {"calls": [r.model_dump() for r in records]}
    finally:
        await store.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    if args.config:
        os.environ["CALL_AGENT_CONFIG_PATH"] = args.config
    cfg = load_config(args.config)

    if args.command == "gateway":
        asyncio.run(_run_gateway(cfg))
        return 0
    if args.command == "agent":
        sys.argv = ["call-agent-worker", args.mode]
        run_agent_worker()
        return 0
    if args.command == "mcp":
        if args.transport == "streamable-http":
            run_mcp_http_server(cfg, host=args.host, port=args.port, path=args.path)
        else:
            run_mcp_server(cfg)
        return 0
    if args.command == "status":
        out = asyncio.run(_run_status(cfg, bridge_only=args.bridge_only))
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    if args.command == "calls":
        out = asyncio.run(_run_calls(cfg, limit=args.limit, detail=args.detail))
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
