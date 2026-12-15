"""spot_validation_threshold: the score a call needs, in place of the validation level's own."""
from spot_rule import VALIDATION, RepeatSpotRule


def _tier(call: str) -> int:
    del call
    return 2


def test_unset_keeps_the_level() -> None:
    assert RepeatSpotRule(_tier, validation="normal").threshold == VALIDATION["normal"]
    assert RepeatSpotRule(_tier).threshold is None


def test_set_replaces_the_level_and_needs_validation_on() -> None:
    assert RepeatSpotRule(_tier, validation="normal", validation_threshold=2.5).threshold == 2.5
    assert RepeatSpotRule(_tier, validation=None, validation_threshold=2.5).threshold is None
