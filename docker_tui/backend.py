"""Minimal Docker Engine API client using only the standard library.

Talks HTTP over the Unix socket (or plain tcp://) named by DOCKER_HOST,
defaulting to /var/run/docker.sock. All calls are blocking; the UI runs
them from background threads.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import socket
import struct
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator

DEFAULT_HOST = "unix:///var/run/docker.sock"
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\x1b[@-Z\\-_]")


class DockerError(Exception):
    pass


# --------------------------------------------------------------------------
# transport
# --------------------------------------------------------------------------
class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float | None) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def _connection(timeout: float | None) -> http.client.HTTPConnection:
    host = os.environ.get("DOCKER_HOST") or DEFAULT_HOST
    if host.startswith("unix://"):
        return _UnixHTTPConnection(host[len("unix://"):], timeout)
    if host.startswith("tcp://"):
        u = urllib.parse.urlparse(host)
        return http.client.HTTPConnection(u.hostname or "localhost", u.port or 2375, timeout=timeout)
    raise DockerError(f"unsupported DOCKER_HOST: {host}")


def _url(path: str, params: dict[str, Any] | None) -> str:
    if not params:
        return path
    clean = {}
    for k, v in params.items():
        if v is None:
            continue
        if isinstance(v, bool):
            v = int(v)
        elif isinstance(v, dict):
            v = json.dumps(v)
        clean[k] = v
    return f"{path}?{urllib.parse.urlencode(clean)}"


def _error_text(status: int, reason: str, body: bytes) -> str:
    try:
        return json.loads(body).get("message") or f"{status} {reason}"
    except (ValueError, AttributeError):
        return body.decode("utf-8", "replace").strip() or f"{status} {reason}"


def request(method: str, path: str, params: dict[str, Any] | None = None, timeout: float = 15) -> Any:
    conn = _connection(timeout)
    try:
        conn.request(method, _url(path, params), headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        body = resp.read()
    except OSError as exc:
        raise DockerError(str(exc)) from exc
    finally:
        conn.close()
    if resp.status >= 400:
        raise DockerError(_error_text(resp.status, resp.reason, body))
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return body.decode("utf-8", "replace")


# --------------------------------------------------------------------------
# formatting helpers
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Row:
    key: str
    cells: tuple[str, ...]
    search: str  # lowercase text used for filtering


def _row(key: str, cells: tuple[str, ...]) -> Row:
    return Row(key, cells, " ".join(cells).lower())


def human_size(n: float | int | None) -> str:
    if n is None or n < 0:
        return "-"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000:
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1000
    return f"{n:.1f}PB"


def human_age(ts: int | float | str | None) -> str:
    if ts in (None, "", 0):
        return "-"
    if isinstance(ts, str):
        if ts.startswith("0001-01-01"):  # Go zero time: "never"
            return "-"
        # Docker uses nanoseconds; Python wants at most microseconds
        s = re.sub(r"\.(\d{1,6})\d*", r".\1", ts.replace("Z", "+00:00"))
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return ts
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    secs = int((datetime.now(timezone.utc) - dt).total_seconds())
    for size, unit in ((31536000, "y"), (2592000, "mo"), (86400, "d"), (3600, "h"), (60, "m")):
        if secs >= size:
            return f"{secs // size}{unit} ago"
    return f"{max(secs, 0)}s ago"


def _ports(ports: list[dict[str, Any]] | None) -> str:
    out: list[str] = []
    for p in ports or []:
        priv = f"{p.get('PrivatePort')}/{p.get('Type', 'tcp')}"
        if p.get("PublicPort"):
            ip = p.get("IP", "")
            ip = "" if ip in ("::", "0.0.0.0") else ip
            entry = f"{ip + ':' if ip else ''}{p['PublicPort']}->{priv}"
        else:
            entry = priv
        if entry not in out:
            out.append(entry)
    return ", ".join(out)


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------
def version() -> str:
    v = request("GET", "/version", timeout=5)
    return f"{(v.get('Platform') or {}).get('Name') or 'Docker'} {v.get('Version', '?')}"


def containers(show_all: bool = True) -> list[Row]:
    rows = []
    for c in request("GET", "/containers/json", {"all": show_all}):
        names = ",".join(n.lstrip("/") for n in c.get("Names") or [])
        rows.append(_row(c["Id"], (
            c["Id"][:12], names, c.get("Image", ""), c.get("State", ""),
            c.get("Status", ""), _ports(c.get("Ports")), human_age(c.get("Created")),
        )))
    return rows


def images() -> list[Row]:
    rows = []
    for img in request("GET", "/images/json"):
        tags = [t for t in img.get("RepoTags") or [] if t != "<none>:<none>"] or ["<none>"]
        n = img.get("Containers", -1)
        rows.append(_row(img["Id"], (
            img["Id"].split(":", 1)[-1][:12], ", ".join(tags), human_size(img.get("Size")),
            human_age(img.get("Created")), str(n) if n >= 0 else "-",
        )))
    return rows


def volumes() -> list[Row]:
    return [
        _row(v["Name"], (v["Name"], v.get("Driver", ""), v.get("Mountpoint", ""), human_age(v.get("CreatedAt"))))
        for v in (request("GET", "/volumes").get("Volumes") or [])
    ]


def networks() -> list[Row]:
    rows = []
    for n in request("GET", "/networks"):
        cfgs = (n.get("IPAM") or {}).get("Config") or []
        subnets = ", ".join(c["Subnet"] for c in cfgs if c.get("Subnet"))
        rows.append(_row(n["Id"], (n["Id"][:12], n.get("Name", ""), n.get("Driver", ""), n.get("Scope", ""), subnets)))
    return rows


LISTERS = {"images": images, "volumes": volumes, "networks": networks}


def _q(s: str) -> str:
    return urllib.parse.quote(s, safe="")


def start(cid: str) -> None:
    request("POST", f"/containers/{_q(cid)}/start")


def stop(cid: str) -> None:
    request("POST", f"/containers/{_q(cid)}/stop", {"t": 10}, timeout=30)


def restart(cid: str) -> None:
    request("POST", f"/containers/{_q(cid)}/restart", {"t": 10}, timeout=30)


def toggle_pause(cid: str) -> str:
    if inspect("containers", cid)["State"].get("Paused"):
        request("POST", f"/containers/{_q(cid)}/unpause")
        return "unpaused"
    request("POST", f"/containers/{_q(cid)}/pause")
    return "paused"


def remove(kind: str, key: str) -> None:
    path = {"containers": "/containers/{}", "images": "/images/{}",
            "volumes": "/volumes/{}", "networks": "/networks/{}"}[kind].format(_q(key))
    request("DELETE", path, {"force": True} if kind == "containers" else None, timeout=60)


def inspect(kind: str, key: str) -> dict[str, Any]:
    path = {"containers": "/containers/{}/json", "images": "/images/{}/json",
            "volumes": "/volumes/{}", "networks": "/networks/{}"}[kind].format(_q(key))
    return request("GET", path)


def prune(kind: str) -> str:
    if kind == "images":
        res = request("POST", "/images/prune", {"filters": {"dangling": ["true"]}}, timeout=120)
        n = len(res.get("ImagesDeleted") or [])
        what = "image layer(s)"
    else:
        res = request("POST", "/volumes/prune", timeout=120)
        n = len(res.get("VolumesDeleted") or [])
        what = "volume(s)"
    return f"removed {n} {what}, reclaimed {human_size(res.get('SpaceReclaimed', 0))}"


def parse_stats(s: dict[str, Any]) -> dict[str, float]:
    """Reduce one /stats sample to cpu %, memory and network/pid counters."""
    cpu, pre = s.get("cpu_stats") or {}, s.get("precpu_stats") or {}
    cpu_delta = (cpu.get("cpu_usage") or {}).get("total_usage", 0) - (pre.get("cpu_usage") or {}).get("total_usage", 0)
    sys_delta = cpu.get("system_cpu_usage", 0) - pre.get("system_cpu_usage", 0)
    ncpu = cpu.get("online_cpus") or len((cpu.get("cpu_usage") or {}).get("percpu_usage") or []) or 1
    mem = s.get("memory_stats") or {}
    nets = (s.get("networks") or {}).values()
    return {
        "cpu": cpu_delta / sys_delta * ncpu * 100 if sys_delta > 0 and cpu_delta > 0 else 0.0,
        "ncpu": ncpu,
        "mem": max(mem.get("usage", 0) - ((mem.get("stats") or {}).get("inactive_file", 0)), 0),
        "mem_limit": mem.get("limit") or 0,
        "rx": sum(n.get("rx_bytes", 0) for n in nets),
        "tx": sum(n.get("tx_bytes", 0) for n in nets),
        "pids": (s.get("pids_stats") or {}).get("current", 0),
    }


def stats(cid: str) -> str:
    st = parse_stats(request("GET", f"/containers/{_q(cid)}/stats", {"stream": False}, timeout=30))
    return f"CPU {st['cpu']:.1f}%, mem {human_size(st['mem'])} / {human_size(st['mem_limit'])}"


def exec_command(cid: str) -> list[str] | None:
    cli = shutil.which("docker") or shutil.which("podman")
    if not cli:
        return None
    return [cli, "exec", "-it", cid, "sh", "-c",
            "if command -v bash >/dev/null 2>&1; then exec bash; else exec sh; fi"]


class _Stream:
    """A long-lived streaming GET. ``close()`` from any thread unblocks the reader;
    the reading thread closes the connection itself (avoids racing http.client)."""

    def __init__(self, path: str, params: dict[str, Any]) -> None:
        self._conn = _connection(timeout=None)
        try:
            self._conn.request("GET", _url(path, params))
            self._resp = self._conn.getresponse()
        except OSError as exc:
            self._conn.close()
            raise DockerError(str(exc)) from exc
        if self._resp.status >= 400:
            body = self._resp.read()
            self._conn.close()
            raise DockerError(_error_text(self._resp.status, self._resp.reason, body))

    def close(self) -> None:
        sock = self._conn.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class LogStream(_Stream):
    """Follows a container's logs; iterate ``lines()`` in a thread."""

    def __init__(self, cid: str, tail: int = 500) -> None:
        self.tty = bool(inspect("containers", cid)["Config"].get("Tty"))
        super().__init__(f"/containers/{_q(cid)}/logs",
                         {"follow": True, "stdout": True, "stderr": True, "tail": tail})

    def _chunks(self) -> Iterator[bytes]:
        if self.tty:
            while data := self._resp.read1(65536):
                yield data
            return
        # multiplexed: 8-byte header [stream, 0, 0, 0, size(uint32 BE)] + payload
        while len(header := self._resp.read(8)) == 8:
            _, size = struct.unpack(">BxxxL", header)
            yield self._resp.read(size)

    def lines(self) -> Iterator[str]:
        buf = b""
        try:
            for chunk in self._chunks():
                buf += chunk
                *complete, buf = buf.split(b"\n")
                for line in complete:
                    yield clean(line.decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001 - shut down by close(), or connection dropped
            pass
        finally:
            self._conn.close()
        if buf:
            yield clean(buf.decode("utf-8", "replace"))


class StatsStream(_Stream):
    """Live stats (about one sample per second); iterate ``samples()`` in a thread."""

    def __init__(self, cid: str) -> None:
        super().__init__(f"/containers/{_q(cid)}/stats", {"stream": True})

    def samples(self) -> Iterator[dict[str, float]]:
        try:
            while line := self._resp.readline():
                if line.strip():
                    yield parse_stats(json.loads(line))
        except Exception:  # noqa: BLE001
            pass
        finally:
            self._conn.close()


def clean(text: str) -> str:
    """Strip ANSI escapes and control chars curses can't draw."""
    text = ANSI_RE.sub("", text).replace("\t", "    ")
    if "\r" in text:
        text = text.rstrip("\r").rsplit("\r", 1)[-1]
    return "".join(ch for ch in text if ch >= " " or ch == "\n")
