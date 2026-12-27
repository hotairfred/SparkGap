/*
 * itila3_scanner.c: Isolated band scanner for SparkGap's itila3 streaming coherent Bayesian
 * CW decoder (selected with cw_decoder: "itila3", built as libitila3_scanner.so).
 * Keeps itila2_scanner.c completely untouched and carries no itila2/DeepCW envelope or
 * callback debt.
 *
 * Pipeline per feed:
 *   IQ -> Blackman CFAR FFT scan (a new peak is listened to before it spawns, 75 Hz cluster, strongest-peak SNR,
 *         working capacity eviction, RTTY exclusion zones)
 *      -> shared overlap-save FFT stage 1 (to 12 kHz complex, 1 s pre-roll)
 *      -> single-path stage 2 FIR + wide Kaiser channel filter (12 kHz -> 2 kHz complex)
 *      -> 10:1 coherent block average (2 kHz -> 200 Hz complex) -> sg_itila3_push()
 *      -> OpenMP parallel sg_itila3_step() in itila_sc_decode_ready()
 *      -> direct zero-overhead UI signal tap via itila_sc_tap_open/take/close
 */

#include "itila_scanner.h"
#include "sg_itila3.h"
#include <stdio.h>
#include <math.h>
#include <pthread.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

/* ---- compile-time limits ---- */
#define SC_MAX_BINS   512
#define SC_DEC1       16      /* max stage-1 decimation: 192 kHz -> 12 kHz (8 at 96k, 4 at 48k) */
#define SC_DEC2       6       /* 12 kHz -> 2 kHz (FIR stage 2) */
#define SC_DEC3       10      /* 2 kHz -> 200 Hz (coherent 10:1 block average) */
#define SC_ENV_CAP    15000   /* 75 s at 200 Hz (window cadence counter ceiling) */

/* A peak is a candidate first: the scans after it are listened to for keyed Morse (cand_listen), and a bin opens
 * once that is likely; still in doubt at SC_LISTEN_S, it does not. */
#define SC_MAX_CANDIDATES      512
#define SC_CAND_HITS_REQUIRED  3      /* peaks; a spot turned away with fewer is not shut: a blip */
#define SC_LISTEN_S            2.0
#define SC_LISTEN_MIN_S        1.0    /* none is turned away sooner: a slow dah is a carrier until it ends */
#define SC_CAND_WAIT_S         0.6    /* once let in, for a peak, from its last: a word gap at 15 WPM */
#define SC_OPEN_ODDS           3.0    /* log odds of Morse: opens at 20 to 1, */
#define SC_AWAY_ODDS         (-4.6)   /* is turned away at 1 to 100 */
#define SC_KEY_DB              6.5    /* key down: this far over the noise beside it, */
#define SC_KEY_DROP_DB         8.0    /* and not this far under its own level */
#define SC_CAND_CLUSTER_HZ     75.0
#define SC_CAND_AVG_HZ         25.0
/* The tail of a strong bin's dit smears into peaks beside it (W1AW 12-24: bins 80-113 Hz off, junk): no spawn hit
 * within SC_SKIRT_HZ of a bin SC_SKIRT_DB stronger, its strength held and let fall SC_SKIRT_FALL_DB a scan. */
#define SC_SKIRT_HZ            150.0
#define SC_SKIRT_DB            20.0
#define SC_SKIRT_FALL_DB       1.0

#include "itila_fir_coeffs.h"

#if defined(__GNUC__) && !defined(__clang__) && defined(__x86_64__) && __GNUC__ >= 12
#define HOT_CLONES __attribute__((target_clones("arch=x86-64-v3", "default")))
#else
#define HOT_CLONES
#endif

/* Channel filter on the 200 Hz complex path at 2 kHz: firwin(93, 110, window=('kaiser', 5.65326), fs=2000).
 * Flat to +-75 Hz, -3 dB at +-100 Hz, -60 dB by +-150 Hz. */
#define SC_WIDE_LEN 93
static const double WIDE_TAPS[SC_WIDE_LEN] = {
    -2.642351154647633e-05, 3.098960963239555e-05, 1.281421043742315e-04, 2.594227398493466e-04,
    4.080655646582045e-04, 5.461286314294562e-04, 6.369604587657394e-04, 6.402932382826449e-04,
    5.195909279798357e-04, 2.507355662392715e-04, -1.693426246577815e-04, -7.157910271436799e-04,
    -1.332458233331290e-03, -1.933480514483820e-03, -2.410694161648160e-03, -2.646862085936297e-03,
    -2.533666092035861e-03, -1.992373188482555e-03, -9.942162026149192e-04, 4.229867858911401e-04,
    2.145470597928983e-03, 3.984362533841939e-03, 5.688547732248054e-03, 6.969799342689818e-03,
    7.538551418113782e-03, 7.146813461549591e-03, 5.633120258669281e-03, 2.963360758564164e-03,
    -7.389385147209261e-04, -5.178657316523528e-03, -9.895677551561193e-03, -1.429391917436351e-02,
    -1.769185150052840e-02, -1.939051011648550e-02, -1.875230757381975e-02, -1.528185696095847e-02,
    -8.698973619144608e-03, 1.005798167885363e-03, 1.354131147702408e-02, 2.831712631179540e-02,
    4.447800478857074e-02, 6.096961561725402e-02, 7.662955317128239e-02, 9.029444149769780e-02,
    1.009116036435528e-01, 1.076428647172937e-01, 1.099486776938451e-01, 1.076428647172937e-01,
    1.009116036435528e-01, 9.029444149769780e-02, 7.662955317128239e-02, 6.096961561725402e-02,
    4.447800478857074e-02, 2.831712631179540e-02, 1.354131147702408e-02, 1.005798167885363e-03,
    -8.698973619144608e-03, -1.528185696095847e-02, -1.875230757381975e-02, -1.939051011648550e-02,
    -1.769185150052840e-02, -1.429391917436351e-02, -9.895677551561193e-03, -5.178657316523528e-03,
    -7.389385147209261e-04, 2.963360758564164e-03, 5.633120258669281e-03, 7.146813461549591e-03,
    7.538551418113782e-03, 6.969799342689818e-03, 5.688547732248054e-03, 3.984362533841939e-03,
    2.145470597928983e-03, 4.229867858911401e-04, -9.942162026149192e-04, -1.992373188482555e-03,
    -2.533666092035861e-03, -2.646862085936297e-03, -2.410694161648160e-03, -1.933480514483820e-03,
    -1.332458233331290e-03, -7.157910271436799e-04, -1.693426246577815e-04, 2.507355662392715e-04,
    5.195909279798357e-04, 6.402932382826449e-04, 6.369604587657394e-04, 5.461286314294562e-04,
    4.080655646582045e-04, 2.594227398493466e-04, 1.281421043742315e-04, 3.098960963239555e-05,
    -2.642351154647633e-05
};
#define SC_PREROLL_SEC 1.0   /* IQ replayed into a new bin */
#define SC_MAX_EXCL    64    /* exclusion zones (RTTY tones) at once */
#define SC_MAX_THREADS 16    /* itila_sc_set_threads cap */
#define SC_FOLD_FG     1000.0 /* folded mask: response table from -1 to +1 kHz */

/* Stage 1 to 12 kHz (fallback when ITILA_SC_FIR1=1): firwin(N, fc, window=('kaiser', beta), fs=rate). */
#define FIR1W_192K_LEN 32
static const double FIR1W_192K[32] = {
    2.722306640689562e-03, 4.627612510154580e-03, 7.153278408679127e-03, 1.031823517842259e-02,
    1.410480446587604e-02, 1.845556456377926e-02, 2.327290075508940e-02, 2.842146224904661e-02,
    3.373351832399613e-02, 3.901696734361195e-02, 4.406552492746963e-02, 4.867042232044303e-02,
    5.263280110495639e-02, 5.577590986242678e-02, 5.795620068993096e-02, 5.907249065542795e-02,
    5.907249065542795e-02, 5.795620068993096e-02, 5.577590986242678e-02, 5.263280110495639e-02,
    4.867042232044303e-02, 4.406552492746963e-02, 3.901696734361195e-02, 3.373351832399613e-02,
    2.842146224904661e-02, 2.327290075508940e-02, 1.845556456377926e-02, 1.410480446587604e-02,
    1.031823517842259e-02, 7.153278408679127e-03, 4.627612510154580e-03, 2.722306640689562e-03
};
#define FIR1W_96K_LEN 17
static const double FIR1W_96K[17] = {
    4.548930590877632e-03, 1.251609591700054e-02, 2.526995175929027e-02, 4.240186942651408e-02,
    6.235816889092164e-02, 8.261251447677263e-02, 1.001325448708302e-01, 1.120342116062826e-01,
    1.162514249230209e-01, 1.120342116062826e-01, 1.001325448708302e-01, 8.261251447677263e-02,
    6.235816889092164e-02, 4.240186942651408e-02, 2.526995175929027e-02, 1.251609591700054e-02,
    4.548930590877632e-03
};
#define FIR1W_48K_LEN 9
static const double FIR1W_48K[9] = {
    2.494596132197499e-02, 6.950412953992999e-02, 1.278896623047664e-01, 1.784234141254429e-01,
    1.984736654157714e-01, 1.784234141254429e-01, 1.278896623047664e-01, 6.950412953992999e-02,
    2.494596132197499e-02
};
#define SC_FIR1_MAX FIR1W_192K_LEN

/* IEEE-754 finiteness test immune to -ffast-math / -ffinite-math-only. */
static inline int finite_bits(double x) {
    uint64_t u;
    memcpy(&u, &x, sizeof u);
    return (u & 0x7ff0000000000000ULL) != 0x7ff0000000000000ULL;
}

/* ---- FFT plan: precomputed bit reversal and twiddles, power of 2, forward ---- */
typedef struct { int n, odd; int *rev; double *wr, *wi; } FftPlan;

static int fft_plan_init(FftPlan *p, int n)
{
    p->n = n;
    p->rev = (int *)malloc((size_t)n * sizeof(int));
    p->wr = (double *)malloc((size_t)n * sizeof(double));
    p->wi = (double *)malloc((size_t)n * sizeof(double));
    if (!p->rev || !p->wr || !p->wi) return 0;
    int bits = 0;
    while ((1 << bits) < n) bits++;
    for (int i = 0; i < n; i++) {
        int r = 0;
        for (int b = 0; b < bits; b++) if (i & (1 << b)) r |= 1 << (bits - 1 - b);
        p->rev[i] = r;
    }
    p->odd = bits & 1;
    for (int len = 2; len <= n; len <<= 1) {
        int half = len >> 1, step = n / len;
        for (int k = 0; k < half; k++) {
            int j = k * step;
            p->wr[half - 1 + k] = cos(-2.0 * M_PI * j / n);
            p->wi[half - 1 + k] = sin(-2.0 * M_PI * j / n);
        }
    }
    return 1;
}

static void fft_plan_free(FftPlan *p)
{
    free(p->rev); free(p->wr); free(p->wi);
    p->rev = NULL; p->wr = p->wi = NULL;
}

HOT_CLONES static void fft_exec(const FftPlan *p, double *re, double *im)
{
    int n = p->n;
    for (int i = 0; i < n; i++) {
        int j = p->rev[i];
        if (i < j) {
            double t = re[i]; re[i] = re[j]; re[j] = t;
            t = im[i]; im[i] = im[j]; im[j] = t;
        }
    }
    int len = 2;
    if (p->odd) {
        double cr = p->wr[0], ci = p->wi[0];
        for (int i = 0; i < n; i += 2) {
            double vr = re[i+1], vi = im[i+1];
            double tr = vr*cr - vi*ci, ti = vr*ci + vi*cr;
            double ur = re[i], ui = im[i];
            re[i]   = ur + tr; im[i]   = ui + ti;
            re[i+1] = ur - tr; im[i+1] = ui - ti;
        }
        len = 4;
    }
    for (; len * 2 <= n; len <<= 2) {
        int m = len >> 1;
        const double *ar = p->wr + m - 1, *ai = p->wi + m - 1;
        const double *br = p->wr + len - 1, *bi = p->wi + len - 1;
        for (int i = 0; i < n; i += 2 * len) {
            double *r = re + i, *q = im + i;
            for (int k = 0; k < m; k++) {
                double cr = ar[k], ci = ai[k];
                double vr = r[k+m], vi = q[k+m];
                double tr = vr*cr - vi*ci, ti = vr*ci + vi*cr;
                double xar = r[k] + tr, xai = q[k] + ti, xbr = r[k] - tr, xbi = q[k] - ti;
                vr = r[k+3*m]; vi = q[k+3*m];
                tr = vr*cr - vi*ci; ti = vr*ci + vi*cr;
                double xcr = r[k+2*m] + tr, xci = q[k+2*m] + ti, xdr = r[k+2*m] - tr, xdi = q[k+2*m] - ti;
                cr = br[k]; ci = bi[k];
                tr = xcr*cr - xci*ci; ti = xcr*ci + xci*cr;
                r[k]     = xar + tr; q[k]     = xai + ti;
                r[k+2*m] = xar - tr; q[k+2*m] = xai - ti;
                cr = br[k+m]; ci = bi[k+m];
                tr = xdr*cr - xdi*ci; ti = xdr*ci + xdi*cr;
                r[k+m]   = xbr + tr; q[k+m]   = xbi + ti;
                r[k+3*m] = xbr - tr; q[k+3*m] = xbi - ti;
            }
        }
    }
}

