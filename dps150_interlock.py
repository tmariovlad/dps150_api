"""Optional safety interlock: report the DPS-150 state to an HTTP receiver and obey its alarm.

Another program may want to watch the supply and switch it off: a temperature
monitor, a test rig, a dashboard. It cannot open the serial port itself (on
Windows a COM port is opened by one process only), so whoever holds the port
POSTs the state to the receiver's URL; the receiver answers with its latched
alarm, if any. When an alarm is latched and the output is on, the output is
switched off here. The request and answer formats are in the README.

Off unless DPS150_INTERLOCK_URL is set. Nothing here writes to stdout: in the
MCP server stdout is the protocol.
"""

import json
import math
import os
import threading
import urllib.error
import urllib.request
from typing import Callable, Optional

ENV_VAR = "DPS150_INTERLOCK_URL"
OWNER = "mcp dps150"
STALE_AFTER = 3.0   # s of silence from the supply that count as a lost link (it pushes telemetry every ~0.5 s)
LIMIT_KEYS = ("volts", "amps", "ovp", "ocp")   # set voltage, current limit, OVP, OCP (DPS150.limits())


def interlock_url_from_env(env=os.environ) -> Optional[str]:
    """The receiver's full URL from DPS150_INTERLOCK_URL; None (off) when unset, "", "0" or "off"."""
    url = env.get(ENV_VAR, "").strip()
    if url.lower() in ("", "0", "off"):
        return None
    return url


def clean_limits(d) -> Optional[dict]:
    """The four settings as numbers or None; None when none of them is known."""
    if not isinstance(d, dict):
        return None
    out = {}
    for k in LIMIT_KEYS:
        v = d.get(k)
        ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
        out[k] = float(v) if ok else None    # NaN is not valid JSON: the receiver would refuse the state
    return out if any(v is not None for v in out.values()) else None


def normalize_alarm(alarm) -> Optional[dict]:
    """The receiver's alarm as a dict: an object stays as it is, anything else true
    becomes {"message": str(alarm)}; null, false, 0, "" and {} mean all clear."""
    if not alarm:
        return None
    if isinstance(alarm, dict):
        return alarm
    return {"message": str(alarm)}


def post_state(url: str, state: dict, timeout: float) -> tuple[bool, Optional[dict]]:
    """POST the state; (the receiver answered, its latched alarm or None). Never raises."""
    req = urllib.request.Request(url, data=json.dumps(state).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = json.load(r)
    except (OSError, ValueError, urllib.error.URLError):
        return False, None
    if not isinstance(body, dict):      # an answer that is not an object carries no alarm
        return True, None
    return True, normalize_alarm(body.get("alarm"))


class InterlockReporter:
    """Keeps the last known output state, posts it every `interval` seconds and
    switches the output off through `switch_off` when the receiver has an alarm.
    `limits`, when given, returns the settings (DPS150.limits()); it is read at
    every post, so a changed setting goes with the next report.
    `silence`, when given, returns the seconds since the supply last sent anything
    (DPS150.seconds_since_rx()); past `stale_after` the link counts as lost and the
    receiver gets {"on": null, "link": "lost"} instead of the last state, which may
    be only what was commanded."""

    def __init__(self, url: str, switch_off: Callable[[], None], interval: float = 1.0,
                 timeout: float = 0.5, limits: Optional[Callable[[], dict]] = None,
                 silence: Optional[Callable[[], Optional[float]]] = None,
                 stale_after: float = STALE_AFTER):
        self.url = url
        self._switch_off = switch_off
        self._limits = limits
        self._silence = silence
        self.stale_after = stale_after
        self.interval = interval
        self.timeout = timeout
        self._mu = threading.Lock()
        self._state = {"on": None, "v": None, "i": None}
        self._cut: Optional[dict] = None
        self.cuts = 0          # switch-offs (or failed attempts) so far; a sweep compares it with its start
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.reached = False

    # -- state --------------------------------------------------------------

    def update(self, **kw):
        """on (bool), v (volts), i (amps): only the ones given change."""
        with self._mu:
            for k in ("on", "v", "i"):
                if k in kw:
                    self._state[k] = kw[k]

    def on_telemetry(self, d: dict):
        """Callback for DPS150.start_telemetry()."""
        kw = {}
        if "output_on" in d:
            kw["on"] = bool(d["output_on"])
        if "output_voltage" in d:
            kw["v"] = d["output_voltage"]
        if "output_current" in d:
            kw["i"] = d["output_current"]
        if kw:
            self.update(**kw)

    def take_cut(self) -> Optional[dict]:
        """The alarm that switched the output off, once; None if nothing happened since."""
        with self._mu:
            cut, self._cut = self._cut, None
            return cut

    def link_lost(self) -> Optional[float]:
        """Seconds the supply has been silent when that is past stale_after; None while the link is fine."""
        if self._silence is None:
            return None
        try:
            silent = self._silence()
        except Exception:
            return None
        if silent is None or silent <= self.stale_after:
            return None
        return silent

    # -- receiver -----------------------------------------------------------

    def _post(self, extra: Optional[dict] = None) -> Optional[dict]:
        silent = self.link_lost()
        if silent is not None:
            state = {"on": None, "v": None, "i": None, "link": "lost", "silent_s": round(silent, 1),
                     "owner": OWNER}
            if extra:
                state.update(extra)
            reached, alarm = post_state(self.url, state, self.timeout)
            if reached:
                self.reached = True
            return alarm
        with self._mu:
            state = dict(self._state)
        if not isinstance(state["on"], bool):
            return None          # a state without on: true/false says nothing a receiver can act on
        state["owner"] = OWNER
        if self._limits is not None:
            try:
                lim = clean_limits(self._limits())
            except Exception:      # the state still goes: the alarm comes back in its answer
                lim = None
            if lim is not None:
                state["limits"] = lim
        if extra:
            state.update(extra)
        reached, alarm = post_state(self.url, state, self.timeout)
        if reached:
            self.reached = True
        return alarm

    def report(self) -> Optional[dict]:
        """Post the state now; switch the output off if the receiver has an alarm. Returns the alarm."""
        alarm = self._post()
        if alarm is not None and self._state["on"] is True:
            try:
                self._switch_off()
            except Exception as e:      # keep `on`, so the next report tries again
                with self._mu:
                    self._cut = dict(alarm, switch_off_error=str(e))
                    self.cuts += 1
            else:
                with self._mu:
                    self._state["on"] = False
                    self._cut = dict(alarm)
                    self.cuts += 1
                self._post()
        return alarm

    def latched_alarm(self) -> Optional[dict]:
        """Ask the receiver now whether an alarm is latched (None also when it is absent)."""
        return self.report()

    def finish(self, switched_off: bool = True):
        """Last report: the output is off and this owner is done.

        v and i go as null: telemetry has stopped, so the last measured values
        predate the switch-off. When the switch-off could not be sent, nothing
        claims the output is off: the receiver's last state ages out instead
        (on a lost link it still gets the lost-link report)."""
        self.update(on=False if switched_off else None, v=None, i=None)
        self._post({"finished": True})

    # -- heartbeat ----------------------------------------------------------

    def start(self):
        self.stop()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="dps150-interlock", daemon=True)
        self._thread.start()

    def stop(self):
        if self._thread is not None:
            self._stop.set()
            self._thread.join(timeout=self.timeout + self.interval + 1.0)
            self._thread = None

    def _loop(self):
        while not self._stop.wait(self.interval):
            try:
                self.report()
            except Exception:
                pass
