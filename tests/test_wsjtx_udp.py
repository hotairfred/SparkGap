"""wsjtx_udp.py: SparkGap's FT8/FT4/WSPR decodes as WSJT-X UDP messages (NetworkMessage.hpp, schema 2), and
the dial, offset, slot and DT that sparkgap.py adds to each skimmer/ft8/raw payload for it."""

import json
import struct
import types

import numpy as np
import pytest

import sparkgap
import wsjtx_udp as w


class Reader:
    """Just enough of a QDataStream reader to check what wsjtx_udp writes."""

    def __init__(self, b):
        self.b, self.i = b, 0

    def take(self, fmt):
        v = struct.unpack_from('>' + fmt, self.b, self.i)
        self.i += struct.calcsize('>' + fmt)
        return v[0]

    def utf8(self):
        n = self.take('I')
        if n == 0xFFFFFFFF:
            return None
        s = self.b[self.i:self.i + n].decode()
        self.i += n
        return s

    def head(self):
        assert self.take('I') == w.MAGIC and self.take('I') == w.SCHEMA
        return self.take('I'), self.utf8()

    def done(self):
        return self.i == len(self.b)


def test_decode_message() -> None:
    r = Reader(w.decode('SG 20m FT8', 1792605645.0, -5, 0.3, 1803, 'FT8', 'CQ N4DWD EM86'))
    assert r.head() == (w.DECODE, 'SG 20m FT8')
    assert r.take('?') is True
    assert r.take('I') == (1792605645 % 86400) * 1000           # ms since UTC midnight
    assert (r.take('i'), r.take('d'), r.take('I')) == (-5, 0.3, 1803)
    assert (r.utf8(), r.utf8()) == ('~', 'CQ N4DWD EM86')
    assert (r.take('?'), r.take('?')) == (False, False) and r.done()


def test_status_message() -> None:
    r = Reader(w.status('SparkGap 40m FT4', 7047500, 'FT4', 'WF8Z', 'EM79'))
    assert r.head() == (w.STATUS, 'SparkGap 40m FT4')
    assert (r.take('Q'), r.utf8(), r.utf8(), r.utf8(), r.utf8()) == (7047500, 'FT4', '', '', 'FT4')
    assert (r.take('?'), r.take('?'), r.take('?')) == (False, False, True)
    r.take('I'), r.take('I')
    assert (r.utf8(), r.utf8(), r.utf8()) == ('WF8Z', 'EM79', '')
    r.take('?'), r.utf8(), r.take('?'), r.take('B'), r.take('I')
    assert r.take('I') == 7 and r.utf8() == 'SparkGap' and r.utf8() == '' and r.done()


def test_wspr_message() -> None:
    call, grid, dbm = w.wspr_fields('K1ABC FN42 37')
    r = Reader(w.wspr_decode('SparkGap 20m WSPR', 1792605600, -22, 0.4, 14097063, -1, call, grid, dbm))
    assert r.head() == (w.WSPR_DECODE, 'SparkGap 20m WSPR')
    r.take('?'), r.take('I')
    assert (r.take('i'), r.take('d'), r.take('Q'), r.take('i')) == (-22, 0.4, 14097063, -1)
    assert (r.utf8(), r.utf8(), r.take('i'), r.take('?')) == ('K1ABC', 'FN42', 37, False) and r.done()
    assert w.wspr_fields('PJ4/K1ABC 37') == ('PJ4/K1ABC', '', 37)
    assert w.wspr_fields('<K1ABC> FN42AB 37') == ('<K1ABC>', 'FN42AB', 37)


def _sender():
    s = w.Sender([], w.DEFAULT_NAME, 'WF8Z', 'EM79', 'test')
    s.pkts = []
    s.send = lambda pkt, what='': s.pkts.append(Reader(pkt).head())
    return s


