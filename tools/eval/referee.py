#!/usr/bin/env python3
"""Referee: for each CW spot, was the spotted call the runner on that frequency, a caller, or a bust?

The question RBN confirmation cannot answer: "confirmed" means other skimmers spotted the same call nearby,
so an error most skimmers share (a caller on a runner's frequency spotted as CQ) is confirmed, and a node
that gets it right looks like it lost a spot. The referee looks at what was sent instead, from two
independent kinds of evidence:

  text  SparkGap's decoded windows (the "ITILA raw" lines of a run log) within 0.1 kHz of the spot:
        - signs, 4 minutes either side: runner signs (tied to CQ/TEST, signs a QSO "5NN 14 TU CALL",
          "TU CALL TEST", "CALL TEST") against caller signs (sent a report "CALL 5NN 14", sends one
          "DE CALL 5NN"). A call's garbled copies (one or two characters off) count as the call.
        - the slot's owner: another call read far more often in the call's own 0.1 kHz slot makes this one
          a bust (a garbled copy of the owner) or a caller.
        - stay, 30 minutes either side: read on the frequency in 4 or more separate 2-minute blocks over
          10 minutes or more is a runner even when copied weakly; a searcher moves on.
  rbn   the day's RBN archive, other skimmers' spots of the call 15 minutes either side:
        runner = 3+ skimmers within 0.5 kHz over 5+ minutes with most of the call's spots there;
        caller = spotted on 3+ frequencies (2+ skimmers each) with every stay under 4 minutes.

The two agree: that verdict. One says nothing: "lean <verdict>". They disagree: CHECK (look by hand with
`explain`). Neither: unknown. A spot of a call we never read there is unknown: the referee only judges what
SparkGap heard.

It reads SparkGap logs only. Other skimmers' spots come from the RBN archive, so any node can be judged
wherever SparkGap heard the same frequencies.

    # every node's spots in the hours and bands the logs cover, with real-runner recall
    tools/eval/referee.py compare --day 20261129 --log run_20m.log --log run_40m.log \\
        --node WF8Z-1 --node K3LR --node KG6NFJ
    # this run's own spots (its log's SPOT lines) beside the nodes
    tools/eval/referee.py compare --day 20261129 --log run.log --own replay --node K3LR
    # one spot, with the decoded text it was judged on
    tools/eval/referee.py explain --day 20261129 --log run.log AE2DX 00:39:58 7001.9
"""
from __future__ import annotations

import argparse
import bisect
import collections
import csv
import datetime as dt
import functools
import gzip
import io
import re
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import downloads
from spot_rule import _RST_RE, CALL_RE, split_runs, tokens
from spot_rule2 import KEYWORDS, keyword_calls

ARCHIVE_URL = "https://data.reversebeacon.net/rbn_history/{day}.zip"
USER_AGENT = "SparkGap referee"

T_SIGNS = 240        # s either side: signs
T_NOW = 75           # s either side: who runs the slot at the spot
T_STAY = 1800        # s either side: stay on the frequency
T_RBN = 900          # s either side: RBN pattern
SLOTS = 1            # 0.1 kHz slots either side of the spot's
STAY_BLOCKS, STAY_SPAN = 4, 600
OWNER_READS = 6      # an owner is read at least this often in the slot...
OWNER_RATIO = 3      # ...and this many times more than the call
RBN_STRONG = 10     # this many other skimmers (of the receiver's continent) spotting a call on its frequency
                    # outweigh a neighbour's signs: two runners can share a frequency (N1QY/HA2KMR, 7045.4)
RUNNER_SKIMMERS = 10  # a real runner, for recall: 10+ skimmers within 0.5 kHz over 5+ minutes

RAW = re.compile(r"^(\d\d):(\d\d):(\d\d) INFO ITILA raw\s+([\d.]+) kHz cost=[\d.]+.*?: '(.*)'$")
SPOT = re.compile(r"^(\d\d):(\d\d):(\d\d) INFO (?:\*\*\* )?SPOT:\s+([\d.]+)(?: kHz)?\s+(\S+)")


def words(text: str) -> list[str]:
    """The words as the Gated Rule reads them: TESTK8GL is TEST K8GL, CQDEW2DON is CQ DE W2DON."""
    return tokens(split_runs(text.upper(), de_rejoin=True))


