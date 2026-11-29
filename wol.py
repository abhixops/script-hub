#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["textual>=0.80"]
# ///
"""Wake-on-LAN TUI: enter IP + MAC, send a magic packet, keep a list of devices."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, DataTable, Footer, Header, Input, Label, RichLog

DATA_FILE = Path(__file__).resolve().parent / "devices.json"
MAC_RE = re.compile(r"^[0-9a-fA-F]{12}$")


# ---------------------------------------------------------------- core logic

def normalize_mac(raw: str) -> str | None:
    hexes = re.sub(r"[^0-9a-fA-F]", "", raw)
    if not MAC_RE.match(hexes) or len(re.sub(r"[0-9a-fA-F:\-. ]", "", raw)) > 0:
        return None
    return ":".join(hexes[i : i + 2] for i in range(0, 12, 2)).lower()


def valid_ip(raw: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(raw.strip()), ipaddress.IPv4Address)
    except ValueError:
        return False


def send_magic_packet(mac: str, ip: str, port: int = 9) -> list[str]:
    """Send to the /24 broadcast, global broadcast and the host itself."""
    packet = b"\xff" * 6 + bytes.fromhex(mac.replace(":", "")) * 16
    subnet_bcast = str(ipaddress.ip_network(f"{ip}/24", strict=False).broadcast_address)
    targets = [subnet_bcast, "255.255.255.255", ip]
    sent = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for dst in targets:
            try:
                s.sendto(packet, (dst, port))
                sent.append(dst)
            except OSError:
                pass
    return sent


async def ping(ip: str) -> bool:
    timeout = ["-W", "1000"] if sys.platform == "darwin" else ["-W", "1"]
    proc = await asyncio.create_subprocess_exec(
        "ping", "-c", "1", *timeout, ip,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    return await proc.wait() == 0


@dataclass
class Device:
    name: str
    ip: str
    mac: str
    port: int = 9


def load_devices() -> list[Device]:
    if not DATA_FILE.exists():
        return []
    try:
        return [Device(**d) for d in json.loads(DATA_FILE.read_text())]
    except (json.JSONDecodeError, TypeError):
        return []


def save_devices(devices: list[Device]) -> None:
    DATA_FILE.write_text(json.dumps([asdict(d) for d in devices], indent=2))


# ---------------------------------------------------------------------- TUI

class WolApp(App):
    TITLE = "⚡ Wake-on-LAN"
    SUB_TITLE = "wake your machines from the terminal"

    CSS = """
    Screen { background: $surface; }

    #main { height: 1fr; padding: 1 2 0 2; }

    #form {
        width: 46;
        border: round $accent;
        border-title-color: $accent;
        border-title-style: bold;
        padding: 0 2;
        margin-right: 2;
    }
    #form Label { color: $text-muted; }
    #form { scrollbar-size-vertical: 1; }
    #row1, #row1 Vertical { height: auto; }
    #port-col { width: 10; margin-left: 1; }
    #form Input.-invalid { border: tall $error; }
    #buttons { height: auto; margin-top: 1; }
    #buttons Button { width: 1fr; margin: 0 1 0 0; }

    #devices-box {
        border: round $primary;
        border-title-color: $primary;
        border-title-style: bold;
        padding: 0 1;
    }
    DataTable { height: 1fr; background: transparent; }

    #log {
        height: 8;
        border: round $secondary;
        border-title-color: $secondary;
        border-title-style: bold;
        margin: 0 2 1 2;
        padding: 0 1;
        background: transparent;
    }
    """

    BINDINGS = [
        Binding("ctrl+w", "wake_form", "Wake (form)", priority=True),
        Binding("w", "wake_selected", "Wake selected"),
        Binding("d", "delete_selected", "Delete"),
        Binding("r", "refresh_status", "Refresh status"),
        Binding("ctrl+n", "clear_form", "New", priority=True),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.devices = load_devices()
        self.status: dict[str, str] = {}

    # ---- layout
    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal(id="main"):
            with VerticalScroll(id="form"):
                with Horizontal(id="row1"):
                    with Vertical():
                        yield Label("Name (optional)")
                        yield Input(placeholder="e.g. desktop", id="name")
                    with Vertical(id="port-col"):
                        yield Label("Port")
                        yield Input(value="9", id="port", type="integer")
                yield Label("IP address")
                yield Input(placeholder="192.168.1.250", id="ip")
                yield Label("MAC address")
                yield Input(placeholder="1c:69:7a:a1:2e:d0", id="mac")
                with Horizontal(id="buttons"):
                    yield Button("⚡ Wake", id="wake", variant="success")
                    yield Button("💾 Save", id="save", variant="primary")
            with Vertical(id="devices-box"):
                yield DataTable(id="table", cursor_type="row", zebra_stripes=True)
        yield RichLog(id="log", markup=True, wrap=True)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#form").border_title = "New / Edit device"
        self.query_one("#devices-box").border_title = "Saved devices"
        self.query_one("#log").border_title = "Activity"
        table = self.query_one(DataTable)
        table.add_columns("", "Name", "IP", "MAC", "Port")
        self.refresh_table()
        self.log_msg(f"[dim]Devices file:[/] {DATA_FILE}")
        self.action_refresh_status()
        self.query_one("#ip" if not self.devices else DataTable).focus()

    # ---- helpers
    def log_msg(self, msg: str) -> None:
        self.query_one(RichLog).write(f"[dim]{time.strftime('%H:%M:%S')}[/]  {msg}")

    def status_icon(self, ip: str) -> Text:
        icon, style = {"up": ("●", "bold green"), "down": ("●", "bold red"),
                       "waking": ("◌", "bold yellow")}.get(self.status.get(ip, ""), ("○", "dim"))
        return Text(icon, style=style)

    def refresh_table(self) -> None:
        table = self.query_one(DataTable)
        cursor = table.cursor_row
        table.clear()
        for d in self.devices:
            table.add_row(self.status_icon(d.ip), d.name or "—", d.ip, d.mac, str(d.port), key=d.mac)
        if self.devices:
            table.move_cursor(row=min(cursor, len(self.devices) - 1))
        self.query_one("#devices-box").border_subtitle = f"{len(self.devices)} device(s)"

    def read_form(self) -> Device | None:
        name = self.query_one("#name", Input).value.strip()
        ip_in, mac_in, port_in = (self.query_one(f"#{i}", Input) for i in ("ip", "mac", "port"))
        ok = True
        mac = normalize_mac(mac_in.value)
        for widget, good in ((ip_in, valid_ip(ip_in.value)), (mac_in, mac is not None)):
            widget.set_class(not good, "-invalid")
            ok &= good
        try:
            port = int(port_in.value or 9)
            assert 0 < port < 65536
            port_in.remove_class("-invalid")
        except (ValueError, AssertionError):
            port_in.add_class("-invalid")
            ok = False
        if not ok:
            self.log_msg("[red]✗ Please fix the highlighted fields.[/]")
            self.bell()
            return None
        return Device(name, ip_in.value.strip(), mac, port)

    def selected(self) -> Device | None:
        table = self.query_one(DataTable)
        if not self.devices or table.cursor_row < 0:
            return None
        return self.devices[table.cursor_row]

    # ---- actions
    def wake(self, dev: Device) -> None:
        try:
            targets = send_magic_packet(dev.mac, dev.ip, dev.port)
        except OSError as e:
            self.log_msg(f"[red]✗ Failed to send: {e}[/]")
            return
        label = dev.name or dev.ip
        self.log_msg(f"[yellow]⚡ Magic packet → {label}[/] [dim]({dev.mac} via {', '.join(targets)}:{dev.port})[/]")
        self.notify(f"Magic packet sent to {label}", title="Wake-on-LAN")
        self.watch_until_up(dev)

    @work(group="watch")
    async def watch_until_up(self, dev: Device) -> None:
        label = dev.name or dev.ip
        self.status[dev.ip] = "waking"
        self.refresh_table()
        start = time.monotonic()
        while time.monotonic() - start < 90:
            if await ping(dev.ip):
                self.status[dev.ip] = "up"
                self.refresh_table()
                self.log_msg(f"[green]✓ {label} is up[/] [dim](after {time.monotonic() - start:.0f}s)[/]")
                self.notify(f"{label} is online", title="✓ Awake")
                return
            await asyncio.sleep(2)
        self.status[dev.ip] = "down"
        self.refresh_table()
        self.log_msg(f"[red]✗ {label} did not respond within 90s[/]")

    def action_wake_form(self) -> None:
        if dev := self.read_form():
            self.wake(dev)

    def action_wake_selected(self) -> None:
        if dev := self.selected():
            self.wake(dev)

    def action_delete_selected(self) -> None:
        if dev := self.selected():
            self.devices.remove(dev)
            save_devices(self.devices)
            self.refresh_table()
            self.log_msg(f"[dim]🗑  Removed {dev.name or dev.ip}[/]")

    def action_clear_form(self) -> None:
        for i in ("name", "ip", "mac"):
            self.query_one(f"#{i}", Input).value = ""
        self.query_one("#port", Input).value = "9"
        self.query_one("#ip", Input).focus()

    @work(group="refresh", exclusive=True)
    async def action_refresh_status(self) -> None:
        if not self.devices:
            return
        results = await asyncio.gather(*(ping(d.ip) for d in self.devices))
        for d, up in zip(self.devices, results):
            if self.status.get(d.ip) != "waking":
                self.status[d.ip] = "up" if up else "down"
        self.refresh_table()

    # ---- events
    @on(Button.Pressed, "#wake")
    def on_wake_pressed(self) -> None:
        self.action_wake_form()

    @on(Button.Pressed, "#save")
    def on_save_pressed(self) -> None:
        dev = self.read_form()
        if not dev:
            return
        existing = next((i for i, d in enumerate(self.devices) if d.mac == dev.mac), None)
        if existing is not None:
            self.devices[existing] = dev
            self.log_msg(f"[cyan]💾 Updated {dev.name or dev.ip}[/]")
        else:
            self.devices.append(dev)
            self.log_msg(f"[cyan]💾 Saved {dev.name or dev.ip}[/]")
        save_devices(self.devices)
        self.refresh_table()
        self.action_refresh_status()

    @on(Input.Submitted)
    def on_input_submitted(self) -> None:
        self.action_wake_form()

    @on(DataTable.RowHighlighted)
    def on_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if dev := self.selected():
            self.query_one("#name", Input).value = dev.name
            self.query_one("#ip", Input).value = dev.ip
            self.query_one("#mac", Input).value = dev.mac
            self.query_one("#port", Input).value = str(dev.port)

    @on(DataTable.RowSelected)
    def on_row_selected(self) -> None:
        self.action_wake_selected()


if __name__ == "__main__":
    WolApp().run()
