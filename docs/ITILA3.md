# ITILA3 Toolchain (Experimental Opt-In)

`itila3` is an isolated, purely Bayesian, non-ML streaming CW decoder chain
for SparkGap. It leaves `itila2_scanner.c`, `itila2_core.c`, and
`itila2_monitor.py` untouched and can be enabled or disabled cleanly via
configuration or SparkGap Web.

## Architecture

- **Isolated scanner & decoder (`itila3_scanner.c` + `sg_itila3.c` ->
  `libitila3_scanner.so`):**
  - Feeds each bin's 2 kHz wide complex baseband decimated 10:1 (200 Hz
    complex ticks) into a lock-free SPSC ring per channel, advancing
    `sg_itila3_step()` in parallel via a dedicated zero-spin
    `pthread_cond_wait` work-stealing decode pool (no OpenMP spin-wait),
    drained round-robin. The pool takes `itila_decode_threads` when
    `itila2_parallel_decode` is on.
  - Auto-excludes in-band `NotchedFreqs.txt` (FT8) ranges at startup so
    digital sub-bands never spawn CW bins.
  - Operates on a single 200 Hz complex stream with no narrow/wide envelope
    filter choice, causal 1-FFT incremental frequency tracking, unbiased
    free-`pi` Rayleigh/Rician EM + BIC model selection, SNR-normalized
    phase-preserving complex soft-limiting, 8-wide AVX2 smooth 1/2/3-piece HF
    multipath phase-flip coherent segment LLR (with portable scalar
    fallback), k-major L1/L2 DP tables with O(1) quiet-bin sleep, tempered
    causal block-aggregated `k_logp` speed beam pruning (8 to 48 WPM), and
    Bayesian shrinkage fist adaptation (`delta_w`, `r_dah`, `r_lgap`,
    `r_wgap`).
  - Streams committed words directly out of `itila_sc_decode_ready()` as soon
    as they pass the speed-adaptive lookahead lag (no 30 s drain hold), one
    `Itila3Word` record per printed word: its audio start and end, log Bayes factor
    and SNR. The record is itila3's own, the size of `ScDecodeResult`, so
    `hpsdr_fast.c` copies it unread.
  - When a bin opens: the scanner listens to a new peak first, up to 2 s. It
    opens a bin at once when keyed Morse is 20 to 1 likely (one steady tone,
    going on and off like keying). Still in doubt at 2 s, it opens none.
    A spot turned away (a burst, static crashes, a steady carrier, or doubt) is
    shut for 15 s as below, unless it was a blip of one or two peaks. The
    bin is fed the last 1 s: a call opens in about half a second, and a slow
    one loses at most its first letters.
  - When a bin closes: 60 s after its last word that looks like Morse, but not
    in the middle of one; at once when its copy is junk by 100 to 1 (how
    steady the tone is through its marks, and its dits against its dahs), its
    spot then shut for 15 s unless a peak comes 6 dB stronger; and when a bin
    within 200 Hz prints the same words at the same times and copies them
    better. None of these closes the bin in the LIVE pane.
  - A word more likely junk than Morse by that same test does not print, in the
    log or the LIVE pane, and never reaches the spot rule. It still counts
    toward closing its bin.
  - No ML weights and no callsign dictionary inside the decoder.
- **Gaps and word breaks (cdub89/SparkGap#85):**
  - Each channel fits its letter, word and idle gaps as a log-normal mixture,
    picks standard or broad (Farnsworth) spacing by Bayes factor, and learns
    each sender's gap spreads. The DP's gap tables stay near standard.
  - Word breaks are chosen over the open word and its look-ahead by gap
    log-odds plus a common-word and callsign-shape prior, not a hard test per
    gap. A call's tail split off at a long letter gap joins back (N2O TG
    reads N2OTG).
