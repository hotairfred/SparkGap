"""spot_rule3: the Gated Rule for a streaming decoder (cw_decoder itila3, cdub89/SparkGap#86).

itila3 commits words as it decodes; it has no windows. Every gate of spot_rule2.GateSpotRule keeps
its job, its order and its thresholds; the unit is the decode, one committed word.

- Context: each bin's text is one buffer, its last BUFFER_CHARS characters. Gates 3, 5 and 7
  (reads, keyword, sign-offs and level ties), gate 4's clip check, gate 12's /B and the portable
  form read the buffer, so a QSO that spans the runner's pauses reads as one.
- History: each decode is logged with its time under its 0.1 kHz, with the calls it read and the
  runner signs it completed. Gate 4's busted copy (BUSTED_S) and Morse-near (NEAR_S) count decodes
  over their span; gate 13 counts signs over OWNER_S.
- Only the call a decode read is judged, at that decode's level: a call further back in the buffer
  is not read again (gate 9) at a later word's level.
- A passing call is held SETTLE_S, so an image's copy on another bin (gate 9) is in before it spots.

itila2's hard thresholds stay; each decode's log Bayes factor is carried, not weighed."""

from __future__ import annotations

import logging

from bisect import bisect_right
from collections import Counter, deque
from collections.abc import Sequence
from math import exp, lgamma
from typing import Any

from spot_rule2 import (
    _RST_RE,
    BEACON_KHZ,
    BUFFER_CHARS,
    BUSTED_KHZ,
    BUSTED_MIN_WINDOWS,
    BUSTED_S,
    CALL_RE,
    CLIP_KHZ,
    CLIP_S,
    CQ_GATES,
    KEYWORDS,
    NCDXF_KHZ,
    NEAR_KHZ,
    NEAR_S,
    OWNER_S,
    PRUNE_S,
    RAN_KHZ,
    RAN_S,
    RAN_TU,
    RUN_OWNER_KHZ,
    RUN_OWNER_MIN,
    RUN_OWNER_S,
    SLASH_MIN,
    GateSpotRule,
    _sender,
    base,
    clip_of,
    fuller_copy,
    keyword_calls,
    level_gaps,
    morse_near,
    near_copy,
    reads,
    signoffs,
    slash_reads,
    split_runs,
    tokens,
    rbn_clip_of,
)

log = logging.getLogger(__name__)

JOIN_S = 3.0  # spot_rule_clip_join: a word this near in time (audio gap) can be the rest of the call
JOIN_SETTLE_S = 4.05  # ...and a passing call waits this long, so a late last letter (N8C, then T) is in
JOIN_MIN = 3  # ...the joined call had this many RBN skimmers on a day...
JOIN_RATIO = 2.0  # ...and this many times the call's (OM2X beside a stray W is OM2X, 119 to OM2XW's 156)
NO_JOIN = frozenset({"DE", "TU", "CQ", "TEST", "BK", "KN", "SK", "AR", "AS", "R", "RR", "UR", "5NN", "599",
                     "NN", "73", "GM", "GA", "GE", "TNX", "TKS", "NR", "QRZ", "QRL", "POTA", "SOTA"})
AGREE_S = 120.0  # chorus4: a call both decoders read in this long waits for its own decoder only
SETTLE_MAX_S = 45.0  # chorus4: a held call waits at most this long for both decoders to catch up
STALE_S = 60.0  # chorus4: a call whose freshest read ended this long before (beyond the decoders' lag) is old
SETTLE_S = 2.05  # itila3 commits a word 1.5 to 1.8 s after its audio, and steps every 0.25 s
LOG_S = max(BUSTED_S, NEAR_S, OWNER_S)  # how long a decode stays in the log
READS_KHZ = 0.1  # gate 3 on the log: a call's decodes this near, over LOG_S, count as its reads
# gate 4 Morse-near, a call not on the known-call list beside a known Morse neighbour. Measured on
# itila3's decodes of cwt40 and WF8Z's 20m CWT and 15m CQ WW (cdub89/SparkGap#86):
MERGE_A, MERGE_B = (
    0.36,
    3.11,
)  # share of a known call's reads that come out as a Morse neighbour, Beta fit over 986 calls
NEAR_PRIOR_ODDS = (
    409 / 72
)  # of 481 unknown readings beside a known neighbour, 409 were not on that day's RBN


