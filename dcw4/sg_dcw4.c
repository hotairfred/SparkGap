/* sg_dcw4.c — DeepCW as a SparkGap channel decoder (config itila2_dcw4_weights; built by `make dcw4`).
 *
 * e04's DeepCW v2 narrow network (deepcw-engine, MIT weights: deepcw-v4-narrow.NOTICE) on each scanner bin,
 * through the C forward pass and posterior stitcher in this directory, unchanged from IonoSpotter
 * (github.com/ok1hra/ionospotter, commit c23d0e2; see VENDOR.md): "The C++ original: Vojtěch Bubník OK1IAK
 * (SDRIAK)"; the C port Dan Pech OK1HRA; the stitcher e04's (MIT) through Vojtěch's C++.
 *
 * This file follows IonoSpotter's CW v4 channel (src/engine/decode_cw_v4.c, Dan Pech OK1HRA, which follows
 * Vojtěch's analysis in SDRIAK's DeepCW.md; its front end after Richard OK1BR's decode_deepcw.c): a 20-point
 * periodic Hann DFT every 16 ms on 250 Hz complex (11 bins of 12.5 Hz), the keyed-line gate and line bin per
 * window, a window every 3 s through the network, the stitcher, words; speed from the keying and from the
 * committed characters (PARIS). Ours: each word's own level (its own tone bin, its peak frame) for the spot
 * rule's gate 7; the network runs inline (no worker pool); the call reader and IonoSpotter's pane are left out.
 *
 * Part of SparkGap. GPL-3.0-or-later. */
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <gio/gio.h>
#include "dcw4_kernel.h"
#include "dcw4_stitch.h"

GResource *skim_dcw4_weights_get_resource(void) { return NULL; }   /* the built-in blob is not linked */

#define KEEP 11
#define HALF 5
#define BIN_HZ 12.5
#define STRIDE 2
#define NC SKIM_DCW4_CLASSES
#define OUT_MAX 4096
#define CALL_MARGIN_F 4                 /* records: output frames of rows around a word (decode_cw_v4.c) */
#define DIT_POOL_N 6
#define DIT_POOL_S 20.0
typedef struct { double span, units; int64_t end; } DitWord;   /* input frames, dits, output frame */

static SkimDcw4Net *g_net;
static SkimDcw4StitchConfig g_sc;
static double g_gate_db = 6.0, g_break_s = 3.0;
static int g_records;                   /* sg_dcw4_set_records: each closed word also as an extractor record */
static double g_hist_s;                 /* sg_dcw4_set_history: seconds of each channel's samples kept (the wide judge) */

/* The network from its blob file (sha-checked); 1 ok. */
int sg_dcw4_load(const char *path) {
    if (g_net) return 1;
    FILE *f = fopen(path, "rb");
    if (!f) return 0;
    fseek(f, 0, SEEK_END); long n = ftell(f); fseek(f, 0, SEEK_SET);
    guint8 *b = malloc(n);
    if (!b || fread(b, 1, n, f) != (size_t)n) { fclose(f); free(b); return 0; }
    fclose(f);
    GError *e = NULL;
    g_net = skim_dcw4_net_new(b, (gsize)n, TRUE, SKIM_DCW4_ISA_AUTO, &e);
    free(b);
    if (!g_net) { fprintf(stderr, "sg_dcw4: %s\n", e ? e->message : "load failed"); if (e) g_error_free(e); return 0; }
    skim_dcw4_stitch_config_default(&g_sc);
    const char *v = getenv("SG_DCW4_GATE_DB"); if (v) g_gate_db = atof(v);
    return 1;
}

typedef struct {
    double rate; unsigned N, hop;
    float *win, *tw_re, *tw_im, *sring;
    unsigned spos, sfill, since;
    float *ring; unsigned ring_frames; uint64_t frames_abs;
    float *tile;
    unsigned tick_frames, tick_phase, min_pending_f, hangover_f;
    int was_open; uint64_t last_open;
    double lvl_ema, env_lo, ratio_db, duty, wpm;
    int64_t word_first, word_last;            /* output frames of the word being read */
    signed char lev[256]; unsigned nlev;      /* each closed word's own SNR in 500 Hz (dB), -128 unmeasured */
    float word_cp[32]; int64_t word_cs[32], word_ce[32];   /* records: each character's posterior, frames */
    int64_t last_word_end;                    /* records: the last closed word's last output frame, -1 none */
    DitWord dw[DIT_POOL_N]; unsigned dw_at, dw_n;          /* records: the last words' dits (word_dit_text) */
    GString *recs;                            /* records since the last take: "first last body\n" a word */
    int gate, line_bin;
    SkimDcw4Stitch *st; double ofps; int64_t wb_frames, break_frames;
    char word[64]; unsigned wlen;
    char out[OUT_MAX]; unsigned olen;
    int text_since_break;
    float *hist; unsigned hist_cap, hist_pos, hist_fill;   /* sg_dcw4_set_history: the last samples, complex */
} Dc;

