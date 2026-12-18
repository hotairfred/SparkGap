#!/usr/bin/env python3
"""wsjtx_udp.py: SparkGap's FT8, FT4 and WSPR decodes as WSJT-X UDP messages.

Programs written for WSJT-X (GridTracker, JTAlert, N1MM Logger+, the RBN Aggregator's FT# page, JS8Call
tools, ...) listen for WSJT-X's UDP messages, by default on port 2237. This sends SparkGap's decodes to them
in that format, so they can read SparkGap as they read WSJT-X.

It reads the decodes SparkGap publishes on MQTT (skimmer/ft8/raw for FT8 and FT4, skimmer/wspr/raw for WSPR,
the topics pskr_feeder.py and wspr_feeder.py read) and sends, per band and mode, what one WSJT-X instance
would: a Heartbeat and a Status every 15 s (the dial frequency and mode), a Decode (or WSPRDecode) per
decode, and a Close when it stops. Each band and mode is its own instance, named by --id with the band and
mode in its name (--name, default "SG {band} {mode}": "SG 20m FT8"), because a WSJT-X instance has one dial.

A --name with no {band}, {dial} or {mode} ("SparkGap") is one sender for every band and mode, as CWSL_DIGI is,
for an Aggregator's UDP input: a Status before each decode on another band or mode, and 6.8b1's span list
naming every FT8/FT4 dial. Aggregator7 names a UDP sender by its id and Heartbeat version, and with no telnet
skimmer tells RBN that name: "SparkGap 1.2 ft8_lib", the release and the decoder (cdub89/SparkGap#87).

The wire format is WSJT-X's Network/NetworkMessage.hpp: a QDataStream (Qt 5.4, schema 2), big-endian.

Run:
  python3 wsjtx_udp.py                                   # to 127.0.0.1:2237
  python3 wsjtx_udp.py --to 192.168.1.205:2237 --to 224.0.0.73:2237
  python3 wsjtx_udp.py --call WF8Z --grid EM79 --dry-run # print, send nothing
  python3 wsjtx_udp.py --name SparkGap                   # one sender, for an Aggregator's UDP input
"""
import argparse
import json
import logging
import os
import signal
import socket
import struct
import sys
import threading
import time

from rbn2_feeder import SKIM_VERSION

MAGIC = 0xADBCCBDA
SCHEMA = 2
HEARTBEAT, STATUS, DECODE, CLEAR, REPLY, QSO_LOGGED, CLOSE = 0, 1, 2, 3, 4, 5, 6
WSPR_DECODE = 10
MAX_SCHEMA = 3
DECODE_MODE = {'FT8': '~', 'FT4': '+', 'FST4W': '`'}   # the mode character WSJT-X puts in a Decode
TR_PERIOD_S = {'FT8': 15, 'FT4': 7, 'WSPR': 120, 'FST4W': 120}
log = logging.getLogger('wsjtx_udp')
STATUS_EVERY_S = 15.0
IDLE_CLOSE_S = 600.0                        # an instance silent this long is closed (its band went quiet)
RELEASE = SKIM_VERSION.removeprefix('SparkGap ')   # the Heartbeat's version: "1.2 ft8_lib"
SPAN_HEADER = bytes(range(1, 9))            # 6.8b1's span list, beside WSJT-X's messages
FTX_AUDIO_HZ = 3000                         # audio decoded above each FT8/FT4 dial

# band by dial kHz, for instance names
BANDS = [(1800, 2000, '160m'), (3500, 4000, '80m'), (5250, 5450, '60m'), (7000, 7300, '40m'),
         (10100, 10150, '30m'), (14000, 14350, '20m'), (18068, 18168, '17m'), (21000, 21450, '15m'),
         (24890, 24990, '12m'), (28000, 29700, '10m'), (50000, 54000, '6m')]


def band_of(khz):
    for lo, hi, name in BANDS:
        if lo <= khz <= hi:
            return name
    return f'{int(khz)} kHz'


# QDataStream pieces
def utf8(s):
    if s is None:
        return struct.pack('>I', 0xFFFFFFFF)
    b = s.encode('utf-8')
    return struct.pack('>I', len(b)) + b


def qbool(v):
    return b'\x01' if v else b'\x00'


def qtime_ms(epoch):
    """QTime: ms since UTC midnight."""
    return round((epoch % 86400) * 1000) % 86400000


def header(kind, ident):
    return struct.pack('>III', MAGIC, SCHEMA, kind) + utf8(ident)


def heartbeat(ident, version, revision=''):
    return header(HEARTBEAT, ident) + struct.pack('>I', MAX_SCHEMA) + utf8(version) + utf8(revision)


