"""Safe to put online: invites, secrets, blocked websites, report limit, real visitor IP."""

import asyncio
import os
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from backend.main import app
from config.settings import Settings, get_settings
from tests.conftest import GROQ_DOWN, PASSWORD, fetch

ROOT = Path(__file__).parent.parent
PERSON = {"name": "New Person", "email": "new@a.com", "password": "long-enough"}


# ── 1. Invites ──────────────────────────────────────────────────────────────
async def _invite(client, admin) -> str:
    r = await client.post("/api/admin/invites", headers=admin)
    assert r.status_code == 201
    return r.json()["code"]


async def _signup(client, invite=None, **changes) -> httpx.Response:
    body = {**PERSON, **({"invite": invite} if invite else {}), **changes}
    return await client.post("/api/auth/register/employee", json=body)


async def _company_of(email="new@a.com") -> list[int]:
    return [r["company_id"] for r in
            await fetch("SELECT company_id FROM employees WHERE email = :e", e=email)]


async def test_invite_lets_one_person_join(client, companies):
    code = await _invite(client, companies.a.admin)
    r = await client.post("/api/auth/invite", json={"invite": code})
    assert r.json() == {"company": "Company a"}
    assert (await _signup(client, code)).status_code == 201
    assert await _company_of() == [companies.a.id]
    login = {"email": PERSON["email"], "password": PERSON["password"]}
    assert (await client.post("/api/auth/login/employee", json=login)).status_code == 200


async def test_used_invite_is_refused(client, companies):
    code = await _invite(client, companies.a.admin)
    await _signup(client, code)
    r = await _signup(client, code, email="second@a.com")
    assert r.status_code == 403 and "already been used" in r.json()["detail"]
    assert (await client.post("/api/auth/invite", json={"invite": code})).status_code == 403
    assert await _company_of("second@a.com") == []


async def test_two_people_at_once_cannot_share_an_invite(client, companies):
    code = await _invite(client, companies.a.admin)
    answers = await asyncio.gather(
        *[_signup(client, code, email=f"p{i}@a.com") for i in range(4)]
    )
    assert sorted(r.status_code for r in answers) == [201, 403, 403, 403]


async def test_invite_expires_after_seven_days(client, companies, set_time):
    set_time(2026, 3, 1, 12, 0)
    code = await _invite(client, companies.a.admin)
    set_time(2026, 3, 8, 12, 0)  # exactly 7 days later
    r = await _signup(client, code)
    assert r.status_code == 403 and "has expired" in r.json()["detail"]
    assert await _company_of() == []
    set_time(2026, 3, 8, 11, 59)  # one minute before that it still works
    assert (await _signup(client, code)).status_code == 201


async def test_an_invite_only_opens_its_own_company(client, companies):
    code = await _invite(client, companies.b.admin)
    for wrong in ({"company_id": companies.a.id}, {"admin_email": "ceo@a.com"}):
        assert (await _signup(client, code, **wrong)).status_code == 422
    # Asking for another company while creating the invite changes nothing either
    r = await client.post("/api/admin/invites", headers=companies.b.admin,
                          json={"company_id": companies.a.id})
    assert (await _signup(client, r.json()["code"])).status_code == 201
    assert await _company_of() == [companies.b.id]


async def test_ceo_email_is_no_longer_enough(client, companies):
    assert (await _signup(client, admin_email="ceo@a.com")).status_code == 422
    assert (await _signup(client, "made-up-code")).status_code == 403
    assert await _company_of() == []


async def test_only_admins_can_invite(client, companies):
    assert (await client.post("/api/admin/invites", headers=companies.a.employee)).status_code == 403
    assert (await client.post("/api/admin/invites")).status_code in (401, 403)


async def test_a_failed_signup_does_not_waste_the_invite(client, companies):
    code = await _invite(client, companies.a.admin)
    assert (await _signup(client, code, email="emp@a.com")).status_code == 409
    assert (await _signup(client, code)).status_code == 201


async def test_the_code_itself_is_not_in_the_database(client, companies):
    code = await _invite(client, companies.a.admin)
    assert len(code) >= 43 and code not in str(await fetch("SELECT * FROM invites"))


# ── 2. Secrets ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("name", ["JWT_SECRET_KEY", "COMPANY_SIGNUP_CODE"])
def test_app_refuses_to_start_with_a_short_secret(name):
    def start(secret: str):
        return subprocess.run(
            [sys.executable, "-W", "ignore", "-c", "import backend.main"], cwd=ROOT,
            env={**os.environ, name: secret}, capture_output=True, text=True,
        )

    short = "x7Q" * 10 + "z"  # 31 characters
    refused = start(short)
    assert refused.returncode != 0
    assert f"{name} must have at least 32 characters" in refused.stderr
    assert short not in refused.stderr
    assert start(short + "z").returncode == 0


