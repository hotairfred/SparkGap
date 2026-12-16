"""spot_rule_scp_known: a MASTER.SCP call read with CQ/TEST in 2 windows needs no extra read for being off the known list."""
from spot_rule2 import GateSpotRule


def _rule(scp, **kw):
    return GateSpotRule(lambda c: "active", listed=lambda c: False, scp_known=(lambda c: c in scp) if scp else None, **kw)


def _feed(rule, bin_id, key, text, t, f):
    w = rule.window_id(bin_id, key, t)
    rule.feed(w, f, text, t)
    return [c for c, _ in rule.end_pass()]


def test_a_contest_call_read_as_a_runner_twice_goes_out():
    # CQWW 11-28 14071.5: M0X (66 skimmers) read 79 times by itila2, never spotted: off the known list, 2 of 3 reads
    r = _rule({"M0X"})
    assert _feed(r, 1, 0, "TEST M0X", 0.0, 14071.5) == []
    assert _feed(r, 1, 1, "TU M0X TEST", 30.0, 14071.5) == ["M0X"]


def test_without_the_option_it_needs_its_extra_read():
    r = _rule(None)
    assert _feed(r, 1, 0, "TEST M0X", 0.0, 14071.5) == []
    assert _feed(r, 1, 1, "TU M0X TEST", 30.0, 14071.5) == []


def test_a_caller_is_not_read_as_a_runner():
    # CQWW 11-28 21029.5: DJ9DZ calling SN5N: once after the runner's TEST, then his call alone
    r = _rule({"DJ9DZ"})
    assert _feed(r, 1, 0, "SN5N 5NN 15 TU SN5N TEST DJ9DZ", 0.0, 21029.5) == []
    assert _feed(r, 1, 1, "DJ9DZ DJ9DZ", 30.0, 21029.5) == []


def test_a_call_not_in_master_scp_still_needs_its_extra_read():
    r = _rule({"OTHER"})
    assert _feed(r, 1, 0, "TEST M0X", 0.0, 14071.5) == []
    assert _feed(r, 1, 1, "TU M0X TEST", 30.0, 14071.5) == []


def test_runner_reads_across_a_reopened_bin_count():
    r = _rule({"M0X"})
    assert _feed(r, 1, 0, "TEST M0X", 0.0, 14071.5) == []
    r.close_bin(1)
    assert _feed(r, 2, 0, "TU M0X TEST M0X", 30.0, 14071.6) == ["M0X"]


def test_tu_call_is_a_runner_sign_but_not_before_de():
    # contest runner after each QSO: TU M6T; a ragchew: TU N7HRK DE KB0HXL (N7HRK is the other station)
    r = _rule({"M6T", "N7HRK"})
    assert _feed(r, 1, 0, "5NN 14 TU M6T", 0.0, 14014.1) == []
    assert _feed(r, 1, 1, "TEST M6T", 30.0, 14014.1) == ["M6T"]     # TU M6T was the first runner read
    r = _rule({"N7HRK"})
    assert _feed(r, 2, 0, "CQ N7HRK", 0.0, 7112.0) == []
    assert _feed(r, 2, 1, "FB TU N7HRK DE KB0HXL", 30.0, 7112.0) == []
