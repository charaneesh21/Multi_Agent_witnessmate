"""backend/routers/admin.py
FastAPI router – CEO Dashboard API.

All endpoints are scoped to the authenticated CEO's company.

Endpoints
---------
GET   /api/admin/dashboard              KPI summary (analyst agent)
GET   /api/admin/report/daily           Trigger full agent pipeline
GET   /api/admin/alerts                 List unresolved alerts for this company
PATCH /api/admin/alerts/{id}/resolve    Resolve an alert
GET   /api/admin/approvals              List check-ins held for approval
POST  /api/admin/approvals/{id}/approve Release the text to future reports
POST  /api/admin/approvals/{id}/reject  Keep the text out of reports
POST  /api/admin/invites                Create a one-time employee invite
GET   /api/admin/team                   Per-employee submission status for today
GET   /api/admin/reports/history        List past generated reports
GET   /api/admin/reports/{id}           Fetch a specific report
"""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from agents.analyst_agent import AnalystAgent
from agents.manager import ManagerAgent
from backend.auth import require_admin
from backend.clock import day_range, utc_now
from backend.database.connection import get_db
from backend.invites import create_invite
from backend.report_limit import report_slot
from backend.schemas.admin import (
    AlertItemResponse,
    ApprovalItem,
    DailyReportResponse,
    InviteResponse,
    KPISummaryResponse,
    ReportHistoryItem,
    TeamMemberStatus,
)
from governance.approvals import AlreadyDecided, decide, list_approvals

router = APIRouter(prefix="/api/admin", tags=["admin"])

# Agent singletons
_manager = ManagerAgent()
_analyst = AnalystAgent()


