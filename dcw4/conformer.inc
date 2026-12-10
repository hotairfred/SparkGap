/* conformer.inc — e04's Conformer encoder (DeepCW v2 narrow, DeepRTTY),
 * written once against an 8-lane vector API that the including file
 * defines (nn_v8_*.h: V8, vzero, vload, vstore, vset1, vbcast, vadd, vsub,
 * vmul, vrcp, vmax, vfma, vexp, vhsum, vhmax, ssqrt; vrcp is 1 / x to about
 * 1 ulp — a division costs as much as the GEMM it follows).
 *
 * The including file names the model and the entries:
 *   CF_D, CF_FF          model width, FFN width (= pointwise_in's outputs)
 *   CF_HEADS, CF_HEAD_DIM  attention heads and their width
 *   CF_HEAD_PAD          a head's width rounded up to whole 8-lane vectors
 *                        (the values and the outputs carry zero lanes)
 *   CF_LAYERS, CF_DW_KERNEL, CF_FEAT (the front end's features a frame),
 *   CF_CLASSES_PAD       the classifier's columns, a multiple of 16
 *   CF_NET, CF_LAYER     the weight structs (fields as Dcw4Net/Dcw4Layer)
 *   CF_ENCODE, CF_MATMUL the entries' names
 *   CF_QK_SCALE          optional: q and k each scaled by it before their
 *                        product, as the model does; without it q alone by
 *                        0.25 (DeepCW: 0.5 each, a power of two, so exact)
 *   CF_GEMM_NV           optional: a GEMM block's columns in 8-lane vectors
 *                        (2: 16 columns; every N a multiple of 8 · it)
 *   CF_ROWS              optional: the rows of a GEMM block (6; an ISA whose
 *                        8 lanes take two of its 16 registers sets fewer, so
 *                        that 4 · CF_ROWS accumulators fit)
 *   CF_ATT_ROWS          optional: the queries of an attention block, their
 *                        scores together (CF_ROWS; 2 · rows accumulators)
 *   CF_AV_ROWS           optional: of those, the queries whose values are
 *                        summed together (CF_ATT_ROWS; CF_HEAD_PAD / 8 · rows
 *                        accumulators — a wide head wants fewer)
 *   CF_DW_VECS           optional: the depthwise conv's 8-lane vectors a pass
 * A head wider than CF_HEAD_DIM leaves the attention's output [T1][CF_ZD],
 * CF_ZD = CF_HEADS · CF_HEAD_PAD, so out_proj's weight has CF_ZD rows, the
 * padding ones zero (the loader's).
 *
 * Activations are [time][channel] with the channels as the SIMD lanes. The
 * operations follow e04's models node for node and in their order of
 * rounding (bias after the product, the FFN's 0.5 after the bias, the
 * residual add last), so the logits match ONNX Runtime's to float rounding
 * (gates dcw4-kernel, drtty-kernel).
 *
 * SDRIAK's C++ (deepcw_narrow_kernel.inc, bubnikv/sdriak 850a08d) takes the
 * row count as a template parameter; here every block function is
 * always_inline with the rows a constant at each call, so the compiler
 * unrolls the row loops and keeps the accumulators in registers as the
 * template did. Everything is static: each ISA's copy stays in its own
 * translation unit.
 *
 * The C++ original: Vojtěch Bubník OK1IAK (SDRIAK, GPL-3.0-or-later).
 * Part of IonoSpotter. GPL-3.0-or-later.
 */

#ifndef CF_ROWS
#define CF_ROWS 6
#endif
#ifndef CF_GEMM_NV
#define CF_GEMM_NV 2
#endif
#ifndef CF_ATT_ROWS
#define CF_ATT_ROWS CF_ROWS
#endif
#ifndef CF_AV_ROWS
#define CF_AV_ROWS CF_ATT_ROWS
#endif