static void fft3_exec(const struct ItilaSc *sc, double *re, double *im);
static int  front_init(struct ItilaSc *sc, int fold);
static void front_free(struct ItilaSc *sc);

/* ---- per-bin state (single coherent 200 Hz complex path, no dual envelope buffers) ---- */
#define SC_IDLE_S   60       /* a bin closes this long after its last word that is not junk */
#define SC_JUNK_ODDS  (-4.6f)  /* and at once when its copy is junk by 100 to 1 (sg_itila3.c morse_odds) */
#define SC_JUNK_S     15       /* its spot then stays closed this long... */
#define SC_JUNK_DB    6.0      /* ...unless a peak comes this much stronger */
#define SC_JUNK_SPOTS 256
#define SC_DUP_RING 128
#define SC_GUARDS   4
#define SC_GUARD_HZ 35.0
#define SC_GUARD_S  600      /* a guard ends; the pair is judged again if it reopens */
typedef struct { double t0, t1; float bf, tone_hz; } DupWord;
typedef struct {
    double f_hz;
    int    active;
    double c_phase, s_phase;           /* residual NCO oscillator state */

    /* FIR stage 1 (fallback when ITILA_SC_FIR1=1): to 12 kHz complex I/Q */
    double dl1_i[2*SC_FIR1_MAX];
    double dl1_q[2*SC_FIR1_MAX];
    int    dl1_count;

    /* FIR stage 2: 12 kHz -> 2 kHz complex I/Q (wide path only, float32) */
    float  dl2_200i[2*FIR_S2_200_LEN];
    float  dl2_200q[2*FIR_S2_200_LEN];
    int    dl2_count;

    /* Wide channel filter at 2 kHz (+-100 Hz, -60 dB at +-150 Hz) */
    float  dlw_i[2*SC_WIDE_LEN];
    float  dlw_q[2*SC_WIDE_LEN];
    int    dlw_count;

    int    need_preroll;
    int64_t start_in;

    /* 2 kHz -> 200 Hz coherent block accumulator into sg_itila3 */
    void   *it3;
    double  it3_i, it3_q;
    int     it3_n;
    int64_t it3_ticks, it3_base;       /* 200 Hz ticks pushed; those before its decoder's last restart */

    /* 200 Hz tick counter for window cadence and diagnostics */
    int     env_n;
    int64_t created_sample;            /* 12 kHz units */
    int64_t last_evidence;
    int64_t last_text;                 /* when it opened or last printed a word that is not junk */
    float   odds;                      /* log odds that its copy is Morse */
    int64_t last_peak;                 /* 12 kHz units: a scan last found a peak on this bin */
    double  snr_db;
    double  hot_pow;                   /* its peaks' power held, dB: SC_SKIRT_FALL_DB less each scan */
    double  top_pow;                   /* the same, falling 1 dB a second */
    int     in_decode;                 /* set while sg_itila3_step runs off sc->lock */
    /* two decoders on one station (dup_check) */
    double  born_s;
    DupWord dw[SC_DUP_RING];           /* its last words, on the scanner's clock */
    int64_t dw_n;
    double  tone_hz;                   /* its decoder's tone, Hz from f_hz */
    int     tone_ok;
    double  guard_hz[SC_GUARDS];       /* decoders closed beside it: not reopened while it keys */
    int64_t guard_until[SC_GUARDS];    /* 12 kHz units */
    int     guard_n;
    int64_t own_scan;                  /* last scan with a peak on its tone */
} ScBin;

/* ---- a candidate for a bin ---- */
typedef struct {
    double  f_hz;
    double  f_first, f_sum;
    int     n_avg;
    int     hits;
    int64_t last_seen_scan;
    int     in_use;
    int     let_in;                    /* a bin opens at its next peak */
    /* what the scans since its first peak show (cand_listen) */
    int     k, age;                    /* its FFT bin; scans */
    int     on, runs;                  /* key down now; times it went down */
    int     n[4];                      /* scans down->down, down->up, up->down, up->up */
    int     m;                         /* pairs of scans in cre, cim */
    double  top_pow, snr_on;           /* strongest peak, dB; level while down, dB over noise */
    double  pre, pim, cre, cim;        /* last key-down scan's bin; sum of the phase steps, unit length */
    double  run_snr, run_f, last_f;    /* this run's best scan and its frequency, and the last run's, Hz from bin k */
    int     has_last;
    double  ll_freq;
} ScCand;

/* ---- scanner ---- */
struct ItilaSc {
    int    sample_rate;
    int    dec1;
    const double *fir1;
    int    fir1_len;
    double center_hz;
    int    max_bins;
    int    paused;
    double min_snr;
    int    window_samples;
    int    energy_win;
    double grid_hz;
    double band_min_hz;
    double band_max_hz;
    float  s2_200f[FIR_S2_200_LEN];
    float  widef[SC_WIDE_LEN];

    /* Pre-roll ring (used when ITILA_SC_FIR1=1) */
    double *pre_i, *pre_q;
    int     pre_len, pre_n, pre_w;
    double *lin_i, *lin_q;
    int     lin_n;
    int     preroll_pending;

    /* Shared FFT front end (stage 1 overlap-save: 1 forward FFT per block, 1 small IFFT per bin) */
    int     fft_front;
    int     fold;
    int     fN, fNd, fP, fL;
    int     fR, fM2, fP2;
    FftPlan plan_N, plan_Nd, plan_n3;
    double *fH;
    double *f3_wr, *f3_wi, *f3_re, *f3_im;
    double  fD, fG_step;
    int     fG_n, fJ;
    double *fG_re, *fG_im, *fE_re, *fE_im;
    double *blk_i, *blk_q;
    int     blk_n;
    int64_t blk_start;
    int64_t in_fed;
    int     ring_k, ring_w, ring_cnt;
    double **ring_re, **ring_im;
    int64_t *ring_a;
    double *scr_re[SC_MAX_THREADS], *scr_im[SC_MAX_THREADS];
    int     job_slot;
    int     drain_cursor;

    double iq_res_i[SC_DEC1];
    double iq_res_q[SC_DEC1];
    int    iq_res_n;
    int64_t fed;                       /* input samples since the start */
    int64_t total_samples;             /* 12 kHz units for eviction timing */

    double *scan_i, *scan_q;
    int     scan_n;
    FftPlan plan_scan;
    double *scan_win, *scan_re, *scan_im, *scan_psd;
    void   *scan_peaks;

    int    n_bins;
    ScBin  bins[SC_MAX_BINS];
    ScBin *mon;                        /* pinned UI tap channel when no active bin is within +-50 Hz */

    pthread_mutex_t lock;

    int     tap_on;
    double  tap_hz;

    /* Worker pool for process_bins (itila_sc_set_threads) */
    int      n_threads;
    int      dec_threads;              /* zero-spin pthread decode pool target count */
    pthread_t workers[SC_MAX_THREADS];
    struct ScWorker { struct ItilaSc *sc; int stripe; uint64_t seen; } worker_arg[SC_MAX_THREADS];
    pthread_mutex_t pool_lock;
    pthread_cond_t  pool_go;
    pthread_cond_t  pool_done;
    uint64_t pool_gen;
    int      pool_pending;
    int      pool_stop;

    /* Dedicated zero-spin pthread decode pool (replaces libgomp OpenMP spin-wait) */
    int      dp_threads;
    pthread_t dp_workers[SC_MAX_THREADS];
    struct ScDecWorker { struct ItilaSc *sc; uint64_t seen; } dp_arg[SC_MAX_THREADS];
    pthread_mutex_t dp_lock;
    pthread_cond_t  dp_go;
    pthread_cond_t  dp_done;
    uint64_t dp_gen;
    int      dp_pending;
    int      dp_stop;
    void   **dp_ch;
    int      dp_n;
    int      dp_next;
    const double *job_i, *job_q;
    int      job_n;
    uint64_t job_drops;

    /* Diagnostic counters */
    uint64_t env_drops;
    uint64_t bins_at_max;
    uint64_t spawn_gated;
    uint64_t spawn_promoted;

    /* Exclusion zones (RTTY tones) */
    struct { double lo_hz, hi_hz; int64_t until; } excl[SC_MAX_EXCL];
    uint64_t dup_closed;               /* second decoders on one station closed (dup_check) */
    struct { double f_hz, pow; int64_t until; } junk[SC_JUNK_SPOTS];   /* spots shut, newest over oldest */
    uint64_t junk_n;
    uint64_t junk_closed;
    uint64_t turned_away;              /* spots shut before a bin opened */
    uint64_t excl_released;
    uint64_t excl_blocked;

    /* Candidates being listened to */
    int64_t  scan_counter;
    ScCand   cand[SC_MAX_CANDIDATES];
};

static void bin_free_channel(ScBin *b)
{
    if (b->it3) {
        sg_itila3_free(b->it3);
        b->it3 = NULL;
    }
}

/* ---- peak detection & bin management ---- */
typedef struct { double power; double f_hz; double snr; double f_exact; } ScPeak;

static int cmp_peak_desc(const void *a, const void *b)
{
    double pa = ((const ScPeak *)a)->power;
    double pb = ((const ScPeak *)b)->power;
    return (pb > pa) ? 1 : (pb < pa) ? -1 : 0;
}

static int sc_excluded(const ItilaSc *sc, double f_hz)
{
    for (int i = 0; i < SC_MAX_EXCL; i++) {
        if (sc->excl[i].until > sc->total_samples &&
            f_hz >= sc->excl[i].lo_hz && f_hz <= sc->excl[i].hi_hz)
            return 1;
    }
    return 0;
}

static double sc_front_s(const ItilaSc *sc);

/* The bin the LIVE pane reads (itila_sc_tap_take's pick), or NULL. */
static const ScBin *tap_bin(const ItilaSc *sc)
{
    const ScBin *hit = NULL;
    double best_df = 50.0;
    for (int i = 0; sc->tap_on && i < SC_MAX_BINS; i++) {
        const ScBin *b = &sc->bins[i];
        if (!b->active) continue;              /* a Clear leaves it without a decoder until the next block */
        double df = fabs(b->f_hz - sc->tap_hz);
        if (df <= best_df) { best_df = df; hit = b; }
    }
    return hit;
}

static void shut_spot(ItilaSc *sc, double f_hz, double pow)
{
    int j = (int)(sc->junk_n++ % SC_JUNK_SPOTS);
    sc->junk[j].f_hz  = f_hz;
    sc->junk[j].pow   = pow;
    sc->junk[j].until = sc->total_samples + (int64_t)SC_JUNK_S * (sc->sample_rate / sc->dec1);
}

static double log_add(double a, double b) { return fmax(a, b) + log1p(exp(-fabs(a - b))); }

static double log_i0(double x)
{
    if (x > 12.0) return x - 0.5 * log(2.0 * M_PI * x) + 1.0 / (8.0 * x);
    double t = x * x / 4.0, term = 1.0, sum = 1.0;
    for (int k = 1; k < 40; k++) { term *= t / ((double)k * k); sum += term; }
    return log(sum);
}

/* log likelihood of the key's scans when it goes up with chance up a scan, and down with chance down */
static double key_ll(const int *n, double up, double down)
{
    return n[0] * log(1.0 - up) + n[1] * log(up) + n[2] * log(down) + n[3] * log(1.0 - down);
}

/* FFT bin k over the median of six beside it, dB */
static double over_beside(const double *psd, int k, int N)
{
    static const int beside[6] = { -8, -6, -4, 4, 6, 8 };
    double v[6];
    for (int j = 0; j < 6; j++) {
        double x = psd[(k + beside[j] + N) % N];
        int q = j;
        for (; q > 0 && v[q-1] > x; q--) v[q] = v[q-1];
        v[q] = x;
    }
    return psd[k] - 0.5 * (v[2] + v[3]);
}

static void cand_start(ItilaSc *sc, ScCand *c, const ScPeak *p, const double *re, const double *im, const double *psd)
{
    int N = sc->energy_win;
    double bin_hz = (double)sc->sample_rate / N;
    int k = (int)lround((p->f_exact - sc->center_hz) / bin_hz);
    memset(c, 0, sizeof *c);
    c->f_hz    = p->f_hz;
    c->f_first = p->f_exact;
    c->in_use  = 1;
    c->k       = (k + N) % N;
    c->on      = c->runs = 1;
    c->top_pow = p->power;
    c->snr_on  = c->run_snr = over_beside(psd, c->k, N);   /* as cand_listen measures it */
    c->run_f   = p->f_exact - sc->center_hz - k * bin_hz;
    c->pre     = re[c->k];
    c->pim     = im[c->k];
}

/* One more scan of a candidate: the odds of keyed Morse against a lone burst, static crashes and a steady carrier,
 * from when the key is down, how its phase steps from scan to scan, and whether it comes back on one frequency. */
