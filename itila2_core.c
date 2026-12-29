/*
 * itila2_core.c: second CW decoder for A/B against itila_core.c.
 * Started 2026-09-22 as a verbatim copy; differences are intentional.
 *
 * Port of itila_cw.py (Python prototype, M8, arc-itila-decoder branch).
 * Architecture: 2-state HMM forward-backward (via fb_core.c), EM parameter
 * estimation, speed marginalization, beam-search run-length decode, 3-pass
 * callsign extraction, M8 multi-station GMM WPM detection.
 *
 * Compile:
 *   gcc -O3 -march=native -ffast-math -shared -fPIC \
 *       -o libitila.so itila_core.c fb_core.c -lm
 *
 * See itila.h for public API.
 */

#include "itila.h"
#include <math.h>
#include <string.h>
#include <stdlib.h>
#include <ctype.h>
#include <assert.h>
#include <stdio.h>
#include <pthread.h>
/* Hot loops built twice, AVX2/FMA and baseline, chosen at load time: portable builds keep
 * running on older CPUs and get the native speed on newer ones (cdub89/SparkGap#19 A4). */
#if defined(__GNUC__) && !defined(__clang__) && defined(__x86_64__) && __GNUC__ >= 12   /* target_clones arch= needs gcc 12 */
#define HOT_CLONES __attribute__((target_clones("arch=x86-64-v3", "default")))
#else
#define HOT_CLONES
#endif

/* -------------------------------------------------------------------------
 * Constants: must match itila_cw.py exactly
 * ---------------------------------------------------------------------- */
#define BAYES_RATE      200
#define N_SPEED_BINS    16
#define EM_TOL          0.01  /* em_estimate: stop when A, nm and sd move less than this of A - nm */
#define WPM_MIN         8.0
#define WPM_MAX         35.0     /* real CW is 15 to 25 WPM, never above 35 (WX7V) */
#define MIN_MARK_RUN    7        /* dit at WPM_MAX; shorter mark runs are noise */
#define MAX_ENV         16384    /* ~82 s at 200 Hz.  Was 200000, sized
                                  * for a hypothetical 16.7-min window
                                  * that nothing actually uses.  Real
                                  * callers feed windows <= SC_ENV_CAP
                                  * (15000) from itila_sc_decode_ready,
                                  * or window_sec * ITILA_BAYES_RATE
                                  * (60s * 200Hz = 12000) from
                                  * _ItilaCallProcess.  Dropping to 16384
                                  * (next power of 2 above 15000) shrinks
                                  * each ITILA handle from ~19.4 MB to
                                  * ~1.5 MB.  At 800 bins x 2 handles
                                  * that's 31 GB -> 2.4 GB of decoder
                                  * state, fits cluster=50 steady state
                                  * in the 14 GB skimmer1 RAM budget. */
#define MAX_BEAM        64       /* working beam before pruning */
#define MAX_TEXTS       32       /* final hypothesis cap */
#define MAX_SYM         8        /* max Morse symbol length + null */
#define MAX_TEXT        2048     /* max decoded text per chunk */
#define MAX_CALLS       64       /* max callsigns per chunk */
#define MAX_CALL        8        /* max callsign length + null */
#define RESULT_BUF      2048     /* output buffer, must hold MAX_TEXT */
#define GAP_FIT_MIN_GAPS    8     /* below this, use the fixed 5-unit rule */
#define GAP_FIT_ITERS       10    /* 2-means iterations in log space */
#define GAP_FIT_MIN_MEMBERS 2     /* letter/word clusters need this many gaps each */
#define GAP_FIT_LW_MIN      3.5   /* fitted boundary must be at least this many units */
#define GAP_FIT_IDLE_X      6.0   /* gaps over this multiple of the letter gap are idle time */
#define GAP_PREV_UNIT       0.2   /* the last fitted gap centres hold while the unit is within this fraction */
#define GAP_FIT_LW_SEP 1.8      /* word centre must be this far above letter centre: distinct classes */
#define UNIT_FIT_MIN_MARKS   8     /* fewer interior marks: keep the passed unit */
#define UNIT_FIT_ITERS       10    /* fixed 2-means iterations, deterministic */
#define UNIT_FIT_RATIO_MIN   2.0   /* dah/dit outside this range: not two mark classes */
#define UNIT_FIT_RATIO_MAX   6.0   /* bugs and weighted keyers send dahs up to 6 dits (KZ8R 4.6) */
#define UNIT_FIT_NOISE_FRAC  0.5   /* marks shorter than this fraction of the median are noise */
#define UNIT_FIT_SOLO_LO     0.7   /* one-cluster case: accept only if near the passed unit */
#define UNIT_FIT_SOLO_HI     1.4
#define PITCH_MIN_N          8     /* fewer element pitches: report the WPM estimate */
#define CARRY_MAX    4000   /* 20 s: longest unfinished word carried into the next window */
#define FLUSH_MARGIN 1000   /* 5 s decoded after a carried word when the signal ends */
#define GAP_ELEM_CUT  1.5   /* gaps under this many dits are element-gap candidates */
#define GAP_ELEM_MIN  0.5   /* fitted element gap must be within these many dits */
#define GAP_ELEM_MAX  1.5
#define GAP_SD_ELEM   0.45  /* log-normal spread of element, letter and word gaps */
#define GAP_SD_LETTER 0.30
#define GAP_SD_WORD   0.35
#define GAP_BRANCH    3.0   /* keep a gap class within this many nats of the best */
#define TOKEN_PRIOR   2.0   /* log bonus for a callsign-shaped token or a common word */
#define KNOWN_LEN     12    /* longest known call kept, with its NUL */
#define KNOWN_MIN_LEN 4     /* shortest known call that earns the bonus */
#define SYM_BAD       2.0   /* log penalty for a symbol that is no character */
#define SEG_RATE_MIN 300.0  /* log BF per second a keyed segment needs to be decoded: real copy
                             * >= 1500 at p10, dit noise median 91 (20m h2h 2026-10-08) */
#define GATE_SPEED_SPAN 0.20  /* segment gate scores speed bins within 20% of a window's candidates */
#define GATE_SPEED_MIN  3     /* ...and at least this many */
#define SEP_MIN      1.5    /* mark level this many noise sigmas above the noise, or no CW:
                             * EM fits noise at 0.5 to 1; no confirmed call below 1.5 (A/B 2026-09-22) */

/* Forward declaration of fb_core (fb_core.c) */
void fb_core(const double* log_B, const double* log_T, int T,
             double* log_alpha, double* log_beta, double* log_Z_out);

/* -------------------------------------------------------------------------
 * Scratch buffer types (moved here from function-local definitions for
 * use as per-handle fields in itila_state_t below).  Live mode runs
 * multiple per-RX worker threads concurrently in itila_feed; the
 * function-local statics that previously held these were shared across
 * threads and corrupted each other's beam/extraction state.  Storing
 * them per-handle eliminates that contention.
 * ---------------------------------------------------------------------- */
typedef struct { int is_mark; int dur; } run_t;

typedef struct {
    double score;
    char   sym[MAX_SYM];
    char   txt[MAX_TEXT];
} beam_state_t;

typedef struct { char call[MAX_CALL]; int count; } callsign_t;

/* -------------------------------------------------------------------------
 * Internal state
 * ---------------------------------------------------------------------- */
typedef struct {
    int    sample_rate;
    double lpf_hz;

    /* Working buffers, heap allocated in itila_create */
    double *log_B;       /* [MAX_ENV * 2] observation log-likelihoods */
    double *log_alpha;   /* [MAX_ENV * 2] forward log-probs */
    double *log_beta;    /* [MAX_ENV * 2] backward log-probs */
    double *gamma;       /* [MAX_ENV * 2] per-bin posteriors */
    double *gamma_marg;  /* [MAX_ENV * 2] marginalized posteriors */
    double *env_norm;    /* [MAX_ENV]     normalized envelope */
    int8_t *marks;       /* [MAX_ENV]     binary mark/space */

    /* Per-handle scratch, moved out of function-local statics for
     * thread-safety (root cause found 2026-04-26).  Used by
     * decode_runs_beam, extract_callsigns, itila_feed, itila_feed_online. */
    run_t        *sc_runs;          /* MAX_ENV */
    beam_state_t *sc_beamA;         /* MAX_BEAM */
    beam_state_t *sc_beamB;         /* MAX_BEAM */
    beam_state_t *sc_dedup;         /* MAX_BEAM */
    char         *sc_up;            /* MAX_TEXT , uppercase copy in extract_callsigns */
    char         (*sc_tokens)[MAX_CALL+4];  /* 256 entries, tokens in extract_callsigns */
    callsign_t   *sc_calls;         /* MAX_CALLS */
    char         (*sc_out_texts)[MAX_TEXT]; /* MAX_TEXTS entries */
    char         *sc_primary;       /* MAX_TEXT, primary_text */

    /* Envelope after the last word gap of the previous window, decoded with
     * the next one so nothing sent across a window edge is split. */
    double       *carry_env;        /* CARRY_MAX */
    int           carry_n;
    double       *feed_env;         /* MAX_ENV, carry + new window, level-normalised */
    double       *feed_raw;         /* MAX_ENV, carry + new window as received */
    double       *feed_pow;         /* MAX_ENV, the same samples' linear power; set by itila_feed_pow */
    double       *carry_pow;        /* CARRY_MAX, carried power; allocated by the first itila_feed_pow */
    const double *pow_in;           /* the new window's power during an itila_feed_pow call, else NULL */
    double        lw_units_prev;    /* last fitted letter/word boundary, in units */
    double        dit_prev, dah_prev; /* last two-class mark fit on this handle, samples */
    double        gap_l_prev, gap_w_prev, gap_unit_prev; /* last fitted letter and word gap centres, in units, and their unit in samples */

    /* Speed bins */
    double speed_bins[N_SPEED_BINS];
    double log_Z_bins[N_SPEED_BINS];
    double speed_post[N_SPEED_BINS];

    /* Warm-start: converged EM params from the previous itila_feed() call.
     * Stored normalized (divided by env_scale) so they survive envelope
     * scale changes between calls.  All zero = cold start. */
    double ws_wpm;
    double ws_A_norm;
    double ws_nm_norm;
    double ws_s2_norm;

    /* Online EM sufficient statistics (raw envelope units, λ-weighted).
     *
     * oss_N{0,1}: sum of per-sample responsibilities for noise/signal state.
     * oss_S{0,1}: sum of responsibility-weighted envelope values.
     * oss_Q{0,1}: sum of responsibility-weighted envelope squares.
     * oss_{nm,A,s2}: current M-step params (raw units).
     * oss_wpm: EMA of per-call wpm estimates.
     * oss_init: 0 = first call (cold-start needed).
     */
    double oss_N0, oss_S0, oss_Q0;
    double oss_N1, oss_S1, oss_Q1;
    double oss_nm, oss_A, oss_s2;
    double oss_wpm;
    int    oss_init;

    /* Output */
    char result_buf[RESULT_BUF];
    double last_wpm;          /* WPM from most recent successful decode */
    double pitch_wpm;         /* WPM from mark + element gap pitch, 0 if too few */
    double last_mark_pow;     /* itila_feed_pow: mean key-down power of the last decoded window, NAN if none */
    double word_pow[64];      /* itila_feed_pow: mean key-down power of each word of the last window (marks
                                 between word gaps), NAN for a word too short to measure */
    int    n_word_pow;
    double last_timing_cost;  /* ggmorse-inspired confidence score: sum of
                               * squared deviations from canonical Morse
                               * timing on the most recent decode's run list.
                               * Lower = cleaner timing. 999.0 if no decode.
                               * Validated 2026-05-14 against B1_seg2: real
                               * calls peak at cost ~15, garbage timing-frag
                               * decodes (3-char SCP collisions, M5M class)
                               * cluster median 19 / p75 36. Recommended
                               * production gate: emit only if cost <= 30. */
    int     per_over;          /* Live Monitor (itila2_set_monitor): mark and gap fits per over */
    char   *words;             /* monitor: words heard in this QSO, "\nW1\nW2\n", for the token prior */
    double  words_bonus;
} itila_state_t;

/* -------------------------------------------------------------------------
 * Math helpers
 * ---------------------------------------------------------------------- */
static inline double logaddexp(double a, double b) {
    if (a > b) {
        double d = b - a;
        return a + (d < -40.0 ? 0.0 : log1p(exp(d)));
    } else {
        double d = a - b;
        return b + (d < -40.0 ? 0.0 : log1p(exp(d)));
    }
}

static inline double log_normal(double x, double mu, double var) {
    return -0.5 * ((x - mu) * (x - mu) / var + log(2.0 * M_PI * var));
}

/* Percentile of array (modifies a scratch copy) */
static int cmp_double(const void *a, const void *b) {
    double x = *(const double*)a, y = *(const double*)b;
    return (x > y) - (x < y);
}

/* The k-th smallest of a[0..n-1] (0-based), a reordered so a[k] holds it, a[0..k-1] <= a[k] <= a[k+1..]:
 * the element a full sort would put at k (quickselect, median of three). */
static double select_kth(double *a, int n, int k) {
    int lo = 0, hi = n - 1;
    while (hi > lo) {
        int mid = lo + (hi - lo) / 2;
        if (a[mid] < a[lo]) { double t = a[mid]; a[mid] = a[lo]; a[lo] = t; }
        if (a[hi] < a[lo])  { double t = a[hi];  a[hi]  = a[lo]; a[lo] = t; }
        if (a[hi] < a[mid]) { double t = a[hi];  a[hi]  = a[mid]; a[mid] = t; }
        double piv = a[mid];
        int i = lo, j = hi;
        while (i <= j) {
            while (a[i] < piv) i++;
            while (a[j] > piv) j--;
            if (i <= j) { double t = a[i]; a[i] = a[j]; a[j] = t; i++; j--; }
        }
        if (k <= j) hi = j;
        else if (k >= i) lo = i;
        else break;
    }
    return a[k];
}

/* pct-th percentile with linear interpolation between ranks lo and lo + 1, as numpy's default.
 * Needs only those two order statistics, so it selects instead of sorting (same two values,
 * same arithmetic: the result is bit-identical to sorting first). */
static double percentile(const double *arr, int n, double pct, double *scratch) {
    memcpy(scratch, arr, n * sizeof(double));
    double idx = pct / 100.0 * (n - 1);
    int lo = (int)idx;
    int hi = lo + 1 < n ? lo + 1 : lo;
    double frac = idx - lo;
    double v_lo = select_kth(scratch, n, lo);
    double v_hi = v_lo;
    if (hi != lo) {                       /* the smallest value above rank lo */
        v_hi = scratch[lo + 1];
        for (int i = lo + 2; i < n; i++) if (scratch[i] < v_hi) v_hi = scratch[i];
    }
    return v_lo * (1.0 - frac) + v_hi * frac;
}

/* -------------------------------------------------------------------------
 * Morse table
 * ---------------------------------------------------------------------- */
typedef struct { const char *pat; char ch; } morse_entry_t;

static const morse_entry_t MORSE_TABLE[] = {
    {".-",   'A'}, {"-...", 'B'}, {"-.-.", 'C'}, {"-..",  'D'}, {".",    'E'},
    {"..-.", 'F'}, {"--.",  'G'}, {"....", 'H'}, {"..",   'I'}, {".---", 'J'},
    {"-.-",  'K'}, {".-..", 'L'}, {"--",   'M'}, {"-.",   'N'}, {"---",  'O'},
    {".--.", 'P'}, {"--.-", 'Q'}, {".-.",  'R'}, {"...",  'S'}, {"-",    'T'},
    {"..-",  'U'}, {"...-", 'V'}, {".--",  'W'}, {"-..-", 'X'}, {"-.--", 'Y'},
    {"--..", 'Z'},
    {"-----",'0'}, {".----",'1'}, {"..---",'2'}, {"...--",'3'}, {"....-",'4'},
    {".....", '5'},{"-....","6"[0]},{"--...","7"[0]},{"---..","8"[0]},{"----.","9"[0]},
    {"..--..","?"[0]}, {".-.-.-","."[0]}, {"--..--",","[0]},
    {"-..-.","/"[0]}, {"-....-","-"[0]},
    {"-...-", '='}, {".-.-.", '<'}, {"...-.-", '>'}, {".-...", '&'},   /* BT, AR, SK, AS */
    {NULL, 0}
};

static char morse_lookup(const char *sym) {
    for (int i = 0; MORSE_TABLE[i].pat; i++)
        if (strcmp(sym, MORSE_TABLE[i].pat) == 0)
            return MORSE_TABLE[i].ch;
    return '?';
}

/* Append sym's character to txt (length tl); prosigns AR, SK and AS print as letters. */
static int append_sym(char *txt, int tl, const char *sym) {
    char ch = morse_lookup(sym);
    const char *out = ch == '<' ? "AR" : ch == '>' ? "SK" : ch == '&' ? "AS" : NULL;
    if (!out) {
        if (tl < MAX_TEXT-1) txt[tl++] = ch;
    } else {
        for (; *out && tl < MAX_TEXT-1; out++) txt[tl++] = *out;
    }
    txt[tl] = '\0';
    return tl;
}

/* -------------------------------------------------------------------------
 * unit_samples and transition_probs, match Python exactly
 * ---------------------------------------------------------------------- */