#if CF_ROWS < 1 || CF_ROWS > 6 || CF_ATT_ROWS < 1 || CF_ATT_ROWS > 6 || CF_AV_ROWS < 1 || \
    CF_AV_ROWS > CF_ATT_ROWS
#error "the scores buffer holds 6 query rows (*_work_floats)"
#endif
#if CF_HEAD_PAD % 8 != 0 || CF_HEAD_PAD < CF_HEAD_DIM
#error "CF_HEAD_PAD: the head's width in whole 8-lane vectors"
#endif

#define CF_ZD (CF_HEADS * CF_HEAD_PAD)   /* the attention's output a frame */
#define CF_HV (CF_HEAD_PAD / 8)          /* a head's 8-lane vectors          */

#define CF_INLINE static inline __attribute__((always_inline))
#define CF_UNROLL _Pragma("GCC unroll 8")

/* the depthwise conv's channels per pass, in 8-lane vectors: DeepCW's 64
 * all at once where 8 accumulators fit the registers, else two passes of 32 */
#ifndef CF_DW_VECS
#define CF_DW_VECS (CF_ROWS >= 6 ? CF_D / 8 : CF_D / 16)
#endif
#if CF_D % (8 * CF_DW_VECS) != 0
#error "CF_DW_VECS must divide the model width"
#endif

enum { CF_STORE, CF_SILU, CF_RESIDUAL };

CF_INLINE unsigned cf_round16(unsigned n) { return (n + 15u) & ~15u; }

CF_INLINE V8 cf_sigmoid8(V8 x) { return vrcp(vadd(vset1(1.0f), vexp(vsub(vzero(), x)))); }

/* v · sigmoid(v) over n floats (n a multiple of 8). */
CF_INLINE void cf_silu_inplace(float *p, size_t n) {
  for (size_t i = 0; i < n; i += 8) {
    const V8 v = vload(p + i);
    vstore(p + i, vmul(v, cf_sigmoid8(v)));
  }
}

/* R rows of Y = X W + b (W [K][N], N a multiple of 8 · CF_GEMM_NV), then
 * the epilogue: STORE Y = v; SILU Y = v * sigmoid(v) (over the finished
 * rows, outside the register-blocked loop); RESIDUAL Y += v * scale. Each
 * output's sum runs over k in order, whatever the blocking. */
CF_INLINE void cf_gemm_rows(const int R, const int E, const float *X, unsigned ldx,
                                unsigned K, const float *W, unsigned N, const float *bias,
                                float *Y, unsigned ldy, float scale) {
  for (unsigned n = 0; n < N; n += 8 * CF_GEMM_NV) {
    V8 a[6][CF_GEMM_NV];
    CF_UNROLL
    for (int r = 0; r < R; r++) {
      CF_UNROLL
      for (int c = 0; c < CF_GEMM_NV; c++)
        a[r][c] = vzero();
    }
    const float *w = W + n;
    for (unsigned k = 0; k < K; k++, w += N) {
      V8 wv[CF_GEMM_NV];
      CF_UNROLL
      for (int c = 0; c < CF_GEMM_NV; c++)
        wv[c] = vload(w + 8 * c);
      CF_UNROLL
      for (int r = 0; r < R; r++) {
        const V8 x = vbcast(X + (size_t)r * ldx + k);
        CF_UNROLL
        for (int c = 0; c < CF_GEMM_NV; c++)
          a[r][c] = vfma(x, wv[c], a[r][c]);
      }
    }
    CF_UNROLL
    for (int r = 0; r < R; r++) {
      float *y = Y + (size_t)r * ldy + n;
      CF_UNROLL
      for (int c = 0; c < CF_GEMM_NV; c++) {
        V8 v = vadd(a[r][c], vload(bias + n + 8 * c));
        if (E == CF_RESIDUAL)
          v = vadd(vload(y + 8 * c), vmul(v, vset1(scale)));
        vstore(y + 8 * c, v);
      }
    }
  }
  if (E == CF_SILU) {
    for (int r = 0; r < R; r++)
      cf_silu_inplace(Y + (size_t)r * ldy, N);
  }
}

