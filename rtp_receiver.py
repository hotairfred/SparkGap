"""IQ from ka9q-radio's radiod over RTP: one channel per band (hotairfred/SparkGap#146).

radiod (https://github.com/ka9q/ka9q-radio) drives a wideband receiver such as the RX888, does the
channel filtering and sends each channel as RTP, usually to a multicast group on port 5004.  A
channel's SSRC is its frequency in kHz unless the radiod config sets another, and its RTP timestamp
counts sample frames.  An `iq` channel carries interleaved I and Q, float32 little-endian or int16
big-endian; radiod gives the payload type a dynamic number, so the encoding comes from the config.

RtpReceiver is a drop-in for hpsdr_receiver.HPSDRReceiver and flex_iq.FlexIQReceiver: start(), then
receive(callback) calls callback(rx_index, iq) per packet with iq an (n, 2) float64 array at 1.0
full scale.  A packet lost in transit (an RTP sequence gap) is filled with zeros up to MAX_FILL_S,
so a band's time line stays whole; a late or repeated packet is dropped.  A stream that starts over
(radiod restarted: its sequence and timestamp jump) is followed at once.  The first packets of each
channel are checked against rtp_encoding (bytes per sample frame) and, after RATE_CHECK_S, against
sample_rate (timestamp frames per second); a channel that stops for STALL_S is logged.

With librtp_fast.so built (make native) the datagrams are received in C (rtp_fast.c), off Python's lock, by the
same rules, and receive() hands each band's samples to the callback in blocks every DRAIN_S: ten 192 kHz bands
are about 10,700 packets a second, which a Python thread could not keep up with while the decoders' Python work
held the GIL (a CWT, 2026-12-30: the socket buffer overflowed and every band started over about once a second).
c_reader=False (rtp_c_reader: false) keeps the Python reader.
"""

import ctypes
import ipaddress
import logging
import os
import threading
import select
import socket
import struct
import time

import numpy as np

log = logging.getLogger("sparkgap")

ENCODINGS = ("f32le", "s16be")
MAX_FILL_S = 0.5      # a sequence gap longer than this is a restart, not filled
RCVBUF = 8 << 20
FRAME_BYTES = {"f32le": 8, "s16be": 4}
RESYNC_LATE = 50      # this many late packets in a row: the stream started over, follow it
RATE_CHECK_S = 10.0   # wall-clock seconds of a channel before its timestamp rate is checked
STALL_S = 10.0        # a channel silent this long mid-run is logged
DRAIN_S = 0.02        # the C reader: how often receive() takes each band's samples
RING_S = 8.0          # the C reader: seconds of I/Q each band's ring holds (Python may fall this far behind)
CLOSE_WAIT_S = 5.0    # close(): how long it waits for receive()'s loop to leave the C rings

_FAST = []            # librtp_fast.so, loaded once (a list: [lib] or [None])


def _fast_lib():
    """librtp_fast.so beside this module, or None (not built)."""
    if not _FAST:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "librtp_fast.so")
        lib = None
        try:
            lib = ctypes.CDLL(path)
            lib.rtp_fast_create.restype = ctypes.c_void_p
            lib.rtp_fast_create.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_double, ctypes.c_double,
                                            ctypes.c_double, ctypes.c_int, ctypes.POINTER(ctypes.c_uint32)]
            lib.rtp_fast_drain.restype = ctypes.c_int
            lib.rtp_fast_drain.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
            lib.rtp_fast_stats.restype = None
            lib.rtp_fast_stats.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_uint64),
                                           ctypes.POINTER(ctypes.c_double)]
            lib.rtp_fast_set_ssrc.restype = None
            lib.rtp_fast_set_ssrc.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint32]
            lib.rtp_fast_destroy.restype = None
            lib.rtp_fast_destroy.argtypes = [ctypes.c_void_p]
        except (OSError, AttributeError):
            lib = None
        _FAST.append(lib)
    return _FAST[0]


