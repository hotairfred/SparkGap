"""tools/eval/referee.py: verdicts on small, known situations."""
import io
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "eval"))

import referee  # pyright: ignore[reportMissingImports]

DAY = "20261129"
HDR = "callsign,de_pfx,de_cont,freq,band,dx,dx_pfx,dx_cont,mode,db,date,speed,tx_mode\n"


def _zip(rows: list[tuple[str, float, str, str]]) -> bytes:
    """rows: (node, kHz, dx, HH:MM:SS); a node named EU-... is in Europe, every other in North America."""
    body = HDR + "".join(f"{n},X,{'EU' if n.startswith('EU') else 'NA'},{f},20m,{dx},X,EU,CQ,20,2026-11-29 {t},30,CW\n"
                         for n, f, dx, t in rows)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(f"{DAY}.csv", body)
    return out.getvalue()


def _hms(s: int) -> str:
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _raw(t: int, f: float, text: str) -> tuple[int, float, str]:
    return (t, f, text)


def _ref(windows, rbn_rows=()) -> referee.Referee:
    return referee.Referee(referee.read_rbn(_zip(list(rbn_rows)), DAY), windows)


def _runner_windows(call: str, f: float, t0: int, n: int = 12, step: int = 30):
    return [_raw(t0 + i * step, f, f"CQ TEST {call} {call} K1AB 5NN 05 TU {call} TEST") for i in range(n)]


def test_a_runner_signing_his_qsos_is_a_runner() -> None:
    ref = _ref(_runner_windows("VO2AC", 21031.5, 3600))
    assert ref.text("VO2AC", 3700, 21031.5)[0] == "runner"


def test_a_caller_sent_a_report_is_a_caller() -> None:
    w = _runner_windows("K3LR", 7001.9, 3600)
    w += [_raw(3700 + i * 30, 7001.9, "AE2DX 5NN 05 AE2DX") for i in range(3)]
    assert _ref(w).text("AE2DX", 3730, 7001.9)[0] == "caller"


def test_a_garbled_copy_of_the_runner_is_a_bust() -> None:
    w = _runner_windows("OK3SN", 14051.2, 3600)
    w.append(_raw(3750, 14051.2, "OK3ST TEST"))
    assert _ref(w).text("OK3ST", 3750, 14051.2)[0] == "bust"


def test_the_runners_own_garbles_count_for_him() -> None:
    # VP2VBB on 14049.8 (CQWW): his CQs read garbled (VP2VXK, VP2VBY) are his, not another runner's
    w = [_raw(3640 + i * 30, 14049.8, "VP2VBB E") for i in range(3)]
    w += [_raw(3650, 14049.8, "CQ TEST VP2VXK VP2VXK"), _raw(3710, 14049.8, "CQ TEST VP2VXK VP2VXK"),
          _raw(3740, 14049.8, "CQ TEST VP2VBY")]
    assert _ref(w).text("VP2VBB", 3700, 14049.8)[0] == "runner"


def test_a_glued_cq_is_read_as_the_rule_reads_it() -> None:
    w = [_raw(3600 + i * 30, 14070.9, "TESTK8GL K8GL TESTK8GL K8GL 5NN4 TU K8GL") for i in range(6)]
    assert _ref(w).text("K8GL", 3700, 14070.9)[0] == "runner"


def test_a_runner_100_hz_away_is_a_neighbour_not_the_owner() -> None:
    w = _runner_windows("DP9A", 14018.2, 3600, n=20)
    w += [_raw(3610 + i * 30, 14018.3, "II2S TEST II2S II2S TEST") for i in range(8)]
    assert _ref(w).text("II2S", 3700, 14018.3)[0] == "runner"


def test_a_call_never_read_there_is_unknown() -> None:
    assert _ref(_runner_windows("K3LR", 7001.9, 3600)).text("N1XX", 3700, 7001.9)[0] == "unknown"


def test_a_weak_station_staying_on_the_frequency_is_a_runner() -> None:
    w = [_raw(3600 + i * 150, 1833.6, "E K3LR E T") for i in range(10)]     # 25 minutes, no signs read
    assert _ref(w).text("K3LR", 4200, 1833.6)[0] == "runner"


