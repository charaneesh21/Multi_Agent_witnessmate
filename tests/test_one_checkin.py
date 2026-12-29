"""One saved check-in per employee per day, enforced by the database itself."""

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from backend.database.connection import engine, init_db
from config.settings import get_settings
from tests.conftest import add_checkin, fetch

CHECKIN = {"tasks_completed": "finished the thing", "next_day_plan": "start the next", "mood": 4}
ALREADY = "You have already submitted your daily check-in today."


def _send(client, company):
    return client.post("/api/employee/submission", json=CHECKIN, headers=company.employee)


@pytest.fixture
def all_reach_the_ai(monkeypatch, groq):
    """Hold every check-in at the AI until `count` are there, so all of them have
    passed the quick check and only the database rule can stop doubles."""
    monkeypatch.setattr(get_settings(), "max_checkin_tries_per_day", 10)

    def _set(count):
        barrier, original = asyncio.Barrier(count), groq._create

        async def create(**request):
            await barrier.wait()
            return await original(**request)

        groq.chat = SimpleNamespace(completions=SimpleNamespace(create=create))

    return _set


@pytest.mark.parametrize("action, held", [("pass", 0), ("flag", 1)])
async def test_six_at_the_same_moment_save_one(
    client, companies, groq, all_reach_the_ai, action, held
):
    groq.verdict = {"action": action, "reason": "x", "urgency_score": 0}
    all_reach_the_ai(6)
    async with asyncio.timeout(20):
        replies = await asyncio.gather(*[_send(client, companies.a) for _ in range(6)])

    assert sorted(r.status_code for r in replies) == [201] + [409] * 5
    assert {r.json()["detail"] for r in replies if r.status_code == 409} == {ALREADY}
    assert len(await fetch("SELECT id FROM daily_submissions")) == 1
    assert len(await fetch("SELECT id FROM approvals")) == held
    dashboard = await client.get("/api/admin/dashboard", headers=companies.a.admin)
    assert dashboard.json()["submissions_today"] == 1


async def test_two_employees_at_the_same_moment_both_work(client, companies, all_reach_the_ai):
    all_reach_the_ai(2)
    async with asyncio.timeout(20):
        replies = await asyncio.gather(_send(client, companies.a), _send(client, companies.b))
    assert [r.status_code for r in replies] == [201, 201]


async def test_the_next_company_day_works(client, companies, set_time):
    set_time(2026, 12, 25, 4, 59)  # 11:59pm on Dec 24 in New York
    assert (await _send(client, companies.a)).status_code == 201
    assert (await _send(client, companies.a)).status_code == 409
    set_time(2026, 12, 25, 5, 1)  # two minutes later: Dec 25 in New York
    assert (await _send(client, companies.a)).status_code == 201
    days = await fetch("SELECT work_day FROM daily_submissions ORDER BY id")
    assert [d["work_day"] for d in days] == ["2026-12-24", "2026-12-25"]


async def test_a_blocked_checkin_does_not_count(client, companies, groq):
    groq.verdict = {"action": "block", "reason": "x", "urgency_score": 1}
    assert (await _send(client, companies.a)).status_code == 400
    groq.verdict = {"action": "pass", "reason": "ok", "urgency_score": 0}
    assert (await _send(client, companies.a)).status_code == 201


async def test_an_old_database_is_upgraded_and_keeps_its_doubles(client, companies, set_time):
    async with engine.begin() as conn:  # back to how the table looked before
        await conn.execute(text("DROP INDEX uq_one_checkin_per_day"))
        await conn.execute(text("ALTER TABLE daily_submissions DROP COLUMN work_day"))
    for blocker in ("first", "second"):
        await add_checkin(companies.a.employee_id, blocker, "2026-12-24")
    before = await fetch("SELECT * FROM daily_submissions ORDER BY id")

    await init_db()
    await init_db()  # starting the app again changes nothing

    after = await fetch("SELECT * FROM daily_submissions ORDER BY id")
    assert after == [{**row, "work_day": None} for row in before]
    set_time(2026, 12, 24, 18, 0)  # same day as the old check-ins
    assert (await _send(client, companies.a)).status_code == 409
    set_time(2026, 12, 25, 18, 0)
    assert (await _send(client, companies.a)).status_code == 201
    with pytest.raises(IntegrityError):  # the rule is really in the database
        async with engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO daily_submissions (employee_id, work_day) VALUES (:e, '2026-12-25')"),
                {"e": companies.a.employee_id},
            )
