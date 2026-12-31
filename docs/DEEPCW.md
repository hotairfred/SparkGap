# DeepCW: a neural CW decoder beside itila2

Experimental, off by default. `cw_decoder: "deepcw"` decodes every scanner bin with e04's DeepCW network
instead of itila2; `cw_decoder: "chorus"` decodes every bin with both and combines their decisions (below);
`deepcw_compare: true` keeps itila2 as the decoder and logs DeepCW's text for the same bin beside it. The scanner,
the spot rule and everything after them are unchanged: DeepCW hands the rule words and a level per word, as itila2
does.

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
overlap, DeepCW on its own: very fast or fluttering CW, drift, calls torn at slow speeds). The chorus runs both
and combines their decisions; itila2 is the second opinion that makes the spots trustworthy, not the decoder
being replaced.

## The chorus: `cw_decoder: "chorus"`

Both decoders read every bin. Each decoder's windows go through their own copy of the Gated Rule, so each makes
its own decisions; then:

- a call DeepCW's rule spots goes out;
- a call only itila2's rule spots goes out unless DeepCW, within 0.2 kHz in the last 10 minutes, read a call one
  Morse error from it (one element lost, gained or flipped, or one letter gap): then the two disagree on who is
  there and it is held;
- one spot of a call on a frequency per 10 minutes, whichever decoder made it.

Its voices: itila2 and the Gated Rule (Chris White WX7V), DeepCW (e04's network through Vojtěch Bubník OK1IAK's
and Dan Pech OK1HRA's C, above). Each decision is logged: `CHORUS <call> <kHz>: DeepCW`, `: itila2`, `CHORUS agree <call>` (itila2 spotted it
too) and `CHORUS held <call>: itila2 alone, DeepCW read <rival> there`, so a node's log shows where the two
decoders part.

Six recorded hours (the three above, and the CQ WW 40m and 80m night hours and the ARRL 160 hour), deduplicated
as above, real calls / unconfirmed share of spots:

| | itila2 | DeepCW | chorus |
|---|---|---|---|
| Six hours | 1,119 / 0.32% | 1,234 / 0.47% | 1,263 / 0.57% |

The chorus adds 13% real calls over itila2 alone, about six real calls for each extra unconfirmed spot. Most
unconfirmed spots are not busts: on the 40m night hour they were US stations answering a European runner
DeepCW busted (so the rule tied the caller to the TEST), and a station calling CQ that RBN did not spot.
A stricter test for DeepCW-alone calls (hold one where itila2 spotted another call within 0.3 kHz) was measured
and dropped: it cost eight real calls for each unconfirmed spot it removed, because stations sit 0.3 kHz apart in
a contest and frequencies change hands.

The chorus runs in the Python decode path and in the C decode loops (`itila_file_c_decode`, multi-band HPSDR):
there DeepCW's words at every bin are taken once a window, since the C loop returns only the bins itila2 read.

## The extractor check: `deepcw_callev: "v2"`

The chorus's weak spot is a call only DeepCW spots: most of the chorus's unconfirmed spots are DeepCW's lone calls,
long calls it clipped (WA4A for WA4AMT, TM60K for TM60KEX), letters glued on (W3JRR for W3JR) and callers. With
`deepcw_callev` on, such a call needs a second voice before it goes out: itila2's rule spotting it within 1 kHz in
the last 10 minutes, or **IonoSpotter's evidence extractor** spotting it within 1 kHz in the last 15 minutes. It
waits up to 15 minutes for one; without one it is held (`CHORUS wait`, `CHORUS <call>: DeepCW+itila2` or
`DeepCW+callev`, `CHORUS held <call>: DeepCW alone, no second voice`). Spots both decoders make, and itila2's,
are unchanged.

