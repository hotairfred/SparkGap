"""itila3: when a bin closes: a minute after its last word, two on one station, or junk copy."""

import ctypes as ct
import math
from pathlib import Path

import numpy as np
import pytest

import sparkgap
from tests.test_itila3_gaps import MORSE

LIB = Path(__file__).resolve().parent.parent / "libitila3_scanner.so"
SR = 48_000
CENTER_HZ = 7_038_000.0
TONE_HZ = 2_000.0
STEP_HZ = 77.0  # the station moves past a bin's 75 Hz, inside its filter: a second bin opens
MOVE_S = 10.0
BLK = 4_800


def _key(text: str, secs: float, dit_s: float = 0.05) -> np.ndarray:
    """text sent over and over, 0 or 1 a sample."""
    units: list[int] = []
    for word in text.split():
        for ch in word:
            for el in MORSE[ch]:
                units += [1] * (1 if el == "." else 3) + [0]
            units += [0, 0]
        units += [0] * 4
    return np.resize(np.repeat(np.array(units, float), int(dit_s * SR)), int(secs * SR))


def _run(
    signals: list[tuple[np.ndarray, np.ndarray]],
    live_hz: float | None = None,
    feed: int = BLK,
    clear_s: float = 0.0,
    count: str = "itila3_sc_dup_closed",
    printed: list[str] | None = None,
    pane: list[str] | None = None,
) -> tuple[list[list[float]], int]:
    """Decode signals (keying, tone a sample): bins open at each second, and count at the end."""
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
    lib.itila_sc_list_bins.argtypes = [ct.c_void_p, d, ct.c_int]
    lib.itila_sc_tap_open.argtypes = [ct.c_void_p, ct.c_double]
    lib.itila_sc_tap_restart.argtypes = [ct.c_void_p]
    c, ci = ct.c_char_p, ct.c_int
    lib.itila_sc_tap_take.argtypes = [ct.c_void_p, c, ci, c, ci, ct.POINTER(ci)]
    copy, live, wpm = ct.create_string_buffer(4_096), ct.create_string_buffer(256), ci()
    closings = lib[count]
    closings.restype = ct.c_ulonglong
    closings.argtypes = [ct.c_void_p]
    sc = lib.itila_sc_create(SR, CENTER_HZ, 32, 20.0, 6_000, 4_096, 50.0,
                             CENTER_HZ + 1_000.0, CENTER_HZ + 3_000.0, None, 0, None)
    assert sc
    rng = np.random.default_rng(5)
    res = (ct.c_char * (sparkgap.RESULT_SIZE * 64))()
    f = (ct.c_double * 32)()
    phase = [np.cumsum(tone) * 2 * math.pi / SR for _, tone in signals]
    open_at: list[list[float]] = []
    try:
        for pos in range(0, len(signals[0][0]) - BLK + 1, BLK):
            z = math.sqrt(1e-5 / 2) * (rng.standard_normal(BLK) + 1j * rng.standard_normal(BLK))
            for (key, _), ph in zip(signals, phase, strict=True):
                z = z + 0.05 * key[pos:pos + BLK] * np.exp(1j * ph[pos:pos + BLK])
            i, q = np.ascontiguousarray(z.real), np.ascontiguousarray(z.imag)
            for at in range(0, BLK, feed):
                a, b = i[at:at + feed], q[at:at + feed]
                lib.itila_sc_feed_iq(sc, a.ctypes.data_as(d), b.ctypes.data_as(d), len(a))
            n = lib.itila_sc_decode_ready(sc, 6_000, res, 64)
            if printed is not None:
                printed += [sparkgap._it3_word(res, k * sparkgap.RESULT_SIZE)[-1] for k in range(n)]
            if pane is not None:
                lib.itila_sc_tap_take(sc, copy, 4_096, live, 256, ct.byref(wpm))
                pane += copy.value.decode().split()
            if live_hz is not None and pos == int(MOVE_S + 5) * SR:
                lib.itila_sc_tap_open(sc, CENTER_HZ + live_hz)
            if clear_s and pos == int(clear_s) * SR:
                assert lib.itila_sc_tap_restart(sc) == 1
            if (pos + BLK) % SR == 0:
                open_at.append(
                    sorted(f[k] - CENTER_HZ for k in range(lib.itila_sc_list_bins(sc, f, 32)))
                )
        return open_at, closings(sc)
    finally:
        lib.itila_sc_free(sc)


def _moving(secs: float, step_hz: float = STEP_HZ) -> tuple[np.ndarray, np.ndarray]:
    t = np.arange(int(secs * SR)) / SR
    return _key("CQ TEST K7AB K7AB", secs), np.where(t < MOVE_S, TONE_HZ, TONE_HZ + step_hz)


def test_two_bins_on_one_station_become_one_and_stay_one() -> None:
    open_at, closed = _run([_moving(90.0)])
    assert max(len(b) for b in open_at) == 2
    assert closed == 1
    assert [len(b) for b in open_at[-15:]] == [1] * 15
    assert abs(open_at[-1][0] - (TONE_HZ + STEP_HZ)) < 20.0  # the one on the tone


