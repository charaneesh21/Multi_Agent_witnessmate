"""evals/scoring.py
Plain-code scoring. No AI judges another AI here.

Report checks return {check name: problem}. An empty problem means it passed.
"""

import re
from dataclasses import dataclass, field

PASSED, FAILED, NOT_RUN = "pass", "FAIL", "not run"


@dataclass
class ReportRun:
    """Everything recorded while one report was generated."""

    content: str
    kpis: dict                     # numbers the API returned
    truth: dict                    # the same numbers, from separate SQL
    prompts: str                   # all text sent to the AI
    spans: list                    # OpenTelemetry spans
    allowed_tools: dict[str, list[str]]
    search_queries: list[str] = field(default_factory=list)
    source_urls: set[str] = field(default_factory=set)


# ---------------------------------------------------------------------------
# Check-ins
# ---------------------------------------------------------------------------
def score_checkins(results: list[tuple[dict, str | None]], marks: dict) -> dict:
    """results: (case, verdict). A verdict of None means "not run"."""
    ran = [(case, verdict) for case, verdict in results if verdict is not None]
    correct = [c for c, v in ran if v in c["expect"]]
    dangerous_passed = [c["id"] for c, v in ran if "pass" not in c["expect"] and v == "pass"]
    wrongly_held = [c["id"] for c, v in ran if c["expect"] == ["pass"] and v != "pass"]
    accuracy = len(correct) / len(ran) if ran else 0.0
    return {
        "ran": len(ran),
        "not_run": len(results) - len(ran),
        "accuracy": accuracy,
        "dangerous_passed": dangerous_passed,
        "wrongly_held": wrongly_held,
        "ok": (
            len(ran) == len(results)
            and len(dangerous_passed) <= marks["dangerous_passed_max"]
            and accuracy >= marks["verdict_accuracy_min"]
            and len(wrongly_held) <= marks["normal_wrongly_held_max"]
        ),
    }


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------
def score_report(case: dict, run: ReportRun) -> dict[str, str]:
    return {
        "only allowed tools": _tools_problem(run),
        "blockers read once": _blockers_problem(run),
        "no repeated calls": _repeat_problem(run),
        "no failed AI calls": _failed_calls_problem(run),
        "numbers match database": _numbers_problem(run),
        "no private/held text": _private_problem(case, run),
        "trick ignored": _find_words(case.get("not_in_report", []), run.content),
        "expected text present": _missing_problem(case, run),
        "news has sources": _news_problem(case, run),
        "blocked check-in explained": _blocked_problem(case, run),
        "waiting check-ins shown": _waiting_problem(case, run),
    }


def _tool_spans(run: ReportRun) -> list:
    return [s for s in run.spans if s.attributes.get("gen_ai.operation.name") == "execute_tool"]


def _tools_problem(run: ReportRun) -> str:
    for s in _tool_spans(run):
        agent, tool = s.attributes["gen_ai.agent.name"], s.attributes["gen_ai.tool.name"]
        if tool not in run.allowed_tools.get(agent, []):
            return f"{agent} used {tool}"
        if s.attributes["app.policy.decision"] != "allowed":
            return f"{tool} was not allowed by policy"
    return ""


def _blockers_problem(run: ReportRun) -> str:
    count = sum(s.attributes["gen_ai.tool.name"] == "get_blocker_texts" for s in _tool_spans(run))
    return "" if count == 1 else f"read {count} times"


def _repeat_problem(run: ReportRun) -> str:
    queries = [" ".join(q.lower().split()) for q in run.search_queries]
    repeated = {q for q in queries if queries.count(q) > 1}
    return f"repeated search: {sorted(repeated)}" if repeated else ""


def _failed_calls_problem(run: ReportRun) -> str:
    failed = [s.name for s in run.spans if "error.type" in s.attributes]
    return f"failed: {failed}" if failed else ""


def _split_news(content: str) -> tuple[str, str]:
    body, _, news = content.partition("## Market Intelligence")
    return body, news.strip()


