/*
 * rtp_fast.c — ka9q-radio (radiod) RTP receive in C, off Python's lock.
 *
 * rtp_receiver.py read every datagram in a Python thread: about 10,700 packets a second for ten
 * 192 kHz channels, each recv() giving up and retaking the GIL. With the chorus3 decoder's Python
 * work holding the GIL most of the time (a CWT, 2026-12-30), the reader got a few hundred turns a
 * second, the kernel's socket buffer overflowed (9.3 million receive-buffer errors) and every
 * channel "started over" about once a second. Here a C thread receives (recvmmsg, 64 a call),
 * parses RTP, applies the same sequence rules as rtp_receiver.py (a short gap filled with zeros,
 * a long one a restart, late packets dropped, 50 late in a row a restart) and writes each channel
 * into its own ring of float32 I/Q. Python drains the rings in large blocks (rtp_fast_drain).
 *
 *   gcc -O2 -fPIC -shared -pthread -o librtp_fast.so rtp_fast.c
 *
 * SparkGap's (GPL-3.0-or-later).
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <netinet/in.h>
#include <poll.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#define MAX_CH      32
#define BATCH       64
#define PKT_MAX     9000
#define RESYNC_LATE 50

typedef struct {
    _Atomic uint32_t ssrc;
    float *ring;                     /* interleaved I, Q */
    uint64_t cap;                    /* frames */
    _Atomic uint64_t w, r;           /* frames written / read, ever */
    int have;                        /* a packet seen since the last restart */
    uint16_t seq;
    uint32_t ts;                     /* the timestamp the next packet should carry */
    int late_run;
    _Atomic uint64_t packets, lost, late, restarts, overflow, fill;
    _Atomic double last_wall;
} Chan;

typedef struct {
    int fd;
    int enc;                         /* 0 f32le, 1 s16be */
    double rate, max_fill_s;
    int nch;
    Chan ch[MAX_CH];
    _Atomic uint64_t other, errors;
    _Atomic int running;
    pthread_t th;
} RtpFast;

static double wall(void) {
    struct timespec t;
    clock_gettime(CLOCK_REALTIME, &t);
    return t.tv_sec + t.tv_nsec * 1e-9;
}

static void put(Chan *c, const float *iq, uint64_t n) {
    uint64_t w = atomic_load(&c->w), r = atomic_load(&c->r);
    if (w + n - r > c->cap) {        /* the reader fell behind: drop the oldest (counted) */
        atomic_fetch_add(&c->overflow, w + n - r - c->cap);
        atomic_store(&c->r, w + n - c->cap);
    }
    for (uint64_t k = 0; k < n; k++) {
        uint64_t p = (w + k) % c->cap;
        c->ring[2 * p] = iq ? iq[2 * k] : 0.0f;
        c->ring[2 * p + 1] = iq ? iq[2 * k + 1] : 0.0f;
    }
    atomic_store(&c->w, w + n);
}

static void restart(Chan *c) { atomic_fetch_add(&c->restarts, 1); c->have = 0; c->late_run = 0; }

static void handle(RtpFast *h, const uint8_t *p, int len, float *tmp) {
    if (len < 12 || (p[0] >> 6) != 2) return;
    int cc = p[0] & 0x0F, ext = (p[0] >> 4) & 1, pad = (p[0] >> 5) & 1;
    uint16_t seq = (uint16_t)(p[2] << 8 | p[3]);
    uint32_t ts = (uint32_t)p[4] << 24 | (uint32_t)p[5] << 16 | (uint32_t)p[6] << 8 | p[7];
    uint32_t ssrc = (uint32_t)p[8] << 24 | (uint32_t)p[9] << 16 | (uint32_t)p[10] << 8 | p[11];
    int off = 12 + 4 * cc;
    if (ext) {
        if (len < off + 4) return;
        off += 4 + 4 * (p[off + 2] << 8 | p[off + 3]);
    }
    int end = len;
    if (pad && len > off) end -= p[len - 1];
    if (end < off) return;
    Chan *c = NULL;
    for (int i = 0; i < h->nch; i++) if (atomic_load(&h->ch[i].ssrc) == ssrc) { c = &h->ch[i]; break; }
    if (!c) { atomic_fetch_add(&h->other, 1); return; }
    const uint8_t *pl = p + off;
    int nb = end - off, fb = h->enc == 0 ? 8 : 4, n = nb / fb;
    if (h->enc == 0) {
        memcpy(tmp, pl, (size_t)n * 8);                 /* f32le on a little-endian host */
    } else {
        for (int k = 0; k < 2 * n; k++) tmp[k] = (int16_t)(pl[2 * k] << 8 | pl[2 * k + 1]) / 32768.0f;
    }
    double now = wall();
    uint64_t max_fill = (uint64_t)(h->max_fill_s * h->rate);
    if (c->have) {
        uint16_t d = (uint16_t)(seq - c->seq);
        uint32_t j = ts - c->ts, jump = j < 0x80000000u ? j : (uint32_t)(0u - j);
        if (d == 0 || d >= 0x8000) {                    /* a repeat, or older than the last one */
            c->late_run++;
            if (jump <= max_fill && c->late_run < RESYNC_LATE) { atomic_fetch_add(&c->late, 1); return; }
            restart(c);
        } else if (d > 1 && jump > max_fill) {
            restart(c);                                 /* sequence jumped ahead, timestamp moved */
        } else if (d > 1) {
            atomic_fetch_add(&c->lost, d - 1);
            uint32_t missing = ts - c->ts;
            if (missing > 0 && missing <= max_fill) { put(c, NULL, missing); atomic_fetch_add(&c->fill, missing); }
        }
    }
    c->late_run = 0;
    c->have = 1;
    c->seq = seq;
    c->ts = ts + (uint32_t)n;
    atomic_fetch_add(&c->packets, 1);
    atomic_store(&c->last_wall, now);
    if (n > 0) put(c, tmp, (uint64_t)n);
}

