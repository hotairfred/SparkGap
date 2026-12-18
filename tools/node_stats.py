#!/usr/bin/env python3
"""A node's stats page: how its spots fared on RBN, day by day, as one self-contained HTML file.

From RBN's public daily archives (https://data.reversebeacon.net/rbn_history/YYYYMMDD.zip), the last --days UTC days
(yesterday back): the node's CQ spots, which other skimmers confirmed (the same call within 1 kHz and 10 minutes),
and the ones nobody did, sorted as Node Validation sorts them:

- bust: another skimmer spotted a near call there (one or two characters off) in those 10 minutes;
- caller: a different call within 0.15 kHz was heard by 3 or more skimmers (a caller of that runner, spotted as CQ:
  in contests also a real runner with a neighbour, so read them as leads);
- unique: neither, heard by this node alone.

Also the node's rank by total CW and RTTY spots, worldwide and on its continent, and spots by band and hour. No
connection but the archive downloads; nothing leaves the machine. The page has its data and charts inline (no
script or font from outside), so SparkGap Web can serve it and it opens from disk too.

usage: node_stats.py --config sk_node.json [--days 7] [--out stats.html] [--cache DIR] [--offline]
       node_stats.py --spotter WF8Z-1 ...
"""
from __future__ import annotations

import argparse
import bisect
import gzip
import re
import collections
import csv
import datetime as dt
import html
import io
import json
import os
import sys
import urllib.request
import zipfile
from pathlib import Path

ARCHIVE_URL = "https://data.reversebeacon.net/rbn_history/{day}.zip"
CONFIRM_KHZ, CONFIRM_S = 1.0, 600          # confirmed: the same call by another skimmer this near
CALLER_KHZ, CALLER_SKIMMERS = 0.15, 3      # caller: a different call this near, heard by this many skimmers
BANDS = ["160m", "80m", "60m", "40m", "30m", "20m", "17m", "15m", "12m", "10m", "6m"]
BEACON_MODES = {"BEACON", "NCDXF B"}


def spotter_id(cfg: dict) -> str:
    """The spotter ID RBN's archive keeps (sparkgap.py's _rbn_spotter): callsign plus skimmer_suffix, except "-#"."""
    suffix = cfg.get("skimmer_suffix", "-#") or ""
    return (cfg.get("callsign") or "") + ("" if suffix == "-#" else suffix)


def base(call: str) -> str:
    """The station behind a call: its longest part (W1AW/1 and W1AW, KL7HDS/6 and KL7HDS are one station)."""
    return max(call.split("/"), key=len)


def edits(a: str, b: str) -> int:
    """Levenshtein distance, capped at 3 (only 1 and 2 matter here)."""
    if abs(len(a) - len(b)) > 2:
        return 3
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (a[i - 1] != b[j - 1]))
        prev = cur
    return min(prev[-1], 3)


def fetch(day: str, cache: Path, offline: bool) -> Path | None:
    """The archive of one UTC day (YYYYMMDD), cached; None when it isn't published (or offline and not cached)."""
    p = cache / f"{day}.zip"
    if p.exists() and zipfile.is_zipfile(p):
        return p
    if offline:
        return None
    tmp = cache / f".{day}.{os.getpid()}.part"
    try:
        with urllib.request.urlopen(ARCHIVE_URL.format(day=day), timeout=120) as r, open(tmp, "wb") as o:
            o.write(r.read())
        if not zipfile.is_zipfile(tmp):
            tmp.unlink(missing_ok=True)
            return None
        tmp.replace(p)
        return p
    except OSError:
        tmp.unlink(missing_ok=True)
        return None


def rows(path: Path):
    with zipfile.ZipFile(path) as z:
        for r in csv.DictReader(io.TextIOWrapper(z.open(z.namelist()[0]), errors="replace")):
            yield r


def secs(stamp: str) -> int | None:
    try:
        return int(stamp[11:13]) * 3600 + int(stamp[14:16]) * 60 + int(stamp[17:19])
    except (ValueError, IndexError):
        return None


