#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyserial", "fastmcp"]
# ///
"""
FNIRSI DPS-150 MCP Server

Exposes the DPS-150 power supply as MCP tools for LLM-driven control.

Run:
    uv run dps150_mcp.py                      # stdio transport (default)
    uv run dps150_mcp.py --transport sse      # SSE transport for web clients

Or configure in Claude Code's MCP settings:
    {
        "mcpServers": {
            "dps150": {
                "command": "python3",
                "args": ["dps150_mcp.py"]
            }
        }
    }
"""

import functools
import json
from typing import Optional

from fastmcp import FastMCP

from dps150 import DPS150
from dps150_interlock import InterlockReporter, interlock_url_from_env

BASE_INSTRUCTIONS = (
    "Controls an FNIRSI DPS-150 programmable DC power supply via USB serial. "
    "The DPS-150 outputs 0-24V at 0-5A. Always connect() first, then use "
    "other tools. The device has built-in safety: all voltage/current values "
    "are validated against the device's reported maximums. disconnect() "
    "automatically turns the output off. Protection thresholds (OVP, OCP, "
    "OPP) can be set to prevent damage to connected circuits."
)


def server_instructions(interlock_url: Optional[str]) -> str:
    """What the MCP client is told; the interlock is mentioned only when it is configured."""
    if interlock_url is None:
        return BASE_INSTRUCTIONS
    return BASE_INSTRUCTIONS + (
        f" While connected, the state is reported to a safety interlock at {interlock_url}; "
        "an alarm latched there switches the output off, and output_on, set_output "
        "and the sweeps are refused until the alarm is cleared at the receiver."
    )


mcp = FastMCP(
    "FNIRSI DPS-150 Power Supply",
    instructions=server_instructions(interlock_url_from_env()),
)

# Global device handle — one connection at a time
_psu: Optional[DPS150] = None

# Interlock reporter while connected (None: interlock off or not connected)
_reporter: Optional[InterlockReporter] = None
INTERLOCK_INTERVAL = 1.0   # seconds between reports (the heartbeat a receiver can watch)
LINK_LOST_ACTION = (
    "the supply has sent nothing, not even its own telemetry: commands may not reach it "
    "and its output state is unknown. Check its USB cable and power (a DPS-150 that went "
    "mute on serial came back after a USB replug), then disconnect() and connect()."
)


def _require_connection() -> DPS150:
    if _psu is None:
        raise RuntimeError("Not connected. Call connect() first.")
    return _psu


def _fmt(value: float, decimals: int = 3) -> float:
    """Round a float for clean JSON output."""
    return round(value, decimals)


def _take_cut() -> Optional[dict]:
    return _reporter.take_cut() if _reporter is not None else None


def _reply(obj: dict, earlier: Optional[dict] = None) -> str:
    """JSON reply; carries the interlock alarm that switched the output off since the last reply.

    earlier: a switch-off taken before this command ran (output_on and the like
    take it first, so the reply does not read as if this command was cut).
    """
    cut, before = _take_cut(), False
    if cut is None and earlier is not None:
        cut, before = earlier, True
    if cut is not None:
        if "switch_off_error" in cut:
            cut["action"] = "switching the output off FAILED; still retrying every report"
        elif before:
            cut["action"] = ("output had been switched off by the interlock alarm, "
                             "before this command (the alarm is no longer latched)")
        else:
            cut["action"] = "output switched off by the interlock alarm"
        obj = dict(obj, interlock_alarm=cut)
    silent = _reporter.link_lost() if _reporter is not None else None
    if silent is not None:
        obj = dict(obj, link_lost={"silent_s": round(silent, 1), "action": LINK_LOST_ACTION})
    return json.dumps(obj)


def _describe_alarm(alarm: dict) -> str:
    """The receiver's own message, or what its fields say (label, value, limit, unit)."""
    if alarm.get("message"):
        return str(alarm["message"])
    label = alarm.get("name") or alarm.get("zone") or "alarm"
    if alarm.get("value") is None:
        return str(label)
    unit = f" {alarm['unit']}" if alarm.get("unit") else ""
    text = f"{label} reached {alarm['value']}{unit}"
    if alarm.get("limit") is not None:
        text += f" (limit {alarm['limit']}{unit})"
    return text


