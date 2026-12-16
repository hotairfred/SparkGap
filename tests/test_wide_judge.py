"""deepcw_wide_judge: the clip made into the wide model's audio, the model's fetch, and the chorus's use of the judge."""
import hashlib
import os

import numpy as np
import pytest

import sparkgap
import wide_judge


def test_the_bins_tone_lands_at_800_hz():
    rate, n = wide_judge.CHAN_RATE, int(20 * wide_judge.CHAN_RATE)
    t = np.arange(n) / rate
    iq = np.exp(2j * np.pi * 37.0 * t) * (np.sin(2 * np.pi * 1.5 * t) > 0)      # keyed, 37 Hz off the bin's centre
    audio = wide_judge.channel_audio(iq)
    assert len(audio) == int(round(n * 3200 / rate))
    spec = np.abs(np.fft.rfft(audio))
    peak = np.fft.rfftfreq(len(audio), 1 / 3200)[np.argmax(spec)]
    assert abs(peak - wide_judge.TONE_HZ) < 2.0
    assert 0.45 < np.max(np.abs(audio)) <= 0.5 + 1e-6


def test_a_short_clip_gives_no_audio():
    assert len(wide_judge.channel_audio(np.zeros(100, dtype=complex))) == 0


def test_the_model_is_fetched_only_when_it_is_the_pinned_one(tmp_path):
    data = b'not a model'
    path = str(tmp_path / 'wide' / 'm.onnx')
    assert wide_judge.fetch_model(path, sha='0' * 64, get=lambda: data) is None
    assert not os.path.exists(path)
    sha = hashlib.sha256(data).hexdigest()
    assert wide_judge.fetch_model(path, sha=sha, get=lambda: data) == path
    assert wide_judge.fetch_model(path, sha=sha, get=lambda: pytest.fail('fetched again')) == path


class _Judge:
    """WideJudge's surface, its answers given by the test."""
    def __init__(self):
        self.asked, self.answer = [], []

    def wanted(self, call, f, now):
        return not any(c == call for c, *_ in self.asked)

    def submit(self, spot, rival, iq, now):
        self.asked.append((spot['call'], rival, iq))
        return True

    def take(self):
        out, self.answer = self.answer, []
        return out


def _spot(call, khz, stream):
    return {'call': call, 'freq_khz': khz, 'snr': 20, 'wpm': 25, 'method': 'repeat', 'stream': stream, 'why': None}


def test_a_held_itila2_call_goes_out_when_the_wide_model_reads_it(monkeypatch):
    j = _Judge()
    monkeypatch.setattr(sparkgap, '_wide_judge', j)
    monkeypatch.setattr(sparkgap, '_wide_clip', lambda f: np.ones(5000, dtype=complex))
    t = sparkgap.SpotTracker(set(), set())
    t.clock = lambda: 1000.0
    t.chorus_rule = object()
    t._dcw_text.append((990.0, 21061.2, frozenset({"TB3CX"})))
    assert t._chorus_combine([_spot("AB3CX", 21061.2, 'rbn')]) == []          # held: DeepCW read TB3CX
    assert [a[:2] for a in j.asked] == [("AB3CX", "TB3CX")]
    assert t._chorus_combine([_spot("AB3CX", 21061.2, 'rbn')]) == []          # held again, not asked twice
    assert len(j.asked) == 1
    j.answer = [_spot("AB3CX", 21061.2, 'rbn')]                               # the wide model read AB3CX
    out = t._chorus_combine([])
    assert [s['call'] for s in out] == ["AB3CX"] and out[0]['stream'] == 'rbn'
    j.answer = [_spot("AB3CX", 21061.2, 'rbn')]                               # one spot a call a frequency
    assert t._chorus_combine([]) == []


def test_deepcw_alone_calls_are_never_judged(monkeypatch):
    j = _Judge()
    monkeypatch.setattr(sparkgap, '_wide_judge', j)
    monkeypatch.setattr(sparkgap, '_callev_preset', 'v2')
    t = sparkgap.SpotTracker(set(), set())
    t.clock = lambda: 1000.0
    t.chorus_rule = object()
    t._second_voice = lambda call, f, now: ''                  # no second voice: DeepCW's call waits
    t._chorus_combine([_spot("F6T", 21031.0, 'dcw')])
    assert j.asked == []


def test_without_the_judge_a_held_call_stays_held(monkeypatch):
    monkeypatch.setattr(sparkgap, '_wide_judge', None)
    t = sparkgap.SpotTracker(set(), set())
    t.clock = lambda: 1000.0
    t.chorus_rule = object()
    t._dcw_text.append((990.0, 21061.2, frozenset({"TB3CX"})))
    assert t._chorus_combine([_spot("AB3CX", 21061.2, 'rbn')]) == []


