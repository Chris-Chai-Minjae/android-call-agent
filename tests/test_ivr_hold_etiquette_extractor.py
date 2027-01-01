from call_agent.etiquette import EtiquetteGate, list_etiquette_policies, load_etiquette_policy
from call_agent.extractor import extract_evidence, render_sms_receipt, turns_from_call_records
from call_agent.fallback import check_inventory_fallback
from call_agent.hold_detector import HoldDetector
from call_agent.ivr import IvrNavigator
from call_agent.models import (
    EvidenceTurn,
    InquiryStatus,
    IvrMode,
    SipDiagnostic,
    StoreTarget,
)
from call_agent.safety import PreDialGuard
from call_agent.store import TranscriptTurn
from call_agent.whisper import WhisperManager


def test_ivr_navigator_auto_multilingual():
    en = IvrNavigator(mode=IvrMode.AUTO)
    d1 = en.next_step("Welcome to Demo Store. Press 1 for store inventory, press 2 for hours.")
    assert d1.digit == "1"
    assert d1.step is not None and d1.step.digit_sent == "1"

    en2 = IvrNavigator(mode=IvrMode.AUTO)
    d2 = en2.next_step("For flagship floor stock press 2, for returns press 9.")
    assert d2.digit == "2"

    en3 = IvrNavigator(mode=IvrMode.AUTO)
    d3 = en3.next_step("For operator press 0.")
    assert d3.digit == "0"

    ko = IvrNavigator(mode=IvrMode.AUTO)
    dk = ko.next_step("데모 매장입니다. 재고 문의는 1번, 영업시간 안내는 2번을 눌러주세요.")
    assert dk.digit == "1"

    ja = IvrNavigator(mode=IvrMode.AUTO)
    dj = ja.next_step("デモストアです。在庫確認は1番、営業時間は2番を押してください。")
    assert dj.digit == "1"
    assert len(ja.path) == 1

    unknown = IvrNavigator(mode=IvrMode.AUTO)
    du = unknown.next_step("Please wait while we connect you.")
    assert du.digit is None


def test_ivr_navigator_preset_and_guided_modes():
    preset = IvrNavigator(mode=IvrMode.PRESET, preset_digits=["1", "2"])
    assert preset.next_step("press 9 for something").digit == "1"
    assert preset.next_step("press 8 for something").digit == "2"
    exhausted = preset.next_step("press 7")
    assert exhausted.digit is None
    assert "exhausted" in exhausted.reason

    guided = IvrNavigator(mode=IvrMode.GUIDED)
    waiting = guided.next_step("press 1 for inventory")
    assert waiting.digit is None
    guided_ok = guided.next_step("press 1 for inventory", guided_digit="4", guided_reason="operator said 4")
    assert guided_ok.digit == "4"
    assert guided.path[-1].digit_sent == "4"


def test_ivr_navigator_retry_cap_and_manual_record():
    nav = IvrNavigator(mode=IvrMode.AUTO, max_retries=1)
    nav.next_step("Press 1 for inventory")  # ok
    first_retry = nav.next_step("Invalid input, try again")
    second_retry = nav.next_step("Invalid input, try again")
    assert first_retry.digit is None or isinstance(first_retry.digit, str)
    assert second_retry.escalated is True
    assert second_retry.digit is None

    step = nav.record_manual_digit("5", reason="manual test")
    assert step.digit_sent == "5"
    assert nav.path[-1].digit_sent == "5"


def test_hold_detector_transitions():
    detector = HoldDetector()
    hold = detector.observe("Please hold while we transfer your call. [hold music]", timestamp_ms=1000)
    assert hold.state.value == "on_hold"
    assert hold.suppress_speech is True
    assert hold.event == "hold_started"
    assert detector.should_suppress_speech is True

    still = detector.observe("잠시만 기다려 주세요. 연결 중입니다.", timestamp_ms=2000)
    assert still.event == "hold_continued"
    assert still.suppress_speech is True

    resumed = detector.observe("여보세요, 무엇을 도와드릴까요?", timestamp_ms=5000)
    assert resumed.state.value == "resumed"
    assert resumed.suppress_speech is False
    assert resumed.resumed_now is True
    assert any(e["type"] == "human_resumed" for e in detector.events)
    human = [e for e in detector.events if e["type"] == "human_resumed"][0]
    assert human["hold_duration_ms"] == 4000


