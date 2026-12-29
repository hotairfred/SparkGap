"""sparkgap_server.py: the seat over a WebSocket, a copy's feed passed through, the web page."""

import asyncio
import json
import socket
import stat
import threading
import time
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import sparkgap_server
from feed_server import LOCKOUT_TRIES, OP_CLOSE, OP_TEXT, FeedServer
from process_link import PROCESS_PROTOCOL
from seat import Seat, SeatError
from sparkgap_server import PAUSE_MAX_S, SERVER_PROTOCOL, Server, bind_of, load_settings
from tests.test_feed_server import WS, wait_for
from tests.test_seat import seat, with_radio  # noqa: F401  (the fixture: a temporary root with stand-ins)

CODE = "ACDEFH"


@pytest.fixture
def server(seat: Seat) -> Iterator[Server]:  # noqa: F811
    a = Server(seat.root, {"bind": "127.0.0.1", "port": 0, "join_code": CODE})
    threading.Thread(target=lambda: _run(a), daemon=True).start()
    assert a.ready.wait(5)
    yield a


def _run(a: Server) -> None:
    import asyncio
    import contextlib

    with contextlib.suppress(RuntimeError, asyncio.CancelledError):  # a test closed it
        asyncio.run(a.serve())


def _ws(a: Server, code: str = CODE, path: str = "/server", proto: str = SERVER_PROTOCOL) -> WS:
    return WS(a.port, path=path, protocols=f"{proto}, sparkgap.code.{code}")


def _result(ws: WS, rid: int) -> dict:
    while True:
        msg = ws.json("server_result")
        if msg["id"] == rid:
            return msg


def test_a_wrong_code_is_refused(server: Server) -> None:
    ws = _ws(server, code="XXXXXX")
    op, data = ws.frame()
    assert op == OP_CLOSE and int.from_bytes(data[:2], "big") == 4401


def test_hello_then_the_seat_without_copy_codes(server: Server) -> None:
    ws = _ws(server)
    hello = ws.json("hello")
    assert hello["server"] is True and ws.headers.count(SERVER_PROTOCOL) == 1
    st = ws.json("seat")
    assert [i["name"] for i in st["instances"]] == ["dallas1", "dallas2"]
    assert all("feed_code" not in i for i in st["instances"])


def test_start_through_the_server_and_busy_while_it_runs(server: Server) -> None:
    ws = _ws(server)
    msg = {"type": "server", "id": 1, "cmd": "start", "name": "dallas1"}
    ws.send(OP_TEXT, json.dumps(msg).encode())
    ws.send(OP_TEXT, json.dumps({**msg, "id": 2}).encode())
    assert "busy" in _result(ws, 2)["error"]
    assert _result(ws, 1)["ok"] and server.seat.pid("dallas1")


