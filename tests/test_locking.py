"""SQLite allows one writer at a time. Audit rows are written on a separate
connection from the request, so prove they never collide or deadlock."""

import asyncio
from types import SimpleNamespace

import httpx
from sqlalchemy import text

from backend.database.connection import AsyncSessionLocal
from backend.main import app
from governance.audit import record_decision
from tests.conftest import _auth, fetch

CHECKIN = {"tasks_completed": "finished the thing", "next_day_plan": "start the next", "mood": 4}


def _overlap(groq):
    """Make every fake LLM call pause, so simultaneous requests really overlap."""
    original = groq._create

    async def slow_create(**request):
        await asyncio.sleep(0.02)
        return await original(**request)

    groq.chat = SimpleNamespace(completions=SimpleNamespace(create=slow_create))


async def test_two_requests_at_once(client, companies, groq):
    _overlap(groq)
    for action, expected in (("block", 400), ("flag", 201)):
        groq.verdict = {"action": action, "reason": action, "urgency_score": 1}
        replies = await asyncio.gather(
            client.post("/api/employee/submission", json=CHECKIN, headers=companies.a.employee),
            client.post("/api/employee/submission", json=CHECKIN, headers=companies.b.employee),
        )
        assert [r.status_code for r in replies] == [expected, expected]

    reports = await asyncio.gather(
        client.get("/api/admin/report/daily", headers=companies.a.admin),
        client.get("/api/admin/report/daily", headers=companies.b.admin),
    )
    assert [r.status_code for r in reports] == [200, 200]
    verdicts = await fetch("SELECT id FROM agent_audit_log WHERE action = 'verdict:submission'")
    assert len(verdicts) == 4  # nothing was lost


async def test_twenty_checkins_at_once_do_not_run_out_of_connections(companies, groq):
    """Each request holds one connection while its audit row needs another."""
    _overlap(groq)
    async with AsyncSessionLocal() as s:
        for i in range(20):
            await s.execute(
                text("INSERT INTO employees (id, company_id, email, password_hash) "
                     "VALUES (:id, :cid, :email, 'x')"),
                {"id": 100 + i, "cid": companies.a.id, "email": f"e{i}@a.com"},
            )
        await s.commit()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        async with asyncio.timeout(10):
            replies = await asyncio.gather(*[
                c.post(
                    "/api/employee/submission",
                    json=CHECKIN,
                    headers=_auth(sub=100 + i, role="employee", company_id=companies.a.id),
                )
                for i in range(20)
            ])
    assert [r.status_code for r in replies] == [201] * 20


async def test_audit_waits_for_a_busy_database_instead_of_failing(companies):
    async with AsyncSessionLocal() as other:
        await other.execute(text("UPDATE companies SET industry = 'x'"))  # takes the write lock
        waiting = asyncio.gather(*[
            record_decision("writer", f"n:{i}", "allowed", companies.a.id) for i in range(10)
        ])
        await asyncio.sleep(0.3)
        assert not waiting.done()  # they are waiting, not crashing
        await other.commit()       # lock released
    await waiting
    assert len(await fetch("SELECT id FROM agent_audit_log")) == 10
