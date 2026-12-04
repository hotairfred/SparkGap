"""SparkGap's details: one report of a machine's setup and health for a support request
(cdub89/SparkGap#73). The server builds it from the snapshot SparkGap Web gets, sends it to whoever
asked (SparkGap Web's Details button, `sparkgap.sh status --details`), and writes it to the server
log and to logs/diagnostics_<UTC time>.txt.

Left out so a report can be posted in public: the join code, MQTT credentials, the auth library's
contents, the operator's name and file paths.
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import socket
import subprocess
import time
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

FT8_DECODER_OLD = Path(
    "/home/sparkgap/decode_ft8"
)  # sparkgap.py's last fallback for decode_ft8
MQTT_WAIT_S = 1.0
GIT_WAIT_S = 5.0
LOG_TAIL_BYTES = 262_144  # enough of a log for its last Health line
HEALTH_RE = re.compile(r"ring_drops=(\d+)/(\d+)")
# a log line's own time and level, as the logs write them
LEVEL_RE = re.compile(r"^(\d\d:\d\d:\d\d) ((?:WARNING|ERROR|CRITICAL) .*)$")
WARNINGS_SHOWN = 20
SETTINGS_LEFT_OUT = (
    "rule_files",
    "bands_known",
)  # paths, and the list every receiver has
# whatever else a report carries as found (error lines, settings, download errors): an absolute path
# goes as its file name, a URL's user and password go (Codex on #73)
PATH_RE = re.compile(r"(?<![\w.:/])/(?:[^\s/'\":,;()\[\]]+/)+([^\s/'\":,;()\[\]]*)")
URL_LOGIN_RE = re.compile(r"(\w+://)[^\s/@]+@")


def scrub(text: str) -> str:
    """text with absolute paths shortened to their file name and URL logins removed."""
    return URL_LOGIN_RE.sub(r"\1", PATH_RE.sub(lambda m: m.group(1) or "...", text))


@dataclass
class Machine:
    """What the report says about the machine itself; gathered by machine(), given in tests."""

    model: str = ""
    os: str = ""
    arch: str = ""
    cpus: int | None = None
    memory_mb: int | None = None
    available_mb: int | None = None
    python: str = ""
    load: str = ""
    ntp: bool | None = None
    libs_native: list[str] = field(default_factory=list)
    libs_portable: list[str] = field(default_factory=list)
    server_build: str | None = None
    decode_ft8: bool = False
    jt9: bool = False
    mqtt: bool = False
    wsjtx_udp: bool = False
    uptime_s: float | None = None
    web_port: int | None = None
    web_bind: str = ""


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def _model() -> str:
    for p in (
        Path("/proc/device-tree/model"),
        Path("/sys/devices/virtual/dmi/id/product_name"),
    ):
        if text := _read(p).replace("\x00", "").strip():
            return text
    return ""


def _os_name() -> str:
    m = re.search(
        r'^PRETTY_NAME="?([^"\n]*)"?', _read(Path("/etc/os-release")), re.MULTILINE
    )
    return m.group(1) if m else platform.platform()


def _meminfo() -> tuple[int | None, int | None]:
    kb = dict(
        re.findall(r"^(\w+):\s+(\d+) kB", _read(Path("/proc/meminfo")), re.MULTILINE)
    )

    def mb(k: str) -> int | None:
        return int(kb[k]) // 1024 if k in kb else None

    return mb("MemTotal"), mb("MemAvailable")


def _git(code: Path, *args: str) -> str:
    try:
        r = subprocess.run(
            ["git", "-C", str(code), *args],
            capture_output=True,
            text=True,
            timeout=GIT_WAIT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


def libraries(code: Path) -> tuple[list[str], list[str]]:
    """The tracked native libraries built here (native) and those as committed (portable):
    each file's content against its committed blob, which assume-unchanged does not hide."""
    tree = {
        line.split("\t")[1]: line.split()[2]
        for line in _git(code, "ls-tree", "HEAD").splitlines()
        if line.endswith(".so")
    }
    names = sorted(n for n in tree if (code / n).is_file())
    if not names:
        return [], []
    blobs = _git(code, "hash-object", *names).split()
    if len(blobs) != len(names):
        return [], []
    native = [n for n, b in zip(names, blobs, strict=True) if b != tree[n]]
    return native, [n for n in names if n not in native]


def _uptime_s() -> float | None:
    try:
        return float(_read(Path("/proc/uptime")).split()[0])
    except (IndexError, ValueError):
        return None