# ---------------------------------------------------------------------------
# Dashboard KPIs
# ---------------------------------------------------------------------------
@router.get("/dashboard", response_model=KPISummaryResponse)
async def dashboard(
    payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Return today's KPIs for this CEO's company only."""
    company_id = int(payload["company_id"])
    today = day_range()

    total = await db.execute(
        text("SELECT COUNT(*) FROM employees WHERE company_id = :cid"),
        {"cid": company_id}
    )
    total_employees = total.scalar() or 0

    submitted = await db.execute(
        text("SELECT COUNT(*) FROM daily_submissions ds "
             "JOIN employees e ON ds.employee_id = e.id "
             "WHERE e.company_id = :cid "
             "AND datetime(ds.submitted_at) >= :start AND datetime(ds.submitted_at) < :end"),
        {"cid": company_id, "start": today.start, "end": today.end}
    )
    submissions_today = submitted.scalar() or 0

    morale = await db.execute(
        text("SELECT AVG(ds.mood) FROM daily_submissions ds "
             "JOIN employees e ON ds.employee_id = e.id "
             "WHERE e.company_id = :cid "
             "AND datetime(ds.submitted_at) >= :start AND datetime(ds.submitted_at) < :end"),
        {"cid": company_id, "start": today.start, "end": today.end}
    )
    avg_morale = round(morale.scalar() or 0.0, 2)

    alerts = await db.execute(
        text("SELECT COUNT(*) FROM alerts WHERE resolved = 0 AND company_id = :cid"),
        {"cid": company_id}
    )
    open_alerts = alerts.scalar() or 0

    return KPISummaryResponse(
        date=today.day.isoformat(),
        total_employees=total_employees,
        submissions_today=submissions_today,
        missed_submissions=total_employees - submissions_today,
        average_morale=avg_morale,
        open_alerts=open_alerts,
    )


# ---------------------------------------------------------------------------
# Daily report (full agent pipeline)
# ---------------------------------------------------------------------------
@router.get("/report/daily", response_model=DailyReportResponse)
async def generate_daily_report(
    payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Run the full agent pipeline scoped to this company."""
    company_id = int(payload["company_id"])
    company_name = payload.get("company_name", "Your Company")

    async with report_slot(db, company_id):
        result = await _manager.run_daily_pipeline(
            db,
            company_id=company_id,
            company_name=company_name,
        )

    return DailyReportResponse(
        report_id=result.report_id,
        generated_at=result.generated_at,
        content=result.report_markdown,
        kpis=KPISummaryResponse(
            date=result.kpis.date,
            total_employees=result.kpis.total_employees,
            submissions_today=result.kpis.submissions_today,
            missed_submissions=result.kpis.missed_submissions,
            average_morale=result.kpis.average_morale,
            open_alerts=result.kpis.open_alerts,
        ),
        alert_count=result.alert_count,
    )


# ---------------------------------------------------------------------------
# Alerts
# ---------------------------------------------------------------------------
@router.get("/alerts", response_model=list[AlertItemResponse])
async def get_alerts(
    payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    company_id = int(payload["company_id"])

    rows = (
        await db.execute(
            text(
                "SELECT id, severity, message, resolved, created_at "
                "FROM alerts "
                "WHERE resolved = 0 AND company_id = :cid "
                "ORDER BY created_at DESC"
            ),
            {"cid": company_id},
        )
    ).fetchall()

    return [
        AlertItemResponse(
            id=r[0],
            severity=r[1],
            message=r[2],
            resolved=bool(r[3]),
            created_at=datetime.fromisoformat(r[4]) if isinstance(r[4], str) else r[4],
        )
        for r in rows
    ]


@router.patch("/alerts/{alert_id}/resolve")
async def resolve_alert(
    alert_id: int,
    payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    company_id = int(payload["company_id"])

    result = await db.execute(
        text(
            "SELECT id FROM alerts "
            "WHERE id = :id AND company_id = :cid"
        ),
        {"id": alert_id, "cid": company_id},
    )
    if not result.fetchone():
        raise HTTPException(status_code=404, detail="Alert not found")

    await db.execute(
        text(
            "UPDATE alerts SET resolved = 1, resolved_at = :now "
            "WHERE id = :id AND company_id = :cid"
        ),
        {
            "now": utc_now().isoformat(),
            "id": alert_id,
            "cid": company_id,
        },
    )
    return {"message": "Alert resolved", "alert_id": alert_id}


# ---------------------------------------------------------------------------
# Approvals
# ---------------------------------------------------------------------------
@router.get("/approvals", response_model=list[ApprovalItem])
async def get_approvals(
    status: Literal["pending", "approved", "rejected"] = "pending",
    payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    return await list_approvals(db, int(payload["company_id"]), status)


async def _decide_or_error(db: AsyncSession, payload: dict, approval_id: int, status: str) -> dict:
    try:
        found = await decide(db, int(payload["company_id"]), approval_id, status)
    except AlreadyDecided:
        raise HTTPException(status_code=409, detail="This check-in has already been decided.")
    if not found:
        raise HTTPException(status_code=404, detail="Approval not found")
    return {"approval_id": approval_id, "status": status}


@router.post("/approvals/{approval_id}/approve")
async def approve(
    approval_id: int,
    payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    return await _decide_or_error(db, payload, approval_id, "approved")


@router.post("/approvals/{approval_id}/reject")
async def reject(
    approval_id: int,
    payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    return await _decide_or_error(db, payload, approval_id, "rejected")


# ---------------------------------------------------------------------------
# Employee invites
# ---------------------------------------------------------------------------
@router.post("/invites", response_model=InviteResponse, status_code=201)
async def new_invite(
    payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """The company comes from the admin's login, so nobody can invite for another one."""
    code, expires_at = await create_invite(db, int(payload["company_id"]))
    return InviteResponse(code=code, expires_at=expires_at)


# ---------------------------------------------------------------------------
# Team status
# ---------------------------------------------------------------------------
@router.get("/team", response_model=list[TeamMemberStatus])
async def team_status(
    payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    company_id = int(payload["company_id"])
    today = day_range()

    rows = (
        await db.execute(
            text(
                """
                SELECT
                    e.id,
                    e.name,
                    e.department,
                    ds.id          AS submission_id,
                    ds.submitted_at
                FROM employees e
                LEFT JOIN daily_submissions ds
                    ON e.id = ds.employee_id
                    AND datetime(ds.submitted_at) >= :start
                    AND datetime(ds.submitted_at) < :end
                WHERE e.company_id = :cid
                ORDER BY e.name
                """
            ),
            {"start": today.start, "end": today.end, "cid": company_id},
        )
    ).fetchall()

    return [
        TeamMemberStatus(
            employee_id=r[0],
            name=r[1],
            department=r[2],
            submitted=r[3] is not None,
            submitted_at=(
                datetime.fromisoformat(r[4])
                if r[4] and isinstance(r[4], str)
                else r[4]
            ),
        )
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Report history
# ---------------------------------------------------------------------------
@router.get("/reports/history", response_model=list[ReportHistoryItem])
async def report_history(
    payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    company_id = int(payload["company_id"])

    rows = (
        await db.execute(
            text(
                "SELECT id, report_type, generated_by, created_at "
                "FROM agent_reports "
                "WHERE company_id = :cid "
                "ORDER BY created_at DESC LIMIT 50"
            ),
            {"cid": company_id},
        )
    ).fetchall()

    return [
        ReportHistoryItem(
            id=r[0],
            report_type=r[1],
            generated_by=r[2],
            created_at=datetime.fromisoformat(r[3]) if isinstance(r[3], str) else r[3],
        )
        for r in rows
    ]


@router.get("/reports/{report_id}")
async def get_report(
    report_id: int,
    payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    company_id = int(payload["company_id"])

    row = (
        await db.execute(
            text(
                "SELECT id, content, generated_by, created_at "
                "FROM agent_reports "
                "WHERE id = :id AND company_id = :cid"
            ),
            {"id": report_id, "cid": company_id},
        )
    ).fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Report not found")

    return {
        "report_id": row[0],
        "content": row[1],
        "generated_by": row[2],
        "created_at": row[3],
    }


# ---------------------------------------------------------------------------
# Logout
# ---------------------------------------------------------------------------
@router.post("/logout")
async def admin_logout(_payload: dict = Depends(require_admin)):
    return {"message": "Logged out successfully"}