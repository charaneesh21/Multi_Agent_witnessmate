"""backend/routers/employee.py
FastAPI router – Employee Portal API.

Endpoints
---------
POST /api/employee/register         CEO creates a new employee for their company
POST /api/employee/logout           Stateless logout (client drops token)
GET  /api/employee/me               Return authenticated employee's profile
GET  /api/employee/submission/today Check if already submitted today
POST /api/employee/submission       Submit daily status form
POST /api/employee/upload           Upload a file linked to today's submission
"""

import uuid
from datetime import datetime
from pathlib import Path

import bcrypt
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from agents.manager import ManagerAgent
from backend.auth import create_token, require_admin, require_employee
from backend.checkin_limit import count_checkin_try
from backend.clock import day_range, local_day, utc_now
from backend.database.connection import get_db
from backend.database.models import Employee
from backend.schemas.employee import (
    DailySubmissionRequest,
    EmployeeProfile,
    EmployeeRegisterRequest,
    EmployeeRegisterResponse,
    SubmissionResponse,
    SubmissionStatus,
    TokenResponse,
    UploadResponse,
)
from config.settings import get_settings
from governance.approvals import hold_for_approval
from governance.guardrails import redact_fields

router = APIRouter(prefix="/api/employee", tags=["employee"])

_settings = get_settings()
_manager = ManagerAgent()

_ALLOWED_EXT = {"pdf", "docx", "xlsx", "png", "jpg", "jpeg"}
_MAX_BYTES = 10 * 1024 * 1024  # 10 MB


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _hash(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()

def _verify(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode(), hashed.encode())

def _already_submitted() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="You have already submitted your daily check-in today.",
    )


# ---------------------------------------------------------------------------
# Employee Registration (CEO creates employees for their company)
# ---------------------------------------------------------------------------
@router.post("/register", response_model=EmployeeRegisterResponse, status_code=201)
async def register_employee(
    body: EmployeeRegisterRequest,
    payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """
    CEO registers a new employee under their company.
    Only a CEO token can call this endpoint.
    """
    company_id = int(payload["company_id"])

    # Check email not already taken
    existing = await db.execute(
        select(Employee).where(Employee.email == body.email)
    )
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An employee with this email already exists.",
        )

    emp = Employee(
        company_id=company_id,
        email=body.email,
        password_hash=_hash(body.password),
        name=body.name,
        department=body.department,
    )
    db.add(emp)
    await db.flush()
    await db.commit()

    return EmployeeRegisterResponse(
        id=emp.id,
        email=emp.email,
        name=emp.name,
        department=emp.department,
        message=f"Employee '{emp.name}' created successfully.",
    )


# ---------------------------------------------------------------------------
# Logout
# ---------------------------------------------------------------------------
@router.post("/logout")
async def logout(_payload: dict = Depends(require_employee)):
    return {"message": "Logged out successfully"}


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------
@router.get("/me", response_model=EmployeeProfile)
async def me(
    payload: dict = Depends(require_employee),
    db: AsyncSession = Depends(get_db),
):
    emp_id = int(payload["sub"])
    company_id = int(payload["company_id"])

    result = await db.execute(
        select(Employee).where(
            Employee.id == emp_id,
            Employee.company_id == company_id,   # security: scope to company
        )
    )
    emp = result.scalar_one_or_none()
    if emp is None:
        raise HTTPException(status_code=404, detail="Employee not found")

    return EmployeeProfile(
        id=emp.id,
        email=emp.email,
        name=emp.name,
        department=emp.department,
        company_id=emp.company_id,
    )


# ---------------------------------------------------------------------------
# Submission
# ---------------------------------------------------------------------------
@router.get("/submission/today", response_model=SubmissionStatus)
async def submission_today(
    payload: dict = Depends(require_employee),
    db: AsyncSession = Depends(get_db),
):
    emp_id = int(payload["sub"])
    today = day_range()

    row = (
        await db.execute(
            text(
                "SELECT id, submitted_at FROM daily_submissions "
                "WHERE employee_id = :eid AND datetime(submitted_at) >= :start AND datetime(submitted_at) < :end "
                "LIMIT 1"
            ),
            {"eid": emp_id, "start": today.start, "end": today.end},
        )
    ).fetchone()

    if row:
        submitted_at = (
            datetime.fromisoformat(row[1]) if isinstance(row[1], str) else row[1]
        )
        return SubmissionStatus(
            submitted_today=True,
            submission_id=row[0],
            submitted_at=submitted_at,
        )
    return SubmissionStatus(submitted_today=False)