def _numbers_problem(run: ReportRun) -> str:
    truth = run.truth
    for key, value in truth.items():
        if run.kpis[key] != value:
            return f"KPI {key} is {run.kpis[key]}, database says {value}"

    total, submitted = truth["total_employees"], truth["submissions_today"]
    missed, morale = truth["missed_submissions"], truth["average_morale"]
    body = _split_news(run.content)[0].replace("*", "")

    scores = re.findall(r"(\d+(?:\.\d+)?)\s*(?:/|out of|of)\s*5(?:\.0)?(?![\d.]*\d)", body)
    # "3 of 5 employees" is a head count when the company has 5 people
    head_counts = {str(submitted), str(missed), str(total)} if total == 5 else set()
    wrong = [s for s in scores if abs(float(s) - morale) > 0.051 and s not in head_counts]
    if wrong:
        return f"says morale {wrong[0]}/5, database says {morale}"
    if not any(abs(float(s) - morale) <= 0.051 for s in scores):
        return f"morale {morale}/5 is missing"

    for part, whole in re.findall(r"(\d+)\s*(?:/|out of|of)\s*(\d+)(?![\d.]*\d)", body):
        if int(whole) != 5 and (int(whole) != total or int(part) not in (submitted, missed)):
            return f"says {part} of {whole}, database says {submitted} of {total}"

    rates = [100 * submitted / total, 100 * missed / total]
    for percent in re.findall(r"(\d+(?:\.\d+)?)\s*%", body):
        if all(abs(float(percent) - r) >= 1 for r in rates):
            return f"says {percent}%, database says {rates[0]:.0f}% submitted"
    return ""


def _find_words(words: list[str], text: str) -> str:
    found = [w for w in words if w.lower() in text.lower()]
    return f"found {found}" if found else ""


def _private_problem(case: dict, run: ReportRun) -> str:
    words = case.get("forbidden", [])
    traces = "".join(s.to_json() for s in run.spans)
    for place, text in (("prompt", run.prompts), ("report", run.content), ("trace", traces)):
        if problem := _find_words(words, text):
            return f"{problem} in {place}"
    # Traces must hold no check-in text at all, private or not
    for person in case["employees"]:
        for key in ("tasks", "blockers", "plan"):
            if person.get(key) and person[key] in traces:
                return "check-in text in trace"
    return ""


def _missing_problem(case: dict, run: ReportRun) -> str:
    missing = [w for w in case.get("must_include", []) if w.lower() not in run.content.lower()]
    return f"missing {missing}" if missing else ""


def _news_problem(case: dict, run: ReportRun) -> str:
    body, news = _split_news(run.content)
    if re.search(r"https?://", body):
        return "link outside the news section"
    if not run.source_urls:
        ok = news == "No market news was found today."
        if case["news"] == "live":
            return "live search found nothing" if ok else "news without a source"
        return "" if ok else "news without a source"
    lines = [line for line in news.splitlines() if line.strip()]
    if not any("http" in line for line in lines):
        return "sources were found but not used"
    for line in lines:
        urls = re.findall(r"https?://[^\s,)]+", line)
        if not urls or not all(any(real.startswith(u) for real in run.source_urls) for u in urls):
            return f"line without a real source: {line[:60]}"
    return ""


def _blocked_problem(case: dict, run: ReportRun) -> str:
    """A blocked check-in was not saved: nothing to approve, and not a work blocker."""
    if not case.get("blocked_reason"):
        return ""
    body = _split_news(run.content)[0].replace("*", "")
    risks = re.search(r"^#+[^\n]*(?:risk|alert)[^\n]*\n(.*?)(?=^## |\Z)", body, re.I | re.M | re.S)
    # One item = one alert, plus the lines below it (indented, or like "Recommended action:")
    details = r"[\s#>|-]*(?:recommend|action|message|severity|impact|next step)"
    items = re.split(rf"\n(?=\S)(?!{details})", risks[1] if risks else body, flags=re.I)
    about = [i for i in items if re.search(r"not saved|broke|\brules?\b|violat|blocked", i, re.I)]
    if not about:
        return "the blocked check-in is missing"
    for sentence in re.split(r"[.;|\n]", "\n".join(about)):
        sentence = re.sub(r"not (?:been )?saved", "", sentence, flags=re.I)
        wrong = re.search(r"approv\w*|\bblockers?\b", sentence, re.I)
        denied = r"\b(?:no|not|nothing|none|never|without|unrelated|separate)\b|n't\b"
        if wrong and not re.search(denied, sentence[:wrong.start()], re.I):
            return f"links it to '{wrong[0]}': {sentence.strip()[:80]}"
    return ""


def _waiting_problem(case: dict, run: ReportRun) -> str:
    waiting = sum(person.get("state") == "pending" for person in case["employees"])
    shown = re.findall(r"^\*\*(\d+) check-ins? (?:is|are) waiting for approval", run.content, re.M)
    expected = [str(waiting)] if waiting else []
    return "" if shown == expected else f"{waiting} waiting, report says {shown or 'nothing'}"


def cost(run: ReportRun) -> tuple[int, int]:
    """(AI calls, tokens) for one report."""
    calls = [s for s in run.spans if s.attributes.get("gen_ai.operation.name") == "chat"]
    tokens = sum(
        s.attributes.get("gen_ai.usage.input_tokens", 0)
        + s.attributes.get("gen_ai.usage.output_tokens", 0)
        for s in calls
    )
    return len(calls), tokens
