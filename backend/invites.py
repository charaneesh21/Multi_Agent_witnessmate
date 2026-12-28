"""backend/invites.py
Invite links for new employees.

The link holds a long random code. The database stores only the code's hash (a
one-way fingerprint), so reading the database does not reveal any working link.
"""

import hashlib
import secrets
from datetime import datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.clock import utc_now
from backend.database.models import Company, Invite

VALID_FOR = timedelta(days=7)


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


async def create_invite(db: AsyncSession, company_id: int) -> tuple[str, datetime]:
    """Returns the code (shown once, never stored) and when it expires."""
    code = secrets.token_urlsafe(32)
    expires_at = utc_now() + VALID_FOR
    db.add(Invite(company_id=company_id, code_hash=_hash(code), expires_at=expires_at))
    await db.commit()
    return code, expires_at


async def check_invite(db: AsyncSession, code: str) -> Company:
    """The company this code belongs to. Raises 403 with a clear reason if unusable."""
    invite = (
        await db.execute(select(Invite).where(Invite.code_hash == _hash(code)))
    ).scalar_one_or_none()
    if invite is None:
        problem = "This invite link is not valid."
    elif invite.used_at is not None:
        problem = "This invite link has already been used."
    elif invite.expires_at <= utc_now():
        problem = "This invite link has expired."
    else:
        return await db.get(Company, invite.company_id)
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN, detail=f"{problem} Ask your admin for a new one."
    )


async def use_invite(db: AsyncSession, code: str) -> Company:
    """Mark the invite as used. The caller commits, together with the new employee.

    Checking and marking happen in one UPDATE, so if two people use the same link
    at the same moment, only one of them gets in.
    """
    now = utc_now()
    company_id = (
        await db.execute(
            update(Invite)
            .where(
                Invite.code_hash == _hash(code), Invite.used_at.is_(None), Invite.expires_at > now
            )
            .values(used_at=now)
            .returning(Invite.company_id)
        )
    ).scalar_one_or_none()
    if company_id is None:
        await check_invite(db, code)  # raises the matching reason
        raise HTTPException(status_code=403, detail="This invite link is not valid.")
    return await db.get(Company, company_id)
