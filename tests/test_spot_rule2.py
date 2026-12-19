"""Gate spot rule (spot_rule2.py): one pass and one fail case per requirement."""

from spot_rule import tokens
from spot_rule2 import GateSpotRule, fuller_copy, keyword_calls, rival_reads, said

RARE = {"KX9QQ"}          # unflagged patt3ch pattern: 3 reads
NONE = {"TT5T"}           # no pattern: 5 reads


def _shape(c: str) -> str | None:
    return None if c in NONE else ("rare" if c in RARE else "active")


def _rule(**kw) -> GateSpotRule:
    return GateSpotRule(_shape, **kw)


def _feed(rule: GateSpotRule, text: str, t: float = 0.0, f: float = 14025.0, w: int | None = None,
          snr: float | None = None) -> list[str]:
    win = rule.window_id(round(f * 10), int(t) if w is None else w, t)
    rule.feed(win, f, text, t, snr)
    return [c for c, _ in rule.end_pass()]


def _why(rule: GateSpotRule, call: str) -> int:
    return [r for _, _, c, r, _ in rule.trace if c == call][-1]


def test_spot_on_cq() -> None:
    r = _rule()
    assert _feed(r, "CQ CQ DE K1ABC K1ABC K") == ["K1ABC"]


def test_2_banned() -> None:
    r = _rule(banned=["K1ABC"])
    assert _feed(r, "CQ K1ABC K1ABC") == [] and _why(r, "K1ABC") == 2


def test_3_reads_by_pattern() -> None:
    r = _rule()
    assert _feed(r, "CQ CWT N5RG", w=1) == [] and _why(r, "N5RG") == 3          # + pattern: 1 of 2
    assert _feed(r, "CQ CWT N5RG", t=30, w=2) == ["N5RG"]                     # same signal: 2 reads
    assert _feed(r, "CQ KX9QQ KX9QQ", f=7030.0) == [] and _why(r, "KX9QQ") == 3   # rare: 2 of 3
    assert _feed(r, "CQ TT5T TT5T TT5T TT5T", f=3530.0) == []          # none: 4 of 5
    assert _why(r, "TT5T") == 3


def test_3_unlisted_call_needs_one_more_read() -> None:
    r = _rule(listed=lambda c: c == "K7IUK")
    assert _feed(r, "CQ K7IUK K7IUK") == ["K7IUK"]                               # listed: 2 of 2
    assert _feed(r, "CQ K7IUM K7IUM", f=7030.0) == [] and _why(r, "K7IUM") == 3   # unlisted: 2/3
    assert _feed(r, "CQ K7IUM", t=30, f=7030.0) == ["K7IUM"]                     # 3 reads


def test_3_buffer_is_256_characters() -> None:
    r = _rule()
    _feed(r, "CQ N5RG", w=1)
    _feed(r, "E " * 140, t=10, w=2)                                             # pushes N5RG out
    assert _feed(r, "CQ N5RG", t=20, w=3) == [] and _why(r, "N5RG") == 3


def test_4_best_reading() -> None:
    r = _rule()
    assert _feed(r, "CQ N5RZ N5RZ N5RZ CQ N5RG N5RG") == ["N5RZ"]
    assert _why(r, "N5RG") == 4


def test_5_keyword() -> None:
    r = _rule()
    assert _feed(r, "K1ABC K1ABC 5NN") == [] and _why(r, "K1ABC") == 5


def test_6_call_with_keyword() -> None:
    r = _rule()
    assert _feed(r, "TEST 5NN TU K1ABC K1ABC") == [] and _why(r, "K1ABC") == 7
    assert keyword_calls(tokens("TU K1ABC TEST")) == [(1, "TEST", False)]


def test_6_event_word_between_keyword_and_call() -> None:
    assert keyword_calls(tokens("CQ CQ POTA DE WA3N")) == [(4, "CQ", False)]
    assert keyword_calls(tokens("CQ CWT W4LOO")) == [(2, "CQ", False)]


def test_5_run_together_text() -> None:
    r = _rule()
    assert _feed(r, "CQCQDE K1ABC K1ABC") == ["K1ABC"]


def test_7_own_keyword() -> None:
    r = _rule()
    assert _feed(r, "K1ABC TEST DL1XYZ DL1XYZ DL1XYZ") == [] and _why(r, "DL1XYZ") == 8


def test_7_two_runners_on_one_frequency() -> None:
    r = _rule()
    assert _feed(r, "CQ K1ABC K1ABC", w=1) == ["K1ABC"]
    assert _feed(r, "CQ DL1XYZ DL1XYZ", t=20, w=2) == [] and _why(r, "DL1XYZ") == 4   # a tie
    assert _feed(r, "CQ DL1XYZ", t=40, w=3) == ["DL1XYZ"]


def test_9_stronger_copy_elsewhere() -> None:
    r = _rule()
    _feed(r, "CQ K1ABC K1ABC", t=0, f=14025.0, snr=25.0)
    assert _feed(r, "CQ K1ABC K1ABC", t=10, f=14073.0, snr=5.0) == [] and _why(r, "K1ABC") == 9


def test_10_respot() -> None:
    r = _rule()
    assert _feed(r, "CQ K1ABC K1ABC", t=0, w=1) == ["K1ABC"]
    assert _feed(r, "CQ K1ABC K1ABC", t=300, w=2) == [] and _why(r, "K1ABC") == 10
    assert _feed(r, "CQ K1ABC K1ABC", t=700, w=3) == ["K1ABC"]


def test_11_beacon() -> None:
    r = _rule()
    assert _feed(r, "4U1UN 4U1UN", f=14100.0) == ["4U1UN"]                 # no keyword needed


def test_3_call_validation_level_steps_the_reads() -> None:
    for level, need in (("permissive", 1), ("normal", 2), ("aggressive", 3)):
        r = _rule(level=level)
        assert _feed(r, "CQ" + " K1ABC" * (need - 1)) == []
        assert _feed(r, "CQ" + " K1ABC" * need, t=1.0) == ["K1ABC"]
    r = _rule(level="aggressive", listed=lambda c: False)
    assert _feed(r, "CQ K1ABC K1ABC K1ABC") == [] and _why(r, "K1ABC") == 3
    assert r.trace[-1][4] == "3 of 4 reads (active pattern, aggressive, not listed)"


def test_3_unknown_level_is_refused() -> None:
    import pytest
    with pytest.raises(ValueError, match="call validation level"):
        _rule(level="off")


def test_11_known_beacon_spots_on_one_read() -> None:
    r = _rule()
    assert _feed(r, "KH6RS T", f=21150.0) == ["KH6RS"]                     # once a slot
    assert _feed(r, "4U1UN T E ZL6B", f=14100.0) == ["4U1UN", "ZL6B"]     # beacons are not rivals
    assert _feed(r, "K6RS/B", f=28250.0) == [] and _why(r, "K6RS/B") == 3  # /B keeps gate 3
    assert _feed(r, "KH6RS", f=7025.0) == []                               # off a beacon frequency


def test_11_garbled_beacon_spots_the_beacon() -> None:
    r = _rule()
    assert _feed(r, "UH6RS T", f=21150.0) == ["KH6RS"]                     # the beacon, no garble
    assert _feed(r, "L6B G", f=14100.0) == ["ZL6B"]                        # a missing letter
    assert _feed(r, "OA2B", f=14100.5) == []                               # OH2B or OA4B: neither
    assert _feed(r, "UH6RS T", f=7025.0) == []                             # off a beacon frequency
    r = _rule(listed=lambda c: c == "OH2BH")
    assert _feed(r, "OH2BH", f=14100.0) == [] and _why(r, "OH2BH") == 3    # known: no garble


def test_5_keywords_only() -> None:
    r = _rule()
    assert _feed(r, "SS N6RO N6RO") == [] and _why(r, "N6RO") == 5
    assert keyword_calls(tokens("NA K1ABC")) == []


