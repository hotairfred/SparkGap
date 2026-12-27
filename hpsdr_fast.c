/*
 * hpsdr_fast.c — C receiver for HPSDR Protocol 1 (Red Pitaya)
 *
 * Runs a dedicated receive thread that parses UDP packets at wire speed.
 * Python pulls IQ samples per receiver via hpsdr_drain().
 *
 * Replaces the Python receive loop which caps at ~1524 pkt/s.
 * 8 receivers at 192 kHz requires ~9600 pkt/s — trivial for C.
 *
 * Compile:
 *   gcc -shared -O2 -fPIC -pthread -o libhpsdr_fast.so hpsdr_fast.c
 */

#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <unistd.h>
#include <pthread.h>
#include <dlfcn.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <netinet/in.h>
#include <arpa/inet.h>
#include <time.h>
#include <math.h>
#include <stdatomic.h>

#define MAX_RX        8
typedef void (*sc_feed_iq_fn)(void *, const double *, const double *, int);

#define RING_SIZE     (192000 * 16)  /* 16 seconds per receiver at 192 kHz.
                                      * Was 4 sec — measured 2.3% drops post
                                      * per-RX worker fix (commit f3a5640).
                                      * Bare-C vs live comparison showed
                                      * structurally different bit error
                                      * patterns (live = short fragments,
                                      * bare-C = continuous text), consistent
                                      * with periodic ring overflow during
                                      * decode bursts. 16 sec absorbs deeper
                                      * decode stalls. Memory: 16s × 192k ×
                                      * 16 bytes × 8 RX = 384 MB max. */
#define PKT_SIZE      1032
#define FRAME_SIZE    512
#define IQ_DATA_SIZE  504
#define COOKIE_0      0xEF
#define COOKIE_1      0xFE

typedef struct {
    double i[RING_SIZE];
    double q[RING_SIZE];
    volatile int write_pos;
    volatile int read_pos;
} RxRing;

/* Spectrum tap for the GUI feed: the drain worker copies what it feeds the scanner, while a
 * console watches; Python reads it for the waterfall.  One writer, one reader per receiver. */
#define TAP_SIZE (1 << 18)            /* 1.4 s at 192 kHz; Python reads every pass of its loop */
typedef struct {
    _Atomic float *i;                 /* relaxed atomics: the reader may meet the writer */
    _Atomic float *q;                 /* allocated by the first hpsdr_tap_enable */
    _Atomic uint64_t written;         /* samples ever written */
} Tap;

/* FT8 capture buffer — used in pairs for double-buffering */
#define FT8_BUF_CAP (192000 * 65)
typedef struct {
    float *i;
    float *q;
    int n;             /* valid samples in buffer */
    double t_first;    /* time of first sample (sec since epoch) */
} Ft8Buf;

typedef struct {
    int sock;
    int n_receivers;
    int sample_rate;
    int running;
    uint32_t sdr_ip;
    uint16_t sdr_port;
    uint16_t listen_port;
    uint32_t seq_tx;
    uint32_t seq_rx;
    int seq_initialized;
    uint64_t pkt_lost;
    /* Restart on silence: Red Pitaya's HPSDR firmware streams to one client, and any client's STOP
     * stops it. With no IQ for restart_after_s the receive thread sends the start sequence again
     * (0 = never). 2026-10-22: another program on the LAN stopped the radio and we heard nothing
     * for 11 hours. */
    double restart_after_s;
    volatile uint64_t restarts;
    uint32_t frequencies[MAX_RX];
    int lna_gain;

    RxRing rx[MAX_RX];
    pthread_t thread;
    pthread_mutex_t lock;

    uint8_t rx_enabled[MAX_RX]; /* only store samples for enabled receivers */

    /* FT8 capture — double-buffered. recv_thread writes samples linearly
     * to bufs[active] under per-RX mutex (held briefly per parse_frame call).
     * Python at minute boundary calls hpsdr_ft8_swap_read which atomically
     * swaps the active index, then memcpys the now-frozen snapshot. After
     * swap, only Python touches the snapshot — no data races, no memory
     * ordering subtleties. Replaces the previous ring buffer that produced
     * subtly corrupted data despite memory barriers. */
    struct {
        int enabled;
        double freq_hz;
        double center_hz;
        Ft8Buf bufs[2];
        int active;        /* recv_thread writes to bufs[active] */
        pthread_mutex_t mu;
        int mu_ready;      /* mu is created once and kept, so capture can go off and on */
    } ft8_cap[MAX_RX];

    /* Per-receiver scanner handles + function pointers + window for worker thread.
     * Each RX may use a different scanner backend (per-bin ITILA or PFB), each
     * with its own feed_iq + decode_ready entry points and envelope rate.
     * scanner_feed[rx]/scanner_decode[rx] = NULL means "no scanner attached
     * (or decode handled in Python)" — the worker skips that step for this RX. */
    void *scanners[MAX_RX];         /* ItilaSc or PfbSc per enabled receiver */
    sc_feed_iq_fn scanner_feed[MAX_RX];
    int (*scanner_decode[MAX_RX])(void *sc, int window_samples, void *results, int max);
    int window_samples_rx[MAX_RX];  /* envelope-samples per decode window, per RX */
    double iq_scale;                /* 8388608.0 */

    /* Result ring buffer — worker writes, Python reads */
    #define RESULT_MAX 256
    #define RESULT_SIZE 304   /* ScDecodeResult: 8+8+4+4+256+8 bytes, then n_words + word_snr[15] */
    uint8_t result_buf[RESULT_MAX * RESULT_SIZE];
    volatile int result_write;
    volatile int result_read;
    volatile int result_count;
    pthread_mutex_t result_lock;
    /* Decodes that found the result ring full, per receiver: not copied, so lost (hpsdr_result_drops;
     * sparkgap.py logs each new loss). The ring is shared by every band: a burst on one can push out
     * another's (cdub89/SparkGap#91 B4). */
    volatile uint64_t result_drops[MAX_RX];

    /* FT8 channelizer per band — 2-stage decimation like CW */
    #define FT8_RATE 4000
    #define FT8_DEC1 16       /* 192000 → 12000 */
    #define FT8_DEC2 3        /* 12000 → 4000 */
    #define FT8_WIN  (FT8_RATE * 60)  /* 60 seconds at 4000 sps */
    #define FT8_S1_LEN 32
    #define FT8_S2_LEN 32
    struct {
        int    enabled;
        double ft8_freq_hz;
        double center_hz;
        float  buf_i[FT8_RATE * 60];
        float  buf_q[FT8_RATE * 60];
        int    buf_n;
        double mix_phase;
        /* Stage 1: 192k→12k FIR delay line */
        double s1_dl_i[FT8_S1_LEN];
        double s1_dl_q[FT8_S1_LEN];
        int    s1_pos;
        int    s1_count;
        /* Stage 2: 12k→4k FIR delay line */
        double s2_dl_i[FT8_S2_LEN];
        double s2_dl_q[FT8_S2_LEN];
        int    s2_pos;
        int    s2_count;
    } ft8[MAX_RX];
    int  ft8_last_slot;         /* last 15-second slot we decoded */
    char ft8d_path[256];        /* path to ft8d binary */

    /* Per-RX worker threads: each handles its own ring + scanner +
     * decode for one receiver. Originally a single worker serialized
     * all RXs, but ITILA's per-channel Bayesian decode could stall one
     * RX long enough that the others' rings overflowed (measured 415M
     * sample drops vs 8M packets received in 4 min, ~50% loss). Per-RX
     * workers eliminate the cross-RX head-of-line blocking.
     *
     * 2026-05-24 update: ALSO split each per-RX worker into two threads:
     *   drain_threads[rx]  — drains ring + feeds scanner (fast loop)
     *   decode_threads[rx] — runs scanner_decode and pushes results
     * The scanner_decode call holds a coarse mutex inside libitila_scanner;
     * during 400-bin decode bursts that mutex was held ~24 s, starving the
     * drain side and causing ring overflow (feedback_bin_saturation_ceiling
     * 2026-04-26, observed again 2026-05-24 SNR=8 deploy).  Paired with the
     * itila_sc_decode_ready change to release the lock around dec_feed, the
     * thread split lets drain run concurrently with decode. */
    pthread_t drain_threads[MAX_RX];
    pthread_t decode_threads[MAX_RX];
    int worker_running;
    /* args for per-RX worker threads (must outlive the thread).
     * `h` is void* to avoid a forward-decl tangle with the typedef;
     * the worker casts it back to HpsdrFast*. */
    struct {
        void *h;
        int rx;
    } worker_arg[MAX_RX];

    /* stats */
    volatile uint64_t pkt_count;
    volatile uint64_t drop_count;

    Tap tap[MAX_RX];
    _Atomic int tap_on;
} HpsdrFast;

