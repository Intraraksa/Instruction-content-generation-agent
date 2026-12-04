# AI-powered learning content generation: design and proof of concept

A design proposal for the business scenario "Toyota Financial Services wants to cut training development time by 50%". It is not an official Toyota or Toyota Financial Services document. Hours and costs below are assumptions until a pilot measures them.

## 1. Summary

**Recommendation:** an AI-assisted pipeline in which Claude drafts, code verifies, and people approve. It automates the slow first draft and the cross-checking against source documents, and keeps instructional designers accountable for what is published.

**Proof of concept status:** built and tested offline with a simulated model. It has not yet been run against the live Claude API, so quality, speed and cost are unmeasured.

## 2. The current process, redesigned

| Manual step today | New step | Claude | Code | Person |
|---|---|---|---|---|
| Review documents and policies | Read, split into sections, screen | | Parse, flag sensitive data and injected instructions | |
| Identify learning objectives | Draft 3 to 6 objectives with source quotes | Drafts | Verifies quotes | **Approves (gate 1)** |
| Develop training content | One module per objective | Writes | | |
| Create quizzes and assessments | Multiple-choice questions with rationale and source | Writes | Validates structure | |
| Review for accuracy and compliance | Automated checks, second AI pass, bounded rewrite | Reviews | Quotes, numbers, links, banned phrases | **Approves (gate 2)** |
| Publish to the LMS | Generate Word, quiz CSV, review report | | Exports | Uploads |

Gate 1 sits before any lesson is written, so a wrong direction costs one cheap step, not a whole course.

## 3. Workflow

```mermaid
flowchart TD
    DOCS[/"Business documents and policies"/] --> INGEST["Read, split and screen"]
    INGEST -- "sensitive data" --> CLOSE["Close: nothing published"]
    INGEST --> OBJ(["Claude drafts objectives"])
    OBJ --> CHK1["Check source quotes"] --> G1{{"Gate 1: designer reviews objectives"}}
    G1 -- "revise" --> OBJ
    G1 -- "edit" --> CHK1
    G1 -- "reject" --> CLOSE
    G1 -- "approve" --> WRITE(["Claude writes modules and quizzes in parallel"])
    WRITE --> CHK2["Code checks"] --> REV(["Claude reviews accuracy and compliance"])
    REV -- "serious findings, max 2 rounds" --> WRITE
    REV --> G2{{"Gate 2: designer reviews final draft"}}
    G2 -- "revise" --> WRITE
    G2 -- "edit" --> CHK2
    G2 -- "reject" --> CLOSE
    G2 -- "approve" --> PUB["Publish: Word, CSV, report, audit log"] --> LMS[("LMS")]
```

The detailed version is in [workflow.mmd](workflow.mmd).

## 4. How it is built

- **Orchestration:** LangGraph. Pauses at each gate are saved to disk, so a reviewer can return days later. After a failure, finished work is not repeated.
- **Separation of duties in code:** the project follows a workflows / agents / tools split. The model handles language and judgement; everything that can be exact (parsing, checking, exporting, logging) is ordinary code.
- **Model:** Claude Opus 5.5 through the official SDK, at high reasoning effort, configurable.
- **Structured output:** the model must return data in a fixed shape (objectives, sections, questions, findings), which code can verify.
- **Grounding:** each objective, section and question carries a verbatim quote from a numbered source section. Code confirms the quote exists. Whole documents are sent, so no retrieval step can silently leave something out. This limits input to about 300,000 characters per course.
- **Cost control:** the source documents are marked for prompt caching, and one module is written first so the parallel ones can reuse the cache.

## 5. Human review and governance

- Two gates. Approval is tied to a fingerprint of the exact content; changed content cannot be published on an old approval.
- Designers can approve, edit, ask for changes (3 rounds per gate) or reject.
- Automatic rewriting never touches a module the designer edited, unless the designer asks.
- Approving over a blocker finding requires a written reason.
- Every file hash, model call, check result and human decision goes into an append-only log.

## 6. Accuracy and compliance guardrails

| Layer | Catches |
|---|---|
| Quote verification (code) | Invented or altered source passages |
| Number, link and contact checks (code) | Figures, URLs, emails and phone numbers not in the source |
| Banned phrases (code, editable rules file) | Promises such as guaranteed approval |
| Quiz validation (code) | Duplicate options, missing rationale, uncovered objectives |
| AI review | Unsupported claims, wrong answer keys, rule breaches, tone |
| Designer | Everything that needs judgement |

**Limits.** A real quote does not prove the sentence written beside it follows from it. The AI reviewer is a second opinion from the same model, not an independent audit. The checks will sometimes raise false alarms. Subject-matter and compliance sign-off remain necessary.

## 7. Security and privacy