def test_6_qualifier_is_the_events_cq() -> None:
    r = _rule(qualifiers=["SS"])
    assert _feed(r, "SS N6RO N6RO") == ["N6RO"]
    assert _feed(_rule(qualifiers=["SS"]), "CQ SS N6RO N6RO", f=7030.0) == ["N6RO"]


def test_7_called_station_before_de() -> None:
    assert keyword_calls(tokens("CQ S52Y DE N8EM")) == [(3, "CQ", False)]


def test_7_caller_after_de_needs_a_keyword() -> None:
    assert keyword_calls(tokens("K1ABC DE W2XYZ")) == []


def test_7_tu_only_before_test() -> None:
    assert keyword_calls(tokens("TU K1ABC UP")) == []


def test_s_buffer_is_continuous() -> None:
    r = _rule()
    assert _feed(r, "TEST DE", w=1) == []
    assert _feed(r, "K1ABC K1ABC", t=30, w=2) == ["K1ABC"]


def test_4_most_read_wins_over_a_glued_tail() -> None:
    r = _rule()
    assert _feed(r, "CQ K1TR CQ K1TR CQ K1TRE") == ["K1TR"]
    assert _why(r, "K1TRE") == 3


def test_4_tie_spots_neither() -> None:
    r = _rule()
    assert _feed(r, "CQ N5AL N5AL CQ W5AL W5AL") == []
    assert _why(r, "N5AL") == 4 and _why(r, "W5AL") == 4


def test_7_read_with_exchange_is_never_tied() -> None:
    assert keyword_calls(tokens("CQ POTA KV0I KV0I TONY 445")) == []
    assert keyword_calls(tokens("CWT N4YDU N4YDU KEITH 2182"), frozenset({"CWT", "CQ"})) == []


def test_7_lookahead_skips_words_that_are_not_calls() -> None:
    assert keyword_calls(tokens("CQ SES WW1USA")) == [(2, "CQ", False)]
    assert keyword_calls(tokens("CQ CQ E E HFT ON6FT")) == [(5, "CQ", False)]
    assert keyword_calls(tokens("CQ BK W1AW")) == []                     # a sign-off ends the CQ
    assert keyword_calls(tokens("CQ K W1AW")) == [(2, "CQ", False)]      # K is no sign-off
    assert keyword_calls(tokens("CQ BT W1AW")) == [(2, "CQ", False)]     # BT continues


def test_9_strongest_same_signal_within_1_khz() -> None:
    r = _rule()
    _feed(r, "CQ K1ABC K1ABC", t=0, f=14025.0, snr=25.0)
    assert _feed(r, "CQ K1ABC K1ABC", t=10, f=14025.8, snr=5.0, w=9) == []
    assert _why(r, "K1ABC") == 10                                # same signal: a re-spot


def test_1_shape_accepts_digit_two_letter_prefix() -> None:
    assert keyword_calls(tokens("CQ 3DA0XYZ")) == [(1, "CQ", False)]


def test_s_buffer_ends_with_its_bin() -> None:
    r = _rule()
    _feed(r, "CQ K1ABC", w=1)
    r.close_bin(round(14025.0 * 10))
    assert _feed(r, "CQ K1ABC", t=30, w=2) == [] and _why(r, "K1ABC") == 3


def test_5_up_is_no_keyword() -> None:
    assert keyword_calls(tokens("TU UP LA9GX 5NN A LA9GX LA9GX 5NN")) == []


def test_9_a_copy_on_another_band_does_not_block() -> None:
    r = _rule()                   # CQWW: multi-ops CQ on two bands at once (hotairfred#173)
    _feed(r, "CQ K3LR K3LR", t=0, f=14025.0, snr=20.0)
    assert _feed(r, "CQ K3LR K3LR", t=20, f=21025.0, snr=18.0) == ["K3LR"]


def test_9_both_bands_of_one_pass_spot() -> None:
    r = _rule()                   # WebRX 11-14 13:46Z, OK/OM DX: OM3GI on 15 and 10 m, confirmed
    for f, snr in ((21012.3, 20.0), (28013.8, 18.0)):
        r.feed(r.window_id(round(f * 10), 1, 0.0), f, "CQ TEST OM3GI OM3GI", 0.0, snr)
    assert sorted(r.end_pass()) == [("OM3GI", 21012.3), ("OM3GI", 28013.8)]


def test_9_images_fed_before_the_real_copy_in_one_pass() -> None:
    r = _rule()
    for f, snr in ((7036.0, 17.0), (7061.5, 10.0), (7052.0, 88.0)):
        r.feed(r.window_id(round(f * 10), 1, 0.0), f, "CQ CQ DE WX7V WX7V WX7V K", 0.0, snr)
    assert [(c, f) for c, f in r.end_pass()] == [("WX7V", 7052.0)]


def test_9_images_within_6_db_of_each_other_spot_none() -> None:
    r = _rule()                               # WebRX 11-14 00:21:45Z, LakeDog on 7061
    copies = ((21004.1, 12.3), (21004.3, 12.4), (21000.1, 15.1))   # the 15 m copies
    for f, snr in copies:
        r.feed(r.window_id(round(f * 10), 1, 0.0), f, "CQ CQ DE WX7V WX7V WX7V K", 0.0, snr)
    assert r.end_pass() == []


def test_9_ranks_by_the_reported_snr() -> None:
    r = _rule()                   # WebRX 11-14 05:26:20Z, LakeDog on 7060
    for f, snr, rep in ((28060.0, 26.2, 35.9), (28025.2, 26.5, 22.7)):   # the 10 m copies
        win = r.window_id(round(f * 10), 1, 0.0)
        r.feed(win, f, "CQ CQ DE WX7V WX7V WX7V K", 0.0, snr, rep)
    assert r.end_pass() == [("WX7V", 28060.0)]


def test_2_bad_calls_file(tmp_path) -> None:
    from spot_rule2 import read_bad_calls
    (tmp_path / "BadCalls.txt").write_text("wx7v\n\nWX7U\n")
    r = _rule(banned=read_bad_calls(tmp_path / "BadCalls.txt"))
    assert _feed(r, "CQ WX7U WX7U") == [] and _why(r, "WX7U") == 2


def test_2_not_in_scp() -> None:
    scp = {"K1ABC", "NP4Z", "FR/G3TXF"}
    r = _rule(scp=scp.__contains__)
    assert _feed(r, "CQ K1ABC K1ABC") == ["K1ABC"]
    assert _feed(r, "CQ K1ABD K1ABD", f=7030.0) == [] and _why(r, "K1ABD") == 2
    assert r.trace[-1][4] == "not in SCP"
    assert _feed(r, "CQ HK3/NP4Z HK3/NP4Z", f=21030.0) == ["HK3/NP4Z"]        # its base call
    assert _feed(r, "CQ FR/G3TXF FR/G3TXF", f=3530.0) == ["FR/G3TXF"]         # listed portable
    assert _feed(r, "VE8AT T", f=14100.0) == ["VE8AT"]                        # a beacon need not be
    assert _feed(_rule(), "CQ K1ABD K1ABD", f=7030.0) == ["K1ABD"]            # off: no check


def test_2_a_known_call_needs_no_scp_entry() -> None:
    r = _rule(scp={"K1ABC"}.__contains__, listed=lambda c: c in {"KF0KFH"})
    assert _feed(r, "CQ KF0KFH KF0KFH KF0KFH") == ["KF0KFH"]                  # new ham, on the RBN list
    assert _feed(r, "CQ E2AD E2AD E2AD", f=7030.0) == [] and _why(r, "E2AD") == 2
    assert r.trace[-1][4] == "not in SCP or the known calls"


