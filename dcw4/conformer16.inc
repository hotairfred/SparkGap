/* conformer16.inc — conformer.inc's encoder on 16 lanes (AVX-512), the bits
 * the same: a sum over the inputs (a GEMM's k, the attention's keys, the
 * depthwise conv's taps) runs a column at a time in conformer.inc's order,
 * so how many columns share a register does not reach the result; a sum
 * across the lanes (the layer norm's mean and variance, the softmax's
 * denominator) is taken on conformer.inc's 8 lanes in its order. Gates
 * dcw4-kernel and drtty-kernel hold it to the AVX2 encoder, 0 bits apart.
 *
 * The including file names the model as for conformer.inc (CF_D … CF_LAYER,
 * CF_ENCODE, CF_MATMUL, CF_QK_SCALE) and how the 32 registers are used:
 *   CW_GEMM_NV, CW_ROWS  a GEMM block: its columns in 16-lane vectors, its
 *                        rows (NV · ROWS accumulators, NV weights, 1 input)
 *   CW_KEY_NV            an attention block's keys in 16-lane vectors (its
 *                        queries: 6, conformer.inc's scores buffer)
 *
 * After Vojtěch Bubník OK1IAK's encoder (SDRIAK, GPL-3.0-or-later).
 * Copyright (C) 2026 Dan Pech OK1HRA.
 * Part of IonoSpotter. GPL-3.0-or-later.
 */

#if CW_GEMM_NV < 1 || CW_GEMM_NV > 4 || CW_ROWS < 1 || CW_ROWS > 8 || \
    CW_GEMM_NV * (CW_ROWS + 1) + 1 > 32
#error "a GEMM block must fit the 32 registers"
#endif
#if CW_KEY_NV < 1 || CW_KEY_NV > 4
#error "CW_KEY_NV: 1 to 4 vectors of keys"
#endif
#if CF_D % 16 != 0 || CF_FF % 16 != 0 || CF_CLASSES_PAD % 16 != 0
#error "the widths must be whole 16-lane vectors"
#endif

#define CF_ZD (CF_HEADS * CF_HEAD_PAD)   /* the attention's output a frame   */
#define CW_ATT_ROWS 6                    /* the scores buffer's rows         */
#define CW_HV ((CF_HEAD_PAD + 15) / 16)  /* a head's 16-lane vectors …       */
#define CW_HL (CF_HEAD_PAD - 16 * (CW_HV - 1))   /* … and the last one's lanes */
#define CW_DV (CF_D / 16)
#define CW_CHUNK (6 * CW_ROWS)            /* a GEMM's rows a pass over the weights */

#define CF_INLINE static inline __attribute__((always_inline))
#define CF_UNROLL _Pragma("GCC unroll 16")

enum { CF_STORE, CF_SILU, CF_RESIDUAL };

CF_INLINE unsigned cf_round16(unsigned n) { return (n + 15u) & ~15u; }

CF_INLINE V16 cw_sigmoid(V16 x) { return wrcp(wadd(wset1(1.0f), wexp(wsub(wzero(), x)))); }

/* R rows × NV vectors of Y = X W + b (W its first column, ldw a row's
 * floats), the epilogue but the SiLU's (cw_gemm's). */
CF_INLINE void cw_gemm_block(const int R, const int NV, const int E, const float *X, unsigned ldx,
                             unsigned K, const float *W, unsigned ldw, const float *bias,
                             float *Y, unsigned ldy, float scale) {
  V16 a[8][4];
  CF_UNROLL
  for (int r = 0; r < R; r++) {
    CF_UNROLL
    for (int c = 0; c < NV; c++)
      a[r][c] = wzero();
  }
  for (unsigned k = 0; k < K; k++, W += ldw) {
    V16 wv[4];
    CF_UNROLL
    for (int c = 0; c < NV; c++)
      wv[c] = wload(W + 16 * c);
    CF_UNROLL
    for (int r = 0; r < R; r++) {
      const V16 x = wset1(X[(size_t)r * ldx + k]);
      CF_UNROLL
      for (int c = 0; c < NV; c++)
        a[r][c] = wfma(x, wv[c], a[r][c]);
    }
  }
  CF_UNROLL
  for (int r = 0; r < R; r++) {
    float *y = Y + (size_t)r * ldy;
    CF_UNROLL
    for (int c = 0; c < NV; c++) {
      V16 v = wadd(a[r][c], wload(bias + 16 * c));
      if (E == CF_RESIDUAL)
        v = wadd(wload(y + 16 * c), wmul(v, wset1(scale)));
      wstore(y + 16 * c, v);
    }
  }
}

