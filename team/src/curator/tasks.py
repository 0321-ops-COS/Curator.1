"""Persistent task queue with plan-first owner approval.

A task cannot run because a message arrived. It must be created with an explicit
project, branch, path and tool scope, planned, submitted, and then approved by
the owner with a recorded note. Execution is still read-only: it runs only the
approved read-only tools and records evidence. Committing, pushing, merging and
deploying are deliberately absent (M7), and ``AUTOMATIC_DELIVERY_ENABLED`` stays
false so no code path here can deliver anything.
"""
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile

from curator.audit import AuditLog
from curator.projects import ProjectError, ProjectProfile, ProjectRegistry
from curator.tools import ToolError, ToolGateway

SCHEMA_VERSION = 1
AUTOMATIC_DELIVERY_ENABLED = False
TASK_ID_PATTERN = re.compile(r"^t-[0-9a-f]{12}$")
BRANCH_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,119}$")
FORBIDDEN_BRANCHES = frozenset({"main", "master", "trunk", "develop"})
MAX_PATHS = 32
MAX_TOOLS = 16
MAX_EVIDENCE_CHARS = 600

# Job 115: a curation task is Curator's own work on an idea (the conversation
# with Vincent that shapes it), never a build. ``kind`` and the ``curating``
# state keep it out of the manager's dispatch path by construction: the manager
# only dispatches a task in a signed, approved state.
CURATION_KIND = "curation"
CURATION_STATE = "curating"
TASK_KINDS = frozenset({"build", CURATION_KIND})

STATES = frozenset(
    {
        "proposed",
        "planned",
        "awaiting_approval",
        "approved",
        "paused",
        "running",
        "complete",
        "blocked",
        "rejected",
        "cancelled",
        "interrupted",
        CURATION_STATE,
    }
)
TERMINAL_STATES = frozenset({"complete", "blocked", "rejected", "cancelled"})
TRANSITIONS: dict[str, frozenset[str]] = {
    "proposed": frozenset({"planned", "cancelled"}),
    "planned": frozenset({"awaiting_approval", "cancelled"}),
    "awaiting_approval": frozenset({"approved", "rejected", "cancelled"}),
    "approved": frozenset({"running", "paused", "cancelled"}),
    "paused": frozenset({"approved", "cancelled"}),
    "running": frozenset({"complete", "blocked"}),
    "blocked": frozenset({"cancelled"}),
    "interrupted": frozenset({"approved", "cancelled"}),
    # A curation task is taken once and ends only when the idea is shaped or
    # dropped; it has no path into a build state.
    CURATION_STATE: frozenset({"complete", "cancelled"}),
    "complete": frozenset(),
    "rejected": frozenset(),
    "cancelled": frozenset(),
}


# Jobs 813/816 evidence gate (Dec 16, 2026): a build task may read
# ``complete`` only with recorded qualifying evidence -- a probe/focused
# test result, a live/rendered retest, or a review PASS, timestamped and
# newer than the latest reopen. A fold, a merged branch, or a commit
# subject alone is not proof: 813 was re-completed ev0 four times in
# ten minutes on a pre-reopen fold. Cancelled/rejected is terminal for
# automation; only Curator/owner may reopen it, logged with a reason
# (855's same-path slice; Melisa self-approval minting stays 855's).
REOPEN_ACTORS = frozenset({"owner", "vincent", "maxim", "curator"})
DEAD_STATES = frozenset({"cancelled", "rejected"})
REOPEN_STATES_SAVE = frozenset(
    {"approved", "planned", "proposed", "awaiting_approval", "running", "paused"}
)


def _epoch(value) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def reopen_epoch(history) -> float | None:
    """When the task was last reopened after a terminal state, or None."""
    latest = None
    previous = ""
    for entry in history or []:
        if not isinstance(entry, dict):
            continue
        state = str(entry.get("state") or "")
        detail = str(entry.get("detail") or "")
        if state in {"approved", "planned", "awaiting_approval"} and (
            previous in TERMINAL_STATES or "reopen" in detail.casefold()
        ):
            at = _epoch(entry.get("at"))
            if at is not None and (latest is None or at > latest):
                latest = at
        if state:
            previous = state
    return latest


