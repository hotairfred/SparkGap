"""cw_decoder chorus: DeepCW's spots go out; itila2's only where DeepCW agrees or holds no one-Morse-error rival."""
import sparkgap


def _tracker(now=1000.0):
    t = sparkgap.SpotTracker(set(), set())
    t.clock = lambda: now
    t.chorus_rule = object()          # chorus on (the combine step only checks that it is set)
    return t


def _spot(call, khz, stream):
    return {'call': call, 'freq_khz': khz, 'snr': 20, 'wpm': 25, 'method': 'repeat', 'stream': stream, 'why': None}


def test_deepcw_spots_go_out_and_itila2_needs_agreement_or_no_rival() -> None:
    t = _tracker()
    t._dcw_text.append((990.0, 21061.2, frozenset({"TU", "TI7W", "TE7W"})))
    out = t._chorus_combine([_spot("TI7W", 21061.2, 'dcw'),        # DeepCW's
                             _spot("TI7W", 21061.2, 'rbn'),        # itila2 agrees: one spot only
                             _spot("K1ABS", 14025.0, 'rbn'),       # itila2 alone, nothing from DeepCW there: goes out
                             _spot("TE7A", 21061.2, "rbn")])       # itila2 alone, DeepCW read TE7W (A/W one element): held
    calls = [s['call'] for s in out]
    assert calls.count("TI7W") == 1 and "K1ABS" in calls and "TE7A" not in calls
    assert all(s['stream'] == 'rbn' for s in out)


def test_local_stream_untouched_and_respot_after_ten_minutes() -> None:
    t = _tracker()
    out = t._chorus_combine([_spot("W1AW", 7030.0, 'local'), _spot("W1AW", 7030.0, 'dcw')])
    assert sorted(s["stream"] for s in out) == ["local", "rbn"]
    assert t._chorus_combine([_spot("W1AW", 7030.0, 'dcw')]) == []          # the same minute: no second spot
    t.clock = lambda: 1000.0 + sparkgap.CHORUS_S + 1
    assert [s['call'] for s in t._chorus_combine([_spot("W1AW", 7030.0, 'dcw')])] == ["W1AW"]


class _FakeSc:
    def __init__(self, bins):
        self.bins = bins

    def list_bins(self):
        return set(self.bins)


class _FakeScanner:
    """The bits of _ItilaScanner the chorus sweep uses."""
    _window_sec = 30.0

    def __init__(self, texts):
        self._sc = _FakeSc(texts)
        self._bins = {}
        self.texts = dict(texts)

    def _dcw4_take(self, f_hz):
        return self.texts.pop(f_hz, ''), None, 24


def test_c_loop_sweep_sends_deepcw_text_of_every_bin_once_a_window(monkeypatch) -> None:
    monkeypatch.setattr(sparkgap, '_chorus', True)
    monkeypatch.setattr(sparkgap, '_spot_rule_on', True)
    monkeypatch.setattr(sparkgap, '_dcw4_on', 2)
    sc = _FakeScanner({21025000.0: "CQ TEST K1ABC K1ABC", 21030000.0: ""})
    sparkgap._chorus_sweep([sc], 100.0)
    st = sc._bins[21025000.0]
    assert [(i.window_text, i.decoder) for i in st['pending']] == [("CQ TEST K1ABC K1ABC", 'deepcw')]
    assert 21030000.0 not in sc._bins                    # no text, no bin state
    sc.texts[21025000.0] = "CQ TEST K1ABC"
    sparkgap._chorus_sweep([sc], 110.0)                  # within the window: not taken yet
    assert len(st['pending']) == 1
    sparkgap._chorus_sweep([sc], 131.0)
    assert len(st['pending']) == 2


def test_c_loop_sweep_off_unless_chorus(monkeypatch) -> None:
    monkeypatch.setattr(sparkgap, '_chorus', False)
    sc = _FakeScanner({21025000.0: "CQ TEST K1ABC"})
    sparkgap._chorus_sweep([sc], 100.0)
    assert sc._bins == {}


