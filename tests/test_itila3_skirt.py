"""itila3 spawn: a strong signal's keying opens no bin beside it; a weak station there gets one."""

import ctypes as ct
import math
from pathlib import Path

import numpy as np
import pytest

LIB = Path(__file__).resolve().parent.parent / "libitila3_scanner.so"
SR = 48_000
CENTER_HZ = 7_038_000.0
STRONG_HZ = 2_000.0
WEAK_HZ = STRONG_HZ + 110.0
FFT = 4096  # as sparkgap.py passes it: a scan every 21.3 ms


def _keying(dit_s: float, secs: float, seed: int) -> np.ndarray:
    """Random dits and dahs with letter and word gaps, 0 or 1 a sample, hard-keyed."""
    rng = np.random.default_rng(seed)
    units: list[int] = []
    while len(units) * dit_s < secs:
        units += [1] * int(rng.choice([1, 3])) + [0] * int(
            rng.choice([1, 3, 7], p=[0.65, 0.25, 0.1])
        )
    return np.repeat(np.array(units, float), int(dit_s * SR))[: int(secs * SR)]


def _opened(strong: np.ndarray, weak: np.ndarray, weak_hz: float = WEAK_HZ) -> dict[float, float]:
    """Bins a strong signal and a weak one open, by amplitude: Hz off centre, when it opened, s."""
    if not LIB.exists():
        pytest.skip("libitila3_scanner.so not built")
    lib = ct.CDLL(str(LIB))
    d = ct.POINTER(ct.c_double)
    lib.itila_sc_create.restype = ct.c_void_p
    lib.itila_sc_create.argtypes = [ct.c_int, ct.c_double, ct.c_int, ct.c_double, ct.c_int,
                                    ct.c_int, ct.c_double, ct.c_double, ct.c_double, d, ct.c_int, d]
    lib.itila_sc_free.argtypes = [ct.c_void_p]
    lib.itila_sc_feed_iq.argtypes = [ct.c_void_p, d, d, ct.c_int]
    lib.itila_sc_list_bins.argtypes = [ct.c_void_p, d, ct.c_int]
    sc = lib.itila_sc_create(SR, CENTER_HZ, 32, 12.0, 6000, FFT, 50.0,
                             CENTER_HZ + 1_000.0, CENTER_HZ + 3_000.0, None, 0, None)
    assert sc
    blk = 1024
    rng = np.random.default_rng(5)
    f = (ct.c_double * 32)()
    seen: dict[float, float] = {}
    try:
        for pos in range(0, len(strong) - blk, blk):
            t = (pos + np.arange(blk)) / SR
            z = math.sqrt(1e-5 / 2) * (rng.standard_normal(blk) + 1j * rng.standard_normal(blk))
            z = z + strong[pos:pos + blk] * np.exp(2j * math.pi * STRONG_HZ * t)
            z = z + weak[pos:pos + blk] * np.exp(2j * math.pi * weak_hz * t)
            i, q = np.ascontiguousarray(z.real), np.ascontiguousarray(z.imag)
            lib.itila_sc_feed_iq(sc, i.ctypes.data_as(d), q.ctypes.data_as(d), blk)
            for k in range(lib.itila_sc_list_bins(sc, f, 32)):
                seen.setdefault(f[k] - CENTER_HZ, (pos + blk) / SR)
        return seen
    finally:
        lib.itila_sc_free(sc)


def _weak_opened(db: float, weak_hz: float = WEAK_HZ) -> float | None:
    """When a weak keyed signal got its bin: sent from 2 s, db under a strong one that holds its
    key from 2 to 4 s."""
    t = np.arange(7 * SR) / SR
    strong = np.where(t < 2.0, _keying(0.048, 7.0, 1), 1.0) * (t < 4.0)
    weak = 10 ** (-db / 20) * _keying(0.06, 7.0, 2) * (t >= 2.0)
    seen = _opened(0.05 * strong, 0.05 * weak, weak_hz)
    return min((s for x, s in seen.items() if abs(x - weak_hz) <= 60), default=None)


