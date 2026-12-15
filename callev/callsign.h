/* callsign.h — callsign extraction + validation (RBN-grade).
 *
 * Pulls candidate callsigns out of decoded text and scores their plausibility:
 * a structural parser with the ITU allocation tables (letter+digit country
 * prefixes are where decode garbage like "T1BR" dies), CW context markers
 * (DE / CQ), repetition counting and an optional known-call dictionary
 * (MASTER.SCP format: one call per line). The RBN feed must never emit
 * unvalidated calls, so this gates spotting (M4 gates M6).
 *
 * Part of skimmer-for-linux. GPL-3.0-or-later.
 */
#ifndef SKIMMER_CALLSIGN_H
#define SKIMMER_CALLSIGN_H

#include <glib.h>

G_BEGIN_DECLS

/* Score a candidate must reach before it may be spotted: structural validity
 * alone (0.55) is NOT enough — it takes a DE marker, repetition, CQ context
 * or a dictionary hit on top. */
#define SKIM_CALLSIGN_SPOT_THRESHOLD 0.70

/* TRUE if s is a structurally valid amateur callsign with an allocated
 * prefix. Portable designators are understood (OK1BR/P, F/OK1BR, OK1BR/4). */
gboolean skim_callsign_is_valid(const char *s);

/* Optional known-call dictionary (MASTER.SCP style: one call per line, '#'
 * comments, "!!" directives and lines that cannot be a call are skipped).
 * Replaces any previously loaded dictionary, and may do so from any thread
 * at any time: lookups on other threads see the old table or the new one,
 * never a half-built one. A file that cannot be read leaves the loaded
 * dictionary as it was. */
gboolean skim_callsign_dict_load(const char *path, GError **error);
guint    skim_callsign_dict_size(void);

/* The good calls ([filter] good, the uploaded good-calls file — 2026-12-02,
 * Dan): calls expected right, added to every load of the dictionary from
 * now on; the file loaded last is loaded again with them (no file yet: they
 * are the dictionary). NULL-terminated; what cannot be a call is skipped.
 * Returns how many were taken. Any thread. */
guint    skim_callsign_dict_set_extra(const char *const *calls);

/* The loaded file's "# Release 2026.09.18" comment as "2026.09.18", or NULL
 * when it carried none / nothing is loaded. Caller frees. */
char    *skim_callsign_dict_release(void);

/* What a load of these bytes WOULD take, without touching the loaded
 * dictionary — the updater's sanity check on a download. Safe on arbitrary
 * bytes (no terminator needed, NULs and endless lines are junk). */
typedef struct {
  guint calls;                 /* lines carrying a call                      */
  guint valid;                 /* of those, skim_callsign_is_valid()         */
  guint junk;                  /* neither call, blank, '#' nor "!!" line     */
  char  release[32];           /* "2026.09.18", "" when the file names none  */
} SkimCallsignDictInfo;
void skim_callsign_dict_inspect(const char *data, gsize len,
                                SkimCallsignDictInfo *info);

/* TRUE when the loaded dictionary knows this exact call (case-insensitive).
 * The scorer uses it for its +0.15 boost; the app highlights dictionary
 * hits in the monitor pane. */
gboolean skim_callsign_dict_has(const char *call);

/* The dictionary's calls within two edits (Levenshtein) of `word` — the
 * candidates a decoder re-reads a misread call against (decode_cw_v2.c,
 * SKIM_V2_RESCORE). Found through a one-deletion index plus the shapes a
 * misread takes most (a call one or two characters shorter or longer, the
 * lost characters at either end), each one checked: not every call within
 * two edits is found, every call returned is within two. `word` itself is
 * among them when the dictionary knows it. Upper case in, at most `max`
 * out; returns how many. */
#define SKIM_CALLSIGN_NEAR_LEN 16
guint skim_callsign_dict_near(const char *word,
                              char (*out)[SKIM_CALLSIGN_NEAR_LEN], guint max);

/* A decoder may correct the word it just finished for the extractor alone:
 * "<raw chars> FIX_OPEN <call> FIX_CLOSE <space>" in the decode text. The
 * extractor drops the raw token and takes the call; everything that SHOWS
 * text (pane, decode log) drops the bracketed part and shows what was
 * heard — skim_callsign_strip_fix(). */
