# DPS-150 — Python library, CLI and MCP server for the FNIRSI DPS-150

Instructions for AI coding agents working in this repository (Claude Code reads them through `CLAUDE.md`).

Python library, CLI and MCP server for the FNIRSI DPS-150 programmable DC power supply (0–24 V, 0–5 A).
Read [README.md](README.md) first: what each file does, the CLI, the MCP tools and the optional safety interlock.
The serial protocol, with the register map the code refers to by section: [PROTOCOL.md](PROTOCOL.md).

## Git

- `upstream` is the original project, [nasheed-x/dps150_api](https://github.com/nasheed-x/dps150_api). Changes are
  brought in from there with `git fetch upstream`; nothing is pushed there without the maintainer of this copy
  agreeing to it.

## Running code

- The MCP server talks MCP over stdout: nothing in `dps150_mcp.py` or `dps150_interlock.py` may print to stdout.
- A code change reaches a running MCP server only when the server restarts. The server has no exit hook: a
  restart does **not** turn the supply's output off. Call `disconnect()` first, and check the output after.

## Tests

`uv run --with pytest --with fastmcp --with pyserial pytest tests/` — every test runs against a fake serial port and a
fake interlock receiver, no device needed.

A real supply is a shared bench resource: never turn its output on without a small current limit and settings read
back first.