static unsigned g_reg;
static float *ring_row(Dc *c, uint64_t f) { return c->ring + (size_t)(f % c->ring_frames) * KEEP; }

void *sg_dcw4_new(double rate) {
    if (!g_net) return NULL;
    double nf = rate / BIN_HZ; unsigned N = (unsigned)llround(nf);
    if (fabs(nf - N) > 1e-6 || N < 8) return NULL;
    Dc *c = calloc(1, sizeof *c);
    c->rate = rate; c->N = N; c->hop = (unsigned)llround(rate * 0.016); if (!c->hop) c->hop = 1;
    c->win = malloc(N * sizeof(float)); c->tw_re = malloc(KEEP * N * sizeof(float)); c->tw_im = malloc(KEEP * N * sizeof(float));
    for (unsigned n = 0; n < N; n++) {
        c->win[n] = 0.5f - 0.5f * cosf(2.0f * (float)G_PI * (float)n / (float)N);
        for (int k = -HALF; k <= HALF; k++) {
            double a = 2.0 * G_PI * k * (double)n / N;
            c->tw_re[(k + HALF) * N + n] = (float)cos(a); c->tw_im[(k + HALF) * N + n] = (float)-sin(a);
        }
    }
    c->sring = calloc(2 * N, sizeof(float));
    if (g_hist_s > 0.0) {
        c->hist_cap = (unsigned)llround(g_hist_s * rate);
        c->hist = malloc((size_t)c->hist_cap * 2 * sizeof(float));
        if (!c->hist) c->hist_cap = 0;
    }
    double fps = rate / c->hop;
    c->ring_frames = (unsigned)llround((g_sc.max_segment_s + 2.0) * fps); if (c->ring_frames < 64) c->ring_frames = 64;
    c->ring = calloc((size_t)c->ring_frames * KEEP, sizeof(float));
    c->tile = calloc((size_t)c->ring_frames * SKIM_DCW4_BINS, sizeof(float));
    c->tick_frames = (unsigned)llround(g_sc.step_s * fps); if (!c->tick_frames) c->tick_frames = 1;
    c->tick_phase = (g_reg++ * 7u) % c->tick_frames;
    c->min_pending_f = (unsigned)llround(g_sc.min_pending_s * fps);
    c->hangover_f = (unsigned)llround((g_sc.freeze_guard_s + g_sc.right_ramp_s + 2.0 * g_sc.step_s) * fps);
    c->ofps = fps / STRIDE;
    c->st = skim_dcw4_stitch_new(&g_sc, c->ofps);
    c->wb_frames = (int64_t)ceil(g_sc.word_boundary_s * c->ofps);
    c->last_word_end = -1;
    c->recs = g_string_new(NULL);
    c->break_frames = (int64_t)ceil(g_break_s * c->ofps);
    return c;
}

void sg_dcw4_free(void *p) {
    Dc *c = p; if (!c) return;
    skim_dcw4_stitch_free(c->st);
    g_string_free(c->recs, TRUE);
    free(c->win); free(c->tw_re); free(c->tw_im); free(c->sring); free(c->ring); free(c->tile); free(c->hist); free(c);
}

static void out_add(Dc *c, const char *s) {
    size_t n = strlen(s);
    if (c->olen + n + 1 >= OUT_MAX) return;      /* a window's words are far fewer */
    memcpy(c->out + c->olen, s, n); c->olen += n; c->out[c->olen] = 0;
}
/* A word's own SNR in 500 Hz over its keyed frames (decode_cw_v4.c window_stats' formula on the word's
 * frames only): the line bin and its neighbours' power less the noise, the floor from the quiet bins. */