def _mqtt_up(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=MQTT_WAIT_S):
            return True
    except OSError:
        return False


def _running(script: str) -> bool:
    """Whether a process on this machine runs script (wsjtx_udp.py), from /proc."""
    for p in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            if script in p.read_bytes().decode(errors="replace"):
                return True
        except OSError:
            continue
    return False


def machine(
    code: Path,
    configs: Iterable[dict[str, Any]],
    build: str | None,
    web_port: int | None = None,
    web_bind: str = "",
) -> Machine:
    """This machine, as the report gives it."""
    from feed_server import clock_synced

    total, available = _meminfo()
    native, portable = libraries(code)
    cfgs = list(configs)
    decoders = [Path(str(c["ft8_decoder"])) for c in cfgs if c.get("ft8_decoder")]
    decoders += [code / "ft8_lib" / "decode_ft8", FT8_DECODER_OLD]
    jt9 = [str(c["jt9_path"]) for c in cfgs if c.get("jt9_path")] + ["jt9"]
    return Machine(
        model=_model(),
        os=_os_name(),
        arch=platform.machine(),
        cpus=os.cpu_count(),
        memory_mb=total,
        available_mb=available,
        python=platform.python_version(),
        load=" ".join(_read(Path("/proc/loadavg")).split()[:3]),
        ntp=clock_synced(),
        libs_native=native,
        libs_portable=portable,
        server_build=build,
        decode_ft8=any(d.is_file() for d in decoders),
        jt9=any(shutil.which(j) for j in jt9),
        mqtt=_mqtt_up(
            os.environ.get("MQTT_HOST", "localhost"),
            int(os.environ.get("MQTT_PORT", "1883")),
        ),
        wsjtx_udp=_running("wsjtx_udp.py"),
        uptime_s=_uptime_s(),
        web_port=web_port,
        web_bind=web_bind,
    )


def ring_drops(log: Path) -> str:
    """The last Health line's ring drops of a receiver's log, "0 of 277576416 samples", or ""."""
    try:
        with open(log, "rb") as f:
            f.seek(max(0, log.stat().st_size - LOG_TAIL_BYTES))
            tail = f.read().decode(errors="replace")
    except OSError:
        return ""
    found = HEALTH_RE.findall(tail)
    return f"{found[-1][0]} of {found[-1][1]} samples" if found else ""


def _on(v: Any) -> str:
    return "on" if v else "off"


def _utc(t: Any) -> str:
    if not isinstance(t, (int, float)) or not t:
        return "never"
    return time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(t))


def _span(seconds: float) -> str:
    s = int(seconds)
    return (
        f"{s // 86_400}d {s % 86_400 // 3600}h"
        if s >= 86_400
        else f"{s // 3600}h {s % 3600 // 60}m"
    )


def warnings(
    logs: Path, names: Iterable[str], count: int = WARNINGS_SHOWN
) -> list[str]:
    """The newest WARNING and ERROR lines of the server's log and each receiver's, by time of
    day; a message repeated (the same source and text, any time) is one line at its latest
    time, "(x14)"."""
    files = sorted(logs.glob("server_*.log"))[-1:]
    for n in names:
        files += sorted(logs.glob(f"{n}_*.log"))[-1:]
    found: list[tuple[str, str, str]] = []  # (time of day, source, the line after its time)
    for f in files:
        try:
            with open(f, "rb") as fh:
                fh.seek(max(0, f.stat().st_size - LOG_TAIL_BYTES))
                tail = fh.read().decode(errors="replace").splitlines()
        except OSError:
            continue
        source = f.name.split("_")[0]
        # a log line's own level: never decoded text that says ERROR, nor a report logged before
        found += [(m[1], source, m[2]) for line in tail if (m := LEVEL_RE.match(line))]
    latest: dict[tuple[str, str], str] = {}
    times: Counter[tuple[str, str]] = Counter()
    for t, source, text in sorted(found):
        latest[(source, text)] = t
        times[(source, text)] += 1
    folded = sorted(
        (
            t,
            f"{source}: {t} {text}"
            + (f" (x{times[(source, text)]})" if times[(source, text)] > 1 else ""),
        )
        for (source, text), t in latest.items()
    )
    return [line for _, line in folded[-count:]]


