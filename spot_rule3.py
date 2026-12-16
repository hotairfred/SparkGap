"""spot_rule3: the Gated Rule for a streaming decoder (cw_decoder itila3, cdub89/SparkGap#86).

itila3 commits words as it decodes; it has no windows. Every gate of spot_rule2.GateSpotRule keeps
its job, its order and its thresholds; the unit is the decode, one committed word.

- Where a gate needs one stretch of sending (gate 4's clip check; gate 7's ties, levels and
  sign-offs; gate 12's /B; gate 13's signs) the over stands in for the window. An over ends at a gap
  over OVER_GAP word gaps, or over OVER_AFTER_SIGN word gaps after a prosign or DE <call>; a word
  gap is 7 dits at the decoded speed (PARIS).
- Each decode updates its over, and the over's text replaces what its earlier text held and read.
- Counts sum decodes, not overs: gate 4's busted copy and Morse-near, gate 12's /B, the portable
  form.
- A passing call is held SETTLE_S, so an image's copy on another bin (gate 9) is in before it spots.

v1 is a faithful port: itila2's hard thresholds stay; each decode's log Bayes factor is carried, not
weighed."""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from spot_rule2 import (
    BUSTED_KHZ,
    BUSTED_MIN_WINDOWS,
    BUSTED_S,
    CALL_RE,
    NEAR_KHZ,
    NEAR_S,
    PRUNE_S,
    SLASH_MIN,
    GateSpotRule,
    base,
    clip_of,
    fuller_copy,
    morse_near,
    split_runs,
    tokens,
)

OVER_GAP = 3.0  # word gaps of silence that end an over
OVER_AFTER_SIGN = 1.5  # ...after a prosign or DE <call>
OVER_SIGNS = frozenset(
    {"K", "KN", "AR", "+", "SK", "BK", "TU"}
)  # prosigns sent as a word of their own
DOT_S_WPM = 1.2  # PARIS: a dit lasts 1.2 / WPM s
WORD_DITS = 7  # a word gap
DEFAULT_WPM = 20  # until the decoder reports a speed
SETTLE_S = 2.05  # itila3 commits a word 1.5 to 1.8 s after its audio, and steps every 0.25 s


@dataclass
class _Over:
    """One bin's current over: its window id key, its words and each word's SNR, and when its last
    word ended."""

    key: int
    t1: float
    words: list[str] = field(default_factory=list)
    snrs: list[float | None] = field(default_factory=list)


def over_ends(words: list[str], t1: float, t0: float, wpm: int | None) -> bool:
    """Whether a word starting at t0 begins a new over after words, the last ending at t1 (s, one
    bin's clock)."""
    gap = (WORD_DITS * DOT_S_WPM) / (wpm if wpm and wpm > 0 else DEFAULT_WPM)
    signed = bool(words) and (
        words[-1] in OVER_SIGNS
        or (len(words) >= 2 and words[-2] == "DE" and bool(CALL_RE.match(words[-1])))
    )
    return t0 - t1 > (OVER_AFTER_SIGN if signed else OVER_GAP) * gap


def _drop_window(q: dict[int, deque[Any]], keys: set[int], window: int) -> None:
    """The entries an over's earlier text left under keys (0.1 kHz) in a gate 4 or 13 queue."""
    for k in keys:
        d = q.get(k)
        if d and any(e[1] == window for e in d):
            q[k] = deque(e for e in d if e[1] != window)


