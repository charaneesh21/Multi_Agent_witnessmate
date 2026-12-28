"""A fake Groq for tests. It costs nothing and always gives the same answers.

It can also start either app for real, as a separate program using the fake AI:
    python -m tests.fake_ai main 8000
    python -m tests.fake_ai research 9001
test_two_apps.py does this with a temporary database. Started by hand, the main
app uses the database named in your .env, so set DATABASE_URL to a copy first.
"""

import json
import sys
import uuid
from types import SimpleNamespace

from config.settings import get_settings

NEWS_LINK = "https://news.example.com/kites"


def tool_call(name: str, args: dict | None = None):
    """Build a fake 'please run this tool' request from the LLM."""
    return SimpleNamespace(
        id=uuid.uuid4().hex,
        function=SimpleNamespace(name=name, arguments=json.dumps(args or {})),
    )


class FakeGroq:
    """Stands in for AsyncGroq. Records every request in .calls."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.verdict = {"action": "pass", "reason": "ok", "urgency_score": 0.0}
        self.analyst_tool_calls = [tool_call("get_blocker_texts")]
        self.blocker_themes = ["waiting on design"]
        self.error: Exception | None = None
        self.finish_reason = "stop"
        self.empty = False
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **request):
        self.calls.append(json.loads(json.dumps(request)))  # snapshot
        if self.error:
            raise self.error
        content, tool_calls = self._reply(request)
        if self.empty:
            content, tool_calls = "", None
        message = SimpleNamespace(content=content, tool_calls=tool_calls)
        choice = SimpleNamespace(message=message, finish_reason=self.finish_reason)
        usage = SimpleNamespace(prompt_tokens=11, completion_tokens=7)
        return SimpleNamespace(choices=[choice], usage=usage, model=request["model"])

    def _reply(self, request):
        tools = [t["function"]["name"] for t in request.get("tools", [])]
        already_used_a_tool = any(m["role"] == "tool" for m in request["messages"])
        if request["model"] == get_settings().groq_fast_model:
            return json.dumps(self.verdict), None
        if "get_blocker_texts" in tools:  # Analyst, collecting data
            return None, self.analyst_tool_calls
        if "response_format" in request:  # Analyst, final answer
            return json.dumps(
                {"blocker_themes": self.blocker_themes}
            ), None
        if "web_search" in tools:
            if not already_used_a_tool:
                return None, [tool_call("web_search", {"query": "saas news"})]
            return "- Market brief [S1]\n- No source here", None
        return "## Report", None

    @property
    def everything_sent(self) -> str:
        return json.dumps(self.calls)


def _start(which: str, port: int) -> None:
    import uvicorn

    from agents import research_agent
    from governance import gateway

    fake = FakeGroq()
    gateway._get_client = lambda: fake

    if which == "research":
        from research_service.app import HOST, create_app

        research_agent._web_search_impl = lambda query: [{"title": "Kites", "url": NEWS_LINK}]
        app = create_app(port)
    else:
        from backend.main import app

        HOST = "127.0.0.1"
        # Here a search finds nothing, so any news must have come from the service
        research_agent._web_search_impl = lambda query: []
    uvicorn.run(app, host=HOST, port=port)


if __name__ == "__main__":
    _start(sys.argv[1], int(sys.argv[2]))
