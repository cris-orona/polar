"""`polar report` of an owner-task session must start with the answer (the line the client UI shows as the headline)."""
import json
import sys
from pathlib import Path

import pytest

from polar import cli, db

SID = "0b9f2c1e-1111-4222-8333-444455556666"
EVID = "\n\n## Qué revisé y qué no\nLas pruebas pasan en verde y la página carga.\n"
GOOD = "Resultado: Sí, podemos continuar; ningún agente está detenido por límite." + EVID


TID = "ab12cd34"


@pytest.fixture
def in_task(monkeypatch):
    """A Polar task row whose session is SID; the caller is that session (Polar sets POLAR_SESSION_ID)."""
    conn = db.connect()
    conn.execute("INSERT INTO tasks (id, kind, status, title, text, session_id, created_at, updated_at) "
                 "VALUES (?, 'task', 'running', 't', 'Cómo vamos con el proyecto?', ?, ?, ?)", (TID, SID, db.now_iso(), db.now_iso()))
    monkeypatch.setenv("POLAR_SESSION_ID", SID)
    monkeypatch.delenv("POLAR_REPORT_ANSWER", raising=False)


@pytest.mark.parametrize("text", [
    "Resultado: Sí, podemos continuar.\n\nDetalle",
    "**Resultado:** Sí, podemos continuar.\n",
    "## Resultado: Sí, podemos continuar.\n",
    "\n\n  Resultado - Sí, podemos continuar.\n",
    "## Resultado\nSí, podemos continuar.\n",
    "## Respuesta\nSí, podemos continuar. Todos los agentes están en la cuenta de trabajo.\n",
    "**Resultado**\n\nSí, podemos continuar.\n",
])
def test_answer_present(text):
    assert not db.answer_missing(text)


@pytest.mark.parametrize("text", [
    "## Qué pediste\nCómo vamos con el proyecto.\n\nResultado: todo bien por ahora.",
    "Hice lo que pediste y quedó listo.\nResultado: listo y probado.",
    "Resultados de la prueba: todo bien con el sistema.",
    "Resultado:\n",
    "Resultado: ok",
    "## Respuesta\n## Qué hice\nCosas.",
    "## Respuesta\n| a | b |\n",
    "",
])
def test_answer_missing(text):
    assert db.answer_missing(text)


def _send(tmp_path, text, *extra, requester=SID + " task-ab12cd34"):
    f = tmp_path / "r.md"
    f.write_text(text, encoding="utf-8")
    return cli.main(["report", "--title", "T", "--text-file", str(f), "--requester", requester, *extra])


def test_task_session_refused_with_exact_instruction(tmp_path, capsys, in_task):
    assert _send(tmp_path, "## Qué pediste\nCosas.\n\n## Qué hice\nCosas." + EVID) != 0
    out = capsys.readouterr().out
    assert "Resultado: <one sentence" in out and "first line" in out


def test_task_session_accepted(tmp_path, capsys, in_task):
    assert _send(tmp_path, GOOD) == 0
    assert json.loads(capsys.readouterr().out)["id"]


def test_answer_checked_before_evidence(tmp_path, capsys, in_task):
    assert _send(tmp_path, "Hice cosas y listo, todo bien.") != 0
    assert "Resultado" in capsys.readouterr().out


@pytest.mark.parametrize("who", [SID, SID + " task-w0b9f2c1e", SID + " task-" + TID, SID + " w4:p33Z"])
def test_resumed_session_is_checked_by_its_session_id(tmp_path, capsys, in_task, who):
    """Resume and the BRIEF form both reach the check: env POLAR_SESSION_ID, or the task id in the requester."""
    assert _send(tmp_path, "Hice cosas." + EVID, requester=who) != 0


def test_requester_text_alone_never_decides(tmp_path, capsys, in_task, monkeypatch):
    """The daemon sends «Terminó sin informe» as `<sid> <pane>`; if the pane held `task-<task id>` the requester would
    look like the task session's own. With no session environment it must pass unchanged."""
    monkeypatch.delenv("POLAR_SESSION_ID")
    for who in (SID + " task-" + TID, SID + " wD:pA0", SID):
        assert _send(tmp_path, "La sesión se cerró sin informe." + EVID, requester=who) == 0