class StreamSpotRule(GateSpotRule):
    """spot_rule2.GateSpotRule on decodes and overs (this module's docstring). feed_decode() takes
    each word."""

    streaming = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._overs: dict[int, _Over] = {}  # bin -> its over being sent
        self._over_seq = 0
        self._counts: dict[
            int, Counter[str]
        ] = {}  # over (window id) -> how many times each call was decoded in it
        self._win_k: dict[int, int] = {}  # over -> the 0.1 kHz its gate 4 and 13 entries are under
        self._now = 0.0
        self._counts_pruned = 0.0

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
        its log Bayes factor (carried, v1 weighs nothing by it)."""
        ov = self._overs.get(bin_id)
        if ov is None or over_ends(ov.words, ov.t1, t0, wpm):
            self._over_seq += 1
            ov = self._overs[bin_id] = _Over(self._over_seq, t1)
        ov.words.append(word)
        ov.snrs.append(report if report is not None else snr)
        ov.t1 = t1
        self._now = max(self._now, now)
        window = self.window_id(bin_id, ov.key, now)
        return self.feed(window, freq_khz, " ".join(ov.words), now, snr, report, None, ov.snrs)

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
        """An over's text so far: it replaces what the over's earlier text held, read and signed."""
        k = round(freq_khz * 10)
        keys = {k, self._win_k.get(window, k)}
        for q in (self._heard, self._nearq, self._signs):
            _drop_window(q, keys, window)
        self._win_k[window] = k
        # a call already held keeps its settle clock
        since = {h[1]: h[0] for h in self._held if h[6] == window}
        self._held = [h for h in self._held if h[6] != window]
        self._calls_heard = [h for h in self._calls_heard if h[5] != window]
        self._reads = deque(r for r in self._reads if r[4] != window)
        self._counts[window] = Counter(
            t for t in tokens(split_runs(text.upper(), de_rejoin=True)) if CALL_RE.match(t)
        )
        if now - self._counts_pruned >= PRUNE_S:
            self._counts_pruned = now
            live = {v[0] for v in self._window_ids.values()}
            self._counts = {w: c for w, c in self._counts.items() if w in live or w == window}
            self._win_k = {w: kk for w, kk in self._win_k.items() if w in live or w == window}
        out = super().feed(window, freq_khz, text, now, snr, report, None, word_snr)
        self._held = [(since.get(h[1], h[0]), *h[1:]) if h[6] == window else h for h in self._held]
        return out

    def close_bin(self, bin_id: int) -> None:
        """Gate S: the buffer and the over end with the bin."""
        self._overs.pop(bin_id, None)
        super().close_bin(bin_id)

    def end_pass(self) -> list[tuple[str, float]]:
        """Spot the held calls whose decode is SETTLE_S old: gates 9 and 10 again, with every bin's
        copy of that moment in."""
        ripe = [h for h in self._held if self._now - h[0] >= SETTLE_S]
        wait = [h for h in self._held if self._now - h[0] < SETTLE_S]
        self._held = ripe
        spots = super().end_pass()
        self._held = wait + self._held
        return spots

    def _decodes(self, window: int, call: str) -> int:
        return self._counts.get(window, Counter()).get(call, 0)

    def _fuller_read(self, call: str, f: float, now: float) -> str:
        """Gate 4 (busted_copy), by decodes: call is held as a busted copy of a call decoded more
        often within BUSTED_KHZ in the last BUSTED_S by any bin (and at least BUSTED_MIN_WINDOWS
        times); a cut-off call read only in overs that read it whole is the longer call."""
        k0, span = round(f * 10), round(BUSTED_KHZ * 10)
        n: Counter[str] = Counter()
        overs: dict[str, set[int]] = {}
        for k in range(k0 - span, k0 + span + 1):
            for t, w, calls in self._heard.get(k, ()):
                if now - t <= BUSTED_S:
                    for c in calls:
                        n[c] += self._decodes(w, c)
                        overs.setdefault(c, set()).add(w)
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
            for other, ws in overs.items():
                if "/" not in other and clip_of(call, other) and overs[call] <= ws:
                    return f"a cut-off copy of {other}, read whole in the same overs ({mine})"
        return ""

    def _morse_rival(self, call: str, f: float, now: float) -> str:
        """Gate 4 (spot_rule_morse_near), by decodes: a call one Morse error from this one, decoded
        within NEAR_KHZ in the last NEAR_S more often (or as often, and on the known-call list when
        this one is not)."""
        k0, span = round(f * 10), round(NEAR_KHZ * 10)
        mine, other = 0, Counter[str]()
        for k in range(k0 - span, k0 + span + 1):
            for t, w, calls in self._nearq.get(k, ()):
                if now - t > NEAR_S:
                    continue
                for c in calls:
                    if c == call:
                        mine += self._decodes(w, c)
                    else:
                        other[c] += self._decodes(w, c)
        best = ""
        for c, m in other.items():
            if "/" in c or not morse_near(call, c):
                continue
            more = m > mine
            same = (
                m == mine
                and self.listed is not None
                and self.listed(base(c))
                and not self.listed(base(call))
            )
            if (more or same) and (not best or m > other[best]):
                best = c
        return best

    def _read_as_b(self, call: str, window: int) -> bool:
        """Gate 12, by decodes: /B sent as a word of its own (KI6MTV /B) SLASH_MIN times in the
        signal's buffer."""
        form = call + "/B"
        wins = self._bins.get(self._win_bin.get(window, -1), {})
        return (
            "/" not in call
            and sum(self._forms.get(w, Counter()).get(form, 0) for w in wins) >= SLASH_MIN
        )

    def _slash_form(self, call: str, window: int) -> str:
        """The call as it goes out, by decodes: a portable form read SLASH_MIN times or more in the
        signal's buffer; most reads wins, then the form read first."""
        if "/" in call:
            return call
        reads: dict[str, int] = {}
        for w in self._bins.get(self._win_bin.get(window, -1), {}):
            for form, n in self._forms.get(w, Counter()).items():
                if call in form.split("/"):
                    reads[form] = reads.get(form, 0) + n
        best = max(reads.items(), key=lambda kv: kv[1], default=(call, 0))
        return best[0] if best[1] >= SLASH_MIN else call
