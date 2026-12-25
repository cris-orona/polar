"""Weekly figures for the «Pedir cambios» digest: plain SQL and log counts, no model.

`figures(conn, start, end)` reads one window [start, end) in local time (`POLAR_TZ`, default UTC) and returns a dict.
`requests.created_at` is UTC, so the window is moved to UTC before the query. A card belongs to the week it was
created in. Canary cards (requester ends in `canary`) are in no figure except their own count.
`render(this, before)` makes the short Spanish block the digest prints before the corrections.

Read only: it opens the agent-bus DB and `polar.log` for reading and never writes. A missing source gives None
(printed «sin dato»), never an error.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from polar import db
from polar.tasks import has_session, reads_own_cards

ISO = "%Y-%m-%dT%H:%M:%SZ"
KINDS = ("decision", "reply", "questions", "report", "email")
KIND_NAMES = {"decision": "decisión", "reply": "respuesta", "questions": "preguntas", "report": "informe",
              "email": "correo"}
# `via` values that a button writes and that mean «one tap, no text»: a follow-up (`next`, core.on_next) and the
# group Go (`group`, core). Any other `via`, or none, with `instructions` is text the owner typed.
ONE_TAP_VIA = ("next", "group")
GOAL_RATE = 8.0                          # «Pedir cambios» goal: under 8 % of the cards
LOST_WINDOW = timedelta(minutes=30)      # a task made this soon after the decision holds the owner's text
SLOW_DELIVERY_S = 300
MXLOG = "%Y-%m-%d %H:%M:%S"              # polar.log stamps are host local time, the zone of `POLAR_TZ`

Day = Union[str, datetime]


def _tz() -> Any:
    """The zone of the weekly window: `POLAR_TZ`, default UTC."""
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(os.environ.get("POLAR_TZ") or "UTC")
    except Exception:
        return timezone.utc


def _to_utc(local: datetime) -> datetime:
    """A naive local time as a naive UTC time."""
    return local.replace(tzinfo=_tz()).astimezone(timezone.utc).replace(tzinfo=None)


def _mx(value: Day) -> datetime:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    return datetime.strptime(value[:19].replace("T", " ") if len(value) > 10 else value + " 00:00:00", MXLOG)


def window(start: Day, end: Day) -> Tuple[str, str, str, str]:
    """(utc_start, utc_end, mx_start, mx_end) strings for local times start and end."""
    s, e = _mx(start), _mx(end)
    return (_to_utc(s).strftime(ISO), _to_utc(e).strftime(ISO), s.strftime(MXLOG), e.strftime(MXLOG))


def last_monday(now: Optional[datetime] = None) -> datetime:
    """The latest Monday 00:00 local time that is not after `now` (naive local time)."""
    mx = (now or datetime.now(timezone.utc)).astimezone(_tz()).replace(tzinfo=None)
    return (mx - timedelta(days=mx.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


def _parse(ts: Optional[str]) -> Optional[datetime]:
    try:
        return datetime.strptime(ts or "", ISO)
    except ValueError:
        return None


def _pct(values: Sequence[float], p: float) -> Optional[float]:
    """Value at index int(p * n) of the sorted list (the method of the baseline reading)."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(p * len(ordered)))]


def _result(raw: Optional[str]) -> Dict[str, Any]:
    try:
        out = json.loads(raw or "")
    except ValueError:
        return {}
    return out if isinstance(out, dict) else {}


def is_correction(res: Dict[str, Any]) -> bool:
    """The owner typed a change request: `instructions` is there and `via` is not a one-tap button."""
    return "instructions" in res and res.get("via") not in ONE_TAP_VIA


def is_one_tap(res: Dict[str, Any]) -> bool:
    return "instructions" in res and res.get("via") in ONE_TAP_VIA


def _rate(part: int, whole: int) -> Optional[float]:
    return round(100.0 * part / whole, 1) if whole else None