def test_11_notched_freqs_beside_the_config_else_the_checkouts(tmp_path) -> None:
    from pathlib import Path

    from spot_rule2 import read_notched, rule_file
    cfg, code = tmp_path / "config", tmp_path / "code"
    cfg.mkdir()
    assert rule_file(cfg, "NotchedFreqs.txt", code) == code / "NotchedFreqs.txt"
    assert rule_file(cfg, "BadCalls.txt", code) == cfg / "BadCalls.txt"  # a node's own: never shipped
    (cfg / "NotchedFreqs.txt").write_text("7074\n")
    assert rule_file(cfg, "NotchedFreqs.txt", code) == cfg / "NotchedFreqs.txt"
    shipped = read_notched(rule_file(tmp_path / "none", "NotchedFreqs.txt", Path(__file__).parent.parent))
    assert (14074.0, 14077.0) in shipped and len(shipped) == 9  # the FT8 sub-bands, 160 to 10 m


def test_11_notched_freqs_file(tmp_path) -> None:
    from spot_rule2 import read_notched
    (tmp_path / "NotchedFreqs.txt").write_text("7074\n14079.5-14081\n14090 14092\nnote\n")
    notched = read_notched(tmp_path / "NotchedFreqs.txt")
    assert notched == [(7074.0, 7074.0), (14079.5, 14081.0), (14090.0, 14092.0)]
    r = _rule(notched=notched)
    assert _feed(r, "CQ K1ABC K1ABC", f=14080.0) == [] and _why(r, "K1ABC") == 11
    assert _feed(r, "CQ K1ABC K1ABC", f=14025.0) == ["K1ABC"]


def test_4_a_split_call_reads_as_the_longer_call() -> None:
    r = _rule()                   # CWT 10-08 7023.9: K1VUT read whole and split by a gap
    assert _feed(r, "CQ CWT K1VUT TEST K1V UT TU K1V UT CQ CWT K1VUT", f=7023.9) == ["K1VUT"]


def test_4_a_cut_off_copy_loses_to_the_whole_call() -> None:
    r = _rule()                   # CWT 10-08 7042.0
    assert _feed(r, "CQ CWT N5TJ CQ CWT N5T T CQ CWT N5TJ CWT N5T M N5TJ", f=7042.0) == ["N5TJ"]
    assert _why(r, "N5T") == 4


def test_4_noise_letters_glued_on_are_no_longer_call() -> None:
    assert _feed(_rule(), "CQ K1TR CQ K1TR CQ K1TRE") == ["K1TR"]


def test_4_a_sign_off_after_the_call_is_no_split() -> None:
    r = _rule()                   # net 11-01 14038.1
    assert _feed(r, "CQ POTA DE KE8UEX KE8UEX K CQ POTA DE KE8UEX KE8UEXK", f=14038.1) == ["KE8UEX"]


def test_4_a_portable_form_is_the_same_station() -> None:
    r = _rule()                   # WebRX 11-14 14034.1: W1AW, then W1AW/7 read once
    assert _feed(r, "CQ CQ DE W1AW W1AW W1AW/7 K", f=14034.1) == ["W1AW"]


def test_4_a_call_with_its_start_cut_off_loses() -> None:
    r = _rule()                   # WX7V-2 11-14 14028.0: C6X of NC6X
    assert _feed(r, "CQ NC6X NC6X K CQ C6X C6X C6X", f=14028.0) == ["NC6X"]
    assert _why(r, "C6X") == 4


def test_4_a_glued_noise_letter_in_front_makes_no_longer_call() -> None:
    r = _rule()                   # WebRX 11-14 14055.0: SW0YB read 5x beside W0YB
    assert _feed(r, "CQ DE W0YB W0YB SW0YB K CQ DE W0YB SW0YB K", f=14055.0) == ["W0YB"]


def test_4_a_portable_form_is_no_rival() -> None:
    r = _rule()                   # Codex audit: W1AW read as often as W1AW/7
    assert "W1AW" in _feed(r, "CQ DE W1AW W1AW W1AW/7 W1AW/7 K", f=14034.1)


def test_trace_and_last_spots_are_bounded() -> None:
    import spot_rule2
    r = _rule()
    assert r.trace.maxlen == spot_rule2.TRACE_KEPT
    assert _feed(r, "CQ K1ABC K1ABC", t=0, w=1) == ["K1ABC"]
    _feed(r, "CQ DL1XYZ DL1XYZ", t=700, f=7030.0, w=2)
    assert all(c != "K1ABC" for c, _ in r._last_spot)


def test_window_lines_only_with_itila2_dump_windows(monkeypatch, caplog) -> None:
    import sparkgap
    st = {'snr': 12.0, 'pending': [], 'bin_seq': 7}
    with caplog.at_level("INFO", logger=sparkgap.log.name):
        sparkgap._emit_window(st, 14030.0, "CQ K1ABC", 25, 1)
        monkeypatch.setattr(sparkgap, "_DUMP_WINDOWS", True)
        sparkgap._emit_window(st, 14030.0, "CQ K1ABC", 25, 2)
    assert [r.getMessage() for r in caplog.records if "ITILA window" in r.getMessage()] == \
        ["ITILA window 2 bin 7 14030.0 kHz snr 12.0 snr500 None"]
    assert len(st['pending']) == 2


def test_a_spot_keeps_its_reason_and_the_latest_decision_is_kept_per_call() -> None:
    """cdub89/SparkGap#51 R10: SparkGap Web shows why a call spotted, or the gate that stopped it."""
    r = _rule()
    assert _feed(r, "CQ K1ABC K1ABC", f=14025.0) == ["K1ABC"]
    assert r.spot_why[("K1ABC", 14025.0)] == "Spotted CQ"
    assert r.latest("K1ABC", 14025.4) == (0, "Spotted CQ, 2 reads")
    _feed(r, "CQ K1ABC K1ABC", t=300, f=14025.0)                # gate 10: spotted 5 minutes ago
    assert r.latest("K1ABC", 14025.0) == (10, "spotted in the last 10 min")
    assert r.latest("K1ABC", 14027.0) is None                   # 2 kHz away: another signal
    assert r.latest("W1AW", 14025.0) is None


def test_two_spots_of_one_call_in_a_pass_keep_their_own_reasons() -> None:
    r = _rule()
    r.feed(r.window_id(1, 1, 0.0), 7025.0, "CQ K1ABC K1ABC", 0.0)
    r.feed(r.window_id(2, 1, 0.0), 14025.0, "CQ CQ K1ABC K1ABC K1ABC", 0.0)
    assert sorted(r.end_pass()) == [("K1ABC", 7025.0), ("K1ABC", 14025.0)]
    assert r.spot_why[("K1ABC", 7025.0)] == "Spotted CQ"
    assert r.spot_why[("K1ABC", 14025.0)] == "Spotted CQ"


def test_said_names_the_word_that_passed_or_the_group_that_failed() -> None:
    """SparkGap Web's words (cdub89/SparkGap#51 R10); the trace keeps the gate and its detail."""
    r = _rule(qualifiers=["POTA"])
    _feed(r, "CQ K1ABC K1ABC")
    _feed(r, "POTA N6RO N6RO", f=7030.0)
    _feed(r, "KH6RS T", f=21150.0)
    assert [r.spot_why[k] for k in (("K1ABC", 14025.0), ("N6RO", 7030.0), ("KH6RS", 21150.0))] == [
        "Spotted CQ", "Spotted POTA", "Spotted beacon"]
    _feed(r, "CQ KX9QQ", f=7040.0)
    assert said(*r.latest("KX9QQ", 7040.0)) == "Not copied clearly enough"
    assert said(2, "banned call") == "On the bad calls list"
    assert said(2, "not in SCP") == said(2, "not in SCP or the known calls") == "Not in SCP"
    assert [said(g, "") for g in (1, 3, 4, 5, 7, 8, 9, 10, 11)] == [
        "Not a valid call"] + ["Not copied clearly enough"] * 2 + ["Not heard calling CQ"] * 3 + [
        "Already spotted"] * 2 + ["Outside the spotted range"]