static signed char word_level(Dc *c) {
    /* CTC places a character at its end: the span starts after the word's first character, so back 10 frames */
    int64_t a = c->word_first * STRIDE - 10;
    uint64_t f0 = a > 0 ? (uint64_t)a : 0, f1 = (uint64_t)(c->word_last + 1) * STRIDE;
    if (f1 > c->frames_abs) f1 = c->frames_abs;
    if (f1 <= f0 || c->frames_abs - f0 >= c->ring_frames || c->env_lo <= 0) return -128;
    /* the word's own tone bin (the channel's line bin can move to a caller between windows) */
    double prof[KEEP] = {0};
    for (uint64_t f = f0; f < f1; f++) { const float *r = ring_row(c, f); for (int b = 0; b < KEEP; b++) prof[b] += r[b]; }
    int p = 1; for (int b = 2; b < KEEP - 1; b++) if (prof[b] > prof[p]) p = b;
    /* its peak frame: the 80 ms DFT is longer than a contest dit, a dah fills it */
    double flm = c->env_lo, nb = (4.0 / G_PI) * flm * flm, p3 = 0;
    for (uint64_t f = f0; f < f1; f++) {
        const float *r = ring_row(c, f);
        double q = 0;
        for (int b = p - 1; b <= p + 1; b++) q += (double)r[b] * r[b];
        if (q > p3) p3 = q;
    }
    if (p3 <= 0) return -128;
    double sig = (p3 - 3 * nb) / 1.5;
    double db = 10.0 * log10(fmax(sig, 1e-3 * nb) / nb) + 10.0 * log10(1.5 * BIN_HZ / 500.0);
    long v = lround(db);
    return (signed char)(v > 127 ? 127 : v < -127 ? -127 : v);
}

/* ---- records: each closed word as IonoSpotter's evidence extractor reads it (callev.h SkimCallevWord, the
 * SKIM_DCW4_WTAP line of decode_cw_v4.c's wtap_word, which these follow: morse_units, word_dit_text, record) */

/* A character's length in dit units, its inner gaps included; 0 = not a Morse character. */
static unsigned morse_units(char ch) {
    static const char *const M[] = {      /* in SKIM_DCW4_ALPHABET's order */
        "--..--", ".-.-.-", "-..-.", "-----", ".----", "..---", "...--", "....-", ".....", "-....",
        "--...", "---..", "----.", "..--..", ".-", "-...", "-.-.", "-..", ".", "..-.", "--.", "....",
        "..", ".---", "-.-", ".-..", "--", "-.", "---", ".--.", "--.-", ".-.", "...", "-", "..-",
        "...-", ".--", "-..-", "-.--", "--..",
    };
    G_STATIC_ASSERT(G_N_ELEMENTS(M) == sizeof(SKIM_DCW4_ALPHABET) - 1);
    const char *at = ch ? strchr(SKIM_DCW4_ALPHABET, ch) : NULL;
    if (!at) return 0;
    unsigned u = 0;
    for (const char *e = M[at - SKIM_DCW4_ALPHABET]; *e; e++) u += (*e == '-' ? 3 : 1) + (e[1] ? 1 : 0);
    return u;
}

/* The word's dit from its own text, in input frames (NAN: none): from the first character's spike to the last
 * one's the station sent every further character and the three dits before it; the channel's last words of the
 * same speed (within 20 %, DIT_POOL_S) are pooled in, and a word too short to say borrows the newest one's. */
static double word_dit_text(Dc *c, unsigned n) {
    double span = 0, units = 0;
    if (n >= 2) {
        for (unsigned i = 1; i < n; i++) {
            unsigned m = morse_units(c->word[i]);
            if (!m) { units = 0; break; }
            units += 3 + m;
        }
        span = (0.5 * (double)(c->word_cs[n - 1] + c->word_ce[n - 1]) - 0.5 * (double)(c->word_cs[0] + c->word_ce[0])) * STRIDE;
    }
    const double frame_s = (double)c->hop / c->rate;
    int own = units > 0 && span > 0;
    if (own) { double wpm = 1.2 / (span / units * frame_s); own = wpm >= 5.0 && wpm <= 60.0; }
    const int64_t now = c->word_last, keep = (int64_t)llround(DIT_POOL_S * c->ofps);
    double ref = own ? span / units : NAN;
    for (unsigned k = 0; !own && k < c->dw_n; k++) {
        const DitWord *e = &c->dw[(c->dw_at + DIT_POOL_N - 1 - k) % DIT_POOL_N];
        if (now < e->end || now - e->end > keep) break;
        ref = e->span / e->units;
        break;
    }
    if (!isfinite(ref)) return NAN;
    double ss = own ? span : 0, su = own ? units : 0;
    for (unsigned k = 0; k < c->dw_n; k++) {
        const DitWord *e = &c->dw[k];
        if (now - e->end > keep || now < e->end || fabs(e->span / e->units / ref - 1.0) > 0.2) continue;
        ss += e->span; su += e->units;
    }
    if (own) {
        c->dw[c->dw_at] = (DitWord){ span, units, now };
        c->dw_at = (c->dw_at + 1) % DIT_POOL_N;
        if (c->dw_n < DIT_POOL_N) c->dw_n++;
    }
    return su > 0 ? ss / su : NAN;
}