def test_one_instance_per_band_and_mode_announced_once() -> None:
    s = _sender()
    p = {'freq_hz': 14075803, 'snr': -5, 'mode': 'FT8', 'msg': 'CQ N4DWD EM86', 'ts': 1792605660,
         'dial_hz': 14074000, 'df_hz': 1803, 'slot_ts': 1792605645.0, 'dt': 0.3}
    s.on_ftx(p)
    s.on_ftx(dict(p, msg='CQ K4DB EM84'))
    s.on_ftx(dict(p, mode='FT4', dial_hz=14080000, freq_hz=14081500, df_hz=1500))
    assert s.pkts == [(w.HEARTBEAT, 'SG 20m FT8'), (w.STATUS, 'SG 20m FT8'),
                      (w.DECODE, 'SG 20m FT8'), (w.DECODE, 'SG 20m FT8'),
                      (w.HEARTBEAT, 'SG 20m FT4'), (w.STATUS, 'SG 20m FT4'),
                      (w.DECODE, 'SG 20m FT4')]
    s.pkts.clear()
    s.close_all()
    assert sorted(s.pkts) == [(w.CLOSE, 'SG 20m FT4'), (w.CLOSE, 'SG 20m FT8')]


def test_one_sender_names_release_and_decoder_and_places_each_band() -> None:
    """--name SparkGap (an Aggregator's UDP input, cdub89/SparkGap#87): one id for every band and mode, its
    Heartbeat version the release and the decoder, a Status before a decode on another band or mode (the
    Aggregator takes a spot's frequency from the last Status), and the span list naming every dial."""
    s = w.Sender([], 'SparkGap', 'WF8Z', 'EM79')
    sent = []
    s.send = lambda pkt, what='': sent.append(pkt)
    p = {'freq_hz': 14075803, 'snr': -5, 'mode': 'FT8', 'msg': 'CQ N4DWD EM86', 'ts': 1792605660,
         'dial_hz': 14074000, 'df_hz': 1803, 'slot_ts': 1792605645.0, 'dt': 0.3, 'decoder': 'ft8_lib'}
    s.on_ftx(p)
    s.on_ftx(dict(p, msg='CQ K4DB EM84'))
    s.on_ftx(dict(p, dial_hz=7074000, freq_hz=7075500, df_hz=1500))
    s.on_ftx(dict(p, mode='FT4', dial_hz=7047500, freq_hz=7049000, df_hz=1500))

    def read(pkt):
        if pkt.startswith(w.SPAN_HEADER):
            r = Reader(pkt[len(w.SPAN_HEADER):])
            hz, n = r.take('I'), r.take('B')
            decs = [(r.utf8(), r.take('Q')) for _ in range(n)]
            assert r.done()
            return ('spans', hz, decs)
        r = Reader(pkt)
        kind, ident = r.head()
        assert ident == 'SparkGap'
        if kind == w.HEARTBEAT:
            r.take('I')
            return ('hb', r.utf8())
        if kind == w.STATUS:
            return ('status', r.take('Q'), r.utf8())
        return ('decode',)

    got = [read(x) for x in sent]
    assert got == [('spans', 3000, [('FT8', 14074000)]),
                   ('hb', f'{w.RELEASE} ft8_lib'), ('status', 14074000, 'FT8'), ('decode',), ('decode',),
                   ('spans', 3000, [('FT8', 7074000), ('FT8', 14074000)]),
                   ('hb', f'{w.RELEASE} ft8_lib'), ('status', 7074000, 'FT8'), ('decode',),
                   ('spans', 3000, [('FT4', 7047500), ('FT8', 7074000), ('FT8', 14074000)]),
                   ('hb', f'{w.RELEASE} ft8_lib'), ('status', 7047500, 'FT4'), ('decode',)]
    assert 'SparkGap ' + got[1][1] == f'{w.SKIM_VERSION} ft8_lib'   # the name the Aggregator tells RBN
    sent.clear()
    s.tick()                                             # one instance: one Heartbeat + Status, at its last dial
    assert [read(x)[0] for x in sent] == ['spans', 'hb', 'status'] and read(sent[2])[1] == 7047500
    sent.clear()
    s.spans = {k: t - w.IDLE_CLOSE_S - 1 for k, t in s.spans.items()}
    s.tick()                                             # every band quiet: one empty span list, then none
    assert read(sent[0]) == ('spans', 3000, [])
    sent.clear()
    s.tick()
    assert not any(x.startswith(w.SPAN_HEADER) for x in sent)
    sent.clear()
    s.close_all()
    assert [Reader(x).head() for x in sent] == [(w.CLOSE, 'SparkGap')]
    sent.clear()
    s.on_ftx(p)                                          # a decode after Close announces again, or it is dropped
    assert [read(x)[0] for x in sent] == ['spans', 'hb', 'status', 'decode']