def test_etiquette_gate_requires_farewell_playback_and_allows_remote_hangup():
    gate = EtiquetteGate(lang="ko-KR")
    assert gate.policy.required_farewell_phrases == ("감사합니다", "수고하세요")
    assert gate.policy.post_farewell_wait_sec == 1.0

    state = gate.record_agent_turn("알겠습니다.", playback_completed=True)
    assert state.value == "idle"
    blocked = gate.can_end_call()
    assert blocked.allowed is False

    # Farewell utterance but playback not finished yet -> blocked
    state2 = gate.record_agent_turn("확인해 주셔서 감사합니다. 수고하세요.", playback_completed=False)
    assert state2.value == "farewell_pending"
    blocked2 = gate.can_end_call()
    assert blocked2.allowed is False
    assert "playback" in blocked2.reason

    gate.mark_playback_completed()
    allowed = gate.can_end_call()
    assert allowed.allowed is True
    assert allowed.wait_sec == 1.0
    assert gate.verified is True
    assert allowed.state.value == "ready_to_hangup"

    # Remote hangup bypasses farewell wait
    gate2 = EtiquetteGate(lang="ja-JP")
    gate2.record_agent_turn("ありがとうございます", playback_completed=True)
    bypass = gate2.can_end_call(remote_hangup=True)
    assert bypass.allowed is True
    assert bypass.wait_sec == 0.0
    assert bypass.bypassed_by_remote_hangup is True


def test_etiquette_gate_non_farewell_resets_previous_thanks():
    gate = EtiquetteGate(lang="ko-KR")
    gate.record_agent_turn("감사합니다.", playback_completed=False)
    pending = gate.can_end_call()
    assert pending.allowed is False
    gate.mark_playback_completed()
    assert gate.can_end_call().allowed is True
    # A later non-farewell turn must reset readiness
    gate.record_agent_turn("내일 오후 3시입니다.", playback_completed=True)
    assert gate.can_end_call().allowed is False

    # Negated farewell instruction does not count
    gate_neg = EtiquetteGate(lang="en-US")
    gate_neg.record_agent_turn("Do not say thank you.", playback_completed=True)
    assert gate_neg.can_end_call().allowed is False


def test_etiquette_packs_cover_verified_languages():
    langs = {p["lang"] for p in list_etiquette_policies()}
    assert langs == {"en-US", "ko-KR", "ja-JP", "default"}
    assert load_etiquette_policy("ja").lang == "ja-JP"
    assert load_etiquette_policy("fr-FR").status == "experimental"
    assert load_etiquette_policy(None).lang == "default"


def _turn(speaker: str, text: str, lang: str = "ko-KR") -> EvidenceTurn:
    return EvidenceTurn(speaker=speaker, text=text, lang=lang)


