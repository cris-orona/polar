"""Loud failures: shell out to an alarm command that does not depend on Polar.

POLAR_ALARM_BIN is the command (a path, or a path plus fixed arguments). Unset or missing: the alarm
is only written to the log. The command is run as `<bin> --key K --title T --text X`, plus `--repeat-min N` or `--clear`.
It runs detached: it can take a long time (a push, then a message), so the caller does not wait for it. It never raises.
"""
from __future__ import annotations

import logging
import os
import shlex
import subprocess
import time
from typing import Deque, Optional
from collections import deque

log = logging.getLogger("polar")


def alarm(key: str, title: str, text: str = "", repeat_min: Optional[int] = None, clear: bool = False) -> bool:
    """Raise one alarm. `repeat_min`: the key stays quiet for that long after it rang. `clear`: the recovery notice
    of `key`; the command sends it only when the key rang. True when the command started: the command itself keeps the
    limit of each key and records only a push that worked, so call it at every look. Never raises."""
    raw = (os.environ.get("POLAR_ALARM_BIN") or "").strip()
    if not raw:
        if not clear:  # a recovery notice is not an alarm: nothing to write
            log.warning("alarm (no POLAR_ALARM_BIN): %s [%s]", title, key)
        return False
    try:
        cmd = shlex.split(raw) + ["--key", key, "--title", title]
        if text:
            cmd += ["--text", text[:400]]
        if clear:
            cmd.append("--clear")
        elif repeat_min:
            cmd += ["--repeat-min", str(repeat_min)]
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return True
    except Exception as exc:  # a broken alarm must not break Polar
        log.error("alarm failed (%s): %s [%s]", type(exc).__name__, title, key)
        return False


class Burst:
    """Count events in a time window. `hit()` is True when `n` events fell inside `seconds`."""

    def __init__(self, n: int = 3, seconds: float = 300.0) -> None:
        self.n, self.seconds = n, seconds
        self.times: Deque[float] = deque()

    def hit(self, now: Optional[float] = None) -> bool:
        now = time.time() if now is None else now
        self.times.append(now)
        while self.times and now - self.times[0] > self.seconds:
            self.times.popleft()
        return len(self.times) >= self.n
