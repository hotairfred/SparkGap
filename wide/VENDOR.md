# wide/: e04's DeepCW wide model, for the chorus's wide judge (deepcw_wide_judge)

| File | From | Licence |
|---|---|---|
| `decode_morse.py`, `model.onnx.json` | e04/deepcw-engine (https://github.com/e04/deepcw-engine) commit `79104fbe1ea0abd09eb27c6ebf9c6bab364d0d7f` (2026-10-26, the first under MIT), `examples/python/decode_morse.py` and `model.onnx.json`, unchanged. sha256 `89c1658e…` and `4e7729dc…` | MIT, (c) 2026 e04: `LICENSE` here |
| `LICENSE` | the same commit's `LICENSE` | |
| `deepcw-wide.onnx` (not in the repo; fetched on first use, `wide_judge.fetch_model`) | the same commit's `model.onnx`, 15,054,698 bytes, sha256 `cd5ee38106348ad86a8f2d40ef1ce7dccea0d7f7fbfd0f2dee0fd1a8a28773ae`, checked when fetched and when loaded | MIT, (c) 2026 e04: `LICENSE` here |

The wide model (65 frequency bins, 400–1200 Hz, 3.6 M weights) is e04's larger DeepCW network, beside the narrow
one that `dcw4/` runs on every bin. It costs about ten times the narrow one's CPU, so SparkGap runs it only as a
judge: where the chorus holds an itila2-alone call because DeepCW read a call one Morse error from it, the wide model
reads that bin's last 40 s and the call goes out if it reads the call too (`wide_judge.py`, docs/DEEPCW.md).

To update: copy the files again from the new commit, change the hashes here and in `wide_judge.py`.
