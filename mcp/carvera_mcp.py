#!/usr/bin/env python3
"""Carvera Control MCP server.

Thin FastMCP relay over the Carvera Control HTTP API (http://127.0.0.1:${CARVERA_PORT:-17916}).
The server owns the one TCP connection to the machine; the user's web UI and this MCP share it,
and every action lands in one activity log (source "ui" vs "mcp").

Every tool declares all four MCP hints (readOnlyHint, destructiveHint, idempotentHint, openWorldHint),
classified from what its handler does, and its description opens with its side effect.
openWorldHint is false for tools whose only reach is the local Carvera Control server and the one
machine it is connected to; it is true for tools that reach past that (the LAN, another host, a browser).

Run:       python3 mcp/carvera_mcp.py
Register:  claude mcp add carvera --scope user -- python3 "<abs>/mcp/carvera_mcp.py"
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

PORT = int(os.environ.get("CARVERA_PORT", "17916"))
BASE = os.environ.get("CARVERA_URL", f"http://127.0.0.1:{PORT}")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

mcp = FastMCP(
    "carvera",
    instructions=(
        "Carvera Control drives the user's Makera Carvera CNC (Wi-Fi, Smoothie-based firmware). "
        "The user does fine positioning (finding edges / indexing points) in the web UI; you help plan "
        "and do the math, and act on the machine when asked. Start with machine_status and get_activity "
        "(what the user just did in the UI) and list_points (their saved indexing points). "
        "SAFETY: only move the machine when the user asked for that motion; say what you will send "
        "before you send it; prefer feed moves near the work; never start the spindle unless asked. "
        "SITE RULES (the reference setup's; the user's own are in site-rules.txt at the project root): "
        "(1) DOWELS: the tool must NEVER travel below Z0, the spoilboard top "
        "surface, within R5 of the dowels at work X82.5 Y126 and X171 Y37.5 (holes D4.1 for 4 mm dowels; "
        "the spoilboard is 335x225x6.35 PVC, its front-left corner = G54 0,0). This applies to every "
        "program, probe, grid and jog; the "
        "only exception is the spoilboard program that cuts those holes. (2) ANCHOR 1: nothing travels "
        "over the anchor block at any height and no probing there (work X-15..85 x Y-15..0 and "
        "X-15..0 x Y-15..85); never start a tool change while parked over it. Check machine_status "
        "(position, tool) before every motion step. "
        "Coordinates: 'machine' is absolute machine space (X right+, Y away+, Z up+, all <= 0); 'work' is "
        "the active G54. Points store machine X/Y (stable while homing holds) and work Z. "
        "Setting work Z (probe_z with set_zero, or set_work_zero z) resets the tool length offset: the "
        "current tool becomes the length reference and later tools are measured against it at tool change. "
        "T0 is the wireless probe; the ATC measures each tool on the setter at M6. "
        "Read-only tools (machine_status, get_activity, get_messages, list_points, discover) never start "
        "the Carvera Control server; if it is down they say so, and connect (or the user) starts it."
    ),
)

NOT_RUNNING = (
    "Carvera Control is not running at {base}. Start it first: open 'Carvera Control.command', run "
    "`python3 -m carvera_control` in the project folder, or run skill/carvera-ai/bin/carvera-open. "
    "The connect tool also starts it. Read-only tools never start the server."
)


class CarveraError(Exception):
    pass


class ServerDown(CarveraError):
    """Nothing is listening at BASE (connection refused)."""


# ----------------------------------------------------------------------------- server lifecycle
# There are two call paths, and the tool annotations depend on keeping them apart:
#   _read()  READ-ONLY path, used by machine_status, get_activity, get_messages, list_points and discover.
#            It sends GET only and NEVER starts the server. If the server is down, the tool fails with
#            NOT_RUNNING: no process is spawned, no file is created or appended.
#   _call()  MUTATING path, used by every tool that changes machine, offset, point, connection or desktop
#            state. If the server is down, _call() starts it once with _start_server() and retries.
# Starting the server is a local process side effect only. It does not connect to or move the machine.

def _start_server() -> None:
    """Start the local Carvera Control server (`python -m carvera_control`, no --connect) and wait until it
    answers. Side effects: spawns a local process, creates data/ and appends to data/server.log. Only the
    mutating path (_call) reaches this. Read-only tools go through _read, which never calls it."""
    os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
    log = open(os.path.join(ROOT, "data", "server.log"), "a")
    subprocess.Popen([sys.executable, "-m", "carvera_control"], cwd=ROOT, stdout=log, stderr=log,
                     stdin=subprocess.DEVNULL, start_new_session=True)
    for _ in range(50):
        time.sleep(0.1)
        try:
            urllib.request.urlopen(BASE + "/api/status", timeout=1).read()
            return
        except Exception:  # noqa: BLE001
            continue
    raise CarveraError(f"started the Carvera Control server but it is not answering at {BASE}")


def _request(method: str, path: str, body: dict | None = None, query: dict | None = None,
             timeout: float = 900) -> Any:
    """One HTTP exchange with the server. Raises ServerDown when nothing listens at BASE."""
    url = BASE + path
    if query:
        url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", "X-Source": "mcp"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            out = json.loads(e.read() or b"{}")
        except ValueError:
            out = {}
        if e.code == 422 and "state" in out:   # a job that ran and failed: return the full record
            return out
        raise CarveraError(out.get("error") or f"HTTP {e.code}") from None
    except urllib.error.URLError as e:
        if isinstance(e.reason, ConnectionRefusedError):
            raise ServerDown(NOT_RUNNING.format(base=BASE)) from None
        raise CarveraError(f"Carvera Control server unreachable at {BASE}: {e.reason}") from None


def _read(path: str, query: dict | None = None, timeout: float = 900) -> Any:
    """READ-ONLY path: GET, and never start the server (see the lifecycle note above)."""
    return _request("GET", path, query=query, timeout=timeout)


def _call(method: str, path: str, body: dict | None = None, query: dict | None = None,
          timeout: float = 900) -> Any:
    """MUTATING path: if the server is down, start it once (_start_server) and retry."""
    try:
        return _request(method, path, body, query, timeout)
    except ServerDown:
        _start_server()
        return _request(method, path, body, query, timeout)


def _job(path: str, body: dict) -> dict:
    out = _call("POST", path, body, {"wait": 1})
    return {k: out.get(k) for k in ("kind", "state", "result", "error", "messages") if k in out}


def _brief(s: dict) -> dict:
    st = s.get("status") or {}
    return {
        "connected": s.get("connected"), "machine": f"{s.get('info', {}).get('name', '')} {s.get('host')}".strip(),
        "firmware": s.get("info", {}).get("version"), "state": st.get("state"),
        "machine_pos": st.get("mpos"), "work_pos": st.get("wpos"),
        "tool": s.get("tool_name"), "tlo": st.get("tlo"), "probe_battery_v": st.get("probe_v"),
        "spindle_rpm": st.get("spindle_rpm"), "vacuum": s.get("vacuum"),
        "G54": (s.get("offsets") or {}).get("G54"),
        "last_probe": (s.get("offsets") or {}).get("PRB"), "modal": s.get("modal"),
        "job": s.get("job"), "limits_machine": s.get("limits"), "safe_z_machine": s.get("safe_z_machine"),
    }


# ----------------------------------------------------------------------------- status & connection
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def machine_status() -> dict:
    """Read-only: live machine state as the server last saw it: connection, state, machine/work position,
    tool + TLO, probe battery, spindle, vacuum (on/power/auto + probe_charger; null = unknown), G54,
    last probe result and the current/last job."""
    return _brief(_read("/api/status"))


# openWorld: the host argument (or UDP discovery when none is configured) can reach any machine on the LAN.
# Not destructive: it opens a connection and reads state; force only skips the "another controller" check.
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def connect(host: Annotated[str | None, Field(description="Machine IP; default from config")] = None,
            force: Annotated[bool, Field(description="Connect even if the machine reports another client")] = False) -> dict:
    """Opens the server's TCP connection to the Carvera (no motion; starts the local server if it is down).
    Refuses if CarveraController (or anything else) already holds the machine, unless force."""
    return _brief(_call("POST", "/api/connect", {"host": host, "force": force}))


# Destructive: if a program is playing, the server's run job and kill switch end with the connection
# (the machine keeps cutting from its SD card, unwatched) and connect does not re-attach them.
# Closed world: it only closes the existing connection.
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False))
def disconnect() -> dict:
    """Closes the server's connection to the machine so CarveraController can connect (no motion). A
    program that is playing keeps running from the SD card, but the server's kill switch stops watching it."""
    return _call("POST", "/api/disconnect", {})


