"""Bayesian inter-character gap adaptation tests for sg_itila3."""

from __future__ import annotations

import ctypes as ct
import json
import math
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
LIB_PATH = REPO_ROOT / "libitila3_scanner.so"

RATE_HZ = 200.0
STEP_TICKS = 50
LEAD_SILENCE_S = 2.0
TAIL_SILENCE_S = 5.0
WORD_BUF_BYTES = 128

MORSE: dict[str, str] = {
    "A": ".-", "B": "-...", "C": "-.-.", "D": "-..", "E": ".", "F": "..-.",
    "G": "--.", "H": "....", "I": "..", "J": ".---", "K": "-.-", "L": ".-..",
    "M": "--", "N": "-.", "O": "---", "P": ".--.", "Q": "--.-", "R": ".-.",
    "S": "...", "T": "-", "U": "..-", "V": "...-", "W": ".--", "X": "-..-",
    "Y": "-.--", "Z": "--..", "0": "-----", "1": ".----", "2": "..---",
    "3": "...--", "4": "....-", "5": ".....", "6": "-....", "7": "--...",
    "8": "---..", "9": "----.", "=": "-...-",
    "&": ".-...",
}


def _synth_env(text: str, char_wpm: float, lgap_dits: float, wgap_dits: float) -> list[float]:
    u = 1.2 / char_wpm * RATE_HZ
    env: list[float] = []
    words = text.split(" ")
    for wi, word in enumerate(words):
        for ci, ch in enumerate(word):
            code = MORSE[ch]
            for ei, sym in enumerate(code):
                dur = round((3.0 if sym == "-" else 1.0) * u)
                env.extend([1.0] * dur)
                if ei + 1 < len(code):
                    env.extend([0.0] * round(u))
            if ci + 1 < len(word):
                env.extend([0.0] * round(lgap_dits * u))
        if wi + 1 < len(words):
            env.extend([0.0] * round(wgap_dits * u))
    return env


def _decode_env(env: list[float], snr500_db: float = 14.0, seed: int = 42) -> list[str]:
    if not LIB_PATH.exists():
        pytest.skip("libitila3_scanner.so not built")
    lib = ct.CDLL(str(LIB_PATH))
    lib.sg_itila3_new.argtypes = [ct.c_double]
    lib.sg_itila3_new.restype = ct.c_void_p
    lib.sg_itila3_free.argtypes = [ct.c_void_p]
    lib.sg_itila3_push.argtypes = [ct.c_void_p, ct.c_float, ct.c_float]
    lib.sg_itila3_step.argtypes = [ct.c_void_p]
    lib.sg_itila3_take_word.argtypes = [
        ct.c_void_p, ct.c_char_p, ct.c_int,
        ct.POINTER(ct.c_double), ct.POINTER(ct.c_double),
        ct.POINTER(ct.c_float), ct.POINTER(ct.c_float),
    ]
    lib.sg_itila3_take_word.restype = ct.c_int

    sigma = 1.0
    amp = math.sqrt(5.0 * (10.0 ** (snr500_db / 10.0))) * sigma
    rng = random.Random(seed)

    handle = lib.sg_itila3_new(RATE_HZ)
    assert handle
    words: list[str] = []
    wbuf = ct.create_string_buffer(WORD_BUF_BYTES)
    t0, t1 = ct.c_double(), ct.c_double()
    bf, wsnr = ct.c_float(), ct.c_float()
    try:
        for idx, val in enumerate(env):
            re = val * amp + rng.gauss(0.0, sigma)
            im = rng.gauss(0.0, sigma)
            lib.sg_itila3_push(handle, re, im)
            if (idx + 1) % STEP_TICKS == 0:
                lib.sg_itila3_step(handle)
                while lib.sg_itila3_take_word(
                    handle, wbuf, WORD_BUF_BYTES,
                    ct.byref(t0), ct.byref(t1), ct.byref(bf), ct.byref(wsnr),
                ) > 0:
                    words.append(wbuf.value.decode("ascii"))
    finally:
        lib.sg_itila3_free(handle)
    return words


def _stage_dump_fist(
    tmp_path: Path,
    text: str,
    char_wpm: float,
    lgap_dits: float,
    wgap_dits: float,
    snr500_db: float = 14.0,
) -> tuple[list[str], list[float]]:
    """Run sg_itila3 in a subprocess with ITILA3_STAGE_DUMP so output flushes cleanly."""
    if not LIB_PATH.exists():
        pytest.skip("libitila3_scanner.so not built")
    dump_file = tmp_path / "stage.jsonl"
    runner = (
        "from tests.test_itila3_gaps import "
        "_decode_env, _synth_env, LEAD_SILENCE_S, TAIL_SILENCE_S, RATE_HZ;"
        f"env=[0.0]*int(LEAD_SILENCE_S*RATE_HZ)"
        f"+_synth_env({text!r},{char_wpm},{lgap_dits},{wgap_dits})"
        "+[0.0]*int(TAIL_SILENCE_S*RATE_HZ);"
        f"print(' '.join(_decode_env(env, {snr500_db})))"
    )
    env = dict(os.environ, ITILA3_STAGE_DUMP=str(dump_file), PYTHONPATH=str(REPO_ROOT))
    out = subprocess.check_output(
        [sys.executable, "-c", runner], cwd=str(REPO_ROOT), env=env, text=True
    )
    lines = dump_file.read_text(encoding="utf-8").splitlines()
    rows = [json.loads(line) for line in lines if line.strip()]
    assert rows, "expected ITILA3_STAGE_DUMP records"
    return out.strip().split(), list(rows[-1]["fist"])