def status(ident, dial_hz, mode, de_call='', de_grid='', df_hz=1500):
    return (header(STATUS, ident) + struct.pack('>Q', int(dial_hz)) + utf8(mode)
            + utf8('') + utf8('') + utf8(mode)               # DX call, report, Tx mode
            + qbool(False) + qbool(False) + qbool(True)      # Tx enabled, transmitting, decoding
            + struct.pack('>II', df_hz, df_hz)               # Rx DF, Tx DF
            + utf8(de_call) + utf8(de_grid) + utf8('')       # DE call, DE grid, DX grid
            + qbool(False) + utf8('') + qbool(False)         # Tx watchdog, sub-mode, fast mode
            + struct.pack('>B', 0)                           # special operation mode: none
            + struct.pack('>I', 0xFFFFFFFF)                  # frequency tolerance: not set
            + struct.pack('>I', TR_PERIOD_S.get(mode, 15))   # T/R period
            + utf8('SparkGap') + utf8(''))                   # configuration name, Tx message


def decode(ident, epoch, snr, dt, df_hz, mode, msg, new=True):
    return (header(DECODE, ident) + qbool(new) + struct.pack('>I', qtime_ms(epoch))
            + struct.pack('>i', int(snr)) + struct.pack('>d', float(dt)) + struct.pack('>I', int(df_hz))
            + utf8(DECODE_MODE.get(mode, mode)) + utf8(msg) + qbool(False) + qbool(False))


def wspr_decode(ident, epoch, snr, dt, freq_hz, drift, call, grid, dbm, new=True):
    return (header(WSPR_DECODE, ident) + qbool(new) + struct.pack('>I', qtime_ms(epoch))
            + struct.pack('>i', int(snr)) + struct.pack('>d', float(dt)) + struct.pack('>Q', int(freq_hz))
            + struct.pack('>i', int(drift)) + utf8(call) + utf8(grid) + struct.pack('>i', int(dbm))
            + qbool(False))


def span_list(decoders, highest_hz=FTX_AUDIO_HZ):
    """6.8b1's span list: every FT8/FT4 decoder behind one sender, (mode, dial Hz), as CWSL_DIGI sends it."""
    pkt = SPAN_HEADER + struct.pack('>IB', highest_hz, len(decoders))
    for mode, dial in decoders:
        pkt += utf8(mode) + struct.pack('>Q', int(dial))
    return pkt


def close(ident):
    return header(CLOSE, ident)


