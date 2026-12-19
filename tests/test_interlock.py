"""InterlockReporter: the supply state goes to the receiver; the receiver's latched
alarm switches the output off."""

import time

import pytest

import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from dps150_interlock import InterlockReporter, interlock_url_from_env, OWNER
from fake_receiver import FakeReceiver, closed_port_url, ALARM


@pytest.fixture
def receiver():
    r = FakeReceiver()
    yield r
    r.close()


class Switch:
    def __init__(self, fail=False):
        self.calls = 0
        self.fail = fail

    def __call__(self):
        self.calls += 1
        if self.fail:
            raise IOError("port gone")


def test_url_from_env_is_off_unless_set():
    assert interlock_url_from_env({}) is None
    assert interlock_url_from_env({"DPS150_INTERLOCK_URL": ""}) is None
    assert interlock_url_from_env({"DPS150_INTERLOCK_URL": "0"}) is None
    assert interlock_url_from_env({"DPS150_INTERLOCK_URL": "off"}) is None
    # the full endpoint, path included, as given
    assert interlock_url_from_env({"DPS150_INTERLOCK_URL": " http://h:1/report "}) == "http://h:1/report"


def test_posts_to_the_url_as_given(receiver):
    r = InterlockReporter(receiver.url, Switch())
    r.update(on=False)
    r.report()
    assert [path for path, _ in receiver.posts] == [receiver.path]


def test_reports_state_with_owner(receiver):
    r = InterlockReporter(receiver.url, Switch())
    r.update(on=True, v=1.5, i=0.07)
    assert r.report() is None
    assert receiver.bodies() == [{"on": True, "v": 1.5, "i": 0.07, "owner": OWNER}]


def test_nothing_sent_before_the_output_state_is_known(receiver):
    r = InterlockReporter(receiver.url, Switch())
    r.update(v=1.5)
    r.report()
    assert receiver.bodies() == []


def test_telemetry_fills_the_state(receiver):
    r = InterlockReporter(receiver.url, Switch())
    r.on_telemetry({"output_on": False})
    r.on_telemetry({"output_voltage": 12.6, "output_current": 0.5, "output_power": 6.3})
    r.on_telemetry({"temperature": 30.0})
    r.report()
    assert receiver.bodies()[-1] == {"on": False, "v": 12.6, "i": 0.5, "owner": OWNER}


def test_no_receiver_is_not_an_error():
    r = InterlockReporter(closed_port_url(), Switch())
    r.update(on=True)
    t0 = time.monotonic()
    assert r.report() is None
    assert time.monotonic() - t0 < 1.5


def test_alarm_switches_the_output_off_once(receiver):
    sw = Switch()
    r = InterlockReporter(receiver.url, sw)
    r.update(on=True, v=1.5, i=0.07)
    receiver.alarm = ALARM
    assert r.report() == ALARM
    assert sw.calls == 1
    r.report()                      # still latched, output already off
    assert sw.calls == 1
    assert receiver.bodies()[-1]["on"] is False
    cut = r.take_cut()
    assert cut["zone"] == "z1"
    assert r.take_cut() is None


def test_alarm_with_output_off_does_nothing(receiver):
    sw = Switch()
    r = InterlockReporter(receiver.url, sw)
    r.update(on=False)
    receiver.alarm = ALARM
    r.report()
    assert sw.calls == 0
    assert r.take_cut() is None


def test_failed_switch_off_is_retried_and_reported(receiver):
    sw = Switch(fail=True)
    r = InterlockReporter(receiver.url, sw)
    r.update(on=True)
    receiver.alarm = ALARM
    r.report()
    r.report()
    assert sw.calls == 2
    cut = r.take_cut()
    assert "port gone" in cut["switch_off_error"]


def test_latched_alarm_asks_the_receiver_now(receiver):
    r = InterlockReporter(receiver.url, Switch())
    r.update(on=False)
    assert r.latched_alarm() is None
    receiver.alarm = ALARM
    assert r.latched_alarm() == ALARM


def test_heartbeat_reports_until_stopped(receiver):
    r = InterlockReporter(receiver.url, Switch(), interval=0.05)
    r.update(on=True, v=1.0, i=0.1)
    r.start()
    time.sleep(0.4)
    r.stop()
    n = len(receiver.bodies())
    assert n >= 3
    time.sleep(0.2)
    assert len(receiver.bodies()) == n


def test_heartbeat_switches_off_on_alarm(receiver):
    sw = Switch()
    r = InterlockReporter(receiver.url, sw, interval=0.05)
    r.update(on=True)
    r.start()
    receiver.alarm = ALARM
    time.sleep(0.3)
    r.stop()
    assert sw.calls == 1


def test_finish_reports_off_and_finished(receiver):
    # v and i are not known after the switch-off (telemetry has stopped), so they are not the last measured ones
    r = InterlockReporter(receiver.url, Switch())
    r.update(on=True, v=1.0, i=0.1)
    r.finish()
    assert receiver.bodies()[-1] == {"on": False, "v": None, "i": None, "owner": OWNER, "finished": True}


