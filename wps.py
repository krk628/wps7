#!/usr/bin/env python3
"""Terminal app for the Digital Loggers Web Power Switch 7 (legacy HTTP API).

Bootstraps its own venv on first run, then re-execs inside it.
"""
from __future__ import annotations

import os
import sys
import subprocess
import venv
from pathlib import Path

REQS = ["requests>=2.31", "textual>=0.60", "beautifulsoup4>=4.12"]
HERE = Path(__file__).resolve().parent
VENV_DIR = HERE / ".venv"


def _venv_python() -> Path:
    if sys.platform == "win32":
        return VENV_DIR / "Scripts" / "python.exe"
    return VENV_DIR / "bin" / "python"


def _bootstrap() -> None:
    py = _venv_python()
    if Path(sys.executable).resolve() == py.resolve():
        return  # already in venv
    if not py.exists():
        print(f"[wps] creating venv at {VENV_DIR} ...", file=sys.stderr)
        venv.create(VENV_DIR, with_pip=True, clear=False)
        print(f"[wps] installing dependencies ...", file=sys.stderr)
        subprocess.check_call(
            [str(py), "-m", "pip", "install", "--quiet",
             "--disable-pip-version-check", *REQS]
        )
    # os.execv is unreliable on Windows (stdio handles don't always
    # propagate to the replacement process), so spawn-and-wait instead.
    proc = subprocess.run([str(py), str(Path(__file__).resolve()), *sys.argv[1:]])
    sys.exit(proc.returncode)


_bootstrap()

# ---------------------------------------------------------------------------
# Real program (runs inside the venv)
# ---------------------------------------------------------------------------
import argparse
import getpass
import json
import re
from dataclasses import dataclass
from typing import Optional

import requests
from requests.auth import HTTPBasicAuth, HTTPDigestAuth
from bs4 import BeautifulSoup


ACTIONS = {"ON": "ON", "OFF": "OFF", "CYCLE": "CCL"}


def _normalize_host(host: str) -> str:
    return host.strip().strip("/")


@dataclass
class Plug:
    number: int  # 1-8
    label: str
    state: str  # "ON" / "OFF" / "?"


@dataclass
class ControllerSnapshot:
    host: str
    reachable: bool
    status: str  # human readable
    plugs: list[Plug]


class WPSClient:
    def __init__(self, host: str, user: str, password: str, timeout: float = 8.0):
        self.host = _normalize_host(host)
        self.user = user
        self.password = password
        self.timeout = timeout
        self.session = requests.Session()
        # Try basic first; if a request 401s, swap to digest and retry.
        self._auth_kind = "basic"

    # ---- low-level -------------------------------------------------------
    def _auth(self):
        if self._auth_kind == "basic":
            return HTTPBasicAuth(self.user, self.password)
        return HTTPDigestAuth(self.user, self.password)

    def _url(self, path: str) -> str:
        return f"http://{self.host}{path}"

    def _get(self, path: str) -> requests.Response:
        url = self._url(path)
        r = self.session.get(url, auth=self._auth(), timeout=self.timeout)
        if r.status_code == 401 and self._auth_kind == "basic":
            self._auth_kind = "digest"
            r = self.session.get(url, auth=self._auth(), timeout=self.timeout)
        r.raise_for_status()
        return r

    # ---- high-level ------------------------------------------------------
    def fetch_snapshot(self) -> ControllerSnapshot:
        try:
            r = self._get("/index.htm")
        except requests.RequestException as e:
            return ControllerSnapshot(self.host, False, f"unreachable: {e}", [])
        plugs = parse_index_html(r.text)
        if not plugs:
            return ControllerSnapshot(
                self.host, True, "online (could not parse outlets)", []
            )
        return ControllerSnapshot(self.host, True, "online", plugs)

    def control(self, plug_number: int, action: str) -> None:
        code = ACTIONS[action.upper()]
        # Legacy: /outlet?N=ON|OFF|CCL
        self._get(f"/outlet?{plug_number}={code}")