static double unit_samples(double wpm) {
    double u = 240.0 / wpm;  /* = 1200/wpm * BAYES_RATE/1000 */
    return u < 1.0 ? 1.0 : u;
}

static void transition_probs(double wpm, double *p01, double *p10) {
    double d = unit_samples(wpm);
    double pm2s = 1.0 / (2.0 * d);
    double ps2m = 1.0 / (2.5 * d);
    if (pm2s < 1e-6) pm2s = 1e-6;
    if (pm2s > 0.5) pm2s = 0.5;
    if (ps2m < 1e-6) ps2m = 1e-6;
    if (ps2m > 0.5) ps2m = 0.5;
    *p01 = ps2m;
    *p10 = pm2s;
}

/* -------------------------------------------------------------------------
 * forward_backward_fast: scaled forward-backward in the linear domain, the same model
 * as fb_core without exp/log1p in the recursions (cdub89/SparkGap#19 A1).
 * B_t = exp(log_B_t - m_t), m_t the row max; log_Z = sum log c_t + sum m_t.
 * log_alpha holds the normalized alpha and log_beta the scale c_t.
 * ---------------------------------------------------------------------- */
HOT_CLONES static double forward_backward_fast(
    itila_state_t *st,
    const double *env, int T,
    double wpm, double A, double noise_mean, double sigma2_obs,
    double *gamma_out,   /* [T*2] output, row-major */
    int want_log_z)      /* 0: the caller ignores the log-likelihood, so its logs are skipped */
{
    double p01, p10;
    transition_probs(wpm, &p01, &p10);
    const double a00 = 1.0 - p01 + 1e-300, a01 = p01 + 1e-300;
    const double a10 = p10 + 1e-300,       a11 = 1.0 - p10 + 1e-300;

    double log_norm = -0.5 * log(2.0 * M_PI * sigma2_obs);
    double inv2s = 0.5 / sigma2_obs;
    double *B = st->log_B, *al = st->log_alpha, *c = st->log_beta;
    double sum_m = 0.0;
    for (int t = 0; t < T; t++) {
        double d0 = env[t] - noise_mean, d1 = env[t] - A;
        double lb0 = log_norm - d0 * d0 * inv2s, lb1 = log_norm - d1 * d1 * inv2s;
        double m = lb0 > lb1 ? lb0 : lb1;
        sum_m += m;
        B[t*2+0] = exp(lb0 - m);
        B[t*2+1] = exp(lb1 - m);
    }

    double x0 = 0.5 * B[0], x1 = 0.5 * B[1], s0 = x0 + x1;
    double log_c = log(s0);
    al[0] = x0 / s0; al[1] = x1 / s0; c[0] = s0;
    for (int t = 1; t < T; t++) {
        double p0 = al[(t-1)*2], p1 = al[(t-1)*2+1];
        x0 = (p0 * a00 + p1 * a10) * B[t*2];
        x1 = (p0 * a01 + p1 * a11) * B[t*2+1];
        s0 = x0 + x1;
        al[t*2] = x0 / s0; al[t*2+1] = x1 / s0; c[t] = s0;
        if (want_log_z) log_c += log(s0);
    }

    double b0 = 1.0, b1 = 1.0;
    gamma_out[(T-1)*2] = al[(T-1)*2]; gamma_out[(T-1)*2+1] = al[(T-1)*2+1];
    for (int t = T - 2; t >= 0; t--) {
        double e0 = B[(t+1)*2] * b0, e1 = B[(t+1)*2+1] * b1;
        b0 = (a00 * e0 + a01 * e1) / c[t+1];
        b1 = (a10 * e0 + a11 * e1) / c[t+1];
        double g0 = al[t*2] * b0, g1 = al[t*2+1] * b1, gs = g0 + g1;
        gamma_out[t*2] = g0 / gs; gamma_out[t*2+1] = g1 / gs;
    }
    return log_c + sum_m;
}

/* -------------------------------------------------------------------------
 * forward_log_z_bins: forward_backward_fast's log-likelihood alone, for several speed bins at
 * once. The backward pass only gives the posterior, so a caller that needs log Z (decode_marginal's
 * speed weights, gate_segments) skips it. The emissions do not depend on speed, so they are
 * computed once; the bins' recursions then run side by side, each the same arithmetic as
 * forward_backward_fast's forward pass.
 * ---------------------------------------------------------------------- */
HOT_CLONES static void forward_log_z_bins(
    itila_state_t *st,
    const double *env, int T,
    const int *bins, int nb,
    double A, double noise_mean, double sigma2_obs,
    double *lz_out)   /* [nb] */
{
    double a00[N_SPEED_BINS], a01[N_SPEED_BINS], a10[N_SPEED_BINS], a11[N_SPEED_BINS];
    double p0[N_SPEED_BINS], p1[N_SPEED_BINS], lc[N_SPEED_BINS];
    for (int k = 0; k < nb; k++) {
        double p01, p10;
        transition_probs(st->speed_bins[bins[k]], &p01, &p10);
        a00[k] = 1.0 - p01 + 1e-300; a01[k] = p01 + 1e-300;
        a10[k] = p10 + 1e-300;       a11[k] = 1.0 - p10 + 1e-300;
    }

    double log_norm = -0.5 * log(2.0 * M_PI * sigma2_obs);
    double inv2s = 0.5 / sigma2_obs;
    double *B = st->log_B;
    double sum_m = 0.0;
    for (int t = 0; t < T; t++) {
        double d0 = env[t] - noise_mean, d1 = env[t] - A;
        double lb0 = log_norm - d0 * d0 * inv2s, lb1 = log_norm - d1 * d1 * inv2s;
        double m = lb0 > lb1 ? lb0 : lb1;
        sum_m += m;
        B[t*2+0] = exp(lb0 - m);
        B[t*2+1] = exp(lb1 - m);
    }

    double x0 = 0.5 * B[0], x1 = 0.5 * B[1], s0 = x0 + x1;
    for (int k = 0; k < nb; k++) { lc[k] = log(s0); p0[k] = x0 / s0; p1[k] = x1 / s0; }
    for (int t = 1; t < T; t++) {
        double b0 = B[t*2], b1 = B[t*2+1];
        for (int k = 0; k < nb; k++) {
            double y0 = (p0[k] * a00[k] + p1[k] * a10[k]) * b0;
            double y1 = (p0[k] * a01[k] + p1[k] * a11[k]) * b1;
            double s = y0 + y1;
            p0[k] = y0 / s; p1[k] = y1 / s;
            lc[k] += log(s);
        }
    }
    for (int k = 0; k < nb; k++) lz_out[k] = lc[k] + sum_m;
}

/* -------------------------------------------------------------------------
 * estimate_wpm_from_gamma: GMM dit-component estimation
 *
 * Fits a 2-component Gaussian mixture to log mark-run durations.
 * The lower-mean component is the dit cluster; WPM = 240 / exp(mu_dit).
 * Falls back to P25 if insufficient runs or GMM doesn't converge.
 * ---------------------------------------------------------------------- */
static double estimate_wpm_from_gamma(const double *gamma, int T) {
    /* Extract mark runs */
    double runs[8192]; int n_runs = 0;
    int val = gamma[1] > 0.5 ? 1 : 0, cnt = 1;
    for (int i = 1; i < T; i++) {
        int v = gamma[i*2+1] > 0.5 ? 1 : 0;
        if (v == val) { cnt++; }
        else {
            if (val == 1 && cnt >= MIN_MARK_RUN && n_runs < 8192)
                runs[n_runs++] = log((double)cnt + 0.5);
            val = v; cnt = 1;
        }
    }
    if (val == 1 && cnt >= MIN_MARK_RUN && n_runs < 8192)
        runs[n_runs++] = log((double)cnt + 0.5);
    if (n_runs < 5) return -1.0;

    /* K=1 mean and variance */
    double mu1 = 0.0;
    for (int i = 0; i < n_runs; i++) mu1 += runs[i];
    mu1 /= n_runs;
    double var1 = 0.0;
    for (int i = 0; i < n_runs; i++) { double d = runs[i]-mu1; var1 += d*d; }
    var1 = var1/n_runs + 1e-6;

    /* Check if there's enough spread for bimodality (dit vs dah) */
    double sorted[8192];
    memcpy(sorted, runs, n_runs * sizeof(double));
    qsort(sorted, n_runs, sizeof(double), cmp_double);
    double q25 = sorted[(int)(0.25*(n_runs-1))];
    double q75 = sorted[(int)(0.75*(n_runs-1))];

    if (q75 - q25 < 0.3 || n_runs < 15) {
        /* Unimodal (single station), P25 targets the dit cluster naturally */
        double dit_samples = exp(sorted[(int)(0.25*(n_runs-1))]);
        if (dit_samples < 1.0) return -1.0;
        double wpm = 240.0 / dit_samples;
        if (wpm < WPM_MIN) wpm = WPM_MIN;
        if (wpm > WPM_MAX) return -1.0;
        return wpm;
    }

    /* K=2 EM in log-space: separate dit and dah clusters */
    double mu[2] = {q25, q75};
    double vr[2] = {var1*0.5, var1*0.5};
    double pi[2] = {0.5, 0.5};
    double g0[8192];

    for (int iter = 0; iter < 20; iter++) {
        for (int i = 0; i < n_runs; i++) {
            double lr0 = log(pi[0]+1e-300) - 0.5*(runs[i]-mu[0])*(runs[i]-mu[0])/vr[0] - 0.5*log(2*M_PI*vr[0]);
            double lr1 = log(pi[1]+1e-300) - 0.5*(runs[i]-mu[1])*(runs[i]-mu[1])/vr[1] - 0.5*log(2*M_PI*vr[1]);
            double lZ  = lr0 > lr1 ? lr0 + log(1+exp(lr1-lr0)) : lr1 + log(1+exp(lr0-lr1));
            g0[i] = exp(lr0 - lZ);
        }
        double N0=1e-10, N1=1e-10, s0=0, s1=0;
        for (int i=0;i<n_runs;i++){N0+=g0[i];N1+=(1-g0[i]);s0+=g0[i]*runs[i];s1+=(1-g0[i])*runs[i];}
        pi[0]=N0/n_runs; pi[1]=N1/n_runs;
        mu[0]=s0/N0; mu[1]=s1/N1;
        double v0=1e-6,v1=1e-6;
        for(int i=0;i<n_runs;i++){
            double d0=runs[i]-mu[0],d1=runs[i]-mu[1];
            v0+=g0[i]*d0*d0; v1+=(1-g0[i])*d1*d1;
        }
        vr[0]=v0/N0; vr[1]=v1/N1;
    }

    /* Dit component is the one with the smaller mean (shorter runs) */
    double mu_dit = mu[0] < mu[1] ? mu[0] : mu[1];
    double dit_samples = exp(mu_dit);
    if (dit_samples < 1.0) return -1.0;
    double wpm = 240.0 / dit_samples;
    if (wpm < WPM_MIN) wpm = WPM_MIN;
    if (wpm > WPM_MAX) return -1.0;
    return wpm;
}

/* -------------------------------------------------------------------------
 * em_estimate: two-phase EM for A, noise_mean, sigma2_obs, wpm
 * ---------------------------------------------------------------------- */
HOT_CLONES static void em_estimate(
    itila_state_t *st,
    const double *env_raw, int T,
    double wpm_seed,   /* initial WPM; 0 = use default 25 */
    double *A_out, double *noise_mean_out, double *sigma2_out, double *wpm_out)
{
    /* Normalize to [0,1] via p99 */
    double env_scale = percentile(env_raw, T, 99.0, st->env_norm);
    if (env_scale < 1e-30) {
        *A_out = 0.0; *noise_mean_out = 0.0;
        *sigma2_out = 1.0; *wpm_out = 25.0;
        return;
    }
    double *env = st->env_norm;
    for (int i = 0; i < T; i++) env[i] = env_raw[i] / env_scale;

    /* Initialize, warm-start if valid params passed, else use percentile heuristics */
    double nm, A, s2, wpm;
    int half;

    if (wpm_seed > 0.0 && st->ws_A_norm > 0.0 && st->ws_nm_norm > 0.0) {
        /* Warm start: rescale stored normalized params to current envelope scale */
        nm  = st->ws_nm_norm;
        A   = st->ws_A_norm;
        s2  = st->ws_s2_norm;
        wpm = wpm_seed;
        /* All 10 iterations on warm WPM, no need for phase-1 cold search */
        half = 0;
    } else {
        /* Cold start: percentile initialization */
        nm = percentile(env, T, 30.0, st->gamma);  /* scratch: gamma buf */
        double p95 = percentile(env, T, 95.0, st->gamma);
        double p5  = percentile(env, T, 5.0,  st->gamma);
        double p40 = percentile(env, T, 40.0, st->gamma);

        double var_lo = 0.0; int nlo = 0;
        for (int i = 0; i < T; i++)
            if (env[i] < p40) { var_lo += (env[i]-nm)*(env[i]-nm); nlo++; }
        if (nlo > 2) var_lo /= nlo; else var_lo = 0.0;

        double env_spread = p95 - p5;
        s2 = var_lo;
        double floor1 = (env_spread * 0.15) * (env_spread * 0.15);
        if (s2 < floor1) s2 = floor1;
        if (s2 < 1e-6)   s2 = 1e-6;

        double thresh = nm + 3.0 * sqrt(s2);
        A = 0.0; int nhi = 0;
        for (int i = 0; i < T; i++) if (env[i] > thresh) { A += env[i]; nhi++; }
        if (nhi > 10) A /= nhi; else A = p95;

        wpm = 25.0;
        half = 5;
    }

    /* EM stops once A, nm and the noise sd together move less than EM_TOL of the separation A - nm
     * in one step (the sd too: a slow fit of a weak window would otherwise stop early):
     * warm-started from the bin's last window it has usually settled in two or three of the 10. */
    const double em_tol = EM_TOL;
    /* One EM step: update A, nm, s2 given current wpm */
    #define EM_STEP(wpm_val, n_iter)  do { \
        for (int _iter = 0; _iter < (n_iter); _iter++) { \
            forward_backward_fast(st, env, T, wpm_val, A, nm, s2, st->gamma, 0); \
            double dm = 1e-10, ds = 1e-10, sA = 0, snm = 0; \
            for (int _i = 0; _i < T; _i++) { \
                double gm = st->gamma[_i*2+1], gs = st->gamma[_i*2+0]; \
                dm += gm; ds += gs; sA += gm*env[_i]; snm += gs*env[_i]; \
            } \
            double A_new = sA/dm; double nm_new = snm/ds; \
            if (A_new < nm_new + 1e-10) A_new = nm_new + 1e-10; \
            double vm = 0, vs = 0; \
            for (int _i = 0; _i < T; _i++) { \
                double gm = st->gamma[_i*2+1], gs = st->gamma[_i*2+0]; \
                double da = env[_i]-A_new, dn = env[_i]-nm_new; \
                vm += gm*da*da; vs += gs*dn*dn; \
            } \
            double _sd_old = sqrt(s2); \
            s2 = (vm/dm + vs/ds) / 2.0; \
            if (s2 < 1e-20) s2 = 1e-20; \
            double _sep = A_new - nm_new, _moved = fabs(A_new - A) + fabs(nm_new - nm) \
                                                   + fabs(sqrt(s2) - _sd_old); \
            A = A_new; nm = nm_new; \
            if (em_tol > 0.0 && _sep > 0.0 && _moved < em_tol * _sep) break; \
        } \
        forward_backward_fast(st, env, T, wpm_val, A, nm, s2, st->gamma, 0); \
    } while(0)

    EM_STEP(wpm, half);

    /* Phase 2: re-estimate WPM from gamma (always, even warm start refines it) */
    double wpm_new = estimate_wpm_from_gamma(st->gamma, T);
    if (wpm_new > 0.0) wpm = wpm_new;
    EM_STEP(wpm, 10 - half);

    #undef EM_STEP

    /* Post-hoc sharpening: one extra FB pass with per-state variances
     * for sharper mark/space boundaries at decode time. Does NOT feed
     * back into EM, parameters (A, nm, wpm) are already converged. */
    {
        double dm = 1e-10, ds = 1e-10, vs_post = 0, vm_post = 0;
        for (int i = 0; i < T; i++) {
            double gm = st->gamma[i*2+1], gs = st->gamma[i*2+0];
            dm += gm; ds += gs;
            vm_post += gm * (env[i]-A)*(env[i]-A);
            vs_post += gs * (env[i]-nm)*(env[i]-nm);
        }
        double s2s = vs_post / ds, s2m = vm_post / dm;
        if (s2s < 0.1 * s2) s2s = 0.1 * s2;  /* floor prevents collapse */
        if (s2m < 0.1 * s2) s2m = 0.1 * s2;
        /* Shared normalization (geometric mean) with separate exponents */
        double s2_norm = sqrt(s2s * s2m);
        double ln_norm = -0.5 * log(2.0 * M_PI * s2_norm);
        for (int t = 0; t < T; t++) {
            st->log_B[t*2+0] = ln_norm - 0.5*(env[t]-nm)*(env[t]-nm)/s2s;
            st->log_B[t*2+1] = ln_norm - 0.5*(env[t]-A)*(env[t]-A)/s2m;
        }
        double p01, p10;
        transition_probs(wpm, &p01, &p10);
        double log_T[4] = {
            log(1.0-p01+1e-300), log(p01+1e-300),
            log(p10+1e-300),     log(1.0-p10+1e-300)
        };
        double log_Z_post;
        fb_core(st->log_B, log_T, T, st->log_alpha, st->log_beta, &log_Z_post);
        for (int t = 0; t < T; t++) {
            double lg0 = st->log_alpha[t*2+0] + st->log_beta[t*2+0];
            double lg1 = st->log_alpha[t*2+1] + st->log_beta[t*2+1];
            double lZ  = logaddexp(lg0, lg1);
            st->gamma[t*2+0] = exp(lg0 - lZ);
            st->gamma[t*2+1] = exp(lg1 - lZ);
        }
    }

    /* Save normalized params for warm-start on next call */
    st->ws_wpm    = wpm;
    st->ws_A_norm  = A;
    st->ws_nm_norm = nm;
    st->ws_s2_norm = s2;

    /* Denormalize */
    *A_out          = A  * env_scale;
    *noise_mean_out = nm * env_scale;
    *sigma2_out     = s2 * env_scale * env_scale;
    *wpm_out        = wpm;
}

