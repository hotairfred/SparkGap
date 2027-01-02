"""Gate spot rule (the Gated Rule): a call is spotted only when every gate below is true,
checked in this order; a call not spotted is dropped by the first gate that is false.

  S Buffer             each signal (decoder bin) keeps its last 256 decoded characters, one
                       continuous text, first in first out; the buffer ends with its bin; of
                       a window's two filter paths it keeps the lower-cost copy
  1 Shape              prefix (@, @@, #@ or #@@), 1 to 4 digits, 1 to 6 letters; a US prefix with
                       at most 3 letters after its digit (WB2FUVK is WB2FUV and his K)
  2 Not banned         the call is not in the Bad Calls file, and is in
                       MASTER.SCP or on the known-call list when the node's MASTER.SCP filter
                       is on (spot_rule_scp; a beacon need not be)
  3 Reads              reads in the buffer: 2 for a patt3ch.lst + pattern, 3 unflagged, 5 none
                       (normal level), one more for a call not on the node's known-call list
                       (spot_validation_calls); a call decoded twice is read twice
  4 Best reading       the most-read call in the buffer wins; a tie spots neither. A call split by a
                       gap (K1V UT) is a read of the longer call read whole there (K1VUT); a
                       cut-off copy of a longer call read there (N5T of N5TJ) never wins; noise or
                       sign-off letters (E T I S K) never make a longer call (K1TRE, KE8UEX K),
                       nor does a portable form (W1AW/7 is W1AW)
  5 Keyword            the buffer holds CQ or TEST, or an enabled qualifier
  6 Qualifier          a qualifier the node profile enables acts as the event's CQ (SS N6RO)
  7 Tied               the call is the first callsign within 3 words after the keyword (noise
                       letters do not count; a sign-off AR KN SK BK TU ends the CQ), or follows
                       DE with CQ or TEST up to 3 words before it, or ends TU <call> TEST; the
                       call right before DE is being called (CQ S52Y DE N8EM); a read followed
                       by its exchange is a QSO, never tied
  8 Own keyword        the keyword does not come right after another call (K1ABC TEST DL1XYZ)
  9 Strongest          the copy beats every other copy of the call more than 1 kHz away on the
                       same band, in the last 60 s by 6 dB; a tie spots none (a multi-op on two
                       bands spots on both; a node's own call goes in BadCalls.txt)
 10 Re-spot            not spotted on this band in the last 10 minutes, unless moved 1 kHz
 11 Window             the frequency is outside every range in the Notched Freqs file (the
                       decoded window is the band plan's CW segment already)
 12 Beacon             a /B (KI6MTV/B, or KI6MTV /B read so in 2 windows), NCDXF or listed beacon
                       skips 5 to 8; an NCDXF or listed beacon
                       spots on one read (it sends its call once a slot); every beacon skips 4
                       too (an NCDXF beacon's fading dashes decode as noise words, and a beacon
                       sends its grid as often as its call: either ties it); on an NCDXF
                       frequency a word one letter off one NCDXF call is read as that call
                       (UH6RS is KH6RS), unless it is on the known-call list

A spotted base call goes out in its portable form (VE2PID/W1, TI5/VA3RA) when the decoder read
that form, split at the slash or whole, in 2 windows or more of its buffer (spot_rule.SLASH_MIN).

Every decision is kept in .trace and logged at debug level as (gate, reason)."""

from __future__ import annotations

import contextlib
import functools
import logging
import math
import re
import threading
from collections import Counter, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from itertools import pairwise
from pathlib import Path

from spot_rule import (
    CLIP_KHZ,
    CLIP_MIN,
    CLIP_RATIO_END,
    CLIP_S,
    _NOISE_LETTERS,
    _RST_RE,
    LOOKAHEAD,
    RESPOT_S,
    SLASH_MIN,
    _lev1,
    clip_of as rbn_clip_of,
    is_exchange,
    slash_reads,
    split_runs,
    tokens,
)

log = logging.getLogger(__name__)

KEYWORDS = frozenset({"CQ", "TEST"})   # gate 5; UP would spot a split DX's callers, QRZ a net's (#56 EK6)
QUALIFIERS = frozenset({"SS", "NA", "FD", "CWT", "SST", "MST", "POTA", "SOTA", "WWFF", "IOTA",
                        "SKCC", "QRP", "DX"})                           # gate 6; enabled per node
CALL_RE = re.compile(r"^(?:[A-Z0-9]{1,3}/)?(?:[A-Z]{1,2}|[0-9][A-Z]{1,2})[0-9]{1,4}[A-Z]{1,6}"
                     r"(?:/[A-Z0-9]{1,3})?$")                # a call token, #@@ included
READS = {"active": 2, "rare": 3, None: 5}   # gate 3, by patt3ch.lst pattern
LEVEL_READS = {"permissive": -1, "normal": 0, "aggressive": 1}   # gate 3: call validation level
UNLISTED_READS = 1            # gate 3: more reads for a call not on the known-call list
BEACON_READS = 1              # gate 12: an NCDXF or listed beacon sends its call once a slot
BUFFER_CHARS = 256            # a signal's decoded text judged at once
DE_LOOKBACK = LOOKAHEAD       # gate 7: words searched before DE for the keyword, as after it
SIGNOFF = frozenset({"AR", "KN", "SK", "BK", "TU"})   # gate 7: ends the CQ (not K, not BT)
WINDOW_S = 600.0              # window ids live this long (as spot_rule.py)
PRUNE_S = 60.0                # window ids are pruned this often (as spot_rule.py)
STRUCT_RE = re.compile(r"^(?:[A-Z]{1,2}|[0-9][A-Z]{1,2})[0-9]{1,4}[A-Z]{1,6}$")   # gate 1
# gate 1: a US amateur call has one to three letters after its digit (K6O, N2ASD, WB2FUV; KH6, KL7, KP4 alike), so a
# US prefix (K, N, W with or without a second letter, AA-AL) with four or more is no call: WB2FUVK is WB2FUV and his
# K run on. Other countries' long special-event calls (GB2XMAS, OH9SCL) never match.
US_NO_CALL = re.compile(r"^(?:[KNW][A-Z]?|A[A-L])[0-9][A-Z]{4,}$")
MOVE_KHZ = 1.0                # gates 9 and 10: a move this large is another frequency
STRONGER_S = 60.0             # gate 9: a stronger copy this recent
SAME_BAND_KHZ = 600.0         # gate 9: copies this close share a band (CW segments < 300 kHz)
STRONGER_DB = 6.0
# the Gated Rule's settings WF8Z-1 and WX7V both run (hotairfred/SparkGap#234): itila2's defaults
GATED_DEFAULTS = {"spot_validation": "normal", "spot_validation_calls": "rbn+skcc", "spot_rule_beacons": True,
                  "rbn_known_drop_busts": True, "gate_timing_cost": True, "timing_cost_max": 100.0}


ITILA2_FAMILY = ("itila2", "itila3", "deepcw", "chorus")   # itila2, those on its scanner, and itila3 on its own (sparkgap._itila2_family)


def gated(config: dict) -> bool:
    """config runs the Gated Rule: spot_rule "repeat", itila2's default (as sparkgap._spot_rule_name)."""
    rule = config.get("spot_rule") or ("repeat" if config.get("cw_decoder", "itila2") in ITILA2_FAMILY else "off")
    return rule == "repeat"


def with_defaults(config: dict) -> dict:
    """config with GATED_DEFAULTS where it leaves them unset, when it runs the Gated Rule (sparkgap, the feeder)."""
    return {**GATED_DEFAULTS, **config} if gated(config) else config
BEACON_KHZ = 5.0              # gate 12: a listed beacon within this of its frequency
NCDXF = frozenset({"4U1UN", "VE8AT", "W6WX", "KH6RS", "ZL6B", "VK6RBP", "JA2IGY", "RR9O", "VR2B",
                   "4S7B", "ZS6DN", "5Z4B", "4X6TU", "OH2B", "CS3B", "LU4AA", "OA4B", "YV5B"})
NCDXF_KHZ = (14100.0, 18110.0, 21150.0, 24930.0, 28200.0)
BEACON_MIN_CHARS = 3          # gate 12: shorter words are not read as an NCDXF call
BUSTED_KHZ = 0.3              # gate 4: a busted copy is read within this of the call it busts...
BUSTED_S = 300.0              # ...in the last 5 minutes, by any bin
BUSTED_NOISE = frozenset("ETIS")   # letters a noisy read adds: K1SXE is no fuller copy of K1SX
BUSTED_MIN_WINDOWS = 3        # a fuller copy read in fewer windows holds nothing: 2 against 1 is a coin toss
BUSTED_SWEEP = 1000           # feeds between sweeps of frequencies no longer fed
RAN_KHZ = 0.2                 # spot_rule_scp_known: a call read as a runner sends it, by any bin this near...
RAN_S = 600.0                 # ...in the last 10 minutes...
RAN_WINDOWS = 2               # ...in this many windows, needs no extra read for being off the known call list
RAN_TU = True                 # TU <call> counts as a runner's read (gate 13's sign; contest runners send it each QSO)
FORM_KHZ = 0.2                # a portable form read within this of the call, by any bin, counts for its form...
FORM_S = WINDOW_S             # ...in the last 10 minutes (a bin closed in a pause took its windows with it)
BCN_FILE = "bcn.csv"          # gate 12: RBN's beacon list in rbn_known_dir (spot_rule_beacons)

CQ_GATES = frozenset({5, 7, 8})    # what a call heard, not calling CQ, fails (gate 6 only adds keywords)
REASONS = {1: "not a callsign structure", 2: "banned call", 3: "not read enough",
           4: "not the best reading", 5: "no keyword", 7: "call not with the keyword",
           8: "the keyword follows another call", 9: "stronger copy elsewhere",
           10: "spotted in the last 10 min", 11: "outside the RBN window or notched",
           12: "a listed beacon away from its frequency", 13: "another call runs the frequency"}
