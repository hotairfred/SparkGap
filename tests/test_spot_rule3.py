"""spot_rule3: the Gated Rule on itila3's decodes and overs (cdub89/SparkGap#86)."""

from __future__ import annotations

import pytest

from spot_rule3 import SETTLE_S, StreamSpotRule, over_ends

WPM = 20
GAP = 8.4 / WPM          # one word gap at 20 WPM (PARIS: 7 dits of 1.2 / WPM s)


def _rule() -> StreamSpotRule:
    return StreamSpotRule(shape=lambda _c: "active", listed=None)


def _send(rule: StreamSpotRule, words: str, t: float, khz: float = 7030.0, bin_id: int = 1,
          now: float | None = None) -> float:
    """Feed words one decode each, a word gap apart; returns the bin clock after the last."""
    for w in words.split():
        at = t if now is None else now
        rule.feed_decode(bin_id, khz, w, at, t, t + 0.3, 20.0, None, WPM, 8.0)
        t += 0.3 + GAP
    return t


@pytest.mark.parametrize(("words", "gap", "ends"), [
    (["CQ", "W1AW"], 2.5 * GAP, False),        # a hand fist's long gap is still one over
    (["CQ", "W1AW"], 3.5 * GAP, True),         # a turnaround
    (["W1AW", "K"], 2.0 * GAP, True),          # K as its own word: a short pause ends it
    (["W1AWK"], 2.0 * GAP, False),             # glued: not a prosign
    (["K1ABC", "DE", "W1AW"], 2.0 * GAP, True),
    (["5NN", "TU"], 2.0 * GAP, True),
    (["CQ", "+"], 1.0 * GAP, False),           # a word gap after a prosign: still sending
])
def test_an_over_ends_at_a_turnaround_or_a_prosign_and_a_pause(words, gap, ends) -> None:
    assert over_ends(words, 10.0, 10.0 + gap, WPM) is ends


def test_the_word_gap_follows_the_decoded_speed() -> None:
    assert over_ends(["CQ"], 0.0, 1.0, 40)          # 1 s is over 3 word gaps at 40 WPM (0.63 s)
    assert not over_ends(["CQ"], 0.0, 1.0, 12)      # ...not at 12 WPM (2.1 s)


def test_each_decode_of_an_over_replaces_its_earlier_entries() -> None:
    rule = _rule()
    _send(rule, "CQ CQ DE W1AW W1AW", 0.0)
    q = rule._heard[70300]
    assert len(q) == 1 and q[0][2] == {"W1AW"}
    (window,) = rule._counts
    assert rule._counts[window]["W1AW"] == 2


def test_busted_copy_counts_decodes_not_overs() -> None:
    """K1SX decoded three times in one over, K1SK once: K1SK is the bust. Counting windows, one over
    is one."""
    rule = _rule()
    t = _send(rule, "CQ K1SX K1SX K1SX", 0.0)
    _send(rule, "CQ K1SK K1SK", t + 10.0)
    decided = rule.latest("K1SK", 7030.0)
    assert decided is not None and decided[0] == 4 and "K1SX" in decided[1]


def test_a_call_spots_only_after_it_settles() -> None:
    rule = _rule()
    t = _send(rule, "CQ CQ DE W1AW W1AW", 0.0, now=100.0)
    assert rule.end_pass() == []        # held: another bin's copy may still come
    _send(rule, "K", t, now=100.0 + SETTLE_S + 0.1)
    assert rule.end_pass() == [("W1AW", 7030.0)]


def test_a_portable_form_decoded_twice_goes_out_in_that_form() -> None:
    rule = _rule()
    _send(rule, "CQ DE VE2PID/W1 VE2PID/W1", 0.0, now=50.0)
    _send(rule, "K", 3.0, now=50.0 + SETTLE_S + 0.1)
    assert rule.end_pass() == [("VE2PID/W1", 7030.0)]


def test_the_over_ends_with_its_bin() -> None:
    rule = _rule()
    _send(rule, "CQ W1AW", 0.0)
    rule.close_bin(1)
    assert 1 not in rule._overs and rule.buffer(next(iter(rule._counts))) == []
