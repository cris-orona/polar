"""Nobody names a machine: Polar puts the task on the laptop when it has room, else on the server."""
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pytest

from polar import cli, db, place, tasks
from polar.tasks import Tasks, validate_plan
from tests.conftest import OWNER
from tests.test_tasks import Sh as BaseSh

LEAD = "0a1b2c3d-1111-2222-3333-444455556666"
LAP = "1b1b1b1b-1111-2222-3333-444455556666"
BUS = "/x/agent-bus"


def ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def room(tasks_=0, limit=8, at=None):
    """`agent-bus laptop-room --json` of a laptop with room, in the shape that Polar reads."""
    at = at or ago(0)
    return 0, json.dumps({"available": True, "code": "free", "why": "laptop libre", "at": at,
                          "room": {"polar_tasks": tasks_, "polar_limit": limit, "measured_at": at}})


def closed(why="laptop cerrada"):
    return 0, json.dumps({"available": False, "code": "lid_closed", "why": why, "room": {}, "at": ago(0)})


class Sh(BaseSh):
    """Also answers the laptop room and the leader lane."""

    def __init__(self):
        super().__init__()
        self.room = room()
        self.asked = []  # (argv, timeout) of each look at the laptop
        self.session = 0, "{}"  # the answer of `session <id>`: no such session
        self.sessions = {}      # session id -> its own answer
        self.sids = []          # the id of each `session <id>` call

    def __call__(self, argv, timeout=15):
        if argv[1:2] == ["laptop-room"]:
            self.asked.append((argv, timeout))
            if isinstance(self.room, Exception):
                raise self.room
            return self.room
        if argv[1:2] == ["session"]:
            self.sids.append(argv[2])
            return self.sessions.get(argv[2], self.session)
        if argv[1:2] == ["lane"]:
            return 0, json.dumps({"holder": LEAD})
        return super().__call__(argv, timeout)


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    for k, v in {"POLAR_DATA_DIR": tmp_path / "data", "POLAR_WORK_DIR": tmp_path / "work", "HOME": tmp_path,
                 "POLAR_CLAUDE_BIN": "/x/claude", "POLAR_TMUX_BIN": "/x/tmux", "AGENT_BUS_BIN": BUS,
                 "POLAR_CLAUDE_JSON": tmp_path / "claude.json", "POLAR_PARKED_DIR": tmp_path / "parked",
                 "POLAR_TRIAGE": "0"}.items():
        monkeypatch.setenv(k, str(v))
    for k in ("POLAR_LAPTOP_GRACE", "POLAR_TASK_MAX", "POLAR_TRIAGE_TIMEOUT"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def sh(monkeypatch):
    fake = Sh()
    monkeypatch.setattr(tasks, "default_sh", fake)  # the CLI makes its own Tasks
    return fake


@pytest.fixture
def tk(bot, sh):
    return Tasks(db.connect(), bot, OWNER, sh=sh, sleep=lambda s: None)


N = iter(range(10 ** 6))


def new(tk, text="Revisa el PR de tarifas", where=None):
    return tk.create_task("D1", "", "web:%d" % next(N), text, where)


def lead(tk, text="Revisa las tarifas", where=None):
    return tk.create_leader_task("Tarifas", text, LEAD, LEAD + " task-lead", where)


def at(tk, tid):
    t = tk.get(tid)
    return t["where_hint"], t["place_by"]


def age(tk, tid, seconds):
    tk.conn.execute("UPDATE tasks SET placed_at=? WHERE id=?", (ago(seconds), tid))


def fill_server(tk, n=8):
    for i in range(n):
        tk._insert("task", "running", "t", "t", "", "", "leader:full%d" % i)


def busy(sh):
    sh.live = ["task-%d" % i for i in range(4)]  # POLAR_TASK_MAX


def queue(tk, tid):
    return next(q for q in tk.queue_list() if q["id"] == tid)


def test_a_long_text_without_spaces_is_read_fast():
    for unit in ("a", "a/", "~/", "/release-desk", "[Tarjeta_de_Polar_", "[Tarjeta de Polar ", "tarjeta de ", "en agent-bus "):
        text = (unit * 50000)[:50000]
        start = time.perf_counter()
        assert place.level(text) in ("", "prefers")
        assert time.perf_counter() - start < 0.5, unit


# -- the words that keep a task on the server ----------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "corre el paso con prod-op", "Usa PROD-OP.", "arregla ~/polar", "mira ~/polar/polar/db.py",
    "cambia /Users/ana/polar", "publica $HOME/polar", "en `/home/ana/polar`, el botón", "anota en ~/release-desk/x.md",
    "¿el release desk tiene algo atorado?", "revisa el release desk", "restart the release desk",
    "Polar no abre: corre prod-op"])
