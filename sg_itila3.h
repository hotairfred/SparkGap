/* sg_itila3.h: Streaming coherent Bayesian CW channel decoder for SparkGap scanner. */
#ifndef SG_ITILA3_H
#define SG_ITILA3_H

void *sg_itila3_new(double rate);
void  sg_itila3_free(void *p);
void  sg_itila3_push(void *p, float re, float im);   /* O(1) push from feed thread (200 Hz) */
int   sg_itila3_pending(void *p);                    /* queued ticks ready for worker step */
int   sg_itila3_outlen(void *p);                     /* queued committed output bytes */
void  sg_itila3_step(void *p);                       /* advance DP on worker thread (lock-free w.r.t. scanner) */
/* the oldest committed word, its audio start/end (s, this channel's clock), log Bayes factor and SNR (dB);
 * returns its length, 0 when none is queued */
int   sg_itila3_take_word(void *p, char *word, int max, double *t0, double *t1, float *bf, float *snr);
/* log odds that the copy is Morse, not junk: that word's own, and its decoder's with it; before the word is taken */
void  sg_itila3_word_odds(void *p, float *word, float *run);
int   sg_itila3_copying(void *p);                    /* a word that looks like Morse is part copied (step not running) */
int   sg_itila3_tap_take(void *p, char *committed, int max_c, char *live, int max_l, int *wpm_out);
void  sg_itila3_tap_reset(void *p);
int   sg_itila3_wpm(void *p);
int   sg_itila3_tone(void *p, double *hz);             /* its tone, Hz from the bin (step not running); 0 unlocked */
/* why the channel's last block slept or woke (a bins log figure, read without the worker's lock) */
enum { SG_WAKE_ASLEEP, SG_WAKE_KEY, SG_WAKE_WEAK, SG_WAKE_WORD, SG_WAKE_GRACE, SG_WAKE_N };
int   sg_itila3_state(void *p, int *dp_alloc);

#endif
