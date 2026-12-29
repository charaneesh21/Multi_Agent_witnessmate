"""Opens the real pages in a real browser: signup, dashboard, uploads, another website.

Needs Google Chrome, or run once: playwright install chromium. Skipped without either.
"""

import http.server
import os
import sqlite3
import subprocess
import sys
import threading

import httpx
import pytest

from tests.test_two_apps import ROOT, _free_port, _wait_for

sync_api = pytest.importorskip("playwright.sync_api")
PATIENCE = 20_000  # milliseconds; a busy computer can be slow
sync_api.expect.set_options(timeout=PATIENCE)

EVIL_NAME = "<img src=x onerror=window.hacked=1>.pdf"
CEO = {"ceo_email": "ceo@kites.com", "ceo_password": "ceo-password"}


@pytest.fixture
def site(tmp_path):
    """The main app as a real program, with the fake AI and an empty database."""
    port = _free_port()
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/web.db",
           "UPLOAD_DIR": f"{tmp_path}/uploads", "ALLOWED_ORIGINS": "", "TRUSTED_PROXIES": ""}
    log = tmp_path / "app.log"
    with open(log, "w") as out:
        program = subprocess.Popen(
            [sys.executable, "-W", "ignore", "-m", "tests.fake_ai", "main", str(port)],
            cwd=ROOT, env=env, stdout=out, stderr=subprocess.STDOUT,
        )
    try:
        url = f"http://127.0.0.1:{port}"
        _wait_for(f"{url}/health", program, log)
        r = httpx.post(f"{url}/api/auth/register", trust_env=False,
                       json={"company_name": "Kites & <b>Co</b>", "industry": "Kites", **CEO,
                             "signup_code": os.environ["COMPANY_SIGNUP_CODE"]})
        assert r.status_code == 201
        yield url
    finally:
        program.terminate()
        program.wait(timeout=10)


@pytest.fixture
def browser():
    with sync_api.sync_playwright() as p:
        for options in ({"channel": "chrome"}, {}):
            try:
                browser = p.chromium.launch(**options)
                break
            except sync_api.Error:
                continue
        else:
            pytest.skip("no browser installed")
        yield browser
        browser.close()


def _new_page(browser, errors: list):
    page = browser.new_context().new_page()  # a new context = a different person
    page.set_default_timeout(PATIENCE)
    page.on("pageerror", lambda e: errors.append(str(e)))
    # Fonts come from Google: skip them, so the test needs no internet
    page.route("**/fonts.googleapis.com/**", lambda route: route.abort())
    return page


def _sign_in(page, url, email, password):
    page.goto(url)
    page.fill("input[type=email]", email)
    page.fill("input[type=password]", password)
    page.click("button[type=submit]")
    page.wait_for_url("**/dashboard.html")


def _fill_signup(page, email):
    page.fill("#name", "Kim Kite")
    page.fill("#email", email)
    page.fill("#password", "kim-password")
    page.select_option("#department", "Engineering")
    page.click("#register-btn")


def test_invite_signup_upload_and_report_limit(site, browser, tmp_path):
    expect, errors = sync_api.expect, []

    # The admin creates an invite link on the dashboard
    admin = _new_page(browser, errors)
    _sign_in(admin, f"{site}/admin/", CEO["ceo_email"], CEO["ceo_password"])
    expect(admin.locator("#invite-box")).to_be_hidden()
    admin.click("#invite-btn")
    expect(admin.locator("#invite-box")).to_be_visible()
    link = admin.input_value("#invite-link")
    assert link.startswith(f"{site}/employee/register/#invite=")
    admin.screenshot(path=tmp_path / "invite.png")

    # Without a link there is no form
    person = _new_page(browser, errors)
    person.goto(f"{site}/employee/register/")
    expect(person.locator("#alert")).to_contain_text("Ask your admin for an invite link")
    expect(person.locator("#signup-form")).to_be_hidden()

    # With the link: join, get sent to the login page, sign in
    person.goto(link)
    expect(person.locator("#subtitle")).to_have_text(
        "Create your account to join Kites & <b>Co</b>"  # shown as text, not as HTML
    )
    person.screenshot(path=tmp_path / "signup.png")
    _fill_signup(person, "kim@kites.com")
    expect(person.locator("#alert")).to_contain_text("Welcome!")
    person.wait_for_url(f"{site}/employee/")
    _sign_in(person, f"{site}/employee/", "kim@kites.com", "kim-password")

    # The same link does not work twice
    second = _new_page(browser, errors)
    second.goto(link)
    expect(second.locator("#alert")).to_contain_text("already been used")
    expect(second.locator("#signup-form")).to_be_hidden()

    # A file name with code in it is shown as plain text and never runs
    person.set_input_files(
        "#file-input", {"name": EVIL_NAME, "mimeType": "application/pdf", "buffer": b"x"}
    )
    expect(person.locator(".file-name")).to_have_text(EVIL_NAME)
    expect(person.locator(".file-name")).to_have_attribute("title", EVIL_NAME)
    expect(person.locator(".file-status")).to_contain_text("submit your daily check-in")
    assert person.locator(".file-item img").count() == 0
    assert person.evaluate("window.hacked") is None
    person.screenshot(path=tmp_path / "upload.png")

    # Three reports work, the fourth shows a clear message
    for number in (1, 2, 3):
        admin.click("#generate-btn")
        expect(admin.locator("#report-meta")).to_contain_text(f"Report #{number}")
        expect(admin.locator("#generate-btn")).to_be_enabled()
    admin.click("#generate-btn")
    expect(admin.locator("#report-panel")).to_contain_text("today's limit of 3 reports")
    admin.locator("#report").screenshot(path=tmp_path / "limit.png")
    # A new sign-in, because the app allows 20 requests a minute per login
    admin = _new_page(browser, errors)
    _sign_in(admin, f"{site}/admin/", CEO["ceo_email"], CEO["ceo_password"])
    expect(admin.locator("#team-tbody")).to_contain_text("Kim Kite")
    assert errors == []


