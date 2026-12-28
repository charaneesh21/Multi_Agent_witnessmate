"""research_service/app.py
The Research agent as a separate app, speaking A2A (Agent2Agent) protocol 1.0.

  GET  /.well-known/agent-card.json   the Agent Card: public, holds no secrets
  POST /                              send a task: needs the secret token

It accepts exactly two things, the industry and the date, and has no database
code. Its audit decisions travel back with the answer for the main app to save.
"""

import asyncio
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import date

from a2a.helpers.proto_helpers import get_data_parts, new_data_part, new_task
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    HTTPAuthSecurityScheme,
    SecurityRequirement,
    SecurityScheme,
    StringList,
    TaskState,
)
from a2a.utils.constants import (
    AGENT_CARD_WELL_KNOWN_PATH,
    PROTOCOL_VERSION_CURRENT,
    TransportProtocol,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.applications import Starlette
from starlette.responses import JSONResponse

from agents.research_agent import run_research
from config.settings import get_settings
from governance.audit import collect_decisions
from governance.tracing import service_span, setup_tracing, shutdown_tracing

HOST = "127.0.0.1"  # this computer only, not the network
PORT = 9001
TIME_LIMIT = 60  # seconds; shorter than the main app's wait, so it still gets our decisions
MIN_TOKEN_LENGTH = 32
SKILL_ID = "industry-news"
JSON = "application/json"

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Agent Card: what this agent does and how to log in
# ---------------------------------------------------------------------------
def build_agent_card(port: int = PORT) -> AgentCard:
    return AgentCard(
        name="WitnessMate Research Agent",
        description="Finds this week's news for an industry. Every line has a source link.",
        version="1.0.0",
        supported_interfaces=[
            AgentInterface(
                url=f"http://{HOST}:{port}/",
                protocol_binding=TransportProtocol.JSONRPC.value,
                protocol_version=PROTOCOL_VERSION_CURRENT,
            )
        ],
        capabilities=AgentCapabilities(streaming=False, push_notifications=False),
        default_input_modes=[JSON],
        default_output_modes=[JSON],
        security_schemes={
            "token": SecurityScheme(
                http_auth_security_scheme=HTTPAuthSecurityScheme(
                    scheme="bearer", description="The shared RESEARCH_AGENT_TOKEN."
                )
            )
        },
        security_requirements=[SecurityRequirement(schemes={"token": StringList()})],
        skills=[
            AgentSkill(
                id=SKILL_ID,
                name="Industry news",
                description="Send an industry and a date, get back sourced news lines.",
                tags=["research", "news"],
                examples=['{"industry": "Logistics", "date": "2026-01-31"}'],
            )
        ],
    )


# ---------------------------------------------------------------------------
# Doing the work
# ---------------------------------------------------------------------------
class ResearchTask(BaseModel):
    """The only input accepted. Any extra field means the task is rejected."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    industry: str = Field(min_length=1, max_length=120)
    date: date


def _read_task(context: RequestContext) -> ResearchTask:
    parts = context.message.parts
    data = get_data_parts(parts)
    if len(parts) != 1 or len(data) != 1:
        raise ValueError("send exactly one JSON part")
    return ResearchTask.model_validate(data[0])


class ResearchExecutor(AgentExecutor):
    """The A2A library calls execute() once for each task."""

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        await event_queue.enqueue_event(
            new_task(context.task_id, context.context_id, TaskState.TASK_STATE_SUBMITTED)
        )
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        try:
            task = _read_task(context)
        except (ValidationError, ValueError):
            await updater.reject()
            return

        headers = context.call_context.state.get("headers", {})
        trace = {k: v for k, v in headers.items() if k == "traceparent"}
        answer: dict = {}
        with collect_decisions() as decisions:
            try:
                with service_span("research", trace):
                    async with asyncio.timeout(TIME_LIMIT):
                        found = await run_research(None, task.industry, task.date)
                answer = {"brief": found.brief, "sources": found.urls}
            except Exception as exc:  # type only: error text could quote the AI
                logger.warning("Research failed: %s", type(exc).__name__)

        # Sent even after a failure, so the audit log is complete
        await updater.add_artifact(
            [new_data_part({**answer, "decisions": decisions}, media_type=JSON)],
            name="research-result",
        )
        await (updater.complete() if answer else updater.failed())

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        await TaskUpdater(event_queue, context.task_id, context.context_id).cancel()


# ---------------------------------------------------------------------------
# Security: only this computer, and only with the token
# ---------------------------------------------------------------------------
class Guard:
    """Checks every request before the A2A library sees it."""

    def __init__(self, app, token: str) -> None:
        self._app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and (refusal := self._check(scope)):
            await refusal(scope, receive, send)
        else:
            await self._app(scope, receive, send)

    def _check(self, scope) -> JSONResponse | None:
        # Second lock on the door, in case someone starts it with --host 0.0.0.0
        if (scope.get("client") or ("",))[0] not in ("127.0.0.1", "::1"):
            return JSONResponse({"error": "This service is local only."}, status_code=403)
        if scope["path"] == AGENT_CARD_WELL_KNOWN_PATH:
            return None
        sent = dict(scope["headers"]).get(b"authorization", b"")
        # compare_digest takes the same time however wrong the token is
        if secrets.compare_digest(sent, self._expected):
            return None
        return JSONResponse(
            {"error": "Missing or wrong token."},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
@asynccontextmanager
async def _lifespan(_app: Starlette):
    settings = get_settings()
    setup_tracing(
        settings.otel_mode, settings.otel_exporter_otlp_endpoint, "witnessmate-research"
    )
    yield
    await asyncio.to_thread(shutdown_tracing)


def create_app(port: int = PORT) -> Starlette:
    token = get_settings().research_agent_token
    if len(token) < MIN_TOKEN_LENGTH:
        raise SystemExit(
            f"Set RESEARCH_AGENT_TOKEN in .env first (at least {MIN_TOKEN_LENGTH} characters)."
        )
    card = build_agent_card(port)
    handler = DefaultRequestHandler(
        agent_executor=ResearchExecutor(), task_store=InMemoryTaskStore(), agent_card=card
    )
    app = Starlette(
        routes=create_agent_card_routes(card) + create_jsonrpc_routes(handler, "/"),
        lifespan=_lifespan,
    )
    app.add_middleware(Guard, token=token)
    return app
