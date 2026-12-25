"""Policy engine, PII redaction, analyst tools and audit log."""

import json
from pathlib import Path

import httpx
import pytest
from groq import APIConnectionError, BadRequestError, RateLimitError

from agents import research_agent
from agents.analyst_agent import AnalystAgent
from backend.clock import day_range
from backend.database.connection import AsyncSessionLocal
from config.settings import get_settings
from governance.gateway import AIBadAnswer, AIUnavailable, governed_llm_call, governed_tool_call
from governance.guardrails import redact_text
from governance.policy import PolicyBlocked, get_policy_engine
from tests.conftest import add_checkin, fetch, tool_call

EMAIL, PHONE, SSN = "bob@example.com", "(555) 123-4567", "123-45-6789"
CHECKIN = {
    "tasks_completed": f"Emailed {EMAIL} about the launch",
    "blockers": f"Waiting for a call from {PHONE}",
    "next_day_plan": f"File the form for {SSN}",
    "mood": 3,
}
TODAY = day_range().day.isoformat()

MAIN_MODEL = get_settings().groq_main_model
_REQUEST = httpx.Request("POST", "http://groq.test")
GROQ_DOWN = APIConnectionError(request=_REQUEST)
GROQ_400 = BadRequestError("LLM TEXT", response=httpx.Response(400, request=_REQUEST), body=None)
GROQ_429 = RateLimitError("slow down", response=httpx.Response(429, request=_REQUEST), body=None)


# ── PII ─────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "raw, expected",
    [
        ("mail bob@example.com now", "mail [EMAIL-REDACTED] now"),
        ("ssn 123-45-6789", "ssn [SSN-REDACTED]"),
        ("call 555-123-4567", "call [PHONE-REDACTED]"),
        ("call (555) 123-4567", "call [PHONE-REDACTED]"),
        ("call +1 555 123 4567", "call [PHONE-REDACTED]"),
        ("closed 42 tickets on 2026-12-24", "closed 42 tickets on 2026-12-24"),
    ],
)
def test_redact_text(raw, expected):
    assert redact_text(raw) == expected


async def test_submission_pii_never_reaches_llm_or_db(client, companies, groq):
    # The verdict repeats PII, to prove alerts and audit rows are cleaned too.
    groq.verdict = {"action": "block", "reason": f"mentions {EMAIL}", "urgency_score": 1}
    assert (
        await client.post("/api/employee/submission", json=CHECKIN, headers=companies.a.employee)
    ).status_code == 400
    groq.verdict = {"action": "pass", "reason": "ok", "urgency_score": 0}
    assert (
        await client.post("/api/employee/submission", json=CHECKIN, headers=companies.a.employee)
    ).status_code == 201

    stored = json.dumps(
        [
            await fetch("SELECT tasks_completed, blockers, next_day_plan FROM daily_submissions"),
            await fetch("SELECT message FROM alerts"),
            await fetch("SELECT reason FROM agent_audit_log"),
        ]
    )
    assert "[EMAIL-REDACTED]" in groq.everything_sent and "[EMAIL-REDACTED]" in stored
    for pii in (EMAIL, PHONE, SSN):
        assert pii not in groq.everything_sent
        assert pii not in stored


async def test_old_unredacted_rows_are_cleaned_before_the_report_llms(client, companies, groq):
    """Rows saved before this feature may still contain raw PII."""
    await add_checkin(companies.a.employee_id, f"{EMAIL} {PHONE} {SSN}", TODAY)
    r = await client.get("/api/admin/report/daily", headers=companies.a.admin)
    assert r.status_code == 200
    assert "[EMAIL-REDACTED]" in groq.everything_sent
    for pii in (EMAIL, PHONE, SSN):
        assert pii not in groq.everything_sent


# ── Analyst ─────────────────────────────────────────────────────────────────
async def test_analyst_cannot_read_another_company(companies, groq):
    await add_checkin(companies.a.employee_id, "alpha blocker", TODAY)
    await add_checkin(companies.b.employee_id, "SECRET-B", TODAY)
    # The LLM tries to ask for company B, and tries the old free-form SQL tool.
    groq.analyst_tool_calls = [
        tool_call("get_blocker_texts", {"company_id": companies.b.id, "cid": companies.b.id}),
        tool_call("get_employee_count", {"company_id": companies.b.id}),
        tool_call("database_query", {"sql": "SELECT * FROM daily_submissions"}),
    ]
    async with AsyncSessionLocal() as db:
        await AnalystAgent().analyze_submissions(db, companies.a.id)

    results = [m["content"] for m in groq.calls[-1]["messages"] if m["role"] == "tool"]
    assert json.loads(results[0]) == [{"blockers": "alpha blocker"}]
    assert json.loads(results[1]) == [{"employee_count": 1}]
    assert "Blocked by policy" in results[2]
    assert "SECRET-B" not in groq.everything_sent


async def test_daily_report_includes_blocker_themes(client, companies, groq):
    await add_checkin(companies.a.employee_id, "designs are late", TODAY)
    r = await client.get("/api/admin/report/daily", headers=companies.a.admin)
    assert r.status_code == 200
    writer_prompt = groq.calls[-1]["messages"][1]["content"]
    assert "Top blockers: waiting on design" in writer_prompt


async def test_report_survives_a_broken_analyst(client, companies, groq):
    groq.blocker_themes = None  # unusable answer
    r = await client.get("/api/admin/report/daily", headers=companies.a.admin)
    assert r.status_code == 200
    assert "Top blockers: Analysis unavailable" in groq.calls[-1]["messages"][1]["content"]


