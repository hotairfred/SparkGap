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
    cfg = {"callsign": "N0CALL", "spot_rule_gates": True}
    lines = [f"12:0{i}:00 INFO ITILA raw 14025.0 kHz cost=0.40 snr=20.0: 'CQ CQ DE W1AW W1AW K'\n" for i in range(3)]
    lines.append("12:04:00 INFO ITILA raw 14031.0 kHz cost=0.40 snr=8.0: 'E T I EEE TT'\n")
    spots = _run(tmp_path, lines, cfg)
    assert spots and all("W1AW" in s for s in spots)
    assert "14025.00" in spots[0] and spots[0].startswith("12:0")


def test_offset_hours_shifts_the_spot_times(tmp_path):
    cfg = {"callsign": "N0CALL", "spot_rule_gates": True}
    lines = [f"07:0{i}:00 INFO ITILA raw 14025.0 kHz cost=0.40: 'CQ CQ DE W1AW W1AW K'\n" for i in range(3)]
    spots = _run(tmp_path, lines, cfg, "--offset-hours", "5")
    assert spots and spots[0].startswith("12:0")
