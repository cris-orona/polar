"""Google Calendar, read only, for Mando's «Brief». Its own token file, so the Gmail token never changes.

The sign-in runs from the web: Mando asks for the consent link, the owner opens it, Google sends the browser to
http://localhost:8765/?code=… (nothing listens there) and the owner pastes that address back into Mando."""
from __future__ import annotations

import json
import os
import threading
import time
import warnings
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from polar import db

warnings.filterwarnings("ignore", category=FutureWarning)
SCOPES = ["https://www.googleapis.com/auth/calendar.readonly", "https://www.googleapis.com/auth/calendar.events"]
REDIRECT = "http://localhost:8765/"
TZ = "America/Mexico_City"
CACHE_S = 300
BACKOFF_S = 600     # after a failed read, Google is not asked again for this long
LOG_EVERY_S = 3600  # the same cause is logged once an hour
_lock = threading.Lock()
_flow: Dict[str, Any] = {}
_cache: Dict[str, Any] = {}
_failed: Dict[str, Any] = {}    # {"at": time, "exc": the last failure}: the back-off state
_logged: Dict[str, float] = {}  # cause key -> time it was last logged


class NotConnected(Exception):
    pass


def token_path():
    return db.data_dir() / "google-cal-token.json"


def client_path():
    return db.data_dir() / "google-client.json"


def connected() -> bool:
    return token_path().is_file()


def _write(creds: Any) -> None:
    p = token_path()
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(creds.to_json())
    os.chmod(p, 0o600)


def auth_url() -> str:
    if not client_path().is_file():
        raise ValueError("Falta el cliente de Google en Polar.")
    os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")
    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"
    from google_auth_oauthlib.flow import Flow

    flow = Flow.from_client_secrets_file(str(client_path()), scopes=SCOPES, redirect_uri=REDIRECT)
    url, _state = flow.authorization_url(access_type="offline", prompt="consent")
    with _lock:
        _flow["flow"], _flow["at"] = flow, time.time()
    return url


def finish(pasted: str) -> None:
    pasted = (pasted or "").strip()
    if not pasted:
        raise ValueError("Pega la dirección que te dio Google.")
    with _lock:
        flow = _flow.pop("flow", None)
        at = _flow.pop("at", 0)
    if flow is None or time.time() - at > 900:
        raise ValueError("El enlace ya venció. Pide uno nuevo.")
    if "code=" in pasted:
        flow.fetch_token(authorization_response=pasted)
    else:
        flow.fetch_token(code=pasted)
    _write(flow.credentials)
    _cache.clear()
    _failed.clear()  # a new sign-in may fix the cause: try Google again at once


def _creds() -> Any:
    if not connected():
        raise NotConnected()
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    try:
        creds = Credentials.from_authorized_user_file(str(token_path()))
    except (ValueError, OSError):
        raise NotConnected()
    if not creds.valid:
        if not (creds.refresh_token and creds.expired):
            raise NotConnected()
        try:
            creds.refresh(Request())
        except RefreshError:
            raise NotConnected()
        _write(creds)
    return creds


def _mx_day(now: datetime) -> Any:
    from zoneinfo import ZoneInfo  # Python 3.9 has it

    mx = now.astimezone(ZoneInfo(TZ))
    start = mx.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=1)


