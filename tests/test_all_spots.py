"""aggregator-cq-only-off: the telnet feed also carries calls heard (gates 5 to 8 skipped), tagged
DE, and they never reach RBN or change a CQ spot; SETT says CQ in CQ only mode
(cdub89/SparkGap#64)."""

import asyncio
import socket
import threading

import pytest

import pskr_feeder
import sparkgap
from rbn_feeder import fetch_bands_from_skimmer, parse_spot, uploadable
from spot_rule2 import GateSpotRule
from telnet_server import SpotTelnetServer

CQ = "CQ CQ DE K1ABC K1ABC K"
HEARD = "R TU DE K1ABC K1ABC 5NN"


def _rule(**kw) -> GateSpotRule:
    return GateSpotRule(lambda c: "active", all_spots=True, **kw)


def _pass(r: GateSpotRule, text: str, t: float = 0.0, f: float = 14_025.0,
          snr: float | None = None) -> tuple[list[str], list[str]]:
    """(spotted, heard) of one decoded window."""
    r.feed(r.window_id(round(f * 10), int(t), t), f, text, t, snr)
    return [c for c, _ in r.end_pass()], [c for c, _, _ in r.end_heard()]


def test_a_call_without_cq_is_heard_not_spotted() -> None:
    assert _pass(_rule(), HEARD) == ([], ["K1ABC"])
    assert _pass(_rule(), CQ) == (["K1ABC"], [])


def test_a_keyword_of_another_call_is_heard_not_spotted() -> None:
    # gate 8: the keyword follows W2AA; gate 7: the CQ is W2AA's
    assert _pass(_rule(), "W2AA TEST K1ABC K1ABC K1ABC")[0] == []
    assert _pass(_rule(), "CQ W2AA TU 5NN ES 73 K1ABC K1ABC K1ABC") == ([], ["K1ABC"])


def test_off_nothing_is_heard() -> None:
    assert _pass(GateSpotRule(lambda c: "active"), HEARD) == ([], [])


@pytest.mark.parametrize(("kw", "text"), [
    ({"banned": ["K1ABC"]}, HEARD),                         # gate 2
    ({}, "R TU DE K1ABC 5NN"),                              # gate 3: one read
    ({}, "R K1ABC K1ABC W2AA W2AA"),                        # gate 4: a tie
    ({"notched": [(14_020.0, 14_030.0)]}, HEARD),           # gate 11
])
def test_every_other_gate_still_applies(kw: dict, text: str) -> None:
    assert "K1ABC" not in _pass(_rule(**kw), text)[1]


def test_a_stronger_copy_elsewhere_is_gate_9() -> None:
    r = _rule()
    assert _pass(r, HEARD, f=14_025.0, snr=30.0)[1] == ["K1ABC"]
    assert _pass(r, HEARD, t=5, f=14_040.0, snr=10.0)[1] == []


def test_heard_once_in_ten_minutes_and_never_holds_back_a_cq() -> None:
    r = _rule()
    assert _pass(r, HEARD) == ([], ["K1ABC"])
    assert _pass(r, HEARD, t=30) == ([], [])
    assert _pass(r, CQ, t=60) == (["K1ABC"], [])            # heard a minute ago, still spotted
    assert _pass(r, "E " * 140 + HEARD, t=90) == ([], [])   # spotted: not heard again
    assert _pass(r, "E " * 140 + HEARD, t=700) == ([], ["K1ABC"])


def _tracker(all_spots: bool) -> sparkgap.SpotTracker:
    tracker = sparkgap.SpotTracker(set(), set())
    tracker.__dict__["spot_rule"] = GateSpotRule(lambda c: "active", all_spots=all_spots)
    return tracker


def _intent(text: str, f: float = 14_025.0) -> sparkgap.SpotIntent:
    return sparkgap.SpotIntent(call="", freq_khz=f, snr_db=12.0, wpm=20, is_runner=True,
                               window_id=1, bin_id=int(f), bin_seq=int(f), window_text=text,
                               cost=0.2)


@pytest.mark.parametrize(
    ("mode", "on"),
    [(None, False), ("off", False), ("dry", False), ("live", False), ("loud", False),
     ("aggregator-cq-only-on", False), ("aggregator-cq-only-off", True)])
def test_calls_heard_never_come_where_the_feeder_uploads(mode: str | None, on: bool) -> None:
    cfg = {"spot_rule_gates": True, "rbn_upload": mode, "telnet_all_spots": True,
           "spot_feeder_mode": "aggregator-telnet"}              # the keys it replaced do nothing
    assert sparkgap._make_spot_rule(cfg, _tracker(False)).all_spots is on