/* M rows of one column panel (NV vectors): blocks of CW_ROWS, then the rows left. */
CF_INLINE void cw_gemm_panel(const int NV, const int E, const float *X, unsigned ldx, unsigned M,
                             unsigned K, const float *W, unsigned ldw, const float *bias,
                             float *Y, unsigned ldy, float scale) {
  unsigned m = 0;
  for (; m + CW_ROWS <= M; m += CW_ROWS)
    cw_gemm_block(CW_ROWS, NV, E, X + (size_t)m * ldx, ldx, K, W, ldw, bias, Y + (size_t)m * ldy,
                  ldy, scale);
  const float *x = X + (size_t)m * ldx;
  float *y = Y + (size_t)m * ldy;
  switch (M - m) {
#if CW_ROWS > 7
  case 7: cw_gemm_block(7, NV, E, x, ldx, K, W, ldw, bias, y, ldy, scale); break;
#endif
#if CW_ROWS > 6
  case 6: cw_gemm_block(6, NV, E, x, ldx, K, W, ldw, bias, y, ldy, scale); break;
#endif
#if CW_ROWS > 5
  case 5: cw_gemm_block(5, NV, E, x, ldx, K, W, ldw, bias, y, ldy, scale); break;
#endif
#if CW_ROWS > 4
  case 4: cw_gemm_block(4, NV, E, x, ldx, K, W, ldw, bias, y, ldy, scale); break;
#endif
#if CW_ROWS > 3
  case 3: cw_gemm_block(3, NV, E, x, ldx, K, W, ldw, bias, y, ldy, scale); break;
#endif
#if CW_ROWS > 2
  case 2: cw_gemm_block(2, NV, E, x, ldx, K, W, ldw, bias, y, ldy, scale); break;
#endif
#if CW_ROWS > 1
  case 1: cw_gemm_block(1, NV, E, x, ldx, K, W, ldw, bias, y, ldy, scale); break;
#endif
  default: break;
  }
}

/* Every row of a GEMM, CW_CHUNK rows at a time: within a chunk the weights
 * go by column panels (K × 16 · NV floats, which L1 holds for all its row
 * blocks), the chunk's inputs and outputs stay in L2. */
CF_INLINE void cw_gemm(const int E, const float *X, unsigned ldx, unsigned M, unsigned K,
                       const float *W, unsigned N, const float *bias, float *Y, unsigned ldy,
                       float scale) {
  for (unsigned m = 0; m < M; m += CW_CHUNK) {
    const unsigned mm = M - m < CW_CHUNK ? M - m : CW_CHUNK;
    const float *x = X + (size_t)m * ldx;
    float *y = Y + (size_t)m * ldy;
    unsigned n = 0;
    for (; n + 16 * CW_GEMM_NV <= N; n += 16 * CW_GEMM_NV)
      cw_gemm_panel(CW_GEMM_NV, E, x, ldx, mm, K, W + n, N, bias + n, y + n, ldy, scale);
    switch ((N - n) / 16) {
#if CW_GEMM_NV > 3
    case 3: cw_gemm_panel(3, E, x, ldx, mm, K, W + n, N, bias + n, y + n, ldy, scale); break;
#endif
#if CW_GEMM_NV > 2
    case 2: cw_gemm_panel(2, E, x, ldx, mm, K, W + n, N, bias + n, y + n, ldy, scale); break;
#endif
#if CW_GEMM_NV > 1
    case 1: cw_gemm_panel(1, E, x, ldx, mm, K, W + n, N, bias + n, y + n, ldy, scale); break;
#endif
    default: break;
    }
    if (E == CF_SILU) {
      for (unsigned r = 0; r < mm; r++) {
        float *q = y + (size_t)r * ldy;
        for (unsigned c = 0; c < N; c += 16) {
          const V16 v = wload(q + c);
          wstore(q + c, wmul(v, cw_sigmoid(v)));
        }
      }
    }
  }
}

