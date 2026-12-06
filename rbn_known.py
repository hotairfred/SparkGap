"""Known calls from the RBN daily archives, for spot_validation_calls: "rbn".

A call is known when, on any of the last `days` days, MIN_SKIMMERS or more other skimmers spotted it
in CW. The archives (https://data.reversebeacon.net/rbn_history/YYYYMMDD.zip) are public files and
need no login. Our own spotter's spots never count, so a call we bust cannot vouch for itself,
and an operator's nodes (W1NT-2, W1NT-6) count as one skimmer.
Each day is reduced to call counts once and cached; a day not yet published is tried at the next
start. Downloads are spaced FETCH_PAUSE_S apart, so a first start with a long window takes a while
(365 days: about an hour); run it alone first: python rbn_known.py --callsign WX7V --days 365
"""

import argparse
import contextlib
import csv
import io
import logging
import re
import time
import urllib.error
import zipfile
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import downloads

ARCHIVE_URL = "https://data.reversebeacon.net/rbn_history/{day}.zip"
DAYS = 7                      # default days of archives a call can be known from (rbn_known_days)
MIN_SKIMMERS = 10             # distinct other skimmers on one day
BUST_RATIO = 5                # drop_busts: a look-alike with this many times the skimmers that day
KEEP_DAYS = 30                # cached days older than this (and than the window) are deleted
FETCH_TIMEOUT_S = 30.0
FETCH_PAUSE_S = 10.0          # between downloads: polite to RBN
USER_AGENT = "SparkGap rbn_known"
CACHE_VERSION = 2             # in cached day names; 2: nodes of one operator count once

log = logging.getLogger("sparkgap")


def base_call(call: str) -> str:
    """The operator's call in a portable call: the longest part (PJ2/AG3I, AG3I/P -> AG3I)."""
    return max(call.upper().split("/"), key=len)


def spotter(call: str) -> str:
    """The operator behind a skimmer node: WF8Z-2, WF8Z-# and WX7V/5 -> WF8Z, WF8Z, WX7V."""
    return base_call(re.sub(r"-(\d+|#)$", "", call.strip()))


def day_counts(spots: Iterable[tuple[str, str]], own_call: str) -> Counter[str]:
    """Distinct skimmer operators per spotted base call in one day's CW (skimmer, dx) spots, our own
    left out. Each name is worked out once: a contest day has 8 million rows (a Pi took 215 s)."""
    own = spotter(own_call) if own_call else None
    ops: dict[str, str] = {}
    skimmers: dict[str, set[str]] = {}
    for call, dx in spots:
        op = ops.get(call)
        if op is None:
            op = ops[call] = spotter(call)
        if op != own:
            skimmers.setdefault(dx, set()).add(op)
    based: dict[str, set[str]] = {}
    for dx, by in skimmers.items():
        based.setdefault(base_call(dx), set()).update(by)
    return Counter({c: len(by) for c, by in based.items()})


