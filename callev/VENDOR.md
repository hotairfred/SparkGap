# callev/: IonoSpotter's evidence extractor, vendored

These files are copies, not edited here. To update, copy them again from the source commit, record it below, and
re-run the check on the recordings (docs/DEEPCW.md, "The extractor check").

| Files | From | Licence |
|---|---|---|
| `callev.c`, `callev.h` | IonoSpotter `src/engine/`, github.com/ok1hra/ionospotter commit 39172b5 (2026-12-11, extractor v2): the evidence extractor, Dan Pech OK1HRA. Extractor v2's credits (its docs/EXTRACTOR-V2.md): the idea Rudy N2WQ, the synthetic-truth method Vojtěch Bubník OK1IAK, the direction and the air Dan OK1HRA | GPL-3.0-or-later |
| `callsign.c`, `callsign.h` | the same commit: the call grammar and MASTER.SCP dictionary | GPL-3.0-or-later |
| `dcw4_callread.c`, `dcw4_callread.h` | the same commit: free-ends CTC scoring of a call against DeepCW's rows | GPL-3.0-or-later |
| `drtty_kws.h` | the same commit: the DeepRTTY call scorer's header (its two functions are stubbed, below) | GPL-3.0-or-later |

SparkGap's own (GPL-3.0-or-later):

- `sg_callev.c`: the extractor for Python (ctypes): MASTER.SCP, one extractor a band, word records in, spots out.
- `sg_drtty_stub.c`: callev.c's two DeepRTTY calls, never reached on CW (SparkGap uses `skim_callev_new` only).

The word records the extractor reads are written by `dcw4/sg_dcw4.c` (`record()`), after IonoSpotter's
`decode_cw_v4.c` `wtap_word` (the SKIM_DCW4_WTAP line): its posterior, frames, each character's level and offset,
the word's level, floor, offset and dit, and the network's rows. Differences: no call reader (`"fix"` is empty),
and `"wsnr"` is the word's own SNR in 500 Hz (SparkGap's), not the window's.

Built by `make callev` (needs glib's development files): `libsg_callev.so`. IonoSpotter builds these with
`-ffp-contract=off`; so does the Makefile.

Dan's note to us (2026-12-11): "there is no need to ask for my permission—please feel free to use everything as you
see fit, in accordance with the license".
