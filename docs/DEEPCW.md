# DeepCW: a neural CW decoder beside itila2

Experimental, off by default. `cw_decoder: "deepcw"` decodes every scanner bin with e04's DeepCW network
instead of itila2; `deepcw_compare: true` keeps itila2 as the decoder and logs DeepCW's text for the same bin
beside it. The scanner, the spot rule and everything after them are unchanged: DeepCW hands the rule words and
a level per word, as itila2 does.

## Why

On our recordings DeepCW copies more real stations than itila2, through the same Gated Rule, with no more
junk. Its gain is largest where itila2 is weakest: fading and overlapping signals. itila2's detector decides
mark or space with certainty, so a faded dit becomes space and TEST reads `TEI T`; DeepCW reads probabilities.

Same audio, our node's settings (Gated Rule, `spot_validation_calls` rbn, per-word levels), spots scored against
the RBN archive. Real calls (confirmed by another RBN skimmer within 1 kHz and 10 minutes) / unconfirmed spots:

| Hour | itila2 | DeepCW | Both decoders agree |
|---|---|---|---|
| CQ WW CW 15m, 2026-11-28 12Z | 203 / 1 | 241 / 3 | 192 / 0 |
| CQ WW CW 20m, 2026-11-28 12Z | 289 / 6 | 316 / 2 | 280 / 0 |
| CWT 20m, 2026-10-14 19Z | 77 / 0 | 85 / 1 | 75 / 0 |

Live, DeepCW on the same radiod feed as an itila2 node, beside it without uploading, one night and morning
(2026-12-10, the Sprint left out): 470 calls against itila2's 449; each decoder found calls the other missed
(80 and 59), which an RBN check will sort into real stations and busts.

**The two together.** A spot both decoders pass independently was right on every hour above: no unconfirmed
spot at all. Each hears stations the other misses, and they fail in different ways (itila2 on fades and
overlap, DeepCW on its own: very fast or fluttering CW, drift, calls torn at slow speeds). Running both and
combining their decisions is where this is heading; itila2 is the second opinion that makes the spots
trustworthy, not the decoder being replaced.

## Building

```
make native
make dcw4        # needs glib's development files: sudo apt install libglib2.0-dev pkg-config
```

`make dcw4` rebuilds `libitila2_scanner.so` with DeepCW channels; `make native` puts the plain one back. x86-64
runs the network on AVX2 + FMA where the CPU has them, else SSE2; other CPUs run the plain C path.

## Config

| Key | Default | |
|---|---|---|
| `cw_decoder` | `itila2` | `deepcw`: DeepCW decodes every bin |
| `deepcw_compare` | false | with `itila2`: DeepCW's text logged beside itila2's as `DCW4 raw` lines (file mode and the Python decode path); a diagnostic for where itila2 loses a signal |
| `deepcw_weights` | `dcw4/deepcw-v4-narrow.bin` | the network's weights, checked against their SHA-256 when loaded |

## Cost

On a busy contest band (CQ WW 15m, file mode, i7-9700K): about 0.16 of a core per band against itila2's 0.12,
the same memory. Live on ten bands of an ordinary night: about 0.6 of a core. No GPU.

## What it is

- **The network:** e04's DeepCW v2 narrow model (`e04/deepcw-engine`, MIT): 0.2 M parameters, reading the
  magnitudes of a signal's 12.5 Hz bin and its two neighbours every 16 ms, writing characters by CTC.
- **The C forward pass and posterior stitcher** in `dcw4/` are IonoSpotter's, unchanged
  (github.com/ok1hra/ionospotter, commit c23d0e2): the C++ original by Vojtěch Bubník OK1IAK (SDRIAK), the C port
  by Dan Pech OK1HRA, the stitcher e04's (MIT) through Vojtěch's C++. See `dcw4/VENDOR.md`.
- **`dcw4/sg_dcw4.c`** follows IonoSpotter's CW v4 channel (Dan Pech OK1HRA, after Vojtěch's analysis; its front
  end after Richard OK1BR): a 20-point Hann DFT every 16 ms on a bin's wide path brought to 250 Hz, the
  keyed-line gate, a 6 s window every 3 s through the network, the stitcher, words. SparkGap's additions: each
  word's own level, for gate 7, and the speed. Left out: IonoSpotter's call reader and its worker threads (the
  network runs inline).

## Known limits

- DeepCW reads less well at 45 WPM and above, under 10–30 Hz flutter, on drifting signals and at a channel's
  edge, and can tear a call at slow speeds (IonoSpotter's call reader, left out here, repairs some of those).
- Speed is measured in 16 ms frames, so WPM is coarse.
- Its per-word levels spread a little more than itila2's within one station's words.
- The window's text is DeepCW's words since the last 30 s window; DeepCW itself streams (words 2–5 s behind
  the air), which a streaming rule could use for faster spots.
