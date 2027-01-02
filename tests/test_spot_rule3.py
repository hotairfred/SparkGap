"""spot_rule3: the Gated Rule on itila3's decodes, a buffer per bin and a log of decodes
(cdub89/SparkGap#86)."""

from __future__ import annotations

from collections import Counter

from spot_rule2 import BUFFER_CHARS
from spot_rule3 import SETTLE_S, StreamSpotRule, known_odds

WPM = 20
GAP = 8.4 / WPM  # one word gap at 20 WPM (PARIS: 7 dits of 1.2 / WPM s)


def _rule() -> StreamSpotRule:
    return StreamSpotRule(shape=lambda _c: "active", listed=None)


def _send(
    rule: StreamSpotRule,
    words: str,
    now: float,
    khz: float = 7030.0,
    bin_id: int = 1,
    level: float = 20.0,
    step: float = 0.0,
    wpm: int = WPM,
) -> float:
    """Feed words one decode each (now advancing by step); returns the time after the last."""
    t = now
    for w in words.split():
        rule.feed_decode(bin_id, khz, w, now, t, t + 0.3, level, level, wpm, 8.0)
        t += 0.3 + GAP
        now += step
    return now


def _window(rule: StreamSpotRule, bin_id: int = 1) -> int:
    return rule._bufs[bin_id][0]


def test_a_bin_is_one_buffer_of_its_last_characters() -> None:
    rule = _rule()
    _send(rule, " ".join(f"W{i}AW" for i in range(80)), 0.0)
    buf = rule.buffer(_window(rule))
    assert buf[-1] == "W79AW" and sum(len(w) + 1 for w in buf) <= BUFFER_CHARS
    assert "W0AW" not in buf


def test_sign_offs_count_across_the_runner_s_pauses() -> None:
    """A runner with no CQ or TEST: its report and its TU <call> come in two transmissions with the
    caller's reply between them, unheard on this bin. The buffer reads them as one QSO (D4L)."""
    rule = _rule()
    now = 0.0
    for caller in ("LY2DX", "G3NDS", "DL1AB"):
        now = _send(rule, f"D4L {caller} 5NN 14", now, step=1.0) + 4.0  # the caller replies
        now = _send(rule, "TU D4L", now, step=1.0)
    decided = rule.latest("D4L", 7030.0)
    assert decided is not None and decided[0] == 0, decided


def test_only_the_decoded_call_is_read_at_its_own_level() -> None:
    """K1DW calling N4GO stays in N4GO's buffer: each later N4GO decode does not read K1DW again at
    N4GO's level (gate 9 would see a stronger copy of K1DW there)."""
    rule = _rule()
    now = _send(rule, "CQ N4GO", 0.0, khz=7045.7, step=1.0)
    now = _send(rule, "K1DW", now, khz=7045.7, level=3.0, step=1.0)
    _send(rule, "TU N4GO N4GO N4GO", now, khz=7045.7, level=25.0, step=1.0)
    k1dw = [r for r in rule._reads if r[1] == "K1DW"]
    assert [(r[2], r[3]) for r in k1dw] == [(7045.7, 3.0)]


def test_morse_near_counts_decodes_over_its_ten_minutes() -> None:
    """II9P decoded 4 times, then busted as H9P twice 5 minutes later, long after II9P left the
    buffer: H9P is the bust."""
    rule = _rule()
    now = _send(rule, "TEST II9P II9P TEST II9P II9P", 0.0, step=2.0)
    now = _send(rule, " ".join(f"K{i}XYZ" for i in range(40)), now + 300.0, step=1.0)
    assert "II9P" not in rule.buffer(_window(rule))
    _send(rule, "TEST H9P H9P", now, step=1.0)
    decided = rule.latest("H9P", 7030.0)
    assert decided is not None and decided[0] == 4 and "II9P" in decided[1]


def test_a_cut_off_call_decoded_only_in_bins_that_decode_it_whole_is_held() -> None:
    rule = _rule()
    _send(rule, "CQ 6TK1O CQ K1O CQ 6TK1O CQ K1O K1O", 0.0, step=1.0)
    decided = rule.latest("K1O", 7030.0)
    assert decided is not None and decided[0] == 4 and "6TK1O" in decided[1]


