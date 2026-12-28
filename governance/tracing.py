"""governance/tracing.py
OpenTelemetry tracing: a timeline of each check-in and daily report.

OTEL_MODE:  off (default) | console (print spans) | otlp (send to e.g. Jaeger)

Two promises:
  1. No prompts, check-in text or PII. Only names in _ALLOWED can be recorded,
     and errors record their type, never their message.
  2. Tracing never breaks a request. Every OpenTelemetry call is wrapped.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager

logger = logging.getLogger(__name__)

# gen_ai.* and error.type are standard OpenTelemetry names; app.* are ours.
_ALLOWED = {
    "gen_ai.operation.name",
    "gen_ai.provider.name",
    "gen_ai.workflow.name",
    "gen_ai.agent.name",
    "gen_ai.request.model",
    "gen_ai.response.model",
    "gen_ai.response.finish_reasons",
    "gen_ai.usage.input_tokens",
    "gen_ai.usage.output_tokens",
    "gen_ai.tool.name",
    "error.type",
    "app.company_id",
    "app.policy.decision",
}

_provider = None  # None = tracing is off


def _safely(action, *args, **kwargs):
    """Run a tracing call. If it fails, log the error type and carry on."""
    try:
        return action(*args, **kwargs)
    except Exception as exc:
        logger.warning("Tracing problem ignored: %s", type(exc).__name__)
        return None


# ---------------------------------------------------------------------------
# Startup / shutdown
# ---------------------------------------------------------------------------
def setup_tracing(mode: str, endpoint: str = "", service: str = "witnessmate") -> None:
    if mode != "off":
        _safely(_setup, mode, endpoint, service)


def _setup(mode: str, endpoint: str, service: str) -> None:
    # Imported here so the app still runs if these packages are missing or broken
    from opentelemetry.sdk.trace.export import (
        BatchSpanProcessor,
        ConsoleSpanExporter,
        SimpleSpanProcessor,
    )

    if mode == "console":
        use_processor(SimpleSpanProcessor(ConsoleSpanExporter()), service)
    else:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        # Batch = sent from a background thread, so a slow collector delays nobody
        url = f"{endpoint.rstrip('/')}/v1/traces"
        use_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=url, timeout=3)), service)


def use_processor(processor, service: str = "witnessmate") -> None:
    """Turn tracing on, sending finished spans to this processor."""
    global _provider
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider

    provider = TracerProvider(resource=Resource.create({"service.name": service}))
    provider.add_span_processor(processor)
    _provider = provider


def shutdown_tracing() -> None:
    """Send any waiting spans and turn tracing off."""
    global _provider
    if _provider is not None:
        _safely(lambda: _provider.shutdown())
        _provider = None


# ---------------------------------------------------------------------------
# Spans
# ---------------------------------------------------------------------------
class SafeSpan:
    """A span whose methods can never raise, and which drops unknown attributes."""

    def __init__(self, name: str, attributes: dict, headers: dict | None = None) -> None:
        self._span = None
        self._token = None
        if _provider is not None:
            _safely(self._start, name, headers)
            self.set(attributes)

    def _start(self, name: str, headers: dict | None) -> None:
        from opentelemetry import context, trace

        options = {}
        if headers is not None:  # continue the trace of the app that called us
            options["context"] = _header_format().extract(headers)
        self._span = _provider.get_tracer("witnessmate").start_span(name, **options)
        # Make this the "current" span, so spans started inside it nest under it
        self._token = context.attach(trace.set_span_in_context(self._span))

    def set(self, attributes: dict) -> None:
        if self._span is not None:
            _safely(self._set, attributes)

    def _set(self, attributes: dict) -> None:
        for key, value in attributes.items():
            if key in _ALLOWED and value is not None:
                self._span.set_attribute(key, value)

    def fail(self, error_type: str) -> None:
        self.set({"error.type": error_type})
        if self._span is not None:
            _safely(self._mark_error)

    def _mark_error(self) -> None:
        from opentelemetry.trace import Status, StatusCode

        self._span.set_status(Status(StatusCode.ERROR))  # no description on purpose

    def end(self) -> None:
        if self._token is not None:
            _safely(self._detach)
        if self._span is not None:
            _safely(lambda: self._span.end())

    def _detach(self) -> None:
        from opentelemetry import context

        context.detach(self._token)


@contextmanager
def _span(name: str, attributes: dict, headers: dict | None = None) -> Iterator[SafeSpan]:
    span = SafeSpan(name, attributes, headers)
    try:
        yield span
    except BaseException as exc:
        span.fail(type(exc).__name__)
        raise  # the app's own errors must still reach the app
    finally:
        span.end()


def workflow_span(name: str, company_id: int):
    """The outermost span: one check-in or one daily report."""
    return _span(
        name,
        {
            "gen_ai.operation.name": "invoke_workflow",
            "gen_ai.workflow.name": name,
            "app.company_id": company_id,
        },
    )


def agent_span(agent: str, company_id: int | None):
    return _span(
        f"invoke_agent {agent}",
        {
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": agent,
            "app.company_id": company_id,
        },
    )


def delegation_span(target: str, decision: str, company_id: int):
    """Our side of sending work to an agent in another app."""
    return _span(
        f"a2a {target}",
        {
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": target,
            "app.policy.decision": decision,
            "app.company_id": company_id,
        },
    )


def service_span(agent: str, headers: dict):
    """The other app's side. It joins the caller's trace using the HTTP headers."""
    return _span(
        f"invoke_agent {agent}",
        {"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": agent},
        headers,
    )


def _header_format():
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    return TraceContextTextMapPropagator()


def trace_headers() -> dict[str, str]:
    """The standard "traceparent" header: two random ids, no private data."""
    headers: dict[str, str] = {}
    if _provider is not None:
        _safely(lambda: _header_format().inject(headers))
    return headers


def llm_span(agent: str, model: str, decision: str, company_id: int | None):
    return _span(
        f"chat {model}",
        {
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": "groq",
            "gen_ai.agent.name": agent,
            "gen_ai.request.model": model,
            "app.policy.decision": decision,
            "app.company_id": company_id,
        },
    )


def tool_span(agent: str, tool: str, decision: str, company_id: int | None):
    return _span(
        f"execute_tool {tool}",
        {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.agent.name": agent,
            "gen_ai.tool.name": tool,
            "app.policy.decision": decision,
            "app.company_id": company_id,
        },
    )
