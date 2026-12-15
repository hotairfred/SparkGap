/* callsign.c — callsign extraction + validation (M4).
 *
 * Validation = a structural parse against the shapes real callsigns take,
 * with the ITU allocation encoded where it discriminates:
 *   V1  single-letter series (B F G I K M N R W) + area digit(s) + suffix
 *   V2  two-letter prefix (any but Q*) + area digit(s) + suffix
 *   V3  letter+digit country prefix (per-letter table: T2..T8 yes, T1 NO —
 *       exactly the class of CW decode garbage this must kill) + optional
 *       area digit(s) + suffix; the no-area form needs a ≥2-letter suffix
 *       (C6AGU yes, "5NN" no)
 *   V4  digit-first prefix 2..9 + letter (+letter: 3DA) + area + suffix
 * Suffix: 1–4 chars ending in a letter. Portable designators are split on
 * '/' and either side may be the call (OK1BR/P, F/OK1BR).
 *
 * Extraction: tokenised stream with CW context — a token after DE gets the
 * strongest marker, tokens shortly after CQ get a weaker one, repetitions
 * accumulate, and an optional known-call dictionary (MASTER.SCP) boosts.
 * A degenerate fist can close the gaps AROUND the markers ("CQCQCQ
 * DEEA1EYL"); two strictly-shaped fallbacks recover those tokens, and both
 * fire only where the normal path fails — cleanly keyed streams never
 * enter them.
 * Scores: 0.55 structural+allocation, +0.25 DE, +0.10 CQ, +0.20 repeated
 * (+0.05 at ≥3), +0.15 dictionary — capped at 1.0. The spot threshold 0.70
 * keeps a BARE structurally-valid token off the panadapter — but one copy
 * with DE and CQ around it scores 0.90, past the RBN feed's 0.85 too. That
 * is why the feed policy (pipeline.c) also counts hearings, see
 * skim_callsign_extractor_hearings().
 *
 * Engine-thread only (no locking), like the rest of the pipeline.
 *
 * Part of skimmer-for-linux. GPL-3.0-or-later.
 */
#include "callsign.h"

#include <stdlib.h>
#include <string.h>

/* --- ITU allocation ---------------------------------------------------------
 * Single-letter series and the letter+digit country prefixes. The two-letter
 * space is allocated for every first letter except Q (reserved for Q-codes).
 * Maintainable data — extend here when a rare prefix shows up missing. */
static const char SINGLE_LETTER[] = "BFGIKMNRW";

static const char *ld_digits(char letter) {
  switch (letter) {
  case 'A': return "2456789";   /* A2 Botswana … A9 Bahrain                  */
  case 'C': return "2345689";   /* C2 Nauru … C9 Mozambique (C7 unassigned)  */
  case 'D': return "23456789";  /* D2 Angola … D7-9 Korea                    */
  case 'E': return "234567";    /* E2 Thailand … E7 Bosnia                   */
  case 'H': return "2346789";   /* H2 Cyprus … H8-9 Panama                   */
  case 'J': return "2345678";   /* J2 Djibouti … J8 St Vincent               */
  case 'L': return "23456789";  /* L2-L9 Argentina                           */
  case 'P': return "2345";      /* P2 PNG, P3 Cyprus, P4 Aruba, P5 DPRK      */
  case 'S': return "2579";      /* S2 Bangladesh, S5 Slovenia, S7, S9        */
  case 'T': return "2345678";   /* T2 Tuvalu, T4 Cuba … T8 Palau — T1 does
                                 * NOT exist                                 */
  case 'V': return "2345678";   /* V2 Antigua … V8 Brunei                    */
  case 'Y': return "23456789";  /* Y2-Y9 Germany                             */
  case 'Z': return "2368";      /* Z2 Zimbabwe, Z3 Macedonia, Z6, Z8         */
  default:  return "";
  }
}

static gboolean is_letter(char c) { return c >= 'A' && c <= 'Z'; }
static gboolean is_digit(char c)  { return c >= '0' && c <= '9'; }

/* area digit(s) [1-2] + suffix [1-4, ends in a letter], the common tail. */
static gboolean tail_ok(const char *s) {
  if (!is_digit(*s))
    return FALSE;
  s++;
  if (is_digit(*s)) { s++; }
  gsize n = strlen(s);
  if (n < 1 || n > 4 || !is_letter(s[n - 1]))
    return FALSE;
  for (gsize i = 0; i < n; i++) {
    if (!is_letter(s[i]) && !is_digit(s[i]))
      return FALSE;
  }
  return TRUE;
}

/* Structural + allocation check of a bare call (no '/' designators). */
static gboolean core_valid(const char *s) {
  gsize n = strlen(s);
  if (n < 3 || n > 8)
    return FALSE;
  for (gsize i = 0; i < n; i++) {
    if (!is_letter(s[i]) && !is_digit(s[i]))
      return FALSE;
  }
  if (s[0] == 'Q')
    return FALSE;                              /* Q-codes, never callsigns   */

  if (is_letter(s[0]) && is_letter(s[1])) {    /* V2: two-letter prefix      */
    return tail_ok(s + 2);
  }
  if (is_letter(s[0]) && is_digit(s[1])) {
    /* V1: single-letter series — F5IN, K1A, B1HQ.                          */
    if (strchr(SINGLE_LETTER, s[0]) && tail_ok(s + 1))
      return TRUE;
    /* V3: letter+digit country prefix — E73ABC, T77XX, C6AGU.              */
    if (strchr(ld_digits(s[0]), s[1])) {
      if (tail_ok(s + 2))
        return TRUE;                           /* with an area digit         */
      gsize m = strlen(s + 2);                 /* no area: ≥2 letters only   */
      if (m >= 2 && m <= 4) {
        for (gsize i = 2; i < n; i++) {
          if (!is_letter(s[i]))
            return FALSE;
        }
        return TRUE;
      }
    }
    return FALSE;
  }
  if (is_digit(s[0]) && s[0] >= '2' && is_letter(s[1])) {
    /* V4: digit-first — 9A1AA, 2E0ABC, 3DA0RS (optional second letter).    */
    if (tail_ok(s + 2))
      return TRUE;
    if (is_letter(s[2]) && tail_ok(s + 3))
      return TRUE;
    return FALSE;
  }
  return FALSE;
}

/* The short side of a '/' call — a designator (P, M, QRP, 4, MM) or a bare
 * prefix (F, DL, EA8). Letters and digits only, and three letters are only
 * ever QRP: in two weeks of RBN (240 k slashed spots) no other three-letter
 * designator came by, while L read /P+, /P+K, /PIN, /PHB off glued text
 * (live, 2026-10-12). */
static gboolean designator_ok(const char *s, gsize n) {
  gboolean letters = TRUE;
  for (gsize i = 0; i < n; i++) {
    if (!is_letter(s[i]) && !is_digit(s[i]))
      return FALSE;
    if (!is_letter(s[i])) { letters = FALSE; }
  }
  return n < 3 || !letters || strncmp(s, "QRP", 3) == 0;
}

gboolean skim_callsign_is_valid(const char *s) {
  if (!s || !s[0])
    return FALSE;
  const char *slash = strchr(s, '/');
  if (!slash)
    return core_valid(s);
  if (strchr(slash + 1, '/'))
    return FALSE;                              /* at most one designator     */
  /* Either side may be the call: OK1BR/P, OK1BR/4, F/OK1BR. The other side
   * must be short (a designator or a bare DXCC prefix). */
  gsize left = (gsize)(slash - s), right = strlen(slash + 1);
  char core[16];
  /* Both sides full calls: the licence of one country used in another
   * under its full local call — VP2V/AA7V (CQ WW 2012, 56 CW Skimmer
   * spots the 3-character designator rule threw away). */
  if (left < sizeof(core) && left >= 4 && right >= 4) {
    memcpy(core, s, left);
    core[left] = '\0';
    if (core_valid(core) && core_valid(slash + 1))
      return TRUE;
  }
  if (left < sizeof(core) && right >= 1 && right <= 3 &&
      designator_ok(slash + 1, right)) {
    memcpy(core, s, left);
    core[left] = '\0';
    if (core_valid(core))
      return TRUE;
  }
  if (right < sizeof(core) && left >= 1 && left <= 3 &&
      designator_ok(s, left)) {
    if (core_valid(slash + 1))
      return TRUE;
  }
  return FALSE;
}

/* --- known-call dictionary ---------------------------------------------------- */

static GRWLock     s_dict_lock;                /* guards the five below      */
static GHashTable *s_dict;                     /* call → itself (owned)      */
static char        s_dict_release[32];         /* "2026.09.18"; "" = none    */
/* dict_near()'s index, built with the table: every call with one character
 * deleted → the calls it came from; the calls sorted, and sorted reversed
 * (a misread that lost its first characters). */
#define CALL_NEAR_MAX 24                       /* index/query buffers        */
static GHashTable *s_del;                      /* char* (owned) → GPtrArray  */
static GPtrArray  *s_fwd;                      /* call (borrowed), sorted    */
static GPtrArray  *s_rev;                      /* reversed call (owned)      */

/* One stripped dictionary line → TRUE when it carries a call. Blank lines,
 * '#' comments and "!!" directives (Super Check Partial opens its files with
 * "!!Order,1,1") carry none, and neither does anything holding a character
 * no callsign has — whatever header the format grows next stays out too.
 * Deliberately NOT skim_callsign_is_valid(): the list is the authority on
 * who is on the air, the validator only knows the prefixes it was taught. */