static void rec_num(GString *r, const char *key, double v, const char *fmt) {
    char b[G_ASCII_DTOSTR_BUF_SIZE];
    if (isfinite(v)) g_string_append_printf(r, ",\"%s\":%s", key, g_ascii_formatd(b, sizeof b, fmt, v));
    else g_string_append_printf(r, ",\"%s\":null", key);
}

/* The closed word's record body (the JSON line without its "d0"/"d1", which the take adds): its text, frames,
 * each character's level and offset, the word's level, floor, offset and dit, and the network's rows. */
static void record(Dc *c, signed char wlev) {
    const int64_t first = c->word_first, last = c->word_last;
    const unsigned n = c->wlen < 32 ? c->wlen : 32;
    GString *r = g_string_new(NULL);
    char b1[G_ASCII_DTOSTR_BUF_SIZE];
    g_string_append_printf(r, "\"w\":\"%s\",\"fix\":\"\",\"ff\":%" G_GINT64_FORMAT ",\"fl\":%" G_GINT64_FORMAT
                           ",\"gap\":%" G_GINT64_FORMAT, c->word, first, last,
                           c->last_word_end >= 0 ? first - c->last_word_end : (int64_t)-1);
    g_string_append(r, ",\"cp\":[");
    for (unsigned i = 0; i < n; i++)
        g_string_append_printf(r, "%s%s", i ? "," : "", g_ascii_formatd(b1, sizeof b1, "%.3f", c->word_cp[i]));
    g_string_append(r, "],\"cs\":[");
    for (unsigned i = 0; i < n; i++)
        g_string_append_printf(r, "%s%" G_GINT64_FORMAT ",%" G_GINT64_FORMAT, i ? "," : "",
                               c->word_cs[i] - first, c->word_ce[i] - first);
    g_string_append_c(r, ']');
    /* the word's own line while still in the ring: a CTC character fires at its end, so character i was keyed
     * after the spike before it; the first one as long before its spike as the second took after it */
    uint64_t ce[32] = {0};
    for (unsigned i = 0; i < n; i++) ce[i] = (uint64_t)((c->word_ce[i] > 0 ? c->word_ce[i] : 0) + 1) * STRIDE;
    const uint64_t lead = n > 1 && ce[1] > ce[0] ? ce[1] - ce[0] : 12;
    const uint64_t w1 = (uint64_t)(last + 1) * STRIDE, w0 = ce[0] > lead ? ce[0] - lead : 0;
    const double dit_text = word_dit_text(c, n);
    if (!(w1 > w0 && w1 <= c->frames_abs && c->frames_abs - w0 < c->ring_frames)) {
        if (isfinite(dit_text)) rec_num(r, "dit", dit_text * c->hop / c->rate * 1e3, "%.2f");
    } else {
        double prof[KEEP] = {0};
        for (uint64_t f = w0; f < w1; f++) { const float *row = ring_row(c, f); for (int b = 0; b < KEEP; b++) prof[b] += row[b]; }
        int p = 0; for (int b = 1; b < KEEP; b++) if (prof[b] > prof[p]) p = b;
        double fs = 0; unsigned fn = 0;
        for (int b = 0; b < KEEP; b++) if (b - p >= 3 || p - b >= 3) { fs += prof[b]; fn++; }
        const double T = (double)(w1 - w0), floorv = fn ? fs / fn / T : 1e-12;
        double mx = 0; for (uint64_t f = w0; f < w1; f++) mx = fmax(mx, (double)ring_row(c, f)[p]);
        const double thr = 0.5 * (mx + floorv);
        double a[3] = {0, 0, 0}, on_sum = 0; unsigned on = 0, runs[64], nr = 0, run = 0;
        for (uint64_t f = w0; f <= w1; f++) {
            const int k = f < w1 && ring_row(c, f)[p] > thr;
            if (k) {
                const float *row = ring_row(c, f);
                on_sum += row[p]; on++; run++;
                if (p > 0 && p < KEEP - 1) for (int j = 0; j < 3; j++) a[j] += row[p - 1 + j];
                continue;
            }
            if (run && nr < G_N_ELEMENTS(runs)) runs[nr++] = run;
            run = 0;
        }
        double off = NAN;
        if (on && p > 0 && p < KEEP - 1) {
            const double l = log(fmax(a[0], 1e-12)), m = log(fmax(a[1], 1e-12)), rr = log(fmax(a[2], 1e-12));
            const double den = l - 2.0 * m + rr;
            const double delta = den != 0.0 ? CLAMP(0.5 * (l - rr) / den, -0.5, 0.5) : 0.0;
            off = ((double)p - HALF + delta) * BIN_HZ;
        } else if (on) off = ((double)p - HALF) * BIN_HZ;
        /* each character's own level and offset (a glued word may hold two voices: the runner's TEST, the
         * caller's call) */
        GString *cl = g_string_new(NULL), *co = g_string_new(NULL);
        for (unsigned i = 0; i < n; i++) {
            const uint64_t c0 = i ? ce[i - 1] : w0, c1 = ce[i] < w1 ? ce[i] : w1;
            double cprof[KEEP] = {0};
            for (uint64_t f = c0 > w0 ? c0 : w0; f < c1; f++) { const float *row = ring_row(c, f); for (int b = 0; b < KEEP; b++) cprof[b] += row[b]; }
            int pp = 0; for (int b = 1; b < KEEP; b++) if (cprof[b] > cprof[pp]) pp = b;
            const int ppc = CLAMP(pp, 1, KEEP - 2);
            double s3[3] = {0, 0, 0}, sm = 0, cmx = 0; unsigned k = 0;
            for (uint64_t f = c0 > w0 ? c0 : w0; f < c1; f++) cmx = fmax(cmx, (double)ring_row(c, f)[pp]);
            const double cthr = 0.5 * (cmx + floorv);
            for (uint64_t f = c0 > w0 ? c0 : w0; f < c1; f++) {
                const float *row = ring_row(c, f);
                if (row[pp] <= cthr || cmx < 2.0 * floorv) continue;
                sm += row[pp];
                for (int j = 0; j < 3; j++) s3[j] += row[ppc - 1 + j];
                k++;
            }
            if (!k) { g_string_append_printf(cl, "%snull", i ? "," : ""); g_string_append_printf(co, "%snull", i ? "," : ""); continue; }
            const double l = log(fmax(s3[0], 1e-12)), m = log(fmax(s3[1], 1e-12)), rr = log(fmax(s3[2], 1e-12));
            const double den = l - 2.0 * m + rr;
            const double delta = den != 0.0 ? CLAMP(0.5 * (l - rr) / den, -0.5, 0.5) : 0.0;
            g_string_append_printf(cl, "%s%s", i ? "," : "", g_ascii_formatd(b1, sizeof b1, "%.1f", 20.0 * log10(fmax(sm / k, 1e-12))));
            g_string_append_printf(co, "%s%s", i ? "," : "", g_ascii_formatd(b1, sizeof b1, "%.1f", ((double)ppc - HALF + delta) * BIN_HZ));
        }
        g_string_append_printf(r, ",\"cl\":[%s],\"co\":[%s]", cl->str, co->str);
        g_string_free(cl, TRUE); g_string_free(co, TRUE);
        /* the dit: the word's text over its length; a single character has only its runs */
        double dit = dit_text;
        if (n < 2 && nr >= 2) {
            unsigned s[64]; memcpy(s, runs, nr * sizeof *s);
            for (unsigned i = 1; i < nr; i++) { unsigned v = s[i], j = i; for (; j > 0 && s[j - 1] > v; j--) s[j] = s[j - 1]; s[j] = v; }
            const double ref = s[(nr - 1) / 3 / 2];
            double sum = 0; unsigned k = 0;
            for (unsigned i = 0; i < nr; i++) if (s[i] <= 1.5 * ref + 0.5) { sum += s[i]; k++; }
            dit = k ? sum / k : NAN;
            const double wpm = isfinite(dit) && dit > 0 ? 1.2 / (dit * c->hop / c->rate) : 0.0;
            if (wpm < 5.0 || wpm > 60.0) dit = NAN;
        }
        rec_num(r, "lvl", on ? 20.0 * log10(fmax(on_sum / on, 1e-12)) : NAN, "%.2f");
        rec_num(r, "flo", 20.0 * log10(fmax(floorv, 1e-12)), "%.2f");
        rec_num(r, "off", off, "%.2f");
        rec_num(r, "dit", isfinite(dit) ? dit * c->hop / c->rate * 1e3 : NAN, "%.2f");
        g_string_append_printf(r, ",\"on\":%u,\"nr\":%u", on, nr);
    }
    rec_num(r, "wsnr", wlev == -128 ? NAN : (double)wlev, "%.2f");   /* ours: the word's own SNR in 500 Hz */
    rec_num(r, "wwpm", c->wpm, "%.1f");
    /* the rows: the stitched log-posteriors over the word +- CALL_MARGIN_F, q = round(-4 logp), 255 = gone */
    const int64_t r0 = first - CALL_MARGIN_F, r1 = last + CALL_MARGIN_F;
    const unsigned nrows = (unsigned)(r1 - r0 + 1);
    if (nrows <= 4096) {
        guchar *q = g_new(guchar, (gsize)nrows * NC);
        for (unsigned i = 0; i < nrows; i++) {
            const float *row = skim_dcw4_stitch_row(c->st, r0 + i);
            for (int k = 0; k < NC; k++) q[(gsize)i * NC + k] = row ? (guchar)CLAMP(lrintf(-4.0f * row[k]), 0, 254) : 255;
        }
        gchar *b64 = g_base64_encode(q, (gsize)nrows * NC);
        g_string_append_printf(r, ",\"r0\":%d,\"rows\":\"%s\"", (int)(r0 - first), b64);
        g_free(b64); g_free(q);
    }
    g_string_append_printf(c->recs, "%" G_GINT64_FORMAT " %" G_GINT64_FORMAT " %s\n", first, last, r->str);
    g_string_free(r, TRUE);
}