static void cand_listen(ItilaSc *sc, ScCand *c, const double *re, const double *im, const double *psd)
{
    int N = sc->energy_win, k = c->k;
    double snr = over_beside(psd, k, N);
    int on = snr >= SC_KEY_DB && snr >= c->snr_on - SC_KEY_DROP_DB;
    c->age++;
    c->n[c->on ? !on : 2 + !on]++;
    if (on) {
        c->snr_on = 0.85 * c->snr_on + 0.15 * snr;
        if (c->on) {
            double cr = re[k] * c->pre + im[k] * c->pim, ci = im[k] * c->pre - re[k] * c->pim, g = hypot(cr, ci);
            if (g > 0.0) { c->cre += cr / g; c->cim += ci / g; c->m++; }
        } else {
            c->runs++;
            c->run_snr = -1e9;
        }
        c->pre = re[k];
        c->pim = im[k];
        if (snr > c->run_snr) {
            double a = psd[(k - 1 + N) % N], d = psd[(k + 1) % N], z = a - 2.0 * psd[k] + d;
            c->run_snr = snr;
            c->run_f   = z != 0.0 ? 0.5 * (a - d) / z * sc->sample_rate / N : 0.0;   /* far off on a strong signal's skirt: it counts against it */
        }
    } else if (c->on) {
        double df = c->run_f - c->last_f;
        if (c->has_last) c->ll_freq += log(0.05 + 4.737 * exp(-df * df / 288.0));   /* 12 Hz, or anywhere in 150 */
        c->last_f   = c->run_f;
        c->has_last = 1;
    }
    c->on = on;

    double secs = (double)c->age * N / sc->sample_rate;
    if (c->runs < 2 && secs < SC_LISTEN_MIN_S) return;   /* too soon either way */
    double tone  = log_i0(1.6 * hypot(c->cre, c->cim)) - 0.5596 * c->m + c->ll_freq;   /* one tone, not noise */
    double morse = log(0.5) + log_add(key_ll(c->n, 0.15, 0.12), key_ll(c->n, 0.35, 0.28)) + tone;   /* slow, fast */
    double junk  = log_add(log_add(log(0.45) + key_ll(c->n, 0.50, 0.02),             /* a burst, then nothing */
                                   log(0.40) + key_ll(c->n, 0.35, 0.20)),            /* static crashes */
                           log(0.15) + key_ll(c->n, 0.015, 0.50) + tone);            /* a carrier */
    double odds = log(1.0 / 3.0) + morse - junk;
    if (odds >= SC_OPEN_ODDS && c->runs >= 2) {
        c->let_in = 1;
    } else if (secs >= SC_LISTEN_S || (secs >= SC_LISTEN_MIN_S && odds <= SC_AWAY_ODDS)) {
        c->in_use = 0;
        if (c->hits >= SC_CAND_HITS_REQUIRED) { shut_spot(sc, c->f_sum / c->n_avg, c->top_pow); sc->turned_away++; }
    }
}

HOT_CLONES static void run_scan(ItilaSc *sc, const double *seg_i, const double *seg_q)
{
    int N = sc->energy_win;
    double *re = sc->scan_re, *im = sc->scan_im, *psd = sc->scan_psd;

    for (int k = 0; k < N; k++) {
        re[k] = seg_i[k] * sc->scan_win[k];
        im[k] = seg_q[k] * sc->scan_win[k];
    }
    fft_exec(&sc->plan_scan, re, im);

    for (int k = 0; k < N; k++)
        psd[k] = 10.0 * log10(re[k]*re[k] + im[k]*im[k] + 1e-20);

    double bin_hz = (double)sc->sample_rate / N;

    /* CFAR local-maxima peak detection with early-out before median */
    ScPeak *peaks = (ScPeak *)sc->scan_peaks;
    int np = 0;
    const int guard = 3;
    const int window = 20;
    const int n_near = 2 * (window - guard);
    for (int k = 1; k < N - 1; k++) {
        if (psd[k] <= psd[k-1] || psd[k] <= psd[k+1]) continue;
        {
            int fail = 0, pass = 0;
            for (int j = k - window; j <= k + window; j++) {
                if (abs(j - k) <= guard) continue;
                int jj = j < 0 ? j + N : j >= N ? j - N : j;
                if (psd[k] <= psd[jj] + sc->min_snr) { if (++fail >= n_near - n_near / 2) break; }
                else if (++pass > n_near / 2) break;
            }
            if (fail >= n_near - n_near / 2) continue;
        }
        double local[64];
        int nl = 0;
        for (int j = k - window; j <= k + window && nl < 64; j++) {
            int jj = j < 0 ? j + N : j >= N ? j - N : j;
            if (abs(j - k) <= guard) continue;
            local[nl++] = psd[jj];
        }
        if (nl < 5) continue;
        int lo = 0, hi = nl - 1, kth = nl / 2;
        while (lo < hi) {
            double piv = local[(lo + hi) / 2];
            int a = lo, b = hi;
            while (a <= b) {
                while (local[a] < piv) a++;
                while (local[b] > piv) b--;
                if (a <= b) { double t = local[a]; local[a] = local[b]; local[b] = t; a++; b--; }
            }
            if (kth <= b) hi = b; else if (kth >= a) lo = a; else break;
        }
        double local_noise = local[kth];
        if (psd[k] <= local_noise + sc->min_snr) continue;
        double denom = psd[k-1] - 2.0*psd[k] + psd[k+1];
        double delta = (denom != 0.0) ? 0.5 * (psd[k-1] - psd[k+1]) / denom : 0.0;
        if (!finite_bits(delta)) delta = 0.0;
        double exact = (double)k + delta;
        if (exact >= N / 2) exact -= N;
        double f_abs = sc->center_hz + exact * bin_hz;
        if (f_abs < sc->band_min_hz || f_abs > sc->band_max_hz) continue;
        if (sc_excluded(sc, f_abs)) { sc->excl_blocked++; continue; }
        peaks[np].power   = psd[k];
        peaks[np].f_hz    = round(f_abs / sc->grid_hz) * sc->grid_hz;
        peaks[np].snr     = psd[k] - local_noise;
        peaks[np].f_exact = f_abs;
        np++;
    }
    qsort(peaks, (size_t)np, sizeof(ScPeak), cmp_peak_desc);

    /* Listen to each candidate; one let in and not heard again is dropped */
    sc->scan_counter++;
    int64_t expiry_cutoff = sc->scan_counter - (int64_t)(SC_CAND_WAIT_S * sc->sample_rate / N);
    for (int c = 0; c < SC_MAX_CANDIDATES; c++) {
        if (!sc->cand[c].in_use) continue;
        if (!sc->cand[c].let_in) cand_listen(sc, &sc->cand[c], re, im, psd);
        if (sc->cand[c].let_in && sc->cand[c].last_seen_scan < expiry_cutoff) sc->cand[c].in_use = 0;
    }

    /* Unconditional sweep of bins with no good word for SC_IDLE_S and none part copied, or excluded */
    int rate_12k = sc->sample_rate / sc->dec1;
    const ScBin *live = tap_bin(sc);       /* never closed under its listener */
    for (int b = 0; b < SC_MAX_BINS; b++) {
        sc->bins[b].hot_pow -= SC_SKIRT_FALL_DB;
        sc->bins[b].top_pow -= (double)N / sc->sample_rate;
        if (!sc->bins[b].active || sc->bins[b].in_decode) continue;
        int stale = &sc->bins[b] != live && sc->total_samples - sc->bins[b].last_text > SC_IDLE_S * rate_12k
                    && !sg_itila3_copying(sc->bins[b].it3) && sg_itila3_outlen(sc->bins[b].it3) <= 0;
        if (!stale && sc_excluded(sc, sc->bins[b].f_hz)) { stale = 1; sc->excl_released++; }
        if (stale) {
            bin_free_channel(&sc->bins[b]);
            sc->bins[b].active = 0;
            sc->n_bins--;
        }
    }

    /* Cluster (75 Hz, matching sg_itila3 +-75 Hz carrier search), keep strongest peak's SNR per bin */
    double cluster_hz = 75.0;
    unsigned char seen_scan[SC_MAX_BINS];
    memset(seen_scan, 0, sizeof(seen_scan));

    for (int b = 0; b < SC_MAX_BINS; b++) {
        ScBin *k = &sc->bins[b];
        if (!k->active || !k->guard_n) continue;
        for (int i = 0; i < np; i++)
            if (fabs(peaks[i].f_exact - k->f_hz - k->tone_hz) <= SC_GUARD_HZ) { k->own_scan = sc->scan_counter; break; }
    }

    for (int i = 0; i < np; i++) {
        double f_hz = peaks[i].f_hz;

        int found = 0;
        for (int b = 0; b < SC_MAX_BINS; b++) {
            if (sc->bins[b].active && fabs(sc->bins[b].f_hz - peaks[i].f_exact) <= cluster_hz) {
                /* peaks[] is descending by power: keep the strongest matching peak in this scan */
                if (!seen_scan[b]) {
                    sc->bins[b].snr_db = peaks[i].snr;
                    sc->bins[b].last_peak = sc->total_samples;
                    if (peaks[i].power > sc->bins[b].hot_pow) sc->bins[b].hot_pow = peaks[i].power;
                    if (peaks[i].power > sc->bins[b].top_pow) sc->bins[b].top_pow = peaks[i].power;
                    seen_scan[b] = 1;
                }
                found = 1;
                break;
            }
        }
        if (found) continue;
        if (sc->paused) continue;
        int skirt = 0;
        for (int b = 0; b < SC_MAX_BINS && !skirt; b++)
            skirt = sc->bins[b].active && sc->bins[b].hot_pow - peaks[i].power >= SC_SKIRT_DB
                    && fabs(sc->bins[b].f_hz - peaks[i].f_exact) <= SC_SKIRT_HZ;
        for (int b = 0; b < SC_MAX_BINS && !skirt; b++)
            for (int g = 0; g < sc->bins[b].guard_n && sc->bins[b].active && !skirt; g++)
                skirt = sc->scan_counter - sc->bins[b].own_scan <= 2 && sc->total_samples < sc->bins[b].guard_until[g]
                        && fabs(sc->bins[b].guard_hz[g] - peaks[i].f_exact) <= SC_GUARD_HZ;
        for (int j = 0; j < SC_JUNK_SPOTS && !skirt; j++)
            skirt = sc->total_samples < sc->junk[j].until && peaks[i].power < sc->junk[j].pow + SC_JUNK_DB
                    && fabs(sc->junk[j].f_hz - peaks[i].f_exact) <= SC_GUARD_HZ;
        if (skirt) continue;

        /* The candidate this peak belongs to, or a new one */
        int cand_idx = -1;
        for (int c = 0; c < SC_MAX_CANDIDATES; c++) {
            if (sc->cand[c].in_use && fabs(sc->cand[c].f_hz - f_hz) < SC_CAND_CLUSTER_HZ) {
                cand_idx = c;
                break;
            }
        }
        if (cand_idx < 0) {
            int64_t oldest_seen = sc->scan_counter + 1;
            int oldest_idx = -1;
            for (int c = 0; c < SC_MAX_CANDIDATES; c++) {
                if (!sc->cand[c].in_use) { cand_idx = c; break; }
                if (sc->cand[c].last_seen_scan < oldest_seen) {
                    oldest_seen = sc->cand[c].last_seen_scan;
                    oldest_idx = c;
                }
            }
            if (cand_idx < 0) cand_idx = oldest_idx;
            cand_start(sc, &sc->cand[cand_idx], &peaks[i], re, im, psd);
        }
        sc->cand[cand_idx].hits++;
        if (fabs(peaks[i].f_exact - sc->cand[cand_idx].f_first) <= SC_CAND_AVG_HZ) {
            sc->cand[cand_idx].f_sum += peaks[i].f_exact;
            sc->cand[cand_idx].n_avg++;
        }
        sc->cand[cand_idx].last_seen_scan = sc->scan_counter;
        if (peaks[i].power > sc->cand[cand_idx].top_pow) sc->cand[cand_idx].top_pow = peaks[i].power;
        if (!sc->cand[cand_idx].let_in) {
            sc->spawn_gated++;
            continue;
        }
        sc->cand[cand_idx].in_use = 0;
        sc->spawn_promoted++;

        /* Capacity eviction (PR B fix): when full, evict the oldest/weakest non-evidenced
         * bin (>=60 s old) that is weaker than the incoming peak so stronger new signals can spawn.
         * A bin with no peak for 10 s goes first, at any age, longest silent first: its snr_db is from its last peak. */
        if (sc->n_bins >= sc->max_bins) {
            int evicted = -1;
            double worst_snr = peaks[i].snr;
            int64_t oldest_age = 0, longest_quiet = 0;
            for (int b = 0; b < SC_MAX_BINS; b++) {
                if (!sc->bins[b].active || sc->bins[b].in_decode || &sc->bins[b] == live) continue;
                if (sc->bins[b].last_evidence != 0) continue;
                int64_t quiet = sc->total_samples - sc->bins[b].last_peak;
                if (quiet >= 10 * rate_12k) {
                    if (quiet > longest_quiet) { longest_quiet = quiet; evicted = b; }
                    continue;
                }
                int64_t age = sc->total_samples - sc->bins[b].created_sample;
                if (longest_quiet > 0 || age < 60 * rate_12k) continue;
                if (sc->bins[b].snr_db < worst_snr ||
                    (sc->bins[b].snr_db == worst_snr && age > oldest_age)) {
                    worst_snr = sc->bins[b].snr_db;
                    oldest_age = age;
                    evicted = b;
                }
            }
            if (evicted >= 0) {
                bin_free_channel(&sc->bins[evicted]);
                sc->bins[evicted].active = 0;
                sc->n_bins--;
            } else {
                continue;
            }
        }

        int slot = -1;
        for (int b = 0; b < SC_MAX_BINS; b++) {
            if (!sc->bins[b].active) { slot = b; break; }
        }
        if (slot < 0) continue;

        ScBin *bin = &sc->bins[slot];
        memset(bin, 0, sizeof(ScBin));
        bin->f_hz           = sc->cand[cand_idx].f_sum / sc->cand[cand_idx].n_avg;
        bin->created_sample = sc->total_samples;
        bin->last_text      = sc->total_samples;
        bin->born_s         = sc_front_s(sc);
        bin->active         = 1;
        bin->c_phase        = 1.0;
        bin->s_phase        = 0.0;
        bin->snr_db         = peaks[i].snr;
        bin->last_peak      = sc->total_samples;
        bin->hot_pow        = peaks[i].power;
        bin->top_pow        = peaks[i].power;
        bin->need_preroll   = 1;
        bin->start_in       = sc->in_fed - sc->pre_len;
        sc->preroll_pending = 1;
        sc->n_bins++;
        if ((uint64_t)sc->n_bins > sc->bins_at_max) sc->bins_at_max = (uint64_t)sc->n_bins;
    }
}

