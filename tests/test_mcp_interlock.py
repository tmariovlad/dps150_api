"""The MCP server reports to the interlock receiver and obeys its alarm; without one it says nothing of it."""

import json
import time
from unittest.mock import MagicMock, patch

import pytest

import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import dps150_mcp
from dps150 import DPS150
from fake_receiver import FakeReceiver, closed_port_url, ALARM

STATE = {"output_on": True, "output_voltage": 1.5, "output_current": 0.07}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(dps150_mcp, "INTERLOCK_INTERVAL", 0.05)
    dps150_mcp._psu = None
    dps150_mcp._reporter = None
    yield
    if dps150_mcp._reporter is not None:
        dps150_mcp._reporter.stop()
    dps150_mcp._psu = None
    dps150_mcp._reporter = None


@pytest.fixture
def receiver(monkeypatch):
    r = FakeReceiver()
    monkeypatch.setenv("DPS150_INTERLOCK_URL", r.url)
    yield r
    r.close()


def _mock_psu(state=STATE):
    psu = MagicMock(spec=DPS150)
    psu.model = "DPS-150"
    psu.firmware_version = "1.0.0"
    psu.hardware_version = "2.0"
    psu.max_voltage = 24.0
    psu.max_current = 5.0
    psu.read_state.return_value = dict(state)
    psu.limits.return_value = {"volts": None, "amps": None, "ovp": None, "ocp": None}
    psu.seconds_since_rx.return_value = 0.1
    return psu


def _connect(psu):
    with patch("dps150_mcp.DPS150", return_value=psu):
        return json.loads(dps150_mcp.connect("COMX"))


def test_connect_reports_the_state_and_starts_telemetry(receiver):
    psu = _mock_psu()
    out = _connect(psu)
    assert out["status"] == "connected"
    assert out["interlock"]["url"] == receiver.url
    assert receiver.bodies()[0] == {"on": True, "v": 1.5, "i": 0.07, "owner": "mcp dps150"}
    psu.start_telemetry.assert_called_once_with(dps150_mcp._reporter.on_telemetry)


def test_without_interlock_url_nothing_is_reported(monkeypatch):
    psu = _mock_psu()
    out = _connect(psu)
    assert out["status"] == "connected"
    assert out["interlock"] is None
    assert dps150_mcp._reporter is None
    assert json.loads(dps150_mcp.output_on())["output"] == "on"


def test_absent_receiver_does_not_break_connect(monkeypatch):
    monkeypatch.setenv("DPS150_INTERLOCK_URL", closed_port_url())
    out = _connect(_mock_psu())
    assert out["status"] == "connected"
    assert out["interlock"]["reached"] is False


def test_alarm_switches_off_and_the_next_reply_says_so(receiver):
    psu = _mock_psu()
    _connect(psu)
    receiver.alarm = ALARM
    deadline = time.monotonic() + 2
    while not psu.output_off.called and time.monotonic() < deadline:
        time.sleep(0.02)
    psu.output_off.assert_called_once()
    reply = json.loads(dps150_mcp.set_voltage(1.0))
    assert reply["interlock_alarm"]["zone"] == "z1"
    assert "switched off" in reply["interlock_alarm"]["action"]
    assert "interlock_alarm" not in json.loads(dps150_mcp.set_voltage(1.0))


@pytest.mark.parametrize("call", [
    lambda: dps150_mcp.output_on(),
    lambda: dps150_mcp.set_output(1.5, 0.2),
    lambda: dps150_mcp.sweep_voltage(0.0, 1.0, 0.5, 0.0, 0.1),
    lambda: dps150_mcp.sweep_current(0.0, 0.1, 0.05, 0.0, 1.0),
])
def test_output_stays_off_while_the_interlock_alarm_is_latched(receiver, call):
    psu = _mock_psu({"output_on": False, "output_voltage": 0.0, "output_current": 0.0})
    _connect(psu)
    receiver.alarm = ALARM
    reply = json.loads(call())
    assert "alarm" in reply["error"]
    psu.output_on.assert_not_called()
    psu.set_output.assert_not_called()
    psu.sweep_voltage.assert_not_called()
    psu.sweep_current.assert_not_called()


def test_output_on_is_reported_at_once(receiver):
    psu = _mock_psu({"output_on": False, "output_voltage": 0.0, "output_current": 0.0})
    _connect(psu)
    dps150_mcp._reporter.stop()          # only the report made by output_on itself
    n = len(receiver.bodies())
    dps150_mcp.output_on()
    assert [x["on"] for x in receiver.bodies()[n:]] == [False, True]   # alarm check, then the new state