def read_archive(data: bytes) -> Iterable[tuple[str, str]]:
    """The CW (skimmer, dx) spots of one RBN daily archive zip (one CSV inside)."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        name = next(n for n in z.namelist() if n.endswith(".csv"))
        with z.open(name) as f:
            rows = csv.reader(io.TextIOWrapper(f, encoding="utf-8", errors="replace"))
            header = next(rows, [])
            call, dx, mode = (header.index(k) for k in ("callsign", "dx", "tx_mode"))
            last = max(call, dx, mode)
            for r in rows:                           # the last line is a row count, not a spot
                if len(r) > last and r[mode] == "CW" and r[call] and r[dx]:
                    yield r[call], r[dx]


BEACON_MODES = frozenset({"BEACON", "NCDXF B"})   # the archive's mode column for a beacon spot
BEACON_MIN_SKIMMERS = 3      # a beacon heard by this many other skimmers on a day is placed
SEEN_FILE = "bcn_seen.csv"   # the beacons placed from the archives, kHz,CALL as RBN's bcn.csv


def day_beacons(data: bytes, own_call: str) -> dict[str, float]:
    """The beacons of one RBN daily archive: each base call spotted as a beacon (BEACON, NCDXF B) by
    BEACON_MIN_SKIMMERS or more skimmers other than the node's own, at the median kHz of its spots (one per
    band: a beacon on two bands gets two, keyed CALL@band)."""
    own = spotter(own_call) if own_call else ""
    spots: dict[tuple[str, str], list[float]] = {}
    who: dict[tuple[str, str], set[str]] = {}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        name = next(n for n in z.namelist() if n.endswith(".csv"))
        with z.open(name) as f:
            rows = csv.reader(io.TextIOWrapper(f, encoding="utf-8", errors="replace"))
            header = next(rows, [])
            try:
                call, dx, mode, khz, band = (header.index(k) for k in ("callsign", "dx", "mode", "freq", "band"))
            except ValueError:
                return {}
            last = max(call, dx, mode, khz, band)
            for r in rows:
                if len(r) <= last or r[mode] not in BEACON_MODES or spotter(r[call]) == own:
                    continue
                try:
                    k = (base_call(r[dx].upper()), r[band])
                    spots.setdefault(k, []).append(float(r[khz]))
                except ValueError:
                    continue
                who.setdefault(k, set()).add(r[call])
    out = {}
    for (c, b), fs in spots.items():
        if len(who[(c, b)]) >= BEACON_MIN_SKIMMERS:
            fs.sort()
            out[f"{c}@{b}"] = round(fs[len(fs) // 2], 1)
    return out


def _one_edit(a: str, b: str) -> bool:
    """a and b differ by one substitution, insertion or deletion."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b, strict=True)) == 1
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def busts(counts: Counter[str], min_skimmers: int = MIN_SKIMMERS) -> set[str]:
    """The calls of one day that reach min_skimmers only as a bust many skimmers share: a look-alike with
    BUST_RATIO times their skimmers was spotted that day, and they are that call with a word glued on
    (K5MVSS beside K5MV in Sweepstakes: K5MV SS) or one edit from it (AA3N, AA3T beside AA3B)."""
    by_start: dict[str, list[str]] = {}
    for c in counts:
        by_start.setdefault(c[:3], []).append(c)
    out = set()
    for x, n in counts.items():
        if n < min_skimmers:
            continue
        for y in by_start[x[:3]]:
            if y != x and counts[y] >= BUST_RATIO * n and (
                    (x.startswith(y) and 1 <= len(x) - len(y) <= 3 and x[len(y):].isalpha()) or _one_edit(x, y)):
                out.add(x)
                break
    return out


def known_calls(days: Iterable[Counter[str]], min_skimmers: int = MIN_SKIMMERS, drop_busts: bool = False,
                keep: Callable[[str], bool] | None = None) -> set[str]:
    """Calls with min_skimmers or more distinct skimmers on at least one of the days. drop_busts: a day
    where the call is one of busts() does not count, unless keep(call) (a call list vouches for it)."""
    known = set()
    for counts in days:
        drop = busts(counts, min_skimmers) if drop_busts else set()
        known |= {c for c, n in counts.items() if n >= min_skimmers and (c not in drop or (keep and keep(c)))}
    return known


def skimmer_counts(cache_dir: Path, own_call: str, days: int = DAYS, today: date | None = None) -> Counter[str]:
    """Each call's distinct skimmers on its best day of the last days cached (yesterday back), as refresh()
    left them; nothing is fetched. For spot_rule_clip_busts."""
    today = today or datetime.now(timezone.utc).date()
    tag = spotter(own_call) if own_call else "ALL"
    best: Counter[str] = Counter()
    for back in range(1, days + 1):
        path = cache_dir / f"{today - timedelta(days=back):%Y%m%d}_{tag}_v{CACHE_VERSION}.calls"
        counts = _load(path) if path.exists() else None
        for c, n in (counts or {}).items():
            best[c] = max(best[c], n)
    return best


def _fetch(day: date) -> bytes:
    return downloads.fetch(ARCHIVE_URL.format(day=f"{day:%Y%m%d}"), USER_AGENT, FETCH_TIMEOUT_S)


def _load(path: Path) -> Counter[str] | None:
    """One cached day, or None when the file is damaged (it is then fetched again)."""
    counts: Counter[str] = Counter()
    try:
        for line in path.read_text().splitlines():
            call, n = line.split("\t")
            counts[call] = int(n)
    except (OSError, ValueError):
        return None
    return counts


def _write(path: Path, text: str) -> None:
    """Write through a temp file of this writer's own: copies sharing the cache never collide."""
    downloads.write_atomic(path, text.encode())


