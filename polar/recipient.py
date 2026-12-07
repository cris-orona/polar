"""Who gets a reply card, read once from Slack when the card is first delivered.

The result is a small dict stored in the card's extras_json under "recipient". A client UI shows it.
Every Slack call is allowed to fail: a part that cannot be read is left out. Nothing here raises."""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional

log = logging.getLogger("polar.recipient")

MAX_MEMBERS = 5
MAX_MENTIONS = 20
THREAD_LAST = 3
THREAD_CHARS = 200

_MENTION = re.compile(r"<@([UW][A-Z0-9]+)(?:\|([^>]*))?>")
_CHANNEL = re.compile(r"<#[A-Z0-9]+(?:\|([^>]*))?>")
_SPECIAL = re.compile(r"<!(here|channel|everyone)(?:\|[^>]*)?>")
_LINK = re.compile(r"<(https?://[^|>]+)(?:\|([^>]*))?>")


def _code(exc: Exception) -> str:
    err = getattr(exc, "response", None)
    try:
        return str(err["error"])
    except Exception:
        return type(exc).__name__


def person(client: Any, uid: Optional[str]) -> Dict[str, str]:
    """{"name": real name, "title": job title} of a Slack user. A missing part is left out. Never raises."""
    out: Dict[str, str] = {}
    if not uid:
        return out
    try:
        user = client.users_info(user=uid)["user"]
        prof = user.get("profile") or {}
        name = (user.get("real_name") or prof.get("real_name") or prof.get("display_name") or "").strip()
        title = (prof.get("title") or "").strip()
        if user.get("is_bot") and not name:
            name = (user.get("name") or "").strip()
        if name:
            out["name"] = name
        if title and name:
            out["title"] = title
    except Exception as exc:
        log.warning("recipient user lookup failed: %s", _code(exc))
    return out


def _first(name: Optional[str]) -> str:
    return (name or "").split(" ")[0]


def plain(text: str, names: Dict[str, str]) -> str:
    """Slack markup to plain text: user mentions become @Name, links become their label."""
    text = _MENTION.sub(lambda m: "@" + (names.get(m.group(1)) or m.group(2) or "alguien"), text or "")
    text = _CHANNEL.sub(lambda m: "#" + (m.group(1) or "canal"), text)
    text = _SPECIAL.sub(lambda m: "@" + m.group(1), text)
    text = _LINK.sub(lambda m: m.group(2) or m.group(1), text)
    return " ".join(text.split())


def mentions(client: Any, *texts: Optional[str]) -> Dict[str, str]:
    """{user id: real name} for the people tagged (<@U...>) in the texts. An id that cannot be read is left out.

    Display only: a client UI shows these names instead of the codes. Never raises."""
    from polar import inbox
    out: Dict[str, str] = {}
    try:
        ids: List[str] = []
        for text in texts:
            for uid, _ in _MENTION.findall(text or ""):
                if uid not in ids:
                    ids.append(uid)
        for uid in ids[:MAX_MENTIONS]:
            name = inbox.user_name(client, uid)
            if name:
                out[uid] = name
    except Exception as exc:
        log.warning("mention names failed: %s", _code(exc))
    return out


def last_messages(client: Any, msgs: List[Dict[str, Any]], n: int = THREAD_LAST) -> List[Dict[str, str]]:
    """The last n messages of a thread: first name of the author, local time, first 200 characters."""
    from polar import blocks, inbox
    cache: Dict[str, str] = {}

    def name_of(uid: Optional[str]) -> str:
        if uid and uid not in cache:
            try:
                cache[uid] = inbox.user_name(client, uid) or ""
            except Exception:
                cache[uid] = ""
        return cache.get(uid or "", "")

    tail = [m for m in msgs if m.get("text")][-n:]
    for m in tail:  # mentions inside the texts need their names too
        for uid, _ in _MENTION.findall(m.get("text") or ""):
            name_of(uid)
    out = []
    for m in tail:
        who = _first(name_of(m.get("user"))) or m.get("username") or "Alguien"
        out.append({"who": who, "time": blocks.mx_hhmm(m.get("ts")),
                    "text": plain(m.get("text") or "", {u: _first(v) for u, v in cache.items() if v})[:THREAD_CHARS]})
    return out


def _dm_partner(client: Any, channel: str, owner_id: str, info: Optional[Dict[str, Any]],
                msgs: Optional[List[Dict[str, Any]]]) -> Optional[str]:
    """The other person of a DM: from conversations.info when the token may read it, else from who wrote there."""
    if channel.startswith("U"):
        return channel
    uid = (info or {}).get("user")
    if uid:
        return uid
    pool = msgs
    if not pool:
        try:
            pool = client.conversations_history(channel=channel, limit=20).get("messages") or []
        except Exception as exc:
            log.warning("recipient dm history failed: %s", _code(exc))
            pool = []
    return next((m["user"] for m in pool if m.get("user") and m.get("user") != owner_id), None)


def _members(client: Any, channel: str, owner_id: str) -> Dict[str, Any]:
    ids: List[str] = []
    cursor = None
    try:
        for _ in range(5):
            kw = {"channel": channel, "limit": 200}
            if cursor:
                kw["cursor"] = cursor
            resp = client.conversations_members(**kw)
            ids += resp.get("members") or []
            cursor = (resp.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
    except Exception as exc:
        log.warning("recipient members failed: %s", _code(exc))
    ids = [u for u in ids if u != owner_id]
    names = [person(client, u).get("name") for u in ids[:MAX_MEMBERS]]
    names = [n for n in names if n]
    return {"members": names, "more": max(0, len(ids) - len(names))}


def resolve(client: Any, req: Dict[str, Any], owner_id: str, msgs: Optional[List[Dict[str, Any]]] = None,
            info: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The recipient of a reply card as a dict, or {} when nothing could be read. Never raises.

    kind "dm":      name, title (the other person)
    kind "group":   members (first names up to 5), more (how many are left out)
    kind "channel": channel_name, and for a thread name/title of the author replied to
    thread:         the last 3 messages, when the card has a thread."""
    try:
        return _resolve(client, req, owner_id, msgs, info)
    except Exception as exc:  # a bug here must never stop a card
        log.warning("recipient failed for %s: %s", req.get("id"), _code(exc))
        return {}


def _resolve(client, req, owner_id, msgs, info):
    channel = req.get("target_channel") or ""
    thread = req.get("target_thread_ts") or req.get("reply_to_ts")
    exact = req.get("reply_to_ts")
    out: Dict[str, Any] = {}
    if channel[:1] in ("D", "U"):
        out["kind"] = "dm"
        out.update(person(client, _dm_partner(client, channel, owner_id, info, msgs)))
    elif info and info.get("is_mpim"):
        out["kind"] = "group"
        out.update(_members(client, channel, owner_id))
    elif channel:
        out["kind"] = "channel"
        if info and info.get("name"):
            out["channel_name"] = info["name"]
        if thread and msgs:
            pick = next((m for m in msgs if exact and m.get("ts") == exact), msgs[0])
            if pick.get("user") and pick.get("user") != owner_id:
                out.update(person(client, pick["user"]))
            elif pick.get("username"):
                out["name"] = pick["username"]
    else:
        return {}
    if thread and msgs:
        tail = last_messages(client, msgs)
        if tail:
            out["thread"] = tail
    return {k: v for k, v in out.items() if v not in (None, "", [])} if len(out) > 1 else {}