def test_busted_copy_counts_decodes() -> None:
    """K1SX decoded three times, K1SK twice nearby: K1SK is the bust."""
    rule = _rule()
    now = _send(rule, "CQ K1SX K1SX K1SX", 0.0, step=1.0)
    _send(rule, "CQ K1SK K1SK", now + 10.0, khz=7030.1, bin_id=2, step=1.0)
    decided = rule.latest("K1SK", 7030.1)
    assert decided is not None and decided[0] == 4 and "K1SX" in decided[1]


def test_a_call_spots_only_after_it_settles() -> None:
    rule = _rule()
    _send(rule, "CQ CQ DE W1AW W1AW", 100.0)
    assert rule.end_pass() == []  # held: another bin's copy may still come
    _send(rule, "K", 100.0 + SETTLE_S + 0.1)
    assert rule.end_pass() == [("W1AW", 7030.0)]


def test_a_portable_form_decoded_twice_goes_out_in_that_form() -> None:
    rule = _rule()
    _send(rule, "CQ DE VE2PID/W1 VE2PID/W1", 50.0)
    _send(rule, "K", 50.0 + SETTLE_S + 0.1)
    assert rule.end_pass() == [("VE2PID/W1", 7030.0)]


def test_the_buffer_ends_with_its_bin_and_its_decodes_stay_logged() -> None:
    rule = _rule()
    _send(rule, "CQ W1AW", 0.0)
    window = _window(rule)
    rule.close_bin(1)
    assert 1 not in rule._bufs and rule.buffer(window) == []
    assert rule._ev_calls[70300][-1][2] == {"W1AW": 1}


def test_a_held_call_settles_with_no_later_decode() -> None:
    rule = _rule()
    _send(rule, "CQ CQ DE W1AW W1AW", 100.0)
    rule.tick(100.0 + SETTLE_S + 0.1)  # flush_pass: the band went quiet
    assert rule.end_pass() == [("W1AW", 7030.0)]


def test_a_spot_takes_its_own_decode_s_speed() -> None:
    rule = _rule()
    _send(rule, "CQ CQ DE W1AW W1AW", 100.0, wpm=18)
    _send(rule, "K", 100.0 + SETTLE_S + 0.1, wpm=40)
    assert rule.end_pass() == [("W1AW", 7030.0)] and rule.spot_wpm == {"W1AW": 18}


def test_a_frequency_no_longer_fed_keeps_no_old_decodes() -> None:
    rule = _rule()
    _send(rule, "CQ W1AW", 0.0)
    _send(rule, "CQ K1ABC", 700.0, khz=7040.0, bin_id=2)
    assert 70300 not in rule._ev_calls and 70400 in rule._ev_calls


def _listed_rule(*known: str) -> StreamSpotRule:
    return StreamSpotRule(shape=lambda _c: "active", listed=lambda c: c in known)


def test_known_odds_weigh_the_split_and_the_prior() -> None:
    assert known_odds(16, 10) > 1.0  # NA8V read as X8V 16 times, as NA8V 10: its busts
    assert known_odds(32, 31) > 1.0  # NE2V read as D2V
    assert known_odds(10, 1) < 1.0  # an unknown call read 10 times beside 1 stray read: its own


def test_a_known_call_is_not_outvoted_by_its_own_merged_reading() -> None:
    """NA8V's fist merges N and A: read X8V 16 times, NA8V 10 (cwt40)."""
    rule = _listed_rule("NA8V")
    now = 0.0
    for _ in range(10):
        now = _send(rule, "CQ X8V NA8V", now, step=5.0)
    now = _send(rule, "CQ X8V CQ X8V CQ X8V", now, step=5.0)
    _send(rule, "CQ X8V CQ X8V CQ X8V", now, step=5.0)
    decided = rule.latest("X8V", 7030.0)
    assert decided is not None and decided[0] == 4 and "NA8V" in decided[1], decided


def test_an_unknown_call_read_far_more_than_a_known_neighbour_stands() -> None:
    rule = _listed_rule("NA8V")
    now = _send(rule, "CQ NA8V", 0.0, step=5.0)
    for _ in range(5):
        now = _send(rule, "CQ X8V X8V", now, step=5.0)
    assert rule._morse_rival("X8V", 7030.0, now) == ""  # 10 reads to 1: its own station
    tie = _listed_rule("NA8V")
    now = _send(tie, "CQ NA8V CQ X8V", 0.0, step=5.0)
    assert tie._morse_rival("X8V", 7030.0, now) == "NA8V"  # 1 read each: the known call's bust