/* ---- ring buffer helpers ---- */
static inline int ring_avail(const RxRing *r) {
    int d = r->write_pos - r->read_pos;
    return d >= 0 ? d : d + RING_SIZE;
}

static inline int ring_free(const RxRing *r) {
    return RING_SIZE - 1 - ring_avail(r);
}

/* ---- send EP2 packet ---- */
static void send_ep2(HpsdrFast *h, const uint8_t *c0c4_f1, const uint8_t *c0c4_f2) {
    uint8_t pkt[PKT_SIZE];
    memset(pkt, 0, PKT_SIZE);
    pkt[0] = COOKIE_0; pkt[1] = COOKIE_1;
    pkt[2] = 0x01; pkt[3] = 0x02;
    pkt[4] = (h->seq_tx >> 24) & 0xFF;
    pkt[5] = (h->seq_tx >> 16) & 0xFF;
    pkt[6] = (h->seq_tx >>  8) & 0xFF;
    pkt[7] = (h->seq_tx      ) & 0xFF;
    h->seq_tx++;

    /* Frame 1 */
    pkt[8] = 0x7F; pkt[9] = 0x7F; pkt[10] = 0x7F;
    memcpy(pkt + 11, c0c4_f1, 5);

    /* Frame 2 */
    pkt[520] = 0x7F; pkt[521] = 0x7F; pkt[522] = 0x7F;
    memcpy(pkt + 523, c0c4_f2, 5);

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = h->sdr_ip;
    addr.sin_port = htons(h->sdr_port);
    sendto(h->sock, pkt, PKT_SIZE, 0, (struct sockaddr *)&addr, sizeof(addr));
}

/* ---- parse one IQ frame (504 bytes) ---- */
static void parse_frame(HpsdrFast *h, const uint8_t *iq_data, int n_rx) {
    /* Each group: n_rx × 6 bytes IQ + 2 bytes mic padding */
    int group_size = n_rx * 6 + 2;
    int n_groups = IQ_DATA_SIZE / group_size;

    /* Acquire FT8 capture mutex once per RX for the entire frame. Cheap
     * (uncontended), and ensures Python's swap sees a coherent snapshot. */
    int ft8_locked[MAX_RX] = {0};
    for (int rx = 0; rx < n_rx; rx++) {
        if (h->ft8_cap[rx].enabled) {
            pthread_mutex_lock(&h->ft8_cap[rx].mu);
            if (h->ft8_cap[rx].enabled) ft8_locked[rx] = 1;    /* not turned off while we waited */
            else pthread_mutex_unlock(&h->ft8_cap[rx].mu);
        }
    }

    for (int g = 0; g < n_groups; g++) {
        const uint8_t *gp = iq_data + g * group_size;
        for (int rx = 0; rx < n_rx; rx++) {
            if (!h->rx_enabled[rx]) continue;

            const uint8_t *s = gp + rx * 6;

            int32_t iv = (s[0] << 16) | (s[1] << 8) | s[2];
            if (iv >= 0x800000) iv -= 0x1000000;
            int32_t qv = (s[3] << 16) | (s[4] << 8) | s[5];
            if (qv >= 0x800000) qv -= 0x1000000;

            double fi =  (double)iv / 8388608.0;
            double fq = -(double)qv / 8388608.0;  /* negate Q (Pitaya convention) */

            /* FT8 capture: linear append to active buffer (no race —
             * Python swaps the active index before reading the snapshot). */
            if (ft8_locked[rx]) {
                Ft8Buf *b = &h->ft8_cap[rx].bufs[h->ft8_cap[rx].active];
                if (b->n < FT8_BUF_CAP) {
                    if (b->n == 0) {
                        struct timespec ts;
                        clock_gettime(CLOCK_REALTIME, &ts);
                        b->t_first = ts.tv_sec + ts.tv_nsec / 1e9;
                    }
                    b->i[b->n] = (float)iv;
                    b->q[b->n] = -(float)qv;
                    b->n++;
                }
            }

            RxRing *r = &h->rx[rx];
            if (ring_free(r) < 1) {
                h->drop_count++;
                continue;
            }
            int wp = r->write_pos;
            r->i[wp] = fi;
            r->q[wp] = fq;
            r->write_pos = (wp + 1) % RING_SIZE;
        }
    }

    for (int rx = 0; rx < n_rx; rx++) {
        if (ft8_locked[rx]) pthread_mutex_unlock(&h->ft8_cap[rx].mu);
    }
}

/* Samples per receiver in one EP6 packet (two frames of IQ groups). */
static int samples_per_pkt(int n_rx) {
    return 2 * (IQ_DATA_SIZE / (n_rx * 6 + 2));
}

