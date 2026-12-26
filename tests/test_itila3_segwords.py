"""itila3 word breaks (seg_words, sg_itila3.c): a call's tail split off at a long gap joins back."""

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
LONG_LETTER_GAP = 2.5  # log-odds of a gap near the sender's word gap
LETTER_GAP = -8.0
PAUSE = 20.0  # a gap past the gap model's range

DRIVER = r"""
#include "sg_itila3.c"
int main(int argc, char **argv) {
    const char *w = argv[1];
    int n = (int)strlen(w);
    double lo[SEG_MAX];
    uint8_t brk[SEG_MAX];
    for (int i = 0; i < n; i++) lo[i] = atof(argv[3 + i]);
    seg_words(w, lo, n, atoi(argv[2]), brk);
    for (int i = 0; i < n; i++) { if (brk[i]) putchar(' '); putchar(w[i]); }
    putchar('\n');
    return 0;
}
"""


@pytest.fixture(scope="module")
def segment(tmp_path_factory: pytest.TempPathFactory):
    if shutil.which("gcc") is None:
        pytest.skip("gcc not installed")
    d = tmp_path_factory.mktemp("segwords")
    (d / "drv.c").write_text(DRIVER)
    exe = d / "drv"
    src = d / "drv.c"
    cmd = ["gcc", "-std=c11", "-O1", f"-I{REPO}", "-o", str(exe), str(src), "-lm", "-lpthread"]
    subprocess.run(cmd, check=True, capture_output=True)

    def run(text: str, gaps: dict[int, float], n_open: int = 0) -> str:
        letters = text.replace(" ", "")
        lo = [PAUSE] + [gaps.get(i, LETTER_GAP) for i in range(1, len(letters))]
        args = [str(exe), letters, str(n_open), *map(str, lo)]
        return subprocess.run(args, check=True, capture_output=True, text=True).stdout.strip()

    return run


def test_call_tail_after_long_letter_gap_is_joined(segment) -> None:
    assert segment("N2OTG", {3: LONG_LETTER_GAP}) == "N2OTG"
    assert segment("WA8RCN", {4: LONG_LETTER_GAP}) == "WA8RCN"
    assert segment("K0AMY", {4: LONG_LETTER_GAP}) == "K0AMY"
    assert segment("CQN2OTG", {2: LONG_LETTER_GAP, 5: LONG_LETTER_GAP}) == "CQ N2OTG"


def test_tail_after_a_pause_stays_split(segment) -> None:
    assert segment("N2OTG", {3: PAUSE}) == "N2O TG"


def test_cw_words_after_a_call_stay_split(segment) -> None:
    assert segment("W5EES", {3: LONG_LETTER_GAP}) == "W5E ES"
    assert segment("K1NICK", {5: LONG_LETTER_GAP}) == "K1NIC K"


def test_join_never_makes_a_long_suffix(segment) -> None:
    assert segment("W2SZJIM", {4: LONG_LETTER_GAP}) == "W2SZ JIM"


def test_join_never_grows_other_words(segment) -> None:
    assert segment("2026PROP", {4: LONG_LETTER_GAP, 5: LONG_LETTER_GAP}) == "2026 P ROP"
    assert segment("55HH", {2: LONG_LETTER_GAP}) == "55 HH"


def test_second_copy_of_a_call_is_not_joined(segment) -> None:
    assert segment("YT7RYT", {4: LONG_LETTER_GAP}) == "YT7R YT"
    assert segment("LY4GL", {4: LONG_LETTER_GAP}) == "LY4G L"


def test_known_words_after_a_call_stay_split(segment) -> None:
    assert segment("K1ADX", {3: LONG_LETTER_GAP}) == "K1A DX"


def test_open_word_already_holding_the_call_head(segment) -> None:
    assert segment("N2OTG", {3: LONG_LETTER_GAP}, n_open=3) == "N2OTG"
    assert segment("N2OTG", {3: PAUSE}, n_open=3) == "N2O TG"


def test_penalty_follows_the_word_actually_before_the_fragment(segment) -> None:
    assert segment("XZA2C", {1: 8.0, 2: -2.0, 3: 0.0, 4: 8.0}) == "X ZA 2 C"


def test_equal_scores_keep_the_word_whole(segment) -> None:
    assert segment("1234", {1: 0.0, 2: 0.0, 3: 0.0}) == "1234"
