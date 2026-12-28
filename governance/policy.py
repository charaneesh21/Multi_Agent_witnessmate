"""governance/policy.py
Policy engine: decides whether an agent may make an LLM call, use a tool or
delegate work to an agent in another app.

It only decides. governance/gateway.py acts on the decision.
"""

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml

from config.settings import get_settings

ALLOWED = "allowed"
BLOCKED = "blocked"
SHADOW = "shadow"  # broke a rule, but let through because we are in shadow mode

_POLICY_FILE = Path(__file__).parent / "policy.yaml"


class PolicyBlocked(Exception):
    """Raised when enforce mode stops an agent action."""


@dataclass(frozen=True)
class Decision:
    outcome: str  # ALLOWED | BLOCKED | SHADOW
    reason: str = ""


class PolicyEngine:
    def __init__(self, agents: dict, mode: str) -> None:
        self._agents = agents
        self.mode = mode  # "enforce" | "shadow"

    def check_llm_call(self, agent: str, model: str, tools: list[str]) -> Decision:
        """May this agent call this model while offering it these tools?"""
        rules = self._agents.get(agent)
        if rules is None:
            return self._violation(f"agent '{agent}' is not in the policy")
        if model not in rules["models"]:
            return self._violation(f"model '{model}' is not allowed for '{agent}'")
        for tool in tools:
            if tool not in rules["tools"]:
                return self._violation(f"tool '{tool}' is not allowed for '{agent}'")
        return Decision(ALLOWED)

    def check_tool_call(self, agent: str, tool: str) -> Decision:
        """May this agent run this tool?"""
        rules = self._agents.get(agent)
        if rules is None:
            return self._violation(f"agent '{agent}' is not in the policy")
        if tool not in rules["tools"]:
            return self._violation(f"tool '{tool}' is not allowed for '{agent}'")
        return Decision(ALLOWED)

    def check_delegation(self, agent: str, target: str) -> Decision:
        """May this agent send work to that agent in another app?"""
        rules = self._agents.get(agent)
        if rules is None:
            return self._violation(f"agent '{agent}' is not in the policy")
        if target not in rules.get("delegate_to", []):
            return self._violation(f"'{agent}' may not delegate to '{target}'")
        return Decision(ALLOWED)

    def _violation(self, reason: str) -> Decision:
        return Decision(SHADOW if self.mode == "shadow" else BLOCKED, reason)


@lru_cache
def get_policy_engine() -> PolicyEngine:
    """Load policy.yaml once and reuse it (restart the app to pick up edits)."""
    with open(_POLICY_FILE, encoding="utf-8") as fh:
        agents = yaml.safe_load(fh)["agents"]
    settings = get_settings()
    real_names = {"main": settings.groq_main_model, "fast": settings.groq_fast_model}
    for rules in agents.values():
        rules["models"] = [real_names[m] for m in rules["models"]]
    return PolicyEngine(agents, mode=settings.governance_mode)