def score_day(path: Path, node: str) -> dict:
    """One archive day: the node's CQ spots judged, its rank, and its spots by band and hour."""
    mine = []                                    # (t, kHz, call, band) of the node's CQ spots
    others = collections.defaultdict(list)       # call -> sorted [(t, kHz, skimmer)] of everyone else's
    near = collections.defaultdict(list)         # 100 Hz slot -> [(t, kHz, call, skimmer)] of everyone else's
    totals = collections.Counter()               # skimmer -> CW and RTTY spots (W3RGA's ranking)
    cont = {}
    beacons = 0
    for r in rows(path):
        mode, tx = r.get("mode") or "", r.get("tx_mode") or ""
        if tx not in ("CW", "RTTY"):
            continue
        sk = r.get("callsign") or ""
        totals[sk] += 1
        cont.setdefault(sk, r.get("de_cont") or "")
        if tx != "CW":
            continue
        t = secs(r.get("date") or "")
        try:
            f = float(r.get("freq") or "")
        except ValueError:
            continue
        call = r.get("dx") or ""
        if t is None or not call:
            continue
        if sk == node:
            if mode in BEACON_MODES:
                beacons += 1
            elif mode == "CQ":
                mine.append((t, f, call, r.get("band") or ""))
            continue
        others[base(call)].append((t, f, sk))         # confirmed by the same base call, as Node Validation
        near[round(f * 10)].append((t, f, call, sk))
    for v in others.values():
        v.sort()
    day_skimmers = {c: len({sk for _, _, sk in v}) for c, v in others.items()}   # who heard a call that day
    times = {c: [x[0] for x in v] for c, v in others.items()}

    def confirmers(t, f, call):
        call = base(call)
        v = others.get(call, [])
        lo = bisect.bisect_left(times.get(call, []), t - CONFIRM_S)
        return {sk for tt, ff, sk in v[lo:] if tt <= t + CONFIRM_S and abs(ff - f) <= CONFIRM_KHZ} if v else set()

    def around(t, f, khz):
        k0, n = round(f * 10), int(khz * 10) + 1
        for k in range(k0 - n, k0 + n + 1):
            for tt, ff, c, sk in near.get(k, ()):
                if abs(tt - t) <= CONFIRM_S and abs(ff - f) <= khz:
                    yield c, sk

    confirmed, issues, unique = 0, [], []
    by_hour = collections.Counter()
    for t, f, call, band in mine:
        by_hour[(band, t // 3600)] += 1
        if confirmers(t, f, call):
            confirmed += 1
            continue
        busts = collections.defaultdict(set)
        for c, sk in around(t, f, CONFIRM_KHZ):
            if base(c) != base(call) and edits(c, call) <= 2:
                busts[c].add(sk)
        hh = f"{t // 3600:02d}:{t % 3600 // 60:02d}"
        # a near call spotted there by two or more, or one well heard that day while nobody else had ours all day
        busts = {c: sks for c, sks in busts.items()
                 if len(sks) >= 2 or (day_skimmers.get(base(c), 0) >= 3 and not day_skimmers.get(base(call)))}
        if busts:
            c, sks = max(busts.items(), key=lambda kv: len(kv[1]))
            issues.append({"t": hh, "khz": f, "call": call, "kind": "bust",
                           "why": f"{c} spotted there by {len(sks)} skimmer{'s' * (len(sks) != 1)} "
                                  f"({day_skimmers.get(base(c), 0)} that day)"})
            continue
        runners = collections.defaultdict(set)
        for c, sk in around(t, f, CALLER_KHZ):
            if base(c) != base(call):
                runners[c].add(sk)
        c, sks = max(runners.items(), key=lambda kv: len(kv[1]), default=("", set()))
        if len(sks) >= CALLER_SKIMMERS:
            issues.append({"t": hh, "khz": f, "call": call, "kind": "caller",
                           "why": f"{c} within {CALLER_KHZ} kHz, heard by {len(sks)} skimmers"})
        else:
            unique.append({"t": hh, "khz": f, "call": call})
    order = [s for s, _ in totals.most_common()]
    my_cont = cont.get(node, "")
    cont_order = [s for s in order if cont.get(s) == my_cont]
    return {
        "spots": len(mine), "confirmed": confirmed, "beacons": beacons,
        "busts": sum(1 for i in issues if i["kind"] == "bust"),
        "callers": sum(1 for i in issues if i["kind"] == "caller"), "unique": len(unique),
        "total": totals.get(node, 0), "rank": order.index(node) + 1 if node in totals else None,
        "of": len(order), "cont": my_cont,
        "cont_rank": cont_order.index(node) + 1 if node in cont_order else None, "cont_of": len(cont_order),
        "issues": sorted(issues, key=lambda i: i["t"]), "unique_calls": sorted(unique, key=lambda u: u["t"]),
        "hourly": {b: [by_hour.get((b, h), 0) for h in range(24)] for b in BANDS
                   if any(by_hour.get((b, h)) for h in range(24))},
    }


TEXT_BEFORE_S, TEXT_AFTER_S, TEXT_KHZ, TEXT_LINES = 180, 30, 0.4, 8
RAW = re.compile(r"^(\d\d):(\d\d):(\d\d)\S* INFO (ITILA|DCW4) raw\s+([\d.]+) kHz[^:]*: '(.*)'$")


def attach_text(log: Path, items: list[dict], prev: Path | None = None) -> int:
    """The node's decoded text behind each item (a spot of the log's UTC day, its "t" HH:MM and "khz"): both
    decoders' lines from TEXT_BEFORE_S before to TEXT_AFTER_S after, within TEXT_KHZ, as "text". Returns how many
    items got some. The log is SparkGap's own (plain or .gz) for that day, its times UTC; prev, the day before's,
    gives the minutes its rotation left there (WF8Z-1 rotates at 00:05Z: 00:00-00:05 are at the end of prev). Text
    with no line at or before the spot's minute isn't the spot's (a 00:04Z spot read in a log starting 00:05): dropped."""
    if not items:
        return 0
    slots = collections.defaultdict(list)
    for it in items:
        it["text"] = []
        t = int(it["t"][:2]) * 3600 + int(it["t"][3:5]) * 60
        for k in range(round(it["khz"] * 10) - 4, round(it["khz"] * 10) + 5):
            slots[k].append((t, it))
    def lines(path: Path, after_midnight: bool):
        """(time, match) of a log's raw lines: the day's own, or (after_midnight) only those past its midnight."""
        opener = gzip.open if path.suffix == ".gz" else open
        last, wrapped = None, False
        with opener(path, "rt", errors="replace") as f:
            for line in f:
                m = RAW.match(line.rstrip("\n"))
                if not m:
                    continue
                t = int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3])
                if last is not None and t < last - 3600:
                    wrapped = True
                    if not after_midnight:
                        return                         # the log ran on past midnight into the next day
                last = t
                if wrapped == after_midnight:
                    yield t, m

    sources = ([lines(prev, True)] if prev else []) + [lines(log, False)]
    for t, m in (x for src in sources for x in src):
        khz = float(m[5])
        for t0, it in slots.get(round(khz * 10), ()):
            # a spot's minute is t0..t0+59: its text from TEXT_BEFORE_S before that minute to TEXT_AFTER_S after
            if (t0 - TEXT_BEFORE_S <= t <= t0 + 59 + TEXT_AFTER_S and abs(khz - it["khz"]) <= TEXT_KHZ
                    and len(it["text"]) < 400):
                it["text"].append(f"{m[1]}:{m[2]}:{m[3]} {m[4]:5s} {khz:8.1f}  {m[6][:110]}")
    for it in items:
        t0 = int(it["t"][:2]) * 3600 + int(it["t"][3:5]) * 60
        when = lambda x: int(x[:2]) * 3600 + int(x[3:5]) * 60 + int(x[6:8])      # noqa: E731
        txt = [x for x in it["text"] if when(x) <= t0 + 59 + TEXT_AFTER_S]
        if not any(when(x) <= t0 + 59 for x in txt):
            it["text"] = []                            # nothing leads to the spot: not its text
            continue
        stn = base(it["call"])                         # the lines that read the call first, then the nearest ones
        hits = [x for x in txt if stn in x[25:]][-(TEXT_LINES - 2):]
        rest = sorted((x for x in txt if x not in hits), key=lambda x: abs(when(x) - (t0 + 30)))
        it["text"] = sorted(hits + rest[:TEXT_LINES - len(hits)], key=when)
    return sum(1 for it in items if it["text"])


