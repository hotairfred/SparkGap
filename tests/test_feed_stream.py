"""gui_feed "spots": the console follows the RBN port (default) or the local port."""
import sparkgap


def _sk(spots=None):
    cfg = {"gui_feed": {"port": 7320}}
    if spots:
        cfg["gui_feed"]["spots"] = spots
    sk = sparkgap.SparkGap.__new__(sparkgap.SparkGap)
    sk.cfg = cfg
    return sk


def test_default_follows_rbn_port() -> None:
    sk = _sk()
    assert sk._feed_takes("rbn") and sk._feed_takes("all") and not sk._feed_takes("local")


def test_local_follows_local_port() -> None:
    # the local port carries telnet_port's spots and its own FT8 lines, so the feed shows every one
    sk = _sk("local")
    assert sk._feed_takes("local") and sk._feed_takes("all") and sk._feed_takes("rbn")