def test_the_page_sees_a_start_s_steps_then_why_it_failed(
        server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    copy = server.seat.root / "code" / "sparkgap.py"
    copy.write_text("""import time
time.sleep(2.5)
print("12:00:00 INFO Database: 5 calls", flush=True)
time.sleep(2.5)
print("12:00:03 INFO Spot rule: Gated Rule", flush=True)
time.sleep(2.5)
raise RuntimeError("[Flex] DAX-IQ 1 is in use")
""")
    monkeypatch.setattr(sparkgap_server, "STATE_EVERY_S", 0.2)
    ws = _ws(server)
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": 1, "cmd": "start", "name": "dallas1"}).encode())
    seen: list[str] = []
    while not (st := ws.json("seat"))["last"]:
        seen += [x["text"] for x in st["steps"] if x["name"] == "dallas1" and x["text"] not in seen[-1:]]
    assert seen == ["starting", "getting the known call lists", "connecting to the radio"]
    assert st["steps"] == [] and st["last"]["ok"] is False
    assert st["last"]["text"].endswith("RuntimeError: [Flex] DAX-IQ 1 is in use")


def _ask(ws: WS, rid: int, cmd: str, name: str, **settings: object) -> None:
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": rid, "cmd": cmd, "name": name, "settings": settings}).encode())


def _names(server: Server) -> list[str]:
    return [i.name for i in server.seat.instances()]


def test_a_channel_in_use_is_refused_before_the_receiver_starts(
        server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    with_radio(server.seat, monkeypatch)
    monkeypatch.setattr(server.seat, "held", lambda radio, ch: "Maestro (SmartSDR-M)" if (radio, ch) == ("Dallas", 1) else None)
    ws = _ws(server)
    _ask(ws, 1, "add", "Dallas-1", band="20m")
    assert "DAX-IQ 1 is in use by Maestro (SmartSDR-M)" in _result(ws, 1)["error"]
    assert "Dallas-1" not in _names(server) and not list(server.seat.logs.glob("Dallas-1_*.log"))
    _ask(ws, 2, "add", "Dallas-2", band="20m")
    assert _result(ws, 2)["ok"] and server.seat.pid("Dallas-2")


def test_who_holds_a_channel_comes_from_the_radio_s_station(
        server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sparkgap_server, "HELD_WAIT_S", 0.3)
    assert server._channel_held("Dallas", 1) is None  # no station linked: the receiver finds out itself
    station = types.SimpleNamespace(status={"held": {"1": "Maestro (SmartSDR-M)"}})
    monkeypatch.setitem(server.procs, ("station", "Dallas"), station)
    assert server._channel_held("Dallas", 1) == "Maestro (SmartSDR-M)" and server._channel_held("Dallas", 2) is None


def test_a_new_receiver_that_does_not_start_comes_off_the_list(
        server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    with_radio(server.seat, monkeypatch)
    (server.seat.root / "code" / "sparkgap.py").write_text("raise RuntimeError('no IQ')\nBANDS = dict(zip(('40m', '20m'), (7000, 14000)))\n")
    ws = _ws(server)
    _ask(ws, 1, "add", "Dallas-1", band="20m")
    assert "no IQ" in _result(ws, 1)["error"] and "Dallas-1" not in _names(server)
    _ask(ws, 2, "start", "dallas1")  # one there already stays
    assert not _result(ws, 2)["ok"] and "dallas1" in _names(server)


def _never_live(server: Server) -> None:
    copy = server.seat.root / "code" / "sparkgap.py"
    copy.write_text(copy.read_text().replace("SparkGap LIVE:", "still connecting"))


def test_cancel_stops_a_start(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    with_radio(server.seat, monkeypatch)
    _never_live(server)
    ws = _ws(server)
    _ask(ws, 1, "cancel", "Dallas-1")
    assert "nothing to cancel" in _result(ws, 1)["error"]
    for rid, cmd, name, stays in ((2, "add", "Dallas-1", False), (4, "start", "dallas1", True)):
        _ask(ws, rid, cmd, name, **({"band": "20m"} if cmd == "add" else {}))
        wait_for(lambda n=name: server.seat.pid(n) is not None and n in server.seat.steps, 8)
        pid = server.seat.pid(name)
        _ask(ws, rid + 1, "cancel", name)
        assert _result(ws, rid + 1)["ok"]
        assert "start cancelled" in _result(ws, rid)["error"]
        assert server.seat.pid(name) is None and pid is not None and not Path(f"/proc/{pid}").exists()
        assert (name in _names(server)) is stays
    assert not server.cancels and not server.seat.steps


def test_cancel_does_not_stop_a_change_halfway(server: Server) -> None:
    server.seat.start("dallas1")
    ws = _ws(server)
    _ask(ws, 1, "set", "dallas1", itila_window_sec=30)  # its config, then a restart
    _ask(ws, 2, "cancel", "dallas1")
    assert "not stopped halfway" in _result(ws, 2)["error"]
    assert _result(ws, 1)["ok"] and server.seat.pid("dallas1")
    assert server.seat.config(server.seat.instance("dallas1"))["itila_window_sec"] == 30


def test_cancel_as_a_receiver_goes_live_still_stops_it(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    real = server.seat._wait_for

    def live_then_cancelled(*args: Any) -> bool:
        up = real(*args)
        server.seat.cancelled = lambda: True
        return up

    monkeypatch.setattr(server.seat, "_wait_for", live_then_cancelled)
    with pytest.raises(SeatError, match="start cancelled"):
        server.seat._start(server.seat.instance("dallas1"))
    assert server.seat.pid("dallas1") is None and server.seat.running_list() == []


def test_cancel_while_waiting_its_turn(server: Server) -> None:
    _never_live(server)
    ws = _ws(server)
    _ask(ws, 1, "start", "dallas1")
    _ask(ws, 2, "start", "dallas2")
    _ask(ws, 3, "cancel", "dallas2")
    assert _result(ws, 3)["ok"]
    _ask(ws, 4, "cancel", "dallas1")
    assert "start cancelled" in _result(ws, 1)["error"]
    assert "cancelled" in _result(ws, 2)["error"] and not list(server.seat.logs.glob("dallas2_*.log"))


def test_a_radio_s_receivers_are_busy_while_it_disconnects(
        server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    with_radio(server.seat, monkeypatch)
    for n in ("dallas1", "dallas2"):
        cfg = server.seat.root / "config" / f"{n}.local.json"
        cfg.write_text(json.dumps({**json.loads(cfg.read_text()), "radio": "Dallas"}))
    server.seat.start("dallas1")
    ws = _ws(server)
    off = {"type": "server", "id": 1, "cmd": "disconnect", "name": "disconnect", "settings": {"radio": "Dallas"}}
    ws.send(OP_TEXT, json.dumps(off).encode())
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": 2, "cmd": "start", "name": "dallas2"}).encode())
    assert "dallas2 is busy: disconnecting" in _result(ws, 2)["error"]
    assert _result(ws, 1)["ok"] and server.seat.pid("dallas1") is None


def test_a_setting_off_the_list_is_refused(server: Server) -> None:
    ws = _ws(server)
    msg = {
        "type": "server",
        "id": 3,
        "cmd": "set",
        "name": "dallas1",
        "settings": {"callsign": "X"},
    }
    ws.send(OP_TEXT, json.dumps(msg).encode())
    r = _result(ws, 3)
    assert not r["ok"] and "cannot be changed" in r["error"]


def test_a_copys_feed_is_passed_through_with_its_own_code(server: Server, seat: Seat) -> None:  # noqa: F811
    feed = FeedServer({"bind": "127.0.0.1", "port": 0, "join_code": "ABCDEF"}, {"bands": []})
    feed.start()
    try:
        copy = seat.root / "code" / "sparkgap.py"
        copy.write_text(copy.read_text().replace("7321", str(feed.port)))
        seat.start("dallas1")
        ws = _ws(server, path="/feed/dallas1", proto="sparkgap.v1")
        assert "101" in ws.headers.splitlines()[0]
        assert ws.json("hello")["v"] == 1 and ws.json("snapshot")
    finally:
        feed.stop()


def test_clear_in_a_browser_restarts_the_decoder_through_the_server(server: Server, seat: Seat) -> None:  # noqa: F811
    """The browser's own route: page, server, the copy's feed (cdub89/SparkGap#91 E8)."""
    feed = FeedServer({"bind": "127.0.0.1", "port": 0, "join_code": "ABCDEF"}, {"bands": []})
    restarted: list[float] = []
    feed.on_monitor, feed.on_monitor_restart = lambda khz: None, restarted.append
    feed.start()
    try:
        copy = seat.root / "code" / "sparkgap.py"
        copy.write_text(copy.read_text().replace("7321", str(feed.port)))
        seat.start("dallas1")
        ws = _ws(server, path="/feed/dallas1", proto="sparkgap.v1")
        assert ws.json("snapshot")
        ws.send(OP_TEXT, json.dumps({"type": "monitor", "khz": 7032.03, "restart": True}).encode())
        wait_for(lambda: restarted == [7032.03])
    finally:
        feed.stop()


def test_a_stopped_copy_has_no_feed(server: Server) -> None:
    ws = _ws(server, path="/feed/dallas2", proto="sparkgap.v1")
    op, data = ws.frame()
    assert op == OP_CLOSE and b"no feed running" in data


def test_sparkgap_web_is_served(server: Server) -> None:
    with socket.create_connection(("127.0.0.1", server.port), timeout=3) as s:
        s.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        time.sleep(0.2)
        head = s.recv(200)
    assert head.startswith(b"HTTP/1.1 200") and b"text/html" in head


def test_first_run_writes_an_owner_only_settings_file(tmp_path: Path) -> None:
    cfg = load_settings(tmp_path)
    path = tmp_path / "server.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and len(cfg["join_code"]) == 6
    assert cfg["port"] == sparkgap_server.DEFAULT_PORT == 7320
    assert load_settings(tmp_path) == cfg


def test_a_client_that_vanishes_is_not_an_error(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    ws = _ws(server)
    ws.json("seat")
    ws.s.close()  # no close frame: a closed tab or a dropped link
    time.sleep(0.3)
    assert not [r for r in caplog.records if r.levelname in ("ERROR", "CRITICAL")]
    assert not server.clients


def test_half_open_requests_beyond_the_cap_are_closed(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sparkgap_server, "MAX_PENDING", 2)
    idle = [socket.create_connection(("127.0.0.1", server.port)) for _ in range(2)]
    time.sleep(0.2)
    with socket.create_connection(("127.0.0.1", server.port), timeout=2) as s:
        assert s.recv(1) == b""  # closed before any request is read
    for s in idle:
        s.close()


def test_the_copy_side_is_closed_when_the_browser_leaves(server: Server) -> None:
    """A copy that never sends: the server must still let go of it once the browser has gone."""
    srv = socket.create_server(("127.0.0.1", 0))
    upstream_closed = threading.Event()

    def copy() -> None:
        conn, _ = srv.accept()
        raw = b""
        while b"\r\n\r\n" not in raw:
            raw += conn.recv(1024)
        conn.sendall(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n"
        )
        conn.settimeout(5)
        try:
            if conn.recv(1024) == b"":
                upstream_closed.set()
        except OSError:
            pass

    threading.Thread(target=copy, daemon=True).start()
    server._feed_target = lambda name: ("127.0.0.1", srv.getsockname()[1], None)  # type: ignore[method-assign]
    ws = _ws(server, path="/feed/dallas1", proto="sparkgap.v1")
    assert "101" in ws.headers.splitlines()[0]
    ws.s.close()
    assert upstream_closed.wait(3)
    srv.close()


def test_a_copy_port_search_of_the_server_is_not_a_wrong_code(server: Server) -> None:
    for _ in range(6):  # a web page searching 7320 for copies, with a copy's code
        _ws(server, code="XXXXXX", path="/feed", proto="sparkgap.v1").s.close()
    ws = _ws(server)
    assert ws.json("hello")["server"] is True  # not locked out


def test_the_server_stops_on_sigint_even_when_started_with_it_ignored(seat: Seat) -> None:  # noqa: F811
    """Started in the background over ssh, it inherits SIGINT ignored (Beelink, 2026-10-22)."""
    import os
    import signal
    import subprocess
    import sys

    (seat.root / "server.json").write_text(
        json.dumps({"bind": "127.0.0.1", "port": 0, "join_code": CODE})
    )
    p = subprocess.Popen(
        [sys.executable, "sparkgap_server.py", "--root", str(seat.root)],
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pidfile = seat.root / "logs" / "server.pid"
    for _ in range(50):
        if pidfile.exists():
            break
        time.sleep(0.1)
    time.sleep(0.5)
    os.kill(p.pid, signal.SIGINT)
    assert p.wait(timeout=5) == 0 and not pidfile.exists()


def test_the_server_log_comes_on_connect_and_line_by_line(server: Server) -> None:
    ws = _ws(server)
    first = ws.json("log")
    assert first["reset"] and any("Server on" in line["msg"] for line in first["lines"])
    ws.send(
        OP_TEXT, json.dumps({"type": "server", "id": 9, "cmd": "stop", "name": "dallas2"}).encode()
    )
    while True:
        msg = ws.json("log")
        if any("stop dallas2 by a client" in line["msg"] for line in msg["lines"]):
            break


def test_help_is_the_guide_shipped_with_the_code(server: Server) -> None:
    def get(path: str) -> bytes:
        with socket.create_connection(("127.0.0.1", server.port), timeout=3) as s:
            s.sendall(f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            data = b""
            while chunk := s.recv(65536):
                data += chunk
        return data

    assert get("/help").startswith(b"HTTP/1.1 200") and b"SparkGap Web" in get("/help")
    assert get("/help/SERVER_PROTOCOL.md").startswith(b"HTTP/1.1 200")
    assert get("/help/../sparkgap.py").startswith(b"HTTP/1.1 404")


def test_the_server_exits_on_sigterm_with_a_browser_still_connected(seat: Seat) -> None:  # noqa: F811
    """A connected browser kept the process alive after SIGTERM (Dallas, 2026-10-22)."""
    import os
    import signal
    import subprocess
    import sys

    (seat.root / "server.json").write_text(
        json.dumps({"bind": "127.0.0.1", "port": 0, "join_code": CODE})
    )
    p = subprocess.Popen(
        [sys.executable, "sparkgap_server.py", "--root", str(seat.root)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    port = 0
    assert p.stdout is not None
    for line in p.stdout:
        if "Server on" in line:
            port = int(line.split("127.0.0.1:")[1].split()[0])
            break
    ws = WS(port, path="/server", protocols=f"{SERVER_PROTOCOL}, sparkgap.code.{CODE}")
    ws.json("hello")
    os.kill(p.pid, signal.SIGTERM)
    assert p.wait(timeout=5) == 0


def _copy_on_feed(seat: Seat, answer: tuple[bool, str] | None) -> FeedServer:  # noqa: F811
    """A stand-in copy whose feed answers a live change with `answer` (None: never answers)."""
    feed = FeedServer({"bind": "127.0.0.1", "port": 0, "join_code": "ABCDEF"}, {"bands": []})
    if answer is not None:
        feed.on_control = lambda change, reply: reply(*answer)
    feed.start()
    copy = seat.root / "code" / "sparkgap.py"
    copy.write_text(copy.read_text().replace("7321", str(feed.port)))
    return feed


def _set_band(server: Server, band: str) -> dict:
    ws = _ws(server)
    ws.json("hello")
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": 1, "cmd": "set", "name": "dallas2",
                                 "settings": {"band": band}}).encode())
    return _result(ws, 1)


def test_a_band_change_moves_a_running_copy_in_place(server: Server, seat: Seat) -> None:  # noqa: F811
    feed = _copy_on_feed(seat, (True, "retuned to 20m"))
    try:
        seat.start("dallas2")
        pid = seat.pid("dallas2")
        r = _set_band(server, "20m")
        assert r["ok"] and r["message"] == "dallas2: retuned to 20m"
        assert seat.pid("dallas2") == pid and seat.band(seat.instance("dallas2")) == "20m"
    finally:
        feed.stop()


def test_a_copy_that_cannot_change_band_live_is_restarted_on_it(server: Server, seat: Seat) -> None:  # noqa: F811
    feed = _copy_on_feed(seat, (False, "not supported while recording"))
    try:
        seat.start("dallas2")
        pid = seat.pid("dallas2")
        r = _set_band(server, "20m")
        assert r["ok"] and "live" in r["message"] and seat.pid("dallas2") not in (None, pid)
        assert seat.band(seat.instance("dallas2")) == "20m"
    finally:
        feed.stop()


def test_a_recovering_copy_is_neither_moved_nor_restarted(server: Server, seat: Seat) -> None:  # noqa: F811
    feed = _copy_on_feed(seat, (False, "recovering from a radio outage: try again once it is back"))
    try:
        seat.start("dallas2")
        pid = seat.pid("dallas2")
        r = _set_band(server, "20m")
        assert not r["ok"] and "recovering" in r["error"] and "nothing changed" in r["error"]
        assert seat.pid("dallas2") == pid and seat.band(seat.instance("dallas2")) == "40m"
    finally:
        feed.stop()


def test_a_browsers_feed_is_opened_view_only() -> None:
    req = sparkgap_server.feed_request
    assert req("127.0.0.1", 7321, "ABCDEF", view=True).startswith(b"GET /feed?view ")
    assert req("127.0.0.1", 7321, "ABCDEF").startswith(b"GET /feed ")
    assert req("127.0.0.1", 7321, "ABCDEF", view=True, browser="100.1.2.3").startswith(
        b"GET /feed?view&for=100.1.2.3 "
    )
    assert req("127.0.0.1", 7321, "ABCDEF", browser="100.1.2.3").startswith(b"GET /feed ")


def test_feed_control_without_a_feed_is_no_answer() -> None:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    assert sparkgap_server.feed_control("127.0.0.1", port, None, {"band": "20m"}, wait_s=1) is None


def test_shutdown_drops_a_browser_that_stopped_reading(server: Server) -> None:
    """A half-closed browser with 63 KB queued kept the old server alive (Beelink, 2026-10-22)."""
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.connect(("127.0.0.1", server.port))
    s.sendall(b"GET /server HTTP/1.1\r\n")  # unfinished, then never reads
    t = time.monotonic()
    while not server.conns:
        assert time.monotonic() - t < 3
        time.sleep(0.01)
    w = next(iter(server.conns))
    assert server.listener is not None
    loop = server.listener.get_loop()
    loop.call_soon_threadsafe(w.write, b"x" * 8 * 2**20)
    time.sleep(0.3)
    assert w.transport.get_write_buffer_size() > 0  # stuck: the browser takes nothing
    loop.call_soon_threadsafe(server.close_connections)
    t = time.monotonic()
    while w.get_extra_info("socket").fileno() != -1:
        assert time.monotonic() - t < 2, "connection still open"
        time.sleep(0.01)
    s.close()


def test_the_server_exits_on_sigterm_while_a_start_is_under_way(seat: Seat) -> None:  # noqa: F811
    """A start waits up to 45 s for its copy to go live; SIGTERM must not wait (2026-10-22)."""
    import os
    import signal
    import subprocess
    import sys

    copy = seat.root / "code" / "sparkgap.py"
    copy.write_text(copy.read_text().replace("SparkGap LIVE:", "still connecting"))
    (seat.root / "server.json").write_text(
        json.dumps({"bind": "127.0.0.1", "port": 0, "join_code": CODE})
    )
    p = subprocess.Popen(
        [sys.executable, "sparkgap_server.py", "--root", str(seat.root)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    port = 0
    assert p.stdout is not None
    for line in p.stdout:
        if "Server on" in line:
            port = int(line.split("127.0.0.1:")[1].split()[0])
            break
    ws = WS(port, path="/server", protocols=f"{SERVER_PROTOCOL}, sparkgap.code.{CODE}")
    ws.json("hello")
    start = {"type": "server", "id": 1, "cmd": "start", "name": "dallas1"}
    ws.send(OP_TEXT, json.dumps(start).encode())
    time.sleep(1)
    t = time.monotonic()
    os.kill(p.pid, signal.SIGTERM)
    assert p.wait(timeout=10) == 0 and time.monotonic() - t < 5


def test_a_feed_bound_off_this_machine_is_not_passed_through(server: Server, seat: Seat) -> None:  # noqa: F811
    """The proxy would send the copy's join code over the network (audit 2026-10-22)."""
    from seat import write_config

    write_config(seat.root / "config" / "dallas1.local.json",
                 {"gui_feed": {"bind": "192.0.2.5", "port": "auto", "join_code": "ABCDEF"}})
    seat.start("dallas1")
    assert server._feed_target("dallas1") is None  # pyright: ignore[reportPrivateUsage]


def test_a_network_bind_also_serves_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    own = sparkgap_server.own_addresses
    assert own("127.0.0.1") == own("localhost") == own("0.0.0.0") == own("::") == []

    def resolve(host: str, *_: object) -> list[tuple]:
        assert host == "rednuc"
        addrs = ("127.0.1.1", "127.0.0.1", "100.64.0.1")
        return [(socket.AF_INET, 0, 0, "", (a, 0)) for a in addrs]

    monkeypatch.setattr(sparkgap_server.socket, "getaddrinfo", resolve)
    assert own("100.64.0.1", "rednuc") == ["127.0.0.1", "127.0.1.1"]


def test_an_unknown_own_name_still_serves_localhost(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_: object) -> list[tuple]:
        raise socket.gaierror("no name")

    monkeypatch.setattr(sparkgap_server.socket, "getaddrinfo", fail)
    assert sparkgap_server.own_addresses("192.168.0.10", "nowhere") == ["127.0.0.1"]


def test_discover_takes_an_address_and_refuses_anything_else(
        seat: Seat, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    asked: list[tuple[str | None, str | None]] = []
    monkeypatch.setattr(seat, "discover",
                        lambda seconds=0, address=None, kind=None, name=None: asked.append((address, kind)) or "ok")
    a = Server(seat.root, {"bind": "127.0.0.1", "port": 0, "join_code": CODE})
    a.seat = seat
    assert a._run_op("discover", "discover", {"address": "192.0.2.101"}) == "ok"
    assert a._run_op("discover", "discover", {}) == "ok"
    assert a._run_op("discover", "discover", {"address": "192.0.2.120", "type": "hpsdr"}) == "ok"
    with pytest.raises(ValueError):
        a._run_op("discover", "discover", {"address": "192.0.2.101; reboot"})
    assert asked == [("192.0.2.101", None), (None, None), ("192.0.2.120", "hpsdr")]


def test_node_writes_what_sparkgap_sh_setup_writes(seat: Seat, tmp_path: Path) -> None:  # noqa: F811
    """The web's setup and sparkgap.sh setup: the same answers, the same radio file."""
    import json as j

    from tools import setup_node
    cfg = seat.root / "config"
    (cfg / "Lake.radio.json").write_text(j.dumps({"nickname": "Lake", "model": "FLEX-6600"}))
    a = Server(seat.root, {"bind": "127.0.0.1", "port": 0, "join_code": CODE})
    a.seat = seat
    answers_web = {"radio": "Lake", "callsign": "n0call-2", "grid": "em12ub", "op_name": "Op"}
    out = a._run_op("node", "node", answers_web)
    assert "Lake.radio.json: N0CALL-2 EM12ub Op" in out
    by_web = j.loads((cfg / "Lake.radio.json").read_text())
    (cfg / "Lake.radio.json").write_text(j.dumps({"nickname": "Lake", "model": "FLEX-6600"}))
    answers = iter(["n0call-2", "em12ub", "Op", "y"])
    setup_node.setup(seat.root, "Lake", lambda _p: next(answers))
    assert j.loads((cfg / "Lake.radio.json").read_text()) == by_web
    with pytest.raises(ValueError, match="a callsign"):
        a._run_op("node", "node", {**answers_web, "callsign": "bad call"})


@pytest.mark.parametrize("by, want", [
    ("SparkGap Web", "SparkGap Web (192.0.2.7)"), ("sparkgap.sh", "sparkgap.sh (192.0.2.7)"),
    (None, "a client (192.0.2.7)"), ("<b>x</b>\nfake line", "bxbfake line (192.0.2.7)"),
])
def test_the_log_names_who_asked(by: object, want: str) -> None:
    assert sparkgap_server.requester(by, "192.0.2.7") == want


def test_a_request_in_words() -> None:
    assert sparkgap_server.what_asked("stop", "Dallas-2", {}) == "stop Dallas-2"
    assert sparkgap_server.what_asked("set", "Dallas-2", {"rf_gain": 0}) == "set Dallas-2 rf_gain 0"
    assert sparkgap_server.what_asked("discover", "discover", {}) == "discover"


def test_a_refused_request_is_logged(server: Server) -> None:
    """The web's footer shows the server log, so a refusal must reach it."""
    ws = _ws(server)
    ws.json("log")
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": 3, "cmd": "explode", "name": "dallas2",
                                 "by": "SparkGap Web"}).encode())
    while True:
        msg = ws.json("log")
        if any("explode dallas2 refused: unknown command" in line["msg"] for line in msg["lines"]):
            break


def test_add_then_remove_through_the_server(server: Server, seat: Seat, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    with_radio(seat, monkeypatch)
    ws = _ws(server)
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": 7, "cmd": "add", "name": "Dallas-1",
                                 "settings": {"band": "40m"}}).encode())
    r = _result(ws, 7)
    assert r["ok"] and r["message"].startswith("Dallas-1: added on DAX-IQ 1, 40m"), r
    assert seat.pid("Dallas-1")
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": 8, "cmd": "remove", "name": "Dallas-1"}).encode())
    r = _result(ws, 8)
    assert r["ok"] and "removed" in r["message"], r
    assert not seat.pid("Dallas-1") and all(i.name != "Dallas-1" for i in seat.instances())


def test_add_writes_its_settings_and_a_refused_one_adds_nothing(
    server: Server, seat: Seat, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    with_radio(seat, monkeypatch)
    ws = _ws(server)
    msg = {"type": "server", "id": 9, "cmd": "add", "name": "Dallas-2",
           "settings": {"band": "20m", "validation": "off", "afc": True}}
    ws.send(OP_TEXT, json.dumps(msg).encode())
    assert _result(ws, 9)["ok"]
    cfg = json.loads((seat.root / "config" / "Dallas-2.local.json").read_text())
    assert cfg["spot_validation"] == "off" and cfg["itila2_afc"] is True
    msg = {"type": "server", "id": 10, "cmd": "add", "name": "Dallas-1",
           "settings": {"band": "40m", "validation": "loose"}}
    ws.send(OP_TEXT, json.dumps(msg).encode())
    r = _result(ws, 10)
    assert not r["ok"] and "validation must be" in r["error"]
    assert all(i.name != "Dallas-1" for i in seat.instances()) and not seat.pid("Dallas-1")


def test_an_hpsdr_receiver_is_added_to_its_radio_s_process_and_a_radio_renamed(
    server: Server, seat: Seat, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    from tests.test_seat import with_hpsdr

    with_hpsdr(seat, monkeypatch)
    ws = _ws(server)
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": 11, "cmd": "add", "name": "Web888-1",
                                 "settings": {"band": "20m", "validation": "off"}}).encode())
    r = _result(ws, 11)
    assert r["ok"] and "Web888: live" in r["message"]
    assert json.loads((seat.root / "config" / "Web888.local.json").read_text())["spot_validation"] == "off"
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": 12, "cmd": "rename", "name": "rename",
                                 "settings": {"radio": "Web888", "name": "Pitaya"}}).encode())
    r = _result(ws, 12)
    assert not r["ok"] and "stop Web888 first" in r["error"]
    pitaya = {"type": "hpsdr", "address": "192.0.2.121", "receivers": 8, "callsign": "N0CALL-7", "grid": "EM12ub"}
    (seat.root / "config" / "Pitaya.radio.json").write_text(json.dumps(pitaya))
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": 13, "cmd": "add", "name": "Pitaya-1",
                                 "settings": {"band": "40m", "validation": "loose"}}).encode())
    r = _result(ws, 13)
    assert not r["ok"] and "validation must be" in r["error"]
    assert all(i.name != "Pitaya" for i in seat.instances())  # its process went with the refused add
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": 16, "cmd": "stop", "name": "Web888-1"}).encode())
    assert _result(ws, 16)["ok"] and not seat.pid("Web888")  # a receiver's name stops its radio's process
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": 14, "cmd": "remove", "name": "Web888-1"}).encode())
    r = _result(ws, 14)  # its last receiver: the feeder and process stop, then it is removed
    assert r["ok"] and "Web888's last receiver" in r["message"]
    assert all(i.name != "Web888" for i in seat.instances()) and not seat.pid("Web888")
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": 15, "cmd": "remove_radio", "name": "remove_radio",
                                 "settings": {"radio": "Web888"}}).encode())
    assert _result(ws, 15)["ok"] and not (seat.root / "config" / "Web888.radio.json").exists()


