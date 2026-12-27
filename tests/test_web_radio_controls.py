"""SparkGap Web's radio controls (cdub89/SparkGap#80, #74): the CW decoder, FT8/FT4/RTTY,
Connect and Disconnect, and the UDP sender, on the stand-in seat of test_seat."""

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import seat as seat_mod
from seat import Seat, SeatError, decoder_settings, write_config
from sparkgap_server import Server
from tests.test_seat import seat, with_hpsdr, with_radio  # noqa: F401  (the fixture: a temporary root with stand-ins)

UDP_STAND_IN = """import signal, sys, time
print("12:00:00 INFO MQTT localhost:1883: skimmer/ft8/raw -> 127.0.0.1:2237", flush=True)
signal.signal(signal.SIGINT, signal.SIG_IGN)   # as the real one, started in the background
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
while True:
    time.sleep(0.1)
"""


def _cfg(s: Seat, name: str) -> dict[str, object]:
    return json.loads((s.root / "config" / f"{name}.local.json").read_text())


def _radio(s: Seat, name: str = "Dallas") -> dict[str, object]:
    return json.loads((s.root / "config" / f"{name}.radio.json").read_text())


def _server(s: Seat) -> Server:
    a = Server(s.root, {"bind": "127.0.0.1", "port": 0, "join_code": "ACDEFH"})
    a.seat = s
    return a


@pytest.fixture
def dallas(seat: Seat, monkeypatch: pytest.MonkeyPatch) -> Seat:  # noqa: F811
    """Both stand-in receivers on the Dallas radio file, and no sender run by hand."""
    with_radio(seat, monkeypatch)
    for n in ("dallas1", "dallas2"):
        write_config(seat.root / "config" / f"{n}.local.json", {"radio": "Dallas"})
    (seat.root / "code" / "wsjtx_udp.py").write_text(UDP_STAND_IN)
    monkeypatch.setattr(seat, "udp_others", list)
    monkeypatch.setattr(seat_mod, "UDP_WAIT_S", 1.0)
    return seat


def test_itila3_is_offered_only_where_its_scanner_is_built(seat: Seat) -> None:  # noqa: F811
    i = seat.instance("dallas1")
    assert seat.decoders(i) == ["itila2"]
    with pytest.raises(SeatError, match="decoder must be one of: itila2"):
        seat.change("dallas1", {"decoder": "itila3"})
    (i.code / "libitila3_scanner.so").write_bytes(b"")
    assert seat.decoders(i) == ["itila2"]  # left by another branch: this sparkgap.py has no itila3
    with open(i.code / "sparkgap.py", "a") as f:
        f.write("\n_ITILA_LIBS = {'itila3': './libitila3_scanner.so'}\n")
    assert seat.decoders(i) == ["itila2", "itila3"]
    seat.change("dallas1", {"decoder": "itila3"})
    assert _cfg(seat, "dallas1")["cw_decoder"] == "itila3"


def test_a_config_s_own_decoder_stays_offered(seat: Seat) -> None:  # noqa: F811
    write_config(seat.root / "config" / "dallas1.local.json", {"cw_decoder": "chorus"})
    assert seat.decoders(seat.instance("dallas1")) == ["itila2", "chorus"]


def test_the_digital_modes_read_as_sparkgap_reads_a_missing_key() -> None:
    shown = decoder_settings({})
    assert (shown["enable_ft8"], shown["enable_ft4"], shown["enable_rtty"]) == (True, False, True)


def test_the_digital_modes_are_written_and_checked(seat: Seat) -> None:  # noqa: F811
    seat.change("dallas1", {"enable_ft8": False, "enable_ft4": True, "enable_rtty": False})
    c = _cfg(seat, "dallas1")
    assert (c["enable_ft8"], c["enable_ft4"], c["enable_rtty"]) == (False, True, False)
    with pytest.raises(SeatError, match="enable_ft8 must be true or false"):
        seat.change("dallas1", {"enable_ft8": "on"})


def test_a_new_receiver_runs_no_mode_it_was_not_given(dallas: Seat) -> None:
    c = dallas._template()  # pyright: ignore[reportPrivateUsage]
    assert (c["enable_ft8"], c["enable_ft4"], c["enable_rtty"]) == (False, False, False)


