"""FT8, RTTY and IQ recording on the Python receive path (RTP from radiod, Flex): each band keeps its minute
of IQ (_py_minute_add) and the minute boundary hands it to the recorder and its last 60 s to the FT8/RTTY
cycle (_py_minute_tick), as the C receiver's swap buffer does for the Red Pitaya; ft8_dial_khz finds the
FT8 dial for any centre."""
import threading
import types

import numpy as np

import sparkgap
from sparkgap import SparkGap, ft8_dial_khz

FS = 192000


def test_the_red_pitaya_centres_keep_their_dials() -> None:
    for ck, dial in sparkgap.FT8_CENTRE_DIALS.items():
        assert ft8_dial_khz(ck) == dial


def test_band_names_and_other_centres_find_the_dial_in_their_span() -> None:
    assert ft8_dial_khz(7076.8) == 7074            # 40m by name at 192 kHz
    assert ft8_dial_khz(1886.8) == 1840            # 160m
    assert ft8_dial_khz(18144.8) == 18100          # 17m
    assert ft8_dial_khz(7030.0, fs=48000) is None  # 7008-7052: no dial
    assert ft8_dial_khz(10125.0, fs=48000) == 10136


def _buf() -> dict:
    return {'min_i': [], 'min_q': [], 'min_n': 0, 'min_t0': 0.0}


