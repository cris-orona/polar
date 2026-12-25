"""Weekly figures of the digest: a fixture DB with one row for each case, Mexico City week edges, log and bus reads."""
import json
import logging
import sqlite3
import threading
from datetime import datetime, timezone

from polar import db, revise_digest, webapi, weekly_figures as wf
from tests.test_webapi import TOKEN, call

import pytest

@pytest.fixture(autouse=True)
def week_zone(monkeypatch):
    monkeypatch.setenv("POLAR_TZ", "America/Mexico_City")      # UTC-6 in November: the week edges below use it


SID = "0f3a9c1e-1111-4222-8333-444455556666"
REQ = SID + " w1:p1"
START, END = "2026-11-23", "2026-11-30"          # Mexico City Monday to Monday
IN = "2026-11-24T10:00:00Z"                       # inside the week
CANARY = "ca4a2e00-0000-0000-0000-000000000000 harness-canary"


def card(conn, kind="decision", status="chosen", result=None, created=IN, decided=None, requester=REQ, title="T",
         dm_ts=""):
    rid = db.create_request(conn, "report", title, "", requester, draft_text="x")
    conn.execute("UPDATE requests SET kind=?, status=?, result_json=?, created_at=?, decided_at=?, dm_ts=? WHERE id=?",
                 (kind, status, json.dumps(result) if result is not None else None, created, decided or created,
                  dm_ts, rid))
    return rid


def task(conn, text, created, msg_ts=None, thread_ts=None):
    n = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
    conn.execute("INSERT INTO tasks (id, kind, status, title, text, thread_ts, msg_ts, created_at, updated_at) "
                 "VALUES (?, 'task', 'done', 't', ?, ?, ?, ?, ?)", ("t%d" % n, text, thread_ts, msg_ts, created, created))


def fig(conn, bus_db="/nonexistent/bus.db", log_path="/nonexistent/polar.log"):
    return wf.figures(conn, START, END, bus_db=bus_db, log_path=log_path)


def test_cards_by_kind_and_canary_apart(conn):
    card(conn, "decision")
    card(conn, "reply", "sent")
    card(conn, "report", "noted")
    card(conn, "decision", requester=CANARY)
    f = fig(conn)
    assert f["cards"] == 3 and f["canary"] == 1
    assert f["by_kind"] == {"decision": 1, "reply": 1, "report": 1}


def test_real_correction_vs_one_tap_vs_respond_note(conn):
    card(conn, "reply", "revise", {"instructions": "hazlo tú", "src": "web"})
    card(conn, "report", "revise", {"instructions": "Diseñar", "via": "next"})
    card(conn, "decision", "chosen", {"option": "go", "respond_note": "ok pero rápido"})
    card(conn, "report", "noted")
    # a note that came with a one-tap follow-up is a follow-up, not a loose note
    card(conn, "report", "revise", {"instructions": "A", "via": "next", "respond_note": "nota"})
    f = fig(conn)
    assert f["cards"] == 5
    assert f["corrections"] == 1 and f["corr_by_kind"] == {"reply": 1}
    assert f["one_tap"] == 2
    assert f["respond_notes"] == 1
    assert f["rate"] == 20.0
    assert f["rate_no_report"] == 50.0           # 1 correction over 2 cards that are not reports
    assert f["rate_by_kind"]["reply"] == 100.0 and f["rate_by_kind"]["report"] == 0.0


def test_canary_card_is_in_no_figure(conn):
    card(conn, "reply", "revise", {"instructions": "x"}, requester=CANARY)
    card(conn, "decision", "skipped", requester=CANARY)
    f = fig(conn)
    assert f["canary"] == 2 and f["cards"] == 0 and f["corrections"] == 0 and f["hidden"] == 0


def test_result_json_is_parsed_not_matched_as_text(conn):
    card(conn, "decision", "chosen", {"option": "go", "note": "la palabra instructions no es una clave"})
    card(conn, "decision", "chosen", {"option": "instructions"})
    card(conn, "decision", "chosen")
    conn.execute("UPDATE requests SET result_json='not json' WHERE result_json IS NULL")
    assert fig(conn)["corrections"] == 0


def test_hidden_cards(conn):
    card(conn, "decision", "skipped")
    card(conn, "reply", "failed")
    card(conn, "decision", "chosen")
    assert fig(conn)["hidden"] == 2