def report(
    snap: dict[str, Any],
    configs: dict[str, dict[str, Any]],
    m: Machine,
    logs: Path | None = None,
    now: float | None = None,
    color: bool = False,
) -> str:
    """The report: `sparkgap.sh status` with each process's decoder options, then what status
    does not show. snap: the server's snapshot (join codes already out); configs: each
    instance's config by name; logs: the logs folder, for ring drops and the last warnings
    and errors."""
    from sparkgap_ctl import LABEL_W, Paint, render

    paint = Paint(color)
    now = time.time() if now is None else now
    anon = {
        "utc": now,
        **snap,
        "radios": [
            {k: v for k, v in r.items() if k != "op_name"}
            for r in snap.get("radios") or []
        ],
        "radio_files": [
            {k: v for k, v in r.items() if k != "op_name"}
            for r in snap.get("radio_files") or []
        ],
    }
    out = [
        paint(f"SparkGap diagnostics, {_utc(now)}", "1"),
        "",
        *render(anon, color=color, options=True),
    ]

    def bar(title: str) -> None:
        out.extend(["", paint(f"━━ {title} ━━", "1")])

    def row(name: str, text: str) -> None:
        out.append("   " + paint(name, "34") + " " * (LABEL_W - len(name) + 1) + text)

    insts = snap.get("instances") or []
    bar("Machine")
    row(
        "machine",
        ", ".join(
            x for x in (m.model, m.os, m.arch, f"{m.cpus} CPUs" if m.cpus else "") if x
        ),
    )
    if m.memory_mb and m.available_mb is not None:
        row(
            "memory",
            f"{m.memory_mb / 1024:.1f} GB, {m.available_mb / 1024:.1f} GB available",
        )
    row("python", m.python)
    row("up", (_span(m.uptime_s) if m.uptime_s else "?") + f", load {m.load or '?'}")
    row(
        "clock",
        {True: "NTP synchronised", False: "not NTP synchronised", None: "sync unknown"}[
            m.ntp
        ],
    )
    row(
        "libs",
        f"{len(m.libs_native)} built here, {len(m.libs_portable)} as committed"
        + (f": built here {', '.join(m.libs_native)}" if m.libs_native else ""),
    )
    bar("Code")
    row("server", m.server_build or "?")
    for i in insts:
        b = i.get("build")
        row(
            i["name"],
            f"{b or '?'}"
            + ("" if b == m.server_build else " (differs from the server)"),
        )
    bar("Ports")
    if m.web_port:
        others = (
            "other computers may connect"
            if m.web_bind not in ("127.0.0.1", "::1", "localhost")
            else "this machine only"
        )
        row("web", f"{m.web_port} on {m.web_bind}, {others}")
    for i in insts:
        row(
            i["name"],
            f"telnet {i.get('telnet_port')}, feed {i.get('feed_port') or 'off'}",
        )
    row("mqtt", "broker reachable" if m.mqtt else "broker not reachable")
    bar("FT8 path")
    row(
        "decoder",
        f"decode_ft8 {'found' if m.decode_ft8 else 'missing'}, "
        f"jt9 {'found' if m.jt9 else 'not installed'}",
    )
    row("udp", f"wsjtx_udp.py {'running' if m.wsjtx_udp else 'not running'}")
    for i in insts:
        cfg = configs.get(i["name"], {})
        row(
            i["name"],
            f"FT8 {_on(cfg.get('enable_ft8', True))}, FT4 {_on(cfg.get('enable_ft4', False))}, "
            f"RTTY {_on(cfg.get('enable_rtty', True))}",
        )
    if logs is not None:
        drops = [
            (i["name"], d)
            for i in insts
            if i.get("log") and (d := ring_drops(logs / i["log"]))
        ]
        if drops:
            bar("Ring drops")
            for name, d in drops:
                row(name, d)
        last = warnings(logs, [i["name"] for i in insts])
        bar(f"Last {WARNINGS_SHOWN} warnings and errors")
        out.extend(f"   {line}" for line in last) if last else row("none", "")
    return scrub("\n".join(out) + "\n")


def write(text: str, logs: Path, now: float | None = None) -> Path:
    """The report as logs/diagnostics_<UTC time>.txt, never over an earlier one (_2, _3, ...)."""
    now = time.time() if now is None else now
    stem = f"diagnostics_{time.strftime('%Y%m%d_%H%M%SZ', time.gmtime(now))}"
    logs.mkdir(parents=True, exist_ok=True)
    for n in range(1, 100):
        path = logs / (f"{stem}.txt" if n == 1 else f"{stem}_{n}.txt")
        try:
            with open(path, "x") as f:  # x: a name already there is never written over
                f.write(text)
            return path
        except FileExistsError:
            continue
    raise OSError(f"no free name for {stem} in {logs.name}")
