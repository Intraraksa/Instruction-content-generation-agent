# Workflow: Generate learning content from business documents

## Objective

Turn approved business documents into a course (objectives, lessons, quiz) that a named person has reviewed, with every claim traceable to a source passage.

## Required inputs

- One or more source documents: `.md`, `.txt`, `.docx` or text-based `.pdf`, up to 300,000 characters in total.
- The audience, in a few words (for example "Customer service associates").
- A reviewer name for each decision.
- For live runs: Claude credentials. For rehearsals: nothing (`--fake`).

**Only use fictional or public documents** until the organisation has approved sending its documents to an external API.

## Tools

| Tool | Job |
|---|---|
| `tools/documents.py` | Read files, split into sections, screen for sensitive data and prompt injection |
| `tools/claude_llm.py` / `tools/fake_llm.py` | Real and offline model backends |
| `tools/checks.py` | Verify quotes, numbers, links, banned phrases and quiz validity |
| `tools/export.py` | Review packets, Word course, quiz CSV, review report |
| `tools/audit.py` | Append-only audit log and content hashes |
| `workflows/compliance_rules.json` | Banned phrases, review rules, disclaimer (illustrative) |

The agent that sequences these is `agents/graph.py`. The diagram is `docs/workflow.mmd`.

## Steps

Run from the project folder with the project's Python (see `README.md`).

1. Start: `python -m agents.cli run <files> --audience "..."`. Add `--fake` to rehearse.
2. **Gate 1, objectives.** Read `objectives.md`. Check the objectives cover what staff must be able to do. Then approve, edit, revise or reject.
3. The workflow writes one module per objective, checks it, has Claude review it, and rewrites modules with serious findings (at most 2 automatic rounds).
4. **Gate 2, final draft.** Read `preview.md`, including the answer key and every open finding. Open the source for anything that looks surprising. Then approve, edit, revise or reject.
5. Collect the files from `output/<run_id>/` and upload to the LMS by hand.

`status <run_id>` always shows where a run is and the exact next commands.

## Reviewing

- To change content yourself: edit the `.json` file in the review folder, then run `edit`. Your text is checked again and is never rewritten automatically.
- To ask the model for changes: `revise --feedback "..."` (at gate 2 add `--module M2` or `--all`). Three rounds per gate.
- Record active review time with `--minutes` so the time saving can be measured.
- Approving with blocker findings needs `--override "reason"`; the reason is logged and appears in the report.

## Expected outputs

`course.docx`, `quiz.csv`, `review_report.docx`, `audit.jsonl` in `output/<run_id>/`. Nothing is written there before final approval.

## Edge cases

| Situation | What happens | What to do |
|---|---|---|
| Card or ID number found in a document | Run stops before any model call | Remove the data. Use `--allow-sensitive "reason"` only for a confirmed false alarm; the data is then sent |
| Scanned PDF, unsupported type, too large | Rejected before a run is created; nothing is truncated | Convert, or split into several courses |
| Instruction-like text or hidden content in a document | Flagged at gate 1 | Read the flagged passage and check the draft did not follow it |
| API error, refusal or cut-off reply | Run stops; nothing is retried | Read the message, fix the cause, run `resume <run_id>`. Finished modules are not repeated |
| Quote or number check fails twice | Goes to the reviewer as an open finding | Edit the module, or reject |
| Review JSON edited but not submitted | `approve` and `revise` refuse | Run `edit`, or undo the change |
| SQLite "database is locked" | Possible because the folder is synced by OneDrive | Set `LCG_STATE_DIR` to a folder outside OneDrive |

## Cost control

Live runs cost money. If a live run fails, find the cause and get the owner's go-ahead before running again. `status` shows token usage and estimated cost.

## Lessons learned

- The SDK's structured-output helper (`output_format=`) raises in the middle of the stream when a reply is cut off, which loses the stop reason and token usage. The schema is therefore passed through `output_config.format` and parsed after the stream ends.
- Running one module before the parallel ones is meant to let them reuse the cached source block. Not yet measured against the live API.