/* ---- FIR convolution helpers ---- */
static double fir_dot(const double *dl, int pos, const double *h, int len)
{
    const double *x = dl + pos + len;
    double acc = 0.0;
    for (int k = 0; k < len; k++) acc += x[-k] * h[k];
    return acc;
}

static float fir_dotf(const float *dl, int pos, const float *h, int len)
{
    const float *x = dl + pos + len;
    float acc = 0.0f;
    for (int k = 0; k < len; k++) acc += x[-k] * h[k];
    return acc;
}

/* Coherent 2 kHz -> 200 Hz (10:1 block average) straight into sg_itila3. */
static inline __attribute__((always_inline)) int bin_push_2k(ScBin *b, double s2_i, double s2_q)
{
    b->it3_i += s2_i;
    b->it3_q += s2_q;
    if (++b->it3_n < SC_DEC3) return 0;
    if (!b->it3) b->it3 = sg_itila3_new(200.0);
    sg_itila3_push(b->it3, (float)(b->it3_i * 0.1), (float)(b->it3_q * 0.1));
    b->it3_ticks++;
    b->it3_i = 0.0;
    b->it3_q = 0.0;
    b->it3_n = 0;
    if (b->env_n < SC_ENV_CAP) {
        b->env_n++;
        return 0;
    }
    return 1;
}

/* Stage 2 (12 kHz -> 2 kHz wide complex) + Kaiser wide channel filter -> 200 Hz sg_itila3. */
HOT_CLONES static int bin_push_12k(const ItilaSc *sc, ScBin *b, double s1_i, double s1_q)
{
    int pos2 = b->dl2_count % FIR_S2_200_LEN;
    b->dl2_200i[pos2] = b->dl2_200i[pos2 + FIR_S2_200_LEN] = (float)s1_i;
    b->dl2_200q[pos2] = b->dl2_200q[pos2 + FIR_S2_200_LEN] = (float)s1_q;
    if (++b->dl2_count == FIR_S2_200_LEN * SC_DEC2) b->dl2_count = 0;
    if (b->dl2_count % SC_DEC2 != 0) return 0;

    float s2_i = fir_dotf(b->dl2_200i, pos2, sc->s2_200f, FIR_S2_200_LEN);
    float s2_q = fir_dotf(b->dl2_200q, pos2, sc->s2_200f, FIR_S2_200_LEN);

    int pw = b->dlw_count;
    b->dlw_i[pw] = b->dlw_i[pw + SC_WIDE_LEN] = s2_i;
    b->dlw_q[pw] = b->dlw_q[pw + SC_WIDE_LEN] = s2_q;
    if (++b->dlw_count == SC_WIDE_LEN) b->dlw_count = 0;
    double w_i = (double)fir_dotf(b->dlw_i, pw, sc->widef, SC_WIDE_LEN);
    double w_q = (double)fir_dotf(b->dlw_q, pw, sc->widef, SC_WIDE_LEN);
    return bin_push_2k(b, w_i, w_q);
}

/* Per-bin direct mix + FIR1 (fallback when ITILA_SC_FIR1=1) */
HOT_CLONES static int process_bin(ItilaSc *sc, ScBin *b, const double *i_full, const double *q_full, int n)
{
    int drops = 0;
    double off    = b->f_hz - sc->center_hz;
    double step   = -2.0 * M_PI * off / sc->sample_rate;
    double c_step = cos(step);
    double s_step = sin(step);
    double cp = b->c_phase, sp = b->s_phase;

    for (int t = 0; t < n; t++) {
        double ii = i_full[t], qi = q_full[t];
        double mixed_i = ii*cp - qi*sp;
        double mixed_q = ii*sp + qi*cp;
        double cn = cp*c_step - sp*s_step;
        sp = sp*c_step + cp*s_step; cp = cn;

        int pos1 = b->dl1_count % sc->fir1_len;
        b->dl1_i[pos1] = b->dl1_i[pos1 + sc->fir1_len] = mixed_i;
        b->dl1_q[pos1] = b->dl1_q[pos1 + sc->fir1_len] = mixed_q;
        if (++b->dl1_count == sc->fir1_len * sc->dec1) b->dl1_count = 0;
        if (b->dl1_count % sc->dec1 != 0) continue;

        double s1_i = fir_dot(b->dl1_i, pos1, sc->fir1, sc->fir1_len);
        double s1_q = fir_dot(b->dl1_q, pos1, sc->fir1, sc->fir1_len);
        drops += bin_push_12k(sc, b, s1_i, s1_q);
    }

    double norm = 1.0 / sqrt(cp*cp + sp*sp);
    b->c_phase = cp * norm;
    b->s_phase = sp * norm;
    return drops;
}

/* Stage 1 from the shared overlap-save FFT: one block of a bin -> 12 kHz complex. */
HOT_CLONES static int process_bin_fft(ItilaSc *sc, ScBin *b, int slot, double *yr, double *yi)
{
    const double *xr = sc->ring_re[slot], *xi = sc->ring_im[slot];
    int N = sc->fN, Nd = sc->fNd;
    double df  = (double)sc->sample_rate / N;
    double off = b->f_hz - sc->center_hz;
    long k0 = lround(off / df);
    double r = off - k0 * df;
    long base = (k0 % N + N) % N;   /* (k0 + mm) mod N without a division per sample; |mm| < N */
    for (int m = 0; m < Nd; m++) {
        long mm = m < Nd / 2 ? m : m - Nd;
        long src = base + mm;
        if (src >= N) src -= N;
        else if (src < 0) src += N;
        yr[m] =  xr[src] * sc->fH[m];
        yi[m] = -xi[src] * sc->fH[m];
    }
    fft_exec(&sc->plan_Nd, yr, yi);
    long ph = (long)(((int64_t)k0 % N * (sc->ring_a[slot] % N)) % N);
    double th = -2.0 * M_PI * (double)ph / N;
    double pc = cos(th) / N, ps = sin(th) / N;
    double step = -2.0 * M_PI * r * sc->dec1 / sc->sample_rate;
    double c_step = cos(step), s_step = sin(step);
    double cp = b->c_phase, sp = b->s_phase;
    int drops = 0;
    int t0 = sc->fP / sc->dec1 / 2, t1 = Nd - t0;
    int64_t first = sc->ring_a[slot] + (int64_t)t0 * sc->dec1;
    if (first < b->start_in) {
        int64_t skip = (b->start_in - first + sc->dec1 - 1) / sc->dec1;
        t0 = skip >= t1 - t0 ? t1 : t0 + (int)skip;
    }
    for (int t = t0; t < t1; t++) {
        double zr = yr[t], zi = -yi[t];
        double ar = zr*pc - zi*ps, ai = zr*ps + zi*pc;
        double s1_i = ar*cp - ai*sp, s1_q = ar*sp + ai*cp;
        double cn = cp*c_step - sp*s_step;
        sp = sp*c_step + cp*s_step; cp = cn;
        drops += bin_push_12k(sc, b, s1_i, s1_q);
    }
    double norm = 1.0 / sqrt(cp*cp + sp*sp);
    b->c_phase = cp * norm;
    b->s_phase = sp * norm;
    return drops;
}

/* Folded mask (itila2_fold_mask): stage 2 (12 kHz -> 2 kHz) and WIDE_TAPS folded into the FFT mask,
 * one 512-pt inverse FFT straight to 2 kHz per bin, bypassing per-bin FIR_S2_200 and WIDE_TAPS. */
HOT_CLONES static int process_bin_fold(ItilaSc *sc, ScBin *b, int slot, double *yr, double *yi)
{
    const double *xr = sc->ring_re[slot], *xi = sc->ring_im[slot];
    int N = sc->fN, M = sc->fM2;
    double df  = (double)sc->sample_rate / N;
    double off = b->f_hz - sc->center_hz;
    long k0 = lround(off / df);
    double sh = off - k0 * df;
    long base = (k0 % N + N) % N;

    memset(yr, 0, (size_t)M * sizeof(double));
    memset(yi, 0, (size_t)M * sizeof(double));
    int J = sc->fJ;
    const double *Gr = sc->fG_re, *Gi = sc->fG_im;
    const double *Er = sc->fE_re + J, *Ei = sc->fE_im + J;
    double cs = cos(2.0 * M_PI * sh * sc->fD), sn = sin(2.0 * M_PI * sh * sc->fD);
    double g0 = (-J * df - sh + SC_FOLD_FG) / sc->fG_step, gs = df / sc->fG_step;
    for (int mm = -J; mm <= J; mm++) {
        long src = base + mm;
        if (src < 0) src += N; else if (src >= N) src -= N;
        double fq = g0 + (mm + J) * gs;
        int gi = (int)fq;
        double a = fq - gi;
        double gr = Gr[gi] + a * (Gr[gi + 1] - Gr[gi]), gim = Gi[gi] + a * (Gi[gi + 1] - Gi[gi]);
        double hr = gr * Er[mm] - gim * Ei[mm], hi = gr * Ei[mm] + gim * Er[mm];
        double qr = hr * cs - hi * sn, qi = hr * sn + hi * cs;
        int m = mm < 0 ? mm + M : mm;
        yr[m] =   xr[src] * qr - xi[src] * qi;
        yi[m] = -(xr[src] * qi + xi[src] * qr);
    }
    fft_exec(&sc->plan_Nd, yr, yi);

    long ph = (long)(((int64_t)k0 % N * (sc->ring_a[slot] % N)) % N);
    double th = -2.0 * M_PI * (double)ph / N;
    double pc = cos(th) / N, ps = sin(th) / N;
    double step = -2.0 * M_PI * sh * sc->fR / sc->sample_rate;
    double c_step = cos(step), s_step = sin(step);
    double cp = b->c_phase, sp = b->s_phase;
    int drops = 0;
    int t0 = sc->fP2, t1 = M;
    int64_t first = sc->ring_a[slot] + (int64_t)t0 * sc->fR;
    if (first < b->start_in) {
        int64_t skip = (b->start_in - first + sc->fR - 1) / sc->fR;
        t0 = skip >= t1 - t0 ? t1 : t0 + (int)skip;
    }
    for (int t = t0; t < t1; t++) {
        double rc = pc * cp - ps * sp, rs = pc * sp + ps * cp;
        double zr = yr[t], zi = -yi[t];
        double w_i = zr * rc - zi * rs, w_q = zr * rs + zi * rc;
        double cn = cp * c_step - sp * s_step;
        sp = sp * c_step + cp * s_step; cp = cn;
        drops += bin_push_2k(b, w_i, w_q);
    }
    double norm = 1.0 / sqrt(cp * cp + sp * sp);
    b->c_phase = cp * norm;
    b->s_phase = sp * norm;
    return drops;
}

static void fft3_exec(const ItilaSc *sc, double *re, double *im)
{
    int N = sc->fN, n2 = N / 3;
    double *tr = sc->f3_re, *ti = sc->f3_im;
    for (int j = 0; j < 3; j++)
        for (int m = 0; m < n2; m++) { tr[j * n2 + m] = re[3 * m + j]; ti[j * n2 + m] = im[3 * m + j]; }
    for (int j = 0; j < 3; j++) fft_exec(&sc->plan_n3, tr + j * n2, ti + j * n2);
    for (int k = 0; k < N; k++) {
        int m = k % n2, k2 = (2 * k) % N;
        double br = tr[n2 + m], bi = ti[n2 + m], cr = tr[2 * n2 + m], ci = ti[2 * n2 + m];
        double w1r = sc->f3_wr[k], w1i = sc->f3_wi[k], w2r = sc->f3_wr[k2], w2i = sc->f3_wi[k2];
        re[k] = tr[m] + br * w1r - bi * w1i + cr * w2r - ci * w2i;
        im[k] = ti[m] + br * w1i + bi * w1r + cr * w2i + ci * w2r;
    }
}

static int preroll_fft(ItilaSc *sc, ScBin *b, int slot, double *yr, double *yi)
{
    int drops = 0;
    for (int age = sc->ring_cnt - 1; age >= 1; age--) {
        int k = ((slot - age) % sc->ring_k + sc->ring_k) % sc->ring_k;
        drops += sc->fold ? process_bin_fold(sc, b, k, yr, yi) : process_bin_fft(sc, b, k, yr, yi);
    }
    return drops;
}

static int process_one(ItilaSc *sc, ScBin *b, int stripe, const double *i_full, const double *q_full, int n)
{
    int drops = 0;
    if (sc->fft_front) {
        if (b->need_preroll) {
            b->need_preroll = 0;
            drops += preroll_fft(sc, b, sc->job_slot, sc->scr_re[stripe], sc->scr_im[stripe]);
        }
        return drops + (sc->fold ? process_bin_fold(sc, b, sc->job_slot, sc->scr_re[stripe], sc->scr_im[stripe])
                                 : process_bin_fft(sc, b, sc->job_slot, sc->scr_re[stripe], sc->scr_im[stripe]));
    }
    if (b->need_preroll) {
        b->need_preroll = 0;
        if (sc->lin_n > 0) drops += process_bin(sc, b, sc->lin_i, sc->lin_q, sc->lin_n);
    }
    return drops + process_bin(sc, b, i_full, q_full, n);
}