/* k packets were lost: write k packets' worth of zero samples for every enabled receiver into
 * the FT8 capture and the ring, so a snapshot's sample count matches the time it spans and the
 * FT8 windows placed from the clock stay on their slots (hotairfred/SparkGap#80). */
static void fill_gap(HpsdrFast *h, uint32_t k, int n_rx) {
    uint64_t n = (uint64_t)k * samples_per_pkt(n_rx);
    for (int rx = 0; rx < n_rx; rx++) {
        if (!h->rx_enabled[rx]) continue;
        if (h->ft8_cap[rx].enabled) {
            pthread_mutex_lock(&h->ft8_cap[rx].mu);
            if (h->ft8_cap[rx].enabled) {              /* not turned off while we waited */
                Ft8Buf *b = &h->ft8_cap[rx].bufs[h->ft8_cap[rx].active];
                if (b->n == 0 && n > 0) {          /* the gap opens a snapshot: it began n samples ago */
                    struct timespec ts;
                    clock_gettime(CLOCK_REALTIME, &ts);
                    b->t_first = ts.tv_sec + ts.tv_nsec / 1e9 - (double)n / h->sample_rate;
                }
                for (uint64_t j = 0; j < n && b->n < FT8_BUF_CAP; j++) {
                    b->i[b->n] = 0.0f;
                    b->q[b->n] = 0.0f;
                    b->n++;
                }
            }
            pthread_mutex_unlock(&h->ft8_cap[rx].mu);
        }
        RxRing *r = &h->rx[rx];
        for (uint64_t j = 0; j < n; j++) {
            if (ring_free(r) < 1) {
                h->drop_count += n - j;
                break;
            }
            int wp = r->write_pos;
            r->i[wp] = 0.0;
            r->q[wp] = 0.0;
            r->write_pos = (wp + 1) % RING_SIZE;
        }
    }
}

/* ---- receive thread ---- */
#define BATCH_SIZE 64

static double now_mono(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

static void send_start(HpsdrFast *h);

static void *recv_thread(void *arg) {
    HpsdrFast *h = (HpsdrFast *)arg;
    uint8_t buf[2048];
    double last_iq = now_mono();

    while (__atomic_load_n(&h->running, __ATOMIC_ACQUIRE)) {
        if (h->restart_after_s > 0 && now_mono() - last_iq >= h->restart_after_s) {
            h->restarts++;
            h->seq_initialized = 0;
            send_start(h);                 /* the radio went quiet: ask it to stream again (~0.3 s) */
            last_iq = now_mono();          /* and again after another restart_after_s */
        }
        int len = recv(h->sock, buf, sizeof(buf), 0);   /* -1 on the 200 ms timeout */
        if (len < PKT_SIZE) continue;
        if (buf[0] != COOKIE_0 || buf[1] != COOKIE_1 ||
            buf[2] != 0x01 || buf[3] != 0x06) continue;

        last_iq = now_mono();
        h->pkt_count++;
        /* EP6 sequence number: count lost packets and keep their time (#80).  A duplicate or a
         * late packet (its time is already filled) is dropped; a jump of more than a second either
         * way (the radio restarted, a long outage) resyncs without filling. */
        uint32_t seq = ((uint32_t)buf[4] << 24) | ((uint32_t)buf[5] << 16)
                     | ((uint32_t)buf[6] << 8) | (uint32_t)buf[7];
        if (h->seq_initialized) {
            uint32_t ahead = seq - h->seq_rx;                 /* 1 in order; wraps at 2^32 */
            uint32_t max_gap = (uint32_t)(h->sample_rate / samples_per_pkt(h->n_receivers));
            if (ahead == 0 || h->seq_rx - seq <= max_gap)
                continue;
            if (ahead > 1 && ahead - 1 <= max_gap) {
                h->pkt_lost += ahead - 1;
                fill_gap(h, ahead - 1, h->n_receivers);
            }
        }
        h->seq_rx = seq;
        h->seq_initialized = 1;
        parse_frame(h, buf + 16, h->n_receivers);
        parse_frame(h, buf + 528, h->n_receivers);
    }
    return NULL;
}

/* ---- public API ---- */

/* listen_port: the local UDP port to receive on. hpsdr_create() binds the same port it sends to, so a
 * SparkGap can't share a computer with hpsdr_proxy.py on that port (it takes the proxy's packets); a
 * listener behind the proxy uses its own. */
HpsdrFast *hpsdr_create_listen(const char *ip, int port, int listen_port, int n_receivers,
                               int sample_rate, int lna_gain) {
    HpsdrFast *h = (HpsdrFast *)calloc(1, sizeof(HpsdrFast));
    if (!h) return NULL;

    h->n_receivers = n_receivers > MAX_RX ? MAX_RX : n_receivers;
    h->sample_rate = sample_rate;
    h->lna_gain = lna_gain;
    h->sdr_ip = inet_addr(ip);
    h->sdr_port = port;
    h->listen_port = listen_port > 0 ? listen_port : port;
    h->seq_tx = 0;
    h->restart_after_s = 30.0;

    for (int i = 0; i < MAX_RX; i++)
        h->frequencies[i] = 7000000;

    h->sock = socket(AF_INET, SOCK_DGRAM, 0);
    if (h->sock < 0) { free(h); return NULL; }

    int optval = 1;
    setsockopt(h->sock, SOL_SOCKET, SO_REUSEADDR, &optval, sizeof(optval));
    int rcvbuf = 32 * 1024 * 1024;
    setsockopt(h->sock, SOL_SOCKET, SO_RCVBUF, &rcvbuf, sizeof(rcvbuf));

    struct sockaddr_in bind_addr;
    memset(&bind_addr, 0, sizeof(bind_addr));
    bind_addr.sin_family = AF_INET;
    bind_addr.sin_addr.s_addr = INADDR_ANY;
    bind_addr.sin_port = htons(h->listen_port);
    if (bind(h->sock, (struct sockaddr *)&bind_addr, sizeof(bind_addr)) < 0) {
        close(h->sock);
        free(h);
        return NULL;
    }

    /* Receive timeout: with no packets arriving (radio off, cable out, IP moved) recv() would
     * block forever and hpsdr_stop() could never join the receive thread. 200 ms lets the loop
     * see running = 0; a live radio sends hundreds of packets a second, so it costs nothing. */
    struct timeval tv = { .tv_sec = 0, .tv_usec = 200000 };
    setsockopt(h->sock, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));

    pthread_mutex_init(&h->lock, NULL);
    return h;
}

HpsdrFast *hpsdr_create(const char *ip, int port, int n_receivers,
                         int sample_rate, int lna_gain) {
    return hpsdr_create_listen(ip, port, port, n_receivers, sample_rate, lna_gain);
}

