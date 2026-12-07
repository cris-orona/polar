import json
import subprocess

import pytest

from polar import files
from polar.tasks import Tasks, parse_topics
from tests.conftest import OWNER
from tests.test_files import Fetch, env  # noqa: F401 (env is autouse there)
from tests.test_tasks import Sh, msg


def voice(fid="F0000009"):
    return {"id": fid, "name": "audio.m4a", "mimetype": "audio/mp4", "filetype": "m4a", "size": 5000,
            "mode": "hosted", "subtype": "slack_audio"}


class FakeRun:
    """A fake subprocess.run for ffmpeg and whisper-cli."""

    def __init__(self, text="hola esto es una nota", rc=0):
        self.calls, self.text, self.rc = [], text, rc

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        if "-of" in argv:
            open(argv[argv.index("-of") + 1] + ".txt", "w").write(self.text + "\n")
        return subprocess.CompletedProcess(argv, self.rc, b"", b"")


class AudioSh(Sh):
    def __init__(self, claude_out=None, claude_rc=0):
        super().__init__()
        self.claude_out, self.claude_rc = claude_out, claude_rc

    def __call__(self, argv, timeout=15):
        if argv[0] == "/x/claude" and "-p" in argv:
            self.calls.append(argv)
            return self.claude_rc, self.claude_out or ""
        return super().__call__(argv, timeout)


def topics_json(*pairs):
    inner = json.dumps({"topics": [{"title": t, "text": x} for t, x in pairs]})
    return json.dumps({"type": "result", "result": "```json\n" + inner + "\n```"})


@pytest.fixture
def model(tmp_path, monkeypatch):
    m = tmp_path / "model.bin"
    m.write_bytes(b"x")
    monkeypatch.setenv("POLAR_WHISPER_MODEL", str(m))
    monkeypatch.setattr(files.shutil, "which", lambda name, path=None: "/x/" + name)
    return m


def make(conn, bot, sh, run, monkeypatch):
    monkeypatch.setattr(files.subprocess, "run", run)
    monkeypatch.setattr(files.add_transcripts, "__defaults__", (None, run))
    tk = Tasks(conn, bot, OWNER, sh=sh, sleep=lambda s: None, fetch=Fetch())
    tk.spawn = lambda fn: fn()
    tk._caption = lambda f: None
    return tk


def send(tk, text=""):
    tk.on_message(msg(text, ts="40.1", subtype="file_share", files=[voice()]))


def test_transcribe_success(model, tmp_path):
    p = tmp_path / "a.m4a"
    p.write_bytes(b"a")
    run = FakeRun("  hola   mundo ")
    assert files.transcribe(str(p), run) == "hola mundo"
    assert run.calls[0][:3] == ["/x/ffmpeg", "-y", "-i"] and "16000" in run.calls[0]
    assert run.calls[1][0] == "/x/whisper-cli" and "-nt" in run.calls[1] and str(model) in run.calls[1]


def test_transcribe_missing_binary_falls_back(tmp_path, monkeypatch):
    monkeypatch.setattr(files.shutil, "which", lambda name, path=None: None)
    assert files.transcribe(str(tmp_path / "a.m4a"), FakeRun()) is None


def test_transcribe_failure_returns_none(model, tmp_path):
    assert files.transcribe(str(tmp_path / "a.m4a"), FakeRun(rc=1)) is None


def test_missing_whisper_still_makes_the_file_task(conn, bot, monkeypatch):
    monkeypatch.setattr(files.shutil, "which", lambda name, path=None: None)
    tk = Tasks(conn, bot, OWNER, sh=AudioSh(), sleep=lambda s: None, fetch=Fetch())
    tk.spawn = lambda fn: fn()
    tk._caption = lambda f: None
    send(tk)
    t = tk.rows("task")[0]
    assert t["title"] == "Revisa los archivos adjuntos." and "audio.m4a" in t["text"]
    assert "Transcripción" not in t["text"]


def test_one_topic_is_one_task(conn, bot, model, monkeypatch):
    sh = AudioSh(topics_json(("Revisar el pago del cliente", "revisa el pago")))
    tk = make(conn, bot, sh, FakeRun("revisa el pago del cliente"), monkeypatch)
    send(tk)
    rows = tk.rows("task")
    assert len(rows) == 1 and rows[0]["title"] == "Revisar el pago del cliente"
    assert "Transcripción de audio.m4a: revisa el pago del cliente" in rows[0]["text"]
    assert conn.execute("SELECT count(*) FROM picks").fetchone()[0] == 0


def test_three_topics_make_a_pick_list(conn, bot, model, monkeypatch):
    sh = AudioSh(topics_json(("Uno", "texto uno"), ("Dos", "texto dos"), ("Tres", "texto tres")))
    tk = make(conn, bot, sh, FakeRun(), monkeypatch)
    send(tk)
    pick = conn.execute("SELECT items_json FROM picks").fetchone()
    items = json.loads(pick["items_json"])
    assert len(items) == 3 and items[0].startswith("Uno\ntexto uno") and "`polar files 40.1`" in items[0]
    assert tk.rows("task") == []


def test_two_topics_make_a_pick_list(conn, bot, model, monkeypatch):
    tk = make(conn, bot, AudioSh(topics_json(("A", "a"), ("B", "b"))), FakeRun(), monkeypatch)
    send(tk)
    assert len(json.loads(conn.execute("SELECT items_json FROM picks").fetchone()["items_json"])) == 2


def test_bad_json_falls_back_to_one_task(conn, bot, model, monkeypatch):
    tk = make(conn, bot, AudioSh("not json at all"), FakeRun("texto"), monkeypatch)
    send(tk)
    rows = tk.rows("task")
    assert len(rows) == 1 and "Transcripción de audio.m4a: texto" in rows[0]["text"]


def test_duplicate_event_while_busy_is_ignored(conn, bot, model, monkeypatch):
    tk = make(conn, bot, AudioSh("x"), FakeRun(), monkeypatch)
    tk.spawn = lambda fn: None
    send(tk)
    send(tk)
    assert tk._audio_busy == {"40.1"}


def test_parse_topics():
    assert parse_topics("") == [] and parse_topics("{}") == []
    assert parse_topics(topics_json(("T" * 100, "x")))[0]["title"] == "T" * 70
    assert parse_topics(json.dumps({"topics": [{"title": "a", "text": "b"}]})) == [{"title": "a", "text": "b"}]


def test_transcribe_with_afconvert_and_pywhispercpp(tmp_path, monkeypatch):
    m = tmp_path / "model.bin"
    m.write_bytes(b"x")
    py = tmp_path / "python"
    py.write_bytes(b"")
    monkeypatch.setenv("POLAR_WHISPER_MODEL", str(m))
    monkeypatch.setenv("POLAR_WHISPER_PY", str(py))
    monkeypatch.setattr(files.shutil, "which", lambda name, path=None: "/usr/bin/afconvert" if name == "afconvert" else None)
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, " hola  desde  python \n" if argv[0] == str(py) else b"", "")

    assert files.transcribe(str(tmp_path / "a.m4a"), run) == "hola desde python"
    assert calls[0][0] == "/usr/bin/afconvert" and "LEI16@16000" in calls[0]
    assert calls[1][:2] == [str(py), "-c"] and str(m) in calls[1]