# openWorld: listens to UDP broadcasts from any Carvera on the LAN. Passive: binds UDP 3333 and sends nothing.
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def discover(timeout: float = 3.0) -> dict:
    """Read-only: listens passively for Carvera discovery broadcasts on the LAN (UDP 3333) for `timeout`
    seconds and sends nothing. busy=true means a controller is connected to that machine."""
    return _read("/api/discover", query={"timeout": timeout})


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def get_activity(limit: int = 30, since: int = 0) -> dict:
    """Read-only: recent actions from the UI (source 'ui'), this MCP ('mcp') and the system, oldest first.
    Use it to see what the user just did in the UI (jogs, saved points, probes)."""
    return _read("/api/activity", query={"limit": limit, "since": since})


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def get_messages(since: int = 0) -> dict:
    """Read-only: raw text lines the machine printed (ATC progress, probe results, errors)."""
    return _read("/api/messages", query={"since": since})


# ----------------------------------------------------------------------------- motion
# Not idempotent: each call moves the machine again by `distance`.
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False))
def jog(axis: Literal["x", "y", "z"],
        distance: Annotated[float, Field(description="mm, signed. +X right, +Y away, +Z up")],
        feed: Annotated[float | None, Field(description="mm/min (default 1000 XY / 500 Z)")] = None) -> dict:
    """Moves the machine: relative feed move on one axis (G91 G1 ... then G90). Waits until the move is
    finished."""
    return _job("/api/jog", {"axis": axis, "distance": distance, "feed": feed})