def build(node: str, days: int, cache: Path, offline: bool, today: dt.date | None = None) -> dict:
    today = today or dt.datetime.now(dt.timezone.utc).date()
    out = {"node": node, "made": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), "days": []}
    for back in range(days, 0, -1):
        day = today - dt.timedelta(days=back)
        p = fetch(day.strftime("%Y%m%d"), cache, offline)
        if p is None:
            continue
        d = score_day(p, node)
        d["day"] = day.isoformat()
        out["days"].append(d)
    return out


def prune(cache: Path, days: int, today: dt.date | None = None) -> None:
    """The default cache keeps the days in use and a few more; a --cache folder of the user's is never pruned."""
    today = today or dt.datetime.now(dt.timezone.utc).date()
    keep = {(today - dt.timedelta(days=b)).strftime("%Y%m%d") for b in range(0, days + 3)}
    for old in cache.glob("2*.zip"):
        if old.stem not in keep:
            old.unlink(missing_ok=True)


CSS = """
:root{--bg:#f7f6f2;--card:#fff;--ink:#1d1d1b;--mute:#6b6a64;--line:#e3e1da;--ok:#2f6f5e;--uniq:#9db8ae;
--bust:#b3412f;--caller:#c98a1b;--heat:47,111,94}
@media (prefers-color-scheme:dark){:root{--bg:#151614;--card:#1e201d;--ink:#e9e8e3;--mute:#9b9a93;--line:#30322e;
--ok:#5fb39a;--uniq:#3e5a51;--bust:#e2765f;--caller:#e0ad4c;--heat:95,179,154}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1060px;margin:0 auto;padding:20px 16px 40px}h1{font-size:22px;margin:0 0 2px}
.sub{color:var(--mute);font-size:13px;margin-bottom:18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin:0 0 16px}
.card h2{font-size:15px;margin:0 0 4px}.card p.note{color:var(--mute);font-size:13px;margin:0 0 12px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:16px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.tile .k{color:var(--mute);font-size:12px;text-transform:uppercase;letter-spacing:.04em}
.tile .v{font-size:26px;font-weight:650;font-variant-numeric:tabular-nums}.tile .s{color:var(--mute);font-size:12px}
table{border-collapse:collapse;width:100%;font-size:13px;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:5px 8px;border-bottom:1px solid var(--line)}th{color:var(--mute);font-weight:600}
td.n,th.n{text-align:right}.tag{font-size:11px;padding:1px 6px;border-radius:9px;color:#fff}
.tag.bust{background:var(--bust)}.tag.caller{background:var(--caller)}
.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:12px;color:var(--mute);margin:8px 0 0}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px;vertical-align:-1px}
.scroll{overflow-x:auto}.nt{color:var(--mute);font-size:12px;margin-top:3px}details summary{cursor:pointer;color:var(--mute);font-size:12px;margin-top:3px}
details pre{margin:6px 0 2px;padding:8px;background:var(--bg);border:1px solid var(--line);border-radius:6px;
font:12px/1.4 ui-monospace,Menlo,Consolas,monospace;white-space:pre;overflow-x:auto;max-width:680px}svg{display:block;max-width:100%;height:auto}svg text{fill:var(--mute);font-size:11px}
"""