static int process_stripe(ItilaSc *sc, int stripe, const double *i_full, const double *q_full, int n)
{
    int drops = 0;
    int step = sc->n_threads > 1 ? sc->n_threads : 1;
    for (int bi = stripe; bi < SC_MAX_BINS; bi += step) {
        ScBin *b = &sc->bins[bi];
        if (!b->active) continue;
        drops += process_one(sc, b, stripe, i_full, q_full, n);
    }
    return drops;
}

static void *scan_worker(void *arg)
{
    struct ScWorker *w = (struct ScWorker *)arg;
    ItilaSc *sc = w->sc;
    uint64_t seen = w->seen;
    for (;;) {
        pthread_mutex_lock(&sc->pool_lock);
        while (!sc->pool_stop && sc->pool_gen == seen)
            pthread_cond_wait(&sc->pool_go, &sc->pool_lock);
        if (sc->pool_stop) { pthread_mutex_unlock(&sc->pool_lock); return NULL; }
        seen = sc->pool_gen;
        const double *ji = sc->job_i, *jq = sc->job_q;
        int jn = sc->job_n;
        pthread_mutex_unlock(&sc->pool_lock);

        int drops = process_stripe(sc, w->stripe, ji, jq, jn);

        pthread_mutex_lock(&sc->pool_lock);
        sc->job_drops += (uint64_t)drops;
        if (--sc->pool_pending == 0) pthread_cond_signal(&sc->pool_done);
        pthread_mutex_unlock(&sc->pool_lock);
    }
}

static void preroll_linearize(ItilaSc *sc)
{
    int head  = sc->pre_n < sc->pre_len ? 0 : sc->pre_w;
    int first = sc->pre_n - head;
    memcpy(sc->lin_i, sc->pre_i + head, (size_t)first * sizeof(double));
    memcpy(sc->lin_q, sc->pre_q + head, (size_t)first * sizeof(double));
    memcpy(sc->lin_i + first, sc->pre_i, (size_t)head * sizeof(double));
    memcpy(sc->lin_q + first, sc->pre_q, (size_t)head * sizeof(double));
    sc->lin_n = sc->pre_n;
}

static void tap_feed(ItilaSc *sc, const double *i_full, const double *q_full, int n)
{
    ScBin *b = sc->mon;
    if (!b) return;
    process_one(sc, b, 0, i_full, q_full, n);
    if (b->env_n > SC_ENV_CAP - 2000) b->env_n = 0;
}

static void process_bins(ItilaSc *sc, const double *i_full, const double *q_full, int n)
{
    if (sc->preroll_pending && !sc->fft_front) {
        sc->preroll_pending = 0;
        preroll_linearize(sc);
    }
    if (sc->n_threads <= 1) {
        sc->env_drops += (uint64_t)process_stripe(sc, 0, i_full, q_full, n);
        tap_feed(sc, i_full, q_full, n);
        return;
    }
    pthread_mutex_lock(&sc->pool_lock);
    sc->job_i = i_full; sc->job_q = q_full; sc->job_n = n;
    sc->job_drops = 0;
    sc->pool_pending = sc->n_threads - 1;
    sc->pool_gen++;
    pthread_cond_broadcast(&sc->pool_go);
    pthread_mutex_unlock(&sc->pool_lock);

    uint64_t drops = (uint64_t)process_stripe(sc, 0, i_full, q_full, n);

    pthread_mutex_lock(&sc->pool_lock);
    while (sc->pool_pending > 0)
        pthread_cond_wait(&sc->pool_done, &sc->pool_lock);
    drops += sc->job_drops;
    pthread_mutex_unlock(&sc->pool_lock);
    sc->env_drops += drops;
    tap_feed(sc, i_full, q_full, n);
}

static void stop_workers(ItilaSc *sc)
{
    if (sc->n_threads <= 1) return;
    pthread_mutex_lock(&sc->pool_lock);
    sc->pool_stop = 1;
    pthread_cond_broadcast(&sc->pool_go);
    pthread_mutex_unlock(&sc->pool_lock);
    for (int k = 1; k < sc->n_threads; k++)
        pthread_join(sc->workers[k], NULL);
    sc->n_threads = 1;
    sc->pool_stop = 0;
}

int itila_sc_set_threads(ItilaSc *sc, int n)
{
    if (!sc) return 0;
    if (n < 1) n = 1;
    if (n > SC_MAX_THREADS) n = SC_MAX_THREADS;
    pthread_mutex_lock(&sc->lock);
    stop_workers(sc);
    int started = 1;
    for (int k = 1; k < n; k++) {
        sc->worker_arg[k].sc = sc;
        sc->worker_arg[k].stripe = k;
        sc->worker_arg[k].seen = sc->pool_gen;
        if (pthread_create(&sc->workers[k], NULL, scan_worker, &sc->worker_arg[k]) != 0)
            break;
        started++;
    }
    sc->n_threads = started;
    pthread_mutex_unlock(&sc->lock);
    return started;
}

static void *dec_pool_worker(void *arg)
{
    struct ScDecWorker *w = (struct ScDecWorker *)arg;
    ItilaSc *sc = w->sc;
    uint64_t seen = w->seen;
    for (;;) {
        pthread_mutex_lock(&sc->dp_lock);
        while (!sc->dp_stop && sc->dp_gen == seen)
            pthread_cond_wait(&sc->dp_go, &sc->dp_lock);
        if (sc->dp_stop) { pthread_mutex_unlock(&sc->dp_lock); return NULL; }
        seen = sc->dp_gen;
        void **chs = sc->dp_ch;
        int n = sc->dp_n;
        pthread_mutex_unlock(&sc->dp_lock);

        for (;;) {
            int idx = __atomic_fetch_add(&sc->dp_next, 1, __ATOMIC_RELAXED);
            if (idx >= n) break;
            sg_itila3_step(chs[idx]);
        }

        pthread_mutex_lock(&sc->dp_lock);
        if (--sc->dp_pending == 0) pthread_cond_signal(&sc->dp_done);
        pthread_mutex_unlock(&sc->dp_lock);
    }
}

static void stop_dec_workers(ItilaSc *sc)
{
    if (sc->dp_threads <= 1) return;
    pthread_mutex_lock(&sc->dp_lock);
    sc->dp_stop = 1;
    pthread_cond_broadcast(&sc->dp_go);
    pthread_mutex_unlock(&sc->dp_lock);
    for (int k = 1; k < sc->dp_threads; k++)
        pthread_join(sc->dp_workers[k], NULL);
    sc->dp_threads = 1;
    sc->dp_stop = 0;
}

static void ensure_dec_workers(ItilaSc *sc, int want)
{
    if (want < 1) want = 1;
    if (want > SC_MAX_THREADS) want = SC_MAX_THREADS;
    if (sc->dp_threads == want) return;
    stop_dec_workers(sc);
    int started = 1;
    for (int k = 1; k < want; k++) {
        sc->dp_arg[k].sc = sc;
        sc->dp_arg[k].seen = sc->dp_gen;
        if (pthread_create(&sc->dp_workers[k], NULL, dec_pool_worker, &sc->dp_arg[k]) != 0)
            break;
        started++;
    }
    sc->dp_threads = started;
}

int itila_sc_set_decode_threads(ItilaSc *sc, int n)
{
    if (!sc) return 0;
    if (n < 1) n = 1;
    if (n > SC_MAX_THREADS) n = SC_MAX_THREADS;
    __atomic_store_n(&sc->dec_threads, n, __ATOMIC_RELEASE);
    return n;
}

static void preroll_push(ItilaSc *sc, const double *i_full, const double *q_full, int n)
{
    int len = sc->pre_len;
    if (n >= len) {
        memcpy(sc->pre_i, i_full + (n - len), (size_t)len * sizeof(double));
        memcpy(sc->pre_q, q_full + (n - len), (size_t)len * sizeof(double));
        sc->pre_w = 0;
        sc->pre_n = len;
        return;
    }
    int first = len - sc->pre_w;
    if (first > n) first = n;
    memcpy(sc->pre_i + sc->pre_w, i_full, (size_t)first * sizeof(double));
    memcpy(sc->pre_q + sc->pre_w, q_full, (size_t)first * sizeof(double));
    int rem = n - first;
    if (rem > 0) {
        memcpy(sc->pre_i, i_full + first, (size_t)rem * sizeof(double));
        memcpy(sc->pre_q, q_full + first, (size_t)rem * sizeof(double));
    }
    sc->pre_w = (sc->pre_w + n) % len;
    sc->pre_n = sc->pre_n + n < len ? sc->pre_n + n : len;
}

static int fold_init(ItilaSc *sc)
{
    int N = sc->fN, M = sc->fM2;
    double df = (double)sc->sample_rate / N;
    sc->f3_wr = (double *)malloc((size_t)N * sizeof(double));
    sc->f3_wi = (double *)malloc((size_t)N * sizeof(double));
    sc->f3_re = (double *)malloc((size_t)N * sizeof(double));
    sc->f3_im = (double *)malloc((size_t)N * sizeof(double));
    if (!sc->f3_wr || !sc->f3_wi || !sc->f3_re || !sc->f3_im) return 0;
    for (int k = 0; k < N; k++) {
        sc->f3_wr[k] = cos(-2.0 * M_PI * k / N);
        sc->f3_wi[k] = sin(-2.0 * M_PI * k / N);
    }
    sc->fG_step = df / 8.0;
    sc->fG_n = (int)(2.0 * SC_FOLD_FG / sc->fG_step) + 2;
    sc->fD = 0.5 * (FIR_S2_200_LEN - 1) / 12000.0 + 0.5 * (SC_WIDE_LEN - 1) / 2000.0;
    if ((FIR_S2_200_LEN - 1) / (double)SC_DEC2 + SC_WIDE_LEN > sc->fP2) return 0;
    sc->fG_re = (double *)malloc((size_t)sc->fG_n * sizeof(double));
    sc->fG_im = (double *)malloc((size_t)sc->fG_n * sizeof(double));
    if (!sc->fG_re || !sc->fG_im) return 0;
    double peak = 0.0, f_cut = 0.0;
    for (int i = 0; i < sc->fG_n; i++) {
        double f = -SC_FOLD_FG + i * sc->fG_step;
        double ar = 0.0, ai = 0.0, br = 0.0, bi = 0.0;
        for (int k = 0; k < FIR_S2_200_LEN; k++) {
            ar += FIR_S2_200[k] * cos(2.0 * M_PI * f * k / 12000.0);
            ai -= FIR_S2_200[k] * sin(2.0 * M_PI * f * k / 12000.0);
        }
        for (int k = 0; k < SC_WIDE_LEN; k++) {
            br += WIDE_TAPS[k] * cos(2.0 * M_PI * f * k / 2000.0);
            bi -= WIDE_TAPS[k] * sin(2.0 * M_PI * f * k / 2000.0);
        }
        double hr = ar * br - ai * bi, hi = ar * bi + ai * br;
        double er = cos(2.0 * M_PI * f * sc->fD), ei = sin(2.0 * M_PI * f * sc->fD);
        sc->fG_re[i] = hr * er - hi * ei;
        sc->fG_im[i] = hr * ei + hi * er;
        double mag = hypot(hr, hi);
        if (mag > peak) peak = mag;
    }
    for (int i = 0; i < sc->fG_n; i++) {
        double f = fabs(-SC_FOLD_FG + i * sc->fG_step);
        if (hypot(sc->fG_re[i], sc->fG_im[i]) > 1e-5 * peak && f > f_cut) f_cut = f;
    }
    int J = (int)ceil((f_cut + df) / df);
    if (J > M / 2 - 1) J = M / 2 - 1;
    if ((J + 1) * df + df >= SC_FOLD_FG) return 0;
    sc->fJ = J;
    sc->fE_re = (double *)malloc((size_t)(2 * J + 1) * sizeof(double));
    sc->fE_im = (double *)malloc((size_t)(2 * J + 1) * sizeof(double));
    if (!sc->fE_re || !sc->fE_im) return 0;
    for (int mm = -J; mm <= J; mm++) {
        sc->fE_re[mm + J] = cos(-2.0 * M_PI * mm * df * sc->fD);
        sc->fE_im[mm + J] = sin(-2.0 * M_PI * mm * df * sc->fD);
    }
    return 1;
}

