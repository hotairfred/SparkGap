"""spot_rule4: the spot rule for a streaming chorus, written for the frequency ledger (cw_decoder chorus4).

No windows. Both decoders' words reach the rule through one ledger (freq_ledger.Ledger), each placed by when its audio
was sent. A call read on a frequency becomes a candidate; it is judged once its evidence has settled (every decoder
that is working the band has decoded past the call's audio), on what the ledger holds, and the verdict is logged:

    RULE4 spot K1ABC 14025.0: CQ, 3 reads (itila3 2, DeepCW 1)
    RULE4 hold W9XYZ 14025.1: owner: K1ABC runs this frequency (6 signs in 300 s, this 0)

The questions, in order (the first that fails holds the call):
  shape    a callsign at all (letters, a digit, a suffix; no US call with four letters after its digit)
  listed   not on the node's bad-calls list, not on a notched frequency
  beacon   a listed beacon only on its own frequency (and it needs no CQ: it sends its call)
  reads    read often enough, by the pattern of its prefix (patt3ch) and whether RBN knows it
  fresh    its latest read is not stale (an old batch handed over late)
  whole    it is not a piece or a copy of a better call on the frequency: a clip, a call with a letter too many, a
           call one Morse element from one read more, a call split by a gap (N8C, then T)
  chorus   a call only one decoder read: itila3 alone where DeepCW read it another way or listened and read nothing
           like it; DeepCW alone without a second voice (the extractor)
  runner   it was read as a runner: next to CQ or TEST, or signing a QSO, with no other call in between
  owner    no other call runs the frequency (either decoder's runner signs)
  image    no stronger copy of it at the same moment elsewhere (an image or a splatter)
  repeat   not spotted within 1 kHz in the last 10 minutes

This module has no code from spot_rule, spot_rule2 or spot_rule3: it is written against the ledger. Those rules' measured
cases are its tests (tests/test_spot_rule4.py).
"""
from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Callable, Iterable

log = logging.getLogger(__name__)

# ---- words -------------------------------------------------------------------------------------------------------

RUNNER_WORDS = frozenset({"CQ", "TEST"})                 # a runner sends these with his call
SIGN_WORDS = frozenset({"TU", "R", "RR", "5NN", "599", "EE", "73"})   # QSO traffic around a runner's call
GLUE_HEADS = ("TEST", "CQ", "DE", "TU")                  # decoders glue these onto a call: DEK1ABC, CQK1ABC, TUK1ABC
GLUE_TAILS = ("TEST", "CQ")                              # K1ABCTEST, K1ABCCQ
NOT_CALLS = frozenset({"CQ", "TEST", "DE", "TU", "QRZ", "QRL", "POTA", "SOTA", "WWFF", "IOTA", "NR", "UR", "RST", "BK",
                       "KN", "SK", "AR", "AS", "AGN", "PSE", "TNX", "TKS", "GM", "GA", "GE", "GN", "OP", "HR", "ES"})

_BASE = r"(?:[A-Z]{1,2}|[0-9][A-Z]{1,2}|[A-Z][0-9][A-Z]?)[0-9]{1,4}[A-Z]{1,5}"
_CALL = re.compile(rf"^(?:[A-Z0-9]{{1,4}}/)?{_BASE}(?:/(?:[A-Z0-9]{{1,4}}))?$")
_US = re.compile(r"^(?:A[A-L]|[KNW][A-Z]?)[0-9]([A-Z]+)$")


def is_call(tok: str) -> bool:
    """A callsign's shape: an optional prefix/, a base (prefix, digit, suffix), an optional /suffix; not a keyword."""
    if tok in NOT_CALLS or len(tok) < 3 or not _CALL.match(tok):
        return False
    m = _US.match(home(tok))
    return not (m and len(m.group(1)) > 3)              # no US call has four letters after its digit


def home(call: str) -> str:
    """The station a call names: its longest /-part (W1AW of W1AW/4, S57C of TK/S57C)."""
    return max(call.split("/"), key=len) if "/" in call else call