- Documents are screened for card and US social security numbers before any model call; contact details and confidentiality markings are flagged. These patterns are narrow and are not a data loss prevention system. National ID formats for other countries must be added.
- Source text is treated as data. The model has no tools and cannot take actions. Instruction-like and hidden text is flagged. This reduces prompt injection risk; it does not remove it.
- Spreadsheet cells are protected against formula injection.
- **Before real company documents are used:** data classification, vendor and legal review, confirmed data retention and training terms (including for any fallback model), and possibly access through a company-approved cloud platform.

## 8. Publishing and the LMS

The proof of concept produces `course.docx`, `quiz.csv` (one row per question, with answer, rationale and source), `review_report.docx` (traceability, findings, decisions, cost) and `audit.jsonl`. Someone uploads them by hand. The CSV columns are generic and will probably need mapping to the real LMS. Next options: SCORM or QTI packages, or the LMS's API.

## 9. Measuring the 50% target

Illustrative active hours for one course of 30 to 45 minutes. **These are assumptions, not Toyota data.**

| Stage | Manual | AI-assisted |
|---|---|---|
| Review documents | 6.0 | 2.0 |
| Identify objectives | 3.0 | 1.0 |
| Develop content | 16.0 | 6.0 |
| Quizzes and assessments | 5.0 | 2.0 |
| Accuracy and compliance review | 8.0 | 6.0 |
| Publish to LMS | 2.0 | 1.5 |
| **Total** | **40.0** | **18.5 (about 54% less)** |

The margin is thin. If compliance review stays at 8 hours, the total is 20.5 hours, a 49% saving, and the target is missed. Review time is therefore the figure to watch.

**How to measure it:**
1. Record a real baseline before the pilot.
2. Pilot 6 to 10 courses, matched for size and complexity.
3. Compare median active hours per stage. The `--minutes` option records gate time; editing time needs a simple log.
4. Track quality alongside: compliance defects, subject-expert accuracy score, share of generated text kept, revision rounds, learner assessment results, cost per course.
5. Success means at least 50% less active time with no worse defect rate.

## 10. Estimated model cost

Assumes about 15,000 source tokens, 5 modules and one automatic rewrite of 2 modules, at Claude Opus 5.5 prices. Not yet measured.

| Item | Tokens | USD |
|---|---|---|
| Input | 140,000 | 0.56 |
| Cache write | 15,000 | 0.08 |
| Cache read | 60,000 | 0.01 |
| Output, including reasoning | 75,000 | 1.50 |
| **Per course** | | **about 2.15** |

Plan on 1.50 to 4 USD per course, more for long documents or extra revision rounds. Reasoning volume is the main unknown. Model cost is small next to designer time.

## 11. What has been tested

Automated tests run with no network: the full workflow on a simulated model (both gates, rejection, edits, revision limits, failure and resume, publish protection, the command line across separate processes), and the Claude wrapper against the real SDK with a simulated server (request settings, refusal, cut-off reply, bad output, missing or rejected credentials).

**Not yet tested:** any live API call, content quality, prompt-cache savings, latency, real cost. Next step: one run on the fictional sample, then an evaluation set of real, approved documents with expert-scored outputs, repeated whenever prompts or models change.

## 12. Risks

| Risk | Mitigation |
|---|---|
| Plausible but wrong training content | Source quotes, code checks, AI review, two human gates |
| Confidential data leaves the company | Screening now; approvals and an approved platform before real data |
| Reviewers approve without reading | Mandatory override reasons, time recording, sampled defect audits |
| Prompt injection in a source document | No model tools, flags, link check, human review |
| Regulatory or brand exposure | Rules owned by Compliance, named approvers, audit log |
| Model, price or behaviour changes | Configurable model, evaluation set, usage monitoring |

## 13. Limits of the proof of concept

- Command line only; editing JSON is awkward for instructional designers.
- Reviewer names are typed, not authenticated, and one person can pass both gates.
- No scanned documents, images or diagrams; complex PDF tables may read badly.
- English only. Multiple-choice questions only.
- Compliance rules are illustrative.

## 14. Path to production

| Stage | Adds | Exit criterion |
|---|---|---|
| Proof of concept (now) | This pipeline on fictional documents | Live run reviewed and judged useful |
| Pilot | Approved real documents and platform, measured baseline, Compliance-owned rules, evaluation set, web review screen | 50% active-time saving without more defects |
| Production | Single sign-on, separate compliance approver, managed database and storage, secrets vault, LMS integration, monitoring, retention policy, regeneration when a policy changes | Operating ownership agreed |

## 15. Questions for the business

1. Is the 50% target about active effort or elapsed time, and what is the baseline?
2. Which LMS is used, and what import formats does it accept?
3. Who must sign off compliance: the designer, or a separate function?
4. Which document classes may be sent to an external AI service, and through which platform?
5. Which languages are needed beyond English?