/* C0 of a receiver's NCO frequency register (HPSDR Protocol 1, C0 =
 * address << 1). RX1..RX7 are addresses 2..8 (C0 0x04..0x10), but RX8 is
 * address 0x12 (C0 0x24): address 9 (C0 0x12) is drive level / Alex
 * filters. The Red Pitaya HPSDR receiver (sdr-receiver-hpsdr.c) maps C0
 * 36/37 to rx_freq[7] and leaves every receiver at 600 kHz until told. */
static uint8_t rx_freq_c0(int rx_index) {
    return rx_index == 7 ? 0x24 : (uint8_t)((rx_index + 2) * 2);
}

void hpsdr_set_freq(HpsdrFast *h, int rx_index, uint32_t freq_hz) {
    if (rx_index >= 0 && rx_index < MAX_RX) {
        /* -3.9 ppm frequency calibration for Red Pitaya STEMlab 125-14 */
        h->frequencies[rx_index] = (uint32_t)(freq_hz * 0.9999961);
        h->rx_enabled[rx_index] = 1;
    }
}

void hpsdr_start(HpsdrFast *h) {
    /* Idempotent guard (2026-09-21, L1 via WX7V review). SparkGap.start()
     * and SparkGap.run() BOTH call receiver.start() -> hpsdr_start() in the
     * multi-band (use_c) production path. Without this guard the second call
     * spawns a SECOND recv_thread on the same UDP socket: the kernel then
     * splits the HPSDR packet stream ~50/50 between the two threads, both
     * call parse_frame() into the same ring unsynchronized, and h->thread is
     * overwritten so thread #1 leaks and never joins on stop(). Corrupts the
     * LIVE IQ only (file mode never calls this) -> prime suspect for the
     * recorded-36/min vs live-~5/min delivery gap. Matches the existing
     * hpsdr_start_worker() worker_running guard. Freqs are set before the
     * first call (sparkgap.py:6599), so the redundant call is pure no-op. */
    if (h->running) return;
    h->seq_initialized = 0;       /* a new stream: its first packet sets the sequence */
    send_start(h);

    /* Start receive thread */
    h->running = 1;
    pthread_create(&h->thread, NULL, recv_thread, h);
}

/* Config, every receiver's frequency, the start command, config again. hpsdr_start sends it once;
 * the receive thread sends it again when the radio goes quiet. */
static void send_start(HpsdrFast *h) {
    /* Speed bits: 0=48k, 1=96k, 2=192k, 3=384k */
    int speed = 0;
    if (h->sample_rate >= 384000) speed = 3;
    else if (h->sample_rate >= 192000) speed = 2;
    else if (h->sample_rate >= 96000) speed = 1;

    int n_rx_bits = (h->n_receivers - 1) & 0x07;

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = h->sdr_ip;
    addr.sin_port = htons(h->sdr_port);

    /* Config: speed + n_receivers + duplex
     * C4: bit 2 = duplex, bits 5:3 = n_receivers - 1 */
    uint8_t config[5] = { 0x00, (uint8_t)speed, 0x00, 0x00,
                          (uint8_t)((1 << 2) | (n_rx_bits << 3)) };
    /* LNA gain */
    uint8_t lna[5] = { 0x14, 0x00, 0x00, 0x00, (uint8_t)(h->lna_gain & 0x7F) };

    /* Send config BEFORE start — Pitaya needs speed/n_rx set first */
    send_ep2(h, config, lna);
    usleep(50000);

    /* Set frequencies — send each twice with delay for reliability. Only the receivers set with
     * hpsdr_set_freq: on a shared radio (hpsdr_proxy.py) the others are someone else's. */
    for (int i = 0; i < h->n_receivers; i++) {
        if (!h->rx_enabled[i]) continue;
        uint8_t freq[5];
        freq[0] = rx_freq_c0(i);
        uint32_t f = h->frequencies[i];
        freq[1] = (f >> 24) & 0xFF;
        freq[2] = (f >> 16) & 0xFF;
        freq[3] = (f >>  8) & 0xFF;
        freq[4] = (f      ) & 0xFF;
        send_ep2(h, config, freq);
        usleep(50000);
        send_ep2(h, config, freq);
        usleep(50000);
    }

    /* Send start command */
    uint8_t start_pkt[64];
    memset(start_pkt, 0, sizeof(start_pkt));
    start_pkt[0] = COOKIE_0; start_pkt[1] = COOKIE_1;
    start_pkt[2] = 0x04; start_pkt[3] = 0x01;
    sendto(h->sock, start_pkt, 64, 0, (struct sockaddr *)&addr, sizeof(addr));
    usleep(100000);

    /* Send config again after start to ensure it takes */
    send_ep2(h, config, lna);
    usleep(10000);
}

/* Seconds without IQ before the start sequence is sent again; 0 turns it off. */
void hpsdr_set_restart_after(HpsdrFast *h, double seconds) { h->restart_after_s = seconds; }
uint64_t hpsdr_restarts(HpsdrFast *h) { return h->restarts; }

static void *drain_worker(void *arg);
static void *decode_worker(void *arg);

void hpsdr_set_scanner(HpsdrFast *h, int rx_index, void *scanner_handle,
                        sc_feed_iq_fn feed_fn, double scale) {
    if (rx_index >= 0 && rx_index < MAX_RX) {
        h->scanners[rx_index]     = scanner_handle;
        h->scanner_feed[rx_index] = feed_fn;
        h->iq_scale = scale;
    }
}

/* Per-RX decode setup.  Lets one RX use the C decode loop (legacy ITILA path)
 * while another uses Python decode (e.g. PFB scanner with a different envelope
 * rate / struct layout).  Pass decode_fn=NULL to skip C decode for this RX. */
void hpsdr_set_rx_decode(HpsdrFast *h, int rx_index,
                         int (*decode_fn)(void *, int, void *, int),
                         int window_samples) {
    if (rx_index < 0 || rx_index >= MAX_RX) return;
    h->scanner_decode[rx_index]  = decode_fn;
    h->window_samples_rx[rx_index] = window_samples;
}

/* ---- FT8 setup and decode ---- */