W1AW_REPEAT = " ".join(["QST QST QST DE W1AW W1AW W1AW"] * 3)


def test_standard_3_7_adapts_rgw_past_prior(tmp_path: Path) -> None:
    """Standard 18 WPM 3:7 CW at 14 dB SNR adapts rgw toward 7.0 instead of stalling at 5.9."""
    words, fist = _stage_dump_fist(
        tmp_path, W1AW_REPEAT, char_wpm=18.0, lgap_dits=3.0, wgap_dits=7.0
    )
    assert words.count("W1AW") == 9
    assert 2.7 <= fist[2] <= 3.3, f"unexpected rgl={fist[2]}"
    assert 6.4 <= fist[3] <= 7.5, f"rgw failed to adapt toward 7.0: {fist}"


def test_contest_3_5_keeps_word_breaks(tmp_path: Path) -> None:
    """Tight 18 WPM contest 3:5 spacing adapts rgw down toward 5.0 and keeps words separated."""
    words, fist = _stage_dump_fist(
        tmp_path, W1AW_REPEAT, char_wpm=18.0, lgap_dits=3.0, wgap_dits=5.0
    )
    assert words.count("W1AW") == 9
    assert 4.7 <= fist[3] <= 5.6, f"rgw failed to adapt toward 5.0: {fist}"


def test_wide_4p5_10_adapts_both_gaps(tmp_path: Path) -> None:
    """Wide 4.5:10 spacing adapts both rgl and rgw without splitting characters."""
    words, fist = _stage_dump_fist(
        tmp_path, W1AW_REPEAT, char_wpm=18.0, lgap_dits=4.5, wgap_dits=10.0
    )
    assert words.count("W1AW") == 9
    assert 4.0 <= fist[2] <= 5.0, f"rgl failed to adapt toward 4.5: {fist}"
    assert 8.2 <= fist[3] <= 11.0, f"rgw failed to adapt toward 10.0: {fist}"


@pytest.mark.parametrize(
    ("label", "lgap_dits", "wgap_dits"),
    [
        ("13_wpm_farnsworth", 6.0, 14.1),
        ("10_wpm_farnsworth", 9.3, 21.7),
        ("7p5_wpm_farnsworth", 14.0, 32.8),
        ("5_wpm_farnsworth", 23.5, 54.9),
    ],
)
def test_w1aw_farnsworth_decodes_whole_words(
    label: str, lgap_dits: float, wgap_dits: float
) -> None:
    """W1AW 18 WPM Farnsworth (5-13 WPM) locks on after cold start and emits whole W1AW words."""
    text = "QST QST QST DE W1AW W1AW W1AW QST QST QST DE W1AW W1AW W1AW"
    env = (
        [0.0] * int(LEAD_SILENCE_S * RATE_HZ)
        + _synth_env(text, 18.0, lgap_dits, wgap_dits)
        + [0.0] * int(TAIL_SILENCE_S * RATE_HZ)
    )
    words = _decode_env(env, snr500_db=14.0)
    assert words.count("W1AW") == 6, f"{label}: decoded {words}"


def test_w1aw_announcement_to_farnsworth_transition() -> None:
    """Switching from 18 WPM announcement to 7.5 WPM Farnsworth after >8 s pause resets cleanly."""
    env = (
        [0.0] * int(LEAD_SILENCE_S * RATE_HZ)
        + _synth_env("CODE PRACTICE STARTS IN 1 MINUTE DE W1AW", 18.0, 3.0, 7.0)
        + [0.0] * int(10.0 * RATE_HZ)
        + _synth_env("QST QST QST DE W1AW W1AW W1AW QST DE W1AW W1AW", 18.0, 14.0, 32.8)
        + [0.0] * int(TAIL_SILENCE_S * RATE_HZ)
    )
    words = _decode_env(env, snr500_db=14.0)
    assert "CODE" in words and "PRACTICE" in words
    assert words.count("W1AW") >= 5, f"decoded {words}"


