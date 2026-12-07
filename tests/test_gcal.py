"""The web page polls the calendar. One Google failure must cost one call, one log line and a clear hint, not hundreds."""
import json
import logging

import pytest

from polar import gcal, webapi


class HttpError(Exception):
    """Looks like googleapiclient.errors.HttpError: .resp.status and the JSON .content."""

    def __init__(self, status, reason):
        self.resp = type("R", (), {"status": status})()
        self.content = json.dumps({"error": {"code": status, "errors": [{"reason": reason}]}}).encode()
        super().__init__("secret-looking text ya29.TOKEN")


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    monkeypatch.setenv("POLAR_DATA_DIR", str(tmp_path))
    for d in (gcal._cache, gcal._failed, gcal._logged):
        d.clear()
    yield
    for d in (gcal._cache, gcal._failed, gcal._logged):
        d.clear()


def clock(monkeypatch, t):
    monkeypatch.setattr(gcal.time, "time", lambda: t[0])


def test_not_connected_without_token_needs_no_network():
    assert gcal.today() == {"connected": False, "events": []}  # fresh empty data dir: no token


def test_failed_read_is_not_repeated_during_backoff(monkeypatch):
    t = [1000.0]
    clock(monkeypatch, t)
    calls = []

    def boom():
        calls.append(1)
        raise HttpError(403, "accessNotConfigured")

    with pytest.raises(HttpError):
        gcal.today(fetch=boom)
    t[0] += 60
    with pytest.raises(HttpError):
        gcal.today(fetch=boom)
    assert len(calls) == 1  # the second poll did not reach Google
    t[0] += gcal.BACKOFF_S
    with pytest.raises(HttpError):
        gcal.today(fetch=boom)
    assert len(calls) == 2  # after the back-off it asks again


def test_success_clears_backoff_and_new_sign_in_clears_it(monkeypatch):
    t = [1000.0]
    clock(monkeypatch, t)
    with pytest.raises(HttpError):
        gcal.today(fetch=lambda: (_ for _ in ()).throw(HttpError(500, "backendError")))
    gcal._failed.clear()  # what finish() does after a new sign-in
    assert gcal.today(fetch=lambda: {"items": []})["connected"] is True
    assert not gcal._failed


def test_not_connected_does_not_start_backoff(monkeypatch):
    def nc():
        raise gcal.NotConnected()

    with pytest.raises(gcal.NotConnected):
        gcal.today(fetch=nc)
    assert not gcal._failed


def test_log_once_per_cause_with_hint_and_no_secret(monkeypatch, caplog):
    t = [1000.0]
    clock(monkeypatch, t)
    log = logging.getLogger("polar")
    with caplog.at_level(logging.ERROR, logger="polar"):
        for _ in range(50):
            gcal.log_failure(log, HttpError(403, "accessNotConfigured"))
        gcal.log_failure(log, HttpError(401, "authError"))  # another cause: its own line
        t[0] += gcal.LOG_EVERY_S + 1
        gcal.log_failure(log, HttpError(403, "accessNotConfigured"))  # an hour later: again
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 3
    assert "accessNotConfigured" in lines[0] and "Google Calendar API" in lines[0]
    assert "Conectar calendario" in lines[1]
    assert all("ya29" not in x and "secret" not in x for x in lines)


def test_poll_storm_costs_one_google_call_and_one_log_line(polar, monkeypatch, caplog):
    """The 2026-11-23 failure: Google answered 403 accessNotConfigured to every poll (238 log lines in 12 hours)."""
    (gcal.token_path()).write_text("{}")  # a token file exists, so the feature counts as connected
    calls = []

    def live(*a, **k):
        calls.append(1)
        raise HttpError(403, "accessNotConfigured")

    monkeypatch.setattr(gcal, "_creds", live)
    monkeypatch.setattr("googleapiclient.discovery.build", live)
    with caplog.at_level(logging.ERROR, logger="polar"):
        outs = [webapi.calendar_action({"action": "cal_today"}) for _ in range(40)]
    assert all(st == 502 and "API de Calendar" in o["error"] for st, o in outs)  # what the page shows is unchanged
    assert len(calls) == 1
    assert len([r for r in caplog.records if "calendar read failed" in r.getMessage()]) == 1


@pytest.mark.parametrize("state", [{"at": 1000.0}, {"exc": HttpError(500, "backendError")}])
def test_half_cleared_backoff_state_goes_on_to_google(monkeypatch, state):
    """Another thread clears _failed between two reads: no KeyError, the poll just asks Google."""
    clock(monkeypatch, [1001.0])
    gcal._failed.update(state)
    assert gcal.today(fetch=lambda: {"items": []})["connected"] is True


def test_stored_failure_keeps_no_traceback(monkeypatch):
    t = [1000.0]
    clock(monkeypatch, t)

    def boom():
        raise HttpError(500, "backendError")

    for _ in range(3):
        with pytest.raises(HttpError):
            gcal.today(fetch=boom)
    with pytest.raises(HttpError) as ei:
        gcal.today(fetch=boom)
    depth = 0
    tb = ei.value.__traceback__
    while tb:
        depth, tb = depth + 1, tb.tb_next
    assert depth <= 3  # test frame, today(): it does not grow with each poll
