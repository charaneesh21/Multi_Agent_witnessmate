"""agents/research_client.py
The Manager's side of A2A: sends a task to the separate Research service.

Steps: read its Agent Card -> check the card -> send the task -> check the answer.

The answer is NOT trusted. Our own code re-applies the "no source = no news" rule
and adds the links itself. It cannot open each page to prove what it says.
"""

import ipaddress
from datetime import date
from typing import Literal
from urllib.parse import urlsplit

import httpx

import research_service  # noqa: F401  (first: turns off the A2A library's own tracing)
from a2a.client import A2ACardResolver, ClientCallContext, ClientConfig, ClientFactory
from a2a.client.auth import AuthInterceptor, CredentialService
from a2a.client.errors import A2AClientError
from a2a.helpers.proto_helpers import get_data_parts, new_data_message
from a2a.types import AgentCard, Role, SendMessageRequest, Task, TaskState
from a2a.utils.constants import PROTOCOL_VERSION_CURRENT
from pydantic import BaseModel, Field

from agents.research_agent import NO_NEWS, IntelligenceBrief, _keep_sourced_lines
from config.settings import get_settings
from governance.audit import record_decision
from governance.gateway import DelegationFailed, governed_delegation
from governance.guardrails import redact_text
from governance.tracing import trace_headers

SKILL_ID = "industry-news"
_THIS_COMPUTER = {"127.0.0.1", "localhost", "::1"}


# ---------------------------------------------------------------------------
# The shape an answer must have. Anything else is a bad answer.
# ---------------------------------------------------------------------------
class _Decision(BaseModel):
    action: str = Field(pattern=r"^(llm|tool):", max_length=255)
    decision: Literal["allowed", "blocked", "shadow"]
    reason: str = Field("", max_length=300)


class _Answer(BaseModel):
    brief: str = Field("", max_length=10_000)
    sources: dict[str, str] = Field(default_factory=dict, max_length=100)  # "S1" -> link
    decisions: list[_Decision] = Field(min_length=1, max_length=100)


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------
def _local_port(url: str) -> int:
    """The port of an http address on this computer. Anything else is refused,
    because the secret token would be sent there."""
    parts = urlsplit(url)
    if parts.scheme != "http" or parts.hostname not in _THIS_COMPUTER:
        raise DelegationFailed("address is not on this computer")
    return parts.port or 80


def _check_card(card: AgentCard, service_url: str) -> None:
    """Only trust a card that offers our skill and points back to the same address."""
    if SKILL_ID not in [skill.id for skill in card.skills]:
        raise DelegationFailed("agent card does not offer industry news")
    if not card.supported_interfaces:
        raise DelegationFailed("agent card has no address")
    for interface in card.supported_interfaces:
        if _local_port(interface.url) != _local_port(service_url):
            raise DelegationFailed("agent card points to another address")
        if interface.protocol_version != PROTOCOL_VERSION_CURRENT:
            raise DelegationFailed("agent card has another A2A version")


def _is_web_address(url: str) -> bool:
    """A normal public link: not a script, a file or a machine on a private network."""
    if any(c.isspace() or c in "<>\"'`[]\\" for c in url) or len(url) > 2000:
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.scheme not in ("http", "https") or "." not in host or parts.username:
            return False
    except ValueError:
        return False
    try:
        ipaddress.ip_address(host)
        return False  # real news sites have names, not numbers
    except ValueError:
        return True


def _checked_news(answer: _Answer) -> str:
    if not answer.brief.strip():
        return NO_NEWS
    if not any(d.action == "tool:web_search" and d.decision != "blocked" for d in answer.decisions):
        raise DelegationFailed("news without a search")
    real = {name: url for name, url in answer.sources.items() if _is_web_address(url)}
    news = _keep_sourced_lines(answer.brief, real)
    if news == NO_NEWS:  # it sent lines, but not one had a real source
        raise DelegationFailed("news without a real source")
    return news


# ---------------------------------------------------------------------------
# Talking to the service
# ---------------------------------------------------------------------------
class _Token(CredentialService):
    """Gives the A2A library our token when the card asks for one."""

    async def get_credentials(self, security_scheme_name, context) -> str:
        return get_settings().research_agent_token


def _http_client(timeout: float) -> httpx.AsyncClient:
    # trust_env=False: never route the token through a proxy from the environment
    return httpx.AsyncClient(timeout=timeout, trust_env=False)


async def _send_task(industry: str, day: date) -> Task:
    settings = get_settings()
    url = settings.research_agent_url
    _local_port(url)
    async with _http_client(settings.research_agent_timeout) as http:
        try:
            card = await A2ACardResolver(http, url).get_agent_card()
            _check_card(card, url)
            client = ClientFactory(
                ClientConfig(streaming=False, httpx_client=http)
            ).create(card, interceptors=[AuthInterceptor(_Token())])
            message = new_data_message(
                {"industry": industry, "date": day.isoformat()},
                media_type="application/json",
                role=Role.ROLE_USER,
            )
            context = ClientCallContext(service_parameters=trace_headers())
            async for event in client.send_message(
                SendMessageRequest(message=message), context=context
            ):
                return event.task  # without streaming there is exactly one event
        except A2AClientError as exc:
            if isinstance(exc.__cause__, httpx.HTTPStatusError):
                status = exc.__cause__.response.status_code
                raise DelegationFailed(f"service answered HTTP {status}") from None
            raise
    raise DelegationFailed("no answer")


async def ask_research_service(company_id: int, industry: str, day: date) -> IntelligenceBrief:
    """Raises PolicyBlocked or DelegationFailed if there is no usable answer."""

    async def send() -> str:
        # company_id stays here: it is only used to label our own audit rows
        task = await _send_task(redact_text(industry), day)
        data = get_data_parts([p for artifact in task.artifacts for p in artifact.parts])
        if len(data) != 1:
            raise DelegationFailed("answer has the wrong shape")
        answer = _Answer.model_validate(data[0])
        for d in answer.decisions:
            await record_decision(
                "research", d.action, d.decision, company_id,
                f"reported by the Research service. {d.reason}".strip(),
            )
        if task.status.state != TaskState.TASK_STATE_COMPLETED:
            raise DelegationFailed("service could not finish")
        return _checked_news(answer)

    news = await governed_delegation(
        "manager", company_id, "research", send, timeout=get_settings().research_agent_timeout
    )
    return IntelligenceBrief(industry, news)
