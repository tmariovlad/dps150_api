"""A command's response must not be read by the telemetry thread.

The device pushes telemetry on its own (V/I/P about every 500 ms, output
state and protection when they change). While a command waits for its
answer, the telemetry thread polls the same port every 50 ms; without one
lock around write -> wait -> read it takes the answer and the command sees
nothing.
"""

import threading
import time

import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dps150 import (DPS150, build_packet, HEADER_RX, CMD_READ,
                    REG_OUTPUT_STATE)


class TimedSerial:
    """A serial port whose bytes arrive at given times after a write."""

    def __init__(self, script):
        # script(pkt) -> [(delay_s, bytes)] for what the device sends back
        self._script = script
        self._pending = []
        self._buf = bytearray()
        self._mu = threading.Lock()
        self.is_open = True

    def _move_ready(self):
        now = time.monotonic()
        ready = [p for p in self._pending if p[0] <= now]
        self._pending = [p for p in self._pending if p[0] > now]
        for _, data in sorted(ready):
            self._buf += data

    @property
    def in_waiting(self):
        with self._mu:
            self._move_ready()
            return len(self._buf)

    def read(self, n=1):
        with self._mu:
            self._move_ready()
            out = bytes(self._buf[:n])
            del self._buf[:n]
            return out

    def write(self, pkt):
        now = time.monotonic()
        with self._mu:
            for delay, data in self._script(pkt):
                self._pending.append((now + delay, data))
        return len(pkt)

    def close(self):
        self.is_open = False


def _psu_with(script):
    psu = DPS150("FAKE")
    psu._ser = TimedSerial(script)
    return psu


def test_read_state_keeps_its_answer_while_telemetry_runs(fake_state_packet):
    half = len(fake_state_packet) // 2

    def script(pkt):
        if pkt[2] == 0xFF:
            # the dump arrives in two pieces: one inside the 1 s wait, one after it
            return [(0.1, fake_state_packet[:half]),
                    (1.1, fake_state_packet[half:])]
        return []

    psu = _psu_with(script)
    psu.start_telemetry(lambda d: None)
    try:
        state = psu.read_state()
    finally:
        psu.stop_telemetry()
    assert state is not None
    assert state["output_on"] is True


def test_telemetry_inside_a_response_window_reaches_the_callback(fake_state_packet):
    off = build_packet(HEADER_RX, CMD_READ, REG_OUTPUT_STATE, b"\x00")

    def script(pkt):
        if pkt[2] == 0xFF:
            # the output switched off (button on the device) while the dump was coming
            return [(0.1, off), (0.2, fake_state_packet)]
        return []

    seen = []
    psu = _psu_with(script)
    psu.start_telemetry(seen.append)
    try:
        state = psu.read_state()
        time.sleep(0.2)
    finally:
        psu.stop_telemetry()
    assert state is not None
    assert {"output_on": False} in seen


def test_telemetry_after_a_split_dump_is_dispatched_once(fake_state_packet):
    off = build_packet(HEADER_RX, CMD_READ, REG_OUTPUT_STATE, b"\x00")
    half = len(fake_state_packet) // 2

    def script(pkt):
        if pkt[2] == 0xFF:
            return [(0.05, off), (0.1, fake_state_packet[:half]),
                    (1.1, fake_state_packet[half:] + off)]
        return []

    seen = []
    psu = _psu_with(script)
    psu.start_telemetry(seen.append)
    try:
        state = psu.read_state()
        time.sleep(0.2)
    finally:
        psu.stop_telemetry()
    assert state is not None
    assert seen.count({"output_on": False}) == 2
