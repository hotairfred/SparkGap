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


def test_itila3_process_ready_routes_through_c_decode_and_keeps_snr500(monkeypatch) -> None:
    """Live Flex and default file mode call _process_ready(); in itila3 mode it must
    call itila_sc_decode_ready() (never libitila2.so) and preserve snr500."""
    import ctypes as ct
    import math
    import struct
    from types import SimpleNamespace

    _select_cw_decoder("itila3")
    monkeypatch.setattr(sparkgap, "_itila3_mode", 1)
    monkeypatch.setattr(sparkgap, "_snr_decoder", True)
    monkeypatch.setattr(sparkgap, "_spot_rule_on", True)
    monkeypatch.setattr(sparkgap, "_file_audio_t", 0.0)

    published: list[tuple] = []
    monkeypatch.setattr(sparkgap, "_gui_feed",
                        SimpleNamespace(publish_window=lambda *a: published.append(a)))

    calls = {"decode_ready": 0}

    def fake_decode_ready(_h, win_samples, buf, max_res):
        calls["decode_ready"] += 1
        assert win_samples.value == 6000
        assert max_res.value >= 2
        # Pack two ScDecodeResult structs (304 bytes each):
        # 0: valid snr500 (18.5 dB), 1: NaN snr500 (fallback to scanner snr 14.0 dB)
        for idx, (f_hz, snr, wpm, snr500, text) in enumerate((
            (7035000.0, 22.0, 20, 18.5, b"CQ TEST WX7V WX7V"),
            (7038000.0, 14.0, 18, float("nan"), b"CQ K1USN"),
        )):
            rec = bytearray(sparkgap.RESULT_SIZE)
            struct.pack_into("<ddif", rec, 0, f_hz, snr, wpm, snr500)
            rec[24:24 + len(text)] = text
            struct.pack_into("<d", rec, 280, 0.10)
            ct.memmove(ct.addressof(buf) + idx * sparkgap.RESULT_SIZE, bytes(rec), sparkgap.RESULT_SIZE)
        return 2

    def should_not_be_called(*_a, **_kw):
        raise AssertionError("itila3 _process_ready must not call itila2 Python envelope path")

    scanner = sparkgap._ItilaScanner.__new__(sparkgap._ItilaScanner)
    scanner._sc = SimpleNamespace(
        _h=ct.c_void_p(1),
        _lib=SimpleNamespace(itila_sc_decode_ready=fake_decode_ready),
        list_bins=should_not_be_called,
        ready_bins=should_not_be_called,
    )
    scanner._window_samples = 6000
    scanner._window_sec = 30.0
    scanner._bins = {}
    scanner._closed = []
    scanner.valid_calls = {"WX7V", "K1USN"}
    scanner.gate_timing_cost = False
    scanner.timing_cost_max = 30.0

    scanner._process_ready()

    assert calls["decode_ready"] == 1
    assert len(published) == 2
    # Result 0 keeps snr500 = 18.5
    assert published[0][0] == pytest.approx(7035.0)
    assert published[0][1] == "CQ TEST WX7V WX7V"
    assert published[0][3] == pytest.approx(18.5)
    assert published[0][4] == pytest.approx(0.10)
    # Result 1 has NaN snr500 -> falls back to scanner snr = 14.0 (never None)
    assert published[1][0] == pytest.approx(7038.0)
    assert published[1][3] == pytest.approx(14.0)
    assert scanner._bins[7035000.0]["snr500"] == pytest.approx(18.5)
    assert scanner._bins[7038000.0]["snr500"] is None
    assert math.isfinite(scanner._bins[7035000.0]["c_seen"])
    assert scanner._bins[7035000.0]["c_seen"] > 1_000_000_000.0


