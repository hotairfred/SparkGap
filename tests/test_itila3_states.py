"""itila3_sc_states: an itila3 scanner's bins by why their decoder last slept or woke (bins log)."""

import ctypes as ct
import math
from pathlib import Path

import numpy as np
import pytest

import sparkgap

LIB = Path(__file__).resolve().parent.parent / "libitila3_scanner.so"
STATES = ("asleep", "key", "weak", "word", "grace")
MORSE = {"C": "-.-.", "Q": "--.-", "D": "-..", "E": ".", "K": "-.-", "1": ".----", "A": ".-",
         "B": "-..."}


def _lib() -> ct.CDLL:
    if not LIB.exists():
        pytest.skip("libitila3_scanner.so not built")
    lib = ct.CDLL(str(LIB))
    if not hasattr(lib, "itila3_sc_states"):
        pytest.skip("libitila3_scanner.so predates itila3_sc_states")
    d = ct.POINTER(ct.c_double)
    lib.itila_sc_create.restype = ct.c_void_p
    lib.itila_sc_create.argtypes = [ct.c_int, ct.c_double, ct.c_int, ct.c_double, ct.c_int,
                                    ct.c_int, ct.c_double, ct.c_double, ct.c_double, d, ct.c_int, d]
    lib.itila_sc_free.argtypes = [ct.c_void_p]
    lib.itila_sc_feed_iq.argtypes = [ct.c_void_p, d, d, ct.c_int]
    lib.itila_sc_decode_ready.argtypes = [ct.c_void_p, ct.c_int, ct.c_void_p, ct.c_int]
    lib.itila_sc_decode_ready.restype = ct.c_int
    lib.itila_sc_bin_count.argtypes = [ct.c_void_p]
    lib.itila_sc_bin_count.restype = ct.c_int
    lib.itila3_sc_states.argtypes = [ct.c_void_p, ct.POINTER(ct.c_int)]
    lib.itila3_sc_states.restype = None
    return lib


def _states(lib: ct.CDLL, sc: int) -> dict[str, int]:
    got = (ct.c_int * 6)()
    lib.itila3_sc_states(sc, got)
    return {**dict(zip(STATES, got[:5], strict=True)), "dp": got[5]}


def _keyed(sr: float, wpm: float = 25.0) -> np.ndarray:
    dit = int(round(1.2 / wpm * sr))
    env: list[float] = []
    for ch in "CQ DE K1ABC CQ DE K1ABC ":
        if ch == " ":
            env += [0.0] * (4 * dit)
            continue
        for el in MORSE[ch]:
            env += [1.0] * ((3 if el == "-" else 1) * dit) + [0.0] * dit
        env += [0.0] * (2 * dit)
    return np.array(env)


def test_the_bins_are_counted_by_why_they_sleep_or_wake() -> None:
    lib = _lib()
    sr = 96_000
    sc = lib.itila_sc_create(sr, 7038000.0, 32, 10.0, 6000, 4096, 50.0, 7000000.0, 7075000.0,
                             None, 0, None)
    assert sc
    try:
        assert _states(lib, sc) == dict.fromkeys((*STATES, "dp"), 0)  # no bins yet
        env = np.concatenate([_keyed(sr), np.zeros(int(25.0 * sr))])  # a CQ, then 25 s of noise
        rng = np.random.default_rng(3)
        res = (ct.c_char * (sparkgap.RESULT_SIZE * 64))()
        blk, phase, awake_seen = 4800, 0.0, 0
        d = ct.POINTER(ct.c_double)
        for pos in range(0, len(env), blk):
            e = env[pos:pos + blk]
            n = len(e)
            t = np.arange(n) / sr
            z = 0.02 * e * np.exp(1j * (phase + 2 * math.pi * 4000.0 * t))
            phase += 2 * math.pi * 4000.0 * n / sr
            z = z + math.sqrt(1e-5 / 2) * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
            i, q = np.ascontiguousarray(z.real), np.ascontiguousarray(z.imag)
            lib.itila_sc_feed_iq(sc, i.ctypes.data_as(d), q.ctypes.data_as(d), n)
            lib.itila_sc_decode_ready(sc, 6000, res, 64)
            s = _states(lib, sc)
            assert sum(s[k] for k in STATES) == lib.itila_sc_bin_count(sc)  # each bin once
            assert s["dp"] <= lib.itila_sc_bin_count(sc)
            if pos < len(_keyed(sr)):
                awake_seen = max(awake_seen, s["key"] + s["word"])
        assert awake_seen >= 1  # the CQ woke its bin
        last = _states(lib, sc)
        assert last["word"] == 0 and last["asleep"] >= 1  # 25 s after the CQ: no word, bins asleep
    finally:
        lib.itila_sc_free(sc)
