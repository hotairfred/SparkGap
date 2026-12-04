"""enable_wspr / enable_fst4w: each band's WSPR dial is cut from the minute snapshots, two minutes joined into the 2-minute
cycle and decoded by wsprd; each decode is published on MQTT skimmer/wspr/raw. wspr_feeder.py posts them to
WSPRnet as WSJT-X does."""

import json
import types

import numpy as np
import pytest

import sparkgap
import wspr_feeder as wf

T_EVEN = 1792551360.0                  # an even UTC minute
WSPRD_OUT = (" 1208  16  5.8  14.097064  0  KR4CQD EL96 23 \n"
             " 1208 -10  0.1  14.097083  0  ON6FDP/P 37 \n"
             " 1208 -29  0.1  14.097155  0  <WA1KPD/C> FN54FA 23 \n"
             "<DecodeFinished>\n")


def test_wspr_dials_in_the_span() -> None:
    assert sparkgap.wspr_dial_khz(14090) == 14095.6
    assert sparkgap.wspr_dial_khz(1886.8) == 1836.6
    assert sparkgap.wspr_dial_khz(28090) == 28124.6
    assert sparkgap.wspr_dial_khz(14040, fs=48000) is None


def test_even_minute_held_odd_joins() -> None:
    sk = types.SimpleNamespace()
    n = 60 * 12000
    a, b = np.ones(n, np.complex64), 2 * np.ones(n, np.complex64)
    assert sparkgap._wspr_keep(sk, "20m", 14095.6, T_EVEN, a) is None
    minute, dial, x = sparkgap._wspr_keep(sk, "20m", 14095.6, T_EVEN + 60, b)
    assert minute == T_EVEN / 60 and dial == 14095.6 and len(x) == 2 * n
    assert x[0] == 1 and x[n - 1] == 1 and x[n] == 2 and x[-1] == 2
    assert sparkgap._wspr_keep(sk, "20m", 14095.6, T_EVEN + 180, b) is None    # odd, no even before it
    sparkgap._wspr_keep(sk, "20m", 14095.6, T_EVEN, a)
    assert sparkgap._wspr_keep(sk, "20m", 14095.6, T_EVEN + 180, b) is None    # a minute missing