# ---------------------------------------------------------------------------
# HTML parsing
# ---------------------------------------------------------------------------
_OUTLET_HREF_RE = re.compile(r"outlet\?(\d+)=", re.IGNORECASE)


def parse_index_html(html: str) -> list[Plug]:
    """Parse the WPS /index.htm page into a list of Plug entries.

    The legacy DLI page renders an "Individual Control" table whose rows look
    roughly like:

        <tr ...>
          <td>1</td>            # outlet number
          <td>My Server</td>    # label
          <td><font color=red><b>OFF</b></font></td>  # state
          <td>...switch ON / OFF / CYCLE links...</td>
        </tr>
    """
    soup = BeautifulSoup(html, "html.parser")
    plugs: dict[int, Plug] = {}

    for row in soup.find_all("tr"):
        cells = row.find_all(["td", "th"])
        if len(cells) < 3:
            continue
        # Find the outlet number: a leading 1-8 in the first cell, AND the row
        # should reference outlet?N= somewhere (control links).
        first_text = cells[0].get_text(strip=True)
        if not first_text.isdigit():
            continue
        n = int(first_text)
        if not (1 <= n <= 8):
            continue
        row_html = str(row)
        if not _OUTLET_HREF_RE.search(row_html):
            # Not a control row (could be a header repeating numbers)
            continue
        label = cells[1].get_text(strip=True)
        state_text = cells[2].get_text(" ", strip=True).upper()
        if "ON" in state_text and "OFF" not in state_text:
            state = "ON"
        elif "OFF" in state_text:
            state = "OFF"
        else:
            state = "?"
        plugs[n] = Plug(number=n, label=label, state=state)

    return [plugs[i] for i in sorted(plugs)]


# ---------------------------------------------------------------------------
# Plug resolution
# ---------------------------------------------------------------------------
class PlugLookupError(Exception):
    pass


def resolve_plug(spec: str, plugs: list[Plug]) -> Plug:
    """Resolve a CLI plug spec (number or exact label) to a Plug.

    - If `spec` is digits, must be 1..8 and present in `plugs`.
    - Otherwise: case-insensitive exact match against labels. Ambiguity is an
      error.
    """
    spec = spec.strip()
    if spec.isdigit():
        n = int(spec)
        for p in plugs:
            if p.number == n:
                return p
        raise PlugLookupError(f"no such plug number: {n}")

    matches = [p for p in plugs if p.label.casefold() == spec.casefold()]
    if not matches:
        raise PlugLookupError(f"no plug with label {spec!r}")
    if len(matches) > 1:
        nums = ", ".join(str(p.number) for p in matches)
        raise PlugLookupError(
            f"plug label {spec!r} is ambiguous (matches plugs {nums})"
        )
    return matches[0]


# ---------------------------------------------------------------------------
# Config (env + args + interactive prompt)
# ---------------------------------------------------------------------------
@dataclass
class Config:
    host: str
    user: str
    password: str


def gather_config(args, *, interactive: bool) -> Config:
    host = args.host or os.environ.get("WPS_HOST")
    user = args.user or os.environ.get("WPS_USER")
    password = args.password or os.environ.get("WPS_PASSWORD")

    missing = [n for n, v in (("host", host), ("user", user), ("password", password)) if not v]
    if missing and not interactive:
        sys.exit(
            f"error: missing required setting(s): {', '.join(missing)} "
            "(set via --host/--user/--password or WPS_HOST/WPS_USER/WPS_PASSWORD)"
        )
    if not host:
        host = input("Controller host/IP: ").strip()
    if not user:
        user = input("Username: ").strip()
    if not password:
        password = getpass.getpass("Password: ")
    return Config(host=host, user=user, password=password)


