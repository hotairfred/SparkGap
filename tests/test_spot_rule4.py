"""spot_rule4: the ledger's spot rule, tested on the cases the window-era rules were tuned on (their behaviour, not their
code): a runner spots, a caller is held, M6T spots, K9MA answering LY2K is held, K0EJ's old CQs are held, N8C then T is
held, a clip and a glued K are held, a busted copy is held, one spot per 10 minutes, beacons, images."""
from __future__ import annotations

import pytest

from freq_ledger import COMMIT_S, Ledger
from spot_rule4 import Patterns, Rule4, is_call, split_word

PATTERNS = Patterns(["+ @#@@@", "+ @#@@", "+ @@#@@", "+ @@#@@@", "+ @#@", "  @@#@", "+ #@#@@@", "+ @@#@@@@"])


def _rule(led, **kw):
    return Rule4(led, PATTERNS, known=kw.pop("known", lambda c: True), **kw)


def _send(led, rule, words, khz=14025.0, src="i", bin_key=1, start=1000.0, step=1.0, level=20.0):
    """Words as a decoder hands them over, one a step, each on time (its audio just ended)."""
    t = start
    for w in words.split():
        if src == "i":          # the bin's clock runs on from the first word it ever read (t = 1000)
            r = led.add_itila3(("i", bin_key), khz, w, t - 1000.0, t - 1000.0 + 0.6, level, t + COMMIT_S)
        else:
            r = led.add_deepcw(("d", bin_key), khz, w, 8.6, 8.0, level, t + 8.0)
        rule.on_read(r)
        t += step
    return t


def _settle(rule, start, secs=60.0):
    out, t = [], start
    while t <= start + secs:
        out += rule.tick(t)
        t += 1.0
    return out


def _spots(verdicts):
    return [(v.call, v.spot, v.gate) for v in verdicts]


def test_words_and_calls() -> None:
    assert split_word("DEK1ABC") == ["DE", "K1ABC"] and split_word("K4ZWTEST") == ["K4ZW", "TEST"]
    assert split_word("cq,K1ABC") == ["CQ", "K1ABC"]
    assert is_call("M6T") and is_call("DL1QW") and is_call("W1AW/4") and is_call("TK/S57C")
    assert not is_call("W1ABCD") and not is_call("TEST") and not is_call("5NN") and not is_call("KN")


def test_a_runner_read_by_both_decoders_spots() -> None:
    led = Ledger(); rule = _rule(led)
    end = _send(led, rule, "CQ CQ DE K1ABC K1ABC K")
    _send(led, rule, "CQ CQ DE K1ABC K1ABC K", src="d")
    v = [x for x in _settle(rule, end) if x.call == "K1ABC"]
    assert [(x.spot, x.gate) for x in v] == [(True, "")]
    assert v[0].reads == {"i": 2, "d": 2}


def test_one_spot_per_ten_minutes() -> None:
    led = Ledger(); rule = _rule(led)
    end = _send(led, rule, "CQ CQ DE K1ABC K1ABC K")
    _settle(rule, end)
    end = _send(led, rule, "CQ CQ DE K1ABC K1ABC K", start=end + 120)
    assert _spots(x for x in _settle(rule, end) if x.call == "K1ABC") == [("K1ABC", False, "repeat")]


def test_a_caller_after_the_runner_s_cq_is_held() -> None:
    """K9MA answering LY2K (CQ WW CW 2026): CQ TEST LY2K K9MA K9MA. LY2K's CQ is not K9MA's."""
    led = Ledger(); rule = _rule(led)
    end = _send(led, rule, "CQ TEST LY2K K9MA K9MA")
    held = [x for x in _settle(rule, end) if x.call == "K9MA"]
    assert held and not held[0].spot and held[0].gate == "runner" and "LY2K" in held[0].why


def test_a_caller_on_a_run_frequency_is_held_by_its_owner() -> None:
    """K1ABC runs 14025.0 (CQ TEST K1ABC, TU K1ABC TEST, for minutes); W9XYZ reads there with a CQ near it once."""
    led = Ledger(); rule = _rule(led)
    t = 1000.0
    for _ in range(5):
        t = _send(led, rule, "CQ TEST K1ABC TU K1ABC TEST", start=t) + 20
    end = _send(led, rule, "CQ W9XYZ W9XYZ", start=t, bin_key=2)
    held = [x for x in _settle(rule, end) if x.call == "W9XYZ"]
    assert held and held[0].gate == "owner" and "K1ABC runs" in held[0].why