def test_the_tracker_keeps_heard_calls_out_of_the_spots() -> None:
    for on in (False, True):
        t = _tracker(on)
        t.process_intent(_intent(CQ))
        t.process_intent(_intent("R TU DE W2AA W2AA 5NN", 14_030.0))
        assert [s["call"] for s in t.flush_pass()] == ["K1ABC"]
        assert [h["call"] for h in t.flush_heard()] == (["W2AA"] if on else [])
        assert t.flush_heard() == []


def _serve(cq_only: bool, talk) -> object:
    """talk(port, server) in a thread against a live telnet server."""
    async def run() -> object:
        server = SpotTelnetServer(host="127.0.0.1", port=0, callsign="N0CALL-1", skimmer_suffix="",
                                  cq_only=cq_only)
        server.bands = [(13_990.0, 14_086.0), (7_000.0, 7_096.0)]
        await server.start()
        assert server._server is not None
        port = server._server.sockets[0].getsockname()[1]
        out = await asyncio.to_thread(talk, port, server)
        await server.stop()
        return out

    return asyncio.run(run())


def test_a_heard_line_is_tagged_de_and_refused_by_both_feeders() -> None:
    def talk(port: int, server: SpotTelnetServer) -> str:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            f = s.makefile("rb")
            while not f.readline().startswith(b"Please"):
                pass
            s.sendall(b"N0TEST\r\n")
            while b"CwSkimmer" not in f.readline():
                pass
            while not server.client_count:
                threading.Event().wait(0.01)
            server.broadcast_spot(14_025.0, "K1ABC", snr=12, wpm=20, comment="DE")
            return f.readline().decode()

    line = str(_serve(False, talk))
    spot = parse_spot(line)
    assert spot is not None and spot["cq_flag"] == "DE" and not uploadable(spot)
    feeder = pskr_feeder.PSKReporterFeeder.__new__(pskr_feeder.PSKReporterFeeder)
    assert feeder.on_telnet_line(line) is None


@pytest.mark.parametrize("cq_only", [False, True])
def test_the_feeder_finds_its_bands_with_and_without_cq_in_sett(cq_only: bool) -> None:
    bands = _serve(cq_only,
                   lambda port, _: fetch_bands_from_skimmer("127.0.0.1", port, "N0CALL"))
    assert bands == [(13_990.0, 14_086.0), (7_000.0, 7_096.0)]


@pytest.mark.parametrize("mode", [None, "off", "dry", "live", "aggregator-cq-only-on"])
def test_sett_says_cq_where_the_feed_is_only_cq_spots(mode: str | None) -> None:
    cq = {"rbn_upload": mode, "spot_rule_gates": True, "enable_ft8": False, "enable_rtty": False}
    assert sparkgap._telnet_cq_only(cq)
    for other in ({"spot_rule_gates": False}, {"enable_ft8": True}, {"enable_rtty": True},
                  {"rbn_upload": "aggregator-cq-only-off"}):
        # an Aggregator's port has no FT8 (cdub89/SparkGap#72): it stays CQ only there
        ft8_elsewhere = other == {"enable_ft8": True} and mode == "aggregator-cq-only-on"
        assert sparkgap._telnet_cq_only(cq | other) == ft8_elsewhere


@pytest.mark.parametrize(("mode", "aggregator"), [
    (None, False), ("off", False), ("dry", False), ("live", False),
    ("aggregator-cq-only-on", True), ("aggregator-cq-only-off", True)])
def test_ft8_stays_off_an_aggregator_s_port(mode: str | None, aggregator: bool) -> None:
    """FT8 and FT4 reach an Aggregator by WSJT-X UDP: its telnet port gets none, the local port keeps them."""
    cfg = {"rbn_upload": mode, "spot_rule_gates": True, "enable_ft8": True, "enable_rtty": False}
    assert sparkgap._aggregator_feed(cfg) is aggregator
    assert not sparkgap._telnet_cq_only(cfg, local=True)       # the local port has FT8 lines


def test_sett_of_a_local_port_with_its_own_rule_never_says_cq() -> None:
    cq = {"spot_rule_gates": True, "enable_ft8": False, "enable_rtty": False}
    assert sparkgap._telnet_cq_only(cq, local=True)
    own = cq | {"local_spot_rule": {"split_up": True}}
    assert sparkgap._telnet_cq_only(own) and not sparkgap._telnet_cq_only(own, local=True)