def test_rbn_searching_and_pouncing_is_a_caller() -> None:
    rows = []
    for k, f in enumerate((7001.9, 7004.3, 7005.4, 7010.7)):          # a few minutes on each, two skimmers
        for s in ("K1AA", "K2BB"):
            rows.append((s, f, "AE2DX", _hms(3600 + k * 240 + (30 if s == "K2BB" else 0))))
    ref = _ref([], rows)
    assert ref.rbn_view("AE2DX", 3900, 7004.3)[0] == "caller"


def test_rbn_a_steady_frequency_is_a_runner() -> None:
    rows = [(f"K{i}AA", 14069.2, "UW1U", _hms(3600 + i * 60)) for i in range(8)]
    assert _referee_rbn(rows).rbn_view("UW1U", 3900, 14069.2)[0] == "runner"


def _referee_rbn(rows) -> referee.Referee:
    return _ref([], rows)


def test_judge_combines_text_and_rbn() -> None:
    w = _runner_windows("UW1U", 14069.2, 3600)
    rows = [(f"K{i}AA", 14069.2, "UW1U", _hms(3600 + i * 60)) for i in range(8)]
    assert _ref(w, rows).judge("UW1U", 3900, 14069.2)[0] == "runner"
    assert _ref(w).judge("UW1U", 3900, 14069.2)[0] == "lean runner"


def test_logs_give_windows_and_spots(tmp_path) -> None:
    log = tmp_path / "run.log"
    log.write_text("12:00:30 INFO ITILA raw 14015.2 kHz cost=0.20 snr=17.9 rep=18.0 wdb=18,18: 'CQ DL2PR'\n"
                   "12:00:31 INFO SPOT: 14015.20 kHz DL2PR 18 dB 30 WPM [repeat]\n"
                   "12:00:32 INFO *** SPOT:    14015.2  DL2PR         +18 dB  30 WPM  [repeat] ***\n"
                   "12:00:33 INFO *** RTTY SPOT: 14080.0 kHz  K1AB  +10 dB  [x] ***\n")
    win, spots = referee.read_logs([log])
    assert win == [(43230, 14015.2, "CQ DL2PR")]
    assert spots == [(43231, 14015.2, "DL2PR"), (43232, 14015.2, "DL2PR")]


def test_compare_runs_end_to_end(tmp_path, capsys) -> None:
    lines = [f"{_hms(t)} INFO ITILA raw {f:.1f} kHz cost=0.10: '{x}'\n" for t, f, x in _runner_windows("UW1U", 14069.2, 3600)]
    (tmp_path / "run.log").write_text("".join(lines))
    rows = [(f"K{i}AA", 14069.2, "UW1U", _hms(3600 + i * 30)) for i in range(12)]
    rows.append(("K3LR", 14069.2, "UW1U", _hms(3700)))
    (tmp_path / "rbn.zip").write_bytes(_zip(rows))
    referee.main(["compare", "--day", DAY, "--rbn", str(tmp_path / "rbn.zip"), "--log", str(tmp_path / "run.log"),
                  "--node", "K3LR"])
    out = capsys.readouterr().out
    assert "real runners" in out and ": 1" in out.splitlines()[0]
    k3lr = next(l for l in out.splitlines() if l.startswith("K3LR"))
    assert k3lr.split()[1:3] == ["1", "1"]                 # one spot, one real runner spotted


def test_a_garble_read_as_often_as_the_runner_is_a_bust_by_rbn() -> None:
    # CQWW 11-29 14048.5: "II2S TEST EI2S II2S TEST" - our reads split between the spellings; other skimmers
    # spotted II2S there, so EI2S is the garble even with runner signs of its own
    w = [_raw(3600 + i * 30, 14048.5, "II2S TEST EI2S II2S TEST EI2S") for i in range(8)]
    rows = [(f"K{i}AA", 14048.5, "II2S", _hms(3600 + i * 40)) for i in range(9)]
    rows += [("K1ZZ", 14048.5, "EI2S", _hms(3700))]
    ref = _ref(w, rows)
    assert ref.judge("EI2S", 3800, 14048.5)[0] == "bust"
    assert ref.judge("II2S", 3800, 14048.5)[0] == "runner"      # the real spelling is never a bust of its garble