def test_sweep_stops_when_the_interlock_switches_off(receiver):
    psu = _mock_psu()
    _connect(psu)
    seen = {}

    def sweep(*a, callback=None):
        seen["cb"] = callback
        return []

    psu.sweep_voltage.side_effect = sweep
    dps150_mcp.sweep_voltage(0.0, 1.0, 0.5, 0.0, 0.1)
    assert seen["cb"](0, 1.0, 0.1, 0.1) is not False
    receiver.alarm = ALARM                    # an alarm latches while the sweep runs
    dps150_mcp._reporter.update(on=True)
    dps150_mcp._reporter.report()
    assert seen["cb"](1, 1.0, 0.1, 0.1) is False


def test_disconnect_reports_finished_and_stops(receiver):
    psu = _mock_psu()
    _connect(psu)
    reporter = dps150_mcp._reporter
    dps150_mcp.disconnect()
    psu.disconnect.assert_called_once()
    assert receiver.bodies()[-1]["finished"] is True
    assert receiver.bodies()[-1]["on"] is False
    assert receiver.bodies()[-1]["v"] is None        # not the voltage measured before the switch-off
    assert dps150_mcp._reporter is None
    n = len(receiver.bodies())
    time.sleep(0.2)
    assert len(receiver.bodies()) == n
    assert reporter._thread is None


def test_a_failing_first_state_read_keeps_the_connection(receiver):
    psu = _mock_psu()
    psu.read_state.side_effect = IOError("no answer")
    out = _connect(psu)
    assert out["status"] == "connected"
    assert "no answer" in out["interlock"]["error"]
    assert dps150_mcp._psu is psu


def _cut_then_reset(receiver, psu):
    """The heartbeat switches the output off on an alarm; then the alarm is reset in the receiver."""
    receiver.alarm = ALARM
    deadline = time.monotonic() + 2
    while not psu.output_off.called and time.monotonic() < deadline:
        time.sleep(0.02)
    psu.output_off.assert_called_once()
    receiver.alarm = None


def test_an_old_cut_does_not_stop_a_new_sweep(receiver):
    psu = _mock_psu()
    _connect(psu)
    _cut_then_reset(receiver, psu)
    seen = {}

    def sweep(*a, callback=None):
        seen["first"] = callback(0, 1.0, 0.1, 0.1)
        return []

    psu.sweep_voltage.side_effect = sweep
    reply = json.loads(dps150_mcp.sweep_voltage(0.0, 1.0, 0.5, 0.0, 0.1))
    assert seen["first"] is not False
    assert "before this command" in reply["interlock_alarm"]["action"]


def test_output_on_after_reset_says_the_cut_was_earlier(receiver):
    psu = _mock_psu()
    _connect(psu)
    _cut_then_reset(receiver, psu)
    reply = json.loads(dps150_mcp.output_on())
    assert reply["output"] == "on"
    assert "before this command" in reply["interlock_alarm"]["action"]


def test_the_set_limits_reach_the_receiver(receiver):
    # the MCP sends what the library knows was set (connect, read_state, the setters, the sweep steps), read at
    # each report
    psu = _mock_psu()
    psu.limits.return_value = {"volts": 1.5, "amps": 0.2, "ovp": 2.0, "ocp": 0.25}
    _connect(psu)
    assert receiver.bodies()[0]["limits"] == {"volts": 1.5, "amps": 0.2, "ovp": 2.0, "ocp": 0.25}
    dps150_mcp._reporter.stop()
    psu.limits.return_value = {"volts": 1.5, "amps": 0.3, "ovp": 2.0, "ocp": 0.25}
    dps150_mcp.output_on()
    assert receiver.bodies()[-1]["limits"]["amps"] == 0.3


def test_instructions_mention_the_interlock_only_when_it_is_set():
    off = dps150_mcp.server_instructions(None)
    on = dps150_mcp.server_instructions("http://127.0.0.1:9/report")
    assert "interlock" not in off.lower()
    assert on.startswith(off)
    assert "http://127.0.0.1:9/report" in on


def test_the_refusal_names_the_alarm_generically(receiver):
    psu = _mock_psu({"output_on": False, "output_voltage": 0.0, "output_current": 0.0})
    _connect(psu)
    receiver.alarm = ALARM
    reply = json.loads(dps150_mcp.output_on())
    assert reply["error"].startswith("Interlock alarm latched: INA1 reached 61.2 (limit 60.0)")
    assert reply["alarm"] == ALARM


def test_an_alarm_message_from_the_receiver_is_used_as_given(receiver):
    psu = _mock_psu({"output_on": False, "output_voltage": 0.0, "output_current": 0.0})
    _connect(psu)
    receiver.alarm = {"message": "door open"}
    reply = json.loads(dps150_mcp.output_on())
    assert reply["error"].startswith("Interlock alarm latched: door open.")


def test_a_text_alarm_is_named_in_the_refusal(receiver):
    psu = _mock_psu({"output_on": False, "output_voltage": 0.0, "output_current": 0.0})
    _connect(psu)
    receiver.alarm = "overheat"
    reply = json.loads(dps150_mcp.output_on())
    assert reply["error"].startswith("Interlock alarm latched: overheat.")
    psu.output_on.assert_not_called()