def _lbeta(a: float, b: float) -> float:
    return lgamma(a) + lgamma(b) - lgamma(a + b)


def known_odds(mine: int, known: int) -> float:
    """Posterior odds that an unknown reading's decodes (mine) are a known neighbour's busts,
    against it being a station of its own: one known station whose reads come out as the neighbour
    a share p of the time, or a station of its own whose reads come out as the known call a share
    e; p and e share the measured Beta(MERGE_A, MERGE_B)."""
    return NEAR_PRIOR_ODDS * exp(
        _lbeta(mine + MERGE_A, known + MERGE_B) - _lbeta(known + MERGE_A, mine + MERGE_B)
    )


Log = dict[int, deque[tuple[float, int, Counter[str]]]]  # 0.1 kHz -> (time, bin's window, counts)


def _toks(words: list[str]) -> list[str]:
    return tokens(split_runs(" ".join(words).upper(), de_rejoin=True))


def _runner_signs(words: list[str], triggers: frozenset[str]) -> Counter[str]:
    """Gate 13's runner signs (spot_rule2.runner_signs), each call's position once: CQ K1ABC TEST
    is one sign of K1ABC, not two."""
    at: set[int] = {j for j, _, other in keyword_calls(words, triggers) if not other}
    for i in range(len(words) - 1):
        c = words[i + 1]
        if words[i] == "TU" and CALL_RE.match(c) and (
            any(_RST_RE.match(w) for w in words[max(0, i - 4) : i])
            or (i + 2 < len(words) and words[i + 2] in triggers)
        ):
            at.add(i + 1)
        if CALL_RE.match(words[i]) and words[i + 1] == "TEST":
            at.add(i)
    return Counter(words[j] for j in at)


def _runner_reads(toks: list[str]) -> Counter[str]:
    """spot_rule_scp_known: the calls toks read as a runner sends them, as GateSpotRule.feed reads a
    window: after CQ or TEST, right before TEST, or TU <call> not followed by DE (TU N7HRK DE KB0HXL
    thanks the other station)."""
    at: set[int] = set()  # each read once by its position: TU M0X TEST is one read of M0X
    for i, t in enumerate(toks):
        if t in KEYWORDS:
            j = _sender(toks, i)
            if j is not None:
                at.add(j)
            if t == "TEST" and i > 0 and CALL_RE.match(toks[i - 1]):
                at.add(i - 1)
        elif (
            t == "TU" and RAN_TU and i + 1 < len(toks)
            and CALL_RE.match(toks[i + 1]) and toks[i + 2 : i + 3] != ["DE"]
        ):
            at.add(i + 1)
    return Counter(toks[j] for j in at)