@functools.lru_cache(maxsize=1 << 20)
def near(a: str, b: str) -> bool:
    """A garbled copy: edit distance 1, or 2 for calls of 5 or more characters."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    lim = 2 if min(la, lb) >= 5 else 1
    if abs(la - lb) > lim:
        return False
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i] + [0] * lb
        for j in range(1, lb + 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (a[i - 1] != b[j - 1]))
        prev = cur
    return prev[lb] <= lim


def signs(ws: list[str]) -> dict[str, list[int]]:
    """call -> [runner signs, caller signs] in one window's words."""
    out: dict[str, list[int]] = collections.defaultdict(lambda: [0, 0])
    for j, _, other in keyword_calls(ws, KEYWORDS):
        if not other:
            out[ws[j]][0] += 1
    for i in range(len(ws) - 1):
        c = ws[i + 1]
        if ws[i] == "TU" and CALL_RE.match(c) and (
                any(_RST_RE.match(w) for w in ws[max(0, i - 4):i]) or (i + 2 < len(ws) and ws[i + 2] in KEYWORDS)):
            out[c][0] += 1                        # 5NN 14 TU CALL, TU CALL TEST
    for j, w in enumerate(ws):
        if not CALL_RE.match(w):
            continue
        if j + 1 < len(ws) and ws[j + 1] == "TEST":
            out[w][0] += 1                        # CALL TEST: a runner ending his CQ
        k = j + 1
        while k < len(ws) and ws[k] == w:
            k += 1
        if (k + 1 < len(ws) and _RST_RE.match(ws[k]) and any(ch.isdigit() for ch in ws[k + 1])
                and not (j >= 1 and ws[j - 1] == "DE")):
            out[w][1] += 1                        # CALL 5NN 14: sent a report
        if j >= 1 and ws[j - 1] == "DE" and j + 1 < len(ws) and _RST_RE.match(ws[j + 1]):
            out[w][1] += 1                        # DE CALL 5NN: sends one
    return dict(out)


def skimmer_continents(data: bytes) -> dict[str, str]:
    """Each RBN node of the archive -> its continent (de_cont: NA, EU, AS ...)."""
    out: dict[str, str] = {}
    z = zipfile.ZipFile(io.BytesIO(data))
    for r in csv.DictReader(io.TextIOWrapper(z.open(z.namelist()[0]), errors="replace")):
        if r.get("callsign"):
            out.setdefault(r["callsign"].upper(), r.get("de_cont") or "")
    return out


def read_rbn(data: bytes, day: str) -> dict[str, list[tuple[float, float, str]]]:
    """call -> [(seconds into the day, kHz, node)], CW spots of every node."""
    d0 = dt.datetime.strptime(day, "%Y%m%d").replace(tzinfo=dt.timezone.utc).timestamp()
    out: dict[str, list[tuple[float, float, str]]] = collections.defaultdict(list)
    z = zipfile.ZipFile(io.BytesIO(data))
    for r in csv.DictReader(io.TextIOWrapper(z.open(z.namelist()[0]), errors="replace")):
        if r.get("tx_mode") != "CW":
            continue
        t = dt.datetime.strptime(r["date"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp() - d0
        out[r["dx"].upper()].append((t, float(r["freq"]), r["callsign"].upper()))
    return out


NAME_START = re.compile(r"_(\d{8})_(\d\d)(\d\d)(\d\d)?Z")


def read_logs(paths: list[Path], day: str | None = None
              ) -> tuple[list[tuple[int, float, str]], list[tuple[int, float, str]]]:
    """(windows, spots) of SparkGap run logs (.log or .gz): (seconds into the UTC day, kHz, text or call).
    A log whose name carries its start in UTC (run_20261128_033734Z.log) may be stamped in local time:
    its first line against that start gives the offset (whole half hours), and its times are moved to UTC,
    across midnight. Lines outside the day are dropped. Without such a name the times are taken as UTC
    and a log stops at its first line of the next day."""
    d0 = dt.datetime.strptime(day, "%Y%m%d").replace(tzinfo=dt.timezone.utc) if day else None
    win, spots = [], []
    for p in paths:
        m0 = NAME_START.search(p.name)
        start = None
        if m0 and d0 is not None:
            sd = dt.datetime.strptime(m0[1], "%Y%m%d").replace(tzinfo=dt.timezone.utc)
            start = (sd - d0).days * 86400 + int(m0[2]) * 3600 + int(m0[3]) * 60 + int(m0[4] or 0)
        prev = base = offset = None
        with (gzip.open(p, "rt", errors="replace") if p.suffix == ".gz" else open(p, errors="replace")) as fh:
            for line in fh:
                m = RAW.match(line) or SPOT.match(line)
                if not m:
                    continue
                t = int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3])
                if prev is not None and t < prev - 3600:
                    if start is None:
                        break                     # UTC log: the next day
                    base += 86400                 # a local log crossed its midnight
                prev = t
                if base is None:
                    base = 0
                    offset = 0 if start is None else round((t - start) / 1800) * 1800
                u = base + t - offset
                if 0 <= u < 86400:
                    (win if m.re is RAW else spots).append((u, float(m[4]), m[5]))
    return win, spots


