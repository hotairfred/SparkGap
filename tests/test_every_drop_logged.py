"""The repo's rule: no rule or filter drops a spot unseen (CONTRIBUTING.md). The holds summary, FT8's call, the
telnet server with no client."""
import logging

import sparkgap
from spot_rule2 import GateSpotRule
from telnet_server import SpotTelnetServer


def test_hold_summary_counts_every_hold_and_names_the_busiest():
    r = GateSpotRule(lambda c: "active", listed=lambda c: False)
    for k in range(3):
        w = r.window_id(1, k, k * 30.0)
        r.feed(w, 14014.1, "M6T", k * 30.0)       # no keyword: held every window
    line = r.hold_summary()
    assert "holds" in line and "M6T(" in line
    assert r.hold_summary() == "no holds"         # counted from zero again


def test_ft8_never_spots_a_grid_square():
    f = sparkgap.ft8_spot_call
    assert f("CQ F5OYA/P JN13") == "F5OYA/P"       # spotted "JN13" before (89 of 358,115 spots on 12-15)
    assert f("KR4HRN EM73") is None
    assert f("CQ <...> FN30") is None
    assert f("CQ DX K1ABC FN42") == "K1ABC"
    assert f("CQ POTA K1ABC/P") == "K1ABC/P"
    assert f("KJ5RJF N7CAR RR73") == "N7CAR"
    assert f("K1ABC <PJ4/W1XY> -10") == "PJ4/W1XY"
    assert f("CQ 3D2AG RG47") == "3D2AG"


def test_telnet_with_no_client_says_so(caplog):
    t = SpotTelnetServer.__new__(SpotTelnetServer)
    t._clients = {}
    with caplog.at_level(logging.INFO, logger="telnet_server"):
        t.broadcast_spot(14014.1, "M6T", 20, 28, "CW", "CQ")
        t.broadcast_spot(14074.5, "K1ABC", -5, 0, "FT8", "CQ K1ABC FN42")
    assert any("M6T 14014.1 not served" in r.getMessage() for r in caplog.records)
    assert t._unserved == 1


def test_the_summary_names_no_call_held_only_for_being_spotted_already():
    from collections import Counter
    r = GateSpotRule(lambda c: "active", listed=lambda c: False)
    r.holds = Counter({(10, "AG8Y"): 31, (3, "W1WBB"): 10})
    line = r.hold_summary()
    assert "g10=31" in line and "W1WBB(10:g3)" in line and "AG8Y(" not in line


def test_the_summary_pass_still_ends_the_pass(monkeypatch):
    # Chris's review of #255: the hold-summary block ended with `continue`, so on the pass that logged it every 10
    # minutes each rule's end_pass() was skipped and that pass's spots went out a pass late
    clock = [1000.0]
    monkeypatch.setattr(sparkgap.time, "monotonic", lambda: clock[0])
    t = sparkgap.SpotTracker(set(), set())

    class Rule:
        def __init__(self):
            self.passes = 0
            self.spot_why, self.spot_snr = {}, {}

        def hold_summary(self):
            return "no holds"

        def end_pass(self):
            self.passes += 1
            return []

        def end_heard(self):
            return []

    t.spot_rule = Rule()
    for step in (0, 300, 601, 900, 1202):              # across two 10-minute summaries
        clock[0] = 1000.0 + step
        t.flush_pass()
    assert t.spot_rule.passes == 5