def shape(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for e in items:
        if e.get("status") == "cancelled":
            continue
        me = next((a for a in e.get("attendees") or [] if a.get("self")), None)
        if me and me.get("responseStatus") == "declined":
            continue
        s, en = e.get("start") or {}, e.get("end") or {}
        out.append({"title": e.get("summary") or "(sin título)", "start": s.get("dateTime") or s.get("date"),
                    "end": en.get("dateTime") or en.get("date"), "all_day": "date" in s and "dateTime" not in s,
                    "meet": bool(e.get("hangoutLink")), "where": (e.get("location") or "")[:80]})
    return out


def cause(exc: BaseException) -> Tuple[str, str]:
    """(key, hint) for a failed read. Only the class and Google's reason code go in: never the text of the error."""
    name = type(exc).__name__
    status = getattr(getattr(exc, "resp", None), "status", None)
    reason = ""
    try:
        err = json.loads(getattr(exc, "content", b"") or b"{}").get("error") or {}
        reason = str((err.get("errors") or [{}])[0].get("reason") or err.get("status") or "")[:40]
    except (ValueError, AttributeError, TypeError):
        pass
    key = ":".join(x for x in (name, str(status or ""), reason) if x)
    if reason == "accessNotConfigured":
        hint = "turn on the Google Calendar API in the Google Cloud project of Polar's client (APIs and services, Library)"
    elif status in (401, 403):
        hint = "sign in to the calendar again from the web page (Conectar calendario)"
    else:
        hint = "no action needed if it clears; Google is not asked again for %d minutes" % (BACKOFF_S // 60)
    return key, hint


def log_failure(log: Any, exc: BaseException) -> None:
    """Log a failed read once per cause and hour, with what to do. The web page polls: one outage must not fill the log."""
    key, hint = cause(exc)
    now = time.time()
    if now - _logged.get(key, -LOG_EVERY_S) < LOG_EVERY_S:
        return
    _logged[key] = now
    log.error("calendar read failed (%s): %s. The same cause is not logged again for %d minutes.", key, hint,
              LOG_EVERY_S // 60)


def today(fetch: Optional[Any] = None) -> Dict[str, Any]:
    """Today's events (Mexico City). {"connected": False} when there is no token.

    A read that fails is not retried for BACKOFF_S: the same failure comes back at once, without a call to Google."""
    if not connected() and fetch is None:
        return {"connected": False, "events": []}
    hit = _cache.get("today")
    if hit and time.time() - hit[0] < CACHE_S and fetch is None:
        return hit[1]
    at, failed = _failed.get("at"), _failed.get("exc")  # one snapshot: another thread may clear _failed at any time
    if failed is not None and at is not None and time.time() - at < BACKOFF_S:
        raise failed.with_traceback(None)  # no growing traceback, no frame (and its credentials) kept alive
    start, end = _mx_day(datetime.now(timezone.utc))
    try:
        if fetch is None:
            from googleapiclient.discovery import build

            svc = build("calendar", "v3", credentials=_creds(), cache_discovery=False)
            fetch = lambda: svc.events().list(calendarId="primary", timeMin=start.isoformat(), timeMax=end.isoformat(),  # noqa: E731
                                              singleEvents=True, orderBy="startTime", maxResults=30, timeZone=TZ).execute()
        out = {"connected": True, "events": shape(fetch().get("items") or [])}
    except NotConnected:
        raise  # no call to Google was made: nothing to back off from
    except Exception as exc:
        _failed.update(at=time.time(), exc=exc.with_traceback(None))
        raise
    _failed.clear()
    _cache["today"] = (time.time(), out)
    return out


def free_slots(busy: Dict[str, List[Tuple[datetime, datetime]]], start: datetime, end: datetime,
               minutes: int, day_from: int = 9, day_to: int = 19) -> List[Tuple[datetime, datetime]]:
    """Windows of at least `minutes` inside [start, end] (Mexico City hours day_from..day_to) where nobody is busy."""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(TZ)
    spans = sorted((max(s, start), min(e, end)) for v in busy.values() for s, e in v if e > start and s < end)
    out: List[Tuple[datetime, datetime]] = []
    day = start.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    while day < end:
        lo = max(day.replace(hour=day_from), start)
        hi = min(day.replace(hour=day_to), end)
        cur = lo
        for s, e in spans:
            if e <= cur or s >= hi:
                continue
            if s - cur >= timedelta(minutes=minutes):
                out.append((cur, s))
            cur = max(cur, e)
        if hi - cur >= timedelta(minutes=minutes):
            out.append((cur, hi))
        day += timedelta(days=1)
    return out


def busy(emails: List[str], start: datetime, end: datetime, query: Optional[Any] = None) -> Dict[str, Any]:
    """Free/busy of the owner and of the given people (read only: Google shows only busy blocks, no titles).

    {email: {"busy": [(start, end)], "error": code or None}}. A person who does not share free/busy comes back with an error."""
    if query is None:
        from googleapiclient.discovery import build

        svc = build("calendar", "v3", credentials=_creds(), cache_discovery=False)
        query = lambda body: svc.freebusy().query(body=body).execute()  # noqa: E731
    ids = ["primary"] + [e for e in emails if e]
    res = query({"timeMin": start.isoformat(), "timeMax": end.isoformat(), "timeZone": TZ,
                 "items": [{"id": i} for i in ids]})
    out: Dict[str, Any] = {}
    for key, val in (res.get("calendars") or {}).items():
        errs = val.get("errors") or []
        spans = [(datetime.fromisoformat(b["start"].replace("Z", "+00:00")),
                  datetime.fromisoformat(b["end"].replace("Z", "+00:00"))) for b in val.get("busy") or []]
        out[key] = {"busy": spans, "error": (errs[0].get("reason") if errs else None)}
    return out


class NeedsWriteScope(Exception):
    pass


def can_write() -> bool:
    try:
        return "https://www.googleapis.com/auth/calendar.events" in (_creds().scopes or [])
    except NotConnected:
        return False


def invite(title: str, start: datetime, minutes: int, attendees: List[str], description: str = "",
           meet: bool = True, insert: Optional[Any] = None) -> Dict[str, Any]:
    """Create one event on the owner's primary calendar and send the invitation by Google.

    Needs the calendar.events scope (sign in again from Mando after the scope was added)."""
    body: Dict[str, Any] = {
        "summary": title, "description": description,
        "start": {"dateTime": start.isoformat(), "timeZone": TZ},
        "end": {"dateTime": (start + timedelta(minutes=minutes)).isoformat(), "timeZone": TZ},
        "attendees": [{"email": a} for a in attendees],
    }
    if meet:
        body["conferenceData"] = {"createRequest": {"requestId": "polar-%d" % int(time.time()),
                                                    "conferenceSolutionKey": {"type": "hangoutsMeet"}}}
    if insert is None:
        if not can_write():
            raise NeedsWriteScope()
        from googleapiclient.discovery import build

        svc = build("calendar", "v3", credentials=_creds(), cache_discovery=False)
        insert = lambda b: svc.events().insert(calendarId="primary", body=b, sendUpdates="all",  # noqa: E731
                                               conferenceDataVersion=1).execute()
    ev = insert(body)
    return {"id": ev.get("id"), "link": ev.get("htmlLink"), "meet": ev.get("hangoutLink")}
