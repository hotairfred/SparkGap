"""itila3 scanner eviction: a full band drops a bin whose signal stopped, not a new signal."""

import ctypes as ct
import math
from pathlib import Path

import numpy as np
import pytest

import sparkgap
from tests.test_itila3_dups import _key

LIB = Path(__file__).resolve().parent.parent / "libitila3_scanner.so"
SR = 48_000
CENTER_HZ = 7_038_000.0


def _lib() -> ct.CDLL:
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
    lib.itila_sc_decode_ready.restype = ct.c_int
    lib.itila_sc_list_bins.argtypes = [ct.c_void_p, d, ct.c_int]
    lib.itila_sc_list_bins.restype = ct.c_int
    return lib


def test_a_full_band_drops_a_silent_bin_for_a_new_signal() -> None:
    lib = _lib()
    sc = lib.itila_sc_create(SR, CENTER_HZ, 2, 30.0, 6000, 4096, 50.0, 7_000_000.0, 7_075_000.0,
                             None, 0, None)  # room for 2 bins; 30 dB keeps noise out
    assert sc
    d = ct.POINTER(ct.c_double)
    rng = np.random.default_rng(5)
    res = (ct.c_char * (sparkgap.RESULT_SIZE * 64))()
    # two strong signals for 70 s (old enough to evict), then silence; a weaker one from 82 s
    key = _key("CQ TEST K7AB", 90.0)
    tones = ((2_000.0, 0.02, 0.0, 70.0), (5_000.0, 0.02, 0.0, 70.0), (8_000.0, 0.01, 82.0, 90.0))
    blk = 4800
    try:
        for pos in range(0, int(90.0 * SR), blk):
            t = (pos + np.arange(blk)) / SR
            z = math.sqrt(1e-5 / 2) * (rng.standard_normal(blk) + 1j * rng.standard_normal(blk))
            for off, amp, on, off_at in tones:
                sent = key[pos:pos + blk] * amp * ((t >= on) & (t < off_at))
                z = z + sent * np.exp(2j * math.pi * off * t)
            i, q = np.ascontiguousarray(z.real), np.ascontiguousarray(z.imag)
            lib.itila_sc_feed_iq(sc, i.ctypes.data_as(d), q.ctypes.data_as(d), blk)
            lib.itila_sc_decode_ready(sc, 6000, res, 64)
        f = (ct.c_double * 8)()
        n = lib.itila_sc_list_bins(sc, f, 8)
        offs = sorted(round(f[k] - CENTER_HZ) for k in range(n))
        assert n == 2
        assert any(abs(o - 8_000) <= 75 for o in offs), offs  # the new signal got a bin
    finally:
        lib.itila_sc_free(sc)