def _lost(conn: Any, row: Dict[str, Any], res: Dict[str, Any]) -> bool:
    """An owner revise on a card nobody reads, with no task that holds the text."""
    if row["status"] != "revise" or "by" in res or not is_correction(res) or has_session(row["requester"]) \
            or reads_own_cards(row):
        return False
    decided = _parse(row["decided_at"])
    if decided is None:
        return True
    text = str(res.get("instructions") or "").strip()[:40]
    after = (decided + LOST_WINDOW).strftime(ISO)   # same format as tasks.created_at and decided_at
    for t in conn.execute("SELECT msg_ts, thread_ts, text, created_at FROM tasks WHERE kind='task' "
                          "AND created_at >= ? AND created_at <= ?", (row["decided_at"], after)):
        if t[0] == "card:" + row["id"] or (row["dm_ts"] and t[1] == row["dm_ts"]):
            return False
        if row["id"] in (t[2] or "") or (text and text in (t[2] or "")):
            return False
    # A task tied to the card by id or thread counts at any time, not only inside the 30 minutes.
    tied = conn.execute("SELECT 1 FROM tasks WHERE kind='task' AND (msg_ts = ? OR (? != '' AND thread_ts = ?)) "
                        "LIMIT 1", ("card:" + row["id"], row["dm_ts"] or "", row["dm_ts"] or "")).fetchone()
    return tied is None


def _cards(conn: Any, s_utc: str, e_utc: str) -> Dict[str, Any]:
    cols = ("id", "kind", "status", "requester", "created_at", "decided_at", "title", "dm_ts", "result_json")
    rows = [dict(zip(cols, r)) for r in conn.execute(
        "SELECT " + ", ".join(cols) + " FROM requests WHERE created_at >= ? AND created_at < ?", (s_utc, e_utc))]
    out: Dict[str, Any] = {"canary": 0, "cards": 0, "by_kind": {}, "corrections": 0, "corr_by_kind": {},
                           "one_tap": 0, "respond_notes": 0, "hidden": 0, "lost": 0}
    decide: List[float] = []
    for r in rows:
        if (r["requester"] or "").strip().endswith("canary"):
            out["canary"] += 1
            continue
        res = _result(r["result_json"])
        kind = r["kind"]
        out["cards"] += 1
        out["by_kind"][kind] = out["by_kind"].get(kind, 0) + 1
        if is_correction(res):
            out["corrections"] += 1
            out["corr_by_kind"][kind] = out["corr_by_kind"].get(kind, 0) + 1
        elif is_one_tap(res):
            out["one_tap"] += 1
        elif res.get("respond_note") and "instructions" not in res:
            out["respond_notes"] += 1
        if r["status"] in ("skipped", "failed"):
            out["hidden"] += 1
        if _lost(conn, r, res):
            out["lost"] += 1
        if r["status"] in ("sent", "chosen", "answered") and kind != "report":
            a, b = _parse(r["created_at"]), _parse(r["decided_at"])
            if a and b:
                decide.append((b - a).total_seconds() / 60.0)
    non_report = out["cards"] - out["by_kind"].get("report", 0)
    corr_non_report = out["corrections"] - out["corr_by_kind"].get("report", 0)
    out["rate"] = _rate(out["corrections"], out["cards"])
    out["rate_no_report"] = _rate(corr_non_report, non_report)
    out["rate_by_kind"] = {k: _rate(out["corr_by_kind"].get(k, 0), out["by_kind"].get(k, 0)) for k in KINDS}
    p50, p90 = _pct(decide, 0.5), _pct(decide, 0.9)
    out["decide_p50"] = round(p50, 1) if p50 is not None else None
    out["decide_p90"] = round(p90, 1) if p90 is not None else None
    return out


def default_bus_db() -> Path:
    return Path(os.environ.get("AGENT_BUS_DB") or os.path.expanduser("~/.local/state/agent-bus/bus.db"))


def _delivery(s_utc: str, e_utc: str, bus_db: Optional[Path]) -> Optional[Dict[str, Any]]:
    path = Path(bus_db) if bus_db else default_bus_db()
    if not path.exists():
        return None
    try:
        bus = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        try:
            rows = bus.execute("SELECT created_at, done_at FROM deliveries WHERE source='polar-notify' "
                               "AND done_at IS NOT NULL AND created_at >= ? AND created_at < ?",
                               (s_utc, e_utc)).fetchall()
        finally:
            bus.close()
    except sqlite3.Error:
        return None
    secs = []
    for a, b in rows:
        x, y = _parse(a), _parse(b)
        if x and y:
            secs.append((y - x).total_seconds())
    return {"n": len(secs), "p50": _pct(secs, 0.5), "p90": _pct(secs, 0.9),
            "slow": sum(1 for v in secs if v > SLOW_DELIVERY_S)}