def test_the_tail_of_a_strong_dit_opens_no_bin_beside_it() -> None:
    t = np.arange(8 * SR) / SR
    strong = _keying(0.048, 8.0, 1)
    tail = np.concatenate([np.zeros(4 * SR // 100), strong[:-4 * SR // 100]]) * (strong == 0.0)
    strong = 0.05 * strong * (t < 7.0)
    tail = 0.05 * 10 ** (-28 / 20) * tail  # 40 ms, 28 dB down, as each mark ends
    off = list(_opened(strong, tail))
    assert len(off) == 1 and abs(off[0] - STRONG_HZ) <= 30, off


def test_a_weak_station_beside_a_strong_one_still_gets_a_bin() -> None:
    strong, weak = _keying(0.048, 60.0, 1), _keying(0.06, 60.0, 2)
    off = list(_opened(0.05 * strong, 0.05 * 10 ** (-25 / 20) * weak))
    assert any(abs(x - WEAK_HZ) <= 30 for x in off), off


@pytest.mark.parametrize("db", [25.0, 35.0])
def test_a_caller_beside_a_strong_station_waits_only_until_it_stops(db: float) -> None:
    """A known cost: no bin while the strong one holds its key; one within a second after,
    as long as it is listened to first (its audio is replayed)."""
    at = _weak_opened(db)
    assert at is not None and 4.0 < at <= 5.0, at


@pytest.mark.parametrize(("db", "weak_hz"), [(15.0, STRONG_HZ + 130.0), (25.0, STRONG_HZ + 200.0)])
def test_a_caller_nearer_in_strength_or_further_off_does_not_wait(
    db: float, weak_hz: float
) -> None:
    at = _weak_opened(db, weak_hz)
    assert at is not None and at < 3.0, at


def _opened_alone(amp: np.ndarray) -> dict[float, float]:
    return _opened(amp, np.zeros(len(amp)))


@pytest.mark.parametrize("dit_s", [0.024, 0.034, 0.048, 0.08, 0.12])  # 50 to 10 WPM
@pytest.mark.parametrize("level", [0.0025, 0.05])
def test_keyed_morse_opens_a_bin_soon(dit_s: float, level: float) -> None:
    seen = _opened_alone(level * _keying(dit_s, 5.0, 3))
    assert len(seen) == 1, seen
    assert next(iter(seen.values())) <= 2.2, seen


def test_a_steady_carrier_opens_no_bin() -> None:
    assert _opened_alone(np.full(10 * SR, 0.05)) == {}


def test_static_crashes_open_no_bin() -> None:
    """Loud bursts of noise a few times a second, as long as dits and dahs."""
    rng = np.random.default_rng(7)
    amp = np.zeros(20 * SR)
    for at in np.cumsum(rng.uniform(0.15, 0.6, 60)):
        a = int(at * SR)
        amp[a:a + int(rng.uniform(0.04, 0.12) * SR)] = 0.05
    noise = np.repeat(rng.standard_normal(len(amp) // 240 + 1), 240)[:len(amp)]  # 200 Hz wide
    assert len(_opened_alone(amp * noise)) <= 1  # it may take one for keying, not a band of them


def test_a_station_after_a_carrier_gets_its_bin() -> None:
    """Tune-up, then a call, 8 dB stronger than the spot that was shut, or 15 s later."""
    amp = np.concatenate([np.full(3 * SR, 0.02), np.zeros(SR), 0.05 * _keying(0.048, 5.0, 3)])
    seen = _opened_alone(amp)
    assert len(seen) == 1 and 4.0 < next(iter(seen.values())) < 5.5, seen
    amp = np.concatenate([np.full(3 * SR, 0.02), np.zeros(17 * SR), 0.02 * _keying(0.048, 5.0, 3)])
    seen = _opened_alone(amp)
    assert len(seen) == 1 and next(iter(seen.values())) < 21.5, seen


def test_a_spot_turned_away_stays_shut_for_15_s() -> None:
    amp = 0.05 * np.concatenate([np.ones(3 * SR), np.zeros(3 * SR), _keying(0.048, 16.0, 3)])
    seen = _opened_alone(amp)
    assert len(seen) == 1 and 15.0 < next(iter(seen.values())) < 19.0, seen


@pytest.mark.parametrize("seed", [2, 6, 8])
def test_a_wide_signal_on_one_side_does_not_shut_a_station_out(seed: int) -> None:
    """Noise 190 Hz wide, 190 to 375 Hz above the station and 28 dB over the band's."""
    strong = 0.0021 * _keying(0.06, 5.0, seed)
    n = len(strong)
    rng = np.random.default_rng(90 + seed)
    spec = np.fft.fft(rng.standard_normal(n) + 1j * rng.standard_normal(n))
    spec[np.abs(np.fft.fftfreq(n, 1 / SR)) > 95.0] = 0.0
    wide = 10 ** (28 / 20) * math.sqrt(1e-5 / 2) * np.fft.ifft(spec)
    seen = _opened(strong, wide, STRONG_HZ + 280.0)
    assert any(abs(x - STRONG_HZ) <= 60 and at <= 2.0 for x, at in seen.items()), seen
