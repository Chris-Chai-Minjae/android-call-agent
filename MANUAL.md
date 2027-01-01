# Android Call Agent 상세 설치·운영 매뉴얼

국내 Android SIM과 해외 SIP 발신을 함께 설정하고 운영하는 방법을 설명합니다.

> 웹 버전 소개 및 단계별 가이드: [GitHub Pages](https://chris-chai-minjae.github.io/android-call-agent/) · [설치·운영 가이드 (한국어)](https://chris-chai-minjae.github.io/android-call-agent/guide.html) · [Setup Guide (English)](https://chris-chai-minjae.github.io/android-call-agent/guide.en.html)

---

## 목차
1. [개요 및 아키텍처 다이어그램](#1-개요-및-아키텍처-다이어그램)
2. [사전 준비물](#2-사전-준비물)
3. [5분 빠른 시작 가이드 (무선 기본 · USB 선택)](#3-5분-빠른-시작-가이드-무선-기본--usb-선택)
4. [한국 통신사 문자(SMS/LMS) 및 삼성 채팅+(RCS) 구조 안내](#4-한국-통신사-문자smslms-및-삼성-채팅rcs-구조-안내)
5. [24시간 무인 무선 운영 가이드 (Linux / Proxmox LXC + Magisk)](#5-24시간-무인-무선-운영-가이드-linux--proxmox-lxc--magisk)
6. [선택 사항 — 외부 예약/업무 API 연동 (`booking_api`) 및 웹훅](#6-선택-사항--외부-예약업무-api-연동-booking_api-및-웹훅)
7. [트러블슈팅 FAQ](#7-트러블슈팅-faq)

---

## 1. 개요 및 아키텍처 다이어그램

`call-agent` 워커 하나와 게이트웨이 하나가 두 발신 경로를 처리합니다. 통화 이력은 같은 SQLite DB에 저장하며 MCP 서버 하나에서 19종 도구를 제공합니다.

| `transport=auto` 입력 | 발신 경로 |
|---|---|
| 국내 번호(`010`, `1588-XXXX`, `+82`) | `android` · Android SIM 브리지 |
| 한국 외 E.164 번호(`+1`, `+81` 등) | `sip` · LiveKit Cloud의 `CreateSIPParticipant`와 Twilio Elastic SIP 트렁크 |

**해외 SIP 전용 운영에는 Android 기기와 루팅이 필요 없습니다.** `bridge.auto_adb_forward: false`로 설정해 ADB 실행을 끄세요. 기본값은 `outbound.mode: disabled`, `sip.enabled: false`, `sip.dry_run: true`입니다. SIP의 모의 발신 설정은 Android 발신에 적용되지 않습니다.

국내 수신 감지·수락·거절과 발신 제어는 기본 전화 앱(`InCallService`)이나 ADB shell(`uid 2000`)로 비루팅 구현이 가능합니다. 권한과 기종에 따라 동작이 달라집니다. 이 저장소의 디지털 양방향 통화 음성(RX `VOICE_DOWNLINK`/`VOICE_CALL`, TX `VOICE_TX`/삼성 DSP), 삼성 채팅+ 수신, 재부팅 후 24시간 무인 복구는 Magisk `uid 0` 브리지 기준입니다. 비루팅 실통화는 검증하지 않았습니다.

`PreDialGuard`가 발신을 검사하고 `IvrNavigator`가 ARS 메뉴를 처리합니다. `HoldDetector`는 대기를 감지하고 `EtiquetteGate`는 끝인사를 확인합니다. EvidenceExtractor(`extract_evidence`)는 근거가 부족하면 확정 응답을 내지 않습니다(fail-closed). [voice-inquiry-mcp의 MIT 출처와 라이선스](THIRD_PARTY_NOTICES.md)를 참고하세요.

기존 13종에 다음 6종이 추가됩니다. `send_dtmf`, `whisper_to_call`, `get_call_result`, `check_inventory_fallback`, `list_policies`, `cancel_call`

### SIP 전용 설정과 모의 발신

1. `config.example.yaml`을 `config.yaml`로 복사합니다. `bridge.auto_adb_forward`를 `false`로 두고 LiveKit Cloud 환경 변수를 설정합니다. Android 빌드와 Magisk 설치는 건너뜁니다.
2. `deploy/sip.env.example`을 서버의 `/etc/call-agent/sip.env`에 권한 `600`으로 복사합니다. Twilio Elastic SIP에 연결한 LiveKit 발신 트렁크 ID와 발신자 번호는 서버에만 입력합니다. 게이트웨이와 워커의 systemd 유닛이 이 파일을 읽습니다.
3. 미리보기에도 공통 발신 정책이 적용됩니다. `outbound.mode`를 `whitelist`로 설정하고 `outbound.allowlist`에 테스트 번호만 넣습니다. `sip.dry_run: true`를 유지한 채 MCP `make_call`에 같은 번호와 `dry_run=True`를 전달해 경로와 언어를 확인합니다.
4. 실제 SIP 발신에는 `sip.enabled: true`, `sip.dry_run: false`, 허용 국가(기본 US·JP), `sip.allowlist`에 등록된 번호가 필요합니다. Android 브리지 장애 시 SIP로 자동 재발신하지 않습니다.

### 국내 Android SIM 구성

아래 그림과 단말 준비 절차는 국내 경로에 적용됩니다.

```text
┌──────────────────────────────────────────────────────────────────────┐
│ 1. 삼성 Android 단말 (Android 12~14, Magisk root)                     │
│    /data/local/tmp/flip4-bridge.dex  (app_process64 root 데몬)       │
│  ┌──────────────────────┬────────────────────────┬────────────────┐  │
│  │ TelecomController    │ TelephonyAudioEngine   │ SmsController  │  │
│  │ • dumpsys telecom    │ • TYPE_TELEPHONY Rx/Tx │ • SMS <=80B    │  │
│  │ • 통화 수락/발신/종료│ • 16kHz mono <-> L=R   │ • LMS 단일 PDU │  │
│  │ • RINGING 번호 보존  │   stereo InCall Music  │ • SMS/RCS/MMS  │  │
│  └─────────┬────────────┴───────────┬────────────┴───────┬────────┘  │
│            │ HTTP/WS :18765         │ Framed TCP :18766  │           │
└────────────┼────────────────────────┼────────────────────┼───────────┘
             │ (공유기 Wi-Fi LAN + Token 인증, 선택: USB ADB forward)
             ▼                        ▼
┌──────────────────────────────────────────────────────────────────────┐
│ 2. Python Gateway (`uv run call-agent gateway`)                │
│  • HTTP 제어 API (127.0.0.1:18780) + SQLite 원장 (data/calls.db)     │
│  • 수신 정책 필터 (inbound.mode / sms.inbound_reply_mode)            │
│  • WebRTC AEC3 에코 제거 (10ms 16kHz reverse/near stream)            │
│  • LiveKit 룸 생성 + Agent Dispatch + DataChannel (call-control)     │
│  • SmsResponder (문자 이력 기반 LLM 자동응대 + rate limit)            │
└────────────┬───────────────────────────────────────┬─────────────────┘
             │ LiveKit WebRTC (16kHz Audio + JSON)   │ stdio · HTTP MCP (/mcp)
             ▼                                       ▼
┌────────────────────────────────────┐   ┌─────────────────────────────┐
│ 3. LiveKit AgentWorker             │   │ 4. MCP Client (로컬/원격)   │
│  • Realtime: openai/gpt-realtime   │   │  • make_call (personal/org, │
│    또는 Pipeline (STT+LLM+TTS)     │   │    caller_identity, dry_run)│
│  • CallAssistant / PersonalCall    │   │  • hangup / status / calls  │
│  • Barge-in 감지 시 flush_uplink   │   │  • get/set_outbound_policy  │
│  • 도구: end_call / send_sms       │   │  • get/set_inbound_policy   │
│    check_consultation_availability │   │  • send/list_sms · sms_pol  │
│  • 종료 요약 + admin_webhook 전송  │   │  • Bearer + allowed_hosts   │
└────────────────────────────────────┘   └─────────────────────────────┘
```

### 주요 통신 포트
| 포트 | 프로토콜 | 방향 | 용도 |
| --- | --- | --- | --- |
| `18765` | HTTP / WebSocket (`/events`) | Gateway → Phone | 상태 조회, 통화 제어, SMS 송수신, 이벤트 구독 |
| `18766` | Framed TCP (`!BI` 헤더 + payload) | 양방향 | `16kHz 16-bit mono PCM` (20ms=640B) 실시간 오디오 |
| `18780` | HTTP (기본 `127.0.0.1`) | CLI/MCP → Gateway | 로컬 제어 API (`/health`, `/calls/*`, `/sms/*`, `/policy/*`) |
| `18781` | HTTP (`/mcp`, `/healthz`) | 원격 MCP 클라이언트 → MCP | `call-agent mcp --transport streamable-http` (`Bearer` + `allowed_hosts`, Caddy/Cloudflare Tunnel) |

---

## 2. 사전 준비물

### 2.1 단말 요구사항
- **루팅된 삼성 Android 12~14 기기** (One UI 환경 권장, Magisk 루트 권한 필수)
- 개발자 옵션 활성화 및 **무선 디버깅(Wireless Debugging)** (또는 선택적으로 USB 디버깅) 허용
- Magisk 앱에서 `shell` (ADB) 또는 `root` 권한 요청 시 **허용**
- 음성 통화·문자 발수신이 가능한 정상 개통 유심(VoLTE 활성화 권장)

### 2.2 호스트(PC / Mac / Linux 서버) 요구사항
1. **JDK 11 이상** (`javac -source 11 -target 11` 지원)
2. **Android SDK** (`$HOME/Library/Android/sdk` 또는 `$HOME/Android/Sdk`)
   - `platforms/android-34/android.jar`
   - `build-tools/34.0.0/d8`
   - `platform-tools/adb`
3. **Python 3.12** (`pyproject.toml` 기준 `>=3.11,<3.14`) 및 **[uv](https://docs.astral.sh/uv/)**
4. **LiveKit Cloud 프로젝트** (또는 자체 LiveKit 서버)
   - `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`
   - Realtime 기본 모드(`openai/gpt-realtime-2.1`) 및 기본 SMS 응답(`google/gemma-4-31b-it`)은 LiveKit Inference를 통해 동작합니다.
5. **(선택) Cartesia 계정**
   - `voice_pipeline.mode: pipeline`에서 직접 `cartesia` TTS/STT를 쓸 때 `CARTESIA_API_KEY`, `CARTESIA_VOICE_ID`가 필요합니다.

---

## 3. 5분 빠른 시작 가이드 (무선 기본 · USB 선택)

### 3.1 환경 변수 파일(`.env`) 작성

```bash
cp .env.example .env
```

`.env` 파일에 아래 필수 값을 입력합니다. (`<...>` 플레이스홀더를 실제 값으로 교체하세요.)

```dotenv
LIVEKIT_URL=wss://<YOUR_PROJECT>.livekit.cloud
LIVEKIT_API_KEY=<YOUR_LIVEKIT_API_KEY>
LIVEKIT_API_SECRET=<YOUR_LIVEKIT_API_SECRET>

# 무선 LAN 브리지 공유 인증 토큰 (openssl rand -hex 32)
BRIDGE_AUTH_TOKEN=<YOUR_64HEX_TOKEN>

# 선택: 원격 Streamable HTTP MCP / Gateway HTTP 인증 (비-루프백 바인딩 시 MCP_AUTH_TOKEN 필수)
# GATEWAY_AUTH_TOKEN=<YOUR_GATEWAY_TOKEN>
# MCP_AUTH_TOKEN=<YOUR_MCP_TOKEN>
# MCP_ALLOWED_HOSTS=call.example.com,call.example.com:*,127.0.0.1:*,localhost:*

# 선택: 초기 ADB 배포 시 무선(<PHONE_WIFI_IP>:<ADB_PORT>) 또는 USB 시리얼 지정
# CALL_AGENT_ADB_SERIAL=<PHONE_WIFI_IP>:<ADB_PORT>
```

> **환경 변수 로딩 우선순위**:
> `프로세스 환경 변수 > 프로젝트 루트 .env > LIVEKIT_ENV_FILE (기본값 ~/.config/android-call-agent/livekit.env)`
> 공용 서버에서 키 파일을 별도 경로로 분리하려면 `LIVEKIT_ENV_FILE=/etc/call-agent/livekit.env`처럼 지정할 수 있습니다.

### 3.2 `config.yaml` 생성 및 업종별 커스터마이징

```bash
cp config.example.yaml config.yaml
```

1. **무선 브리지 기본 연결 (`bridge`) 및 초기 테스트 수·발신 정책 (`inbound`, `outbound`, `sms`)**
   상시 무선 운영에서는 `config.yaml`의 `bridge.host`를 단말 Wi-Fi IP로 지정하고 `bridge.auto_adb_forward: false`로 둡니다. 수신·발신·문자 정책 기본값은 안전을 위해 모두 `disabled`이므로, 첫 테스트에서는 **본인 테스트 번호 1개만** `whitelist`로 허용하세요.

   ```yaml
   bridge:
     host: "<PHONE_WIFI_IP>"
     auto_adb_forward: false

   inbound:
     mode: whitelist
     allowlist:
       - "010-1234-5678"
     ring_delay_sec: 3
     max_call_duration_sec: 300

   outbound:
     mode: whitelist
     allowlist:
       - "010-1234-5678"
     max_calls_per_hour: 10
     max_call_duration_sec: 300
     block_emergency_and_paid: true
     default_persona_mode: organization

   sms:
     enabled: true
     inbound_reply_mode: whitelist
     allowlist:
       - "010-1234-5678"
     ignore_shortcodes: true
     max_outbound_per_hour: 20
     max_replies_per_sender_per_hour: 5
   ```

   - **발신 안전 가드레일:** 허용 목록에 있더라도 긴급전화(`112`, `119`, `911`, `110`, `1339`), 유료번호(`060`), 8자리 미만 단축번호(`1588-XXXX` 8자리는 허용)는 항상 차단되며, `PUT /policy/outbound`나 MCP `set_outbound_policy`로 `block_emergency_and_paid`를 비활성화할 수 없습니다. MCP `make_call(..., dry_run=True)`는 실제 발신·DB 저장 없이 정책 통과 여부만 사전 확인합니다.

2. **`persona` vs `personal_persona` 이중 프로필 (`organization` · `personal`)**
   `config.yaml`의 `persona:` 값만 바꾸면 전화 음성 프롬프트(`CallAssistant`, `agent_worker.py`)와 문자 자동응대 프롬프트(`sms_responder.py`)에 동시에 반영됩니다. 반대로 MCP `make_call`은 기본 `persona_mode="personal"`(`PersonalCallAssistant`)로 동작해 `personal_persona`(`default_intro`, `style`, `forbidden_topics`)만 사용하며 `caller_identity`를 주지 않는 한 기관명·주소·`check_consultation_availability` 도구를 노출하지 않습니다.
   - `business_name`: 상호/기관명 (예: `"튼튼내과의원"`, `"세무법인 예시"`, `"OO 예약센터"`)
   - `office_address`, `secondary_address`: 지점/주소 안내
   - `representative_name`: 담당자/원장/팀명
   - `office_phone`, `sms_contact_phone`: 대표 번호 및 문자 문의 번호
   - `booking_url`, `info_url`: 온라인 예약·안내 링크
   - `phone_consultation_info`, `visit_consultation_info`, `reservation_guidance`: 운영시간 및 예약 절차
   - `service_categories`: 주요 문의 유형 목록
   - `assistant_intro`, `outbound_intro`, `out_of_scope_script`, `style`: 첫인사 및 응대 톤
   - `safety_guardrails`, `forbidden_topics`: AI 신분 고지 및 민감정보 요구 차단 규칙

3. **`voice_pipeline` 선택 (`realtime` vs `pipeline`)**
   - **`mode: realtime` (기본값)**: `openai/gpt-realtime-2.1` 단일 모델로 저지연 양방향 음성을 처리합니다.
   - **`mode: pipeline`**: STT(`deepgram/nova-3` 또는 `cartesia/ink-whisper`) + LLM(`google/gemma-4-31b-it`) + TTS(`cartesia/sonic-3`) + `silero` VAD 조합으로 동작합니다.

### 3.3 Android 브리지 빌드·배포 및 기동 (무선 기본)

Linux 등 SDK 경로가 Mac 기본값(`~/Library/Android/sdk`)과 다르면 `ANDROID_JAR`과 `D8_BIN`을 지정하세요. 초기 1회 배포도 Android 12~14 **무선 디버깅(Wireless Debugging)**으로 USB 케이블 없이 진행할 수 있습니다.

```bash
uv sync

# 1) 단말 개발자 옵션 -> 무선 디버깅 ON 후 페어링·연결
adb pair <PHONE_WIFI_IP>:<PAIR_PORT>
adb connect <PHONE_WIFI_IP>:<ADB_PORT>

# 2) 64자 hex 공유 토큰 생성 및 단말 저장 (chmod 600)
TOKEN="$(openssl rand -hex 32)"
adb -s <PHONE_WIFI_IP>:<ADB_PORT> shell "su -c 'printf %s \"$TOKEN\" > /data/local/tmp/flip4-bridge.token && chmod 600 /data/local/tmp/flip4-bridge.token'"

# 3) 빌드(javac -source 11 -target 11 + d8) -> 단말 푸시 -> 무선 LAN 토큰 인증으로 root 데몬 기동
export ADB_SERIAL="<PHONE_WIFI_IP>:<ADB_PORT>"
export BRIDGE_BIND_HOST="<PHONE_WIFI_IP>"
export BRIDGE_AUTH_TOKEN_FILE="/data/local/tmp/flip4-bridge.token"
bash android-bridge/scripts/build_and_deploy.sh
```

> **선택 — USB 로컬 임시 테스트 (`127.0.0.1` loopback):** USB 케이블로 임시 테스트할 때는 `BRIDGE_BIND_HOST`와 `BRIDGE_AUTH_TOKEN_FILE` 없이 `export ADB_SERIAL=<USB_SERIAL>`로 `build_and_deploy.sh`를 실행한 뒤 `bash android-bridge/scripts/verify_bridge.sh`로 `127.0.0.1` loopback 상태(`/health`, `/audio/probe`, WS `/events`, TCP `CTRL_PING`)를 일괄 검증할 수 있습니다.

두 개의 터미널에서 각각 에이전트 워커와 게이트웨이를 실행합니다.

```bash
# 터미널 1: LiveKit Voice Agent Worker
uv run call-agent agent --mode start

# 터미널 2: Gateway + Local HTTP Control API (127.0.0.1:18780)
BRIDGE_AUTH_TOKEN="$TOKEN" uv run call-agent gateway
```

### 3.4 정상 동작 확인 (`/health`, `/sms/status`, `status`)

```bash
# Gateway + Phone Bridge 통합 헬스체크
curl -s http://127.0.0.1:18780/health | python3 -m json.tool

# Android 브리지 SMS/LMS/RCS/MMS 초기화 상태 확인 (무선 LAN 토큰 인증; loopback 테스트 시 127.0.0.1 사용)
curl -s -H "Authorization: Bearer $TOKEN" http://<PHONE_WIFI_IP>:18765/sms/status | python3 -m json.tool

# CLI 상태 요약 및 최근 통화 조회
uv run call-agent status
uv run call-agent calls --limit 10
```

`/sms/status` 응답에서 아래 항목을 확인하세요:
- `"ok": true`
- `"telephony_service_manager_ready": true`
- `"sms_max_korean_bytes": 80`, `"lms_max_korean_bytes": 2000`
- `"lms_ready": true`
- `"send_methods"` 목록에 `single_part:...` 및 `lms:...` 포함

화이트리스트에 등록한 본인 휴대폰으로 테스트 전화와 문자를 걸어 **AI 첫인사 → 바지인(말 끊기) → `end_call` → `calls --detail <call_id>` 기록**까지 확인한 뒤 `inbound.mode` / `sms.inbound_reply_mode`를 운영 모드로 전환하세요.

---

## 4. 한국 통신사 문자(SMS/LMS) 및 삼성 채팅+(RCS) 구조 안내

한국 통신망(SKT/KT/LGU+)은 해외 표준 분할 SMS(UDH) 처리와 삼성 기본 메시지 앱 구조가 특수해 `SmsController.java`와 `MmsPduBuilder.java`가 아래 방식으로 동작합니다.

### 4.1 발신: `80`바이트(EUC-KR) 기준 단일 SMS / 한국형 장문 LMS 1건 분기

- **80바이트 이하 + 68자 이하 (`SMS`)**:
  - `text.getBytes("EUC-KR")` 기준 `80`바이트 이하이면서 `68`자 이하이고 `SmsManager.divideMessage()`가 1파트일 때 일반 단문 SMS로 전송합니다.
  - Android 14 `app_process` 환경에서 `SmsManager.sendTextMessage()`를 우선 시도하고, 실패 시 `ISms` Binder 리플렉션으로 자동 폴백합니다.
- **80바이트 초과 ~ 2000바이트 이하 (`LMS` 단일 장문)**:
  - 한국 통신사는 분할 SMS(UDH `sendMultipartTextMessage`)가 누락되거나 순서가 뒤바뀌는 문제가 빈번합니다.
  - 따라서 `80`바이트를 넘으면 **순수 Java로 OMA-TS-MMS-ENC v1.2 `M-Send.req` 바이너리 PDU(`MmsPduBuilder.java`)를 UTF-8 `text/plain` 단일 파트로 생성**해 **LMS 1건**으로 전송합니다.
  - `app_process64` 컨텍스트에서 `ActivityManager.getContentProviderExternal("mms", ...)`를 통해 `content://mms/drm`에 PDU를 임시 스테이징한 뒤 `IMms.sendMessage()` 또는 `SmsManager.sendMultimediaMessage()`로 발송하고, 발송 완료 후 스테이징 데이터를 자동 정리합니다.

### 4.2 수신: 3채널 폴링 (SMS / 삼성 RCS 채팅+ / LMS·MMS)

`SmsController.java`는 `3초` 간격으로 아래 3개 Android Content Provider를 모두 폴링하며, 기동 시점 이전의 기존 메시지는 시딩(`seedAllProviders`)해 무시합니다.

| 채널 | Content URI | `bridge_sms_id` 오프셋 | 비고 |
| --- | --- | --- | --- |
| 일반 단문 (`sms`) | `content://sms/inbox` (`type=1`) | 원 ID 그대로 (`0 + _id`) | 표준 SMS 수신함 |
| 삼성 채팅+ (`rcs`) | `content://im/chat` (`type=1`) | `1,000,000,000 + _id` | 삼성 메시지 앱 RCS 텍스트(`text/plain` 등) |
| 장문·멀티 (`mms`) | `content://mms/inbox` (`msg_box=1`) | `2,000,000,000 + _id` | `content://mms/part`에서 본문 추출, 빈 본문 지연 재시도(최대 2회) |

### 4.3 Gateway 측 안전 필터 및 발송 제한
- **중복 차단**: `calls.db`의 `sms_messages.bridge_sms_id` `UNIQUE` 인덱스로 3채널 재전달/중복 폴링을 차단합니다.
- **단축번호·자동문자 차단**: `ignore_shortcodes: true`일 때 `010`으로 시작하는 10자리 이상 휴대폰 번호만 응대하며, `[Web발신]`, `인증번호`, `OTP`, `보안코드`, `본인확인` 포함 문자는 자동 무시합니다.
- **발송량 제한**: `max_outbound_per_hour`(시간당 전체 발신 상한), `max_replies_per_sender_per_hour`(동일 발신자 시간당 답장 상한), `max_agent_sms_per_call`(통화 중 `send_sms_to_caller` 호출 상한)을 강제합니다.

---

## 5. 24시간 무인 무선 운영 가이드 (Linux / Proxmox LXC + Magisk)

무인 서버(Linux 미니 PC, Proxmox LXC 컨테이너 등)에서는 USB 케이블 대신 **공유기 Wi-Fi LAN 통신 + 토큰 인증 + Magisk 부팅 자동 기동**으로 구성하는 것을 권장합니다.

### 5.1 공유기 DHCP 고정 IP 설정
1. 스마트폰을 운영용 Wi-Fi에 연결합니다.
2. 공유기 관리 페이지(DHCP 고정 할당)에서 단말 MAC 주소에 고정 사설 IP(예: `192.0.2.100`)를 할당합니다.

### 5.2 브리지 LAN 인증 토큰 생성 (필수)

`127.0.0.1`이 아닌 LAN IP로 바인딩할 때는 반드시 비어 있지 않은 공유 토큰 파일이 있어야 `magisk_service_flip4_bridge.sh`가 기동을 허용합니다.

```bash
# 서버(또는 Mac)에서 64자리 16진수 토큰 생성
TOKEN="$(openssl rand -hex 32)"
echo "$TOKEN"

# 무선 ADB(adb connect <PHONE_WIFI_IP>:<ADB_PORT>) 또는 USB로 연결된 상태에서 단말에 토큰 파일 생성 (권한 600)
adb -s <YOUR_ADB_SERIAL> shell "su -c 'printf %s \"$TOKEN\" > /data/local/tmp/flip4-bridge.token && chmod 600 /data/local/tmp/flip4-bridge.token'"
```

> 이 토큰은 이후 서버의 `/etc/call-agent/env` 안 `BRIDGE_AUTH_TOKEN=<생성한 토큰>` (또는 `CALL_AGENT_BRIDGE_TOKEN`)에 동일하게 입력합니다. HTTP/WS는 `Authorization: Bearer <token>`, 오디오 TCP 소켓은 첫 프레임 `CTRL_AUTH (0x08)`로 인증합니다.

### 5.3 Magisk 부팅 자동 기동 스크립트 설치

단말에 `flip4-bridge.dex`가 배포된 상태에서 무선 ADB(`adb connect`) 또는 USB로 Magisk `service.d` 스크립트를 설치합니다. 설치 후에는 재부팅 시에도 USB나 ADB 없이 자동 기동됩니다.

```bash
adb -s <YOUR_ADB_SERIAL> push android-bridge/scripts/magisk_service_flip4_bridge.sh /data/local/tmp/
adb -s <YOUR_ADB_SERIAL> shell 'su -c "mv /data/local/tmp/magisk_service_flip4_bridge.sh /data/adb/service.d/99-flip4-bridge.sh && chmod 755 /data/adb/service.d/99-flip4-bridge.sh"'
```

이 스크립트는 재부팅 시:
1. `sys.boot_completed=1` 대기 (최대 120초)
2. `wlan0` IPv4 할당 대기 (최대 120초)
3. `/data/local/tmp/flip4-bridge.token` 존재 확인 후 `app_process64`로 `com.flip4.bridge.Main` 백그라운드 기동

### 5.4 배터리 80% 충전 보호 팁 (24시간 상시 전원 연결 필수 권장)

상시 충전기를 꽂아 둘 경우 배터리 스웰링 방지를 위해 **80% 충전 상한**을 켜 두세요.

```bash
export ADB_SERIAL=<YOUR_ADB_SERIAL>
bash android-bridge/scripts/enable_battery_protect.sh
```

One UI 설정(`battery_protection_threshold=80`, `protect_battery`)과 `/sys/class/power_supply/battery/batt_full_capacity=80` 적용 여부를 자동으로 검증합니다.

### 5.5 Linux / Proxmox LXC `systemd` 서비스 설치

```bash
# 1) 전용 계정 및 디렉터리 준비 (서버에서 root 실행)
sudo useradd -r -s /usr/sbin/nologin call-agent || true
sudo mkdir -p /opt/call-agent /etc/call-agent /var/lib/call-agent
sudo chown -R call-agent:call-agent /opt/call-agent /var/lib/call-agent

# 2) 프로젝트 복사 및 가상환경(.venv) 설치
sudo rsync -a --exclude '.git' --exclude '.venv' ./ /opt/call-agent/
cd /opt/call-agent && sudo -u call-agent uv sync --no-dev

# 3) 설정 및 비밀값 파일 배치
sudo cp deploy/config.lxc.example.yaml /etc/call-agent/config.yaml
# /etc/call-agent/config.yaml에서 bridge.host를 단말 고정 IP(예: "192.0.2.100")로 수정,
# auto_adb_forward: false 유지, persona 커스터마이징

# /etc/call-agent/livekit.env 작성 (chmod 600, chown call-agent:call-agent)
#   LIVEKIT_URL=wss://<YOUR_PROJECT>.livekit.cloud
#   LIVEKIT_API_KEY=<YOUR_LIVEKIT_API_KEY>
#   LIVEKIT_API_SECRET=<YOUR_LIVEKIT_API_SECRET>
# /etc/call-agent/env 작성 (chmod 600, chown call-agent:call-agent)
#   BRIDGE_AUTH_TOKEN=<단말에 저장한 64자리 토큰>

# 4) systemd 유닛 등록 및 시작 (원격 MCP 필요 시 call-agent-mcp.service 함께 등록)
sudo cp deploy/call-agent-gateway.service deploy/call-agent-worker.service deploy/call-agent-mcp.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now call-agent-gateway.service call-agent-worker.service
# 원격 Streamable HTTP MCP(/mcp, :18781) 활성화 시:
# sudo systemctl enable --now call-agent-mcp.service

# 5) 상태 및 실시간 로그 확인
sudo systemctl status call-agent-gateway call-agent-worker call-agent-mcp
sudo journalctl -u call-agent-gateway -u call-agent-worker -u call-agent-mcp -f
```

> **호환 별칭(1릴리스):** `flip4_call_agent` Python 패키지 shim, `flip4-call-agent` CLI 별칭, `FLIP4_*` 환경변수 fallback, 기존 `deploy/flip4-*.service` 템플릿을 함께 제공합니다. 신규 배포에는 위 `call-agent` 이름을 사용하세요.

> **원격 MCP 리버스 프록시(`deploy/caddy-mcp.example.caddy` · Cloudflare Tunnel):** `/etc/call-agent/env`에 `MCP_AUTH_TOKEN`과 `MCP_ALLOWED_HOSTS`를 설정해 `call-agent-mcp.service`가 `127.0.0.1:18781/mcp`에서 `Bearer` 토큰 및 `Host` 헤더(DNS 리바인딩 방어)를 검증하도록 두고, 앞단에 Caddy(`deploy/caddy-mcp.example.caddy` — `Authorization` 로그 마스킹, `/` · `/healthz`에 `404` 응답) 또는 Cloudflare Tunnel을 연결하세요. 비-루프백 호스트에 `auth_token` 없이 바인딩하면 즉시 기동이 거부됩니다.

---

## 6. 선택 사항 — 외부 예약/업무 API 연동 (`booking_api`) 및 웹훅

### 6.1 실시간 예약 가능 시간 조회 (`booking_api`)

외부 예약 서버가 있을 때 `booking_api.enabled: true`로 켜면:
- **통화 중**: AI가 `check_consultation_availability(mode="phone"|"visit", date_hint="내일")` 도구를 호출해 빈 시간대를 안내합니다.
- **문자 응대 중**: `SmsResponder`가 `"예약"`, `"가능"`, `"내일"`, `"방문"`, `"전화"` 등 일정 질의를 감지하면 자동으로 빈 시간을 조회해 프롬프트에 주입합니다.
- 동일 `mode` 결과는 `cache_ttl_sec`(기본 60초) 동안 캐싱되며, 발신자 개인정보(PII)는 외부 API로 전송하지 않습니다. 장애/타임아웃 시 `persona.booking_url` 안내로 안전하게 폴백합니다.

#### 설정 예시 (`config.yaml` 또는 `.env`)
```yaml
booking_api:
  enabled: true
  base_url: "http://127.0.0.1:8080"   # 환경변수 BOOKING_API_BASE_URL 로도 오버라이드 가능
  timeout_sec: 3.0
  cache_ttl_sec: 60.0
```

#### 기대 HTTP 요청 & 응답 스키마
- **요청**: `GET <base_url>/api/consultation/availability?mode=phone` (또는 `mode=visit`)
  - 헤더: `Accept: application/json`
- **응답 JSON 예시 (`200 OK`)**:

```json
{
  "mode": "phone",
  "timeZone": "Asia/Seoul",
  "from": "2026-12-07",
  "to": "2027-01-03",
  "days": {
    "2026-12-07": ["10:00", "10:30", "14:00"],
    "2026-12-08": [],
    "2026-12-09": ["11:00", "11:30", "15:00", "15:30"]
  }
}
```
- `days`는 `YYYY-MM-DD` 문자열 키와 예약 가능 시각(`HH:MM`) 배열의 맵이어야 합니다(빈 배열 `[]`은 해당 날짜 마감).

### 6.2 통화 종료 웹훅 (`admin_webhook`, `schema_version: "1.0"`)

`.env`에 `ADMIN_WEBHOOK_URL`과 `ADMIN_WEBHOOK_TOKEN`을 설정하면 통화 종료 시 `POST` JSON 요약이 전송됩니다. 미설정·전송 실패 시에도 `data/calls.db`의 `calls` 테이블에 `webhook_status`(`pending` | `sent` | `failed` | `skipped`)와 전문이 항상 보존됩니다.

```json
{
  "schema_version": "1.0",
  "call_id": "in-abc123",
  "direction": "inbound",
  "caller_number": "01012345678",
  "contact_name": null,
  "started_at": "2026-12-04T13:00:00+00:00",
  "ended_at": "2026-12-04T13:01:12+00:00",
  "duration_sec": 72.0,
  "status": "completed",
  "summary_ko": "통화유형: 수신 (72.0초) | 상대방: 01012345678 | 핵심내용: ...",
  "intake_fields": {
    "caller_name": "홍길동",
    "callback_number": "01012345678",
    "consultation_type": "phone",
    "preferred_time": "오후 2시",
    "inquiry_category": "상담·예약 문의"
  },
  "follow_up_needed": true,
  "transcript": [
    {
      "speaker": "agent",
      "text": "안녕하세요, 샘플 상담센터 AI 상담 도우미입니다...",
      "created_at": "2026-12-04T13:00:02+00:00"
    }
  ]
}
```

---

## 7. 트러블슈팅 FAQ

### Q1. 삼성 폰에서 통화가 `ACTIVE`가 되면 발신자 번호가 `***********`로 마스킹됩니다.
- 삼성 One UI `dumpsys` 특성상 `RINGING` 상태에서는 실제 번호가 보이지만 통화 수락(`ACTIVE`) 직후 `***********`로 바뀌는 경우가 있습니다.
- `TelecomController.java`와 `CallGateway._handle_active`가 **`RINGING` 단계에서 prewarm된 실제 발신번호를 보존**하므로 `whitelist` 검사, SQLite 저장, 통화 중 `send_sms_to_caller` 모두 정상 동작합니다. 다만 보안상 미예열 `ACTIVE` 상태에서 번호가 마스킹되어 있으면 차단(종료)합니다.

### Q2. 긴 한국어 문자를 보냈는데 수신자 폰에 문자가 쪼개지거나 도착하지 않습니다(장문 UDH 문제).
- 한국 통신사 망은 다중 파트 UDH 분할 SMS 수신이 불안정합니다.
- 본 브리지는 `EUC-KR` 기준 `80`바이트 또는 `68`자 초과 시 분할 SMS 대신 **LMS 1건(`M-Send.req`)**으로 자동 전환합니다.
- 문제가 지속되면 `curl -s -H "Authorization: Bearer $BRIDGE_AUTH_TOKEN" http://<PHONE_WIFI_IP>:18765/sms/status` (loopback 시 `http://127.0.0.1:18765/sms/status`)에서 `lms_ready: true`, `imms_binder_ready: true`, `default_sms_sub_id >= 0`인지 확인하세요.

### Q3. `build_and_deploy.sh` 실행 시 `d8`이 실패하거나 익명 클래스 오류가 납니다.
- 최신 `javac`와 `build-tools 34.0.0 d8` 조합에서 익명 내부 클래스(`ClassName$1.class`)의 `InnerClasses` 속성이 `d8` NPE를 유발할 수 있습니다.
- `android-bridge/src/` 및 `test/` 코드 작성 시 **익명 내부 클래스와 람다로 익명 클래스를 만들지 말고**, `ControlServer`, `SmsController`처럼 `private static final class`로 명시 구현하세요. `build_and_deploy.sh`와 `pytest`가 `*$[0-9]*.class` 0건을 자동 검증합니다.

### Q4. PC에 Android 기기가 여러 대 연결되어 ADB 명령이 실패합니다.
- `adb devices`로 대상 단말 시리얼을 확인한 뒤 아래 둘 중 하나(또는 모두)를 설정하세요:
  - 셸 스크립트 실행 시: `export ADB_SERIAL=<YOUR_ADB_SERIAL>`
  - `.env` / `config.yaml`: `CALL_AGENT_ADB_SERIAL=<YOUR_ADB_SERIAL>` 및 `bridge.adb_serial: "<YOUR_ADB_SERIAL>"`
- 무선 운영(`bridge.auto_adb_forward: false`)에서는 `adb` 없이 `bridge.host` IP로 직접 연결됩니다.

### Q5. 무선(LAN) 모드에서 게이트웨이가 브리지에 붙지 못하거나 `401 Unauthorized`가 발생합니다.
1. 단말 `/data/local/tmp/flip4-bridge.token`과 게이트웨이 `BRIDGE_AUTH_TOKEN`(또는 `CALL_AGENT_BRIDGE_TOKEN`) 앞뒤 공백·개행이 일치하는지 확인하세요.
2. 단말 로그(`/data/local/tmp/flip4-bridge.log`)에서 `auth=enabled` 및 `wlan0` 바인딩 IP를 확인하세요.
3. 서버↔단말 간 동일 서브넷 Wi-Fi 격리(AP Isolation)가 켜져 있지 않은지 확인하고 TCP `18765`, `18766` 연결을 점검하세요.

### Q6. 통화 중 내 목소리가 울리거나(에코) 상대방에게 AI 목소리가 들리지 않습니다.
- `config.yaml`에서 아래 값을 점검하세요:
  - `bridge.samsung_uplink_mode`: 기본 `"translation_tx_mute"` (삼성 통화 번역 Uplink 경로)
  - `bridge.mute_mic_during_call`: 물리 마이크 동시 음소거가 필요하면 `true`
  - `gateway.aec_enabled`: `true`, `gateway.aec_stream_delay_ms`: `80`~`140` 범위 조정
- 비통화 상태에서 오디오 경로를 점검하려면 `POST http://127.0.0.1:18780/calls/test-tone` (`{"allow_probe_mode": true}`) 또는 `GET http://<PHONE_WIFI_IP>:18765/audio/probe` (loopback 시 `bash android-bridge/scripts/verify_bridge.sh`)를 실행하세요.