/* -------------------------------------------------------------------------
 * decode_marginal: parallel FB over speed bins
 * ---------------------------------------------------------------------- */
static void decode_marginal(
    itila_state_t *st,
    const double *env, int T,
    double A, double noise_mean, double sigma2_obs)
    /* Results in st->gamma_marg[T*2], st->log_Z_bins[], st->speed_post[] */
{
    /* Pass 1: compute log_Z for each speed bin */
    int all[N_SPEED_BINS];                       /* log Z only: the forward pass, every bin at once */
    for (int b = 0; b < N_SPEED_BINS; b++) all[b] = b;
    forward_log_z_bins(st, env, T, all, N_SPEED_BINS, A, noise_mean, sigma2_obs, st->log_Z_bins);

    /* Compute speed posterior (uniform prior) */
    double lmax = st->log_Z_bins[0];
    for (int b = 1; b < N_SPEED_BINS; b++)
        if (st->log_Z_bins[b] > lmax) lmax = st->log_Z_bins[b];
    double lsum = 0.0;
    for (int b = 0; b < N_SPEED_BINS; b++)
        lsum += exp(st->log_Z_bins[b] - lmax);
    double log_norm_sp = lmax + log(lsum);
    for (int b = 0; b < N_SPEED_BINS; b++)
        st->speed_post[b] = exp(st->log_Z_bins[b] - log_norm_sp);

    /* Pass 2: accumulate weighted gamma_marg */
    memset(st->gamma_marg, 0, T * 2 * sizeof(double));
    for (int b = 0; b < N_SPEED_BINS; b++) {
        double w = st->speed_post[b];
        if (w < 1e-10) continue;
        forward_backward_fast(st, env, T, st->speed_bins[b],
                               A, noise_mean, sigma2_obs, st->gamma, 0);
        for (int i = 0; i < T * 2; i++)
            st->gamma_marg[i] += w * st->gamma[i];
    }
}

/* -------------------------------------------------------------------------
 * signal_evidence_ratio
 * ---------------------------------------------------------------------- */
static double signal_evidence_ratio(
    itila_state_t *st,
    const double *env, int T,
    double A, double noise_mean, double sigma2_obs)
{
    /* Noise-only log likelihood */
    double log_lik_noise = 0.0;
    double lc = -0.5 * log(2.0 * M_PI * sigma2_obs);
    for (int i = 0; i < T; i++) {
        double d = env[i] - noise_mean;
        log_lik_noise += lc - 0.5 * d * d / sigma2_obs;
    }

    /* CW model: marginalized over speed (log-mean-exp of log_Z_bins) */
    decode_marginal(st, env, T, A, noise_mean, sigma2_obs);
    double lmax = st->log_Z_bins[0];
    for (int b = 1; b < N_SPEED_BINS; b++)
        if (st->log_Z_bins[b] > lmax) lmax = st->log_Z_bins[b];
    double mean_exp = 0.0;
    for (int b = 0; b < N_SPEED_BINS; b++)
        mean_exp += exp(st->log_Z_bins[b] - lmax);
    double log_lik_cw = lmax + log(mean_exp / N_SPEED_BINS);

    return log_lik_cw - log_lik_noise;
}

/* -------------------------------------------------------------------------
 * posterior_to_marks: threshold gamma[:,1] > 0.5
 * ---------------------------------------------------------------------- */
static void posterior_to_marks(const double *gamma_marg, int T, int8_t *marks) {
    for (int i = 0; i < T; i++)
        marks[i] = gamma_marg[i*2+1] > 0.5 ? 1 : 0;
}

/* -------------------------------------------------------------------------
 * fit_mark_wpm_components: M8 multi-station GMM
 * ---------------------------------------------------------------------- */
static int fit_mark_wpm_components(
    const int8_t *marks, int T,
    double wpm_em,
    double *wpm_out, int max_wpm)  /* fills wpm_out[], returns count */
{
    /* Extract mark-run durations */
    double durs[8192]; int nd = 0;
    int val = marks[0], cnt = 1;
    for (int i = 1; i < T && nd < 8192; i++) {
        if (marks[i] == val) { cnt++; }
        else {
            if (val == 1) durs[nd++] = (double)cnt;
            val = marks[i]; cnt = 1;
        }
    }
    if (val == 1 && nd < 8192) durs[nd++] = (double)cnt;

    if (nd < 20) { wpm_out[0] = wpm_em; return 1; }

    /* Log-space */
    double x[8192];
    for (int i = 0; i < nd; i++) x[i] = log(durs[i] + 0.5);

    /* K=1 fit */
    double mu1 = 0.0;
    for (int i = 0; i < nd; i++) mu1 += x[i];
    mu1 /= nd;
    double var1 = 0.0;
    for (int i = 0; i < nd; i++) { double d = x[i]-mu1; var1 += d*d; }
    var1 = var1/nd + 1e-6;
    double ll1 = -0.5 * nd * (log(2.0*M_PI*var1) + 1.0);
    double bic1 = -2.0*ll1 + 3.0*log((double)nd);

    /* Check range for potential bimodality */
    double q25 = 0.0, q75 = 0.0;
    {
        double sx[8192]; memcpy(sx, x, nd*sizeof(double));
        qsort(sx, nd, sizeof(double), cmp_double);
        int i25 = (int)(0.25*(nd-1)), i75 = (int)(0.75*(nd-1));
        q25 = sx[i25]; q75 = sx[i75];
    }
    if (q75 - q25 < 0.3) { wpm_out[0] = wpm_em; return 1; }

    /* K=2 EM */
    double mu[2] = {q25, q75};
    double vr[2] = {var1*0.5, var1*0.5};
    double pi[2] = {0.5, 0.5};
    double gamma0[8192];

    for (int iter = 0; iter < 40; iter++) {
        /* E-step */
        for (int i = 0; i < nd; i++) {
            double lr0 = log(pi[0]+1e-300) - 0.5*(x[i]-mu[0])*(x[i]-mu[0])/vr[0] - 0.5*log(2*M_PI*vr[0]);
            double lr1 = log(pi[1]+1e-300) - 0.5*(x[i]-mu[1])*(x[i]-mu[1])/vr[1] - 0.5*log(2*M_PI*vr[1]);
            double lZ  = logaddexp(lr0, lr1);
            gamma0[i]  = exp(lr0 - lZ);
        }
        /* M-step */
        double N0=1e-10, N1=1e-10, s0=0, s1=0;
        for (int i=0;i<nd;i++){N0+=gamma0[i];N1+=(1-gamma0[i]);s0+=gamma0[i]*x[i];s1+=(1-gamma0[i])*x[i];}
        pi[0]=N0/nd; pi[1]=N1/nd;
        mu[0]=s0/N0; mu[1]=s1/N1;
        double v0=1e-6,v1=1e-6;
        for(int i=0;i<nd;i++){
            double d0=x[i]-mu[0],d1=x[i]-mu[1];
            v0+=gamma0[i]*d0*d0; v1+=(1-gamma0[i])*d1*d1;
        }
        vr[0]=v0/N0; vr[1]=v1/N1;
    }

    /* K=2 log-likelihood and BIC */
    double ll2 = 0.0;
    for (int i=0;i<nd;i++) {
        double lr0 = log(pi[0]+1e-300) - 0.5*(x[i]-mu[0])*(x[i]-mu[0])/vr[0] - 0.5*log(2*M_PI*vr[0]);
        double lr1 = log(pi[1]+1e-300) - 0.5*(x[i]-mu[1])*(x[i]-mu[1])/vr[1] - 0.5*log(2*M_PI*vr[1]);
        ll2 += logaddexp(lr0, lr1);
    }
    double bic2 = -2.0*ll2 + 5.0*log((double)nd);

    if (bic2 >= bic1 - 6.0) { wpm_out[0] = wpm_em; return 1; }

    /* Sanity: WPM separation */
    double w0 = 480.0 / exp(mu[0]), w1 = 480.0 / exp(mu[1]);
    if (w0 < WPM_MIN) w0 = WPM_MIN;
    if (w0 > WPM_MAX) w0 = WPM_MAX;
    if (w1 < WPM_MIN) w1 = WPM_MIN;
    if (w1 > WPM_MAX) w1 = WPM_MAX;
    double wlo = w0 < w1 ? w0 : w1, whi = w0 > w1 ? w0 : w1;
    if (wlo / whi > 0.7) { wpm_out[0] = wpm_em; return 1; }

    /* Reject single-station dit/dah split: mean_ratio ≈ 3 */
    double mean_ratio = exp(mu[0] > mu[1] ? mu[0]-mu[1] : mu[1]-mu[0]);
    if (mean_ratio >= 2.5 && mean_ratio <= 3.5) { wpm_out[0] = wpm_em; return 1; }

    wpm_out[0] = wlo; wpm_out[1] = whi;
    return 2 < max_wpm ? 2 : max_wpm;
}

/* -------------------------------------------------------------------------
 * compute_timing_cost: ggmorse-inspired confidence score
 *
 * Sum of squared deviations from canonical Morse timing on the run list,
 * normalised per-class.  Low cost = clean Morse timing.  High cost = noise
 * threshold-crossed and decoded to a garbled interval pattern that happens
 * to match an SCP entry (the M5M / G7D / N3T failure mode).
 *
 * Adapted (in spirit, MIT-clean reimplementation) from ggmorse.cpp:
 *   - per-mark squared deviation, normalised by class average length
 *   - per-element-gap squared deviation against 1-unit expected gap
 *   - linear (not binary +100) penalty for avg_dah/avg_dot drift outside
 *     the canonical [2.5, 3.5] window, the binary form created a wall
 *     that lumped near-misses with pure noise; linear keeps the
 *     discrimination smooth.
 *
 * Validated 2026-05-14 against B1_seg2 (40m CWT recording):
 *   in-key real calls: median cost 0.26, max 15.0 (60 WPM operator)
 *   3-char off-key (M5M class): median 18.9, p75 36
 *   gate at cost <= 30: zero in-key loss, kills 11% of garbage including
 *   most of the structural 3-char failure mode
 *
 * Params:
 *   marks[T]: binary mark/space sequence
 *   wpm    : speed estimate (drives unit_samples scaling)
 *   scratch: pre-allocated run_t array of length >= MAX_ENV
 *
 * Returns cost (double); 999.0 if insufficient structure to score.
 * ---------------------------------------------------------------------- */
static double compute_timing_cost(const int8_t *marks, int T, double wpm,
                                  run_t *scratch)
{
    if (T < 4) return 999.0;
    double unit = unit_samples(wpm);
    if (unit <= 0.0) return 999.0;

    /* Build run list (same shape decode_runs_beam builds) */
    int n_runs = 0;
    int val = marks[0], cnt = 1;
    for (int i = 1; i < T; i++) {
        int v = marks[i];
        if (v == val) { cnt++; }
        else {
            if (n_runs < MAX_ENV) {
                scratch[n_runs].is_mark = val;
                scratch[n_runs].dur     = cnt;
                n_runs++;
            }
            val = v; cnt = 1;
        }
    }
    if (n_runs < MAX_ENV) {
        scratch[n_runs].is_mark = val;
        scratch[n_runs].dur     = cnt;
        n_runs++;
    }
    if (n_runs < 5) return 999.0;

    /* Skip leading and trailing run, usually partial */
    int lo = 1, hi = n_runs - 1;

    /* Pass 1: classify marks, accumulate avg dot/dah lengths in dot units */
    int n_dots = 0, n_dahs = 0;
    double sum_dot = 0.0, sum_dah = 0.0;
    for (int i = lo; i < hi; i++) {
        if (!scratch[i].is_mark) continue;
        double norm = scratch[i].dur / unit;
        if (norm < 2.0) { n_dots++; sum_dot += norm; }
        else            { n_dahs++; sum_dah += norm; }
    }
    if (n_dots < 1 || n_dahs < 1) return 999.0;

    double avg_dot = sum_dot / n_dots;
    double avg_dah = sum_dah / n_dahs;

    /* Pass 2: cost contributions, normalising by class average */
    double cost_dots = 0.0, cost_dahs = 0.0, cost_spaces = 0.0;
    int n_spaces = 0;
    double safe_dot = (avg_dot < 0.1) ? 0.1 : avg_dot;
    double safe_dah = (avg_dah < 0.1) ? 0.1 : avg_dah;
    for (int i = lo; i < hi; i++) {
        double norm = scratch[i].dur / unit;
        if (scratch[i].is_mark) {
            if (norm < 2.0) {
                double normalised = norm / safe_dot;
                double d = normalised - 1.0;
                cost_dots += d * d;
            } else {
                double normalised = norm * 3.0 / safe_dah;
                double d = normalised - 3.0;
                cost_dahs += d * d;
            }
        } else if (norm < 8.0) {
            /* Only score gaps near the 1-unit (element) cluster.
             * 3-unit (letter) and 7-unit (word) gaps have their own role. */
            double c1 = (norm - 1.0) * (norm - 1.0);
            double c3 = (norm - 3.0) * (norm - 3.0);
            double c7 = (norm - 7.0) * (norm - 7.0);
            if (c1 <= c3 && c1 <= c7) {
                cost_spaces += c1;
                n_spaces++;
            }
        }
    }

    if (n_spaces < 1) { n_spaces = 1; cost_spaces = 100.0; }

    double cost = (cost_dots / n_dots)
                + (cost_dahs / n_dahs)
                + (cost_spaces / n_spaces);

    /* Linear ratio penalty (softened from ggmorse's binary +100).  Validated
     * 2026-05-14: original binary form parked 15% of real calls at the +100
     * wall along with 41% of garbage, destroying discrimination.  Linear
     * scale 20 keeps mild drift cheap and pure garbage expensive. */
    if (avg_dot > 0.0) {
        double ratio = avg_dah / avg_dot;
        if (ratio < 2.5)      cost += 20.0 * (2.5 - ratio);
        else if (ratio > 3.5) cost += 20.0 * (ratio - 3.5);
    }

    return cost;
}

/* -------------------------------------------------------------------------
 * decode_runs_beam: M7b score-guided beam search
 * (beam_state_t typedef hoisted to top of file, see itila_state_t)
 * ---------------------------------------------------------------------- */
/* WPM from each mark plus the element gap after it (2 units after a dit, 4 after a
 * dah).  The level decision lengthens marks and shortens gaps by the same amount,
 * so the pitch keeps the sender's speed where mark lengths alone read slow.
 * Returns 0 when fewer than PITCH_MIN_N pitches. */
static double pitch_wpm(const run_t *runs, int n_runs, double dit_dah, double elem_letter) {
    double p[2048];
    int np = 0;
    for (int i = 1; i + 2 < n_runs && np < 2048; i++) {
        if (!runs[i].is_mark || runs[i + 1].dur >= elem_letter) continue;
        p[np++] = (runs[i].dur + runs[i + 1].dur) / (runs[i].dur < dit_dah ? 2.0 : 4.0);
    }
    if (np < PITCH_MIN_N) return 0.0;
    qsort(p, np, sizeof(double), cmp_double);
    return 1.2 * BAYES_RATE / p[np / 2];
}

/* Dit length in samples fitted from this window's own mark runs.  Used only for
 * the space thresholds; the dit/dah boundary and the beam likelihoods keep the
 * unit derived from the WPM estimate.  Returns unit_in when the marks do not
 * support a fit. */