static void cw_gemm_store(const float *X, unsigned ldx, unsigned M, unsigned K, const float *W,
                          unsigned N, const float *bias, float *Y, unsigned ldy) {
  cw_gemm(CF_STORE, X, ldx, M, K, W, N, bias, Y, ldy, 1.0f);
}
static void cw_gemm_silu(const float *X, unsigned ldx, unsigned M, unsigned K, const float *W,
                         unsigned N, const float *bias, float *Y, unsigned ldy) {
  cw_gemm(CF_SILU, X, ldx, M, K, W, N, bias, Y, ldy, 1.0f);
}
static void cw_gemm_residual(const float *X, unsigned ldx, unsigned M, unsigned K, const float *W,
                             unsigned N, const float *bias, float *Y, unsigned ldy, float scale) {
  cw_gemm(CF_RESIDUAL, X, ldx, M, K, W, N, bias, Y, ldy, scale);
}

/* cf_layer_norm: the sums on 8 lanes, as there. */
static void cw_layer_norm(const float *x, unsigned M, const float *g, const float *b, float *y) {
  for (unsigned m = 0; m < M; m++) {
    const float *p = x + (size_t)m * CF_D;
    float *q = y + (size_t)m * CF_D;
    V8 s = vzero();
    CF_UNROLL
    for (unsigned c = 0; c < CF_D; c += 8)
      s = vadd(s, vload(p + c));
    const float mean = vhsum(s) / (float)CF_D;
    const V8 vm = vset1(mean);
    V8 s2 = vzero();
    CF_UNROLL
    for (unsigned c = 0; c < CF_D; c += 8) {
      const V8 d = vsub(vload(p + c), vm);
      s2 = vfma(d, d, s2);
    }
    const float var = vhsum(s2) / (float)CF_D;
    const V16 inv = wset1(1.0f / ssqrt(var + 1e-5f)), wm = wset1(mean);
    CF_UNROLL
    for (unsigned c = 0; c < CF_D; c += 16)
      wstore(q + c, wfma(wmul(wsub(wload(p + c), wm), inv), wload(g + c), wload(b + c)));
  }
}

/* cf_attn_av: a head's outputs of R queries. */
CF_INLINE void cw_attn_av(const int R, unsigned i, unsigned T1, unsigned h, const float *vh,
                          const float *sc, const float *inv, float *out) {
  const unsigned T1p = cf_round16(T1);
  V16 o[6][CW_HV];
  CF_UNROLL
  for (int r = 0; r < R; r++) {
    CF_UNROLL
    for (int c = 0; c < CW_HV; c++)
      o[r][c] = wzero();
  }
  const float *v = vh;
  for (unsigned j = 0; j < T1; j++, v += CF_HEAD_PAD) {
    V16 vv[CW_HV];
    CF_UNROLL
    for (int c = 0; c < CW_HV; c++)
      vv[c] = c < CW_HV - 1 || CW_HL == 16 ? wload(v + 16 * c) : wload_n(v + 16 * c, CW_HL & 15);
    CF_UNROLL
    for (int r = 0; r < R; r++) {
      const V16 p = wset1(sc[(size_t)r * T1p + j]);
      CF_UNROLL
      for (int c = 0; c < CW_HV; c++)
        o[r][c] = wfma(p, vv[c], o[r][c]);
    }
  }
  CF_UNROLL
  for (int r = 0; r < R; r++) {
    float *dst = out + (size_t)(i + r) * CF_ZD + h * CF_HEAD_PAD;
    const V16 s = wset1(inv[r]);
    CF_UNROLL
    for (int c = 0; c < CW_HV; c++) {
      const V16 y = wmul(o[r][c], s);
      if (c < CW_HV - 1 || CW_HL == 16)
        wstore(dst + 16 * c, y);
      else
        wstore_n(dst + 16 * c, y, CW_HL & 15);
    }
  }
}

/* R queries' scores over 16 · NV keys from j on (kt: that block's keys,
 * [CF_HEAD_DIM][16 · NV]); vmx: their maxima over the vectors that hold only
 * real keys. */