def test_per_band_instances_send_no_span_list_and_name_the_decoder() -> None:
    s = w.Sender([], w.DEFAULT_NAME, 'WF8Z', 'EM79')
    sent = []
    s.send = lambda pkt, what='': sent.append(pkt)
    s.on_ftx({'freq_hz': 14075803, 'snr': -5, 'mode': 'FT8', 'msg': 'CQ N4DWD EM86', 'ts': 1792605660,
              'dial_hz': 14074000, 'df_hz': 1803, 'decoder': 'jt9'})
    s.tick()
    assert not any(x.startswith(w.SPAN_HEADER) for x in sent)
    r = Reader(sent[0])
    assert r.head() == (w.HEARTBEAT, 'SG 20m FT8') and r.take('I') == w.MAX_SCHEMA
    assert r.utf8() == f'{w.RELEASE} jt9'
    assert w.Sender([], w.DEFAULT_NAME, '', '', 'SparkGap').heartbeat_version() == 'SparkGap'   # --version wins


def test_payload_without_dial_uses_the_standard_dial() -> None:
    """Builds before this publish no dial_hz: the standard dial below the frequency stands in."""
    assert w.ftx_spot({'freq_hz': 7048700, 'mode': 'FT4', 'snr': 3, 'msg': 'x', 'ts': 1792605660})[:2] == (7047500, 1200)
    assert w.ftx_spot({'freq_hz': 14075803, 'mode': 'FT8', 'snr': 3, 'msg': 'x', 'ts': 1792605660})[:2] == (14074000, 1803)


@pytest.mark.parametrize("tx_t", [1792605645.5, 1792605645.9, 1792605652.0, 1792605644.0])
def test_slot_time_matches_ft8_slot_dt(tx_t) -> None:
    slot, dt = sparkgap.ftx_slot_time(tx_t, 15.0)
    assert slot % 15 == 0 and dt == pytest.approx(sparkgap.ft8_slot_dt(tx_t, 0.0), abs=0.01)
    assert sparkgap.ftx_slot_time(1792605652.6, 7.5) == (1792605652.5, -0.4)


def test_cycle_publishes_dial_offset_slot_and_dt(monkeypatch) -> None:
    sent = []

    def fake_run(args, **kw):
        return types.SimpleNamespace(stdout="000000 +05.0 +0.80 1803 ~  CQ N4DWD EM86\n")

    import subprocess
    monkeypatch.setattr(subprocess, "run", fake_run)
    pub = types.SimpleNamespace(publish=lambda topic, payload, qos=0: sent.append((topic, json.loads(payload))))
    monkeypatch.setattr(sparkgap, "_get_mqtt_publisher", lambda: pub)
    sk = types.SimpleNamespace(cfg={"enable_ft8": True, "enable_rtty": False}, spot_count=0, managers=[],
                               _corrected_freq_khz=lambda f: f, broadcast=lambda **s: None)
    z = np.zeros(60 * 192000, dtype=np.float32)
    sparkgap._ft8_cycle([("20m", 0, 14090.0, 14074, z, z, len(z), 1792605660.0)], sk)
    topic, d = sent[0]
    assert topic == 'skimmer/ft8/raw' and d['freq_hz'] == 14075803
    assert (d['dial_hz'], d['df_hz']) == (14074000, 1803)
    assert d['slot_ts'] % 15 == 0 and -1.5 < d['dt'] < 2.5
    assert w.ftx_spot(d)[:2] == (14074000, 1803)
    assert d['decoder'] == 'ft8_lib'