static double fit_unit(const run_t *runs, int n_runs, double unit_in, int *fitted, double *dah_out) {
    double d[2048];
    int n_marks = 0;
    for (int i = 1; i < n_runs - 1 && n_marks < 2048; i++) {
        if (!runs[i].is_mark) continue;
        d[n_marks++] = (double)runs[i].dur;
    }

    if (n_marks < UNIT_FIT_MIN_MARKS) { *fitted = 0; *dah_out = 0.0; return unit_in; }

    double sorted[2048];
    memcpy(sorted, d, n_marks * sizeof(double));
    qsort(sorted, n_marks, sizeof(double), cmp_double);
    double median = (n_marks % 2)
        ? sorted[n_marks / 2]
        : sorted[n_marks / 2 - 1];

    /* Pass 0 drops marks under half the median as noise.  When dahs outnumber
     * dits the median is a dah and that drops every dit (W1AW, 40m,
     * 2026-09-22), so pass 1, taken only when pass 0 finds no usable fit,
     * keeps every mark at least as long as the shortest legal dit.  Too few
     * survivors in pass 0 still returns unfitted, as before. */
    for (int pass = 0; pass < 2; pass++) {
        double floor_len = pass == 0 ? UNIT_FIT_NOISE_FRAC * median : unit_samples(WPM_MAX);
        if (floor_len < unit_samples(WPM_MAX)) floor_len = unit_samples(WPM_MAX);
        double x[2048];
        int n_surv = 0, n_dropped = 0;
        for (int i = 0; i < n_marks; i++) {
            if (d[i] < floor_len) { n_dropped += d[i] >= unit_samples(WPM_MAX); continue; }
            x[n_surv++] = log(d[i]);
        }
        /* When pass 0 drops a quarter or more of the marks as noise although each is at least a
         * 35 WPM dit long, they are the dits and the median is a dah (CWT N1DE: dits 7 to 8
         * samples, dahs 21, more dahs than dits): fit on every legal mark instead.  40m CWT
         * 2026-10-08: 369 of 2,318 bad fits corrected, none made worse (cdub89/SparkGap#30 NW6). */
        if (pass == 0 && n_dropped >= 2 && n_dropped * 4 >= n_marks) continue;

        if (n_surv < UNIT_FIT_MIN_MARKS) continue;

        qsort(x, n_surv, sizeof(double), cmp_double);
        double median_log = (n_surv % 2)
            ? x[n_surv / 2]
            : x[n_surv / 2 - 1];

        double c[2] = { x[(n_surv - 1) / 4], x[3 * (n_surv - 1) / 4] };
        int n[2] = { 0, 0 };
        int assign[2048];
        for (int iter = 0; iter < UNIT_FIT_ITERS; iter++) {
            n[0] = n[1] = 0;
            for (int i = 0; i < n_surv; i++) {
                double d0 = fabs(x[i] - c[0]);
                double d1 = fabs(x[i] - c[1]);
                int best = (d1 < d0) ? 1 : 0;
                assign[i] = best;
                n[best]++;
            }
            double sum[2] = { 0.0, 0.0 };
            for (int i = 0; i < n_surv; i++) sum[assign[i]] += x[i];
            for (int k = 0; k < 2; k++)
                if (n[k] > 0) c[k] = sum[k] / n[k];
        }

        int dit_idx = (c[0] <= c[1]) ? 0 : 1;
        int dah_idx = 1 - dit_idx;
        double dit = exp(c[dit_idx]);
        double dah = exp(c[dah_idx]);

        if (n[dah_idx] >= 2 && dah / dit >= UNIT_FIT_RATIO_MIN && dah / dit <= UNIT_FIT_RATIO_MAX) {
            *fitted = 1;
            *dah_out = dah;
            return dit;
        }
        if (pass == 0) {
            /* one-cluster case: accept the median only if it lands near the
             * WPM-derived unit already in hand. */
            double m = exp(median_log);
            if (m / unit_in >= UNIT_FIT_SOLO_LO && m / unit_in <= UNIT_FIT_SOLO_HI) {
                *fitted = 1; *dah_out = 0.0; return m;
            }
        }
    }
    *fitted = 0; *dah_out = 0.0; return unit_in;
}

/* Letter/word gap boundary fitted from this window's own gaps.  Returns the
 * boundary in samples, or the fixed 5-unit rule when the gaps do not support
 * a fit.  Gaps under 2 units are element gaps (the beam's rule); the rest are
 * split into letter and word classes from their own spread, so Farnsworth and
 * slow senders (letter gaps 6 to 16 units, word gaps 14 to 37, W1AW 5 and 10
 * WPM) fit as well as standard timing.  Marks and the unit are untouched. */
static double fit_letter_word_boundary(const run_t *runs, int n_runs, double unit, int *fitted) {
    double x[2048];
    int n_gaps = 0;
    for (int i = 1; i < n_runs - 1 && n_gaps < 2048; i++) {
        if (runs[i].is_mark) continue;
        double gap_units = (double)runs[i].dur / unit;
        if (gap_units < 2.0) continue;
        x[n_gaps++] = log(gap_units);
    }
    if (n_gaps < GAP_FIT_MIN_GAPS) { *fitted = 0; return 5.0 * unit; }

    /* Letter gaps outnumber word gaps; anything far above them is idle time. */
    qsort(x, n_gaps, sizeof(double), cmp_double);
    double idle = x[(n_gaps - 1) / 4] + log(GAP_FIT_IDLE_X);
    while (n_gaps > 0 && x[n_gaps - 1] > idle) n_gaps--;
    if (n_gaps < GAP_FIT_MIN_GAPS) { *fitted = 0; return 5.0 * unit; }

    double c[2] = { x[(n_gaps - 1) / 4], x[9 * (n_gaps - 1) / 10] };
    int n[2] = { 0, 0 };
    for (int iter = 0; iter < GAP_FIT_ITERS; iter++) {
        double sum[2] = { 0.0, 0.0 };
        n[0] = n[1] = 0;
        for (int i = 0; i < n_gaps; i++) {
            int k = fabs(x[i] - c[1]) < fabs(x[i] - c[0]) ? 1 : 0;
            sum[k] += x[i];
            n[k]++;
        }
        for (int k = 0; k < 2; k++)
            if (n[k] > 0) c[k] = sum[k] / n[k];
    }

    if (n[0] < GAP_FIT_MIN_MEMBERS || n[1] < GAP_FIT_MIN_MEMBERS) {
        *fitted = 0; return 5.0 * unit;
    }
    if (exp(c[1] - c[0]) < GAP_FIT_LW_SEP) { *fitted = 0; return 5.0 * unit; }
    double boundary_units = exp(0.5 * (c[0] + c[1]));
    if (boundary_units < GAP_FIT_LW_MIN) { *fitted = 0; return 5.0 * unit; }

    *fitted = 1;
    return boundary_units * unit;
}

/* The fitted boundary, or this handle's last fitted one when this window's gaps
 * do not support a fit (a short flush window, a few letters). */
static double letter_word_boundary(itila_state_t *st, const run_t *runs, int n_runs,
                                   double unit, int *fitted) {
    double b = fit_letter_word_boundary(runs, n_runs, unit, fitted);
    if (*fitted) st->lw_units_prev = b / unit;
    else if (st->lw_units_prev > 0.0) b = st->lw_units_prev * unit;
    return b;
}

/* Element gap centre: median of this window's short gaps, else the dit.  Weighted
 * keyers send element gaps well under a dit (WA8VTD: dit 11, gap 8 to 9). */
static double fit_elem_gap(const run_t *runs, int n_runs, double dit, double *scratch) {
    int ng = 0;
    for (int i = 1; i < n_runs - 1 && ng < MAX_ENV; i++)
        if (!runs[i].is_mark && runs[i].dur < GAP_ELEM_CUT * dit) scratch[ng++] = runs[i].dur;
    if (ng < GAP_FIT_MIN_GAPS) return dit;
    qsort(scratch, ng, sizeof(double), cmp_double);
    double m = scratch[(ng - 1) / 2];
    return (m >= GAP_ELEM_MIN * dit && m <= GAP_ELEM_MAX * dit) ? m : dit;
}

/* Letter and word gap centres from this window's gaps (idle time excluded).  Returns 0
 * and leaves them alone when there are too few gaps to fit. */
static int fit_gap_centres(const run_t *runs, int n_runs, double unit_sp, double *scratch,
                           double *gap_l, double *gap_w) {
    double *g = scratch;
    int ng = 0;
    for (int i = 1; i < n_runs - 1 && ng < MAX_ENV; i++)
        if (!runs[i].is_mark && runs[i].dur >= 2.0 * unit_sp) g[ng++] = runs[i].dur;
    if (ng >= GAP_FIT_MIN_GAPS) {
        qsort(g, ng, sizeof(double), cmp_double);
        double idle = g[(ng - 1) / 4] * GAP_FIT_IDLE_X;
        while (ng > 0 && g[ng - 1] > idle) ng--;
    }
    if (ng < GAP_FIT_MIN_GAPS) return 0;
    *gap_l = g[(ng - 1) * 2 / 5];
    *gap_w = fmax(*gap_l * 7.0 / 3.0, g[(ng - 1) * 9 / 10]);
    return 1;
}

/* This handle's last fitted gap centres, when the unit says it is still the same sender. */
static int prev_gap_centres(const itila_state_t *st, double unit_sp, double *gap_l, double *gap_w) {
    if (st->gap_unit_prev <= 0.0 || fabs(unit_sp / st->gap_unit_prev - 1.0) >= GAP_PREV_UNIT) return 0;
    *gap_l = st->gap_l_prev * unit_sp;
    *gap_w = st->gap_w_prev * unit_sp;
    return 1;
}

static int is_callsign(const char *s);

/* Most legal marks of the window lie within 1.5x of the given dit or dah. */
static int marks_match(const run_t *runs, int n_runs, double dit, double dah) {
    int n = 0, near = 0;
    double lim = log(1.5);
    for (int i = 1; i < n_runs - 1; i++) {
        if (!runs[i].is_mark || runs[i].dur < MIN_MARK_RUN) continue;
        double x = log((double)runs[i].dur);
        n++;
        if (fabs(x - log(dit)) < lim || fabs(x - log(dah)) < lim) near++;
    }
    return n >= 2 && near * 4 >= n * 3;
}

static double ln_ll(double x, double mu, double sd) {
    double z = (log(x) - log(mu)) / sd;
    return -0.5 * z * z;
}

static const char *COMMON_WORDS[] = {
    "CQ", "DE", "TU", "5NN", "599", "RST", "UR", "BK", "TEST", "QRZ", "AGN", "ES",
    "GM", "GA", "GE", "OP", "NAME", "QTH", "HR", "FB", "73", "NR", "TNX", "PSE", "SKCC", NULL
};

/* Known calls (itila_set_known_calls): calls heard on the air lately, e.g. spotted by other
 * skimmers. A known call closing a word earns known_bonus on top of TOKEN_PRIOR, so the beam
 * keeps a known call whole (K1VUT) instead of a callsign-shaped piece of it (K1V) followed by
 * a stray word. Unknown calls keep TOKEN_PRIOR: a new or rare call is never penalised.
 * Open-addressing hash set, read-only while decoding; a new set replaces the old one, and the
 * set before that is freed (decodes take seconds, sets change daily). */
typedef struct { char (*slot)[KNOWN_LEN]; unsigned mask; double bonus; } known_set_t;
static known_set_t *volatile g_known;
static known_set_t *g_known_prev;

static unsigned known_hash(const char *c) {
    unsigned h = 2166136261u;
    for (; *c; c++) h = (h ^ (unsigned char)*c) * 16777619u;
    return h;
}

static int known_has(const known_set_t *k, const char *c) {
    if (!k || strlen(c) >= KNOWN_LEN) return 0;
    for (unsigned i = known_hash(c) & k->mask;; i = (i + 1) & k->mask) {
        if (!k->slot[i][0]) return 0;
        if (strcmp(k->slot[i], c) == 0) return 1;
    }
}

static void known_free(known_set_t *k) { if (k) { free(k->slot); free(k); } }

/* calls: newline-separated, upper case. bonus <= 0 or n == 0 clears the set.
 * Returns the number of calls taken. Not thread-safe against itself: call from one thread. */
int itila_set_known_calls(const char *calls, int len, double bonus) {
    known_set_t *k = NULL;
    int n = 0;
    if (calls && len > 0 && bonus > 0) {
        int lines = 1;
        for (int i = 0; i < len; i++) lines += calls[i] == '\n';
        unsigned size = 1024;
        while (size < (unsigned)lines * 2) size <<= 1;
        k = (known_set_t *)calloc(1, sizeof *k);
        if (!k || !(k->slot = calloc(size, KNOWN_LEN))) { free(k); return -1; }
        k->mask = size - 1;
        k->bonus = bonus;
        for (int i = 0; i < len;) {
            int j = i;
            while (j < len && calls[j] != '\n' && calls[j] != '\r') j++;
            int w = j - i;
            if (w > 0 && w < KNOWN_LEN) {
                char c[KNOWN_LEN];
                memcpy(c, calls + i, w); c[w] = '\0';
                if (!known_has(k, c)) {
                    unsigned h = known_hash(c) & k->mask;
                    while (k->slot[h][0]) h = (h + 1) & k->mask;
                    memcpy(k->slot[h], c, w + 1);
                    n++;
                }
            }
            i = j + 1;
        }
    }
    known_free(g_known_prev);
    g_known_prev = g_known;
    __atomic_store_n(&g_known, k, __ATOMIC_RELEASE);
    return n;
}

/* Whether t is one of the monitor's words heard in this QSO (itila2_set_monitor). */
static int heard_word(const itila_state_t *st, const char *t) {
    size_t n = strlen(t);
    if (!st->words || n == 0 || n > 16) return 0;
    char w[20];
    w[0] = '\n'; memcpy(w + 1, t, n); w[n + 1] = '\n'; w[n + 2] = '\0';
    return strstr(st->words, w) != NULL;
}

/* Prior on the last token of txt: callsigns and common words are likely, and on a monitor the
 * calls and prosigns heard in this QSO more so. */
static double token_prior(const itila_state_t *st, const char *txt) {
    const char *t = strrchr(txt, ' ');
    t = t ? t + 1 : txt;
    if (!*t || strchr(t, '?')) return 0.0;
    if (heard_word(st, t)) return TOKEN_PRIOR + st->words_bonus;
    if (is_callsign(t)) {
        const known_set_t *k = __atomic_load_n(&g_known, __ATOMIC_ACQUIRE);
        /* Calls of 3 characters or fewer (1x1 special-event calls: N3F, W6T) get no bonus:
         * a strong pull toward them split longer calls apart (W6TI as W6T I). */
        return k && strlen(t) >= KNOWN_MIN_LEN && known_has(k, t) ? TOKEN_PRIOR + k->bonus : TOKEN_PRIOR;
    }
    for (int i = 0; COMMON_WORDS[i]; i++)
        if (strcmp(t, COMMON_WORDS[i]) == 0) return TOKEN_PRIOR;
    return 0.0;
}

/* Close the pending symbol of a hypothesis, with its prior. */
static void close_sym(beam_state_t *s) {
    if (!s->sym[0]) return;
    if (morse_lookup(s->sym) == '?') s->score -= SYM_BAD;
    append_sym(s->txt, strlen(s->txt), s->sym);
    s->sym[0] = '\0';
}

static void close_word(const itila_state_t *st, beam_state_t *s) {
    close_sym(s);
    int tl = strlen(s->txt);
    if (tl == 0 || s->txt[tl - 1] == ' ') return;
    s->score += token_prior(st, s->txt);
    if (tl < MAX_TEXT - 1) { s->txt[tl] = ' '; s->txt[tl + 1] = '\0'; }
}

static int beam_score_cmp(const void *a, const void *b) {
    double sa = ((const beam_state_t*)a)->score;
    double sb = ((const beam_state_t*)b)->score;
    return (sa < sb) - (sa > sb);  /* descending */
}

/* Returns number of texts written into out_texts (each MAX_TEXT chars).
 * st provides per-handle scratch buffers (sc_runs, sc_beamA, sc_beamB,
 * sc_dedup) that used to be function-local statics. */
#define DESPECKLE_UNITS 0.4   /* runs shorter than this many units (rounded) are absorbed;
                                 * rounding up instead cost 3 confirmed CWT spots */

/* A run shorter than DESPECKLE_UNITS is not an element or a gap: absorb it into
 * its neighbours, shortest first.  One linear pass per length.  Returns the new run count. */
static int despeckle_runs(run_t *runs, int n_runs, double unit) {
    int minlen = (int)(DESPECKLE_UNITS * unit + 0.5);
    for (int len = 1; len < minlen && n_runs >= 2; len++) {
        int w = 0;
        for (int i = 0; i < n_runs; i++) {
            run_t r = runs[i];
            if (r.dur == len && w > 0 && i + 1 < n_runs) {
                /* internal: previous run absorbs this one and the next */
                runs[w - 1].dur += r.dur + runs[i + 1].dur; i++; continue;
            }
            if (r.dur == len && (w == 0 || i + 1 == n_runs)) {
                /* edge: becomes part of its only neighbour */
                if (w > 0) { runs[w - 1].dur += r.dur; continue; }
                if (i + 1 < n_runs) { runs[i + 1].dur += r.dur; continue; }
            }
            if (w > 0 && runs[w - 1].is_mark == r.is_mark) runs[w - 1].dur += r.dur;
            else runs[w++] = r;
        }
        n_runs = w;
    }
    return n_runs;
}

/* Overs (Live Monitor): the runs between quiet stretches, each with its own mark and
 * gap centres.  Quiet: OVER_GAP_S with under OVER_QUIET of it key-down, as the HMM marks noise
 * blips between overs, so a clean silence is rare. */
#define OVER_GAP_S 1.5
#define OVER_QUIET 0.15
#define MAX_OVERS  32
#define OVER_MIN_MARKS 40   /* an over with fewer marks keeps the window's fits: few gaps fit badly */
typedef struct { int r0, r1; double dit_m, dah_m, gap_e, gap_l, gap_w; } over_t;

