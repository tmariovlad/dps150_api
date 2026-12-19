# DPS-150 API

Python API and MCP server for the [FNIRSI DPS-150](https://www.fnirsi.cn/) programmable DC power supply (0-24V, 0-5A).

Designed for automated testing workflows where an LLM (via MCP) or a Python script needs to control a bench power supply with built-in safety checks.

Based on [nasheed-x/dps150_api](https://github.com/nasheed-x/dps150_api) by Nasheed Ur Rehman (MIT). What this copy adds is listed under [Changes from upstream](#changes-from-upstream).

## Files

| File | Description |
|------|-------------|
| `dps150.py` | Python library + CLI — single-file `DPS150` class wrapping all serial communication |
| `dps150_mcp.py` | MCP server — exposes the library as tools for Claude Code, Codex, Cursor, Amp, etc. |
| `dps150_interlock.py` | Optional safety interlock: reports the supply state to an HTTP receiver and switches the output off on its alarm (off unless `DPS150_INTERLOCK_URL` is set) |
| `PROTOCOL.md` | Full protocol specification reverse-engineered from the official FNIRSI Windows app |
| `tests/` | 162 pytest tests covering protocol, library, interlock, and MCP layer — all serial I/O mocked, no device needed |

## Requirements

- [uv](https://docs.astral.sh/uv/) (recommended) or Python 3.10+ with pip
- Dependencies are declared inline via [PEP 723](https://peps.python.org/pep-0723/) script metadata — `uv run` installs them automatically

## Command Line

Every function in the library is available as a CLI subcommand. Commands that set state (voltage, current, output on, protection thresholds, etc.) leave the device running — only read commands and sweeps turn the output off on exit.

```bash
# Device info
python dps150.py info
python dps150.py -p /dev/ttyACM0 info       # specify port

# Full state as JSON
python dps150.py state

# Read measurements
python dps150.py voltage
python dps150.py current
python dps150.py power
python dps150.py input-voltage
python dps150.py temperature

# Set voltage / current (does NOT enable output)
python dps150.py set-voltage 5.0
python dps150.py set-current 1.0

# Set voltage + current and turn output ON in one command
python dps150.py set-output 5.0 1.0

# Toggle output
python dps150.py on
python dps150.py off

# Protection thresholds
python dps150.py set-ovp 25.0
python dps150.py set-ocp 5.5
python dps150.py set-opp 130.0
python dps150.py set-otp 80.0
python dps150.py set-lvp 3.0

# Presets
python dps150.py presets
python dps150.py set-preset 1 3.3 0.5

# Display / sound
python dps150.py set-brightness 128
python dps150.py set-volume 5

# Metering (Ah/Wh counters)
python dps150.py start-metering
python dps150.py stop-metering

# Voltage sweep: 0→12V, 0.5V steps, 0.5s hold, 1A limit
python dps150.py sweep-voltage 0 12 0.5 0.5 1.0

# Current sweep: 0→3A, 0.1A steps, 0.5s hold, 5V fixed
python dps150.py sweep-current 0 3 0.1 0.5 5.0

# Enter firmware upgrade mode (WARNING: requires USB replug to recover)
python dps150.py dfu
```

The default port is `/dev/cu.usbmodem065AD9D205B31`. Override with `-p PORT`.

## Python Library

```python
from dps150 import DPS150

with DPS150("/dev/cu.usbmodemXXX") as psu:
    print(psu.model, psu.firmware_version)
    print(psu.read_state())

    # Set 5V at 1A and enable output
    psu.set_output(5.0, 1.0)

    # Read measurements
    print(f"{psu.read_voltage():.2f}V  {psu.read_current():.3f}A")

    # Voltage sweep: 0-12V in 0.5V steps, 1A limit, 0.5s per step
    results = psu.sweep_voltage(0, 12, 0.5, 0.5, 1.0)
    for r in results:
        print(f"  {r['voltage']:.2f}V  {r['current']:.3f}A  {r['power']:.2f}W")
```

Output is automatically turned off when the context manager exits (even on exceptions). Use `psu.close()` instead of `psu.disconnect()` if you want to detach without turning the output off.

## MCP Server

Add to your MCP client config (Claude Code, Cursor, Amp, Codex, etc.):

```json
{
  "mcpServers": {
    "dps150": {
      "command": "uv",
      "args": ["run", "/path/to/dps150_mcp.py"]
    }
  }
}
```

The server exposes these tools:

| Tool | Description |
|------|-------------|
| `connect(port)` | Open session, read device info |
| `disconnect()` | Output off + close session; `"output": "unknown"` when the switch-off could not be written or the supply is silent |
| `read_state()` | Full state dump as JSON |
| `set_voltage(volts)` | Set voltage setpoint |
| `set_current(amps)` | Set current limit |
| `set_output(volts, amps)` | Set V/A then enable output |
| `output_on()` / `output_off()` | Toggle output |
| `set_ovp(volts)` / `set_ocp(amps)` / `set_opp(watts)` | Protection thresholds |
| `sweep_voltage(start_v, stop_v, step_v, hold_s, current_limit)` | Voltage sweep with readings |
| `sweep_current(start_a, stop_a, step_a, hold_s, voltage)` | Current sweep with readings |

## Safety

- All setters validate against the device's reported maximums (read on connect)
- Protection thresholds validate against the device's ceiling values
- `set_output()` always sets voltage and current *before* enabling
- `disconnect()` always turns the output off first
- Context manager `__exit__` calls `disconnect()` even on exceptions
- Sweeps validate the full range before starting and turn output off when done
- CLI commands that set state use `close()` (output stays on); read-only commands and sweeps use `disconnect()` (output off)

## Safety interlock (optional)

Another program can watch the supply and switch it off: a temperature monitor, a
test rig, a dashboard. It cannot open the serial port itself (on Windows a COM
port is opened by one process only), so the MCP server, which holds the port,
reports to it over HTTP. The interlock is **off unless `DPS150_INTERLOCK_URL` is
set** to the receiver's full URL:

```json
{
  "mcpServers": {
    "dps150": {
      "command": "uv",
      "args": ["run", "/path/to/dps150_mcp.py"],
      "env": { "DPS150_INTERLOCK_URL": "http://127.0.0.1:8000/interlock" }
    }
  }
}
```

While connected, the server POSTs the state to that URL once a second and on
every output change:

```json
{"on": true, "v": 4.99, "i": 0.512, "owner": "mcp dps150",
 "limits": {"volts": 5.0, "amps": 1.0, "ovp": 6.0, "ocp": 1.2}}
```

- `on`, `v`, `i`: output state, measured volts and amps (from telemetry). Nothing
  is sent until `on` is known.
- `limits`: the settings from `DPS150.limits()`, what the library last wrote or
  read with `read_state()`. The supply does not push its setpoints in telemetry,
  so a change on the front panel shows only after the next `read_state`. A value
  not known (or being written) is `null`; the key is left out while none is
  known. NaN is never sent.
- On `disconnect()` a last report goes out with `"on": false, "finished": true`
  and `v`, `i` null (telemetry has stopped, so the last measured values predate
  the switch-off). When the switch-off could not be written, no last report goes
  out and the receiver's last state ages out.

The receiver answers with JSON. `{"alarm": null}` (or no `alarm`) means all
clear. A latched alarm is any object, for example
`{"name": "U3", "value": 61.2, "limit": 60.0, "unit": "C"}` or
`{"message": "door open"}`. While one is latched:

- if the output is on, the server switches it off at the next report, within about
  a second (a running sweep stops),
  and the next tool reply carries it as `interlock_alarm`;
- `output_on`, `set_output` and the sweeps are refused until the receiver stops
  answering with the alarm.

**A silent supply is a lost link.** The supply pushes telemetry on its own
(about 9 packets a second when idle; the longest gap seen in 30 s was 0.56 s).
When nothing at all has come from it for more than 3 s, the link counts as lost:

- the receiver gets `{"on": null, "v": null, "i": null, "link": "lost",
  "silent_s": 7.2, "owner": "mcp dps150"}` instead of the last state, which may
  be only what was commanded (writes get no answer, so they "succeed" on a dead
  link). A receiver that requires `on` to be true or false will refuse this
  state and let the last good one expire, which also reads as "unknown";
- `output_on`, `set_output` and the sweeps are refused, and every tool reply
  carries `link_lost` with the seconds of silence and what to check. A command
  that fails (with the USB cable pulled the port is gone and every write raises)
  answers with its `error` and `link_lost` instead of a bare exception;
- `disconnect()` answers `"output": "unknown"` with an `error`, not `"off"`:
  the off command may never have arrived. The same happens on a live link when
  the off command could not be written. Check the supply's display.

`connect()` fails with `IOError` when the supply does not answer with its model.

No receiver running is not an error: the supply works as without the interlock.
Each request times out after 0.5 s.

**The server has no exit hook.** Restarting or killing the MCP process does not
call `disconnect()`, so the output is left as it was, and while no server runs
nothing obeys the interlock. Call `disconnect()` (output off) before a restart,
and check the output after it.

## Changes from upstream

- **Serial I/O lock.** One re-entrant lock is held from a command's write to the
  last read of its answer. Before, the telemetry thread could read a command's
  answer and the command saw nothing. Telemetry read inside an answer window now
  goes to the telemetry callback instead of being dropped.
- **`DPS150.limits()`**: the voltage setpoint, current limit, OVP and OCP last
  written or read.
- **Safety interlock** (above), with its tests, which run against fake serial
  ports and a fake receiver. On a real DPS-150 (firmware V1.1, no load, 1 V)
  with an HTTP receiver: a latched alarm switched the output off within 0.9 s,
  `output_on` was refused until the alarm was cleared, and the limits and the
  final `finished` report reached the receiver. Once, on the first attempt, the
  supply stopped answering on serial until its USB cable was replugged (cause
  unknown, not reproduced since). Commands still answered `ok` and the receiver
  kept getting the commanded state; the lost-link check above was added for that.
- **Lost link.** `DPS150.seconds_since_rx()` says how long the supply has been
  silent; `connect()` refuses a supply that does not answer; `disconnect()`
  returns whether the output-off command was written. Tested on a real DPS-150
  with its USB cable pulled: the receiver got the lost-link report within 3 s and
  `output_on` was refused; after a replug, `disconnect()` and `connect()` brought
  it back. With the output on (1 V, no load) the longest silence in 60 s was
  0.56 s, the same as idle.

## Tests

162 tests covering protocol encoding (against PROTOCOL.md examples), validation, state parsing, telemetry, the serial I/O lock, the interlock, and the MCP tool layer. All serial I/O is mocked — no device needed.

```bash
just test
```

## Protocol

See [PROTOCOL.md](PROTOCOL.md) for the full serial protocol specification, including packet structure, register map, command bytes, and data formats. All register addresses and offsets in the code reference sections from this document.