def test_no_second_spot_when_the_decoders_land_either_side_of_a_half_khz() -> None:
    """The re-spot check is by distance (0.5 kHz), not a rounded kHz: 7030.45 and 7030.55 are one station."""
    t = _tracker()
    out = t._chorus_combine([_spot("W1AW", 7030.45, 'dcw'), _spot("W1AW", 7030.55, 'rbn')])
    assert [s['call'] for s in out] == ["W1AW"]


def test_c_loop_sweep_marks_its_bins_seen(monkeypatch) -> None:
    """A bin the sweep makes carries c_seen, so collect()'s idle check frees it when DeepCW goes quiet."""
    monkeypatch.setattr(sparkgap, '_chorus', True)
    monkeypatch.setattr(sparkgap, '_spot_rule_on', True)
    monkeypatch.setattr(sparkgap, '_dcw4_on', 2)
    sc = _FakeScanner({7030000.0: "CQ K1ABC"})
    sparkgap._chorus_sweep([sc], 100.0)
    assert sc._bins[7030000.0]['c_seen'] == 100.0


def test_deepcw_heard_calls_are_not_broadcast() -> None:
    """aggregator-cq-only-off: the chorus rule's heard calls are dropped; itila2's go out as before."""
    class _Rule:
        def __init__(self, heard):
            self.heard, self.spot_why, self.spot_snr = heard, {}, {}
        def end_pass(self):
            return []
        def end_heard(self):
            h, self.heard = self.heard, []
            return h
    from types import SimpleNamespace
    t = _tracker()
    dcw, i2 = _Rule([("K1ABC", 7030.0, None)]), _Rule([("W1AW", 7040.0, None)])
    t.chorus_rule, t.spot_rule, t.local_rule = dcw, i2, None
    t._heard = []
    t._pass_intents = {id(dcw): {7030.0: SimpleNamespace(snr_db=10.0, wpm=20)},
                       id(i2): {7040.0: SimpleNamespace(snr_db=12.0, wpm=22)}}
    t.flush_pass()
    assert [h['call'] for h in t._heard] == ["W1AW"]


def test_deepcw_alone_waits_for_a_second_voice_with_the_extractor_on(monkeypatch) -> None:
    """deepcw_callev: a DeepCW-alone call goes out when itila2 or the extractor has it, else waits up to CALLEV_S."""
    monkeypatch.setattr(sparkgap, '_callev_preset', 'v2')
    monkeypatch.setattr(sparkgap, '_callev_spots', sparkgap.deque())
    now = [1000.0]
    t = sparkgap.SpotTracker(set(), set())
    t.clock = lambda: now[0]
    t.chorus_rule = object()
    assert t._chorus_combine([_spot("EA5ITT", 21035.5, 'dcw')]) == []          # alone: waits
    assert ("EA5ITT", 210355) in t._dcw_wait
    sparkgap._callev_spots.append((1010.0, 21035.4, "EA5ITT"))                  # the extractor spots it
    now[0] = 1030.0
    out = t._chorus_combine([])
    assert [s['call'] for s in out] == ["EA5ITT"] and not t._dcw_wait
    # itila2 is a second voice too
    assert [s['call'] for s in t._chorus_combine([_spot("N4QS", 14095.2, 'rbn'), _spot("N4QS", 14095.2, 'dcw')])] == ["N4QS"]


def test_deepcw_alone_without_a_second_voice_is_held_after_the_wait(monkeypatch) -> None:
    monkeypatch.setattr(sparkgap, '_callev_preset', 'v2')
    monkeypatch.setattr(sparkgap, '_callev_spots', sparkgap.deque())
    now = [1000.0]
    t = sparkgap.SpotTracker(set(), set())
    t.clock = lambda: now[0]
    t.chorus_rule = object()
    assert t._chorus_combine([_spot("TE7W", 21061.2, 'dcw')]) == []
    now[0] = 1000.0 + sparkgap.CALLEV_S + 1
    assert t._chorus_combine([]) == [] and not t._dcw_wait


