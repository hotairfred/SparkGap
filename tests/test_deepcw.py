"""DeepCW (docs/DEEPCW.md, `make dcw4`): a keyed CQ through the scanner reads as text, both as the decoder
(the C decode loop's results) and beside itila2 (itila_sc_dcw4_take, deepcw_compare)."""

import ctypes
import math
from pathlib import Path

import numpy as np
import pytest

from test_bin_liveness import DEC, REC, SC, _keying, _libs

ROOT = Path(__file__).resolve().parent.parent
WEIGHTS = ROOT / "dcw4" / "deepcw-v4-narrow.bin"
D = ctypes.POINTER(ctypes.c_double)
vp = ctypes.c_void_p


def _built() -> bool:
    try:
        return Path(SC).exists() and Path(DEC).exists() and WEIGHTS.exists() and \
            hasattr(ctypes.CDLL(SC), "itila_sc_set_dcw4")
    except OSError:
        return False


pytestmark = pytest.mark.skipif(not _built(), reason="the scanner is not the DeepCW build (make dcw4)")


def _run(mode: int, secs: int = 90):
    """Feed a steady CQ for `secs` with DeepCW in `mode`; return the C loop's texts and DeepCW's taken text."""
    sc, dec = _libs()
    sc.itila_sc_set_dcw4.restype = ctypes.c_int
    sc.itila_sc_set_dcw4.argtypes = [vp, ctypes.c_char_p, ctypes.c_int]
    sc.itila_sc_dcw4_take.restype = ctypes.c_int
    sc.itila_sc_dcw4_take.argtypes = [vp, ctypes.c_double, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
                                      ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
    sc.itila_sc_list_bins.restype = ctypes.c_int
    sc.itila_sc_list_bins.argtypes = [vp, D, ctypes.c_int]
    fs, win, block = 48_000, 6000, 4800
    rng = np.random.default_rng(1)
    h = sc.itila_sc_create(fs, 7030000.0, 50, 12.0, win, 4096, 50.0, 7006000.0, 7054000.0, None, 0, None)
    cast = lambda f: ctypes.cast(f, vp)  # noqa: E731
    sc.itila_sc_set_decoder(h, cast(dec.itila_create), cast(dec.itila_feed), cast(dec.itila_free),
                            cast(dec.itila_get_wpm), 1.5)
    assert sc.itila_sc_set_dcw4(h, str(WEIGHTS).encode(), mode) == 1
    buf = ctypes.create_string_buffer(REC * 64)
    texts, taken = [], []
    try:
        n = secs * fs
        t = np.arange(n) / fs
        key = _keying("CQ TEST DE W1AW W1AW ", 25, fs, n)
        z = math.sqrt(1e-4 / 2) * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
        z = z + 0.01 * key * np.exp(2j * np.pi * 5000.0 * t)
        for b in range(0, n, block):
            i = np.ascontiguousarray(z.real[b:b + block])
            q = np.ascontiguousarray(z.imag[b:b + block])
            sc.itila_sc_feed_iq(h, i.ctypes.data_as(D), q.ctypes.data_as(D), block)
            for r in range(sc.itila_sc_decode_ready(h, win, buf, 64)):
                texts.append(buf.raw[r * REC + 24:r * REC + 280].split(b"\0")[0].decode())
        fl = (ctypes.c_double * 64)()
        out, lev, nlev = ctypes.create_string_buffer(4096), ctypes.create_string_buffer(256), ctypes.c_int(0)
        for j in range(sc.itila_sc_list_bins(h, fl, 64)):
            if sc.itila_sc_dcw4_take(h, fl[j], out, 4096, lev, 256, ctypes.byref(nlev)) > 0:
                taken.append(out.value.decode())
    finally:
        sc.itila_sc_free(h)
    return texts, taken


def test_deepcw_decodes_a_keyed_cq_as_the_decoder() -> None:
    texts, _ = _run(1)
    assert any("W1AW" in t and ("CQ" in t or "TEST" in t) for t in texts), texts


def test_deepcw_beside_itila2_leaves_itila2_the_text_and_reads_the_same_cq() -> None:
    texts, taken = _run(2)
    assert any("W1AW" in t for t in texts)                       # itila2's text, as without DeepCW
    assert any("W1AW" in t for t in taken), taken                # DeepCW's, taken beside it
