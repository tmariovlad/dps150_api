"""The library knows when the supply last sent anything, and connect() refuses a supply that says nothing.

The supply pushes telemetry on its own (V/I/P about every 500 ms, even idle), so a long silence while
the telemetry thread runs means the link is gone: once on a real DPS-150 it went mute on serial until
its USB cable was replugged, while every write still "succeeded".
"""

import time
from unittest.mock import MagicMock, patch

import pytest

import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from dps150 import DPS150, build_packet, HEADER_RX, CMD_READ, CMD_WRITE, REG_OUTPUT_STATE
from test_io_lock import TimedSerial

TELEMETRY = build_packet(HEADER_RX, CMD_READ, REG_OUTPUT_STATE, b"\x01")


def _psu(script):
    with patch("dps150.serial.Serial"):
        psu = DPS150("COMX")
    psu._ser = TimedSerial(script)
    return psu


def test_nothing_received_yet_is_none():
    assert _psu(lambda pkt: []).seconds_since_rx() is None


def test_an_answer_counts_as_received():
    psu = _psu(lambda pkt: [(0.01, TELEMETRY)])
    psu._send_and_recv(CMD_READ, REG_OUTPUT_STATE, b"\x00", wait=0.05)
    assert psu.seconds_since_rx() < 0.5


def test_telemetry_counts_as_received_and_silence_grows():
    psu = _psu(lambda pkt: [(0.05, TELEMETRY)])
    psu.start_telemetry(lambda d: None)
    try:
        psu._send(CMD_WRITE, REG_OUTPUT_STATE, b"\x01")      # no answer read: the telemetry thread gets the push
        deadline = time.monotonic() + 2.0
        while psu.seconds_since_rx() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        first = psu.seconds_since_rx()
        assert first is not None and first < 0.2         # the push was just read
        time.sleep(0.3)
        assert psu.seconds_since_rx() >= first + 0.25
    finally:
        psu.stop_telemetry()


def _open_psu():
    with patch("dps150.serial.Serial"):
        psu = DPS150("COMX")
    psu._ser = MagicMock(is_open=True)
    psu._send_and_recv = MagicMock()
    return psu


def test_disconnect_says_whether_the_switch_off_was_written():
    psu = _open_psu()
    assert psu.disconnect() is True
    psu = _open_psu()
    psu.output_off = MagicMock(side_effect=PermissionError(13, "The device does not recognize the command."))
    assert psu.disconnect() is False          # the port still gets closed
    assert psu._ser is None
    assert DPS150("COMX").disconnect() is None   # no port was open


def test_connect_refuses_a_supply_that_says_nothing():
    mute = TimedSerial(lambda pkt: [])
    with patch("dps150.serial.Serial", return_value=mute):
        psu = DPS150("COMX")
        with pytest.raises(IOError, match="No answer"):
            psu.connect()
    assert mute.is_open is False