def _pct(n: int, d: int) -> str:
    return f"{100 * n / d:.1f}%" if d else "–"


def _days_chart(days: list[dict]) -> str:
    """Stacked bars per day: confirmed, unique, callers, busts."""
    w, h, pad, top = 720, 220, 40, 10
    peak = max((d["spots"] for d in days), default=1) or 1
    bw = (w - pad - 10) / max(len(days), 1)
    out = [f'<svg viewBox="0 0 {w} {h + 30}" role="img" aria-label="spots per day">']
    for frac in (0.5, 1.0):
        y = top + h - h * frac
        out.append(f'<line x1="{pad}" x2="{w}" y1="{y:.0f}" y2="{y:.0f}" stroke="var(--line)"/>'
                   f'<text x="{pad - 6}" y="{y + 4:.0f}" text-anchor="end">{int(peak * frac)}</text>')
    for i, d in enumerate(days):
        x, y = pad + i * bw + bw * 0.15, top + h
        for key, col in (("confirmed", "--ok"), ("unique", "--uniq"), ("callers", "--caller"), ("busts", "--bust")):
            hh = h * d[key] / peak
            if hh > 0:
                y -= hh
                out.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw * 0.7:.1f}" height="{hh:.1f}" '
                           f'fill="var({col})"><title>{d["day"]} {key}: {d[key]}</title></rect>')
        out.append(f'<text x="{x + bw * 0.35:.1f}" y="{top + h + 16}" text-anchor="middle">{d["day"][5:]}</text>')
    out.append("</svg>")
    return "".join(out)


