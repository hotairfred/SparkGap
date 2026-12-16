# Filter register

Every rule, gate and filter that can stop, hold or rewrite a spot, where it acts, what it was built for, and when
to measure it again. See [CONTRIBUTING.md](../CONTRIBUTING.md) ("Every filter is logged") and
[SPOT_RULES.md](SPOT_RULES.md) for how the Gated Rule's gates work.

**Why this exists.** `blacklist.txt` was made in April 2026 from the calls the first decoder (itila) made up from
noise. It was right for that decoder. Nobody re-measured it when itila2, the Gated Rule and DeepCW came, and it went
on dropping 40 real contest stations (M6T, M0X, B0A …), silently, in two programs, for eight months. A filter is a
claim about a decoder's errors; when the decoder changes, the claim has to be checked again.

## Rules for this register

- **A new filter gets a row** in the same PR: what it stops, where, the default, the evidence it was measured on,
  the decoder it was tuned for, and whether it logs the call it stops.
- **A decoder or rule change re-measures the rows marked for it** in "Re-check after": what the filter still stops,
  before the filter, on an ordinary day and on contest recordings, checked against RBN. Retire, retune or keep;
  update the row with the date and the numbers.
- **A filter read by more than one program** lists each of them, and they read the same setting.

Eras: **itila** = the original decoder (to Oct 2026); **itila2** (Oct 2026 on); **Gated** = the Gated Rule
(`spot_rule2.py`, Nov 2026); **chorus** = itila2 + DeepCW (Dec 2026).

## CW: before the rule

