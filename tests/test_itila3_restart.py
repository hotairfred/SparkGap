"""itila3: Clear restarts the watched bin's decoder; its neighbour and its clock carry on."""

import ctypes as ct
import itertools
import math
from pathlib import Path

import numpy as np
import pytest

import sparkgap

LIB = Path(__file__).resolve().parent.parent / "libitila3_scanner.so"
SR = 48_000
CENTER_HZ = 7_038_000.0
WATCHED_HZ, OTHER_HZ = 2_000.0, 8_000.0
DIT_S = 0.05  # 24 WPM
RESTART_S = 30.0
CODE = {"C": "-.-.", "Q": "--.-", "K": "-.-", "7": "--...", "A": ".-", "B": "-..."}


def _keying(text: str, secs: float) -> np.ndarray:
    """text sent over and over at 24 WPM, 0 or 1 a sample."""
    units: list[int] = []
    for word in text.split():
        for ch in word:
            for el in CODE[ch]:
                units += [1] * (1 if el == "." else 3) + [0]
            units += [0, 0]
        units += [0] * 4
    one = np.repeat(np.array(units, float), int(DIT_S * SR))
    return np.resize(one, int(secs * SR))


def test_restart_drops_one_decoder_and_keeps_its_clock() -> None:
    if not LIB.exists():
        pytest.skip("libitila3_scanner.so not built")
    lib = ct.CDLL(str(LIB))
    d = ct.POINTER(ct.c_double)
    lib.itila_sc_create.restype = ct.c_void_p
    lib.itila_sc_create.argtypes = [ct.c_int, ct.c_double, ct.c_int, ct.c_double, ct.c_int,
                                    ct.c_int, ct.c_double, ct.c_double, ct.c_double, d, ct.c_int, d]
    lib.itila_sc_free.argtypes = [ct.c_void_p]
    lib.itila_sc_feed_iq.argtypes = [ct.c_void_p, d, d, ct.c_int]
    lib.itila_sc_decode_ready.argtypes = [ct.c_void_p, ct.c_int, ct.c_void_p, ct.c_int]
    lib.itila_sc_tap_open.argtypes = [ct.c_void_p, ct.c_double]
    lib.itila_sc_tap_restart.argtypes = [ct.c_void_p]
    sc = lib.itila_sc_create(SR, CENTER_HZ, 8, 30.0, 6000, 4096, 50.0,
                             7_000_000.0, 7_075_000.0, None, 0, None)
    assert sc
    secs, blk = 60.0, 4800
    key = _keying("CQ K7AB", secs)
    rng = np.random.default_rng(5)
    res = (ct.c_char * (sparkgap.RESULT_SIZE * 64))()
    words: dict[float, list[tuple[float, float, str]]] = {WATCHED_HZ: [], OTHER_HZ: []}
    try:
        assert lib.itila_sc_tap_restart(sc) == -1  # nothing watched
        for pos in range(0, int(secs * SR), blk):
            t = (pos + np.arange(blk)) / SR
            z = math.sqrt(1e-5 / 2) * (rng.standard_normal(blk) + 1j * rng.standard_normal(blk))
            for off in words:
                z = z + 0.02 * key[pos:pos + blk] * np.exp(2j * math.pi * off * t)
            i, q = np.ascontiguousarray(z.real), np.ascontiguousarray(z.imag)
            lib.itila_sc_feed_iq(sc, i.ctypes.data_as(d), q.ctypes.data_as(d), blk)
            if pos == int(RESTART_S * SR):
                assert lib.itila_sc_tap_open(sc, CENTER_HZ + WATCHED_HZ) == 1
                assert lib.itila_sc_tap_restart(sc) == 1
            for n in range(lib.itila_sc_decode_ready(sc, 6000, res, 64)):
                rec = sparkgap._it3_word(res, n * sparkgap.RESULT_SIZE)
                f_hz, t0, t1, word = rec[0], rec[1], rec[2], rec[7]
                for off, got in words.items():
                    if abs(f_hz - CENTER_HZ - off) < 60:
                        got.append((t0, t1, word))
    finally:
        lib.itila_sc_free(sc)
    for off, got in words.items():
        assert all(b[0] > a[0] for a, b in itertools.pairwise(got)), off  # time never steps back
        assert [w for t0, _, w in got if t0 > RESTART_S + 8].count("K7AB") >= 3, (off, got)
    span = (RESTART_S - 2.0, RESTART_S + 2.0)  # the restart loses words on its own bin only
    lost = {off: sum(w[0] < span[1] and w[1] > span[0] for w in got) for off, got in words.items()}
    assert lost[WATCHED_HZ] < lost[OTHER_HZ], lost