def test_a_station_and_its_warnings_reach_the_server(server: Server) -> None:
    # Dallas 11-05: the station's health carries type flex-station, which hid every status message,
    # and its warnings showed only in the receiver's problems, never in the server log
    import logging

    from process_link import ProcessLink

    ws = _ws(server)
    ws.json("log")
    link = ProcessLink("station", "Lake", port=server.port).start()
    try:
        assert link.connected.wait(5)
        link.status(type="flex-station", state="reconnecting")
        logging.getLogger("sparkgap.flex").warning("[Flex] Radio 192.0.2.1 unreachable for 3 s")
        want = {"Server: radio Lake reconnecting", "Station Lake: [Flex] Radio 192.0.2.1 unreachable for 3 s"}
        seen: set[str] = set()
        while not want <= seen:
            seen |= {line["msg"] for line in ws.json("log")["lines"]}
        assert server.procs[("station", "Lake")].status["state"] == "reconnecting"
    finally:
        link.close()


@pytest.mark.parametrize("cmd, settings, want", [
    ("node", {"callsign": "WX7V-5"}, "saving the node"), ("stop", {}, "stopping"), ("start", {}, "starting"),
    ("set", {"band": "20m"}, "changing band"), ("set", {"rbn_upload": "dry"}, "changing its rbn feeder"),
    ("set", {"record": True}, "restarting"), ("discover", {}, "discovering"),
])
def test_a_request_shows_its_own_word_while_it_runs(cmd: str, settings: dict, want: str) -> None:
    assert sparkgap_server.busy_word(cmd, settings) == want


