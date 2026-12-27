"""file_band_name: file mode finds a recording's band for per_band_min_snr, as live mode keys it."""

import pytest

import sparkgap


@pytest.mark.parametrize(("center_khz", "name"), [
    (7048.0, "40m"), (14050.0, "20m"), (14076.8, "20m"), (1850.0, "160m"), (28225.0, "10m-beacons"),
    (28100.0, "10m"), (5000.0, None),
])
def test_a_recording_centre_names_its_band(center_khz: float, name: str | None) -> None:
    assert sparkgap.file_band_name(center_khz) == name


def test_every_live_band_centre_names_itself() -> None:
    for band in sparkgap.BANDS:
        for rate in (48_000, 96_000, 192_000):
            assert sparkgap.file_band_name(sparkgap.band_center_hz(band, rate) / 1000) == band
