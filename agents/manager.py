"""agents/manager.py
Manager Agent – orchestrates all specialist agents.
Public API (called by FastAPI routers):
  manager = ManagerAgent()
  report  = await manager.run_daily_pipeline(db, company_id, company_name)
  verdict = await manager.handle_employee_submission(db, submission_data, company_id)
"""
import logging
from dataclasses import dataclass
from datetime import date, datetime

import yaml
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from agents.analyst_agent import AnalysisUnavailable, AnalystAgent, KPISummary
from agents.research_agent import IntelligenceBrief, ResearchAgent
from agents.watchdog_agent import AlertItem, WatchdogAgent, WatchdogVerdict
from agents.writer_agent import ReportContext, WriterAgent
from backend.clock import day_range, utc_now
from config.settings import get_settings
from governance.audit import save_alert
from governance.gateway import AIBadAnswer
from governance.policy import PolicyBlocked

settings = get_settings()
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _load_template() -> dict:
    with open(settings.active_template_path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


async def _persist_report(
    db: AsyncSession,
    content: str,
    company_id: int,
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
            "now": utc_now().isoformat(),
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
    verdict: WatchdogVerdict
    message: str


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
        today = day_range(target_date)
        target_date = today.day

        config = _load_template()
        report_sections: list[str] = (
            config.get("ceo_dashboard", {}).get("report_sections", [])
        )

        if not company_name:
            company_name = config.get("company", {}).get("name", "Your Company")

        research_topic = (
            f"{company_name} industry trends, competitor news, and market updates"
        )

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

        # Fetch actual submission text so the writer can analyse content, not just numbers
        sub_text_rows = await db.execute(
            text(
                "SELECT e.name, e.department, ds.tasks_completed, ds.blockers, ds.next_day_plan "
                "FROM daily_submissions ds "
                "JOIN employees e ON ds.employee_id = e.id "
                "WHERE e.company_id = :cid "
                "AND datetime(ds.submitted_at) >= :start AND datetime(ds.submitted_at) < :end"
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
            }
            for row in sub_text_rows
        ]

        # Analyst and Research are helpers: if one gives a bad answer, still send the
        # report. If Groq itself is down, AIUnavailable stops the report right away.
        try:
            analysis = await self._analyst.analyze_submissions(db, company_id, target_date)
            kpis.blocker_themes = analysis.blocker_themes
        except (AnalysisUnavailable, PolicyBlocked, AIBadAnswer) as exc:
            logger.warning("Blocker analysis skipped: %s", type(exc).__name__)
            kpis.blocker_themes = ["Analysis unavailable"]

        try:
            market_brief = await self._research.gather_intelligence(company_id, research_topic)
        except (PolicyBlocked, AIBadAnswer) as exc:
            logger.warning("Market research skipped: %s", type(exc).__name__)
            market_brief = IntelligenceBrief(
                research_topic, "Market research was unavailable today. Add nothing else."
            )

        # Step 2: Watchdog daily scan (scoped to company)
        alerts: list[AlertItem] = await self._watchdog.check_for_alerts(
            db, company_id=company_id, company_name=company_name, target_date=target_date
        )
        kpis.open_alerts = len(alerts)

        # Step 3: Writer composes report
        ctx = ReportContext(
            kpis=kpis,
            market_brief=market_brief,
            alerts=alerts,
            report_sections=report_sections or None,
            company_name=company_name,
            submission_summaries=submission_summaries,
        )
        report_markdown: str = await self._writer.compose_report(ctx, company_id)

        # Step 4: Persist report scoped to company
        report_id = await _persist_report(
            db, report_markdown, company_id=company_id
        )

        return PipelineResult(
            report_id=report_id,
            report_markdown=report_markdown,
            kpis=kpis,
            alert_count=len(alerts),
            generated_at=utc_now(),
        )

    # ------------------------------------------------------------------
    # 2. Employee submission handler
    # ------------------------------------------------------------------
    async def handle_employee_submission(
        self,
        db: AsyncSession,
        submission_data: dict,
        company_id: int,
    ) -> SubmissionResult:
        verdict: WatchdogVerdict = await self._watchdog.inspect_submission(
            submission_data, company_id
        )

        if verdict.action == "block":
            # Saved in its own transaction: rejecting the request rolls back "db".
            await save_alert(
                company_id, "critical", f"Submission blocked: {verdict.reason}"
            )
            return SubmissionResult(
                accepted=False,
                verdict=verdict,
                message=(
                    "Your submission could not be accepted due to a policy violation. "
                    "Please contact HR if you have questions."
                ),
            )

        if verdict.action == "flag":
            await db.execute(
                text(
                    "INSERT INTO alerts "
                    "(company_id, severity, message, resolved, created_at) "
                    "VALUES (:cid, 'medium', :msg, 0, :now)"
                ),
                {
                    "cid": company_id,
                    "msg": f"Submission flagged for review: {verdict.reason}",
                    "now": utc_now().isoformat(),
                },
            )
            await db.flush()
            return SubmissionResult(
                accepted=True,
                verdict=verdict,
                message=(
                    "Your submission has been received. "
                    "A note has been sent to your manager for follow-up."
                ),
            )

        return SubmissionResult(
            accepted=True,
            verdict=verdict,
            message="Daily check-in submitted successfully. Thank you!",
        )
