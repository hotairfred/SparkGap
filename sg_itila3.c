/*
 * sg_itila3.c: True streaming coherent complex-baseband Bayesian CW channel decoder
 * for SparkGap (Phase 1 integration, Iteration 6 HF multipath model).
 *
 * Threading model:
 *   - Feed thread calls sg_itila3_push(p, re, im) at 200 Hz (O(1) SPSC ring write, ~5 ns).
 *   - Scanner worker pool calls sg_itila3_step(p) in parallel across active bins (off sc->lock).
 *   - Scanner calls sg_itila3_take_word(p, ...) to drain committed words, each with its times, Bayes factor and SNR.
 */

#define _POSIX_C_SOURCE 200112L   /* posix_memalign */
#include "sg_itila3.h"

#include <math.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef __AVX2__
#include <immintrin.h>
#endif
/* Hot loops built twice, AVX2/FMA and baseline, chosen at load time, as in itila2: a portable build gets most of the native speed. */
#if defined(__GNUC__) && !defined(__clang__) && defined(__x86_64__)
#define HOT_CLONES __attribute__((target_clones("arch=x86-64-v3", "default")))
#else
#define HOT_CLONES
#endif

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

#define RATE         200          /* 5 ms complex ticks/s */
#define STEP         50           /* 0.25 s DP update & commit step */
#define K_SPEEDS     12           /* log-spaced 8..48 WPM (~17.7% step, well inside SD_DIT=0.30) */
#define WPM_MIN      8.0
#define WPM_MAX      48.0
#define MAX_NODES    56           /* Morse prefix tree has 55 nodes */
#define N_STRIDE     64           /* 32-byte AVX2-aligned node stride (8 x float8) */
#define BEAM_K_MARGIN 7.5         /* posterior log-odds beam prune margin (nats) */
#define BEAM_K_PROBE  2.5         /* diffused log-prior threshold (nats) for automatic re-probe */
#define RB_MAX       256          /* max segment length + 2 (1.28 s; QUIET handles longer gaps) */
#define BPW          1024         /* 5.12 s ring buffer of backpointers (holds slow-CW adaptive lag) */
#define HRING        8192         /* 40.96 s power-of-2 history ring (>20 s EM + 5 s BPW) */
#define HRING_MASK   (HRING - 1)
#define QCAP         16384        /* 81.92 s SPSC input queue */
#define QMASK        (QCAP - 1)
#define M_FREQ       3
#define COH_FFT_N    256
#define COH_FADE_RHO 0.15
#define COH_RMAX     2.6
#define OUT_MAX      4096
#define MAX_WLEV     256
#define LOG_I0_N     1024
#define LOG_I0_MAX   64.0f
#define LOG_I0_SCALE 16.0f
#define LOG1PE_N     256
#define LOG1PE_MAX   8.0f
#define LOG1PE_SCALE 32.0f

/* Priors & model constants (Iteration 6) */
#define IDLE_STAY    (-0.001)
#define SWITCH_ADJ   (-3.0)
#define SWITCH_FAR   (-6.2)
#define CHAR_COST    3.5
#define ELEM_COST    0.7
#define PUNCT_PEN    2.0
#define LOG_P_LGAP   (-0.248461359)  /* log(0.78): empirical CW letter-gap base rate */
#define LOG_P_WGAP   (-1.514127733)  /* log(0.22): empirical CW word-gap base rate (~4-5 char words) */
#define SD_DIT       0.30
#define SD_DAH       0.26
#define SD_GE        0.48
#define SD_GL        0.35
#define SD_GW        0.38
#define RGW_PRIOR    5.9          /* midpoint between contest 5.0-dit and textbook 7.0-dit word gaps */
#define RGW_RGL_MIN  1.55         /* min word-gap / letter-gap separation ratio */
#define W_PRIOR      8.0
#define FIST_TAU_S   20.0
#define GAP_RING_N   32           /* recent inter-character gaps for Bayesian EM + BIC */
#define EG_RING_N    48           /* recent element gaps inside committed letters: the sender's element-gap spread */
#define GAP_SD_MIN   0.12         /* floor of a learned gap spread (log units): identical gaps cannot collapse it */
#define GAP_TAU_S    30.0         /* exponential decay horizon for gap mixture */
#define GAP_RESET_TICKS (8 * RATE) /* >8 s silence starts a fresh over/sender gap prior */
#define GAP_MIN_U    1.8          /* min inter-character silence (dits) */
#define GAP_MAX_U    120.0        /* idle uniform support upper bound (dits) */
#define GAP_SD_L     0.24         /* within-sender letter-gap log-normal spread */
#define GAP_SD_W     0.26         /* within-sender word-gap log-normal spread */
#define GAP_SD_L0    0.29         /* cold-start letter-gap predictive SD (4.9-dit crossover) */
#define GAP_SD_W0    0.31         /* cold-start word-gap predictive SD */
#define GAP_PI_L     0.74
#define GAP_PI_W     0.22
#define GAP_PI_I     0.04
#define LAG_TICKS    300          /* 1.5 s fixed lookahead commit */
#define HIST_TICKS   (20 * RATE)  /* 20 s causal EM horizon */
#define MIN_WORD_BF  1.5
#define TOKEN_PRIOR  2.0          /* log bonus for a callsign-shaped word or a common word (itila2's) */
#define SEG_MAX      96           /* letters weighed at once: the open word and the look-ahead */

typedef struct {
    int dot[MAX_NODES];
    int dash[MAX_NODES];
    int parent[MAX_NODES];
    int is_dash[MAX_NODES];
    char ch[MAX_NODES];
    double char_prior[MAX_NODES];
    int n_nodes;
    int dot_kids[MAX_NODES], dot_parents[MAX_NODES], n_dot;
    int dash_kids[MAX_NODES], dash_parents[MAX_NODES], n_dash;
    /* Non-root dot/dash edges padded to 32 for contiguous AVX2 mark transitions */
    int dot_nr_parent[32], dot_nr_kid[32], n_dot_nr;
    int dash_nr_parent[32], dash_nr_kid[32], n_dash_nr;
    int root_e, root_t;
} morse_tree_t;

typedef struct {
    double dw_w, dw_m;
    double rd_w, rd_m;
    double dw, rd, rgl, rgw;
    double last_pow;
    int64_t last_t;
} fist_state_t;

typedef struct {
    double x[GAP_RING_N];         /* log(gap_ticks / u_k) */
    double w[GAP_RING_N];         /* mark confidence weight */
    int64_t t[GAP_RING_N];        /* observation tick */
    int head;
    int count;
    double ml0, mw0;              /* H0 (standard conjugate) log means */
    double ml1, mw1;              /* H1 (broad/Farnsworth) log means */
    double p1;                    /* BMA posterior P(H1 | gaps) */
    double sd_l, sd_w;            /* posterior predictive log-gap SDs (shrink with n_eff) */
    double rgl_post, rgw_post;    /* BMA posterior geometric means (dits) */
    double bnd_u;                 /* word-break boundary (dits) for silence flush & wake guard */
    double ex[EG_RING_N];         /* log(element gap / dit) inside recent committed letters */
    int e_head, e_count;
    double sd_ge, sd_gl;          /* this sender's element- and letter-gap spreads, for the DP's gap tables */
} gap_model_t;

typedef struct {
    int ch;
    int64_t start;
    int64_t end;
    int speed_k;
    int mark_n;
    double mark_llr;
    int d_lgap;
    int d_wgap;
    int n_dits, n_dahs, n_egaps;
    int dits[8], dahs[8], egaps[8];
} tb_char_t;

typedef struct {
    /* Lock-free SPSC complex input ring (written by feed thread, read by worker) */
    float q_re[QCAP];
    float q_im[QCAP];
    uint64_t q_wr;
    uint64_t q_rd;

    /* Streaming time & history ring (indexed by t & HRING_MASK) */
    int64_t t_cur;                /* total ticks processed into DP */
    int64_t last_end;
    int64_t last_commit_t;
    int64_t prev_end_committed;
    int64_t last_renorm_t;

    double *zr_ring, *zi_ring;    /* raw 200 Hz complex baseband */
    double *ur_ring, *ui_ring;    /* NCO-demixed raw baseband */
    double *yp_ring;              /* 20 ms coherent probe magnitude */
    double *Cr[M_FREQ], *Ci[M_FREQ]; /* SNR-normalized soft-limited prefix sums */
    double *P_ring;               /* prefix sum of |u'|^2 for exact Cauchy-Schwarz skip */
    double *a_ring, *s_ring;      /* causal a_ref, sig_p per tick */
    uint8_t *hs_ring;

    double f_track;
    int f_locked;
    double nco_phi;
    double sig_p_est, amp_est;
    int has_sig;

    /* Incremental running PSD (1 FFT per 0.64 s instead of 37 FFTs per 0.5 s) */
    double psd_long[COH_FFT_N];
    double psd_short[COH_FFT_N];
    double psd_pk_snr;
    int64_t next_fft_t;
    int psd_n;

    /* Incremental complex phasors for M_FREQ prefix sums (zero trig per sample) */
    double ph_r[M_FREQ], ph_i[M_FREQ];

    /* DP tables (lazily allocated only once BIC detects a real keyed signal on this bin) */
    int     dp_alloc;
    int     dp_needs_reset;       /* O(1) sleep flag: re-init 1 ring row when signal returns */
    int64_t dp_start_t;
    int64_t last_sig_t;
    int64_t last_wake_t;          /* wake all K speeds after onset / silence / over-switch */
    int64_t last_mark_blk_t;      /* last block with energy above noise probe threshold */
    double  key_yp_ema;           /* smoothed key-down probe peak for over-switch detection */
    double  k_logp[K_SPEEDS];     /* tempered causal log-posterior over WPM bins (<= 0, max = 0) */
    uint8_t k_active[K_SPEEDS];
    int     k_clean_cnt[K_SPEEDS]; /* consecutive inactive ticks cleared in RB_MAX ring */
    double  lp_dw, lp_rd, lp_rgl, lp_rgw, lp_sdge, lp_sdgl;
    uint8_t lp_valid[K_SPEEDS];
    float   *A;                   /* [K][RB_MAX][N_STRIDE] k-major for L1/L2 locality */
    float   *G_last;              /* [K][N_STRIDE] current-tick element-gap buffer (3 KB, no ring) */
    float   *Gdot, *Gdash;        /* [K][RB_MAX][32] k-major AVX2-aligned parent-gathered G buffers */
    double  *R, *RL;
    double  *root_sw_val, *best_ch_val;
    uint8_t *root_sw_code;
    int16_t *best_ch_node;
    uint8_t *bpA, *bpG;
    int16_t *bpR_d, *bpR_n, *bpRL_d, *bpRL_n;
    uint8_t *bpSrc;

    double lp_dit[K_SPEEDS][RB_MAX];
    double lp_dah[K_SPEEDS][RB_MAX];
    double lp_ge [K_SPEEDS][RB_MAX];
    double lp_gl [K_SPEEDS][RB_MAX];
    double lp_gw [K_SPEEDS][RB_MAX];
    int dit_lo[K_SPEEDS], dit_hi[K_SPEEDS];
    int dah_lo[K_SPEEDS], dah_hi[K_SPEEDS];
    int ge_lo[K_SPEEDS],  ge_hi[K_SPEEDS];
    int gl_lo[K_SPEEDS],  gl_hi[K_SPEEDS];
    int gw_lo[K_SPEEDS],  gw_hi[K_SPEEDS];
    int64_t last_est_t;
    double a_ref_cur, rho_cur;

    fist_state_t fist;
    gap_model_t  gapm;

    /* Word assembly buffer */
    char cur_word[64];
    int  cur_wlen;
    double cur_mllr, cur_mpow, cur_wpm_sum;
    int cur_mn;
    int64_t cur_s0, cur_s1;

    /* Committed output buffer (drained a word at a time by sg_itila3_take_word) */
    char out[OUT_MAX];
    int olen;
    struct { double t0, t1; float bf, snr; } wmeta[MAX_WLEV];   /* each queued word's facts, in order */
    int nlev;
    /* Real-time UI tap buffer (drained independently by sg_itila3_tap_take without touching out) */
    char tap_out[OUT_MAX];
    int tap_olen;
    double wpm_ema;
    double snr500_ema;
} Itila3Chan;

static const struct { char c; const char *code; } MORSE_TBL[] = {
    {'A', ".-"},    {'B', "-..."},  {'C', "-.-."},  {'D', "-.."},   {'E', "."},
    {'F', "..-."},  {'G', "--."},   {'H', "...."},  {'I', ".."},    {'J', ".---"},
    {'K', "-.-"},   {'L', ".-.."},  {'M', "--"},    {'N', "-."},    {'O', "---"},
    {'P', ".--."},  {'Q', "--.-"},  {'R', ".-."},   {'S', "..."},   {'T', "-"},
    {'U', "..-"},   {'V', "...-"},  {'W', ".--"},   {'X', "-..-"},  {'Y', "-.--"},
    {'Z', "--.."},  {'0', "-----"}, {'1', ".----"}, {'2', "..---"}, {'3', "...--"},
    {'4', "....-"}, {'5', "....."}, {'6', "-...."}, {'7', "--..."}, {'8', "---.."},
    {'9', "----."}, {'/', "-..-."}, {'?', "..--.."}, {'.', ".-.-.-"}, {',', "--..--"},
    {'=', "-...-"}, {0, NULL}
};

static morse_tree_t g_tr;
static double g_speeds[K_SPEEDS], g_units[K_SPEEDS];
static double g_log_d[RB_MAX];
static double g_hann256[COH_FFT_N];
static float  g_log_i0_tbl[LOG_I0_N + 2];
static float  g_log1pe_tbl[LOG1PE_N + 2];
static double g_df_cos[M_FREQ], g_df_sin[M_FREQ];
static FILE  *g_dump_fp = NULL;
static pthread_mutex_t g_dump_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_once_t g_init_once = PTHREAD_ONCE_INIT;

static inline double log_i0_exact(double z) {
    if (z <= 0.0) return 0.0;
    if (z <= 3.75) {
        double t = z / 3.75;
        t *= t;
        double v = 1.0 + t * (3.5156229 + t * (3.0899424 + t * (1.2067492
                   + t * (0.2659732 + t * (0.0360768 + t * 0.0045813)))));
        return log(v);
    } else {
        double t = 3.75 / z;
        double e = (0.39894228 + t * (0.01328592 + t * (0.00225319
                   + t * (-0.00157565 + t * (0.00916281 + t * (-0.02057706
                   + t * (0.02635537 + t * (-0.01647633 + t * 0.00392377)))))))) / sqrt(z);
        if (e < 1e-300) e = 1e-300;
        return z + log(e);
    }
}