def _refuse_switch_on() -> Optional[str]:
    """An error reply when the output must not go on (the supply is silent, or the receiver
    has a latched alarm); None when it may."""
    if _reporter is None:
        return None
    silent = _reporter.link_lost()
    if silent is not None:
        return _reply({"error": (f"The supply has sent nothing for {silent:.1f} s; "
                                 "the output is not switched on.")})
    alarm = _reporter.latched_alarm()
    if alarm is None:
        return None
    return _reply({
        "error": (f"Interlock alarm latched: {_describe_alarm(alarm)}. "
                  "The output stays off until the alarm is cleared at the receiver."),
        "alarm": alarm,
    })


def _report(**state):
    if _reporter is not None:
        _reporter.update(**state)
        _reporter.report()


def _start_reporting(psu: DPS150) -> Optional[dict]:
    """Start reporting to the interlock receiver, from the output state read at connect."""
    global _reporter
    url = interlock_url_from_env()
    if url is None:
        return None
    reporter = InterlockReporter(url, psu.output_off, interval=INTERLOCK_INTERVAL, limits=psu.limits,
                                 silence=psu.seconds_since_rx)
    try:
        state = psu.read_state()
    except Exception as e:      # the supply is connected; the receiver just gets no state yet
        state = None
        error = str(e)
    else:
        error = None
    if state:
        reporter.update(on=state["output_on"], v=state["output_voltage"],
                        i=state["output_current"])
    psu.start_telemetry(reporter.on_telemetry)
    reporter.report()
    reporter.start()
    _reporter = reporter
    out = {"url": url, "reached": reporter.reached}
    if error:
        out["error"] = f"first state read failed ({error}); the receiver gets the state after read_state or an output change"
    return out


def _answers_on_lost_link(tool):
    """A command that fails while the supply is silent answers with the error and link_lost.

    With the USB cable pulled the port is gone and every write raises; the bare
    exception would not say that the supply has been silent or what to check.
    On a live link the exception propagates as before.
    """
    @functools.wraps(tool)
    def wrapper(*args, **kwargs):
        try:
            return tool(*args, **kwargs)
        except Exception as e:
            reporter = _reporter
            if reporter is None or reporter.link_lost() is None:
                raise
            return _reply({"error": f"{type(e).__name__}: {e}"})
    return wrapper


def _sweep_guard():
    """Sweep callback: False (stop) once the interlock switches the output off during this sweep."""
    reporter = _reporter
    if reporter is None:
        return None
    start = reporter.cuts
    return lambda *_: reporter.cuts == start


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def connect(port: str) -> str:
    """Connect to the DPS-150 power supply.

    Opens a USB serial session, reads device info and full state, and caches
    the device's voltage/current maximums for validation.

    Args:
        port: Serial port path, e.g. "/dev/cu.usbmodemXXX" (macOS)
              or "/dev/ttyACM0" (Linux) or "COM3" (Windows).
    """
    global _psu
    if _psu is not None:
        return json.dumps({"error": "Already connected. disconnect() first."})

    psu = DPS150(port)
    psu.connect()
    _psu = psu
    interlock = _start_reporting(psu)

    return _reply({
        "status": "connected",
        "model": psu.model,
        "firmware": psu.firmware_version,
        "hardware": psu.hardware_version,
        "max_voltage": _fmt(psu.max_voltage, 1),
        "max_current": _fmt(psu.max_current, 1),
        "interlock": interlock,
    })


@mcp.tool()
def disconnect() -> str:
    """Disconnect from the DPS-150 power supply.

    Turns the output OFF before closing the session. Safe to call even if
    the output is already off.
    """
    global _psu, _reporter
    if _psu is None:
        return json.dumps({"status": "already disconnected"})

    reporter, _reporter = _reporter, None
    silent = None
    if reporter is not None:
        reporter.stop()
        silent = reporter.link_lost()
    written = _psu.disconnect()
    _psu = None
    if reporter is not None:
        reporter.finish(switched_off=written is not False)

    out: dict = {"status": "disconnected", "output": "off"}
    if written is False:
        out["output"] = "unknown"
        out["error"] = ("the output-off command could not be written to the serial port; "
                        "the output state is unknown: check the supply's display.")
    elif silent is not None:
        # the supply does not answer writes: on a silent link a written command may never have arrived
        out["output"] = "unknown"
        out["error"] = (f"the output-off command was written, but the supply has sent nothing for {silent:.1f} s, "
                        "so it may not have arrived: check the supply's display.")
    if silent is not None:
        out["link_lost"] = {"silent_s": round(silent, 1), "action": LINK_LOST_ACTION}
    return json.dumps(out)


