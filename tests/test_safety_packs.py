from call_agent.safety import (
    PreDialGuard,
    diagnose_sip_error,
    load_safety_policies,
    normalize_phone_number,
)


def test_load_safety_policies_has_us_kr_jp_packs():
    policies = load_safety_policies()
    assert {"US", "KR", "JP"} <= set(policies["countries"].keys())
    assert policies["auto_redial_allowed"] is False
    assert "911" in policies["global_emergency_numbers"]
    assert "112" in policies["global_emergency_numbers"]
    assert "0120" in policies["countries"]["JP"]["blocked_prefixes"]
    assert "060" in policies["countries"]["KR"]["blocked_prefixes"]
    assert "1900" in policies["countries"]["US"]["blocked_prefixes"]


def test_predial_guard_blocks_emergency_numbers():
    guard = PreDialGuard()
    for number in ("911", "112", "+82 112", "+1 911", "000", "119", "1339"):
        result = guard.check(number, dry_run=True)
        assert result.allowed is False, number
        assert result.rule_triggered == "emergency_number", number


def test_predial_guard_blocks_short_codes_and_paid_prefixes():
    guard = PreDialGuard()
    short = guard.check("12345", dry_run=True)
    assert short.allowed is False and short.rule_triggered == "short_code"

    kr_paid = guard.check("060-000-0000", dry_run=True)
    assert kr_paid.allowed is False
    assert kr_paid.rule_triggered.startswith("blocked_prefix:")

    jp_toll_free = guard.check("+81 120 000 000", dry_run=True)
    assert jp_toll_free.allowed is False
    assert jp_toll_free.rule_triggered == "blocked_prefix:0120"
    assert jp_toll_free.diagnostic is not None
    assert jp_toll_free.diagnostic.code == 480
    assert jp_toll_free.diagnostic.action == "fallback"

    us_premium = guard.check("+1 900 555 0100", dry_run=True)
    assert us_premium.allowed is False
    assert us_premium.rule_triggered in (
        "blocked_prefix:900",
        "blocked_prefix:1900",
    )
    assert us_premium.diagnostic is not None and us_premium.diagnostic.code == 403

    toll_free = guard.check("+1 800 555 0100", dry_run=True)
    assert toll_free.allowed is False


def test_predial_guard_allowlist_required_only_for_real_calls():
    guard = PreDialGuard(allowlist=["+12125550100"])
    dry = guard.check("+12125550100", dry_run=True)
    assert dry.allowed is True
    assert dry.country_hint == "US"

    not_listed_dry = guard.check("+13125550100", dry_run=True)
    assert not_listed_dry.allowed is True

    not_listed_real = guard.check("+13125550100", dry_run=False)
    assert not_listed_real.allowed is False
    assert not_listed_real.rule_triggered == "allowlist_required"

    listed_real = guard.check("+12125550100", dry_run=False)
    assert listed_real.allowed is True


def test_predial_guard_rate_limit_and_quota():
    clock = [1000.0]
    guard = PreDialGuard(max_calls_per_hour=2, clock=lambda: clock[0])
    assert guard.check("+12125550100", dry_run=True, consume_quota=True).allowed is True
    clock[0] += 10
    assert guard.check("+12125550100", dry_run=True, consume_quota=True).allowed is True
    clock[0] += 10
    blocked = guard.check("+12125550100", dry_run=True)
    assert blocked.allowed is False
    assert blocked.rule_triggered == "rate_limit"
    # After the sliding window passes, quota frees up
    clock[0] += 3601
    assert guard.check("+12125550100", dry_run=True).allowed is True


def test_predial_guard_rejects_empty_and_invalid():
    guard = PreDialGuard()
    assert guard.check("").allowed is False
    assert guard.check("   ").rule_triggered == "invalid_number"
    assert guard.auto_redial_allowed is False
    assert guard.max_duration_sec <= 180


def test_diagnose_sip_error_codes():
    assert diagnose_sip_error(200, "+12125550100").action == "ok"
    d403 = diagnose_sip_error(403, "+12125550100", "Forbidden")
    assert d403.action == "abort" and d403.code == 403
    d480 = diagnose_sip_error(480, "+81300000000", "Temporarily Unavailable")
    assert d480.action == "fallback"
    d486 = diagnose_sip_error(486, "+12125550100", "Busy Here")
    assert d486.action == "fallback"
    d408 = diagnose_sip_error(408, "+12125550100", "Request Timeout")
    assert d408.action == "fallback"
    assert diagnose_sip_error(999, "+12125550100").action == "skip"


def test_normalize_phone_number_handles_idd_vs_kr_mobile():
    assert normalize_phone_number("010-0000-0000") == "01000000000"
    assert normalize_phone_number("+82 10-0000-0000") == "+821000000000"
    assert normalize_phone_number("010 81 3 0000 0000", origin_country="JP").startswith("+81")


def test_guard_trunk_zero_emergency_and_unprefixed_toll_free():
    guard = PreDialGuard()
    for number in ("+81 0110", "+82 0112"):
        assert guard.check(number).rule_triggered == "emergency_number"
    assert not guard.check("800-555-0100").allowed
    for prefix in ("080", "1588", "1577", "1544", "1644", "1800"):
        assert not guard.check("+82" + prefix.removeprefix("0") + "0000").allowed
