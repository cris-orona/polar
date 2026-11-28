"""«Go a todos los B»: one web Go for the open lane B steps of prod-op that the owner saw."""
from polar import db
from tests.test_webapi import call, shown, web  # noqa: F401  (web is a fixture)

GO_NO = [{"key": "go", "label": "Correr en producción"}, {"key": "no", "label": "No correr"}]


def step(conn, title, requester="prod-op abc s1", options=GO_NO):
    return db.create_request(conn, "decision", title, "c", requester, options=options)


def go_all(server, ids):
    return call(server, body={"action": "go_all_b", "ids": ids})


def test_go_all_b_moves_only_the_b_steps_he_saw(web, polar, conn):
    b1, b2 = step(conn, "Producción (B): flag x · 1"), step(conn, "Producción (B): flag y · 2")
    c = step(conn, "Producción: pago · 3")
    other = step(conn, "Producción (B): parece B", requester="sesion-x")
    for rid in (b1, b2, c, other):
        shown(polar, rid)
    late = step(conn, "Producción (B): llegó después · 4")
    shown(polar, late)
    code, out = go_all(web, [b1, b2, c, other])
    assert code == 200 and out["done"] == [b1, b2] and out["skipped"] == [c, other]
    assert db.get(conn, b1)["result"] == {"option": "go", "src": "web"}
    for rid in (c, other, late):
        assert db.get(conn, rid)["status"] == "shown"


def test_go_all_b_needs_the_prod_gate(web, polar, conn, monkeypatch):
    b1 = step(conn, "Producción (B): flag x · 1")
    shown(polar, b1)
    monkeypatch.setenv("POLAR_WEB_ALLOW", "send")
    code, out = go_all(web, [b1])
    assert code == 403 and "Slack" in out["error"]
    assert db.get(conn, b1)["status"] == "shown"


def test_go_all_b_refuses_bad_lists_and_closed_cards(web, polar, conn):
    b1 = step(conn, "Producción (B): flag x · 1")
    odd = step(conn, "Producción (B): tres opciones · 5",
               options=GO_NO + [{"key": "luego", "label": "Luego"}])
    shown(polar, b1)
    shown(polar, odd)
    assert go_all(web, [])[0] == 400
    assert go_all(web, "x")[0] == 400
    assert go_all(web, [b1, b1])[0] == 400
    assert go_all(web, ["z"] * 1 + [str(i) for i in range(20)])[0] == 400
    code, out = go_all(web, [odd])
    assert code == 409 and out["skipped"] == [odd]
    assert go_all(web, [b1])[0] == 200
    code, out = go_all(web, [b1])  # a second tap: the card is no longer open
    assert code == 409 and out["done"] == []
