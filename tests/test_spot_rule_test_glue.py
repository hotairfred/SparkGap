"""spot_rule_test_glue (off by default): a call with TEST glued after it (K4ZWTEST: a fast runner's "K4ZW TEST" with the
word gap lost) reads as CALL TEST, so gates 5 and 7 see the keyword beside the call."""
import pytest

import spot_rule


@pytest.fixture(autouse=True)
def _glue_off():
    yield
    spot_rule.TEST_GLUE = False


def test_off_by_default_the_glued_word_stays_whole():
    assert spot_rule.tokens("TU K4ZWTEST K4ZW") == ["TU", "K4ZWTEST", "K4ZW"]


def test_on_call_test_splits():
    spot_rule.TEST_GLUE = True
    assert spot_rule.tokens("TU K4ZWTEST K4ZW") == ["TU", "K4ZW", "TEST", "K4ZW"]
    assert spot_rule.tokens("CQ DL4ZATEST") == ["CQ", "DL4ZA", "TEST"]


def test_on_only_when_a_call_is_left():
    spot_rule.TEST_GLUE = True
    assert spot_rule.tokens("TEST") == ["TEST"]            # nothing before TEST
    assert spot_rule.tokens("ABTEST") == ["ABTEST"]        # two characters: no call
    assert spot_rule.tokens("CONTEST") == ["CONTEST"]      # CON is no call
