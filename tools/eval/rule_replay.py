#!/usr/bin/env python3
"""Replay decoded text through SparkGap's spot rule and print the spots it makes.

The input is decoded text with times and frequencies, one window a line, as SparkGap logs it:

    HH:MM:SS INFO ITILA raw 14025.0 kHz cost=0.40 snr=21.3 wdb=20,19,22: 'CQ TEST K1ABC K1ABC'

(snr=, rep=, wdb= are optional; a SparkGap log, live or file mode, holds these lines). Text from any other
decoder can be replayed too once it is in this form: tools/eval/ionospotter_to_raw.py converts IonoSpotter's
decode log, as an example. The rule is built from a SparkGap config exactly as a node builds it, so a replay
predicts what that node would have spotted from that text.

The spots go to stdout as SparkGap logs them ("*** SPOT:  14025.0  K1ABC ***"), which
tools/eval/rbn_confirm.py scores against the RBN archive:

    python3 tools/eval/rule_replay.py run.log --config my.json --day 20261128 > spots.log
    python3 tools/eval/rbn_confirm.py spots.log --start 2026-11-28T12:00 --end 2026-11-28T13:00

--day is the UTC date of the log's times; --offset-hours shifts them to UTC (a file-mode log written in
local time). The known-call list (spot_validation_calls / itila_known_calls "rbn") is built for --day
from the RBN archive days before it, in --known-dir: missing days are fetched (data.reversebeacon.net),
or, with --offline, only the cached ones are used. Config files beside --config (BadCalls.txt,
NotchedFreqs.txt) are read as the node reads them.
"""
from __future__ import annotations

import argparse
import datetime as dt
import functools
import gzip
import inspect
import json
import logging
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

# DeepCW's words (cw_decoder chorus/deepcw, --decoder DCW4): no cost or SNR on the line, the words' levels only
RAW_DCW4 = re.compile(r"^(\d\d):(\d\d):(\d\d)\S* INFO DCW4 raw\s+([\d.]+) kHz(?: wdb=([-\d,]+))?: '(.*)'$")
SPAWN = re.compile(r"ITILA scanner: spawned ([\d.]+) kHz")   # a new bin, as the live scanner logged it
RAW = re.compile(r"^(\d\d):(\d\d):(\d\d)\S* INFO ITILA raw\s+([\d.]+) kHz cost=([\d.]+)(?: snr=(-?[\d.]+))?"
                 r"(?: rep=(-?[\d.]+))?(?: wdb=([-\d,]+))?(?: wws=([-\d,]+))?(?: wtn=([-\d.,]+))?: '(.*)'$")


def _ints(s):
    return [None if x == "-" else int(x) for x in s.split(",")]


