/* sg_itila3.h: Streaming coherent Bayesian CW channel decoder for SparkGap scanner. */
#ifndef SG_ITILA3_H
#define SG_ITILA3_H

void *sg_itila3_new(double rate);
void  sg_itila3_free(void *p);
void  sg_itila3_push(void *p, float re, float im);   /* O(1) push from feed thread (200 Hz) */
int   sg_itila3_pending(void *p);                    /* queued ticks ready for worker step */
int   sg_itila3_outlen(void *p);                     /* queued committed output bytes */
void  sg_itila3_step(void *p);                       /* advance DP on worker thread (lock-free w.r.t. scanner) */
int   sg_itila3_take(void *p, char *out, int max, signed char *lev, int maxlev, int *nlev, float *snr500_out);
int   sg_itila3_tap_take(void *p, char *committed, int max_c, char *live, int max_l, int *wpm_out);
void  sg_itila3_tap_reset(void *p);
int   sg_itila3_wpm(void *p);

#endif
