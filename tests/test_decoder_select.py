"""Decoder library selection (cw_decoder config key)."""

from collections.abc import Iterator
from pathlib import Path

import pytest

import sparkgap
from sparkgap import _ITILA_LIBS, _SCANNER_LIBS, _select_cw_decoder


@pytest.fixture(autouse=True)
def _reset_decoder_selection() -> Iterator[None]:
    """Reset the selected decoder to the default after each test, since
    _select_cw_decoder mutates a module global and test order must not matter."""
    yield
    _select_cw_decoder("itila")


def test_default_maps_to_freds_library() -> None:
    """Selecting "itila" points at Fred's original decoder library."""
    assert _select_cw_decoder("itila") == "./libitila.so"


def test_itila2_maps_to_second_library() -> None:
    """Selecting "itila2" points at the second decoder library."""
    assert _select_cw_decoder("itila2") == "./libitila2.so"


def test_unknown_name_rejected() -> None:
    """An unrecognized cw_decoder value raises with the config key named."""
    with pytest.raises(ValueError, match="cw_decoder"):
        _select_cw_decoder("bogus")


def test_every_listed_library_has_a_build_recipe() -> None:
    """Every library in _ITILA_LIBS has a matching Makefile build recipe."""
    makefile_text = (Path(sparkgap.__file__).resolve().parent / "Makefile").read_text()
    for lib_path in _ITILA_LIBS.values():
        basename = Path(lib_path).name
        assert basename in makefile_text


def test_each_decoder_selects_its_own_scanner() -> None:
    """cw_decoder alone picks the scanner: itila with Fred's, itila2 with itila2_scanner, itila3 isolated."""
    _select_cw_decoder("itila2")
    assert sparkgap._scanner_lib_path == "./libitila2_scanner.so"
    _select_cw_decoder("itila3")
    assert sparkgap._scanner_lib_path == "./libitila3_scanner.so"
    _select_cw_decoder("itila")
    assert sparkgap._scanner_lib_path == "./libitila_scanner.so"


def test_every_scanner_library_has_a_build_recipe() -> None:
    """Every library in _SCANNER_LIBS has a matching Makefile build recipe."""
    makefile_text = (Path(sparkgap.__file__).resolve().parent / "Makefile").read_text()
    for lib_path in _SCANNER_LIBS.values():
        assert f"{Path(lib_path).name}:" in makefile_text


def _it3_record(f_hz, t0, t1, snr, bf, word_snr, wpm, word: bytes) -> bytes:
    """One Itila3Word (itila3_scanner.c): f_hz, t0, t1, snr (doubles), bf, word_snr (floats), wpm, word[64]."""
    import struct
    rec = bytearray(sparkgap.RESULT_SIZE)
    struct.pack_into("<ddddffi", rec, 0, f_hz, t0, t1, snr, bf, word_snr, wpm)
    rec[44:44 + len(word)] = word
    return bytes(rec)


