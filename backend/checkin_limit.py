"""backend/checkin_limit.py
Limits how often an employee can send a check-in per day (MAX_CHECKIN_TRIES_PER_DAY).

A blocked check-in is not saved, so without this limit someone could try again
and again, using one AI call each time.
"""

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.clock import day_range, utc_now
from config.settings import get_settings


async def count_checkin_try(db: AsyncSession, employee_id: int) -> None:
    """Count this try, or raise 429 if none are left. Call it BEFORE the AI.

    Counting and saving happen in one SQL statement, so clicking quickly cannot
    get around the limit.
    """
    limit = get_settings().max_checkin_tries_per_day
    today = day_range()
    counted = await db.execute(
        text(
            "INSERT INTO checkin_tries (employee_id, started_at) "
            "SELECT :eid, :now WHERE ("
            "  SELECT COUNT(*) FROM checkin_tries WHERE employee_id = :eid "
            "  AND datetime(started_at) >= :start AND datetime(started_at) < :end"
            ") < :limit"
        ),
        {
            "eid": employee_id, "now": utc_now().isoformat(), "limit": limit,
            "start": today.start, "end": today.end,
        },
    )
    if counted.rowcount == 0:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"You have reached today's limit of {limit} check-in tries. "
                "Please try again tomorrow, or talk to your manager."
            ),
        )
    await db.commit()  # count it now, even if the check-in is blocked later
