"""freq_ledger: both chorus decoders' words per 0.1 kHz, placed by when they were sent (cw_decoder chorus4)."""
from __future__ import annotations

import pytest

from freq_ledger import COMMIT_S, KEEP_S, Ledger


def test_a_late_itila3_batch_lands_where_its_audio_was() -> None:
    """WF8Z-1 2026-12-30 14:00Z, 7022.7: K0EJ's CQs (bin audio t=263-296 s) came in one batch with a new word
    (t=867 s). The new word sets the bin's clock; K0EJ's reads land about 9.5 minutes back, marked late."""
    led, now = Ledger(), 50_000.0
    new = led.add_itila3(("b", 1), 7022.7, "G", 867.0, 867.3, 20.0, now)
    old = led.add_itila3(("b", 1), 7022.7, "K0EJ", 295.2, 296.9, 20.0, now)
    assert new.t1 == pytest.approx(now - COMMIT_S)
    assert old.t1 == pytest.approx(now - COMMIT_S - (867.3 - 296.9))
    assert old.late > 500 and new.late < 2
    assert led.stats()["late"] == 1


def test_words_in_order_stay_on_time() -> None:
    led, now = Ledger(), 1_000.0
    for i, w in enumerate("CQ CQ DE W1AW W1AW".split()):
        r = led.add_itila3("b", 7030.0, w, 10.0 + i, 10.6 + i, 20.0, now + i)
        assert r.late == pytest.approx(COMMIT_S)
    assert [r.word for r in led.near(7030.0)] == ["CQ", "CQ", "DE", "W1AW", "W1AW"]


def test_deepcw_times_are_seconds_before_now() -> None:
    led = Ledger()
    r = led.add_deepcw("d1", 7054.87, "n8c", 5.5, 3.0, 13.0, 2_000.0)
    assert (r.word, r.t0, r.t1, r.late) == ("N8C", 1_994.5, 1_997.0, 3.0)


def test_a_split_call_s_rest_is_found_beside_it() -> None:
    """N8C, a gap, then T (WF8Z-1 2026-12-31 17:11Z): the T is the word after N8C in its own bin."""
    led, now = Ledger(), 3_000.0
    led.add_deepcw("d1", 7054.9, "DE", 9.0, 8.6, 12.0, now)
    call = led.add_deepcw("d1", 7054.9, "N8C", 8.0, 6.5, 12.0, now)
    led.add_deepcw("d1", 7054.9, "T", 7.0, 6.9, 12.0, now + 2)          # 1.5 s after N8C ends
    led.add_deepcw("d2", 7054.9, "K", 7.0, 6.9, 12.0, now + 2)        # another bin's word is not beside it
    before, after = led.beside(call)
    assert (before.word, after.word) == ("DE", "T")


def test_both_decoders_reads_count_together() -> None:
    """KB3NKL read whole by itila3, B3NKL by DeepCW (2026-12-26): one ledger holds both."""
    led, now = Ledger(), 4_000.0
    led.add_itila3("i1", 7040.0, "KB3NKL", 1.0, 2.5, 20.0, now)
    led.add_itila3("i1", 7040.0, "KB3NKL", 5.0, 6.5, 20.0, now + 4)
    led.add_deepcw("d1", 7040.05, "B3NKL", 3.0, 1.5, 18.0, now + 4)
    assert led.count("KB3NKL", 7040.0, since=now - 60) == {"i": 2, "d": 0}
    assert led.count("B3NKL", 7040.0, since=now - 60) == {"i": 0, "d": 1}


def test_a_new_bin_on_the_same_frequency_starts_its_own_clock() -> None:
    led = Ledger()
    led.add_itila3("b", 7030.0, "OLD", 2_000.0, 2_000.5, 20.0, 10_000.0)
    r = led.add_itila3("b", 7030.0, "NEW", 3.0, 3.5, 20.0, 10_100.0)   # the bin restarted: not 33 minutes late
    assert r.late == pytest.approx(COMMIT_S)


def test_reads_older_than_keep_s_are_dropped_and_quiet_is_measured() -> None:
    led = Ledger()
    led.add_deepcw("d", 14020.0, "CQ", 2.0, 1.0, 10.0, 0.0)
    assert led.quiet_for(14020.0, 30.0) == 30.0
    led.add_deepcw("d", 7000.0, "CQ", 2.0, 1.0, 10.0, KEEP_S + 120.0)   # a later word prunes the old cell
    assert led.near(14020.0) == [] and led.quiet_for(14020.0, KEEP_S + 130.0) == float("inf")


def test_chorus4_loads_as_chorus3_with_the_ledger(tmp_path) -> None:
    import json

    from sparkgap import load_config
    p = tmp_path / "sk.json"
    p.write_text(json.dumps({"cw_decoder": "chorus4"}))
    cfg = load_config(str(p))
    assert cfg["cw_decoder"] == "chorus3" and cfg["chorus4"] is True
    p.write_text(json.dumps({"cw_decoder": "chorus3"}))
    assert "chorus4" not in load_config(str(p))
