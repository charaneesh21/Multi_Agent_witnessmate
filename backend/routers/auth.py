"""backend/routers/auth.py
Unified authentication router.

Endpoints
---------
POST /api/auth/register     Company signup (creates company + CEO account, needs the signup code)
POST /api/auth/login/ceo    Admin login
POST /api/auth/login/employee  Employee login
POST /api/auth/invite       Check an invite link
POST /api/auth/register/employee  Employee signup (needs an invite link)
"""

import secrets

import bcrypt
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.auth import create_token
from backend.database.connection import get_db
from backend.database.models import Company, Employee
from backend.invites import check_invite, use_invite
from backend.login_limiter import check_login_rate
from backend.schemas.auth import (
    CompanyRegisterRequest,
    EmployeeSelfRegisterRequest,
    CompanyRegisterResponse,
    InviteCheckRequest,
    LoginRequest,
    TokenResponse,
)
from config.settings import get_settings

router = APIRouter(prefix="/api/auth", tags=["auth"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _hash(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def _verify(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode(), hashed.encode())


def _check_signup_code(code: str) -> None:
    expected = get_settings().company_signup_code
    if not expected:
        problem = "Company signup is closed."
    # compare_digest takes the same time however wrong the code is
    elif not secrets.compare_digest(code.strip().encode(), expected.encode()):
        problem = "The signup code is missing or wrong. Ask the person who runs this site for it."
    else:
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=problem)


# ---------------------------------------------------------------------------
# Company signup (needs COMPANY_SIGNUP_CODE)
# ---------------------------------------------------------------------------
@router.post("/register", response_model=CompanyRegisterResponse, status_code=201)
async def register_company(
    body: CompanyRegisterRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Creates a Company row + CEO account in one step, for anyone with the signup code.
    """
    _check_signup_code(body.signup_code)

    # Check if CEO email already exists
    existing = await db.execute(
        select(Company).where(Company.ceo_email == body.ceo_email)
    )
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A company with this CEO email already exists.",
        )

    # Create company
    company = Company(
        name=body.company_name,
        industry=body.industry,
        ceo_email=body.ceo_email,
        ceo_password_hash=_hash(body.ceo_password),
    )
    db.add(company)
    await db.flush()  # get company.id

    await db.commit()

    return CompanyRegisterResponse(
        company_id=company.id,
        company_name=company.name,
        ceo_email=company.ceo_email,
        message=f"Welcome to the platform! Your company '{company.name}' has been created.",
    )


# ---------------------------------------------------------------------------
# Admin login
# ---------------------------------------------------------------------------
@router.post("/login/ceo", response_model=TokenResponse)
async def ceo_login(
    body: LoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    check_login_rate(request, body.email)
    result = await db.execute(
        select(Company).where(Company.ceo_email == body.email)
    )
    company = result.scalar_one_or_none()

    if company is None or not _verify(body.password, company.ceo_password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid CEO credentials.",
        )

    token = create_token({
        "sub": str(company.id),
        "role": "admin",
        "company_id": company.id,
        "company_name": company.name,
    })
    return TokenResponse(access_token=token)


# ---------------------------------------------------------------------------
# Employee login
# ---------------------------------------------------------------------------
@router.post("/login/employee", response_model=TokenResponse)
async def employee_login(
    body: LoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    check_login_rate(request, body.email)
    result = await db.execute(
        select(Employee).where(Employee.email == body.email)
    )
    emp = result.scalar_one_or_none()

    if emp is None or not _verify(body.password, emp.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    token = create_token({
        "sub": str(emp.id),
        "role": "employee",
        "company_id": emp.company_id,
    })
    return TokenResponse(access_token=token)


# ---------------------------------------------------------------------------
# Employee self-registration (invite only)
# ---------------------------------------------------------------------------
@router.post("/invite")
async def look_at_invite(body: InviteCheckRequest, db: AsyncSession = Depends(get_db)):
    """Lets the signup page show the company name, or why the link doesn't work."""
    company = await check_invite(db, body.invite)
    return {"company": company.name}


@router.post("/register/employee", status_code=201)
async def register_employee_self(
    body: EmployeeSelfRegisterRequest,
    db: AsyncSession = Depends(get_db),
):
    """Create an employee in the company that made the invite link."""
    company = await use_invite(db, body.invite)

    # An error here undoes use_invite() too, so the link can be used again
    existing = await db.execute(select(Employee).where(Employee.email == body.email))
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An employee with this email already exists.",
        )
    db.add(
        Employee(
            name=body.name,
            email=body.email,
            password_hash=_hash(body.password),
            department=body.department,
            company_id=company.id,
        )
    )
    await db.commit()

    return {
        "message": f"Welcome! You've been registered under {company.name}.",
        "company": company.name,
        "email": body.email,
    }
