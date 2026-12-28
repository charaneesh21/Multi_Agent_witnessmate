"""Starts BOTH apps as real, separate programs (with the fake AI) and runs one report."""

import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from backend.auth import create_token
from tests.fake_ai import NEWS_LINK

ROOT = Path(__file__).parent.parent


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def two_apps(tmp_path):
    ports = {"research": _free_port(), "main": _free_port()}
    env = {
        **os.environ,  # conftest already put test keys and secrets here
        "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/two.db",
        "RESEARCH_AGENT_URL": f"http://127.0.0.1:{ports['research']}",
        "OTEL_MODE": "console",  # prints every span, so we can read them back
        "PYTHONUNBUFFERED": "1",
    }
    programs, logs = {}, {}
    try:
        for name, port in ports.items():
            logs[name] = tmp_path / f"{name}.log"
            with open(logs[name], "w") as log:
                programs[name] = subprocess.Popen(
                    [sys.executable, "-W", "ignore", "-m", "tests.fake_ai", name, str(port)],
                    cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                )
        for name, path in (("research", "/.well-known/agent-card.json"), ("main", "/health")):
            _wait_for(f"http://127.0.0.1:{ports[name]}{path}", programs[name], logs[name])
        yield ports, programs, logs, tmp_path / "two.db"
    finally:
        for program in programs.values():
            program.terminate()
        for program in programs.values():
            program.wait(timeout=10)


def _wait_for(url: str, program, log: Path) -> None:
    for _ in range(300):
        if program.poll() is not None:
            break
        try:
            if httpx.get(url, trust_env=False).status_code == 200:
                return
        except httpx.TransportError:
            time.sleep(0.1)
    pytest.fail(f"did not start: {log.read_text()[-1500:]}")


def _spans(log: Path) -> list[dict]:
    """Read the JSON spans out of a program's printed output."""
    text, spans, decoder = log.read_text(), [], json.JSONDecoder()
    position = text.find("{\n")
    while position != -1:
        try:
            span, end = decoder.raw_decode(text, position)
            spans.append(span)
        except ValueError:
            end = position + 1
        position = text.find("{\n", end)
    return spans


def test_two_real_apps_make_one_report(two_apps):
    ports, programs, logs, database = two_apps
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO companies (id, name, industry, ceo_email, ceo_password_hash, created_at) "
            "VALUES (1, 'SECRETCOMPANY', 'Kites', 'c@example.com', 'x', '2026-01-01')"
        )
    token = create_token({"sub": "1", "role": "admin", "company_id": 1})

    def report() -> str:
        r = httpx.get(
            f"http://127.0.0.1:{ports['main']}/api/admin/report/daily",
            headers={"Authorization": f"Bearer {token}"}, timeout=30, trust_env=False,
        )
        assert r.status_code == 200, r.text
        return r.json()["content"]

    # The main app's own search finds nothing here, so this news came from the service
    assert report().endswith(f"## Market Intelligence\n- Market brief ({NEWS_LINK})")

    with sqlite3.connect(database) as db:
        rows = db.execute("SELECT agent, action FROM agent_audit_log").fetchall()
    assert ("manager", "a2a:research") in rows and ("research", "tool:web_search") in rows

    # Switch the service off for real: the report still works
    programs["research"].terminate()
    programs["research"].wait(timeout=10)
    assert report().endswith("Market research was unavailable today.")

    main, research = _spans(logs["main"]), _spans(logs["research"])
    first = next(s for s in main if s["name"] == "a2a research")
    assert len(research) == 4
    assert {s["context"]["trace_id"] for s in research} == {first["context"]["trace_id"]}
    assert {s["resource"]["attributes"]["service.name"] for s in research} == {
        "witnessmate-research"
    }
    service_output = logs["research"].read_text()
    for private in ("SECRETCOMPANY", "c@example.com", NEWS_LINK, "saas news"):
        assert private not in service_output
