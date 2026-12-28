"""governance/gateway.py
The single door to Groq, to agent tools and to agents in other apps.
Agents never call any of them directly.

LLM call:   policy check -> PII redaction -> call -> answer check -> audit row
Tool call:  policy check -> audit row -> run
Delegation: policy check -> send -> audit row
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from functools import lru_cache

from groq import AsyncGroq, BadRequestError, GroqError

from config.settings import get_settings
from governance.audit import record_decision
from governance.guardrails import redact_fields, redact_messages
from governance.policy import BLOCKED, PolicyBlocked, get_policy_engine
from governance.tracing import delegation_span, llm_span, tool_span

ToolHandlers = dict[str, Callable[..., Awaitable]]


class AIUnavailable(Exception):
    """Groq is down, rate-limited (429) or too slow.
    Carries only a short reason, never LLM text."""


class AIBadAnswer(AIUnavailable):
    """Groq is up, but this one answer is unusable: empty, cut off or malformed."""


class DelegationFailed(Exception):
    """An agent in another app is off, too slow, or gave an unusable answer.
    Carries only a short reason, never the answer's text."""


@lru_cache
def _get_client() -> AsyncGroq:
    return AsyncGroq(api_key=get_settings().groq_api_key)


async def governed_llm_call(
    agent: str,
    company_id: int | None,  # None = the Research service, which is not told
    *,
    model: str,
    messages: list[dict],
    max_tokens: int,
    tools: list[dict] | None = None,
    timeout: float = 90,
    **options,
):
    """Call Groq on behalf of an agent and return its reply message.

    max_tokens covers the model's hidden thinking AND its answer.
    timeout is the total wait in seconds, including the Groq library's retries.
    Raises PolicyBlocked if not permitted, AIUnavailable (or its subclass
    AIBadAnswer) if there is no usable answer.
    """
    action = f"llm:{model}"
    tool_names = [t["function"]["name"] for t in tools or []]
    decision = get_policy_engine().check_llm_call(agent, model, tool_names)

    with llm_span(agent, model, decision.outcome, company_id) as span:
        if decision.outcome == BLOCKED:
            await record_decision(agent, action, decision.outcome, company_id, decision.reason)
            raise PolicyBlocked(decision.reason)

        if tools:
            options["tools"] = tools
        effort = get_settings().groq_reasoning_effort
        if effort:
            options["reasoning_effort"] = effort
            options["include_reasoning"] = False  # never send us the thinking text

        failure = ""
        error_type = AIBadAnswer
        try:
            async with asyncio.timeout(timeout):
                response = await _get_client().chat.completions.create(
                    model=model,
                    messages=redact_messages(messages),
                    max_completion_tokens=max_tokens,
                    **options,
                )
            choice = response.choices[0]
            usage = getattr(response, "usage", None)
            span.set(
                {
                    "gen_ai.response.model": getattr(response, "model", None),
                    "gen_ai.response.finish_reasons": [choice.finish_reason],
                    "gen_ai.usage.input_tokens": getattr(usage, "prompt_tokens", None),
                    "gen_ai.usage.output_tokens": getattr(usage, "completion_tokens", None),
                }
            )
            if choice.finish_reason == "length":
                failure = "answer cut off"
            elif not choice.message.tool_calls and not (choice.message.content or "").strip():
                failure = "empty answer"
        except BadRequestError as exc:  # e.g. the model asked for a tool that does not exist
            failure = type(exc).__name__
        except (GroqError, TimeoutError) as exc:  # GroqError includes 429 rate limits
            failure = type(exc).__name__  # the name only: error text can quote the LLM
            error_type = AIUnavailable

        reason = f"call failed: {failure}" if failure else ""
        await record_decision(
            agent, action, decision.outcome, company_id, f"{decision.reason} {reason}".strip()
        )
        if failure:
            raise error_type(failure)
        return choice.message


async def governed_tool_call(
    agent: str, company_id: int | None, name: str, args: dict, handlers: ToolHandlers
):
    """Run one tool on behalf of an agent. Raises PolicyBlocked if not permitted."""
    decision = get_policy_engine().check_tool_call(agent, name)
    # The LLM chose this name, so only put it in a trace if it is a real tool.
    safe_name = name if name in handlers else "unknown"

    with tool_span(agent, safe_name, decision.outcome, company_id):
        await record_decision(agent, f"tool:{name}", decision.outcome, company_id, decision.reason)

        if decision.outcome == BLOCKED:
            raise PolicyBlocked(decision.reason)
        if name not in handlers:
            raise ValueError(f"unknown tool '{name}'")
        # Tool inputs can leave the building too (e.g. a web search), so redact them.
        return await handlers[name](**redact_fields(args))


async def governed_delegation(
    agent: str, company_id: int, target: str, send: Callable[[], Awaitable], timeout: float
):
    """Send work to an agent in another app and return what send() returns.

    Raises PolicyBlocked if not permitted, DelegationFailed if anything goes wrong.
    """
    decision = get_policy_engine().check_delegation(agent, target)

    with delegation_span(target, decision.outcome, company_id):
        failure = ""
        if decision.outcome != BLOCKED:
            try:
                async with asyncio.timeout(timeout):
                    result = await send()
            except DelegationFailed as exc:
                failure = str(exc)
            except Exception as exc:  # the name only: error text can quote the answer
                failure = type(exc).__name__

        reason = f"call failed: {failure}" if failure else ""
        await record_decision(
            agent,
            f"a2a:{target}",
            decision.outcome,
            company_id,
            f"{decision.reason} {reason}".strip(),
        )
        if decision.outcome == BLOCKED:
            raise PolicyBlocked(decision.reason)
        if failure:
            raise DelegationFailed(failure)
        return result


async def run_tool_calls(
    agent: str, company_id: int | None, msg, handlers: ToolHandlers
) -> list[dict]:
    """Run every tool the LLM asked for and return the chat messages to append.

    A blocked or failing tool becomes an error message the LLM can read, so one
    bad tool call does not crash the whole report.
    """
    new_messages: list[dict] = [
        {
            "role": "assistant",
            "content": msg.content,
            "tool_calls": [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                }
                for tc in msg.tool_calls
            ],
        }
    ]
    for tc in msg.tool_calls:
        try:
            args = json.loads(tc.function.arguments or "{}") or {}
            result = await governed_tool_call(
                agent, company_id, tc.function.name, args, handlers
            )
        except PolicyBlocked as exc:
            result = {"error": f"Blocked by policy: {exc}"}
        except (ValueError, TypeError, AttributeError, KeyError) as exc:  # bad arguments
            result = {"error": str(exc)}
        new_messages.append(
            {"role": "tool", "tool_call_id": tc.id, "content": json.dumps(result)}
        )
    return new_messages
