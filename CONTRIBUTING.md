# Contributing to SparkGap

SparkGap is open source so that it outlives any one of us. Changes are welcome; a few rules keep it measurable and
honest. See also [PLAN.md](PLAN.md) (anti-patterns, measurement protocol) and [docs/SPOT_RULES.md](docs/SPOT_RULES.md).

## Every filter is logged

**No rule, gate or filter may drop, hold back or rewrite a spot without saying so in the log, by call.**

- A spot the rule has approved and something later drops (a blacklist, a duplicate check, the chorus, the uploader,
  the telnet server) logs one INFO line naming the call, the kHz and which filter dropped it. A counter alone is not
  enough: a count tells you something was lost, not what.
- The Gated Rule's own holds (thousands an hour of noise fragments on a contest band) are DEBUG lines and in the
  rule's trace (the console's "why wasn't it spotted?"), and every 10 minutes an INFO summary counts them per gate
  and names the calls held most (`spot rule holds (itila2, last 10 min): …`). A real station held hundreds of times
  shows up there.
- Every filter has a row in [docs/FILTERS.md](docs/FILTERS.md), the filter register: what it stops, what it was
  built for, and when to measure it again. A new filter adds its row in the same PR.
- A filter that lives in more than one process (sparkgap.py and rbn2_feeder.py both read the blacklist) reads the
  same setting in each, so a change to it can't take effect in one and not the other.

Why: `blacklist.txt`, a list of calls the first decoder made up from noise in April 2026, silently dropped 40 real
contest stations (M6T, M0X, B0A, E2A …) for eight months, and the uploader kept a second copy that went on
blocking them after the setting was changed. Nobody could see it in a log. Filters made for an old decoder's
failure outlive it; a log line is how we notice.

## Pull requests

- Say **why** (the problem, with an example from a log or recording), **how it was measured** (recordings, hours,
  the arms compared, real/unconfirmed counts) and **its limits** (what it doesn't fix, what it might cost).
- "Real" usually means another RBN skimmer spotted the call within 1 kHz and 10 minutes. That also measures how
  many skimmers are near the station and whether they run the same software, so say which kind of confirmation a
  result rests on, and look at what the unconfirmed spots are (busts, callers, or real stations others missed).
- A new behaviour that changes spots comes as an option, off by default, until it has been measured better than
  without it on recordings it wasn't tuned on.
- Run the tests (`python3 -m pytest -q tests/`) and CI's lint (`ruff check --select F821,F811,F822,F823 .`) before
  pushing.
