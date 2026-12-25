""""Today" must follow the company's time zone, not UTC."""

from datetime import date, datetime, timezone

import pytest

from backend import clock
from tests.conftest import fetch

CHECKIN = {
    "tasks_completed": "finished the thing",
    "blockers": "evening blocker",
    "next_day_plan": "start the next",
    "mood": 4,
}


@pytest.fixture
def set_time(monkeypatch):
    """set_time(...) freezes the app's clock at a UTC moment."""

    def _set(*utc_parts):
        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(*utc_parts, tzinfo=timezone.utc)

        monkeypatch.setattr(clock, "datetime", FrozenDatetime)

    return _set


async def test_8pm_eastern_counts_as_today_everywhere(client, companies, groq, set_time):
    set_time(2026, 12, 25, 1, 0)  # = 8pm on Dec 24 in New York
    admin, employee = companies.a.admin, companies.a.employee

    r = await client.post("/api/employee/submission", json=CHECKIN, headers=employee)
    assert r.status_code == 201
    r = await client.post("/api/employee/submission", json=CHECKIN, headers=employee)
    assert r.status_code == 409  # still the same day, so no second check-in

    dashboard = (await client.get("/api/admin/dashboard", headers=admin)).json()
    assert (dashboard["date"], dashboard["submissions_today"]) == ("2026-12-24", 1)
    [member] = (await client.get("/api/admin/team", headers=admin)).json()
    assert member["submitted"] is True

    report = (await client.get("/api/admin/report/daily", headers=admin)).json()
    assert (report["kpis"]["date"], report["kpis"]["submissions_today"]) == ("2026-12-24", 1)
    assert await fetch("SELECT * FROM alerts") == []  # no false "NOT submitted" alert
    tool_results = [
        m["content"] for c in groq.calls for m in c["messages"] if m["role"] == "tool"
    ]
    assert any("evening blocker" in t for t in tool_results)  # Analyst saw it


async def test_next_morning_is_a_new_day(client, companies, set_time):
    set_time(2026, 12, 25, 1, 0)  # 8pm Dec 24
    await client.post("/api/employee/submission", json=CHECKIN, headers=companies.a.employee)
    set_time(2026, 12, 25, 14, 0)  # 9am Dec 25
    status = await client.get("/api/employee/submission/today", headers=companies.a.employee)
    assert status.json()["submitted_today"] is False
    dashboard = (await client.get("/api/admin/dashboard", headers=companies.a.admin)).json()
    assert (dashboard["date"], dashboard["submissions_today"]) == ("2026-12-25", 0)


@pytest.mark.parametrize(
    "day, start, end",
    [
        (date(2026, 12, 24), "2026-12-24 05:00:00", "2026-12-25 05:00:00"),
        (date(2026, 3, 8), "2026-03-08 05:00:00", "2026-03-09 04:00:00"),  # 23-hour day
        (date(2026, 11, 1), "2026-11-01 04:00:00", "2026-11-02 05:00:00"),  # 25-hour day
    ],
)
def test_day_range_handles_clock_changes(day, start, end):
    assert clock.day_range(day) == clock.DayRange(day, start, end)