#define SKIM_CALLSIGN_FIX_OPEN  '\x01'
#define SKIM_CALLSIGN_FIX_CLOSE '\x02'
/* In place: the text without its corrections. TRUE when there were some. */
gboolean skim_callsign_strip_fix(char *text);

/* Stateful per-channel extractor: feed decoded text incrementally (token
 * fragments survive across calls), poll best() for the leading candidate. */
typedef struct _SkimCallsignExtractor SkimCallsignExtractor;

SkimCallsignExtractor *skim_callsign_extractor_new(void);
void   skim_callsign_extractor_free(SkimCallsignExtractor *x);
void   skim_callsign_extractor_reset(SkimCallsignExtractor *x);
void   skim_callsign_extractor_feed(SkimCallsignExtractor *x, const char *text);

/* Best current candidate: fills out (out_size cap) and returns its score,
 * or 0.0 when no candidate reaches SKIM_CALLSIGN_SPOT_THRESHOLD. */
double skim_callsign_extractor_best(SkimCallsignExtractor *x,
                                    char *out, gsize out_size);

/* As best(), and reports whether the candidate was heard CALLING — in the
 * context of a CQ/TEST/QRZ marker (leading or trailing). The CQ-only spot
 * policy keys off this: S&P answers do not own the frequency. */
double skim_callsign_extractor_best_ex(SkimCallsignExtractor *x,
                                       char *out, gsize out_size,
                                       gboolean *cq_context);

/* How many copies of `call` this extractor has counted — the number of
 * times it was keyed and read, not how often it was reported. 0 when the
 * call is no candidate (never seen, or evicted). The RBN feed policy wants
 * two: one decode with DE and CQ around it scores 0.90 on its own, and a
 * garble keyed once reads exactly like that (skimmer-compare vs RBN,
 * 2026-10-01: 36 % of the feed's calls were never confirmed). */
guint  skim_callsign_extractor_hearings(const SkimCallsignExtractor *x,
                                        const char *call);

/* TRUE when the call's calling context was withdrawn: it was flagged in a
 * CQ window, but a report followed it ("UR3VZ 5NN" — the runner addressing
 * a caller) and that window crossed an over break. best_ex()/top() then
 * report it not calling; this tells the station table to drop a flag an
 * earlier report of the same call set. */
gboolean skim_callsign_extractor_addressed(const SkimCallsignExtractor *x,
                                           const char *call);

/* The candidate best() would pick were there no spot threshold, with the
 * parts of its score — what the feed-gate learning log records (gatelog,
 * pipeline.h), so a learned gate can see the calls the hand gate drops
 * below 0.70 too. FALSE when the extractor holds no live candidate. */
typedef struct {
  char     call[16];
  double   score;          /* the plausibility best() would report, unclamped
                            * by the threshold (0 when stale)               */
  guint    count;          /* copies read (= hearings)                      */
  guint    parts;          /* fewest tokens it was glued from               */
  guint    idle_tokens;    /* tokens decoded since it was last read         */
  gboolean de_marked;
  gboolean cq_context;
  gboolean dict;           /* MASTER.SCP knows it                           */
  gint64   last_us;        /* caller's clock at its last copy (set_now)     */
} SkimCallsignCand;
gboolean skim_callsign_extractor_top(const SkimCallsignExtractor *x,
                                     SkimCallsignCand *out);

/* The caller's clock, for the time of each hearing: set it before feed().
 * Candidates age by TOKENS (traffic on the channel), not by time — a call
 * stays the best candidate through an hour of silence, and the first noise
 * after it reports the call again. last_heard() tells such a stale report
 * from a fresh one: the time of the last copy actually read, -1 when the
 * call is no candidate (0 while no clock was ever set). */
void   skim_callsign_extractor_set_now(SkimCallsignExtractor *x, gint64 now_us);
gint64 skim_callsign_extractor_last_heard(const SkimCallsignExtractor *x,
                                          const char *call);

/* One-shot convenience over a complete text buffer (same scoring). */
double skim_callsign_extract(const char *text, char *out, gsize out_size);

G_END_DECLS

#endif /* SKIMMER_CALLSIGN_H */
