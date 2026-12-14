"""rtty_spot_cq_repeats and rtty_spot_owner_garble on the RTTY rule (RepeatSpotRule with lock-on). Lines from the
WAE DX RTTY recordings (2026-11-14/15), FRTTY's text."""
from spot_rule import RepeatSpotRule, _edits


def _rule(**kw) -> RepeatSpotRule:
    return RepeatSpotRule(lambda c: 2, cq_groups=True, lockon=True, window_s=30.0, cq_tail=True, **kw)


def test_two_cq_groups_in_one_read_are_two_copies_with_cq_repeats() -> None:
    text = "CQ WAE K8LF K8LF Z V S UI JH S CQ CQ WAE K8LF K8LF CQ CHZAE K8LF K8LF"
    for kw, want in (({}, []), ({"cq_repeats": True}, ["K8LF"])):
        rule = _rule(**kw)
        w = rule.window_id(35873, 0, 0.0)
        assert [c for c, f in rule.feed(w, 3587.3, text, 0.0)] == want, kw


def test_a_garbled_owner_copied_once_gives_way_with_owner_garble() -> None:
    for kw, want in (({}, []), ({"owner_garble": True}, ["IV3UWA"])):
        rule = _rule(**kw)
        spots = []
        for k, text in enumerate(("CQ WAE IV3UZE IV3UZE", "CQ WAE IV3UWA IV3UWA IV3UZE", "CQ WAE IV3UWA IV3UWA IV3UZE")):
            w = rule.window_id(141191, k, 60.0 * k)
            spots += [c for c, f in rule.feed(w, 14119.1, text, 60.0 * k)]
        assert "IV3UWA" in spots if want else "IV3UWA" not in spots, kw


def test_an_owner_copied_twice_keeps_the_frequency() -> None:
    rule = _rule(owner_garble=True)
    spots = []
    for k, text in enumerate(("CQ WAE AA7V AA7V", "CQ WAE AA7V AA7V", "CQ WAE AA7Z AA7Z AA7V", "CQ WAE AA7Z AA7Z AA7V")):
        w = rule.window_id(141011, k, 60.0 * k)
        spots += [c for c, f in rule.feed(w, 14101.1, text, 60.0 * k)]
    assert "AA7Z" not in spots


def test_edits() -> None:
    assert _edits("IV3UWA", "IV3UZE") == 2 and _edits("WS0T", "WS4T") == 1 and _edits("K1MK", "K1MK") == 0
