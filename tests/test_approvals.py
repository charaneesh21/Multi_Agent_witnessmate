"""Human approval: held text stays hidden until an admin approves it."""

import asyncio

import pytest

from agents.writer_agent import HELD_MARK, _waiting_line
from governance.approvals import AI_UNAVAILABLE
from tests.conftest import GROQ_429, GROQ_DOWN, fetch

CHECKIN = {
    "tasks_completed": "TASKTEXT finished",
    "blockers": "BLOCKERTEXT here",
    "next_day_plan": "PLANTEXT tomorrow",
    "mood": 2,
}
SECRETS = ("TASKTEXT", "BLOCKERTEXT", "PLANTEXT", "REASONTEXT")
APPROVALS = "/api/admin/approvals"


async def _hold_checkin(client, company, groq) -> int:
    """Submit a flagged check-in. Returns its approval id and clears groq.calls."""
    groq.verdict = {"action": "flag", "reason": "REASONTEXT", "urgency_score": 0.5}
    r = await client.post("/api/employee/submission", json=CHECKIN, headers=company.employee)
    assert (r.status_code, r.json()["flagged"]) == (201, True)
    [item] = (await client.get(APPROVALS, headers=company.admin)).json()
    groq.calls.clear()
    return item["id"]


async def _report(client, company, groq) -> dict:
    groq.calls.clear()
    r = await client.get("/api/admin/report/daily", headers=company.admin)
    assert r.status_code == 200
    return r.json()


def _analyst_and_writer_saw(groq) -> tuple[bool, bool]:
    analyst = str([c for c in groq.calls if "response_format" in c])
    writer = str(groq.calls[-1])
    return "BLOCKERTEXT" in analyst, all(t in writer for t in SECRETS[:3])


@pytest.mark.parametrize("decision", [None, "reject"])
async def test_pending_and_rejected_text_never_reaches_agents(client, companies, groq, decision):
    approval_id = await _hold_checkin(client, companies.a, groq)
    if decision:
        r = await client.post(f"{APPROVALS}/{approval_id}/{decision}", headers=companies.a.admin)
        assert r.status_code == 200

    report = await _report(client, companies.a, groq)
    for secret in SECRETS:
        assert secret not in groq.everything_sent
    # ...but the check-in still counts in the numbers
    assert report["kpis"]["submissions_today"] == 1
    assert report["kpis"]["average_morale"] == 2
    waiting = 0 if decision else 1
    assert f"waiting for admin approval (text hidden): {waiting}" in groq.everything_sent


async def test_report_says_how_many_are_waiting(client, companies, groq):
    """The fake AI never mentions it, so the line can only come from code."""
    async def content():
        return (await _report(client, companies.a, groq))["content"]

    assert "waiting for approval" not in await content()  # 0 waiting: no line

    approval_id = await _hold_checkin(client, companies.a, groq)
    assert (await content()).startswith("**1 check-in is waiting for approval.**")
    other = await client.get("/api/admin/report/daily", headers=companies.b.admin)
    assert "waiting for approval" not in other.json()["content"]  # not company B's business

    await client.post(f"{APPROVALS}/{approval_id}/approve", headers=companies.a.admin)
    assert "waiting for approval" not in await content()


def test_waiting_line_for_several():
    assert _waiting_line(2).startswith("**2 check-ins are waiting for approval.**")


async def test_approved_text_appears_in_the_next_report(client, companies, groq):
    approval_id = await _hold_checkin(client, companies.a, groq)
    await _report(client, companies.a, groq)
    assert _analyst_and_writer_saw(groq) == (False, False)
    r = await client.post(f"{APPROVALS}/{approval_id}/approve", headers=companies.a.admin)
    assert r.json() == {"approval_id": approval_id, "status": "approved"}
    await _report(client, companies.a, groq)
    assert _analyst_and_writer_saw(groq) == (True, True)
    rules, notes = (m["content"] for m in groq.calls[-1]["messages"])
    assert f"[{HELD_MARK}]: Tasks: TASKTEXT" in notes
    assert HELD_MARK in rules and "Do not soften it" in rules


async def test_normal_checkins_are_not_marked_as_held(client, companies, groq):
    await client.post("/api/employee/submission", json=CHECKIN, headers=companies.a.employee)
    await _report(client, companies.a, groq)
    notes = groq.calls[-1]["messages"][1]["content"]
    assert "TASKTEXT" in notes and HELD_MARK not in notes


