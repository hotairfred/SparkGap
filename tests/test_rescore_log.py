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


def test_a_spot_logs_its_calls_tone_against_the_cq(monkeypatch, caplog) -> None:
    monkeypatch.setattr(sparkgap, '_fp_on', True)
    monkeypatch.setattr(sparkgap, '_fp_words', sparkgap.deque())
    for w, off, lvl, dit in (("CQ", 0.4, 60, 34), ("TEST", 0.2, 61, 34), ("YU5M", 0.3, 60, 34), ("YU5M", 0.5, 59, 35),
                             ("K1ABC", 30.0, 45, 40), ("5NN", 0.3, 60, 34), ("EE", 0.3, 10, 34),     # a caller; no calls
                             ("CQ", 400.0, 70, 30), ("CQ", 400.5, 70, 30), ("CQ", 401.0, 70, 30)):   # the next runner up
        sparkgap._fp_add(json.dumps({"w": w, "off": off, "lvl": lvl, "dit": dit}).encode(), 14049000.0, 1000.0)
    assert len(sparkgap._fp_words) == 9                     # 5NN kept too: harmless, a spot is never 5NN
    with caplog.at_level(logging.INFO, logger=sparkgap.log.name):
        sparkgap._fp_check("YU5M", 14049.0, 1010.0)
        sparkgap._fp_check("K1ABC", 14049.0, 1010.0)
        sparkgap._fp_check("W1AW", 14049.0, 1010.0)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("FP ")]
    assert lines[0].endswith("+0.1 Hz -1 dB dit +1%: the CQ's station") and "CQ 14049.0003 kHz" in lines[0]
    assert lines[1].endswith("+29.7 Hz -16 dB dit +18%: another station")
    assert lines[2] == "FP W1AW 14049.0: no DeepCW reads of it (CQ/TEST words near 2)"


def test_the_nearest_cq_group_is_the_calls_own(monkeypatch, caplog) -> None:
    """A runner 90 Hz from a busier neighbour: compared with his own CQs, not the neighbour's."""
    monkeypatch.setattr(sparkgap, '_fp_on', True)
    monkeypatch.setattr(sparkgap, '_fp_words', sparkgap.deque())
    words = [("CQ", 0.0, 60, 34), ("DM4X", 0.2, 60, 34)] + [("CQ", 90.0 + k, 44, 50) for k in range(5)]
    for w, off, lvl, dit in words:
        sparkgap._fp_add(json.dumps({"w": w, "off": off, "lvl": lvl, "dit": dit}).encode(), 21105000.0, 1000.0)
    with caplog.at_level(logging.INFO, logger=sparkgap.log.name):
        sparkgap._fp_check("DM4X", 21105.0, 1010.0)
    line = [r.getMessage() for r in caplog.records if r.getMessage().startswith("FP ")][0]
    assert line.endswith("+0.2 Hz +0 dB dit +0%: the CQ's station")