static int front_init(ItilaSc *sc, int fold)
{
    sc->fold = fold;
    if (sc->fold) {
        sc->fR  = SC_DEC2 * sc->dec1;
        sc->fM2 = 512;
        sc->fP2 = 128;
        sc->fNd = sc->fM2;
        sc->fN  = sc->fM2 * sc->fR;
        sc->fP  = sc->fP2 * sc->fR;
    } else {
        sc->fNd = 1024;
        sc->fN  = sc->fNd * sc->dec1;
        sc->fP  = 64 * sc->dec1;
    }
    sc->fL  = sc->fN - sc->fP;
    sc->ring_k = (sc->pre_len + sc->fL - 1) / sc->fL + 1;
    int ok = (sc->fold ? fft_plan_init(&sc->plan_n3, sc->fN / 3) : fft_plan_init(&sc->plan_N, sc->fN))
             && fft_plan_init(&sc->plan_Nd, sc->fNd);
    if (ok && sc->fold) ok = fold_init(sc);
    sc->fH    = (double *)calloc((size_t)sc->fNd, sizeof(double));
    sc->blk_i = (double *)calloc((size_t)sc->fN, sizeof(double));
    sc->blk_q = (double *)calloc((size_t)sc->fN, sizeof(double));
    sc->ring_re = (double **)calloc((size_t)sc->ring_k, sizeof(double *));
    sc->ring_im = (double **)calloc((size_t)sc->ring_k, sizeof(double *));
    sc->ring_a  = (int64_t *)calloc((size_t)sc->ring_k, sizeof(int64_t));
    ok = ok && sc->fH && sc->blk_i && sc->blk_q && sc->ring_re && sc->ring_im && sc->ring_a;
    for (int k = 0; ok && k < sc->ring_k; k++) {
        sc->ring_re[k] = (double *)malloc((size_t)sc->fN * sizeof(double));
        sc->ring_im[k] = (double *)malloc((size_t)sc->fN * sizeof(double));
        ok = sc->ring_re[k] && sc->ring_im[k];
    }
    for (int k = 0; ok && k < SC_MAX_THREADS; k++) {
        sc->scr_re[k] = (double *)malloc((size_t)sc->fNd * sizeof(double));
        sc->scr_im[k] = (double *)malloc((size_t)sc->fNd * sizeof(double));
        ok = sc->scr_re[k] && sc->scr_im[k];
    }
    if (!ok) return 0;
    double df = (double)sc->sample_rate / sc->fN;
    for (int m = 0; m < sc->fNd; m++) {
        double f = fabs((m < sc->fNd / 2 ? m : m - sc->fNd) * df);
        sc->fH[m] = f <= 4800.0 ? 1.0 : f >= 6000.0 ? 0.0 : 0.5 * (1.0 + cos(M_PI * (f - 4800.0) / 1200.0));
    }
    sc->blk_n = sc->fold ? sc->fP : sc->fP / 2;
    sc->blk_start = -sc->blk_n;
    return 1;
}

static void front_free(ItilaSc *sc)
{
    fft_plan_free(&sc->plan_N);
    fft_plan_free(&sc->plan_Nd);
    fft_plan_free(&sc->plan_n3);
    for (int k = 0; k < sc->ring_k; k++) {
        if (sc->ring_re) free(sc->ring_re[k]);
        if (sc->ring_im) free(sc->ring_im[k]);
    }
    free(sc->ring_re); free(sc->ring_im); free(sc->ring_a);
    sc->ring_re = sc->ring_im = NULL; sc->ring_a = NULL;
    for (int k = 0; k < SC_MAX_THREADS; k++) {
        free(sc->scr_re[k]); free(sc->scr_im[k]);
        sc->scr_re[k] = sc->scr_im[k] = NULL;
    }
    free(sc->fH); free(sc->blk_i); free(sc->blk_q);
    sc->fH = sc->blk_i = sc->blk_q = NULL;
    free(sc->f3_wr); free(sc->f3_wi); free(sc->f3_re); free(sc->f3_im);
    sc->f3_wr = sc->f3_wi = sc->f3_re = sc->f3_im = NULL;
    free(sc->fG_re); free(sc->fG_im); free(sc->fE_re); free(sc->fE_im);
    sc->fG_re = sc->fG_im = sc->fE_re = sc->fE_im = NULL;
    sc->ring_k = sc->ring_w = sc->ring_cnt = 0;
    sc->fold = 0;
}

int itila_sc_set_fold(ItilaSc *sc, int on)
{
    if (!sc) return 0;
    pthread_mutex_lock(&sc->lock);
    on = on != 0;
    if (sc->fft_front && sc->in_fed == 0 && sc->n_bins == 0 && on != sc->fold) {
        front_free(sc);
        if (!front_init(sc, on)) {
            front_free(sc);
            if (!front_init(sc, 0)) { front_free(sc); sc->fft_front = 0; }
        }
    }
    int r = sc->fold;
    pthread_mutex_unlock(&sc->lock);
    return r;
}

/* ---- public scanner API ---- */
ItilaSc *itila_sc_create(int sample_rate, double center_hz,
                          int max_bins, double min_snr,
                          int window_samples, int energy_win,
                          double grid_hz,
                          double band_min_hz, double band_max_hz,
                          const double *sos100_flat, int n_sos,
                          const double *sos200_flat)
{
    (void)sos100_flat; (void)n_sos; (void)sos200_flat;
    if (max_bins > SC_MAX_BINS) max_bins = SC_MAX_BINS;
    if (energy_win < 4) energy_win = 4096;

    ItilaSc *sc = (ItilaSc *)calloc(1, sizeof(ItilaSc));
    if (!sc) return NULL;
    pthread_mutex_init(&sc->lock, NULL);
    pthread_mutex_init(&sc->pool_lock, NULL);
    pthread_cond_init(&sc->pool_go, NULL);
    pthread_cond_init(&sc->pool_done, NULL);
    pthread_mutex_init(&sc->dp_lock, NULL);
    pthread_cond_init(&sc->dp_go, NULL);
    pthread_cond_init(&sc->dp_done, NULL);
    sc->n_threads = 1;
    sc->dec_threads = 1;
    sc->dp_threads = 1;

    switch (sample_rate) {
    case 192000: sc->dec1 = 16; sc->fir1 = FIR1W_192K; sc->fir1_len = FIR1W_192K_LEN; break;
    case 96000:  sc->dec1 = 8;  sc->fir1 = FIR1W_96K;  sc->fir1_len = FIR1W_96K_LEN;  break;
    case 48000:  sc->dec1 = 4;  sc->fir1 = FIR1W_48K;  sc->fir1_len = FIR1W_48K_LEN;  break;
    default:     itila_sc_free(sc); return NULL;
    }
    energy_win = energy_win * sc->dec1 / SC_DEC1;

    sc->sample_rate    = sample_rate;
    sc->center_hz      = center_hz;
    sc->max_bins       = max_bins;
    sc->min_snr        = min_snr;
    sc->window_samples = window_samples;
    sc->energy_win     = energy_win;
    sc->grid_hz        = grid_hz;
    sc->band_min_hz    = band_min_hz;
    sc->band_max_hz    = band_max_hz;

    for (int k = 0; k < FIR_S2_200_LEN; k++) sc->s2_200f[k] = (float)FIR_S2_200[k];
    for (int k = 0; k < SC_WIDE_LEN; k++) sc->widef[k] = (float)WIDE_TAPS[k];

    sc->scan_i     = (double *)calloc((size_t)energy_win, sizeof(double));
    sc->scan_q     = (double *)calloc((size_t)energy_win, sizeof(double));
    sc->scan_win   = (double *)malloc((size_t)energy_win * sizeof(double));
    sc->scan_re    = (double *)malloc((size_t)energy_win * sizeof(double));
    sc->scan_im    = (double *)malloc((size_t)energy_win * sizeof(double));
    sc->scan_psd   = (double *)malloc((size_t)energy_win * sizeof(double));
    sc->scan_peaks = malloc((size_t)energy_win * sizeof(ScPeak));
    if (!sc->scan_i || !sc->scan_q || !sc->scan_win || !sc->scan_re ||
        !sc->scan_im || !sc->scan_psd || !sc->scan_peaks ||
        !fft_plan_init(&sc->plan_scan, energy_win)) {
        itila_sc_free(sc); return NULL;
    }
    for (int k = 0; k < energy_win; k++)
        sc->scan_win[k] = 0.42 - 0.5*cos(2.0*M_PI*k/(energy_win-1)) + 0.08*cos(4.0*M_PI*k/(energy_win-1));

    sc->pre_len = (int)(SC_PREROLL_SEC * sample_rate) / sc->dec1 * sc->dec1;
    sc->pre_i = (double *)calloc((size_t)sc->pre_len, sizeof(double));
    sc->pre_q = (double *)calloc((size_t)sc->pre_len, sizeof(double));
    sc->lin_i = (double *)calloc((size_t)sc->pre_len, sizeof(double));
    sc->lin_q = (double *)calloc((size_t)sc->pre_len, sizeof(double));
    if (!sc->pre_i || !sc->pre_q || !sc->lin_i || !sc->lin_q) {
        itila_sc_free(sc); return NULL;
    }

    const char *fir1_env = getenv("ITILA_SC_FIR1");
    sc->fft_front = !(fir1_env && fir1_env[0] == '1');
    if (sc->fft_front && !front_init(sc, 0)) { itila_sc_free(sc); return NULL; }

    return sc;
}

void itila_sc_free(ItilaSc *sc)
{
    if (!sc) return;
    pthread_mutex_lock(&sc->lock);
    stop_workers(sc);
    stop_dec_workers(sc);
    for (int i = 0; i < SC_MAX_BINS; i++) {
        if (sc->bins[i].active) bin_free_channel(&sc->bins[i]);
    }
    if (sc->mon) {
        bin_free_channel(sc->mon);
        free(sc->mon);
        sc->mon = NULL;
    }
    pthread_mutex_unlock(&sc->lock);
    pthread_mutex_destroy(&sc->lock);
    pthread_mutex_destroy(&sc->pool_lock);
    pthread_cond_destroy(&sc->pool_go);
    pthread_cond_destroy(&sc->pool_done);
    pthread_mutex_destroy(&sc->dp_lock);
    pthread_cond_destroy(&sc->dp_go);
    pthread_cond_destroy(&sc->dp_done);
    free(sc->scan_i); free(sc->scan_q);
    free(sc->scan_win); free(sc->scan_re); free(sc->scan_im);
    free(sc->scan_psd); free(sc->scan_peaks);
    fft_plan_free(&sc->plan_scan);
    free(sc->pre_i); free(sc->pre_q);
    free(sc->lin_i); free(sc->lin_q);
    if (sc->fft_front) front_free(sc);
    free(sc);
}

double itila_sc_get_snr(ItilaSc *sc, double f_hz)
{
    double snr = 0.0;
    pthread_mutex_lock(&sc->lock);
    for (int i = 0; i < SC_MAX_BINS; i++) {
        if (sc->bins[i].active && fabs(sc->bins[i].f_hz - f_hz) < 1.0) {
            snr = sc->bins[i].snr_db;
            break;
        }
    }
    pthread_mutex_unlock(&sc->lock);
    return snr;
}

void itila_sc_mark_evidence(ItilaSc *sc, double f_hz)
{
    pthread_mutex_lock(&sc->lock);
    for (int i = 0; i < SC_MAX_BINS; i++) {
        if (sc->bins[i].active && fabs(sc->bins[i].f_hz - f_hz) < 1.0) {
            sc->bins[i].last_evidence = sc->total_samples;
            break;
        }
    }
    pthread_mutex_unlock(&sc->lock);
}

void itila_sc_exclude(ItilaSc *sc, double lo_hz, double hi_hz, double hold_sec)
{
    if (!sc || hold_sec <= 0.0) return;
    if (lo_hz > hi_hz) { double t = lo_hz; lo_hz = hi_hz; hi_hz = t; }
    pthread_mutex_lock(&sc->lock);
    int64_t until = sc->total_samples + (int64_t)(hold_sec * (sc->sample_rate / sc->dec1));
    int slot = -1;
    for (int i = 0; i < SC_MAX_EXCL; i++) {
        if (sc->excl[i].until > sc->total_samples &&
            fabs(sc->excl[i].lo_hz - lo_hz) < 1.0 && fabs(sc->excl[i].hi_hz - hi_hz) < 1.0) {
            slot = i; break;
        }
        if (slot < 0 && sc->excl[i].until <= sc->total_samples) slot = i;
    }
    if (slot < 0) {
        slot = 0;
        for (int i = 1; i < SC_MAX_EXCL; i++)
            if (sc->excl[i].until < sc->excl[slot].until) slot = i;
    }
    sc->excl[slot].lo_hz = lo_hz;
    sc->excl[slot].hi_hz = hi_hz;
    sc->excl[slot].until = until;
    pthread_mutex_unlock(&sc->lock);
}

static unsigned long long locked_u64(ItilaSc *sc, const uint64_t *v)
{
    pthread_mutex_lock(&sc->lock);
    unsigned long long r = (unsigned long long)*v;
    pthread_mutex_unlock(&sc->lock);
    return r;
}

unsigned long long itila3_sc_dup_closed(ItilaSc *sc) { return locked_u64(sc, &sc->dup_closed); }
unsigned long long itila3_sc_junk_closed(ItilaSc *sc) { return locked_u64(sc, &sc->junk_closed); }
unsigned long long itila3_sc_turned_away(ItilaSc *sc) { return locked_u64(sc, &sc->turned_away); }
unsigned long long itila_sc_excl_released(ItilaSc *sc) { return locked_u64(sc, &sc->excl_released); }
unsigned long long itila_sc_excl_blocked(ItilaSc *sc)  { return locked_u64(sc, &sc->excl_blocked); }
unsigned long long itila_sc_env_drops(ItilaSc *sc)     { return locked_u64(sc, &sc->env_drops); }

int itila_sc_bins_peak(ItilaSc *sc)
{
    return (int)locked_u64(sc, &sc->bins_at_max);
}

