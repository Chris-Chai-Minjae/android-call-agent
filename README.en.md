# Android Call Agent

**[한국어](README.md) · [English](README.en.md)**

<img src="docs/assets/logo.svg" alt="Android Call Agent logo" width="72">

**An open-source starter (`v1.0`) that turns a rooted Samsung Android (12–14, Magisk) phone into a dedicated telephony & SMS/LMS/RCS bridge for Korean AI voice and text agents—with no SIP trunk required.**

Connect a real SIM-enabled Samsung handset to **LiveKit Agents + OpenAI Realtime / Cartesia Pipeline + WebRTC AEC3** running on macOS, Linux, or a Proxmox LXC host. Edit only the `persona` block in `config.yaml` to adapt the assistant for clinics, law or tax offices, support desks, or reservation-based businesses. (Verified on Samsung Galaxy Z Flip 4, MIT License)

- **Safe by default (`disabled`):** Both inbound call auto-answer and SMS auto-reply ship set to `disabled`. Verify end-to-end with your own phone number in `whitelist` mode before enabling broader traffic.
- **Korean carrier SMS / LMS / RCS support:** Messages up to `80` bytes (EUC-KR) and `68` characters send as standard SMS; longer Korean messages are encoded in pure Java (`MmsPduBuilder.java`) as a single OMA-TS-MMS-ENC v1.2 `M-Send.req` LMS PDU (`<=2000B`), avoiding carrier UDH multipart drops. Inbound polling covers SMS, Samsung Chat+ (RCS), and MMS.
- **Local SQLite ledger & 24/7 wireless readiness:** Call records, transcripts, SMS logs, and webhook status live in local `data/calls.db`. Supports both USB ADB port forwarding and Wi-Fi LAN operation with a `64`-char hex shared token, Magisk boot autostart, and `systemd` units.

> **Extended MCP hub update:** This `v1.0` starter exposes `11` local `stdio` MCP tools via `flip4-call-agent mcp`. Extended remote/hub MCP integration is being prepared for a follow-up update.