/* Records on or off for every channel (deepcw_callev). */
void sg_dcw4_set_records(int on) { g_records = on != 0; }

/* The wide judge (deepcw_wide_judge): each channel made after this keeps its last `seconds` of samples. */
void sg_dcw4_set_history(double seconds) { g_hist_s = seconds > 0.0 ? seconds : 0.0; }

/* The channel's last samples, oldest first, complex (I, Q) at its rate: up to max of them into out (2*max floats).
 * Returns how many; 0 without history. */
int sg_dcw4_history(void *p, float *out, int max) {
    Dc *c = p; if (!c || !c->hist || max <= 0) return 0;
    unsigned n = c->hist_fill < (unsigned)max ? c->hist_fill : (unsigned)max;
    unsigned start = (c->hist_pos + c->hist_cap - n) % c->hist_cap;
    for (unsigned k = 0; k < n; k++) {
        unsigned j = (start + k) % c->hist_cap;
        out[2 * k] = c->hist[2 * j]; out[2 * k + 1] = c->hist[2 * j + 1];
    }
    return (int)n;
}

/* The records closed since the last take, one a line, each a whole JSON object with "d0"/"d1": how long ago
 * (s) its first and last character were keyed, counted from now (the take) -- into out (max bytes); returns the
 * length (0: none, or out too small: kept for the next take). */