def parse_rtp(pkt: bytes):
    """(payload type, sequence, timestamp, ssrc, payload) of an RTP packet, or None if it is not one."""
    if len(pkt) < 12:
        return None
    b0, b1, seq, ts, ssrc = struct.unpack_from("!BBHII", pkt)
    if b0 >> 6 != 2:
        return None
    off = 12 + 4 * (b0 & 0x0F)                         # CSRC list
    if b0 & 0x10:                                     # header extension
        if len(pkt) < off + 4:
            return None
        off += 4 + 4 * struct.unpack_from("!H", pkt, off + 2)[0]
    end = len(pkt)
    if b0 & 0x20:                                     # padding
        end -= pkt[-1]
    if off > end:
        return None
    return b1 & 0x7F, seq, ts, ssrc, pkt[off:end]


def decode(payload: bytes, encoding: str) -> np.ndarray:
    """Interleaved I/Q payload -> (n, 2) float64 at 1.0 full scale."""
    if encoding == "f32le":
        a = np.frombuffer(payload, dtype="<f4", count=len(payload) // 8 * 2)
        return a.astype(np.float64).reshape(-1, 2)
    if encoding == "s16be":
        a = np.frombuffer(payload, dtype=">i2", count=len(payload) // 4 * 2)
        return (a.astype(np.float64) / 32768.0).reshape(-1, 2)
    raise ValueError(f"rtp_encoding must be one of {ENCODINGS}, got {encoding!r}")


def radiod_maddr(name: str) -> str:
    """The multicast address radiod gives a group name (ka9q-radio multicast.c make_maddr): FNV-1
    of the name in 239.0.0.0/8, off the two /24s that share Ethernet addresses with 224.0.0.0/24.
    radiod hashes names unless its config says dns = yes, so SparkGap does too (rtp_use_dns)."""
    h = 0x811C9DC5
    for b in name.encode():
        h = (h * 0x01000193) & 0xFFFFFFFF
        h ^= b
    addr = (239 << 24) | (h & 0xFFFFFF)
    if addr & 0x007FFF00 == 0:
        addr |= (addr & 0xFF) << 8
    if addr & 0x007FFF00 == 0:
        addr |= 0x00100000
    return socket.inet_ntoa(struct.pack("!I", addr))


def ssrc_for(freq_hz: float) -> int:
    """radiod's default SSRC for a channel: its frequency in kHz."""
    return round(freq_hz / 1000.0)


class RtpReceiver:
    """radiod IQ channels over RTP, one per band, picked by SSRC.

    Usage:
        rx = RtpReceiver('239.1.2.3', sample_rate=192000)
        rx.set_frequency(0, 14_090_000)
        rx.start()
        rx.receive(callback)   # blocks
        rx.stop()
    """

    def __init__(self, group, port=5004, sample_rate=192000, encoding="f32le", iface=None,
                 ssrcs=None, use_dns=False, status=None, c_reader=True):
        if encoding not in ENCODINGS:
            raise ValueError(f"rtp_encoding must be one of {ENCODINGS}, got {encoding!r}")
        self.group = group
        self.port = int(port)
        self.sample_rate = int(sample_rate)
        self.encoding = encoding
        self.iface = iface
        self.use_dns = use_dns         # a group name: look it up, else hash it as radiod does
        self._fixed_ssrc = dict(ssrcs or {})   # rx_index -> SSRC, when radiod's config sets its own
        self.frequencies = {}                  # rx_index -> Hz
        self._by_ssrc = {}                     # SSRC -> rx_index
        self.sock = None
        self._running = False
        # health
        self.packets = 0
        self.lost = 0          # packets missing (sequence gaps), filled with zeros when short
        self.late = 0          # packets out of order or repeated, dropped
        self.other = 0         # packets for an SSRC no band has
        self.last_packet = None
        self.resyncs = 0       # streams that started over (radiod restarted)
        self._seq = {}         # SSRC -> last sequence number
        self._ts = {}          # SSRC -> timestamp after the last packet's samples
        self._late_run = {}    # SSRC -> late packets in a row
        self._first = {}       # SSRC -> (wall time, timestamp, frames since) for the rate check
        self._seen = {}        # SSRC -> wall time of its last packet
        self._checked = set()  # SSRCs whose rate is checked
        self._stalled = set()  # SSRCs logged as silent
        # rtp_create_channels: radiod's status group; SparkGap asks radiod for its channels (radiod_control)
        self.status = status
        self._keeper = None
        self.c_reader = c_reader       # receive in C (librtp_fast.so) when it is built
        self._c = None                 # its handle once started
        self._c_ssrcs = []             # SSRC of each C channel, by index
        self._c_prev = []              # each C channel's counters at the last check
        self._c_idle = threading.Event()   # set while no receive() loop drains the C rings: close() waits for it
        self._c_idle.set()

    # -- tuning: radiod's config sets the channels, or with status (rtp_create_channels) SparkGap asks radiod
    #    for them; either way this says which SSRC is which band --
    def set_frequency(self, rx_index, freq_hz):
        self.frequencies[rx_index] = freq_hz
        by_ssrc = {}           # built aside and swapped in one step: the receive thread reads it
        for k, f in sorted(self.frequencies.items()):
            ssrc = self._fixed_ssrc.get(k, ssrc_for(f))
            if ssrc in by_ssrc:
                log.warning("RTP: bands %d and %d both map to SSRC %d (%.0f and %.0f Hz): band %d gets "
                            "none; give radiod's channels distinct kHz or set rtp_ssrcs", by_ssrc[ssrc], k,
                            ssrc, self.frequencies[by_ssrc[ssrc]], f, by_ssrc[ssrc])
            by_ssrc[ssrc] = k
        self._by_ssrc = by_ssrc
        if self._c is not None:
            self._c_follow()
        if self._keeper is not None:
            self._keeper.set_channels(self._wanted())

    def _wanted(self):
        """rtp_create_channels: {SSRC: centre Hz} of the bands, for radiod_control.ChannelKeeper."""
        return {self._fixed_ssrc.get(k, ssrc_for(f)): f for k, f in self.frequencies.items()}

    def retune(self, freq_hz):
        """One band: follow a channel at another frequency (radiod must carry it, or with rtp_create_channels
        radiod is asked for it)."""
        self.set_frequency(0, freq_hz)
        self._seq.clear()
        self._ts.clear()

    # -- lifecycle --
    def _open(self):
        try:
            addr = str(ipaddress.ip_address(self.group))
        except ValueError:
            addr = socket.gethostbyname(self.group) if self.use_dns else radiod_maddr(self.group)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, RCVBUF)
        except OSError:
            pass
        got = s.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        if got < RCVBUF // 2:      # Linux reports double what it grants; capped by net.core.rmem_max
            log.warning("RTP: receive buffer %d kB, not %d kB: packets may be lost on busy bands; raise it "
                        "with 'sudo sysctl -w net.core.rmem_max=16777216' (and /etc/sysctl.d/ to keep it)",
                        got // 1024, RCVBUF // 1024)
        if ipaddress.ip_address(addr).is_multicast:
            s.bind((addr, self.port))
            s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, self._membership(addr))
        else:
            s.bind((addr, self.port))          # unicast: a sender pointed at this address
        return s

    def _membership(self, addr):
        """IP_ADD_MEMBERSHIP for the group on rtp_iface: an address, a host name, or an interface name
        (eth0, lo), joined by index (Linux ip_mreqn)."""
        group = socket.inet_aton(addr)
        if not self.iface:
            return group + socket.inet_aton("0.0.0.0")
        try:
            return group + socket.inet_aton(str(ipaddress.ip_address(self.iface)))
        except ValueError:
            pass
        try:
            idx = socket.if_nametoindex(self.iface)
        except OSError:
            return group + socket.inet_aton(socket.gethostbyname(self.iface))
        return struct.pack("=4s4si", group, socket.inet_aton("0.0.0.0"), idx)

    def start(self):
        if self.status and self._keeper is None:
            from radiod_control import ChannelKeeper
            self._keeper = ChannelKeeper(self.status, self._wanted(), samprate=self.sample_rate,
                                         encoding=self.encoding, iface=self.iface, use_dns=self.use_dns)
            self._keeper.start()
        if self.sock is None:
            self.sock = self._open()
            log.info("RTP: listening on %s:%d (%s, %s, %d Hz), SSRCs %s", self.group, self.port,
                     self.sock.getsockname()[0], self.encoding, self.sample_rate, sorted(self._by_ssrc))
        if self._c is None and self.c_reader and self._by_ssrc:
            self._c_start()
        self._running = True

    # -- the C reader (rtp_fast.c) --
    def _c_start(self):
        lib = _fast_lib()
        if lib is None:
            log.info("RTP: librtp_fast.so not built (make native): the Python reader receives")
            return
        self._c_ssrcs = sorted(self._by_ssrc)
        arr = (ctypes.c_uint32 * len(self._c_ssrcs))(*self._c_ssrcs)
        h = lib.rtp_fast_create(self.sock.fileno(), ENCODINGS.index(self.encoding), float(self.sample_rate),
                                MAX_FILL_S, RING_S, len(self._c_ssrcs), arr)
        if not h:
            log.warning("RTP: the C reader did not start: the Python reader receives")
            return
        self._c = h
        self._c_prev = [[0] * 6 for _ in self._c_ssrcs]
        self._c_buf = (ctypes.c_float * (2 * int(self.sample_rate * RING_S)))()
        self._c_rate = {}              # index -> (wall start, frames) for the rate check
        log.info("RTP: received in C (librtp_fast.so), %d bands drained every %.0f ms", len(self._c_ssrcs),
                 DRAIN_S * 1000)

    def _c_follow(self):
        """A retune: the C channels follow the bands' SSRCs (same count) by index."""
        new = sorted(self._by_ssrc)
        if len(new) != len(self._c_ssrcs):
            log.warning("RTP: %d bands now, the C reader has %d: restart to follow them", len(new), len(self._c_ssrcs))
            return
        lib = _fast_lib()
        for i, (old, s) in enumerate(zip(self._c_ssrcs, new)):
            if old != s:
                lib.rtp_fast_set_ssrc(self._c, i, s)
        self._c_ssrcs = new

    def _c_check(self, now):
        """Once a second: the C reader's counters into health(), its restarts, overflows and stalls logged."""
        lib = _fast_lib()
        st, last = (ctypes.c_uint64 * 6)(), ctypes.c_double()
        tot = [0, 0, 0, 0]
        for i, ssrc in enumerate(self._c_ssrcs):
            lib.rtp_fast_stats(self._c, i, st, ctypes.byref(last))
            cur = list(st)
            prev = self._c_prev[i]
            rx = self._by_ssrc.get(ssrc, -1)
            if cur[3] > prev[3]:
                log.warning("RTP: band %d (SSRC %d) started over %d time(s) (sequence and timestamp jumped): "
                            "following the new stream", rx, ssrc, cur[3] - prev[3])
            if cur[4] > prev[4]:
                log.warning("RTP: band %d (SSRC %d): %d frames dropped, SparkGap fell %.0f s behind the C reader",
                            rx, ssrc, cur[4] - prev[4], RING_S)
            self._c_prev[i] = cur
            for k in range(4):
                tot[k] += cur[k]
            if last.value:
                self._seen[ssrc] = last.value
                self.last_packet = max(self.last_packet or 0.0, last.value)
                if ssrc in self._stalled and now - last.value < STALL_S:
                    self._stalled.discard(ssrc)
                    log.info("RTP: band %d (SSRC %d) packets again", rx, ssrc)
        self.packets, self.lost, self.late, self.resyncs = tot
        st0 = (ctypes.c_uint64 * 6)()
        lib.rtp_fast_stats(self._c, -1, st0, None)
        self.other = st0[0]
        self._stalls(now)

    def _c_rate_check(self, i, n, now):
        """rtp_encoding and sample_rate against what arrives: the frames drained a wall second, over RATE_CHECK_S
        (a wrong encoding halves or doubles them; a wrong rate is off by 2x or more)."""
        if ("c", i) in self._checked or n <= 0:
            return
        t0, frames = self._c_rate.get(i, (now, 0))
        frames += n
        self._c_rate[i] = (t0, frames)
        if now - t0 >= RATE_CHECK_S:
            self._checked.add(("c", i))
            rate = frames / (now - t0)
            if abs(rate / self.sample_rate - 1.0) > 0.15:
                log.error("RTP: band %d (SSRC %d) brings about %.0f sample frames/s, not sample_rate %d: check "
                          "rtp_encoding (%s) and radiod's samprate against SparkGap's", self._by_ssrc.get(
                              self._c_ssrcs[i], -1), self._c_ssrcs[i], rate, self.sample_rate, self.encoding)

    def _receive_c(self, callback, duration):
        self._c_idle.clear()
        try:
            self._drain_c(callback, duration)
        finally:
            self._c_idle.set()

    def _drain_c(self, callback, duration):
        lib = _fast_lib()
        start = last_check = time.time()
        warned = False
        maxf = len(self._c_buf) // 2
        while self._running and self._c is not None:
            now = time.time()
            if duration and now - start >= duration:
                break
            for i, ssrc in enumerate(self._c_ssrcs):
                if not self._running:
                    break
                n = lib.rtp_fast_drain(self._c, i, self._c_buf, maxf)
                if n <= 0:
                    continue
                rx = self._by_ssrc.get(ssrc)
                self._c_rate_check(i, n, now)
                if rx is not None:
                    iq = np.frombuffer(self._c_buf, dtype=np.float32, count=2 * n).astype(np.float64).reshape(-1, 2)
                    callback(rx, iq)
            if now - last_check >= 1.0:
                last_check = now
                self._c_check(now)
                if not self.packets and not warned and now - start > 10:
                    warned = True
                    log.warning("RTP: no packets for SSRCs %s on %s:%d after 10 s (%d for others): check "
                                "radiod's channel frequencies, the group and the interface",
                                sorted(self._by_ssrc), self.group, self.port, self.other)
            time.sleep(DRAIN_S)

    def stop(self):
        self._running = False
        if self._keeper is not None:
            self._keeper.stop()

    def close(self):
        self._running = False
        if self._keeper is not None:
            self._keeper.stop()
        if self._c is not None:
            # the receive() loop may be inside rtp_fast_drain on another thread (SparkGap.stop() closes while its
            # daemon thread runs): destroy the rings only once it has left, or they are freed under it
            # (Chris, #282: 10 of 75 closes segfaulted). A loop stuck in its callback keeps the rings: a leak at
            # shutdown, never a crash.
            if self._c_idle.wait(timeout=CLOSE_WAIT_S):
                self._c_check(time.time())
                _fast_lib().rtp_fast_destroy(self._c)
            else:
                log.warning("RTP: the receive loop did not stop within %.0f s: the C reader's rings are left as they are",
                            CLOSE_WAIT_S)
            self._c = None
        if self.packets or self.other:
            log.info("RTP: %d packets, %d lost (filled), %d late (dropped), %d for other SSRCs, %d restarts",
                     self.packets, self.lost, self.late, self.other, self.resyncs)
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    def health(self):
        return {"packets": self.packets, "lost": self.lost, "late": self.late, "other": self.other,
                "resyncs": self.resyncs, "last_packet": self.last_packet}

    # -- receive --
    def handle(self, pkt, callback):
        """One datagram: decode it, fill a short gap before it, hand it to callback."""
        parsed = parse_rtp(pkt)
        if parsed is None:
            return
        _pt, seq, ts, ssrc, payload = parsed
        rx = self._by_ssrc.get(ssrc)
        if rx is None:
            self.other += 1
            return
        iq = decode(payload, self.encoding)
        now = time.time()
        last = self._seq.get(ssrc)
        if last is not None:
            d = (seq - last) & 0xFFFF
            jump = (ts - self._ts[ssrc]) & 0xFFFFFFFF
            jump = min(jump, 0x100000000 - jump)         # timestamp distance either way
            if d == 0 or d >= 0x8000:              # a repeat, or older than the last one
                run = self._late_run.get(ssrc, 0) + 1
                if jump <= MAX_FILL_S * self.sample_rate and run < RESYNC_LATE:
                    self._late_run[ssrc] = run
                    self.late += 1
                    return
                self._restart(ssrc, rx, "sequence and timestamp jumped back" if run < RESYNC_LATE
                              else f"{run} late packets in a row")
            elif d > 1 and jump > MAX_FILL_S * self.sample_rate:
                self._restart(ssrc, rx, "sequence jumped ahead, timestamp moved")   # not a loss
            elif d > 1:
                self.lost += d - 1
                missing = (ts - self._ts[ssrc]) & 0xFFFFFFFF
                if 0 < missing <= MAX_FILL_S * self.sample_rate:
                    callback(rx, np.zeros((missing, 2)))
        self._late_run[ssrc] = 0
        self._check(ssrc, rx, ts, len(payload), last is not None and d == 1, now)
        self._seq[ssrc] = seq
        self._ts[ssrc] = (ts + len(iq)) & 0xFFFFFFFF
        self.packets += 1
        self.last_packet = now
        self._seen[ssrc] = now
        if ssrc in self._stalled:
            self._stalled.discard(ssrc)
            log.info("RTP: band %d (SSRC %d) packets again", rx, ssrc)
        if len(iq):
            callback(rx, iq)

    def _restart(self, ssrc, rx, why):
        """The stream started over: forget its sequence, timestamp and rate check."""
        self.resyncs += 1
        log.warning("RTP: band %d (SSRC %d) started over (%s): following the new stream", rx, ssrc, why)
        self._first.pop(ssrc, None)
        self._checked.discard(ssrc)

    def _check(self, ssrc, rx, ts, nbytes, consecutive, now):
        """Once per stream: bytes per sample frame against rtp_encoding (the timestamp step between two
        consecutive packets), then the timestamp rate against sample_rate over RATE_CHECK_S."""
        if ssrc in self._checked:
            return
        st = self._first.get(ssrc)
        if st is None or now - st[4] > 1.0:                  # new, or after a pause: the rate restarts
            self._first[ssrc] = [now, ts, ts, st[3] if st else False, now]   # wall start, first ts, last ts,
            return                                                           # encoding checked, last wall
        t0, ts0, prev, enc_ok, _ = st
        st[2], st[4] = ts, now
        step = (ts - prev) & 0xFFFFFFFF
        if not enc_ok and consecutive and 0 < step < 1 << 16:
            st[3] = True
            if step * FRAME_BYTES[self.encoding] != nbytes:
                per = nbytes / step
                guess = {8: "f32le", 4: "s16be"}.get(round(per))
                log.error("RTP: band %d (SSRC %d) packets carry %.1f bytes per sample frame, not %d for "
                          "rtp_encoding %s%s: its IQ is garbage until the config matches radiod's", rx, ssrc,
                          per, FRAME_BYTES[self.encoding], self.encoding,
                          f" (looks like {guess})" if guess else "")
                self._checked.add(ssrc)
                return
        if now - t0 >= RATE_CHECK_S:
            self._checked.add(ssrc)
            rate = ((ts - ts0) & 0xFFFFFFFF) / (now - t0)
            if abs(rate / self.sample_rate - 1.0) > 0.15:     # a wrong samprate is off by 2x or more
                log.error("RTP: band %d (SSRC %d) runs at about %.0f samples/s, not sample_rate %d: set "
                          "radiod's samprate or SparkGap's sample_rate so they match (frequencies are wrong "
                          "until then)", rx, ssrc, rate, self.sample_rate)

    def _stalls(self, now):
        for ssrc, t in self._seen.items():
            if ssrc not in self._stalled and now - t > STALL_S:
                self._stalled.add(ssrc)
                log.warning("RTP: band %d (SSRC %d) no packets for %.0f s", self._by_ssrc.get(ssrc, -1), ssrc,
                            now - t)

    def receive(self, callback, duration=None):
        """Receive until stop() or duration seconds; callback(rx_index, iq) per packet."""
        if self.sock is None:
            self.start()
        if self._c is not None:
            return self._receive_c(callback, duration)
        start, warned = time.time(), False
        self._last_stall_check = start
        while self._running:
            if duration and time.time() - start >= duration:
                break
            if not self.packets and not warned and time.time() - start > 10:
                warned = True
                log.warning("RTP: no packets for SSRCs %s on %s:%d after 10 s (%d for others): check "
                            "radiod's channel frequencies, the group and the interface",
                            sorted(self._by_ssrc), self.group, self.port, self.other)
            now = time.time()
            if now - self._last_stall_check >= 1.0:
                self._last_stall_check = now
                self._stalls(now)
            sock = self.sock
            try:
                if sock is None or not select.select([sock], [], [], 0.2)[0]:
                    continue
                pkt = sock.recv(65536)
            except (OSError, ValueError):          # closed under us by close(): shutting down
                if not self._running or self.sock is None:
                    break
                raise
            self.handle(pkt, callback)
