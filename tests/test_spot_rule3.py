"""spot_rule3: the Gated Rule on itila3's decodes, a buffer per bin and a log of decodes
(cdub89/SparkGap#86)."""

from __future__ import annotations

from spot_rule2 import BUFFER_CHARS
from spot_rule3 import SETTLE_S, StreamSpotRule, known_odds

WPM = 20
GAP = 8.4 / WPM  # one word gap at 20 WPM (PARIS: 7 dits of 1.2 / WPM s)


def _rule() -> StreamSpotRule:
    return StreamSpotRule(shape=lambda _c: "active", listed=None)


def _send(
    rule: StreamSpotRule,
    words: str,
    now: float,
    khz: float = 7030.0,
    bin_id: int = 1,
    level: float = 20.0,
    step: float = 0.0,
    wpm: int = WPM,
) -> float:
    """Feed words one decode each (now advancing by step); returns the time after the last."""
    t = now
    for w in words.split():
        rule.feed_decode(bin_id, khz, w, now, t, t + 0.3, level, level, wpm, 8.0)
        t += 0.3 + GAP
        now += step
    return now


def _window(rule: StreamSpotRule, bin_id: int = 1) -> int:
    return rule._bufs[bin_id][0]


def test_a_bin_is_one_buffer_of_its_last_characters() -> None:
    rule = _rule()
    _send(rule, " ".join(f"W{i}AW" for i in range(80)), 0.0)
    buf = rule.buffer(_window(rule))
    assert buf[-1] == "W79AW" and sum(len(w) + 1 for w in buf) <= BUFFER_CHARS
    assert "W0AW" not in buf


def test_sign_offs_count_across_the_runner_s_pauses() -> None:
    """A runner with no CQ or TEST: its report and its TU <call> come in two transmissions with the
    caller's reply between them, unheard on this bin. The buffer reads them as one QSO (D4L)."""
    rule = _rule()
    now = 0.0
    for caller in ("LY2DX", "G3NDS", "DL1AB"):
        now = _send(rule, f"D4L {caller} 5NN 14", now, step=1.0) + 4.0  # the caller replies
        now = _send(rule, "TU D4L", now, step=1.0)
    decided = rule.latest("D4L", 7030.0)
    assert decided is not None and decided[0] == 0, decided


def test_only_the_decoded_call_is_read_at_its_own_level() -> None:
    """K1DW calling N4GO stays in N4GO's buffer: each later N4GO decode does not read K1DW again at
    N4GO's level (gate 9 would see a stronger copy of K1DW there)."""
    rule = _rule()
    now = _send(rule, "CQ N4GO", 0.0, khz=7045.7, step=1.0)
    now = _send(rule, "K1DW", now, khz=7045.7, level=3.0, step=1.0)
    _send(rule, "TU N4GO N4GO N4GO", now, khz=7045.7, level=25.0, step=1.0)
    k1dw = [r for r in rule._reads if r[1] == "K1DW"]
    assert [(r[2], r[3]) for r in k1dw] == [(7045.7, 3.0)]


def test_morse_near_counts_decodes_over_its_ten_minutes() -> None:
    """II9P decoded 4 times, then busted as H9P twice 5 minutes later, long after II9P left the
    buffer: H9P is the bust."""
    rule = _rule()
    now = _send(rule, "TEST II9P II9P TEST II9P II9P", 0.0, step=2.0)
    now = _send(rule, " ".join(f"K{i}XYZ" for i in range(40)), now + 300.0, step=1.0)
    assert "II9P" not in rule.buffer(_window(rule))
    _send(rule, "TEST H9P H9P", now, step=1.0)
    decided = rule.latest("H9P", 7030.0)
    assert decided is not None and decided[0] == 4 and "II9P" in decided[1]


def test_a_cut_off_call_decoded_only_in_bins_that_decode_it_whole_is_held() -> None:
    rule = _rule()
    _send(rule, "CQ 6TK1O CQ K1O CQ 6TK1O CQ K1O K1O", 0.0, step=1.0)
    decided = rule.latest("K1O", 7030.0)
    assert decided is not None and decided[0] == 4 and "6TK1O" in decided[1]


