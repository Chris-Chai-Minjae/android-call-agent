from pathlib import Path
import os

from flip4_call_agent import config as cfg_mod
from flip4_call_agent.config import (
    DEFAULT_CARTESIA_KO_VOICE_ID,
    AppConfig,
    PersonaConfig,
    load_config,
    load_runtime_env,
)


def test_inbound_safety_default_remains_disabled():
    cfg = AppConfig()
    assert cfg.inbound.mode == "disabled"
    assert cfg.inbound.allowlist == []

    example_cfg = load_config(Path("config.example.yaml"), load_env=False)
    assert example_cfg.inbound.mode == "disabled"
    assert example_cfg.inbound.allowlist == []
    assert cfg.voice_pipeline.tts.voice_id == DEFAULT_CARTESIA_KO_VOICE_ID
    assert example_cfg.voice_pipeline.tts.voice_id == DEFAULT_CARTESIA_KO_VOICE_ID

    yaml_text = Path("config.example.yaml").read_text(encoding="utf-8")
    assert "mode: all" in yaml_text


def test_generic_persona_defaults():
    for persona in (PersonaConfig(), load_config(Path("config.example.yaml"), load_env=False).persona):
        assert persona.business_name == "샘플 상담센터"
        assert "세종대로 100" in persona.office_address
        assert persona.representative_name == "담당자"
        assert persona.office_phone == "02-0000-0000"
        assert persona.sms_contact_phone == "010-0000-0000"
        assert persona.booking_url == "https://example.com/booking"
        assert persona.info_url == "https://example.com/info"
        assert "전화 상담" in persona.phone_consultation_info
        assert "방문 상담" in persona.visit_consultation_info
        assert "온라인 예약 페이지" in persona.reservation_guidance
        assert len(persona.service_categories) == 5
        assert persona.assistant_intro == (
            "안녕하세요, 샘플 상담센터 AI 상담 도우미입니다. "
            "문의 사항이나 예약 안내가 필요하시면 편하게 말씀해 주세요."
        )
        assert persona.outbound_intro == (
            "안녕하세요, 샘플 상담센터에서 예약 및 일정 안내 차 연락드린 AI 비서입니다."
        )
        assert "지원하지 않는 업무" in persona.out_of_scope_script
        assert "1~2문장" in persona.style
        guardrails_joined = "\n".join(persona.safety_guardrails)
        assert "AI 상담 도우미/AI 비서 신분" in guardrails_joined
        assert "사칭하지 않습니다" in guardrails_joined
        assert "민감한 금융·인증 정보" in guardrails_joined
        faq_joined = "\n".join(persona.faq_guidance)
        assert "https://example.com/booking" in faq_joined
        assert "010-0000-0000" in faq_joined
        intake_joined = "\n".join(persona.intake_fields_required)
        assert "성함" in intake_joined
        assert "회신 연락처" in intake_joined
        assert "주민등록번호" in persona.forbidden_topics


def test_env_admin_webhook_override(monkeypatch):
    monkeypatch.setenv("ADMIN_WEBHOOK_URL", "https://admin.example.com/api/call-summaries")
    monkeypatch.setenv("ADMIN_WEBHOOK_TOKEN", "adm-tok-123")
    cfg = load_config(Path("config.example.yaml"), load_env=False)
    assert cfg.notifier.admin_webhook_enabled is True
    assert cfg.notifier.admin_webhook_url == "https://admin.example.com/api/call-summaries"
    assert cfg.notifier.admin_webhook_token == "adm-tok-123"


def test_load_runtime_env_fallback_and_priority(tmp_path: Path, monkeypatch):
    for key in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LIVEKIT_ENV_FILE"):
        monkeypatch.delenv(key, raising=False)

    lk_default = tmp_path / "default_livekit.env"
    lk_default.write_text(
        "LIVEKIT_URL=wss://default.livekit.test\n"
        "LIVEKIT_API_KEY=<default_key>\n"
        "LIVEKIT_API_SECRET=<default_secret>\n",
        encoding="utf-8",
    )
    proj_env = tmp_path / ".env"
    proj_env.write_text(
        "LIVEKIT_API_KEY=<project_key>\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("LIVEKIT_URL", "wss://process.livekit.test")
    monkeypatch.setattr(cfg_mod, "DEFAULT_LIVEKIT_ENV_PATH", lk_default)
    monkeypatch.chdir(tmp_path)

    loaded = load_runtime_env()
    assert loaded == [Path(".env"), lk_default]
    assert os.environ["LIVEKIT_URL"] == "wss://process.livekit.test"
    assert os.environ["LIVEKIT_API_KEY"] == "<project_key>"
    assert os.environ["LIVEKIT_API_SECRET"] == "<default_secret>"


def test_load_runtime_env_respects_livekit_env_file_override(tmp_path: Path, monkeypatch):
    for key in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LIVEKIT_ENV_FILE"):
        monkeypatch.delenv(key, raising=False)

    custom_lk = tmp_path / "custom_livekit.env"
    custom_lk.write_text(
        "LIVEKIT_URL=wss://custom.livekit.test\n"
        "LIVEKIT_API_KEY=<custom_key>\n"
        "LIVEKIT_API_SECRET=<custom_secret>\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("LIVEKIT_ENV_FILE", str(custom_lk))
    monkeypatch.chdir(tmp_path)

    loaded = load_runtime_env()
    assert loaded == [custom_lk]
    assert os.environ["LIVEKIT_URL"] == "wss://custom.livekit.test"
    assert os.environ["LIVEKIT_API_KEY"] == "<custom_key>"
    assert os.environ["LIVEKIT_API_SECRET"] == "<custom_secret>"
