"""backend/schemas/auth.py
Pydantic v2 schemas for the unified auth router.
"""

from pydantic import BaseModel, ConfigDict, EmailStr, Field


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------
class CompanyRegisterRequest(BaseModel):
    company_name: str = Field(..., min_length=2, max_length=255)
    industry: str | None = None
    ceo_email: EmailStr
    ceo_password: str = Field(..., min_length=6)
    signup_code: str = ""  # a missing code gets the same clear 403 as a wrong one


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


# ---------------------------------------------------------------------------
# Response schemas
# ---------------------------------------------------------------------------
class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class CompanyRegisterResponse(BaseModel):
    company_id: int
    company_name: str
    ceo_email: str
    message: str


class InviteCheckRequest(BaseModel):
    invite: str = Field(..., min_length=1, max_length=200)


class EmployeeSelfRegisterRequest(BaseModel):
    # The invite alone decides the company, so any extra field is refused
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=2, max_length=255)
    email: EmailStr
    password: str = Field(..., min_length=6)
    department: str | None = None
    invite: str = Field(..., min_length=1, max_length=200)