def test_instance_names() -> None:
    assert w.instance_name(w.DEFAULT_NAME, 14074000, 'FT8') == 'SG 20m FT8'
    assert w.instance_name('{band}{mode}', 7047500, 'FT4') == '40mFT4'
    assert w.instance_name('{call} {dial}', 7047500, 'FT4', 'WF8Z') == 'WF8Z 7047.5'
    w.check_name('SparkGap {band} {mode}')
    w.check_name('SparkGap')                                    # one sender for every band and mode
    for bad in ('SG {band}', 'SG {mode}', 'SG {dial}', 'SG {band} {mode} {nope}', 'SG {band} {mode} {'):
        with pytest.raises(ValueError):
            w.check_name(bad)


def test_fst4w_goes_as_a_decode() -> None:
    s = _sender()
    seen = []
    s.send = lambda pkt, what='': seen.append(pkt)
    s.on_wspr({'snr': -24, 'dt': 0.5, 'freq_hz': 14097050, 'drift': 0, 'msg': 'K1ABC FN42 37',
               'dial_hz': 14095600, 'ts': 1792605600, 'mode': 'FST4W', 'tr_s': 120})
    r = Reader(seen[-1])
    assert r.head() == (w.DECODE, 'SG 20m FST4W')
    r.take('?'), r.take('I')
    assert (r.take('i'), r.take('d'), r.take('I'), r.utf8(), r.utf8()) == (-24, 0.5, 1450, '`', 'K1ABC FN42 37')


def test_dial_fixed_under_ppm_offset(monkeypatch) -> None:
    """Review: with ppm_offset set, every decode of a band carries the same dial (one Status per instance)."""
    sent = []

    def fake_run(args, **kw):
        return types.SimpleNamespace(stdout="000000 +05.0 +0.80 1803 ~  CQ N4DWD EM86\n"
                                            "000000 +02.0 +0.40 2511 ~  CQ K4DB EM84\n")

    import subprocess
    monkeypatch.setattr(subprocess, "run", fake_run)
    pub = types.SimpleNamespace(publish=lambda topic, payload, qos=0: sent.append(json.loads(payload)))
    monkeypatch.setattr(sparkgap, "_get_mqtt_publisher", lambda: pub)
    sk = types.SimpleNamespace(cfg={"enable_ft8": True, "enable_rtty": False}, spot_count=0, managers=[],
                               _corrected_freq_khz=lambda f: f * (1 - 0.7e-6), broadcast=lambda **s: None)
    z = np.zeros(60 * 192000, dtype=np.float32)
    sparkgap._ft8_cycle([("20m", 0, 14090.0, 14074, z, z, len(z), 1792605660.0)], sk)
    assert {d["dial_hz"] for d in sent} == {14074000}
    assert all(d["dial_hz"] + d["df_hz"] == d["freq_hz"] for d in sent)


@pytest.mark.parametrize(("mode", "stream"), [("live", "all"), ("aggregator-cq-only-on", "local"),
                                              ("aggregator-cq-only-off", "local")])