**Quick links** · [Landing Page (한국어 · English)](https://chris-chai-minjae.github.io/android-call-agent/?lang=en) · [Setup & Operations Guide](https://chris-chai-minjae.github.io/android-call-agent/guide.en.html) · [Detailed Manual (KO)](MANUAL.md) · [MIT License](LICENSE)

---

## 1. Architecture

![Android Call Agent 4-stage architecture](docs/assets/architecture.svg)

| Component | Port / Path | Responsibility |
|---|---|---|
| **Samsung Android Bridge** (`app_process64`) | `/data/local/tmp/flip4-bridge.dex`<br>`:18765` HTTP/WS · `:18766` TCP | Runs `TelecomController`, `TelephonyAudioEngine` (`TYPE_TELEPHONY` Rx/Tx, `translation_tx_mute`), `SmsController` + `MmsPduBuilder` |
| **Python CallGateway** (`flip4-call-agent gateway`) | `127.0.0.1:18780` HTTP API<br>`data/calls.db` (SQLite) | USB ADB forward or LAN token auth, WebRTC AEC3 (`10ms` `16kHz`), inbound/SMS policy filter, LiveKit room dispatch, `SmsResponder` |
| **LiveKit AgentWorker** (`flip4-call-agent agent`) | LiveKit WebRTC + DataChannel (`call-control`) | `realtime` (`openai/gpt-realtime-2.1`) or `pipeline` (STT + LLM + TTS + Silero VAD), `end_call` · `send_sms_to_caller` · `check_consultation_availability`, `admin_webhook` |
| **MCP Server** (`flip4-call-agent mcp`) | `stdio` | Exposes `11` call, SMS, and policy control tools for Claude Code / Claude Desktop |

---

## 2. 5-Minute USB Quick Start

### Prerequisites
- **Device:** Rooted Samsung Android 12–14 handset (USB debugging ON, Magisk `su` access granted, active VoLTE SIM; verified on Galaxy Z Flip 4)
- **Android toolchain:** JDK 11+ (`javac -source 11 -target 11`), Android SDK Platform 34 (`platforms/android-34/android.jar`), Build-Tools `34.0.0` (`d8`), `platform-tools/adb`
- **Python:** Python `3.12` (`>=3.11,<3.14`) and [`uv`](https://docs.astral.sh/uv/)
- **LiveKit:** LiveKit Cloud project (or self-hosted LiveKit) credentials: `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` (plus `CARTESIA_API_KEY` / `CARTESIA_VOICE_ID` only if using direct `cartesia` in `pipeline` mode)

### Install and Run

```bash
# 1) Clone and copy config templates
git clone https://github.com/Chris-Chai-Minjae/android-call-agent.git
cd android-call-agent
cp .env.example .env
cp config.example.yaml config.yaml

# Fill LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET, FLIP4_ADB_SERIAL in .env
# Customize persona in config.yaml (keep inbound.mode / sms.inbound_reply_mode as whitelist for first test)

# 2) Install Python dependencies
uv sync

# 3) Build Android bridge (javac + d8), deploy over USB, and verify
export ADB_SERIAL=<YOUR_ADB_SERIAL>
bash android-bridge/scripts/build_and_deploy.sh
bash android-bridge/scripts/verify_bridge.sh

# 4) Terminal 1 — Start LiveKit Voice Agent Worker
uv run flip4-call-agent agent --mode start

# 5) Terminal 2 — Start CallGateway + local HTTP API (:18780)
uv run flip4-call-agent gateway
```

Verify runtime health and SMS readiness:

```bash
curl -s http://127.0.0.1:18780/health | python3 -m json.tool
curl -s http://127.0.0.1:18765/sms/status | python3 -m json.tool
uv run flip4-call-agent status
uv run flip4-call-agent calls --limit 10
```

---

## 3. Safety Defaults & `persona` Customization

- **Default deny (`disabled` → `whitelist`):** `config.example.yaml` sets both `inbound.mode` and `sms.inbound_reply_mode` to `disabled`. Test first in `whitelist` mode with your own test number before switching to `all` or `non_contacts`.
- **Single `persona` source of truth:** Updating `persona:` in `config.yaml` (`business_name`, `office_address`, `office_phone`, `sms_contact_phone`, `booking_url`, `phone_consultation_info`, `visit_consultation_info`, `service_categories`, `assistant_intro`, `outbound_intro`, `style`, `safety_guardrails`, `forbidden_topics`, etc.) updates both the voice prompt (`agent_worker.py`) and SMS auto-responder (`sms_responder.py`).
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

## 5. Voice Pipeline & MCP Tools (`11` tools)

### Voice Modes (`voice_pipeline.mode` in `config.yaml`)
- **`realtime` (default):** Single low-latency `openai/gpt-realtime-2.1` + `gpt-4o-mini-transcribe` (`ko`) via LiveKit Inference
- **`pipeline`:** `deepgram/nova-3` or `cartesia/ink-whisper` STT + `google/gemma-4-31b-it` LLM + `cartesia/sonic-3` TTS + `silero` VAD
- **In-call agent tools:** `end_call`, `send_sms_to_caller`, `check_consultation_availability` (live HTTP query when `booking_api.enabled: true`)

### Registering the MCP Server (`.mcp.json` / Claude Desktop)

```json
{
  "mcpServers": {
    "android-call-agent": {
      "command": "uv",
      "args": [
        "--directory",
        "<PROJECT_DIR>",
        "run",
        "flip4-call-agent",
        "mcp"
      ]
    }
  }
}
```

The `11` `stdio` tools exposed by `src/flip4_call_agent/mcp_server.py`:
- **Call control & history (`5`):** `make_call`, `hangup_call`, `get_call_status`, `list_recent_calls`, `get_call_detail`
- **Inbound call policy (`2`):** `get_inbound_policy`, `set_inbound_policy`
- **SMS control & policy (`4`):** `send_sms`, `list_sms`, `get_sms_policy`, `set_sms_policy`

---

## 6. 24/7 Wireless Operation & Tests

- **Wireless LAN mode:** Assign a static DHCP lease, generate a `64`-char hex token (`openssl rand -hex 32` → `/data/local/tmp/flip4-bridge.token` `chmod 600` on phone + `BRIDGE_AUTH_TOKEN` on host; non-loopback binds refuse to start without a non-empty token), authenticate HTTP/WS via `Authorization: Bearer` and TCP audio via initial frame `CTRL_AUTH (0x08)`, and optionally lock charging at 80% with [`enable_battery_protect.sh`](android-bridge/scripts/enable_battery_protect.sh).
- **Deployment files:**
  - [`android-bridge/scripts/magisk_service_flip4_bridge.sh`](android-bridge/scripts/magisk_service_flip4_bridge.sh) — Magisk `service.d` boot autostart script
  - [`deploy/config.lxc.example.yaml`](deploy/config.lxc.example.yaml) — Linux / Proxmox LXC wireless configuration example
  - [`deploy/flip4-gateway.service`](deploy/flip4-gateway.service) · [`deploy/flip4-agent.service`](deploy/flip4-agent.service) — `systemd` units
- **Run full test suite (Python tests + Java `javac`/`d8` zero anonymous classes + JVM self-tests):**

```bash
uv sync --dev
uv run pytest -v
```

For full walkthroughs, optional `booking_api` / `admin_webhook` (`schema_version: "1.0"`) contracts, and troubleshooting FAQs, see the **[Setup & Operations Guide](https://chris-chai-minjae.github.io/android-call-agent/guide.en.html)** or **[MANUAL.md](MANUAL.md)**.

Released under the [MIT License](LICENSE).