def test_settings_errors_never_show_secrets(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY")
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None, jwt_secret_key="SHORTSECRET")
    assert "SHORTSECRET" not in str(error.value)


# ── 3. Other websites ───────────────────────────────────────────────────────
LISTED, OTHER = "https://partner.example.com", "https://evil.example.com"
LOGIN = {"email": "ceo@a.com", "password": PASSWORD}


@pytest.mark.parametrize(
    "origin, allowed",
    [
        ("http://test", True),  # the app's own pages ("test" is the server's name here)
        (LISTED, True),
        (None, True),           # not a browser on another website
        (OTHER, False),
        ("http://partner.example.com", False),  # http is not https
        ("https://partner.example.com.evil.com", False),
        ("http://test:9999", False),
        ("null", False),
    ],
)
async def test_which_websites_can_call_the_api(client, companies, origin, allowed):
    headers = {"Origin": origin} if origin else {}
    r = await client.post("/api/auth/login/ceo", json=LOGIN, headers=headers)
    assert r.status_code == (200 if allowed else 403)
    shared = r.headers.get("access-control-allow-origin")
    assert shared == (LISTED if origin == LISTED else None)


async def test_blocked_website_changes_nothing(client, companies):
    r = await client.post("/api/admin/invites", headers={**companies.a.admin, "Origin": OTHER})
    assert r.status_code == 403 and await fetch("SELECT * FROM invites") == []


async def test_preflight_question_from_the_browser(client):
    ask = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization"}
    url = "/api/admin/invites"
    assert (await client.options(url, headers={"Origin": LISTED, **ask})).status_code == 200
    assert (await client.options(url, headers={"Origin": OTHER, **ask})).status_code == 403


@pytest.mark.parametrize("bad", ["*", "example.com", "https://a.com/", "https://a.com/x", "null"])
def test_bad_website_settings_are_refused(bad):
    with pytest.raises(ValidationError, match="ALLOWED_ORIGINS"):
        Settings(allowed_origins=bad)


# ── 4. Daily report limit ───────────────────────────────────────────────────
async def _report(client, who) -> httpx.Response:
    return await client.get("/api/admin/report/daily", headers=who.admin)


async def test_report_limit_per_company_per_day(client, companies, groq, set_time):
    set_time(2026, 3, 2, 15, 0)
    for _ in range(3):
        assert (await _report(client, companies.a)).status_code == 200
    calls = len(groq.calls)
    r = await _report(client, companies.a)
    assert r.status_code == 429 and "today's limit of 3 reports" in r.json()["detail"]
    assert len(groq.calls) == calls  # no AI call was made
    assert (await _report(client, companies.b)).status_code == 200  # B has its own 3
    set_time(2026, 3, 3, 15, 0)
    assert (await _report(client, companies.a)).status_code == 200  # new day


async def test_clicking_quickly_does_not_beat_the_limit(client, companies):
    answers = await asyncio.gather(*[_report(client, companies.a) for _ in range(6)])
    assert sorted(r.status_code for r in answers) == [200] * 3 + [429] * 3


async def test_failed_reports(client, companies, groq):
    count = "SELECT id FROM report_runs"
    groq.error = GROQ_DOWN
    assert (await _report(client, companies.a)).status_code == 503
    assert await fetch(count) == []  # the AI was down: not your fault, so not counted
    groq.error, groq.empty = None, True
    assert (await _report(client, companies.a)).status_code == 503
    assert len(await fetch(count)) == 1  # the AI answered badly: calls were used


def test_defaults():
    defaults = {name: field.default for name, field in Settings.model_fields.items()}
    assert defaults["max_reports_per_day"] == 3
    assert defaults["max_checkin_tries_per_day"] == 5
    assert defaults["company_signup_code"] == ""  # company signup is closed
    assert defaults["allowed_origins"] == "" and defaults["trusted_proxies"] == ""


# ── Company signup code ─────────────────────────────────────────────────────
async def _new_company(client, **code) -> httpx.Response:
    body = {"company_name": "Boats", "ceo_email": "ceo@boats.com", "ceo_password": "long-enough"}
    return await client.post("/api/auth/register", json={**body, **code})


async def _boats() -> list[dict]:
    return await fetch("SELECT id FROM companies WHERE ceo_email = 'ceo@boats.com'")


async def test_company_signup_with_the_right_code(client):
    r = await _new_company(client, signup_code=get_settings().company_signup_code)
    assert r.status_code == 201 and len(await _boats()) == 1


@pytest.mark.parametrize(
    "code", [{}, {"signup_code": ""}, {"signup_code": "wrong"}, {"signup_code": "é" * 40}]
)
async def test_company_signup_with_a_missing_or_wrong_code(client, code):
    r = await _new_company(client, **code)
    assert r.status_code == 403 and "missing or wrong" in r.json()["detail"]
    assert await _boats() == []