def test_report_refreshes_alerts_and_percentages_agree(site, browser, tmp_path):
    expect, errors = sync_api.expect, []
    admin = _new_page(browser, errors)
    _sign_in(admin, f"{site}/admin/", CEO["ceo_email"], CEO["ceo_password"])

    # Two of three people have checked in (work_day only has to be filled in)
    with sqlite3.connect(tmp_path / "web.db") as db:
        for number in (101, 102, 103):
            db.execute("INSERT INTO employees (id, company_id, email, password_hash) "
                       "VALUES (?, 1, ?, 'x')", (number, f"{number}@kites.com"))
            if number == 103:
                continue
            db.execute("INSERT INTO daily_submissions (employee_id, mood, work_day) "
                       "VALUES (?, 4, 'today')", (number,))
    admin.click("#refresh-btn")
    expect(admin.locator("#kpi-sub-sub")).to_have_text("67% of team")
    expect(admin.locator("#kpi-miss-sub")).to_have_text("33% of headcount")
    expect(admin.locator("#alert-count-label")).to_have_text("All clear")

    # Making a report raises an alert: the list shows it without a page refresh
    admin.click("#generate-btn")
    expect(admin.locator("#alert-count-label")).to_have_text("1 unresolved")
    expect(admin.locator("#alerts-list")).to_contain_text("33% of")
    expect(admin.locator("#report-panel")).to_contain_text("33% of")
    expect(admin.locator("#report-panel h2", has_text="Risk & Alerts")).to_have_count(1)
    expect(admin.locator("#generate-btn")).to_be_enabled()
    admin.locator("#report").screenshot(path=tmp_path / "report.png")
    assert errors == []


def test_company_signup_needs_the_code(site, browser, tmp_path):
    expect, errors = sync_api.expect, []
    page = _new_page(browser, errors)
    page.goto(f"{site}/register/")
    page.fill("#company_name", "Paper Boats")
    page.select_option("#industry", "Other")
    page.fill("#ceo_email", "ceo@boats.com")
    page.fill("#ceo_password", "boats-password")
    page.click("#register-btn")
    expect(page.locator("#alert")).to_contain_text("All fields are required")
    page.fill("#signup_code", "wrong")
    page.click("#register-btn")
    expect(page.locator("#alert")).to_contain_text("signup code is missing or wrong")
    page.screenshot(path=tmp_path / "company.png", full_page=True)
    page.fill("#signup_code", os.environ["COMPANY_SIGNUP_CODE"])
    page.click("#register-btn")
    expect(page.locator("#alert")).to_contain_text("Company registered")
    page.wait_for_url(f"{site}/admin/")
    _sign_in(page, f"{site}/admin/", "ceo@boats.com", "boats-password")
    assert errors == []


def test_another_website_cannot_use_the_api(site, browser, tmp_path):
    class Page(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"another website")

        def log_message(self, *args):
            pass

    other = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=other.serve_forever, daemon=True).start()
    login = httpx.post(f"{site}/api/auth/login/ceo", trust_env=False,
                       json={"email": CEO["ceo_email"], "password": CEO["ceo_password"]})
    try:
        page = _new_page(browser, [])
        page.goto(f"http://127.0.0.1:{other.server_port}/")
        result = page.evaluate(
            """([url, token]) => fetch(url, {method: 'POST',
                 headers: {Authorization: 'Bearer ' + token}})
               .then(r => 'got ' + r.status, e => 'blocked')""",
            [f"{site}/api/admin/invites", login.json()["access_token"]],
        )
    finally:
        other.shutdown()
        other.server_close()
    assert result == "blocked"
    with sqlite3.connect(tmp_path / "web.db") as db:
        assert db.execute("SELECT COUNT(*) FROM invites").fetchone() == (0,)
