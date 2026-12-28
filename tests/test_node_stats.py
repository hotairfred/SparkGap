"""tools/node_stats.py: a node's spots judged from an RBN archive day, the decoded text behind each, the page."""
import csv
import datetime as dt
import gzip
import io
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import node_stats  # noqa: E402

FIELDS = ["callsign", "de_pfx", "de_cont", "freq", "band", "dx", "dx_pfx", "dx_cont", "mode", "db", "date", "speed",
          "tx_mode"]


def _archive(tmp_path, rows, day="20261216"):
    buf = io.StringIO()
    w = csv.DictWriter(buf, FIELDS)
    w.writeheader()
    for sk, f, call, hhmm, mode in rows:
        w.writerow({"callsign": sk, "de_cont": "NA", "freq": f, "band": "20m" if f > 14000 else "40m", "dx": call,
                    "mode": mode, "db": "10", "date": f"2026-12-16 {hhmm}:00", "speed": "25", "tx_mode": "CW"})
    p = tmp_path / f"{day}.zip"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr(f"{day}.csv", buf.getvalue())
    return p


def test_a_day_is_judged_as_node_validation_judges_it(tmp_path):
    rows = [
        ("WF8Z-1", 14025.0, "K1ABC", "12:00", "CQ"), ("N8DXE", 14025.1, "K1ABC", "12:03", "CQ"),      # confirmed
        ("WF8Z-1", 3537.9, "W1AW", "02:49", "CQ"), ("K3LR", 3538.0, "W1AW/1", "02:50", "CQ"),        # base call
        ("WF8Z-1", 7038.0, "K4CD", "01:33", "CQ"),                                                     # bust
        ("K3LR", 7038.0, "K4ARD", "01:34", "CQ"), ("N8DXE", 7038.1, "K4ARD", "01:35", "CQ"),
        ("W3DAN", 7038.0, "K4ARD", "01:36", "CQ"),                                          # 3: Node Validation's bar
        ("WF8Z-1", 7037.0, "WA5RML", "13:14", "CQ"),                                                   # caller
        ("K3LR", 7037.0, "N4ZZ", "13:13", "CQ"), ("N8DXE", 7037.1, "N4ZZ", "13:14", "CQ"),
        ("W3DAN", 7037.0, "N4ZZ", "13:15", "CQ"),
        ("WF8Z-1", 14058.0, "WD8LQB", "01:00", "CQ"),                                                  # unique
        ("WF8Z-1", 28255.8, "WI5V/B", "16:16", "BEACON"),                                              # apart
    ]
    d = node_stats.score_day(_archive(tmp_path, rows), "WF8Z-1")
    assert (d["spots"], d["confirmed"], d["busts"], d["callers"], d["unique"], d["beacons"]) == (5, 2, 1, 1, 1, 1)
    assert [i["call"] for i in d["issues"]] == ["K4CD", "WA5RML"]
    assert "K4ARD spotted there by 3 skimmers" in d["issues"][0]["why"]
    assert d["rank"] == 1 and d["cont"] == "NA"


def _log(path, lines):
    with gzip.open(path, "wt") as f:
        f.write("".join(f"{t} INFO {dec} raw {khz} kHz cost=1.0: '{txt}'\n" for t, dec, khz, txt in lines))
    return path


def test_text_must_lead_to_the_spot_and_the_day_before_fills_the_first_minutes(tmp_path):
    # WF8Z-1 rotates its log at 00:05Z: a 00:04Z spot's text is at the end of the day before's log
    log = _log(tmp_path / "day.gz", [("00:05:02", "ITILA", "3541.2", "E E"), ("12:00:00", "ITILA", "3541.2", "T")])
    prev = _log(tmp_path / "prev.gz", [("23:59:00", "ITILA", "3541.2", "OLD"),
                                       ("00:04:03", "DCW4", "3541.2", "KC2ORM DE K2CRV")])
    item = [{"t": "00:04", "khz": 3541.2, "call": "KC2ORM"}]
    assert node_stats.attach_text(log, item) == 0 and item[0]["text"] == []
    assert node_stats.attach_text(log, item, prev) == 1
    assert item[0]["text"][0] == "00:04:03 DCW4    3541.2  KC2ORM DE K2CRV"     # then the nearest lines after it
    assert all("OLD" not in x for x in item[0]["text"])                           # nor the day before's own


def test_the_page_has_no_script_and_folds_the_text(tmp_path):
    d = node_stats.score_day(_archive(tmp_path, [("WF8Z-1", 14058.0, "WD8LQB", "01:00", "CQ")]), "WF8Z-1")
    d["day"] = "2026-12-16"
    d["unique_calls"][0]["text"] = ["01:00:01 DCW4   14058.0  CQ CQ CQ DE WD8LQB"]
    page = node_stats.render({"node": "WF8Z-1", "made": "now", "days": [d]})
    assert "<script" not in page and "<details>" in page and "WD8LQB" in page