class Referee:
    def __init__(self, rbn: dict[str, list[tuple[float, float, str]]], windows: list[tuple[int, float, str]],
                 local: set[str] | None = None):
        """local: the skimmers whose spots are evidence (those on the receiver's continent: two stations can
        share a frequency in different parts of the world, each heard only in his own); None: every skimmer."""
        self.rbn = rbn
        self.local = local
        self.win: dict[int, list[tuple[int, dict, frozenset]]] = collections.defaultdict(list)
        seen = set()
        for t, f, text in windows:
            key = (f, t // 30, text)
            if key in seen:                       # the two filter paths often read the same text
                continue
            seen.add(key)
            ws = words(text)
            self.win[round(f * 10)].append((t, signs(ws), frozenset(w for w in ws if CALL_RE.match(w))))
        for v in self.win.values():
            v.sort(key=lambda x: x[0])
        self._t = {k: [x[0] for x in v] for k, v in self.win.items()}
        self.cover = {(t // 600, round(f)) for t, f, _ in windows}

    def covered(self, t: float, f: float) -> bool:
        """Did the logs decode this frequency (within 1 kHz) in this 10 minutes?"""
        b = int(t // 600)
        return any((b, round(f) + d) in self.cover for d in (-1, 0, 1))

    def _near(self, t, f, span):
        b = round(f * 10)
        for k in range(b - SLOTS, b + SLOTS + 1):
            ts = self._t.get(k)
            if ts:
                for x in self.win[k][bisect.bisect_left(ts, t - span):bisect.bisect_right(ts, t + span)]:
                    yield (k,) + x

    def text(self, call: str, t: float, f: float, exclude: tuple[str, ...] = ()) -> tuple[str, dict]:
        tot: dict[str, list[int]] = collections.defaultdict(lambda: [0, 0])
        reads: collections.Counter = collections.Counter()
        at: collections.Counter = collections.Counter()
        rows = list(self._near(t, f, T_SIGNS))
        for k, _, sg, calls in rows:
            reads.update(calls)
            if call in calls:
                at[k] += 1
            for c, (r_, c_) in sg.items():
                tot[c][0] += r_
                tot[c][1] += c_
        read = reads[call]
        slot = at.most_common(1)[0][0] if at else round(f * 10)
        now: collections.Counter = collections.Counter()
        slot_reads: collections.Counter = collections.Counter()
        for k, u, sg, calls in rows:
            if k == slot:
                slot_reads.update(calls)
                if abs(u - t) <= T_NOW:
                    for c, (r_, _) in sg.items():
                        now[c] += r_
        same = {c for c in set(tot) | set(now) if near(c, call)}
        mine = [sum(tot[c][0] for c in same if c in tot), sum(tot[c][1] for c in same if c in tot)]
        own = tot.get(call, [0, 0])
        top = max(((v, c) for c, v in now.items() if c not in same), default=(0, ""))
        alias = max(((tot[c][0], c) for c in same if c != call and c in tot
                     and reads[c] >= 2 * max(read, 1) and c not in call), default=(0, ""))
        cl = {c: sum(v for x, v in slot_reads.items() if x != call and near(x, c))
              for c in slot_reads if c != call and slot_reads[c] >= 2 and not near(c, call)}
        # (a near copy is no rival owner: real_spelling below picks between near spellings; IO4A read once as O4A)
        owner = max(((v, c) for c, v in cl.items()), default=(0, ""))
        blocks = sorted({u // 120 for _, u, _, calls in self._near(t, f, T_STAY) if call in calls})
        stay = len(blocks) >= STAY_BLOCKS and (blocks[-1] - blocks[0]) * 120 >= STAY_SPAN
        d = {"windows": len(rows), "read": read, "runner_signs": mine[0], "caller_signs": mine[1],
             "running_now": top[1], "its_signs": top[0], "owner": owner[1], "copy_of": alias[1],
             "stay_blocks": len(blocks)}
        if read == 0:
            return "unknown", d                   # never read there: no verdict
        real = self.real_spelling(call, t, f, reads, exclude)
        d["real_spelling"] = real
        if real != call:
            return "bust", d                      # a garbled or cut-off copy of the station sending there
        if (owner[0] >= OWNER_READS and owner[0] >= OWNER_RATIO * max(slot_reads[call], 1)
                and slot_reads[owner[1]] >= 2 * max(slot_reads[call], 1)):
            o = owner[1]
            if near(call, o) or call[-2:] == o[-2:] or call[:3] == o[:3]:
                return "bust", d
            # the slot's owner; unless this call has caller signs of its own (DE AE2DX 5NN 5): then those
            d["caller_by"] = "own" if mine[1] >= 2 and mine[1] > mine[0] else "others"
            return "caller", d
        if alias[0] >= 3 and alias[0] >= 3 * max(own[0], 1):
            return "bust", d                      # a garbled copy of the call running there
        if mine[0] >= 3 and mine[0] >= mine[1]:
            return "runner", d
        if mine[1] >= 2 and mine[1] > mine[0]:
            # sent a report, or sent one, read twice at least: one window can misread
            d["caller_by"] = "own"                # sent a report, or sent one: this call's own signs
            return "caller", d
        if top[0] >= 3 and top[0] >= 3 * max(mine[0], 1):
            d["caller_by"] = "own" if mine[1] >= 2 and mine[1] > mine[0] else "others"
            return "caller", d                    # another call was running the slot at that minute
        if mine[0] >= 2 or (stay and mine[1] <= mine[0]):
            return "runner", d
        return "unknown", d

    def _rbn_here(self, call: str, t: float, f: float, exclude: tuple[str, ...]) -> int:
        """Other skimmers that spotted call within 0.5 kHz of f, T_RBN either side."""
        return len({s for u, g, s in self.rbn.get(call, ())
                    if abs(u - t) <= T_RBN and abs(g - f) <= 0.5 and not excluded(s, exclude) and self._heard_here(s)})

    def _heard_here(self, skimmer: str) -> bool:
        return self.local is None or skimmer in self.local

    def real_spelling(self, call: str, t: float, f: float, reads: collections.Counter,
                      exclude: tuple[str, ...] = ()) -> str:
        """Of the near-identical spellings read here (one or two characters off, or a cut-off copy of a
        longer call), the one the station is really sending: the spelling other skimmers spotted most here
        (II2S, not EI2S; W2FU, not M2FU), else the longer of a call and its cut-off copy (K1VUT, not K1V),
        else the one read clearly more often. The call itself when nothing beats it clearly."""
        def clip(short: str, long: str) -> bool:
            return len(long) - len(short) in (1, 2, 3) and (long.startswith(short) or long.endswith(short))
        rivals = [c for c in reads if c != call and "/" not in c and (near(c, call) or clip(call, c))]
        if not rivals:
            return call
        mine = self._rbn_here(call, t, f, exclude)
        best, score = call, mine
        for c in rivals:
            n = self._rbn_here(c, t, f, exclude)
            if n >= 3 and n >= 2 * max(mine, 1) and n > score:
                best, score = c, n                # RBN: other skimmers spot that spelling here
        if best != call:
            return best
        for c in rivals:                          # a cut-off copy of a longer call read here
            if clip(call, c) and reads[c] * 2 >= reads[call] and self._rbn_here(c, t, f, exclude) >= mine:
                return c
        if mine == 0:                             # nothing from RBN: the spelling read clearly more often
            top = max(rivals, key=lambda c: reads[c])
            if reads[top] >= 3 * max(reads[call], 1) and reads[top] >= 4:
                return top
        return call

    def rbn_view(self, call: str, t: float, f: float, exclude: tuple[str, ...] = ()) -> tuple[str, dict]:
        lst = [(u, g, s) for u, g, s in self.rbn.get(call, ())
               if abs(u - t) <= T_RBN and abs(g - f) < 300 and not excluded(s, exclude) and self._heard_here(s)]
        if not lst:
            return "unknown", {"skimmers_here": 0, "freqs": 0}
        here = [(u, s) for u, g, s in lst if abs(g - f) <= 0.5]
        # frequency groups: spots sorted by kHz, a new group where the gap exceeds 0.5 kHz; each group's
        # stay and skimmers. Only groups seen by 2+ skimmers count.
        groups: list[list[tuple[float, float, str]]] = []
        for x in sorted(lst, key=lambda x: x[1]):
            if groups and x[1] - groups[-1][-1][1] <= 0.5:
                groups[-1].append(x)
            else:
                groups.append([x])
        freqs = [(max(u for u, _, _ in g) - min(u for u, _, _ in g), len({s for _, _, s in g}))
                 for g in groups if len({s for _, _, s in g}) >= 2]
        span = (max(u for u, _ in here) - min(u for u, _ in here)) if here else 0
        d = {"skimmers_here": len({s for _, s in here}), "freqs": len(freqs)}
        sk = sorted(n for _, n in freqs)
        if len(freqs) >= 3 and max(st for st, _ in freqs) < 240 and sk[len(sk) // 2] <= 4:
            # searching and pouncing: short stays, a few skimmers each. A runner who moves is spotted by
            # many skimmers on each frequency, in a burst (a skimmer spots a call once in 10 minutes).
            return "caller", d
        if d["skimmers_here"] >= 3 and span >= 300 and len(here) >= 0.8 * len(lst):
            return "runner", d
        return "unknown", d

    def judge(self, call: str, t: float, f: float, exclude: tuple[str, ...] = ()) -> tuple[str, str, str, dict]:
        """(verdict, text view, RBN view, detail)."""
        tv, td = self.text(call, t, f, exclude)
        rv, rd = self.rbn_view(call, t, f, exclude)
        if tv == "caller" and td.get("caller_by") == "others" and rd.get("skimmers_here", 0) >= RBN_STRONG:
            # a caller only because another call signs near it, while RBN_STRONG other skimmers spotted this one
            # right there: a runner beside a neighbour 100 Hz away (DF0CI by OZ5W, LZ1QV by YU5A in CQWW)
            tv = "runner"
            td["overruled"] = "caller by a neighbour's signs, against RBN"
        if tv == "bust" and (rv == "caller" or td.get("real_spelling", call) != call):
            v = "bust"                            # junk either way; a copy of the real spelling, whatever RBN shows
        elif tv == rv:
            v = tv
        elif rv == "unknown":
            v = "lean " + tv
        elif tv == "unknown":
            v = "lean " + rv
        else:
            v = "CHECK"
        return v, tv, rv, {**td, **rd}

    def runners(self, exclude: tuple[str, ...] = ()) -> set[tuple[str, int]]:
        """(call, MHz) of real runners in the covered hours and bands, by RBN alone, without the nodes in
        exclude (the ones being compared: their own spots are no evidence of their recall)."""
        out = set()
        for call, lst in self.rbn.items():
            if "/" in call:
                continue
            lst = [x for x in lst if self.covered(x[0], x[1]) and not excluded(x[2], exclude) and self._heard_here(x[2])]
            for _, f, _ in lst:
                at = [(u, s) for u, g, s in lst if abs(g - f) <= 0.5]
                if len({s for _, s in at}) >= RUNNER_SKIMMERS and max(u for u, _ in at) - min(u for u, _ in at) >= 300:
                    out.add((call, int(f // 1000)))
                    break
        return out


def excluded(node: str, exclude: tuple[str, ...]) -> bool:
    """node is one of exclude: WF8Z-1 by that name, or by its call (WF8Z for every WF8Z node)."""
    return node in exclude or node.split("-")[0] in exclude


def node_spots(rbn, node: str) -> list[tuple[float, float, str, str]]:
    """A node's spots from the archive: WF8Z-1 exactly, or K3LR for every K3LR node."""
    node = node.upper()
    return [(t, f, call, s) for call, lst in rbn.items() for t, f, s in lst
            if s == node or ("-" not in node and s.split("-")[0] == node)]


def tally(ref: Referee, spots, runners) -> dict:
    sp = [x for x in spots if ref.covered(x[0], x[1])]
    v = collections.Counter(ref.judge(c, t, f, exclude=(node,))[0] for t, f, c, node in sp)
    judged = sum(n for k, n in v.items() if k != "unknown")
    got = len(runners & {(c, int(f // 1000)) for _, f, c, _ in sp})
    return {"spots": len(sp), "runners": got, "judged": judged, "runner": v["runner"] + v["lean runner"],
            "caller": v["caller"] + v["lean caller"], "bust": v["bust"] + v["lean bust"], "check": v["CHECK"]}


def load(args) -> tuple[Referee, list]:
    if args.rbn:
        data = Path(args.rbn).read_bytes()
    else:
        data = downloads.fetch(ARCHIVE_URL.format(day=args.day), USER_AGENT, 60.0)
    windows, own = read_logs([Path(p) for p in args.log], args.day)
    if not windows:
        raise SystemExit("no ITILA raw lines in the logs")
    area = getattr(args, "rbn_area", "NA") or "NA"
    local = None if area.lower() == "all" else {s for s, c in skimmer_continents(data).items() if c == area.upper()}
    if local is not None and not local:
        conts = sorted({c for c in skimmer_continents(data).values() if c})
        raise SystemExit(f"--rbn-area {area}: no skimmer of that area in the archive (areas: {', '.join(conts)}, or all)")
    return Referee(read_rbn(data, args.day), windows, local), own


def cmd_compare(args) -> None:
    ref, own = load(args)
    own_node = (args.own_node.upper(),) if getattr(args, "own_node", None) else ()
    compared = tuple(n.upper() for n in args.node) + own_node
    runners = ref.runners(compared)
    print(f"{args.day}: real runners in the hours/bands the logs cover (10+ skimmers other than the nodes "
          f"compared, 5+ min on one frequency): {len(runners)}")
    print(f"{'spotter':12s} {'spots':>6s} {'runners':>8s} {'recall':>7s} {'judged':>7s} | "
          "of judged: runner  caller    bust   CHECK")
    rows = []
    if args.own:
        rows.append((args.own, [(t, f, c, own_node[0] if own_node else "_own") for t, f, c in own]))
    rows += [(n, node_spots(ref.rbn, n)) for n in args.node]
    for name, spots in rows:
        r = tally(ref, spots, runners)
        j = max(r["judged"], 1)
        print(f"{name:12s} {r['spots']:6d} {r['runners']:8d} {100 * r['runners'] / max(len(runners), 1):6.1f}% "
              f"{100 * r['judged'] / max(r['spots'], 1):6.1f}% | {100 * r['runner'] / j:13.1f}% "
              f"{100 * r['caller'] / j:6.2f}% {100 * r['bust'] / j:6.2f}% {100 * r['check'] / j:6.2f}%")


def cmd_explain(args) -> None:
    ref, _ = load(args)
    h, m, s = map(int, args.time.split(":"))
    t, f, call = h * 3600 + m * 60 + s, float(args.khz), args.call.upper()
    v, tv, rv, d = ref.judge(call, t, f)
    print(f"{call} {f:.1f} {args.time}: {v} (text {tv}, rbn {rv})")
    for k, val in d.items():
        print(f"   {k}: {val}")
    windows, _ = read_logs([Path(p) for p in args.log], args.day)
    for u, g, text in sorted(windows):
        if abs(u - t) <= 150 and abs(g - f) <= 0.15:
            print(f"   {u // 3600:02d}:{u % 3600 // 60:02d}:{u % 60:02d} {g:.1f} {text[:150]}")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("compare", "explain"):
        p = sub.add_parser(name)
        p.add_argument("--day", required=True, help="UTC day of the logs, YYYYMMDD")
        p.add_argument("--rbn", help="the day's RBN archive zip (default: fetch it)")
        p.add_argument("--log", action="append", required=True, help="a SparkGap run log (.log or .gz); repeat per band")
        p.add_argument("--rbn-area", default="NA", help="the continent whose skimmers are evidence (the logs' receiver's), "
                       "or 'all'; default NA")
    c = sub.choices["compare"]
    c.add_argument("--node", action="append", default=[], help="an RBN node (WF8Z-1) or a call for all its nodes (K3LR)")
    c.add_argument("--own", help="also judge the logs' own SPOT lines, under this name")
    c.add_argument("--own-node", help="the RBN node those SPOT lines went out as (WF8Z-1): its archive spots "
                   "are left out of their evidence and of the real runners")
    e = sub.choices["explain"]
    e.add_argument("call")
    e.add_argument("time", help="HH:MM:SS")
    e.add_argument("khz")
    args = ap.parse_args(argv)
    (cmd_compare if args.cmd == "compare" else cmd_explain)(args)


if __name__ == "__main__":
    main()