def test_extractor_confirmed_denied_uncertain_fail_closed():
    confirmed = extract_evidence(
        [
            _turn("agent", "안녕하세요, 재고 확인 부탁드립니다."),
            _turn("callee", "네, 재고 있습니다. 오늘 바로 구매 가능합니다."),
        ],
        caller_lang="ko-KR",
    )
    assert confirmed.status == InquiryStatus.CONFIRMED
    assert confirmed.evidence_quote == "네, 재고 있습니다. 오늘 바로 구매 가능합니다."
    assert confirmed.confidence >= 0.85

    denied = extract_evidence([_turn("callee", "죄송합니다. 제품은 현재 품절입니다.")], caller_lang="ko-KR")
    assert denied.status == InquiryStatus.DENIED
    assert denied.evidence_quote is not None

    hedging = extract_evidence(
        [_turn("callee", "아마 오후엔 있을 수도 있는데 잘 모르겠어요. 확인해 볼게요.")],
        caller_lang="ko-KR",
    )
    assert hedging.status == InquiryStatus.UNCERTAIN
    assert hedging.follow_up_needed is True

    mixed = extract_evidence(
        [_turn("callee", "재고 있습니다만 본점에 있을 수도 있어요.")],
        caller_lang="ko-KR",
    )
    assert mixed.status == InquiryStatus.UNCERTAIN

    # Confirmation phrase with a negation 'fail closed' -> uncertain
    negated = extract_evidence(
        [_turn("callee", "Yes, we have it, but not in stock.", lang="en-US")],
        caller_lang="en-US",
    )
    assert negated.status == InquiryStatus.UNCERTAIN

    # Non-200 SIP status always uncertain, even with a strong quote
    sip_failed = extract_evidence(
        [_turn("callee", "재고 있습니다.", lang="ko-KR")],
        caller_lang="ko-KR",
        sip_status=480,
    )
    assert sip_failed.status == InquiryStatus.UNCERTAIN
    assert sip_failed.evidence_quote is None

    empty = extract_evidence([_turn("agent", "안녕하세요")], caller_lang="ko-KR")
    assert empty.status == InquiryStatus.UNCERTAIN
    assert empty.confidence == 0.0


def test_extractor_japanese_and_english_patterns():
    ja = extract_evidence(
        [_turn("callee", "はい、在庫あります。本日ご来店いただけます。", lang="ja-JP")],
        caller_lang="ja-JP",
    )
    assert ja.status == InquiryStatus.CONFIRMED

    ja_uncertain = extract_evidence(
        [_turn("callee", "確認してみます。たぶん来週以降かもしれません。", lang="ja-JP")],
        caller_lang="ja-JP",
    )
    assert ja_uncertain.status == InquiryStatus.UNCERTAIN

    en = extract_evidence(
        [_turn("callee", "Sorry, it is out of stock right now.", lang="en-US")],
        caller_lang="en-US",
    )
    assert en.status == InquiryStatus.DENIED


def test_extractor_maps_call_agent_transcript_turns():
    records = [
        TranscriptTurn(call_id="c1", speaker="agent", text="Hello, could you check stock?"),
        TranscriptTurn(call_id="c1", speaker="caller", text="Yes, we have it in stock and ready for pickup."),
    ]
    turns = turns_from_call_records(records, default_lang="en-US")
    assert turns[0].speaker == "agent"
    assert turns[1].speaker == "callee"
    extracted = extract_evidence(turns, caller_lang="en-US")
    assert extracted.status == InquiryStatus.CONFIRMED


def test_render_sms_receipt_includes_sip_and_ivr():
    from call_agent.models import IvrStep

    receipt = render_sms_receipt(
        target_name="Example Store",
        target_number="+12125550100",
        item="widget",
        status=InquiryStatus.CONFIRMED,
        confidence=0.9,
        evidence_quote="Yes, we have it in stock.",
        etiquette_verified=True,
        ivr_path=[
            IvrStep(prompt="Press 1", digit_sent="1", reason="matched", timestamp_ms=100, attempt=1)
        ],
        sip_diagnostic=SipDiagnostic(
            code=480,
            reason="Temporarily Unavailable",
            number="+12125550100",
            explanation="skip",
            action="fallback",
        ),
        dry_run=True,
    )
    assert "[DRY-RUN]" in receipt
    assert "Example Store" in receipt
    assert "SIP 480: fallback" in receipt
    assert "IVR: 1" in receipt
    assert "Etiquette: VERIFIED" in receipt