def test_an_aggregator_gets_ft8_by_udp_not_its_telnet_port(monkeypatch, mode, stream) -> None:
    """cdub89/SparkGap#72: in the Aggregator modes an FT8 spot goes to the local port only; MQTT (for
    wsjtx_udp.py) has it whatever the mode."""
    sent, spots = [], []
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: types.SimpleNamespace(
        stdout="000000 +05.0 +0.80 1803 ~  CQ N4DWD EM86\n"))
    pub = types.SimpleNamespace(publish=lambda topic, payload, qos=0: sent.append(topic))
    monkeypatch.setattr(sparkgap, "_get_mqtt_publisher", lambda: pub)
    sk = types.SimpleNamespace(cfg={"enable_ft8": True, "enable_rtty": False, "rbn_upload": mode}, spot_count=0,
                               managers=[], _corrected_freq_khz=lambda f: f, broadcast=lambda **s: spots.append(s))
    z = np.zeros(60 * 192000, dtype=np.float32)
    sparkgap._ft8_cycle([("20m", 0, 14090.0, 14074, z, z, len(z), 1792605660.0)], sk)
    assert spots and {s["stream"] for s in spots} == {stream} and "skimmer/ft8/raw" in sent


FAKE_PAHO = '''
import json, sys, types
class Client:
    def __init__(self, *a, **k): pass
    def username_pw_set(self, *a): pass
    def connect(self, *a, **k): pass
    def subscribe(self, *a, **k): pass
    def loop_stop(self): pass
    def loop_start(self):
        self.on_connect(self, None, None, 0)
        d = {"freq_hz": 14075803, "dial_hz": 14074000, "df_hz": 1803, "mode": "FT8", "snr": 3,
             "msg": "CQ N4DWD EM86", "ts": 1792605660, "slot_ts": 1792605660, "dt": 0.8}
        self.on_message(self, None, types.SimpleNamespace(topic="skimmer/ft8/raw", payload=json.dumps(d)))
client = types.ModuleType("paho.mqtt.client")
client.Client, client.CallbackAPIVersion = Client, types.SimpleNamespace(VERSION2=2)
mqtt = types.ModuleType("paho.mqtt"); mqtt.client = client
paho = types.ModuleType("paho"); paho.mqtt = mqtt
sys.modules.update({"paho": paho, "paho.mqtt": mqtt, "paho.mqtt.client": client})
sys.argv = ["wsjtx_udp.py", "--dry-run"]
import wsjtx_udp
wsjtx_udp.main()
'''


def test_systemctl_stop_sends_close(tmp_path) -> None:
    """SIGTERM (systemctl stop) runs the finally that sends Close, as Ctrl-C does (Aggregator 7 on #72)."""
    import signal
    import subprocess
    import sys
    import time
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    proc = subprocess.Popen([sys.executable, "-c", FAKE_PAHO], cwd=root, stderr=subprocess.PIPE, text=True)
    time.sleep(1.5)
    proc.send_signal(signal.SIGTERM)
    err = proc.communicate(timeout=10)[1]
    assert proc.returncode == 0 and "would send" in err and "close SG 20m FT8" in err


@pytest.mark.parametrize("rate", [192000, 96000])
def test_a_minute_at_its_own_rate_decodes_at_the_same_frequency(monkeypatch, rate) -> None:
    """cdub89/SparkGap#72: _ft8_cycle cuts a minute at the receiver's sample_rate; the spot lands at the dial
    plus the decode's audio offset either way."""
    cut, spots = [], []
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: types.SimpleNamespace(
        stdout="000000 +05.0 +0.80 1803 ~  CQ N4DWD EM86\n"))
    monkeypatch.setattr(sparkgap, "_get_mqtt_publisher", lambda: None)
    real = sparkgap.band_slice_12k
    monkeypatch.setattr(sparkgap, "band_slice_12k", lambda *a, **k: cut.append(k.get("fs")) or real(*a, **k))
    sk = types.SimpleNamespace(cfg={"enable_ft8": True, "enable_rtty": True, "sample_rate": rate}, spot_count=0,
                               managers=[], _corrected_freq_khz=lambda f: f, broadcast=lambda **s: spots.append(s))
    z = np.zeros(60 * rate, dtype=np.float32)
    sparkgap._ft8_cycle([("40m", 0, 7038.4, 7074, z, z, len(z), 1792605660.0)], sk)
    assert cut and set(cut) == {rate}
    assert spots and spots[0]["freq_khz"] == pytest.approx(7075.803)