def test_itila3_process_ready_reads_one_word_records(monkeypatch) -> None:
    """Live Flex and file mode call _process_ready(); with itila3 it calls itila_sc_decode_ready() (never
    libitila2.so) and reads one committed word a record: each word a decode with its times and Bayes factor."""
    import ctypes as ct
    import math
    from types import SimpleNamespace

    _select_cw_decoder("itila3")
    monkeypatch.setattr(sparkgap, "_itila3_mode", 1)
    monkeypatch.setattr(sparkgap, "_snr_decoder", True)
    monkeypatch.setattr(sparkgap, "_spot_rule_on", True)
    monkeypatch.setattr(sparkgap, "_bin_liveness", False)
    monkeypatch.setattr(sparkgap, "_file_audio_t", 0.0)

    streamed: list[tuple] = []
    monkeypatch.setattr(
        sparkgap,
        "_gui_feed",
        SimpleNamespace(publish_stream=lambda *a, **kw: streamed.append((*a, kw.get("word_dur")))),
    )
    calls = {"decode_ready": 0}

    def fake_decode_ready(_h, win_samples, buf, max_res):
        calls["decode_ready"] += 1
        assert win_samples.value == 6000 and max_res.value >= 2
        for idx, rec in enumerate((_it3_record(7035000.0, 1.0, 1.3, 22.0, 9.5, 18.5, 20, b"K1ABC"),
                                   _it3_record(7038000.0, 2.0, 2.2, 14.0, 4.0, float("nan"), 18, b"CQ"))):
            ct.memmove(ct.addressof(buf) + idx * sparkgap.RESULT_SIZE, rec, sparkgap.RESULT_SIZE)
        return 2

    def should_not_be_called(*_a, **_kw):
        raise AssertionError("itila3 _process_ready must not call itila2 Python envelope path")

    scanner = sparkgap._ItilaScanner.__new__(sparkgap._ItilaScanner)
    scanner._sc = SimpleNamespace(_h=ct.c_void_p(1), _lib=SimpleNamespace(itila_sc_decode_ready=fake_decode_ready),
                                  list_bins=should_not_be_called, ready_bins=should_not_be_called)
    scanner._window_samples = 6000
    scanner._window_sec = 30.0
    scanner._bins = {}
    scanner._closed = []
    scanner.valid_calls = {"K1ABC"}

    scanner._process_ready()

    assert calls["decode_ready"] == 1
    assert [(a[0], a[1], a[2]) for a in streamed] == [(pytest.approx(7035.0), "K1ABC", 20),
                                                      (pytest.approx(7038.0), "CQ", 18)]
    assert streamed[0][3] == pytest.approx(18.5) and streamed[1][3] == pytest.approx(14.0)   # NaN: the bin's SNR
    assert streamed[0][4] == pytest.approx(0.3) and streamed[1][4] == pytest.approx(0.2)     # word_dur = t1 - t0
    st = scanner._bins[7035000.0]
    assert st["snr500"] == pytest.approx(18.5) and scanner._bins[7038000.0]["snr500"] is None
    assert math.isfinite(st["c_seen"]) and st["c_seen"] > 1_000_000_000.0
    intent = st["pending"][0]
    assert intent.decoder == "itila3" and intent.window_text == "K1ABC" and intent.cost is None
    assert intent.decode == (pytest.approx(1.0), pytest.approx(1.3), pytest.approx(9.5))


def test_itila3_words_spot_through_spot_rule3_after_they_settle(monkeypatch) -> None:
    """A runner's two CQs, each a word at a time, through the record path into spot_rule3: the call spots once
    decoded twice (gate 3, a listed active call), after the settle time, with no window and no cost."""
    import ctypes as ct

    from spot_rule3 import SETTLE_S, StreamSpotRule

    _select_cw_decoder("itila3")
    monkeypatch.setattr(sparkgap, "_itila3_mode", 1)
    monkeypatch.setattr(sparkgap, "_snr_decoder", True)
    monkeypatch.setattr(sparkgap, "_spot_rule_on", True)
    monkeypatch.setattr(sparkgap, "_bin_liveness", False)
    monkeypatch.setattr(sparkgap, "_gui_feed", None)

    scanner = sparkgap._ItilaScanner.__new__(sparkgap._ItilaScanner)
    scanner._sc = None
    scanner._bins = {}
    scanner._closed = []
    scanner.valid_calls = {"N3RD"}
    rule = StreamSpotRule(shape=lambda _c: "active", listed=lambda c: c == "N3RD", qualifiers=frozenset({"CWT"}))

    def word(text: str, t0: float, now: float) -> list[tuple[str, float]]:
        buf = ct.create_string_buffer(_it3_record(7032000.0, t0, t0 + 0.3, 22.0, 8.0, 18.0, 32, text.encode()),
                                      sparkgap.RESULT_SIZE)
        sparkgap._route_c_results(buf, 1, [scanner], scanner.valid_calls, 0, now)
        it = scanner._bins[7032000.0]["pending"].pop()
        t0_, t1_, bf = it.decode
        rule.feed_decode(it.bin_seq, it.freq_khz, it.window_text, now, t0_, t1_, it.snr_db, it.snr500, it.wpm, bf)
        return rule.end_pass()

    t = 100.0
    for w in ("CQ", "CWT", "N3RD"):
        assert word(w, t - 100.0, t) == []
        t += 0.4
    t += 2.0                                       # the runner listens: a new over
    for w in ("CQ", "CWT", "N3RD"):
        assert word(w, t - 100.0, t) == []         # read twice now, held until it settles
        t += 0.4
    assert word("TU", t - 100.0 + SETTLE_S, t + SETTLE_S) == [("N3RD", pytest.approx(7032.0))]


