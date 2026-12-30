# docker-tui

A terminal UI for Docker using only the Python standard library:
`curses` for the interface and `http.client` speaking the Docker Engine API
directly over the Unix socket. No third-party packages.

- Tabbed tables with coloured state dots, scrollbars and a highlighted selection
- **Details panel** for the selected item; running containers get live CPU and
  memory bars with sparklines, network rates and PID count
- Centred confirm dialog, toast notifications, two-column help overlay
- Log and JSON viewer with syntax highlighting, search and wrap
- 256-colour theme that degrades to 8 colours / monochrome and ASCII glyphs

## Run

```bash
python3 -m docker_tui
# or install the `docker-tui` command:
pip install --user .
```

Connects via `DOCKER_HOST` (`unix://…` or `tcp://…`), defaulting to
`/var/run/docker.sock`. Works with Podman's socket too:
`DOCKER_HOST=unix:///run/user/$UID/podman/podman.sock python3 -m docker_tui`.
TLS (`DOCKER_TLS_VERIFY`) is not supported.

## Keys

| Key | Action |
| --- | --- |
| `1`–`4`, `tab`, `←`/`→` | Containers / Images / Volumes / Networks |
| `↑`/`↓`, `j`/`k`, `pgup`/`pgdn`, `g`/`G` | Move selection |
| `/` | Filter rows (`enter` keeps, `esc` clears) |
| `enter`, `i` | Inspect (JSON pager) |
| `d` | Delete (asks `[y/N]`) |
| `ctrl+r` | Refresh now (auto-refresh every 2s) |
| `v` | Toggle the details panel |
| `?` | Help |
| `q` | Quit / back |

**Containers:** `s` start, `x` stop, `r` restart, `p` pause/unpause, `l` follow
logs, `e` shell (bash, falls back to sh; needs the `docker` CLI), `t` CPU/memory,
`a` toggle all/running.

**Images / Volumes:** `P` prune (dangling images / unused anonymous volumes).

**Pager** (logs, inspect, help): scroll with arrows/`pgup`/`pgdn`/`g`/`G`,
`/` search, `n` next match, `w` wrap; in logs `f` toggles follow, `c` clears.