def test_busted_copy_counts_decodes() -> None:
    """K1SX decoded three times, K1SK twice nearby: K1SK is the bust."""
    rule = _rule()
    now = _send(rule, "CQ K1SX K1SX K1SX", 0.0, step=1.0)
    _send(rule, "CQ K1SK K1SK", now + 10.0, khz=7030.1, bin_id=2, step=1.0)
    decided = rule.latest("K1SK", 7030.1)
    assert decided is not None and decided[0] == 4 and "K1SX" in decided[1]


def test_a_call_spots_only_after_it_settles() -> None:
    rule = _rule()
    _send(rule, "CQ CQ DE W1AW W1AW", 100.0)
    assert rule.end_pass() == []  # held: another bin's copy may still come
    _send(rule, "K", 100.0 + SETTLE_S + 0.1)
    assert rule.end_pass() == [("W1AW", 7030.0)]


def test_a_portable_form_decoded_twice_goes_out_in_that_form() -> None:
    rule = _rule()
    _send(rule, "CQ DE VE2PID/W1 VE2PID/W1", 50.0)
    _send(rule, "K", 50.0 + SETTLE_S + 0.1)
    assert rule.end_pass() == [("VE2PID/W1", 7030.0)]


def test_the_buffer_ends_with_its_bin_and_its_decodes_stay_logged() -> None:
    rule = _rule()
    _send(rule, "CQ W1AW", 0.0)
    window = _window(rule)
    rule.close_bin(1)
    assert 1 not in rule._bufs and rule.buffer(window) == []
    assert rule._ev_calls[70300][-1][2] == {"W1AW": 1}


def test_a_held_call_settles_with_no_later_decode() -> None:
    rule = _rule()
    _send(rule, "CQ CQ DE W1AW W1AW", 100.0)
    rule.tick(100.0 + SETTLE_S + 0.1)  # flush_pass: the band went quiet
    assert rule.end_pass() == [("W1AW", 7030.0)]


def test_a_spot_takes_its_own_decode_s_speed() -> None:
    rule = _rule()
    _send(rule, "CQ CQ DE W1AW W1AW", 100.0, wpm=18)
    _send(rule, "K", 100.0 + SETTLE_S + 0.1, wpm=40)
    assert rule.end_pass() == [("W1AW", 7030.0)] and rule.spot_wpm == {"W1AW": 18}


def test_a_frequency_no_longer_fed_keeps_no_old_decodes() -> None:
    rule = _rule()
    _send(rule, "CQ W1AW", 0.0)
    _send(rule, "CQ K1ABC", 700.0, khz=7040.0, bin_id=2)
    assert 70300 not in rule._ev_calls and 70400 in rule._ev_calls


def _listed_rule(*known: str) -> StreamSpotRule:
    return StreamSpotRule(shape=lambda _c: "active", listed=lambda c: c in known)


def test_known_odds_weigh_the_split_and_the_prior() -> None:
    assert known_odds(16, 10) > 1.0  # NA8V read as X8V 16 times, as NA8V 10: its busts
    assert known_odds(32, 31) > 1.0  # NE2V read as D2V
    assert known_odds(10, 1) < 1.0  # an unknown call read 10 times beside 1 stray read: its own


def test_a_known_call_is_not_outvoted_by_its_own_merged_reading() -> None:
    """NA8V's fist merges N and A: read X8V 16 times, NA8V 10 (cwt40)."""
    rule = _listed_rule("NA8V")
    now = 0.0
    for _ in range(10):
        now = _send(rule, "CQ X8V NA8V", now, step=5.0)
    now = _send(rule, "CQ X8V CQ X8V CQ X8V", now, step=5.0)
    _send(rule, "CQ X8V CQ X8V CQ X8V", now, step=5.0)
    decided = rule.latest("X8V", 7030.0)
    assert decided is not None and decided[0] == 4 and "NA8V" in decided[1], decided


def test_an_unknown_call_read_far_more_than_a_known_neighbour_stands() -> None:
    rule = _listed_rule("NA8V")
    now = _send(rule, "CQ NA8V", 0.0, step=5.0)
    for _ in range(5):
        now = _send(rule, "CQ X8V X8V", now, step=5.0)
    assert rule._morse_rival("X8V", 7030.0, now) == ""  # 10 reads to 1: its own station
    tie = _listed_rule("NA8V")
    now = _send(tie, "CQ NA8V CQ X8V", 0.0, step=5.0)
    assert tie._morse_rival("X8V", 7030.0, now) == "NA8V"  # 1 read each: the known call's bust
