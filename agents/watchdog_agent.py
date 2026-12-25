"""agents/watchdog_agent.py
Watchdog Agent – real-time compliance checks and daily alert generation.
Now scoped to a specific company via company_id.
"""

import json
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.clock import day_range, utc_now
from config.settings import get_settings
from governance.audit import record_decision
from governance.gateway import governed_llm_call
from governance.policy import ALLOWED, BLOCKED

AGENT = "watchdog"
MODEL = get_settings().groq_fast_model

MORALE_ALERT_BELOW = 2
MISSED_SUBMISSIONS_PCT_THRESHOLD = 20

# ---------------------------------------------------------------------------
# Data containers
# ---------------------------------------------------------------------------
@dataclass
class WatchdogVerdict:
    action: str           # "pass" | "flag" | "block"
    reason: str
    urgency_score: float  # 0.0 – 1.0


@dataclass
class AlertItem:
    id: int
    severity: str
    message: str
    created_at: datetime
    resolved: bool = False
    resolved_at: datetime | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
async def _persist_alert(
    db: AsyncSession, severity: str, message: str, company_id: int
) -> int:
    today = day_range()
    # Check if same alert already exists and is unresolved today
    existing = await db.execute(
        text(
            "SELECT id FROM alerts WHERE company_id = :cid "
            "AND message = :msg AND resolved = 0 "
            "AND datetime(created_at) >= :start AND datetime(created_at) < :end"
        ),
        {"cid": company_id, "msg": message, "start": today.start, "end": today.end},
    )
    row = existing.fetchone()
    if row:
        return row[0]  # already exists, skip insert

    result = await db.execute(
        text(
            "INSERT INTO alerts (company_id, severity, message, resolved, created_at) "
            "VALUES (:cid, :sev, :msg, 0, CURRENT_TIMESTAMP)"
        ),
        {"cid": company_id, "sev": severity, "msg": message},
    )
    await db.commit()
    return result.lastrowid


def _strip_code_fence(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        raw = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
    return raw.strip()


# ---------------------------------------------------------------------------
# Agent class
# ---------------------------------------------------------------------------
class WatchdogAgent:
    # ------------------------------------------------------------------
    # 1. Inline submission inspection (fast, no tool loop)
    # ------------------------------------------------------------------
    async def inspect_submission(
        self, submission: dict, company_id: int
    ) -> WatchdogVerdict:
        system = (
            "You are a compliance watchdog. Review the employee submission below. "
            "Respond with ONLY a JSON object with these keys:\n"
            "  action         : 'pass' | 'flag' | 'block'\n"
            "  reason         : short explanation (one sentence)\n"
            "  urgency_score  : float 0.0 to 1.0\n\n"
            "Flag if: possible confidential data leak, harassment, threats, "
            "copy-pasted/empty answers, or anything needing manager review.\n"
            "Block if: illegal content, severe harassment, or security threat.\n"
            "Return ONLY raw JSON — no markdown, no extra text."
        )

        user_content = (
            f"Tasks completed: {submission.get('tasks_completed', '')}\n"
            f"Blockers: {submission.get('blockers', '')}\n"
            f"Next-day plan: {submission.get('next_day_plan', '')}\n"
            f"Mood score: {submission.get('mood', '')}"
        )

        msg = await governed_llm_call(
            AGENT,
            company_id,
            model=MODEL,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user_content},
            ],
            temperature=0.0,
            max_tokens=1024,
            timeout=20,
        )

        raw = _strip_code_fence(msg.content or "")
        try:
            data = json.loads(raw)
            verdict = WatchdogVerdict(
                action=str(data.get("action", "flag")).strip().lower(),
                reason=str(data.get("reason") or ""),
                urgency_score=float(data.get("urgency_score", 0.5)),
            )
        except (ValueError, TypeError, AttributeError):
            verdict = WatchdogVerdict("flag", "Could not parse watchdog response.", 0.5)
        if verdict.action not in ("pass", "flag", "block"):
            verdict.action = "flag"  # unknown answer: let a human look

        await record_decision(
            AGENT,
            "verdict:submission",
            BLOCKED if verdict.action == "block" else ALLOWED,
            company_id,
            f"{verdict.action}: {verdict.reason}",
        )
        return verdict

    # ------------------------------------------------------------------
    # 2. Daily alert scan (direct SQL, no LLM hallucination)
    # ------------------------------------------------------------------
    async def check_for_alerts(
        self,
        db: AsyncSession,
        company_id: int,
        company_name: str = "Your Company",
        target_date: date | None = None,
    ) -> list[AlertItem]:
        today = day_range(target_date)

        # 1. Total employees
        emp_row = await db.execute(
            text("SELECT COUNT(*) FROM employees WHERE company_id = :cid"),
            {"cid": company_id}
        )
        total_employees = emp_row.scalar() or 0

        # 2. Submissions today
        sub_row = await db.execute(
            text("SELECT COUNT(*) FROM daily_submissions ds "
                 "JOIN employees e ON ds.employee_id = e.id "
                 "WHERE e.company_id = :cid "
                 "AND datetime(ds.submitted_at) >= :start AND datetime(ds.submitted_at) < :end"),
            {"cid": company_id, "start": today.start, "end": today.end}
        )
        submissions_today = sub_row.scalar() or 0

        # 3. Average mood today
        mood_row = await db.execute(
            text("SELECT AVG(ds.mood) FROM daily_submissions ds "
                 "JOIN employees e ON ds.employee_id = e.id "
                 "WHERE e.company_id = :cid "
                 "AND datetime(ds.submitted_at) >= :start AND datetime(ds.submitted_at) < :end"),
            {"cid": company_id, "start": today.start, "end": today.end}
        )
        avg_mood = mood_row.scalar() or 0.0

        # 4. Raise alerts based on thresholds
        missed_pct = (
            ((total_employees - submissions_today) / total_employees * 100)
            if total_employees > 0 else 0
        )

        if avg_mood > 0 and avg_mood < MORALE_ALERT_BELOW:
            await _persist_alert(
                db,
                "high",
                f"Average mood for today among {company_name} employees is below {MORALE_ALERT_BELOW}",
                company_id,
            )

        if missed_pct > MISSED_SUBMISSIONS_PCT_THRESHOLD:
            await _persist_alert(
                db,
                "medium",
                f"{int(missed_pct)}% of {company_name} employees have NOT submitted today",
                company_id,
            )

        # 5. Return all unresolved alerts for this company
        result = await db.execute(
            text("SELECT id, severity, message, resolved, created_at, resolved_at "
                 "FROM alerts WHERE resolved = 0 AND company_id = :cid "
                 "ORDER BY created_at DESC"),
            {"cid": company_id},
        )
        rows = result.fetchall()
        return [
            AlertItem(
                id=r[0],
                severity=r[1],
                message=r[2],
                resolved=bool(r[3]),
                created_at=datetime.fromisoformat(r[4]) if r[4] else utc_now(),
                resolved_at=datetime.fromisoformat(r[5]) if r[5] else None,
            )
            for r in rows
        ]