def refresh(cache_dir: Path, own_call: str, days: int = DAYS, today: date | None = None,
            fetch: Callable[[date], bytes] = _fetch,
            sleep: Callable[[float], None] = time.sleep, drop_busts: bool = False,
            keep: Callable[[str], bool] | None = None, beacons: bool = True) -> set[str]:
    """Fetch any missing day of the last DAYS (yesterday back); write and return the known calls.
    drop_busts, keep: see known_calls(). beacons: also place each day's beacons (bcn_seen.csv, for
    spot_rule_beacons), fetching a day cached without them once more; off, none of that."""
    today = today or datetime.now(timezone.utc).date()
    cache_dir.mkdir(parents=True, exist_ok=True)
    tag = spotter(own_call) if own_call else "ALL"
    counted: list[Counter[str]] = []
    have: list[date] = []
    offline = False
    fetched = 0
    error = None                                 # the last failed day, for downloads.json
    for back in range(1, days + 1):
        day = today - timedelta(days=back)
        path = cache_dir / f"{day:%Y%m%d}_{tag}_v{CACHE_VERSION}.calls"
        counts = _load(path) if path.exists() else None
        if beacons and counts is not None and not path.with_suffix(".bcn").exists() and not offline:
            # a day cached before the beacons were kept (12-2026): its archive once more, for them alone
            if fetched:
                sleep(FETCH_PAUSE_S)
            fetched += 1
            with contextlib.suppress(Exception):
                bcn = day_beacons(fetch(day), own_call)
                _write(path.with_suffix(".bcn"), "".join(f"{f:.1f},{c.split('@')[0]}\n" for c, f in sorted(bcn.items())))
        if counts is None:
            if offline:
                continue
            if fetched:
                sleep(FETCH_PAUSE_S)
            fetched += 1
            try:
                data = fetch(day)
                counts = day_counts(read_archive(data), own_call)
                with contextlib.suppress(Exception):     # the beacons are extra: a bad read never costs the calls
                    if not beacons:
                        raise LookupError
                    bcn = day_beacons(data, own_call)
                    _write(path.with_suffix(".bcn"), "".join(f"{f:.1f},{c.split('@')[0]}\n" for c, f in sorted(bcn.items())))
            except urllib.error.HTTPError as e:
                if e.code == 404:                    # not published yet
                    log.warning("rbn_known: no archive for %s (%s)", day, e)
                    continue
                error = f"{day}: {e}"
                log.warning("rbn_known: archive for %s refused (%s); using the cache only", day, e)
                offline = True                       # RBN refusing: no more tries this start
                continue
            except OSError as e:
                error = f"{day}: {e}"
                log.warning("rbn_known: no archive for %s (%s); using the cache only", day, e)
                offline = True                       # one network failure: no more tries this start
                continue
            except Exception as e:                   # truncated or damaged download
                error = f"{day}: {e!r}"
                log.warning("rbn_known: unreadable archive for %s (%r)", day, e)
                continue
            _write(path, "".join(f"{c}\t{n}\n" for c, n in sorted(counts.items())))
        counted.append(counts)
        have.append(day)
    seen: set[str] = set()
    for day in have:
        with contextlib.suppress(OSError):
            seen.update(ln for ln in (cache_dir / f"{day:%Y%m%d}_{tag}_v{CACHE_VERSION}.bcn").read_text().splitlines() if ln)
    if seen and beacons:
        _write(cache_dir / SEEN_FILE, "".join(f"{ln}\n" for ln in sorted(seen)))
    for old in [*cache_dir.glob("*.calls"), *cache_dir.glob("*.bcn")]:
        stamp = old.name[:8]
        try:
            kept_for = timedelta(days=max(KEEP_DAYS, days))
            if datetime.strptime(stamp, "%Y%m%d").date() < today - kept_for:
                old.unlink()
        except ValueError:
            continue
    known = known_calls(counted, drop_busts=drop_busts, keep=keep)
    span = f"{min(have):%Y-%m-%d} to {max(have):%Y-%m-%d}" if have else "none"
    dropped = len(known_calls(counted)) - len(known) if drop_busts else 0
    listed = cache_dir / ("rbn_known_nobusts.txt" if drop_busts else "rbn_known.txt")
    _write(listed,
        f"# RBN known calls: {MIN_SKIMMERS}+ skimmers on one day, {span}, "
        f"own spotter {tag} left out" + (f", {dropped} shared busts dropped" if drop_busts else "") + "\n"
        + "".join(f"{c}\n" for c in sorted(known)))
    log.info("rbn_known: %d known calls from %d days (%s)%s", len(known), len(have), span,
             f", {dropped} shared busts dropped (rbn_known_drop_busts)" if drop_busts else "")
    downloads.note(listed, ARCHIVE_URL.format(day="YYYYMMDD"), len(known), "calls", error)
    return known


def main() -> None:
    p = argparse.ArgumentParser(description="Refresh the RBN known-calls cache.")
    p.add_argument("--cache-dir", type=Path, default=Path("rbn_known"))
    p.add_argument("--callsign", default="", help="our spotter call, left out of the counts")
    p.add_argument("--days", type=int, default=DAYS, help="days of archives (rbn_known_days)")
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    print(len(refresh(a.cache_dir, a.callsign, a.days)))


if __name__ == "__main__":
    main()