int sg_dcw4_take_records(void *p, char *out, int max) {
    Dc *c = p; if (!c || max <= 0 || !c->recs->len) { if (max > 0) out[0] = 0; return 0; }
    const double now = (double)(c->frames_abs / STRIDE);
    GString *o = g_string_new(NULL);
    char b0[G_ASCII_DTOSTR_BUF_SIZE], b1[G_ASCII_DTOSTR_BUF_SIZE];
    for (char *l = c->recs->str; *l;) {
        char *e = strchr(l, '\n'); if (!e) break;
        int64_t first = 0, last = 0; int used = 0;
        if (sscanf(l, "%" G_GINT64_FORMAT " %" G_GINT64_FORMAT " %n", &first, &last, &used) == 2 && used > 0)
            g_string_append_printf(o, "{\"d0\":%s,\"d1\":%s,%.*s}\n",
                                   g_ascii_formatd(b0, sizeof b0, "%.3f", (now - (double)first) / c->ofps),
                                   g_ascii_formatd(b1, sizeof b1, "%.3f", (now - (double)last) / c->ofps),
                                   (int)(e - l - used), l + used);
        l = e + 1;
    }
    int n = 0;
    if ((int)o->len < max) { memcpy(out, o->str, o->len + 1); n = (int)o->len; g_string_truncate(c->recs, 0); }
    else out[0] = 0;
    g_string_free(o, TRUE);
    return n;
}

static void close_word(Dc *c) {
    if (!c->wlen) return;
    c->word[c->wlen] = 0; out_add(c, c->word); out_add(c, " ");
    signed char wl = word_level(c);
    if (c->nlev < sizeof c->lev) c->lev[c->nlev++] = wl;
    if (g_records) record(c, wl);
    c->last_word_end = c->word_last;
    c->wlen = 0; c->text_since_break = 1;
}
static void over_break(Dc *c) { skim_dcw4_stitch_forget(c->st); c->text_since_break = 0; }

