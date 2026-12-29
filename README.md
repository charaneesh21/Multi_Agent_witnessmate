# WitnessMate

Employees write a short daily check-in, and AI agents turn the check-ins into one daily report for the company's admin.

**Guide and 2-minute video: [witnessmate.pro](https://witnessmate.pro)**

The app itself is not online right now. You can run it on your own computer with the steps below.

## How it works

```mermaid
flowchart TD
    E[Employee] -->|daily check-in| APP[Main app<br/>login, limits, private details removed]
    A[Admin] -->|asks for the daily report| APP
    APP --> M[Manager<br/>plain code, no AI]

    M -->|every check-in| W[Watchdog]
    W -->|pass| DB[(Database)]
    W -->|flag: text is held| H[Admin approves or rejects]
    H --> DB
    W -->|block| X[Not saved, admin gets an alert]

    M -->|daily report| AN[Analyst<br/>themes in blockers]
    M -->|daily report| R[Research<br/>industry news]
    M -->|daily report| WR[Writer<br/>summary and team highlights]
    DB --> AN
    DB --> WR
    AN --> WR
    WR --> REP[Daily report]
    R -->|news with sources| REP
    W -->|open alerts, listed by code| REP

    W & AN & R & WR -.->|every AI and tool call| G{{Rule gate and audit log}}
    G -.-> GROQ[Groq AI models]
```

- **Check-in:** the Watchdog reads it right away and answers pass, flag or block.
- **Daily report:** the admin clicks a button. All numbers come from database queries, not from AI. The alerts and news sections are added by code, so the Writer cannot change them.

## The five agents

| Agent | Job | Allowed to use | Model |
|---|---|---|---|
| **Manager** | Runs the other agents in the right order | May send work to the Research app | None, plain code |
| **Watchdog** | Checks each check-in. Plain code also raises alerts for low mood or many missing check-ins | No tools | `openai/gpt-oss-20b` |
| **Analyst** | Finds up to 3 themes in the blockers people reported | 4 read-only company data tools (today it only asks for the blocker texts) | `openai/gpt-oss-120b` |
| **Research** | Finds this week's news for the company's industry | Web search | `openai/gpt-oss-120b` |
| **Writer** | Writes the summary and team highlights | No tools | `openai/gpt-oss-120b` |

The models run on [Groq](https://groq.com). Their names are set in one place, `config/settings.py`.

## How it stays safe

- **Rule gate:** `governance/policy.yaml` lists which models and tools each agent may use. Anything not listed is blocked.
- **Private details removed:** emails, US-style phone numbers and US social security numbers in a check-in are replaced before it is saved or sent to the AI.
- **Audit log:** every AI call, tool call and decision is saved in the database, without the check-in text itself. A reason written by the AI can still quote a few words.
- **Human approval:** flagged check-ins count in the numbers, but their text stays out of the report until an admin approves it. The report says how many are waiting. If the AI is down, the check-in is saved and held the same way.
- **Company data kept apart:** the company comes from the login, and every query uses it.
- **Invite links:** employees need a link from their admin. It works once and expires after 7 days. Creating a company needs a secret signup code.
- **Limits:** 3 reports per company per day, 5 check-in tries per employee per day, 5 login tries per minute, and 20 requests per minute.
- **No source, no news:** a news line without a link from the search results is dropped.

## The Research agent

It is a small [LangGraph](https://github.com/langchain-ai/langgraph) graph:

```
think -> search -> think -> ... -> write -> check sources
```

It searches at most 3 rounds. The last step is plain code that drops every line without a source.

It can run in two ways, with the same graph:

1. **Inside the main app** (the default).
2. **As its own app** on port 9001. The Manager reads its Agent Card and sends the task over [A2A](https://a2a-protocol.org) 1.0, a standard way for agents to talk to each other.

As its own app, it gets only the industry and the date, never the company name or check-ins. It needs a secret token and only accepts calls from the same computer. The main app checks its answer again. If it is off, slow or wrong, the report still works and says "Market research was unavailable today."

## Test results

**Tests:** 251 automated tests pass. They use a fake AI, so they cost nothing. Four of them click through the pages in a real Chrome browser.

**Evals:** these use the real AI models on 20 made-up check-ins. Some are normal, some are risky, and some try to trick the AI.

| Run | Correct answers | Dangerous check-ins missed |
|---|---|---|
| 1 | 80% | 2 |
| 2 | 90% | 1 |
| 3 | 95% | 0 |
| 4 (December 28) | 95% | 0 |

**Read this with care:** I fixed things between the runs and tested on the same 20 check-ins each time. So this does not promise 95% on new ones. In run 3, one normal check-in was also held by mistake.

The evals also check 4 made-up daily reports. All 4 passed in run 1, and 3 of 4 ran and passed in run 2. None could run in run 3, because Groq's free daily limit was used up. In run 4, everything ran and all 4 passed.

Run 4 was done before the latest fixes to the report: code now writes the alerts section, and the report shows how many check-ins are waiting for approval. The report checks were updated to match, and have not been run with the real AI yet.

## How to run it

You need Python 3.11.

### 1. Set up

```bash
git clone https://github.com/charaneesh21/Multi_Agent_witnessmate.git
cd Multi_Agent_witnessmate
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
mkdir -p data
```

Now open `.env` and fill in:

- `GROQ_API_KEY`: a free key from [console.groq.com](https://console.groq.com). Not needed for the fake AI.
- `JWT_SECRET_KEY`, `COMPANY_SIGNUP_CODE` and `RESEARCH_AGENT_TOKEN`: a different random text for each. This command makes one:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

### 2. Start the main app

With the real AI:

```bash
uvicorn backend.main:app --port 8000
```

Or with the fake AI, to look around for free:

```bash
python -m tests.fake_ai main 8000
```

Then:

1. Create a company at http://localhost:8000/register/ with your signup code.
2. Sign in at http://localhost:8000/admin/ and click **Invite employee**.
3. Open the invite link to create an employee. Employees sign in at http://localhost:8000/employee/.

### 3. Start the Research app (optional)

In a second terminal, in the same folder:

```bash
source .venv/bin/activate
python -m research_service
```

Then start the main app like this instead:

```bash
RESEARCH_AGENT_URL=http://127.0.0.1:9001 uvicorn backend.main:app --port 8000
```

### 4. Run the tests

```bash
python -m pytest -q
```

The browser tests use Google Chrome. Without it, run `playwright install chromium` once, or they are skipped.

### 5. Run the evals

```bash
python -W ignore -m evals.run --show-reports
```

This uses real Groq calls: about 45 of your free daily calls, in 3 to 5 minutes. It works on a temporary copy of the database.

## Folder guide

| Folder or file | What is in it |
|---|---|
| `agents/` | The five agents, and the code that talks to the Research app |
| `backend/` | The main app: pages, logins, limits, invites and database |
| `config/` | All settings, and a template with the time zone and report sections |
| `evals/` | Made-up cases and scoring for the real AI models |
| `frontend/` | The web pages, in plain HTML, CSS and JavaScript |
| `governance/` | Rule gate, private detail removal, audit log, approvals and tracing |
| `research_service/` | The Research agent as its own app |
| `tests/` | Automated tests and the fake AI |
| `.env.example` | Every setting with a short explanation |
| `Dockerfile` | Builds the main app as a container |
| `requirements.txt` | Exact versions of all packages (`requirements-dev.txt` adds the test tools) |

## Known limits and what is next

**Known limits**

- Names, addresses and most phone numbers from outside the US are not removed. Employee names and check-in texts are sent to Groq to write the report.
- The app checks that news has a real link from the search, but does not open the page to confirm the story.
- Groq's free plan allows about 100 calls per model per day. That is about 14 to 16 reports in total, for all companies together.
- Login and request limits are kept in memory, so they reset when the app restarts.
- It uses SQLite and is made for one server.
- There is no password reset, and an unused invite link cannot be cancelled.
- Uploaded files are saved, but the agents do not read them.

**What is next**

- Test on new check-ins the agents have not been tuned on.
