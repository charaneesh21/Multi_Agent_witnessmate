"""Tracing: right shape, no private text, and never able to break a request."""

import builtins

import pytest
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from config.settings import get_settings
from governance import tracing
from tests.conftest import GROQ_DOWN, tool_call

CHECKIN = {
    "tasks_completed": "TASKTEXT mailed bob@example.com",
    "blockers": "BLOCKERTEXT 555-123-4567",
    "next_day_plan": "PLANTEXT 123-45-6789",
    "mood": 3,
}
PRIVATE = ("TASKTEXT", "BLOCKERTEXT", "PLANTEXT", "bob@", "555-123", "123-45", "REDACTED",
           "REASONTEXT", "THEMETEXT", "Company a", "Emp a", "saas news")


@pytest.fixture
def spans():
    exporter = InMemorySpanExporter()
    tracing.use_processor(SimpleSpanProcessor(exporter))
    yield exporter.get_finished_spans
    tracing.shutdown_tracing()


def _tree(spans, parent=None) -> list:
    """Turn a flat list of spans into nested (name, children) pairs."""
    parent_id = parent.context.span_id if parent else None
    children = [s for s in spans if (s.parent.span_id if s.parent else None) == parent_id]
    children.sort(key=lambda s: s.start_time)
    return [(s.name, _tree(spans, s)) for s in children]


async def _checkin(client, companies):
    return await client.post(
        "/api/employee/submission", json=CHECKIN, headers=companies.a.employee
    )


async def _report(client, companies):
    return await client.get("/api/admin/report/daily", headers=companies.a.admin)


async def test_checkin_and_report_make_nested_spans_without_private_text(
    client, companies, groq, spans
):
    groq.verdict = {"action": "pass", "reason": "REASONTEXT", "urgency_score": 0}
    groq.blocker_themes = ["THEMETEXT"]
    groq.analyst_tool_calls = [tool_call("get_blocker_texts"), tool_call("TASKTEXT made up tool")]
    assert (await _checkin(client, companies)).status_code == 201
    assert (await _report(client, companies)).status_code == 200

    main = f"chat {get_settings().groq_main_model}"
    fast = f"chat {get_settings().groq_fast_model}"
    assert _tree(spans()) == [
        ("check_in", [("invoke_agent watchdog", [(fast, [])])]),
        (
            "daily_report",
            [
                (
                    "invoke_agent analyst",
                    [
                        (main, []),
                        ("execute_tool get_blocker_texts", []),
                        ("execute_tool unknown", []),
                        (main, []),
                    ],
                ),
                (
                    "invoke_agent research",
                    [(main, []), ("execute_tool web_search", []), (main, [])],
                ),
                ("invoke_agent watchdog", []),
                ("invoke_agent writer", [(main, [])]),
            ],
        ),
    ]
    assert len({s.context.trace_id for s in spans()}) == 2  # one trace each

    everything = "".join(s.to_json() for s in spans())
    for private in PRIVATE:
        assert private not in everything

    llm = next(s for s in spans() if s.name == fast)
    assert dict(llm.attributes) == {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": "groq",
        "gen_ai.agent.name": "watchdog",
        "gen_ai.request.model": get_settings().groq_fast_model,
        "gen_ai.response.model": get_settings().groq_fast_model,
        "gen_ai.response.finish_reasons": ("stop",),
        "gen_ai.usage.input_tokens": 11,
        "gen_ai.usage.output_tokens": 7,
        "app.policy.decision": "allowed",
        "app.company_id": companies.a.id,
    }
    assert llm.end_time > llm.start_time  # duration


async def test_errors_record_only_their_type(client, companies, groq, spans):
    groq.error = GROQ_DOWN
    assert (await _checkin(client, companies)).status_code == 201
    llm = next(s for s in spans() if s.name.startswith("chat"))
    assert llm.attributes["error.type"] == "AIUnavailable"
    assert llm.status.description is None and llm.events == ()


async def test_attributes_not_on_the_list_are_dropped(spans):
    with tracing.agent_span("writer", 1) as span:
        span.set({"gen_ai.input.messages": "secret prompt"})
    assert "secret prompt" not in spans()[0].to_json()


# ── Tracing failures ────────────────────────────────────────────────────────
class _Broken:
    """Every method and attribute access fails."""

    def __getattr__(self, name):
        raise RuntimeError("tracing is broken")


class _BrokenExporter(SpanExporter):
    def export(self, spans):
        raise RuntimeError("cannot send spans")


class _BrokenSpan:
    def get_tracer(self, name):
        class Tracer:
            def start_span(self, name):
                return _Broken()

        return Tracer()


@pytest.mark.parametrize("how", ["provider", "span", "exporter"])
async def test_app_works_when_tracing_fails(client, companies, monkeypatch, how):
    if how == "exporter":
        tracing.use_processor(SimpleSpanProcessor(_BrokenExporter()))
    else:
        broken = _Broken() if how == "provider" else _BrokenSpan()
        monkeypatch.setattr(tracing, "_provider", broken)
    try:
        assert (await _checkin(client, companies)).status_code == 201
        assert (await _report(client, companies)).status_code == 200
    finally:
        tracing._provider = None


async def test_app_starts_when_the_tracing_package_is_missing(client, companies, monkeypatch):
    real_import = builtins.__import__

    def no_otel(name, *args, **kwargs):
        if name.startswith("opentelemetry"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_otel)
    tracing.setup_tracing("otlp", "http://localhost:4318")
    assert (await _checkin(client, companies)).status_code == 201


async def test_otlp_with_nothing_listening_does_not_break_or_delay(client, companies):
    tracing.setup_tracing("otlp", "http://127.0.0.1:9")  # nothing runs on this port
    try:
        assert (await _checkin(client, companies)).status_code == 201
    finally:
        tracing.shutdown_tracing()


def test_tracing_is_off_by_default():
    assert type(get_settings()).model_fields["otel_mode"].default == "off"
    assert tracing._provider is None
