"""SparkGap._live_change: a band change from the GUI feed without a restart (Flex, one band)."""

import asyncio
import logging
from typing import Any

import numpy as np
import pytest

from sparkgap import SparkGap, _Itila3TapHub

RATE = 96_000


class Radio:
    def __init__(self, events: list[str], fail: bool = False) -> None:
        self.events, self.fail = events, fail

    def retune(self, freq_hz: int) -> None:
        self.events.append(f"retune {freq_hz}")
        if self.fail:
            raise RuntimeError("[Flex] The radio refused 14.038400 MHz")


class Manager:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self._wpm_cache = {100: 25}
        self._pileup_history = {7021.0: {}}
        self._spectrum_tap = None

    def kill_all(self) -> None:
        self.events.append("kill_all")

    def update_signals(self, signals: list[Any], center_khz: float) -> None:
        self.events.append(f"scanner {center_khz:.1f}")


class Telnet:
    bands: list[tuple[float, float]] = []


def _copy(events: list[str], fail: bool = False, **cfg: Any) -> Any:
    sg: Any = SparkGap({"sdr_type": "flex", "sample_rate": RATE, "bands": ["40m"], **cfg})
    name, center = sg._resolve_band("40m", RATE)
    sg._band_meta = [(name, center, 0)]
    sg._band_bufs = {0: {"iq": np.ones((4, 2)), "raw": [[1.0]], "i": [1], "q": [1]}}
    sg.managers = [Manager(events)]
    sg.receiver = Radio(events, fail)
    sg.telnet = Telnet()
    sg._wav_record = None
    return sg


def _change(sg: Any, change: dict[str, Any]) -> tuple[bool, str]:
    out: list[tuple[bool, str]] = []
    asyncio.run(sg._live_change(change, lambda ok, text: out.append((ok, text))))
    return out[0]


def test_the_radio_moves_first_then_the_old_band_is_dropped() -> None:
    events: list[str] = []
    sg = _copy(events)
    _, center = sg._resolve_band("20m", RATE)
    assert _change(sg, {"band": "20m"}) == (True, "retuned to 20m")
    assert events == [f"retune {center}", "kill_all", f"scanner {center / 1000:.1f}"]
    assert sg._band_meta == [("20m", center, 0)] and sg.cfg["bands"] == ["20m"]
    buf = sg._band_bufs[0]
    assert buf["raw"] == [] and len(buf["iq"]) == 0
    mgr = sg.managers[0]
    assert isinstance(mgr, Manager) and not mgr._wpm_cache and not mgr._pileup_history
    lo, hi = sg.telnet.bands[0]
    assert lo < center / 1000 < hi


def test_the_itila3_tap_closes_before_its_scanner_goes() -> None:
    """The LIVE pane's itila3 tap holds the scanner's handle: a band change with it open freed the
    scanner under it, and the next monitor step segfaulted (Dallas-2, 12-22)."""
    events: list[str] = []
    sg = _copy(events)
    sg._monitor = _Itila3TapHub()
    sg._monitor.close = lambda: events.append("tap close")
    _, center = sg._resolve_band("20m", RATE)
    assert _change(sg, {"band": "20m"}) == (True, "retuned to 20m")
    assert events == [f"retune {center}", "tap close", "kill_all", f"scanner {center / 1000:.1f}"]


class Link:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def status(self, **fields: Any) -> None:
        self.sent.append(fields)


def test_the_server_link_hears_the_new_band(monkeypatch: pytest.MonkeyPatch) -> None:
    link = Link()
    monkeypatch.setattr("sparkgap._link", link)
    sg = _copy([])
    assert _change(sg, {"band": "20m"})[0]
    assert [r["band"] for r in link.sent[-1]["receivers"]] == ["20m"]
    assert link.sent[-1]["spots"] == 0