def test_text_that_ties(text):
    assert place.level(text) == "tied"


@pytest.mark.parametrize("text", [
    "quita el botón de arriba en mando", "En Mando quiero marcar texto", "Polar tarda en abrir",
    "por qué en polar / mando salen 3 avisos", "Mando no abre en el teléfono", "Sobre la tarjeta «Polar lento»: arréglalo",
    "agent-bus: una entrega se repite"])
def test_text_that_prefers_the_server(text):
    assert place.level(text) == "prefers"


@pytest.mark.parametrize("text", [
    "", "te mando el archivo", "mando", "ya se mando el correo", "Mando el archivo mañana", "da un repaso general",
    "corre supabase start", "prod-ops", "non-prod-op", "~/polar-wt/x", "~/release-desks", "abre el navegador en mi laptop",
    "el servidor de producción", "lee con `~/polar/bin/polar thread C1 1.2`", "https://github.com/x/polar",
    "Contesta a Ana y pon la respuesta en Polar con `polar ask reply`", "manda una tarjeta de decisión en Polar",
    "Send ONE Polar decision card", "Ana lo pidió en Mando ayer: «más chico»", "Pedido de Ana desde Mando: un deck",
    "Arregla el logo [Tarjeta de Polar abc123 (report) sin sesión. Nadie lo recibió.]",
    "mira quién lo tiene (agent-bus owners)", "~/.local/bin/agent-bus deliver x",
    "lo promueve el release desk", "queued for the release desk"])
def test_text_for_any_machine(text):
    assert place.level(text) == ""


def test_the_owner_words_and_the_server_name(monkeypatch):
    assert place.level("lee secrets-vault") == "" and place.level("arregla el arnés") == ""
    monkeypatch.setenv("POLAR_PLACE_TIED", "secrets-vault|deploy-tool")
    monkeypatch.setenv("POLAR_PLACE_PREFERS", "arn[eé]s")
    monkeypatch.setenv("POLAR_SERVER_NAME", "home-box")
    assert place.level("lee secrets-vault") == "tied" and place.level("arregla el arnés") == "prefers"
    assert place.level("reinicia el home box") == "prefers" and place.level("home-boxes") == ""
    monkeypatch.setenv("POLAR_PLACE_TIED", "(")  # broken: ignored, never an error
    assert place.level("lee secrets-vault") == ""


@pytest.mark.parametrize("value", ["server", "laptop"])
def test_a_set_default_machine_skips_the_look_and_may_still_move(tk, sh, monkeypatch, value):
    monkeypatch.setattr(tasks, "SET_WHERE", value)
    a = new(tk)
    t = tk.get(a)
    assert (at(tk, a), t["auto_placed"], sh.asked) == ((value, "default"), 0, [])
    assert not tk.fixed(t)


def test_a_preference_goes_to_the_server_and_may_overflow(tk, sh):
    a = new(tk, "Polar tarda en abrir")
    t = tk.get(a)
    assert (at(tk, a), t["place_why"], t["auto_placed"]) == (("server", "auto"), tasks.HERE_BETTER, 1) and not sh.asked
    busy(sh)
    tk.launch_queued()
    assert queue(tk, a)["overflow"] and tk.claim(a, "laptop", "1", LAP) and tk.get(a)["place_by"] == "overflow"


def test_a_preference_of_the_leader_takes_the_laptop_before_a_refusal(tk, sh):
    assert at(tk, lead(tk, "Polar tarda en abrir")) == ("server", "auto")
    fill_server(tk)
    assert at(tk, lead(tk, "Polar tarda en abrir")) == ("laptop", "auto")
    sh.room = closed()
    with pytest.raises(ValueError, match="el servidor: 9 de 8"):
        lead(tk, "Polar tarda en abrir")


# -- the look at the laptop ----------------------------------------------------------------------------------
def test_room_and_no_place_goes_to_the_laptop(tk, sh):
    t = tk.get(new(tk))
    assert (t["where_hint"], t["place_by"], t["place_why"], t["auto_placed"]) == ("laptop", "auto", "Laptop libre", 1)
    assert sh.asked == [([BUS, "laptop-room", "--json"], 3)]