def test_short_snapshots_join_on_time() -> None:
    """Review: a live minute can start up to 1 s late; each is placed on its minute, so the join has no gap."""
    sk = types.SimpleNamespace()
    n, fs = 60 * 12000, 12000
    t = np.arange(2 * n)                                   # a sample's index in the 2 minutes = its time
    first = t[int(0.8 * fs):n].astype(np.complex64)        # started 0.8 s late
    second = t[n + int(0.5 * fs):2 * n - fs // 4].astype(np.complex64)   # 0.5 s late, ended 0.25 s early
    sparkgap._wspr_keep(sk, "20m", 14095.6, T_EVEN + 0.8, first)
    _, _, x = sparkgap._wspr_keep(sk, "20m", 14095.6, T_EVEN + 60.5, second)
    assert len(x) == 2 * n
    have = x != 0
    assert np.array_equal(x[have].real, t[have])           # every sample at its own time
    assert not have[:int(0.8 * fs)].any() and not have[n:n + int(0.5 * fs)].any()


def _stub(monkeypatch):
    runs, pubs = [], []

    def fake_run(args, **kw):
        runs.append(args)
        return types.SimpleNamespace(stdout=WSPRD_OUT)

    class Pub:
        def publish(self, topic, payload, qos=0):
            pubs.append((topic, json.loads(payload)))

    import subprocess
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(sparkgap, "_get_mqtt_publisher", lambda: Pub())
    return runs, pubs


def test_decode_publishes_each_spot(monkeypatch, tmp_path) -> None:
    runs, pubs = _stub(monkeypatch)
    sk = types.SimpleNamespace()
    x = np.zeros(120 * 12000, np.complex64)
    n = sparkgap._wspr_decode([("20m", int(T_EVEN // 60), 14095.6, x)], sk, ("/opt/wsprd", True, str(tmp_path)))
    assert n == 3 and sk._wspr_running is False
    assert runs[0][:3] == ["/opt/wsprd", "-f", "14.095600"] and "-d" in runs[0]
    assert not list(tmp_path.rglob("*.wav"))                  # the cycle's WAV is removed
    assert {p[0] for p in pubs} == {"skimmer/wspr/raw"}
    assert pubs[0][1] == {"date": "261021", "time": "1208", "snr": 16, "dt": 5.8, "freq_hz": 14097064,
                          "drift": 0, "msg": "KR4CQD EL96 23", "dial_hz": 14095600, "ts": int(T_EVEN),
                          "mode": "WSPR"}
    assert [p[1]["msg"] for p in pubs] == ["KR4CQD EL96 23", "ON6FDP/P 37", "<WA1KPD/C> FN54FA 23"]


def test_cycle_decodes_once_per_two_minutes(monkeypatch) -> None:
    runs, pubs = _stub(monkeypatch)
    sk = types.SimpleNamespace(cfg={"enable_ft8": False, "enable_rtty": False, "enable_wspr": True,
                                    "wsprd_path": "/opt/wsprd"},
                               spot_count=0, managers=[], _corrected_freq_khz=lambda f: f,
                               broadcast=lambda **s: None, wspr_sync=True)
    z = np.zeros(60 * 192000, dtype=np.float32)
    for k in range(4):                                         # even, odd, even, odd
        sparkgap._ft8_cycle([("20m", 0, 14090.0, 14074, z, z, len(z), T_EVEN + 60 * k)], sk)
    assert len(runs) == 2 and len(pubs) == 6


def test_off_by_default(monkeypatch) -> None:
    assert sparkgap._wspr_decoder({}) is None
    assert sparkgap._gui_settings({}, 192000)[0]["enable_wspr"] is False


def test_feeder_message_shapes() -> None:
    assert wf.parse_message("KR4CQD EL96 23") == ("KR4CQD", "EL96", 23)
    assert wf.parse_message("ON6FDP/P 37") == ("ON6FDP/P", "", 37)
    assert wf.parse_message("<WA1KPD/C> FN54FA 23") == ("WA1KPD/C", "FN54FA", 23)
    assert wf.parse_message("<WA1KPD/C> 23") is None          # WSJT-X posts none of these
    assert wf.parse_message("1D2VNA IH53 13") == ("1D2VNA", "IH53", 13)   # balloon telemetry: as WSJT-X


def _args(**kw):
    return types.SimpleNamespace(**{"call": "WF8Z", "grid": "EM79SM", "software": "SparkGap", "url": "http://x/",
                                    "dry_run": False, **kw})


SPOT = {"date": "261114", "time": "1208", "snr": -12, "dt": -0.14, "freq_hz": 14097154, "drift": 0,
        "msg": "AC1JS FN54 23", "dial_hz": 14095600, "ts": 0}


def test_feeder_form_as_wsjtx() -> None:
    q = dict(p.split("=", 1) for p in wf.spot_query(SPOT, "WF8Z", "EM79SM", "SparkGap").split("&"))
    assert q == {"function": "wspr", "rcall": "WF8Z", "rgrid": "EM79SM", "rqrg": "14.095600", "date": "261114",
                 "time": "1208", "sig": "-12", "dt": "-0.1", "drift": "0", "tqrg": "14.097154", "tcall": "AC1JS",
                 "tgrid": "FN54", "dbm": "23", "version": "SparkGap", "mode": "2"}


def test_feeder_dedup_post_and_retry(monkeypatch) -> None:
    monkeypatch.setattr(wf, "RETRY_S", 0.0)
    replies = iter([OSError("down"), "1 spot(s) added"])

    def post(q):
        r = next(replies)
        if isinstance(r, Exception):
            raise r
        return r

    f = wf.WsprFeeder(_args(), post=post)
    assert f.on_spot(SPOT) is not None and f.on_spot(dict(SPOT)) is None     # same cycle, call and dial: once
    assert f.on_spot({**SPOT, "msg": "<X> 23"}) is None
    assert f.send_one(f.q.get()) is True
    assert f.totals == {"received": 3, "not_wsprnet_shape": 1, "deduped": 1, "posted": 1, "failed": 0}
    refused = wf.WsprFeeder(_args(), post=lambda q: "Error: bad call")
    assert refused.send_one("x") is False and refused.totals["failed"] == 1


def test_feeder_dry_run_posts_nothing() -> None:
    f = wf.WsprFeeder(_args(dry_run=True), post=lambda q: pytest.fail("posted in a dry run"))
    assert f.send_one(f.on_spot(SPOT)) is True


def test_wsprd_logs_removed_hash_table_kept(monkeypatch, tmp_path) -> None:
    """Review: wsprd -a appends ALL_WSPR.TXT each cycle; it goes after the decode, the hash table stays."""
    d = tmp_path / "20m"

    def fake_run(args, **kw):
        d.mkdir(exist_ok=True)
        for f in ("ALL_WSPR.TXT", "wspr_spots.txt", "hashtable.txt"):
            (d / f).write_text("x")
        return types.SimpleNamespace(stdout=WSPRD_OUT)

    import subprocess
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(sparkgap, "_get_mqtt_publisher", lambda: None)
    sparkgap._wspr_decode([("20m", int(T_EVEN // 60), 14095.6, np.zeros(10, np.complex64))],
                          types.SimpleNamespace(), ("wsprd", False, str(tmp_path)))
    assert sorted(p.name for p in d.iterdir()) == ["hashtable.txt"]


def test_wspr_alone_takes_the_minute() -> None:
    """Review: WSPR (or FST4W) on with FT8 and RTTY off still cuts each band's minute."""
    assert sparkgap._minute_modes({"enable_ft8": False, "enable_rtty": False, "enable_wspr": True})
    assert sparkgap._minute_modes({"enable_ft8": False, "enable_rtty": False, "enable_fst4w": True})
    assert not sparkgap._minute_modes({"enable_ft8": False, "enable_rtty": False})
    assert sparkgap._minute_modes({})                       # FT8 and RTTY on unless set off, as before


def test_feeder_subscribes_on_every_connect(monkeypatch) -> None:
    """Review: a broker restart drops the subscription; it is made again on each (re)connect."""
    import sys

    subs = []

    class Client:
        def __init__(self, *a, **k):
            self.on_connect = None

        def username_pw_set(self, *a):
            pass

        def connect(self, *a, **k):
            pass

        def loop_start(self):
            self.on_connect(self, None, None, 0)
            self.on_connect(self, None, None, 0)           # reconnected

        def subscribe(self, topic, qos=0):
            subs.append(topic)

        def loop_stop(self):
            pass

        def disconnect(self):
            pass

    mod = types.SimpleNamespace(Client=Client, CallbackAPIVersion=types.SimpleNamespace(VERSION2=2))
    monkeypatch.setitem(sys.modules, "paho", types.SimpleNamespace(mqtt=types.SimpleNamespace(client=mod)))
    monkeypatch.setitem(sys.modules, "paho.mqtt", types.SimpleNamespace(client=mod))
    monkeypatch.setitem(sys.modules, "paho.mqtt.client", mod)
    monkeypatch.setattr(wf.threading, "Thread", lambda **k: types.SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(wf.time, "sleep", lambda s: (_ for _ in ()).throw(KeyboardInterrupt))
    f = wf.WsprFeeder(_args(topic="skimmer/wspr/raw", mqtt_user="", mqtt_pass="", mqtt_host="h", mqtt_port=1,
                            url="http://x/"))
    try:
        f.run()
    except KeyboardInterrupt:
        pass
    assert subs == ["skimmer/wspr/raw", "skimmer/wspr/raw"]


JT9_OUT = ("1208 -28  0.5 1520 `  K1ABC FN42 37                                   \n"
           "<DecodeFinished>   0   1        0\n")


def test_fst4w_with_wspr_same_wav(monkeypatch, tmp_path) -> None:
    """enable_fst4w: jt9 -W decodes the same 2-minute WAV as FST4W-120; its decodes go out with mode FST4W."""
    runs, pubs = [], []

    def fake_run(args, **kw):
        runs.append(args)
        assert any(a.endswith(".wav") for a in args) and (tmp_path / "20m").exists()
        return types.SimpleNamespace(stdout=JT9_OUT if "-W" in args else WSPRD_OUT)

    class Pub:
        def publish(self, topic, payload, qos=0):
            pubs.append((topic, json.loads(payload)))

    import subprocess
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(sparkgap, "_get_mqtt_publisher", lambda: Pub())
    dec = sparkgap._wspr_decoder({"enable_wspr": True, "enable_fst4w": True, "jt9_path": "/opt/jt9"})
    dec = dec[:2] + (str(tmp_path),) + dec[3:]
    sk = types.SimpleNamespace()
    n = sparkgap._wspr_decode([("20m", int(T_EVEN // 60), 14095.6, np.zeros(120 * 12000, np.complex64))], sk, dec)
    assert n == 4 and [r[0] for r in runs] == ["wsprd", "/opt/jt9"]
    assert runs[1][1:12] == ["-W", "-p", "120", "-f", "1500", "-F", "100", "-d", "2", "-a", str(tmp_path / "20m")]
    f = [p[1] for p in pubs if p[1]["mode"] == "FST4W"]
    assert f == [{"date": "261021", "time": "1208", "snr": -28, "dt": 0.5, "freq_hz": 14097120, "drift": 0,
                  "msg": "K1ABC FN42 37", "dial_hz": 14095600, "ts": int(T_EVEN), "mode": "FST4W", "tr_s": 120}]
    assert not list(tmp_path.rglob("*.wav"))


def test_fst4w_alone_runs_no_wsprd(monkeypatch, tmp_path) -> None:
    runs, _ = _stub(monkeypatch)
    dec = sparkgap._wspr_decoder({"enable_fst4w": True, "fst4w_depth": 9})
    assert dec[0] is None and dec[3] == ("jt9", 3)
    sparkgap._wspr_decode([("20m", int(T_EVEN // 60), 14095.6, np.zeros(10, np.complex64))], types.SimpleNamespace(),
                          (None, False, str(tmp_path), ("jt9", 1)))
    assert [r[0] for r in runs] == ["jt9"]
    assert sparkgap._gui_settings({}, 192000)[0]["enable_fst4w"] is False


def test_feeder_fst4w_mode_as_wsjtx() -> None:
    """WSJT-X's WSPRNet::encode_mode: WSPR-2 -> 2, FST4W-120 -> 3 (to tell it from WSPR-2), FST4W-900 -> 15."""
    assert wf.wsprnet_mode(SPOT) == "2"
    assert wf.wsprnet_mode({**SPOT, "mode": "FST4W", "tr_s": 120}) == "3"
    assert wf.wsprnet_mode({**SPOT, "mode": "FST4W", "tr_s": 900}) == "15"
    q = dict(p.split("=", 1) for p in wf.spot_query({**SPOT, "mode": "FST4W", "tr_s": 120}, "WF8Z", "EM79SM",
                                                    "SparkGap").split("&"))
    assert q["mode"] == "3"
    f = wf.WsprFeeder(_args())
    assert f.on_spot(SPOT) is not None and f.on_spot({**SPOT, "mode": "FST4W", "tr_s": 120}) is not None


def test_fst4w_depth_parse() -> None:
    """Review (#171's nit applies): null or text fst4w_depth is the default 2, not a start-up error."""
    for bad, want in ((None, 2), ("deep", 2), (0, 1), (5, 3), ("3", 3)):
        assert sparkgap._wspr_decoder({"enable_fst4w": True, "fst4w_depth": bad})[3][1] == want


def test_fst4w_long_dials() -> None:
    # 160m by default: the long periods are used on 160m and below
    assert sparkgap._fst4w_long_dials({}) == frozenset(d for d in sparkgap.WSPR_DIALS_KHZ if d < 2000)
    assert sparkgap._fst4w_long_dials({"fst4w_long_dials_khz": []}) == frozenset()
    assert sparkgap._fst4w_long_dials({"fst4w_long_dials_khz": [3568.6]}) == frozenset({3568.6})
    assert sparkgap._wspr_decoder({"enable_fst4w": True})[4] == sparkgap._fst4w_long_dials({})
    assert sparkgap._wspr_decoder({"enable_wspr": True})[4] == frozenset()


def test_fst4w_long_keep_ends_each_period_on_its_utc_multiple() -> None:
    sk = types.SimpleNamespace()
    m0 = int(T_EVEN // 60) // 30 * 30                 # a minute on the hour or half hour
    got = {}
    for m in range(m0, m0 + 30):
        for bn, first, dial, audio, p in sparkgap._fst4w_long_keep(sk, "160m", 1836.6, m * 60.0,
                                                                     np.zeros(60 * 12000, np.complex64)):
            got.setdefault(p, []).append((first - m0, len(audio) // 12000))
    assert got[300] == [(i, 300) for i in range(0, 30, 5)]
    assert got[900] == [(0, 900), (15, 900)] and got[1800] == [(0, 1800)]
    assert max(sk._fst4w_hist["160m"]) - min(sk._fst4w_hist["160m"]) <= 29     # 30 min kept, no more
    # a minute missing: no period that needs it
    sk = types.SimpleNamespace()
    out = [p for m in range(m0, m0 + 5) if m != m0 + 2
           for *_, p in sparkgap._fst4w_long_keep(sk, "160m", 1836.6, m * 60.0, np.zeros(60 * 12000, np.complex64))]
    assert out == []


def test_fst4w_long_decode_runs_jt9_at_the_period(monkeypatch, tmp_path) -> None:
    runs, pubs = [], []

    def fake_run(args, **kw):
        runs.append(args)
        return types.SimpleNamespace(stdout=JT9_OUT)

    class Pub:
        def publish(self, topic, payload, qos=0):
            pubs.append(json.loads(payload))

    import subprocess
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(sparkgap, "_get_mqtt_publisher", lambda: Pub())
    sk = types.SimpleNamespace(_fst4w_long_running=True)
    wspr = (None, False, str(tmp_path), ("jt9", 2), frozenset({1836.6}))
    n = sparkgap._fst4w_long_decode([("160m", int(T_EVEN // 60), 1836.6, np.zeros(900 * 12000, np.float32), 900)],
                                    sk, wspr)
    assert n == 1 and runs[0][1:4] == ["-W", "-p", "900"]
    assert pubs[0]["tr_s"] == 900 and pubs[0]["mode"] == "FST4W" and pubs[0]["dial_hz"] == 1836600
    assert sk._fst4w_long_running is False and not list(tmp_path.rglob("*.wav"))