def test_a_cut_off_copy_of_a_longer_call_is_a_bust() -> None:
    # 11-29 7042.8: "TEST K1VUT ... TEST K1V U T": K1V is K1VUT cut off
    w = [_raw(3600 + i * 30, 7042.8, "TEST K1VUT TEST K1V U T TEST K1VUT") for i in range(6)]
    assert _ref(w).text("K1V", 3700, 7042.8)[0] == "bust"


def test_a_log_in_local_time_is_moved_to_utc_by_its_name(tmp_path) -> None:
    # cdub89 on #216: WX7V's seats log CST; the name carries the start in UTC (03:37:34Z = 21:37:34 CST)
    log = tmp_path / "wx7v_20261129_033734Z.log"
    log.write_text("21:37:40 INFO ITILA raw 7039.0 kHz cost=0.10: 'CQ TEST TI7W'\n"
                   "23:59:50 INFO ITILA raw 7039.0 kHz cost=0.10: 'CQ TEST TI7W'\n"
                   "00:10:00 INFO ITILA raw 7039.0 kHz cost=0.10: 'CQ TEST TI7W'\n")
    win, _ = referee.read_logs([log], "20261129")
    assert [t for t, _, _ in win] == [3 * 3600 + 37 * 60 + 40, 5 * 3600 + 59 * 60 + 50, 6 * 3600 + 10 * 60]


def test_a_log_without_a_start_in_its_name_is_taken_as_utc(tmp_path) -> None:
    log = tmp_path / "run.log"
    log.write_text("23:59:50 INFO ITILA raw 7039.0 kHz cost=0.10: 'CQ'\n00:00:10 INFO ITILA raw 7039.0 kHz cost=0.10: 'CQ'\n")
    assert [t for t, _, _ in referee.read_logs([log], "20261129")[0]] == [86390]


def test_rbn_a_runner_who_moves_is_no_caller() -> None:
    # cdub89 on #216: W4RM (92 skimmers) moved within 15 minutes; each frequency is a burst of many skimmers
    rows = []
    for k, f in enumerate((14010.0, 14025.0, 14040.0)):
        rows += [(f"K{i}AA", f, "W4RM", _hms(3600 + k * 300 + i * 10)) for i in range(12)]
    assert _ref([], rows).rbn_view("W4RM", 3900, 14025.0)[0] != "caller"


def test_rbn_a_stay_is_measured_on_its_own_frequency() -> None:
    # cdub89 on #216: TI7W 657 s on 7039.0 was measured from a spot at 7038.2 as 225 s
    rows = [("K1AA", 7038.2, "TI7W", _hms(3600)), ("K2AA", 7038.2, "TI7W", _hms(3610))]
    rows += [(f"K{i}BB", 7039.0, "TI7W", _hms(3600 + i * 60)) for i in range(12)]
    rows += [(f"K{i}CC", f, "TI7W", _hms(3700 + i)) for i, f in enumerate((7020.0, 7020.1, 7050.0, 7050.1))]
    assert _ref([], rows).rbn_view("TI7W", 3900, 7039.0)[0] != "caller"


def test_the_nodes_compared_are_no_evidence_of_their_own_recall() -> None:
    # cdub89 on #216: a runner seen by 9 other skimmers and the node compared is not a 10+ skimmer runner
    w = _runner_windows("UW1U", 14069.2, 3600)
    rows = [(f"K{i}AA", 14069.2, "UW1U", _hms(3600 + i * 40)) for i in range(9)] + [("K3LR", 14069.2, "UW1U", _hms(3700))]
    ref = _ref(w, rows)
    assert ref.runners() == {("UW1U", 14)}
    assert ref.runners(("K3LR",)) == set()


def test_own_node_spots_are_no_evidence_for_its_run() -> None:
    rows = [("WF8Z-1", 14069.2, "UW1U", _hms(3600 + i * 60)) for i in range(8)]
    ref = _ref([], rows)
    assert ref.rbn_view("UW1U", 3900, 14069.2)[1]["skimmers_here"] == 1
    assert ref.rbn_view("UW1U", 3900, 14069.2, exclude=("WF8Z-1",))[1]["skimmers_here"] == 0