def test_run_owner_uses_stream_signs_and_counts_one_per_decode() -> None:
    """spot_rule3 stores runner signs directly in self._signs so Gate 13's run_owner works;
    a single TU CALL TEST decode counts once, not three times."""
    for on, want_gate in ((False, 0), (True, 13)):
        r = StreamSpotRule(shape=lambda _c: "active", listed=None, run_owner=on)
        now = _send(r, "CQ CWT W4SPR", 0.0, khz=14030.0, bin_id=1, step=1.0)
        now = _send(r, "CQ CWT W4SPR", now + 20.0, khz=14030.0, bin_id=1, step=1.0)
        _send(r, "CQ T WI IPA KT4XN KT4XN", now + 10.0, khz=14030.1, bin_id=2, step=1.0)
        decided = r.latest("KT4XN", 14030.1)
        assert decided is not None and decided[0] == want_gate, (on, decided)

    one = StreamSpotRule(shape=lambda _c: "active", listed=None, run_owner=True)
    now = _send(one, "TU K1ABC TEST", 0.0, khz=14030.0, bin_id=1, step=1.0)
    _send(one, "CQ T WI IPA KT4XN KT4XN", now + 10.0, khz=14030.0, bin_id=2, step=1.0)
    decided = one.latest("KT4XN", 14030.0)
    assert decided is not None and decided[0] == 0, decided


def _scp_rule(scp: set[str] | None) -> StreamSpotRule:
    return StreamSpotRule(
        shape=lambda _c: "active", listed=lambda _c: False,
        scp_known=(lambda c: c in scp) if scp else None,
    )


def test_scp_known_waives_the_extra_read_for_a_call_read_as_a_runner_twice() -> None:
    """spot_rule_scp_known on decodes (cdub89/SparkGap#86, Fred's point 2): M0X off the known
    list, on MASTER.SCP, read as a runner in two decodes needs no extra read."""
    for scp, want in (({"M0X"}, 0), (None, 3), ({"OTHER"}, 3)):
        r = _scp_rule(scp)
        now = _send(r, "TEST M0X", 0.0, khz=14071.5, step=1.0)
        _send(r, "TU M0X TEST", now + 20.0, khz=14071.5, step=1.0)
        decided = r.latest("M0X", 14071.5)
        assert decided is not None and decided[0] == want, (scp, decided)


def test_scp_known_reads_no_caller_and_no_tu_before_de_as_a_runner() -> None:
    r = _scp_rule({"DJ9DZ"})
    now = _send(r, "SN5N 5NN 15 TU SN5N TEST DJ9DZ", 0.0, khz=21029.5, step=1.0)
    _send(r, "DJ9DZ DJ9DZ", now + 20.0, khz=21029.5, step=1.0)
    assert r._ran("DJ9DZ", 21029.5, now + 30.0) == 1  # once after the runner's TEST: a caller
    r = _scp_rule({"N7HRK"})
    now = _send(r, "CQ N7HRK", 0.0, khz=7112.0, step=1.0)
    now = _send(r, "FB TU N7HRK DE KB0HXL", now + 20.0, khz=7112.0, step=1.0)
    assert r._ran("N7HRK", 7112.0, now) == 1  # the CQ only: TU N7HRK DE thanks the other station


def test_a_portable_form_read_before_its_bin_closed_still_counts() -> None:
    """main's FORM_KHZ/FORM_S on decodes: KD0QV/7 read once each side of a pause that closed the
    bin goes out as KD0QV/7, not KD0QV."""
    r = _rule()
    now = _send(r, "CQ KD0QV/7 KD0QV", 0.0, khz=7030.0, bin_id=1, step=1.0)
    r.close_bin(1)
    _send(r, "CQ KD0QV/7 K", now + 6.0, khz=7030.1, bin_id=2, step=1.0)
    assert r._slash_form("KD0QV", _window(r, 2)) == "KD0QV/7"
    lone = _rule()
    _send(lone, "CQ KD0QV/7 KD0QV", 0.0, khz=7030.0, bin_id=1, step=1.0)
    assert lone._slash_form("KD0QV", _window(lone, 1)) == "KD0QV"  # one read is not enough


