"""governance/audit.py
Records that must survive even if the web request fails.

Normally one request = one database transaction, and an error undoes ("rolls
back") everything in it. The functions here open their OWN session and commit
immediately, so a later rollback cannot erase what they wrote.

The Research service has no database. It uses collect_decisions() instead, and
the main app saves the collected decisions here when the answer comes back.

SQLite allows one writer at a time: do not call these while the request's own
session has uncommitted writes, or they will wait for a lock and fail.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from governance.guardrails import redact_text

# Set only while collect_decisions() is active. A ContextVar keeps requests that
# run at the same time apart.
_collected: ContextVar[list[dict] | None] = ContextVar("collected_decisions", default=None)


@contextmanager
def collect_decisions() -> Iterator[list[dict]]:
    """Put decisions in a list instead of the database."""
    decisions: list[dict] = []
    token = _collected.set(decisions)
    try:
        yield decisions
    finally:
        _collected.reset(token)


async def _save_now(row) -> None:
    # Imported here so the Research service never loads any database code
    from backend.database.connection import AuditSessionLocal

    async with AuditSessionLocal() as session:
        session.add(row)
        await session.commit()


async def record_decision(
    agent: str, action: str, decision: str, company_id: int | None, reason: str = ""
) -> None:
    """Add one row to agent_audit_log. Never pass prompt or submission text."""
    decisions = _collected.get()
    if decisions is not None:
        decisions.append(
            {"action": action[:255], "decision": decision, "reason": redact_text(reason)[:300]}
        )
        return

    from backend.database.models import AgentAuditLog

    await _save_now(
        AgentAuditLog(
            agent=agent,
            action=action[:255],
            decision=decision,
            reason=redact_text(reason) or None,
            company_id=company_id,
        )
    )


async def save_alert(company_id: int, severity: str, message: str) -> None:
    """Save an alert that must not be lost if the request is rejected."""
    from backend.database.models import Alert

    await _save_now(
        Alert(
            company_id=company_id,
            severity=severity,
            message=redact_text(message),
            resolved=False,
        )
    )