static int split_overs(const itila_state_t *st, const run_t *runs, int n_runs, over_t *ov) {
    int w = (int)(OVER_GAP_S * st->sample_rate), lim = (int)(OVER_QUIET * w);
    int bound[MAX_OVERS], nb = 0, on = 0, quiet = 0;
    int8_t key[MAX_ENV];               /* the despeckled runs as samples: HMM blips are gone */
    int T = 0;
    for (int r = 0; r < n_runs; r++)
        for (int k = 0; k < runs[r].dur && T < MAX_ENV; k++) key[T++] = (int8_t)runs[r].is_mark;
    for (int i = 0; i < T; i++) {
        on += key[i];
        if (i >= w) on -= key[i - w];
        int q = i >= w - 1 && on <= lim;
        if (q && !quiet && nb < MAX_OVERS - 1) bound[nb++] = i - w / 2;   /* mid of the first quiet span */
        quiet = q;
    }
    if (nb == 0) return 0;
    int n = 0, at = 0;
    ov[0].r0 = 0;
    for (int r = 0, b = 0; r < n_runs; at += runs[r].dur, r++)
        while (b < nb && at >= bound[b]) {
            if (r > ov[n].r0) { ov[n].r1 = r; ov[++n].r0 = r; }
            b++;
        }
    ov[n++].r1 = n_runs;
    return n;
}

static int decode_runs_beam_from(
    itila_state_t *st,
    const int8_t *marks, int T, int start,
    double wpm, double freq_khz,
    char out_texts[][MAX_TEXT], int max_out,
    double *unit_sp_out);

static int decode_runs_beam(
    itila_state_t *st,
    const int8_t *marks, int T,
    double wpm, double freq_khz,
    char out_texts[][MAX_TEXT], int max_out,
    double *unit_sp_out)
{
    return decode_runs_beam_from(st, marks, T, 0, wpm, freq_khz, out_texts, max_out, unit_sp_out);
}

/* decode_runs_beam with the fits from all of marks[0, T) and the text from the runs ending after
 * `start` only (Live Monitor: the words since the last commit, timed by the whole window). */
static int decode_runs_beam_from(
    itila_state_t *st,
    const int8_t *marks, int T, int start,
    double wpm, double freq_khz,
    char out_texts[][MAX_TEXT], int max_out,
    double *unit_sp_out)
{
    double boundary = 2.0 * unit_samples(wpm);
    double zone_lo  = boundary * 0.75;
    double zone_hi  = boundary * 1.25;
    double unit     = unit_samples(wpm);

    /* Build run list, uses st->sc_runs (per-handle, was function-local static) */
    run_t *runs = st->sc_runs;
    int n_runs = 0;
    int val = marks[0], cnt = 1;
    for (int i = 1; i < T; i++) {
        int v = marks[i];
        if (v == val) { cnt++; }
        else {
            if (n_runs < MAX_ENV) { runs[n_runs].is_mark=val; runs[n_runs].dur=cnt; n_runs++; }
            val=v; cnt=1;
        }
    }
    if (n_runs < MAX_ENV) { runs[n_runs].is_mark=val; runs[n_runs].dur=cnt; n_runs++; }

    n_runs = despeckle_runs(runs, n_runs, unit);

    int unit_fitted = 0;
    double dah_sp = 0.0;
    double unit_sp = fit_unit(runs, n_runs, unit, &unit_fitted, &dah_sp);   /* space thresholds only */
    if (unit_fitted && dah_sp > 0.0) {
        st->dit_prev = unit_sp; st->dah_prev = dah_sp;
    } else if (st->dit_prev > 0.0 && marks_match(runs, n_runs, st->dit_prev, st->dah_prev)) {
        /* Too few marks to fit, but they are this bin's last fitted dits and dahs. */
        unit_sp = st->dit_prev; dah_sp = st->dah_prev; unit_fitted = 1;
    }
    if (unit_sp_out) *unit_sp_out = unit_sp;

    int lw_fitted = 0;
    double letter_word = letter_word_boundary(st, runs, n_runs, unit_sp, &lw_fitted);

    /* Both mark classes fitted from this window: use them for the mark
     * decisions too (CWReader-style), else keep the WPM-derived unit. */
    double dit_m = unit, dah_m = 3.0 * unit;
    if (unit_fitted && dah_sp > 0.0) {
        dit_m = unit_sp; dah_m = dah_sp;
        boundary = sqrt(dit_m * dah_m);
        zone_lo  = boundary * 0.75;
        zone_hi  = boundary * 1.25;
    }

    /* Letter and word gap centres from this window's gaps.  With too few (a short last
     * window): this sender's last fitted centres, else the standard 3 and 7 units. */
    double gap_l = 3.0 * unit_sp, gap_w = 7.0 * unit_sp;
    double gap_e = fit_elem_gap(runs, n_runs, unit_sp, st->log_B);
    if (fit_gap_centres(runs, n_runs, unit_sp, st->log_B, &gap_l, &gap_w)) {  /* log_B: scratch, free in the beam stage */
        st->gap_l_prev = gap_l / unit_sp; st->gap_w_prev = gap_w / unit_sp; st->gap_unit_prev = unit_sp;
    } else {
        prev_gap_centres(st, unit_sp, &gap_l, &gap_w);
    }
    st->pitch_wpm = pitch_wpm(runs, n_runs, boundary, sqrt(unit_sp * gap_l));

    /* A monitor's window holds both sides of a QSO: each over is timed by its own marks and gaps
     * (O read as TTT where one fist's long gaps set the window's centres, AA0RQ 11-26); an over
     * with too few falls back to the window's. */
    over_t ov[MAX_OVERS];
    int n_ov = st->per_over ? split_overs(st, runs, n_runs, ov) : 0;
    for (int k = 0; k < n_ov; k++) {
        over_t *o = &ov[k];
        o->dit_m = dit_m; o->dah_m = dah_m; o->gap_e = gap_e; o->gap_l = gap_l; o->gap_w = gap_w;
        int a = o->r0 > 0 ? o->r0 - 1 : 0, b = o->r1 < n_runs ? o->r1 + 1 : n_runs;
        int marks_n = 0;
        for (int r = o->r0; r < o->r1; r++) marks_n += runs[r].is_mark;
        if (marks_n < OVER_MIN_MARKS) continue;
        int uf = 0;
        double dah = 0.0, u = fit_unit(runs + a, b - a, unit, &uf, &dah);
        if (!uf || dah <= 0.0) continue;
        o->dit_m = u; o->dah_m = dah;
        o->gap_e = fit_elem_gap(runs + a, b - a, u, st->log_B);
        if (!fit_gap_centres(runs + a, b - a, u, st->log_B, &o->gap_l, &o->gap_w)) {
            o->gap_l = gap_l / unit_sp * u; o->gap_w = gap_w / unit_sp * u;
        } else if (k == n_ov - 1) {
            st->gap_l_prev = o->gap_l / u; st->gap_w_prev = o->gap_w / u; st->gap_unit_prev = u;
        }
    }
    int cur_ov = -1;

    if (getenv("ITILA2_DUMP_RUNS")) {
        fprintf(stderr, "ITILA2 runs %.1f kHz wpm=%.1f unit=%.2f usp=%.2f%s dah=%.2f lw=%.1f%s n=%d:",
                freq_khz, wpm, unit, unit_sp, unit_fitted ? "" : "(in)",
                dah_sp, letter_word / unit, lw_fitted ? "" : "(fixed)", n_runs);
        int lim = n_runs < 400 ? n_runs : 400;
        for (int i = 0; i < lim; i++)
            fprintf(stderr, " %c%d", runs[i].is_mark ? '+' : '-', runs[i].dur);
        fprintf(stderr, "%s\n", n_runs > lim ? " ..." : "");
    }

    /* Log PMF for geometric distribution */
    #define GEOM_LOG_PMF(d, mean) \
        ((d-1) * log1p(-(1.0/((mean)<1.0?1.0:(mean)))) + log(1.0/((mean)<1.0?1.0:(mean))))

    /* Beam: working array (double buffer), per-handle scratch. */
    beam_state_t *beam = st->sc_beamA, *next = st->sc_beamB;
    int beam_sz = 1;
    beam[0].score = 0.0; beam[0].sym[0] = '\0'; beam[0].txt[0] = '\0';

    int run_end = 0;
    for (int r = 0; r < n_runs; r++) {
        int is_mark = runs[r].is_mark;
        int dur     = runs[r].dur;
        run_end += dur;
        if (run_end <= start) continue;
        if (n_ov) {
            int k = cur_ov < 0 ? 0 : cur_ov;
            while (k < n_ov - 1 && r >= ov[k].r1) k++;
            if (k != cur_ov) {
                cur_ov = k;
                dit_m = ov[k].dit_m; dah_m = ov[k].dah_m; boundary = sqrt(dit_m * dah_m);
                zone_lo = boundary * 0.75; zone_hi = boundary * 1.25;
                gap_e = ov[k].gap_e; gap_l = ov[k].gap_l; gap_w = ov[k].gap_w;
            }
        }

        if (is_mark) {
            if ((double)dur >= zone_lo && (double)dur <= zone_hi) {
                /* Boundary zone: expand both dit and dah */
                double log_dit = GEOM_LOG_PMF(dur, dit_m);
                double log_dah = GEOM_LOG_PMF(dur, dah_m);
                int next_sz = 0;

                for (int i = 0; i < beam_sz && next_sz < MAX_BEAM - 1; i++) {
                    /* dit hypothesis */
                    beam_state_t *s0 = &next[next_sz++];
                    *s0 = beam[i];
                    int sl = strlen(s0->sym);
                    if (sl < MAX_SYM-1) { s0->sym[sl]='.'; s0->sym[sl+1]='\0'; }
                    s0->score += log_dit;
                    /* dah hypothesis */
                    if (next_sz < MAX_BEAM) {
                        beam_state_t *s1 = &next[next_sz++];
                        *s1 = beam[i];
                        sl = strlen(s1->sym);
                        if (sl < MAX_SYM-1) { s1->sym[sl]='-'; s1->sym[sl+1]='\0'; }
                        s1->score += log_dah;
                    }
                }
                /* Sort by score descending, keep top MAX_TEXTS */
                qsort(next, next_sz, sizeof(beam_state_t), beam_score_cmp);
                if (next_sz > MAX_TEXTS) next_sz = MAX_TEXTS;
                /* Deduplicate by (sym,txt) keeping highest score (already sorted) */
                int dedup_sz = 0;
                beam_state_t *dedup_buf = st->sc_dedup;  /* per-handle scratch */
                for (int i = 0; i < next_sz; i++) {
                    int dup = 0;
                    for (int j = 0; j < dedup_sz; j++)
                        if (strcmp(next[i].sym, dedup_buf[j].sym)==0 &&
                            strcmp(next[i].txt, dedup_buf[j].txt)==0) { dup=1; break; }
                    if (!dup && dedup_sz < MAX_BEAM) dedup_buf[dedup_sz++] = next[i];
                }
                beam_sz = dedup_sz;
                beam_state_t *tmp = beam; beam = next; next = tmp;
                memcpy(beam, dedup_buf, beam_sz * sizeof(beam_state_t));
            } else {
                /* Clear dit or dah */
                char elem = (double)dur < boundary ? '.' : '-';
                for (int i = 0; i < beam_sz; i++) {
                    int sl = strlen(beam[i].sym);
                    if (sl < MAX_SYM-1) { beam[i].sym[sl]=elem; beam[i].sym[sl+1]='\0'; }
                }
            }
        } else {
            /* Space: element, letter or word gap by duration likelihood,
             * both kept when close so the character and token priors decide. */
            double d = (double)dur;
            double ll[3] = { ln_ll(d, gap_e, GAP_SD_ELEM), ln_ll(d, gap_l, GAP_SD_LETTER),
                             d >= gap_w ? 0.0 : ln_ll(d, gap_w, GAP_SD_WORD) };
            (void)letter_word;
            int kbest = 0;
            for (int k = 1; k < 3; k++) if (ll[k] > ll[kbest]) kbest = k;
            int n_keep = 0;
            for (int k = 0; k < 3; k++) if (ll[k] >= ll[kbest] - GAP_BRANCH) n_keep++;
            if (n_keep == 1) {
                for (int i = 0; i < beam_sz; i++) {
                    if (kbest == 1) close_sym(&beam[i]);
                    else if (kbest == 2) close_word(st, &beam[i]);
                }
            } else {
                int next_sz = 0;
                for (int i = 0; i < beam_sz; i++)
                    for (int k = 0; k < 3 && next_sz < MAX_BEAM; k++) {
                        if (ll[k] < ll[kbest] - GAP_BRANCH) continue;
                        beam_state_t *s1 = &next[next_sz++];
                        *s1 = beam[i];
                        s1->score += ll[k] - ll[kbest];
                        if (k == 1) close_sym(s1);
                        else if (k == 2) close_word(st, s1);
                    }
                qsort(next, next_sz, sizeof(beam_state_t), beam_score_cmp);
                if (next_sz > MAX_TEXTS) next_sz = MAX_TEXTS;
                int dedup_sz = 0;
                beam_state_t *dedup_buf = st->sc_dedup;
                for (int i = 0; i < next_sz; i++) {
                    int dup = 0;
                    for (int j = 0; j < dedup_sz; j++)
                        if (strcmp(next[i].sym, dedup_buf[j].sym)==0 &&
                            strcmp(next[i].txt, dedup_buf[j].txt)==0) { dup=1; break; }
                    if (!dup && dedup_sz < MAX_BEAM) dedup_buf[dedup_sz++] = next[i];
                }
                beam_sz = dedup_sz;
                memcpy(beam, dedup_buf, beam_sz * sizeof(beam_state_t));
            }
        }
    }

    /* Flush remaining symbols and score the last token */
    for (int i = 0; i < beam_sz; i++) {
        close_sym(&beam[i]);
        beam[i].score += token_prior(st, beam[i].txt);
    }
    qsort(beam, beam_sz, sizeof(beam_state_t), beam_score_cmp);

    /* Deduplicate final texts */
    int n_out = 0;
    for (int i = 0; i < beam_sz && n_out < max_out; i++) {
        int dup = 0;
        for (int j = 0; j < n_out; j++)
            if (strcmp(beam[i].txt, out_texts[j])==0) { dup=1; break; }
        if (!dup) strncpy(out_texts[n_out++], beam[i].txt, MAX_TEXT-1);
    }
    return n_out ? n_out : 0;
    #undef GEOM_LOG_PMF
}

/* -------------------------------------------------------------------------
 * Callsign extraction, 3-pass (match Python exactly)
 * ---------------------------------------------------------------------- */
static int is_alnum_upper(char c) {
    return (c>='A'&&c<='Z') || (c>='0'&&c<='9');
}

/* Check if string matches callsign pattern: [A-Z0-9]{1,2}[0-9][A-Z0-9]{1,4} */
static int is_callsign(const char *s) {
    int n = (int)strlen(s);
    if (n < 3 || n > 7) return 0;
    for (int i = 0; i < n; i++) if (!is_alnum_upper(s[i])) return 0;
    /* Digit must be at position 1 or 2 */
    for (int dig = 1; dig <= 2 && dig < n-1; dig++) {
        if (!isdigit((unsigned char)s[dig])) continue;
        /* All chars before digit: alphanumeric (already checked above) */
        /* All chars after digit: alphanumeric (already checked above) */
        return 1;
    }
    return 0;
}

/* callsign_t typedef hoisted to top of file */

static int add_callsign(const char *tok, callsign_t *calls, int *n_calls) {
    if (!is_callsign(tok)) return 0;
    for (int i = 0; i < *n_calls; i++) {
        if (strcmp(calls[i].call, tok)==0) { calls[i].count++; return 1; }
    }
    if (*n_calls >= MAX_CALLS) return 0;
    strncpy(calls[*n_calls].call, tok, MAX_CALL-1);
    calls[*n_calls].call[MAX_CALL-1] = '\0';
    calls[*n_calls].count = 1;
    (*n_calls)++;
    return 1;
}

static int extract_callsigns(
    itila_state_t *st,
    const char *text,
    callsign_t *calls, int *n_calls)
{
    /* Uppercase copy, per-handle scratch (was function-local static). */
    char *up = st->sc_up;
    int tlen = (int)strlen(text);
    if (tlen >= MAX_TEXT) tlen = MAX_TEXT-1;
    for (int i = 0; i < tlen; i++) up[i] = toupper((unsigned char)text[i]);
    up[tlen] = '\0';

    /* Tokenize into alphanumeric runs, per-handle scratch. */
    char (*tokens)[MAX_CALL+4] = st->sc_tokens;
    int tok_lens[256];
    int n_toks = 0;
    int i = 0;
    while (i < tlen && n_toks < 256) {
        if (is_alnum_upper(up[i])) {
            int j = i;
            while (j < tlen && is_alnum_upper(up[j])) j++;
            int tl = j - i;
            if (tl > 10) tl = 10;
            memcpy(tokens[n_toks], up+i, tl);
            tokens[n_toks][tl] = '\0';
            tok_lens[n_toks] = j - i;  /* actual length before truncation */
            n_toks++;
            i = j;
        } else i++;
    }

    /* Pass 1: individual tokens of length 3-7 */
    for (int t = 0; t < n_toks; t++) {
        int tl = (int)strlen(tokens[t]);
        if (tl >= 3 && tl <= 7) add_callsign(tokens[t], calls, n_calls);
    }

    /* Pass 2: adjacent-pair merge */
    for (int t = 0; t < n_toks-1; t++) {
        char merged[MAX_CALL+4];
        int l1 = (int)strlen(tokens[t]), l2 = (int)strlen(tokens[t+1]);
        int ml = l1 + l2;
        if (ml < 3 || ml > 7) continue;
        memcpy(merged, tokens[t], l1);
        memcpy(merged+l1, tokens[t+1], l2+1);
        add_callsign(merged, calls, n_calls);
    }

    /* Pass 3: substring scan of long tokens (>7 chars) with digit */
    for (int t = 0; t < n_toks; t++) {
        int tl = tok_lens[t];  /* use original length */
        if (tl <= 7) continue;
        /* Need the original longer token, re-extract from up[] */
        /* Find the t-th token position in up[] */
        const char *tp = NULL;
        int found = 0; int ti = 0;
        for (int ci = 0; ci < tlen && !found; ) {
            if (is_alnum_upper(up[ci])) {
                if (ti == t) { tp = up+ci; found=1; break; }
                ti++;
                while (ci < tlen && is_alnum_upper(up[ci])) ci++;
            } else ci++;
        }
        if (!found || !tp) continue;
        /* Check for digit */
        int has_digit = 0;
        for (int ci = 0; ci < tl; ci++) if (isdigit((unsigned char)tp[ci])) { has_digit=1; break; }
        if (!has_digit) continue;
        /* Scan substrings */
        for (int start = 0; start < tl-2; start++) {
            for (int len = 3; len <= 7 && start+len <= tl; len++) {
                char sub[8]; memcpy(sub, tp+start, len); sub[len]='\0';
                for (int ci=0;ci<len;ci++) sub[ci]=toupper((unsigned char)sub[ci]);
                add_callsign(sub, calls, n_calls);
            }
        }
    }
    return *n_calls;
}