- **CPU (cdub89/SparkGap#89):**
  - The hot DP loops are built for AVX2/FMA and for a baseline, chosen at
    load time as in itila2; on ARM they run one NEON register wide, and the
    signal match's AVX2 code builds through NEON pairs, so a Pi decodes
    exactly as an x86 native build.
  - A folded FFT front end, DP rings sized per speed to the furthest lag a
    search can read (560 KB per bin instead of 1.5 MB), DP buffers freed after
    15 s of silence, the DP skipped on idle blocks and a coarser DP time step
    up to about 25 WPM.
  - x86 CPU -33% on the first Pi 4 pass and -28% on the second (-52% in
    all); the Pi 4's letter search -38%. The full bench ends at 1,198
    confirmed spots, as before the passes (the second cost 7, the split-tail
    rejoin brought them back).
- **Unified SparkGap Web stream & direct signal tap (replaces
  `itila2_monitor.py` for `itila3`):**
  - `FeedServer.publish_stream()` coalesces committed words server-side into
    chronological timestamped rows (splitting on a 5 s pause or 90
    characters) and replays the exact same rows on connect snapshots, giving
    SparkGap Web one seamless `DECODED` panel with no history-vs-live seam, a
    real **Clear** button (old text stays cleared, and that signal's decoder
    starts over with nothing learned, so new words follow in a few
    seconds), and a plain-HTTP **Copy**
    button.
  - Clicking an active waterfall signal in SparkGap Web attaches
    `_Itila3TapHub` for the dimmed in-progress partial word at zero extra
    decode CPU; clicking a quiet or unspawned frequency pins a single
    `sg_itila3` channel there and publishes its committed words onto the same
    unified stream. A band change closes the tap before its scanner goes;
    click a signal on the new band to open it again.
  - An itila3 receiver's status shows **WORDS**, the words it decoded, in
    place of WINDOWS.
- **Spot rule (`spot_rule3.py`, cdub89/SparkGap#86):**
  - The Gated Rule on decodes, not windows: every gate keeps its job, order
    and thresholds; a read is one committed word.
  - Context: each bin's text is one buffer, its last 256 characters. Reads,
    keyword, sign-offs, level ties, the clip check, /B and the portable form
    read it, so a QSO spanning the runner's pauses reads as one.
  - History: each decode is logged with its time, the calls it read and the
    runner signs it completed. Gate 4 counts decodes over 5 and 10 minutes,
    gate 13 counts signs over 5 minutes.
  - Only the call a decode read is judged, at that decode's level.
  - Gate 4 weighs a call not on the known-call list against a known Morse
    neighbour (NA8V read X8V) by posterior odds: a prior and a merge share
    measured on three recordings, not by which was decoded more.
  - A passing call is held 2.05 s (the longest commit lag plus one step), so
    an image's copy on another bin is in first (gate 9).
  - Gate 3 also counts the decode log: a call's decodes within 0.1 kHz over
    10 minutes, if more than its buffer holds, so a contest runner's read
    pushed out of 256 characters by the exchanges still counts.
  - `spot_rule_run_owner` and `spot_rule_scp_known` read their runner signs
    and runner reads from the decode log, one count per decode; a
    `TU <call>` is taken back when DE follows.
  - A portable form read before a pause closed its bin still counts, by any
    bin within 0.1 kHz over 10 minutes, as in `spot_rule2.py`.
  - No cost: the decoder keeps only words whose Bayes factor passes. itila2's
    hard thresholds stay; the Bayes factor is logged, not weighed.

## Build & Enable

```bash
make itila3 ARCH=native
```

Enable in receiver config JSON (or toggle **CW Decoder** in SparkGap Web
Settings):

```json
{
  "use_itila": true,
  "cw_decoder": "itila3"
}
```

Set `"cw_decoder": "itila2"` (the default) to switch back immediately.

## Opt-In Stage Dump Diagnostics

Set `ITILA3_STAGE_DUMP=/path/to/dump.jsonl` in the environment to record
per-word JSONL telemetry (`t_s`, `f_track`, `sig_p`, `amp`, `wpm`, `snr500`,
`bf`, `fist`, `word`). Unset by default (zero runtime overhead).