def test_extractor_off_leaves_the_chorus_as_it_was(monkeypatch) -> None:
    monkeypatch.setattr(sparkgap, '_callev_preset', None)
    t = _tracker()
    assert [s['call'] for s in t._chorus_combine([_spot("F6ARC", 21055.5, 'dcw')])] == ["F6ARC"]


def test_extractor_alone_is_overruled_where_itila2_reads_a_known_call_one_off(monkeypatch) -> None:
    monkeypatch.setattr(sparkgap, '_callev_preset', 'v2')
    monkeypatch.setattr(sparkgap, '_callev_spots', sparkgap.deque())
    t = _tracker()
    t.valid_calls = {"WS0T", "VP2V"}                                   # known: WS0T (and a piece, VP2V)
    for k in range(3):                                                  # itila2 read WS0T there, 5 times in all
        t._i2_text.append((900.0 + k * 30, 7036.1, ["CQ", "DE", "WS0T", "WS0T", "K"][k % 2:]))
    t3 = _tracker()                                                     # twice is too few (LY6T in garbage, LY6C real)
    t3.valid_calls = {"LY6T"}
    t3._i2_text.extend([(950.0, 14066.1, ["?E", "LY6T"]), (980.0, 14066.1, ["?IES", "LY6T"])])
    sparkgap._callev_spots.append((995.0, 14066.1, "LY6C"))
    assert [s['call'] for s in t3._chorus_combine([_spot("LY6C", 14066.1, 'dcw')])] == ["LY6C"]
    sparkgap._callev_spots.append((995.0, 7036.1, "WS4T"))              # the extractor agrees with DeepCW's bust
    assert t._chorus_combine([_spot("WS4T", 7036.1, 'dcw')]) == []
    assert not t._dcw_wait
    # a known call of ours only where the known rival was read 5+ times to ours at most once (here 5 to 0: held);
    # never by a shorter piece of it
    t.valid_calls |= {"WS4T"}
    assert t._chorus_combine([_spot("WS4T", 7036.1, 'dcw')]) == []
    t2 = _tracker()
    t2.valid_calls = {"VP2V"}
    for k in range(3):
        t2._i2_text.append((900.0 + k * 30, 14045.9, ["CQ", "VP2V", "VP2V"]))
    sparkgap._callev_spots.append((995.0, 14045.9, "VP2VBB"))
    assert [s['call'] for s in t2._chorus_combine([_spot("VP2VBB", 14045.9, 'dcw')])] == ["VP2VBB"]


def test_a_known_call_is_overruled_only_where_itila2_read_the_known_rival_far_more(monkeypatch) -> None:
    monkeypatch.setattr(sparkgap, '_callev_preset', 'v2')
    monkeypatch.setattr(sparkgap, '_callev_spots', sparkgap.deque())
    for reads, want in ((["KA1EFO"] * 6 + ["KA1FO"], []),          # 6 to 1: held (KA1FO is in MASTER.SCP too)
                        (["KA1EFO"] * 4, ["KA1FO"]),                # 4 reads: too few for a known call
                        (["KA1EFO"] * 6 + ["KA1FO"] * 2, ["KA1FO"])):   # ours read twice: kept
        t = _tracker()
        t.valid_calls = {"KA1EFO", "KA1FO"}
        t._i2_text.extend((400.0 + 60 * k, 14033.8, [w]) for k, w in enumerate(reads))
        sparkgap._callev_spots.append((995.0, 14033.8, "KA1FO"))
        assert [s['call'] for s in t._chorus_combine([_spot("KA1FO", 14033.8, 'dcw')])] == want, reads