void hpsdr_set_ft8(HpsdrFast *h, int rx_index, double ft8_freq_hz,
                    double center_hz, const char *ft8d_path) {
    if (rx_index < 0 || rx_index >= MAX_RX) return;
    h->ft8[rx_index].enabled = 1;
    h->ft8[rx_index].ft8_freq_hz = ft8_freq_hz;
    h->ft8[rx_index].center_hz = center_hz;
    h->ft8[rx_index].buf_n = 0;
    h->ft8[rx_index].mix_phase = 0;
    h->ft8[rx_index].s1_pos = 0;
    h->ft8[rx_index].s1_count = 0;
    h->ft8[rx_index].s2_pos = 0;
    h->ft8[rx_index].s2_count = 0;
    memset(h->ft8[rx_index].s1_dl_i, 0, sizeof(h->ft8[rx_index].s1_dl_i));
    memset(h->ft8[rx_index].s1_dl_q, 0, sizeof(h->ft8[rx_index].s1_dl_q));
    memset(h->ft8[rx_index].s2_dl_i, 0, sizeof(h->ft8[rx_index].s2_dl_i));
    memset(h->ft8[rx_index].s2_dl_q, 0, sizeof(h->ft8[rx_index].s2_dl_q));
    if (ft8d_path)
        strncpy(h->ft8d_path, ft8d_path, sizeof(h->ft8d_path) - 1);
}

/* FT8 2-stage FIR coefficients (scipy.signal.firwin) */
static const double ft8_s1[32] = {
    0.0001941042, 0.0006868266, 0.0015712643, 0.0031632958,
    0.0057532538, 0.0095608923, 0.0146958011, 0.0211287766,
    0.0286784589, 0.0370157426, 0.0456862828, 0.0541491260,
    0.0618274047, 0.0681654164, 0.0726854808, 0.0750378728,
    0.0750378728, 0.0726854808, 0.0681654164, 0.0618274047,
    0.0541491260, 0.0456862828, 0.0370157426, 0.0286784589,
    0.0211287766, 0.0146958011, 0.0095608923, 0.0057532538,
    0.0031632958, 0.0015712643, 0.0006868266, 0.0001941042,
};
static const double ft8_s2[32] = {
    0.0014602599, 0.0017446978, 0.0004315304, -0.0029179815,
    -0.0060836525, -0.0040731620, 0.0057699424, 0.0173542913,
    0.0168637213, -0.0050078389, -0.0381991061, -0.0516539187,
    -0.0126174382, 0.0846211315, 0.2046726384, 0.2876348849,
    0.2876348849, 0.2046726384, 0.0846211315, -0.0126174382,
    -0.0516539187, -0.0381991061, -0.0050078389, 0.0168637213,
    0.0173542913, 0.0057699424, -0.0040731620, -0.0060836525,
    -0.0029179815, 0.0004315304, 0.0017446978, 0.0014602599,
};

static inline double fir_conv(const double *dl, int pos, const double *h, int len) {
    double acc = 0;
    for (int j = 0; j < len; j++)
        acc += dl[(pos + j) % len] * h[j];
    return acc;
}

/* Feed raw IQ samples into FT8 channelizer — 2-stage decimation */
static void ft8_feed(HpsdrFast *h, int rx, const double *i_arr,
                      const double *q_arr, int n, double scale) {
    if (!h->ft8[rx].enabled) return;

    double offset_hz = h->ft8[rx].ft8_freq_hz - h->ft8[rx].center_hz;
    double phase = h->ft8[rx].mix_phase;
    double step = 2.0 * M_PI * offset_hz / 192000.0;

    for (int k = 0; k < n; k++) {
        /* Mix to FT8 baseband */
        double ci = cos(phase), si = sin(phase);
        double ii = i_arr[k], qi = q_arr[k];
        double mi = ii * ci + qi * si;
        double mq = -ii * si + qi * ci;
        phase += step;

        /* Stage 1: FIR + decimate 16:1 → 12 kHz */
        int p1 = h->ft8[rx].s1_pos;
        h->ft8[rx].s1_dl_i[p1] = mi;
        h->ft8[rx].s1_dl_q[p1] = mq;
        h->ft8[rx].s1_pos = (p1 + 1) % FT8_S1_LEN;
        h->ft8[rx].s1_count++;

        if (h->ft8[rx].s1_count % FT8_DEC1 != 0) continue;
        double o1_i = fir_conv(h->ft8[rx].s1_dl_i, h->ft8[rx].s1_pos, ft8_s1, FT8_S1_LEN);
        double o1_q = fir_conv(h->ft8[rx].s1_dl_q, h->ft8[rx].s1_pos, ft8_s1, FT8_S1_LEN);

        /* Stage 2: FIR + decimate 3:1 → 4 kHz */
        int p2 = h->ft8[rx].s2_pos;
        h->ft8[rx].s2_dl_i[p2] = o1_i;
        h->ft8[rx].s2_dl_q[p2] = o1_q;
        h->ft8[rx].s2_pos = (p2 + 1) % FT8_S2_LEN;
        h->ft8[rx].s2_count++;

        if (h->ft8[rx].s2_count % FT8_DEC2 != 0) continue;
        double o2_i = fir_conv(h->ft8[rx].s2_dl_i, h->ft8[rx].s2_pos, ft8_s2, FT8_S2_LEN);
        double o2_q = fir_conv(h->ft8[rx].s2_dl_q, h->ft8[rx].s2_pos, ft8_s2, FT8_S2_LEN);

        /* Store 4 kHz sample — scale to match ft8d expected amplitude */
        int bn = h->ft8[rx].buf_n;
        if (bn < FT8_WIN) {
            h->ft8[rx].buf_i[bn] = (float)o2_i;
            h->ft8[rx].buf_q[bn] = (float)o2_q;
            h->ft8[rx].buf_n = bn + 1;
        }
    }
    while (phase > 2.0 * M_PI) phase -= 2.0 * M_PI;
    while (phase < -2.0 * M_PI) phase += 2.0 * M_PI;
    h->ft8[rx].mix_phase = phase;
}

/* Dump rolling 60-second window every 15 seconds */
static void ft8_check_decode(HpsdrFast *h) {
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    int slot = (int)(ts.tv_sec) / 15;
    if (slot == h->ft8_last_slot) return;
    h->ft8_last_slot = slot;

    int target = FT8_RATE * 60;  /* 240000 samples */

    for (int rx = 0; rx < MAX_RX; rx++) {
        if (!h->ft8[rx].enabled) continue;
        int bn = h->ft8[rx].buf_n;
        if (bn < target) continue;  /* need 60 seconds */

        /* Write last 60 seconds from the rolling buffer */
        char fname[128];
        snprintf(fname, sizeof(fname), "/tmp/ft8_rx%d.c2", rx);
        FILE *fp = fopen(fname, "wb");
        if (!fp) continue;

        double dial = h->ft8[rx].ft8_freq_hz;
        fwrite(&dial, 1, 8, fp);

        int start = bn - target;
        for (int k = start; k < start + target; k++) {
            fwrite(&h->ft8[rx].buf_i[k], sizeof(float), 1, fp);
            fwrite(&h->ft8[rx].buf_q[k], sizeof(float), 1, fp);
        }
        fclose(fp);

        /* Compact buffer — keep last 60 seconds */
        if (bn > target) {
            int keep = target;  /* keep a full window for overlap */
            memmove(h->ft8[rx].buf_i, h->ft8[rx].buf_i + bn - keep,
                    keep * sizeof(float));
            memmove(h->ft8[rx].buf_q, h->ft8[rx].buf_q + bn - keep,
                    keep * sizeof(float));
            h->ft8[rx].buf_n = keep;
        }

        /* Spawn ft8d */
        if (h->ft8d_path[0]) {
            char cmd[384];
            snprintf(cmd, sizeof(cmd), "%s %s >> /tmp/ft8_spots.log 2>/dev/null &",
                     h->ft8d_path, fname);
            (void)system(cmd);
        }
    }
}