static gboolean dict_line_is_call(const char *s) {
  if (!s[0] || s[0] == '#' || (s[0] == '!' && s[1] == '!'))
    return FALSE;
  gsize n = 0;
  gboolean digit = FALSE, alpha = FALSE;
  for (const char *p = s; *p; p++, n++) {
    if (g_ascii_isdigit(*p)) { digit = TRUE; }
    else if (g_ascii_isalpha(*p)) { alpha = TRUE; }
    else if (*p != '/') { return FALSE; }
  }
  return digit && alpha && n >= 3 && n <= 15;
}

/* The one parser: the loader and skim_callsign_dict_inspect() walk a file
 * the same way, so what a check counted is what a load would take. Runs on
 * a length, not on a terminator — the updater hands it bytes off the network,
 * and those may be anything (an HTML error page, a NUL-ridden binary). A line
 * longer than the stack copy, or one hiding a NUL, is junk by definition. */
static void dict_parse(const char *data, gsize len, GHashTable *into,
                       SkimCallsignDictInfo *info) {
  SkimCallsignDictInfo z = { 0 };
  const char *p = data, *end = data + len;
  while (p < end) {
    const char *nl = memchr(p, '\n', (gsize)(end - p));
    gsize n = nl ? (gsize)(nl - p) : (gsize)(end - p);
    char line[64];
    gboolean fits = n < sizeof(line) && !memchr(p, '\0', n);
    if (fits) {
      memcpy(line, p, n);
      line[n] = '\0';
      g_strstrip(line);
    }
    p += n + (nl ? 1 : 0);
    if (!fits) { z.junk++; continue; }
    if (!dict_line_is_call(line)) {
      if (line[0] == '#') {                    /* "# Release 2026.09.18"     */
        const char *r = line + 1;
        while (*r == ' ') { r++; }
        if (!z.release[0] && g_ascii_strncasecmp(r, "Release ", 8) == 0) {
          g_strlcpy(z.release, r + 8, sizeof(z.release));
          g_strstrip(z.release);
        }
      } else if (line[0] && !(line[0] == '!' && line[1] == '!')) {
        z.junk++;
      }
      continue;
    }
    for (char *c = line; *c; c++) { *c = g_ascii_toupper(*c); }
    z.calls++;
    if (skim_callsign_is_valid(line)) { z.valid++; }
    if (into) { g_hash_table_add(into, g_strdup(line)); }
  }
  if (info) { *info = z; }
}

void skim_callsign_dict_inspect(const char *data, gsize len,
                                SkimCallsignDictInfo *info) {
  dict_parse(data, len, NULL, info);
}

/* A reload may come at any time (the app swaps a freshly downloaded file in
 * while the engine thread scores tokens and the GTK thread underlines them):
 * the new table is built with no lock held, the swap is two pointer moves
 * under the writer lock, and the old table dies outside it. Readers pay one
 * uncontended reader lock per lookup. */
static int cmp_str(gconstpointer a, gconstpointer b) {
  return strcmp(*(const char *const *)a, *(const char *const *)b);
}

static char *str_rev(const char *s) {
  const gsize n = strlen(s);
  char *r = g_malloc(n + 1);
  for (gsize i = 0; i < n; i++) { r[i] = s[n - 1 - i]; }
  r[n] = '\0';
  return r;
}

/* The near-call index over a freshly parsed table (see s_del). */
static void dict_index(GHashTable *dict, GHashTable **del, GPtrArray **fwd,
                       GPtrArray **rev) {
  *del = g_hash_table_new_full(g_str_hash, g_str_equal, g_free,
                               (GDestroyNotify)g_ptr_array_unref);
  *fwd = g_ptr_array_sized_new(g_hash_table_size(dict));
  *rev = g_ptr_array_new_full(g_hash_table_size(dict), g_free);
  GHashTableIter it;
  gpointer key;
  g_hash_table_iter_init(&it, dict);
  while (g_hash_table_iter_next(&it, &key, NULL)) {
    const char *call = key;
    const gsize n = strlen(call);
    g_ptr_array_add(*fwd, (gpointer)call);
    g_ptr_array_add(*rev, str_rev(call));
    char d[CALL_NEAR_MAX];
    if (n >= sizeof(d))
      continue;
    for (gsize i = 0; i < n; i++) {
      if (i && call[i] == call[i - 1])
        continue;                              /* "OO" deletes to one key   */
      memcpy(d, call, i);
      memcpy(d + i, call + i + 1, n - i);
      GPtrArray *a = g_hash_table_lookup(*del, d);
      if (!a) {
        a = g_ptr_array_new();
        g_hash_table_insert(*del, g_strdup(d), a);
      }
      g_ptr_array_add(a, (gpointer)call);
    }
  }
  g_ptr_array_sort(*fwd, cmp_str);
  g_ptr_array_sort(*rev, cmp_str);
}

/* The good calls (skim_callsign_dict_set_extra) and the file loaded last:
 * every load adds them, a new set reloads that file. */
static GMutex      s_extra_lock;
static GPtrArray  *s_extra;                    /* upper-case calls (owned)   */
static char       *s_dict_path;                /* the last file loaded       */

static void dict_swap(GHashTable *fresh, const char *release);

gboolean skim_callsign_dict_load(const char *path, GError **error) {
  char *data = NULL;
  gsize len = 0;
  if (!g_file_get_contents(path, &data, &len, error))
    return FALSE;
  GHashTable *fresh = g_hash_table_new_full(g_str_hash, g_str_equal, g_free,
                                            NULL);
  SkimCallsignDictInfo info;
  dict_parse(data, len, fresh, &info);
  g_free(data);
  g_mutex_lock(&s_extra_lock);
  for (guint i = 0; s_extra && i < s_extra->len; i++) {
    g_hash_table_add(fresh, g_strdup(g_ptr_array_index(s_extra, i)));
  }
  if (path != s_dict_path) {
    g_free(s_dict_path);
    s_dict_path = g_strdup(path);
  }
  g_mutex_unlock(&s_extra_lock);
  dict_swap(fresh, info.release);
  return TRUE;
}

guint skim_callsign_dict_set_extra(const char *const *calls) {
  GPtrArray *a = g_ptr_array_new_with_free_func(g_free);
  for (const char *const *c = calls; c && *c; c++) {
    char *u = g_ascii_strup(*c, -1);
    g_strstrip(u);
    if (dict_line_is_call(u)) { g_ptr_array_add(a, u); } else { g_free(u); }
  }
  const guint n = a->len;
  g_mutex_lock(&s_extra_lock);
  if (s_extra) { g_ptr_array_unref(s_extra); }
  s_extra = a;
  char *path = g_strdup(s_dict_path);
  g_mutex_unlock(&s_extra_lock);
  /* the file again with the new set — or the set alone while no file is */
  if (!path || !skim_callsign_dict_load(path, NULL)) {
    GHashTable *fresh = g_hash_table_new_full(g_str_hash, g_str_equal, g_free, NULL);
    g_mutex_lock(&s_extra_lock);
    for (guint i = 0; i < s_extra->len; i++) { g_hash_table_add(fresh, g_strdup(g_ptr_array_index(s_extra, i))); }
    g_mutex_unlock(&s_extra_lock);
    if (g_hash_table_size(fresh) || path) {
      dict_swap(fresh, "");
    } else {
      g_hash_table_destroy(fresh);
    }
  }
  g_free(path);
  return n;
}

static void dict_swap(GHashTable *fresh, const char *release) {
  SkimCallsignDictInfo info;
  g_strlcpy(info.release, release, sizeof(info.release));
  GHashTable *del;
  GPtrArray *fwd, *rev;
  dict_index(fresh, &del, &fwd, &rev);
  g_rw_lock_writer_lock(&s_dict_lock);
  GHashTable *old = s_dict, *old_del = s_del;
  GPtrArray *old_fwd = s_fwd, *old_rev = s_rev;
  s_dict = fresh;
  s_del = del;
  s_fwd = fwd;
  s_rev = rev;
  g_strlcpy(s_dict_release, info.release, sizeof(s_dict_release));
  g_rw_lock_writer_unlock(&s_dict_lock);
  if (old_del) { g_hash_table_destroy(old_del); }
  if (old_fwd) { g_ptr_array_unref(old_fwd); }
  if (old_rev) { g_ptr_array_unref(old_rev); }
  if (old) { g_hash_table_destroy(old); }
}

/* Edit distance, given up past `cap` (returns cap + 1 then). */
static guint lev_capped(const char *a, const char *b, guint cap) {
  const gsize na = strlen(a), nb = strlen(b);
  if ((na > nb ? na - nb : nb - na) > cap)
    return cap + 1;
  guint row[CALL_NEAR_MAX + 1];
  if (nb >= G_N_ELEMENTS(row))
    return cap + 1;
  for (gsize j = 0; j <= nb; j++) { row[j] = (guint)j; }
  for (gsize i = 1; i <= na; i++) {
    guint diag = row[0], lo;
    row[0] = lo = (guint)i;
    for (gsize j = 1; j <= nb; j++) {
      const guint up = row[j];
      row[j] = MIN(MIN(row[j] + 1, row[j - 1] + 1), diag + (a[i - 1] != b[j - 1]));
      diag = up;
      lo = MIN(lo, row[j]);
    }
    if (lo > cap)
      return cap + 1;
  }
  return row[nb];
}

