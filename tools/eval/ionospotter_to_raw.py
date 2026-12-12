#!/usr/bin/env python3
"""Turn IonoSpotter's decode log into SparkGap "ITILA raw" lines, for tools/eval/rule_replay.py.

An example of replaying another decoder's text through SparkGap's spot rule. ionospotter-replay writes one
decoded word a line, with the stream time, the channel's frequency, speed and level:

    00:00:03  21065.58 10wpm  14dB |NN |

Each channel's words are gathered into windows of --window seconds of stream time (SparkGap decodes 30 s
windows), stamped at the window's end in UTC from the recording's start (the .cf32.meta file's start_unix,
or --start), with the window's median level as snr= and each word's own level as wdb= (the Gated Rule's word
levels, gate 7). Words marked unsure ("·") are dropped. The decoder's cost, which SparkGap's rule uses only to
keep the cleaner of two copies of one window, is a constant.

    python3 tools/eval/ionospotter_to_raw.py rec.cf32.decodes.log --meta rec.cf32.meta > raw.log
    python3 tools/eval/rule_replay.py raw.log --config my.json --day 20261128 > spots.log

IonoSpotter is OK1HRA's GPL skimmer (github.com/ok1hra/ionospotter); its CW v4 decoder is e04's DeepCW.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import re
import statistics
import sys
from pathlib import Path

WORD = re.compile(r"^(\d\d):(\d\d):(\d\d)\s+([\d.]+) +\d+wpm +(-?\d+)dB \|(.*)\|$")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("decodes", type=Path, help="ionospotter-replay's decode log")
    ap.add_argument("--meta", type=Path, help="the recording's .cf32.meta (start_unix: ...)")
    ap.add_argument("--start", help="the recording's UTC start, YYYY-MM-DDTHH:MM:SS, without --meta")
    ap.add_argument("--window", type=int, default=30, help="seconds a window (SparkGap's: 30)")
    args = ap.parse_args(argv)
    if args.meta:
        meta = dict(line.split(": ", 1) for line in args.meta.read_text().splitlines() if ": " in line)
        t0 = float(meta["start_unix"])
    elif args.start:
        t0 = dt.datetime.fromisoformat(args.start).replace(tzinfo=dt.timezone.utc).timestamp()
    else:
        ap.error("give --meta or --start")

    windows = collections.defaultdict(lambda: ([], []))   # (kHz, window) -> (words, levels)
    for line in args.decodes.read_text(errors="replace").splitlines():
        m = WORD.match(line.rstrip())
        if not m:
            continue
        word = m[6].replace("·", "").strip()
        if not word:
            continue
        s = int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3])
        words, levels = windows[(round(float(m[4]), 1), s // args.window)]
        for w in word.split():                # each word its own level, for the rule's word levels (wdb=)
            words.append(w)
            levels.append(int(m[5]))
    rows = []
    for (khz, w), (words, levels) in windows.items():
        t = dt.datetime.fromtimestamp(t0 + (w + 1) * args.window, dt.timezone.utc)
        rows.append((t, khz, " ".join(words), statistics.median(levels), ",".join(str(v) for v in levels)))
    for t, khz, text, snr, wdb in sorted(rows):
        print(f"{t:%H:%M:%S} INFO ITILA raw {khz:.1f} kHz cost=0.10 snr={snr:.1f} wdb={wdb}: '{text}'")
    print(f"# {len(rows)} windows", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
