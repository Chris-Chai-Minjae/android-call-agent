# Android Call Agent

**[한국어](README.md) · [English](README.en.md)**

<img src="docs/assets/logo.svg" alt="Android Call Agent logo" width="72">

**AI calling over Korean Android SIMs and international SIP, with Korean SMS/LMS and Chat+ reception.**

Connect a real SIM-enabled Samsung handset to **LiveKit Agents + OpenAI Realtime / Cartesia Pipeline + WebRTC AEC3** running on macOS, Linux, or a Proxmox LXC host. Edit only the `persona` block in `config.yaml` to adapt the assistant for clinics, law or tax offices, support desks, or reservation-based businesses. (Verified on Samsung Galaxy Z Flip 4, MIT License)

- **No USB cable required (wireless Wi-Fi LAN default):** Continuous runtime operation connects over a static Wi-Fi IP + `64`-char hex shared token (`Authorization: Bearer` and initial TCP audio frame `CTRL_AUTH 0x08`) + Magisk boot autostart (`auto_adb_forward: false`) with zero USB or ADB dependency. Even the one-time initial deploy works wirelessly via Android 12–14 **Wireless Debugging (`adb pair` / `adb connect`)**; USB loopback (`127.0.0.1`) is strictly optional for quick local testing.
- **Safe by default (`disabled`) + outbound safety guardrails:** `inbound.mode`, `outbound.mode`, and `sms.inbound_reply_mode` all ship set to `disabled`. Test with your own number in `whitelist` mode first. Outbound policy unconditionally hard-blocks emergency numbers (`112`, `119`, `911`, `110`, `1339`), paid `060` numbers, and `<8`-digit shortcodes (while allowing `1588-XXXX`), enforces `max_calls_per_hour: 10`, and supports `dry_run=True` preview checks.
- **Korean carrier SMS / LMS / RCS support:** Messages up to `80` bytes (EUC-KR) and `68` characters send as standard SMS; longer Korean messages are encoded in pure Java (`MmsPduBuilder.java`) as a single OMA-TS-MMS-ENC v1.2 `M-Send.req` LMS PDU (`<=2000B`), avoiding carrier UDH multipart drops. Inbound polling covers SMS, Samsung Chat+ (RCS), and MMS.
- **Local SQLite ledger & Streamable HTTP MCP:** Call records, transcripts, SMS logs, and webhook status live in local `data/calls.db`, and `call-agent mcp` serves `19` tools plus `personal`/`organization` outbound profiles over both local `stdio` and remote Streamable HTTP (`/mcp`, `:18781`, Bearer auth + `allowed_hosts`).

## Hybrid calling

One `call-agent` worker and one gateway serve both outbound routes. They share a SQLite ledger and one MCP server with 19 tools.

| Number with `transport=auto` | Route |
|---|---|
| Korean domestic (`010`, `1588-XXXX`, `+82`) | `android` via the Android SIM bridge |
| Non-Korean E.164 (e.g. `+1`, `+81`) | `sip` via LiveKit Cloud `CreateSIPParticipant` and Twilio Elastic SIP |

**SIP-only operation requires neither Android hardware nor root.** Set `bridge.auto_adb_forward: false` to skip ADB. Defaults are `outbound.mode: disabled`, `sip.enabled: false` and `sip.dry_run: true`. SIP dry runs do not protect Android calls. See [SIP configuration](deploy/sip.env.example).

A default dialer (`InCallService`) or ADB shell (`uid 2000`) can detect, answer, reject and place calls without root, subject to device and permission checks. The current bridge uses Magisk `uid 0` for two-way digital audio (RX `VOICE_DOWNLINK`/`VOICE_CALL`, TX `VOICE_TX`/Samsung DSP), Samsung Chat+ reception and unattended recovery after reboot. Live calls without root remain unverified.

`PreDialGuard` checks destinations, `IvrNavigator` handles menus, `HoldDetector` detects holds and `EtiquetteGate` checks farewells. EvidenceExtractor (`extract_evidence`) fails closed when the transcript lacks supporting evidence. See [MIT attribution for voice-inquiry-mcp](THIRD_PARTY_NOTICES.md).