@pytest.mark.parametrize("code", [{}, {"signup_code": ""}, {"signup_code": "anything"}])
async def test_company_signup_is_closed_without_the_setting(client, monkeypatch, code):
    monkeypatch.setattr(get_settings(), "company_signup_code", "")
    r = await _new_company(client, **code)
    assert r.status_code == 403 and r.json()["detail"] == "Company signup is closed."
    assert await _boats() == []


# ── Check-in tries ──────────────────────────────────────────────────────────
CHECKIN = {"tasks_completed": "finished the thing", "next_day_plan": "start the next", "mood": 4}
BLOCK = {"action": "block", "reason": "not ok", "urgency_score": 1.0}


async def _checkin(client, who) -> httpx.Response:
    return await client.post("/api/employee/submission", json=CHECKIN, headers=who.employee)


async def test_sixth_try_is_refused_without_an_ai_call(client, companies, groq, set_time):
    groq.verdict = BLOCK
    set_time(2026, 3, 2, 15, 0)
    assert [(await _checkin(client, companies.a)).status_code for _ in range(5)] == [400] * 5
    r = await _checkin(client, companies.a)
    assert r.status_code == 429 and "today's limit of 5 check-in tries" in r.json()["detail"]
    assert len(groq.calls) == 5
    assert (await _checkin(client, companies.b)).status_code == 400  # B still has tries

    # The day changes at midnight in New York (05:00 UTC), not at midnight UTC
    set_time(2026, 3, 3, 4, 59)
    assert (await _checkin(client, companies.a)).status_code == 429
    set_time(2026, 3, 3, 5, 0)
    groq.verdict = {"action": "pass", "reason": "ok", "urgency_score": 0.0}
    assert (await _checkin(client, companies.a)).status_code == 201


async def test_six_tries_at_once_do_not_beat_the_limit(client, companies, groq):
    groq.verdict = BLOCK
    answers = await asyncio.gather(*[_checkin(client, companies.a) for _ in range(6)])
    assert sorted(r.status_code for r in answers) == [400] * 5 + [429]
    assert len(groq.calls) == 5


async def test_last_try_is_still_saved_when_the_ai_is_down(client, companies, groq):
    groq.verdict = BLOCK
    for _ in range(4):
        await _checkin(client, companies.a)
    groq.error = GROQ_DOWN
    r = await _checkin(client, companies.a)
    assert r.status_code == 201 and r.json()["flagged"]
    assert len(await fetch("SELECT id FROM approvals WHERE status = 'pending'")) == 1
    assert (await _checkin(client, companies.a)).status_code == 409  # already checked in today


# ── 5. Real visitor IP behind Nginx ─────────────────────────────────────────
NGINX = "10.9.9.9"  # listed in TRUSTED_PROXIES by conftest


async def _logins(sender: str, forwarded: list[str]) -> list[int]:
    """Try to log in once per header, all sent from the same address."""
    transport = httpx.ASGITransport(app=app, client=(sender, 1))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        return [
            (await c.post("/api/auth/login/ceo", json={"email": "ceo@a.com", "password": "no"},
                          headers={"X-Forwarded-For": f})).status_code
            for f in forwarded
        ]


async def test_each_visitor_behind_nginx_has_their_own_limit(companies):
    assert await _logins(NGINX, ["198.51.100.1"] * 6) == [401] * 5 + [429]
    assert await _logins(NGINX, ["198.51.100.2"]) == [401]


async def test_visitor_cannot_fake_an_ip_through_nginx(companies):
    # Nginx adds the real IP at the END; everything before it came from the visitor
    faked = [f"8.8.8.{i}, 198.51.100.3" for i in range(6)]
    assert await _logins(NGINX, faked) == [401] * 5 + [429]


async def test_header_is_ignored_from_anyone_else(companies):
    faked = [f"8.8.4.{i}" for i in range(6)]
    assert await _logins("203.0.113.7", faked) == [401] * 5 + [429]


@pytest.mark.parametrize("bad", ["*", "nginx", "0.0.0.0/0"])
def test_bad_proxy_settings_are_refused(bad):
    with pytest.raises(ValidationError, match="TRUSTED_PROXIES"):
        Settings(trusted_proxies=bad)


# ── 7. Exact versions ───────────────────────────────────────────────────────
@pytest.mark.parametrize("name", ["requirements.txt", "requirements-dev.txt"])
def test_every_package_has_an_exact_version(name):
    lines = [l.split("#")[0].strip() for l in (ROOT / name).read_text().splitlines()]
    for line in filter(None, lines):
        assert line == "-r requirements.txt" or re.fullmatch(r"[\w.\-]+(\[\w[\w\-]*\])?==[\w.]+(; .+)?", line)
