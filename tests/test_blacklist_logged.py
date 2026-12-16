"""The blacklist file: shipped empty (blacklist.txt), and a call it lists is dropped with a log line, never silently."""
import logging
from pathlib import Path

import sparkgap

HERE = Path(__file__).resolve().parent.parent


def test_the_shipped_blacklist_lists_no_call():
    calls = [l.strip() for l in (HERE / "blacklist.txt").read_text().splitlines() if l.strip() and not l.startswith("#")]
    assert calls == []


def test_a_listed_call_is_dropped_with_a_log_line(caplog):
    t = sparkgap.SpotTracker(set(), {"M6T"})
    with caplog.at_level(logging.INFO, logger="sparkgap"):
        assert t._blacklisted("M6T", 14014.1)
        assert not t._blacklisted("K1ABC", 14025.0)
    assert any("BLACKLIST M6T 14014.1" in r.getMessage() for r in caplog.records)