void itila_sc_feed_iq(ItilaSc *sc, const double *i_arr, const double *q_arr, int n)
{
    pthread_mutex_lock(&sc->lock);
    sc->fed += n;
    sc->total_samples = sc->fed / sc->dec1;   /* a block need not be whole 12 kHz samples */

    int i_pos = 0;
    while (i_pos < n) {
        int room  = sc->energy_win - sc->scan_n;
        int avail = n - i_pos;
        int copy  = avail < room ? avail : room;
        memcpy(sc->scan_i + sc->scan_n, i_arr + i_pos, (size_t)copy * sizeof(double));
        memcpy(sc->scan_q + sc->scan_n, q_arr + i_pos, (size_t)copy * sizeof(double));
        sc->scan_n += copy;
        i_pos      += copy;
        if (sc->scan_n >= sc->energy_win) {
            run_scan(sc, sc->scan_i, sc->scan_q);
            sc->scan_n = 0;
        }
    }

    if (sc->fft_front) {
        int pos = 0;
        while (pos < n) {
            int copy = sc->fN - sc->blk_n;
            if (copy > n - pos) copy = n - pos;
            memcpy(sc->blk_i + sc->blk_n, i_arr + pos, (size_t)copy * sizeof(double));
            memcpy(sc->blk_q + sc->blk_n, q_arr + pos, (size_t)copy * sizeof(double));
            sc->blk_n += copy;
            pos += copy;
            if (sc->blk_n < sc->fN) break;
            int slot = sc->ring_w;
            memcpy(sc->ring_re[slot], sc->blk_i, (size_t)sc->fN * sizeof(double));
            memcpy(sc->ring_im[slot], sc->blk_q, (size_t)sc->fN * sizeof(double));
            if (sc->fold) fft3_exec(sc, sc->ring_re[slot], sc->ring_im[slot]);
            else          fft_exec(&sc->plan_N, sc->ring_re[slot], sc->ring_im[slot]);
            sc->ring_a[slot] = sc->blk_start;
            sc->ring_w = (slot + 1) % sc->ring_k;
            if (sc->ring_cnt < sc->ring_k) sc->ring_cnt++;
            if (sc->n_bins > 0 || sc->mon) {
                sc->job_slot = slot;
                process_bins(sc, NULL, NULL, 0);
            }
            memmove(sc->blk_i, sc->blk_i + sc->fL, (size_t)sc->fP * sizeof(double));
            memmove(sc->blk_q, sc->blk_q + sc->fL, (size_t)sc->fP * sizeof(double));
            sc->blk_n = sc->fP;
            sc->blk_start += sc->fL;
        }
        sc->in_fed += n;
        pthread_mutex_unlock(&sc->lock);
        return;
    }

    int total   = sc->iq_res_n + n;
    int n_dec1  = (total / sc->dec1) * sc->dec1;
    int new_res = total - n_dec1;
    double *i_full = (double *)malloc((size_t)total * sizeof(double));
    double *q_full = (double *)malloc((size_t)total * sizeof(double));
    if (!i_full || !q_full) { free(i_full); free(q_full); pthread_mutex_unlock(&sc->lock); return; }

    memcpy(i_full,                  sc->iq_res_i, (size_t)sc->iq_res_n * sizeof(double));
    memcpy(q_full,                  sc->iq_res_q, (size_t)sc->iq_res_n * sizeof(double));
    memcpy(i_full + sc->iq_res_n,  i_arr,         (size_t)n * sizeof(double));
    memcpy(q_full + sc->iq_res_n,  q_arr,         (size_t)n * sizeof(double));
    memcpy(sc->iq_res_i, i_full + n_dec1, (size_t)new_res * sizeof(double));
    memcpy(sc->iq_res_q, q_full + n_dec1, (size_t)new_res * sizeof(double));
    sc->iq_res_n = new_res;

    if (n_dec1 > 0 && (sc->n_bins > 0 || sc->mon))
        process_bins(sc, i_full, q_full, n_dec1);
    if (n_dec1 > 0)
        preroll_push(sc, i_full, q_full, n_dec1);

    free(i_full);
    free(q_full);
    pthread_mutex_unlock(&sc->lock);
}

int itila_sc_ready_bins(ItilaSc *sc, double *f_hz_out, int max_out)
{
    int count = 0;
    pthread_mutex_lock(&sc->lock);
    for (int i = 0; i < SC_MAX_BINS && count < max_out; i++) {
        if (sc->bins[i].active && sc->bins[i].env_n >= sc->window_samples)
            f_hz_out[count++] = sc->bins[i].f_hz;
    }
    pthread_mutex_unlock(&sc->lock);
    return count;
}

int itila_sc_bin_count(ItilaSc *sc)
{
    pthread_mutex_lock(&sc->lock);
    int n = sc->n_bins;
    pthread_mutex_unlock(&sc->lock);
    return n;
}

/* the bins by why their decoder last slept or woke (SG_WAKE_*), and out[SG_WAKE_N] those holding DP tables */
void itila3_sc_states(ItilaSc *sc, int *out)
{
    for (int k = 0; k <= SG_WAKE_N; k++) out[k] = 0;
    if (!sc) return;
    pthread_mutex_lock(&sc->lock);
    for (int i = 0; i < SC_MAX_BINS; i++) {
        if (!sc->bins[i].active) continue;
        if (!sc->bins[i].it3) { out[SG_WAKE_ASLEEP]++; continue; }   /* no decoder yet: nothing runs */
        int dp = 0, why = sg_itila3_state(sc->bins[i].it3, &dp);
        if (why >= 0 && why < SG_WAKE_N) out[why]++;
        out[SG_WAKE_N] += dp != 0;
    }
    pthread_mutex_unlock(&sc->lock);
}

int itila_sc_env_n(ItilaSc *sc, double f_hz)
{
    int n = 0;
    pthread_mutex_lock(&sc->lock);
    for (int i = 0; i < SC_MAX_BINS; i++) {
        if (sc->bins[i].active && fabs(sc->bins[i].f_hz - f_hz) < 1.0) {
            n = sc->bins[i].env_n;
            break;
        }
    }
    pthread_mutex_unlock(&sc->lock);
    return n;
}

int itila_sc_list_bins(ItilaSc *sc, double *f_hz_out, int max_out)
{
    int count = 0;
    pthread_mutex_lock(&sc->lock);
    for (int i = 0; i < SC_MAX_BINS && count < max_out; i++) {
        if (sc->bins[i].active) f_hz_out[count++] = sc->bins[i].f_hz;
    }
    pthread_mutex_unlock(&sc->lock);
    return count;
}

int itila_sc_list_bin_ages(ItilaSc *sc, int *ages_out, int max_out)
{
    int count = 0;
    pthread_mutex_lock(&sc->lock);
    int rate_12k = sc->sample_rate / sc->dec1;
    for (int i = 0; i < SC_MAX_BINS && count < max_out; i++) {
        if (sc->bins[i].active) {
            int64_t age = sc->total_samples - sc->bins[i].created_sample;
            ages_out[count++] = (int)(age / rate_12k);
        }
    }
    pthread_mutex_unlock(&sc->lock);
    return count;
}

int itila_sc_set_pause(ItilaSc *sc, int on)
{
    if (!sc) return 0;
    pthread_mutex_lock(&sc->lock);
    sc->paused = on != 0;
    int r = sc->paused;
    pthread_mutex_unlock(&sc->lock);
    return r;
}

/* Minimal ABI stubs for shared scanner loader (never called in itila3 mode) */
int itila_sc_drain_env(ItilaSc *sc, double f_hz, double *env100_out, double *env200_out, int max_samples)
{
    (void)sc; (void)f_hz; (void)env100_out; (void)env200_out; (void)max_samples;
    return 0;
}

int itila_sc_peek_env(ItilaSc *sc, double f_hz, double *env100_out, double *env200_out, int max_samples)
{
    (void)sc; (void)f_hz; (void)env100_out; (void)env200_out; (void)max_samples;
    return 0;
}

void itila_sc_set_decoder(ItilaSc *sc,
                          void *(*create_fn)(int, double),
                          const char *(*feed_fn)(void*, const double*, int, double, double),
                          void (*free_fn)(void*),
                          double (*get_wpm_fn)(void*),
                          double ev_thresh)
{
    (void)sc; (void)create_fn; (void)feed_fn; (void)free_fn; (void)get_wpm_fn; (void)ev_thresh;
}

int itila_sc_set_itila3(ItilaSc *sc, int on)
{
    (void)on;
    return sc ? 1 : 0;
}

/* ---- Direct Web UI signal tap (replaces itila2_monitor.py for itila3) ---- */
int itila_sc_tap_open(ItilaSc *sc, double f_hz)
{
    if (!sc) return 0;
    pthread_mutex_lock(&sc->lock);
    int ok = (f_hz >= sc->band_min_hz && f_hz <= sc->band_max_hz);
    if (!ok) {
        pthread_mutex_unlock(&sc->lock);
        return 0;
    }
    sc->tap_on = 1;
    sc->tap_hz = f_hz;

    ScBin *hit = NULL;
    double best_df = 50.0;
    for (int i = 0; i < SC_MAX_BINS; i++) {
        ScBin *b = &sc->bins[i];
        if (!b->active) continue;
        double df = fabs(b->f_hz - f_hz);
        if (df <= best_df) { best_df = df; hit = b; }
    }
    if (hit) {
        if (hit->it3 && !hit->in_decode) sg_itila3_tap_reset(hit->it3);
        if (sc->mon) {
            bin_free_channel(sc->mon);
            free(sc->mon);
            sc->mon = NULL;
        }
    } else {
        if (!sc->mon) sc->mon = (ScBin *)calloc(1, sizeof(ScBin));
        if (sc->mon) {
            ScBin *b = sc->mon;
            bin_free_channel(b);
            memset(b, 0, sizeof(ScBin));
            b->f_hz           = f_hz;
            b->created_sample = sc->total_samples;
            b->active         = 1;
            b->c_phase        = 1.0;
            b->need_preroll   = 1;
            b->start_in       = sc->in_fed - sc->pre_len;
            sc->preroll_pending = 1;
        }
    }
    pthread_mutex_unlock(&sc->lock);
    return 1;
}

void itila_sc_tap_close(ItilaSc *sc)
{
    if (!sc) return;
    pthread_mutex_lock(&sc->lock);
    if (sc->mon) {
        bin_free_channel(sc->mon);
        free(sc->mon);
        sc->mon = NULL;
    }
    sc->tap_on = 0;
    sc->tap_hz = 0.0;
    pthread_mutex_unlock(&sc->lock);
}

int itila_sc_tap_take(ItilaSc *sc, char *committed, int max_c, char *live, int max_l, int *wpm_out)
{
    if (committed && max_c > 0) committed[0] = '\0';
    if (live && max_l > 0) live[0] = '\0';
    if (wpm_out) *wpm_out = 0;
    if (!sc) return -1;

    pthread_mutex_lock(&sc->lock);
    if (!sc->tap_on) {
        pthread_mutex_unlock(&sc->lock);
        return -1;
    }
    ScBin *b = NULL;
    double best_df = 50.0;
    for (int i = 0; i < SC_MAX_BINS; i++) {
        ScBin *cand = &sc->bins[i];
        if (!cand->active || !cand->it3) continue;
        double df = fabs(cand->f_hz - sc->tap_hz);
        if (df <= best_df) { best_df = df; b = cand; }
    }
    if (b && sc->mon && !sc->mon->in_decode) {  /* a bin spawned on the pick: it is the tap, as at open */
        bin_free_channel(sc->mon);
        free(sc->mon);
        sc->mon = NULL;
    }
    if (!b && sc->mon && sc->mon->it3) b = sc->mon;
    if (!b || !b->it3) {
        pthread_mutex_unlock(&sc->lock);
        return 0;
    }

    /* Advance tapped channel at 0.25 s cadence for responsive Web UI streaming */
    void *ch = b->it3;
    if (!b->in_decode && sg_itila3_pending(ch) >= 50) {
        b->in_decode = 1;
        pthread_mutex_unlock(&sc->lock);
        sg_itila3_step(ch);
        pthread_mutex_lock(&sc->lock);
        b->in_decode = 0;
        b->tone_ok = sg_itila3_tone(ch, &b->tone_hz);
    }
    int nc = 0;
    if (b->it3 && !b->in_decode) {
        nc = sg_itila3_tap_take(b->it3, committed, max_c, live, max_l, wpm_out);
    }
    pthread_mutex_unlock(&sc->lock);
    return nc;
}

/* Restart the watched bin's decoder: all it learned is dropped, and its next sample starts a new one.
 * 1 done, 0 the bin is decoding now (ask again), -1 nothing watched there. */
int itila_sc_tap_restart(ItilaSc *sc)
{
    if (!sc) return -1;
    pthread_mutex_lock(&sc->lock);
    ScBin *b = NULL;
    double best_df = 50.0;
    for (int i = 0; sc->tap_on && i < SC_MAX_BINS; i++) {
        ScBin *cand = &sc->bins[i];
        if (!cand->active || !cand->it3) continue;
        double df = fabs(cand->f_hz - sc->tap_hz);
        if (df <= best_df) { best_df = df; b = cand; }
    }
    if (!b && sc->tap_on && sc->mon && sc->mon->it3) b = sc->mon;
    int rc = !b ? -1 : b->in_decode ? 0 : 1;
    if (rc == 1) {
        bin_free_channel(b);
        b->it3_i = b->it3_q = 0.0;
        b->it3_n = 0;
        b->it3_base = b->it3_ticks;
        b->tone_ok = 0;
        b->tone_hz = 0.0;
        b->odds = 0.0f;
        b->dw_n = 0;
        b->last_text = sc->total_samples;
    }
    pthread_mutex_unlock(&sc->lock);
    return rc;
}

