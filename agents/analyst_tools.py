"""agents/analyst_tools.py
The only database queries the Analyst's LLM can trigger.

The SQL is fixed and the tools take NO inputs from the LLM. company_id and the
date are filled in by our code (company_id comes from the login token).
"""

from datetime import date

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.clock import day_range
from governance.approvals import REPORTABLE_TEXT_SQL

_TODAYS_SUBMISSIONS = (
    "FROM daily_submissions ds JOIN employees e ON ds.employee_id = e.id "
    "WHERE e.company_id = :cid "
    "AND datetime(ds.submitted_at) >= :start AND datetime(ds.submitted_at) < :end"
)

# tool name -> (description shown to the LLM, SQL)
_QUERIES: dict[str, tuple[str, str]] = {
    "get_employee_count": (
        "Number of employees in the company.",
        "SELECT COUNT(*) AS employee_count FROM employees WHERE company_id = :cid",
    ),
    "get_submissions_today": (
        "Number of check-ins submitted for the day.",
        f"SELECT COUNT(*) AS submissions_today {_TODAYS_SUBMISSIONS}",
    ),
    "get_average_mood": (
        "Average mood (1-5) for the day. Null if nobody submitted.",
        f"SELECT AVG(ds.mood) AS average_mood {_TODAYS_SUBMISSIONS}",
    ),
    "get_blocker_texts": (
        "The blockers employees reported for the day, as free text.",
        "SELECT ds.blockers FROM daily_submissions ds JOIN employees e ON ds.employee_id = e.id "
        f"WHERE e.company_id = :cid AND {REPORTABLE_TEXT_SQL} "
        "AND ds.blockers IS NOT NULL AND TRIM(ds.blockers) != ''",
    ),
}

# What we tell the LLM about the tools. Empty "properties" = no inputs.
TOOL_SPECS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": {}},
        },
    }
    for name, (description, _sql) in _QUERIES.items()
]
BLOCKERS_TOOL = next(t for t in TOOL_SPECS if t["function"]["name"] == "get_blocker_texts")


def build_handlers(db: AsyncSession, company_id: int, target_date: date) -> dict:
    """Return {tool name: function}, each locked to one company and one day."""
    today = day_range(target_date)
    params = {"cid": company_id, "start": today.start, "end": today.end}

    def make_handler(sql: str):
        # **_ignored: anything the LLM sends (e.g. a company_id) is thrown away.
        async def handler(**_ignored) -> list[dict]:
            query_params = params if ":start" in sql else {"cid": company_id}
            rows = await db.execute(text(sql), query_params)
            return [dict(row) for row in rows.mappings()]

        return handler

    return {name: make_handler(sql) for name, (_description, sql) in _QUERIES.items()}
