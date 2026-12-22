"""Long texts: a reply up to 11,000 characters, the owner's words up to 10,000. Slack may show a part; what is
stored, sent or given to the agent is whole."""
import json
import threading

import pytest

from polar import blocks, db, webapi
from polar.tasks import TYPE_CHUNK, Tasks, outcome_line
from tests.conftest import OWNER
from tests.test_webapi import QS, TOKEN, act, call, shown

WEB = "https://mando.example"
REPLY = ("Hola Ana, " * 600)[:5999] + "."
NOTE = ("nota larga " * 500)[:4999] + "."


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("POLAR_WEB_URL", WEB)
    monkeypatch.setenv("POLAR_WEB_ALLOW", "send,prod")
    monkeypatch.setenv("POLAR_RESPOND", "on")


@pytest.fixture
def web(polar):
    server = webapi.WebServer(0, polar, TOKEN)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def long_reply(conn, text=REPLY):
    return db.create_request(conn, "reply", "Responder a Ana", "contexto", "sesion-1", draft_text=text,
                             target_channel="C1", target_thread_ts="55.5")


def markdown_total(blks):
    return sum(len(b["text"]) for b in blks if b["type"] == "markdown")


def check_slack_limits(blks):
    assert markdown_total(blks) <= 12000 and len(blks) <= 50
    for b in blks:
        if b["type"] == "section":
            assert len(b["text"]["text"]) <= 3000


def buttons(blks):
    return {e["action_id"]: e for b in blks if b["type"] == "actions" for e in b["elements"]}


def questions(conn):
    return db.create_request(conn, "questions", "Alertas", "c", "s", options=QS)


# -- reply cards ---------------------------------------------------------------------------------------------

def test_long_reply_fits_and_sends_whole(polar, conn, bot, user):
    rid = long_reply(conn)
    polar.deliver_pending()
    card = bot.of("chat_postMessage")[0]["blocks"]
    check_slack_limits(card)
    assert "polar_edit" not in buttons(card)
    assert buttons(card)["polar_link:edit"]["url"] == WEB + "/?c=" + rid
    polar.on_send(OWNER, rid)
    assert user.of("chat_postMessage")[0]["markdown_text"] == REPLY
    assert db.get(conn, rid)["final_text"] == REPLY


@pytest.mark.parametrize("level", range(len(blocks.BODY_LIMITS)))
def test_reply_and_body_share_the_markdown_budget(conn, level):
    rid = long_reply(conn, "r" * db.MAX_REPLY_CHARS)
    db.set_extra(conn, rid, "body", "b" * 9000)  # `ask reply` takes no body today; the budget holds if one is set
    blks = blocks.request_blocks(dict(db.get(conn, rid), compact=level))
    check_slack_limits(blks)
    assert markdown_total(blks) <= blocks.BODY_LIMITS[level]
    assert "texto entero está en <%s/?c=%s|Mando>" % (WEB, rid) in json.dumps(blks, ensure_ascii=False)


def test_short_reply_keeps_its_window(conn):
    req = db.get(conn, long_reply(conn, "x" * 3000))
    assert "polar_edit" in buttons(blocks.request_blocks(req))
    assert blocks.edit_modal(req)["blocks"][0]["element"]["initial_value"] == "x" * 3000
    assert "✂️" not in json.dumps(blocks.request_blocks(req), ensure_ascii=False)


def test_no_web_url_no_edit_button(conn, monkeypatch):
    monkeypatch.delenv("POLAR_WEB_URL")
    ids = buttons(blocks.request_blocks(db.get(conn, long_reply(conn))))
    assert not {"polar_edit", "polar_link:edit"} & set(ids) and "polar_send" in ids


def test_stale_edit_click_opens_no_window(polar, conn, bot):
    rid = long_reply(conn)
    polar.deliver_pending()
    polar.on_edit_click(OWNER, rid, "trig")
    assert not bot.of("views_open") and db.get_meta(conn, "fallback:" + rid) is None
    assert WEB + "/?c=" + rid in bot.of("chat_postEphemeral")[0]["text"]
    assert blocks.reply_text(db.get(conn, rid)) == REPLY