def test_lost_text_and_not_lost_text(conn):
    card(conn, "decision", "revise", {"instructions": "cámbialo a lunes por favor"}, requester="slack-router",
         decided="2026-11-24T11:00:00Z")                                                     # lost: no task at all
    card(conn, "decision", "revise", {"instructions": "mándalo a Sam y avísame"}, requester="slack-router",
         decided="2026-11-24T12:00:00Z")
    task(conn, "Instrucción del dueño: mándalo a Sam y avísame", "2026-11-24T12:00:01Z")     # 1 s later: not lost
    card(conn, "decision", "revise", {"instructions": "texto que llegó tarde del todo"}, requester="slack-router",
         decided="2026-11-24T13:00:00Z")
    task(conn, "Instrucción: texto que llegó tarde del todo", "2026-11-24T13:31:00Z")        # 31 min later: lost
    by_id = card(conn, "decision", "revise", {"instructions": "otro"}, requester="", decided="2026-11-24T14:00:00Z")
    task(conn, "x", "2026-11-24T14:00:05Z", msg_ts="card:" + by_id)                           # found by card id
    card(conn, "decision", "revise", {"instructions": "otro más"}, requester="watchdog",
         decided="2026-11-24T15:00:00Z", dm_ts="1700.5")
    task(conn, "x", "2026-11-24T15:00:05Z", thread_ts="1700.5")                               # found by thread
    card(conn, "decision", "revise", {"instructions": "la sesión lo lee"}, requester=REQ)       # a session reads it
    card(conn, "decision", "revise", {"instructions": "la mesa lo lee"}, requester="release-desk-79 renumber",
         decided="2026-11-24T16:00:00Z")
    task(conn, "Instrucción: la mesa lo lee", "2026-11-24T16:00:05Z")                          # a desk card has a task
    card(conn, "report", "revise", {"instructions": "siguiente", "via": "next"}, requester="slack-router")
    card(conn, "decision", "revise", {"instructions": "lo hizo el sistema", "by": "watchdog"}, requester="")
    assert fig(conn)["lost"] == 2


def test_revise_on_a_self_reading_script_card_is_not_lost(conn):
    card(conn, "decision", "revise", {"instructions": "deja la primera"}, requester="memory-notice")
    assert fig(conn)["lost"] == 0
    card(conn, "decision", "revise", {"instructions": "deja la primera"}, requester="disk-cleanup")
    assert fig(conn)["lost"] == 1


def test_week_boundary_is_mexico_midnight(conn):
    card(conn, "decision", created="2026-11-23T05:59:59Z")      # Sunday 23:59:59 in Mexico City: the week before
    card(conn, "decision", created="2026-11-23T06:00:00Z")      # Monday 00:00:00: this week
    card(conn, "decision", created="2026-11-30T05:59:59Z")      # Sunday 23:59:59: this week
    card(conn, "decision", created="2026-11-30T06:00:00Z")      # next Monday: next week
    assert fig(conn)["cards"] == 2
    assert wf.figures(conn, "2026-11-16", "2026-11-23", bus_db="/x", log_path="/x")["cards"] == 1


def test_monday_05_59_and_06_00(conn):
    card(conn, "reply", created="2026-11-23T05:59:00Z")
    card(conn, "reply", created="2026-11-23T06:00:00Z")
    before = wf.figures(conn, "2026-11-16", "2026-11-23", bus_db="/x", log_path="/x")
    this = wf.figures(conn, "2026-11-23", "2026-11-30", bus_db="/x", log_path="/x")
    assert (before["cards"], this["cards"]) == (1, 1)


def test_last_monday_and_two_weeks(conn):
    # Monday 2026-11-30 09:00 Mexico City = 15:00Z: the last full week is 23 to 30 Nov
    assert wf.last_monday(datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)) == datetime(2026, 11, 30)
    assert wf.last_monday(datetime(2026, 11, 30, 5, 0, tzinfo=timezone.utc)) == datetime(2026, 11, 23)
    card(conn, "decision", created="2026-11-24T10:00:00Z")
    card(conn, "decision", created="2026-11-17T10:00:00Z")
    card(conn, "decision", created="2026-11-18T10:00:00Z")
    this, before = wf.two_weeks(conn, datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc), bus_db="/x", log_path="/x")
    assert (this["cards"], before["cards"]) == (1, 2)