def test_itila3_notched_freqs_excluded(monkeypatch, tmp_path):
    """Phase 4b: itila3 scanner registers in-band NotchedFreqs.txt ranges via exclude(), with
    spot_rule_notched_freqs on."""
    nfile = tmp_path / "NotchedFreqs.txt"
    nfile.write_text("3573-3576\n7074-7077\n14074-14077\n", encoding="utf-8")
    monkeypatch.setattr(sparkgap, "_itila3_mode", True)
    monkeypatch.setattr(sparkgap, "_itila3_notch", True)
    monkeypatch.setattr(sparkgap, "_config_path", str(tmp_path / "sparkgap.json"))

    excluded = []

    class FakeSc:
        def exclude(self, lo_hz, hi_hz, hold_sec):
            excluded.append((lo_hz, hi_hz, hold_sec))

    monkeypatch.setattr(sparkgap, "_get_itila_scanner", lambda *a, **kw: FakeSc())
    sc = sparkgap._ItilaScanner(
        sample_rate=96000,
        center_khz=7038.0,
        band_min_khz=7000.0,
        band_max_khz=7080.0,
    )
    assert sc._c_decode is True
    assert len(excluded) == 1
    assert excluded[0][0] == pytest.approx(7074000.0)
    assert excluded[0][1] == pytest.approx(7077000.0)
    assert excluded[0][2] >= 1e6


def test_itila3_zero_spin_pool_and_sleep_wake():
    """Phase 4a/4c: multi-thread zero-spin pthread pool decodes CW and survives silence sleep/wake."""
    import ctypes as ct
    import math
    import os
    import numpy as np

    lib_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "libitila3_scanner.so")
    if not os.path.exists(lib_path):
        pytest.skip("libitila3_scanner.so not built")
    lib = ct.CDLL(lib_path)
    lib.itila_sc_create.restype = ct.c_void_p
    lib.itila_sc_create.argtypes = [
        ct.c_int, ct.c_double, ct.c_int, ct.c_double, ct.c_int, ct.c_int,
        ct.c_double, ct.c_double, ct.c_double,
        ct.POINTER(ct.c_double), ct.c_int, ct.POINTER(ct.c_double),
    ]
    lib.itila_sc_free.argtypes = [ct.c_void_p]
    lib.itila_sc_set_decode_threads.argtypes = [ct.c_void_p, ct.c_int]
    lib.itila_sc_set_threads.argtypes = [ct.c_void_p, ct.c_int]
    lib.itila_sc_feed_iq.argtypes = [
        ct.c_void_p, ct.POINTER(ct.c_double), ct.POINTER(ct.c_double), ct.c_int,
    ]
    lib.itila_sc_decode_ready.argtypes = [ct.c_void_p, ct.c_int, ct.c_void_p, ct.c_int]
    lib.itila_sc_decode_ready.restype = ct.c_int

    sr = 96000
    center = 7038000.0
    sc = lib.itila_sc_create(sr, center, 32, 10.0, 6000, 4096, 50.0, 7000000.0, 7075000.0, None, 0, None)
    assert sc
    try:
        lib.itila_sc_set_decode_threads(sc, 4)
        lib.itila_sc_set_threads(sc, 2)

        # Build 25 WPM Morse envelope for "CQ DE K1ABC  " repeated
        morse = {
            "C": "-.-.", "Q": "--.-", "D": "-..", "E": ".",
            "K": "-.-", "1": ".----", "A": ".-", "B": "-...",
        }
        dit_s = 1.2 / 25.0
        dit_n = int(round(dit_s * sr))
        env = []
        for ch in "CQ DE K1ABC CQ DE K1ABC ":
            if ch == " ":
                env.extend([0.0] * (4 * dit_n))
                continue
            for el in morse[ch]:
                env.extend([1.0] * ((3 if el == "-" else 1) * dit_n))
                env.extend([0.0] * dit_n)
            env.extend([0.0] * (2 * dit_n))
        env_arr = np.array(env, dtype=np.float64)
        # 1st burst (~7 s) + 27 s silence (triggers O(1) sleep!) + 2nd burst (~7 s)
        quiet = np.zeros(int(27.0 * sr), dtype=np.float64)
        full_env = np.concatenate([env_arr, quiet, env_arr, np.zeros(int(2.5 * sr))])

        rng = np.random.default_rng(7)
        freqs = [-12000.0, -4000.0, 4000.0, 12000.0]
        blk = 4800
        resbuf = (ct.c_char * (sparkgap.RESULT_SIZE * 64))()
        decoded_by_freq = {}
        phase = [0.0] * len(freqs)
        for pos in range(0, len(full_env), blk):
            e = full_env[pos:pos + blk]
            n = len(e)
            re = rng.normal(0.0, 0.015, n)
            im = rng.normal(0.0, 0.015, n)
            t = np.arange(n, dtype=np.float64)
            for idx, df in enumerate(freqs):
                ang = phase[idx] + 2.0 * math.pi * df / sr * t
                re += 0.25 * e * np.cos(ang)
                im += 0.25 * e * np.sin(ang)
                phase[idx] = (phase[idx] + 2.0 * math.pi * df / sr * n) % (2.0 * math.pi)
            re = np.ascontiguousarray(re, dtype=np.float64)
            im = np.ascontiguousarray(im, dtype=np.float64)
            lib.itila_sc_feed_iq(sc, re.ctypes.data_as(ct.POINTER(ct.c_double)),
                                 im.ctypes.data_as(ct.POINTER(ct.c_double)), n)
            nr = lib.itila_sc_decode_ready(sc, 6000, resbuf, 64)
            raw = bytes(resbuf)
            for k in range(nr):
                off = k * sparkgap.RESULT_SIZE
                f_hz, *_, txt = sparkgap._it3_word(raw, off)       # one committed word a record
                if txt:
                    key = round(f_hz / 1000.0)
                    decoded_by_freq[key] = (decoded_by_freq.get(key, "") + " " + txt).strip()

        # All 4 signal frequencies (7026, 7034, 7042, 7050 kHz) must decode K1ABC
        # both before AND after the 27 s O(1) sleep (4 total sent -> >= 3 decoded).
        for target in (7026, 7034, 7042, 7050):
            txt = decoded_by_freq.get(target, "")
            assert txt.count("K1ABC") >= 3, f"freq {target} kHz decoded: {txt!r}"
    finally:
        lib.itila_sc_free(sc)