static void apply(Dc *c, const float *logp, unsigned To, int64_t s, int final) {
    if (To) skim_dcw4_stitch_add_window(c->st, s, logp, To, final);
    SkimDcw4Take t;
    skim_dcw4_stitch_take(c->st, final, &t);
    if (t.n_spans) {
        if (t.starts_word) close_word(c);
        int64_t first = -1, last = -1; unsigned letters = 0;
        for (unsigned i = 0; i < t.n_spans; i++) {
            const SkimDcw4Span *sp = &t.spans[i];
            if (sp->cls == SKIM_DCW4_SPACE) { close_word(c); continue; }
            if (first < 0) first = sp->start;
            last = sp->end; letters++;
            if (!c->wlen) c->word_first = sp->start;
            c->word_last = sp->end;
            if (c->wlen < 32) { c->word_cp[c->wlen] = sp->p; c->word_cs[c->wlen] = sp->start; c->word_ce[c->wlen] = sp->end; }
            if (c->wlen < sizeof c->word - 1) c->word[c->wlen++] = SKIM_DCW4_ALPHABET[sp->cls];
        }
        /* PARIS (decode_cw_v4.c apply): 12 x characters / s over the committed stretch */
        double secs = (double)(last - first + 1) / c->ofps;
        if (letters >= 6 && secs >= 2.0) {
            double wpm = 12.0 * letters / secs;
            if (wpm >= 5.0 && wpm <= 60.0) c->wpm = wpm;
        }
    }
    int64_t blank = skim_dcw4_stitch_blank_frames(c->st);
    if (t.ends_word || final || blank >= c->wb_frames) close_word(c);
    if (!c->wlen && (blank >= c->break_frames || final)) over_break(c);
}

static void window_stats(Dc *c, uint64_t w0, uint64_t w1) {
    unsigned T = (unsigned)(w1 - w0);
    double prof[KEEP] = {0};
    for (uint64_t f = w0; f < w1; f++) { const float *r = ring_row(c, f); for (int b = 0; b < KEEP; b++) prof[b] += r[b]; }
    int p = 0; for (int b = 1; b < KEEP; b++) if (prof[b] > prof[p]) p = b;
    double fs = 0; unsigned fn = 0;
    for (int b = 0; b < KEEP; b++) if (b - p >= 3 || p - b >= 3) { fs += prof[b]; fn++; }
    double line = prof[p] / T, floorv = fn ? fs / fn / T : 1e-12;
    c->ratio_db = 20.0 * log10(fmax(line, 1e-12) / fmax(floorv, 1e-12));
    double mx = 0; for (uint64_t f = w0; f < w1; f++) mx = fmax(mx, ring_row(c, f)[p]);
    double thr = 0.5 * (mx + floorv); unsigned on = 0;
    for (uint64_t f = w0; f < w1; f++) on += ring_row(c, f)[p] > thr;
    c->duty = (double)on / T;
    /* the speed from the keying (decode_cw_v4.c window_stats, OK1BR's): the dit is the first well-populated
     * length of the line's on-runs, 1-frame glitches out, refined over its +-1 neighbours */
    if (c->ratio_db >= g_gate_db && on >= 6) {
        unsigned hist[16] = {0}, run = 0;
        for (uint64_t f = w0; f <= w1; f++) {
            int k = f < w1 && ring_row(c, f)[p] > thr;
            if (k) { run++; continue; }
            if (run >= 2 && run < 16) hist[run]++;
            run = 0;
        }
        unsigned mode = 0, dit = 0;
        for (unsigned L = 2; L < 9; L++) if (hist[L] > hist[mode]) mode = L;
        for (unsigned L = 2; L < 9; L++) if (hist[L] >= 3 && hist[L] * 5 >= hist[mode] * 2) { dit = L; break; }
        if (dit) {
            double sm = 0; unsigned n = 0;
            for (unsigned L = dit - 1; L <= dit + 1 && L < 16; L++) { sm += (double)L * hist[L]; n += hist[L]; }
            double wpm = 1.2 / ((sm / n) * c->hop / c->rate);
            if (wpm >= 5.0 && wpm <= 60.0) c->wpm = wpm;
        }
    }
    c->gate = c->ratio_db >= g_gate_db && c->duty >= 0.03 && c->duty <= 0.97;
    c->line_bin = p < 1 ? 1 : p > KEEP - 2 ? KEEP - 2 : p;
}