def test_radiolog_reads_a_radio_named_as_radio_files_allow(server: Server, seat: Seat) -> None:  # noqa: F811
    (seat.root / "config" / "6400.lake.radio.json").write_text(json.dumps({"type": "flex"}))
    (seat.logs / "station_6400.lake_20261114_120000Z.log").write_text("12:00:00 INFO [Flex] >>> C1|info\n")
    ws = _ws(server)
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": 7, "cmd": "radiolog", "name": "radiolog",
                                 "settings": {"radio": "6400.lake"}}).encode())
    assert _result(ws, 7)["lines"] == ["12:00:00 INFO [Flex] >>> C1|info"]
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": 8, "cmd": "radiolog", "name": "radiolog",
                                 "settings": {"radio": "../x"}}).encode())
    assert not _result(ws, 8)["ok"]


def test_downloads_takes_check_or_refresh_only(server: Server, seat: Seat) -> None:  # noqa: F811
    ws = _ws(server)
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": 21, "cmd": "downloads", "name": "downloads",
                                 "settings": {"action": "check"}}).encode())
    r = _result(ws, 21)
    assert r["ok"] and r["message"] == "Downloads: none to check"
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": 22, "cmd": "downloads", "name": "downloads",
                                 "settings": {"action": "delete"}}).encode())
    r = _result(ws, 22)
    assert not r["ok"] and "check or refresh" in r["error"]


