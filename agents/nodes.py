"""Graph nodes and routing functions."""

from __future__ import annotations

from langgraph.types import Send, interrupt
from pydantic import ValidationError

from agents import prompts
from agents.state import MAX_AUTO_REVISIONS, MAX_HUMAN_REVISE_ROUNDS, CourseState, ModuleJob, Workspace
from tools import checks, export
from tools.audit import content_hash, course_hash, now, save_snapshot
from tools.documents import load_documents, render_source_block, screen_documents
from tools.schemas import CoursePlan, Decision, LLMError, ModuleDraft, ReviewReport


def with_objective_ids(plan: dict) -> dict:
    objectives = [{**o, "id": f"O{n}"} for n, o in enumerate(plan["objectives"], start=1)]
    return {**plan, "objectives": objectives}


def expected_module_ids(plan: dict) -> list[str]:
    return [checks.module_id_for(o["id"]) for o in plan["objectives"]]


def open_findings(state: CourseState) -> list[dict]:
    return [*state.get("check_findings", []), *state.get("review_findings", [])]


def validate_modules(content: dict, plan: dict) -> dict:
    """Validate a human-edited set of modules. Raises ValueError with a readable message."""
    if not isinstance(content, dict) or not content:
        raise ValueError("Expected an object mapping module ids to modules.")
    unknown = sorted(set(content) - set(expected_module_ids(plan)))
    if unknown:
        raise ValueError(f"Unknown module id(s): {', '.join(unknown)}")
    return {key: ModuleDraft.model_validate(value).model_dump() for key, value in content.items()}