def test_whisper_manager_lifecycle_and_sanitize():
    clock = [0]

    def now():
        clock[0] += 1
        return clock[0]

    manager = WhisperManager(clock_ms=now)
    item = manager.queue("call-1", "ask if they can hold one for 2 hours")
    assert item.status.value == "queued"
    assert manager.queue("call-1", "   ") if False else True
    try:
        manager.queue("call-1", "   ")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass

    injected = manager.inject_pending("call-1", timestamp_ms=100)
    assert len(injected) == 1 and injected[0].status.value == "injected"
    note = manager.build_private_system_note(injected)
    assert "DO NOT READ VERBATIM" in note

    consumed = manager.consume_injected("call-1", timestamp_ms=200)
    assert len(consumed) == 1
    assert manager.get_queue("call-1")[0].status.value == "consumed"

    safe = manager.sanitize_agent_utterance(
        "Sure, ask if they can hold one for 2 hours please.",
        injected,
    )
    assert "ask if they can hold one for 2 hours" not in safe.lower()


def test_check_inventory_fallback_short_circuits_on_confirmed_and_never_promotes_uncertain():
    guard = PreDialGuard(allowlist=["+12125550100", "+12125550101", "+12125550102"])
    targets = [
        StoreTarget(name="Store A", phone_number="+12125550100", lang="en-US", mock_outcome="denied"),
        StoreTarget(name="Store B", phone_number="+12125550101", lang="en-US", mock_outcome="confirmed", mock_reply="Yes, we have it in stock."),
        StoreTarget(name="Store C", phone_number="+12125550102", lang="en-US", mock_outcome="denied"),
    ]
    result = check_inventory_fallback(targets, "widget", caller_lang="en-US", dry_run=True, guard=guard)
    assert result.overall_status == InquiryStatus.CONFIRMED
    assert result.winner == "Store B"
    assert result.winner_number == "+12125550101"
    assert len(result.attempts) == 2
    assert "Winner: Store B" in result.sms_receipt

    targets_uncertain = [
        StoreTarget(name="Store A", phone_number="+12125550100", lang="en-US", mock_outcome="sip_480"),
        StoreTarget(name="Store B", phone_number="+12125550101", lang="en-US", mock_outcome="uncertain"),
    ]
    res2 = check_inventory_fallback(targets_uncertain, "widget", caller_lang="en-US", dry_run=True, guard=guard)
    assert res2.overall_status == InquiryStatus.UNCERTAIN
    assert res2.winner is None
    assert all(a.status == InquiryStatus.UNCERTAIN for a in res2.attempts)

    targets_denied = [
        StoreTarget(name="Store A", phone_number="+12125550100", lang="en-US", mock_outcome="denied"),
        StoreTarget(name="Store B", phone_number="+12125550101", lang="en-US", mock_outcome="denied"),
    ]
    res3 = check_inventory_fallback(targets_denied, "widget", caller_lang="en-US", dry_run=True, guard=guard)
    assert res3.overall_status == InquiryStatus.DENIED
    assert len(res3.attempts) == 2


def test_check_inventory_fallback_with_custom_call_fn():
    from call_agent.models import CallResult

    called: list[str] = []

    def call_fn(target: StoreTarget, item: str, caller_lang: str, dry_run: bool) -> CallResult:
        called.append(target.name)
        return CallResult(
            call_id=f"c-{target.name}",
            target_name=target.name,
            target_number=target.phone_number,
            status=InquiryStatus.CONFIRMED,
            confidence=0.9,
        )

    targets = [
        StoreTarget(name="Store A", phone_number="+12125550100"),
        StoreTarget(name="Store B", phone_number="+12125550101"),
    ]
    result = check_inventory_fallback(targets, "widget", dry_run=False, call_fn=call_fn)
    assert called == ["Store A"]
    assert result.overall_status == InquiryStatus.CONFIRMED


def test_polite_farewell_and_inventory_questions_are_not_evidence():
    for text in ("ありがとうございます。", "Is it in stock?", "재고 있어요?"):
        assert extract_evidence([_turn("callee", text)]).status == InquiryStatus.UNCERTAIN