def test_only_the_default_cache_is_pruned(tmp_path):
    today = dt.date(2026, 12, 17)
    for day in ("20261201", "20261215", "20261216"):
        (tmp_path / f"{day}.zip").write_bytes(b"x")
    (tmp_path / "keep.zip").write_bytes(b"x")
    node_stats.prune(tmp_path, 7, today)
    assert sorted(p.name for p in tmp_path.glob("*.zip")) == ["20261215.zip", "20261216.zip", "keep.zip"]


def test_grids_families_and_distance():
    a, b = node_stats.grid_latlon("EM79SM"), node_stats.grid_latlon("EM79WP")    # WF8Z, KG6NFJ: ~30 km
    assert 20 < node_stats.km(a, b) < 45
    assert node_stats.km(a, node_stats.grid_latlon("JN18")) > 6000                # Paris
    assert node_stats.grid_latlon("XX") is None
    fam = node_stats.family
    assert (fam("v.1.6.0.145"), fam("2.1"), fam("UberSDR Skimmer v2026.12.10"), fam("SparkGap 1.2"), fam("CW-Xray")) \
        == ("CW Skimmer", "CW Skimmer", "UberSDR", "SparkGap", "other")


def test_the_filters_stops_are_read_from_the_log_and_checked_against_rbn(tmp_path):
    log = tmp_path / "day.log"
    log.write_text(
        "14:19:49 INFO CHORUS held AA3DF 14010.0: itila2 alone, DeepCW read AA3DR there\n"
        "14:20:19 INFO CHORUS held AA3DF 14010.0: itila2 alone, DeepCW read AA3DR there\n"
        "16:05:00 INFO CHORUS held YU1WN 7032.0: DeepCW alone, no second voice in 900 s\n"
        "17:00:00 INFO CHORUS held K1ABC 14025.0: itila2 alone, DeepCW read K1ABD there\n"
        "17:01:42 INFO spot rule holds (itila2, last 10 min): 9 holds, g3=9; most held: W1XYZ(7:g3) K2ABC(2:g3,g4)\n")
    items = node_stats.filter_items(log)
    assert sorted((i["filter"], i["call"], i["times"]) for i in items) == [
        ("chorus: DeepCW read another call", "AA3DF", 2), ("chorus: DeepCW read another call", "K1ABC", 1),
        ("chorus: no second voice", "YU1WN", 1), ("held most (gate summary)", "K2ABC", 2),
        ("held most (gate summary)", "W1XYZ", 7)]
    rows = [("WF8Z-1", 14025.0, "K1ABC", "17:05", "CQ")]                           # spotted anyway, later
    rows += [(f"SK{i}", 14010.0, "AA3DF", "14:21", "CQ") for i in range(5)]         # heard by 5 there, missed
    rows += [("SK0", 14025.0, "K1ABC", "17:00", "CQ")]
    d = node_stats.score_day(_archive(tmp_path, rows), "WF8Z-1", checks=items)
    by = {(i["call"], i["filter"]): i for i in items}
    aa = by[("AA3DF", "chorus: DeepCW read another call")]
    assert aa["there"] == 5 and aa["day"] == 5 and not aa["spotted"]
    assert by[("K1ABC", "chorus: DeepCW read another call")]["spotted"]
    page = node_stats.render({"node": "WF8Z-1", "made": "now", "days": [dict(d, day="2026-12-16")], "filters": items})
    assert "What the filters stopped" in page and "AA3DF" in page and "<script" not in page


def test_a_waited_hold_is_checked_from_the_read_not_the_line(tmp_path):
    # "no second voice in 900 s" is logged 900 s after DeepCW's read: others spotted the call at the read
    log = tmp_path / "day.log"
    log.write_text("08:15:21 INFO CHORUS held G3PQA 3509.0: DeepCW alone, no second voice in 900 s\n")
    items = node_stats.filter_items(log)
    assert items[0]["waited"] == 900
    rows = [(f"SK{i}", 3509.0, "G3PQA", "07:59", "CQ") for i in range(4)]
    node_stats.score_day(_archive(tmp_path, rows), "WF8Z-1", checks=items)
    assert items[0]["there"] == 4


def test_chorus3_holds_are_read_with_itila3_in_the_seat(tmp_path):
    log = tmp_path / "day.log"
    log.write_text(
        "14:19:49 INFO CHORUS held F8AAN 14060.5: itila3 alone, DeepCW read F8AAR there\n"
        "14:21:00 INFO CHORUS held Q00T 14031.0: itila3 alone, DeepCW decoding there read nothing near it\n")
    assert sorted((i["filter"], i["call"]) for i in node_stats.filter_items(log)) == [
        ("chorus: DeepCW read another call", "F8AAN"), ("chorus: DeepCW read nothing near", "Q00T")]
