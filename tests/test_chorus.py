"""cw_decoder chorus: DeepCW's spots go out; itila2's only where DeepCW agrees or holds no one-Morse-error rival."""
import sparkgap


def _tracker(now=1000.0):
    t = sparkgap.SpotTracker(set(), set())
    t.clock = lambda: now
    t.chorus_rule = object()          # chorus on (the combine step only checks that it is set)
    return t


def _spot(call, khz, stream):
    return {'call': call, 'freq_khz': khz, 'snr': 20, 'wpm': 25, 'method': 'repeat', 'stream': stream, 'why': None}


def test_deepcw_spots_go_out_and_itila2_needs_agreement_or_no_rival() -> None:
    t = _tracker()
    t._dcw_text.append((990.0, 21061.2, frozenset({"TU", "TI7W", "TE7W"})))
    out = t._chorus_combine([_spot("TI7W", 21061.2, 'dcw'),        # DeepCW's
                             _spot("TI7W", 21061.2, 'rbn'),        # itila2 agrees: one spot only
                             _spot("K1ABS", 14025.0, 'rbn'),       # itila2 alone, nothing from DeepCW there: goes out
                             _spot("TE7A", 21061.2, "rbn")])       # itila2 alone, DeepCW read TE7W (A/W one element): held
    calls = [s['call'] for s in out]
    assert calls.count("TI7W") == 1 and "K1ABS" in calls and "TE7A" not in calls
    assert all(s['stream'] == 'rbn' for s in out)


def test_local_stream_untouched_and_respot_after_ten_minutes() -> None:
    t = _tracker()
    out = t._chorus_combine([_spot("W1AW", 7030.0, 'local'), _spot("W1AW", 7030.0, 'dcw')])
    assert sorted(s["stream"] for s in out) == ["local", "rbn"]
    assert t._chorus_combine([_spot("W1AW", 7030.0, 'dcw')]) == []          # the same minute: no second spot
    t.clock = lambda: 1000.0 + sparkgap.CHORUS_S + 1
    assert [s['call'] for s in t._chorus_combine([_spot("W1AW", 7030.0, 'dcw')])] == ["W1AW"]


class _FakeSc:
    def __init__(self, bins):
        self.bins = bins

    def list_bins(self):
        return set(self.bins)


class _FakeScanner:
    """The bits of _ItilaScanner the chorus sweep uses."""
    _window_sec = 30.0

    def __init__(self, texts):
        self._sc = _FakeSc(texts)
        self._bins = {}
        self.texts = dict(texts)

    def _dcw4_take(self, f_hz):
        return self.texts.pop(f_hz, ''), None, 24


def test_c_loop_sweep_sends_deepcw_text_of_every_bin_once_a_window(monkeypatch) -> None:
    monkeypatch.setattr(sparkgap, '_chorus', True)
    monkeypatch.setattr(sparkgap, '_spot_rule_on', True)
    monkeypatch.setattr(sparkgap, '_dcw4_on', 2)
    sc = _FakeScanner({21025000.0: "CQ TEST K1ABC K1ABC", 21030000.0: ""})
    sparkgap._chorus_sweep([sc], 100.0)
    st = sc._bins[21025000.0]
    assert [(i.window_text, i.decoder) for i in st['pending']] == [("CQ TEST K1ABC K1ABC", 'deepcw')]
    assert 21030000.0 not in sc._bins                    # no text, no bin state
    sc.texts[21025000.0] = "CQ TEST K1ABC"
    sparkgap._chorus_sweep([sc], 110.0)                  # within the window: not taken yet
    assert len(st['pending']) == 1
    sparkgap._chorus_sweep([sc], 131.0)
    assert len(st['pending']) == 2


def test_c_loop_sweep_off_unless_chorus(monkeypatch) -> None:
    monkeypatch.setattr(sparkgap, '_chorus', False)
    sc = _FakeScanner({21025000.0: "CQ TEST K1ABC"})
    sparkgap._chorus_sweep([sc], 100.0)
    assert sc._bins == {}