def test_finish_after_a_failed_switch_off_does_not_report_off(receiver):
    r = InterlockReporter(receiver.url, Switch())
    r.update(on=True, v=1.0, i=0.1)
    r.finish(switched_off=False)
    assert receiver.bodies() == []           # the receiver's last state ages out instead


def test_finish_on_a_lost_link_reports_the_lost_link(receiver):
    r = InterlockReporter(receiver.url, Switch(), silence=lambda: 7.0)
    r.update(on=True, v=1.0, i=0.1)
    r.finish()
    last = receiver.bodies()[-1]
    assert last["on"] is None and last["link"] == "lost" and last["finished"] is True


LIM = {"volts": 1.5, "amps": 0.2, "ovp": 2.0, "ocp": 0.25}


def test_limits_go_with_every_report(receiver):
    # read at each report, so a setting changed since the last one is sent
    lim = dict(LIM)
    r = InterlockReporter(receiver.url, Switch(), limits=lambda: dict(lim))
    r.update(on=True, v=1.5, i=0.07)
    r.report()
    lim["amps"] = 0.3
    r.report()
    assert [b["limits"] for b in receiver.bodies()] == [LIM, dict(LIM, amps=0.3)]


def test_partly_known_limits_are_sent_with_nulls(receiver):
    r = InterlockReporter(receiver.url, Switch(), limits=lambda: {"volts": None, "amps": 0.2, "ovp": None, "ocp": None})
    r.update(on=False, v=0.0, i=0.0)
    r.report()
    assert receiver.bodies()[0]["limits"] == {"volts": None, "amps": 0.2, "ovp": None, "ocp": None}


@pytest.mark.parametrize("source", [
    lambda: {"volts": None, "amps": None, "ovp": None, "ocp": None},   # nothing known yet
    lambda: "not a dict",
    lambda: {"amps": "0.2", "volts": True},                             # wrong types are not limits
    lambda: {"amps": float("nan"), "ocp": float("inf")},               # NaN would make the JSON invalid
])
def test_no_known_limits_no_key(receiver, source):
    r = InterlockReporter(receiver.url, Switch(), limits=source)
    r.update(on=True, v=1.5, i=0.07)
    r.report()
    assert receiver.bodies() == [{"on": True, "v": 1.5, "i": 0.07, "owner": OWNER}]


def test_failing_limits_source_still_reports(receiver):
    def boom():
        raise RuntimeError("no")
    r = InterlockReporter(receiver.url, Switch(), limits=boom)
    r.update(on=True, v=1.5, i=0.07)
    r.report()
    assert receiver.bodies() == [{"on": True, "v": 1.5, "i": 0.07, "owner": OWNER}]


@pytest.mark.parametrize("alarm", [False, 0, ""])
def test_a_false_alarm_is_all_clear(receiver, alarm):
    sw = Switch()
    r = InterlockReporter(receiver.url, sw)
    r.update(on=True)
    receiver.alarm = alarm
    assert r.report() is None
    assert sw.calls == 0


def test_a_text_alarm_becomes_a_message(receiver):
    sw = Switch()
    r = InterlockReporter(receiver.url, sw)
    r.update(on=True)
    receiver.alarm = "overheat"
    assert r.report() == {"message": "overheat"}
    assert sw.calls == 1
    assert r.take_cut() == {"message": "overheat"}


@pytest.mark.parametrize("body", [b'["not", "an", "object"]', b'"ok"', b"null", b"not json"])
def test_an_answer_that_is_not_a_json_object_is_no_alarm(receiver, body):
    sw = Switch()
    r = InterlockReporter(receiver.url, sw)
    r.update(on=True)
    receiver.raw = body
    assert r.report() is None
    assert sw.calls == 0


# -- link lost: the supply sends nothing --------------------------------------

def test_a_silent_supply_is_reported_as_link_lost(receiver):
    # the commanded state must not go out as if it were the supply's: the receiver gets "unknown"
    r = InterlockReporter(receiver.url, Switch(), silence=lambda: 5.04, stale_after=3.0)
    r.update(on=True, v=1.0, i=0.0)
    r.report()
    assert receiver.bodies() == [{"on": None, "v": None, "i": None, "link": "lost", "silent_s": 5.0,
                                  "owner": OWNER}]
    assert r.link_lost() == pytest.approx(5.04)


def test_link_lost_is_reported_even_before_the_output_state_is_known(receiver):
    r = InterlockReporter(receiver.url, Switch(), silence=lambda: 9.0)
    r.report()
    assert receiver.bodies()[0]["link"] == "lost"


@pytest.mark.parametrize("silent", [0.4, 2.9, None])
def test_a_supply_heard_recently_or_never_asked_is_not_lost(receiver, silent):
    r = InterlockReporter(receiver.url, Switch(), silence=lambda: silent, stale_after=3.0)
    r.update(on=True, v=1.0, i=0.0)
    r.report()
    assert r.link_lost() is None
    assert receiver.bodies() == [{"on": True, "v": 1.0, "i": 0.0, "owner": OWNER}]
