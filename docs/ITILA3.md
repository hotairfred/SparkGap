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
    `pthread_cond_wait` work-stealing decode pool (no OpenMP spin-wait).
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
    as they pass the speed-adaptive lookahead lag (no 30 s drain hold),
    coalescing into logical streaming slots for `GateSpotRule` so spots fire
    as soon as a call passes its gates.
  - No ML weights and no callsign dictionary inside the decoder.
- **Unified SparkGap Web stream & direct signal tap (replaces
  `itila2_monitor.py` for `itila3`):**
  - `FeedServer.publish_stream()` coalesces committed words server-side into
    chronological timestamped rows (splitting on a 5 s pause or 90
    characters) and replays the exact same rows on connect snapshots, giving
    SparkGap Web one seamless `DECODED` panel with no history-vs-live seam, a
    real **Clear** button (mid-row watermark so incoming words continue
    immediately while old clutter stays cleared), and a plain-HTTP **Copy**
    button.
  - Clicking an active waterfall signal in SparkGap Web attaches
    `_Itila3TapHub` for the dimmed in-progress partial word at zero extra
    decode CPU; clicking a quiet or unspawned frequency pins a single
    `sg_itila3` channel there and publishes its committed words onto the same
    unified stream.
- **Gated Spot Rule only:**
  - `itila3` always runs the Gated Rule (`spot_rule2.GateSpotRule`). Repeat
    Rule is not an option for `itila3` in SparkGap Web, `seat.py`, or runtime
    configuration.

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
