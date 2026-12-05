# Android Call Agent

**[한국어](README.md) · [English](README.en.md)**

<img src="docs/assets/logo.svg" alt="Android Call Agent 로고" width="72">

**별도 VoIP SIP 트렁크 없이, 루팅된 삼성 Android(12~14, Magisk) 단말을 전용 전화·문자 브리지로 사용하는 오픈소스 한국어 AI 통화·문자 에이전트 스타터(`v1.0`)입니다.**

PC, Mac 또는 Linux / Proxmox LXC 서버에서 **LiveKit Agents + OpenAI Realtime / Cartesia Pipeline + WebRTC AEC3**로 양방향 AI 전화 응대와 **한국 통신망 SMS / LMS / 삼성 채팅+(RCS)** 자동 응대를 수행합니다. 병원·의원, 법률·세무 사무소, 고객센터, 예약제 매장 등 업종에 맞게 `config.yaml`의 `persona` 섹션만 수정해 바로 운영할 수 있습니다. (Galaxy Z Flip 4 실기기 검증 완료, MIT License)

- **USB 케이블 불필요 (무선 Wi-Fi LAN 기본):** 상시 운영은 공유기 Wi-Fi 고정 IP + `64`자 hex 공유 토큰(`Authorization: Bearer` · 오디오 TCP `CTRL_AUTH 0x08`) + Magisk 부팅 자동기동(`auto_adb_forward: false`)으로 USB와 ADB 없이 동작합니다. 초기 1회 배포도 Android 12~14 **무선 디버깅(`adb pair` / `adb connect`)**으로 진행할 수 있으며, USB loopback(`127.0.0.1`)은 로컬 임시 테스트용 선택 사항입니다.
- **기본 수신 차단 (`disabled`):** 초기 상태에서는 수신 전화와 문자 자동응대가 모두 꺼져 있습니다. 테스트 시 `whitelist`에 본인 번호만 등록해 검증한 뒤 운영 전환하세요.
- **한국 통신망 특화 문자 브리지:** `80`바이트(EUC-KR)·`68`자 이하 단문은 SMS로, 초과는 순수 Java OMA-TS-MMS-ENC v1.2 `M-Send.req` 단일 PDU(`MmsPduBuilder.java`)로 변환해 장문 LMS `1`건으로 전송합니다. 수신은 SMS · 삼성 채팅+(RCS) · MMS `3`채널을 폴링합니다.
- **로컬 SQLite 원장:** 통화 메타데이터, 대화 전문, 문자 이력, 웹훅 상태는 로컬 `data/calls.db`에 기록되며 Linux / Proxmox LXC `systemd` 유닛을 제공합니다.

> **확장 MCP 허브 안내:** 현재 스타터(`v1.0`)는 `flip4-call-agent mcp`를 통해 로컬 `stdio` MCP 도구 `11`종을 제공합니다. 확장 원격/허브 MCP 연동은 후속 업데이트로 준비 중입니다.