class Nodes:
    def __init__(self, backend, workspace: Workspace, rules: dict):
        self.backend = backend
        self.workspace = workspace
        self.rules = rules

    @property
    def fake(self) -> bool:
        return self.backend.name == "fake"

    def _audit(self, run_id: str):
        return self.workspace.audit_log(run_id)

    def _call(self, run_id: str, task: str, schema, documents: list[dict], instructions: str, payload: dict) -> dict:
        audit = self._audit(run_id)
        module_id = payload.get("module_id", "")
        try:
            result = self.backend.generate(
                task, schema, prompts.SYSTEM_PROMPT, render_source_block(documents), instructions, payload
            )
        except LLMError as exc:
            audit.write(
                "llm_error", module_id=module_id, error=type(exc).__name__, message=str(exc),
                **{**exc.meta, "task": task},
            )
            raise
        audit.write("llm_call", module_id=module_id, **result.meta)
        return result.data

    # --- documents ---------------------------------------------------------

    def ingest(self, state: CourseState) -> dict:
        documents, flags = load_documents(state["source_paths"])
        self._audit(state["run_id"]).write(
            "run_started",
            audience=state["audience"],
            files=[{"filename": d["filename"], "sha256": d["sha256"]} for d in documents],
            backend=self.backend.name,
            model=self.backend.model,
            effort=self.backend.effort,
            fallbacks=self.backend.fallbacks,
            prompt_version=prompts.PROMPT_VERSION,
            rules_version=self.rules["version"],
            rules_hash=content_hash(self.rules),
        )
        return {
            "documents": documents,
            "flags": flags,
            "status": "running",
            "auto_revisions": 0,
            "human_rounds": {"objectives": 0, "final": 0},
            "approvals": {},
            "modules": {"__replace__": True},
            "job_notes": {},
            "designer_edited": [],
        }

    def screen(self, state: CourseState) -> dict:
        flags = [*state.get("flags", []), *screen_documents(state["documents"])]
        blocked = any(f["level"] == "block" for f in flags)
        override = state.get("allow_sensitive_reason", "")
        self._audit(state["run_id"]).write("screening", flags=flags, blocked=blocked, override=override)
        stop = blocked and not override
        return {"flags": flags, "blocked": stop, "status": "blocked" if stop else "running"}

    def route_screen(self, state: CourseState) -> str:
        return "close" if state["blocked"] else "extract_objectives"

    # --- objectives --------------------------------------------------------

    def extract_objectives(self, state: CourseState) -> dict:
        feedback = state.get("objectives_feedback", "")
        previous = state.get("plan")
        data = self._call(
            state["run_id"], "objectives", CoursePlan, state["documents"],
            prompts.objectives_instructions(state["audience"], feedback, previous),
            {"documents": state["documents"], "audience": state["audience"], "feedback": feedback},
        )
        return {"plan": with_objective_ids(data)}

    def check_objectives(self, state: CourseState) -> dict:
        run_id = state["run_id"]
        plan, findings = checks.check_plan(state["plan"], state["documents"])
        self._audit(run_id).write(
            "checks", stage="objectives", summary=checks.summarize(findings), findings=findings
        )
        export.write_objectives_packet(
            self.workspace.review_dir(run_id), plan, findings, state["flags"], state["documents"], self.fake
        )
        save_snapshot(self.workspace.run_dir(run_id), plan)
        return {
            "plan": plan,
            "plan_findings": findings,
            "content_hash": content_hash(plan),
            "status": "awaiting_objectives_approval",
        }

    # --- human gates -------------------------------------------------------

    def _gate(self, state: CourseState, gate: str, findings: list[dict]) -> dict:
        # Only interrupt() belongs here: the node runs again from the top on resume.
        decision = interrupt(
            {
                "gate": gate,
                "content_hash": state["content_hash"],
                "findings": checks.summarize(findings),
                "rounds_left": MAX_HUMAN_REVISE_ROUNDS - state["human_rounds"][gate],
                "review_dir": str(self.workspace.review_dir(state["run_id"])),
            }
        )
        return {"decision": decision}

    def gate_objectives(self, state: CourseState) -> dict:
        return self._gate(state, "objectives", state["plan_findings"])

    def gate_final(self, state: CourseState) -> dict:
        return self._gate(state, "final", open_findings(state))

    def _decision_problem(
        self, decision: Decision, state: CourseState, gate: str, findings: list[dict]
    ) -> str:
        if decision.gate != gate:
            return f"The decision is for the {decision.gate} gate, but the run is at {gate}."
        if not decision.reviewer.strip():
            return "A reviewer name is required."
        if decision.action == "approve":
            if decision.content_hash != state["content_hash"]:
                return "The approval does not match the current content."
            if checks.summarize(findings)["blocker"] and not decision.override_reason.strip():
                return "Blocker findings remain; approval needs an override reason."
        if decision.action == "revise":
            if state["human_rounds"][gate] >= MAX_HUMAN_REVISE_ROUNDS:
                return "No revision rounds are left at this gate."
            if not decision.feedback.strip():
                return "Revision needs feedback."
            if gate == "final":
                unknown = set(decision.module_ids) - set(expected_module_ids(state["plan"]))
                if not decision.module_ids or unknown:
                    return "Name existing modules to revise."
        if decision.action == "edit":
            try:
                if gate == "objectives":
                    plan = CoursePlan.model_validate(decision.content)
                    if not plan.objectives:
                        return "At least one objective is required."
                else:
                    validate_modules(decision.content, state["plan"])
            except (ValidationError, ValueError) as exc:
                return f"The edited content is invalid: {exc}"
        return ""

    def _record(self, state: CourseState, decision: Decision, problem: str) -> None:
        self._audit(state["run_id"]).write(
            "decision",
            gate=decision.gate,
            action=decision.action,
            reviewer=decision.reviewer,
            feedback=decision.feedback,
            module_ids=decision.module_ids,
            override_reason=decision.override_reason,
            minutes=decision.minutes,
            content_hash=decision.content_hash,
            accepted=not problem,
            problem=problem,
        )

    @staticmethod
    def _approval(decision: Decision) -> dict:
        return {
            "reviewer": decision.reviewer,
            "time": now(),
            "content_hash": decision.content_hash,
            "override_reason": decision.override_reason,
            "minutes": decision.minutes,
        }

    def apply_objectives(self, state: CourseState) -> dict:
        decision = Decision.model_validate(state["decision"])
        problem = self._decision_problem(decision, state, "objectives", state["plan_findings"])
        self._record(state, decision, problem)
        if problem:
            return {"next_step": "retry"}
        if decision.action == "approve":
            return {
                "next_step": "approve",
                "approvals": {**state["approvals"], "objectives": self._approval(decision)},
                "work_queue": expected_module_ids(state["plan"]),
                "job_notes": {},
                "allow_auto_revision": True,
                "status": "writing",
            }
        if decision.action == "revise":
            rounds = state["human_rounds"]
            return {
                "next_step": "revise",
                "objectives_feedback": decision.feedback,
                "human_rounds": {**rounds, "objectives": rounds["objectives"] + 1},
            }
        if decision.action == "edit":
            plan = CoursePlan.model_validate(decision.content).model_dump()
            return {"next_step": "edit", "plan": with_objective_ids(plan)}
        return {"next_step": "reject", "status": "rejected"}

    def route_objectives(self, state: CourseState):
        step = state["next_step"]
        if step == "approve":
            return self._dispatch_lead(state)
        return {
            "revise": "extract_objectives",
            "edit": "check_objectives",
            "reject": "close",
            "retry": "gate_objectives",
        }[step]

    # --- modules -----------------------------------------------------------

    @staticmethod
    def _job(state: CourseState, module_id: str) -> ModuleJob:
        return {
            "run_id": state["run_id"],
            "audience": state["audience"],
            "documents": state["documents"],
            "plan": state["plan"],
            "module_id": module_id,
            "notes": state.get("job_notes", {}).get(module_id, []),
            "previous": state.get("modules", {}).get(module_id),
        }

    def _dispatch_lead(self, state: CourseState):
        # One module goes first so the parallel ones can read the cached source block.
        return [Send("lead_module", self._job(state, state["work_queue"][0]))]

    def write_module(self, job: ModuleJob) -> dict:
        module_id = job["module_id"]
        objective = next(
            o for o in job["plan"]["objectives"] if checks.module_id_for(o["id"]) == module_id
        )
        data = self._call(
            job["run_id"], "module", ModuleDraft, job["documents"],
            prompts.module_instructions(
                job["audience"], module_id, objective, job["plan"], self.rules, job["notes"], job["previous"]
            ),
            {
                "module_id": module_id,
                "objective": objective,
                "documents": job["documents"],
                "notes": job["notes"],
                "previous": job["previous"],
            },
        )
        return {"modules": {module_id: data}}

    def route_after_lead(self, state: CourseState):
        rest = state["work_queue"][1:]
        return [Send("module", self._job(state, m)) for m in rest] if rest else "check_modules"

    def check_modules(self, state: CourseState) -> dict:
        modules, findings = checks.check_modules(
            state["modules"], state["plan"], state["documents"], self.rules
        )
        self._audit(state["run_id"]).write(
            "checks", stage="modules", summary=checks.summarize(findings), findings=findings
        )
        return {
            "modules": {"__replace__": True, **modules},
            "check_findings": findings,
            "status": "reviewing",
        }

    def compliance_review(self, state: CourseState) -> dict:
        modules = dict(export.ordered(state["modules"]))
        data = self._call(
            state["run_id"], "review", ReviewReport, state["documents"],
            prompts.review_instructions(state["plan"], modules, self.rules),
            {"modules": modules, "round": state["auto_revisions"]},
        )
        known = set(expected_module_ids(state["plan"]))
        findings = [
            {**f, "module_id": f["module_id"] if f["module_id"] in known else "COURSE", "origin": "llm"}
            for f in data["findings"]
        ]
        self._audit(state["run_id"]).write(
            "review", summary=data["summary"], counts=checks.summarize(findings), findings=findings
        )
        return {
            "review_findings": findings,
            "history": [{"findings": [*state["check_findings"], *findings]}],
        }

    def _auto_targets(self, state: CourseState) -> list[str]:
        flagged = {f["module_id"] for f in checks.serious(open_findings(state))}
        flagged -= set(state.get("designer_edited", []))
        return [m for m in expected_module_ids(state["plan"]) if m in flagged]

    def triage(self, state: CourseState) -> str:
        if (
            state["allow_auto_revision"]
            and state["auto_revisions"] < MAX_AUTO_REVISIONS
            and self._auto_targets(state)
        ):
            return "plan_revision"
        return "prepare_final"

    def plan_revision(self, state: CourseState) -> dict:
        request = state.get("revision_request") or {}
        found = open_findings(state)

        def notes_for(module_id: str) -> list[str]:
            return [
                f"{f['severity']} at {f['location']}: {f['explanation']} {f['suggested_fix']}".strip()
                for f in checks.serious(found)
                if f["module_id"] == module_id
            ]

        if request:
            queue = request["module_ids"]
            notes = {m: [f"Designer feedback: {request['feedback']}", *notes_for(m)] for m in queue}
            # Asking for a rewrite hands those modules back to the model.
            update = {"designer_edited": [m for m in state.get("designer_edited", []) if m not in queue]}
        else:
            queue = self._auto_targets(state)
            notes = {m: notes_for(m) for m in queue}
            update = {"auto_revisions": state["auto_revisions"] + 1}
        self._audit(state["run_id"]).write(
            "revision_planned", source="designer" if request else "automatic", modules=queue
        )
        return {**update, "work_queue": queue, "job_notes": notes, "revision_request": {}, "status": "writing"}

    def route_revision(self, state: CourseState):
        return self._dispatch_lead(state)

    # --- final gate and publish -------------------------------------------

    def prepare_final(self, state: CourseState) -> dict:
        run_id = state["run_id"]
        export.write_final_packet(
            self.workspace.review_dir(run_id), state["plan"], state["modules"], open_findings(state),
            state["flags"], state["documents"], self.fake,
        )
        save_snapshot(self.workspace.run_dir(run_id), {"plan": state["plan"], "modules": state["modules"]})
        return {
            "content_hash": course_hash(state["plan"], state["modules"]),
            "status": "awaiting_final_approval",
        }

    def apply_final(self, state: CourseState) -> dict:
        decision = Decision.model_validate(state["decision"])
        problem = self._decision_problem(decision, state, "final", open_findings(state))
        self._record(state, decision, problem)
        if problem:
            return {"next_step": "retry"}
        if decision.action == "approve":
            return {
                "next_step": "approve",
                "approvals": {**state["approvals"], "final": self._approval(decision)},
                "status": "publishing",
            }
        if decision.action == "revise":
            rounds = state["human_rounds"]
            return {
                "next_step": "revise",
                "revision_request": {"module_ids": decision.module_ids, "feedback": decision.feedback},
                "human_rounds": {**rounds, "final": rounds["final"] + 1},
                "allow_auto_revision": True,
            }
        if decision.action == "edit":
            modules = validate_modules(decision.content, state["plan"])
            before = state["modules"]
            changed = {m for m in {*before, *modules} if before.get(m) != modules.get(m)}
            # Never auto-rewrite after a human edit: that would overwrite the designer's work.
            return {
                "next_step": "edit",
                "modules": {"__replace__": True, **modules},
                "designer_edited": sorted(changed | set(state.get("designer_edited", []))),
                "allow_auto_revision": False,
                "review_findings": [],
            }
        return {"next_step": "reject", "status": "rejected"}

    def route_final(self, state: CourseState) -> str:
        return {
            "approve": "publish",
            "revise": "plan_revision",
            "edit": "check_modules",
            "reject": "close",
            "retry": "gate_final",
        }[state["next_step"]]

    def publish(self, state: CourseState) -> dict:
        run_id = state["run_id"]
        outputs = export.publish(
            self.workspace.output_dir, run_id, state["plan"], state["modules"], state["documents"],
            open_findings(state), state["history"], state["flags"], state["approvals"],
            self._audit(run_id), self.rules, self.fake,
        )
        return {"status": "published", "outputs": outputs}

    def close(self, state: CourseState) -> dict:
        status = "blocked" if state.get("blocked") else "rejected"
        self._audit(state["run_id"]).write("run_closed", status=status)
        return {"status": status}
