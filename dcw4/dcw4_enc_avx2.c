/* dcw4_enc_avx2.c — the DeepCW v2 narrow encoder on AVX2 + FMA (8 lanes,
 * one __m256). This file alone is compiled with -mavx2 -mfma; dcw4_kernel.c
 * runs it only where the CPU has both. A C port of SDRIAK's
 * deepcw_narrow_kernel_avx2.cpp (bubnikv/sdriak 850a08d).
 *
 * The C++ original: Vojtěch Bubník OK1IAK (SDRIAK, GPL-3.0-or-later).
 * Part of IonoSpotter. GPL-3.0-or-later.
 */
#include "dcw4_cf.h"

#if defined(__AVX2__) && defined(__FMA__)

#include "nn_v8_avx2.h"

#define CF_ENCODE dcw4_encode_avx2
#define CF_MATMUL dcw4_matmul_avx2
#include "conformer.inc"

int dcw4_avx2_compiled(void) { return 1; }

#else

void dcw4_encode_avx2(const Dcw4Net *n, const float *f, const float *p, unsigned t, float *l,
                      float *w) { (void)n; (void)f; (void)p; (void)t; (void)l; (void)w; }
void dcw4_matmul_avx2(const float *x, unsigned m, unsigned k, const float *w, unsigned n,
                      const float *b, float *y) {
  (void)x; (void)m; (void)k; (void)w; (void)n; (void)b; (void)y;
}
int dcw4_avx2_compiled(void) { return 0; }

#endif