def test_itila3_silences_itila2_scanner_hooks(monkeypatch):
    """Phase 5 (#6): itila2-only scanner hooks (afc/tone_lock) never reach an itila3 scanner, and an itila3 node's
    start passes them off; itila2_fold_mask is supported by libitila3_scanner.so. Since #277 the process switches
    keep their values (a role "dcw" scanner beside itila3 takes them), and the itila3 scanner refuses them itself."""
    import inspect
    monkeypatch.setattr(sparkgap, "_itila3_mode", True)
    src = inspect.getsource(sparkgap._get_itila_scanner)
    assert "if _afc and not it3:" in src and "_tone_lock_hz > 0.0 and not it3" in src
    run = inspect.getsource(sparkgap.SparkGap) + inspect.getsource(sparkgap.run_file_mode)
    assert "!= 'itila3')   # itila3 has no AFC" in run and "0 if self.cfg.get('cw_decoder') == 'itila3' else" in run
    assert sparkgap._select_fold_mask(True) is True
    sparkgap._select_fold_mask(False)


def test_itila3_fold_mask_decodes_and_locks_after_feed():
    """itila3_scanner.c: itila_sc_set_fold toggles only before first IQ and decodes CW cleanly."""
    import ctypes as ct
    import math
    import os
    import numpy as np

    lib_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "libitila3_scanner.so")
    if not os.path.exists(lib_path):
        pytest.skip("libitila3_scanner.so not built")
    lib = ct.CDLL(lib_path)
    lib.itila_sc_create.restype = ct.c_void_p
    lib.itila_sc_create.argtypes = [
        ct.c_int, ct.c_double, ct.c_int, ct.c_double, ct.c_int, ct.c_int,
        ct.c_double, ct.c_double, ct.c_double,
        ct.POINTER(ct.c_double), ct.c_int, ct.POINTER(ct.c_double),
    ]
    lib.itila_sc_free.argtypes = [ct.c_void_p]
    lib.itila_sc_set_fold.restype = ct.c_int
    lib.itila_sc_set_fold.argtypes = [ct.c_void_p, ct.c_int]
    lib.itila_sc_feed_iq.argtypes = [
        ct.c_void_p, ct.POINTER(ct.c_double), ct.POINTER(ct.c_double), ct.c_int,
    ]
    lib.itila_sc_decode_ready.argtypes = [ct.c_void_p, ct.c_int, ct.c_void_p, ct.c_int]
    lib.itila_sc_decode_ready.restype = ct.c_int
    lib.itila_sc_env_drops.restype = ct.c_ulonglong
    lib.itila_sc_env_drops.argtypes = [ct.c_void_p]

    sr = 96_000
    center = 14_038_000.0
    sc = lib.itila_sc_create(sr, center, 32, 10.0, 6000, 4096, 50.0, 14_000_000.0, 14_075_000.0, None, 0, None)
    assert sc
    try:
        assert lib.itila_sc_set_fold(sc, 1) == 1
        assert lib.itila_sc_set_fold(sc, 0) == 0
        assert lib.itila_sc_set_fold(sc, 1) == 1

        morse = {
            "C": "-.-.", "Q": "--.-", "D": "-..", "E": ".",
            "K": "-.-", "1": ".----", "A": ".-", "B": "-...",
        }
        dit_n = int(round(1.2 / 25.0 * sr))
        env = []
        for ch in "CQ DE K1ABC CQ DE K1ABC ":
            if ch == " ":
                env.extend([0.0] * (4 * dit_n))
                continue
            for el in morse[ch]:
                env.extend([1.0] * ((3 if el == "-" else 1) * dit_n))
                env.extend([0.0] * dit_n)
            env.extend([0.0] * (2 * dit_n))
        full_env = np.concatenate([
            np.zeros(int(0.5 * sr), dtype=np.float64),
            np.array(env, dtype=np.float64),
            np.zeros(int(2.5 * sr), dtype=np.float64),
        ])
        rng = np.random.default_rng(11)
        blk = 4800
        resbuf = (ct.c_char * (sparkgap.RESULT_SIZE * 64))()
        words = []
        ph = 0.0
        df = 6000.0
        for pos in range(0, len(full_env), blk):
            e = full_env[pos:pos + blk]
            n = len(e)
            t = np.arange(n, dtype=np.float64)
            ang = ph + 2.0 * math.pi * df / sr * t
            re = np.ascontiguousarray(rng.normal(0.0, 0.015, n) + 0.25 * e * np.cos(ang), dtype=np.float64)
            im = np.ascontiguousarray(rng.normal(0.0, 0.015, n) + 0.25 * e * np.sin(ang), dtype=np.float64)
            ph = (ph + 2.0 * math.pi * df / sr * n) % (2.0 * math.pi)
            lib.itila_sc_feed_iq(sc, re.ctypes.data_as(ct.POINTER(ct.c_double)),
                                 im.ctypes.data_as(ct.POINTER(ct.c_double)), n)
            if pos == 0:
                assert lib.itila_sc_set_fold(sc, 0) == 1
            nr = lib.itila_sc_decode_ready(sc, 6000, resbuf, 64)
            raw = bytes(resbuf)
            for k in range(nr):
                _, *_, txt = sparkgap._it3_word(raw, k * sparkgap.RESULT_SIZE)
                if txt:
                    words.append(txt)
        assert words.count("K1ABC") >= 2, f"folded decode words: {words!r}"
        assert lib.itila_sc_env_drops(sc) == 0
    finally:
        lib.itila_sc_free(sc)



