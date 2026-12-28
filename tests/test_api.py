"""Tenant isolation, login rate limit and uploads, through the real HTTP routes."""

import httpx

from backend.main import app
from tests.conftest import PASSWORD, UPLOAD_DIR, fetch

CHECKIN = {"tasks_completed": "finished the thing", "next_day_plan": "start the next", "mood": 4}
PDF = {"file": ("notes.pdf", b"hello")}


async def test_company_b_cannot_read_company_a(client, companies, groq):
    groq.verdict = {"action": "block", "reason": "check this", "urgency_score": 0.5}
    await client.post("/api/employee/submission", json=CHECKIN, headers=companies.a.employee)
    report = (await client.get("/api/admin/report/daily", headers=companies.a.admin)).json()
    alerts = (await client.get("/api/admin/alerts", headers=companies.a.admin)).json()
    [alert] = [a for a in alerts if "check this" in a["message"]]
    report_url = f"/api/admin/reports/{report['report_id']}"

    # A can see its own data...
    assert (await client.get(report_url, headers=companies.a.admin)).status_code == 200
    # ...B cannot see or change any of it.
    b = companies.b.admin
    assert (await client.get(report_url, headers=b)).status_code == 404
    assert (await client.get("/api/admin/reports/history", headers=b)).json() == []
    assert (await client.get("/api/admin/alerts", headers=b)).json() == []
    resolve_url = f"/api/admin/alerts/{alert['id']}/resolve"
    assert (await client.patch(resolve_url, headers=b)).status_code == 404
    assert await fetch("SELECT id FROM alerts WHERE resolved = 1") == []


async def _login(client, email, password="wrong", **headers) -> int:
    r = await client.post(
        "/api/auth/login/ceo", json={"email": email, "password": password}, headers=headers
    )
    return r.status_code


async def test_login_limit_ignores_headers(client, companies):
    codes = [
        await _login(
            client,
            "ceo@a.com",
            Authorization=f"Bearer fake-{i}",
            **{"X-Forwarded-For": f"9.9.9.{i}", "User-Agent": f"agent-{i}"},
        )
        for i in range(7)
    ]
    assert codes == [401] * 5 + [429] * 2
    # Even the right password must wait, and changing letter case doesn't help.
    assert await _login(client, "ceo@a.com", PASSWORD) == 429
    assert await _login(client, "CEO@a.com") == 429
    # Another account is unaffected.
    assert await _login(client, "ceo@b.com", PASSWORD) == 200


async def test_auth_routes_have_an_overall_ip_limit(companies):
    """Trying many different emails from one IP is also capped (20 per minute)."""
    transport = httpx.ASGITransport(app=app, client=("10.0.0.99", 1))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        codes = [
            await _login(c, f"user{i}@x.com", Authorization=f"Bearer fake-{i}") for i in range(21)
        ]
    assert codes == [401] * 20 + [429]


async def test_upload_before_checkin_is_409_and_writes_nothing(client, companies):
    r = await client.post("/api/employee/upload", files=PDF, headers=companies.a.employee)
    assert r.status_code == 409
    assert "check-in" in r.json()["detail"]
    assert list(UPLOAD_DIR.glob("*")) == []


async def test_upload_after_checkin_works(client, companies):
    await client.post("/api/employee/submission", json=CHECKIN, headers=companies.a.employee)
    r = await client.post("/api/employee/upload", files=PDF, headers=companies.a.employee)
    assert r.status_code == 201
    assert len(list(UPLOAD_DIR.glob("*"))) == 1
    assert len(await fetch("SELECT * FROM uploaded_files")) == 1
