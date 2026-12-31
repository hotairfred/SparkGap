"""The C RTP reader (rtp_fast.c, librtp_fast.so): the same samples as the Python reader for the same packets, a
short gap filled with zeros, a stream that starts over counted, other SSRCs ignored. Real UDP on localhost."""
import socket
import struct
import threading
import time

import numpy as np
import pytest

import rtp_receiver
from rtp_receiver import RtpReceiver

pytestmark = pytest.mark.skipif(rtp_receiver._fast_lib() is None, reason="librtp_fast.so not built (make native)")

RATE = 8000
SSRC = 14090


def _free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _pkt(seq, ts, frames, ssrc=SSRC, start=0.0):
    iq = (np.arange(frames * 2, dtype=np.float32) + start).astype("<f4")
    return struct.pack("!BBHII", 0x80, 111, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc) + iq.tobytes()


def _stream():
    """30 packets of 10 frames; packet 12 lost (a 10-frame gap, filled); packets for another SSRC; then the stream
    starts over (sequence and timestamp jump) and 5 more packets."""
    pk, seq, ts, val = [], 0, 1000, 0.0
    for k in range(30):
        if k != 12:
            pk.append(_pkt(seq, ts, 10, start=val))
        seq, ts, val = seq + 1, ts + 10, val + 20
        if k == 5:
            pk.append(_pkt(7, 7, 10, ssrc=99999))
    seq, ts = seq + 5000, ts + 10 * RATE
    for _ in range(5):
        pk.append(_pkt(seq, ts, 10, start=val))
        seq, ts, val = seq + 1, ts + 10, val + 20
    return pk


def _run(c_reader):
    port = _free_port()
    rx = RtpReceiver("127.0.0.1", port=port, sample_rate=RATE, encoding="f32le", c_reader=c_reader)
    rx.set_frequency(0, SSRC * 1000)
    got = []
    rx.start()
    th = threading.Thread(target=rx.receive, args=(lambda r, iq: got.append((r, iq.copy())),), kwargs={"duration": 1.5})
    th.start()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for p in _stream():
        s.sendto(p, ("127.0.0.1", port))
        time.sleep(0.001)
    th.join()
    if rx._c is not None:
        rx._c_check(time.time())
    used_c = rx._c is not None
    rx.close()
    iq = np.concatenate([g[1] for g in got]) if got else np.zeros((0, 2))
    return used_c, {r for r, _ in got}, iq, rx


def test_the_c_reader_gives_the_python_reader_s_samples():
    used_c, bands_c, iq_c, rx_c = _run(True)
    used_py, bands_py, iq_py, rx_py = _run(False)
    assert used_c and not used_py
    assert bands_c == bands_py == {0}
    assert iq_c.dtype == np.float64 and iq_c.shape == iq_py.shape == (34 * 10 + 10, 2)   # 34 packets + 10 filled
    assert np.array_equal(iq_c, iq_py)
    assert rx_c.lost == rx_py.lost == 1 and rx_c.resyncs == rx_py.resyncs == 1 and rx_c.other == rx_py.other == 1


def test_a_short_gap_is_zeros_where_the_lost_packet_was():
    _, _, iq, _ = _run(True)
    assert np.all(iq[120:130] == 0.0)                           # packet 12's 10 frames
    assert iq[130, 0] == 13 * 20 and iq[119, 1] == 11 * 20 + 19  # the packets either side, in order


def test_a_retune_follows_the_new_ssrc():
    port = _free_port()
    rx = RtpReceiver("127.0.0.1", port=port, sample_rate=RATE, encoding="f32le")
    rx.set_frequency(0, SSRC * 1000)
    rx.start()
    assert rx._c is not None
    rx.retune(7090 * 1000)
    assert rx._c_ssrcs == [7090]
    rx.close()


def test_close_never_frees_the_rings_while_a_drain_runs(monkeypatch):
    """Chris, #282: SparkGap.stop() closes while receive()'s daemon thread drains; rtp_fast_destroy freed the rings
    under a running rtp_fast_drain (10 of 75 closes segfaulted). The race is narrow on a fast machine, so this makes
    every drain take 50 ms and records whether destroy is ever called during one: never, now."""
    real = rtp_receiver._fast_lib()
    state = {"in_drain": 0, "bad": 0, "destroyed": 0}

    class Slow:
        def __getattr__(self, name):
            return getattr(real, name)

        def rtp_fast_drain(self, h, i, buf, n):
            state["in_drain"] += 1
            try:
                time.sleep(0.05)
                return real.rtp_fast_drain(h, i, buf, n)
            finally:
                state["in_drain"] -= 1

        def rtp_fast_destroy(self, h):
            if state["in_drain"]:
                state["bad"] += 1
            state["destroyed"] += 1
            real.rtp_fast_destroy(h)

    monkeypatch.setattr(rtp_receiver, "_fast_lib", lambda: Slow())
    for k in range(5):
        port = _free_port()
        rx = RtpReceiver("127.0.0.1", port=port, sample_rate=RATE, encoding="f32le")
        for b in range(4):
            rx.set_frequency(b, (SSRC + b) * 1000)
        rx.start()
        th = threading.Thread(target=rx.receive, args=(lambda r, iq: None,), daemon=True)
        th.start()
        time.sleep(0.12 + 0.03 * k)                     # close lands inside one of the 50 ms drains
        rx.close()
        th.join(timeout=3)
        assert not th.is_alive() and rx._c is None
    assert state["destroyed"] == 5 and state["bad"] == 0, state