| Filter | Key (default) | Stops | Added (era) | Logs the call? | Re-check after |
|---|---|---|---|---|---|
| Timing-cost gate | `gate_timing_cost`, `timing_cost_max` (30; 100 with the Gated Rule) | a whole itila2 window whose decode cost is over the limit (not DeepCW's) | 2026-05 (itila) | the raw text is the line before (kHz, cost) | itila2 decoder change (re-measured 2026-12-16) |
| Speed cap | `max_spot_wpm` (0 = off) | a whole window over N WPM | 2026-04 (itila) | DEBUG, no call | if turned on |
| CW segment minus FT8 zones | none (band plan) | nothing is decoded there | 2026-05 (itila) | n/a | **due**: added against the old decoder's phantom bins |

## CW: the Gated Rule (`spot_rule2.py`; itila2's and DeepCW's windows each through their own copy)

Holds are DEBUG lines and in the rule's trace; every 10 minutes an INFO line counts them per gate and names the calls
held most. Gate 13 logs each hold at INFO.

| Gate | Key (default) | Stops | Added (era) | Re-check after |
|---|---|---|---|---|
| S cleaner copy | none | the higher-cost copy of a window (a held call is judged again on the cleaner one, logged) | 2026-11 (Gated) | |
| 1 Shape | none | words not shaped like a call | 2026-11 (Gated) | |
| 2 Bad calls | `spot_rule_bad_calls` (off) | calls in BadCalls.txt (a node's own list) | 2026-11 (Gated) | |
| 2 MASTER.SCP | `spot_rule_scp` (off) | calls in neither MASTER.SCP nor the known-call list | 2026-11 (Gated) | if turned on |
| 3 Reads | `spot_validation` (normal), `spot_validation_calls` | calls read fewer than 2/3/5 times by pattern, +1 if not a known call | 2026-10/11 (itila2) | **decoder change**; contest calls off the known list (see `spot_rule_scp_known`) |
| 4 Best reading | `spot_rule_fuzzy_rival`, `_busted_copy`, `_clip_windows`, `_clip_known`, `_clip_busts`, `_morse_near` (on) | a call out-read or tied by a rival, busts and clips of a better-read call | 2026-11/12 (itila2, Gated) | **decoder change**: tuned on itila2's errors, also run on DeepCW's |
| 5/6 Keyword | `spot_rule_qualifiers` | buffers with no CQ/TEST/qualifier | 2026-11 (Gated) | |
| 7 Tied | `spot_rule_word_snr_db` (6), `spot_rule_qso_signoffs` (2) | a call not with its keyword (callers, QSO partners) | 2026-11/12 (Gated) | |
| 8 Own keyword | none | the second call in `K1ABC TEST DL1XYZ` | 2026-11 (Gated) | |
| 9 Strongest | `spot_rule_strongest_db` (6) | a copy not beating another copy on the band by 6 dB (also a multi-op's second transmitter) | 2026-10 (itila2) | **due**: multi-op stations |
| 10 Re-spot | none (615 s, 1 kHz); `spot_rule_memory` | the same call again within 10 min | 2026-10 (itila2) | |
| 11 Notched | `spot_rule_notched_freqs` (off) | spots in listed ranges | 2026-11 (Gated) | if turned on |
| 12 Beacon | `spot_rule_beacons` (on with the Gated Rule) | a /B far from its homes; rewrites a word one letter off an NCDXF call on its frequency (DEBUG) | 2026-11/12 (Gated) | |
| 13 Frequency owner | `spot_rule_freq_owner` (on) | a call where another call signs far more often | 2026-12 (Gated) | |
| Blacklist | `blacklist` (`blacklist.txt`, shipped empty) | listed calls (INFO) | 2026-03/04 (itila); **emptied 2026-12-16** | if anything is listed |
| No read at that kHz | none | a passed spot the pass has no read for (INFO; 0 in 8,896 chorus decisions over 7 h) | log 2026-12 | tripwire |

## CW: the chorus (`_chorus_combine`, with `cw_decoder: chorus`)

All INFO with the call (`CHORUS …`).

| Filter | Key (default) | Stops | Added (era) |
|---|---|---|---|
| DeepCW rival | `cw_decoder: chorus` | an itila2-only spot where DeepCW read a call one Morse error off nearby | 2026-12 (chorus) |
| Second voice | `deepcw_callev` (off) | a DeepCW-only call with no itila2 read or extractor confirmation within 900 s | 2026-12 (chorus) |
| itila2 overrules | `deepcw_callev` | a DeepCW+extractor call where itila2 read a known near-call 3+ times | 2026-12 (chorus) |
| Duplicate | none (0.5 kHz, 600 s) | a second spot of the same call | 2026-12 (chorus) |

## RTTY (`rtty_spot_rule: repeat`, `spot_rule.py`)

**None of these holds names the call yet** (follow-up to CONTRIBUTING's rule). The blacklist is applied only by the
uploader here.

| Filter | Key (default) | Stops | Added (era) | Re-check after |
|---|---|---|---|---|
| Digital-dial skip, candidate cap | none; `rtty_max_candidates` (100) | candidates just above FT8/FT4 dials; all but the top 100 a minute | 2026-10 (itila2) | **due** |
| Copies by pattern, CQ tie, exchange | none | calls not CQ-tied, callers, too few copies | 2026-10 (itila2) | RTTY decoder change |
| One-edit vote | none | a call tied with or out-copied by a one-edit rival | 2026-10 | RTTY decoder change |
| Frequency owner | none | a non-owner on an owned frequency | 2026-10 | |
| `rtty_spot_owner_garble`, `_cq_tail`, `_cq_repeats` | (off) | mostly loosen | 2026-11/12 | |
| Fragments | `rtty_spot_rule_fragments` (off) | a piece of a longer call | 2026-10 | if turned on |
| Re-spot | none (615 s, 1 kHz) | repeats | 2026-10 | |

## FT8/FT4

| Filter | Stops | Added | Logs the call? |
|---|---|---|---|
| No call to spot | messages with no call; a grid square is never a call | grid fix 2026-12-16 | INFO, the message |
| Duplicate | the same band, mode and message twice in a minute | 2026-04 | no |

## Uploader (`rbn2_feeder.py`) and telnet server

| Filter | Key (default) | Stops | Added | Logs the call? |
|---|---|---|---|---|
| Uploadable | none | anything but CW/RTTY CQ spots (FT8 and DE lines never go to RBN) | 2026-10 | no |
| Blacklist | `blacklist` (the same file sparkgap.py reads), `--blacklist` | listed calls | 2026-04 | INFO |
| Re-spot | `respot_interval` (120 s), 1 kHz | the same call from any receiver within 120 s | 2026-11 | INFO |
| Beacon off | RBN's id.php rules | beacons RBN turns off | 2026-11 | INFO |
| Not signed in | none | the batch | 2026-12 | WARNING |
| Telnet, no client | none | every spot while nothing is connected | 2026-12 | CW/RTTY INFO; FT8/FT4 counted |

## Not read on the CW path any more

Since the Repeat Rule left the CW path (2026-12-15), these settings do nothing there, whatever a config says:

- The legacy `SpotTracker.process()` gates, which run only with `spot_rule: off`: `gate_cq_runner`,
  `gate_bypass_consensus`, `gate_scp_bucket_substitute`, `gate_freq_consensus`, `gate_patt3ch_filter`,
  `gate_telemetry`, `gate_harmonic_filter`, `gate_recent_band_floor`, `gate_short_scp_bucket`,
  `gate_short_scp_exact`, `gate_dit_heavy_bypass`, `gate_rare_dxcc_bypass`, the 40 WPM cap and `FALSE_POSITIVES`
  (all 2026-03 to 06, itila).
- The Repeat Rule's CW keys, named in a start-up warning: `spot_rule_gates`, `spot_rule_contest_words`,
  `spot_rule_cq_repeats`, `spot_rule_fragments`, `spot_rule_lock_idle_s`, `spot_rule_la1d`, `spot_rule_gluek`,
  `spot_rule_norival`, `spot_rule_owner_cell`, `spot_rule_owned_two_windows`, `spot_rule_clean_cq`,
  `spot_rule_lead_dits`.
- Read by nothing, with no warning: `spot_rule_cq_groups`, `spot_rule_cq_qualifiers`, `spot_rule_lockon`.

## Re-measured

| Date | Filter | Result |
|---|---|---|
| 2026-12-16 | Blacklist (102 calls) | an ordinary day: the rules produce none of its calls; 13 recorded contest hours (full chorus): emptied, +21 real calls, no added unconfirmed spot. Emptied. |
| 2026-12-16 | Timing-cost gate (limit 100) | 7 recorded contest hours (CQ WW, SS, CWT; full chorus): it dropped 72,447 of 554,743 itila2 windows (13%, most cost 999: no timing fit). Their text held only 2 calls after CQ/TEST/DE that were read 3+ times and never spotted (GL3Z, M1E). Kept: it stops noise, not stations. |
