"""tools/eval/referee.py: verdicts on small, known situations."""
import io
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "eval"))

import referee  # noqa: E402  # pyright: ignore[reportMissingImports]

DAY = "20261129"
HDR = "callsign,de_pfx,de_cont,freq,band,dx,dx_pfx,dx_cont,mode,db,date,speed,tx_mode\n"


def _zip(rows: list[tuple[str, float, str, str]]) -> bytes:
    """rows: (node, kHz, dx, HH:MM:SS)."""
    body = HDR + "".join(f"{n},X,NA,{f},20m,{dx},X,EU,CQ,20,2026-11-29 {t},30,CW\n" for n, f, dx, t in rows)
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
    k3lr = [l for l in out.splitlines() if l.startswith("K3LR")][0]
    assert k3lr.split()[1:3] == ["1", "1"]                 # one spot, one real runner spotted
