"""spot_rule_chorus_agree: in the chorus, the other decoder's read of an unlisted call stands for its extra read."""
from spot_rule2 import GateSpotRule


def _pair(linked=True):
    a = GateSpotRule(lambda c: "active", listed=lambda c: False)          # itila2's rule
    b = GateSpotRule(lambda c: "active", listed=lambda c: False)          # DeepCW's rule
    if linked:
        a.peer, b.peer = b, a
    return a, b


def _feed(rule, bin_id, key, text, t, f):
    w = rule.window_id(bin_id, key, t)
    rule.feed(w, f, text, t)
    return [c for c, _ in rule.end_pass()]


def test_two_decoders_reading_an_unlisted_call_make_its_extra_read():
    a, b = _pair()
    assert _feed(b, 1, 0, "CQ DE M0X K", 0.0, 14071.5) == []             # DeepCW: 1 of 3 (not listed)
    assert _feed(a, 1, 0, "CQ CQ DE M0X M0X K", 30.0, 14071.5) == ["M0X"]   # itila2: 2 of 3, plus DeepCW's read


def test_unlinked_rules_still_need_the_extra_read():
    a, b = _pair(linked=False)
    _feed(b, 1, 0, "CQ DE M0X K", 0.0, 14071.5)
    assert _feed(a, 1, 0, "CQ CQ DE M0X M0X K", 30.0, 14071.5) == []


def test_the_other_decoders_read_elsewhere_does_not_count():
    a, b = _pair()
    _feed(b, 1, 0, "CQ DE M0X K", 0.0, 14072.0)                          # 0.5 kHz away
    assert _feed(a, 1, 0, "CQ CQ DE M0X M0X K", 30.0, 14071.5) == []


def test_only_one_read_short_is_made_up():
    a, b = _pair()
    _feed(b, 1, 0, "CQ DE M0X K", 0.0, 14071.5)
    assert _feed(a, 1, 0, "CQ DE M0X K", 30.0, 14071.5) == []           # itila2 1 of 3: two short