def test_portable_form_split_at_the_slash_goes_out_whole() -> None:
    # VE2PID /W1: the decoder put a word gap at the slash; read so in two windows, it spots as VE2PID/W1
    r = _rule()
    assert _feed(r, "CQ CQ DE VE2PID /W1 K", t=0.0, w=0) == []                  # 1 read of 2
    assert _feed(r, "CQ CQ DE VE2PID /W1 K", t=30.0, w=1) == ["VE2PID/W1"]
    assert r.spot_why == {("VE2PID/W1", 14025.0): "Spotted CQ"}          # under the call that went out


def test_one_window_of_a_portable_form_is_not_enough() -> None:
    r = _rule()
    assert _feed(r, "CQ CQ DE VE2PID VE2PID /W1 VE2PID K", t=0.0, w=0) == ["VE2PID"]


def test_portable_form_and_base_call_are_one_spot() -> None:
    r = _rule()
    _feed(r, "CQ CQ DE VE2PID /W1 K", t=0.0, w=0)
    assert _feed(r, "CQ CQ DE VE2PID /W1 K", t=30.0, w=1) == ["VE2PID/W1"]
    assert _feed(r, "CQ CQ DE VE2PID /W1 K", t=60.0, w=2) == []                 # gate 10: spotted


def test_a_portable_call_read_whole_then_split_is_not_re_spotted_early() -> None:
    # WX7V-1, 12-02: KE4TWI/B read whole at 02:10:30Z, then as KE4TWI /B; it spotted again 6 minutes later
    r = _rule()
    assert _feed(r, "CQ DE KE4TWI/B KE4TWI/B EM66", t=0.0, w=0, f=28204.9) == ["KE4TWI/B"]
    assert _feed(r, "CQ DE KE4TWI /B EM66 KE4TWI /B", t=330.0, w=1, f=28204.9) == []     # gate 10: spotted
    assert _feed(r, "CQ DE KE4TWI /B EM66 KE4TWI /B", t=360.0, w=2, f=28204.9) == []
    assert _feed(r, "CQ DE KE4TWI /B EM66 KE4TWI /B", t=700.0, w=3, f=28204.9) == ["KE4TWI/B"]


def test_a_base_call_spotted_then_read_with_its_portable_form_is_not_re_spotted_early() -> None:
    # WX7V-1, 12-02: N1KON spotted at 16:00:16Z, then N1KON /B read in two windows: not N1KON/B 9 minutes later
    r = _rule()
    assert _feed(r, "CQ DE N1KON N1KON", t=0.0, w=0, f=28272.9) == ["N1KON"]
    assert _feed(r, "CQ DE N1KON /B N1KON /B", t=480.0, w=1, f=28272.9) == []
    assert _feed(r, "CQ DE N1KON /B N1KON /B", t=540.0, w=2, f=28272.9) == []          # gate 10: spotted as N1KON


def test_two_portable_forms_in_as_many_windows_go_by_reads() -> None:
    # the base call KW5CW with KW5CW/PAR and KW5CW/P each in both windows: the form read more often goes out
    r = _rule()
    _feed(r, "CQ CQ DE KW5CW KW5CW/P KW5CW/PAR KW5CW/PAR K", t=0.0, w=0)
    assert _feed(r, "CQ CQ DE KW5CW KW5CW/P KW5CW/PAR K", t=30.0, w=1) == ["KW5CW/PAR"]


def test_two_portable_forms_tied_go_by_the_first_read_in_every_run() -> None:
    # a full tie went by set order, which PYTHONHASHSEED changes (KW5CW/P or KW5CW/PAR on 11-20)
    import os, subprocess, sys
    code = ("from tests.test_spot_rule2 import _rule, _feed\n"
            "r = _rule()\n"
            "_feed(r, 'CQ CQ DE KW5CW KW5CW/P KW5CW/PAR K', t=0.0, w=0)\n"
            "print(_feed(r, 'CQ CQ DE KW5CW KW5CW/P KW5CW/PAR K', t=30.0, w=1))")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    outs = {subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True,
                           env={**os.environ, "PYTHONHASHSEED": str(seed)}, check=True).stdout.strip()
            for seed in range(8)}
    assert outs == {"['KW5CW/P']"}


def test_a_report_after_a_stray_slash_is_no_portable_form() -> None:
    r = _rule()
    _feed(r, "CQ DE K1ABC / 5NN K1ABC", t=0.0, w=0)
    assert _feed(r, "CQ DE K1ABC / 73 K1ABC K", t=30.0, w=1) == ["K1ABC"]


def test_a_lead_dit_bust_is_never_the_best_reading() -> None:
    # 3X4U read whole more often than MX4U (its 3 ...-- lost two dits): gate 4's best reading holds MX4U
    r = _rule()
    _feed(r, "CQ 3X4U 3X4U UP TU 3X4U UP", t=0.0, w=0)
    _feed(r, "TU I MX4U UP CQ 3X4U UP", t=30.0, w=1)
    _feed(r, "CQ MX4U UP CQ 3X4U 3X4U UP", t=60.0, w=2)
    assert "MX4U" not in [c for _, _, c, g, _ in r.trace if g == 0]


def test_12_a_beacon_skips_gate_4() -> None:
    """The fading dashes between NCDXF beacons decode as noise words; one read of one tied a beacon
    at gate 4 (VE8AT and I6BT on WX7V-1, 11-17). Any beacon sends its grid as often as its call, which
    tied it too (cdub89/SparkGap#57 BL4: WB2VVV/B and FN41CR on WX7V-1, 11-21)."""
    r = _rule()
    assert _feed(r, "VE8AT I6BT", f=14100.0) == ["VE8AT"]
    r = _rule(beacons={"W1DLO": 28221.0})
    assert _feed(r, "W1DLO FN32", f=28221.6) == ["W1DLO"]
    assert _feed(r, "DE WB2VVV/B FN41CR WB2VVV/B FN41CR", f=28263.4) == ["WB2VVV/B"]
    assert _feed(r, "CQ K1ABC FN41CR K1ABC FN41CR", f=28030.0) == [] and _why(r, "K1ABC") == 4   # not a beacon


def test_5_qrz_is_no_keyword() -> None:
    r = _rule()                     # cdub89/SparkGap#56 EK6: QRZ asks who is calling, no CQ
    assert _feed(r, "QRZ QRZ DE W0GXQ W0GXQ K") == [] and _why(r, "W0GXQ") == 5
    assert _feed(r, "QRZ W8OP W8OP", f=14056.6) == [] and _why(r, "W8OP") == 5


def test_s_a_window_keeps_its_lower_cost_copy() -> None:
    # cdub89/SparkGap#56 EK5: the two filter paths of one window; the cleaner copy is judged
    r = _rule()
    win = r.window_id(140250, 0, 0.0)
    r.feed(win, 14025.0, "CQ W3MA W3MA", 0.0, cost=4.71)       # a caller where the runner was lost
    r.feed(win, 14025.0, "CQ AB5SE AB5SE", 0.0, cost=0.45)     # the other path read the runner
    assert [c for c, _ in r.end_pass()] == ["AB5SE"]
    win = r.window_id(70300, 1, 1.0)
    r.feed(win, 7030.0, "CQ K1ABC K1ABC", 1.0, cost=0.2)
    r.feed(win, 7030.0, "CQ K1ABD K1ABD", 1.0, cost=9.0)       # costlier: never read
    assert [c for c, _ in r.end_pass()] == ["K1ABC"] and "K1ABD" not in {c for _, _, c, _, _ in r.trace}


def test_s_without_a_cost_both_copies_are_judged_as_before() -> None:
    r = _rule()
    win = r.window_id(140250, 0, 0.0)
    r.feed(win, 14025.0, "CQ W3MA W3MA", 0.0, cost=0.1)
    r.feed(win, 14025.0, "CQ AB5SE AB5SE", 0.0)                # no cost: the latest text stays
    assert sorted(c for c, _ in r.end_pass()) == ["AB5SE", "W3MA"]
    assert r.buffer(win) == ["CQ", "AB5SE", "AB5SE"]