def ftx_spot(d):
    """(dial Hz, DF Hz, slot epoch, DT, mode, snr, message) of a skimmer/ft8/raw payload. Older SparkGap
    builds publish no dial: the dial is then the standard one below the frequency, from the band's list."""
    mode = d.get('mode', 'FT8')
    f = int(d['freq_hz'])
    dial = d.get('dial_hz')
    df = d.get('df_hz')
    if dial is None:
        dial = std_dial_hz(f, mode)
        df = f - dial
    slot = d.get('slot_ts')
    if slot is None:                          # no slot time: the slot before the publish
        p = 7.5 if mode == 'FT4' else 15.0
        slot = (float(d.get('ts', time.time())) // p - 1) * p
    return int(dial), int(df), float(slot), float(d.get('dt', 0.0)), mode, int(d.get('snr', 0)), d.get('msg', '')


FT8_DIALS_KHZ = [1840, 3573, 5357, 7074, 10136, 14074, 18100, 21074, 24915, 28074, 50313]
FT4_DIALS_KHZ = [3575, 7047.5, 10140, 14080, 18104, 21140, 24919, 28180, 50318]


def std_dial_hz(freq_hz, mode):
    dials = FT4_DIALS_KHZ if mode == 'FT4' else FT8_DIALS_KHZ
    below = [k for k in dials if 0 <= freq_hz - k * 1000 <= 5000]
    return int(max(below) * 1000) if below else int(freq_hz // 1000 * 1000)


def wspr_fields(msg):
    """(call, grid, dBm) of a WSPR message: 'K1ABC FN42 37', or the type 2/3 forms 'PJ4/K1ABC 37' and
    '<K1ABC> FN42AB 37' (the grid empty when the message has none)."""
    parts = msg.split()
    dbm = int(parts[-1]) if parts and parts[-1].lstrip('-').isdigit() else 0
    call = parts[0] if parts else ''
    grid = parts[1] if len(parts) >= 3 else ''
    return call, grid, dbm


DEFAULT_NAME = 'SG {band} {mode}'


def instance_name(fmt, dial_hz, mode, call=''):
    """The name of the instance for a dial and mode, from --name: 'SG {band} {mode}' -> 'SG 20m FT8'."""
    return fmt.format(band=band_of(dial_hz / 1000), mode=mode, dial=f'{dial_hz / 1000:g}', call=call)


def one_sender(fmt):
    """A --name with no {band}, {dial} or {mode}: one sender for every band and mode."""
    return not any(f in fmt for f in ('{band}', '{dial}', '{mode}'))


def check_name(fmt):
    """--name must tell the bands and modes apart (one instance per dial), or name none (one sender), and
    name only known fields."""
    if not one_sender(fmt) and ('{mode}' not in fmt or ('{band}' not in fmt and '{dial}' not in fmt)):
        raise ValueError('--name must contain {mode} and {band} or {dial}, one instance per band and mode, '
                         'or none of them, one sender for all')
    try:
        instance_name(fmt, 14074000, 'FT8')
    except (KeyError, IndexError, ValueError) as e:
        raise ValueError(f'--name {fmt!r}: fields are {{band}} {{mode}} {{dial}} {{call}} ({e})') from None


class Sender:
    def __init__(self, dests, name_fmt, call, grid, version=None, dry_run=False, ttl=1):
        self.dests, self.name_fmt, self.call, self.grid = dests, name_fmt, call, grid
        self.version, self.dry_run = version, dry_run     # version None: the release and the decoder
        self.decoder = ''                     # the payload's FT8/FT4 decoder, "ft8_lib"
        self.one = one_sender(name_fmt)
        self.spans = {}                       # one sender: (mode, dial) -> last decode, for the span list
        self.spans_sent = []
        self.wire = threading.Lock()          # a Status goes out with the decodes it places
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, ttl)
        self.inst = {}                        # name -> {'dial', 'mode', 'hb', 'last'}
        self.lock = threading.Lock()
        self.sent = 0

    def send(self, pkt, what=''):
        if self.dry_run:
            log.info("would send %d bytes: %s", len(pkt), what)
            return
        for d in self.dests:
            try:
                self.sock.sendto(pkt, d)
                self.sent += 1
            except OSError as e:
                log.warning("send to %s:%d: %s", d[0], d[1], e)

    def heartbeat_version(self):
        return self.version if self.version is not None else f'{RELEASE} {self.decoder}'.strip()

    def instance(self, dial_hz, mode):
        """The instance for this dial and mode, announced (Heartbeat + Status) when it is new, or its dial,
        mode or version changed."""
        name = instance_name(self.name_fmt, dial_hz, mode, self.call)
        hb = self.heartbeat_version()
        with self.lock:
            it = self.inst.get(name)
            fresh = it is None or (it['dial'], it['mode'], it['hb']) != (dial_hz, mode, hb)
            self.inst[name] = {'dial': dial_hz, 'mode': mode, 'hb': hb, 'last': time.time()}
        if fresh:
            self.announce(name, dial_hz, mode)
        return name

    def announce(self, name, dial_hz, mode):
        self.send(heartbeat(name, self.heartbeat_version()), 'heartbeat ' + name)
        self.send(status(name, dial_hz, mode, self.call, self.grid), f'status {name} {dial_hz} Hz')

    def send_spans(self, now):
        """One sender: the span list of the dials decoded in the last IDLE_CLOSE_S, once more when empty."""
        self.spans = {k: t for k, t in self.spans.items() if now - t <= IDLE_CLOSE_S}
        decs = sorted(self.spans)
        if decs or self.spans_sent:
            self.send(span_list(decs), f'span list {decs}')
        self.spans_sent = decs

    def tick(self):
        """Every STATUS_EVERY_S: Heartbeat + Status per live instance; Close for those gone quiet."""
        now = time.time()
        with self.wire:
            if self.one:
                self.send_spans(now)
            with self.lock:
                items = list(self.inst.items())
            for name, it in items:
                if now - it['last'] > IDLE_CLOSE_S:
                    self.send(close(name), 'close ' + name)
                    with self.lock:
                        self.inst.pop(name, None)
                else:
                    self.announce(name, it['dial'], it['mode'])

    def close_all(self):
        """Close every instance, never between a Status and its decodes; a decode after it announces anew."""
        with self.wire:
            with self.lock:
                names = list(self.inst)
                self.inst.clear()
            for name in names:
                self.send(close(name), 'close ' + name)

    def on_ftx(self, d):
        dial, df, slot, dt, mode, snr, msg = ftx_spot(d)
        if mode not in DECODE_MODE or not msg:
            return
        self.decoder = d.get('decoder') or self.decoder
        with self.wire:
            if self.one:
                now = time.time()
                new = (mode, dial) not in self.spans
                self.spans[(mode, dial)] = now
                if new:
                    self.send_spans(now)
            name = self.instance(dial, mode)
            self.send(decode(name, slot, snr, dt, df, mode, msg), f'{name} {snr:+d} {dt:.1f} {df} {msg}')

    def on_wspr(self, d):
        """A skimmer/wspr/raw decode: WSPR as a WSPRDecode; FST4W (enable_fst4w) as a Decode marked '`', as
        WSJT-X sends its own FST4W decodes."""
        with self.wire:
            self._wspr(d)

    def _wspr(self, d):
        dial = int(d.get('dial_hz') or d['freq_hz'] // 1000 * 1000)
        if d.get('mode') == 'FST4W':
            if d.get('msg'):
                name = self.instance(dial, 'FST4W')
                self.send(decode(name, float(d.get('ts', time.time())), d.get('snr', 0), d.get('dt', 0.0),
                                 int(d['freq_hz']) - dial, 'FST4W', d['msg']), f"{name} {d['msg']}")
            return
        call, grid, dbm = wspr_fields(d.get('msg', ''))
        if not call:
            return
        name = self.instance(dial, 'WSPR')
        self.send(wspr_decode(name, float(d.get('ts', time.time())), d.get('snr', 0), d.get('dt', 0.0),
                              d['freq_hz'], d.get('drift', 0), call, grid, dbm),
                  f'{name} {call} {grid} {dbm}')


def parse_dest(s):
    host, _, port = s.rpartition(':')
    return (host or '127.0.0.1', int(port)) if port.isdigit() else (s, 2237)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--to', action='append', default=[], metavar='HOST:PORT',
                   help='where to send (repeat for more; a multicast address works); default 127.0.0.1:2237')
    p.add_argument('--name', default=DEFAULT_NAME,
                   help='instance name: {band} {mode} {dial} (kHz) {call}; must hold the band or dial, and the mode, '
                        'or none of them for one sender (default "%(default)s")')
    p.add_argument('--call', default='', help='your call, shown as DE call in the Status')
    p.add_argument('--grid', default='', help='your grid, shown as DE grid in the Status')
    p.add_argument('--version', default=None,
                   help='version string in the Heartbeat (default: the release and the FT8/FT4 decoder, '
                        f'"{RELEASE} ft8_lib")')
    p.add_argument('--ttl', type=int, default=1, help='multicast TTL')
    p.add_argument('--mqtt-host', default=os.environ.get('MQTT_HOST', 'localhost'))
    p.add_argument('--mqtt-port', type=int, default=int(os.environ.get('MQTT_PORT', '1883')))
    p.add_argument('--mqtt-user', default=os.environ.get('MQTT_USER', ''))
    p.add_argument('--mqtt-pass', default=os.environ.get('MQTT_PASS', ''))
    p.add_argument('--no-wspr', action='store_true', help='leave out skimmer/wspr/raw')
    p.add_argument('--dry-run', action='store_true', help='log what would be sent, send nothing')
    p.add_argument('--log-level', default='INFO')
    a = p.parse_args()
    logging.basicConfig(level=getattr(logging, a.log_level.upper(), logging.INFO),
                        format='%(asctime)s %(levelname)s %(message)s')
    import paho.mqtt.client as mqtt

    dests = [parse_dest(s) for s in a.to] or [('127.0.0.1', 2237)]
    try:
        check_name(a.name)
    except ValueError as e:
        p.error(str(e))
    snd = Sender(dests, a.name, a.call.upper(), a.grid, a.version, a.dry_run, a.ttl)
    topics = {'skimmer/ft8/raw': snd.on_ftx}
    if not a.no_wspr:
        topics['skimmer/wspr/raw'] = snd.on_wspr

    def on_message(client, userdata, msg):
        try:
            topics[msg.topic](json.loads(msg.payload))
        except (KeyError, ValueError, TypeError) as e:
            log.debug("bad payload on %s: %s", msg.topic, e)

    def on_connect(client, userdata, flags, rc, properties=None):
        for t in topics:
            client.subscribe(t, qos=0)
        log.info("MQTT %s:%d: %s -> %s", a.mqtt_host, a.mqtt_port, ', '.join(topics),
                     ', '.join(f'{h}:{pt}' for h, pt in dests))

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f'wsjtx-udp-{os.getpid()}')
    if a.mqtt_user:
        client.username_pw_set(a.mqtt_user, a.mqtt_pass or '')
    client.on_message = on_message
    client.on_connect = on_connect
    client.connect(a.mqtt_host, a.mqtt_port, keepalive=30)
    client.loop_start()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # systemctl stop: the finally sends Close, as Ctrl-C does
    try:
        while True:
            time.sleep(STATUS_EVERY_S)
            snd.tick()
    except KeyboardInterrupt:
        pass
    finally:
        snd.close_all()
        client.loop_stop()


if __name__ == '__main__':
    main()
