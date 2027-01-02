#!/usr/bin/env python3
"""
sparkgap.py — SparkGap live CW skimmer daemon.

Streaming architecture with dynamic decoder instances:
    1. Continuous IQ stream from Red Pitaya via HPSDR Protocol 1
    2. Periodic FFT signal detection (every 5 seconds)
    3. Per-signal SSB channelization → UHSDR decoder instances
    4. Multi-speed decoding (auto + fixed WPM) per signal
    5. Decoded text collected, validated against MASTER.SCP
    6. Spots served on DX cluster telnet port

Usage:
    python3 sparkgap.py
    python3 sparkgap.py --config skimmer.json
    python3 sparkgap.py --file B1_recording.wav --start-min 15 --end-min 30
"""

import faulthandler
faulthandler.enable()

import argparse
import atexit
import asyncio
import contextlib
import json
import logging
import os
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import itertools
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone

import numpy as np
from scipy.signal import decimate as scipy_decimate

from hpsdr_receiver import HPSDRReceiver, discover
from flex_iq import FlexIQReceiver
import flex_iq
from telnet_server import SpotTelnetServer

log = logging.getLogger('sparkgap')


# ---------------------------------------------------------------------------
# MQTT publisher for FT8 spots → pskr_feeder.py (best-effort, fail-silent).
# Spots also flow via telnet :7300 — broker outage doesn't break that path.
# ---------------------------------------------------------------------------
_mqtt_pub = None
_mqtt_pub_init_failed = False

# GUI feed (feed_server.FeedServer) when the gui_feed config block is set; None otherwise.
_gui_feed = None
# live mode's link to the SparkGap server's process hub (process_link.ProcessLink); None otherwise.
_link = None
_config_path = None   # the config file SparkGap runs with, for the GUI status page



def _gui_settings(cfg, sample_rate):
    """Settings in effect for the GUI's config tab: values and keys left at their default.
    Defaults mirror where each key is read."""
    import rbn_known
    rule = _spot_rule_name(cfg)
    gates = rule == 'repeat'
    rule = 'gates' if gates else rule        # spot_rule "repeat" runs the Gated Rule (spot_rule2)
    validation = cfg.get('spot_validation') or None
    validation = None if validation == 'off' else validation
    validation = validation or ('normal' if gates else None)   # the Gated Rule applies normal when off
    calls = cfg.get('spot_validation_calls') if validation else None
    eff = {
        'callsign': cfg.get('callsign', ''),
        'cw_decoder': cfg.get('cw_decoder', 'itila2'),
        'itila2_afc': bool(cfg.get('itila2_afc', False)) if _itila2_family(cfg) else None,
        'itila2_tone_lock_hz': (_tone_lock_gate(cfg.get('itila2_tone_lock_hz')) or None)
                               if _itila2_family(cfg) else None,
        'sample_rate': sample_rate,
        'flex_daxiq_channel': cfg.get('flex_daxiq_channel', 1) if cfg.get('sdr_type') == 'flex' else None,
        'telnet_port': cfg.get('telnet_port', 7300),
        'enable_ft8': bool(cfg.get('enable_ft8', True)),
        'enable_ft4': bool(cfg.get('enable_ft4', False)),
        'ftx_decoder': str(cfg.get('ftx_decoder', 'ft8_lib')).lower(),
        'jt9_depth': _jt9_depth(cfg) if str(cfg.get('ftx_decoder', '')).lower() == 'jt9' else None,
        'enable_wspr': bool(cfg.get('enable_wspr', False)),
        'enable_fst4w': bool(cfg.get('enable_fst4w', False)),
        'spot_rule': rule,
        'spot_rule_clip_busts': calls in ('rbn', 'rbn+skcc') and cfg.get('spot_rule_clip_busts') is not False,
        'itila_window_sec': float(cfg.get('itila_window_sec', 60.0)),
        'itila_max_bins': int(cfg.get('itila_max_bins', 200)),
        'itila_decode_threads': int(cfg.get('itila_decode_threads', 1)),
        'spot_validation': validation or 'off',
        'spot_validation_calls': calls or ('none' if validation else 'off'),
        'rbn_known_days': int(cfg.get('rbn_known_days', rbn_known.DAYS))
                          if calls in ('rbn', 'rbn+skcc') else None,
    }
    defaults = [k for k in eff if k not in cfg and k != 'sample_rate']
    return eff, defaults


def _why_answer(rule, call, khz):
    """A why message from SparkGap Web (cdub89/SparkGap#51 R10): the gate rule's newest decision on
    call within 1 kHz of khz, in plain words (spot_rule2.said); the debug log keeps the gate."""
    if rule is None:
        return "No spot rule running"
    d = rule.latest(call, khz)
    if d is None:
        return "No decision on this call yet"
    from spot_rule2 import said
    return said(*d)


def _start_gui_feed(cfg, bands, sample_rate, managers):
    """Start the GUI feed and give each band's manager a spectrum tap. bands: [(name, center_hz)]."""
    global _gui_feed
    if not cfg.get('gui_feed'):
        return
    import feed_server
    try:
        _gui_feed = feed_server.FeedServer(cfg['gui_feed'], {
            'call': cfg.get('callsign', ''), 'decoder': cfg.get('cw_decoder', 'itila2'),
            **dict(zip(('config', 'config_defaults'),
                       _gui_settings(cfg, sample_rate))),
            'bands': [{'name': n, 'center_khz': c / 1000.0, 'span_khz': sample_rate / 1000.0}
                      for n, c in bands],
            'run': {'config': _config_path, 'log': feed_server.log_file(),
                    'started': round(time.time())}})
    except (ValueError, OSError) as e:
        log.error("GUI feed not started: %s", e)
        return
    _gui_feed.start()
    for (_, center_hz), mgr in zip(bands, managers):
        mgr._spectrum_tap = feed_server.SpectrumTap(_gui_feed, sample_rate, center_hz)
    _gui_feed.proc = feed_server.ProcessStats()


def _start_link(skimmer, receivers):
    """Link this live copy to the server's process hub as skimmer <config name>: its state and
    receivers, and a stop command. Without a server the link keeps trying and the copy runs on."""
    global _link
    from process_link import ProcessLink

    def on_command(cmd, args):
        if cmd == 'note':    # who asked the server for what is about to happen to this copy
            log.info("Server: %s", str(args.get('text', ''))[:200])
            return True, "noted"
        if cmd == 'pause':   # SparkGap Web's Pause and Play: no new bins while the operator transmits
            on = args.get('on')
            if not isinstance(on, bool):
                return False, "pause: on must be true or false"
            skimmer._pause_ask = on   # the state run() keeps the scanners at: they are freed and made there
            return True, "paused" if on else "playing"
        if cmd != 'stop':
            return False, f"unknown command {cmd}"
        log.info("Stop asked by the server: shutting down...")
        skimmer.running = False
        return True, "stopping"

    name = os.path.basename(_config_path or 'sparkgap').split('.')[0]
    _link = ProcessLink('skimmer', name, on_command).start()
    _link.status(state='live', receivers=receivers,
                 feed_port=_gui_feed.port if _gui_feed is not None and _gui_feed.server else None,
                 telnet_port=skimmer.cfg.get('telnet_port', 7300), spots=0)


def _publish_gui_status(managers, spots, uptime_s, extra=None):
    """Status for the GUI: bins across bands, spots, CPU and memory; extra: the station's health."""
    bins = 0
    for mgr in managers:
        w = getattr(mgr, '_itila_scanner', None)
        sc = getattr(w, '_sc', None) if w else None
        if sc and sc._h:
            bins += sc._lib.itila_sc_bin_count(sc._h)
    proc = _gui_feed.proc.sample()
    _gui_feed.publish_status(dict(proc, bins=bins, spots=spots,
                                  uptime_s=round(uptime_s),
                                  decode_khz=[getattr(m, 'decode_khz', None) for m in managers],
                                  **(extra or {})))
    return proc
_GRID_RE = re.compile(r'^[A-R]{2}[0-9]{2}([a-x]{2})?$')

def _get_mqtt_publisher():
    global _mqtt_pub, _mqtt_pub_init_failed
    if _mqtt_pub is not None or _mqtt_pub_init_failed:
        return _mqtt_pub
    try:
        import paho.mqtt.client as mqtt
        host = os.environ.get('MQTT_HOST', 'localhost')
        port = int(os.environ.get('MQTT_PORT', '1883'))
        user = os.environ.get('MQTT_USER', '')
        password = os.environ.get('MQTT_PASS', '')
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                        client_id='sparkgap-ft8-pub')
        if user:
            c.username_pw_set(user, password)
        c.connect(host, port, keepalive=60)
        c.loop_start()
        _mqtt_pub = c
        log.info("FT8 MQTT publisher connected: %s:%d → skimmer/ft8/raw", host, port)
        return c
    except Exception as e:
        log.warning("FT8 MQTT publisher init failed (will not retry): %s", e)
        _mqtt_pub_init_failed = True
        return None


# ---------------------------------------------------------------------------
# Fast C receiver for HPSDR Protocol 1 (multi-band)
# ---------------------------------------------------------------------------
_hpsdr_fast_lib = None
def _get_hpsdr_fast():
    global _hpsdr_fast_lib
    if _hpsdr_fast_lib is None:
        import ctypes as _ct
        try:
            lib = _ct.CDLL('./libhpsdr_fast.so')
            lib.hpsdr_create.restype = _ct.c_void_p
            if hasattr(lib, 'hpsdr_create_listen'):      # a local port of its own (behind hpsdr_proxy.py)
                lib.hpsdr_create_listen.restype = _ct.c_void_p
                lib.hpsdr_create_listen.argtypes = [_ct.c_char_p, _ct.c_int, _ct.c_int, _ct.c_int,
                                                    _ct.c_int, _ct.c_int]
            lib.hpsdr_create.argtypes = [_ct.c_char_p, _ct.c_int, _ct.c_int,
                                          _ct.c_int, _ct.c_int]
            lib.hpsdr_set_freq.restype = None
            lib.hpsdr_set_freq.argtypes = [_ct.c_void_p, _ct.c_int, _ct.c_uint32]
            lib.hpsdr_start.restype = None
            lib.hpsdr_start.argtypes = [_ct.c_void_p]
            lib.hpsdr_stop.restype = None
            lib.hpsdr_stop.argtypes = [_ct.c_void_p]
            lib.hpsdr_destroy.restype = None
            lib.hpsdr_destroy.argtypes = [_ct.c_void_p]
            lib.hpsdr_drain.restype = _ct.c_int
            lib.hpsdr_drain.argtypes = [_ct.c_void_p, _ct.c_int,
                                         _ct.POINTER(_ct.c_double),
                                         _ct.POINTER(_ct.c_double), _ct.c_int]
            lib.hpsdr_available.restype = _ct.c_int
            lib.hpsdr_available.argtypes = [_ct.c_void_p, _ct.c_int]
            lib.hpsdr_pkt_count.restype = _ct.c_uint64
            lib.hpsdr_pkt_count.argtypes = [_ct.c_void_p]
            lib.hpsdr_drop_count.restype = _ct.c_uint64
            lib.hpsdr_drop_count.argtypes = [_ct.c_void_p]
            if hasattr(lib, 'hpsdr_result_drops'):          # older libhpsdr_fast.so: no count
                lib.hpsdr_result_drops.restype = _ct.c_uint64
                lib.hpsdr_result_drops.argtypes = [_ct.c_void_p, _ct.c_int]
            lib.hpsdr_n_receivers.restype = _ct.c_int
            lib.hpsdr_n_receivers.argtypes = [_ct.c_void_p]
            lib.hpsdr_drain_to_scanner.restype = _ct.c_int
            lib.hpsdr_drain_to_scanner.argtypes = [
                _ct.c_void_p, _ct.c_int, _ct.c_void_p, _ct.c_double,
                _ct.c_void_p]  # feed_fn pointer
            lib.hpsdr_set_scanner.restype = None
            lib.hpsdr_set_scanner.argtypes = [
                _ct.c_void_p, _ct.c_int, _ct.c_void_p,
                _ct.c_void_p, _ct.c_double]
            lib.hpsdr_set_decode.restype = None
            lib.hpsdr_set_decode.argtypes = [
                _ct.c_void_p, _ct.c_void_p, _ct.c_int]
            # Per-RX decode setup — used to selectively skip C decode for
            # certain RX (e.g. PFB scanners with different struct layout
            # and envelope rate from per-bin ITILA scanner).  Optional;
            # falls back gracefully if libhpsdr_fast doesn't export it.
            try:
                lib.hpsdr_set_rx_decode.restype = None
                lib.hpsdr_set_rx_decode.argtypes = [
                    _ct.c_void_p, _ct.c_int, _ct.c_void_p, _ct.c_int]
            except AttributeError:
                pass
            # Spectrum tap for the GUI feed's waterfall; optional, older builds lack it.
            try:
                lib.hpsdr_tap_enable.restype = _ct.c_int
                lib.hpsdr_tap_enable.argtypes = [_ct.c_void_p, _ct.c_int]
                lib.hpsdr_tap_read.restype = _ct.c_int
                lib.hpsdr_tap_read.argtypes = [_ct.c_void_p, _ct.c_int, _ct.POINTER(_ct.c_uint64),
                                               _ct.c_void_p, _ct.c_void_p, _ct.c_int]
            except AttributeError:
                pass
            lib.hpsdr_start_worker.restype = None
            lib.hpsdr_start_worker.argtypes = [_ct.c_void_p]
            lib.hpsdr_stop_worker.restype = None
            lib.hpsdr_stop_worker.argtypes = [_ct.c_void_p]
            lib.hpsdr_set_ft8.restype = None
            lib.hpsdr_set_ft8.argtypes = [
                _ct.c_void_p, _ct.c_int, _ct.c_double,
                _ct.c_double, _ct.c_char_p]
            lib.hpsdr_poll_results.restype = _ct.c_int
            lib.hpsdr_poll_results.argtypes = [
                _ct.c_void_p, _ct.c_void_p, _ct.c_int]
            lib.hpsdr_enable_ft8.restype = None
            lib.hpsdr_enable_ft8.argtypes = [
                _ct.c_void_p, _ct.c_int, _ct.c_double, _ct.c_double]
            lib.hpsdr_ft8_swap_read.restype = _ct.c_int
            lib.hpsdr_ft8_swap_read.argtypes = [
                _ct.c_void_p, _ct.c_int,
                _ct.POINTER(_ct.c_float), _ct.POINTER(_ct.c_float),
                _ct.c_int, _ct.POINTER(_ct.c_double)]
            try:
                lib.hpsdr_iq_snapshot_read.restype = _ct.c_int
                lib.hpsdr_iq_snapshot_read.argtypes = [
                    _ct.c_void_p, _ct.c_int,
                    _ct.POINTER(_ct.c_float), _ct.POINTER(_ct.c_float),
                    _ct.c_int, _ct.POINTER(_ct.c_double)]
            except AttributeError:
                pass
            try:
                lib.hpsdr_pkt_lost.restype = _ct.c_uint64
                lib.hpsdr_pkt_lost.argtypes = [_ct.c_void_p]
            except AttributeError:
                pass
            try:
                lib.hpsdr_disable_ft8.restype = None
                lib.hpsdr_disable_ft8.argtypes = [_ct.c_void_p, _ct.c_int]
            except AttributeError:
                pass
            try:
                lib.hpsdr_set_restart_after.argtypes = [_ct.c_void_p, _ct.c_double]
                lib.hpsdr_restarts.restype = _ct.c_uint64
                lib.hpsdr_restarts.argtypes = [_ct.c_void_p]
            except AttributeError:
                pass
            _hpsdr_fast_lib = lib
            log.info("Loaded libhpsdr_fast.so (C receiver)")
        except OSError:
            log.warning("libhpsdr_fast.so not found — falling back to Python receiver")
            _hpsdr_fast_lib = False
    return _hpsdr_fast_lib if _hpsdr_fast_lib else None


class _CReceiver:
    """Drop-in replacement for HPSDRReceiver using C receive thread."""

    def __init__(self, ip, port, n_receivers, sample_rate, lna_gain=20, restart_after_s=30.0, listen_port=None):
        import ctypes as _ct
        self.ip = ip
        self._health_pkts = (0, time.time())
        self._restarts_seen = 0
        self.lib = _get_hpsdr_fast()
        self.n_receivers = n_receivers
        self.sample_rate = sample_rate
        self._h = None
        if self.lib:
            own_port = bool(listen_port and listen_port != port)
            if own_port and not hasattr(self.lib, 'hpsdr_create_listen'):
                log.warning("hpsdr_listen_port %d: libhpsdr_fast.so has no hpsdr_create_listen (an old build: "
                            "make -B libhpsdr_fast.so); receiving on port %d", listen_port, port)
            if own_port and hasattr(self.lib, 'hpsdr_create_listen'):
                self._h = _ct.c_void_p(self.lib.hpsdr_create_listen(
                    ip.encode(), port, listen_port, n_receivers, sample_rate, lna_gain))
            else:
                self._h = _ct.c_void_p(self.lib.hpsdr_create(
                    ip.encode(), port, n_receivers, sample_rate, lna_gain))
            if not self._h:
                log.error("hpsdr_create failed")
            elif hasattr(self.lib, 'hpsdr_set_restart_after'):
                self.lib.hpsdr_set_restart_after(self._h, float(restart_after_s))

    def restarts(self):
        """How many times the receive thread re-sent the start sequence after silence; logs new ones."""
        if not self._h or not self.lib or not hasattr(self.lib, 'hpsdr_restarts'):
            return 0
        n = self.lib.hpsdr_restarts(self._h)
        if n > self._restarts_seen:
            log.warning("Receiver: no IQ from %s, sent the start sequence again (%d time%s so far)",
                        self.ip, n, '' if n == 1 else 's')
            self._restarts_seen = n
        return n

    def set_frequency(self, rx_index, freq_hz):
        if self._h and self.lib:
            self.lib.hpsdr_set_freq(self._h, rx_index, int(freq_hz))

    def start(self):
        if self._h and self.lib:
            self.lib.hpsdr_start(self._h)
            log.info("C receiver started: %d receivers at %d Hz",
                     self.n_receivers, self.sample_rate)

    def stop(self):
        if self._h and self.lib:
            self.lib.hpsdr_stop(self._h)
            log.info("C receiver stopped (pkts=%d drops=%d)",
                     self.lib.hpsdr_pkt_count(self._h),
                     self.lib.hpsdr_drop_count(self._h))

    def drain(self, rx_index, max_n):
        """Drain up to max_n IQ samples for receiver rx_index.
        Returns (i_array, q_array) as numpy float64."""
        import ctypes as _ct
        if not self._h or not self.lib:
            return np.zeros(0), np.zeros(0)
        i_buf = np.empty(max_n, dtype=np.float64)
        q_buf = np.empty(max_n, dtype=np.float64)
        n = self.lib.hpsdr_drain(self._h, rx_index,
                                  i_buf.ctypes.data_as(_ct.POINTER(_ct.c_double)),
                                  q_buf.ctypes.data_as(_ct.POINTER(_ct.c_double)),
                                  max_n)
        return i_buf[:n], q_buf[:n]

    def available(self, rx_index):
        if not self._h or not self.lib:
            return 0
        return self.lib.hpsdr_available(self._h, rx_index)

    def health(self):
        """Radio state for the GUI status page: packets, drops, and whether they still arrive."""
        pkts = self.lib.hpsdr_pkt_count(self._h) if self._h and self.lib else 0
        drops = self.lib.hpsdr_drop_count(self._h) if self._h and self.lib else 0
        last, t = self._health_pkts
        now = time.time()
        rate = (pkts - last) / (now - t) if now > t else 0.0
        self._health_pkts = (pkts, now)
        return {'type': 'hpsdr', 'address': self.ip, 'state': 'live' if pkts > last else 'waiting',
                'packets': pkts, 'lost': drops, 'pkt_per_s': round(rate), 'restarts': self.restarts()}

    def tap_enable(self, on):
        """GUI feed waterfall: have the C worker copy IQ into its spectrum taps. False when the
        library has no tap or memory ran out."""
        if not self._h or not self.lib or not hasattr(self.lib, 'hpsdr_tap_enable'):
            return False
        return self.lib.hpsdr_tap_enable(self._h, 1 if on else 0) == 0

    def tap_read(self, rx_index, max_n=65536):
        """Tap samples of rx_index since the last read, as float32 (I, Q)."""
        import ctypes as _ct
        if not hasattr(self, '_tap_pos'):
            self._tap_pos = [_ct.c_uint64(0) for _ in range(self.n_receivers)]
            self._tap_buf = (np.empty(max_n, dtype=np.float32), np.empty(max_n, dtype=np.float32))
        i_buf, q_buf = self._tap_buf
        n = self.lib.hpsdr_tap_read(self._h, rx_index, _ct.byref(self._tap_pos[rx_index]),
                                    i_buf.ctypes.data, q_buf.ctypes.data, len(i_buf))
        return i_buf[:n], q_buf[:n]

    def drain_to_scanner(self, rx_index, scanner_sc):
        """Drain IQ and feed directly to ITILA scanner in C — zero Python overhead."""
        if not self._h or not self.lib or not scanner_sc or not scanner_sc._h:
            return 0
        import ctypes as _ct
        # Get raw function pointer from the SAME library Python loaded
        feed_ptr = _ct.cast(scanner_sc._lib.itila_sc_feed_iq,
                            _ct.c_void_p)
        return self.lib.hpsdr_drain_to_scanner(
            self._h, rx_index,
            scanner_sc._h, _ct.c_double(8388608.0),
            feed_ptr)

    def destroy(self):
        if self._h and self.lib:
            self.lib.hpsdr_destroy(self._h)
            self._h = None

CALL_RE = re.compile(
    r'(?<![A-Z0-9])'
    r'('
    r'[A-Z0-9]{1,3}/[A-Z0-9]{1,2}\d{1,2}[A-Z]{1,4}'   # PREFIX/CALL: PJ2/AG3I, VE3/WF8Z
    r'|'
    r'[A-Z0-9]{1,2}\d{1,2}[A-Z]{1,4}(?:/[A-Z0-9]{1,4})?'  # CALL or CALL/SUFFIX: W1AW/0, K9MA/P
    r')'
    r'(?![A-Z0-9])'
)
FALSE_POSITIVES = {
    'CQ', 'TEST', 'QRZ', 'DE', 'TU', '5NN', '599', 'RST',
    'QSL', 'QTH', 'QRL', 'CFM', 'PSE', 'TNX', 'TKS',
    'BT', 'AR', 'SK', 'KN', 'AS', 'EE5E', 'TT5T',
}
CQ_PATTERNS = re.compile(r'\b(CQ|TEST|QRZ|QRL|CWT|SST|MST|FD|SS|NA|UP)\b', re.IGNORECASE)

# IARU Region 2 CW skimmer windows (kHz).  Each entry:
#   (cw_lo, cw_hi_excluding_ft4, cw_hi_including_ft4_zone, ft8_freq_khz)
#
# cw_hi_excluding_ft4: tight upper edge, stops below FT4 if FT4 is in CW area
# cw_hi_including_ft4_zone: extended upper edge, includes FT4 zone — useful
#   on bands where FT4 sits between CW and FT8 (40m), since CW operators
#   regularly drift into the FT4 zone in contests (FT4 less popular than FT8)
# ft8_freq_khz: documented for reference; window stops below this when
#   exclude_ft8_freqs is True (the default)
#
# On bands where FT4 > FT8 (20m, 15m, 10m), the FT4 zone is unreachable from
# the CW segment via a single window; the two _hi values are equal.
CW_BAND_PLAN_R2 = [
    # (lo,    hi_no_ft4, hi_with_ft4, ft8)
    (1810,   1995,      1995,         0),       # 160m — no FT8/FT4 in window
    (3500,   3570,      3570,         3573),    # 80m
    (7000,   7045,      7070,         7074),    # 40m   — FT4=7047.5
    (10100,  10135,     10135,        10136),   # 30m   — no FT4
    (14000,  14070,     14070,        14074),   # 20m   — FT4=14080 above FT8 (unreachable)
    (18068,  18095,     18095,        18100),   # 17m   — no FT4
    (21000,  21070,     21070,        21074),   # 15m   — FT4=21140 above FT8 (unreachable)
    (24890,  24913,     24913,        24915),   # 12m   — no FT4
    (28000,  28070,     28070,        28074),   # 10m   — FT4=28180 above FT8 (unreachable)
    (50000,  50100,     50100,        0),       # 6m    — CW 50.000-50.100; FT8 50.313 is a second receiver's
]

# Whole CW segment (cw_whole_segment, on by default; cdub89/SparkGap#48): the CW window runs from the
# band's lower edge to the top of the US CW/data segment, as far as the IQ span reaches, and the
# digital dials inside are skipped zones instead of ending the window. Before, each band stopped
# below FT8 (40m 7000-7070), so CQs at 7.114 or 14.080 were never decoded.
# The window's bottom where the CW segment starts below the band plan's row (which names bands and sets
# their default centres): 160m CW starts at 1800 in IARU Region 2 (1810 is Region 1's edge). ARRL 160
# 2026, night 1: 50 of the 65 runners K3LR spotted at dusk and dawn and WF8Z-1 never decoded were at
# 1802-1809.5 kHz (N0AV, KS9W, K2QO, KC4WQ ...).
CW_SEGMENT_BOTTOM_KHZ = {1810: 1800}
CW_SEGMENT_TOP_KHZ = {1810: 2000, 3500: 3600, 7000: 7125, 10100: 10150, 14000: 14150,
                      18068: 18110, 21000: 21200, 24890: 24930, 28000: 28300, 50000: 50100}
# Dials skipped inside the segment, each from CW_SKIP_BELOW_KHZ under it to CW_SKIP_ABOVE_KHZ over
# it (the 3 kHz of audio above the dial): FT8 and JS8, and FT4 where CW does not reach it (30m,
# 17m, 15m, 12m, 10m: 21140 was half the extra 15m decoding on the SS replay and gave no spot), with
# exclude_ft8_freqs (the default). FT4 on 80m, 40m and 20m only with exclude_ft4_freqs: CW drifts
# into 7047.5 and 14080 in contests (K2YY CQ on 14080.2, confirmed), as before.
CW_SKIP_FT8_KHZ = (1840, 3573, 3578, 7074, 7078, 10136, 10140, 14074, 14078, 18100, 18104,
                   21074, 21078, 21140, 24915, 24919, 28074, 28078, 28180)
CW_SKIP_FT4_KHZ = (3575, 7047.5, 14080)
CW_SKIP_BELOW_KHZ, CW_SKIP_ABOVE_KHZ = 0.5, 3.5
CW_SKIP_HOLD_SEC = 1e8       # an exclusion zone that never lapses


# Band names for the config's bands[]: each is centred so the band's lower CW edge above sits
# BAND_EDGE_MARGIN of the sample rate inside the IQ span, past the receiver's roll-off: a
# FLEX-6400 is flat from 8.3% in at 48 and 96 kHz, a Red Pitaya from ~3% at 192 kHz (#63)
BANDS = dict(zip(('160m', '80m', '40m', '30m', '20m', '17m', '15m', '12m', '10m', '6m'),
                 (row[0] for row in CW_BAND_PLAN_R2)))
BAND_EDGE_MARGIN = 0.10
# Named receivers with a centre of their own, kHz (cdub89/SparkGap#57): 10m-beacons covers 28129-28300 at
# 192 kHz, where RBN's beacon list puts almost every HF beacon; plain 10m stops at 28154.
BAND_CENTRES_KHZ = {'10m-beacons': 28225}


def band_known(name):
    """A band name SparkGap accepts: a band of the plan or a named receiver."""
    return isinstance(name, str) and (name in BANDS or name in BAND_CENTRES_KHZ)


def band_center_hz(name, sample_rate):
    """Centre for a named band: its lower CW edge plus 0.4 of the IQ span, or its own centre."""
    if name in BAND_CENTRES_KHZ:
        return BAND_CENTRES_KHZ[name] * 1000
    return BANDS[name] * 1000 + round(sample_rate * (0.5 - BAND_EDGE_MARGIN))


def _log_result_drops(lib, h, n_rx, names, seen):
    """The C receiver's result ring (256 decodes, all bands) drops what finds it full: each receiver's new
    losses since the last look, logged as a warning with its band (cdub89/SparkGap#91 B4). Returns the
    counts seen. Nothing with an older libhpsdr_fast.so that has no count."""
    if not hasattr(lib, 'hpsdr_result_drops'):
        return seen
    now = {}
    for rx in range(n_rx):
        n = int(lib.hpsdr_result_drops(h, rx))
        now[rx] = n
        if n > seen.get(rx, 0):
            log.warning("Result ring full: %d decodes of %s dropped since the last health check (%d since start)",
                        n - seen.get(rx, 0), names.get(rx, f"rx{rx}"), n)
    return now


def file_band_name(center_khz):
    """The bands[] name of a recording centred at center_khz (file mode's per_band_min_snr), else None."""
    for name, khz in BAND_CENTRES_KHZ.items():
        if abs(khz - center_khz) < 1:
            return name
    below = [(edge, name) for name, edge in BANDS.items() if edge <= center_khz < edge + 200]
    return max(below)[1] if below else None   # the band whose lower edge is just under the centre


def _rbn_utc(t):
    return time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(t))


def _rbn_spotter(cfg):
    """The spotter ID RBN's archive keeps: callsign plus skimmer_suffix, except the default "-#"."""
    suffix = cfg.get('skimmer_suffix', '-#') or ''
    return cfg.get('callsign', '') + ('' if suffix == '-#' else suffix)


def _listed_beacons(config):
    """spot_rule_beacons: RBN's beacon list from rbn_known_dir (spot_rule2.listed_beacons)."""
    from spot_rule2 import listed_beacons
    return listed_beacons(config)


def _beacon_homes(config):
    """Gate 12's beacon homes: RBN's list and the beacons its archives placed (spot_rule2.beacon_homes)."""
    from spot_rule2 import beacon_homes
    return beacon_homes(config)


def _log_rbn_row(callsign, freq_khz, call, snr, wpm, t, tx_mode='CW', beacons=None):
    """A spot for RBN as the archive row RBN would store (UTC, 0.1 kHz), for scoring a run before it is on RBN.
    wpm is the speed column: WPM for CW, baud for RTTY. The mode column is the feeder's type: NCDXF B or
    BEACON for a beacon (spot_rule2.beacon_kind, beacons = RBN's list with spot_rule_beacons), else CQ."""
    from spot_rule2 import beacon_kind
    kind = beacon_kind(call, freq_khz, beacons)
    band = SpotTracker._band_id_for_freq(freq_khz)
    log.info("RBN: %s,,,%.1f,%s,%s,,,%s,%d,%s,%d,%s", callsign.upper(), freq_khz,
             '%dm' % band if band else '', call, 'NCDXF B' if kind == 'NCDXF' else 'BEACON' if kind else 'CQ',
             round(snr), _rbn_utc(t), wpm, tx_mode)


def _log_rbn_node(callsign, grid):
    """The node's call and locator, which the archive row has no column for; a grid that is not Maidenhead is left out."""
    grid = (grid or '').strip()
    ok = re.fullmatch(r'[A-Ra-r]{2}[0-9]{2}([A-Xa-x]{2})?', grid)
    log.info("RBN node: %s%s", callsign.upper(), ' ' + grid[:2].upper() + grid[2:4] + grid[4:].lower() if ok else '')


def _log_rbn_span(t, centres_khz, rate):
    """The spans the run listens to from t on, one per band."""
    log.info("RBN span: %s %s", _rbn_utc(t), ' '.join(
        '%.1f-%.1f' % (c - rate / 2000, c + rate / 2000) for c in centres_khz))


def _decode_span(bmin, bmax, center_khz, sample_rate):
    """The CW window as decoded: the band plan's segment cut to the IQ span around the centre."""
    half = sample_rate / 2000.0
    return (max(bmin, center_khz - half), min(bmax, center_khz + half))


def _derive_cw_window(center_khz, exclude_ft8=True, exclude_ft4=False, whole_segment=False):
    """Look up the CW window for the IARU R2 band containing center_khz.

    Returns (cw_min_khz, cw_max_khz) or None if center_khz doesn't fall
    near any known band.  The "near" criterion is ±200 kHz of either edge
    so it works whether the receiver center is above, inside, or below
    the CW segment.

    Defaults match WF8Z preference (2026-05-25): FT8 zones excluded
    (phantom bin source on noisy 10m, also general waste), FT4 zones
    included (CW drift in contests is real).  Override via config flags.
    whole_segment: up to CW_SEGMENT_TOP_KHZ instead; _cw_skip_zones() gives the dials to skip.
    """
    for lo, hi_no_ft4, hi_with_ft4, ft8 in CW_BAND_PLAN_R2:
        if lo - 200 <= center_khz <= hi_with_ft4 + 200:
            if whole_segment:
                return float(CW_SEGMENT_BOTTOM_KHZ.get(lo, lo)), float(CW_SEGMENT_TOP_KHZ[lo])
            hi = hi_no_ft4 if exclude_ft4 else hi_with_ft4
            if not exclude_ft8 and ft8 > 0:
                # Caller doesn't want FT8 excluded — extend upper edge past
                # the FT8 freq.  Rare; useful only for FT8-carrier studies.
                hi = max(hi, ft8 + 5)
            return float(CW_SEGMENT_BOTTOM_KHZ.get(lo, lo)), float(hi)
    return None


def _cw_skip_zones(bmin, bmax, exclude_ft8=True, exclude_ft4=False):
    """(lo, hi) kHz zones inside [bmin, bmax] the CW scanner skips with cw_whole_segment, merged."""
    dials = (CW_SKIP_FT8_KHZ if exclude_ft8 else ()) + (CW_SKIP_FT4_KHZ if exclude_ft4 else ())
    zones = []
    for lo, hi in sorted((d - CW_SKIP_BELOW_KHZ, d + CW_SKIP_ABOVE_KHZ) for d in dials):
        if hi < bmin or lo > bmax:
            continue
        if zones and lo <= zones[-1][1]:
            zones[-1] = (zones[-1][0], max(zones[-1][1], hi))
        else:
            zones.append((lo, hi))
    return zones


def load_callsign_db(scp_path='MASTER.SCP', add_path='add_calls.txt',
                     blacklist_path='blacklist.txt'):
    calls = set()
    if os.path.exists(scp_path):
        with open(scp_path) as f:
            for line in f:
                line = line.strip().upper()
                if line and not line.startswith('#'):
                    calls.add(line)
    add_calls = set()
    if add_path and os.path.exists(add_path):
        with open(add_path) as f:
            for line in f:
                line = line.strip().upper()
                if line:
                    add_calls.add(line)
    calls |= add_calls
    blacklist = set()
    if blacklist_path and os.path.exists(blacklist_path):
        with open(blacklist_path) as f:
            for line in f:
                # Strip end-of-line comments and surrounding whitespace,
                # then skip empty lines and full-line comments.
                line = line.split('#', 1)[0].strip().upper()
                if line:
                    blacklist.add(line)
    log.info("Database: %d calls (%d add_calls) + %d blacklisted",
             len(calls), len(add_calls), len(blacklist))
    return calls, blacklist, add_calls


CW_TONE = 700       # Hz — matches natural tone placement from channelizer
DECODER_RATE = 12000  # UHSDR decoder sample rate
FT8_DECODER_BUILT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ft8_lib', 'decode_ft8')
FT8_DECODER_OLD = '/home/sparkgap/decode_ft8'   # where WF8Z's install has it


FT8_SLOT_S = 15.0
FT8_SLOT_OFFSETS_S = (-0.5, 0.5)    # windows per slot, from its start (:00/:15/:30/:45)
FT4_SLOT_S = 7.5                    # enable_ft4: FT4's slots, decoded as FT8's (decode_ft8 -ft4)
FT4_SLOT_OFFSETS_S = (-0.5, 0.5)
# ftx_decoder "jt9": WSJT-X's own decoder (jt9 -8 / -5, GPL, a separate program) in place of decode_ft8.
# Same slices; one window per slot from its start, as WSJT-X records (jt9 finds the signal's time itself:
# two windows gave it 849 decodes against 852 for one on the SS recording). jt9_depth 1-3 is WSJT-X's
# decoding depth. On that recording (20m, 11-08 13:59Z, 10 min) per band and minute: decode_ft8 60 FT8 / 20
# FT4 decodes for 0.2 s CPU; jt9 depth 1 85 / 27 for 2.6 s; depth 2 103 / 32 for 9.2 s.
JT9_SLOT_OFFSETS_S = (0.0,)
_JT9_AP = re.compile(r"\s+a\d+\s*$")       # jt9 marks an a-priori decode with a1..a7 after the message


def ft8_window_starts(t0, n, rate=12000, offsets=FT8_SLOT_OFFSETS_S, slot_s=FT8_SLOT_S):
    """Start samples of the slot_s windows (FT8 15 s, FT4 7.5 s) decoded in a buffer of n samples whose
    first sample was taken at wall time t0: one per offset around each slot that fits. Two per slot
    gave 97-99% of the old 1 s sliding windows' decodes for an eighth of the decode_ft8 runs (PA QSO
    Party recording, 20m and 40m). t0 <= 0 (unknown) keeps the sliding windows, 0 to 45 s in 1 s steps."""
    win = int(slot_s * rate)
    if t0 <= 0:
        return list(range(0, n - win + 1, rate))
    starts = set()
    slot = (-t0) % slot_s - slot_s                # the slot that began just before the buffer
    while slot * rate < n:
        for d in offsets:
            k = int(round((slot + d) * rate))
            if k < 0:
                if slot < 0:                   # the slot began before the buffer: no whole one here
                    continue
                k = 0                          # it begins just inside: its early window starts at 0
            if k + win <= n:
                starts.add(k)
        slot += slot_s
    return sorted(starts)


def ft8_slot_dt(window_t, time_sec):
    """A decode's DT as WSJT-X shows it: when the transmission started (the window's wall time plus
    decode_ft8's time_sec, which counts from the window start) less its slot's start plus 0.5 s."""
    return ((window_t + time_sec - 0.5 + FT8_SLOT_S / 2) % FT8_SLOT_S) - FT8_SLOT_S / 2


def ftx_slot_time(tx_t, slot_s):
    """(slot start epoch, DT) of a transmission that began at wall time tx_t: the slot it belongs to and how
    far it started from that slot's start plus 0.5 s, as WSJT-X shows DT (FT8 15 s slots, FT4 7.5 s)."""
    slot = round((tx_t - 0.5) / slot_s) * slot_s
    return slot, round(tx_t - 0.5 - slot, 2)


class Ft8ClockWatch:
    """Warns when FT8 decodes' DT sits far from 0, the sign of a PC clock that is off: aligned
    windows cover a transmission from about 1 s early to 2.3 s late on the clock (cdub89, #76).
    Per cycle the median DT of its decodes; over the last `minutes` cycles with enough decodes,
    the median of those; a warning at most every `every_s`. With the clock right the median sits
    near +0.3 s (our node, 3,437 decodes: +0.28 s, quartiles +0.20 / +0.36), so 1 s leaves room."""

    def __init__(self, limit_s=1.0, minutes=10, min_decodes=5, every_s=600.0):
        from collections import deque
        self.limit_s, self.min_decodes, self.every_s = limit_s, min_decodes, every_s
        self.cycles = deque(maxlen=minutes)
        self.last_warn = None

    def add(self, dts, now):
        """One cycle's DTs; returns the cycle's median (None if too few) and a warning or None."""
        med = float(np.median(dts)) if len(dts) >= self.min_decodes else None
        if med is not None:
            self.cycles.append(med)
        warn = None
        if len(self.cycles) >= max(3, self.cycles.maxlen // 2):
            m = float(np.median(self.cycles))
            if abs(m) > self.limit_s and (self.last_warn is None or now - self.last_warn >= self.every_s):
                self.last_warn = now
                warn = ("FT8 decodes' median DT over the last %d minutes is %+.1f s: this PC's clock may "
                        "be off. Aligned FT8 windows (ft8_windows) need it within about a second; check "
                        "NTP or chrony" % (len(self.cycles), m))
        return med, warn


def minute_fft(fi, fq, single=True):
    """The FFT of a buffer of IQ (fi, fq), zero-padded to a fast length. FT8's band cut and the
    RTTY scan both cut from it, so a band-minute needs one."""
    import scipy.fft as sfft
    # A snapshot is rarely exactly 60 s of samples, and an FFT of a length with large prime
    # factors (11,518,900 = 2^2 * 5^2 * 115189) takes 3 to 7 s instead of 0.4 s: pad with zeros
    # to the next fast length (a fraction of a second of silence at the end).
    n = sfft.next_fast_len(len(fi))
    x = np.zeros(n, dtype=np.complex64 if single else np.complex128)
    x.real[:len(fi)], x.imag[:len(fq)] = fi, fq
    return sfft.fft(x, overwrite_x=True)


def band_slice_12k(fi, fq, offset_hz, half_hz=6000.0, rate=12000, fs=192000, single=True, z=None):
    """The `rate` complex baseband of [offset_hz - half_hz, offset_hz + half_hz] of a buffer of fs IQ
    (fi, fq), offset_hz at 0 Hz: one FFT of the buffer and a short inverse FFT of the slice, as the
    RTTY scan cuts its candidates, instead of mixing the whole buffer and resampling it (0.83 s a
    band-minute against 0.26 s single precision, i7-9700K). Same scale as resample_poly(mixed, 1, 16).
    z: minute_fft(fi, fq) if the caller already has it."""
    import scipy.fft as sfft
    if z is None:
        z = minute_fft(fi, fq, single)
    n = len(z)
    dt = z.dtype
    n_out = n * rate // fs
    bin_hz = fs / n
    k0 = int(round(offset_hz / bin_hz))
    half = min(int(half_hz / bin_hz), n_out // 2 - 1)
    idx = np.arange(k0 - half, k0 + half + 1)
    sp = np.zeros(n_out, dtype=dt)
    sp[(idx - k0) % n_out] = z[idx % n]
    return sfft.ifft(sp) * (n_out / n)


def _ft8_decoder(cfg):
    """Path of decode_ft8 (Karlis Goba's ft8_lib, MIT): config ft8_decoder, else the copy
    `make ft8` builds beside sparkgap.py, else the original install path."""
    if cfg.get('ft8_decoder'):
        return cfg['ft8_decoder']
    return FT8_DECODER_BUILT if os.path.exists(FT8_DECODER_BUILT) else FT8_DECODER_OLD


# FT8 dials, kHz, and the Red Pitaya node's receiver centres (kHz) with the dial each decodes. 6m's
# 50313 / 50318 sit 200 kHz above its CW segment: a receiver centred near them decodes them (SIX_M_DIGITAL_KHZ).
FT8_DIALS_KHZ = (1840, 3573, 7074, 10136, 14074, 18100, 21074, 24915, 28074, 50313)
FT4_DIALS_KHZ = (3575, 7047.5, 10140, 14080, 18104, 21140, 24919, 28180, 50318)
# 6m's digital receiver centre for a config band {"name": "6m digital", "center_khz": 50290}: at 192 kHz
# its span (50194-50386 kHz) holds FT8 50313, FT4 50318, WSPR 50293 and MSK144 50260 and 50380.
SIX_M_DIGITAL_KHZ = 50290
# enable_wspr: WSPR dials (kHz); a 2-minute WSPR cycle starts each even UTC minute and its signals sit 1400-1600 Hz
# above the dial. Decoded by WSJT-X's wsprd from two minute snapshots joined (wspr_dial_khz, _wspr_decode).
WSPR_DIALS_KHZ = (1836.6, 3568.6, 7038.6, 10138.7, 14095.6, 18104.6, 21094.6, 24924.6, 28124.6, 50293.0)
_WSPR_LINE = re.compile(r"^\s*(\d{4})\s+(-?\d+)\s+(-?[\d.]+)\s+([\d.]+)\s+(-?\d+)\s+(\S.*?)\s*$")
# jt9 -W (FST4W) output: "1800 -28  0.5 1520 `  K1ABC FN42 37": time, SNR, DT, audio Hz, the FST4 mark, message
_FST4W_LINE = re.compile(r"^\s*(\d{4})\s+(-?\d+)\s+(-?[\d.]+)\s+(\d+)\s+`\s+(\S.*?)\s*$")
FT8_CENTRE_DIALS = {3590: 3573, 7090: 7074, 10118: 10136, 14090: 14074, 18083: 18100,
                    21090: 21074, 24902: 24915, 28090: 28074}


FT8_COSTAS = (3, 1, 4, 0, 6, 5, 2)   # FT8's sync tones, at symbols 0, 36 and 72 of 79


def _ft8_snr(audio, time_s, freq_hz, rate=12000):
    """An FT8 decode's SNR in 2500 Hz, as WSJT-X gives it, from the audio decode_ft8 read (cdub89/SparkGap#72):
    decode_ft8's own figure is its sync score halved (a TODO in ft8_lib), a median 18 dB high.  The 21 Costas
    tones' power over the floor within 250 Hz (the 10th percentile there), in 6.25 Hz bins, so -26 dB to 2500 Hz;
    -24 at least, as WSJT-X.  On ft8_lib's test WAVs: a median 1 dB above WSJT-X's, half within 3 dB.
    A decode running off the audio's ends is measured on its sync tones inside it; None under 7 of them."""
    sps, df = rate * 4 // 25, 6.25          # 0.16 s symbols
    b0 = int(round(freq_hz / df))
    if b0 + 8 > sps // 2:
        return None
    best = None
    for dt in np.arange(-0.4, 0.09, 0.04):  # decode_ft8's time runs a symbol late (-0.24 to -0.08 s on its WAVs)
        s0 = int(round((time_s + dt) * rate))
        ok = [i for i in range(79) if 0 <= s0 + i * sps and s0 + (i + 1) * sps <= len(audio)]   # symbols in the audio
        sync = [(i0 + j, FT8_COSTAS[j]) for i0 in (0, 36, 72) for j in range(7) if i0 + j in ok]
        if len(sync) < 7:
            continue
        p = np.abs(np.fft.rfft(np.array([audio[s0 + i * sps:s0 + (i + 1) * sps] for i, _ in sync]), axis=1)) ** 2
        sig = float(np.mean([p[k, b0 + t] for k, (_, t) in enumerate(sync)]))
        if best is None or sig > best[0]:
            best = (sig, s0, ok)
    if best is None:
        return None
    sig, s0, ok = best
    avg = (np.abs(np.fft.rfft(np.array([audio[s0 + i * sps:s0 + (i + 1) * sps] for i in ok]), axis=1)) ** 2).mean(axis=0)
    floor = float(np.percentile(avg[max(int(200 / df), b0 - 40):b0 + 48], 10))
    if floor <= 0:
        return None
    r = sig / floor - 1
    return max(-24, int(round(10 * np.log10(r if r > 0.1 else 0.001) - 26.0)))


def ft8_dial_khz(center_khz, fs=192000):
    """The FT8 dial a band's IQ decodes, or None: the Red Pitaya centres' own dial, else the FT8 dial
    whose 3 kHz of audio lies inside the span with 2 kHz to spare (band names centre by the sample
    rate, 7076.8 kHz at 192 kHz; an RTP or Flex receiver can sit anywhere)."""
    dial = FT8_CENTRE_DIALS.get(int(center_khz))
    if dial:
        return dial
    half = fs / 2000.0 - 2.0
    return next((d for d in FT8_DIALS_KHZ if center_khz - half <= d and d + 3.0 <= center_khz + half), None)


def ft4_dial_khz(center_khz, fs=192000):
    """enable_ft4: the FT4 dial a band's IQ decodes, or None: the one whose 3 kHz of audio lies inside the
    span with 2 kHz to spare, as ft8_dial_khz (14080 at 14090, 21140 at 21090; 160m has none)."""
    half = fs / 2000.0 - 2.0
    return next((d for d in FT4_DIALS_KHZ if center_khz - half <= d and d + 3.0 <= center_khz + half), None)

def wspr_dial_khz(center_khz, fs=192000):
    """enable_wspr: the WSPR dial a band's IQ decodes, or None, by ft8_dial_khz's rule (its audio in the span)."""
    half = fs / 2000.0 - 2.0
    return next((d for d in WSPR_DIALS_KHZ if center_khz - half <= d and d + 3.0 <= center_khz + half), None)


def _fst4w_depth(cfg):
    """fst4w_depth as 1-3; anything else (null, text) is 2, the default, with a warning."""
    v = cfg.get('fst4w_depth', 2)
    try:
        return min(3, max(1, int(v)))
    except (TypeError, ValueError):
        log.warning("fst4w_depth %r is not 1, 2 or 3: using 2", v)
        return 2


def _wspr_decoder(cfg):
    """enable_wspr / enable_fst4w: (wsprd program or None, deep search, work dir, FST4W), else None.
    wsprd_path, default "wsprd" on the PATH (WSJT-X installs it); wspr_deep runs wsprd -d (slower, a few more
    decodes). enable_fst4w decodes the same 2 minutes as FST4W-120 with WSJT-X's jt9 -W: FST4W is (jt9 program,
    depth) or None, jt9_path default "jt9", fst4w_depth 1-3 default 2."""
    wspr, fst4w = bool(cfg.get('enable_wspr', False)), bool(cfg.get('enable_fst4w', False))
    if not (wspr or fst4w):
        return None
    work = os.path.join(tempfile.gettempdir(), 'sparkgap_wspr_%d' % os.getpid())
    if not os.path.isdir(work):
        os.makedirs(work, exist_ok=True)
        atexit.register(shutil.rmtree, work, True)     # wsprd's and jt9's files go with the process
    jt9 = (cfg.get('jt9_path') or 'jt9', _fst4w_depth(cfg)) if fst4w else None
    return ((cfg.get('wsprd_path') or 'wsprd') if wspr else None, bool(cfg.get('wspr_deep', False)), work, jt9,
            _fst4w_long_dials(cfg) if fst4w else frozenset())


FST4W_LONG_S = (300, 900, 1800)   # FST4W's long T/R periods, each on the UTC multiples of its length


def _fst4w_long_dials(cfg):
    """enable_fst4w: the WSPR dials (kHz) whose FST4W is also decoded at 300, 900 and 1800 s, where those periods
    are used (160m and below). fst4w_long_dials_khz sets the list; [] none. Each keeps 30 min of audio (~86 MB)."""
    v = cfg.get('fst4w_long_dials_khz')
    if v is None:
        return frozenset(d for d in WSPR_DIALS_KHZ if d < 2000)
    try:
        return frozenset(float(d) for d in v)
    except (TypeError, ValueError):
        log.warning("fst4w_long_dials_khz %r is not a list of kHz: no long FST4W periods", v)
        return frozenset()


def _telnet_all_spots(cfg):
    """rbn_upload 'aggregator-cq-only-off': an Aggregator uploads the node, no feeder runs, and the telnet feed also
    carries calls heard, tagged DE. Never with off, dry or live: the feeder's feed is CQ spots only."""
    return cfg.get('rbn_upload') == 'aggregator-cq-only-off'


def _aggregator_feed(cfg):
    """rbn_upload is an aggregator one: an Aggregator reads telnet_port and takes FT8 and FT4 by WSJT-X UDP
    (wsjtx_udp.py), not from that port (cdub89/SparkGap#72)."""
    return str(cfg.get('rbn_upload') or '').startswith('aggregator')


def _telnet_cq_only(cfg, local=False):
    """Whether SETT says CQ, as CW Skimmer's with "Don't send spots not marked CQ" checked: the feed carries the
    Gated Rule's spots alone (no calls heard, FT8 or RTTY; local: telnet_local_port)."""
    return bool(_spot_rule_name(cfg) == 'repeat' and not _telnet_all_spots(cfg)
                and (not cfg.get('enable_ft8', True) or (_aggregator_feed(cfg) and not local))
                and not cfg.get('enable_rtty', True))


MINUTE_RATES = (96000, 192000)   # Hz: the Python receive path and --digital keep a band's minute at these


# The Python receive path's minute buffer (_py_minute_add): a minute plus room for a late tick, which cuts the minute on
# its boundary and needs 60 s before it (Chris, #282: at 65 s a tick over ~6 s late still lost its minute). 75 s
# covers 15 s late; float32 I and Q, about 115 MB a 192 kHz band.
MINUTE_KEEP_S = 75


def _minute_modes(cfg):
    """Whether any mode needs each band's minute of IQ: FT8, FT4, RTTY, WSPR or FST4W (FT8 and RTTY on
    unless set off, as before; WSPR and FST4W off unless set on)."""
    return bool(cfg.get('enable_ft8', True) or cfg.get('enable_ft4', False) or cfg.get('enable_rtty', True)
                or cfg.get('enable_wspr', False) or cfg.get('enable_fst4w', False))


def _wspr_keep(skimmer, bn, dial_khz, t0, x):
    """One band's WSPR slice of a minute (12 kHz complex, first sample at t0). An even UTC minute is held; the odd
    minute after it completes the cycle: returns (cycle minute, dial, two minutes joined), else None."""
    held = skimmer.__dict__.setdefault('_wspr_half', {})
    minute = round(t0 / 60.0)
    x = _wspr_minute(x, t0 - minute * 60.0)
    if minute % 2 == 0:
        held[bn] = (minute, dial_khz, x)
        return None
    prev = held.pop(bn, None)
    if prev is None or prev[0] != minute - 1 or prev[1] != dial_khz:
        return None
    return prev[0], dial_khz, np.concatenate([prev[2], x])


def _usb_audio(x):
    """12 kHz complex at the dial as USB audio: the negative frequencies dropped, the real part (float32)."""
    spec = np.fft.fft(np.asarray(x, dtype=np.complex128))
    spec[len(spec) // 2:] = 0
    return (np.fft.ifft(spec).real * 2).astype(np.float32)


def _fst4w_long_keep(skimmer, bn, dial_khz, t0, x, periods=FST4W_LONG_S):
    """One band's minute for the long FST4W periods: each minute's audio is kept for the longest period; a minute
    that ends a period (on the UTC multiples of its length) returns (band, first minute, dial, audio, period s)
    for each period whose minutes are all here at one dial."""
    minute = round(t0 / 60.0)
    hist = skimmer.__dict__.setdefault('_fst4w_hist', {}).setdefault(bn, {})
    hist[minute] = (dial_khz, _usb_audio(_wspr_minute(x, t0 - minute * 60.0)))
    for m in [m for m in hist if m <= minute - max(periods) // 60]:
        del hist[m]
    out = []
    for p in periods:
        n = p // 60
        if (minute + 1) % n:
            continue
        mins = range(minute - n + 1, minute + 1)
        if all(m in hist and hist[m][0] == dial_khz for m in mins):
            out.append((bn, mins[0], dial_khz, np.concatenate([hist[m][1] for m in mins]), p))
    return out


def _fst4w_long_decode(items, skimmer, wspr):
    """Each (band, first minute, dial, audio, period) as FST4W at that period with jt9 -W, off the minute's thread."""
    import wave
    work, fst4w = wspr[2], wspr[3]
    total = 0
    try:
        for bn, minute, dial_khz, audio, period in items:
            d = os.path.join(work, 'long_' + re.sub(r'[^A-Za-z0-9]', '_', str(bn)))
            os.makedirs(d, exist_ok=True)
            peak = float(np.max(np.abs(audio))) if len(audio) else 0.0
            a = audio / peak * 0.9 if peak > 0 else audio
            t = time.gmtime(minute * 60)
            fn = os.path.join(d, time.strftime('%y%m%d_%H%M.wav', t))
            with wave.open(fn, 'wb') as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(12000)
                wf.writeframes((a * 32767).astype(np.int16).tobytes())
            try:
                total += _fst4w_decode(bn, fn, d, t, minute, dial_khz, fst4w, period)
            finally:
                for f in (fn, os.path.join(d, 'decoded.txt')):
                    with contextlib.suppress(OSError):
                        os.remove(f)
        log.info("FST4W long periods done: %d spots (%s)", total,
                 ", ".join(f"{bn} {p} s" for bn, _, _, _, p in items))
    finally:
        skimmer._fst4w_long_running = False
    return total


def _wspr_minute(x, late_s, fs=12000):
    """A minute's slice placed on the minute: exactly 60 s of samples, zeros where the snapshot started late_s
    after the minute (a live snapshot can be up to a second short) or ended early, so the second minute joins
    the first at the right time and a 110 s WSPR transmission stays in step across the join."""
    n = 60 * fs
    x = np.asarray(x, dtype=np.complex64)
    off = int(round(late_s * fs))
    x = x[-off:] if off < 0 else np.concatenate([np.zeros(off, np.complex64), x])
    return np.concatenate([x, np.zeros(max(0, n - len(x)), np.complex64)])[:n]


def _wspr_decode(items, skimmer, wspr):
    """Decode each (band, cycle minute, dial, 2 min of 12 kHz complex) with wsprd, and as FST4W-120 with jt9 when
    enable_fst4w is on; log and publish each decode on MQTT topic skimmer/wspr/raw (wspr_feeder.py uploads them to
    WSPRnet). Returns the decodes."""
    import wave
    prog, deep, work = wspr[:3]
    fst4w = wspr[3] if len(wspr) > 3 else None
    total = 0
    try:
        for bn, minute, dial_khz, x in items:
            d = os.path.join(work, re.sub(r'[^A-Za-z0-9]', '_', str(bn)))
            os.makedirs(d, exist_ok=True)
            audio = _usb_audio(x)
            peak = np.max(np.abs(audio))
            if peak > 0:
                audio = audio / peak * 0.9
            t = time.gmtime(minute * 60)
            fn = os.path.join(d, time.strftime('%y%m%d_%H%M.wav', t))
            with wave.open(fn, 'wb') as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(12000)
                wf.writeframes((audio * 32767).astype(np.int16).tobytes())
            try:
                out = ''
                if prog:
                    try:
                        out = subprocess.run([prog, '-f', f'{dial_khz / 1000.0:.6f}', '-a', d]
                                             + (['-d'] if deep else []) + [fn],
                                             capture_output=True, text=True, timeout=110, cwd=d, check=False).stdout
                    except (OSError, subprocess.SubprocessError) as e:
                        log.warning("WSPR %s: wsprd failed: %s", bn, e)
                if fst4w:
                    total += _fst4w_decode(bn, fn, d, t, minute, dial_khz, fst4w)
            finally:
                # the WAV, wsprd's logs, which -a appends to every cycle, and jt9's decoded.txt (kept: wsprd's
                # wisdom and the hash tables of calls heard, which read <call> messages)
                for f in (fn, os.path.join(d, 'ALL_WSPR.TXT'), os.path.join(d, 'wspr_spots.txt'),
                          os.path.join(d, 'decoded.txt')):
                    with contextlib.suppress(OSError):
                        os.remove(f)
            for line in (out or '').splitlines():
                m = _WSPR_LINE.match(line)
                if not m or line.startswith('<'):
                    continue
                total += 1
                log.info("WSPR %s: %s", bn, line.strip())
                pub = _get_mqtt_publisher()
                if pub is not None:
                    try:
                        pub.publish('skimmer/wspr/raw', json.dumps({
                            'date': time.strftime('%y%m%d', t), 'time': m[1], 'snr': int(m[2]),
                            'dt': float(m[3]), 'freq_hz': round(float(m[4]) * 1e6), 'drift': int(m[5]),
                            'msg': m[6], 'dial_hz': round(dial_khz * 1000), 'ts': minute * 60, 'mode': 'WSPR',
                        }), qos=0)
                    except (OSError, ValueError) as e:
                        log.debug("WSPR MQTT publish failed: %s", e)
        log.info("WSPR cycle done: %d spots across %d bands", total, len(items))
    finally:
        skimmer._wspr_running = False
    return total


def _jt9_depth(cfg):
    """jt9_depth as 1-3; anything else (null, text) is 1, the default, with a warning."""
    v = cfg.get('jt9_depth', 1)
    try:
        return min(3, max(1, int(v)))
    except (TypeError, ValueError):
        log.warning("jt9_depth %r is not 1, 2 or 3: using 1", v)
        return 1


def _jt9_decoder(cfg):
    """ftx_decoder "jt9": (program, depth, work dir) for _ft8_cycle, else None (decode_ft8). jt9_path, default
    "jt9" on the PATH; jt9_depth 1-3, default 1; a work dir of this process for jt9's data and temp files."""
    if str(cfg.get('ftx_decoder', 'ft8_lib')).lower() != 'jt9':
        return None
    depth = _jt9_depth(cfg)
    work = os.path.join(tempfile.gettempdir(), 'sparkgap_jt9_%d' % os.getpid())
    if not os.path.isdir(work):
        os.makedirs(work, exist_ok=True)
        atexit.register(shutil.rmtree, work, True)     # jt9's data and temp files go with the process
    return (cfg.get('jt9_path') or 'jt9', depth, work)


def _jt9_args(jt9, mode):
    """jt9's arguments before the WAV, for FT8 or FT4: its mode, period, depth and work dir."""
    prog, depth, work = jt9
    return (['-8', '-p', '15'] if mode == 'FT8' else ['-5', '-p', '7']) + ['-d', str(depth), '-a', work, '-t', work]


def _fst4w_decode(bn, fn, d, t, minute, dial_khz, fst4w, period=120):
    """enable_fst4w: one band's WAV decoded as FST4W at its T/R period (120 s, or 300, 900, 1800 for the long
    periods) with jt9 -W (1400-1600 Hz, the WSPR sub-band, as WSJT-X); each decode logged and published on
    skimmer/wspr/raw with mode "FST4W" and tr_s the period. Returns the decodes."""
    prog, depth = fst4w
    try:
        out = subprocess.run([prog, '-W', '-p', str(period), '-f', '1500', '-F', '100', '-d', str(depth), '-a', d,
                              '-t', d, fn], capture_output=True, text=True, timeout=110, cwd=d, check=False).stdout
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("FST4W %s: jt9 failed: %s", bn, e)
        return 0
    n = 0
    for line in (out or '').splitlines():
        m = _FST4W_LINE.match(line)
        if not m:
            continue
        n += 1
        log.info("FST4W%s %s: %s", "" if period == 120 else "-%d" % period, bn, line.strip())
        pub = _get_mqtt_publisher()
        if pub is not None:
            try:
                pub.publish('skimmer/wspr/raw', json.dumps({
                    'date': time.strftime('%y%m%d', t), 'time': m[1], 'snr': int(m[2]), 'dt': float(m[3]),
                    'freq_hz': round(dial_khz * 1000) + int(m[4]), 'drift': 0, 'msg': m[5],
                    'dial_hz': round(dial_khz * 1000), 'ts': minute * 60, 'mode': 'FST4W', 'tr_s': period,
                }), qos=0)
            except (OSError, ValueError) as e:
                log.debug("FST4W MQTT publish failed: %s", e)
    return n


# The minute cycle: FT8 then RTTY per band from one FFT, on a thread, for either receive path.
def _ft8_decode(jobs, skimmer):
    # Whatever goes wrong in a cycle, the next minute must run.
    try:
        _ft8_cycle(jobs, skimmer)
    except Exception:
        log.exception("FT8/RTTY cycle failed")
    finally:
        skimmer._ft8_running = False


def _ft8_cycle(jobs, skimmer):
    # Re-read flags inside the thread so a runtime
    # config edit could take effect at the next
    # minute boundary (not currently used but cheap).
    enable_ft8  = bool(skimmer.cfg.get('enable_ft8',  True))
    enable_rtty = bool(skimmer.cfg.get('enable_rtty', True))
    enable_ft4  = bool(skimmer.cfg.get('enable_ft4',  False))
    fs = int(skimmer.cfg.get('sample_rate', 192000))   # the minute's IQ rate: a Web-888 at 96 kHz too (cdub89/SparkGap#72)
    jt9 = _jt9_decoder(skimmer.cfg)       # ftx_decoder "jt9": (program, depth, work dir), else None
    wspr = _wspr_decoder(skimmer.cfg)     # enable_wspr: (wsprd, deep, work dir), else None


    wspr = _wspr_decoder(skimmer.cfg)     # enable_wspr / enable_fst4w: (wsprd, deep, work dir, jt9), else None
    wspr_items = []
    fst4w_long_items = []
    import subprocess, wave
    from scipy.signal import resample_poly
    from numpy.fft import fft, ifft
    ft8_bin = _ft8_decoder(skimmer.cfg)
    total = total_ft4 = 0
    seen_msgs = set()  # dedupe across sliding windows
    aligned = skimmer.cfg.get('ft8_windows', 'aligned') == 'aligned'
    cycle_dts = []                 # decodes' DT, for the clock watch
    rtty_lib = _get_rtty_lib() if enable_rtty and fs == 192000 else None   # its scan is 192 kHz only
    rtty_repeat = skimmer.cfg.get('rtty_spot_rule') == 'repeat'
    rtty_total, rtty_done = 0, set()

    def _rtty_band(bn, ck, fi, fq, n, z=None):
        nonlocal rtty_total
        rtty_done.add(bn)
        try:
            if rtty_repeat:
                rtty_total += _rtty_scan_band_repeat(
                    skimmer, rtty_lib, bn, ck, fi, fq, n, z=z)
            else:
                rtty_total += _rtty_scan_band(skimmer, rtty_lib, bn, ck, fi, fq, n)
        except Exception as e:
            log.warning("RTTY scan %s: %s", bn, e)

    for bn, ri, ck, ft8_khz, fi, fq, n, t0 in (jobs if enable_ft8 or enable_ft4 or wspr else []):
        # (mode, dial kHz, slot s, window offsets, decode_ft8 arguments): FT8, and FT4 with enable_ft4
        modes = [('FT8', ft8_khz, FT8_SLOT_S, FT8_SLOT_OFFSETS_S, [])] if enable_ft8 else []
        ft4_khz = ft4_dial_khz(ck, fs) if enable_ft4 else None
        if ft4_khz:
            modes.append(('FT4', ft4_khz, FT4_SLOT_S, FT4_SLOT_OFFSETS_S, ['-ft4']))
        if jt9:
            modes = [(m, d, slot, JT9_SLOT_OFFSETS_S, _jt9_args(jt9, m)) for m, d, slot, _o, _a in modes]
        z = None
        for mode, dial_khz, slot_s, offsets, mode_args in modes:
            offset_hz = (dial_khz - ck) * 1000
            if skimmer.cfg.get('ft8_band_cut', 'fft') == 'fft':
                # 12 kHz around the dial, cut from one FFT of the minute (one for both modes)
                if z is None:
                    z = minute_fft(fi[:n], fq[:n])
                dec12 = band_slice_12k(fi[:n], fq[:n], offset_hz, fs=fs, z=z).astype(np.complex128)
            else:
                iq = fi.astype(np.float64) + 1j * fq.astype(np.float64)
                t = np.arange(n) / fs
                mixed = iq * np.exp(-1j * 2 * np.pi * offset_hz * t)
                # fs → 12k complex via polyphase (192k: 16 to 1)
                dec12 = resample_poly(mixed, 1, fs // 12000)
            slot_n = int(slot_s * 12000)
            # Windows from the snapshot's start time: two around each slot
            # (ft8_windows "aligned"), or every second from 0 to 45 s
            # ("sliding", the original, for a buffer whose time is unknown).
            for start in ft8_window_starts(t0 if aligned else 0.0, len(dec12), slot_s=slot_s, offsets=offsets):
                chunk = dec12[start:start+slot_n]
                if len(chunk) < slot_n:
                    continue
                # USB demodulation: zero negative freqs, take real
                spec = fft(chunk)
                spec[len(spec)//2:] = 0
                audio = ifft(spec).real * 2
                peak = np.max(np.abs(audio))
                if peak > 0:
                    audio = audio / peak * 0.9
                i16 = (audio * 32767).astype(np.int16)
                part = start // 12000  # used in WAV filename
                wav_fn = f'/tmp/{mode.lower()}_{bn}_p{start}.wav'
                # the WAV goes once the decoder has read it: aligned windows start at a new sample each
                # minute, so the names never repeat and kept WAVs filled /tmp (6 GB in 5 days on WF8Z-1)
                try:
                    with wave.open(wav_fn, 'wb') as wf:
                        wf.setnchannels(1); wf.setsampwidth(2)
                        wf.setframerate(12000)
                        wf.writeframes(i16.tobytes())
                    try:
                        r = subprocess.run(([jt9[0]] if jt9 else [ft8_bin]) + mode_args + [wav_fn],
                            capture_output=True, text=True, timeout=20)
                    except Exception as e:
                        prog = 'jt9' if jt9 else 'decode_ft8'
                        if isinstance(e, OSError) and not getattr(skimmer, '_ftx_prog_warned', False):
                            skimmer._ftx_prog_warned = True    # a missing or broken program: say so once
                            log.warning("%s %s p%d: %s (FT8/FT4 decodes fail until it runs)", prog, bn, part, e)
                        else:
                            log.debug("%s err %s p%d: %s", prog, bn, part, e)
                        continue
                finally:
                    with contextlib.suppress(OSError):
                        os.remove(wav_fn)
                for line in (r.stdout or '').strip().split('\n'):
                    line = line.strip()
                    if not line:
                        continue
                    # Format: "000000 +05.0 +1.12 1803 ~  CQ N4DWD EM86"
                    parts_o = line.split(maxsplit=5)
                    if len(parts_o) < 6:
                        continue
                    try:
                        snr = int(float(parts_o[1]))
                        time_sec = float(parts_o[2])
                        audio_hz = int(parts_o[3])
                        msg = (_JT9_AP.sub('', parts_o[5]) if jt9 else parts_o[5]).strip()
                    except (ValueError, IndexError):
                        continue
                    if mode == 'FT8' and not jt9:   # decode_ft8's SNR is a sync score (cdub89/SparkGap#72)
                        snr = _ft8_snr(audio, time_sec, audio_hz)
                        if snr is None:
                            snr = int(float(parts_o[1]))
                    # RF freq = dial + audio offset
                    rf_khz = dial_khz + audio_hz / 1000.0
                    # Extract caller from message
                    # CQ X Y → X is calling
                    # X Y Z → Y is responding to X (spot Y)
                    # X Y RR73/grid → spot Y
                    msg_parts = msg.split()
                    ft8_call = ft8_spot_call(msg)
                    if not ft8_call:
                        log.info("%s %s p%d: not spotted (no call to spot): %s", mode, bn, part, line)
                        continue
                    # Dedupe: same band + msg = duplicate from
                    # sliding window catching same TX twice
                    dedup_key = (bn, mode, msg)
                    if dedup_key in seen_msgs:
                        continue
                    seen_msgs.add(dedup_key)
                    if aligned and t0 > 0 and mode == 'FT8':
                        # jt9 reports the DT WSJT-X shows; decode_ft8 the time from the window's start
                        cycle_dts.append(time_sec if jt9 else ft8_slot_dt(t0 + start / 12000.0, time_sec))
                    log.info("%s %s p%d: %s", mode, bn, part, line)
                    if mode == 'FT8':
                        total += 1
                    else:
                        total_ft4 += 1
                    # counted apart from the CW spots (cdub89/SparkGap#72): "Spots: Telnet 170 / UDP 1200"
                    skimmer.ft8_spot_count = getattr(skimmer, 'ft8_spot_count', 0) + 1
                    rf_khz_corr = skimmer._corrected_freq_khz(rf_khz)
                    # an Aggregator's port has no FT8 or FT4 lines: they reach it by WSJT-X UDP (cdub89/SparkGap#72)
                    skimmer.broadcast(
                        stream='local' if _aggregator_feed(skimmer.cfg) else 'all',
                        freq_khz=rf_khz_corr, dx_call=ft8_call,
                        snr=snr, mode=mode,
                        comment=msg)
                    # Best-effort publish to skimmer/ft8/raw for pskr_feeder.
                    # Grid is the last 4/6-char token if it matches Maidenhead.
                    ft8_grid = ''
                    if msg_parts and _GRID_RE.match(msg_parts[-1]):
                        ft8_grid = msg_parts[-1]
                    _pub = _get_mqtt_publisher()
                    if _pub is not None:
                        try:
                            spot = {
                                'call':    ft8_call,
                                'grid':    ft8_grid,
                                'freq_hz': int(rf_khz_corr * 1000),
                                'snr':     int(snr),
                                'mode':    mode,
                                'msg':     msg,
                                'ts':      int(time.time()),
                                # for wsjtx_udp.py: the dial and audio offset, and the slot and DT. The
                                # dial is the band's own, fixed (ppm_offset moves the offset, not the dial,
                                # so a listener sees one dial per instance); freq_hz = dial_hz + df_hz
                                'dial_hz': round(dial_khz * 1000),
                                'df_hz':   int(rf_khz_corr * 1000) - round(dial_khz * 1000),
                                # and the decoder, for its Heartbeat (cdub89/SparkGap#87)
                                'decoder': 'jt9' if jt9 else 'ft8_lib',
                            }
                            if aligned and t0 > 0:
                                spot['slot_ts'], spot['dt'] = ftx_slot_time(
                                    t0 + start / 12000.0 + time_sec, slot_s)
                            _pub.publish('skimmer/ft8/raw', json.dumps(spot), qos=0)
                        except Exception:
                            pass
                    log.info("*** SPOT: %10.1f  %-12s  %+d dB  %s  [%s] ***",
                             rf_khz, ft8_call, snr, mode, msg)
        wspr_khz = wspr_dial_khz(ck, fs) if wspr else None
        if wspr_khz:                      # this minute's WSPR slice, from the same FFT when there is one
            x12 = band_slice_12k(fi[:n], fq[:n], (wspr_khz - ck) * 1000, fs=fs, z=z)
            got = _wspr_keep(skimmer, bn, wspr_khz, t0, x12)
            if got:
                wspr_items.append((bn,) + got)
            if len(wspr) > 4 and wspr_khz in wspr[4]:      # enable_fst4w's long periods on this band (160m)
                fst4w_long_items += _fst4w_long_keep(skimmer, bn, wspr_khz, t0, x12)
            del x12
        # this band's RTTY now, from the same FFT, so the minute is
        # transformed once and its FFT freed before the next band
        if rtty_lib is not None and z is not None:
            _rtty_band(bn, ck, fi, fq, n, z)
        del z
    if enable_ft8:
        watch = getattr(skimmer, '_ft8_clock', None)
        if watch is None:
            watch = skimmer._ft8_clock = Ft8ClockWatch()
        med, warn = watch.add(cycle_dts, time.time())
        log.info("FT8 cycle done: %d spots across %d bands%s",
                 total, len(jobs),
                 '' if med is None else ', median DT %+.2f s' % med)
        if warn:
            log.warning(warn)
    if fst4w_long_items:                  # a completed long FST4W period: jt9 off the minute's thread
        if getattr(skimmer, 'wspr_sync', False):
            _fst4w_long_decode(fst4w_long_items, skimmer, wspr)
        elif getattr(skimmer, '_fst4w_long_running', False):
            log.info("FST4W: the last long period's decode is still running, this one skipped")
        else:
            skimmer._fst4w_long_running = True
            threading.Thread(target=_fst4w_long_decode, args=(fst4w_long_items, skimmer, wspr), daemon=True).start()
    if wspr_items:                        # a completed WSPR cycle: wsprd off the minute's thread
        if getattr(skimmer, 'wspr_sync', False):
            _wspr_decode(wspr_items, skimmer, wspr)
        elif getattr(skimmer, '_wspr_running', False):
            log.info("WSPR: the last cycle's decode is still running, this cycle skipped")
        else:
            skimmer._wspr_running = True
            threading.Thread(target=_wspr_decode, args=(wspr_items, skimmer, wspr), daemon=True).start()
    if enable_ft4:
        log.info("FT4 cycle done: %d spots across %d bands", total_ft4,
                 sum(1 for job in jobs if ft4_dial_khz(job[2])))
    # RTTY scan piggybacks on the same minute snapshot.
    # Each band was scanned right after its FT8 (sharing its FFT);
    # this covers bands that were not (FT8 off, or the resample cut).
    # Independent of enable_ft8 — controlled by
    # enable_rtty (default true for backward compat).
    if enable_rtty:
        if rtty_lib is not None:
            for bn, ri, ck, ft8_khz, fi, fq, n, _t0 in jobs:
                if bn not in rtty_done:      # FT8 off, or the resample cut
                    _rtty_band(bn, ck, fi, fq, n)
            excl = ''
            if skimmer.cfg.get('rtty_excludes_cw'):
                rel = blk = 0
                for mgr in skimmer.managers:
                    sc = getattr(getattr(mgr, '_itila_scanner', None), '_sc', None)
                    c = sc.excl_counts() if sc and hasattr(sc, 'excl_counts') else None
                    if c:
                        rel += c[0]; blk += c[1]
                excl = ("; CW kept off %d RTTY signals (total), %d CW bins released, "
                        "%d spawns blocked" % (skimmer._rtty_excluded, rel, blk))
            log.info("RTTY cycle done: %d spots across %d bands%s",
                     rtty_total, len(jobs), excl)
    skimmer._ft8_running = False


BMORSE_RATE = 4000    # bmorse input sample rate
PEAK_SCAN_SAMPLES = 8192    # live peak scan FFT; the Python receive path keeps only this much IQ
RECORD_WAV_MAX_BYTES = 4_000_000_000    # under the WAV format's 2**32 - 1 byte limit
RECORD_WAV_DROP_BYTES = 256_000_000     # a recording leaves the page cache every this many bytes (cdub89/SparkGap#21)


def _wav_drop_cache(path):
    """Let Linux drop a recording's written pages from its file cache; under WSL that cache is Windows memory."""
    if not hasattr(os, 'posix_fadvise'):
        return
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
    except OSError as e:
        log.warning("Recording IQ: file cache not dropped for %s: %s", path, e)



class DecoderInstance:
    """One UHSDR decoder process tracking one CW signal.

    Performs SSB channelization (mix + decimate) on incoming IQ,
    then pipes mono audio to the uhsdr_cw decoder at DECODER_RATE.
    """

    def __init__(self, freq_offset, rf_khz, sample_rate, snr,
                 decoder_bin='./uhsdr_cw', wpm=0):
        self.freq_offset = freq_offset
        self.rf_khz = rf_khz
        self.snr = snr
        self.wpm = wpm
        self.sample_rate = sample_rate
        self.created = time.time()
        self.last_seen = time.time()
        self.last_output = time.time()
        self.decoded_text = ''
        self.total_chars = 0

        # SSB channelization state
        self.mix_freq = freq_offset - CW_TONE  # mix to put signal at CW_TONE
        self.phase = 0.0  # oscillator phase (continuous across blocks)
        self.dec_factor = sample_rate // DECODER_RATE

        # Streaming FIR lowpass for anti-aliased decimation
        # Tap count scales with dec_factor so stopband attenuation stays good
        # at higher sample rates (65 taps @ 48kHz, 257 taps @ 192kHz)
        from scipy.signal import firwin
        n_taps = self.dec_factor * 4 + 1  # always odd
        self._fir_taps = firwin(n_taps, DECODER_RATE / 2, fs=sample_rate)
        self._fir_state = np.zeros(len(self._fir_taps) - 1)
        self._dec_buf = np.zeros(0, dtype=np.float64)
        # Running peak for normalization (slow decay, fast attack)
        self._peak = 1.0

        cmd = [decoder_bin, '-r', str(DECODER_RATE), '-f', str(CW_TONE)]
        if wpm > 0:
            cmd += ['-s', str(wpm)]
        self.process = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0,
        )
        # WAV capture: dump first 10s of audio for diagnostic
        self._wav_writer = None
        if wpm == 0 and not os.path.exists('/tmp/decoder_audio.wav'):
            import wave as _wave
            self._wav_writer = _wave.open('/tmp/decoder_audio.wav', 'wb')
            self._wav_writer.setnchannels(1)
            self._wav_writer.setsampwidth(2)
            self._wav_writer.setframerate(DECODER_RATE)
            self._wav_samples = 0

    def feed_iq(self, i_samples, q_samples):
        """SSB channelize IQ and feed mono audio to decoder.

        i_samples, q_samples: numpy float64 arrays at self.sample_rate
        """
        if not self.process or self.process.poll() is not None:
            return

        n = len(i_samples)
        if n == 0:
            return

        # Generate local oscillator (continuous phase)
        t = np.arange(n) / self.sample_rate
        phase_inc = 2 * np.pi * self.mix_freq
        phases = self.phase + phase_inc * t
        self.phase = (phases[-1] + phase_inc / self.sample_rate) % (2 * np.pi)

        cos_lo = np.cos(phases)
        sin_lo = np.sin(phases)

        # Complex multiply: (I + jQ) * (cos - j*sin) = SSB demod
        mixed_real = i_samples * cos_lo + q_samples * sin_lo

        # Anti-aliased decimation: FIR lowpass then downsample
        from scipy.signal import lfilter
        filtered, self._fir_state = lfilter(
            self._fir_taps, 1.0, mixed_real, zi=self._fir_state)

        # Accumulate filtered samples for decimation
        self._dec_buf = np.concatenate([self._dec_buf, filtered])

        n_out = len(self._dec_buf) // self.dec_factor
        if n_out == 0:
            return

        usable = n_out * self.dec_factor
        decimated = self._dec_buf[:usable:self.dec_factor]  # downsample
        self._dec_buf = self._dec_buf[usable:]

        # Fixed gain normalization — let the UHSDR decoder's internal
        # Goertzel + auto-threshold handle signal levels
        # Scale so typical 24-bit signal peaks fill 16-bit range
        decimated = np.clip(decimated * 10.0, -32000, 32000)
        pcm = decimated.astype(np.int16).tobytes()

        try:
            self.process.stdin.write(pcm)
        except (BrokenPipeError, OSError):
            pass

        # WAV capture for diagnostic — first 10 seconds
        if getattr(self, '_wav_writer', None):
            self._wav_samples += len(decimated)
            self._wav_writer.writeframes(pcm)
            if self._wav_samples >= DECODER_RATE * 10:
                self._wav_writer.close()
                self._wav_writer = None
                log.info("WAV capture complete: /tmp/decoder_audio.wav (%.1f kHz)", self.rf_khz)

    def read(self):
        """Non-blocking read of decoded characters."""
        if not self.process:
            return ''
        chars = ''
        while True:
            ready, _, _ = select.select([self.process.stdout], [], [], 0)
            if not ready:
                break
            data = self.process.stdout.read(256)
            if not data:
                break
            chars += data.decode('latin-1', errors='replace')
        if chars:
            self.decoded_text += chars
            self.total_chars += len(chars)
            self.last_output = time.time()
        return chars

    def kill(self):
        if self.process:
            try:
                self.process.stdin.close()
            except:
                pass
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
            self.process = None


class BmorseInstance:
    """One bmorse decoder process tracking one CW signal via stdin.

    Channelizes IQ to 4kHz mono (peak-normalized) and pipes to bmorse.
    Same feed_iq/read/kill duck-type interface as DecoderInstance.
    """

    def __init__(self, freq_offset, rf_khz, sample_rate, snr,
                 bmorse_bin='/home/fred/morse-wip/src/bmorse', wpm=30):
        self.freq_offset = freq_offset
        self.rf_khz = rf_khz
        self.snr = snr
        self.wpm = wpm
        self.sample_rate = sample_rate
        self.created = time.time()
        self.last_seen = time.time()
        self.last_output = time.time()
        self.decoded_text = ''
        self.total_chars = 0

        # Channelization state — mix to CW_TONE, decimate to BMORSE_RATE
        self.mix_freq = freq_offset - CW_TONE
        self.phase = 0.0
        self.dec_factor = sample_rate // BMORSE_RATE

        from scipy.signal import firwin
        n_taps = self.dec_factor * 4 + 1
        self._fir_taps = firwin(n_taps, BMORSE_RATE / 2, fs=sample_rate)
        self._fir_state = np.zeros(len(self._fir_taps) - 1)
        self._dec_buf = np.zeros(0, dtype=np.float64)

        # Peak tracker for normalization (fast attack, slow decay)
        self._peak = 1.0

        cmd = [bmorse_bin, '-stdin', '-txt',
               '-spd', str(wpm if wpm > 0 else 30),
               '-frq', str(CW_TONE),
               '-rate', str(BMORSE_RATE)]
        self.process = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0,
        )

    def feed_iq(self, i_samples, q_samples):
        """SSB channelize IQ to 4kHz and feed to bmorse stdin."""
        if not self.process or self.process.poll() is not None:
            return
        n = len(i_samples)
        if n == 0:
            return

        t = np.arange(n) / self.sample_rate
        phase_inc = 2 * np.pi * self.mix_freq
        phases = self.phase + phase_inc * t
        self.phase = (phases[-1] + phase_inc / self.sample_rate) % (2 * np.pi)

        mixed_real = i_samples * np.cos(phases) + q_samples * np.sin(phases)

        from scipy.signal import lfilter
        filtered, self._fir_state = lfilter(
            self._fir_taps, 1.0, mixed_real, zi=self._fir_state)

        self._dec_buf = np.concatenate([self._dec_buf, filtered])
        n_out = len(self._dec_buf) // self.dec_factor
        if n_out == 0:
            return

        usable = n_out * self.dec_factor
        decimated = self._dec_buf[:usable:self.dec_factor]
        self._dec_buf = self._dec_buf[usable:]

        # Peak normalization to 0.8 (bmorse needs relative amplitude)
        peak = np.max(np.abs(decimated)) if len(decimated) > 0 else 0.0
        if peak > self._peak:
            self._peak = peak
        else:
            self._peak = 0.9999 * self._peak + 0.0001 * peak  # slow decay
        if self._peak > 0:
            decimated = decimated / self._peak * 0.8

        pcm = np.clip(decimated * 32767, -32767, 32767).astype(np.int16).tobytes()
        try:
            self.process.stdin.write(pcm)
        except (BrokenPipeError, OSError):
            pass

    def read(self):
        """Non-blocking read of decoded characters."""
        if not self.process:
            return ''
        chars = ''
        while True:
            ready, _, _ = select.select([self.process.stdout], [], [], 0)
            if not ready:
                break
            data = self.process.stdout.read(256)
            if not data:
                break
            chars += data.decode('latin-1', errors='replace')
        if chars:
            self.decoded_text += chars
            self.total_chars += len(chars)
            self.last_output = time.time()
        return chars

    def kill(self):
        if self.process:
            try:
                self.process.stdin.close()
            except:
                pass
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
            self.process = None


class HamFistInstance:
    """One HamFist beam-search decoder tracking one CW signal via stdin.

    Identical channelization and duck-type interface as BmorseInstance.
    Accepts a wpm hint so it's ready for ML-estimated speed from Arc's WPM head.
    """

    def __init__(self, freq_offset, rf_khz, sample_rate, snr,
                 hamfist_bin='/home/fred/csdr-skimmer/research/HamFist/hamfist',
                 scp_path=None, wpm=30):
        self.freq_offset = freq_offset
        self.rf_khz = rf_khz
        self.snr = snr
        self.wpm = wpm
        self.sample_rate = sample_rate
        self.created = time.time()
        self.last_seen = time.time()
        self.last_output = time.time()
        self.decoded_text = ''
        self.total_chars = 0

        # Same channelization as BmorseInstance — 4kHz mono at CW_TONE
        self.mix_freq = freq_offset - CW_TONE
        self.phase = 0.0
        self.dec_factor = sample_rate // BMORSE_RATE  # BMORSE_RATE = 4000

        from scipy.signal import firwin
        n_taps = self.dec_factor * 4 + 1
        self._fir_taps = firwin(n_taps, BMORSE_RATE / 2, fs=sample_rate)
        self._fir_state = np.zeros(len(self._fir_taps) - 1)
        self._dec_buf = np.zeros(0, dtype=np.float64)
        self._peak = 1.0

        cmd = [hamfist_bin, '-stdin',
               '-frq', str(CW_TONE),
               '-rate', str(BMORSE_RATE),
               '-spd', str(wpm if wpm > 0 else 30)]
        if scp_path:
            cmd += ['-scp', scp_path]
        self.process = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0,
        )

    def feed_iq(self, i_samples, q_samples):
        """SSB channelize IQ to 4kHz and feed to hamfist stdin."""
        if not self.process or self.process.poll() is not None:
            return
        n = len(i_samples)
        if n == 0:
            return

        t = np.arange(n) / self.sample_rate
        phase_inc = 2 * np.pi * self.mix_freq
        phases = self.phase + phase_inc * t
        self.phase = (phases[-1] + phase_inc / self.sample_rate) % (2 * np.pi)

        mixed_real = i_samples * np.cos(phases) + q_samples * np.sin(phases)

        from scipy.signal import lfilter
        filtered, self._fir_state = lfilter(
            self._fir_taps, 1.0, mixed_real, zi=self._fir_state)

        self._dec_buf = np.concatenate([self._dec_buf, filtered])
        n_out = len(self._dec_buf) // self.dec_factor
        if n_out == 0:
            return

        usable = n_out * self.dec_factor
        decimated = self._dec_buf[:usable:self.dec_factor]
        self._dec_buf = self._dec_buf[usable:]

        peak = np.max(np.abs(decimated)) if len(decimated) > 0 else 0.0
        if peak > self._peak:
            self._peak = peak
        else:
            self._peak = 0.9999 * self._peak + 0.0001 * peak
        if self._peak > 0:
            decimated = decimated / self._peak * 0.8

        pcm = np.clip(decimated * 32767, -32767, 32767).astype(np.int16).tobytes()
        try:
            self.process.stdin.write(pcm)
        except (BrokenPipeError, OSError):
            pass

    def read(self):
        """Non-blocking read — passes through CALL: lines, strips plain text."""
        if not self.process:
            return ''
        chars = ''
        while True:
            ready, _, _ = select.select([self.process.stdout], [], [], 0)
            if not ready:
                break
            data = self.process.stdout.read(256)
            if not data:
                break
            chars += data.decode('latin-1', errors='replace')
        if chars:
            self.decoded_text += chars
            self.total_chars += len(chars)
            self.last_output = time.time()
        return chars

    def kill(self):
        if self.process:
            try:
                self.process.stdin.close()
            except:
                pass
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
            self.process = None


class Channelizer:
    """SSB mix + IIR lowpass + decimate: IQ → mono PCM at output_rate.

    Optionally applies a post-decimation FIR bandpass around CW_TONE to
    reduce noise bandwidth. Used for bmorse (no internal narrow filter).
    NOT used for uhsdr (has internal 47 Hz Goertzel — FIR breaks its AGC).

    Shared across all decoder processes at the same frequency so the
    filter runs once per signal instead of once per decoder.
    """

    def __init__(self, freq_offset, input_rate, output_rate, normalize='fixed',
                 cw_fir_bw=0):
        self.mix_freq = freq_offset - CW_TONE
        self.phase = 0.0
        self.input_rate = input_rate
        self.output_rate = output_rate
        self.dec_factor = input_rate // output_rate
        self.normalize = normalize  # 'fixed' for UHSDR, 'peak' for bmorse/HamFist

        self._pitch_detected = False
        self._pitch = CW_TONE
        self._secondary_pitches = []  # co-channel peaks detected alongside primary
        self._pitch_buf = np.zeros(0, dtype=np.float64)

        from scipy.signal import butter, sosfilt_zi
        # IIR lowpass for anti-alias before decimation
        self._sos = butter(6, output_rate / 2, btype='low', fs=input_rate, output='sos')
        self._zi = sosfilt_zi(self._sos) * 0
        self._dec_buf = np.zeros(0, dtype=np.float64)
        self._peak = 0.0  # 0 so fast-attack triggers on first block; avoids ~2min ramp-up

        # Optional FIR bandpass (post-decimation, at output_rate)
        self._fir_taps = None
        self._fir_zi = None
        if cw_fir_bw > 0:
            from scipy.signal import firwin, lfilter_zi
            lo = max(50, CW_TONE - cw_fir_bw / 2)
            hi = min(output_rate / 2 - 50, CW_TONE + cw_fir_bw / 2)
            self._fir_taps = firwin(256, [lo, hi], fs=output_rate, pass_zero=False)
            self._fir_zi = lfilter_zi(self._fir_taps, 1.0) * 0

    @property
    def detected_pitch(self):
        return self._pitch

    @property
    def secondary_pitches(self):
        return self._secondary_pitches

    def process(self, i_samples, q_samples):
        """Mix, filter, decimate IQ → int16 PCM bytes. Returns None if no output yet."""
        from scipy.signal import sosfilt
        n = len(i_samples)
        if n == 0:
            return None

        t = np.arange(n) / self.input_rate
        phase_inc = 2 * np.pi * self.mix_freq
        phases = self.phase + phase_inc * t
        self.phase = (phases[-1] + phase_inc / self.input_rate) % (2 * np.pi)

        mixed = i_samples * np.cos(phases) + q_samples * np.sin(phases)

        # IIR lowpass for anti-alias before decimation
        filtered, self._zi = sosfilt(self._sos, mixed, zi=self._zi)
        self._dec_buf = np.concatenate([self._dec_buf, filtered])

        n_out = len(self._dec_buf) // self.dec_factor
        if n_out == 0:
            return None

        usable = n_out * self.dec_factor
        decimated = self._dec_buf[:usable:self.dec_factor]
        self._dec_buf = self._dec_buf[usable:]

        # Auto pitch detection: accumulate ~15s, find actual CW tone
        if not self._pitch_detected:
            self._pitch_buf = np.concatenate([self._pitch_buf, decimated])
            needed = self.output_rate * 15
            if len(self._pitch_buf) >= needed:
                n_det = self.output_rate * 2
                spectrum = np.abs(np.fft.rfft(
                    self._pitch_buf[:n_det] * np.hanning(n_det)))
                freqs = np.fft.rfftfreq(n_det, 1.0 / self.output_rate)
                mask = (freqs >= 475) & (freqs <= 825)
                if np.any(mask):
                    spec_m = spectrum[mask]
                    freqs_m = freqs[mask]
                    peak_idx = np.argmax(spec_m)
                    peak_freq = freqs_m[peak_idx]
                    peak_amp = spec_m[peak_idx]
                    self._pitch = max(450, min(850, int(round(peak_freq))))
                    if abs(self._pitch - CW_TONE) > 5:
                        log.info("Auto pitch: %d Hz (expected %d Hz)",
                                 self._pitch, CW_TONE)
                    # Secondary pitch: local maxima > 15% of primary, > 50 Hz away
                    threshold = peak_amp * 0.15
                    candidates = []
                    for i in range(len(freqs_m)):
                        if abs(freqs_m[i] - peak_freq) <= 50:
                            continue
                        if spec_m[i] < threshold:
                            continue
                        lo, hi = max(0, i - 5), min(len(spec_m), i + 6)
                        if spec_m[i] == np.max(spec_m[lo:hi]):
                            candidates.append((spec_m[i], int(round(freqs_m[i]))))
                    candidates.sort(reverse=True)  # strongest first
                    # Deduplicate: merge candidates within 50 Hz of each other
                    merged = []
                    for amp, freq in candidates:
                        if not any(abs(freq - mf) < 50 for _, mf in merged):
                            merged.append((amp, freq))
                    self._secondary_pitches = [
                        max(450, min(850, f)) for _, f in merged[:2]
                    ]
                    if self._secondary_pitches:
                        log.info("Secondary pitches: %s Hz alongside primary %d Hz",
                                 self._secondary_pitches, self._pitch)
                self._pitch_detected = True
                self._pitch_buf = np.zeros(0)

        # Optional FIR bandpass (bmorse path only)
        if self._fir_taps is not None:
            from scipy.signal import lfilter
            decimated, self._fir_zi = lfilter(self._fir_taps, 1.0, decimated,
                                               zi=self._fir_zi)

        if self.normalize == 'peak':
            peak = np.max(np.abs(decimated)) if len(decimated) > 0 else 0.0
            if peak > self._peak:
                self._peak = peak
            else:
                self._peak = 0.9999 * self._peak + 0.0001 * peak
            if self._peak > 0:
                decimated = decimated / self._peak * 0.3
            pcm = np.clip(decimated * 32767, -32767, 32767).astype(np.int16).tobytes()
        else:  # fixed
            pcm = np.clip(decimated * 10.0, -32000, 32000).astype(np.int16).tobytes()

        return pcm


class PFBChannelizer:
    """Polyphase filter bank: full-band IQ → N narrowband channels at DECODER_RATE.

    N_CHAN=768 channels, 250 Hz spacing, oversample=48 → 12 kHz output rate.
    Two CW signals ≥250 Hz apart in RF frequency land in separate bins with
    ≤-60 dB bleedthrough from the prototype Kaiser filter.

    Shared across all SignalGroups in an InstanceManager.  Call process() once
    per IQ block; the result (stored in last_output) is read by PFBChannel.
    """

    N_CHAN = 384
    OVERSAMPLE = 48          # N/M — output rate = input_rate * os / N = 12000
    TAPS_PER_CHAN = 9        # polyphase branch length; 9 → ~60 dB stopband

    def __init__(self, input_rate=192000):
        from scipy.signal import firwin
        self.input_rate = input_rate
        self.N = self.N_CHAN
        self.M = self.N_CHAN // self.OVERSAMPLE   # = 16 input samples per output step
        self.output_rate = input_rate * self.OVERSAMPLE // self.N_CHAN  # = 12000
        self.bin_spacing = float(input_rate) / self.N_CHAN              # = 250.0 Hz

        # Prototype lowpass filter: cutoff = half channel bandwidth
        n_taps = self.N_CHAN * self.TAPS_PER_CHAN
        h = firwin(n_taps, 1.0 / (2 * self.N_CHAN), window=('kaiser', 10.0))
        # Unity-gain normalization: scale so PFB output amplitude matches input.
        # sqrt(N)/K gives passband gain ≈ 1, matching Channelizer amplitude.
        h = (h * np.sqrt(self.N_CHAN) / self.TAPS_PER_CHAN).astype(np.float64)
        # Polyphase matrix: H[k, j] = h[k + j*N] → shape (N_CHAN, TAPS_PER_CHAN)
        self._H = h.reshape(self.TAPS_PER_CHAN, self.N_CHAN).T.copy()

        # Rolling history buffer (newest-first), length N*K
        # Branch n reads hist[n::N][:K] = hist.reshape(K,N)[:, n]
        self._hist = np.zeros(self.N_CHAN * self.TAPS_PER_CHAN, dtype=np.complex128)
        self._buf = np.zeros(0, dtype=np.complex128)

        # Per-bin baseband correction: out[k,s] *= exp(-j*2π*k*M*s/N)
        # Without this, bin k output sits at f0 (mod output_rate), not at residual.
        # phase_inc[k] = -2π * k * M / N  (radians per output step, per bin)
        N, M = self.N_CHAN, self.N_CHAN // self.OVERSAMPLE
        self._phase_inc = (-2 * np.pi * np.arange(N, dtype=np.float64) * M / N)
        self._phase_vec = np.zeros(N, dtype=np.float64)  # running phase per bin

        # Most recent processed output — read by PFBChannel.process()
        self.last_output = None   # shape (N_CHAN, n_steps) or None

    def process(self, i_samples, q_samples):
        """Ingest one IQ block → update last_output.  Returns (N_CHAN, n_steps) or None."""
        x = (i_samples + 1j * q_samples).astype(np.complex128)
        self._buf = np.concatenate([self._buf, x])

        M, N, K = self.M, self.N, self.TAPS_PER_CHAN
        n_steps = len(self._buf) // M
        if n_steps == 0:
            self.last_output = None
            return None

        usable = n_steps * M
        block = self._buf[:usable]
        self._buf = self._buf[usable:]

        # Build newest-first extended sequence: [block reversed, prior history]
        # full_rev[i] = the i-th most recent sample overall
        full_rev = np.concatenate([block[::-1], self._hist])  # (n_steps*M + N*K,)

        # Strided view: sig[l, n, s'] = full_rev[s'*M + l*N + n]
        # s'=0 → newest chunk (step n_steps-1); s'=n_steps-1 → oldest chunk (step 0)
        itemsize = full_rev.itemsize
        sig = np.lib.stride_tricks.as_strided(
            full_rev,
            shape=(K, N, n_steps),
            strides=(N * itemsize, itemsize, M * itemsize),
        )

        # Polyphase filter — y_rev[n, s'] = Σ_l H[n,l] * sig[l,n,s']
        y_rev = np.einsum('nl,lns->ns', self._H, sig)   # (N, n_steps)

        # s'=0 is NEWEST step; reverse so out[:, 0] = oldest step
        out = np.fft.ifft(y_rev[:, ::-1], axis=0) * N   # (N, n_steps)

        # Per-bin baseband correction: out[k,s] *= exp(-j*2π*k*M*s/N)
        # This mixes each bin to baseband (removes bin-centre carrier).
        s_vec = np.arange(n_steps, dtype=np.float64)
        phase_matrix = self._phase_vec[:, np.newaxis] + np.outer(self._phase_inc, s_vec)
        out *= np.exp(1j * phase_matrix)
        self._phase_vec = (self._phase_vec + self._phase_inc * n_steps) % (2 * np.pi)

        # Update history: newest N*K samples
        self._hist[:] = full_rev[:N * K]

        self.last_output = out
        return out

    def channel_powers_db(self):
        """Per-channel mean power in dB from last_output.  Used for signal detection."""
        if self.last_output is None:
            return None
        power = np.mean(np.abs(self.last_output) ** 2, axis=1)
        return 10.0 * np.log10(power + 1e-20)

    def freq_to_bin(self, freq_offset_hz):
        """Map signed Hz offset from receiver centre → bin index [0, N_CHAN)."""
        return int(round(freq_offset_hz / self.bin_spacing)) % self.N

    def bin_to_freq(self, k):
        """Map bin index → signed Hz offset."""
        f = k * self.bin_spacing
        if f > self.input_rate / 2:
            f -= self.input_rate
        return f


class PFBChannel:
    """Extracts one channel from the shared PFBChannelizer output → int16 PCM.

    Duck-type compatible with Channelizer: exposes the same process(),
    detected_pitch, secondary_pitches, new_secondary_pitches, and
    _pitch_detected attributes used by SignalGroup.
    """

    def __init__(self, freq_offset, pfb, output_rate=None, normalize='peak',
                 cw_fir_bw=0):
        self._pfb = pfb
        self.freq_offset = freq_offset
        self.output_rate = output_rate or pfb.output_rate
        self.normalize = normalize

        self.bin_idx = pfb.freq_to_bin(freq_offset)
        self.bin_centre = pfb.bin_to_freq(self.bin_idx)
        # Residual: signal lands at (CW_TONE - residual) Hz in this channel
        self.residual_hz = freq_offset - self.bin_centre
        self._shift_hz = CW_TONE - self.residual_hz
        self._phase = 0.0  # running phase for continuous frequency shift

        # Pitch detection — same state as Channelizer
        self._pitch_detected = False
        self._pitch = CW_TONE
        self._secondary_pitches = []
        self._new_secondary_pitches = []
        self._known_sec_pitches = set()
        self._pitch_buf = np.zeros(0, dtype=np.float64)

        self._peak = 0.0

        # Optional post-decimation FIR bandpass (for bmorse 4kHz path).
        # Do NOT use on uhsdr path — adds group delay that breaks timing.
        self._fir_taps = None
        self._fir_zi = None
        if cw_fir_bw > 0 and self.output_rate > 0:
            from scipy.signal import firwin, lfilter_zi
            lo = max(50, CW_TONE - cw_fir_bw / 2)
            hi = min(self.output_rate / 2 - 50, CW_TONE + cw_fir_bw / 2)
            self._fir_taps = firwin(256, [lo, hi], fs=self.output_rate,
                                    pass_zero=False)
            self._fir_zi = lfilter_zi(self._fir_taps, 1.0) * 0

    @property
    def detected_pitch(self):
        return self._pitch

    @property
    def secondary_pitches(self):
        return self._secondary_pitches

    @property
    def new_secondary_pitches(self):
        pitches = self._new_secondary_pitches[:]
        self._new_secondary_pitches = []
        return pitches

    def process(self, i_samples, q_samples):
        """Same signature as Channelizer.process().  Reads from pfb.last_output."""
        pfb_out = self._pfb.last_output
        if pfb_out is None or pfb_out.shape[1] == 0:
            return None

        # Extract this channel
        ch = pfb_out[self.bin_idx]  # (n_steps,) complex at pfb.output_rate
        pfb_rate = self._pfb.output_rate

        # Frequency-shift so CW tone lands at CW_TONE Hz (time vector at pfb rate)
        n = len(ch)
        t = np.arange(n) / pfb_rate
        phase_end = self._phase + 2 * np.pi * self._shift_hz * n / pfb_rate
        phases = self._phase + 2 * np.pi * self._shift_hz * t
        self._phase = phase_end % (2 * np.pi)
        audio = (ch * np.exp(1j * phases)).real.astype(np.float64)

        # Decimate to self.output_rate if needed (e.g. 12 kHz → 4 kHz for bmorse)
        dec = pfb_rate // self.output_rate
        if dec > 1:
            audio = audio[::dec]

        # Pitch detection
        if not self._pitch_detected:
            self._pitch_buf = np.concatenate([self._pitch_buf, audio])
            needed = self.output_rate * 15
            if len(self._pitch_buf) >= needed:
                n_det = self.output_rate * 2
                spectrum = np.abs(np.fft.rfft(
                    self._pitch_buf[:n_det] * np.hanning(n_det)))
                freqs = np.fft.rfftfreq(n_det, 1.0 / self.output_rate)
                mask = (freqs >= 475) & (freqs <= 825)
                if np.any(mask):
                    spec_m = spectrum[mask]
                    freqs_m = freqs[mask]
                    peak_idx = np.argmax(spec_m)
                    peak_freq = freqs_m[peak_idx]
                    peak_amp = spec_m[peak_idx]
                    self._pitch = max(450, min(850, int(round(peak_freq))))
                    if abs(self._pitch - CW_TONE) > 5:
                        log.info("PFB auto pitch: %d Hz (expected %d Hz)",
                                 self._pitch, CW_TONE)
                    threshold = peak_amp * 0.15
                    candidates = []
                    for i in range(len(freqs_m)):
                        if abs(freqs_m[i] - peak_freq) <= 25:
                            continue
                        if spec_m[i] < threshold:
                            continue
                        lo, hi = max(0, i - 5), min(len(spec_m), i + 6)
                        if spec_m[i] == np.max(spec_m[lo:hi]):
                            candidates.append((spec_m[i], int(round(freqs_m[i]))))
                    candidates.sort(reverse=True)
                    merged = []
                    for amp, freq in candidates:
                        if not any(abs(freq - mf) < 25 for _, mf in merged):
                            merged.append((amp, freq))
                    self._secondary_pitches = [
                        max(450, min(850, f)) for _, f in merged[:2]
                    ]
                    self._known_sec_pitches = set(self._secondary_pitches)
                    if self._secondary_pitches:
                        log.info("PFB secondary pitches: %s Hz alongside primary %d Hz",
                                 self._secondary_pitches, self._pitch)
                self._pitch_detected = True
                self._pitch_buf = np.zeros(0, dtype=np.float64)

        # Optional post-dec FIR bandpass
        if self._fir_taps is not None:
            from scipy.signal import lfilter
            audio, self._fir_zi = lfilter(self._fir_taps, 1.0, audio, zi=self._fir_zi)

        # Normalise → int16 PCM
        if self.normalize == 'peak':
            peak = np.max(np.abs(audio)) if len(audio) > 0 else 0.0
            if peak > self._peak:
                self._peak = peak
            else:
                self._peak = 0.9999 * self._peak + 0.0001 * peak
            if self._peak > 0:
                audio = audio / self._peak * 0.3
            return np.clip(audio * 32767, -32767, 32767).astype(np.int16).tobytes()
        else:
            return np.clip(audio * 10.0, -32000, 32000).astype(np.int16).tobytes()


class _SubprocessDecoder:
    """Thin wrapper around a decoder subprocess — no channelization.

    Accepts pre-channelized PCM bytes from a shared Channelizer.
    """

    def __init__(self, rf_khz, snr, cmd, capture_wpm=False):
        self.rf_khz = rf_khz
        self.snr = snr
        self.decoded_text = ''
        self.total_chars = 0
        self.last_output = time.time()
        self.detected_wpm = 0  # WPM from decoder (if capture_wpm=True)
        self._capture_wpm = capture_wpm
        self.process = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if capture_wpm else subprocess.DEVNULL,
            bufsize=0,
        )

    def feed_pcm(self, pcm_bytes):
        if self.process and self.process.poll() is None:
            try:
                self.process.stdin.write(pcm_bytes)
            except (BrokenPipeError, OSError):
                pass

    def read(self):
        if not self.process:
            return ''
        chars = ''
        while True:
            ready, _, _ = select.select([self.process.stdout], [], [], 0)
            if not ready:
                break
            data = self.process.stdout.read(256)
            if not data:
                break
            chars += data.decode('latin-1', errors='replace')
        if chars:
            self.decoded_text += chars
            self.total_chars += len(chars)
            self.last_output = time.time()
        # Read WPM from stderr (non-blocking)
        if self._capture_wpm and self.process and self.process.stderr:
            while True:
                ready, _, _ = select.select([self.process.stderr], [], [], 0)
                if not ready:
                    break
                line = self.process.stderr.readline()
                if not line:
                    break
                text = line.decode('latin-1', errors='replace').strip()
                if text.startswith('WPM:'):
                    try:
                        self.detected_wpm = int(text[4:])
                    except ValueError:
                        pass
        return chars

    def kill(self):
        if self.process:
            try:
                self.process.stdin.close()
            except:
                pass
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
            self.process = None


# Load uhsdr library once at module level
_uhsdr_lib = None
def _get_uhsdr_lib():
    global _uhsdr_lib
    if _uhsdr_lib is None:
        import ctypes as _ct
        try:
            _uhsdr_lib = _ct.CDLL('./libuhsdr_cw.so')
            _uhsdr_lib.uhsdr_init.restype = _ct.c_void_p
            _uhsdr_lib.uhsdr_init.argtypes = [_ct.c_float, _ct.c_float, _ct.c_int]
            _uhsdr_lib.uhsdr_feed.restype = _ct.c_int
            _uhsdr_lib.uhsdr_feed.argtypes = [_ct.c_void_p, _ct.POINTER(_ct.c_int16),
                                               _ct.c_int, _ct.c_char_p, _ct.c_int]
            _uhsdr_lib.uhsdr_get_wpm.restype = _ct.c_int
            _uhsdr_lib.uhsdr_get_wpm.argtypes = [_ct.c_void_p]
            _uhsdr_lib.uhsdr_free.restype = None
            _uhsdr_lib.uhsdr_free.argtypes = [_ct.c_void_p]
            log.info("Loaded libuhsdr_cw.so")
        except OSError:
            log.warning("libuhsdr_cw.so not found — falling back to subprocess decoders")
    return _uhsdr_lib


class _LibDecoder:
    """In-process CW decoder via libuhsdr_cw.so (ctypes).

    Same interface as _SubprocessDecoder: feed_pcm(), read(), kill().
    No subprocess, no pipe — direct function calls.
    """

    def __init__(self, rf_khz, snr, freq, sample_rate=12000, wpm=0):
        import ctypes as _ct
        self.rf_khz = rf_khz
        self.snr = snr
        self.decoded_text = ''
        self.total_chars = 0
        self.last_output = time.time()
        self.detected_wpm = 0
        self._spawn_wpm   = wpm   # WPM this instance was created with (0=auto)
        self._outbuf = _ct.create_string_buffer(4096)
        self._pending = ''

        lib = _get_uhsdr_lib()
        self._lib = lib
        self._handle = lib.uhsdr_init(_ct.c_float(freq),
                                       _ct.c_float(sample_rate),
                                       _ct.c_int(wpm)) if lib else None

    def feed_pcm(self, pcm_bytes):
        if not self._handle:
            return
        import ctypes as _ct
        samples = np.frombuffer(pcm_bytes, dtype=np.int16)
        if len(samples) == 0:
            return
        # Ensure contiguous memory
        if not samples.flags['C_CONTIGUOUS']:
            samples = np.ascontiguousarray(samples)
        n = self._lib.uhsdr_feed(
            self._handle,
            samples.ctypes.data_as(_ct.POINTER(_ct.c_int16)),
            len(samples),
            self._outbuf, 4096)
        if n > 0:
            wpm = self._lib.uhsdr_get_wpm(self._handle)
            if wpm > 0:
                self.detected_wpm = wpm
            chars = self._outbuf.value[:n].decode('latin-1', errors='replace')
            self._pending += chars
            self.decoded_text += chars
            self.total_chars += n
            self.last_output = time.time()

    def read(self):
        text = self._pending
        self._pending = ''
        return text

    def kill(self):
        if self._handle:
            self._lib.uhsdr_free(self._handle)
            self._handle = None


# Load bmorse library
_bmorse_lib = None
def _get_bmorse_lib():
    global _bmorse_lib
    if _bmorse_lib is None:
        import ctypes as _ct
        try:
            _bmorse_lib = _ct.CDLL('./libbmorse.so')
            _bmorse_lib.bmorse_create.restype = _ct.c_void_p
            _bmorse_lib.bmorse_create.argtypes = [_ct.c_float, _ct.c_float, _ct.c_int]
            _bmorse_lib.bmorse_feed.restype = _ct.c_int
            _bmorse_lib.bmorse_feed.argtypes = [_ct.c_void_p, _ct.POINTER(_ct.c_int16),
                                                 _ct.c_int, _ct.c_char_p, _ct.c_int]
            _bmorse_lib.bmorse_get_wpm.restype = _ct.c_int
            _bmorse_lib.bmorse_get_wpm.argtypes = [_ct.c_void_p]
            _bmorse_lib.bmorse_destroy.restype = None
            _bmorse_lib.bmorse_destroy.argtypes = [_ct.c_void_p]
            log.info("Loaded libbmorse.so")
        except OSError:
            pass  # bmorse library not available
    return _bmorse_lib


# ---------------------------------------------------------------------------
# libitila.so — Bayesian CW decoder (envelope in, callsigns out)
# ---------------------------------------------------------------------------

# Morse element counts: number of dahs per character.  Chars with 0 dahs
# (E, I, S, H, 5) decode naturally from pure-dit noise streams / QRN, so
# short callsigns composed mostly of these are highly likely to be decoder
# hallucinations on noisy bands.  Used by _is_dit_heavy_short() to suppress
# the SE5E / I5I / E5H / E3GEE class on the SCP-bypass emit path.
_MORSE_DAH_COUNT = {
    'A': 1, 'B': 1, 'C': 2, 'D': 1, 'E': 0, 'F': 1, 'G': 2,
    'H': 0, 'I': 0, 'J': 3, 'K': 2, 'L': 1, 'M': 2, 'N': 1,
    'O': 3, 'P': 2, 'Q': 3, 'R': 1, 'S': 0, 'T': 1, 'U': 1,
    'V': 1, 'W': 2, 'X': 2, 'Y': 3, 'Z': 2,
    '0': 5, '1': 4, '2': 3, '3': 2, '4': 1, '5': 0,
    '6': 1, '7': 2, '8': 3, '9': 4,
}

def _is_dit_heavy_short(call):
    """True if call is 3-5 chars and composed primarily of 0-dah chars
    (E, I, S, H, 5).  Real ≤5 char contest calls almost always include
    ≥2 dah-bearing chars (K, W, N, M, 0, 1, 9 etc).  Sampling of today's
    9 hand-blacklisted hallucinations (E5H, I5I, E5ET, SE5E, SE5I, EU4U,
    EA5S, SE4E, E3GEE) shows 7/9 match this predicate.  Applied only on
    the SCP-bypass emit path (CALL_RE-valid but NOT in MASTER.SCP) where
    noise probability is highest.  H8N and EU4U escape — kept on
    per-call blacklist."""
    if not (3 <= len(call) <= 5):
        return False
    n_all_dit = sum(1 for c in call if _MORSE_DAH_COUNT.get(c, 1) == 0)
    return n_all_dit >= 3

# Rare / "most-wanted" DXCC callsign prefixes.  A bypass [unverified] spot whose
# prefix matches one of these is almost certainly a decoder ghost: real activity
# from these entities is rare and always announced, so it's already in MASTER.SCP
# and arrives via the [exact] path — NOT via bypass.  DXers run HamAlert on
# exactly these prefixes, so a fabricated one generates loud public false alarms
# (N6TA's T5/Somalia report 2026-06-05; T5F/S7J still leaked [unverified] as of
# 2026-06-14).  Gating bypass on these has ~zero recall cost: a genuine new one
# is still caught by other RBN skimmers and lands in SCP within days.  Prefixes
# are matched by startswith; ITU allocation makes them unambiguous (the common
# entities KH6/KP4/VK1-8/3D2-Fiji/F-France are deliberately NOT here — only the
# rare KH/KP/VK0/FT5 variants).  See feedback_bypass_consensus_gate.
_RARE_DXCC_PREFIXES = (
    # Expanded 2026-06-21 (WF8Z: "this happens constantly" — H4I/Solomon + TI9
    # leaking [unverified] to RBN with zero RBN corroboration). Validated
    # collision-free vs MASTER.SCP and add_calls. Semi-active entities deliberately
    # EXCLUDED (VP8 Falklands, VP2 Caribbean, 3W/XV Vietnam, FK/FO Pacific-tourist,
    # KH8 Samoa, D4 Cape Verde) — a casual non-SCP op there could be real; this
    # list is only genuinely-rare/most-wanted where a non-SCP bypass call is
    # ~always a ghost (a real one is SCP-listed -> [exact], unaffected).
    # --- Most-wanted / Atlantic / Antarctic ---
    'P5', '3Y', 'BS7', 'BV9P', 'KP1', 'KP5', 'CE0X', 'CE0Y', 'CE0Z',
    'FT5', 'ZS8', 'ZD8', 'ZD9',
    # --- Pacific (rare) ---
    'KH1', 'KH3', 'KH4', 'KH5', 'KH7K', 'KH9', 'VK0', 'ZL8', 'ZL9',
    'ZK1', 'ZK2', 'ZK3', 'H4', 'H40', 'C2', 'T2', 'T30', 'T31', 'T32', 'T33',
    'E5', 'E6', 'V6', 'V7', '5W', 'A3', 'TX', 'FW', 'VP6',
    # --- Africa (rare) ---
    '3C', '3C0', '3B6', '3B7', '3B9', 'D2', 'D6', '5A', '5R', '5T', '5U', '5V',
    '9L', '9Q', '9U', '9X', 'TN', 'TL', 'TJ', 'TR', 'ST', 'Z8', 'J2',
    'S0', 'S7', 'S9', '6O', 'T5', '7O', 'E3', 'E4',
    # --- Asia / Middle East ---
    '1A', '1S', '9M0', 'A5', 'XU', 'XW', 'XX9', 'XY', 'XZ', 'TI9',
)

def _is_rare_dxcc_prefix(call, prefixes=_RARE_DXCC_PREFIXES):
    """True if `call` begins with a rare-DXCC prefix (see _RARE_DXCC_PREFIXES)."""
    if not call:
        return False
    return any(call.startswith(p) for p in prefixes)

_ITILA_CQ_WORDS = {'CQ', 'TEST', 'CWT', 'SST', 'MST', 'FD', 'SS', 'NA', 'UP'}
# QRZ/QRL deliberately NOT runner anchors. After a QSO the runner sends
# "TU CALL 5NN QRZ?" and the next decode chunk often starts with the next
# caller — extracting after QRZ grabs the wrong station. CQ + contest tokens
# uniquely identify runners; we lose nothing real by dropping QRZ here.
# Base callsign: 1-2 prefix letters, 1-2 digits, 1-4 suffix letters
# Optional leading digit (2026-09-21, T1 via WX7V review): real digit-first
# prefixes (9A Croatia, 4X Israel, 5B Cyprus, 3A Monaco, 2E UK, 9M/9L/9Q/…) were
# silently never extracted on the ITILA path — the old `^[A-Z]{1,2}` rejected any
# call starting with a digit. Letter-then-digit prefixes (H4, T5, P5) already
# worked (the digit reads as the leading number). Kept tighter than CALL_RE's
# `[A-Z0-9]{1,2}` — requires ≥1 letter in the prefix, so all-digit garbage (991AA)
# still fails. Changes spot output → PLAN.md measurement run before shipping.
# (?!5NN) guard (2026-10-03, WX7V test case): the leading digit also let a
# run-on contest report through as a "call" (5NN5TU, 5NN5NN, 5NN2N — all seen in
# live CQP raw decodes). No real call starts 5NN (5N Nigeria is 5N+digit).
_BASE_CALL_PAT = re.compile(r'^(?!5NN)[0-9]?[A-Z]{1,2}[0-9]{1,4}[A-Z]{1,6}$')
# Slash suffixes that don't make it a new full callsign: /P /M /MM /QRP /0-9
_SLASH_SUFFIX_PAT = re.compile(r'^([0-9]|P|M|MM|QRP|A|B)$')

def _is_base_call(tok):
    # 99%+ of real base callsigns are 4-7 chars; 8+ are almost all slash calls
    # which Case 1 in _itila_extract_cq_call handles separately.  An 8+ char
    # match here is almost always trailing decoder garbage glommed onto a real
    # call (e.g. HB9AMO → "HB9AMOHBM").
    #
    # 3-char minimum — 205 SCP calls are 3 chars (M7Z, M3A, G6M, M2G, M0X,
    # G3X, G8X — common UK/EU contest 1x1 calls).  Live RF (2026-04-26 07:00)
    # caught M7Z calling CQ at 7018.6 with raw text containing "M7Z" 4+ times
    # across windows, but the previous 4-char floor blocked extraction.
    return bool(_BASE_CALL_PAT.match(tok)) and 3 <= len(tok) <= 7

def _itila_extract_all_calls(text, min_count=2):
    """Extract callsigns that appear at least min_count times in raw decoded text.

    Used for context extraction when a CQ was seen on this bin recently.
    Requires repetition to filter noise — real calls get repeated in QSOs.
    Returns list of unique callsign strings, most-repeated first.
    """
    tokens = re.findall(r'[A-Z0-9]{4,10}', text.upper())
    from collections import Counter
    counts = Counter()
    for tok in tokens:
        if _is_base_call(tok) and tok not in FALSE_POSITIVES:
            counts[tok] += 1
    return [call for call, cnt in counts.most_common() if cnt >= min_count]


def _itila_extract_cq_call(text, valid_calls=None):
    """Extract callsign adjacent to CQ/TEST in decoded Morse text.

    Handles full slash callsigns in all forms:
      CALL/SUFFIX  — W1AW/0, K9MA/P, K9MA/MM, K9MA/QRP
      PREFIX/CALL  — PJ2/AG3I, VE3/WF8Z
      Split tokens — slash decoded as space: ['PJ2', 'AG3I'] → PJ2/AG3I

    `valid_calls` (set of SCP callsigns) is optional but strongly recommended
    for 3-char-extraction correctness: when both M7Z (real) and M7G (noise)
    appear as candidates, picking the SCP-valid one beats picking by recency.

    Returns callsign string (with slash) or None.
    """
    tokens = re.findall(r'[A-Z0-9]+(?:/[A-Z0-9]+)*', text.upper())

    # Split on DE boundary: "EC7RDE" → "EC7R", "DE"; "EC7RDEN1MX" → "EC7R", "DE", "N1MX"
    # Only split when the part before DE looks like a callsign (letter+digit pattern)
    split_de = []
    for tok in tokens:
        m = re.match(r'^([A-Z]{1,2}\d[A-Z0-9]*?)DE([A-Z0-9].*)?$', tok)
        if m and m.group(1) and len(m.group(1)) >= 4:
            split_de.append(m.group(1))
            split_de.append('DE')
            if m.group(2):
                split_de.append(m.group(2))
        else:
            split_de.append(tok)
    tokens = split_de

    # Split merged CQ+callsign tokens (e.g. "CQCWTWJ9B" → "CQ", "CWT", "WJ9B")
    _SPLIT_PREFIXES = ('CWT', 'CQ', 'TEST', 'MST', 'SST', 'QRZ')
    expanded = []
    for tok in tokens:
        remaining = tok
        while remaining:
            matched = False
            for prefix in _SPLIT_PREFIXES:
                if remaining.startswith(prefix) and len(remaining) > len(prefix):
                    tail = remaining[len(prefix):]
                    if re.match(r'[A-Z]{1,2}\d', tail):
                        expanded.append(prefix)
                        expanded.append(tail)
                        remaining = ''
                        matched = True
                        break
                    else:
                        expanded.append(prefix)
                        remaining = tail
                        matched = True
                        break
            if not matched:
                expanded.append(remaining)
                break
    tokens = expanded

    # Collect ALL callsign candidates from each CQ window.
    # Returning the most-frequent (last among ties) beats grabbing the first
    # because ITILA sometimes garbles the first occurrence of a repeated
    # callsign (e.g. "CQ CQ E E A2JD K2JD K" → prefer K2JD over A2JD).
    candidates = []

    # Fuzzy CQ trigger matching: allow 1-char substitution (FWT→CWT, TES→TEST, CWE→CWT)
    # Same-kind constraint on the substituted char: Morse confusions happen
    # between letters (F=··─· ↔ C=─·─·, T=─ ↔ E=·) but not between letters
    # and digits (digits are all 5-element, most letters are 1-4 elements —
    # a decoder mishear would mangle other chars too).  Without this, "C2"
    # fuzzy-matches "CQ" (Q→2), turning every Nauru-prefix-shaped noise
    # token into a CQ trigger and emitting C2Y when the real call was NC2Y
    # (observed 2026-05-25 on 14046).
    _FUZZY_CQ = {'CQ', 'CWT', 'TEST', 'SST', 'MST', 'FD', 'SS', 'NA', 'UP'}
    def _is_cq_trigger(tok):
        if tok in _ITILA_CQ_WORDS:
            return True
        if len(tok) < 2 or len(tok) > 5:
            return False
        for cq in _FUZZY_CQ:
            # Fuzzy (1-char) matching ONLY for CQ words >=3 chars. A single
            # substitution on a 2-char word is far too loose — ubiquitous
            # ragchew/exchange tokens fire it and spot non-CQ stations mid-QSO:
            # FB->FD, GA->NA, ES->SS, UR->UP (K5TR report 2026-06-07, where
            # "FB JIM N3BB DE N5RZ" spotted N3BB/N5RZ as CQers). 2-char triggers
            # must match exactly — already handled above via _ITILA_CQ_WORDS.
            if len(cq) < 3:
                continue
            if len(tok) == len(cq):
                diffs = [(a, b) for a, b in zip(tok, cq) if a != b]
                if len(diffs) == 1 and diffs[0][0].isalpha() == diffs[0][1].isalpha():
                    return True
            if len(tok) == len(cq) - 1 and cq.startswith(tok):
                return True
        return False

    for i, tok in enumerate(tokens):
        if not _is_cq_trigger(tok):
            continue
        # 5 tokens after CQ trigger — wide enough for "CQ NA NA E HZ1TT" pattern
        # but narrow enough to block answering stations (6+ tokens out)
        for j in range(i + 1, min(i + 6, len(tokens))):
            t = tokens[j]

            # Case 1: already a slash call in one token
            if '/' in t:
                parts = t.split('/', 1)
                left, right = parts[0], parts[1]
                if _is_base_call(left) and right:
                    candidates.append(t if len(right) <= 4 else left)
                    break  # unambiguous — stop scanning this CQ window
                if _is_base_call(right) and re.match(r'^[A-Z]{1,2}[0-9]', left):
                    candidates.append(t)
                    break
                for part in (right, left):
                    if _is_base_call(part):
                        candidates.append(part)
                        break
                break

            # Case 2: plain base call — continue scanning (don't break) so we
            # collect both occurrences when callsign is repeated after garble
            if _is_base_call(t):
                if j + 1 < min(i + 6, len(tokens)):
                    nxt = tokens[j + 1]
                    if _SLASH_SUFFIX_PAT.match(nxt):
                        candidates.append(f'{t}/{nxt}')
                        break  # slash suffix found — unambiguous
                candidates.append(t)
                continue  # keep scanning for possible second clean copy


            # Case 3: short DX prefix (e.g. PJ2, VE3) — slash decoded as space
            if re.match(r'^[A-Z]{1,2}[0-9]$', t) and j + 1 < min(i + 6, len(tokens)):
                nxt = tokens[j + 1]
                if _is_base_call(nxt):
                    candidates.append(f'{t}/{nxt}')
                    break

    if not candidates:
        return None

    # If we have a callsign DB, strongly prefer SCP-valid candidates over
    # noise candidates of the same shape.  Necessary now that 3-char calls
    # are allowed: real call M7Z and noise call M7G both pass the regex,
    # and old recency-based tie-break was picking M7G half the time.
    from collections import Counter
    if valid_calls is not None:
        scp_cands = [c for c in candidates if c in valid_calls]
        if scp_cands:
            counts = Counter(scp_cands)
            max_count = max(counts.values())
            for c in reversed(scp_cands):
                if counts[c] == max_count:
                    return c

    # Fallback: most frequent candidate; break ties by last occurrence.
    counts = Counter(candidates)
    max_count = max(counts.values())
    for c in reversed(candidates):
        if counts[c] == max_count:
            return c
    return candidates[-1]


_itila_lib = None
_ITILA_LIBS = {'itila': './libitila.so', 'itila2': './libitila2.so', 'itila3': './libitila3_scanner.so',
               'deepcw': './libitila2.so', 'chorus': './libitila2.so', 'chorus3': './libitila3_scanner.so'}
_itila_lib_path = _ITILA_LIBS['itila']
# Each decoder runs with its own scanner: itila with itila_scanner.c, itila2 with itila2_scanner.c.
_SCANNER_LIBS = {'itila': './libitila_scanner.so', 'itila2': './libitila2_scanner.so',
                 'itila3': './libitila3_scanner.so',   # itila3: isolated streaming coherent Bayesian scanner & decoder
                 'deepcw': './libitila2_scanner.so',   # deepcw: itila2's scanner built by `make dcw4` (docs/DEEPCW.md)
                 'chorus': './libitila2_scanner.so',   # chorus: itila2 and DeepCW on every bin, their decisions combined
                 'chorus3': './libitila3_scanner.so'}  # chorus3: itila3 + streamed DeepCW (a second scanner, role dcw)
_scanner_lib_path = _SCANNER_LIBS['itila']
_scanner_loaded = False

def _select_cw_decoder(name):
    """Choose the decoder and scanner libraries (config key cw_decoder)."""
    global _itila_lib_path, _scanner_lib_path
    if name not in _ITILA_LIBS:
        raise ValueError("cw_decoder must be one of %s, got %r" % (sorted(_ITILA_LIBS), name))
    if _itila_lib and _itila_lib_path != _ITILA_LIBS[name]:
        raise RuntimeError("cw_decoder cannot change after %s is loaded" % _itila_lib_path)
    if _scanner_loaded and _scanner_lib_path != _SCANNER_LIBS[name]:
        raise RuntimeError("cw_decoder cannot change after %s is loaded" % _scanner_lib_path)
    _itila_lib_path = _ITILA_LIBS[name]
    _scanner_lib_path = _SCANNER_LIBS[name]
    log.info("CW decoder: %s (%s, %s)", name, _itila_lib_path, _scanner_lib_path)
    return _itila_lib_path

_dcw4_mode = 0          # DeepCW (docs/DEEPCW.md): 1 the decoder (cw_decoder deepcw), 2 beside itila2 (deepcw_compare)
_dcw4_weights = None    # its weights blob (deepcw_weights; default dcw4/deepcw-v4-narrow.bin beside this file)
_dcw4_on = 0            # the mode the scanner took (0: the build has no DeepCW, or the weights did not load)
_itila3_mode = 0        # cw_decoder itila3: streaming coherent complex-baseband Bayesian decoder
_ledger = None          # cw_decoder chorus4: freq_ledger.Ledger beside chorus3's rules (records and logs, decides nothing)
_ledger_stats_t = 0.0
_rule4 = None           # spot_rule4_log (with chorus4, off by default): spot_rule4.Rule4 beside the rules, log only
_rule4_t = 0.0
_chorus3 = False        # cw_decoder chorus3: itila3 and streamed DeepCW on every band (two scanners), both through
                        # spot_rule3, combined by the chorus (cdub89/SparkGap#91); DeepCW's windows are not used
_dcw_majority = False   # chorus_dcw_majority (chorus3): DeepCW agrees only if it read the call as often as any near rival
_itila3_notch = False   # itila3 with spot_rule_notched_freqs: NotchedFreqs.txt spawns no bins
_chorus = False         # cw_decoder chorus: itila2's and DeepCW's windows each through their own rule, combined
CHORUS_S = 600.0        # chorus: DeepCW's spots and text an itila2 spot is checked against, and the re-spot time
CHORUS_KHZ = 0.2        # chorus: ... this close in frequency
_rival_reads = False     # chorus_rival_reads: a rival DeepCW read less often than itila2's call is no rival
_near_rival = False      # chorus_near_rival: a DeepCW read two characters off itila2's call (or the whole of it) is a rival
NEAR_RIVAL_S = 300.0     # ... read this recently (CQ WW: the runner's call DeepCW read, ours a mangle of it)
_silent_listen = False   # chorus_silent_listen: itila2 alone, DeepCW decoding there but reading nothing near it: held
SILENT_KHZ = 0.15        # ... DeepCW's text this close
SILENT_BEFORE_S = 60.0   # ... from this long before the spot
SILENT_AFTER_S = 30.0    # ... to this long after (its windows lag): the call waits this long
RIVAL_READS = 2          # chorus_rival_reads: ... DeepCW's windows that read itila2's call, at least this many
_callev_preset = None   # deepcw_callev: IonoSpotter's evidence extractor (callev/) on DeepCW's words, chorus only
_callev_lib = None      # its libsg_callev.so, loaded once
_callev_spots = deque()  # (t, kHz, call): what the extractor spotted, CALLEV_S
_rescore_on = False      # deepcw_rescore_log (log only): each chorus dispute scored on DeepCW's own frame posteriors
RESCORE_KEEP_S = 360.0   # deepcw_rescore_log: DeepCW's call-like word records kept this long
RESCORE_WAIT_S = 60.0    # ... a dispute is scored this long after it, so DeepCW's next take is in
_rescore_recs = deque()  # (t, kHz, word, rows): DeepCW word records with a digit, 3-12 characters
_rescore_pending = []    # (due, kHz, itila2's call, DeepCW's call, kind)
_rescore_last = {}       # (itila2's, DeepCW's, kHz) -> when last scored: once in 10 min
_rescore_judge = False   # deepcw_rescore_judge: rescoring decides two kinds of chorus dispute (below)
RESCORE_JUDGE_LLR = 5.0  # ... by this margin: shadow 12-19..21, 463 live disputes, 95-96% right on those kinds
_rescore_judge_pending = []   # (due, itila2's held spot, DeepCW's rival)
_alone_beacons = None    # deepcw_alone_beacon: beacon homes (RBN's list + archives); a beacon there is a second voice
ALONE_NCDXF_KHZ = 0.2    # deepcw_alone_beacon: an NCDXF call this close to an NCDXF frequency (shadow 12-19: within
                         # 0.2 kHz 125 confirmed, none not; 0.5-5 kHz off, 1 confirmed and 15 not: a strong beacon's
                         # leakage into nearby bins)
_dcw_stream = False      # deepcw_stream: DeepCW's word records taken every DCW_STREAM_S, each word logged as it closes
DCW_STREAM_S = 1.0
CALLEV_S = 900.0        # deepcw_callev: a DeepCW-alone call waits this long for a second voice
I2_READS_S = 900.0      # deepcw_callev: itila2's reads a frequency kept this long for the overrule check (= CALLEV_S:
                        # the extractor can confirm a waiting call up to 15 min after itila2 read the right one)


def _edits(a, b):
    """Levenshtein distance between two calls."""
    p = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        q = [i]
        for j, y in enumerate(b, 1):
            q.append(min(p[j] + 1, q[j - 1] + 1, p[j - 1] + (x != y)))
        p = q
    return p[-1]


def _callev_load(scp):
    """deepcw_callev: libsg_callev.so (`make callev`) and its MASTER.SCP; the extractor off if either fails."""
    global _callev_lib, _callev_preset
    import ctypes as _ct
    if _callev_lib is not None:
        return True
    try:
        lib = _ct.CDLL(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'libsg_callev.so'))
    except OSError as e:
        log.error("deepcw_callev: %s (build it with `make callev`, docs/DEEPCW.md); off", e)
        _callev_preset = None
        return False
    lib.sg_callev_load_scp.restype = _ct.c_int
    lib.sg_callev_load_scp.argtypes = [_ct.c_char_p]
    lib.sg_callev_new.restype = _ct.c_void_p
    lib.sg_callev_new.argtypes = [_ct.c_char_p]
    lib.sg_callev_feed.restype = _ct.c_int
    lib.sg_callev_feed.argtypes = [_ct.c_void_p, _ct.c_char_p, _ct.c_double, _ct.c_double, _ct.c_uint]
    lib.sg_callev_tick.argtypes = [_ct.c_void_p, _ct.c_double]
    lib.sg_callev_take.restype = _ct.c_int
    lib.sg_callev_take.argtypes = [_ct.c_void_p, _ct.c_char_p, _ct.c_int]
    if not lib.sg_callev_load_scp(scp.encode()):
        log.error("deepcw_callev: MASTER.SCP %s did not load; off", scp)
        _callev_preset = None
        return False
    _callev_lib = lib
    log.info("deepcw_callev: IonoSpotter's evidence extractor (%s) checks DeepCW's own spots (MASTER.SCP %s)",
             _callev_preset, scp)
    return True


def _dcw_word_log(rec, f_hz, now):
    """deepcw_stream: one DeepCW word record as a log line: its kHz, its audio start and end (t0, t1: now less the
    record's d0 and d1, s), how long after its last character it was taken (lag), its level and speed, the word."""
    try:
        r = json.loads(rec)
        w, d0, d1 = str(r['w']), float(r['d0']), float(r['d1'])
    except (ValueError, KeyError, TypeError):
        return
    lvl, wpm = r.get('wsnr'), r.get('wwpm')
    log.info("DCW4 word %.2f kHz t0=%.2f t1=%.2f lag=%.1f lvl=%s wpm=%s: %r", f_hz / 1000.0, now - d0, now - d1, d1,
             '-' if lvl is None else f"{lvl:.0f}", '-' if wpm is None else f"{wpm:.0f}", w)


def _dcw_stream_poll(scanners, now):
    """deepcw_stream: every DCW_STREAM_S, each bin's DeepCW word records go to the extractor (as the window's take
    would, earlier) and each word is logged as it closes ("DCW4 word"). DeepCW streams: its stitcher closes a word a
    median 19 s after its last character (docs/DEEPCW.md); the window only collects them. The window's text (itila_sc_dcw4_take) is a separate buffer, untouched,
    so the windowed chorus reads as before. A head start on a streaming chorus (DeepCW's words through a word-by-word
    rule, spot_rule3's feed_decode)."""
    if not (_dcw_stream and _chorus and _callev_preset and _dcw4_on):
        return
    for sc in scanners:
        if not sc or not sc._sc or now - getattr(sc, '_dcw_stream_t', -1e18) < DCW_STREAM_S:
            continue
        sc._dcw_stream_t = now
        for f_hz in sc._sc.list_bins():
            _callev_feed(sc, f_hz, sc._bins.get(f_hz, {}), now)


def _dcw3_word(scanner, f_hz, rec, now):
    """cw_decoder chorus3: one DeepCW word record of a role "dcw" scanner as a decode for the chorus rule (spot_rule3),
    as itila3's own words go to the spot rule: its kHz, audio start and end (now less the record's d0, d1), level, speed."""
    try:
        r = json.loads(rec)
        w, d0, d1 = str(r['w']).upper(), float(r['d0']), float(r['d1'])
    except (ValueError, KeyError, TypeError):
        return
    if not w.strip():
        return
    st = scanner._bins.get(f_hz)
    if st is None:
        st = scanner._bins[f_hz] = {'h100': None, 'h200': None, 'pending': [], 'wpm': 0, 'snr': 0.0,
                                    'text_buf': '', 'spotted': set(), 'last_cq_time': 0.0,
                                    'window_id_next': 0, 'bin_seq': _new_bin_seq(f_hz)}
    st['c_seen'] = now                      # a bin DeepCW reads is alive (collect() closes idle ones)
    lvl, wpm = r.get('wsnr'), r.get('wwpm')
    lvl = float(lvl) if lvl is not None else float(st.get('snr', 0.0))
    if _ledger is not None:
        _rule4_feed(_ledger.add_deepcw(('d', f_hz, st['bin_seq']), f_hz / 1000.0, w, d0, d1, lvl, now), now)
    if wpm:
        st['wpm'] = int(float(wpm))
    st['pending'].append(SpotIntent(
        call='', freq_khz=f_hz / 1000.0, snr_db=lvl, wpm=st['wpm'], is_runner=True, bin_id=id(st),
        window_text=w, snr500=None, bin_seq=st['bin_seq'], word_snr=[lvl], decoder='dcw3',
        decode=(now - d0, now - d1, None)))
_RS_ALPHA = ",./0123456789?ABCDEFGHIJKLMNOPQRSTUVWXYZ"   # DeepCW's classes 0-39; 40 space, 41 blank


def _rescore_add(rec, f_hz, now):
    """deepcw_rescore_log: keep one DeepCW word record (its text and its stitched log-posterior rows) a while."""
    try:
        r = json.loads(rec)
        w, rows = str(r['w']), r.get('rows')
    except (ValueError, KeyError, TypeError):
        return
    if rows and 3 <= len(w) <= 12 and any(ch.isdigit() for ch in w):
        _rescore_recs.append((now, f_hz / 1000.0, w, rows))
    while _rescore_recs and now - _rescore_recs[0][0] > RESCORE_KEEP_S:
        _rescore_recs.popleft()


def _rescore_ctc(rows, s):
    """log P(s | DeepCW's rows) by CTC forced alignment (a space in one word's rows counts as blank)."""
    import math
    lab = [_RS_ALPHA.index(c) for c in s if c in _RS_ALPHA]
    if not lab or not rows:
        return -math.inf

    def lse(a, b):
        if a < b:
            a, b = b, a
        return a if b == -math.inf else a + math.log1p(math.exp(b - a))
    ext = [41]
    for c in lab:
        ext += [c, 41]
    L = len(ext)
    a = [-math.inf] * L
    a[0], a[1] = rows[0][41], rows[0][ext[1]]
    for r in rows[1:]:
        n = [-math.inf] * L
        for i in range(L):
            v = a[i]
            if i >= 1:
                v = lse(v, a[i - 1])
            if i >= 2 and ext[i] != 41 and ext[i] != ext[i - 2]:
                v = lse(v, a[i - 2])
            n[i] = v + r[ext[i]] if v != -math.inf else -math.inf
        a = n
    return lse(a[L - 1], a[L - 2])


def _rescore_rows(b64):
    import base64
    import math
    q = base64.b64decode(b64)
    out = []
    for t in range(len(q) // 42):
        r = [-30.0 if q[t * 42 + k] == 255 else -q[t * 42 + k] / 4.0 for k in range(42)]
        hi, lo = max(r[41], r[40]), min(r[41], r[40])
        r[41] = hi + math.log1p(math.exp(lo - hi))
        out.append(r)
    return out


def _rescore_note(f, i2, dc, kind, now):
    """deepcw_rescore_log: score this dispute once DeepCW's next records are in (log only)."""
    if not _rescore_on or not i2 or not dc or i2 == dc:
        return
    key = (i2, dc, round(f))
    if now - _rescore_last.get(key, -1e18) < 600.0:
        return
    _rescore_last[key] = now
    _rescore_pending.append((now + RESCORE_WAIT_S, f, i2, dc, kind))


def _rescore_llr(i2, dc, f, t0, t1):
    """The log-likelihood ratio of i2 over dc on DeepCW's frame posteriors: its words like either within 0.25 kHz
    from t0 to t1, each word's ratio capped at +-20; and how many words were scored."""
    import difflib
    import math
    llr, n = 0.0, 0
    for t, g, w, rows in _rescore_recs:
        if abs(g - f) > 0.25 or not (t0 <= t <= t1):
            continue
        if max(difflib.SequenceMatcher(None, w, i2).ratio(), difflib.SequenceMatcher(None, w, dc).ratio()) < 0.6:
            continue
        rr = _rescore_rows(rows)
        a, b = _rescore_ctc(rr, i2), _rescore_ctc(rr, dc)
        if max(a, b) < -60 or (a == -math.inf and b == -math.inf):
            continue
        llr += max(-20.0, min(20.0, a - b))
        n += 1
    return llr, n


def _rescore_piece(a, b):
    """deepcw_rescore_judge: one call a piece of the other (KI4P in KI4PS, K6T in K6TTA): a lost tail or lead,
    which DeepCW's frames don't settle (shadow 12-22: both such vetoes skipped went out as busts), so no judgement."""
    a, b = _call_base(a), _call_base(b)
    return a != b and (a in b or b in a)


def _rescore_due(now):
    """deepcw_rescore_log: the disputes due, scored and logged: the log-likelihood ratio of itila2's call over
    DeepCW's on DeepCW's own frame posteriors, summed over its words like either within 0.25 kHz from 300 s before
    to RESCORE_WAIT_S after (each word's ratio capped at +-20). Positive: DeepCW's ears favour itila2's call."""
    if not _rescore_pending:
        return
    keep = []
    for item in _rescore_pending:
        due, f, i2, dc, kind = item
        if due > now:
            keep.append(item)
            continue
        llr, n = _rescore_llr(i2, dc, f, due - RESCORE_WAIT_S - 300.0, due)
        log.info("RESCORE %s vs %s %.1f kHz (%s): LLR %+.1f over %d words", i2, dc, f, kind, llr, n)
    _rescore_pending[:] = keep
    for k in [k for k, t in _rescore_last.items() if now - t > 600.0]:
        del _rescore_last[k]


def _callev_feed(scanner, f_hz, st, now):
    """deepcw_callev: the DeepCW word records of the bin at f_hz to its band's extractor (main thread only: one
    extractor a scanner, words in the order they reach it), and the extractor's spots into _callev_spots."""
    import ctypes as _ct
    if not (_callev_preset and _callev_lib and _dcw4_on and scanner._sc):
        return
    x = getattr(scanner, '_callev', None)
    if x is None:
        x = scanner._callev = _callev_lib.sg_callev_new(str(_callev_preset).encode())
        scanner._callev_buf = _ct.create_string_buffer(1 << 20)
        if not x:
            log.error("deepcw_callev: no such preset %r; off", _callev_preset)
            return
    buf = scanner._callev_buf
    n = scanner._sc._lib.itila_sc_dcw4_take_records(scanner._sc._h, _ct.c_double(f_hz), buf, len(buf))
    if n > 0:
        slot = st.get('bin_seq', 0) & 0xffffffff
        for rec in buf.value.split(b'\n'):
            if rec:
                _callev_lib.sg_callev_feed(x, rec, now, f_hz, slot)
                if _dcw_stream:
                    _dcw_word_log(rec, f_hz, now)
                if _chorus3 and getattr(scanner, '_role', None) == 'dcw':
                    _dcw3_word(scanner, f_hz, rec, now)
                if _rescore_on:
                    _rescore_add(rec, f_hz, now)
    _callev_lib.sg_callev_tick(x, now)
    if _callev_lib.sg_callev_take(x, buf, len(buf)) > 0:
        for line in buf.value.decode('ascii', 'replace').splitlines():
            p = line.split()
            if len(p) >= 3:
                _callev_spots.append((float(p[0]), float(p[1]) / 1000.0, p[2]))
                log.info("CALLEV %s %.1f", p[2], float(p[1]) / 1000.0)
                if _rule4 is not None:
                    _rule4.on_second_voice(p[2], float(p[1]) / 1000.0, now)
    while _callev_spots and now - _callev_spots[0][0] > 2 * CALLEV_S:
        _callev_spots.popleft()


def _itila2_family(cfg):
    """The itila2 family: itila2, those on its scanner (deepcw, chorus), and itila3, which has its own."""
    return cfg.get('cw_decoder', 'itila2') in ('itila2', 'itila3', 'deepcw', 'chorus')


def _call_base(call):
    """The station a call names: its longest part (W7SWL/B and TI5/VA3RA are W7SWL and VA3RA), as spot_rule2.base."""
    return max(call.split('/'), key=len) if '/' in call else call


def _near_call(call, w):
    """chorus_near_rival / chorus_silent_listen: w could be the same signal read differently: one Morse error
    (morse_near), up to two characters off, or call a piece of w (O9J of IO9J); a call, not 5NN; the same station in
    another form (RA0LQ/M, RA0LQ/MM) is not near, it is the call."""
    from spot_rule2 import CALL_RE, morse_near
    if w == call or len(w) < 3 or not CALL_RE.match(w) or not any(ch.isdigit() for ch in w):
        return False
    if _call_base(w) == _call_base(call):
        return False
    return morse_near(call, w) or _edits(w, call) <= 2 or (call in w and len(call) < len(w))


def _chorus_beacon(call, f):
    """A beacon at home is never held for DeepCW's garble of it: a /B, or an NCDXF call within ALONE_NCDXF_KHZ."""
    from spot_rule2 import NCDXF, NCDXF_KHZ
    return call.endswith('/B') or (call in NCDXF and any(abs(f - x) <= ALONE_NCDXF_KHZ for x in NCDXF_KHZ))


def _select_near_rival(near, silent):
    """Configs chorus_near_rival and chorus_silent_listen (both off by default), for an itila2-alone call DeepCW
    neither spotted nor read (within CHORUS_KHZ, CHORUS_S): held when DeepCW read a near call there in the last NEAR_RIVAL_S (the runner's call, ours a mangle of
    it), and held after SILENT_AFTER_S when DeepCW decoded within SILENT_KHZ from SILENT_BEFORE_S before to
    SILENT_AFTER_S after but read nothing near it. Offline, 5 recorded hours (CQ WW, 9A): with itila3 in the seat
    junk 51 -> 20 for 5 real calls; today's itila2 chorus 14 -> 11 for 1 (hotairfred/SparkGap streaming audit)."""
    global _near_rival, _silent_listen
    _near_rival, _silent_listen = bool(near), bool(silent)
    if _near_rival:
        log.info("chorus_near_rival: a DeepCW read up to two characters off an itila2-alone call (or the whole of it) "
                 "in the last %.0f s is a rival", NEAR_RIVAL_S)
    if _silent_listen:
        log.info("chorus_silent_listen: an itila2-alone call waits %.0f s; held when DeepCW decoded within %.2f kHz "
                 "but read nothing near it", SILENT_AFTER_S, SILENT_KHZ)


def _select_rival_reads(on):
    """Config chorus_rival_reads (off by default): itila2's call is not held for a Morse-near word in DeepCW's text
    when DeepCW's own windows read itila2's call more often than that word, and at least RIVAL_READS times: DeepCW
    agrees but for a slip. CQ WW 20m (20 min): in all 41 such holds the fingerprint (tone, level, dit) put both
    readings on one transmitter, DeepCW read itila2's call 2-87 times to the rival's 1-2, and 8 real calls were never
    spotted (UW7X, B0E, SN2B, UO2L, NR4M, K4ZW, UA2FZ, R3MAI)."""
    global _rival_reads
    _rival_reads = bool(on)
    if _rival_reads:
        log.info("chorus_rival_reads: a DeepCW rival read less often than itila2's call (read %d+ times) is no rival",
                 RIVAL_READS)


def _select_deepcw(cfg):
    """Config cw_decoder "deepcw" (DeepCW decodes every bin, itila2's scanner finds them) or deepcw_compare
    (itila2 decodes, DeepCW's text is logged beside it as "DCW4 raw", file mode and the Python decode path: a
    diagnostic for itila2's misses). deepcw_weights: the weights blob, default dcw4/deepcw-v4-narrow.bin."""
    global _dcw4_mode, _dcw4_weights, _chorus, _callev_preset, _itila3_mode, _itila3_notch, _chorus3, _dcw_majority, _ledger
    _chorus3 = cfg.get('cw_decoder') == 'chorus3'
    if _chorus3 and cfg.get('chorus4') and _ledger is None:
        from freq_ledger import Ledger
        _ledger = Ledger()
        log.info("cw_decoder chorus4: chorus3 with a frequency ledger beside its rules (records and logs, decides nothing)")
    _itila3_mode = 1 if cfg.get('cw_decoder') in ('itila3', 'chorus3') else 0
    _dcw_majority = bool(_chorus3 and cfg.get('chorus_dcw_majority'))
    _itila3_notch = bool(cfg.get('spot_rule_notched_freqs'))   # off: its frequencies decode and spot, as itila2's
    _chorus = cfg.get('cw_decoder') in ('chorus', 'chorus3')
    cv = cfg.get('deepcw_callev', 'v2' if _chorus3 else None)   # chorus3 runs on DeepCW's word records
    _callev_preset = ('v2' if cv is True else cv) if (_chorus and cv) else None
    if _chorus3 and not _callev_preset:
        log.error("cw_decoder chorus3 needs deepcw_callev (DeepCW's word records); DeepCW is silent")
    if _callev_preset:
        _callev_load(_master_scp(cfg))
    global _rescore_on
    global _rescore_judge
    _rescore_judge = bool(_callev_preset and cfg.get('deepcw_rescore_judge'))
    _rescore_on = bool(_callev_preset and (cfg.get('deepcw_rescore_log') or _rescore_judge))
    if _rescore_judge:
        log.info("deepcw_rescore_judge: an itila2 call held for a DeepCW rival goes out, and a DeepCW+extractor call "
                 "skips the wide model's veto, when DeepCW's own frames favour it by %.0f or more", RESCORE_JUDGE_LLR)
    if _rescore_on:
        log.info("deepcw_rescore_log: each chorus dispute scored on DeepCW's own frame posteriors (RESCORE lines, "
                 "log only)")
    global _alone_beacons
    # deepcw_alone_beacon (off by default): a beacon at one of its homes is a DeepCW-alone call's second voice.
    # WF8Z-1 12-17: the wait held 40 beacons, 32 heard there by other skimmers, none spotted: an NCDXF beacon keys
    # its call once per 10 s slot, so itila2's rule never gets its reads (hotairfred/SparkGap#267)
    # RBN's beacon list, and the archives' typed beacons (beacon_homes) only for a call sent as a beacon (/B): the
    # archives also type ordinary calls (12-18 shadow: KB2SEO, N6SPP, N6RVI, VA3KAH went out as beacons, none confirmed)
    _alone_beacons = (_listed_beacons(cfg), _beacon_homes(cfg)) if (_callev_preset and cfg.get('deepcw_alone_beacon')) \
        else None
    if _alone_beacons is not None:
        log.info("deepcw_alone_beacon: an NCDXF beacon, a listed one at its kHz (%d listed), or a /B at a home RBN's "
                 "archives placed is a second voice", len(_alone_beacons[0]))
    global _dcw_stream
    _dcw_stream = bool(_callev_preset and (cfg.get('deepcw_stream') or _chorus3))
    if cfg.get('deepcw_stream') and not _dcw_stream:
        log.warning("deepcw_stream needs cw_decoder chorus and deepcw_callev (DeepCW's word records); off")
    elif _dcw_stream:
        log.info("deepcw_stream: DeepCW's words taken every %.0f s and logged as they close (DCW4 word); "
                 "the windowed chorus is unchanged", DCW_STREAM_S)
    _dcw4_mode = 1 if cfg.get('cw_decoder') == 'deepcw' else (2 if cfg.get('deepcw_compare') or (_chorus and not _chorus3)
                                                              else 0)   # chorus3: only its role "dcw" scanners decode DeepCW
    if _chorus3:
        log.info("cw_decoder chorus3: itila3 and streamed DeepCW on every band, each through spot_rule3, combined%s",
                 " (DeepCW agrees by majority)" if _dcw_majority else "")
    _dcw4_weights = cfg.get('deepcw_weights') or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                               'dcw4', 'deepcw-v4-narrow.bin')
    _wide_judge_start(cfg)


_wide_judge = None       # deepcw_wide_judge: wide_judge.WideJudge, the chorus's tie-breaker
_wide_callev = False     # deepcw_wide_judge_callev: the judge also takes DeepCW+extractor calls itila2 read otherwise
I2_RIVAL_READS = 2       # deepcw_wide_judge_callev: itila2's reads of another near call that make it a dispute
_wide_scanners = []      # (lo Hz, hi Hz, lib, handle) of each scanner keeping its DeepCW channels' history


def _wide_judge_start(cfg):
    """deepcw_wide_judge (chorus only, off by default): true, or the wide model's path. The model is fetched on first
    use (wide/VENDOR.md); the judge needs onnxruntime. Off, with a reason in the log, when either is missing."""
    global _wide_judge
    v = cfg.get('deepcw_wide_judge')
    if not (_chorus and v) or _wide_judge is not None:
        return
    try:
        import onnxruntime  # noqa: F401
    except ImportError:
        log.error("deepcw_wide_judge: onnxruntime is not installed (pip install onnxruntime); the judge is off")
        return
    import wide_judge
    path = v if isinstance(v, str) else wide_judge.fetch_model()
    if not path or not os.path.exists(path):
        log.error("deepcw_wide_judge: no wide model at %s; the judge is off", path)
        return
    try:
        _wide_judge = wide_judge.WideJudge(wide_judge.WideReader(path))
    except Exception as e:  # noqa: BLE001
        log.error("deepcw_wide_judge: the wide model did not load (%s); the judge is off", e)
        return
    log.info("deepcw_wide_judge: e04's wide model judges itila2-alone calls the chorus holds (%s)", path)
    global _wide_callev
    _wide_callev = cfg.get('deepcw_wide_judge_callev') is True
    if _wide_callev:
        log.info("deepcw_wide_judge_callev: and DeepCW+extractor calls where itila2 read a near call instead")


def _wide_clip(f_khz):
    """The last wide_judge.JUDGE_S of the DeepCW channel nearest f_khz (complex, 250 Hz), or None."""
    import ctypes as _ct
    import wide_judge
    f_hz = f_khz * 1000.0
    n = int(wide_judge.JUDGE_S * wide_judge.CHAN_RATE)
    for lo, hi, lib, h in _wide_scanners:
        if lo <= f_hz <= hi:
            buf = (_ct.c_float * (2 * n))()
            bin_hz = _ct.c_double(0.0)
            got = lib.itila_sc_dcw4_history(h, _ct.c_double(f_hz), _ct.c_double(60.0), buf, n, _ct.byref(bin_hz))
            if got > 0:
                a = np.frombuffer(buf, dtype=np.float32, count=2 * got)
                return a[0::2] + 1j * a[1::2]
    return None


def _skim_bandwidth_khz(cfg):
    """Width each band is advertised with (SETT, the RBN band list): skim_bandwidth_khz, else the
    receiver's span. A fixed 96 understated a 192 kHz receiver by half (7042-7138 for 7000-7180)."""
    bw = cfg.get('skim_bandwidth_khz')
    return float(bw) if bw else float(cfg.get('sample_rate', 48000)) / 1000.0

def _prior_calls(calls):
    """The calls that earn the known-call bonus, sorted. 1x1 calls (N3F, W6T) are left out: a pull
    toward them split longer calls (W6TI as W6T I). So is a call that starts a longer known call
    (AI5I beside AI5IN): it split the longer one (AI5I N)."""
    calls = sorted({c.strip().upper() for c in calls if len(c.strip()) >= 4})
    return [c for c, nxt in zip(calls, calls[1:] + ['']) if not nxt.startswith(c)]

def _rbn_known(config, keep=None):
    """The RBN known calls (rbn_known.py) for config: rbn_known_dir, rbn_known_days, and
    rbn_known_drop_busts (off by default): a call that reaches 10 skimmers only as a bust many skimmers
    share (K5MVSS beside K5MV in Sweepstakes) is not known, unless keep(call) (MASTER.SCP lists it)."""
    import rbn_known
    from pathlib import Path
    return rbn_known.refresh(Path(config.get('rbn_known_dir', 'rbn_known')), config.get('callsign', ''),
                             int(config.get('rbn_known_days', rbn_known.DAYS)),
                             drop_busts=bool(config.get('rbn_known_drop_busts', False)), keep=keep,
                             beacons=bool(config.get('spot_rule_beacons')))   # bcn_seen.csv only for spot_rule_beacons


def _scp_lookup(config):
    """keep() for _rbn_known from config master_scp (one call per line), or None when it cannot be read."""
    try:
        with open(_master_scp(config)) as f:
            scp = {l.strip().upper() for l in f if l.strip() and not l.startswith('#')}
    except OSError:
        return None
    return scp.__contains__


def _set_known_calls(config, rbn_calls=None):
    """Config itila_known_calls and itila_known_bonus (log units, 0 = off): itila2 favours calls heard
    on the air lately over callsign-shaped pieces of them. itila_known_calls is a file (one call per
    line), or 'rbn': the calls RBN heard lately, the list spot_validation_calls 'rbn' reads
    (rbn_known_dir, rbn_known_days). rbn_calls: that 'rbn' list already built (the list refresh builds it
    on its worker thread, so the run loop never fetches an archive day)."""
    bonus = float(config.get('itila_known_bonus', 0) or 0)
    path = config.get('itila_known_calls')
    if _itila3_mode or bonus <= 0 or not path:
        return 0
    import ctypes as _ct
    lib = _get_itila_lib()
    if not lib or not hasattr(lib, 'itila_set_known_calls'):
        log.warning("itila_known_calls: this decoder has no known-call prior")
        return 0
    lib.itila_set_known_calls.restype = _ct.c_int
    lib.itila_set_known_calls.argtypes = [_ct.c_char_p, _ct.c_int, _ct.c_double]
    try:
        if path == 'rbn':
            calls = (rbn_calls if rbn_calls is not None else
                     _rbn_known(config, _scp_lookup(config) if config.get('rbn_known_drop_busts') else None))
        else:
            with open(path) as f:
                calls = [l for l in f if not l.startswith('#')]
    except OSError as e:
        log.warning("itila_known_calls: cannot read %s (%s); known-call prior off", path, e)
        return 0
    calls = _prior_calls(calls)
    if not calls:
        log.warning("itila_known_calls: no calls from %s; known-call prior off", path)
        return 0
    buf = '\n'.join(calls).encode()
    n = lib.itila_set_known_calls(buf, len(buf), bonus)
    log.info("Known-call prior: %d calls from %s, bonus %.1f", n, path, bonus)
    return n

_itila_decode_threads = 1   # config itila_decode_threads: bins decoded in parallel (Python path)
_scanner_pool = True        # itila2 scanner DSP on the decode threads too; off on the live Python receiver path (cdub89/SparkGap#19 A5)

def _select_decode_threads(n):
    """Config key itila_decode_threads: decode ready ITILA bins on n threads.
    1 (default) is the serial loop.  itila_feed runs in C with the GIL released and
    every decoder handle owns its result buffer, so separate bins decode concurrently."""
    global _itila_decode_threads
    n = int(n)
    if n < 1:
        raise ValueError("itila_decode_threads must be >= 1, got %r" % n)
    _itila_decode_threads = n
    if n > 1:
        log.info("ITILA decode threads: %d", n)
    return n

_parallel_decode = False   # config itila2_parallel_decode: the C decode path decodes bins on the decode threads


def _select_parallel_decode(on):
    """Config key itila2_parallel_decode (default off): the itila2 scanner's C decode loop
    (itila_sc_decode_ready) decodes up to itila_decode_threads bins at once instead of one after another,
    so one busy band is not held to one core.  Needs itila_decode_threads > 1."""
    global _parallel_decode
    _parallel_decode = bool(on)
    if _parallel_decode:
        log.info("ITILA C decode: bins in parallel on the decode threads (itila2_parallel_decode)")
    return _parallel_decode


def _signoff_min(config):
    """spot_rule_qso_signoffs: gate 7's QSO sign-offs that tie a call, SIGNOFF_MIN unless set; false, null or 0 off.
    Sign-offs count only with word levels, so spot_rule_word_snr_db false or 0 turns them off too."""
    from spot_rule2 import SIGNOFF_MIN
    v = config.get('spot_rule_qso_signoffs', SIGNOFF_MIN)
    return int(v) if v else None


def _word_snr_db(config):
    """spot_rule_word_snr_db: gate 7's level margin in dB, APART_DB unless set; false, null or 0 turn it off."""
    from spot_rule2 import APART_DB
    v = config.get('spot_rule_word_snr_db', APART_DB)
    return float(v) if v else None


# ScDecodeResult (itila_scanner.c, itila2_scanner.c, RESULT_SIZE in hpsdr_fast.c): f_hz 0, snr 8, wpm 16,
# snr500 20, text 24..279, cost 280, n_words 288, word_snr 289..303 (one signed dB a word, -128 none)
RESULT_SIZE = 304
WORD_SNR_MAX = 15


def _result_words(buf, off):
    """The per-word SNRs (dB) of a scanner result at off, in its text's word order (None: a word too
    short to measure), or None when the scanner gave none."""
    n = buf[off + 288] if isinstance(buf[off + 288], int) else ord(buf[off + 288])
    if not 0 < n <= WORD_SNR_MAX:
        return None
    vals = [(b if isinstance(b, int) else ord(b)) for b in buf[off + 289:off + 289 + n]]
    return [None if v == 128 else (v - 256 if v > 127 else v) for v in vals]


def _it3_word(buf, off):
    """cw_decoder itila3: one Itila3Word record (itila3_scanner.c) at off: (f_hz, t0, t1, snr, bf, word_snr, wpm, word),
    t0 and t1 the word's audio start and end on its channel's clock."""
    import struct
    f_hz, t0, t1, snr, bf, wsnr, wpm = struct.unpack_from('<ddddffi', buf, off)
    word = bytes(buf[off + 44:off + 108]).split(b'\0')[0].decode('ascii', errors='replace')
    return f_hz, t0, t1, snr, bf, (wsnr if wsnr == wsnr else None), wpm, word


def _raw_wdb(words):
    """A raw line's per-word SNRs, " wdb=31,30,-,29", or "" when none."""
    return " wdb=" + ",".join("-" if w is None else "%.0f" % w for w in words) if words else ""


def _raw_snr(snr, rep):
    """The SNR fields of an ITILA raw line, after cost: snr= the copy's SNR as the spot rule ranks it
    (the scanner's), rep= the decoder's own reading the spot reports (itila2_snr_decoder), when there is
    one. Replays of the log then rank copies as the live node did (spot_rule2's gate 9)."""
    if snr is None or snr != snr:
        return ""
    return f" snr={snr:.1f}" + (f" rep={rep:.1f}" if rep is not None and rep == rep else "")


_snr_decoder = False   # config itila2_snr_decoder: spot SNR from the decoder's window (marks over spaces)

_file_c_decode = False   # config itila_file_c_decode: file mode decodes in the C loop, as multi-band HPSDR live does

def _select_file_c_decode(on):
    """Config key itila_file_c_decode (default off, file mode only): decode in the C loop (itila_sc_decode_ready) and
    route its results as the live multi-band HPSDR poll does (_route_c_results), so a replay predicts that path."""
    global _file_c_decode
    _file_c_decode = bool(on)
    if _file_c_decode:
        log.info("File mode: decoding in the C loop (itila_file_c_decode), as multi-band HPSDR live")

def _snr_decoder_on(cfg):
    """itila2_snr_decoder unless set: on with the itila2 decoder (WF8Z-1 since 10-29 read within +3 to -2 dB of
    other RBN skimmers, the scanner's SNR 5 to 12 dB high); itila has no key-down power to measure."""
    return cfg.get('itila2_snr_decoder', _itila2_family(cfg))

def _select_snr_decoder(on):
    """Config key itila2_snr_decoder (default on with itila2): spot SNR in 500 Hz as CW Skimmer measures it: the
    mean linear power over a decoded window's key-down samples (itila_feed_pow, itila_get_mark_power)
    less the noise in its path, over the band's noise density (itila_sc_drain_env_pow)."""
    global _snr_decoder
    _snr_decoder = bool(on)
    if _snr_decoder:
        log.info("Spot SNR: the decoder's window")
    return _snr_decoder

_afc = False   # config itila2_afc: each bin re-centres on the keyed tone

def _select_afc(on):
    """Config key itila2_afc (default off): the itila2 scanner re-centres each bin's two envelope paths
    on the keyed tone (itila_sc_set_afc), up to 50 Hz from the bin's frequency."""
    global _afc
    _afc = bool(on)          # an itila3 scanner never takes it (_get_itila_scanner); its callers pass off for itila3
    if _afc:
        log.info("ITILA scanner: bins follow the keyed tone (itila2_afc)")
    return _afc

_fold_mask = False   # config itila2_fold_mask: the per-bin filters in the FFT mask, 2 kHz straight out

def _select_fold_mask(on):
    """Config key itila2_fold_mask (default off): the scanner folds stage 2 and the Hann / wide
    filters into each bin's FFT mask and inverse-FFTs each path straight to 2 kHz (itila_sc_set_fold),
    instead of a 12 kHz inverse FFT and the time-domain filters (about 30% less CPU at 192 kHz)."""
    global _fold_mask
    _fold_mask = bool(on)
    if _fold_mask:
        log.info("ITILA scanner: filters folded into the FFT mask (itila2_fold_mask)")
    return _fold_mask

_tone_lock_hz = 0.0   # config itila2_tone_lock_hz: blank a caller's short over off the bin's lock; 0 off

def _tone_lock_gate(hz):
    """itila2_tone_lock_hz as a gate in hertz: 0 (off) for absent, zero, negative or not a number."""
    try:
        g = float(hz or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return g if 0.0 < g < float("inf") else 0.0

def _select_tone_lock(hz):
    """Config key itila2_tone_lock_hz (default 0, off): each itila2 bin locks on the tone that keys
    most of its time (the runner) and blanks a short over sent more than this many hertz from it
    (a caller answering off zero beat), so the caller's call is not read as a copy at the runner's
    frequency (itila_sc_set_tone_lock).  Two stations taking turns, and overs longer than 6 s, are
    left alone.  8 is the tested value."""
    global _tone_lock_hz
    _tone_lock_hz = _tone_lock_gate(hz)  # an itila3 scanner never takes it; its callers pass 0 for itila3
    if hz not in (None, 0, 0.0, False) and _tone_lock_hz == 0.0:
        log.warning("itila2_tone_lock_hz: %r is not a gate in hertz; off", hz)
    if _tone_lock_hz > 0.0:
        log.info("ITILA scanner: tone lock, overs more than %.1f Hz off the lock blanked (itila2_tone_lock_hz)",
                 _tone_lock_hz)
    return _tone_lock_hz

_bins_paused = False   # Pause in SparkGap Web: no new bins on any band while the operator transmits


def _pause_scanner(sc, on):
    """New bins paused (on) or resumed on one band's scanner; False when its library has no pause."""
    import ctypes as _ct
    lib = sc._lib
    if not hasattr(lib, 'itila_sc_set_pause'):
        return False
    lib.itila_sc_set_pause.restype = _ct.c_int
    lib.itila_sc_set_pause.argtypes = [_ct.c_void_p, _ct.c_int]
    lib.itila_sc_set_pause(sc._h, 1 if on else 0)
    return True

_bin_liveness = False   # config itila2_bin_liveness: a window that copies a known runner keeps its bin


_liveness_listed = None   # the seat's spot_validation_calls list (rbn, rbn+skcc): known calls for liveness too
_liveness_runner_signs = False   # spot_rule_runner_signs: a split runner's sign keeps its bin too (cdub89/SparkGap#37)


def _select_bin_liveness(on, listed=None, runner_signs=False):
    """Config key itila2_bin_liveness (default off): mark the scanner bin live (itila_sc_mark_evidence)
    when a decoded window has an SCP call next to CQ/TEST or right after DE.  The scanner evicts any bin with no evidence
    for 300 s, and on the spot-rule paths nothing else marks it, so without this every bin, a steady
    runner's too, is evicted and respawned every 5 minutes (its audio until the respawn is lost and its
    decoders start over).  A bare decode is not evidence: noise windows score low costs too (4df58f5)."""
    global _bin_liveness, _liveness_listed, _liveness_runner_signs
    _bin_liveness = bool(on)
    _liveness_listed = listed if _bin_liveness else None
    _liveness_runner_signs = _bin_liveness and bool(runner_signs)
    if _bin_liveness:
        log.info("ITILA bins: a known CQ call or a known call after DE keeps its bin (itila2_bin_liveness)%s%s",
                 " (MASTER.SCP, add_calls and the spot_validation_calls list)" if listed else "",
                 "; so does a split runner's sign (KH8A UP, TU UP)" if _liveness_runner_signs else "")
    return _bin_liveness


def _liveness_list(config, tracker):
    """The seat's spot_validation_calls list for bin liveness, when liveness is on and a list is set."""
    if not config.get('itila2_bin_liveness') or not config.get('spot_validation_calls'):
        return None
    return _validation_list(config, tracker, config.get('spot_validation_calls'))


def _copies_known_runner(raw, valid_calls):
    """True when `raw` has a call next to CQ/TEST that is known: in valid_calls (MASTER.SCP + add_calls),
    by itself or by its base call (W1AW/8 as W1AW), or on the seat's spot_validation_calls list.
    With spot_rule_runner_signs, also a split runner's sign (KH8A UP, TU UP), which never sends CQ.
    Also a known call right after DE: an over between two operators (KQ4MHE DE SM5COP)."""
    if _liveness_runner_signs:
        from spot_rule import has_runner_sign
        if has_runner_sign(raw):
            return True
    if not valid_calls and not _liveness_listed:
        return False

    def known(call):
        if valid_calls and (call in valid_calls or max(call.split('/'), key=len) in valid_calls):
            return True
        return bool(_liveness_listed and _liveness_listed(call))

    call = _itila_extract_cq_call(raw, valid_calls)
    if call and known(call):
        return True
    from spot_rule import CALL_RE, tokens
    toks = tokens(raw)
    return any(a == 'DE' and CALL_RE.match(b) and known(b) for a, b in zip(toks, toks[1:]))


_SPOT_RULES = ('off', 'repeat')
_spot_rule_on = False
_window_seq = itertools.count(1)   # window keys for spot_rule; never reused, unlike id(bin state)
_bin_seq = itertools.count(1)      # bin ids for the Gated Rule: never reused, unlike id(bin state)
_PASS_END = object()               # the Gated Rule: ends one collect pass of every band (tracker.flush_pass)


_gates_on = False   # set when the Gated Rule is built
_DUMP_WINDOWS = bool(os.environ.get('ITILA2_DUMP_WINDOWS'))   # bin and window lines, for log replays


def _new_bin_seq(f_hz):
    n = next(_bin_seq)
    if _DUMP_WINDOWS:
        log.info("ITILA bin %d open %.1f kHz", n, f_hz / 1000.0)
    return n

def _select_spot_rule(name):
    """Config key spot_rule: "repeat" sends whole ITILA decode windows to the Gated Rule
    (spot_rule2.GateSpotRule) instead of the Path 1/Path 2 extraction (cdub89/SparkGap#8 SP2)."""
    global _spot_rule_on
    if name not in _SPOT_RULES:
        raise ValueError("spot_rule must be one of %s, got %r" % (list(_SPOT_RULES), name))
    _spot_rule_on = name == 'repeat'
    if not _spot_rule_on:
        log.info("Spot rule: %s", name)
    return _spot_rule_on

def _spot_rule_name(config):
    """spot_rule from the config. Not set: "repeat" with cw_decoder itila2 (measured as one
    chain), "off" with itila."""
    return config.get('spot_rule') or ('repeat' if _itila2_family(config) else 'off')

def _known_set(config, calls, keep):
    """The known calls of spot_validation_calls 'rbn' or 'rbn+skcc' (RBN's last days, plus the SKCC roster)."""
    from pathlib import Path
    known = set(_rbn_known(config, keep))
    if calls == 'rbn+skcc':
        import skcc_roster
        known |= skcc_roster.refresh(Path(config.get('rbn_known_dir', 'rbn_known')))
    return known


LISTS_REFRESH_MIN = 90   # the daily list refresh from 01:30Z, once RBN's archive for the day before is out


def _lists_refresh_day(now, last_day):
    """The UTC day (YYYY-MM-DD) whose list refresh is due at now (epoch s), else None: once a day, from 01:30Z."""
    t = time.gmtime(now)
    day = time.strftime('%Y-%m-%d', t)
    return day if day != last_day and t.tm_hour * 60 + t.tm_min >= LISTS_REFRESH_MIN else None


def _fetch_lists(config, add_path, known_names):
    """The slow half of a list refresh, on a worker thread: MASTER.SCP and patt3ch.lst downloaded when RBN has
    newer ones (at most once a day each), the RBN known calls brought up to the day before. Reads files and
    the network only; _apply_lists changes the running station. RBN's beacon list is not reloaded: the rule
    and the feeder read it once a run so they always agree on a beacon."""
    path = _master_scp(config)
    if not os.path.exists(path):                 # a file being replaced by hand: keep the lists in use
        raise OSError("%s is not there" % path)
    calls, blacklist, add_calls = load_callsign_db(path, add_path, config.get('blacklist', 'blacklist.txt'))
    if not calls - add_calls:
        raise OSError("%s holds no calls" % path)
    got = {'scp': (calls, blacklist, add_calls), 'patt3ch': _fetch_rbn_files(config),
           'known': {name: _known_set(config, name, calls.__contains__) for name in known_names}}
    if config.get('itila_known_calls') == 'rbn' and float(config.get('itila_known_bonus', 0) or 0) > 0:
        got['prior'] = _rbn_known(config, calls.__contains__ if config.get('rbn_known_drop_busts') else None)
    return got


def _apply_lists(tracker, got):
    """Swap a refresh's lists into the running station, in place: the spot rules, the local port's rule and the
    bin liveness hold these same sets. Returns the log line."""
    calls, blacklist, add_calls = got['scp']
    if len(calls) < len(tracker.valid_calls) // 2:     # a truncated or wrong file: keep the lists in use
        return "Lists not refreshed: MASTER.SCP has %d calls, %d in use" % (len(calls), len(tracker.valid_calls))
    added, removed = len(calls - tracker.valid_calls), len(tracker.valid_calls - calls)
    tracker.valid_calls.clear()
    tracker.valid_calls.update(calls)
    tracker.blacklist.clear()
    tracker.blacklist.update(blacklist)
    tracker.add_calls = add_calls
    tracker._scp_by_len.clear()
    for call in calls:
        tracker._scp_by_len[len(call)].append(call)
    tracker._patt3ch_by_len_active.clear()
    tracker._patt3ch_by_len_rare.clear()
    tracker._load_patt3ch(got['patt3ch'])
    parts = ["MASTER.SCP %d calls (+%d -%d)" % (len(calls), added, removed)]
    for name, new in got['known'].items():
        known = tracker.__dict__.get('_known_sets', {}).get(name)
        if known is not None:
            parts.append("%s known calls %d (+%d -%d)" % (name, len(new), len(new - known), len(known - new)))
            known.clear()
            known.update(new)
    return "Lists refreshed: " + ", ".join(parts)


def _validation_list(config, tracker, calls):
    """The call list of spot_validation_calls as a predicate, else None. Built once per list
    and kept on the tracker, so the RBN port and the local port share one download."""
    if not calls:
        return None
    cache = tracker.__dict__.setdefault('_validation_lists', {})
    if calls in cache:
        return cache[calls]
    if calls == 'scp':
        listed = lambda c: c in tracker.valid_calls or max(c.split('/'), key=len) in tracker.valid_calls
    elif calls in ('rbn', 'rbn+skcc'):
        import rbn_known
        known = _known_set(config, calls, lambda c: c in tracker.valid_calls)
        # the daily list refresh (_apply_lists) updates this set in place: the rule, the local port and the
        # bin liveness all hold this one set
        tracker.__dict__.setdefault('_known_sets', {})[calls] = known
        listed = lambda c: rbn_known.base_call(c) in known
    else:
        raise ValueError("spot_validation_calls must be scp, rbn or rbn+skcc, got %r" % calls)
    cache[calls] = listed
    return listed

def _spot_memory_rules(tracker):
    """(name, rule) of the spot rule whose re-spot table spot_rule_memory keeps."""
    r = getattr(tracker, 'spot_rule', None)
    return [('rbn', r)] if r is not None and hasattr(r, 'last_spots') else []


def _save_spot_memory(path, tracker):
    """spot_rule_memory: write each spot rule's re-spot table (atomic)."""
    if not path:
        return
    try:
        data = {n: r.last_spots() for n, r in _spot_memory_rules(tracker)}
        with open(path + '.new', 'w') as f:
            json.dump(data, f)
        os.replace(path + '.new', path)
    except OSError as e:
        log.warning("spot_rule_memory %s not written: %s", path, e)


def _load_spot_memory(path, tracker, now):
    """spot_rule_memory: restore the re-spot tables a previous run saved (entries under 10 min)."""
    if not path or not os.path.exists(path):
        return 0
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        log.warning("spot_rule_memory %s not read: %s", path, e)
        return 0
    kept = sum(r.restore_last_spots(data.get(n, []), now) for n, r in _spot_memory_rules(tracker))
    log.info("spot_rule_memory: %d recent spots restored from %s", kept, path)
    return kept


# keys no longer read: the repeat rule's, removed with it (hotairfred/SparkGap#234), and older ones
REMOVED_KEYS = ('spot_rule_gates', 'local_spot_rule', 'spot_rule_doubled_calls', 'spot_rule_split_up',
                'spot_rule_contest_words', 'spot_rule_cq_repeats', 'spot_rule_fragments', 'spot_rule_lock_idle_s',
                'spot_rule_la1d', 'spot_rule_gluek', 'spot_rule_norival', 'spot_rule_owner_cell',
                'spot_rule_owned_two_windows', 'spot_rule_garbled_runner', 'spot_rule_stray_known',
                'spot_rule_clean_cq', 'spot_rule_lead_dits', 'spot_rule_split_runs', 'spot_rule_runner_signs',
                'spot_rule_window_join', 'spot_rule_owner_listed', 'spot_rule_takeover_idle_s',
                'spot_validation_threshold')

def _note_retired_keys(config):
    """One line naming the keys a config still sets that are no longer read."""
    old = [k for k in REMOVED_KEYS if k in config]
    if old:
        log.warning("not read (the repeat rule and its keys are gone): %s", ", ".join(old))

def _master_scp(config):
    """The MASTER.SCP the tracker reads: RBN's master.scp in rbn_known_dir, fetched at most once a
    day (rbn_files.py, cdub89/SparkGap#58 SC1), else the copy in the checkout. A config naming
    another file in master_scp keeps it."""
    name = config.get('master_scp', 'MASTER.SCP')
    if name != 'MASTER.SCP':
        return name
    import rbn_files
    from pathlib import Path
    got = rbn_files.refresh_master_scp(Path(config.get('rbn_known_dir', 'rbn_known')))
    return str(got) if got else name

def _fetch_rbn_files(config):
    """RBN's patt3ch.lst and, with the Gated Rule or spot_rule_beacons, its beacon list (bcn.csv)
    into rbn_known_dir, at most once a day (rbn_files.py). Returns the patt3ch.lst the tracker
    reads: the download, else the copy in the checkout."""
    import rbn_files
    from pathlib import Path
    cache = Path(config.get('rbn_known_dir', 'rbn_known'))
    if _spot_rule_name(config) == 'repeat' or config.get('spot_rule_beacons'):
        rbn_files.refresh_beacons(cache)
    got = rbn_files.refresh_patt3ch(cache)
    return str(got) if got else 'patt3ch.lst'


def _make_spot_rule(config, tracker):
    """The Gated Rule SparkGap runs with spot_rule "repeat": spot_rule2.GateSpotRule, the call
    requirements in order."""
    global _gates_on
    _gates_on = True    # C-worker bins close when idle (see _ItilaScanner.collect)
    from spot_rule2 import LEVEL_READS, READS, STRONGER_DB, UNLISTED_READS, GateSpotRule, read_bad_calls, read_notched, rule_file
    # spot_rule_bad_calls, spot_rule_notched_freqs (off by default): BadCalls.txt and
    # NotchedFreqs.txt beside the config file, as the Aggregator's (Node Profile); NotchedFreqs.txt
    # falls back to the checkout's (the FT8 sub-bands)
    here = os.path.dirname(_config_path or '.')
    bad = []
    notched = []
    for key, name in (('spot_rule_bad_calls', 'BadCalls.txt'), ('spot_rule_notched_freqs', 'NotchedFreqs.txt')):
        path = str(rule_file(here, name, os.path.dirname(os.path.abspath(__file__))))
        if not config.get(key):
            continue
        if not os.path.exists(path):
            log.warning("%s is on but %s is missing", key, path)
        elif key == 'spot_rule_bad_calls':
            bad += read_bad_calls(path)
        else:
            notched = read_notched(path)
    # spot_rule_scp, the MASTER.SCP filter (cdub89/SparkGap#58): a call in neither MASTER.SCP nor
    # the known call list fails gate 2
    scp = None
    if config.get('spot_rule_scp'):
        valid = tracker.valid_calls
        if valid:
            scp = lambda c: c in valid or max(c.split('/'), key=len) in valid
        else:
            log.warning("spot_rule_scp is on but MASTER.SCP holds no calls: the MASTER.SCP filter is off")
    log.info("spot rule gates: %d bad calls, %d notched ranges%s", len(bad), len(notched),
             ", MASTER.SCP filter on" if scp else "")
    calls = config.get('spot_validation_calls')
    listed = _validation_list(config, tracker, calls)
    # spot_validation: the call validation level steps gate 3's reads; off or unset is normal
    level = config.get('spot_validation')
    off = level in (None, False, 'off', '')
    level = 'normal' if off else level
    if level not in LEVEL_READS:
        raise ValueError("spot_validation %r: not one of %s" % (level, ', '.join(LEVEL_READS)))
    log.info("call validation level %s: gate 3 reads %s%s",
             "off (the gate rule applies normal)" if off else level,
             "/".join(str(READS[k] + LEVEL_READS[level]) for k in ('active', 'rare', None)),
             ", +%d read when not on the known call list" % UNLISTED_READS if listed else "")
    # spot_rule_strongest_db: gate 9's margin, 6 dB unless the config sets one; null or 0 turns gate 9 off
    stronger = config.get('spot_rule_strongest_db', STRONGER_DB)
    # spot_rule_test_glue (off by default): CALL+TEST, a fast runner's "K4ZW TEST" with the gap lost, reads as CALL TEST
    import spot_rule as _sr
    _sr.TEST_GLUE = config.get('spot_rule_test_glue') is True
    if _sr.TEST_GLUE:
        log.info("spot_rule_test_glue: a call with TEST glued after it (K4ZWTEST) reads as CALL TEST")
    rule_cls = GateSpotRule
    if config.get('cw_decoder') in ('itila3', 'chorus3'):     # streaming decoders: decodes, not windows (cdub89/SparkGap#86)
        from spot_rule3 import StreamSpotRule as rule_cls
    rule = rule_cls(
        tracker._matches_patt3ch,
        listed=listed,
        level=level,
        banned=bad,
        notched=notched,
        scp=scp,
        beacons=_listed_beacons(config),
        beacon_homes=_beacon_homes(config),   # gate 12: a /B far from its home (RBN's list and archives) is held
        qualifiers=config.get('spot_rule_qualifiers', ()),
        stronger_db=float(stronger) if stronger else None,
        # spot_rule_fuzzy_rival (on unless false): where TEST is sent, gate 4 counts a rival's reads one character off it
        fuzzy_rival=config.get('spot_rule_fuzzy_rival') is not False,
        # spot_rule_word_snr_db (6 unless set; false, null or 0 off): gate 7 drops a CQ/TEST tie when the
        # keyword and the call, by their own words' SNR, are further apart than this
        apart_db=_word_snr_db(config),
        # spot_rule_busted_copy (on unless false): gate 4 holds a busted copy of a call read more nearby
        busted_copy=config.get('spot_rule_busted_copy') is not False,
        # spot_rule_freq_owner (on unless false): gate 13 holds a call where another call runs the frequency
        freq_owner=config.get('spot_rule_freq_owner') is not False,
        run_owner=config.get('spot_rule_run_owner') is True,     # gate 13 on 2 runner reads by either decoder
        # spot_rule_morse_near (on unless false): gate 4 holds a call one Morse error (S/I/H/5, B/6, A T/W, TI/D) from
        # a call read in more windows on the same frequency in the last 10 minutes: the reading read less is its bust
        morse_near=config.get('spot_rule_morse_near') is not False,
        # spot_rule_clip_windows (on unless false): gate 4 holds a cut-off call (W8R) read only in windows that read it whole (W8RNB)
        clip_windows=config.get('spot_rule_clip_windows') is not False,
        # spot_rule_clip_known (on unless false): gate 4 holds a call read split by a gap (N2V GA) from a known call (N2VGA)
        clip_known=config.get('spot_rule_clip_known') is not False,
        # spot_rule_clip_busts (on unless false, needs the rbn call list): gate 4 holds a clip of a call RBN knows much better
        clip_strength=_clip_strength(config, calls, tracker),
        clip_keep=_clip_keep(config, tracker),
        # spot_rule_qso_signoffs (2 unless set; false, null or 0 off): gate 7 ties a call that signs this
        # many QSOs in its buffer (5NN 14 TU CALL) as a runner, with no CQ or TEST read
        signoff_min=_signoff_min(config),
        # spot_rule_scp_known (off by default): a MASTER.SCP call read with CQ/TEST in 2 windows needs no extra read for
        # being off the known call list (contest calls: M6T, M0X)
        scp_known=((lambda c, v=tracker.valid_calls: c in v) if config.get('spot_rule_scp_known') and tracker.valid_calls else None),
        all_spots=_telnet_all_spots(config))
    if getattr(rule, 'streaming', False):
        rule.late_s = _late_s(config)
    if config.get('spot_rule_pad_busts') is True:
        keep = _scp_lookup(config)
        if keep is None:
            log.warning("spot_rule_pad_busts needs MASTER.SCP (master_scp) and cannot read it: off")
        else:
            rule.pad_busts, rule.pad_keep = True, keep
            log.info("spot_rule_pad_busts: a call with a letter too many (AA5ADK of AA5AD, W1AWX of W1AW), the shorter "
                     "call read here and RBN knowing it, is held unless MASTER.SCP lists it")
    if config.get('spot_rule_clip_join') is True:
        rule.clip_join = True
        log.info("spot_rule_clip_join: a call read beside the rest of a better-known call (N8C, then T) is held; "
                 "the clip check reads both chorus decoders' copies")
    return rule


def _late_s(config):
    """spot_rule3_late_s (off by default): seconds; a streaming decoder's word that reaches the spot rule this far
    behind its bin's newest word is left out of it (itila3 can hand a bin's old words over minutes late, in one
    batch with new ones: an old CQ then spotted as new, while someone else is on the frequency)."""
    v = config.get('spot_rule3_late_s')
    if v in (None, False, 0):
        return None
    v = float(v)
    log.info("spot_rule3_late_s: a decoder word more than %.0f s behind its bin's newest word is not judged", v)
    return v


def _clip_keep(config, tracker):
    """Gate 4's clip checks: the calls that are stations of their own, never a clip of a longer call. The known call
    list (MASTER.SCP + the calls RBN heard lately) unless spot_rule_clip_keep_scp (off by default): MASTER.SCP alone,
    since the calls RBN heard lately include the clips many skimmers share (K0S of K0SF, WA4A of WA4AMT: on that list,
    so never held, WF8Z-1 12-26 to 01-01)."""
    if config.get('spot_rule_clip_keep_scp') is True:
        keep = _scp_lookup(config)
        if keep is not None:
            log.info("spot_rule_clip_keep_scp: a clip is a station of its own only when MASTER.SCP lists it")
            return keep
        log.warning("spot_rule_clip_keep_scp needs MASTER.SCP (master_scp) and cannot read it: the known call list keeps clips")
    return lambda c, v=tracker.valid_calls: c in v


def _clip_strength(config, calls, tracker):
    """spot_rule_clip_busts (on unless false, with the rbn / rbn+skcc call list it reads): each call's RBN
    skimmers on its best recent day (rbn_known cache), for spot_rule.clip_of; None when off or without it."""
    if config.get('spot_rule_clip_busts') is False:
        return None
    if calls not in ('rbn', 'rbn+skcc'):
        if config.get('spot_rule_clip_busts'):
            log.warning("spot_rule_clip_busts: needs spot_validation_calls rbn or rbn+skcc (the RBN skimmer counts); off")
        return None
    cache = tracker.__dict__.setdefault('_validation_lists', {})
    if 'clip_strength' not in cache:
        from pathlib import Path

        import rbn_known
        counts = rbn_known.skimmer_counts(Path(config.get('rbn_known_dir', 'rbn_known')), config.get('callsign', ''),
                                          int(config.get('rbn_known_days', rbn_known.DAYS)))
        log.info("spot_rule_clip_busts: a call cut off at an end or start of a call RBN knows better, decoded "
                 "within 0.3 kHz in 10 min, does not spot (%d calls counted)", len(counts))
        cache['clip_strength'] = counts.__getitem__
    return cache['clip_strength']

_itila_lib_dcw = None    # a role "dcw" scanner's decoder library (itila2's), whatever the process's cw_decoder


def _get_itila_lib(role=None):
    """The itila decoder library a scanner's bins decode with: the process's (cw_decoder), None under itila3, which
    decodes inside its own scanner. role "dcw" (itila2's scanner with DeepCW): itila2's library, in its own cache."""
    global _itila_lib, _itila_lib_dcw
    if role == 'dcw':
        if _itila_lib_dcw is None:
            _itila_lib_dcw = _load_itila_lib(_ITILA_LIBS['itila2'])
        return _itila_lib_dcw if _itila_lib_dcw else None
    if _itila3_mode:
        return None
    if _itila_lib is None:
        _itila_lib = _load_itila_lib(_itila_lib_path)
    return _itila_lib if _itila_lib else None


def _load_itila_lib(path):
    """One itila decoder library opened with its functions typed; False when it is not there."""
    import ctypes as _ct
    if True:
        try:
            _itila_lib = _ct.CDLL(path)
            _itila_lib.itila_create.restype = _ct.c_void_p
            _itila_lib.itila_create.argtypes = [_ct.c_int, _ct.c_double]
            _itila_lib.itila_feed.restype  = _ct.c_char_p
            _itila_lib.itila_feed.argtypes = [_ct.c_void_p,
                                               _ct.POINTER(_ct.c_double),
                                               _ct.c_int,
                                               _ct.c_double, _ct.c_double]
            _itila_lib.itila_free.restype  = None
            _itila_lib.itila_free.argtypes = [_ct.c_void_p]
            _itila_lib.itila_get_wpm.restype  = _ct.c_double
            _itila_lib.itila_get_wpm.argtypes = [_ct.c_void_p]
            # Timing-cost confidence (ggmorse-inspired, added 2026-05-14).
            _itila_lib.itila_get_last_cost.restype  = _ct.c_double
            _itila_lib.itila_get_last_cost.argtypes = [_ct.c_void_p]
            if hasattr(_itila_lib, 'itila_feed_pow'):     # itila2 only (itila2_snr_decoder)
                _itila_lib.itila_feed_pow.restype  = _ct.c_char_p
                _itila_lib.itila_feed_pow.argtypes = [_ct.c_void_p, _ct.POINTER(_ct.c_double),
                                                      _ct.POINTER(_ct.c_double), _ct.c_int,
                                                      _ct.c_double, _ct.c_double]
                _itila_lib.itila_get_mark_power.restype  = _ct.c_double
                _itila_lib.itila_get_mark_power.argtypes = [_ct.c_void_p]
            log.info("Loaded %s", path)
        except OSError:
            log.warning("%s not found, ITILA decoder unavailable", path)
            _itila_lib = False  # sentinel: tried and failed
    return _itila_lib


_rtty_lib = None

def _get_rtty_lib():
    global _rtty_lib
    if _rtty_lib is None:
        import ctypes as _ct
        try:
            _rtty_lib = _ct.CDLL('./librtty.so')
            _rtty_lib.rtty_create.restype = _ct.c_void_p
            _rtty_lib.rtty_create.argtypes = [_ct.c_int, _ct.c_double]
            _rtty_lib.rtty_feed.restype  = _ct.c_char_p
            _rtty_lib.rtty_feed.argtypes = [_ct.c_void_p,
                                             _ct.POINTER(_ct.c_double),
                                             _ct.c_int,
                                             _ct.POINTER(_ct.c_double)]
            _rtty_lib.rtty_free.restype  = None
            _rtty_lib.rtty_free.argtypes = [_ct.c_void_p]
            try:                                   # older librtty.so has no FSK count
                _rtty_lib.rtty_fsk_seconds.restype  = _ct.c_int
                _rtty_lib.rtty_fsk_seconds.argtypes = [_ct.c_void_p]
            except AttributeError:
                pass
            try:                                   # rtty_decoder "frtty": the frame-model decoder (frtty.c)
                _rtty_lib.frtty_decode.restype  = _ct.c_int
                _rtty_lib.frtty_decode.argtypes = [_ct.POINTER(_ct.c_double), _ct.c_int, _ct.c_int,
                                                      _ct.c_double, _ct.c_char_p, _ct.c_int]
                _rtty_lib.frtty_decode_fsk.restype  = _ct.c_int
                _rtty_lib.frtty_decode_fsk.argtypes = [_ct.POINTER(_ct.c_double), _ct.c_int, _ct.c_int,
                                                          _ct.c_double, _ct.c_char_p, _ct.c_int,
                                                          _ct.POINTER(_ct.c_int)]
            except AttributeError:
                pass
            log.info("Loaded librtty.so")
        except OSError:
            log.warning("librtty.so not found — RTTY decoder unavailable")
            _rtty_lib = False
    return _rtty_lib if _rtty_lib else None


def _rtty_calls_match(a, b):
    """Two RTTY-decoded callsigns are likely the same station if either
    is a substring of the other (catches truncations like KD7N ⊂ KD7ND
    and prefix garbage like K0MK ⊂ ITK0MK), OR they differ by at most
    one edit (catches single-bit-error substitutions like KD7ND ↔ KD7NB).
    Used by RTTY confirmation to collapse decoder bit-error variants."""
    if a == b:
        return True
    if a in b or b in a:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    if len(a) == len(b):
        return sum(1 for x, y in zip(a, b) if x != y) <= 1
    # len(b) == len(a) + 1: try removing each char from b
    for i in range(len(b)):
        if a == b[:i] + b[i+1:]:
            return True
    return False


# RTTY spots give the mark tone's frequency, as RBN's RTTY skimmers do: the upper of the two
# tones, 85 Hz above the centre for the standard 170 Hz shift. Candidates are found and tuned
# by their centre; only the reported frequency moves. (JARTS 10-17/18: our centre frequencies
# read a median 90 Hz below the RBN skimmers' on 2377 matched spots.)
RTTY_MARK_HZ = 85.0

# RTTY contest sub-bands per band, as offset (Hz) from band center.
# Centers in our config are 3590/7090/14090/21090/28090 kHz.
RTTY_RANGES = {
    3590:  (-10000,  +10000),  # 80m: 3580-3600
    7090:  (-55000,  -35000),  # 40m: 7035-7055 (RTTY contest portion)
    14090: (-10000,  +10000),  # 20m: 14080-14100
    21090: (-10000,  +10000),  # 15m: 21080-21100
    28090: (-10000,  +10000),  # 10m: 28080-28100
}


# RTTY ranges for rtty_spot_rule "repeat", offset (Hz) from band center: where RBN's RTTY
# skimmers spotted a weekend RTTY contest (10-10 22-00Z, 5th to 99th percentile, plus margin).
# 40m ran 7046 to 7074 kHz, above the 7035-7055 of RTTY_RANGES.
# rtty_excludes_cw: CW bins are kept off an RTTY signal (both tones and sidebands, centre +-
# RTTY_EXCL_HALF_HZ) for RTTY_EXCL_HOLD_S after a minute scan finds it alternating for at
# least RTTY_EXCL_MIN_FSK_S seconds and its text reads as RTTY (_rtty_text_evidence). Scans run once a
# minute, so the hold covers two misses.
RTTY_EXCL_HALF_HZ = 150.0
RTTY_EXCL_HOLD_S = 150.0
RTTY_EXCL_MIN_FSK_S = 3
RTTY_SPOT_BAUD = 45     # RTTY spots go out as "RTTY 26 dB 45 BPS CQ", as RTTY Skimmer Server sends them

RTTY_RANGES_KHZ = {
    # Where RTTY is looked for, absolute kHz, so any receiver centre works (band names centre
    # by the sample rate since #63). Widened 2026-10-17: on the PA recording (10-10 22:00-22:30Z)
    # RBN's RTTY skimmers spotted 165 calls within our 40m and 20m spans; the narrow ranges
    # caught 32 and the cap of 40 candidates cut 11 of 58 scans. These ranges and a cap of 100
    # caught 36, CPU unchanged.
    '80m': (3575.0, 3605.0),
    '40m': (7025.0, 7125.0),
    '20m': (14060.0, 14150.0),
    '15m': (21060.0, 21150.0),
    '10m': (28060.0, 28150.0),
}
RTTY_MAX_CANDIDATES = 100      # per band per minute (config rtty_max_candidates)
# rtty_contest: what one RTTY contest's runners send, from its published rules. words: the contest's
# name as runners put it in their CQ (CQ MAKRO AC2FA AC2FA, or MAKRO AE1P AE1P when the CQ is lost)
# opens a CQ group; exchange "grid": a call followed by a grid square is being sent the exchange, so a
# caller (CQ MAKRO NK2Y NK2Y CQ AA4DD AA4DD FN31). Measured on the 10-10 Makrothen recording against
# RTTY Skimmer Server on the same replay: 92 -> 93 real stations, none unconfirmed. WAE DX RTTY (DARC
# rules: RST and a serial, plus QTC traffic): its words open a group (WAE DL1ABC DL1ABC with the CQ
# lost); the serial exchange (599 012) needs no setting, the general rule already reads it as a caller's,
# and QTC lines (1310 DL1ABC 034) open no group. Not yet measured on a WAE recording.
RTTY_CONTESTS = {
    'makrothen': {'words': ('MAK', 'MAKRO', 'MAKROTHEN', 'MKR'), 'exchange': 'grid'},
    'wae': {'words': ('WAE', 'WAEDC'), 'exchange': None},
}
# FT8 and JS8 dials (kHz): each dial and 3 kHz above it is no RTTY, so no candidate there.
# FT4 dials are not excluded: RTTY contest stations sit in them (7047.5, 14080), and on the PA
# and JARTS recordings excluding them lost 2 confirmed calls each and removed no junk.
DIGITAL_DIALS_KHZ = (3573.0, 7074.0, 7078.0, 14074.0, 14078.0, 21074.0, 21078.0, 28074.0, 28078.0)


def _rtty_range(cfg, band_center_khz):
    """(lo, hi) Hz from the band centre where RTTY is looked for, or None. Config
    rtty_ranges_repeat overrides by band name ({"40m": [7025, 7125]}, kHz) or, as before, by
    the receiver centre ({"7090": [-65000, 35000]}, Hz from the centre); else RTTY_RANGES_KHZ
    for the band the receiver span covers."""
    over = cfg.get('rtty_ranges_repeat') or {}
    key = str(int(band_center_khz))
    if key in over:
        return tuple(float(x) for x in over[key])
    for name, (lo, hi) in RTTY_RANGES_KHZ.items():
        if lo - 200.0 <= band_center_khz <= hi + 200.0:
            lo, hi = (float(x) for x in over.get(name, (lo, hi)))
            return ((lo - band_center_khz) * 1000.0, (hi - band_center_khz) * 1000.0)
    return None


def _in_digital_window(rf_khz):
    return any(d <= rf_khz <= d + 3.0 for d in DIGITAL_DIALS_KHZ)


_RTTY_KEYWORD = re.compile(r'(CQ|TEST|DE)')


def _rtty_contest(cfg):
    """The RTTY_CONTESTS entry config rtty_contest names, or None (the general rule)."""
    name = (cfg.get('rtty_contest') or '').strip().lower()
    if not name:
        return None
    if name not in RTTY_CONTESTS:
        log.warning("rtty_contest %r is not one of %s: the general RTTY rule is used", name,
                    ', '.join(sorted(RTTY_CONTESTS)))
        return None
    log.info("RTTY spot rule: %s contest words and exchange", name)
    return RTTY_CONTESTS[name]


_RTTY_EVIDENCE_WORDS = frozenset({'CQ', 'TEST', 'DE', 'QRZ', 'RYRY', 'RYRYRY'})


def _rtty_text_evidence(text):
    """The text of a minute's candidate reads as RTTY: a call-shaped word sent twice, or one of CQ,
    TEST, DE, QRZ, RYRY. On the PA and JARTS recordings 92-96% of candidate-minutes naming a recurring
    call pass; on WF8Z-1's RX888 on 11-10, none of 1,052 readings of CW stations taken for RTTY did."""
    from spot_rule import CALL_RE
    toks = re.findall(r'[A-Z0-9/]+', text or '')
    if any(t in _RTTY_EVIDENCE_WORDS for t in toks):
        return True
    calls = Counter(t for t in toks if len(t) >= 4 and CALL_RE.match(t))
    return any(n >= 2 for n in calls.values())


def _rtty_printable(text):
    """Decoded RTTY text for a log or spot line: control characters (line feeds, bells) as spaces."""
    return ''.join(c if c.isprintable() else ' ' for c in text)


RTTY_DECODERS = ('librtty', 'frtty')


def _rtty_decoder(cfg):
    """Config rtty_decoder: "librtty" (default) decodes each RTTY candidate with rtty_core.c; "frtty"
    with FRTTY, the frame-model decoder (frtty.c), in its place. On the JARTS and PA recordings: real
    calls 60 -> 65 and 91 -> 97, unconfirmed 1 -> 3 and 5 -> 6, at about 3x librtty's decode CPU."""
    name = (cfg.get('rtty_decoder') or 'librtty').strip().lower()
    if name not in RTTY_DECODERS:
        log.warning("rtty_decoder %r is not one of %s: librtty is used", name, ', '.join(RTTY_DECODERS))
        return 'librtty'
    return name


def _rtty_split_keywords(text):
    """RTTY prints line noise between transmissions with no spaces, so a keyword runs into
    junk: EFXTEST AI4WW, CQPDE KQ4TNF. Cut CQ, TEST and DE out of any token that is not itself
    a call, so the spot rule sees the CQ group. On the PA recording: +2 to 3 calls, all
    confirmed, none lost. A keyword is left in place when the piece before it is call-shaped
    and stays call-shaped with it: TESTW1ADE is TEST W1ADE, not TEST W1A DE (WX7V's review)."""
    from spot_rule import CALL_RE
    out = []
    for tok in text.split():
        if CALL_RE.fullmatch(tok) or _RTTY_KEYWORD.fullmatch(tok) or not _RTTY_KEYWORD.search(tok):
            out.append(tok)
            continue
        parts = [p for p in _RTTY_KEYWORD.split(tok) if p]
        merged = []
        i = 0
        while i < len(parts):
            p = parts[i]
            if merged and _RTTY_KEYWORD.fullmatch(p) and CALL_RE.fullmatch(merged[-1]):
                nxt = parts[i + 1] if i + 1 < len(parts) and not _RTTY_KEYWORD.fullmatch(parts[i + 1]) else ''
                if nxt and CALL_RE.fullmatch(merged[-1] + p + nxt):
                    merged[-1] += p + nxt
                    i += 2
                    continue
                if CALL_RE.fullmatch(merged[-1] + p):
                    merged[-1] += p
                    i += 1
                    continue
            merged.append(p)
            i += 1
        out.extend(merged)
    return ' '.join(_split_doubled(t) for t in out)


def _split_doubled(tok):
    """IV3WMSIV3WMS -> IV3WMS IV3WMS: a call sent twice with the space between them lost."""
    from spot_rule import CALL_RE
    h = len(tok) // 2
    if len(tok) % 2 == 0 and h >= 4 and tok[:h] == tok[h:] and CALL_RE.fullmatch(tok[:h]):
        return tok[:h] + ' ' + tok[h:]
    return tok


def _rtty_hold_spectrum(fi, fq, lo_hz, hi_hz, fs=192000):
    """(f, hold): the max-hold over the minute of 2 s magnitude spectra in [lo_hz, hi_hz], each
    smoothed over 11 bins (0.5 Hz bins). One batched single-precision FFT of the whole 2 s blocks,
    about half the time of a double-precision FFT per block (0.14 s against 0.28 s a band-minute
    with its complex copy, Arc)."""
    import scipy.fft as sfft
    from scipy.ndimage import uniform_filter1d
    n = 2 * fs
    nb = len(fi) // n
    if nb < 1:
        return None, None
    x = np.empty(nb * n, dtype=np.complex64)
    x.real, x.imag = fi[:nb * n], fq[:nb * n]
    spec = sfft.fft(x.reshape(nb, n), axis=1, overwrite_x=True)
    k = np.arange(int(np.ceil(lo_hz * n / fs)), int(np.floor(hi_hz * n / fs)) + 1)
    mag = np.abs(spec[:, k % n])                  # negative frequencies are the top bins
    return k * fs / n, uniform_filter1d(mag, 11, axis=1, mode='constant').max(axis=0)


def _rtty_candidates(fi, fq, lo_hz, hi_hz):
    """RTTY candidates in a minute of IQ: [(offset_hz, snr_db)], strongest first. Mark and
    space peaks ~170 Hz apart in a max-hold of 2 s spectra over the whole minute, so a
    station that transmits at any time in the minute is found, not only in its first 2 s."""
    from scipy.signal import find_peaks
    f, hold = _rtty_hold_spectrum(fi, fq, lo_hz, hi_hz)
    if hold is None or len(hold) < 200:
        return []
    noise = float(np.median(hold))
    if noise <= 0:
        return []
    pk, _ = find_peaks(hold, height=noise * 4, distance=max(1, int(60 / (f[1] - f[0]))))
    out, seen = [], set()
    for i, a in enumerate(pk):
        for b in pk[i + 1:]:
            d = f[b] - f[a]
            if d > 200:
                break
            if abs(d - 170.0) <= 20.0:
                c = (f[a] + f[b]) / 2.0
                if round(c / 100) in seen:
                    continue
                seen.add(round(c / 100))
                out.append((c, 10.0 * np.log10(min(hold[a], hold[b]) / noise)))
    out.sort(key=lambda x: -x[1])
    return out


def _rtty_scan_band_repeat(skimmer, rtty_lib, bn, band_center_khz, fi, fq, n_samples, z=None):
    """rtty_spot_rule "repeat": decode every RTTY candidate of the minute and spot through
    spot_rule.RepeatSpotRule, as CW: a call spots when a CQ/TEST group names it in
    tier(call) decodes (minutes) near one frequency. Callers are never spotted. One FFT of
    the minute; each candidate's 12 kHz audio is cut from it, not mixed from the full IQ. z: the
    minute's minute_fft() when FT8 has already made it."""
    import ctypes as _ct
    rng = _rtty_range(skimmer.cfg, band_center_khz)
    if rng is None:
        return 0
    rule = getattr(skimmer, '_rtty_rule', None)
    if rule is None:
        from spot_rule import RepeatSpotRule
        trk = skimmer.tracker
        # As CW but without CQ qualifiers: on an RTTY contest recording they let a caller
        # through (TU KQ4TNF CQ N4TL N4TL .. 59 N4TL FM06), and split_runs gains nothing on
        # RTTY, which has real spaces. Same audio within 30 s: scans are a minute apart and a
        # runner's 100 Hz bin can change between two.
        contest = _rtty_contest(skimmer.cfg)
        rule = skimmer._rtty_rule = RepeatSpotRule(
            lambda c: {'active': 2, 'rare': 3}.get(trk._matches_patt3ch(c), 4),
            cq_groups=True, lockon=True, window_s=30.0,
            fragments=skimmer.cfg.get('rtty_spot_rule_fragments') or None,
            contest_words=contest is not None,
            words=frozenset(contest['words']) if contest else None,
            grid=bool(contest) and contest.get('exchange') == 'grid',
            cq_tail=bool(skimmer.cfg.get('rtty_spot_cq_tail', False)),
            cq_repeats=bool(skimmer.cfg.get('rtty_spot_cq_repeats', False)),
            owner_garble=bool(skimmer.cfg.get('rtty_spot_owner_garble', False)))
    cands = [c for c in _rtty_candidates(fi, fq, *rng)
             if not _in_digital_window(band_center_khz + c[0] / 1000.0)]
    cap = int(skimmer.cfg.get('rtty_max_candidates', RTTY_MAX_CANDIDATES))
    if len(cands) > cap:
        log.info("RTTY %s: %d candidates, decoding the strongest %d (rtty_max_candidates)",
                 bn, len(cands), cap)
    cands = cands[:cap]
    frtty = _rtty_decoder(skimmer.cfg) == 'frtty' and hasattr(rtty_lib, 'frtty_decode_fsk')
    if not cands:
        return 0
    rate, audio_center = 12000, 1000.0
    if z is None:
        z = minute_fft(fi, fq)
    n = len(z)
    n_out = n * rate // 192000
    bin_hz = 192000.0 / n
    now = getattr(skimmer, 'clock', time.time)()     # file mode (--digital): audio time
    n_spots = 0
    for off_hz, snr_db in cands:
        k0 = int(round(off_hz / bin_hz))
        half = int(1500.0 / bin_hz)
        idx = np.arange(k0 - half, k0 + half + 1)
        sp = np.zeros(n_out, dtype=np.complex128)
        sp[(idx - k0 + int(round(audio_center / bin_hz))) % n_out] = z[idx % n]
        audio = np.fft.ifft(sp).real
        peak = float(np.max(np.abs(audio)))
        if peak <= 0:
            continue
        audio = np.ascontiguousarray(audio / peak * 0.7, dtype=np.float64)
        fsk_s = 0
        if frtty:
            buf, fsk = _ct.create_string_buffer(8192), _ct.c_int(0)
            rtty_lib.frtty_decode_fsk(audio.ctypes.data_as(_ct.POINTER(_ct.c_double)), _ct.c_int(len(audio)),
                                      _ct.c_int(rate), _ct.c_double(audio_center), buf, _ct.c_int(len(buf)),
                                      _ct.byref(fsk))
            text, fsk_s = buf.value.decode('latin-1', errors='replace').strip(), fsk.value
        else:
            h = rtty_lib.rtty_create(_ct.c_int(rate), _ct.c_double(audio_center))
            if not h:
                continue
            conf = _ct.c_double(0.0)
            try:
                p = rtty_lib.rtty_feed(h, audio.ctypes.data_as(_ct.POINTER(_ct.c_double)),
                                       _ct.c_int(len(audio)), _ct.byref(conf))
                text = p.decode('latin-1', errors='replace').strip() if p else ''
                if hasattr(rtty_lib, 'rtty_fsk_seconds'):
                    fsk_s = rtty_lib.rtty_fsk_seconds(h)
            finally:
                rtty_lib.rtty_free(h)
        c_hz = band_center_khz * 1000.0 + off_hz                    # centre between the tones
        rf_khz = (c_hz + RTTY_MARK_HZ) / 1000.0                      # mark tone: what spots give
        # rtty_excludes_cw: a candidate whose tones clearly alternated for a few seconds is RTTY,
        # not two CW stations 170 Hz apart; keep CW bins off its tones and sidebands (around the centre).
        # And its text reads as RTTY: on a sensitive receiver (an RX888 on WF8Z-1, 11-10) CW stations
        # about 170 Hz apart passed the tone test 189 times in 2 h, all with random letters for text,
        # and the exclusions kept CW bins off real CW in the 40m CW segment.
        if (skimmer.cfg.get('rtty_excludes_cw') and fsk_s >= RTTY_EXCL_MIN_FSK_S
                and _rtty_text_evidence(text)):
            if skimmer._exclude_cw(bn, c_hz - RTTY_EXCL_HALF_HZ, c_hz + RTTY_EXCL_HALF_HZ,
                                   RTTY_EXCL_HOLD_S):
                skimmer._rtty_excluded += 1
        if not text:
            continue
        log.info("RTTY %s @ %.1f kHz (%.0f dB): %s", bn, rf_khz, snr_db, _rtty_printable(text[:80]))
        w = rule.window_id(int(round(rf_khz * 10)), int(now // 60), now)
        for call, sf in rule.feed(w, rf_khz, _rtty_split_keywords(text), now, snr=snr_db):
            log.info("*** RTTY SPOT: %.1f kHz  %-10s  %+d dB  [%s] ***", sf, call, int(snr_db), _rtty_printable(text[:50]))
            _log_rbn_row(_rbn_spotter(skimmer.cfg), skimmer._corrected_freq_khz(sf), call, snr_db,
                         RTTY_SPOT_BAUD, now, 'RTTY', beacons=_listed_beacons(skimmer.cfg))
            skimmer.broadcast(freq_khz=skimmer._corrected_freq_khz(sf), dx_call=call,
                              snr=int(snr_db), wpm=RTTY_SPOT_BAUD, mode='RTTY',
                              comment='CQ')
            skimmer.spot_count += 1
            n_spots += 1
    return n_spots


def _rtty_scan_band(skimmer, rtty_lib, bn, band_center_khz, fi, fq, n_samples):
    """Scan one band's IQ snapshot for RTTY signals; broadcast spots.

    MVP piggyback on the FT8 minute snapshot. Detects pairs of spectral
    peaks ~170 Hz apart (the RTTY shift) within the band's RTTY sub-range,
    demodulates each candidate to USB audio at 12 kHz with the signal
    centered at +1000 Hz, and feeds librtty's decoder. Returns spot count.
    """
    import ctypes as _ct
    from scipy.signal import resample_poly, find_peaks
    from numpy.fft import fft, ifft

    rng = RTTY_RANGES.get(int(band_center_khz))
    if rng is None:
        return 0
    rtty_lo, rtty_hi = rng

    band_center_hz = band_center_khz * 1000.0
    iq = fi.astype(np.float64) + 1j * fq.astype(np.float64)

    # Peak detection: 2-second FFT → 0.5 Hz bins
    fft_n = 2 * 192000
    if len(iq) < fft_n:
        return 0
    spec = np.abs(fft(iq[:fft_n]))
    freqs = np.fft.fftfreq(fft_n, 1.0 / 192000)
    order = np.argsort(freqs)
    freqs_s = freqs[order]
    spec_s = spec[order]

    sel = (freqs_s >= rtty_lo) & (freqs_s <= rtty_hi)
    sub_freqs = freqs_s[sel]
    sub_spec = spec_s[sel]
    if len(sub_spec) < 200:
        return 0

    # Smooth (~5 Hz) and find peaks above 4× median
    smoothed = np.convolve(sub_spec, np.ones(11) / 11, mode='same')
    noise = float(np.median(smoothed))
    if noise <= 0:
        return 0
    bin_hz = float(sub_freqs[1] - sub_freqs[0])
    peaks_idx, _ = find_peaks(smoothed, height=noise * 4,
                              distance=max(1, int(60 / bin_hz)))
    if len(peaks_idx) < 2:
        return 0

    # Pair peaks ~170 Hz apart (within ±20 Hz)
    candidates = []  # (rf_hz, snr_db)
    seen_keys = set()
    for ii, pi in enumerate(peaks_idx):
        for pj in peaks_idx[ii + 1:]:
            d = float(sub_freqs[pj] - sub_freqs[pi])
            if d > 200:  # past the shift; subsequent js are further
                break
            if abs(d - 170.0) <= 20.0:
                center_off = float(sub_freqs[pi] + sub_freqs[pj]) / 2.0
                rf_hz = band_center_hz + center_off
                key = int(round(rf_hz / 100)) * 100
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                amp = float(smoothed[pi] + smoothed[pj]) / 2.0
                snr_db = 20.0 * np.log10(amp / noise)
                candidates.append((rf_hz, snr_db))
                break

    n_peaks = len(peaks_idx)
    if not candidates:
        log.info("RTTY %s scan: %d peaks, 0 paired (noise=%.0f, range %d..%d Hz)",
                 bn, n_peaks, noise, int(rtty_lo), int(rtty_hi))
        return 0
    candidates.sort(key=lambda x: -x[1])
    candidates = candidates[:10]
    log.info("RTTY %s scan: %d peaks → %d paired candidates (top SNR %.0f dB)",
             bn, n_peaks, len(candidates), candidates[0][1])

    # Decode each candidate
    n_spots = 0
    seen_calls = set()
    audio_center = 1000.0
    t = np.arange(n_samples) / 192000.0
    for rf_hz, snr_db in candidates:
        offset_hz = (rf_hz - band_center_hz) - audio_center
        mixed = iq * np.exp(-1j * 2.0 * np.pi * offset_hz * t)
        dec12 = resample_poly(mixed, 1, 16)
        sp = fft(dec12)
        sp[len(sp) // 2:] = 0
        audio = ifft(sp).real * 2.0
        peak = float(np.max(np.abs(audio)))
        if peak <= 0:
            continue
        audio = (audio / peak * 0.7).astype(np.float64)

        h = rtty_lib.rtty_create(_ct.c_int(12000), _ct.c_double(audio_center))
        if not h:
            continue
        confidence = _ct.c_double(0.0)
        try:
            txt_ptr = rtty_lib.rtty_feed(
                h,
                audio.ctypes.data_as(_ct.POINTER(_ct.c_double)),
                _ct.c_int(len(audio)),
                _ct.byref(confidence))
            text = txt_ptr.decode('latin-1', errors='replace') if txt_ptr else ''
        finally:
            rtty_lib.rtty_free(h)

        text = text.strip()
        if not text:
            log.info("RTTY %s @ %.1f kHz (%.0f dB): no text", bn, rf_hz/1000.0, snr_db)
            continue
        log.info("RTTY %s @ %.1f kHz (%.0f dB): %s",
                 bn, rf_hz / 1000.0, snr_db, _rtty_printable(text[:80]))

        # Letter-first prefix: kills "33W"-style garbage from bit errors,
        # keeps 1x1 special event calls (K0M, K1Y, W2B). Allows 3-8 chars.
        for call in re.findall(r'\b[A-Z][A-Z0-9]{0,2}[0-9][A-Z]{1,4}\b', text):
            if not (3 <= len(call) <= 7):
                continue
            if call in seen_calls:
                continue
            seen_calls.add(call)

            # Multi-cycle confirmation: only spot when same call decoded
            # ≥2 times within 5 min at the same freq (200 Hz bucket).
            # Suppress re-emit for 10 min after spotting. Decoder bit errors
            # produce different garbled spellings each cycle — real stations
            # repeat themselves on the same freq.
            #
            # Fuzzy matching: a new call merges with an existing pending
            # entry in the same freq bucket if they're substring-related
            # or within edit-distance 1 (KD7ND/KD7NB/KD7N/KD7NDR all
            # collapse to whichever was seen first). Catches the
            # "ITK0MK / K0MK" smushed-call false positive too.
            now = time.time()
            if not hasattr(skimmer, '_rtty_pending'):
                skimmer._rtty_pending = {}   # key -> [timestamps]
                skimmer._rtty_emitted = {}   # key -> last_emit_ts
            freq_bucket = round(rf_hz / 200.0) * 200.0

            # Look for an existing variant of this call in the same bucket
            canonical = call
            for (existing_call, existing_bucket) in list(skimmer._rtty_pending.keys()):
                if existing_bucket == freq_bucket and \
                        _rtty_calls_match(call, existing_call):
                    canonical = existing_call
                    break
            # Also check emitted (recently spotted) — same-bucket variant
            # debounce should suppress this even under a different spelling
            for (existing_call, existing_bucket) in list(skimmer._rtty_emitted.keys()):
                if existing_bucket == freq_bucket and \
                        _rtty_calls_match(call, existing_call):
                    canonical = existing_call
                    break
            key = (canonical, freq_bucket)

            last_emit = skimmer._rtty_emitted.get(key, 0)
            if now - last_emit < 600:
                continue  # debounce: already spotted recently (any variant)

            sightings = [t for t in skimmer._rtty_pending.get(key, [])
                         if now - t < 300]
            sightings.append(now)
            skimmer._rtty_pending[key] = sightings

            # High-SNR shortcut: skip 2-cycle confirmation if signal is
            # strong (≥25 dB). Real loud signals very rarely produce
            # bit-error garbage that just happens to match a callsign
            # regex; weak signals are where the false positives come from.
            strong = snr_db >= 25.0

            if not strong and len(sightings) < 2:
                log.info("RTTY pending: %s @ %.1f kHz (%d/2 sightings)",
                         call, rf_hz / 1000.0, len(sightings))
                continue

            skimmer._rtty_emitted[key] = now
            mark_khz = (rf_hz + RTTY_MARK_HZ) / 1000.0
            log.info("*** RTTY SPOT: %.1f kHz  %-10s  %+d dB  [%s] ***",
                     mark_khz, call, int(snr_db), _rtty_printable(text[:50]))
            # Not tagged CQ: this path spots any call in the text, callers included, and
            # rbn_feeder uploads only CQ-tagged lines. rtty_spot_rule "repeat" tags CQ.
            skimmer.broadcast(
                freq_khz=skimmer._corrected_freq_khz(mark_khz),
                dx_call=call,
                snr=int(snr_db),
                wpm=RTTY_SPOT_BAUD,
                mode='RTTY',
                comment=_rtty_printable(text[:60]))
            skimmer.spot_count += 1
            n_spots += 1

    return n_spots


class _ItilaDsp:
    """Python wrapper around libitila_dsp.so — scanner DSP core."""

    def __init__(self, lib, handle):
        self._lib = lib
        self._h   = handle

    def add_bin(self, f_hz):
        return self._lib.itila_dsp_add_bin(self._h, f_hz)

    def remove_bin(self, f_hz):
        self._lib.itila_dsp_remove_bin(self._h, f_hz)

    def feed(self, i_arr, q_arr):
        import ctypes as _ct
        n = len(i_arr)
        ip = i_arr.ctypes.data_as(_ct.POINTER(_ct.c_double))
        qp = q_arr.ctypes.data_as(_ct.POINTER(_ct.c_double))
        self._lib.itila_dsp_feed(self._h, ip, qp, _ct.c_int(n))

    def env_n(self, f_hz):
        return self._lib.itila_dsp_env_n(self._h, f_hz)

    def drain_env(self, f_hz, env100, env200, max_n):
        import ctypes as _ct
        p100 = env100.ctypes.data_as(_ct.POINTER(_ct.c_double))
        p200 = env200.ctypes.data_as(_ct.POINTER(_ct.c_double))
        return self._lib.itila_dsp_drain_env(
            self._h, _ct.c_double(f_hz), p100, p200, _ct.c_int(max_n))

    def free(self):
        self._lib.itila_dsp_free(self._h)
        self._h = None


def _get_itila_dsp(sample_rate, center_hz, max_bins, sos100, sos200):
    import ctypes as _ct
    try:
        lib = _ct.CDLL('./libitila_dsp.so')
        lib.itila_dsp_create.restype  = _ct.c_void_p
        lib.itila_dsp_create.argtypes = [
            _ct.c_int, _ct.c_double, _ct.c_int,
            _ct.POINTER(_ct.c_double), _ct.c_int,
            _ct.POINTER(_ct.c_double)]
        lib.itila_dsp_free.restype    = None
        lib.itila_dsp_free.argtypes   = [_ct.c_void_p]
        lib.itila_dsp_add_bin.restype    = _ct.c_int
        lib.itila_dsp_add_bin.argtypes   = [_ct.c_void_p, _ct.c_double]
        lib.itila_dsp_remove_bin.restype  = None
        lib.itila_dsp_remove_bin.argtypes = [_ct.c_void_p, _ct.c_double]
        lib.itila_dsp_feed.restype    = None
        lib.itila_dsp_feed.argtypes   = [
            _ct.c_void_p,
            _ct.POINTER(_ct.c_double), _ct.POINTER(_ct.c_double), _ct.c_int]
        lib.itila_dsp_env_n.restype    = _ct.c_int
        lib.itila_dsp_env_n.argtypes   = [_ct.c_void_p, _ct.c_double]
        lib.itila_dsp_drain_env.restype  = _ct.c_int
        lib.itila_dsp_drain_env.argtypes = [
            _ct.c_void_p, _ct.c_double,
            _ct.POINTER(_ct.c_double), _ct.POINTER(_ct.c_double), _ct.c_int]

        n_sos = sos100.shape[0]
        s100  = np.ascontiguousarray(sos100, dtype=np.float64)
        s200  = np.ascontiguousarray(sos200, dtype=np.float64)
        p100  = s100.ctypes.data_as(_ct.POINTER(_ct.c_double))
        p200  = s200.ctypes.data_as(_ct.POINTER(_ct.c_double))
        h = lib.itila_dsp_create(
            _ct.c_int(sample_rate), _ct.c_double(center_hz),
            _ct.c_int(max_bins), p100, _ct.c_int(n_sos), p200)
        if not h:
            log.warning("itila_dsp_create returned NULL")
            return None
        log.info("Loaded libitila_dsp.so (sample_rate=%d center=%.1f Hz max_bins=%d)",
                 sample_rate, center_hz, max_bins)
        return _ItilaDsp(lib, _ct.c_void_p(h))
    except OSError:
        log.warning("libitila_dsp.so not found — falling back to Python DSP")
        return None


class _ItilaSc:
    """Python wrapper around libitila_scanner.so."""

    def __init__(self, lib, handle):
        self._lib = lib
        self._h   = handle
        self._max_bins = 512  # SC_MAX_BINS; at 128, bins past the 128th were never decoded

    def feed_iq(self, i_arr, q_arr):
        import ctypes as _ct
        n = len(i_arr)
        ip = i_arr.ctypes.data_as(_ct.POINTER(_ct.c_double))
        qp = q_arr.ctypes.data_as(_ct.POINTER(_ct.c_double))
        self._lib.itila_sc_feed_iq(self._h, ip, qp, _ct.c_int(n))

    def exclude(self, lo_hz, hi_hz, hold_sec):
        """Keep bins off [lo_hz, hi_hz] for hold_sec; False when the library can't."""
        import ctypes as _ct
        if not hasattr(self._lib, 'itila_sc_exclude'):
            return False
        self._lib.itila_sc_exclude(self._h, _ct.c_double(lo_hz), _ct.c_double(hi_hz),
                                   _ct.c_double(hold_sec))
        return True

    def excl_counts(self):
        """(bins released, scan peaks blocked) by exclusion zones, or None."""
        if not hasattr(self._lib, 'itila_sc_excl_released'):
            return None
        return (self._lib.itila_sc_excl_released(self._h), self._lib.itila_sc_excl_blocked(self._h))

    def ready_bins(self):
        import ctypes as _ct
        buf = np.empty(self._max_bins, dtype=np.float64)
        ptr = buf.ctypes.data_as(_ct.POINTER(_ct.c_double))
        n = self._lib.itila_sc_ready_bins(self._h, ptr, _ct.c_int(self._max_bins))
        return set(buf[:n].tolist())

    def list_bins(self):
        import ctypes as _ct
        buf = np.empty(self._max_bins, dtype=np.float64)
        ptr = buf.ctypes.data_as(_ct.POINTER(_ct.c_double))
        n = self._lib.itila_sc_list_bins(self._h, ptr, _ct.c_int(self._max_bins))
        return set(buf[:n].tolist())

    def bin_ages(self):
        """{f_hz: age} of active bins, or None if the backend has no ages or the bins changed between calls."""
        import ctypes as _ct
        fn = getattr(self._lib, 'itila_sc_list_bin_ages', None)
        if fn is None:
            return None
        fbuf = np.empty(self._max_bins, dtype=np.float64)
        abuf = np.empty(self._max_bins, dtype=np.int32)
        n = self._lib.itila_sc_list_bins(self._h, fbuf.ctypes.data_as(_ct.POINTER(_ct.c_double)),
                                         _ct.c_int(self._max_bins))
        m = fn(self._h, abuf.ctypes.data_as(_ct.POINTER(_ct.c_int)), _ct.c_int(self._max_bins))
        if n != m:
            return None
        return dict(zip(fbuf[:n].tolist(), abuf[:m].tolist()))

    def env_n(self, f_hz):
        import ctypes as _ct
        return self._lib.itila_sc_env_n(self._h, _ct.c_double(f_hz))

    def drain_env(self, f_hz, env100, env200, max_n):
        import ctypes as _ct
        p100 = env100.ctypes.data_as(_ct.POINTER(_ct.c_double))
        p200 = env200.ctypes.data_as(_ct.POINTER(_ct.c_double))
        return self._lib.itila_sc_drain_env(
            self._h, _ct.c_double(f_hz), p100, p200, _ct.c_int(max_n))

    def drain_env_pow(self, f_hz, env100, env200, pow100, pow200, max_n):
        """drain_env plus each path's power and the noise density: (n, n0); n is -1 when off."""
        import ctypes as _ct
        ptr = lambda a: a.ctypes.data_as(_ct.POINTER(_ct.c_double))
        n0 = _ct.c_double(0.0)
        n = self._lib.itila_sc_drain_env_pow(self._h, _ct.c_double(f_hz), ptr(env100), ptr(env200),
                                             ptr(pow100), ptr(pow200), _ct.c_int(max_n), _ct.byref(n0))
        return n, n0.value

    def peek_env(self, f_hz, env100, env200, max_n):
        import ctypes as _ct
        p100 = env100.ctypes.data_as(_ct.POINTER(_ct.c_double))
        p200 = env200.ctypes.data_as(_ct.POINTER(_ct.c_double))
        return self._lib.itila_sc_peek_env(
            self._h, _ct.c_double(f_hz), p100, p200, _ct.c_int(max_n))

    def free(self):
        self._lib.itila_sc_free(self._h)
        self._h = None


def _get_itila_scanner(sample_rate, center_hz, max_bins, min_snr,
                        window_samples, energy_win, grid_hz,
                        band_min_hz, band_max_hz,
                        sos100, sos200, role=None):
    """One band's scanner. role None: the process's cw_decoder (its library and decoder). role "itila3": itila3's
    scanner and decoder for this band whatever the process runs; role "dcw": itila2's scanner with DeepCW decoding
    (the DeepCW side of a streaming chorus, which runs both on every band)."""
    import ctypes as _ct
    global _scanner_loaded
    it3 = (role == 'itila3') if role else bool(_itila3_mode)
    dcw = 1 if role == 'dcw' else (0 if role == 'itila3' else _dcw4_mode)
    path = (_SCANNER_LIBS['itila3'] if role == 'itila3' else _SCANNER_LIBS['deepcw'] if role == 'dcw'
            else _scanner_lib_path)
    sc_dcw4 = 0                 # this scanner's DeepCW mode once set up
    try:
        lib = _ct.CDLL(path)
        _scanner_loaded = True
        lib.itila_sc_create.restype  = _ct.c_void_p
        lib.itila_sc_create.argtypes = [
            _ct.c_int, _ct.c_double, _ct.c_int, _ct.c_double,
            _ct.c_int, _ct.c_int, _ct.c_double,
            _ct.c_double, _ct.c_double,
            _ct.POINTER(_ct.c_double), _ct.c_int,
            _ct.POINTER(_ct.c_double)]
        lib.itila_sc_free.restype    = None
        lib.itila_sc_free.argtypes   = [_ct.c_void_p]
        lib.itila_sc_feed_iq.restype  = None
        lib.itila_sc_feed_iq.argtypes = [
            _ct.c_void_p,
            _ct.POINTER(_ct.c_double), _ct.POINTER(_ct.c_double), _ct.c_int]
        lib.itila_sc_ready_bins.restype  = _ct.c_int
        lib.itila_sc_ready_bins.argtypes = [
            _ct.c_void_p, _ct.POINTER(_ct.c_double), _ct.c_int]
        lib.itila_sc_list_bins.restype  = _ct.c_int
        lib.itila_sc_list_bins.argtypes = [
            _ct.c_void_p, _ct.POINTER(_ct.c_double), _ct.c_int]
        # Optional bin-age listing (added 2026-05-25 for 4x bin growth
        # diagnostic).  Older libitila_scanner.so won't have this symbol.
        try:
            lib.itila_sc_list_bin_ages.restype  = _ct.c_int
            lib.itila_sc_list_bin_ages.argtypes = [
                _ct.c_void_p, _ct.POINTER(_ct.c_int), _ct.c_int]
        except AttributeError:
            pass
        lib.itila_sc_drain_env.restype  = _ct.c_int
        lib.itila_sc_drain_env.argtypes = [
            _ct.c_void_p, _ct.c_double,
            _ct.POINTER(_ct.c_double), _ct.POINTER(_ct.c_double), _ct.c_int]
        lib.itila_sc_bin_count.restype  = _ct.c_int
        lib.itila_sc_bin_count.argtypes = [_ct.c_void_p]
        if hasattr(lib, 'itila3_sc_states'):   # itila3: its bins by why they sleep or wake
            lib.itila3_sc_states.restype  = None
            lib.itila3_sc_states.argtypes = [_ct.c_void_p, _ct.POINTER(_ct.c_int)]
        if hasattr(lib, 'itila3_sc_dup_closed'):
            lib.itila3_sc_dup_closed.restype  = _ct.c_ulonglong
            lib.itila3_sc_dup_closed.argtypes = [_ct.c_void_p]
        if hasattr(lib, 'itila3_sc_junk_closed'):
            lib.itila3_sc_junk_closed.restype  = _ct.c_ulonglong
            lib.itila3_sc_junk_closed.argtypes = [_ct.c_void_p]
        if hasattr(lib, 'itila3_sc_turned_away'):
            lib.itila3_sc_turned_away.restype  = _ct.c_ulonglong
            lib.itila3_sc_turned_away.argtypes = [_ct.c_void_p]
        lib.itila_sc_env_n.restype  = _ct.c_int
        lib.itila_sc_env_n.argtypes = [_ct.c_void_p, _ct.c_double]
        lib.itila_sc_mark_evidence.restype  = None
        lib.itila_sc_mark_evidence.argtypes = [_ct.c_void_p, _ct.c_double]
        lib.itila_sc_get_snr.restype  = _ct.c_double
        lib.itila_sc_get_snr.argtypes = [_ct.c_void_p, _ct.c_double]
        lib.itila_sc_peek_env.restype  = _ct.c_int
        lib.itila_sc_peek_env.argtypes = [
            _ct.c_void_p, _ct.c_double,
            _ct.POINTER(_ct.c_double), _ct.POINTER(_ct.c_double), _ct.c_int]
        lib.itila_sc_set_decoder.restype  = None
        lib.itila_sc_set_decoder.argtypes = [
            _ct.c_void_p,
            _ct.c_void_p, _ct.c_void_p, _ct.c_void_p, _ct.c_void_p,
            _ct.c_double]
        # Optional: itila_sc_set_cost_fn (added 2026-05-14).  Older
        # libitila_scanner.so won't have this symbol; tolerate absence.
        try:
            lib.itila_sc_set_cost_fn.restype  = None
            lib.itila_sc_set_cost_fn.argtypes = [_ct.c_void_p, _ct.c_void_p]
        except AttributeError:
            pass
        if hasattr(lib, 'itila_sc_set_decoder_pow'):     # itila2_snr_decoder on the C decode loop
            lib.itila_sc_set_decoder_pow.restype  = None
            lib.itila_sc_set_decoder_pow.argtypes = [_ct.c_void_p, _ct.c_void_p, _ct.c_void_p]
        # Optional: exclusion zones (itila2 scanner, RTTY tones). Older libraries lack them.
        try:
            lib.itila_sc_exclude.restype  = None
            lib.itila_sc_exclude.argtypes = [_ct.c_void_p, _ct.c_double, _ct.c_double, _ct.c_double]
            lib.itila_sc_excl_released.restype  = _ct.c_ulonglong
            lib.itila_sc_excl_released.argtypes = [_ct.c_void_p]
            lib.itila_sc_excl_blocked.restype  = _ct.c_ulonglong
            lib.itila_sc_excl_blocked.argtypes = [_ct.c_void_p]
        except AttributeError:
            pass
        lib.itila_sc_decode_ready.restype  = _ct.c_int
        lib.itila_sc_decode_ready.argtypes = [
            _ct.c_void_p, _ct.c_int,
            _ct.c_void_p, _ct.c_int]

        n_sos = sos100.shape[0]
        s100  = np.ascontiguousarray(sos100, dtype=np.float64)
        s200  = np.ascontiguousarray(sos200, dtype=np.float64)
        p100  = s100.ctypes.data_as(_ct.POINTER(_ct.c_double))
        p200  = s200.ctypes.data_as(_ct.POINTER(_ct.c_double))
        h = lib.itila_sc_create(
            _ct.c_int(sample_rate), _ct.c_double(center_hz),
            _ct.c_int(max_bins),    _ct.c_double(min_snr),
            _ct.c_int(window_samples), _ct.c_int(energy_win),
            _ct.c_double(grid_hz),
            _ct.c_double(band_min_hz), _ct.c_double(band_max_hz),
            p100, _ct.c_int(n_sos), p200)
        if not h:
            log.warning("itila_sc_create returned NULL")
            return None
        log.info("Loaded %s (sr=%d center=%.0f Hz bins=%d)", path,
                 sample_rate, center_hz, max_bins)
        if _fold_mask:                           # before any IQ: it sets the FFT front end's block size
            if hasattr(lib, 'itila_sc_set_fold'):
                lib.itila_sc_set_fold.restype = _ct.c_int
                lib.itila_sc_set_fold.argtypes = [_ct.c_void_p, _ct.c_int]
                if not lib.itila_sc_set_fold(_ct.c_void_p(h), 1):
                    log.warning("itila2_fold_mask: the scanner kept the 12 kHz mask")
            else:
                log.warning("itila2_fold_mask: %s has no itila_sc_set_fold; off", path)
        if _tone_lock_hz > 0.0 and not it3:
            if hasattr(lib, 'itila_sc_set_tone_lock'):
                lib.itila_sc_set_tone_lock.restype = _ct.c_double
                lib.itila_sc_set_tone_lock.argtypes = [_ct.c_void_p, _ct.c_double]
                lib.itila_sc_set_tone_lock(_ct.c_void_p(h), _tone_lock_hz)
            else:
                log.warning("itila2_tone_lock_hz: %s has no itila_sc_set_tone_lock; off", path)
        # itila2 scanner only: split its per-bin DSP over the decode threads too
        if _itila_decode_threads > 1 and _scanner_pool and hasattr(lib, 'itila_sc_set_threads'):
            lib.itila_sc_set_threads.restype = _ct.c_int
            lib.itila_sc_set_threads.argtypes = [_ct.c_void_p, _ct.c_int]
            n = lib.itila_sc_set_threads(_ct.c_void_p(h), _itila_decode_threads)
            log.info("ITILA scanner threads: %d", n)
        if _parallel_decode and _itila_decode_threads > 1:
            if hasattr(lib, 'itila_sc_set_decode_threads'):
                lib.itila_sc_set_decode_threads.restype = _ct.c_int
                lib.itila_sc_set_decode_threads.argtypes = [_ct.c_void_p, _ct.c_int]
                lib.itila_sc_set_decode_threads(_ct.c_void_p(h), _itila_decode_threads)
            else:
                log.warning("itila2_parallel_decode: %s has no itila_sc_set_decode_threads; serial", path)
        if _snr_decoder and hasattr(lib, 'itila_sc_set_snr_marks'):
            lib.itila_sc_set_snr_marks.restype = _ct.c_int
            lib.itila_sc_set_snr_marks.argtypes = [_ct.c_void_p, _ct.c_int]
            lib.itila_sc_drain_env_pow.restype = _ct.c_int
            lib.itila_sc_drain_env_pow.argtypes = [_ct.c_void_p, _ct.c_double] + [_ct.POINTER(_ct.c_double)] * 4 + [
                _ct.c_int, _ct.POINTER(_ct.c_double)]
            lib.itila_sc_snr_from_power.restype = _ct.c_double
            lib.itila_sc_snr_from_power.argtypes = [_ct.c_double, _ct.c_double, _ct.c_int]
            if not lib.itila_sc_set_snr_marks(_ct.c_void_p(h), 1):
                log.warning("ITILA scanner: no memory for the decoder SNR; spot SNR from the scanner")
        if it3:
            if hasattr(lib, 'itila_sc_set_itila3'):
                lib.itila_sc_set_itila3.restype = _ct.c_int
                lib.itila_sc_set_itila3.argtypes = [_ct.c_void_p, _ct.c_int]
                lib.itila_sc_set_itila3(_ct.c_void_p(h), 1)
                log.info("ITILA scanner: itila3 streaming coherent Bayesian decoder active")
            else:
                log.error("ITILA scanner: %s has no itila3 support", path)
        if dcw:
            global _dcw4_on
            if hasattr(lib, 'itila_sc_set_dcw4'):
                lib.itila_sc_set_dcw4.restype = _ct.c_int
                lib.itila_sc_set_dcw4.argtypes = [_ct.c_void_p, _ct.c_char_p, _ct.c_int]
                lib.itila_sc_dcw4_take.restype = _ct.c_int
                lib.itila_sc_dcw4_take.argtypes = [_ct.c_void_p, _ct.c_double, _ct.c_char_p, _ct.c_int,
                                                   _ct.c_char_p, _ct.c_int, _ct.POINTER(_ct.c_int)]
                lib.itila_sc_dcw4_wpm.restype = _ct.c_int
                lib.itila_sc_dcw4_wpm.argtypes = [_ct.c_void_p, _ct.c_double]
                ok = lib.itila_sc_set_dcw4(_ct.c_void_p(h), _dcw4_weights.encode(), dcw)
                if ok and _callev_preset:
                    if hasattr(lib, 'sg_dcw4_set_records'):
                        lib.itila_sc_dcw4_take_records.restype = _ct.c_int
                        lib.itila_sc_dcw4_take_records.argtypes = [_ct.c_void_p, _ct.c_double, _ct.c_char_p, _ct.c_int]
                        lib.sg_dcw4_set_records(1)
                    else:
                        log.error("deepcw_callev: %s has no word records (rebuild with `make dcw4`); off",
                                  path)
                        globals()['_callev_preset'] = None
                _dcw4_on = max(_dcw4_on, dcw if ok else 0)   # some scanner has DeepCW (its own mode: sc.dcw4)
                sc_dcw4 = dcw if ok else 0
                if ok and _wide_judge is not None:
                    if hasattr(lib, 'itila_sc_dcw4_history'):
                        import wide_judge
                        lib.itila_sc_dcw4_set_history.restype = None
                        lib.itila_sc_dcw4_set_history.argtypes = [_ct.c_double]
                        lib.itila_sc_dcw4_history.restype = _ct.c_int
                        lib.itila_sc_dcw4_history.argtypes = [_ct.c_void_p, _ct.c_double, _ct.c_double,
                                                              _ct.POINTER(_ct.c_float), _ct.c_int, _ct.POINTER(_ct.c_double)]
                        lib.itila_sc_dcw4_set_history(wide_judge.HISTORY_S)
                        _wide_scanners.append((center_hz - sample_rate / 2.0, center_hz + sample_rate / 2.0,
                                               lib, _ct.c_void_p(h)))
                    else:
                        log.error("deepcw_wide_judge: %s keeps no channel history (rebuild with `make dcw4`); the "
                                  "judge is off for this band", path)
                if ok:
                    log.info("ITILA scanner: DeepCW %s (%s)", "decodes" if dcw == 1 else
                             "and itila2 both decode (cw_decoder chorus)" if _chorus else "beside itila2 (deepcw_compare)",
                             _dcw4_weights)
                else:
                    log.error("ITILA scanner: DeepCW's weights did not load (%s); itila2 decodes", _dcw4_weights)
            else:
                log.error("ITILA scanner: %s has no DeepCW (build it with `make dcw4`, docs/DEEPCW.md); itila2 decodes",
                          path)
        if _afc and not it3:   # (AFC and tone lock are itila2-scanner features: an itila3 scanner never takes them)
            if hasattr(lib, 'itila_sc_set_afc'):
                lib.itila_sc_set_afc.restype = _ct.c_int
                lib.itila_sc_set_afc.argtypes = [_ct.c_void_p, _ct.c_int]
                lib.itila_sc_set_afc(_ct.c_void_p(h), 1)
            else:
                log.warning("itila2_afc: %s has no itila_sc_set_afc; off", path)
        sc = _ItilaSc(lib, _ct.c_void_p(h))
        sc.dcw4 = sc_dcw4                       # this scanner's DeepCW mode: 1 decodes, 2 beside itila2, 0 none
        return sc
    except OSError:
        log.warning("%s not found", path)
        return None


# ---------------------------------------------------------------------------
# PFB-backed scanner — alternative to libitila_scanner.so. Same Python wrapper
# surface; replaces per-bin NCO+FIR with a shared polyphase channelizer.
# Selected by config flag use_pfb_scanner.
# ---------------------------------------------------------------------------
PFB_NCHAN      = 4096   # must match PSC_PFB_NCHAN in pfb_scanner.c
PFB_OVERSAMPLE = 2      # must match PSC_PFB_OVERSAMPLE in pfb_scanner.c

def _pfb_output_rate(sample_rate):
    """Envelope-sample rate produced by the PFB scanner. C-side uses the
    same int math, so this stays consistent."""
    return (sample_rate * PFB_OVERSAMPLE) // PFB_NCHAN


class _PFBLibShim:
    """Thin namespace that exposes pfb_sc_* symbols under itila_sc_* names.

    Lets _ItilaSc and _ItilaScanner reach into the PFB backend without any
    code changes: every call site that does ``self._sc._lib.itila_sc_xxx``
    transparently dispatches to ``pfb_sc_xxx`` on libpfb_scanner.so."""
    _aliases = {
        'itila_sc_feed_iq':       'pfb_sc_feed_iq',
        'itila_sc_ready_bins':    'pfb_sc_ready_bins',
        'itila_sc_list_bins':     'pfb_sc_list_bins',
        'itila_sc_drain_env':     'pfb_sc_drain_env',
        'itila_sc_peek_env':      'pfb_sc_peek_env',
        'itila_sc_env_n':         'pfb_sc_env_n',
        'itila_sc_bin_count':     'pfb_sc_bin_count',
        'itila_sc_mark_evidence': 'pfb_sc_mark_evidence',
        'itila_sc_get_snr':       'pfb_sc_get_snr',
        'itila_sc_set_decoder':   'pfb_sc_set_decoder',
        'itila_sc_decode_ready':  'pfb_sc_decode_ready',
        'itila_sc_env_drops':     'pfb_sc_env_drops',
        'itila_sc_bins_peak':     'pfb_sc_bins_peak',
        'itila_sc_free':          'pfb_sc_free',
        'itila_sc_set_pause':     'pfb_sc_set_pause',
    }

    def __init__(self, lib):
        self._real = lib

    def __getattr__(self, name):
        return getattr(self._real, self._aliases.get(name, name))


def _get_pfb_scanner(sample_rate, center_hz, max_bins, min_snr,
                     window_samples, energy_win, grid_hz,
                     band_min_hz, band_max_hz,
                     sos100, sos200):
    """Drop-in replacement for _get_itila_scanner that loads
    libpfb_scanner.so and returns an _ItilaSc-compatible wrapper.
    The PFB backend is selected when use_pfb_scanner=True."""
    import ctypes as _ct
    try:
        lib = _ct.CDLL('./libpfb_scanner.so')
        lib.pfb_sc_create.restype  = _ct.c_void_p
        lib.pfb_sc_create.argtypes = [
            _ct.c_int, _ct.c_double, _ct.c_int, _ct.c_double,
            _ct.c_int, _ct.c_int, _ct.c_double,
            _ct.c_double, _ct.c_double,
            _ct.POINTER(_ct.c_double), _ct.c_int,
            _ct.POINTER(_ct.c_double)]
        lib.pfb_sc_free.restype    = None
        lib.pfb_sc_free.argtypes   = [_ct.c_void_p]
        lib.pfb_sc_feed_iq.restype  = None
        lib.pfb_sc_feed_iq.argtypes = [
            _ct.c_void_p,
            _ct.POINTER(_ct.c_double), _ct.POINTER(_ct.c_double), _ct.c_int]
        lib.pfb_sc_ready_bins.restype  = _ct.c_int
        lib.pfb_sc_ready_bins.argtypes = [
            _ct.c_void_p, _ct.POINTER(_ct.c_double), _ct.c_int]
        lib.pfb_sc_list_bins.restype  = _ct.c_int
        lib.pfb_sc_list_bins.argtypes = [
            _ct.c_void_p, _ct.POINTER(_ct.c_double), _ct.c_int]
        lib.pfb_sc_drain_env.restype  = _ct.c_int
        lib.pfb_sc_drain_env.argtypes = [
            _ct.c_void_p, _ct.c_double,
            _ct.POINTER(_ct.c_double), _ct.POINTER(_ct.c_double), _ct.c_int]
        lib.pfb_sc_peek_env.restype  = _ct.c_int
        lib.pfb_sc_peek_env.argtypes = [
            _ct.c_void_p, _ct.c_double,
            _ct.POINTER(_ct.c_double), _ct.POINTER(_ct.c_double), _ct.c_int]
        lib.pfb_sc_bin_count.restype  = _ct.c_int
        lib.pfb_sc_bin_count.argtypes = [_ct.c_void_p]
        lib.pfb_sc_env_n.restype  = _ct.c_int
        lib.pfb_sc_env_n.argtypes = [_ct.c_void_p, _ct.c_double]
        lib.pfb_sc_mark_evidence.restype  = None
        lib.pfb_sc_mark_evidence.argtypes = [_ct.c_void_p, _ct.c_double]
        lib.pfb_sc_get_snr.restype  = _ct.c_double
        lib.pfb_sc_get_snr.argtypes = [_ct.c_void_p, _ct.c_double]
        lib.pfb_sc_env_drops.restype  = _ct.c_ulonglong
        lib.pfb_sc_env_drops.argtypes = [_ct.c_void_p]
        lib.pfb_sc_bins_peak.restype  = _ct.c_int
        lib.pfb_sc_bins_peak.argtypes = [_ct.c_void_p]
        lib.pfb_sc_set_decoder.restype  = None
        lib.pfb_sc_set_decoder.argtypes = [
            _ct.c_void_p,
            _ct.c_void_p, _ct.c_void_p, _ct.c_void_p, _ct.c_void_p,
            _ct.c_double]
        lib.pfb_sc_decode_ready.restype  = _ct.c_int
        lib.pfb_sc_decode_ready.argtypes = [
            _ct.c_void_p, _ct.c_int,
            _ct.c_void_p, _ct.c_int]
        lib.pfb_sc_n_chan.restype       = _ct.c_int
        lib.pfb_sc_n_chan.argtypes      = [_ct.c_void_p]
        lib.pfb_sc_bin_spacing.restype  = _ct.c_double
        lib.pfb_sc_bin_spacing.argtypes = [_ct.c_void_p]
        lib.pfb_sc_output_rate.restype  = _ct.c_int
        lib.pfb_sc_output_rate.argtypes = [_ct.c_void_p]

        n_sos = sos100.shape[0]
        s100 = np.ascontiguousarray(sos100, dtype=np.float64)
        s200 = np.ascontiguousarray(sos200, dtype=np.float64)
        p100 = s100.ctypes.data_as(_ct.POINTER(_ct.c_double))
        p200 = s200.ctypes.data_as(_ct.POINTER(_ct.c_double))
        h = lib.pfb_sc_create(
            _ct.c_int(sample_rate), _ct.c_double(center_hz),
            _ct.c_int(max_bins),    _ct.c_double(min_snr),
            _ct.c_int(window_samples), _ct.c_int(energy_win),
            _ct.c_double(grid_hz),
            _ct.c_double(band_min_hz), _ct.c_double(band_max_hz),
            p100, _ct.c_int(n_sos), p200)
        if not h:
            log.warning("pfb_sc_create returned NULL")
            return None
        h_void  = _ct.c_void_p(h)
        n_chan  = lib.pfb_sc_n_chan(h_void)
        out_rt  = lib.pfb_sc_output_rate(h_void)
        bsp     = lib.pfb_sc_bin_spacing(h_void)
        log.info("Loaded libpfb_scanner.so (sr=%d center=%.0f Hz "
                 "n_chan=%d bin_spacing=%.2f Hz output_rate=%d Hz max_bins=%d)",
                 sample_rate, center_hz, n_chan, bsp, out_rt, max_bins)
        sc = _ItilaSc(_PFBLibShim(lib), h_void)
        sc.envelope_rate = out_rt
        return sc
    except OSError:
        log.warning("libpfb_scanner.so not found")
        return None


class _ItilaChannel:
    """Streaming Bayesian CW decoder via libitila.so.

    Pipeline per 12kHz PCM block:
      12 kHz real PCM  →  mix at -pitch_hz  →  complex baseband
                       →  IIR Butterworth LPF (100 Hz + 200 Hz paths)
                       →  |z|  →  envelope at 12 kHz
                       →  60:1 block-avg  →  200 Hz envelope

    Accumulates window_sec of envelope, then calls itila_feed (dual-LPF,
    union callsigns).  Emits space-separated callsigns via read().
    """

    def __init__(self, rf_khz, ev_thresh=2.0, window_sec=120.0):
        import ctypes as _ct
        from scipy.signal import butter, sosfilt_zi

        self.rf_khz      = rf_khz
        self.decoded_text  = ''
        self.detected_wpm  = 0

        self._ev_thresh      = ev_thresh
        self._window_samples = int(window_sec * 200)  # samples at 200 Hz
        self._pending        = []

        # Phase-continuous mixing state
        self._phase = 0.0

        # IIR LPF at 12 kHz (applied independently to I and Q after mixing)
        fs_pcm = DECODER_RATE  # 12000 Hz
        self._sos_100 = butter(6, 100.0 / (fs_pcm / 2.0), btype='low', output='sos')
        self._sos_200 = butter(6, 200.0 / (fs_pcm / 2.0), btype='low', output='sos')
        zi_100 = sosfilt_zi(self._sos_100)
        zi_200 = sosfilt_zi(self._sos_200)
        self._zi_100_i = zi_100.copy()
        self._zi_100_q = zi_100.copy()
        self._zi_200_i = zi_200.copy()
        self._zi_200_q = zi_200.copy()

        # Decimation residuals (carry-over between PCM blocks)
        self._res_100 = np.zeros(0, dtype=np.float64)
        self._res_200 = np.zeros(0, dtype=np.float64)

        # Envelope accumulators at 200 Hz
        self._env_100 = []
        self._env_200 = []

        # libitila handles (one per LPF path)
        lib = _get_itila_lib()
        if lib:
            self._h100 = _ct.c_void_p(lib.itila_create(200, 100.0))
            self._h200 = _ct.c_void_p(lib.itila_create(200, 200.0))
        else:
            self._h100 = self._h200 = None
        self._lib = lib

    def feed_pcm(self, pcm_bytes, pitch_hz):
        """Feed 12kHz int16 PCM; mix CW tone at pitch_hz to DC, extract envelope."""
        from scipy.signal import sosfilt

        if not pcm_bytes:
            return

        pcm = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float64)
        n = len(pcm)
        if n == 0:
            return

        # Mix at -pitch_hz to shift CW tone to DC
        phase_inc = -2.0 * np.pi * pitch_hz / DECODER_RATE
        phases = self._phase + np.arange(n, dtype=np.float64) * phase_inc
        self._phase = (phases[-1] + phase_inc) % (2.0 * np.pi)
        mixed_i = pcm * np.cos(phases)
        mixed_q = pcm * np.sin(phases)

        # IIR LPF (100 Hz and 200 Hz paths) — streaming with zi state
        i_100, self._zi_100_i = sosfilt(self._sos_100, mixed_i, zi=self._zi_100_i)
        q_100, self._zi_100_q = sosfilt(self._sos_100, mixed_q, zi=self._zi_100_q)
        i_200, self._zi_200_i = sosfilt(self._sos_200, mixed_i, zi=self._zi_200_i)
        q_200, self._zi_200_q = sosfilt(self._sos_200, mixed_q, zi=self._zi_200_q)

        env_100_12k = np.sqrt(i_100**2 + q_100**2)
        env_200_12k = np.sqrt(i_200**2 + q_200**2)

        # 60:1 block-average decimate 12 kHz → 200 Hz
        for env_12k, res_attr, env_list in (
            (env_100_12k, '_res_100', self._env_100),
            (env_200_12k, '_res_200', self._env_200),
        ):
            env_all = np.concatenate([getattr(self, res_attr), env_12k])
            n_dec = (len(env_all) // 60) * 60
            setattr(self, res_attr, env_all[n_dec:])
            if n_dec > 0:
                env_list.extend(env_all[:n_dec].reshape(-1, 60).mean(axis=1).tolist())

        # Decode any complete windows
        while len(self._env_100) >= self._window_samples:
            self._decode_window()

    def _decode_window(self):
        import ctypes as _ct
        lib = self._lib
        if not lib:
            return

        env100 = np.array(self._env_100[:self._window_samples], dtype=np.float64)
        env200 = np.array(self._env_200[:self._window_samples], dtype=np.float64)
        self._env_100 = self._env_100[self._window_samples:]
        self._env_200 = self._env_200[self._window_samples:]

        seen = set()
        for h, env in ((self._h100, env100), (self._h200, env200)):
            if h is None or h.value is None:
                continue
            n = len(env)
            env_c = np.ascontiguousarray(env, dtype=np.float64)
            ptr = env_c.ctypes.data_as(_ct.POINTER(_ct.c_double))
            result = lib.itila_feed(h, ptr, _ct.c_int(n),
                                    _ct.c_double(self.rf_khz),
                                    _ct.c_double(self._ev_thresh))
            raw = result.decode('ascii', errors='replace').strip() if result else ''
            log.debug("ITILA window %.1f kHz: thresh=%.1f raw=%r", self.rf_khz, self._ev_thresh, raw[:80])
            if raw:
                wpm = int(round(lib.itila_get_wpm(h)))
                call = _itila_extract_cq_call(raw)
                if call and call not in seen:
                    seen.add(call)
                    self._pending.append(f'CQ {call} ')
                    if wpm > 0:
                        self.detected_wpm = wpm
                    log.info("ITILA %.1f kHz: %s %d WPM (from: %s)", self.rf_khz, call, wpm, raw[:60])

    def read(self):
        if not self._pending:
            return ''
        text = ''.join(self._pending)
        self._pending = []
        return text

    def kill(self):
        lib = self._lib
        if lib:
            if self._h100 and self._h100.value:
                lib.itila_free(self._h100)
                self._h100 = None
            if self._h200 and self._h200.value:
                lib.itila_free(self._h200)
                self._h200 = None


# ---------------------------------------------------------------------------
# _ItilaScanner — band-wide ITILA channelizer (FFT energy scan)
# ---------------------------------------------------------------------------

BIN_IDLE_WINDOWS = 2.5   # a C worker's bin with no window for this many window lengths has ended


class _ItilaScanner:
    """Band-wide ITILA channelizer — thin Python wrapper over libitila_scanner.so.

    The full pipeline (FFT energy scan, bin spawn, mix+decimate+IIR+envelope,
    200 Hz accumulation) runs in C.  Python only calls itila_feed() on ready
    windows and routes spots.

    Pipeline per bin per block (C):
      192/96/48 kHz IQ → FFT scan → spawn → mix DC → 16/8/4:1 → IIR 100/200 Hz
                → |z| → 60:1 → 200 Hz accum → window ready
    Python:
      window ready → itila_feed() → callsign → collect()
    """

    def __init__(self, sample_rate, center_khz, ev_thresh=2.0,
                 window_sec=120.0, min_snr=12.0,
                 band_min_khz=0.0, band_max_khz=99999.0,
                 max_bins=80, use_pfb=False, valid_calls=None,
                 enable_caller_spotting=True,
                 gate_timing_cost=False, timing_cost_max=30.0, role=None):
        self._role = role                                   # None: the process's cw_decoder; "itila3" or "dcw" (_get_itila_scanner)
        self._it3 = (role == 'itila3') if role else bool(_itila3_mode)
        self.valid_calls = valid_calls or set()
        self.enable_caller_spotting = bool(enable_caller_spotting)
        # ggmorse-inspired confidence gate on segmentation quality
        # (added 2026-05-14). Off by default; flip on to drop calls whose
        # ITILA timing-cost exceeds timing_cost_max. Validated against
        # B1_seg2: cost <= 30 = zero in-key loss, kills ~11% of garbage
        # incl. structural 3-char M5M-class. Always logged regardless of
        # the gate flag so we can observe distributions in production.
        self.gate_timing_cost = bool(gate_timing_cost)
        self.timing_cost_max  = float(timing_cost_max)
        from scipy.signal import butter
        self.ev_thresh       = ev_thresh
        self._window_sec     = window_sec
        self._use_pfb        = bool(use_pfb)

        # Envelope rate: 200 Hz for the per-bin FIR scanner; PFB output rate
        # otherwise (with current params: 192000*2/2048 = 187 Hz).  Window is
        # always window_sec long in seconds, just sized in actual samples.
        self._envelope_rate  = (_pfb_output_rate(sample_rate) if self._use_pfb
                                else 200)
        self._window_samples = int(window_sec * self._envelope_rate)

        fs_pcm = DECODER_RATE  # 12000 Hz
        sos_100 = butter(6, 100.0 / (fs_pcm / 2.0), btype='low', output='sos')
        sos_200 = butter(6, 200.0 / (fs_pcm / 2.0), btype='low', output='sos')

        # f_hz -> {h100, h200, pending} — itila decoder handles per bin
        self._bins = {}
        self._closed = []   # Gated Rule: bins closed since the last collect()

        loader = _get_pfb_scanner if self._use_pfb else _get_itila_scanner
        # Per-bin scanner keeps its 50 Hz grid.  PFB scanner uses 50 Hz too;
        # the per-bin fine-tune NCO mix snaps the residual offset out, so
        # we don't lose resolution by spawning at sub-bin frequencies.
        grid_hz = 50.0
        self._sc = loader(
            sample_rate, center_khz * 1000.0, max_bins, min_snr,
            self._window_samples, 4096,
            grid_hz,
            band_min_khz * 1000.0, band_max_khz * 1000.0,
            sos_100.astype(np.float64), sos_200.astype(np.float64),
            **({'role': role} if role and not self._use_pfb else {}),
        )

        # Set up C decode loop — decoder handles managed by scanner
        import ctypes as _ct
        if self._it3:
            self._c_decode = bool(self._sc)
            if self._c_decode:
                self._decode_results = (_ct.c_char * (RESULT_SIZE * 128))()
            if self._c_decode and _itila3_notch:
                # Phase 4b: keep FT8 / notched digital sub-bands from spawning CW bins
                try:
                    from spot_rule2 import read_notched, rule_file
                    npath = rule_file(os.path.dirname(_config_path or '.'), 'NotchedFreqs.txt',
                                      os.path.dirname(os.path.abspath(__file__)))
                    if npath.exists():
                        for lo_khz, hi_khz in read_notched(npath):
                            if hi_khz < band_min_khz or lo_khz > band_max_khz:
                                continue
                            lo_hz = lo_khz * 1000.0 - (500.0 if lo_khz == hi_khz else 0.0)
                            hi_hz = hi_khz * 1000.0 + (500.0 if lo_khz == hi_khz else 0.0)
                            self._sc.exclude(lo_hz, hi_hz, 1e9)
                except Exception as e:
                    log.warning("itila3: NotchedFreqs.txt not applied: %s", e)
        else:
            itila_lib = _get_itila_lib(getattr(self, '_role', None))
            if self._sc and itila_lib:
                self._sc._lib.itila_sc_set_decoder(
                    self._sc._h,
                    _ct.cast(itila_lib.itila_create, _ct.c_void_p),
                    _ct.cast(itila_lib.itila_feed, _ct.c_void_p),
                    _ct.cast(itila_lib.itila_free, _ct.c_void_p),
                    _ct.cast(itila_lib.itila_get_wpm, _ct.c_void_p),
                    _ct.c_double(ev_thresh))
                # Optional cost fn: tolerate older libitila_scanner.so
                # (decode_ready falls back to sentinel cost=999.0 if not set).
                if hasattr(self._sc._lib, 'itila_sc_set_cost_fn'):
                    self._sc._lib.itila_sc_set_cost_fn(
                        self._sc._h,
                        _ct.cast(itila_lib.itila_get_last_cost, _ct.c_void_p))
                if _snr_decoder and hasattr(self._sc._lib, 'itila_sc_set_decoder_pow') and hasattr(itila_lib, 'itila_feed_pow'):
                    self._sc._lib.itila_sc_set_decoder_pow(      # itila2_snr_decoder on the C decode loop
                        self._sc._h,
                        _ct.cast(itila_lib.itila_feed_pow, _ct.c_void_p),
                        _ct.cast(itila_lib.itila_get_mark_power, _ct.c_void_p))
                    if hasattr(self._sc._lib, 'itila_sc_set_word_pow') and hasattr(itila_lib, 'itila2_get_word_pow'):
                        self._sc._lib.itila_sc_set_word_pow.restype = None     # each word's own SNR (gate 7's levels)
                        self._sc._lib.itila_sc_set_word_pow.argtypes = [_ct.c_void_p, _ct.c_void_p]
                        self._sc._lib.itila_sc_set_word_pow(self._sc._h, _ct.cast(itila_lib.itila2_get_word_pow, _ct.c_void_p))
                self._c_decode = True
                # Pre-allocate result buffer for C decode loop
                self._decode_results = (_ct.c_char * (RESULT_SIZE * 128))()   # ScDecodeResult, see RESULT_SIZE
            else:
                self._c_decode = False

    def _ensure_bin_handles(self, f_hz):
        """Create itila decoder handles for a C-spawned bin if not yet tracked."""
        if f_hz in self._bins:
            return
        import ctypes as _ct
        lib = _get_itila_lib(getattr(self, '_role', None))
        h100 = h200 = None
        if lib:
            rate = self._envelope_rate
            h100 = _ct.c_void_p(lib.itila_create(rate, 100.0))
            h200 = _ct.c_void_p(lib.itila_create(rate, 200.0))
        self._bins[f_hz] = {
            'h100': h100, 'h200': h200, 'pending': [], 'wpm': 0, 'snr': 0.0,
            'text_buf': '',       # rolling accumulated raw decode text
            'spotted': set(),     # calls already spotted on this bin
            'last_cq_time': 0.0,  # wall time of last CQ trigger on this bin
            'window_id_next': 0,  # monotonic counter for SpotIntent.window_id
            'bin_seq': _new_bin_seq(f_hz),
        }
        log.info("ITILA scanner: spawned %.1f kHz", f_hz / 1000.0)

    def feed_iq(self, i_arr, q_arr):
        if not self._sc:
            return
        i_c = np.ascontiguousarray(i_arr, dtype=np.float64)
        q_c = np.ascontiguousarray(q_arr, dtype=np.float64)
        self._sc.feed_iq(i_c, q_c)
        if _file_c_decode and getattr(self, '_c_decode', False):
            self._decode_c_file()
        else:
            self._process_ready()

    def _decode_c_file(self):
        """itila_file_c_decode: the ready windows decoded in C, routed as the live poll routes them."""
        import ctypes as _ct
        if not hasattr(self, '_c_file_buf'):
            self._c_file_buf = _ct.create_string_buffer(RESULT_SIZE * 256)
        n = self._sc._lib.itila_sc_decode_ready(self._sc._h, _ct.c_int(self._window_samples),
                                                self._c_file_buf, _ct.c_int(256))
        _route_c_results(self._c_file_buf, n, [self], self.valid_calls, next(_window_seq), _file_audio_t)
        _chorus_sweep([self], _file_audio_t)

    def _process_ready(self, parallel=True):
        """Sync bin handles with C scanner and decode any ready windows.
        parallel=False when another thread may feed this scanner meanwhile
        (drain_env and env_n do not take the scanner lock)."""
        if not self._sc:
            return
        if getattr(self, '_it3', _itila3_mode):
            import ctypes as _ct
            if not hasattr(self, '_c_file_buf'):
                self._c_file_buf = _ct.create_string_buffer(RESULT_SIZE * 256)
            n = self._sc._lib.itila_sc_decode_ready(
                self._sc._h, _ct.c_int(self._window_samples),
                self._c_file_buf, _ct.c_int(256))
            if n > 0:
                now = _file_audio_t if _file_audio_t > 0.0 else time.time()
                _route_c_results(self._c_file_buf, n, [self], self.valid_calls,
                                 next(_window_seq), now)
            return
        _dcw_stream_poll([self], _file_audio_t or time.time())
        active_hz = self._sc.list_bins()
        ages = self._sc.bin_ages() or {}
        for f_hz in active_hz:
            # Evicted and respawned at the same frequency since the last look:
            # the old handles hold the old bin's decoder state.
            st = self._bins.get(f_hz)
            if st is not None and f_hz in ages and ages[f_hz] < st.get('age', 0):
                self._free_bin_handles(f_hz)
            self._ensure_bin_handles(f_hz)
            if f_hz in ages:
                self._bins[f_hz]['age'] = ages[f_hz]
        for f_hz in list(self._bins):
            if f_hz not in active_hz:
                self._free_bin_handles(f_hz)

        ready = self._sc.ready_bins()
        if parallel and _itila_decode_threads > 1:
            # Feed bins in parallel, then post in the serial order so logs and
            # spots come out the same as the serial loop.
            ready = [f for f in ready if f in self._bins]
            if not getattr(self, '_decode_pool', None):
                import concurrent.futures as _cf
                self._decode_pool = _cf.ThreadPoolExecutor(max_workers=_itila_decode_threads,
                                                           thread_name_prefix='itila')
            for f_hz, wins in zip(ready, self._decode_pool.map(self._decode_bin_windows, ready)):
                for win in wins:
                    self._decode_post(f_hz, self._bins[f_hz], win)
            return
        for f_hz in ready:
            st = self._bins.get(f_hz)
            if st is None:
                continue
            n_env = self._sc.env_n(f_hz)
            while n_env >= self._window_samples:
                self._decode_bin(f_hz, st)
                n_env = self._sc.env_n(f_hz)

    def _decode_bin_windows(self, f_hz):
        """Worker task: every ready window of one bin, fed in order."""
        st = self._bins[f_hz]
        wins = []
        try:
            while self._sc.env_n(f_hz) >= self._window_samples:
                win = self._decode_feed(f_hz, st)
                if win is None:
                    break
                wins.append(win)
        except Exception:
            # Keep what this bin already decoded; other bins post normally.
            log.exception("ITILA decode %.1f kHz failed", f_hz / 1000.0)
        return wins

    def _decode_bin(self, f_hz, st):
        win = self._decode_feed(f_hz, st)
        if win is not None:
            self._decode_post(f_hz, st, win)

    def _decode_feed(self, f_hz, st):
        """Drain one window of a bin and run its itila_feed calls.  C work only, so
        separate bins can run on worker threads (see _select_decode_threads)."""
        import ctypes as _ct
        lib = _get_itila_lib(getattr(self, '_role', None))
        if not lib or not self._sc:
            return None

        env100 = np.empty(self._window_samples, dtype=np.float64)
        env200 = np.empty(self._window_samples, dtype=np.float64)
        pows = None
        if _snr_decoder and hasattr(self._sc._lib, 'itila_sc_drain_env_pow') and hasattr(lib, 'itila_feed_pow'):
            pows = (np.empty(self._window_samples, dtype=np.float64), np.empty(self._window_samples, dtype=np.float64))
            n_drained, n0 = self._sc.drain_env_pow(f_hz, env100, env200, pows[0], pows[1], self._window_samples)
            if n_drained < 0:
                pows = None
        if pows is None:
            n_drained = self._sc.drain_env(f_hz, env100, env200, self._window_samples)
        if n_drained < self._window_samples:
            return None

        f_khz = f_hz / 1000.0
        snr = self._sc._lib.itila_sc_get_snr(self._sc._h, _ct.c_double(f_hz))
        dcw4 = getattr(self._sc, 'dcw4', _dcw4_on)   # this scanner's DeepCW mode, not the last one opened's
        if dcw4:
            dtext, dwdb, dwpm = self._dcw4_take(f_hz)
            if dcw4 == 1:                      # cw_decoder deepcw: the window's text is DeepCW's words since the last
                return snr, ([(dtext, 0.10, dwpm, None, dwdb)] if dtext else [])
            if dtext:                          # deepcw_compare: logged beside itila2's text, which the rule takes
                log.info("DCW4 raw %.1f kHz%s: %r", f_khz, _raw_wdb(dwdb), dtext[:400])
                if _chorus:                    # chorus: DeepCW's window goes to its own rule (_decode_post)
                    st['dcw_pending'] = (dtext, dwdb, dwpm)
        decoded = []
        for wide, h, env in ((0, st['h100'], env100), (1, st['h200'], env200)):
            if h is None or h.value is None:
                continue
            env_c = np.ascontiguousarray(env[:n_drained], dtype=np.float64)
            ptr = env_c.ctypes.data_as(_ct.POINTER(_ct.c_double))
            if pows is not None:
                pw = pows[wide][:n_drained].ctypes.data_as(_ct.POINTER(_ct.c_double))
                result = lib.itila_feed_pow(h, ptr, pw, _ct.c_int(n_drained),
                                            _ct.c_double(f_khz), _ct.c_double(self.ev_thresh))
            else:
                result = lib.itila_feed(h, ptr, _ct.c_int(n_drained),
                                        _ct.c_double(f_khz),
                                        _ct.c_double(self.ev_thresh))
            raw = result.decode('ascii', errors='replace').strip() if result else ''
            if not raw:
                decoded.append(('', None, None, None, None))   # the GUI shows this path decoded nothing
            else:
                dsnr = None       # itila2_snr_decoder: this path's own reading
                wdb = None        # each word's own SNR (itila2_get_word_pow), in the text's order
                if pows is not None:
                    dsnr = self._sc._lib.itila_sc_snr_from_power(lib.itila_get_mark_power(h), n0, wide)
                    dsnr = dsnr if np.isfinite(dsnr) else None
                    if hasattr(lib, 'itila2_get_word_pow'):
                        lib.itila2_get_word_pow.restype = _ct.c_int
                        lib.itila2_get_word_pow.argtypes = [_ct.c_void_p, _ct.POINTER(_ct.c_double), _ct.c_int]
                        wp = (_ct.c_double * 64)()
                        nw = lib.itila2_get_word_pow(h, wp, 64)
                        wdb = [self._sc._lib.itila_sc_snr_from_power(wp[i], n0, wide) for i in range(min(nw, WORD_SNR_MAX))]
                        wdb = [round(x) if np.isfinite(x) else None for x in wdb] if nw <= WORD_SNR_MAX else None
                decoded.append((raw, lib.itila_get_last_cost(h), lib.itila_get_wpm(h), dsnr, wdb))
        if pows is not None:      # itila2_snr_decoder: a path without a reading takes the other path's
            other = next((d[3] for d in reversed(decoded) if d[3] is not None), None)
            decoded = [(r, c, w, d if d is not None else other, wd) for r, c, w, d, wd in decoded]
        return snr, decoded

    def _dcw4_take(self, f_hz):
        """DeepCW's words at this bin since the last window: (text, each word's level or None, WPM)."""
        import ctypes as _ct
        buf = _ct.create_string_buffer(4096)
        lev = _ct.create_string_buffer(256)
        nlev = _ct.c_int(0)
        n = self._sc._lib.itila_sc_dcw4_take(self._sc._h, _ct.c_double(f_hz), buf, 4096, lev, 256, _ct.byref(nlev))
        text = buf.value.decode('ascii', errors='replace').strip() if n > 0 else ''
        wdb = None
        if text and 0 < nlev.value <= WORD_SNR_MAX and nlev.value == len(text.split()):
            wdb = [None if b == 128 else (b - 256 if b > 127 else b) for b in lev.raw[:nlev.value]]
        wpm = self._sc._lib.itila_sc_dcw4_wpm(self._sc._h, _ct.c_double(f_hz)) if text else 0
        return text, wdb, wpm

    def _decode_post(self, f_hz, st, win):
        """Log, extract and queue spots for one decoded window (main thread)."""
        import ctypes as _ct
        snr, decoded = win
        f_khz = f_hz / 1000.0
        if snr > 0:
            st['snr'] = snr
        now = time.time()
        window_key = next(_window_seq)

        if _chorus and _callev_preset:
            _callev_feed(self, f_hz, st, _file_audio_t or now)
        if _chorus and _spot_rule_on and st.get('dcw_pending'):
            dtext, dwdb, dwpm = st.pop('dcw_pending')
            _emit_window(st, f_khz, dtext, dwpm or st.get('wpm', 0), next(_window_seq), 0.10, dwdb, decoder='deepcw')
        texts = any(r for r, _, _, _, _ in decoded)
        for raw, cost, wpm_est, dsnr, wdb in decoded:
            if not raw:   # a path with nothing decoded: the GUI's line for it, when the other path has text
                if _gui_feed and texts:
                    _gui_feed.publish_window(f_khz, '', None, None, None)
                continue
            if _snr_decoder:
                st['snr500'] = dsnr      # reported by the spot; st['snr'] (the scanner's) ranks the copies
            log.info("ITILA raw %.1f kHz cost=%.2f%s%s: %r", f_khz, cost,
                     _raw_snr(st.get('snr', snr), st.get('snr500') if _snr_decoder else None),
                     _raw_wdb(wdb), raw[:400])
            if _gui_feed:
                _gui_feed.publish_window(f_khz, raw, wpm_est, dsnr if _snr_decoder else snr, cost)
            # Timing-cost gate (off by default).  Drops the whole decode
            # window's call extraction when segmentation quality is too low;
            # logs the suppression with cost so we can tune the threshold
            # against production data.
            if self.gate_timing_cost and cost > self.timing_cost_max:
                log.info("ITILA cost-gate %.1f kHz: dropped raw (cost=%.2f > %.2f)",
                         f_khz, cost, self.timing_cost_max)
                continue
            wpm = int(round(wpm_est))
            if wpm > 0:
                st['wpm'] = wpm

            # Accumulate raw text in rolling buffer (last 512 chars)
            st['text_buf'] = (st['text_buf'] + ' ' + raw)[-512:]

            # Check for CQ trigger in this window's raw text
            if CQ_PATTERNS.search(raw):
                st['last_cq_time'] = now

            if _spot_rule_on:
                if _bin_liveness and self._sc and _copies_known_runner(raw, self.valid_calls):
                    self._sc._lib.itila_sc_mark_evidence(self._sc._h, _ct.c_double(f_hz))
                _emit_window(st, f_khz, raw, wpm, window_key, cost, wdb)
                continue

            # Path 1: direct extraction from this window (standard)
            call = _itila_extract_cq_call(raw, self.valid_calls)
            if call and call not in st['spotted']:
                st['spotted'].add(call)
                _emit_intent(st, f_khz, call, wpm, is_runner=True, raw_text=raw)
                log.info("ITILA scan %.1f kHz: %s %d WPM (raw: %s)", f_khz, call, wpm, raw[:60])
                if self._sc:
                    self._sc._lib.itila_sc_mark_evidence(
                        self._sc._h, _ct.c_double(f_hz))

            # Path 2: context extraction — if CQ was seen on this bin
            # recently, extract callsigns from the accumulated buffer.
            # Two modes (controlled by enable_caller_spotting):
            #   true  → c042491 behavior: extract callers AND runner
            #           (74% → 91% recall vs CW Skimmer benchmark)
            #   false → runner-only via _itila_extract_cq_call (precision-
            #           focused; emits 1 spot per pile-up not N)
            elif now - st['last_cq_time'] < 120.0:
                if self.enable_caller_spotting:
                    calls_in_raw = _itila_extract_all_calls(st['text_buf'])
                    for c in calls_in_raw:
                        if c not in st['spotted']:
                            st['spotted'].add(c)
                            _emit_intent(st, f_khz, c, wpm, is_runner=False, raw_text=raw)
                            log.info("ITILA context %.1f kHz: %s %d WPM (CQ %ds ago, all)",
                                     f_khz, c, wpm, int(now - st['last_cq_time']))
                            if self._sc:
                                self._sc._lib.itila_sc_mark_evidence(
                                    self._sc._h, _ct.c_double(f_hz))
                else:
                    call = _itila_extract_cq_call(st['text_buf'], self.valid_calls)
                    if call and call not in st['spotted']:
                        st['spotted'].add(call)
                        _emit_intent(st, f_khz, call, wpm, is_runner=True, raw_text=raw)
                        log.info("ITILA context %.1f kHz: %s %d WPM (CQ %ds ago, runner)",
                                 f_khz, call, wpm, int(now - st['last_cq_time']))
                        if self._sc:
                            self._sc._lib.itila_sc_mark_evidence(
                                self._sc._h, _ct.c_double(f_hz))

    def _process_ready_c(self):
        """C decode loop — all bin iteration + decode happens in C."""
        import ctypes as _ct
        if not self._sc or not getattr(self, '_c_decode', False):
            return
        max_results = 128
        result_size = RESULT_SIZE      # ScDecodeResult
        buf = _ct.create_string_buffer(result_size * max_results)
        n = self._sc._lib.itila_sc_decode_ready(
            self._sc._h, _ct.c_int(self._window_samples),
            buf, _ct.c_int(max_results))

        now = time.time()
        self._c_batch = next(_window_seq)
        for i in range(n):
            offset = i * result_size
            f_hz = _ct.c_double.from_buffer(buf, offset).value
            snr = _ct.c_double.from_buffer(buf, offset + 8).value
            wpm = _ct.c_int.from_buffer(buf, offset + 16).value
            # text occupies bytes 24..279; cost is the trailing double at 280.
            raw = buf[offset + 24:offset + 280].split(b'\0')[0].decode('ascii', errors='replace')
            cost = _ct.c_double.from_buffer(buf, offset + 280).value
            words = _result_words(buf, offset)

            if not raw:
                continue
            f_khz = f_hz / 1000.0
            log.info("ITILA raw %.1f kHz cost=%.2f%s%s: %r", f_khz, cost, _raw_snr(snr, None), _raw_wdb(words),
                     raw[:400])
            if _gui_feed:
                _gui_feed.publish_window(f_khz, raw, wpm, snr, cost)
            if self.gate_timing_cost and cost > self.timing_cost_max:
                log.info("ITILA cost-gate %.1f kHz: dropped raw (cost=%.2f > %.2f)",
                         f_khz, cost, self.timing_cost_max)
                continue

            # Ensure Python bin state exists for ticker tape
            if f_hz not in self._bins:
                self._bins[f_hz] = {
                    'h100': None, 'h200': None, 'pending': [], 'wpm': 0, 'snr': 0.0,
                    'text_buf': '', 'spotted': set(), 'last_cq_time': 0.0,
                    'window_id_next': 0, 'bin_seq': _new_bin_seq(f_hz),
                }
            st = self._bins[f_hz]
            st['snr'] = snr
            if wpm > 0:
                st['wpm'] = wpm

            # Ticker tape: accumulate text
            st['text_buf'] = (st['text_buf'] + ' ' + raw)[-512:]
            if CQ_PATTERNS.search(raw):
                st['last_cq_time'] = now

            if _spot_rule_on:
                if _bin_liveness and self._sc and _copies_known_runner(raw, self.valid_calls):
                    self._sc._lib.itila_sc_mark_evidence(self._sc._h, _ct.c_double(f_hz))
                _emit_window(st, f_khz, raw, wpm, self._c_batch, cost, words)
                continue

            # Path 1: direct CQ extraction
            call = _itila_extract_cq_call(raw, self.valid_calls)
            if call and call not in st['spotted']:
                st['spotted'].add(call)
                _emit_intent(st, f_khz, call, wpm, is_runner=True, raw_text=raw)
                log.info("ITILA scan %.1f kHz: %s %d WPM (raw: %s)", f_khz, call, wpm, raw[:60])
                if self._sc:
                    self._sc._lib.itila_sc_mark_evidence(
                        self._sc._h, _ct.c_double(f_hz))
            # Path 2: context extraction — see Python path above for the
            # caller-vs-runner-only mode flag (enable_caller_spotting).
            elif now - st['last_cq_time'] < 120.0:
                if self.enable_caller_spotting:
                    calls_in_raw = _itila_extract_all_calls(st['text_buf'])
                    for c in calls_in_raw:
                        if c not in st['spotted']:
                            st['spotted'].add(c)
                            _emit_intent(st, f_khz, c, wpm, is_runner=False, raw_text=raw)
                            log.info("ITILA context %.1f kHz: %s %d WPM (CQ %ds ago, all)",
                                     f_khz, c, wpm, int(now - st['last_cq_time']))
                            if self._sc:
                                self._sc._lib.itila_sc_mark_evidence(
                                    self._sc._h, _ct.c_double(f_hz))
                else:
                    call = _itila_extract_cq_call(st['text_buf'], self.valid_calls)
                    if call and call not in st['spotted']:
                        st['spotted'].add(call)
                        _emit_intent(st, f_khz, call, wpm, is_runner=True, raw_text=raw)
                        log.info("ITILA context %.1f kHz: %s %d WPM (CQ %ds ago, runner)",
                                 f_khz, call, wpm, int(now - st['last_cq_time']))
                        if self._sc:
                            self._sc._lib.itila_sc_mark_evidence(
                                self._sc._h, _ct.c_double(f_hz))
        _chorus_sweep([self], now)

    def collect(self):
        """Returns list of SpotIntent records, one per ready window-extraction.

        Each pending entry is a structured SpotIntent built by _emit_intent
        when Path 1 or Path 2 extracts a callsign.  Replaces the previous
        synthetic 'CQ <call> ' string IPC — eliminates the re-parsing
        ambiguity that caused the K0TG/N4BA-class bugs, and carries the
        runner/caller distinction directly via intent.is_runner.

        Caller (InstanceManager.collect_all) is responsible for dispatching
        these to tracker.process_intent() rather than tracker.process().
        """
        results = []
        # Gated Rule: a C worker's bin says nothing when it ends; one that has sent no window for
        # 2.5 windows has ended in C, so its buffer goes (the Python scanner frees its own)
        idle = (_file_audio_t if (_file_c_decode or _file_audio_t > 0.0) else time.time()) - BIN_IDLE_WINDOWS * self._window_sec
        for f_hz in [f for f, st in self._bins.items() if _gates_on and st.get('c_seen', idle) < idle]:
            self._free_bin_handles(f_hz)
        for f_hz, st in self._bins.items():
            if not st['pending']:
                continue
            pending = st['pending']
            st['pending'] = []
            results.extend(pending)
        results.extend(self._closed)
        self._closed = []
        return results

    def _free_bin_handles(self, f_hz):
        st = self._bins.pop(f_hz, None)
        if not st:
            return
        if st.get('bin_seq'):
            if _DUMP_WINDOWS:
                log.info("ITILA bin %d close %.1f kHz", st['bin_seq'], f_hz / 1000.0)
            self._closed.append(SpotIntent(call='', freq_khz=f_hz / 1000.0, snr_db=0.0, wpm=0,
                                           is_runner=False, bin_seq=st['bin_seq'], closed=True))
        if st['h100'] or st['h200']:
            lib = _get_itila_lib(getattr(self, '_role', None))
            if lib:
                for h in (st['h100'], st['h200']):
                    if h and h.value:
                        lib.itila_free(h)

    def kill(self):
        if getattr(self, '_decode_pool', None):
            self._decode_pool.shutdown(wait=True)
            self._decode_pool = None
        for f_hz in list(self._bins.keys()):
            self._free_bin_handles(f_hz)
        if self._sc:
            self._sc.free()
            self._sc = None


# ---------------------------------------------------------------------------
# libcw_dispatcher.so — batched parallel uhsdr fan-out
# ---------------------------------------------------------------------------
# One shared pool is created lazily the first time a _DispDecoder is spawned.
# Each _DispDecoder registers a channel in the pool and stashes its feed PCM
# into a per-instance buffer. Once per IQ block, InstanceManager.feed_all_iq
# calls _dispatcher_flush() which builds a contiguous (N, n_samples) int16
# batch and issues a single cw_disp_feed_batch call — the feed runs across
# all N channels in C++ with OpenMP, releasing the Python GIL for the whole
# fanout. Drained text is routed back into each _DispDecoder's pending buffer.

_cw_disp_lib = None
_cw_disp_handle = None        # opaque pool handle
_cw_disp_max_channels = 4096  # overridable via config
_dispatcher_instances = {}    # channel_id -> _DispDecoder (drain routing)


def _get_cw_dispatcher_lib():
    global _cw_disp_lib
    if _cw_disp_lib is not None:
        return _cw_disp_lib
    import ctypes as _ct
    try:
        _cw_disp_lib = _ct.CDLL('./libcw_dispatcher.so')
    except OSError:
        log.warning("libcw_dispatcher.so not found — dispatcher path disabled")
        _cw_disp_lib = False  # sentinel: tried and failed
        return None

    _cw_disp_lib.cw_disp_create.restype  = _ct.c_void_p
    _cw_disp_lib.cw_disp_create.argtypes = [_ct.c_int]
    _cw_disp_lib.cw_disp_destroy.restype  = None
    _cw_disp_lib.cw_disp_destroy.argtypes = [_ct.c_void_p]
    _cw_disp_lib.cw_disp_add_channel.restype  = _ct.c_int
    _cw_disp_lib.cw_disp_add_channel.argtypes = [
        _ct.c_void_p, _ct.c_float, _ct.c_float, _ct.c_int,
        _ct.c_float, _ct.c_float]
    _cw_disp_lib.cw_disp_remove_channel.restype  = None
    _cw_disp_lib.cw_disp_remove_channel.argtypes = [_ct.c_void_p, _ct.c_int]
    _cw_disp_lib.cw_disp_channel_count.restype  = _ct.c_int
    _cw_disp_lib.cw_disp_channel_count.argtypes = [_ct.c_void_p]
    _cw_disp_lib.cw_disp_feed_batch.restype  = _ct.c_int
    _cw_disp_lib.cw_disp_feed_batch.argtypes = [
        _ct.c_void_p,
        _ct.POINTER(_ct.c_int), _ct.c_int,
        _ct.POINTER(_ct.c_int16), _ct.c_int]
    _cw_disp_lib.cw_disp_drain.restype  = _ct.c_int
    _cw_disp_lib.cw_disp_drain.argtypes = [_ct.c_void_p, _ct.c_void_p, _ct.c_int]
    _cw_disp_lib.cw_disp_get_wpm.restype  = _ct.c_int
    _cw_disp_lib.cw_disp_get_wpm.argtypes = [_ct.c_void_p, _ct.c_int]

    # v2 PFB-fed entry points (added in cw_dispatcher v2). Optional — if the
    # library was built without them, these signature setups simply fail
    # silently and the v2 code path falls back.
    try:
        _cw_disp_lib.cw_disp_init_pfb.restype  = _ct.c_int
        _cw_disp_lib.cw_disp_init_pfb.argtypes = [
            _ct.c_void_p, _ct.c_int, _ct.c_int, _ct.c_int, _ct.c_int]
        _cw_disp_lib.cw_disp_add_pfb_channel.restype  = _ct.c_int
        _cw_disp_lib.cw_disp_add_pfb_channel.argtypes = [
            _ct.c_void_p, _ct.c_float, _ct.c_float, _ct.c_float,
            _ct.c_int, _ct.c_float, _ct.c_float]
        _cw_disp_lib.cw_disp_feed_iq.restype  = _ct.c_int
        _cw_disp_lib.cw_disp_feed_iq.argtypes = [
            _ct.c_void_p,
            _ct.POINTER(_ct.c_float), _ct.POINTER(_ct.c_float), _ct.c_int]
        _cw_disp_lib.cw_disp_get_channel_audio.restype  = _ct.c_int
        _cw_disp_lib.cw_disp_get_channel_audio.argtypes = [
            _ct.c_void_p, _ct.c_int, _ct.POINTER(_ct.c_int16), _ct.c_int]
    except AttributeError:
        log.warning("libcw_dispatcher.so missing v2 PFB symbols — v2 path disabled")

    # v3 bmorse entry points. Same fallback pattern.
    try:
        _cw_disp_lib.cw_disp_set_bmorse_fir.restype  = _ct.c_int
        _cw_disp_lib.cw_disp_set_bmorse_fir.argtypes = [
            _ct.c_void_p, _ct.POINTER(_ct.c_float), _ct.c_int]
        _cw_disp_lib.cw_disp_add_pfb_bmorse_channel.restype  = _ct.c_int
        _cw_disp_lib.cw_disp_add_pfb_bmorse_channel.argtypes = [
            _ct.c_void_p, _ct.c_float, _ct.c_float, _ct.c_float,
            _ct.c_int, _ct.c_float, _ct.c_float]
        _cw_disp_lib.cw_disp_set_bmorse_fir_narrow.restype  = _ct.c_int
        _cw_disp_lib.cw_disp_set_bmorse_fir_narrow.argtypes = [
            _ct.c_void_p, _ct.POINTER(_ct.c_float), _ct.c_int, _ct.c_int]
    except AttributeError:
        log.warning("libcw_dispatcher.so missing v3 bmorse symbols — bmorse-in-dispatcher disabled")

    log.info("Loaded libcw_dispatcher.so (parallel uhsdr fan-out)")
    return _cw_disp_lib


class _CWDecodedRecord:
    """Mirror of struct cw_decoded_record_t in cw_dispatcher.h."""
    # Declared lazily so ctypes isn't needed at module load.
    _ct_struct = None

    @classmethod
    def struct(cls):
        if cls._ct_struct is None:
            import ctypes as _ct
            class S(_ct.Structure):
                _fields_ = [
                    ('channel_id', _ct.c_int),
                    ('rf_khz',     _ct.c_float),
                    ('snr_db',     _ct.c_float),
                    ('wpm',        _ct.c_int),
                    ('text_len',   _ct.c_int),
                    ('text',       _ct.c_char * 256),
                ]
            cls._ct_struct = S
        return cls._ct_struct


def _get_cw_dispatcher_handle():
    """Return the process-wide dispatcher handle, creating it on first use."""
    global _cw_disp_handle
    if _cw_disp_handle is not None:
        return _cw_disp_handle
    lib = _get_cw_dispatcher_lib()
    if not lib:
        return None
    _cw_disp_handle = lib.cw_disp_create(_cw_disp_max_channels)
    if not _cw_disp_handle:
        log.error("cw_disp_create failed for max_channels=%d", _cw_disp_max_channels)
        return None
    log.info("Created cw_dispatcher pool (max_channels=%d)", _cw_disp_max_channels)
    return _cw_disp_handle


def _set_dispatcher_max_channels(n):
    """Called by InstanceManager before first decoder is spawned."""
    global _cw_disp_max_channels
    _cw_disp_max_channels = max(16, int(n))


class _DispDecoder:
    """Thin _LibDecoder-shaped shim that routes through libcw_dispatcher.so.

    feed_pcm() only stashes bytes into a per-instance buffer; the actual
    uhsdr_feed call happens in batch from _dispatcher_flush() once per IQ
    block. read() returns any text that drain has already routed here.
    """

    def __init__(self, rf_khz, snr, freq, sample_rate=12000, wpm=0):
        self.rf_khz = rf_khz
        self.snr = snr
        self.decoded_text = ''
        self.total_chars = 0
        self.last_output = time.time()
        self.detected_wpm = 0
        self._pending = ''
        self._stash = bytearray()

        lib = _get_cw_dispatcher_lib()
        h = _get_cw_dispatcher_handle() if lib else None
        if not h:
            self._cid = -1
            return
        self._lib = lib
        self._cid = lib.cw_disp_add_channel(
            h, float(freq), float(sample_rate), int(wpm),
            float(rf_khz), float(snr))
        if self._cid < 0:
            log.warning("cw_disp_add_channel failed — pool full? falling back for this instance")
            return
        _dispatcher_instances[self._cid] = self

    def feed_pcm(self, pcm_bytes):
        # Stash only; real feed happens in _dispatcher_flush().
        if self._cid < 0 or not pcm_bytes:
            return
        self._stash += pcm_bytes

    def read(self):
        t = self._pending
        self._pending = ''
        return t

    def kill(self):
        if self._cid < 0:
            return
        _dispatcher_instances.pop(self._cid, None)
        try:
            self._lib.cw_disp_remove_channel(_get_cw_dispatcher_handle(), self._cid)
        except Exception:
            pass
        self._cid = -1


def _dispatcher_flush():
    """Drain all _DispDecoder stash buffers into one batched feed + drain.

    Called from InstanceManager.feed_all_iq() once per IQ block when the
    dispatcher is enabled. Keeps the C-side call cost O(1) per block
    regardless of how many channels are active.
    """
    if not _dispatcher_instances:
        return
    lib = _cw_disp_lib
    if not lib:
        return
    h = _cw_disp_handle
    if not h:
        return

    import ctypes as _ct

    # Gather non-empty stashes. Channels with no pcm this round are skipped.
    live = [d for d in _dispatcher_instances.values()
            if d._cid >= 0 and len(d._stash) > 0]
    if not live:
        return

    # All channels fed by the same SignalGroup loop receive exactly the
    # same pcm_12k length per IQ block. But different groups may be at
    # different pipeline stages (e.g. waiting for pitch detection), so
    # stash lengths can differ. Bucket by length and fire one batch per
    # bucket — still a huge reduction vs one C call per decoder.
    from collections import defaultdict
    buckets = defaultdict(list)
    for d in live:
        buckets[len(d._stash)].append(d)

    int16_p = _ct.POINTER(_ct.c_int16)
    Record = _CWDecodedRecord.struct()
    MAX_DRAIN = 4096
    records = (Record * MAX_DRAIN)()

    for stash_len, group_decs in buckets.items():
        n_ch = len(group_decs)
        n_samples = stash_len // 2  # bytes → int16
        if n_samples == 0:
            for d in group_decs: d._stash.clear()
            continue

        # Build contiguous (n_ch, n_samples) int16 buffer. frombuffer is
        # zero-copy on bytes; we stack rows into a fresh array.
        rows = np.empty((n_ch, n_samples), dtype=np.int16)
        ids  = (_ct.c_int * n_ch)()
        for i, d in enumerate(group_decs):
            rows[i] = np.frombuffer(bytes(d._stash), dtype=np.int16)
            ids[i]  = d._cid
            d._stash.clear()

        rc = lib.cw_disp_feed_batch(
            h, ids, n_ch,
            rows.ctypes.data_as(int16_p), n_samples)
        if rc != 0:
            log.warning("cw_disp_feed_batch rc=%d n_ch=%d n_samples=%d",
                        rc, n_ch, n_samples)

    # One drain per flush catches all text from every bucket.
    n = lib.cw_disp_drain(h, _ct.cast(records, _ct.c_void_p), MAX_DRAIN)
    now = time.time()
    for i in range(n):
        r = records[i]
        d = _dispatcher_instances.get(r.channel_id)
        if d is None:
            continue
        text = bytes(r.text[:r.text_len]).decode('latin-1', errors='replace')
        d._pending      += text
        d.decoded_text  += text
        d.total_chars   += r.text_len
        d.last_output    = now
        if r.wpm > 0:
            d.detected_wpm = r.wpm


def _make_uhsdr_decoder(rf_khz, snr, freq, sample_rate, wpm, use_dispatcher):
    """Factory used by SignalGroup. Returns _DispDecoder when the flag is
    set AND the dispatcher lib is available; falls back to _LibDecoder
    otherwise so the baseline path is always reachable."""
    if use_dispatcher and _get_cw_dispatcher_lib():
        dec = _DispDecoder(rf_khz, snr, freq=freq,
                           sample_rate=sample_rate, wpm=wpm)
        if dec._cid >= 0:
            return dec
        # Pool full or add failed — fall through to _LibDecoder
    return _LibDecoder(rf_khz, snr, freq=freq,
                       sample_rate=sample_rate, wpm=wpm)


# ---------------------------------------------------------------------------
# libcw_dispatcher v2 — PFB lives in the dispatcher (IQ-fed path)
# ---------------------------------------------------------------------------
# When InstanceManager.use_pfb_dispatcher is set, the same shared dispatcher
# pool is reused but PFB lives inside the .so. The flow per IQ block is:
#
#   InstanceManager.feed_all_iq:
#     1. (legacy bmorse leg only) self._pfb.process(i, q)   # Python PFBChannelizer
#     2. cw_disp_feed_iq(d, i, q, n)                         # one C call → fanout
#     3. for each group: group.feed_iq(...)                  # only ch_4k pcm + bmorse
#     4. _pfb_disp_drain()                                   # walk drain output back
#
# Each _PFBDispDecoder is one uhsdr instance registered with the dispatcher
# via cw_disp_add_pfb_channel. SignalGroup may spawn many of them per signal
# (one per fixed speed, plus secondary-pitch ones once pitch is detected).
# A SignalGroup also gets a _PFBDispChannel that ducks the existing
# PFBChannel interface enough for SignalGroup.feed_iq to keep working — it
# does pitch detection by polling cw_disp_get_channel_audio on whichever of
# its decoders' channel_ids was registered first.

_pfb_disp_initialised = False
_pfb_disp_instances   = {}  # channel_id -> _PFBDispDecoder

def _pfb_dispatcher_init(input_rate, n_chan, oversample, taps_per_chan):
    """Initialise the dispatcher's PFB. Idempotent — second calls with
    matching parameters are no-ops, mismatched calls re-init."""
    global _pfb_disp_initialised
    lib = _get_cw_dispatcher_lib()
    if not lib or not hasattr(lib, 'cw_disp_init_pfb'):
        return False
    h = _get_cw_dispatcher_handle()
    if not h:
        return False
    rc = lib.cw_disp_init_pfb(h, int(input_rate), int(n_chan),
                              int(oversample), int(taps_per_chan))
    if rc != 0:
        log.error("cw_disp_init_pfb failed (rc=%d)", rc)
        return False
    _pfb_disp_initialised = True
    log.info("Initialised dispatcher PFB: input=%d n_chan=%d os=%d K=%d",
             input_rate, n_chan, oversample, taps_per_chan)
    return True


class _PFBDispDecoder:
    """uhsdr decoder backed by a PFB-aware dispatcher channel.

    Registers via cw_disp_add_pfb_channel — the dispatcher computes bin
    index, residual, decimation, and runs the per-block fanout in C++.
    feed_pcm() is a no-op (the dispatcher feeds via cw_disp_feed_iq at the
    InstanceManager level). Decoded text is routed here from the central
    drain inside _pfb_dispatcher_drain().
    """

    def __init__(self, rf_khz, snr, freq_offset_hz, tone_freq,
                 sample_rate=12000, wpm=0):
        self.rf_khz       = rf_khz
        self.snr          = snr
        self.decoded_text = ''
        self.total_chars  = 0
        self.last_output  = time.time()
        self.detected_wpm = 0
        self._pending     = ''
        self._spawn_wpm   = wpm   # WPM this instance was created with (0=auto)

        lib = _get_cw_dispatcher_lib()
        h = _get_cw_dispatcher_handle() if lib else None
        if not lib or not h or not _pfb_disp_initialised:
            self._cid = -1
            return
        self._lib = lib
        self._cid = lib.cw_disp_add_pfb_channel(
            h, float(freq_offset_hz), float(sample_rate), float(tone_freq),
            int(wpm), float(rf_khz), float(snr))
        if self._cid < 0:
            log.warning("cw_disp_add_pfb_channel failed for %.1f kHz "
                        "(pool full?) — will fall back per-instance", rf_khz)
            return
        _pfb_disp_instances[self._cid] = self

    # _LibDecoder-shaped interface ------------------------------------------
    def feed_pcm(self, pcm_bytes):
        # No-op — dispatcher already fed via cw_disp_feed_iq.
        return

    def read(self):
        t = self._pending
        self._pending = ''
        return t

    def kill(self):
        if self._cid < 0:
            return
        _pfb_disp_instances.pop(self._cid, None)
        try:
            self._lib.cw_disp_remove_channel(_get_cw_dispatcher_handle(), self._cid)
        except Exception:
            pass
        self._cid = -1


class _PFBDispChannel:
    """Duck-type stand-in for PFBChannel on the v2 path.

    The dispatcher does the actual PFB + per-channel work in C++, so this
    class doesn't process IQ at all. It only:
      - exposes the freq_offset / output_rate / detected_pitch attributes
        SignalGroup expects
      - polls cw_disp_get_channel_audio on its assigned decoder during the
        first ~15 seconds of life to run the same FFT-based pitch detector
        the Python PFBChannel uses.

    SignalGroup must call set_pitch_source(channel_id) once the first
    decoder is registered, otherwise pitch detection is skipped (defaults
    to CW_TONE).
    """

    def __init__(self, freq_offset, output_rate=DECODER_RATE):
        self.freq_offset       = freq_offset
        self.output_rate       = output_rate
        self._pitch_detected   = False
        self._pitch            = CW_TONE
        self._secondary_pitches      = []
        self._new_secondary_pitches  = []
        self._known_sec_pitches      = set()
        self._pitch_buf        = np.zeros(0, dtype=np.int16)
        self._pitch_source_cid = -1
        self._lib              = _get_cw_dispatcher_lib()
        self._handle           = _get_cw_dispatcher_handle() if self._lib else None
        self._audio_chunk      = None  # ctypes int16 array, lazy-allocated

    @property
    def detected_pitch(self):
        return self._pitch

    @property
    def secondary_pitches(self):
        return self._secondary_pitches

    @property
    def new_secondary_pitches(self):
        p = self._new_secondary_pitches[:]
        self._new_secondary_pitches = []
        return p

    def set_pitch_source(self, channel_id):
        self._pitch_source_cid = int(channel_id)

    def process(self, i_samples, q_samples):
        """No-op for audio (the dispatcher already handled it). Pitch
        detection happens here by pulling audio from cw_disp_get_channel_audio.
        Returns None — SignalGroup tolerates None for the uhsdr leg."""
        if self._pitch_detected or self._pitch_source_cid < 0:
            return None
        if not self._lib or not self._handle:
            return None

        import ctypes as _ct
        if self._audio_chunk is None:
            self._audio_chunk = (_ct.c_int16 * 8192)()

        # Drain whatever the dispatcher has accumulated for our pitch source
        # since the last call. (cw_disp_get_channel_audio consumes what it
        # returns; that's fine — only pitch detection wants this audio.)
        for _ in range(8):  # cap loop to avoid pulling forever
            got = self._lib.cw_disp_get_channel_audio(
                self._handle, self._pitch_source_cid,
                self._audio_chunk, 8192)
            if got <= 0:
                break
            new = np.frombuffer(self._audio_chunk, dtype=np.int16)[:got]
            self._pitch_buf = np.concatenate([self._pitch_buf, new])
            if got < 8192:
                break

        needed = self.output_rate * 15
        if len(self._pitch_buf) < needed:
            return None

        # Same pitch detection as PFBChannel.process()
        n_det = self.output_rate * 2
        spectrum = np.abs(np.fft.rfft(
            self._pitch_buf[:n_det].astype(np.float64) * np.hanning(n_det)))
        freqs = np.fft.rfftfreq(n_det, 1.0 / self.output_rate)
        mask = (freqs >= 475) & (freqs <= 825)
        if np.any(mask):
            spec_m = spectrum[mask]
            freqs_m = freqs[mask]
            peak_idx = np.argmax(spec_m)
            peak_freq = freqs_m[peak_idx]
            peak_amp = spec_m[peak_idx]
            self._pitch = max(450, min(850, int(round(peak_freq))))
            if abs(self._pitch - CW_TONE) > 5:
                log.info("PFB[v2] auto pitch: %d Hz (expected %d Hz)",
                         self._pitch, CW_TONE)
            threshold = peak_amp * 0.15
            candidates = []
            for i in range(len(freqs_m)):
                if abs(freqs_m[i] - peak_freq) <= 25:
                    continue
                if spec_m[i] < threshold:
                    continue
                lo, hi = max(0, i - 5), min(len(spec_m), i + 6)
                if spec_m[i] == np.max(spec_m[lo:hi]):
                    candidates.append((spec_m[i], int(round(freqs_m[i]))))
            candidates.sort(reverse=True)
            merged = []
            for amp, freq in candidates:
                if not any(abs(freq - mf) < 25 for _, mf in merged):
                    merged.append((amp, freq))
            self._secondary_pitches = [
                max(450, min(850, f)) for _, f in merged[:2]
            ]
            self._known_sec_pitches = set(self._secondary_pitches)
            if self._secondary_pitches:
                self._new_secondary_pitches = list(self._secondary_pitches)
                log.info("PFB[v2] secondary pitches: %s Hz alongside primary %d Hz",
                         self._secondary_pitches, self._pitch)
        self._pitch_detected = True
        self._pitch_buf = np.zeros(0, dtype=np.int16)
        return None


def _pfb_dispatcher_drain():
    """Walk cw_disp_drain output and route decoded text into each
    _PFBDispDecoder / _PFBDispBmorseDecoder's pending buffer. Called once
    per InstanceManager iteration when the v2/v3 path is active."""
    if not _pfb_disp_instances:
        return
    lib = _cw_disp_lib
    if not lib:
        return
    h = _cw_disp_handle
    if not h:
        return

    import ctypes as _ct
    Record = _CWDecodedRecord.struct()
    MAX_DRAIN = 4096
    records = (Record * MAX_DRAIN)()
    n = lib.cw_disp_drain(h, _ct.cast(records, _ct.c_void_p), MAX_DRAIN)
    now = time.time()
    for i in range(n):
        r = records[i]
        d = _pfb_disp_instances.get(r.channel_id)
        if d is None:
            continue
        text = bytes(r.text[:r.text_len]).decode('latin-1', errors='replace')
        d._pending      += text
        d.decoded_text  += text
        d.total_chars   += r.text_len
        d.last_output    = now
        if r.wpm > 0:
            d.detected_wpm = r.wpm


# v3 bmorse-in-dispatcher state ------------------------------------------
_bmorse_fir_installed = False

def _pfb_dispatcher_install_bmorse_fir(sample_rate=BMORSE_RATE,
                                       fir_bw_hz=400,
                                       fir_bw_narrow_hz=200,
                                       dual_threshold_wpm=20,
                                       n_taps=256,
                                       tone=None):
    """Install bandpass FIR taps for bmorse channels. Dual filter width:
    wide (fir_bw_hz, default 400) for fast CW, narrow (fir_bw_narrow_hz,
    default 200) for slow CW/DX (≤dual_threshold_wpm). SDC-inspired."""
    global _bmorse_fir_installed
    if _bmorse_fir_installed:
        return True
    lib = _get_cw_dispatcher_lib()
    if not lib or not hasattr(lib, 'cw_disp_set_bmorse_fir'):
        return False
    h = _get_cw_dispatcher_handle()
    if not h:
        return False

    from scipy.signal import firwin
    import ctypes as _ct
    centre = tone if tone is not None else CW_TONE

    # Wide taps (fast CW, >threshold WPM)
    lo_w = max(50.0, centre - fir_bw_hz / 2.0)
    hi_w = min(sample_rate / 2.0 - 50.0, centre + fir_bw_hz / 2.0)
    taps_wide = firwin(n_taps, [lo_w, hi_w], fs=sample_rate,
                       pass_zero=False).astype(np.float32)
    rc = lib.cw_disp_set_bmorse_fir(
        h, taps_wide.ctypes.data_as(_ct.POINTER(_ct.c_float)),
        int(len(taps_wide)))
    if rc != 0:
        log.error("cw_disp_set_bmorse_fir (wide) failed rc=%d", rc)
        return False

    # Narrow taps (slow CW/DX, ≤threshold WPM) — better SNR on weak signals
    lo_n = max(50.0, centre - fir_bw_narrow_hz / 2.0)
    hi_n = min(sample_rate / 2.0 - 50.0, centre + fir_bw_narrow_hz / 2.0)
    taps_narrow = firwin(n_taps, [lo_n, hi_n], fs=sample_rate,
                         pass_zero=False).astype(np.float32)
    if hasattr(lib, 'cw_disp_set_bmorse_fir_narrow'):
        rc = lib.cw_disp_set_bmorse_fir_narrow(
            h, taps_narrow.ctypes.data_as(_ct.POINTER(_ct.c_float)),
            int(len(taps_narrow)), int(dual_threshold_wpm))
        if rc != 0:
            log.warning("cw_disp_set_bmorse_fir_narrow failed rc=%d — single-width mode", rc)
        else:
            log.info("Installed dual bmorse FIR: wide %.0f–%.0f Hz, narrow %.0f–%.0f Hz, "
                     "threshold %d WPM @ %.0f Hz",
                     lo_w, hi_w, lo_n, hi_n, dual_threshold_wpm, sample_rate)
    else:
        log.info("Installed bmorse FIR (single width): %d taps, %.0f–%.0f Hz @ %.0f Hz",
                 n_taps, lo_w, hi_w, sample_rate)

    _bmorse_fir_installed = True
    return True


class _PFBDispBmorseDecoder:
    """bmorse decoder backed by a PFB-aware dispatcher channel.

    Mirrors the _PFBDispDecoder shape so _LibBmorseDecoder can be swapped
    out behind the v3 flag. feed_pcm() is a no-op (the dispatcher feeds
    via cw_disp_feed_iq at the InstanceManager level). Decoded text
    arrives via the shared _pfb_dispatcher_drain().
    """

    def __init__(self, rf_khz, snr, freq_offset_hz, tone_freq,
                 sample_rate=BMORSE_RATE, wpm=25):
        self.rf_khz       = rf_khz
        self.snr          = snr
        self.decoded_text = ''
        self.total_chars  = 0
        self.last_output  = time.time()
        self.detected_wpm = 0
        self._pending     = ''

        lib = _get_cw_dispatcher_lib()
        h = _get_cw_dispatcher_handle() if lib else None
        if (not lib or not h or not _pfb_disp_initialised
                or not hasattr(lib, 'cw_disp_add_pfb_bmorse_channel')):
            self._cid = -1
            return
        # Install the FIR lazily on first bmorse channel.
        if not _bmorse_fir_installed:
            if not _pfb_dispatcher_install_bmorse_fir(
                    sample_rate=sample_rate, tone=tone_freq):
                self._cid = -1
                return
        self._lib = lib
        self._cid = lib.cw_disp_add_pfb_bmorse_channel(
            h, float(freq_offset_hz), float(sample_rate), float(tone_freq),
            int(wpm), float(rf_khz), float(snr))
        if self._cid < 0:
            log.warning("cw_disp_add_pfb_bmorse_channel failed for %.1f kHz",
                        rf_khz)
            return
        _pfb_disp_instances[self._cid] = self

    def feed_pcm(self, pcm_bytes):
        return

    def read(self):
        t = self._pending
        self._pending = ''
        return t

    def kill(self):
        if self._cid < 0:
            return
        _pfb_disp_instances.pop(self._cid, None)
        try:
            self._lib.cw_disp_remove_channel(_get_cw_dispatcher_handle(), self._cid)
        except Exception:
            pass
        self._cid = -1


_ml_model = None
_ml_device = None

def _get_ml_model(model_path):
    """Load ML CTC model once, reuse across all signal instances."""
    global _ml_model, _ml_device
    if _ml_model is not None:
        return _ml_model, _ml_device
    try:
        import torch
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from train_model import CWDecoder
        _ml_device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
        _ml_model = CWDecoder().to(_ml_device)
        ckpt = torch.load(model_path, map_location=_ml_device, weights_only=True)
        if isinstance(ckpt, dict) and 'model_state_dict' in ckpt:
            _ml_model.load_state_dict(ckpt['model_state_dict'], strict=False)
        else:
            _ml_model.load_state_dict(ckpt, strict=False)
        _ml_model.eval()
        log.info("ML decoder loaded: %s on %s", model_path, _ml_device)
    except Exception as e:
        log.warning("ML decoder failed to load: %s", e)
        _ml_model = None
    return _ml_model, _ml_device


class _MLDecoder:
    """In-process CNN+BiGRU+CTC decoder for CW signals.

    Accepts 16-bit PCM at BMORSE_RATE (4kHz), accumulates audio,
    runs CTC inference every ~6s, appends decoded text.
    Output tagged 'primary' — same weight as uhsdr in SpotTracker.
    """

    # 768 spectrogram frames × hop=32 samples = 24576 samples input,
    # plus fft_size=128 for the last frame window
    _WINDOW_SAMPLES = 768 * 32 + 128  # = 24704 samples (~6.18s at 4kHz)
    _HOP_SAMPLES = 384 * 32            # = 12288 samples (~3.07s hop)

    def __init__(self, rf_khz, snr, model_path, min_confidence=0.7):
        self.rf_khz = rf_khz
        self.snr = snr
        self.decoded_text = ''
        self.total_chars = 0
        self.last_output = time.time()
        self.detected_wpm = 0
        self._pending = ''
        self._min_confidence = min_confidence
        self._audio_buf = np.zeros(0, dtype=np.float32)
        self._model, self._device = _get_ml_model(model_path)

    def feed_pcm(self, pcm_bytes):
        if not self._model:
            return
        n = len(pcm_bytes) // 2
        if n == 0:
            return
        audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        self._audio_buf = np.concatenate([self._audio_buf, audio])

        while len(self._audio_buf) >= self._WINDOW_SAMPLES:
            chunk = self._audio_buf[:self._WINDOW_SAMPLES]
            self._audio_buf = self._audio_buf[self._HOP_SAMPLES:]
            text = self._decode_chunk(chunk)
            if text:
                self._pending += text + ' '
                self.decoded_text += text + ' '
                self.total_chars += len(text)
                self.last_output = time.time()

    def _decode_chunk(self, audio):
        try:
            import torch
            from train_model import compute_spectrogram, BLANK_IDX, IDX_TO_CHAR
            spec = compute_spectrogram(audio, fft_size=128, hop=32)
            # Pad/truncate to exactly 768 frames
            if spec.shape[0] < 768:
                spec = np.pad(spec, ((0, 768 - spec.shape[0]), (0, 0)))
            else:
                spec = spec[:768]
            tensor = torch.tensor(spec).unsqueeze(0).unsqueeze(0).to(self._device)
            with torch.no_grad():
                ctc_out, wpm_pred = self._model(tensor)
                wpm = wpm_pred[0].item()
                if wpm > 0:
                    self.detected_wpm = int(round(wpm))
                # Confidence-gated greedy decode — only emit chars above threshold
                probs = ctc_out[0].softmax(dim=-1).cpu()
                conf, indices = probs.max(dim=-1)
                decoded = []
                prev = BLANK_IDX
                for i in range(len(indices)):
                    idx = indices[i].item()
                    if idx != BLANK_IDX and idx != prev:
                        if conf[i].item() >= self._min_confidence:
                            decoded.append(IDX_TO_CHAR[idx])
                    prev = idx
                text = ''.join(decoded)
            return text.strip() if text else ''
        except Exception:
            return ''

    def read(self):
        text = self._pending
        self._pending = ''
        return text

    def kill(self):
        pass  # model singleton, not owned by this instance


class _LibBmorseDecoder:
    """In-process Bayesian CW decoder via libbmorse.so.

    Same interface as _LibDecoder. Used as second-pass fallback
    on signals uhsdr couldn't decode.
    """

    def __init__(self, rf_khz, snr, freq, sample_rate=4000, wpm=25):
        import ctypes as _ct
        self.rf_khz = rf_khz
        self.snr = snr
        self.decoded_text = ''
        self.total_chars = 0
        self.last_output = time.time()
        self.detected_wpm = 0
        self._outbuf = _ct.create_string_buffer(4096)
        self._pending = ''

        lib = _get_bmorse_lib()
        self._lib = lib
        self._handle = lib.bmorse_create(_ct.c_float(freq),
                                          _ct.c_float(sample_rate),
                                          _ct.c_int(wpm)) if lib else None

    def feed_pcm(self, pcm_bytes):
        if not self._handle:
            return
        import ctypes as _ct
        # bmorse library needs ctypes array, not numpy (segfaults with -O1+)
        n_samples = len(pcm_bytes) // 2
        if n_samples == 0:
            return
        SampArr = _ct.c_int16 * n_samples
        samples = SampArr.from_buffer_copy(pcm_bytes)
        n = self._lib.bmorse_feed(self._handle, samples, n_samples,
                                   self._outbuf, 4096)
        if n > 0:
            chars = self._outbuf.value[:n].decode('latin-1', errors='replace')
            self._pending += chars
            self.decoded_text += chars
            self.total_chars += n
            self.last_output = time.time()
            wpm = self._lib.bmorse_get_wpm(self._handle)
            if wpm > 0:
                self.detected_wpm = wpm

    def read(self):
        text = self._pending
        self._pending = ''
        return text

    def kill(self):
        if self._handle:
            self._lib.bmorse_destroy(self._handle)
            self._handle = None


# Load cw_engine library (C++ channelizer + dual decoder)
_cw_engine_lib = None
_cw_engine_initialized = False

def _get_cw_engine():
    global _cw_engine_lib, _cw_engine_initialized
    if _cw_engine_lib is not None:
        return _cw_engine_lib
    if _cw_engine_initialized:
        return None  # already tried, not available
    _cw_engine_initialized = True
    import ctypes as _ct
    try:
        _cw_engine_lib = _ct.CDLL('./libcw_engine.so')

        _cw_engine_lib.cw_engine_init.restype = _ct.c_int
        _cw_engine_lib.cw_engine_init.argtypes = [_ct.c_char_p]
        _cw_engine_lib.channel_create.restype = _ct.c_void_p
        _cw_engine_lib.channel_create.argtypes = [_ct.c_float, _ct.c_float]
        _cw_engine_lib.channel_feed_iq.restype = None
        _cw_engine_lib.channel_feed_iq.argtypes = [_ct.c_void_p,
            _ct.POINTER(_ct.c_float), _ct.POINTER(_ct.c_float), _ct.c_int]
        _cw_engine_lib.channel_decoder_count.restype = _ct.c_int
        _cw_engine_lib.channel_decoder_count.argtypes = [_ct.c_void_p]
        _cw_engine_lib.channel_read_text.restype = _ct.c_int
        _cw_engine_lib.channel_read_text.argtypes = [_ct.c_void_p, _ct.c_int,
            _ct.c_char_p, _ct.c_int, _ct.POINTER(_ct.c_int)]
        _cw_engine_lib.channel_decoder_speed.restype = _ct.c_int
        _cw_engine_lib.channel_decoder_speed.argtypes = [_ct.c_void_p, _ct.c_int]
        _cw_engine_lib.channel_get_pitch.restype = _ct.c_float
        _cw_engine_lib.channel_get_pitch.argtypes = [_ct.c_void_p]
        _cw_engine_lib.channel_get_wpm.restype = _ct.c_int
        _cw_engine_lib.channel_get_wpm.argtypes = [_ct.c_void_p]
        _cw_engine_lib.channel_destroy.restype = None
        _cw_engine_lib.channel_destroy.argtypes = [_ct.c_void_p]
        _cw_engine_lib.cw_engine_shutdown.restype = None

        ret = _cw_engine_lib.cw_engine_init(b"")
        if ret != 0:
            log.warning("cw_engine_init failed")
            _cw_engine_lib = None
            return None

        log.info("Loaded libcw_engine.so (C++ channelizer, text output mode)")
    except OSError:
        pass
    return _cw_engine_lib


class _CWEngineChannel:
    """Per-signal channel using C++ cw_engine (channelizer + multi-speed uhsdr).

    Feeds raw IQ to C++. Returns raw decoded text per decoder for SpotTracker.
    """

    def __init__(self, freq_offset, rf_khz, snr, sample_rate):
        import ctypes as _ct
        self.rf_khz = rf_khz
        self.snr = snr
        self.freq_offset = freq_offset
        self.total_chars = 0
        self.last_output = time.time()
        self.detected_wpm = 0

        self._sample_rate = sample_rate
        self._text_buf = _ct.create_string_buffer(8192)
        self._wpm_out = _ct.c_int(0)

        eng = _get_cw_engine()
        self._eng = eng
        self._handle = eng.channel_create(
            _ct.c_float(freq_offset), _ct.c_float(sample_rate)) if eng else None
        self._accumulated = {}  # decoder_idx → accumulated text

    def feed_iq(self, i_samples, q_samples):
        """Feed raw IQ — C++ does channelization + multi-speed decode."""
        if not self._handle or len(i_samples) == 0:
            return
        import ctypes as _ct
        i_f = np.ascontiguousarray(i_samples, dtype=np.float32)
        q_f = np.ascontiguousarray(q_samples, dtype=np.float32)
        self._eng.channel_feed_iq(
            self._handle,
            i_f.ctypes.data_as(_ct.POINTER(_ct.c_float)),
            q_f.ctypes.data_as(_ct.POINTER(_ct.c_float)),
            len(i_f))

    @property
    def decoder_count(self):
        if not self._handle:
            return 0
        return self._eng.channel_decoder_count(self._handle)

    def read_decoder_text(self, decoder_idx):
        """Read new text from a specific decoder. Returns (text, wpm, speed)."""
        if not self._handle:
            return '', 0, 0
        import ctypes as _ct
        n = self._eng.channel_read_text(
            self._handle, decoder_idx,
            self._text_buf, 8192, _ct.byref(self._wpm_out))
        if n > 0:
            text = self._text_buf.value[:n].decode('latin-1', errors='replace')
            self.total_chars += n
            self.last_output = time.time()
            self.detected_wpm = self._wpm_out.value
            speed = self._eng.channel_decoder_speed(self._handle, decoder_idx)
            return text, self._wpm_out.value, speed
        return '', 0, 0

    def kill(self):
        if self._handle:
            self._eng.channel_destroy(self._handle)
            self._handle = None


class SignalGroup:
    """One CW signal: shared channelization + all decoder processes.

    Runs one FIR filter per output rate (12kHz for UHSDR, 4kHz for
    bmorse/HamFist) instead of one per decoder process. Reduces FIR
    compute from N_decoders × N_samples × N_taps to
    2 × N_samples × N_taps per signal.
    """

    def __init__(self, freq_offset, rf_khz, sample_rate, snr,
                 decoder_bin, speeds,
                 bmorse_bin=None, hamfist_bin=None, hamfist_scp=None,
                 wpm=30, ml_model_path=None, ml_min_confidence=0.7,
                 pfb=None, use_dispatcher=False, use_pfb_dispatcher=False,
                 use_itila=False, center_khz=0, itila_ev_thresh=2.0,
                 itila_window_sec=60.0):
        self.freq_offset = freq_offset
        self.rf_khz = rf_khz
        self.snr = snr
        self.last_seen = time.time()
        self.last_output = time.time()
        self._use_dispatcher = use_dispatcher
        self._use_pfb_dispatcher = use_pfb_dispatcher
        self._last_cq_time = 0  # timestamp of last CQ/QRZ decoded (0 = never)

        # Try C++ cw_engine first (owns channelization + both decoders)
        self._cw_engine = None
        eng = _get_cw_engine() if speeds else None
        if eng:
            self._cw_engine = _CWEngineChannel(freq_offset, rf_khz, snr, sample_rate)

        # Python channelizers — use PFBChannel when PFB is available, else Channelizer.
        # PFBChannel extracts a 250 Hz-wide bin from the shared PFBChannelizer output,
        # naturally isolating co-channel signals that are ≥250 Hz apart.
        if pfb is not None:
            # On the v2 path the C++ dispatcher owns PFB + uhsdr fanout, so the
            # uhsdr leg is replaced with a no-op _PFBDispChannel that just runs
            # pitch detection. The bmorse leg (4 kHz) still uses the Python PFB.
            if use_pfb_dispatcher:
                self._ch_uhsdr = _PFBDispChannel(freq_offset, output_rate=DECODER_RATE)
            else:
                # No pre-filter — uhsdr's Goertzel IS the filter (47 Hz @ 700 Hz).
                # Each SignalGroup shifts its peak to CW_TONE; co-channel signals
                # land at offsets and the Goertzel rejects them naturally.
                # Adding a FIR here introduces group delay that breaks uhsdr timing.
                self._ch_uhsdr = PFBChannel(freq_offset, pfb, output_rate=DECODER_RATE,
                                            normalize='peak', cw_fir_bw=0)
            # 4 kHz leg: only needed for Python-side consumers (legacy bmorse,
            # hamfist, ML). In v3 (use_pfb_dispatcher=True), bmorse lives in
            # the dispatcher so it no longer needs ch_4k — we only spin it up
            # when ML is active for this group (top-N by SNR) or when hamfist
            # is wired. For the ~230 non-ML channels in a 250-cap eval this
            # skips a per-block numpy polyphase extract + FIR + normalise.
            if use_pfb_dispatcher:
                need_ch_4k = bool(ml_model_path) or bool(hamfist_bin)
            else:
                need_ch_4k = bool(bmorse_bin) or bool(hamfist_bin)
            self._ch_4k = PFBChannel(freq_offset, pfb, output_rate=BMORSE_RATE,
                                     normalize='peak',
                                     cw_fir_bw=400) if need_ch_4k else None
        else:
            self._ch_uhsdr = Channelizer(freq_offset, sample_rate, DECODER_RATE,
                                         normalize='peak', cw_fir_bw=1200)
            self._ch_4k = Channelizer(freq_offset, sample_rate, BMORSE_RATE,
                                      normalize='peak',
                                      cw_fir_bw=400) if (bmorse_bin or hamfist_bin) else None

        # Two-pass decoder spawn:
        #   Immediately: start uhsdr at default pitch (600 Hz) — no buffering
        #   After pitch detection (~15s) + uhsdr WPM (or 10s timeout): start bmorse
        self._decoder_bin = decoder_bin
        self._speeds = speeds
        self._pfb = pfb        # needed for lazy _ch_4k creation in bmorse fallback
        self._bmorse_bin = bmorse_bin
        self._hamfist_bin = hamfist_bin
        self._hamfist_scp = hamfist_scp
        self._wpm = wpm  # default WPM fallback
        self._bmorse_started = False
        self._bmorse_spawn_time = 0
        self._pcm_buffer_4k = b''

        # Second-pass bmorse fallback (spawned when uhsdr produces little)
        self._bmorse_fallback = None
        self._bmorse_fallback_time = 0  # when to check if uhsdr failed
        self._bmorse_fallback_started = False

        # Start Python uhsdr decoders — always (runs in parallel with cw_engine)
        self.decoders = []
        if True:
            lib = _get_uhsdr_lib()
            for spd in speeds:
                if self._use_pfb_dispatcher:
                    dec = _PFBDispDecoder(rf_khz, snr,
                                          freq_offset_hz=freq_offset,
                                          tone_freq=CW_TONE,
                                          sample_rate=DECODER_RATE,
                                          wpm=spd)
                    if dec._cid < 0:
                        # Fallback if pool full / not initialised
                        dec = _make_uhsdr_decoder(rf_khz, snr, freq=CW_TONE,
                                                  sample_rate=DECODER_RATE, wpm=spd,
                                                  use_dispatcher=self._use_dispatcher)
                elif lib:
                    dec = _make_uhsdr_decoder(rf_khz, snr, freq=CW_TONE,
                                              sample_rate=DECODER_RATE, wpm=spd,
                                              use_dispatcher=self._use_dispatcher)
                else:
                    cmd = [decoder_bin, '-r', str(DECODER_RATE), '-f', str(CW_TONE)]
                    if spd > 0:
                        cmd += ['-s', str(spd)]
                    dec = _SubprocessDecoder(rf_khz, snr, cmd, capture_wpm=True)
                dec._spawn_wpm = spd  # tag all paths uniformly (overrides _LibDecoder default)
                self.decoders.append(dec)
            # Tell the v2 _PFBDispChannel which channel to pull audio from
            # for pitch detection (the first successfully-registered decoder).
            if self._use_pfb_dispatcher and isinstance(self._ch_uhsdr, _PFBDispChannel):
                for dec in self.decoders:
                    cid = getattr(dec, '_cid', -1)
                    if cid >= 0:
                        self._ch_uhsdr.set_pitch_source(cid)
                        break

        self.bmorse = None
        self.hamfist = None
        self._secondary_decoders = []  # uhsdr instances for co-channel secondary pitches
        self._secondary_itila    = []  # _ItilaChannel instances for co-channel secondary pitches
        self._itila_ev_thresh    = itila_ev_thresh
        self._itila_window_sec   = itila_window_sec

        # WPM speed lock-in: after two consecutive scans with uhsdr_wpm > 0,
        # prune all but the best-matching speed instance to free channel slots.
        self._wpm_locked       = False
        self._wpm_stable_scans = 0
        self._ml_decoder = _MLDecoder(rf_khz, snr, ml_model_path, min_confidence=ml_min_confidence) if ml_model_path else None

        # ITILA Bayesian decoder (optional; itila3 runs exclusively in libitila3_scanner.so)
        self._itila = (_ItilaChannel(rf_khz, ev_thresh=itila_ev_thresh,
                                     window_sec=itila_window_sec)
                       if (use_itila and not _itila3_mode) else None)
        if self._itila:
            self._itila._pitch_hz = CW_TONE  # default; updated dynamically via feed_pcm

    @property
    def _decoders_started(self):
        """Backwards compat — uhsdr starts immediately now."""
        return True

    def _start_bmorse(self, wpm, pitch):
        """Start bmorse/hamfist with detected WPM and pitch.
        Also respawn uhsdr at the detected pitch if it differs from CW_TONE."""
        if not self._speeds and not self._bmorse_bin:
            self._bmorse_started = True
            return
        # Respawn uhsdr at detected pitch (was started at CW_TONE initially)
        if pitch != CW_TONE:
            for d in self.decoders:
                d.kill()
            self.decoders = []
            # Reset WPM lock — respawn restores all speed instances
            self._wpm_locked       = False
            self._wpm_stable_scans = 0
            lib = _get_uhsdr_lib()
            for spd in self._speeds:
                if self._use_pfb_dispatcher:
                    dec = _PFBDispDecoder(self.rf_khz, self.snr,
                                          freq_offset_hz=self.freq_offset,
                                          tone_freq=pitch,
                                          sample_rate=DECODER_RATE,
                                          wpm=spd)
                    if dec._cid < 0:
                        dec = _make_uhsdr_decoder(self.rf_khz, self.snr, freq=pitch,
                                                  sample_rate=DECODER_RATE, wpm=spd,
                                                  use_dispatcher=self._use_dispatcher)
                elif lib:
                    dec = _make_uhsdr_decoder(self.rf_khz, self.snr, freq=pitch,
                                              sample_rate=DECODER_RATE, wpm=spd,
                                              use_dispatcher=self._use_dispatcher)
                else:
                    cmd = [self._decoder_bin, '-r', str(DECODER_RATE), '-f', str(pitch)]
                    if spd > 0:
                        cmd += ['-s', str(spd)]
                    dec = _SubprocessDecoder(self.rf_khz, self.snr, cmd, capture_wpm=True)
                dec._spawn_wpm = spd
                self.decoders.append(dec)
            log.info("Respawned uhsdr at pitch=%d Hz for %.1f kHz", pitch, self.rf_khz)

        # Secondary pitch decoders — co-channel signals at different audio pitches
        # Uses the uhsdr channelizer (always available) to detect secondary peaks.
        # Only auto+detected-wpm (2 decoders per secondary pitch) to control CPU.
        sec_pitches = self._ch_uhsdr.secondary_pitches
        if sec_pitches:
            lib = _get_uhsdr_lib()
            sec_speeds = [0, wpm]  # auto + detected-wpm only (vs all 7 speeds)
            for sec_pitch in sec_pitches:
                for spd in sec_speeds:
                    if self._use_pfb_dispatcher:
                        dec = _PFBDispDecoder(self.rf_khz, self.snr,
                                              freq_offset_hz=self.freq_offset,
                                              tone_freq=sec_pitch,
                                              sample_rate=DECODER_RATE,
                                              wpm=spd)
                        if dec._cid < 0:
                            dec = _make_uhsdr_decoder(self.rf_khz, self.snr, freq=sec_pitch,
                                                      sample_rate=DECODER_RATE, wpm=spd,
                                                      use_dispatcher=self._use_dispatcher)
                    elif lib:
                        dec = _make_uhsdr_decoder(self.rf_khz, self.snr, freq=sec_pitch,
                                                  sample_rate=DECODER_RATE, wpm=spd,
                                                  use_dispatcher=self._use_dispatcher)
                    else:
                        cmd = [self._decoder_bin, '-r', str(DECODER_RATE),
                               '-f', str(sec_pitch)]
                        if spd > 0:
                            cmd += ['-s', str(spd)]
                        dec = _SubprocessDecoder(self.rf_khz, self.snr, cmd, capture_wpm=True)
                    self._secondary_decoders.append(dec)
            log.info("Spawned %d secondary-pitch uhsdr decoders at %s Hz for %.1f kHz",
                     len(self._secondary_decoders), sec_pitches, self.rf_khz)

        if self._bmorse_bin:
            # v3 dispatcher path — bmorse runs inside libcw_dispatcher.so,
            # fed by the shared PFB in C++. Falls back to _LibBmorseDecoder
            # if the dispatcher lib is missing the v3 symbols or the add
            # fails (pool full).
            self.bmorse = None
            if self._use_pfb_dispatcher:
                dec = _PFBDispBmorseDecoder(self.rf_khz, self.snr,
                                            freq_offset_hz=self.freq_offset,
                                            tone_freq=pitch,
                                            sample_rate=BMORSE_RATE,
                                            wpm=wpm)
                if dec._cid >= 0:
                    self.bmorse = dec
            if self.bmorse is None:
                bmlib = _get_bmorse_lib()
                if bmlib:
                    self.bmorse = _LibBmorseDecoder(self.rf_khz, self.snr, freq=pitch,
                                                    sample_rate=BMORSE_RATE, wpm=wpm)
                else:
                    log.warning("libbmorse.so not found — bmorse subprocess skipped"
                                " (binary requires WAV file, not piped PCM)")

        if self._hamfist_bin:
            cmd = [self._hamfist_bin, '-stdin', '-frq', str(pitch),
                   '-rate', str(BMORSE_RATE), '-spd', str(wpm)]
            if self._hamfist_scp:
                cmd += ['-scp', self._hamfist_scp]
            self.hamfist = _SubprocessDecoder(self.rf_khz, self.snr, cmd)

        # Feed buffered 4kHz PCM
        if self._pcm_buffer_4k:
            if self.bmorse:
                self.bmorse.feed_pcm(self._pcm_buffer_4k)
            if self.hamfist:
                self.hamfist.feed_pcm(self._pcm_buffer_4k)
        self._pcm_buffer_4k = b''

        self._bmorse_started = True
        log.info("bmorse spawned: pitch=%d Hz, spd=%d for %.1f kHz",
                 pitch, wpm, self.rf_khz)

    @property
    def count(self):
        engine_count = (self._cw_engine.decoder_count or 0) if self._cw_engine else 0
        pending_aux = ((1 if self._bmorse_bin else 0) + (1 if self._hamfist_bin else 0)) if not self._bmorse_started else 0
        return (engine_count + pending_aux + len(self.decoders)
                + len(self._secondary_decoders)
                + (1 if self.bmorse else 0)
                + (1 if self.hamfist else 0))

    @property
    def total_chars(self):
        engine_chars = self._cw_engine.total_chars if self._cw_engine else 0
        return (engine_chars
                + sum(d.total_chars for d in self.decoders)
                + (self.bmorse.total_chars if self.bmorse else 0)
                + (self.hamfist.total_chars if self.hamfist else 0))

    @property
    def uhsdr_wpm(self):
        """WPM detected by uhsdr decoder (0 if not yet available)."""
        for d in self.decoders:
            if d.detected_wpm > 0:
                return d.detected_wpm
        return 0

    def prune_to_locked_speed(self):
        """Drop all but the best-matching uhsdr speed decoder after WPM locks in.

        Called from InstanceManager every ~30 s (re-scan interval).  After
        uhsdr_wpm is stable (≥ 10 WPM) for two consecutive calls (≥ 60 s of
        audio), keep only the best-matching fixed-speed decoder + the auto
        (spawn_wpm=0) decoder, and kill the rest.  Retaining auto provides a
        safety net if the WPM lock-in was inaccurate.

        No-op if:
          - already locked (self._wpm_locked)
          - decoders already pruned to ≤ 1
          - uhsdr has not yet detected a WPM (returns 0)
          - detected WPM < 10 (noise read — reset stability counter)
        """
        if self._wpm_locked or len(self.decoders) <= 1:
            return
        wpm = self.uhsdr_wpm
        if wpm <= 0:
            self._wpm_stable_scans = 0
            return
        # Reject noise-induced low WPM readings — real CW is ≥ 10 WPM.
        if wpm < 10:
            self._wpm_stable_scans = 0
            return
        self._wpm_stable_scans += 1
        if self._wpm_stable_scans < 2:
            return  # wait for another scan to confirm stability

        # Find the decoder whose spawn WPM is closest to the locked speed.
        # Always keep the auto (spawn_wpm=0) decoder as a safety net alongside
        # the best fixed-speed match — protects against bad WPM lock-in.
        best      = None
        best_diff = 9999
        auto_dec  = None
        for d in self.decoders:
            spawn = getattr(d, '_spawn_wpm', -1)
            if spawn == 0:
                auto_dec = d   # always keep auto
                continue
            diff = abs(spawn - wpm)
            if diff < best_diff:
                best      = d
                best_diff = diff

        if best is None:
            # All decoders were auto — nothing to prune
            return

        # Keep best fixed-speed + auto; kill everything else.
        keep = {best}
        if auto_dec is not None:
            keep.add(auto_dec)
        victims = [d for d in self.decoders if d not in keep]
        for d in victims:
            d.kill()
        self.decoders      = [d for d in self.decoders if d in keep]
        self._wpm_locked   = True
        log.info("WPM lock %.1f kHz: %d WPM detected, pruned %d decoders → %d "
                 "(spawn_wpm=%d + auto)", self.rf_khz, wpm, len(victims),
                 len(self.decoders), getattr(best, '_spawn_wpm', -1))

    def feed_iq(self, i_samples, q_samples):
        # C++ cw_engine path: feed raw IQ (runs in parallel with Python)
        if self._cw_engine:
            self._cw_engine.feed_iq(i_samples, q_samples)

        # Python channelizer path (always runs)
        pcm_12k = self._ch_uhsdr.process(i_samples, q_samples)

        # ITILA path: tap Channelizer's 12kHz PCM; mix CW tone at detected_pitch to DC
        if pcm_12k:
            if self._itila:
                self._itila.feed_pcm(pcm_12k, self._ch_uhsdr.detected_pitch)
            # Spawn secondary ITILA channels when new pitches are detected — independent
            # of _start_bmorse so ITILA-only mode (decoder_speeds=[]) still gets them.
            if self._itila and self._ch_uhsdr.secondary_pitches:
                existing = {ch._pitch_hz for ch in self._secondary_itila}
                for sec_pitch in self._ch_uhsdr.secondary_pitches:
                    if sec_pitch not in existing:
                        ch = _ItilaChannel(self.rf_khz, ev_thresh=self._itila_ev_thresh,
                                           window_sec=self._itila_window_sec)
                        ch._pitch_hz = sec_pitch
                        self._secondary_itila.append(ch)
                        log.info("ITILA secondary channel spawned at %d Hz for %.1f kHz",
                                 sec_pitch, self.rf_khz)
            for ch in self._secondary_itila:
                ch.feed_pcm(pcm_12k, ch._pitch_hz)

        if self._ch_4k:
            pcm_4k = self._ch_4k.process(i_samples, q_samples)
        else:
            pcm_4k = None

        # uhsdr runs immediately — feed it always
        if pcm_12k:
            for d in self.decoders:
                d.feed_pcm(pcm_12k)
            for d in self._secondary_decoders:
                d.feed_pcm(pcm_12k)

        # Two-pass: bmorse waits for pitch detection (~15s) + uhsdr WPM (or timeout)
        if not self._bmorse_started:
            if pcm_4k:
                self._pcm_buffer_4k += pcm_4k
                # Feed ML decoder early — WPM estimate available in ~6s
                if self._ml_decoder:
                    self._ml_decoder.feed_pcm(pcm_4k)

            # Wait for pitch detection first
            pitch_ch = self._ch_4k if self._ch_4k else self._ch_uhsdr
            if not pitch_ch._pitch_detected:
                return

            # Pitch ready — start WPM timeout if not already set
            if self._bmorse_spawn_time == 0:
                self._bmorse_spawn_time = time.time() + 10

            pitch = pitch_ch.detected_pitch
            uhsdr_wpm = self.uhsdr_wpm
            ml_wpm = self._ml_decoder.detected_wpm if self._ml_decoder else 0
            if uhsdr_wpm > 0:
                self._start_bmorse(uhsdr_wpm, pitch)
            elif time.time() >= self._bmorse_spawn_time:
                best_wpm = ml_wpm if ml_wpm > 0 else self._wpm
                if ml_wpm > 0:
                    log.info("ML WPM pre-seed: %.1f kHz → %d WPM", self.rf_khz, ml_wpm)
                self._start_bmorse(best_wpm, pitch)
            return

        # Steady state: feed bmorse/hamfist (subprocess, if configured)
        if pcm_4k:
            if self.bmorse:
                self.bmorse.feed_pcm(pcm_4k)
            if self.hamfist:
                self.hamfist.feed_pcm(pcm_4k)

        # Second-pass bmorse fallback: spawn libbmorse when uhsdr hasn't decoded.
        # Skipped entirely on the v3 dispatcher path — dispatcher bmorse is
        # already running for this channel and a Python _LibBmorseDecoder
        # fallback would double-feed.
        if not self._bmorse_fallback_started and not self._use_pfb_dispatcher:
            if self._bmorse_fallback_time == 0 and self._bmorse_started:
                self._bmorse_fallback_time = time.time() + 20  # check after 20s
            if self._bmorse_fallback_time > 0 and time.time() >= self._bmorse_fallback_time:
                # Count REAL decoded chars (exclude [err] and bracket tags)
                real_chars = 0
                for d in self.decoders:
                    text = d.decoded_text
                    # Strip [err], [?], <xx> tags — count only real letters/digits/spaces
                    clean = re.sub(r'\[.*?\]|<.*?>', '', text)
                    real_chars += sum(1 for c in clean if c.isalnum())
                if real_chars < 20 and self._bmorse_bin:  # uhsdr struggling; only if bmorse configured
                    bmlib = _get_bmorse_lib()
                    if bmlib:
                        pitch_ch = self._ch_4k if self._ch_4k else self._ch_uhsdr
                        pitch = pitch_ch.detected_pitch if pitch_ch._pitch_detected else CW_TONE
                        ml_wpm = self._ml_decoder.detected_wpm if self._ml_decoder else 0
                        wpm = self.uhsdr_wpm or ml_wpm or 25
                        self._bmorse_fallback = _LibBmorseDecoder(
                            self.rf_khz, self.snr, freq=pitch,
                            sample_rate=BMORSE_RATE, wpm=wpm)
                        # Create lazy 4kHz channelizer for bmorse fallback
                        if self._ch_4k is None:
                            if self._pfb is not None:
                                self._ch_4k = PFBChannel(
                                    self.freq_offset, self._pfb,
                                    output_rate=BMORSE_RATE, normalize='peak',
                                    cw_fir_bw=400)
                            else:
                                self._ch_4k = Channelizer(
                                    self.freq_offset, self._ch_uhsdr.input_rate,
                                    BMORSE_RATE, normalize='peak', cw_fir_bw=400)
                        log.info("bmorse fallback: pitch=%d wpm=%d for %.1f kHz (uhsdr had %d real chars)",
                                 pitch, wpm, self.rf_khz, real_chars)
                self._bmorse_fallback_started = True

        # Feed bmorse fallback if active
        if pcm_4k and self._bmorse_fallback:
            self._bmorse_fallback.feed_pcm(pcm_4k)

    def read_engine_spots(self):
        """Legacy — cw_engine now returns text via read(), SpotTracker handles matching."""
        return []

    def read(self):
        """Returns list of (rf_khz, snr, new_text, accumulated_text, dec_id, dec_type, wpm)."""
        results = []
        if self._cw_engine:
            for di in range(self._cw_engine.decoder_count):
                text, wpm, speed = self._cw_engine.read_decoder_text(di)
                if text:
                    acc = self._cw_engine._accumulated
                    acc[di] = acc.get(di, '') + text
                    dec_type = 'primary'
                    dec_id = id(self._cw_engine) + di
                    results.append((self.rf_khz, self.snr, text, acc[di], dec_id, dec_type, wpm))
                    self.last_output = time.time()
        for d in self.decoders:
            text = d.read()
            if text:
                if not self._bmorse_started:
                    continue
                results.append((self.rf_khz, self.snr, text, d.decoded_text, id(d), 'primary', d.detected_wpm))
                self.last_output = time.time()
        for d in self._secondary_decoders:
            text = d.read()
            if text:
                if not self._bmorse_started:
                    continue
                results.append((self.rf_khz, self.snr, text, d.decoded_text, id(d), 'primary', d.detected_wpm))
                self.last_output = time.time()
        for d in ([self.bmorse] if self.bmorse else []) + \
                 ([self.hamfist] if self.hamfist else []) + \
                 ([self._bmorse_fallback] if self._bmorse_fallback else []):
            text = d.read()
            if text:
                results.append((self.rf_khz, self.snr, text, d.decoded_text, id(d), 'secondary', d.detected_wpm))
                self.last_output = time.time()
        # ITILA decoder: emits space-separated callsigns as 'primary' text
        for itila_ch in ([self._itila] if self._itila else []) + self._secondary_itila:
            text = itila_ch.read()
            if text:
                results.append((self.rf_khz, self.snr, text,
                                 text, id(itila_ch),
                                 'itila', itila_ch.detected_wpm))
                self.last_output = time.time()

        # Track CQ state: if any new text contains a CQ/QRZ pattern, mark time
        if results:
            all_new = ' '.join(r[2] for r in results)
            if CQ_PATTERNS.search(all_new):
                self._last_cq_time = time.time()
        return results

    def kill(self):
        if self._cw_engine:
            self._cw_engine.kill()
            self._cw_engine = None
        if self._itila:
            self._itila.kill()
            self._itila = None
        for ch in self._secondary_itila:
            ch.kill()
        self._secondary_itila = []
        for d in self.decoders:
            d.kill()
        for d in self._secondary_decoders:
            d.kill()
        self._secondary_decoders = []
        if self.bmorse:
            self.bmorse.kill()
        if self.hamfist:
            self.hamfist.kill()
        if self._bmorse_fallback:
            self._bmorse_fallback.kill()
            self._bmorse_fallback = None

    def all_processes(self):
        """Yield all subprocess decoders with (rf_khz, snr, process) tuples."""
        for d in self.decoders:
            yield self.rf_khz, self.snr, d
        if self.bmorse:
            yield self.rf_khz, self.snr, self.bmorse
        if self.hamfist:
            yield self.rf_khz, self.snr, self.hamfist


class InstanceManager:
    """Manages dynamic UHSDR decoder instances per detected signal.

    Multi-speed: spawns multiple decoder processes per signal at different
    WPM settings. Each gets the same channelized audio.
    """

    def __init__(self, sample_rate, decoder_bin='./uhsdr_cw',
                 max_instances=150, max_channels=None, signal_timeout=90,
                 speeds=None, bmorse_bin=None, hamfist_bin=None,
                 hamfist_scp=None, ml_model_path=None, ml_min_confidence=0.7,
                 ml_max_channels=20, use_dispatcher=False,
                 use_pfb_dispatcher=False, use_itila=False,
                 itila_ev_thresh=2.0, itila_window_sec=60.0,
                 itila_min_snr=8.0, itila_max_bins=200,
                 use_pfb_scanner=False, valid_calls=None,
                 cw_min_khz=0.0, cw_max_khz=99999.0,
                 enable_caller_spotting=True,
                 gate_timing_cost=False, timing_cost_max=30.0,
                 exclude_ft8_freqs=True, exclude_ft4_freqs=False, cw_whole_segment=False):
        self.valid_calls = valid_calls or set()
        self.sample_rate = sample_rate
        self.decoder_bin = decoder_bin
        self.bmorse_bin = bmorse_bin      # None = no bmorse
        self.hamfist_bin = hamfist_bin    # None = no HamFist
        self.hamfist_scp = hamfist_scp
        self.ml_model_path = ml_model_path  # None = no ML decoder
        self.ml_min_confidence = ml_min_confidence
        self.ml_max_channels = ml_max_channels  # cap ML to top-N SNR channels
        self.use_itila = bool(use_itila)
        self.itila_ev_thresh = float(itila_ev_thresh)
        self.itila_window_sec = float(itila_window_sec)
        self.itila_min_snr = float(itila_min_snr)
        self.itila_max_bins = int(itila_max_bins)
        self.use_pfb_scanner = bool(use_pfb_scanner)
        self.enable_caller_spotting = bool(enable_caller_spotting)
        # Plumbed through to _ItilaScanner; defaults gate-off, threshold 30.
        # Override via gate_timing_cost / timing_cost_max in sk_5band.json.
        self.gate_timing_cost = bool(gate_timing_cost)
        self.timing_cost_max  = float(timing_cost_max)
        self.cw_min_khz = float(cw_min_khz)
        self.cw_max_khz = float(cw_max_khz)
        # FT8/FT4 zone filters used when deriving per-band CW windows.
        # exclude_ft8: default True — FT8 carriers near the CW band are heavy
        #              and consistently spawn phantom bins that never decode CW.
        # exclude_ft4: default False per WF8Z — FT4 zones are less busy, CW
        #              regularly drifts into them during contests, worth
        #              scanning.  Override either in sk_5band.json.
        self.exclude_ft8_freqs = bool(exclude_ft8_freqs)
        self.exclude_ft4_freqs = bool(exclude_ft4_freqs)
        self.cw_whole_segment = bool(cw_whole_segment)   # see CW_SEGMENT_TOP_KHZ
        self._itila_scanner = None  # created lazily in update_signals once center_khz is known
        self._dcw_scanner = None    # chorus3: DeepCW's scanner beside it (role dcw)
        self.max_instances = max_instances  # total decoder process cap (legacy)
        # max_channels: max simultaneous signals — decoupled from decoder count
        # defaults to max_instances for backwards compat
        self.max_channels = max_channels if max_channels is not None else max_instances
        self.signal_timeout = signal_timeout
        self.speeds = speeds if speeds is not None else [0, 30]  # auto + 30 WPM
        # freq_key -> SignalGroup
        self.instances = {}
        self.center_khz = 0
        self._spectrum_tap = None   # feed_server.SpectrumTap when the GUI feed is on
        # WPM cache: freq_key -> last known WPM (survives signal eviction)
        self._wpm_cache = {}
        # Pileup persistence tracker: centroid_bin -> {'centroid': kHz, 'passes': int, 'last': time}
        # centroid_bin = round(freq_khz * 5) / 5  (200 Hz grid)
        self._pileup_history = {}
        # Shared PFB channelizer — only needed by uhsdr/bmorse decoders.
        # Skip when decoder_speeds is empty and bmorse is unconfigured to
        # avoid ~200ms of wasted Python filtering per feed_all_iq call.
        _need_pfb = (bool(speeds) or bmorse_bin is not None) and sample_rate == 192000
        self._pfb = PFBChannelizer(input_rate=sample_rate) if _need_pfb else None
        # libcw_dispatcher.so fan-out (experimental). When enabled, uhsdr
        # decoders are routed via the C++ dispatcher so the per-IQ-block
        # fanout runs in OpenMP instead of a GIL-serialized Python loop.
        # use_pfb_dispatcher (v2) takes precedence over use_dispatcher (v1).
        self.use_pfb_dispatcher = bool(use_pfb_dispatcher)
        self.use_dispatcher = bool(use_dispatcher) and not self.use_pfb_dispatcher
        if self.use_dispatcher or self.use_pfb_dispatcher:
            # Pre-provision the pool so all add_channel calls can succeed.
            # At max_channels logical signals × up to ~9 uhsdr instances
            # per signal (5 fixed speeds + 2 secondary pitches × 2 speeds),
            # we want ~9× headroom. Round up.
            _set_dispatcher_max_channels(self.max_channels * 16)
            if _get_cw_dispatcher_lib() is None:
                log.warning("dispatcher enabled but libcw_dispatcher.so not loaded — falling back")
                self.use_dispatcher = False
                self.use_pfb_dispatcher = False
        if self.use_pfb_dispatcher and self._pfb is not None:
            # Init the C++ PFB to match the Python PFBChannelizer geometry
            # (so a SignalGroup at offset X computes the same bin in both).
            ok = _pfb_dispatcher_init(
                input_rate=self._pfb.input_rate,
                n_chan=self._pfb.N_CHAN,
                oversample=self._pfb.OVERSAMPLE,
                taps_per_chan=self._pfb.TAPS_PER_CHAN)
            if not ok:
                log.warning("cw_disp_init_pfb failed — disabling v2 path")
                self.use_pfb_dispatcher = False

    def update_signals(self, signals, center_khz, wpm_hint=0):
        """Update instance list based on detected signals.

        signals:  list of (offset_hz, snr_db) from FFT
        wpm_hint: ML-estimated WPM for this batch (0 = use default 30).
        """
        self.center_khz = center_khz
        now = time.time()

        # Lazily create or re-center the ITILA scanner when center_khz is known.
        if self.use_itila:
            if self._itila_scanner is None:
                # Derive per-band CW limits.  Preferred path: IARU R2 band-
                # plan lookup (gets the right segment whether the receiver
                # center is above, inside, or below the CW band).  Falls
                # back to the old "20-100 kHz below center" heuristic if
                # the band isn't in the table.
                bmin, bmax = self.cw_min_khz, self.cw_max_khz
                skips = []
                if bmin == 0 or center_khz < bmin - 100 or center_khz > bmax + 100:
                    auto = _derive_cw_window(
                        center_khz,
                        exclude_ft8=self.exclude_ft8_freqs,
                        exclude_ft4=self.exclude_ft4_freqs,
                        whole_segment=self.cw_whole_segment)
                    if auto:
                        bmin, bmax = auto
                        if self.cw_whole_segment:
                            # no higher than the flat part of the span (BAND_EDGE_MARGIN), never below the old top
                            old_hi = _derive_cw_window(center_khz, self.exclude_ft8_freqs, self.exclude_ft4_freqs)[1]
                            flat = center_khz + self.sample_rate * (0.5 - BAND_EDGE_MARGIN) / 1000.0
                            bmax = max(old_hi, min(bmax, flat))
                            half = self.sample_rate / 2000.0
                            skips = [z for z in _cw_skip_zones(bmin, bmax, self.exclude_ft8_freqs,
                                                               self.exclude_ft4_freqs)
                                     if z[1] >= center_khz - half and z[0] <= center_khz + half]
                        log.info("CW window for %.0f kHz: [%.0f, %.0f] kHz "
                                 "(ft8_excl=%s ft4_excl=%s whole_segment=%s skip=%s)",
                                 center_khz, bmin, bmax,
                                 self.exclude_ft8_freqs, self.exclude_ft4_freqs,
                                 self.cw_whole_segment,
                                 ' '.join('%.1f-%.1f' % z for z in skips) or '-')
                    else:
                        bmin = center_khz - 100
                        bmax = center_khz - 20
                        log.warning("CW window for %.0f kHz: no band-plan "
                                    "match, using fallback [%.0f, %.0f] kHz",
                                    center_khz, bmin, bmax)
                self.decode_khz = _decode_span(bmin, bmax, center_khz, self.sample_rate)
                if self.decode_khz[1] <= self.decode_khz[0]:
                    # a receiver for a band's digital dials only (6m digital at 50290 kHz): its CW
                    # segment is outside the span, so the scanner finds no bins and decodes no CW
                    log.info("CW window for %.0f kHz: the band's CW segment [%.0f, %.0f] kHz is outside "
                             "this receiver's span: no CW here", center_khz, bmin, bmax)
                self._itila_scanner = _ItilaScanner(
                    self.sample_rate, center_khz,
                    ev_thresh=self.itila_ev_thresh,
                    window_sec=self.itila_window_sec,
                    min_snr=float(self.itila_min_snr),
                    band_min_khz=bmin,
                    band_max_khz=bmax,
                    max_bins=int(self.itila_max_bins),
                    use_pfb=self.use_pfb_scanner,
                    valid_calls=getattr(self, 'valid_calls', None),
                    enable_caller_spotting=self.enable_caller_spotting,
                    gate_timing_cost=getattr(self, 'gate_timing_cost', False),
                    timing_cost_max=getattr(self, 'timing_cost_max', 30.0))
                if _chorus3:            # chorus3: DeepCW's own scanner on the same span, its words streamed
                    self._dcw_scanner = _ItilaScanner(
                        self.sample_rate, center_khz,
                        ev_thresh=self.itila_ev_thresh,
                        window_sec=self.itila_window_sec,
                        min_snr=float(self.itila_min_snr),
                        band_min_khz=bmin,
                        band_max_khz=bmax,
                        max_bins=int(self.itila_max_bins),
                        valid_calls=getattr(self, 'valid_calls', None),
                        enable_caller_spotting=self.enable_caller_spotting,
                        role='dcw')
                for scn in (self._itila_scanner, getattr(self, '_dcw_scanner', None)):
                    sc = getattr(scn, '_sc', None)
                    if scn is None:
                        continue
                    if _bins_paused and sc is not None:
                        _pause_scanner(sc, True)
                    for lo, hi in skips:
                        if sc is None or not sc.exclude(lo * 1000.0, hi * 1000.0, CW_SKIP_HOLD_SEC):
                            log.warning("CW window: cannot skip %.1f-%.1f kHz (no exclusion zones in this scanner)", lo, hi)
            else:
                self._itila_scanner.center_khz = center_khz
                if getattr(self, '_dcw_scanner', None) is not None:
                    self._dcw_scanner.center_khz = center_khz

        # In ITILA-only mode (no decoders) the scanner handles everything;
        # skip the SignalGroup machinery entirely.
        itila_only = (self.use_itila and not self.speeds and not self.bmorse_bin
                      and not self.hamfist_bin and not self.ml_model_path)
        if itila_only:
            return

        # Mark existing groups as seen if signal still present.
        # Use 150 Hz hysteresis: FFT peaks can wander ±50 Hz between rescans
        # (different noise floor, slightly different signal level). Without this,
        # a 51 Hz drift resets the SignalGroup, killing ITILA's 120s accumulation.
        matched_keys = set()
        for offset, snr in signals:
            best_key = None
            best_dist = 150  # Hz — hysteresis window; FFT peaks can wander ±50 Hz
            for k in self.instances:
                d = abs(offset - k)
                if d < best_dist:
                    best_dist = d
                    best_key = k
            if best_key is not None:
                self.instances[best_key].last_seen = now
                self.instances[best_key].snr = max(self.instances[best_key].snr, snr)
                matched_keys.add(best_key)

        spd = wpm_hint if wpm_hint > 0 else 25  # default 25 (contest CW center)

        # Spawn new SignalGroup for new signals
        for offset, snr in sorted(signals, key=lambda x: -x[1]):
            key = int(round(offset / 100)) * 100
            # Skip if already matched to an existing group within 150 Hz
            if any(abs(offset - k) < 150 for k in matched_keys):
                continue
            if key in self.instances:
                continue
            if abs(offset) < 100:  # skip DC
                continue
            if len(self.instances) >= self.max_channels:
                # Evict the lowest-SNR group if new signal is stronger.
                # WPM-aware: protect slow/weak DX (≤20 WPM) from being
                # bumped by fast contest stations (>20 WPM). SDC does
                # this with pile-up spatial classification; we use WPM
                # as a proxy since DX stations are typically slower.
                if not self.instances:
                    break
                weakest_key = min(self.instances, key=lambda k: self.instances[k].snr)
                weakest = self.instances[weakest_key]
                incumbent_wpm = weakest.uhsdr_wpm

                # Determine eviction threshold based on WPM
                if (incumbent_wpm > 0 and incumbent_wpm <= 20):
                    # Incumbent is slow (likely DX/CQ) — protect it.
                    # Require 10 dB margin to evict, not the default 3.
                    eviction_margin = 10
                else:
                    eviction_margin = 3  # default: challenger must be ≥3 dB stronger

                if snr <= weakest.snr + eviction_margin:
                    break  # new signal not strong enough to justify eviction
                evicted = self.instances.pop(weakest_key)
                # Cache WPM from evicted signal for future respawns
                evicted_wpm = evicted.uhsdr_wpm
                if evicted_wpm > 0:
                    self._wpm_cache[weakest_key] = evicted_wpm
                log.info("Evicted %.1f kHz (%+.0f dB, %d WPM) for %.1f kHz (%+.0f dB) [margin=%d]",
                         center_khz + weakest_key/1000, evicted.snr,
                         evicted_wpm if evicted_wpm else 0,
                         center_khz + offset/1000, snr, eviction_margin)
                evicted.kill()

            rf_khz = center_khz + offset / 1000
            # Use cached WPM if available, otherwise default
            cached_wpm = self._wpm_cache.get(key, 0)
            signal_wpm = cached_wpm if cached_wpm > 0 else spd
            # Gate ML to top-N channels by SNR (signals sorted strongest-first)
            ml_count = sum(1 for g in self.instances.values() if g._ml_decoder is not None)
            use_ml = self.ml_model_path if ml_count < self.ml_max_channels else None
            group = SignalGroup(
                offset, rf_khz, self.sample_rate, snr,
                decoder_bin=self.decoder_bin,
                speeds=self.speeds,
                bmorse_bin=self.bmorse_bin,
                hamfist_bin=self.hamfist_bin,
                hamfist_scp=self.hamfist_scp,
                wpm=signal_wpm,
                ml_model_path=use_ml,
                ml_min_confidence=self.ml_min_confidence,
                pfb=self._pfb,
                use_dispatcher=self.use_dispatcher,
                use_pfb_dispatcher=self.use_pfb_dispatcher,
                use_itila=self.use_itila,
                center_khz=self.center_khz,
                itila_ev_thresh=self.itila_ev_thresh,
                itila_window_sec=self.itila_window_sec,
            )
            self.instances[key] = group
            extras = ('+bmorse' if self.bmorse_bin else '') + \
                     ('+hamfist' if self.hamfist_bin else '') + \
                     ('+itila' if self.use_itila else '')
            log.info("Spawned %d decoders: %.1f kHz (offset %+.0f Hz, +%.0f dB, speeds %s%s)",
                     group.count, rf_khz, offset, snr,
                     [s if s > 0 else 'auto' for s in self.speeds], extras)

        # Kill groups when signal is truly gone
        dead = []
        for key, group in self.instances.items():
            last_activity = max(group.last_seen, group.last_output)
            if now - last_activity > self.signal_timeout:
                dead.append(key)
        for key in dead:
            group = self.instances.pop(key)
            # Cache WPM for future respawns
            dead_wpm = group.uhsdr_wpm
            if dead_wpm > 0:
                self._wpm_cache[key] = dead_wpm
            log.info("Killed %d decoders: %.1f kHz (%d chars total)",
                     group.count, group.rf_khz, group.total_chars)
            group.kill()

        # WPM speed lock-in: prune redundant uhsdr speed instances once WPM is stable.
        # Each surviving group that has locked WPM goes from len(speeds) decoders → 1,
        # freeing dispatcher channel slots for new signals.
        for group in self.instances.values():
            group.prune_to_locked_speed()

    def feed_all_iq(self, i_samples, q_samples):
        """Feed IQ to all SignalGroups — each runs its shared channelizer."""
        # v2 PFB-fed dispatcher: one C call runs PFB + per-channel fanout +
        # uhsdr_feed for every PFB-aware channel. We still need the Python
        # PFBChannelizer for the bmorse 4 kHz leg if any group uses it.
        if self.use_pfb_dispatcher:
            import ctypes as _ct
            i_arr = np.ascontiguousarray(np.asarray(i_samples, dtype=np.float32))
            q_arr = np.ascontiguousarray(np.asarray(q_samples, dtype=np.float32))
            n = int(i_arr.size)
            lib = _cw_disp_lib
            h = _cw_disp_handle
            if lib and h and n > 0:
                lib.cw_disp_feed_iq(
                    h,
                    i_arr.ctypes.data_as(_ct.POINTER(_ct.c_float)),
                    q_arr.ctypes.data_as(_ct.POINTER(_ct.c_float)),
                    n)

        # Run Python PFB once for all channels (if available). v2 still
        # needs this for the bmorse 4 kHz leg; v1 needs it for everything.
        if self._pfb is not None:
            self._pfb.process(i_samples, q_samples)
        for group in list(self.instances.values()):
            group.feed_iq(i_samples, q_samples)
        if self._itila_scanner is not None:
            self._itila_scanner.feed_iq(i_samples, q_samples)
        if getattr(self, '_dcw_scanner', None) is not None:
            self._dcw_scanner.feed_iq(i_samples, q_samples)
        if self._spectrum_tap is not None:
            self._spectrum_tap.feed_iq(i_samples, q_samples)

        # If the C++ dispatcher is enabled, every _DispDecoder.feed_pcm call
        # above just stashed bytes. Now drive one batched feed + drain for
        # the whole IQ block (single C call, runs fanout in OpenMP).
        if self.use_dispatcher:
            _dispatcher_flush()
        if self.use_pfb_dispatcher:
            _pfb_dispatcher_drain()

    def collect_all(self):
        """Read decoded text from all groups.

        Returns list of (rf_khz, snr, new_text, accumulated_text, dec_id, dec_type).
        """
        results = []
        for group in list(self.instances.values()):
            results.extend(group.read())
        if self._itila_scanner is not None:
            results.extend(self._itila_scanner.collect())
        if getattr(self, '_dcw_scanner', None) is not None:    # chorus3: DeepCW's streamed words and closed bins only
            results.extend(r for r in self._dcw_scanner.collect()
                           if getattr(r, 'closed', False) or getattr(r, 'decoder', '') == 'dcw3')
        return results

    def collect_engine_spots(self):
        """Read pre-validated spots from C++ cw_engine channels."""
        spots = []
        for group in list(self.instances.values()):
            spots.extend(group.read_engine_spots())
        return spots

    def kill_all(self):
        # Terminate all subprocesses simultaneously, then wait in batch.
        # Sequential kill() with wait(timeout=2) per process can take minutes
        # with 800+ decoders. Batch terminate → short wait → SIGKILL stragglers.
        import subprocess as _sp
        procs = []
        for group in self.instances.values():
            for d in list(group.decoders) + list(group._secondary_decoders):
                if getattr(d, 'process', None):
                    try: d.process.stdin.close()
                    except: pass
                    try: d.process.terminate()
                    except: pass
                    procs.append(d.process)
                    d.process = None
            for attr in ('bmorse', 'hamfist', '_bmorse_fallback', '_cw_engine'):
                obj = getattr(group, attr, None)
                if obj and getattr(obj, 'process', None):
                    try: obj.process.stdin.close()
                    except: pass
                    try: obj.process.terminate()
                    except: pass
                    procs.append(obj.process)
                    obj.process = None
        # Wait up to 3s total for all to exit, then SIGKILL remainder
        import time as _t
        deadline = _t.time() + 3.0
        for p in procs:
            remaining = max(0.05, deadline - _t.time())
            try: p.wait(timeout=remaining)
            except:
                try: p.kill()
                except: pass
        self.instances.clear()
        if self._itila_scanner is not None:
            self._itila_scanner.kill()
            self._itila_scanner = None
        if getattr(self, '_dcw_scanner', None) is not None:
            self._dcw_scanner.kill()
            self._dcw_scanner = None

    def detect_pileups(self, spotted_freqs=None, now=None):
        """Detect confirmed pileup clusters — corrected geometry.

        now: override timestamp for persistence checks. Pass the audio-file
             simulation time (t_now) in file mode so persistence isn't
             measured in wall-clock seconds (which run 3-4× faster than
             audio time when processing is slow). Pass None in live mode
             to use time.time().

        Pileup geometry (from operating experience):
          - DX station transmits BELOW the cluster, listens in the pileup zone
          - Callers pile up ABOVE the DX listen frequency, spreading further upward
            as the pileup grows
          - The cluster FLOOR (lowest active caller) is the most stable anchor;
            the top grows upward over time
          - Inferred DX TX frequency = cluster floor − DX_OFFSET (typically 1-3 kHz below)

        Filters applied in order:
          1. Size ≥ 3 active non-CQ channels within 1 kHz span
          1b. Digital mode exclusion: cluster floor not within ±2 kHz of a known
              FT8/FT4 frequency (160m–6m). These produce tight non-CQ clusters
              that pass all other filters.
          2. Floor persistence: cluster floor stays within ±500 Hz between passes
             (≤ 90 s gap).  Floor may drift upward — that's normal pileup growth.
          3. No existing spot within ±1.5 kHz of cluster floor
          4. Uniform cluster SNR: no member ≥ 20 dB below cluster max
             (rejects contest QSOs where one dominant station skews the spread)

        spotted_freqs: set of kHz values recently spotted by SpotTracker.
                       Pass None to skip filter 3.

        Returns list of confirmed pileup dicts:
            floor_khz   — lowest caller frequency (kHz); closest to DX listen freq
            top_khz     — highest caller frequency (kHz)
            size        — number of active channels in cluster
            snr_max     — peak SNR in cluster
            dx_tx_khz   — inferred DX TX frequency (floor − DX_OFFSET); spawn decoder here
            members     — list of member channel frequencies (kHz)
            passes      — number of detection passes this cluster has persisted
        """
        wall_now = time.time()
        if now is None:
            now = wall_now
        CQ_GRACE        = 120.0  # s after last CQ before channel counts as non-CQ
        ACTIVE_WIN      = 45.0   # s since last_seen to be considered active
        CLUSTER_HZ      = 1000.0 # total span: callers within 1 kHz = typical pileup width
        MIN_SIZE        = 3      # filter 1
        FLOOR_DRIFT     = 1.0    # kHz — filter 2: floor may shift ≤1 kHz between passes
        PERSIST_MAX_GAP = 90.0   # s — filter 2: max gap between passes
        MIN_PASSES      = 2      # filter 2: passes before confirmed
        SPOT_RADIUS     = 1.5    # kHz — filter 3: no spot within this radius of floor
        SNR_SPREAD      = 20.0   # dB — filter 4: max spread across cluster members
        DX_OFFSET       = 1.5    # kHz below cluster floor where DX is likely transmitting

        # --- Build candidate list: active, has output, not recently CQ ---
        # Use wall_now for last_seen / _last_cq_time — those are wall-clock timestamps
        candidates = []
        for group in self.instances.values():
            if wall_now - group.last_seen > ACTIVE_WIN:
                continue
            if group.total_chars == 0:
                continue
            if group._last_cq_time > 0 and wall_now - group._last_cq_time < CQ_GRACE:
                continue
            candidates.append(group)

        # Expire stale history entries regardless
        stale = [k for k, v in self._pileup_history.items()
                 if now - v['last'] > PERSIST_MAX_GAP * 2]
        for k in stale:
            del self._pileup_history[k]

        if len(candidates) < MIN_SIZE:
            return []

        candidates.sort(key=lambda g: g.rf_khz)

        # --- Sliding-window raw cluster detection ---
        raw_clusters = []
        i = 0
        while i < len(candidates):
            j = i
            while j < len(candidates) and \
                  (candidates[j].rf_khz - candidates[i].rf_khz) * 1000 <= CLUSTER_HZ:
                j += 1
            window = candidates[i:j]
            if len(window) >= MIN_SIZE:
                freqs = [g.rf_khz for g in window]
                snrs  = [g.snr    for g in window]
                raw_clusters.append({
                    'floor':   min(freqs),
                    'top':     max(freqs),
                    'size':    len(window),
                    'snr_max': max(snrs),
                    'snr_min': min(snrs),
                    'members': freqs,
                })
                i = j
            else:
                i += 1

        # Diagnostic: log every raw cluster before filtering
        log.debug("PILEUP_RAW: %d candidates, %d raw clusters",
                  len(candidates), len(raw_clusters))
        for cl in raw_clusters:
            log.debug("PILEUP_RAW: floor=%.1f top=%.1f size=%d snr=[%d..%d] members=%s",
                      cl['floor'], cl['top'], cl['size'],
                      cl['snr_min'], cl['snr_max'],
                      ','.join('%.1f' % f for f in cl['members']))

        # Digital mode exclusion zones — ±2 kHz around known FT8/FT4 frequencies.
        # These produce tight clusters of non-CQ signals that pass all other filters.
        DIGITAL_EXCL_KHZ = [
            1840.0,   # 160m FT8
            3573.0,   # 80m FT8
            7047.0,   # 40m FT4
            7074.0,   # 40m FT8
            10136.0,  # 30m FT8
            14074.0,  # 20m FT8
            14080.0,  # 20m FT4
            18100.0,  # 17m FT8
            21074.0,  # 15m FT8
            24915.0,  # 12m FT8
            28074.0,  # 10m FT8
            28180.0,  # 10m FT4
            50313.0,  # 6m FT8
        ]
        DIGITAL_EXCL_RADIUS = 2.0  # kHz

        confirmed = []
        for cl in raw_clusters:
            floor = cl['floor']

            # Filter 1b: reject clusters near known digital mode frequencies
            excl_hit = next((f for f in DIGITAL_EXCL_KHZ
                             if abs(floor - f) <= DIGITAL_EXCL_RADIUS), None)
            if excl_hit is not None:
                log.debug("PILEUP_DBG: floor=%.1f excluded — within %.1f kHz of digital freq %.1f",
                          floor, abs(floor - excl_hit), excl_hit)
                continue

            # Filter 2: floor persistence — find matching history entry by floor proximity
            matched_key = None
            for k, entry in self._pileup_history.items():
                if abs(entry['floor'] - floor) <= FLOOR_DRIFT:
                    matched_key = k
                    break
            if matched_key is not None:
                entry = self._pileup_history[matched_key]
                if now - entry['last'] <= PERSIST_MAX_GAP:
                    entry['passes'] += 1
                    entry['last']    = now
                    entry['floor']   = floor  # update to latest observed floor
                else:
                    entry['passes']  = 1
                    entry['last']    = now
                    entry['floor']   = floor
            else:
                matched_key = id(cl)
                self._pileup_history[matched_key] = {
                    'floor': floor, 'passes': 1, 'last': now
                }

            passes = self._pileup_history[matched_key]['passes']
            if passes < MIN_PASSES:
                log.debug("PILEUP_DBG: floor=%.1f passes=%d < %d (need more)",
                          floor, passes, MIN_PASSES)
                continue

            # Filter 3: no existing spot near the cluster floor
            if spotted_freqs:
                blocking = [sf for sf in spotted_freqs if abs(sf - floor) <= SPOT_RADIUS]
                if blocking:
                    log.debug("PILEUP_DBG: floor=%.1f blocked by spot at %.1f",
                              floor, blocking[0])
                    continue

            # Filter 4: uniform cluster SNR
            spread = cl['snr_max'] - cl['snr_min']
            if spread > SNR_SPREAD:
                log.debug("PILEUP_DBG: floor=%.1f SNR spread=%.0f > %.0f (max=%d min=%d)",
                          floor, spread, SNR_SPREAD, cl['snr_max'], cl['snr_min'])
                continue

            dx_tx = floor - DX_OFFSET
            confirmed.append({
                'floor_khz':  floor,
                'top_khz':    cl['top'],
                'size':       cl['size'],
                'snr_max':    cl['snr_max'],
                'dx_tx_khz':  dx_tx,
                'members':    cl['members'],
                'passes':     self._pileup_history[matched_key]['passes'],
            })

        return confirmed

    @property
    def count(self):
        return sum(g.count for g in self.instances.values())


# --- Morse-aware character-confusion table --------------------------------
# Used by SpotTracker._scp_bucket to constrain SCP edit-1 corrections to
# real CW decoder confusions (insert/delete of dit-dah elements) rather
# than arbitrary letter substitutions. Letter-edit-1 treated N=`-.` and
# W=`.--` as neighbors and silently rewrote NT2J → WT2J on 2026-05-15
# even though no real decoder confuses N for W. This table is used to
# generate per-character neighbor sets where each pair is within
# `_MORSE_MAX_INDEL` insert/delete operations on the dit-dah sequence.

_MORSE_TABLE = {
    'A': '.-',    'B': '-...',  'C': '-.-.',  'D': '-..',   'E': '.',
    'F': '..-.',  'G': '--.',   'H': '....',  'I': '..',    'J': '.---',
    'K': '-.-',   'L': '.-..',  'M': '--',    'N': '-.',    'O': '---',
    'P': '.--.',  'Q': '--.-',  'R': '.-.',   'S': '...',   'T': '-',
    'U': '..-',   'V': '...-',  'W': '.--',   'X': '-..-',  'Y': '-.--',
    'Z': '--..',
    '0': '-----', '1': '.----', '2': '..---', '3': '...--',
    '4': '....-', '5': '.....', '6': '-....', '7': '--...',
    '8': '---..', '9': '----.',
}

_MORSE_MAX_INDEL = 2  # accept char swap iff dit-dah codes within 2 ins/del


def _morse_indel_distance(a, b):
    """Levenshtein with substitution disallowed — only insert/delete.
    Equivalent to len(a) + len(b) - 2*LCS(a, b). Captures the CW
    decoder failure mode where elements get eaten by fades or
    hallucinated from noise; rejects mid-character dit↔dah swaps
    which require precise mistiming and rarely occur."""
    n, m = len(a), len(b)
    prev = [0] * (m + 1)
    for i in range(1, n + 1):
        curr = [0] * (m + 1)
        for j in range(1, m + 1):
            if a[i - 1] == b[j - 1]:
                curr[j] = prev[j - 1] + 1
            else:
                curr[j] = max(prev[j], curr[j - 1])
        prev = curr
    return n + m - 2 * prev[m]


def _build_morse_confusable_map(max_indel):
    """For each char in _MORSE_TABLE, the frozenset of other chars
    whose Morse code is within `max_indel` insert/delete operations.
    Real CW confusions (E↔I, R↔N↔G, S↔H↔5, B↔D, U↔V, C↔K) appear at
    distance ≤2. Aurally distinct pairs (N↔W, K↔V, I↔W) sit at ≥3
    and are excluded."""
    out = {}
    chars = list(_MORSE_TABLE.keys())
    for c1 in chars:
        m1 = _MORSE_TABLE[c1]
        neighbors = {c2 for c2 in chars
                     if c2 != c1 and _morse_indel_distance(m1, _MORSE_TABLE[c2]) <= max_indel}
        out[c1] = frozenset(neighbors)
    return out


_MORSE_CONFUSABLE = _build_morse_confusable_map(_MORSE_MAX_INDEL)


# -----------------------------------------------------------------------------
# SpotIntent — structured channel between decoders that already know what call
# they extracted (currently just _ItilaScanner) and SpotTracker.  Replaces the
# synthetic "CQ <call> " string IPC for ITILA; uhsdr_cw / bmorse / hamfist
# continue to emit streamed text via the legacy path.
#
# Why this exists: the string channel forced tracker.process() to re-parse
# what the scanner already knew (call identity, runner-vs-caller, window
# boundary).  That re-parsing produced an entire class of bugs — see
# docs/scanner_tracker_ipc_refactor.md and the K0TG/N4BA worked example.
# Carrying the structured fields directly eliminates the ambiguity at the
# source.
# -----------------------------------------------------------------------------
from dataclasses import dataclass, field

@dataclass
class SpotIntent:
    call:      str         # callsign as extracted (uppercase, no slash strip)
    freq_khz:  float
    snr_db:    float
    wpm:       int
    is_runner: bool        # True = Path 1 (call extracted adjacent to CQ trigger)
                           # False = Path 2 (caller-spotting, repeated calls in
                           # rolling buffer after a recent CQ on this bin)
    raw_text:  str = ''    # window's primary_text — telemetry / debug only
    window_id: int = 0     # monotonic per-bin counter; lets downstream group
                           # multiple intents from one window without text reparse
    bin_id:    int = 0     # id(bin_state) — stable for bin lifetime
    window_text: str = ''  # spot_rule "repeat": whole decoded text, call empty
    snr500: float = None   # itila2_snr_decoder: SNR in 500 Hz the spot reports; snr_db still ranks copies
    bin_seq: int = 0       # Gated Rule: the bin's never-reused id
    closed: bool = False   # Gated Rule: the bin closed; its buffer goes
    cost: float = None     # Gated Rule: the decode's cost; a window keeps its lower-cost copy
    word_snr: list = None  # Gated Rule: each word's own SNR, in window_text's word order (gate 7's levels)
    decoder: str = 'itila2'  # cw_decoder chorus: which decoder's text the window is ('deepcw' goes to the chorus rule)
    decode: tuple = None   # cw_decoder itila3: one committed word's (t0, t1, bf), window_text the word


def _emit_intent(st, f_khz, call, wpm, is_runner, raw_text=''):
    """Construct + append a SpotIntent to a scanner-bin pending queue.

    Centralizes intent construction so all three ITILA emit paths
    (_process_ready, _process_ready_c, async_main C-drain) build records
    identically.  Auto-increments bin's window_id counter.
    """
    intent = SpotIntent(
        call=call, freq_khz=f_khz, snr_db=st['snr'], wpm=wpm,
        is_runner=is_runner,
        raw_text=raw_text[:80] if raw_text else '',
        window_id=st['window_id_next'],
        bin_id=id(st),
    )
    st['window_id_next'] += 1
    st['pending'].append(intent)


def _route_c_results(buf, n, scanners, valid_calls, batch, now):
    """The C decode loop's results (n ScDecodeResult in buf) to their bins: live from hpsdr_poll_results,
    file mode (itila_file_c_decode) from itila_sc_decode_ready, so a replay takes the live decode path."""
    import ctypes as _ct
    it3 = getattr(scanners[0], '_it3', _itila3_mode) if len(scanners) == 1 else _itila3_mode
    if it3:          # itila3's own record: one committed word each
        return _route_it3_words(buf, n, scanners, valid_calls, now)
    result_size = RESULT_SIZE
    for i in range(n):
        off = i * result_size
        f_hz = _ct.c_double.from_buffer(buf, off).value
        snr = _ct.c_double.from_buffer(buf, off + 8).value
        wpm = _ct.c_int.from_buffer(buf, off + 16).value
        snr500 = _ct.c_float.from_buffer(buf, off + 20).value   # itila2_snr_decoder, NAN if none
        snr500 = (snr500 if _snr_decoder and _scanner_lib_path == _SCANNER_LIBS['itila2']
                  and snr500 == snr500 else None)   # NaN != NaN; itila's scanner leaves 0 there
        raw = buf[off+24:off+280].split(b'\0')[0].decode('ascii', errors='replace')
        cost = _ct.c_double.from_buffer(buf, off + 280).value
        words = _result_words(buf, off)
        if not raw:
            continue
        f_khz = f_hz / 1000.0
        log.info("ITILA raw %.1f kHz cost=%.2f%s%s: %r", f_khz, cost, _raw_snr(snr, snr500),
                 _raw_wdb(words), raw[:400])
        if _gui_feed:
            _gui_feed.publish_window(f_khz, raw, wpm, snr500 if _snr_decoder else snr, cost)
        # Find or create bin state for ticker tape
        scanner = next((s for s in scanners if s), None)
        # Timing-cost gate (gated off by default at scanner-level).
        # Drop the whole decode window's downstream processing when
        # segmentation is too sloppy and the gate is enabled.
        if scanner and getattr(scanner, 'gate_timing_cost', False) \
                and cost > getattr(scanner, 'timing_cost_max', 30.0):
            log.info("ITILA cost-gate %.1f kHz: dropped raw (cost=%.2f > %.2f)",
                     f_khz, cost, scanner.timing_cost_max)
            continue
        if not scanner:
            continue
        if f_hz not in scanner._bins:
            scanner._bins[f_hz] = {
                'h100': None, 'h200': None, 'pending': [],
                'wpm': 0, 'snr': 0.0, 'text_buf': '',
                'spotted': set(), 'last_cq_time': 0.0,
                'window_id_next': 0, 'bin_seq': _new_bin_seq(f_hz),
            }
        st = scanner._bins[f_hz]
        st['c_seen'] = now   # its C bin is alive: see collect()
        st['snr'] = snr
        if _snr_decoder:
            st['snr500'] = snr500
        if wpm > 0:
            st['wpm'] = wpm
        st['text_buf'] = (st['text_buf'] + ' ' + raw)[-512:]
        if CQ_PATTERNS.search(raw):
            st['last_cq_time'] = now
        if _spot_rule_on:
            if _bin_liveness and _copies_known_runner(raw, valid_calls):
                for isc in scanners:          # the bin is in its own band's scanner only
                    if isc and isc._sc:
                        isc._sc._lib.itila_sc_mark_evidence(isc._sc._h, _ct.c_double(f_hz))
            _emit_window(st, f_khz, raw, wpm, batch, cost, words)
            continue
        call = _itila_extract_cq_call(raw, valid_calls)
        if call and call not in st['spotted']:
            st['spotted'].add(call)
            _emit_intent(st, f_khz, call, wpm, is_runner=True, raw_text=raw)
            log.info("ITILA scan %.1f kHz: %s %d WPM (raw: %s)",
                     f_khz, call, wpm, raw[:60])
        elif now - st['last_cq_time'] < 120.0:
            # runner-only context extraction (see _process_ready)
            call = _itila_extract_cq_call(st['text_buf'], valid_calls)
            if call and call not in st['spotted']:
                st['spotted'].add(call)
                _emit_intent(st, f_khz, call, wpm, is_runner=True, raw_text=raw)
                log.info("ITILA context %.1f kHz: %s %d WPM",
                         f_khz, call, wpm)

def _rule4_feed(read, now):
    """spot_rule4_log: one ledger read to Rule4, and its verdicts that settled, about once a second (logged by it)."""
    global _rule4_t
    if _rule4 is None:
        return
    _rule4.on_read(read)
    if now - _rule4_t >= 1.0:
        _rule4_t = now
        _rule4.tick(now)


def _rule4_attach(tracker, cfg):
    """spot_rule4_log (chorus4, off by default): the ledger's own spot rule beside chorus4's, logging what it would spot
    and hold (RULE4 lines); it decides nothing yet. Its data are the node's: patt3ch, MASTER.SCP, RBN's counts, the
    known call list, the bad calls, the notched frequencies, the beacons."""
    global _rule4
    if _ledger is None or not cfg.get('spot_rule4_log'):
        return
    from spot_rule4 import Patterns, Rule4
    rule = getattr(tracker, "spot_rule", None)
    scp = _scp_lookup(cfg) or (lambda c: False)
    _rule4 = Rule4(_ledger, Patterns.load(str(_fetch_rbn_files(cfg))),
                   known=(rule.listed if rule is not None and rule.listed is not None else (lambda c: False)),
                   scp=scp,
                   rbn_skimmers=(rule.clip_strength if rule is not None and rule.clip_strength is not None else (lambda c: 0)),
                   banned=(rule.banned if rule is not None else ()),
                   notched=(rule.notched if rule is not None else ()),
                   beacons=(rule.beacon_homes if rule is not None else {}))
    log.info("spot_rule4_log: the ledger's spot rule runs beside chorus4's, logging RULE4 verdicts (deciding nothing)")


def _ledger_attach(tracker, cfg=None):
    """cw_decoder chorus4: both chorus rules read the frequency ledger (gate 4: busted copy, clip and padded calls)."""
    if _ledger is None:
        return
    rules = [getattr(tracker, n, None) for n in ("spot_rule", "chorus_rule")]
    for rule in rules:
        if rule is not None and getattr(rule, "streaming", False):
            rule.ledger = _ledger
    if all(r is not None for r in rules):
        rules[0].peer, rules[1].peer = rules[1], rules[0]     # gate 13 reads both decoders' signs
    log.info("cw_decoder chorus4: the rules read the ledger (gate 4), keep their memories by audio time, in audio "
             "order, and gate 13 reads both decoders' runner signs")
    if cfg is not None:
        _rule4_attach(tracker, cfg)


def _ledger_note(call, khz, now):
    """cw_decoder chorus4: one LEDGER line per spot, what the frequency ledger held for it: each decoder's reads of
    the call in the last 10 minutes, how long ago its last read ended (a late batch shows here), and the words
    each decoder read right before and after its last read (a split call's rest: N8C, then T)."""
    global _ledger_stats_t
    c = _ledger.count(call, khz, since=now - 600.0)
    mine = [r for r in _ledger.near(khz, 0.3, since=now - 600.0) if r.word == call]
    ends = f"last ended {now - max(r.t1 for r in mine):.0f} s ago" if mine else "not read as a word"
    beside = []
    for src in ("i", "d"):
        last = max((r for r in mine if r.src == src), key=lambda r: r.t1, default=None)
        if last is not None:
            b, a = _ledger.beside(last)
            beside.append(f"{src} {b.word if b else '-'}|{a.word if a else '-'}")
    lags = ", ".join(f"{n} {v:.1f} s" for n, v in (("itila3", _ledger.lag("i", khz)), ("DeepCW", _ledger.lag("d", khz)))
                     if v is not None)
    log.info("LEDGER %s %.1f: itila3 %d, DeepCW %d reads in 10 min, %s%s; lag %s", call, khz, c["i"], c["d"], ends,
             ("; beside " + ", ".join(beside)) if beside else "", lags or "-")
    if now - _ledger_stats_t >= 600.0:
        _ledger_stats_t = now
        log.info("LEDGER stats: %s", _ledger.stats())


def _route_it3_words(buf, n, scanners, valid_calls, now):
    """cw_decoder itila3: its committed words (n Itila3Word in buf, one word each) to their bins, each a decode
    for spot_rule3 with its audio times and log Bayes factor. No windows and no cost: the decoder kept only words
    whose Bayes factor passed (sg_itila3 flush_word)."""
    import ctypes as _ct
    scanner = next((s for s in scanners if s), None)
    for i in range(n):
        f_hz, t0, t1, snr, bf, wsnr, wpm, word = _it3_word(buf, i * RESULT_SIZE)
        if not word:
            continue
        f_khz = f_hz / 1000.0
        rep = wsnr if _snr_decoder else None
        log.info("ITILA raw %.1f kHz bf=%.2f t=%.2f-%.2f%s: %r", f_khz, bf, t0, t1, _raw_snr(snr, rep), word)
        if _gui_feed and hasattr(_gui_feed, 'publish_stream'):
            _gui_feed.publish_stream(f_khz, word, wpm, rep if rep is not None else snr,
                                     word_dur=max(0.0, t1 - t0))
        if not scanner:
            continue
        st = scanner._bins.get(f_hz)
        if st is None:
            st = scanner._bins[f_hz] = {'h100': None, 'h200': None, 'pending': [], 'wpm': 0, 'snr': 0.0,
                                        'text_buf': '', 'spotted': set(), 'last_cq_time': 0.0,
                                        'window_id_next': 0, 'bin_seq': _new_bin_seq(f_hz)}
        st['c_seen'] = now   # its C bin is alive: see collect()
        st['snr'] = snr
        if _snr_decoder:
            st['snr500'] = wsnr
        if wpm > 0:
            st['wpm'] = wpm
        if _ledger is not None:   # chorus4: the rule gets the word's audio times on the wall clock, as DeepCW's
            rd = _ledger.add_itila3(('i', f_hz, st['bin_seq']), f_khz, word, t0, t1, rep if rep is not None else snr, now)
            _rule4_feed(rd, now)
            t0, t1 = rd.t0, rd.t1
        st['text_buf'] = (st['text_buf'] + ' ' + word)[-512:]
        if CQ_PATTERNS.search(word):
            st['last_cq_time'] = now
        if _spot_rule_on:
            if _bin_liveness and _copies_known_runner(st['text_buf'][-64:], valid_calls):
                for isc in scanners:          # the bin is in its own band's scanner only
                    if isc and isc._sc:
                        isc._sc._lib.itila_sc_mark_evidence(isc._sc._h, _ct.c_double(f_hz))
            st['pending'].append(SpotIntent(
                call='', freq_khz=f_khz, snr_db=snr, wpm=st['wpm'], is_runner=True, bin_id=id(st),
                window_text=word, snr500=rep, bin_seq=st['bin_seq'], word_snr=[wsnr], decoder='itila3',
                decode=(t0, t1, bf)))
            continue
        if now - st['last_cq_time'] < 120.0:
            call = _itila_extract_cq_call(st['text_buf'], valid_calls)
            if call and call not in st['spotted']:
                st['spotted'].add(call)
                _emit_intent(st, f_khz, call, st['wpm'], is_runner=True, raw_text=word)
                log.info("ITILA context %.1f kHz: %s %d WPM", f_khz, call, st['wpm'])


def _chorus_sweep(scanners, now):
    """cw_decoder chorus in the C decode loops: once a window, DeepCW's words at every bin of each scanner go to the
    chorus rule. The C loop returns only the bins itila2 read, and DeepCW's own reads are the chorus's gain."""
    _dcw_stream_poll(scanners, now)
    if not (_chorus and _spot_rule_on and _dcw4_on):
        return
    for sc in scanners:
        if not sc or not sc._sc or now - getattr(sc, '_dcw_sweep_t', -1e18) < sc._window_sec:
            continue
        sc._dcw_sweep_t = now
        key = next(_window_seq)
        for f_hz in sc._sc.list_bins():
            text, wdb, wpm = sc._dcw4_take(f_hz)
            if _callev_preset:
                _callev_feed(sc, f_hz, sc._bins.get(f_hz, {}), now)
            if not text:
                continue
            f_khz = f_hz / 1000.0
            log.info("DCW4 raw %.1f kHz%s: %r", f_khz, _raw_wdb(wdb), text[:400])
            st = sc._bins.get(f_hz)
            if st is None:
                st = sc._bins[f_hz] = {'h100': None, 'h200': None, 'pending': [], 'wpm': 0, 'snr': 0.0,
                                       'text_buf': '', 'spotted': set(), 'last_cq_time': 0.0,
                                       'window_id_next': 0, 'bin_seq': _new_bin_seq(f_hz)}
            st['c_seen'] = now        # its C bin is alive: collect()'s idle check frees it when DeepCW goes quiet
            _emit_window(st, f_khz, text, wpm or st.get('wpm', 0), key, 0.10, wdb, decoder='deepcw')


def _emit_window(st, f_khz, raw, wpm, window_key, cost=None, words=None, decoder='itila2'):
    """spot_rule "repeat": queue one decoded text of a window for the Gated Rule.
    Both LPF paths of a window share window_key, so they count as one sighting."""
    if _DUMP_WINDOWS and st.get('logged_window') != window_key:     # one line per window: replays rebuild bins exactly
        st['logged_window'] = window_key
        log.info("ITILA window %s bin %d %.1f kHz snr %.1f snr500 %s", window_key, st.get('bin_seq', 0), f_khz,
                 st['snr'], st.get('snr500'))
    st['pending'].append(SpotIntent(
        call='', freq_khz=f_khz, snr_db=st['snr'], wpm=wpm, is_runner=True,
        window_id=window_key, bin_id=id(st), window_text=raw, snr500=st.get('snr500'),
        bin_seq=st.get('bin_seq', 0), cost=cost, word_snr=words, decoder=decoder))


HOLD_SUMMARY_S = 600       # the Gated Rule's holds summarised at INFO this often (each hold is a DEBUG line)


_FT8_CALL = re.compile(r'^(?:[A-Z0-9]{1,4}/)?(?=[A-Z0-9]*[0-9])(?=[A-Z0-9]*[A-Z])[A-Z0-9]{3,7}(?:/[A-Z0-9]{1,4})?$')
_FT8_GRID = re.compile(r'^[A-R]{2}[0-9]{2}$')


def ft8_spot_call(msg):
    """The call an FT8/FT4 message spots, or None: CQ [modifier] CALL [GRID] spots CALL; X Y ... spots Y.
    A grid square is never a call (CQ F5OYA/P JN13 spotted "JN13" while /P calls failed the call pattern: 89 of
    358,115 spots on 12-15); /P, /R and <bracketed> calls are calls; <...> (an unknown hashed call) is not."""
    toks = [t[1:-1] if t.startswith('<') and t.endswith('>') else t for t in msg.split()]
    if toks and toks[0] == 'CQ':
        cand = [t for t in toks[1:3] if _FT8_CALL.match(t) and not _FT8_GRID.match(t)]
        return cand[0] if cand else None             # CQ DX K1ABC FN42, CQ POTA K1ABC/P, CQ K1ABC FN42
    if len(toks) >= 2 and _FT8_CALL.match(toks[1]) and not _FT8_GRID.match(toks[1]):
        return toks[1]
    return None


def _link_peers(tracker):
    """spot_rule_run_owner: each chorus rule reads the other's runner signs (gate 13), so a runner read clean by one
    decoder holds a caller the other read through a garbled copy of his call."""
    a, b = getattr(tracker, "spot_rule", None), getattr(tracker, "chorus_rule", None)
    if a is not None and b is not None and getattr(a, "run_owner", False):
        a.peer, b.peer = b, a
    if a is not None and b is not None and (getattr(a, "clip_join", False) or getattr(a, "pad_busts", False)):
        a.clip_peer, b.clip_peer = b, a


class SpotTracker:
    """Validates spots using temporal consistency + fuzzy SCP matching.

    Two paths to a spot:
    1. Exact SCP match with context (CQ/TEST) → immediate spot
    2. Fuzzy SCP match (distance ≤ 1) + temporal consistency (3+ cycles
       at same frequency) → confident spot

    This is the streaming equivalent of the offline multi-sighting filter.
    """

    # "Ship-it" defaults: all gates off, caller-spotting on, telemetry on.
    # Per the 2026-04-27 plan (feedback_ship_it_plan.md), local gates were
    # over-tuning precision and crashing recall. Default to permissive emit
    # and let the cluster filter (VE7CC's 2+ skimmer rule). Each gate
    # remains as a feature that can be re-enabled individually via config
    # for users who want stricter local behavior.
    GATE_DEFAULTS = {
        'gate_cq_runner':              False,  # CQ-adjacency forces runner-only when CQ in buffer
        'gate_freq_consensus':         False,  # per-freq commit + 5-min lock + adaptive thresh
        'gate_patt3ch_filter':         False,  # drop bypass calls not matching patt3ch.lst
        'gate_bypass_consensus':       False,  # bypass goes through freq consensus vs simple count
        'gate_scp_bucket_substitute':  False,  # emit bucket form instead of raw call
        'gate_short_scp_bucket':       True,   # suppress bucket-substitute into ≤3-char targets w/o peer corroboration (M5M class)
        'gate_short_scp_exact':        True,   # require 2nd-sighting before emitting ≤3-char SCP via ITILA [exact] path (G5E class) — closes the M5M-gate bypass where ITILA synth "CQ <call>" auto-sets has_context
        'gate_dit_heavy_bypass':       True,   # hard-suppress 3-5 char dit-heavy calls (≥3 of {E,I,S,H,5}) on SCP-bypass [unverified] path; catches E5H/I5I/E5ET/E3GEE class
        'gate_rare_dxcc_bypass':       True,   # suppress SCP-bypass [unverified] spots with a rare/most-wanted DXCC prefix (T5/S7/E3/3Y...); real ones are SCP-listed → [exact]. Kills HamAlert-magnet ghosts (N6TA T5 report)
        'gate_recent_band_floor':      False,  # anchor solo decode if peers saw it recently (S-floor)
        'gate_harmonic_filter':        False,  # drop 2x-5x harmonic spurs of same-call recent spots
        'enable_caller_spotting':      True,   # extract callers AND runner from QSO buffer (c042491)
        'gate_telemetry':              True,   # log "would-gate" decisions even when gate is off
    }

    def __init__(self, valid_calls, blacklist, respot_interval=120,
                 fuzzy_min_cycles=3, add_calls=None, scp_bypass_threshold=0,
                 patt3ch_path='patt3ch.lst', gate_config=None,
                 recent_band_config=None):
        self.valid_calls = valid_calls
        self.blacklist = blacklist
        self.respot_interval = respot_interval
        self.spot_rule = None      # spot_rule2.GateSpotRule when config spot_rule is "repeat"
        self._heard = []           # aggregator-cq-only-off: calls heard this pass, taken by flush_heard()
        self._pass_intents = {}    # Gated Rule: id(rule) -> {kHz: SpotIntent} of the current pass
        self._it3_intents = {}     # spot_rule3: kHz -> (time, its latest SpotIntent), for a spot that settles a pass later
        self._dcw3_intents = {}    # chorus3: the same for DeepCW's streamed words (the chorus rule's spots)
        self._it3_pruned = 0.0     # spot_rule3: when _it3_intents last dropped intents over 600 s old
        self.chorus_rule = None    # cw_decoder chorus: the Gated Rule DeepCW's windows go through
        self._dcw_text = deque()   # chorus: DeepCW's recent words, (t, kHz, words), CHORUS_S
        self._i2_text = deque()    # deepcw_callev: itila2's recent words, (t, kHz, words), I2_READS_S
        self._dcw_spots = deque()  # chorus: DeepCW's recent spots, (t, kHz, call)
        self._chorus_out = deque()  # chorus: (t, kHz, call) of the spots that went out, CHORUS_S
        self._judged_over = deque()  # chorus: (t, kHz, base call) of the rivals a judge released a call over, CHORUS_S
        self._i2_spots = deque()   # chorus: itila2's recent spots, (t, kHz, call), CHORUS_S
        self._dcw_wait = {}        # deepcw_callev: (call, 0.1 kHz) -> (first t, spot): DeepCW alone, no second voice yet
        self._silent_wait = []     # chorus_silent_listen: (due, spot time, spot) itila2-alone calls waiting for DeepCW's text
        self.clock = time.time     # spot_rule's clock; file mode sets it to audio time
        self.fuzzy_min_cycles = fuzzy_min_cycles
        self.add_calls = add_calls or set()
        # Gate config — start with defaults, override anything in gate_config arg
        self.gate_config = dict(self.GATE_DEFAULTS)
        if gate_config:
            self.gate_config.update(gate_config)
        # Recent-on-band support floor (S-floor, ported from N2WQ's
        # GoCluster). When peer DX clusters spot a call on a band, we
        # remember it for `window_sec`. If our own decoder later sees
        # the same call on the same band — even on a single sighting
        # — we trust it because peer skimmers already corroborated.
        # Closes the solo-precision gap by anchoring confidence in
        # what other RBN-feeder skimmers are also hearing.
        rbc = recent_band_config or {}
        self._rb_window_sec = float(rbc.get('window_sec', 3600))
        self._rb_min_spotters = int(rbc.get('min_spotters', 2))
        # _rb_support: {(call_bucket, band_id): {spotter_id: last_seen_ts}}
        self._rb_support = defaultdict(dict)
        self._rb_lock = threading.Lock()
        self._rb_peers_cfg = list(rbc.get('peers', []))
        # Tee threads start lazily on first peer-required call (or via
        # explicit start_recent_band_tees()) so unit-test paths don't
        # spawn networking.

        # Harmonic suppression history. {call_bucket: [(freq_khz, snr, ts), ...]}.
        # Receiver intermod / mixer products generate apparent "spots" at
        # 2x-5x integer multiples of strong fundamentals. The spurs decode
        # to the same callsign as the fundamental (because they are the
        # same audio signal, just at the wrong RF frequency). Filter by
        # checking whether each new emit is a recent same-call spot's
        # harmonic at appropriately weaker SNR.
        self._harm_history = defaultdict(list)
        self._harm_window_sec    = 300    # remember fundamentals for 5 min
        self._harm_max_multiple  = 5      # check 2x-5x harmonics
        self._harm_freq_tol_hz   = 100    # tolerance for the multiple match
        self._harm_min_delta     = 6      # 2nd harmonic must be ≥6 dB weaker
        self._harm_delta_step    = 2      # +2 dB margin per multiple beyond 2
        # 0 = naked (no SCP), None = SCP-only (no bypass), N>0 = promote after N decodes
        self.scp_bypass_threshold = scp_bypass_threshold
        # patt3ch.lst: SkimSrv's structural-pattern allowlist used as the
        # bypass-tier validation. Calls matching a pattern are
        # "structurally legit" — relaxed gate. Calls NOT matching are
        # likely noise (suffixes/fragments of real calls).
        # Format: "<flag> <pattern>" where @=letter, #=digit, literal else.
        # Roughly half are flagged "+" (common) vs unflagged (rare).
        self._patt3ch_by_len_active = {}   # length -> [compiled regex, ...]
        self._patt3ch_by_len_rare   = {}
        self._load_patt3ch(patt3ch_path)

        # Exact match tracking
        self._tracking = defaultdict(lambda: {
            'freq': 0, 'count': 0, 'last_spotted': 0, 'last_seen': 0, 'snr': 0
        })
        # Non-SCP callsign bypass: (call, freq_bin) → decode count
        self._bypass_counts = defaultdict(int)
        # Bypass calls already emitted — emit once per (call, freq_bin)
        self._bypass_spotted = set()
        # Per-key last-seen timestamps for cache eviction.  Without these,
        # _bypass_counts / _bypass_spotted accrete forever on the worldwide
        # RBN-tee feed.  Same class of leak as _rb_support pre-2026-05-13.
        self._bypass_counts_ts = {}     # (call, freq_bin_int) → last update ts
        self._bypass_spotted_ts = {}    # (call, freq_bin_int) → last add ts
        # Per-frequency sighting counts: (call, freq_bin) → count
        self._freq_sightings = defaultdict(int)

        # Temporal fragment accumulation per frequency bin (100 Hz resolution)
        # freq_bin -> {fragment: count}
        self._freq_fragments = defaultdict(lambda: defaultdict(int))
        self._freq_last_seen = defaultdict(float)

        # Cross-channel hallucination filter
        self._cycle_calls = defaultdict(set)

        # Per-freq-bin sighting leader. Only the leader may emit a spot
        # at a given freq_bin within the recent-sightings window. Closes
        # the multi-call-per-freq FP pattern Grayline measured 2026-04-25:
        # 14038.8 was producing 6 different SCP-valid spots from 1 real
        # signal (K2NV, K2YG, VE3GMZ, VE6RST, WB2FUE, WI5D). Tracked
        # as freq_bin -> (call, sighting_count).
        self._freq_leader = {}
        self._freq_committed = {}      # freq_bin -> (call, commit_time)
        self._freq_sighting_times = defaultdict(list)  # freq_bin -> [(t, call), ...]
        self._sighting_times      = defaultdict(list)  # bucket -> [(t, freq_bin), ...]
        # ^ _sighting_times was lazily created in _record_sighting; that
        # caused _sweep_all_caches to AttributeError on first invocation
        # if no sighting had been recorded yet.  Init both eagerly so the
        # first sweep (within 5 min of process start) doesn't fail.

        # Build SCP prefix index for fast fuzzy matching
        self._scp_by_len = defaultdict(list)
        for call in valid_calls:
            self._scp_by_len[len(call)].append(call)

        # Suffix index for leading-letter substitution recovery.
        # The Bayesian decoder routinely garbles the first character of weak
        # signals (K→T, G→D, H→S, F→E, etc. — they're 1-2 dits apart in Morse).
        # Indexing valid_calls by call[1:] lets us recover the right SCP call
        # in O(1) when there's exactly one match: e.g. "T1LZ" → suffix "1LZ" →
        # uniquely "K1LZ".  Skipped when ambiguous to avoid false rewrites.
        self._scp_by_suffix = defaultdict(list)
        # Prefix index for trailing-letter truncation recovery.
        # The decoder also drops the trailing character routinely (EI5KF→EI5K,
        # DF7TV→DF7T).  When exactly one SCP call extends our candidate by one
        # letter, recover it.  Extensions are usually ambiguous (EI5K → EI5KF
        # / EI5KG / EI5KI / ...), so this fires less often than leading-letter
        # but the same force-bypass gate keeps wrong recoveries safe.
        self._scp_by_prefix = defaultdict(list)
        for call in valid_calls:
            if 4 <= len(call) <= 7 and '/' not in call:
                self._scp_by_suffix[call[1:]].append(call)
            if 5 <= len(call) <= 7 and '/' not in call:
                self._scp_by_prefix[call[:-1]].append(call)

    # Window for time-gated sighting counts (seconds). A call must be
    # seen N times within this window to pass the sightings threshold.
    # Without this, cumulative counts in live mode let noise fragments
    # pass the threshold over minutes/hours.
    SIGHTING_WINDOW = 60.0

    # WPM cap — spots with decoder WPM above this are suppressed as noise.
    # Contest CW tops out ~40-45 WPM; anything above ~45 is almost certainly
    # a decoder artifact from noise/digital interference — or a mis-decode
    # snapping a fragment onto a real SCP call (the 49 WPM "W5RE" operator
    # report, 2026-06-06, which slipped the old 50 ceiling).
    MAX_WPM = 40   # 45->40 (2026-06-16, WF8Z): tighter noise guard. Legit contest
                   # CW tops ~40; >40 is almost always decoder frenzy / mis-decode
                   # (the 49 WPM "W5RE" ghost). DK3QN 2009 dense-contest maxes at
                   # exactly 40, and the gate is strict `> MAX_WPM`, so 40 still
                   # spots — no legit recall lost. May ratchet lower later.

    # Total dit+dah count per character — low-weight chars are easy to
    # generate from noise; high-weight chars require longer, distinctive patterns.
    _MORSE_WEIGHT = {
        'E': 1, 'T': 1,
        'I': 2, 'A': 2, 'N': 2, 'M': 2,
        'S': 3, 'U': 3, 'R': 3, 'W': 3, 'D': 3, 'K': 3, 'G': 3, 'O': 3,
        'H': 4, 'V': 4, 'F': 4, 'L': 4, 'P': 4, 'J': 4, 'B': 4, 'X': 4,
        'C': 4, 'Y': 4, 'Z': 4, 'Q': 4,
        '0': 5, '1': 5, '2': 5, '3': 5, '4': 5,
        '5': 5, '6': 5, '7': 5, '8': 5, '9': 5,
    }

    @classmethod
    def _morse_weight(cls, call):
        """Total dit+dah elements for a callsign. Low weight = easier to noise-decode."""
        return sum(cls._MORSE_WEIGHT.get(c, 3) for c in call)

    def _min_sightings(self, call, snr=0):
        """Morse-weight-based sighting threshold.
        Low-weight calls (short Morse elements) require more sightings —
        they're generated by noise far more often than high-weight calls.
        Bumped 2026-04-25 after live UK/EI contest produced 87 FPs vs SDC's
        70 unique spots in 20 min — the prior thresholds (6/4/3/2) let too
        many noise-decoded SCP-valid calls through."""
        if call in self.add_calls:
            return 1  # pre-validated rare calls: one clean decode is enough
        # Strip slash suffix for weight calculation
        base = call.split('/')[0]
        w = self._morse_weight(base)
        if w <= 9:    # R3ER=8, N5ER=9, MM2T=9, SE5E=9
            return 7
        elif w <= 12: # K3WW=11, N4BA=11, W4SPR=12
            return 5
        elif w <= 15: # W6AYC=14, KG9X=13, WB2AA=15
            return 4
        return 3

    # ----------------------------------------------------------------
    # Recent-on-band support floor (S-floor) — N2WQ GoCluster port
    # ----------------------------------------------------------------

    # ham bands keyed by lower-edge kHz; value is the band integer label
    _BAND_EDGES = (
        (1800,  160), (3500,   80), (7000,   40), (10100,  30),
        (14000, 20),  (18068,  17), (21000,  15), (24890,  12),
        (28000, 10),  (50000,   6),
    )

    @classmethod
    def _band_id_for_freq(cls, freq_khz):
        """Return the meter-band integer for a frequency. None if out of band."""
        for edge_khz, band in reversed(cls._BAND_EDGES):
            if freq_khz >= edge_khz:
                return band
        return None

    def _ingest_support(self, call, freq_khz, spotter, ts):
        """Record that `spotter` saw `call` on the band of `freq_khz` at `ts`.
        Thread-safe; called from peer-tee threads and from the main loop's
        self-anchor on every confirmed spot."""
        bucket = self._scp_bucket(call)
        band = self._band_id_for_freq(freq_khz)
        if band is None:
            return
        with self._rb_lock:
            self._rb_support[(bucket, band)][spotter] = ts

    # TTLs for _sweep_all_caches.  Conservative: long enough that a CQer
    # who works once an hour stays cached; short enough that 12+ hour
    # accumulation doesn't OOM.
    SWEEP_TRACKING_TTL_SEC      = 86400   # 24h — _tracking[call] per-call sighting metadata
    SWEEP_HARM_HISTORY_TTL_SEC  =  3600   # 1h — _harm_history[bucket] per-spot tuples
    SWEEP_BYPASS_TTL_SEC        = 86400   # 24h — _bypass_counts / _bypass_spotted
    SWEEP_SIGHTING_KEYS_TTL_SEC =  7200   # 2h — _sighting_times / _freq_sighting_times empty-key drop

    def _sweep_all_caches(self, now):
        """Periodic eviction of long-lived SpotTracker dicts that
        accumulate forever from the worldwide RBN-tee feed.  Same
        leak class as _rb_support pre-2026-05-13; observed 2026-05-24
        RSS climbing from 5 GB to 9 GB over 12 h with steady growth
        in _tracking / _harm_history / _bypass_* / _sighting_times.

        Returns a dict of {dict_name: (n_dropped, n_remaining)} for
        telemetry.  Caller logs only non-empty drops to keep the log
        readable.

        Each TTL is conservative — see SWEEP_*_TTL_SEC constants above
        and the rationale in the comment there.  The fix mirrors the
        _sweep_rb_support pattern: prune values where applicable, then
        drop empty/stale keys.
        """
        stats = {}

        # All iterations snapshot via list(...) before mutation.  The
        # SpotTracker is called from the main asyncio loop's coroutines
        # AND from a background RBN-telnet thread; concurrent dict
        # mutation during iteration would raise RuntimeError on the
        # background path.  _rb_support uses an explicit lock; for the
        # other dicts, snapshot-first is the cheaper pattern.

        # 1. _tracking[call] — drop entries whose last_seen is stale.
        cutoff = now - self.SWEEP_TRACKING_TTL_SEC
        stale = [c for c, info in list(self._tracking.items())
                 if info.get('last_seen', 0) < cutoff
                 and info.get('last_spotted', 0) < cutoff]
        for c in stale:
            self._tracking.pop(c, None)
        stats['tracking'] = (len(stale), len(self._tracking))

        # 2. _harm_history[bucket] — trim list to fresh-only, drop empty.
        cutoff = now - self.SWEEP_HARM_HISTORY_TTL_SEC
        empty = []; tuples_dropped = 0
        for bucket, entries in list(self._harm_history.items()):
            fresh = [(f, s, t) for f, s, t in entries if t >= cutoff]
            tuples_dropped += len(entries) - len(fresh)
            if fresh:
                self._harm_history[bucket] = fresh
            else:
                empty.append(bucket)
        for b in empty:
            self._harm_history.pop(b, None)
        stats['harm_history'] = (len(empty), len(self._harm_history))
        stats['harm_history_tuples'] = (tuples_dropped, -1)

        # 3. _bypass_counts / _bypass_spotted — drop stale per ts companions.
        # Pair-write discipline at the two write sites (search for
        # '_bypass_counts_ts[' and '_bypass_spotted_ts[' assignments;
        # currently ~lines 5984 and 5994) keeps the ts dicts in sync
        # with the live dicts.
        #
        # Deliberate design: iterate the _ts dict (NOT the main dict)
        # when deciding what to evict.  If a future write site forgets
        # to set the ts companion, the entry stays alive in the main
        # dict — a *visible leak* in the Mem: line — rather than silent
        # data loss via "no ts entry = drop everything matching".  Catch
        # via Mem: counts drift, not via silent corruption.
        cutoff = now - self.SWEEP_BYPASS_TTL_SEC
        stale = [k for k, ts in list(self._bypass_counts_ts.items()) if ts < cutoff]
        for k in stale:
            self._bypass_counts.pop(k, None)
            self._bypass_counts_ts.pop(k, None)
        stats['bypass_counts'] = (len(stale), len(self._bypass_counts))

        stale = [k for k, ts in list(self._bypass_spotted_ts.items()) if ts < cutoff]
        for k in stale:
            self._bypass_spotted.discard(k)
            self._bypass_spotted_ts.pop(k, None)
        stats['bypass_spotted'] = (len(stale), len(self._bypass_spotted))

        # 4. _sighting_times / _freq_sighting_times — values are already
        # trimmed in-place at read time, but empty-list keys never get
        # deleted.  Drop empty/stale ones.  Use a TTL on last entry
        # rather than just "list empty" because empty lists usually get
        # rewritten back to non-empty on the next sighting.
        cutoff = now - self.SWEEP_SIGHTING_KEYS_TTL_SEC
        stale = [k for k, lst in list(self._sighting_times.items())
                 if not lst or max(t for t, _ in lst) < cutoff]
        for k in stale:
            self._sighting_times.pop(k, None)
        stats['sighting_times'] = (len(stale), len(self._sighting_times))

        stale = [k for k, lst in list(self._freq_sighting_times.items())
                 if not lst or max(t for t, _ in lst) < cutoff]
        for k in stale:
            self._freq_sighting_times.pop(k, None)
        stats['freq_sighting_times'] = (len(stale), len(self._freq_sighting_times))

        # 6. _short_scp_exact_attempts — drop entries past their TTL.  Keyed
        # by (call, freq_bin); value is list of timestamps.  Per-entry TTL
        # is SHORT_SCP_EXACT_TTL (=600s); also drop keys whose newest
        # timestamp is past that.
        if hasattr(self, '_short_scp_exact_attempts'):
            cutoff = now - self.SHORT_SCP_EXACT_TTL
            stale = []; tuples_dropped = 0
            for key, ts_list in list(self._short_scp_exact_attempts.items()):
                fresh = [t for t in ts_list if t >= cutoff]
                tuples_dropped += len(ts_list) - len(fresh)
                if fresh:
                    self._short_scp_exact_attempts[key] = fresh
                else:
                    stale.append(key)
            for k in stale:
                self._short_scp_exact_attempts.pop(k, None)
            stats['short_scp_exact_attempts'] = (
                len(stale), len(self._short_scp_exact_attempts))

        return stats

    def _sweep_rb_support(self, now):
        """Drop spotters with ts < now - _rb_window_sec and remove empty
        (bucket, band) entries. Without this, the RBN-tee feed of every
        worldwide spot accretes forever and dominates process memory
        (~1.7 GB/day on a 6-day run before OOM, 2026-05-13). Returns
        (n_buckets_dropped, n_spotters_dropped, n_buckets_remaining)
        for telemetry."""
        cutoff = now - self._rb_window_sec
        spotters_dropped = 0
        with self._rb_lock:
            empty_keys = []
            for key, spotters in self._rb_support.items():
                stale = [s for s, ts in spotters.items() if ts < cutoff]
                for s in stale:
                    del spotters[s]
                spotters_dropped += len(stale)
                if not spotters:
                    empty_keys.append(key)
            for k in empty_keys:
                del self._rb_support[k]
            return len(empty_keys), spotters_dropped, len(self._rb_support)

    def _has_recent_band_support(self, call, freq_khz, now, exclude_self=False):
        """True if `call` has been seen by >= min_spotters distinct spotters
        on this band within `_rb_window_sec`.

        By default, self ('OS:self') counts as a spotter — once we've
        confirmed the call once, it's anchored for the window. That works
        for the S-floor sighting-threshold path (where we trust our own
        recent confirmation).

        For the short-target bucket-substitute guard, set exclude_self=True:
        we should not let our own past emission of a noisy 3-char call
        validate the next noise-substituted version of the same call.
        This closes the cross-skimmer collective-hallucination feedback
        loop seen 2026-05-14 with G5E (multiple skimmers worldwide
        hallucinated the same 3-char SCP entries, corroborating each
        other's mistakes via the peer-tee feed)."""
        band = self._band_id_for_freq(freq_khz)
        if band is None:
            return False
        bucket = self._scp_bucket(call)
        cutoff = now - self._rb_window_sec
        with self._rb_lock:
            spotters = self._rb_support.get((bucket, band), {})
            live = sum(1 for sp, ts in spotters.items()
                       if ts >= cutoff and not (exclude_self and sp == 'OS:self'))
        return live >= self._rb_min_spotters

    def _effective_min_sightings(self, call, freq_khz, snr=0, now=None):
        """min_sightings, lowered to 1 when the call is anchored by recent
        peer support on this band and the gate flag is on. Otherwise
        identical to _min_sightings(call, snr)."""
        base = self._min_sightings(call, snr)
        if not self.gate_config.get('gate_recent_band_floor'):
            return base
        if now is None:
            now = time.time()
        if self._has_recent_band_support(call, freq_khz, now):
            return 1
        return base

    # Peer-spot wire format. Matches "DX de SPOTTER-#: 14025.50 CALL ..."
    # both with and without our sg_tee timestamp prefix.
    _PEER_SPOT_RE = re.compile(
        r'^(?:\d{2}:\d{2}:\d{2}\s+)?DX de (\S+):\s+(\d+\.\d+)\s+([A-Z0-9/]{3,15})\s+'
    )

    def _peer_connect_loop(self, host, port, label, login_call):
        """Connect to a peer DX cluster, parse DX lines, ingest as S-floor
        support evidence. Reconnects on disconnect. Runs as daemon thread.

        Recv timeout is generous (10 min) because peer DX clusters can go
        silent for several minutes during quiet hours. SDC in particular
        has a consistent ~126s gap pattern; a 120s recv timeout would
        churn-disconnect every few minutes."""
        while True:
            s = None
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(600)
                s.connect((host, port))
                time.sleep(0.5)
                try: s.recv(8192)  # banner
                except Exception: pass
                s.sendall(f'{login_call}\n'.encode('ascii'))
                log.info('S-floor: connected to %s peer %s:%d', label, host, port)
                buf = b''
                while True:
                    chunk = s.recv(8192)
                    if not chunk:
                        break
                    buf += chunk
                    while b'\n' in buf:
                        line, buf = buf.split(b'\n', 1)
                        text = line.decode('latin-1', errors='replace').rstrip('\r\x07 \t')
                        m = self._PEER_SPOT_RE.match(text)
                        if not m:
                            continue
                        spotter, freq, call = m.groups()
                        self._ingest_support(
                            call.upper(), float(freq),
                            f'{label}:{spotter}', time.time()
                        )
            except (socket.error, OSError) as e:
                log.debug('S-floor %s peer error: %s', label, e)
            finally:
                if s:
                    try: s.close()
                    except Exception: pass
            time.sleep(5)

    def start_recent_band_tees(self, login_call):
        """Spawn one daemon thread per configured peer. Idempotent."""
        if getattr(self, '_rb_peer_threads_started', False):
            return
        if not login_call:
            log.warning("S-floor: no callsign configured; peer tees not started")
            return
        self._rb_peer_threads_started = True
        for peer in self._rb_peers_cfg:
            t = threading.Thread(
                target=self._peer_connect_loop,
                args=(peer['host'], peer['port'], peer.get('label', 'PEER'), login_call),
                name=f"rb_peer_{peer.get('label','peer')}",
                daemon=True,
            )
            t.start()

    # ----------------------------------------------------------------
    # Harmonic suppression — N2WQ GoCluster port (technique 2 of 4)
    # ----------------------------------------------------------------

    def _is_harmonic_of_recent(self, call, freq_khz, snr, now):
        """True if (call, freq) looks like a 2x-5x harmonic of a recent
        same-call spot at appropriately weaker SNR. Match criteria:

          - Same call (compared by SCP bucket so noise variants align)
          - Fundamental seen within `_harm_window_sec`
          - freq_khz / fund_freq within `_harm_freq_tol_hz` of an
            integer 2..max_multiple
          - This spot's SNR weaker than fundamental by at least
            `_harm_min_delta + (n-2)*_harm_delta_step` dB
            (so 2nd harmonic must be ≥6 dB weaker, 3rd ≥8 dB, etc.)
        """
        bucket = self._scp_bucket(call)
        history = self._harm_history.get(bucket)
        if not history:
            return False
        cutoff = now - self._harm_window_sec
        # Prune in place — cheap and keeps storage bounded.
        history[:] = [h for h in history if h[2] >= cutoff]
        for fund_freq, fund_snr, _ts in history:
            if fund_freq <= 0 or freq_khz <= fund_freq:
                continue
            ratio = freq_khz / fund_freq
            tol_khz = self._harm_freq_tol_hz / 1000.0
            for n in range(2, self._harm_max_multiple + 1):
                if abs(freq_khz - n * fund_freq) <= tol_khz:
                    required = self._harm_min_delta + (n - 2) * self._harm_delta_step
                    if (fund_snr - snr) >= required:
                        return True
                    # Found the multiple but SNR delta wasn't enough — could
                    # legitimately be a different real station. Don't mark.
                    return False
        return False

    def _record_fundamental(self, call, freq_khz, snr, now):
        """Add this spot to the call's harmonic-history list.
        Only call AFTER confirming it is NOT itself a harmonic
        (otherwise we'd record a harmonic as a fundamental, which
        could chain-suppress real spots later)."""
        bucket = self._scp_bucket(call)
        self._harm_history[bucket].append((freq_khz, snr, now))

    def _harmonic_check(self, call, freq_khz, snr, now):
        """Combined check + telemetry. Returns True if the spot
        should be suppressed as a harmonic (caller should `continue`)."""
        if not self._is_harmonic_of_recent(call, freq_khz, snr, now):
            return False
        if self.gate_config.get('gate_harmonic_filter'):
            log.info("HARMONIC suppressed: %s @ %.1f kHz snr=%d",
                     call, freq_khz, snr)
            return True
        elif self.gate_config.get('gate_telemetry'):
            log.info("PHANTOM harmonic: %s @ %.1f kHz snr=%d would suppress",
                     call, freq_khz, snr)
        return False

    def _load_patt3ch(self, path):
        """Load SkimSrv's patt3ch.lst structural-pattern allowlist.
        Compiles each pattern to a regex and indexes by call length for
        O(patterns_at_length) lookup. Patterns flagged "+" go in the
        active bucket; unflagged go in rare. Both are valid; flag is
        used to weight confidence."""
        try:
            with open(path) as fp:
                for line in fp:
                    line = line.rstrip()
                    if len(line) < 2:
                        continue
                    flag = line[0]
                    pat = line[2:].strip()
                    if not pat:
                        continue
                    rx_str = '^' + pat.replace('@', '[A-Z]').replace('#', '[0-9]') + '$'
                    rx = re.compile(rx_str)
                    bucket = (self._patt3ch_by_len_active if flag == '+'
                              else self._patt3ch_by_len_rare)
                    bucket.setdefault(len(pat), []).append(rx)
            n_active = sum(len(v) for v in self._patt3ch_by_len_active.values())
            n_rare = sum(len(v) for v in self._patt3ch_by_len_rare.values())
            log.info("Loaded patt3ch.lst: %d active + %d rare patterns",
                     n_active, n_rare)
        except FileNotFoundError:
            log.warning("patt3ch.lst not found at %s — bypass-tier validation disabled", path)

    def _matches_patt3ch(self, call):
        """Return 'active' if call matches a "+"-flagged pattern,
        'rare' if it matches an unflagged pattern, or None."""
        n = len(call)
        for rx in self._patt3ch_by_len_active.get(n, []):
            if rx.match(call):
                return 'active'
        for rx in self._patt3ch_by_len_rare.get(n, []):
            if rx.match(call):
                return 'rare'
        return None

    # Deferred consensus emission: a freq_bin must accumulate this many
    # sightings (across all candidate calls) before we commit to one call
    # and emit it. Suppresses the multiple-spots-from-one-real-signal
    # pattern (K4R / K4RU / K4RUM / K4RUMN / TT5CM / K5CM all from one
    # K4RUM CQ). Once committed, other calls at this freq are silenced
    # for COMMIT_LOCK_SEC. Reset when committed call hasn't been re-sighted
    # in COMMIT_LOCK_SEC (runner abandoned/QSY).
    COMMIT_THRESHOLD = 5
    COMMIT_LOCK_SEC = 300

    _BUCKET_CHARS = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789'

    # Leading-noise trim characters: E (.), T (-), I (..), S (...) are the
    # shortest Morse symbols and the most common decoder noise prefixes
    # (the decoder hears noise crackle as a few short elements before the
    # real signal starts). Trimming ≤2 of these from the front and
    # re-checking SCP catches ITM4FO/EVM4FO/etc that edit-1 alone misses.
    _BUCKET_NOISE_CHARS = 'ETIS'

    def _scp_bucket(self, call):
        """Map a call to its consensus bucket: nearest SCP-valid call within
        one Morse-confusable character substitution (see _MORSE_CONFUSABLE),
        or after trimming ≤2 leading noise-prefix chars (E/T/I/S) and
        looking for an exact SCP hit. Returns the call itself if no
        unambiguous neighbor exists. Cached per-call.

        Why Morse-confusable rather than letter-edit-1: letter-level edit-1
        treats N(-.) and W(.--) as neighbors even though their dit-dah
        codes are 3 ins/del operations apart and no real decoder confuses
        them. The Morse-aware map bounds character swaps to actual CW
        failure modes (fade eats an element / noise spike inserts one),
        so legitimate raw decodes like NT2J no longer get silently
        rewritten to dictionary neighbors like WT2J (2026-05-15 incident)."""
        if not hasattr(self, '_bucket_cache'):
            self._bucket_cache = {}
        if call in self._bucket_cache:
            return self._bucket_cache[call]
        if call in self.valid_calls:
            self._bucket_cache[call] = call
            return call

        def _morse_neighbor_unique_scp(s):
            """Return the unique SCP-valid call reachable from s by a
            single Morse-confusable character swap, or None if zero or
            2+ matches (ambiguous → no merge). Only swaps where the
            replaced and replacement characters' Morse codes are within
            _MORSE_MAX_INDEL ins/del operations are considered."""
            matches = set()
            for i in range(len(s)):
                neighbors = _MORSE_CONFUSABLE.get(s[i])
                if not neighbors:
                    continue
                prefix, suffix = s[:i], s[i+1:]
                for c in neighbors:
                    cand = prefix + c + suffix
                    if cand in self.valid_calls:
                        matches.add(cand)
                        if len(matches) > 1:
                            return None
            return matches.pop() if len(matches) == 1 else None

        bucket = _morse_neighbor_unique_scp(call)
        if bucket:
            self._bucket_cache[call] = bucket
            return bucket

        # TEST<call> fusion split: when the runner sends "TEST <call>" with
        # too little inter-word space, the decoder fuses them and emits
        # "T<call>". The leading "T" is a single dah from the trailing K
        # of "TEST" or just the gap collapse. If stripping a leading T
        # yields a SCP-valid call, that's almost certainly what happened.
        # Industry-known issue (RBN-OPS thread 2023-09-20, N4ZR's example).
        # Only fires when call is 5+ chars (TN4ZR → N4ZR is the canonical
        # case) and the stripped form is in SCP exactly.
        if len(call) >= 5 and call[0] == 'T':
            suffix = call[1:]
            if suffix in self.valid_calls:
                self._bucket_cache[call] = suffix
                return suffix

        # Try trimming ≤2 leading noise chars (E/T/I/S) and looking for
        # an EXACT SCP match.  We do NOT chain edit-1 after trim: that
        # combination was too aggressive and produced country-prefix
        # collapses (IT9DV→R9DV, IR3OR→R3OR — Italian prefixes turning
        # into Russian via "trim I, sub T→R").  Many real DX prefixes
        # start with E or T (EA/EI/ES Spain/Ireland/Estonia, IT/IR/IS/
        # IZ Italy, TF/TI/TG Iceland/CR/Guatemala).  Trim+exact preserves
        # the legitimate "leading-noise prefix on a real call" recovery
        # while preventing the country flip damage.
        for trim_len in range(1, 3):
            if len(call) - trim_len < 3: break
            if not all(c in self._BUCKET_NOISE_CHARS for c in call[:trim_len]):
                break
            suffix = call[trim_len:]
            if suffix in self.valid_calls:
                self._bucket_cache[call] = suffix
                return suffix

        # No SCP neighbor — vote for self (could be special event, club
        # call, or noise; decisions about acceptance happen downstream)
        self._bucket_cache[call] = call
        return call

    def _record_sighting(self, call, freq_bin, now):
        """Record a timestamped sighting for time-windowed counting.
        Maintains both per-call and per-freq indices for fast lookup
        from either side. Sightings are recorded under the SCP bucket
        (garbled variants collapse to nearest SCP) so the consensus
        winner counts votes from all decode variants."""
        if not hasattr(self, '_sighting_times'):
            self._sighting_times = defaultdict(list)
        if not hasattr(self, '_freq_sighting_times'):
            self._freq_sighting_times = defaultdict(list)
        bucket = self._scp_bucket(call)
        self._sighting_times[bucket].append((now, freq_bin))
        self._freq_sighting_times[freq_bin].append((now, bucket))

    def _count_freq_total(self, freq_bin, now):
        """Total sightings at freq_bin across ALL calls within SIGHTING_WINDOW."""
        if not hasattr(self, '_freq_sighting_times'):
            return 0
        cutoff = now - self.SIGHTING_WINDOW
        fresh = [(t, c) for t, c in self._freq_sighting_times.get(freq_bin, [])
                 if t >= cutoff]
        self._freq_sighting_times[freq_bin] = fresh
        return len(fresh)

    def _freq_winner(self, freq_bin, now):
        """Call with the most sightings at freq_bin within SIGHTING_WINDOW.
        Returns (call, count) or (None, 0) if no sightings."""
        if not hasattr(self, '_freq_sighting_times'):
            return None, 0
        cutoff = now - self.SIGHTING_WINDOW
        from collections import Counter
        counts = Counter(c for t, c in self._freq_sighting_times.get(freq_bin, [])
                         if t >= cutoff)
        if not counts:
            return None, 0
        call, n = counts.most_common(1)[0]
        return call, n

    def _adaptive_commit_threshold(self, freq_bin, now):
        """Adapt the consensus threshold based on freq clutter (number of
        distinct candidate calls in the last SIGHTING_WINDOW). With SCP
        bucketing in place, garbled variants (VM4FO, ITM4FO) collapse
        into their nearest SCP-valid bucket (KM4FO), so 'distinct' here
        means distinct *real* calls, not decode variants.
          1 distinct → 2 sightings   (clean POTA/SST/casual op — fast)
          2-3 distinct → 3 sightings (light competition)
          4+ distinct → 5 sightings  (pile-up / contest / heavy spread)"""
        if not hasattr(self, '_freq_sighting_times'):
            return 2
        cutoff = now - self.SIGHTING_WINDOW
        distinct = {c for t, c in self._freq_sighting_times.get(freq_bin, [])
                    if t >= cutoff}
        n = len(distinct)
        if n <= 1: return 2   # clean — POTA/SST single op
        if n <= 3: return 3   # light competition
        return 5              # pile-up / contest / heavy spread

    def _committed_call_alive(self, call, freq_bin, now):
        """True iff committed call has been re-sighted within COMMIT_LOCK_SEC.
        When false, the freq slot is released (runner QSY/abandoned).
        Bucket-aware lookup (matches _record_sighting's storage key)."""
        if not hasattr(self, '_sighting_times'):
            return False
        bucket = self._scp_bucket(call)
        cutoff = now - self.COMMIT_LOCK_SEC
        for t, fb in self._sighting_times.get(bucket, []):
            if fb == freq_bin and t >= cutoff:
                return True
        return False

    # Max distinct frequency bins within the sighting window before
    # suppressing a call as a noise hallucination. Real stations sit on
    # one frequency; noise fragments scatter across the band.
    MAX_FREQ_SPREAD = 3

    # Characters that are short Morse elements — callsigns composed
    # entirely of these are highly susceptible to noise decode.
    SHORT_MORSE_CHARS = set('EISTR5H')

    def _count_recent_sightings(self, call, freq_bin, now):
        """Count sightings within SIGHTING_WINDOW seconds at the same freq bin.
        Suppresses calls seen at too many distinct frequencies (noise scatter).

        Bucket-aware: _record_sighting stores entries under the SCP bucket
        (so VM4FO/ITM4FO/KM4FO all collapse to one KM4FO key). The lookup
        here must use the same bucketing so garbled raw calls find the
        accumulated count of their bucket family. Without this, garbled
        forms returned 0 sightings even after their bucket had accumulated
        many votes — silently killing the multi-sighting gate path."""
        if not hasattr(self, '_sighting_times'):
            return 0
        bucket = self._scp_bucket(call)  # match _record_sighting's storage key
        entries = self._sighting_times.get(bucket, [])
        cutoff = now - self.SIGHTING_WINDOW
        fresh = [(t, fb) for t, fb in entries if t >= cutoff]
        self._sighting_times[bucket] = fresh

        # Multi-frequency suppression: if this call appears at 3+ distinct
        # freq bins in the window, it's noise — real ops don't QSY 3x/min.
        distinct_bins = set(fb for _, fb in fresh)
        if len(distinct_bins) > self.MAX_FREQ_SPREAD:
            return 0

        return sum(1 for _, fb in fresh if fb == freq_bin)

    def _is_freq_leader(self, call, freq_bin, now):
        """Returns True iff `call` has the most recent sightings at
        `freq_bin` within SIGHTING_WINDOW. Suppresses non-leader calls
        so each freq_bin emits at most one spot per window — closes the
        multi-call-per-freq FP pattern (one real signal producing 5+
        SCP-valid spots from regex matches inside noise-decoded text).

        Updates the per-bin leader cache when this call is or becomes
        the leader. A stale leader (window expired → 0 sightings) is
        replaced by any call with sightings >0."""
        my_count = self._count_recent_sightings(call, freq_bin, now)
        leader = self._freq_leader.get(freq_bin)
        if leader is None:
            self._freq_leader[freq_bin] = (call, my_count)
            return True
        leader_call, _leader_cached = leader
        if leader_call == call:
            self._freq_leader[freq_bin] = (call, my_count)
            return True
        # Different call leads — recompute their current count (cached
        # value can be stale if their sightings have aged out).
        fresh_leader_count = self._count_recent_sightings(
            leader_call, freq_bin, now)
        if fresh_leader_count == 0 or my_count > fresh_leader_count:
            self._freq_leader[freq_bin] = (call, my_count)
            return True
        return False

    def _can_respot(self, call, freq_khz, now):
        """Per-(call,freq) respot check. QSY >1kHz = immediate spot."""
        if not hasattr(self, '_respot_times'):
            self._respot_times = {}
        key = (call, round(freq_khz))
        last = self._respot_times.get(key, 0)
        return (now - last) >= self.respot_interval

    def _mark_spotted(self, call, freq_khz, now):
        if not hasattr(self, '_respot_times'):
            self._respot_times = {}
        key = (call, round(freq_khz))
        self._respot_times[key] = now

    def _extend_truncated_call(self, call):
        """If `call` looks like a real SCP call with the last letter dropped,
        return the SCP version when uniquely determined.

        Bayesian decoder also routinely drops the trailing character on weak
        signals or when the operator's WPM ramps mid-word.  Live RF (2026-04-26
        05:31 UTC) showed EI5KF being decoded as EI5K and DF7TV as DF7T."""
        if call in self.valid_calls:
            return None
        if len(call) < 4 or len(call) > 6:
            return None
        candidates = self._scp_by_prefix.get(call)
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        return None

    def _correct_leading_letter(self, call):
        """If `call` looks like a leading-letter substitution of a single SCP
        call AND the substitution is Morse-confusable (the two leading
        letters' dit-dah codes are within _MORSE_MAX_INDEL ins/del ops),
        return that SCP call. Returns None if `call` is in SCP, no SCP
        variant matches, multiple match (ambiguous), or the single match
        requires an aurally-distinct letter swap.

        Diagnoses the Bayesian decoder's most common failure on weak signals:
        the first character lands on a Morse-confusable letter (fade eats a
        leading element or noise spike inserts one). Examples from live SDC
        diff (2026-04-26 05:04-05:09 UTC):
            T1LZ  → K1LZ   (T=- ↔ K=-.- : indel 2 ✓)
            SB9BUN→ HB9BUN (S=... ↔ H=.... : indel 1 ✓)
            MM8U  → GM8U   (M=-- ↔ G=--. : indel 1 ✓)

        The Morse-confusable gate prevents incidents like I0HXL→W0HXL
        (2026-05-15 02:13 UTC) where I=`..` and W=`.--` are 3 ins/del
        apart — no real decoder confuses them, the call had a unique
        suffix match by coincidence."""
        if call in self.valid_calls:
            return None
        if len(call) < 4 or len(call) > 7:
            return None
        suffix = call[1:]
        candidates = self._scp_by_suffix.get(suffix)
        if not candidates:
            return None
        # Single-match policy: only correct when unambiguous.  Many SCP suffixes
        # (e.g. "1AW") have dozens of valid prefixes — substituting the first
        # one would be wrong as often as right.
        if len(candidates) != 1:
            return None
        cand = candidates[0]
        # Morse-confusability gate: the replacement leading letter must be
        # within _MORSE_MAX_INDEL ins/del operations of the original.
        if cand[0] not in _MORSE_CONFUSABLE.get(call[0], frozenset()):
            return None
        return cand

    def _fuzzy_match(self, fragment, max_dist=1):
        """Find SCP callsigns within edit distance max_dist of fragment.

        Optimized: first check if first 2 chars match (prefix filter),
        then compute full Levenshtein only on prefix matches.
        """
        matches = []
        prefix = fragment[:2]  # first 2 chars must match for distance ≤ 1
        for delta in [0, 1, -1]:
            target_len = len(fragment) + delta
            if target_len < 4 or target_len > 8:
                continue
            for call in self._scp_by_len.get(target_len, []):
                # Prefix filter: at least first char must match
                if call[0] != prefix[0] and (max_dist < 1 or call[0] != fragment[0]):
                    continue
                d = self._levenshtein(fragment, call)
                if d <= max_dist:
                    matches.append((call, d))
        return matches

    @staticmethod
    def _levenshtein(s1, s2):
        if len(s1) < len(s2):
            return SpotTracker._levenshtein(s2, s1)
        if len(s2) == 0:
            return len(s1)
        prev = list(range(len(s2) + 1))
        for i, c1 in enumerate(s1):
            curr = [i + 1]
            for j, c2 in enumerate(s2):
                curr.append(min(prev[j+1]+1, curr[j]+1, prev[j]+(c1 != c2)))
            prev = curr
        return prev[-1]

    # Sliding-window TTL for the short-SCP exact-decode gate (seconds).
    # Generous enough to catch casual ops who CQ every few minutes, tight
    # enough that random noise hallucinations don't accumulate across
    # bands.  See _short_scp_exact_attempts below.
    SHORT_SCP_EXACT_TTL = 600

    def flush_pass(self):
        """The Gated Rule: the spots held during one pass of every band's windows (gate 9 compares
        all of them at once). Call once per collect pass; [] with no spot rule."""
        spots = []
        t = time.monotonic()
        summary = t - self.__dict__.setdefault("_hold_summary_t", t) >= HOLD_SUMMARY_S    # first one after 10 min
        if summary:
            self._hold_summary_t = t
        for rule, stream in ((getattr(self, "chorus_rule", None), "dcw"), (self.spot_rule, "rbn")):
            if rule is None:
                continue
            if summary and hasattr(rule, "hold_summary"):     # every gate hold counted, the busiest calls named
                log.info("spot rule holds (%s, last %d min): %s", "DeepCW" if stream == "dcw" else "itila3" if _itila3_mode else "itila2",
                         HOLD_SUMMARY_S // 60, rule.hold_summary())
            seen = self._pass_intents.pop(id(rule), {})
            if getattr(rule, 'streaming', False):
                rule.tick(self.clock())     # spot_rule3: a held call settles with no later decode
            for call, f in rule.end_pass():
                why = rule.spot_why.pop((call, f), None)    # taken for every spot, or spot_why grows
                wpm = getattr(rule, 'spot_wpm', {}).pop(call, None)    # spot_rule3: the speed of its own decode
                intent = seen.get(f) or (self._dcw3_intents if stream == 'dcw' else self._it3_intents).get(
                    f, (0.0, None))[1]   # spot_rule3 spots a pass later
                if intent is None:
                    log.info("SPOT DROPPED %s %.1f: the rule passed it, but this pass has no read at that kHz", call, f)
                    continue
                if self._blacklisted(call, f):
                    continue
                spots.append({'call': call, 'freq_khz': f, 'snr': rule.spot_snr.get(call, intent.snr_db),
                              'wpm': intent.wpm if wpm is None else wpm, 'method': 'repeat', 'stream': stream, 'why': why})
            for call, f, snr in rule.end_heard():
                intent = seen.get(f)
                if stream == 'dcw':       # chorus: DeepCW's heard calls are not checked as its spots are; itila2's go
                    continue
                if call not in self.blacklist and intent is not None:
                    self._heard.append({'call': call, 'freq_khz': f, 'snr': intent.snr_db if snr is None else snr,
                                        'wpm': intent.wpm, 'stream': stream})
        return self._chorus_combine(spots) if getattr(self, "chorus_rule", None) is not None else spots

    def _blacklisted(self, call, f):
        """True when the blacklist file lists call, logged: a spot the file stops is never silent. The April-2026 list
        (1x1 calls the first decoder made up) dropped real contest stations unseen for months (M6T, M0X, B0A)."""
        if call in self.blacklist:
            log.info("BLACKLIST %s %.1f: not spotted (listed in the blacklist file)", call, f)
            return True
        return False

    def _chorus_combine(self, spots):  # noqa: C901 — one pass over both decoders' spots
        """cw_decoder chorus: DeepCW's spots go out; itila2's only where DeepCW agrees (it spotted the call within
        1 kHz) or holds no rival (none of DeepCW's words within CHORUS_KHZ in the last CHORUS_S is one Morse error
        from the call: they would disagree on who it is). One spot of a call a frequency per CHORUS_S.
        Measured on six recorded hours: +13% real calls over itila2 alone at 0.57% unconfirmed (docs/DEEPCW.md)."""
        from spot_rule2 import morse_near
        now = self.clock()
        seat = 'itila3' if _chorus3 else 'itila2'    # the decoder in the chorus's seat beside DeepCW (log names)
        while self._dcw_spots and now - self._dcw_spots[0][0] > CHORUS_S:
            self._dcw_spots.popleft()
        while self._dcw_text and now - self._dcw_text[0][0] > CHORUS_S:
            self._dcw_text.popleft()
        while self._chorus_out and now - self._chorus_out[0][0] >= CHORUS_S:
            self._chorus_out.popleft()
        while self._judged_over and now - self._judged_over[0][0] >= CHORUS_S:
            self._judged_over.popleft()
        while self._i2_spots and now - self._i2_spots[0][0] > CHORUS_S:
            self._i2_spots.popleft()
        self._i2_spots.extend((now, s['freq_khz'], s['call']) for s in spots if s['stream'] == 'rbn')
        _rescore_due(now)
        if _callev_preset:            # deepcw_callev: DeepCW's spots that waited for a second voice and now have one
            for key, (t0, s) in list(self._dcw_wait.items()):
                v = self._second_voice(s['call'], s['freq_khz'], now)
                ow = self._i2_overrules(s['call'], s['freq_khz'], now) if v == 'callev' else ''
                if ow:
                    _rescore_note(s['freq_khz'], ow, s['call'], 'extractor overruled by itila2', now)
                    del self._dcw_wait[key]
                    log.info("CHORUS held %s %.1f: the extractor's read, overruled by %s", s['call'], s['freq_khz'], seat)
                    continue
                if v or now - t0 > CALLEV_S:
                    del self._dcw_wait[key]
                    if v == 'callev' and self._wide_dispute(s, now):
                        continue
                    if v:
                        spots.append(dict(s, why_chorus=f'DeepCW+{v}'))
                    else:
                        log.info("CHORUS held %s %.1f: DeepCW alone, no second voice in %d s", s['call'],
                                 s['freq_khz'], CALLEV_S)
        if self._silent_wait:            # chorus_silent_listen: waited calls, DeepCW's text now in
            keep = []
            for due, t0, s in self._silent_wait:
                if due > now:
                    keep.append((due, t0, s))
                    continue
                call, f = s['call'], s['freq_khz']
                if any(call in ws for _, g, ws in self._dcw_text if abs(g - f) <= CHORUS_KHZ):
                    spots.append(dict(s, _silent_done=True))          # DeepCW read it meanwhile
                    continue
                if s.get('_near'):
                    log.info("CHORUS held %s %.1f: %s alone, DeepCW read %s there", call, f, seat, s['_near'])
                    continue
                heard = [ws for t, g, ws in self._dcw_text if abs(g - f) <= SILENT_KHZ
                         and t0 - SILENT_BEFORE_S <= t <= t0 + SILENT_AFTER_S and ws]
                if heard and not any(w == call or _near_call(call, w) for ws in heard for w in ws):
                    log.info("CHORUS held %s %.1f: %s alone, DeepCW decoding there read nothing near it", call, f, seat)
                    continue
                spots.append(dict(s, _silent_done=True))
            self._silent_wait = keep
        out = []
        # the DeepCW spots of this pass (released waits included), by base call: a judge never releases a call over a
        # rival this pass spots (#275: the reverse order put out both)
        dcw_now = [(_call_base(x['call']), x['freq_khz']) for x in spots if x.get('stream') == 'dcw']
        if _rescore_judge_pending:       # deepcw_rescore_judge: held itila2 calls DeepCW's own frames favour
            keep = []
            for due, hs, rival in _rescore_judge_pending:
                if due > now:
                    keep.append((due, hs, rival))
                    continue
                call, f = hs['call'], hs['freq_khz']
                if any(_call_base(c) == _call_base(call) and abs(g - f) <= 0.5 for _, g, c in self._chorus_out):
                    continue                          # out already (a later read, the wide judge)
                if _rescore_piece(call, rival):
                    continue
                spotted = next((c for _, g, c in list(self._dcw_spots) + list(self._chorus_out)
                                if _call_base(c) == _call_base(rival) and abs(g - f) <= 0.5), None)
                if spotted:                           # DeepCW's call is out there already: one station, one call
                    log.info("CHORUS held %s %.1f: rescore judge, DeepCW's %s already spotted there", call, f, spotted)
                    continue
                if any(b == _call_base(rival) and abs(g - f) <= 0.5 for b, g in dcw_now):
                    log.info("CHORUS held %s %.1f: rescore judge, DeepCW spots %s there this pass", call, f, rival)
                    continue
                llr, n = _rescore_llr(call, rival, f, due - RESCORE_WAIT_S - 300.0, due)
                if n and llr >= RESCORE_JUDGE_LLR:
                    self._chorus_out.append((now, f, call))
                    self._judged_over.append((now, f, _call_base(rival)))   # its rival is held there from now on
                    log.info("CHORUS %s %.1f: itila2+rescore (over %s, LLR %+.1f over %d words)", call, f, rival, llr, n)
                    out.append(dict(hs, stream='rbn'))
            _rescore_judge_pending[:] = keep
        if _wide_judge is not None:      # held itila2 calls the wide model read: two readers of three agree
            for s in _wide_judge.take():
                call, f = s['call'], s['freq_khz']
                if any(c == call and abs(g - f) <= 0.5 for _, g, c in self._chorus_out):
                    continue
                beat = s.pop('_beat', '')
                if beat and any(b == _call_base(beat) and abs(g - f) <= 0.5 for b, g in dcw_now):
                    log.info("CHORUS held %s %.1f: wide judge, DeepCW spots %s there this pass", call, f, beat)
                    continue
                if beat and any(_call_base(c) == _call_base(beat) and abs(g - f) <= 0.5 for _, g, c in self._chorus_out):
                    log.info("CHORUS held %s %.1f: wide judge, DeepCW's %s already spotted there", call, f, beat)
                    continue
                self._chorus_out.append((now, f, call))
                if beat:
                    self._judged_over.append((now, f, _call_base(beat)))
                why = s.pop('_why', seat)
                s.pop('_rival_by', None)
                log.info("CHORUS %s %.1f: %s+wide", call, f, why)
                out.append(dict(s, stream='rbn'))
        for s in sorted(spots, key=lambda s: s['stream'] != 'dcw'):      # DeepCW's first: they decide itila2's
            call, f = s['call'], s['freq_khz']
            if s['stream'] == 'dcw':
                over = next((t for t, g, b in self._judged_over if b == _call_base(call) and abs(g - f) <= 0.5), None)
                if over is not None:                  # a judge released another call here over this one (#275)
                    log.info("CHORUS held %s %.1f: a judge spotted the call it read there over it %.0f s ago", call, f,
                             now - over)
                    continue
                if 'why_chorus' not in s:
                    self._dcw_spots.append((now, f, call))
                s['stream'] = 'rbn'
                why = s.pop('why_chorus', 'DeepCW')
                if _callev_preset and why == 'DeepCW':
                    v = self._second_voice(call, f, now)
                    ow = self._i2_overrules(call, f, now) if v == 'callev' else ''
                    if ow:
                        _rescore_note(f, ow, call, 'extractor overruled by itila2', now)
                        log.info("CHORUS held %s %.1f: the extractor's read, overruled by %s", call, f, seat)
                        continue
                    if v == 'callev' and self._wide_dispute(s, now):
                        continue
                    if not v:
                        key = (call, round(f * 10))
                        if key not in self._dcw_wait:
                            self._dcw_wait[key] = (now, dict(s, stream='dcw'))
                            log.info("CHORUS wait %s %.1f: DeepCW alone, waiting for %s or the extractor", call, f, seat)
                        else:
                            log.info("CHORUS wait %s %.1f: DeepCW again, already waiting", call, f)
                        continue
                    why = f'DeepCW+{v}'
            elif s['stream'] == 'rbn':
                # one station read with and without its portable form (W7SWL/B by DeepCW, W7SWL by itila2) is the same
                # station, both decoders agree: it goes out once, in the fuller form, as other skimmers spot it (12-15:
                # 25 beacon spots went out bare while DeepCW's /B form waited, RBN had every one as /B)
                b = _call_base(call)
                waiting = next((k for k in self._dcw_wait if k[0] != call and _call_base(k[0]) == b
                                and abs(k[1] / 10.0 - f) <= 1.0), None)
                if waiting is not None:
                    form = waiting[0]
                    del self._dcw_wait[waiting]
                    if form.count('/') > call.count('/'):
                        call = form
                        s = dict(s, call=form)
                spotted = next((c for _, g, c in self._dcw_spots if c != call and _call_base(c) == b
                                and abs(g - f) <= 1.0), None)
                if spotted is not None and spotted.count('/') > call.count('/'):
                    call = spotted
                    s = dict(s, call=spotted)
                agree = waiting is not None or spotted is not None or \
                    any(c == call and abs(g - f) <= 1.0 for _, g, c in self._dcw_spots)
                text_agree = False
                rival = '' if agree else next((w for _, g, ws in self._dcw_text if abs(g - f) <= CHORUS_KHZ
                                               for w in ws if w != call and morse_near(call, w)), '')
                if rival and _rival_reads:     # DeepCW read our call more often than every rival: it agrees, a slip
                    near = [ws for _, g, ws in self._dcw_text if abs(g - f) <= CHORUS_KHZ]
                    n_call = sum(call in ws for ws in near)
                    n_riv = max(sum(w in ws for ws in near) for w in {w for ws in near for w in ws
                                                                       if w != call and morse_near(call, w)})
                    if n_call >= RIVAL_READS and n_call > n_riv:
                        log.info("CHORUS %s %.1f: DeepCW read it %d times, its rival %s %d: not a rival", call, f,
                                 n_call, rival, n_riv)
                        rival = ''
                        text_agree = True
                dcw_read = (_near_rival or _silent_listen or _dcw_majority) and any(
                    call in ws for _, g, ws in self._dcw_text if abs(g - f) <= CHORUS_KHZ)   # DeepCW read it
                if _dcw_majority and dcw_read and not agree and not rival and not _chorus_beacon(call, f):
                    # chorus_dcw_majority: DeepCW's text shares a bust now and then (Y9R once, TM9R a dozen times):
                    # it agrees only when it read our call at least as often as any near call there
                    near_ws = [ws for _, g, ws in self._dcw_text if abs(g - f) <= CHORUS_KHZ]
                    mine = sum(call in ws for ws in near_ws)
                    riv = Counter(w for ws in near_ws for w in ws if _near_call(call, w))
                    if riv and riv.most_common(1)[0][1] > mine:
                        rival = riv.most_common(1)[0][0]
                        dcw_read = False
                if (not rival and not agree and not text_agree and not dcw_read and _near_rival
                        and not _chorus_beacon(call, f)):
                    near = next((w for t, g, ws in self._dcw_text if now - t <= NEAR_RIVAL_S and abs(g - f) <= CHORUS_KHZ
                                 for w in ws if _near_call(call, w)), '')
                    if near and not s.get('_silent_done'):        # waits: DeepCW's own read of the call may follow
                        self._silent_wait.append((now + SILENT_AFTER_S, now, dict(s, _near=near)))
                        log.info("CHORUS wait %s %.1f: %s alone, DeepCW read %s there; its text for %.0f s",
                                 call, f, seat, near, SILENT_AFTER_S)
                        continue
                    rival = near
                if rival:
                    log.info("CHORUS held %s %.1f: %s alone, DeepCW read %s there", call, f, seat, rival)
                    _rescore_note(f, call, rival, 'itila2 held for a DeepCW rival', now)
                    if _rescore_judge and not any(x[1]['call'] == call and abs(x[1]['freq_khz'] - f) <= 0.5
                                                  for x in _rescore_judge_pending):
                        _rescore_judge_pending.append((now + RESCORE_WAIT_S, dict(s), rival))
                    if _wide_judge is not None and _wide_judge.wanted(call, f, now):
                        try:            # the judge never stops a spot pass: a failure holds the call, as without it
                            _wide_judge.submit(dict(s), rival, _wide_clip(f), now)
                        except Exception:  # noqa: BLE001
                            log.exception("WIDE judge %s %.1f: no clip; held", call, f)
                    continue
                if (_silent_listen and not agree and not text_agree and not dcw_read and not s.get('_silent_done')
                        and not _chorus_beacon(call, f)):
                    self._silent_wait.append((now + SILENT_AFTER_S, now, dict(s)))
                    log.info("CHORUS wait %s %.1f: %s alone, DeepCW's text for %.0f s", call, f, seat, SILENT_AFTER_S)
                    continue
                s.pop('_silent_done', None)
                s.pop('_near', None)
                why = 'both' if agree else (f'{seat}+DeepCW text' if text_agree else seat)
            else:
                out.append(s)
                continue
            if any(_call_base(c) == _call_base(call) and abs(g - f) <= 0.5 for _, g, c in self._chorus_out):
                if why == 'both':      # itila2 agrees with a DeepCW spot already out: the tally counts it
                    log.info("CHORUS agree %s %.1f: %s too", call, f, seat)
                else:
                    log.info("CHORUS dup %s %.1f: %s, already spotted within 0.5 kHz", call, f, why)
                continue
            self._chorus_out.append((now, f, call))
            log.info("CHORUS %s %.1f: %s", call, f, why)
            out.append(s)
        return out

    def _wide_dispute(self, s, now):
        """deepcw_wide_judge_callev: a call only DeepCW and the extractor have, where itila2 read a near call instead
        (I2_RIVAL_READS+ times within 0.15 kHz, more than ours; one Morse error or up to two characters off), is held
        and goes to the wide judge, which can only veto it: held when the wide model reads itila2's call more often
        (K4CD for K4ARD, two days running: _i2_overrules wants one character off for a 4-character call), out
        otherwise, no read of either included (two voices have it already; on CQ WW the wide model mostly read
        itila2's copy as the bust: M9CT for K9CT, RN9W for LZ9W). A tie (each read at least once) goes to the known
        station: held when itila2's call is a known call and ours is not (live 12-17: IZ6BG for IZ6BTN, read once
        each; RBN had IZ6BTN 162 times that day). True when held. No clip: out as before."""
        from spot_rule2 import CALL_RE, morse_near
        if not (_wide_callev and _wide_judge is not None):
            return False
        call, f = s['call'], s['freq_khz']
        reads = Counter(w for t, g, ws in self._i2_text if now - t <= I2_READS_S and abs(g - f) <= 0.15
                                    for w in ws)
        mine = reads[call]
        def stn(c):                                   # the station: W7RF/M and W7RF are one operator, no dispute
            return max(c.split('/'), key=len)
        rival = next((w for w, n in reads.most_common() if n >= I2_RIVAL_READS and n > mine and w != call
                      and stn(w) != stn(call)
                      and not (len(w) < len(call) and w in call)            # a piece of ours (A3CWN of PA3CWN)
                      and CALL_RE.match(w) and len(w) >= 3                   # a call, not 5NN
                      and (morse_near(call, w) or _edits(w, call) <= 2)), '')
        if not rival:
            return False
        if _rescore_judge and not _rescore_piece(call, rival):
            llr, n = _rescore_llr(rival, call, f, now - 300.0, now)
            if n and llr <= -RESCORE_JUDGE_LLR:
                log.info("CHORUS %s %.1f: DeepCW and the extractor, rescoring favours it over itila2's %s (LLR %+.1f over "
                         "%d words): no veto", call, f, rival, llr, n)
                return False
        if not _wide_judge.wanted(call, f, now):
            return True                       # judged here lately (held), or a judgement pending
        try:
            iq = _wide_clip(f)
        except Exception:  # noqa: BLE001
            iq = None
        preds = list(self.__dict__.get('_validation_lists', {}).values())
        known = (lambda c: any(p(c) for p in preds)) if preds else (lambda c: c in self.valid_calls)
        tie_hold = known(rival) and not known(call)       # a tie goes to the known station (IZ6BTN, not IZ6BG)
        if not _wide_judge.submit(dict(s, stream='dcw', _why='DeepCW+callev', _rival_by='itila2', _tie_hold=tie_hold),
                                  rival, iq, now):
            return False                      # no audio to judge: out as without the judge
        log.info("CHORUS held %s %.1f: DeepCW and the extractor, itila2 read %s there (%d times): to the wide judge",
                 call, f, rival, reads[rival])
        _rescore_note(f, rival, call, 'veto: DeepCW+extractor vs itila2', now)
        return True

    def _i2_overrules(self, call, f, now):
        """deepcw_callev: a call only DeepCW and the extractor have is held when itila2, within 0.15 kHz in the last
        I2_READS_S, read another call more often (3+ times) that is one character off (calls of 4 or fewer) or two,
        or contains ours, and that call is known while ours is not (the spot_validation_calls list, else MASTER.SCP).
        A shorter piece of our call does not count (VP2V of VP2VBB). DeepCW drops or swaps an element where itila2
        reads the call right: WS0T as WS4T, KA8HDE as KA8HKT, N3RT as N3R (live 12-13: 4 held of 1,038, all busts;
        six recorded hours: none of 1,034 held; two garbled reads of LY6T were too few to overrule LY6C).
        A known call of ours is held too where its rival is known and itila2 read the rival 5+ times and 5x ours, ours
        at most once: KA1FO (in MASTER.SCP) for KA1EFO, read 39 times to 1 (MST 12-14; 12-13 the same; recordings none)."""
        preds = list(self.__dict__.get('_validation_lists', {}).values())
        known = (lambda c: any(p(c) for p in preds)) if preds else (lambda c: c in self.valid_calls)
        ours_known = known(call)
        reads = Counter(w for t, g, ws in self._i2_text if now - t <= I2_READS_S and abs(g - f) <= 0.15
                                    for w in ws)
        mine = reads[call]
        for w, n in reads.most_common():
            if n < 3 or n <= mine:
                break
            if w == call or not any(ch.isdigit() for ch in w) or len(w) < 3:
                continue
            if len(w) < len(call) and (call.startswith(w) or call.endswith(w)):
                continue
            if ours_known and not (mine <= 1 and n >= 5 and n >= 5 * max(mine, 1)):
                continue
            if (_edits(w, call) <= (1 if len(call) <= 4 else 2) or call in w) and known(w):
                log.info("CHORUS held %s %.1f: the extractor alone, %s read %s there (%d times)", call, f,
                         'itila3' if _chorus3 else 'itila2', w, n)
                return w
        return ''

    def _second_voice(self, call, f, now):
        """deepcw_callev: who else has a DeepCW-alone call within 1 kHz: 'itila2' ('itila3' with chorus3: the seat's
        rule spotted it in the last
        CHORUS_S), 'callev' (IonoSpotter's evidence extractor did, in the last CALLEV_S), 'beacon' (deepcw_alone_beacon:
        an NCDXF beacon on an NCDXF frequency, or a listed one at its kHz), else ''."""
        if any(c == call and abs(g - f) <= 1.0 for _, g, c in self._i2_spots):
            return 'itila3' if _chorus3 else 'itila2'
        if any(c == call and abs(g - f) <= 1.0 and now - t <= CALLEV_S for t, g, c in _callev_spots):
            return 'callev'
        if _alone_beacons is not None:
            from spot_rule2 import NCDXF, NCDXF_KHZ, near_listed      # the lists hold base calls: W1DLO for W1DLO/B
            listed, homes = _alone_beacons
            ncdxf = call in NCDXF and any(abs(f - x) <= ALONE_NCDXF_KHZ for x in NCDXF_KHZ)
            if ncdxf or near_listed(_call_base(call), f, listed) \
                    or (call.upper().endswith('/B') and near_listed(_call_base(call), f, homes)):
                return 'beacon'
        return ''

    def flush_heard(self):
        """aggregator-cq-only-off: the calls heard, not spotted, in the pass flush_pass() ended: for the telnet
        feed, tagged DE. Never a spot: not for RBN, the log's SPOT lines or the GUI."""
        heard, self._heard = self._heard, []
        for h in heard:
            log.info("HEARD: %.2f kHz %s %d dB %d WPM", h['freq_khz'], h['call'], h['snr'], h['wpm'])
        return heard

    def process_intent(self, intent):
        """Consume a structured SpotIntent from _ItilaScanner.

        Behavior-compatible thin wrapper: synthesizes the same "CQ <call> "
        text the legacy collect() path used to produce, then delegates to
        process() with dec_type='itila'.  This keeps the gate semantics
        bit-identical to the deployed text path — the refactor's value is in
        eliminating the string-IPC ambiguity at the source (one window event
        = one process_intent call, regardless of how many extractions
        happened in that window), not in re-tuning the gates.

        Future optimization: process() could grow optional hints
        (extracted_call, is_runner, has_cq_context) to skip the
        re-parsing step.  Deferred until this wrapper proves stable.
        """
        if intent.closed:
            # the chorus rule (DeepCW's windows) keeps its own copy of each bin: released here too, or it
            # grows over a long run (Chris, #245)
            for rule in (self.spot_rule, getattr(self, "chorus_rule", None)):
                if rule is not None:
                    rule.close_bin(intent.bin_seq)
            return []
        if intent.window_text:
            # Blacklisted calls never spot. No MAX_WPM check here: the rule never renames
            # a call, and CWT runners read 42-48 WPM (WG3J, NJ3K, N3AD, NT6Q, W8FJ).
            if not self.spot_rule:
                return []
            now = self.clock()
            spots = []
            if _callev_preset and intent.decoder not in ('deepcw', 'dcw3'):  # itila2's (itila3's) words: the overrule check
                self._i2_text.append((now, intent.freq_khz, intent.window_text.upper().split()))
                while self._i2_text and now - self._i2_text[0][0] > I2_READS_S:
                    self._i2_text.popleft()
            if intent.decoder in ('deepcw', 'dcw3'):     # chorus: DeepCW's window (chorus3: word), its own rule; kept
                self._dcw_text.append((now, intent.freq_khz, frozenset(intent.window_text.upper().split())))
                while self._dcw_text and now - self._dcw_text[0][0] > CHORUS_S:
                    self._dcw_text.popleft()
                rule, stream = getattr(self, "chorus_rule", None), "dcw"
            else:
                rule, stream = self.spot_rule, 'rbn'
            if rule is None:
                return spots
            if intent.decoder in ('itila3', 'dcw3'):  # spot_rule3: one committed word, no window; spots from flush_pass()
                t0, t1, bf = intent.decode
                self._pass_intents.setdefault(id(rule), {})[intent.freq_khz] = intent
                held = self._dcw3_intents if intent.decoder == 'dcw3' else self._it3_intents
                held[intent.freq_khz] = (now, intent)
                if now - self._it3_pruned >= 60.0:
                    self._it3_pruned = now
                    self._it3_intents = {f: v for f, v in self._it3_intents.items() if now - v[0] < 600.0}
                    self._dcw3_intents = {f: v for f, v in self._dcw3_intents.items() if now - v[0] < 600.0}
                rule.feed_decode(intent.bin_seq, intent.freq_khz, intent.window_text, now, t0, t1,
                                 intent.snr_db, intent.snr500, intent.wpm, bf)
                return spots
            w = rule.window_id(intent.bin_seq, intent.window_id, now)
            held = self._pass_intents.setdefault(id(rule), {})    # spots come from flush_pass()
            prev = held.get(intent.freq_khz)
            if prev is None or prev.cost is None or intent.cost is None or intent.cost < prev.cost:
                held[intent.freq_khz] = intent   # the copy gate S keeps gives the spot its WPM and SNR
            return [{'call': call, 'freq_khz': f, 'snr': rule.spot_snr.get(call, intent.snr_db),
                     'wpm': intent.wpm, 'method': 'repeat', 'stream': stream}
                    for call, f in rule.feed(w, intent.freq_khz, intent.window_text, now,
                                             intent.snr_db, intent.snr500, cost=intent.cost, word_snr=intent.word_snr)
                    if not self._blacklisted(call, f)]
        # gate_short_scp_exact: require a second sighting at the same freq
        # for ≤3-char SCP calls coming via the ITILA [exact] path.  The
        # synthetic "CQ <call> " below auto-sets has_context in process(),
        # which bypasses the multi-sighting requirement -- letting G5E,
        # SE5E, M5M-class noise hallucinations emit on a single decode
        # window.  Track per-(call, freq_bin) attempts in a 10-min sliding
        # window; emit only on the 2nd+ occurrence.  Real CW contest CQers
        # repeat continuously so the one-window delay is acceptable; noise
        # rarely reproduces the same call at the same freq inside the TTL.
        if (self.gate_config.get('gate_short_scp_exact', True)
                and len(intent.call) <= 3
                and intent.call in self.valid_calls):
            freq_bin = int(round(intent.freq_khz * 2))  # match SpotTracker's 500 Hz bin
            key = (intent.call, freq_bin)
            now = time.time()
            if not hasattr(self, '_short_scp_exact_attempts'):
                self._short_scp_exact_attempts = {}
            cutoff = now - self.SHORT_SCP_EXACT_TTL
            recent = [t for t in self._short_scp_exact_attempts.get(key, ()) if t >= cutoff]
            if not recent:
                self._short_scp_exact_attempts[key] = [now]
                if self.gate_config.get('gate_telemetry', True):
                    log.debug("GATE short_scp_exact: %s @ %.1f kHz first sighting (deferred)",
                              intent.call, intent.freq_khz)
                return []
            recent.append(now)
            self._short_scp_exact_attempts[key] = recent
        synth = f'CQ {intent.call} '
        return self.process(intent.freq_khz, intent.snr_db, synth, synth,
                            intent.bin_id, dec_type='itila', wpm=intent.wpm)

    def process(self, freq_khz, snr, text, context_text=None, decoder_id=0,
                dec_type='primary', wpm=0):
        """Process decoded text. Returns list of spot dicts.

        text: new text fragment (1-2 chars in streaming mode)
        context_text: full accumulated text from the decoder instance
        dec_type: 'primary' (uhsdr) or 'secondary' (bmorse/hamfist).
            Secondary decoders only contribute at frequencies where no primary
            decoder has produced an exact SCP match.
        wpm: decoder-estimated WPM (0 = unknown). Carried through to spot dict.
        """
        # Track processed length per (frequency, decoder_id) to avoid re-processing.
        # decoder_id is id(d) from SignalGroup.read() — stable for the decoder's
        # lifetime, unique across concurrent decoders on the same frequency.
        freq_bin = int(round(freq_khz * 2))  # 500 Hz bins — 100 Hz caused bleedthrough from adjacent channels to saturate _cycle_calls
        cache_key = (freq_bin, decoder_id)

        # Track which frequencies have primary exact matches
        if not hasattr(self, '_primary_matched'):
            self._primary_matched = set()  # freq_bins with primary exact SCP match

        # Secondary decoders run freely — sightings threshold is the quality gate
        if not hasattr(self, '_processed_len'):
            self._processed_len = {}

        # WPM cap: suppress spots from decoders reporting unrealistic speed.
        # Noise and digital-mode interference produce high WPM artifacts.
        if wpm > self.MAX_WPM:
            return []

        full_text = context_text or text

        # ITILA emits fresh short strings each window ("CQ CALL "), not an
        # accumulating context.  Skip the incremental-length guard for itila —
        # its own _decode_window seen-set prevents duplicate entries per window.
        if dec_type == 'itila':
            new_text = full_text
        else:
            prev_len = self._processed_len.get(cache_key, 0)
            # Only re-scan when we have 10+ new chars (avoid per-character overhead)
            if len(full_text) - prev_len < 10:
                return []
            self._processed_len[cache_key] = len(full_text)
            # Only process the NEW portion for fragment accumulation
            new_text = full_text[max(0, prev_len - 10):]  # overlap 10 chars for boundary
        clean = re.sub(r'\b[EIT]\b', '', new_text.upper())
        # Full text for context matching (CQ/TEST detection)
        context_clean = re.sub(r'\b[EIT]\b', '', full_text.upper())
        spots = []
        now = time.time()

        # CQ-runner identification: when CQ context is present, the call
        # adjacent to CQ is the runner; other SCP-valid calls in the same
        # buffer (worked stations during exchanges) are not. RBN cross-check
        # 2026-04-26: 59% of false-positive spots were wrong-call-of-real-
        # signal — a SCP-valid call from the runner's QSO leaking through
        # the has_context gate. Pre-compute the runner once per call to
        # _decode_window so we can demote non-runner SCP matches below.
        recent_ctx_for_runner = context_clean[-500:] if len(context_clean) > 500 else context_clean
        has_context_global = bool(CQ_PATTERNS.search(recent_ctx_for_runner))
        cq_runner_call = (_itila_extract_cq_call(recent_ctx_for_runner, self.valid_calls)
                          if has_context_global else None)
        # Collapse runner candidate to its SCP bucket too, so a garbled
        # form in the text (VM4FO) matches a clean form (KM4FO) in the gate.
        cq_runner_bucket = self._scp_bucket(cq_runner_call) if cq_runner_call else None

        # --- Path 1: Exact SCP match ---
        # 1a: regex scan (word-boundary aware)
        seen_p1 = set()
        for m in CALL_RE.finditer(clean):
            call = m.group(1)
            # 3-char minimum: M7Z, M3A, G6M etc. are real contest calls in SCP.
            if len(call) < 3 or call in FALSE_POSITIVES:
                continue
            if call in self.blacklist:
                continue

            # Strip slash suffix and spot the BASE call only (RBN convention).
            # Live SDC comparison 2026-04-25: SDC's spots have ZERO slashes;
            # they all strip to base. RBN aggregator filters slash spots
            # against MASTER.SCP (base-only) so they're dropped upstream
            # anyway — emitting them is wasted work plus it inflates our
            # FP count with garbled suffixes (N8KH/B, K8MR/HPT, W4DXM/IDR
            # etc., all from decoder bit errors after the base call).
            #
            # Either side of the slash that's a base call in SCP wins.
            # If BOTH sides are SCP base calls (e.g. W4/N1ABC = N1ABC
            # operating from W4 area), prefer the longer one (the actual
            # operator's call, not the regional prefix).
            if '/' in call:
                _parts = call.split('/', 1)
                _candidates = []
                if _is_base_call(_parts[0]) and _parts[0] in self.valid_calls:
                    _candidates.append(_parts[0])
                if _is_base_call(_parts[1]) and _parts[1] in self.valid_calls:
                    _candidates.append(_parts[1])
                if _candidates:
                    call = max(_candidates, key=len)
                # else: leave call as-is, will fail SCP check below
            # Track whether `call` came from a decoder-error correction.
            # Force corrected calls through bypass (multi-sighting) instead
            # of exact (single-shot with context): SCP membership of the
            # corrected call doesn't prove the decoder heard it correctly.
            # Live-RF data (2026-04-26 05:17 UTC) showed Bayesian hallucinating
            # N4UL from a clean DF7TV signal; treating that as "exact" plus
            # context-gated would spot N4UL.  Multi-sighting catches the drift.
            #
            # Two correction modes, both only attempted at sane WPM (decoder
            # output above 45 WPM is almost always noise hallucination):
            #   leading-letter — first char garbled (T1LZ → K1LZ)
            #   prefix-extend  — trailing char dropped (EI5K → EI5KF)
            # Each requires an unambiguous single SCP match, else stay quiet.
            forced_bypass = False
            if '/' not in call and 0 < wpm <= 45:
                _corrected = self._correct_leading_letter(call) \
                          or self._extend_truncated_call(call)
                if _corrected:
                    log.info("SCP correct: %s → %s @ %.1f kHz wpm=%d",
                             call, _corrected, freq_khz, wpm)
                    call = _corrected
                    forced_bypass = True

            # SCP bucket: collapse single-edit garbled variants to nearest
            # SCP-valid call. VM4FO/ITM4FO/EVM4FO → KM4FO. K8MA and K8MR
            # stay distinct (both SCP-valid → no merge). Bucketing always
            # logs the mapping; whether to SUBSTITUTE the call (emit bucket
            # form instead of raw) is controlled by gate_scp_bucket_substitute.
            #
            # Short-target guard (M5M / G7D class): a 3-char SCP target is a
            # noise magnet — the edit-1 neighbourhood is ~62 alternatives at
            # every position, so random noise routinely lands "next to" one.
            # 2026-05-14 production data: 12 bucket-substitutions to G5E /
            # M3E / M5A in 24 min (all from noise inputs like D5E / E5E / E3E
            # / T5A). For targets ≤3 chars, require peer-skimmer corroboration
            # via S-floor cache before allowing the substitution. Falls back
            # to raw-call processing otherwise (which will likely be filtered
            # downstream by SCP / patt3ch since the raw is non-SCP).
            if '/' not in call:
                _bucket = self._scp_bucket(call)
                if _bucket != call and _bucket in self.valid_calls:
                    if (len(_bucket) <= 3
                            and self.gate_config.get('gate_short_scp_bucket', True)
                            and not self._has_recent_band_support(_bucket, freq_khz, now, exclude_self=True)):
                        log.info("SCP bucket: %s → %s @ %.1f kHz SUPPRESSED "
                                 "(short target, no peer corroboration)",
                                 call, _bucket, freq_khz)
                        continue
                    log.info("SCP bucket: %s → %s @ %.1f kHz", call, _bucket, freq_khz)
                    if self.gate_config['gate_scp_bucket_substitute']:
                        call = _bucket

            # Re-check blacklist after slash-strip / bucket substitution.
            # Decoder noise can map to a blacklisted call via edit-1
            # bucket substitute (e.g. "K7A" → "C7A", "K0A" → "B0A").
            # Without this re-check the blacklist is bypassed for any
            # call our decoder produces a typo'd version of.
            if call in self.blacklist:
                continue

            # Global WPM sanity gate.  Contest CW tops out around 40 WPM in
            # practice; faster is almost always decoder frenzy / a mis-decode
            # snapping noise onto a real call.  MAX_WPM=40 (see constant).
            if wpm > self.MAX_WPM:
                continue
            if call in self.valid_calls and not forced_bypass:
                seen_p1.add(call)
                # Primary decoder exact match — suppress secondary decoders here
                if dec_type in ('primary', 'itila'):
                    self._primary_matched.add(freq_bin)
                    self._cycle_calls[call].add(freq_bin)
                info = self._tracking[call]
                info['count'] += 1
                info['freq'] = freq_khz
                info['snr'] = max(info['snr'], snr)
                info['last_seen'] = now   # for _sweep_all_caches TTL
                self._record_sighting(call, freq_bin, now)
                recent_count = self._count_recent_sightings(call, freq_bin, now)
                # Context check: only look at RECENT text (last ~500 chars)
                # to avoid "CQ" appearing by chance in hours of noise output.
                recent_ctx = context_clean[-500:] if len(context_clean) > 500 else context_clean
                has_context = bool(CQ_PATTERNS.search(recent_ctx))
                min_s = self._effective_min_sightings(call, freq_khz, snr, now)
                # CQ-runner gate: when a CQ context exists AND we identified
                # the runner adjacent to CQ, only THAT call passes via context.
                # Other SCP-valid calls in the same buffer are likely worked
                # stations from the runner's QSO and must satisfy
                # multi-sighting on their own to be spotted. This kills the
                # 59% wrong-call-of-real-signal failure mode (2026-04-26 RBN
                # cross-check). When no runner could be identified despite
                # has_context (CQ token garbled, no adjacent base call), fall
                # back to original permissive behavior.
                # Bucket-aware comparison: cq_runner_bucket is already a
                # bucket form. Compare against this call's bucket so the
                # gate works whether or not gate_scp_bucket_substitute
                # is on (raw call vs bucket call shouldn't affect runner
                # identification).
                _call_bucket = self._scp_bucket(call)
                if (self.gate_config['gate_cq_runner']
                        and has_context and cq_runner_bucket is not None):
                    gate = (_call_bucket == cq_runner_bucket) or (recent_count >= min_s)
                    if not gate and self.gate_config['gate_telemetry']:
                        log.debug("WOULD-GATE cq_runner: %s @ %.1f kHz "
                                  "(runner=%s, count=%d)",
                                  call, freq_khz, cq_runner_bucket, recent_count)
                else:
                    gate = has_context or recent_count >= min_s
                    # Telemetry: log what cq_runner WOULD have done if enabled
                    if (self.gate_config['gate_telemetry']
                            and has_context and cq_runner_bucket is not None
                            and _call_bucket != cq_runner_bucket
                            and recent_count < min_s):
                        log.debug("PHANTOM cq_runner: %s @ %.1f kHz would suppress "
                                  "(runner=%s)", call, freq_khz, cq_runner_bucket)

                # Deferred consensus gate: emit at most one call per freq_bin,
                # picked by majority sightings after COMMIT_THRESHOLD total
                # sightings have accumulated at that freq across all calls.
                # Suppresses the multiple-spots-from-one-real-signal pattern
                # where K4R/K4RU/K4RUM/K4RUMN/TT5CM all get emitted from one
                # K4RUM CQ. Once a freq commits to a call, other calls there
                # are silenced for COMMIT_LOCK_SEC; reset when the committed
                # call hasn't been re-sighted in COMMIT_LOCK_SEC.
                if gate and self.gate_config['gate_freq_consensus']:
                    committed = self._freq_committed.get(freq_bin)
                    if committed:
                        committed_call, _ = committed
                        if not self._committed_call_alive(committed_call, freq_bin, now):
                            del self._freq_committed[freq_bin]
                            committed = None
                        elif call != committed_call:
                            gate = False  # suppress non-committed call at this freq
                    if gate and not committed:
                        total_at_freq = self._count_freq_total(freq_bin, now)
                        thresh = self._adaptive_commit_threshold(freq_bin, now)
                        if total_at_freq < thresh:
                            gate = False  # not enough evidence yet — defer
                        else:
                            winner_call, winner_n = self._freq_winner(freq_bin, now)
                            if winner_call != call:
                                gate = False  # this call isn't the winner
                            else:
                                self._freq_committed[freq_bin] = (call, now)
                                log.info("FREQ COMMIT: %s @ bin=%d (%d/%d sightings, thresh=%d)",
                                         call, freq_bin, winner_n, total_at_freq, thresh)

                # CQ-runner bypasses freq-leader gate.  _is_freq_leader was
                # designed to suppress decoder hallucinations of a single
                # real call (K4R / K4RU / K4RUM all from K4RUM) — it picks
                # the call with most recent sightings at this freq.  But it
                # also blocks the legitimate runner when callers spotted
                # first ratchet the leader count up.  K0TG (real CQer at
                # 7040.9) got 1 sighting per window, KK4E/W6SX/VE3KP cycled
                # through as leaders, K0TG never caught up → never spotted
                # for 15 min of CW. Runner bypass is safe because cq_runner
                # identification is per-call: only the specific call adjacent
                # to a CQ trigger bypasses; hallucinations of that call
                # (different SCP buckets) still compete normally.
                _is_cq_runner_here = (cq_runner_bucket is not None
                                      and _call_bucket == cq_runner_bucket)
                if gate and self._can_respot(call, freq_khz, now) \
                        and (_is_cq_runner_here
                             or self._is_freq_leader(call, freq_bin, now)):
                    if len(self._cycle_calls[call]) < 3:  # hallucination check
                        if self._harmonic_check(call, freq_khz, snr, now):
                            continue
                        self._mark_spotted(call, freq_khz, now)
                        spots.append({
                            'call': call,
                            'freq_khz': freq_khz,
                            'snr': snr,
                            'wpm': wpm,
                            'method': 'exact',
                        })
                        self._ingest_support(call, freq_khz, 'OS:self', now)
                        self._record_fundamental(call, freq_khz, snr, now)
            elif self.scp_bypass_threshold and CALL_RE.match(call) \
                    and call not in seen_p1:
                # Non-SCP structurally-valid call. Two layered behaviors,
                # each flag-controlled:
                #   gate_patt3ch_filter — drop calls not matching patt3ch.lst
                #   gate_bypass_consensus — bypass goes through freq consensus
                # When both off (ship-it default): emit on simple count
                # threshold, tag with patt3ch result for downstream visibility.
                seen_p1.add(call)  # dedupe within this process() call
                if wpm > self.MAX_WPM:
                    continue
                # gate_dit_heavy_bypass: hard-suppress 3-5 char calls composed
                # mostly of 0-dah chars on the bypass path (not in MASTER.SCP).
                # These are overwhelmingly noise/QRN hallucinations — the
                # decoder's beam search snaps onto E/I/S/H/5 chars when the
                # signal envelope is dominated by a quasi-periodic dit-rate
                # carrier. Real ≤5 char calls with this composition are rare
                # and almost always already in SCP (would go through [exact]
                # or bucket path instead).
                if (self.gate_config.get('gate_dit_heavy_bypass', True)
                        and _is_dit_heavy_short(call)):
                    if self.gate_config['gate_telemetry']:
                        log.info("BYPASS suppress (dit-heavy-short): %s @ %.1f kHz",
                                 call, freq_khz)
                    continue
                # gate_rare_dxcc_bypass: suppress bypass [unverified] spots whose
                # prefix is a rare/most-wanted DXCC entity.  Real activity there is
                # always SCP-listed (→ [exact] path), so a non-SCP bypass match is
                # a ghost — and these prefixes are HamAlert magnets (T5/Somalia,
                # N6TA report).  Skipped for SCP-corrected (forced_bypass) calls,
                # which are SCP-backed.  See feedback_bypass_consensus_gate.
                if (self.gate_config.get('gate_rare_dxcc_bypass', True)
                        and not forced_bypass and _is_rare_dxcc_prefix(call)):
                    if self.gate_config['gate_telemetry']:
                        log.info("BYPASS suppress (rare-DXCC prefix): %s @ %.1f kHz",
                                 call, freq_khz)
                    continue
                patt3ch_match = self._matches_patt3ch(call)  # 'active' / 'rare' / None
                if self.gate_config['gate_patt3ch_filter'] and patt3ch_match is None:
                    # Drop bypass calls not matching any common pattern.
                    # Likely noise — fragments / contest-exchange garbage.
                    continue
                elif (patt3ch_match is None
                      and self.gate_config['gate_telemetry']):
                    log.debug("PHANTOM patt3ch_filter: %s @ %.1f kHz "
                              "would suppress (no pattern match)",
                              call, freq_khz)
                self._record_sighting(call, freq_bin, now)

                bypass_gate = True
                if self.gate_config['gate_bypass_consensus']:
                    # Per-freq consensus + lock for bypass. Tighter floor:
                    # patt3ch active ("+") = 3 sightings, rare = 5.
                    committed = self._freq_committed.get(freq_bin)
                    if committed:
                        committed_call, _ = committed
                        if not self._committed_call_alive(committed_call, freq_bin, now):
                            del self._freq_committed[freq_bin]
                            committed = None
                        elif call != committed_call:
                            bypass_gate = False
                    if bypass_gate and not committed:
                        total_at_freq = self._count_freq_total(freq_bin, now)
                        base_thresh = self._adaptive_commit_threshold(freq_bin, now)
                        floor = 2 if patt3ch_match == 'active' else 5
                        thresh = max(base_thresh, floor)
                        if total_at_freq < thresh:
                            bypass_gate = False
                        else:
                            winner_call, winner_n = self._freq_winner(freq_bin, now)
                            if winner_call != call:
                                bypass_gate = False
                            else:
                                self._freq_committed[freq_bin] = (call, now)
                                log.info("FREQ COMMIT (bypass/%s): %s @ bin=%d (%d/%d sightings, thresh=%d)",
                                         patt3ch_match, call, freq_bin, winner_n, total_at_freq, thresh)
                else:
                    # Simple count-threshold path (pre-tonight behavior):
                    # promote when same (call, freq_kHz_bucket) has been
                    # decoded N times, where N = scp_bypass_threshold.
                    bypass_freq = int(round(freq_khz))
                    bkey_count = (call, bypass_freq)
                    self._bypass_counts[bkey_count] += 1
                    self._bypass_counts_ts[bkey_count] = now
                    if self._bypass_counts[bkey_count] < self.scp_bypass_threshold:
                        bypass_gate = False

                bkey = (call, int(round(freq_khz)))
                if bypass_gate and bkey not in self._bypass_spotted \
                        and self._can_respot(call, freq_khz, now):
                    if self._harmonic_check(call, freq_khz, snr, now):
                        continue
                    self._bypass_spotted.add(bkey)
                    self._bypass_spotted_ts[bkey] = now
                    log.info("SCP bypass: %s at %.1f kHz [patt3ch=%s]",
                             call, freq_khz, patt3ch_match or 'none')
                    self._mark_spotted(call, freq_khz, now)
                    spots.append({
                        'call': call,
                        'freq_khz': freq_khz,
                        'snr': snr,
                        'wpm': wpm,
                        'method': 'unverified',
                    })
                    self._ingest_support(call, freq_khz, 'OS:self', now)
                    self._record_fundamental(call, freq_khz, snr, now)

        # Path 1b (sliding window on collapsed text) DISABLED 2026-04-25.
        # It scanned every 4-7 char window across the no-spaces decoded text
        # and snap-matched against the ~50K SCP entries. With that many calls
        # in the database, random 4-5 char substrings inside noisy decoder
        # output match valid SCP calls often enough to slip past the
        # sightings gate. Live UK/EI DX 17:30 UTC: 14038.8 kHz produced
        # 5 different SCP-valid spots (N0HJZ, N5KW, VE7ZO, W0PI, WF3T) from
        # ONE real signal — Path 1b was the source. Path 1a (regex with
        # word boundaries) catches real calls fine; the "embedded in noise"
        # recall recovery isn't worth the precision cost.

        # --- Path 2: Fragment accumulation + fuzzy match ---
        # Secondary decoders (bmorse) skip fragment accumulation — their noise
        # output pollutes the accumulator and generates false positives.
        # They only contribute via Path 1 exact SCP matches above.
        if dec_type == 'secondary':
            return spots

        # Extract callsign-shaped fragments from collapsed text
        # (spaces in decoded text break up callsigns — collapse them)
        collapsed = re.sub(r'[^A-Z0-9]', '', clean)

        # Regex on collapsed text
        for m in CALL_RE.finditer(collapsed):
            frag = m.group(1)
            if len(frag) < 4 or frag in FALSE_POSITIVES:
                continue
            self._freq_fragments[freq_bin][frag] += 1
            self._freq_last_seen[freq_bin] = now

        # Also slide a window to catch fragments the regex misses
        for wlen in range(4, 7):
            for i in range(len(collapsed) - wlen + 1):
                frag = collapsed[i:i+wlen]
                # Must look like a callsign: has both letters and digits
                if not re.match(r'[A-Z0-9]{1,2}\d[A-Z]', frag):
                    continue
                if frag in FALSE_POSITIVES:
                    continue
                self._freq_fragments[freq_bin][frag] += 1
                self._freq_last_seen[freq_bin] = now

        # --- Path 3: Fragment clustering + consensus + SCP match ---
        # Group fragments at this frequency, find consensus via majority vote
        frags_at_freq = self._freq_fragments[freq_bin]
        if len(frags_at_freq) >= 3:
            # Group fragments by length, find most common length
            by_len = defaultdict(list)
            for frag, count in frags_at_freq.items():
                for _ in range(count):
                    by_len[len(frag)].append(frag)

            for frag_len, frag_list in by_len.items():
                if len(frag_list) < 3 or frag_len < 4:
                    continue

                # Majority vote per character position
                consensus = []
                for pos in range(frag_len):
                    chars = defaultdict(int)
                    for f in frag_list:
                        chars[f[pos]] += 1
                    best_char = max(chars, key=chars.get)
                    confidence = chars[best_char] / len(frag_list)
                    consensus.append((best_char, confidence))

                consensus_str = ''.join(c for c, _ in consensus)
                avg_confidence = sum(conf for _, conf in consensus) / len(consensus)

                if avg_confidence < 0.70 or len(frag_list) < 3:
                    continue

                # Check consensus against SCP — exact first, then fuzzy
                if consensus_str in self.valid_calls:
                    info = self._tracking[consensus_str]
                    info['last_seen'] = now
                    if self._can_respot(consensus_str, freq_khz, now) \
                            and self._is_freq_leader(consensus_str, freq_bin, now):
                        if consensus_str not in self.blacklist:
                            self._mark_spotted(consensus_str, freq_khz, now)
                            info['freq'] = freq_khz
                            info['snr'] = snr
                            if self._harmonic_check(consensus_str, freq_khz, snr, now):
                                frags_at_freq.clear()
                                continue
                            spots.append({
                                'call': consensus_str,
                                'freq_khz': freq_khz,
                                'snr': snr,
                                'wpm': wpm,
                                'method': f'consensus(n={len(frag_list)},conf={avg_confidence:.0%})',
                            })
                            self._ingest_support(consensus_str, freq_khz, 'OS:self', now)
                            self._record_fundamental(consensus_str, freq_khz, snr, now)
                            log.info("Consensus: %s (n=%d, %.0f%% conf) @ %.1f kHz",
                                     consensus_str, len(frag_list),
                                     avg_confidence * 100, freq_khz)
                            # Clear fragments for this freq after spotting
                            frags_at_freq.clear()
                else:
                    # Fuzzy SCP match on consensus
                    fuzzy = self._fuzzy_match(consensus_str, max_dist=1)
                    if fuzzy and avg_confidence >= 0.90:
                        best_call, best_dist = min(fuzzy, key=lambda x: x[1])
                        info = self._tracking[best_call]
                        info['last_seen'] = now
                        if self._can_respot(best_call, freq_khz, now) \
                                and self._is_freq_leader(best_call, freq_bin, now):
                            if best_call not in self.blacklist:
                                self._mark_spotted(best_call, freq_khz, now)
                                info['freq'] = freq_khz
                                info['snr'] = snr
                                if self._harmonic_check(best_call, freq_khz, snr, now):
                                    frags_at_freq.clear()
                                    continue
                                spots.append({
                                    'call': best_call,
                                    'freq_khz': freq_khz,
                                    'snr': snr,
                                    'wpm': wpm,
                                    'method': f'fuzzy_consensus(d={best_dist},n={len(frag_list)},conf={avg_confidence:.0%})',
                                })
                                self._ingest_support(best_call, freq_khz, 'OS:self', now)
                                self._record_fundamental(best_call, freq_khz, snr, now)
                                log.info("Fuzzy consensus: '%s' → %s (d=%d, n=%d, %.0f%%)",
                                         consensus_str, best_call, best_dist,
                                         len(frag_list), avg_confidence * 100)
                                frags_at_freq.clear()

        # Expire old frequency bins (>60s since last seen)
        expired = [fb for fb, t in self._freq_last_seen.items()
                   if now - t > 60]
        for fb in expired:
            del self._freq_fragments[fb]
            del self._freq_last_seen[fb]

        return spots

    def reset_cycle(self):
        """Reset per-cycle hallucination tracking."""
        self._cycle_calls.clear()


class SparkGap:
    """Main daemon — streaming architecture with dynamic decoder instances."""

    def __init__(self, config):
        self.cfg = config
        self.receiver = None
        self.manager  = None   # single-band legacy ref (= self.managers[0])
        self.managers  = []    # one InstanceManager per band
        self._band_meta = []   # [(name, center_hz, rx_index), ...]
        self.tracker = None
        self.telnet = None
        self.telnet_local = None   # telnet_local_port, else None
        self.running = False
        self.spot_count = 0
        self.ft8_spot_count = 0   # FT8 and FT4 decodes, apart from spot_count (cdub89/SparkGap#72)
        self._rtty_excluded = 0     # RTTY signals CW bins were kept off (rtty_excludes_cw)
        self.start_time = None
        self._iq_lock = threading.Lock()
        self._wav_lock = threading.Lock()   # the receive thread writes; a live record change opens and closes
        self._iq_trimmed = 0  # IQ samples discarded by the Python receiver path
        # Per-band IQ buffers keyed by rx_index.  For single-band configs
        # rx_index=0 is the only key (same as before).
        self._band_bufs = {}   # rx_index → {'iq': (n, 2) array, 'i': [], 'q': []}
        self._controls = []    # (change, reply) live changes from the GUI feed, run by run()
        self._pause_ask = False   # the server's pause (True) or play (False), applied by run()
        # Software frequency calibration. ppm_offset > 0 means our
        # uncorrected reports run high; we subtract it before emitting.
        # Replaces a hardware GPSDO until/unless we add the R25/R26
        # mod + Bodnar 125 MHz reference.
        self.ppm_offset = float(self.cfg.get('ppm_offset', 0.0))
        # ppm_offset_file: a file holding the offset (one number), read at start and again whenever
        # it changes, so a calibration job can correct the reports without a restart
        self._ppm_file = self.cfg.get('ppm_offset_file')
        self._ppm_mtime = None
        self._read_ppm_file()

    def broadcast(self, stream='all', **spot):
        """Send a spot to the telnet ports. stream 'all' (FT8, RTTY, CW without spot_rule) and
        'rbn' (the spot rule's): both ports. 'local' (FT8 beside an Aggregator): the local port only."""
        if stream != 'local':
            self.telnet.broadcast_spot(**spot)
        if self.telnet_local is not None:
            self.telnet_local.broadcast_spot(**spot)

    def _feed_takes(self, stream):
        """Whether the GUI feed shows a spot of this stream. gui_feed "spots": "rbn" (default)
        follows telnet_port, "local" follows telnet_local_port (every spot)."""
        if str((self.cfg.get('gui_feed') or {}).get('spots', 'rbn')).lower() != 'local':
            return stream != 'local'
        return True

    def _exclude_cw(self, band_name, lo_hz, hi_hz, hold_sec):
        """Keep the CW scanner of band_name off [lo_hz, hi_hz] for hold_sec."""
        for (bn, _c, _rx), mgr in zip(self._band_meta, getattr(self, 'managers', [])):
            scanner = getattr(mgr, '_itila_scanner', None)
            if bn == band_name and scanner is not None and getattr(scanner, '_sc', None):
                return scanner._sc.exclude(lo_hz, hi_hz, hold_sec)
        return False

    PPM_FILE_MAX = 20.0      # a larger offset in ppm_offset_file is a mistake, not a calibration

    def _read_ppm_file(self):
        """ppm_offset_file changed since the last read: take its number as ppm_offset. A missing
        file, or one that is not a number within PPM_FILE_MAX, leaves the offset as it is."""
        path = self._ppm_file
        if not path or not os.path.exists(path):
            return
        mtime = os.path.getmtime(path)
        if mtime == self._ppm_mtime:
            return
        self._ppm_mtime = mtime
        try:
            with open(path) as f:
                text = next((ln.split('#')[0].strip() for ln in f if ln.split('#')[0].strip()), '')
            ppm = float(text)
        except (OSError, ValueError):
            log.warning("ppm_offset_file %s: no number in it; ppm_offset stays %+.3f", path, self.ppm_offset)
            return
        if not np.isfinite(ppm) or abs(ppm) > self.PPM_FILE_MAX:        # nan passes a range test
            log.warning("ppm_offset_file %s: %+.3f ppm is not finite or past %.0f; ppm_offset stays %+.3f",
                        path, ppm, self.PPM_FILE_MAX, self.ppm_offset)
            return
        if ppm != self.ppm_offset:
            log.info("ppm_offset %+.3f -> %+.3f (from %s)", self.ppm_offset, ppm, path)
            self.ppm_offset = ppm

    def _corrected_freq_khz(self, raw_khz):
        """Apply ppm_offset calibration to a freq emission. No-op when 0."""
        if not self.ppm_offset:
            return raw_khz
        return raw_khz * (1.0 - self.ppm_offset * 1e-6)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _resolve_band(band_entry, sample_rate):
        """Return (name, center_hz) from a bands[] config entry.

        Accepts:
          '40m'             → ('40m', 7048000) at 96 kHz: the span starts at the band's CW edge
          7090000           → ('7090', 7090000)
          {'center_khz': 7090, 'rx_index': 0}  → ('7090', 7090000)
          {'center_hz': 7090000}                → ('7090000', 7090000)
        """
        if isinstance(band_entry, dict):
            if 'center_khz' in band_entry:
                hz = int(band_entry['center_khz'] * 1000)
            elif 'center_hz' in band_entry:
                hz = int(band_entry['center_hz'])
            else:
                raise ValueError(f"Band dict must have center_khz or center_hz: {band_entry}")
            name = band_entry.get('name', str(int(hz // 1000)))
            return name, hz
        if band_known(band_entry):
            return band_entry, band_center_hz(band_entry, sample_rate)
        return str(band_entry), int(band_entry)

    async def start(self):
        self.start_time = time.time()

        self._add_calls_path = self.cfg.get('add_calls', 'add_calls.txt')
        spot_log_path = self.cfg.get('spot_log')
        self._spot_log = open(spot_log_path, 'a', buffering=1) if spot_log_path else None

        # All-band IQ recorder (see iq_recorder.py): the C receiver's minute swaps, or the Python receive
        # path's minute buffers (_py_minute_tick) at 96 or 192 kHz. record_wav below is the older single-band one.
        self._iq_rec = self._make_iq_recorder()
        self._iq_cap = set()   # the C receiver's bands whose minute capture runs (its buffers held)

        self._wav_record = None
        self._wav_path = None
        if self.cfg.get('record_wav'):
            try:
                self._open_wav(self.cfg['record_wav'])
            except OSError as e:
                log.error("Recording IQ not started: %s", e)
        calls, blacklist, add_calls = load_callsign_db(
            _master_scp(self.cfg),
            self._add_calls_path,
            self.cfg.get('blacklist', 'blacklist.txt'),
        )
        self._add_calls_mtime = (os.path.getmtime(self._add_calls_path)
                                 if os.path.exists(self._add_calls_path) else 0)
        # the daily list refresh (MASTER.SCP, patt3ch.lst, RBN known calls) without a restart, and MASTER.SCP
        # reloaded whenever its file changes (a manual or pre-contest update dropped in)
        self._scp_path = _master_scp(self.cfg)
        self._scp_mtime = os.path.getmtime(self._scp_path) if os.path.exists(self._scp_path) else 0
        self._lists_day = (time.strftime('%Y-%m-%d', time.gmtime()) if _lists_refresh_day(time.time(), None)
                           else time.strftime('%Y-%m-%d', time.gmtime(time.time() - 86400)))
        self._lists_job = None
        self._lists_got = None
        # Build gate_config from any of the gate_* / enable_* keys in cfg.
        # SpotTracker fills in any missing keys from GATE_DEFAULTS (ship-it
        # mode = all gates off, caller-spotting on).
        gate_config = {k: self.cfg[k] for k in SpotTracker.GATE_DEFAULTS
                       if k in self.cfg}
        self.tracker = SpotTracker(calls, blacklist,
                                   self.cfg.get('respot_interval', 120),
                                   add_calls=add_calls,
                                   patt3ch_path=_fetch_rbn_files(self.cfg),
                                   scp_bypass_threshold=int(self.cfg.get('scp_bypass_threshold', 0)),
                                   gate_config=gate_config,
                                   recent_band_config=self.cfg.get('recent_band_floor'))
        _note_retired_keys(self.cfg)
        _select_bin_liveness(self.cfg.get('itila2_bin_liveness', False), _liveness_list(self.cfg, self.tracker),
                             _spot_rule_name(self.cfg) == 'repeat')
        _select_decode_threads(self.cfg.get('itila_decode_threads', 1))
        _select_snr_decoder(_snr_decoder_on(self.cfg))
        _select_afc(self.cfg.get('itila2_afc', False) and self.cfg.get('cw_decoder') != 'itila3')   # itila3 has no AFC (chorus3: its DeepCW scanner takes it)
        _select_fold_mask(self.cfg.get('itila2_fold_mask', False))
        _select_tone_lock(0 if self.cfg.get('cw_decoder') == 'itila3' else self.cfg.get('itila2_tone_lock_hz', 0))
        _select_parallel_decode(self.cfg.get('itila2_parallel_decode', False))
        if _select_spot_rule(_spot_rule_name(self.cfg)):
            self.tracker.spot_rule = _make_spot_rule(self.cfg, self.tracker)
            if self.cfg.get('cw_decoder') in ('chorus', 'chorus3'):
                self.tracker.chorus_rule = _make_spot_rule(self.cfg, self.tracker)   # DeepCW's windows (chorus3: words)
                _link_peers(self.tracker)
            log.info("Spot rule: Gated Rule")
        # If the gate is configured (peers listed), start the peer-tee
        # threads regardless of whether the gate is currently on. The
        # support map is cheap to maintain and we want it warm if the
        # gate is flipped on at runtime via config reload.
        if self.cfg.get('recent_band_floor', {}).get('peers'):
            self.tracker.start_recent_band_tees(self.cfg.get('callsign'))

        self.telnet = SpotTelnetServer(
            host=self.cfg.get('telnet_host', '0.0.0.0'),
            port=self.cfg.get('telnet_port', 7300),
            callsign=self.cfg.get('callsign', 'WF8Z'),
            node_call=self.cfg.get('node_call', 'SPARK-2'),
            skimmer_suffix=self.cfg.get('skimmer_suffix', '-#'),
            source_tag=self.cfg.get('source_tag', 'SG'),
            op_name=self.cfg.get('op_name', ''),
            qth=self.cfg.get('qth', ''),
            grid=self.cfg.get('grid', ''),
            validation_level=self.cfg.get('validation_level', 'Normal'),
            cq_only=_telnet_cq_only(self.cfg),
        )
        await self.telnet.start()
        # telnet_local_port: a second port for local users, with telnet_port's spots.
        if self.cfg.get('telnet_local_port'):
            self.telnet_local = SpotTelnetServer(
                host=self.cfg.get('telnet_host', '0.0.0.0'),
                port=int(self.cfg['telnet_local_port']),
                callsign=self.cfg.get('callsign', 'WF8Z'),
                node_call=self.cfg.get('node_call', 'SPARK-2'),
                skimmer_suffix=self.cfg.get('skimmer_suffix', '-#'),
                source_tag=self.cfg.get('source_tag', 'SG'),
                op_name=self.cfg.get('op_name', ''),
                qth=self.cfg.get('qth', ''),
                grid=self.cfg.get('grid', ''),
                validation_level=self.cfg.get('validation_level', 'Normal'),
                cq_only=_telnet_cq_only(self.cfg, local=True),
            )
            await self.telnet_local.start()
            log.info("Local telnet port %d: same spots as port %d",
                     self.cfg['telnet_local_port'], self.cfg.get('telnet_port', 7300))
        # spot_rule_memory: a restart keeps the re-spot table, so a station spotted minutes
        # before it is not spotted again (on with itila2: a file beside the config)
        _load_spot_memory(self.cfg.get('spot_rule_memory'), self.tracker, self.tracker.clock())

        # ----------------------------------------------------------------
        # Band configuration — supports single band (legacy) and multi-band
        # ----------------------------------------------------------------
        bands_cfg = self.cfg.get('bands', ['20m'])
        self._band_meta = []
        for idx, entry in enumerate(bands_cfg):
            name, center_hz = self._resolve_band(entry, self.cfg.get('sample_rate', 48000))
            # rx_index: explicit in dict, else sequential (0, 1, 2, …)
            rx_idx = entry.get('rx_index', idx) if isinstance(entry, dict) else idx
            self._band_meta.append((name, center_hz, rx_idx))
            self._band_bufs[rx_idx] = {
                'iq': np.empty((0, 2)),   # the peak scan's last PEAK_SCAN_SAMPLES (cdub89/SparkGap#16)
                'raw': [],   # iq_samples per packet from the receiver thread, unconverted
                'i': [],
                'q': [],
                'min_i': [], 'min_q': [], 'min_n': 0, 'min_t0': 0.0,   # the minute for FT8/RTTY (_py_minute_add)
            }

        self._set_telnet_bands()

        rx_sample_rate = self.cfg.get('sample_rate', 48000)
        rates = (192000,) if self.cfg.get('use_pfb_scanner') or self.cfg.get('pfb_scanner_bands') else (48000, 96000, 192000)
        if self.cfg.get('use_itila') and rx_sample_rate not in rates:
            log.error("use_itila needs sample_rate in %s, got %d", rates, rx_sample_rate)
            return False
        try:
            _select_cw_decoder(self.cfg.get('cw_decoder', 'itila2'))
            _select_deepcw(self.cfg)
            _ledger_attach(self.tracker, self.cfg)
            _select_rival_reads(self.cfg.get('chorus_rival_reads', False))
            _select_near_rival(self.cfg.get('chorus_near_rival', False), self.cfg.get('chorus_silent_listen', False))
            _set_known_calls(self.cfg)
        except (ValueError, RuntimeError) as e:
            log.error("%s", e)
            return False
        sdr_port = self.cfg.get('sdr_port', 1024)

        sdr_ip = self.cfg.get('sdr_ip')
        radio_name = self.cfg.get('sdr_type') == 'flex' and self.cfg.get('radio')
        if self.cfg.get('sdr_type') == 'rtp':       # radiod's channels: no radio to find
            device_ip = None
        elif radio_name:   # the radio file (Discover): its address, and its serial if it moves
            device_ip = flex_iq.bind_radio(flex_iq.radio_path(os.path.dirname(_config_path or '.'), radio_name))
            log.info("Flex radio %s at %s (its radio file)", radio_name, device_ip)
        elif sdr_ip:
            log.info("Using direct SDR IP: %s", sdr_ip)
            device_ip = sdr_ip
        else:
            devices = discover(port=sdr_port)
            if not devices:
                log.error("No HPSDR devices found")
                return False
            device_ip = devices[0]['ip']
        sdr_type = self.cfg.get('sdr_type', 'hpsdr')

        n_bands = len(self._band_meta)

        if sdr_type == 'rtp':
            # ka9q-radio radiod channels over RTP, one per band (hotairfred/SparkGap#146)
            from rtp_receiver import RtpReceiver
            group = self.cfg.get('rtp_group')
            if not group:
                log.error("sdr_type rtp needs rtp_group: radiod's data multicast address or name")
                return False
            self.receiver = RtpReceiver(group, port=self.cfg.get('rtp_port', 5004),
                                        sample_rate=rx_sample_rate,
                                        encoding=self.cfg.get('rtp_encoding', 'f32le'),
                                        iface=self.cfg.get('rtp_iface'),
                                        use_dns=bool(self.cfg.get('rtp_use_dns', False)),
                                        status=(self.cfg.get('rtp_status')
                                                if self.cfg.get('rtp_create_channels') else None),
                                        # rtp_c_reader (on unless false): receive in C (librtp_fast.so) when built
                                        c_reader=self.cfg.get('rtp_c_reader') is not False)
            if self.cfg.get('rtp_create_channels') and not self.cfg.get('rtp_status'):
                log.error("rtp_create_channels needs rtp_status: radiod's status group (its config's status =)")
                return False
            for _name, center_hz, rx_idx in self._band_meta:
                self.receiver.set_frequency(rx_idx, center_hz)
            log.info("Using radiod RTP channels from %s (SSRC = centre in kHz: %s)%s", group,
                     ", ".join(str(round(c / 1000)) for _n, c, _r in self._band_meta),
                     ', created by SparkGap (rtp_create_channels)' if self.cfg.get('rtp_create_channels') else '')
        elif sdr_type == 'flex':
            # FlexRadio DAX-IQ path — single-band only for now
            _, center_hz, _ = self._band_meta[0]
            flex_port = self.cfg.get('flex_udp_port', 7791)
            self.receiver = FlexIQReceiver(device_ip, freq_hz=int(center_hz),
                                           sample_rate=rx_sample_rate,
                                           daxiq_channel=self.cfg.get('flex_daxiq_channel', 1),
                                           udp_port=flex_port,
                                           control_port=sdr_port,
                                           station=self.cfg.get('flex_station'),
                                           rxant=self.cfg.get('flex_rxant'),
                                           loopa=self.cfg.get('flex_loopa'),
                                           loopb=self.cfg.get('flex_loopb'),
                                           rfgain=self.cfg.get('flex_rfgain'))
            log.info("Using FlexRadio DAX-IQ receiver at %s", device_ip)
        else:
            # HPSDR Protocol 1 path (Red Pitaya) — supports n_receivers for multi-band
            listen_port = self.cfg.get('hpsdr_listen_port', sdr_port)
            passive = self.cfg.get('passive', False)
            rx_filter = self.cfg.get('rx_filter', None)
            n_rx = max(self.cfg.get('max_receivers', 1), n_bands)
            lna_gain = self.cfg.get('lna_gain', 20)

            # Use C receiver for multi-band (handles 9600+ pkt/s)
            self._use_c_receiver = (n_bands > 1 and _get_hpsdr_fast() is not None)
            if self._use_c_receiver:
                # hpsdr_restart_after_s: seconds without IQ before the start sequence is sent
                # again (another client stopped the radio); 0 = never
                self.receiver = _CReceiver(device_ip, sdr_port,
                                            n_rx, rx_sample_rate, lna_gain,
                                            self.cfg.get('hpsdr_restart_after_s', 30.0),
                                            listen_port=listen_port)
            else:
                self.receiver = HPSDRReceiver(device_ip, port=sdr_port,
                                              n_receivers=n_rx, sample_rate=rx_sample_rate,
                                              listen_port=listen_port,
                                              passive=passive, rx_filter=rx_filter)
                self.receiver.lna_gain = lna_gain
                self.receiver.restart_after_s = float(self.cfg.get('hpsdr_restart_after_s', 30.0))
            for _name, center_hz, rx_idx in self._band_meta:
                self.receiver.set_frequency(rx_idx, center_hz)
        if not getattr(self, '_use_c_receiver', False):
            # One thread feeds one band here: the pool's wake-ups cost more CPU than they save (cdub89/SparkGap#19 A5)
            global _scanner_pool
            _scanner_pool = False

        # ----------------------------------------------------------------
        # One InstanceManager per band
        # ----------------------------------------------------------------
        speeds_cfg = self.cfg.get('decoder_speeds', [0, 25, 30, 35])
        # Per-band PFB enable.  Two ways to specify:
        #   "use_pfb_scanner": true                — all bands on PFB
        #   "pfb_scanner_bands": ["20m", 7090000]  — listed bands on PFB (A/B test)
        # The list accepts band names ("20m") or center Hz ints (7090000).
        pfb_global = bool(self.cfg.get('use_pfb_scanner', False))
        pfb_bands_raw = self.cfg.get('pfb_scanner_bands', [])
        pfb_band_names = {str(b) for b in pfb_bands_raw}
        pfb_band_hz    = {int(b)  for b in pfb_bands_raw if isinstance(b, int)}
        # Per-band signal_min_snr override for PFB-using bands.  PFB has fixed
        # channelization cost regardless of bin count — we can run lower SNR
        # without the per-RX worker drowning the way per-bin scanners do.
        # Falls back to the global signal_min_snr when not set.
        pfb_min_snr = self.cfg.get('pfb_min_snr')
        global_min_snr = float(self.cfg.get('signal_min_snr', 8.0))
        # Per-band signal_min_snr override, keyed by center_hz as a string
        # (JSON object keys must be strings).  Use this to raise the CFAR
        # threshold on bands with heavy local QRM that produces phantom bins
        # (10m birdies, etc) — observed 2026-05-25 with 229+ bins on 10m at
        # ~1% spawn-to-CW-spot conversion.  Numeric value is dB above CFAR
        # local-median.  Takes precedence over pfb_min_snr.
        per_band_min_snr = self.cfg.get('per_band_min_snr', {}) or {}
        self.managers = []
        for _name, _center_hz, _rx_idx in self._band_meta:
            use_pfb_here = (pfb_global
                            or _name in pfb_band_names
                            or _center_hz in pfb_band_hz)
            min_snr_here = (float(pfb_min_snr) if (use_pfb_here and pfb_min_snr is not None)
                            else global_min_snr)
            # Per-band override wins if present
            override = per_band_min_snr.get(str(_center_hz))
            if override is None:
                override = per_band_min_snr.get(_name)
            if override is not None:
                old = min_snr_here
                min_snr_here = float(override)
                log.info("Per-band min_snr override for %s (%d Hz): %.1f -> %.1f dB",
                         _name, _center_hz, old, min_snr_here)
            mgr = InstanceManager(
                sample_rate=rx_sample_rate,
                decoder_bin=self.cfg.get('decoder_bin', './uhsdr_cw'),
                max_instances=self.cfg.get('max_instances', 150),
                max_channels=self.cfg.get('max_channels', None),
                signal_timeout=self.cfg.get('signal_timeout', 90),
                speeds=speeds_cfg,
                bmorse_bin=self.cfg.get('bmorse_bin', None),
                hamfist_bin=self.cfg.get('hamfist_bin', None),
                hamfist_scp=self.cfg.get('hamfist_scp', None),
                ml_model_path=self.cfg.get('ml_model', None),
                ml_min_confidence=float(self.cfg.get('ml_min_confidence', 0.7)),
                use_dispatcher=bool(self.cfg.get('use_cpp_dispatcher', False)),
                use_pfb_dispatcher=bool(self.cfg.get('use_cpp_pfb', False)),
                use_itila=bool(self.cfg.get('use_itila', False)),
                itila_ev_thresh=float(self.cfg.get('itila_ev_thresh', 2.0)),
                itila_window_sec=float(self.cfg.get('itila_window_sec', 60.0)),
                itila_min_snr=min_snr_here,
                itila_max_bins=int(self.cfg.get('itila_max_bins', 200)),
                use_pfb_scanner=use_pfb_here,
                valid_calls=calls,
                cw_min_khz=float(self.cfg.get('cw_min_khz', 0)),
                cw_max_khz=float(self.cfg.get('cw_max_khz', 99999)),
                enable_caller_spotting=bool(self.cfg.get('enable_caller_spotting', True)),
                gate_timing_cost=bool(self.cfg.get('gate_timing_cost', False)),
                timing_cost_max=float(self.cfg.get('timing_cost_max', 30.0)),
                exclude_ft8_freqs=bool(self.cfg.get('exclude_ft8_freqs', True)),
                exclude_ft4_freqs=bool(self.cfg.get('exclude_ft4_freqs', False)),
                cw_whole_segment=bool(self.cfg.get('cw_whole_segment', True)),
            )
            self.managers.append(mgr)
        # Legacy single-manager ref
        self.manager = self.managers[0]
        _start_gui_feed(self.cfg, [(n, c) for n, c, _ in self._band_meta], rx_sample_rate,
                        self.managers)
        if _gui_feed is not None and hasattr(self.receiver, 'retune'):
            _gui_feed.on_control = self._take_control
        if _gui_feed is not None:   # the rule of the spots the feed shows
            _gui_feed.on_why = lambda call, khz: _why_answer(self.tracker.spot_rule, call, khz)
        self._monitor = _monitor_hub(self.cfg, self.tracker) if _gui_feed is not None else None

        self.receiver.start()
        self.running = True

        for name, center_hz, rx_idx in self._band_meta:
            cal_center_khz = self._corrected_freq_khz(center_hz / 1000.0)
            log.info("SparkGap LIVE: %s (%.3f kHz) rx%d, telnet :%d",
                     name, cal_center_khz, rx_idx,
                     self.cfg.get('telnet_port', 7300))
        _start_link(self, self._link_receivers())
        _log_rbn_node(_rbn_spotter(self.cfg), self.cfg.get('grid', ''))
        _log_rbn_span(time.time(), [self._corrected_freq_khz(c / 1000.0) for _n, c, _r in self._band_meta],
                      rx_sample_rate)

        # SIGUSR1 → snapshot the current IQ buffer for every enabled band
        # to /tmp/diag_<band>_<HHMMSS>.wav for live-vs-replay diagnostics.
        # Reuses the FT8/RTTY capture buffer (requires either enable_ft8
        # or enable_rtty so the C-side accumulator is allocated).
        if getattr(self, '_use_c_receiver', False) and _minute_modes(self.cfg):
            try:
                signal.signal(signal.SIGUSR1, self._diag_iq_snapshot)
                log.info("SIGUSR1 handler installed: kill -USR1 %d for IQ snapshot", os.getpid())
            except Exception as e:
                log.warning("Failed to install SIGUSR1 handler: %s", e)

        return True

    def _set_telnet_bands(self):
        # Advertise band ranges in SETT response so Aggregator knows
        # what we cover. Range = center ± half scan bandwidth (kHz); skim_bandwidth_khz unset is
        # the receiver's span (sample_rate): 96 kHz on DAX-IQ 96k, 192 kHz on a 192k HPSDR receiver.
        half_bw_khz = _skim_bandwidth_khz(self.cfg) / 2.0
        self.telnet.bands = [
            (round(center_hz / 1000.0 - half_bw_khz, 1),
             round(center_hz / 1000.0 + half_bw_khz, 1))
            for _, center_hz, _ in self._band_meta
        ]
        if self.telnet_local is not None:
            self.telnet_local.bands = self.telnet.bands

    def _take_control(self, change, reply):
        """From the feed thread: one live change at a time, kept queued until it is done."""
        if self._controls:
            return reply(False, "busy: a change is under way")
        self._controls.append((change, reply))

    async def _live_change(self, change, reply):
        """A band change from the GUI feed, without a restart: Flex, one band, not recording, no
        per-band settings. The radio moves first; only then are the old band's IQ, decoders and
        waterfall dropped.  {"rx": {...}} changes our pan's receive path instead (antenna, loops,
        RF gain), checked against what the radio offers."""
        if set(change) == {'rx'}:
            return await self._live_rx(change['rx'], reply)
        if set(change) == {'record'}:
            return self._live_record(change['record'], reply)
        band = change.get('band')
        why = None
        if set(change) != {'band'}:
            why = "only the band can be changed live"
        elif len(self._band_meta) != 1:
            why = "not supported with more than one band"
        elif not band_known(band):
            why = "unknown band %r" % (band,)
        elif self.cfg.get('per_band_min_snr') or self.cfg.get('pfb_scanner_bands'):
            why = "not supported with per-band settings"
        if why:
            log.info("Live change %s refused: %s", change, why)
            return reply(False, why)
        rate = self.cfg.get('sample_rate', 48000)
        name, center_hz = self._resolve_band(band, rate)
        old_name, old_hz, rx_idx = self._band_meta[0]
        if center_hz == old_hz:
            return reply(True, "already on %s" % name)
        try:
            await asyncio.to_thread(self.receiver.retune, center_hz)
        except Exception as e:
            log.error("Live change to %s failed: %s", name, e)
            return reply(False, str(e))
        with self._iq_lock:
            buf = self._band_bufs[rx_idx]
            buf['raw'], buf['iq'], buf['i'], buf['q'] = [], np.empty((0, 2)), [], []
            buf['min_i'], buf['min_q'], buf['min_n'], buf['min_next'] = [], [], 0, 0.0
        mgr = self.managers[0]
        if isinstance(getattr(self, '_monitor', None), _Itila3TapHub):
            self._monitor.close()   # its tap holds the scanner's handle: closed before the scanner goes
        mgr.kill_all()   # the scanner goes; the next one is made for the new centre
        mgr._wpm_cache.clear()
        mgr._pileup_history.clear()
        mgr.update_signals([], center_hz / 1000)
        self._band_meta[0] = (name, center_hz, rx_idx)
        self.cfg['bands'] = [name]
        self.spot_count = 0   # the status page counts the new band from zero, as a restart would
        self.ft8_spot_count = 0
        self._set_telnet_bands()
        if _gui_feed is not None and mgr._spectrum_tap is not None:
            import feed_server
            mgr._spectrum_tap = feed_server.SpectrumTap(_gui_feed, rate, center_hz)
            _gui_feed.set_bands([{'name': name, 'center_khz': center_hz / 1000.0, 'span_khz': rate / 1000.0}])
        _log_rbn_span(time.time(), [self._corrected_freq_khz(center_hz / 1000.0)], rate)
        if _link is not None:
            _link.status(receivers=self._link_receivers(), spots=0)
        log.info("Live change: %s (%.3f kHz) -> %s (%.3f kHz)", old_name, old_hz / 1000.0, name, center_hz / 1000.0)
        if self._wav_record:  # the recording goes on at the new centre
            self._write_rec_info(self._wav_base, center_hz, rate,
                                 retune={'utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                                         'band': name, 'center_hz': int(center_hz)})
        return reply(True, "retuned to %s" % name)

    def _link_receivers(self):
        """Each band's receiver as the server's link reports it, with its live bin count."""
        return [{'band': n, 'centre_khz': round(self._corrected_freq_khz(c / 1000.0), 3), 'rx': r,
                 'bins': self._bins_of(k)}
                for k, (n, c, r) in enumerate(self._band_meta)]

    def _bins_of(self, k):
        try:
            sc = self.managers[k]._itila_scanner._sc
            return int(sc._lib.itila_sc_bin_count(sc._h)) if sc and sc._h else None
        except (AttributeError, IndexError, TypeError):
            return None

    async def _live_rx(self, rx, reply):
        """Our pan's antenna, loops or RF gain, changed on the radio in place."""
        if not hasattr(self.receiver, 'set_rx') or not isinstance(rx, dict):
            return reply(False, "not supported: only a Flex copy changes its receive path live")
        try:
            text = await asyncio.to_thread(self.receiver.set_rx, rx)
        except (ValueError, RuntimeError, OSError) as e:
            log.info("Live change %s refused: %s", rx, e)
            return reply(False, str(e).replace("[Flex] ", ""))
        log.info("Live change: %s", text)
        return reply(True, text)

    def _diag_iq_snapshot(self, signum, frame):
        """SIGUSR1 handler — non-destructive snapshot of FT8 capture buffer
        for every band → /tmp/diag_<band-khz>_<HHMMSS>.wav (24-bit stereo
        IQ at 192 kHz). Replay with:
          sparkgap.py --file <wav> --center-khz <khz> --start-min 0 --end-min 1
        FT8 buffer stores int24 values cast to float (range ±8388608) —
        we write them straight back as 24-bit PCM so the file reader gets
        the full Pitaya range. read_24bit_iq_chunk reads exactly this."""
        try:
            import ctypes as _ct
            from datetime import datetime as _dt
            ts = _dt.now().strftime('%H%M%S')
            n_max = 192000 * 65  # FT8_BUF_CAP
            i_buf = (_ct.c_float * n_max)()
            q_buf = (_ct.c_float * n_max)()
            t_first = _ct.c_double(0)
            for name, center_hz, rx_idx in self._band_meta:
                n = self.receiver.lib.hpsdr_iq_snapshot_read(
                    self.receiver._h, rx_idx, i_buf, q_buf, n_max, _ct.byref(t_first))
                if n < 192000:
                    log.warning("SIGUSR1 rx%d (%s): only %d samples — skipping",
                                rx_idx, name, n)
                    continue
                khz = int(center_hz / 1000)
                path = f"/tmp/diag_{khz}_{ts}.wav"
                i_arr = np.frombuffer(i_buf, dtype=np.float32, count=n)
                q_arr = np.frombuffer(q_buf, dtype=np.float32, count=n)
                # Clip to int24 range, convert to int32 then pack as 3-byte LE
                i32 = np.clip(i_arr, -8388608, 8388607).astype(np.int32)
                q32 = np.clip(q_arr, -8388608, 8388607).astype(np.int32)
                interleaved = np.empty(n * 2, dtype=np.int32)
                interleaved[0::2] = i32
                interleaved[1::2] = q32
                # Take low 3 bytes of each int32 (little-endian)
                raw_bytes = interleaved.view(np.uint8).reshape(-1, 4)[:, :3].tobytes()
                # Write 24-bit PCM WAV manually (Python wave module won't)
                rate = 192000
                channels = 2
                byte_rate = rate * channels * 3
                block_align = channels * 3
                data_size = len(raw_bytes)
                fmt_chunk = struct.pack('<HHIIHH', 1, channels, rate,
                                        byte_rate, block_align, 24)
                with open(path, 'wb') as f:
                    f.write(b'RIFF')
                    f.write(struct.pack('<I', 36 + data_size))
                    f.write(b'WAVE')
                    f.write(b'fmt ')
                    f.write(struct.pack('<I', len(fmt_chunk)))
                    f.write(fmt_chunk)
                    f.write(b'data')
                    f.write(struct.pack('<I', data_size))
                    f.write(raw_bytes)
                log.info("SIGUSR1: wrote %s (%d samples, %.1f sec, t_first=%.3f)",
                         path, n, n / 192000.0, t_first.value)
        except Exception as e:
            log.error("SIGUSR1 snapshot failed: %s", e)

    def _gui_health(self, rate):
        """The radio, spot output, decoder lag and recording, for the GUI status page."""
        rx = self.receiver
        radio = (rx.health() if hasattr(rx, 'health') else
                 {'type': self.cfg.get('sdr_type') or 'hpsdr', 'address': self.cfg.get('sdr_ip')})
        rec = None
        if self._wav_record and self._wav_path:
            try:
                rec = {'file': os.path.abspath(self._wav_path), 'bytes': os.path.getsize(self._wav_path)}
            except OSError:
                rec = {'file': os.path.abspath(self._wav_path), 'bytes': None}
        elif self._iq_rec is not None and self._iq_rec.active():   # every band, to record_iq_dir
            rec = {'file': os.path.abspath(self._iq_rec.dir), 'bytes': self._iq_rec.largest_bytes()}
        return {'radio': radio,
                'telnet': {'port': self.cfg.get('telnet_port', 7300),
                           'clients': self.telnet.client_count if self.telnet else 0},
                'iq_trimmed_s': round(self._iq_trimmed / rate, 1) if rate else 0.0,
                'recording': rec,
                'paused': _bins_paused}

    async def stop(self):
        self.running = False
        _save_spot_memory(self.cfg.get('spot_rule_memory'), self.tracker)
        if _link is not None:
            _link.close()
        if self.receiver:
            if getattr(self, '_use_c_receiver', False):
                self.receiver.stop()
                self.receiver.destroy()
            elif hasattr(self.receiver, 'close'):
                self.receiver.close()
            else:
                self.receiver.stop()
        for mgr in self.managers:
            mgr.kill_all()
        if self.telnet:
            await self.telnet.stop()
        if self.telnet_local:
            await self.telnet_local.stop()
        with self._wav_lock:
            self._close_wav()
        if getattr(self, '_iq_rec', None) is not None:
            self._iq_rec.close()
        elapsed = time.time() - self.start_time if self.start_time else 0
        log.info("Stopped: %d spots in %.0fs", self.spot_count, elapsed)
        if _gui_feed:
            _gui_feed.stop()

    def _iq_callback(self, rx_index, iq_samples):
        """Called from HPSDR receiver thread — buffer only, no processing.

        Routes IQ data to the per-band buffer for rx_index.  Unknown rx_index
        values are silently dropped (e.g. extra receivers not in config).
        """
        try:
            buf = self._band_bufs.get(rx_index)
            if buf is None:
                return
            # Minimal GIL work: just stash the raw sample list.
            # Numpy conversion and the peak-scan tail happen in the async loop.
            with self._iq_lock:
                buf['raw'].append(iq_samples)
            if self._wav_record and rx_index == 0:
                iq = np.asarray(iq_samples, dtype=np.float64) * 32767
                pcm = np.clip(np.trunc(iq), -32768, 32767).astype('<i2')
                with self._wav_lock:
                    if self._wav_record:
                        self._wav_write(pcm.tobytes())
        except Exception:
            pass  # Don't let errors kill the receiver thread

    def _open_wav(self, record_wav):
        """Open the single-band recording (record_wav: a file name with {band} and {ts}) on the band now
        received; its path."""
        import wave as _wave, datetime as _dt
        ts = _dt.datetime.utcnow().strftime('%Y%m%d_%H%M%SZ')
        rate = self.cfg.get('sample_rate', 192000)
        center_hz = self._resolve_band(self.cfg.get('bands', [0])[0], self.cfg.get('sample_rate', 48000))[1]
        rec_path = record_wav.format(ts=ts, band=center_hz // 1000)
        from iq_recorder import low_disk, MIN_FREE_BYTES
        free = low_disk(os.path.dirname(os.path.abspath(rec_path)))
        if free is not None:
            raise OSError("%.1f GB free, a recording needs %d GB" % (free / 2**30, MIN_FREE_BYTES // 2**30))
        self._wav_base, self._wav_part, self._wav_bytes = rec_path, 1, 0
        self._wav_record = _wave.open(rec_path, 'wb')
        self._wav_record.setnchannels(2)
        self._wav_record.setsampwidth(2)
        self._wav_record.setframerate(rate)
        self._wav_path = rec_path
        self._write_rec_info(rec_path, center_hz, rate)
        log.info("Recording IQ to %s", rec_path)
        return rec_path

    def _close_wav(self):
        if self._wav_record:
            self._wav_record.close()
            self._wav_record = None
            _wav_drop_cache(self._wav_path)
            log.info("Recording IQ stopped: %s", self._wav_path)

    def _pause_bins(self, on):
        """No new bins on any band while paused; open bins keep decoding."""
        global _bins_paused
        _bins_paused = on
        n = 0
        for mgr in self.managers:
            sc = getattr(getattr(mgr, '_itila_scanner', None), '_sc', None)
            if sc is not None and sc._h:
                if not _pause_scanner(sc, on):
                    log.warning("Pause: %s has no itila_sc_set_pause; new bins not paused", _scanner_lib_path)
                    return
                n += 1
        log.info("New bins %s on %d band(s)", "paused" if on else "resumed", n)

    def _refresh_lists(self, now):
        """The daily list refresh (01:30Z), or a MASTER.SCP whose file changed: fetched on a worker thread, so
        the downloads never hold up the audio, then swapped in here between scans."""
        if self._lists_got is not None:
            got, self._lists_got, self._lists_job = self._lists_got, None, None
            if isinstance(got, Exception):
                log.warning("Lists not refreshed: %s", got)
            else:
                line = _apply_lists(self.tracker, got)
                log.info("%s", line)
                if 'prior' in got and not line.startswith("Lists not"):
                    _set_known_calls(self.cfg, got['prior'])      # built on the worker: no download here
            self._scp_mtime = os.path.getmtime(self._scp_path) if os.path.exists(self._scp_path) else 0
            return
        if self._lists_job is not None or getattr(self, '_file_mode', False):
            return
        day = _lists_refresh_day(now, self._lists_day)
        mtime = os.path.getmtime(self._scp_path) if os.path.exists(self._scp_path) else 0
        if day is None and mtime == self._scp_mtime:
            return
        if day is not None:
            self._lists_day = day
        log.info("Refreshing lists (%s)", "daily" if day is not None else "MASTER.SCP changed")
        names = list(self.tracker.__dict__.get('_known_sets', {}))

        def work():
            try:
                self._lists_got = _fetch_lists(self.cfg, self._add_calls_path, names)
            except Exception as e:          # a bad download keeps the lists in use
                self._lists_got = e
        self._lists_job = threading.Thread(target=work, name='list-refresh', daemon=True)
        self._lists_job.start()

    def _live_record(self, record_wav, reply):
        """{"record": <record_wav file name> | null}: the single-band recording opened or closed in place
        (cdub89/SparkGap#32). The C receiver records every band with record_iq_dir instead, switched by
        its RECORD file at the next minute."""
        if getattr(self, '_use_c_receiver', False):
            return reply(False, "this receiver records every band with record_iq_dir")
        if len(self._band_meta) != 1:
            return reply(False, "not supported with more than one band")
        if record_wav is not None and not (isinstance(record_wav, str) and record_wav):
            return reply(False, "record must be a file name or null")
        with self._wav_lock:
            if record_wav is None:
                if not self._wav_record:
                    return reply(True, "not recording")
                self._close_wav()
                return reply(True, "recording stopped")
            if self._wav_record:
                return reply(True, "already recording to %s" % os.path.basename(self._wav_path))
            try:
                path = self._open_wav(record_wav)
            except (OSError, ValueError, KeyError) as e:
                self._wav_record = None
                return reply(False, "recording not started: %s" % e)
        return reply(True, "recording to %s" % os.path.basename(path))

    def _make_iq_recorder(self):
        """The all-band recorder when record_iq_dir is set; its queue holds at least one minute of every band."""
        if not self.cfg.get('record_iq_dir'):
            return None
        from iq_recorder import BandRecorder, MAX_QUEUE
        return BandRecorder(self.cfg['record_iq_dir'], bits=int(self.cfg.get('record_iq_bits', 24)),
                            rate=int(self.cfg.get('sample_rate', 192000)),     # a 96 kHz receiver's file says 96 kHz (cdub89/SparkGap#75)
                            max_queue=max(MAX_QUEUE, len(self.cfg.get('bands') or ())))

    def _enable_iq_capture(self):
        """The C receiver's minute capture for every band not yet capturing, once a recording is on: its
        buffers (MINUTE_KEEP_S of IQ per band) are taken then, not at start, and kept until the receiver stops
        (cdub89/SparkGap#32)."""
        import ctypes as _ct
        rec = getattr(self, '_iq_rec', None)
        for (bn, ch, ri) in self._band_meta:
            if ri in self._iq_cap or (rec is not None and not rec.wants(int(ch / 1000))):   # RECORD names other bands
                continue
            ck = ch / 1000
            fs = int(self.cfg.get('sample_rate', 192000))
            self.receiver.lib.hpsdr_enable_ft8(self.receiver._h, ri, _ct.c_double((ft8_dial_khz(ck, fs) or ck) * 1000.0),
                                               _ct.c_double(float(ch)))
            self._iq_cap.add(ri)
            log.info("IQ-capture accumulator enabled rx%d for the recording: %s", ri, bn)

    def _disable_iq_capture(self):
        """Recording off: the C receiver's minute capture stops and its buffers are freed on every band
        that captured only for the recording; FT8/RTTY bands keep theirs (cdub89/SparkGap#32)."""
        if not hasattr(self.receiver.lib, 'hpsdr_disable_ft8'):
            return
        for (bn, ch, ri) in self._band_meta:
            if ri not in self._iq_cap or (_minute_modes(self.cfg) and ft8_dial_khz(ch / 1000)):
                continue
            self.receiver.lib.hpsdr_disable_ft8(self.receiver._h, ri)
            self._iq_cap.discard(ri)
            log.info("IQ-capture accumulator freed rx%d, recording off: %s", ri, bn)

    def _poll_iq_record(self, sec):
        """Once a second on the C receiver: a RECORD file that appears starts the capture now, not at the
        minute; in the last 5 s of a minute the swap starts it, so a first file never opens with a sliver."""
        now = int(time.time())
        if now == getattr(self, '_iq_rec_polled', None) or not 5 <= sec < 55:
            return
        self._iq_rec_polled = now
        if self._iq_rec.active():
            self._enable_iq_capture()

    def _write_rec_info(self, rec_path, center_hz, rate, retune=None):
        """<recording>.json beside the WAV: centre, rate, build and the config it ran with, so a
        replay can run as the live copy did.  A live band change is added to it (retunes)."""
        path = os.path.splitext(rec_path)[0] + '.json'
        try:
            if retune:
                with open(path) as f:
                    info = json.load(f)
                info.setdefault('retunes', []).append(retune)
            else:
                code = os.path.dirname(os.path.abspath(__file__))
                try:
                    build = subprocess.run(['git', '-C', code, 'rev-parse', '--short', 'HEAD'], capture_output=True,
                                           text=True, timeout=5).stdout.strip() or None
                except (OSError, subprocess.SubprocessError):
                    build = None
                info = {'start_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                        'center_hz': int(center_hz), 'sample_rate': int(rate),
                        'band': (self.cfg.get('bands') or [None])[0],
                        'receiver': os.path.basename(_config_path or '').split('.')[0] or None,
                        'build': build, 'config': self.cfg}
            with open(path + '.new', 'w') as f:
                json.dump(info, f, indent=2, default=str)
            os.replace(path + '.new', path)
        except (OSError, ValueError) as e:
            log.warning("Recording info %s not written: %s", path, e)

    def _wav_write(self, data):
        if self._wav_bytes + len(data) > RECORD_WAV_MAX_BYTES:
            import wave as _wave
            old = self._wav_record
            nch, width, rate = old.getnchannels(), old.getsampwidth(), old.getframerate()
            old.close()
            _wav_drop_cache(self._wav_path)
            self._wav_part += 1
            path = f"{os.path.splitext(self._wav_base)[0]}_p{self._wav_part}.wav"
            self._wav_record = _wave.open(path, 'wb')
            self._wav_record.setnchannels(nch)
            self._wav_record.setsampwidth(width)
            self._wav_record.setframerate(rate)
            self._wav_bytes = 0
            self._wav_path = path
            log.info("Recording IQ: continuing in %s", path)
        self._wav_record.writeframes(data)
        before, self._wav_bytes = self._wav_bytes, self._wav_bytes + len(data)
        if before // RECORD_WAV_DROP_BYTES != self._wav_bytes // RECORD_WAV_DROP_BYTES:
            _wav_drop_cache(self._wav_path)
            from iq_recorder import low_disk, MIN_FREE_BYTES
            free = low_disk(os.path.dirname(os.path.abspath(self._wav_path)))
            if free is not None:
                self._close_wav()
                log.error("Recording IQ stopped: %.1f GB free (stops under %d GB)", free / 2**30, MIN_FREE_BYTES // 2**30)

    def _py_minute_add(self, buf, i_cat, q_cat, rate):
        """The Python receive path's minute of IQ per band, for FT8 and RTTY: what the C receiver keeps in
        its swap buffer. At most MINUTE_KEEP_S; min_t0 is the wall time of the first sample kept: where the last
        minute ended (the samples are contiguous, so their count is the clock), unless the arrival time
        says otherwise by a second or more (a stream that stopped)."""
        if not buf['min_n']:
            est, nxt = time.time() - len(i_cat) / rate, buf.get('min_next', 0.0)
            buf['min_t0'] = nxt if nxt and abs(est - nxt) < 1.0 else est
        buf['min_i'].append(i_cat.astype(np.float32))
        buf['min_q'].append(q_cat.astype(np.float32))
        buf['min_n'] += len(i_cat)
        while len(buf['min_i']) > 1 and buf['min_n'] - len(buf['min_i'][0]) >= MINUTE_KEEP_S * rate:
            d = len(buf['min_i'].pop(0))
            buf['min_q'].pop(0)
            buf['min_n'] -= d
            buf['min_t0'] += d / rate

    def _py_minute_tick(self):
        """At each minute boundary, every band's minute to the IQ recorder (record_iq_dir, all of it: the
        recording stays contiguous) and its last 60 s to the FT8/RTTY cycle, as the C receiver's swap
        does: for an RTP (radiod) or Flex receiver. The minute is taken even while the last cycle still
        runs (only that cycle is skipped), so the recording has no gap."""
        # each new minute, whenever the loop gets here: a pass that took over 5 s (the decoders busy, a CWT
        # 2026-12-30) used to miss the :55 to :05 window, and FT8, FT4, RTTY and WSPR never ran again
        minute = int(time.time() // 60)
        prev, self._ft8_prev_min = getattr(self, '_ft8_prev_min', None), minute
        if prev is None or minute == prev:
            return
        if minute - prev > 1:
            log.info("FT8/RTTY: the minute tick came %d minutes late (the loop was busy)", minute - prev - 1)
        busy = getattr(self, '_ft8_running', False)
        digital = _minute_modes(self.cfg)
        fs, jobs = int(self.cfg.get('sample_rate', 48000)), []
        n60 = fs * 60
        boundary = minute * 60.0               # the minute that just began: samples after it are the next one's
        for (bn, ch, ri), mgr in zip(self._band_meta, self.managers):
            buf = self._band_bufs.get(ri)
            if buf is None:
                continue
            chunks_i, chunks_q, n, t_first = buf['min_i'], buf['min_q'], buf['min_n'], buf['min_t0']
            buf['min_i'], buf['min_q'], buf['min_n'] = [], [], 0
            if not n:
                continue
            ck = ch / 1000
            fi, fq = np.concatenate(chunks_i), np.concatenate(chunks_q)
            late = int(round((t_first + n / fs - boundary) * fs))   # by the buffer's own sample clock
            if 0 < late < n:                  # a late tick: the minute ends on its boundary, the rest is the next one's
                buf['min_i'], buf['min_q'], buf['min_n'] = [fi[-late:]], [fq[-late:]], late
                fi, fq, n = fi[:-late], fq[:-late], n - late
                buf['min_t0'] = t_first + n / fs
            buf['min_next'] = t_first + n / fs
            if self._iq_rec is not None:
                self._iq_rec.submit(int(ck), t_first, fi, fq, n)
            ft8_khz = ft8_dial_khz(ck, fs)
            if busy or not digital or not ft8_khz:
                continue
            if n < n60 - fs:
                log.info("FT8 %s rx%d: short snapshot (%.1f s), skip", bn, ri, n / fs)
                continue
            fi, fq = fi[-n60:], fq[-n60:]
            jobs.append((bn, ri, ck, ft8_khz, fi, fq, len(fi), t_first + (n - len(fi)) / fs))
        if busy and digital:
            log.info("FT8/RTTY: the last minute's cycle is still running, this minute skipped")
        if jobs:
            self._ft8_running = True
            threading.Thread(target=_ft8_decode, args=(jobs, self), daemon=True).start()

    async def run(self):
        use_c = getattr(self, '_use_c_receiver', False)
        if use_c:
            self.receiver.start()
        else:
            rx_thread = threading.Thread(
                target=self.receiver.receive,
                args=(self._iq_callback,),
                daemon=True,
            )
            rx_thread.start()
        log.info("IQ stream started")
        # The Python receive path (RTP, Flex) keeps each band's minute itself for FT8 and RTTY
        py_rate = self.cfg.get('sample_rate', 48000)
        rtty = self.cfg.get('enable_rtty', True) and py_rate == 192000   # its scan is 192 kHz only
        self._py_minute = (not use_c and py_rate in MINUTE_RATES
                           and (_minute_modes({**self.cfg, 'enable_rtty': rtty}) or self._iq_rec is not None))
        if not use_c and py_rate not in MINUTE_RATES and _minute_modes(self.cfg):
            log.info("FT8/WSPR need 96 or 192 kHz IQ, RTTY 192; this receiver runs at %s: CW only", py_rate)
        elif not use_c and self.cfg.get('enable_rtty', True) and not rtty:
            log.warning("enable_rtty is on but the RTTY scan needs 192 kHz IQ, this is %d Hz: no RTTY", py_rate)

        scan_interval = self.cfg.get('scan_interval', 5)
        status_interval = self.cfg.get('status_interval', 30)
        rb_sweep_interval = 300  # 5 min — S-floor cache eviction
        last_scan = 0
        last_status = 0
        last_rb_sweep = 0
        last_gui_status = 0

        while self.running:
            now = time.time()
            live_rate = self.cfg.get('sample_rate', 48000)
            if self._controls:   # before the drain: nothing of the old band is fed or collected after
                try:
                    await self._live_change(*self._controls[0])
                finally:
                    self._controls.pop(0)
            if self._pause_ask != _bins_paused:   # one value, never cleared: no ask is lost between threads
                self._pause_bins(self._pause_ask)
            # ----------------------------------------------------------------
            # Per-band: drain IQ and push to decoders
            # ----------------------------------------------------------------
            if use_c and _gui_feed:   # the C worker copies IQ for the waterfall only while a console watches
                watching = _gui_feed.n_clients > 0
                if watching != getattr(self, '_tap_on', False):
                    self._tap_on = self.receiver.tap_enable(watching) and watching
            for (band_name, center_hz, rx_idx), mgr in zip(self._band_meta, self.managers):
                if use_c:
                    # C worker thread handles drain → scanner feed
                    # Just ensure scanners are created and registered
                    if mgr._itila_scanner is None and mgr.use_itila:
                        center_khz = center_hz / 1000
                        mgr.update_signals([], center_khz)
                    scanner = mgr._itila_scanner
                    if scanner and scanner._sc and not getattr(self, '_worker_started', False):
                        import ctypes as _ct
                        feed_ptr = _ct.cast(scanner._sc._lib.itila_sc_feed_iq, _ct.c_void_p)
                        self.receiver.lib.hpsdr_set_scanner(
                            self.receiver._h, rx_idx, scanner._sc._h,
                            feed_ptr, _ct.c_double(8388608.0))
                    if getattr(self, '_tap_on', False) and mgr._spectrum_tap is not None:
                        while True:
                            i_t, q_t = self.receiver.tap_read(rx_idx)
                            if len(i_t):
                                mgr._spectrum_tap.feed_iq(i_t, q_t)
                            if len(i_t) < 65536:
                                break
            # Start worker thread once all scanners are registered
                else:
                    # Python receiver path: drain from callback buffers
                    with self._iq_lock:
                        buf = self._band_bufs[rx_idx]
                        raw_chunks = buf['raw']
                        buf['raw'] = []
                    if raw_chunks:
                        chunk_size = len(raw_chunks[0])
                        max_chunks = max(1, live_rate * 10 // chunk_size)  # feed the backlog; trim only past 10 s
                        if len(raw_chunks) > max_chunks:
                            self._iq_trimmed += sum(len(c) for c in raw_chunks[:-max_chunks])
                            raw_chunks = raw_chunks[-max_chunks:]
                        iq_new = np.concatenate([np.asarray(c, dtype=np.float64).reshape(-1, 2) for c in raw_chunks])
                        buf['iq'] = np.concatenate([buf['iq'], iq_new])[-PEAK_SCAN_SAMPLES:]
                        i_cat = iq_new[:, 0] * 8388608.0
                        q_cat = iq_new[:, 1] * 8388608.0
                        mgr.feed_all_iq(i_cat, q_cat)
                        if self._py_minute:
                            self._py_minute_add(buf, i_cat, q_cat, live_rate)
            if use_c and not getattr(self, '_worker_started', False):
                scanners_ready = sum(1 for mgr in self.managers
                                     if mgr._itila_scanner and mgr._itila_scanner._sc)
                if scanners_ready == len(self.managers):
                    import ctypes as _ct
                    # Per-RX decode setup.  Each scanner registers its native
                    # decode entry point and envelope-sample window.  For PFB
                    # scanners the lib shim transparently routes the
                    # itila_sc_decode_ready name to pfb_sc_decode_ready —
                    # both produce the byte-identical ScDecodeResult struct,
                    # so the C worker writes them into the same result buffer
                    # and Python's poll loop routes them the same way.
                    have_per_rx = hasattr(self.receiver.lib, 'hpsdr_set_rx_decode')
                    for (bn, ch, ri), mgr in zip(self._band_meta, self.managers):
                        scanner = mgr._itila_scanner
                        if not (scanner and scanner._sc):
                            continue
                        decode_ptr = _ct.cast(
                            scanner._sc._lib.itila_sc_decode_ready,
                            _ct.c_void_p)
                        window_samples = scanner._window_samples
                        if have_per_rx:
                            self.receiver.lib.hpsdr_set_rx_decode(
                                self.receiver._h, ri,
                                decode_ptr, _ct.c_int(window_samples))
                        else:
                            # Old hpsdr_fast — single decode setter.
                            # Safe only when all bands use the same backend.
                            self.receiver.lib.hpsdr_set_decode(
                                self.receiver._h, decode_ptr,
                                _ct.c_int(window_samples))
                    self._pfb_managers = []  # no Python decode poll needed
                    # Enable per-band IQ capture buffer for FT8/RTTY minute-
                    # aligned decode.  The C-side accumulator is shared by
                    # both modes (RTTY scan piggybacks on the FT8 snapshot
                    # for free), so allocate it if EITHER is enabled.
                    enable_ft8  = bool(self.cfg.get('enable_ft8',  True))
                    enable_rtty = bool(self.cfg.get('enable_rtty', True))
                    fs = int(self.cfg.get('sample_rate', 192000))
                    if enable_rtty and fs != 192000:
                        log.warning("enable_rtty is on but the RTTY scan needs 192 kHz IQ, this is %d Hz: no RTTY", fs)
                    jt9 = _jt9_decoder(self.cfg)
                    if jt9 and not shutil.which(jt9[0]):
                        log.warning("ftx_decoder is jt9 but %s is not found (install WSJT-X, or set jt9_path); "
                                    "FT8/FT4 decode will fail", jt9[0])
                    elif jt9:
                        log.info("FT8/FT4 decoder: %s depth %d (ftx_decoder jt9)", jt9[0], jt9[1])
                    elif enable_ft8 and not os.path.exists(_ft8_decoder(self.cfg)):
                        log.warning("enable_ft8 is on but %s is missing (make ft8, or set ft8_decoder); "
                                    "FT8 decode will fail", _ft8_decoder(self.cfg))
                    if enable_ft8 and self.cfg.get('ft8_windows', 'aligned') == 'aligned':
                        # The DT watch only sees a clock 1-2.4 s late: one further off, or early, gives
                        # no decodes at all (cdub89, #81). Say so at the start if NTP isn't keeping it.
                        from feed_server import clock_synced
                        if clock_synced() is False:
                            log.warning("FT8 windows are aligned to this PC's clock, and timedatectl says "
                                        "it isn't NTP-synchronised: FT8 needs it within about a second "
                                        "(enable NTP, or set ft8_windows: sliding)")
                    if _minute_modes(self.cfg) or self._iq_rec is not None:
                        for (bn, ch, ri), mgr in zip(self._band_meta, self.managers):
                            ck = ch / 1000
                            ft8_khz = ft8_dial_khz(ck, fs)
                            if not _minute_modes(self.cfg):
                                ft8_khz = None    # FT8/RTTY off: only a recording captures
                            if self._iq_rec is not None and self._iq_rec.wants(int(ck)):
                                ft8_khz = ft8_khz or ck   # recording at start: capture every band RECORD names
                            if ft8_khz:
                                self._iq_cap.add(ri)
                                self.receiver.lib.hpsdr_enable_ft8(
                                    self.receiver._h, ri,
                                    _ct.c_double(ft8_khz * 1000.0),
                                    _ct.c_double(float(ch)))
                                log.info("IQ-capture accumulator enabled rx%d: %.0f kHz "
                                         "(ft8=%s rtty=%s)", ri, ft8_khz,
                                         enable_ft8, enable_rtty)
                    else:
                        log.info("FT8 + RTTY both disabled by config "
                                 "(enable_ft8=false enable_rtty=false)")
                    self.receiver.lib.hpsdr_start_worker(self.receiver._h)
                    self._worker_started = True
                    log.info("C worker thread started (%d bands, CW+FT8)",
                             scanners_ready)
            if getattr(self, '_monitor', None) is not None:
                _monitor_step(self._monitor, self.managers, time.time())
            # PFB scanners' C worker only feeds; decode runs in Python.
            # Drain ready windows and route through the scanner's normal
            # _process_ready (Python decode + spotting path).
            if use_c and getattr(self, '_worker_started', False):
                for mgr in getattr(self, '_pfb_managers', []):
                    sc = mgr._itila_scanner
                    if sc:
                        sc._process_ready(parallel=False)   # C worker feeds concurrently

            # Process decode results — poll from C worker's result buffer.
            # ScDecodeResult is RESULT_SIZE bytes; must match RESULT_SIZE in hpsdr_fast.c and
            # ScDecodeResult in itila_scanner.c and itila2_scanner.c.
            if use_c and getattr(self, '_worker_started', False):
                import ctypes as _ct
                result_size = RESULT_SIZE
                max_poll = 256    # the whole result ring (RESULT_MAX): a window's two paths are never split across polls
                if not hasattr(self, '_poll_buf'):
                    self._poll_buf = _ct.create_string_buffer(result_size * max_poll)
                poll_buf = self._poll_buf
                n = self.receiver.lib.hpsdr_poll_results(
                    self.receiver._h, poll_buf, _ct.c_int(max_poll))
                now = time.time()
                self._poll_batch = next(_window_seq)
                _route_c_results(poll_buf, n, [m._itila_scanner for m in self.managers],
                                 self.tracker.valid_calls, self._poll_batch, now)
                _chorus_sweep([m._itila_scanner for m in self.managers], now)

            # ----------------------------------------------------------------
            # Periodic signal scan — one FFT per band
            # ----------------------------------------------------------------
            if now - last_scan >= scan_interval:
                last_scan = now
                self.tracker.reset_cycle()

                self._read_ppm_file()      # ppm_offset_file: a calibration job's new offset

                # Hot-reload add_calls.txt if file changed since last scan
                if os.path.exists(self._add_calls_path):
                    mtime = os.path.getmtime(self._add_calls_path)
                    if mtime != self._add_calls_mtime:
                        self._add_calls_mtime = mtime
                        new_add = set()
                        with open(self._add_calls_path) as f:
                            for line in f:
                                line = line.strip().upper()
                                if line and not line.startswith('#'):
                                    new_add.add(line)
                        added = new_add - self.tracker.add_calls
                        removed = self.tracker.add_calls - new_add
                        self.tracker.add_calls = new_add
                        self.tracker.valid_calls |= new_add
                        for call in added:
                            self.tracker._scp_by_len[len(call)].append(call)
                        if added or removed:
                            log.info("add_calls reloaded: +%d -%d calls", len(added), len(removed))

                self._refresh_lists(now)

                # In C receiver mode, scanner has its own FFT scan — skip Python FFT
                if not use_c:
                    fft_size = PEAK_SCAN_SAMPLES
                    min_snr = self.cfg.get('signal_min_snr', 12)
                    cw_min  = self.cfg.get('cw_min_khz', 0)
                    cw_max  = self.cfg.get('cw_max_khz', 99999)

                    for (band_name, center_hz, rx_idx), mgr in zip(self._band_meta, self.managers):
                        center_khz = center_hz / 1000
                        with self._iq_lock:
                            iq_tail = self._band_bufs[rx_idx]['iq']
                            raw = iq_tail if len(iq_tail) >= fft_size else None

                        if raw is None:
                            continue

                        iq_arr = raw[:, 0] + 1j * raw[:, 1]
                        window  = np.blackman(fft_size)
                        psd     = np.abs(np.fft.fft(iq_arr * window)) ** 2
                        psd_db  = 10 * np.log10(psd + 1e-20)
                        noise   = np.median(psd_db)

                        signals = []
                        N = fft_size
                        for i in range(1, N - 1):
                            if psd_db[i] > noise + min_snr and \
                               psd_db[i] > psd_db[i - 1] and psd_db[i] > psd_db[i + 1]:
                                delta = 0.5 * (psd_db[i-1] - psd_db[i+1]) / \
                                        (psd_db[i-1] - 2*psd_db[i] + psd_db[i+1])
                                exact = i + delta
                                if exact >= N / 2:
                                    exact -= N
                                f = exact * live_rate / N
                                signals.append((f, psd_db[i] - noise))

                        clustered = []
                        for freq, snr in sorted(signals):
                            if not clustered or abs(freq - clustered[-1][0]) > 100:
                                clustered.append((freq, snr))
                            elif snr > clustered[-1][1]:
                                clustered[-1] = (freq, snr)

                        log.info("[%s] noise=%.1f dB  thresh=%.1f dB  buf=%d samples",
                                 band_name, noise, noise + min_snr, len(iq_tail))
                        top = sorted(signals, key=lambda x: -x[1])[:10]
                        for f, s in top:
                            log.info("  [%s] PEAK %.3f kHz %.1f dB",
                                     band_name, center_khz + f/1000, s)
                        if not top:
                            log.info("  [%s] (no peaks above threshold)", band_name)

                        if cw_min or cw_max < 99999:
                            clustered = [(f, s) for f, s in clustered
                                         if cw_min <= center_khz + f/1000 <= cw_max]
                        mgr.update_signals(clustered, center_khz)

            # ----------------------------------------------------------------
            # Collect decoder output from every band — spots to shared telnet
            # ----------------------------------------------------------------
            max_spot_wpm = self.cfg.get('max_spot_wpm', 0)  # 0 = unlimited
            for (_band_name, _center_hz, _rx_idx), mgr in [*zip(self._band_meta, self.managers),
                                                           ((None, None, None), None)]:
                results = mgr.collect_all() if mgr is not None else [_PASS_END]
                for result in results:
                    # Dispatch on result type: ITILA scanner emits SpotIntent
                    # records (no text re-parsing needed); uhsdr/bmorse/hamfist
                    # emit legacy 7-tuples (streamed character text).  Both
                    # branches end up with a `spots` list handled uniformly.
                    if result is _PASS_END:
                        spots = self.tracker.flush_pass()
                        for h in self.tracker.flush_heard():
                            self.broadcast(h['stream'], freq_khz=self._corrected_freq_khz(h['freq_khz']),
                                           dx_call=h['call'], snr=h['snr'], wpm=h['wpm'], comment='DE')
                    elif isinstance(result, SpotIntent):
                        if max_spot_wpm and result.wpm > max_spot_wpm:
                            log.debug("WPM cap: %.1f kHz %d WPM > %d, skipped",
                                      result.freq_khz, result.wpm, max_spot_wpm)
                            continue
                        spots = self.tracker.process_intent(result)
                    else:
                        rf_khz, snr, text, ctx, dec_id, dec_type, wpm = result
                        log.debug("DECODED %.1f kHz: %r", rf_khz, text[:120])
                        alnum = re.sub(r'[^A-Z0-9]', '', (ctx or text).upper())
                        if len(alnum) < 4:
                            continue
                        if max_spot_wpm and wpm > max_spot_wpm:
                            log.debug("WPM cap: %.1f kHz %d WPM > %d, skipped",
                                      rf_khz, wpm, max_spot_wpm)
                            continue
                        spots = self.tracker.process(rf_khz, snr, text, ctx, dec_id,
                                                     dec_type=dec_type, wpm=wpm)
                    for spot in spots:
                        stream = spot.get('stream', 'all')
                        self.broadcast(
                            stream,
                            freq_khz=self._corrected_freq_khz(spot['freq_khz']),
                            dx_call=spot['call'],
                            snr=spot['snr'],
                            wpm=spot.get('wpm', 0),
                        )
                        method   = spot.get('method', 'exact')
                        spot_wpm = spot.get('wpm', 0)
                        if _gui_feed and self._feed_takes(stream):
                            _gui_feed.publish_spot(spot['freq_khz'], spot['call'], spot['snr'], spot_wpm, spot.get('why'))
                        if stream == 'local':
                            # Not "*** SPOT:": log scorers count those as the RBN stream.
                            log.info("*** LOCAL SPOT: %10.2f  %-12s  %d dB  %d WPM ***",
                                     spot['freq_khz'], spot['call'], spot['snr'], spot_wpm)
                            continue
                        self.spot_count += 1
                        log.info("*** SPOT: %10.2f  %-12s  %d dB  %d WPM  [%s] ***",
                                 spot['freq_khz'], spot['call'], spot['snr'],
                                 spot_wpm, method)
                        if _ledger is not None:
                            _ledger_note(spot['call'], spot['freq_khz'], _ledger.now)   # the decoders' clock
                        _log_rbn_row(_rbn_spotter(self.cfg), self._corrected_freq_khz(spot['freq_khz']),
                                     spot['call'], spot['snr'], spot_wpm, time.time(),
                                     beacons=_listed_beacons(self.cfg))
                        if self._spot_log:
                            import datetime
                            ts = datetime.datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
                            self._spot_log.write(
                                f"{ts} UTC | {spot['call']} | {spot['freq_khz']:.2f} | "
                                f"{spot['snr']:.0f} | {spot_wpm} WPM\n"
                            )

            # ----------------------------------------------------------------
            # Status — aggregate across all bands
            # ----------------------------------------------------------------
            if (_gui_feed or _link) and now - last_gui_status >= 2:
                last_gui_status = now
                proc = {}
                if _gui_feed:
                    ft8 = {'ft8_spots': self.ft8_spot_count} if self.cfg.get('enable_ft8', True) or self.cfg.get('enable_ft4', False) else {}
                    proc = _publish_gui_status(self.managers, self.spot_count,
                                               now - self.start_time, {**self._gui_health(live_rate), **ft8})
                if _link:
                    _link.status(spots=self.spot_count, cpu=proc.get('cpu'),
                                 rss_mb=proc.get('rss_mb'), receivers=self._link_receivers())
            if now - last_status >= status_interval:
                last_status = now
                _save_spot_memory(self.cfg.get('spot_rule_memory'), self.tracker)
                elapsed = now - self.start_time
                total_decoders = sum(mgr.count for mgr in self.managers)
                total_chars    = sum(
                    g.total_chars
                    for mgr in self.managers
                    for g in mgr.instances.values()
                )
                log.info("Status: %d spots, %d decoders (%d bands), %d clients, "
                         "%d chars, %.0fs",
                         self.spot_count, total_decoders, len(self.managers),
                         self.telnet.client_count, total_chars, elapsed)
                # "decoders" above counts the per-signal decoder instances; the
                # ITILA path decodes scanner bins instead, so report those too.
                itila_bins = 0
                seconds = 0        # itila3: second decoders on one station closed since the start
                junk = 0           # itila3: decoders closed for junk copy since the start
                away = 0           # itila3: spots turned away before a decoder opened
                states = [0] * 6   # itila3: asleep, key, weak, word, grace, holding DP tables
                for mgr in self.managers:
                    w = getattr(mgr, '_itila_scanner', None)
                    sc = getattr(w, '_sc', None) if w else None
                    if sc and sc._h:
                        itila_bins += sc._lib.itila_sc_bin_count(sc._h)
                        if hasattr(sc._lib, 'itila3_sc_states'):
                            got = (_ct.c_int * 6)()
                            sc._lib.itila3_sc_states(sc._h, got)
                            states = [a + b for a, b in zip(states, got)]
                        if hasattr(sc._lib, 'itila3_sc_dup_closed'):
                            seconds += sc._lib.itila3_sc_dup_closed(sc._h)
                        if hasattr(sc._lib, 'itila3_sc_junk_closed'):
                            junk += sc._lib.itila3_sc_junk_closed(sc._h)
                        if hasattr(sc._lib, 'itila3_sc_turned_away'):
                            away += sc._lib.itila3_sc_turned_away(sc._h)
                if itila_bins:
                    rss_mb = 0
                    try:
                        with open('/proc/self/statm') as fh:
                            rss_mb = int(fh.read().split()[1]) * os.sysconf('SC_PAGE_SIZE') // 1048576
                    except (OSError, ValueError):
                        pass
                    log.info("ITILA bins: %d active, memory %d MB%s", itila_bins, rss_mb,
                             ", asleep %d, key %d, weak %d, word %d, grace %d, dp %d, seconds closed %d, junk closed %d, turned away %d" % (*states, seconds, junk, away) if any(states) else "")
                if not use_c and self.receiver:
                    log.info("IQ trimmed before scanner: %.1fs total", self._iq_trimmed / live_rate)
                # Ring + env-cap drop telemetry (added 2026-04-26 to verify
                # we're not silently losing samples in the C pipeline).
                if use_c and self.receiver and self.receiver._h:
                    try:
                        rl = self.receiver.lib
                        pkts  = rl.hpsdr_pkt_count(self.receiver._h)
                        rdrop = rl.hpsdr_drop_count(self.receiver._h)
                        env_drops_total = 0
                        bins_total = 0
                        bins_peak = 0
                        per_band = []  # (name, count, [b30,b60,b300,bover])
                        AGE_30S  =   30 * 12000  # 12 kHz sample units
                        AGE_60S  =   60 * 12000
                        AGE_300S =  300 * 12000
                        ages_buf = (_ct.c_int * 512)()
                        for i, mgr in enumerate(self.managers):
                            name = self._band_meta[i][0] if i < len(self._band_meta) else f"b{i}"
                            wrapper = getattr(mgr, '_itila_scanner', None)
                            sc = getattr(wrapper, '_sc', None) if wrapper else None
                            if sc and sc._h:
                                if hasattr(sc._lib, 'itila_sc_env_drops'):
                                    sc._lib.itila_sc_env_drops.restype = _ct.c_ulonglong
                                    sc._lib.itila_sc_env_drops.argtypes = [_ct.c_void_p]
                                    sc._lib.itila_sc_bins_peak.restype = _ct.c_int
                                    sc._lib.itila_sc_bins_peak.argtypes = [_ct.c_void_p]
                                    sc._lib.itila_sc_bin_count.restype = _ct.c_int
                                    sc._lib.itila_sc_bin_count.argtypes = [_ct.c_void_p]
                                    env_drops_total += sc._lib.itila_sc_env_drops(sc._h)
                                    bins_peak = max(bins_peak, sc._lib.itila_sc_bins_peak(sc._h))
                                    n_band = sc._lib.itila_sc_bin_count(sc._h)
                                    bins_total += n_band
                                    # Per-band age histogram if list_bin_ages
                                    # is available (added 2026-05-25).  Older
                                    # libitila_scanner.so won't have it.
                                    age_buckets = None
                                    if hasattr(sc._lib, 'itila_sc_list_bin_ages'):
                                        n_ages = sc._lib.itila_sc_list_bin_ages(
                                            sc._h, ages_buf, 512)
                                        b30 = b60 = b300 = bover = 0
                                        for j in range(n_ages):
                                            a = ages_buf[j]
                                            if   a < AGE_30S:  b30  += 1
                                            elif a < AGE_60S:  b60  += 1
                                            elif a < AGE_300S: b300 += 1
                                            else:              bover += 1
                                        age_buckets = (b30, b60, b300, bover)
                                    per_band.append((name, n_band, age_buckets))
                        # drop_count counts samples (per receiver) that found
                        # the ring full; pkt_count counts UDP packets. Each
                        # packet holds two 504-byte frames of (6*n_rx + 2)-byte
                        # sample groups, so convert packets to samples before
                        # taking a percentage (8 rx: 20 samples/rx/packet).
                        n_rx = max(1, int(getattr(self.receiver, 'n_receivers', 1)))
                        samples = pkts * 2 * (504 // (6 * n_rx + 2)) * n_rx
                        log.info("Health: ring_drops=%d/%d samples (%.4f%%) env_drops=%d bins=%d peak=%d",
                                 rdrop, samples, 100.0 * rdrop / max(samples, 1),
                                 env_drops_total, bins_total, bins_peak)
                        names = {m[2]: m[0] for m in self._band_meta}     # rx index -> band
                        self._result_drops_seen = _log_result_drops(rl, self.receiver._h, n_rx, names,
                                                                    getattr(self, '_result_drops_seen', {}))
                        if hasattr(self.receiver, 'restarts'):
                            self.receiver.restarts()     # logs a warning when the radio had to be restarted
                        # Per-band breakdown.  Format: name:total|<30s,<60s,<300s,300s+
                        # If list_bin_ages unavailable, just name:total.
                        if per_band and any(b[2] for b in per_band):
                            parts = [
                                f"{n}:{c}|{a[0]},{a[1]},{a[2]},{a[3]}" if a
                                else f"{n}:{c}"
                                for n, c, a in per_band
                            ]
                            log.info("BinAge: %s", " ".join(parts))
                        # Diagnostic: when any band has lots of bins, dump
                        # the actual frequencies.  Stable spurs/birdies show
                        # as repeating freqs across snapshots; CFAR
                        # statistical false alarms show as spread.  Threshold
                        # of 80 bins keeps the log quiet for typical bands.
                        DUMP_FREQS_IF_BINS_OVER = 80
                        freqs_buf = (_ct.c_double * 512)()
                        for i, mgr in enumerate(self.managers):
                            name = self._band_meta[i][0] if i < len(self._band_meta) else f"b{i}"
                            wrapper = getattr(mgr, '_itila_scanner', None)
                            sc = getattr(wrapper, '_sc', None) if wrapper else None
                            if not (sc and sc._h):
                                continue
                            n = sc._lib.itila_sc_bin_count(sc._h)
                            if n < DUMP_FREQS_IF_BINS_OVER:
                                continue
                            n_freqs = sc._lib.itila_sc_list_bins(sc._h, freqs_buf, 512)
                            khz_sorted = sorted(freqs_buf[j] / 1000.0
                                                for j in range(n_freqs))
                            log.info("BinFreqs %s (%d bins): %s",
                                     name, n_freqs,
                                     ",".join(f"{x:.1f}" for x in khz_sorted))
                    except Exception as e:
                        log.warning("Health probe failed: %s", e)

                # RSS heartbeat — 2026-05-13 OOM diagnostic. Reads VmRSS
                # + VmData from /proc/self/status (linux-only).  VmData
                # added 2026-05-25 to discriminate "trim actually
                # released memory" (VmData drops) vs "Linux paged out
                # but heap is still fragmented" (only RSS drops).
                try:
                    rss_kb = None; data_kb = None
                    with open('/proc/self/status') as _sf:
                        for _ln in _sf:
                            if _ln.startswith('VmRSS:'):  rss_kb  = int(_ln.split()[1])
                            elif _ln.startswith('VmData:'): data_kb = int(_ln.split()[1])
                    if rss_kb is None:
                        raise RuntimeError("VmRSS not found")
                    t = getattr(self, 'tracker', None)
                    # Tracker cache sizes for leak observability.
                    # Pre-2026-05-24-sweep, these grew unbounded:
                    # tracking + harm_history were the biggest.
                    if t:
                        sizes = (
                            f" rb={len(t._rb_support)}"
                            f" tr={len(t._tracking)}"
                            f" hh={len(t._harm_history)}"
                            f" bc={len(t._bypass_counts)}"
                            f" bs={len(t._bypass_spotted)}"
                            f" st={len(t._sighting_times)}"
                            f" fst={len(t._freq_sighting_times)}"
                        )
                    else:
                        sizes = ""
                    # Heap arena count — counts [heap] segments in
                    # /proc/self/maps.  After MALLOC_ARENA_MAX=2 was
                    # set in launcher env (2026-05-25), this stayed
                    # bounded; before, fragmentation produced 1800+
                    # mmap regions.  Note: a single logical heap can
                    # be split into many contiguous [heap] VMAs as it
                    # grows — the count tracks fragmentation, not the
                    # arena count itself (which is capped by env var).
                    try:
                        with open('/proc/self/maps') as _mf:
                            n_heap = sum(1 for _l in _mf if '[heap]' in _l)
                    except Exception:
                        n_heap = -1
                    log.info("Mem: rss_kb=%d data_kb=%d heaps=%d%s",
                             rss_kb, data_kb if data_kb else -1, n_heap, sizes)
                    # malloc_trim — return free heap pages to OS.
                    # cluster=50's per-scan malloc/free churn (5 buffers
                    # x 376 scans/sec x 8 bands) fragments glibc arenas;
                    # without explicit trim, freed memory stays
                    # committed.  Observed 2026-05-24: VmData 34.6 GB
                    # vs RSS 13 GB + 1804 mmap regions = ideal
                    # fragmentation signature, leading to OOM at 14 GB
                    # in 4h.  Called per Mem heartbeat (~30s) so trim
                    # cost is amortized.  Combine with MALLOC_ARENA_MAX=2
                    # in launcher env for best fragmentation reduction.
                    try:
                        if not hasattr(self, '_libc'):
                            import ctypes as _ct
                            self._libc = _ct.CDLL('libc.so.6')
                            self._libc.malloc_trim.argtypes = [_ct.c_size_t]
                            self._libc.malloc_trim.restype = _ct.c_int
                        self._libc.malloc_trim(0)
                    except Exception:
                        pass
                except Exception:
                    pass

            # S-floor cache sweep — bound the RBN-tee peer cache to
            # _rb_window_sec. Without this, /proc/self/status VmRSS grows
            # ~1.7 GB/day until OOM (observed 2026-05-13 after 6-day run).
            if now - last_rb_sweep >= rb_sweep_interval:
                last_rb_sweep = now
                try:
                    if self.tracker is not None:
                        n_buckets, n_spotters, remaining = \
                            self.tracker._sweep_rb_support(now)
                        if n_buckets or n_spotters:
                            log.info("S-floor sweep: dropped %d buckets, %d spotters; %d buckets remaining",
                                     n_buckets, n_spotters, remaining)
                except Exception as e:
                    log.warning("S-floor sweep failed: %s", e)

                # Additional cache sweep — _tracking / _harm_history /
                # _bypass_* / _sighting_times. Same leak class as
                # _rb_support; observed 2026-05-24 RSS 5 GB -> 9 GB
                # over 12 h on production from these dicts accumulating.
                #
                # Logs every cycle — including zero-drop cycles ("no drops")
                # — so the on-call has positive confirmation the sweep
                # actually fired, not just "inferred to have fired because
                # S-floor logged and no failure log appeared".  Squelch
                # endorsed this after the 2026-05-24 1h-bake check.
                try:
                    if self.tracker is not None:
                        stats = self.tracker._sweep_all_caches(now)
                        nz = {k: v for k, v in stats.items() if v[0]}
                        if nz:
                            parts = ', '.join(
                                f"{k}={dropped}->{rem}" if rem >= 0
                                else f"{k}_dropped={dropped}"
                                for k, (dropped, rem) in nz.items()
                            )
                            log.info("Tracker cache sweep: %s", parts)
                        else:
                            log.info("Tracker cache sweep: no drops")
                except Exception as e:
                    log.warning("Tracker cache sweep failed: %s", e)

            # FT8 / RTTY decode — both modes consume the same minute-aligned
            # IQ snapshot.  Run if EITHER is enabled.  FT8 + RTTY are gated
            # individually below.
            if use_c and getattr(self, '_worker_started', False) \
                    and (_minute_modes(self.cfg) or self._iq_rec is not None):
                ft8_now = time.time()
                ft8_sec = ft8_now % 60
                ft8_prev_sec = getattr(self, '_ft8_prev_sec', 60)
                if ft8_sec < 5 and ft8_prev_sec >= 55 and \
                        not getattr(self, '_ft8_running', False):
                    self._ft8_running = True
                    import ctypes as _ct, struct
                    ft8_jobs = []
                    fs = int(self.cfg.get('sample_rate', 192000))   # 96 kHz too (cdub89/SparkGap#72)
                    n60 = fs * 60
                    buf_cap = 192000 * 65   # FT8_BUF_CAP in hpsdr_fast.c, in samples whatever the rate
                    pkt_lost = 0
                    if hasattr(self.receiver.lib, 'hpsdr_pkt_lost'):
                        try:
                            pkt_lost = self.receiver.lib.hpsdr_pkt_lost(self.receiver._h)
                        except Exception:
                            pass
                    pkts = self.receiver.lib.hpsdr_pkt_count(self.receiver._h)
                    log.info("FT8 trigger: sec=%.2f pkts=%d lost=%d (%.2f%%)",
                             ft8_sec, pkts, pkt_lost,
                             100.0*pkt_lost/max(pkts+pkt_lost, 1))
                    # Snapshot all bands first (one swap each — fast, atomic).
                    # Each snapshot is the previous minute's data filling the
                    # active buffer between the prior swap and this one.
                    for (bn, ch, ri), mgr in zip(self._band_meta, self.managers):
                        ck = ch / 1000
                        ft8_khz = ft8_dial_khz(ck, fs)
                        if ri not in self._iq_cap:
                            continue
                        fi = np.empty(buf_cap, dtype=np.float32)
                        fq = np.empty(buf_cap, dtype=np.float32)
                        t_first = _ct.c_double(0.0)
                        n = self.receiver.lib.hpsdr_ft8_swap_read(
                            self.receiver._h, ri,
                            fi.ctypes.data_as(_ct.POINTER(_ct.c_float)),
                            fq.ctypes.data_as(_ct.POINTER(_ct.c_float)),
                            buf_cap, _ct.byref(t_first))
                        log.info("FT8 %s rx%d: swap n=%d (%.2f s) t_first=%.3f",
                                 bn, ri, n, n / fs, t_first.value)
                        if self._iq_rec is not None and n > 0:
                            # fi/fq are fresh per swap and only read below,
                            # so the recorder can keep the references.
                            self._iq_rec.submit(int(ck), t_first.value, fi, fq, n)
                        if not ft8_khz:
                            continue
                        # Allow up to 1 sec slack — swap-to-swap timing can
                        # land the snapshot just under 60 sec depending on
                        # where Python triggers within the second.
                        if n < n60 - fs:
                            log.info("FT8 %s rx%d: short snapshot, skip", bn, ri)
                            continue
                        # Take the last min(n, n60) samples — the active buffer
                        # was reset by the prior swap so this is automatically
                        # minute-aligned (within ~50 ms).
                        take = min(n, n60)
                        # views, not copies: fi and fq are fresh each swap and only read from here
                        # (a copy held a second minute per band, 280 MB on six at 96 kHz, cdub89/SparkGap#72)
                        fi_60 = fi[n - take:n]
                        fq_60 = fq[n - take:n]
                        # wall time of fi_60[0]: the swap's first sample plus what was cut
                        t0 = t_first.value + (n - take) / fs if t_first.value > 0 else 0.0
                        ft8_jobs.append((bn, ri, ck, ft8_khz,
                                         fi_60, fq_60, take, t0))
                    if self._iq_rec is not None and self._iq_rec.active():
                        self._enable_iq_capture()   # recording on: capture from now; after the swaps, so its first is a whole minute
                    elif self._iq_rec is not None and self._iq_cap:
                        self._disable_iq_capture()  # recording off: its last files closed above
                    if ft8_jobs:
                        threading.Thread(target=_ft8_decode,
                                         args=(ft8_jobs, self),
                                         daemon=True).start()
                    else:
                        self._ft8_running = False
                self._ft8_prev_sec = ft8_sec
                if self._iq_rec is not None:
                    self._poll_iq_record(ft8_sec)
            elif getattr(self, '_py_minute', False):
                self._py_minute_tick()

            await asyncio.sleep(0.1 if use_c else 0.025)


def load_config(path):
    defaults = {
        'node_call': 'SPARK-2',
        'bands': ['20m'],
        'lna_gain': 20,
        'decoder_bin': './uhsdr_cw',
        'decoder_speeds': [0, 25, 30, 35],
        'max_instances': 150,
        'signal_timeout': 90,
        'signal_min_snr': 12,
        'scan_interval': 5,
        'master_scp': 'COMBINED.SCP',
        'add_calls': 'add_calls.txt',
        'blacklist': 'blacklist.txt',
        'respot_interval': 120,
        'telnet_port': 7300,
        'status_interval': 30,
    }
    if path and os.path.exists(path):
        with open(path) as f:
            defaults.update(json.load(f))
    if defaults.get('cw_decoder') == 'chorus4':   # chorus3 with the frequency ledger beside it (freq_ledger.py)
        defaults['cw_decoder'], defaults['chorus4'] = 'chorus3', True
    # a receiver of a radio file spots under its node: that file's spotter ID (whole) and grid
    radio = defaults.get('radio')
    if radio:
        try:
            with open(os.path.join(os.path.dirname(path) or '.', f"{radio}.radio.json")) as f:
                node = json.load(f)
        except (OSError, ValueError):
            node = {}
        if node.get('callsign') and node.get('grid'):
            defaults.update(callsign=node['callsign'], grid=node['grid'], skimmer_suffix='')
        defaults['rbn_upload'] = node.get('rbn_upload')      # the node's own, whatever the receiver's config says
        if node.get('op_name'):
            defaults['op_name'] = node['op_name']
        if node.get('type') == 'hpsdr' and node.get('address'):  # an HPSDR radio is known by its address
            defaults['sdr_ip'] = node['address']
    from spot_rule2 import gated, with_defaults
    defaults = with_defaults(defaults)    # the Gated Rule's settings (spot_rule2.GATED_DEFAULTS)
    if gated(defaults):
        if path and 'spot_rule_memory' not in defaults:   # <name>.spot_memory.json beside the config
            name = os.path.basename(path).removesuffix('.json').removesuffix('.local')
            defaults['spot_rule_memory'] = os.path.join(os.path.dirname(path), name + '.spot_memory.json')
    return defaults


async def async_main(config):
    skimmer = SparkGap(config)

    def handle_signal():
        log.info("Shutting down...")
        skimmer.running = False

    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, handle_signal)

    if not await skimmer.start():
        return 1
    try:
        await skimmer.run()
    except asyncio.CancelledError:
        pass
    finally:
        await skimmer.stop()
    # a Flex halt stops for good: non-zero so a service manager sees a failure
    return 1 if getattr(getattr(skimmer, 'receiver', None), 'state', None) == 'halted' else 0


def read_24bit_iq_chunk(filename, start_sec, duration_sec, rate=192000):
    """Read a chunk of 24-bit stereo IQ from WAV extensible format.

    Uses numpy vectorized operations for fast 24-bit unpacking.
    """
    channels = 2
    bytes_per_sample = 3
    bytes_per_frame = bytes_per_sample * channels

    with open(filename, 'rb') as f:
        f.read(12)  # RIFF header
        while True:
            chunk_id = f.read(4)
            chunk_size = struct.unpack('<I', f.read(4))[0]
            if chunk_id == b'data':
                data_offset = f.tell()
                break
            f.seek(chunk_size, 1)

        start_frame = int(start_sec * rate)
        n_frames = int(duration_sec * rate)
        f.seek(data_offset + start_frame * bytes_per_frame)
        raw = f.read(n_frames * bytes_per_frame)

    # Fast 24-bit to int32 conversion using numpy
    raw_bytes = np.frombuffer(raw, dtype=np.uint8)
    n_samples = len(raw_bytes) // 3

    # Pad each 3-byte sample to 4 bytes (little-endian: add zero high byte)
    padded = np.zeros(n_samples * 4, dtype=np.uint8)
    padded[0::4] = raw_bytes[0::3]  # low byte
    padded[1::4] = raw_bytes[1::3]  # mid byte
    padded[2::4] = raw_bytes[2::3]  # high byte
    # padded[3::4] stays 0

    samples = padded.view(np.int32).copy()
    # Sign-extend: if bit 23 is set, subtract 2^24
    samples = samples.astype(np.float64)
    sign_mask = samples >= 0x800000
    samples[sign_mask] -= 0x1000000

    i_ch = samples[0::2]
    q_ch = samples[1::2]
    return i_ch, q_ch


_file_audio_t = 0.0  # file mode: audio position (s) that log lines are stamped with


def _wav_start_utc(path):
    """UTC start (epoch s) of a recording from its name: record_wav's (lake3_14038_20261021_183854Z.wav)
    or iq_recorder's (20261014_125900Z_7090kHz_192000_24bit.wav). A _pN part adds the earlier parts.
    None if unknown."""
    m = re.search(r'(\d{8}_\d{6})Z', os.path.basename(path))
    if not m:
        return None
    t = datetime.strptime(m.group(1), '%Y%m%d_%H%M%S').replace(tzinfo=timezone.utc).timestamp()
    part = re.search(r'_p(\d+)\.wav$', path)
    stem = path[:part.start()] if part else path[:-len('.wav')]
    import wave
    for n in range(1, int(part.group(1)) if part else 1):
        try:
            w = wave.open(stem + ('.wav' if n == 1 else '_p%d.wav' % n), 'rb')
        except (OSError, EOFError, wave.Error):
            return None
        t += w.getnframes() / w.getframerate()
        w.close()
    return t


class _FileDigital:
    """File mode --digital: the FT8 and RTTY minute cycle (_ft8_cycle) on the recording, as the live
    receiver runs it on each minute's snapshot, so rtty_excludes_cw keeps the CW bins off RTTY in a
    replay as it does live. Stands in for the SparkGap object the cycle expects; FT8 and RTTY spots
    are logged by the cycle, not broadcast. The cycle runs in line at each minute of audio time."""

    def __init__(self, config, tracker, manager, center_khz, t0, fs=192000):
        self.cfg = {**config, 'sample_rate': fs}    # the recording's rate, which the cycle reads
        self.fs, self.tracker, self.managers = fs, tracker, [manager]
        self.spot_count, self._rtty_excluded, self._ft8_running = 0, 0, False
        self.ft8_spot_count = 0
        self.wspr_sync = True                   # enable_wspr: decode each cycle in line, in audio order
        self.center_khz, self.t0 = center_khz, t0 or 0.0
        self.bn = 'file%d' % os.getpid()        # decode_ft8's temp WAVs are named by band
        self.audio_t = 0.0
        self._i, self._q, self._n, self._minute, self._first = [], [], 0, None, 0.0

    def clock(self):
        return self.t0 + self.audio_t

    def broadcast(self, **spot):
        pass

    def _corrected_freq_khz(self, f):
        return f

    def _exclude_cw(self, band_name, lo_hz, hi_hz, hold_sec):
        sc = getattr(self.managers[0]._itila_scanner, '_sc', None)
        return bool(sc) and sc.exclude(lo_hz, hi_hz, hold_sec)

    def add(self, i_block, q_block, audio_t):
        """One block of IQ starting at audio_t s; at each minute boundary, the last minute's cycle."""
        self.audio_t = audio_t
        minute = int((self.t0 + audio_t) // 60)
        if self._minute is not None and minute != self._minute:
            self._cycle()
        if not self._n:
            self._minute, self._first = minute, self.t0 + audio_t
        self._i.append(np.asarray(i_block, dtype=np.float32))
        self._q.append(np.asarray(q_block, dtype=np.float32))
        self._n += len(i_block)

    def _cycle(self):
        fs, n = self.fs, self._n
        fi, fq = np.concatenate(self._i), np.concatenate(self._q)
        self._i, self._q, self._n = [], [], 0
        ft8_khz = ft8_dial_khz(self.center_khz, fs)
        if n < fs * 59 or not ft8_khz:
            return
        fi, fq = fi[-fs * 60:], fq[-fs * 60:]
        _ft8_cycle([(self.bn, 0, self.center_khz, ft8_khz, fi, fq, len(fi),
                     self._first + (n - len(fi)) / fs)], self)


class _Itila3TapHub:
    """Real-time signal tap for cw_decoder 'itila3' (replaces itila2_monitor.py).
    Taps an already-active itila3 bin within +-50 Hz at zero extra CPU, or pins a single
    sg_itila3 channel on quiet/weak frequencies, streaming committed + live text directly to
    feed_server.publish_monitor()."""

    class _MonState:
        def __init__(self, khz):
            self.khz = khz
            self.words = []

    class _Step:
        def __init__(self, khz, text, live, wpm, pinned=False):
            self.khz = khz
            self.text = text
            self.live = live
            self.wpm = wpm
            self.pinned = pinned
            self.back = 0
            self.words = []

    def __init__(self):
        self._lock = threading.Lock()
        self._req_khz = None
        self._open_khz = None
        self._open_sc = None
        self._last_live = ""
        self._restart = False
        self.mon = None

    def request(self, khz):
        with self._lock:
            self._req_khz = float(khz) if khz is not None and float(khz) > 0 else None
            self._restart = False

    def restart(self, khz):
        """Clear in the browser: the watched bin's decoder starts over at the next step."""
        self.request(khz)
        with self._lock:
            self._restart = self._req_khz is not None

    def heard_window(self, *_args, **_kwargs):
        pass

    def _bind(self, lib):
        import ctypes as _ct
        if getattr(lib, '_it3_tap_bound', False):
            return True
        if not (hasattr(lib, 'itila_sc_tap_open') and hasattr(lib, 'itila_sc_tap_take')
                and hasattr(lib, 'itila_sc_tap_close')):
            return False
        lib.itila_sc_tap_open.restype = _ct.c_int
        lib.itila_sc_tap_open.argtypes = [_ct.c_void_p, _ct.c_double]
        lib.itila_sc_tap_close.restype = None
        lib.itila_sc_tap_close.argtypes = [_ct.c_void_p]
        lib.itila_sc_tap_take.restype = _ct.c_int
        lib.itila_sc_tap_take.argtypes = [_ct.c_void_p, _ct.c_char_p, _ct.c_int,
                                          _ct.c_char_p, _ct.c_int, _ct.POINTER(_ct.c_int)]
        if hasattr(lib, 'itila_sc_tap_is_pinned'):
            lib.itila_sc_tap_is_pinned.restype = _ct.c_int
            lib.itila_sc_tap_is_pinned.argtypes = [_ct.c_void_p]
        if hasattr(lib, 'itila_sc_tap_restart'):
            lib.itila_sc_tap_restart.restype = _ct.c_int
            lib.itila_sc_tap_restart.argtypes = [_ct.c_void_p]
        lib._it3_tap_bound = True
        return True

    def _close_open(self):
        if self._open_sc is not None:
            lib, h = self._open_sc
            try:
                if self._bind(lib):
                    lib.itila_sc_tap_close(h)
            except Exception:
                pass
            self._open_sc = None
            self._open_khz = None
            self._last_live = ""

    def close(self):
        with self._lock:
            self._req_khz = None
            self._close_open()
            self.mon = None

    def step(self, scanners, now):
        import ctypes as _ct
        with self._lock:
            req = self._req_khz
        if req != self._open_khz:
            self._close_open()
            self.mon = None
            if req is not None:
                f_hz = req * 1000.0
                for lib, h, _ev in scanners:
                    if not self._bind(lib):
                        continue
                    if lib.itila_sc_tap_open(h, _ct.c_double(f_hz)):
                        self._open_sc = (lib, h)
                        self._open_khz = req
                        self.mon = self._MonState(req)
                        break
                if self._open_sc is None and scanners:   # on no band's scanner: dropped, not asked again every step
                    with self._lock:
                        if self._req_khz == req:
                            self._req_khz = None
        if self._open_sc is None:
            return None
        lib, h = self._open_sc
        with self._lock:
            restart = self._restart and self._req_khz == self._open_khz
        if restart and hasattr(lib, 'itila_sc_tap_restart'):
            rc = lib.itila_sc_tap_restart(h)
            if rc != 0:   # 0: the bin is decoding now, asked again next step
                with self._lock:
                    self._restart = False
                self._last_live = ""
            if rc > 0:
                log.info("ITILA decoder restarted %.2f kHz (Clear)", self._open_khz)
            elif rc < 0:
                log.info("ITILA decoder not restarted %.2f kHz (Clear): none open there", self._open_khz)
        cbuf = _ct.create_string_buffer(1024)
        lbuf = _ct.create_string_buffer(128)
        wpm_c = _ct.c_int(0)
        rc = lib.itila_sc_tap_take(h, cbuf, 1024, lbuf, 128, _ct.byref(wpm_c))
        if rc < 0:
            self._open_sc = None
            self._open_khz = None
            return None
        text = cbuf.value.decode('ascii', errors='replace').strip()
        live = lbuf.value.decode('ascii', errors='replace').strip()
        wpm = float(wpm_c.value) if wpm_c.value > 0 else None
        pinned = bool(lib.itila_sc_tap_is_pinned(h)) if hasattr(lib, 'itila_sc_tap_is_pinned') else False
        if not text and live == self._last_live:
            return None
        self._last_live = live
        if text and self.mon is not None:
            self.mon.words.extend(text.split())
        return self._Step(self._open_khz, text, live, wpm, pinned=pinned)


def _monitor_hub(config, tracker, forced=False):
    """Live Monitor (cdub89/SparkGap#63): the process's one monitor; the GUI feed's picks open it.
    For cw_decoder 'itila3', replaces itila2_monitor.py with a zero-overhead direct streaming tap
    onto the active (or pinned) sg_itila3 channel, always ready when the GUI feed or --monitor-khz is on."""
    if config.get('cw_decoder') in ('itila3', 'chorus3'):    # chorus3: the tap is on its itila3 scanner
        if _gui_feed is None and not forced:
            return None
        hub = _Itila3TapHub()
        if _gui_feed is not None:
            _gui_feed.on_monitor = hub.request
            _gui_feed.on_monitor_restart = hub.restart
        return hub
    if not (config.get('live_monitor') or forced):
        return None
    from itila2_monitor import MonitorHub
    hub = MonitorHub(_get_itila_lib())
    known = set(tracker.valid_calls or ())
    if config.get('spot_validation_calls') in ('rbn', 'rbn+skcc') or config.get('itila_known_calls') == 'rbn':
        known |= _rbn_known(config, lambda c: c in tracker.valid_calls)
    hub.set_known(known)
    if _gui_feed is not None:
        _gui_feed.on_monitor = hub.request
        _gui_feed.on_window_text = hub.heard_window
    return hub


def _monitor_step(hub, managers, now):
    """Step the monitor on the bands' scanners; its words go to the log and the GUI feed."""
    scanners = [(m._itila_scanner._sc._lib, m._itila_scanner._sc._h, m._itila_scanner.ev_thresh)
                for m in managers if m._itila_scanner is not None and m._itila_scanner._sc]
    st = hub.step(scanners, now)
    if st is None:
        return
    if isinstance(hub, _Itila3TapHub):
        if st.text:
            log.info("MONITOR %.2f kHz wpm=%s [itila3]: %s", st.khz,
                     "%.0f" % st.wpm if st.wpm else "-", st.text)
        if _gui_feed is not None:
            # Pinned quiet-frequency taps are not in sc->bins[], so publish their committed words
            # onto the unified stream; active bins already stream via _route_c_results().
            if st.pinned and st.text and hasattr(_gui_feed, 'publish_stream'):
                _gui_feed.publish_stream(st.khz, st.text, st.wpm, None)
            _gui_feed.publish_monitor(st.khz, "", st.live, st.wpm, 0)
        return
    for w in st.words:
        log.info("MONITOR %.2f kHz end=%.2f commit=%.2f wpm=%s ev=%s arm=%s%s: %s  (other: %s)", st.khz,
                 w.end_utc, w.commit_utc, "%.0f" % w.wpm if w.wpm else "-",
                 "%.0f" % w.ev if w.ev is not None else "-", w.arm, "" if w.kept else " dropped", w.text, w.other)
    kept = [w for w in st.words if w.kept]
    if st.back or (st.text and st.text != " ".join(w.text for w in kept)):
        log.info("MONITOR %.2f kHz shown (back %d): %s", st.khz, st.back, st.text)   # a split call joined
    if _gui_feed is not None:
        _gui_feed.publish_monitor(st.khz, st.text, st.live, kept[-1].wpm if kept else None, st.back)


def run_file_mode(args, config):
    """Offline file mode — process a WAV recording and output spots."""
    # Log times follow the audio, as live logs follow the clock: the recording's start from its name, else 00:00:00
    global _file_audio_t
    t0 = _wav_start_utc(args.file)
    if t0 is None:
        logging.Formatter.converter = staticmethod(lambda _t: time.gmtime(_file_audio_t))
    else:
        logging.Formatter.converter = staticmethod(lambda _t: time.localtime(t0 + _file_audio_t))
    log.info("File mode: %s (%.1f-%s min)", args.file, args.start_min,
             "%.1f" % args.end_min if args.end_min else 'end')
    log.info("Log times are audio time, from %s",
             datetime.fromtimestamp(t0, timezone.utc).strftime('%Y-%m-%d %H:%M:%SZ') if t0 is not None else 'the file start (no UTC start in its name)')

    calls, blacklist, add_calls = load_callsign_db(
        _master_scp(config),
        config.get('add_calls', 'add_calls.txt'),
        config.get('blacklist', 'blacklist.txt'),
    )
    gate_config = {k: config[k] for k in SpotTracker.GATE_DEFAULTS if k in config}
    tracker = SpotTracker(calls, blacklist, respot_interval=0, add_calls=add_calls,
                          scp_bypass_threshold=int(config.get('scp_bypass_threshold', 0)),
                          patt3ch_path=_fetch_rbn_files(config),
                          gate_config=gate_config)
    _note_retired_keys(config)
    _select_bin_liveness(config.get('itila2_bin_liveness', False), _liveness_list(config, tracker),
                         _spot_rule_name(config) == 'repeat')
    _select_decode_threads(config.get('itila_decode_threads', 1))
    _select_snr_decoder(_snr_decoder_on(config))
    _select_file_c_decode(config.get('itila_file_c_decode', False))
    _select_afc(config.get('itila2_afc', False) and config.get('cw_decoder') != 'itila3')   # itila3 has no AFC (chorus3: its DeepCW scanner takes it)
    _select_fold_mask(config.get('itila2_fold_mask', False))
    _select_tone_lock(0 if config.get('cw_decoder') == 'itila3' else config.get('itila2_tone_lock_hz', 0))
    _select_parallel_decode(config.get('itila2_parallel_decode', False))
    if _select_spot_rule(_spot_rule_name(config)):
        _trk = tracker
        _trk.spot_rule = _make_spot_rule(config, tracker)
        if config.get('cw_decoder') in ('chorus', 'chorus3'):
            _trk.chorus_rule = _make_spot_rule(config, tracker)   # DeepCW's windows (chorus3: words)
            _link_peers(_trk)
        log.info("Spot rule: Gated Rule")
        audio_now = [args.start_min * 60]
        _trk.clock = lambda: audio_now[0]      # repeats counted in audio time, as live

    # Determine file format and sample rate
    with open(args.file, 'rb') as f:
        f.read(12)
        while True:
            chunk_id = f.read(4)
            chunk_size = struct.unpack('<I', f.read(4))[0]
            if chunk_id == b'fmt ':
                fmt_data = f.read(chunk_size)
                file_channels = struct.unpack('<H', fmt_data[2:4])[0]
                file_rate = struct.unpack('<I', fmt_data[4:8])[0]
                file_bits = struct.unpack('<H', fmt_data[14:16])[0]
                break
            f.seek(chunk_size, 1)

    log.info("File: %d ch, %d Hz, %d-bit", file_channels, file_rate, file_bits)
    rates = (192000,) if config.get('use_pfb_scanner') or config.get('pfb_scanner_bands') else (48000, 96000, 192000)
    if config.get('use_itila') and file_rate not in rates:
        sys.exit(f"use_itila needs a recording at {rates} Hz, got {file_rate}")
    try:
        _select_cw_decoder(config.get('cw_decoder', 'itila2'))
        _select_deepcw(config)
        _ledger_attach(tracker, config)
        _select_rival_reads(config.get('chorus_rival_reads', False))
        _select_near_rival(config.get('chorus_near_rival', False), config.get('chorus_silent_listen', False))
        _set_known_calls(config)
    except (ValueError, RuntimeError) as e:
        sys.exit(str(e))

    speeds = config.get('decoder_speeds', [0, 25, 30, 35])
    # per_band_min_snr as live mode applies it: keyed by the centre in Hz, else by the band's name
    file_min_snr = float(config.get('signal_min_snr', 12))
    per_band_min_snr = config.get('per_band_min_snr', {}) or {}
    override = per_band_min_snr.get(str(int(round(args.center_khz * 1000))))
    if override is None:
        override = per_band_min_snr.get(file_band_name(args.center_khz))
    if override is not None:
        log.info("Per-band min_snr override for %.1f kHz: %.1f -> %.1f dB", args.center_khz, file_min_snr, float(override))
        file_min_snr = float(override)
    manager = InstanceManager(
        sample_rate=file_rate,
        decoder_bin=config.get('decoder_bin', './uhsdr_cw'),
        max_instances=config.get('max_instances', 150),
        max_channels=config.get('max_channels', None),
        signal_timeout=9999,  # don't kill during file processing
        speeds=speeds,
        bmorse_bin=config.get('bmorse_bin'),
        ml_model_path=config.get('ml_model'),
        ml_min_confidence=float(config.get('ml_min_confidence', 0.7)),
        use_dispatcher=bool(config.get('use_cpp_dispatcher', False)),
        use_pfb_dispatcher=bool(config.get('use_cpp_pfb', False)),
        use_itila=bool(config.get('use_itila', False)),
        itila_ev_thresh=float(config.get('itila_ev_thresh', 2.0)),
        itila_window_sec=float(config.get('itila_window_sec', 60.0)),
        # Match live mode: use config values for itila_min_snr / max_bins /
        # use_pfb_scanner instead of letting the InstanceManager defaults
        # (8.0, 200, False) silently apply. Pre-fix divergence documented
        # in feedback_file_vs_live_config_divergence.md.
        itila_min_snr=file_min_snr,
        itila_max_bins=int(config.get('itila_max_bins', 200)),
        use_pfb_scanner=bool(config.get('use_pfb_scanner', False)),
        valid_calls=calls,  # required for the SCP-bias path in extractor
        cw_min_khz=float(config.get('cw_min_khz', 0)),
        cw_max_khz=float(config.get('cw_max_khz', 99999)),
        enable_caller_spotting=bool(config.get('enable_caller_spotting', True)),
        exclude_ft8_freqs=bool(config.get('exclude_ft8_freqs', True)),
        exclude_ft4_freqs=bool(config.get('exclude_ft4_freqs', False)),
        cw_whole_segment=bool(config.get('cw_whole_segment', True)),
        gate_timing_cost=bool(config.get('gate_timing_cost', False)),
        timing_cost_max=float(config.get('timing_cost_max', 30.0)),
    )

    center_khz = args.center_khz
    cw_min = float(config.get('cw_min_khz', 0))
    cw_max = float(config.get('cw_max_khz', 99999))
    if cw_min > 0 and (center_khz < cw_min - 100 or center_khz > cw_max + 100):
        log.warning("Center freq %.0f kHz is outside config band limits %.0f-%.0f kHz — "
                    "overriding to center ±100 kHz", center_khz, cw_min, cw_max)
        cw_min = center_khz - 100
        cw_max = center_khz - 20
        config['cw_min_khz'] = cw_min
        config['cw_max_khz'] = cw_max
        manager.cw_min_khz = cw_min
        manager.cw_max_khz = cw_max
    all_spots = []
    chunk_sec = 300  # 5-minute chunks
    _start_gui_feed(config, [(f"{center_khz:.0f} kHz", center_khz * 1000.0)], file_rate, [manager])
    monitor = _monitor_hub(config, tracker, forced=bool(args.monitor_khz))
    if monitor is not None and args.monitor_khz:
        monitor.request(args.monitor_khz)
    if _gui_feed is not None:
        _gui_feed.on_why = lambda call, khz: _why_answer(tracker.spot_rule, call, khz)
    gui_pace, gui_audio0, last_gui_status = None, None, 0

    start_sec = args.start_min * 60
    if args.end_min > 0:
        end_sec = args.end_min * 60
    else:
        # Calculate from file size
        with open(args.file, 'rb') as f:
            f.read(12)
            while True:
                chunk_id = f.read(4)
                chunk_size = struct.unpack('<I', f.read(4))[0]
                if chunk_id == b'data':
                    bpf = (file_bits // 8) * file_channels
                    end_sec = chunk_size / bpf / file_rate
                    break
                f.seek(chunk_size, 1)

    # Signal detection: scan the FULL recording once to find all signals
    # then feed continuous audio to each decoder for the entire duration.
    # This matches how eval works — one uninterrupted stream per signal.
    log.info("Scanning full recording for signals...")
    scan_dur = min(60, end_sec - start_sec)  # scan first 60s for signal detection
    if file_bits == 24:
        scan_i, scan_q = read_24bit_iq_chunk(args.file, start_sec, scan_dur, file_rate)
    else:
        import wave
        w = wave.open(args.file, 'rb')
        w.setpos(int(start_sec * file_rate))
        frames = w.readframes(int(scan_dur * file_rate))
        w.close()
        samples = np.frombuffer(frames, dtype=np.int16).astype(np.float64)
        scan_i = samples[0::2] if file_channels == 2 else samples
        scan_q = samples[1::2] if file_channels == 2 else np.zeros_like(samples)

    min_snr = config.get('signal_min_snr', 8)

    # Always use high-resolution FFT for signal detection (23 Hz bins vs PFB 250 Hz).
    # PFB has 10 dB less per-bin SNR than FFT, so it misses weak stations.
    # PFB is used only for channelization, not detection.
    fft_size = 8192

    def _scan_iq(i_arr, q_arr):
        """Run FFT-average signal detection on an IQ slice. Returns clustered list."""
        n_ffts_local = min(len(i_arr) // fft_size, 200)
        if n_ffts_local == 0:
            return []
        avg = np.zeros(fft_size)
        for fi in range(n_ffts_local):
            ch = i_arr[fi*fft_size:(fi+1)*fft_size] + \
                 1j * q_arr[fi*fft_size:(fi+1)*fft_size]
            avg += np.abs(np.fft.fft(ch * np.hanning(fft_size))) ** 2
        avg /= n_ffts_local
        avg_db_l = 10 * np.log10(avg + 1e-20)
        freqs_l = np.fft.fftfreq(fft_size, 1.0 / file_rate)
        noise_l = np.median(avg_db_l)
        sigs = []
        for i in range(1, fft_size - 1):
            if avg_db_l[i] > noise_l + min_snr and \
               avg_db_l[i] > avg_db_l[i-1] and avg_db_l[i] > avg_db_l[i+1]:
                sigs.append((freqs_l[i], avg_db_l[i] - noise_l))
        cl = []
        for freq, snr in sorted(sigs):
            if not cl or abs(freq - cl[-1][0]) > 200:
                cl.append((freq, snr))
            elif snr > cl[-1][1]:
                cl[-1] = (freq, snr)
        return cl

    clustered = _scan_iq(scan_i, scan_q)
    log.info("  FFT: %d signals detected", len(clustered))
    if manager._pfb is not None:
        # Reset PFB state — scan audio was used only for FFT detection above
        manager._pfb._hist[:] = 0
        manager._pfb._phase_vec[:] = 0
        manager._pfb._buf = np.zeros(0, dtype=np.complex128)
        manager._pfb.last_output = None

    manager.update_signals(clustered, center_khz)
    del scan_i, scan_q
    digital = None
    if getattr(args, 'digital', False):
        if file_rate not in MINUTE_RATES:
            log.warning("--digital: needs a 96 or 192 kHz recording, this one is %d Hz; off", file_rate)
        elif _minute_modes(config):
            digital = _FileDigital(config, tracker, manager, center_khz, t0, file_rate)
            log.info("File mode: FT8 %s, RTTY %s each minute of audio, as live (--digital)",
                     'on' if config.get('enable_ft8', True) else 'off',
                     'on' if config.get('enable_rtty', True) and file_rate == 192000 else 'off')
    if t0 is not None:
        _log_rbn_node(_rbn_spotter(config), config.get('grid', ''))
        _log_rbn_span(t0 + start_sec, [center_khz], file_rate)

    # Feed continuous audio chunks — same decoder instances for entire recording
    for t_start in np.arange(start_sec, end_sec, chunk_sec):
        _file_audio_t = float(t_start)
        t_end = min(t_start + chunk_sec, end_sec)
        dur = t_end - t_start
        # Reset hallucination filter each chunk — mirrors live-mode scan interval.
        # Without this, _cycle_calls accumulates across the entire recording: a call
        # appearing at 3+ nearby channels (due to signal bleed) gets permanently
        # blocked even though it's a real station. In live mode reset_cycle() fires
        # every scan_interval seconds; file mode must do the same.
        tracker.reset_cycle()
        log.info("Feeding %.0f-%.0fs (%.1f-%.1f min)...",
                 t_start, t_end, t_start/60, t_end/60)

        if file_bits == 24:
            i_data, q_data = read_24bit_iq_chunk(args.file, t_start, dur, file_rate)
        else:
            import wave
            w = wave.open(args.file, 'rb')
            w.setpos(int(t_start * file_rate))
            frames = w.readframes(int(dur * file_rate))
            w.close()
            samples = np.frombuffer(frames, dtype=np.int16).astype(np.float64)
            if file_channels == 2:
                i_data = samples[0::2]
                q_data = samples[1::2]
            else:
                i_data = samples
                q_data = np.zeros_like(samples)

        # Feed IQ in blocks
        block_size = file_rate // 10  # 100ms blocks
        total_chars = 0
        total_results = 0
        # Periodic re-scan mirrors live-mode scan_interval. Without this the
        # file-mode scanner runs exactly once at t=0 on ~8.5 s of data, and
        # signals that key up later in the window (e.g. EB1EOE from t+405s)
        # are never discovered → never get a channel spawned for the entire
        # eval. update_signals() only adds channels, never removes them
        # (signal_timeout=9999 in file mode), so re-scanning is safe.
        rescan_interval_sec = int(config.get('rescan_interval_sec', 30))
        rescan_samples = int(rescan_interval_sec * file_rate)
        next_rescan_pos = rescan_samples
        scan_slice_samples = fft_size * 200  # ~8.5s matches initial scan
        pileup_interval_sec = 30
        pileup_samples = int(pileup_interval_sec * file_rate)
        next_pileup_pos = pileup_samples
        spotted_freqs = set()  # kHz values of confirmed spots — passed to detect_pileups filter 3
        for pos in range(0, len(i_data), block_size):
            if pos >= next_rescan_pos:
                s_start = max(0, pos - scan_slice_samples)
                s_end = min(len(i_data), pos)
                new_clustered = _scan_iq(i_data[s_start:s_end],
                                         q_data[s_start:s_end])
                prev_count = len(manager.instances)
                manager.update_signals(new_clustered, center_khz)
                added = len(manager.instances) - prev_count
                if added > 0:
                    log.info("  Re-scan t=%.0fs: +%d signals (%d total, %d peaks)",
                             t_start + pos/file_rate, added,
                             len(manager.instances), len(new_clustered))
                next_rescan_pos += rescan_samples
            if pos >= next_pileup_pos:
                t_now = t_start + pos / file_rate
                pileups = manager.detect_pileups(spotted_freqs=spotted_freqs, now=t_now)
                for pu in pileups:
                    members_str = ', '.join('%.1f' % f for f in pu['members'])
                    log.info("PILEUP t=%.0fs: floor=%.1f kHz  top=%.1f kHz  size=%d"
                             "  snr_max=%.0f dB  dx_tx=%.1f kHz  passes=%d"
                             "  callers=[%s]",
                             t_now, pu['floor_khz'], pu['top_khz'], pu['size'],
                             pu['snr_max'], pu['dx_tx_khz'], pu['passes'],
                             members_str)
                if not pileups:
                    log.debug("PILEUP t=%.0fs: no confirmed clusters", t_now)
                next_pileup_pos += pileup_samples
            i_block = i_data[pos:pos+block_size]
            q_block = q_data[pos:pos+block_size]
            if _gui_feed:
                audio_t = t_start + pos / file_rate
                gui_audio0 = audio_t if gui_audio0 is None else gui_audio0
                # replay at real time only while a console watches; one connecting restarts the clock
                if _gui_feed.n_clients:
                    if gui_pace is None:
                        gui_pace = (audio_t, time.time())
                    lag = (audio_t - gui_pace[0]) - (time.time() - gui_pace[1])
                    if lag > 0:
                        time.sleep(lag)
                else:
                    gui_pace = None
                if time.time() - last_gui_status >= 2:
                    last_gui_status = time.time()
                    _publish_gui_status([manager], len(all_spots), audio_t - gui_audio0,
                                        {'radio': {'type': 'file', 'address': os.path.abspath(args.file),
                                                   'state': 'replaying',
                                                   'position_s': round(audio_t)}})
            _file_audio_t = t_start + pos / file_rate
            if digital is not None:
                digital.add(i_block, q_block, _file_audio_t)
            manager.feed_all_iq(i_block, q_block)
            if monitor is not None:
                _monitor_step(monitor, [manager], t_start + (pos + len(i_block)) / file_rate)
            if _spot_rule_on:
                audio_now[0] = t_start + pos / file_rate

            # Collect output periodically
            results = manager.collect_all() + [_PASS_END]
            for result in results:
                if result is _PASS_END:
                    spots = tracker.flush_pass()
                    tracker.flush_heard()
                elif isinstance(result, SpotIntent):
                    total_results += 1
                    spots = tracker.process_intent(result)
                else:
                    rf_khz, snr, text, ctx, dec_id, dec_type, wpm = result
                    total_chars += len(text)
                    total_results += 1
                    spots = tracker.process(rf_khz, snr, text, ctx, dec_id,
                                            dec_type=dec_type, wpm=wpm)
                for spot in spots:
                    all_spots.append(spot)
                    spotted_freqs.add(spot['freq_khz'])
                    if _gui_feed:
                        _gui_feed.publish_spot(spot['freq_khz'], spot['call'], spot['snr'],
                                               spot.get('wpm', 0), spot.get('why'))
                    log.info("SPOT: %.2f kHz %s %d dB %d WPM [%s]",
                             spot['freq_khz'], spot['call'],
                             spot['snr'], spot.get('wpm', 0), spot['method'])
                    if _ledger is not None:
                        _ledger_note(spot['call'], spot['freq_khz'], _ledger.now)
                    if t0 is not None:
                        _log_rbn_row(_rbn_spotter(config), spot['freq_khz'], spot['call'],
                                     spot['snr'], spot.get('wpm', 0), t0 + _file_audio_t,
                                     beacons=_listed_beacons(config))

        # Final collect after all data fed — give decoders a moment to flush
        import time as _time
        _time.sleep(0.5)
        results = manager.collect_all() + [_PASS_END]
        for result in results:
            if result is _PASS_END:
                spots = tracker.flush_pass()
                tracker.flush_heard()
            elif isinstance(result, SpotIntent):
                total_results += 1
                spots = tracker.process_intent(result)
            else:
                rf_khz, snr, text, ctx, dec_id, dec_type, wpm = result
                total_chars += len(text)
                total_results += 1
                spots = tracker.process(rf_khz, snr, text, ctx, dec_id,
                                        dec_type=dec_type, wpm=wpm)
            for spot in spots:
                all_spots.append(spot)

        unique_so_far = len({s['call'] for s in all_spots})
        log.info("  Chunk decoded: %d text outputs, %d total chars, %d spots (%d unique so far)",
                 total_results, total_chars, len(all_spots), unique_so_far)
        # Flush stdout so file-mode progress is visible without waiting for exit
        print(f"  [progress] t={t_end/60:.1f}min: {unique_so_far} unique spots so far", flush=True)

        del i_data, q_data

    if _wide_judge is not None:        # the last held calls' judgements, then their spots
        _wide_judge.drain()
        for spot in tracker.flush_pass():
            all_spots.append(spot)
            log.info("SPOT: %.2f kHz %s %d dB %d WPM [%s]", spot['freq_khz'], spot['call'],
                     spot['snr'], spot.get('wpm', 0), spot['method'])
            if _ledger is not None:
                _ledger_note(spot['call'], spot['freq_khz'], _ledger.now)
        log.info("deepcw_wide_judge: %s", _wide_judge.stats)

    if monitor is not None and monitor.mon is not None:
        log.info("MONITOR %.2f kHz: %d commits", monitor.mon.khz or 0.0, len(monitor.mon.words))
    if monitor is not None:
        monitor.close()

    # Collect all accumulated text per signal before killing
    CALL_RE_EVAL = re.compile(r'[A-Z0-9]{1,3}\d{1,4}[A-Z]{1,4}')
    FALSE_POS_EVAL = {'CQ', 'TEST', 'QRZ', 'DE', 'TU', '5NN', '599', 'RST',
                      'QSL', 'QTH', 'QRL', 'EE5E', 'TT5T', 'NN5N'}

    decoded_calls = {}  # call -> (freq_khz, snr, text_sample)
    for key, group in manager.instances.items():
        for inst_rf, inst_snr, inst in group.all_processes():
            text = inst.decoded_text.upper()
            if not text:
                continue
            # Extract callsigns from accumulated text
            # Method 1: regex extraction
            for m in CALL_RE_EVAL.finditer(text):
                call = m.group(0)
                if len(call) < 4 or call in FALSE_POS_EVAL:
                    continue
                if call in calls:  # SCP match
                    if call not in decoded_calls or inst_snr > decoded_calls[call][1]:
                        decoded_calls[call] = (inst_rf, inst_snr, text[:80])
            # Method 2: sliding window — catches calls embedded in
            # noise like "TUCY0S" where regex finds "UCY0S" instead
            collapsed = re.sub(r'[^A-Z0-9]', '', text)
            for wlen in range(4, 8):
                for i in range(len(collapsed) - wlen + 1):
                    frag = collapsed[i:i+wlen]
                    if frag in calls and frag not in FALSE_POS_EVAL:
                        if frag not in decoded_calls or inst_snr > decoded_calls[frag][1]:
                            decoded_calls[frag] = (inst_rf, inst_snr, text[:80])

            # Method 3: fuzzy SCP — fragment NOT in SCP but edit distance 1
            # from an SCP call. Catches AD4EB→AD4UB, K0II→K0IS etc.
            for m in CALL_RE_EVAL.finditer(text):
                frag = m.group(0)
                if len(frag) < 4 or frag in FALSE_POS_EVAL or frag in calls:
                    continue
                # Not in SCP — try edit distance 1 match
                # Build candidates by substituting each character
                for pos in range(len(frag)):
                    for ch in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789':
                        if ch == frag[pos]:
                            continue
                        candidate = frag[:pos] + ch + frag[pos+1:]
                        if candidate in calls and candidate not in FALSE_POS_EVAL:
                            if candidate not in decoded_calls or inst_snr > decoded_calls[candidate][1]:
                                decoded_calls[candidate] = (inst_rf, inst_snr, text[:80])
                            break
                    else:
                        continue
                    break

    if _spot_rule_on and getattr(tracker.spot_rule, 'streaming', False):
        # spot_rule3 holds a passing call SETTLE_S; at the file's end the clock goes on, as live,
        # so the last seconds' calls spot instead of being dropped with the file
        from spot_rule3 import SETTLE_S
        audio_now[0] += SETTLE_S
        all_spots.extend(tracker.flush_pass())

    manager.kill_all()

    # Also include tracker spots
    for spot in all_spots:
        call = spot['call']
        if call not in decoded_calls:
            decoded_calls[call] = (spot['freq_khz'], spot['snr'], spot['method'])

    # Print results
    print(f"\n{'='*70}")
    print(f"DECODED CALLSIGNS ({len(decoded_calls)} unique, SCP-validated):")
    for call in sorted(decoded_calls, key=lambda c: decoded_calls[c][0]):
        freq, snr, _ = decoded_calls[call]
        print(f"  {freq:10.1f} kHz  {call:<12s}  {snr:3.0f} dB")

    return 0


def main():
    parser = argparse.ArgumentParser(
        description='SparkGap — Open Source Linux CW Skimmer',
        epilog='One JSON file. One process. Zero Windows.',
    )
    parser.add_argument('--config', required=True, help='Config JSON')
    parser.add_argument('--ip', help='SDR IP override')
    parser.add_argument('--band', help='Band override (e.g., 20m)')
    parser.add_argument('--port', type=int, help='Telnet port override')
    parser.add_argument('--local-port', type=int,
                        help='Local telnet port override (telnet_local_port; turns the port on)')
    parser.add_argument('--file', help='WAV file for offline testing (IQ recording)')
    parser.add_argument('--start-min', type=float, default=0, help='Start minute in file')
    parser.add_argument('--end-min', type=float, default=0, help='End minute in file (0=end)')
    parser.add_argument('--center-khz', type=float, default=7090, help='Center freq kHz for file mode')
    parser.add_argument('--monitor-khz', type=float, default=0,
                        help='File mode, itila2: decode this frequency in near real time (cdub89/SparkGap#63)')
    parser.add_argument('--digital', action='store_true',
                        help='File mode: run the FT8 and RTTY minute cycle on the recording, as live '
                             '(enable_ft8, enable_rtty, rtty_excludes_cw)')
    parser.add_argument('-v', '--verbose', action='store_true')
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        datefmt='%H:%M:%S',
    )

    if not os.path.exists(args.config):
        sys.exit(f"Config not found: {args.config}")
    config = load_config(args.config)
    global _config_path
    _config_path = os.path.abspath(args.config)
    if not config.get('callsign'):
        sys.exit(f"{args.config} sets no callsign")
    if args.ip:
        config['sdr_ip'] = args.ip
    if args.band:
        config['bands'] = [args.band]
    if args.port:
        config['telnet_port'] = args.port
    if args.local_port:
        config['telnet_local_port'] = args.local_port
    if config.get('use_itila') and float(config.get('itila_window_sec', 60.0)) > 75:
        sys.exit("itila_window_sec must be <= 75 (ITILA decode buffer); set it in the config")

    if args.file:
        sys.exit(run_file_mode(args, config))
    else:
        sys.exit(asyncio.run(async_main(config)))


if __name__ == '__main__':
    main()
