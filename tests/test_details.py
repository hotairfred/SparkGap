"""details.py: the setup and health report for a support request (cdub89/SparkGap#73)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import details

NOW = 1_800_000_000.0
SNAP: dict[str, Any] = {
    "instances": [
        {
            "name": "WebRX",
            "state": "running",
            "radio": "WebRX",
            "band": "30m+40m",
            "build": "abc1234",
            "telnet_port": 7330,
            "started": NOW - 3720,
            "cpu": 120,
            "rss_mb": 1514,
            "spots": 44,
            "errors": 0,
            "warnings": 1,
            "reconnects": 0,
            "log": "WebRX_20270115_080000Z.log",
            "feed_code": "ABCDEF",
            "settings": {
                "band": "30m+40m",
                "decoder": "itila2",
                "spot_rule": "gates",
                "rule_files": {
                    "spot_rule_bad_calls": "/home/op/sparkgap/config/BadCalls.txt"
                },
                "bands_known": ["30m", "40m"],
                "rbn_upload": "aggregator-cq-only-off",
            },
            "receivers": [
                {"band": "30m", "centre_khz": 10138.4, "rx": 0, "bins": 20},
                {"band": "40m", "centre_khz": 7038.4, "rx": 1, "bins": 120},
            ],
            "receiver_list": [
                {
                    "name": "WebRX-1",
                    "receiver": 1,
                    "band": "30m",
                    "centre_khz": 10138.4,
                },
                {"name": "WebRX-2", "receiver": 2, "band": "40m", "centre_khz": 7038.4},
            ],
            "last_error": None,
        }
    ],
    "radios": [
        {
            "name": "WebRX",
            "type": "hpsdr",
            "model": "Web-888",
            "address": "192.0.2.120",
            "callsign": "N0CALL",
            "grid": "EM12ub",
            "op_name": "Op Name",
            "rbn_upload": "aggregator-cq-only-off",
            "feeder": None,
        }
    ],
    "radio_files": [{"name": "WebRX", "firmware": 73, "rbn_mode": "aggregator"}],
    "downloads": [
        {
            "name": "librbn2_auth.so",
            "records": None,
            "what": "rbn2auth/1.2",
            "downloaded": NOW - 86_400,
            "path": "/home/op/sparkgap/librbn2_auth.so",
            "error": None,
        }
    ],
}
CONFIGS: dict[str, dict[str, Any]] = {
    "WebRX": {
        "sample_rate": 96_000,
        "enable_ft8": True,
        "enable_rtty": False,
        "ft8_decoder": "/home/op/decode_ft8",
    }
}
MACHINE = details.Machine(
    model="Raspberry Pi 4 Model B Rev 1.5",
    os="Debian GNU/Linux 13 (trixie)",
    arch="aarch64",
    cpus=4,
    memory_mb=3795,
    available_mb=1707,
    python="3.13.5",
    load="2.31 2.11 1.83",
    ntp=True,
    libs_native=["libitila2.so"],
    libs_portable=["librtty.so"],
    server_build="abc1234",
    decode_ft8=True,
    mqtt=True,
    wsjtx_udp=True,
)


def test_the_report_is_status_with_options_then_what_status_lacks() -> None:
    """Chris on #73: status as sparkgap.sh shows it, each process's options after its receivers,
    then the machine, code, ports, FT8 path."""
    text = details.report(SNAP, CONFIGS, MACHINE, now=NOW)
    lines = text.splitlines()
    assert lines[0] == "SparkGap diagnostics, 2027-01-15 08:00:00Z"
    assert lines[2].startswith("━━ Radio: Running WebRX ━━  Web-888")
    table_end = max(n for n, x in enumerate(lines) if x.lstrip().startswith("WebRX-"))
    assert lines[table_end + 1] == "   options  decoder itila2, spot_rule gates"
    for line in (
        "━━ Downloads ━━",
        "━━ Machine ━━",
        "━━ Code ━━",
        "━━ Ports ━━",
        "━━ FT8 path ━━",
        "   clock    NTP synchronised",
        "   server   abc1234",
        "   WebRX    telnet 7330, feed off",
        "   udp      wsjtx_udp.py running",
        "   WebRX    FT8 on, FT4 off, RTTY off",
    ):
        assert line in lines, line


def test_nothing_private_goes_in_the_report() -> None:
    """The join code, the operator's name and file paths stay out, so a report can be posted."""
    text = details.report(SNAP, CONFIGS, MACHINE, now=NOW)
    assert "ABCDEF" not in text and "Op Name" not in text and "/home/" not in text


def test_colour_for_a_terminal_plain_otherwise() -> None:
    assert "\033[" not in details.report(SNAP, CONFIGS, MACHINE, now=NOW)
    assert "\033[1m━━ Machine ━━" in details.report(
        SNAP, CONFIGS, MACHINE, now=NOW, color=True
    )


def test_the_last_warnings_and_errors_come_from_the_server_and_each_receiver(
    tmp_path: Path,
) -> None:
    (tmp_path / "server_20270115_070000Z.log").write_text(
        "08:00:01 INFO ok\n08:00:02 WARNING Server: refused /home/op/x.txt\n"
    )
    (tmp_path / "WebRX_20270115_080000Z.log").write_text("08:00:03 ERROR radio gone\n")
    text = details.report(SNAP, CONFIGS, MACHINE, tmp_path, now=NOW)
    tail = text.split("━━ Last 20 warnings and errors ━━\n")[1].splitlines()
    assert tail == [
        "   server: 08:00:02 WARNING Server: refused x.txt",
        "   WebRX: 08:00:03 ERROR radio gone",
    ]


