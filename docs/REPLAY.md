# Replaying and scoring

How we measure SparkGap, so anyone can check a number we publish or measure their own change, node or
decoder the same way. Every A/B in our PRs is made with these steps.

## 1. Record

Record IQ with the node (`record_iq_dir`, or `iq_recorder.py`) or take any 2-channel WAV of I and Q.
Our recordings are 192 kHz, 24-bit, an hour a file, the start time in UTC in the name
(`20261128_120000Z_21090kHz_192000_24bit.wav`).

## 2. Decode in file mode

```
python3 sparkgap.py --config my.json --file 20261128_120000Z_21090kHz_192000_24bit.wav --center-khz 21090 > run.log
```

The log holds every decoded window as an `ITILA raw` line: time, frequency, the decoder's cost and levels,
and the text. Log times are audio time from the start in the file name, written in the machine's local time
zone. `itila_file_c_decode: true` decodes through the C loop a live multi-band node runs instead of the
Python one (#237); use it when the replay has to predict such a node.

## 3. Replay the text through the spot rule

```
python3 tools/eval/rule_replay.py run.log --config my.json --day 20261128 --offset-hours 5 > spots.log
```

The rule is built from the config as a node builds it. `--set '{"spot_rule_morse_near": true}'` tries an
option without editing the config; `--trace gates.tsv` writes every gate's decision on every call, which is
how we find why a call was held. One decode can be replayed through any number of rule settings in seconds,
so tune the rule here, not by decoding again.

Text from another decoder works the same once it is in `ITILA raw` form.
[ionospotter_to_raw.py](../tools/eval/ionospotter_to_raw.py) converts IonoSpotter's decode log; that is how
we put DeepCW's text through our rule.

## 4. Score against the RBN

```
python3 tools/eval/rbn_confirm.py spots.log --start 2026-11-28T12:00 --end 2026-11-28T13:00
```

What the numbers mean:

- **Confirmed:** another RBN skimmer spotted the same call within 1 kHz and 10 minutes. A confirmed call is a
  real station on that frequency.
- **Unconfirmed:** nobody else spotted it there. Most are callers taken for runners or busts; some are real
  stations only we heard (local beacons, weak stations, the edge of our band coverage). For which is which,
  the [referee](REFEREE.md) judges each spot from the decoded text and the archive, and by ear on recordings.
- **Recall** in `rbn_confirm.py --near GRID`: of the calls nearby RBN skimmers spotted on our bands in the
  window, how many we spotted.

RBN confirmation is not ground truth: most RBN nodes run one decoder with one call list, and a mistake they
share confirms itself. Use it to compare two runs on the same audio, where the shared errors cancel, rather
than as an absolute accuracy figure.

## Fair A/B

- Both arms from the same commit, only the change under test between them.
- The same audio, and the RBN archive of the same UTC day (the known-call list is built from the days before
  `--day`).
- Look at the calls each arm found that the other did not, not only the totals: a change that trades ten
  real stations for ten others is not a gain.
- Contests and ordinary days separately; a rule that helps in a pileup can cost on a quiet band.
