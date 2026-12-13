/* dcw4_enc_generic.c — the DeepCW v2 narrow encoder on plain arrays of 8
 * floats: every CPU, and the reference the other encoders are held to
 * (gate dcw4-kernel). Built with -ffp-contract=off, so a · b + c rounds
 * twice wherever it is compiled. A C port of SDRIAK's
 * deepcw_narrow_kernel_generic.cpp (bubnikv/sdriak 850a08d).
 *
 * The C++ original: Vojtěch Bubník OK1IAK (SDRIAK, GPL-3.0-or-later).
 * Part of IonoSpotter. GPL-3.0-or-later.
 */
#include "dcw4_cf.h"

#include "nn_v8_generic.h"

#define CF_ENCODE dcw4_encode_generic
#define CF_MATMUL dcw4_matmul_generic
#include "conformer.inc"

size_t dcw4_work_floats(unsigned T1) {
  const size_t T1p = (T1 + 15u) & ~15u;
  const size_t big = 3 * CF_D > CF_FF ? 3 * CF_D : CF_FF;
  return (size_t)T1 * (2 * CF_D + CF_ZD + big) + T1p * (CF_HEAD_DIM + CF_HEAD_PAD + 6);
}
