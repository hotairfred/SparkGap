/* sg_callev.c — IonoSpotter's evidence extractor (callev.c, Dan Pech OK1HRA) for SparkGap's Python.
 *
 * One extractor a band. DeepCW's channel (dcw4/sg_dcw4.c) writes each closed word as the extractor's word record
 * (decode_cw_v4.c's SKIM_DCW4_WTAP line); Python hands the records here with when they reached it (te, seconds),
 * the bin's frequency (Hz) and a slot number, and takes the extractor's spots back as text lines:
 *   "<t> <hz> <call> <snr_db> <wpm>\n"
 *
 * Part of SparkGap. GPL-3.0-or-later. */
#include <math.h>
#include <stdio.h>
#include <string.h>
#include <glib.h>
#include "callev.h"
#include "callsign.h"

typedef struct {
    SkimCallev *x;
    GString *spots;
} SgCallev;

static void on_spot(const SkimCallevSpot *s, gpointer user) {
    SgCallev *g = user;
    if (s->caller) return;                              /* only the frequency owners' spots */
    g_string_append_printf(g->spots, "%.3f %.1f %s %.1f %.1f\n", s->t, s->hz, s->call,
                           isfinite(s->snr_db) ? s->snr_db : 0.0, isfinite(s->wpm) ? s->wpm : 0.0);
}

/* MASTER.SCP, the extractor's dictionary (once a process); 1 ok. */
int sg_callev_load_scp(const char *path) {
    GError *e = NULL;
    if (skim_callsign_dict_load(path, &e)) return 1;
    fprintf(stderr, "sg_callev: MASTER.SCP %s: %s\n", path, e ? e->message : "?");
    if (e) g_error_free(e);
    return 0;
}

/* preset: "fast", "balanced", "strict" or "v2" (callev.h); NULL on a bad name. */
void *sg_callev_new(const char *preset) {
    SkimCallevPreset p;
    if (!skim_callev_preset_parse(preset, &p)) return NULL;
    SgCallev *g = g_new0(SgCallev, 1);
    g->spots = g_string_new(NULL);
    g->x = skim_callev_new(p, on_spot, g);
    return g;
}

void sg_callev_free(void *p) {
    SgCallev *g = p;
    if (!g) return;
    skim_callev_free(g->x);
    g_string_free(g->spots, TRUE);
    g_free(g);
}

/* One word record (a JSON line, its "d0"/"d1" ages from when it reached the extractor) at te; 1 fed. */
int sg_callev_feed(void *p, const char *rec, double te, double hz, unsigned slot) {
    SgCallev *g = p;
    if (!g) return 0;
    SkimCallevWord *w = skim_callev_word_parse(rec);
    if (!w) return 0;
    w->te = te;
    w->t0 = te - w->d0;
    w->t1 = te - w->d1;
    w->hz = hz;
    if (!isfinite(w->fhz)) w->fhz = hz;
    w->slot = slot;
    skim_callev_feed(g->x, &w, 1);                      /* takes the word */
    return 1;
}

void sg_callev_tick(void *p, double now) { SgCallev *g = p; if (g) skim_callev_tick(g->x, now); }

/* The spots since the last take, as lines into out (max bytes); returns their length. */
int sg_callev_take(void *p, char *out, int max) {
    SgCallev *g = p;
    if (!g || max <= 0) return 0;
    int n = (int)g->spots->len < max - 1 ? (int)g->spots->len : max - 1;
    memcpy(out, g->spots->str, (size_t)n);
    out[n] = 0;
    g_string_erase(g->spots, 0, n);
    return n;
}