**Quick links** · [Landing Page (한국어 · English)](https://chris-chai-minjae.github.io/android-call-agent/?lang=en) · [Setup & Operations Guide](https://chris-chai-minjae.github.io/android-call-agent/guide.en.html) · [Detailed Manual (KO)](MANUAL.md) · [MIT License](LICENSE)

---

## At a Glance: Why & How It Works

### 1) Solving South Korea's Business-Only SIP Restriction
In South Korea, obtaining a telecom SIP trunk is effectively restricted to registered business contracts — individual builders and small teams cannot easily plug Twilio or SIP voice tutorials into a Korean mobile number. This project solves that by turning SIM-enabled rooted Samsung Android phones over Wi-Fi into live telephony bridges.

### 2) The 10-Second Mental Model
- **Run the AI agent brain on a server (PC, Linux, or Proxmox LXC), and connect it over Wi-Fi to Samsung smartphones with real `010` numbers to place calls, answer calls, and reply to SMS/LMS/RCS automatically.**
- During normal operation **no USB cable is needed**, and callers dial or text an ordinary mobile number just like any regular phone call.

```text
[Server: PC / Linux / Proxmox LXC (AI Agent Brain)]
        │  ▲  (Wi-Fi LAN · shared token, no USB at runtime)
        ▼  │
[Samsung Phone #1]        [Samsung Phone #2]        [Samsung Phone #N ...]
  • Front desk / clinic     • Booking & cancellations • Personal outbound assistant
```

### 3) One Server + Multiple Phones (Independent Lines via `--config`)
Rather than a single-process multiplexer, each phone maps 1:1 to its own `call-agent --config <phone>.yaml` `gateway` / `agent` process pair. Running multiple configs on one server lets you operate separate AI inbound/outbound call and SMS roles per handset simultaneously:
- Example: Phone #1 for clinic/office reception (`persona`), Phone #2 for bookings/cancellations, Phone #3 for personal outbound calls.
- Per-file fields to separate: **`bridge.host`** (each phone's Wi-Fi IP), **`gateway.port`** (e.g., `18780`, `18781`), **`gateway.agent_name`**, **`gateway.db_path`**, and **`persona`**.

```bash
# Phone #1 (e.g., front desk — bridge.host: 192.0.2.101, gateway.port: 18780)
uv run call-agent --config phone1.yaml agent --mode start
uv run call-agent --config phone1.yaml gateway

# Phone #2 (e.g., bookings — bridge.host: 192.0.2.102, gateway.port: 18781)
uv run call-agent --config phone2.yaml agent --mode start
uv run call-agent --config phone2.yaml gateway
```

---

## 1. Architecture

![Android Call Agent 4-stage architecture](docs/assets/architecture.svg)

| Component | Port / Path | Responsibility |
|---|---|---|
| **Samsung Android Bridge** (`app_process64`) | `/data/local/tmp/flip4-bridge.dex`<br>`:18765` HTTP/WS · `:18766` TCP | Runs `TelecomController`, `TelephonyAudioEngine` (`TYPE_TELEPHONY` Rx/Tx, `translation_tx_mute`), `SmsController` + `MmsPduBuilder` |
| **Python CallGateway** (`call-agent gateway`) | `127.0.0.1:18780` HTTP API<br>`data/calls.db` (SQLite) | Wi-Fi LAN + token auth (opt. USB ADB forward), WebRTC AEC3 (`10ms` `16kHz`), inbound/SMS policy filter, LiveKit room dispatch, `SmsResponder` |
| **LiveKit AgentWorker** (`call-agent agent`) | LiveKit WebRTC + DataChannel (`call-control`) | `realtime` (`openai/gpt-realtime-2.1`) or `pipeline` (STT + LLM + TTS + Silero VAD), `end_call` · `send_sms_to_caller` · `check_consultation_availability`, `admin_webhook` |
| **MCP Server** (`call-agent mcp`) | `stdio` or HTTP `127.0.0.1:18781/mcp` (`/healthz`) | Exposes `19` call, outbound/inbound/SMS policy, and `personal`/`organization` · `dry_run` tools (Bearer + `allowed_hosts`) |

---

## 2. Android SIM · 5-Minute Quick Start (No USB Required)

### Prerequisites
- **Device:** Rooted Samsung Android 12–14 handset (**Wireless Debugging ON**, optional USB debugging, Magisk `su` access granted, active VoLTE SIM; verified on Galaxy Z Flip 4)
- **Android toolchain:** JDK 11+ (`javac -source 11 -target 11`), Android SDK Platform 34 (`platforms/android-34/android.jar`), Build-Tools `34.0.0` (`d8`), `platform-tools/adb`
- **Python:** Python `3.12` (`>=3.11,<3.14`) and [`uv`](https://docs.astral.sh/uv/)
- **LiveKit:** LiveKit Cloud project (or self-hosted LiveKit) credentials: `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` (plus `CARTESIA_API_KEY` / `CARTESIA_VOICE_ID` only if using direct `cartesia` in `pipeline` mode)

### Install and Run (Wireless-First)

```bash
# 1) Clone and copy config templates
git clone https://github.com/Chris-Chai-Minjae/android-call-agent.git
cd android-call-agent
cp .env.example .env
cp config.example.yaml config.yaml

# Fill LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET, BRIDGE_AUTH_TOKEN in .env
# Set bridge.host: "<PHONE_WIFI_IP>", bridge.auto_adb_forward: false in config.yaml
# Customize persona (keep inbound.mode / sms.inbound_reply_mode as whitelist for first test)

# 2) Install Python dependencies
uv sync

# 3) Connect over Wireless Debugging, provision shared token, and deploy (no USB required)
adb pair <PHONE_WIFI_IP>:<PAIR_PORT>
adb connect <PHONE_WIFI_IP>:<ADB_PORT>
TOKEN="$(openssl rand -hex 32)"
adb -s <PHONE_WIFI_IP>:<ADB_PORT> shell "su -c 'printf %s \"$TOKEN\" > /data/local/tmp/flip4-bridge.token && chmod 600 /data/local/tmp/flip4-bridge.token'"

export ADB_SERIAL="<PHONE_WIFI_IP>:<ADB_PORT>"
export BRIDGE_BIND_HOST="<PHONE_WIFI_IP>"
export BRIDGE_AUTH_TOKEN_FILE="/data/local/tmp/flip4-bridge.token"
bash android-bridge/scripts/build_and_deploy.sh

# 4) Terminal 1 — Start LiveKit Voice Agent Worker
uv run call-agent agent --mode start

# 5) Terminal 2 — Start CallGateway + local HTTP API (:18780)
BRIDGE_AUTH_TOKEN="$TOKEN" uv run call-agent gateway
```

> **Optional — USB local loopback testing (`127.0.0.1`):** For temporary USB testing without LAN auth, omit `BRIDGE_BIND_HOST` and `BRIDGE_AUTH_TOKEN_FILE`, set `ADB_SERIAL=<USB_SERIAL>`, run `build_and_deploy.sh`, and run `bash android-bridge/scripts/verify_bridge.sh` against `127.0.0.1`.

Verify runtime health and SMS readiness:

```bash
curl -s http://127.0.0.1:18780/health | python3 -m json.tool
curl -s -H "Authorization: Bearer $TOKEN" http://<PHONE_WIFI_IP>:18765/sms/status | python3 -m json.tool
uv run call-agent status
uv run call-agent calls --limit 10
```

---

## 3. Safety Defaults & `persona` / `personal_persona` Customization

- **Default deny (`disabled` → `whitelist`):** `config.example.yaml` and `deploy/config.lxc.example.yaml` set `inbound.mode`, `outbound.mode`, and `sms.inbound_reply_mode` to `disabled`. Test first in `whitelist` mode with your own number before switching to `all` or `non_contacts`.
- **Dual outbound personas (`organization` vs `personal`):** `outbound.default_persona_mode` is `organization`, whereas MCP `make_call` defaults to `persona_mode="personal"`:
  - **`organization` (`CallAssistant`):** Uses `persona:` (`business_name`, `office_address`, `office_phone`, `booking_url`, `service_categories`, etc.) and exposes `check_consultation_availability`.
  - **`personal` (`PersonalCallAssistant`):** Uses `personal_persona:` (`default_intro`, `style`, `forbidden_topics`) and isolates organization details and booking tools unless `caller_identity` is explicitly provided.
- **Outbound safety guardrails:** `should_allow_outbound` always blocks emergency numbers (`112`, `119`, `911`, `110`, `1339`), paid `060` numbers, and `<8`-digit shortcodes even if whitelisted (while allowing 8-digit service lines like `1588-XXXX`). `block_emergency_and_paid: true` cannot be disabled via `PUT /policy/outbound`. `max_calls_per_hour` (default `10`, HTTP `429`) and `dry_run=True` preflight checks prevent accidental dials and DB writes.
- **Samsung `***********` masking mitigation:** Samsung One UI `dumpsys telecom` can mask the caller number immediately after `ACTIVE`. `TelecomController.java` and `CallGateway._handle_active` preserve the real number prewarmed during `RINGING` (unprewarmed masked `ACTIVE` calls are terminated for safety).
- **Secret isolation:** `.env`, `config.yaml`, `data/`, `*.db`, `*.log`, and `android-bridge/build/` are excluded via `.gitignore`. Env precedence: `process env > .env > LIVEKIT_ENV_FILE (~/.config/android-call-agent/livekit.env)`.

---

## 4. Korean Carrier SMS / LMS / Chat+ (RCS)

| Area | Threshold / Channel | Behavior |
|---|---|---|
| **Outbound (`SMS` vs `LMS`)** | `EUC-KR <= 80B` & `<= 68 chars` | Sends single-part SMS via `SmsManager` / `ISms` reflection. Above threshold, `MmsPduBuilder.java` builds a single OMA-TS-MMS-ENC v1.2 `M-Send.req` binary PDU (UTF-8 `text/plain`, up to `2000B`) and sends **1 LMS** without carrier UDH splitting issues |
| **Inbound (`3` channels, `3s` poll)** | Seeded via `seedAllProviders` | `content://sms/inbox` (`0 + _id`), Samsung Chat+ `content://im/chat` (`1,000,000,000 + _id`), `content://mms/inbox` (`2,000,000,000 + _id`, body extracted from `content://mms/part` with up to 2 delayed retries) |
| **Dedup, spam & rate limits** | `data/calls.db` + policy | `UNIQUE` `bridge_sms_id` deduplication, `ignore_shortcodes: true` (allows only `010` 10+ digit mobile numbers and drops `[Web발신]` / `인증번호` / `OTP` / `보안코드` / `본인확인`), `max_outbound_per_hour` (`20`), `max_replies_per_sender_per_hour` (`5`), `max_agent_sms_per_call` (`2`) |

---

## 5. Voice Pipeline & MCP Tools (`19` tools, `stdio` + Streamable HTTP)

### Voice Modes (`voice_pipeline.mode` in `config.yaml`)
- **`realtime` (default):** Single low-latency `openai/gpt-realtime-2.1` + `gpt-4o-mini-transcribe` (`ko`) via LiveKit Inference
- **`pipeline`:** `deepgram/nova-3` or `cartesia/ink-whisper` STT + `google/gemma-4-31b-it` LLM + `cartesia/sonic-3` TTS + `silero` VAD
- **In-call agent tools:** `CallAssistant` (`organization`) exposes `end_call`, `send_sms_to_caller`, and `check_consultation_availability`; `PersonalCallAssistant` (`personal`) exposes only `end_call` and `send_sms_to_caller`.

### Registering MCP (`stdio` local & `streamable-http` remote hub)

```json
{
  "mcpServers": {
    "android-call-agent": {
      "command": "uv",
      "args": [
        "--directory",
        "<PROJECT_DIR>",
        "run",
        "call-agent",
        "mcp"
      ]
    }
  }
}
```

For remote hubs and external agents, start the Streamable HTTP transport on `/mcp` (default `127.0.0.1:18781`, `GET /healthz`) behind Caddy (`deploy/caddy-mcp.example.caddy`) or a Cloudflare Tunnel. Non-loopback binds fail fast (`ValueError`) unless `MCP_AUTH_TOKEN` (`mcp.auth_token`) is set, and `MCP_ALLOWED_HOSTS` (`mcp.allowed_hosts`) enforces DNS rebinding protection.

```bash
# Run remote Streamable HTTP MCP server
MCP_AUTH_TOKEN="$(openssl rand -hex 32)" \
MCP_ALLOWED_HOSTS="call.example.com,call.example.com:*,127.0.0.1:*,localhost:*" \
uv run call-agent mcp --transport streamable-http --host 127.0.0.1 --port 18781 --path /mcp
```

The `19` MCP tools exposed by `src/call_agent/mcp_server.py`:
- **Call control & history (`5`):** `make_call` (`persona_mode="personal"|"organization"`, `caller_identity`, `dry_run`), `hangup_call`, `get_call_status`, `list_recent_calls`, `get_call_detail`
- **Outbound & inbound call policy (`4`):** `get_outbound_policy`, `set_outbound_policy`, `get_inbound_policy`, `set_inbound_policy`
- **SMS control & policy (`4`):** `send_sms`, `list_sms`, `get_sms_policy`, `set_sms_policy`
- **SIP, results and policies (6)** `send_dtmf`, `whisper_to_call`, `get_call_result`, `check_inventory_fallback`, `list_policies`, `cancel_call`

---

## 6. 24/7 Wireless Operation & Tests

- **24/7 headless wireless mode (no USB/ADB at runtime):** Assign a static DHCP lease, generate a `64`-char hex token (`openssl rand -hex 32` → `/data/local/tmp/flip4-bridge.token` `chmod 600` on phone + `BRIDGE_AUTH_TOKEN` on host; non-loopback binds refuse to start without a non-empty token), authenticate HTTP/WS via `Authorization: Bearer` and TCP audio via initial frame `CTRL_AUTH (0x08)`, enable Magisk boot autostart (`99-flip4-bridge.sh`), and optionally cap charging at 80% with [`enable_battery_protect.sh`](android-bridge/scripts/enable_battery_protect.sh). Initial script transfer also works via Wireless Debugging (`adb connect <PHONE_WIFI_IP>:<ADB_PORT>`) or optional USB.
- **Deployment files:**
  - [`android-bridge/scripts/magisk_service_flip4_bridge.sh`](android-bridge/scripts/magisk_service_flip4_bridge.sh) — Magisk `service.d` boot autostart script
  - [`deploy/config.lxc.example.yaml`](deploy/config.lxc.example.yaml) — Linux / Proxmox LXC wireless configuration example
  - [`deploy/call-agent-gateway.service`](deploy/call-agent-gateway.service) · [`deploy/call-agent-worker.service`](deploy/call-agent-worker.service) · [`deploy/call-agent-mcp.service`](deploy/call-agent-mcp.service) — `systemd` units (legacy `deploy/flip4-*.service` templates, the `flip4-call-agent` CLI alias, and `FLIP4_*` env fallbacks remain supported for one release)
  - [`deploy/caddy-mcp.example.caddy`](deploy/caddy-mcp.example.caddy) — Caddy reverse proxy exposing `/mcp`, masking `Authorization` access logs, and returning `404` on `/` and `/healthz`
- **Run full test suite (Python tests + Java `javac`/`d8` zero anonymous classes + JVM self-tests):**

```bash
uv sync --dev
uv run pytest -v
```

For full walkthroughs, optional `booking_api` / `admin_webhook` (`schema_version: "1.0"`) contracts, and troubleshooting FAQs, see the **[Setup & Operations Guide](https://chris-chai-minjae.github.io/android-call-agent/guide.en.html)** or **[MANUAL.md](MANUAL.md)**.

Released under the [MIT License](LICENSE).
