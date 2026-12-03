"""CW and RTTY lines as Aggregator reads them, SNR first (cdub89/SparkGap#64)."""

import asyncio
from typing import Any

import pytest

import compute_ppm_skew
import mine_blacklist
import score_diff
import score_loop
from rbn_feeder import parse_spot, uploadable
from telnet_server import SpotTelnetServer


def _line(call: str = "N0CALL-1", suffix: str = "", **spot: Any) -> str:
    async def run() -> str:
        server = SpotTelnetServer(host="127.0.0.1", port=0, callsign=call,
                                  skimmer_suffix=suffix)
        await server.start()
        assert server._server is not None
        port = server._server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await reader.readuntil(b"callsign:\r\n")
        writer.write(b"N0TEST\r\n")
        await reader.readuntil(b"CwSkimmer >\r\n")
        for _ in range(100):
            if server.client_count:
                break
            await asyncio.sleep(0.01)
        kw: dict[str, Any] = {"freq_khz": 14_025.04, "dx_call": "K3ATO/QRP", "snr": 9, "wpm": 26,
                              "mode": "CW"}
        server.broadcast_spot(**(kw | spot))
        line = (await reader.readuntil(b"\r\n")).decode()
        writer.close()
        await server.stop()
        return line

    return asyncio.run(run())


def _read(line: str) -> tuple[float, str, list[str]]:
    """The frequency, call and comment words at the columns Aggregator reads."""
    assert line.startswith("DX de ") and len(line.rstrip()) > 70 and "dB" not in line[50:53]
    assert line[70:75].rstrip("Z").isdigit() and line[74] == "Z"
    return float(line[6:25].split()[-1]), line[26:39].strip(), line[39:70].split()


def test_a_cw_line_has_every_field_at_its_column() -> None:
    line = _line()
    assert _read(line) == (14025.04, "K3ATO/QRP", ["9", "dB", "26", "WPM", "CQ", "SG"])
    assert " CQ " in line[39:70]


def test_an_rtty_line_says_bps() -> None:
    line = _line(snr=26, wpm=45, mode="RTTY", dx_call="KA4RRU")
    assert _read(line)[2] == ["26", "dB", "45", "BPS", "CQ", "SG"]


@pytest.mark.parametrize("call", ["N0CALL-1", "VE3/SM5ABC-1", "W1A"])
@pytest.mark.parametrize("suffix", ["", "-#"])
@pytest.mark.parametrize("freq", [1_825.0, 14_025.04, 144_050.0])
def test_the_columns_hold_for_any_spotter_call(call: str, suffix: str, freq: float) -> None:
    line = _line(call, suffix, freq_khz=freq)
    assert _read(line)[0] == pytest.approx(freq, abs=0.05)
    assert parse_spot(line) is not None


@pytest.mark.parametrize("call", ["KH6/N4BBQ/QRP", "ZL7/OH2BAB/QRP", "EA8/OH2BABCD/QRP"])
def test_the_feeder_gets_a_long_call_whole(call: str) -> None:
    spot = parse_spot(_line(dx_call=call))
    assert spot is not None and uploadable(spot)
    assert (spot["call"], spot["snr"], spot["wpm"]) == (call, 9, 26)


def test_no_speed_or_snr_still_has_four_words() -> None:
    assert _read(_line(snr=0, wpm=0))[2][:4] == ["0", "dB", "0", "WPM"]


def test_a_long_comment_stays_in_its_columns() -> None:
    assert _read(_line(comment="BEACON BEACON"))[2][:4] == ["9", "dB", "26", "WPM"]


@pytest.mark.parametrize("mode", ["CW", "RTTY"])
def test_the_feeder_reads_both_layouts_the_same(mode: str) -> None:
    unit = "BPS" if mode == "RTTY" else "WPM"
    new = parse_spot(_line(mode=mode))
    old = parse_spot(f"DX de N0CALL-1:  14025.04  K3ATO/QRP    {mode:<4s}  9 dB 26 {unit}"
                     "   CQ                  SG  2255Z")
    assert new is not None and old is not None
    assert new | {"time": ""} == old | {"time": ""} and uploadable(new)


def test_a_line_not_tagged_cq_is_not_uploaded() -> None:
    assert not uploadable(parse_spot(_line(comment="DE")))
    no_cq = "DX de N0CALL-#:    14038.0  NZ4N           21 dB  27 WPM                1406Z"
    assert parse_spot(no_cq) is None


def test_an_ft8_line_keeps_the_mode_column() -> None:
    assert " FT8 " in _line(mode="FT8", comment="CQ K3ATO FN20")


def test_the_scoring_scripts_read_the_mode(tmp_path) -> None:
    tee = tmp_path / "tee.log"
    tee.write_text("22:55:00 " + _line().replace("\a\r\n", "\n")
                   + "22:55:01 " + _line(mode="RTTY", dx_call="KA4RRU").replace("\a\r\n", "\n"))
    assert score_loop.calls_in_window(str(tee), "22:00:00", "23:00:00") == {"K3ATO/QRP"}
    assert score_diff.calls_in_window(str(tee), "22:00:00", "23:00:00") == {"K3ATO/QRP"}
    assert sorted(mine_blacklist.parse_log(str(tee))[0]) == ["K3ATO/QRP"]
    assert "K3ATO/QRP" in str(dict(compute_ppm_skew.parse_log(str(tee))))