async def test_text_approved_the_next_day_is_reported_once(client, companies, groq, set_time):
    set_time(2026, 12, 24, 15, 0)
    approval_id = await _hold_checkin(client, companies.a, groq)
    await _report(client, companies.a, groq)

    set_time(2026, 12, 25, 15, 0)  # approved a day late
    await client.post(f"{APPROVALS}/{approval_id}/approve", headers=companies.a.admin)
    set_time(2026, 12, 25, 15, 5)
    for _ in range(2):  # generating today's report again must give the same content
        report = await _report(client, companies.a, groq)
        assert _analyst_and_writer_saw(groq) == (True, True)
        assert "from an earlier day" in groq.everything_sent
        assert report["kpis"]["submissions_today"] == 0  # not counted as today's

    set_time(2026, 12, 26, 15, 0)
    await _report(client, companies.a, groq)
    assert _analyst_and_writer_saw(groq) == (False, False)  # old news by now


async def test_approval_during_report_writing_is_not_lost(client, companies, groq, set_time):
    set_time(2026, 12, 24, 15, 0)
    approval_id = await _hold_checkin(client, companies.a, groq)
    original = groq._create

    async def approve_while_writing(**request):
        if "tools" not in request and "response_format" not in request:  # the Writer's call
            set_time(2026, 12, 24, 15, 1)
            await client.post(f"{APPROVALS}/{approval_id}/approve", headers=companies.a.admin)
            set_time(2026, 12, 24, 15, 2)
        return await original(**request)

    groq.chat.completions.create = approve_while_writing
    await _report(client, companies.a, groq)
    assert _analyst_and_writer_saw(groq) == (False, False)
    groq.chat.completions.create = original

    set_time(2026, 12, 25, 15, 0)
    await _report(client, companies.a, groq)
    assert _analyst_and_writer_saw(groq) == (True, True)


async def test_deciding_twice_is_409(client, companies, groq):
    approval_id = await _hold_checkin(client, companies.a, groq)
    replies = await asyncio.gather(  # two clicks at the same moment
        client.post(f"{APPROVALS}/{approval_id}/approve", headers=companies.a.admin),
        client.post(f"{APPROVALS}/{approval_id}/reject", headers=companies.a.admin),
    )
    assert sorted(r.status_code for r in replies) == [200, 409]
    r = await client.post(f"{APPROVALS}/{approval_id}/approve", headers=companies.a.admin)
    assert r.status_code == 409

    winner = next(r.json()["status"] for r in replies if r.status_code == 200)
    [row] = await fetch("SELECT status, decided_at FROM approvals")
    assert row["status"] == winner and row["decided_at"]
    audit = await fetch(
        "SELECT agent, decision, company_id FROM agent_audit_log WHERE action LIKE 'approval:%'"
    )
    assert audit == [{"agent": "human:admin", "decision": winner, "company_id": companies.a.id}]


async def test_company_b_cannot_see_or_decide_company_a_approvals(client, companies, groq):
    approval_id = await _hold_checkin(client, companies.a, groq)
    b = companies.b.admin
    assert (await client.get(APPROVALS, headers=b)).json() == []
    for action in ("approve", "reject"):
        r = await client.post(f"{APPROVALS}/{approval_id}/{action}", headers=b)
        assert r.status_code == 404
    # Employees can't decide either, not even in their own company
    r = await client.post(f"{APPROVALS}/{approval_id}/approve", headers=companies.a.employee)
    assert r.status_code == 403
    assert (await fetch("SELECT status FROM approvals")) == [{"status": "pending"}]


# ── Groq down or rate-limited ───────────────────────────────────────────────
@pytest.mark.parametrize("error", [GROQ_DOWN, GROQ_429, TimeoutError()], ids=["down", "429", "slow"])
async def test_checkin_is_saved_and_held_when_groq_is_unavailable(client, companies, groq, error):
    groq.error = error
    r = await client.post("/api/employee/submission", json=CHECKIN, headers=companies.a.employee)
    assert r.status_code == 201
    assert "saved" in r.json()["message"]
    [item] = (await client.get(APPROVALS, headers=companies.a.admin)).json()
    assert item["reason"] == AI_UNAVAILABLE
    assert item["tasks_completed"] == CHECKIN["tasks_completed"]


@pytest.mark.parametrize("problem", ["empty", "cut off"])
async def test_unusable_watchdog_answer_is_held_not_passed(client, companies, groq, problem):
    if problem == "empty":
        groq.empty = True
    else:
        groq.finish_reason = "length"
    r = await client.post("/api/employee/submission", json=CHECKIN, headers=companies.a.employee)
    assert (r.status_code, r.json()["flagged"]) == (201, True)


@pytest.mark.parametrize("error", [GROQ_DOWN, GROQ_429], ids=["down", "429"])
async def test_report_shows_a_clear_message_when_groq_is_unavailable(client, companies, groq, error):
    groq.error = error
    r = await client.get("/api/admin/report/daily", headers=companies.a.admin)
    assert r.status_code == 503
    assert "AI service is unavailable or busy" in r.json()["detail"]
    assert len(groq.calls) == 1  # stopped at the first failure
    assert await fetch("SELECT id FROM agent_reports") == []
