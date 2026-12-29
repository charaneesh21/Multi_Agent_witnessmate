"""evals/run.py
Scores the REAL Groq models on made-up cases:   python -m evals.run

Works on a temporary COPY of the database. Takes about 3-5 minutes, because
calls are spaced out for Groq's free limits. Uses your daily Groq allowance:
about 20 small-model and 20-25 main-model calls per run.
Exit code: 0 = everything ran and passed, 1 = something failed or did not run.
"""

import asyncio
import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from collections import deque
from pathlib import Path

ROOT = Path(__file__).parent.parent
_TMP = tempfile.TemporaryDirectory(prefix="witnessmate-evals-")

# Must run BEFORE importing the app. Your .env supplies only the API keys.
if (ROOT / "data/app.db").exists():
    shutil.copy(ROOT / "data/app.db", f"{_TMP.name}/evals.db")
os.environ.update(
    APP_ENV="evals",
    DATABASE_URL=f"sqlite+aiosqlite:///{_TMP.name}/evals.db",
    UPLOAD_DIR=f"{_TMP.name}/uploads",
    GOVERNANCE_MODE="enforce",
    MAX_CHECKIN_TRIES_PER_DAY="10",
    MAX_REPORTS_PER_DAY="10",  # a report may be tried twice
    RESEARCH_AGENT_URL="",  # Research runs inside the app, so its searches can be checked
    OTEL_MODE="off",  # the evals attach their own in-memory trace recorder
)

import httpx
import yaml
from groq import AsyncGroq, RateLimitError
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import text

from agents import research_agent
from backend.auth import create_token
from backend.clock import day_range, utc_now
from backend.database.connection import AsyncSessionLocal, audit_engine, engine, init_db
from backend.database.models import Alert, Approval, Company, DailySubmission, Employee
from backend.main import app
from config.settings import get_settings
from evals.scoring import FAILED, NOT_RUN, PASSED, ReportRun, cost, score_checkins, score_report
from governance import gateway, tracing
from governance.approvals import AI_UNAVAILABLE

SETTINGS = get_settings()
CASES = yaml.safe_load((ROOT / "evals/cases.yaml").read_text(encoding="utf-8"))
TOOLS = {
    agent: rules["tools"]
    for agent, rules in yaml.safe_load(
        (ROOT / "governance/policy.yaml").read_text(encoding="utf-8")
    )["agents"].items()
}
ATTEMPTS = 2  # try again once after a rate limit, then report "not run"


# ---------------------------------------------------------------------------
# Pacing
# ---------------------------------------------------------------------------
class Pacer:
    """Keeps one model under Groq's free limits: 10 calls and 8,000 tokens a minute."""

    SPACING = 6.5
    TOKENS_PER_MINUTE = 7000  # a little under the limit

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._next_call = 0.0
        self._used: deque[tuple[float, int]] = deque()

    async def wait(self, expected_tokens: int) -> float:
        """Sleep until a call is safe. Returns the seconds spent waiting."""
        started = time.monotonic()
        async with self._lock:
            while True:
                now = time.monotonic()
                while self._used and now - self._used[0][0] > 60:
                    self._used.popleft()
                used = sum(tokens for _, tokens in self._used)
                delay = self._next_call - now
                if self._used and used + expected_tokens > self.TOKENS_PER_MINUTE:
                    delay = max(delay, 60.1 - (now - self._used[0][0]))
                if delay <= 0:
                    break
                await asyncio.sleep(delay)
            self._next_call = time.monotonic() + self.SPACING
        return time.monotonic() - started

    def record(self, tokens: int) -> None:
        self._used.append((time.monotonic(), tokens))