@router.post("/submission", response_model=SubmissionResponse, status_code=201)
async def submit(
    body: DailySubmissionRequest,
    payload: dict = Depends(require_employee),
    db: AsyncSession = Depends(get_db),
):
    emp_id = int(payload["sub"])
    company_id = int(payload["company_id"])
    today = day_range()

    # Quick check first, so a second check-in doesn't use an AI call
    existing = (
        await db.execute(
            text(
                "SELECT id FROM daily_submissions "
                "WHERE employee_id = :eid AND datetime(submitted_at) >= :start AND datetime(submitted_at) < :end LIMIT 1"
            ),
            {"eid": emp_id, "start": today.start, "end": today.end},
        )
    ).fetchone()

    if existing:
        raise _already_submitted()

    employee = await db.get(Employee, emp_id)
    await count_checkin_try(db, emp_id)

    # Remove emails/phones/SSNs once, so the agents AND the database get clean text
    clean = redact_fields(body.model_dump())

    # Watchdog inspection via Manager (fast, inline)
    result = await _manager.handle_employee_submission(
        clean,
        company_id=company_id,
        employee_name=(employee and employee.name) or f"employee number {emp_id}",
    )

    if not result.accepted:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=result.message
        )

    # Persist the submission. If another one was saved while the AI was reading
    # this one, the database refuses it (uq_one_checkin_per_day).
    now = utc_now()
    insert = await db.execute(
        text(
            "INSERT INTO daily_submissions "
            "(employee_id, tasks_completed, blockers, next_day_plan, mood, submitted_at, work_day) "
            "VALUES (:eid, :tasks, :blockers, :plan, :mood, :now, :day) "
            "ON CONFLICT (employee_id, work_day) DO NOTHING"
        ),
        {
            "eid": emp_id,
            "tasks": clean["tasks_completed"],
            "blockers": clean["blockers"],
            "plan": clean["next_day_plan"],
            "mood": clean["mood"],
            "now": now.isoformat(),
            "day": local_day(now).isoformat(),
        },
    )
    if insert.rowcount == 0:
        raise _already_submitted()
    if result.hold_reason:
        hold_for_approval(db, company_id, insert.lastrowid, result.hold_reason)
    await db.commit()

    return SubmissionResponse(
        submission_id=insert.lastrowid,
        message=result.message,
        flagged=result.hold_reason is not None,
    )


# ---------------------------------------------------------------------------
# File upload
# ---------------------------------------------------------------------------
@router.post("/upload", response_model=UploadResponse, status_code=201)
async def upload_file(
    file: UploadFile = File(...),
    payload: dict = Depends(require_employee),
    db: AsyncSession = Depends(get_db),
):
    suffix = Path(file.filename or "").suffix.lstrip(".").lower()
    if suffix not in _ALLOWED_EXT:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File type '.{suffix}' is not allowed.",
        )

    # Check for today's submission BEFORE writing to disk, so a rejected upload
    # leaves no file behind.
    emp_id = int(payload["sub"])
    today = day_range()
    sub_row = (
        await db.execute(
            text(
                "SELECT id FROM daily_submissions "
                "WHERE employee_id = :eid AND datetime(submitted_at) >= :start AND datetime(submitted_at) < :end LIMIT 1"
            ),
            {"eid": emp_id, "start": today.start, "end": today.end},
        )
    ).fetchone()
    if sub_row is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Please submit your daily check-in before uploading files.",
        )

    content = await file.read()
    if len(content) > _MAX_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="File exceeds the 10 MB size limit.",
        )

    upload_dir = Path(_settings.upload_dir)
    upload_dir.mkdir(parents=True, exist_ok=True)
    # Path(...).name drops any folders the client put in the filename
    stored_path = upload_dir / f"{uuid.uuid4().hex}_{Path(file.filename).name}"

    try:
        stored_path.write_bytes(content)
        res = await db.execute(
            text(
                "INSERT INTO uploaded_files "
                "(submission_id, original_name, stored_path, file_size_bytes, uploaded_at) "
                "VALUES (:sid, :name, :path, :size, :now)"
            ),
            {
                "sid": sub_row[0],
                "name": file.filename,
                "path": str(stored_path),
                "size": len(content),
                "now": utc_now().isoformat(),
            },
        )
        await db.commit()
    except Exception:
        stored_path.unlink(missing_ok=True)  # DB save failed: remove the file we just wrote
        raise

    return UploadResponse(
        file_id=res.lastrowid,
        original_name=file.filename,
        size_bytes=len(content),
    )