# Idempotent: an absolute target; a repeat call is a zero-length move.
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False))
def move_to(x: float | None = None, y: float | None = None, z: float | None = None,
            system: Literal["work", "machine"] = "work",
            feed: Annotated[float | None, Field(description="XY feed mm/min")] = None,
            z_feed: Annotated[float | None, Field(description="Z feed mm/min")] = None,
            rapid: bool = False) -> dict:
    """Moves the machine: absolute move. Z goes first when rising and last when descending. Targets are
    checked against machine travel."""
    return _job("/api/move", {"x": x, "y": y, "z": z, "system": system, "feed": feed,
                              "z_feed": z_feed, "rapid": rapid})


# Not idempotent: every call runs the homing cycle again (travel to the switches and back).
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False))
def home() -> dict:
    """Moves the machine: homes all axes ($H). Ends at machine -1, -1, -1. Offsets and TLO survive homing."""
    return _job("/api/home", {})


# Not idempotent: with remeasure, a repeat call runs the ATC measuring cycle again.
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False))
def tool_change(tool: Annotated[int, Field(description="0 = probe, 1-6 = rack tools, -1 = empty")],
                remeasure: bool = False) -> dict:
    """Moves the machine and changes the tool length offset: ATC tool change (M6T<n>); the new tool is
    measured on the setter against the current length reference. Returns the new TLO and setter Z. When
    the probe (T0) is the tool being put away, it is stowed with a deeper plunge (probe_stow_extra_mm,
    default 2 mm lower than the firmware's drop) so it seats on its charger; the result then carries
    'stow' with the in-spindle probe voltage to compare against the docked reading."""
    return _job("/api/tool", {"tool": tool, "remeasure": remeasure})


# Not idempotent: every call drives down to the surface again.
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False))
def probe_z(max_distance: Annotated[float, Field(description="max downward travel, mm")] = 30.0,
            lift: Annotated[float, Field(description="lift after the touch, mm")] = 5.0,
            set_zero: Annotated[bool, Field(description="set work Z0 on the surface")] = True) -> dict:
    """Moves the machine, and with set_zero (the default) changes the work Z offset and resets the TLO.
    Probes straight down here with the wireless probe (T0): fast G38.3 at 300 mm/min, back off 2 mm,
    slow re-touch at 60 mm/min, lift. With set_zero, work Z0 is set on the surface via G10 L20
    (verified; repeated once if the firmware's TLO reset leaves the readout off)."""
    return _job("/api/probe/z", {"max_distance": max_distance, "lift": lift, "set_zero": set_zero})


# Destructive: overwrites the G54 offset (and, for Z, the TLO reference). No motion.
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False))
def set_work_zero(x: float | None = None, y: float | None = None, z: float | None = None) -> dict:
    """Changes the work offset (no motion): rewrites G54 (G10 L20 P0) so the CURRENT position becomes
    these work coordinates. E.g. z=5 means 'the tool tip is 5 mm above work zero'. Setting Z also resets
    the TLO (the current tool becomes the length reference)."""
    vals = {k: v for k, v in (("x", x), ("y", y), ("z", z)) if v is not None}
    return _job("/api/zero", {"values": vals})


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False))
def send_gcode(lines: Annotated[list[str], Field(description="G-code lines, sent in order")],
               allow_spindle: bool = False) -> dict:
    """Sends raw G-code to the machine, which can move it and change offsets or modal state (waits for
    motion to finish; restores G90 if G91 was used). Tool changes are refused (use tool_change);
    spindle starts are refused unless allow_spindle."""
    return _job("/api/gcode", {"lines": lines, "allow_spindle": allow_spindle})


