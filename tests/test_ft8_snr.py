"""_ft8_snr against WSJT-X's own SNRs on ft8_lib's test recordings (cdub89/SparkGap#72)."""

import statistics
import wave
from pathlib import Path

import numpy as np
import pytest

import sparkgap

WAVS = Path(__file__).resolve().parent.parent / "ft8_lib" / "test" / "wav"
pytestmark = pytest.mark.skipif(not WAVS.is_dir(), reason="ft8_lib not fetched (make ft8)")
WSJTX_T0_S = 0.5  # WSJT-X's DT counts from 0.5 s into the slot
DECODE_FT8_LAG_S = 0.16  # decode_ft8's time runs about a symbol later


def _pairs() -> list[tuple[int, int]]:
    out = []
    for txt in sorted(WAVS.glob("*.txt"))[:12]:
        with wave.open(str(txt.with_suffix(".wav"))) as w:
            audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(float)
        for line in txt.read_text().splitlines():
            p = line.split(None, 5)
            if len(p) < 6:
                continue
            t = float(p[2]) + WSJTX_T0_S + DECODE_FT8_LAG_S
            got = sparkgap._ft8_snr(audio, t, float(p[3]))
            if got is not None:
                out.append((got, int(p[1])))
    return out


def test_snr_reads_as_wsjtx() -> None:
    pairs = _pairs()
    assert len(pairs) > 50
    d = [a - b for a, b in pairs]
    assert abs(statistics.median(d)) <= 2
    assert statistics.median(abs(v) for v in d) <= 3.5


def test_snr_is_never_below_wsjtx_floor() -> None:
    assert min(a for a, _ in _pairs()) >= -24


def test_out_of_range_is_none() -> None:
    assert sparkgap._ft8_snr(np.zeros(12_000), 0.5, 1000.0) is None
