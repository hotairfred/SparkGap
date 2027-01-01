"""freq_ledger: both chorus decoders' words per 0.1 kHz, placed by when they were sent (cw_decoder chorus4)."""
from __future__ import annotations

import pytest

from freq_ledger import COMMIT_S, KEEP_S, Ledger


def test_the_real_k0ej_batch_is_late_not_a_new_bin() -> None:
    """K0EJ's words were 571 to 604 s behind the bin's newest (867 s): all late, none taken for a restarted bin."""
    led, now = Ledger(), 50_400.0
    led.add_itila3("b", 7022.7, "G", 867.0, 867.3, 20.0, now)
    for t in (263.0, 280.0, 295.2):
        assert led.add_itila3("b", 7022.7, "K0EJ", t, t + 1.7, 20.0, now).late > 500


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


def _feed_lag(led: Ledger, src: str, khz: float, lag: float, now: float, n: int = 50) -> None:
    for k in range(n):
        if src == "d":
            led.add_deepcw(("d", k), khz, "E", lag + 0.2, lag, 10.0, now - n + k)
        else:
            led.add_itila3(("i", k), khz, "E", 10.0, 10.2, 10.0, now - n + k)   # itila3: COMMIT_S behind, always


def test_a_call_settles_when_both_decoders_have_caught_up_past_it() -> None:
    """DeepCW 8 s behind (live), itila3 1.7 s: a call ending at 1000 s settles at 1000 + 3 + 8, not before."""
    led = Ledger()
    _feed_lag(led, "d", 14020.0, 8.0, 1000.0)
    _feed_lag(led, "i", 14030.0, 0.0, 1000.0)
    assert led.lag("d", 14020.0) == pytest.approx(8.0) and led.lag("i", 14020.0) == pytest.approx(COMMIT_S)
    assert not led.settled(1000.0, 14025.0, 1010.9)
    assert led.settled(1000.0, 14025.0, 1011.1)


def test_a_slow_deepcw_is_waited_for_as_long_as_it_needs() -> None:
    """File mode on Arc: DeepCW 30 s behind. The call waits 33 s, where a wall-clock wait would have cut it off."""
    led = Ledger()
    _feed_lag(led, "d", 7020.0, 30.0, 1000.0)
    assert not led.settled(1000.0, 7025.0, 1032.0)
    assert led.settled(1000.0, 7025.0, 1033.5)


def test_a_decoder_idle_on_the_band_is_not_waited_for() -> None:
    led = Ledger()
    _feed_lag(led, "d", 21020.0, 30.0, 1000.0)           # DeepCW last heard on 15m at 999 s
    _feed_lag(led, "i", 21030.0, 0.0, 1300.0)             # itila3 still going
    assert led.settled(1290.0, 21025.0, 1295.0)           # DeepCW idle 296 s: only itila3's 1.7 s counts


def _stream_rule(strength: dict[str, int], led: Ledger | None):
    from spot_rule3 import StreamSpotRule
    rule = StreamSpotRule(shape=lambda _c: "active", listed=None, clip_strength=lambda c: strength.get(c, 0))
    rule.ledger = led
    return rule


def _deepcw_cq(rule, led: Ledger | None, call: str, now: float, khz: float = 7040.0) -> list[tuple[str, float]]:
    """DeepCW's rule reads CQ CQ call call at now (the ledger gets the same words), then the clock runs on."""
    from spot_rule3 import SETTLE_S
    t = 10.0
    for i, w in enumerate(("CQ", "CQ", call, call)):
        if led is not None:                       # the same word, audio 5 s to 1.4 s before now
            led.add_deepcw(("d", 1), khz, w, 5.6 - 1.2 * i, 5.0 - 1.2 * i, 18.0, now)
        rule.feed_decode(1, khz, w, now, t, t + 0.6, 18.0, 18.0, 20, 8.0)
        t += 1.2
    out = []
    for dt in (SETTLE_S + 0.1, SETTLE_S + 3.0):
        rule.tick(now + dt)
        out += rule.end_pass()
    return out


def test_chorus4_gate4_holds_a_clip_of_a_call_the_other_decoder_read_whole() -> None:
    """2026-12-26: itila3 read KB3NKL (73 RBN skimmers), DeepCW's rule spotted B3NKL (22). chorus3's DeepCW rule never
    saw KB3NKL; on the ledger it does."""
    strength = {"KB3NKL": 73, "B3NKL": 22}
    now = 5_000.0
    assert _deepcw_cq(_stream_rule(strength, None), None, "B3NKL", now) == [("B3NKL", 7040.0)]   # chorus3: no ledger
    led = Ledger()
    led.add_itila3(("i", 1), 7040.0, "KB3NKL", 100.0, 101.5, 20.0, now - 30)
    led.add_itila3(("i", 1), 7040.0, "KB3NKL", 104.0, 105.5, 20.0, now - 26)
    rule = _stream_rule(strength, led)
    assert _deepcw_cq(rule, led, "B3NKL", now) == []
    assert "a clip of KB3NKL" in rule.latest("B3NKL", 7040.0)[1]
    assert led.count("B3NKL", 7040.0, since=now - 60) == {"i": 0, "d": 2}    # DeepCW's own reads are in it too


