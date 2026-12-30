"""curses UI for docker-tui."""

from __future__ import annotations

import curses
import json
import locale
import os
import re
import subprocess
import threading
import time
from collections import deque
from types import SimpleNamespace
from typing import Any, Callable

from . import backend
from .backend import DockerError, LogStream, Row, StatsStream, human_age, human_size

REFRESH_SECONDS = 2.0
TABS = ("containers", "images", "volumes", "networks")
COLUMNS: dict[str, tuple[str, ...]] = {
    "containers": ("ID", "NAME", "IMAGE", "STATE", "STATUS", "PORTS", "CREATED"),
    "images": ("ID", "TAGS", "SIZE", "CREATED", "USED BY"),
    "volumes": ("NAME", "DRIVER", "MOUNTPOINT", "CREATED"),
    "networks": ("ID", "NAME", "DRIVER", "SCOPE", "SUBNETS"),
}
# columns hidden first (in order) when the terminal is too narrow
DROP: dict[str, tuple[int, ...]] = {
    "containers": (0, 6, 5, 4), "images": (0, 4, 3), "volumes": (2, 3), "networks": (0, 3, 4),
}
HINTS: dict[str, list[tuple[str, str]]] = {
    "containers": [("s", "start"), ("x", "stop"), ("r", "restart"), ("p", "pause"), ("l", "logs"),
                   ("e", "shell"), ("i", "inspect"), ("d", "delete"), ("a", "all"), ("/", "filter"),
                   ("v", "details"), ("q", "quit")],
    "images": [("i", "inspect"), ("d", "delete"), ("P", "prune"), ("/", "filter"), ("v", "details"), ("q", "quit")],
    "volumes": [("i", "inspect"), ("d", "delete"), ("P", "prune"), ("/", "filter"), ("v", "details"), ("q", "quit")],
    "networks": [("i", "inspect"), ("d", "delete"), ("/", "filter"), ("v", "details"), ("q", "quit")],
}
HELP: list[list[tuple[str, list[tuple[str, str]]]]] = [
    [
        ("Navigation", [("1-4  tab  ← →", "switch tab"), ("↑ ↓  j k", "move selection"),
                        ("PgUp PgDn  g G", "page / top / bottom"), ("/", "filter rows"),
                        ("esc", "clear filter"), ("v", "toggle details panel"),
                        ("ctrl+r", "refresh now"), ("q", "quit")]),
        ("Any item", [("enter  i", "inspect (JSON)"), ("d", "delete")]),
    ],
    [
        ("Containers", [("s  x  r", "start / stop / restart"), ("p", "pause / unpause"),
                        ("l", "follow logs"), ("e", "shell (bash or sh)"), ("t", "stats snapshot"),
                        ("a", "all / running only")]),
        ("Images · Volumes", [("P", "prune dangling / unused")]),
        ("Viewer", [("/  n", "search / next match"), ("w", "toggle wrap"),
                    ("f  c", "follow / clear (logs)"), ("q  esc", "back")]),
    ],
]

KEY_ESC = "\x1b"
KEY_ENTER = ("\n", "\r", curses.KEY_ENTER)
KEY_BACKSPACE = ("\x7f", "\b", curses.KEY_BACKSPACE)

JSON_TOKEN = re.compile(r'("(?:\\.|[^"\\])*")(\s*:)?|(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)|\b(true|false|null)\b')
LOG_ERROR = re.compile(r"\b(error|err|fatal|panic|exception|traceback|failed|failure|crit(ical)?)\b", re.I)
LOG_WARN = re.compile(r"\b(warn(ing)?)\b", re.I)
LOG_DEBUG = re.compile(r"\b(debug|trace)\b", re.I)


# --------------------------------------------------------------------------
# glyphs & theme
# --------------------------------------------------------------------------
def make_glyphs(utf8: bool) -> SimpleNamespace:
    if utf8:
        return SimpleNamespace(
            tl="╭", tr="╮", bl="╰", br="╯", h="─", v="│", thumb="┃",
            dot="●", ring="○", half="◐", mark="▌", logo="◆", sep="│", mid="·", ell="…",
            spark="▁▂▃▄▅▆▇█", blocks=" ▏▎▍▌▋▊▉█", empty="─",
            spinner="⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏", ok="✔", err="✖", warn="▲", info="●", down="↓", up="↑", arrow="→",
        )
    return SimpleNamespace(
        tl="+", tr="+", bl="+", br="+", h="-", v="|", thumb="#",
        dot="*", ring="o", half="~", mark=">", logo="#", sep="|", mid=".", ell="~",
        spark="_.-~=*#@", blocks=" ........#", empty="-",
        spinner="|/-\\", ok="+", err="x", warn="!", info="*", down="v", up="^", arrow=">",
    )


class Theme:
    P256 = dict(text=252, white=255, dim=245, faint=240, border=238, accent=81, green=114, red=203,
                yellow=221, magenta=176, blue=75, cyan=116, bar=235, tab=236, sel=237, ink=233)
    P8 = dict(text=7, white=7, dim=7, faint=7, border=4, accent=6, green=2, red=1,
              yellow=3, magenta=5, blue=4, cyan=6, bar=4, tab=0, sel=4, ink=0)

    def __init__(self) -> None:
        self.enabled = curses.has_colors()
        self.rich = False
        self.default = -1
        self.pairs: dict[tuple[int, int], int] = {}
        self.next_pair = 1
        if self.enabled:
            curses.start_color()
            try:
                curses.use_default_colors()
            except curses.error:
                self.default = curses.COLOR_BLACK
            self.rich = curses.COLORS >= 256
        self.pal = self.P256 if self.rich else self.P8
        # without colors, selection falls back to reverse video
        self.sel_extra = 0 if self.enabled else curses.A_REVERSE

    def __call__(self, fg: str = "text", bg: str | None = None, bold: bool = False) -> int:
        attr = curses.A_BOLD if bold else 0
        if not self.enabled:
            return attr
        key = (self.pal[fg], self.pal[bg] if bg else self.default)
        pid = self.pairs.get(key)
        if pid is None:
            pid = 0
            if self.next_pair < curses.COLOR_PAIRS:
                try:
                    curses.init_pair(self.next_pair, *key)
                    pid = self.next_pair
                    self.next_pair += 1
                except curses.error:
                    pass
            self.pairs[key] = pid
        attr |= curses.color_pair(pid)
        if not self.rich and fg in ("dim", "faint"):
            attr |= curses.A_DIM
        return attr