**바로가기** · [소개 페이지 (한국어 · English)](https://chris-chai-minjae.github.io/android-call-agent/) · [설치·운영 가이드](https://chris-chai-minjae.github.io/android-call-agent/guide.html) · [상세 매뉴얼](MANUAL.md) · [MIT License](LICENSE)

---

## 한눈에 보기: 왜 이렇게 만들었나요?

### 1) 한국 비사업자 SIP 제약의 현실적 대안
한국에서는 통신사 **SIP 트렁크(인터넷전화 회선)를 사업자 계약 없이 개인이나 소규모 팀이 직접 발급받는 것이 사실상 불가능**합니다. 이 때문에 Twilio·SIP 기반 해외 AI 음성 에이전트 예제를 한국 전화번호에 바로 붙이기 어렵습니다. 이 프로젝트는 유심이 꽂힌 루팅된 삼성 Android 단말을 Wi-Fi 전화 회선으로 활용해 그 제약을 우회합니다.

### 2) 10초 만에 이해하는 핵심 구조
- **서버(PC·Linux·Proxmox LXC)에 AI 에이전트 두뇌를 띄우고, 같은 Wi-Fi에 연결한 삼성 스마트폰의 실제 `010` 번호로 전화를 걸고·받고·문자(SMS/LMS/RCS)까지 자동 응대**하는 구조입니다.
- 상시 운영 중에는 **USB 케이블 연결이 필요 없으며**, 통화 상대방은 평소와 똑같이 일반 휴대폰 번호로 전화·문자를 주고받습니다.

```text
[서버: PC / Linux / Proxmox LXC (AI 에이전트)]
        │  ▲  (Wi-Fi LAN · 공유 토큰, 상시 USB 불필요)
        ▼  │
[삼성 폰 #1 (010-xxxx)]   [삼성 폰 #2 (010-yyyy)]   [삼성 폰 #N ...]
  • 사무실/매장 상담 안내     • 예약·취소 전용           • 개인 비서 발신용
```

### 3) 서버 1대 + 멀티 폰(다중 회선) 독립 수·발신
단일 프로세스 멀티플렉서가 아니라, **폰마다 설정 파일(`--config phone1.yaml`, `--config phone2.yaml`)을 나누어 `flip4-call-agent gateway` / `agent` 프로세스 쌍을 1:1 실행**하는 방식입니다. 연결된 여러 대의 스마트폰(멀티 폰) 번호마다 각기 다른 AI 수·발신과 문자 응대를 동시에 운영할 수 있습니다.
- 예: 1번 폰은 사무실/매장 상담 안내(`persona`), 2번 폰은 예약·취소 전용, 3번 폰은 개인 비서 발신용
- 설정 파일마다 분리하는 항목: **`bridge.host`**(각 폰 Wi-Fi IP), **`gateway.port`**(예: `18780`, `18781`), **`gateway.agent_name`**, **`gateway.db_path`**, **`persona`**

```bash
# 폰 #1 (예: 사무실 상담 — bridge.host: 192.168.0.101, gateway.port: 18780)
uv run flip4-call-agent --config phone1.yaml agent --mode start
uv run flip4-call-agent --config phone1.yaml gateway

# 폰 #2 (예: 예약·취소 — bridge.host: 192.168.0.102, gateway.port: 18781)
uv run flip4-call-agent --config phone2.yaml agent --mode start
uv run flip4-call-agent --config phone2.yaml gateway
```

---

## 1. 아키텍처

![Android Call Agent 4단계 아키텍처](docs/assets/architecture.svg)

| 구성 요소 | 포트 / 경로 | 역할 |
|---|---|---|
| **Samsung Android Bridge** (`app_process64`) | `/data/local/tmp/flip4-bridge.dex`<br>`:18765` HTTP/WS · `:18766` TCP | `TelecomController`, `TelephonyAudioEngine`(`TYPE_TELEPHONY` Rx/Tx, `translation_tx_mute`), `SmsController` + `MmsPduBuilder` 실행 |
| **Python CallGateway** (`flip4-call-agent gateway`) | `127.0.0.1:18780` HTTP API<br>`data/calls.db` (SQLite) | Wi-Fi LAN + 토큰 인증 (선택: USB ADB forward), WebRTC AEC3(10ms 16kHz), 수신 정책 필터, LiveKit 룸/디스패치, `SmsResponder` |
| **LiveKit AgentWorker** (`flip4-call-agent agent`) | LiveKit WebRTC + DataChannel (`call-control`) | `realtime`(`openai/gpt-realtime-2.1`) 또는 `pipeline`(STT+LLM+TTS+Silero VAD), `end_call` · `send_sms_to_caller` · `check_consultation_availability`, `admin_webhook` |
| **MCP Server** (`flip4-call-agent mcp`) | `stdio` | 통화·문자·정책 제어 도구 `11`종 노출 (Claude Code / Claude Desktop 등 연동) |

---

## 2. 5분 빠른 시작 (USB 없이 무선 지원)

### 사전 준비물
- **단말:** 루팅된 삼성 Android 12~14 기기 (개발자 옵션 **무선 디버깅 ON** · 선택: USB 디버깅 · Magisk `su` 권한 허용 · VoLTE 개통 유심 · Galaxy Z Flip 4 검증)
- **Android 빌드 도구:** JDK 11+ (`javac -source 11 -target 11`), Android SDK Platform 34 (`platforms/android-34/android.jar`), Build-Tools `34.0.0` (`d8`), `platform-tools/adb`
- **Python 환경:** Python `3.12` (`pyproject.toml` 기준 `>=3.11,<3.14`) 및 [`uv`](https://docs.astral.sh/uv/)
- **LiveKit:** LiveKit Cloud 프로젝트(또는 자체 서버)의 `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` (선택형 `pipeline` 직접 연동 시 `CARTESIA_API_KEY`, `CARTESIA_VOICE_ID`)

### 설치 및 기동 (무선 기본)

```bash
# 1) 저장소 복제 및 템플릿 복사
git clone https://github.com/Chris-Chai-Minjae/android-call-agent.git
cd android-call-agent
cp .env.example .env
cp config.example.yaml config.yaml

# .env에 LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET, BRIDGE_AUTH_TOKEN 입력
# config.yaml에서 bridge.host: "<PHONE_WIFI_IP>", bridge.auto_adb_forward: false 설정
# persona 수정 (첫 테스트 시 inbound.mode / sms.inbound_reply_mode = whitelist 권장)

# 2) Python 의존성 설치
uv sync

# 3) 무선 디버깅 연결 후 토큰 생성 및 초기 1회 빌드·배포 (USB 불필요)
adb pair <PHONE_WIFI_IP>:<PAIR_PORT>
adb connect <PHONE_WIFI_IP>:<ADB_PORT>
TOKEN="$(openssl rand -hex 32)"
adb -s <PHONE_WIFI_IP>:<ADB_PORT> shell "su -c 'printf %s \"$TOKEN\" > /data/local/tmp/flip4-bridge.token && chmod 600 /data/local/tmp/flip4-bridge.token'"

export ADB_SERIAL="<PHONE_WIFI_IP>:<ADB_PORT>"
export BRIDGE_BIND_HOST="<PHONE_WIFI_IP>"
export BRIDGE_AUTH_TOKEN_FILE="/data/local/tmp/flip4-bridge.token"
bash android-bridge/scripts/build_and_deploy.sh

# 4) 터미널 1 — LiveKit Voice Agent Worker 기동
uv run flip4-call-agent agent --mode start

# 5) 터미널 2 — CallGateway + 로컬 HTTP API(:18780) 기동
BRIDGE_AUTH_TOKEN="$TOKEN" uv run flip4-call-agent gateway
```

> **선택 — USB 로컬 임시 테스트 (`127.0.0.1` loopback):** USB 케이블로 임시 테스트할 때는 `BRIDGE_BIND_HOST`와 `BRIDGE_AUTH_TOKEN_FILE` 없이 `ADB_SERIAL=<USB_SERIAL>`만 지정해 `build_and_deploy.sh`를 실행하고, `bash android-bridge/scripts/verify_bridge.sh`로 `127.0.0.1` loopback 상태를 검증할 수 있습니다.

정상 기동 후 확인 명령:

```bash
curl -s http://127.0.0.1:18780/health | python3 -m json.tool
curl -s -H "Authorization: Bearer $TOKEN" http://<PHONE_WIFI_IP>:18765/sms/status | python3 -m json.tool
uv run flip4-call-agent status
uv run flip4-call-agent calls --limit 10
```

---

## 3. 안전 기본값 및 업종별 `persona` 커스터마이징

- **기본 수신 차단 (`disabled` → `whitelist`):** `config.example.yaml`의 `inbound.mode`와 `sms.inbound_reply_mode` 기본값은 모두 `disabled`입니다. 실기기 테스트 시 반드시 본인 번호만 넣은 `whitelist` 모드로 검증한 뒤 운영(`all` 또는 `non_contacts`)으로 전환하세요.
- **업종별 `persona` 단일 설정:** `config.yaml`의 `persona:` 섹션(`business_name`, `office_address`, `office_phone`, `sms_contact_phone`, `booking_url`, `phone_consultation_info`, `visit_consultation_info`, `service_categories`, `assistant_intro`, `outbound_intro`, `style`, `safety_guardrails`, `forbidden_topics` 등)만 바꾸면 전화 음성 에이전트(`agent_worker.py`)와 문자 자동응대(`sms_responder.py`)에 동시에 반영됩니다.
- **삼성 `***********` 번호 마스킹 보호:** 삼성 One UI `dumpsys telecom` 특성상 `ACTIVE` 직후 발신번호가 마스킹될 수 있으나, `TelecomController.java`와 `CallGateway._handle_active`가 `RINGING` 단계에서 prewarm된 실제 번호를 보존합니다(미예열 마스킹 통화는 보안상 차단).
- **비밀값 격리:** `.env`, `config.yaml`, `data/`, `*.db`, `*.log`, `android-bridge/build/`는 `.gitignore`로 제외됩니다. 환경변수는 `프로세스 환경변수 > .env > LIVEKIT_ENV_FILE(~/.config/android-call-agent/livekit.env)` 순으로 로드됩니다.

---

## 4. 한국 통신망 SMS / LMS / 채팅+(RCS)

| 구분 | 처리 기준 | 세부 동작 |
|---|---|---|
| **발신 (`SMS` vs `LMS`)** | `EUC-KR <= 80B` & `<= 68자` | 단문은 `SmsManager` / `ISms` 리플렉션 발송. 초과 시 `MmsPduBuilder.java`가 OMA-TS-MMS-ENC v1.2 `M-Send.req` 단일 PDU(UTF-8 `text/plain`, 최대 `2000B`)를 생성해 한국 통신망 UDH 분할 누락 없는 **LMS 1건**으로 전송 |
| **수신 (`3`채널 `3초` 폴링)** | `seedAllProviders` 기동 기준 | `content://sms/inbox` (`0 + _id`), 삼성 채팅+ `content://im/chat` (`1,000,000,000 + _id`), `content://mms/inbox` (`2,000,000,000 + _id`, `content://mms/part` 추출 및 지연 재시도 최대 2회) |
| **중복·스팸·발송량 가드** | `data/calls.db` + 정책 설정 | `bridge_sms_id` `UNIQUE` 중복 차단, `ignore_shortcodes: true`(`010` 10자리 이상만 허용 및 `[Web발신]`·`인증번호`·`OTP`·`보안코드`·`본인확인` 무시), `max_outbound_per_hour`(20), `max_replies_per_sender_per_hour`(5), `max_agent_sms_per_call`(2) |

---

## 5. 음성 파이프라인 & MCP 도구 (`11`종)

### 음성 파이프라인 선택 (`config.yaml` `voice_pipeline.mode`)
- **`realtime` (기본값):** LiveKit Inference 기반 `openai/gpt-realtime-2.1` + `gpt-4o-mini-transcribe` (`ko`) 단일 저지연 파이프라인
- **`pipeline`:** `deepgram/nova-3` 또는 `cartesia/ink-whisper` STT + `google/gemma-4-31b-it` LLM + `cartesia/sonic-3` TTS + `silero` VAD 조합
- **통화 중 에이전트 도구:** `end_call`, `send_sms_to_caller`, `check_consultation_availability` (`booking_api.enabled: true`일 때 실시간 조회)

### MCP 서버 등록 (`.mcp.json` / Claude Desktop)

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

`src/flip4_call_agent/mcp_server.py`가 노출하는 `stdio` MCP 도구 `11`종:
- **통화 제어·조회 (`5`종):** `make_call`, `hangup_call`, `get_call_status`, `list_recent_calls`, `get_call_detail`
- **수신 통화 정책 (`2`종):** `get_inbound_policy`, `set_inbound_policy`
- **문자 제어·조회 (`4`종):** `send_sms`, `list_sms`, `get_sms_policy`, `set_sms_policy`

---

## 6. 24시간 무선 운영 & 테스트

- **무선 LAN 상시 운영 (USB/ADB 불필요):** 공유기 DHCP 고정 IP 할당, `64`자 hex 토큰(`openssl rand -hex 32` → 단말 `/data/local/tmp/flip4-bridge.token` `chmod 600` + 서버 `BRIDGE_AUTH_TOKEN`), HTTP/WS `Authorization: Bearer` 및 TCP 오디오 첫 프레임 `CTRL_AUTH (0x08)` 인증, Magisk 부팅 자동기동(`99-flip4-bridge.sh`), 80% 배터리 보호([`enable_battery_protect.sh`](android-bridge/scripts/enable_battery_protect.sh))로 런타임에 USB와 ADB 연결 없이 동작합니다. 초기 1회 스크립트 전송도 무선 디버깅(`adb connect <PHONE_WIFI_IP>:<ADB_PORT>`)이나 선택적 USB 연결 중 편한 경로로 진행할 수 있습니다.
- **관련 배포 파일:**
  - [`android-bridge/scripts/magisk_service_flip4_bridge.sh`](android-bridge/scripts/magisk_service_flip4_bridge.sh) — Magisk `service.d` 부팅 자동 기동 스크립트
  - [`deploy/config.lxc.example.yaml`](deploy/config.lxc.example.yaml) — Linux / Proxmox LXC 무선 설정 예제
  - [`deploy/flip4-gateway.service`](deploy/flip4-gateway.service) · [`deploy/flip4-agent.service`](deploy/flip4-agent.service) — `systemd` 서비스 유닛
- **전체 테스트 실행 (Python + Java `javac`/`d8` 익명 클래스 `0`건 검증 + JVM 셀프 테스트):**

```bash
uv sync --dev
uv run pytest -v
```

자세한 설정·외부 `booking_api` / `admin_webhook` (`schema_version: "1.0"`) 계약·FAQ는 **[웹 가이드](https://chris-chai-minjae.github.io/android-call-agent/guide.html)** 또는 **[MANUAL.md](MANUAL.md)**를 참고하세요.

소스코드는 [MIT License](LICENSE)로 공개합니다.