def test_qsb_pauses_on_standard_cw_do_not_merge_words() -> None:
    """Long QSB pauses on standard 3:7 CW stay in the idle tail and do not merge words."""
    u = 1.2 / 18.0 * RATE_HZ
    env = [0.0] * int(LEAD_SILENCE_S * RATE_HZ)
    for idx in range(6):
        env.extend(_synth_env("CQ DE W1AW W1AW", 18.0, 3.0, 7.0))
        pause_dits = 18.0 if idx % 2 == 0 else 7.0
        env.extend([0.0] * round(pause_dits * u))
    env.extend([0.0] * int(TAIL_SILENCE_S * RATE_HZ))
    words = _decode_env(env, snr500_db=14.0)
    assert words.count("W1AW") >= 11, f"QSB merged or split words: {words}"


def test_hf_qsb_amplitude_swings_do_not_reset_farnsworth_gap_model() -> None:
    """Real-HF 8 dB QSB fades between characters on 7.5 WPM Farnsworth must not reset gapm."""
    text = "QST QST QST DE W1AW W1AW W1AW QST QST QST DE W1AW W1AW W1AW"
    base_env = _synth_env(text, 18.0, 14.0, 32.8)
    # 0.25 Hz sinusoidal 8 dB amplitude fade (ratio > 4x power every ~2 s, matching 40m W1AW)
    faded = [
        val * (0.4 + 0.6 * (0.5 + 0.5 * math.sin(2.0 * math.pi * 0.25 * i / RATE_HZ)))
        for i, val in enumerate(base_env)
    ]
    env = [0.0] * int(LEAD_SILENCE_S * RATE_HZ) + faded + [0.0] * int(TAIL_SILENCE_S * RATE_HZ)
    words = _decode_env(env, snr500_db=14.0)
    assert words.count("W1AW") >= 5, f"QSB reset Farnsworth gap model: {words}"


def test_cold_start_hand_keyed_4p5_dit_gap_keeps_callsign_intact() -> None:
    """Before fist adapts, cold-start predictive SD keeps a sloppy 4.5-dit gap inside VE7FE."""
    u = 1.2 / 24.0 * RATE_HZ
    env = (
        [0.0] * int(LEAD_SILENCE_S * RATE_HZ)
        + _synth_env("VE7", 24.0, 3.0, 7.0)
        + [0.0] * round(4.5 * u)
        + _synth_env("FE", 24.0, 3.0, 7.0)
        + [0.0] * int(TAIL_SILENCE_S * RATE_HZ)
    )
    words = _decode_env(env, snr500_db=14.0)
    assert "VE7FE" in words, f"cold-start 4.5-dit gap split callsign: {words}"


@pytest.mark.parametrize("seed", [101, 103])
def test_silent_letter_gap_is_not_read_as_an_element(seed: int) -> None:
    """Clean 20 WPM 3:7 CW: no dit or dah is placed in a letter gap (TEST read as T5T, DST)."""
    text = " ".join(["CQ TEST DE W1AW K4ZV N2TNN QUICK BROWN FOX JUMPS 599 PARIS"] * 4)
    env = (
        [0.0] * int(LEAD_SILENCE_S * RATE_HZ)
        + _synth_env(text, 20.0, 3.0, 7.0)
        + [0.0] * int(TAIL_SILENCE_S * RATE_HZ)
    )
    words = _decode_env(env, snr500_db=14.0, seed=seed)
    assert words.count("TEST") == 4, f"decoded {words}"


@pytest.mark.parametrize("wpm", [15.0, 20.0, 30.0])
def test_as_prints_as_one_character_not_a_seven(wpm: float) -> None:
    """AS (wait) sent as one character prints as &; the letters A S and a real 7 stay as sent."""
    text = " ".join(["DE W1AW & = QST LEAD AS 73 PARIS"] * 4)
    env = (
        [0.0] * int(LEAD_SILENCE_S * RATE_HZ)
        + _synth_env(text, wpm, 3.0, 7.0)
        + [0.0] * int(TAIL_SILENCE_S * RATE_HZ)
    )
    words = _decode_env(env)
    assert [words.count(w) for w in ("&", "AS", "73", "7")] == [4, 4, 4, 0], words
    assert sum("&" in w for w in words) == 4, words


def test_noise_prints_nothing_and_weak_cw_still_reads() -> None:
    """Words under MIN_WORD_BF stay unprinted: noise is silent, CW at 0 dB is whole."""
    assert _decode_env([0.0] * int(60 * RATE_HZ), seed=2) == []
    env = (
        [0.0] * int(LEAD_SILENCE_S * RATE_HZ)
        + _synth_env(" ".join(["CQ DE K4ZV K"] * 6), 15.0, 3.0, 7.0)
        + [0.0] * int(TAIL_SILENCE_S * RATE_HZ)
    )
    words = _decode_env(env, snr500_db=0.0)
    assert [words.count(w) for w in ("CQ", "DE", "K4ZV", "K")] == [6, 6, 6, 6], words