STATES = {
    "running": ("green", "dot"), "exited": ("red", "ring"), "dead": ("red", "ring"),
    "paused": ("yellow", "half"), "restarting": ("yellow", "half"),
    "created": ("cyan", "ring"), "removing": ("magenta", "ring"),
}


# --------------------------------------------------------------------------
# drawing primitives
# --------------------------------------------------------------------------
class Painter:
    def __init__(self, scr: curses.window, theme: Theme, glyphs: SimpleNamespace) -> None:
        self.scr, self.t, self.g = scr, theme, glyphs

    def size(self) -> tuple[int, int]:
        return self.scr.getmaxyx()

    def put(self, y: int, x: int, text: str, attr: int = 0, width: int | None = None) -> int:
        """Clipped addstr that never raises; returns the x after the text."""
        h, w = self.scr.getmaxyx()
        if y < 0 or y >= h or x >= w or x < 0:
            return x
        room = w - x if width is None else min(width, w - x)
        if room <= 0 or not text:
            return x
        try:
            self.scr.addnstr(y, x, text, room, attr)
        except curses.error:
            pass  # bottom-right cell
        return x + min(len(text), room)

    def fill(self, y: int, x: int, width: int, attr: int = 0) -> None:
        self.put(y, x, " " * max(width, 0), attr)

    def clear(self, y: int, x: int, h: int, w: int, attr: int = 0) -> None:
        for i in range(h):
            self.fill(y + i, x, w, attr)

    def fit(self, text: str, width: int) -> str:
        if width <= 0:
            return ""
        if len(text) <= width:
            return text.ljust(width)
        return text[: width - 1] + self.g.ell

    def box(self, y: int, x: int, h: int, w: int, attr: int, title: str = "", title_attr: int = 0,
            right: str = "", right_attr: int = 0) -> None:
        g = self.g
        if h < 2 or w < 2:
            return
        self.put(y, x, g.tl + g.h * (w - 2) + g.tr, attr)
        for i in range(1, h - 1):
            self.put(y + i, x, g.v, attr)
            self.put(y + i, x + w - 1, g.v, attr)
        self.put(y + h - 1, x, g.bl + g.h * (w - 2) + g.br, attr)
        if title:
            self.put(y, x + 2, title, title_attr, w - 4)
        if right and len(title) + len(right) + 6 < w:
            self.put(y, x + w - 2 - len(right), right, right_attr)

    def segments(self, y: int, x: int, parts: list[tuple[str, int]], width: int, skip: int = 0) -> int:
        """Draw consecutive (text, attr) runs, skipping the first ``skip`` columns."""
        end = x + width
        for text, attr in parts:
            if skip:
                if skip >= len(text):
                    skip -= len(text)
                    continue
                text, skip = text[skip:], 0
            if x >= end:
                break
            x = self.put(y, x, text, attr, end - x)
        return x

    def bar(self, y: int, x: int, width: int, frac: float, color: str) -> None:
        frac = min(max(frac, 0.0), 1.0)
        cells = frac * width
        full = int(cells)
        part = self.g.blocks[int((cells - full) * (len(self.g.blocks) - 1))] if full < width else ""
        filled = self.g.blocks[-1] * full + (part.strip() and part)
        self.put(y, x, filled, self.t(color))
        self.put(y, x + len(filled), self.g.empty * (width - len(filled)), self.t("faint"))

    def spark(self, y: int, x: int, width: int, values: list[float], color: str,
              lo: float | None = None, hi: float | None = None) -> None:
        vals = values[-width:]
        if not vals:
            self.put(y, x, " " * width)
            return
        lo = min(vals) if lo is None else lo
        hi = max(vals) if hi is None else hi
        span = hi - lo
        ticks = self.g.spark
        if span <= abs(hi) * 0.01:  # flat series: draw a steady mid line
            self.put(y, x, (ticks[len(ticks) // 2 - 1] * len(vals)).rjust(width), self.t(color))
            return
        out = "".join(ticks[0] if span <= 0 else ticks[min(int((v - lo) / span * (len(ticks) - 1) + 0.5),
                                                          len(ticks) - 1)] for v in vals)
        self.put(y, x, out.rjust(width), self.t(color))


def read_key(win: curses.window) -> str | int | None:
    try:
        return win.get_wch()
    except curses.error:
        return None


def set_cursor(visible: bool) -> None:
    try:
        curses.curs_set(1 if visible else 0)
    except curses.error:
        pass


# --------------------------------------------------------------------------
# live details for the selected item
# --------------------------------------------------------------------------
class Detail:
    """Inspects the selected item and, for running containers, streams live stats."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.target: tuple[str, str, bool] | None = None
        self.gen = 0
        self.info: dict[str, Any] | None = None
        self.error: str | None = None
        self.latest: dict[str, float] | None = None
        self.cpu: deque[float] = deque(maxlen=200)
        self.mem: deque[float] = deque(maxlen=200)
        self.rx_rate = self.tx_rate = 0.0
        self._stream: StatsStream | None = None

    def select(self, target: tuple[str, str, bool] | None) -> None:
        if target == self.target:
            return
        self.target = target
        self.gen += 1
        if self._stream is not None:
            self._stream.close()
            self._stream = None
        with self.lock:
            self.info = self.error = self.latest = None
            self.cpu.clear()
            self.mem.clear()
            self.rx_rate = self.tx_rate = 0.0
        if target is not None:
            threading.Thread(target=self._work, args=(self.gen, *target), daemon=True).start()

    def _work(self, gen: int, kind: str, key: str, running: bool) -> None:
        try:
            info = backend.inspect(kind, key)
        except DockerError as exc:
            if gen == self.gen:
                self.error = str(exc)
            return
        if gen != self.gen:
            return
        self.info = info
        if kind != "containers" or not running:
            return
        try:
            stream = StatsStream(key)
        except DockerError:
            return
        self._stream = stream
        prev: tuple[float, float, float] | None = None
        for st in stream.samples():
            if gen != self.gen:
                stream.close()
                break
            now = time.monotonic()
            with self.lock:
                self.latest = st
                self.cpu.append(st["cpu"])
                self.mem.append(st["mem"])
                if prev is not None and now > prev[0]:
                    self.rx_rate = max(st["rx"] - prev[1], 0) / (now - prev[0])
                    self.tx_rate = max(st["tx"] - prev[2], 0) / (now - prev[0])
            prev = (now, st["rx"], st["tx"])

    def snapshot(self) -> tuple[dict[str, float] | None, list[float], list[float], float, float]:
        with self.lock:
            return self.latest, list(self.cpu), list(self.mem), self.rx_rate, self.tx_rate


def describe(kind: str, d: dict[str, Any]) -> list[tuple[str, str]]:
    """Human summary lines for the details panel."""
    if kind == "containers":
        st, cfg = d.get("State") or {}, d.get("Config") or {}
        hc, ns = d.get("HostConfig") or {}, d.get("NetworkSettings") or {}
        status = st.get("Status", "?")
        if status == "running":
            status = f"running, started {human_age(st.get('StartedAt'))}"
        elif status in ("exited", "dead"):
            status = f"{status} (code {st.get('ExitCode')}) {human_age(st.get('FinishedAt'))}"
        if (health := (st.get("Health") or {}).get("Status")):
            status += f"  [{health}]"
        ports = []
        for priv, binds in (ns.get("Ports") or {}).items():
            for b in binds or [None]:
                entry = f"{b['HostPort']} -> {priv}" if b else priv
                if entry not in ports:
                    ports.append(entry)
        mounts = [f"{m.get('Name') or m.get('Source')} -> {m.get('Destination')}" for m in d.get("Mounts") or []]
        nets = [f"{n} {v.get('IPAddress') or ''}".strip() for n, v in (ns.get("Networks") or {}).items()]
        return [
            ("Image", cfg.get("Image") or d.get("Image", "")),
            ("Status", status),
            ("Command", " ".join([d.get("Path", "")] + list(d.get("Args") or []))),
            ("Ports", ", ".join(ports) or "-"),
            ("Networks", ", ".join(nets) or "-"),
            ("Mounts", ", ".join(mounts) or "-"),
            ("Restart", ((hc.get("RestartPolicy") or {}).get("Name")) or "no"),
            ("Created", human_age(d.get("Created"))),
        ]
    if kind == "images":
        cfg = d.get("Config") or {}
        cmd = (cfg.get("Entrypoint") or []) + (cfg.get("Cmd") or [])
        return [
            ("Tags", ", ".join(d.get("RepoTags") or []) or "<none>"),
            ("ID", d.get("Id", "")),
            ("Size", human_size(d.get("Size"))),
            ("Platform", f"{d.get('Os', '?')}/{d.get('Architecture', '?')}"),
            ("Command", " ".join(cmd) or "-"),
            ("Ports", ", ".join(cfg.get("ExposedPorts") or {}) or "-"),
            ("Layers", str(len((d.get("RootFS") or {}).get("Layers") or []))),
            ("Created", human_age(d.get("Created"))),
        ]
    if kind == "volumes":
        labels = ", ".join(f"{k}={v}" for k, v in (d.get("Labels") or {}).items())
        return [
            ("Driver", d.get("Driver", "")), ("Mountpoint", d.get("Mountpoint", "")),
            ("Scope", d.get("Scope", "")), ("Labels", labels or "-"),
            ("Options", ", ".join(f"{k}={v}" for k, v in (d.get("Options") or {}).items()) or "-"),
            ("Created", human_age(d.get("CreatedAt"))),
        ]
    cfgs = (d.get("IPAM") or {}).get("Config") or []
    attached = [f"{c.get('Name')} {c.get('IPv4Address', '').split('/')[0]}".strip()
                for c in (d.get("Containers") or {}).values()]
    return [
        ("ID", d.get("Id", "")), ("Driver", d.get("Driver", "")), ("Scope", d.get("Scope", "")),
        ("Subnet", ", ".join(c.get("Subnet", "") for c in cfgs) or "-"),
        ("Gateway", ", ".join(c.get("Gateway", "") for c in cfgs if c.get("Gateway")) or "-"),
        ("Flags", ", ".join(f for f, on in (("internal", d.get("Internal")), ("attachable", d.get("Attachable")),
                                             ("ipv6", d.get("EnableIPv6"))) if on) or "-"),
        ("Attached", ", ".join(attached) or "-"),
    ]


# --------------------------------------------------------------------------
# Pager (logs / inspect)
# --------------------------------------------------------------------------
class Pager:
    def __init__(self, app: App, title: str, lines: list[str] | None = None, stream: LogStream | None = None,
                 highlight: Callable[[str], list[tuple[str, int]]] | None = None, numbers: bool = False) -> None:
        self.app, self.p, self.t, self.g = app, app.p, app.theme, app.g
        self.title = title
        self.lines: deque[str] = deque(lines or [], maxlen=20_000)
        self.lock = threading.Lock()
        self.stream = stream
        self.highlight = highlight
        self.numbers = numbers
        self.follow = stream is not None
        self.wrap = False
        self.top = 0
        self.hscroll = 0
        self.search = ""
        self.message = ""
        self.ended = False
        if stream is not None:
            threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        assert self.stream is not None
        for line in self.stream.lines():
            with self.lock:
                self.lines.append(line)
        self.ended = True

    def _rows(self, width: int) -> list[str]:
        with self.lock:
            lines = list(self.lines)
        if not self.wrap:
            return lines
        out: list[str] = []
        for line in lines:
            out.extend([line[i:i + width] for i in range(0, len(line), width)] or [""])
        return out

    def _find(self, rows: list[str], start: int) -> None:
        needle = self.search.lower()
        for step in range(len(rows)):
            i = (start + step) % len(rows)
            if needle in rows[i].lower():
                self.top, self.follow = i, False
                self.message = f"match at line {i + 1}"
                return
        self.message = f"no match for '{self.search}'"

    def _prompt(self, label: str) -> str | None:
        buf = ""
        self.app.scr.timeout(-1)
        try:
            while True:
                h, w = self.p.size()
                self.p.fill(h - 1, 0, w, self.t("text", "bar"))
                x = self.p.put(h - 1, 1, f" {label} ", self.t("ink", "accent", True))
                x = self.p.put(h - 1, x + 1, buf, self.t("white", "bar", True))
                set_cursor(True)
                self.app.scr.move(h - 1, min(x, w - 1))
                key = read_key(self.app.scr)
                if key in KEY_ENTER:
                    return buf
                if key == KEY_ESC:
                    return None
                if key in KEY_BACKSPACE:
                    buf = buf[:-1]
                elif isinstance(key, str) and key.isprintable():
                    buf += key
        finally:
            set_cursor(False)
            self.app.scr.timeout(200)

    def run(self) -> None:
        self.app.scr.timeout(200)
        try:
            while True:
                h, w = self.p.size()
                body = max(h - 4, 1)
                gutter = len(str(len(self.lines))) + 2 if self.numbers and not self.wrap else 0
                rows = self._rows(max(w - 3 - gutter, 1))
                max_top = max(len(rows) - body, 0)
                if self.follow:
                    self.top = max_top
                self.top = min(max(self.top, 0), max_top)
                self._draw(rows, h, w, body, gutter)

                key = read_key(self.app.scr)
                if key is None:
                    continue
                self.message = ""
                if key in ("q", KEY_ESC):
                    return
                if key in (curses.KEY_DOWN, "j"):
                    self.top += 1
                elif key in (curses.KEY_UP, "k"):
                    self.top -= 1
                    self.follow = False
                elif key in (curses.KEY_NPAGE, " "):
                    self.top += body
                elif key in (curses.KEY_PPAGE, "b"):
                    self.top -= body
                    self.follow = False
                elif key in ("g", curses.KEY_HOME):
                    self.top, self.follow = 0, False
                elif key in ("G", curses.KEY_END):
                    self.top = max_top
                    self.follow = self.stream is not None
                elif key in (curses.KEY_RIGHT, "l") and not self.wrap:
                    self.hscroll += 8
                elif key in (curses.KEY_LEFT, "h") and not self.wrap:
                    self.hscroll = max(self.hscroll - 8, 0)
                elif key == "w":
                    self.wrap, self.hscroll = not self.wrap, 0
                elif key == "f" and self.stream is not None:
                    self.follow = not self.follow
                elif key == "c" and self.stream is not None:
                    with self.lock:
                        self.lines.clear()
                    self.top = 0
                elif key == "/":
                    text = self._prompt("search")
                    if text:
                        self.search = text
                        self._find(rows, self.top + 1)
                elif key == "n" and self.search:
                    self._find(rows, self.top + 1)
        finally:
            if self.stream is not None:
                self.stream.close()

    def _draw(self, rows: list[str], h: int, w: int, body: int, gutter: int) -> None:
        p, t, g = self.p, self.t, self.g
        self.app.scr.erase()
        self.app.draw_header(w)

        flags: list[tuple[str, int]] = []
        if self.stream is not None:
            if self.ended:
                flags.append((f" {g.ring} ended ", t("red")))
            else:
                flags.append((f" {g.dot} live ", t("green" if self.follow else "dim")))
            flags.append((f"follow {'on' if self.follow else 'off'} ", t("text" if self.follow else "dim")))
        flags.append((f" wrap {'on' if self.wrap else 'off'} ", t("text" if self.wrap else "dim")))
        right = "".join(f for f, _ in flags)
        p.box(1, 0, h - 2, w, t("border"), f" {self.title} ", t("accent", bold=True))
        x = w - 2 - len(right)
        if x > len(self.title) + 6:
            for text, attr in flags:
                x = p.put(1, x, text, attr)

        needle = self.search.lower()
        inner = w - 3 - gutter
        x0 = 2 + gutter
        for i, line in enumerate(rows[self.top:self.top + body]):
            y = 2 + i
            if gutter:
                p.put(y, 1, f"{self.top + i + 1:>{gutter - 1}} ", t("faint"))
            parts = self.highlight(line) if self.highlight else [(line, t("text"))]
            skip = 0 if self.wrap else self.hscroll
            p.segments(y, x0, parts, inner, skip)
            if needle:
                low = line.lower()
                j = low.find(needle)
                while j != -1:
                    col = j - skip
                    if 0 <= col < inner:
                        p.put(y, x0 + col, line[j:j + len(needle)], t("ink", "yellow", True), inner - col)
                    j = low.find(needle, j + 1)

        # scrollbar
        if len(rows) > body:
            thumb = max(1, body * body // len(rows))
            pos = (body - thumb) * self.top // max(len(rows) - body, 1)
            for i in range(thumb):
                p.put(2 + pos + i, w - 1, g.thumb, t("accent"))

        # footer
        p.fill(h - 1, 0, w, t("text", "bar"))
        keys = [("/", "search"), ("n", "next"), ("w", "wrap")]
        if self.stream is not None:
            keys += [("f", "follow"), ("c", "clear")]
        keys += [("q", "back")]
        pct = 100 if len(rows) <= body else (self.top + body) * 100 // len(rows)
        pos = f" {min(self.top + body, len(rows))}/{len(rows)}  {pct}% "
        self.app.draw_hints(h - 1, keys, w - len(pos) - 1, self.message)
        p.put(h - 1, w - len(pos), pos, t("dim", "bar"))
        self.app.scr.refresh()


# --------------------------------------------------------------------------
# Main screen
# --------------------------------------------------------------------------
class App:
    def __init__(self, scr: curses.window, theme: Theme, glyphs: SimpleNamespace) -> None:
        self.scr, self.theme, self.g = scr, theme, glyphs
        self.p = Painter(scr, theme, glyphs)
        self.tab = 0
        self.data: dict[str, list[Row]] = {k: [] for k in TABS}
        self.selected: dict[str, str | None] = {k: None for k in TABS}
        self.offset: dict[str, int] = {k: 0 for k in TABS}
        self.filter = ""
        self.filtering = False
        self.confirm: tuple[str, Callable[[], None]] | None = None
        self.help_open = False
        self.show_all = True
        self.show_detail = True
        self.version: str | None = None
        self.error: str | None = None
        self.loaded = False
        self.loading = False
        self.toast = ("", 0.0, "info")  # text, expiry, level
        self.busy = 0
        self.busy_lock = threading.Lock()
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.detail = Detail()
        self._pending: tuple[tuple[str, str, bool] | None, float] = (None, 0.0)
        self.host = os.environ.get("DOCKER_HOST") or backend.DEFAULT_HOST
        threading.Thread(target=self._refresher, daemon=True).start()

    # -- background refresh ------------------------------------------------
    def _refresher(self) -> None:
        while not self.stop.is_set():
            self.loading = True
            try:
                if self.version is None:
                    self.version = backend.version()
                fresh = {"containers": backend.containers(self.show_all)}
                for kind, lister in backend.LISTERS.items():
                    fresh[kind] = lister()
                with self.lock:
                    self.data = fresh
                self.error = None
                self.loaded = True
            except (DockerError, OSError, ValueError) as exc:
                self.error = str(exc) or exc.__class__.__name__
                self.version = None
            finally:
                self.loading = False
            self.wake.wait(REFRESH_SECONDS)
            self.wake.clear()

    def notify(self, text: str, level: str = "info", seconds: float = 4.0) -> None:
        self.toast = (text, time.monotonic() + seconds, level)

    def run_op(self, desc: str, fn: Callable[[], object]) -> None:
        self.notify(f"{desc}…", "info", 60)

        def worker() -> None:
            with self.busy_lock:
                self.busy += 1
            try:
                result = fn()
            except (DockerError, OSError) as exc:
                self.notify(f"{desc} failed: {exc}", "err", 8)
            else:
                self.notify(f"{desc}: {result}" if isinstance(result, str) else f"{desc}: done", "ok")
            finally:
                with self.busy_lock:
                    self.busy -= 1
                self.wake.set()

        threading.Thread(target=worker, daemon=True).start()

    # -- selection ---------------------------------------------------------
    @property
    def kind(self) -> str:
        return TABS[self.tab]

    def visible(self, kind: str | None = None) -> list[Row]:
        with self.lock:
            rows = self.data[kind or self.kind]
        if self.filter:
            needle = self.filter.lower()
            rows = [r for r in rows if needle in r.search]
        return rows

    def cursor(self, rows: list[Row]) -> int:
        key = self.selected[self.kind]
        for i, r in enumerate(rows):
            if r.key == key:
                return i
        return 0

    def current(self, quiet: bool = False) -> Row | None:
        rows = self.visible()
        if not rows:
            if not quiet:
                self.notify("Nothing selected", "warn")
            return None
        return rows[self.cursor(rows)]

    def move(self, delta: int = 0, to: int | None = None) -> None:
        rows = self.visible()
        if rows:
            idx = to if to is not None else self.cursor(rows) + delta
            self.selected[self.kind] = rows[min(max(idx, 0), len(rows) - 1)].key

    def _sync_detail(self) -> None:
        """Point the details panel at the selection once it has settled (debounced)."""
        target = None
        if self.show_detail and (row := self.current(quiet=True)) is not None:
            target = (self.kind, row.key, self.kind == "containers" and row.cells[3] == "running")
        now = time.monotonic()
        if target != self._pending[0]:
            self._pending = (target, now)
        elif now - self._pending[1] > 0.15 or target is None:
            self.detail.select(target)

    # -- drawing: shared chrome ----------------------------------------------
    def draw_header(self, w: int) -> None:
        p, t, g = self.p, self.theme, self.g
        p.fill(0, 0, w, t("text", "bar"))
        x = p.put(0, 1, f" {g.logo} docker-tui ", t("ink", "accent", True))
        if self.error:
            p.put(0, x + 1, f"{g.err} disconnected: {self.error} — retrying", t("red", "bar", True), w - x - 14)
        else:
            x = p.put(0, x + 1, self.version or "connecting…", t("white", "bar", True))
            x = p.put(0, x, f" {g.mid} ", t("faint", "bar"))
            p.put(0, x, self.host, t("dim", "bar"), w - x - 14)
        right = time.strftime("%H:%M:%S")
        if self.busy or self.loading or not self.loaded:
            spin = g.spinner[int(time.monotonic() * 10) % len(g.spinner)]
            right = f"{spin}  {right}"
        p.put(0, w - len(right) - 2, right, t("dim", "bar"))

    def draw_hints(self, y: int, keys: list[tuple[str, str]], width: int, message: str = "") -> None:
        p, t = self.p, self.theme
        if message:
            p.put(y, 1, f" {message} ", t("yellow", "bar", True), width)
            return
        x = 1
        for key, label in keys:
            if x + len(key) + len(label) + 3 > width:
                break
            x = p.put(y, x, f" {key} ", t("ink", "faint" if not self.theme.rich else "dim", True))
            x = p.put(y, x, f" {label}  ", t("text", "bar"))

    # -- drawing: main screen --------------------------------------------------
    def draw(self) -> None:
        p, t = self.p, self.theme
        h, w = p.size()
        self.scr.erase()
        if h < 10 or w < 40:
            p.put(0, 0, "terminal too small", t("red", bold=True))
            self.scr.refresh()
            return

        self.draw_header(w)
        self.draw_tabs(1, w)
        detail_h = 10 if self.show_detail and h >= 24 else 0
        main_h = h - 3 - detail_h
        self.draw_table(2, main_h, w)
        if detail_h:
            self.draw_detail(2 + main_h, detail_h, w)

        p.fill(h - 1, 0, w, t("text", "bar"))
        self.draw_hints(h - 1, HINTS[self.kind], w - 10)
        p.put(h - 1, w - 9, " ? ", t("ink", "accent", True))
        p.put(h - 1, w - 6, " help", t("text", "bar"))

        self.draw_toast(h, w)
        if self.confirm:
            self.draw_confirm(h, w)
        if self.help_open:
            self.draw_help(h, w)

        if self.filtering and not (self.confirm or self.help_open):
            set_cursor(True)
            self.scr.move(2 + main_h - 1, min(13 + len(self.filter), w - 2))
        else:
            set_cursor(False)
        self.scr.refresh()

    def draw_tabs(self, y: int, w: int) -> None:
        p, t, g = self.p, self.theme, self.g
        x = 1
        for i, kind in enumerate(TABS):
            with self.lock:
                total = len(self.data[kind])
            count = f"{len(self.visible(kind))}/{total}" if self.filter else str(total)
            label = f" {i + 1} {kind.title()} {count} "
            if i == self.tab:
                x = p.put(y, x, label, t("ink", "accent", True))
            else:
                x = p.put(y, x, label, t("dim", "tab"))
            x += 1

        # right-hand summary
        with self.lock:
            data = dict(self.data)
        parts: list[tuple[str, int]] = []
        if self.kind == "containers":
            states: dict[str, int] = {}
            for r in data["containers"]:
                states[r.cells[3]] = states.get(r.cells[3], 0) + 1
            for state, n in sorted(states.items(), key=lambda kv: (kv[0] != "running", kv[0])):
                color, glyph = STATES.get(state, ("dim", "ring"))
                parts += [(f"{getattr(g, glyph)} ", t(color)), (f"{n} {state}  ", t("dim"))]
            if not self.show_all:
                parts.append(("(running only)  ", t("yellow")))
        elif self.kind == "images":
            total = sum(_parse_size(r.cells[2]) for r in data["images"])
            parts.append((f"total {human_size(total)}  ", t("dim")))
        width = sum(len(s) for s, _ in parts)
        if parts and x + width < w:
            p.segments(y, w - width, parts, width)

    def _cells(self, row: Row) -> list[tuple[str, str, bool]]:
        c = row.cells
        if self.kind == "containers":
            color, glyph = STATES.get(c[3], ("dim", "ring"))
            return [(c[0], "faint", False), (c[1], "white", True), (c[2], "text", False),
                    (f"{getattr(self.g, glyph)} {c[3]}", color, False), (c[4], "text", False),
                    (c[5], "cyan", False), (c[6], "dim", False)]
        if self.kind == "images":
            return [(c[0], "faint", False), (c[1], "dim" if c[1] == "<none>" else "white", c[1] != "<none>"),
                    (c[2], "magenta", False), (c[3], "dim", False), (c[4], "text", False)]
        if self.kind == "volumes":
            return [(c[0], "white", True), (c[1], "text", False), (c[2], "dim", False), (c[3], "dim", False)]
        return [(c[0], "faint", False), (c[1], "white", True), (c[2], "text", False),
                (c[3], "text", False), (c[4], "cyan", False)]

    def _widths(self, headers: tuple[str, ...], rows: list[list[tuple[str, str, bool]]], budget: int) -> list[int]:
        """Natural column widths; hides low-priority columns (width 0), then shrinks the widest."""
        widths = [len(hd) for hd in headers]
        for cells in rows:
            for i, (text, _, _) in enumerate(cells):
                widths[i] = max(widths[i], min(len(text), 50))

        def total() -> int:
            shown = [wd for wd in widths if wd]
            return sum(shown) + 2 * (len(shown) - 1)

        for col in DROP[self.kind]:
            if total() <= budget:
                break
            widths[col] = 0
        while total() > budget and max(widths) > 6:
            widths[widths.index(max(widths))] -= 1
        return widths

    def draw_table(self, y: int, h: int, w: int) -> None:
        p, t, g = self.p, self.theme, self.g
        rows = self.visible()
        title = f" {self.kind.title()} "
        p.box(y, 0, h, w, t("border"), title, t("accent", bold=True))

        cells = [self._cells(r) for r in rows]
        headers = COLUMNS[self.kind]
        inner = w - 2
        widths = self._widths(headers, cells, inner - 4)
        x0 = 3
        x = x0
        for hd, wd in zip(headers, widths):
            if wd:
                p.put(y + 1, x, p.fit(hd, wd), t("dim", bold=True))
                x += wd + 2

        body = h - 3
        cur = self.cursor(rows)
        off = min(self.offset[self.kind], cur)
        off = max(off, cur - body + 1, 0)
        self.offset[self.kind] = off

        for i, row_cells in enumerate(cells[off:off + body]):
            ry = y + 2 + i
            selected = off + i == cur
            bg = "sel" if selected else None
            if selected:
                p.fill(ry, 1, inner, t("text", "sel") | t.sel_extra)
                p.put(ry, 1, g.mark, t("accent", "sel", True) | t.sel_extra)
            x = x0
            for (text, color, bold), wd in zip(row_cells, widths):
                if wd:
                    p.put(ry, x, p.fit(text, wd), t(color, bg, bold or selected) | (t.sel_extra if selected else 0))
                    x += wd + 2

        if not rows:
            if self.error and not self.loaded:
                msg, color = "Cannot reach the Docker daemon", "red"
            elif not self.loaded:
                msg, color = "Connecting…", "dim"
            elif self.filter:
                msg, color = f"No {self.kind} match '{self.filter}'", "yellow"
            else:
                msg, color = f"No {self.kind}", "dim"
            p.put(y + 2 + body // 2, max((w - len(msg)) // 2, 1), msg, t(color, bold=True))

        # scrollbar
        if len(rows) > body > 0:
            thumb = max(1, body * body // len(rows))
            pos = (body - thumb) * off // max(len(rows) - body, 1)
            for i in range(thumb):
                p.put(y + 2 + pos + i, w - 1, g.thumb, t("accent"))

        # bottom border: filter + position
        by = y + h - 1
        if self.filtering or self.filter:
            x = p.put(by, 2, " / filter ", t("ink", "accent" if self.filtering else "dim", True))
            p.put(by, x, f" {self.filter} ", t("white", bold=True), w - x - 16)
        if rows:
            pos = f" {cur + 1} of {len(rows)} "
            p.put(by, w - len(pos) - 2, pos, t("dim"))

    def draw_detail(self, y: int, h: int, w: int) -> None:
        p, t, g = self.p, self.theme, self.g
        row = self.current(quiet=True)
        name = "" if row is None else (row.cells[0] if self.kind == "volumes" else row.cells[1])
        p.box(y, 0, h, w, t("border"), f" Details {g.mid} {name} " if name else " Details ", t("accent", bold=True))
        inner_w = w - 4
        if row is None:
            p.put(y + h // 2, 3, "Nothing selected", t("dim"))
            return
        if self.detail.error:
            p.put(y + 1, 3, self.detail.error, t("red"), inner_w)
            return
        info = self.detail.info
        if info is None:
            p.put(y + 1, 3, "loading…", t("dim"))
            return

        stats_w = 46 if self.kind == "containers" and w >= 100 else 0
        info_w = inner_w - (stats_w + 3 if stats_w else 0)
        for i, (label, value) in enumerate(describe(self.kind, info)[: h - 2]):
            p.put(y + 1 + i, 3, f"{label:<10}", t("dim"))
            p.put(y + 1 + i, 14, p.fit(value, info_w - 11).rstrip(), t("text"))
        if stats_w:
            sx = w - stats_w - 2
            for i in range(h - 2):
                p.put(y + 1 + i, sx - 2, g.v, t("border"))
            self.draw_stats(y + 1, sx, stats_w, row)

    def draw_stats(self, y: int, x: int, w: int, row: Row) -> None:
        p, t, g = self.p, self.theme, self.g
        if row.cells[3] != "running":
            p.put(y + 3, x + (w - 15) // 2, "not running", t("dim"))
            return
        latest, cpu, mem, rx, tx = self.detail.snapshot()
        if latest is None:
            p.put(y + 3, x + (w - 20) // 2, "waiting for stats…", t("dim"))
            return
        bw = w - 16
        ncpu = latest["ncpu"] or 1

        def level(frac: float) -> str:
            return "green" if frac < 0.6 else "yellow" if frac < 0.85 else "red"

        cpu_frac = latest["cpu"] / (100 * ncpu)
        p.put(y, x, "CPU", t("dim", bold=True))
        p.bar(y, x + 5, bw, cpu_frac, level(cpu_frac))
        p.put(y, x + 6 + bw, f"{latest['cpu']:6.1f}%", t("white", bold=True))
        p.spark(y + 1, x + 5, bw, cpu, "accent", lo=0, hi=max(max(cpu, default=0), 5.0))
        p.put(y + 1, x + 6 + bw, f"{ncpu} cpus", t("faint"))

        limit = latest["mem_limit"] or 1
        mem_frac = latest["mem"] / limit
        p.put(y + 2, x, "MEM", t("dim", bold=True))
        p.bar(y + 2, x + 5, bw, mem_frac, level(mem_frac))
        p.put(y + 2, x + 6 + bw, f"{human_size(latest['mem']):>7}", t("white", bold=True))
        hi = max(mem, default=0)
        p.spark(y + 3, x + 5, bw, mem, "magenta", lo=min(min(mem, default=0), hi * 0.9), hi=hi)
        p.put(y + 3, x + 6 + bw, f"/{human_size(limit)}", t("faint"))

        p.put(y + 5, x, "NET", t("dim", bold=True))
        xx = p.put(y + 5, x + 5, f"{g.down} {human_size(rx)}/s", t("green"))
        p.put(y + 5, xx + 3, f"{g.up} {human_size(tx)}/s", t("blue"))
        p.put(y + 6, x, "PIDS", t("dim", bold=True))
        p.put(y + 6, x + 5, str(int(latest["pids"])), t("text"))

    def draw_toast(self, h: int, w: int) -> None:
        text, expiry, level = self.toast
        if not text or time.monotonic() > expiry:
            return
        p, t, g = self.p, self.theme, self.g
        color = {"ok": "green", "err": "red", "warn": "yellow"}.get(level, "accent")
        icon = {"ok": g.ok, "err": g.err, "warn": g.warn}.get(level, g.info)
        if level == "info" and text.endswith("…"):
            icon = g.spinner[int(time.monotonic() * 10) % len(g.spinner)]
        width = min(len(text) + 8, w - 4)
        x, y = w - width - 2, h - 5
        p.clear(y + 1, x + 1, 1, width - 2)
        p.box(y, x, 3, width, t(color))
        p.put(y + 1, x + 2, icon, t(color, bold=True))
        p.put(y + 1, x + 4, p.fit(text, width - 6), t("white", bold=True))

    def _modal(self, h: int, w: int, mh: int, mw: int, color: str, title: str) -> tuple[int, int]:
        p, t = self.p, self.theme
        y, x = max((h - mh) // 2, 0), max((w - mw) // 2, 0)
        p.clear(y, x, mh, mw)
        p.box(y, x, mh, mw, t(color), f" {title} ", t(color, bold=True))
        return y, x

    def draw_confirm(self, h: int, w: int) -> None:
        assert self.confirm is not None
        p, t, g = self.p, self.theme, self.g
        mw = min(64, w - 4)
        words, lines, line = self.confirm[0].split(), [], ""
        for word in words:
            if len(line) + len(word) + 1 > mw - 6:
                lines.append(line)
                line = word
            else:
                line = f"{line} {word}".strip()
        lines.append(line)
        mh = len(lines) + 5
        y, x = self._modal(h, w, mh, mw, "red", f"{g.warn} Confirm")
        for i, ln in enumerate(lines):
            p.put(y + 2 + i, x + (mw - len(ln)) // 2, ln, t("white", bold=True))
        yes, no = "  y  Yes  ", "  n  No  "
        bx = x + (mw - len(yes) - len(no) - 3) // 2
        by = y + mh - 2
        bx = p.put(by, bx, yes, t("ink", "red", True) | t.sel_extra)
        p.put(by, bx + 3, no, t("text", "tab", True))

    @staticmethod
    def _help_height() -> int:
        return max(sum(len(items) + 2 for _, items in col) for col in HELP) + 3

    def draw_help(self, h: int, w: int) -> None:
        p, t = self.p, self.theme
        cols = HELP
        col_w = 44
        mw = min(len(cols) * col_w + 4, w - 2)
        mh = min(self._help_height(), h - 2)
        y, x = self._modal(h, w, mh, mw, "accent", "Keys")
        for ci, col in enumerate(cols):
            cy, cx = y + 2, x + 3 + ci * col_w
            for section, items in col:
                if cy >= y + mh - 1:
                    break
                p.put(cy, cx, section, t("accent", bold=True))
                cy += 1
                for key, desc in items:
                    if cy >= y + mh - 1:
                        break
                    p.put(cy, cx + 1, f"{key:<16}", t("yellow", bold=True))
                    p.put(cy, cx + 18, desc, t("text"), col_w - 20)
                    cy += 1
                cy += 1
        p.put(y + mh - 1, x + mw - 22, " any key to close ", t("dim"))

    # -- input -------------------------------------------------------------
    def handle(self, key: str | int) -> bool:
        """Returns False to quit."""
        if key == curses.KEY_RESIZE:
            return True
        if self.help_open:
            self.help_open = False
            return True
        if self.confirm:
            _, action = self.confirm
            self.confirm = None
            if key in ("y", "Y"):
                action()
            else:
                self.notify("Cancelled", "warn", 2)
            return True

        if self.filtering:
            if key in KEY_ENTER:
                self.filtering = False
            elif key == KEY_ESC:
                self.filtering, self.filter = False, ""
            elif key in KEY_BACKSPACE:
                self.filter = self.filter[:-1]
            elif key in (curses.KEY_UP, curses.KEY_DOWN):
                self.move(-1 if key == curses.KEY_UP else 1)
            elif isinstance(key, str) and key.isprintable():
                self.filter += key
            return True

        page = max(self.p.size()[0] - 16, 1)
        match key:
            case "q":
                return False
            case "1" | "2" | "3" | "4":
                self.tab = int(key) - 1
            case "\t" | curses.KEY_RIGHT:
                self.tab = (self.tab + 1) % len(TABS)
            case curses.KEY_BTAB | curses.KEY_LEFT:
                self.tab = (self.tab - 1) % len(TABS)
            case curses.KEY_DOWN | "j":
                self.move(1)
            case curses.KEY_UP | "k":
                self.move(-1)
            case curses.KEY_NPAGE:
                self.move(page)
            case curses.KEY_PPAGE:
                self.move(-page)
            case "g" | curses.KEY_HOME:
                self.move(to=0)
            case "G" | curses.KEY_END:
                self.move(to=10**9)
            case "/":
                self.filtering = True
            case "\x1b":
                self.filter = ""
            case "\x12":  # ctrl+r
                self.version = None
                self.wake.set()
                self.notify("Refreshing", "info", 1)
            case "?":
                h, w = self.p.size()
                if w >= 96 and h >= self._help_height() + 2:
                    self.help_open = True
                else:
                    lines = []
                    for section, items in (s for col in HELP for s in col):
                        lines += [section] + [f"  {k:<18}{d}" for k, d in items] + [""]
                    Pager(self, "keys", lines).run()
            case "v":
                self.show_detail = not self.show_detail
            case "i" | "\n" | "\r" | curses.KEY_ENTER:
                self.inspect()
            case "d":
                self.delete()
            case "P" if self.kind in ("images", "volumes"):
                self.prune()
            case _ if self.kind == "containers":
                self.container_key(key)
        return True

    def container_key(self, key: str | int) -> None:
        ops = {"s": ("Start", backend.start), "x": ("Stop", backend.stop),
               "r": ("Restart", backend.restart), "p": ("Pause/unpause", backend.toggle_pause),
               "t": ("Stats", backend.stats)}
        if key in ops:
            verb, fn = ops[key]
            if (row := self.current()) is not None:
                self.run_op(f"{verb} {row.cells[1]}", lambda: fn(row.key))
        elif key == "a":
            self.show_all = not self.show_all
            self.notify("Showing all containers" if self.show_all else "Showing running containers only")
            self.wake.set()
        elif key == "l":
            self.logs()
        elif key == "e":
            self.shell()

    # -- actions -----------------------------------------------------------
    def _label(self, row: Row) -> str:
        return row.cells[0] if self.kind == "volumes" else row.cells[1]

    def inspect(self) -> None:
        if (row := self.current()) is None:
            return
        try:
            data = backend.inspect(self.kind, row.key)
        except DockerError as exc:
            self.notify(f"Inspect failed: {exc}", "err", 8)
            return
        text = json.dumps(data, indent=2, default=str)
        Pager(self, f"inspect {self.kind[:-1]} {self.g.mid} {self._label(row)}", text.splitlines(),
              highlight=self.json_highlight, numbers=True).run()

    def delete(self) -> None:
        if (row := self.current()) is None:
            return
        kind, label = self.kind, self._label(row)
        extra = " A running container will be killed." if kind == "containers" else ""
        self.confirm = (f"Remove {kind[:-1]} '{label}'?{extra}",
                        lambda: self.run_op(f"Remove {label}", lambda: backend.remove(kind, row.key)))

    def prune(self) -> None:
        kind = self.kind
        msg = "Remove all dangling images?" if kind == "images" else \
              "Remove all unused anonymous volumes? Their data will be lost."
        self.confirm = (msg, lambda: self.run_op(f"Prune {kind}", lambda: backend.prune(kind)))

    def logs(self) -> None:
        if (row := self.current()) is None:
            return
        try:
            stream = LogStream(row.key)
        except DockerError as exc:
            self.notify(f"Logs failed: {exc}", "err", 8)
            return
        Pager(self, f"logs {self.g.mid} {row.cells[1]}", stream=stream, highlight=self.log_highlight).run()

    def shell(self) -> None:
        if (row := self.current()) is None:
            return
        if row.cells[3] != "running":
            self.notify("Container is not running", "warn")
            return
        cmd = backend.exec_command(row.key)
        if cmd is None:
            self.notify("docker CLI not found in PATH", "err")
            return
        curses.def_prog_mode()
        curses.endwin()
        try:
            print(f"\n\033[1;36m{self.g.logo} docker-tui\033[0m shell in \033[1m{row.cells[1]}\033[0m"
                  " — type 'exit' to return\n", flush=True)
            subprocess.run(cmd)
        finally:
            curses.reset_prog_mode()
            self.scr.clear()
            self.wake.set()

    # -- highlighters -------------------------------------------------------
    def json_highlight(self, line: str) -> list[tuple[str, int]]:
        t = self.theme
        parts, pos = [], 0
        for m in JSON_TOKEN.finditer(line):
            if m.start() > pos:
                parts.append((line[pos:m.start()], t("faint")))
            if m.group(1):
                parts.append((m.group(1), t("accent") if m.group(2) else t("green")))
                if m.group(2):
                    parts.append((m.group(2), t("faint")))
            elif m.group(3):
                parts.append((m.group(3), t("magenta")))
            else:
                parts.append((m.group(4), t("yellow")))
            pos = m.end()
        if pos < len(line):
            parts.append((line[pos:], t("faint")))
        return parts

    def log_highlight(self, line: str) -> list[tuple[str, int]]:
        t = self.theme
        if LOG_ERROR.search(line):
            return [(line, t("red"))]
        if LOG_WARN.search(line):
            return [(line, t("yellow"))]
        if LOG_DEBUG.search(line):
            return [(line, t("dim"))]
        return [(line, t("text"))]

    # -- main loop ---------------------------------------------------------
    def run(self) -> None:
        self.scr.timeout(200)
        try:
            while True:
                self._sync_detail()
                self.draw()
                key = read_key(self.scr)
                if key is not None and not self.handle(key):
                    break
        finally:
            self.detail.select(None)
            self.stop.set()
            self.wake.set()


def _parse_size(text: str) -> float:
    for unit, mult in (("PB", 1e15), ("TB", 1e12), ("GB", 1e9), ("MB", 1e6), ("KB", 1e3), ("B", 1)):
        if text.endswith(unit):
            try:
                return float(text[: -len(unit)]) * mult
            except ValueError:
                return 0.0
    return 0.0


def _main(scr: curses.window) -> None:
    set_cursor(False)
    scr.keypad(True)
    utf8 = locale.getpreferredencoding(False).lower().replace("-", "") == "utf8"
    App(scr, Theme(), make_glyphs(utf8)).run()


def main() -> None:
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")
    try:
        curses.wrapper(_main)
    except KeyboardInterrupt:
        pass
