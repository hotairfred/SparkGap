"""The C receiver's result ring drops decodes when full: each new loss is logged with its band (cdub89/SparkGap#91 B4)."""
import logging

import sparkgap


class _Lib:
    def __init__(self, counts):
        self.counts = counts

    def hpsdr_result_drops(self, h, rx):
        return self.counts.get(rx, 0)


def test_new_result_ring_drops_are_logged_with_their_band(caplog) -> None:
    lib = _Lib({0: 0, 1: 0})
    names = {0: "40m", 1: "20m"}
    with caplog.at_level(logging.WARNING, logger=sparkgap.log.name):
        seen = sparkgap._log_result_drops(lib, None, 2, names, {})
        assert not [r for r in caplog.records if "Result ring full" in r.getMessage()]
        lib.counts[1] = 7
        seen = sparkgap._log_result_drops(lib, None, 2, names, seen)
        lib.counts[1] = 9
        seen = sparkgap._log_result_drops(lib, None, 2, names, seen)
    msgs = [r.getMessage() for r in caplog.records if "Result ring full" in r.getMessage()]
    assert msgs == ["Result ring full: 7 decodes of 20m dropped since the last health check (7 since start)",
                    "Result ring full: 2 decodes of 20m dropped since the last health check (9 since start)"]
    assert seen == {0: 0, 1: 9}


def test_an_older_library_without_the_count_logs_nothing(caplog) -> None:
    with caplog.at_level(logging.WARNING, logger=sparkgap.log.name):
        assert sparkgap._log_result_drops(object(), None, 2, {}, {"x": 1}) == {"x": 1}
    assert not caplog.records


def test_the_c_receiver_exports_the_count() -> None:
    import ctypes
    import os
    lib = ctypes.CDLL(os.path.join(os.path.dirname(sparkgap.__file__), "libhpsdr_fast.so"))
    assert hasattr(lib, "hpsdr_result_drops")
