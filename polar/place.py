"""Where a task runs when nobody said it: the laptop when it has room, else the server.

Two readings, no state: `level` (the words that tie a task to the server, or make it the better place) and `read_room`
(what `agent-bus laptop-room --json` says of the laptop). `Tasks` applies them when a task enters the queue."""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Tuple

from polar import blocks

log = logging.getLogger("polar")

ROOM_TIMEOUT = 3  # seconds: a slow answer is «no room»
# TIED: only the server can run it, so the task never goes to the laptop. A task that needs the browser of the owner
# is not guessed here: the router gives its place. Your own words: POLAR_PLACE_TIED (see `_own`).
_HOME = r"(?:~|\$HOME|/(?:Users|home)/[\w.-]+)/"
_LIVE = r"(?<![\w/])" + _HOME
TIED = tuple(re.compile(r"(?<![\w-])(?:%s)(?![\w-])" % p, re.I) for p in (
    r"prod-op",
    # the release desk as the thing to run or look at, not «lo promueve el release desk»
    r"(?:corr[ea]|arranca|reinicia|revisa|arregla|run|restart|check|fix)\s+(?:el\s+|the\s+)?release desk",
    r"release desk\s+(?:no\s+|se\s+)?(?:tiene|est[aá]|sigue|fall[aó]|ator[oó]|par[oó]|is|has|failed|stopped)",
)) + (
    # `~/polar/bin/polar` is the command that Polar itself writes in many texts
    re.compile(_LIVE + r"(?:polar(?!/bin/polar\b)|release-desk)(?![\w-])"),
)


def _own(name: str) -> Tuple[re.Pattern, ...]:
    """The owner's own words: the env value `name` is one regular expression (`a|b`), read with no case. Empty or
    broken: none. Keep it simple: it runs on the whole text of a task."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return ()
    try:
        return (re.compile(r"(?<![\w-])(?:%s)(?![\w-])" % raw, re.I),)
    except re.error:
        log.warning("%s is not a regular expression: ignored", name)
        return ()


def _prefers() -> Tuple[re.Pattern, ...]:
    """PREFERS: work on what lives on the server. It goes there, but a full server may still pass it to the laptop.
    The name of the web app can be a common word too («mando»): in lower case only after «en» or «de», or next to
    «polar» with a «/». Your own words: POLAR_PLACE_PREFERS. The server name: POLAR_SERVER_NAME."""
    app = re.escape(blocks.APP_NAME)
    low = re.escape(blocks.APP_NAME.lower())
    server = (os.environ.get("POLAR_SERVER_NAME") or "").strip()
    named = (re.compile(r"(?<![\w-])%s(?![\w-])" % re.escape(server).replace(r"\-", "[- ]"), re.I),) if server else ()
    return named + _own("POLAR_PLACE_PREFERS") + (
        re.compile(r"(?<![\w/-])agent-bus(?![\w-])(?! (?:claim|deliver|handoff|initiatives?|look|note|notmine|owners|park|who)\b)"),
        re.compile(r"(?<![\w-])(?:Polar|%s(?! (?:a|al|el|la|los|las|lo|un|una|mi|tu|esto|este|esta)\b))(?![\w-])" % app),
        re.compile(r"\b(?:en|de) (?:polar|%s)\b(?! (?:a|al|el|la|los|las|un|una|general|de)\b)" % low),
        re.compile(r"(?<![\w/-])(?:polar|%s) ?/ ?(?:polar|%s)(?![\w/.-])" % (low, low)),
    )


def _noise() -> re.Pattern:
    """Where a task came from, where its answer goes and how sessions talk say nothing of the work: they leave the
    text before PREFERS."""
    app = r"(?:%s|Polar)\b" % re.escape(blocks.APP_NAME)
    return re.compile("|".join((
        r"\[Tarjeta de Polar [^\]]{0,800}\]",
        r"\bdesde " + app,
        r"\b(?:pidi[oó]|pedido|pregunt[oó]|dijo|escribi[oó])\b[^.\n]{0,25}?\sen " + app,
        r"\b(?:tarjetas?|preguntas?|respuestas?|mensajes?|decisi[oó]n(?:es)?|informes?|cards?)\b[^.\n]{0,30}?\s(?:(?:de|en|in|on)\s+)?Polar\b"
        r"(?! ?/)",
        r"\b(?:pon(?:er|lo|la)?|deja(?:r|lo|la)?) en Polar\b",
        r"\bPolar (?:(?:decision|reply|questions?) )?cards?\b",
        r"\b(?:en|por) agent-bus (?=antes)",
    )), re.I)


def level(text: str) -> str:
    """`tied` (only the server can run it), `prefers` (it works on what lives there) or '' (any machine)."""
    text = text or ""
    if any(p.search(text) for p in TIED + _own("POLAR_PLACE_TIED")):
        return "tied"
    text = _noise().sub(" ", text)
    return "prefers" if any(p.search(text) for p in _prefers()) else ""


def read_room(sh: Callable[..., Any], bus_bin: str) -> Dict[str, Any]:
    """{ok, why, free, at}: may a task go to the laptop now, how many places it has left and when that was measured.
    Never raises. An exit code, a timeout, a missing command or odd output are «no»."""
    no = {"ok": False, "why": "no pude ver si la laptop tiene lugar", "free": 0, "at": ""}
    try:
        rc, out = sh([bus_bin, "laptop-room", "--json"], ROOM_TIMEOUT)
        d = json.loads(out or "")
    except Exception:  # noqa: BLE001 - a task must be created also when the bus is broken
        return no
    if not isinstance(d, dict):
        return no
    why = " ".join(d["why"].split())[:80] if isinstance(d.get("why"), str) else ""
    if rc != 0 or d.get("available") is not True:
        return dict(no, why=why or no["why"])
    room = d.get("room") if isinstance(d.get("room"), dict) else {}
    used, limit = _int(room.get("polar_tasks")), _int(room.get("polar_limit", room.get("limit")))
    if used is None or limit is None:
        return no
    return {"ok": True, "why": "Laptop libre", "free": limit - used, "at": _iso(room.get("measured_at") or d.get("at"))}


def laptop_gone(sh: Callable[..., Any], bus_bin: str, seconds: float) -> bool:
    """True only when the bus says that the laptop has sent no beat for `seconds` or more (or never sent one). A bus
    that does not answer is «no»."""
    try:
        rc, out = sh([bus_bin, "laptop-room", "--json"], ROOM_TIMEOUT)
        d = json.loads(out or "")
        if rc != 0 or d.get("available") is not False:
            return False
        if d.get("code") == "no_beat":
            return True
        seen = _iso(d.get("at"))
        return d.get("code") == "away" and bool(seen) and (
            datetime.now(timezone.utc) - datetime.fromisoformat(seen.replace("Z", "+00:00"))).total_seconds() >= seconds
    except Exception:  # noqa: BLE001 - any doubt leaves the task with the laptop
        return False


def _int(v: Any) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _iso(v: Any) -> str:
    """`v` in the time format of the tasks table, or '' when it is no time."""
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return ""
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