def test_a_runner_beside_a_busy_neighbour_is_no_caller_when_rbn_says_runner() -> None:
    # gold set G057, CQWW 11-29 21028.8: DF0CI CQ'd 100 Hz from OZ5W's run; dozens of skimmers spotted DF0CI there
    w = _runner_windows("OZ5W", 21028.9, 3600, n=12)
    w += [_raw(3600 + 15 + i * 60, 21028.8, "CQ DF0CI DF0CI") for i in range(3)]
    rows = [(f"K{i}AA", 21028.8, "DF0CI", _hms(3600 + i * 20)) for i in range(25)]
    v, tv, rv, d = _ref(w, rows).judge("DF0CI", 3700, 21028.8)
    assert v != "caller" and "caller" not in v, (v, d)


def test_a_caller_with_his_own_caller_signs_stays_a_caller_whatever_rbn() -> None:
    # AE2DX, CQWW 11-29 7001.9: "DE AE2DX 5NN 5" is his own exchange sent; 23 skimmers spotting him there change nothing
    w = _runner_windows("K3LR", 7001.9, 3600)
    w += [_raw(3700 + i * 30, 7001.9, "DE AE2DX 5NN 5 DE AE2DX 5NN 5") for i in range(3)]
    rows = [(f"K{i}AA", 7001.9, "AE2DX", _hms(3600 + i * 20)) for i in range(23)]
    assert _ref(w, rows).text("AE2DX", 3730, 7001.9)[0] == "caller"
    assert "caller" in _ref(w, rows).judge("AE2DX", 3730, 7001.9)[0] or _ref(w, rows).judge("AE2DX", 3730, 7001.9)[0] == "CHECK"


def test_two_stations_on_one_frequency_heard_on_different_continents() -> None:
    # gold G078, CQWW 11-28 21036.0: 82 skimmers, mostly in Europe, had LY6O CQing there while from Ohio DK6M ran it
    # and gave LY6O his report: with North American skimmers as the evidence, LY6O is no runner here
    w = _runner_windows("DK6M", 21036.0, 3600)
    w += [_raw(3700 + i * 30, 21036.0, "LY6O 5NN 14 TEST DK6M DK6M") for i in range(2)]
    rows = [(f"EU{i}", 21036.0, "LY6O", _hms(3600 + i * 20)) for i in range(30)]
    rows += [(f"K{i}AA", 21036.0, "DK6M", _hms(3600 + i * 20)) for i in range(20)]
    data = _zip(rows)
    local = {n for n, c in referee.skimmer_continents(data).items() if c == "NA"}
    ref_na = referee.Referee(referee.read_rbn(data, DAY), w, local)
    ref_all = referee.Referee(referee.read_rbn(data, DAY), w)
    assert ref_all.rbn_view("LY6O", 3800, 21036.0)[1]["skimmers_here"] == 30
    assert ref_na.rbn_view("LY6O", 3800, 21036.0)[1]["skimmers_here"] == 0
    assert "runner" not in ref_na.judge("LY6O", 3800, 21036.0)[0]


def test_one_window_with_an_exchange_does_not_make_a_caller() -> None:
    # one misread "LY6O 5NN 14" is not enough: a call's own caller signs decide when read twice
    w = [_raw(3600 + i * 30, 14040.0, "CQ TEST K1ABC K1ABC") for i in range(2)]
    w.append(_raw(3700, 14040.0, "K1ABC 5NN 14"))
    assert _ref(w).text("K1ABC", 3700, 14040.0)[0] != "caller"


def test_an_rbn_area_with_no_skimmer_is_refused(tmp_path) -> None:
    # a typo in --rbn-area would leave no RBN evidence at all, every view unknown, with no warning
    import argparse
    import pytest
    z = tmp_path / "rbn.zip"
    z.write_bytes(_zip([("K1AA", 14040.0, "K1ABC", "01:00:00")]))
    log = tmp_path / "run.log"
    log.write_text("01:00:00 INFO ITILA raw 14040.0 kHz cost=0.1 snr=20.0 rep=20.0: 'CQ TEST K1ABC K1ABC'\n")
    args = argparse.Namespace(rbn=str(z), day=DAY, log=[str(log)], rbn_area="EUR")
    with pytest.raises(SystemExit, match="no skimmer of that area"):
        referee.load(args)
    args.rbn_area = "NA"
    assert referee.load(args)[0].local == {"K1AA"}