/* Every row of a GEMM: blocks of CF_ROWS, then the rows left. */
CF_INLINE void cf_gemm(const int E, const float *X, unsigned ldx, unsigned M, unsigned K,
                           const float *W, unsigned N, const float *bias, float *Y,
                           unsigned ldy, float scale) {
  unsigned m = 0;
  for (; m + CF_ROWS <= M; m += CF_ROWS)
    cf_gemm_rows(CF_ROWS, E, X + (size_t)m * ldx, ldx, K, W, N, bias,
                   Y + (size_t)m * ldy, ldy, scale);
  const float *x = X + (size_t)m * ldx;
  float *y = Y + (size_t)m * ldy;
  switch (M - m) {
#if CF_ROWS > 5
  case 5: cf_gemm_rows(5, E, x, ldx, K, W, N, bias, y, ldy, scale); break;
#endif
#if CF_ROWS > 4
  case 4: cf_gemm_rows(4, E, x, ldx, K, W, N, bias, y, ldy, scale); break;
#endif
#if CF_ROWS > 3
  case 3: cf_gemm_rows(3, E, x, ldx, K, W, N, bias, y, ldy, scale); break;
#endif
#if CF_ROWS > 2
  case 2: cf_gemm_rows(2, E, x, ldx, K, W, N, bias, y, ldy, scale); break;
#endif
#if CF_ROWS > 1
  case 1: cf_gemm_rows(1, E, x, ldx, K, W, N, bias, y, ldy, scale); break;
#endif
  default: break;
  }
}

static void cf_gemm_store(const float *X, unsigned ldx, unsigned M, unsigned K, const float *W,
                            unsigned N, const float *bias, float *Y, unsigned ldy) {
  cf_gemm(CF_STORE, X, ldx, M, K, W, N, bias, Y, ldy, 1.0f);
}
static void cf_gemm_silu(const float *X, unsigned ldx, unsigned M, unsigned K, const float *W,
                           unsigned N, const float *bias, float *Y, unsigned ldy) {
  cf_gemm(CF_SILU, X, ldx, M, K, W, N, bias, Y, ldy, 1.0f);
}
static void cf_gemm_residual(const float *X, unsigned ldx, unsigned M, unsigned K,
                               const float *W, unsigned N, const float *bias, float *Y,
                               unsigned ldy, float scale) {
  cf_gemm(CF_RESIDUAL, X, ldx, M, K, W, N, bias, Y, ldy, scale);
}

/* LayerNormalization over the CF_D channels of each row: the mean, the
 * variance from the deviations (two passes: E[x²] − E[x]² cancels where
 * the residual stream's mean is large), then (x − mean) · (1 / sd) · g + b.
 * y may be x. */
static void cf_layer_norm(const float *x, unsigned M, const float *g, const float *b, float *y) {
  for (unsigned m = 0; m < M; m++) {
    const float *p = x + (size_t)m * CF_D;
    float *q = y + (size_t)m * CF_D;
    V8 s = vzero();
    for (unsigned c = 0; c < CF_D; c += 8)
      s = vadd(s, vload(p + c));
    const float mean = vhsum(s) / (float)CF_D;
    const V8 vm = vset1(mean);
    V8 s2 = vzero();
    for (unsigned c = 0; c < CF_D; c += 8) {
      const V8 d = vsub(vload(p + c), vm);
      s2 = vfma(d, d, s2);
    }
    const float var = vhsum(s2) / (float)CF_D;
    const V8 inv = vset1(1.0f / ssqrt(var + 1e-5f));
    for (unsigned c = 0; c < CF_D; c += 8)
      vstore(q + c, vfma(vmul(vsub(vload(p + c), vm), inv), vload(g + c), vload(b + c)));
  }
}