def test_no_room_says_why(tk, sh):
    sh.room = closed()
    t = tk.get(new(tk))
    assert (t["where_hint"], t["place_by"], t["place_why"], t["auto_placed"]) == (
        "server", "auto", "En el servidor: laptop cerrada", 1)


@pytest.mark.parametrize("answer", [
    (1, room()[1]), (None, ""), (0, ""), (0, "no es json"), (0, "[]"), (0, "null"), (0, '{"available": "yes"}'),
    (0, '{"available": true}'), (0, '{"available": true, "room": {"polar_tasks": null, "polar_limit": 8}}'),
    (0, '{"available": false, "why": 7}'), OSError("no such file"), TimeoutError()])
def test_a_broken_answer_is_no_room(tk, sh, answer):
    sh.room = answer
    t = tk.get(new(tk))
    assert (t["where_hint"], t["place_by"]) == ("server", "auto") and t["place_why"].startswith("En el servidor: ")


def test_a_missing_command_is_no_room(tmp_path):
    assert not place.read_room(tasks.default_sh, str(tmp_path / "none"))["ok"]


def test_a_named_machine_stays_and_the_laptop_is_not_asked(tk, sh):
    a, b = new(tk, where="server"), new(tk, where="laptop")
    assert (at(tk, a), at(tk, b)) == (("server", "given"), ("laptop", "given"))
    assert not sh.asked and not queue(tk, a)["auto_placed"] and not queue(tk, b)["auto_placed"]


def test_a_tied_task_does_not_ask_the_laptop(tk, sh):
    t = tk.get(new(tk, "corre prod-op"))
    assert (t["where_hint"], t["place_by"], t["place_why"]) == ("server", "tied", "Necesita el servidor")
    assert not sh.asked


def test_the_context_of_the_web_app_does_not_tie(tk):
    tid = tk.create_task("D1", "", "web:x", "Revisa el PR", context="pantalla: prod-op")
    assert at(tk, tid) == ("laptop", "auto")


# -- each way in ---------------------------------------------------------------------------------------------
def test_triage_chooses_when_the_task_enters_the_queue(tk, sh, monkeypatch):
    monkeypatch.setenv("POLAR_TRIAGE", "1")
    a, b, c, d = new(tk), new(tk), new(tk), new(tk, where="laptop")
    assert not sh.asked and tk.get(a)["place_by"] is None
    assert tk.triage_set(a, None) and at(tk, a) == ("laptop", "auto")
    assert tk.triage_set(b, None, where="server") and at(tk, b) == ("server", "given")
    assert tk.triage_set(c, "s1", "tab 1", "high") and tk.get(c)["place_by"] is None
    tk.process_triage()
    assert tk.route_failed(c)
    tk.process_triage()
    assert tk.get(c)["status"] == "queued" and at(tk, c) == ("laptop", "auto")
    assert tk.triage_set(d, None) and at(tk, d) == ("laptop", "given")  # named when it was created


def test_a_place_given_with_a_match_stays_for_the_new_session(tk, monkeypatch):
    monkeypatch.setenv("POLAR_TRIAGE", "1")
    a = new(tk)
    tk.triage_set(a, "s1", "tab 1", "medium", where="server")
    tk.process_triage()
    assert tk.route_new(a) and at(tk, a) == ("server", "given")


def test_triage_with_no_answer(tk, monkeypatch):
    monkeypatch.setenv("POLAR_TRIAGE", "1")
    a = new(tk)
    monkeypatch.setenv("POLAR_TRIAGE_TIMEOUT", "0")
    tk.expire_triage()
    assert tk.get(a)["status"] == "queued" and at(tk, a) == ("laptop", "auto")


def test_a_tick_looks_at_the_laptop_once(tk, sh, monkeypatch):
    monkeypatch.setenv("POLAR_TRIAGE", "1")
    ids = [new(tk) for _ in range(5)]
    monkeypatch.setenv("POLAR_TRIAGE_TIMEOUT", "0")
    sh.room = 1, ""  # a bus that hangs
    tk.tick()
    assert len(sh.asked) == 1 and {at(tk, i) for i in ids} == {("server", "auto")}
    monkeypatch.setenv("POLAR_TRIAGE", "0")
    sh.room = room()
    assert at(tk, new(tk)) == ("laptop", "auto") and len(sh.asked) == 2  # the next one looks again