def _entry_qualifies(entry, since: float | None) -> bool:
    if not isinstance(entry, dict):
        return False
    at = _epoch(entry.get("at") or entry.get("verified_at") or entry.get("finished_at"))
    if at is None:
        return False  # evidence carries source + age, or it is a claim
    if since is not None and at < since:
        return False  # pre-reopen proof cannot close the reopened scope
    verdict = str(entry.get("verdict") or "").strip().upper()
    passed = (
        verdict in {"PASS", "PASSED", "VERIFIED"}
        or entry.get("probe_ok") is True
        or str(entry.get("live_retest") or "").casefold() == "verified"
        or entry.get("rendered_ok") is True
        or entry.get("live_ok") is True
        or (entry.get("ok") is True and bool(entry.get("tool")))
    )
    if not passed:
        return False
    try:
        tests = int(entry.get("test_count") or entry.get("tests") or 0)
    except (TypeError, ValueError):
        tests = 0
    return bool(
        entry.get("probe")
        or tests > 0
        or entry.get("live_retest")
        or entry.get("rendered")
        or entry.get("live_source")
        or entry.get("tool")
        or entry.get("checks")
    )


def qualifying_evidence(task) -> dict | None:
    """The recorded evidence that may close this task, or None (813/816)."""
    if str(getattr(task, "kind", "build") or "build") == CURATION_KIND:
        return {"kind": "curation"}  # not a build; probe gate n/a
    since = reopen_epoch(getattr(task, "history", []) or [])
    for entry in getattr(task, "evidence", []) or []:
        if _entry_qualifies(entry, since):
            return entry
    return None


def evidence_gate_reason(task) -> str:
    count = len(getattr(task, "evidence", []) or [])
    return (
        f"evidence gate 813/816: completion refused, evidence={count} with no "
        "qualifying probe/live/rendered/review-PASS record newer than the "
        "latest reopen; a fold, merged branch or commit subject alone is "
        "not proof, so the task stays approved for Melisa to verify live"
    )


class TaskError(ValueError):
    """Raised when a task is malformed, unknown, or outside its approved scope."""