def split_word(word: str) -> list[str]:
    """One decoder word as tokens: upper case, punctuation a break, a keyword glued onto a call split off."""
    out: list[str] = []
    for part in re.split(r"[^A-Z0-9/?]+", word.upper()):
        if not part:
            continue
        for head in GLUE_HEADS:
            if part.startswith(head) and part != head and is_call(part[len(head):]):
                out += [head, part[len(head):]]
                break
        else:
            for tail in GLUE_TAILS:
                if part.endswith(tail) and part != tail and is_call(part[:-len(tail)]):
                    out += [part[:-len(tail)], tail]
                    break
            else:
                out.append(part)
    return out


# ---- prefix patterns (RBN's patt3ch.lst: "+" active, @ a letter, # a digit) --------------------------------------


class Patterns:
    def __init__(self, lines: Iterable[str] = ()) -> None:
        self._by_len: dict[int, list[tuple[re.Pattern[str], bool]]] = defaultdict(list)
        for line in lines:
            line = line.rstrip("\r\n")
            if len(line) < 3 or not line[2:].strip():
                continue
            pat = line[2:].strip()
            rx = re.compile("^" + "".join("[A-Z]" if c == "@" else "[0-9]" if c == "#" else re.escape(c) for c in pat) + "$")
            self._by_len[len(pat)].append((rx, line[0] == "+"))

    @classmethod
    def load(cls, path: str) -> "Patterns":
        try:
            with open(path, errors="replace") as f:
                return cls(f)
        except OSError:
            return cls()

    def kind(self, call: str) -> str | None:
        """"active", "rare" or None (no pattern): how common the call's shape is on the air."""
        hit = None
        for rx, active in self._by_len.get(len(call), ()):
            if rx.match(call):
                if active:
                    return "active"
                hit = "rare"
        return hit


# ---- the rule ----------------------------------------------------------------------------------------------------

NEED = {"active": 2, "rare": 3, None: 5}   # reads a call needs, by its prefix pattern...
NEED_UNKNOWN = 1        # ...one more when RBN has not heard it lately
NEED_BEACON = 1         # a listed beacon at home sends its call once a slot
SPAN_KHZ = 0.15         # a station's reads, either decoder, land within this of each other
EVIDENCE_S = 300.0      # reads and runner signs count this far back in audio
TIE_WORDS = 3           # a runner word counts this many words before the call...
TIE_GAP_S = 6.0         # ...and this close in audio
STALE_S = 60.0          # a call whose freshest read ended this long ago (beyond the decoders' lag) is old
OWNER_SIGNS = 4         # another call runs a frequency: this many runner signs...
OWNER_RATIO = 3.0       # ...this many times the call's own...
OWNER_RECENT_S = 90.0   # ...and one of them this recent
IMAGE_KHZ = (1.0, 40.0)  # a stronger copy this far away...
IMAGE_S = 30.0          # ...at the same moment...
IMAGE_DB = 6.0          # ...this much louder is the real one
REPEAT_S = 615.0        # one spot per call per 10 minutes (RBN's clock is the upload)
REPEAT_KHZ = 1.0        # ...unless it moved this far
CLIP_MIN = 10           # a longer call RBN heard on this many skimmers a day...
CLIP_RATIO = 2.0        # ...and this many times the short call's: the short one is a clip
JOIN_GAP_S = 3.0        # a word this close to a call may be the rest of it
JOIN_WORDS = frozenset({"DE", "TU", "CQ", "TEST", "BK", "KN", "SK", "AR", "R", "RR", "UR", "5NN", "599", "NN", "73", "K"})
SETTLE_MAX_S = 45.0     # a call never waits longer than this for the decoders to catch up
VOICE_S = 180.0         # a DeepCW-alone call's second voice (the extractor) counts this far back...
VOICE_KHZ = 0.3         # ...and this near
LISTEN_S = 30.0         # DeepCW decoding within this of an itila3-alone call's reads is listening there


@dataclass
class Verdict:
    call: str
    khz: float
    spot: bool
    gate: str
    why: str
    reads: dict[str, int] = field(default_factory=dict)