CF_INLINE void cw_scores(const int R, const int NV, const float q[6][CF_HEAD_DIM], const float *kt,
                         unsigned T1p, unsigned full, unsigned j, float *sc, V16 *vmx) {
  V16 a[6][4];
  CF_UNROLL
  for (int r = 0; r < R; r++) {
    CF_UNROLL
    for (int c = 0; c < NV; c++)
      a[r][c] = wzero();
  }
  for (unsigned d = 0; d < CF_HEAD_DIM; d++) {
    const float *k = kt + (size_t)d * 16 * NV;
    V16 kv[4];
    CF_UNROLL
    for (int c = 0; c < NV; c++)
      kv[c] = wload(k + 16 * c);
    CF_UNROLL
    for (int r = 0; r < R; r++) {
      const V16 qd = wset1(q[r][d]);
      CF_UNROLL
      for (int c = 0; c < NV; c++)
        a[r][c] = wfma(qd, kv[c], a[r][c]);
    }
  }
  CF_UNROLL
  for (int r = 0; r < R; r++) {
    CF_UNROLL
    for (int c = 0; c < NV; c++) {
      wstore(sc + (size_t)r * T1p + j + 16 * c, a[r][c]);
      if (j + 16 * c < full)
        vmx[r] = wmax(vmx[r], a[r][c]);
    }
  }
}

/* cf_attn_rows: R queries of one head. */
CF_INLINE void cw_attn_rows(const int R, const float *qkv, unsigned i, unsigned T1, unsigned h,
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
  V16 vmx[6];
  CF_UNROLL
  for (int r = 0; r < R; r++)
    vmx[r] = wset1(-3.0e38f);
  unsigned j0 = 0;
  for (; j0 + 16 * CW_KEY_NV <= T1p; j0 += 16 * CW_KEY_NV)
    cw_scores(R, CW_KEY_NV, q, kt + (size_t)j0 * CF_HEAD_DIM, T1p, full, j0, sc, vmx);
  switch ((T1p - j0) / 16) {
#if CW_KEY_NV > 3
  case 3: cw_scores(R, 3, q, kt + (size_t)j0 * CF_HEAD_DIM, T1p, full, j0, sc, vmx); break;
#endif
#if CW_KEY_NV > 2
  case 2: cw_scores(R, 2, q, kt + (size_t)j0 * CF_HEAD_DIM, T1p, full, j0, sc, vmx); break;
#endif
#if CW_KEY_NV > 1
  case 1: cw_scores(R, 1, q, kt + (size_t)j0 * CF_HEAD_DIM, T1p, full, j0, sc, vmx); break;
#endif
  default: break;
  }
  float inv[6];
  for (int r = 0; r < R; r++) {
    float *s = sc + (size_t)r * T1p;
    float mx = vhmax(vmax(wlo(vmx[r]), whi(vmx[r])));
    for (unsigned j = full; j < T1; j++)
      mx = s[j] > mx ? s[j] : mx;
    const V16 m = wset1(mx);
    V8 vs = vzero();
    for (unsigned j = 0; j < full; j += 16) {
      const V16 e = wexp(wsub(wload(s + j), m));
      wstore(s + j, e);
      vs = vadd(vs, wlo(e));                     /* 8 lanes, in cf_attn_rows' order */
      vs = vadd(vs, whi(e));
    }
    float tail = 0.0f;
    if (full < T1) {
      wstore(s + full, wexp(wsub(wload(s + full), m)));
      for (unsigned j = full; j < T1; j++)
        tail += s[j];
    }
    inv[r] = 1.0f / (vhsum(vs) + tail);
  }
  cw_attn_av(R, i, T1, h, vh, sc, inv, out);
}