def test_itila3_streaming_slot_spots_immediately_in_gate_rule(monkeypatch) -> None:
    """Phase 3: streaming committed words coalesce into one logical window_id with strictly
    decreasing cost so GateSpotRule spots immediately on the second CQ without waiting 30 s."""
    import ctypes as ct
    import struct
    from types import SimpleNamespace
    from spot_rule2 import GateSpotRule

    _select_cw_decoder("itila3")
    monkeypatch.setattr(sparkgap, "_itila3_mode", 1)
    monkeypatch.setattr(sparkgap, "_snr_decoder", True)
    monkeypatch.setattr(sparkgap, "_spot_rule_on", True)
    monkeypatch.setattr(sparkgap, "_bin_liveness", False)

    streamed: list[tuple] = []
    monkeypatch.setattr(sparkgap, "_gui_feed",
                        SimpleNamespace(publish_stream=lambda *a: streamed.append(a)))

    scanner = sparkgap._ItilaScanner.__new__(sparkgap._ItilaScanner)
    scanner._sc = None
    scanner._bins = {}
    scanner._closed = []
    scanner.valid_calls = {"N3RD"}
    scanner.gate_timing_cost = False
    scanner.timing_cost_max = 30.0

    rule = GateSpotRule(
        shape=lambda _c: "active",
        listed=lambda c: c == "N3RD",
        qualifiers=frozenset({"CWT"}),
        apart_db=6.0,
        freq_owner=True,
    )

    def feed_delta(text: str, wdb: list[int], t_now: float):
        buf = ct.create_string_buffer(sparkgap.RESULT_SIZE)
        rec = bytearray(sparkgap.RESULT_SIZE)
        struct.pack_into("<ddif", rec, 0, 7032000.0, 22.0, 32, 18.0)
        btxt = text.encode("ascii")
        rec[24:24 + len(btxt)] = btxt
        struct.pack_into("<dB", rec, 280, 0.10, len(wdb))
        for j, v in enumerate(wdb):
            struct.pack_into("<b", rec, 289 + j, v)
        ct.memmove(ct.addressof(buf), bytes(rec), sparkgap.RESULT_SIZE)
        sparkgap._route_c_results(buf, 1, [scanner], scanner.valid_calls, next(sparkgap._window_seq), t_now)
        intent = scanner._bins[7032000.0]["pending"].pop()
        wid = rule.window_id(intent.bin_seq, intent.window_id, t_now)
        rule.feed(wid, intent.freq_khz, intent.window_text, t_now,
                  snr=intent.snr_db, report=intent.snr500, cost=intent.cost, word_snr=intent.word_snr)
        return intent, rule.end_pass()

    # t = 100.0 s: first CQ CWT N3RD -> 1 read (held)
    i1, s1 = feed_delta("CQ CWT N3RD", [18, 18, 18], 100.0)
    assert s1 == []
    # t = 103.0 s: second CQ CWT N3RD -> same logical window_id, lower cost, spots IMMEDIATELY!
    i2, s2 = feed_delta("CQ CWT N3RD", [19, 19, 19], 103.0)
    assert i2.window_id == i1.window_id
    assert i2.cost < i1.cost
    assert i2.window_text == "CQ CWT N3RD CQ CWT N3RD"
    assert s2 == [("N3RD", pytest.approx(7032.0))]
    # t = 109.5 s: >= 5 s pause rolls over to a fresh logical window_id
    i3, _ = feed_delta("TU N3RD", [18, 18], 109.5)
    assert i3.window_id != i2.window_id
    assert i3.window_text == "TU N3RD"
    # Unified GUI stream received only the 3 delta commits
    assert [x[1] for x in streamed] == ["CQ CWT N3RD", "CQ CWT N3RD", "TU N3RD"]


def test_itila3_notched_freqs_excluded(monkeypatch, tmp_path):
    """Phase 4b: itila3 scanner registers in-band NotchedFreqs.txt ranges via exclude()."""
    nfile = tmp_path / "NotchedFreqs.txt"
    nfile.write_text("3573-3576\n7074-7077\n14074-14077\n", encoding="utf-8")
    monkeypatch.setattr(sparkgap, "_itila3_mode", True)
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
    import struct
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

        # Build 25 WPM Morse envelope for "CQ DE WX7V  " repeated
        morse = {
            "C": "-.-.", "Q": "--.-", "D": "-..", "E": ".",
            "W": ".--", "X": "-..-", "7": "--...", "V": "...-",
        }
        dit_s = 1.2 / 25.0
        dit_n = int(round(dit_s * sr))
        env = []
        for ch in "CQ DE WX7V CQ DE WX7V ":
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
                f_hz = struct.unpack_from("<d", raw, off)[0]
                txt = raw[off + 24:off + 280].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
                if txt:
                    key = round(f_hz / 1000.0)
                    decoded_by_freq[key] = (decoded_by_freq.get(key, "") + " " + txt).strip()

        # All 4 signal frequencies (7026, 7034, 7042, 7050 kHz) must decode WX7V
        # both before AND after the 27 s O(1) sleep (4 total sent -> >= 3 decoded).
        for target in (7026, 7034, 7042, 7050):
            txt = decoded_by_freq.get(target, "")
            assert txt.count("WX7V") >= 3, f"freq {target} kHz decoded: {txt!r}"
    finally:
        lib.itila_sc_free(sc)


def test_itila3_silences_itila2_scanner_hooks(monkeypatch):
    """Phase 5 (#6): itila2-only scanner hooks (afc/fold/tone_lock) are silent no-ops in itila3 mode."""
    monkeypatch.setattr(sparkgap, "_itila3_mode", True)
    assert sparkgap._select_afc(True) is False
    assert sparkgap._select_fold_mask(True) is False
    assert sparkgap._select_tone_lock(8.0) == 0.0