# ---------------------------------------------------------------------------
# Batch mode
# ---------------------------------------------------------------------------
def _emit_json(payload: dict) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def cmd_status(client: WPSClient, *, as_json: bool = False) -> int:
    snap = client.fetch_snapshot()
    if as_json:
        _emit_json({
            "host": snap.host,
            "reachable": snap.reachable,
            "status": snap.status,
            "plugs": [
                {"number": p.number, "label": p.label, "state": p.state}
                for p in snap.plugs
            ],
        })
        return 0 if snap.reachable else 1
    print(f"Controller: {snap.host}")
    print(f"Status:     {snap.status}")
    if not snap.plugs:
        return 0 if snap.reachable else 1
    width = max((len(p.label) for p in snap.plugs), default=5)
    print()
    print(f"  {'#':>2}  {'Label':<{width}}  State")
    print(f"  {'-'*2}  {'-'*width}  -----")
    for p in snap.plugs:
        print(f"  {p.number:>2}  {p.label:<{width}}  {p.state}")
    return 0


def cmd_action(client: WPSClient, action: str, plug_spec: str, *, as_json: bool = False) -> int:
    def fail(message: str, **extra) -> int:
        if as_json:
            _emit_json({"ok": False, "action": action.upper(), "error": message, **extra})
        else:
            print(f"error: {message}", file=sys.stderr)
        return 2

    snap = client.fetch_snapshot()
    if not snap.reachable:
        return fail(f"controller {snap.host} {snap.status}", host=snap.host)
    if not snap.plugs:
        return fail("could not enumerate plugs from controller", host=snap.host)
    try:
        plug = resolve_plug(plug_spec, snap.plugs)
    except PlugLookupError as e:
        return fail(str(e), host=snap.host, plug_spec=plug_spec)

    act = action.upper()
    if act in ("ON", "OFF") and plug.state == act:
        msg = f"plug {plug.number} ({plug.label}) is already {act}; nothing to do"
        if as_json:
            _emit_json({
                "ok": True,
                "noop": True,
                "warning": msg,
                "host": snap.host,
                "action": act,
                "plug": {"number": plug.number, "label": plug.label, "state": plug.state},
            })
        else:
            print(f"warning: {msg}", file=sys.stderr)
        return 0

    client.control(plug.number, action)
    if as_json:
        _emit_json({
            "ok": True,
            "noop": False,
            "host": snap.host,
            "action": act,
            "plug": {"number": plug.number, "label": plug.label},
        })
    else:
        print(f"{act} -> plug {plug.number} ({plug.label})")
    return 0


