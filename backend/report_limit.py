"""backend/report_limit.py
Limits how many daily reports a company can create per day (MAX_REPORTS_PER_DAY).

Each report uses 6-7 AI calls, and all companies share one daily Groq allowance.
"""

from contextlib import asynccontextmanager

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.clock import day_range, utc_now
from config.settings import get_settings
from governance.gateway import AIBadAnswer, AIUnavailable


@asynccontextmanager
async def report_slot(db: AsyncSession, company_id: int):
    """Take one of today's reports, or raise 429 if none are left.

    Counting and saving happen in one SQL statement, so clicking twice quickly
    cannot get around the limit. If the AI service itself was down, the slot is
    given back. Any other failure still counts, because it used up AI calls.
    """
    limit = get_settings().max_reports_per_day
    today = day_range()
    taken = await db.execute(
        text(
            "INSERT INTO report_runs (company_id, started_at) "
            "SELECT :cid, :now WHERE ("
            "  SELECT COUNT(*) FROM report_runs WHERE company_id = :cid "
            "  AND datetime(started_at) >= :start AND datetime(started_at) < :end"
            ") < :limit"
        ),
        {
            "cid": company_id, "now": utc_now().isoformat(), "limit": limit,
            "start": today.start, "end": today.end,
        },
    )
    if taken.rowcount == 0:
        reports = "report" if limit == 1 else "reports"
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"You have used today's limit of {limit} {reports}. You can create a new one "
                "tomorrow. Earlier reports are under Report History."
            ),
        )
    slot = taken.lastrowid
    await db.commit()  # count it now, even if the report fails later
    try:
        yield
    except AIUnavailable as exc:
        await db.rollback()
        if not isinstance(exc, AIBadAnswer):
            await db.execute(text("DELETE FROM report_runs WHERE id = :id"), {"id": slot})
            await db.commit()
        raise