/* R2 queries (rows i…) of one head: the weighted sum of the values, the
 * weights their exponentials in sc [R2][T1p], scaled by inv [R2]. */
CF_INLINE void cf_attn_av(const int R2, unsigned i, unsigned T1, unsigned h, const float *vh,
                          const float *sc, const float *inv, float *out) {
  const unsigned T1p = cf_round16(T1);
  V8 o[6][CF_HV];
  CF_UNROLL
  for (int r = 0; r < R2; r++) {
    CF_UNROLL
    for (int c = 0; c < CF_HV; c++)
      o[r][c] = vzero();
  }
  const float *v = vh;
  for (unsigned j = 0; j < T1; j++, v += CF_HEAD_PAD) {
    V8 vv[CF_HV];
    CF_UNROLL
    for (int c = 0; c < CF_HV; c++)
      vv[c] = vload(v + 8 * c);
    CF_UNROLL
    for (int r = 0; r < R2; r++) {
      const V8 p = vbcast(sc + (size_t)r * T1p + j);
      CF_UNROLL
      for (int c = 0; c < CF_HV; c++)
        o[r][c] = vfma(p, vv[c], o[r][c]);
    }
  }
  CF_UNROLL
  for (int r = 0; r < R2; r++) {
    float *dst = out + (size_t)(i + r) * CF_ZD + h * CF_HEAD_PAD;
    const V8 s = vset1(inv[r]);
    CF_UNROLL
    for (int c = 0; c < CF_HV; c++)
      vstore(dst + 8 * c, vmul(o[r][c], s));
  }
}

/* R queries of one head: scores over every key, softmax, the weighted sum
 * of the values. kt [CF_HEAD_DIM][T1p] (the head's keys, transposed, zero
 * padded to T1p = T1 rounded up to 16), vh [T1][CF_HEAD_PAD] (its values,
 * zero lanes past CF_HEAD_DIM), sc [R][T1p]; out [T1][CF_ZD]. The softmax's
 * max comes out of the score loop (whole blocks of real keys only), the
 * exponentials and their sum in one pass, and the 1 / sum scales the
 * head's outputs rather than the T1 weights. */