# Not destructive: a reversible on/off switch for the dust-extraction vacuum. No motion, no offsets, no data.
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def vacuum(on: Annotated[bool, Field(description="true = switch the onboard vacuum on, false = off")],
           power: Annotated[int | None, Field(description="1-100 %; default from config (80)")] = None) -> dict:
    """Switches the onboard vacuum on or off (M801 S<power> / M802); no motion. The new switch state is
    confirmed from the firmware's 'diagnose' report (confirmed=true when the machine reports it). Works
    while a program plays: the switch acts at once and the cut does not pause. To check the state without
    switching, use machine_status ('vacuum', with the probe charger). Fusion's M851/M852 switch the
    external output, not this vacuum."""
    body: dict = {"on": on}
    if power is not None:
        body["power"] = power
    return _call("POST", "/api/vacuum", body)


# Not destructive: a feed hold pauses motion and nothing is discarded; resume continues it.
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def feed_hold() -> dict:
    """Pauses machine motion (feed hold, !). Nothing is discarded; resume continues it."""
    return _call("POST", "/api/hold", {})


# Destructive: it releases a hold, so the held move or program, which may be cutting, moves the machine again.
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False))
def resume() -> dict:
    """Restarts machine motion after a feed hold (~): the held move or program continues."""
    return _call("POST", "/api/resume", {})


# Destructive: it discards queued motion and aborts a running job for good; the machine is left in Alarm.
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False))
def stop() -> dict:
    """Aborts machine motion (feed hold + Ctrl-X): discards queued motion and any running job, and leaves
    the machine in Alarm until unlock. Software stop only — not a substitute for the E-stop."""
    return _call("POST", "/api/stop", {})


# Not destructive: $X only lifts the alarm lock. No motion, no offset or data change.
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def unlock() -> dict:
    """Clears an alarm ($X) so the machine accepts motion again; the unlock itself does not move it."""
    return _job("/api/unlock", {})


# ----------------------------------------------------------------------------- points
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def list_points() -> dict:
    """Read-only: saved indexing points. Each axis is captured separately with machine + work
    coordinates, tool, TLO and the G54 value at capture."""
    return _read("/api/points")


# Destructive: reusing an existing name overwrites that point's capture for the given axes.
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False))
def save_point(name: str,
               axes: Annotated[list[Literal["x", "y", "z"]], Field(description="axes to capture from the current position")],
               note: str | None = None) -> dict:
    """Writes the points store (no motion): captures the current position into a named point. Only the
    given axes are captured; on an existing point they overwrite the old capture, and the other axes are
    kept."""
    return _call("POST", "/api/points", {"name": name, "axes": axes, "note": note})


# Not idempotent: lift mode rises to safe Z again, and include_z descends again, on every call.
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False))
def goto_point(name: str, mode: Literal["lift", "direct"] = "lift", include_z: bool = False,
               feed: float | None = None) -> dict:
    """Moves the machine to a saved point. lift = rapid up to safe machine Z first; direct = XY at the
    current height. include_z also descends to the point's work Z (refused if work Z0 changed since
    capture)."""
    return _job(f"/api/points/{urllib.parse.quote(name, safe='')}/goto",
                {"mode": mode, "include_z": include_z, "feed": feed})


# Destructive: it overwrites the note, and a rename retires the old name.
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False))
def edit_point(name: str, note: str | None = None, new_name: str | None = None) -> dict:
    """Writes the points store (no motion): replaces a point's note and/or renames it."""
    return _call("PATCH", f"/api/points/{urllib.parse.quote(name, safe='')}", {"note": note, "new_name": new_name})


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False))
def delete_point(name: str) -> dict:
    """Deletes a saved point from the points store, which cannot be undone (no motion)."""
    return _call("DELETE", f"/api/points/{urllib.parse.quote(name, safe='')}")


# openWorld: hands a URL to another application (Safari). Not idempotent: every call opens another tab.
@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
def open_ui() -> dict:
    """Launches Safari on this computer at the Carvera Control UI (starts the local server if it is
    down). No machine action."""
    _call("GET", "/api/status")
    subprocess.run(["open", "-a", "Safari", BASE + "/"], check=False)
    return {"url": BASE + "/"}


if __name__ == "__main__":
    mcp.run()