SAID = {1: "Not a valid call", 2: "On the bad calls list", 3: "Not copied clearly enough",
        4: "Not copied clearly enough", 5: "Not heard calling CQ", 7: "Not heard calling CQ",
        8: "Not heard calling CQ", 9: "Already spotted", 10: "Already spotted",
        11: "Outside the spotted range", 12: "Beacon off its frequency", 13: "Calling another station"}       # SparkGap Web's words for a gate; the log keeps REASONS


def said(gate: int, why: str) -> str:
    """A decision in SparkGap Web's words: a pass names the keyword or qualifier that passed
    (Spotted CQ, Spotted POTA, Spotted beacon), a fail its group of gates; gate 2 says which list
    stopped the call, so an owner knows what to change."""
    if gate == 0:
        return why.split(",")[0]
    if gate == 2 and why.startswith("not in SCP"):     # gate 2's SCP check, not the bad calls list
        return "Not in SCP"
    return SAID.get(gate, "Not spotted")


Beacons = Mapping[str, float | tuple[float, ...]]   # call -> the kHz it is listed on (one or several)


def near_listed(call: str, khz: float, beacons: Beacons | None) -> bool:
    """Gate 12: the call is a listed beacon within BEACON_KHZ of one of its listed frequencies."""
    if not beacons or call not in beacons:
        return False
    listed = beacons[call]
    freqs = (listed,) if isinstance(listed, (int, float)) else listed
    return any(abs(khz - x) <= BEACON_KHZ for x in freqs)


def read_beacons(path: str | Path) -> dict[str, tuple[float, ...]]:
    """RBN's beacon list (bcn.csv, `kHz,CALL` per line): each call with every kHz it is listed on,
    under its base call (W2DLL/B2 is W2DLL), as the decoder reads it."""
    out: dict[str, list[float]] = {}
    for ln in Path(path).read_text(errors="replace").splitlines():
        parts = ln.split(",")
        try:
            khz, call = float(parts[0]), base(parts[1].strip().upper())
        except (IndexError, ValueError):
            continue
        if call:
            out.setdefault(call, []).append(khz)
    return {c: tuple(f) for c, f in out.items()}


_LISTED: dict[str, dict[str, tuple[float, ...]]] = {}   # rbn_known_dir's bcn.csv -> its list
_LISTED_LOCK = threading.Lock()


def listed_beacons(config: dict) -> dict[str, tuple[float, ...]]:
    """spot_rule_beacons (off by default): RBN's beacon list, BCN_FILE in rbn_known_dir, where it
    is fetched daily. Read once a run, so the rule, the run log and the feeder agree: a new list
    is read at the next start. Empty when off or not there."""
    on = config.get("spot_rule_beacons")
    if not on:
        return {}
    path = Path(config.get("rbn_known_dir") or "rbn_known") / BCN_FILE
    with _LISTED_LOCK:
        if str(path) not in _LISTED:
            if isinstance(on, dict):          # the old call -> kHz map: now just "on"
                log.warning("spot_rule_beacons holds a map of calls, no longer read: it turns on RBN's "
                            "beacon list, %s; set it to true", path)
            try:
                _LISTED[str(path)] = read_beacons(path)
            except OSError as e:
                log.warning("spot_rule_beacons is on but %s cannot be read (%s): no listed beacons",
                            path, e)
                _LISTED[str(path)] = {}
        return _LISTED[str(path)]


def beacon_homes(config: dict) -> dict[str, tuple[float, ...]]:
    """Gate 12's beacon homes, for holding a /B beacon decoded away from them (an image or spur): RBN's
    list (listed_beacons) and the beacons RBN's archives placed (rbn_known's bcn_seen.csv: AG8Y/B, not on
    RBN's list). Only for that hold: a call the archives typed as a beacon gets no beacon treatment, and
    the feeder types spots by RBN's list alone."""
    got = dict(listed_beacons(config))
    if not config.get("spot_rule_beacons"):
        return got
    seen = Path(config.get("rbn_known_dir") or "rbn_known") / "bcn_seen.csv"
    with contextlib.suppress(OSError):
        for c, fs in read_beacons(seen).items():
            got[c] = tuple(sorted(set(got.get(c, ())) | set(fs)))
    return got


def beacon_kind(call: str, khz: float, beacons: Beacons | None = None) -> str | None:
    """How RBN types a spot of this call: "NCDXF" (an NCDXF call within 5 kHz of an NCDXF frequency),
    "listed" (a listed beacon near one of its kHz) or "/B" (any call ending /B); None for a CQ spot.
    The feeder sends it as the spot's type, the archive's mode column shows NCDXF B or BEACON."""
    if call in NCDXF and any(abs(khz - x) <= BEACON_KHZ for x in NCDXF_KHZ):
        return "NCDXF"
    if near_listed(call, khz, beacons):
        return "listed"
    if call.upper().endswith("/B"):
        return "/B"
    return None


def read_bad_calls(path: str | Path) -> list[str]:
    """Bad Calls file (the Aggregator's BadCalls.txt): one call per line."""
    return [ln.strip().upper() for ln in Path(path).read_text().splitlines() if ln.strip()]


SHIPPED_RULE_FILES = ("NotchedFreqs.txt",)  # the checkout carries a default: the FT8 sub-bands


def rule_file(config_dir: str | Path, name: str, code: str | Path) -> Path:
    """A Gated Rule file: the one beside the config, else the checkout's default when it ships one."""
    own = Path(config_dir) / name
    return own if own.exists() or name not in SHIPPED_RULE_FILES else Path(code) / name


def read_notched(path: str | Path) -> list[tuple[float, float]]:
    """Notched Freqs file (the Aggregator's NotchedFreqs.txt): a kHz or a kHz range per line
    (7074, 7047.5-7048.5 or 7047.5 7048.5); a line that is not a number is skipped."""
    out = []
    for ln in Path(path).read_text().splitlines():
        parts = ln.replace("-", " ").replace(",", ".").split()
        try:
            lo = float(parts[0])
            hi = float(parts[1]) if len(parts) > 1 else lo
        except (IndexError, ValueError):
            continue
        out.append((lo, hi))
    return out


def base(call: str) -> str:
    """The longest part of a portable call: HK3/NP4Z/P -> NP4Z."""
    return max(call.split("/"), key=len)


def _sender(toks: list[str], i: int) -> int | None:
    """Gate 7: index of the first callsign within LOOKAHEAD words after the keyword at i; a
    noise letter takes no slot, a sign-off ends the CQ (as spot_rule.sender with la1d, but K
    is no sign-off: calls begin and end in K)."""
    seen = 0
    for j in range(i + 1, len(toks)):
        t = toks[j]
        if len(t) == 1 and t in _NOISE_LETTERS:
            continue
        if CALL_RE.match(t):
            return j
        if t in SIGNOFF:
            return None
        seen += 1
        if seen >= LOOKAHEAD:
            return None
    return None


def _keyword_before_de(toks: list[str], i: int, triggers: frozenset[str]) -> str | None:
    """Gate 7: the keyword within DE_LOOKBACK words before DE at i, no callsign between; the call
    right before DE is the station being called (CQ S52Y DE N8EM)."""
    start = i - 1
    if start >= 0 and CALL_RE.match(toks[start]):
        start -= 1
    for k in range(start, max(i - 1 - DE_LOOKBACK, -1), -1):
        if CALL_RE.match(toks[k]):
            return None
        if toks[k] in triggers:
            return toks[k]
    return None


APART_DB = 6.0       # gate 7: a CQ and the call after it this many dB apart came from two transmitters
APART_TOKENS = 4     # gate 7: how far back from a call its CQ or TEST is looked for
NEAR_S = 600.0       # gate 4 (spot_rule_morse_near): a call and its one-Morse-error rival are compared over this long
NEAR_KHZ = 0.2       # gate 4 (spot_rule_morse_near): ... and this close in frequency
MORSE = {"A": ".-", "B": "-...", "C": "-.-.", "D": "-..", "E": ".", "F": "..-.", "G": "--.", "H": "....", "I": "..",
         "J": ".---", "K": "-.-", "L": ".-..", "M": "--", "N": "-.", "O": "---", "P": ".--.", "Q": "--.-", "R": ".-.",
         "S": "...", "T": "-", "U": "..-", "V": "...-", "W": ".--", "X": "-..-", "Y": "-.--", "Z": "--..", "0": "-----",
         "1": ".----", "2": "..---", "3": "...--", "4": "....-", "5": ".....", "6": "-....", "7": "--...", "8": "---..",
         "9": "----."}
_UNMORSE = {v: k for k, v in MORSE.items()}


APART_WORDS = KEYWORDS | QUALIFIERS | {"DE", "QRZ"}    # gate 7: the runner's own words beside his call


OWNER_S = 300.0      # gate 13: the signs of the last this many seconds say who runs a frequency...
OWNER_NOW = 90.0     # ...if he signed in the last this many (else it may have changed hands)
OWNER_MIN = 4        # gate 13: an owner signs this many times or more...
OWNER_RATIO = 3.0    # ...and this many times more than the call judged
OWNER_SWEEP = 1000   # feeds between sweeps of frequencies no longer fed
RUN_OWNER_KHZ = 0.2  # spot_rule_run_owner: another call's runner signs this near, by either decoder...
RUN_OWNER_S = 120.0  # ...in the last this many seconds...
RUN_OWNER_MIN = 2    # ...this many or more, the first before this call's own (a call tied only through a garbled word):
                     # he runs it, and this call answered him through a garbled copy of his call