CF_INLINE void cf_attn_rows(const int R, const float *qkv, unsigned i, unsigned T1, unsigned h,
                                const float *kt, const float *vh, float *sc, float *out) {
  const unsigned T1p = cf_round16(T1);
  const unsigned full = T1 & ~15u;
  float q[6][CF_HEAD_DIM];
  for (int r = 0; r < R; r++) {
    for (unsigned d = 0; d < CF_HEAD_DIM; d++)
#ifdef CF_QK_SCALE
      q[r][d] = qkv[(size_t)(i + r) * 3 * CF_D + h * CF_HEAD_DIM + d] * (float)(CF_QK_SCALE);
#else
      q[r][d] = qkv[(size_t)(i + r) * 3 * CF_D + h * CF_HEAD_DIM + d] * 0.25f;
#endif
  }
  V8 vmx[6];
  CF_UNROLL
  for (int r = 0; r < R; r++)
    vmx[r] = vset1(-3.0e38f);
  /* 16 keys a block: 2R independent FMA chains */
  for (unsigned j = 0; j < T1p; j += 16) {
    V8 a0[6], a1[6];
    CF_UNROLL
    for (int r = 0; r < R; r++) {
      a0[r] = vzero();
      a1[r] = vzero();
    }
    for (unsigned d = 0; d < CF_HEAD_DIM; d++) {
      const float *k = kt + (size_t)d * T1p + j;
      const V8 k0 = vload(k), k1 = vload(k + 8);
      CF_UNROLL
      for (int r = 0; r < R; r++) {
        const V8 qd = vbcast(&q[r][d]);
        a0[r] = vfma(qd, k0, a0[r]);
        a1[r] = vfma(qd, k1, a1[r]);
      }
    }
    CF_UNROLL
    for (int r = 0; r < R; r++) {
      vstore(sc + (size_t)r * T1p + j, a0[r]);
      vstore(sc + (size_t)r * T1p + j + 8, a1[r]);
      if (j < full)
        vmx[r] = vmax(vmx[r], vmax(a0[r], a1[r]));
    }
  }
  float inv[6];
  for (int r = 0; r < R; r++) {
    float *s = sc + (size_t)r * T1p;
    float mx = vhmax(vmx[r]);
    for (unsigned j = full; j < T1; j++)
      mx = s[j] > mx ? s[j] : mx;
    const V8 m = vset1(mx);
    V8 vs = vzero();
    for (unsigned j = 0; j < full; j += 8) {
      const V8 e = vexp(vsub(vload(s + j), m));
      vstore(s + j, e);
      vs = vadd(vs, e);
    }
    float tail = 0.0f;
    if (full < T1) {
      for (unsigned j = full; j < T1p; j += 8)
        vstore(s + j, vexp(vsub(vload(s + j), m)));
      for (unsigned j = full; j < T1; j++)
        tail += s[j];
    }
    inv[r] = 1.0f / (vhsum(vs) + tail);
  }
  /* the values, CF_AV_ROWS queries at a time (each query's sum in the same
   * order whatever the blocking: the bits do not depend on it) */
  int r0 = 0;
  for (; r0 + CF_AV_ROWS <= R; r0 += CF_AV_ROWS)
    cf_attn_av(CF_AV_ROWS, i + r0, T1, h, vh, sc + (size_t)r0 * T1p, inv + r0, out);
  switch (R - r0) {
#if CF_AV_ROWS > 5
  case 5: cf_attn_av(5, i + r0, T1, h, vh, sc + (size_t)r0 * T1p, inv + r0, out); break;
#endif
#if CF_AV_ROWS > 4
  case 4: cf_attn_av(4, i + r0, T1, h, vh, sc + (size_t)r0 * T1p, inv + r0, out); break;
#endif
#if CF_AV_ROWS > 3
  case 3: cf_attn_av(3, i + r0, T1, h, vh, sc + (size_t)r0 * T1p, inv + r0, out); break;
#endif
#if CF_AV_ROWS > 2
  case 2: cf_attn_av(2, i + r0, T1, h, vh, sc + (size_t)r0 * T1p, inv + r0, out); break;
#endif
#if CF_AV_ROWS > 1
  case 1: cf_attn_av(1, i + r0, T1, h, vh, sc + (size_t)r0 * T1p, inv + r0, out); break;
#endif
  default: break;
  }
}

/* Multi-head self-attention without a mask: qkv [T1][3 CF_D] -> out
 * [T1][CF_ZD]. kt [CF_HEAD_DIM][T1p], vh [T1][CF_HEAD_PAD], sc [6][T1p]: one
 * head's keys, values, scores. */
