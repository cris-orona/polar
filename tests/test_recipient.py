import json

import pytest

from polar import cli, db, inbox, recipient
from tests.conftest import OWNER

USERS = {
    "UANA": {"real_name": "Ana Pérez", "profile": {"title": "Gerente de Operaciones", "display_name": "ana"}},
    "UBETO": {"real_name": "Beto Ruiz", "profile": {"title": ""}},
    "UCARLA": {"real_name": "Carla Soto", "profile": {"title": "Analista"}},
    "UBOT": {"real_name": "", "name": "buildbot", "is_bot": True, "profile": {}},
    OWNER: {"real_name": "Owner Person", "profile": {"title": "CEO"}},
}
NOW = 1795000000


class Slack:
    """A user client that knows a few people, one thread and a group."""

    def __init__(self, channel=None, replies=None, history=None, members=None):
        self.channel = channel if channel is not None else {"name": "ops"}
        self.replies = replies or []
        self.history = history or []
        self.members = members or []
        self.fail = set()
        self.calls = []

    def _go(self, name, **kw):
        self.calls.append((name, kw))
        if name in self.fail:
            raise RuntimeError("missing_scope " + "xox" + "p-secret")

    def users_info(self, user):
        self._go("users_info", user=user)
        return {"user": USERS[user]}

    def conversations_info(self, **kw):
        self._go("conversations_info", **kw)
        return {"channel": self.channel}

    def conversations_replies(self, **kw):
        self._go("conversations_replies", **kw)
        return {"messages": self.replies}

    def conversations_history(self, **kw):
        self._go("conversations_history", **kw)
        return {"messages": self.history}

    def conversations_members(self, **kw):
        self._go("conversations_members", **kw)
        return {"members": self.members, "response_metadata": {"next_cursor": ""}}

    def chat_getPermalink(self, **kw):
        return {"permalink": "https://x/p"}


@pytest.fixture(autouse=True)
def _names_in_tmp(monkeypatch, tmp_path):
    monkeypatch.setenv("POLAR_DATA_DIR", str(tmp_path / "data"))
    inbox._failed.clear()


def card(conn, channel, thread=None, reply_to=None):
    return db.create_request(conn, "reply", "Responder", "c", "s", draft_text="Hola", target_channel=channel,
                             target_thread_ts=thread, reply_to_ts=reply_to)


def stored(conn, rid):
    return db.get(conn, rid)["extra"].get("recipient")


def test_dm_with_title(polar, conn):
    rid = card(conn, "D1")
    polar.user = Slack(history=[{"user": OWNER, "ts": "1.1", "text": "yo"}, {"user": "UANA", "ts": "1.2", "text": "hola"}])
    polar.fetch_original(db.get(conn, rid))
    assert stored(conn, rid) == {"kind": "dm", "name": "Ana Pérez", "title": "Gerente de Operaciones"}


def test_dm_without_title(polar, conn):
    rid = card(conn, "D1")
    polar.user = Slack(history=[{"user": "UBETO", "ts": "1.2", "text": "hola"}])
    polar.fetch_original(db.get(conn, rid))
    assert stored(conn, rid) == {"kind": "dm", "name": "Beto Ruiz"}


def test_dm_to_a_user_id_needs_no_history(polar, conn):
    rid = card(conn, "UANA")
    polar.user = Slack()
    polar.fetch_original(db.get(conn, rid))
    assert stored(conn, rid)["name"] == "Ana Pérez"
    assert not [c for c in polar.user.calls if c[0] == "conversations_history"]


def test_group_lists_members_without_the_owner_then_more(polar, conn):
    rid = card(conn, "G1")
    polar.user = Slack(channel={"name": "mpdm-x", "is_mpim": True},
                       members=[OWNER, "UANA", "UBETO", "UCARLA", "UANA", "UBETO", "UCARLA", "UANA"])
    polar.fetch_original(db.get(conn, rid))
    got = stored(conn, rid)
    assert got["kind"] == "group"
    assert got["members"] == ["Ana Pérez", "Beto Ruiz", "Carla Soto", "Ana Pérez", "Beto Ruiz"]
    assert got["more"] == 2
    assert "title" not in got