def runner_signs(words: list[str], triggers: frozenset[str]) -> Counter[str]:
    """Gate 13: each call's runner signs in one window's words: tied to CQ/TEST as gate 7 ties (not after
    another call), a QSO signed (`5NN 14 TU CALL`, `TU CALL TEST`), and `CALL TEST`."""
    out: Counter[str] = Counter()
    for j, _, other in keyword_calls(words, triggers):
        if not other:
            out[words[j]] += 1
    for i in range(len(words) - 1):
        c = words[i + 1]
        if words[i] == "TU" and CALL_RE.match(c) and (
                any(_RST_RE.match(w) for w in words[max(0, i - 4):i])
                or (i + 2 < len(words) and words[i + 2] in triggers)):
            out[c] += 1
        if CALL_RE.match(words[i]) and words[i + 1] == "TEST":
            out[words[i]] += 1
    return out


def near_copy(a: str, b: str) -> bool:
    """Gate 13: a and b could be one station read two ways: one character apart, two for calls of five or
    more, or one the other cut off by up to three characters (K1V, K1VUT)."""
    if a == b:
        return True
    if (b.startswith(a) or b.endswith(a)) and 1 <= len(b) - len(a) <= 3:
        return True
    if (a.startswith(b) or a.endswith(b)) and 1 <= len(a) - len(b) <= 3:
        return True
    if min(len(a), len(b)) >= 5 and abs(len(a) - len(b)) <= 2:
        prev = list(range(len(b) + 1))
        for i in range(1, len(a) + 1):
            cur = [i] + [0] * len(b)
            for j in range(1, len(b) + 1):
                cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (a[i - 1] != b[j - 1]))
            prev = cur
        return prev[-1] <= 2
    return _lev1(a, b)


SIGNOFF_MIN = 2     # gate 7: QSO sign-offs (5NN 14 TU CALL) that tie a call as a runner with no CQ/TEST
SIGNOFF_WORDS = 4   # gate 7: how far back from TU the report (5NN) is looked for


def signoffs(text: str, word_snr: Sequence[float | None] | None = None,
             apart_db: float | None = None) -> dict[str, int]:
    """Gate 7, QSO sign-offs: for each call a decoded text has signing a QSO, `<report> ... TU <call>` with
    the report (5NN, ENN, 599) up to SIGNOFF_WORDS words before TU, how many times. A runner in a pileup
    signs every QSO with his call and may not send CQ or TEST for many minutes (VO2AC, 4U1ITU in CQWW
    2026). A sign-off counts only with the words' own levels, when the call is within apart_db of the
    nearest of the report, the words after it and TU: after a bare TU the next caller often sends his call
    at once, at his own level. A decoder without levels (cw_decoder: itila) counts none."""
    words = text.upper().split()
    db = list(word_snr) if word_snr and len(word_snr) == len(words) else None
    out: dict[str, int] = {}
    for i in range(len(words) - 1):
        c = words[i + 1]
        if words[i] != "TU" or not CALL_RE.match(c):
            continue
        before = range(max(0, i - SIGNOFF_WORDS), i)
        if not any(_RST_RE.match(words[k]) for k in before):
            continue
        # only with the words' levels: without them the next caller after a bare TU (5NN 14 TU N6TR) can't
        # be told from the runner signing (cdub89 on #218: WX7V-1's CQWW logs, 1 spot in 7 added unconfirmed)
        if db is None or apart_db is None or db[i + 1] is None:
            continue
        levels = [db[k] for k in [*before, i] if db[k] is not None]
        if not levels or min(abs(db[i + 1] - x) for x in levels) > apart_db:
            continue
        out[c] = out.get(c, 0) + 1
    return out


APART_WEAK_DB = 12.0     # gate 7: below this level a call's margin widens...
APART_WEAK_SLOPE = 0.5   # ...by this many dB for every dB under it...
APART_WEAK_MAX = 5.0     # ...and by this many at most (a call read at 2 dB; weaker gets no more)


def weak_allowance(level: float) -> float:
    """Gate 7: extra margin for a weak call, which reads wide. K1AJ at about 8 dB had his CQ read at 11 dB
    and his call after it at 2 in one window (WX7V-1, CWT 11-12): 9 dB apart, against 6 + 5 allowed."""
    return min(APART_WEAK_MAX, max(0.0, APART_WEAK_DB - level) * APART_WEAK_SLOPE)


def level_gaps(text: str, word_snr: Sequence[float | None] | None) -> dict[str, list[tuple[float, float]]]:
    """Gate 7, the words' own levels: for each call in a decoded text, how far (dB) its own SNR is from
    the nearest level of the runner's own words before it, up to APART_TOKENS back: CQ, TEST, a
    qualifier, QRZ or DE (APART_WORDS), when one of them is CQ or TEST. A runner sends them and his call
    at one level; a caller zero-beat on him does not (CQWW 2026). The nearest, as one short word can read
    low (UW1U's CQ TEST UW1U at 15, 8 and 20 dB) and a fading signal climbs through a phrase (N7KFL's
    CQ SS DE N7KFL at -1, 2, 5 and 7). The decoder gives one SNR per word of the text as
    it decoded it (word_snr, None for a word too short to measure); a count that does not match the words
    gives nothing."""
    words = text.upper().split()
    if not word_snr or len(word_snr) != len(words):
        return {}
    out: dict[str, list[tuple[float, float]]] = {}
    for j, t in enumerate(words):
        if word_snr[j] is None or not CALL_RE.match(t):
            continue
        before = range(max(0, j - APART_TOKENS), j)
        if not any(words[k] in KEYWORDS for k in before):
            continue
        gaps = [abs(word_snr[j] - word_snr[k]) for k in before
                if words[k] in APART_WORDS and word_snr[k] is not None]
        if gaps:
            out.setdefault(t, []).append((min(gaps), word_snr[j]))
    return out


@functools.lru_cache(maxsize=8192)
def morse_neighbours(call: str) -> frozenset[str]:
    """Every reading one Morse error from call: an element lost or an extra dit, a dit read as a dah or the other way,
    one character read as two (a gap too many) or two as one (a gap lost). S I H 5, B 6, A T W, TI D are such pairs."""
    out: set[str] = set()
    for i, ch in enumerate(call):
        code = MORSE.get(ch)
        if code is None:
            continue
        cands = [code[:j] + code[j + 1:] for j in range(len(code))]
        cands += [code[:j] + "." + code[j:] for j in range(len(code) + 1)]
        cands += [code[:j] + ("-" if code[j] == "." else ".") + code[j + 1:] for j in range(len(code))]
        for k in cands:
            if k in _UNMORSE:
                out.add(call[:i] + _UNMORSE[k] + call[i + 1:])
        for j in range(1, len(code)):
            a, b = code[:j], code[j:]
            if a in _UNMORSE and b in _UNMORSE:
                out.add(call[:i] + _UNMORSE[a] + _UNMORSE[b] + call[i + 1:])
        if i + 1 < len(call) and call[i + 1] in MORSE and code + MORSE[call[i + 1]] in _UNMORSE:
            out.add(call[:i] + _UNMORSE[code + MORSE[call[i + 1]]] + call[i + 2:])
    out.discard(call)
    return frozenset(out)


def morse_near(a: str, b: str) -> bool:
    """One Morse error apart, either way."""
    return b in morse_neighbours(a) or a in morse_neighbours(b)


def keyword_calls(toks: list[str],
                  triggers: frozenset[str] = KEYWORDS) -> list[tuple[int, str, bool]]:
    """(token index, keyword, other) of every read gate 7 ties to a keyword or enabled
    qualifier: the first callsign after it, the call after DE, TU CALL TEST, and repeats right
    after a tied read (CQ K1ABC K1ABC). A call right before DE, or followed by its exchange, is
    never tied. other is gate 8: the keyword came right after another call (K1ABC TEST DL1XYZ)."""
    tied: dict[int, tuple[str, bool]] = {}
    for i, t in enumerate(toks):
        if t in triggers:
            j = _sender(toks, i)
            if j is not None:
                other = i >= 1 and toks[i - 1] != toks[j] and CALL_RE.match(toks[i - 1]) is not None
                tied.setdefault(j, (t, other))
        elif t == "DE" and i + 1 < len(toks) and CALL_RE.match(toks[i + 1]):
            kw = _keyword_before_de(toks, i, triggers)
            if kw:
                tied.setdefault(i + 1, (kw, False))
        elif (t == "TU" and i + 2 < len(toks) and CALL_RE.match(toks[i + 1])
              and toks[i + 2] == "TEST"):
            tied.setdefault(i + 1, ("TEST", False))
    for j in sorted(tied):
        k = j + 1
        while k < len(toks) and toks[k] == toks[j]:
            tied.setdefault(k, tied[j])
            k += 1
    return [(j, kw, other) for j, (kw, other) in sorted(tied.items())
            if not (j + 1 < len(toks) and toks[j + 1] == "DE")
            and not is_exchange(toks, j, qualifiers=True)]


def _mangled(t: str) -> bool:
    """spot_rule_run_owner: a word that looks like a mangled call (W?AWNN1, OWK, 3EAI, WTIMD): 3 characters or
    more, or a digit or ?, and no call, keyword, qualifier or DE, nor dit noise (EEE, ISH) or a scrap (C, TT)."""
    if t in KEYWORDS or t in QUALIFIERS or t == "DE" or CALL_RE.match(t) or set(t) <= set("EISHT5"):
        return False
    return len(t) >= 3 or any(ch.isdigit() or ch == "?" for ch in t)


