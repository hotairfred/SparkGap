/* sg_dcw4_isa_test.c — DeepCW's network on every instruction set this CPU runs, the same input: each must give
 * AVX2's logits bit for bit where IonoSpotter says it does (AVX-512), and the run's AVX2 logits can be written
 * out to compare two builds (`make dcw4-isa-test`; `./dcw4_isa_test WEIGHTS [OUT]`). Exit 0: the same bits, or
 * nothing to compare on this CPU (said so); 1: a difference; 2: a setup error.
 *
 * SparkGap's (GPL-3.0-or-later). */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <gio/gio.h>
#include "dcw4_kernel.h"

#ifndef SKIM_DCW4_ISAS
#define SKIM_DCW4_ISAS 3              /* the kernel before AVX-512: at most three */
#endif

#define T 1000                        /* input frames: one window of 16 s */

/* IonoSpotter builds its weights in (a GResource); SparkGap loads the file, so the built-in one is never asked. */
GResource *skim_dcw4_weights_get_resource(void);
GResource *skim_dcw4_weights_get_resource(void) { return NULL; }

static float *run(const guint8 *blob, gsize len, SkimDcw4Isa isa, guint *n_out) {
    GError *e = NULL;
    SkimDcw4Net *net = skim_dcw4_net_new(blob, len, TRUE, isa, &e);
    if (!net) { fprintf(stderr, "%s: %s\n", skim_dcw4_isa_name(isa), e ? e->message : "load failed"); exit(2); }
    float *tile = malloc(sizeof(float) * T * SKIM_DCW4_BINS);   /* T frames of the network's bins, as sg_dcw4.c */
    uint32_t r = 12345;               /* a keyed tone over noise, the same every run */
    for (guint i = 0; i < T * SKIM_DCW4_BINS; i++) {
        r = r * 1664525u + 1013904223u;
        float noise = (float)(r >> 8) / (float)(1u << 24);
        tile[i] = noise + ((i / SKIM_DCW4_BINS) % 40 < 12 && i % SKIM_DCW4_BINS == 1 ? 8.0f : 0.0f);
    }
    skim_dcw4_normalize(tile, (gsize)T * SKIM_DCW4_BINS);
    guint to = skim_dcw4_output_frames(T);
    float *logp = calloc((size_t)to * SKIM_DCW4_CLASSES, sizeof(float));
    skim_dcw4_net_run(net, tile, T, logp, isa);
    skim_dcw4_net_free(net);
    free(tile);
    *n_out = to * SKIM_DCW4_CLASSES;
    return logp;
}

int main(int argc, char **argv) {
    if (argc < 2) { fprintf(stderr, "usage: %s WEIGHTS [OUT]\n", argv[0]); return 2; }
    gchar *blob; gsize len; GError *e = NULL;
    if (!g_file_get_contents(argv[1], &blob, &len, &e)) { fprintf(stderr, "%s\n", e->message); return 2; }
    SkimDcw4Isa have[SKIM_DCW4_ISAS];
    guint n = skim_dcw4_isas_available(have), avx2 = n;
    for (guint i = 0; i < n; i++) if (have[i] == SKIM_DCW4_ISA_AVX2) avx2 = i;
    printf("instruction sets:");
    for (guint i = 0; i < n; i++) printf(" %s", skim_dcw4_isa_name(have[i]));
    printf("\n");
    if (avx2 == n) { printf("no AVX2 on this CPU: nothing to compare\n"); return 0; }
    guint na; float *ref = run((const guint8 *)blob, len, SKIM_DCW4_ISA_AVX2, &na);
    if (argc > 2) {
        FILE *f = fopen(argv[2], "wb");
        if (!f || fwrite(ref, sizeof(float), na, f) != na) { fprintf(stderr, "cannot write %s\n", argv[2]); return 2; }
        fclose(f);
        printf("avx2 logits written: %s (%u floats)\n", argv[2], na);
    }
    int bad = 0, compared = 0;
    for (guint i = 0; i < n; i++) {
        if (strcmp(skim_dcw4_isa_name(have[i]), "avx512") != 0) continue;   /* the one said to match AVX2 */
        guint nb; float *got = run((const guint8 *)blob, len, have[i], &nb);
        compared = 1;
        if (nb != na || memcmp(ref, got, sizeof(float) * na) != 0) {
            guint k = 0; while (k < na && ref[k] == got[k]) k++;
            printf("avx512 differs from avx2 at logit %u: %.9g vs %.9g\n", k, ref[k], got[k]); bad = 1;
        } else printf("avx512: the same bits as avx2 (%u logits)\n", na);
        free(got);
    }
    if (!compared) printf("no AVX-512 on this CPU: nothing to compare\n");
    free(ref); g_free(blob);
    return bad;
}