def test_a_refused_retune_changes_nothing() -> None:
    events: list[str] = []
    sg = _copy(events, fail=True)
    ok, text = _change(sg, {"band": "20m"})
    assert not ok and "refused" in text
    assert len(events) == 1 and events[0].startswith("retune")
    assert sg._band_meta[0][0] == "40m" and sg.cfg["bands"] == ["40m"]
    assert len(sg._band_bufs[0]["iq"]) == 4


def test_the_same_band_is_already_done() -> None:
    events: list[str] = []
    assert _change(_copy(events), {"band": "40m"}) == (True, "already on 40m") and not events


@pytest.mark.parametrize(
    "change, cfg, why",
    [
        ({"band": "20m", "x": 1}, {}, "only the band"),
        ({"band": "2m"}, {}, "unknown band"),
        ({"band": []}, {}, "unknown band"),
        ({"band": "20m"}, {"per_band_min_snr": {"20m": 9}}, "per-band settings"),
        ({"band": "20m"}, {"pfb_scanner_bands": ["20m"]}, "per-band settings"),
    ],
)
def test_what_cannot_change_live_is_refused_untouched(
    change: dict[str, Any], cfg: dict[str, Any], why: str
) -> None:
    events: list[str] = []
    ok, text = _change(_copy(events, **cfg), change)
    assert not ok and why in text and not events


def test_two_bands_are_refused() -> None:
    events: list[str] = []
    sg = _copy(events)
    sg._band_meta.append(("20m", 14_038_400, 1))
    assert "more than one band" in _change(sg, {"band": "20m"})[1]
    assert not events


def test_a_recording_goes_on_across_a_band_change(tmp_path: Any) -> None:
    """cdub89/SparkGap#32 R2: the file stays open; its .json notes the retune."""
    import json
    events: list[str] = []
    sg = _copy(events)
    sg._wav_record, sg._wav_base = object(), str(tmp_path / "rec.wav")
    (tmp_path / "rec.json").write_text("{}")
    assert _change(sg, {"band": "20m"}) == (True, "retuned to 20m")
    assert json.loads((tmp_path / "rec.json").read_text())["retunes"][0]["band"] == "20m"


def test_recording_turns_on_and_off_live(tmp_path: Any) -> None:
    """cdub89/SparkGap#32 R1: {"record": <file name>} opens the single-band recording, null closes it."""
    import wave
    sg = _copy([])
    ok, text = _change(sg, {"record": str(tmp_path / "rx_{band}_{ts}.wav")})
    assert ok and text.startswith("recording to rx_7038_") and sg._wav_record
    path = sg._wav_path
    assert _change(sg, {"record": str(tmp_path / "other.wav")})[1].startswith("already recording")
    sg._iq_callback(0, [[0.5, -0.5]] * 4)                                       # I/Q pairs, as the receiver gives them
    assert _change(sg, {"record": None}) == (True, "recording stopped") and sg._wav_record is None
    with wave.open(path) as w:
        assert w.getframerate() == RATE and w.getnframes() > 0
    assert _change(sg, {"record": None}) == (True, "not recording")


def test_live_recording_is_refused_where_it_cannot_record(tmp_path: Any) -> None:
    sg = _copy([])
    sg._use_c_receiver = True
    assert "record_iq_dir" in _change(sg, {"record": str(tmp_path / "x.wav")})[1]
    sg = _copy([])
    sg._band_meta.append(("20m", 14_038_400, 1))
    assert "more than one band" in _change(sg, {"record": str(tmp_path / "x.wav")})[1]
    assert _change(_copy([]), {"record": 5}) == (False, "record must be a file name or null")


def test_a_second_change_while_one_is_under_way_is_busy() -> None:
    sg = _copy([])
    out: list[tuple[bool, str]] = []
    sg._take_control({"band": "20m"}, lambda ok, text: out.append((ok, text)))
    sg._take_control({"band": "17m"}, lambda ok, text: out.append((ok, text)))
    assert len(sg._controls) == 1 and out == [(False, "busy: a change is under way")]