def garbled_tie(toks: list[str], j: int) -> bool:
    """spot_rule_run_owner: the call at j is tied to its keyword through a garbled word, one that is no call, no
    keyword or qualifier, no DE and no noise letter: where a caller's tie went through a mangled copy of the
    runner's call (CQ T WI IPA KT4XN, CQ W?AWNN1 DE K8PG). A runner's own tie is clean (CQ CWT WN4AFP)."""
    while j > 0 and toks[j - 1] == toks[j]:
        j -= 1                                    # CQ K1ABC K1ABC: the first read is the one tied
    for i in range(j - 1, max(-1, j - 2 - LOOKAHEAD - DE_LOOKBACK), -1):
        if toks[i] in KEYWORDS or toks[i] in QUALIFIERS:
            return any(_mangled(t) for t in toks[i + 1:j])
    return False


def clean_runner_sign(toks: list[str], call: str) -> bool:
    """spot_rule_run_owner: the call signs as a runner somewhere in the buffer, with no mangled word in the way:
    CALL TEST, TU CALL TEST, a QSO signed (5NN 14 TU CALL). IK2GZU, tied to a TEST through a garbled word
    (TEST TN OGZU IK2GZU) and also read as TU IK2GZU TEST, runs the frequency: no caller of anyone."""
    for i, t in enumerate(toks):
        if t != call:
            continue
        if i + 1 < len(toks) and toks[i + 1] == "TEST":
            return True                                           # CALL TEST, TU CALL TEST (CALL CQ is no sign)
        if i >= 1 and toks[i - 1] == "TU" and any(_RST_RE.match(w) for w in toks[max(0, i - 5):i - 1]):
            return True                                           # 5NN 14 TU CALL
    return False


def reads(call: str, buf: list[str]) -> int:
    """Gates 3 and 4: how often the call is read in the buffer."""
    return buf.count(call)


TRACE_KEPT = 10_000   # the newest gate decisions kept in .trace
PAD_READS = 2   # spot_rule_pad_busts: the shorter call read this often nearby
PAD_LETTERS = frozenset("K")   # ...and only these glued on the end: the over's K (AA5ADK, IS0JXOK, WZ6TK). Other letters
# pad real calls RBN had not heard that week (W3KBS, 24 skimmers, and W5TET, 13, held on WF8Z-1's shadow 2027-01-01)
CLIP_EXTRA_NOISE = frozenset("ETISK")   # gate 4: K1TRE is K1TR and a noise letter


def best_reads(buf: list[str]) -> Counter[str]:
    """Gate 4: the reads of each call, a call split by a gap (K1V UT) counted for the longer
    call when that call is read whole in the same buffer (K1VUT)."""
    n = Counter(t for t in buf if CALL_RE.match(t))
    for a, b in pairwise(buf):
        if n[a] and b.isalpha() and len(b) <= 3 and not set(b) <= CLIP_EXTRA_NOISE and n[a + b]:
            n[a] -= 1
            n[a + b] += 1
    return n


def clip_of(call: str, longer: str) -> bool:
    """Gate 4: call is a cut-off copy of longer (N5T of N5TJ, C6X of NC6X): its start or end,
    with more than noise or sign-off letters missing."""
    if longer == call or "/" in longer:   # W1AW/7 is W1AW portable, the same station
        return False
    extra = (longer[len(call):] if longer.startswith(call)
             else longer[:-len(call)] if longer.endswith(call) else "")
    return bool(extra) and not set(extra) <= CLIP_EXTRA_NOISE   # glued noise: SW0YB, K1TRE


def rival_reads(counts: Counter[str], call: str, rival: str) -> int:
    """Gate 4 where TEST is sent (spot_rule_fuzzy_rival, on by default): a rival's reads, plus the reads one character off it, so a
    weak runner read garbled (KH6LW, CH6LC) still outweighs a strong caller on top of him. The call
    judged gets no such reads, and a read one character off the call judged never counts for a rival:
    a caller's own garbles never feed his rival, and a bust never borrows the call it busts."""
    return counts[rival] + sum(c for t, c in counts.items()
                               if c > 0 and t != call and _lev1(t, rival) and not _lev1(t, call))


def fuller_copy(call: str, other: str) -> bool:
    """Gate 4 (spot_rule_busted_copy): other is a fuller or corrected copy of call, so call may be a busted
    copy of it. The same length, one letter different (NR4D of NR4M, K3LH of K3LR); call cut off other with
    more than noise missing (YV4AB of YV4ABR, K1V of K1VUT); or one letter missing inside call (N4M of NR4M).
    Never a shorter other, so a call never loses to its own cut-off reads (VU2RE of VU2REC), and never other
    with only a noise letter added (VU2RECE)."""
    if len(other) == len(call):
        return _lev1(call, other)
    if len(other) < len(call):
        return False
    if clip_of(call, other):
        return True
    if len(other) == len(call) + 1 and _lev1(call, other):
        i = next(k for k in range(len(other)) if k >= len(call) or other[k] != call[k])
        return other[i] not in BUSTED_NOISE and 0 < i < len(other) - 1
    return False


