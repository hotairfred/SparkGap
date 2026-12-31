# dcw4/: DeepCW's network, vendored

These files are copies, not edited here. To update, copy them again from the source commit and record it below.

| Files | From | Licence |
|---|---|---|
| `conformer.inc`, `conformer16.inc`, `dcw4_cf.h`, `dcw4_encoder.h`, `dcw4_enc_avx2.c`, `dcw4_enc_avx512.c`, `dcw4_enc_generic.c`, `dcw4_enc_sse.c`, `dcw4_kernel.c`, `dcw4_kernel.h`, `nn_v8_avx2.h`, `nn_v8_generic.h`, `nn_v8_sse.h`, `nn_v16_avx512.h`, `select.h` | IonoSpotter `src/engine/`, github.com/ok1hra/ionospotter commit 29442ed (2026-12-27; v0.20.3). The AVX-512 encoder (`conformer16.inc`, `dcw4_enc_avx512.c`, `nn_v16_avx512.h`) and `select.h` came with its fd09886 (2026-12-24); the other files are as at c23d0e2 (2026-12-10), but for `dcw4_kernel.c`/`.h` and `dcw4_encoder.h`, which pick AVX-512 where the CPU has it, align their buffers to 64 bytes and take the level's quantile by selection, not a sort (the same value). The C++ original: Vojtěch Bubník OK1IAK (SDRIAK, bubnikv/sdriak 850a08d); the C port: Dan Pech OK1HRA | GPL-3.0-or-later |
| `dcw4_stitch.c`, `dcw4_stitch.h` | the same commit: e04's posterior stitcher (deepcw-engine `decode_morse.py` at 79104fb, MIT, notice in the file) through Vojtěch's C++, ported by Dan | MIT (the stitcher) and GPL-3.0-or-later |
| `deepcw-v4-narrow.bin`, `deepcw-v4-narrow.NOTICE` | the same commit, `weights/`: e04's DeepCW v2 narrow model (`e04/deepcw-engine` 79104fb, `model_narrow.onnx`), converted by IonoSpotter's `tools/deepcw_narrow_extract.py`. sha256 `253ffb73161a09f3ee7d2c23d03106e4d64ecd8b846ac6a7ec7f48fe81820dc3`, checked when loaded (`SKIM_DCW4_BLOB_SHA256`) | MIT, (c) 2026 e04 |

Built as IonoSpotter builds them (the `dcw4` target in the Makefile): C11, `-ffp-contract=off` for the kernel and
the SSE and plain encoders (the front end must round as the original model does), `-mavx2 -mfma` for the AVX2
encoder only, `-mavx512f -mavx512dq -mavx512vl -mavx2 -mfma -ffp-contract=off` for the AVX-512 one (where the compiler
takes them; elsewhere it builds as stubs and is never picked).

**AVX-512 and AVX2 give the same bits** (IonoSpotter's claim, and checked by `make dcw4-isa-test`: the network on a
fixed input on each instruction set, AVX-512's logits against AVX2's; CI runs it, and compares wherever its machine
has AVX-512). SparkGap's own machines have no AVX-512, so its speed is IonoSpotter's figure, not ours: a CW window
1.56 → 0.86 ms; on an i7-1165G7 laptop chip 5.16 → 4.55 ms, 11% (Chris WX7V, 2026-12-31, #279), so the gain
depends on the CPU. The update leaves AVX2's logits as they were, bit for bit (the same test, both trees, 2026-12-28).
`dcw4_kernel.c` now uses `g_aligned_alloc`: glib 2.72 or later (Ubuntu 22.04, Debian 12); `make dcw4` checks
it and stops with a message, rather than leave a scanner library that fails to load.

`sg_dcw4.c` is SparkGap's (GPL-3.0-or-later): the channel that feeds the network, after IonoSpotter's
`decode_cw_v4.c`.