def test_reply_over_the_limit_is_refused(conn):
    with pytest.raises(ValueError, match="11000"):
        long_reply(conn, "x" * (db.MAX_REPLY_CHARS + 1))


# -- what the owner types ------------------------------------------------------------------------------------

def test_long_revise_reaches_the_agent_whole(web, polar, conn, bot, decision_id):
    shown(polar, decision_id)
    assert act(web, decision_id, "revise", text=NOTE)[0] == 200
    req = db.get(conn, decision_id)
    assert req["result"]["instructions"] == NOTE and NOTE in outcome_line(req)
    line = blocks.result_line(req)
    assert len(line) < 300 and blocks.CUT_MARK in line


def test_long_answers_and_note_reach_the_agent_whole(web, polar, conn):
    rid = questions(conn)
    shown(polar, rid)
    assert act(web, rid, "answer", answers={"alerta": NOTE, "umbral": NOTE}, note=NOTE)[0] == 200
    req = db.get(conn, rid)
    assert req["status"] == "answered" and req["result"]["note"] == NOTE
    assert outcome_line(req).count(NOTE) == 3


def test_long_respond_note_is_kept(web, polar, conn, decision_id):
    shown(polar, decision_id)
    assert act(web, decision_id, "respond", option="go", note=NOTE)[0] == 200
    assert db.get(conn, decision_id)["result"]["respond_note"] == NOTE


def test_questions_card_marks_cut_texts_and_opens_no_cutting_window(polar, conn, bot):
    rid = questions(conn)
    polar.deliver_pending()
    for key in ("umbral", None):
        assert polar.on_q_submit(OWNER, blocks.text_view(NOTE, json.dumps({"id": rid, "q": key}))) is None
    blks = blocks.request_blocks(db.get(conn, rid))
    check_slack_limits(blks)
    cut = [b["text"]["text"] for b in blks if b["type"] == "section" and blocks.CUT_MARK in b["text"]["text"]]
    assert len(cut) == 2 and cut[0].endswith("*")
    polar.on_q_note_click(OWNER, rid, "trig")
    polar.on_q_other_click(OWNER, rid, "umbral", "trig")
    assert not bot.of("views_open") and len(bot.of("chat_postEphemeral")) == 2


@pytest.mark.parametrize("action,extra", [
    ("revise", {"text": "x" * 10001}),
    ("answer", {"answers": {"alerta": "si", "umbral": "x" * 10001}}),
    ("answer", {"answers": {"alerta": "si", "umbral": "5"}, "note": "x" * 10001}),
    ("respond", {"note": "x" * 10001})])
def test_over_the_note_limit_is_refused(web, polar, conn, action, extra):
    rid = questions(conn)
    shown(polar, rid)
    code, out = act(web, rid, action, **extra)
    assert code == 400 and out["error"] == "Máximo 10000 caracteres."
    assert db.get(conn, rid)["status"] == "shown"


def test_long_line_is_typed_in_parts(conn, bot):
    calls = []

    def sh(argv, timeout=None):
        calls.append(argv)
        return 0, ""
    tk = Tasks(conn, bot, OWNER, sh=sh, sleep=lambda s: None)
    line = "a" * (TYPE_CHUNK - 1) + ";" + "ñ" * 20000 + "fin;"
    assert tk.type_into("task-1", line)
    parts = [c[-1] for c in calls if "-l" in c]
    assert max(len(p.encode()) for p in parts) < 16000
    assert parts[0].endswith("\\;") and parts[-1].endswith("\\;")  # tmux drops a last «;» without the escape
    assert "".join(p[:-2] + ";" if p.endswith("\\;") else p for p in parts) == line
    assert calls[-1][-1] == "Enter"


class Box:
    """A tmux pane: an input box, and the messages that Enter submitted. `fail` holds the send-keys calls that fail."""

    def __init__(self, fail=()):
        self.box, self.sent, self.fail, self.n, self.pane = "", [], set(fail), 0, "%1 100"

    def __call__(self, argv, timeout=None):
        if argv[1] == "display-message":
            return 0, self.pane + "\n"
        assert argv[1] == "send-keys"
        self.n += 1
        if self.n in self.fail:
            return 1, ""
        if argv[-1] == "Enter":
            self.sent.append(self.box)
            self.box = ""
        else:
            self.box += argv[-1][:-2] + ";" if argv[-1].endswith("\\;") else argv[-1]
        return 0, ""