def test_pause_reaches_every_receiver_and_one_linked_later(server: Server, seat: Seat) -> None:  # noqa: F811
    from process_link import ProcessLink

    asked: list[tuple[str, object]] = []

    def on_command(name: str):
        def take(cmd: str, args: dict) -> tuple[bool, str]:
            asked.append((name, args.get("on")))
            return True, "ok"
        return take

    def wait_for(count: int) -> None:
        end = time.monotonic() + 5
        while len(asked) < count and time.monotonic() < end:
            time.sleep(0.05)

    def pause(rid: int, on: object) -> dict:
        ws.send(OP_TEXT, json.dumps({"type": "server", "id": rid, "cmd": "pause", "name": "pause",
                                     "settings": {"on": on}}).encode())
        return _result(ws, rid)

    ws = _ws(server)
    assert not pause(1, "yes")["ok"]  # before the links: their log forward would echo the warning back
    first = ProcessLink("skimmer", "dallas1", on_command("dallas1"), port=server.port).start()
    later = ProcessLink("skimmer", "dallas2", on_command("dallas2"), port=server.port)
    again = ProcessLink("skimmer", "dallas3", on_command("dallas3"), port=server.port)
    try:
        wait_for(1)
        assert asked == [("dallas1", False)]  # linked while playing: told so
        assert pause(2, True)["ok"] and server.paused_at is not None
        later.start()
        wait_for(3)
        assert sorted(asked[1:3]) == [("dallas1", True), ("dallas2", True)]
        assert ws.json("seat")["paused"] is True
        assert pause(3, False)["ok"] and server.paused_at is None
        wait_for(5)
        assert sorted(asked[3:5]) == [("dallas1", False), ("dallas2", False)]
        again.start()  # a copy that missed the Play while unlinked is told on its link
        wait_for(6)
        assert asked[5:] == [("dallas3", False)]
    finally:
        first.close()
        later.close()
        again.close()


