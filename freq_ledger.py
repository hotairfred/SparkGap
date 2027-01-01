"""freq_ledger: what both chorus decoders heard on each frequency, one record per 0.1 kHz (cw_decoder chorus4).

chorus3's rules were built for itila2's windows: each rule keeps its own memory and judges a word when it arrives.
The ledger keeps every word either decoder read, once, placed by when it was SENT rather than when it reached us:

- itila3 gives a word's audio start and end on its bin's own clock. The bin's newest word ends about COMMIT_S before
  it reaches us, so that word sets the bin's clock against the wall; a word handed over late, in a batch with newer
  ones, lands back where its audio was (WF8Z-1 2026-12-30 14:00Z: K0EJ's CQs from 13:50 arrived with a new word).
- DeepCW gives a word's start and end as seconds before now; those are wall times already.

Queries read the ledger in audio order, either decoder or both: the reads near a frequency, how often a call was
read, the words just before and after a read (N8C, then T), and whether a frequency has gone quiet. Step 2 of the
design note (chorus3: a streaming evidence ledger): it records and logs beside chorus3's rules, and decides nothing.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass

CELL_KHZ = 0.1     # one cell per 0.1 kHz, as the spot rules' logs
KEEP_S = 900.0     # a read is kept 15 minutes (the rules look back at most 10)
COMMIT_S = 1.7     # itila3 commits a word about 1.5 to 1.8 s after its audio ends (spot_rule3 SETTLE_S)
NEW_BIN_S = 3600.0  # a bin clock this far behind the bin's newest word is a new bin on the same frequency...
NEW_BIN_T = 120.0   # ...or one near the start of a clock (a restarted bin's first words) this far behind:
NEW_BIN_GAP = 300.0  # a late word of a long-lived bin keeps its place (K0EJ: t=263-296 s behind 867 s)
LATE_S = 30.0      # a word reaching us this long after its audio ended counts as late (stats)
LAG_WORDS = 200    # each decoder's lag on a band: over its last this many words...
LAG_Q = 0.9        # ...this quantile (live DeepCW 12-31: 95% of words within 10 s; file mode on Arc: 10 to 30 s)
ACTIVE_S = 120.0   # a decoder with no word on a band this long is not waited for
LAG_OUTLIER_S = 90.0  # a word this late says nothing of a decoder's progress (a late itila3 batch, a stall)
JOIN_GAP_S = 3.0   # a call settles this long after its audio, so a late last letter (N8C, then T) is in


@dataclass(frozen=True)
class Read:
    src: str        # "i" itila3, "d" DeepCW
    khz: float
    word: str
    t0: float       # audio start and end, wall seconds
    t1: float
    level: float | None
    seen: float     # wall time it reached us
    bin: object     # the decoder's bin it came from (a read's neighbours are in the same bin)

    @property
    def late(self) -> float:
        return self.seen - self.t1


class Ledger:
    def __init__(self) -> None:
        self._cells: dict[int, deque[Read]] = {}
        self._clock: dict[object, tuple[float, float]] = {}    # itila3 bin -> (its newest t1, wall - bin offset)
        self._pruned = 0.0
        self.reads = 0
        self.late_reads = 0
        self.now = 0.0      # the newest read's arrival: the ledger's clock (the decoders', in file mode too)
        self._lags: dict[tuple[str, int], deque[float]] = {}   # (decoder, MHz) -> its recent words' lags
        self._heard_at: dict[tuple[str, int], float] = {}      # (decoder, MHz) -> its last word's arrival

    def add_itila3(self, bin_key: object, khz: float, word: str, t0: float, t1: float, level: float | None,
                   now: float) -> Read:
        """An itila3 word: t0, t1 on its bin's clock. The bin's newest word sets the clock; an older one is late."""
        c = self._clock.get(bin_key)
        if c is None or t1 >= c[0] or t1 < c[0] - NEW_BIN_S or (t1 < NEW_BIN_T and c[0] - t1 > NEW_BIN_GAP):
            c = self._clock[bin_key] = (t1, now - COMMIT_S - t1)
        off = c[1]
        return self._add(Read("i", khz, word.upper(), t0 + off, t1 + off, level, now, bin_key))

    def add_deepcw(self, bin_key: object, khz: float, word: str, d0: float, d1: float, level: float | None,
                   now: float) -> Read:
        """A DeepCW word record: d0, d1 = seconds before now that its audio started and ended."""
        return self._add(Read("d", khz, word.upper(), now - d0, now - d1, level, now, bin_key))

    def close_bin(self, bin_key: object) -> None:
        self._clock.pop(bin_key, None)

    def _add(self, r: Read) -> Read:
        q = self._cells.setdefault(round(r.khz / CELL_KHZ), deque())
        q.append(r)
        self.reads += 1
        self.now = max(self.now, r.seen)
        band = (r.src, int(r.khz // 1000))
        # a decoder's progress: itila3's from the words that moved a bin's clock on (its late batches are lateness,
        # not progress: K0EJ's words alone put its lag at 602 s), DeepCW's from every word but outliers
        on_time = r.late <= COMMIT_S + 0.01 if r.src == "i" else r.late <= LAG_OUTLIER_S
        if on_time:
            self._lags.setdefault(band, deque(maxlen=LAG_WORDS)).append(max(0.0, r.late))
        self._heard_at[band] = r.seen
        if r.late > LATE_S:
            self.late_reads += 1
        if r.seen - self._pruned >= 60.0:
            self._prune(r.seen)
        return r

    def _prune(self, now: float) -> None:
        self._pruned = now
        for k in [k for k, q in self._cells.items() if not q or now - q[-1].seen > KEEP_S]:
            del self._cells[k]
        for q in self._cells.values():
            while q and now - q[0].seen > KEEP_S:
                q.popleft()

    def near(self, khz: float, span_khz: float = 0.15, since: float | None = None, src: str | None = None) -> list[Read]:
        """The reads within span_khz of khz (ending at or after since), in audio order."""
        k0, n = round(khz / CELL_KHZ), round(span_khz / CELL_KHZ)
        out = [r for k in range(k0 - n, k0 + n + 1) for r in self._cells.get(k, ())
               if (since is None or r.t1 >= since) and (src is None or r.src == src)]
        return sorted(out, key=lambda r: (r.t0, r.src))

    def count(self, word: str, khz: float, since: float, span_khz: float = 0.3) -> dict[str, int]:
        """How often each decoder read word near khz since then: {"i": n, "d": n}."""
        out = {"i": 0, "d": 0}
        for r in self.near(khz, span_khz, since):
            if r.word == word:
                out[r.src] += 1
        return out

    def beside(self, r: Read, gap_s: float = 3.0) -> tuple[Read | None, Read | None]:
        """The words of r's own bin just before and just after it in audio, each within gap_s: N8C's T."""
        same = [x for x in self.near(r.khz, 0.0) if x.bin == r.bin and x.src == r.src]
        i = next((j for j, x in enumerate(same) if x is r), None)
        if i is None:
            return None, None
        before = same[i - 1] if i > 0 and 0 <= r.t0 - same[i - 1].t1 <= gap_s else None
        after = same[i + 1] if i + 1 < len(same) and 0 <= same[i + 1].t0 - r.t1 <= gap_s else None
        return before, after

    def quiet_for(self, khz: float, now: float, span_khz: float = 0.15) -> float:
        """Seconds since any word near khz last reached us (inf when none is kept)."""
        rs = self.near(khz, span_khz)
        return now - max(r.seen for r in rs) if rs else float("inf")

    def lag(self, src: str, khz: float) -> float | None:
        """How far behind its audio a decoder is on khz's band: the LAG_Q quantile of its last LAG_WORDS words'
        lags, or None when it has none there."""
        q = self._lags.get((src, int(khz // 1000)))
        if not q:
            return None
        s = sorted(q)
        return s[min(len(s) - 1, int(LAG_Q * len(s)))]

    def settled(self, t1: float, khz: float, now: float, gap_s: float = JOIN_GAP_S,
                only: tuple[str, ...] = ("i", "d")) -> bool:
        """Has every decoder active on khz's band (a word in the last ACTIVE_S) caught up past audio time t1 + gap_s?
        Each decoder's progress = now less its own lag, so a slow DeepCW (file mode, a Pi) is waited for as long as
        it needs, and a quick one no longer; a decoder idle on the band is not waited for. only: the decoders to
        wait for (a call both have read already waits for its own decoder alone)."""
        band = int(khz // 1000)
        for src in only:
            heard = self._heard_at.get((src, band))
            if heard is None or now - heard > ACTIVE_S:
                continue
            lag = self.lag(src, khz) or 0.0
            if now - lag < t1 + gap_s:
                return False
        return True

    def stats(self) -> dict[str, int]:
        return {"cells": len(self._cells), "reads": self.reads, "late": self.late_reads}