async def test_market_news_without_sources_never_reaches_the_report(
    client, companies, groq, monkeypatch
):
    monkeypatch.setattr(
        research_agent, "_web_search_impl", lambda *a: [{"title": "No results", "url": ""}]
    )
    await client.get("/api/admin/report/daily", headers=companies.a.admin)
    writer_prompt = groq.calls[-1]["messages"][1]["content"]
    assert "No market news was found" in writer_prompt
    assert "Market brief" not in writer_prompt  # what the fake LLM "made up"


# ── Policy: enforce vs shadow ───────────────────────────────────────────────
async def _writer_tries_web_search(ran: list):
    async def web_search(query):
        ran.append(query)
        return "result"

    return await governed_tool_call("writer", 1, "web_search", {"query": "x"}, {"web_search": web_search})


async def test_disallowed_tool_is_blocked_in_enforce_mode():
    ran = []
    with pytest.raises(PolicyBlocked):
        await _writer_tries_web_search(ran)
    assert ran == []  # the tool never executed
    [row] = await fetch("SELECT * FROM agent_audit_log")
    assert (row["agent"], row["action"], row["decision"]) == ("writer", "tool:web_search", "blocked")


async def test_disallowed_tool_runs_but_is_logged_in_shadow_mode(monkeypatch):
    monkeypatch.setattr(get_policy_engine(), "mode", "shadow")
    ran = []
    assert await _writer_tries_web_search(ran) == "result"
    assert ran == ["x"]
    [row] = await fetch("SELECT * FROM agent_audit_log")
    assert row["decision"] == "shadow"
    assert "not allowed" in row["reason"]


@pytest.mark.parametrize(
    "agent, model",
    [("writer", "some-other-model"), ("unknown-agent", MAIN_MODEL)],
)
async def test_disallowed_llm_call_never_reaches_groq(groq, agent, model):
    with pytest.raises(PolicyBlocked):
        await governed_llm_call(agent, 1, model=model, messages=[], max_tokens=10)
    assert groq.calls == []
    [row] = await fetch("SELECT decision FROM agent_audit_log")
    assert row["decision"] == "blocked"


@pytest.mark.parametrize(
    "setup, error_type, reason",
    [
        ({"error": GROQ_DOWN}, AIUnavailable, "call failed: APIConnectionError"),
        ({"error": GROQ_429}, AIUnavailable, "call failed: RateLimitError"),
        ({"error": TimeoutError()}, AIUnavailable, "call failed: TimeoutError"),
        ({"error": GROQ_400}, AIBadAnswer, "call failed: BadRequestError"),
        ({"empty": True}, AIBadAnswer, "call failed: empty answer"),
        ({"finish_reason": "length"}, AIBadAnswer, "call failed: answer cut off"),
    ],
)
async def test_unusable_llm_answer_is_a_failure_and_is_audited(groq, setup, error_type, reason):
    for name, value in setup.items():
        setattr(groq, name, value)
    with pytest.raises(AIUnavailable) as caught:
        await governed_llm_call("writer", 1, model=MAIN_MODEL, messages=[], max_tokens=10)
    [row] = await fetch("SELECT decision, reason FROM agent_audit_log")
    assert type(caught.value) is error_type
    assert row == {"decision": "allowed", "reason": reason}


async def test_thinking_is_low_effort_and_never_requested(groq):
    await governed_llm_call("writer", 1, model=MAIN_MODEL, messages=[], max_tokens=10)
    assert groq.calls[0]["reasoning_effort"] == "low"
    assert groq.calls[0]["include_reasoning"] is False


def test_model_names_live_only_in_settings():
    """The next model retirement must be a one-line change."""
    root = Path(__file__).parent.parent
    files = [
        str(p.relative_to(root))
        for folder in ("agents", "backend", "config", "governance", "tests")
        for p in (root / folder).rglob("*")
        if p.suffix in (".py", ".yaml") and "gpt" + "-oss" in p.read_text(encoding="utf-8")
    ]
    assert files == ["config/settings.py"]


def test_only_the_gateway_creates_a_groq_client():
    """Fails if someone adds a direct Groq call that skips governance."""
    root = Path(__file__).parent.parent
    users = [
        str(p.relative_to(root))
        for folder in ("agents", "backend", "config", "governance")
        for p in (root / folder).rglob("*.py")
        if "AsyncGroq" in p.read_text(encoding="utf-8")
    ]
    assert users == ["governance/gateway.py"]


# ── Audit survives rollback ─────────────────────────────────────────────────
async def test_blocked_submission_leaves_alert_and_audit_row(client, companies, groq):
    groq.verdict = {"action": "block", "reason": "threat", "urgency_score": 1}
    body = {"tasks_completed": "x" * 10, "next_day_plan": "y" * 10, "mood": 1}
    r = await client.post("/api/employee/submission", json=body, headers=companies.a.employee)

    assert r.status_code == 400
    assert await fetch("SELECT * FROM daily_submissions") == []
    [alert] = await fetch("SELECT company_id, severity, message FROM alerts")
    assert alert == {
        "company_id": companies.a.id,
        "severity": "critical",
        "message": "Submission blocked: threat",
    }
    rows = await fetch("SELECT action, decision, company_id FROM agent_audit_log ORDER BY id")
    assert rows == [
        {"action": f"llm:{get_settings().groq_fast_model}", "decision": "allowed", "company_id": companies.a.id},
        {"action": "verdict:submission", "decision": "blocked", "company_id": companies.a.id},
    ]