typedef struct {
  const char *word;
  char (*out)[SKIM_CALLSIGN_NEAR_LEN];
  guint n, max;
} Near;

static void near_add(Near *q, const char *call) {
  if (q->n >= q->max || strlen(call) >= SKIM_CALLSIGN_NEAR_LEN)
    return;
  for (guint i = 0; i < q->n; i++) {
    if (strcmp(q->out[i], call) == 0)
      return;
  }
  if (lev_capped(q->word, call, 2) <= 2) { g_strlcpy(q->out[q->n++], call, SKIM_CALLSIGN_NEAR_LEN); }
}

static void near_del(Near *q, const char *key) {
  GPtrArray *a = g_hash_table_lookup(s_del, key);
  for (guint i = 0; a && i < a->len; i++) { near_add(q, g_ptr_array_index(a, i)); }
}

/* Calls of length n + 2 that start with s, in a sorted array (reversed:
 * that end with it). */
static void near_ext(Near *q, GPtrArray *arr, const char *s, gboolean reversed) {
  const gsize n = strlen(s);
  guint lo = 0, hi = arr->len;
  while (lo < hi) {
    const guint mid = (lo + hi) / 2;
    if (strcmp(g_ptr_array_index(arr, mid), s) < 0) { lo = mid + 1; } else { hi = mid; }
  }
  for (guint i = lo, seen = 0; i < arr->len && seen < 400; i++, seen++) {
    const char *c = g_ptr_array_index(arr, i);
    if (strncmp(c, s, n) != 0)
      break;
    if (strlen(c) != n + 2)
      continue;
    if (reversed) {
      char *f = str_rev(c);
      near_add(q, f);
      g_free(f);
    } else {
      near_add(q, c);
    }
  }
}

guint skim_callsign_dict_near(const char *word,
                              char (*out)[SKIM_CALLSIGN_NEAR_LEN], guint max) {
  const gsize n = word ? strlen(word) : 0;
  if (n < 2 || n + 1 >= CALL_NEAR_MAX)
    return 0;
  Near q = { word, out, 0, max };
  g_rw_lock_reader_lock(&s_dict_lock);
  if (s_dict && s_del) {
    if (g_hash_table_contains(s_dict, word)) { near_add(&q, word); }
    near_del(&q, word);                        /* one character longer      */
    char d[CALL_NEAR_MAX], d2[CALL_NEAR_MAX];
    for (gsize i = 0; i < n; i++) {
      memcpy(d, word, i);
      memcpy(d + i, word + i + 1, n - i);
      if (g_hash_table_contains(s_dict, d)) { near_add(&q, d); }   /* shorter */
      near_del(&q, d);                         /* one character replaced    */
      for (gsize j = i; j + 1 < n; j++) {      /* two characters shorter    */
        memcpy(d2, d, j);
        memcpy(d2 + j, d + j + 1, n - 1 - j);
        if (g_hash_table_contains(s_dict, d2)) { near_add(&q, d2); }
      }
    }
    near_ext(&q, s_fwd, word, FALSE);          /* the end lost              */
    char *r = str_rev(word);
    near_ext(&q, s_rev, r, TRUE);              /* the head lost             */
    g_free(r);
  }
  g_rw_lock_reader_unlock(&s_dict_lock);
  return q.n;
}

gboolean skim_callsign_strip_fix(char *text) {
  char *w = text;
  gboolean any = FALSE, in = FALSE;
  for (const char *r = text; *r; r++) {
    if (*r == SKIM_CALLSIGN_FIX_OPEN) {
      in = any = TRUE;
    } else if (*r == SKIM_CALLSIGN_FIX_CLOSE) {
      in = FALSE;
    } else if (!in) {
      *w++ = *r;
    }
  }
  *w = '\0';
  return any;
}

guint skim_callsign_dict_size(void) {
  g_rw_lock_reader_lock(&s_dict_lock);
  guint n = s_dict ? g_hash_table_size(s_dict) : 0;
  g_rw_lock_reader_unlock(&s_dict_lock);
  return n;
}

char *skim_callsign_dict_release(void) {
  g_rw_lock_reader_lock(&s_dict_lock);
  char *r = s_dict_release[0] ? g_strdup(s_dict_release) : NULL;
  g_rw_lock_reader_unlock(&s_dict_lock);
  return r;
}

static gboolean dict_has(const char *call) {
  g_rw_lock_reader_lock(&s_dict_lock);
  gboolean has = s_dict && g_hash_table_contains(s_dict, call);
  g_rw_lock_reader_unlock(&s_dict_lock);
  return has;
}

gboolean skim_callsign_dict_has(const char *call) {
  if (!call || !call[0] || strlen(call) >= 24)
    return FALSE;
  char up[24];
  g_strlcpy(up, call, sizeof(up));
  for (char *p = up; *p; p++) { *p = g_ascii_toupper(*p); }
  return dict_has(up);
}

/* --- stateful extractor -------------------------------------------------------- */

/* Enough slots that a rare clean copy of a QSB-mangled call SURVIVES the
 * flood of its own mutations until the next clean copy arrives — with 12,
 * 9A170NT's single good decode kept getting evicted before its second
 * hearing could lift it over the spot threshold (live, 2026-07-15). */
#define MAX_CAND    24
#define CALL_MAX    16
#define TOK_MAX     (2 * CALL_MAX)             /* a glued CQ chain + a call  */
#define CQ_WINDOW   3                          /* tokens after CQ that count */
#define RUN_MAX     12                         /* fragments between two edges */
#define RUN_PARTS   6                          /* a torn call: ≤ 6 of them   */

/* A candidate goes STALE this many processed tokens after its last hit —
 * the frequency changed hands and the new occupant must win immediately;
 * an ever-growing count kept the OLD call on top for the rest of the run
 * (live-caught 2026-07-15). The clock ticks on channel traffic, not wall
 * time, so a station pausing between overs never ages out. Short on
 * purpose: while a stale best keeps being re-reported, its station record
 * keeps a fresh last_heard and the takeover eviction never fires — the
 * tuned label flickered between the old and the new occupant (EA2BTN vs
 * IT9IQN, live-caught 2026-07-15). A runner repeats their call every CQ
 * cycle (~5-10 tokens), so 12 keeps real stations alive. */
#define CAND_STALE_TOKENS 12

typedef struct {
  char     call[CALL_MAX];
  guint    count;
  guint    last_tok;                           /* x->tok_n at the last hit   */
  gint64   last_us;                            /* x->now_us at the last hit  */
  guint    parts;                              /* fewest tokens it came in   */
  gboolean de_marked;
  gboolean cq_context;
  gboolean cq_clean;                           /* … with no over break between */
  gboolean addressed;                          /* a report followed the call */
  gboolean exch;                               /* "<call> 5NN" (runner's QSO) */
} Cand;

struct _SkimCallsignExtractor {
  GString *tok;                                /* partial token across feeds */
  gint     de_pending;                         /* DE marker lives ≤ 2 tokens */
  gint     cq_recent;                          /* tokens since CQ (≤ window) */
  gboolean cq_broken;                          /* an over break since the CQ */
  guint    cq_pairs;                           /* adjacent "C","Q" pairs seen */
  gboolean cq_half;                            /* last token was a lone "C"  */
  gboolean tu_win;                             /* the open window is a TU's  */
  char     cq_named[CALL_MAX];                 /* SKIM_CALL_CQNAMED: the call
                                                * the open window named first */
  char     ex_call[CALL_MAX];                  /* SKIM_CALL_NAMEEXCH: the call
                                                * a name/number may follow */
  gint     ex_state;                           /* 0 idle, 1 after the call,
                                                * 2 after the name          */
  gboolean ex_greet;                           /* a GE/GM/GA/GN already eaten */
  char     tu_call[CALL_MAX];                  /* the call that TU blessed   */
  guint    tok_n;                              /* tokens processed (age clock)*/
  gint64   now_us;                             /* caller's clock (set_now)   */
  char     prev_tok[CALL_MAX];                 /* previous token (join hyp.) */
  gboolean prev_valid;                         /* it was a valid call itself */
  gboolean prev_de;                            /* DE applied to it           */
  gboolean prev_cq;                            /* CQ window applied to it    */
  gboolean prev_gap;                           /* an over break came after it */
  GString *over;                               /* SKIM_CALL_DESPACE: the over */
  GString *over_toks;                          /* so far, spaces dropped, and
                                                * its tokens " A B " as read */
  GString *run;                                /* fragments since the last   */
  guint    run_n;                              /* edge, glued (torn call)    */
  gboolean run_de, run_cq;
  char     run_hit[CALL_MAX];                  /* its join counted on arrival */
  char     run_lead;                           /* lone E/T/K/R right before  */
  gboolean run_spelled;                        /* every piece one character  */
  gboolean held_d, d_flush;                    /* SKIM_CALL_CQWORDS: a lone D
                                                * waits for its E or X       */
  Cand     cand[MAX_CAND];
  guint    ncand;
};

SkimCallsignExtractor *skim_callsign_extractor_new(void) {
  SkimCallsignExtractor *x = g_new0(SkimCallsignExtractor, 1);
  x->tok = g_string_new(NULL);
  x->run = g_string_new(NULL);
  x->over = g_string_new(NULL);
  x->over_toks = g_string_new(" ");
  x->cq_recent = CQ_WINDOW + 1;
  return x;
}

void skim_callsign_extractor_free(SkimCallsignExtractor *x) {
  if (!x)
    return;
  g_string_free(x->tok, TRUE);
  g_string_free(x->run, TRUE);
  g_string_free(x->over, TRUE);
  g_string_free(x->over_toks, TRUE);
  g_free(x);
}

