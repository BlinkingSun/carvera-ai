# Dependency audit

Only the MCP server (`mcp/carvera_mcp.py`) and `tests/test_mcp.py` have dependencies
(`requirements-mcp.txt`). The Carvera Control server, the simulator and the other tests use the Python
standard library only.

**Last run:** 2026-11-29 with pip-audit 2.10.1 (PyPI advisory database and OSV).

| Audit target | Result |
|---|---|
| `requirements-mcp.txt` as it is now (fresh resolution: mcp 1.30.0, PyJWT 2.15.1, python-multipart 0.0.34, pydantic-settings 2.16.3) | No known vulnerabilities |
| A clean venv built from `requirements-mcp.txt` (every installed package) | No known vulnerabilities |
| The old pin's floor, `mcp==1.2.0` | 5 advisories, listed below |

## What changed in the pins

- `mcp>=1.2` became `mcp>=1.30.0,<2`.
  - **The floor:** 1.30.0 is the first 1.x release with every published mcp advisory fixed.
  - **The cap:** mcp 2.0 removed `mcp.server.fastmcp` (FastMCP became `MCPServer`). The old `mcp>=1.2`
    pin therefore installed mcp 2.x on a fresh machine, and the server failed to import. Moving to 2.x
    is a separate migration.
- New floors on three packages that mcp pulls in, so that `pip install -r` also upgrades an existing
  environment: `pyjwt>=2.15.0`, `python-multipart>=0.0.31`, `pydantic-settings>=2.14.2`.

## Advisories, and whether they apply here

This server runs only on the **stdio** transport (`mcp.run()`). It opens no HTTP, SSE or WebSocket
listener. It uses no MCP auth, OAuth, experimental tasks or outputSchema `$ref`s, and it never reads
pydantic-settings secrets directories. None of the advisories below can be reached from this server.
They are fixed by the new pins anyway.

| Package | Advisory | Fixed in | Why it does not apply |
|---|---|---|---|
| mcp | CVE-2025-53366 (GHSA-3qhf-m339-9g5v): validation error crashes the server | 1.9.4 | FastMCP HTTP request handling. Stdio is one client, the parent process. |
| mcp | CVE-2025-53365 (GHSA-j975-95f5-7wqh): streamable HTTP ClosedResourceError | 1.10.0 | Streamable HTTP transport only. |
| mcp | CVE-2025-66416 (GHSA-9h52-p55h-vw2f): DNS rebinding protection off by default | 1.23.0 | HTTP/SSE transports only. The advisory itself says stdio is not affected. |
| mcp | CVE-2026-52869 (GHSA-jpw9-pfvf-9f58): HTTP sessions not bound to the authenticated principal | 1.27.2 | SSE / stateful streamable HTTP with auth only. |
| mcp | CVE-2026-52870 (GHSA-hvrp-rf83-w775): experimental tasks not scoped to the session | 1.27.2 | `enable_tasks()` is never called. |
| mcp | CVE-2026-59950 (GHSA-vj7q-gjh5-988w): WebSocket transport has no Host/Origin check | 1.28.1 | The WebSocket transport is not used, and FastMCP cannot reach it. |
| mcp | CVE-2026-59951 (GHSA-84m7-p3x7-pcfv): streamable HTTP sessions never reclaimed | 1.30.0 | Streamable HTTP only. |
| mcp | CVE-2026-116684 (GHSA-w4fh-qvv9-3v23): bearer-token audience not checked | 1.30.0 | No MCP auth is configured. |
| mcp | CVE-2026-116685 (GHSA-5h93-6whr-6q8j): HTTP client transports follow cross-origin redirects | 1.30.0 | Client-side HTTP transports. The test client uses stdio. |
| mcp | CVE-2026-116686 (GHSA-rwrf-2pqf-9j8j): client resolves remote `$ref` in outputSchema | 1.30.0 | Client-side. The only client here is `tests/test_mcp.py`, talking to this repo's own server. |
| mcp | CVE-2026-115563 (GHSA-qx49-fqc8-xw99): OAuth client sends credentials where the server says | 1.30.0 | `mcp.client.auth` is not used. |
| PyJWT | 16 advisories: CVE-2026-32597, CVE-2026-48522 – 48526, CVE-2026-101917, -101918, -102267 – 102271, -102274, -102275, GHSA-pxh4-856f-4h89 | 2.12.0 – 2.15.0 | PyJWT is imported only by mcp's HTTP auth code. This server never decodes a JWT. |
| PyJWT | CVE-2026-103001 (PYSEC-2026-4146, GHSA-gvp8-978c-rx2q): `decode()` mutates a caller's `options` dict | none listed | Not called here. pip-audit does not report it against PyJWT 2.15.1. |
| python-multipart | CVE-2026-40347, -42561, -53538, -53539, -53540 (form-parsing DoS and parser differentials) | 0.0.26 – 0.0.31 | Parses HTTP form bodies in Starlette. Stdio carries no HTTP bodies. |
| pydantic-settings | CVE-2026-58203 (GHSA-4xgf-cpjx-pc3j): nested secrets dir follows symlinks | 2.14.2 | Only with `secrets_dir` + `secrets_nested_subdir=True`, which nothing here sets. |

The PyJWT, python-multipart and pydantic-settings rows come from auditing an environment that already
had older copies installed (mcp 1.26.0 era). A fresh install resolves past all of them.

## Re-running the audit

```sh
python3 -m venv /tmp/audit && /tmp/audit/bin/pip install pip-audit
/tmp/audit/bin/pip-audit -r requirements-mcp.txt          # what a fresh install gets
/tmp/audit/bin/pip-audit --path "$(python3 -c 'import site; print(site.getusersitepackages())')"   # what you have
```