/* Sample index where this window's text ends: mid-way through the last word
 * gap, or the last letter gap when no word gap lies within CARRY_MAX of the
 * end.  Everything after it is decoded again with the next window. */
static int find_carry_cut(itila_state_t *st, const int8_t *marks, int T, double wpm) {
    run_t *runs = st->sc_runs;
    int n_runs = 0;
    int val = marks[0], cnt = 1;
    for (int i = 1; i < T; i++) {
        if (marks[i] == val) { cnt++; continue; }
        runs[n_runs].is_mark = val; runs[n_runs].dur = cnt; n_runs++;
        val = marks[i]; cnt = 1;
    }
    runs[n_runs].is_mark = val; runs[n_runs].dur = cnt; n_runs++;
    n_runs = despeckle_runs(runs, n_runs, unit_samples(wpm));   /* the runs the beam fits */

    int fitted, lw_fitted;
    double dah;
    double unit_sp = fit_unit(runs, n_runs, unit_samples(wpm), &fitted, &dah);
    double letter_word = letter_word_boundary(st, runs, n_runs, unit_sp, &lw_fitted);  /* fallback: no gap fit, no stored centres */
    /* Cut where the beam switches from letter to word gap (equal log-normal likelihood),
     * fitted as the beam fits them, so the cut and the text agree on what a word gap is. */
    double gap_l, gap_w;
    if (fit_gap_centres(runs, n_runs, unit_sp, st->log_B, &gap_l, &gap_w) ||
        prev_gap_centres(st, unit_sp, &gap_l, &gap_w))
        letter_word = exp((GAP_SD_WORD * log(gap_l) + GAP_SD_LETTER * log(gap_w)) / (GAP_SD_LETTER + GAP_SD_WORD));

    if (!runs[n_runs - 1].is_mark && runs[n_runs - 1].dur >= letter_word) return T;

    int letter_cut = -1;
    int pos = T;
    for (int r = n_runs - 1; r >= 1; r--) {
        pos -= runs[r].dur;
        if (runs[r].is_mark) continue;
        int cut = pos + runs[r].dur / 2;
        if (T - cut > CARRY_MAX) break;
        if (runs[r].dur >= letter_word) return cut;
        if (letter_cut < 0 && runs[r].dur >= 2.0 * unit_sp) letter_cut = cut;
    }
    return letter_cut >= 0 ? letter_cut : T;
}

/* -------------------------------------------------------------------------
 * Public API
 * ---------------------------------------------------------------------- */
/* Decode scratch. Every buffer below is written before it is read within one call, so a
 * set per thread serves all handles: per-handle memory drops from about 1.6 MB to the
 * carry. Per-thread, not shared (same reason the statics moved per handle on 2026-04-26).
 * Bound on entry to each decode call; one set per thread, freed with the process. A caller that
 * decodes from many short-lived threads leaks one set (about 1.6 MB) per thread. */
static int alloc_scratch(itila_state_t *s) {
    s->log_B      = (double*)malloc(MAX_ENV * 2 * sizeof(double));
    s->log_alpha  = (double*)malloc(MAX_ENV * 2 * sizeof(double));
    s->log_beta   = (double*)malloc(MAX_ENV * 2 * sizeof(double));
    s->gamma      = (double*)malloc(MAX_ENV * 2 * sizeof(double));
    s->gamma_marg = (double*)malloc(MAX_ENV * 2 * sizeof(double));
    s->env_norm   = (double*)malloc(MAX_ENV     * sizeof(double));
    s->marks      = (int8_t*)malloc(MAX_ENV     * sizeof(int8_t));
    s->sc_runs      = (run_t*)       malloc(MAX_ENV * sizeof(run_t));
    s->sc_beamA     = (beam_state_t*)malloc(MAX_BEAM * sizeof(beam_state_t));
    s->sc_beamB     = (beam_state_t*)malloc(MAX_BEAM * sizeof(beam_state_t));
    s->sc_dedup     = (beam_state_t*)malloc(MAX_BEAM * sizeof(beam_state_t));
    s->sc_up        = (char*)        malloc(MAX_TEXT * sizeof(char));
    s->sc_tokens    = malloc(256 * (MAX_CALL + 4));
    s->sc_calls     = (callsign_t*)  malloc(MAX_CALLS * sizeof(callsign_t));
    s->sc_out_texts = malloc(MAX_TEXTS * MAX_TEXT);
    s->sc_primary   = (char*)        malloc(MAX_TEXT * sizeof(char));
    s->feed_env     = (double*)      malloc(MAX_ENV * sizeof(double));
    s->feed_raw     = (double*)      malloc(MAX_ENV * sizeof(double));
    return s->log_B && s->log_alpha && s->log_beta && s->gamma && s->gamma_marg &&
           s->env_norm && s->marks && s->sc_runs && s->sc_beamA && s->sc_beamB &&
           s->sc_dedup && s->sc_up && s->sc_tokens && s->sc_calls && s->sc_out_texts &&
           s->sc_primary && s->feed_env && s->feed_raw;
}

static void free_scratch(itila_state_t *s) {
    free(s->log_B); free(s->log_alpha); free(s->log_beta);
    free(s->gamma); free(s->gamma_marg); free(s->env_norm); free(s->marks);
    free(s->sc_runs);
    free(s->sc_beamA); free(s->sc_beamB); free(s->sc_dedup);
    free(s->sc_up); free(s->sc_tokens);
    free(s->sc_calls); free(s->sc_out_texts); free(s->sc_primary);
    free(s->feed_env); free(s->feed_raw);
}

static _Thread_local itila_state_t *tl_scratch;

/* Each thread's scratch is freed when the thread exits (a decode pool's threads end with their scanner). */
static pthread_key_t scratch_key, feed_pow_key;
static pthread_once_t scratch_keys_once = PTHREAD_ONCE_INIT;
static int scratch_keys_ok;     /* both keys made; otherwise a thread's scratch is not freed at exit, as before */
static void scratch_release(void *p) { free_scratch((itila_state_t *)p); free(p); }
static void scratch_keys_make(void)
{
    if (pthread_key_create(&scratch_key, scratch_release) != 0) return;
    if (pthread_key_create(&feed_pow_key, free) != 0) { pthread_key_delete(scratch_key); return; }
    scratch_keys_ok = 1;
}
static void scratch_keep(pthread_key_t *key, void *p)
{
    if (pthread_once(&scratch_keys_once, scratch_keys_make) == 0 && scratch_keys_ok)
        pthread_setspecific(*key, p);   /* on failure: no cleanup at exit, the same as without a key */
}

static int bind_scratch(itila_state_t *st) {
    itila_state_t *s = tl_scratch;
    if (!s) {
        s = (itila_state_t*)calloc(1, sizeof(itila_state_t));
        if (!s) return 0;
        if (!alloc_scratch(s)) { free_scratch(s); free(s); return 0; }
        tl_scratch = s;
        scratch_keep(&scratch_key, s);
    }
    st->log_B = s->log_B; st->log_alpha = s->log_alpha; st->log_beta = s->log_beta;
    st->gamma = s->gamma; st->gamma_marg = s->gamma_marg; st->env_norm = s->env_norm;
    st->marks = s->marks; st->sc_runs = s->sc_runs;
    st->sc_beamA = s->sc_beamA; st->sc_beamB = s->sc_beamB; st->sc_dedup = s->sc_dedup;
    st->sc_up = s->sc_up; st->sc_tokens = s->sc_tokens; st->sc_calls = s->sc_calls;
    st->sc_out_texts = s->sc_out_texts; st->sc_primary = s->sc_primary;
    st->feed_env = s->feed_env; st->feed_raw = s->feed_raw;
    return 1;
}

itila_t itila_create(int sample_rate, double lpf_hz) {
    itila_state_t *st = (itila_state_t*)calloc(1, sizeof(itila_state_t));
    if (!st) return NULL;

    st->sample_rate = sample_rate;
    st->lpf_hz      = lpf_hz;
    st->last_timing_cost = 999.0;  /* sentinel: no decode yet */

    st->carry_env    = (double*)      malloc(CARRY_MAX * sizeof(double));
    if (!st->carry_env) { itila_free(st); return NULL; }

    /* Speed bins: linspace(WPM_MIN, WPM_MAX, N_SPEED_BINS) */
    for (int i = 0; i < N_SPEED_BINS; i++)
        st->speed_bins[i] = WPM_MIN + (WPM_MAX - WPM_MIN) * i / (N_SPEED_BINS - 1);

    return (itila_t)st;
}

/* Level reference that follows the element level: a peak follower run both ways
 * (0.2 s decay, floor 10% of the block's range and at least 8x its noise), so each
 * element is judged against its own neighbourhood instead of one level per window
 * (W1AW's element level moves 3-4x within seconds).  Scaled so 55% of the local peak
 * sits at full mark level. */
#define LEVEL_TAU_S  0.2
#define LEVEL_FLOOR  0.10
#define LEVEL_SCALE  0.55
#define LEVEL_NOISE_X 8.0   /* floor at least 8x the noise (18 dB): noise is never stretched up */
static void level_follow(itila_state_t *st, const double *x, int n, double *y) {
    double nz  = percentile(x, n, 20.0, st->env_norm);
    double top = percentile(x, n, 97.0, st->env_norm);
    if (top - nz < 1e-30) { memcpy(y, x, (size_t)n * sizeof(double)); return; }
    double fl = fmax(nz + LEVEL_FLOOR * (top - nz), LEVEL_NOISE_X * nz);
    double a = exp(-1.0 / (LEVEL_TAU_S * st->sample_rate));
    double *fw = st->log_B;   /* scratch: EM has not run yet */
    double p = fl;
    for (int i = 0; i < n; i++) {
        double xi = isfinite(x[i]) ? x[i] : nz;
        p = xi > p ? xi : fmax(fl, p * a); fw[i] = p;
    }
    p = fl;
    for (int i = n - 1; i >= 0; i--) {
        double xi = isfinite(x[i]) ? x[i] : nz;
        p = xi > p ? xi : fmax(fl, p * a);
        double v = (xi - nz) / (fmax(fw[i], p) - nz) / LEVEL_SCALE;
        y[i] = v < 0.0 ? 0.0 : (v > 1.2 ? 1.2 : v);
    }
}

/* itila2_snr_decoder: mean linear power over the key-down samples, SNR_EDGE samples in from each
 * edge (transitions and the marks' edge uncertainty dropped, as CW Skimmer does). Mean, not median:
 * under Rayleigh fading the mean is the estimate of the received power. NAN under SNR_MARK_MIN samples. */
#define SNR_EDGE      2
#define SNR_MARK_MIN 20
static double mark_power(const double *pow, const int8_t *marks, int n) {
    double sum = 0.0; int m = 0, run = 0;
    for (int i = 0; i < n; i++) {
        run = marks[i] ? run + 1 : 0;
        int c = i - SNR_EDGE;   /* sample c has SNR_EDGE marks on each side when run >= 2*SNR_EDGE + 1 */
        if (run >= 2 * SNR_EDGE + 1 && isfinite(pow[c])) { sum += pow[c]; m++; }
    }
    return m >= SNR_MARK_MIN ? sum / m : NAN;
}

/* Blank the marks of segments in [t, n) that are not CW. A segment is keying between pauses of 5 units
 * or more of the fastest speed candidate; its log Bayes factor (fresh forward pass, mean over the speed bins, against all
 * noise) must reach SEG_RATE_MIN per second.  With leave_open, a last segment no pause closes before n is
 * left as it is; returns its start, else n. */
static int gate_segments(itila_state_t *st, const double *env, int t, int n, double A, double nm,
                         double s2, double unit, const double *cands, int n_cands, int leave_open) {
    int gap = (int)(5.0 * unit), pad = (int)unit;
    double lc = -0.5 * log(2.0 * M_PI * s2);
    /* Speed bins near the window's candidates (all bins when none): the keyed case is the
     * expensive one, and the other bins add nothing to a segment at a known speed. */
    int use[N_SPEED_BINS], n_use = 0;
    for (int k = 0; k < N_SPEED_BINS; k++) {
        int near = n_cands <= 0;
        for (int c = 0; c < n_cands; c++)
            if (fabs(st->speed_bins[k] - cands[c]) <= GATE_SPEED_SPAN * cands[c]) near = 1;
        if (near) use[n_use++] = k;
    }
    if (n_use < GATE_SPEED_MIN) {          /* too few: the GATE_SPEED_MIN bins nearest the first candidate */
        n_use = 0;
        int done[N_SPEED_BINS] = {0};
        for (int m = 0; m < GATE_SPEED_MIN; m++) {
            int best = -1;
            for (int k = 0; k < N_SPEED_BINS; k++)
                if (!done[k] && (best < 0 || fabs(st->speed_bins[k] - cands[0]) < fabs(st->speed_bins[best] - cands[0])))
                    best = k;
            done[best] = 1;
            use[n_use++] = best;
        }
    }
    while (t < n) {
        while (t < n && !st->marks[t]) t++;
        if (t >= n) break;
        int t0 = t, last = t, sp = 0;
        for (; t < n; t++) {
            if (st->marks[t]) { last = t; sp = 0; }
            else if (++sp >= gap) break;
        }
        if (leave_open && t >= n) return t0;
        int a = t0 - pad < 0 ? 0 : t0 - pad;
        int b = last + 1 + pad > n ? n : last + 1 + pad;
        int len = b - a;
        double lbf = -INFINITY;
        if (len >= 2) {
            double noise = 0.0;
            for (int i = 0; i < len; i++) {
                double x = env[a + i];
                noise += lc - 0.5*(x-nm)*(x-nm)/s2;
            }
            double lz[N_SPEED_BINS], lmax = -INFINITY;
            forward_log_z_bins(st, env + a, len, use, n_use, A, nm, s2, lz);   /* log Z only: the forward pass */
            for (int u = 0; u < n_use; u++)
                if (lz[u] > lmax) lmax = lz[u];
            double se = 0.0;
            for (int u = 0; u < n_use; u++) se += exp(lz[u] - lmax);
            lbf = lmax + log(se / n_use) - noise;
        }
        if (lbf < SEG_RATE_MIN * len / (double)BAYES_RATE)
            memset(st->marks + t0, 0, (size_t)(last + 1 - t0));
    }
    return n;
}

/* Gate, then cut; returns the cut.  Gating first keeps noise blips out of the cut's gap fit.  A segment
 * still open at the window's end is not gated here, so a start the gate would blank alone is carried
 * and gated whole next window; only the part of it the cut decodes now is gated, as before. */
static int gate_and_cut(itila_state_t *st, const double *env, int n, double A, double nm, double s2,
                        const double *cands, int n_cands) {
    double unit = unit_samples(cands[n_cands - 1]);
    int open = gate_segments(st, env, 0, n, A, nm, s2, unit, cands, n_cands, 1);
    int n_dec = find_carry_cut(st, st->marks, n, cands[0]);
    if (n_dec > open) gate_segments(st, env, open, n_dec, A, nm, s2, unit, cands, n_cands, 0);
    return n_dec;
}