def test_the_minute_buffer_keeps_at_most_minute_keep_seconds(monkeypatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(sparkgap.time, 'time', lambda: now[0])
    buf, chunk = _buf(), np.ones(FS, dtype=np.float64)
    keep = sparkgap.MINUTE_KEEP_S
    for _ in range(keep + 5):
        SparkGap._py_minute_add(None, buf, chunk, chunk, FS)
        now[0] += 1.0                                # a second of samples a second
    assert buf['min_n'] == keep * FS and len(buf['min_i']) == keep
    assert buf['min_i'][0].dtype == np.float32
    assert buf['min_t0'] == 1000.0 - 1 + 5          # first chunk ended at 1000 s; 5 s dropped


def _skimmer(bands, fs=FS):
    sk = types.SimpleNamespace(_band_meta=[], managers=[], _band_bufs={}, _ft8_running=False, _ft8_prev_min=16,
                               _iq_rec=None, cfg={'sample_rate': fs}, _min_lock=threading.Lock())
    for ri, (name, centre_hz, seconds) in enumerate(bands):
        sk._band_meta.append((name, centre_hz, ri))
        sk.managers.append(None)
        b = _buf()
        if seconds:
            b['min_i'] = [np.arange(seconds * fs, dtype=np.float32)]
            b['min_q'] = [np.zeros(seconds * fs, dtype=np.float32)]
            b['min_n'], b['min_t0'] = seconds * fs, 940.0
        sk._band_bufs[ri] = b
    return sk


def test_the_minute_boundary_hands_the_last_60_seconds_to_the_cycle(monkeypatch) -> None:
    jobs = []
    monkeypatch.setattr(sparkgap, '_ft8_decode', lambda j, skimmer: jobs.extend(j))
    monkeypatch.setattr(sparkgap.time, 'time', lambda: 1020.5)      # 0.5 s past a minute
    sk = _skimmer([('40m', 7076800, 62), ('30m', 10176800, 30), ('160m', 1886800, 61)])
    SparkGap._py_minute_tick(sk)
    for t in list(sparkgap.threading.enumerate()):
        if t.name != 'MainThread' and t.daemon:
            t.join(timeout=1)
    assert [(j[0], j[3], j[6]) for j in jobs] == [('40m', 7074, 60 * FS), ('160m', 1840, 60 * FS)]
    bn, ri, ck, dial, fi, fq, n, t0 = jobs[0]
    assert fi[0] == 2 * FS and t0 == 942.0           # the last 60 of 62 s, and its first sample's time
    assert sk._ft8_running
    assert all(b['min_n'] == 0 for b in sk._band_bufs.values())    # every band starts its next minute


def test_a_96_khz_receiver_s_minute_reaches_the_cycle(monkeypatch) -> None:
    """cdub89/SparkGap#96 N10: a Flex at 96 kHz decodes FT8 and FT4 where the dial is in its span."""
    jobs, fs = [], 96000
    monkeypatch.setattr(sparkgap, '_ft8_decode', lambda j, skimmer: jobs.extend(j))
    monkeypatch.setattr(sparkgap.time, 'time', lambda: 1020.5)
    sk = _skimmer([('40m', 7038400, 62), ('30m', 10138400, 30), ('6m', 50038400, 62)], fs)
    SparkGap._py_minute_tick(sk)
    for t in list(sparkgap.threading.enumerate()):
        if t.name != 'MainThread' and t.daemon:
            t.join(timeout=1)
    assert [(j[0], j[3], j[6]) for j in jobs] == [('40m', 7074, 60 * fs)]   # 30m short, 6m's dial outside
    assert jobs[0][4][0] == 2 * fs and jobs[0][7] == 942.0
    assert sk._band_bufs[0]['min_next'] == 940.0 + 62


def test_no_cycle_away_from_the_boundary_or_while_one_runs(monkeypatch) -> None:
    jobs = []
    monkeypatch.setattr(sparkgap, '_ft8_decode', lambda j, skimmer: jobs.extend(j))
    monkeypatch.setattr(sparkgap.time, 'time', lambda: 1030.0)      # mid-minute, the minute already ticked
    sk = _skimmer([('40m', 7076800, 62)])
    sk._ft8_prev_min = 17
    SparkGap._py_minute_tick(sk)
    assert sk._band_bufs[0]['min_n'] == 62 * FS
    monkeypatch.setattr(sparkgap.time, 'time', lambda: 1020.5)
    sk._ft8_prev_min, sk._ft8_running = 16, True
    SparkGap._py_minute_tick(sk)
    assert jobs == [] and sk._band_bufs[0]['min_n'] == 0     # the minute is taken (recorder), no cycle


class _Rec:
    def __init__(self):
        self.got = []

    def submit(self, band_khz, t_first, fi, fq, n):
        self.got.append((band_khz, t_first, n))


def test_every_band_is_recorded_whole_even_while_a_cycle_runs(monkeypatch) -> None:
    jobs = []
    monkeypatch.setattr(sparkgap, '_ft8_decode', lambda j, skimmer: jobs.extend(j))
    monkeypatch.setattr(sparkgap.time, 'time', lambda: 1020.5)
    sk = _skimmer([('40m', 7076800, 62), ('6m', 50313000, 61)])     # 6m: no FT8 dial in this table
    sk._iq_rec, sk._ft8_running = _Rec(), True
    SparkGap._py_minute_tick(sk)
    assert sk._iq_rec.got == [(7076, 940.0, 62 * FS), (50313, 940.0, 61 * FS)]   # all of it, every band
    assert jobs == []                                                # the cycle still running: skipped


def test_the_next_minute_starts_where_the_last_one_ended(monkeypatch) -> None:
    buf = _buf()
    buf['min_next'] = 1000.0
    monkeypatch.setattr(sparkgap.time, 'time', lambda: 1000.03)     # arrival jitter: the count is the clock
    SparkGap._py_minute_add(None, buf, np.ones(4800), np.ones(4800), FS)
    assert buf['min_t0'] == 1000.0
    buf = _buf()
    buf['min_next'] = 1000.0
    monkeypatch.setattr(sparkgap.time, 'time', lambda: 1010.0)      # the stream stopped: arrival time
    SparkGap._py_minute_add(None, buf, np.ones(4800), np.ones(4800), FS)
    assert buf['min_t0'] == 1010.0 - 4800 / FS


def test_a_late_tick_still_runs_and_cuts_the_minute_on_its_boundary(monkeypatch) -> None:
    """A loop pass that took long (the decoders busy, a CWT 2026-12-30) missed the :55-:05 window and FT8, FT4,
    RTTY and WSPR never ran again. Now a new minute ticks whenever the loop gets there; the minute handed on ends
    on its boundary and the samples after it start the next minute."""
    jobs = []
    monkeypatch.setattr(sparkgap, '_ft8_decode', lambda j, skimmer: jobs.extend(j))
    monkeypatch.setattr(sparkgap.time, 'time', lambda: 1028.0)      # 8 s into minute 17: a late tick
    sk = _skimmer([('40m', 7076800, 68)])                           # 68 s kept: 60 s of minute 16 + 8 s of 17
    sk._band_bufs[0]['min_t0'] = 960.0                              # ... from 960 s: it ends at 1028
    SparkGap._py_minute_tick(sk)
    for t in list(sparkgap.threading.enumerate()):
        if t.name != 'MainThread' and t.daemon:
            t.join(timeout=1)
    assert len(jobs) == 1 and jobs[0][6] == 60 * FS
    assert jobs[0][4][0] == 0 and jobs[0][4][-1] == 60 * FS - 1     # the 60 s before the boundary, not the last 60
    b = sk._band_bufs[0]
    assert b['min_n'] == 8 * FS and b['min_i'][0][0] == 60 * FS    # the 8 s after it start the next minute
    assert b['min_t0'] == 1020.0 and b['min_next'] == 1020.0


def test_a_minute_missed_entirely_is_logged(monkeypatch, caplog) -> None:
    import logging
    monkeypatch.setattr(sparkgap, '_ft8_decode', lambda j, skimmer: None)
    monkeypatch.setattr(sparkgap.time, 'time', lambda: 1140.5)      # minute 19, the last tick in 16
    sk = _skimmer([('40m', 7076800, 62)])
    with caplog.at_level(logging.INFO, logger=sparkgap.log.name):
        SparkGap._py_minute_tick(sk)
    assert any("2 minutes late" in r.getMessage() for r in caplog.records)




def test_a_tick_12_s_late_after_a_full_buffer_still_hands_on_60_s(monkeypatch) -> None:
    """Chris, #282: with 65 s kept, a tick over ~6 s late cut the minute short ("short snapshot, skip"). The buffer
    is filled as it is live (one second a call, up to MINUTE_KEEP_S) and the tick comes 12 s into the minute."""
    jobs = []
    monkeypatch.setattr(sparkgap, '_ft8_decode', lambda j, skimmer: jobs.extend(j))
    sk = _skimmer([('40m', 7076800, 0)])
    buf = sk._band_bufs[0]
    t = [960.0 - 80]                                    # 80 s of audio, one second at a time, ending at 1032
    for k in range(152):
        t[0] = 880.0 + k + 1
        monkeypatch.setattr(sparkgap.time, 'time', lambda: t[0])
        chunk = np.full(FS, float(k), dtype=np.float64)
        SparkGap._py_minute_add(None, buf, chunk, chunk, FS)
    monkeypatch.setattr(sparkgap.time, 'time', lambda: 1032.0)   # 12 s into minute 17; the last tick was in 16
    SparkGap._py_minute_tick(sk)
    for th in list(sparkgap.threading.enumerate()):
        if th.name != 'MainThread' and th.daemon:
            th.join(timeout=1)
    assert len(jobs) == 1 and jobs[0][6] == 60 * FS, [j[6] / FS for j in jobs]
    assert buf['min_n'] == 12 * FS                      # the 12 s after the boundary start minute 17


def test_a_minute_clock_ahead_of_the_wall_clock_is_set_back_and_the_next_minute_is_whole(monkeypatch) -> None:
    """WF8Z-1 2026-12-31: a band's minute clock ~5 s ahead (its samples "ending" in the future) made each tick cut
    ~5 s off as the next minute's, every minute, and FT8 skipped them all as short. Samples can't end after now."""
    jobs = []
    monkeypatch.setattr(sparkgap, '_ft8_decode', lambda j, skimmer: jobs.extend(j))
    monkeypatch.setattr(sparkgap.threading, 'Thread', lambda target, args, daemon: types.SimpleNamespace(
        start=lambda: target(*args)))
    fs = 8000
    sk = _skimmer([('20m', 14090000, 0)], fs=fs)
    sk._ft8_prev_min, buf = 16, sk._band_bufs[0]
    buf['min_n'], buf['min_t0'], buf['min_i'], buf['min_q'] = 0, 0.0, [], []
    now = [960.0]
    monkeypatch.setattr(sparkgap.time, 'time', lambda: now[0])
    SparkGap._py_minute_add(sk, buf, np.ones(fs), np.ones(fs), fs)     # the first second, ending at 960.0
    buf['min_t0'] += 5.0                                               # the clock goes 5 s ahead
    for _ in range(60):                                                # a second of samples a second
        now[0] += 1.0
        SparkGap._py_minute_add(sk, buf, np.ones(fs), np.ones(fs), fs)
        assert buf['min_t0'] + buf['min_n'] / fs <= now[0] + 1e-9
    now[0] = 1020.3                                                    # the tick, 0.3 s into minute 17
    SparkGap._py_minute_tick(sk)
    assert len(jobs) == 1 and jobs[0][6] == 60 * fs                   # a whole minute to FT8, not 55 s


def _cb_skimmer(fs=8000):
    sk = types.SimpleNamespace(_band_bufs={0: {'raw': [], 'min_i': [], 'min_q': [], 'min_n': 0, 'min_t0': 0.0}},
                               _iq_lock=threading.Lock(), _min_lock=threading.Lock(), _py_minute=True,
                               _py_minute_rate=fs, _wav_record=None)
    sk._py_minute_add = lambda buf, i, q, rate: SparkGap._py_minute_add(sk, buf, i, q, rate)
    return sk


def test_the_receive_thread_fills_the_minute_the_loop_s_trim_cannot_touch_it() -> None:
    """WF8Z-1 2027-01-01 22:19 to 01:38Z: the loop fell behind and trimmed 12,000 band-seconds of its backlog; the
    minute was filled from that backlog, so nearly every minute came up short. Now the receive thread fills it."""
    fs = 8000
    sk = _cb_skimmer(fs)
    for _ in range(60):                                    # a minute, as 20 ms chunks would come (here 1 s each)
        SparkGap._iq_callback(sk, 0, np.full((fs, 2), 0.5))
    buf = sk._band_bufs[0]
    assert buf['min_n'] == 60 * fs and len(buf['raw']) == 60
    buf['raw'] = []                                        # the loop trims its whole backlog: the minute stays
    assert buf['min_n'] == 60 * fs
    assert buf['min_i'][0][0] == 0.5 * 8388608.0           # scaled as the loop scales it


def test_an_unknown_receiver_or_no_minute_modes_add_nothing() -> None:
    sk = _cb_skimmer()
    SparkGap._iq_callback(sk, 7, np.ones((100, 2)))
    sk._py_minute = False
    SparkGap._iq_callback(sk, 0, np.ones((100, 2)))
    assert sk._band_bufs[0]['min_n'] == 0 and len(sk._band_bufs[0]['raw']) == 1


def test_a_chunk_arriving_during_the_cut_waits_for_the_lock_and_is_kept(monkeypatch) -> None:
    """The cut holds the minute lock; the receive thread's chunk goes in after it, into the next minute."""
    jobs = []
    real_thread = threading.Thread
    monkeypatch.setattr(sparkgap, '_ft8_decode', lambda j, skimmer: jobs.extend(j))
    monkeypatch.setattr(sparkgap.threading, 'Thread', lambda target, args, daemon: types.SimpleNamespace(
        start=lambda: target(*args)))
    fs = 8000
    sk = _skimmer([('20m', 14090000, 61)], fs=fs)
    buf = sk._band_bufs[0]
    buf['min_t0'] = 959.0                                  # 61 s ending at 1020.0
    monkeypatch.setattr(sparkgap.time, 'time', lambda: 1020.3)
    done = threading.Event()
    real = sk._min_lock
    def receive():
        with real:                                         # what _iq_callback does, during the cut
            SparkGap._py_minute_add(sk, buf, np.ones(fs), np.ones(fs), fs)
        done.set()
    class Slow:                                            # the receive thread tries its add while the cut holds the lock
        def __enter__(self):
            real.acquire(); t = real_thread(target=receive); t.start(); return self
        def __exit__(self, *a):
            real.release()
    sk._min_lock = Slow()
    SparkGap._py_minute_tick(sk)
    done.wait(2)
    assert len(jobs) == 1 and jobs[0][6] == 60 * fs
    assert buf['min_n'] == fs                              # the chunk that waited: kept, the next minute's start