def test_decide_time_percentiles(conn):
    for minutes in range(1, 11):                      # 1..10 minutes
        card(conn, "decision", "chosen", created=IN, decided="2026-11-24T10:%02d:00Z" % minutes)
    card(conn, "report", "chosen", created=IN, decided="2026-11-24T12:00:00Z")        # a report: not counted
    card(conn, "decision", "discarded", created=IN, decided="2026-11-24T12:00:00Z")   # not sent, chosen, answered
    f = fig(conn)
    assert f["decide_p50"] == 6.0 and f["decide_p90"] == 10.0


def test_delivery_from_the_bus(conn, tmp_path):
    bus = sqlite3.connect(str(tmp_path / "bus.db"))
    bus.execute("CREATE TABLE deliveries(id INTEGER PRIMARY KEY, source TEXT, created_at TEXT, done_at TEXT)")
    rows = [("polar-notify", "2026-11-24T10:00:00Z", "2026-11-24T10:00:02Z"),
            ("polar-notify", "2026-11-24T10:00:00Z", "2026-11-24T10:00:50Z"),
            ("polar-notify", "2026-11-24T10:00:00Z", "2026-11-24T10:10:00Z"),
            ("polar-notify", "2026-11-24T10:00:00Z", None),                       # not done: not counted
            ("other", "2026-11-24T10:00:00Z", "2026-11-24T10:00:01Z"),           # other source
            ("polar-notify", "2026-11-23T05:59:59Z", "2026-11-23T06:00:09Z")]     # the week before
    bus.executemany("INSERT INTO deliveries(source, created_at, done_at) VALUES (?,?,?)", rows)
    bus.commit()
    bus.close()
    d = fig(conn, bus_db=tmp_path / "bus.db")["delivery"]
    assert d == {"n": 3, "p50": 50.0, "p90": 600.0, "slow": 1}


def test_missing_bus_and_log_print_sin_dato(conn):
    f = fig(conn)
    assert f["delivery"] is None and f["log"] is None
    text = wf.render(f, f)
    assert "sin dato" in text and "Traceback" not in text


LOG = """2026-11-22 23:59:59,000 INFO polar serving
2026-11-24 09:00:00,000 INFO polar serving
2026-11-24 09:00:01,000 ERROR modal open failed: expired_trigger_id
Traceback (most recent call last):
SlackApiError: expired_trigger_id
2026-11-24 09:00:02,000 WARNING modal did not open for abc (reply): expired
2026-11-24 09:05:00,000 WARNING web tap failed: send abc 409: La tarjeta ya cambió (estado: sent).
2026-11-24 09:05:30,000 WARNING web tap failed: choose abc 409: La tarjeta ya no está abierta (estado: chosen).
2026-11-24 09:05:40,000 WARNING web tap failed: choose abc 409: No existe esa tarjeta.
2026-11-24 09:05:50,000 WARNING web tap failed: choose abc 400: Opción no válida.
2026-11-24 09:06:00,000 ERROR web action failed: KeyError
2026-11-24 09:07:00,000 INFO other
Exception occurred during processing of request from ('127.0.0.1', 5)
Traceback (most recent call last):
  File "/x/webapi.py", line 316, in do_POST
    self._json(code, out)
BrokenPipeError: [Errno 32] Broken pipe
Traceback (most recent call last):
  File "/x/webapi.py", line 531, in do_GET
BrokenPipeError: [Errno 32] Broken pipe
2026-11-30 00:00:00,000 INFO polar serving
"""


def test_log_counts_use_the_last_stamp_above(conn, tmp_path):
    path = tmp_path / "polar.log"
    path.write_text(LOG)
    log = fig(conn, log_path=path)["log"]
    # two lines hold «expired_trigger_id» (one dead click writes it twice): 2 // 2 = 1
    assert log == {"expired": 1, "modal": 1, "restarts": 1, "web_failed": 3, "web_repeat": 2, "web_closed": 1}
    assert wf._dead({"log": log}) == 2