class StreamSpotRule(GateSpotRule):
    """spot_rule2.GateSpotRule on a buffer and a log of decodes (this module's docstring).
    feed_decode() takes each word."""

    streaming = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._bufs: dict[
            int, tuple[int, list[str], list[float | None]]
        ] = {}  # bin -> (window, words, levels)
        self._ev_calls: Log = {}  # each decode's calls (gate 4)
        self._judge: set[str] = set()  # the calls the decode being fed read
        self._wpm: int | None = None  # the speed of the decode being fed
        self._hold_wpm: dict[
            tuple[float, str, float], int | None
        ] = {}  # held call -> its decode's speed
        self.spot_wpm: dict[
            str, int | None
        ] = {}  # a spot's speed, taken by the caller (flush_pass)
        self._now = 0.0
        self._swept = 0.0
        self.late_s: float | None = None  # spot_rule3_late_s: a word this far behind its bin's newest is not judged
        self._bin_t: dict[int, float] = {}  # bin -> its newest word's end (the bin's clock)
        self._recent: dict[int, deque[tuple[float, float, str]]] = {}  # spot_rule_clip_join: bin -> (t0, t1, word)
        self._btimes: dict[int, list[float]] = {}  # chorus4: each bin's buffered words' audio starts, in order
        self._held_t1: dict[tuple[float, str, float], float] = {}  # chorus4: a held call's decode's audio end
        self._word_calls: dict[tuple[str, bool], Counter[str]] = {}  # chorus4: each word's calls, read once
        self._wait: dict[tuple[float, str, float], tuple[str, ...]] = {}  # chorus4: whom each held call waits for

    def feed_decode(
        self,
        bin_id: int,
        freq_khz: float,
        word: str,
        now: float,
        t0: float,
        t1: float,
        snr: float | None = None,
        report: float | None = None,
        wpm: int | None = None,
        bf: float | None = None,
    ) -> list[tuple[str, float]]:
        """One committed word of a bin: t0 and t1 its audio start and end (s, the bin's clock), bf
        its log Bayes factor (carried, weighs nothing yet)."""
        if self.late_s is not None:
            newest = self._bin_t.get(bin_id)
            if newest is None or t1 >= newest:
                self._bin_t[bin_id] = t1
            elif newest - t1 > self.late_s:  # handed over late, behind words already judged: an old read
                if CALL_RE.match(word):
                    log.info("SPOT RULE late %s %.1f kHz: %.0f s behind its bin's newest word, not judged",
                             word, freq_khz, newest - t1)
                return []
        if self.clip_join:
            self._recent.setdefault(bin_id, deque(maxlen=24)).append((t0, t1, word.upper()))
        b = self._bufs.get(bin_id)
        if b is None:
            b = self._bufs[bin_id] = (self._next_window, [], [])
            self._next_window += 1
        window, words, levels = b
        at = now
        if self.ledger is not None:    # chorus4: a word goes in where it was sent, and its memories are dated so
            at = t1                    # (t0, t1: the wall clock, itila3's mapped by the ledger)
            times = self._btimes.setdefault(bin_id, [])
            i = bisect_right(times, t0) if times and t0 < times[-1] else len(words)
            times.insert(i, t0)
        else:
            i = len(words)
        words.insert(i, word)
        levels.insert(i, report if report is not None else snr)
        size = sum(len(w) + 1 for w in words)
        while len(words) > 1 and size > BUFFER_CHARS:
            size -= len(words.pop(0)) + 1
            levels.pop(0)
            if self.ledger is not None:
                self._btimes[bin_id].pop(0)
            i -= 1
        before = words[:i] + words[i + 1:] if i >= 0 else list(words)   # the buffer as it was, without this word
        k = round(freq_khz * 10)
        calls = self._buffer_calls(words, freq_khz) - self._buffer_calls(before, freq_khz)
        if calls:
            self._log(self._ev_calls, k, at, window, calls)
        cur = _runner_signs(_toks(words), self.triggers)
        prev = _runner_signs(_toks(before), self.triggers)
        q = self._signs.get(k, deque())
        for c in prev - cur:  # CQ S52Y, then DE N8EM: S52Y signed nothing
            at = next((j for j in range(len(q) - 1, -1, -1) if q[j][2][c]), None)
            if at is not None:
                q[at] = (q[at][0], q[at][1], q[at][2] - Counter({c: 1}))
        if cur - prev:
            self._log(self._signs, k, at, window, cur - prev)
        if self.scp_known is not None:  # the runner reads this decode completed
            cur, prev = _runner_reads(_toks(words)), _runner_reads(_toks(before))
            q = self._runner_reads.setdefault(k, deque())
            for c in prev - cur:  # TU <call> then DE: not a runner read after all
                at = next((j for j in range(len(q) - 1, -1, -1) if c in q[j][2]), None)
                if at is not None:
                    q[at] = (q[at][0], q[at][1], q[at][2] - {c})
            if cur - prev:
                q.append((at, window, frozenset(cur - prev)))
            while q and now - q[0][0] > RAN_S:
                q.popleft()
        self._window_ids[(bin_id, -1)] = (window, now)  # live while the bin is fed (pruned by age)
        self._win_bin[window] = bin_id
        self.tick(now)
        self._judge = set(calls)
        self._wpm = wpm
        if now - self._swept >= PRUNE_S:  # a frequency no longer fed keeps no old decodes
            self._swept = now
            for q, keep_s in (
                (self._ev_calls, LOG_S),
                (self._signs, LOG_S),
                (self._heard, max(BUSTED_S, CLIP_S)),
                (self._runner_reads, RAN_S),
            ):
                for k2 in [k2 for k2, d in q.items() if not d or now - d[-1][0] > keep_s]:
                    del q[k2]
        out = self.feed(window, freq_khz, " ".join(words), now, snr, report, None, list(levels))
        if self.ledger is not None:   # chorus4: each call this decode passed settles by its audio, not its arrival
            for h in self._held:
                if h[0] == now and (h[0], h[1], h[2]) not in self._held_t1:
                    self._held_t1[(h[0], h[1], h[2])] = at
        return out

    def _buffer_calls(self, words: list[str], freq_khz: float) -> Counter[str]:
        """The calls in words as feed() reads them: runs split (CQ POTADEW3RA), DE rejoined, an
        NCDXF beacon's copy rewritten (UH6RS is KH6RS), so a decode's call is one feed() judges."""
        toks = _toks(words)
        if any(abs(freq_khz - x) <= BEACON_KHZ for x in NCDXF_KHZ):
            toks = [self._ncdxf(t) for t in toks]
        return Counter(t for t in toks if CALL_RE.match(t))

    @staticmethod
    def _log(q: Log, k: int, now: float, window: int, what: Counter[str]) -> None:
        d = q.setdefault(k, deque())
        d.append((now, window, what))
        while d and now - d[0][0] > LOG_S:
            d.popleft()

    def feed(
        self,
        window: int,
        freq_khz: float,
        text: str,
        now: float,
        snr: float | None = None,
        report: float | None = None,
        cost: float | None = None,
        word_snr: Sequence[float | None] | None = None,
    ) -> list[tuple[str, float]]:
        """A bin's buffer as one decode left it: GateSpotRule.feed's judging, of the calls that
        decode read only (feed_decode)."""
        if self.clip_strength is not None:  # gate 4's RBN clip check reads _heard
            q = self._heard.setdefault(round(freq_khz * 10), deque())
            q.append(
                (
                    now,
                    window,
                    frozenset(
                        t for t in tokens(split_runs(text, de_rejoin=True)) if CALL_RE.match(t)
                    ),
                )
            )
            while q and now - q[0][0] > max(BUSTED_S, CLIP_S):
                q.popleft()
        self._expire(now)
        self._forms[window] = slash_reads(text)
        if self._forms[window]:  # its forms count near it after its bin closes (_form_windows)
            self._form_at[window] = (now, freq_khz)
        else:
            self._form_at.pop(window, None)
        self._apart[window] = level_gaps(text, word_snr) if self.apart_db is not None else {}
        self._signoffs[window] = signoffs(text, word_snr, self.apart_db) if self.signoff_min else {}
        text = " ".join(tokens(split_runs(text, de_rejoin=True)))
        if any(abs(freq_khz - x) <= BEACON_KHZ for x in NCDXF_KHZ):
            text = " ".join(self._ncdxf(t) for t in text.split())
        self._bins[self._win_bin.setdefault(window, window)] = {window: text}
        buf = self.buffer(window)
        tied = self._signoff_ties(
            window, buf, self._level_ties(window, buf, keyword_calls(buf, self.triggers))
        )
        if report is not None:
            snr = report  # gate 9 ranks copies by the reported SNR
        for call in dict.fromkeys(t for t in text.split() if CALL_RE.match(t) and t in self._judge):
            if snr is not None:
                self._reads.append((now, call, freq_khz, snr, window))
            if self._check(call, buf, tied, freq_khz, now, snr, window):
                self._held.append((now, call, freq_khz, snr, report, self.trace[-1][4], window))
                self._hold_wpm[(now, call, freq_khz)] = self._wpm
            elif (
                self.all_spots
                and self.trace[-1][3] in CQ_GATES
                and not any(lo <= freq_khz <= hi for lo, hi in self.notched)
            ):
                self._calls_heard.append((now, call, freq_khz, snr, report, window))
        return []

    def close_bin(self, bin_id: int) -> None:
        """Gate S: the buffer ends with its bin; its decodes stay in the log."""
        self._bufs.pop(bin_id, None)
        self._bin_t.pop(bin_id, None)
        self._recent.pop(bin_id, None)
        self._btimes.pop(bin_id, None)
        super().close_bin(bin_id)

    def tick(self, now: float) -> None:
        """The clock moves on with no decode (flush_pass): a held call settles on a quiet band."""
        self._now = max(self._now, now)

    def end_pass(self) -> list[tuple[str, float]]:
        """Spot the held calls whose decode is SETTLE_S old: gates 9 and 10 again, with every bin's
        copy of that moment in. Each spot's speed is its own decode's (spot_wpm)."""
        if self.ledger is not None:    # chorus4: settled when both decoders have caught up past the call's audio
            ripe, wait = [], []
            for h in self._held:
                t1 = self._held_t1.get((h[0], h[1], h[2]), h[0])
                key = (h[0], h[1], h[2])
                if key not in self._wait:
                    self._wait[key] = self._wait_for(h[1], h[2], t1)
                (ripe if self.ledger.settled(t1, h[2], self._now, only=self._wait[key])
                 or self._now - h[0] >= SETTLE_MAX_S else wait).append(h)
            ripe = [h for h in ripe if not self._stale(h[1], h[2]) and not self._ledger_joined(h[1], h[2])]
        else:
            settle = JOIN_SETTLE_S if self.clip_join else SETTLE_S
            ripe = [h for h in self._held if self._now - h[0] >= settle]
            wait = [h for h in self._held if self._now - h[0] < settle]
        if self.clip_join:
            ripe = [h for h in ripe if not self._joined(h[1], h[2], h[6])]
        self._held = ripe
        spots = super().end_pass()
        self._held = wait + self._held
        for out, f in spots:
            h = next(
                (h for h in ripe if h[2] == f and (h[1] == out or h[1] in out.split("/"))), None
            )
            if h is not None:
                self.spot_wpm[out] = self._hold_wpm.get((h[0], h[1], h[2]))
        held = {(h[0], h[1], h[2]) for h in self._held}
        self._hold_wpm = {k: v for k, v in self._hold_wpm.items() if k in held}
        self._held_t1 = {k: v for k, v in self._held_t1.items() if k in held}
        self._wait = {k: v for k, v in self._wait.items() if k in held}
        return spots

    def _wait_for(self, call: str, f: float, t1: float) -> tuple[str, ...]:
        """chorus4: the decoders a held call waits for. One both decoders read in the last AGREE_S (the clean path:
        0.9 callers a 1,000 on WF8Z-1 12-18 to 12-31) waits for its own decoder alone; one only one decoder read (the
        junk path: 8 to 17 a 1,000) waits for both, so the other's copy, or a late last letter, is in."""
        reads = [r for r in self._reads_of(call, f) if r.t1 >= t1 - AGREE_S]
        own = next((r.src for r in reads if abs(r.t1 - t1) < 0.05), None)
        if own is not None and len({r.src for r in reads}) >= 2:
            return (own,)
        return ("i", "d")

    def _calls_of(self, word: str, f: float) -> Counter[str]:
        """chorus4: the calls in one ledger word, as a decode's are read (_buffer_calls), each word split once (the
        same words come again and again: CQ, TEST, the runners' calls). Only NCDXF beacon frequencies read apart."""
        key = (word, any(abs(f - x) <= BEACON_KHZ for x in NCDXF_KHZ))
        c = self._word_calls.get(key)
        if c is None:
            if len(self._word_calls) > 50_000:
                self._word_calls.clear()
            c = self._word_calls[key] = self._buffer_calls([word], f)
        return c

    def _reads_of(self, call: str, f: float, span_khz: float = 0.3):
        """chorus4: the ledger's reads near f that read call (out of each word as a decode's are read)."""
        return [r for r in self.ledger.near(f, span_khz) if call in self._calls_of(r.word, f)]

    def _stale(self, call: str, f: float) -> bool:
        """chorus4, at settle time: is the freshest read of call, by either decoder, older than STALE_S beyond the
        decoders' lag? An old CQ handed over late is then held, not spotted as new (K0EJ, WF8Z-1 2026-12-30 14:00Z:
        read at 13:50, handed over at 13:59:30, when the CWT was over and someone else was on the frequency)."""
        reads = self._reads_of(call, f)
        if not reads:
            return False
        last = max(r.t1 for r in reads)
        lag = max(self.ledger.lag("i", f) or 0.0, self.ledger.lag("d", f) or 0.0)
        if self._now - last > STALE_S + lag:
            log.info("SPOT RULE stale held %s %.1f kHz: its freshest read ended %.0f s ago (decoders' lag %.0f s)",
                     call, f, self._now - last, lag)
            return True
        return False

    def _ledger_joined(self, call: str, f: float) -> bool:
        """chorus4, at settle time: spot_rule_clip_join on the ledger. The word either decoder read just before or
        after its latest read of call joins it into a call RBN knows better (N8C, then T: N8CT; X, then E2AD)."""
        if self.clip_strength is None:
            return False
        mine = self.clip_strength(call)
        reads = [r for r in self.ledger.near(f, 0.15) if r.word == call]
        for src in ("i", "d"):
            last = max((r for r in reads if r.src == src), key=lambda r: r.t1, default=None)
            if last is None:
                continue
            b, a = self.ledger.beside(last, JOIN_S)
            cand = ([(b.word, b.word + call)] if b is not None else []) + \
                   ([(a.word, call + a.word)] if a is not None and a.word != "K" else [])
            for piece, joined in cand:
                if piece in NO_JOIN or not piece.isalnum() or len(piece) > 3 or not CALL_RE.match(joined):
                    continue
                n = self.clip_strength(joined)
                if n >= JOIN_MIN and n >= JOIN_RATIO * mine:
                    log.info("SPOT RULE clip-join held %s %.1f kHz: %s read beside %s, %s (%d RBN skimmers, %s %d)",
                             call, f, {"i": "itila3", "d": "DeepCW"}[src], piece, joined, n, call, mine)
                    return True
        return False

    def _ledger_calls(self, f: float, span_khz: float, secs: float, now: float) -> tuple[Counter[str], dict[str, set]]:
        """cw_decoder chorus4: the calls both decoders read within span_khz of f whose audio ended in the last secs,
        each read once, read out of each word as a decode's are (_buffer_calls: runs split, DE rejoined), and the
        bins that read each."""
        n: Counter[str] = Counter()
        bins: dict[str, set] = {}
        for r in self.ledger.near(f, span_khz, since=now - secs):
            for c, m in self._calls_of(r.word, f).items():
                n[c] += m
                bins.setdefault(c, set()).add(r.bin)
        return n, bins

    def _rbn_clip(self, call: str, f: float, now: float) -> str:
        """Gate 4 (spot_rule_clip_busts), chorus4: as GateSpotRule's, on the ledger, so a longer call either decoder
        read holds this decoder's clip of it (KB3NKL read by itila3, B3NKL by DeepCW, WF8Z-1 2026-12-26)."""
        if self.ledger is None or self.clip_strength is None:
            return super()._rbn_clip(call, f, now)
        for c in self._ledger_calls(f, CLIP_KHZ, CLIP_S, now)[0]:
            if rbn_clip_of(call, c, self.clip_strength, self.clip_keep):
                return (f"a clip of {c}, read here ({self.clip_strength(c)} RBN skimmers, "
                        f"this {self.clip_strength(call)})")
        return ""

    def _pad_reads(self, call: str, f: float, now: float) -> int:
        """spot_rule_pad_busts: the decodes that read call within CLIP_KHZ of f in the last CLIP_S (the decode log,
        each read once: a bin's buffer keeps a call in it for many words); chorus4: both decoders, on the ledger."""
        if self.ledger is not None:
            return self._ledger_calls(f, CLIP_KHZ, CLIP_S, now)[0][call]
        k0, span = round(f * 10), round(CLIP_KHZ * 10)
        return sum(what[call] for k in range(k0 - span, k0 + span + 1) for t, _, what in self._ev_calls.get(k, ())
                   if now - t <= CLIP_S)

    def _joined(self, call: str, f: float, window: int) -> bool:
        """spot_rule_clip_join: call is held when the word its decoder read just before or after it, within JOIN_S,
        joins it into a call RBN knows better (JOIN_MIN skimmers and JOIN_RATIO times call's): N8C then T is N8CT, X then
        E2AD is XE2AD. A keyword (DE, TU, CQ, 5NN) never joins, nor a trailing K (the end of an over)."""
        if self.clip_strength is None:
            return False
        words = list(self._recent.get(self._win_bin.get(window, window), ()))
        at = max((i for i, w in enumerate(words) if w[2] == call), default=None)
        if at is None:
            return False
        t0, t1, _ = words[at]
        cand = []
        if at > 0 and 0 <= t0 - words[at - 1][1] <= JOIN_S:
            cand.append((words[at - 1][2], words[at - 1][2] + call))
        if at + 1 < len(words) and 0 <= words[at + 1][0] - t1 <= JOIN_S and words[at + 1][2] != "K":
            cand.append((words[at + 1][2], call + words[at + 1][2]))
        mine = self.clip_strength(call)
        for piece, joined in cand:
            if piece in NO_JOIN or not piece.isalnum() or len(piece) > 3 or not CALL_RE.match(joined):
                continue
            n = self.clip_strength(joined)
            if n >= JOIN_MIN and n >= JOIN_RATIO * mine:
                log.info("SPOT RULE clip-join held %s %.1f kHz: read beside %s, %s (%d RBN skimmers, %s %d)",
                         call, f, piece, joined, n, call, mine)
                return True
        return False

    def _fuller_read(self, call: str, f: float, now: float) -> str:
        """Gate 4 (busted_copy), on the log: call is held as a busted copy of a call decoded more
        often within BUSTED_KHZ in the last BUSTED_S (and at least BUSTED_MIN_WINDOWS times); a
        cut-off call decoded only in bins that decoded it whole is the longer call."""
        k0, span = round(f * 10), round(BUSTED_KHZ * 10)
        n: Counter[str] = Counter()
        bins: dict[str, set] = {}
        if self.ledger is not None:        # chorus4: both decoders' reads, by audio time
            n, bins = self._ledger_calls(f, BUSTED_KHZ, BUSTED_S, now)
        else:
            for k in range(k0 - span, k0 + span + 1):
                for t, w, calls in self._ev_calls.get(k, ()):
                    if now - t <= BUSTED_S:
                        for c, m in calls.items():
                            n[c] += m
                            bins.setdefault(c, set()).add(w)
        mine = n[call]
        for other, m in n.items():
            if (
                other != call
                and "/" not in other
                and m > mine
                and m >= BUSTED_MIN_WINDOWS
                and fuller_copy(call, other)
            ):
                return f"a busted copy of {other} ({m} decodes, this {mine})"
        if self.clip_windows and mine:
            for other, ws in bins.items():
                if "/" not in other and clip_of(call, other) and bins[call] <= ws:
                    return f"a cut-off copy of {other}, decoded whole in the same bins ({mine})"
        return ""

    def _morse_rival(self, call: str, f: float, now: float) -> str:
        """Gate 4 (spot_rule_morse_near), on the log: a call one Morse error from this one, decoded
        within NEAR_KHZ in the last NEAR_S more often (or as often, and on the known-call list when
        this one is not). A known neighbour of a call not on the list is weighed, not counted: it is
        the rival when known_odds() favours it, so a known station whose fist merges two letters
        (NA8V read X8V) is not outvoted by its own busts."""
        k0, span = round(f * 10), round(NEAR_KHZ * 10)
        mine, other = 0, Counter[str]()
        for k in range(k0 - span, k0 + span + 1):
            for t, _, calls in self._ev_calls.get(k, ()):
                if now - t > NEAR_S:
                    continue
                for c, m in calls.items():
                    if c == call:
                        mine += m
                    else:
                        other[c] += m
        unknown = self.listed is not None and not self.listed(base(call))
        best = ""
        for c, m in other.items():
            if "/" in c or not morse_near(call, c):
                continue
            if unknown and self.listed is not None and self.listed(base(c)):
                wins = known_odds(mine, m) > 1.0
            else:
                wins = m > mine
            if wins and (not best or m > other[best]):
                best = c
        return best

    def _run_owned(self, call: str, f: float, now: float) -> str:
        """Gate 13 (spot_rule_run_owner) on the decode log: count each decode at most once per
        base call so a single TU CALL TEST (which matches three runner_signs patterns at once)
        cannot satisfy RUN_OWNER_MIN on one read."""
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
                        for c in {base(x) for x in sg}:
                            n[c] += 1
                            first[c] = min(first.get(c, u), u)
        mine = sum(v for c, v in n.items() if near_copy(c, call))
        mine_first = min((first[c] for c in n if near_copy(c, call)), default=now)
        best = max(((v, c) for c, v in n.items() if not near_copy(c, call)), default=(0, ""))
        if best[0] >= RUN_OWNER_MIN and first[best[1]] < mine_first:
            return (
                f"{best[1]} runs this frequency, there first ({best[0]} runner reads in "
                f"{int(RUN_OWNER_S)} s by either decoder, this {mine})"
            )
        return ""

    def _read_as_b(self, call: str, window: int) -> bool:
        """Gate 12, by decodes: /B sent as a word of its own (KI6MTV /B) SLASH_MIN times in the
        buffer."""
        return "/" not in call and sum(
            self._forms.get(w, Counter()).get(call + "/B", 0) for w in self._form_windows(window)
        ) >= SLASH_MIN

    def _call_reads(self, call: str, buf: list[str], f: float, now: float) -> int:
        """Gates 3 and 4 on the buffer and the log: the buffer's reads, or its bin's decodes of the
        call within READS_KHZ over LOG_S if more, one bin's: two bins on one signal are not two
        reads. A contest runner sends his call once a QSO, and the exchanges between push his last
        read out of 256 characters (Fred's point 3, #86)."""
        k0, span = round(f * 10), round(READS_KHZ * 10)
        per_bin: Counter[int] = Counter()
        for k in range(k0 - span, k0 + span + 1):
            for t, w, calls in self._ev_calls.get(k, ()):
                if now - t <= LOG_S:
                    per_bin[w] += calls[call]
        return max(reads(call, buf), max(per_bin.values(), default=0))

    def _ran(self, call: str, f: float, now: float) -> int:
        """spot_rule_scp_known (gate 3), by decodes: those within RAN_KHZ in the last RAN_S that
        read the call as a runner sends it."""
        k0, span = round(f * 10), round(RAN_KHZ * 10)
        return sum(
            1
            for k in range(k0 - span, k0 + span + 1)
            for t, _, calls in self._runner_reads.get(k, ())
            if now - t <= RAN_S and call in calls
        )

    def _slash_form(self, call: str, window: int) -> str:
        """The call as it goes out, by decodes: a portable form read SLASH_MIN times or more in the
        buffer; most reads wins, then the form read first."""
        if "/" in call:
            return call
        reads: Counter[str] = Counter()
        for w in sorted(self._form_windows(window)):  # this buffer, and a closed bin near it
            for form, n in self._forms.get(w, Counter()).items():
                if call in form.split("/"):
                    reads[form] += n
        best = max(reads.items(), key=lambda kv: kv[1], default=(call, 0))
        return best[0] if best[1] >= SLASH_MIN else call