class GateSpotRule:
    """sparkgap's CW spot rule (window_id, feed, spot_snr, last_spots, restore_last_spots),
    built from the gates in this module's docstring."""

    def __init__(self, shape: Callable[[str], str | None],
                 listed: Callable[[str], bool] | None = None,
                 banned: Iterable[str] = (),
                 beacons: Beacons | None = None, stronger_db: float | None = STRONGER_DB,
                 beacon_homes: Beacons | None = None,
                 fuzzy_rival: bool = True, busted_copy: bool = True,
                 qualifiers: Iterable[str] = (),
                 notched: Iterable[tuple[float, float]] = (), level: str = "normal",
                 scp: Callable[[str], bool] | None = None, apart_db: float | None = APART_DB,
                 freq_owner: bool = True, morse_near: bool = True,
                 clip_windows: bool = True, clip_known: bool = True,
                 clip_strength: Callable[[str], int] | None = None, clip_keep: Callable[[str], bool] | None = None,
                 signoff_min: int | None = SIGNOFF_MIN,
                 all_spots: bool = False,
                 scp_known: Callable[[str], bool] | None = None, run_owner: bool = False):
        if level not in LEVEL_READS:
            raise ValueError(f"call validation level {level!r}: not one of {list(LEVEL_READS)}")
        self.shape = shape                  # patt3ch.lst: "active" (+), "rare" or None
        self.level = level                  # gate 3: spot_validation
        self.listed = listed                # gate 3: the known-call list, or None
        self.banned = frozenset(banned)
        self.scp = scp                      # gate 2, the MASTER.SCP filter: in MASTER.SCP, or None
        self.notched = [tuple(n) for n in notched]
        self.beacons = dict(beacons or {})
        self.beacon_homes = dict(beacon_homes) if beacon_homes is not None else self.beacons   # gate 12's hold
        self.stronger_db = stronger_db
        self.apart_db = apart_db            # spot_rule_word_snr: gate 7 drops a tie whose CQ and call are this far apart
        self.signoff_min = signoff_min      # spot_rule_qso_signoffs: gate 7 ties a call signing this many QSOs
        self.clip_strength = clip_strength  # spot_rule_clip_busts: each call's RBN skimmers on its best recent day
        self.clip_keep = clip_keep          # ...and the calls MASTER.SCP vouches for (a station of its own, not a clip)
        self.clip_windows = clip_windows    # spot_rule_clip_windows: gate 4 holds a cut-off call read only where read whole
        self.clip_known = clip_known        # spot_rule_clip_known: gate 4 joins N2V GA to a known N2VGA
        self.busted_copy = busted_copy      # spot_rule_busted_copy: gate 4 holds a busted copy of a call read more
        # gate 4, busted_copy: 0.1 kHz -> the calls each window read there, (t, window, calls), the last BUSTED_S
        self._heard: dict[int, deque[tuple[float, int, frozenset[str]]]] = {}
        self._heard_feeds = 0
        self.morse_near = morse_near        # spot_rule_morse_near: gate 4 holds a call one Morse error from one read more
        self._nearq: dict[int, deque[tuple[float, int, frozenset[str]]]] = {}   # 0.1 kHz -> (time, window, calls), NEAR_S
        self.run_owner = run_owner          # spot_rule_run_owner (off by default): gate 13 also on 2 signs, both decoders
        self.clip_join = False              # spot_rule_clip_join (off by default): gate 4's RBN clip check reads the peer's copies too
        self.clip_peer: GateSpotRule | None = None   # ...the chorus's other rule (_link_peers)
        self.pad_busts = False              # spot_rule_pad_busts (off by default): gate 4 holds a call with a letter too many
        self.ledger = None                  # cw_decoder chorus4: freq_ledger.Ledger, both decoders' reads (gate 4 reads it)
        self.pad_keep: Callable[[str], bool] | None = None   # ...unless MASTER.SCP knows it (VA3RAC, N3HEE: their clips are common)
        self.peer: GateSpotRule | None = None   # the chorus's other rule, whose runner signs gate 13 reads too
        self.freq_owner = freq_owner        # spot_rule_freq_owner: gate 13 holds a call where another call runs
        # gate 13: 0.1 kHz -> each window's runner signs there, (t, window, signs), the last OWNER_S
        self._signs: dict[int, deque[tuple[float, int, Counter[str]]]] = {}
        self._signs_feeds = 0
        self.fuzzy_rival = fuzzy_rival      # spot_rule_fuzzy_rival: gate 4 counts a rival's near reads where TEST is sent
        # spot_rule_scp_known (off by default): a MASTER.SCP call read as a runner sends it needs no extra read for being
        # off the known call list (gate 3)
        self.scp_known = scp_known
        self._runner_reads: dict[int, deque[tuple[float, int, frozenset[str]]]] = {}   # kHz*10 -> (t, window, calls)
        self.all_spots = all_spots          # aggregator-cq-only-off: calls heard (gates 5 to 8 skipped) come from end_heard()
        self.triggers = KEYWORDS | (frozenset(qualifiers) & QUALIFIERS)    # gates 5 and 6
        self.spot_snr: dict[str, float] = {}
        self.spot_why: dict[tuple[str, float], str] = {}   # (call, kHz) of a spot -> why it passed, until taken
        # (t, kHz, call, gate, why)
        self.trace: deque[tuple[float, float, str, int, str]] = deque(maxlen=TRACE_KEPT)
        # bin -> {window: text}, oldest first
        self._bins: dict[int, dict[int, str]] = {}
        self._win_bin: dict[int, int] = {}
        self.holds: Counter[tuple[int, str]] = Counter()   # (gate, call) -> holds since hold_summary()
        self._reads: deque[tuple[float, str, float, float, int]] = deque()  # (t, call, kHz, SNR, window): gate 9
        self._last_spot: dict[tuple[str, int], tuple[float, float]] = {}
        # gate 9: calls that passed every gate this pass, spotted by end_pass()
        self._held: list[tuple[float, str, float, float | None, float | None, str, int]] = []
        # aggregator-cq-only-off: heard calls, as _held; their own re-spot table, so they never hold back a CQ spot
        self._calls_heard: list[tuple[float, str, float, float | None, float | None, int]] = []
        self._last_heard: dict[tuple[str, int], tuple[float, float]] = {}
        self._forms: dict[int, Counter[str]] = {}  # window -> portable calls read in it (reads, in the order read), see _slash_form()
        self._form_at: dict[int, tuple[float, float]] = {}   # window with forms -> (when, kHz): its forms count near, any bin
        self._cost: dict[int, float] = {}         # gate S: window -> the decode cost of the copy it keeps
        self._apart: dict[int, dict[str, list[tuple[float, float]]]] = {}   # gate 7: window -> call -> (dB from its CQ/TEST, its level)
        self._signoffs: dict[int, dict[str, int]] = {}        # gate 7: window -> call -> QSOs it signed
        self._window_ids: dict[tuple[int, int], tuple[int, float]] = {}   # -> (id, first seen)
        self._pruned = 0.0
        self._next_window = 0

    def window_id(self, bin_id: int, window_key: int, now: float) -> int:
        key = (bin_id, window_key)
        if key not in self._window_ids:
            self._window_ids[key] = (self._next_window, now)
            self._win_bin[self._next_window] = bin_id
            self._next_window += 1
        return self._window_ids[key][0]

    def _decide(self, now: float, f: float, call: str, req: int, why: str = "") -> bool:
        why = why or REASONS.get(req, "")
        self.trace.append((now, f, call, req, why))
        if req:
            self.holds[(req, call)] += 1      # the status line's summary: every hold counted, the busiest named
        msg = f"gate {req} false: {why}" if req else why
        # gate 13 is new (12-2026): each of its holds at INFO, to watch what it holds live
        (log.info if req == 13 else log.debug)("spot rule %s %.1f: %s", call, f, msg)
        return req == 0

    def hold_summary(self, top: int = 8) -> str:
        """The holds since the last call, for the status line (every hold is a DEBUG line too: at INFO a contest
        hour is ~45,000 of them, nearly all noise): per gate, and the calls held most, then the count starts over."""
        held, self.holds = self.holds, Counter()
        if not held:
            return "no holds"
        per_gate: Counter[int] = Counter()
        per_call: Counter[str] = Counter()
        for (g, c), n in held.items():
            per_gate[g] += n
            if g != 10:                       # gate 10 holds a call already spotted: name the ones never spotted
                per_call[c] += n
        gates = " ".join(f"g{g}={n}" for g, n in sorted(per_gate.items()))
        most = " ".join(f"{c}({n}:" + ",".join(f"g{g}" for g in sorted(g for g, cc in held if cc == c and g != 10)) + ")"
                        for c, n in per_call.most_common(top))
        return f"{sum(per_gate.values())} holds, {gates}; most held: {most}"

    def _expire(self, now: float) -> None:
        while self._reads and now - self._reads[0][0] > STRONGER_S:
            self._reads.popleft()
        if now - self._pruned >= PRUNE_S:
            self._pruned = now
            self._last_spot = {k: v for k, v in self._last_spot.items() if now - v[0] < RESPOT_S}
            self._last_heard = {k: v for k, v in self._last_heard.items() if now - v[0] < RESPOT_S}
            self._nearq = {k: q for k, q in self._nearq.items() if q and now - q[-1][0] <= NEAR_S}
            self._window_ids = {k: v for k, v in self._window_ids.items() if now - v[1] <= WINDOW_S}
            live = {v[0] for v in self._window_ids.values()}
            self._win_bin = {w: b for w, b in self._win_bin.items() if w in live}
            self._forms = {w: f for w, f in self._forms.items() if w in live}
            self._form_at = {w: a for w, a in self._form_at.items() if w in live}
            self._cost = {w: c for w, c in self._cost.items() if w in live}
            self._apart = {w: a for w, a in self._apart.items() if w in live}
            self._signoffs = {w: a for w, a in self._signoffs.items() if w in live}

    def close_bin(self, bin_id: int) -> None:
        """Gate S: the buffer ends with its bin."""
        self._bins.pop(bin_id, None)

    @staticmethod
    def _trim(texts: dict[int, str]) -> None:
        """Gate S: drop windows wholly older than the last BUFFER_CHARS characters before the
        newest window, which its other filter path's copy may still replace with a shorter text."""
        size = 0
        old = list(texts)
        for i in range(len(old) - 2, -1, -1):
            if size >= BUFFER_CHARS:
                for w in old[: i + 1]:
                    del texts[w]
                return
            size += len(texts[old[i]]) + 1

    def buffer(self, window: int) -> list[str]:
        """Gate S: the tokens of the last BUFFER_CHARS characters of this window's signal, one
        continuous text across windows."""
        texts = self._bins.get(self._win_bin.get(window, -1), {}).values()
        words = " ".join(texts).split()
        toks: list[str] = []
        size = 0
        while words and size + len(words[-1]) + 1 <= BUFFER_CHARS:
            size += len(words[-1]) + 1
            toks.append(words.pop())
        return toks[::-1]

    def _level_ties(self, window: int, buf: list[str],
                    tied: list[tuple[int, str, bool]]) -> list[tuple[int, str, bool]]:
        """Gate 7, the words' own levels: a call is untied when every reading of its CQ or TEST, in the
        windows of its ties, was more than apart_db from the call's own level (another transmitter sent
        the CQ). A call with no such reading keeps its ties."""
        if self.apart_db is None or not tied or not self._apart:
            return tied
        wins = [w for w, txt in self._bins.get(self._win_bin.get(window, -1), {}).items()
                for _ in txt.split()][-len(buf):]
        if len(wins) != len(buf):
            return tied
        seen: dict[str, list[tuple[float, float]]] = {}
        for i, _, _ in tied:
            seen.setdefault(buf[i], []).extend(self._apart.get(wins[i], {}).get(buf[i], ()))
        drop = {c for c, ds in seen.items() if ds and all(gap > self.apart_db + weak_allowance(level) for gap, level in ds)}
        return [t for t in tied if buf[t[0]] not in drop] if drop else tied

    def _signoff_ties(self, window: int, buf: list[str],
                      tied: list[tuple[int, str, bool]]) -> list[tuple[int, str, bool]]:
        """Gate 7, QSO sign-offs: a call that signs signoff_min QSOs or more in the windows of its buffer
        (signoffs()) is tied, as TU, at each `TU <call>` there, though no CQ or TEST was read."""
        if not self.signoff_min or not self._signoffs:
            return tied
        wins = [w for w, txt in self._bins.get(self._win_bin.get(window, -1), {}).items()
                for _ in txt.split()][-len(buf):]
        if len(wins) != len(buf):
            return tied
        count: dict[str, int] = {}
        for w in dict.fromkeys(wins):
            for c, n in self._signoffs.get(w, {}).items():
                count[c] = count.get(c, 0) + n
        have = {buf[i] for i, _, _ in tied}
        add = [(i, "TU", False) for i in range(1, len(buf))
               if buf[i - 1] == "TU" and buf[i] not in have and count.get(buf[i], 0) >= self.signoff_min]
        return sorted(tied + add) if add else tied

    def beacon(self, call: str, f: float) -> bool:
        return call.endswith("/B") or self.known_beacon(call, f)

    def _read_as_b(self, call: str, window: int) -> bool:
        """Gate 12: a /B beacon whose /B the decoder sent as a word of its own (KI6MTV /B): its /B
        form read in SLASH_MIN windows of the signal's buffer, the count that sends it in that form."""
        form = call + "/B"
        return "/" not in call and sum(form in self._forms.get(w, ()) for w in self._form_windows(window)) >= SLASH_MIN

    def _form_windows(self, window: int) -> set[int]:
        """The windows whose portable forms count for a call read in window: its signal's buffer, and any bin's
        window within FORM_KHZ of it in the FORM_S before it. A bin closed in a pause took its windows with it: a
        beacon's /B or KD0QV's /7 read in two windows, one each side of the gap, went out as the base call (12-15:
        26 such spots, RBN confirmed every one in its portable form, 25 of them beacons)."""
        wins = set(self._bins.get(self._win_bin.get(window, -1), {}))
        at = self._form_at.get(window)
        if at is None:
            here = [w for w in wins if w in self._form_at]
            at = max((self._form_at[w] for w in here), default=None)
        if at is not None:
            t0, f0 = at
            wins.update(w for w, (t, f) in self._form_at.items()
                        if abs(f - f0) <= FORM_KHZ + 1e-9 and 0.0 <= t0 - t <= FORM_S)
        return wins

    def _ncdxf(self, tok: str) -> str:
        """Gate 12: the NCDXF call a word on an NCDXF frequency is one letter off, if only one."""
        if (tok in NCDXF or len(tok) < BEACON_MIN_CHARS
                or (self.listed is not None and self.listed(base(tok)))):
            return tok
        near = [c for c in NCDXF if _lev1(tok, c)]
        if len(near) == 1:
            log.debug("spot rule: %s read as NCDXF beacon %s", tok, near[0])     # the rewrite, never unseen
            return near[0]
        return tok

    def known_beacon(self, call: str, f: float) -> bool:
        if call in NCDXF:
            return any(abs(f - x) <= BEACON_KHZ for x in NCDXF_KHZ)
        return near_listed(call, f, self.beacons)

    def feed(self, window: int, freq_khz: float, text: str, now: float,
             snr: float | None = None, report: float | None = None,
             cost: float | None = None,
             word_snr: Sequence[float | None] | None = None) -> list[tuple[str, float]]:
        """One decoded text of a window. A call that passes every gate is held, not returned:
        end_pass() spots it once every window decoded in the same pass is in (gate 9 then sees a
        stronger copy in another bin whatever order the bins were fed in). A window decoded
        more than once (the two filter paths) keeps its lower-cost copy (the decoder's cost; the
        latest when either has none): a cleaner copy replaces what the other one held and read."""
        if self.busted_copy or self.clip_strength is not None:   # gate 4: every copy of every window, before gate S
            # the words the rule judges (CQDEW2DON is CQ DE W2DON), so a glued call counts as read
            words = tokens(split_runs(text, de_rejoin=True))
            q = self._heard.setdefault(round(freq_khz * 10), deque())
            q.append((now, window, frozenset(t for t in words if CALL_RE.match(t))))
            keep_s = max(BUSTED_S, CLIP_S) if self.clip_strength is not None else BUSTED_S
            while q and now - q[0][0] > keep_s:
                q.popleft()
            self._heard_feeds += 1
            if self._heard_feeds % BUSTED_SWEEP == 0:     # a frequency no longer fed keeps no old reads
                for k in [k for k, d in self._heard.items() if not d or now - d[-1][0] > keep_s]:
                    del self._heard[k]
        if self.morse_near:                   # gate 4: each window's calls once, by 0.1 kHz, for the near-call check
            k = round(freq_khz * 10)
            q = self._nearq.setdefault(k, deque())
            calls = frozenset(t for t in tokens(split_runs(text.upper(), de_rejoin=True)) if CALL_RE.match(t))
            if q and q[-1][1] == window:
                q[-1] = (q[-1][0], window, q[-1][2] | calls)
            elif calls:
                q.append((now, window, calls))
            while q and now - q[0][0] > NEAR_S:
                q.popleft()
        if self.freq_owner:                   # gate 13: every window's runner signs, by 0.1 kHz
            k = round(freq_khz * 10)
            q = self._signs.setdefault(k, deque())
            if not any(w == window for _, w, _ in q):     # a window's first copy, as both paths read one signal
                q.append((now, window, runner_signs(tokens(split_runs(text.upper(), de_rejoin=True)), self.triggers)))
            while q and now - q[0][0] > OWNER_S:
                q.popleft()
            self._signs_feeds += 1
            if self._signs_feeds % OWNER_SWEEP == 0:
                for k2 in [k2 for k2, d in self._signs.items() if not d or now - d[-1][0] > OWNER_S]:
                    del self._signs[k2]
        self._expire(now)
        cost = cost if cost is not None and math.isfinite(cost) else None
        kept = self._cost.get(window)
        if cost is not None and kept is not None:
            if cost >= kept:
                return []                             # gate S: the window keeps its cleaner copy
            for h in self._held:
                if h[6] == window:                    # passed every gate, now judged on the cleaner copy instead
                    log.info("spot rule %s %.1f: held call set aside, a cleaner copy of its window came in", h[1], h[2])
            self._held = [h for h in self._held if h[6] != window]
            self._calls_heard = [h for h in self._calls_heard if h[5] != window]
            self._reads = deque(r for r in self._reads if r[4] != window)
        if cost is None:
            self._cost.pop(window, None)
        else:
            self._cost[window] = cost
        if self.scp_known is not None:                # spot_rule_scp_known: the calls this window reads as a runner sends them
            toks = tokens(split_runs(text, de_rejoin=True))
            ran = set()
            for i, t in enumerate(toks):
                if t in KEYWORDS:
                    j = _sender(toks, i)
                    if j is not None:
                        ran.add(toks[j])                  # TEST M0X
                    if t == "TEST" and i > 0 and CALL_RE.match(toks[i - 1]):
                        ran.add(toks[i - 1])              # M0X TEST
                elif (t == "TU" and RAN_TU and i + 1 < len(toks) and CALL_RE.match(toks[i + 1])
                      and toks[i + 2:i + 3] != ["DE"]):
                    ran.add(toks[i + 1])                  # 5NN 14 TU M6T: a contest runner's sign after each QSO
                    # (TU N7HRK DE KB0HXL is a ragchew thanking the other station: N7HRK is not the sender)
            if ran:
                q = self._runner_reads.setdefault(round(freq_khz * 10), deque())
                q.append((now, window, frozenset(ran)))
                while q and now - q[0][0] > RAN_S:
                    q.popleft()
        forms = slash_reads(text)                     # VE2PID /W1: tokens() below splits it at the slash
        if forms:
            self._forms[window] = forms
            self._form_at[window] = (now, freq_khz)
        else:
            self._forms.pop(window, None)             # a window decoded again keeps the copy kept
            self._form_at.pop(window, None)
        apart = level_gaps(text, word_snr) if self.apart_db is not None else {}
        if apart:
            self._apart[window] = apart
        else:
            self._apart.pop(window, None)
        signed = signoffs(text, word_snr, self.apart_db) if self.signoff_min else {}
        if signed:
            self._signoffs[window] = signed
        else:
            self._signoffs.pop(window, None)
        text = " ".join(tokens(split_runs(text, de_rejoin=True)))     # CQCQDE -> CQ CQ DE
        if any(abs(freq_khz - x) <= BEACON_KHZ for x in NCDXF_KHZ):
            text = " ".join(self._ncdxf(t) for t in text.split())
        b = self._win_bin.setdefault(window, window)
        texts = self._bins.setdefault(b, {})
        texts.pop(window, None)
        texts[window] = text                          # newest last
        self._trim(texts)
        buf = self.buffer(window)
        tied = self._signoff_ties(window, buf, self._level_ties(window, buf, keyword_calls(buf, self.triggers)))
        if report is not None:
            snr = report                  # gate 9 ranks copies by the reported SNR
        for call in dict.fromkeys(t for t in text.split() if CALL_RE.match(t)):
            if snr is not None:
                self._reads.append((now, call, freq_khz, snr, window))
            if self._check(call, buf, tied, freq_khz, now, snr, window):
                self._held.append((now, call, freq_khz, snr, report, self.trace[-1][4], window))
            elif (self.all_spots and self.trace[-1][3] in CQ_GATES
                  and not any(lo <= freq_khz <= hi for lo, hi in self.notched)):
                self._calls_heard.append((now, call, freq_khz, snr, report, window))     # gates 9 and 10: end_heard()
        return []

    def _stronger(self, call: str, f: float, snr: float | None) -> bool:
        """Gate 9: another copy of the call more than 1 kHz away on the same band, that this copy
        does not beat by 6 dB: a stronger copy, or a tie (one station is not on two frequencies of
        a band)."""
        return (self.stronger_db is not None and snr is not None
                and any(c == call and MOVE_KHZ < abs(rf - f) < SAME_BAND_KHZ
                        and rs > snr - self.stronger_db for _, c, rf, rs, _ in self._reads))

    def latest(self, call: str, f: float) -> tuple[int, str] | None:
        """The newest decision kept on this call within 1 kHz of f: (gate, why), gate 0 a pass."""
        for _, rf, c, req, why in reversed(list(self.trace)):    # a copy: the feed thread asks while decoding appends
            if c == call and abs(rf - f) < MOVE_KHZ:
                return req, why
        return None

    def end_pass(self) -> list[tuple[str, float]]:
        """Spot the calls held this pass: gates 9 and 10 again, now that every window of the
        pass is in. Returns [(call, kHz)]."""
        spots: list[tuple[str, float]] = []
        held, self._held = self._held, []
        for now, call, f, snr, report, why, window in held:
            if self._stronger(call, f, snr):
                self._decide(now, f, call, 9)
                continue
            out = self._slash_form(call, window)       # VE2PID read as VE2PID/W1 here too: spot VE2PID/W1
            if self._spotted(call, out, f, now):
                self._decide(now, f, call, 10, f"spotted already as {out}")    # the other filter path of a call just spotted
                continue
            spots.append((out, f))
            for c in {call, out}:                     # gate 10 by the call read and the call sent: KE4TWI/B, KE4TWI /B
                self._last_spot[(c, int(f // 1000))] = (now, f)
            self.spot_why[(out, f)] = said(0, why)             # flush_pass takes it under the call sent
            if report is not None or snr is not None:
                self.spot_snr[out] = report if report is not None else snr      # type: ignore[assignment]
        return spots

    def _fuller_read(self, call: str, f: float, now: float) -> str:
        """Gate 4 (busted_copy): why call is held as a busted copy of a call read in more windows within
        BUSTED_KHZ in the last BUSTED_S by any bin, else "". A bin's buffer holds a few windows; the bust
        reads K1SK where the station's other bin, and its own earlier windows, read K1SX."""
        k0 = round(f * 10)
        span = round(BUSTED_KHZ * 10)
        seen: dict[str, set[int]] = {}
        for k in range(k0 - span, k0 + span + 1):
            for t, w, calls in self._heard.get(k, ()):
                if now - t <= BUSTED_S:
                    for c in calls:
                        seen.setdefault(c, set()).add(w)
        mine = len(seen.get(call, ()))
        for other, ws in seen.items():
            if (other != call and "/" not in other and len(ws) > mine and len(ws) >= BUSTED_MIN_WINDOWS
                    and fuller_copy(call, other)):
                return f"a busted copy of {other} ({len(ws)} windows, this {mine})"
        if self.clip_windows and mine:
            # a cut-off call read only in windows that also read it whole (one of a window's copies,
            # or its other words: DE EA1E TETL ... EA1EYL; CQ POTA DE W8R N ... W8RNB) is the longer call
            for other, ws in seen.items():
                if "/" not in other and clip_of(call, other) and seen[call] <= ws:
                    return f"a cut-off copy of {other}, read whole in the same windows ({mine})"
        return ""

    def _rbn_clip(self, call: str, f: float, now: float) -> str:
        """Gate 4 (spot_rule_clip_busts): why call is held as a clip of a longer call RBN knows much better
        (spot_rule.clip_of: K1AY of K1AYZ, H8A of KH8A, MX4U of 3X4U) decoded within CLIP_KHZ in the last
        CLIP_S by any copy of any window, else ""."""
        if self.clip_strength is None:
            return ""
        k0, span = round(f * 10), round(CLIP_KHZ * 10)
        heard = [self._heard]
        if self.clip_join and self.clip_peer is not None:   # the other decoder read the whole call (KB3NKL; DeepCW: B3NKL)
            heard.append(self.clip_peer._heard)
        for h, k in ((h, k) for h in heard for k in range(k0 - span, k0 + span + 1)):
            for t, _, calls in h.get(k, ()):
                if now - t <= CLIP_S:
                    for c in calls:
                        if rbn_clip_of(call, c, self.clip_strength, self.clip_keep):
                            return (f"a clip of {c}, decoded here ({self.clip_strength(c)} RBN skimmers, "
                                    f"this {self.clip_strength(call)})")
        return ""

    def _rbn_pad(self, call: str, f: float, now: float) -> str:
        """Gate 4 (spot_rule_pad_busts): why call is held as a padded copy of a call a letter shorter, else "". The
        shorter call (the last or first letter off: AA5ADK of AA5AD, W1AWX of W1AW, N7UST of N7US) was read here
        PAD_READS times in CLIP_S by either chorus decoder, RBN knows it (CLIP_MIN skimmers, CLIP_RATIO_END times
        call's), and MASTER.SCP does not list call: a real VA3RAC, N3HEE or W2FU has a clip RBN hears more."""
        if not self.pad_busts or self.clip_strength is None or self.pad_keep is None or "/" in call or self.pad_keep(call):
            return ""
        shorts = [s for s in (call[:-1],) if call[-1:] in PAD_LETTERS and len(s) >= 3 and CALL_RE.match(s)]
        if not shorts:
            return ""
        rules = [self] + ([self.clip_peer] if self.clip_peer is not None and self.ledger is None else [])   # the ledger has both
        mine = self.clip_strength(call)
        for s in shorts:
            n = self.clip_strength(s)
            if n < CLIP_MIN or n < CLIP_RATIO_END * mine:
                continue
            reads = {s: sum(r._pad_reads(s, f, now) for r in rules)}
            if reads[s] >= PAD_READS and n >= CLIP_MIN and n >= CLIP_RATIO_END * mine:
                why = f"a padded copy of {s}, read here {reads[s]} times ({n} RBN skimmers, this {mine})"
                log.info("SPOT RULE pad-bust held %s %.1f kHz: %s", call, f, why)
                return why
        return ""

    def _pad_reads(self, call: str, f: float, now: float) -> int:
        """spot_rule_pad_busts: the windows that read call within CLIP_KHZ of f in the last CLIP_S."""
        k0, span = round(f * 10), round(CLIP_KHZ * 10)
        return len({(k, w) for k in range(k0 - span, k0 + span + 1) for t, w, calls in self._heard.get(k, ())
                    if now - t <= CLIP_S and call in calls})

    def end_heard(self) -> list[tuple[str, float, float | None]]:
        """aggregator-cq-only-off, after end_pass(): the calls heard this pass, every gate but 5 to 8 passed, not
        spotted or heard there in the last 10 min. Returns [(call, kHz, SNR)]; never an RBN spot."""
        out: list[tuple[str, float, float | None]] = []
        heard, self._calls_heard = self._calls_heard, []
        for now, call, f, snr, report, window in heard:
            key = (call, int(f // 1000))
            recent = any(last and now - last[0] < RESPOT_S and abs(f - last[1]) < MOVE_KHZ
                         for last in (self._last_spot.get(key), self._last_heard.get(key)))
            if recent or self._stronger(call, f, snr):
                continue
            self._last_heard[key] = (now, f)
            out.append((self._slash_form(call, window), f, report if report is not None else snr))
        return out

    def _morse_rival(self, call: str, f: float, now: float) -> str:
        """Gate 4 (spot_rule_morse_near): a call one Morse error from this one, heard within NEAR_KHZ in the last NEAR_S
        and read in more windows (or as many, and on the known-call list when this one is not): this reading is its
        bust. Read counts first, so a well-read call is never held behind a dictionary look-alike read less."""
        k0, span = round(f * 10), round(NEAR_KHZ * 10)
        mine, other = set(), {}
        for k in range(k0 - span, k0 + span + 1):
            for t, w, calls in self._nearq.get(k, ()):
                if now - t > NEAR_S:
                    continue
                if call in calls:
                    mine.add(w)
                for c in calls:
                    if c != call:
                        other.setdefault(c, set()).add(w)
        best = ""
        for c, ws in other.items():
            if "/" in c or not morse_near(call, c):
                continue
            more = len(ws) > len(mine)
            same = len(ws) == len(mine) and self.listed is not None and self.listed(base(c)) and not self.listed(base(call))
            if (more or same) and (not best or len(ws) > len(other[best])):
                best = c
        return best

    def _check(self, call: str, buf: list[str], tied: list[tuple[int, str, bool]],
               f: float, now: float, snr: float | None, window: int = -1) -> bool:
        if self.morse_near and "/" not in call and not self.beacon(call, f) and not self._read_as_b(call, window):
            rival = self._morse_rival(call, f, now)
            if rival:
                return self._decide(now, f, call, 4, f"one Morse error from {rival}, read more")
        if ("/" not in call and (self.busted_copy or self.clip_strength is not None) and not self.beacon(call, f)
                and not self._read_as_b(call, window)):     # a beacon skips it, as it skips gate 4
            fuller = ((self._fuller_read(call, f, now) if self.busted_copy else "") or self._rbn_clip(call, f, now)
                      or self._rbn_pad(call, f, now))
            if fuller:
                return self._decide(now, f, call, 4, fuller)
        b = base(call)
        if not STRUCT_RE.match(b):
            return self._decide(now, f, call, 1)
        if US_NO_CALL.match(b):
            return self._decide(now, f, call, 1, f"no US call has four letters after its digit ({b[:-1]} and a letter run on?)")
        if call in self.banned or b in self.banned:
            return self._decide(now, f, call, 2)
        beacon = self.beacon(call, f) or self._read_as_b(call, window)
        if self.beacon_homes and (call.endswith("/B") or self._read_as_b(call, window)) and b in self.beacon_homes \
                and not near_listed(b, f, self.beacon_homes):
            # a /B beacon decoded far from every frequency RBN lists it on: an image or a spur of a strong
            # one (12-02, AG8Y/B of 28281.0 read on 28071.0 and 28091.0 while the RX888 overloaded)
            listed = self.beacon_homes[b]
            at = ", ".join(f"{x:.1f}" for x in ((listed,) if isinstance(listed, (int, float)) else listed))
            return self._decide(now, f, call, 12, f"a listed beacon away from its frequency ({at} kHz)")
        if (self.scp is not None and not beacon and not (self.scp(call) or self.scp(b))
                and (self.listed is None or not self.listed(b))):     # a known call needs no SCP entry
            return self._decide(now, f, call, 2, "not in SCP" if self.listed is None else "not in SCP or the known calls")
        known = self.known_beacon(call, f)
        kind = self.shape(b)
        unlisted = (self.listed is not None and not self.listed(b)
                    and not (self.scp_known is not None and self.scp_known(b) and self._ran(call, f, now) >= RAN_WINDOWS))
        need = (BEACON_READS if known
                else READS[kind] + LEVEL_READS[self.level] + (UNLISTED_READS if unlisted else 0))
        n = self._call_reads(call, buf, f, now)
        if n < need:
            why = f"{kind or 'no'} pattern, {self.level}{', not listed' if unlisted else ''}"
            return self._decide(now, f, call, 3, f"{n} of {need} reads ({why})")
        if not beacon:      # gate 12: a beacon has no rival (noise words, its grid)
            if self.clip_known and self.listed is not None and not self.listed(b):
                # read split by a gap into a known call most times (CQ POTA DE N2V GA: N2VGA): a cut-off copy.
                # Only ever against the call judged: a caller split the same way never gains a runner's rival reads
                # not right after CQ or TEST, where a runner's own call stands (CQ C4W W, C4WW known); not the
                # buffer's last word (the window's edge cut it); not when the next word starts with it (C4W W W6YA)
                split = Counter(buf[i] + buf[i + 1] for i in range(len(buf) - 2)
                                if buf[i] == call and (i == 0 or buf[i - 1] not in ("CQ", "TEST"))
                                and buf[i + 1].isalpha() and len(buf[i + 1]) <= 3
                                and not set(buf[i + 1]) <= CLIP_EXTRA_NOISE and not buf[i + 2].startswith(buf[i + 1])
                                and CALL_RE.match(buf[i] + buf[i + 1]) and self.listed(buf[i] + buf[i + 1]))
                if split:
                    whole, n_split = split.most_common(1)[0]
                    if 2 * n_split >= buf.count(call):
                        return self._decide(now, f, call, 4, f"read split from {whole}, a known call ({n_split} of {buf.count(call)})")
            counts = best_reads(buf)
            longer = next((t for t in counts if counts[t] > 0 and clip_of(call, t)), None)
            if longer:
                return self._decide(now, f, call, 4, f"a cut-off copy of {longer}")
            mine = max(counts[call], self._call_reads(call, buf, f, now))
            # neither W1AW/7 nor a cut-off copy (C6X of NC6X) is a rival
            # where the buffer shows contest traffic (TEST), a rival counts its reads one character off it:
            # a loud caller on top of a runner read garbled is no runner. Elsewhere gate 4 is unchanged.
            fuzzy = self.fuzzy_rival and "TEST" in buf
            rival = max(((rival_reads(counts, call, t) if fuzzy and c > 0 else c, t)
                         for t, c in counts.items()
                         if base(t) != base(call) and not clip_of(t, call)), default=(0, ""))
            if rival[0] >= mine:
                return self._decide(now, f, call, 4, f"{rival[1]} read {rival[0]}x, this {mine}x")
        kw = None
        if not beacon:
            mine = [(k, other) for i, k, other in tied if buf[i] == call]
            kw = next((k for k, other in mine if not other), None)
            if kw is None and mine:
                return self._decide(now, f, call, 8)
            if kw is None and not any(t in self.triggers for t in buf):
                return self._decide(now, f, call, 5)
            if kw is None:
                return self._decide(now, f, call, 7)
        if self._stronger(call, f, snr):
            return self._decide(now, f, call, 9)
        if self._spotted(call, self._slash_form(call, window), f, now):
            return self._decide(now, f, call, 10)
        if any(lo <= f <= hi for lo, hi in self.notched):
            return self._decide(now, f, call, 11, "notched frequency")
        if self.freq_owner and not beacon and "/" not in call:
            owned = self._owned(call, f, now)
            mine = [j for j, _, _ in tied if j < len(buf) and buf[j] == call]
            if (not owned and self.run_owner and mine and all(garbled_tie(buf, j) for j in mine)
                    and not clean_runner_sign(buf, call)):
                owned = self._run_owned(call, f, now)      # tied only through a garbled word: a runner's caller?
            if owned:
                return self._decide(now, f, call, 13, owned)
        return self._decide(now, f, call, 0, f"Spotted {'beacon' if beacon else kw}, {n} reads")

    def _owned(self, call: str, f: float, now: float) -> str:
        """Gate 13: why call is held because another call runs its frequency, else "". The owner signs on
        the call's 0.1 kHz OWNER_MIN times or more in the last OWNER_S, OWNER_RATIO times the call's own signs
        (within 0.1 kHz, its near copies counted with it), and signed in the last OWNER_NOW: a caller in a
        pileup, read with CQ TEST around his call, never signs a QSO there himself. A near copy of a call that
        signs that much more is a bust of it (C4C of EC4C), never the longer of a call and its cut-off copy."""
        k0 = round(f * 10)
        call = base(call)

        # chorus4: both decoders' signs (the ledger's rules are peers), each stamped by when it was sent
        rules = [self] + ([self.peer] if self.ledger is not None and self.peer is not None else [])

        def tally(slots):
            t: Counter[str] = Counter()
            for k in slots:
                for u, _, sg in (x for r in rules for x in r._signs.get(k, ())):
                    if now - u <= OWNER_S:
                        for c, n in sg.items():
                            t[base(c)] += n        # a portable form signs for its station (TK/S57C is S57C)
            return t
        here = tally([k0])
        wide = tally([k0 - 1, k0, k0 + 1])
        same = {c for c in set(wide) | set(here) if near_copy(c, call)}
        mine, mine_exact = sum(wide[c] for c in same), wide[call]
        best = max(((wide[c], c) for c in same
                    if c != call and not (call.startswith(c) or call.endswith(c))), default=(0, ""))
        if best[0] >= OWNER_MIN and best[0] >= OWNER_RATIO * max(mine_exact, 1):
            return f"a copy of {best[1]}, the call signing on this frequency ({best[0]} signs, this {mine_exact})"
        last: dict[str, float] = {}
        for u, _, sg in (x for r in rules for x in r._signs.get(k0, ())):
            if now - u <= OWNER_S:
                for c in sg:
                    last[base(c)] = max(last.get(base(c), 0.0), u)
        owners = {}
        for c in here:
            if c in same:
                continue
            group = [x for x in here if x not in same and near_copy(x, c)]
            if now - max(last.get(x, 0.0) for x in group) <= OWNER_NOW:
                owners[c] = sum(here[x] for x in group)
        owner = max(((v, c) for c, v in owners.items()), default=(0, ""))
        if owner[0] >= OWNER_MIN and owner[0] >= OWNER_RATIO * max(mine, 1):
            return f"{owner[1]} runs this frequency ({owner[0]} signs in {int(OWNER_S)} s, this {mine})"
        return ""

    def _run_owned(self, call: str, f: float, now: float) -> str:
        """spot_rule_run_owner (gate 13): why call is held as a caller, else "". Another call was read as a runner
        (gate 13's signs) within RUN_OWNER_KHZ in the last RUN_OWNER_S, by this decoder or the chorus's other one,
        RUN_OWNER_MIN times or more, before this call's first sign there; asked only for a call tied through a mangled
        word (garbled_tie), so a runner's own clean CQ is never held. A
        caller answering through a garbled copy of the runner's call reads as tied to the runner's CQ
        (CQ T WI IPA KT4XN: W4SPR, read clean by DeepCW as CQ CWT W4SPR KT4XN); the runner was there first."""
        call = base(call)
        span = round(RUN_OWNER_KHZ * 10)
        k0 = round(f * 10)
        first: dict[str, float] = {}
        n: Counter[str] = Counter()
        for rule in (self, self.peer):
            if rule is None:
                continue
            for k in range(k0 - span, k0 + span + 1):
                for u, _, sg in rule._signs.get(k, ()):
                    if now - u <= RUN_OWNER_S:
                        for c, m in sg.items():
                            c = base(c)
                            n[c] += m
                            first[c] = min(first.get(c, u), u)
        mine = sum(v for c, v in n.items() if near_copy(c, call))
        mine_first = min((first[c] for c in n if near_copy(c, call)), default=now)
        best = max(((v, c) for c, v in n.items() if not near_copy(c, call)), default=(0, ""))
        if best[0] >= RUN_OWNER_MIN and first[best[1]] < mine_first:   # (the call's own count: its garbled ties)
            return (f"{best[1]} runs this frequency, there first ({best[0]} runner reads in {int(RUN_OWNER_S)} s "
                    f"by either decoder, this {mine})")
        return ""

    def _spotted(self, call: str, out: str, f: float, now: float) -> bool:
        """Gate 10: the call, as read or as sent, was spotted on this band in the last RESPOT_S, within MOVE_KHZ."""
        for c in {call, out}:
            last = self._last_spot.get((c, int(f // 1000)))
            if last and now - last[0] < RESPOT_S and abs(f - last[1]) < MOVE_KHZ:
                return True
        return False

    def _call_reads(self, call: str, buf: list[str], f: float, now: float) -> int:
        """Gates 3 and 4: the call's reads in its buffer (spot_rule3 also counts its log of decodes)."""
        return reads(call, buf)

    def _ran(self, call: str, f: float, now: float) -> int:
        """spot_rule_scp_known (gate 3): the windows of any bin within RAN_KHZ in the last RAN_S that read the call with
        CQ or TEST (after the keyword, or right before TEST) as a runner sends it. A caller sends his call alone or after
        the runner's call. Contest calls (M6T, M0X, E2M, B0A) are rarely on RBN in the days before a contest, so they are
        off the known call list and needed an extra read; MASTER.SCP lists them. Waiving the extra read for every
        MASTER.SCP call also let callers through (12 of 19 new unconfirmed on 12 recorded hours); runners' reads only,
        one (a clip)."""
        k0 = round(f * 10)
        span = round(RAN_KHZ * 10)
        return len({w for k in range(k0 - span, k0 + span + 1) for t, w, calls in self._runner_reads.get(k, ())
                    if now - t <= RAN_S and call in calls})

    def _slash_form(self, call: str, window: int) -> str:
        """The call as it goes out: a base call whose portable form (VE2PID/W1, TI5/VA3RA) was read
        in SLASH_MIN windows or more of its signal's buffer goes out in that form, as other skimmers
        spot it (spot_rule.RepeatSpotRule._slash_form). The gates judge the base call, read as
        tokens() reads it; one read of a form is not enough, a suffix garbled once would send a
        wrong call."""
        if "/" in call:
            return call
        wins: dict[str, list[int]] = {}       # form -> [windows, reads], in the order first read
        for w in sorted(self._form_windows(window)):
            for form, n in self._forms.get(w, Counter()).items():
                if call in form.split("/"):
                    got = wins.setdefault(form, [0, 0])
                    got[0] += 1
                    got[1] += n
        # most windows, then most reads, then the form read first: never set order, which changes
        # from run to run (KW5CW/P or KW5CW/PAR, read in as many windows)
        best = max(wins.items(), key=lambda kv: kv[1], default=(call, [0, 0]))
        return best[0] if best[1][0] >= SLASH_MIN else call

    def last_spots(self) -> list[list]:
        return [[c, mhz, t, f] for (c, mhz), (t, f) in self._last_spot.items()]

    def restore_last_spots(self, rows: list, now: float) -> int:
        kept = 0
        for row in rows:
            try:
                call, mhz, t, f = str(row[0]), int(row[1]), float(row[2]), float(row[3])
            except (TypeError, ValueError, IndexError):
                continue
            if 0 <= now - t < RESPOT_S:
                self._last_spot[(call, mhz)] = (t, f)
                kept += 1
        return kept