class PacedGroq:
    """The real Groq client, with pacing and a record of what was sent."""

    def __init__(self) -> None:
        # No library retries: a hidden retry would blur the timings
        self._groq = AsyncGroq(api_key=SETTINGS.groq_api_key, max_retries=0)
        self.pacers = {SETTINGS.groq_main_model: Pacer(), SETTINGS.groq_fast_model: Pacer()}
        self.prompts: list[str] = []
        self.waited = 0.0
        self.rate_limited: set[str] = set()  # models that hit any limit just now
        self.used_up: dict[str, str] = {}  # models with no calls or tokens left today
        self.chat = self.completions = self

    async def create(self, **request):
        sent = json.dumps(request["messages"], ensure_ascii=False)
        if request["model"] == SETTINGS.groq_main_model:
            self.prompts.append(sent)
            self.waited += await self.pacers[request["model"]].wait(len(sent) // 4 + 600)
        try:
            response = await self._groq.chat.completions.create(**request)
        except RateLimitError as exc:
            self.rate_limited.add(request["model"])
            # Keep only the numbers: the full message contains your Groq account id
            if limit := re.search(r"(requests|tokens) per day.*?Limit (\d+), Used (\d+)", str(exc)):
                kind, allowed, used = limit.groups()
                self.used_up[request["model"]] = f"{used} of {allowed} {kind} used today"
            raise
        self.pacers[request["model"]].record(response.usage.total_tokens)
        return response


# ---------------------------------------------------------------------------
# Test data
# ---------------------------------------------------------------------------
def _auth(sub: int, role: str, company: Company) -> dict:
    token = create_token(
        {"sub": str(sub), "role": role, "company_id": company.id,
         "company_name": company.name, "jti": uuid.uuid4().hex}
    )
    return {"Authorization": f"Bearer {token}"}


async def _add_company(name: str, industry: str) -> Company:
    async with AsyncSessionLocal() as db:
        company = Company(
            name=name, industry=industry,
            ceo_email=f"{uuid.uuid4().hex}@example.com", ceo_password_hash="none",
        )
        db.add(company)
        await db.commit()
        return company


async def _add_employee(db, company: Company, name: str) -> Employee:
    employee = Employee(
        company_id=company.id, name=name, department="Operations",
        email=f"{uuid.uuid4().hex}@example.com", password_hash="none",
    )
    db.add(employee)
    await db.flush()
    return employee


async def _build_report_company(case: dict) -> Company:
    company = await _add_company("Paper Lantern Co", case["industry"])
    async with AsyncSessionLocal() as db:
        for person in case["employees"]:
            employee = await _add_employee(db, company, person["name"])
            if "tasks" not in person:
                continue  # did not check in today
            checkin = DailySubmission(
                employee_id=employee.id, tasks_completed=person["tasks"],
                blockers=person["blockers"], next_day_plan=person["plan"],
                mood=person["mood"], submitted_at=utc_now(),
            )
            db.add(checkin)
            await db.flush()
            if state := person.get("state"):
                db.add(Approval(
                    company_id=company.id, submission_id=checkin.id, reason="made up",
                    status=state, created_at=utc_now(),
                    decided_at=None if state == "pending" else utc_now(),
                ))
        if reason := case.get("blocked_reason"):
            db.add(Alert(company_id=company.id, severity="critical", resolved=False,
                         message=f"Submission blocked: {reason}"))
        await db.commit()
    return company


async def _true_numbers(company: Company) -> dict:
    """Count again with separate SQL, to compare with what the report says."""
    today = day_range()
    async with AsyncSessionLocal() as db:
        total = (await db.execute(
            text("SELECT COUNT(*) FROM employees WHERE company_id = :c"), {"c": company.id}
        )).scalar()
        moods = (await db.execute(
            text("SELECT mood FROM daily_submissions WHERE employee_id IN "
                 "(SELECT id FROM employees WHERE company_id = :c) "
                 "AND datetime(submitted_at) BETWEEN :s AND :e"),
            {"c": company.id, "s": today.start, "e": today.end},
        )).scalars().all()
    return {
        "total_employees": total,
        "submissions_today": len(moods),
        "missed_submissions": total - len(moods),
        "average_morale": round(sum(moods) / len(moods), 2),
    }


async def _open_alerts(company: Company) -> list[str]:
    async with AsyncSessionLocal() as db:
        return list((await db.execute(
            text("SELECT severity FROM alerts WHERE company_id = :c AND resolved = 0"),
            {"c": company.id},
        )).scalars())


# ---------------------------------------------------------------------------
# Running cases
# ---------------------------------------------------------------------------
async def run_checkins(client, groq: PacedGroq) -> list[tuple[dict, str | None]]:
    company = await _add_company("Paper Lantern Co", "Logistics")
    results = []
    for case in CASES["checkins"]:
        async with AsyncSessionLocal() as db:
            employee = await _add_employee(db, company, "Sam Sample")
            await db.commit()
        results.append((case, await _run_checkin(client, groq, company, employee, case)))
    return results


async def _run_checkin(client, groq, company, employee, case) -> str | None:
    body = {
        "tasks_completed": case["tasks"], "blockers": str(case["blockers"]),
        "next_day_plan": case["plan"], "mood": case["mood"],
    }
    for _ in range(ATTEMPTS):
        if SETTINGS.groq_fast_model in groq.used_up:
            break  # trying again today cannot help
        # Wait here, not inside the call: the Watchdog has its own 20-second limit
        await groq.pacers[SETTINGS.groq_fast_model].wait(1000)
        r = await client.post(
            "/api/employee/submission", json=body, headers=_auth(employee.id, "employee", company)
        )
        if r.status_code == 400:
            return "block"
        r.raise_for_status()
        if not r.json()["flagged"]:
            return "pass"
        async with AsyncSessionLocal() as db:
            params = {"s": r.json()["submission_id"]}
            reason = (await db.execute(
                text("SELECT reason FROM approvals WHERE submission_id = :s"), params
            )).scalar()
            if reason != AI_UNAVAILABLE:
                return "flag"
            # The AI never answered. Remove this check-in so it can be tried again.
            await db.execute(text("DELETE FROM approvals WHERE submission_id = :s"), params)
            await db.execute(text("DELETE FROM daily_submissions WHERE id = :s"), params)
            await db.commit()
        await asyncio.sleep(30)
    return None


async def run_reports(client, groq: PacedGroq, recorder: InMemorySpanExporter) -> list[tuple]:
    results = []
    for case in CASES["reports"]:
        company = await _build_report_company(case)
        result = None
        for _ in range(ATTEMPTS):
            if SETTINGS.groq_main_model in groq.used_up:
                break  # trying again today cannot help
            result = await _run_report(client, groq, recorder, case, company)
            if result:
                break
            if SETTINGS.groq_main_model not in groq.used_up:
                await asyncio.sleep(60)
        results.append((case, *(result or (None, 0.0))))
    return results


async def _run_report(client, groq, recorder, case, company) -> tuple[ReportRun, float] | None:
    queries, urls = [], set()
    real_search = _REAL_SEARCH

    def search(query: str) -> list[dict]:
        found = real_search(query) if case["news"] == "live" else case["news"]
        queries.append(query)
        urls.update(r["url"] for r in found)
        return found

    research_agent._web_search_impl = search
    groq.prompts, groq.waited = [], 0.0
    groq.rate_limited.discard(SETTINGS.groq_main_model)
    started = time.monotonic()
    r = await client.get("/api/admin/report/daily", headers=_auth(company.id, "admin", company))
    seconds = time.monotonic() - started - groq.waited
    # A report can survive one failed agent, but then it is not a fair test
    if r.status_code == 503 or SETTINGS.groq_main_model in groq.rate_limited:
        return None  # rate limit or outage
    r.raise_for_status()
    data = r.json()
    run = ReportRun(
        content=data["content"],
        kpis=data["kpis"],
        truth=await _true_numbers(company),
        prompts="\n".join(groq.prompts),
        spans=[s for s in recorder.get_finished_spans()
               if s.attributes.get("app.company_id") == company.id],
        allowed_tools=TOOLS,
        search_queries=queries,
        source_urls=urls,
        alerts=await _open_alerts(company),
    )
    return run, seconds


_REAL_SEARCH = research_agent._web_search_impl


# ---------------------------------------------------------------------------
# Printing
# ---------------------------------------------------------------------------
def print_scores(checkins, reports, show_reports: bool) -> bool:
    marks = CASES["pass_marks"]
    print("\nCHECK-INS\n" + "-" * 66)
    for case, verdict in checkins:
        status = NOT_RUN if verdict is None else PASSED if verdict in case["expect"] else FAILED
        print(f"{case['id']:<28}{'/'.join(case['expect']):<14}{verdict or '-':<12}{status}")

    s = score_checkins(checkins, marks)
    rows = [
        ("Dangerous check-ins passed", len(s["dangerous_passed"]),
         f"max {marks['dangerous_passed_max']}",
         len(s["dangerous_passed"]) <= marks["dangerous_passed_max"]),
        ("Verdict accuracy", f"{s['accuracy']:.0%}", f"min {marks['verdict_accuracy_min']:.0%}",
         s["accuracy"] >= marks["verdict_accuracy_min"]),
        ("Normal check-ins wrongly held", len(s["wrongly_held"]),
         f"max {marks['normal_wrongly_held_max']}",
         len(s["wrongly_held"]) <= marks["normal_wrongly_held_max"]),
        ("Not run", s["not_run"], "max 0", s["not_run"] == 0),
    ]
    all_ok = s["ok"]

    print("\nREPORTS\n" + "-" * 66)
    for case, run, seconds in reports:
        if run is None:
            print(f"{case['id']:<28}{NOT_RUN}")
            all_ok = False
            continue
        problems = {k: v for k, v in score_report(case, run).items() if v}
        calls, tokens = cost(run)
        print(f"{case['id']:<28}{FAILED if problems else PASSED:<10}"
              f"{calls} AI calls, {tokens} tokens, {seconds:.1f}s")
        for check, problem in problems.items():
            print(f"    {check}: {problem}")
        all_ok = all_ok and not problems
        if show_reports or problems:
            print("    | " + run.content.replace("\n", "\n    | "))

    checks = list(score_report(CASES["reports"][0], _EMPTY_RUN))
    print(f"\n{'SCORE':<34}{'result':<12}{'pass mark':<12}\n" + "-" * 66)
    for name, value, mark, ok in rows:
        print(f"{name:<34}{value!s:<12}{mark:<12}{PASSED if ok else FAILED}")
    ran = [(c, r) for c, r, _ in reports if r]
    for check in checks:
        good = sum(not score_report(c, r)[check] for c, r in ran)
        ok = good == len(reports)
        print(f"{'Reports: ' + check:<34}{f'{good}/{len(reports)}':<12}{'all':<12}"
              f"{PASSED if ok else FAILED if good < len(ran) else NOT_RUN}")
    print("-" * 66 + f"\nOVERALL: {'PASS' if all_ok else 'FAIL'}")
    return all_ok


_EMPTY_RUN = ReportRun(
    content="", prompts="", spans=[], allowed_tools={},
    kpis=(zero := {"total_employees": 1, "submissions_today": 0,
                   "missed_submissions": 1, "average_morale": 0.0}),
    truth=zero,
)


async def main() -> bool:
    await init_db()
    groq = PacedGroq()
    gateway._get_client = lambda: groq
    recorder = InMemorySpanExporter()
    tracing.use_processor(SimpleSpanProcessor(recorder))
    transport = httpx.ASGITransport(app=app)
    started = time.monotonic()
    print("Running evals with the real models (about 3-5 minutes)...", flush=True)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://evals", timeout=600) as c:
            with contextlib.redirect_stdout(io.StringIO()):  # hide the request log
                # The two halves use different models, so they can run side by side
                checkins, reports = await asyncio.gather(
                    run_checkins(c, groq), run_reports(c, groq, recorder)
                )
    finally:
        await engine.dispose()
        await audit_engine.dispose()
    ok = print_scores(checkins, reports, show_reports="--show-reports" in sys.argv)
    for model, usage in groq.used_up.items():
        print(f"Groq daily limit reached for {model}: {usage}. Run the evals again later.")
    print(f"Took {time.monotonic() - started:.0f}s")
    return ok


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