class TaskStateError(TaskError):
    """Raised when an operation is not legal in the task's current state."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_paths(paths) -> tuple[str, ...]:
    if not isinstance(paths, (list, tuple)) or not paths:
        raise TaskError("a task needs at least one allowed path")
    if len(paths) > MAX_PATHS:
        raise TaskError(f"a task may list at most {MAX_PATHS} allowed paths")
    cleaned: list[str] = []
    for value in paths:
        if not isinstance(value, str) or not value.strip():
            raise TaskError("allowed paths must be non-empty strings")
        path = value.strip()
        if path.startswith("/") or path.startswith("~"):
            raise TaskError(f"allowed path must be repository-relative: {path!r}")
        if ".." in path.split("/") or "\\" in path:
            raise TaskError(f"allowed path must not escape the repository: {path!r}")
        if len(path) > 200:
            raise TaskError("allowed path is too long")
        cleaned.append(path)
    return tuple(dict.fromkeys(cleaned))


def _safe_branch(branch: str, profile: ProjectProfile) -> str:
    if not isinstance(branch, str) or not branch.strip():
        raise TaskError("a task needs a target feature branch")
    branch = branch.strip()
    if not BRANCH_PATTERN.fullmatch(branch):
        raise TaskError(f"branch name is not allowed: {branch!r}")
    lowered = branch.lower()
    if lowered == profile.default_branch.lower() or lowered in FORBIDDEN_BRANCHES:
        raise TaskError(
            f"branch '{branch}' is a protected/default branch; a task must target a feature branch"
        )
    return branch


def _scope_digest(task: "Task") -> str:
    """Digest the approved plan and scope so a later edit cannot be executed."""
    payload = {
        "project": task.project_id,
        "repository": task.repository,
        "branch": task.branch,
        "allowed_paths": list(task.allowed_paths),
        "allowed_tools": list(task.allowed_tools),
        "plan": list(task.plan),
        "acceptance": list(task.acceptance),
        "tool_requests": task.tool_requests,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def scope_digest(task: "Task") -> str:
    """The public name for the digest an owner approval records.

    Job 183: cross-host sync compares this digest before it merges a record, so
    it must be the same value ``approve`` stored -- never a second definition of
    what an approval covers.
    """
    return _scope_digest(task)


def draft_plan(profile: ProjectProfile, goal: str, allowed_tools) -> tuple[list[str], list[str], list[dict]]:
    """Deterministic plan generation, kept separate from execution."""
    tools = list(allowed_tools)
    steps = [
        f"Confirm the goal against project '{profile.project_id}' documentation.",
        "Record the starting Git state (branch and HEAD) when a checkout is configured.",
        f"Run only the approved read-only tools: {', '.join(tools)}.",
        "Record evidence for each acceptance criterion and stop before any write.",
    ]
    acceptance = [
        "No repository write, commit, push, merge or deployment occurs.",
        "Only the approved read-only tools are called.",
        "Every call is audited with the task, project and session.",
        "Evidence is recorded for each step, including failures.",
    ]
    requests: list[dict] = []
    if "project-info" in tools:
        requests.append({"tool": "project-info", "args": {}})
    if "git-status" in tools and profile.repository_root is not None:
        requests.append({"tool": "git-status", "args": {}})
    if "search-documents" in tools:
        requests.append({"tool": "search-documents", "args": {"query": goal[:80], "limit": 3}})
    return steps, acceptance, requests


@dataclass
class Task:
    task_id: str
    project_id: str
    title: str
    goal: str
    repository: str
    branch: str
    allowed_paths: list[str]
    allowed_tools: list[str]
    state: str = "proposed"
    plan: list[str] = field(default_factory=list)
    acceptance: list[str] = field(default_factory=list)
    tool_requests: list[dict] = field(default_factory=list)
    approver: str | None = None
    approval_note: str | None = None
    approved_at: str | None = None
    approval_digest: str | None = None
    rejection_reason: str | None = None
    evidence: list[dict] = field(default_factory=list)
    history: list[dict] = field(default_factory=list)
    # Job 129: the name and ETA Curator gives the job when he picks it up, and
    # the tasks it waits on. They are owner-facing data (the app reads them) and
    # are deliberately outside ``_scope_digest``: naming a job never changes
    # what was approved.
    display_name: str = ""
    eta_minutes: int = 0
    eta_at: str = ""
    picked_up_at: str = ""
    depends_on: list[str] = field(default_factory=list)
    # Job 135: what Curator wrote when he queued the job himself. The digest
    # covers the governing spec he wrote; the priority orders the queue (higher
    # first). Both are owner-facing and outside ``_scope_digest``: queuing is
    # staging, so it never changes what an owner approval covers, and an
    # approved task still needs its approval digest to launch.
    queue_digest: str = ""
    queue_priority: int = 0
    # Job 115: what the task is for. A build task (the default) can be planned,
    # approved and managed; a curation task cannot, and names the idea it is
    # curating. Both are owner-facing and outside ``_scope_digest``.
    kind: str = "build"
    idea_id: str = ""
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    schema_version: int = SCHEMA_VERSION

    def note(self, state: str, actor: str, detail: str = "") -> None:
        if state not in STATES:
            raise TaskStateError(f"task '{self.task_id}' has unknown state {state!r}")
        history = [e for e in self.history if isinstance(e, dict)]
        previous = str(history[-1].get("state") or "") if history else self.state
        # Cancelled/rejected terminal: automation (melisa, candidates,
        # clearing, manager, ledger) cannot reopen it, even by presetting
        # self.state first -- history is the record. Curator/owner only,
        # with the reason logged in detail.
        if previous in DEAD_STATES and state != previous:
            if str(actor or "").strip().casefold() not in REOPEN_ACTORS \
                    or not str(detail or "").strip():
                raise TaskStateError(
                    f"task '{self.task_id}' is {previous} (terminal); only "
                    "Curator/owner may reopen it with a logged reason, "
                    f"not {actor!r} (855)"
                )
        # Current state decides, not history tail: presetting state to
        # approved over a complete history must not exempt the gate.
        if state == "complete" and self.state != "complete" \
                and qualifying_evidence(self) is None:
            raise TaskStateError(evidence_gate_reason(self))
        self.state = state
        self.updated_at = _now()
        self.history.append({"state": state, "at": self.updated_at, "actor": actor, "detail": detail})

    def to_dict(self) -> dict:
        return asdict(self)


class TaskStore:
    """One JSON file per task, atomically replaced, tolerant on load."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def _path(self, task_id: str) -> Path:
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
            raise TaskError("invalid task id")
        return self.directory / f"{task_id}.json"

    def save(self, task: Task) -> None:
        target = self._path(task.task_id)
        # 813/816 + 855 choke: a transition INTO complete, or OUT of
        # cancelled/rejected, is checked against the record on disk, so
        # presetting task.state before save cannot bypass Task.note.
        # A fresh record (fixture/import) and a historical complete
        # record re-saved unchanged are not transitions and pass.
        if target.exists() and task.state in (
            {"complete"} | REOPEN_STATES_SAVE
        ):
            try:
                existing = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing = {}
            was = str(existing.get("state") or "") if isinstance(existing, dict) else ""
            if was in DEAD_STATES and task.state != was:
                history = [e for e in task.history if isinstance(e, dict)]
                reopen = history[-1] if history else {}
                if str(reopen.get("state") or "") != task.state or str(
                    reopen.get("actor") or ""
                ).strip().casefold() not in REOPEN_ACTORS or not str(
                    reopen.get("detail") or ""
                ).strip():
                    raise TaskStateError(
                        f"task '{task.task_id}' is {was} on disk (terminal); "
                        "automation cannot save it back to "
                        f"{task.state} (855)"
                    )
            if task.state == "complete" and was != "complete" \
                    and qualifying_evidence(task) is None:
                raise TaskStateError(evidence_gate_reason(task))
        payload = json.dumps(task.to_dict(), ensure_ascii=False, indent=2)
        fd, temp_name = tempfile.mkstemp(prefix=".task-", dir=target.parent, text=True)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            Path(temp_name).replace(target)
        except Exception:
            Path(temp_name).unlink(missing_ok=True)
            raise

    def load(self, task_id: str) -> Task:
        path = self._path(task_id)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise TaskError(f"task '{task_id}' not found") from None
        except (OSError, json.JSONDecodeError) as exc:
            raise TaskError(f"task '{task_id}' is not readable: {exc}") from None
        return self._task(raw)

    def parse(self, raw: dict) -> Task:
        """Validate one record payload without reading or writing the store.

        Job 183: a record read from another host is validated by the same rules
        as a local one before it can be merged.
        """
        return self._task(raw)

    def _task(self, raw: dict) -> Task:
        if not isinstance(raw, dict):
            raise TaskError("invalid task record")
        required = ("task_id", "project_id", "title", "goal", "repository", "branch", "state")
        for key in required:
            if not isinstance(raw.get(key), str) or not raw[key]:
                raise TaskError(f"task record is missing '{key}'")
        state = raw["state"]
        if state not in STATES:
            raise TaskError(f"task '{raw['task_id']}' has unknown state '{state}'")
        kind = str(raw.get("kind") or "build")
        if kind not in TASK_KINDS:
            raise TaskError(f"task '{raw['task_id']}' has unknown kind '{kind}'")
        allowed_paths = raw.get("allowed_paths")
        allowed_tools = raw.get("allowed_tools")
        if not isinstance(allowed_paths, list) or not isinstance(allowed_tools, list):
            raise TaskError(f"task '{raw['task_id']}' has invalid scope lists")
        try:
            queue_priority = int(raw.get("queue_priority") or 0)
        except (TypeError, ValueError):
            queue_priority = 0
        requests = raw.get("tool_requests") or []
        if not isinstance(requests, list) or not all(
            isinstance(item, dict) and isinstance(item.get("tool"), str) for item in requests
        ):
            raise TaskError(f"task '{raw['task_id']}' has invalid tool requests")
        return Task(
            task_id=raw["task_id"],
            project_id=raw["project_id"],
            title=raw["title"],
            goal=raw["goal"],
            repository=raw["repository"],
            branch=raw["branch"],
            allowed_paths=list(allowed_paths),
            allowed_tools=list(allowed_tools),
            state=state,
            plan=list(raw.get("plan") or []),
            acceptance=list(raw.get("acceptance") or []),
            tool_requests=[dict(item) for item in requests],
            approver=raw.get("approver"),
            approval_note=raw.get("approval_note"),
            approved_at=raw.get("approved_at"),
            approval_digest=raw.get("approval_digest"),
            rejection_reason=raw.get("rejection_reason"),
            evidence=list(raw.get("evidence") or []),
            history=list(raw.get("history") or []),
            display_name=str(raw.get("display_name") or ""),
            eta_minutes=int(raw.get("eta_minutes") or 0),
            eta_at=str(raw.get("eta_at") or ""),
            picked_up_at=str(raw.get("picked_up_at") or ""),
            queue_digest=str(raw.get("queue_digest") or ""),
            queue_priority=queue_priority,
            depends_on=[
                str(item) for item in raw.get("depends_on") or [] if isinstance(item, str)
            ],
            kind=kind,
            idea_id=str(raw.get("idea_id") or ""),
            created_at=raw.get("created_at") or _now(),
            updated_at=raw.get("updated_at") or _now(),
            schema_version=int(raw.get("schema_version", 1)),
        )

    def all(self) -> list[Task]:
        tasks: list[Task] = []
        for path in sorted(self.directory.glob("t-*.json")):
            try:
                tasks.append(self.load(path.stem))
            except TaskError:
                continue
        tasks.sort(key=lambda task: (task.created_at, task.task_id))
        return tasks

    def recover(self) -> list[str]:
        """A task left running by a crash becomes interrupted, never auto-resumed."""
        recovered: list[str] = []
        for task in self.all():
            if task.state == "running":
                task.note("interrupted", "system", "process restarted during execution")
                self.save(task)
                recovered.append(task.task_id)
        return recovered