@mcp.tool()
@_answers_on_lost_link
def read_state() -> str:
    """Read the full state of the DPS-150.

    Returns all device registers as a JSON object including: input voltage,
    voltage/current setpoints, measured output V/I/P, temperature, preset
    values (M1-M6), protection thresholds (OVP/OCP/OPP/OTP/LVP), output
    state (on/off), protection status, and CV/CC mode.
    """
    psu = _require_connection()
    state = psu.read_state()
    if state is None:
        return _reply({"error": "Failed to read state from device"})
    if _reporter is not None:
        _reporter.update(on=state["output_on"], v=state["output_voltage"],
                         i=state["output_current"])

    # Round floats for readability
    for key in ["input_voltage", "voltage_setpoint", "output_voltage",
                "ovp", "lvp", "max_voltage", "ovp_ceiling", "lvp_ceiling"]:
        if key in state:
            state[key] = _fmt(state[key], 2)
    for key in ["current_setpoint", "output_current", "ocp", "max_current",
                "ocp_ceiling"]:
        if key in state:
            state[key] = _fmt(state[key], 3)
    for key in ["output_power", "opp", "opp_ceiling"]:
        if key in state:
            state[key] = _fmt(state[key], 2)
    for key in ["temperature", "otp", "otp_ceiling"]:
        if key in state:
            state[key] = _fmt(state[key], 1)
    for key in ["ah_counter", "wh_counter"]:
        if key in state:
            state[key] = _fmt(state[key], 3)
    for p in state.get("presets", []):
        p["voltage"] = _fmt(p["voltage"], 2)
        p["current"] = _fmt(p["current"], 3)

    return _reply(state)


@mcp.tool()
@_answers_on_lost_link
def set_voltage(volts: float) -> str:
    """Set the voltage setpoint on the DPS-150.

    Writes to register 0xC1 (§5.2). The value is validated against the
    device's maximum voltage capability (typically 24V for DPS-150).
    This only changes the setpoint — it does not enable the output.

    Args:
        volts: Desired voltage in volts (0 to max_voltage).
    """
    psu = _require_connection()
    psu.set_voltage(volts)
    return _reply({"status": "ok", "voltage_setpoint": _fmt(volts, 3)})


@mcp.tool()
@_answers_on_lost_link
def set_current(amps: float) -> str:
    """Set the current limit on the DPS-150.

    Writes to register 0xC2 (§5.2). The value is validated against the
    device's maximum current capability (typically 5A for DPS-150).
    This only changes the limit — it does not enable the output.

    Args:
        amps: Desired current limit in amps (0 to max_current).
    """
    psu = _require_connection()
    psu.set_current(amps)
    return _reply({"status": "ok", "current_setpoint": _fmt(amps, 3)})


@mcp.tool()
@_answers_on_lost_link
def set_output(volts: float, amps: float) -> str:
    """Set voltage and current, then enable the output.

    Safety: always sets V and A *before* enabling output to prevent
    transient overshoot. Both values are validated against device maximums.

    Args:
        volts: Desired voltage in volts.
        amps: Desired current limit in amps.
    """
    psu = _require_connection()
    refused = _refuse_switch_on()
    if refused:
        return refused
    earlier = _take_cut()
    psu.set_output(volts, amps)
    _report(on=True)
    return _reply(earlier=earlier, obj={
        "status": "ok",
        "output": "on",
        "voltage_setpoint": _fmt(volts, 3),
        "current_setpoint": _fmt(amps, 3),
    })


@mcp.tool()
@_answers_on_lost_link
def output_on() -> str:
    """Enable the DPS-150 output.

    Writes 1 to register 0xDB (§5.2). The output will use whatever
    voltage and current setpoints are currently configured.
    """
    psu = _require_connection()
    refused = _refuse_switch_on()
    if refused:
        return refused
    earlier = _take_cut()
    psu.output_on()
    _report(on=True)
    return _reply({"status": "ok", "output": "on"}, earlier)


@mcp.tool()
@_answers_on_lost_link
def output_off() -> str:
    """Disable the DPS-150 output.

    Writes 0 to register 0xDB (§5.2). The voltage and current setpoints
    are preserved but the output is turned off.
    """
    psu = _require_connection()
    psu.output_off()
    _report(on=False)
    return _reply({"status": "ok", "output": "off"})