static void run_clear(SkimCallsignExtractor *x) {
  g_string_set_size(x->run, 0);
  x->run_n  = 0;
  x->run_de = x->run_cq = FALSE;
  x->run_hit[0] = '\0';
  x->run_lead = '\0';
  x->run_spelled = TRUE;
}

void skim_callsign_extractor_reset(SkimCallsignExtractor *x) {
  g_string_set_size(x->tok, 0);
  x->de_pending = 0;
  x->cq_recent  = CQ_WINDOW + 1;
  x->cq_broken  = FALSE;
  x->cq_pairs   = 0;
  x->cq_half    = FALSE;
  x->held_d     = x->d_flush = FALSE;
  x->tu_win     = FALSE;
  x->tu_call[0] = '\0';
  x->cq_named[0] = x->ex_call[0] = '\0';
  x->ex_state   = 0;
  x->ex_greet   = FALSE;
  g_string_set_size(x->over, 0);
  g_string_assign(x->over_toks, " ");
  x->tok_n      = 0;
  x->ncand      = 0;
  x->prev_tok[0] = '\0';
  x->prev_valid = x->prev_de = x->prev_cq = x->prev_gap = FALSE;
  run_clear(x);
}

/* A call for the extractor: the structural parse, or the dictionary's word.
 * The parse must stay strict about the prefix-only shapes noise produces
 * ("5NN", "T5T"), and so it refuses the short calls contest stations get —
 * D4C, C5A, P3N (CQ WW 2012: 1 100+ CW Skimmer spots of real stations
 * the extractor could never report). MASTER.SCP knows them. */
static gboolean call_ok(const char *s) {
  return skim_callsign_is_valid(s) || (s && strlen(s) >= 3 && dict_has(s));
}

static double cand_score(const SkimCallsignExtractor *x, const Cand *c) {
  if (x->tok_n - c->last_tok > CAND_STALE_TOKENS)
    return 0.0;                                /* not heard lately — dead    */
  double s = 0.55;                             /* structural + allocation    */
  if (c->de_marked)  { s += 0.25; }
  if (c->cq_context) { s += 0.10; }
  if (c->count >= 2) { s += 0.20; }
  if (c->count >= 3) { s += 0.05; }
  if (dict_has(c->call)) { s += 0.15; }
  if (c->exch)       { s += 0.25; }
  return MIN(s, 1.0);
}

/* SKIM_CALL_TU_STRICT=1: a call a TU window blessed is never clean-calling,
 * so a report after it withdraws the blessing — tried for v0.6.0 and left
 * off: "5NN TU M0NGN 5NN" (a contest runner, the 5NN to the next caller)
 * then read as addressed. */
static gboolean xk_tu_strict(void) {
  static gint on = -1;
  if (G_UNLIKELY(on < 0)) {
    const char *e = g_getenv("SKIM_CALL_TU_STRICT");
    on = e && e[0] && strcmp(e, "0") != 0;
  }
  return on;
}

static void cand_add(SkimCallsignExtractor *x, const char *call, guint parts,
                     gboolean de_marked, gboolean cq_context) {
  Cand *c = NULL;
  for (guint i = 0; i < x->ncand; i++) {
    if (strcmp(x->cand[i].call, call) == 0) { c = &x->cand[i]; break; }
  }
  if (!c) {
    if (x->ncand < MAX_CAND) {
      c = &x->cand[x->ncand++];
    } else {
      /* Evict the weakest; among equally weak (stale ones all score 0),
       * the LEAST-REPEATED goes first — a stale twice-heard call is worth
       * keeping over a stale one-off mutation. */
      c = &x->cand[0];
      for (guint i = 1; i < MAX_CAND; i++) {
        double si = cand_score(x, &x->cand[i]), sc = cand_score(x, c);
        if (si < sc || (si == sc && x->cand[i].count < c->count)) {
          c = &x->cand[i];
        }
      }
    }
    memset(c, 0, sizeof(*c));
    g_strlcpy(c->call, call, sizeof(c->call));
    c->parts = parts;
  }
  c->parts = MIN(c->parts, parts);
  c->count++;
  c->last_tok = x->tok_n;
  c->last_us  = x->now_us;
  if (de_marked)  { c->de_marked  = TRUE; }
  if (cq_context) { c->cq_context = TRUE; }
  if (cq_context && !x->cq_broken && !(x->tu_win && xk_tu_strict())) { c->cq_clean = TRUE; }
}

/* Calling, all told: a CQ window reached the call, and either nobody sent it
 * a report, or that window had no over break in it. A report right after a
 * call is the runner ADDRESSING a caller ("UR3VZ 5NN") — and a caller who
 * comes in after the runner's "TEST DL4KWA" or "TU", past the over break,
 * inherited that window (skimmer-compare 2026-10-10: the feed's "taken"
 * busts — a caller spotted as calling where VE3NEA and RBN heard another
 * station call — were mostly such callers). A runner's own clean "TU M0NGN
 * 5NN" stays calling. */
static gboolean cand_calling(const Cand *c) {
  return c->cq_context && (!c->addressed || c->cq_clean);
}

/* "5NN", "599", "ENN" and their kin, a serial number glued on or not. */
static gboolean report_token(const char *s) {
  static const char *RST[] = { "5NN", "599", "5NNN", "ENN", "55N" };
  for (guint i = 0; i < G_N_ELEMENTS(RST); i++) {
    const gsize n = strlen(RST[i]);
    if (strncmp(s, RST[i], n) == 0) {
      const char *t = s + n;
      while (g_ascii_isdigit(*t)) { t++; }
      if (*t == '\0' && (t == s + n || i < 2)) { return TRUE; }
    }
  }
  return FALSE;
}

/* SKIM_CALL_CQNAMED=1: a CQ window belongs to the call it names first.
 * "CQ CWT SP3FSM PA3AAV" — the caller answers on the runner's frequency
 * right after the CQ, the channel's text runs on, and PA3AAV fell inside
 * the window as if it were calling there (live 2026-11-18, CWT: 87 % of
 * the spots still off RBN's frequency sat on a runner's frequency). A
 * different call later in the same window does not inherit it; the named
 * call itself, its torn head or its longer reading, does. */
#define CALL_CQNAMED_DEFAULT  1
#define CALL_NAMEEXCH_DEFAULT 1

static gboolean cqnamed_on(void) {
  static gint on = -1;
  if (G_UNLIKELY(on < 0)) {
    const char *e = g_getenv("SKIM_CALL_CQNAMED");
    on = e && e[0] ? strcmp(e, "0") != 0 : CALL_CQNAMED_DEFAULT;
  }
  return on;
}

/* SKIM_CALL_NAMEEXCH=1: "<call> [GE] <name> <number>" — a name-and-number
 * exchange (CWT, SST, FOC) carries no RST, so report_token never marked
 * the call as worked. A call followed, with no over break, by a name and
 * then a number (or a short state / country) is being worked: ADDRESSED —
 * which (cand_calling) withdraws a CQ window that reached it across an
 * over break: "CQ CWT · PA3AAV GE GERT 2624", the runner's own call not
 * read, the caller the first call in its window. */
static gboolean nameexch_on(void) {
  static gint on = -1;
  if (G_UNLIKELY(on < 0)) {
    const char *e = g_getenv("SKIM_CALL_NAMEEXCH");
    on = e && e[0] ? strcmp(e, "0") != 0 : CALL_NAMEEXCH_DEFAULT;
  }
  return on;
}

static gboolean same_station(const char *a, const char *b) {
  return strcmp(a, b) == 0 || g_str_has_prefix(a, b) || g_str_has_prefix(b, a);
}

/* Tokens that never take part in a join: prosigns and stock CW abbreviations
 * glue onto a neighbouring call into a VALID-looking phantom ("OK1BR K" →
 * "OK1BRK", "R EA3I" → "REA3I" — R is a legal prefix). */
static gboolean join_stop_word(const char *s) {
  static const char *STOP[] = {
    "K", "KN", "BK", "SK", "AR", "AS", "TU", "R", "E", "T", "EE",
    "PSE", "QRZ", "QRL", "TEST", "NR", "UR", "5NN", "599", "73", "88",
    /* stock QSO vocabulary — "UB7M TNX" glued into the valid-looking
     * phantom UB7MTNX (live-caught 2026-07-15) */
    "TNX", "FER", "RPRT", "QSO", "QTH", "AGN", "HW", "GA", "GE", "GM",
    "DR", "OM", "ES", "VY", "ABT", "HPE", "SRI", "RIG", "ANT", "WX", "OP",
  };
  for (guint i = 0; i < G_N_ELEMENTS(STOP); i++) {
    if (strcmp(s, STOP[i]) == 0) { return TRUE; }
  }
  return FALSE;
}

/* "CQCQCQ" — a fist whose inter-word gaps collapse sends the whole CQ chain
 * as ONE token (EA1EYL, live-caught 2026-07-16: word ≈ letter gaps at ~5-6
 * dits, the fist model rightly refuses such a fit — so the fix belongs
 * here, in the lexicon). Strict shape: nothing but "CQ" repeated, ≥2 times;
 * a cleanly keyed stream cannot produce it, so the normal CQ path is
 * untouched. */