def test_s_a_cleaner_copy_finds_the_older_text_the_noisy_one_pushed_out() -> None:
    # a long noisy first copy must not cost the buffer the windows its cleaner copy still needs
    r = _rule()
    _feed(r, "CQ CQ DE N5RG", w=1)
    win = r.window_id(round(14025.0 * 10), 2, 30.0)
    r.feed(win, 14025.0, "E I " * 130, 30.0, cost=26.4)          # noise: pushes window 1 out
    r.feed(win, 14025.0, "DE N5RG K", 30.0, cost=0.4)            # the clean copy of window 2
    assert [c for c, _ in r.end_pass()] == ["N5RG"]


def test_s_the_spot_carries_the_kept_copy_s_speed() -> None:
    # cdub89/SparkGap#56 EK5: a costlier later copy is set aside, and so are its WPM and SNR
    import sparkgap
    tracker = sparkgap.SpotTracker(set(), set())
    rule = GateSpotRule(lambda c: "active")
    tracker.__dict__["spot_rule"] = rule

    def copy(text: str, wpm: int, cost: float) -> sparkgap.SpotIntent:
        return sparkgap.SpotIntent(call="", freq_khz=14025.0, snr_db=12.0, wpm=wpm, is_runner=True,
                                   window_id=1, bin_id=7, bin_seq=7, window_text=text, cost=cost)

    tracker.process_intent(copy("CQ K1ABC K1ABC K", 20, 0.2))
    tracker.process_intent(copy("CQ K1ABC E K1AB", 38, 9.5))
    assert [(s["call"], s["wpm"]) for s in tracker.flush_pass()] == [("K1ABC", 20)]


def test_a_station_working_cq80bh_is_no_cq() -> None:
    # CQ80BH is a Portuguese call (CQ and a digit), not CQ run into 80BH
    r = _rule()
    assert _feed(r, "? TU CQ80BH N5TJ 5NN R", t=0.0, w=0) == []
    assert _feed(r, "TU CQ80BH N5TJ 5NN", t=30.0, w=1) == []
    assert _feed(r, "CQ CQ80BH CQ80BH K", t=60.0, w=2) == ["CQ80BH"]


def test_rival_reads_counts_the_reads_one_character_off_a_rival() -> None:
    from collections import Counter
    n = Counter({"WS7I": 4, "KH6LC": 1, "KH6LW": 1, "MH6LC": 1, "CH6LC": 1, "AS7I": 1})
    assert rival_reads(n, "WS7I", "KH6LC") == 4      # KH6LC and its three garbles
    assert rival_reads(n, "KH6LC", "WS7I") == 5      # judging KH6LC: WS7I and AS7I, its garble
    bust = Counter({"N2KAF": 1, "N2KMF": 3})
    assert rival_reads(bust, "N2KMF", "N2KAF") == 1  # a bust never borrows the call it busts


WS7I_OVER_KH6LC = ["CQ TEST KH6LC 5NN", "KH6LW 5NN 3 TU", "MH6LC TU", "WS7I WS7I", "KH6LG CH6LC 5NN",
                   "WS7I 5NN 31 N T CQ TEST TH WS7I"]   # 21026.5, CQWW 2026-11-29 18:36Z, KH6LC read garbled


def test_a_strong_caller_over_a_runner_read_garbled_is_no_cq_with_fuzzy_rival() -> None:
    for fuzzy, spotted in ((False, ["WS7I"]), (True, [])):
        r = _rule(fuzzy_rival=fuzzy)
        out = [c for i, w in enumerate(WS7I_OVER_KH6LC) for c in _feed(r, w, t=30.0 * i, w=i)]
        assert out == spotted
    assert _why(r, "WS7I") == 4


def test_fuzzy_rival_acts_only_where_test_is_sent() -> None:
    # the same buffer with CQ for TEST, as on a normal day: gate 4 as without the option, WS7I spots
    plain = [w.replace("CQ TEST", "CQ CQ") for w in WS7I_OVER_KH6LC]
    r = _rule(fuzzy_rival=True)
    assert [c for i, w in enumerate(plain) for c in _feed(r, w, t=30.0 * i, w=i)] == ["WS7I"]


def test_fuzzy_rival_still_spots_a_runner_read_cleanly() -> None:
    r = _rule(fuzzy_rival=True)
    out = []
    for i, w in enumerate(["CQ TEST K3LR K3LR", "N2WQ 5NN 5", "TU K3LR TEST", "N2WQ N2WQ", "CQ TEST K3LR"]):
        out += _feed(r, w, t=30.0 * i, w=i)
    assert out == ["K3LR"]


def _feed_w(rule: GateSpotRule, text: str, word_snr, t: float = 0.0, f: float = 14025.0, w: int = 0) -> list[str]:
    win = rule.window_id(round(f * 10), w, t)
    rule.feed(win, f, text, t, None, word_snr=word_snr)
    return [c for c, _ in rule.end_pass()]


def test_level_gaps_pairs_each_call_with_the_cq_before_it() -> None:
    from spot_rule2 import level_gaps
    assert level_gaps("CQ TEST K1ABC K1ABC", [30, 29, 31, 12]) == {"K1ABC": [(1.0, 31), (17.0, 12)]}
    assert level_gaps("CQ TEST UW1U", [15, 8, 20]) == {"UW1U": [(5.0, 20)]}      # the nearest: TEST read low
    assert level_gaps("CQ SS DE N7KFL", [-1, 2, 5, 7]) == {"N7KFL": [(2.0, 7)]}  # fading in: DE beside the call
    assert level_gaps("QRZ DE K1ABC", [30, 30, 10]) == {}                  # no CQ or TEST: nothing
    assert level_gaps("CQ K1ABC", [30, None]) == {}
    assert level_gaps("CQ K1ABC", [30]) == {}                 # a count that does not match: nothing
    assert level_gaps("K1ABC CQ", [10, 30]) == {}             # the CQ must come before the call


def test_7_a_caller_on_the_runners_cq_at_another_level_is_not_tied() -> None:
    # CQWW 2026: the runner's CQ TEST at 30 dB, a caller zero-beat on him at 14 dB, read as one text
    r = _rule()
    assert _feed_w(r, "CQ TEST K1ABC K1ABC", [30, 30, 14, 15]) == [] and _why(r, "K1ABC") == 7


def test_7_a_runner_at_one_level_stays_tied() -> None:
    r = _rule()
    assert _feed_w(r, "CQ TEST K1ABC K1ABC", [30, 30, 27, 28]) == ["K1ABC"]


def test_7_one_reading_at_one_level_keeps_the_tie() -> None:
    r = _rule()
    _feed_w(r, "CQ TEST K1ABC", [30, 30, 14], t=0.0, w=0)
    assert _feed_w(r, "CQ TEST K1ABC", [20, 20, 19], t=30.0, w=1) == ["K1ABC"]


def test_7_no_word_levels_or_off_ties_as_before() -> None:
    assert _feed_w(_rule(), "CQ TEST K1ABC K1ABC", None) == ["K1ABC"]
    assert _feed_w(_rule(apart_db=None), "CQ TEST K1ABC K1ABC", [30, 30, 14, 15]) == ["K1ABC"]


def test_fuller_copy_is_a_corrected_or_longer_reading_never_a_shorter_one() -> None:
    assert fuller_copy("NR4D", "NR4M") and fuller_copy("K3LH", "K3LR")      # one letter different
    assert fuller_copy("YV4AB", "YV4ABR") and fuller_copy("K1V", "K1VUT")   # cut off a longer call
    assert fuller_copy("N4M", "NR4M")                                        # a letter missing inside
    assert not fuller_copy("VU2REC", "VU2RE")      # a call never loses to its own cut-off reads
    assert not fuller_copy("VU2REC", "VU2RECE")    # nor to a noise letter added
    assert not fuller_copy("K3LR", "W1AW")