@mcp.tool()
@_answers_on_lost_link
def set_ovp(volts: float) -> str:
    """Set the over-voltage protection threshold.

    Writes to register 0xD1 (§5.2). Validated against the device's OVP
    ceiling (d36, typically ~25V). When output voltage exceeds this
    threshold, the device shuts off and reports OVP status.

    Args:
        volts: OVP threshold in volts.
    """
    psu = _require_connection()
    psu.set_ovp(volts)
    return _reply({"status": "ok", "ovp": _fmt(volts, 2)})


@mcp.tool()
@_answers_on_lost_link
def set_ocp(amps: float) -> str:
    """Set the over-current protection threshold.

    Writes to register 0xD2 (§5.2). Validated against the device's OCP
    ceiling (d37). When output current exceeds this threshold, the device
    shuts off and reports OCP status.

    Args:
        amps: OCP threshold in amps.
    """
    psu = _require_connection()
    psu.set_ocp(amps)
    return _reply({"status": "ok", "ocp": _fmt(amps, 3)})


@mcp.tool()
@_answers_on_lost_link
def set_opp(watts: float) -> str:
    """Set the over-power protection threshold.

    Writes to register 0xD3 (§5.2). Validated against the device's OPP
    ceiling (d38). When output power exceeds this threshold, the device
    shuts off and reports OPP status.

    Args:
        watts: OPP threshold in watts.
    """
    psu = _require_connection()
    psu.set_opp(watts)
    return _reply({"status": "ok", "opp": _fmt(watts, 2)})


@mcp.tool()
@_answers_on_lost_link
def sweep_voltage(
    start_v: float,
    stop_v: float,
    step_v: float,
    hold_s: float,
    current_limit: float,
) -> str:
    """Sweep voltage from start to stop, measuring at each step.

    PC-side automation (§11 "Current Scan"): sets a fixed current limit,
    then steps the voltage from start_v to stop_v. At each step, waits
    hold_s seconds then reads the measured output V, I, P.

    Output is enabled at the start and disabled at the end.

    Args:
        start_v: Starting voltage in volts.
        stop_v: Ending voltage in volts.
        step_v: Voltage step size in volts (must be positive).
        hold_s: Hold time at each step in seconds.
        current_limit: Fixed current limit in amps for the sweep.

    Returns:
        JSON with a list of readings at each step.
    """
    psu = _require_connection()
    refused = _refuse_switch_on()
    if refused:
        return refused
    earlier = _take_cut()
    _report(on=True)
    try:
        results = psu.sweep_voltage(start_v, stop_v, step_v, hold_s, current_limit,
                                    callback=_sweep_guard())
    finally:
        _report(on=False)
    for r in results:
        r["voltage"] = _fmt(r["voltage"])
        r["current"] = _fmt(r["current"])
        r["power"] = _fmt(r["power"])
    return _reply({"status": "ok", "output": "off", "readings": results}, earlier)


@mcp.tool()
@_answers_on_lost_link
def sweep_current(
    start_a: float,
    stop_a: float,
    step_a: float,
    hold_s: float,
    voltage: float,
) -> str:
    """Sweep current from start to stop, measuring at each step.

    PC-side automation (§11 "Voltage Scan"): sets a fixed voltage,
    then steps the current limit from start_a to stop_a. At each step,
    waits hold_s seconds then reads the measured output V, I, P.

    Output is enabled at the start and disabled at the end.

    Args:
        start_a: Starting current in amps.
        stop_a: Ending current in amps.
        step_a: Current step size in amps (must be positive).
        hold_s: Hold time at each step in seconds.
        voltage: Fixed voltage in volts for the sweep.

    Returns:
        JSON with a list of readings at each step.
    """
    psu = _require_connection()
    refused = _refuse_switch_on()
    if refused:
        return refused
    earlier = _take_cut()
    _report(on=True)
    try:
        results = psu.sweep_current(start_a, stop_a, step_a, hold_s, voltage,
                                    callback=_sweep_guard())
    finally:
        _report(on=False)
    for r in results:
        r["voltage"] = _fmt(r["voltage"])
        r["current"] = _fmt(r["current"])
        r["power"] = _fmt(r["power"])
    return _reply({"status": "ok", "output": "off", "readings": results}, earlier)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    mcp.run()