/* SKIM_CALL_CQWORDS=1 — the words that qualify a CQ ("CQ DX", "CQ POTA",
 * "CQ SOTA DE …") do not age the calling window, glued on ("CQPOTA",
 * "CQCQSOTA") they peel off like DX and TEST, and inside an open window a
 * lone "D" followed by "E" or "X" is the torn DE / DX ("CQ D X D E
 * EA6ACA" — four tokens closed the 3-token window before the call came).
 * WEAK-SIGNAL-PLAN §8: of R's CQ stations L read and never saw calling,
 * 60 % had a calling marker in the text the window did not reach. */
static gboolean cqwords_on(void) {
  static gint on = -1;
  if (G_UNLIKELY(on < 0)) {
    const char *e = g_getenv("SKIM_CALL_CQWORDS");
    on = e && e[0] && strcmp(e, "0") != 0;
  }
  return on;
}

static gboolean cq_word(const char *s) {
  static const char *W[] = { "DX", "POTA", "SOTA", "WWFF", "IOTA", "NA",
                             "EU", "AS", "AF", "OC", "SA", "JA" };
  for (guint i = 0; i < G_N_ELEMENTS(W); i++) {
    if (strcmp(s, W[i]) == 0)
      return TRUE;
  }
  return FALSE;
}

/* The glued qualifier at s: its length, 0 when none (DX and TEST are the
 * old path's own). */
static gsize cq_glued_word(const char *s) {
  if (!cqwords_on())
    return 0;
  static const char *W[] = { "POTA", "SOTA", "WWFF", "IOTA" };
  for (guint i = 0; i < G_N_ELEMENTS(W); i++) {
    if (strncmp(s, W[i], 4) == 0)
      return 4;
  }
  return 0;
}

static gboolean cq_run_token(const char *s) {
  gsize n = strlen(s);
  if (n < 4 || (n % 2) != 0)
    return FALSE;
  for (gsize i = 0; i < n; i += 2) {
    if (s[i] != 'C' || s[i + 1] != 'Q')
      return FALSE;
  }
  return TRUE;
}

/* CQ-strip — the CQ half of the degenerate fist: the gap AFTER the calling
 * marker collapses as well, and CQ arrives glued to what follows ("CQDE",
 * "CQCQDEIZ8BRE", "CQDXDEF8GFA", "CQTEST"). Two days of decode tap
 * (2026-10-06): of the stations VE3NEA spotted calling that L read but
 * never saw calling, 98 had no CQ but a glued one. Strictly a fallback like
 * the DE-strip: a token that is a valid call itself stays whole (CQ7A), and
 * the remainder must be nothing, DE, DE + a call, or a call — "CQC",
 * "CQDEM" and the rest of the garble keep their old fate. Returns the
 * length of the marker head to peel off, 0 when the token is no such run. */
static gsize cq_glued_head(const char *tok) {
  gsize i = 0, ncq = 0;
  gboolean word = FALSE;
  for (;;) {
    if (tok[i] == 'C' && tok[i + 1] == 'Q') {
      i += 2;
      ncq++;
    } else if (ncq && strncmp(tok + i, "DX", 2) == 0) {
      i += 2;
      word = TRUE;
    } else if (ncq && strncmp(tok + i, "TEST", 4) == 0) {
      i += 4;
      word = TRUE;
    } else if (ncq && cq_glued_word(tok + i)) {
      i += 4;
      word = TRUE;
    } else {
      break;
    }
  }
  if (!ncq)
    return 0;
  char bare[CALL_MAX];
  if (strlen(tok + i) >= sizeof(bare))
    return 0;
  g_strlcpy(bare, tok + i, sizeof(bare));
  const gsize bl = strlen(bare);
  if (bl > 2 && strcmp(bare + bl - 2, "\xC2\xB7") == 0) { bare[bl - 2] = '\0'; }
  if (bare[0] == '\0')
    return word ? i : 0;                       /* pure CQ runs: cq_run_token */
  if (strcmp(bare, "DE") == 0 || call_ok(bare) ||
      (bare[0] == 'D' && bare[1] == 'E' && strlen(bare) >= 5 &&
       call_ok(bare + 2)))
    return i;
  return 0;
}

/* The torn call — gh#3. An operator who leaves a word gap after EVERY group
 * sends "UA 6 H NU" (live 2026-09-11, 14039: four tokens in 16 of 28 overs,
 * three in the rest, six when it got worse). Gluing neighbours token by
 * token cannot work there: "UA6 H" validates one token before "UA6 H NU"
 * does, the pipeline reports the best candidate after every token, and the
 * head went to the panadapter as the call. So the fragments between two
 * EDGES — DE, a calling marker, a stop word, a token that is a call by
 * itself, the decoder's over break — are glued as a WHOLE: all of the run
 * or nothing, or the same call keyed two or three times over. No head, no
 * tail, no call plus the first letter of its own repeat ("SP6OS SP"). */

/* A serial or a report ("79", "001") and a lone "/" are never a piece of a
 * call — a single digit may be ("UA 6 H NU"). Without this the exchange in
 * front of a torn call joined its run and killed it ("5NN 7 79 OL7 ABS",
 * 80 m contest fixture). */
static gboolean run_edge_token(const char *tok) {
  if (strcmp(tok, "/") == 0)
    return TRUE;
  gsize n = 0;
  for (; tok[n]; n++) {
    if (tok[n] < '0' || tok[n] > '9')
      return FALSE;
  }
  return n >= 2;
}

static void run_take(SkimCallsignExtractor *x, const char *tok,
                     gboolean de, gboolean cq) {
  if (x->run_n > RUN_MAX)
    return;                                    /* babble — wait for an edge  */
  x->run_n++;
  g_string_append(x->run, tok);
  if (tok[1] != '\0') { x->run_spelled = FALSE; }
  if (de) { x->run_de = TRUE; }
  if (cq) { x->run_cq = TRUE; }
}

/* E, T, K and R are stop words because noise and procedure are full of
 * them — and they are letters of calls. Next to a run, with no break in
 * between, a lone one may be either: "E A2 D DC" is EA2DDC keyed letter by
 * letter, not A2DDC after a stray dit; "F 4 I K C" is not F4I and a K. When
 * the call reads with that letter glued on as well, the run is ambiguous
 * and counts as nothing — what the extractor made of such text before.
 * After the run this applies to spelled-out runs only: "UA 6 H NU K" ends
 * in a real K, and UA6HNUK would validate too. */
static gboolean run_ambiguous(const SkimCallsignExtractor *x, const char *call,
                              char trail) {
  char with[CALL_MAX + 2];
  if (x->run_lead) {
    g_snprintf(with, sizeof(with), "%c%s", x->run_lead, call);
    if (call_ok(with)) { return TRUE; }
  }
  if (trail && x->run_spelled) {
    g_snprintf(with, sizeof(with), "%s%c", call, trail);
    if (call_ok(with)) { return TRUE; }
  }
  return FALSE;
}

static char lone_stop_letter(const char *tok) {
  return (tok[1] == '\0' && strchr("ETKR", tok[0])) ? tok[0] : '\0';
}

/* TRUE when the run read as a call (and counted). `trail` = the lone stop
 * letter that ended it, or 0. */
static gboolean run_close(SkimCallsignExtractor *x, char trail) {
  const gsize len = x->run->len;
  gboolean hit = FALSE;
  if (x->run_n >= 2 && x->run_n <= RUN_MAX) {
    for (guint r = 3; r >= 1 && !hit; r--) {
      if (len % r != 0 || x->run_n < 2 * r || x->run_n > RUN_PARTS * r)
        continue;
      const gsize l = len / r;
      if (l >= CALL_MAX)
        continue;
      char call[CALL_MAX];
      memcpy(call, x->run->str, l);
      call[l] = '\0';
      gboolean same = TRUE;
      for (guint i = 1; i < r && same; i++) {
        same = memcmp(x->run->str + i * l, call, l) == 0;
      }
      if (!same || !call_ok(call))
        continue;
      if (run_ambiguous(x, call, trail))
        break;
      hit = TRUE;
      /* the two-token join the dictionary knows was counted on arrival */
      if (r == 1 && strcmp(call, x->run_hit) == 0)
        break;
      for (guint i = 0; i < r; i++) {
        cand_add(x, call, (x->run_n + r - 1) / r, x->run_de, x->run_cq);
      }
    }
  }
  return hit;
}

/* SKIM_CALL_FUSED=1 — the fused run. A strong signal whose word gaps the
 * decoder does not hear comes out as ONE token: "CQCQCQDEIT9VJOIT9VJOIT9VJO
 * CQCQCQDEIT9VJOIT9VJOPSEK", "DXDERN3QBGRN3QBGRN3QK", "DEDL5ANTDL5ANT"
 * (live 2026-10-15/16: of the stations CW Skimmer spotted at ≥ 25 dB and L
 * did not, more than half sat in L's text read exactly — fused like this).
 * The run is taken apart where the evidence is strong: the calling and
 * sender markers it opens with peeled off, then a call that REPEATS back to
 * back ("IT9VJO" three times; twice for a call MASTER.SCP knows), never one
 * that a copy of it runs on into a longer known call ("OK1OOK1OA" is OK1OA
 * twice, cut, not OK1O). What is left goes round again; a run that does
 * not open on a repeat keeps its old fate. A dictionary call read once
 * between a marker and a "K" was tried as well: it minted the heads of
 * longer calls (OK1O, ON5C, PA3D — "DEOK1OK…"), busts on 50 h of taps. */