def test_a_closed_bin_is_released_from_the_chorus_rule_too() -> None:
    """A bin's close reaches every rule that holds it: the chorus rule's copy (DeepCW's windows) went on
    growing over a long run (Chris, #245)."""
    t = sparkgap.SpotTracker(set(), set())
    closed = []

    class Rule:
        def close_bin(self, b):
            closed.append((self, b))
    t.spot_rule, t.chorus_rule = Rule(), Rule()
    t.process_intent(sparkgap.SpotIntent("", 14025.0, 20.0, 25, False, bin_seq=7, closed=True))
    assert closed == [(t.spot_rule, 7), (t.chorus_rule, 7)]


def test_a_portable_form_and_its_base_call_are_one_station_sent_in_the_fuller_form(monkeypatch) -> None:
    """WF8Z-1 12-15 16:31:05 28232.3: DeepCW read W7SWL/B (waiting for a second voice), itila2 spotted W7SWL; the
    chorus took them for two stations and W7SWL went out bare, 25 such beacon spots that day."""
    monkeypatch.setattr(sparkgap, '_callev_preset', 'v2')
    t = _tracker()
    t._second_voice = lambda call, f, now: ''
    assert t._chorus_combine([_spot("W7SWL/B", 28232.3, 'dcw')]) == []                 # DeepCW alone: waits
    out = t._chorus_combine([_spot("W7SWL", 28232.3, 'rbn')])
    assert [s['call'] for s in out] == ["W7SWL/B"]                                       # both agree, the /B form
    assert t._dcw_wait == {}
    assert t._chorus_combine([_spot("W7SWL/B", 28232.3, 'rbn')]) == []                   # once a frequency


def test_a_deepcw_portable_spot_makes_itila2s_bare_call_agree() -> None:
    t = _tracker()
    out = t._chorus_combine([_spot("TI5/VA3RA", 7008.0, 'dcw'), _spot("VA3RA", 7008.0, 'rbn')])
    assert [s['call'] for s in out] == ["TI5/VA3RA"]


def test_a_bare_deepcw_spot_and_itila2s_portable_form_go_out_once() -> None:
    t = _tracker()
    assert [s['call'] for s in t._chorus_combine([_spot("KD0QV", 14056.7, 'dcw')])] == ["KD0QV"]
    assert t._chorus_combine([_spot("KD0QV/7", 14056.7, 'rbn')]) == []                   # the same station, out already


def test_different_stations_sharing_letters_are_not_one() -> None:
    t = _tracker()
    out = t._chorus_combine([_spot("W1AW/8", 14047.0, 'dcw'), _spot("W1AWX", 14047.0, 'rbn')])
    assert sorted(s['call'] for s in out) == ["W1AW/8", "W1AWX"]


def _alone(monkeypatch, beacons=None):
    monkeypatch.setattr(sparkgap, '_callev_preset', 'v2')
    monkeypatch.setattr(sparkgap, '_callev_spots', sparkgap.deque())
    monkeypatch.setattr(sparkgap, '_alone_beacons', beacons)
    return _tracker()


def test_a_beacon_at_its_home_is_a_second_voice_for_deepcw_alone(monkeypatch) -> None:
    """deepcw_alone_beacon: an NCDXF beacon keys its call once in 10 s: itila2 never gets two reads (12-17: 40 held)."""
    t = _alone(monkeypatch, beacons=({}, {"W1DLO": (28221.0, 28221.9), "KB2SEO": (7050.0,)}))
    out = t._chorus_combine([_spot("CS3B", 14100.0, 'dcw'), _spot("W1DLO/B", 28221.7, 'dcw'),
                             _spot("KB2SEO", 7050.0, 'dcw'),          # an archive "beacon" sent without /B: waits
                             _spot("CS3B", 7030.0, 'dcw'),            # an NCDXF call off its frequencies: waits
                             _spot("ZL6B", 14096.3, 'dcw'),           # 3.7 kHz off 14100 (leakage): waits
                             _spot("K4PAR/B", 28217.7, 'dcw')])       # a /B on no list: waits
    assert [s['call'] for s in out] == ["CS3B", "W1DLO/B"]
    assert sorted(k[0] for k in t._dcw_wait) == ["CS3B", "K4PAR/B", "KB2SEO", "ZL6B"]


