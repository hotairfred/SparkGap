/* sg_drtty_stub.c — callev.c's two DeepRTTY calls, for a CW-only build.
 *
 * IonoSpotter's evidence extractor (callev.c) scores RTTY calls through drtty_kws.c, which needs the DeepRTTY
 * network. SparkGap runs the extractor on DeepCW's words only (skim_callev_new, never skim_callev_new_rtty), so
 * these are never reached; they keep the build free of the RTTY kernel.
 *
 * Part of SparkGap. GPL-3.0-or-later. */
#include <math.h>
#include "drtty_kws.h"

double skim_drtty_kws_score(const float *rows, guint n, const char *call, double pen, double lost_pen) {
    (void)rows; (void)n; (void)call; (void)pen; (void)lost_pen;
    return -INFINITY;
}

guint skim_drtty_other_shift(const char *raw, char (*out)[16], guint max) {
    (void)raw; (void)out; (void)max;
    return 0;
}
