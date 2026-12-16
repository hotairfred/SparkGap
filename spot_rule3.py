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

from collections import Counter, deque
from collections.abc import Sequence
from math import exp, lgamma
from typing import Any

from spot_rule2 import (
    BEACON_KHZ,
    BUFFER_CHARS,
    BUSTED_KHZ,
    BUSTED_MIN_WINDOWS,
    BUSTED_S,
    CALL_RE,
    CLIP_S,
    CQ_GATES,
    NCDXF_KHZ,
    NEAR_KHZ,
    NEAR_S,
    OWNER_S,
    PRUNE_S,
    SLASH_MIN,
    GateSpotRule,
    base,
    clip_of,
    fuller_copy,
    keyword_calls,
    level_gaps,
    morse_near,
    runner_signs,
    signoffs,
    slash_reads,
    split_runs,
    tokens,
)

SETTLE_S = 2.05  # itila3 commits a word 1.5 to 1.8 s after its audio, and steps every 0.25 s
LOG_S = max(BUSTED_S, NEAR_S, OWNER_S)  # how long a decode stays in the log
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
        self._ev_signs: Log = {}  # each decode's completed runner signs (gate 13)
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
        b = self._bufs.get(bin_id)
        if b is None:
            b = self._bufs[bin_id] = (self._next_window, [], [])
            self._next_window += 1
        window, words, levels = b
        words.append(word)
        levels.append(report if report is not None else snr)
        size = sum(len(w) + 1 for w in words)
        while len(words) > 1 and size > BUFFER_CHARS:
            size -= len(words.pop(0)) + 1
            levels.pop(0)
        k = round(freq_khz * 10)
        calls = Counter(
            t for t in tokens(split_runs(word.upper(), de_rejoin=True)) if CALL_RE.match(t)
        )
        if calls:
            self._log(self._ev_calls, k, now, window, calls)
        signs = runner_signs(_toks(words), self.triggers) - runner_signs(
            _toks(words[:-1]), self.triggers
        )
        if signs:
            self._log(self._ev_signs, k, now, window, signs)
        self._window_ids[(bin_id, -1)] = (window, now)  # live while the bin is fed (pruned by age)
        self._win_bin[window] = bin_id
        self.tick(now)
        self._judge = set(calls)
        self._wpm = wpm
        if now - self._swept >= PRUNE_S:  # a frequency no longer fed keeps no old decodes
            self._swept = now
            for q, keep_s in (
                (self._ev_calls, LOG_S),
                (self._ev_signs, LOG_S),
                (self._heard, max(BUSTED_S, CLIP_S)),
            ):
                for k2 in [k2 for k2, d in q.items() if not d or now - d[-1][0] > keep_s]:
                    del q[k2]
        return self.feed(window, freq_khz, " ".join(words), now, snr, report, None, list(levels))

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
        super().close_bin(bin_id)

    def tick(self, now: float) -> None:
        """The clock moves on with no decode (flush_pass): a held call settles on a quiet band."""
        self._now = max(self._now, now)

    def end_pass(self) -> list[tuple[str, float]]:
        """Spot the held calls whose decode is SETTLE_S old: gates 9 and 10 again, with every bin's
        copy of that moment in. Each spot's speed is its own decode's (spot_wpm)."""
        ripe = [h for h in self._held if self._now - h[0] >= SETTLE_S]
        wait = [h for h in self._held if self._now - h[0] < SETTLE_S]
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
        return spots

    def _fuller_read(self, call: str, f: float, now: float) -> str:
        """Gate 4 (busted_copy), on the log: call is held as a busted copy of a call decoded more
        often within BUSTED_KHZ in the last BUSTED_S (and at least BUSTED_MIN_WINDOWS times); a
        cut-off call decoded only in bins that decoded it whole is the longer call."""
        k0, span = round(f * 10), round(BUSTED_KHZ * 10)
        n: Counter[str] = Counter()
        bins: dict[str, set[int]] = {}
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

    def _owned(self, call: str, f: float, now: float) -> str:
        """Gate 13 on the log: the runner signs each decode completed, over OWNER_S."""
        kept, self._signs = self._signs, self._ev_signs
        try:
            return super()._owned(call, f, now)
        finally:
            self._signs = kept

    def _read_as_b(self, call: str, window: int) -> bool:
        """Gate 12, by decodes: /B sent as a word of its own (KI6MTV /B) SLASH_MIN times in the
        buffer."""
        return (
            "/" not in call and self._forms.get(window, Counter()).get(call + "/B", 0) >= SLASH_MIN
        )

    def _slash_form(self, call: str, window: int) -> str:
        """The call as it goes out, by decodes: a portable form read SLASH_MIN times or more in the
        buffer; most reads wins, then the form read first."""
        if "/" in call:
            return call
        reads = {
            form: n
            for form, n in self._forms.get(window, Counter()).items()
            if call in form.split("/")
        }
        best = max(reads.items(), key=lambda kv: kv[1], default=(call, 0))
        return best[0] if best[1] >= SLASH_MIN else call
