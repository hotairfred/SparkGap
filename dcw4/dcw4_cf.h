/* dcw4_cf.h — DeepCW v2 narrow's shapes for conformer.inc (the CW v4
 * encoders dcw4_enc_{generic,sse,avx2}.c include it before the encoder).
 *
 * Copyright (C) 2026 Dan Pech OK1HRA.
 * Part of IonoSpotter. GPL-3.0-or-later.
 */
#pragma once

#include "dcw4_encoder.h"

#define CF_D           DCW4_D
#define CF_FF          DCW4_FF
#define CF_HEADS       DCW4_HEADS
#define CF_HEAD_DIM    DCW4_HEAD_DIM
#define CF_HEAD_PAD    DCW4_HEAD_DIM      /* 16: whole vectors already */
#define CF_LAYERS      DCW4_LAYERS
#define CF_DW_KERNEL   DCW4_DW_KERNEL
#define CF_FEAT        DCW4_FEAT
#define CF_CLASSES_PAD DCW4_CLASSES_PAD
#define CF_NET         Dcw4Net
#define CF_LAYER       Dcw4Layer
/* no CF_QK_SCALE: q and k each by 0.5 is q by 0.25, exactly */
