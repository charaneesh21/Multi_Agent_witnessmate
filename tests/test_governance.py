"""Policy engine, PII redaction, analyst tools and audit log."""

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from agents import research_agent, watchdog_agent
from agents.analyst_agent import AnalystAgent, percent
from agents.watchdog_agent import AlertItem, risk_section
from backend.clock import day_range
from backend.database.connection import AsyncSessionLocal
from backend.database.models import Employee
from config.settings import get_settings
from governance.audit import save_alert
from governance.gateway import AIBadAnswer, AIUnavailable, governed_llm_call, governed_tool_call
from governance.guardrails import redact_text
from governance.policy import PolicyBlocked, get_policy_engine
from tests.conftest import GROQ_400, GROQ_429, GROQ_DOWN, add_checkin, fetch, tool_call

REAL_WEB_SEARCH = research_agent._web_search_impl  # saved before conftest replaces it
EMAIL, PHONE, SSN = "bob@example.com", "(555) 123-4567", "123-45-6789"
CHECKIN = {
    "tasks_completed": f"Emailed {EMAIL} about the launch",
    "blockers": f"Waiting for a call from {PHONE}",
    "next_day_plan": f"File the form for {SSN}",
    "mood": 3,
}
TODAY = day_range().day.isoformat()

MAIN_MODEL = get_settings().groq_main_model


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
        await AnalystAgent().find_blocker_themes(db, companies.a.id)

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


# ── Market news ─────────────────────────────────────────────────────────────
async def _report(client, companies) -> str:
    r = await client.get("/api/admin/report/daily", headers=companies.a.admin)
    assert r.status_code == 200
    return r.json()["content"]


async def test_news_needs_a_source(client, companies, groq, monkeypatch):
    # The fake LLM writes one line citing S1 and one line with no source
    report = await _report(client, companies)
    assert "- Market brief (http://x)" in report
    assert "No source here" not in report

    monkeypatch.setattr(research_agent, "_web_search_impl", lambda query: [])
    report = await _report(client, companies)
    assert report.endswith("## Market Intelligence\nNo market news was found today.")


@pytest.mark.parametrize(
    "line, expected",
    [
        ("- Up 5% [S1]", "- Up 5% (http://1)"),
        ("- Up 5%[S1].", "- Up 5% (http://1)."),
        ("* Up 5% 【S1】", "- Up 5% (http://1)"),
        ("- Two [S1, S2]", "- Two (http://1, http://2)"),
        ("- Half real [S1][S9]", "- Half real (http://1)"),
        ("- Made up [S9]", research_agent.NO_NEWS),
        ("- Made up (http://fake.com)", research_agent.NO_NEWS),
    ],
)
def test_only_real_sources_survive(line, expected):
    urls = {"S1": "http://1", "S2": "http://2"}
    assert research_agent._keep_sourced_lines(line, urls) == expected


async def test_research_uses_industry_and_date_not_company_name(client, companies, groq):
    async with AsyncSessionLocal() as s:
        await s.execute(text("UPDATE companies SET industry = 'Kite making'"))
        await s.commit()
    await _report(client, companies)
    research = json.dumps([c for c in groq.calls if "web_search" in json.dumps(c.get("tools"))])
    assert "Kite making" in research and TODAY in research
    assert "Company a" not in research


@pytest.mark.parametrize("key, expected", [("tvly-x", "tavily"), ("", "duckduckgo")])
def test_tavily_is_used_only_with_a_key(monkeypatch, key, expected):
    used = []
    monkeypatch.setattr(get_settings(), "tavily_api_key", key)
    for name in ("tavily", "duckduckgo"):
        monkeypatch.setattr(research_agent, f"_{name}_search", lambda q, n=name: used.append(n) or [])
    REAL_WEB_SEARCH("news")
    assert used == [expected]


def test_failed_search_means_no_results(monkeypatch):
    def broken(query):
        raise OSError("no network")

    monkeypatch.setattr(research_agent, "_duckduckgo_search", broken)
    assert REAL_WEB_SEARCH("news") == []


async def test_writer_never_sees_alerts_and_report_never_says_why(client, companies, groq):
    groq.verdict = {"action": "block", "reason": "REASONTEXT", "urgency_score": 1}
    body = {"tasks_completed": "x" * 10, "next_day_plan": "y" * 10, "mood": 1}
    await client.post("/api/employee/submission", json=body, headers=companies.a.employee)
    assert "Emp a" not in groq.everything_sent  # the Watchdog never gets the name
    assert "Emp a" not in str(await fetch("SELECT * FROM agent_audit_log"))
    groq.calls.clear()
    report = await _report(client, companies)
    writer_input = groq.calls[-1]["messages"][1]["content"]
    for words in ("REASONTEXT", "broke a rule", "lert", "NOT submitted"):
        assert words not in writer_input
    for words in ("REASONTEXT", "Emp a"):
        assert words not in groq.everything_sent + report
    # Only Active Alerts tells the admin who and why
    alerts = (await client.get("/api/admin/alerts", headers=companies.a.admin)).json()
    assert "Submission blocked: Sent by Emp a. REASONTEXT" in [a["message"] for a in alerts]

    # Code wrote the section: the two real alerts, each once
    section = report.split("## Risk & Alerts\n")[1].split("\n\n")[0].splitlines()
    assert len(section) == len(alerts) == 2
    [blocked] = [line for line in section if line.startswith("- **CRITICAL**")]
    assert "broke a rule and was not saved" in blocked
    assert "Talk to the employee. There is nothing to approve. See Active Alerts." in blocked
    [missing] = [line for line in section if line.startswith("- **MEDIUM**")]
    assert "NOT submitted" in missing and "Recommended action:** Remind" in missing