def test_a_task_that_moved_during_the_look_is_left_alone(tk, sh, monkeypatch):
    monkeypatch.setenv("POLAR_TRIAGE", "1")
    a = new(tk)
    stale = tk.get(a)
    tk.conn.execute("UPDATE tasks SET status='running' WHERE id=?", (a,))
    assert not tk._queue(stale) and tk.get(a)["status"] == "running"


def test_agent_card(tk, tmp_path, capsys):
    brief = tmp_path / "b.txt"
    brief.write_text("Haz X")
    assert cli.main(["ask", "agent", "--title", "Haz X", "--context", "Nadie lo tiene", "--brief-file", str(brief)]) == 0
    req = db.get(tk.conn, json.loads(capsys.readouterr().out)["id"])
    assert req["agent_where"] == "auto"  # still the mark of an agent card
    a = tk.create_agent_task("D1", "1.1", "Haz X", req["agent_where"])
    b = tk.create_agent_task("D1", "1.2", "Haz X", "server")
    assert (at(tk, a), at(tk, b)) == (("laptop", "auto"), ("server", "given"))


def test_plan_item_without_a_place():
    plan = {"groups": [{"key": "now", "items": [{"i": 0, "title": "t"}]}]}
    assert validate_plan(plan, 1)["groups"][0]["items"][0]["where"] is None


# -- many tasks in the same minute ---------------------------------------------------------------------------
def test_a_burst_fills_only_the_free_places(tk, sh):
    sh.room = room(6, 8)
    got = [at(tk, new(tk)) for _ in range(5)]
    assert got == [("laptop", "auto")] * 2 + [("server", "auto")] * 3
    assert tk.rows("task")[-1]["place_why"] == tasks.LAPTOP_FULL


def test_a_claim_after_the_measure_still_counts(tk, sh):
    sh.room = room(7, 8, at=ago(30))
    a = new(tk)
    assert tk.claim(a, "laptop", "1", LAP)
    assert at(tk, new(tk)) == ("server", "auto")
    sh.room = room(7, 8, at=ago(-5))  # a new measure already has it
    assert at(tk, new(tk)) == ("laptop", "auto")


def test_explicit_laptop_tasks_and_handoffs_pass_the_room_rules(tk, sh):
    sh.room = closed()
    a = new(tk, where="laptop")
    b = tk.create_handoff("h", "abre la página", LEAD + " task-lead")
    assert at(tk, a) == ("laptop", "given") and at(tk, b) == ("laptop-only", "given")
    assert not queue(tk, b)["auto_placed"] and not sh.asked


# -- what may move to the laptop -----------------------------------------------------------------------------
@pytest.mark.parametrize("text,where,moves", [
    ("corre prod-op", None, False), ("algo", "server", False), ("algo", None, True)])
def test_overflow_in_the_queue_and_in_the_claim(tk, sh, text, where, moves):
    sh.room = closed()
    busy(sh)
    a = new(tk, text, where)
    tk.launch_queued()
    q = queue(tk, a)
    assert q["overflow"] is moves and tk.claim(a, "laptop", "1", LAP) is moves
    t = tk.get(a)
    if moves:
        assert (t["place_by"], t["place_why"], t["auto_placed"]) == ("overflow", "En la laptop: el servidor lleno", 1)
    else:
        assert t["status"] == "queued" and t["session_id"] is None


def test_an_old_row_overflows_as_before(tk, sh):
    busy(sh)
    a = tk._insert("task", "queued", "t", "t", "D1", "", "old:1", where_hint="server")
    tk.launch_queued()
    assert queue(tk, a)["overflow"] and tk.claim(a, "laptop", "1", LAP)


# -- the grace -----------------------------------------------------------------------------------------------
def test_auto_grace_is_60_seconds_from_the_choice(tk):
    a = new(tk)
    age(tk, a, 50)
    tk.launch_queued()
    assert tk.get(a)["status"] == "queued"
    age(tk, a, 61)
    tk.update(a, status_text="x")  # a later update does not start the grace again
    tk.launch_queued()
    t = tk.get(a)
    assert (t["status"], t["host"], t["place_by"], t["auto_placed"]) == ("running", "server", "grace", 1)
    assert t["place_why"] == "En el servidor: la laptop no la tomó"