class RxRadio(Radio):
    def set_rx(self, change: dict[str, Any]) -> str:
        self.events.append(f"set_rx {sorted(change.items())}")
        if change.get("rxant") == "ANT9":
            raise ValueError("antenna 'ANT9' is not one this pan offers (ANT1, ANT2)")
        return "receive path rxant=ANT2"


def test_a_receive_path_change_goes_to_the_radio_and_nothing_else() -> None:
    events: list[str] = []
    sg = _copy(events)
    sg.receiver = RxRadio(events)
    assert _change(sg, {"rx": {"rxant": "ANT2"}}) == (True, "receive path rxant=ANT2")
    assert events == ["set_rx [('rxant', 'ANT2')]"]  # same band: no scanner rebuild, no IQ dropped
    assert _change(sg, {"rx": {"rxant": "ANT9"}})[0] is False


def test_a_receiver_without_a_receive_path_says_so() -> None:
    sg = _copy([])
    ok, text = _change(sg, {"rx": {"rxant": "ANT2"}})
    assert not ok and "only a Flex copy" in text


class LostRadio:
    def set_rx(self, rx: dict[str, Any]) -> str:
        raise ConnectionAbortedError(103, "Software caused connection abort")


def test_a_socket_error_on_a_receive_path_change_is_a_refusal() -> None:
    sg = _copy([])
    sg.receiver = LostRadio()
    out: list[tuple[bool, str]] = []
    asyncio.run(sg._live_rx({"rxant": "ANT2"}, lambda ok, text: out.append((ok, text))))
    assert out and out[0][0] is False and "connection abort" in out[0][1]


class TapLib:
    """A scanner library whose tap opens nowhere: the pick is off every band."""
    _it3_tap_bound = True

    def __init__(self) -> None:
        self.opens = 0

    def itila_sc_tap_open(self, h: int, f_hz: Any) -> int:
        self.opens += 1
        return 0


class RestartLib(TapLib):
    """A scanner library whose watched bin is decoding at the first ask."""

    def __init__(self) -> None:
        super().__init__()
        self.restarts = 0

    def itila_sc_tap_open(self, h: int, f_hz: Any) -> int:
        return 1

    def itila_sc_tap_close(self, h: int) -> None:
        pass

    def itila_sc_tap_take(self, *_a: Any) -> int:
        return 0

    def itila_sc_tap_restart(self, h: int) -> int:
        self.restarts += 1
        return 0 if self.restarts == 1 else 1


def test_clear_restarts_the_watched_decoder_once_and_waits_out_a_decode() -> None:
    hub, lib = _Itila3TapHub(), RestartLib()
    hub.request(7025.0)
    hub.step([(lib, 1, 2.0)], 0.0)
    assert lib.restarts == 0  # watching alone restarts nothing
    hub.restart(7025.0)
    for _ in range(4):
        hub.step([(lib, 1, 2.0)], 0.0)
    assert lib.restarts == 2  # busy, then done, then not again


def test_clear_with_no_decoder_open_there_says_so_once(caplog: pytest.LogCaptureFixture) -> None:
    hub, lib = _Itila3TapHub(), RestartLib()
    lib.itila_sc_tap_restart = lambda h: -1  # type: ignore[method-assign]
    caplog.set_level(logging.INFO, logger="sparkgap")
    hub.restart(7025.0)
    for _ in range(3):
        hub.step([(lib, 1, 2.0)], 0.0)
    assert [r.getMessage() for r in caplog.records] == [
        "ITILA decoder not restarted 7025.00 kHz (Clear): none open there"]


def test_a_live_pick_no_scanner_can_open_is_dropped_not_retried() -> None:
    """A click during a band change carries the old band's frequency: asked once, then dropped."""
    hub, lib = _Itila3TapHub(), TapLib()
    hub.request(18075.02)
    for _ in range(3):
        assert hub.step([(lib, 1, 2.0)], 0.0) is None
    assert lib.opens == 1 and hub._req_khz is None
