"""`polar task-open`: the leader session opens a task. The bus is faked."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from polar import cli, db, tasks
from polar.tasks import Tasks

SID = "0a1b2c3d-1111-2222-3333-444455556666"
OTHER = "9f9f9f9f-1111-2222-3333-444455556666"
BUS = "/x/agent-bus"
TEXT = "Revisa las tarifas\ndel cliente\n\n" + "x" * 4000 + " fin"


def held_by(holder):
    return 0, json.dumps({"lane": "leader", "holder": holder, "title": "t", "host": "local", "since": "x"})


class Bus:
    def __init__(self):
        self.answer = held_by(SID)
        self.calls = []
        self.boom = False

    def __call__(self, argv, timeout=15):
        self.calls.append((argv, timeout))
        if self.boom:
            raise OSError("boom")
        return self.answer

    def delivers(self):
        return [argv for argv, _ in self.calls if argv[1:2] == ["deliver"]]


@pytest.fixture
def bus(monkeypatch, tmp_path):
    monkeypatch.setenv("POLAR_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_BUS_BIN", BUS)
    monkeypatch.setenv("POLAR_SESSION_ID", SID)  # the session that runs the command
    monkeypatch.setattr(cli, "_process_session_id", lambda: "")  # not the session that runs these tests
    for name in ("POLAR_LEADER_LANE", "POLAR_LEADER_OPEN_MAX"):
        monkeypatch.delenv(name, raising=False)
    fake = Bus()
    monkeypatch.setattr(tasks, "default_sh", fake)
    return fake


@pytest.fixture
def run(bus, tmp_path, capsys):
    step = tmp_path / "task.md"
    step.write_text(TEXT + "\n")

    def go(*extra, requester=SID + " task-ab12cd34"):
        argv = ["task-open", "--title", "Tarifas", "--text-file", str(step), *extra]
        if requester is not None:
            argv += ["--requester", requester]
        rc = cli.main(argv)
        cap = capsys.readouterr()
        return rc, cap.out, cap.err

    return go


def rows():
    return [dict(r) for r in db.connect().execute("SELECT * FROM tasks ORDER BY rowid").fetchall()]


def seed(n, status, msg_ts="leader:seed", hours=0, **extra):
    conn = db.connect()
    tk = Tasks(conn, None, "")
    at = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for i in range(n):
        tid = tk._insert("task", status, "t", "t", "", "", "%s-%s-%d-%d" % (msg_ts, status, hours, i), **extra)
        conn.execute("UPDATE tasks SET created_at=? WHERE id=?", (at, tid))


def test_leader_opens_a_queued_task(bus, run):
    rc, out, _ = run("--tier", "routine", "--area", "personal", requester=None)
    assert rc == 0
    [t] = rows()
    assert json.loads(out) == {"id": t["id"], "where": "server", "status": "queued", "place_by": "auto",
                               "place_why": "En el servidor: no pude ver si la laptop tiene lugar"}
    assert (t["kind"], t["status"], t["where_hint"], t["tier"], t["area"]) == (
        "task", "queued", "server", "routine", "personal")
    assert t["requester"] == SID and t["title"] == "Tarifas" and t["thread_ts"] == ""
    assert t["msg_ts"].startswith("leader:") and "--place" not in t["text"]
    assert bus.calls == [([BUS, "lane", "who", "leader", "--json"], 5), ([BUS, "laptop-room", "--json"], 3)]


def test_effort_is_stored_and_reaches_the_laptop_queue(bus, run, capsys):
    assert run("--tier", "build", "--effort", "xhigh", "--where", "laptop")[0] == 0
    assert run("--tier", "build")[0] == 0
    a, b = rows()
    assert a["effort"] == "xhigh" and b["effort"] is None
    assert cli.main(["queue", "--json"]) == 0
    assert [q["effort"] for q in json.loads(capsys.readouterr().out)] == ["xhigh", None]


def test_bad_effort_is_refused(bus, run, capsys):
    with pytest.raises(SystemExit) as e:
        run("--effort", "huge")
    err = capsys.readouterr().err
    assert e.value.code == 2 and "--effort" in err and "xhigh" in err and not rows()
    with pytest.raises(ValueError, match="--effort"):
        Tasks(db.connect(), None, "").create_leader_task("t", "x", SID, effort="huge")


@pytest.mark.parametrize("extra,answer,want", [
    (("--effort", "max"), (0, "--model opus --effort max\n"), "--model opus --effort max "),
    (("--effort", "max"), (0, "--model opus\n"), "--model opus --effort max "),  # an older bus
    (("--effort", "low", "--tier", "build"), None, "--model opus --effort low "),  # the bus fails
    (("--tier", "routine"), None, "--model opus --effort medium "),
    ((), (0, "--model opus\n"), "--model opus --session-id"),
])
def test_server_start_passes_the_effort(bus, run, monkeypatch, tmp_path, extra, answer, want):
    for name, value in (("POLAR_WORK_DIR", "w"), ("POLAR_PERSONAL_DIR", "p"), ("POLAR_CLAUDE_JSON", "c.json")):
        monkeypatch.setenv(name, str(tmp_path / value))
    monkeypatch.setenv("POLAR_CLAUDE_BIN", "/x/claude")
    assert run(*extra)[0] == 0
    calls = []

    def sh(argv, timeout=15):
        calls.append(argv)
        if argv[1] == "start-flag":
            if answer is None:
                raise OSError("no bus")
            return answer
        return 0, ""
    tk = Tasks(db.connect(), None, "", sh=sh)
    monkeypatch.setattr(tk, "status_line", lambda *a, **k: None)
    assert tk.launch(tk.rows("task")[0])
    [start] = [c for c in calls if c[1] == "start-flag"]
    assert "--with-effort" in start and ("--effort" in start) == ("--effort" in extra)
    [new] = [c[-1] for c in calls if c[1] == "new-session"]
    assert want in new


def test_return_instruction_is_one_first_line(bus, run):
    assert run()[0] == 0
    [t] = rows()
    first, blank, rest = t["text"].split("\n", 2)
    assert first.startswith("[Tarea abierta por el líder") and first.endswith("]") and first.count("]") == 1
    ref = t["msg_ts"].replace("leader:", "task:")
    assert "agent-bus deliver %s --ref %s --from task --place task-ab12cd34 --text-file <archivo>" % (SID, ref) in first
    assert "polar report" in first and "<<" not in t["text"]
    assert blank == "" and rest == TEXT


def test_requester_of_the_caller_is_stored_with_its_place(bus, run):
    assert run(requester=SID + " pane")[0] == 0
    [t] = rows()
    assert t["requester"] == SID + " pane" and "--place pane " in t["text"].split("\n")[0]


def test_requester_id_is_stored_as_the_bus_has_it(bus, run):
    assert run(requester=SID.upper() + " pane")[0] == 0  # `tell_leader` reads the id from this field
    [t] = rows()
    assert t["requester"] == SID + " pane"


@pytest.mark.parametrize("requester", [SID + " pane", None])
def test_another_session_cannot_pose_as_the_leader(bus, run, monkeypatch, requester):
    monkeypatch.setenv("POLAR_SESSION_ID", OTHER)
    rc, out, err = run(requester=requester)
    assert rc == 2 and not out and not rows()
    assert ("otra sesión" in err) and err.count("\n") == 1


def test_refuses_with_no_session_id(bus, run, monkeypatch):
    monkeypatch.setattr(cli, "find_session_id", lambda **kw: "")
    rc, _, err = run(requester=None)
    assert rc == 2 and "no sé qué sesión llama" in err and not rows() and not bus.calls


def test_refuses_a_requester_with_no_session_id(bus, run):
    rc, _, err = run(requester="abc task-12345678")
    assert rc == 2 and "otra sesión" in err and not rows() and not bus.calls


def test_area_defaults_to_the_area_of_the_leader(bus, run):
    Tasks(db.connect(), None, "")._insert("task", "done", "t", "t", "", "", None,
                                          session_id=SID, area="personal")
    assert run()[0] == 0
    assert rows()[-1]["area"] == "personal"


@pytest.mark.parametrize("where", ["server", "laptop"])
def test_where_values(bus, run, where):
    rc, out, _ = run("--where", where)
    assert rc == 0 and json.loads(out)["where"] == where
    assert rows()[0]["where_hint"] == where  # laptop is not laptop-only: the server takes it after the grace


def test_unknown_where_raises(bus):
    with pytest.raises(ValueError, match="server o laptop"):
        Tasks(db.connect(), None, "").create_leader_task("t", "x", SID, where="moon")
    assert not rows() and not bus.calls


@pytest.mark.parametrize("answer,cause", [
    (held_by(OTHER), "otra sesión"),
    ((3, '{"lane": "leader", "holder": null}'), "nadie tiene el carril"),
    ((0, '{"lane": "leader", "holder": null}'), "nadie tiene el carril"),
    ((1, "usage: agent-bus <command>"), "código 1"),  # a bus with no `lane` command
    ((2, ""), "código 2"),
    ((4, ""), "código 4"),
    ((None, ""), "no respondió"),  # timeout or no binary
    ((0, "not json"), "ilegible"),
    ((0, "[]"), "ilegible"),
    ((0, "{}"), "ilegible"),
])
def test_refuses_without_the_lane(bus, run, answer, cause):
    bus.answer = answer
    rc, out, err = run()
    assert rc == 2 and not out and not rows()
    assert err.startswith("polar: solo la sesión líder abre tareas (carril «leader»).")
    assert cause in err and err.count("\n") == 1


def test_holder_in_upper_case_is_the_caller(bus, run):
    bus.answer = held_by(SID.upper())
    assert run()[0] == 0 and len(rows()) == 1


def test_environment_does_not_loosen_the_gate(bus, run, monkeypatch):
    monkeypatch.setenv("POLAR_LEADER_LANE", "other-lane")
    monkeypatch.setenv("POLAR_LEADER_OPEN_MAX", "99")
    for _ in range(8):
        assert run()[0] == 0
    assert run()[0] == 2 and len(rows()) == 8
    asked = [argv[1:] for argv, _ in bus.calls]
    assert asked.count(["lane", "who", "leader", "--json"]) == 9
    assert all(a[0] in ("lane", "deliveries", "laptop-room") for a in asked)  # deliveries: a full limit looks for a result


def test_open_limit_counts_queued_and_running(bus, run):
    seed(5, "queued", where_hint="server")
    seed(2, "running")
    assert run()[0] == 0  # the eighth
    rc, _, err = run()
    assert rc == 2 and "corriendo en %s: 8 de 8" % tasks.SERVER_LABEL in err and "dile al dueño antes de abrir más" in err
    assert len(rows()) == 8


def test_each_machine_has_its_own_limit(bus, run):
    seed(4, "queued", where_hint="laptop")
    seed(4, "running", host="laptop", where_hint="server")  # the laptop took it: it holds no place of the server
    rc, _, err = run("--where", "laptop")
    assert rc == 2 and "corriendo en la laptop: 8 de 8" in err
    assert run("--where", "server")[0] == 0


def test_full_server_does_not_block_the_laptop(bus, run):
    seed(8, "running", where_hint="laptop")  # the server took them after the grace: they count on the server
    assert run("--where", "server")[0] == 2
    assert run("--where", "laptop")[0] == 0


@pytest.mark.parametrize("busy,starts", [(7, True), (8, False)])
def test_server_takes_a_laptop_task_only_within_its_own_limit(bus, monkeypatch, busy, starts):
    monkeypatch.setenv("POLAR_LAPTOP_GRACE", "-1")
    seed(busy, "running")
    seed(1, "queued", msg_ts="leader:lap", where_hint="laptop")
    seed(1, "queued", msg_ts="web:other", where_hint="server")
    tk = Tasks(db.connect(), None, "")
    began, said = [], []
    monkeypatch.setattr(tk, "live_sessions", lambda: [])
    monkeypatch.setattr(tk, "free_gb", lambda: None)
    monkeypatch.setattr(tk, "launch", lambda t: began.append(t["msg_ts"]))
    monkeypatch.setattr(tk, "status_line", lambda tid, text: said.append(text))
    tk.launch_queued()
    # at the limit the laptop task waits, says so once, and does not hold back the next task
    assert began == ["leader:lap-queued-0-0" if starts else "web:other-queued-0-0"]
    tk.launch_queued()
    assert len(said) == (0 if starts else 1)


@pytest.mark.parametrize("status", ["parked", "done", "failed"])
def test_open_limit_ignores_tasks_that_hold_no_slot(bus, run, status):
    seed(5, status)
    assert run()[0] == 0


def test_no_daily_limit(bus, run):
    seed(20, "done")
    assert run()[0] == 0 and len(rows()) == 21


def test_other_tasks_do_not_count(bus, run):
    seed(8, "queued", msg_ts="web:x", where_hint="server")
    seed(20, "done", msg_ts="web:x")
    Tasks(db.connect(), None, "").create_handoff("h", "paso", SID + " x")
    assert run()[0] == 0


def test_refusal_by_a_limit_leaves_no_transaction(bus):
    seed(8, "queued", where_hint="server")
    conn = db.connect()
    tk = Tasks(conn, None, "")
    with pytest.raises(ValueError, match="8 de 8"):
        tk.create_leader_task("t", "x", SID)
    assert not conn._conn.in_transaction
    conn.execute("UPDATE tasks SET status='done'")
    assert tk.create_leader_task("t", "x", SID) and not conn._conn.in_transaction


def test_locked_database_rolls_back_and_exits_2(bus, run, monkeypatch):
    seen = []

    def locked(self, *a, **kw):
        seen.append(self.conn)
        assert self.conn._conn.in_transaction
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Tasks, "_insert", locked)
    rc, out, err = run()
    assert rc == 2 and not out and err == "polar: database is locked\n"
    assert not seen[0]._conn.in_transaction and not rows()


def test_no_task_id_exits_2(bus, run, monkeypatch):
    monkeypatch.setattr(Tasks, "_insert", lambda self, *a, **kw: None)
    rc, out, err = run()
    assert rc == 2 and not out and "no pude crear la tarea" in err


def leader_row(**over):
    return dict({"id": "abcd1234", "title": "Tarifas", "msg_ts": "leader:aaa", "requester": SID + " pane"}, **over)


def plain():
    t = Tasks(None, None, "")
    t.spawn = lambda fn: fn()  # the notice goes out in a thread; here, at once
    return t


def test_tell_leader_delivers_the_failure(bus):
    plain().tell_leader(leader_row(), "sin claude")
    [(argv, _)] = bus.calls
    assert argv[:-1] == [BUS, "deliver", SID, "--from", "task", "--ref", "task-failed:abcd1234", "--text"]
    assert "no arrancó (sin claude)" in argv[-1] and "Tarifas" in argv[-1]


@pytest.mark.parametrize("over", [{"msg_ts": "web:aaa"}, {"msg_ts": None}, {"requester": ""},
                                  {"requester": None}, {"requester": "laptop 5"}])
def test_tell_leader_skips_other_tasks(bus, over):
    plain().tell_leader(leader_row(**over), "x")
    assert not bus.calls


def test_tell_leader_never_raises(bus):
    bus.boom = True
    plain().tell_leader(leader_row(), "x")
    assert len(bus.calls) == 1


def test_tell_leader_stays_out_of_the_daemon_tick(bus):
    t, later = Tasks(None, None, ""), []
    t.spawn = later.append
    t.tell_leader(leader_row(), "x")
    assert not bus.calls and len(later) == 1  # nothing ran yet: the tick goes on
    later[0]()
    assert len(bus.delivers()) == 1


def test_the_live_session_file_goes_before_the_start_id(bus, run, monkeypatch):
    monkeypatch.setenv("POLAR_SESSION_ID", OTHER)  # the id the session started with, old after /clear
    monkeypatch.setattr(cli, "_process_session_id", lambda: SID)
    assert cli.find_session_id() == OTHER and cli.find_session_id(live_first=True) == SID  # other commands: as before
    assert run()[0] == 0
    monkeypatch.setattr(cli, "_process_session_id", lambda: OTHER)
    monkeypatch.setenv("POLAR_SESSION_ID", SID)
    rc, out, err = run()
    assert rc == 2 and not out and "otra sesión" in err


@pytest.mark.parametrize("answer", ["[" * 100000, json.dumps({"holder": [SID]}), json.dumps({"holder": 7}),
                                    json.dumps([SID]), "null"])
def test_an_odd_answer_of_the_bus_refuses(bus, run, answer):
    bus.answer = (0, answer)
    rc, out, err = run()
    assert rc == 2 and not out and "solo la sesión líder" in err
    assert db.connect().execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"] == 0


def test_the_limits_are_read_inside_a_write_lock(bus):
    conn, seen = db.connect(), []
    real = conn.execute
    conn.execute = lambda sql, args=(): (seen.append(sql), real(sql, args))[1]
    assert Tasks(conn, None, "").create_leader_task("Tarifas", "Revisa", SID)
    sql = [s.strip() for s in seen]
    # an earlier count only decides if Polar looks for results: the last one decides the limit
    count = max(i for i, s in enumerate(sql) if s.startswith("SELECT COUNT(*) AS n FROM tasks"))
    insert = max(i for i, s in enumerate(sql) if s.startswith("INSERT INTO tasks"))
    assert sql.index("BEGIN IMMEDIATE") < count < insert < sql.index("COMMIT")


@pytest.fixture
def launcher(bus, bot, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))  # work folder and folder trust stay in tmp
    monkeypatch.setenv("POLAR_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("POLAR_CLAUDE_JSON", str(tmp_path / "claude.json"))
    monkeypatch.setenv("POLAR_TMUX_BIN", "/x/tmux")
    monkeypatch.delenv("POLAR_TASK_MAX", raising=False)

    def sh(argv, timeout=15):
        bus.calls.append((argv, timeout))
        if argv[1:3] == ["lane", "who"]:
            return held_by(SID)
        return 1, ""  # no tmux sessions, and new-session fails

    t = Tasks(db.connect(), bot, "owner", sh=sh, sleep=lambda s: None)
    t.spawn = lambda fn: fn()
    return t


@pytest.mark.parametrize("claude,why", [(None, "no encuentro claude"), ("/x/claude", "no pude abrir la sesión")])
def test_failed_start_tells_the_leader(bus, launcher, claude, why):
    launcher.claude_bin = lambda: claude
    tid = launcher.create_leader_task("Tarifas", "Revisa", SID)
    launcher.launch_queued()  # the row as the loop reads it
    assert launcher.get(tid)["status"] == "failed"
    [argv] = bus.delivers()
    assert argv[2] == SID and argv[argv.index("--ref") + 1] == "task-failed:" + tid and why in argv[-1]


def test_a_start_that_cannot_write_its_files_fails_and_tells_the_leader(bus, launcher):
    launcher.claude_bin = lambda: "/x/claude"

    def full(work):
        raise OSError("disk full")

    launcher.ensure_trust = full
    tid = launcher.create_leader_task("Tarifas", "Revisa", SID)
    launcher.launch_queued()
    assert launcher.get(tid)["status"] == "failed"  # not «running» with no session
    [argv] = bus.delivers()
    assert argv[2] == SID and "no pude preparar la sesión" in argv[-1]


# -- a task that sent its result holds no place ---------------------------------

def bus_with(bus, *found, rc=0):
    """The fake bus: `lane who` answers as before, `deliveries` gives `found`."""
    def sh(argv, timeout=15):
        bus.calls.append((argv, timeout))
        return (rc, json.dumps(list(found))) if argv[1] == "deliveries" else bus.answer
    return sh


def sent(ref, to=SID, **kw):
    return dict({"ref": ref, "session_id": to, "created_at": "2026-12-25T06:00:00Z", "outcome": None}, **kw)


def full(**extra):
    seed(8, "running", where_hint="server", session_id=OTHER, **extra)


def test_a_result_frees_the_place_and_leaves_the_task_running(bus, run, monkeypatch):
    full()
    before = rows()[0]
    monkeypatch.setattr(tasks, "default_sh", bus_with(bus, sent("task:seed-running-0-0")))
    assert run()[0] == 0  # the ninth: one of the eight delivered
    first = rows()[0]
    assert first["status"] == "running" and first["delivered_at"] == "2026-12-25T06:00:00Z"
    assert first["updated_at"] == before["updated_at"]
    assert run()[0] == 2  # only that place was free


@pytest.mark.parametrize("found,rc", [
    ([sent("task:seed-running-0-0", to=OTHER)], 0),             # a message to the task, not its result
    ([sent("task:seed-running-0-0", outcome="cancelled")], 0),
    ([sent("task-failed:seed-running-0-0"), sent("task:seed-running-0-0-extra"), sent(None), "odd"], 0),
    ([sent("task:seed-running-0-0")], 1),                       # the bus failed
])
def test_other_messages_free_nothing(bus, run, monkeypatch, found, rc):
    full()
    monkeypatch.setattr(tasks, "default_sh", bus_with(bus, *found, rc=rc))
    assert run()[0] == 2 and not any(r["delivered_at"] for r in rows())


def test_leader_results_asks_the_bus_at_most_once_a_minute_and_only_with_open_tasks(bus):
    tk = Tasks(db.connect(), None, "", sh=bus_with(bus))
    tk.leader_results(force=True)
    assert not bus.calls  # no open task
    full()
    tk.leader_results(force=True)
    tk.leader_results()
    assert len(bus.calls) == 1