def test_a_busted_copy_read_in_one_bin_is_held_when_the_station_was_read_more() -> None:
    # CQWW 2026-11-29 21:29Z, 7072: bins on 7072.1 and 7072.2, K1SX read 20 times, K1SK spotted from one bin
    windows = [(7072.2, "CQ TEST K1SX K1SX"), (7072.2, "TEST K1SX"), (7072.2, "CQ K1SX TEST"),
               (7072.1, "CQ TEST K1SK K1SK"), (7072.1, "CQ TEST K1SK")]
    for busted, spotted in ((False, ["K1SX", "K1SK"]), (True, ["K1SX"])):
        r = _rule(busted_copy=busted, morse_near=False)     # the busted-copy check alone (morse_near holds K1SK too)
        assert [c for i, (f, w) in enumerate(windows) for c in _feed(r, w, t=30.0 * i, f=f, w=i)] == spotted
    assert _why(r, "K1SK") == 4


def test_a_runner_is_not_held_by_his_own_cut_off_reads() -> None:
    r = _rule(busted_copy=True)
    out = [c for i, w in enumerate(["CQ TEST VU2RE VU2RE", "CQ TEST VU2RE", "CQ TEST VU2REC VU2REC",
                                    "TEST VU2REC", "CQ TEST VU2REC"])
           for c in _feed(r, w, t=30.0 * i, f=21048.2, w=i)]
    assert "VU2REC" in out


def test_reads_older_than_five_minutes_do_not_count() -> None:
    windows = [(7072.2, "CQ TEST K1SX K1SX"), (7072.2, "TEST K1SX"), (7072.2, "CQ K1SX TEST")]
    r = _rule(busted_copy=True)
    for i, (f, w) in enumerate(windows):
        _feed(r, w, t=30.0 * i, f=f, w=i)
    later = [c for i, w in enumerate(["CQ TEST K1SK K1SK", "CQ TEST K1SK"])
             for c in _feed(r, w, t=900.0 + 30.0 * i, f=7072.1, w=10 + i)]
    assert later == ["K1SK"]


def test_a_call_glued_to_its_cq_counts_as_read() -> None:
    # cdub89 on #214: BW2DON read once, then CQDEW2DON in four windows; W2DON spots, never "a busted copy"
    r = _rule(busted_copy=True)
    out = _feed(r, "BW2DON", t=0.0, f=14068.2, w=0)
    for i in range(1, 5):
        out += _feed(r, "CQ CQ CQDEW2DON CQDEW2DON", t=30.0 * i, f=14068.0, w=i)
    assert "W2DON" in out


def test_a_fuller_copy_read_in_two_windows_holds_nothing() -> None:
    windows = [(7072.2, "CQ TEST K1SX K1SX"), (7072.2, "TEST K1SX"),
               (7072.1, "CQ TEST K1SK K1SK")]
    r = _rule(busted_copy=True, morse_near=False)     # the busted-copy check alone: morse_near holds K1SK at 2 against 1
    assert "K1SK" in [c for i, (f, w) in enumerate(windows) for c in _feed(r, w, t=30.0 * i, f=f, w=i)]


def test_a_frequency_no_longer_fed_keeps_no_old_reads(monkeypatch) -> None:
    import spot_rule2
    monkeypatch.setattr(spot_rule2, "BUSTED_SWEEP", 5)
    r = _rule(busted_copy=True)
    _feed(r, "CQ TEST K1SX", t=0.0, f=7072.2, w=0)
    for i in range(1, 6):
        _feed(r, "CQ TEST N4ZZ", t=1000.0 + i, f=14020.0, w=i)
    assert round(7072.2 * 10) not in r._heard


def test_a_beacon_read_with_its_b_apart_is_not_held() -> None:
    # cdub89 on #214: KI6MTV /B is a /B beacon (gate 12); a garble one letter off, read in more windows,
    # holds nothing
    ws = ["KI6MTJ KI6MTJ", "KI6MTJ", "KI6MTJ", "BIBLE? DE KI6MTV /B", "BIBLE? DE KI6MTV /B KI6MTV /B"]
    r = _rule(busted_copy=True)
    assert [c for i, w in enumerate(ws) for c in _feed(r, w, t=30.0 * i, f=28263.0, w=i)] == ["KI6MTV/B"]


def _feed_many(r: GateSpotRule, texts, f: float, t0: float = 0.0, step: float = 30.0, w0: int = 0,
               bin_id: int | None = None) -> list[str]:
    """Windows of one bin (default: the frequency's); a second station on the frequency has a bin of its own."""
    out = []
    for i, x in enumerate(texts):
        t = t0 + step * i
        win = r.window_id(round(f * 10) if bin_id is None else bin_id, w0 + i, t)
        r.feed(win, f, x, t, None)
        out += [c for c, _ in r.end_pass()]
    return out


IB9T_RUN = ["CQ IB9T IB9T TEST", "RU3DX 5NN 15 TU IB9T TEST", "CQ IB9T IB9T TEST", "K1ZZ 5NN 15 TU IB9T TEST",
            "CQ IB9T IB9T TEST"]


def test_13_a_caller_on_a_runners_frequency_is_held() -> None:
    # CQWW 11-28 7032.5: AA9D read beside IB9T's CQ TEST while IB9T runs the frequency
    r = _rule()
    _feed_many(r, IB9T_RUN, f=7032.5)
    out = _feed_many(r, ["CQ IB9T TEST AA9D AA9D", "TEST AA9D AA9D"], f=7032.5, t0=150.0, w0=10, bin_id=1)
    assert "AA9D" not in out and _why(r, "AA9D") == 13


def test_13_the_runner_himself_is_spotted() -> None:
    r = _rule()
    assert "IB9T" in _feed_many(r, IB9T_RUN, f=7032.5)


def test_13_a_new_runner_gets_the_frequency_once_the_old_one_has_gone_quiet() -> None:
    # CQWW 11-28 21060.2: OM8A ran until 15:27:42, DL7AU CQ'd there at 15:30
    run = ["CQ OM8A TEST", "K1AJ 5NN 5 TU OM8A TEST"] * 4        # 16 signs over 140 s
    for quiet, held in ((60.0, True), (110.0, False)):
        r = _rule()
        _feed_many(r, run, f=21060.2, step=20.0)
        out = _feed_many(r, ["CQ TEST DL7AU DL7AU"], f=21060.2, t0=140.0 + quiet, w0=10, bin_id=1)
        assert ("DL7AU" not in out) == held, quiet          # held while OM8A is active, spotted once he is quiet


def test_13_a_copy_of_the_call_signing_there_is_held() -> None:
    # CQWW 11-28 28041.5: "TU EC4C C4C": C4C is EC4C cut off
    run = ["CQ EC4C EC4C TEST", "K1ZZ 5NN 14 TU EC4C TEST", "CQ EC4C TEST", "W1AW 5NN 14 TU EC4C TEST",
           "CQ EC4C TEST"]
    r = _rule()
    _feed_many(r, run, f=28041.5)
    out = _feed_many(r, ["CQ TEST C4C C4C", "TEST C4C C4C"], f=28041.5, t0=150.0, w0=10, bin_id=1)
    assert "C4C" not in out and _why(r, "C4C") == 13


def test_13_a_call_is_never_a_copy_of_its_own_cut_off_form() -> None:
    # CQWW 11-29: RA0LQ, read cut off as RA0L, is not a copy of RA0L
    from spot_rule2 import near_copy
    assert near_copy("RA0L", "RA0LQ")
    run = ["CQ TEST RA0L RA0L", "K1ZZ 5NN 18 TU RA0L TEST", "CQ TEST RA0L", "CQ TEST RA0LQ RA0LQ",
           "CQ TEST RA0LQ RA0LQ", "TU RA0LQ TEST"]
    r = _rule()
    assert "RA0LQ" in _feed_many(r, run, f=7010.0)


def test_13_off_spots_as_before() -> None:
    r = _rule(freq_owner=False)
    _feed_many(r, IB9T_RUN, f=7032.5)
    assert "AA9D" in _feed_many(r, ["CQ IB9T TEST AA9D AA9D", "TEST AA9D AA9D"], f=7032.5, t0=150.0, w0=10, bin_id=1)


