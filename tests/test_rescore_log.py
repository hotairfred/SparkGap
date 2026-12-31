"""deepcw_rescore_log: a chorus dispute scored on DeepCW's own frame posteriors (log only)."""
import base64
import json
import logging

import sparkgap

A = sparkgap._RS_ALPHA


def _rows(path):
    """q-encoded rows (q = -4 logp): each frame sure of one class (41 blank)."""
    q = bytearray()
    for k in path:
        q += bytes(0 if j == k else 40 for j in range(42))     # logp 0 for k, -10 for the others
    return base64.b64encode(bytes(q)).decode()


def _path(word):
    p = [41, 41]
    for c in word:
        p += [A.index(c)] * 3 + [41, 41]
    return p


def test_ctc_prefers_the_call_the_frames_hold() -> None:
    rows = sparkgap._rescore_rows(_rows(_path("K1A")))
    assert sparkgap._rescore_ctc(rows, "K1A") > sparkgap._rescore_ctc(rows, "K1B") + 5


def test_a_dispute_is_scored_after_its_wait_and_logged(monkeypatch, caplog) -> None:
    monkeypatch.setattr(sparkgap, '_rescore_on', True)
    monkeypatch.setattr(sparkgap, '_rescore_recs', sparkgap.deque())
    monkeypatch.setattr(sparkgap, '_rescore_pending', [])
    monkeypatch.setattr(sparkgap, '_rescore_last', {})
    rec = json.dumps({"w": "YW5M", "rows": _rows(_path("YU5M")), "d0": 1.0, "d1": 0.5}).encode()
    sparkgap._rescore_add(rec, 14049100.0, 1000.0)
    sparkgap._rescore_add(json.dumps({"w": "CQ", "rows": _rows(_path("CQ"))}).encode(), 14049100.0, 1000.0)  # no digit
    sparkgap._rescore_note(14049.1, "YU5M", "YW5M", "itila2 held for a DeepCW rival", 1010.0)
    sparkgap._rescore_note(14049.1, "YU5M", "YW5M", "itila2 held for a DeepCW rival", 1020.0)     # once in 10 min
    with caplog.at_level(logging.INFO, logger=sparkgap.log.name):
        sparkgap._rescore_due(1050.0)                 # not yet due
        sparkgap._rescore_due(1071.0)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("RESCORE")]
    assert len(lines) == 1 and lines[0].startswith("RESCORE YU5M vs YW5M 14049.1 kHz (itila2 held for a DeepCW rival): LLR +")
    assert lines[0].endswith("over 1 words") and len(sparkgap._rescore_recs) == 1


def test_off_notes_nothing(monkeypatch) -> None:
    monkeypatch.setattr(sparkgap, '_rescore_on', False)
    monkeypatch.setattr(sparkgap, '_rescore_pending', [])
    sparkgap._rescore_note(14049.1, "YU5M", "YW5M", "x", 1000.0)
    assert sparkgap._rescore_pending == []


def _judge_on(monkeypatch):
    monkeypatch.setattr(sparkgap, '_rescore_on', True)
    monkeypatch.setattr(sparkgap, '_rescore_judge', True)
    monkeypatch.setattr(sparkgap, '_rescore_recs', sparkgap.deque())
    monkeypatch.setattr(sparkgap, '_rescore_pending', [])
    monkeypatch.setattr(sparkgap, '_rescore_last', {})
    monkeypatch.setattr(sparkgap, '_rescore_judge_pending', [])
    monkeypatch.setattr(sparkgap, '_wide_judge', None)


def _held_tracker(now):
    t = sparkgap.SpotTracker(set(), set())
    t.clock = lambda: now[0]
    t.chorus_rule = object()
    return t


def _spot(call, khz, stream):
    return {'call': call, 'freq_khz': khz, 'snr': 20, 'wpm': 25, 'method': 'repeat', 'stream': stream, 'why': None}


def test_the_judge_releases_a_held_itila2_call_deepcws_frames_favour(monkeypatch) -> None:
    """deepcw_rescore_judge: itila2's YU5M held for DeepCW's YW5M; DeepCW's own frames read YU5M: out after the wait."""
    _judge_on(monkeypatch)
    now = [1000.0]
    t = _held_tracker(now)
    t._dcw_text.append((995.0, 14049.1, frozenset({"YW5M"})))
    for k in range(3):
        sparkgap._rescore_add(json.dumps({"w": "YW5M", "rows": _rows(_path("YU5M"))}).encode(), 14049100.0, 990.0 + k)
    assert t._chorus_combine([_spot("YU5M", 14049.1, 'rbn')]) == []              # held
    now[0] = 1000.0 + sparkgap.RESCORE_WAIT_S + 1
    out = t._chorus_combine([])
    assert [s['call'] for s in out] == ["YU5M"] and out[0]['stream'] == 'rbn'