class TaskQueue:
    """Owner-controlled lifecycle; every transition is validated and audited."""

    def __init__(
        self,
        store: TaskStore,
        registry: ProjectRegistry,
        gateway: ToolGateway,
        audit: AuditLog | None = None,
    ):
        self.store = store
        self.registry = registry
        self.gateway = gateway
        self.audit = audit
        self.recovered = self.store.recover()

    def new(
        self,
        project_id: str,
        title: str,
        goal: str,
        branch: str,
        allowed_paths,
        allowed_tools=None,
        actor: str = "owner",
    ) -> Task:
        profile = self.registry.get(project_id)
        if not isinstance(title, str) or not title.strip():
            raise TaskError("a task needs a non-empty title")
        if not isinstance(goal, str) or not goal.strip():
            raise TaskError("a task needs a non-empty goal")
        tools = list(allowed_tools) if allowed_tools else list(self.gateway.names())
        if len(tools) > MAX_TOOLS:
            raise TaskError(f"a task may use at most {MAX_TOOLS} tools")
        if not tools or any(tool not in self.gateway.names() for tool in tools):
            raise TaskError("allowed tools must name registered read-only tools")
        task = Task(
            task_id=f"t-{secrets.token_hex(6)}",
            project_id=profile.project_id,
            title=title.strip()[:200],
            goal=goal.strip()[:2000],
            repository=profile.repository,
            branch=_safe_branch(branch, profile),
            allowed_paths=list(_safe_paths(allowed_paths)),
            allowed_tools=tools,
        )
        task.note("proposed", actor, "task created")
        self._save(task, actor, "created")
        return task

    def plan(self, task_id: str, actor: str = "owner", planner=None) -> Task:
        task = self._load(task_id)
        self._require(task, {"proposed"})
        profile = self.registry.get(task.project_id)
        if planner is None:
            steps, acceptance, requests = draft_plan(profile, task.goal, task.allowed_tools)
        else:
            # The planner may draft prose only; tool requests stay deterministic
            # and are validated against the approved scope below.
            steps, acceptance = planner(profile, task.goal, task.allowed_tools)
            _, _, requests = draft_plan(profile, task.goal, task.allowed_tools)
        task.plan = steps
        task.acceptance = acceptance
        task.tool_requests = requests
        self._validate_scope(task, profile)
        self._move(task, "planned", actor, "plan drafted; no tool has run")
        self._save(task, actor, "planned")
        return task

    def submit(self, task_id: str, actor: str = "owner") -> Task:
        task = self._load(task_id)
        self._require(task, {"planned"})
        if not task.plan or not task.acceptance:
            raise TaskStateError("submit requires a plan and acceptance criteria")
        self._move(task, "awaiting_approval", actor, "submitted for owner approval")
        self._save(task, actor, "awaiting_approval")
        return task

    def approve(self, task_id: str, approver: str, note: str) -> Task:
        task = self._load(task_id)
        self._require(task, {"awaiting_approval"})
        if not isinstance(approver, str) or not approver.strip():
            raise TaskError("approval needs a named approver")
        if not isinstance(note, str) or not note.strip():
            raise TaskError("approval needs a note recording what the owner approved")
        profile = self.registry.get(task.project_id)
        self._validate_scope(task, profile)
        task.approver = approver.strip()[:120]
        task.approval_note = note.strip()[:1000]
        task.approved_at = _now()
        task.approval_digest = _scope_digest(task)
        self._move(task, "approved", task.approver, "owner approved the defined plan and scope")
        self._save(task, task.approver, "approved")
        return task

    def reject(self, task_id: str, reason: str, actor: str = "owner") -> Task:
        task = self._load(task_id)
        self._require(task, {"awaiting_approval"})
        if not isinstance(reason, str) or not reason.strip():
            raise TaskError("rejection needs a reason")
        task.rejection_reason = reason.strip()[:1000]
        self._move(task, "rejected", actor, task.rejection_reason)
        self._save(task, actor, "rejected")
        return task

    def cancel(self, task_id: str, actor: str = "owner") -> Task:
        task = self._load(task_id)
        if task.state in TERMINAL_STATES:
            raise TaskStateError(f"task '{task_id}' is already {task.state}")
        self._move(task, "cancelled", actor, "cancelled by owner")
        self._save(task, actor, "cancelled")
        return task

    def pause(self, task_id: str, actor: str = "owner") -> Task:
        task = self._load(task_id)
        self._require(task, {"approved"})
        self._move(task, "paused", actor, "approval retained; execution paused")
        self._save(task, actor, "paused")
        return task

    def resume(self, task_id: str, actor: str = "owner") -> Task:
        task = self._load(task_id)
        self._require(task, {"paused", "interrupted"})
        if task.state == "interrupted":
            if not task.approver or not task.approval_note:
                raise TaskStateError("an interrupted task without a recorded approval cannot resume")
            self._move(task, "approved", actor, "resumed after an interrupted run")
        else:
            self._move(task, "approved", actor, "resumed from pause")
        self._save(task, actor, "approved")
        return task

    def run(self, task_id: str, actor: str = "owner") -> Task:
        """Execute the approved read-only plan. No write, commit, push or deploy."""
        if AUTOMATIC_DELIVERY_ENABLED:  # pragma: no cover - M7 gate must stay off
            raise TaskStateError("automatic delivery is not part of M4")
        task = self._load(task_id)
        self._require(task, {"approved"})
        if not task.approver or not task.approved_at or not task.approval_note:
            raise TaskStateError("a task without a recorded owner approval cannot run")
        if not task.approval_digest or task.approval_digest != _scope_digest(task):
            raise TaskStateError(
                "the plan or scope changed after approval; owner re-approval is required"
            )
        profile = self.registry.get(task.project_id)
        self._validate_scope(task, profile)
        self._move(task, "running", actor, "executing approved read-only plan")
        self._save(task, actor, "running")

        failed = False
        for index, request in enumerate(task.tool_requests, start=1):
            name = request["tool"]
            arguments = request.get("args") or {}
            if name not in task.allowed_tools:
                task.evidence.append(
                    {
                        "step": index,
                        "tool": name,
                        "ok": False,
                        "output": "tool is outside the approved task scope",
                        "at": _now(),
                    }
                )
                failed = True
                break
            try:
                result = self.gateway.invoke(
                    name,
                    arguments,
                    project_id=task.project_id,
                    session_id=f"task-{task.task_id}",
                    allowed_paths=task.allowed_paths,
                )
            except (ToolError, ProjectError) as exc:
                task.evidence.append(
                    {"step": index, "tool": name, "ok": False, "output": str(exc), "at": _now()}
                )
                failed = True
                break
            task.evidence.append(
                {
                    "step": index,
                    "tool": name,
                    "ok": result.ok,
                    "truncated": result.truncated,
                    "output": result.output[:MAX_EVIDENCE_CHARS],
                    "at": _now(),
                }
            )
            if not result.ok:
                failed = True
                break

        self._move(
            task,
            "blocked" if failed else "complete",
            actor,
            "a tool refused or failed; no write occurred" if failed else "read-only plan completed",
        )
        self._save(task, actor, task.state)
        return task

    # --- helpers --------------------------------------------------------------

    def _load(self, task_id: str) -> Task:
        return self.store.load(task_id)

    def _require(self, task: Task, allowed) -> None:
        if task.state not in allowed:
            expected = ", ".join(sorted(allowed))
            raise TaskStateError(
                f"task '{task.task_id}' is {task.state}; this operation needs one of: {expected}"
            )

    def _move(self, task: Task, target: str, actor: str, detail: str) -> None:
        if target not in TRANSITIONS[task.state]:
            raise TaskStateError(f"task '{task.task_id}' cannot move from {task.state} to {target}")
        task.note(target, actor, detail)

    def _validate_scope(self, task: Task, profile: ProjectProfile) -> None:
        if task.project_id != profile.project_id:
            raise TaskError("task project does not match the resolved project")
        if task.repository != profile.repository:
            raise TaskError(
                f"task repository '{task.repository}' does not match project '{profile.project_id}'"
            )
        _safe_branch(task.branch, profile)
        _safe_paths(task.allowed_paths)
        if not task.allowed_tools:
            raise TaskError("a task needs at least one allowed tool")
        unknown = [tool for tool in task.allowed_tools if tool not in self.gateway.names()]
        if unknown:
            raise TaskError(f"unknown tools in task scope: {', '.join(unknown)}")
        for request in task.tool_requests:
            if request.get("tool") not in task.allowed_tools:
                raise TaskError(
                    f"tool '{request.get('tool')}' is not in the task's approved tool scope"
                )
            if not isinstance(request.get("args", {}), dict):
                raise TaskError("tool request args must be a mapping")

    def _save(self, task: Task, actor: str, event: str) -> None:
        self.store.save(task)
        if self.audit is not None:
            self.audit.record(
                {
                    "kind": "task",
                    "task": task.task_id,
                    "project": task.project_id,
                    "state": task.state,
                    "event": event,
                    "actor": actor,
                    "branch": task.branch,
                }
            )