def test_13_a_stations_portable_form_is_no_other_station() -> None:
    # 11-24 7013.1: S57C signing as TK/S57C; S57C read alone is the same station, not a copy of another
    run = ["CQ TK/S57C TEST", "K1ZZ 5NN TU TK/S57C TEST", "CQ TK/S57C TEST", "W1AW 5NN TU TK/S57C TEST"]
    r = _rule()
    _feed_many(r, run, f=7013.1)
    _feed_many(r, ["CQ TEST S57C S57C", "CQ TEST S57C S57C"], f=7013.1, t0=120.0, w0=10, bin_id=1)
    assert not [x for x in r.trace if x[2] == "S57C" and x[3] == 13]


def test_signoffs_counts_qsos_signed_after_a_report() -> None:
    from spot_rule2 import signoffs
    lv = [20] * 10
    assert signoffs("K1AB 5NN 14 TU VO2AC W1XY 5NN 05 TU VO2AC", lv, apart_db=6.0) == {"VO2AC": 2}
    assert signoffs("TU VO2AC TU VO2AC", lv[:4], apart_db=6.0) == {}          # no report before TU: no QSO signed
    assert signoffs("K1AB 5NN 14 TU VO2AC W1XY 5NN 05 TU VO2AC") == {}         # no word levels: none counted
    assert signoffs("5NN 14 TU W1XY", [20, 20, 20, 6], apart_db=6.0) == {}   # the next caller, at his own level
    assert signoffs("5NN 14 TU VO2AC", [20, 20, 20, 19], apart_db=6.0) == {"VO2AC": 1}


def test_7_a_runner_signing_two_qsos_is_tied_without_cq_or_test() -> None:
    # CQWW 2026, 21031.5: VO2AC signs QSO after QSO in a pileup and is never read with CQ or TEST
    texts = ["K1AB 5NN 2 TU VO2AC", "W1XY 5NN 5 TU VO2AC", "N2AA 5NN 5 TU VO2AC"]
    lv = [18, 25, 24, 24, 23]
    r = _rule()
    out = [c for i, t in enumerate(texts) for c in _feed_w(r, t, lv, t=30.0 * i, f=21031.5, w=i)]
    assert "VO2AC" in out
    for r in (_rule(signoff_min=None), _rule()):        # off, or no word levels (cw_decoder: itila)
        out = [c for i, t in enumerate(texts) for c in _feed(r, t, t=30.0 * i, f=21031.5, w=i)]
        assert "VO2AC" not in out and _why(r, "VO2AC") == 5


def test_7_one_signoff_is_not_enough() -> None:
    r = _rule()
    assert "VO2AC" not in _feed(r, "K1AB 5NN 2 TU VO2AC", f=21031.5)


def test_7_a_weak_runner_read_wide_keeps_his_tie() -> None:
    # cdub89 on #215: K1AJ at about 8 dB, his CQ read 11 dB and his call after it 2 dB in one window
    from spot_rule2 import weak_allowance
    assert weak_allowance(2) == 5.0 and weak_allowance(14) == 0.0 and weak_allowance(-4) == 5.0     # capped
    assert _feed_w(_rule(), "CQ CWT K1AJ K1AJ", [11, 11, 2, 3]) == ["K1AJ"]


def test_7_a_strong_caller_is_still_untied() -> None:
    assert _feed_w(_rule(), "CQ TEST K1ABC K1ABC", [30, 30, 14, 15]) == []      # 16 dB apart, no allowance


def test_7_a_weak_caller_beside_a_much_stronger_runner_is_still_untied() -> None:
    # cdub89 on #217: with no cap a call read at -4 dB got 8 dB extra, and kept a tie 14 dB from the CQ
    assert _feed_w(_rule(), "CQ TEST K1ABC K1ABC", [10, 10, -4, -3]) == []
    assert _feed_w(_rule(), "CQ TEST K1ABC K1ABC", [30, 30, 4, 4]) == []


def test_12_a_listed_beacon_far_from_its_frequency_is_held() -> None:
    # 12-02 00-02Z: AG8Y/B (28281.0, 3 miles away) read on 28071.0 while the RX888 overloaded
    text = "DE AG8Y/B EM79 DE AG8Y/B EM79"
    r = _rule(beacons={"AG8Y": 28281.0})
    assert _feed(r, text, f=28071.0) == [] and _why(r, "AG8Y/B") == 12
    assert _feed(_rule(beacons={"AG8Y": 28281.0}), text, f=28281.0) == ["AG8Y/B"]
    assert _feed(_rule(beacons={"AG8Y": 28281.0}), text, f=28283.5) == ["AG8Y/B"]   # within 5 kHz: drift, our ppm
    # not listed: as before; the owner on the air under his own call is no beacon
    assert _feed(_rule(beacons={"W1DLO": 28221.0}), text, f=28071.0) == ["AG8Y/B"]
    assert _feed(_rule(beacons={"AG8Y": 28281.0}), "CQ CQ DE AG8Y AG8Y K", f=28071.0) == ["AG8Y"]


def test_12_beacon_homes_hold_only_and_give_no_beacon_treatment() -> None:
    # a call the archives placed as a beacon is held away from home as a /B, and is an ordinary call otherwise
    r = _rule(beacon_homes={"AG8Y": (28281.0,)})
    assert _feed(r, "DE AG8Y/B EM79 DE AG8Y/B EM79", f=28071.0) == [] and _why(r, "AG8Y/B") == 12
    assert not _rule(beacon_homes={"K2YY": (28030.0,)}).known_beacon("K2YY", 28030.0)


def _w8r(r: GateSpotRule) -> list[str]:
    # 12-03 7064.0: a window whose other copy reads W8RNB whole and whose kept copy cuts it off (the whole
    # reads 5 minutes before have left the buffer)
    r.feed(r.window_id(70640, 1, 30.0), 7064.0, "CQ POTA DE W8RNB K", 30.0, None)
    r.feed(r.window_id(70640, 1, 30.0), 7064.0, "CQ POTA DE W8R W8R W8R K CQ POTA DE W8R W8R K", 30.0, None)
    return [c for c, _ in r.end_pass()]


def test_clip_windows_holds_a_call_read_cut_off_only_where_read_whole() -> None:
    off, on = _rule(clip_windows=False), _rule()
    assert "W8R" in _w8r(off)
    _w8r(on)
    assert _why(on, "W8R") == 4


def test_clip_known_joins_a_split_call_to_the_known_call() -> None:
    # 12-03 14053.0: "CQ POTA DE N2V GA" in every window, N2VGA never read whole; other skimmers spotted N2VGA
    listed = {"N2VGA"}.__contains__
    text = "CQ POTA DE N2V GA CQ POTA DE N2V GA CQ POTA DE N2V GA"
    off, on = _rule(listed=listed, clip_known=False), _rule(listed=listed)
    _feed(off, text, f=14053.0)
    _feed(on, text, f=14053.0)
    assert [rq for _, _, c, rq, _ in off.trace if c == "N2V"][-1] != 4
    assert _why(on, "N2V") == 4
    # a call that is known is never joined to a longer one (K1AB GA where K1AB is known)
    both = _rule(listed={"K1AB", "K1ABGA"}.__contains__)
    _feed(both, "CQ DE K1AB GA CQ DE K1AB GA CQ DE K1AB GA", f=14053.0)
    assert [rq for _, _, c, rq, _ in both.trace if c == "K1AB"][-1] != 4