def test_a_pause_left_on_plays_again(server: Server) -> None:
    from process_link import ProcessLink

    asked: list[object] = []
    link = ProcessLink("skimmer", "dallas1", lambda cmd, args: (asked.append(args.get("on")), (True, "ok"))[1],
                       port=server.port).start()
    ws = _ws(server)
    try:
        ws.send(OP_TEXT, json.dumps({"type": "server", "id": 1, "cmd": "pause", "name": "pause",
                                     "settings": {"on": True}}).encode())
        assert _result(ws, 1)["ok"]
        server.paused_at = time.monotonic() - PAUSE_MAX_S - 1  # as if pressed 15 min ago
        end = time.monotonic() + 10
        while asked[-1:] != [False] and time.monotonic() < end:
            time.sleep(0.05)
        assert asked[-1:] == [False] and server.paused_at is None
        assert any(ws.json("seat")["paused"] is False for _ in range(5))  # an update sent before the Play may be queued
    finally:
        link.close()


def test_details_come_back_to_who_asked_and_go_to_logs(server: Server, seat: Seat) -> None:  # noqa: F811
    """cdub89/SparkGap#73: the report is sent to the requester and written as logs/diagnostics_<UTC>.txt."""
    ws = _ws(server)
    ws.json("hello")
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": 7, "cmd": "details"}).encode())
    r = _result(ws, 7)
    assert r["ok"] and r["message"].startswith("SparkGap diagnostics, ")
    assert "━━ Machine ━━" in r["message"] and "dallas1" in r["message"] and "ABCDEF" not in r["message"]
    files = list(seat.logs.glob("diagnostics_*.txt"))
    assert len(files) == 1 and files[0].read_text() == r["message"]