@pytest.mark.skipif(not os.path.exists(wide_judge.MODEL_FILE), reason="the wide model is fetched on first use")
def test_the_wide_model_reads_a_clean_call():
    pytest.importorskip('onnxruntime')
    rate = wide_judge.CHAN_RATE
    dit = 1.2 / 25                                         # 25 WPM
    morse = {'C': '-.-.', 'Q': '--.-', 'D': '-..', 'E': '.', 'A': '.-', 'B': '-...', '3': '...--', 'X': '-..-'}
    keys = []
    for word in ("CQ", "DE", "AB3CX", "AB3CX", "CQ", "DE", "AB3CX", "AB3CX"):
        for ch in word:
            for el in morse[ch]:
                keys += [1] * (1 if el == '.' else 3) + [0]
            keys += [0, 0]
        keys += [0] * 4
    on = np.repeat(np.array(keys, dtype=float), int(round(dit * rate)))
    on = np.concatenate([np.zeros(int(rate)), on, np.zeros(int(rate))])
    t = np.arange(len(on)) / rate
    iq = on * np.exp(2j * np.pi * 12.0 * t) + 0.02 * (np.random.default_rng(1).standard_normal(len(on))
                                                      + 1j * np.random.default_rng(2).standard_normal(len(on)))
    text = wide_judge.WideReader(wide_judge.MODEL_FILE).read(wide_judge.channel_audio(iq))
    assert "AB3CX" in text


def test_the_clip_comes_from_the_scanner_that_covers_the_frequency(monkeypatch):
    """_wide_clip asks the scanner whose band holds the frequency for its DeepCW channel's history (complex)."""
    asked = []

    class Lib:
        def itila_sc_dcw4_history(self, h, f_hz, tol, buf, n, bin_hz):
            asked.append((h, f_hz.value, n))
            for k in range(6):
                buf[k] = float(k)
            return 3
    monkeypatch.setattr(sparkgap, '_wide_scanners', [(7.0e6, 7.2e6, Lib(), 'h40'), (14.0e6, 14.2e6, Lib(), 'h20')])
    iq = sparkgap._wide_clip(14025.0)
    assert asked == [('h20', 14025000.0, int(wide_judge.JUDGE_S * wide_judge.CHAN_RATE))]
    assert list(iq) == [0 + 1j, 2 + 3j, 4 + 5j]
    assert sparkgap._wide_clip(21025.0) is None


class _Reader:
    def __init__(self, text):
        self.text = text

    def read(self, audio):
        return self.text


def test_after_a_no_the_same_call_waits_longer_before_its_next_judgement():
    j = wide_judge.WideJudge(_Reader("CQ TEST TE7W"))
    spot = {'call': 'TI7W', 'freq_khz': 21061.2}
    iq = np.exp(2j * np.pi * 10 * np.arange(int(20 * wide_judge.CHAN_RATE)) / wide_judge.CHAN_RATE)
    assert j.wanted('TI7W', 21061.2, 0.0)
    assert j.submit(dict(spot), 'TE7W', iq, 0.0)
    j.drain()
    assert j.take() == [] and j.stats['no'] == 1
    assert not j.wanted('TI7W', 21061.2, wide_judge.REJUDGE_S + 1)
    assert j.wanted('TI7W', 21061.2, wide_judge.REJUDGE_NO_S + 1)
    j.reader = _Reader("CQ TEST TI7W TI7W")
    assert j.submit(dict(spot), 'TE7W', iq, wide_judge.REJUDGE_NO_S + 1)
    j.drain()
    assert [s['call'] for s in j.take()] == ['TI7W']
    assert j.wanted('TI7W', 21061.2, wide_judge.REJUDGE_NO_S + 1 + wide_judge.REJUDGE_S + 1)   # a yes: the short wait


def test_a_clip_too_short_is_not_judged():
    j = wide_judge.WideJudge(_Reader("TI7W"))
    assert not j.submit({'call': 'TI7W', 'freq_khz': 21061.2}, 'TE7W', np.zeros(100, dtype=complex), 0.0)
    assert j.stats['no_audio'] == 1


def test_a_tie_with_deepcws_call_settles_nothing():
    """CQWW 80m: itila2 read TB3CX (AB3CX, its leading dit lost), DeepCW AB3CX; the wide model read each once."""
    j = wide_judge.WideJudge(_Reader("CQ TB3CX TEST AB3CX"))
    iq = np.exp(2j * np.pi * 10 * np.arange(int(20 * wide_judge.CHAN_RATE)) / wide_judge.CHAN_RATE)
    assert j.submit({'call': 'TB3CX', 'freq_khz': 3517.5}, 'AB3CX', iq, 0.0)
    j.drain()
    assert j.take() == [] and j.stats['no'] == 1