const char* itila_feed(itila_t h, const double* envelope, int n,
                       double freq_khz, double ev_thresh)
{
    itila_state_t *st = (itila_state_t*)h;
    st->result_buf[0] = '\0';
    st->last_mark_pow = NAN;
    if (!bind_scratch(st)) return st->result_buf;

    int carry = st->carry_n;
    st->carry_n = 0;
    if (n < st->sample_rate || n > MAX_ENV) return st->result_buf;
    if (carry + n > MAX_ENV) carry = 0;
    /* carry_env holds raw samples: normalise carry and new block together (no seam) */
    memcpy(st->feed_raw, st->carry_env, (size_t)carry * sizeof(double));
    memcpy(st->feed_raw + carry, envelope, (size_t)n * sizeof(double));
    if (st->pow_in) {
        memcpy(st->feed_pow, st->carry_pow, (size_t)carry * sizeof(double));
        memcpy(st->feed_pow + carry, st->pow_in, (size_t)n * sizeof(double));
    }
    n += carry;
    level_follow(st, st->feed_raw, n, st->feed_env);
    envelope = st->feed_env;

    /* EM estimation, warm-start from previous call if available */
    double A, noise_mean, sigma2_obs, wpm_em;
    em_estimate(st, envelope, n, st->ws_wpm, &A, &noise_mean, &sigma2_obs, &wpm_em);

    /* Separation first: a window under SEP_MIN fails whatever its evidence, so the
     * 16-speed forward-backward (decode_marginal) runs only when it can matter. */
    double sep = (A - noise_mean) / sqrt(sigma2_obs);
    double log_bf = sep < SEP_MIN ? -INFINITY
                  : signal_evidence_ratio(st, envelope, n, A, noise_mean, sigma2_obs);
    if ((log_bf < ev_thresh || sep < SEP_MIN) && carry > 0 && n > carry + FLUSH_MARGIN) {
        /* The signal ended: decode the carried word with a little silence after it. */
        n = carry + FLUSH_MARGIN;
        em_estimate(st, envelope, n, st->ws_wpm, &A, &noise_mean, &sigma2_obs, &wpm_em);
        sep = (A - noise_mean) / sqrt(sigma2_obs);
        log_bf = sep < SEP_MIN ? -INFINITY
               : signal_evidence_ratio(st, envelope, n, A, noise_mean, sigma2_obs);
    }
    if (log_bf < ev_thresh || sep < SEP_MIN) return st->result_buf;

    /* gamma_marg is already filled by signal_evidence_ratio → decode_marginal */
    posterior_to_marks(st->gamma_marg, n, st->marks);

    /* M8: multi-station WPM detection */
    double wpm_cands[2]; int n_cands;
    n_cands = fit_mark_wpm_components(st->marks, n, wpm_em, wpm_cands, 2);

    /* Timing-cost confidence on segmentation quality.  Computed once on the
     * raw EM-best WPM (wpm_em), matches the Python prototype's choice
     * (see itila_cw.py decode_channel which uses best_wpm = wpm_est).
     * fit_mark_wpm_components can shift the first candidate slightly,
     * causing C vs Python cost divergence; using wpm_em keeps parity. */
    st->last_timing_cost = compute_timing_cost(st->marks, n, wpm_em,
                                                st->sc_runs);

    int n_dec = gate_and_cut(st, envelope, n, A, noise_mean, sigma2_obs, wpm_cands, n_cands);
    st->carry_n = n - n_dec;
    memcpy(st->carry_env, st->feed_raw + n_dec, (size_t)st->carry_n * sizeof(double));
    if (st->pow_in) memcpy(st->carry_pow, st->feed_pow + n_dec, (size_t)st->carry_n * sizeof(double));
    if (st->pow_in) st->last_mark_pow = mark_power(st->feed_pow, st->marks, n_dec);

    /* Per-handle scratch, was function-local static; live mode races. */
    callsign_t *calls = st->sc_calls;
    int n_calls = 0;
    char (*out_texts)[MAX_TEXT] = st->sc_out_texts;
    char *primary_text = st->sc_primary;
    primary_text[0] = '\0';

    if (getenv("ITILA2_DUMP_RUNS")) {
        fprintf(stderr, "ITILA2 cands %.1f kHz wpm_em=%.1f n=%d:", freq_khz, wpm_em, n_cands);
        for (int ci = 0; ci < n_cands; ci++) fprintf(stderr, " %.1f", wpm_cands[ci]);
        fprintf(stderr, "\n");
    }

    double pitch = 0.0;
    double prev_usp = -1.0;
    for (int ci = 0; ci < n_cands; ci++) {
        double usp;
        int n_texts = decode_runs_beam(st, st->marks, n_dec, wpm_cands[ci], freq_khz,
                                       out_texts, MAX_TEXTS, &usp);
        if (ci == 0) pitch = st->pitch_wpm;
        int dup_cand = (ci > 0 && fabs(usp - prev_usp) < 1e-9);
        prev_usp = usp;
        if (dup_cand) continue;
        if (ci == 0 && n_texts > 0)
            strncpy(primary_text, out_texts[0], MAX_TEXT-1);
        for (int ti = 0; ti < n_texts; ti++)
            extract_callsigns(st, out_texts[ti], calls, &n_calls);
    }

    /* Each word's own key-down power: a runner's CQ and his call come from one transmitter at one level,
     * a caller zero-beat on him does not (WS7I on KH6LC, CQWW 2026). The reported text has k words; the
     * marks are cut at their k-1 longest gaps (the word gaps the beam chose are the longest silences),
     * so the groups line up with the words, in order. */
    st->n_word_pow = 0;
    if (st->pow_in && primary_text[0]) {
        int k = 0;
        for (const char *c = primary_text; *c; c++)
            if (*c != ' ' && (c == primary_text || c[-1] == ' ')) k++;
        if (k > 64) k = 64;
        run_t *runs = st->sc_runs;          /* scratch: the beam is done with it */
        int nr = 0, val = st->marks[0], cnt = 1;
        for (int i = 1; i < n_dec; i++) {
            if (st->marks[i] == val) cnt++;
            else { if (nr < MAX_ENV) { runs[nr].is_mark = val; runs[nr].dur = cnt; nr++; } val = st->marks[i]; cnt = 1; }
        }
        if (nr < MAX_ENV) { runs[nr].is_mark = val; runs[nr].dur = cnt; nr++; }
        nr = despeckle_runs(runs, nr, unit_samples(wpm_cands[0]));
        int first = 0, last = nr - 1;
        while (first < nr && !runs[first].is_mark) first++;
        while (last >= 0 && !runs[last].is_mark) last--;
        if (k >= 1 && first <= last) {
            /* the k-1 longest inner gaps, by run index */
            int cut[64], n_cut = 0;
            for (int r = first + 1; r < last; r++) {
                if (runs[r].is_mark) continue;
                if (n_cut < k - 1) { cut[n_cut++] = r; }
                else {
                    int lo = 0;
                    for (int q = 1; q < n_cut; q++) if (runs[cut[q]].dur < runs[cut[lo]].dur) lo = q;
                    if (n_cut > 0 && runs[r].dur > runs[cut[lo]].dur) cut[lo] = r;
                }
            }
            if (n_cut == k - 1) {
                int pos = 0, ws = -1, we = -1;
                for (int r = 0; r < nr; r++) {
                    int is_cut = 0;
                    for (int q = 0; q < n_cut; q++) if (cut[q] == r) { is_cut = 1; break; }
                    if (r >= first && r <= last) {
                        if (runs[r].is_mark) { if (ws < 0) ws = pos; we = pos + runs[r].dur; }
                        else if (is_cut && ws >= 0) {
                            st->word_pow[st->n_word_pow++] = mark_power(st->feed_pow + ws, st->marks + ws, we - ws);
                            ws = -1;
                        }
                    }
                    pos += runs[r].dur;
                }
                if (ws >= 0 && st->n_word_pow < 64)
                    st->word_pow[st->n_word_pow++] = mark_power(st->feed_pow + ws, st->marks + ws, we - ws);
            }
        }
    }

    if (getenv("ITILA2_DUMP_RUNS"))
        fprintf(stderr, "ITILA2 text %.2f kHz lpf=%.0f carry=%d sep=%.2f bf=%.0f: '%s'\n",
                freq_khz, st->lpf_hz, st->carry_n, sep, log_bf, primary_text);

    if (!primary_text[0] && n_calls == 0) return st->result_buf;

    st->last_wpm = pitch > 0.0 ? pitch : wpm_cands[0];

    if (primary_text[0]) {
        strncpy(st->result_buf, primary_text, RESULT_BUF-1);
        st->result_buf[RESULT_BUF-1] = '\0';
        return st->result_buf;
    }

    int best = 0;
    for (int i = 1; i < n_calls; i++)
        if (calls[i].count > calls[best].count) best = i;
    int l = (int)strlen(calls[best].call);
    memcpy(st->result_buf, calls[best].call, l);
    st->result_buf[l]   = '\n';
    st->result_buf[l+1] = '\0';
    return st->result_buf;
}

/* -------------------------------------------------------------------------
 * itila_feed_online: online EM with λ-forgetting sufficient statistics
 * ---------------------------------------------------------------------- */
const char* itila_feed_online(itila_t h, const double *envelope, int n,
                              double lambda, double freq_khz, double ev_thresh)
{
    itila_state_t *st = (itila_state_t*)h;
    st->result_buf[0] = '\0';
    if (!bind_scratch(st)) return st->result_buf;
    if (n < 10 || n > MAX_ENV) return st->result_buf;
    level_follow(st, envelope, n, st->feed_env);
    envelope = st->feed_env;

    /* Normalize to [0,1] via p99, keeps FB numerics stable */
    double env_scale = percentile(envelope, n, 99.0, st->env_norm);
    if (env_scale < 1e-30) return st->result_buf;
    double *env = st->env_norm;
    for (int i = 0; i < n; i++) env[i] = envelope[i] / env_scale;

    /* Current params in normalized space */
    double nm, A, s2, wpm;
    if (!st->oss_init) {
        /* Cold-start: percentile heuristics (same as em_estimate cold path) */
        nm = percentile(env, n, 30.0, st->gamma);
        double p95 = percentile(env, n, 95.0, st->gamma);
        double p5  = percentile(env, n, 5.0,  st->gamma);
        double p40 = percentile(env, n, 40.0, st->gamma);
        double var_lo = 0.0; int nlo = 0;
        for (int i = 0; i < n; i++)
            if (env[i] < p40) { var_lo += (env[i]-nm)*(env[i]-nm); nlo++; }
        if (nlo > 2) var_lo /= nlo; else var_lo = 0.0;
        double env_spread = p95 - p5;
        s2 = var_lo;
        double floor1 = (env_spread * 0.15) * (env_spread * 0.15);
        if (s2 < floor1) s2 = floor1;
        if (s2 < 1e-6) s2 = 1e-6;
        double thresh_init = nm + 3.0 * sqrt(s2);
        A = 0.0; int nhi = 0;
        for (int i = 0; i < n; i++) if (env[i] > thresh_init) { A += env[i]; nhi++; }
        if (nhi > 10) A /= nhi; else A = p95;
        wpm = 25.0;
        /* Store in raw units */
        st->oss_nm  = nm  * env_scale;
        st->oss_A   = A   * env_scale;
        st->oss_s2  = s2  * env_scale * env_scale;
        st->oss_wpm = 25.0;
        st->oss_N0 = st->oss_S0 = st->oss_Q0 = 0.0;
        st->oss_N1 = st->oss_S1 = st->oss_Q1 = 0.0;
        st->oss_init = 1;
    } else {
        /* Convert stored raw params to normalized space */
        nm  = st->oss_nm / env_scale;
        A   = st->oss_A  / env_scale;
        s2  = st->oss_s2 / (env_scale * env_scale);
        wpm = st->oss_wpm > 0.0 ? st->oss_wpm : 25.0;
        if (nm  < 0)         nm  = 0.0;
        if (A   < nm + 1e-10) A  = nm + 1e-10;
        if (s2  < 1e-20)     s2  = 1e-20;
    }

    /* E-step: one forward-backward pass with current params */
    forward_backward_fast(st, env, n, wpm, A, nm, s2, st->gamma, 0);

    /* Sufficient stat contributions from this call (raw units) */
    double dN0=0, dS0=0, dQ0=0, dN1=0, dS1=0, dQ1=0;
    for (int i = 0; i < n; i++) {
        double g0 = st->gamma[i*2+0], g1 = st->gamma[i*2+1];
        double x  = envelope[i];   /* raw */
        dN0 += g0; dS0 += g0 * x; dQ0 += g0 * x * x;
        dN1 += g1; dS1 += g1 * x; dQ1 += g1 * x * x;
    }

    /* Update sufficient stats with λ forgetting */
    st->oss_N0 = lambda * st->oss_N0 + dN0;
    st->oss_S0 = lambda * st->oss_S0 + dS0;
    st->oss_Q0 = lambda * st->oss_Q0 + dQ0;
    st->oss_N1 = lambda * st->oss_N1 + dN1;
    st->oss_S1 = lambda * st->oss_S1 + dS1;
    st->oss_Q1 = lambda * st->oss_Q1 + dQ1;

    /* M-step: update params from accumulated sufficient stats */
    if (st->oss_N0 > 1.0 && st->oss_N1 > 1.0) {
        double nm_new = st->oss_S0 / st->oss_N0;
        double A_new  = st->oss_S1 / st->oss_N1;
        if (A_new < nm_new + 1e-30) A_new = nm_new + 1e-30;
        /* Variance from E[x^2] - mean^2 */
        double var0 = st->oss_Q0 / st->oss_N0 - nm_new * nm_new;
        double var1 = st->oss_Q1 / st->oss_N1 - A_new  * A_new;
        if (var0 < 0.0) var0 = 0.0;
        if (var1 < 0.0) var1 = 0.0;
        double s2_new = (var0 + var1) / 2.0;
        if (s2_new < 1e-30) s2_new = 1e-30;
        st->oss_nm = nm_new;
        st->oss_A  = A_new;
        st->oss_s2 = s2_new;
    }

    /* WPM: estimate from E-step gamma, EMA update (α=0.3: fast adaptation) */
    double wpm_est = estimate_wpm_from_gamma(st->gamma, n);
    if (wpm_est > 0.0) {
        if (st->oss_wpm <= 0.0) st->oss_wpm = wpm_est;
        else                    st->oss_wpm = 0.7 * st->oss_wpm + 0.3 * wpm_est;
    }

    /* Re-normalized params for evidence check and decode */
    double nm2  = st->oss_nm / env_scale;
    double A2   = st->oss_A  / env_scale;
    double s2_2 = st->oss_s2 / (env_scale * env_scale);
    double wpm2 = st->oss_wpm > 0.0 ? st->oss_wpm : 25.0;
    if (nm2 < 0.0)           nm2  = 0.0;
    if (A2  < nm2 + 1e-10)   A2   = nm2 + 1e-10;
    if (s2_2 < 1e-20)        s2_2 = 1e-20;

    /* Quick evidence check: one FB pass vs noise-only log-likelihood.
     * Avoids the 32-FB-pass decode_marginal unless evidence is sufficient. */
    double log_Z_cw = forward_backward_fast(st, env, n, wpm2, A2, nm2, s2_2,
                                             st->gamma, 1);
    double log_lik_noise = 0.0;
    {
        double lc = -0.5 * log(2.0 * M_PI * s2_2);
        for (int i = 0; i < n; i++) {
            double d = env[i] - nm2;
            log_lik_noise += lc - 0.5 * d * d / s2_2;
        }
    }
    double log_bf = log_Z_cw - log_lik_noise;
    if (log_bf < ev_thresh) return st->result_buf;

    /* Evidence sufficient, run full decode_marginal for accurate marks */
    decode_marginal(st, env, n, A2, nm2, s2_2);
    posterior_to_marks(st->gamma_marg, n, st->marks);

    double wpm_cands[2]; int n_cands;
    n_cands = fit_mark_wpm_components(st->marks, n, wpm2, wpm_cands, 2);

    /* Timing-cost confidence, same as itila_feed.  Use raw EM WPM (wpm2)
     * not wpm_cands[0] for Python-prototype parity. */
    st->last_timing_cost = compute_timing_cost(st->marks, n, wpm2,
                                                st->sc_runs);

    /* Per-handle scratch, was function-local static; live mode races.
     * itila_feed and itila_feed_online both call decode_runs_beam +
     * extract_callsigns; sharing the same per-handle scratch is fine
     * (a single handle is never used concurrently).  */
    callsign_t *calls_ol = st->sc_calls;
    int n_calls = 0;
    char (*out_texts_ol)[MAX_TEXT] = st->sc_out_texts;
    char *primary_ol = st->sc_primary;
    primary_ol[0] = '\0';

    if (getenv("ITILA2_DUMP_RUNS")) {
        fprintf(stderr, "ITILA2 cands %.1f kHz wpm_em=%.1f n=%d:", freq_khz, wpm2, n_cands);
        for (int ci = 0; ci < n_cands; ci++) fprintf(stderr, " %.1f", wpm_cands[ci]);
        fprintf(stderr, "\n");
    }

    double prev_usp = -1.0;
    for (int ci = 0; ci < n_cands; ci++) {
        double usp;
        int n_texts = decode_runs_beam(st, st->marks, n, wpm_cands[ci], freq_khz,
                                       out_texts_ol, MAX_TEXTS, &usp);
        int dup_cand = (ci > 0 && fabs(usp - prev_usp) < 1e-9);
        prev_usp = usp;
        if (dup_cand) continue;
        if (ci == 0 && n_texts > 0)
            strncpy(primary_ol, out_texts_ol[0], MAX_TEXT - 1);
        for (int ti = 0; ti < n_texts; ti++)
            extract_callsigns(st, out_texts_ol[ti], calls_ol, &n_calls);
    }

    if (!primary_ol[0] && n_calls == 0) return st->result_buf;

    if (primary_ol[0]) {
        strncpy(st->result_buf, primary_ol, RESULT_BUF - 1);
        st->result_buf[RESULT_BUF - 1] = '\0';
        return st->result_buf;
    }

    int best = 0;
    for (int i = 1; i < n_calls; i++)
        if (calls_ol[i].count > calls_ol[best].count) best = i;
    int l = (int)strlen(calls_ol[best].call);
    memcpy(st->result_buf, calls_ol[best].call, l);
    st->result_buf[l]   = '\n';
    st->result_buf[l+1] = '\0';
    return st->result_buf;
}