def test_an_added_receiver_starts_from_its_radio_type_s_defaults(seat: Seat) -> None:  # noqa: F811
    flex, hpsdr = seat.default_settings(), seat.default_settings("hpsdr")
    assert flex["minute_ok"] is True and hpsdr["minute_ok"] is True  # 96 kHz Flex, 192 kHz Web-888
    for d in (flex, hpsdr):
        assert d["decoders"][0] == "itila2" and isinstance(d["ft8_ready"], bool)


def test_each_reader_of_sparkgap_py_gets_its_own_answer(
        seat: Seat, tmp_path: Path) -> None:  # noqa: F811
    """bands_in, the decoders and the FT8 path read sparkgap.py through one cache, in any order."""
    code = tmp_path / "other_code"
    code.mkdir()
    (code / "libitila3_scanner.so").write_bytes(b"")
    (code / "sparkgap.py").write_text("BANDS = dict(zip(['40m', '20m'], [1, 2]))\n"
                                      "_ITILA_LIBS = {'itila3': './libitila3_scanner.so'}\n"
                                      f"FT8_DECODER_OLD = '{tmp_path / 'old'}'\n")
    (tmp_path / "old").write_bytes(b"")
    reads = {"bands": lambda: seat_mod.bands_in(code),
             "decoders": lambda: seat_mod.decoders(code, {}),
             "ft8": lambda: seat_mod.ft8_ready(code, {})}
    want = {"bands": ["40m", "20m"], "decoders": ["itila2", "itila3"], "ft8": True}
    orders = (("ft8", "decoders", "bands"), ("bands", "decoders", "ft8"),
              ("decoders", "ft8", "bands"))
    for order in orders:
        seat_mod._CACHE.clear()  # pyright: ignore[reportPrivateUsage]
        assert {k: reads[k]() for k in order} == want


def test_ft8_is_ready_with_decode_ft8_built(seat: Seat) -> None:  # noqa: F811
    i = seat.instance("dallas1")
    built = i.code / "ft8_lib" / "decode_ft8"
    assert seat.ft8_ready(i) is False
    built.parent.mkdir()
    built.write_bytes(b"")
    assert seat.ft8_ready(i) is True


def test_ft8_is_ready_where_the_code_s_old_install_or_jt9_is(seat: Seat, tmp_path: Path) -> None:  # noqa: F811
    i = seat.instance("dallas1")
    old = tmp_path / "decode_ft8"
    with open(i.code / "sparkgap.py", "a") as f:
        f.write(f"\nFT8_DECODER_OLD = '{old}'\n")
    assert seat.ft8_ready(i) is False
    old.write_bytes(b"")
    assert seat.ft8_ready(i) is True
    jt9 = tmp_path / "jt9"
    write_config(i.config, {"ftx_decoder": "jt9", "jt9_path": str(jt9)})
    assert seat.ft8_ready(i) is False
    jt9.write_bytes(b"")
    jt9.chmod(0o755)
    assert seat.ft8_ready(i) is True


def test_disconnect_stops_the_radio_and_connect_starts_the_same_receivers(dallas: Seat) -> None:
    a = _server(dallas)
    dallas.start("dallas1")
    dallas.start("dallas2")
    assert dallas.station_pid("Dallas") is not None
    said = a._run_op("disconnect", "disconnect", {"radio": "Dallas"})  # pyright: ignore[reportPrivateUsage]
    assert "dallas1: stopped" in said and "dallas2: stopped" in said
    assert dallas.pid("dallas1") is None and dallas.pid("dallas2") is None
    assert dallas.station_pid("Dallas") is None
    assert dallas.disconnected("Dallas") == ["dallas1", "dallas2"]
    said = a._run_op("connect", "connect", {"radio": "Dallas"})  # pyright: ignore[reportPrivateUsage]
    assert dallas.pid("dallas1") and dallas.pid("dallas2") and dallas.station_pid("Dallas")
    assert dallas.disconnected("Dallas") == []