static void cf_attention(const float *qkv, unsigned T1, float *out, float *kt, float *vh,
                           float *sc) {
  const unsigned T1p = cf_round16(T1);
  for (unsigned h = 0; h < CF_HEADS; h++) {
    for (unsigned d = 0; d < CF_HEAD_DIM; d++) {
      float *k = kt + (size_t)d * T1p;
      const float *src = qkv + CF_D + h * CF_HEAD_DIM + d;
      for (unsigned j = 0; j < T1; j++)
#ifdef CF_QK_SCALE
        k[j] = src[(size_t)j * 3 * CF_D] * (float)(CF_QK_SCALE);
#else
        k[j] = src[(size_t)j * 3 * CF_D];
#endif
      for (unsigned j = T1; j < T1p; j++)
        k[j] = 0.0f;
    }
    for (unsigned j = 0; j < T1; j++) {
      const float *src = qkv + (size_t)j * 3 * CF_D + 2 * CF_D + h * CF_HEAD_DIM;
      float *dst = vh + (size_t)j * CF_HEAD_PAD;
#if CF_HEAD_PAD == CF_HEAD_DIM
      CF_UNROLL
      for (int c = 0; c < CF_HV; c++)
        vstore(dst + 8 * c, vload(src + 8 * c));
#else
      for (unsigned d = 0; d < CF_HEAD_DIM; d++)
        dst[d] = src[d];
      for (unsigned d = CF_HEAD_DIM; d < CF_HEAD_PAD; d++)
        dst[d] = 0.0f;
#endif
    }
    unsigned i = 0;
    for (; i + CF_ATT_ROWS <= T1; i += CF_ATT_ROWS)
      cf_attn_rows(CF_ATT_ROWS, qkv, i, T1, h, kt, vh, sc, out);
    switch (T1 - i) {
#if CF_ATT_ROWS > 5
    case 5: cf_attn_rows(5, qkv, i, T1, h, kt, vh, sc, out); break;
#endif
#if CF_ATT_ROWS > 4
    case 4: cf_attn_rows(4, qkv, i, T1, h, kt, vh, sc, out); break;
#endif
#if CF_ATT_ROWS > 3
    case 3: cf_attn_rows(3, qkv, i, T1, h, kt, vh, sc, out); break;
#endif
#if CF_ATT_ROWS > 2
    case 2: cf_attn_rows(2, qkv, i, T1, h, kt, vh, sc, out); break;
#endif
#if CF_ATT_ROWS > 1
    case 1: cf_attn_rows(1, qkv, i, T1, h, kt, vh, sc, out); break;
#endif
    default: break;
    }
  }
}

/* GLU over pointwise_in's CF_FF channels: x [T1][CF_FF] -> y [T1][CF_D]. */
static void cf_glu(const float *x, unsigned T1, float *y) {
  for (unsigned t = 0; t < T1; t++) {
    const float *p = x + (size_t)t * CF_FF;
    float *q = y + (size_t)t * CF_D;
    for (unsigned c = 0; c < CF_D; c += 8)
      vstore(q + c, vmul(vload(p + c), cf_sigmoid8(vload(p + CF_D + c))));
  }
}

/* The depthwise conv (k CF_DW_KERNEL, zero pad k / 2) and its SiLU: x [T1][CF_D] -> y. */
static void cf_dwconv_silu(const float *x, unsigned T1, const float *w, const float *b,
                             float *y) {
  const unsigned half = CF_DW_KERNEL / 2;
  for (unsigned t = 0; t < T1; t++) {
    const unsigned j0 = t < half ? half - t : 0;
    const unsigned j1 = t + half >= T1 ? half + T1 - t : CF_DW_KERNEL;
    for (unsigned c0 = 0; c0 < CF_D; c0 += 8 * CF_DW_VECS) {
      V8 acc[CF_DW_VECS];
      CF_UNROLL
      for (unsigned c = 0; c < CF_DW_VECS; c++)
        acc[c] = vzero();
      for (unsigned j = j0; j < j1; j++) {
        const float *p = x + (size_t)(t + j - half) * CF_D + c0;
        const float *k = w + (size_t)j * CF_D + c0;
        CF_UNROLL
        for (unsigned c = 0; c < CF_DW_VECS; c++)
          acc[c] = vfma(vload(p + 8 * c), vload(k + 8 * c), acc[c]);
      }
      float *q = y + (size_t)t * CF_D + c0;
      CF_UNROLL
      for (unsigned c = 0; c < CF_DW_VECS; c++) {
        const V8 v = vadd(acc[c], vload(b + c0 + 8 * c));
        vstore(q + 8 * c, vmul(v, cf_sigmoid8(v)));
      }
    }
  }
}