THREE = "a" * TYPE_CHUNK + "b" * TYPE_CHUNK + "c" * 10


def typer(conn, bot, box):
    return Tasks(conn, bot, OWNER, sh=box, sleep=lambda s: None)


@pytest.mark.parametrize("fail", [{1}, {2}, {2, 3, 4}, {3}, {4}, {4, 5}])  # parts 1, 2, 3 and Enter
def test_retry_goes_on_from_the_failed_step(conn, bot, fail):
    box = Box(fail)
    for _ in fail:
        assert typer(conn, bot, box).type_into("task-1", THREE) is False  # a new Tasks: a restart loses nothing
    assert typer(conn, bot, box).type_into("task-1", THREE) is True
    assert box.sent == [THREE] and box.box == ""
    assert db.get_meta(conn, "typing:task-1") is None


@pytest.mark.parametrize("size,parts", [(3500, [3500]), (4000, [4000]), (4001, [3000, 1001])])
def test_only_a_line_over_4000_goes_in_parts(conn, bot, size, parts):
    calls = []

    def sh(argv, timeout=None):
        calls.append(argv)
        return 0, ""
    assert typer(conn, bot, sh).type_into("task-1", "x" * size)
    assert [len(c[-1]) for c in calls if "-l" in c] == parts


def test_another_line_finishes_the_pending_one_first(conn, bot):
    box = Box({2})
    tk = typer(conn, bot, box)
    assert not tk.type_into("task-1", THREE)
    assert tk.type_into("task-1", "otra cosa")
    assert tk.type_into("task-1", THREE)  # its own retry: already in, nothing typed
    assert box.sent == [THREE, "otra cosa"] and box.box == ""
    assert tk.type_into("task-1", THREE) and box.sent[-1] == THREE  # the owner says the same again: a new message


def test_restarted_session_gets_the_whole_line(conn, bot):
    box = Box({2})
    tk = typer(conn, bot, box)
    assert not tk.type_into("task-1", THREE)
    box.box, box.pane = "", "%2 200"
    assert tk.type_into("task-1", THREE) and box.sent == [THREE]


# -- where a preview ends ------------------------------------------------------------------------------------

LINK = "[el informe (v2)](https://example.com/a_(b)/informe)"


def test_preview_never_ends_inside_a_link():
    text = "Hola " * 20 + LINK + " y más" * 50
    first = text.index(LINK)
    for limit in range(first - 5, first + len(LINK) + 10):
        out = blocks.clip_md(text, limit)
        assert len(out) <= limit and out.endswith("…")
        assert LINK in out or "[" not in out


@pytest.mark.parametrize("mark", ["```", "~~~~"])
def test_preview_closes_an_open_code_block(mark):
    text = "Hola\n%sbash\n%s%s\nfin %s" % (mark, "ls -l\n" * 30, mark, "x" * 200)
    for limit in range(20, len(text)):
        out = blocks.clip_md(text, limit)
        assert len(out) <= limit and blocks._open_fence(out) == ""
        assert sum(ln.startswith(mark[0]) for ln in out.split("\n")) in (0, 2)


@pytest.mark.parametrize("tail,bad", [("[ver](https://example.com/" + "a" * 60 + ")", "[ver]"), ("```\n" + "y\n" * 60, None)])
def test_card_preview_ends_in_a_safe_place(conn, tail, bad):
    text = "x" * (blocks.BODY_LIMITS[1] - 40) + "\n" + tail + "\n" + "z" * 1500
    rid = long_reply(conn, text)
    card = blocks.request_blocks(dict(db.get(conn, rid), compact=1))
    shown_text = next(b["text"] for b in card if b["type"] == "markdown")
    assert len(shown_text) <= blocks.BODY_LIMITS[1] and blocks._open_fence(shown_text) == ""
    assert not bad or bad not in shown_text
    assert blocks.reply_text(db.get(conn, rid)) == text
