"""Settings the GUI feed reports: values in effect and keys left at their default."""

from sparkgap import _gui_settings


def test_empty_config_reports_defaults() -> None:
    eff, defaults = _gui_settings({}, 48_000)
    assert eff["cw_decoder"] == "itila2" and eff["telnet_port"] == 7300
    assert eff["enable_ft8"] is True
    assert eff["spot_rule"] == "gates"
    assert eff["flex_daxiq_channel"] is None  # not a Flex config
    assert "telnet_port" in defaults and "sample_rate" not in defaults


def test_itila2_runs_the_gated_rule_by_default() -> None:
    eff, defaults = _gui_settings({"cw_decoder": "itila2"}, 96_000)
    assert eff["spot_rule"] == "gates" and "spot_rule" in defaults
    assert _gui_settings({"cw_decoder": "itila"}, 96_000)[0]["spot_rule"] == "off"


def test_rbn_validation_reports_its_days() -> None:
    cfg = {"spot_validation": "normal", "spot_validation_calls": "rbn", "sdr_type": "flex"}
    eff, defaults = _gui_settings(cfg, 96_000)
    assert eff["rbn_known_days"] == 7 and "rbn_known_days" in defaults
    assert eff["flex_daxiq_channel"] == 1 and "flex_daxiq_channel" in defaults


def test_validation_is_normal_under_the_gated_rule_and_off_without_a_rule() -> None:
    eff, _ = _gui_settings({}, 48_000)
    assert eff["spot_validation"] == "normal" and eff["rbn_known_days"] is None
    eff, _ = _gui_settings({"spot_rule": "off", "spot_validation_calls": "rbn"}, 48_000)
    assert eff["spot_validation"] == "off" and eff["spot_validation_calls"] == "off"


def test_validation_off_is_accepted() -> None:
    eff, _ = _gui_settings({"spot_validation": "off", "spot_validation_calls": "rbn"}, 48_000)
    assert eff["spot_validation"] == "normal" and eff["spot_validation_calls"] == "rbn"


def test_decoder_keys_are_reported() -> None:
    eff, defaults = _gui_settings({"itila_window_sec": 30}, 48_000)
    assert eff["itila_window_sec"] == 30.0 and "itila_window_sec" not in defaults
    assert eff["itila_max_bins"] == 200 and eff["itila_decode_threads"] == 1


def test_afc_is_reported_for_itila2() -> None:
    eff, defaults = _gui_settings({"itila2_afc": True}, 48_000)
    assert eff["itila2_afc"] is True and "itila2_afc" not in defaults
    eff, defaults = _gui_settings({}, 48_000)
    assert eff["itila2_afc"] is False and "itila2_afc" in defaults
    assert _gui_settings({"cw_decoder": "itila"}, 48_000)[0]["itila2_afc"] is None
    eff3, _, _ = _gui_settings({"cw_decoder": "itila3", "itila2_afc": True}, 48_000)
    assert eff3["cw_decoder"] == "itila3" and eff3["itila2_afc"] is True


def test_the_gated_rule_is_reported_with_the_level_it_applies() -> None:
    eff, _ = _gui_settings({"spot_validation_calls": "rbn"}, 48_000)
    assert eff["spot_rule"] == "gates"
    assert eff["spot_validation"] == "normal" and eff["spot_validation_calls"] == "rbn"
    assert _gui_settings({"spot_rule": "off"}, 48_000)[0]["spot_rule"] == "off"


