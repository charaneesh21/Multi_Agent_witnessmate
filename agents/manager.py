"""agents/manager.py
Manager Agent – orchestrates all specialist agents.
Public API (called by FastAPI routers):
  manager = ManagerAgent()
  report  = await manager.run_daily_pipeline(db, company_id, company_name)
  verdict = await manager.handle_employee_submission(submission_data, company_id)
"""
import logging
from dataclasses import dataclass, replace
from datetime import date, datetime

import yaml
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from agents.analyst_agent import AnalysisUnavailable, AnalystAgent, KPISummary
from agents.research_agent import IntelligenceBrief, ResearchAgent
from agents.research_client import ask_research_service
from agents.watchdog_agent import AlertItem, WatchdogAgent, WatchdogVerdict
from agents.writer_agent import ReportContext, WriterAgent
from backend.clock import day_range, utc_now
from config.settings import get_settings
from governance.approvals import AI_UNAVAILABLE, REPORTABLE_TEXT_SQL, count_pending
from governance.audit import save_alert
from governance.gateway import AIBadAnswer, AIUnavailable, DelegationFailed
from governance.policy import PolicyBlocked
from governance.tracing import agent_span, workflow_span

settings = get_settings()
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _load_template() -> dict:
    with open(settings.active_template_path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


_BLOCKED = "Submission blocked: "
_OLD_FLAGGED = "Submission flagged for review: "  # alerts saved before approvals existed
_BLOCKED_FOR_WRITER = (
    "A check-in broke a rule and was not saved. There is nothing to approve. "
    "This has nothing to do with the team's work blockers."
)


def _hide_check_in_reason(alert: AlertItem) -> AlertItem:
    """The admin sees the full reason, but it can quote the check-in, so the
    Writer (and the report) only learn that it happened."""
    if alert.message.startswith(_BLOCKED):
        return replace(alert, message=_BLOCKED_FOR_WRITER)
    if alert.message.startswith(_OLD_FLAGGED):
        return replace(alert, message="A check-in was flagged")
    return alert


async def _persist_report(
    db: AsyncSession,
    content: str,
    company_id: int,
    created_at: datetime,
    report_type: str = "daily_brief",
    generated_by: str = "manager",
) -> int:
    result = await db.execute(
        text(
            "INSERT INTO agent_reports "
            "(company_id, report_type, content, generated_by, created_at) "
            "VALUES (:cid, :rtype, :content, :by, :now)"
        ),
        {
            "cid": company_id,
            "rtype": report_type,
            "content": content,
            "by": generated_by,
            "now": created_at.isoformat(),
        },
    )
    await db.flush()
    return result.lastrowid


# ---------------------------------------------------------------------------
# Return types
# ---------------------------------------------------------------------------
@dataclass
class PipelineResult:
    report_id: int
    report_markdown: str
    kpis: KPISummary
    alert_count: int
    generated_at: datetime


@dataclass
class SubmissionResult:
    accepted: bool
    message: str
    hold_reason: str | None = None  # set = save it, but hold the text for approval


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------
class ManagerAgent:
    def __init__(self) -> None:
        self._analyst  = AnalystAgent()
        self._research = ResearchAgent()
        self._watchdog = WatchdogAgent()
        self._writer   = WriterAgent()

    # ------------------------------------------------------------------
    # 1. Daily pipeline
    # ------------------------------------------------------------------
    async def run_daily_pipeline(
        self,
        db: AsyncSession,
        company_id: int,
        company_name: str | None = None,
        target_date: date | None = None,
    ) -> PipelineResult:
        with workflow_span("daily_report", company_id):
            return await self._run_daily_pipeline(db, company_id, company_name, target_date)

    async def _run_daily_pipeline(
        self,
        db: AsyncSession,
        company_id: int,
        company_name: str | None,
        target_date: date | None,
    ) -> PipelineResult:
        # Reports are dated when they START reading data. If an admin approves text
        # while this one is being written, the next report still picks it up.
        started_at = utc_now()
        today = day_range(target_date)
        target_date = today.day

        config = _load_template()
        report_sections: list[str] = (
            config.get("ceo_dashboard", {}).get("report_sections", [])
        )

        if not company_name:
            company_name = config.get("company", {}).get("name", "Your Company")

        industry = (
            await db.execute(
                text("SELECT industry FROM companies WHERE id = :cid"), {"cid": company_id}
            )
        ).scalar()
        industry = (industry or "").strip() or "general business"

        # Step 1: KPIs from direct SQL (the numbers never depend on an LLM)
        date_str = target_date.isoformat()

        emp_row = await db.execute(
            text("SELECT COUNT(*) FROM employees WHERE company_id = :cid"),
            {"cid": company_id}
        )
        total_employees = emp_row.scalar() or 0

        sub_row = await db.execute(
            text("SELECT COUNT(*) FROM daily_submissions ds "
                 "JOIN employees e ON ds.employee_id = e.id "
                 "WHERE e.company_id = :cid "
                 "AND datetime(ds.submitted_at) >= :start AND datetime(ds.submitted_at) < :end"),
            {"cid": company_id, "start": today.start, "end": today.end}
        )
        submissions_today = sub_row.scalar() or 0

        mood_row = await db.execute(
            text("SELECT AVG(ds.mood) FROM daily_submissions ds "
                 "JOIN employees e ON ds.employee_id = e.id "
                 "WHERE e.company_id = :cid "
                 "AND datetime(ds.submitted_at) >= :start AND datetime(ds.submitted_at) < :end"),
            {"cid": company_id, "start": today.start, "end": today.end}
        )
        avg_morale = round(mood_row.scalar() or 0.0, 2)

        kpis = KPISummary(
            date=date_str,
            total_employees=total_employees,
            submissions_today=submissions_today,
            missed_submissions=total_employees - submissions_today,
            average_morale=avg_morale,
            open_alerts=0,
        )

        kpis.pending_approvals = await count_pending(db, company_id)

        # Fetch actual submission text so the writer can analyse content, not just numbers
        sub_text_rows = await db.execute(
            text(
                "SELECT e.name, e.department, ds.tasks_completed, ds.blockers, ds.next_day_plan, "
                "datetime(ds.submitted_at) < :start AS is_late "
                "FROM daily_submissions ds "
                "JOIN employees e ON ds.employee_id = e.id "
                f"WHERE e.company_id = :cid AND {REPORTABLE_TEXT_SQL}"
            ),
            {"cid": company_id, "start": today.start, "end": today.end},
        )
        submission_summaries = [
            {
                "name": row.name,
                "department": row.department,
                "tasks_completed": row.tasks_completed,
                "blockers": row.blockers,
                "next_day_plan": row.next_day_plan,
                "is_late": bool(row.is_late),
            }
            for row in sub_text_rows
        ]

        # Analyst and Research are helpers: if one gives a bad answer, still send the
        # report. If Groq itself is down, AIUnavailable stops the report right away.
        try:
            with agent_span("analyst", company_id):
                kpis.blocker_themes = await self._analyst.find_blocker_themes(
                    db, company_id, target_date
                )
        except (AnalysisUnavailable, PolicyBlocked, AIBadAnswer) as exc:
            logger.warning("Blocker analysis skipped: %s", type(exc).__name__)
            kpis.blocker_themes = ["Analysis unavailable"]

        try:
            with agent_span("research", company_id):
                # The separate Research service if one is set up, else the same
                # graph inside this app. Either way it gets the industry and date only.
                gather = (
                    ask_research_service
                    if settings.research_agent_url
                    else self._research.gather_intelligence
                )
                market_brief = await gather(company_id, industry, day_range().day)
        except (PolicyBlocked, AIBadAnswer, DelegationFailed) as exc:
            reason = str(exc) if isinstance(exc, DelegationFailed) else type(exc).__name__
            logger.warning("Market research skipped: %s", reason)
            market_brief = IntelligenceBrief(
                industry, "Market research was unavailable today."
            )

        # Step 2: Watchdog daily scan (scoped to company)
        with agent_span("watchdog", company_id):
            alerts: list[AlertItem] = await self._watchdog.check_for_alerts(
                db, company_id=company_id, company_name=company_name, target_date=target_date
            )
        kpis.open_alerts = len(alerts)

        # Step 3: Writer composes report
        ctx = ReportContext(
            kpis=kpis,
            market_brief=market_brief,
            alerts=[_hide_check_in_reason(a) for a in alerts],
            report_sections=report_sections or None,
            company_name=company_name,
            submission_summaries=submission_summaries,
        )
        with agent_span("writer", company_id):
            report_markdown: str = await self._writer.compose_report(ctx, company_id)

        # Step 4: Persist report scoped to company
        report_id = await _persist_report(
            db, report_markdown, company_id=company_id, created_at=started_at
        )

        return PipelineResult(
            report_id=report_id,
            report_markdown=report_markdown,
            kpis=kpis,
            alert_count=len(alerts),
            generated_at=started_at,
        )

    # ------------------------------------------------------------------
    # 2. Employee submission handler
    # ------------------------------------------------------------------
    async def handle_employee_submission(
        self,
        submission_data: dict,
        company_id: int,
    ) -> SubmissionResult:
        with workflow_span("check_in", company_id):
            return await self._handle_employee_submission(submission_data, company_id)

    async def _handle_employee_submission(
        self, submission_data: dict, company_id: int
    ) -> SubmissionResult:
        try:
            with agent_span("watchdog", company_id):
                verdict: WatchdogVerdict = await self._watchdog.inspect_submission(
                    submission_data, company_id
                )
        except AIUnavailable:
            # Don't lose the check-in because Groq is down: let a human check it.
            return SubmissionResult(
                accepted=True,
                message=(
                    "Your check-in has been saved. The automatic check is unavailable "
                    "right now, so your manager will review it."
                ),
                hold_reason=AI_UNAVAILABLE,
            )

        if verdict.action == "block":
            # Saved in its own transaction: rejecting the request rolls back its session.
            await save_alert(
                company_id, "critical", f"{_BLOCKED}{verdict.reason}"
            )
            return SubmissionResult(
                accepted=False,
                message=(
                    "Your submission could not be accepted due to a policy violation. "
                    "Please contact HR if you have questions."
                ),
            )

        if verdict.action == "flag":
            # No alert here: alerts reach the Writer, and the reason can quote the text.
            return SubmissionResult(
                accepted=True,
                message=(
                    "Your check-in has been saved. Your manager will review it before "
                    "it is included in the daily report."
                ),
                hold_reason=verdict.reason or "Flagged by the AI check",
            )

        return SubmissionResult(
            accepted=True,
            message="Daily check-in submitted successfully. Thank you!",
        )