/* cf_attention: qkv [T1][3 CF_D] -> out [T1][CF_ZD]. */
static void cw_attention(const float *qkv, unsigned T1, float *out, float *kt, float *vh,
                         float *sc) {
  const unsigned T1p = cf_round16(T1);
  for (unsigned h = 0; h < CF_HEADS; h++) {
    /* the keys by blocks of up to CW_KEY_NV vectors, a block [HEAD_DIM][its
     * keys]: cw_scores reads each straight through */
    for (unsigned j0 = 0; j0 < T1p; j0 += 16 * CW_KEY_NV) {
      const unsigned w = T1p - j0 < 16 * CW_KEY_NV ? T1p - j0 : 16 * CW_KEY_NV;
      float *k = kt + (size_t)j0 * CF_HEAD_DIM;
      for (unsigned j = 0; j < w; j++) {
        const float *src = qkv + (size_t)(j0 + j) * 3 * CF_D + CF_D + h * CF_HEAD_DIM;
        for (unsigned d = 0; d < CF_HEAD_DIM; d++)
#ifdef CF_QK_SCALE
          k[(size_t)d * w + j] = j0 + j < T1 ? src[d] * (float)(CF_QK_SCALE) : 0.0f;
#else
          k[(size_t)d * w + j] = j0 + j < T1 ? src[d] : 0.0f;
#endif
      }
    }
    for (unsigned j = 0; j < T1; j++) {
      const float *src = qkv + (size_t)j * 3 * CF_D + 2 * CF_D + h * CF_HEAD_DIM;
      float *dst = vh + (size_t)j * CF_HEAD_PAD;
      for (unsigned d = 0; d < CF_HEAD_DIM; d++)
        dst[d] = src[d];
      for (unsigned d = CF_HEAD_DIM; d < CF_HEAD_PAD; d++)
        dst[d] = 0.0f;
    }
    unsigned i = 0;
    for (; i + CW_ATT_ROWS <= T1; i += CW_ATT_ROWS)
      cw_attn_rows(CW_ATT_ROWS, qkv, i, T1, h, kt, vh, sc, out);
    switch (T1 - i) {
    case 5: cw_attn_rows(5, qkv, i, T1, h, kt, vh, sc, out); break;
    case 4: cw_attn_rows(4, qkv, i, T1, h, kt, vh, sc, out); break;
    case 3: cw_attn_rows(3, qkv, i, T1, h, kt, vh, sc, out); break;
    case 2: cw_attn_rows(2, qkv, i, T1, h, kt, vh, sc, out); break;
    case 1: cw_attn_rows(1, qkv, i, T1, h, kt, vh, sc, out); break;
    default: break;
    }
  }
}

/* cf_glu */
static void cw_glu(const float *x, unsigned T1, float *y) {
  for (unsigned t = 0; t < T1; t++) {
    const float *p = x + (size_t)t * CF_FF;
    float *q = y + (size_t)t * CF_D;
    for (unsigned c = 0; c < CF_D; c += 16)
      wstore(q + c, wmul(wload(p + c), cw_sigmoid(wload(p + CF_D + c))));
  }
}

/* cf_dwconv_silu */
static void cw_dwconv_silu(const float *x, unsigned T1, const float *w, const float *b, float *y) {
  const unsigned half = CF_DW_KERNEL / 2;
  for (unsigned t = 0; t < T1; t++) {
    const unsigned j0 = t < half ? half - t : 0;
    const unsigned j1 = t + half >= T1 ? half + T1 - t : CF_DW_KERNEL;
    V16 acc[CW_DV];
    CF_UNROLL
    for (unsigned c = 0; c < CW_DV; c++)
      acc[c] = wzero();
    for (unsigned j = j0; j < j1; j++) {
      const float *p = x + (size_t)(t + j - half) * CF_D;
      const float *k = w + (size_t)j * CF_D;
      CF_UNROLL
      for (unsigned c = 0; c < CW_DV; c++)
        acc[c] = wfma(wload(p + 16 * c), wload(k + 16 * c), acc[c]);
    }
    float *q = y + (size_t)t * CF_D;
    CF_UNROLL
    for (unsigned c = 0; c < CW_DV; c++) {
      const V16 v = wadd(acc[c], wload(b + 16 * c));
      wstore(q + 16 * c, wmul(v, cw_sigmoid(v)));
    }
  }
}

/* cf_ffn: h += 0.5 · W2 SiLU(W1 LN(h)), a chunk of frames after another (no
 * frame looks at its neighbour here), so y and big stay in the cache. */
static void cw_ffn(float *h, unsigned T1, const float *ng, const float *nb, const float *w1,
                   const float *b1, const float *w2, const float *b2, float *y, float *big) {
  for (unsigned m = 0; m < T1; m += CW_CHUNK, h += CW_CHUNK * CF_D) {
    const unsigned mm = T1 - m < CW_CHUNK ? T1 - m : CW_CHUNK;
    cw_layer_norm(h, mm, ng, nb, y);
    cw_gemm_silu(y, CF_D, mm, CF_D, w1, CF_FF, b1, big, CF_FF);
    cw_gemm_residual(big, CF_FF, mm, CF_FF, w2, CF_D, b2, h, CF_D, 0.5f);
  }
}