void itila_reset_online(itila_t h)
{
    itila_state_t *st = (itila_state_t*)h;
    st->oss_N0 = st->oss_S0 = st->oss_Q0 = 0.0;
    st->oss_N1 = st->oss_S1 = st->oss_Q1 = 0.0;
    st->oss_nm = st->oss_A  = st->oss_s2 = 0.0;
    st->oss_wpm  = 0.0;
    st->oss_init = 0;
}

/* itila2_snr_decoder: itila_feed with the window's linear power (same n samples, from the scanner's
 * itila_sc_drain_env_pow); the power is carried across windows with the envelope. */
const char* itila_feed_pow(itila_t h, const double *envelope, const double *pow, int n,
                           double freq_khz, double ev_thresh)
{
    static _Thread_local double *tl_feed_pow;     /* per thread, as the other scratch; only once used */
    itila_state_t *st = (itila_state_t*)h;
    if (!tl_feed_pow) {
        tl_feed_pow = (double*)malloc(MAX_ENV * sizeof(double));
        if (tl_feed_pow) scratch_keep(&feed_pow_key, tl_feed_pow);
    }
    if (!st->carry_pow) st->carry_pow = (double*)calloc(CARRY_MAX, sizeof(double));
    if (!tl_feed_pow || !st->carry_pow) return itila_feed(h, envelope, n, freq_khz, ev_thresh);
    st->feed_pow = tl_feed_pow;
    st->pow_in = pow;
    const char *r = itila_feed(h, envelope, n, freq_khz, ev_thresh);
    st->pow_in = NULL;
    return r;
}

/* Mean key-down power of the last itila_feed_pow window, NAN when it did not decode. */
/* The last itila_feed_pow window's word powers (as itila_get_mark_power, one per word), up to max; their count. */
int itila2_get_word_pow(itila_t h, double *out, int max) {
    if (!h || !out) return 0;
    itila_state_t *st = (itila_state_t*)h;
    int n = st->n_word_pow < max ? st->n_word_pow : max;
    for (int i = 0; i < n; i++) out[i] = st->word_pow[i];
    return n;
}

double itila_get_mark_power(itila_t h) {
    if (!h) return NAN;
    return ((itila_state_t*)h)->last_mark_pow;
}

double itila_get_last_cost(itila_t h) {
    if (!h) return 999.0;
    return ((itila_state_t*)h)->last_timing_cost;
}

void itila_free(itila_t h) {
    if (!h) return;
    itila_state_t *st = (itila_state_t*)h;
    free(st->carry_env);
    free(st->carry_pow);
    free(st->words);
    free(st);
}

double itila_get_wpm(itila_t h) {
    if (!h) return 0.0;
    return ((itila_state_t*)h)->last_wpm;
}

/* Debug: expose EM estimate for testing */
void itila_debug_em(itila_t h, const double* envelope, int n,
                    double *A_out, double *nm_out, double *s2_out, double *wpm_out) {
    itila_state_t *st = (itila_state_t*)h;
    if (!bind_scratch(st)) return;
    em_estimate(st, envelope, n, 0.0, A_out, nm_out, s2_out, wpm_out);
}

/* Test hooks: expose the pure timing fits to tests/test_itila2_timing.py */
double itila2_test_fit_unit(const int *is_mark, const int *dur, int n,
                            double unit_in, int *fitted, double *dah_out) {
    run_t *runs = malloc(n * sizeof(run_t));
    if (!runs) { *fitted = 0; *dah_out = 0.0; return unit_in; }
    for (int i = 0; i < n; i++) { runs[i].is_mark = is_mark[i]; runs[i].dur = dur[i]; }
    double unit = fit_unit(runs, n, unit_in, fitted, dah_out);
    free(runs);
    return unit;
}

double itila2_test_pitch_wpm(const int *is_mark, const int *dur, int n,
                             double dit_dah, double elem_letter) {
    run_t *runs = malloc(n * sizeof(run_t));
    if (!runs) return 0.0;
    for (int i = 0; i < n; i++) { runs[i].is_mark = is_mark[i]; runs[i].dur = dur[i]; }
    double wpm = pitch_wpm(runs, n, dit_dah, elem_letter);
    free(runs);
    return wpm;
}

/* Returns the number of marks gate_segments kept; marks is updated in place. */
int itila2_test_gate_segments(const double *env, int8_t *marks, int n, double A, double nm,
                              double s2, double unit) {
    itila_state_t *st = (itila_state_t *)itila_create(BAYES_RATE, 0.0);
    if (!st || n < 1 || n > MAX_ENV || !bind_scratch(st)) { if (st) itila_free(st); return -1; }
    memcpy(st->marks, marks, (size_t)n);
    gate_segments(st, env, 0, n, A, nm, s2, unit, NULL, 0, 0);
    memcpy(marks, st->marks, (size_t)n);
    int kept = 0;
    for (int i = 0; i < n; i++) kept += marks[i];
    itila_free(st);
    return kept;
}

double itila2_test_fit_letter_word(const int *is_mark, const int *dur, int n,
                                   double unit, int *fitted) {
    run_t *runs = malloc(n * sizeof(run_t));
    if (!runs) { *fitted = 0; return 5.0 * unit; }
    for (int i = 0; i < n; i++) { runs[i].is_mark = is_mark[i]; runs[i].dur = dur[i]; }
    double boundary = fit_letter_word_boundary(runs, n, unit, fitted);
    free(runs);
    return boundary;
}

double itila2_test_fit_elem_gap(const int *is_mark, const int *dur, int n, double dit) {
    run_t *runs = malloc(n * sizeof(run_t));
    double *scratch = malloc(n * sizeof(double));
    if (!runs || !scratch) { free(runs); free(scratch); return dit; }
    for (int i = 0; i < n; i++) { runs[i].is_mark = is_mark[i]; runs[i].dur = dur[i]; }
    double gap = fit_elem_gap(runs, n, dit, scratch);
    free(runs); free(scratch);
    return gap;
}

/* Beam decode of the mark sequence built from runs; best text into out.  Returns the text count or -1. */
int itila2_test_decode_runs(const int *is_mark, const int *dur, int n, double wpm, char *out, int out_len) {
    int T = 0;
    for (int i = 0; i < n; i++) T += dur[i];
    if (T < 1 || T > MAX_ENV || out_len < 1) return -1;
    itila_state_t *st = (itila_state_t *)itila_create(BAYES_RATE, 0.0);
    char (*texts)[MAX_TEXT] = malloc(4 * sizeof(*texts));
    if (!st || !texts || !bind_scratch(st)) { if (st) itila_free(st); free(texts); return -1; }
    for (int i = 0, t = 0; i < n; i++)
        for (int k = 0; k < dur[i]; k++) st->marks[t++] = (int8_t)(is_mark[i] != 0);
    int nt = decode_runs_beam(st, st->marks, T, wpm, 0.0, texts, 4, NULL);
    snprintf(out, (size_t)out_len, "%s", nt > 0 ? texts[0] : "");
    itila_free(st); free(texts);
    return nt;
}

/* As itila2_test_decode_runs, after decoding the prev runs on the same handle: the short-window fallbacks see them. */
int itila2_test_decode_runs_after(const int *prev_mark, const int *prev_dur, int prev_n, double prev_wpm,
                                  const int *is_mark, const int *dur, int n, double wpm, char *out, int out_len) {
    int Tp = 0, T = 0;
    for (int i = 0; i < prev_n; i++) Tp += prev_dur[i];
    for (int i = 0; i < n; i++) T += dur[i];
    if (Tp < 1 || Tp > MAX_ENV || T < 1 || T > MAX_ENV || out_len < 1) return -1;
    itila_state_t *st = (itila_state_t *)itila_create(BAYES_RATE, 0.0);
    char (*texts)[MAX_TEXT] = malloc(4 * sizeof(*texts));
    if (!st || !texts || !bind_scratch(st)) { if (st) itila_free(st); free(texts); return -1; }
    for (int i = 0, t = 0; i < prev_n; i++)
        for (int k = 0; k < prev_dur[i]; k++) st->marks[t++] = (int8_t)(prev_mark[i] != 0);
    decode_runs_beam(st, st->marks, Tp, prev_wpm, 0.0, texts, 4, NULL);
    for (int i = 0, t = 0; i < n; i++)
        for (int k = 0; k < dur[i]; k++) st->marks[t++] = (int8_t)(is_mark[i] != 0);
    int nt = decode_runs_beam(st, st->marks, T, wpm, 0.0, texts, 4, NULL);
    snprintf(out, (size_t)out_len, "%s", nt > 0 ? texts[0] : "");
    itila_free(st); free(texts);
    return nt;
}

/* gate_and_cut at one speed, fresh handle; marks is updated in place.  Returns the cut sample or -1. */
int itila2_test_gate_and_cut(const double *env, int8_t *marks, int n, double A, double nm, double s2, double wpm) {
    itila_state_t *st = (itila_state_t *)itila_create(BAYES_RATE, 0.0);
    if (!st || n < 1 || n > MAX_ENV || !bind_scratch(st)) { if (st) itila_free(st); return -1; }
    memcpy(st->marks, marks, (size_t)n);
    int cut = gate_and_cut(st, env, n, A, nm, s2, &wpm, 1);
    memcpy(marks, st->marks, (size_t)n);
    itila_free(st);
    return cut;
}

/* find_carry_cut on the mark sequence built from runs, fresh handle.  Returns the cut sample or -1. */
int itila2_test_carry_cut(const int *is_mark, const int *dur, int n, double wpm) {
    int T = 0;
    for (int i = 0; i < n; i++) T += dur[i];
    if (T < 1 || T > MAX_ENV) return -1;
    itila_state_t *st = (itila_state_t *)itila_create(BAYES_RATE, 0.0);
    if (!st || !bind_scratch(st)) { if (st) itila_free(st); return -1; }
    for (int i = 0, t = 0; i < n; i++)
        for (int k = 0; k < dur[i]; k++) st->marks[t++] = (int8_t)(is_mark[i] != 0);
    int cut = find_carry_cut(st, st->marks, T, wpm);
    itila_free(st);
    return cut;
}

double itila2_test_estimate_wpm(const int *is_mark, const int *dur, int n) {
    int T = 0;
    for (int i = 0; i < n; i++) T += dur[i];
    if (T < 2 || T > MAX_ENV) return -2.0;
    double *gamma = malloc((size_t)T * 2 * sizeof(double));
    if (!gamma) return -2.0;
    int t = 0;
    for (int i = 0; i < n; i++)
        for (int k = 0; k < dur[i]; k++, t++) {
            gamma[t*2+1] = is_mark[i] ? 1.0 : 0.0;
            gamma[t*2+0] = 1.0 - gamma[t*2+1];
        }
    double wpm = estimate_wpm_from_gamma(gamma, T);
    free(gamma);
    return wpm;
}

double itila2_test_mark_power(const double *pow, const int8_t *marks, int n) {
    return mark_power(pow, marks, n);
}

/* -------------------------------------------------------------------------
 * itila2_stream_step (cdub89/SparkGap#63): one step of a monitor's decode.
 * env: the newest n samples (200 Hz, about 30 s).  The fits are itila_feed's on the whole
 * window; the cut is the latest word gap before the window cut (gate_and_cut), or force_cut when
 * >= 0 (the other filter's arm cut there).  stable: the words from commit_from to the cut; live:
 * the open text after it; *last_mark: the last key-down before the cut; *seg_ev: the stretch's
 * own CW evidence; itila_get_last_cost: its timing cost.  Returns the new commit point
 * (>= commit_from), or -1 when the window fails the evidence test (nothing committed).
 * ---------------------------------------------------------------------- */
#define STREAM_WORD_UNITS 5.0     /* a gap this many dits long is a word gap (letter 3, word 7) */
#define STREAM_FALLBACK_S 3.0     /* no word gap this long (a run-together fist): the window's cut */
int itila2_stream_step(itila_t h, const double *env, int n, int commit_from, double ev_thresh,
                       char *stable, char *live, int len, int *last_mark, double *seg_ev,
                       int force_cut)
{
    itila_state_t *st = (itila_state_t*)h;
    if (last_mark) *last_mark = -1;
    if (seg_ev) *seg_ev = NAN;
    if (len > 0) { stable[0] = '\0'; live[0] = '\0'; }
    if (!bind_scratch(st)) return -1;
    if (n < st->sample_rate || n > MAX_ENV || len < 2) return -1;
    if (commit_from < 0) commit_from = 0;
    if (commit_from > n) commit_from = n;
    memcpy(st->feed_raw, env, (size_t)n * sizeof(double));
    level_follow(st, st->feed_raw, n, st->feed_env);
    const double *e = st->feed_env;

    double A, nm, s2, wpm_em;
    em_estimate(st, e, n, st->ws_wpm, &A, &nm, &s2, &wpm_em);
    double sep = (A - nm) / sqrt(s2);
    double log_bf = sep < SEP_MIN ? -INFINITY : signal_evidence_ratio(st, e, n, A, nm, s2);
    if (log_bf < ev_thresh || sep < SEP_MIN) return -1;
    posterior_to_marks(st->gamma_marg, n, st->marks);
    double cands[2];
    int n_cands = fit_mark_wpm_components(st->marks, n, wpm_em, cands, 2);
    int cut = gate_and_cut(st, e, n, A, nm, s2, cands, n_cands);
    if (cut < commit_from) cut = commit_from;
    /* Commit at a word gap: a cut at a letter gap split words across commits (a bug's long letter
     * gaps: W1D V, M ORE?, LakeDog 2026-11-26).  The latest word gap before the window's cut. */
    double wpm = cands[0] > 0.0 ? cands[0] : wpm_em;
    int word_gap = (int)(STREAM_WORD_UNITS * 1.2 / wpm * st->sample_rate);
    /* At least this fist's own letter/word boundary, from the gap centres of the last decode:
     * a 5-dit cut fell inside words sent with long letter gaps (FR IEND, KF9VV 11-26). */
    if (st->gap_unit_prev > 0.0 && st->gap_l_prev > 0.0 && st->gap_w_prev > st->gap_l_prev) {
        int fitted = (int)(sqrt(st->gap_l_prev * st->gap_w_prev) * st->gap_unit_prev);
        if (fitted > word_gap) word_gap = fitted;
    }
    int wcut = force_cut >= 0 ? (force_cut < commit_from ? commit_from : force_cut > n ? n : force_cut) : -1;
    for (int i = cut - 1, run = 0; wcut < 0 && i >= commit_from && word_gap > 0; i--) {
        run = st->marks[i] ? 0 : run + 1;
        if (run == word_gap) { wcut = i + word_gap / 2; break; }
    }
    if (wcut < 0)
        wcut = cut - commit_from > STREAM_FALLBACK_S * st->sample_rate ? cut : commit_from;
    cut = wcut;
    if (last_mark)
        for (int i = cut - 1; i >= commit_from; i--)
            if (st->marks[i]) { *last_mark = i; break; }

    char (*texts)[MAX_TEXT] = st->sc_out_texts;
    if (cut > commit_from &&
        decode_runs_beam_from(st, st->marks, cut, commit_from, cands[0], 0.0, texts, 1, NULL) > 0) {
        strncpy(stable, texts[0], len - 1);
        stable[len - 1] = '\0';
    }
    st->last_wpm = st->pitch_wpm > 0.0 ? st->pitch_wpm : cands[0];
    if (n > cut &&
        decode_runs_beam_from(st, st->marks, n, cut, cands[0], 0.0, texts, 1, NULL) > 0) {
        strncpy(live, texts[0], len - 1);
        live[len - 1] = '\0';
    }
    /* The words since the last commit must show CW on their own: the window passing can be another
     * over, and noise between overs read as E and T (LakeDog 2026-11-26); the caller judges it.
     * Last: it reruns the HMM. */
    /* The stretch's timing cost (itila_get_last_cost), as a window's: the caller keeps the arm
     * (narrow or wide filter) whose reading is cheaper, as the windows' Lowest cost. */
    st->last_timing_cost = cut - commit_from >= 4
        ? compute_timing_cost(st->marks + commit_from, cut - commit_from, wpm_em, st->sc_runs) : 999.0;
    if (stable[0] && cut > commit_from) {
        double ev = signal_evidence_ratio(st, e + commit_from, cut - commit_from, A, nm, s2);
        if (seg_ev) *seg_ev = ev;
    }
    return cut;
}

/* A monitor's decoder (cdub89/SparkGap#63): per_over times each over on its own; words
 * ("W1\nW2", the calls and prosigns heard in this QSO) earn bonus on top of the token prior.
 * Returns 0, or -1 when the words could not be kept. */
int itila2_set_monitor(itila_t h, int per_over, const char *words, double bonus) {
    itila_state_t *st = (itila_state_t*)h;
    if (!st) return -1;
    st->per_over = per_over;
    st->words_bonus = bonus;
    free(st->words);
    st->words = NULL;
    if (!words || !*words) return 0;
    size_t n = strlen(words);
    if (!(st->words = malloc(n + 3))) return -1;
    st->words[0] = '\n'; memcpy(st->words + 1, words, n); st->words[n + 1] = '\n'; st->words[n + 2] = '\0';
    return 0;
}