void hpsdr_set_decode(HpsdrFast *h,
                       int (*decode_fn)(void*, int, void*, int),
                       int window_samples) {
    /* Legacy single-decode setter — fans out to every RX so existing
     * callers stay working.  Use hpsdr_set_rx_decode for per-RX setup
     * (e.g. PFB scanner needs decode handled in Python). */
    for (int i = 0; i < MAX_RX; i++) {
        h->scanner_decode[i]    = decode_fn;
        h->window_samples_rx[i] = window_samples;
    }
}

void hpsdr_start_worker(HpsdrFast *h) {
    if (h->worker_running) return;
    pthread_mutex_init(&h->result_lock, NULL);
    h->result_write = 0;
    h->result_read = 0;
    h->result_count = 0;
    h->worker_running = 1;
    /* Spawn TWO workers per receiver: drain (ring -> scanner_feed, fast)
     * and decode (scanner_decode -> results, slow).  The split lets the
     * decode side hold the scanner mutex while drain runs concurrently;
     * paired with itila_sc_decode_ready releasing the lock around its
     * dec_feed call, the ring stays empty during decode bursts.  See
     * feedback_bin_saturation_ceiling.md + the 2026-05-24 split. */
    for (int rx = 0; rx < h->n_receivers; rx++) {
        h->worker_arg[rx].h = h;
        h->worker_arg[rx].rx = rx;
        pthread_create(&h->drain_threads[rx], NULL,
                       drain_worker, &h->worker_arg[rx]);
        pthread_create(&h->decode_threads[rx], NULL,
                       decode_worker, &h->worker_arg[rx]);
    }
}

void hpsdr_stop_worker(HpsdrFast *h) {
    if (!h->worker_running) return;
    h->worker_running = 0;
    for (int rx = 0; rx < h->n_receivers; rx++) {
        pthread_join(h->drain_threads[rx], NULL);
        pthread_join(h->decode_threads[rx], NULL);
    }
}

void hpsdr_stop(HpsdrFast *h) {
    hpsdr_stop_worker(h);
    __atomic_store_n(&h->running, 0, __ATOMIC_RELEASE);
    pthread_join(h->thread, NULL);   /* returns within the 200 ms receive timeout */

    /* Send stop */
    uint8_t stop_pkt[64];
    memset(stop_pkt, 0, sizeof(stop_pkt));
    stop_pkt[0] = COOKIE_0; stop_pkt[1] = COOKIE_1;
    stop_pkt[2] = 0x04; stop_pkt[3] = 0x00;
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = h->sdr_ip;
    addr.sin_port = htons(h->sdr_port);
    sendto(h->sock, stop_pkt, 64, 0, (struct sockaddr *)&addr, sizeof(addr));
}

void hpsdr_destroy(HpsdrFast *h) {
    if (!h) return;
    if (h->running) hpsdr_stop(h);
    close(h->sock);
    pthread_mutex_destroy(&h->lock);
    for (int i = 0; i < MAX_RX; i++) {
        free(h->ft8_cap[i].bufs[0].i);
        free(h->ft8_cap[i].bufs[0].q);
        free(h->ft8_cap[i].bufs[1].i);
        free(h->ft8_cap[i].bufs[1].q);
        if (h->ft8_cap[i].mu_ready) pthread_mutex_destroy(&h->ft8_cap[i].mu);
        free((void *)h->tap[i].i);
        free((void *)h->tap[i].q);
    }
    free(h);
}

int hpsdr_drain(HpsdrFast *h, int rx_index, double *i_out, double *q_out, int max_n) {
    if (rx_index < 0 || rx_index >= h->n_receivers) return 0;
    RxRing *r = &h->rx[rx_index];
    int avail = ring_avail(r);
    int n = avail < max_n ? avail : max_n;
    int rp = r->read_pos;
    for (int k = 0; k < n; k++) {
        i_out[k] = r->i[rp];
        q_out[k] = r->q[rp];
        rp = (rp + 1) % RING_SIZE;
    }
    r->read_pos = rp;
    return n;
}

/* ---- drain thread: one per RX.  Drains the IQ ring and feeds the
 * scanner (fast path — scanner_feed only touches env buffers, holds the
 * scanner mutex very briefly).  Runs concurrent with decode_worker which
 * holds the scanner mutex longer during dec_feed calls.  The split is
 * what prevents the ~24 s ring-overflow lockout observed pre-split. */
static void *drain_worker(void *arg) {
    struct { void *h; int rx; } *wa = arg;
    HpsdrFast *h = (HpsdrFast *)wa->h;
    int rx = wa->rx;
    #define WCHUNK 19200  /* 100ms at 192 kHz */
    double i_tmp[WCHUNK], q_tmp[WCHUNK];

    while (h->worker_running) {
        int did_work = 0;

        if (h->rx_enabled[rx] && h->scanners[rx] && h->scanner_feed[rx]) {
            RxRing *r = &h->rx[rx];
            int avail = ring_avail(r);
            while (avail > 0) {
                int n = avail < WCHUNK ? avail : WCHUNK;
                int rp = r->read_pos;
                for (int k = 0; k < n; k++) {
                    i_tmp[k] = r->i[rp] * h->iq_scale;
                    q_tmp[k] = r->q[rp] * h->iq_scale;
                    rp = (rp + 1) % RING_SIZE;
                }
                r->read_pos = rp;
                h->scanner_feed[rx](h->scanners[rx], i_tmp, q_tmp, n);
                if (atomic_load_explicit(&h->tap_on, memory_order_acquire)) {
                    Tap *t = &h->tap[rx];
                    uint64_t w = atomic_load_explicit(&t->written, memory_order_relaxed);
                    for (int k = 0; k < n; k++) {
                        atomic_store_explicit(&t->i[(w + k) & (TAP_SIZE - 1)], (float)i_tmp[k],
                                              memory_order_relaxed);
                        atomic_store_explicit(&t->q[(w + k) & (TAP_SIZE - 1)], (float)q_tmp[k],
                                              memory_order_relaxed);
                    }
                    atomic_store_explicit(&t->written, w + n, memory_order_release);
                }
                did_work = 1;
                avail = ring_avail(r);
            }
        }

        if (!did_work) usleep(5000); /* 5ms idle sleep */
    }
    return NULL;
    #undef WCHUNK
}

