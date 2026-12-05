# Android Call Agent

**[한국어](README.md) · [English](README.en.md)**

<img src="docs/assets/logo.svg" alt="Android Call Agent 로고" width="72">

**별도 VoIP SIP 트렁크 없이, 루팅된 삼성 Android(12~14, Magisk) 단말을 전용 전화·문자 브리지로 사용하는 오픈소스 한국어 AI 통화·문자 에이전트 스타터(`v1.0`)입니다.**

PC, Mac 또는 Linux / Proxmox LXC 서버에서 **LiveKit Agents + OpenAI Realtime / Cartesia Pipeline + WebRTC AEC3**로 양방향 AI 전화 응대와 **한국 통신망 SMS / LMS / 삼성 채팅+(RCS)** 자동 응대를 수행합니다. 병원·의원, 법률·세무 사무소, 고객센터, 예약제 매장 등 업종에 맞게 `config.yaml`의 `persona` 섹션만 수정해 바로 운영할 수 있습니다. (Galaxy Z Flip 4 실기기 검증 완료, MIT License)

- **기본 수신 차단 (`disabled`):** 초기 상태에서는 수신 전화와 문자 자동응대가 모두 꺼져 있습니다. 테스트 시 `whitelist`에 본인 번호만 등록해 검증한 뒤 운영 전환하세요.
- **한국 통신망 특화 문자 브리지:** `80`바이트(EUC-KR)·`68`자 이하 단문은 SMS로, 초과는 순수 Java OMA-TS-MMS-ENC v1.2 `M-Send.req` 단일 PDU(`MmsPduBuilder.java`)로 변환해 장문 LMS `1`건으로 전송합니다. 수신은 SMS · 삼성 채팅+(RCS) · MMS `3`채널을 폴링합니다.
- **로컬 SQLite 원장 & 무인 운영:** 통화 메타데이터, 대화 전문, 문자 이력, 웹훅 상태는 로컬 `data/calls.db`에 기록되며, USB ADB 연결뿐 아니라 Wi-Fi LAN + `64`자 토큰 인증 + Magisk 부팅 스크립트 + `systemd` 유닛을 제공합니다.

> **확장 MCP 허브 안내:** 현재 스타터(`v1.0`)는 `flip4-call-agent mcp`를 통해 로컬 `stdio` MCP 도구 `11`종을 제공합니다. 확장 원격/허브 MCP 연동은 후속 업데이트로 준비 중입니다.

**바로가기** · [소개 페이지 (한국어 · English)](https://chris-chai-minjae.github.io/android-call-agent/) · [설치·운영 가이드](https://chris-chai-minjae.github.io/android-call-agent/guide.html) · [상세 매뉴얼](MANUAL.md) · [MIT License](LICENSE)

---

## 1. 아키텍처

![Android Call Agent 4단계 아키텍처](docs/assets/architecture.svg)

| 구성 요소 | 포트 / 경로 | 역할 |
|---|---|---|
| **Samsung Android Bridge** (`app_process64`) | `/data/local/tmp/flip4-bridge.dex`<br>`:18765` HTTP/WS · `:18766` TCP | `TelecomController`, `TelephonyAudioEngine`(`TYPE_TELEPHONY` Rx/Tx, `translation_tx_mute`), `SmsController` + `MmsPduBuilder` 실행 |
| **Python CallGateway** (`flip4-call-agent gateway`) | `127.0.0.1:18780` HTTP API<br>`data/calls.db` (SQLite) | USB ADB forward 또는 LAN 토큰 인증, WebRTC AEC3(10ms 16kHz), 수신 정책 필터, LiveKit 룸/디스패치, `SmsResponder` |
| **LiveKit AgentWorker** (`flip4-call-agent agent`) | LiveKit WebRTC + DataChannel (`call-control`) | `realtime`(`openai/gpt-realtime-2.1`) 또는 `pipeline`(STT+LLM+TTS+Silero VAD), `end_call` · `send_sms_to_caller` · `check_consultation_availability`, `admin_webhook` |
| **MCP Server** (`flip4-call-agent mcp`) | `stdio` | 통화·문자·정책 제어 도구 `11`종 노출 (Claude Code / Claude Desktop 등 연동) |

---

## 2. 5분 USB 빠른 시작

### 사전 준비물
- **단말:** 루팅된 삼성 Android 12~14 기기 (개발자 옵션 USB 디버깅 ON · Magisk `su` 권한 허용 · VoLTE 개통 유심 · Galaxy Z Flip 4 검증)
- **Android 빌드 도구:** JDK 11+ (`javac -source 11 -target 11`), Android SDK Platform 34 (`platforms/android-34/android.jar`), Build-Tools `34.0.0` (`d8`), `platform-tools/adb`
- **Python 환경:** Python `3.12` (`pyproject.toml` 기준 `>=3.11,<3.14`) 및 [`uv`](https://docs.astral.sh/uv/)
- **LiveKit:** LiveKit Cloud 프로젝트(또는 자체 서버)의 `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` (선택형 `pipeline` 직접 연동 시 `CARTESIA_API_KEY`, `CARTESIA_VOICE_ID`)

### 설치 및 기동

```bash
# 1) 저장소 복제 및 템플릿 복사
git clone https://github.com/Chris-Chai-Minjae/android-call-agent.git
cd android-call-agent
cp .env.example .env
cp config.example.yaml config.yaml

# .env에 LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET, FLIP4_ADB_SERIAL 입력
# config.yaml에서 persona 수정 (첫 테스트 시 inbound.mode / sms.inbound_reply_mode = whitelist 권장)

# 2) Python 의존성 설치
uv sync

# 3) Android 브리지 빌드(javac + d8) 및 USB 배포·검증
export ADB_SERIAL=<YOUR_ADB_SERIAL>
bash android-bridge/scripts/build_and_deploy.sh
bash android-bridge/scripts/verify_bridge.sh

# 4) 터미널 1 — LiveKit Voice Agent Worker 기동
uv run flip4-call-agent agent --mode start

# 5) 터미널 2 — CallGateway + 로컬 HTTP API(:18780) 기동
uv run flip4-call-agent gateway
```

정상 기동 후 확인 명령:

```bash
curl -s http://127.0.0.1:18780/health | python3 -m json.tool
curl -s http://127.0.0.1:18765/sms/status | python3 -m json.tool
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

- **무선 LAN 운영:** 공유기 DHCP 고정 IP 할당, `64`자 hex 토큰(`openssl rand -hex 32` → 단말 `/data/local/tmp/flip4-bridge.token` `chmod 600` + 서버 `BRIDGE_AUTH_TOKEN`), HTTP/WS `Authorization: Bearer` 및 TCP 오디오 첫 프레임 `CTRL_AUTH (0x08)` 인증, 80% 배터리 보호([`enable_battery_protect.sh`](android-bridge/scripts/enable_battery_protect.sh))를 지원합니다.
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