def test_notice_about_a_task_session_passes(tmp_path, capsys, in_task, monkeypatch):
    """server-tasks «Terminó sin informe» and agent-bus notices name the task session but run elsewhere; run inside
    another agent's shell they carry that agent's POLAR_SESSION_ID."""
    monkeypatch.setenv("POLAR_SESSION_ID", "11111111-2222-4333-8444-555555555555")
    for who in (SID, SID + " wD:pBT", SID + " followup-41", SID + " deliver-3612"):
        assert _send(tmp_path, "Se cerró sin informe." + EVID, requester=who) == 0
    monkeypatch.delenv("POLAR_SESSION_ID")
    assert _send(tmp_path, "Se cerró sin informe." + EVID, requester=SID) == 0


def test_session_with_no_task_row_is_exempt(tmp_path, capsys, monkeypatch):
    other = "22222222-3333-4444-8555-666666666666"
    monkeypatch.setenv("POLAR_SESSION_ID", other)  # a laptop session, no row in tasks
    assert _send(tmp_path, "Hice cosas." + EVID, requester=other + " wD:p1") == 0


@pytest.mark.parametrize("who", ["", "watchdog", "release-desk-79", "unknown-session"])
def test_script_emitters_unaffected(tmp_path, capsys, in_task, who, monkeypatch):
    monkeypatch.delenv("POLAR_SESSION_ID")  # a daemon or hook: no session of its own to fill in
    """machine-watch, claude-account, public-mirror and the desk send no session id as requester."""
    assert _send(tmp_path, "Disco al 91 %.", requester=who) == 0


def test_silent_and_off_switch_are_exempt(tmp_path, capsys, in_task, monkeypatch):
    assert _send(tmp_path, "aviso", "--silent") == 0
    monkeypatch.setenv("POLAR_REPORT_ANSWER", "off")
    assert _send(tmp_path, "Hice cosas." + EVID) == 0


def test_prod_op_prefix_names_the_session(in_task):
    with pytest.raises(ValueError):
        db.check_report_answer("Hice cosas.", "prod-op op123 " + SID, False)


def test_task_of_requester_shapes(in_task):
    conn = db.connect()
    find = lambda r: (db.task_of_requester(conn, r) or {"id": None})["id"]
    assert find(SID + " task-" + TID) == TID           # BRIEF form: task id
    assert find(SID + " task-w0b9f2c1e") == TID        # tmux name of a resumed or successor session: by session id
    assert find(SID) == TID and find(SID + " wD:pBT") == TID
    assert find("task-w0b9f2c1e") is None and find("watchdog") is None and find("") is None


def test_brief_asks_for_the_result_line():
    from polar.tasks import BRIEF
    assert "Resultado: <one sentence" in BRIEF and "3 to 6 lines" not in BRIEF
    assert "short plan" not in BRIEF
    BRIEF.format(id="x", text="t", thread="th", channel="c", session=SID, polar_bin="polar", where="w", extra_rules=".")


def test_follow_up_task_carries_the_original_request(polar):
    """A --next click on a card whose session is gone starts a task: it also gets the owner's first request."""
    tid = polar.tasks._insert("task", "done", "t", "Cómo vamos con el proyecto y por qué se atrasó?", "D1", "1.1", "1.1")
    rid = db.create_request(polar.conn, "report", "Listo", "", SID + " task-" + tid, draft_text="x", report={})
    req = db.get(polar.conn, rid)
    new = polar.tasks.orphan_card(req, "Revisa el paso 2")
    body = polar.conn.execute("SELECT text FROM tasks WHERE id=?", (new,)).fetchone()["text"]
    assert "Cómo vamos con el proyecto y por qué se atrasó?" in body and tid in body


def test_no_original_request_for_a_script_card(polar):
    rid = db.create_request(polar.conn, "report", "Listo", "", "watchdog", draft_text="x", report={})
    new = polar.tasks.orphan_card(db.get(polar.conn, rid), "Revisa")
    body = polar.conn.execute("SELECT text FROM tasks WHERE id=?", (new,)).fetchone()["text"]
    assert "petición original" not in body


def test_follow_up_found_through_the_session_id(polar):
    """A resumed or successor session reports as «<sid> task-w<sid8>»: the task comes from tasks.session_id."""
    tid = polar.tasks._insert("task", "running", "t", "Por qué se atrasó el pago?", "D1", "2.2", "2.2", session_id=SID)
    rid = db.create_request(polar.conn, "report", "Listo", "", SID + " task-w" + SID[:8], draft_text="x", report={})
    new = polar.tasks.orphan_card(db.get(polar.conn, rid), "Revisa el paso 2")
    body = polar.conn.execute("SELECT text FROM tasks WHERE id=?", (new,)).fetchone()["text"]
    assert "Por qué se atrasó el pago?" in body and tid in body