def test_clip_busts_holds_a_call_cut_off_from_one_rbn_knows_better() -> None:
    # 12-03 14008.4: EA1E spotted; EA1EYL (62 skimmers) decoded there minutes before
    strength = {"EA1EYL": 62, "EA1E": 3}.get
    def run(r: GateSpotRule) -> list[str]:
        _feed(r, "CQ CQ DE EA1EYL EA1EYL PSE K", t=0.0, f=14008.4, w=0)
        # a bin of its own, whose buffer never held EA1EYL (the station's later windows)
        return _feed_many(r, ["CQ CQ DE EA1E EA1E EA1E K"], f=14008.4, t0=400.0, w0=1, bin_id=1)
    assert "EA1E" in run(_rule(clip_windows=False))
    r = _rule(clip_windows=False, clip_strength=lambda c: strength(c) or 0)
    assert "EA1E" not in run(r) and _why(r, "EA1E") == 4
    # a call MASTER.SCP vouches for is a station of its own (SP3H beside SP3HRN)
    r = _rule(clip_windows=False, clip_strength=lambda c: strength(c) or 0, clip_keep={"EA1E"}.__contains__)
    assert "EA1E" in run(r)


def test_clip_known_never_joins_a_runners_call_after_cq_or_the_next_words_start() -> None:
    # cdub89 on #224, WX7V-1 CQWW 21083.1: "CQ C4W W" (the W cut at the window's edge), C4WW known, C4W
    # (61 skimmers) held 7 min; "C4W W UY2U", "TU C4W WL F4W": the letters start the next word
    listed = {"C4WW", "C4WWL"}.__contains__
    for text in ("CQ C4W W CQ C4W W CQ C4W W TEST", "CQ TEST C4W W W6YA CQ TEST C4W W W6YA C4W"):
        r = _rule(listed=listed, clip_windows=False)
        _feed(r, text, f=21083.1)
        assert [rq for _, _, c, rq, _ in r.trace if c == "C4W"][-1] != 4, text


def test_13_holds_are_logged_at_info(caplog) -> None:
    # gate 13 is new: each hold is logged at INFO, so what it holds live can be watched
    import spot_rule2
    run = ["CQ EC4C EC4C TEST", "K1ZZ 5NN 14 TU EC4C TEST", "CQ EC4C TEST", "W1AW 5NN 14 TU EC4C TEST",
           "CQ EC4C TEST"]
    r = _rule()
    _feed_many(r, run, f=28041.5)
    with caplog.at_level("INFO", logger=spot_rule2.log.name):
        _feed_many(r, ["CQ TEST C4C C4C", "TEST C4C C4C"], f=28041.5, t0=150.0, w0=10, bin_id=1)
    assert any("C4C" in m and "gate 13" in m for m in (x.getMessage() for x in caplog.records if x.levelname == "INFO"))


def test_morse_neighbours_are_one_element_or_gap_apart() -> None:
    from spot_rule2 import morse_near, morse_neighbours
    assert "K1ABI" in morse_neighbours("K1ABS")          # S read as I: a dit lost
    assert morse_near("D2OY", "TI2OY")                    # D read as T I: a gap too many
    assert morse_near("NU1A", "RU1A")                     # R read as N: a dit lost
    assert morse_near("AC5AN", "AC5P")                    # A N read as P: a gap lost
    assert not morse_near("K1ABC", "K1ABC")
    assert not morse_near("K1ABC", "W9XYZ")


def test_4_morse_near_holds_the_reading_read_less() -> None:
    """spot_rule_morse_near (on by default): TI2OY read in 3 windows, D2OY (T I read as D) in 1 on the same
    frequency: only TI2OY spots (CQ WW CW 2026, 21040 kHz: RBN TI2OY 212 spots that hour, D2OY 6)."""
    r = _rule()
    out = []
    for i, w in enumerate(["CQ TEST TI2OY TI2OY", "CQ TEST TI2OY", "CQ TEST D2OY D2OY", "CQ TEST TI2OY TI2OY"]):
        out += _feed(r, w, t=30.0 * i, w=i)
    assert "TI2OY" in out and "D2OY" not in out
    assert _why(r, "D2OY") == 4


def test_4_morse_near_off_or_another_frequency_as_before() -> None:
    r = _rule(morse_near=False, busted_copy=False, freq_owner=False)
    out = []
    windows = [(7072.2, "CQ TEST K1SX K1SX"), (7072.2, "TEST K1SX"), (7072.2, "CQ K1SX TEST"),
               (7072.1, "CQ TEST K1SK K1SK"), (7072.1, "CQ TEST K1SK")]
    out = [c for i, (f, w) in enumerate(windows) for c in _feed(r, w, t=30.0 * i, f=f, w=i)]
    assert "K1SK" in out                                   # off (and gate 4's other check and gate 13 off): the bust spots
    r = _rule(busted_copy=False, freq_owner=False)
    out = [c for i, (f, w) in enumerate(windows) for c in _feed(r, w, t=30.0 * i, f=f, w=i)]
    assert out == ["K1SX"] and _why(r, "K1SK") == 4         # on: held as K1SX's bust (X read as K, a dit lost)
    r = _rule()
    out = _feed(r, "CQ TEST TI2OY TI2OY", t=0.0, w=0, f=21040.0) + _feed(r, "CQ TEST D2OY D2OY", t=30.0, w=1, f=21046.0)
    assert "D2OY" in out                                   # 6 kHz away: another station


def _feed_bin(rule: GateSpotRule, bin_id: int, key: int, text: str, t: float, f: float) -> list[str]:
    win = rule.window_id(bin_id, key, t)
    rule.feed(win, f, text, t)
    return [c for c, _ in rule.end_pass()]


def test_a_portable_form_read_before_its_bin_closed_still_counts() -> None:
    # WF8Z-1 12-15 14056.7: KD0QV /7 read at 23:00:42 and 23:01:12, the bin closed in a pause and a new one
    # opened at 23:02:13, which read "KD0QV /7 KD0QV /7" in one window: it went out as KD0QV (others: KD0QV/7)
    r = _rule()
    assert _feed_bin(r, 1, 0, "SKCC KD0QV /7 SKCC", 0.0, 14056.7) == []
    assert _feed_bin(r, 1, 1, "KD0QV/7 SKCC AR K", 30.0, 14056.7) == []
    r.close_bin(1)
    assert _feed_bin(r, 2, 0, "CQ CQ DE KD0QV /7 KD0QV /7 K", 150.0, 14056.7) == ["KD0QV/7"]


def test_a_portable_form_read_elsewhere_or_long_ago_does_not_count() -> None:
    import spot_rule2
    r = _rule()
    _feed_bin(r, 1, 0, "SKCC KD0QV /7 SKCC", 0.0, 14056.4)                       # 0.3 kHz away: another signal
    r.close_bin(1)
    assert _feed_bin(r, 2, 0, "CQ CQ DE KD0QV KD0QV /7 K", 30.0, 14056.7) == ["KD0QV"]
    r = _rule()
    _feed_bin(r, 1, 0, "SKCC KD0QV /7 SKCC", 0.0, 14056.7)
    r.close_bin(1)
    t = spot_rule2.FORM_S + 31.0                                                   # too long ago
    assert _feed_bin(r, 2, 0, "CQ CQ DE KD0QV KD0QV /7 K", t, 14056.7) == ["KD0QV"]


def test_gate_1_holds_a_us_call_with_four_letters_after_its_digit():
    # live 12-17: WB2FUVK (WB2FUV and his K run on); RBN 12-16 from other nodes: KI1GCWT, KL7HFST, KZ5ZQNI.
    # Other countries' long calls (GB2XMAS) and short US calls (K6O) are calls.
    from spot_rule2 import GateSpotRule
    for call, out in (("WB2FUVK", False), ("KL7HFST", False), ("WB2FUVK/M", False),
                      ("WB2FUV", True), ("GB2XMAS", True), ("K6O", True), ("A71ABCD", True)):
        r = GateSpotRule(lambda c: "active", listed=lambda c: True)
        spotted = []
        for k, t in enumerate((0.0, 30.0)):
            r.feed(r.window_id(1, k, t), 14025.0, f"CQ CQ DE {call} {call} K", t)
            spotted += [c for c, _ in r.end_pass()]
        assert bool(spotted) == out, (call, spotted, list(r.trace)[-1:])
