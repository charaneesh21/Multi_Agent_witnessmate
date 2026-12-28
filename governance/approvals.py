"""governance/approvals.py
Human approval: check-ins the AI flagged (or could not check) wait here.

The check-in is saved straight away and counts in the numbers, but its text is
hidden from the Analyst and Writer until an admin approves it.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.clock import utc_now
from backend.database.models import AgentAuditLog, Approval
from governance.guardrails import redact_text

AI_UNAVAILABLE = "AI check unavailable"

# The ONE rule for which check-in text a report may use. Every query that feeds
# text to an agent must include it. "ds" is daily_submissions; needs :cid, :start, :end.
#   1. Today's check-ins, unless an approval is still pending or was rejected.
#   2. Older check-ins approved since the last report before today, so text
#      approved late still appears in the next report.
REPORTABLE_TEXT_SQL = """(
    (
        datetime(ds.submitted_at) >= :start AND datetime(ds.submitted_at) < :end
        AND NOT EXISTS (
            SELECT 1 FROM approvals ap
            WHERE ap.submission_id = ds.id AND ap.status != 'approved'
        )
    )
    OR (
        datetime(ds.submitted_at) < :start
        AND EXISTS (
            SELECT 1 FROM approvals ap
            WHERE ap.submission_id = ds.id AND ap.status = 'approved'
            AND datetime(ap.decided_at) >= COALESCE(
                (SELECT MAX(datetime(r.created_at)) FROM agent_reports r
                 WHERE r.company_id = :cid AND datetime(r.created_at) < :start),
                ''
            )
        )
    )
)"""


class AlreadyDecided(Exception):
    """Someone already approved or rejected this."""


def hold_for_approval(
    db: AsyncSession, company_id: int, submission_id: int, reason: str
) -> None:
    """Hold a check-in. Uses the request's own transaction, so the check-in and
    its hold are saved together or not at all."""
    db.add(
        Approval(
            company_id=company_id,
            submission_id=submission_id,
            reason=redact_text(reason),
            status="pending",
            created_at=utc_now(),
        )
    )


async def count_pending(db: AsyncSession, company_id: int) -> int:
    row = await db.execute(
        text("SELECT COUNT(*) FROM approvals WHERE company_id = :cid AND status = 'pending'"),
        {"cid": company_id},
    )
    return row.scalar() or 0


async def list_approvals(db: AsyncSession, company_id: int, status: str) -> list[dict]:
    rows = await db.execute(
        text(
            "SELECT ap.id, ap.submission_id, ap.reason, ap.status, ap.decided_at, "
            "e.name AS employee_name, e.department, "
            "ds.tasks_completed, ds.blockers, ds.next_day_plan, ds.mood, ds.submitted_at "
            "FROM approvals ap "
            "JOIN daily_submissions ds ON ds.id = ap.submission_id "
            "JOIN employees e ON e.id = ds.employee_id "
            "WHERE ap.company_id = :cid AND e.company_id = :cid AND ap.status = :status "
            "ORDER BY ap.id DESC LIMIT 100"
        ),
        {"cid": company_id, "status": status},
    )
    return [dict(r) for r in rows.mappings()]


async def decide(
    db: AsyncSession, company_id: int, approval_id: int, new_status: str
) -> bool:
    """Approve or reject. Returns False if this company has no such approval.

    "AND status = 'pending'" makes the database settle races: if two people click
    at once, only the first UPDATE matches a row.
    """
    params = {"id": approval_id, "cid": company_id}
    result = await db.execute(
        text(
            "UPDATE approvals SET status = :status, decided_at = :now "
            "WHERE id = :id AND company_id = :cid AND status = 'pending'"
        ),
        {**params, "status": new_status, "now": utc_now().isoformat()},
    )
    if result.rowcount == 0:
        found = await db.execute(
            text("SELECT 1 FROM approvals WHERE id = :id AND company_id = :cid"), params
        )
        if found.first():
            raise AlreadyDecided
        return False

    # Same transaction on purpose: no decision without its audit row, or vice versa.
    db.add(
        AgentAuditLog(
            agent="human:admin",
            action=f"approval:{approval_id}",
            decision=new_status,
            company_id=company_id,
        )
    )
    await db.commit()
    return True
