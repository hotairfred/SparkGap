<!-- markdownlint-disable MD013 -->
# itila2: design and rationale

itila2 is a second CW decoder chain for SparkGap, kept beside the original itila chain so the two can be compared on the same audio. It shares itila's architecture (wideband IQ, a scanner that spawns one channel per signal, an HMM decoder per channel) and changes the parts that measurement showed to be limiting. This note describes how itila2 works, what differs from itila, and the evidence behind each difference.

Status: the decoder, scanner and spot rule (`spot_rule: repeat`, the default with itila2) are in this repository. Lock-on, CQ groups and CQ qualifiers (rules 2, 4 and 6) are part of the rule; their former keys `spot_rule_lockon`, `spot_rule_cq_groups` and `spot_rule_cq_qualifiers` are ignored. Development is tracked in `cdub89/SparkGap#8`.

## Selecting it

| Config key | Value | Effect |
| --- | --- | --- |
| `cw_decoder` | `itila2` (default) | `itila2_core.c` + `itila2_scanner.c` (`libitila2.so`, `libitila2_scanner.so`) |
| | `itila` | `itila_core.c` + `itila_scanner.c`, Fred's chain, unchanged |
| `spot_rule` | `off` (default with `itila`) | the original spot path (`_itila_extract_cq_call`, `SpotTracker.process`) |
| | `repeat` (default with `itila2`) | `spot_rule.py`: whole decode windows go to `RepeatSpotRule` |
| `spot_rule_split_runs`, `_runner_signs`, `_window_join`, `_owner_listed`, `_takeover_idle_s` | built in | with `spot_rule: repeat` since cdub89/SparkGap#46: split runs, runner signs, window join, owner listed (with a known-call list) and a 180 s takeover; the keys are no longer read (`BUILT_IN_KEYS`), and `spot_validation_threshold` is removed |
| (split runs) | | words run together with no gap are split before rule 1 (`CQCQDE` -> `CQ CQ DE`; after a CQ word, `CQ POTADEW3RA` -> `CQ POTA DE W3RA`); letters run into DE join the call after them when the gap fell inside the call (`CQ POTADEW D9DWX` reads `CQ POTA DE WD9DWX`) |
| `spot_rule_fragments` | off (default) | with `spot_rule: repeat`, a call 2-4 characters shorter than a longer call heard near the same frequency, and contained in it (K1V of K1VUT), waits: `even` (suggested) while the longer call has as many copies, `any` while it has any; add `stray` to give no copy to `TEST K1V U T`. Delays, never adds spots; `rtty_spot_rule_fragments` is the same for the RTTY rule |
| `spot_rule_clip_busts` | on (default; `false` off) | both spot rules (the Gated Rule from 12-2026: gate 4). With `spot_validation_calls` `rbn` or `rbn+skcc`, a call that is a longer call cut off at its end or start (K1AY of K1AYZ, W3P of W3PYF, H8A of KH8A) does not spot while that longer call was decoded within 0.3 kHz in the last 10 minutes and had, on its best day of the RBN known-call days, 10 or more skimmers and twice the shorter one's. A first character that lost its leading elements (MX4U and WX4U of 3X4U) counts too, at five times the skimmers, when the shorter call is under 10 skimmers and not in MASTER.SCP. WF8Z-1 live windows 11-11 and 11-12: 9 unconfirmed clips and 5 clips another skimmer shared removed, no other spot changed. Gated Rule, CQWW 2026 and 11-24/25: 44 unconfirmed fewer and 16 clips other skimmers shared (TB3CX of AB3CX: 1,706 of its 1,712 RBN spots beside AB3CX), no real call lost |
| `spot_rule_lead_dits` | off (default) | a call that is a longer call read with 2 or more of its leading dits lost, letter gaps aside (MX4U and WX4U of 3X4U, M5IMO of SM5IMO), does not spot while that longer call was decoded within 0.3 kHz in the last 10 minutes, in 2 windows or more and twice as many as the shorter call. Needs no call list or RBN counts, so it covers a DXpedition on its first days. WF8Z-1 live windows 11-14 to 11-16: 12 spots removed, all busts of 3X4U, no confirmed call lost |
| `spot_rule_gates` | off (default) | with `spot_rule: repeat`, `spot_rule2.py` in place of `RepeatSpotRule` (requirements and their sources: [SPOT_RULES.md](SPOT_RULES.md)): a call spots only when every gate is true, checked in order, and the log names the first that is false. S: each bin keeps its last 256 decoded characters. 1 shape. 2 not in BadCalls.txt. 3 read 2 (patt3ch + pattern), 3 (unflagged) or 5 (no pattern) times, and once more when the call is not on the `spot_validation_calls` list. 4 the most-read call in its buffer (a tie spots neither; a call split by a gap, K1V UT, is a read of K1VUT when K1VUT is read there; a cut-off copy, N5T of N5TJ, never wins; noise or sign-off letters and a portable form make no longer call). 5 CQ or TEST in the buffer. 6 an enabled qualifier acts as CQ. 7 the call is tied to the keyword (first call within 3 words after it, or after DE with the keyword before DE, or `TU <call> TEST`; never the call before DE, never a call followed by its exchange). 8 the keyword is not right after another call. 9 the copy beats every other copy of the call more than 1 kHz away on the same band, last 60 s, by 6 dB of decoder SNR (a tie spots none; a multi-op on two bands spots on both, and a node's own call goes in BadCalls.txt). 10 not spotted within 1 kHz in 10 minutes. 11 inside the decoded window, outside NotchedFreqs.txt. 12 a /B, NCDXF or listed beacon skips 5 to 8. Off: spots identical to `repeat`. CWT 40 m 10-08 and the 11-01 net replays, and 18 h of WX7V-1 live (11-14): unconfirmed 5.2% vs 6.2% for `repeat`'s rule at Normal on the recordings (cdub89/SparkGap#51) |
| `spot_rule_qualifiers` | none (default) | with `spot_rule_gates`, the event words that act as CQ on this node (gate 6), from SS NA FD CWT SST MST POTA SOTA WWFF IOTA SKCC QRP DX: `["CWT","SST","MST"]` spots `CWT K5AX` as `CQ K5AX` |
| `spot_rule_bad_calls` | off (default) | with `spot_rule_gates`, calls in `BadCalls.txt` beside the config, one per line (the Aggregator's file), never spot (gate 2): a node's own call and its busts while it transmits |
| `spot_rule_scp` | off (default) | with `spot_rule_gates`, the MASTER.SCP filter: a call in neither MASTER.SCP nor the `spot_validation_calls` list never spots (gate 2); with no list, MASTER.SCP alone decides; beacons excepted. WX7V-1, 28 h (11-18 and 11-19), with MASTER.SCP and RBN known calls as the list: Potential Junk 0.9% to 0.5% and 8 of 9 busted calls stopped, for 54 of 2,016 spots; MASTER.SCP alone, with no known-list exception, removed no more junk and cost 519 confirmed spots (cdub89/SparkGap#58) |
| `spot_rule_notched_freqs` | off (default) | with `spot_rule_gates`, no spot on a frequency in `NotchedFreqs.txt` beside the config: a kHz or a range per line, `7074-7077` or `7074 7077` (the Aggregator's file; gate 11) |
| `spot_validation` | off (default) | with `spot_rule: repeat`, `permissive`, `normal` or `aggressive`: a confidence score replaces rules 2 and 3 (see below) |
| `spot_rule_clean_cq` | off (default) | with `spot_validation`, a call that signs a CQ cleanly in any of its windows adds 1.0 to its score (`CLEAN`): CQ, TEST or QRZ, then DE and the call, then nothing, a sign-off (K AR KN BK SK) or the same call again (`CQ CQ CQ DE WA6BBQ`, `CQ DE F6FAI AR K`); a second copy one letter off (`DE W3FE W3F`) only when the call list knows the call and not the other reading. Lifts one clean CQ heard in one window over the `normal` bar. WF8Z-1's 11-11 and 11-12 live windows: +17 and +14 confirmed calls, none lost; 6 and 7 new unconfirmed spots, plain CQs (9 of the 13 stations RBN spotted elsewhere that day) |
| `spot_validation_calls` | off (default) | with `spot_validation`, a call list adds to the score: `scp` (MASTER.SCP), `rbn` (RBN known calls, `rbn_known.py`) or `rbn+skcc` (those and SKCC member calls, `skcc_roster.py`) |
| `rbn_known_dir` | `rbn_known` (default) | with `spot_validation_calls: rbn`, cache of the RBN daily archives, refreshed at start |
| `rbn_known_days` | 7 (default) | with `spot_validation_calls: rbn`, days of archives a call can be known from |
| `rbn_known_drop_busts` | off (default) | a call that reaches 10 skimmers on a day only as a bust many skimmers share is not known from that day: another call that day had 5 times its skimmers, and it is that call with up to 3 letters glued on (K5MVSS beside K5MV in Sweepstakes) or one edit from it (AA3N beside AA3B); MASTER.SCP calls are kept. For the validation list and `itila_known_calls: rbn`. 310 of 10,246 calls dropped on 11-03..11-09 |
| `itila_decode_threads` | 1 (default) | number of bins decoded in parallel, and scanner DSP worker threads |

Decoder and scanner are selected together: an itila2 decoder on itila's scanner (or the reverse) is never run. The spot rule follows the decoder unless `spot_rule` is set (`repeat` with itila2, `off` with itila); setting it scores either chain under the other rule.

## Signal chain

```text
SDR IQ (Flex DAX-IQ 48/96 kHz, HPSDR, or a WAV)
  -> scanner: FFT scan (4096 points), CFAR peaks, spawn one bin per signal
  -> per bin: mix to baseband, stage-1 FIR to 12 kHz, stage-2 FIRs to 2 kHz
     on two paths (narrow and wide), magnitude, stage-3 FIR to 200 Hz envelope
  -> decoder, per 60 s window per path:
     level reference, EM-fitted two-state HMM, forward-backward posterior,
     marks and spaces, despeckle, timing fit, beam search over Morse
  -> decoded text per window
  -> spot rule (CQ/TEST, exact repeats, one-edit vote) -> telnet DX spots
```

## Scanner (`itila2_scanner.c` against `itila_scanner.c`)

| | itila | itila2 | Why, and evidence |
| --- | --- | --- | --- |
| FIR inner loop | modulo per tap | two straight loops, same taps in the same order (SC2) | Every decoded line identical on all recordings; CWT CPU 0.57 to 0.41 x real time |
| Sample counters | `int`, overflow after about 6 h at 96 kHz (3 h at 192) | wrapped at common multiples, time counters `int64_t` (SC3) | Out-of-bounds writes after hours of running. Also in itila via `hotairfred/SparkGap#8` |
| Stage-1 FIR | about 13 dB rejection at the 12/24/36 kHz fold bands | longer FIRs, 40 dB or more at the folds (SC9) | Strong stations were decoded and spotted 12 kHz away; alias pairs 230 to 6 on B1. Also in itila via `hotairfred/SparkGap#8` |
| Narrow path | magnitude of the stage-2 output | 40 ms Hann window before the magnitude (SC5) | Sharper key-state on the narrow path; adopted in `e2a0958` |
| Wide path | stage-2 FIR to 200 Hz only: -2 dB at 200 to 300 Hz, -14 dB at 400 to 500 Hz | channel filter after stage 2: flat to +-75 Hz, -60 dB by +-150 Hz | Neighbours leaked into the wide path; the narrow path alone loses fast CW. 40m CWT shared with CW Skimmer 77 to 76, spots it never sent 30 to 21; 20m: calls both CW Skimmers decoded 75 to 76, SparkGap-only call strings 483 to 448; W1AW unchanged; CPU +3 to +9% |
| New bin start | first element often lost | 1 s of IQ replayed into a new bin (SC7) | +4 calls on the fixed set |
| Bin spacing | peaks snapped to a 50 Hz grid; a new bin blocked only when closer than 50 Hz, so the next grid point of the same signal always spawned | spacing 75 Hz measured on the interpolated peak frequency; the bin centred on the average of its candidate's peaks within 25 Hz (SC11) | One strong station took 2 to 5 bins: wasted CPU, and one transmission counted as several windows by the spot rule. CPU -41% (20m 1 h) and -43% (20m CWT); CWT spots CW Skimmer never heard 16 to 5. Co-channel stations 100 Hz apart (K1GU next to WJ9B) stay separate |
| Bin lifetime | spot evidence only | spot evidence only | A word keep-alive was tried and removed: noise decodes (ES, IS, E5E) kept 170 of 219 bins alive and memory only grew |
| Threads | one | per-bin DSP split over a worker pool (`itila_decode_threads`) | Main thread 99% to 15%; 4 min replay 101 s to 59 s, identical decodes |

## Decoder (`itila2_core.c` against `itila_core.c`)

Shared with itila: the 200 Hz envelope, a two-state HMM (mark, space) whose parameters EM fits per window, speed marginalised over 16 WPM bins, forward-backward posterior, run lengths, beam search over the Morse tree, callsign extraction. itila2 searches speeds up to 35 WPM: noisy windows pin the speed estimate at whatever the cap is (12 to 17% of windows at 35, 38, 40 or 45), and a sweep of those four caps on three recordings found 35 best by a small margin (fewer busted calls, one character less W1AW error). The speed reported with a spot is measured separately (see below), so it is not limited by the cap.

| | itila | itila2 | Why, and evidence |
| --- | --- | --- | --- |
| Level reference | the whole window divided by its 99th percentile: one mark level per 60 s | a two-way peak follower (0.2 s decay) gives each element the level of its neighbourhood; the floor is the larger of 10% of the window's range and 8x its noise; 55% of the local peak maps to full mark level (DC5) | W1AW's element level moves 3 to 4 times within seconds, so a window-wide level dropped and split weak elements. Known-text character error on W1AW 42/54/34% to 3.1/3.7/1.9% on three clips (one never used for tuning). The noise floor keeps steady signals intact: without it, 20m recall halved because noise between transmissions was stretched into text |
| Carry | each window decoded on its own | the unfinished last word (up to 20 s) is carried raw into the next window and normalised together with it | Words cut at window boundaries |
| Sub-dot runs | every run is an element or a gap | runs shorter than 0.4 dot (rounded) are absorbed into their neighbours, shortest first (DC6) | A 25 ms dip split a dah into a dah and a dit (ON read YN). Rounding up instead cost 3 confirmed CWT spots |
| Dit unit for spaces | from the EM speed estimate | fitted from the window's own mark runs (C2) | The EM unit was often wrong on clean keying (11.3 samples for a true 13), so every gap threshold was mis-scaled. +1 to +2 calls on each of four recordings, nothing lost |
| Dit and dah for marks | 1 and 3 units of the EM speed | fitted dit and dah from the marks, CWReader-style (C7); a second pass when dahs hide the dits (C10) | +1 held-out call, nothing lost |
| Letter/word gap boundary | fixed 5 units | fitted from the window's gaps, idle time excluded, with a class-separation guard (C1) | Operators whose letter gaps run 4 to 5 units were split into extra letters (W6TED) |
| Per-bin memory | none | last fitted dit and dah kept per handle, used when a window has too few marks to fit (DC1) | Short windows no longer fall back to a wrong unit |
| Reported WPM | EM speed estimate | median of mark plus following element gap (2 units after a dit, 4 after a dah); the EM estimate when a window has fewer than 8 | The level decision lengthens marks and shortens gaps by the same amount, so marks alone read slow: 40m CWT spots were 0.79x CW Skimmer's WPM, now 1.00x, 112 of 129 within 3 WPM. Decoding is unchanged |
| Noise inside a window | a window that passes the evidence test is decoded whole | keying between pauses of 5 units (fastest speed) is scored alone against noise; segments under `SEG_RATE_MIN` (300 log BF per second) are blanked before the beam | Noise stretches in a passing window decoded as E, I, S, 5 strings. 20m h2h: SparkGap-only call strings 448 to 169, dit noise 200 to 6, calls both CW Skimmers decoded 76 to 77; WX7V/5 calls held on 40m CWT (77), 20m 10-06 (8), 20m CWT 09-23 (49); W1AW unchanged; log -30 to -60%; CPU +6 to +9% |
| Decode buffers | per handle, about 1.6 MB each (two handles per bin) | one set per decode thread; a handle keeps only its carry and fitted values | Memory grew with every bin on a busy band. 200 handles 325 MB to 8.5 MB; replay peak 2,055 to 1,202 MB on the 40m CWT; every decoded line identical on the 20m hour, 40m CWT and W1AW |
| Window test order | evidence (16-speed forward-backward) then separation | separation first; the forward-backward runs only when separation passes | A window under SEP_MIN fails either way (1,742 of 1,745 failures on the 20m hour). Identical output; CPU -6% on the 20m hour, -8% on a quiet 17m band |

## Spot rule (`spot_rule.py`, `spot_rule: repeat`)

The reference is WX7V/5: CW Skimmer at validation Normal with no Master.dta, feeding the Aggregator, which forwards only CQ-tagged spots. The rule mirrors what that node sends.

1. The call is the sender of a CQ group. A group opens at CQ or TEST, or at DE when CQ or TEST came earlier in the window with no call between and the call is sent twice (`CQ SKCC DE K4DH K4DH`). The sender is the call inside the group or within 3 words after its keywords; keywords right after the sender close the group, and the next transmission (usually a caller) starts after them: `CQ TEST W6YH`, `CQ W6YH TEST`, `TEST W6YH`, `CQ TEST W6YH TEST`. `TU W6YH` and a bare `W6YH TEST` open no group: on two CWTs they promoted callers. With `spot_rule_split_runs: true` (off by default), words run together with no gap, common in hand-sent CW, are split first when the whole word reads as keywords, an event tag after CQ or TEST, and a call: `CQCQDE`, `CQCQWESDE`, `CQPADEW3RA` (PA QSO Party 10-10: 24 nearby misses had them). A call followed by DE and another call (`CQ S52Y DE N8EM`) is the station being called and is no sender.
2. The exact call must be copied in 2, 3 or 4 decode windows, by its pattern (patt3ch.lst), as CW Skimmer validates, within 0.5 kHz and the last 10 minutes. No SCP check: 8 of the 12 calls WX7V/5 sent in a 41-minute sample were not in MASTER.SCP. Portable calls stay whole (HK3/NP4Z, N5AW/0). Every CQ group naming the call is a copy, also several in one window (`CQ WES DE N5QLZ N5QLZ K CQ WES DE N5QLZ` is two), so a slow hand-sent CQ repeated in one window does not wait for the next; the two LPF paths of a window are not added. One transmission counts once: when two bins sit on one signal, a copy from the second bin less than one window length after the first is the same audio.
3. One vote on garbled decodes: a call does not spot while a call one edit from it has as many copies or more near the same frequency; a tie waits for the next window. Nothing is renamed and no copies are pooled, so near-identical real calls on one frequency (N4VI next to N4ZZ, K3WW next to K2TW) both spot.
4. A call followed by a name and a number (a caller being sent the exchange) does not count. A word of 2 to 5 letters right after CQ or TEST is the window's CQ qualifier (`CQ PA`, `CQ FD`, `CQ DX`) and is no name wherever it appears in that window, and a keyword is no number or state: `CQ PA WB3EML PA CQ PA WB3EML` names WB3EML twice.
5. The spot goes out on the strongest copy (bin SNR), once per call and band per 10 minutes unless it moves 1 kHz or more (CW Skimmer re-sent runners after 1 kHz moves on the 40m CWT). Per band, so a station running two bands (multi-op, SO2R, 2BSIQ) is not re-spotted at every switch: on the PA QSO Party evening AA3B went 103 spots to 12.
6. Lock-on. A call named by a CQ group owns the frequency it was copied on, within 0.5 kHz. While it owns it, the owner's later sign-offs (`TU W6YH`, `DE W6YH`, `W6YH TEST`; not a bare `W6YH`) count toward rule 2, and a bare TEST right after the owner's call names nobody: in `TU W6YH TEST EI4KF 5NN AT` the TEST is W6YH signing and EI4KF is the next caller, even when the exchange is garbled or in cut numbers (`5NN AT` is zone 10), which rule 4 does not read. A CQ group naming another call does not count while the owner's call is in the same window (`CQ AZQP K6NR` decoded as `CQ A6QP K6NR` is K6NR garbled), unless that call is one edit from the owner and in a more trusted tier of rule 2: then the owner is the garble (BW3IO for W3IO) and the call counts as in a window without the owner; in windows without the owner it counts as usual, and the frequency passes to that call once it has rule 2's copies there. Ownership lapses after 3 minutes without the owner's call there. A call never named by a CQ group never owns a frequency, so `TU <caller>` cannot promote a caller. A sign-off followed by one or two stray letters that complete a longer call (`KF2A T K`) does not count: the owner may be a fragment of a call split at a gap.

Validation (`spot_validation`, off by default) replaces rules 2 and 3 with a confidence score, computed at each new copy. It adds up: the number of copies and of windows they came from; the call's pattern tier; whether the call was heard 10 minutes or more earlier; whether both decode paths of its windows read it (as far as they have arrived when the copy is scored); whether it is sent twice in a group (`DE K4DH K4DH`); a rival, meaning a call one edit away or the same Morse elements with the letter gaps elsewhere (`C0TT` for `NN0TT`, `N7HR` for `N7HRK/M`) with 2 or more copies near the same frequency; and, with `spot_validation_calls`, membership of a call list. The weights are a logistic fit on the three legs of the 10-12 to 10-14 dry run, every spot checked against RBN. A call spots when the score reaches 1.25 (permissive), 3.0 (normal) or 5.0 (aggressive). Each leg scored with weights fitted on the other two, against 990 good spots on 496 stations and 2.2 busted or unconfirmed spots per 100 for rules 2 and 3:

| Level | Call list | Good spots | Stations | Bad per 100 |
| --- | --- | --- | --- | --- |
| permissive | none / scp / rbn | 1255 / 1282 / 1348 | 634 / 641 / 673 | 5.1 / 5.3 / 3.7 |
| normal | none / scp / rbn | 1030 / 1100 / 1177 | 502 / 537 / 579 | 2.2 / 1.7 / 1.3 |
| aggressive | none / scp / rbn | 644 / 738 / 892 | 295 / 338 / 438 | 0.8 / 0.4 / 0.2 |

The `scp` row is MASTER.SCP release 2026.02.02. SCP lists contest entrants: it held 51% of the 774 real calls heard in the dry run, and the 10-14 release 40%. The `rbn` list is every call 10 or more other skimmers spotted in CW on one of the last 7 days of RBN's public daily archives (`https://data.reversebeacon.net/rbn_history/`, no login): 76% of the real calls and 1 of 26 busts. Our own spotter (`callsign`, any suffix) is left out, so a call we bust never vouches for itself; our calls enter the list when other skimmers confirm them. With `rbn+skcc`, the calls of the public SKCC membership list (`https://www.skccgroup.com/membership_data/skccdata.txt`, fetched at most once a day) join the list: members key by hand, the CW the decoder misreads most, and many call CQ too seldom to show on RBN. With the 7-day RBN list, normal gave 1202 good spots on 592 stations at 1.1 bad per 100 (RBN alone: 1177, 579, 1.3) and aggressive no busted or unconfirmed spot; only 3 of 26 busts are member calls. `rbn_known.py` fetches any missing day at start (yesterday is published the next day), 10 s apart, and caches each day's counts; a long `rbn_known_days` is best filled once beforehand with `python rbn_known.py --callsign <call> --days <n>` (365 days: about an hour).

No speed limit applies on this path. The original spot path drops windows above `MAX_WPM` (40) because it can rename a fast, garbled fragment to an SCP call; this rule never renames and needs the exact call after a CQ in several windows. CWT runners read 42 to 48 WPM here: without the limit the two CWT replays gain 6 calls, all confirmed by RBN (WG3J, NJ3K, N3AD on 40m; NT6Q, W8FJ, WG3J on 20m), lose none, and nothing extra spots on a 20m non-contest hour, a 17m dead band or 40m noise.

Rules 2 and 3 replaced six near-miss special cases (truncation, glued K, glued greeting, lost letter, copy wait, 2:1 merge) and their word lists. Those interacted: one garbled "CQ CWT K8BZTRQ" held back K8BZ's 26 clean CQ windows. On audio-time replays against WX7V/5 the simple rule shares as many calls (40m CWT 75 of 91 against 76, 20m CWT 49 of 57 against 48) with fewer it never sent (33 against 40) and fewer busts of nearby runners (18 against 26). Our decoder repeats some busts exactly (W6AYK for W6AYC, AD4E for AD4EB), which is why exact repeats alone are not enough here; CW Skimmer's own output lists near-identical real calls on one frequency (62 pairs on the 40m CWT), which is why the vote never merges.

In file mode the rule counts in audio time (`SpotTracker.clock`), as live; replays run about 3x real time.

Against the original path: the original spots an SCP call on its first CQ sighting or after repeat sightings without CQ (so callers can spot), spots non-SCP calls as `[unverified]`, and substitutes nearby SCP calls (W8HO became W8HOT). Live spots from the repeat rule match its replay scoring.

## How it is measured

| Measure | Source | Used for |
| --- | --- | --- |
| Character error against known text | W1AW code practice and bulletins (CW Skimmer copies them nearly perfectly); clips and harness in the bench folder | Decoder changes: tune on one clip, check on held-out clips |
| Spots shared with the reference | WX7V/5 Aggregator log (CQ spots sent to RBN) on the same radio | Spot-level recall at the Lakehouse |
| Confirmed | `tools/eval/rbn_confirm.py`: another RBN skimmer heard the call within 1 kHz | Precision; WX7V/5's own spots excluded |
| CPU and memory | `/usr/bin/time` on replays; bins and RSS on the status line live | Cost; every change must be CPU-neutral or cheaper |

Call-count scoring alone (5 to 33 calls per recording) could not separate real gains from noise; the known-text measure is what made DC5 and DC6 visible.

## Results

File-mode replays, both chains with the default spot path (no spot rule), `itila_decode_threads` 4 for itila2. Reference: WX7V/5, the Lakehouse CW Skimmer on the same FLEX-6600 (its Aggregator log of CQ spots sent, or its telnet output for the 09-23 CWT).

| Recording | itila | itila2 |
| --- | --- | --- |
| W1AW clips A / B / C, character error vs true text | no bin on the W1AW tone (itila2 decoder on itila's scanner: 49.5 / 69.4 / 34.0%) | 3.1 / 3.7 / 1.9% |
| 40m CWT 2026-10-08, 1 h: WX7V/5 calls shared / calls WX7V/5 did not send | 76 of 91 / 263 | 81 of 91 / 171 |
| 20m 2026-10-06, 1 h: WX7V/5 calls shared / calls WX7V/5 did not send | 4 of 17 / 15 | 6 of 17 / 26 |
| 20m CWT 2026-09-23, 26 min: CW Skimmer CQ calls shared | 46 of 57 | 49 of 57 |
| CPU time, the three replays | 3257 / 1523 / 756 s | 1797 / 1027 / 459 s (-33 to -45%) |

On a live 40m CWT hour (2026-10-08, FLEX-6600, itila2 with the spot rule) no IQ was lost or trimmed and bins peaked at 184 with 1.1 GB.

Where both itila2 and CW Skimmer misread W1AW, the received element itself is cut (a dah reads short or a dit is missing): RUN TO BE, EDT, THURSDAY, FROM, W1AW. On a hand-keyed 40m net both produce nearly the same text, oddities included.

## Tried and rejected

| Change | Result |
| --- | --- |
| Fade gain applied to the fitted mark level after EM (C3 to C5) | Damaged steady signals, or did nothing once tamed |
| 30 Hz matched envelope channel (C6) | Rounded mark edges; fewer spots |
| Four times longer scan FFT (C8) | Separated close carriers but lost calls |
| Mark level per segment after the gate (C9) | Fewer calls |
| Per-state variances, soft decisions (DC2, DC3) | No gain |
| Window continuity alone (DC4) | No gain |
| Word keep-alive (SC6, SC10) | Noise kept bins alive; memory grew |
| Spot rule: one runner per frequency (plurality tally) | Junk 44 to 7 but 15 real runners lost: runners share frequencies in a CWT (K5SJC and N7US on 7037.5) |
| Spot rule: family vote over similar calls (edit distance and prefixes) | Renames real stations (N4F inside N4FOX), lets glued text win (AB0CDKN); more junk than it removed |
| Spot rule: exact repeats only, as CW Skimmer | Best recall, but our decoder repeats its busts exactly: junk 44 to 92 |
| Peak-prominence mask at spawn | No gain beyond SC11 |
| Level reference with a range-only floor | Halved 20m recall (noise stretched into text) |

## Future work

### Web-888 and HPSDR multi-band, alongside the Flex

itila2 has been developed and measured on one band from a Flex (DAX-IQ, 96 kHz). The next platform is the Web-888 SDR receiver, which SparkGap reaches through HPSDR protocol 1: the multi-band C receiver path (`hpsdr_fast.c`), the same path Fred runs in production (`sk_5band.json`, 8 bands). The Flex path stays; the two are complementary (a Flex operator skimming one band on a spare panadapter, a Web-888 skimming several bands at once).

What carries over: the decoder changes (DC5, DC6, C1 to C10) live in `itila_feed` and run unchanged on the C path; the scanner changes (SC2, SC3, SC9, SC11) and the scanner worker pool are inside the scanner library both paths share. The spot rule applies to any decoded window.

What needs checking or work before itila2 can run there unattended:

| Item | Why it matters |
| --- | --- |
| itila2 on the C decode path, measured | So far only the Flex and file paths are measured; the C path decodes inside the scanner's worker thread |
| Multi-band poll loop never marks bin evidence (`cdub89/SparkGap#5` L2) | Bins with real stations are evicted and respotting breaks |
| No exception isolation in the main poll loop (L4) | One bad result stops the daemon |
| HPSDR packet loss never counted; `hpsdr_stop` can hang; IQ ring without memory barriers | Silent audio loss, and failures on ARM single-board computers |
| CPU across bands: Fred's 8-band replay saturates at about 1,470 bins (1.5 M envelope drops in 6.5 min) | SC11 removes about a third of the bins; Fred has offered to run his 8-band test on it |
| Replay tools: `hpsdr_proxy` multi-receiver WAV replay (`hotairfred/SparkGap#12`) and the all-band 24-bit recorder (`hotairfred/SparkGap#11`) | A Web-888 capture can then be replayed band for band, as the Flex recordings are today |
| A reference for each band | The Lakehouse comparison uses one CW Skimmer on one band; a multi-band reference has to be chosen |

Order: a single band from the Web-888 first, scored the same way as the Flex runs; then the bands Fred runs; then unattended operation.

### Other

- Hand-keyed fists (bugs, sideswipers, straight keys): fit the timing per transmission instead of per 60 s window; a daily hand-keyed 40m net and the operator's own sideswiper make known-text test material.
- Windows support (`cdub89/SparkGap#5`): most RBN nodes run Windows; the native libraries need Windows builds.

## Open

- Hand-keyed fists (bugs, sideswipers, straight keys): dah lengths vary, and a net puts several fists in one 60 s window. Next candidate: fit the timing per transmission instead of per window.
- A CQ at the end of one window with `DE call` at the start of the next is not linked by the spot rule (NV4H on 40m).
- `itila_feed_online` has the level reference but is not used by SparkGap.
