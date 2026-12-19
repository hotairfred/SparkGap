# A node's stats page

`tools/node_stats.py` makes one HTML page of how your node's spots fared on RBN over the last days: how many went
out, how many other skimmers confirmed, the ones that look like busts or callers (with the evidence), the calls you
heard alone, your rank worldwide and on your continent, and your spots by band and hour.

It reads **RBN's public daily archives** (`https://data.reversebeacon.net/rbn_history/YYYYMMDD.zip`, cached on the
machine) and, if you give it, **your node's own log**: then every flagged or unique spot has its decoded text one
click away, so you can see what your decoders actually read there. Nothing is sent anywhere; the page has its data
and charts inline, with no script and no file from outside, so it opens from disk and fits SparkGap Web's content
policy.

```text
python3 tools/node_stats.py --config sk_node.json \
    --log ~/logs/sparkgap.log-20261217.gz --log-prev ~/logs/sparkgap.log-20261216.gz
```

By default the page goes to `stats/index.html` in the run folder (beside the code, so an update never touches it),
and **SparkGap Web serves it at `/stats/`**: the **Stats** link in the console's header opens it. `--out` writes it
elsewhere (then open it from disk).

- `--config` reads your spotter ID (`callsign` plus `skimmer_suffix`) from your SparkGap config; or `--spotter WF8Z-1`.
- `--days` (default 7): UTC days, yesterday back. RBN publishes a day shortly after 00:00 UTC.
- `--log`: your SparkGap log holding the last day's decoded text (`ITILA raw` and `DCW4 raw` lines), its times UTC,
  plain or gzipped. `--log-prev`: the log before it, for the first minutes of the day when your log rotates after
  midnight (WF8Z-1 rotates at 00:05Z). A spot whose log has nothing at or before its minute shows no text rather
  than the wrong text.
- `--cache`: where the archives go (default `~/.cache/sparkgap/rbn_archive`, which keeps only the days in use; a
  folder you give is never pruned). `--offline` uses the cache only. `--json` also writes the data.

Run it once a day after 00:30 UTC, e.g. from cron: `40 0 * * * cd ~/sparkgap/code && python3 tools/node_stats.py ...`

## What the page judges, and how

The same checks as RBN's Node Validation tool, from the archive alone:

- **confirmed:** another skimmer spotted the same base call (`W1AW/1` confirms `W1AW`) within 1 kHz and 10 minutes;
- **bust?** not confirmed, and a call one or two characters off was spotted there, by three or more skimmers there or
  that day (as Node Validation: "3 or more spotted the real call, there or that day");
- **caller?** not confirmed, and a different call within 0.15 kHz was heard by three or more skimmers **within 1000 km**
  (RBN's node feed gives their grids). In a contest that can also be a real runner with a neighbour on his frequency;
- **unique:** neither: a weak or rare station only you heard, or a misread nobody shared.

They are **leads, not verdicts**: the decoded text under each one is there so you can judge.

## RBN's node feed

The page reads RBN's node feed (`https://www.reversebeacon.net/nodes/detail_json.php`, cached for a day) for each
node's grid and software: the caller check's 1000 km, a **rank among the skimmers within 1000 km**, and **who
confirmed** the node's spots by software family (CW Skimmer, UberSDR, SparkGap, other). A spot confirmed only by its
own family rests on the weakest kind of confirmation. `--no-feed` leaves the feed out.

## What the filters stopped

With `--log`, the page reads the node's own log lines for every call a filter held or dropped (CONTRIBUTING.md: every
filter names the call it stops): the chorus's holds, the wide judge's, the blacklist, gate 13, gate S, spots dropped
at the end of a pass, the telnet server with no client, and the Gated Rule's most-held calls from its 10-minute
summaries. Each stopped call is checked against the archive: how many other skimmers spotted it there (1 kHz, 10
minutes) and that day, and whether the node **spotted it anyway** that day. Most holds cost nothing: the call goes out
later through the other decoder or a later read. The ones never spotted that 3 or more other skimmers heard are where
a filter costs real spots, and they are listed worst first. A filter that only ever stops real stations shows up
there the first day it does.

Beacon spots are counted apart and not judged. The rank is by all CW and RTTY spots, as W3RGA's Top Spotters ranks.