def test_off_leaves_the_wait_as_it_was(monkeypatch) -> None:
    t = _alone(monkeypatch)
    assert t._chorus_combine([_spot("CS3B", 14100.0, 'dcw')]) == []
def test_a_rival_deepcw_read_less_often_is_no_rival_with_the_option(monkeypatch) -> None:
    """chorus_rival_reads: DeepCW read K4ZW in 3 windows and K4LW once (CQ WW 20m: K4ZW held, never spotted)."""
    for on, out in ((False, []), (True, ["K4ZW"])):
        monkeypatch.setattr(sparkgap, '_rival_reads', on)
        t = _tracker()
        for k in range(3):
            t._dcw_text.append((990.0 - k, 14073.0, frozenset({"CQ", "K4ZW"})))
        t._dcw_text.append((985.0, 14073.0, frozenset({"K4LW"})))
        assert [s['call'] for s in t._chorus_combine([_spot("K4ZW", 14073.0, 'rbn')])] == out


def test_a_rival_read_as_often_or_our_call_read_once_still_holds(monkeypatch) -> None:
    monkeypatch.setattr(sparkgap, '_rival_reads', True)
    t = _tracker()
    t._dcw_text.append((990.0, 14073.0, frozenset({"K4ZW"})))           # read once: below RIVAL_READS
    t._dcw_text.append((985.0, 14073.0, frozenset({"K4LW"})))
    assert t._chorus_combine([_spot("K4ZW", 14073.0, 'rbn')]) == []
    t = _tracker()
    for k in range(2):
        t._dcw_text.append((990.0 - k, 14073.0, frozenset({"K4ZW", "K4LW"})))   # as often: a real dispute
    assert t._chorus_combine([_spot("K4ZW", 14073.0, 'rbn')]) == []


def _clock_tracker():
    now = [1000.0]
    t = sparkgap.SpotTracker(set(), set())
    t.clock = lambda: now[0]
    t.chorus_rule = object()
    return t, now


def test_near_rival_holds_a_mangle_of_the_call_deepcw_read(monkeypatch) -> None:
    """chorus_near_rival: Y9R where DeepCW read TM9R (two off), O9J where it read IO9J (ours a piece): held;
    off, both out (not one Morse error)."""
    for on in (True, False):
        monkeypatch.setattr(sparkgap, '_near_rival', on)
        monkeypatch.setattr(sparkgap, '_silent_listen', False)
        t, now = _clock_tracker()
        t._dcw_text.append((900.0, 14040.9, frozenset({"CQ", "TM9R", "TEST"})))
        t._dcw_text.append((900.0, 14028.4, frozenset({"CQ", "IO9J"})))
        t._dcw_text.append((990.0, 21020.0, frozenset({"VA1T"})))          # VA1EET's rival, read first
        out = [s['call'] for s in t._chorus_combine([_spot("Y9R", 14040.9, 'rbn'), _spot("O9J", 14028.4, 'rbn'),
                                                      _spot("VA1EET", 21020.0, 'rbn')])]
        if not on:
            assert out == ["Y9R", "O9J", "VA1EET"]
            continue
        assert out == []                                          # waiting for DeepCW's text
        now[0] = 1005.0
        t._dcw_text.append((1005.0, 21020.0, frozenset({"VA1EET"})))       # then DeepCW reads VA1EET itself
        now[0] = 1000.0 + sparkgap.SILENT_AFTER_S + 1
        assert [s['call'] for s in t._chorus_combine([])] == ["VA1EET"]   # Y9R and O9J held