def test_chorus4_gate4_counts_each_read_once_across_both_decoders() -> None:
    led, now = Ledger(), 6_000.0
    led.add_itila3(("i", 1), 7040.0, "AA5AD", 10.0, 11.0, 20.0, now)
    led.add_deepcw(("d", 1), 7040.05, "AA5AD", 5.0, 4.0, 18.0, now)
    led.add_deepcw(("d", 2), 7040.1, "TU", 5.0, 4.6, 18.0, now)
    rule = _stream_rule({}, led)
    assert rule._pad_reads("AA5AD", 7040.0, now) == 2                  # one read each, not one per buffered word


def test_chorus4_a_late_word_goes_into_the_bin_s_text_where_it_was_sent() -> None:
    rule = _stream_rule({}, Ledger())
    now = 900.0
    for w, t in (("CQ", 860.0), ("DE", 861.0), ("K8", 300.0)):     # K8 handed over late: its audio came first
        rule.feed_decode(1, 7022.7, w, now, t, t + 0.6, 20.0, 20.0, 20, 8.0)
    assert rule._bufs[1][1] == ["K8", "CQ", "DE"] and rule._btimes[1] == [300.0, 860.0, 861.0]


def test_chorus4_a_late_batch_s_signs_are_dated_when_they_were_sent() -> None:
    """K0EJ's CQs from 13:50 reached us at 14:00 (WF8Z-1 2026-12-30): chorus4 dates his runner signs 13:50."""
    rule = _stream_rule({}, Ledger())
    now, sent = 50_400.0, 49_800.0
    for i, w in enumerate("CQ CWT K0EJ CQ CWT K0EJ".split()):
        rule.feed_decode(1, 7022.7, w, now, sent + 3 * i, sent + 3 * i + 0.6, 20.0, 20.0, 20, 8.0)
    dates = [u for q in rule._signs.values() for u, _, sg in q if sg]
    assert dates and max(dates) < now - 500


def test_chorus4_gate13_reads_the_other_decoder_s_runner() -> None:
    """itila3 reads K1ABC running (CQ K1ABC, TU K1ABC); DeepCW's rule reads W9XYZ there: on the ledger the owner
    check sees K1ABC's signs, so it holds W9XYZ; without it, DeepCW's rule alone saw no owner."""
    def run(linked: bool) -> str:
        led = Ledger() if linked else None
        a, b = _stream_rule({}, led), _stream_rule({}, led)
        if linked:
            a.peer, b.peer = b, a
        now = 1_000.0
        t = now - 120     # K1ABC's last sign inside gate 13's OWNER_NOW (90 s)
        for _ in range(4):
            for w in "CQ TEST K1ABC".split() + "TU K1ABC TEST".split():
                a.feed_decode(1, 14020.0, w, now, t, t + 0.6, 25.0, 25.0, 28, 8.0)
                t += 1.0
            t += 20
        for w in "CQ TEST W9XYZ W9XYZ".split():
            b.feed_decode(2, 14020.0, w, now, t, t + 0.6, 12.0, 12.0, 28, 8.0)
            t += 1.0
        return b._owned("W9XYZ", 14020.0, now)
    assert run(False) == ""
    assert "K1ABC runs this frequency" in run(True)


def _it3(rule, led: Ledger, words, now: float, khz: float = 7022.7, bin_key=("i", 1), rule_bin: int = 1) -> None:
    """itila3 words as sparkgap feeds chorus4: into the ledger first, then to the rule on the ledger's wall clock."""
    for w, t0, t1 in words:
        rd = led.add_itila3(bin_key, khz, w, t0, t1, 20.0, now)
        rule.feed_decode(rule_bin, khz, w, now, rd.t0, rd.t1, 20.0, 20.0, 20, 8.0)


def _run_clock(rule, start: float, secs: float, step: float = 1.0) -> list[tuple[str, float]]:
    out, t = [], start
    while t <= start + secs:
        rule.tick(t)
        out += rule.end_pass()
        t += step
    return out


def test_chorus4_step4_an_old_cq_handed_over_late_is_held_as_stale(caplog) -> None:
    """K0EJ (WF8Z-1 2026-12-30 14:00Z): CQs from 9.5 minutes earlier, handed over with a new word. No late_s flag."""
    led = Ledger()
    rule = _stream_rule({}, led)
    now = 50_400.0
    words = [("G", 867.0, 867.3)] + [(w, 263.0 + 3 * i, 263.6 + 3 * i) for i, w in
                                      enumerate("K0EJ CQ CWT K0EJ CQ CWT K0EJ CQ CWT K0EJ".split())]
    with caplog.at_level("INFO", logger="spot_rule3"):
        _it3(rule, led, words, now)
        assert _run_clock(rule, now, 50) == []
    assert any("stale held K0EJ" in r.getMessage() for r in caplog.records)