def test_a_contest_call_with_no_known_list_spots() -> None:
    """M6T in CQ WW: short, a rare shape, not on any list: read with TEST often enough, it spots."""
    led = Ledger(); rule = Rule4(led, Patterns(["+ @#@"]))
    end = _send(led, rule, "TEST M6T M6T TEST M6T TEST M6T M6T TEST M6T")
    v = [x for x in _settle(rule, end) if x.call == "M6T"]
    assert v and v[-1].spot, v


def test_an_old_cq_handed_over_late_is_held() -> None:
    """K0EJ (WF8Z-1 2026-12-30 14:00Z): CQs from 9.5 minutes before, handed over in a batch with a new word."""
    led = Ledger(); rule = _rule(led)
    now = 50_400.0
    rule.on_read(led.add_itila3(("i", 1), 7022.7, "G", 867.0, 867.3, 20.0, now))
    for i, w in enumerate("K0EJ CQ CWT K0EJ CQ CWT K0EJ CQ CWT K0EJ".split()):
        rule.on_read(led.add_itila3(("i", 1), 7022.7, w, 263.0 + 3 * i, 263.6 + 3 * i, 20.0, now))
    v = [x for x in _settle(rule, now) if x.call == "K0EJ"]
    assert v and v[0].gate == "fresh"


def test_a_late_last_letter_holds_the_short_call() -> None:
    """N8C, a gap, T (WF8Z-1 2026-12-31 17:11Z): N8CT is heard by 29 RBN skimmers, N8C by none."""
    led = Ledger(); rule = _rule(led, rbn_skimmers=lambda c: {"N8CT": 29}.get(c, 0))
    end = _send(led, rule, "CQ CQ DE N8C T N8C T K", step=1.5)
    v = [x for x in _settle(rule, end) if x.call == "N8C"]
    assert v and v[0].gate == "whole" and "N8CT" in v[0].why


def test_a_clip_of_a_call_the_other_decoder_read_whole_is_held() -> None:
    """KB3NKL read by itila3, B3NKL by DeepCW (2026-12-26)."""
    led = Ledger(); rule = _rule(led, rbn_skimmers=lambda c: {"KB3NKL": 73, "B3NKL": 22}.get(c, 0))
    _send(led, rule, "CQ KB3NKL KB3NKL")
    end = _send(led, rule, "CQ CQ B3NKL B3NKL", src="d", bin_key=7)
    v = [x for x in _settle(rule, end) if x.call == "B3NKL"]
    assert v and v[0].gate == "whole" and "KB3NKL" in v[0].why


def test_a_glued_k_is_held_but_another_letter_is_a_call() -> None:
    """AA5ADK: AA5AD and the over's K. W3KBS beside W3KB: a real station (24 skimmers on 2027-01-01)."""
    rbn = {"AA5AD": 29, "W3KB": 21}.get
    led = Ledger(); rule = _rule(led, rbn_skimmers=lambda c: rbn(c, 0))
    _send(led, rule, "TU AA5AD 5NN AA5AD")
    end = _send(led, rule, "CQ DE AA5ADK AA5ADK", start=1010.0)
    assert [x.gate for x in _settle(rule, end) if x.call == "AA5ADK"] == ["whole"]
    led = Ledger(); rule = _rule(led, rbn_skimmers=lambda c: rbn(c, 0))
    _send(led, rule, "TU W3KB 5NN W3KB")
    end = _send(led, rule, "CQ DE W3KBS W3KBS", start=1010.0)
    assert [x.spot for x in _settle(rule, end) if x.call == "W3KBS"] == [True]


def test_a_busted_copy_of_a_call_read_more_is_held() -> None:
    """K1SX read four times, K1SK (one Morse element off) twice."""
    led = Ledger(); rule = _rule(led)
    _send(led, rule, "CQ K1SX K1SX CQ K1SX K1SX")
    end = _send(led, rule, "CQ K1SK K1SK", start=1010.0, src="d", bin_key=3)
    v = [x for x in _settle(rule, end) if x.call == "K1SK"]
    assert v and v[0].gate == "whole" and "K1SX" in v[0].why


def test_the_bad_calls_list_and_notched_frequencies() -> None:
    led = Ledger(); rule = _rule(led, banned=["K1ABC"], notched=[(14074.0, 14077.0)])
    end = _send(led, rule, "CQ CQ DE K1ABC K1ABC")
    _send(led, rule, "CQ CQ DE W2XYZ W2XYZ", khz=14075.0, bin_key=4)
    got = {x.call: x.gate for x in _settle(rule, end)}
    assert got["K1ABC"] == "listed" and got["W2XYZ"] == "listed"