static gboolean fused_on(void) {
  static gint on = -1;
  if (G_UNLIKELY(on < 0)) {
    const char *e = g_getenv("SKIM_CALL_FUSED");  /* on since v0.6.0     */
    on = !(e && e[0]) || strcmp(e, "0") != 0;
  }
  return on;
}

#define FUSED_MAX 96                           /* longest run taken apart    */

static gsize fused_markers(const char *s, gboolean *cq, gboolean *de) {
  gsize i = 0;
  for (;;) {
    if (strncmp(s + i, "CQ", 2) == 0) {
      i += 2;
      *cq = TRUE;
    } else if (strncmp(s + i, "TEST", 4) == 0) {
      i += 4;
      *cq = TRUE;
    } else if (strncmp(s + i, "QRZ", 3) == 0) {
      i += 3;
      *cq = TRUE;
    } else if (i && strncmp(s + i, "DX", 2) == 0) {
      i += 2;                                  /* "CQDX", "DXDE"             */
    } else if (*cq && cq_glued_word(s + i)) {
      i += 4;                                  /* "CQPOTA", "CQSOTADE"       */
    } else if (strncmp(s + i, "DE", 2) == 0) {
      i += 2;
      *de = TRUE;
    } else {
      return i;
    }
  }
}

static void take_token(SkimCallsignExtractor *x, const char *tok);

/* A copy of `call` at s that runs on into a LONGER call the dictionary
 * knows ("OK1O" in "OK1OA", "ON5C" in "ON5CENT") is a cut-down copy of
 * that one, not a repeat of its own. */
static gboolean fused_extends(const char *s, gsize l) {
  char ext[CALL_MAX];
  for (gsize e = l + 1; e <= l + 4 && e < CALL_MAX && s[e - 1]; e++) {
    memcpy(ext, s, e);
    ext[e] = '\0';
    if (dict_has(ext))
      return TRUE;
  }
  return FALSE;
}

/* The call that repeats back to back at the head of r (rn bytes): its
 * length, the call in `call` and the copies in *reps; 0 when none does. */
static gsize fused_repeat(const char *r, gsize rn, char *call, guint *reps_out) {
  guint reps = 0;
  gsize len = 0;
  for (gsize l = MIN(rn, (gsize)CALL_MAX - 1); l >= 3 && !reps; l--) {
    memcpy(call, r, l);
    call[l] = '\0';
    if (!call_ok(call))
      continue;
    guint k = 1;
    while ((k + 1) * l <= rn && memcmp(r + k * l, call, l) == 0) { k++; }
    gboolean cut = FALSE;
    for (guint j = 0; j <= k && !cut; j++) {
      if (j * l < rn && memcmp(r + j * l, call, MIN(l, rn - j * l)) == 0) {
        cut = fused_extends(r + j * l, l);
      }
    }
    /* a call the dictionary knows needs two copies, any other three */
    if (!cut && (k >= 3 || (k >= 2 && dict_has(call)))) {
      reps = k;
      len = l;
    }
  }
  if (reps) {
    memcpy(call, r, len);
    call[len] = '\0';
  }
  *reps_out = reps;
  return len;
}

static gboolean fused_split(SkimCallsignExtractor *x, const char *tok) {
  const gsize n = strlen(tok);
  if (n < 8 || n > FUSED_MAX)
    return FALSE;
  gboolean cq = FALSE, de = FALSE;
  const gsize h = fused_markers(tok, &cq, &de);
  const char *r = tok + h;
  char call[CALL_MAX];
  guint reps = 0;
  const gsize len = fused_repeat(r, n - h, call, &reps);
  if (!len)
    return FALSE;
  if (cq) { take_token(x, "CQ"); }
  if (de) { take_token(x, "DE"); }
  call[len] = '\0';
  for (guint i = 0; i < reps; i++) { take_token(x, call); }
  /* The rest goes round again — unless it is the head of one more copy,
   * cut where the run ended ("OK1DOLOK1DOLOK1O": OK1O is no station). */
  const char *rest = r + reps * len;
  if (rest[0] && strncmp(call, rest, strlen(rest)) != 0) { take_token(x, rest); }
  return TRUE;
}

/* SKIM_CALL_GLUE=1 — a call with a word of the QSO glued on: the gap
 * before PSE, K, UP or 73 not heard ("RO3ZPSE", "UT2QLPSE", "G4ENBK",
 * "7T5EUP"; live 2026-10-16/17, sent by the feed, confirmed by nobody).
 * The token splits into the call and the word when the call stands on
 * its own — the dictionary knows it or this extractor already holds it
 * as a candidate — and the whole token is no call the dictionary knows. */
static gboolean glue_on(void) {
  static gint on = -1;
  if (G_UNLIKELY(on < 0)) {
    const char *e = g_getenv("SKIM_CALL_GLUE");
    on = e && e[0] && strcmp(e, "0") != 0;
  }
  return on;
}

static gboolean cand_has(const SkimCallsignExtractor *x, const char *call) {
  for (guint i = 0; i < x->ncand; i++) {
    if (strcmp(x->cand[i].call, call) == 0)
      return TRUE;
  }
  return FALSE;
}

static gboolean glue_split(SkimCallsignExtractor *x, const char *tok) {
  static const char *W[] = { "PSEK", "PSE", "KN", "BK", "UP", "73", "TU", "K" };
  const gsize n = strlen(tok);
  if (n < 5 || n >= CALL_MAX || dict_has(tok))
    return FALSE;
  for (guint i = 0; i < G_N_ELEMENTS(W); i++) {
    const gsize lw = strlen(W[i]);
    if (n < lw + 3 || strcmp(tok + n - lw, W[i]) != 0)
      continue;
    char call[CALL_MAX];
    memcpy(call, tok, n - lw);
    call[n - lw] = '\0';
    if (call_ok(call) && (dict_has(call) || cand_has(x, call))) {
      take_token(x, call);
      take_token(x, W[i]);
      return TRUE;
    }
  }
  return FALSE;
}