def test_channel_thread_has_parent_author_and_last_three(polar, conn):
    msgs = [{"user": "UANA", "ts": str(NOW), "text": "Primero"},
            {"user": "UBETO", "ts": str(NOW + 60), "text": "Segundo <@UCARLA> mira <https://a.b|esto> y <#C9|ops>"},
            {"user": OWNER, "ts": str(NOW + 120), "text": "Tercero " + "x" * 300},
            {"user": "UCARLA", "ts": str(NOW + 180), "text": "Cuarto"}]
    rid = card(conn, "C1", thread=str(NOW))
    polar.user = Slack(replies=msgs)
    polar.fetch_original(db.get(conn, rid))
    got = stored(conn, rid)
    assert (got["kind"], got["channel_name"], got["name"], got["title"]) == ("channel", "ops", "Ana Pérez", "Gerente de Operaciones")
    assert [m["who"] for m in got["thread"]] == ["Beto", "Owner", "Carla"]
    assert got["thread"][0]["text"] == "Segundo @Carla mira esto y #ops"
    assert len(got["thread"][1]["text"]) == 200
    assert len(got["thread"][0]["time"]) == 5 and got["thread"][0]["time"][2] == ":"


def test_reply_to_picks_that_author(polar, conn):
    msgs = [{"user": "UANA", "ts": str(NOW), "text": "a"}, {"user": "UCARLA", "ts": str(NOW + 5), "text": "b"}]
    rid = card(conn, "C1", thread=str(NOW), reply_to=str(NOW + 5))
    polar.user = Slack(replies=msgs)
    polar.fetch_original(db.get(conn, rid))
    assert stored(conn, rid)["name"] == "Carla Soto"


def test_new_channel_message_has_no_thread(polar, conn):
    rid = card(conn, "C1")
    polar.user = Slack()
    polar.fetch_original(db.get(conn, rid))
    assert stored(conn, rid) == {"kind": "channel", "channel_name": "ops"}  # no thread: no author, no messages


def test_bot_author_and_empty_names_do_not_raise(polar, conn):
    rid = card(conn, "C1", thread=str(NOW))
    polar.user = Slack(replies=[{"user": "UBOT", "ts": str(NOW), "text": "alerta"}])
    polar.fetch_original(db.get(conn, rid))
    got = stored(conn, rid)
    assert got["name"] == "buildbot" and "title" not in got


@pytest.mark.parametrize("failing", [{"users_info"}, {"conversations_history"}, {"conversations_members"},
                                     {"conversations_replies"}, {"conversations_info"},
                                     {"users_info", "conversations_replies", "conversations_info", "conversations_history"}])
def test_slack_errors_never_block_the_card(polar, conn, failing, bot, caplog):
    rids = [card(conn, "D1"), card(conn, "G1"), card(conn, "C1", thread=str(NOW))]
    polar.user = Slack(channel={"name": "mpdm-x", "is_mpim": True}, members=["UANA"],
                       replies=[{"user": "UANA", "ts": str(NOW), "text": "x"}],
                       history=[{"user": "UANA", "ts": "1.2", "text": "x"}])
    polar.user.fail = failing
    assert polar.deliver_pending() == 3
    assert all(db.get(conn, r)["status"] in ("shown", "pending") and db.get(conn, r)["draft_text"] == "Hola" for r in rids)
    assert "xox" + "p" not in caplog.text


def test_deliver_with_a_bug_in_resolve_still_delivers(polar, conn, monkeypatch):
    rid = card(conn, "D1")
    monkeypatch.setattr(recipient, "_resolve", lambda *a, **k: 1 / 0)
    polar.user = Slack()
    assert polar.deliver_pending() == 1
    assert stored(conn, rid) is None


def test_old_card_has_no_recipient_and_status_is_unchanged(conn, capsys):
    rid = card(conn, "C1")
    assert db.get(conn, rid)["extra"] == {}
    assert "recipient" not in cli._public(db.get(conn, rid))


def test_status_carries_the_recipient(polar, conn):
    rid = card(conn, "UANA")
    polar.user = Slack()
    polar.fetch_original(db.get(conn, rid))
    out = cli._public(db.get(conn, rid))
    assert out["recipient"]["name"] == "Ana Pérez"
    json.dumps(out, ensure_ascii=False)


def test_set_extra_keeps_other_keys(conn):
    rid = card(conn, "C1")
    db.set_extra(conn, rid, "recipient", {"kind": "dm"})
    db.set_extra(conn, rid, "other", 1)
    assert db.get(conn, rid)["extra"] == {"recipient": {"kind": "dm"}, "other": 1}