def test_the_bin_in_the_live_pane_is_not_closed() -> None:
    open_at, _ = _run([_moving(90.0)], live_hz=TONE_HZ)
    assert min(open_at[-1]) == pytest.approx(TONE_HZ, abs=20.0)


def test_two_stations_side_by_side_keep_their_bins() -> None:
    secs = 75.0
    n = int(secs * SR)
    open_at, closed = _run([
        (_key("CQ TEST K7AB K7AB", secs), np.full(n, TONE_HZ)),
        (_key("W1XYZ DE N4QRP UR 5NN 5NN IN VA", secs, 0.06), np.full(n, TONE_HZ + 110.0)),
    ])
    assert closed == 0
    assert len(open_at[-1]) == 2


@pytest.mark.parametrize("feed", [BLK, 7])  # 7 samples: not whole 12 kHz samples
def test_a_bin_closes_a_minute_after_its_last_word(feed: int) -> None:
    secs, sent = 110.0, 30.0
    key = _key("CQ TEST K7AB K7AB", secs)
    key[int(sent * SR):] = 0.0
    open_at, _ = _run([(key, np.full(len(key), TONE_HZ))], feed=feed)
    assert len(open_at[int(sent) + 50]) == 1
    assert open_at[-1] == []


def test_a_bin_with_text_stays_open_past_five_minutes() -> None:
    secs = 320.0
    key = _key("CQ TEST K7AB K7AB", secs)
    open_at, _ = _run([(key, np.full(len(key), TONE_HZ))])
    first = open_at[5]
    assert len(first) == 1
    assert all(b == first for b in open_at[5:])


def test_a_silent_bin_in_the_live_pane_stays_open() -> None:
    secs, sent = 110.0, 30.0
    key = _key("CQ TEST K7AB K7AB", secs)
    key[int(sent * SR):] = 0.0
    open_at, _ = _run([(key, np.full(len(key), TONE_HZ))], live_hz=TONE_HZ, clear_s=100.0)
    assert all(len(b) == 1 for b in open_at[20:])  # through a Clear, too


def test_the_closed_spot_waits_for_the_kept_station_to_stop() -> None:
    """The station moves and its first bin closes: no bin reopens there until the station stops."""
    secs, closed_by, stop = 170.0, 100.0, 130.0
    n = int(secs * SR)
    key = _key("CQ TEST K7AB K7AB", secs)
    key[int(stop * SR):] = 0.0
    tone = np.full(n, TONE_HZ + STEP_HZ)
    tone[:10 * SR] = TONE_HZ
    old_spot = 0.3 * key  # its skirt at the closed spot, keyed with it
    old_spot[:int(closed_by * SR)] = 0.0
    later = _key("W1XYZ DE N4QRP", secs)
    later[:int((stop + 5) * SR)] = 0.0
    open_at, _ = _run([(key, tone), (old_spot + later, np.full(n, TONE_HZ))])
    assert [len(b) for b in open_at[int(closed_by):int(stop)]] == [1] * int(stop - closed_by)
    assert any(abs(f - TONE_HZ) < 20.0 for f in open_at[int(stop) + 15])


def test_a_slow_station_beside_a_fast_one_keeps_its_bin() -> None:
    secs = 200.0
    n = int(secs * SR)
    open_at, closed = _run([
        (_key("TU E5E TEST EE T IT A E5A 5NN A5", secs, 0.03), np.full(n, TONE_HZ)),
        (_key("K7AB", secs, 0.09) * 0.5, np.full(n, TONE_HZ + 120.0)),
    ])
    assert closed == 0
    assert len(open_at[-1]) == 2


JUNK = "itila3_sc_junk_closed"


@pytest.mark.parametrize("text", ["5 H5 S5 HH I5 5S", "0 T0 M0 00 OT MO"])  # all dits, all dahs
def test_a_bin_that_copies_junk_closes_and_waits(text: str) -> None:
    secs = 60.0
    key = _key(text, secs)
    open_at, closed = _run([(key, np.full(len(key), TONE_HZ))], count=JUNK)
    shut = [s for s, b in enumerate(open_at) if s > 5 and not b]
    assert 1 <= closed <= 4
    assert shut[:12] == list(range(shut[0], shut[0] + 12))  # not reopened at once


def test_a_garbled_second_copy_closes_as_junk() -> None:
    open_at, closed = _run([_moving(90.0, 88.0)], count=JUNK)
    assert closed == 1
    assert [len(b) for b in open_at[-15:]] == [1] * 15
    assert abs(open_at[-1][0] - (TONE_HZ + 88.0)) < 20.0  # the one on the tone