def test_chorus4_step4_a_late_last_letter_holds_the_short_call_from_the_ledger(caplog) -> None:
    """N8C, a gap, T (WF8Z-1 2026-12-31 17:11Z), with no clip_join flag: at settle time the ledger has the T."""
    led = Ledger()
    rule = _stream_rule({"N8CT": 29}, led)
    now = 3_000.0
    seq = [("CQ", 0.0), ("CQ", 1.0), ("DE", 2.0), ("N8C", 3.0), ("T", 4.5), ("N8C", 6.0), ("T", 7.5)]
    with caplog.at_level("INFO", logger="spot_rule3"):
        for w, t in seq:                                  # each word reaches us 1.7 s after its audio, as live
            _it3(rule, led, [(w, 100 + t, 100.6 + t)], now + t)
        assert _run_clock(rule, now + 8, 50) == []
    assert any("clip-join held N8C" in r.getMessage() and "N8CT" in r.getMessage() for r in caplog.records)


def test_chorus4_step4_a_call_spots_once_deepcw_has_caught_up() -> None:
    """DeepCW 8 s behind on the band: an itila3 call waits until DeepCW has decoded past it, then spots."""
    led = Ledger()
    rule = _stream_rule({}, led)
    now = 10_000.0
    for k in range(40):                                    # DeepCW, 8 s behind, still decoding this band
        led.add_deepcw(("d", k), 7030.0, "E", 8.2, 8.0, 10.0, now - 40 + k)
    for w, t in (("CQ", 0), ("CQ", 1), ("DE", 2), ("W1AW", 3), ("W1AW", 4)):
        _it3(rule, led, [(w, 50.0 + t, 50.6 + t)], now + t, khz=7030.0)
    now += 4
    t_end = max(r.t1 for r in led.near(7030.0) if r.word == "W1AW")
    early = _run_clock(rule, now, (t_end + 3 + 8) - now - 0.5, 0.25)
    assert early == []
    assert _run_clock(rule, t_end + 3 + 8 + 0.1, 2) == [("W1AW", 7030.0)]


def test_chorus4_step4_a_call_never_waits_past_settle_max() -> None:
    from spot_rule3 import SETTLE_MAX_S
    led = Ledger()
    rule = _stream_rule({}, led)
    now = 20_000.0
    for k in range(40):                                    # DeepCW 80 s behind: waited for, but not past SETTLE_MAX_S
        led.add_deepcw(("d", k), 7030.0, "E", 80.2, 80.0, 10.0, now - 40 + k)
    for w, t in (("CQ", 0), ("CQ", 1), ("DE", 2), ("W1AW", 3), ("W1AW", 4)):
        _it3(rule, led, [(w, 50.0 + t, 50.6 + t)], now + t, khz=7030.0)
    now += 4
    assert _run_clock(rule, now, SETTLE_MAX_S - 2) == []
    assert _run_clock(rule, now + SETTLE_MAX_S, 2) == [("W1AW", 7030.0)]


def test_a_late_itila3_batch_does_not_count_as_itila3_falling_behind() -> None:
    led, now = Ledger(), 50_400.0
    led.add_itila3("b", 7022.7, "G", 867.0, 867.3, 20.0, now)
    for i in range(20):
        led.add_itila3("b", 7022.7, "K0EJ", 263.0 + 3 * i, 263.6 + 3 * i, 20.0, now)
    assert led.lag("i", 7022.7) == pytest.approx(COMMIT_S)


def test_chorus4_a_call_both_decoders_read_waits_for_its_own_decoder_only() -> None:
    """W1AW read by DeepCW already (8 s behind) and now by itila3: it spots 3 s after itila3's read, not 11 s."""
    led = Ledger()
    rule = _stream_rule({}, led)
    now = 10_000.0
    for k in range(40):
        led.add_deepcw(("d", k), 7030.0, "E", 8.2, 8.0, 10.0, now - 40 + k)
    led.add_deepcw(("dd", 1), 7030.0, "W1AW", 12.0, 10.5, 15.0, now)          # DeepCW's copy of the call
    for w, t in (("CQ", 0), ("CQ", 1), ("DE", 2), ("W1AW", 3), ("W1AW", 4)):
        _it3(rule, led, [(w, 50.0 + t, 50.6 + t)], now + t, khz=7030.0)
    now += 4
    t_end = max(r.t1 for r in led.near(7030.0) if r.word == "W1AW" and r.src == "i")
    assert _run_clock(rule, now, (t_end + 3 + 1.7) - now + 0.5, 0.25) == [("W1AW", 7030.0)]
