"""Telnet spot server: stalled clients are dropped, reading clients are kept."""

import asyncio

import pytest

from rbn2_feeder import SKIM_VERSION
from telnet_server import SpotTelnetServer

SMALL_BUFFER = 10_000
MAX_SPOTS = 500_000


async def _start() -> tuple[SpotTelnetServer, int]:
    server = SpotTelnetServer(host='127.0.0.1', port=0, callsign='N0CALL')
    await server.start()
    assert server._server is not None
    port = server._server.sockets[0].getsockname()[1]
    return server, port


async def _login(port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.open_connection('127.0.0.1', port)
    await reader.readuntil(b"callsign:\r\n")
    writer.write(b"N0TEST\r\n")
    await reader.readuntil(b"CwSkimmer >\r\n")
    return reader, writer


async def _wait_for_login(server: SpotTelnetServer) -> None:
    for _ in range(100):
        if server.client_count:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("client never logged in")


def test_stalled_client_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SpotTelnetServer, 'MAX_CLIENT_BUFFER', SMALL_BUFFER)

    async def run() -> int:
        server, port = await _start()
        _, writer = await _login(port)  # logs in, then never reads again
        await _wait_for_login(server)
        sent = 0
        while server.client_count and sent < MAX_SPOTS:
            server.broadcast_spot(14_025.0, 'W1AW', snr=20, wpm=25)
            sent += 1
            if sent % 100 == 0:
                await asyncio.sleep(0)
        remaining = server.client_count
        writer.close()
        await server.stop()
        return remaining

    assert asyncio.run(run()) == 0


def test_reading_client_is_kept() -> None:
    async def run() -> tuple[int, bytes]:
        server, port = await _start()
        reader, writer = await _login(port)
        await _wait_for_login(server)
        for _ in range(50):
            server.broadcast_spot(14_025.0, 'W1AW', snr=20, wpm=25)
        line = await asyncio.wait_for(reader.readline(), timeout=2)
        remaining = server.client_count
        writer.close()
        await server.stop()
        return remaining, line

    remaining, line = asyncio.run(run())
    assert remaining == 1
    assert b"W1AW" in line


def test_broadcast_from_another_thread_while_clients_come_and_go() -> None:
    """The FT8/RTTY thread broadcasts while clients log on and off; on 10-13 a logoff during
    the FT8 burst raised 'dictionary changed size during iteration' and stopped FT8."""
    import threading
    import time
    errors: list[BaseException] = []

    async def run() -> bytes:
        server, port = await _start()
        reader, keep = await _login(port)           # this client stays and must get spots
        await _wait_for_login(server)
        stop = threading.Event()

        def ft8_thread() -> None:
            try:
                while not stop.is_set():
                    server.broadcast_spot(14_074.6, 'N5CVT', snr=14, mode='FT8', comment='CQ N5CVT EM12')
                    time.sleep(0.0002)
            except BaseException as e:           # noqa: BLE001
                errors.append(e)
        t = threading.Thread(target=ft8_thread)
        t.start()
        for _ in range(30):                         # clients logging on and off meanwhile
            _, w = await _login(port)
            await asyncio.sleep(0.005)
            w.close()
            await asyncio.sleep(0.005)
        stop.set()
        t.join()
        got = await asyncio.wait_for(reader.readuntil(b"Z\a\r\n"), 2)
        keep.close()
        await server.stop()
        return got

    got = asyncio.run(run())
    assert errors == []
    assert b'N5CVT' in got and b' FT8 ' in got


@pytest.mark.parametrize("op_name, shown", [("Name", "Name"), ("", "N0CALL-1")])
def test_the_banner_names_sparkgap_and_ends_the_line_with_the_call(op_name: str, shown: str) -> None:
    async def run() -> bytes:
        server = SpotTelnetServer(host='127.0.0.1', port=0, callsign='N0CALL-1', op_name=op_name, grid='FN31pr')
        await server.start()
        assert server._server is not None
        reader, writer = await asyncio.open_connection('127.0.0.1', server._server.sockets[0].getsockname()[1])
        banner = await reader.readuntil(b"callsign:\r\n")
        writer.close()
        await server.stop()
        return banner

    lines = asyncio.run(run()).decode().split("\r\n")
    release = SKIM_VERSION.replace(" ", "-")      # one word: 6.x reads the third word as the version
    assert release.startswith("SparkGap-") and " " not in release
    assert lines[1:3] == [f"Skimmer Server {release} is operated by {shown}, N0CALL-1", "in  (FN31pr)"]   # no QTH: two spaces, as 6.8b1 reads it
