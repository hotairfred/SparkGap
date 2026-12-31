/* dcw4_enc_avx512.c — the DeepCW v2 narrow encoder on AVX-512 (16 lanes, one
 * __m512): conformer16.inc, bit for bit the AVX2 encoder's logits. This
 * library alone is compiled with -mavx512*; dcw4_kernel.c runs it only where
 * the CPU has them. A GEMM block: 64 columns (the model's width) × 6 rows,
 * 24 accumulators.
 *
 * After Vojtěch Bubník OK1IAK's encoder (SDRIAK, GPL-3.0-or-later).
 * Copyright (C) 2026 Dan Pech OK1HRA.
 * Part of IonoSpotter. GPL-3.0-or-later.
 */
#include "dcw4_cf.h"

#if defined(__AVX512F__) && defined(__AVX512DQ__) && defined(__AVX512VL__) && defined(__FMA__)

#include "nn_v16_avx512.h"

#define CF_ENCODE  dcw4_encode_avx512
#define CF_MATMUL  dcw4_matmul_avx512
#define CW_GEMM_NV 4
#define CW_ROWS    6
#define CW_KEY_NV  4
#include "conformer16.inc"

int dcw4_avx512_compiled(void) { return 1; }

#else

void dcw4_encode_avx512(const Dcw4Net *n, const float *f, const float *p, unsigned t, float *l,
                       float *w) { (void)n; (void)f; (void)p; (void)t; (void)l; (void)w; }
void dcw4_matmul_avx512(const float *x, unsigned m, unsigned k, const float *w, unsigned n,
                       const float *b, float *y) {
  (void)x; (void)m; (void)k; (void)w; (void)n; (void)b; (void)y;
}
int dcw4_avx512_compiled(void) { return 0; }

#endif
