"""itila2_bin_liveness_chorus: a CQ and its call cut apart by a window edge, read over two windows, keep the bin."""
import sparkgap


def test_a_cq_cut_by_the_window_edge_counts_over_two_windows(monkeypatch):
    monkeypatch.setattr(sparkgap, '_liveness_runner_signs', False)
    monkeypatch.setattr(sparkgap, '_liveness_listed', None)
    known = {"K2MJP"}
    assert not sparkgap._copies_known_runner("SKCC CQ CQ DE", known)          # one window: no call
    assert not sparkgap._copies_known_runner("K2MJP K2MJP K", known)          # the next: no CQ
    assert sparkgap._copies_known_runner("SKCC CQ CQ DE K2MJP K2MJP K", known)  # the two together