def test_the_gated_rule_takes_6_db_at_gate_9_unless_set() -> None:
    from sparkgap import _make_spot_rule
    tracker = type("T", (), {"_matches_patt3ch": lambda self, c: "active"})()
    assert _make_spot_rule({}, tracker).stronger_db == 6.0
    assert _make_spot_rule({"spot_rule_strongest_db": 10}, tracker).stronger_db == 10.0
    assert _make_spot_rule({}, tracker).fuzzy_rival is True    # on by default
    assert _make_spot_rule({"spot_rule_fuzzy_rival": False}, tracker).fuzzy_rival is False
    assert _make_spot_rule({}, tracker).apart_db == 6.0       # spot_rule_word_snr_db: on, 6 dB
    assert _make_spot_rule({"spot_rule_word_snr_db": 8}, tracker).apart_db == 8.0
    for off in (False, None, 0):
        assert _make_spot_rule({"spot_rule_word_snr_db": off}, tracker).apart_db is None
    assert _make_spot_rule({}, tracker).busted_copy is True     # on by default
    assert _make_spot_rule({}, tracker).freq_owner is True      # on by default
    assert _make_spot_rule({"spot_rule_freq_owner": False}, tracker).freq_owner is False
    assert _make_spot_rule({}, tracker).clip_windows is True      # on by default
    assert _make_spot_rule({}, tracker).clip_known is True
    assert _make_spot_rule({"spot_rule_clip_windows": False, "spot_rule_clip_known": False}, tracker).clip_known is False
    assert _make_spot_rule({}, tracker).signoff_min == 2       # spot_rule_qso_signoffs: on, 2
    assert _make_spot_rule({"spot_rule_qso_signoffs": 3}, tracker).signoff_min == 3
    for off in (False, None, 0):
        assert _make_spot_rule({"spot_rule_qso_signoffs": off}, tracker).signoff_min is None
    assert _make_spot_rule({"spot_rule_busted_copy": False}, tracker).busted_copy is False
    for off in (None, 0):
        assert _make_spot_rule({"spot_rule_strongest_db": off}, tracker).stronger_db is None


def test_decoder_snr_is_on_with_itila2_unless_set() -> None:
    from sparkgap import _snr_decoder_on
    assert _snr_decoder_on({}) and _snr_decoder_on({"cw_decoder": "itila2"})
    assert not _snr_decoder_on({"cw_decoder": "itila"})
    assert not _snr_decoder_on({"itila2_snr_decoder": False})
    assert _snr_decoder_on({"cw_decoder": "itila", "itila2_snr_decoder": True})


def test_why_answers_from_the_gate_rule() -> None:
    """cdub89/SparkGap#51 R10: the answer to SparkGap Web's why message."""
    from sparkgap import _why_answer
    from spot_rule2 import GateSpotRule
    rule = GateSpotRule(lambda c: "active")
    win = rule.window_id(1, 1, 0.0)
    rule.feed(win, 7031.4, "K1VUT K1VUT", 0.0)                  # no keyword: gate 5
    assert _why_answer(rule, "K1VUT", 7031.0) == "Not heard calling CQ"
    assert _why_answer(rule, "W1AW", 7031.0) == "No decision on this call yet"
    assert _why_answer(None, "K1VUT", 7031.0) == "No spot rule running"


def test_a_spot_s_reason_is_taken_even_when_it_does_not_go_out() -> None:
    """A blacklisted call's reason is taken too, so spot_why does not grow over a long run."""
    from types import SimpleNamespace
    import sparkgap
    from spot_rule2 import GateSpotRule
    rule = GateSpotRule(lambda c: "active")
    t = sparkgap.SpotTracker.__new__(sparkgap.SpotTracker)
    t.spot_rule, t.blacklist = rule, {"K1ABC"}
    rule.feed(rule.window_id(1, 1, 0.0), 7030.0, "CQ CQ DE K1ABC K1ABC K", 0.0)
    t._pass_intents = {id(rule): {7030.0: SimpleNamespace(snr_db=10.0, wpm=20)}}
    assert t.flush_pass() == [] and rule.spot_why == {}


def test_itila3_always_uses_the_gated_rule() -> None:
    """itila3 runs only the Gated Rule even when spot_rule_gates is unset or false."""
    from types import SimpleNamespace
    from sparkgap import _make_spot_rule, _telnet_cq_only
    from spot_rule2 import GateSpotRule
    eff, _, _ = _gui_settings({"cw_decoder": "itila3", "spot_rule": "repeat"}, 96000)
    assert eff["spot_rule"] == "gates"
    assert eff["spot_validation"] == "normal"
    tracker = SimpleNamespace(valid_calls=set(), _matches_patt3ch=lambda c: "active")
    rule = _make_spot_rule({"cw_decoder": "itila3", "spot_rule": "repeat", "spot_rule_gates": False}, tracker)
    assert isinstance(rule, GateSpotRule)
    assert _telnet_cq_only({"cw_decoder": "itila3", "enable_ft8": False, "enable_rtty": False}) is True