static void take_token(SkimCallsignExtractor *x, const char *tok) {
  if (cqwords_on() && !x->d_flush) {
    if (x->held_d) {
      x->held_d = FALSE;
      if (strcmp(tok, "E") == 0) {
        take_token(x, "DE");
        return;
      }
      if (strcmp(tok, "X") == 0) {
        take_token(x, "DX");
        return;
      }
      x->d_flush = TRUE;
      take_token(x, "D");
      x->d_flush = FALSE;
    }
    if (strcmp(tok, "D") == 0 && x->cq_recent <= CQ_WINDOW) {
      x->held_d = TRUE;
      return;
    }
  }
  if (strcmp(tok, "\xC2\xB7") == 0) {
    /* The decoder's over-break mark ("·") is metadata, not received text —
     * transparent for the two-token join: it must not eat a DE marker and
     * must not break prev_tok, or a QSB dip inside a call kills the join
     * hypothesis ("LZ67 · PP" never reassembled into LZ67PP; live-caught
     * 2026-07-15). A RUN of fragments ends here: pieces from two overs are
     * not one call ("M7· O ·" read M7O, which the dictionary knows — a new
     * station from one hearing of two scraps, SAC fixture). */
    run_close(x, 0);
    run_clear(x);
    x->prev_gap = x->prev_tok[0] != '\0';
    /* a CQ window that runs past an over break may be someone else's */
    if (x->cq_recent <= CQ_WINDOW) { x->cq_broken = TRUE; }
    x->ex_state = 0;
    return;
  }
  if (nameexch_on() && x->ex_state > 0) {
    gsize n = strlen(tok), alpha = 0, digit = 0;
    for (gsize i = 0; i < n; i++) {
      if (g_ascii_isalpha(tok[i])) { alpha++; }
      else if (g_ascii_isdigit(tok[i])) { digit++; }
    }
    const gboolean word = alpha == n && !join_stop_word(tok) &&
                          strcmp(tok, "CQ") != 0 && strcmp(tok, "DE") != 0 &&
                          strcmp(tok, "CWT") != 0 && strcmp(tok, "DX") != 0;
    const gboolean greet = strcmp(tok, "GE") == 0 || strcmp(tok, "GM") == 0 ||
                           strcmp(tok, "GA") == 0 || strcmp(tok, "GN") == 0;
    if (x->ex_state == 1 && greet && !x->ex_greet) {
      x->ex_greet = TRUE;                      /* "PA3AAV GE GERT 2624"     */
    } else if (x->ex_state == 1 && word && n >= 2 && n <= 10 && !call_ok(tok)) {
      x->ex_state = 2;                         /* the name                  */
    } else if (x->ex_state == 2 &&
               ((digit == n && n >= 1 && n <= 5) ||
                (word && n >= 2 && n <= 3))) {
      for (guint i = 0; i < x->ncand; i++) {   /* the number / state: worked */
        if (strcmp(x->cand[i].call, x->ex_call) == 0) {
          x->cand[i].addressed = TRUE;
          break;
        }
      }
      x->ex_state = 0;
    } else {
      x->ex_state = 0;
    }
  }
  /* A report right after a call, no over break between: that call is being
   * ADDRESSED — the runner answering a caller (cand_calling). */
  if (report_token(tok) && x->prev_tok[0] && !x->prev_gap) {
    for (guint i = 0; i < x->ncand; i++) {
      if (strcmp(x->cand[i].call, x->prev_tok) == 0) {
        x->cand[i].addressed = TRUE;
        break;
      }
    }
  }
  if (!call_ok(tok)) {
    const gsize head = cq_glued_head(tok);
    if (head) {
      take_token(x, "CQ");                     /* as if the gap were keyed   */
      if (tok[head]) { take_token(x, tok + head); }
      return;
    }
    if (fused_on() && fused_split(x, tok))
      return;
  }
  if (glue_on() && glue_split(x, tok))
    return;
  if (strlen(tok) >= CALL_MAX)
    return;                                    /* a run nothing could read   */
  x->tok_n++;
  /* Letter-spaced CQ chain — the TORN twin of the fused "CQCQ" run: the
   * same degenerate fist that glues gaps shut also stretches them, and the
   * CQ chain arrives as single-letter tokens "C Q C Q" (EA1EYL again,
   * live-caught 2026-07-16 — one operator, both shapes in one evening).
   * Two adjacent pairs in strict alternation make a CQ marker; a machine
   * always keys CQ into ONE token, so clean traffic never comes here. */
  if (tok[0] == 'C' && tok[1] == '\0') {
    if (x->cq_half) { x->cq_pairs = 0; }       /* "C C" broke the chain      */
    x->cq_half = TRUE;
  } else if (x->cq_half && tok[0] == 'Q' && tok[1] == '\0') {
    x->cq_half = FALSE;
    if (++x->cq_pairs >= 2) {
      x->cq_recent = 0;
      x->cq_named[0] = '\0';
    }
  } else {
    x->cq_half  = FALSE;
    x->cq_pairs = 0;
  }
  if (strcmp(tok, "DE") == 0) {
    /* SKIM_CALL_TU=2: "TU 73 UA3WBC DE DK2DR" — the call TU blessed is
     * the one being worked when DE follows it: not calling. */
    if (x->tu_call[0] && strcmp(x->prev_tok, x->tu_call) == 0) {
      for (guint i = 0; i < x->ncand; i++) {
        if (strcmp(x->cand[i].call, x->tu_call) == 0) { x->cand[i].addressed = TRUE; }
      }
    }
    x->tu_call[0] = '\0';
    run_close(x, 0);
    run_clear(x);
    x->de_pending = 2;
    x->prev_tok[0] = '\0';                     /* a call never straddles DE  */
    return;
  }
  if (strcmp(tok, "CQ") == 0 || strcmp(tok, "TEST") == 0 ||
      strcmp(tok, "QRZ") == 0 || strcmp(tok, "CWT") == 0 ||
      strcmp(tok, "TU") == 0 || cq_run_token(tok)) {
    /* A calling marker: CQ/QRZ, TEST and CWT (CWops) — both contest-style
     * leading ("TEST SD1A") and trailing ("SD1A TEST" / "F5IN CWT") —
     * bless the call that was JUST sent too, then open the window for the
     * one that follows. TU is LEADING-only: "TU M0NGN" is the runner
     * closing a QSO and re-announcing (Richard, 2026-07-15), but in
     * "<call> TU" the thanks may go to the OTHER station. */
    run_close(x, 0);
    run_clear(x);
    /* SKIM_CALL_TU=0: TU still ends a run but opens no calling window —
     * live 2026-10-16/17, a third of the calls the feed sent and nobody
     * confirmed were QSO partners after the thanks ("TU 73 UA3WBC DE
     * DK2DR", "5NN TU OE7PHI"), not a runner re-announcing. */
    /* SKIM_CALL_TU=2: TU blesses only the very next token, and a DE right
     * after that call takes the blessing back (see the DE case). */
    static gint tu_mode = -1;
    if (G_UNLIKELY(tu_mode < 0)) {
      const char *e = g_getenv("SKIM_CALL_TU");
      tu_mode = e && e[0] ? atoi(e) : 2;          /* 2 since v0.6.0     */
    }
    const gboolean is_tu = strcmp(tok, "TU") == 0;
    x->tu_call[0] = '\0';
    if (is_tu && tu_mode == 0) {
      x->prev_tok[0] = '\0';
      return;
    }
    /* the window ages before the next token reads it: CQ_WINDOW - 1
     * leaves exactly that one token inside */
    x->cq_recent = is_tu && tu_mode == 2 ? CQ_WINDOW - 1 : 0;
    x->cq_named[0] = '\0';
    x->tu_win = is_tu && tu_mode == 2;
    x->cq_broken = FALSE;
    if (strcmp(tok, "TU") != 0 && x->prev_tok[0]) {
      for (guint i = 0; i < x->ncand; i++) {
        if (strcmp(x->cand[i].call, x->prev_tok) == 0) {
          x->cand[i].cq_context = TRUE;
          if (!x->prev_gap) { x->cand[i].cq_clean = TRUE; }
          break;
        }
      }
    }
    x->prev_tok[0] = '\0';
    return;
  }
  if (cqwords_on() && x->cq_recent <= CQ_WINDOW && cq_word(tok)) {
    run_close(x, 0);                           /* "CQ POTA": the window waits */
    run_clear(x);
    x->prev_tok[0] = '\0';
    return;
  }
  if (x->cq_recent <= CQ_WINDOW) { x->cq_recent++; }

  /* SKIM_CALL_EXCH=1: "<call> 5NN …" is a runner sending the report to
   * the station it works — as strong a marker for that call as DE is for
   * the sender's own (CQ WW 2012: a caller heard once in a runner's
   * exchange never reached 0.85, CW Skimmer spots such callers). */
  static gint exch_on = -1;
  if (G_UNLIKELY(exch_on < 0)) {
    const char *e = g_getenv("SKIM_CALL_EXCH");
    exch_on = e && e[0] && strcmp(e, "0") != 0;
  }
  if (exch_on && x->prev_valid && x->prev_tok[0] &&
      (g_str_has_prefix(tok, "5NN") || g_str_has_prefix(tok, "599"))) {
    for (guint i = 0; i < x->ncand; i++) {
      if (strcmp(x->cand[i].call, x->prev_tok) == 0) {
        x->cand[i].exch = TRUE;
        break;
      }
    }
  }

  const gboolean valid = call_ok(tok) && strlen(tok) < CALL_MAX;
  const gboolean de_now = x->de_pending > 0;
  gboolean cq_now = x->cq_recent <= CQ_WINDOW;
  if (cq_now && valid && cqnamed_on()) {
    if (!x->cq_named[0]) {
      g_strlcpy(x->cq_named, tok, sizeof(x->cq_named));
    } else if (!same_station(tok, x->cq_named)) {
      cq_now = FALSE;                          /* an answer, not the caller */
    }
  }
  if (x->tu_win) {
    if (cq_now && valid) { g_strlcpy(x->tu_call, tok, sizeof(x->tu_call)); }
    if (!cq_now) { x->tu_win = FALSE; }
  }

  /* Join hypothesis — the sloppy-fist fix: an operator who stretches an
   * inter-letter gap splits their call across two tokens ("EA3I XQ" for
   * EA3IXQ, live-caught 2026-07-15). Try gluing the previous token on:
   * accept when the JOIN is a structurally valid call and it explains
   * something the parts do not (a dictionary hit, or a fragment that is no
   * call by itself). Repetition then outscores the torn variants, and the
   * station table's clip fold retires them. Two FRAGMENTS are a different
   * matter — they may be the head of a longer torn call, so that join
   * belongs to the run (above), unless the dictionary knows it or an over
   * break sits between the two (no run crosses one). */
  const gboolean stop = join_stop_word(tok);
  if (x->prev_tok[0] && !join_stop_word(x->prev_tok) && !stop) {
    char join[CALL_MAX];
    if (strlen(x->prev_tok) + strlen(tok) < CALL_MAX) {
      g_snprintf(join, sizeof(join), "%s%s", x->prev_tok, tok);
      const gboolean known = dict_has(join);
      if (call_ok(join) &&
          (known || valid != x->prev_valid || x->prev_gap)) {
        cand_add(x, join, 2, x->prev_de || de_now, x->prev_cq || cq_now);
        if (!valid && !x->prev_valid) {
          g_strlcpy(x->run_hit, join, sizeof(x->run_hit));
        }
      }
    }
  }
  /* The over-break mark arrives GLUED to a character the decoder committed
   * together with it ("NU·", "R·"): for the run that is the bare token,
   * then the mark. */
  const gboolean de_glued = !valid && strlen(tok) >= 5 && tok[0] == 'D' &&
                            tok[1] == 'E' && call_ok(tok + 2);
  char  bare[CALL_MAX];
  gsize bl = strlen(tok);
  const gboolean marked = bl > 2 && strcmp(tok + bl - 2, "\xC2\xB7") == 0;
  g_strlcpy(bare, tok, sizeof(bare));
  if (marked) { bare[bl - 2] = '\0'; }
  if (stop || valid || de_glued || run_edge_token(bare) ||
      (marked && (join_stop_word(bare) || call_ok(bare)))) {
    run_close(x, marked ? '\0' : lone_stop_letter(tok));   /* an edge    */
    run_clear(x);
    if (!marked) { x->run_lead = lone_stop_letter(tok); }
  } else {
    run_take(x, bare, de_now, cq_now);
    if (marked) {
      run_close(x, 0);
      run_clear(x);
    }
  }

  /* DE-strip — the other half of the degenerate-fist fix: the gap between
   * DE and the call collapses too and the marker arrives GLUED on
   * ("DEEA1EYL", live-caught 2026-07-16). Strictly a fallback: fires only
   * when the whole token is NOT a valid call itself (a real DE1ABC stays
   * whole, and so does every cleanly keyed token) and the remainder
   * validates; the call inherits the full DE marker, exactly as if the gap
   * had been keyed. */
  if (de_glued) {
    cand_add(x, tok + 2, 1, TRUE, cq_now);
    g_strlcpy(x->prev_tok, tok + 2, sizeof(x->prev_tok));
    x->prev_valid = TRUE;
    x->prev_de    = TRUE;
    x->prev_cq    = cq_now;
    x->prev_gap   = FALSE;
    x->de_pending = 0;
    return;
  }

  g_strlcpy(x->prev_tok, tok, sizeof(x->prev_tok));
  x->prev_valid = valid;
  x->prev_de    = de_now;
  x->prev_cq    = cq_now;
  x->prev_gap   = FALSE;

  if (!valid) {
    /* A garbled token between DE and the call must not eat the marker
     * ("DE R OK1BR") — but the marker does not live forever either. */
    if (x->de_pending > 0) { x->de_pending--; }
    return;
  }

  cand_add(x, tok, 1, de_now, cq_now);
  x->de_pending = 0;
  if (nameexch_on()) {
    g_strlcpy(x->ex_call, tok, sizeof(x->ex_call));
    x->ex_state = 1;
    x->ex_greet = FALSE;
  }
}