def test_explicit_laptop_keeps_its_grace(tk):
    a = new(tk, where="laptop")
    age(tk, a, 61)
    tk.launch_queued()
    assert tk.get(a)["status"] == "queued"
    age(tk, a, 121)
    tk.launch_queued()
    assert tk.get(a)["status"] == "running" and tk.get(a)["place_by"] == "grace"


@pytest.mark.parametrize("slots", ["free", "full"])
def test_laptop_closes_after_the_choice(tk, sh, slots):
    a = new(tk)
    age(tk, a, 61)
    if slots == "full":
        busy(sh)
    tk.launch_queued()
    if slots == "free":
        assert tk.get(a)["status"] == "running"
        return
    q = queue(tk, a)
    assert (q["where_hint"], q["overflow"], q["place_why"]) == ("laptop", True, tasks.BOTH_FULL)
    sh.live = []  # a slot opens
    tk.launch_queued()
    assert tk.get(a)["status"] == "running" and tk.get(a)["place_by"] == "grace"


def test_the_laptop_may_still_take_it_when_both_were_full(tk, sh):
    a = new(tk)
    age(tk, a, 61)
    busy(sh)
    tk.launch_queued()
    assert tk.claim(a, "laptop", "1", LAP)
    assert (tk.get(a)["place_by"], tk.get(a)["place_why"]) == ("auto", "Laptop libre")


# -- the leader: its limit on each machine -------------------------------------------------------------------
@pytest.mark.parametrize("lap,srv_full,text,want", [
    ("open", False, "x", "laptop"), ("open", True, "x", "laptop"), ("closed", False, "x", "server"),
    ("closed", True, "x", None), ("leader_full", False, "x", "server"), ("leader_full", True, "x", None),
    ("no_places", False, "x", "server"), ("no_places", True, "x", None),
    ("open", False, "corre prod-op", "server"), ("open", True, "corre prod-op", None)])
def test_leader_combinations(tk, sh, lap, srv_full, text, want):
    if lap == "closed":
        sh.room = closed()
    if lap == "no_places":
        sh.room = room(8, 8)
    if lap == "leader_full":
        for i in range(8):
            tk._insert("task", "running", "t", "t", "", "", "leader:lap%d" % i, host="laptop", started_at=ago(900))
    if srv_full:
        fill_server(tk)
    before = len(tk.rows("task"))
    if want is None:
        with pytest.raises(ValueError, match="el servidor: 8 de 8"):
            lead(tk, text)
        assert len(tk.rows("task")) == before and not tk.conn._conn.in_transaction
    else:
        assert at(tk, lead(tk, text))[0] == want


def test_leader_row_for_a_laptop_that_closed_with_the_server_at_8(tk, sh):
    a = lead(tk)
    fill_server(tk)
    age(tk, a, 61)
    tk.launch_queued()
    q = queue(tk, a)
    assert tk.get(a)["status"] == "queued" and q["overflow"] and q["place_why"] == tasks.BOTH_FULL
    tk.conn.execute("UPDATE tasks SET status='done' WHERE msg_ts='leader:full0'")
    tk.launch_queued()  # at once: 7 of 8
    assert tk.get(a)["status"] == "running" and tk.get(a)["host"] == "server"


def test_leader_row_the_laptop_can_claim_while_the_server_is_at_8(tk):
    a = lead(tk)
    fill_server(tk)
    age(tk, a, 61)
    tk.launch_queued()
    assert tk.claim(a, "laptop", "1", LAP)


def test_a_result_of_this_minute_frees_the_server_before_a_refusal(tk, sh, monkeypatch):
    sh.room = room(8, 8)  # the laptop answers yes, but it has no place left
    fill_server(tk)

    def results(force=False):
        tk.conn.execute("UPDATE tasks SET delivered_at=? WHERE msg_ts='leader:full0'", (ago(0),))

    monkeypatch.setattr(tk, "leader_results", results)
    assert at(tk, lead(tk)) == ("server", "auto")


def test_the_first_line_of_a_leader_task_does_not_tie_it(tk):
    a = lead(tk)
    assert "abierta por el líder" in tk.get(a)["text"] and at(tk, a) == ("laptop", "auto")


