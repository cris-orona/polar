"""The names of the people tagged in a reply draft, stored with the card at delivery."""
import pytest

from polar import db, inbox, recipient
from tests.test_recipient import Slack, USERS

DRAFT = "<@UANA> <@UBETO> no es algo que hicieran mal"


@pytest.fixture(autouse=True)
def _names_in_tmp(monkeypatch, tmp_path):
    monkeypatch.setenv("POLAR_DATA_DIR", str(tmp_path / "data"))
    inbox._failed.clear()


def card(conn, draft=DRAFT, kind="reply"):
    return db.create_request(conn, kind, "Responder", "c", "s", draft_text=draft, target_channel="D1")


def mentions(conn, rid):
    return db.get(conn, rid)["extra"].get("mentions")


def test_map_is_stored_for_the_draft_and_the_quote(polar, conn):
    rid = db.create_request(conn, "reply", "Responder", "c", "s", draft_text="<@UANA|ana> y <@UCARLA>, <@UANA> otra vez",
                            target_channel="C1", target_thread_ts="1.1", reply_to_ts="1.1")
    polar.user = Slack(replies=[{"user": "UBETO", "ts": "1.1", "text": "hola <@UBETO>"}])
    polar.fetch_original(db.get(conn, rid))
    assert mentions(conn, rid) == {"UANA": "Ana Pérez", "UCARLA": "Carla Soto", "UBETO": "Beto Ruiz"}


def test_draft_text_is_not_touched(polar, conn):
    rid = card(conn)
    polar.user = Slack()
    polar.fetch_original(db.get(conn, rid))
    row = db.get(conn, rid)
    assert row["draft_text"] == DRAFT
    assert mentions(conn, rid) == {"UANA": "Ana Pérez", "UBETO": "Beto Ruiz"}


def test_unknown_id_is_left_out(polar, conn):
    rid = card(conn, "<@UANA> <@UNOPE>")
    polar.user = Slack()
    polar.fetch_original(db.get(conn, rid))
    assert mentions(conn, rid) == {"UANA": "Ana Pérez"}


def test_slack_error_stores_nothing_and_the_card_is_delivered(polar, conn):
    rid = card(conn)
    polar.user = Slack()
    polar.user.fail = {"users_info"}
    polar.fetch_original(db.get(conn, rid))
    assert mentions(conn, rid) is None
    assert db.get(conn, rid)["draft_text"] == DRAFT


def test_no_mention_stores_no_key(polar, conn):
    rid = card(conn, "Hola, sin menciones")
    polar.user = Slack()
    polar.fetch_original(db.get(conn, rid))
    assert mentions(conn, rid) is None


def test_helper_never_raises():
    class Bad:
        def users_info(self, user):
            raise RuntimeError("boom " + "xox" + "p-secret")
    assert recipient.mentions(Bad(), "<@UANA>") == {}
    assert recipient.mentions(Bad(), None, "") == {}