The extractor is a second spot rule, built on other principles than the Gated Rule: it follows each station's
voice (frequency offset and level) and turns, scores call candidates against the network's own probabilities and
MASTER.SCP, and judges who owns the frequency from the run of a QSO. It reads DeepCW's words with their timing,
each character's level and offset, and the network's rows, which DeepCW's channel writes as IonoSpotter's word
records. Its spots are only used for this check; they never go out themselves.

Six recorded hours (CQ WW 15m and 20m 2026-11-28 12Z, CQ WW 40m and 80m 11-29 00Z, CWT 20m 10-14 19Z, ARRL 160
12-05 00Z), file mode, real calls / unconfirmed spots against the RBN archive:

| | itila2 | chorus | chorus + extractor check |
|---|---|---|---|
| Six hours | 1,117 / 10 (0.29%) | 1,261 / 22 (0.55%) | 1,264 / 8 (0.20%) |

(The chorus column is the build before Chris's chorus fixes; on that build the extractor check gave 1,230 / 9.)
More real calls than itila2 alone, +13%, with fewer unconfirmed spots. Every hour but one had as few as itila2 or
fewer: 15m 247/0, 20m 317/1, CWT 86/0, 80m 53/0, 160m 232/3. The 40m night is the exception (329/4 against
itila2's 301/2): US callers answering weak European runners, which neither decoder's text nor the extractor tells
from a runner.

The extractor's other presets (strict, balanced) and shorter waits (5 and 10 minutes) were measured on the same six
hours: all within 5 real calls and the same 8 unconfirmed, less than the run-to-run spread. v2 and 15 minutes stay.

**itila2 overrules the extractor where it read a known call one off.** Live (2026-12-13, 00-18Z) the extractor
confirmed a few of DeepCW's misreads: WS4T for WS0T (0 read as 4) twice, KA8HKT for KA8HDE, N3R for N3RT. Each time
itila2, on the same frequency, kept reading the right call. So a call only DeepCW and the extractor have is held
(`CHORUS held <call>: the extractor alone, itila2 read <call> there`) when itila2, within 0.15 kHz in the last 4
minutes, read another call 3 or more times, and more often than ours, that is one character off (two for calls of
five or more) or contains ours, and that call is known (the `spot_validation_calls` list, else MASTER.SCP) while
ours is not. A shorter piece of our call does not count: itila2 reading VP2V does not hold VP2VBB. On that live day
it held those 4 of 1,038 extractor-confirmed spots, all busts; on the six recorded hours, check on and off, 1,264 /
8 both.

Live, against WF8Z-1 on the same day (2026-12-13 00-18Z, RBN Node Validation, CW CQ spots), the chorus with the
extractor check (before the overrule) made 2,912 spots against WF8Z-1's 2,393 (+22%), 97.6% confirmed, potential
junk 23 against 16 (0.8% against 0.7%). The plain chorus on 2026-12-11 was 1.5% against 0.9%.

**Credits.** The extractor is Dan Pech OK1HRA's (IonoSpotter `src/engine/callev.c`, GPL-3.0-or-later, vendored
unchanged in `callev/`, commit 39172b5; `callev/VENDOR.md`). Its v2 preset, per IonoSpotter's
`docs/EXTRACTOR-V2.md`: the idea Rudy N2WQ (two proposals on skimmer design, 2026-12), the synthetic-truth method
Vojtěch Bubník OK1IAK, the direction and the recordings Dan. DeepCW's word records follow IonoSpotter's
`decode_cw_v4.c` (Dan). Dan offered it freely: "please feel free to use everything as you see fit, in accordance
with the license".

## Beacons: `deepcw_alone_beacon` (off by default)

On WF8Z-1's 12-17 log, the wait above held 40 beacons for 900 s with no second voice; RBN's archive had 32 of them
heard right there by other skimmers, and none went out. An NCDXF beacon keys its call once in each 10 s slot, so
itila2's rule never gets the reads it needs. With this on, an NCDXF beacon on an NCDXF frequency, or a beacon at one
of its homes (RBN's list and the beacons its archives placed, as gate 12), is its own second voice: the list is an
outside check, not DeepCW vouching for itself. Needs `spot_rule_beacons` for the lists; the NCDXF calls work without
it. When one decoder's read alone should be enough for other calls is open (hotairfred/SparkGap#267).

## DeepCW's words as they close: `deepcw_stream` (off by default)

DeepCW streams: its channel closes each word as its stitcher commits it. The chorus collects them once a 30 s window, for
the window-based Gated Rule, and the windowed chorus stays the default. With `deepcw_stream` on (it needs `chorus`
and `deepcw_callev`, whose word records it reads), each bin's DeepCW word records are taken every second instead of
once a window: they reach the extractor earlier, and each word is logged as it closes,

```text
DCW4 word 14025.00 kHz t0=997.40 t1=997.90 lag=2.1 lvl=18 wpm=27: 'K1ABC'
```

with its audio start and end (t0, t1), how long after its last character it was taken (lag), its level and speed.
The window's text is a separate buffer and reads as before; the extractor, fed earlier, decides a few calls
differently (CQ WW 20m 11-28, one hour: 328 real calls and 2 unconfirmed on, 330 and 2 off).

Measured on that hour (89,792 words after the first minute): a word is taken a median **19 s** after its last
character was keyed (10% within 7 s, 10% after 31 s). That is DeepCW's own stitcher: it commits characters once
they fall out of its analysis windows (up to 12 s, every few seconds, a 2 s freeze guard). The window adds its own
wait on top (0 to 30 s), so streaming saves about 15 s on average; a faster DeepCW would need its stitcher's
settings shortened, at a cost to measure.

This is a head start on a streaming chorus: DeepCW's words through a word-by-word rule (spot_rule3's `feed_decode`,
cdub89/SparkGap#86) beside a streaming decoder.

## A rival read less often: `chorus_rival_reads` (off by default)

The chorus holds itila2's call when DeepCW's text within 0.2 kHz in the last 10 minutes has a word one Morse error
from it. Often that word is a single slip in text where DeepCW read itila2's call many times: CQ WW 20m, EC5K read 87
times against EG5K once, K4ZW 18 windows against K4LW once (K4ZW never spotted). A fingerprint of both readings
(DeepCW's per-word tone, level and dit) put all 41 such holds in 20 minutes on one transmitter. With this on, a rival
DeepCW read in fewer windows than itila2's call, which it read in 2 or more, is no rival (logged `CHORUS <call>:
DeepCW read it n times, its rival <word> m: not a rival`; the spot's reason `itila2+DeepCW text`). Seven recorded
hours (CQ WW 15m and 20m, two days each; SS 20m and 40m; CWT 40m), the chorus replayed from each run's log: +20 real
calls (1,841 to 1,861), none lost, the unconfirmed spots the same. Without the wide judge in the replay; live, it
releases some of these holds already.

## The wide judge: `deepcw_wide_judge`

When itila2's rule spots a call DeepCW did not, and DeepCW read a call one Morse error from it on that frequency
(itila2 AB3CX, DeepCW TB3CX), the chorus holds itila2's call: the two disagree on who it is (`CHORUS held <call>:
itila2 alone, DeepCW read <rival> there`). With `deepcw_wide_judge` on, a third reader breaks the tie: e04's
**wide** DeepCW model (65 frequency bins over 400-1200 Hz, 3.6 M weights, about ten times the narrow model's size)
reads the bin's last 40 s of its DeepCW channel, and the call goes out when it reads itila2's call, and more often
than DeepCW's (`WIDE judge <call> ... spot`, then `CHORUS <call>: itila2+wide`). A tie settles nothing.

The scanner keeps each DeepCW channel's last 45 s (250 Hz complex, about 90 KB a bin) only while the judge is on;
the model reads on a worker thread, one clip at a time, so the decode loop never waits for it. The model is fetched
on first use from e04's repository at a pinned commit and checked (wide/VENDOR.md); it needs `onnxruntime`. Without
either the judge is off and says why in the log.

Why a judge and not a third voice: the wide model on every bin costs about ten times the narrow one (2+ cores per
busy contest band on an i5-9500T); as a judge it reads only the held calls, about 50-120 an hour per busy contest
band at about 1 s of CPU each (2-3% of a core a band). Why only these calls: as a filter on calls that went out it
does nothing (it read 25 of 26 unconfirmed extractor-confirmed spots and 20 of 26 unconfirmed itila2-alone spots:
those calls are on the air, callers or calls RBN did not confirm, not misreads), and on held DeepCW-alone calls it
passed a bust (F6T for EF6T). What it can't do: it reads calls, not who is calling, so a held caller it reads cleanly
goes out (N1TB calling II2Q once on CQ WW 20m in the first version).

Measured on 13 recorded hours, the same build with the judge off and on (another RBN skimmer within 1 kHz and 10 min;
one spot a call a kHz a 10 min): six hours the rule was first tried on, 1,263 real / 11 unconfirmed to 1,271 / 11;
seven hours never used before, 1,836 / 22 to 1,856 / 22. About +1% real calls, none unconfirmed. Calls it brought
back include TI7W (DeepCW read TE7W), IO4X (EO4X), LZ5R (RZ5R), DL5YAS (DL5YAU), AB3CX, SV1ME, EA6N, OK1DAU, K3CI.

## The wide judge's veto: `deepcw_wide_judge_callev` (off by default)

The other way round: a call only DeepCW and the extractor have, where itila2 read a near call instead (two or more of
its reads within 0.15 kHz, more than ours; one Morse error or up to two characters off), is held and goes to the wide
judge, which can only veto it: held when the wide model reads itila2's call more often, out otherwise. One read is no
veto, and a piece of our call (A3CWN of PA3CWN) is no rival. A tie goes to the known station: held when itila2's
call is a known call and ours is not (live 12-17: IZ6BG for IZ6BTN, read once each). Needs `deepcw_wide_judge`.

## Rescoring on DeepCW's own frames: `deepcw_rescore_log` and `deepcw_rescore_judge` (off by default)

DeepCW's top-1 decode is its weak link, not its ears: where it reads NT4E and itila2 NI4E, DeepCW's own frame
posteriors usually favour one of them clearly. `deepcw_rescore_log` (log only) scores each chorus dispute that way:
both candidate calls are force-aligned (CTC) against DeepCW's stitched log-posterior rows for its words near that
frequency (within 0.25 kHz, from 300 s before to a minute after), and one line gives the log-likelihood ratio of
itila2's call over DeepCW's (`RESCORE <itila2's> vs <DeepCW's> ... LLR +x over n words`). The rows come with DeepCW's
word records (the extractor reads the same ones); no C change.

`deepcw_rescore_judge` lets the ratio decide two kinds of dispute:

- an itila2 call held for a DeepCW rival goes out a minute later when DeepCW's frames favour it by an LLR of 5 or
  more (`CHORUS <call>: itila2+rescore (over <rival>, LLR ...)`), unless DeepCW's call is already out on that
  frequency (one station, one call);
- a DeepCW + extractor call itila2 read differently skips the wide model's veto when the frames favour it by 5 or
  more. It can only release, never hold.

Neither applies when one call is a piece of the other (KI4P and KI4PS, K6T and K6TTA): a lost tail or lead the frames
don't settle, so the wide judge decides as before. The third kind of dispute (the extractor overruled by itila2's
known call) is left to the existing rule, which does better there.

Measured on WF8Z-1's shadow against RBN: 463 disputes logged 12-19 to 12-21, rescoring sided with the real call in 95%
(itila2 held for a DeepCW rival, 211 of 221) and 96% (the veto disputes, 149 of 155, among them 149 of 151 where DeepCW
was right and itila2 busted). As a judge, 12-22 to 12-24: 61 decisions, 54 confirmed by RBN; every unconfirmed one
after the piece rule went in was also sent by WF8Z-1 without the judge. Needs `deepcw_wide_judge` and
`deepcw_wide_judge_callev` for the veto half.

## A streaming chorus: `cw_decoder: "chorus3"` (experimental, opt-in)

itila3 and DeepCW are both streaming decoders; the windowed chorus collects DeepCW's stream into itila2's windows.
`chorus3` runs them as they are: on every band, itila3's scanner (as `cw_decoder: itila3`) and itila2's scanner with
DeepCW decoding (a second scanner, role `dcw`, on the same span and IQ). itila3's committed words go through
spot_rule3 as always; DeepCW's word records (the ones `deepcw_stream` logs) go through a second spot_rule3, one word
at a time, as `dcw3` decodes. The chorus combines the two as it does for `chorus`, with itila3 in itila2's seat.
`deepcw_callev` (v2) and `deepcw_stream` come on with it; DeepCW's own windows are not used. The DeepCW scanner takes
the config's tone lock and AFC, as `chorus`'s does (the itila3 scanner refuses them). RTP and file mode; the C
receiver (HPSDR radios) still runs one scanner per band. Its log lines name itila3 where `chorus`'s say itila2 (`CHORUS held <call>:
itila3 alone, DeepCW read <rival> there`, `DeepCW+itila3`, `itila3 too`).

itila3's own misreads are the kind DeepCW sometimes shares, so three options decide an itila3-alone call DeepCW did
not spot (all off by default; `chorus3` wants all three):

- `chorus_near_rival`: held when DeepCW read a **near** call there in the last 5 minutes (two characters off,
  Morse-near, or ours a piece of it): the runner's call, ours a mangle of it (Y9R for TM9R, K48X for K4NDX).
- `chorus_silent_listen`: held when DeepCW decoded within 0.15 kHz, from 60 s before to 30 s after, and read
  nothing near it (one-off garbles: Q00T, O0MMM).
- `chorus_dcw_majority`: DeepCW's text agrees only when it read our call at least as often as any near call there
  (Y9R once, TM9R a dozen times).

The first two make a call wait 30 s for DeepCW's text (it lags) and go out if DeepCW reads the call meanwhile. A
beacon at home, and the same station in another form (RA0LQ/M, RA0LQ/MM), are never held. On `chorus` itself the
first two cost more real calls than they save (5 recorded hours: 1,740 / 14 to 1,732 / 11) and `chorus_dcw_majority`
does nothing useful there; with itila3 in the seat they are what make it work.

Measured, 5 recorded hours (CQ WW 20m and 15m 11-28 and 11-29, 9A 20m), real / unconfirmed against RBN: `chorus`
1,752 / 15; `chorus3` with the three options **1,810 / 12**. CPU about 2× `chorus` on a busy contest hour (2,913 s
against 1,479 s on CQ WW 20m), memory about the same live (1.4-2.9 GB for 10 bands on WF8Z-1's shadow, CW only).
Live, WF8Z-1's shadow against WF8Z-1 on 12-27 (RAC Winter Contest, Stew Perry): the same real call-bands (1,648
against 1,645), junk 0.3% against 0.4% (rbn-node-validation: 6 busts and 17 callers-as-CQ in 21 h, against 9 and 41
for WF8Z-1's day), and spots a median 11 s **ahead** of other skimmers against WF8Z-1's 20 s behind (itila3 commits
each word about 1.6 s after it ends; no window to fill).

## Building

```
make native
make dcw4        # needs glib's development files: sudo apt install libglib2.0-dev pkg-config
```

`make dcw4` rebuilds `libitila2_scanner.so` with DeepCW channels; `make native` puts the plain one back. x86-64
runs the network on AVX-512 where the CPU has it (AVX512F/DQ/VL: recent AMD Ryzen and EPYC, Intel's server and
workstation chips; the same bits as AVX2; how much faster depends on the CPU: 1.56 to 0.86 ms a window by
IonoSpotter's measure, 5.16 to 4.55 ms (11%) on an i7-1165G7 laptop chip), else AVX2 + FMA,
else SSE2; other CPUs run the plain C path. `make dcw4-isa-test && ./dcw4_isa_test dcw4/deepcw-v4-narrow.bin`
says which a machine runs and checks AVX-512 against AVX2. glib 2.72 or later (`make dcw4` stops and says so on
an older one).

```
make callev      # the extractor check (deepcw_callev): libsg_callev.so, also needs glib's development files
```

The scanner picks its fastest code path per CPU (`target_clones`), which needs gcc 12 or newer; older gcc (Ubuntu
22.04's gcc 11) builds the plain loops instead: the same results, without the AVX2/FMA speed-up.

## Config

| Key | Default | |
|---|---|---|
| `cw_decoder` | `itila2` | `deepcw`: DeepCW decodes every bin; `chorus`: both decode every bin, their decisions combined; `chorus3`: itila3 and streamed DeepCW on every band (above) |
| `deepcw_compare` | false | with `itila2`: DeepCW's text logged beside itila2's as `DCW4 raw` lines (file mode and the Python decode path); a diagnostic for where itila2 loses a signal |
| `deepcw_weights` | `dcw4/deepcw-v4-narrow.bin` | the network's weights, checked against their SHA-256 when loaded |
| `deepcw_callev` | off | with `chorus`: `"v2"` (or another IonoSpotter extractor preset: `fast`, `balanced`, `strict`) holds a call only DeepCW spots until itila2 or the extractor has it too (above); needs `make callev` and MASTER.SCP |
| `deepcw_alone_beacon` | off | with `deepcw_callev`: a beacon at its home is a DeepCW-alone call's second voice (above) |
| `deepcw_stream` | off | with `chorus` and `deepcw_callev`: DeepCW's words taken every second and logged as they close; the windowed chorus unchanged (above) |
| `chorus_rival_reads` | off | with `chorus`: a DeepCW rival read less often than itila2's call is no rival (above) |
| `deepcw_wide_judge` | off | with `chorus`: `true` (the wide model fetched to `wide/deepcw-wide.onnx`) or a path to it: a held itila2-alone call goes out when e04's wide model, reading the bin's last 40 s, reads it more often than DeepCW's call (above); needs `make dcw4` and `onnxruntime` |
| `chorus_near_rival` | off | with `chorus3` (or `chorus`): an itila3-alone call is held where DeepCW read a near call in the last 5 min (above) |
| `chorus_silent_listen` | off | with `chorus3` (or `chorus`): an itila3-alone call is held where DeepCW decoded but read nothing near it (above) |
| `chorus_dcw_majority` | off | with `chorus3`: DeepCW's text agrees only when it read the call as often as any near call (above) |
| `deepcw_wide_judge_callev` | off | with `deepcw_wide_judge`: the wide judge can veto a DeepCW + extractor call where itila2 read a near call (above) |
| `deepcw_rescore_log` | off | with `deepcw_callev`: each chorus dispute scored on DeepCW's own frame posteriors, one `RESCORE` line each (above) |
| `deepcw_rescore_judge` | off | with `deepcw_callev`: the rescoring decides two kinds of dispute (above) |

## Cost

On a busy contest band (CQ WW 15m, file mode, i7-9700K): about 0.16 of a core per band against itila2's 0.12,
the same memory. Live on ten bands of an ordinary night: about 0.6 of a core. The chorus, live on ten bands
(i7-9700K): about 0.74 of a core and 1.0 GB. No GPU.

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
- The window's text is DeepCW's words since the last 30 s window. DeepCW itself streams, its words a median 19 s
  behind the air with the stitcher's default settings (`deepcw_stream`, above), which a streaming rule could use
  for faster spots.
