"""A scanner's role: itila3 or DeepCW for one band whatever the process's cw_decoder (the base of a streaming
chorus); no role, exactly as before."""
import ctypes

import pytest

import sparkgap


class _FakeSc:
    def exclude(self, lo_hz, hi_hz, hold_sec):
        pass


def _scanner(monkeypatch, process_itila3, role):
    seen = {}

    def fake(*a, **kw):
        seen.update(kw)
        it3 = (kw.get("role") == "itila3") if kw.get("role") else process_itila3
        return _FakeSc() if it3 else None          # no itila2 scanner here: its decoder set-up is not under test
    monkeypatch.setattr(sparkgap, "_itila3_mode", process_itila3)
    monkeypatch.setattr(sparkgap, "_get_itila_scanner", fake)
    monkeypatch.setattr(sparkgap, "_get_itila_lib", lambda role=None: None)   # loads no decoder library
    sc = sparkgap._ItilaScanner(sample_rate=96000, center_khz=7038.0, band_min_khz=7000.0, band_max_khz=7080.0,
                                role=role)
    return sc, seen


def test_no_role_follows_the_process_as_before(monkeypatch) -> None:
    sc, seen = _scanner(monkeypatch, False, None)
    assert sc._it3 is False and "role" not in seen
    sc, seen = _scanner(monkeypatch, True, None)
    assert sc._it3 is True and sc._c_decode is True and "role" not in seen


def test_an_itila3_scanner_in_an_itila2_process(monkeypatch) -> None:
    sc, seen = _scanner(monkeypatch, False, "itila3")
    assert sc._it3 is True and sc._c_decode is True and seen["role"] == "itila3"


def test_a_deepcw_scanner_in_an_itila3_process(monkeypatch) -> None:
    sc, seen = _scanner(monkeypatch, True, "dcw")
    assert sc._it3 is False and seen["role"] == "dcw"


@pytest.mark.parametrize("role, lib", [("itila3", "./libitila3_scanner.so"), ("dcw", "./libitila2_scanner.so")])
def test_the_role_picks_the_library(monkeypatch, role, lib) -> None:
    opened = []

    def cdll(path, *a, **kw):
        opened.append(path)
        raise OSError("not loaded in this test")
    monkeypatch.setattr(ctypes, "CDLL", cdll)
    monkeypatch.setattr(sparkgap, "_scanner_lib_path", "./libitila_scanner.so")
    assert sparkgap._get_itila_scanner(96000, 7038000.0, 80, 12.0, 12000, 4096, 50.0, 7000000.0, 7080000.0,
                                       None, None, role=role) is None
    assert opened == [lib]


def test_no_role_opens_the_process_library(monkeypatch) -> None:
    opened = []

    def cdll(path, *a, **kw):
        opened.append(path)
        raise OSError("not loaded in this test")
    monkeypatch.setattr(ctypes, "CDLL", cdll)
    monkeypatch.setattr(sparkgap, "_scanner_lib_path", "./libitila2_scanner.so")
    assert sparkgap._get_itila_scanner(96000, 7038000.0, 80, 12.0, 12000, 4096, 50.0, 7000000.0, 7080000.0,
                                       None, None) is None
    assert opened == ["./libitila2_scanner.so"]


def test_one_scanners_results_are_read_by_its_own_role(monkeypatch) -> None:
    """File mode hands _route_c_results one scanner: an itila3 scanner's records are words, in any process."""
    words = []
    monkeypatch.setattr(sparkgap, "_itila3_mode", False)
    monkeypatch.setattr(sparkgap, "_route_it3_words", lambda buf, n, scanners, valid, now: words.append(n))

    class Sc:
        _it3 = True
    sparkgap._route_c_results(None, 3, [Sc()], set(), 1, 0.0)
    assert words == [3]


def test_a_deepcw_scanner_gets_itila2s_decoder_library_in_an_itila3_process(monkeypatch) -> None:
    """Under itila3 the process has no itila decoder library (it decodes in its scanner); a role "dcw" scanner still
    needs itila2's to decode its windows, which is where DeepCW runs."""
    opened = []
    monkeypatch.setattr(sparkgap, "_itila3_mode", True)
    monkeypatch.setattr(sparkgap, "_itila_lib_dcw", None)
    monkeypatch.setattr(sparkgap, "_load_itila_lib", lambda path: opened.append(path) or object())
    assert sparkgap._get_itila_lib() is None
    assert sparkgap._get_itila_lib("dcw") is not None and opened == ["./libitila2.so"]
    sparkgap._get_itila_lib("dcw")
    assert opened == ["./libitila2.so"]                       # cached


def test_tone_lock_and_afc_are_kept_for_itila2_scanners_in_an_itila3_process(monkeypatch) -> None:
    """The process switches no longer force them off under itila3 (an itila3 scanner refuses them itself), so a
    "dcw" scanner beside itila3 runs with the config's tone lock, as WF8Z-1's DeepCW does (Chris, #277: 52 of 84
    windows read differently without it)."""
    monkeypatch.setattr(sparkgap, "_itila3_mode", True)
    try:
        assert sparkgap._select_tone_lock(8) == 8.0
        assert sparkgap._select_afc(True) is True
    finally:
        sparkgap._select_tone_lock(0)
        sparkgap._select_afc(False)


def test_a_scanners_deepcw_mode_is_its_own(monkeypatch) -> None:
    """Chris's trap on #277: the process's _dcw4_on was set by the last DeepCW scanner opened, so a chorus scanner
    (mode 2) beside a "dcw" one (mode 1) took the wrong branch. The window path reads the scanner's own mode."""
    import inspect
    src = inspect.getsource(sparkgap._ItilaScanner)
    assert "dcw4 = getattr(self._sc, 'dcw4', _dcw4_on)" in src and "if dcw4 == 1:" in src
