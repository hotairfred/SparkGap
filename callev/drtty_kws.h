/* drtty_kws.h — a call scored on DeepRTTY's posteriors, and the call
 * reader built on it (the RTTY counterpart of dcw4_callread.h).
 *
 * The network reads ITA2 codes, not letters: "JA1ABC" goes out as LTRS J A
 * FIGS 1 LTRS A B C (the 1 is the code of Q), and a lost FIGS prints
 * "JAQABC" — RTTY's own bust. A call is therefore scored in code space: its
 * code sequence with a FIGS before each run of figures (digits, /) and a
 * LTRS before each run of letters after one; the leading LTRS optional (an
 * over's text is in letters after a space, unshift-on-space); and, at a
 * cost, the sequence with a shift lost. The score is the log-sum of the
 * variants' free-ends CTC (keyword spotting: the call anywhere in the rows,
 * a filler taking the frames around it), so it is comparable across calls
 * on the same rows.
 *
 * Copyright (C) 2026 Dan Pech OK1HRA.
 * Part of IonoSpotter. GPL-3.0-or-later.
 */
#pragma once

#include <glib.h>

G_BEGIN_DECLS

#define SKIM_DRTTY_KWS_MAXCODES 40

/* The ITA2 codes of text sent as an RTTY program sends a call (A–Z, 0–9,
 * '/', '?', '-' …): a shift where letters and figures change, the first
 * shift only when the text starts with a figure (lead_ltrs adds a LTRS in
 * front otherwise). Returns the count, 0 for a character ITA2 lacks. */
guint skim_drtty_ita2_codes(const char *text, gboolean lead_ltrs, guint8 *codes, guint max);

/* free-ends CTC of a code label over rows[0..n) (log-probs [33], blank
 * 32), the frames around it a filler that costs each frame its best class
 * and `pen` nats more where that is a code (a character left unexplained);
 * -INFINITY when it cannot fit. */
double skim_drtty_kws_codes(const float *rows, guint n, const guint8 *lab, guint L, double pen);

/* A call's score: the log-sum over its sendings — with and without a
 * leading LTRS, and each shift lost (lost_pen nats less). */
double skim_drtty_kws_score(const float *rows, guint n, const char *call, double pen,
                            double lost_pen);

typedef struct {
  double sep;                  /* nats a call must win by (2.0)          */
  double pen;                  /* the filler's per-code cost (0.5)       */
  double lost_pen;             /* a lost shift's cost (3.0)              */
} SkimDrttyCallreadConfig;

void skim_drtty_callread_config_default(SkimDrttyCallreadConfig *cfg);

typedef struct {
  char   call[16];             /* the dictionary call that won           */
  double margin;               /* its lead over the next candidate, nats */
  double raw_score, call_score;
  guint  candidates;
} SkimDrttyCallreadResult;

/* raw: the word as read (upper case). The candidates: MASTER.SCP's calls
 * within two edits of it and of its other-shift readings (JAQABC →
 * JA1ABC: the 1 sent, its FIGS lost).
 * TRUE when a dictionary call other than the raw reading beats it and
 * every other candidate by sep nats; a reading MASTER.SCP knows is never
 * replaced. */
gboolean skim_drtty_callread(const SkimDrttyCallreadConfig *cfg, const float *rows, guint n,
                             const char *raw, SkimDrttyCallreadResult *res);

/* raw's other-shift readings (at most max, each < 16 chars); returns how
 * many: each subset of its characters whose code is a letter and a digit
 * or / (Q↔1 W↔2 E↔3 R↔4 T↔5 Y↔6 U↔7 I↔8 O↔9 P↔0, X↔/) read the other way. */
guint skim_drtty_other_shift(const char *raw, char (*out)[16], guint max);

G_END_DECLS
