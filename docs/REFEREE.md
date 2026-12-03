# Referee: runner, caller or bust?

`tools/eval/referee.py` judges CW spots by what was sent on the frequency, not by whether other skimmers
spotted the same call. It answers two questions for any RBN node, SparkGap or not, over the hours and bands a
SparkGap run log covers:

- **How many real runners did it spot?** A real runner: 10 or more skimmers spotted the call within 0.5 kHz,
  over 5 minutes or more. This part is RBN alone.
- **What were its spots?** Each spot is judged runner, caller (a station answering a runner, spotted as CQ) or
  bust (a garbled copy of the call running there), from SparkGap's decoded text and the RBN archive.

It is a comparison tool, not a ranking. Every node gets some things right that another misses: the table
shows runners a node spotted that others did not, and the junk each one sent. SparkGap's own spots are judged
the same way as everyone else's.

## Why not RBN confirmation?

"Confirmed" means another skimmer spotted the same call nearby. An error most skimmers share passes as
confirmed. In CQWW 2026 (11-29 00:36Z, 7001.9) 23 skimmers spotted AE2DX as CQ. Our copy has him at 30 dB sending
`DE AE2DX 5NN 5` to a weak station whose `TU ... TEST` the tie came from, and RBN has him on 7001.9, 7004.3,
7005.4 and 7010.7 within 15 minutes: searching and pouncing. A node that does not spot him there "loses a
confirmed spot". The referee calls it a caller.

## The evidence

**Text** (SparkGap's `ITILA raw` lines within 0.1 kHz of the spot):

| What | Window | Counts as |
|---|---|---|
| Tied to CQ/TEST (as the Gated Rule ties), `5NN 14 TU CALL`, `TU CALL TEST`, `CALL TEST` | 4 min either side | runner sign |
| `CALL 5NN 14` (sent a report), `DE CALL 5NN` (sends one) | 4 min either side | caller sign |
| Another call read far more often in the call's own 0.1 kHz slot | 4 min either side | bust (a copy of it) or caller |
| Another call signing in the slot at that minute | 75 s either side | caller |
| Read in 4 or more separate 2-minute blocks over 10 minutes or more | 30 min either side | runner, even copied weakly |

A call's garbled copies (one character off, two for calls of 5 or more) count as the call: VP2VBB's CQs read
`VP2VXK` are his. Words are split as the rule splits them (`TESTK8GL` is `TEST K8GL`). A call SparkGap never
read there gets no text verdict.

**RBN** (the day's archive, other skimmers' spots of the call, 15 minutes either side): a runner is spotted by
3 or more skimmers within 0.5 kHz over 5 minutes or more, with most of his spots there. A caller is spotted on 3
or more frequencies (2 skimmers or more each) and stays under 4 minutes on every one.

**Verdict:** both agree gives that verdict. One without an opinion gives `lean <verdict>`. They disagree:
`CHECK`. Neither: `unknown`. The tables count `lean` with the firm verdicts.

## Running it

```
# the nodes' spots in the hours/bands the logs cover (one log per band), with real-runner recall
tools/eval/referee.py compare --day 20261129 --log 20m.log --log 40m.log --node WF8Z-1 --node K3LR
# a run's own spots (its log's SPOT lines), e.g. a replay before it goes live
tools/eval/referee.py compare --day 20261129 --log run.log --own replay --node WF8Z-1
# one spot, with the text it was judged on
tools/eval/referee.py explain --day 20261129 --log 40m.log AE2DX 00:39:58 7001.9
```

The RBN archive is fetched for `--day` unless `--rbn` gives the zip. `--node K3LR` takes every K3LR node;
`--node K3LR-2` one. Logs are SparkGap's: a live log or a file-mode run (`sparkgap.py --file`), on one UTC day. A log stamped
in local time is moved to UTC when its name carries its start in UTC (`run_20261128_033734Z.log`). The nodes
compared, and `--own-node`, are left out of the real runners and of their own spots' evidence.
The referee reads SparkGap logs only; anyone may run their own IQ through SparkGap's file mode to referee from
where they listen.

## Calibration

Checked by hand against the decoded text, and RBN where the text could not decide:

- Random samples of 20 caller/bust verdicts at a time, across nodes. In the last sample 13 of the 14 the text
  could decide were right; the one disputed was ON4CT, who did CQ once on II1X's frequency after `QRL?`.
- The 35 calls a known-call exemption would have let through on CQWW: all 29 decidable verdicts right,
  including two where the first reading by eye was wrong and RBN settled it (N3AD 94 skimmers, N3SD none;
  WC1D 9, WC1N 1).

## Limits

- It judges what SparkGap heard. A spot of a station we did not copy is `unknown`, and a receiver in Europe
  hears a different band: the `judged` column says how much of each node's output was judged.
- Two near-identical calls on one frequency are told apart by RBN first (the spelling other skimmers spotted
  there), then by the longer of a call and its cut-off copy, then by our reads. A rare call on a frequency
  where a busy call one letter away is running can be judged a bust of it.
- DX pileups: callers stay on the DX's frequency. A call that never signs QSOs while another call runs the slot
  is a caller; a split pileup's callers, far from the DX, have no runner in their slot and may come out
  `unknown`.
- One weekend of hand checks. Treat small differences between nodes (a tenth of a percent) as equal.

## Example: CQWW CW 2026

SparkGap file-mode runs of WF8Z's IQ captures (11-28 12-14Z on 20/15/10 m; 11-29 00-01Z on 160/80/40/20 m and
13-14Z on 20/15/10 m), `compare` with the logs' own spots as `SparkGap` (`--own-node WF8Z-1`; the Gated Rule
with #214, #215 and the QSO sign-off tie) beside the nodes nearby. 2,646 real runners in those hours and
bands, by skimmers other than the nodes compared.

| Node | Real runners spotted | Junk (caller + bust), 11-28 / 11-29 | Judged |
|---|---|---|---|
| SparkGap (replay) | 1,360 (51.4%) | 0.76% / 1.17% | 99% |
| WF8Z-1 (live) | 1,320 (49.9%) | 1.47% / 1.67% | 98-99% |
| K3LR | 1,306 (49.4%) | 1.05% / 0.82% | 92-97% |
| KG6NFJ | 461 (17.4%) | 0.75% / 1.02% | 97-99% |
| WT9U | 522 (19.7%) | 1.28% / 1.35% | 96-98% |
| W3OA | 196 (7.4%) | 1.43% / 0.66% | 95-98% |
| N2CR | 614 (23.2%) | 0.95% / 1.86% | 94-96% |
| K9LC | 686 (25.9%) | 1.51% / 2.38% | 94-97% |
| W8WTS | 845 (31.9%) | 1.81% / 1.26% | 92-97% |
| W8WWV | 964 (36.4%) | 2.40% / 1.41% | 93-97% |
| KM3T (all nodes) | 1,798 (68.0%) | 2.42% / 1.80% | 87-92% |
| K1HTV (all nodes) | 1,658 (62.7%) | 2.55% / 2.50% | 88-90% |

Each node gets things right that another misses. SparkGap and K3LR are about level on junk (about 1% each over
the two days), and SparkGap's junk has more busts and K3LR's more callers. K3LR spotted more real runners than
SparkGap on 11-29 (52.9% to 50.7%). The multi-node stations spot the most runners of all. SparkGap's live node
sent about half again the junk of the replay with this week's rule changes. Most junk from every node is callers
spotted as CQ.

From a different receiver the same weekend looks different: WX7V-1's log (11-28 03:37-12:20Z, 80 to 10 m)
judged K3LR 0.57% callers and WF8Z-1 1.49%. Run it from where you listen.
