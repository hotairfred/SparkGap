/* select.h — the k-th smallest (0-based) of v[0..n), exactly, in O(n):
 * Hoare's selection; v is reordered. No NANs.
 *
 * Copyright (C) 2026 Dan Pech OK1HRA.
 * Part of IonoSpotter. GPL-3.0-or-later.
 */
#ifndef SKIMMER_SELECT_H
#define SKIMMER_SELECT_H

#include <stddef.h>

#define SKIM_DEFINE_SELECT(name, T)                                            \
  static inline T name(T *v, size_t n, size_t k) {                             \
    size_t lo = 0, hi = n - 1;                                                 \
    while (lo < hi) {                                                          \
      const T piv = v[lo + (hi - lo) / 2];                                     \
      size_t i = lo, j = hi;                                                   \
      while (i <= j) {                                                         \
        while (v[i] < piv) { i++; }                                            \
        while (v[j] > piv) { j--; }                                            \
        if (i <= j) {                                                          \
          const T x = v[i];                                                    \
          v[i] = v[j];                                                         \
          v[j] = x;                                                            \
          i++;                                                                 \
          if (j == 0) { break; }                                               \
          j--;                                                                 \
        }                                                                      \
      }                                                                        \
      if (k <= j) { hi = j; } else if (k >= i) { lo = i; } else { break; }     \
    }                                                                          \
    return v[k];                                                               \
  }

#endif /* SKIMMER_SELECT_H */