def _heat(hourly: dict) -> str:
    """Bands by UTC hour, the node's CQ spots, darker for more."""
    if not hourly:
        return "<p class='note'>No spots.</p>"
    peak = max(max(v) for v in hourly.values()) or 1
    cw, ch, left = 26, 22, 48
    rows = list(hourly.items())
    out = [f'<svg viewBox="0 0 {left + 24 * cw} {len(rows) * ch + 22}" role="img" aria-label="spots by band and hour">']
    for r, (band, v) in enumerate(rows):
        out.append(f'<text x="{left - 8}" y="{r * ch + 15}" text-anchor="end">{band}</text>')
        for hr, n in enumerate(v):
            a = 0.08 + 0.92 * n / peak if n else 0.04
            out.append(f'<rect x="{left + hr * cw + 1}" y="{r * ch + 1}" width="{cw - 2}" height="{ch - 2}" rx="3" '
                       f'fill="rgba(var(--heat),{a:.2f})"><title>{band} {hr:02d}Z: {n}</title></rect>')
    for hr in range(0, 24, 3):
        out.append(f'<text x="{left + hr * cw + cw / 2}" y="{len(rows) * ch + 16}" text-anchor="middle">{hr:02d}Z</text>')
    out.append("</svg>")
    return "".join(out)


