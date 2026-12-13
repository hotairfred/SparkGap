/* dcw4_enc_sse.c — the DeepCW v2 narrow encoder on SSE2, x86-64's baseline
 * (CPUs without AVX2: Intel before Haswell, the Atom-class Celerons and
 * Pentiums up to Jasper Lake, AMD before Excavator). Each 8-lane vector is
 * two __m128; x86-64 has 16 vector registers, so the GEMM and attention
 * blocks are 2 rows. No FMA: a · b + c rounds twice. A C port of SDRIAK's
 * deepcw_narrow_kernel_sse.cpp (bubnikv/sdriak 850a08d).
 *
 * The C++ original: Vojtěch Bubník OK1IAK (SDRIAK, GPL-3.0-or-later).
 * Part of IonoSpotter. GPL-3.0-or-later.
 */
#include "dcw4_cf.h"

#if defined(__SSE2__)

#include "nn_v8_sse.h"

#define CF_ENCODE dcw4_encode_sse
#define CF_MATMUL dcw4_matmul_sse
#define CF_ROWS 2
#include "conformer.inc"

int dcw4_sse_compiled(void) { return 1; }

#else

void dcw4_encode_sse(const Dcw4Net *n, const float *f, const float *p, unsigned t, float *l,
                     float *w) { (void)n; (void)f; (void)p; (void)t; (void)l; (void)w; }
void dcw4_matmul_sse(const float *x, unsigned m, unsigned k, const float *w, unsigned n,
                     const float *b, float *y) {
  (void)x; (void)m; (void)k; (void)w; (void)n; (void)b; (void)y;
}
int dcw4_sse_compiled(void) { return 0; }

#endif
