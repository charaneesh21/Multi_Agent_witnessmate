"""Shared test setup: temp SQLite, a fake Groq, and two seeded companies."""

import json
import os
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

# Must run BEFORE importing the app, because settings are read at import time.
# These override .env, so tests never touch your real database, uploads or key.
_TMP = tempfile.TemporaryDirectory(prefix="witnessmate-tests-")
os.environ.update(
    GROQ_API_KEY="test-key-not-real",
    JWT_SECRET_KEY="test-secret-not-real-test-secret-not-real",
    APP_ENV="test",
    DATABASE_URL=f"sqlite+aiosqlite:///{_TMP.name}/test.db",
    UPLOAD_DIR=f"{_TMP.name}/uploads",
    CONFIG_TEMPLATE="tech_company.yaml",
    GOVERNANCE_MODE="enforce",
    GROQ_REASONING_EFFORT="low",
)

import bcrypt
import httpx
import pytest
from sqlalchemy import text

from agents import research_agent
from backend import login_limiter
from backend.auth import create_token
from backend.database.connection import AsyncSessionLocal, audit_engine, engine
from backend.database.models import Base, Company, Employee
from backend.main import app
from config.settings import get_settings
from governance import gateway
from governance.policy import get_policy_engine

PASSWORD = "correct-password"
UPLOAD_DIR = Path(os.environ["UPLOAD_DIR"])


def tool_call(name: str, args: dict | None = None):
    """Build a fake 'please run this tool' request from the LLM."""
    return SimpleNamespace(
        id=uuid.uuid4().hex,
        function=SimpleNamespace(name=name, arguments=json.dumps(args or {})),
    )


class FakeGroq:
    """Stands in for AsyncGroq. Records every request in .calls."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.verdict = {"action": "pass", "reason": "ok", "urgency_score": 0.0}
        self.analyst_tool_calls = [tool_call("get_blocker_texts")]
        self.blocker_themes = ["waiting on design"]
        self.error: Exception | None = None
        self.finish_reason = "stop"
        self.empty = False
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **request):
        self.calls.append(json.loads(json.dumps(request)))  # snapshot
        if self.error:
            raise self.error
        content, tool_calls = self._reply(request)
        if self.empty:
            content, tool_calls = "", None
        message = SimpleNamespace(content=content, tool_calls=tool_calls)
        choice = SimpleNamespace(message=message, finish_reason=self.finish_reason)
        return SimpleNamespace(choices=[choice])

    def _reply(self, request):
        tools = [t["function"]["name"] for t in request.get("tools", [])]
        already_used_a_tool = any(m["role"] == "tool" for m in request["messages"])
        if request["model"] == get_settings().groq_fast_model:
            return json.dumps(self.verdict), None
        if "get_blocker_texts" in tools:  # Analyst, collecting data
            return ("DONE", None) if already_used_a_tool else (None, self.analyst_tool_calls)
        if "response_format" in request:  # Analyst, final answer
            return json.dumps(
                {
                    "total_employees": 1,
                    "submissions_today": 1,
                    "missed_submissions": 0,
                    "average_morale": 3,
                    "blocker_themes": self.blocker_themes,
                }
            ), None
        if "web_search" in tools:
            if not already_used_a_tool:
                return None, [tool_call("web_search", {"query": "saas news"})]
            return "Market brief", None
        return "## Report", None

    @property
    def everything_sent(self) -> str:
        return json.dumps(self.calls)


@pytest.fixture(autouse=True)
async def fresh_state(monkeypatch):
    """Before every test: empty database, enforce mode, no real web searches."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(get_policy_engine(), "mode", "enforce")
    monkeypatch.setattr(
        research_agent, "_web_search_impl", lambda query, max_results=5: [{"title": "stub", "url": "http://x"}]
    )
    login_limiter._attempts.clear()
    for f in UPLOAD_DIR.glob("*"):
        f.unlink()
    yield
    await engine.dispose()
    await audit_engine.dispose()


@pytest.fixture(autouse=True)
def groq(monkeypatch) -> FakeGroq:
    fake = FakeGroq()
    monkeypatch.setattr(gateway, "_get_client", lambda: fake)
    return fake


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
async def companies():
    """Two companies, A and B, each with a CEO and one employee."""
    # rounds=4 keeps password hashing fast in tests
    pw = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()
    result = {}
    async with AsyncSessionLocal() as s:
        for key in ("a", "b"):
            company = Company(
                name=f"Company {key}", ceo_email=f"ceo@{key}.com", ceo_password_hash=pw
            )
            s.add(company)
            await s.flush()
            emp = Employee(
                company_id=company.id, email=f"emp@{key}.com", password_hash=pw, name=f"Emp {key}"
            )
            s.add(emp)
            await s.flush()
            result[key] = SimpleNamespace(
                id=company.id,
                employee_id=emp.id,
                admin=_auth(sub=company.id, role="admin", company_id=company.id),
                employee=_auth(sub=emp.id, role="employee", company_id=company.id),
            )
        await s.commit()
    return SimpleNamespace(**result)


def _auth(sub: int, **claims) -> dict:
    # "jti" makes each token unique, so tests never share a rate-limit bucket
    token = create_token({"sub": str(sub), "jti": uuid.uuid4().hex, **claims})
    return {"Authorization": f"Bearer {token}"}


async def fetch(sql: str, **params) -> list[dict]:
    """Read rows using a separate session (sees only committed data)."""
    async with AsyncSessionLocal() as s:
        return [dict(r) for r in (await s.execute(text(sql), params)).mappings()]


async def add_checkin(employee_id: int, blockers: str, day: str) -> None:
    async with AsyncSessionLocal() as s:
        await s.execute(
            text(
                "INSERT INTO daily_submissions "
                "(employee_id, tasks_completed, blockers, next_day_plan, mood, submitted_at) "
                "VALUES (:e, 'did some work', :b, 'do more work', 3, :t)"
            ),
            {"e": employee_id, "b": blockers, "t": f"{day}T12:00:00"},
        )
        await s.commit()