def render(data: dict) -> str:
    """The whole page, static HTML and SVG: no script, no outside file (SparkGap Web's content policy)."""
    e = html.escape
    days = data["days"]
    d = days[-1]
    junk = d["busts"] + d["callers"]
    tiles = [
        ("CQ spots", f"{d['spots']:,}", f"{d['day']} · beacons apart ({d['beacons']})"),
        ("Confirmed", _pct(d["confirmed"], d["spots"]), "another skimmer, 1 kHz, 10 min"),
        ("Potential junk", _pct(junk, d["spots"]), f"{d['busts']} busts · {d['callers']} callers"),
        ("Unique", f"{d['unique']}", "heard here alone"),
        ("Rank", f"{d['rank'] or '–'}", f"of {d['of']} skimmers (CW+RTTY spots)"),
        (f"Rank in {e(d['cont'] or '?')}", f"{d['cont_rank'] or '–'}", f"of {d['cont_of']}"),
    ]
    rows = "".join(
        f"<tr><td>{x['day']}</td><td class=n>{x['spots']:,}</td><td class=n>{_pct(x['confirmed'], x['spots'])}</td>"
        f"<td class=n>{_pct(x['busts'] + x['callers'], x['spots'])}</td><td class=n>{x['busts']}</td>"
        f"<td class=n>{x['callers']}</td><td class=n>{x['unique']}</td><td class=n>{x['rank'] or '–'}</td>"
        f"<td class=n>{x['cont_rank'] or '–'}</td></tr>" for x in reversed(days))
    def text(x):                                       # the decoded text behind a spot, folded (no script)
        t = x.get("text")
        if "text" not in x:
            return ""
        return (f"<details><summary>decoded text</summary><pre>{e(chr(10).join(t))}</pre></details>"
                if t else "<div class='nt'>no decoded text for it in the log given</div>")
    issues = "".join(
        f"<tr><td>{i['t']}Z</td><td class=n>{i['khz']:.1f}</td><td>{e(i['call'])}</td>"
        f"<td><span class='tag {i['kind']}'>{i['kind']}</span></td><td>{e(i['why'])}{text(i)}</td></tr>"
        for i in d["issues"])
    uniq = "".join(f"<tr><td>{u['t']}Z</td><td class=n>{u['khz']:.1f}</td><td>{e(u['call'])}</td><td>{text(u)}</td></tr>"
                   for u in d["unique_calls"]) or "<tr><td colspan=4>none</td></tr>"
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(data['node'])} on RBN</title>
<style>{CSS}</style></head><body><main>
<h1>{e(data['node'])} on RBN</h1>
<div class="sub">From RBN's daily archives, {days[0]['day']} to {d['day']} (UTC). Made {e(data['made'])}.</div>
<div class="tiles">{"".join(f"<div class='tile'><div class='k'>{k}</div><div class='v'>{v}</div><div class='s'>{s}</div></div>" for k, v, s in tiles)}</div>
<div class="card"><h2>Spots per day</h2><p class="note">The node's CQ spots as RBN received them. Confirmed:
another skimmer spotted the same call within 1 kHz and 10 minutes.</p><div class="scroll">{_days_chart(days)}</div>
<div class="legend"><span><i style="background:var(--ok)"></i>confirmed</span><span><i style="background:var(--uniq)"></i>unique</span>
<span><i style="background:var(--caller)"></i>caller?</span><span><i style="background:var(--bust)"></i>bust?</span></div></div>
<div class="card"><h2>By band and hour, {d['day']}</h2><p class="note">CQ spots per UTC hour.</p>
<div class="scroll">{_heat(d['hourly'])}</div></div>
<div class="card"><h2>Potential issues, {d['day']}</h2><p class="note">Leads, not verdicts: a bust had a near call
spotted there by others; a caller had a different call within 0.15 kHz heard by 3 or more skimmers, which in a
contest can also be a real runner with a neighbour. Check the decoded text before acting.</p>
<div class="scroll"><table><tr><th>UTC</th><th class=n>kHz</th><th>Call</th><th>Kind</th><th>Evidence</th></tr>
{issues or "<tr><td colspan=5>none</td></tr>"}</table></div></div>
<div class="card"><h2>Heard here alone, {d['day']}</h2><p class="note">Spots no other skimmer confirmed and no
check flagged: weak or rare stations, or a call misread in a way nobody else shared.</p>
<div class="scroll"><table><tr><th>UTC</th><th class=n>kHz</th><th>Call</th><th></th></tr>{uniq}</table></div></div>
<div class="card"><h2>Day by day</h2><div class="scroll"><table><tr><th>UTC day</th><th class=n>CQ spots</th>
<th class=n>Confirmed</th><th class=n>Junk?</th><th class=n>Busts</th><th class=n>Callers</th><th class=n>Unique</th>
<th class=n>Rank</th><th class=n>{e(d['cont'] or 'Cont.')}</th></tr>{rows}</table></div></div>
</main></body></html>"""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="A node's stats page from RBN's daily archives.")
    who = ap.add_mutually_exclusive_group(required=True)
    who.add_argument("--config", type=Path, help="the node's SparkGap config (its callsign and skimmer_suffix)")
    who.add_argument("--spotter", help="the spotter ID as RBN's archive has it, e.g. WF8Z-1")
    ap.add_argument("--days", type=int, default=7, help="UTC days, yesterday back (default 7)")
    ap.add_argument("--out", type=Path, default=Path(__file__).resolve().parent.parent.parent / "stats" / "index.html",
                    help="the page written (default: stats/index.html in the run folder, which SparkGap Web serves at /stats/)")
    ap.add_argument("--cache", type=Path, help="where the archives are kept (default ~/.cache/sparkgap/rbn_archive)")
    ap.add_argument("--offline", action="store_true", help="use only cached archives, fetch none")
    ap.add_argument("--json", type=Path, help="also write the data as JSON here")
    ap.add_argument("--log", type=Path, help="the node's SparkGap log of the last day (UTC times, plain or .gz): "
                    "its decoded text is shown under each flagged and unique spot")
    ap.add_argument("--log-prev", type=Path, help="the log before it, for the minutes its rotation left there")
    a = ap.parse_args(argv)
    node = a.spotter or spotter_id(json.loads(a.config.read_text()))
    if not node:
        ap.error("no spotter ID: the config has no callsign")
    cache = a.cache or Path.home() / ".cache" / "sparkgap" / "rbn_archive"
    cache.mkdir(parents=True, exist_ok=True)
    data = build(node, a.days, cache, a.offline)
    if a.cache is None:
        prune(cache, a.days)
    if not data["days"]:
        print(f"no archive days for {node} (offline, or none published yet)", file=sys.stderr)
        return 1
    if a.log:
        last = data["days"][-1]
        n = attach_text(a.log, last["issues"] + last["unique_calls"], a.log_prev)
        print(f"decoded text for {n} of {len(last['issues']) + len(last['unique_calls'])} spots from {a.log}")
    a.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = a.out.with_name(f".{a.out.name}.{os.getpid()}")
    tmp.write_text(render(data))
    tmp.replace(a.out)
    if a.json:
        a.json.write_text(json.dumps(data, indent=1))
    last = data["days"][-1]
    print(f"{node}: {len(data['days'])} days, last {last['day']}: {last['spots']} CQ spots, "
          f"{last['confirmed']} confirmed, rank {last['rank']} of {last['of']} -> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
