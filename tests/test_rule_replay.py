"""tools/eval/rule_replay.py: decoded text through the spot rule, spots out as SparkGap logs them."""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "eval" / "rule_replay.py"


def _run(tmp_path, lines, cfg, *extra):
    log = tmp_path / "run.log"
    log.write_text("".join(lines))
    conf = tmp_path / "cfg.json"
    conf.write_text(json.dumps(cfg))
    known = tmp_path / "known"
    known.mkdir()
    out = subprocess.run([sys.executable, str(TOOL), str(log), "--config", str(conf), "--day", "20261124",
                          "--known-dir", str(known), "--offline", *extra],
                         capture_output=True, text=True, cwd=ROOT, timeout=120)
    assert out.returncode == 0, out.stderr
    return [line for line in out.stdout.splitlines() if "SPOT:" in line]


def test_a_cq_read_in_three_windows_is_spotted_and_noise_is_not(tmp_path):
    cfg = {"callsign": "N0CALL"}
    lines = [f"12:0{i}:00 INFO ITILA raw 14025.0 kHz cost=0.40 snr=20.0: 'CQ CQ DE W1AW W1AW K'\n" for i in range(3)]
    lines.append("12:04:00 INFO ITILA raw 14031.0 kHz cost=0.40 snr=8.0: 'E T I EEE TT'\n")
    spots = _run(tmp_path, lines, cfg)
    assert spots and all("W1AW" in s for s in spots)
    assert "14025.00" in spots[0] and spots[0].startswith("12:0")


def test_offset_hours_shifts_the_spot_times(tmp_path):
    cfg = {"callsign": "N0CALL"}
    lines = [f"07:0{i}:00 INFO ITILA raw 14025.0 kHz cost=0.40: 'CQ CQ DE W1AW W1AW K'\n" for i in range(3)]
    spots = _run(tmp_path, lines, cfg, "--offset-hours", "5")
    assert spots and spots[0].startswith("12:0")


def test_ionospotter_words_keep_their_own_levels(tmp_path):
    """ionospotter_to_raw.py: a window's words carry their own levels (wdb=), as the Gated Rule's gate 7 reads them."""
    dec = tmp_path / "rec.cf32.decodes.log"
    dec.write_text("--- offline replay session ---\n"
                   "00:00:03  21065.58 30wpm  21dB |CQ |\n"
                   "00:00:04  21065.58 30wpm   4dB |K1ABC |\n"
                   "00:00:05  21065.58 30wpm  19dB |K1ABC |\n"
                   "00:00:31  21065.58 30wpm  20dB |TEST |\n")
    out = subprocess.run([sys.executable, str(ROOT / "tools" / "eval" / "ionospotter_to_raw.py"), str(dec),
                          "--start", "2026-11-28T12:00:00"], capture_output=True, text=True, cwd=ROOT, timeout=60)
    assert out.returncode == 0, out.stderr
    lines = out.stdout.splitlines()
    assert lines[0] == "12:00:30 INFO ITILA raw 21065.6 kHz cost=0.10 snr=19.0 wdb=21,4,19: 'CQ K1ABC K1ABC'"
    assert lines[1].endswith("wdb=20: 'TEST'")


def test_the_node_s_defaults_apply_a_window_over_the_timing_cost_is_dropped(tmp_path):
    lines = [f"12:0{i}:00 INFO ITILA raw 14025.0 kHz cost=150.0 snr=20.0: 'CQ CQ DE W1AW W1AW K'\n" for i in range(3)]
    (tmp_path / "on").mkdir()
    (tmp_path / "off").mkdir()
    assert not _run(tmp_path / "on", lines, {"callsign": "N0CALL"})
    assert _run(tmp_path / "off", lines, {"callsign": "N0CALL", "gate_timing_cost": False})
