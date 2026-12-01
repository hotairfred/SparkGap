"""ScDecodeResult's per-word SNRs (n_words at 288, word_snr at 289): what sparkgap.py reads from them."""
import ctypes

from sparkgap import RESULT_SIZE, _raw_wdb, _result_words


def _record(words: list[int]) -> ctypes.Array:
    buf = ctypes.create_string_buffer(RESULT_SIZE * 2)
    off = RESULT_SIZE
    buf[off + 288] = len(words)
    for i, v in enumerate(words):
        buf[off + 289 + i] = v & 0xFF
    return buf


def test_words_read_in_order_with_none_for_too_short() -> None:
    buf = _record([31, -3, -128, 29])
    assert _result_words(buf, RESULT_SIZE) == [31, -3, None, 29]
    assert _raw_wdb(_result_words(buf, RESULT_SIZE)) == " wdb=31,-3,-,29"


def test_no_words_reads_none() -> None:
    buf = _record([])
    assert _result_words(buf, RESULT_SIZE) is None and _raw_wdb(None) == ""
