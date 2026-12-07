from pathlib import Path

import pytest

from polar import db


def test_each_test_gets_a_temporary_data_dir():
    assert db.data_dir().resolve() != db.prod_data_dir().resolve()
    assert db.db_path().parent == db.data_dir()


def test_default_data_dir_fails_under_pytest(monkeypatch):
    monkeypatch.delenv("POLAR_DATA_DIR", raising=False)
    with pytest.raises(RuntimeError, match="production data directory"):
        db.data_dir()


def test_explicit_production_data_dir_fails_under_pytest(monkeypatch):
    monkeypatch.setenv("POLAR_DATA_DIR", str(Path.home() / "polar-slack" / "data"))
    with pytest.raises(RuntimeError, match="production data directory"):
        db.connect()