void CF_MATMUL(const float *X, unsigned M, unsigned K, const float *W, unsigned N, const float *b,
               float *Y) {
  cw_gemm_store(X, K, M, K, W, N, b, Y, N);
}

/* CF_ENCODE: conformer.inc's steps, in the same work buffer. */
void CF_ENCODE(const CF_NET *net, const float *feat, const float *pe, unsigned T1, float *logits,
               float *work) {
  const unsigned T1p = cf_round16(T1);
  float *h   = work;                             /* [T1][CF_D] the residual stream */
  float *y   = h + (size_t)T1 * CF_D;            /* [T1][CF_D]                     */
  float *z   = y + (size_t)T1 * CF_D;            /* [T1][CF_ZD]                    */
  float *big = z + (size_t)T1 * CF_ZD;           /* [T1][max(3 CF_D, CF_FF)]       */
  float *kt  = big + (size_t)T1 * (3 * CF_D > CF_FF ? 3 * CF_D : CF_FF); /* [HEAD_DIM][T1p] */
  float *vh  = kt + (size_t)CF_HEAD_DIM * T1p;   /* [T1p][CF_HEAD_PAD]             */
  float *sc  = vh + (size_t)CF_HEAD_PAD * T1p;   /* [6][T1p]                       */

  cw_gemm_store(feat, CF_FEAT, T1, CF_FEAT, net->proj_w, CF_D, net->proj_b, h, CF_D);
  cw_layer_norm(h, T1, net->proj_ng, net->proj_nb, h);
  for (size_t i = 0; i < (size_t)T1 * CF_D; i += 16)
    wstore(h + i, wadd(wload(h + i), wload(pe + i)));

  for (unsigned l = 0; l < CF_LAYERS; l++) {
    const CF_LAYER *L = &net->layer[l];
    cw_ffn(h, T1, L->ffn1_ng, L->ffn1_nb, L->ffn1_w1, L->ffn1_b1, L->ffn1_w2, L->ffn1_b2, y, big);

    for (unsigned m = 0; m < T1; m += CW_CHUNK) {
      const unsigned mm = T1 - m < CW_CHUNK ? T1 - m : CW_CHUNK;
      cw_layer_norm(h + (size_t)m * CF_D, mm, L->attn_ng, L->attn_nb, y);
      cw_gemm_store(y, CF_D, mm, CF_D, L->qkv_w, 3 * CF_D, L->qkv_b, big + (size_t)m * 3 * CF_D,
                    3 * CF_D);
    }
    cw_attention(big, T1, z, kt, vh, sc);
    cw_gemm_residual(z, CF_ZD, T1, CF_ZD, L->out_w, CF_D, L->out_b, h, CF_D, 1.0f);

    for (unsigned m = 0; m < T1; m += CW_CHUNK) {
      const unsigned mm = T1 - m < CW_CHUNK ? T1 - m : CW_CHUNK;
      cw_layer_norm(h + (size_t)m * CF_D, mm, L->conv_ng, L->conv_nb, y);
      cw_gemm_store(y, CF_D, mm, CF_D, L->pwin_w, CF_FF, L->pwin_b, big, CF_FF);
      cw_glu(big, mm, z + (size_t)m * CF_D);
    }
    cw_dwconv_silu(z, T1, L->dw_w, L->dw_b, y);
    cw_gemm_residual(y, CF_D, T1, CF_D, L->pwout_w, CF_D, L->pwout_b, h, CF_D, 1.0f);

    cw_ffn(h, T1, L->ffn2_ng, L->ffn2_nb, L->ffn2_w1, L->ffn2_b1, L->ffn2_w2, L->ffn2_b2, y, big);
    cw_layer_norm(h, T1, L->final_ng, L->final_nb, h);
  }
  cw_layer_norm(h, T1, net->out_ng, net->out_nb, h);
  cw_gemm_store(h, CF_D, T1, CF_D, net->cls_w, CF_CLASSES_PAD, net->cls_b, logits,
                CF_CLASSES_PAD);
}