class Rule4:
    """The ledger's spot rule. Feed it every read (on_read), call tick(now) on every pass; it returns the verdicts that
    settled. Logs each one."""

    def __init__(self, ledger, patterns: Patterns, known: Callable[[str], bool] = lambda c: False,
                 scp: Callable[[str], bool] = lambda c: False, rbn_skimmers: Callable[[str], int] = lambda c: 0,
                 banned: Iterable[str] = (), notched: Iterable[tuple[float, float]] = (),
                 beacons: dict[str, object] | None = None) -> None:
        self.ledger = ledger
        self.patterns = patterns
        self.known, self.scp, self.rbn = known, scp, rbn_skimmers
        self.banned = frozenset(banned)
        self.notched = [tuple(n) for n in notched]
        self.beacons = dict(beacons or {})
        self._pending: dict[tuple[str, int], tuple[float, float, float]] = {}   # (call, 0.1 kHz) -> (t1, khz, seen)
        self._spots: dict[str, list[tuple[float, float]]] = defaultdict(list)   # call -> [(when, khz)]
        self._voices: list[tuple[float, float, str]] = []    # the DeepCW extractor's calls: (when, khz, call)
        self.verdicts: list[Verdict] = []

    # -- input --
    def on_read(self, r) -> None:
        for tok in split_word(r.word):
            if is_call(tok):
                key = (tok, round(r.khz * 10))
                old = self._pending.get(key)
                if old is None or r.t1 > old[0]:
                    self._pending[key] = (r.t1, r.khz, r.seen if old is None else old[2])

    def on_second_voice(self, call: str, khz: float, now: float) -> None:
        """A call the DeepCW extractor named: a DeepCW-alone call's second voice."""
        self._voices.append((now, khz, call.upper()))
        while self._voices and now - self._voices[0][0] > 2 * VOICE_S:
            self._voices.pop(0)

    def tick(self, now: float) -> list[Verdict]:
        out = []
        for key, (t1, khz, seen) in list(self._pending.items()):
            if self.ledger.settled(t1, khz, now, only=self._wait_for(key[0], khz, t1)) or now - seen >= SETTLE_MAX_S:
                del self._pending[key]
                v = self.judge(key[0], khz, now)
                if v is not None:
                    out.append(v)
        return out

    # -- evidence --
    def _reads(self, call: str, khz: float, now: float, span: float = SPAN_KHZ):
        return [r for r in self.ledger.near(khz, span, since=now - EVIDENCE_S) if call in split_word(r.word)]

    def _wait_for(self, call: str, khz: float, t1: float) -> tuple[str, ...]:
        """A call both decoders read lately waits for the decoder that read it last; one only one read waits for both."""
        srcs = {r.src for r in self.ledger.near(khz, SPAN_KHZ, since=t1 - 120.0) if call in split_word(r.word)}
        return tuple(srcs) if len(srcs) >= 2 else ("i", "d")

    def _stream(self, r, before_s: float = 30.0, after_s: float = 10.0):
        """r's own decoder's words around it, in audio order, as (token, t0, t1) with r's token position."""
        rs = [x for x in self.ledger.near(r.khz, 0.0) if x.bin == r.bin and x.src == r.src
              and r.t0 - before_s <= x.t0 <= r.t1 + after_s]
        toks, at = [], None
        for x in rs:
            for tok in split_word(x.word):
                if x is r and at is None and is_call(tok):
                    at = len(toks)
                toks.append((tok, x.t0, x.t1))
        return toks, at

    def _runner_tie(self, call: str, reads) -> tuple[str, str]:
        """How the call was read as a runner: ("CQ", "") when a runner word stands within TIE_WORDS before it (or TEST
        right after it) with no other call in between; ("", other) when only another call stands between; ("", "")
        when no runner word is near."""
        blocked = ""
        for r in reads:
            toks, at = self._stream(r)
            if at is None or toks[at][0] != call:
                continue
            t0 = toks[at][1]
            for j in range(at - 1, max(-1, at - 1 - TIE_WORDS), -1):
                tok, _, e = toks[j]
                if t0 - e > TIE_GAP_S:
                    break
                if tok in RUNNER_WORDS or tok == "DE":
                    return ("DE" if tok == "DE" else tok, "")
                if is_call(tok) and home(tok) != home(call):
                    blocked = blocked or tok
                    break
            if at + 1 < len(toks) and toks[at + 1][0] == "TEST" and toks[at + 1][1] - toks[at][2] <= TIE_GAP_S:
                return ("TEST", "")
            if at > 0 and toks[at - 1][0] == "TU" and (at + 1 >= len(toks) or toks[at + 1][0] in RUNNER_WORDS | {"K"}):
                return ("TU", "")            # a runner signs a QSO: TU K1ABC (TEST)
        return ("", blocked)

    def _signs(self, khz: float, now: float) -> tuple[Counter, dict[str, float]]:
        """Each call's runner signs on this 0.1 kHz, either decoder, the last EVIDENCE_S: CQ or TEST before it, TEST after,
        TU before it; and when each last signed."""
        signs: Counter = Counter()
        last: dict[str, float] = {}
        seen = set()
        for r in self.ledger.near(khz, 0.05, since=now - EVIDENCE_S):
            for tok in split_word(r.word):
                if not is_call(tok):
                    continue
                toks, at = self._stream(r, 8.0, 4.0)
                if at is None:
                    continue
                before = [t for t, _, _ in toks[max(0, at - 2):at]]
                after = [t for t, _, _ in toks[at + 1:at + 2]]
                if (set(before) & (RUNNER_WORDS | {"TU"})) or "TEST" in after:
                    k = (r.src, r.bin, round(r.t0, 1), tok)
                    if k not in seen:
                        seen.add(k)
                        signs[home(tok)] += 1
                        last[home(tok)] = max(last.get(home(tok), 0.0), r.t1)
        return signs, last

    # -- the questions --
    def judge(self, call: str, khz: float, now: float) -> Verdict | None:
        h = home(call)
        reads = self._reads(call, khz, now)
        by = Counter(r.src for r in reads)
        n = {"i": by["i"], "d": by["d"]}

        def verdict(spot: bool, gate: str, why: str) -> Verdict:
            v = Verdict(call, khz, spot, gate, why, n)
            names = f"itila3 {n['i']}, DeepCW {n['d']}"
            log.info("RULE4 %s %s %.1f: %s%s (%s)", "spot" if spot else "hold", call, khz,
                     "" if spot else gate + ": ", why, names)
            self.verdicts.append(v)
            return v

        if not reads:
            old = [r for r in self.ledger.near(khz, SPAN_KHZ) if call in split_word(r.word)]
            if old:      # read, but only longer ago than the evidence counts: an old batch handed over late
                return verdict(False, "fresh", f"its freshest read ended {now - max(r.t1 for r in old):.0f} s ago")
            return None
        if call in self.banned or h in self.banned:
            return verdict(False, "listed", "on the bad calls list")
        if any(lo <= khz <= hi for lo, hi in self.notched):
            return verdict(False, "listed", "notched frequency")
        beacon = self._beacon(call, khz)
        if beacon == "away":
            return verdict(False, "beacon", "a listed beacon away from its frequency")
        kind = self.patterns.kind(h)
        unknown = not (self.known(h) or self.scp(h))
        need = NEED_BEACON if beacon else NEED[kind] + (NEED_UNKNOWN if unknown else 0)
        got = max(n["i"], n["d"])     # one decoder must read it often enough on its own: two single garbled reads are not two
        if got < need:
            return verdict(False, "reads", f"{got} of {need} ({kind or 'no'} pattern{', unknown to RBN' if unknown else ''})")
        lag = max(self.ledger.lag("i", khz) or 0.0, self.ledger.lag("d", khz) or 0.0)
        freshest = max(r.t1 for r in reads)
        if now - freshest > STALE_S + lag:
            return verdict(False, "fresh", f"its freshest read ended {now - freshest:.0f} s ago")
        if not beacon:
            why = self._not_whole(call, khz, now, reads)
            if why:
                return verdict(False, "whole", why)
            why = self._chorus(call, khz, now, reads, n)
            if why:
                return verdict(False, "chorus", why)
            kw, blocked = self._runner_tie(call, reads)
            if not kw:
                return verdict(False, "runner", f"the runner word follows {blocked}" if blocked else "never read with CQ or TEST")
            signs, last = self._signs(khz, now)
            mine = signs[h]
            owner = max(((v, c) for c, v in signs.items() if c != h and not self._same_station(c, h)), default=(0, ""))
            if (owner[0] >= OWNER_SIGNS and owner[0] >= OWNER_RATIO * max(mine, 1)
                    and now - last.get(owner[1], 0.0) <= OWNER_RECENT_S + lag):
                return verdict(False, "owner", f"{owner[1]} runs this frequency ({owner[0]} signs in {EVIDENCE_S:.0f} s, this {mine})")
        else:
            kw = "beacon"
        if self._stronger_elsewhere(call, khz, now, reads):
            return verdict(False, "image", "a stronger copy elsewhere at the same moment")
        if any(now - t < REPEAT_S and abs(f - khz) < REPEAT_KHZ for t, f in self._spots[h]):
            return verdict(False, "repeat", "spotted in the last 10 minutes")
        self._spots[h].append((now, khz))
        return verdict(True, "", f"{kw}, {got} reads")

    def _chorus(self, call: str, khz: float, now: float, reads, n: dict[str, int]) -> str:
        """Why a call only one decoder read is held, else "". Both decoders read it: nothing to ask. itila3 alone: held
        where DeepCW read a near call (the same station another way) or decoded there and read nothing like it. DeepCW
        alone: held without a second voice, the extractor naming it close by."""
        if n["i"] and n["d"]:
            return ""
        h = home(call)
        if n["i"]:
            t_lo, t_hi = min(r.t0 for r in reads) - LISTEN_S, max(r.t1 for r in reads) + LISTEN_S
            dcw = [r for r in self.ledger.near(khz, SPAN_KHZ, since=t_lo, src="d") if r.t0 <= t_hi]
            near = Counter(tok for r in dcw for tok in split_word(r.word)
                           if is_call(tok) and tok != call and (self._same_station(home(tok), h) or _morse_close(tok, call)))
            if near:
                other, k = near.most_common(1)[0]
                return f"itila3 alone, DeepCW read {other} there ({k}x)"
            if dcw:
                return "itila3 alone, DeepCW decoded there and read nothing like it"
            return ""
        if any(abs(f - khz) <= VOICE_KHZ and home(c) == h and now - t <= VOICE_S for t, f, c in self._voices):
            return ""
        return "DeepCW alone, no second voice (itila3 or the extractor)"

    def _beacon(self, call: str, khz: float) -> str:
        """"home", "away" or "" (not a listed beacon)."""
        listed = self.beacons.get(call)
        if listed is None and call.endswith("/B"):
            listed = self.beacons.get(home(call))
        if listed is None:
            return ""
        freqs = listed if isinstance(listed, (list, tuple, set)) else (listed,)
        return "home" if any(abs(float(f) - khz) <= 1.0 for f in freqs) else "away"

    @staticmethod
    def _same_station(a: str, b: str) -> bool:
        """a and b one station read two ways: one inside the other (a clip), or one character apart."""
        if a in b or b in a:
            return True
        if len(a) == len(b):
            return sum(x != y for x, y in zip(a, b)) <= 1
        return False

    def _not_whole(self, call: str, khz: float, now: float, reads) -> str:
        """Why call is a piece or a copy of a better call on this frequency, else ""."""
        others = Counter()
        for r in self.ledger.near(khz, 0.3, since=now - EVIDENCE_S):
            for tok in split_word(r.word):
                if is_call(tok) and tok != call:
                    others[tok] += 1
        mine = len(reads)
        mine_rbn = self.rbn(call)
        h = home(call)
        for other, m in others.most_common():
            if "/" in other:
                continue
            d = len(other) - len(call)
            clip = (other.startswith(call) and 1 <= d <= 3) or (other.endswith(call) and 1 <= d <= 2)
            if clip and not self.scp(h):
                n_long = self.rbn(other)
                if n_long >= CLIP_MIN and n_long >= CLIP_RATIO * mine_rbn:
                    return f"a clip of {other}, read here ({n_long} RBN skimmers, this {mine_rbn})"
            if (d == -1 and call.endswith("K") and call[:-1] == other and not self.scp(h) and m >= 2
                    and self.rbn(other) >= CLIP_MIN and self.rbn(other) >= CLIP_RATIO * mine_rbn):
                return f"{other} with a K glued on (read here {m} times)"
            if d == 0 and m > mine and m >= 3 and _morse_close(call, other):
                return f"a busted copy of {other} ({m} reads, this {mine})"
        joined = self._joined(call, khz, reads)
        if joined:
            return joined
        return self._best_reading(call, reads)

    def _best_reading(self, call: str, reads) -> str:
        """Why the call is not the best reading of its signal, else "": in the decoder bins that read it (one bin, one
        signal), another call read at least as often. A runner and his caller share a frequency but not a bin. A clip,
        the portable form or the same station's other reading is no rival."""
        h = home(call)
        for src, b in {(r.src, r.bin) for r in reads}:
            counts = Counter(tok for x in self.ledger.near(reads[0].khz, SPAN_KHZ) if x.src == src and x.bin == b
                             for tok in split_word(x.word) if is_call(tok))
            mine = counts[call]
            for other, m in counts.most_common(3):
                if other == call or home(other) == h or other in call or call in other:
                    continue
                if m >= mine and m >= 2:
                    name = {"i": "itila3", "d": "DeepCW"}[src]
                    return f"not the best reading: {name} read {other} {m}x in the same signal, this {mine}x"
        return ""

    def _joined(self, call: str, khz: float, reads) -> str:
        """The word its decoder read right before or after the call makes a call RBN knows better (N8C, then T)."""
        mine = self.rbn(call)
        for r in sorted(reads, key=lambda x: -x.t1)[:4]:
            toks, at = self._stream(r, JOIN_GAP_S + 2.0, JOIN_GAP_S + 2.0)
            if at is None or toks[at][0] != call:
                continue
            cands = []
            if at > 0 and 0 <= toks[at][1] - toks[at - 1][2] <= JOIN_GAP_S:
                cands.append(toks[at - 1][0] + call)
            if at + 1 < len(toks) and 0 <= toks[at + 1][1] - toks[at][2] <= JOIN_GAP_S:
                piece = toks[at + 1][0]
                if piece not in JOIN_WORDS:
                    cands.append(call + piece)
            for j in cands:
                piece = j.replace(call, "", 1)
                if piece in JOIN_WORDS or not piece.isalnum() or len(piece) > 3 or not is_call(j):
                    continue
                n = self.rbn(j)
                if n >= 3 and n >= CLIP_RATIO * mine:
                    return f"read beside {piece}: {j} ({n} RBN skimmers, this {mine})"
        return ""

    def _stronger_elsewhere(self, call: str, khz: float, now: float, reads) -> bool:
        lo, hi = IMAGE_KHZ
        mine = max((r.level for r in reads if r.level is not None), default=None)
        if mine is None:
            return False
        t = max(r.t1 for r in reads)
        for r in self._far_reads(call, khz, t, lo, hi):
            if r.level is not None and r.level >= mine + IMAGE_DB:
                return True
        return False

    def _far_reads(self, call: str, khz: float, t: float, lo: float, hi: float):
        return [r for r in self.ledger.near(khz, hi, since=t - IMAGE_S)
                if lo <= abs(r.khz - khz) <= hi and abs(r.t1 - t) <= IMAGE_S and call in split_word(r.word)]


