"""deepcw_wide_judge_rule_holds: a rule-held call needs the wide model's reading twice, once tied to CQ or TEST."""
import wide_judge


def test_tied_needs_the_keyword_within_three_words_before():
    assert wide_judge.tied("CQ TEST K4ZW K4ZW".split(), "K4ZW")
    assert wide_judge.tied("TEST X K4ZW".split(), "K4ZW")
    assert not wide_judge.tied("K4ZW 5NN TU K4ZW".split(), "K4ZW")
    assert not wide_judge.tied("CQ A B C K4ZW".split(), "K4ZW")       # four words back: not tied
