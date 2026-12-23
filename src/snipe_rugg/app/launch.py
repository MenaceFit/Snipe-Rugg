"""Starting the window, or showing again the one already there."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import webbrowser
from collections.abc import Callable, Mapping
from pathlib import Path

import httpx
from aiohttp import web

from snipe_rugg.app.control import Control
from snipe_rugg.app.server import HOST, KEY_HEADER, build
from snipe_rugg.radar.service import Radar

__all__ = ["NOTE", "find_running", "open_window", "serve", "window_command"]

NOTE = "snipe_rugg_app.json"
"""Where the running program says how to reach it."""
_PORT = 8747
_BROWSERS = ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe")


async def find_running(folder: Path) -> str | None:
    """The address of the window already served from this folder: two radars there
    would send everything twice."""
    try:
        note = json.loads((folder / NOTE).read_text(encoding="utf-8"))
        address, headers = f"http://{HOST}:{int(note['port'])}/", {KEY_HEADER: str(note["key"])}
        async with httpx.AsyncClient(trust_env=False, timeout=3) as client:  # never through a proxy
            answer = await client.get(f"{address}api/ping", headers=headers)
        return address if answer.is_success and answer.json()["program"] == "snipe-rugg" else None
    except (OSError, ValueError, KeyError, TypeError, httpx.HTTPError):
        return None


async def serve(radar: Radar, folder: Path, opened: Callable[[str], object], *, port: int = _PORT) -> None:
    """Until somebody quits from the page, or cancels."""
    control = Control(radar, env_file=folder / ".env")
    runner = web.AppRunner(build(control), access_log=None)
    await runner.setup()
    note = folder / NOTE
    try:
        listening = _listen(port)
        await web.SockSite(runner, listening).start()
        number = listening.getsockname()[1]
        note.touch(mode=0o600)
        note.write_text(json.dumps({"port": number, "key": control.key}), encoding="utf-8")
        opened(f"http://{HOST}:{number}/")
        await control.quitting.wait()
    finally:
        note.unlink(missing_ok=True)
        await control.close()
        await runner.cleanup()


def _listen(port: int) -> socket.socket:
    """The usual port, or any other when something else has it."""
    for number in (port, 0):
        listening = socket.socket()
        try:
            if sys.platform == "win32":  # there, two programs could share a port otherwise
                listening.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listening.bind((HOST, number))
        except OSError:
            listening.close()
            if not number:
                raise
        else:
            return listening
    raise AssertionError


def window_command(address: str, environment: Mapping[str, str]) -> list[str] | None:
    """How to show the page as a window of its own. Edge comes with Windows."""
    for browser in _BROWSERS:
        for root in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            if root in environment and (program := Path(environment[root], browser)).exists():
                return [str(program), f"--app={address}"]
    return None


def open_window(address: str) -> None:
    command = window_command(address, os.environ) if sys.platform == "win32" else None
    try:
        if command:
            subprocess.Popen(command)
            return
    except OSError:
        pass
    webbrowser.open(address)
