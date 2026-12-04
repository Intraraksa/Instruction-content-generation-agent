# AI-powered learning content generation (proof of concept)

Turns business documents into training: learning objectives, lessons, quizzes, accuracy and compliance checks, two human approval gates, and Word + CSV files for the LMS. Built with LangGraph and Claude.

- Design answer: [docs/DESIGN.md](docs/DESIGN.md)
- Workflow diagram: [docs/workflow.mmd](docs/workflow.mmd)
- Operating procedure: [workflows/generate_learning_content.md](workflows/generate_learning_content.md)

> Use fictional or public documents only. Source text is sent to an external API, and this folder syncs to OneDrive.

## Setup (once)

The virtual environment lives outside OneDrive so it does not sync thousands of files.

```powershell
$venv = "$env:LOCALAPPDATA\venvs\ai-content"
uv venv $venv --python 3.12
uv pip install --python "$venv\Scripts\python.exe" -r requirements.txt
```

In VS Code, choose that interpreter with **Python: Select Interpreter**.

## Rehearse offline (free, no key)

```powershell
$py = "$env:LOCALAPPDATA\venvs\ai-content\Scripts\python.exe"
& $py -m agents.cli run samples\FICTIONAL_payment_hardship_policy.md --audience "Customer service associates" --fake
```

The output prints the run id and the next commands. Approve both gates:

```powershell
& $py -m agents.cli approve <run_id> --gate objectives --reviewer "Your Name" --minutes 5
& $py -m agents.cli approve <run_id> --gate final --reviewer "Your Name" --minutes 15
```

Files appear in `output\<run_id>\`. The offline model only copies sentences from the source, and everything it produces is watermarked as test output.

## Run with Claude (costs money)

1. Credentials, either:
   - `ant auth login` (browser sign-in to a Claude Console account; needs the `ant` CLI). If Claude Code warns that its own `/login` is expiring or ended, run `/login` first, or it may switch to this sign-in and bill your conversation to the Console organisation.
   - or add `ANTHROPIC_API_KEY=...` to `.env` (note that OneDrive syncs this file).
2. `& $py -m agents.cli check` confirms access at no cost.
3. Run as above without `--fake`.

## Commands

| Command | Effect |
|---|---|
| `check` | Confirm credentials and model |
| `run <files> --audience "..." [--fake]` | Start; stops at gate 1 |
| `status [run_id]` | List runs, or show gate, findings, next steps and usage |
| `approve <id> --gate objectives\|final --reviewer NAME` | Approve (`--override "reason"` if blockers remain) |
| `edit <id> --gate ... --reviewer NAME` | Submit your changes to the review JSON |
| `revise <id> --gate ... --reviewer NAME --feedback "..."` | Ask Claude for changes (gate 2: `--module M2` or `--all`) |
| `reject <id> --gate ... --reviewer NAME --reason "..."` | End the run; nothing is published |
| `resume <id>` | Continue after a failure |

## Settings (environment or `.env`)

| Variable | Default | Meaning |
|---|---|---|
| `LLM_MODEL` | `claude-opus-5-5` | Model for new runs |
| `LLM_EFFORT` | `high` | Reasoning effort |
| `LLM_FALLBACKS` | `default` | If the model declines a request, the API retries it on another model. `off` disables this |
| `LCG_STATE_DIR` | `.tmp` | Checkpoints and review files; move outside OneDrive if the database locks |
| `LCG_HOME` | project folder | Base for `.tmp`, `audit`, `output` |
| `LCG_FAKE_SCENARIO` | `ok` | Rehearse failures: `bad_quote_once`, `bad_quote_always`, `review_blocker_once`, `refusal`, `truncated` |

## Tests

```powershell
& $py -m pytest -q
```

No network and no cost: the workflow runs on the offline model, and the Claude wrapper runs against the real SDK with a simulated server.

## Layout

```
agents/      LangGraph workflow and command line
tools/       Deterministic code: documents, checks, export, audit, model backends
workflows/   Operating procedure and compliance rules
samples/     Fictional source document
docs/        Design answer and diagram
tests/       Offline tests
audit/ output/ .tmp/   Created at run time
```
