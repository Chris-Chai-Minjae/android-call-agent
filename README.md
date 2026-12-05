# Android Call Agent Starter

루팅된 삼성 Android(12~14, Magisk) 단말을 **전용 전화·문자 브리지**로 사용하고, PC 또는 Linux 서버의 **LiveKit Agents + OpenAI Realtime / Cartesia + WebRTC AEC3**로 한국어 양방향 AI 전화 응대 및 SMS/LMS/RCS 자동 응대를 수행하는 범용 스타터 패키지입니다.

병원·의원, 법률·세무 사무소, 고객센터, 예약제 매장 등 어떤 업종에서도 `config.yaml`의 `persona` 섹션만 수정해 바로 운영할 수 있습니다.

> 전체 설치, 무선 24시간 운영, 한국 통신사 SMS/LMS/채팅+(RCS) 구조, 선택형 예약 API 연동 및 트러블슈팅은 **[MANUAL.md](./MANUAL.md)**를 참고하세요.

---

## 1. 아키텍처 개요

```text
[발신자 휴대폰 / VoLTE·SMS·LMS·RCS]
        │  ▲
        ▼  │  (Telephony Rx / Tx · SMS · LMS · RCS)
[루팅된 삼성 Android (12~14, Magisk root)]
  • /data/local/tmp/flip4-bridge.dex (app_process64 root 데몬)
  • HTTP/WS 제어 (:18765): /health, /call/*, /events, /sms/*, /audio/*
  • Framed TCP 오디오 (:18766): 16kHz 16-bit mono PCM (20ms = 640B)
        │  ▲  (USB ADB port forward 또는 공유기 LAN + Bearer/CTRL_AUTH 토큰)
        ▼  │
[PC / Linux / Proxmox LXC — CallGateway (127.0.0.1:18780)]
  • 수신 통화/문자 정책 필터 (기본 disabled / 테스트 시 whitelist 권장)
  • WebRTC AEC3 에코 제거 + 16kHz 양방향 오디오 릴레이
  • SQLite 원장 (data/calls.db) + SmsResponder (SMS/LMS/RCS 자동응대)
  • 선택형 예약 API 조회 (booking_api) & 통화 요약 웹훅 (admin_webhook)
        │  ▲  (LiveKit WebRTC + DataChannel: call-control)
        ▼  │
[AgentWorker (LiveKit Agents)]       [MCP Client (Claude 등, stdio)]
  • Realtime (gpt-realtime-2.1)        • make_call / hangup_call
    또는 Pipeline (STT+LLM+TTS)        • send_sms / list_sms
  • 도구: end_call / send_sms_to_caller • get/set_inbound_policy
          check_consultation_availability  • get/set_sms_policy
```

---

## 2. 5분 USB 빠른 시작

### 사전 준비물
- 루팅된 삼성 Android 12~14 기기 (USB 디버깅 ON + Magisk `su` 권한 허용 + 유심 개통)
- JDK 11+ (`javac`, `java`), Android SDK Platform 34 (`android.jar`) 및 Build-Tools `34.0.0` (`d8`), `adb`
- Python 3.12 (`>=3.11,<3.14`) 및 `uv`
- LiveKit Cloud 프로젝트 URL / API Key / API Secret

### 설치 및 실행

```bash
# 1) 환경 변수 및 설정 템플릿 복사
cp .env.example .env
cp config.example.yaml config.yaml

# .env에 LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET, FLIP4_ADB_SERIAL 입력
# config.yaml의 persona 섹션을 내 상호·안내문으로 수정 (테스트 시 inbound/sms mode는 whitelist 권장)

# 2) Python 의존성 설치
uv sync

# 3) Android 브리지 빌드(javac -source 11 + d8) 및 USB 배포
export ADB_SERIAL=<YOUR_ADB_SERIAL>
bash android-bridge/scripts/build_and_deploy.sh
bash android-bridge/scripts/verify_bridge.sh

# 4) 터미널 1 — Voice Agent Worker 기동
uv run flip4-call-agent agent --mode start

# 5) 터미널 2 — Gateway + HTTP 제어 API(:18780) 기동
uv run flip4-call-agent gateway
```

정상 기동 후 상태·문자 모듈 확인:

```bash
curl -s http://127.0.0.1:18780/health | python3 -m json.tool
curl -s http://127.0.0.1:18765/sms/status | python3 -m json.tool
uv run flip4-call-agent status
```

---

## 3. 안전 기본값 및 업종 커스터마이징

- **기본 수신 차단**: `config.example.yaml`의 `inbound.mode`와 `sms.inbound_reply_mode`는 모두 `disabled`입니다. 실기기 테스트 시 반드시 본인 번호만 넣은 `whitelist` 모드로 먼저 검증한 뒤 운영 전환(`all` 또는 `non_contacts`)하세요.
- **업종별 템플릿**: `config.yaml`의 `persona:` 항목(`business_name`, `office_address`, `office_phone`, `sms_contact_phone`, `booking_url`, `service_categories`, `assistant_intro`, `safety_guardrails` 등)만 바꾸면 코드 수정 없이 AI 전화·문자 페르소나가 바뀝니다.
- **비밀값 관리**: `.env`, `config.yaml`, `data/`, `*.db`, `*.log`, `android-bridge/build/`는 `.gitignore`에 포함되어 있습니다.

---

## 4. MCP 서버 등록 (선택)

Claude Code(`.mcp.json`) 또는 Claude Desktop 설정에 아래 블록을 추가하면 11개 통화·SMS 제어 도구를 바로 호출할 수 있습니다.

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

제공 도구(11종):
- 통화 제어/조회: `make_call`, `hangup_call`, `get_call_status`, `list_recent_calls`, `get_call_detail`
- 수신 정책: `get_inbound_policy`, `set_inbound_policy`
- 문자 제어/조회: `send_sms`, `list_sms`, `get_sms_policy`, `set_sms_policy`

---

## 5. 테스트 및 상세 매뉴얼

```bash
# Python 전체 테스트 + Java(javac/d8 익명 클래스 0건) + JVM 셀프 테스트 실행
uv run pytest -v
```

- 상세 설치·운영 매뉴얼: [MANUAL.md](./MANUAL.md)
- 무인 무선 운영 예제: [deploy/config.lxc.example.yaml](./deploy/config.lxc.example.yaml), [deploy/flip4-gateway.service](./deploy/flip4-gateway.service), [deploy/flip4-agent.service](./deploy/flip4-agent.service)
- Magisk 부팅 자동실행 스크립트: [android-bridge/scripts/magisk_service_flip4_bridge.sh](./android-bridge/scripts/magisk_service_flip4_bridge.sh)