def test_a_beacon_spots_at_home_without_cq_and_is_held_away() -> None:
    led = Ledger(); rule = _rule(led, beacons={"AG8Y/B": 28281.0})
    end = _send(led, rule, "AG8Y/B EM79 DE AG8Y/B", khz=28281.0)
    _send(led, rule, "AG8Y/B EM79", khz=28071.0, bin_key=5)
    got = {(x.call, round(x.khz)): (x.spot, x.gate) for x in _settle(rule, end)}
    assert got[("AG8Y/B", 28281)] == (True, "") and got[("AG8Y/B", 28071)] == (False, "beacon")


def test_a_stronger_copy_elsewhere_holds_the_image() -> None:
    led = Ledger(); rule = _rule(led)
    _send(led, rule, "CQ CQ DE K1ABC K1ABC", khz=14025.0, level=40.0)
    end = _send(led, rule, "CQ CQ DE K1ABC K1ABC", khz=14040.0, level=12.0, bin_key=6)
    got = {round(x.khz): (x.spot, x.gate) for x in _settle(rule, end) if x.call == "K1ABC"}
    assert got[14040] == (False, "image") and got[14025] == (True, "")


def test_a_call_read_by_one_decoder_needs_its_reads() -> None:
    led = Ledger(); rule = _rule(led, known=lambda c: False)
    end = _send(led, rule, "CQ DE K1ABC")
    v = [x for x in _settle(rule, end) if x.call == "K1ABC"]
    assert v and v[0].gate == "reads"


def test_chorus_itila3_alone_is_held_where_deepcw_read_a_near_call() -> None:
    """itila3 reads YU5M, DeepCW reads YW5M at the same place: the same station, read two ways."""
    led = Ledger(); rule = _rule(led)
    end = _send(led, rule, "CQ DE YU5M YU5M YU5M K")          # a rare shape: 3 reads
    _send(led, rule, "CQ DE YW5M YW5M YW5M K", src="d")
    v = {x.call: x for x in _settle(rule, end)}
    assert v["YU5M"].gate == "chorus" and "YW5M" in v["YU5M"].why


def test_chorus_itila3_alone_is_held_where_deepcw_listened_and_read_nothing_like_it() -> None:
    led = Ledger(); rule = _rule(led)
    end = _send(led, rule, "CQ CQ DE K1ABC K1ABC K")
    _send(led, rule, "E T E I TT E", src="d")
    v = [x for x in _settle(rule, end) if x.call == "K1ABC"]
    assert v and v[0].gate == "chorus" and "nothing like it" in v[0].why


def test_chorus_itila3_alone_spots_where_deepcw_is_not_decoding() -> None:
    led = Ledger(); rule = _rule(led)
    end = _send(led, rule, "CQ CQ DE K1ABC K1ABC K")
    assert [x.spot for x in _settle(rule, end) if x.call == "K1ABC"] == [True]


def test_chorus_deepcw_alone_needs_a_second_voice() -> None:
    led = Ledger(); rule = _rule(led)
    end = _send(led, rule, "CQ CQ DE K1ABC K1ABC K", src="d")
    assert [x.gate for x in _settle(rule, end) if x.call == "K1ABC"] == ["chorus"]
    led = Ledger(); rule = _rule(led)
    end = _send(led, rule, "CQ CQ DE K1ABC K1ABC K", src="d")
    rule.on_second_voice("K1ABC", 14025.0, end)
    assert [x.spot for x in _settle(rule, end) if x.call == "K1ABC"] == [True]


def test_a_call_read_once_by_each_decoder_is_not_read_enough() -> None:
    led = Ledger(); rule = _rule(led)
    end = _send(led, rule, "CQ DE K1ABC")
    _send(led, rule, "CQ DE K1ABC", src="d")
    assert [x.gate for x in _settle(rule, end) if x.call == "K1ABC"] == ["reads"]


def test_not_the_best_reading_of_its_signal() -> None:
    """One bin reads SM5IMO three times and SM5IMQ twice: SM5IMQ is the poorer reading of that signal."""
    led = Ledger(); rule = _rule(led)
    end = _send(led, rule, "CQ SM5IMO SM5IMO CQ SM5IMQ CQ SM5IMO SM5IMQ")
    v = {x.call: x for x in _settle(rule, end)}
    assert v["SM5IMQ"].gate == "whole" and "SM5IMO" in v["SM5IMQ"].why and v["SM5IMO"].spot


def test_a_runner_and_his_caller_are_each_the_best_reading_of_their_own_signal() -> None:
    led = Ledger(); rule = _rule(led)
    t = 1000.0
    for _ in range(3):
        t = _send(led, rule, "CQ TEST K1ABC TU K1ABC TEST", start=t) + 10
    end = _send(led, rule, "CQ W9XYZ W9XYZ W9XYZ", start=t, bin_key=2)      # another bin: its own signal
    v = {x.call: x for x in _settle(rule, end)}
    assert v["K1ABC"].spot and v["W9XYZ"].gate != "whole"