_STAMP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ ")


# webapi answers 409 «La tarjeta ya no está abierta» or «La tarjeta ya cambió» to a repeat tap.
_REPEAT = re.compile(r" 409: La tarjeta (ya no está abierta|ya cambió)")


def _log(mx_start: str, mx_end: str, log_path: Optional[Path]) -> Optional[Dict[str, int]]:
    """Count the log lines of one window. A line with no stamp (a traceback line) belongs to the last stamp above."""
    path = Path(log_path) if log_path else db.data_dir() / "polar.log"
    if not path.exists():
        return None
    out = {"expired": 0, "modal": 0, "restarts": 0, "web_failed": 0, "web_repeat": 0, "web_closed": 0}
    inside, in_post = False, False
    with open(path, errors="replace") as fh:
        for line in fh:
            m = _STAMP.match(line)
            if m:
                inside = mx_start <= m.group(1) < mx_end
            if not inside:
                continue
            if "expired_trigger_id" in line:
                out["expired"] += 1
            if "modal did not open" in line:
                out["modal"] += 1
            if "polar serving" in line:
                out["restarts"] += 1
            if "web action failed:" in line:
                out["web_failed"] += 1
            elif "web tap failed:" in line:
                # A tap on a card that was already decided or replaced is a repeat tap, not a failure.
                out["web_repeat" if _REPEAT.search(line) else "web_failed"] += 1
            # A client that closed the connection after the answer was stored: BrokenPipeError inside do_POST.
            if line.startswith("Traceback (most recent"):
                in_post = False
            elif "in do_POST" in line:
                in_post = True
            elif in_post and line.startswith("BrokenPipeError"):
                out["web_closed"] += 1
                in_post = False
    out["expired"] //= 2          # one dead click writes the line twice
    return out


def figures(conn: Any, start: Day, end: Day, bus_db: Optional[Path] = None,
            log_path: Optional[Path] = None) -> Dict[str, Any]:
    """All the weekly figures for the local window [start, end). `start`/`end`: «YYYY-MM-DD» or datetime."""
    s_utc, e_utc, mx_s, mx_e = window(start, end)
    out = _cards(conn, s_utc, e_utc)
    out["delivery"] = _delivery(s_utc, e_utc, bus_db)
    log = _log(mx_s, mx_e, log_path)
    out["log"] = log
    out["window"] = (mx_s, mx_e)
    return out