/* ---- decode thread: one per RX.  Calls scanner_decode and pushes
 * results to the cross-RX result buffer.  scanner_decode may hold the
 * scanner mutex for a while (the dec_feed loop) but releases it around
 * each dec_feed invocation so the drain thread can refill env buffers
 * concurrently.  scanner_decode[rx] may be NULL if Python handles
 * decode for this RX (e.g. PFB scanner) — in that case this thread
 * does nothing but the drain thread still runs. */
static void *decode_worker(void *arg) {
    struct { void *h; int rx; } *wa = arg;
    HpsdrFast *h = (HpsdrFast *)wa->h;
    int rx = wa->rx;
    uint8_t dec_buf[64 * RESULT_SIZE];

    while (h->worker_running) {
        int did_work = 0;

        if (h->rx_enabled[rx] && h->scanners[rx]
                && h->scanner_decode[rx] && h->window_samples_rx[rx] > 0) {
            int n_dec = h->scanner_decode[rx](h->scanners[rx],
                                           h->window_samples_rx[rx],
                                           dec_buf, 64);
            if (n_dec > 0) {
                pthread_mutex_lock(&h->result_lock);
                for (int d = 0; d < n_dec; d++) {
                    if (h->result_count >= RESULT_MAX) {
                        h->result_drops[rx] += (uint64_t)(n_dec - d);
                        break;
                    }
                    int wp = h->result_write;
                    memcpy(h->result_buf + wp * RESULT_SIZE,
                           dec_buf + d * RESULT_SIZE, RESULT_SIZE);
                    h->result_write = (wp + 1) % RESULT_MAX;
                    h->result_count++;
                }
                pthread_mutex_unlock(&h->result_lock);
                did_work = 1;
            }
        }

        if (!did_work) usleep(20000); /* 20ms idle — decode-side polls
                                       * less aggressively than drain */
    }
    return NULL;
}

/* Poll decoded results — called from Python */
int hpsdr_poll_results(HpsdrFast *h, void *out_buf, int max_results) {
    pthread_mutex_lock(&h->result_lock);
    int n = h->result_count < max_results ? h->result_count : max_results;
    for (int i = 0; i < n; i++) {
        int rp = h->result_read;
        memcpy((uint8_t *)out_buf + i * RESULT_SIZE,
               h->result_buf + rp * RESULT_SIZE, RESULT_SIZE);
        h->result_read = (rp + 1) % RESULT_MAX;
        h->result_count--;
    }
    pthread_mutex_unlock(&h->result_lock);
    return n;
}

/* Drain ring buffer and feed directly to scanner — pure C, no Python */

int hpsdr_drain_to_scanner(HpsdrFast *h, int rx_index,
                            void *scanner_handle, double scale,
                            sc_feed_iq_fn feed_fn) {
    if (rx_index < 0 || rx_index >= h->n_receivers || !scanner_handle || !feed_fn) return 0;

    RxRing *r = &h->rx[rx_index];
    int avail = ring_avail(r);
    if (avail == 0) return 0;

    #define CHUNK 19200  /* 100ms at 192 kHz */
    double i_tmp[CHUNK], q_tmp[CHUNK];
    int total = 0;

    while (avail > 0) {
        int n = avail < CHUNK ? avail : CHUNK;
        int rp = r->read_pos;
        for (int k = 0; k < n; k++) {
            i_tmp[k] = r->i[rp] * scale;
            q_tmp[k] = r->q[rp] * scale;
            rp = (rp + 1) % RING_SIZE;
        }
        r->read_pos = rp;
        feed_fn(scanner_handle, i_tmp, q_tmp, n);
        total += n;
        avail = ring_avail(r);
    }
    return total;
    #undef CHUNK
}

int hpsdr_available(HpsdrFast *h, int rx_index) {
    if (rx_index < 0 || rx_index >= h->n_receivers) return 0;
    return ring_avail(&h->rx[rx_index]);
}

/* Enable FT8 capture on this receiver. Allocates two 65-second IQ
 * buffers (~100 MB total per RX) for double-buffering. Idempotent;
 * safe to call again to reset. */
void hpsdr_enable_ft8(HpsdrFast *h, int rx, double ft8_freq, double center_freq) {
    if (rx < 0 || rx >= MAX_RX) return;
    if (!h->ft8_cap[rx].bufs[0].i) {
        h->ft8_cap[rx].bufs[0].i = (float *)calloc(FT8_BUF_CAP, sizeof(float));
        h->ft8_cap[rx].bufs[0].q = (float *)calloc(FT8_BUF_CAP, sizeof(float));
        h->ft8_cap[rx].bufs[1].i = (float *)calloc(FT8_BUF_CAP, sizeof(float));
        h->ft8_cap[rx].bufs[1].q = (float *)calloc(FT8_BUF_CAP, sizeof(float));
        if (!h->ft8_cap[rx].bufs[0].i || !h->ft8_cap[rx].bufs[0].q ||
            !h->ft8_cap[rx].bufs[1].i || !h->ft8_cap[rx].bufs[1].q) {
            for (int k = 0; k < 2; k++) {
                free(h->ft8_cap[rx].bufs[k].i);
                free(h->ft8_cap[rx].bufs[k].q);
                h->ft8_cap[rx].bufs[k].i = h->ft8_cap[rx].bufs[k].q = NULL;
            }
            return;
        }
        if (!h->ft8_cap[rx].mu_ready) {
            pthread_mutex_init(&h->ft8_cap[rx].mu, NULL);
            h->ft8_cap[rx].mu_ready = 1;
        }
    }
    pthread_mutex_lock(&h->ft8_cap[rx].mu);
    h->ft8_cap[rx].freq_hz = ft8_freq;
    h->ft8_cap[rx].center_hz = center_freq;
    h->ft8_cap[rx].active = 0;
    h->ft8_cap[rx].bufs[0].n = 0;
    h->ft8_cap[rx].bufs[0].t_first = 0;
    h->ft8_cap[rx].bufs[1].n = 0;
    h->ft8_cap[rx].bufs[1].t_first = 0;
    h->ft8_cap[rx].enabled = 1;
    pthread_mutex_unlock(&h->ft8_cap[rx].mu);
}

/* Turn capture off on this receiver and free its buffers (cdub89/SparkGap#32). Call it from the
 * thread that calls hpsdr_ft8_swap_read; the receive thread re-checks enabled under the lock. */
