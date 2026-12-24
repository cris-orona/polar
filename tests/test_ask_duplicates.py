"""`polar ask` refuses a question the owner already has, and a `--replaces` that cannot replace."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from polar import cli, db

A = "11111111-aaaa-4aaa-8aaa-111111111111"
B = "22222222-bbbb-4bbb-8bbb-222222222222"
C = "33333333-cccc-4ccc-8ccc-333333333333"

KIT = "Prototipo del panel sobre el kit: ¿lo paso a master y al artefacto?"
KIT_BARS = "Prototipo del panel sobre el kit y con la barra de círculos: ¿lo paso a master y al artefacto?"
ASKED = "Proveedor: ¿en qué quedaste con Ana Ruiz?"
OPTIONS = [{"key": "a", "label": "Sí, pásalo"}, {"key": "b", "label": "No"}]


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setenv("POLAR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("POLAR_OWNER_FIRST_NAME", "Álex")
    return db.connect(tmp_path / "polar.db")


def ask(title, who=A, *more):
    return cli.main(["ask", "decision", "--title", title, "--option", "a:Sí", "--option", "b:No",
                     "--requester", who + " pane"] + list(more))


def seed(conn, title, who=B):
    return db.create_request(conn, "decision", title, "", who + " pane", options=OPTIONS)


def decide(conn, rid, hours_ago, status="chosen", result=None):
    at = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert db.transition(conn, rid, "pending", status, decided_at=at,
                         result_json=json.dumps(result or {"option": "a"}))


def count(conn):
    return len(db.list_requests(conn))


def rows(conn):
    return conn.execute("SELECT COUNT(*) c FROM requests").fetchone()["c"]


# 1. the check never stops a card
@pytest.mark.parametrize("column,value,status", [
    ("result_json", "[1]", "chosen"),
    ("created_at", "ayer", "pending"),
])
def test_a_broken_match_fails_open(store, capsys, column, value, status):
    old = seed(store, KIT)
    if status == "chosen":
        decide(store, old, 1)
    store.execute("UPDATE requests SET %s=? WHERE id=?" % column, (value, old))
    assert ask(KIT) == 0
    err = capsys.readouterr().err.strip()
    assert len(err.splitlines()) == 1 and "duplicate check failed" in err
    assert rows(store) == 2


@pytest.mark.parametrize("column,value", [("options_json", "{bad"), ("title", b"\x00\x01"), ("title", 5)])
def test_a_broken_candidate_is_skipped_by_itself(store, capsys, column, value):
    good, bad = seed(store, KIT), seed(store, KIT, C)
    store.execute("UPDATE requests SET %s=? WHERE id=?" % column, (value, bad))
    assert ask(KIT) == 2
    err = capsys.readouterr().err
    assert good in err and bad not in err
    store.execute("DELETE FROM requests WHERE id=?", (good,))
    assert ask(KIT) == 0


@pytest.mark.parametrize("value", ["[1]", '{"links":5}'])
def test_broken_extras_of_a_candidate_do_not_matter(store, value):
    old = seed(store, KIT)
    store.execute("UPDATE requests SET extras_json=? WHERE id=?", (value, old))
    assert ask("¿Quitamos la llave del modelo del portal?") == 0
    assert ask(KIT) == 2


def test_owner_prefix_needs_the_setting(monkeypatch):
    one, two = "Alex: entra al panel para ampliar el disco", "Entra al panel para ampliar el disco"
    monkeypatch.delenv("POLAR_OWNER_FIRST_NAME", raising=False)
    assert not db.similar_titles(one, two)
    monkeypatch.setenv("POLAR_OWNER_FIRST_NAME", "Álex")
    assert db.similar_titles(one, two)


# 2. machine cards with a session requester
@pytest.mark.parametrize("title", ["Una sesión pasó US$40: ¿sigue?", "Te espera: registro del flujo"])
def test_skipped_titles_are_neither_checked_nor_candidates(store, title):
    seed(store, title)
    assert ask(title) == 0
    assert db.find_similar_cards(store, title, C) == []


# 3. only near-identical titles
@pytest.mark.parametrize("one,two", [
    (KIT, KIT),
    (ASKED, ASKED),
    ("Alex: entra al panel en tu laptop para ampliar el disco del bot",
     "Entra al panel en la laptop para ampliar el disco del bot"),
    ("Luis: ¿le pagamos los $3,700?", "Luis: ¿le pagamos los $3700?"),
    ("¿Mando tu guía de pagos a Ana?", "¿Mando la guía de pagos a Ana?"),   # only fillers differ
    ("¿La mando?", "¿la mando"),                                            # short, but word for word
])
def test_near_identical_titles_refuse(store, one, two):
    seed(store, one)
    assert ask(two) == 2


@pytest.mark.parametrize("one,two", [
    (KIT, KIT_BARS),
    ("Release b640: portal de facturas", "Release b641: portal de facturas"),
    ("¿Cierro la semana 50 del cliente?", "¿Cierro la semana 51 del cliente?"),
    ("Proveedor: ¿pagar los $3,700 como ajuste?", "Proveedor: ¿pagar los $5,200 como ajuste?"),
    ("¿Publico el portal en staging?", "¿Publico el portal en producción?"),
    ("¿Enciendo el aviso de pagos?", "¿Apago el aviso de pagos?"),
    ("¿Le contesto a Luis?", "¿Le contesto a Eva?"),
    ("Luis: ¿le mando el resumen de pagos pendientes?", "Eva: ¿le mando el resumen de pagos pendientes?"),
    ("Cliente: ¿la mando?", "¿La mando?"),
    ("¿Lo mando con el archivo adjunto?", "¿No lo mando con el archivo adjunto?"),
    ("¿Cobrar desde el lunes?", "¿Cobrar hasta el lunes?"),
    ("¿Te lo mando?", "¿La mando?"),
    ("Revertir: merge del CI speedup portal", "merge del CI speedup portal"),
    ("Pagos del 12/11", "Pagos del 11/12"),
    ("No mandar el reporte semanal de flotas a Finanzas hoy", "Mandar el reporte semanal de flotas a Finanzas hoy"),
    ("Revertir: merge del CI speedup portal de flotas en staging hoy",
     "merge del CI speedup portal de flotas en staging hoy"),
    ("Luis: avisa del cambio a Eva", "Eva: avisa del cambio a Luis"),
    ("¿Mando la guía nueva de pagos semanales al equipo de flotas?",
     "¿Mando la guía nueva de pagos semanales al equipo de flotas foráneas?"),
    # one other word in a long title
    ("alfa beta gamma delta epsilon zeta eta theta iota kappa lambda mu staging",
     "alfa beta gamma delta epsilon zeta eta theta iota kappa lambda mu produccion"),
    ("¿Quitamos la llave del modelo del portal?", "¿Le pedimos a Luis borrar del servidor la llave del modelo?"),
    ("Panel: el correo pide un segundo código; el primero no creó la llave",
     "Panel, aprobar algo riesgoso: ¿cada oficina elige passkey o código, o sólo passkey?"),
    ("Película del panel: ¿qué música?", "Película del panel: ¿quién narra?"),
])
def test_different_questions_are_allowed(store, one, two):
    seed(store, one)
    assert ask(two) == 0
    decide(store, seed(store, one), 1)
    assert not db.similar_titles(two, one)


def test_a_shared_url_does_not_count(store):
    title = "Kit del panel: ¿lo apruebas?"
    db.create_request(store, "decision", title, "", B, options=OPTIONS,
                      extra={"links": ["PR=https://example.com/pr/1"]})
    assert ask("Panel: ¿apruebas el kit nuevo con colores?", A, "--link", "V=https://example.com/pr/1") == 0


def test_questions_card_is_checked(store, capsys, tmp_path):
    old = seed(store, KIT)
    qf = tmp_path / "q.json"
    qf.write_text(json.dumps([{"key": "q1", "text": "¿Sí?"}]))
    assert cli.main(["ask", "questions", "--title", KIT, "--question-file", str(qf), "--requester", A]) == 2
    assert old in capsys.readouterr().err and count(store) == 1


# 4. the 48 hour window, also for revise
@pytest.mark.parametrize("status", ["chosen", "revise"])
def test_window_of_48_hours(store, status):
    decide(store, seed(store, KIT), 3, status)
    assert ask(KIT) == 2
    store.execute("DELETE FROM requests")
    decide(store, seed(store, KIT), 60, status)
    assert ask(KIT) == 0


def test_an_old_open_card_still_refuses(store):
    old = seed(store, KIT)
    store.execute("UPDATE requests SET created_at='2026-01-01T00:00:00Z' WHERE id=?", (old,))
    assert ask(KIT) == 2


# 5. questions answers as text and label
def test_questions_answer_shows_text_and_label(store, capsys):
    rid = db.create_request(store, "questions", KIT, "", B, options=[
        {"key": "q1", "text": "¿Lo paso hoy?", "options": [{"key": "s", "label": "Sí, hoy"}]},
        {"key": "q2", "text": "¿A quién aviso?", "options": []}])
    decide(store, rid, 1, "answered", {"answers": {"q1": {"option": "s"}, "q2": {"option": None, "text": "A Ana"}}})
    assert ask(KIT) == 2
    err = capsys.readouterr().err
    assert "¿Lo paso hoy? Sí, hoy" in err and "¿A quién aviso? A Ana" in err and "q1" not in err


# 6 and 7. the two refusals
def test_refusal_wording_and_new(store, capsys):
    old = seed(store, KIT)
    decide(store, old, 3)
    assert ask(KIT) == 2
    err = capsys.readouterr().err
    assert "A card with almost the same title exists: %s chosen 0 min %s «%s»" % (old, B[:8], KIT) in err
    assert "owner: «Sí, pásalo»" in err
    assert ("Same question: use its answer, or wait for it, and send no card. "
            "A different question: run the same command with --new.") in err
    assert "--replaces" not in err
    assert ask(KIT, A, "--new") == 0


def test_own_open_card_offers_replaces(store, capsys):
    mine = seed(store, KIT, A)
    assert ask(KIT) == 2
    assert "--replaces %s" % mine in capsys.readouterr().err
    assert ask(KIT, A, "--replaces", mine) == 0
    assert db.get(store, mine)["status"] == "replaced"


def test_replaces_is_refused_over_a_third_session(store, capsys):
    mine, third = seed(store, KIT, A), seed(store, KIT, C)
    assert ask(KIT, A, "--replaces", mine) == 2
    err = capsys.readouterr().err
    assert third in err and "--replaces" not in err
    assert db.get(store, mine)["status"] == "pending"


def test_replaces_a_chosen_card_refuses_and_creates_nothing(store, capsys):
    old = seed(store, KIT, A)
    decide(store, old, 1)
    assert ask("Otra cosa distinta", A, "--replaces", old) == 2
    lines = capsys.readouterr().err.strip().splitlines()
    assert len(lines) == 2
    assert "chosen" in lines[0] and "Sí, pásalo" in lines[0] and "nothing was created" in lines[0]
    assert lines[1] == ("Read the answer shown; if you still need a card, send it without --replaces and with --new.")
    assert count(store) == 1


def test_replaces_refusal_of_a_reply_does_not_name_new(store, capsys):
    assert cli.main(["ask", "reply", "--title", "T", "--channel", "C1", "--text", "Hola", "--requester", A,
                     "--replaces", "nope"]) == 2
    err = capsys.readouterr().err
    assert "no card has this id" in err and "without --replaces" in err and "--new" not in err


def test_replaces_a_broken_chosen_row_still_says_why(store, capsys):
    old = seed(store, KIT, A)
    decide(store, old, 1)
    store.execute("UPDATE requests SET options_json='{bad' WHERE id=?", (old,))
    assert ask("Otra cosa", A, "--replaces", old) == 2
    assert "chosen" in capsys.readouterr().err and rows(store) == 1


@pytest.mark.parametrize("who", ["prod-op op1 " + A, "release-desk", "watchdog", "agent-bus-wake"])
def test_system_senders_are_not_checked(store, who):
    seed(store, KIT)
    assert cli.main(["ask", "decision", "--title", KIT, "--option", "a:Sí", "--option", "b:No",
                     "--requester", who]) == 0


def test_reply_and_report_cards_are_not_checked(store, tmp_path):
    seed(store, KIT)
    assert cli.main(["ask", "reply", "--title", KIT, "--channel", "C1", "--text", "Hola", "--requester", A]) == 0
    text = tmp_path / "r.md"
    text.write_text("Resultado: listo.\n\n## Qué revisé\nLas pruebas en verde.")
    assert cli.main(["report", "--title", KIT, "--text-file", str(text), "--requester", A]) == 0