def _floats(s):
    return [None if x == "-" else float(x) for x in s.split(",")]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("log", type=Path, help="decoded text: a SparkGap log (or .gz) with ITILA raw lines")
    ap.add_argument("--config", type=Path, required=True, help="the SparkGap config the rule is built from")
    ap.add_argument("--day", required=True, help="UTC date of the log's times, YYYYMMDD")
    ap.add_argument("--offset-hours", type=float, default=0.0, help="added to the log's times to make them UTC")
    ap.add_argument("--set", default="{}", help='config keys to override, as JSON: \'{"spot_rule_morse_near": true}\'')
    ap.add_argument("--known-dir", type=Path, help="RBN archive cache for the known-call list (default: the config's rbn_known_dir)")
    ap.add_argument("--offline", action="store_true", help="use only cached RBN archive days, fetch none")
    ap.add_argument("--decoder", choices=("ITILA", "DCW4"), default="ITILA",
                    help="whose windows to replay: itila2's (ITILA raw) or DeepCW's (DCW4 raw, the chorus's other rule)")
    ap.add_argument("--trace", type=Path, help="write every gate decision here (time, kHz, call, gate, reason)")
    args = ap.parse_args(argv)

    logging.disable(logging.CRITICAL)
    import rbn_known
    import skcc_roster
    import sparkgap
    from spot_rule2 import with_defaults

    day = dt.datetime.strptime(args.day, "%Y%m%d").replace(tzinfo=dt.timezone.utc)
    cfg = json.loads(args.config.read_text())
    cfg.update(json.loads(args.set))
    cfg = with_defaults(cfg)                          # the Gated Rule's defaults, as the node reads its config
    known_dir = args.known_dir or Path(cfg.get("rbn_known_dir", "rbn_known"))
    cfg["rbn_known_dir"] = str(known_dir)
    cfg.pop("spot_rule_memory", None)                 # a replay starts with no memory of an earlier run
    sparkgap._config_path = str(args.config.resolve())  # BadCalls.txt, NotchedFreqs.txt beside it

    # the known-call list as it stood on --day, not today
    refresh_kw = {"today": day.date()}
    if args.offline:
        refresh_kw["fetch"] = lambda d: (_ for _ in ()).throw(OSError("offline"))
    rbn_known.refresh = functools.partial(rbn_known.refresh, **refresh_kw)
    _counts = rbn_known.skimmer_counts
    rbn_known.skimmer_counts = lambda cache_dir, own_call, days=rbn_known.DAYS, today=None: \
        _counts(cache_dir, own_call, days, today=day.date())
    if args.offline:
        roster = known_dir / "skccdata.txt"
        members = skcc_roster.member_calls(roster.read_text(errors="replace")) if roster.exists() else set()
        skcc_roster.refresh = lambda *a, **k: members

    scp_path = ROOT / cfg.get("master_scp", "MASTER.SCP")
    scp = {line.strip() for line in scp_path.read_text(errors="replace").splitlines()
           if line.strip() and not line.startswith("#")}
    rule = sparkgap._make_spot_rule(cfg, sparkgap.SpotTracker(scp, set()))
    gated = hasattr(rule, "end_pass")
    takes = set(inspect.signature(rule.feed).parameters)
    # gate_timing_cost: the node drops a window whose decoder cost is over timing_cost_max after logging it, so the
    # log holds windows the rule never saw; drop them here too
    cost_max = float(cfg.get("timing_cost_max", 30.0)) if cfg.get("gate_timing_cost") else None

    def show(ts: float, khz: float, call: str) -> None:
        t = dt.datetime.fromtimestamp(ts, dt.timezone.utc)
        print(f"{t:%H:%M:%S} INFO *** SPOT: {khz:10.2f}  {call:12s} [replay] ***")

    opener = gzip.open if args.log.suffix == ".gz" else open
    last = None
    windows = 0
    prev = None
    days = 0                                          # a log rotated at midnight runs a few minutes into the next day
    gen: dict[int, int] = {}                          # kHz*10 -> how many times a bin was spawned there
    with opener(args.log, "rt", errors="replace") as f:
        for line in f:
            sp = SPAWN.search(line)
            if sp:                                    # a bin opened here again: the old one closed (its buffer goes)
                k = int(round(float(sp[1]) * 10))
                if k in gen and hasattr(rule, "close_bin"):
                    rule.close_bin(k * 1000 + gen[k])
                gen[k] = gen.get(k, 0) + 1
                continue
            m = RAW.match(line.rstrip("\n")) if args.decoder == "ITILA" else None
            if args.decoder == "DCW4":
                d = RAW_DCW4.match(line.rstrip("\n"))
                # the ITILA line's groups: time, kHz, cost, snr, rep, wdb, wws, wtn, text
                m = None if not d else (None, d[1], d[2], d[3], d[4], "0", None, None, d[5], None, None, d[6])
            if not m:
                continue
            clock = int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3])
            if prev is not None and clock < prev - 3600:
                days += 1
            prev = clock
            secs = clock + days * 86400 + args.offset_hours * 3600
            if cost_max is not None and float(m[5]) > cost_max:
                continue
            ts = (day + dt.timedelta(seconds=secs)).timestamp()
            khz = float(m[4])
            snr = float(m[6]) if m[6] else None
            rep = float(m[7]) if m[7] else None
            kw = {}
            if gated:
                if last is not None and ts != last:
                    for call, sf in rule.end_pass():
                        show(last, sf, call)
                if "cost" in takes:
                    kw["cost"] = float(m[5])
                if m[8] and "word_snr" in takes:
                    kw["word_snr"] = _ints(m[8])
                if m[9] and "word_wpm" in takes:
                    kw["word_wpm"] = _ints(m[9])
                if m[10] and "word_tone" in takes:
                    kw["word_tone"] = _floats(m[10])
            last = ts
            windows += 1
            k = int(round(khz * 10))
            window = rule.window_id(k * 1000 + gen.get(k, 0), int(ts // 30), ts)   # the bin as the scanner had it
            for call, sf in rule.feed(window, khz, m[11], ts, snr, rep, **kw):
                show(ts, sf, call)
    if gated and last is not None:
        for call, sf in rule.end_pass():
            show(last, sf, call)
    if args.trace and hasattr(rule, "trace"):
        with open(args.trace, "w") as o:
            for t, khz, call, gate, why in rule.trace:
                o.write(f"{dt.datetime.fromtimestamp(t, dt.timezone.utc):%H:%M:%S}\t{khz:.1f}\t{call}\t{gate}\t{why}\n")
    print(f"# {windows} windows replayed through the {'Gated' if gated else 'Repeat'} Rule", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