def test_connect_starts_only_what_ran_before(dallas: Seat) -> None:
    a = _server(dallas)
    dallas.start("dallas2")
    a._run_op("disconnect", "disconnect", {"radio": "Dallas"})  # pyright: ignore[reportPrivateUsage]
    a._run_op("connect", "connect", {"radio": "Dallas"})  # pyright: ignore[reportPrivateUsage]
    assert dallas.pid("dallas2") and dallas.pid("dallas1") is None


def test_a_failed_disconnect_keeps_what_it_stopped(
    dallas: Seat, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = _server(dallas)
    dallas.start("dallas1")
    dallas.start("dallas2")
    stop = dallas.stop

    def stop_fails_on_two(name: str) -> str:
        if name == "dallas2":
            raise SeatError("dallas2: did not stop")
        return stop(name)

    monkeypatch.setattr(dallas, "stop", stop_fails_on_two)
    with pytest.raises(SeatError):
        a._run_op("disconnect", "disconnect", {"radio": "Dallas"})  # pyright: ignore[reportPrivateUsage]
    assert dallas.disconnected("Dallas") == ["dallas1", "dallas2"]


def test_a_failed_connect_keeps_the_receiver_for_the_next(
    dallas: Seat, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = _server(dallas)
    dallas.start("dallas1")
    dallas.start("dallas2")
    a._run_op("disconnect", "disconnect", {"radio": "Dallas"})  # pyright: ignore[reportPrivateUsage]
    start = dallas.start

    def start_fails_on_two(name: str) -> str:
        if name == "dallas2":
            raise SeatError("dallas2: did not start")
        return start(name)

    monkeypatch.setattr(dallas, "start", start_fails_on_two)
    with pytest.raises(SeatError, match="dallas2: did not start"):
        a._run_op("connect", "connect", {"radio": "Dallas"})  # pyright: ignore[reportPrivateUsage]
    assert dallas.pid("dallas1") and dallas.disconnected("Dallas") == ["dallas2"]
    monkeypatch.setattr(dallas, "start", start)
    a._run_op("connect", "connect", {"radio": "Dallas"})  # pyright: ignore[reportPrivateUsage]
    assert dallas.pid("dallas2") and dallas.disconnected("Dallas") == []


def test_connect_and_disconnect_refuse_an_unknown_radio(dallas: Seat) -> None:
    a = _server(dallas)
    for cmd in ("connect", "disconnect"):
        with pytest.raises(SeatError, match="unknown radio"):
            a._run_op(cmd, cmd, {"radio": "../Dallas"})  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(SeatError, match="no receivers"):
        a._run_op("connect", "connect", {"radio": "Lake"})  # pyright: ignore[reportPrivateUsage]


def test_the_udp_sender_starts_with_the_node_and_stops_on_off(dallas: Seat) -> None:
    said = dallas.set_udp("Dallas", True, "127.0.0.1:2238")
    assert "udp sender running" in said and (pid := dallas.udp_pid("Dallas")) is not None
    assert b"--no-wspr" in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    assert _radio(dallas)["udp_sender"] is True and _radio(dallas)["udp_to"] == "127.0.0.1:2238"
    log = next(dallas.logs.glob("udp_Dallas_*.log"))
    assert log.exists()
    said = dallas.set_udp("Dallas", False, "127.0.0.1:2238")
    assert "udp sender stopped" in said and dallas.udp_pid("Dallas") is None
    assert _radio(dallas)["udp_sender"] is False


@pytest.mark.parametrize("to", ["2237", "host:0", "host:99999", "a b:2237", ":2237"])
def test_the_udp_sender_refuses_an_address_that_is_not_host_port(dallas: Seat, to: str) -> None:
    with pytest.raises(SeatError, match="is not host:port"):
        dallas.set_udp("Dallas", True, to)
    assert "udp_sender" not in _radio(dallas)


def test_one_udp_sender_per_machine(dallas: Seat) -> None:
    lake = {"type": "flex", "udp_sender": True}
    (dallas.root / "config" / "Lake.radio.json").write_text(json.dumps(lake))
    with pytest.raises(SeatError, match="Lake has it on"):
        dallas.set_udp("Dallas", True, "127.0.0.1:2237")


def test_a_sender_run_by_hand_is_never_doubled(
        dallas: Seat, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dallas, "udp_others", lambda: [4242])
    radio = dallas.root / "config" / "Dallas.radio.json"
    write_config(radio, {**_radio(dallas), "udp_sender": True})
    assert dallas.udp_keep() == []


def test_on_replaces_a_sender_run_by_hand(
        dallas: Seat, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "wsjtx_udp.py").write_text(UDP_STAND_IN)
    hand = subprocess.Popen([sys.executable, "wsjtx_udp.py"], cwd=tmp_path,
                            stdout=subprocess.DEVNULL)
    threading.Thread(target=hand.wait, daemon=True).start()  # reaped once it exits
    monkeypatch.setattr(dallas, "udp_others", lambda: [hand.pid] if hand.returncode is None else [])
    try:
        said = dallas.set_udp("Dallas", True, "127.0.0.1:2237")
        assert hand.wait(5) is not None and "udp sender running" in said
        assert dallas.udp_pid("Dallas") not in (None, hand.pid)
    finally:
        hand.kill()
        dallas.set_udp("Dallas", False, "127.0.0.1:2237")


def test_on_never_fights_a_sender_a_service_runs(
        dallas: Seat, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dallas, "udp_others", lambda: [4242])
    monkeypatch.setattr(seat_mod, "service_of", lambda pid: "wsjtx-udp.service")
    stopped: list[int] = []
    monkeypatch.setattr(dallas, "_signal_and_wait", lambda pid, *a: stopped.append(pid) or True)
    with pytest.raises(SeatError, match="runs as wsjtx-udp.service .*disable that service"):
        dallas.set_udp("Dallas", True, "127.0.0.1:2237")
    assert stopped == [] and dallas.udp_pid("Dallas") is None


def test_a_service_is_told_from_a_terminal_by_its_cgroup(monkeypatch: pytest.MonkeyPatch) -> None:
    cgroups = {1: "0::/system.slice/wsjtx-udp.service\n",
               2: "0::/user.slice/user-1000.slice/session-2.scope\n",
               3: "0::/user.slice/user-1000.slice/user@1000.service/app.slice/vte-spawn-1.scope\n",
               4: "0::/system.slice/sparkgap-web.service\n",
               "self": "0::/system.slice/sparkgap-web.service\n"}  # the server runs as a service
    real = Path.read_text

    def read(path: Path, *a: object, **k: object) -> str:
        n = path.parts[2] if path.parts[:2] == ("/", "proc") else ""
        key = int(n) if n.isdigit() else n
        return cgroups[key] if key in cgroups else real(path, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", read)
    got = [seat_mod.service_of(p) for p in (1, 2, 3, 4)]
    assert got == ["wsjtx-udp.service", None, None, None]  # 4 sits in the server's own unit


def test_a_sender_that_does_not_start_is_left_off(dallas: Seat) -> None:
    dead = "raise SystemExit('ValueError: bad port')\n"
    (dallas.root / "code" / "wsjtx_udp.py").write_text(dead)
    with pytest.raises(SeatError, match="did not start"):
        dallas.set_udp("Dallas", True, "127.0.0.1:2238")
    assert _radio(dallas)["udp_sender"] is False and _radio(dallas)["udp_to"] == "127.0.0.1:2238"
    assert dallas.udp_keep() == []


def test_a_sender_with_no_broker_says_what_to_install(dallas: Seat) -> None:
    """cdub89/SparkGap#96 N11: wsjtx_udp.py's MQTT connect refused, as on a clean install."""
    dead = "raise ConnectionRefusedError(111, 'Connection refused')\n"
    (dallas.root / "code" / "wsjtx_udp.py").write_text(dead)
    with pytest.raises(SeatError, match="needs mosquitto.*sudo apt install mosquitto"):
        dallas.set_udp("Dallas", True, "127.0.0.1:2238")
    assert _radio(dallas)["udp_sender"] is False


def test_a_sender_that_keeps_failing_is_tried_less_often(
        dallas: Seat, monkeypatch: pytest.MonkeyPatch) -> None:
    write_config(dallas.root / "config" / "Dallas.radio.json", {"udp_sender": True})
    now, tries = [1000.0], []

    def fails(radio: str) -> str:
        dallas._udp_tried[radio] = now[0]  # pyright: ignore[reportPrivateUsage]
        tries.append(now[0])
        raise SeatError("udp sender did not start")

    monkeypatch.setattr(seat_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(dallas, "udp_up", fails)
    for t in range(1000, 1500, 10):
        now[0] = float(t)
        dallas.udp_keep()
    assert tries == [1000.0, 1120.0, 1360.0]  # 120 s, then 240 s


def test_a_radio_renamed_or_removed_takes_its_sender_down(
        seat: Seat, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    s = with_hpsdr(seat, monkeypatch)
    (s.root / "code" / "wsjtx_udp.py").write_text(UDP_STAND_IN)
    monkeypatch.setattr(s, "udp_others", list)
    monkeypatch.setattr(seat_mod, "UDP_WAIT_S", 1.0)
    s.add("Web888-1", "20m")
    s.set_udp("Web888", True, "127.0.0.1:2237")
    s.set_disconnected("Web888", ["Web888"])
    pid = s.udp_pid("Web888")
    s.rename_radio("Web888", "Lakeside")
    assert s.udp_pid("Web888") is None and pid and not Path(f"/proc/{pid}").exists()
    assert s.disconnected("Lakeside") == ["Lakeside"] and s.disconnected("Web888") == []
    s.set_disconnected("Lakeside", [])  # connected again
    s.udp_keep()  # on: started again under its new name
    assert s.udp_pid("Lakeside") is not None
    s.remove("Lakeside-1")
    s.remove_radio("Lakeside")
    assert s.udp_pid("Lakeside") is None and s.disconnected("Lakeside") == []


def test_disconnect_stops_the_sender_and_connect_starts_it(dallas: Seat) -> None:
    a = _server(dallas)
    dallas.start("dallas1")
    dallas.set_udp("Dallas", True, "127.0.0.1:2237")
    a._run_op("disconnect", "disconnect", {"radio": "Dallas"})  # pyright: ignore[reportPrivateUsage]
    dallas._udp_tried.clear()  # pyright: ignore[reportPrivateUsage]
    assert dallas.udp_pid("Dallas") is None and dallas.udp_keep() == []
    assert _radio(dallas)["udp_sender"] is True
    said = a._run_op("connect", "connect", {"radio": "Dallas"})  # pyright: ignore[reportPrivateUsage]
    assert "udp sender running" in said and dallas.udp_pid("Dallas") is not None
    dallas.set_udp("Dallas", False, "127.0.0.1:2237")


def test_a_new_node_call_restarts_the_sender_with_it(dallas: Seat) -> None:
    dallas.set_udp("Dallas", True, "127.0.0.1:2237")
    pid = dallas.udp_pid("Dallas")
    dallas.set_node("Dallas", "N0CALL-9", "EM12ou", "Op")
    new = dallas.udp_pid("Dallas")
    assert new not in (None, pid)
    assert b"N0CALL-9" in Path(f"/proc/{new}/cmdline").read_bytes().split(b"\0")
    dallas.set_udp("Dallas", False, "127.0.0.1:2237")


def test_off_saves_the_address_it_is_given(dallas: Seat) -> None:
    dallas.set_udp("Dallas", True, "127.0.0.1:2238")
    assert "udp sender off" in dallas.set_udp("Dallas", False, "127.0.0.1:2239")
    assert dallas.udp_pid("Dallas") is None and _radio(dallas)["udp_to"] == "127.0.0.1:2239"


def test_two_radios_on_keep_one_sender(dallas: Seat) -> None:
    dallas.set_udp("Dallas", True, "127.0.0.1:2237")
    lake = dallas.root / "config" / "Lake.radio.json"  # on as well, by hand
    lake.write_text(json.dumps({**_radio(dallas), "udp_sender": True}))
    dallas._udp_tried.clear()  # pyright: ignore[reportPrivateUsage]
    assert dallas.udp_keep() == [] and dallas.udp_pid("Lake") is None
    dallas.set_udp("Dallas", False, "127.0.0.1:2237")


def test_the_server_stopping_stops_its_senders(dallas: Seat) -> None:
    dallas.set_udp("Dallas", True, "127.0.0.1:2237")
    assert dallas.udp_stop_all() == ["Dallas: udp sender stopped"]
    assert dallas.udp_pid("Dallas") is None
    assert _radio(dallas)["udp_sender"] is True  # on: the next start brings it back


def test_a_sender_that_died_is_started_again(dallas: Seat) -> None:
    dallas.set_udp("Dallas", True, "127.0.0.1:2237")
    dallas.udp_down("Dallas")
    dallas._udp_tried.clear()  # pyright: ignore[reportPrivateUsage]
    assert dallas.udp_keep() and dallas.udp_pid("Dallas") is not None
    assert dallas.udp_keep() == []  # running: left alone
    dallas.set_udp("Dallas", False, "127.0.0.1:2237")


def test_a_web888_radio_log_shows_the_utc_date_and_time(
        seat: Seat, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """Local HH:MM:SS in sparkgap.py's log: shown in UTC with the date, as the station log."""
    import time

    monkeypatch.setenv("TZ", "America/Chicago")
    time.tzset()
    try:
        s = with_hpsdr(seat, monkeypatch)
        log = s.logs / "Web888_40m+80m_20261223_055423Z.log"  # started 23:54 CST on the 22nd
        log.write_text("23:54:28 INFO Loaded libhpsdr_fast.so (C receiver)\n"
                       "23:59:59 INFO decoded CQ TEST\n"
                       "00:00:05 WARNING HPSDR packets lost: 3\n")
        last = 1_798_005_606.0  # its last write: 2026-12-23 06:00:06Z
        os.utime(log, (last, last))
        assert s.radio_log("Web888") == [
            "2026-12-23 05:54:28Z INFO Loaded libhpsdr_fast.so (C receiver)",
            "2026-12-23 06:00:05Z WARNING HPSDR packets lost: 3",
        ]
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


def test_a_station_error_with_its_utc_date_is_found(tmp_path: Path) -> None:
    """flex_station.py logs the UTC date and time: its ERROR lines still reach SparkGap Web."""
    log = tmp_path / "station_Dallas.log"
    log.write_text("2026-12-22 21:23:20Z INFO [Flex] Connecting\n"
                   "2026-12-22 21:23:24Z ERROR [Flex] Station did not start: no GUI slot\n"
                   "21:23:25 ERROR a receiver's own line, time only\n")
    assert seat_mod.errors_in(log) == [
        "2026-12-22 21:23:24Z ERROR [Flex] Station did not start: no GUI slot",
        "21:23:25 ERROR a receiver's own line, time only",
    ]


def test_ft4_alone_counts_as_ftx_on() -> None:
    assert seat_mod.ftx_on({}) and seat_mod.ftx_on({"enable_ft8": False, "enable_ft4": True})
    assert not seat_mod.ftx_on({"enable_ft8": False})


def test_ft4_alone_keeps_its_minute() -> None:
    """FT4 is decoded from FT8's minute: on by itself it needs that minute kept."""
    import sparkgap
    assert sparkgap._minute_modes({"enable_ft8": False, "enable_rtty": False, "enable_ft4": True})
    assert not sparkgap._minute_modes({"enable_ft8": False, "enable_rtty": False})


@pytest.mark.parametrize("cfg, ok", [
    ({"sdr_type": "flex", "sample_rate": 48_000}, False),
    ({"sdr_type": "flex", "sample_rate": 96_000}, True),
    ({"sdr_type": "flex", "sample_rate": 192_000}, True),
    ({"sdr_type": "hpsdr", "sample_rate": 96_000, "bands": ["40m", "80m"]}, True),  # C receiver
    ({"sdr_type": "hpsdr", "sample_rate": 96_000, "bands": ["40m"]}, True),  # Python receiver
])
def test_the_modes_show_where_the_receiver_keeps_their_minute(
        seat: Seat, cfg: dict[str, object], ok: bool) -> None:  # noqa: F811
    write_config(seat.root / "config" / "dallas1.local.json", cfg)
    assert seat.minute_ok(seat.instance("dallas1")) is ok
