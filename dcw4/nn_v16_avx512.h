/* nn_v16_avx512.h — the 16-lane half of the vector API conformer16.inc is
 * written against: AVX-512 F + DQ + VL, one __m512 a vector; the 8-lane half
 * is nn_v8_avx2.h, unchanged. Compile only with -mavx512f -mavx512dq
 * -mavx512vl -mavx2 -mfma.
 *
 * Every function is nn_v8_avx2.h's on two of its vectors at once, lane for
 * lane the same bits: wexp the same polynomial in the same order, wrcp the
 * same 12-bit estimate (rcpps on each half — AVX-512's own rcp14 is another
 * estimate) and the same Newton step.
 *
 * The 8-lane original: Vojtěch Bubník OK1IAK (SDRIAK, GPL-3.0-or-later).
 * Copyright (C) 2026 Dan Pech OK1HRA.
 * Part of IonoSpotter. GPL-3.0-or-later.
 */
#pragma once

#include "nn_v8_avx2.h"

typedef __m512 V16;

static inline V16 wzero(void) { return _mm512_setzero_ps(); }
static inline V16 wload(const float *p) { return _mm512_loadu_ps(p); }
static inline void wstore(float *p, V16 a) { _mm512_storeu_ps(p, a); }
static inline V16 wset1(float x) { return _mm512_set1_ps(x); }
static inline V16 wadd(V16 a, V16 b) { return _mm512_add_ps(a, b); }
static inline V16 wsub(V16 a, V16 b) { return _mm512_sub_ps(a, b); }
static inline V16 wmul(V16 a, V16 b) { return _mm512_mul_ps(a, b); }
static inline V16 wmax(V16 a, V16 b) { return _mm512_max_ps(a, b); }
static inline V16 wfma(V16 a, V16 b, V16 c) { return _mm512_fmadd_ps(a, b, c); }
/* the low n lanes (n < 16: the rest zero, or not written) */
static inline V16 wload_n(const float *p, int n) {
  return _mm512_maskz_loadu_ps((__mmask16)((1u << n) - 1u), p);
}
static inline void wstore_n(float *p, V16 a, int n) {
  _mm512_mask_storeu_ps(p, (__mmask16)((1u << n) - 1u), a);
}
static inline V8 wlo(V16 a) { return _mm512_castps512_ps256(a); }
static inline V8 whi(V16 a) { return _mm512_extractf32x8_ps(a, 1); }
static inline V16 wjoin(V8 lo, V8 hi) {
  return _mm512_insertf32x8(_mm512_castps256_ps512(lo), hi, 1);
}

static inline V16 wrcp(V16 a) {
  const V16 r = wjoin(_mm256_rcp_ps(wlo(a)), _mm256_rcp_ps(whi(a)));
  return _mm512_mul_ps(r, _mm512_fnmadd_ps(a, r, _mm512_set1_ps(2.0f)));
}

static inline V16 wexp(V16 x) {
  x = _mm512_min_ps(x, _mm512_set1_ps(88.0f));
  x = _mm512_max_ps(x, _mm512_set1_ps(-87.33654f));
  const V16 n = _mm512_roundscale_ps(_mm512_mul_ps(x, _mm512_set1_ps(1.44269504088896341f)),
                                     _MM_FROUND_TO_NEAREST_INT | _MM_FROUND_NO_EXC);
  x = _mm512_fnmadd_ps(n, _mm512_set1_ps(0.693359375f), x);
  x = _mm512_fnmadd_ps(n, _mm512_set1_ps(-2.12194440e-4f), x);
  V16 y = _mm512_set1_ps(1.9875691500E-4f);
  y = _mm512_fmadd_ps(y, x, _mm512_set1_ps(1.3981999507E-3f));
  y = _mm512_fmadd_ps(y, x, _mm512_set1_ps(8.3334519073E-3f));
  y = _mm512_fmadd_ps(y, x, _mm512_set1_ps(4.1665795894E-2f));
  y = _mm512_fmadd_ps(y, x, _mm512_set1_ps(1.6666665459E-1f));
  y = _mm512_fmadd_ps(y, x, _mm512_set1_ps(5.0000001201E-1f));
  y = _mm512_fmadd_ps(y, _mm512_mul_ps(x, x), _mm512_add_ps(x, _mm512_set1_ps(1.0f)));
  const __m512i e = _mm512_slli_epi32(_mm512_cvtps_epi32(n), 23);
  return _mm512_castsi512_ps(_mm512_add_epi32(_mm512_castps_si512(y), e));
}