def test_junk_in_the_live_pane_stays_open() -> None:
    secs = 60.0
    key = _key("CQ TEST K7AB K7AB", secs)
    key[20 * SR:] = _key("5 H5 S5 HH I5 5S", secs)[20 * SR:]
    open_at, closed = _run([(key, np.full(len(key), TONE_HZ))], live_hz=TONE_HZ, count=JUNK)
    assert closed == 0
    assert all(len(b) == 1 for b in open_at[5:])


@pytest.mark.parametrize(
    ("junk", "rough_hz"), [("5H5S5 HH5I5 55H5S", 0.0), ("5 H5 S5 HH I5 5S", 25.0)]
)
def test_junk_does_not_print_and_the_words_before_it_do(junk: str, rough_hz: float) -> None:
    """Long all-dit words, and short ones with no steady tone: neither the log nor the LIVE pane."""
    secs, sent = 60.0, 30
    key = _key("CQ TEST K7AB K7AB", secs)
    key[sent * SR:] = _key(junk, secs)[sent * SR:]
    tone = np.full(len(key), TONE_HZ)
    rough = np.random.default_rng(3).standard_normal(int(secs * 100)) * rough_hz
    tone[sent * SR:] += np.repeat(rough, SR // 100)[sent * SR:]
    printed: list[str] = []
    pane: list[str] = []
    _run([(key, tone)], live_hz=TONE_HZ, printed=printed, pane=pane)
    for words in (printed, pane):
        assert "K7AB" in words
        assert not [w for w in words if set(w) <= set("5HSI")]


@pytest.mark.parametrize("dit_s", [0.024, 0.048, 0.12])  # 50, 25 and 10 WPM
@pytest.mark.parametrize(
    "text", ["CQ TEST K7AB K7AB", "K5HI 5NN 05 TU TEST K5HI", "TT1 TT2 5NN TT3"]
)
def test_real_copy_is_never_junk(text: str, dit_s: float) -> None:
    secs = 60.0
    key = _key(text, secs, dit_s)
    open_at, closed = _run([(key, np.full(len(key), TONE_HZ))], count=JUNK)
    assert closed == 0
    assert len(open_at[8]) == 1
    assert all(b == open_at[8] for b in open_at[8:])


def test_a_bin_is_not_closed_in_the_middle_of_a_word() -> None:
    """The next over starts just before the minute is up, with one long slow word."""
    secs, sent, back = 125.0, 30.0, 84.0
    key = _key("CQ TEST K7AB K7AB", secs)
    key[int(sent * SR):] = 0.0
    word = _key("K7ABK7ABK7ABK7AB", secs - back, 0.08)
    key[int(back * SR):int(back * SR) + len(word)] = word
    open_at, _ = _run([(key, np.full(len(key), TONE_HZ))])
    assert len(open_at[8]) == 1
    assert all(b == open_at[8] for b in open_at[8:])


def test_a_junk_spot_is_where_its_tone_was() -> None:
    """The junk is 50 Hz off its bin's middle: that is the spot that stays shut."""
    secs = 60.0
    key = _key("CQ TEST K7AB", secs)
    key[8 * SR:] = _key("5 H5 S5 HH I5 5S", secs)[8 * SR:]
    t = np.arange(len(key)) / SR
    open_at, closed = _run([(key, np.where(t < 8.0, TONE_HZ, TONE_HZ + 50.0))], count=JUNK)
    shut = [s for s, b in enumerate(open_at) if s > 10 and not b]
    assert closed >= 1
    assert all(abs(f - TONE_HZ) < 20.0 for b in open_at[:shut[0]] for f in b)  # no second bin first
    assert shut[:12] == list(range(shut[0], shut[0] + 12))


def test_a_stronger_station_opens_a_junk_spot() -> None:
    secs = 40.0
    key = 0.1 * _key("5 H5 S5 HH I5 5S", secs)
    open_at, _ = _run([(key, np.full(len(key), TONE_HZ))])
    shut = next(s for s, b in enumerate(open_at) if s > 5 and not b)
    key[(shut + 2) * SR:] = _key("CQ TEST K7AB", secs)[(shut + 2) * SR:]
    open_at, _ = _run([(key, np.full(len(key), TONE_HZ))])
    assert open_at[shut] == []
    assert len(open_at[shut + 5]) == 1


def test_junk_words_do_not_keep_a_bin_open() -> None:
    """A station stops; a burst with no steady tone prints now and then: the minute runs on."""
    secs, sent = 100.0, 20.0
    key = _key("CQ TEST K7AB K7AB", secs)
    key[int(sent * SR):] = 0.0
    burst = _key("5", 1.0)
    for at in (45, 70):
        key[at * SR:(at + 1) * SR] = 2.0 * burst * (np.arange(SR) < 0.5 * SR)
    tone = np.full(len(key), TONE_HZ)
    rough = np.random.default_rng(3).standard_normal(int(secs * 100)) * 25.0
    tone[int(sent * SR):] += np.repeat(rough, SR // 100)[int(sent * SR):]
    open_at, _ = _run([(key, tone)])
    assert len(open_at[int(sent) + 45]) == 1
    assert open_at[int(sent) + 65] == []
