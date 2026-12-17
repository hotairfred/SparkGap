"""spot_rule_run_owner: a call tied to a CQ only through a mangled word (a garbled copy of the runner's call) is held
as a caller when another call runs the frequency, by either decoder; a runner's own clean tie is never held."""
from spot_rule2 import GateSpotRule, garbled_tie


def test_garbled_ties_are_the_callers_ones():
    for t in ("CQ T WI IPA KT4XN", "CQ W?AWNN1 DE K8PG", "CQ CQ POTA OWK NI8M NI8M", "CQ T LLUIS TT W8EH",
              "CQ 3EAI HB9BJL", "CQ CWT WTIMD KE0M"):
        k = t.split()
        assert garbled_tie(k, len(k) - 1), t
    for t in ("CQ CWT WN4AFP", "CQ CWT CWT C TT DE KA1EFO", "CQ CQ DE N K4ARD", "CQ SKCC DE VK4IM",
              "CQ EEE DE K1ABC", "TEST CWT N2YO"):
        k = t.split()
        assert not garbled_tie(k, len(k) - 1), t


def _pair(on):
    a = GateSpotRule(lambda c: "active", listed=lambda c: True, run_owner=on)
    b = GateSpotRule(lambda c: "active", listed=lambda c: True, run_owner=on)
    if on:
        a.peer, b.peer = b, a
    return a, b


def _feed(rule, bin_id, key, text, t, f):
    rule.feed(rule.window_id(bin_id, key, t), f, text, t)
    return [c for c, _ in rule.end_pass()]


def test_a_caller_behind_a_garbled_runner_is_held_when_the_other_decoder_read_the_runner():
    # 16 Dec, CWT, 7029.7: DeepCW read CQ CWT W4SPR (twice), itila2 garbled W4SPR and tied KT4XN to the CQ
    for on, want in ((False, ["KT4XN"]), (True, [])):
        itila2, deepcw = _pair(on)
        _feed(deepcw, 1, 0, "CQ CWT W4SPR", 0.0, 7029.9)
        _feed(deepcw, 1, 1, "TU CQ CWT W4SPR", 30.0, 7029.9)
        out = _feed(itila2, 2, 2, "CQ T WI IPA KT4XN KT4XN", 60.0, 7029.7)
        out += _feed(itila2, 2, 3, "CQ T WI IPA KT4XN KT4XN", 90.0, 7029.7)
        assert out == want


def test_a_new_runner_after_a_handover_keeps_his_spot():
    # 16 Dec, 7040.7: KW1X ran, then WN4AFP called CQ CWT cleanly on the same frequency
    itila2, deepcw = _pair(True)
    _feed(deepcw, 1, 0, "CQ CWT KW1X", 0.0, 7040.7)
    _feed(deepcw, 1, 1, "CQ CWT KW1X", 30.0, 7040.7)
    assert _feed(itila2, 2, 2, "CQ CWT WN4AFP CWT WN4AFP", 60.0, 7040.7) == ["WN4AFP"]


def test_a_runner_with_one_garbled_tie_and_a_clean_sign_is_never_held():
    # CQ WW 11-28 21098.1: IK2GZU runs (TU IK2GZU TEST); one read was tied through a garbled word (TN OGZU)
    itila2, deepcw = _pair(True)
    _feed(deepcw, 1, 0, "CQ HA3JB", 0.0, 21098.1)
    _feed(deepcw, 1, 1, "CQ HA3JB", 30.0, 21098.1)
    out = _feed(itila2, 2, 2, "TEST CQ TEST TN OGZU IK2GZU 5NN 15 TU IK2GZU TEST", 60.0, 21098.1)
    assert out == ["IK2GZU"]