def two_weeks(conn: Any, now: Optional[datetime] = None, bus_db: Optional[Path] = None,
              log_path: Optional[Path] = None, week_end: Optional[Day] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """The last full week (Monday to Monday, local time) and the week before it."""
    end = _mx(week_end) if week_end is not None else last_monday(now)
    mid, begin = end - timedelta(days=7), end - timedelta(days=14)
    return figures(conn, mid, end, bus_db, log_path), figures(conn, begin, mid, bus_db, log_path)


# ---- text ----

def _n(v: Optional[int]) -> str:
    return "sin dato" if v is None else str(v)


def _p(v: Optional[float]) -> str:
    return "sin dato" if v is None else "%.1f %%" % v


def _m(v: Optional[float]) -> str:
    return "sin dato" if v is None else "%.1f" % v


def _s(v: Optional[float]) -> str:
    return "sin dato" if v is None else "%d s" % round(v)


def _pair(a: str, b: str) -> str:
    return "%s | %s" % (a, b)


def _goal(value: Optional[float], limit: Optional[float] = None) -> str:
    if value is None:
        return ""
    ok = value == 0 if limit is None else value < limit
    return " · %s · %s" % ("meta 0" if limit is None else "meta < %d %%" % limit, "cumple" if ok else "no cumple")


def _lg(fig: Dict[str, Any], key: str) -> Optional[int]:
    return fig["log"][key] if fig.get("log") else None


def _dead(fig: Dict[str, Any]) -> Optional[int]:
    """Dead clicks on the Slack path: the expired-trigger lines (two per click) plus «modal did not open»."""
    if not fig.get("log"):
        return None
    return fig["log"]["expired"] + fig["log"]["modal"]


def _delivery_line(fig: Dict[str, Any]) -> str:
    d = fig.get("delivery")
    if not d or not d["n"]:
        return "sin dato"
    return "mitad %s, 9 de cada 10 %s, %d de %d pasan de 5 min" % (_s(d["p50"]), _s(d["p90"]), d["slow"], d["n"])


def _last_day(end: str) -> str:
    """The inclusive last day of a window whose end is exclusive."""
    return (datetime.strptime(end[:10], "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")


def render(this: Dict[str, Any], before: Dict[str, Any]) -> str:
    a, b = this, before
    kinds = " · ".join("%s %s" % (KIND_NAMES[k], _pair(_n(a["by_kind"].get(k, 0)), _n(b["by_kind"].get(k, 0))))
                       for k in KINDS)
    rates = " · ".join("%s %s" % (KIND_NAMES[k], _pair(_p(a["rate_by_kind"][k]), _p(b["rate_by_kind"][k])))
                       for k in KINDS)
    lines = [
        "Cifras de la semana del %s al %s (hora local) · esta semana | semana anterior"
        % (a["window"][0][:10], _last_day(a["window"][1])),
        "Tarjetas: %s · de prueba, aparte: %s" % (_pair(_n(a["cards"]), _n(b["cards"])),
                                                   _pair(_n(a["canary"]), _n(b["canary"]))),
        "Por tipo: " + kinds,
        "Pedir cambios reales: %s · sobre todas las tarjetas %s%s"
        % (_pair(_n(a["corrections"]), _n(b["corrections"])), _pair(_p(a["rate"]), _p(b["rate"])),
           _goal(a["rate"], GOAL_RATE)),
        "Pedir cambios sin contar informes: %s" % _pair(_p(a["rate_no_report"]), _p(b["rate_no_report"])),
        "Pedir cambios por tipo: " + rates,
        "Toques de seguimiento: %s · notas de «Responder» sin cambios: %s"
        % (_pair(_n(a["one_tap"]), _n(b["one_tap"])), _pair(_n(a["respond_notes"]), _n(b["respond_notes"]))),
        "Tarjetas escondidas (saltadas o fallidas): %s%s"
        % (_pair(_n(a["hidden"]), _n(b["hidden"])), _goal(a["hidden"])),
        "Textos tuyos perdidos en tarjetas sin sesión: %s%s"
        % (_pair(_n(a["lost"]), _n(b["lost"])), _goal(a["lost"])),
        "Minutos para decidir (mitad / 9 de cada 10): %s"
        % _pair("%s / %s" % (_m(a["decide_p50"]), _m(a["decide_p90"])),
                "%s / %s" % (_m(b["decide_p50"]), _m(b["decide_p90"]))),
        "Entrega de tu respuesta a la sesión: %s | %s" % (_delivery_line(a), _delivery_line(b)),
        "Clics sin efecto en Slack: %s%s" % (_pair(_n(_dead(a)), _n(_dead(b))), _goal(_dead(a))),
        "Reinicios del servicio: %s" % _pair(_n(_lg(a, "restarts")), _n(_lg(b, "restarts"))),
        "Toques fallidos en la web: %s%s · repetidos sobre una tarjeta ya decidida: %s"
        " · conexión cerrada (no es fallo): %s"
        % (_pair(_n(_lg(a, "web_failed")), _n(_lg(b, "web_failed"))), _goal(_lg(a, "web_failed")),
           _pair(_n(_lg(a, "web_repeat")), _n(_lg(b, "web_repeat"))),
           _pair(_n(_lg(a, "web_closed")), _n(_lg(b, "web_closed")))),
    ]
    return "\n".join(lines) + "\n"


def block(conn: Any, now: Optional[datetime] = None, **kw: Any) -> str:
    """The digest block. It never raises: a failure prints one line, so the digest still goes out."""
    try:
        return render(*two_weeks(conn, now, **kw))
    except Exception as exc:   # the digest must not stop for a figure
        return "Cifras de la semana: sin dato (%s)\n" % type(exc).__name__