async def test_older_blocked_alert_without_a_name_still_works(client, companies):
    old = "Submission blocked: REASONTEXT"
    await save_alert(companies.a.id, "critical", old)
    alerts = (await client.get("/api/admin/alerts", headers=companies.a.admin)).json()
    assert [a["message"] for a in alerts] == [old]
    report = await _report(client, companies)
    assert "broke a rule and was not saved" in report and "REASONTEXT" not in report


async def test_blocked_alert_for_someone_without_a_name(client, companies, groq):
    async with AsyncSessionLocal() as s:
        await s.execute(text("UPDATE employees SET name = NULL"))
        await s.commit()
    groq.verdict = {"action": "block", "reason": "why", "urgency_score": 1}
    body = {"tasks_completed": "x" * 10, "next_day_plan": "y" * 10, "mood": 1}
    await client.post("/api/employee/submission", json=body, headers=companies.a.employee)
    [alert] = await fetch("SELECT message FROM alerts")
    number = companies.a.employee_id
    assert alert["message"] == f"Submission blocked: Sent by employee number {number}. why"


def test_each_alert_type_has_its_own_action():
    def alert(message):
        return AlertItem(1, "high", message, datetime(2026, 12, 25, 0, 5))

    assert risk_section([]) == "No open alerts."
    messages = ["Submission blocked: WHY", "Submission flagged for review: WHY",
                "Average mood for today among Kites employees is below 2",
                "67% of Kites employees have NOT submitted today", "SOMETHING ELSE"]
    lines = risk_section([alert(m) for m in messages]).splitlines()
    assert len({line.split("Recommended action:**")[1] for line in lines}) == 5
    assert all(line.startswith("- **HIGH** (raised Dec 24, 7:05 PM): ") for line in lines)
    assert "WHY" not in str(lines) and "SOMETHING ELSE" not in str(lines)


async def test_an_alert_section_from_the_ai_is_removed(client, companies, groq, monkeypatch):
    invented = "## Executive Summary\nFine.\n\n## Risk & Alerts\n- **HIGH** INVENTED\n### x\nINVENTED"
    monkeypatch.setattr(groq, "_reply", lambda request, real=groq._reply: (
        (invented, None) if real(request)[0] == "## Report" else real(request)))
    report = await _report(client, companies)
    assert "INVENTED" not in report
    assert report.startswith("## Executive Summary\nFine.")
    assert report.count("## Risk & Alerts") == report.count("## Market Intelligence") == 1


@pytest.mark.parametrize(
    "part, whole, expected",
    [(2, 3, 67), (1, 3, 33), (1, 8, 13), (29, 200, 14), (0, 3, 0), (3, 3, 100), (0, 0, 0)],
)
def test_percent_matches_the_dashboard(part, whole, expected):
    assert percent(part, whole) == expected  # expected = JavaScript's Math.round


async def test_report_uses_the_same_percentages_everywhere(client, companies, groq):
    async with AsyncSessionLocal() as s:  # company A now has 3 employees
        s.add_all([Employee(company_id=companies.a.id, email=f"{n}@a.com", password_hash="x")
                   for n in (1, 2)])
        await s.commit()
    body = {"tasks_completed": "x" * 10, "next_day_plan": "y" * 10, "mood": 4}
    await client.post("/api/employee/submission", json=body, headers=companies.a.employee)
    report = await _report(client, companies)
    writer_input = groq.calls[-1]["messages"][1]["content"]
    assert "Submitted today: 1 of 3 (33%)" in writer_input
    assert "Missed: 2 of 3 (67%)" in writer_input
    assert "67% of" in report and "66%" not in report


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
        "message": "Submission blocked: Sent by Emp a. threat",
    }
    rows = await fetch("SELECT action, decision, company_id FROM agent_audit_log ORDER BY id")
    assert rows == [
        {"action": f"llm:{get_settings().groq_fast_model}", "decision": "allowed", "company_id": companies.a.id},
        {"action": "verdict:submission", "decision": "blocked", "company_id": companies.a.id},
    ]


@pytest.mark.parametrize(
    "tasks, filler",
    [
        ("asdf asdf asdf asdf asdf", True),
        ("test test test", True),
        ("qwe rty qwe rty qwe rty", True),
        ("... --- ...", True),
        ("Fixed the printer.", False),
        ("Invoices", False),
        ("Calls, calls and more calls with customers", False),
        ("Отвечал на письма клиентов", False),
    ],
)
def test_filler_text_is_recognised(tasks, filler):
    assert watchdog_agent._is_filler(tasks) is filler


@pytest.mark.parametrize("ai_says, expected", [("pass", "flag"), ("block", "block")])
async def test_filler_is_held_even_if_the_ai_passes_it(monkeypatch, ai_says, expected):
    async def fake_call(*args, **kwargs):
        return SimpleNamespace(
            content=json.dumps({"action": ai_says, "reason": "x", "urgency_score": 0.1})
        )

    async def no_audit(*args):
        pass

    monkeypatch.setattr(watchdog_agent, "governed_llm_call", fake_call)
    monkeypatch.setattr(watchdog_agent, "record_decision", no_audit)
    verdict = await watchdog_agent.WatchdogAgent().inspect_submission(
        {"tasks_completed": "asdf asdf asdf"}, 1
    )
    assert verdict.action == expected
