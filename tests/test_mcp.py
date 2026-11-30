"""MCP over stdio -> server (--sim) -> simulator. Usage: test_mcp.py <server_port>

Checks, in order:
  1. hints      list_tools() returns all four hints on every tool, matching EXPECTED below, and each
                description opens with its side effect ("Read-only" only on the read-only tools).
  2. lifecycle  in-process, with nothing listening: the read-only tools never call _start_server and
                every other tool does (stubbed, so nothing is spawned).
  3. down       over stdio, with nothing listening: every read-only tool fails with "not running",
                nothing starts listening and no data/ folder is created.
  4. flow       every one of the tools is called at least once against the simulator, and none of
                them starts a server of its own.

The server on <server_port> must be a --sim server. That is checked before the first tool call, so this
script never reaches a real machine. open_ui runs against a stub `open` command first on PATH, so no
browser starts. Checks 3 and 4 run a copy of the MCP server from an empty temporary project folder
(isolated_copy), so nothing they do can touch this project's data/ folder, where a Carvera Control
server you have running writes its log and keeps your points.
"""
import asyncio
import filecmp
import importlib.util
import json
import os
import shutil
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.request

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MCP_SERVER = os.path.join(ROOT, "mcp", "carvera_mcp.py")
PORT = sys.argv[1]

# name: (readOnlyHint, destructiveHint, idempotentHint, openWorldHint). Mirrors the classification in
# mcp/carvera_mcp.py; the reason for each judgement is the comment above that tool there.
EXPECTED = {
    "machine_status": (True, False, True, False),
    "get_activity":   (True, False, True, False),
    "get_messages":   (True, False, True, False),
    "list_points":    (True, False, True, False),
    "discover":       (True, False, True, True),
    "connect":        (False, False, True, True),
    "disconnect":     (False, True, True, False),
    "open_ui":        (False, False, False, True),
    "jog":            (False, True, False, False),
    "move_to":        (False, True, True, False),
    "home":           (False, True, False, False),
    "tool_change":    (False, True, False, False),
    "probe_z":        (False, True, False, False),
    "set_work_zero":  (False, True, True, False),
    "send_gcode":     (False, True, False, False),
    "goto_point":     (False, True, False, False),
    "vacuum":         (False, False, True, False),
    "feed_hold":      (False, False, True, False),
    "resume":         (False, True, True, False),
    "stop":           (False, True, True, False),
    "unlock":         (False, False, True, False),
    "save_point":     (False, True, True, False),
    "edit_point":     (False, True, True, False),
    "delete_point":   (False, True, True, False),
}
READ_ONLY = {n for n, h in EXPECTED.items() if h[0]}
HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")

# minimal arguments for calling each tool function directly (lifecycle check; nothing is listening)
DIRECT_ARGS = {
    "machine_status": {}, "get_activity": {}, "get_messages": {}, "list_points": {},
    "discover": {"timeout": 0.1}, "connect": {}, "disconnect": {}, "open_ui": {},
    "jog": {"axis": "x", "distance": -1.0}, "move_to": {"x": -10.0}, "home": {}, "tool_change": {"tool": 3},
    "probe_z": {}, "set_work_zero": {"z": 5.0}, "send_gcode": {"lines": ["G90"]},
    "goto_point": {"name": "p"}, "vacuum": {"on": False}, "feed_hold": {}, "resume": {}, "stop": {},
    "unlock": {}, "save_point": {"name": "p", "axes": ["x"]}, "edit_point": {"name": "p", "note": "n"},
    "delete_point": {"name": "p"},
}


def payload(res):
    return json.loads(res.content[0].text) if res.content else None


