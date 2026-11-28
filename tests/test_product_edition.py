"""Weekly product edition: next edition number, last edition and the week's corrections in one owner task."""
import json

import pytest

from polar import db, product_edition


@pytest.fixture(autouse=True)
def _data(monkeypatch, tmp_path):
    monkeypatch.setenv("POLAR_DATA_DIR", str(tmp_path / "data"))


def _correction(conn, title, text):
    rid = db.create_request(conn, "report", title, "", "s1", draft_text="x")
    conn.execute("UPDATE requests SET status='revise', result_json=?, "
                 "decided_at=strftime('%Y-%m-%dT%H:%M:%SZ','now','-1 days') WHERE id=?",
                 (json.dumps({"instructions": text}), rid))


def test_first_edition_when_folder_is_empty(conn, tmp_path):
    job = product_edition.build(conn, tmp_path, week="30-11")
    assert job["edition"] == 1
    assert "edición 1" in job["text"] and "primera" in job["text"]


def test_next_number_follows_the_highest_file(conn, tmp_path):
    for name in ("producto-edicion-1.md", "producto-edicion-10.md", "producto-edicion-2.md", "otra.md"):
        (tmp_path / name).write_text("x")
    job = product_edition.build(conn, tmp_path, week="07-12")
    assert job["edition"] == 11
    assert "producto-edicion-10.md" in job["context"]


def test_corrections_go_in_the_context(conn, tmp_path):
    _correction(conn, "A", "hazlo tú")
    _correction(conn, "B", "más corto")
    job = product_edition.build(conn, tmp_path)
    assert job["corrections"] == 2 and "hazlo tú" in job["context"]
    assert len(job["context"]) <= product_edition.MAX_CONTEXT


def test_run_sends_one_task(conn, tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(product_edition, "start", lambda job, **k: sent.append(job) or {"ok": True})
    out = product_edition.run(send=True, conn=conn, where=tmp_path)
    assert out["started"] is True and len(sent) == 1 and sent[0]["edition"] == 1