/* SKIM_CALL_DESPACE=1 — the torn run, the fused run's mirror. A fist whose
 * character gaps stretch to a word gap's length comes out with spaces
 * INSIDE the call: "CQ CQ CQ D E G 0WD T G 0WD T G 0WD T P SE K", "Y O4 BE
 * X Y O4 BE X" (live recordings 2026-10-15/16: 15 % of the stations CW
 * Skimmer spotted and L missed). At the over break the over is read once
 * more with its spaces dropped, the fused-run rule applied after every
 * calling or sender marker in it: a call repeating back to back becomes a
 * candidate — unless the over already held it as a token of its own,
 * which the plain path has counted. */
static gboolean despace_on(void) {
  static gint on = -1;
  if (G_UNLIKELY(on < 0)) {
    const char *e = g_getenv("SKIM_CALL_DESPACE");  /* on since v0.6.0   */
    on = !(e && e[0]) || strcmp(e, "0") != 0;
  }
  return on;
}

#define OVER_MAX 240                           /* bytes of an over kept      */

static void despace_scan(SkimCallsignExtractor *x) {
  const char *s = x->over->str;
  const gsize n = x->over->len;
  for (gsize i = 0; i + 5 < n;) {
    if (strncmp(s + i, "CQ", 2) != 0 && strncmp(s + i, "DE", 2) != 0 &&
        strncmp(s + i, "TEST", 4) != 0) {
      i++;
      continue;
    }
    gboolean cq = FALSE, de = FALSE;
    const gsize h = fused_markers(s + i, &cq, &de);
    char call[CALL_MAX];
    guint reps = 0;
    const gsize l = fused_repeat(s + i + h, n - i - h, call, &reps);
    if (!l) {
      i += MAX(h, (gsize)1);
      continue;
    }
    char key[CALL_MAX + 2];
    g_snprintf(key, sizeof(key), " %s ", call);
    if (!strstr(x->over_toks->str, key)) {
      if (G_UNLIKELY(g_getenv("SKIM_DESPACE_DEBUG"))) {
        g_printerr("despace: %s x%u%s%s\n", call, reps, cq ? " cq" : "", de ? " de" : "");
      }
      for (guint k = 0; k < MIN(reps, 3u); k++) { cand_add(x, call, 2, de, cq); }
      g_string_append(x->over_toks, key + 1);   /* once per over            */
    }
    i += h + l * reps;
  }
  g_string_set_size(x->over, 0);
  g_string_assign(x->over_toks, " ");
}

/* Keep the over's text (spaces dropped) and its tokens; scan at the break. */
static void despace_note(SkimCallsignExtractor *x, const char *tok) {
  const char *mark = strstr(tok, "\xC2\xB7");
  const gsize n = mark ? (gsize)(mark - tok) : strlen(tok);
  if (n) {
    g_string_append_len(x->over, tok, n);
    g_string_append_len(x->over_toks, tok, n);
    g_string_append_c(x->over_toks, ' ');
  }
  if (mark || x->over->len > OVER_MAX) { despace_scan(x); }
}

void skim_callsign_extractor_feed(SkimCallsignExtractor *x, const char *text) {
  for (const char *p = text; *p; p++) {
    const char c = *p;
    if (c == SKIM_CALLSIGN_FIX_OPEN) {         /* the decoder's correction:  */
      g_string_set_size(x->tok, 0);            /* the raw word is replaced   */
      continue;
    }
    if (c == SKIM_CALLSIGN_FIX_CLOSE)
      continue;
    if (c == ' ' || c == '\n' || c == '\t') {
      if (x->tok->len) {
        /* a glued CQ chain may run past a call's length ("CQCQCQDEON4LDL") */
        if (x->tok->len < CALL_MAX || cq_glued_head(x->tok->str) ||
            (fused_on() && x->tok->len >= 8)) {
          take_token(x, x->tok->str);
        }
        if (despace_on()) { despace_note(x, x->tok->str); }
        g_string_set_size(x->tok, 0);
      }
      continue;
    }
    g_string_append_c(x->tok, g_ascii_toupper(c));
    if (x->tok->len > (fused_on() ? FUSED_MAX : TOK_MAX)) { g_string_set_size(x->tok, 0); }
  }
}

/* The leading candidate, threshold aside (best_ex and top share it). */
static const Cand *best_pick(const SkimCallsignExtractor *x, double *score) {
  double best = 0.0;
  const Cand *bc = NULL;
  for (guint i = 0; i < x->ncand; i++) {
    /* A call glued from three or more fragments has to REPEAT before it is
     * believed: a torn fist tears every time, a garble does not — and the
     * run carries its DE/CQ markers, so a one-off would go straight out.
     * Two-token joins keep their old standing. */
    if (x->cand[i].parts > 2 && x->cand[i].count < 2)
      continue;
    double s = cand_score(x, &x->cand[i]);
    /* Tie goes to the LONGER call: a torn fragment ("EA3I") and its join
     * ("EA3IXQ") both max the score once repeated — the join is the call. */
    if (s > best ||
        (s == best && bc && strlen(x->cand[i].call) > strlen(bc->call))) {
      best = s;
      bc = &x->cand[i];
    }
  }
  *score = best;
  return bc;
}

gboolean skim_callsign_extractor_top(const SkimCallsignExtractor *x,
                                     SkimCallsignCand *out) {
  double s = 0.0;
  const Cand *c = x ? best_pick(x, &s) : NULL;
  memset(out, 0, sizeof(*out));
  if (!c || s <= 0.0)
    return FALSE;
  g_strlcpy(out->call, c->call, sizeof(out->call));
  out->score       = s;
  out->count       = c->count;
  out->parts       = c->parts;
  out->idle_tokens = x->tok_n - c->last_tok;
  out->de_marked   = c->de_marked;
  out->cq_context  = cand_calling(c);
  out->dict        = dict_has(c->call);
  out->last_us     = c->last_us;
  return TRUE;
}

void skim_callsign_extractor_set_now(SkimCallsignExtractor *x, gint64 now_us) {
  if (x) { x->now_us = now_us; }
}

gint64 skim_callsign_extractor_last_heard(const SkimCallsignExtractor *x,
                                          const char *call) {
  if (!x || !call)
    return -1;
  for (guint i = 0; i < x->ncand; i++) {
    if (strcmp(x->cand[i].call, call) == 0) { return x->cand[i].last_us; }
  }
  return -1;
}

double skim_callsign_extractor_best_ex(SkimCallsignExtractor *x,
                                       char *out, gsize out_size,
                                       gboolean *cq_context) {
  double best = 0.0;
  const Cand *bc = best_pick(x, &best);
  if (cq_context) { *cq_context = bc ? cand_calling(bc) : FALSE; }
  if (!bc || best < SKIM_CALLSIGN_SPOT_THRESHOLD) {
    if (out && out_size) { out[0] = '\0'; }
    return 0.0;
  }
  if (out && out_size) { g_strlcpy(out, bc->call, out_size); }
  return best;
}

gboolean skim_callsign_extractor_addressed(const SkimCallsignExtractor *x,
                                           const char *call) {
  if (!x || !call)
    return FALSE;
  for (guint i = 0; i < x->ncand; i++) {
    const Cand *c = &x->cand[i];
    if (strcmp(c->call, call) == 0) {
      return c->cq_context && !cand_calling(c);
    }
  }
  return FALSE;
}

guint skim_callsign_extractor_hearings(const SkimCallsignExtractor *x,
                                       const char *call) {
  if (!x || !call)
    return 0;
  for (guint i = 0; i < x->ncand; i++) {
    if (strcmp(x->cand[i].call, call) == 0) { return x->cand[i].count; }
  }
  return 0;
}

double skim_callsign_extractor_best(SkimCallsignExtractor *x,
                                    char *out, gsize out_size) {
  return skim_callsign_extractor_best_ex(x, out, out_size, NULL);
}

double skim_callsign_extract(const char *text, char *out, gsize out_size) {
  SkimCallsignExtractor *x = skim_callsign_extractor_new();
  skim_callsign_extractor_feed(x, text);
  skim_callsign_extractor_feed(x, " ");        /* flush the last token       */
  run_close(x, 0);                             /* the end of the text: an edge */
  double s = skim_callsign_extractor_best(x, out, out_size);
  skim_callsign_extractor_free(x);
  return s;
}