static void init_tables_once(void) {
    memset(&g_tr, 0, sizeof(g_tr));
    for (int i = 0; i < MAX_NODES; i++) {
        g_tr.dot[i] = -1; g_tr.dash[i] = -1; g_tr.parent[i] = -1;
    }
    g_tr.n_nodes = 1;
    for (int i = 0; MORSE_TBL[i].code; i++) {
        int n = 0;
        for (const char *p = MORSE_TBL[i].code; *p; p++) {
            int *kids = (*p == '.') ? g_tr.dot : g_tr.dash;
            if (kids[n] < 0) {
                int c = g_tr.n_nodes++;
                kids[n] = c;
                g_tr.parent[c] = n;
                g_tr.is_dash[c] = (*p == '-');
            }
            n = kids[n];
        }
        g_tr.ch[n] = MORSE_TBL[i].c;
    }
    g_tr.n_dot = g_tr.n_dash = 0;
    g_tr.n_dot_nr = g_tr.n_dash_nr = 0;
    for (int n = 0; n < g_tr.n_nodes; n++) {
        if (g_tr.dot[n] >= 0) {
            g_tr.dot_parents[g_tr.n_dot] = n;
            g_tr.dot_kids[g_tr.n_dot] = g_tr.dot[n];
            g_tr.n_dot++;
            if (n != 0 && g_tr.n_dot_nr < 32) {
                g_tr.dot_nr_parent[g_tr.n_dot_nr] = n;
                g_tr.dot_nr_kid[g_tr.n_dot_nr] = g_tr.dot[n];
                g_tr.n_dot_nr++;
            }
        }
        if (g_tr.dash[n] >= 0) {
            g_tr.dash_parents[g_tr.n_dash] = n;
            g_tr.dash_kids[g_tr.n_dash] = g_tr.dash[n];
            g_tr.n_dash++;
            if (n != 0 && g_tr.n_dash_nr < 32) {
                g_tr.dash_nr_parent[g_tr.n_dash_nr] = n;
                g_tr.dash_nr_kid[g_tr.n_dash_nr] = g_tr.dash[n];
                g_tr.n_dash_nr++;
            }
        }
        char c = g_tr.ch[n];
        if (!c) g_tr.char_prior[n] = -1e30;
        else if ((c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9')) g_tr.char_prior[n] = -CHAR_COST;
        else g_tr.char_prior[n] = -(CHAR_COST + PUNCT_PEN);
    }
    g_tr.root_e = g_tr.dot[0];
    g_tr.root_t = g_tr.dash[0];

    for (int k = 0; k < K_SPEEDS; k++) {
        g_speeds[k] = WPM_MIN * pow(WPM_MAX / WPM_MIN, (double)k / (K_SPEEDS - 1));
        g_units[k] = 240.0 / g_speeds[k];
    }
    g_log_d[0] = 0.0;
    for (int d = 1; d < RB_MAX; d++) g_log_d[d] = log((double)d);
    for (int i = 0; i < COH_FFT_N; i++) {
        g_hann256[i] = 0.5 * (1.0 - cos(2.0 * M_PI * (double)i / (double)(COH_FFT_N - 1)));
    }
    for (int i = 0; i <= LOG_I0_N + 1; i++) {
        g_log_i0_tbl[i] = (float)log_i0_exact((double)i / (double)LOG_I0_SCALE);
    }
    for (int i = 0; i <= LOG1PE_N + 1; i++) {
        g_log1pe_tbl[i] = (float)log(1.0 + exp(-(double)i / (double)LOG1PE_SCALE));
    }
    const double df_offs[M_FREQ] = { -2.0, 0.0, +2.0 };
    for (int m = 0; m < M_FREQ; m++) {
        double a = -2.0 * M_PI * df_offs[m] / (double)RATE;
        g_df_cos[m] = cos(a);
        g_df_sin[m] = sin(a);
    }
    const char *dp = getenv("ITILA3_STAGE_DUMP");
    if (dp && dp[0]) {
        g_dump_fp = fopen(dp, "a");
    }
}

static void init_tables(void) {
    pthread_once(&g_init_once, init_tables_once);
}

static inline double clipd(double x, double lo, double hi) {
    return x < lo ? lo : (x > hi ? hi : x);
}

static inline float fast_log_i0f(float z) {
    if (z <= 0.0f) return 0.0f;
    if (z < LOG_I0_MAX) {
        float pos = z * LOG_I0_SCALE;
        int idx = (int)pos;
        float frac = pos - (float)idx;
        return g_log_i0_tbl[idx] + frac * (g_log_i0_tbl[idx + 1] - g_log_i0_tbl[idx]);
    }
    /* Fast IEEE bit-cast logf for z >= 64 (avoids libm logf on strong CW dahs; < 2e-6 error) */
    float x = 6.28318530718f * z;
    union { float f; uint32_t u; } ux = { x };
    float e = (float)((int)(ux.u >> 23) - 127);
    ux.u = (ux.u & 0x007fffffu) | 0x3f800000u;
    float m = ux.f;
    float y = (m - 1.0f) / (m + 1.0f);
    float y2 = y * y;
    float lm = 2.0f * y * (1.0f + y2 * (0.33333333f + y2 * (0.20000000f + y2 * 0.14285714f)));
    float lx = e * 0.69314718056f + lm;
    return z - 0.5f * lx + 0.125f / z;
}

#ifdef __AVX2__
static inline __m256 fast_logf_avx2(__m256 x) {
    const __m256i exp_mask = _mm256_set1_epi32(0x007fffff);
    const __m256i exp_one  = _mm256_set1_epi32(0x3f800000);
    const __m256i exp_bias = _mm256_set1_epi32(127);
    const __m256  v_one    = _mm256_set1_ps(1.0f);
    const __m256  v_half   = _mm256_set1_ps(0.5f);
    const __m256  v_sqrt2  = _mm256_set1_ps(1.41421356f);
    const __m256  v_ln2    = _mm256_set1_ps(0.69314718056f);
    __m256i xi = _mm256_castps_si256(x);
    __m256  e  = _mm256_cvtepi32_ps(_mm256_sub_epi32(_mm256_srli_epi32(xi, 23), exp_bias));
    __m256  m  = _mm256_castsi256_ps(_mm256_or_si256(_mm256_and_si256(xi, exp_mask), exp_one));
    __m256  gt = _mm256_cmp_ps(m, v_sqrt2, _CMP_GT_OQ);
    m = _mm256_blendv_ps(m, _mm256_mul_ps(m, v_half), gt);
    e = _mm256_add_ps(e, _mm256_and_ps(gt, v_one));
    __m256 u = _mm256_sub_ps(m, v_one);
    /* Zero-division degree-7 polynomial for log(1 + u) on [-0.293, +0.414] (max err < 2e-5) */
    __m256 p = _mm256_fmadd_ps(u, _mm256_set1_ps(0.14285714f), _mm256_set1_ps(-0.16666667f));
    p = _mm256_fmadd_ps(u, p, _mm256_set1_ps(0.20000000f));
    p = _mm256_fmadd_ps(u, p, _mm256_set1_ps(-0.25000000f));
    p = _mm256_fmadd_ps(u, p, _mm256_set1_ps(0.33333333f));
    p = _mm256_fmadd_ps(u, p, _mm256_set1_ps(-0.50000000f));
    p = _mm256_fmadd_ps(u, p, v_one);
    return _mm256_fmadd_ps(e, v_ln2, _mm256_mul_ps(u, p));
}

static inline __m256 fast_log_i0f_avx2(__m256 z) {
    const __m256 v_zero   = _mm256_setzero_ps();
    const __m256 v_thr    = _mm256_set1_ps(3.75f);
    const __m256 v_inv375 = _mm256_set1_ps(1.0f / 3.75f);
    z = _mm256_max_ps(z, v_zero);

    /* Branch A: z < 3.75 */
    __m256 t = _mm256_min_ps(_mm256_mul_ps(z, v_inv375), _mm256_set1_ps(1.0f));
    __m256 t2 = _mm256_mul_ps(t, t);
    __m256 poly = _mm256_fmadd_ps(t2, _mm256_set1_ps(0.0045813f), _mm256_set1_ps(0.0360768f));
    poly = _mm256_fmadd_ps(t2, poly, _mm256_set1_ps(0.2659732f));
    poly = _mm256_fmadd_ps(t2, poly, _mm256_set1_ps(1.2067492f));
    poly = _mm256_fmadd_ps(t2, poly, _mm256_set1_ps(3.0899424f));
    poly = _mm256_fmadd_ps(t2, poly, _mm256_set1_ps(3.5156229f));
    poly = _mm256_fmadd_ps(t2, poly, _mm256_set1_ps(1.0f));
    __m256 res_lo = fast_logf_avx2(poly);

    /* Branch B: z >= 3.75 (zero division via fast 12-bit rcp_ps; < 2e-5 error for z >= 3.75) */
    __m256 zs = _mm256_max_ps(z, v_thr);
    __m256 l2piz = fast_logf_avx2(_mm256_mul_ps(_mm256_set1_ps(6.28318530718f), zs));
    __m256 inv_z = _mm256_rcp_ps(zs);
    __m256 corr  = _mm256_fmadd_ps(inv_z, _mm256_set1_ps(0.0625f), _mm256_set1_ps(0.125f));
    __m256 res_hi = _mm256_add_ps(_mm256_fnmadd_ps(_mm256_set1_ps(0.5f), l2piz, zs),
                                  _mm256_mul_ps(inv_z, corr));

    __m256 mask_lo = _mm256_cmp_ps(z, v_thr, _CMP_LT_OQ);
    return _mm256_blendv_ps(res_hi, res_lo, mask_lo);
}

static inline __m256 fast_logaddexpf_avx2(__m256 a, __m256 b) {
    __m256 mx = _mm256_max_ps(a, b);
    __m256 mn = _mm256_min_ps(a, b);
    __m256 diff = _mm256_sub_ps(mx, mn);
    __m256 neg_d = _mm256_max_ps(_mm256_sub_ps(_mm256_setzero_ps(), diff), _mm256_set1_ps(-16.0f));
    __m256 t = _mm256_mul_ps(neg_d, _mm256_set1_ps(1.44269504089f));
    __m256 n = _mm256_floor_ps(t);
    __m256 f = _mm256_sub_ps(t, n);
    __m256 p = _mm256_fmadd_ps(f, _mm256_set1_ps(0.00961813f), _mm256_set1_ps(0.05550411f));
    p = _mm256_fmadd_ps(f, p, _mm256_set1_ps(0.24022651f));
    p = _mm256_fmadd_ps(f, p, _mm256_set1_ps(0.69314718f));
    p = _mm256_fmadd_ps(f, p, _mm256_set1_ps(1.0f));
    __m256i ni = _mm256_slli_epi32(_mm256_add_epi32(_mm256_cvttps_epi32(n), _mm256_set1_epi32(127)), 23);
    __m256 ex = _mm256_mul_ps(p, _mm256_castsi256_ps(ni));
    __m256 active = _mm256_cmp_ps(diff, _mm256_set1_ps(14.0f), _CMP_LT_OQ);
    ex = _mm256_and_ps(ex, active);
    /* Exact log(1 + ex) for ex in [0, 1] via minimax degree-5 polynomial (max err < 2e-4) */
    __m256 l1p = _mm256_fmadd_ps(ex, _mm256_set1_ps(0.0816158f), _mm256_set1_ps(-0.2237435f));
    l1p = _mm256_fmadd_ps(ex, l1p, _mm256_set1_ps(0.3354837f));
    l1p = _mm256_fmadd_ps(ex, l1p, _mm256_set1_ps(-0.5002695f));
    l1p = _mm256_fmadd_ps(ex, l1p, _mm256_set1_ps(1.0000180f));
    return _mm256_fmadd_ps(ex, l1p, mx);
}
#endif

static inline float fast_logaddexpf(float a, float b) {
    float mx = a > b ? a : b;
    float diff = mx - (a > b ? b : a);
    if (diff >= LOG1PE_MAX) return mx;
    float pos = diff * LOG1PE_SCALE;
    int idx = (int)pos;
    float frac = pos - (float)idx;
    return mx + g_log1pe_tbl[idx] + frac * (g_log1pe_tbl[idx + 1] - g_log1pe_tbl[idx]);
}

static inline double log_i0(double z) {
    return (double)fast_log_i0f((float)z);
}

static inline double lognorm_pdf(int d, double mean, double sd) {
    double ld = log((double)d);
    double lm = log(mean);
    double z = (ld - lm) / sd;
    return -log(sd / 0.30) - 0.5 * z * z;
}

static int cmp_double(const void *a, const void *b) {
    double x = *(const double *)a, y = *(const double *)b;
    return (x > y) - (x < y);
}

static inline double sample_mark_llr_fade_fast(
    double y, double sig, double inv_sig2,
    double a_over_sig2, double a2_over_2sig2,
    double rho, double log_1mr, double log_r, double sig2_over_asafe)
{
    double r_log = (double)fast_log_i0f((float)(y * a_over_sig2)) - a2_over_2sig2;
    if (rho <= 1e-6) return r_log;
    double y_safe = y > 0.5 * sig ? y : 0.5 * sig;
    double f_log = log(sig2_over_asafe / y_safe) + (y * y) * (0.5 * inv_sig2);
    return (double)fast_logaddexpf((float)(log_1mr + r_log), (float)(log_r + f_log));
}

static inline double sample_mark_llr_fade(double y, double a, double sig, double sig2) {
    double inv_sig2 = 1.0 / sig2;
    double rho = 0.08 * clipd((a / sig - 4.0) / 4.0, 0.0, 1.0);
    double a_safe = a > 1.5 * sig ? a : 1.5 * sig;
    double log_1mr = (rho > 1e-6) ? log(1.0 - rho) : 0.0;
    double log_r   = (rho > 1e-6) ? log(rho) : -30.0;
    return sample_mark_llr_fade_fast(y, sig, inv_sig2,
                                     a * inv_sig2, 0.5 * a * a * inv_sig2,
                                     rho, log_1mr, log_r, sig2 / a_safe);
}

static void fft256(double *re, double *im) {
    int j = 0;
    for (int i = 0; i < COH_FFT_N; i++) {
        if (i < j) {
            double tr = re[i]; re[i] = re[j]; re[j] = tr;
            double ti = im[i]; im[i] = im[j]; im[j] = ti;
        }
        int bit = COH_FFT_N >> 1;
        while (j & bit) { j ^= bit; bit >>= 1; }
        j |= bit;
    }
    for (int len = 2; len <= COH_FFT_N; len <<= 1) {
        double ang = -2.0 * M_PI / (double)len;
        double wlen_r = cos(ang), wlen_i = sin(ang);
        for (int i = 0; i < COH_FFT_N; i += len) {
            double wr = 1.0, wi = 0.0;
            int half = len >> 1;
            for (int k = 0; k < half; k++) {
                int u = i + k, v = u + half;
                double vr = re[v] * wr - im[v] * wi;
                double vi = re[v] * wi + im[v] * wr;
                re[v] = re[u] - vr; im[v] = im[u] - vi;
                re[u] += vr; im[u] += vi;
                double nwr = wr * wlen_r - wi * wlen_i;
                wi = wr * wlen_i + wi * wlen_r;
                wr = nwr;
            }
        }
    }
}

static double estimate_freq_ring(
    const double *zr, const double *zi, int64_t w0, int64_t w1,
    double fmax_hz, double *peak_snr_out, int *nb_out)
{
    int64_t n = w1 - w0;
    if (n < 64) {
        if (peak_snr_out) *peak_snr_out = 0.0;
        if (nb_out) *nb_out = 0;
        return 0.0;
    }
    double psd[COH_FFT_N];
    memset(psd, 0, sizeof(psd));
    int nb = 0;
    if (n < COH_FFT_N) {
        double re[COH_FFT_N], im[COH_FFT_N];
        memset(re, 0, sizeof(re)); memset(im, 0, sizeof(im));
        for (int i = 0; i < (int)n; i++) {
            double w = 0.5 * (1.0 - cos(2.0 * M_PI * (double)i / (double)(n - 1)));
            int idx = (int)((w0 + i) & HRING_MASK);
            re[i] = zr[idx] * w;
            im[i] = zi[idx] * w;
        }
        fft256(re, im);
        for (int k = 0; k < COH_FFT_N; k++) psd[k] = re[k] * re[k] + im[k] * im[k];
        nb = 1;
    } else {
        int step = COH_FFT_N / 2;
        for (int64_t s = w0; s + COH_FFT_N <= w1; s += step) {
            double re[COH_FFT_N], im[COH_FFT_N];
            for (int i = 0; i < COH_FFT_N; i++) {
                int idx = (int)((s + i) & HRING_MASK);
                re[i] = zr[idx] * g_hann256[i];
                im[i] = zi[idx] * g_hann256[i];
            }
            fft256(re, im);
            for (int k = 0; k < COH_FFT_N; k++) psd[k] += re[k] * re[k] + im[k] * im[k];
            nb++;
        }
    }
    if (nb > 0) for (int k = 0; k < COH_FFT_N; k++) psd[k] /= (double)nb;
    if (nb_out) *nb_out = nb;

    double df = (double)RATE / (double)COH_FFT_N;
    int kmax = (int)(fmax_hz / df);
    if (kmax > COH_FFT_N / 2 - 2) kmax = COH_FFT_N / 2 - 2;

    double vals[COH_FFT_N];
    int nv = 0;
    double best_p = -1.0;
    int best_k = 0;
    for (int k = -kmax; k <= kmax; k++) {
        int idx = (k + COH_FFT_N) & (COH_FFT_N - 1);
        double p = psd[idx];
        vals[nv++] = p;
        if (p > best_p) { best_p = p; best_k = k; }
    }
    qsort(vals, (size_t)nv, sizeof(double), cmp_double);
    double med_p = vals[nv / 2];
    if (peak_snr_out) *peak_snr_out = (med_p > 1e-30) ? (best_p / med_p) : 0.0;

    int im1 = (best_k - 1 + COH_FFT_N) & (COH_FFT_N - 1);
    int i0  = (best_k     + COH_FFT_N) & (COH_FFT_N - 1);
    int ip1 = (best_k + 1 + COH_FFT_N) & (COH_FFT_N - 1);
    double ym1 = log(fmax(psd[im1], 1e-30));
    double y0  = log(fmax(psd[i0],  1e-30));
    double yp1 = log(fmax(psd[ip1], 1e-30));
    double denom = (ym1 - 2.0 * y0 + yp1);
    double delta = (fabs(denom) > 1e-12) ? clipd(0.5 * (ym1 - yp1) / denom, -0.5, 0.5) : 0.0;
    return ((double)best_k + delta) * df;
}

HOT_CLONES static void estimate_signal_ring(
    const double *y, int64_t w0, int64_t w1, double tau_ms,
    double *sig_io, double *amp_io, int *has_sig_out)
{
    int64_t n = w1 - w0;
    if (n < 20) {
        double s2 = 0.0;
        for (int64_t i = w0; i < w1; i++) {
            double yi = y[i & HRING_MASK];
            s2 += yi * yi;
        }
        double sig = sqrt(fmax(s2 / (2.0 * fmax(1.0, (double)n)), 1e-18));
        *sig_io = sig;
        *amp_io = 2.6 * sig;
        *has_sig_out = 0;
        return;
    }

    int64_t rec2_start = w1 - (int64_t)(2.5 * RATE);
    if (rec2_start < w0) rec2_start = w0;
    double rbuf[256];
    int64_t rlen = w1 - rec2_start;
    int64_t rstride = rlen > 256 ? rlen / 256 : 1;
    int rm = 0;
    double r_max = 0.0;
    for (int64_t i = rec2_start; i < w1; i += rstride) {
        double yi = y[i & HRING_MASK];
        if (yi > r_max) r_max = yi;
    }
    for (int64_t i = rec2_start; i < w1 && rm < 256; i += rstride) {
        double yi = y[i & HRING_MASK];
        if (yi > 1e-6 * r_max) rbuf[rm++] = yi;
    }
    double p92_rec = 0.0, p20_rec = 0.0;
    if (rm >= 10) {
        qsort(rbuf, (size_t)rm, sizeof(double), cmp_double);
        p20_rec = rbuf[(int)(0.20 * (rm - 1))];
        p92_rec = rbuf[(int)(0.92 * (rm - 1))];
    }

    double y_max = 0.0;
    int64_t stride = (n + 511) / 512;
    if (stride < 1) stride = 1;
    for (int64_t i = w0; i < w1; i += stride) {
        double yi = y[i & HRING_MASK];
        if (yi > y_max) y_max = yi;
    }

    int over_switched = (p92_rec > 0.0 && y_max > 0.0 && p92_rec < 0.25 * y_max && p92_rec > 4.2 * p20_rec);
    if (over_switched) {
        int64_t new_w0 = w1 - (int64_t)(3.5 * RATE);
        if (new_w0 > w0) {
            w0 = new_w0;
            n = w1 - w0;
            stride = (n + 511) / 512;
            if (stride < 1) stride = 1;
            y_max = 0.0;
            for (int64_t i = w0; i < w1; i += stride) {
                double yi = y[i & HRING_MASK];
                if (yi > y_max) y_max = yi;
            }
        }
    }

    double buf[512];
    int m = 0;
    double nz_floor = 1e-6 * y_max;
    for (int64_t i = w0; i < w1 && m < 512; i += stride) {
        double yi = y[i & HRING_MASK];
        if (yi > nz_floor) buf[m++] = yi;
    }
    if (m < 10) {
        double sig0 = fmax(y_max * 0.02, 1e-9);
        *sig_io = sig0;
        *amp_io = 2.6 * sig0;
        *has_sig_out = 0;
        return;
    }

    double sum_y2 = 0.0;
    for (int i = 0; i < m; i++) sum_y2 += buf[i] * buf[i];
    double sig0_2 = fmax(sum_y2 / (2.0 * (double)m), 1e-18);
    double sig0 = sqrt(sig0_2);
    double ll0 = 0.0;
    for (int i = 0; i < m; i++) {
        double yi = buf[i];
        ll0 += log(yi / sig0_2) - (yi * yi) / (2.0 * sig0_2);
    }

    qsort(buf, (size_t)m, sizeof(double), cmp_double);
    double p20 = buf[(int)(0.20 * (m - 1))];
    double p92 = buf[(int)(0.92 * (m - 1))];
    double p92_ref = over_switched ? p92_rec : p92;
    double sig_min = fmax(0.015 * p92_ref, 1e-9);
    double sig = fmax(p20 / 0.6680, sig_min);
    double sig2 = sig * sig;
    double a_est = sqrt(fmax(0.0, p92 * p92 - 2.0 * sig2));
    if (a_est < 1.5 * sig) a_est = 1.5 * sig;

    double pi = 0.35;
    int64_t rec_start = w1 - (int64_t)(1.5 * RATE);
    if (rec_start < w0) rec_start = w0;
    double a_fast = a_est;

    for (int it = 0; it < 10; it++) {
        double w0_sum = 0.0, y2_0_sum = 0.0;
        double w1_sum = 0.0, y2_1_sum = 0.0;
        double w1_rec = 0.0, y2_1_rec = 0.0;
        double pi_log_odds = log(pi / (1.0 - pi));
        double inv_sig2 = 1.0 / sig2;
        double a_over_sig2 = a_est * inv_sig2;
        double a2_over_2sig2 = 0.5 * a_est * a_est * inv_sig2;
        double rho_em = 0.08 * clipd((a_est / sig - 4.0) / 4.0, 0.0, 1.0);
        double log_1mr = (rho_em > 1e-6) ? log(1.0 - rho_em) : 0.0;
        double log_r   = (rho_em > 1e-6) ? log(rho_em) : -30.0;
        double a_safe  = a_est > 1.5 * sig ? a_est : 1.5 * sig;
        double sig2_over_asafe = sig2 / a_safe;

        for (int64_t i = w0; i < w1; i += stride) {
            double yi = y[i & HRING_MASK];
            if (yi <= nz_floor) continue;
            double y2 = yi * yi;
            double lr = sample_mark_llr_fade_fast(yi, sig, inv_sig2,
                                                  a_over_sig2, a2_over_2sig2,
                                                  rho_em, log_1mr, log_r, sig2_over_asafe);
            double z = clipd(lr + pi_log_odds, -30.0, 30.0);
            double g = 1.0 / (1.0 + exp(-z));
            double g0 = 1.0 - g;
            w0_sum += g0; y2_0_sum += g0 * y2;
            w1_sum += g;  y2_1_sum += g * y2;
            if (i >= rec_start) { w1_rec += g; y2_1_rec += g * y2; }
        }
        double tot = w0_sum + w1_sum;
        if (tot > 5.0) pi = clipd((w1_sum + 1.0) / (tot + 4.0), 0.02, 0.70);
        if (w0_sum > 5.0) {
            sig2 = fmax(y2_0_sum / (2.0 * w0_sum), sig_min * sig_min);
            sig = sqrt(sig2);
        }
        if (w1_sum > 3.0) {
            a_est = sqrt(fmax(0.0, y2_1_sum / w1_sum - 2.0 * sig2));
            if (a_est < 0.5 * sig) a_est = 0.5 * sig;
            if (w1_rec > 3.0) {
                a_fast = sqrt(fmax(0.0, y2_1_rec / w1_rec - 2.0 * sig2));
                if (a_fast < 0.5 * sig) a_fast = 0.5 * sig;
            } else a_fast = a_est;
        } else {
            a_est = 0.5 * sig; a_fast = a_est;
        }
    }

    double ll1 = 0.0;
    double lp0 = log(1.0 - pi);
    double lp1_base = log(pi);
    for (int i = 0; i < m; i++) {
        double yi = buf[i];
        double y2 = yi * yi;
        double log_r = log(yi / sig2) - y2 / (2.0 * sig2);
        double lr = sample_mark_llr_fade(yi, a_est, sig, sig2);
        double t0 = lp0;
        double t1 = lp1_base + lr;
        double mx = t0 > t1 ? t0 : t1;
        ll1 += log_r + mx + log(exp(t0 - mx) + exp(t1 - mx));
    }

    double n_ind = (5.0 * (double)n) / fmax(tau_ms, 5.0);
    double dll_eff = (n_ind / (double)m) * (ll1 - ll0);
    double bic = log(fmax(n_ind, 2.0));

    if (dll_eff <= bic || a_est < 1.9 * sig) {
        *sig_io = sig0;
        *amp_io = 2.6 * sig0;
        *has_sig_out = 0;
        return;
    }
    if (sig < 1e-7 * fmax(1.0, a_est)) sig = 1e-7 * fmax(1.0, a_est);
    if (a_fast < 1.8 * sig) a_fast = 1.8 * sig;
    *sig_io = sig;
    *amp_io = a_fast;
    *has_sig_out = 1;
}

static double psd_peak_hz(const double *psd, double fmax_hz, double *peak_snr_out) {
    double df = (double)RATE / (double)COH_FFT_N;
    int kmax = (int)(fmax_hz / df);
    if (kmax > COH_FFT_N / 2 - 2) kmax = COH_FFT_N / 2 - 2;
    double vals[COH_FFT_N];
    int nv = 0;
    double best_p = -1.0;
    int best_k = 0;
    for (int k = -kmax; k <= kmax; k++) {
        int idx = (k + COH_FFT_N) & (COH_FFT_N - 1);
        double p = psd[idx];
        vals[nv++] = p;
        if (p > best_p) { best_p = p; best_k = k; }
    }
    qsort(vals, (size_t)nv, sizeof(double), cmp_double);
    double med_p = vals[nv / 2];
    if (peak_snr_out) *peak_snr_out = (med_p > 1e-30) ? (best_p / med_p) : 0.0;

    int im1 = (best_k - 1 + COH_FFT_N) & (COH_FFT_N - 1);
    int i0  = (best_k     + COH_FFT_N) & (COH_FFT_N - 1);
    int ip1 = (best_k + 1 + COH_FFT_N) & (COH_FFT_N - 1);
    double ym1 = log(fmax(psd[im1], 1e-30));
    double y0  = log(fmax(psd[i0],  1e-30));
    double yp1 = log(fmax(psd[ip1], 1e-30));
    double denom = (ym1 - 2.0 * y0 + yp1);
    double delta = (fabs(denom) > 1e-12) ? clipd(0.5 * (ym1 - yp1) / denom, -0.5, 0.5) : 0.0;
    return ((double)best_k + delta) * df;
}

static void gap_model_reset(gap_model_t *g);
static void fist_sync_gaps(fist_state_t *f, const gap_model_t *g);

/* Incremental 1-FFT running PSD update (47x fewer FFTs than recomputing 20 s Welch every 0.5 s) */
static void update_psd_and_track_freq(Itila3Chan *c, int64_t e_blk) {
    if (e_blk < COH_FFT_N) {
        if (e_blk >= 100 && c->psd_n == 0) {
            double re[COH_FFT_N], im[COH_FFT_N];
            memset(re, 0, sizeof(re)); memset(im, 0, sizeof(im));
            int n = (int)e_blk;
            for (int i = 0; i < n; i++) {
                double w = 0.5 * (1.0 - cos(2.0 * M_PI * (double)i / (double)(n - 1)));
                int idx = (int)(i & HRING_MASK);
                re[i] = c->zr_ring[idx] * w;
                im[i] = c->zi_ring[idx] * w;
            }
            fft256(re, im);
            for (int k = 0; k < COH_FFT_N; k++) {
                double p = re[k] * re[k] + im[k] * im[k];
                c->psd_long[k] = p;
                c->psd_short[k] = p;
            }
            c->psd_n = 1;
            double pk_snr = 0.0;
            double f_pk = psd_peak_hz(c->psd_long, 75.0, &pk_snr);
            c->psd_pk_snr = pk_snr;
            if (pk_snr > 11.0) { c->f_track = f_pk; c->f_locked = 1; }
        }
        return;
    }
    if (e_blk < c->next_fft_t) return;
    double re[COH_FFT_N], im[COH_FFT_N];
    int64_t s = e_blk - COH_FFT_N;
    for (int i = 0; i < COH_FFT_N; i++) {
        int idx = (int)((s + i) & HRING_MASK);
        re[i] = c->zr_ring[idx] * g_hann256[i];
        im[i] = c->zi_ring[idx] * g_hann256[i];
    }
    fft256(re, im);
    c->psd_n++;
    if (c->psd_n <= 2) {
        for (int k = 0; k < COH_FFT_N; k++) {
            double p = re[k] * re[k] + im[k] * im[k];
            c->psd_long[k] = (c->psd_n == 1) ? p : 0.5 * (c->psd_long[k] + p);
            c->psd_short[k] = c->psd_long[k];
        }
    } else {
        double al = 1.0 / (double)c->psd_n;
        if (al < 0.065) al = 0.065; /* ~10 s effective averaging */
        double as = 1.0 / (double)c->psd_n;
        if (as < 0.28) as = 0.28;   /* ~2.3 s recent averaging */
        for (int k = 0; k < COH_FFT_N; k++) {
            double p = re[k] * re[k] + im[k] * im[k];
            c->psd_long[k]  += al * (p - c->psd_long[k]);
            c->psd_short[k] += as * (p - c->psd_short[k]);
        }
    }
    c->next_fft_t = e_blk + (COH_FFT_N / 2);

    double pk_snr = 0.0;
    double f_pk = psd_peak_hz(c->psd_long, 75.0, &pk_snr);
    int nb_full = c->psd_n < 16 ? c->psd_n : 16;
    double thr_full = 1.0 + 10.0 / sqrt(fmax(1.0, (double)nb_full));
    if (c->psd_n >= 4) {
        double rec_snr = 0.0;
        double f_rec = psd_peak_hz(c->psd_short, 75.0, &rec_snr);
        double thr_rec = 1.0 + 11.0 / sqrt(4.0);
        double df_hz = (double)RATE / (double)COH_FFT_N;
        int k_pk = ((int)llround(f_pk / df_hz) + COH_FFT_N) & (COH_FFT_N - 1);
        int k_rec = ((int)llround(f_rec / df_hz) + COH_FFT_N) & (COH_FFT_N - 1);
        int old_quiet_now = (c->psd_short[k_pk] < 0.25 * c->psd_short[k_rec]);
        if (rec_snr > thr_rec && (pk_snr < thr_full ||
            (fabs(f_rec - f_pk) > 3.5 && (rec_snr > 0.8 * pk_snr || old_quiet_now)))) {
            f_pk = f_rec; pk_snr = rec_snr; thr_full = thr_rec;
        }
    }
    c->psd_pk_snr = pk_snr;
    if (pk_snr > thr_full) {
        if (!c->f_locked || (fabs(f_pk - c->f_track) > 6.0 && pk_snr > 1.5 * thr_full)) {
            if (c->f_locked && fabs(f_pk - c->f_track) > 6.0) {
                /* Frequency jumped to a new carrier / QSO over: reset to flat speed & gap priors */
                c->last_wake_t = e_blk;
                for (int k = 0; k < K_SPEEDS; k++) c->k_logp[k] = 0.0;
                gap_model_reset(&c->gapm);
                fist_sync_gaps(&c->fist, &c->gapm);
            }
            c->f_track = f_pk; c->f_locked = 1;
        } else {
            c->f_track += 0.30 * (f_pk - c->f_track);
        }
    }
}

typedef struct {
    float a_ref;
    float half_a2;
    float rho;
    float log_1mr;
    float log_r;
    int   has_sig;
    float gamma[RB_MAX + 8];
    float fade_wt[RB_MAX + 8];
    float fade_occam[RB_MAX + 8];
    float inv_2d[RB_MAX + 8];
} coh_params_t;

static inline void fill_coh_params(coh_params_t *p, double a_ref, double rho, int has_sig, int dmax) {
    p->a_ref = (float)a_ref;
    p->half_a2 = (float)(0.5 * a_ref * a_ref);
    p->rho = (float)rho;
    p->log_1mr = (float)log(1.0 - rho);
    p->log_r = (float)log(fmax(rho, 1e-9));
    p->has_sig = has_sig;
    if (dmax >= RB_MAX) dmax = RB_MAX - 1;
    for (int d = 1; d <= dmax; d++) {
        double g = (double)d * 0.5 * a_ref * a_ref;
        p->gamma[d] = (float)g;
        p->fade_wt[d] = (float)(g / (1.0 + g));
        p->fade_occam[d] = (float)log(1.0 + g);
        p->inv_2d[d] = (float)(0.5 / (double)d);
    }
}

static inline float coh_piece_llr_ring(
    int64_t s, int64_t t,
    double *const Cr[M_FREQ], double *const Ci[M_FREQ],
    const coh_params_t *cp)
{
    int d = (int)(t - s);
    float gamma_d = cp->gamma[d];
    float fade_wt = cp->fade_wt[d];
    float fade_occam = cp->fade_occam[d];
    float inv_2d = cp->inv_2d[d];
    float a_ref = cp->a_ref;
    int use_fade = (cp->has_sig && cp->rho > 1e-6f);
    int is = (int)(s & HRING_MASK);
    int it = (int)(t & HRING_MASK);

    float terms[M_FREQ];
    for (int m = 0; m < M_FREQ; m++) {
        float zr = (float)(Cr[m][it] - Cr[m][is]);
        float zi = (float)(Ci[m][it] - Ci[m][is]);
        float z2 = zr * zr + zi * zi;
        float zmag = sqrtf(z2);

        float ll_ric = fast_log_i0f(a_ref * zmag) - gamma_d;
        if (!use_fade) {
            terms[m] = ll_ric;
        } else {
            float ll_fade = fade_wt * (z2 * inv_2d) - fade_occam;
            terms[m] = fast_logaddexpf(cp->log_1mr + ll_ric, cp->log_r + ll_fade);
        }
    }
    return fast_logaddexpf(fast_logaddexpf(terms[0], terms[1]), terms[2]) - 1.09861229f;
}

/* L1-resident block-local coherent piece LLR (zero ring wrap; single-offset for d <= 10 where
 * sinc(2 Hz * 50 ms) = 0.984, cutting fast-dit LLR cost 3x with < 0.14 dB difference). */
static inline float coh_piece_llr_blk(
    int is, int it,
    const float cr_blk[M_FREQ][STEP + RB_MAX + 4],
    const float ci_blk[M_FREQ][STEP + RB_MAX + 4],
    const coh_params_t *cp)
{
    int d = it - is;
    float gamma_d = cp->gamma[d];
    float fade_wt = cp->fade_wt[d];
    float fade_occam = cp->fade_occam[d];
    float inv_2d = cp->inv_2d[d];
    float a_ref = cp->a_ref;
    int use_fade = (cp->has_sig && cp->rho > 1e-6f);

    if (d <= 10) {
        float zr = cr_blk[1][it] - cr_blk[1][is];
        float zi = ci_blk[1][it] - ci_blk[1][is];
        float z2 = zr * zr + zi * zi;
        float ll_ric = fast_log_i0f(a_ref * sqrtf(z2)) - gamma_d;
        if (!use_fade) return ll_ric;
        float ll_fade = fade_wt * (z2 * inv_2d) - fade_occam;
        return fast_logaddexpf(cp->log_1mr + ll_ric, cp->log_r + ll_fade);
    }

    float terms[M_FREQ];
    for (int m = 0; m < M_FREQ; m++) {
        float zr = cr_blk[m][it] - cr_blk[m][is];
        float zi = ci_blk[m][it] - ci_blk[m][is];
        float z2 = zr * zr + zi * zi;
        float ll_ric = fast_log_i0f(a_ref * sqrtf(z2)) - gamma_d;
        if (!use_fade) {
            terms[m] = ll_ric;
        } else {
            float ll_fade = fade_wt * (z2 * inv_2d) - fade_occam;
            terms[m] = fast_logaddexpf(cp->log_1mr + ll_ric, cp->log_r + ll_fade);
        }
    }
    return fast_logaddexpf(fast_logaddexpf(terms[0], terms[1]), terms[2]) - 1.09861229f;
}

static inline double coh_seg_llr_blk_mp(
    int is, int it, float l1,
    const float cr_blk[M_FREQ][STEP + RB_MAX + 4],
    const float ci_blk[M_FREQ][STEP + RB_MAX + 4],
    const coh_params_t *cp)
{
    int d = it - is;
    int mid = is + (d >> 1);
    float l2 = coh_piece_llr_blk(is, mid, cr_blk, ci_blk, cp)
             + coh_piece_llr_blk(mid, it, cr_blk, ci_blk, cp);
    if (d < 28) {
        return (double)fast_logaddexpf(-0.12783337f + l1, -2.1202635f + l2);
    }
    int m1 = is + d / 3;
    int m2 = is + (2 * d) / 3;
    float l3 = coh_piece_llr_blk(is, m1, cr_blk, ci_blk, cp)
             + coh_piece_llr_blk(m1, m2, cr_blk, ci_blk, cp)
             + coh_piece_llr_blk(m2, it, cr_blk, ci_blk, cp);
    return (double)fast_logaddexpf(
        fast_logaddexpf(-0.19845094f + l1, -2.1202635f + l2),
        -2.8134107f + l3);
}

static inline double coh_seg_llr_blk(
    int is, int it,
    const float cr_blk[M_FREQ][STEP + RB_MAX + 4],
    const float ci_blk[M_FREQ][STEP + RB_MAX + 4],
    const float p_blk[STEP + RB_MAX + 4],
    const coh_params_t *cp)
{
    float l1 = coh_piece_llr_blk(is, it, cr_blk, ci_blk, cp);
    int d = it - is;
    if (!cp->has_sig || d < 16) return (double)l1;
    if (l1 > 0.72f * cp->gamma[d]) return (double)l1;
    if (p_blk[it] - p_blk[is] < 2.25f * (float)d) return (double)l1;
    return coh_seg_llr_blk_mp(is, it, l1, cr_blk, ci_blk, cp);
}

#ifdef __AVX2__
static inline __m256 coh_piece_vec_avx2(
    __m256 cr0_s, __m256 ci0_s, __m256 cr1_s, __m256 ci1_s, __m256 cr2_s, __m256 ci2_s,
    __m256 cr0_t, __m256 ci0_t, __m256 cr1_t, __m256 ci1_t, __m256 cr2_t, __m256 ci2_t,
    __m256 v_gam, __m256 v_fwt, __m256 v_focc, __m256 v_i2d,
    __m256 v_aref, __m256 v_log1mr, __m256 v_logr, int use_fade, int single_m)
{
    const __m256 v_ln3 = _mm256_set1_ps(1.09861229f);
    __m256 zr1 = _mm256_sub_ps(cr1_t, cr1_s), zi1 = _mm256_sub_ps(ci1_t, ci1_s);
    __m256 z21 = _mm256_fmadd_ps(zr1, zr1, _mm256_mul_ps(zi1, zi1));
    __m256 t1  = _mm256_sub_ps(fast_log_i0f_avx2(_mm256_mul_ps(v_aref, _mm256_sqrt_ps(z21))), v_gam);
    if (use_fade) {
        __m256 lf = _mm256_fmsub_ps(v_fwt, _mm256_mul_ps(z21, v_i2d), v_focc);
        t1 = fast_logaddexpf_avx2(_mm256_add_ps(v_log1mr, t1), _mm256_add_ps(v_logr, lf));
    }
    if (single_m) return t1;

    __m256 zr0 = _mm256_sub_ps(cr0_t, cr0_s), zi0 = _mm256_sub_ps(ci0_t, ci0_s);
    __m256 z20 = _mm256_fmadd_ps(zr0, zr0, _mm256_mul_ps(zi0, zi0));
    __m256 t0  = _mm256_sub_ps(fast_log_i0f_avx2(_mm256_mul_ps(v_aref, _mm256_sqrt_ps(z20))), v_gam);
    if (use_fade) {
        __m256 lf = _mm256_fmsub_ps(v_fwt, _mm256_mul_ps(z20, v_i2d), v_focc);
        t0 = fast_logaddexpf_avx2(_mm256_add_ps(v_log1mr, t0), _mm256_add_ps(v_logr, lf));
    }

    __m256 zr2 = _mm256_sub_ps(cr2_t, cr2_s), zi2 = _mm256_sub_ps(ci2_t, ci2_s);
    __m256 z22 = _mm256_fmadd_ps(zr2, zr2, _mm256_mul_ps(zi2, zi2));
    __m256 t2  = _mm256_sub_ps(fast_log_i0f_avx2(_mm256_mul_ps(v_aref, _mm256_sqrt_ps(z22))), v_gam);
    if (use_fade) {
        __m256 lf = _mm256_fmsub_ps(v_fwt, _mm256_mul_ps(z22, v_i2d), v_focc);
        t2 = fast_logaddexpf_avx2(_mm256_add_ps(v_log1mr, t2), _mm256_add_ps(v_logr, lf));
    }
    return _mm256_sub_ps(fast_logaddexpf_avx2(fast_logaddexpf_avx2(t0, t1), t2), v_ln3);
}

/* Load 8 floats at stride 2: [p[0], p[2], p[4], ..., p[14]] */
static inline __m256 load_stride2_fwd(const float *p) {
    __m256 lo = _mm256_loadu_ps(p);
    __m256 hi = _mm256_loadu_ps(p + 8);
    __m256 sh = _mm256_shuffle_ps(lo, hi, 0x88); /* [p0,p2,p8,p10 | p4,p6,p12,p14] */
    return _mm256_permutevar8x32_ps(sh, _mm256_setr_epi32(0, 1, 4, 5, 2, 3, 6, 7));
}

/* Load 8 floats at stride -2 ending at p[14]: [p[14], p[12], ..., p[0]] */
static inline __m256 load_stride2_rev(const float *p) {
    __m256 lo = _mm256_loadu_ps(p);
    __m256 hi = _mm256_loadu_ps(p + 8);
    __m256 sh = _mm256_shuffle_ps(lo, hi, 0x88); /* [p0,p2,p8,p10 | p4,p6,p12,p14] */
    return _mm256_permutevar8x32_ps(sh, _mm256_setr_epi32(7, 6, 3, 2, 5, 4, 1, 0));
}

static inline void fill_seg_llr_avx2(
    double *seg_llr, int dlim, int it_b,
    const uint8_t *need_d,
    const float cr_blk[M_FREQ][STEP + RB_MAX + 4],
    const float ci_blk[M_FREQ][STEP + RB_MAX + 4],
    const float p_blk[STEP + RB_MAX + 4],
    const coh_params_t *cp)
{
    const __m256i rev_idx  = _mm256_setr_epi32(7, 6, 5, 4, 3, 2, 1, 0);
    const __m256  v_aref   = _mm256_set1_ps(cp->a_ref);
    const __m256  v_log1mr = _mm256_set1_ps(cp->log_1mr);
    const __m256  v_logr   = _mm256_set1_ps(cp->log_r);
    const __m256  v_072    = _mm256_set1_ps(0.72f);
    const __m256  v_225    = _mm256_set1_ps(2.25f);
    const __m256  v_15p5   = _mm256_set1_ps(15.5f);
    const __m256  v_iota   = _mm256_setr_ps(0.0f, 1.0f, 2.0f, 3.0f, 4.0f, 5.0f, 6.0f, 7.0f);
    const __m256  v_iota2  = _mm256_setr_ps(0.0f, 2.0f, 4.0f, 6.0f, 8.0f, 10.0f, 12.0f, 14.0f);
    const __m256  cr_it0   = _mm256_set1_ps(cr_blk[0][it_b]);
    const __m256  ci_it0   = _mm256_set1_ps(ci_blk[0][it_b]);
    const __m256  cr_it1   = _mm256_set1_ps(cr_blk[1][it_b]);
    const __m256  ci_it1   = _mm256_set1_ps(ci_blk[1][it_b]);
    const __m256  cr_it2   = _mm256_set1_ps(cr_blk[2][it_b]);
    const __m256  ci_it2   = _mm256_set1_ps(ci_blk[2][it_b]);
    const __m256  p_it     = _mm256_set1_ps(p_blk[it_b]);
    const int use_fade     = (cp->has_sig && cp->rho > 1e-6f);

    /* Part 1: exact d = 1..24 in up to 3 AVX2 chunks */
    int d_exact = dlim < 24 ? dlim : 24;
    int d0 = 1;
    for (; d0 + 7 <= d_exact; d0 += 8) {
        uint64_t m8;
        memcpy(&m8, &need_d[d0], 8);
        if (!m8 && !(d0 == 17 && dlim > 24 && need_d[25])) continue;

        int base = it_b - d0 - 7;
        __m256 v_gam  = _mm256_loadu_ps(&cp->gamma[d0]);
        __m256 v_fwt  = _mm256_loadu_ps(&cp->fade_wt[d0]);
        __m256 v_focc = _mm256_loadu_ps(&cp->fade_occam[d0]);
        __m256 v_i2d  = _mm256_loadu_ps(&cp->inv_2d[d0]);
        int single_m  = (d0 + 7 <= 10);
        __m256 cr1 = _mm256_permutevar8x32_ps(_mm256_loadu_ps(&cr_blk[1][base]), rev_idx);
        __m256 ci1 = _mm256_permutevar8x32_ps(_mm256_loadu_ps(&ci_blk[1][base]), rev_idx);
        __m256 cr0 = single_m ? cr1 : _mm256_permutevar8x32_ps(_mm256_loadu_ps(&cr_blk[0][base]), rev_idx);
        __m256 ci0 = single_m ? ci1 : _mm256_permutevar8x32_ps(_mm256_loadu_ps(&ci_blk[0][base]), rev_idx);
        __m256 cr2 = single_m ? cr1 : _mm256_permutevar8x32_ps(_mm256_loadu_ps(&cr_blk[2][base]), rev_idx);
        __m256 ci2 = single_m ? ci1 : _mm256_permutevar8x32_ps(_mm256_loadu_ps(&ci_blk[2][base]), rev_idx);

        __m256 l1_v = coh_piece_vec_avx2(cr0, ci0, cr1, ci1, cr2, ci2,
                                         cr_it0, ci_it0, cr_it1, ci_it1, cr_it2, ci_it2,
                                         v_gam, v_fwt, v_focc, v_i2d,
                                         v_aref, v_log1mr, v_logr, use_fade, single_m);

        __m256 res_v = l1_v;
        if (cp->has_sig && d0 + 7 >= 16) {
            __m256 vp = _mm256_permutevar8x32_ps(_mm256_loadu_ps(&p_blk[base]), rev_idx);
            __m256 dp = _mm256_sub_ps(p_it, vp);
            __m256 dv = _mm256_add_ps(_mm256_set1_ps((float)d0), v_iota);
            __m256 m_mp = _mm256_and_ps(_mm256_cmp_ps(dv, v_15p5, _CMP_GT_OQ),
                          _mm256_and_ps(_mm256_cmp_ps(l1_v, _mm256_mul_ps(v_072, v_gam), _CMP_LE_OQ),
                                        _mm256_cmp_ps(dp, _mm256_mul_ps(v_225, dv), _CMP_GE_OQ)));
            if (_mm256_movemask_ps(m_mp)) {
                /* 2-piece multipath in AVX2 (d <= 24 so d < 28 -> l2 only, d1 <= 12) */
                __m256i idx_d  = _mm256_add_epi32(_mm256_set1_epi32(d0), _mm256_setr_epi32(0,1,2,3,4,5,6,7));
                __m256i idx_d1 = _mm256_srli_epi32(idx_d, 1);
                __m256i idx_d2 = _mm256_sub_epi32(idx_d, idx_d1);
                __m256i idx_m  = _mm256_sub_epi32(_mm256_set1_epi32(it_b), idx_d2);
                __m256 cm1 = _mm256_i32gather_ps(cr_blk[1], idx_m, 4);
                __m256 sm1 = _mm256_i32gather_ps(ci_blk[1], idx_m, 4);
                __m256 cm0 = _mm256_i32gather_ps(cr_blk[0], idx_m, 4);
                __m256 sm0 = _mm256_i32gather_ps(ci_blk[0], idx_m, 4);
                __m256 cm2 = _mm256_i32gather_ps(cr_blk[2], idx_m, 4);
                __m256 sm2 = _mm256_i32gather_ps(ci_blk[2], idx_m, 4);
                int sm_a = (d0 + 7 <= 20);
                __m256 g1 = _mm256_i32gather_ps(cp->gamma, idx_d1, 4);
                __m256 w1 = _mm256_i32gather_ps(cp->fade_wt, idx_d1, 4);
                __m256 o1 = _mm256_i32gather_ps(cp->fade_occam, idx_d1, 4);
                __m256 i1 = _mm256_i32gather_ps(cp->inv_2d, idx_d1, 4);
                __m256 g2 = _mm256_i32gather_ps(cp->gamma, idx_d2, 4);
                __m256 w2 = _mm256_i32gather_ps(cp->fade_wt, idx_d2, 4);
                __m256 o2 = _mm256_i32gather_ps(cp->fade_occam, idx_d2, 4);
                __m256 i2 = _mm256_i32gather_ps(cp->inv_2d, idx_d2, 4);
                __m256 p1 = coh_piece_vec_avx2(cr0, ci0, cr1, ci1, cr2, ci2,
                                               cm0, sm0, cm1, sm1, cm2, sm2,
                                               g1, w1, o1, i1, v_aref, v_log1mr, v_logr, use_fade, sm_a);
                __m256 p2 = coh_piece_vec_avx2(cm0, sm0, cm1, sm1, cm2, sm2,
                                               cr_it0, ci_it0, cr_it1, ci_it1, cr_it2, ci_it2,
                                               g2, w2, o2, i2, v_aref, v_log1mr, v_logr, use_fade, sm_a);
                __m256 l2_v = _mm256_add_ps(p1, p2);
                __m256 bl_v = fast_logaddexpf_avx2(
                    _mm256_add_ps(_mm256_set1_ps(-0.12783337f), l1_v),
                    _mm256_add_ps(_mm256_set1_ps(-2.1202635f), l2_v));
                res_v = _mm256_blendv_ps(l1_v, bl_v, m_mp);
            }
        }
        float tmp[8] __attribute__((aligned(32)));
        _mm256_store_ps(tmp, res_v);
        for (int j = 0; j < 8; j++) seg_llr[d0 + j] = (double)tmp[j];
    }
    for (int d = d0; d <= d_exact; d++) {
        if (need_d[d] || (d == 24 && dlim > 24 && need_d[25])) {
            seg_llr[d] = coh_seg_llr_blk(it_b - d, it_b, cr_blk, ci_blk, p_blk, cp);
        }
    }

    /* Part 2: step-2 even d = 26, 28, ..., dlim in 8-wide AVX2 (16 durations per chunk) */
    int d = 26;
    for (; d + 14 <= dlim; d += 16) {
        /* Skip entire 16-tick span if no active speed needs any duration in [d-1 .. d+15] */
        uint64_t m_a, m_b;
        memcpy(&m_a, &need_d[d - 1], 8);
        memcpy(&m_b, &need_d[d + 7], 8);
        if (!m_a && !m_b && !(d + 15 <= dlim && need_d[d + 15])) continue;

        int base_s = it_b - (d + 14); /* p[14]=it_b-d .. p[0]=it_b-(d+14) */
        __m256 v_gam  = load_stride2_fwd(&cp->gamma[d]);
        __m256 v_fwt  = load_stride2_fwd(&cp->fade_wt[d]);
        __m256 v_focc = load_stride2_fwd(&cp->fade_occam[d]);
        __m256 v_i2d  = load_stride2_fwd(&cp->inv_2d[d]);
        __m256 cr0 = load_stride2_rev(&cr_blk[0][base_s]);
        __m256 ci0 = load_stride2_rev(&ci_blk[0][base_s]);
        __m256 cr1 = load_stride2_rev(&cr_blk[1][base_s]);
        __m256 ci1 = load_stride2_rev(&ci_blk[1][base_s]);
        __m256 cr2 = load_stride2_rev(&cr_blk[2][base_s]);
        __m256 ci2 = load_stride2_rev(&ci_blk[2][base_s]);

        __m256 l1_v = coh_piece_vec_avx2(cr0, ci0, cr1, ci1, cr2, ci2,
                                         cr_it0, ci_it0, cr_it1, ci_it1, cr_it2, ci_it2,
                                         v_gam, v_fwt, v_focc, v_i2d,
                                         v_aref, v_log1mr, v_logr, use_fade, 0);
        __m256 res_v = l1_v;
        if (cp->has_sig) {
            __m256 vp = load_stride2_rev(&p_blk[base_s]);
            __m256 dp = _mm256_sub_ps(p_it, vp);
            __m256 dv = _mm256_add_ps(_mm256_set1_ps((float)d), v_iota2);
            __m256 m_mp = _mm256_and_ps(_mm256_cmp_ps(l1_v, _mm256_mul_ps(v_072, v_gam), _CMP_LE_OQ),
                                        _mm256_cmp_ps(dp, _mm256_mul_ps(v_225, dv), _CMP_GE_OQ));
            if (_mm256_movemask_ps(m_mp)) {
                /* Even d -> mid = it_b - (d/2) is 100% CONTIGUOUS, d1 = d2 = d/2! */
                int dh = d >> 1;
                int base_m = it_b - (dh + 7);
                __m256 gh = _mm256_loadu_ps(&cp->gamma[dh]);
                __m256 wh = _mm256_loadu_ps(&cp->fade_wt[dh]);
                __m256 oh = _mm256_loadu_ps(&cp->fade_occam[dh]);
                __m256 ih = _mm256_loadu_ps(&cp->inv_2d[dh]);
                __m256 cm0 = _mm256_permutevar8x32_ps(_mm256_loadu_ps(&cr_blk[0][base_m]), rev_idx);
                __m256 sm0 = _mm256_permutevar8x32_ps(_mm256_loadu_ps(&ci_blk[0][base_m]), rev_idx);
                __m256 cm1 = _mm256_permutevar8x32_ps(_mm256_loadu_ps(&cr_blk[1][base_m]), rev_idx);
                __m256 sm1 = _mm256_permutevar8x32_ps(_mm256_loadu_ps(&ci_blk[1][base_m]), rev_idx);
                __m256 cm2 = _mm256_permutevar8x32_ps(_mm256_loadu_ps(&cr_blk[2][base_m]), rev_idx);
                __m256 sm2 = _mm256_permutevar8x32_ps(_mm256_loadu_ps(&ci_blk[2][base_m]), rev_idx);
                __m256 p1 = coh_piece_vec_avx2(cr0, ci0, cr1, ci1, cr2, ci2,
                                               cm0, sm0, cm1, sm1, cm2, sm2,
                                               gh, wh, oh, ih, v_aref, v_log1mr, v_logr, use_fade, 0);
                __m256 p2 = coh_piece_vec_avx2(cm0, sm0, cm1, sm1, cm2, sm2,
                                               cr_it0, ci_it0, cr_it1, ci_it1, cr_it2, ci_it2,
                                               gh, wh, oh, ih, v_aref, v_log1mr, v_logr, use_fade, 0);
                __m256 l2_v = _mm256_add_ps(p1, p2);

                /* 3-piece multipath in AVX2 (d >= 28; lane 0 of d=26 uses 2-piece blend) */
                int d1_a[8], d2_a[8], d3_a[8], m1_i[8], m2_i[8];
                for (int j = 0; j < 8; j++) {
                    int dj = d + 2 * j;
                    int a1 = dj / 3;
                    int a2 = (2 * dj) / 3;
                    d1_a[j] = a1;
                    d2_a[j] = a2 - a1;
                    d3_a[j] = dj - a2;
                    m1_i[j] = it_b - dj + a1;
                    m2_i[j] = it_b - dj + a2;
                }
                __m256i vm1 = _mm256_loadu_si256((const __m256i *)m1_i);
                __m256i vm2 = _mm256_loadu_si256((const __m256i *)m2_i);
                __m256i vd1 = _mm256_loadu_si256((const __m256i *)d1_a);
                __m256i vd2 = _mm256_loadu_si256((const __m256i *)d2_a);
                __m256i vd3 = _mm256_loadu_si256((const __m256i *)d3_a);
                int sm3 = (d + 14 <= 30);
                __m256 c1_1 = _mm256_i32gather_ps(cr_blk[1], vm1, 4), s1_1 = _mm256_i32gather_ps(ci_blk[1], vm1, 4);
                __m256 c2_1 = _mm256_i32gather_ps(cr_blk[1], vm2, 4), s2_1 = _mm256_i32gather_ps(ci_blk[1], vm2, 4);
                __m256 c1_0 = sm3 ? c1_1 : _mm256_i32gather_ps(cr_blk[0], vm1, 4);
                __m256 s1_0 = sm3 ? s1_1 : _mm256_i32gather_ps(ci_blk[0], vm1, 4);
                __m256 c2_0 = sm3 ? c2_1 : _mm256_i32gather_ps(cr_blk[0], vm2, 4);
                __m256 s2_0 = sm3 ? s2_1 : _mm256_i32gather_ps(ci_blk[0], vm2, 4);
                __m256 c1_2 = sm3 ? c1_1 : _mm256_i32gather_ps(cr_blk[2], vm1, 4);
                __m256 s1_2 = sm3 ? s1_1 : _mm256_i32gather_ps(ci_blk[2], vm1, 4);
                __m256 c2_2 = sm3 ? c2_1 : _mm256_i32gather_ps(cr_blk[2], vm2, 4);
                __m256 s2_2 = sm3 ? s2_1 : _mm256_i32gather_ps(ci_blk[2], vm2, 4);

                __m256 q1 = coh_piece_vec_avx2(cr0, ci0, cr1, ci1, cr2, ci2,
                                               c1_0, s1_0, c1_1, s1_1, c1_2, s1_2,
                                               _mm256_i32gather_ps(cp->gamma, vd1, 4),
                                               _mm256_i32gather_ps(cp->fade_wt, vd1, 4),
                                               _mm256_i32gather_ps(cp->fade_occam, vd1, 4),
                                               _mm256_i32gather_ps(cp->inv_2d, vd1, 4),
                                               v_aref, v_log1mr, v_logr, use_fade, sm3);
                __m256 q2 = coh_piece_vec_avx2(c1_0, s1_0, c1_1, s1_1, c1_2, s1_2,
                                               c2_0, s2_0, c2_1, s2_1, c2_2, s2_2,
                                               _mm256_i32gather_ps(cp->gamma, vd2, 4),
                                               _mm256_i32gather_ps(cp->fade_wt, vd2, 4),
                                               _mm256_i32gather_ps(cp->fade_occam, vd2, 4),
                                               _mm256_i32gather_ps(cp->inv_2d, vd2, 4),
                                               v_aref, v_log1mr, v_logr, use_fade, sm3);
                __m256 q3 = coh_piece_vec_avx2(c2_0, s2_0, c2_1, s2_1, c2_2, s2_2,
                                               cr_it0, ci_it0, cr_it1, ci_it1, cr_it2, ci_it2,
                                               _mm256_i32gather_ps(cp->gamma, vd3, 4),
                                               _mm256_i32gather_ps(cp->fade_wt, vd3, 4),
                                               _mm256_i32gather_ps(cp->fade_occam, vd3, 4),
                                               _mm256_i32gather_ps(cp->inv_2d, vd3, 4),
                                               v_aref, v_log1mr, v_logr, use_fade, sm3);
                __m256 l3_v = _mm256_add_ps(_mm256_add_ps(q1, q2), q3);
                __m256 bl3 = fast_logaddexpf_avx2(
                    fast_logaddexpf_avx2(_mm256_add_ps(_mm256_set1_ps(-0.19845094f), l1_v),
                                         _mm256_add_ps(_mm256_set1_ps(-2.1202635f), l2_v)),
                    _mm256_add_ps(_mm256_set1_ps(-2.8134107f), l3_v));
                if (d == 26) {
                    __m256 bl2 = fast_logaddexpf_avx2(
                        _mm256_add_ps(_mm256_set1_ps(-0.12783337f), l1_v),
                        _mm256_add_ps(_mm256_set1_ps(-2.1202635f), l2_v));
                    bl3 = _mm256_blend_ps(bl3, bl2, 1); /* lane 0 is d=26 (< 28) */
                }
                res_v = _mm256_blendv_ps(l1_v, bl3, m_mp);
            }
        }
        float tmp[8] __attribute__((aligned(32)));
        _mm256_store_ps(tmp, res_v);
        for (int j = 0; j < 8; j++) {
            int dj = d + 2 * j;
            seg_llr[dj] = (double)tmp[j];
            if (need_d[dj - 1]) {
                seg_llr[dj - 1] = 0.5 * (seg_llr[dj - 2] + seg_llr[dj]);
            }
        }
    }
    for (; d <= dlim; d += 2) {
        int want_cur = need_d[d] || need_d[d - 1] || (d + 1 <= dlim && need_d[d + 1]);
        if (!want_cur) continue;
        seg_llr[d] = coh_seg_llr_blk(it_b - d, it_b, cr_blk, ci_blk, p_blk, cp);
        if (need_d[d - 1]) {
            seg_llr[d - 1] = 0.5 * (seg_llr[d - 2] + seg_llr[d]);
        }
    }
    if (dlim > 24 && (dlim & 1) && need_d[dlim]) {
        seg_llr[dlim] = coh_seg_llr_blk(it_b - dlim, it_b, cr_blk, ci_blk, p_blk, cp);
    }
}
#endif

/* Smooth HF multipath-aware coherent segment LLR (zero libm calls + exact skips) */
static inline double coh_seg_llr_ring(
    int64_t s, int64_t t,
    double *const Cr[M_FREQ], double *const Ci[M_FREQ], const double *P_ring,
    const coh_params_t *cp)
{
    float l1 = coh_piece_llr_ring(s, t, Cr, Ci, cp);
    int d = (int)(t - s);
    if (!cp->has_sig || d < 16) return (double)l1;

    /* Skip l2/l3 if l1 already captures >72% of coherent energy, OR segment lacks energy
     * above unit complex noise floor (~2.0*d) to represent a phase-flipped carrier. */
    float full_e = cp->gamma[d];
    if (l1 > 0.72f * full_e) return (double)l1;
    double pincoh = P_ring[t & HRING_MASK] - P_ring[s & HRING_MASK];
    if (pincoh < 2.25 * (double)d) return (double)l1;

    int64_t mid = s + (d >> 1);
    float l2 = coh_piece_llr_ring(s, mid, Cr, Ci, cp)
             + coh_piece_llr_ring(mid, t, Cr, Ci, cp);

    if (d < 28) {
        return (double)fast_logaddexpf(-0.12783337f + l1, -2.1202635f + l2);
    }

    int64_t m1 = s + d / 3;
    int64_t m2 = s + (2 * d) / 3;
    float l3 = coh_piece_llr_ring(s,  m1, Cr, Ci, cp)
             + coh_piece_llr_ring(m1, m2, Cr, Ci, cp)
             + coh_piece_llr_ring(m2, t,  Cr, Ci, cp);

    return (double)fast_logaddexpf(
        fast_logaddexpf(-0.19845094f + l1, -2.1202635f + l2),
        -2.8134107f + l3);
}

static inline double logaddexp_d(double a, double b) {
    double mx = a > b ? a : b;
    double mn = a > b ? b : a;
    if (mx - mn > 30.0) return mx;
    return mx + log(1.0 + exp(mn - mx));
}

static void gap_model_reset(gap_model_t *g) {
    memset(g, 0, sizeof(*g));
    g->ml0 = log(3.0);
    g->mw0 = log(RGW_PRIOR);
    g->ml1 = g->ml0;
    g->mw1 = g->mw0;
    g->p1 = 0.0;
    g->sd_l = GAP_SD_L0;
    g->sd_w = GAP_SD_W0;
    g->rgl_post = 3.0;
    g->rgw_post = RGW_PRIOR;
    g->bnd_u = 4.9;
    g->sd_ge = SD_GE;
    g->sd_gl = SD_GL;
}

static double gap_phi(double x, double mu, double sd, double lnorm) {
    double z = (x - mu) / sd;
    return lnorm - 0.5 * z * z;
}

static double gap_mix_ll(const double *xs, const double *ws, int n, double mu_l, double mu_w) {
    static const double log_pi_l = -0.30110509278;   /* log(0.74) */
    static const double log_pi_w = -1.51412773263;   /* log(0.22) */
    static const double log_pi_i = -3.21887582487;   /* log(0.04) */
    const double lnorm_l = -log(GAP_SD_L * sqrt(2.0 * M_PI));
    const double lnorm_w = -log(GAP_SD_W * sqrt(2.0 * M_PI));
    const double log_p_idle = -log(log(GAP_MAX_U / GAP_MIN_U));
    double ll = 0.0;
    for (int i = 0; i < n; i++) {
        double aL = log_pi_l + gap_phi(xs[i], mu_l, GAP_SD_L, lnorm_l);
        double aW = log_pi_w + gap_phi(xs[i], mu_w, GAP_SD_W, lnorm_w);
        double aI = log_pi_i + log_p_idle;
        ll += ws[i] * logaddexp_d(logaddexp_d(aL, aW), aI);
    }
    return ll;
}

static void gap_run_em(const double *xs, const double *ws, int n,
                       double init_l, double init_w,
                       double kappa_l, double prior_l,
                       double kappa_w, double prior_w, double kappa_ratio,
                       double *mu_l_out, double *mu_w_out,
                       double *nL_out, double *nW_out, double *ll_out) {
    static const double log_pi_l = -0.30110509278;
    static const double log_pi_w = -1.51412773263;
    static const double log_pi_i = -3.21887582487;
    const double lnorm_l = -log(GAP_SD_L * sqrt(2.0 * M_PI));
    const double lnorm_w = -log(GAP_SD_W * sqrt(2.0 * M_PI));
    const double log_p_idle = -log(log(GAP_MAX_U / GAP_MIN_U));
    const double log_sep_min = log(RGW_RGL_MIN);
    const double log_ratio_prior = log(7.0 / 3.0);
    const double log_l_lo = log(2.0), log_l_hi = log(36.0), log_w_hi = log(80.0);

    double mu_l = init_l, mu_w = init_w;
    double nL = 0.0, nW = 0.0;
    for (int it = 0; it < 12; it++) {
        nL = 0.0; nW = 0.0;
        double sL = 0.0, sW = 0.0;
        for (int i = 0; i < n; i++) {
            double aL = log_pi_l + gap_phi(xs[i], mu_l, GAP_SD_L, lnorm_l);
            double aW = log_pi_w + gap_phi(xs[i], mu_w, GAP_SD_W, lnorm_w);
            double aI = log_pi_i + log_p_idle;
            double lse = logaddexp_d(logaddexp_d(aL, aW), aI);
            double gL = exp(aL - lse);
            double gW = exp(aW - lse);
            nL += ws[i] * gL; sL += ws[i] * gL * xs[i];
            nW += ws[i] * gW; sW += ws[i] * gW * xs[i];
        }
        if (nL + kappa_l > 0.5) {
            mu_l = clipd((sL + kappa_l * prior_l) / (nL + kappa_l), log_l_lo, log_l_hi);
        }
        double den_w = nW + kappa_w + kappa_ratio;
        if (den_w > 0.1) {
            mu_w = (sW + kappa_w * prior_w + kappa_ratio * (mu_l + log_ratio_prior)) / den_w;
        }
        if (mu_w < mu_l + log_sep_min) mu_w = mu_l + log_sep_min;
        if (mu_w > log_w_hi) mu_w = log_w_hi;
    }
    *mu_l_out = mu_l;
    *mu_w_out = mu_w;
    *nL_out = nL;
    *nW_out = nW;
    *ll_out = gap_mix_ll(xs, ws, n, mu_l, mu_w);
}

/* Posterior log-odds log(P(word or idle | gap) / P(letter | gap)) under BMA (H0 + H1). */
static double gap_model_log_odds(const gap_model_t *g, double gap_u) {
    if (gap_u < GAP_MIN_U) return -20.0;
    if (gap_u >= GAP_MAX_U) return 20.0;
    static const double log_pi_l = -0.30110509278;
    static const double log_pi_w = -1.51412773263;
    static const double log_pi_i = -3.21887582487;
    const double lnorm_l = -log(g->sd_l * sqrt(2.0 * M_PI));
    const double lnorm_w = -log(g->sd_w * sqrt(2.0 * M_PI));
    const double log_p_idle = -log(log(GAP_MAX_U / GAP_MIN_U));

    double x = log(gap_u);
    double lp0 = log(fmax(1.0 - g->p1, 1e-12));
    double lp1 = log(fmax(g->p1, 1e-12));
    double lL = logaddexp_d(lp0 + log_pi_l + gap_phi(x, g->ml0, g->sd_l, lnorm_l),
                            lp1 + log_pi_l + gap_phi(x, g->ml1, g->sd_l, lnorm_l));
    double lW0 = logaddexp_d(log_pi_w + gap_phi(x, g->mw0, g->sd_w, lnorm_w), log_pi_i + log_p_idle);
    double lW1 = logaddexp_d(log_pi_w + gap_phi(x, g->mw1, g->sd_w, lnorm_w), log_pi_i + log_p_idle);
    double lWI = logaddexp_d(lp0 + lW0, lp1 + lW1);
    return lWI - lL;
}

/* A sender's gap spread from its own gaps: 1.4826 MAD about the median, so a minority of misread gaps (a merged
 * letter's 3-dit gap counted as an element gap) cannot widen it; shrunk from the cold-start width sd0 by the gap
 * model's prior weight as gaps come in, never wider than sd0. Sorts x. */
static double learned_sd(double *x, int n, double sd0) {
    if (n < 3) return sd0;
    qsort(x, (size_t)n, sizeof(double), cmp_double);
    double med = x[n / 2];
    double dev[EG_RING_N > GAP_RING_N ? EG_RING_N : GAP_RING_N];
    for (int i = 0; i < n; i++) dev[i] = fabs(x[i] - med);
    qsort(dev, (size_t)n, sizeof(double), cmp_double);
    double sd = 1.4826 * dev[n / 2];
    double shrink = 1.0 / (1.0 + n * 0.25);
    double v = sd * sd + (sd0 * sd0 - sd * sd) * shrink;
    return clipd(sqrt(fmax(v, 0.0)), GAP_SD_MIN, sd0);
}

static void gap_model_observe_egap(gap_model_t *g, int egap_ticks, double u_k) {
    if (egap_ticks <= 0 || u_k <= 0.0) return;
    g->ex[g->e_head] = log((double)egap_ticks / u_k);
    g->e_head = (g->e_head + 1) % EG_RING_N;
    if (g->e_count < EG_RING_N) g->e_count++;
    double x[EG_RING_N];
    memcpy(x, g->ex, sizeof(double) * (size_t)g->e_count);
    g->sd_ge = learned_sd(x, g->e_count, SD_GE);
}

static void gap_model_refit(gap_model_t *g, int64_t t_now) {
    double xs[GAP_RING_N], ws[GAP_RING_N], sxs[GAP_RING_N];
    int n = 0;
    double n_eff = 0.0;
    const double inv_tau = 1.0 / (GAP_TAU_S * (double)RATE);
    for (int i = 0; i < g->count; i++) {
        double dt = (double)(t_now - g->t[i]);
        if (dt < 0.0) dt = 0.0;
        double we = g->w[i] * exp(-dt * inv_tau);
        if (we < 0.02) continue;
        xs[n] = g->x[i];
        ws[n] = we;
        sxs[n] = g->x[i];
        n_eff += we;
        n++;
    }
    const double mu_l0 = log(3.0);
    const double mu_w0 = log(RGW_PRIOR);
    const double log_ratio_prior = log(7.0 / 3.0);
    if (n_eff < 2.0 || n < 3) {
        g->ml0 = mu_l0; g->mw0 = mu_w0;
        g->ml1 = mu_l0; g->mw1 = mu_w0;
        g->p1 = 0.0;
        g->sd_l = GAP_SD_L0;
        g->sd_w = GAP_SD_W0;
        g->rgl_post = 3.0;
        g->rgw_post = RGW_PRIOR;
        g->bnd_u = 4.9;
        g->sd_gl = SD_GL;
        return;
    }

    double ml0, mw0, nL0, nW0, ll0;
    gap_run_em(xs, ws, n, mu_l0, mu_w0, 1.5, mu_l0, 1.0, mu_w0, 0.3,
               &ml0, &mw0, &nL0, &nW0, &ll0);

    qsort(sxs, (size_t)n, sizeof(double), cmp_double);
    double q25 = sxs[(n - 1) / 4];
    double idle_cut = q25 + log(5.0);
    int nt = n;
    while (nt > 0 && sxs[nt - 1] > idle_cut) nt--;
    double il = mu_l0, iw = log(7.0);
    if (nt >= 4) {
        il = sxs[(nt - 1) / 4];
        iw = fmax(sxs[9 * (nt - 1) / 10], il + log_ratio_prior);
    }

    double ml1, mw1, nL1, nW1, ll1;
    gap_run_em(xs, ws, n, il, iw, 0.0, mu_l0, 0.0, mu_w0, 0.8,
               &ml1, &mw1, &nL1, &nW1, &ll1);

    double dr = ((mw1 - ml1) - log_ratio_prior) / 0.35;
    double ratio_pen = -0.5 * dr * dr;
    double bic = log(fmax(n_eff, 2.0));
    double p1 = 0.0;
    if (nL1 >= 2.0 && nW1 >= 0.4) {
        double bf = clipd((ll1 + ratio_pen - ll0) - bic, -30.0, 30.0);
        p1 = 1.0 / (1.0 + exp(-bf));
    }

    g->ml0 = ml0; g->mw0 = mw0;
    g->ml1 = ml1; g->mw1 = mw1;
    g->p1 = p1;
    /* Posterior predictive SD shrinks smoothly from cold-start prior to within-sender */
    double shrink = 1.0 / (1.0 + n_eff * 0.25);
    g->sd_l = sqrt(GAP_SD_L * GAP_SD_L + (GAP_SD_L0 * GAP_SD_L0 - GAP_SD_L * GAP_SD_L) * shrink);
    g->sd_w = sqrt(GAP_SD_W * GAP_SD_W + (GAP_SD_W0 * GAP_SD_W0 - GAP_SD_W * GAP_SD_W) * shrink);
    g->rgl_post = exp((1.0 - p1) * ml0 + p1 * ml1);
    g->rgw_post = exp((1.0 - p1) * mw0 + p1 * mw1);

    /* Upper crossover of BMA log-odds for silence-flush timer & wake-up guard */
    double lo = (1.0 - p1) * ml0 + p1 * ml1;
    double hi = log(90.0);
    for (int it = 0; it < 20; it++) {
        double mid = 0.5 * (lo + hi);
        if (gap_model_log_odds(g, exp(mid)) > 0.0) hi = mid;
        else lo = mid;
    }
    g->bnd_u = exp(0.5 * (lo + hi));

    double xl[GAP_RING_N], cut = log(g->bnd_u);   /* the letter gaps: below the word-break boundary */
    int nl = 0;
    for (int i = 0; i < n; i++)
        if (xs[i] <= cut) xl[nl++] = xs[i];
    g->sd_gl = learned_sd(xl, nl, SD_GL);
}

static void gap_model_observe(gap_model_t *g, int64_t gap_ticks, double u_k, double w_seg, int64_t t_now) {
    if (gap_ticks <= 0 || u_k <= 0.0 || w_seg <= 0.05) return;
    double gap_u = (double)gap_ticks / u_k;
    if (gap_u < GAP_MIN_U || gap_u > GAP_MAX_U) return;
    g->x[g->head] = log(gap_u);
    g->w[g->head] = w_seg;
    g->t[g->head] = t_now;
    g->head = (g->head + 1) % GAP_RING_N;
    if (g->count < GAP_RING_N) g->count++;
    gap_model_refit(g, t_now);
}

static void fist_sync_gaps(fist_state_t *f, const gap_model_t *g) {
    /* Keep DP gap tables anchored near standard ratios so a 2x speed harmonic cannot
     * hijack slow 8-12 WPM CW by inflating rgl/rgw; unclamped BMA gaps live in gapm. */
    f->rgl = clipd(exp(g->ml0), 2.2, 4.2);
    f->rgw = clipd(fmax(exp(g->mw0), RGW_RGL_MIN * f->rgl), 4.5, 8.5);
}

static void fist_init(fist_state_t *f) {
    memset(f, 0, sizeof(*f));
    f->dw = 0.0; f->rd = 3.0; f->rgl = 3.0; f->rgw = RGW_PRIOR;
}

static void fist_decay(fist_state_t *f, int64_t t) {
    if (t <= f->last_t) return;
    double dt_s = (double)(t - f->last_t) / (double)RATE;
    double dec = exp(-dt_s / FIST_TAU_S);
    f->dw_w *= dec; f->dw_m *= dec;
    f->rd_w *= dec; f->rd_m *= dec;
    f->last_t = t;
    f->dw  = clipd(f->dw_m / (W_PRIOR + f->dw_w), -0.42, 0.42);
    f->rd  = clipd((W_PRIOR * 3.0 + f->rd_m) / (W_PRIOR + f->rd_w), 2.1, 4.5);
}

static int fist_check_over(fist_state_t *f, double char_pow_mean, int64_t gap_before, double u_k) {
    int switched = 0;
    if (char_pow_mean <= 0.0) return 0;
    if (f->last_pow > 0.0 && gap_before > (int64_t)(5.0 * u_k)) {
        double ratio = char_pow_mean / f->last_pow;
        if (ratio > 4.0 || ratio < 0.25) {
            f->dw_w *= 0.2; f->dw_m *= 0.2;
            f->rd_w *= 0.2; f->rd_m *= 0.2;
            f->dw  = clipd(f->dw_m / (W_PRIOR + f->dw_w), -0.42, 0.42);
            f->rd  = clipd((W_PRIOR * 3.0 + f->rd_m) / (W_PRIOR + f->rd_w), 2.1, 4.5);
            switched = 1;
        }
    }
    f->last_pow = (f->last_pow > 0.0) ? (0.85 * f->last_pow + 0.15 * char_pow_mean) : char_pow_mean;
    return switched;
}

static void flush_word(Itila3Chan *c) {
    if (c->cur_wlen <= 0) return;
    double bf = c->cur_mllr - (double)c->cur_wlen * CHAR_COST;
    if (bf >= MIN_WORD_BF) {
        int64_t mid = (c->cur_s0 + c->cur_s1) >> 1;
        double sig_p = c->s_ring[mid & HRING_MASK];
        double noise_p50 = fmax(2.0 * sig_p * sig_p, 1e-18);
        double sig_pow = fmax(c->cur_mpow / (double)fmax(1, c->cur_mn) - noise_p50, 1e-18);
        /* Exact 500 Hz SNR (dB) = 10*log10(P_sig / (10 * noise_p50)) */
        double snr500 = 10.0 * log10(sig_pow / (10.0 * noise_p50));
        double wpm = c->cur_wpm_sum / (double)c->cur_wlen;
        double mrate = (c->cur_mn > 0) ? (c->cur_mllr / (double)c->cur_mn) : 0.0;
        /* Smooth Bayesian posterior weight: combines word Bayes factor, per-tick mark LLR,
         * Bernoulli character-structure LLR (real CW vs all-dit harmonic beat), and word length. */
        double ll_struct = 0.0;
        for (int i = 0; i < c->cur_wlen; i++) {
            char ch = c->cur_word[i];
            if (ch == '5' || ch == 'H' || ch == 'S' || ch == 'I' || ch == 'E') ll_struct -= 1.22;
            else ll_struct += 1.61;
        }
        double p_word   = 1.0 / (1.0 + exp(-0.35 * (bf - 10.0)));
        double p_rate   = 1.0 / (1.0 + exp(-2.0 * (mrate - 2.0)));
        double p_struct = 1.0 / (1.0 + exp(-clipd(ll_struct, -12.0, 12.0)));
        double len_wt   = 1.0 - exp(-0.35 * (double)c->cur_wlen);
        double w_ev     = p_word * p_rate * p_struct * len_wt;
        double alpha    = 0.40 * w_ev;
        if (c->wpm_ema <= 0.0) {
            c->wpm_ema = wpm;
        } else {
            c->wpm_ema = (1.0 - alpha) * c->wpm_ema + alpha * wpm;
        }
        if (c->snr500_ema == 0.0) {
            c->snr500_ema = snr500;
        } else {
            c->snr500_ema = (1.0 - alpha) * c->snr500_ema + alpha * snr500;
        }

        if (c->olen + c->cur_wlen + 2 < OUT_MAX && c->nlev < MAX_WLEV) {
            memcpy(c->out + c->olen, c->cur_word, (size_t)c->cur_wlen);
            c->olen += c->cur_wlen;
            c->out[c->olen++] = ' ';
            c->out[c->olen] = '\0';
            c->wmeta[c->nlev].t0 = (double)c->cur_s0 / (double)RATE;
            c->wmeta[c->nlev].t1 = (double)c->cur_s1 / (double)RATE;
            c->wmeta[c->nlev].bf = (float)bf;
            c->wmeta[c->nlev].snr = (float)snr500;
            c->nlev++;
        }
        /* Mirror committed word into independent real-time UI tap buffer (keep newest tail if full) */
        if (c->tap_olen + c->cur_wlen + 2 >= OUT_MAX) {
            int drop = OUT_MAX / 2;
            while (drop < c->tap_olen && c->tap_out[drop] != ' ') drop++;
            if (drop < c->tap_olen) drop++;
            int keep = c->tap_olen - drop;
            if (keep > 0) memmove(c->tap_out, c->tap_out + drop, (size_t)keep);
            else keep = 0;
            c->tap_olen = keep;
            c->tap_out[c->tap_olen] = '\0';
        }
        if (c->tap_olen + c->cur_wlen + 2 < OUT_MAX) {
            memcpy(c->tap_out + c->tap_olen, c->cur_word, (size_t)c->cur_wlen);
            c->tap_olen += c->cur_wlen;
            c->tap_out[c->tap_olen++] = ' ';
            c->tap_out[c->tap_olen] = '\0';
        }
        if (g_dump_fp) {
            char wbuf[65];
            int wl = c->cur_wlen < 64 ? c->cur_wlen : 64;
            memcpy(wbuf, c->cur_word, (size_t)wl);
            wbuf[wl] = '\0';
            pthread_mutex_lock(&g_dump_mu);
            fprintf(g_dump_fp,
                    "{\"t_s\":%.2f,\"lag\":%.2f,\"f_track\":%.2f,\"sig_p\":%.5g,\"amp\":%.5g,"
                    "\"wpm\":%.1f,\"snr500\":%.1f,\"bf\":%.2f,"
                    "\"fist\":[%.3f,%.2f,%.2f,%.2f],\"word\":\"%s\"}\n",
                    (double)c->cur_s1 / (double)RATE, (double)(c->t_cur - c->cur_s1) / (double)RATE, c->f_track, sig_p, c->amp_est,
                    wpm, snr500, bf, c->fist.dw, c->fist.rd, c->gapm.rgl_post, c->gapm.rgw_post, wbuf);
            pthread_mutex_unlock(&g_dump_mu);
        }
    }
    c->cur_wlen = 0;
    c->cur_mllr = 0.0;
    c->cur_mpow = 0.0;
    c->cur_wpm_sum = 0.0;
    c->cur_mn = 0;
}

/* itila2's token prior: a word shaped like a callsign ([A-Z0-9]{1,2}[0-9][A-Z0-9]{1,4}) or a common word. */
static double token_prior(const char *w, int n) {
    static const char *const common[] = {
        "CQ", "DE", "TU", "5NN", "599", "RST", "UR", "BK", "TEST", "QRZ", "AGN", "ES",
        "GM", "GA", "GE", "OP", "NAME", "QTH", "HR", "FB", "73", "NR", "TNX", "PSE", "SKCC", NULL
    };
    if (n < 2 || n > 7) return 0.0;
    for (int i = 0; n <= 4 && common[i]; i++)
        if (common[i][0] == w[0] && (int)strlen(common[i]) == n && memcmp(w, common[i], (size_t)n) == 0)
            return TOKEN_PRIOR;
    if (n < 3) return 0.0;
    for (int i = 0; i < n; i++)
        if (!((w[i] >= 'A' && w[i] <= 'Z') || (w[i] >= '0' && w[i] <= '9'))) return 0.0;
    for (int dig = 1; dig <= 2 && dig < n - 1; dig++)
        if (w[dig] >= '0' && w[dig] <= '9') return TOKEN_PRIOR;
    return 0.0;
}

/* Word breaks over the open word and the look-ahead letters w[0..n): the break set maximising each broken gap's
 * log-odds lo[i] (the gap before letter i) plus each word's token prior, a growing word scored as it stands.
 * No break inside the first n_open letters (already committed to the open word). Sets brk[i] for i in 1..n-1. */
static void seg_words(const char *w, const double *lo, int n, int n_open, uint8_t *brk) {
    double best[SEG_MAX + 1];
    int bp[SEG_MAX + 1];
    if (n <= 0 || n > SEG_MAX) return;
    best[0] = 0.0;
    for (int j = 1; j <= n; j++) {
        best[j] = token_prior(w, j);
        bp[j] = 0;
        for (int i = (n_open > 1 ? n_open : 1); i < j; i++) {
            double v = best[i] + lo[i] + token_prior(w + i, j - i);
            if (v > best[j]) { best[j] = v; bp[j] = i; }
        }
    }
    memset(brk, 0, (size_t)n);
    for (int j = n; j > 0 && bp[j] > 0; j = bp[j]) brk[bp[j]] = 1;
}

static void dp_release(Itila3Chan *c) {
    free(c->A); free(c->G_last); free(c->Gdot); free(c->Gdash); free(c->R); free(c->RL);
    free(c->root_sw_val); free(c->root_sw_code); free(c->best_ch_val); free(c->best_ch_node);
    free(c->bpA); free(c->bpG); free(c->bpR_d); free(c->bpR_n);
    free(c->bpRL_d); free(c->bpRL_n); free(c->bpSrc);
    c->A = c->G_last = c->Gdot = c->Gdash = NULL;
    c->R = c->RL = c->root_sw_val = c->best_ch_val = NULL;
    c->root_sw_code = c->bpA = c->bpG = c->bpSrc = NULL;
    c->best_ch_node = c->bpR_d = c->bpR_n = c->bpRL_d = c->bpRL_n = NULL;
}

static int ensure_dp_alloc(Itila3Chan *c) {
    if (c->dp_alloc) return 1;
    const int K = K_SPEEDS;
    size_t ag_bytes = (size_t)K * RB_MAX * N_STRIDE * sizeof(float);
    size_t gl_bytes = (size_t)K * N_STRIDE * sizeof(float);
    size_t gd_bytes = (size_t)K * RB_MAX * 32 * sizeof(float);
    if (posix_memalign((void **)&c->A, 32, ag_bytes) != 0) c->A = NULL;
    if (posix_memalign((void **)&c->G_last, 32, gl_bytes) != 0) c->G_last = NULL;
    if (posix_memalign((void **)&c->Gdot, 32, gd_bytes) != 0) c->Gdot = NULL;
    if (posix_memalign((void **)&c->Gdash, 32, gd_bytes) != 0) c->Gdash = NULL;
    c->R  = (double *)malloc((size_t)RB_MAX * K * sizeof(double));
    c->RL = (double *)malloc((size_t)RB_MAX * K * sizeof(double));
    c->root_sw_val  = (double  *)malloc((size_t)RB_MAX * K * sizeof(double));
    c->root_sw_code = (uint8_t *)malloc((size_t)RB_MAX * K * sizeof(uint8_t));
    c->best_ch_val  = (double  *)malloc((size_t)RB_MAX * K * sizeof(double));
    c->best_ch_node = (int16_t *)malloc((size_t)RB_MAX * K * sizeof(int16_t));
    c->bpA    = (uint8_t *)calloc((size_t)BPW * K * N_STRIDE, sizeof(uint8_t));
    c->bpG    = (uint8_t *)calloc((size_t)BPW * K * N_STRIDE, sizeof(uint8_t));
    c->bpR_d  = (int16_t *)malloc((size_t)BPW * K * sizeof(int16_t));
    c->bpR_n  = (int16_t *)calloc((size_t)BPW * K, sizeof(int16_t));
    c->bpRL_d = (int16_t *)calloc((size_t)BPW * K, sizeof(int16_t));
    c->bpRL_n = (int16_t *)calloc((size_t)BPW * K, sizeof(int16_t));
    c->bpSrc  = (uint8_t *)calloc((size_t)BPW * K * 2, sizeof(uint8_t));
    if (!c->A || !c->G_last || !c->Gdot || !c->Gdash || !c->R || !c->RL || !c->root_sw_val || !c->root_sw_code
        || !c->best_ch_val || !c->best_ch_node || !c->bpA || !c->bpG
        || !c->bpR_d || !c->bpR_n || !c->bpRL_d || !c->bpRL_n || !c->bpSrc) {
        dp_release(c);      /* a partial allocation is retried from scratch, not leaked */
        return 0;
    }
    for (size_t i = 0; i < (size_t)BPW * K; i++) c->bpR_d[i] = -1;
    for (size_t i = 0; i < (size_t)K * RB_MAX * N_STRIDE; i++) c->A[i] = -1e20f;
    for (size_t i = 0; i < (size_t)K * N_STRIDE; i++) c->G_last[i] = -1e20f;
    for (size_t i = 0; i < (size_t)K * RB_MAX * 32; i++) { c->Gdot[i] = -1e20f; c->Gdash[i] = -1e20f; }
    for (size_t i = 0; i < (size_t)RB_MAX * K; i++) {
        c->R[i] = -1e30; c->RL[i] = -1e30;
        c->root_sw_val[i] = -1e30; c->root_sw_code[i] = 0;
        c->best_ch_val[i] = -1e30; c->best_ch_node[i] = 0;
    }
    int cur = (int)(c->t_cur % RB_MAX);
    for (int k = 0; k < K; k++) {
        c->R[(size_t)cur * K + k] = 0.0;
        c->root_sw_val[(size_t)cur * K + k] = 0.0;
        c->root_sw_code[(size_t)cur * K + k] = (uint8_t)(2 * k);
        c->k_active[k] = 1;
        c->k_logp[k] = 0.0;
    }
    c->dp_start_t = c->t_cur;
    c->last_wake_t = c->t_cur;
    c->last_mark_blk_t = c->t_cur;
    c->dp_alloc = 1;
    return 1;
}

void *sg_itila3_new(double rate) {
    (void)rate;
    init_tables();
    Itila3Chan *c = (Itila3Chan *)calloc(1, sizeof(Itila3Chan));
    if (!c) return NULL;

    int ok = 1;
    c->zr_ring = (double *)calloc(HRING, sizeof(double));
    c->zi_ring = (double *)calloc(HRING, sizeof(double));
    c->ur_ring = (double *)calloc(HRING, sizeof(double));
    c->ui_ring = (double *)calloc(HRING, sizeof(double));
    c->yp_ring = (double *)calloc(HRING, sizeof(double));
    c->P_ring  = (double *)calloc(HRING, sizeof(double));
    c->a_ring  = (double *)calloc(HRING, sizeof(double));
    c->s_ring  = (double *)calloc(HRING, sizeof(double));
    c->hs_ring = (uint8_t *)calloc(HRING, sizeof(uint8_t));
    for (int m = 0; m < M_FREQ; m++) {
        c->Cr[m] = (double *)calloc(HRING, sizeof(double));
        c->Ci[m] = (double *)calloc(HRING, sizeof(double));
        if (!c->Cr[m] || !c->Ci[m]) ok = 0;
    }

    if (!ok || !c->zr_ring || !c->zi_ring || !c->ur_ring || !c->ui_ring || !c->yp_ring
        || !c->P_ring || !c->a_ring || !c->s_ring || !c->hs_ring) {
        sg_itila3_free(c);
        return NULL;
    }

    fist_init(&c->fist);
    gap_model_reset(&c->gapm);
    c->last_end = -1;
    c->prev_end_committed = -1;
    c->last_est_t = -1000;
    c->next_fft_t = COH_FFT_N;
    for (int m = 0; m < M_FREQ; m++) { c->ph_r[m] = 1.0; c->ph_i[m] = 0.0; }
    c->a_ref_cur = 1.65;
    c->rho_cur = 0.0;
    return c;
}

void sg_itila3_free(void *p) {
    Itila3Chan *c = (Itila3Chan *)p;
    if (!c) return;
    free(c->zr_ring); free(c->zi_ring); free(c->ur_ring); free(c->ui_ring);
    free(c->yp_ring); free(c->P_ring); free(c->a_ring); free(c->s_ring); free(c->hs_ring);
    for (int m = 0; m < M_FREQ; m++) { free(c->Cr[m]); free(c->Ci[m]); }
    dp_release(c);
    free(c);
}

void sg_itila3_push(void *p, float re, float im) {
    Itila3Chan *c = (Itila3Chan *)p;
    if (!c) return;
    uint64_t wr = __atomic_load_n(&c->q_wr, __ATOMIC_RELAXED);
    uint64_t rd = __atomic_load_n(&c->q_rd, __ATOMIC_ACQUIRE);
    if (wr - rd >= QCAP - 1) return; /* drop if worker far behind */
    c->q_re[wr & QMASK] = re;
    c->q_im[wr & QMASK] = im;
    __atomic_store_n(&c->q_wr, wr + 1, __ATOMIC_RELEASE);
}

int sg_itila3_pending(void *p) {
    Itila3Chan *c = (Itila3Chan *)p;
    if (!c) return 0;
    uint64_t wr = __atomic_load_n(&c->q_wr, __ATOMIC_ACQUIRE);
    uint64_t rd = __atomic_load_n(&c->q_rd, __ATOMIC_RELAXED);
    return (int)(wr - rd);
}

int sg_itila3_outlen(void *p) {
    Itila3Chan *c = (Itila3Chan *)p;
    return c ? c->olen : 0;
}

static void renormalize_dp(Itila3Chan *c) {
    const int K = K_SPEEDS;
    int cur = (int)(c->t_cur % RB_MAX);
    double mx = -1e30;
    for (int k = 0; k < K; k++) {
        if (c->R[(size_t)cur * K + k] > mx) mx = c->R[(size_t)cur * K + k];
        if (c->RL[(size_t)cur * K + k] > mx) mx = c->RL[(size_t)cur * K + k];
    }
    if (mx < -1e15 || fabs(mx) < 100.0) return;
    float fmx = (float)mx;
    for (size_t i = 0; i < (size_t)K * RB_MAX * N_STRIDE; i++) {
        if (c->A[i] > -1e15f) c->A[i] -= fmx;
    }
    for (size_t i = 0; i < (size_t)K * N_STRIDE; i++) {
        if (c->G_last[i] > -1e15f) c->G_last[i] -= fmx;
    }
    for (size_t i = 0; i < (size_t)K * RB_MAX * 32; i++) {
        if (c->Gdot[i] > -1e15f) c->Gdot[i] -= fmx;
        if (c->Gdash[i] > -1e15f) c->Gdash[i] -= fmx;
    }
    for (size_t i = 0; i < (size_t)RB_MAX * K; i++) {
        if (c->R[i] > -1e20) c->R[i] -= mx;
        if (c->RL[i] > -1e20) c->RL[i] -= mx;
        if (c->root_sw_val[i] > -1e20) c->root_sw_val[i] -= mx;
        if (c->best_ch_val[i] > -1e20) c->best_ch_val[i] -= mx;
    }
}

HOT_CLONES void sg_itila3_step(void *p) {
    Itila3Chan *c = (Itila3Chan *)p;
    if (!c) return;
    const int N = g_tr.n_nodes;
    const int K = K_SPEEDS;
    double seg_llr[RB_MAX + 8];
    tb_char_t tb_buf[512];

    while (1) {
        uint64_t wr = __atomic_load_n(&c->q_wr, __ATOMIC_ACQUIRE);
        uint64_t rd = __atomic_load_n(&c->q_rd, __ATOMIC_RELAXED);
        if (wr - rd < (uint64_t)STEP) break;

        int64_t s_blk = c->t_cur;
        int64_t e_blk = s_blk + STEP;

        for (int i = 0; i < STEP; i++) {
            uint64_t qi = (rd + (uint64_t)i) & QMASK;
            int64_t ti = s_blk + i;
            c->zr_ring[ti & HRING_MASK] = (double)c->q_re[qi];
            c->zi_ring[ti & HRING_MASK] = (double)c->q_im[qi];
        }
        __atomic_store_n(&c->q_rd, rd + (uint64_t)STEP, __ATOMIC_RELEASE);

        /* Phase-continuous NCO demix + unclipped 20 ms probe (check instant wake-up before EM) */
        int64_t w0 = e_blk - HIST_TICKS;
        if (w0 < 0) w0 = 0;
        double dphi = 2.0 * M_PI * c->f_track / (double)RATE;
        double blk_yp_max = 0.0;
        int blk_hi_cnt = 0;
        double hi_thr = 2.5 * c->sig_p_est;
        for (int64_t i = s_blk; i < e_blk; i++) {
            double cs = cos(c->nco_phi), sn = sin(c->nco_phi);
            double zr = c->zr_ring[i & HRING_MASK];
            double zi = c->zi_ring[i & HRING_MASK];
            c->ur_ring[i & HRING_MASK] = zr * cs + zi * sn;
            c->ui_ring[i & HRING_MASK] = zi * cs - zr * sn;
            c->nco_phi += dphi;
            if (c->nco_phi > M_PI) c->nco_phi -= 2.0 * M_PI;
            else if (c->nco_phi < -M_PI) c->nco_phi += 2.0 * M_PI;

            int64_t p0 = (i + 1 >= 4) ? (i + 1 - 4) : 0;
            int plen = (int)((i + 1) - p0);
            double pr = 0.0, pi_im = 0.0;
            for (int64_t q = p0; q <= i; q++) {
                pr += c->ur_ring[q & HRING_MASK];
                pi_im += c->ui_ring[q & HRING_MASK];
            }
            pr /= (double)plen; pi_im /= (double)plen;
            double yp = sqrt(pr * pr + pi_im * pi_im);
            c->yp_ring[i & HRING_MASK] = yp;
            if (yp > blk_yp_max) blk_yp_max = yp;
            if (yp > hi_thr) blk_hi_cnt++;
        }

        /* Stage 2a+2b: Incremental 1-FFT causal frequency tracker + unbiased EM/BIC.
         * Active bins refresh EM every 1.0 s; quiet/dead bins every 2.0 s (or immediately on
         * sustained onset >= 3 ticks above 2.5*sig_p, avoiding false EM triggers on single noise spikes). */
        update_psd_and_track_freq(c, e_blk);
        int64_t est_cadence = c->has_sig ? 200 : 400;
        int do_est = (e_blk - c->last_est_t >= est_cadence || e_blk <= 200
                      || (!c->has_sig && blk_hi_cnt >= 3));
        if (do_est) {
            estimate_signal_ring(c->yp_ring, w0, e_blk, 12.0, &c->sig_p_est, &c->amp_est, &c->has_sig);
            c->last_est_t = e_blk;
        }
        double sig0 = fmax(2.0 * c->sig_p_est, 1e-9);
        double inv_sig0 = 1.0 / sig0;

        for (int64_t i = s_blk; i < e_blk; i++) {
            double ur = c->ur_ring[i & HRING_MASK] * inv_sig0;
            double ui = c->ui_ring[i & HRING_MASK] * inv_sig0;
            double umag = sqrt(ur * ur + ui * ui);
            if (umag > 1e-12) {
                double sc = (COH_RMAX * tanh(umag / COH_RMAX)) / umag;
                ur *= sc; ui *= sc;
            }
            int ip = (int)(i & HRING_MASK);
            int in = (int)((i + 1) & HRING_MASK);
            c->P_ring[in] = c->P_ring[ip] + (ur * ur + ui * ui);
            for (int m = 0; m < M_FREQ; m++) {
                double cm = c->ph_r[m], sm = c->ph_i[m];
                double xr = ur * cm - ui * sm;
                double xi = ur * sm + ui * cm;
                c->Cr[m][in] = c->Cr[m][ip] + xr;
                c->Ci[m][in] = c->Ci[m][ip] + xi;
                double ncm = cm * g_df_cos[m] - sm * g_df_sin[m];
                double nsm = sm * g_df_cos[m] + cm * g_df_sin[m];
                c->ph_r[m] = ncm; c->ph_i[m] = nsm;
            }
        }
        /* Re-normalize phasors once per block to prevent floating-point drift */
        for (int m = 0; m < M_FREQ; m++) {
            double r = sqrt(c->ph_r[m] * c->ph_r[m] + c->ph_i[m] * c->ph_i[m]);
            if (r > 1e-12) { c->ph_r[m] /= r; c->ph_i[m] /= r; }
        }

        double a_raw_norm = c->amp_est * inv_sig0;
        double a_ref = c->has_sig ? fmax(COH_RMAX * tanh(a_raw_norm / COH_RMAX), 0.75) : 1.65;
        double rho = c->has_sig ? (COH_FADE_RHO * clipd((a_raw_norm - 1.5) / 2.0, 0.0, 1.0)) : 0.0;
        c->a_ref_cur = a_ref;
        c->rho_cur = rho;

        for (int64_t i = s_blk; i < e_blk; i++) {
            int idx = (int)(i & HRING_MASK);
            c->a_ring[idx] = a_ref;
            c->s_ring[idx] = c->sig_p_est;
            c->hs_ring[idx] = (uint8_t)c->has_sig;
        }

        if (c->has_sig || blk_yp_max >= 2.4 * c->sig_p_est) {
            c->last_sig_t = e_blk;
        }

        /* Fast path for quiet/pure-noise bins (O(1) until BIC detects a real keyed signal!):
         * Dead/noise bins never allocate DP tables and cost ~0.0003 cores.
         * Previously-active bins enter O(1) sleep after 5 s of silence (dp_needs_reset = 1)
         * and re-seed a single ring row on wake (zero ring clearing during silence). */
        if (!c->has_sig && (!c->dp_alloc || (c->cur_wlen == 0 && e_blk - c->last_sig_t > 5 * RATE))) {
            if (c->dp_alloc) {
                c->dp_needs_reset = 1;
                c->last_wake_t = e_blk;
            }
            c->t_cur = e_blk;
            continue;
        }
        if (!ensure_dp_alloc(c)) {
            c->t_cur = e_blk;
            continue;
        }
        if (c->dp_needs_reset) {
            int r0 = (int)(s_blk % RB_MAX);
            for (int k = 0; k < K; k++) {
                float *A0  = c->A + ((size_t)k * RB_MAX + r0) * N_STRIDE;
                float *G0  = c->G_last + (size_t)k * N_STRIDE;
                float *Gd0 = c->Gdot + ((size_t)k * RB_MAX + r0) * 32;
                float *Gh0 = c->Gdash + ((size_t)k * RB_MAX + r0) * 32;
                for (int n = 0; n < N_STRIDE; n++) { A0[n] = -1e20f; G0[n] = -1e20f; }
                for (int n = 0; n < 32; n++) { Gd0[n] = -1e20f; Gh0[n] = -1e20f; }
                c->R[(size_t)r0 * K + k] = 0.0;
                c->RL[(size_t)r0 * K + k] = -1e30;
                c->root_sw_val[(size_t)r0 * K + k] = 0.0;
                c->root_sw_code[(size_t)r0 * K + k] = (uint8_t)(2 * k);
                c->best_ch_val[(size_t)r0 * K + k] = -1e30;
                c->best_ch_node[(size_t)r0 * K + k] = 1;
                c->k_active[k] = 1;
                c->k_logp[k] = 0.0;
                c->k_clean_cnt[k] = 0;
            }
            c->dp_start_t = s_blk;
            c->last_renorm_t = s_blk;
            c->last_wake_t = e_blk;
            c->last_mark_blk_t = e_blk;
            c->dp_needs_reset = 0;
            gap_model_reset(&c->gapm);
            fist_sync_gaps(&c->fist, &c->gapm);
        }

        /* Tempered causal Bayesian log-posterior beam pruning over WPM bins:
         * Updates k_logp[k] from own-speed character/mark evidence (excluding cross-speed idle R),
         * while inactive speeds diffuse smoothly back toward 0 (continuous random-walk prior) so
         * sub-harmonics and speed changes re-enter the beam automatically with zero hard locks. */
        int blk_has_mark = (blk_yp_max > 2.4 * c->sig_p_est);
        if (blk_has_mark) {
            double u_wake = (c->wpm_ema > 0.0) ? (240.0 / c->wpm_ema) : 12.0;
            int64_t wake_gap = (int64_t)llround(c->gapm.bnd_u * u_wake) + 50;
            if (wake_gap < 250) wake_gap = 250;
            if (wake_gap > 1000) wake_gap = 1000;
            if (e_blk - c->last_mark_blk_t > wake_gap) {
                c->last_wake_t = e_blk;
                for (int k = 0; k < K; k++) c->k_logp[k] = 0.0;
            } else if (c->key_yp_ema > 0.0 && e_blk - c->last_mark_blk_t >= 100) {
                double pr = blk_yp_max / c->key_yp_ema;
                if (pr > 3.0 || pr < 0.33) {
                    c->last_wake_t = e_blk;
                    for (int k = 0; k < K; k++) c->k_logp[k] = 0.0;
                }
            }
            c->key_yp_ema = (c->key_yp_ema > 0.0) ? (0.85 * c->key_yp_ema + 0.15 * blk_yp_max) : blk_yp_max;
            c->last_mark_blk_t = e_blk;
        }
        if (e_blk - c->dp_start_t < 500 || e_blk - c->last_wake_t < 400) {
            for (int k = 0; k < K; k++) c->k_active[k] = 1;
        } else {
            int k_map = 0;
            double best_lp = c->k_logp[0];
            for (int k = 1; k < K; k++) {
                if (c->k_logp[k] > best_lp) { best_lp = c->k_logp[k]; k_map = k; }
            }
            for (int k = 0; k < K; k++) {
                int near_map = (abs(k - k_map) <= 1);
                double thr = c->k_active[k] ? -BEAM_K_MARGIN : -BEAM_K_PROBE;
                c->k_active[k] = (near_map || c->k_logp[k] >= thr) ? 1 : 0;
            }
        }

        /* Refresh duration tables with exact tight log-normal support [lo..hi] (cached by fist) */
        fist_decay(&c->fist, e_blk);
        double dw = c->fist.dw, rd_f = c->fist.rd, rgl = c->fist.rgl, rgw = c->fist.rgw;
        double sdge = c->gapm.sd_ge, sdgl = c->gapm.sd_gl;   /* this sender's gap spreads */
        int fist_dirty = (fabs(dw - c->lp_dw) > 1e-4 || fabs(rd_f - c->lp_rd) > 1e-4
                       || fabs(rgl - c->lp_rgl) > 1e-4 || fabs(rgw - c->lp_rgw) > 1e-4
                       || fabs(sdge - c->lp_sdge) > 0.005 || fabs(sdgl - c->lp_sdgl) > 0.005);
        if (fist_dirty) {
            memset(c->lp_valid, 0, sizeof(c->lp_valid));
            c->lp_dw = dw; c->lp_rd = rd_f; c->lp_rgl = rgl; c->lp_rgw = rgw;
            c->lp_sdge = sdge; c->lp_sdgl = sdgl;
        }
        int dm_active = 1;
        static const double C_DIT = 0.0; /* -log(SD_DIT / 0.30) */
        const double C_DAH = -log(SD_DAH / 0.30) - ELEM_COST;
        const double C_GE  = -log(c->lp_sdge / 0.30);
        const double C_GL  = -log(c->lp_sdgl / 0.30);
        const double C_GW  = -log(SD_GW  / 0.30);
        const double inv_dit = 1.0 / SD_DIT, inv_dah = 1.0 / SD_DAH;
        const double inv_ge  = 1.0 / c->lp_sdge,  inv_gl  = 1.0 / c->lp_sdgl, inv_gw = 1.0 / SD_GW;
        for (int k = 0; k < K; k++) {
            if (!c->k_active[k]) continue;
            if (!c->lp_valid[k]) {
                double u = g_units[k];
                double m_dit = fmax(1.5, u * (1.0 + dw));
                double m_dah = fmax(3.0, u * (rd_f + dw));
                double m_ge  = fmax(1.0, u * (1.0 - dw));
                double m_gl  = fmax(2.0, u * (rgl - dw));
                double m_gw  = fmax(4.0, u * (rgw - dw));

                int lo, hi;
                double lm;
                lo = (int)(0.42 * m_dit); if (lo < 1) lo = 1;
                hi = (int)(2.15 * m_dit) + 2; if (hi >= RB_MAX - 2) hi = RB_MAX - 2;
                c->dit_lo[k] = lo; c->dit_hi[k] = hi;
                lm = log(m_dit);
                for (int d = lo; d <= hi; d++) {
                    double z = (g_log_d[d] - lm) * inv_dit;
                    c->lp_dit[k][d] = C_DIT - ELEM_COST - 0.5 * z * z;
                }

                lo = (int)(0.48 * m_dah); if (lo < 1) lo = 1;
                hi = (int)(1.75 * m_dah) + 2; if (hi >= RB_MAX - 2) hi = RB_MAX - 2;
                c->dah_lo[k] = lo; c->dah_hi[k] = hi;
                lm = log(m_dah);
                for (int d = lo; d <= hi; d++) {
                    double z = (g_log_d[d] - lm) * inv_dah;
                    c->lp_dah[k][d] = C_DAH - 0.5 * z * z;
                }

                lo = (int)(0.30 * m_ge); if (lo < 1) lo = 1;
                hi = (int)(2.25 * m_ge) + 2; if (hi >= RB_MAX - 2) hi = RB_MAX - 2;
                c->ge_lo[k] = lo; c->ge_hi[k] = hi;
                lm = log(m_ge);
                for (int d = lo; d <= hi; d++) {
                    double z = (g_log_d[d] - lm) * inv_ge;
                    c->lp_ge[k][d] = C_GE - 0.5 * z * z;
                }

                lo = (int)(0.38 * m_gl); if (lo < 1) lo = 1;
                hi = (int)(1.90 * m_gl) + 2; if (hi >= RB_MAX - 2) hi = RB_MAX - 2;
                c->gl_lo[k] = lo; c->gl_hi[k] = hi;
                lm = log(m_gl);
                for (int d = lo; d <= hi; d++) {
                    double z = (g_log_d[d] - lm) * inv_gl;
                    c->lp_gl[k][d] = C_GL - 0.5 * z * z;
                }

                lo = (int)(0.45 * m_gw); if (lo < 1) lo = 1;
                hi = (int)(1.45 * m_gw) + 2; if (hi >= RB_MAX - 2) hi = RB_MAX - 2;
                c->gw_lo[k] = lo; c->gw_hi[k] = hi;
                lm = log(m_gw);
                for (int d = lo; d <= hi; d++) {
                    double z = (g_log_d[d] - lm) * inv_gw;
                    c->lp_gw[k][d] = C_GW - 0.5 * z * z;
                }
                c->lp_valid[k] = 1;
            }
            if (c->dit_hi[k] > dm_active) dm_active = c->dit_hi[k];
            if (c->dah_hi[k] > dm_active) dm_active = c->dah_hi[k];
        }

        coh_params_t cp;
        fill_coh_params(&cp, a_ref, rho, c->has_sig, dm_active);

        /* Phase 4c: build L1-resident float block prefix sums once per 50-tick block
         * and exact sparse duration mask need_d[] over active speed bins. */
        int64_t b_base = (s_blk + 1) - dm_active;
        if (b_base < c->dp_start_t) b_base = c->dp_start_t;
        int b_len = (int)(e_blk - b_base) + 1;
        float cr_blk[M_FREQ][STEP + RB_MAX + 4];
        float ci_blk[M_FREQ][STEP + RB_MAX + 4];
        float p_blk[STEP + RB_MAX + 4];
        int ib0 = (int)(b_base & HRING_MASK);
        double p0_ref = c->P_ring[ib0];
        double cr0_ref[M_FREQ], ci0_ref[M_FREQ];
        for (int m = 0; m < M_FREQ; m++) {
            cr0_ref[m] = c->Cr[m][ib0];
            ci0_ref[m] = c->Ci[m][ib0];
        }
        for (int j = 0; j < b_len; j++) {
            int idx = (int)((b_base + j) & HRING_MASK);
            p_blk[j] = (float)(c->P_ring[idx] - p0_ref);
            for (int m = 0; m < M_FREQ; m++) {
                cr_blk[m][j] = (float)(c->Cr[m][idx] - cr0_ref[m]);
                ci_blk[m][j] = (float)(c->Ci[m][idx] - ci0_ref[m]);
            }
        }
        uint8_t need_d[RB_MAX + 8];
        memset(need_d, 0, sizeof(need_d));
        for (int k = 0; k < K; k++) {
            if (!c->k_active[k]) continue;
            int dstep = (g_units[k] >= 14.0) ? 2 : 1;
            for (int d = c->dit_lo[k]; d <= c->dit_hi[k]; d += dstep) need_d[d] = 1;
            for (int d = c->dah_lo[k]; d <= c->dah_hi[k]; d += dstep) need_d[d] = 1;
        }
        double blk_ev_sum[K_SPEEDS];
        memset(blk_ev_sum, 0, sizeof(blk_ev_sum));
        int blk_ev_n = 0;

        /* Stage 3: Advance DP tick-by-tick over [s_blk + 1 .. e_blk] */
        for (int64_t t = s_blk + 1; t <= e_blk; t++) {
            int cur = (int)(t % RB_MAX);
            int prev = (int)((t - 1) % RB_MAX);
            int b = (int)(t % BPW);
            int it_b = (int)(t - b_base);
            double *R_cur  = c->R  + (size_t)cur * K;
            double *RL_cur = c->RL + (size_t)cur * K;
            const double *R_prev = c->R + (size_t)prev * K;

            for (int k = 0; k < K; k++) {
                R_cur[k] = -1e30; RL_cur[k] = -1e30;
                c->bpR_d[(size_t)b * K + k] = -1;
                if (!c->k_active[k]) {
                    /* Once all RB_MAX ring rows for an inactive slice are cleared, skip dead stores */
                    if (c->k_clean_cnt[k] < RB_MAX) {
                        float *Ak = c->A + ((size_t)k * RB_MAX + cur) * N_STRIDE;
                        float *Gdk = c->Gdot + ((size_t)k * RB_MAX + cur) * 32;
                        float *Ghk = c->Gdash + ((size_t)k * RB_MAX + cur) * 32;
                        for (int n = 0; n < N_STRIDE; n++) Ak[n] = -1e20f;
                        for (int n = 0; n < 32; n++) { Gdk[n] = -1e20f; Ghk[n] = -1e20f; }
                        if (c->k_clean_cnt[k] == 0) {
                            float *Gk = c->G_last + (size_t)k * N_STRIDE;
                            for (int n = 0; n < N_STRIDE; n++) Gk[n] = -1e20f;
                        }
                        c->k_clean_cnt[k]++;
                    }
                    R_cur[k] = R_prev[k] + IDLE_STAY;
                    c->best_ch_val[(size_t)cur * K + k] = -1e30;
                    c->best_ch_node[(size_t)cur * K + k] = 1;
                } else {
                    c->k_clean_cnt[k] = 0;
                }
            }

            /* Sparse duration seg_llr[d]: 8-wide AVX2 over active duration chunks */
            int64_t avail = t - c->dp_start_t;
            int dlim = (int)(dm_active < avail ? dm_active : avail);
#ifdef __AVX2__
            fill_seg_llr_avx2(seg_llr, dlim, it_b, need_d, cr_blk, ci_blk, p_blk, &cp);
#else
            int d_exact = dlim < 24 ? dlim : 24;
            for (int d = 1; d <= d_exact; d++) {
                if (need_d[d]) seg_llr[d] = coh_seg_llr_blk(it_b - d, it_b, cr_blk, ci_blk, p_blk, &cp);
            }
            for (int d = 26; d <= dlim; d += 2) {
                int want_cur = need_d[d] || need_d[d - 1] || (d + 1 <= dlim && need_d[d + 1]);
                if (!want_cur) continue;
                seg_llr[d] = coh_seg_llr_blk(it_b - d, it_b, cr_blk, ci_blk, p_blk, &cp);
                if (need_d[d - 1]) {
                    if (!need_d[d - 2] && d - 2 <= 24) {
                        seg_llr[d - 2] = coh_seg_llr_blk(it_b - (d - 2), it_b, cr_blk, ci_blk, p_blk, &cp);
                    }
                    seg_llr[d - 1] = 0.5 * (seg_llr[d - 2] + seg_llr[d]);
                }
            }
            if (dlim > 24 && (dlim & 1) && need_d[dlim]) {
                seg_llr[dlim] = coh_seg_llr_blk(it_b - dlim, it_b, cr_blk, ci_blk, p_blk, &cp);
            }
#endif

            for (int k = 0; k < K; k++) {
                if (!c->k_active[k]) continue;
                float *__restrict__ Ak_base  = c->A     + (size_t)k * RB_MAX * N_STRIDE;
                float *__restrict__ Gdk_base = c->Gdot  + (size_t)k * RB_MAX * 32;
                float *__restrict__ Ghk_base = c->Gdash + (size_t)k * RB_MAX * 32;
                float *__restrict__ Ak  = Ak_base  + (size_t)cur * N_STRIDE;
                float *__restrict__ Gk  = c->G_last + (size_t)k * N_STRIDE;
                float *__restrict__ Gdk = Gdk_base + (size_t)cur * 32;
                float *__restrict__ Ghk = Ghk_base + (size_t)cur * 32;
                uint8_t *__restrict__ bpAk = c->bpA + ((size_t)b * K + k) * N_STRIDE;
                uint8_t *__restrict__ bpGk = c->bpG + ((size_t)b * K + k) * N_STRIDE;
                int dstep = (g_units[k] >= 14.0) ? 2 : 1; /* 10 ms grid <17 WPM (<=6% of dit), 5 ms above */

                for (int n = 0; n < N_STRIDE; n++) { Ak[n] = -1e20f; Gk[n] = -1e20f; }

                /* Contiguous 32-wide AVX2 DIT transitions */
                double best_root_e = -1e30;
                int best_de = 1;
                uint8_t best_srce = 0;
                float best_dot[32] __attribute__((aligned(32)));
                int32_t bpa_dot[32] __attribute__((aligned(32)));
                for (int i = 0; i < 32; i++) { best_dot[i] = -1e20f; bpa_dot[i] = 0; }
                int dlo = c->dit_lo[k], dhi = c->dit_hi[k];
                if (dhi > avail) dhi = (int)avail;
                for (int d = dlo; d <= dhi; d += dstep) {
                    int row = (int)((t - d) % RB_MAX);
                    double em_dit = seg_llr[d] + c->lp_dit[k][d];
                    double rbest = c->root_sw_val[(size_t)row * K + k];
                    double sce = rbest + em_dit;
                    if (sce > best_root_e) {
                        best_root_e = sce; best_de = d;
                        best_srce = c->root_sw_code[(size_t)row * K + k];
                    }
                    const float *__restrict__ gdr = Gdk_base + (size_t)row * 32;
                    float fdit = (float)em_dit;
                    for (int i = 0; i < 32; i++) {
                        float sc = gdr[i] + fdit;
                        if (sc > best_dot[i]) { best_dot[i] = sc; bpa_dot[i] = d; }
                    }
                }
                for (int i = 0; i < g_tr.n_dot_nr; i++) {
                    int ch = g_tr.dot_nr_kid[i];
                    Ak[ch] = best_dot[i];
                    bpAk[ch] = (uint8_t)bpa_dot[i];
                }
                Ak[g_tr.root_e] = (float)best_root_e;
                bpAk[g_tr.root_e] = (uint8_t)best_de;
                c->bpSrc[((size_t)b * K + k) * 2 + 0] = best_srce;

                /* Contiguous 32-wide AVX2 DAH transitions */
                double best_root_t = -1e30;
                int best_dt = 1;
                uint8_t best_srct = 0;
                float best_dash[32] __attribute__((aligned(32)));
                int32_t bpa_dash[32] __attribute__((aligned(32)));
                for (int i = 0; i < 32; i++) { best_dash[i] = -1e20f; bpa_dash[i] = 0; }
                dlo = c->dah_lo[k]; dhi = c->dah_hi[k];
                if (dhi > avail) dhi = (int)avail;
                for (int d = dlo; d <= dhi; d += dstep) {
                    int row = (int)((t - d) % RB_MAX);
                    double em_dah = seg_llr[d] + c->lp_dah[k][d];
                    double rbest = c->root_sw_val[(size_t)row * K + k];
                    double sct = rbest + em_dah;
                    if (sct > best_root_t) {
                        best_root_t = sct; best_dt = d;
                        best_srct = c->root_sw_code[(size_t)row * K + k];
                    }
                    const float *__restrict__ ghr = Ghk_base + (size_t)row * 32;
                    float fdah = (float)em_dah;
                    for (int i = 0; i < 32; i++) {
                        float sc = ghr[i] + fdah;
                        if (sc > best_dash[i]) { best_dash[i] = sc; bpa_dash[i] = d; }
                    }
                }
                for (int i = 0; i < g_tr.n_dash_nr; i++) {
                    int ch = g_tr.dash_nr_kid[i];
                    Ak[ch] = best_dash[i];
                    bpAk[ch] = (uint8_t)bpa_dash[i];
                }
                Ak[g_tr.root_t] = (float)best_root_t;
                bpAk[g_tr.root_t] = (uint8_t)best_dt;
                c->bpSrc[((size_t)b * K + k) * 2 + 1] = best_srct;

                double bcv = -1e30;
                int bcn = 1;
                for (int n = 1; n < N; n++) {
                    if (!g_tr.ch[n]) continue;
                    double v = (double)Ak[n] + g_tr.char_prior[n];
                    if (v > bcv) { bcv = v; bcn = n; }
                }
                c->best_ch_val[(size_t)cur * K + k] = bcv;
                c->best_ch_node[(size_t)cur * K + k] = (int16_t)bcn;

                /* AVX2-vectorizable 64-wide intra-character element gap loop */
                int32_t bpg_tmp[N_STRIDE] __attribute__((aligned(32)));
                for (int n = 0; n < N_STRIDE; n++) bpg_tmp[n] = 0;
                dlo = c->ge_lo[k]; dhi = c->ge_hi[k];
                if (dhi > avail) dhi = (int)avail;
                for (int d = dlo; d <= dhi; d += dstep) {
                    int row = (int)((t - d) % RB_MAX);
                    float lp = (float)c->lp_ge[k][d];
                    const float *__restrict__ Ar = Ak_base + (size_t)row * N_STRIDE;
                    for (int n = 0; n < N_STRIDE; n++) {
                        float sc = Ar[n] + lp;
                        if (sc > Gk[n]) { Gk[n] = sc; bpg_tmp[n] = d; }
                    }
                }
                for (int n = 1; n < N; n++) bpGk[n] = (uint8_t)bpg_tmp[n];

                /* Pack parent values ONCE per tick for contiguous 32-wide AVX2 mark transitions */
                for (int i = 0; i < g_tr.n_dot_nr; i++) Gdk[i] = Gk[g_tr.dot_nr_parent[i]];
                for (int i = g_tr.n_dot_nr; i < 32; i++) Gdk[i] = -1e20f;
                for (int i = 0; i < g_tr.n_dash_nr; i++) Ghk[i] = Gk[g_tr.dash_nr_parent[i]];
                for (int i = g_tr.n_dash_nr; i < 32; i++) Ghk[i] = -1e20f;

                dlo = c->gl_lo[k]; dhi = c->gl_hi[k];
                if (dhi > avail) dhi = (int)avail;
                double best_rl = -1e30;
                int best_rld = 1, best_rln = 1;
                for (int d = dlo; d <= dhi; d += dstep) {
                    int row = (int)((t - d) % RB_MAX);
                    double sc = c->best_ch_val[(size_t)row * K + k] + c->lp_gl[k][d] + LOG_P_LGAP;
                    if (sc > best_rl) {
                        best_rl = sc; best_rld = d;
                        best_rln = c->best_ch_node[(size_t)row * K + k];
                    }
                }
                RL_cur[k] = best_rl;
                c->bpRL_d[(size_t)b * K + k] = (int16_t)best_rld;
                c->bpRL_n[(size_t)b * K + k] = (int16_t)best_rln;

                dlo = c->gw_lo[k]; dhi = c->gw_hi[k];
                if (dhi > avail) dhi = (int)avail;
                double best_w = R_prev[k] + IDLE_STAY;
                int best_wd = -1, best_wn = 0;
                for (int d = dlo; d <= dhi; d += dstep) {
                    int row = (int)((t - d) % RB_MAX);
                    double sc = c->best_ch_val[(size_t)row * K + k] + c->lp_gw[k][d] + LOG_P_WGAP;
                    if (sc > best_w) {
                        best_w = sc; best_wd = d;
                        best_wn = c->best_ch_node[(size_t)row * K + k];
                    }
                }
                R_cur[k] = best_w;
                c->bpR_d[(size_t)b * K + k] = (int16_t)best_wd;
                c->bpR_n[(size_t)b * K + k] = (int16_t)best_wn;
            }

            /* Accumulate block-wide own-speed character evidence for k_logp beam pruning */
            double tick_best_bcv = -1e30;
            for (int k = 0; k < K; k++) {
                if (c->k_active[k]) {
                    double v = c->best_ch_val[(size_t)cur * K + k];
                    if (v > tick_best_bcv) tick_best_bcv = v;
                }
            }
            if (tick_best_bcv > -1e19) {
                for (int k = 0; k < K; k++) {
                    if (c->k_active[k]) {
                        blk_ev_sum[k] += clipd(c->best_ch_val[(size_t)cur * K + k] - tick_best_bcv, -15.0, 0.0);
                    }
                }
                blk_ev_n++;
            }

            for (int k = 0; k < K; k++) {
                double rbest = -1e30;
                uint8_t rcode = (uint8_t)(2 * k);
                for (int j = 0; j < K; j++) {
                    double sw = (j == k) ? 0.0 : (abs(j - k) == 1 ? SWITCH_ADJ : SWITCH_FAR);
                    double rv = R_cur[j] + sw;
                    double lv = RL_cur[j] + sw;
                    if (rv > rbest) { rbest = rv; rcode = (uint8_t)(2 * j); }
                    if (lv > rbest) { rbest = lv; rcode = (uint8_t)(2 * j + 1); }
                }
                c->root_sw_val[(size_t)cur * K + k] = rbest;
                c->root_sw_code[(size_t)cur * K + k] = rcode;
            }
        }

        c->t_cur = e_blk;
        if (c->t_cur - c->last_renorm_t >= 2000) {
            renormalize_dp(c);
            c->last_renorm_t = c->t_cur;
        }

        /* Fixed-lag traceback & commit (1.5 s lag) */
        int64_t t_now = e_blk;
        int cur = (int)(t_now % RB_MAX);
        const double *R_t  = c->R  + (size_t)cur * K;
        const double *RL_t = c->RL + (size_t)cur * K;

        double best_sc = -1e30;
        int kind = 0, bk = 0, bn = 0;
        double ev_k[K_SPEEDS];
        double best_ev = -1e30;
        for (int k = 0; k < K; k++) {
            const float *Ak_t = c->A + ((size_t)k * RB_MAX + cur) * N_STRIDE;
            const float *Gk_t = c->G_last + (size_t)k * N_STRIDE;
            double ek = RL_t[k];
            if (R_t[k]  > best_sc) { best_sc = R_t[k];  kind = 0; bk = k; bn = 0; }
            if (RL_t[k] > best_sc) { best_sc = RL_t[k]; kind = 1; bk = k; bn = 0; }
            for (int n = 1; n < N; n++) {
                double av = (double)Ak_t[n];
                double gv = (double)Gk_t[n];
                if (av > ek) ek = av;
                if (gv > ek) ek = gv;
                if (av > best_sc) { best_sc = av; kind = 2; bk = k; bn = n; }
                if (gv > best_sc) { best_sc = gv; kind = 3; bk = k; bn = n; }
            }
            ev_k[k] = ek;
            if (c->k_active[k] && ek > best_ev) best_ev = ek;
        }
        /* Update tempered causal speed log-posterior from block-aggregated own-speed evidence */
        if (blk_has_mark && (blk_ev_n > 0 || best_ev > -1e19)) {
            double max_lp = -1e30;
            for (int k = 0; k < K; k++) {
                if (c->k_active[k]) {
                    double diff = (blk_ev_n > 0)
                                ? (blk_ev_sum[k] / (double)blk_ev_n)
                                : clipd(ev_k[k] - best_ev, -15.0, 0.0);
                    c->k_logp[k] = 0.78 * c->k_logp[k] + 0.70 * diff;
                    if (c->k_logp[k] < -20.0) c->k_logp[k] = -20.0;
                } else {
                    c->k_logp[k] += 0.08;
                    if (c->k_logp[k] > 0.0) c->k_logp[k] = 0.0;
                }
                if (c->k_logp[k] > max_lp) max_lp = c->k_logp[k];
            }
            for (int k = 0; k < K; k++) c->k_logp[k] -= max_lp;
        }

        int kind_now = kind;
        int64_t since = t_now - (BPW - 4);
        if (since < c->dp_start_t) since = c->dp_start_t;
        int n_tb = 0;
        int64_t tt = t_now;
        while (tt > since && tt > c->dp_start_t && n_tb < 508) {
            int bb = (int)(tt % BPW);
            if (kind == 1) {
                int d = c->bpRL_d[(size_t)bb * K + bk];
                int node = c->bpRL_n[(size_t)bb * K + bk];
                if (d <= 0 || node <= 0 || node >= N || tt - d < c->dp_start_t) break;
                int64_t s = tt - d;
                tb_char_t *ch = &tb_buf[n_tb++];
                memset(ch, 0, sizeof(*ch));
                ch->ch = (unsigned char)g_tr.ch[node];
                ch->start = s; ch->end = s; ch->speed_k = bk; ch->d_lgap = d;
                tt = s; kind = 2; bn = node;
            } else if (kind == 0) {
                int d = c->bpR_d[(size_t)bb * K + bk];
                int node = c->bpR_n[(size_t)bb * K + bk];
                if (d < 0) { tt--; continue; }
                if (d == 0 || node <= 0 || node >= N || tt - d < c->dp_start_t) break;
                int64_t s = tt - d;
                tb_char_t *sp = &tb_buf[n_tb++];
                memset(sp, 0, sizeof(*sp));
                sp->ch = ' '; sp->start = s; sp->end = s + 1; sp->speed_k = bk; sp->d_wgap = d;
                if (n_tb < 508) {
                    tb_char_t *ch = &tb_buf[n_tb++];
                    memset(ch, 0, sizeof(*ch));
                    ch->ch = (unsigned char)g_tr.ch[node];
                    ch->start = s; ch->end = s; ch->speed_k = bk; ch->d_wgap = d;
                }
                tt = s; kind = 2; bn = node;
            } else if (kind == 2) {
                int d = c->bpA[((size_t)bb * K + bk) * N_STRIDE + bn];
                if (d <= 0 || tt - d < c->dp_start_t) break;
                if (n_tb > 0 && tb_buf[n_tb - 1].ch != ' ') {
                    tb_char_t *ch = &tb_buf[n_tb - 1];
                    int ridx = (int)((tt > 0 ? tt - 1 : 0) & HRING_MASK);
                    coh_params_t cp_tb;
                    fill_coh_params(&cp_tb, c->a_ring[ridx], c->hs_ring[ridx] ? COH_FADE_RHO : 0.0, c->hs_ring[ridx], d);
                    double lr_seg = coh_seg_llr_ring(
                        tt - d, tt, c->Cr, c->Ci, c->P_ring, &cp_tb);
                    ch->mark_llr += lr_seg;
                    ch->mark_n += d;
                    ch->start = tt - d;
                    if (g_tr.is_dash[bn]) {
                        if (ch->n_dahs < 8) ch->dahs[ch->n_dahs++] = d;
                    } else {
                        if (ch->n_dits < 8) ch->dits[ch->n_dits++] = d;
                    }
                }
                int pp = g_tr.parent[bn];
                if (pp == 0) {
                    uint8_t code = c->bpSrc[((size_t)bb * K + bk) * 2 + (bn == g_tr.root_e ? 0 : 1)];
                    bk = code / 2;
                    if (bk < 0 || bk >= K) break;
                    kind = (code & 1) ? 1 : 0;
                    bn = 0;
                } else {
                    kind = 3; bn = pp;
                }
                tt -= d;
            } else {
                int d = c->bpG[((size_t)bb * K + bk) * N_STRIDE + bn];
                if (d <= 0 || tt - d < c->dp_start_t) break;
                if (n_tb > 0 && tb_buf[n_tb - 1].ch != ' ') {
                    tb_char_t *ch = &tb_buf[n_tb - 1];
                    if (ch->n_egaps < 8) ch->egaps[ch->n_egaps++] = d;
                }
                tt -= d; kind = 2;
            }
        }

        /* Speed-adaptive commit lag: 1.5 s at >= 16 WPM, scales up to 1.8 s (~12 dits)
         * for very slow 8-12 WPM CW without dragging words across 30 s drain boundaries. */
        double u_ref = (c->wpm_ema > 0.0) ? (1.2 / c->wpm_ema * (double)RATE) : g_units[bk];
        int64_t lag = (int64_t)llround(12.0 * u_ref);
        if (lag < LAG_TICKS) lag = LAG_TICKS;
        if (lag > 360) lag = 360;
        int64_t frontier = t_now - lag;
        if (frontier < c->last_commit_t) frontier = c->last_commit_t;
        if (frontier < 0) frontier = 0;
        /* Word breaks for the letters about to commit, weighed with the look-ahead letters behind them */
        char seg_w[SEG_MAX];
        double seg_lo[SEG_MAX];
        uint8_t seg_brk[SEG_MAX];
        int seg_n = c->cur_wlen < SEG_MAX / 2 ? c->cur_wlen : 0, seg_pos;
        memcpy(seg_w, c->cur_word, (size_t)seg_n);
        seg_pos = seg_n;
        {
            int64_t prev_end = (seg_n > 0) ? c->cur_s1 : -1;
            for (int idx = n_tb - 1; idx >= 0 && seg_n < SEG_MAX; idx--) {
                tb_char_t *ch = &tb_buf[idx];
                if (ch->ch == ' ' || ch->end <= c->last_end) continue;
                double lo = 20.0;
                if (prev_end >= 0 && ch->start - prev_end <= GAP_RESET_TICKS) {
                    lo = (ch->start > prev_end)
                       ? gap_model_log_odds(&c->gapm, (double)(ch->start - prev_end) / g_units[ch->speed_k]) : -20.0;
                }
                seg_w[seg_n] = (char)ch->ch;
                seg_lo[seg_n++] = lo;
                prev_end = ch->end;
            }
        }
        seg_words(seg_w, seg_lo, seg_n, seg_pos, seg_brk);
        for (int idx = n_tb - 1; idx >= 0; idx--) {
            tb_char_t *ch = &tb_buf[idx];
            if (ch->end <= c->last_end || ch->end > frontier) continue;

            if (ch->ch == ' ') {
                c->last_end = ch->end;
                continue;
            }
            int seg_break = (seg_pos < seg_n && seg_brk[seg_pos++]);

            double mpow = 0.0;
            if (ch->end > ch->start && ch->start >= t_now - HRING + 4) {
                double sp = 0.0;
                for (int64_t q = ch->start; q < ch->end; q++) {
                    double yq = c->yp_ring[q & HRING_MASK];
                    sp += yq * yq;
                }
                mpow = (sp / (double)(ch->end - ch->start)) * (double)fmax(1, ch->mark_n);
            }

            double u_k = g_units[ch->speed_k];
            int64_t gap_before = (c->prev_end_committed >= 0) ? (ch->start - c->prev_end_committed) : 0;
            double m_rate = (ch->mark_n > 0) ? (ch->mark_llr / (double)ch->mark_n) : 0.0;
            double w_seg = clipd((m_rate - 1.5) / 3.0, 0.0, 1.0);

            if (ch->mark_n > 0) {
                fist_check_over(&c->fist, mpow / (double)ch->mark_n, gap_before, u_k);
            }
            if (c->prev_end_committed >= 0 && gap_before > GAP_RESET_TICKS) {
                if (c->cur_wlen > 0) flush_word(c);
                gap_model_reset(&c->gapm);
                fist_sync_gaps(&c->fist, &c->gapm);
            } else if (c->prev_end_committed >= 0 && ch->mark_n > 0) {
                gap_model_observe(&c->gapm, gap_before, u_k, w_seg, ch->start);
                fist_sync_gaps(&c->fist, &c->gapm);
            }

            if (seg_break) flush_word(c);

            if (c->cur_wlen == 0) c->cur_s0 = ch->start;
            c->cur_s1 = ch->end;
            if (c->cur_wlen < (int)sizeof(c->cur_word) - 1) {
                c->cur_word[c->cur_wlen++] = (char)ch->ch;
                c->cur_mllr += ch->mark_llr;
                c->cur_mpow += mpow;
                c->cur_mn += ch->mark_n;
                c->cur_wpm_sum += g_speeds[ch->speed_k];
            }

            /* Bayesian shrinkage mark-fist update (gaps handled by gap_model_t above) */
            if (ch->mark_n > 0 && w_seg > 0.05) {
                int npairs = ch->n_dits < ch->n_egaps ? ch->n_dits : ch->n_egaps;
                for (int m = 0; m < npairs; m++) {
                    double dd = (double)ch->dits[m], dg = (double)ch->egaps[m];
                    double period = (dd + dg) / (2.0 * u_k);
                    if (period >= 0.65 && period <= 1.45) {
                        double dw_obs = clipd((dd - dg) / (2.0 * u_k), -0.40, 0.40);
                        c->fist.dw_w += w_seg; c->fist.dw_m += w_seg * dw_obs;
                    }
                }
                if (npairs == 0 && ch->n_egaps > 0) {
                    for (int m = 0; m < ch->n_egaps; m++) {
                        double dw_obs = clipd(1.0 - (double)ch->egaps[m] / u_k, -0.35, 0.35);
                        c->fist.dw_w += 0.35 * w_seg; c->fist.dw_m += 0.35 * w_seg * dw_obs;
                    }
                }
                for (int m = 0; m < ch->n_dahs; m++) {
                    double rd_obs = clipd((double)ch->dahs[m] / u_k - c->fist.dw, 2.0, 4.6);
                    c->fist.rd_w += w_seg; c->fist.rd_m += w_seg * rd_obs;
                }
                for (int m = 0; m < ch->n_egaps; m++)      /* the sender's element-gap spread */
                    gap_model_observe_egap(&c->gapm, ch->egaps[m], u_k);
            }
            c->prev_end_committed = ch->end;
            c->last_end = ch->end;
        }
        if (seg_pos > 0 && seg_pos < seg_n && seg_brk[seg_pos]) flush_word(c);   /* a break before the next letter */
        /* Flush a word left open when the sender stops (idle R silence past the Bayesian boundary,
         * or QRN-safe fallback). */
        if (c->cur_wlen > 0) {
            double u_cur = (c->cur_wpm_sum > 0.0)
                         ? (240.0 / (c->cur_wpm_sum / (double)c->cur_wlen))
                         : u_ref;
            int64_t next_start = -1;
            for (int idx = n_tb - 1; idx >= 0; idx--) {
                tb_char_t *ch = &tb_buf[idx];
                if (ch->ch == ' ' || ch->end <= frontier) continue;
                if (ch->start >= c->cur_s1) {
                    next_start = ch->start;
                    break;
                }
            }
            int64_t bnd_t = (int64_t)llround(c->gapm.bnd_u * u_cur);
            if (bnd_t < 10) bnd_t = 10;
            int64_t fallback_t = bnd_t + 300;
            if (fallback_t < 3 * RATE) fallback_t = 3 * RATE;
            if (fallback_t > 6 * RATE) fallback_t = 6 * RATE;

            if (next_start < 0 && ((kind_now == 0 && t_now - c->cur_s1 >= bnd_t)
                                   || (frontier - c->cur_s1 >= fallback_t))) {
                flush_word(c);
            }
        }
        if (frontier > c->last_commit_t) c->last_commit_t = frontier;
    }
}

int sg_itila3_take_word(void *p, char *word, int max, double *t0, double *t1, float *bf, float *snr) {
    Itila3Chan *c = (Itila3Chan *)p;
    if (!c || max <= 1 || c->olen <= 0 || c->nlev <= 0) return 0;
    int wl = 0;
    while (wl < c->olen && c->out[wl] != ' ') wl++;
    int n = wl < max - 1 ? wl : max - 1;
    memcpy(word, c->out, (size_t)n);
    word[n] = '\0';
    *t0 = c->wmeta[0].t0;
    *t1 = c->wmeta[0].t1;
    *bf = c->wmeta[0].bf;
    *snr = c->wmeta[0].snr;
    int drop = wl < c->olen ? wl + 1 : wl;      /* the word and its space */
    c->olen -= drop;
    memmove(c->out, c->out + drop, (size_t)c->olen + 1);
    c->nlev--;
    memmove(c->wmeta, c->wmeta + 1, (size_t)c->nlev * sizeof c->wmeta[0]);
    return n;
}

int sg_itila3_tap_take(void *p, char *committed, int max_c, char *live, int max_l, int *wpm_out) {
    Itila3Chan *c = (Itila3Chan *)p;
    if (committed && max_c > 0) committed[0] = '\0';
    if (live && max_l > 0) live[0] = '\0';
    if (wpm_out) *wpm_out = 0;
    if (!c) return 0;

    int nc = 0;
    if (committed && max_c > 1 && c->tap_olen > 0) {
        int n = c->tap_olen < max_c - 1 ? c->tap_olen : max_c - 1;
        if (n < c->tap_olen) {
            while (n > 0 && c->tap_out[n - 1] != ' ') n--;
        }
        if (n > 0) {
            memcpy(committed, c->tap_out, (size_t)n);
            committed[n] = '\0';
            int rem = c->tap_olen - n;
            if (rem > 0) memmove(c->tap_out, c->tap_out + n, (size_t)rem + 1);
            else c->tap_out[0] = '\0';
            c->tap_olen = rem;
            while (n > 0 && committed[n - 1] == ' ') committed[--n] = '\0';
            nc = n;
        }
    }
    if (live && max_l > 1 && c->cur_wlen > 0) {
        int nl = c->cur_wlen < max_l - 1 ? c->cur_wlen : max_l - 1;
        memcpy(live, c->cur_word, (size_t)nl);
        live[nl] = '\0';
    }
    if (wpm_out) *wpm_out = (c->wpm_ema > 0.0) ? (int)llround(c->wpm_ema) : 0;
    return nc;
}

void sg_itila3_tap_reset(void *p) {
    Itila3Chan *c = (Itila3Chan *)p;
    if (!c) return;
    c->tap_olen = 0;
    c->tap_out[0] = '\0';
}

int sg_itila3_wpm(void *p) {
    Itila3Chan *c = (Itila3Chan *)p;
    return (c && c->wpm_ema > 0.0) ? (int)llround(c->wpm_ema) : 0;
}