CALLERS = (
    "DL1AB G4XYZ OH2BH SP9KR F5NQL EA3ABC I2WIJ HA8RM OE1XUU S57DX YU1EW LZ2CJ OK2PO ON4UN "
    "PA3EWP SM5AQD LA8OM 9A1A UR5QU YO3APJ"
).split()


def test_a_contest_runner_s_reads_past_the_buffer_still_count() -> None:
    """Fred's point 3 (cdub89/SparkGap#86): OK1PI's first read scrolled out of the 256 characters
    under the exchanges, refused at gate 3 (1 of 2 reads), and then at gate 4 on a tie with any
    caller left in the buffer; the bin's log of decodes still has both reads."""
    exchanges = " ".join(f"{c} 5NN 14 TU" for c in CALLERS)  # 300+ characters, no OK1PI
    r = StreamSpotRule(shape=lambda _c: "active", listed=lambda _c: True)
    now = _send(r, "TEST OK1PI", 0.0, khz=14030.0, bin_id=1, step=1.0)
    now = _send(r, exchanges, now, khz=14030.0, bin_id=1, step=0.5)
    assert "OK1PI" not in r.buffer(_window(r, 1))
    _send(r, "TEST OK1PI", now + 5.0, khz=14030.0, bin_id=1, step=1.0)
    decided = r.latest("OK1PI", 14030.0)
    assert decided is not None and decided[0] == 0, decided


def test_two_bins_on_one_signal_are_not_two_reads() -> None:
    r = StreamSpotRule(shape=lambda _c: "active", listed=lambda _c: True)
    _send(r, "TEST OK1PI", 0.0, khz=14030.0, bin_id=1, step=1.0)
    _send(r, "TEST OK1PI", 0.0, khz=14030.08, bin_id=2, step=1.0)  # the same transmission, 80 Hz up
    assert r._call_reads("OK1PI", ["TEST", "OK1PI"], 14030.0, 2.0) == 1


def test_a_decode_s_call_is_the_one_its_buffer_reads() -> None:
    """A call split from a run (CQ POTADEW3RA) or an NCDXF beacon's rewritten copy (UH6RS is
    KH6RS) is judged as the buffer reads it."""
    r = _rule()
    _send(r, "CQ POTADEW3RA CQ POTADEW3RA", 0.0, khz=7030.0, step=1.0)
    assert r.latest("W3RA", 7030.0) is not None
    r = _rule()
    _send(r, "UH6RS UH6RS", 0.0, khz=14100.0, step=1.0)
    assert r.latest("KH6RS", 14100.0) is not None and r.latest("UH6RS", 14100.0) is None


def test_one_tu_call_test_is_one_runner_read() -> None:
    r = _scp_rule({"M0X"})
    now = _send(r, "TU M0X TEST", 0.0, khz=14071.5, step=1.0)
    assert r._ran("M0X", 14071.5, now) == 1


def _signed(r: StreamSpotRule) -> Counter[str]:
    return sum((sg for d in r._signs.values() for _, _, sg in d), Counter())


def test_a_sign_the_next_word_disproves_is_taken_back() -> None:
    """CQ S52Y DE N8EM: N8EM sends; S52Y, credited when CQ S52Y came in, signed nothing."""
    r = _rule()
    _send(r, "CQ S52Y DE N8EM", 0.0, step=1.0)
    assert _signed(r) == Counter({"N8EM": 1})


def test_one_cq_call_test_is_one_sign() -> None:
    r = _rule()
    _send(r, "CQ K1ABC TEST", 0.0, step=1.0)
    assert _signed(r) == Counter({"K1ABC": 1})


def _late_batch(rule: StreamSpotRule) -> list[tuple[str, float]]:
    """WF8Z-1 2026-12-30 14:00Z, 7022.7: itila3 handed over K0EJ's CQs (audio t=263-296 s) in one batch with a new
    noise word (t=867 s), 9.5 minutes late; the rule took the old CQs as new and spotted K0EJ, by then gone (the CWT
    had ended) and someone else on the frequency."""
    now = 900.0
    rule.feed_decode(1, 7022.7, "G", now, 867.0, 867.3, 20.0, 20.0, WPM, 8.0)
    t = 263.0
    for w in "K0EJ CQ CWT K0EJ CQ CWT K0EJ CQ CWT K0EJ".split():
        rule.feed_decode(1, 7022.7, w, now, t, t + 0.3, 20.0, 20.0, WPM, 8.0)
        t += 3.0
    rule.tick(now + SETTLE_S + 0.1)
    return rule.end_pass()


