import json
import time

import pytest

from polar import cli, db
from polar.tasks import Tasks
from tests.conftest import OWNER
from tests.test_tasks import Sh, msg, texts


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("POLAR_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("POLAR_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("POLAR_PERSONAL_DIR", str(tmp_path / "personal"))
    monkeypatch.setenv("POLAR_CLAUDE_BIN", "/x/claude")
    monkeypatch.setenv("POLAR_TMUX_BIN", "/x/tmux")
    monkeypatch.setenv("POLAR_CLAUDE_JSON", str(tmp_path / "claude.json"))
    monkeypatch.setenv("HOME", str(tmp_path))  # folder trust is checked against ~ (work, personal)
    monkeypatch.setenv("POLAR_PARKED_DIR", str(tmp_path / "parked"))
    monkeypatch.setenv("POLAR_LAPTOP_GRACE", "0")
    monkeypatch.delenv("POLAR_TRIAGE", raising=False)
    monkeypatch.delenv("POLAR_TRIAGE_TIMEOUT", raising=False)


@pytest.fixture
def sh():
    return Sh()


@pytest.fixture
def tk(conn, bot, sh):
    return Tasks(conn, bot, OWNER, sh=sh, sleep=lambda s: None)


def new_task(tk):
    tk.on_message(msg("Revisa el PR de Acme"))
    return tk.rows("task")[0]["id"]


def test_task_waits_in_triage_and_does_not_launch(tk, sh):
    tid = new_task(tk)
    tk.tick()
    assert tk.get(tid)["status"] == "triage" and sh.of("new-session") == []


def test_none_goes_to_queue_and_launches(tk, sh):
    tid = new_task(tk)
    assert tk.triage_set(tid, None)
    tk.tick()
    assert tk.get(tid)["status"] == "running" and len(sh.of("new-session")) == 1
    assert not tk.triage_set(tid, None)  # only a triage task accepts an answer


def test_low_or_bad_confidence_is_none(tk):
    tid = new_task(tk)
    tk.triage_set(tid, "S1", "tab 2", "low", "x")
    assert tk.get(tid)["status"] == "queued"


def test_high_routes_with_button(tk, bot, sh):
    tid = new_task(tk)
    tk.triage_set(tid, "S1", "tab 3 · Acme", "high", "mismo PR")
    tk.tick()
    t = tk.get(tid)
    assert t["status"] == "routed" and sh.of("new-session") == []
    call = bot.of("chat_update")[-1]  # the «Recibido» message turns into the route line
    assert call["text"] == "➡️ Lo mandé a tab 3 · Acme: mismo PR"
    btn = call["blocks"][1]["elements"][0]
    assert btn["action_id"] == "polar_route_new" and btn["text"]["text"] == "No, sesión nueva"
    assert t["card_ts"]


def test_no_button_puts_back_to_queue(tk, polar_like=None):
    tid = new_task(tk)
    tk.triage_set(tid, "S1", "tab 3", "high", "r")
    tk.tick()
    assert tk.route_new(tid)
    assert tk.get(tid)["status"] == "queued"


def test_no_button_after_delivery_does_nothing(tk):
    tid = new_task(tk)
    tk.triage_set(tid, "S1", "tab 3", "high", "r")
    tk.tick()
    assert tk.mark_route_done(tid)
    assert not tk.route_new(tid)
    assert tk.get(tid)["status"] == "routed"


def test_medium_routes_at_once(tk, bot):
    tid = new_task(tk)
    tk.triage_set(tid, "S1", "tab 3 · Acme", "medium", "parece lo mismo")
    tk.tick()
    t = tk.get(tid)
    assert t["status"] == "routed" and t["route_done"] == 0
    assert not any("¿Es de" in x for x in texts(bot))
    call = [c for c in bot.of("chat_postMessage") + bot.of("chat_update") if "coincidencia probable" in c["text"]][-1]
    assert call["text"] == "➡️ Lo mandé a tab 3 · Acme (coincidencia probable): parece lo mismo"
    assert "polar_route_new" in str(call["blocks"])


def test_legacy_confirm_row_route_yes(tk, bot):
    tid = new_task(tk)
    tk.triage_set(tid, "S1", "tab 3 · Acme", "medium", "parece lo mismo")
    tk.update(tid, status="confirm")  # a row from an older version
    tk.tick()
    assert tk.get(tid)["status"] == "confirm"
    assert tk.route_yes(tid)
    assert tk.get(tid)["status"] == "routed"
    assert bot.of("chat_update")


def test_legacy_confirm_row_new_session(tk):
    tid = new_task(tk)
    tk.triage_set(tid, "S1", "tab 3", "medium", "r")
    tk.update(tid, status="confirm")
    tk.tick()
    assert tk.route_new(tid) and tk.get(tid)["status"] == "queued"


def test_triage_timeout_default_and_notice(tk, bot, conn):
    assert tk.triage_timeout() == 300
    tid = new_task(tk)
    tk.tick()
    assert tk.get(tid)["status"] == "triage"
    conn.execute("UPDATE tasks SET created_at='2020-01-01T00:00:00Z' WHERE id=?", (tid,))
    tk.expire_triage()
    assert tk.get(tid)["status"] == "queued"
    assert "Sin respuesta de la laptop; abro sesión nueva." in texts(bot)


def test_confirm_timeout(tk, bot, conn):
    tid = new_task(tk)
    tk.triage_set(tid, "S1", "tab 3", "medium", "r")
    tk.update(tid, status="confirm")
    tk.tick()
    conn.execute("UPDATE tasks SET updated_at='2020-01-01T00:00:00Z' WHERE id=?", (tid,))
    tk.expire_triage()
    assert tk.get(tid)["status"] == "queued"


def test_pick_items_go_through_triage(tk, bot):
    tk.on_message(msg("- a\n- b\n- c"))
    tk.conn.execute("UPDATE picks SET status='open'")
    pid = tk.conn.execute("SELECT id FROM picks").fetchone()["id"]
    ids = tk.start_pick(pid, [0, 2])
    assert [tk.get(i)["status"] for i in ids] == ["triage", "triage"]
    assert len({tk.get(i)["thread_ts"] for i in ids}) == 2  # each item has its own thread
    assert all("Reviso si ya hay una sesión" in t for t in texts(bot)[-2:])


def test_triage_off(tk, monkeypatch):
    monkeypatch.setenv("POLAR_TRIAGE", "0")
    assert tk.get(new_task(tk))["status"] == "queued"


def test_cli_roundtrip(capsys, monkeypatch, tmp_path, tk):
    monkeypatch.setenv("POLAR_DATA_DIR", str(tmp_path / "data"))
    tid = new_task(tk)  # the tk fixture uses the same data dir database? use cli db
    conn = db.connect()
    t = Tasks(conn, None, OWNER)
    tid = t._insert("task", "triage", "T", "texto", "D1", "9.9", "9.9")

    def run(*a):
        code = cli.main(list(a))
        return code, [json.loads(x) for x in capsys.readouterr().out.strip().splitlines()]

    _, out = run("triage", "--json")
    assert [x["id"] for x in out[0]] == [tid] and out[0][0]["text"] == "texto"
    code, _ = run("triage-set", tid, "--match", "S1")
    assert code == 2  # needs label and confidence
    code, out = run("triage-set", tid, "--match", "S1", "--label", "tab 1 · x", "--confidence", "high",
                    "--reason", "mismo tema")
    assert code == 0 and out[0]["set"]
    assert run("triage-set", tid, "--none")[0] == 1  # already answered
    t2 = Tasks(conn, type("B", (), {"chat_postMessage": lambda s, **k: {"ts": "1.1"}})(), OWNER)
    t2.process_triage()
    _, out = run("routes")
    assert out[0][0]["match_session"] == "S1" and out[0][0]["text"] == "texto" and out[0][0]["thread_ts"] == "9.9"
    assert run("route-done", tid)[1][0]["delivered"] is True
    assert run("routes")[1][0] == []
    assert run("route-done", tid)[0] == 1


def test_buttons_work_for_owner_only(polar, bot):
    polar.tasks.sh = Sh()
    polar.tasks.on_message(msg("tarea"))
    tid = polar.tasks.rows("task")[0]["id"]
    polar.tasks.triage_set(tid, "S1", "tab 1", "medium", "r")
    polar.tasks.update(tid, status="confirm")
    polar.tasks.tick()
    polar.on_route_yes("U9", tid)
    assert polar.tasks.get(tid)["status"] == "confirm"
    polar.on_route_yes(OWNER, tid)
    assert polar.tasks.get(tid)["status"] == "routed"


def test_route_failed_opens_new_session(tk, bot):
    tid = new_task(tk)
    tk.triage_set(tid, "S1", "tab 3", "high", "r")
    tk.tick()
    assert tk.route_failed(tid)
    tk.tick()
    assert tk.get(tid)["status"] in ("queued", "running")
    assert any("No pude entregarlo a tab 3" in t for t in texts(bot)) or bot.of("chat_update")


def test_where_server_skips_grace_and_laptop_keeps_it(tk, sh, monkeypatch):
    monkeypatch.setenv("POLAR_LAPTOP_GRACE", "120")
    a = new_task(tk)
    assert tk.triage_set(a, None, where="server")
    assert tk.get(a)["where_hint"] == "server"
    tk.tick()
    assert tk.get(a)["status"] == "running" and len(sh.of("new-session")) == 1


def test_where_laptop_keeps_grace(tk, sh, monkeypatch):
    monkeypatch.setenv("POLAR_LAPTOP_GRACE", "120")
    a = new_task(tk)
    assert tk.triage_set(a, None, where="laptop")
    assert tk.get(a)["where_hint"] == "laptop"
    tk.tick()
    assert tk.get(a)["status"] == "queued" and sh.of("new-session") == []


def test_where_bad_value_refused(tk):
    a = new_task(tk)
    assert not tk.triage_set(a, None, where="moon")


def test_cli_where_and_queue_json(bot, sh, capsys):
    tk = Tasks(db.connect(), bot, OWNER, sh=sh)
    a = new_task(tk)
    assert cli.main(["triage-set", a, "--none", "--where", "server"]) == 0
    capsys.readouterr()
    assert cli.main(["queue", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out[0]["id"] == a and out[0]["where_hint"] == "server"


def test_plan_item_where_validated():
    from polar.tasks import validate_plan
    good = {"groups": [{"key": "now", "items": [{"i": 0, "title": "t", "where": "server"}]}]}
    assert validate_plan(good, 1)["groups"][0]["items"][0]["where"] == "server"
    bad = {"groups": [{"key": "now", "items": [{"i": 0, "title": "t", "where": "x"}]}]}
    with pytest.raises(ValueError):
        validate_plan(bad, 1)


# -- area: the folder of a new session (work that is not team runs outside ~/work, so the
# team memory does not read its prompts) ------------------------------------------------------------------------
def test_area_defaults_to_work_and_launches_in_work(tk, sh, tmp_path):
    a = new_task(tk)
    assert tk.triage_set(a, None, where="server")
    assert tk.get(a)["area"] == "work"
    tk.tick()
    new = sh.of("new-session")[0]
    assert new[5:7] == ["-c", str(tmp_path / "work")]


def test_area_personal_launches_in_the_personal_folder_and_trusts_it(tk, sh, tmp_path):
    a = new_task(tk)
    assert tk.triage_set(a, None, where="server", area="personal")
    tk.tick()
    t = tk.get(a)
    assert t["status"] == "running" and t["area"] == "personal"
    new = sh.of("new-session")[0]
    assert new[5:7] == ["-c", str(tmp_path / "personal")] and (tmp_path / "personal").is_dir()
    assert not (tmp_path / "work").exists()
    projects = json.loads((tmp_path / "claude.json").read_text())["projects"]
    assert projects[str(tmp_path / "personal")]["hasTrustDialogAccepted"] is True


def test_area_bad_value_refused_and_task_stays_in_triage(tk):
    a = new_task(tk)
    assert not tk.triage_set(a, None, area="nonexistent")
    assert tk.get(a)["status"] == "triage"


def test_resume_uses_the_folder_of_the_task_that_started_the_session(tk, sh, tmp_path):
    a = new_task(tk)
    tk.triage_set(a, None, where="server", area="personal")
    tk.tick()
    sid = tk.get(a)["session_id"]
    sh.live = []  # the session ended
    assert tk.resume_session(sid)
    new = [c for c in sh.of("new-session") if "--resume " + sid in c[-1]][0]
    assert new[5:7] == ["-c", str(tmp_path / "personal")]


def test_resume_of_a_session_polar_did_not_start_uses_work(tk, sh, tmp_path):
    sid = "0f0e0d0c-1111-2222-3333-444455556666"
    sh.live = []
    assert tk.resume_session(sid)
    assert sh.of("new-session")[-1][5:7] == ["-c", str(tmp_path / "work")]


def test_handoff_keeps_the_area_of_the_asking_session(tk, sh):
    a = new_task(tk)
    tk.triage_set(a, None, where="server", area="personal")
    tk.tick()
    sid = tk.get(a)["session_id"]
    h = tk.create_handoff("Mira", "Lee la pagina", sid + " task-" + a)
    assert tk.get(h)["area"] == "personal"
    q = [x for x in tk.queue_list() if x["id"] == h][0]
    assert q["area"] == "personal" and q["cwd"] == "~/personal"
    other = tk.create_handoff("Mira", "Otra", "")
    assert tk.get(other)["area"] == "work"


def test_queue_json_carries_area_and_folder(bot, sh, capsys):
    tk = Tasks(db.connect(), bot, OWNER, sh=sh)
    a = new_task(tk)
    b = new_task_text(tk, "Ajusta mi CV")
    assert cli.main(["triage-set", a, "--none", "--where", "laptop"]) == 0
    assert cli.main(["triage-set", b, "--none", "--where", "laptop", "--area", "personal"]) == 0
    capsys.readouterr()
    assert cli.main(["queue", "--json"]) == 0
    out = {q["id"]: q for q in json.loads(capsys.readouterr().out)}
    assert (out[a]["area"], out[a]["cwd"]) == ("work", "~/work")
    assert (out[b]["area"], out[b]["cwd"]) == ("personal", "~/personal")


def test_cli_area_bad_value_is_an_argparse_error(bot, sh):
    tk = Tasks(db.connect(), bot, OWNER, sh=sh)
    a = new_task(tk)
    with pytest.raises(SystemExit):
        cli.main(["triage-set", a, "--none", "--area", "moon"])
    assert tk.get(a)["status"] == "triage"


def new_task_text(tk, text):
    before = {r["id"] for r in tk.rows("task")}
    tk.on_message(msg(text, ts="20.%d" % len(before)))
    return [r["id"] for r in tk.rows("task") if r["id"] not in before][0]


def test_a_match_keeps_its_area_when_the_owner_asks_for_a_new_session(tk, sh, tmp_path):
    a = new_task(tk)
    assert tk.triage_set(a, "S1", "tab 3", "medium", "r", area="personal")
    tk.tick()
    assert tk.get(a)["status"] == "routed"  # a medium match routes at once (2ab578b); «No, sesión nueva» stays
    assert tk.route_new(a)
    tk.tick()
    assert tk.get(a)["status"] == "running"
    assert sh.of("new-session")[-1][5:7] == ["-c", str(tmp_path / "personal")]


def test_a_match_with_no_area_takes_the_area_of_the_matched_session(tk, sh):
    first = new_task(tk)
    tk.triage_set(first, None, where="server", area="personal")
    tk.tick()
    sid = tk.get(first)["session_id"]
    b = new_task_text(tk, "Sigue con lo de mi CV")
    assert tk.triage_set(b, sid, "tab 3", "high", "r")  # the router gave no --area
    assert tk.get(b)["area"] == "personal"
    c = new_task_text(tk, "Otra cosa del mismo tema")
    assert tk.triage_set(c, sid, "tab 3", "high", "r", area="work")  # an explicit area wins
    assert tk.get(c)["area"] == "work"
    d = new_task_text(tk, "Una tarea nueva")
    assert tk.triage_set(d, None)
    assert tk.get(d)["area"] == "work"


def test_an_old_database_gets_the_area_column_with_work(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    db.connect(path)  # today's schema, then take the column away: a database from before 2026-11-26
    raw = sqlite3.connect(path)
    raw.execute("ALTER TABLE tasks DROP COLUMN area")
    raw.execute("INSERT INTO tasks(id, kind, status, title, text, channel, created_at, updated_at) "
                "VALUES('t-old', 'task', 'queued', 't', 'x', 'D1', '2026-11-26 10:00:00', '2026-11-26 10:00:00')")
    raw.commit()
    raw.close()
    conn = db.connect(path)
    assert conn.execute("SELECT area FROM tasks WHERE id='t-old'").fetchone()["area"] == "work"


# -- tier: routine starts on Sonnet, build on Opus (set by the router in triage) --------------------------------
def test_tier_stored_and_validated(tk):
    a = new_task(tk)
    assert not tk.triage_set(a, None, tier="huge")  # refused, and the task stays in triage
    assert tk.get(a)["status"] == "triage" and tk.get(a)["tier"] is None
    assert tk.triage_set(a, None, tier="routine")
    assert tk.get(a)["tier"] == "routine"
    b = new_task_text(tk, "otro")
    assert tk.triage_set(b, "S1", "tab 3", "high", "r", tier="build")  # a match stores it too
    assert tk.get(b)["tier"] == "build"
    c = new_task_text(tk, "otro mas")
    assert tk.triage_set(c, None)
    assert tk.get(c)["tier"] is None


def test_cli_triage_set_tier(bot, sh, capsys):
    tk = Tasks(db.connect(), bot, OWNER, sh=sh)
    a = new_task(tk)
    assert cli.main(["triage-set", a, "--none", "--tier", "routine"]) == 0
    capsys.readouterr()
    assert cli.main(["queue", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["tier"] == "routine"
    b = new_task_text(tk, "uno mas")
    with pytest.raises(SystemExit):  # argparse refuses any other value
        cli.main(["triage-set", b, "--none", "--tier", "huge"])
    assert tk.get(b)["status"] == "triage"
    assert cli.main(["tasks", "--json"]) == 0
    rows = {r["id"]: r for r in json.loads(capsys.readouterr().out)}
    assert rows[a]["tier"] == "routine" and rows[b]["tier"] is None


def test_routine_launch_passes_tier_and_adds_the_line(tk, sh, tmp_path):
    a = new_task(tk)
    assert tk.triage_set(a, None, where="server", tier="routine")
    tk.tick()
    row = tk.get(a)
    assert row["status"] == "running"
    assert sh.of("start-flag")[0][2:] == ["--session", row["session_id"], "--text=" + row["text"], "--tier", "routine",
                                            "--with-effort"]
    brief = (tmp_path / "data/briefs" / (row["tmux"] + ".txt")).read_text()
    assert "triaged as routine and runs on Sonnet" in brief and "[opus: <reason>]" in brief


def test_build_and_no_tier_launch_as_before(tk, sh, tmp_path):
    a = new_task(tk)
    assert tk.triage_set(a, None, where="server", tier="build")
    b = new_task_text(tk, "sin nivel")
    assert tk.triage_set(b, None, where="server")
    tk.tick()
    tk.tick()
    calls = sh.of("start-flag")
    assert calls[0][5:] == ["--tier", "build", "--with-effort"] and calls[1][5:] == ["--with-effort"]
    starts = [c[-1] for c in sh.of("new-session")]
    assert "--model opus --effort high " in starts[0] and "--effort" not in starts[1]  # the fake bus is an older one
    for tid in (a, b):
        row = tk.get(tid)
        brief = (tmp_path / "data/briefs" / (row["tmux"] + ".txt")).read_text()
        assert "triaged as routine" not in brief
    assert all("--model opus " in c[-1] for c in sh.of("new-session"))  # the default fake bus answers opus


def test_routine_launch_without_a_bus_answer_falls_back_to_opus(tk, sh):
    sh.start_flag = (1, "usage: agent-bus ...")
    a = new_task(tk)
    assert tk.triage_set(a, None, where="server", tier="routine")
    tk.tick()
    assert sh.of("new-session")[0][-1].count("--model opus --effort medium ") == 1