void hpsdr_disable_ft8(HpsdrFast *h, int rx) {
    if (rx < 0 || rx >= MAX_RX || !h->ft8_cap[rx].mu_ready) return;
    float *p[4];
    pthread_mutex_lock(&h->ft8_cap[rx].mu);
    h->ft8_cap[rx].enabled = 0;
    p[0] = h->ft8_cap[rx].bufs[0].i;
    p[1] = h->ft8_cap[rx].bufs[0].q;
    p[2] = h->ft8_cap[rx].bufs[1].i;
    p[3] = h->ft8_cap[rx].bufs[1].q;
    for (int k = 0; k < 2; k++) {
        h->ft8_cap[rx].bufs[k].i = h->ft8_cap[rx].bufs[k].q = NULL;
        h->ft8_cap[rx].bufs[k].n = 0;
    }
    pthread_mutex_unlock(&h->ft8_cap[rx].mu);
    for (int k = 0; k < 4; k++) free(p[k]);
}

/* Atomically swap the active buffer and copy the now-frozen snapshot.
 * After the swap completes, recv_thread writes to the new active buffer
 * and Python owns the snapshot exclusively (no concurrent writers).
 * Returns number of samples copied. *t_first_out (if non-NULL) gets the
 * wall-clock time of the first sample. */
int hpsdr_ft8_swap_read(HpsdrFast *h, int rx,
                         float *i_out, float *q_out, int max_n,
                         double *t_first_out) {
    if (rx < 0 || rx >= MAX_RX || !h->ft8_cap[rx].enabled) return 0;
    if (!h->ft8_cap[rx].bufs[0].i) return 0;

    pthread_mutex_lock(&h->ft8_cap[rx].mu);
    int prev_active = h->ft8_cap[rx].active;
    int new_active = 1 - prev_active;
    h->ft8_cap[rx].bufs[new_active].n = 0;
    h->ft8_cap[rx].bufs[new_active].t_first = 0;
    h->ft8_cap[rx].active = new_active;
    pthread_mutex_unlock(&h->ft8_cap[rx].mu);

    /* bufs[prev_active] is now frozen — recv_thread writes to bufs[new_active] */
    Ft8Buf *b = &h->ft8_cap[rx].bufs[prev_active];
    int n = b->n < max_n ? b->n : max_n;
    if (n > 0) {
        memcpy(i_out, b->i, n * sizeof(float));
        memcpy(q_out, b->q, n * sizeof(float));
    }
    if (t_first_out) *t_first_out = b->t_first;
    return n;
}

/* Diagnostic: non-destructive snapshot of the active FT8 capture buffer.
 * Unlike hpsdr_ft8_swap_read this does NOT swap or reset, so the FT8
 * minute thread's swap timing is unaffected. Use for ad-hoc IQ recording
 * (e.g. to replay through sparkgap.py --file and isolate live-vs-
 * recorded decoder behavior). Holds the per-RX FT8 mutex for the memcpy;
 * recv_thread parks briefly during that window. */
int hpsdr_iq_snapshot_read(HpsdrFast *h, int rx,
                           float *i_out, float *q_out, int max_n,
                           double *t_first_out) {
    if (rx < 0 || rx >= MAX_RX || !h->ft8_cap[rx].enabled) return 0;
    if (!h->ft8_cap[rx].bufs[0].i) return 0;
    pthread_mutex_lock(&h->ft8_cap[rx].mu);
    int active = h->ft8_cap[rx].active;
    Ft8Buf *b = &h->ft8_cap[rx].bufs[active];
    int n = b->n < max_n ? b->n : max_n;
    if (n > 0) {
        memcpy(i_out, b->i, n * sizeof(float));
        memcpy(q_out, b->q, n * sizeof(float));
    }
    if (t_first_out) *t_first_out = b->t_first;
    pthread_mutex_unlock(&h->ft8_cap[rx].mu);
    return n;
}

uint64_t hpsdr_pkt_count(HpsdrFast *h) { return h->pkt_count; }
uint64_t hpsdr_drop_count(HpsdrFast *h) { return h->drop_count; }
uint64_t hpsdr_result_drops(HpsdrFast *h, int rx) {
    return (rx >= 0 && rx < MAX_RX) ? h->result_drops[rx] : 0;
}
uint64_t hpsdr_pkt_lost(HpsdrFast *h) { return h->pkt_lost; }
int hpsdr_n_receivers(HpsdrFast *h) { return h->n_receivers; }

/* Start (on) or stop copying drained IQ into the spectrum taps.  Buffers are allocated on the
 * first start and kept until hpsdr_destroy.  Returns 0, or -1 when memory runs out. */
int hpsdr_tap_enable(HpsdrFast *h, int on) {
    if (on) {
        for (int rx = 0; rx < h->n_receivers; rx++) {
            Tap *t = &h->tap[rx];
            if (t->i) continue;
            _Atomic float *i = malloc(TAP_SIZE * sizeof(_Atomic float));
            _Atomic float *q = malloc(TAP_SIZE * sizeof(_Atomic float));
            if (!i || !q) { free((void *)i); free((void *)q); return -1; }
            t->i = i;
            t->q = q;
        }
    }
    atomic_store_explicit(&h->tap_on, on ? 1 : 0, memory_order_release);
    return 0;
}

/* Copy up to max_n tap samples of rx after *pos into i_out/q_out and advance *pos.  A reader
 * more than half the tap behind skips ahead; a copy the writer lapped meanwhile is dropped. */
int hpsdr_tap_read(HpsdrFast *h, int rx, uint64_t *pos, float *i_out, float *q_out, int max_n) {
    if (rx < 0 || rx >= h->n_receivers || !h->tap[rx].i || max_n <= 0) return 0;
    Tap *t = &h->tap[rx];
    uint64_t w = atomic_load_explicit(&t->written, memory_order_acquire);
    uint64_t p = *pos;
    if (p > w || w - p > TAP_SIZE / 2) p = w - (w < TAP_SIZE / 2 ? w : TAP_SIZE / 2);
    int n = w - p < (uint64_t)max_n ? (int)(w - p) : max_n;
    for (int k = 0; k < n; k++) {
        i_out[k] = atomic_load_explicit(&t->i[(p + k) & (TAP_SIZE - 1)], memory_order_relaxed);
        q_out[k] = atomic_load_explicit(&t->q[(p + k) & (TAP_SIZE - 1)], memory_order_relaxed);
    }
    if (atomic_load_explicit(&t->written, memory_order_acquire) - p > TAP_SIZE) {
        *pos = atomic_load_explicit(&t->written, memory_order_acquire);  /* overwritten: start fresh */
        return 0;
    }
    *pos = p + n;
    return n;
}