def test_native_and_portable_libraries_by_their_content(tmp_path: Path) -> None:
    """A library rebuilt here differs from its committed blob, whatever assume-unchanged says."""

    def git(*a: str) -> None:
        subprocess.run(
            ["git", "-C", str(tmp_path), *a], check=True, capture_output=True
        )

    git("init", "-q")
    (tmp_path / "liba.so").write_bytes(b"portable a")
    (tmp_path / "libb.so").write_bytes(b"portable b")
    git("add", "liba.so", "libb.so")
    git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "-qm",
        "libs",
    )
    (tmp_path / "libb.so").write_bytes(b"native b")
    git("update-index", "--assume-unchanged", "libb.so")
    assert details.libraries(tmp_path) == (["libb.so"], ["liba.so"])


def test_the_report_is_written_as_a_dated_file(tmp_path: Path) -> None:
    path = details.write("report\n", tmp_path / "logs", now=NOW)
    assert (
        path.name == "diagnostics_20270115_080000Z.txt"
        and path.read_text() == "report\n"
    )


def test_a_report_never_writes_over_an_earlier_one(tmp_path: Path) -> None:
    first = details.write("one\n", tmp_path, now=NOW)
    second = details.write("two\n", tmp_path, now=NOW)
    assert (first.name, second.name) == (
        "diagnostics_20270115_080000Z.txt",
        "diagnostics_20270115_080000Z_2.txt",
    )
    assert first.read_text() == "one\n" and second.read_text() == "two\n"


def test_a_build_unlike_the_server_s_is_flagged() -> None:
    snap = {**SNAP, "instances": [{**SNAP["instances"][0], "build": "def5678"}]}
    text = details.report(snap, CONFIGS, MACHINE, now=NOW)
    assert "   WebRX    def5678 (differs from the server)" in text.splitlines()


def test_ring_drops_come_from_the_log_s_last_health_line(tmp_path: Path) -> None:
    log = tmp_path / "WebRX.log"
    log.write_text(
        "08:00:00 INFO Health: ring_drops=0/100 samples (0.0000%) bins=5\n"
        "08:00:30 INFO Health: ring_drops=3/277576416 samples (0.0000%) bins=9\n"
    )
    assert details.ring_drops(log) == "3 of 277576416 samples"
    assert details.ring_drops(tmp_path / "missing.log") == ""
    snap = {**SNAP, "instances": [{**SNAP["instances"][0], "log": "WebRX.log"}]}
    text = details.report(snap, CONFIGS, MACHINE, tmp_path, now=NOW)
    assert "   WebRX    3 of 277576416 samples" in text.splitlines()


def test_paths_and_url_logins_never_reach_the_report(tmp_path: Path) -> None:
    """Codex on #73: log lines and download errors carry what they found; the report shortens paths
    to their file name and drops URL logins, and leaves frequencies, ratios and times alone."""
    (tmp_path / "WebRX_20270115_080000Z.log").write_text(
        "08:00:03 ERROR cannot open /home/op/sparkgap/x.wav\n"
    )
    snap = {
        **SNAP,
        "downloads": [
            {
                **SNAP["downloads"][0],
                "error": "URLError: https://u:pw@example.org/f.zip",
            }
        ],
    }
    text = details.report(snap, CONFIGS, MACHINE, tmp_path, now=NOW)
    assert "cannot open x.wav" in text and "https://example.org/f.zip" in text
    assert "/home/" not in text and "pw@" not in text
    assert (
        details.scrub("7038.4 kHz, 1/2, 12:00:00, 30m+40m")
        == "7038.4 kHz, 1/2, 12:00:00, 30m+40m"
    )


def test_a_repeated_warning_is_one_line_with_its_count(tmp_path: Path) -> None:
    """Chris on #73: repeats folded, so 20 lines cover more ground."""
    (tmp_path / "server_20270115_070000Z.log").write_text(
        "".join(f"08:0{n}:00 WARNING Server: 0.0.0.0 has no TLS\n" for n in range(3))
        + "08:05:00 WARNING Server: radio gone\n"
    )
    assert details.warnings(tmp_path, []) == [
        "server: 08:02:00 WARNING Server: 0.0.0.0 has no TLS (x3)",
        "server: 08:05:00 WARNING Server: radio gone",
    ]


def test_only_a_log_line_s_own_level_counts(tmp_path: Path) -> None:
    """Chris on #73: a report logged before, and decoded text that says ERROR, are not warnings;
    a second report never lists the first one's lines."""
    first = details.report(SNAP, CONFIGS, MACHINE, now=NOW)
    (tmp_path / "server_20270115_070000Z.log").write_text(
        "08:00:02 WARNING Server: 0.0.0.0 is not loopback and has no TLS\n"
        f"08:00:03 INFO Server: diagnostics by sparkgap.sh:\n{first}"
        "   server: 08:00:02 WARNING Server: 0.0.0.0 is not loopback and has no TLS\n"
    )
    (tmp_path / "WebRX_20270115_080000Z.log").write_text(
        "08:00:04 INFO ITILA raw 14019.0 kHz cost=0.05: 'BAUDOT HAS AN ERROR BIT'\n"
    )
    assert details.warnings(tmp_path, ["WebRX"]) == [
        "server: 08:00:02 WARNING Server: 0.0.0.0 is not loopback and has no TLS"
    ]