def test_a_second_details_request_waits_its_turn(server: Server) -> None:  # noqa: F811
    """Codex on #73: one report at a time; a request while one is gathered is told so."""
    server.details_busy = True
    ws = _ws(server)
    ws.json("hello")
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": 8, "cmd": "details"}).encode())
    r = _result(ws, 8)
    assert not r["ok"] and "being gathered" in r["error"]


# ---- Network access (cdub89/SparkGap#96 N1) ----


@pytest.mark.parametrize("env, bind", [
    ({}, "0.0.0.0"),  # over ssh, a service, a Pi without a screen
    ({"DISPLAY": "localhost:10.0"}, "0.0.0.0"),  # ssh -X: the screen is another machine's
    ({"DISPLAY": ":0"}, "127.0.0.1"),
    ({"WAYLAND_DISPLAY": "wayland-0"}, "127.0.0.1"),
])
def test_unset_network_access_follows_how_the_server_was_started(env: dict[str, str], bind: str) -> None:
    assert bind_of({}, env) == bind
    for saved in ("127.0.0.1", "0.0.0.0", "192.0.2.5"):  # a set value always wins
        assert bind_of({"bind": saved}, env) == saved


def test_a_first_run_leaves_network_access_unset(tmp_path: Path) -> None:
    assert "bind" not in load_settings(tmp_path)


def _settings(root: Path, **more: object) -> Path:
    path = root / "server.json"
    path.write_text(json.dumps({"port": 0, "join_code": CODE, **more}))
    path.chmod(0o600)
    return path