static void window(Dc *c, int final) {
    uint64_t E = c->frames_abs - c->frames_abs % STRIDE;
    int64_t end_out = (int64_t)(E / STRIDE);
    int64_t s = skim_dcw4_stitch_window_start(c->st, end_out);
    int64_t ring_lo = E > c->ring_frames ? (int64_t)((E - c->ring_frames + 1) / STRIDE) : 0;
    if (s < ring_lo) s = ring_lo;
    if (s >= end_out) return;
    uint64_t w0 = (uint64_t)s * STRIDE;
    window_stats(c, w0, E);
    if (!final) {
        if (c->gate) { c->was_open = 1; c->last_open = E; }
        int hang = c->was_open && E - c->last_open < c->hangover_f;
        if (!c->gate && !hang) { close_word(c); over_break(c); return; }
    }
    unsigned T = (unsigned)(E - w0);
    for (unsigned t = 0; t < T; t++) { const float *r = ring_row(c, w0 + t); for (int k = 0; k < 3; k++) c->tile[(size_t)t * 3 + k] = r[c->line_bin - 1 + k]; }
    skim_dcw4_normalize(c->tile, (gsize)T * 3);
    unsigned To = skim_dcw4_output_frames(T);
    float *logp = malloc((size_t)To * NC * sizeof(float));
    skim_dcw4_net_run(g_net, c->tile, T, logp, SKIM_DCW4_ISA_AUTO);
    apply(c, logp, To, s, final);
    free(logp);
}

static void frame(Dc *c) {
    float *row = ring_row(c, c->frames_abs);
    for (int b = 0; b < KEEP; b++) {
        const float *tr = c->tw_re + (size_t)b * c->N, *ti = c->tw_im + (size_t)b * c->N;
        float re = 0, im = 0; unsigned idx = c->spos;
        for (unsigned n = 0; n < c->N; n++) {
            float w = c->win[n], x = c->sring[2 * idx] * w, y = c->sring[2 * idx + 1] * w;
            re += x * tr[n] - y * ti[n]; im += x * ti[n] + y * tr[n];
            idx = idx + 1 == c->N ? 0 : idx + 1;
        }
        row[b] = sqrtf(re * re + im * im);
    }
    {   /* the floor: the quiet bins of the middle seven, as decode_cw_v4.c's frame() */
        int pk = 0; for (int b = 1; b < KEEP; b++) if (row[b] > row[pk]) pk = b;
        float sum = 0; unsigned nfl = 0;
        for (int b = HALF - 3; b <= HALF + 3; b++) if (b - pk >= 2 || pk - b >= 2) { sum += row[b]; nfl++; }
        float fl = nfl ? sum / nfl : row[pk];
        if (c->env_lo <= 0.0) c->env_lo = fl; else c->env_lo += 0.01 * (fl - c->env_lo);
    }
    c->frames_abs++;
    if ((c->frames_abs + c->tick_phase) % c->tick_frames == 0 && c->frames_abs >= c->min_pending_f) window(c, 0);
}

/* n complex samples (re, im interleaved) at the channel's rate. */
void sg_dcw4_push(void *p, const float *iq, int n) {
    Dc *c = p; if (!c) return;
    for (int i = 0; i < n; i++) {
        if (c->hist) {
            c->hist[2 * c->hist_pos] = iq[2 * i]; c->hist[2 * c->hist_pos + 1] = iq[2 * i + 1];
            c->hist_pos = (c->hist_pos + 1) % c->hist_cap;
            if (c->hist_fill < c->hist_cap) c->hist_fill++;
        }
        unsigned w = (c->spos + c->sfill) % c->N;
        c->sring[2 * w] = iq[2 * i]; c->sring[2 * w + 1] = iq[2 * i + 1];
        if (c->sfill < c->N) c->sfill++; else c->spos = (c->spos + 1) % c->N;
        if (c->sfill == c->N && ++c->since >= c->hop) { c->since = 0; frame(c); }
    }
}

/* The words closed since the last take, "W1 W2 ", into out (max bytes), and each word's level into lev
 * (*nlev of them, max maxlev; 0 when they do not match the words); returns the text's length. */
int sg_dcw4_take(void *p, char *out, int max, signed char *lev, int maxlev, int *nlev) {
    Dc *c = p; if (!c || max <= 0) return 0;
    int n = (int)c->olen < max - 1 ? (int)c->olen : max - 1;
    memcpy(out, c->out, n); out[n] = 0;
    int words = 0; for (int i = 0; i < n; i++) if (out[i] != ' ' && (i == 0 || out[i - 1] == ' ')) words++;
    *nlev = (words == (int)c->nlev && words <= maxlev) ? words : 0;
    if (*nlev) memcpy(lev, c->lev, (size_t)*nlev);
    c->olen = 0; c->out[0] = 0; c->nlev = 0;
    return n;
}

/* The channel's speed from its keying (WPM), 0 before a keyed window measured one. */
int sg_dcw4_wpm(void *p) { Dc *c = p; return c ? (int)lround(c->wpm) : 0; }
