"""The Gated Rule is the only CW spot rule, with the settings WF8Z-1 and WX7V both run as
itila2's defaults (hotairfred/SparkGap#234); the repeat rule's keys are named once at start."""

import json
import logging
from pathlib import Path

import pytest

import sparkgap
from spot_rule2 import GATED_DEFAULTS, RESPOT_S, GateSpotRule, with_defaults

CQ = "CQ CQ DE K1ABC K1ABC K"


def _load(tmp_path: Path, cfg: dict[str, object], name: str = "Lake-2.local.json") -> dict:
    path = tmp_path / name
    path.write_text(json.dumps(cfg))
    return sparkgap.load_config(str(path))


def test_itila2_gets_the_gated_defaults_and_spot_memory_beside_its_config(tmp_path: Path) -> None:
    cfg = _load(tmp_path, {})
    assert {k: cfg[k] for k in GATED_DEFAULTS} == GATED_DEFAULTS
    assert cfg["spot_rule_memory"] == str(tmp_path / "Lake-2.spot_memory.json")
    station = _load(tmp_path, {}, "station.json")
    assert station["spot_rule_memory"] == str(tmp_path / "station.spot_memory.json")


@pytest.mark.parametrize("decoder", ["itila2", "deepcw", "chorus", "itila"])
def test_the_defaults_follow_the_rule_sparkgap_runs(tmp_path: Path, decoder: str) -> None:
    cfg = _load(tmp_path, {"cw_decoder": decoder})
    runs = sparkgap._spot_rule_name(cfg) == "repeat"
    assert runs == (decoder != "itila")
    assert ({k: cfg.get(k) for k in GATED_DEFAULTS} == GATED_DEFAULTS) == runs


def test_a_config_s_own_value_wins(tmp_path: Path) -> None:
    own = {"spot_validation_calls": False, "timing_cost_max": 60, "spot_rule_memory": None}
    cfg = _load(tmp_path, own)
    assert cfg["spot_validation_calls"] is False and cfg["timing_cost_max"] == 60
    assert cfg["spot_rule_memory"] is None
    assert cfg["spot_rule_beacons"] is True


@pytest.mark.parametrize("own", [{"cw_decoder": "itila"}, {"spot_rule": "off"}])
def test_a_config_without_the_gated_rule_keeps_its_old_defaults(tmp_path: Path, own: dict) -> None:
    cfg = _load(tmp_path, own)
    assert not any(k in cfg for k in GATED_DEFAULTS) and "spot_rule_memory" not in cfg
    assert with_defaults(own) == own


def test_the_web_shows_the_rule_that_runs() -> None:
    import seat
    assert seat.decoder_settings({})["spot_rule"] == "gates"
    assert seat.decoder_settings({})["call_source"] == "rbn+skcc"
    assert seat.decoder_settings({"cw_decoder": "itila"})["spot_rule"] == "off"
    assert seat.decoder_settings({"spot_rule": "off"})["call_source"] is None


def test_without_a_config_file_there_is_no_spot_memory() -> None:
    cfg = sparkgap.load_config(None)
    assert cfg["spot_validation_calls"] == "rbn+skcc" and "spot_rule_memory" not in cfg


def test_removed_keys_are_named_in_one_warning(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="sparkgap")
    sparkgap._note_retired_keys({"spot_rule_gates": True, "local_spot_rule": {},
                                 "spot_rule_cq_repeats": True, "spot_rule_bad_calls": True})
    warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warned) == 1
    assert "spot_rule_gates, local_spot_rule, spot_rule_cq_repeats" in warned[0]
    assert "spot_rule_bad_calls" not in warned[0]
    caplog.clear()
    sparkgap._note_retired_keys({"spot_rule_bad_calls": True})
    assert not caplog.records


def test_the_gated_rule_respots_in_audio_time() -> None:
    """File mode runs the tracker on the audio clock: no re-spot until RESPOT_S of audio passes."""
    tracker = sparkgap.SpotTracker(set(), set())
    tracker.__dict__["spot_rule"] = GateSpotRule(lambda c: "active")
    audio = [0.0]
    tracker.clock = lambda: audio[0]

    def window(key: int) -> list[str]:
        tracker.process_intent(sparkgap.SpotIntent(
            call="", freq_khz=14_025.0, snr_db=12.0, wpm=20, is_runner=True, window_id=key,
            bin_id=1, bin_seq=1, window_text=CQ, cost=0.2))
        return [s["call"] for s in tracker.flush_pass()]

    assert window(1) == ["K1ABC"]
    audio[0] = RESPOT_S - 60.0
    assert window(2) == []
    audio[0] = RESPOT_S + 60.0
    assert window(3) == ["K1ABC"]