_MORSE = {"A": ".-", "B": "-...", "C": "-.-.", "D": "-..", "E": ".", "F": "..-.", "G": "--.", "H": "....", "I": "..",
          "J": ".---", "K": "-.-", "L": ".-..", "M": "--", "N": "-.", "O": "---", "P": ".--.", "Q": "--.-", "R": ".-.",
          "S": "...", "T": "-", "U": "..-", "V": "...-", "W": ".--", "X": "-..-", "Y": "-.--", "Z": "--..",
          "0": "-----", "1": ".----", "2": "..---", "3": "...--", "4": "....-", "5": ".....", "6": "-....",
          "7": "--...", "8": "---..", "9": "----.", "/": "-..-."}


def _morse_close(a: str, b: str) -> bool:
    """a and b differ in one character, and that character's Morse differs by one element added, lost or changed
    anywhere in it (S/H/5, I/S, A/W, D/B, T/M, K/X: -.- and -..-)."""
    diff = [(x, y) for x, y in zip(a, b) if x != y]
    if len(a) != len(b) or len(diff) != 1:
        return False
    x, y = (_MORSE.get(c, "?") for c in diff[0])
    if "?" in (x, y):
        return False
    if len(x) == len(y):
        return sum(p != q for p, q in zip(x, y)) == 1
    short, long_ = sorted((x, y), key=len)
    return len(long_) - len(short) == 1 and any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))