def text(res):
    return " ".join(getattr(c, "text", "") for c in res.content or [])


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def listening(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def server_env(port, **extra) -> dict:
    env = {k: v for k, v in os.environ.items() if k != "CARVERA_URL"}
    return env | {"CARVERA_PORT": str(port)} | extra


def isolated_copy(tmp: str) -> str:
    """Copy mcp/carvera_mcp.py into an empty project folder under tmp and return the copy's path.

    The MCP server takes its project folder (ROOT) from its own location, and _start_server appends to
    ROOT/data/server.log and runs `python -m carvera_control` in ROOT. A Carvera Control server you
    have running writes to that same log, so checking this project's log for changes fails at random;
    and a tool that wrongly started a server would start a second one on your real data/. Run from the
    copy, such a tool creates tmp/root/data/ instead, which the checks look for, and cannot start a
    server because there is no carvera_control package next to the copy.
    """
    os.makedirs(os.path.join(tmp, "root", "mcp"))
    copy = os.path.join(tmp, "root", "mcp", "carvera_mcp.py")
    shutil.copyfile(MCP_SERVER, copy)
    assert filecmp.cmp(MCP_SERVER, copy, shallow=False), "the isolated copy differs from mcp/carvera_mcp.py"
    return copy


def data_dir(server: str) -> str:
    """The data/ folder that the MCP server at `server` would create if it started Carvera Control."""
    return os.path.join(os.path.dirname(os.path.dirname(server)), "data")


# ----------------------------------------------------------------------------- 1. hints
def check_hints(tools) -> None:
    names = {t.name for t in tools}
    assert names == set(EXPECTED), f"tool set changed: extra {names - set(EXPECTED)}, missing {set(EXPECTED) - names}"
    for t in tools:
        a = t.annotations
        assert a is not None, f"{t.name}: no annotations"
        got = tuple(getattr(a, h) for h in HINTS)
        assert None not in got, f"{t.name}: hint not set explicitly: {dict(zip(HINTS, got))}"
        assert got == EXPECTED[t.name], f"{t.name}: hints {dict(zip(HINTS, got))} != {dict(zip(HINTS, EXPECTED[t.name]))}"
        desc = (t.description or "").strip()
        assert desc, f"{t.name}: no description"
        if t.name in READ_ONLY:
            assert desc.startswith("Read-only"), f"{t.name}: read-only tool must say so first: {desc[:60]!r}"
        else:
            assert "read-only" not in desc.lower(), f"{t.name}: mutating tool calls itself read-only: {desc[:60]!r}"
            assert not desc.lower().startswith(("read", "get", "list", "show", "return")), \
                f"{t.name}: mutating tool opens with a read verb: {desc[:60]!r}"
    print(f"hints: {len(tools)} tools, all four hints set and as classified")


# ----------------------------------------------------------------------------- 2. lifecycle
def check_lifecycle() -> None:
    port = free_port()
    spec = importlib.util.spec_from_file_location("carvera_mcp_under_test", MCP_SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.BASE = f"http://127.0.0.1:{port}"
    started: list[str] = []
    current = [""]
    mod._start_server = lambda: started.append(current[0])   # stub: record, spawn nothing; server stays down
    for name, args in DIRECT_ARGS.items():
        current[0] = name
        try:
            getattr(mod, name)(**args)
        except mod.CarveraError as e:
            if name in READ_ONLY:
                assert "not running" in str(e), (name, str(e))
        else:
            raise AssertionError(f"{name} succeeded with no server at {mod.BASE}")
    assert set(DIRECT_ARGS) == set(EXPECTED)
    assert set(started) == set(EXPECTED) - READ_ONLY, (
        f"auto-start split wrong: read-only tools that started it {set(started) & READ_ONLY}, "
        f"mutating tools that did not {set(EXPECTED) - READ_ONLY - set(started)}")
    assert not listening(port)
    print(f"lifecycle: {len(READ_ONLY)} read-only tools never start the server; the other "
          f"{len(started)} start it when it is down")


# ----------------------------------------------------------------------------- 3. down
async def check_down(server: str) -> None:
    port = free_port()
    data = data_dir(server)
    params = StdioServerParameters(command=sys.executable, args=[server], env=server_env(port))
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            for name in sorted(READ_ONLY):
                res = await s.call_tool(name, DIRECT_ARGS[name])
                assert res.isError, (name, res)
                assert "not running" in text(res) and "Start it" in text(res), (name, text(res))
    time.sleep(0.5)
    assert not listening(port), f"a read-only tool started a server on {port}"
    assert not os.path.exists(data), f"a read-only tool tried to start the server ({data} was created)"
    print(f"down: {sorted(READ_ONLY)} each fail with 'not running'; nothing started, no data/ created")


# ----------------------------------------------------------------------------- 4. flow (simulator)
def require_sim(port) -> None:
    """Refuse to run the flow unless the server on `port` drives the local simulator."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5) as r:
            st = json.loads(r.read())
    except (urllib.error.URLError, OSError) as e:
        sys.exit(f"no Carvera Control server on {port} ({e}). Start the simulator and a --sim server first "
                 "(see README, Tests). Not calling any tool: connect would start a real server.")
    if st.get("host") not in ("127.0.0.1", "localhost"):
        sys.exit(f"the server on {port} drives {st.get('host')!r}, not the local simulator. Refusing to run.")


async def wait_state(s, want: str, timeout: float = 5.0) -> dict:
    end = time.time() + timeout
    while True:
        st = payload(await s.call_tool("machine_status", {}))
        if str(st["state"]).startswith(want) or time.time() > end:
            assert str(st["state"]).startswith(want), (want, st["state"])
            return st
        await asyncio.sleep(0.1)


def near(a, b, tol=1e-3) -> bool:
    return abs(a - b) < tol


async def check_flow(stub_dir: str, server: str) -> None:
    require_sim(PORT)
    open_log = os.path.join(stub_dir, "open.log")
    env = server_env(PORT, PATH=stub_dir + os.pathsep + os.environ.get("PATH", ""), OPEN_LOG=open_log)
    params = StdioServerParameters(command=sys.executable, args=[server], env=env)
    called: set[str] = set()

    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()

            async def call(name, args=None):
                res = await s.call_tool(name, args or {})
                called.add(name)
                assert not res.isError, (name, text(res))
                return payload(res)

            d = await call("discover", {"timeout": 0.5})          # passive UDP listen
            assert isinstance(d["machines"], list), d
            st = await call("connect")
            assert st["connected"] and "127.0.0.1" in st["machine"], st
            st = await call("machine_status")
            assert st["connected"] and st["state"] == "Idle", st
            assert isinstance((await call("get_messages"))["messages"], list)

            j = await call("jog", {"axis": "x", "distance": -2.5})
            assert j["state"] == "done", j
            p = await call("save_point", {"name": "mcp-pt", "axes": ["x", "y"], "note": "from mcp"})
            assert near(p["axes"]["x"]["machine"], -3.5), p
            bad = await call("jog", {"axis": "y", "distance": 10})
            assert bad["state"] == "failed" and "outside" in bad["error"], bad
            g = await call("send_gcode", {"lines": ["M3 S10000"]})
            assert g["state"] == "failed" and "spindle" in g["error"], g
            g = await call("send_gcode", {"lines": ["G91 G1 X-1 F600"]})
            assert g["state"] == "done" and near(g["result"]["mpos"]["x"], -4.5), g
            acts = (await call("get_activity", {"limit": 10}))["items"]
            assert any(a["source"] == "mcp" and a["action"] == "save_point" for a in acts), acts

            vac = await call("vacuum", {"on": True, "power": 50})
            assert vac["confirmed"] and vac["vacuum"] == {"on": True, "power": 50}, vac
            vac = await call("vacuum", {"on": False})
            assert vac["confirmed"] and vac["vacuum"]["on"] is False, vac
            st = await call("machine_status")
            assert st["vacuum"]["on"] is False and st["vacuum"]["probe_charger"] is True, st["vacuum"]
            print("status:", st["state"], st["machine_pos"], st["tool"], "vacuum", st["vacuum"])

            # points: list, rename, move away, go back
            assert "mcp-pt" in {p["name"] for p in (await call("list_points"))["points"]}
            e = await call("edit_point", {"name": "mcp-pt", "note": "edited", "new_name": "mcp-pt2"})
            assert e["name"] == "mcp-pt2" and e["note"] == "edited", e
            m = await call("move_to", {"x": -20, "y": -20, "system": "machine"})
            assert m["state"] == "done", m
            st = await call("machine_status")
            assert near(st["machine_pos"]["x"], -20) and near(st["machine_pos"]["y"], -20), st["machine_pos"]
            g = await call("goto_point", {"name": "mcp-pt2", "mode": "direct"})
            assert g["state"] == "done", g
            st = await call("machine_status")
            assert near(st["machine_pos"]["x"], -3.5) and near(st["machine_pos"]["y"], -1.0), st["machine_pos"]

            # home, probe, offsets, tool change
            h = await call("home")
            assert h["state"] == "done" and h["result"]["mpos"]["z"] == -1.0, h
            t = await call("tool_change", {"tool": 0})
            assert t["state"] == "done" and t["result"]["tool"] == 0, t
            assert (await call("jog", {"axis": "z", "distance": -50, "feed": 2000}))["state"] == "done"
            pz = await call("probe_z", {"max_distance": 60})
            assert pz["state"] == "done" and pz["result"]["hit"], pz
            assert near((await call("machine_status"))["work_pos"]["z"], 5.0)
            z = await call("set_work_zero", {"z": 10})
            assert z["state"] == "done" and near(z["result"]["wpos"]["z"], 10.0), z
            t = await call("tool_change", {"tool": 3})
            assert t["state"] == "done" and t["result"]["tool"] == 3, t

            # hold / resume, stop / unlock
            assert (await call("feed_hold"))["ok"]
            await wait_state(s, "Hold")
            assert (await call("resume"))["ok"]
            await wait_state(s, "Idle")
            assert (await call("stop"))["ok"]
            await wait_state(s, "Alarm")
            u = await call("unlock")
            assert u["state"] == "done", u
            await wait_state(s, "Idle")

            assert (await call("delete_point", {"name": "mcp-pt2"}))["deleted"] == "mcp-pt2"
            assert "mcp-pt2" not in {p["name"] for p in (await call("list_points"))["points"]}

            ui = await call("open_ui")
            url = f"http://127.0.0.1:{PORT}/"
            assert ui["url"] == url, ui
            with open(open_log) as f:
                assert f.read().split() == ["-a", "Safari", url]

            assert (await call("disconnect"))["connected"] is False
            assert (await call("machine_status"))["connected"] is False

    missing = set(EXPECTED) - called
    assert not missing, f"tools not exercised: {sorted(missing)}"
    assert not os.path.exists(data_dir(server)), "a tool started its own server instead of using the simulator's"
    print(f"flow: all {len(called)} tools called against the simulator")


async def main():
    params = StdioServerParameters(command=sys.executable, args=[MCP_SERVER], env=server_env(PORT))
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = (await s.list_tools()).tools
            print("tools:", len(tools), sorted(t.name for t in tools))
            check_hints(tools)
    check_lifecycle()
    with tempfile.TemporaryDirectory(prefix="carvera-mcp-test-") as tmp:
        await check_down(isolated_copy(os.path.join(tmp, "down")))
        stub_dir = os.path.join(tmp, "bin")
        os.makedirs(stub_dir)
        stub = os.path.join(stub_dir, "open")
        with open(stub, "w") as f:
            f.write('#!/bin/sh\nprintf "%s\\n" "$@" > "$OPEN_LOG"\n')
        os.chmod(stub, 0o755)
        await check_flow(stub_dir, isolated_copy(os.path.join(tmp, "flow")))
    print("MCP OK")


asyncio.run(main())