# ---------------------------------------------------------------------------
# Interactive mode (Textual)
# ---------------------------------------------------------------------------
def run_interactive(client: WPSClient) -> int:
    from textual.app import App, ComposeResult
    from textual.containers import Horizontal, Vertical
    from textual.widgets import (
        DataTable,
        Footer,
        Header,
        Static,
        Button,
    )
    from textual.binding import Binding

    class WPSApp(App):
        CSS = """
        Screen { layout: vertical; }
        #info { padding: 1 2; height: auto; background: $boost; }
        #table-wrap { height: 1fr; padding: 0 2; }
        DataTable { height: 1fr; }
        #buttons { height: auto; padding: 1 2; }
        Button { margin-right: 2; }
        #msg { height: auto; padding: 0 2; color: $accent; }
        """
        BINDINGS = [
            Binding("r", "refresh", "Refresh"),
            Binding("o", "act_on", "ON"),
            Binding("f", "act_off", "OFF"),
            Binding("c", "act_cycle", "Cycle"),
            Binding("q", "quit", "Quit"),
        ]

        def __init__(self, client: WPSClient):
            super().__init__()
            self.client = client
            self.snapshot: Optional[ControllerSnapshot] = None

        def compose(self) -> ComposeResult:
            yield Header(show_clock=False)
            yield Static("", id="info")
            with Vertical(id="table-wrap"):
                yield DataTable(id="plugs", cursor_type="row", zebra_stripes=True)
            with Horizontal(id="buttons"):
                yield Button("ON [o]", id="on", variant="success")
                yield Button("OFF [f]", id="off", variant="error")
                yield Button("Cycle [c]", id="cycle", variant="warning")
                yield Button("Refresh [r]", id="refresh")
                yield Button("Quit [q]", id="quit")
            yield Static("", id="msg")
            yield Footer()

        def on_mount(self) -> None:
            self.title = "Digital Loggers WPS"
            t = self.query_one(DataTable)
            t.add_columns("#", "Label", "State")
            self.action_refresh()

        # -- helpers --
        def _set_msg(self, text: str) -> None:
            self.query_one("#msg", Static).update(text)

        def _refresh_table(self) -> None:
            t = self.query_one(DataTable)
            t.clear()
            if self.snapshot:
                for p in self.snapshot.plugs:
                    t.add_row(str(p.number), p.label, p.state, key=str(p.number))
            info = self.query_one("#info", Static)
            if self.snapshot:
                info.update(
                    f"Controller: [b]{self.snapshot.host}[/b]    "
                    f"Status: [b]{self.snapshot.status}[/b]"
                )
            else:
                info.update("Controller: ? (loading)")

        def _selected_plug(self) -> Optional[Plug]:
            t = self.query_one(DataTable)
            if not self.snapshot or not self.snapshot.plugs:
                return None
            try:
                row_key = t.coordinate_to_cell_key(t.cursor_coordinate).row_key.value
                n = int(row_key)
            except Exception:
                return None
            for p in self.snapshot.plugs:
                if p.number == n:
                    return p
            return None

        # -- actions --
        def action_refresh(self) -> None:
            try:
                self.snapshot = self.client.fetch_snapshot()
                self._set_msg("Refreshed.")
            except Exception as e:
                self._set_msg(f"[red]refresh failed: {e}[/red]")
            self._refresh_table()

        def _do_action(self, action: str) -> None:
            plug = self._selected_plug()
            if plug is None:
                self._set_msg("[yellow]no plug selected[/yellow]")
                return
            try:
                self.client.control(plug.number, action)
                self._set_msg(f"{action} -> plug {plug.number} ({plug.label})")
            except Exception as e:
                self._set_msg(f"[red]{action} failed on plug {plug.number}: {e}[/red]")
            self.action_refresh()

        def action_act_on(self) -> None:    self._do_action("ON")
        def action_act_off(self) -> None:   self._do_action("OFF")
        def action_act_cycle(self) -> None: self._do_action("CYCLE")

        def on_button_pressed(self, event: Button.Pressed) -> None:
            bid = event.button.id
            if bid == "refresh": self.action_refresh()
            elif bid == "on":    self.action_act_on()
            elif bid == "off":   self.action_act_off()
            elif bid == "cycle": self.action_act_cycle()
            elif bid == "quit":  self.exit()

    WPSApp(client).run()
    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="wps",
        description="Control a Digital Loggers Web Power Switch 7 (legacy HTTP API).",
    )
    p.add_argument(
        "-H", "--host",
        help="Controller hostname or IP, e.g. powerstrip.example.com "
             "(env: WPS_HOST). Do not include a scheme; the controller is "
             "HTTP only.",
    )
    p.add_argument("-u", "--user", help="Username (env: WPS_USER)")
    p.add_argument("-p", "--password", help="Password (env: WPS_PASSWORD)")
    p.add_argument(
        "-j", "--json", dest="json_output", action="store_true",
        help="Emit batch-mode output as JSON (ignored in interactive mode).",
    )

    sub = p.add_subparsers(dest="action")

    sub.add_parser("status", help="Show controller status and all plug states")

    for verb in ("on", "off", "cycle"):
        sp = sub.add_parser(verb, help=f"Power {verb} a plug")
        sp.add_argument("plug", help="Plug number (1-8) or exact plug label")

    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    interactive = args.action is None
    cfg = gather_config(args, interactive=interactive)
    client = WPSClient(cfg.host, cfg.user, cfg.password)

    if interactive:
        return run_interactive(client)
    if args.action == "status":
        return cmd_status(client, as_json=args.json_output)
    if args.action in ("on", "off", "cycle"):
        return cmd_action(client, args.action, args.plug, as_json=args.json_output)
    parser.error(f"unknown action: {args.action}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