def test_block_text_shape(conn, tmp_path):
    for _ in range(3):
        card(conn, "reply", "revise", {"instructions": "x"})
    for _ in range(7):
        card(conn, "report", "noted")
    path = tmp_path / "polar.log"
    path.write_text(LOG)
    f = fig(conn, log_path=path)
    text = wf.render(f, f)
    lines = text.strip().splitlines()
    assert 12 <= len(lines) <= 16
    assert "del 2026-11-23 al 2026-11-29 (hora" in text            # the inclusive last day
    assert "Clics sin efecto en Slack" in text and "Clics muertos" not in text
    assert ("Toques fallidos en la web: 3 | 3 · meta 0 · no cumple · repetidos sobre una tarjeta ya decidida: 2 | 2"
            " · conexión cerrada (no es fallo): 1 | 1") in text
    assert "30.0 % | 30.0 %" in text and "meta < 8 % · no cumple" in text
    assert "Tarjetas escondidas (saltadas o fallidas): 0 | 0 · meta 0 · cumple" in text
    assert not any("_" in line for line in lines)


def test_block_never_raises(tmp_path):
    bad = sqlite3.connect(str(tmp_path / "empty.db"))           # no tables
    assert wf.block(bad).startswith("Cifras de la semana: sin dato")


def test_digest_prints_figures_before_the_corrections(conn, monkeypatch, tmp_path):
    monkeypatch.setenv("POLAR_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_BUS_DB", str(tmp_path / "none.db"))
    rid = db.create_request(conn, "report", "A", "", "s1", draft_text="x")
    conn.execute("UPDATE requests SET status='revise', result_json=?, decided_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') "
                 "WHERE id=?", (json.dumps({"instructions": "hazlo tú"}), rid))
    out = revise_digest.run(7, conn=conn)["markdown"]
    assert out.index("Cifras de la semana") < out.index("# Correcciones del dueño")
    assert "hazlo tú" in out


def test_web_tap_failure_writes_one_warning(polar, caplog):
    server = webapi.WebServer(0, polar, TOKEN)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        rid = db.create_request(polar.conn, "decision", "T", "", REQ,
                                options=[{"key": "go", "label": "Go"}, {"key": "no", "label": "No"}])
        polar.deliver_pending()
        with caplog.at_level(logging.WARNING, logger="polar"):
            assert call(server, body={"id": rid, "action": "choose", "option": "nada"})[0] == 400
            assert call(server, body={"id": rid, "action": "choose", "option": "go"})[0] == 200
            assert call(server, body={"id": rid, "action": "choose", "option": "go"})[0] == 409   # a repeat tap
    finally:
        server.shutdown()
        server.server_close()
    msgs = [r.getMessage() for r in caplog.records if r.getMessage().startswith("web tap failed:")]
    assert len(msgs) == 2                                  # the 200 wrote nothing
    assert msgs[0].startswith("web tap failed: choose %s 400: " % rid)
    assert " 409: " in msgs[1]
    assert not any("nada" in m for m in msgs)


def test_web_counts_are_three_apart(conn, tmp_path):
    path = tmp_path / "polar.log"
    path.write_text(LOG)
    log = fig(conn, log_path=path)["log"]
    assert log["web_failed"] == 3      # 409 «No existe», 400, and the «web action failed» line
    assert log["web_repeat"] == 2      # 409 «ya cambió» and 409 «ya no está abierta»
    assert log["web_closed"] == 1      # BrokenPipeError inside do_POST


def test_block_does_not_cut_the_corrections_list(conn, monkeypatch, tmp_path):
    monkeypatch.setenv("POLAR_DATA_DIR", str(tmp_path / "data"))
    items = [{"at": IN, "kind": "reply", "title": "T%d" % n, "text": "x" * 100} for n in range(40)]
    while len(revise_digest.markdown(items, 7)) + 80 < revise_digest.MAX_CONTEXT - 1000:
        items.append(dict(items[0]))
    assert len(revise_digest.markdown(items, 7)) + 200 < revise_digest.MAX_CONTEXT       # fits without the block
    figs = "Cifras de la semana: " + "y" * 1500 + "\n"
    sent = {}

    class Resp:
        def read(self):
            return b"{}"
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def fake_open(req, timeout=0):
        sent.update(json.loads(req.data.decode("utf-8")))
        return Resp()

    monkeypatch.setattr(revise_digest.urllib.request, "urlopen", fake_open)
    revise_digest.start(items, 7, port=1, token="t", figures=figs)
    assert "lista cortada" not in sent["context"]
    assert "y" * 1500 in sent["context"]
    assert sent["context"].count("«T0»") == 1 and sent["context"].rstrip().endswith("x" * 100)