# -- the supply goes silent ------------------------------------------------------

@pytest.mark.parametrize("call", [
    lambda: dps150_mcp.output_on(),
    lambda: dps150_mcp.set_output(1.0, 0.05),
    lambda: dps150_mcp.sweep_voltage(0.0, 1.0, 0.5, 0.0, 0.1),
    lambda: dps150_mcp.sweep_current(0.0, 0.1, 0.05, 0.0, 1.0),
])
def test_output_is_not_switched_on_while_the_supply_is_silent(receiver, call):
    psu = _mock_psu({"output_on": False, "output_voltage": 0.0, "output_current": 0.0})
    _connect(psu)
    psu.seconds_since_rx.return_value = 12.0
    reply = json.loads(call())
    assert "sent nothing for 12.0 s" in reply["error"]
    psu.output_on.assert_not_called()
    psu.set_output.assert_not_called()
    psu.sweep_voltage.assert_not_called()
    psu.sweep_current.assert_not_called()


def test_every_reply_warns_while_the_supply_is_silent(receiver):
    psu = _mock_psu()
    _connect(psu)
    psu.seconds_since_rx.return_value = 7.0
    reply = json.loads(dps150_mcp.output_off())
    assert reply["output"] == "off"
    assert reply["link_lost"]["silent_s"] == 7.0
    assert "replug" in reply["link_lost"]["action"]
    psu.seconds_since_rx.return_value = 0.2
    assert "link_lost" not in json.loads(dps150_mcp.output_off())


def test_the_receiver_hears_link_lost_not_the_commanded_state(receiver):
    psu = _mock_psu()
    _connect(psu)
    dps150_mcp._reporter.stop()
    psu.seconds_since_rx.return_value = 7.0
    dps150_mcp.output_off()
    assert receiver.bodies()[-1]["link"] == "lost"
    assert receiver.bodies()[-1]["on"] is None


PORT_GONE = PermissionError(13, "The device does not recognize the command.", None, 22)


@pytest.mark.parametrize("name, call", [
    ("output_off", lambda: dps150_mcp.output_off()),
    ("set_voltage", lambda: dps150_mcp.set_voltage(0.0)),
    ("read_state", lambda: dps150_mcp.read_state()),
])
def test_a_failing_command_on_a_silent_supply_answers_with_link_lost(receiver, name, call):
    # USB cable pulled: the port is gone, so writes raise instead of "succeeding"
    psu = _mock_psu()
    _connect(psu)
    psu.seconds_since_rx.return_value = 12.0
    getattr(psu, name).side_effect = PORT_GONE
    reply = json.loads(call())
    assert "does not recognize the command" in reply["error"]
    assert reply["link_lost"]["silent_s"] == 12.0


def test_a_failing_command_on_a_live_link_still_raises(receiver):
    psu = _mock_psu()
    _connect(psu)
    psu.set_voltage.side_effect = PORT_GONE
    with pytest.raises(PermissionError):
        dps150_mcp.set_voltage(0.0)


def test_disconnect_does_not_say_off_when_the_switch_off_failed(receiver):
    psu = _mock_psu()
    _connect(psu)
    psu.disconnect.return_value = False
    reply = json.loads(dps150_mcp.disconnect())
    assert reply["status"] == "disconnected"
    assert reply["output"] == "unknown"
    assert "could not be written" in reply["error"]
    assert all(b.get("on") is not False for b in receiver.bodies() if b.get("finished"))
    assert dps150_mcp._psu is None


def test_disconnect_from_a_silent_supply_does_not_say_off(receiver):
    psu = _mock_psu()
    _connect(psu)
    psu.seconds_since_rx.return_value = 12.0
    psu.disconnect.return_value = True        # written, but nothing says the supply got it
    reply = json.loads(dps150_mcp.disconnect())
    assert reply["output"] == "unknown"
    assert "sent nothing for 12.0 s" in reply["error"]
    assert reply["link_lost"]["silent_s"] == 12.0
    last = receiver.bodies()[-1]
    assert last["on"] is None and last["link"] == "lost" and last["finished"] is True


def test_disconnect_says_off_when_written_on_a_live_link(receiver):
    psu = _mock_psu()
    _connect(psu)
    psu.disconnect.return_value = True
    reply = json.loads(dps150_mcp.disconnect())
    assert reply == {"status": "disconnected", "output": "off"}


def test_connect_to_a_silent_supply_is_an_error(receiver):
    psu = _mock_psu()
    psu.connect.side_effect = IOError("No answer from the supply on COMX")
    with pytest.raises(IOError):
        _connect(psu)
    assert dps150_mcp._psu is None
    assert dps150_mcp._reporter is None