def test_late_words_off_by_default_an_old_batch_still_spots() -> None:
    assert _late_batch(_rule()) == [("K0EJ", 7022.7)]


def test_late_words_a_batch_handed_over_minutes_late_is_not_judged(caplog) -> None:
    rule = _rule()
    rule.late_s = 30.0
    with caplog.at_level("INFO", logger="spot_rule3"):
        assert _late_batch(rule) == []
    late = [r.getMessage() for r in caplog.records if r.getMessage().startswith("SPOT RULE late")]
    assert late and all("K0EJ 7022.7 kHz" in m for m in late)          # each late call logged, with its kHz


def test_late_words_words_in_order_still_spot() -> None:
    """A normal bin: words in order, each the bin's newest; late_s changes nothing."""
    rule = _rule()
    rule.late_s = 30.0
    _send(rule, "CQ CQ DE W1AW W1AW", 100.0)
    _send(rule, "K", 100.0 + SETTLE_S + 0.1)
    assert rule.end_pass() == [("W1AW", 7030.0)]


def _join_rule(strength: dict[str, int], on: bool = True) -> StreamSpotRule:
    rule = StreamSpotRule(shape=lambda _c: "active", listed=None, clip_strength=lambda c: strength.get(c, 0))
    rule.clip_join = on
    return rule


def _spots_after(rule: StreamSpotRule, words: list[tuple[str, float]], now: float = 100.0) -> list[tuple[str, float]]:
    """Feed (word, audio start) pairs at the same wall time, then let the clock run past every settle."""
    for w, t in words:
        rule.feed_decode(1, 7054.9, w, now, t, t + 0.6, 20.0, 20.0, WPM, 8.0)
    out: list[tuple[str, float]] = []
    for dt in (1.0, 2.5, 4.5, 6.0):
        rule.tick(now + dt)
        out += rule.end_pass()
    return out


N8C_T = [("CQ", 0.0), ("CQ", 1.0), ("DE", 2.0), ("N8C", 3.0), ("T", 4.5), ("N8C", 6.0), ("T", 7.5)]   # WF8Z-1 12-31 17:11Z: N8C, a gap, T


def test_clip_join_off_by_default_the_split_call_spots() -> None:
    assert _spots_after(_join_rule({"N8CT": 29}, on=False), N8C_T) == [("N8C", 7054.9)]


def test_clip_join_a_late_last_letter_holds_the_short_call(caplog) -> None:
    with caplog.at_level("INFO", logger="spot_rule3"):
        assert _spots_after(_join_rule({"N8CT": 29}), N8C_T) == []
    assert any("clip-join held N8C 7054.9 kHz: read beside T, N8CT" in r.getMessage() for r in caplog.records)


def test_clip_join_a_lead_letter_read_apart_holds_too() -> None:
    words = [("CQ", 0.0), ("DE", 1.0), ("X", 2.0), ("E2AD", 3.2), ("X", 5.0), ("E2AD", 6.2), ("K", 8.0)]   # XE2AD: X, a gap, E2AD
    assert _spots_after(_join_rule({"XE2AD": 7, "E2AD": 0}), words) == []


def test_clip_join_the_end_of_an_over_is_no_part_of_a_call() -> None:
    words = [("CQ", 0.0), ("CQ", 1.0), ("DE", 2.0), ("AI7R", 3.0), ("AI7R", 4.2), ("K", 5.4)]     # AI7R K: not AI7RK
    assert _spots_after(_join_rule({"AI7RK": 99, "AI7R": 41}), words) == [("AI7R", 7054.9)]


def test_clip_join_a_join_rbn_hardly_knows_holds_nothing() -> None:
    words = [("CQ", 0.0), ("DE", 1.0), ("W1VD", 2.0), ("E", 3.2), ("W1VD", 4.4), ("E", 5.6)]
    assert _spots_after(_join_rule({"W1VDE": 2, "W1VD": 0}), words) == [("W1VD", 7054.9)]