static void *recv_thread(void *arg) {
    RtpFast *h = arg;
    uint8_t (*bufs)[PKT_MAX] = malloc(sizeof(uint8_t) * BATCH * PKT_MAX);   /* heap, not TLS: a dlopen'd lib */
    struct mmsghdr msgs[BATCH];
    struct iovec iov[BATCH];
    float *tmp = malloc(sizeof(float) * 2 * (PKT_MAX / 4 + 1));
    if (!bufs || !tmp) { free(bufs); free(tmp); return NULL; }
    for (int i = 0; i < BATCH; i++) {
        iov[i].iov_base = bufs[i]; iov[i].iov_len = PKT_MAX;
        memset(&msgs[i], 0, sizeof msgs[i]);
        msgs[i].msg_hdr.msg_iov = &iov[i]; msgs[i].msg_hdr.msg_iovlen = 1;
    }
    struct pollfd pf = { .fd = h->fd, .events = POLLIN };
    while (atomic_load(&h->running)) {
        if (poll(&pf, 1, 200) <= 0) continue;
        int got = recvmmsg(h->fd, msgs, BATCH, MSG_DONTWAIT, NULL);
        if (got < 0) { if (errno != EAGAIN && errno != EINTR) atomic_fetch_add(&h->errors, 1); continue; }
        for (int i = 0; i < got; i++) handle(h, bufs[i], (int)msgs[i].msg_len, tmp);
    }
    free(tmp);
    free(bufs);
    return NULL;
}

/* fd: a bound socket from Python (it keeps the multicast join and the receive buffer it set). */
RtpFast *rtp_fast_create(int fd, int encoding, double rate, double max_fill_s, double ring_s,
                         int nch, const uint32_t *ssrcs) {
    if (nch < 1 || nch > MAX_CH || (encoding != 0 && encoding != 1)) return NULL;
    RtpFast *h = calloc(1, sizeof *h);
    if (!h) return NULL;
    h->fd = fd; h->enc = encoding; h->rate = rate; h->max_fill_s = max_fill_s; h->nch = nch;
    for (int i = 0; i < nch; i++) {
        Chan *c = &h->ch[i];
        atomic_store(&c->ssrc, ssrcs[i]);
        c->cap = (uint64_t)(ring_s * rate);
        c->ring = malloc(sizeof(float) * 2 * c->cap);
        if (!c->ring) { for (int k = 0; k < i; k++) free(h->ch[k].ring); free(h); return NULL; }
    }
    atomic_store(&h->running, 1);
    if (pthread_create(&h->th, NULL, recv_thread, h) != 0) {
        for (int i = 0; i < nch; i++) free(h->ch[i].ring);
        free(h); return NULL;
    }
    return h;
}

/* Up to max_frames of channel idx's I/Q (interleaved float32) into out; returns the frames copied. */
int rtp_fast_drain(RtpFast *h, int idx, float *out, int max_frames) {
    if (!h || idx < 0 || idx >= h->nch) return 0;
    Chan *c = &h->ch[idx];
    uint64_t w = atomic_load(&c->w), r = atomic_load(&c->r);
    uint64_t n = w - r;
    if (n > (uint64_t)max_frames) n = (uint64_t)max_frames;
    for (uint64_t k = 0; k < n; k++) {
        uint64_t p = (r + k) % c->cap;
        out[2 * k] = c->ring[2 * p]; out[2 * k + 1] = c->ring[2 * p + 1];
    }
    atomic_store(&c->r, r + n);
    return (int)n;
}

/* Channel idx's counters: packets, lost, late, restarts, overflow (frames), filled (frames); and its last
 * packet's wall time (seconds). Global (idx -1): other-SSRC packets, receive errors. */
void rtp_fast_stats(RtpFast *h, int idx, uint64_t out[6], double *last_wall) {
    memset(out, 0, sizeof(uint64_t) * 6);
    if (!h) return;
    if (idx < 0) { out[0] = atomic_load(&h->other); out[1] = atomic_load(&h->errors); return; }
    if (idx >= h->nch) return;
    Chan *c = &h->ch[idx];
    out[0] = atomic_load(&c->packets); out[1] = atomic_load(&c->lost); out[2] = atomic_load(&c->late);
    out[3] = atomic_load(&c->restarts); out[4] = atomic_load(&c->overflow); out[5] = atomic_load(&c->fill);
    if (last_wall) *last_wall = atomic_load(&c->last_wall);
}

/* Channel idx follows another SSRC (a retune): its sequence starts over. */
void rtp_fast_set_ssrc(RtpFast *h, int idx, uint32_t ssrc) {
    if (!h || idx < 0 || idx >= h->nch) return;
    h->ch[idx].have = 0;
    atomic_store(&h->ch[idx].ssrc, ssrc);
}

void rtp_fast_destroy(RtpFast *h) {
    if (!h) return;
    atomic_store(&h->running, 0);
    pthread_join(h->th, NULL);
    for (int i = 0; i < h->nch; i++) free(h->ch[i].ring);
    free(h);
}
