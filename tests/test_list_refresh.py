"""The daily list refresh: MASTER.SCP, patt3ch.lst and the RBN known calls updated in a running station,
without a restart, in place, so every rule built at start sees them (cqww 2026 ran on lists 4 to 11 days old)."""

import calendar

import pytest
import time

import sparkgap


def _utc(s: str) -> float:
    return calendar.timegm(time.strptime(s, "%Y-%m-%d %H:%M"))


def test_the_refresh_is_due_once_a_day_from_0130z() -> None:
    assert sparkgap._lists_refresh_day(_utc("2026-11-27 01:29"), "2026-11-26") is None   # the archive not out yet
    assert sparkgap._lists_refresh_day(_utc("2026-11-27 01:30"), "2026-11-26") == "2026-11-27"
    assert sparkgap._lists_refresh_day(_utc("2026-11-27 23:59"), "2026-11-26") == "2026-11-27"
    assert sparkgap._lists_refresh_day(_utc("2026-11-27 05:00"), "2026-11-27") is None   # done today


def _tracker(tmp_path, calls):
    patt = tmp_path / "patt3ch.lst"
    patt.write_text("+ @#@@\n")
    return sparkgap.SpotTracker(set(calls), {"BAD1"}, patt3ch_path=str(patt)), patt


def test_new_lists_go_in_place_so_rules_built_at_start_see_them(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sparkgap, "_rbn_known", lambda config, keep=None: {"K3LR", "W1AW"})
    tracker, patt = _tracker(tmp_path, {"K3LR", "W1AW"})
    cfg = {"spot_validation_calls": "rbn"}
    listed = sparkgap._validation_list(cfg, tracker, "rbn")        # what the rule and the bin liveness hold
    valid = tracker.valid_calls
    assert listed("K3LR") and not listed("CQ80BH")
    patt.write_text("+ @#@@\n+ @@#@@\n")
    got = {"scp": ({"K3LR", "CQ80BH", "NR4M"}, {"BAD2"}, set()), "patt3ch": str(patt),
           "known": {"rbn": {"K3LR", "CQ80BH"}}}
    line = sparkgap._apply_lists(tracker, got)
    assert listed("CQ80BH") and not listed("W1AW")               # the same predicate, new calls
    assert tracker.valid_calls is valid and "NR4M" in valid and "W1AW" not in valid
    assert tracker.blacklist == {"BAD2"}
    assert "NR4M" in tracker._scp_by_len[4]
    assert len(tracker._patt3ch_by_len_active[4]) == 1 and len(tracker._patt3ch_by_len_active[5]) == 1   # reread, not added
    assert "MASTER.SCP 3 calls (+2 -1)" in line and "rbn known calls 2 (+1 -1)" in line


def test_a_failed_download_keeps_the_lists_in_use(tmp_path, monkeypatch) -> None:
    tracker, _ = _tracker(tmp_path, {"K3LR"})
    sk = sparkgap.SparkGap.__new__(sparkgap.SparkGap)
    sk.cfg, sk.tracker = {}, tracker
    sk._scp_path, sk._scp_mtime = str(tmp_path / "none.scp"), 0
    sk._lists_day, sk._lists_job, sk._lists_got = "2026-11-27", None, OSError("no route to host")
    sk._refresh_lists(_utc("2026-11-27 12:00"))
    assert tracker.valid_calls == {"K3LR"} and sk._lists_got is None and sk._lists_job is None


def test_a_changed_master_scp_file_starts_a_refresh(tmp_path, monkeypatch) -> None:
    tracker, _ = _tracker(tmp_path, {"K3LR"})
    scp = tmp_path / "master.scp"
    scp.write_text("K3LR\n")
    sk = sparkgap.SparkGap.__new__(sparkgap.SparkGap)
    sk.cfg, sk.tracker, sk._add_calls_path = {}, tracker, str(tmp_path / "add_calls.txt")
    sk._scp_path, sk._scp_mtime = str(scp), 0                      # the file is newer than what was read
    sk._lists_day, sk._lists_job, sk._lists_got = "2026-11-27", None, None
    seen = []
    monkeypatch.setattr(sparkgap, "_fetch_lists", lambda cfg, add, names: seen.append(names) or {"x": 1})
    sk._refresh_lists(_utc("2026-11-27 12:00"))                    # not the daily time: the file changed
    sk._lists_job.join(5)
    assert seen == [[]] and sk._lists_got == {"x": 1}


def test_a_missing_or_shrunken_master_scp_keeps_the_lists_in_use(tmp_path, monkeypatch) -> None:
    tracker, patt = _tracker(tmp_path, {"K3LR", "W1AW", "N4ZZ", "K1ZZ"})
    monkeypatch.setattr(sparkgap, "_master_scp", lambda cfg: str(tmp_path / "gone.scp"))
    with pytest.raises(OSError):
        sparkgap._fetch_lists({}, str(tmp_path / "add_calls.txt"), [])
    line = sparkgap._apply_lists(tracker, {"scp": ({"K3LR"}, set(), set()), "patt3ch": str(patt), "known": {}})
    assert line.startswith("Lists not refreshed") and tracker.valid_calls == {"K3LR", "W1AW", "N4ZZ", "K1ZZ"}


def test_the_decoder_prior_is_set_from_the_workers_list_without_a_download(tmp_path, monkeypatch) -> None:
    tracker, patt = _tracker(tmp_path, {"K3LR", "W1AW"})
    sk = sparkgap.SparkGap.__new__(sparkgap.SparkGap)
    sk.cfg, sk.tracker = {"itila_known_calls": "rbn", "itila_known_bonus": 3.0}, tracker
    sk._scp_path, sk._scp_mtime = str(tmp_path / "none.scp"), 0
    sk._lists_day, sk._lists_job = "2026-11-27", None
    sk._lists_got = {"scp": ({"K3LR", "W1AW"}, set(), set()), "patt3ch": str(patt), "known": {},
                     "prior": {"K3LR"}}
    monkeypatch.setattr(sparkgap, "_rbn_known", lambda *a, **k: pytest.fail("downloaded on the run loop"))
    seen = []
    monkeypatch.setattr(sparkgap, "_set_known_calls", lambda cfg, calls=None: seen.append(calls))
    sk._refresh_lists(_utc("2026-11-27 12:00"))
    assert seen == [{"K3LR"}]