def test_the_judge_keeps_a_call_its_frames_do_not_favour(monkeypatch) -> None:
    _judge_on(monkeypatch)
    now = [1000.0]
    t = _held_tracker(now)
    t._dcw_text.append((995.0, 14049.1, frozenset({"YW5M"})))
    sparkgap._rescore_add(json.dumps({"w": "YW5M", "rows": _rows(_path("YW5M"))}).encode(), 14049100.0, 990.0)
    assert t._chorus_combine([_spot("YU5M", 14049.1, 'rbn')]) == []
    now[0] = 1000.0 + sparkgap.RESCORE_WAIT_S + 1
    assert t._chorus_combine([]) == []                                          # DeepCW's frames read YW5M: held


def test_off_the_judge_releases_nothing(monkeypatch) -> None:
    _judge_on(monkeypatch)
    monkeypatch.setattr(sparkgap, '_rescore_judge', False)
    now = [1000.0]
    t = _held_tracker(now)
    t._dcw_text.append((995.0, 14049.1, frozenset({"YW5M"})))
    sparkgap._rescore_add(json.dumps({"w": "YW5M", "rows": _rows(_path("YU5M"))}).encode(), 14049100.0, 990.0)
    t._chorus_combine([_spot("YU5M", 14049.1, 'rbn')])
    now[0] = 1000.0 + sparkgap.RESCORE_WAIT_S + 1
    assert t._chorus_combine([]) == [] and sparkgap._rescore_judge_pending == []


def test_the_judge_never_releases_a_call_where_deepcws_rival_is_out(monkeypatch) -> None:
    """Chris's case on #275: DeepCW's YW5M goes out at 14049.1, itila2's YU5M is held for it; the judge must not
    release YU5M a minute later even when DeepCW's frames favour it: one station, one call."""
    _judge_on(monkeypatch)
    now = [1000.0]
    t = _held_tracker(now)
    t._dcw_text.append((995.0, 14049.1, frozenset({"YW5M"})))
    t._dcw_spots.append((996.0, 14049.1, "YW5M"))                  # DeepCW's call spotted
    for k in range(3):
        sparkgap._rescore_add(json.dumps({"w": "YW5M", "rows": _rows(_path("YU5M"))}).encode(), 14049100.0, 990.0 + k)
    assert t._chorus_combine([_spot("YU5M", 14049.1, 'rbn')]) == []
    now[0] = 1000.0 + sparkgap.RESCORE_WAIT_S + 1
    assert t._chorus_combine([]) == []


def _release_yu5m(monkeypatch):
    """itila2's YU5M held for DeepCW's YW5M, DeepCW's frames favouring YU5M: the tracker at the judge's pass."""
    _judge_on(monkeypatch)
    now = [1000.0]
    t = _held_tracker(now)
    t._dcw_text.append((995.0, 14049.1, frozenset({"YW5M"})))
    for k in range(3):
        sparkgap._rescore_add(json.dumps({"w": "YW5M", "rows": _rows(_path("YU5M"))}).encode(), 14049100.0, 990.0 + k)
    assert t._chorus_combine([_spot("YU5M", 14049.1, 'rbn')]) == []
    now[0] = 1000.0 + sparkgap.RESCORE_WAIT_S + 1
    return t, now


def test_deepcws_rival_in_the_same_pass_as_the_release_goes_out_alone(monkeypatch) -> None:
    """Chris on #275, the reverse order: DeepCW's YW5M arrives in the pass the judge would release YU5M. One
    station, one call: YW5M goes out (DeepCW's), YU5M stays held."""
    t, now = _release_yu5m(monkeypatch)
    out = t._chorus_combine([_spot("YW5M", 14049.1, 'dcw')])
    assert [s['call'] for s in out] == ["YW5M"]


def test_deepcws_rival_after_the_release_is_held(monkeypatch) -> None:
    """Chris on #275: the judge released YU5M; DeepCW's YW5M a minute later must not go out too."""
    t, now = _release_yu5m(monkeypatch)
    assert [s['call'] for s in t._chorus_combine([])] == ["YU5M"]
    now[0] += 60.0
    assert t._chorus_combine([_spot("YW5M", 14049.1, 'dcw')]) == []
    now[0] += sparkgap.CHORUS_S + 1                      # past CHORUS_S the rival is free again
    assert [s['call'] for s in t._chorus_combine([_spot("YW5M", 14049.1, 'dcw')])] == ["YW5M"]


def test_the_wide_judges_beaten_rival_is_held_too(monkeypatch) -> None:
    """The same for the wide judge: its released call carries the rival it beat (_beat); DeepCW's later spot of
    that rival there is held."""
    _judge_on(monkeypatch)

    class Judge:
        def __init__(self):
            self.done = [dict(_spot("YU5M", 14049.1, 'rbn'), _beat="YW5M")]

        def take(self):
            d, self.done = self.done, []
            return d

        def wanted(self, *a):
            return False

    monkeypatch.setattr(sparkgap, '_wide_judge', Judge())
    now = [1000.0]
    t = _held_tracker(now)
    out = t._chorus_combine([])
    assert [s['call'] for s in out] == ["YU5M"] and '_beat' not in out[0]
    now[0] += 30.0
    assert t._chorus_combine([_spot("YW5M", 14049.1, 'dcw')]) == []
