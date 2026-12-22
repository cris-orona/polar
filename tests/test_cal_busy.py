from datetime import datetime
from zoneinfo import ZoneInfo

from polar import gcal

TZ = ZoneInfo("America/Mexico_City")


def at(h, m=0):
    return datetime(2026, 12, 21, h, m, tzinfo=TZ)


def test_free_slots_skips_busy_blocks():
    busy = {"a": [(at(10), at(12))], "b": [(at(11), at(15))]}
    got = gcal.free_slots(busy, at(0), at(23, 59), 30)
    assert got == [(at(9), at(10)), (at(15), at(19))]


def test_busy_reads_freebusy_and_flags_unshared():
    def q(body):
        assert [i["id"] for i in body["items"]] == ["primary", "x@y.com"]
        return {"calendars": {"primary": {"busy": [{"start": "2026-12-21T16:00:00Z", "end": "2026-12-21T17:00:00Z"}]},
                              "x@y.com": {"errors": [{"reason": "notFound"}]}}}
    out = gcal.busy(["x@y.com"], at(0), at(23), query=q)
    assert len(out["primary"]["busy"]) == 1 and out["primary"]["error"] is None
    assert out["x@y.com"]["error"] == "notFound"


def test_invite_builds_event_with_meet_and_attendees():
    seen = {}

    def ins(body):
        seen.update(body)
        return {"id": "e1", "htmlLink": "l", "hangoutLink": "m"}
    out = gcal.invite("T", at(11, 30), 30, ["a@b.com"], "d", insert=ins)
    assert out == {"id": "e1", "link": "l", "meet": "m"}
    assert seen["end"]["dateTime"].startswith("2026-12-21T12:00") and seen["attendees"] == [{"email": "a@b.com"}]
    assert "conferenceData" in seen
