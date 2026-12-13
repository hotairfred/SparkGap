# dcw4/: DeepCW's network, vendored

These files are copies, not edited here. To update, copy them again from the source commit and record it below.

| Files | From | Licence |
|---|---|---|
| `conformer.inc`, `dcw4_cf.h`, `dcw4_encoder.h`, `dcw4_enc_avx2.c`, `dcw4_enc_generic.c`, `dcw4_enc_sse.c`, `dcw4_kernel.c`, `dcw4_kernel.h`, `nn_v8_avx2.h`, `nn_v8_generic.h`, `nn_v8_sse.h` | IonoSpotter `src/engine/`, github.com/ok1hra/ionospotter commit c23d0e2 (2026-12-10). The C++ original: Vojtěch Bubník OK1IAK (SDRIAK, bubnikv/sdriak 850a08d); the C port: Dan Pech OK1HRA | GPL-3.0-or-later |
| `dcw4_stitch.c`, `dcw4_stitch.h` | the same commit: e04's posterior stitcher (deepcw-engine `decode_morse.py` at 79104fb, MIT, notice in the file) through Vojtěch's C++, ported by Dan | MIT (the stitcher) and GPL-3.0-or-later |
| `deepcw-v4-narrow.bin`, `deepcw-v4-narrow.NOTICE` | the same commit, `weights/`: e04's DeepCW v2 narrow model (`e04/deepcw-engine` 79104fb, `model_narrow.onnx`), converted by IonoSpotter's `tools/deepcw_narrow_extract.py`. sha256 `253ffb73161a09f3ee7d2c23d03106e4d64ecd8b846ac6a7ec7f48fe81820dc3`, checked when loaded (`SKIM_DCW4_BLOB_SHA256`) | MIT, (c) 2026 e04 |

Built as IonoSpotter builds them (the `dcw4` target in the Makefile): C11, `-ffp-contract=off` for the kernel and
the SSE and plain encoders (the front end must round as the original model does), `-mavx2 -mfma` for the AVX2
encoder only.

`sg_dcw4.c` is SparkGap's (GPL-3.0-or-later): the channel that feeds the network, after IonoSpotter's
`decode_cw_v4.c`.