def test_near_rival_leaves_the_same_station_a_beacon_and_an_old_read_alone(monkeypatch) -> None:
    monkeypatch.setattr(sparkgap, '_near_rival', True)
    monkeypatch.setattr(sparkgap, '_silent_listen', False)
    t, now = _clock_tracker()
    t._dcw_text.append((990.0, 21071.0, frozenset({"RA0LQ/MM"})))       # the same station
    t._dcw_text.append((990.0, 14100.0, frozenset({"VT6RBP"})))         # a garble of a beacon at home
    t._dcw_text.append((1000.0 - sparkgap.NEAR_RIVAL_S - 5, 7030.0, frozenset({"K1AXY"})))   # two off, too old
    out = [s['call'] for s in t._chorus_combine([_spot("RA0LQ/M", 21071.0, 'rbn'), _spot("VK6RBP", 14100.0, 'rbn'),
                                                  _spot("K1ABC", 7030.0, 'rbn')])]
    assert sorted(out) == ["K1ABC", "RA0LQ/M", "VK6RBP"]


def test_silent_listen_holds_a_call_deepcw_decoded_past_and_waits_otherwise(monkeypatch) -> None:
    """chorus_silent_listen: itila2-alone calls wait SILENT_AFTER_S; Q00T, where DeepCW decoded other words, is
    held; K1ABC, where DeepCW read nothing at all, goes out; W1AW, which DeepCW read later, goes out."""
    monkeypatch.setattr(sparkgap, '_near_rival', False)
    monkeypatch.setattr(sparkgap, '_silent_listen', True)
    t, now = _clock_tracker()
    t._dcw_text.append((980.0, 21090.0, frozenset({"5NN", "TU", "EA8RM"})))
    assert t._chorus_combine([_spot("Q00T", 21090.0, 'rbn'), _spot("K1ABC", 14025.0, 'rbn'),
                              _spot("W1AW", 7030.0, 'rbn')]) == []           # all waiting
    now[0] = 1015.0
    t._dcw_text.append((1015.0, 7030.0, frozenset({"CQ", "W1AW"})))
    assert t._chorus_combine([]) == []                                       # not due yet
    now[0] = 1000.0 + sparkgap.SILENT_AFTER_S + 1
    assert sorted(s['call'] for s in t._chorus_combine([])) == ["K1ABC", "W1AW"]


def test_both_off_the_chorus_is_as_before(monkeypatch) -> None:
    monkeypatch.setattr(sparkgap, '_near_rival', False)
    monkeypatch.setattr(sparkgap, '_silent_listen', False)
    t, now = _clock_tracker()
    t._dcw_text.append((980.0, 21090.0, frozenset({"5NN", "TU", "EA8RM"})))
    assert [s['call'] for s in t._chorus_combine([_spot("Q00T", 21090.0, 'rbn')])] == ["Q00T"]
    assert t._silent_wait == []


def test_chorus3_names_itila3_in_its_log_lines(monkeypatch, caplog) -> None:
    # chorus3's seat is itila3: its log lines and its second voice say so (node_stats reads either)
    import logging
    monkeypatch.setattr(sparkgap, '_chorus3', True)
    t = _tracker()
    t._dcw_text.append((990.0, 21061.2, frozenset({"TI7W"})))
    t._i2_spots.append((995.0, 14025.0, "K1ABS"))
    assert t._second_voice("K1ABS", 14025.0, 1000.0) == 'itila3'
    with caplog.at_level(logging.INFO, logger=sparkgap.log.name):
        t._chorus_combine([_spot("TI7W", 21061.2, 'dcw'), _spot("TI7W", 21061.2, 'rbn')])
    assert any("TI7W 21061.2: itila3 too" in r.getMessage() for r in caplog.records)
    assert not any("itila2" in r.getMessage() for r in caplog.records if "CHORUS" in r.getMessage())