def test_clip_join_the_clip_check_reads_the_other_decoder_s_copy() -> None:
    """KB3NKL read whole by one chorus decoder, B3NKL by the other (WF8Z-1 2026-12-26): B3NKL is held."""
    strength = {"KB3NKL": 73, "B3NKL": 22}
    for on, want in ((False, [("B3NKL", 7054.9)]), (True, [])):
        a, b = _join_rule(strength, on), _join_rule(strength, on)
        if on:
            a.clip_peer, b.clip_peer = b, a
        for w, t in [("CQ", 0.0), ("KB3NKL", 1.0), ("KB3NKL", 2.5)]:
            a.feed_decode(1, 7054.9, w, 90.0, t, t + 0.6, 20.0, 20.0, WPM, 8.0)
        assert _spots_after(b, [("CQ", 0.0), ("CQ", 1.0), ("B3NKL", 2.0), ("B3NKL", 3.5)]) == want, on


def test_clip_join_a_station_rbn_knows_well_itself_is_no_clip() -> None:
    """OM2X (a CQ WW 2026 log, 119 RBN skimmers) read beside a stray W: OM2XW (156) is not twice as well known."""
    words = [("CQ", 0.0), ("TEST", 1.0), ("OM2X", 2.0), ("W", 3.2), ("OM2X", 4.4), ("TEST", 5.6)]
    assert _spots_after(_join_rule({"OM2XW": 156, "OM2X": 119}), words) == [("OM2X", 7054.9)]


def _pad(strength: dict[str, int], scp: set[str], shorter_reads: int, call: str, on: bool = True) -> list[str]:
    """The shorter call read shorter_reads times on another bin a minute earlier (its own QSO), then call (a letter
    more) CQing three times, read more than the shorter one as in the live cases: the calls spotted."""
    short = call[:-1]
    rule = StreamSpotRule(shape=lambda _c: "active", listed=None, clip_strength=lambda c: strength.get(c, 0))
    rule.pad_busts, rule.pad_keep = on, scp.__contains__
    t = 0.0
    for w in ["TU"] + [short] * shorter_reads + ["5NN"]:
        rule.feed_decode(2, 7054.9, w, 40.0, t, t + 0.6, 20.0, 20.0, WPM, 8.0)
        t += 1.2
    rule.close_bin(2)
    words = [("CQ", 0.0), ("CQ", 1.0), ("DE", 2.0), (call, 3.0), (call, 4.2), (call, 5.4), ("K", 6.6)]
    return [c for c, _ in _spots_after(rule, words) if c == call]


def test_pad_busts_off_by_default_the_padded_call_spots() -> None:
    assert _pad({"AA5AD": 29}, set(), 2, "AA5ADK", on=False) == ["AA5ADK"]


def test_pad_busts_a_letter_too_many_is_held(caplog) -> None:
    """AA5ADK (WF8Z-1 12-2x): AA5AD, read here, with an end-of-over K glued on."""
    with caplog.at_level("INFO", logger="spot_rule2"):
        assert _pad({"AA5AD": 29}, set(), 2, "AA5ADK") == []
    assert any("pad-bust held AA5ADK" in r.getMessage() and "padded copy of AA5AD" in r.getMessage() for r in caplog.records)


def test_pad_busts_a_call_master_scp_lists_is_never_held() -> None:
    """VA3RAC: RBN hears its clip VA3RA more (other skimmers clip it too); MASTER.SCP knows VA3RAC."""
    assert _pad({"VA3RA": 100}, {"VA3RAC"}, 2, "VA3RAC") == ["VA3RAC"]


def test_pad_busts_one_read_of_the_shorter_call_is_not_enough() -> None:
    assert _pad({"AA5AD": 29}, set(), 1, "AA5ADK") == ["AA5ADK"]


def test_pad_busts_only_a_glued_k_pads_a_call() -> None:
    """W3KBS (24 RBN skimmers on 2027-01-01, none the week before) beside W3KB: a real call, not W3KB padded. Only the
    over's K counts as glued on."""
    assert _pad({"W3KB": 21}, set(), 2, "W3KBS") == ["W3KBS"]
    assert _pad({"W5TE": 48}, set(), 2, "W5TET") == ["W5TET"]
    assert _pad({"WZ6T": 62}, set(), 2, "WZ6TK") == []