def _network(ws: WS, rid: int, on: object) -> dict:
    ws.send(OP_TEXT, json.dumps({"type": "server", "id": rid, "cmd": "network", "settings": {"on": on}}).encode())
    return _result(ws, rid)


async def _call(f: Callable[[], None]) -> None:
    f()


def _answers(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


def test_network_access_applies_at_once_and_is_kept(
        server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    """On and off without a restart. 127.0.0.2 stands in for a network address: 0.0.0.0 serves it, 127.0.0.1 not."""
    path = _settings(server.seat.root, tls_cert=None)
    ws, port = _ws(server), server.port
    assert ws.json("seat")["web"] == {"network": False, "urls": [f"http://127.0.0.1:{port}/"]}
    assert not _answers("127.0.0.2", port)
    for rid, (on, bind) in enumerate([(True, "0.0.0.0"), (False, "127.0.0.1")], 1):
        assert _network(ws, rid, on)["ok"]  # the asking connection, on loopback, stays through both
        assert server.bind == bind and server.port == port and _answers("127.0.0.2", port) is on
        assert json.loads(path.read_text()) == {"port": 0, "join_code": CODE, "tls_cert": None, "bind": bind}
        assert stat.S_IMODE(path.stat().st_mode) == 0o600  # it has the join code
    assert not _network(ws, 9, "yes")["ok"]


def test_network_access_off_closes_what_came_from_the_network(
        server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(server.seat.root)
    local = _ws(server)
    assert _network(local, 1, True)["ok"]
    monkeypatch.setattr(sparkgap_server, "is_loopback", lambda host: host == "127.0.0.1")
    monkeypatch.setattr(sparkgap_server, "NETWORK_DROP_S", 0.2)
    with socket.create_connection(("127.0.0.2", server.port), timeout=5) as far:
        far.settimeout(5)
        wait_for(lambda: len(server.conns) == 2)
        assert _network(local, 2, False)["ok"]
        with pytest.raises(ConnectionResetError):  # aborted
            if not far.recv(1):
                raise ConnectionResetError
    late = types.SimpleNamespace(get_extra_info=lambda _: ("127.0.0.2", 1))
    assert server._barred(late)  # accepted before, its TLS handshake done after: refused as it comes in
    monkeypatch.setattr(server, "_barred", lambda _w: True)
    asyncio.run_coroutine_threadsafe(_call(server._close_network), server.loop).result(5)
    assert local.json("network_off")["url"] == f"http://127.0.0.1:{server.port}/"  # told why, then closed
    late_on = _network(local, 3, True)  # still open, until NETWORK_DROP_S: no command taken
    assert late_on["error"] == "network access is off" and server.bind == "127.0.0.1"


def test_network_access_that_cannot_be_kept_is_undone(
        server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    def full(*_: object) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(sparkgap_server, "save_bind", full)
    ws = _ws(server)
    assert "No space left" in _network(ws, 1, True)["error"]
    assert server.bind == "127.0.0.1" and _answers("127.0.0.1", server.port) and not _answers("127.0.0.2", server.port)


def test_network_access_that_cannot_listen_keeps_what_it_had(server: Server) -> None:
    _settings(server.seat.root)
    server.network_bind = "192.0.2.5"  # not an address of this machine
    ws = _ws(server)
    assert not _network(ws, 1, True)["ok"]
    assert json.loads((server.seat.root / "server.json").read_text())["bind"] == "127.0.0.1"
    assert server.bind == "127.0.0.1" and _answers("127.0.0.1", server.port)


def test_network_access_on_again_is_the_address_it_had(seat: Seat) -> None:  # noqa: F811
    assert Server(seat.root, {"bind": "192.0.2.5", "join_code": CODE}).network_bind == "192.0.2.5"
    assert Server(seat.root, {"bind": "127.0.0.1", "join_code": CODE}).network_bind == "0.0.0.0"


def test_the_page_s_addresses(seat: Seat, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(sparkgap_server, "network_addresses", lambda: ["192.0.2.5", "100.64.0.1"])
    a = Server(seat.root, {"bind": "0.0.0.0", "port": 7320, "join_code": CODE})
    assert a.web_urls() == ["http://192.0.2.5:7320/", "http://100.64.0.1:7320/"]


def test_a_web_page_on_this_machine_is_not_a_process(server: Server) -> None:
    ask = (f"GET /process HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
           f"Sec-WebSocket-Key: eA==\r\nSec-WebSocket-Protocol: {PROCESS_PROTOCOL}\r\n")
    for origin, status in (("Origin: http://example.com\r\n", b"403"), ("", b"101")):
        with socket.create_connection(("127.0.0.1", server.port), timeout=5) as s:
            s.sendall(f"{ask}{origin}\r\n".encode())
            assert s.recv(200).split()[1] == status


def test_the_address_for_sparkgap_sh_follows_the_network(
        seat: Seat, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    a = Server(seat.root, {"bind": "0.0.0.0", "port": 7320, "join_code": CODE})
    note = seat.root / "logs" / "server.web"
    note.parent.mkdir(exist_ok=True)
    for found, url in (([], socket.gethostname()), (["192.0.2.5"], "192.0.2.5")):  # started before its network
        monkeypatch.setattr(sparkgap_server, "network_addresses", lambda found=found: found)
        a._note_web()
        assert note.read_text() == f"http://{url}:7320/\n"


def test_asking_without_a_code_is_not_a_wrong_try(server: Server) -> None:
    """The page asks its own server with no code before its join code dialog (cdub89/SparkGap#96 N7)."""
    for _ in range(LOCKOUT_TRIES + 1):
        op, data = _ws(server, code="").frame()
        assert op == OP_CLOSE and int.from_bytes(data[:2], "big") == 4401
    assert _ws(server).json("hello")["server"] is True