int itila_sc_tap_is_pinned(ItilaSc *sc)
{
    if (!sc) return 0;
    pthread_mutex_lock(&sc->lock);
    int pinned = 0;
    if (sc->tap_on) {
        ScBin *b = NULL;
        double best_df = 50.0;
        for (int i = 0; i < SC_MAX_BINS; i++) {
            ScBin *cand = &sc->bins[i];
            if (!cand->active || !cand->it3) continue;
            double df = fabs(cand->f_hz - sc->tap_hz);
            if (df <= best_df) { best_df = df; b = cand; }
        }
        if (!b && sc->mon && sc->mon->it3) pinned = 1;
    }
    pthread_mutex_unlock(&sc->lock);
    return pinned;
}

/* ---- two decoders on one station ----
 * Their words start and end at the same instants, whatever each printed; two stations' do not. */
#define DUP_HZ       200.0     /* bins this near are compared */
#define DUP_WIN_S    60.0      /* over their words of this long */
#define DUP_MIN_S    20.0      /* both open at least this long */
#define DUP_WORDS    6         /* words each, at least */
#define DUP_EDGE_S   0.05      /* a word's start or end agrees within this */
#define DUP_SHARE    0.80      /* of the words of the one with fewer */
#define DUP_TONE_HZ  20.0      /* the same tone... */
#define DUP_EDGE_HZ  65.0      /* ...or at the +-75 Hz edge of its search, toward a tone past it */
#define DUP_OWN_HZ   35.0      /* a tone of its own: near its middle, this far from the other's */
#define DUP_OWN_WORDS 20       /* then this many words, so that chance cannot line them up */
#define DUP_SETTLE_S 3.0       /* the last words may not be out of both yet */
#define DUP_TIE      1.10      /* bf sums this near: the bin nearer its tone stays */

static double sc_front_s(const ItilaSc *sc)
{
    return sc->fft_front ? (double)sc->blk_start / sc->sample_rate
                         : (double)sc->total_samples * sc->dec1 / sc->sample_rate;
}

static int dup_words(const ScBin *b, double since, double end, int *idx, double *bf)
{
    int n = 0;
    *bf = 0.0;
    for (int64_t k = b->dw_n > SC_DUP_RING ? b->dw_n - SC_DUP_RING : 0; k < b->dw_n; k++) {
        const DupWord *w = &b->dw[k % SC_DUP_RING];
        if (w->t0 < since || w->t1 > end) continue;
        idx[n++] = (int)(k % SC_DUP_RING);
        *bf += w->bf;
    }
    return n;
}

static double dup_share(const ScBin *a, const int *ia, int na, const ScBin *b)
{
    int hit = 0, nb = b->dw_n < SC_DUP_RING ? (int)b->dw_n : SC_DUP_RING;
    for (int i = 0; i < na; i++) {
        const DupWord *w = &a->dw[ia[i]];
        for (int j = 0; j < nb; j++)
            if (fabs(w->t0 - b->dw[j].t0) <= DUP_EDGE_S || fabs(w->t1 - b->dw[j].t1) <= DUP_EDGE_S) { hit++; break; }
    }
    return na ? (double)hit / na : 0.0;
}

/* Bin ai just finished a word: close it, or a neighbour, if both are on one station. Holds sc->lock. */
static void dup_check(ItilaSc *sc, int ai)
{
    ScBin *a = &sc->bins[ai];
    double end = sc_front_s(sc) - DUP_SETTLE_S;
    for (int bi = 0; bi < SC_MAX_BINS; bi++) {
        ScBin *b = &sc->bins[bi];
        if (bi == ai || !b->active || b->in_decode || a->in_decode || fabs(b->f_hz - a->f_hz) > DUP_HZ) continue;
        double since = a->born_s > b->born_s ? a->born_s : b->born_s;
        if (end - since < DUP_MIN_S) continue;
        if (since < end - DUP_WIN_S) since = end - DUP_WIN_S;
        int ia[SC_DUP_RING], ib[SC_DUP_RING];
        double bfa, bfb;
        int na = dup_words(a, since, end, ia, &bfa), nb = dup_words(b, since, end, ib, &bfb);
        if (na < DUP_WORDS || nb < DUP_WORDS) continue;
        double sa = dup_share(a, ia, na, b), sb = dup_share(b, ib, nb, a);
        if ((na <= nb ? sa : sb) < DUP_SHARE) continue;
        int keep_a = bfa >= bfb;
        if (bfa <= DUP_TIE * bfb && bfb <= DUP_TIE * bfa)
            keep_a = a->tone_ok && b->tone_ok ? fabs(a->tone_hz) <= fabs(b->tone_hz) : a->born_s <= b->born_s;
        ScBin *k = keep_a ? a : b, *d = keep_a ? b : a;
        /* by each word's tone: the closed one listens on the other's, or its own words must line up too */
        const int *id = keep_a ? ib : ia;
        int nd = keep_a ? nb : na, on_k = 0, own = 0;
        double to_k = k->f_hz + k->tone_hz - d->f_hz;
        for (int i = 0; i < nd; i++) {
            double tone = d->dw[id[i]].tone_hz;
            on_k += fabs(tone - to_k) <= DUP_TONE_HZ || (fabs(to_k) > 75.0 && fabs(tone) >= DUP_EDGE_HZ && tone * to_k > 0.0);
            own  += fabs(tone) <= DUP_OWN_HZ && fabs(tone - to_k) > DUP_OWN_HZ;
        }
        if ((keep_a ? sb : sa) < DUP_SHARE && on_k < DUP_SHARE * nd) continue;
        if (2 * own >= nd && nd < DUP_OWN_WORDS) continue;
        if (d == tap_bin(sc)) continue;       /* the LIVE pane is on it */
        int g = 0;
        while (g < k->guard_n && fabs(k->guard_hz[g] - d->f_hz) > SC_GUARD_HZ) g++;
        if (g == SC_GUARDS) g = SC_GUARDS - 1;
        k->guard_hz[g] = d->f_hz;
        k->guard_until[g] = sc->total_samples + (int64_t)SC_GUARD_S * (sc->sample_rate / sc->dec1);
        if (g == k->guard_n) k->guard_n++;
        bin_free_channel(d);
        d->active = 0;
        sc->n_bins--;
        sc->dup_closed++;
        if (d == a) return;
    }
}

/* Bin bi just finished a word: close it if its copy is junk, and its spot for a while. Holds sc->lock. */
static void junk_check(ItilaSc *sc, int bi)
{
    ScBin *b = &sc->bins[bi];
    if (!(b->odds < SC_JUNK_ODDS) || b->in_decode || b == tap_bin(sc)) return;
    if (sg_itila3_outlen(b->it3) > 0) return;       /* words still queued: judged when they are out */
    shut_spot(sc, b->f_hz + (b->tone_ok ? b->tone_hz : 0.0), b->top_pow);
    sc->junk_closed++;
    bin_free_channel(b);
    b->active = 0;
    sc->n_bins--;
}

/* ---- C decode loop: OpenMP parallel sg_itila3_step + Itila3Word emission ---- */

/* One committed word: itila3's own record, the size of ScDecodeResult so hpsdr_fast.c's worker copies it
 * unread (RESULT_SIZE); sparkgap.py reads it at these offsets (_it3_word). */
typedef struct {
    double f_hz;
    double t0, t1;          /* the word's audio start and end, s on its channel's clock */
    double snr;             /* the bin's SNR (dB) */
    float  bf;              /* log Bayes factor (flush_word) */
    float  word_snr;        /* the word's own SNR (dB, 500 Hz) */
    int    wpm;
    char   word[64];
    char   pad[196];
} Itila3Word;
_Static_assert(sizeof(Itila3Word) == 304, "Itila3Word: RESULT_SIZE in hpsdr_fast.c and sparkgap.py");

int itila_sc_decode_ready(ItilaSc *sc, int window_samples,
                           Itila3Word *results, int max_results)
{
    if (!sc || window_samples <= 0 || window_samples > SC_ENV_CAP || max_results <= 0) return 0;

    int n_results = 0;
    int ready_bins[SC_MAX_BINS];
    void *ready_ch[SC_MAX_BINS];
    int n_ready = 0;

    pthread_mutex_lock(&sc->lock);
    for (int bi = 0; bi < SC_MAX_BINS; bi++) {
        ScBin *b = &sc->bins[bi];
        if (!b->active || !b->it3 || b->in_decode) continue;
        if (sg_itila3_pending(b->it3) >= 100) {
            b->in_decode = 1;
            ready_bins[n_ready] = bi;
            ready_ch[n_ready] = b->it3;
            n_ready++;
        }
    }
    int n_thr = __atomic_load_n(&sc->dec_threads, __ATOMIC_ACQUIRE);
    if (n_thr < 1) n_thr = 1;
    pthread_mutex_unlock(&sc->lock);

    if (n_ready > 0) {
        if (n_thr <= 1 || n_ready == 1) {
            for (int i = 0; i < n_ready; i++) {
                sg_itila3_step(ready_ch[i]);
            }
        } else {
            ensure_dec_workers(sc, n_thr);
            if (sc->dp_threads <= 1) {
                for (int i = 0; i < n_ready; i++) sg_itila3_step(ready_ch[i]);
            } else {
                pthread_mutex_lock(&sc->dp_lock);
                sc->dp_ch = ready_ch;
                sc->dp_n = n_ready;
                __atomic_store_n(&sc->dp_next, 0, __ATOMIC_RELEASE);
                sc->dp_pending = sc->dp_threads - 1;
                sc->dp_gen++;
                pthread_cond_broadcast(&sc->dp_go);
                pthread_mutex_unlock(&sc->dp_lock);

                for (;;) {
                    int idx = __atomic_fetch_add(&sc->dp_next, 1, __ATOMIC_RELAXED);
                    if (idx >= n_ready) break;
                    sg_itila3_step(ready_ch[idx]);
                }

                pthread_mutex_lock(&sc->dp_lock);
                while (sc->dp_pending > 0)
                    pthread_cond_wait(&sc->dp_done, &sc->dp_lock);
                pthread_mutex_unlock(&sc->dp_lock);
            }
        }
    }

    pthread_mutex_lock(&sc->lock);
    for (int i = 0; i < n_ready; i++) {
        sc->bins[ready_bins[i]].in_decode = 0;
    }

    /* Phase 3 streaming FIFO: emit committed words immediately as sg_itila3 produces them
     * (no 30 s window drain hold). Round-robin drain_cursor prevents burst starvation when
     * max_results fills, and env_n always wraps across all active bins so env_drops stays 0. */
    for (int i = 0; i < n_ready; i++) {
        ScBin *b = &sc->bins[ready_bins[i]];
        if (b->active && b->it3) b->tone_ok = sg_itila3_tone(b->it3, &b->tone_hz);
    }
    unsigned char printed[SC_MAX_BINS];
    memset(printed, 0, sizeof printed);
    double front = sc_front_s(sc);
    int start = sc->drain_cursor % SC_MAX_BINS;
    for (int off = 0; off < SC_MAX_BINS && n_results < max_results; off++) {
        int bi = (start + off) % SC_MAX_BINS;
        ScBin *b = &sc->bins[bi];
        if (!b->active) continue;
        if (b->it3 && !b->in_decode && sg_itila3_outlen(b->it3) > 0) {
            while (n_results < max_results) {
                Itila3Word *r = &results[n_results];
                memset(r, 0, sizeof *r);
                float odds, run;
                sg_itila3_word_odds(b->it3, &odds, &run);
                if (sg_itila3_take_word(b->it3, r->word, (int)sizeof r->word, &r->t0, &r->t1, &r->bf, &r->word_snr) <= 0)
                    break;
                b->odds = run;
                if (odds > 0.0f) b->last_text = sc->total_samples;
                r->t0  += (double)b->it3_base / 200.0;   /* one clock across a restart */
                r->t1  += (double)b->it3_base / 200.0;
                double org = front - (double)b->it3_ticks / 200.0;   /* every bin is fed to the same instant */
                b->dw[b->dw_n % SC_DUP_RING] = (DupWord){ org + r->t0, org + r->t1, r->bf, (float)b->tone_hz };
                b->dw_n++;
                printed[bi] = 1;
                if (!(odds > 0.0f)) continue;    /* junk: it counts above, but does not print */
                r->f_hz = b->f_hz;
                r->snr  = b->snr_db;
                r->wpm  = sg_itila3_wpm(b->it3);
                n_results++;
            }
            if (n_results >= max_results) {
                sc->drain_cursor = (sg_itila3_outlen(b->it3) > 0) ? bi : ((bi + 1) % SC_MAX_BINS);
                break;
            }
        }
    }
    if (n_results < max_results) sc->drain_cursor = 0;
    for (int bi = 0; bi < SC_MAX_BINS; bi++)
        if (printed[bi] && sc->bins[bi].active) dup_check(sc, bi);
    for (int bi = 0; bi < SC_MAX_BINS; bi++)
        if (printed[bi] && sc->bins[bi].active) junk_check(sc, bi);
    for (int bi = 0; bi < SC_MAX_BINS; bi++) {
        ScBin *b = &sc->bins[bi];
        if (b->active && b->env_n >= window_samples) {
            int rem = b->env_n - window_samples;
            b->env_n = rem > 0 ? rem : 0;
        }
    }
    pthread_mutex_unlock(&sc->lock);
    return n_results;
}
