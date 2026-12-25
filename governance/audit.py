"""governance/audit.py
Records that must survive even if the web request fails.

Normally one request = one database transaction, and an error undoes ("rolls
back") everything in it. The functions here open their OWN session and commit
immediately, so a later rollback cannot erase what they wrote.

SQLite allows one writer at a time: do not call these while the request's own
session has uncommitted writes, or they will wait for a lock and fail.
"""

from backend.database.connection import AuditSessionLocal
from backend.database.models import AgentAuditLog, Alert
from governance.guardrails import redact_text


async def _save_now(row: AgentAuditLog | Alert) -> None:
    async with AuditSessionLocal() as session:
        session.add(row)
        await session.commit()


async def record_decision(
    agent: str, action: str, decision: str, company_id: int, reason: str = ""
) -> None:
    """Add one row to agent_audit_log. Never pass prompt or submission text."""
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
    await _save_now(
        Alert(
            company_id=company_id,
            severity=severity,
            message=redact_text(message),
            resolved=False,
        )
    )