def test_task_open_prints_the_place(tk, sh, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("POLAR_SESSION_ID", LEAD)
    monkeypatch.setattr(cli, "_process_session_id", lambda: "")
    f = tmp_path / "t.md"
    f.write_text("Revisa")
    out = []
    for extra in ([], ["--where", "server"]):
        assert cli.main(["task-open", "--title", "T", "--text-file", str(f), *extra]) == 0
        out.append(json.loads(capsys.readouterr().out))
    assert [(o["where"], o["status"], o["place_by"], o["place_why"]) for o in out] == [
        ("laptop", "queued", "auto", "Laptop libre"), ("server", "queued", "given", "Pedida para el servidor")]


# -- unclaim -------------------------------------------------------------------------------------------------
def test_unclaim_gives_the_task_to_the_server(tk, sh):
    a = new(tk)
    tk.claim(a, "laptop", "3", LAP, "pane-1")
    tk.notify_claims()
    assert tk.unclaim(a, LAP, "Claude no abrió")
    t = tk.get(a)
    assert [t[k] for k in ("session_id", "requester", "laptop_tab", "started_at", "notified", "queue_notified")] == [
        None, None, None, None, 0, 0]
    assert (t["status"], t["host"], t["where_hint"], t["place_by"], t["place_why"], t["auto_placed"]) == (
        "queued", "server", "server", "grace", "En el servidor: Claude no abrió", 1)
    assert queue(tk, a)["auto_placed"] and not queue(tk, a)["overflow"]
    tk.launch_queued()  # no new grace
    assert tk.get(a)["status"] == "running" and tk.get(a)["host"] == "server"


def test_unclaim_changes_nothing_when_it_is_late_or_not_yours(tk, sh):
    a = new(tk)
    assert not tk.unclaim(a, LAP) and not tk.unclaim(a, "")  # still queued
    tk.claim(a, "laptop", "3", LAP)
    before = tk.get(a)
    assert not tk.unclaim(a, LEAD) and not tk.unclaim(a, "") and not tk.unclaim("nope", LAP) and tk.get(a) == before
    assert tk.unclaim(a, LAP)
    before = tk.get(a)
    assert not tk.unclaim(a, LAP) and tk.get(a) == before  # repeated
    tk.launch_queued()
    before = tk.get(a)
    assert not tk.unclaim(a, before["session_id"]) and tk.get(a) == before  # it runs on the server
    b = new(tk)
    tk.claim(b, "laptop", "4", LAP)
    tk.task_done(b)
    before = tk.get(b)
    assert not tk.unclaim(b, LAP) and tk.get(b) == before  # finished


def test_unclaim_keeps_a_handoff_for_the_laptop_and_its_requester(tk, sh):
    a = tk.create_handoff("h", "abre la página", LEAD + " task-lead")
    assert queue(tk, a)["requester"] == LEAD + " task-lead"  # who hears that the laptop could not start the step
    tk.claim(a, "laptop", "3", LAP, "pane-1")
    assert tk.get(a)["requester"] == LAP + " pane-1"
    assert tk.unclaim(a, LAP, "sin pestaña")
    t = tk.get(a)
    assert (t["where_hint"], t["requester"], t["place_by"], t["place_why"]) == (
        "laptop-only", LEAD + " task-lead", "given", "Espera a la laptop: sin pestaña")
    assert queue(tk, a)["requester"] == LEAD + " task-lead"
    tk.launch_queued()
    assert tk.get(a)["status"] == "queued"
    assert tk.claim(a, "laptop", "4", LAP) and tk.unclaim(a, LAP) and tk.get(a)["requester"] == LEAD + " task-lead"


def test_unclaim_of_a_leader_task_keeps_the_leader_and_the_limit(tk, sh):
    a = lead(tk)
    tk.claim(a, "laptop", "3", LAP)
    fill_server(tk)
    assert tk.unclaim(a, LAP) and tk.get(a)["requester"] == LEAD + " task-lead"
    tk.launch_queued()
    assert tk.get(a)["status"] == "queued" and queue(tk, a)["overflow"]  # 8 run there: the laptop may try again
    tk.conn.execute("UPDATE tasks SET status='done' WHERE msg_ts='leader:full0'")
    tk.launch_queued()
    assert tk.get(a)["status"] == "running"


def test_nine_waiting_leader_tasks_do_not_block_each_other(tk, sh):
    a = lead(tk)
    tk.claim(a, "laptop", "3", LAP)
    for _ in range(8):
        lead(tk, where="server")
    tk.unclaim(a, LAP)
    tk.launch_queued()
    assert len(tk.rows("task", "running")) == 1


def test_cli_unclaim_and_the_keys_the_laptop_reads(tk, sh, capsys):
    a = new(tk)

    def run(*argv):
        rc = cli.main(list(argv))
        return rc, json.loads(capsys.readouterr().out)

    assert run("claim", a, "--host", "laptop", "--tab", "3", "--session", LAP, "--pane", "p1")[0] == 0
    row = next(r for r in run("tasks", "--json")[1] if r["id"] == a)
    assert (row["status"], row["host"], row["session_id"]) == ("running", "laptop", LAP)
    assert run("unclaim", a, "--session", LEAD, "--why", "x") == (1, {"id": a, "unclaimed": False})
    assert run("unclaim", a, "--session", LAP, "--why", "x") == (0, {"id": a, "unclaimed": True})
    assert run("unclaim", a, "--session", LAP, "--why", "x") == (1, {"id": a, "unclaimed": False})
    row = next(r for r in run("tasks", "--json")[1] if r["id"] == a)
    assert (row["status"], row["host"], row["session_id"]) == ("queued", "server", None)
    assert next(r for r in run("queue", "--json")[1] if r["id"] == a)["auto_placed"] is True


# -- an old database -----------------------------------------------------------------------------------------
def test_migration(tmp_path):
    path = tmp_path / "old.db"
    db.connect(path)
    raw = sqlite3.connect(path)
    for col in ("place_by", "place_why", "placed_at", "auto_placed", "asked_by"):
        raw.execute("ALTER TABLE tasks DROP COLUMN " + col)
    raw.execute("INSERT INTO tasks (id,kind,status,title,text,channel,created_at,updated_at,where_hint)"
                " VALUES ('old1','task','queued','t','t','D1','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z','laptop')")
    raw.commit()
    raw.close()
    [q] = Tasks(db.connect(path), None, "").queue_list()
    assert (q["where_hint"], q["auto_placed"], q["place_by"]) == ("laptop", False, None)


# -- a claim that the laptop closed on ------------------------------------------------------------------------
def gone(seconds=700, code="away"):
    return 0, json.dumps({"available": False, "code": code, "why": "laptop sin conexión", "room": {},
                          "at": ago(seconds) if seconds else None})


@pytest.fixture
def clock(monkeypatch):
    """The monotonic clock of tasks.py. `clock[0] += n` moves it."""
    now = [10000.0]
    monkeypatch.setattr(tasks.time, "monotonic", lambda: now[0])
    return now


def lost(tk, sh, started=700, tid=None, sid=LAP):
    """A task that the laptop claimed `started` seconds ago; the bus never saw its session and the laptop is away."""
    a = tid or new(tk)
    assert tk.claim(a, "laptop", "3", sid, "pane-1")
    tk.conn.execute("UPDATE tasks SET started_at=? WHERE id=?", (ago(started), a))
    sh.room = gone()
    return a


def look(tk, clock, after=0):
    clock[0] += after
    return tk.take_back()


@pytest.mark.parametrize("answer", [gone(), gone(None, "no_beat")])
def test_a_lost_claim_goes_to_the_server_at_the_second_look(tk, sh, clock, answer):
    a = lost(tk, sh)
    sh.room = answer
    assert [look(tk, clock, s) for s in (0, 60, 60, 60, 60, 59)] == [0] * 6  # 299 s after the first look
    assert tk.get(a)["status"] == "running"
    assert look(tk, clock, 60) == 1
    t = tk.get(a)
    assert (t["status"], t["where_hint"], t["host"], t["session_id"], t["place_by"], t["place_why"]) == (
        "queued", "server", "server", None, "grace", "En el servidor: la laptop se cerró al abrirla")
    assert not tk.unclaim(a, LAP)  # the laptop comes back late
    tk.launch_queued()
    assert tk.get(a)["status"] == "running" and tk.get(a)["host"] == "server"


def test_a_lost_handoff_waits_for_the_laptop(tk, sh, clock):
    a = lost(tk, sh, tid=tk.create_handoff("h", "abre la página", LEAD + " task-lead"))
    assert (look(tk, clock), look(tk, clock, 300)) == (0, 1)
    tk.launch_queued()
    t = tk.get(a)
    assert (t["status"], t["where_hint"], t["requester"]) == ("queued", "laptop-only", LEAD + " task-lead")


OTHERWISE = ["session_appears", "session_error", "session_odd", "laptop_open", "laptop_closed_now", "away_short", "room_error",
             "room_missing_time"]


def otherwise(sh, case):
    if case == "session_appears":
        sh.session = 0, json.dumps({"session_id": LAP, "state": "live"})
    if case in ("session_error", "session_odd"):
        sh.session = (None, "") if case == "session_error" else (0, "usage")
    sh.room = {"laptop_open": room(), "laptop_closed_now": closed(), "away_short": gone(500), "room_error": (1, "usage"),
               "room_missing_time": gone(None)}.get(case, sh.room)


@pytest.mark.parametrize("case", OTHERWISE)
def test_a_claim_that_stays_with_the_laptop(tk, sh, clock, case):
    a = lost(tk, sh)
    before = tk.get(a)
    assert look(tk, clock) == 0
    otherwise(sh, case)  # from the second look on
    assert (look(tk, clock, 300), look(tk, clock, 300)) == (0, 0) and tk.get(a) == before


@pytest.mark.parametrize("case", OTHERWISE)
def test_one_look_that_says_otherwise_starts_the_count_again(tk, sh, clock, case):
    lost(tk, sh)
    assert look(tk, clock) == 0
    otherwise(sh, case)
    assert look(tk, clock, 100) == 0
    sh.session, sh.room = (0, "{}"), gone()
    assert look(tk, clock, 200) == 0  # 300 s after the first look, but it no longer counts
    assert look(tk, clock, 299) == 0
    assert look(tk, clock, 60) == 1


def test_a_restart_starts_the_count_again(tk, bot, sh, clock):
    lost(tk, sh)
    assert look(tk, clock) == 0
    fresh = Tasks(tk.conn, bot, OWNER, sh=sh, sleep=lambda s: None)
    assert look(fresh, clock, 300) == 0  # the first look of the new daemon
    assert look(fresh, clock, 300) == 1


def test_another_session_on_the_same_task_has_its_own_count(tk, sh, clock):
    a = lost(tk, sh)
    assert look(tk, clock) == 0
    assert tk.unclaim(a, LAP)
    tk.conn.execute("UPDATE tasks SET where_hint='laptop' WHERE id=?", (a,))
    lost(tk, sh, tid=a, sid="2c2c2c2c-1111-2222-3333-444455556666")
    assert look(tk, clock, 300) == 0
    assert look(tk, clock, 300) == 1


def test_a_young_claim_asks_nothing(tk, sh, clock):
    a = lost(tk, sh, started=300)
    sh.asked.clear()  # the choice of the machine asked too
    assert (look(tk, clock), look(tk, clock, 300)) == (0, 0)
    assert tk.get(a)["status"] == "running" and sh.asked == [] and sh.sids == []


def test_the_order_and_the_cost_of_a_look(tk, sh, clock):
    assert look(tk, clock) == 0 and sh.asked == []  # no such task: nothing is asked
    ids = ["%d1b1b1b1-1111-2222-3333-444455556666" % i for i in range(3)]
    rows = [lost(tk, sh, sid=s) for s in ids]
    sh.calls.clear()
    sh.asked.clear()
    sh.room = room()  # the laptop is there: the look ends here
    assert look(tk, clock, 60) == 0 and len(sh.asked) == 1 and sh.sids == []
    assert look(tk, clock, 59) == 0 and len(sh.asked) == 1  # at most once a minute
    sh.room = gone()
    assert look(tk, clock, 60) == 0 and sh.sids == ids
    sh.sids.clear()
    sh.sessions = {ids[1]: (None, "")}  # a timeout: the third session is not asked
    assert look(tk, clock, 300) == 1 and sh.sids == ids[:2]
    assert [tk.get(r)["status"] for r in rows] == ["queued", "running", "running"]
    sh.sessions = {}
    assert look(tk, clock, 60) == 0 and look(tk, clock, 300) == 2  # the two others count from here
    assert sh.of("sessions") == []


def test_a_waiting_note_does_not_touch_a_task_claimed_in_that_moment(tk, sh, monkeypatch):
    a = new(tk)
    age(tk, a, 61)
    busy(sh)
    real = tk.slots_used
    monkeypatch.setattr(tk, "slots_used", lambda live: tk.claim(a, "laptop", "1", LAP) and real(live))
    tk.launch_queued()
    t = tk.get(a)
    assert (t["status"], t["place_why"], t["queue_notified"]) == ("running", "Laptop libre", 0)
