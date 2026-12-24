"""deepcw_stream: DeepCW's word records taken every DCW_STREAM_S and logged as they close; the window's text untouched."""
import json
import logging

import sparkgap


class _Sc:
    def __init__(self, bins):
        self._bins_hz = bins

    def list_bins(self):
        return list(self._bins_hz)


class _Scanner:
    def __init__(self, bins):
        self._sc = _Sc(bins)
        self._bins = {}
        self.window_takes = 0

    def _dcw4_take(self, f_hz):          # the window's text: must never be taken by the stream
        self.window_takes += 1
        return "", [], 0


def _on(monkeypatch, on=True):
    monkeypatch.setattr(sparkgap, '_dcw_stream', on)
    monkeypatch.setattr(sparkgap, '_chorus', True)
    monkeypatch.setattr(sparkgap, '_callev_preset', 'v2')
    monkeypatch.setattr(sparkgap, '_dcw4_on', 2)
    fed = []
    monkeypatch.setattr(sparkgap, '_callev_feed', lambda sc, f, st, now: fed.append((f, now)))
    return fed


def test_off_takes_nothing(monkeypatch) -> None:
    fed = _on(monkeypatch, on=False)
    sc = _Scanner([14025000.0])
    sparkgap._dcw_stream_poll([sc], 1000.0)
    assert fed == [] and sc.window_takes == 0


def test_on_takes_each_bins_records_once_a_second_and_never_the_windows_text(monkeypatch) -> None:
    fed = _on(monkeypatch)
    sc = _Scanner([14025000.0, 14031500.0])
    for now in (1000.0, 1000.4, 1001.0, 1001.5):
        sparkgap._dcw_stream_poll([sc], now)
    assert [n for _, n in fed] == [1000.0, 1000.0, 1001.0, 1001.0]
    assert sc.window_takes == 0


def test_a_word_is_logged_with_its_audio_times(caplog) -> None:
    rec = json.dumps({"d0": 2.6, "d1": 2.1, "w": "K1ABC", "wsnr": 18.4, "wwpm": 27.0, "rows": "x"}).encode()
    with caplog.at_level(logging.INFO, logger=sparkgap.log.name):
        sparkgap._dcw_word_log(rec, 14025000.0, 1000.0)
        sparkgap._dcw_word_log(b"not json", 14025000.0, 1000.0)
    lines = [r.getMessage() for r in caplog.records if "DCW4 word" in r.getMessage()]
    assert lines == ["DCW4 word 14025.00 kHz t0=997.40 t1=997.90 lag=2.1 lvl=18 wpm=27: 'K1ABC'"]