def test_itila3_notched_freqs_decode_with_the_filter_off(monkeypatch):
    """spot_rule_notched_freqs off: NotchedFreqs.txt's frequencies spawn bins, as with itila2."""
    excluded = []

    class FakeSc:
        def exclude(self, lo_hz, hi_hz, hold_sec):
            excluded.append((lo_hz, hi_hz))

    monkeypatch.setattr(sparkgap, "_itila3_mode", True)
    monkeypatch.setattr(sparkgap, "_get_itila_scanner", lambda *a, **kw: FakeSc())
    sparkgap._select_deepcw({"cw_decoder": "itila3"})
    try:
        assert sparkgap._itila3_notch is False
        sparkgap._ItilaScanner(sample_rate=96000, center_khz=7038.0, band_min_khz=7000.0, band_max_khz=7080.0)
        assert excluded == []
    finally:
        sparkgap._select_deepcw({})


def test_clip_keep_scp_lists_only_master_scp_stations(tmp_path) -> None:
    """spot_rule_clip_keep_scp: K0S (a clip of K0SF many skimmers share, on the known call list) is no station of its
    own; off, the known call list still vouches for it."""
    import types

    import sparkgap
    scp = tmp_path / "MASTER.SCP"
    scp.write_text("K0SF\nSP3H\n")
    tracker = types.SimpleNamespace(valid_calls={"K0S", "K0SF", "SP3H"})
    keep_off = sparkgap._clip_keep({"master_scp": str(scp)}, tracker)
    keep_on = sparkgap._clip_keep({"master_scp": str(scp), "spot_rule_clip_keep_scp": True}, tracker)
    assert keep_off("K0S") and keep_off("SP3H")
    assert not keep_on("K0S") and keep_on("SP3H") and keep_on("K0SF")