/* The macaron FFN's half step: h += 0.5 · W2 SiLU(W1 LN(h)). */
static void cf_ffn(float *h, unsigned T1, const float *ng, const float *nb, const float *w1,
                     const float *b1, const float *w2, const float *b2, float *y, float *big) {
  cf_layer_norm(h, T1, ng, nb, y);
  cf_gemm_silu(y, CF_D, T1, CF_D, w1, CF_FF, b1, big, CF_FF);
  cf_gemm_residual(big, CF_FF, T1, CF_FF, w2, CF_D, b2, h, CF_D, 0.5f);
}

void CF_MATMUL(const float *X, unsigned M, unsigned K, const float *W, unsigned N,
                 const float *b, float *Y) {
  cf_gemm_store(X, K, M, K, W, N, b, Y, N);
}

void CF_ENCODE(const CF_NET *net, const float *feat, const float *pe, unsigned T1,
                 float *logits, float *work) {
  const unsigned T1p = cf_round16(T1);
  float *h   = work;                             /* [T1][CF_D] the residual stream */
  float *y   = h + (size_t)T1 * CF_D;            /* [T1][CF_D]                     */
  float *z   = y + (size_t)T1 * CF_D;            /* [T1][CF_ZD]                    */
  float *big = z + (size_t)T1 * CF_ZD;           /* [T1][max(3 CF_D, CF_FF)]       */
  float *kt  = big + (size_t)T1 * (3 * CF_D > CF_FF ? 3 * CF_D : CF_FF); /* [HEAD_DIM][T1p] */
  float *vh  = kt + (size_t)CF_HEAD_DIM * T1p;   /* [T1p][CF_HEAD_PAD]             */
  float *sc  = vh + (size_t)CF_HEAD_PAD * T1p;   /* [6][T1p]                       */

  cf_gemm_store(feat, CF_FEAT, T1, CF_FEAT, net->proj_w, CF_D, net->proj_b, h, CF_D);
  cf_layer_norm(h, T1, net->proj_ng, net->proj_nb, h);
  for (size_t i = 0; i < (size_t)T1 * CF_D; i += 8)
    vstore(h + i, vadd(vload(h + i), vload(pe + i)));

  for (unsigned l = 0; l < CF_LAYERS; l++) {
    const CF_LAYER *L = &net->layer[l];
    cf_ffn(h, T1, L->ffn1_ng, L->ffn1_nb, L->ffn1_w1, L->ffn1_b1, L->ffn1_w2, L->ffn1_b2, y, big);

    cf_layer_norm(h, T1, L->attn_ng, L->attn_nb, y);
    cf_gemm_store(y, CF_D, T1, CF_D, L->qkv_w, 3 * CF_D, L->qkv_b, big, 3 * CF_D);
    cf_attention(big, T1, z, kt, vh, sc);
    cf_gemm_residual(z, CF_ZD, T1, CF_ZD, L->out_w, CF_D, L->out_b, h, CF_D, 1.0f);

    cf_layer_norm(h, T1, L->conv_ng, L->conv_nb, y);
    cf_gemm_store(y, CF_D, T1, CF_D, L->pwin_w, CF_FF, L->pwin_b, big, CF_FF);
    cf_glu(big, T1, z);
    cf_dwconv_silu(z, T1, L->dw_w, L->dw_b, y);
    cf_gemm_residual(y, CF_D, T1, CF_D, L->pwout_w, CF_D, L->pwout_b, h, CF_D, 1.0f);

    cf_ffn(h, T1, L->ffn2_ng, L->ffn2_nb, L->ffn2_w1, L->ffn2_b1, L->ffn2_w2, L->ffn2_b2, y, big);
    cf_layer_norm(h, T1, L->final_ng, L->final_nb, h);
  }
  cf_layer_norm(h, T1, net->out_ng, net->out_nb, h);
  cf_gemm_store(h, CF_D, T1, CF_D, net->cls_w, CF_CLASSES_PAD, net->cls_b, logits,
                  CF_CLASSES_PAD);
}
