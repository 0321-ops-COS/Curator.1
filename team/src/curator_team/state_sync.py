"""Cross-host task and job state sync: Mac <-> Dell <-> Surface (job 183).

Why this module exists. The task and job stores are per host. Until job 181 the
only cross-host observation was ``online._observe_remote``, and it saw only the
remote jobs the Mac loop itself had launched. A job driven over SSH and folded on
the Dell left the Mac's copy of its task at ``approved``, the Mac had no job
record at all, the three-way agreement could not close, and on Dec 10 the loop
re-dispatched a job that had already folded. Copying records by hand fixed that
day; this is the mechanism that replaces the copying.

What it is:

* **One source of truth per record, merged deterministically.** Each record's
  ``updated_at`` is its version; a terminal state beats a non-terminal one; ties
  are broken by state rank and then by the record's canonical bytes, so every
  host reaches the same winner with no clock-dependent guess.
* **Terminal never regresses.** A folded job or a complete/cancelled task is
  never replaced by an ``approved``/``running`` copy from a stale store.
* **Approved scope is never a sync side effect.** A task's approval digest (the
  exact scope the owner approved) is compared before any merge; a record whose
  scope differs is a named conflict and is left untouched. A scope correction
  stays the deliberate, recorded owner act job 144's correction was.
* **Idempotent.** Re-running sync on converged stores writes nothing: lists are
  unioned by canonical bytes, no history entry is appended twice, and a merged
  record compares equal to itself next pass.
* **One store per kind, named in the report.** Task records live in the
  Curator data dir (``~/.local/share/cos-curator/tasks``) and job records in the
  team data dir (``~/.local/share/cos-team/jobs``); the transport is told both
  paths separately (job 185), so a task read can never land on the
  ``cos-team/tasks`` shadow. Every host entry names the directory each kind was
  read from, and an empty task store beside a readable job store is a named
  warning, not a confident ``tasks=0`` success.
* **Freshness is a fact, not a claim.** Every read is recorded per host with the
  time of the last good sync and the last error. An unreachable host is
  ``unreadable``/``stale`` with its age; it is never presented as live, and the
  loop refuses to dispatch from a store whose sync state is not current.

It reuses job 181's transport instead of building a second one:
``remote_dispatch.SSHTransport`` / ``RemoteLauncher`` (key-only SSH, no
credential stored anywhere) now reads every task/job record and writes one back
with an MD5 check. The sync is a helper to the one Mac loop, like 181's
dispatcher -- never a second picker and never a second store: it merges into the
same task and job stores every surface already reads.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile

from curator.file_modes import chmod_fd
from curator.tasks import TERMINAL_STATES as TASK_TERMINAL_STATES
from curator.tasks import TaskError, scope_digest
from curator_team.build_host import routing_skip_reason
from curator_team.clearing import LANDED_STATES as JOB_LANDED_STATES
from curator_team.clearing import job_folded
from curator_team.contracts import ACTIVE_STATES, canonical, digest, parse_time
from curator_team.contracts import TERMINAL_STATES as JOB_TERMINAL_STATES

# The hosts the Mac loop syncs with. The Surface participates exactly like the
# Dell; whether it can is a live lane answer (job 204), not a constant. When the
# lane is not ready the host is reported as not participating with the probe's
# evidence and age, never as a silent success and never as a reason to guess.
SYNC_HOSTS = ("dell", "surface")
STATE_KINDS = ("tasks", "jobs")
SCHEMA_VERSION = 1
# A sync older than this is stale: the loop cycles every ~2 minutes, so ten
# minutes is several missed cycles, not one slow SSH session.
SYNC_TTL_SECONDS = 600
# Job 360: the Dec 12, 2026 06:31 cycle spent 50+ minutes in the sync, pushing
# 553 records one ssh at a time to the Surface, and never reached its finish.
# A pass now carries an absolute deadline: when it is reached the sync stops
# between records, names how far it got, and leaves the rest for the next pass.
# Nothing is reported as synced, pushed or current that the pass did not reach.
SYNC_DEADLINE_REASON = (
    "the sync deadline passed; the rest of this pass is deferred to the next one"
)
# A host whose copy is mid-write is the authority for that record; the sync does
# not push over it. Terminal records are always pushed, because a fold must
# reach the other stores. A strictly newer local truth (an interrupted job or
# its reopened task) still supersedes the older mid-write copy, so twin truth
# converges both directions.
WRITE_IN_PROGRESS_STATES = ACTIVE_STATES | frozenset({"running"})
# Job 392: a deadline-bounded pass reads candidate-scoped records first:
# every non-terminal task/job plus terminal records updated inside the
# freshness window (a recent fold is exactly what dispatch must not redo).
# The full store still converges on an unbounded pass; a candidate pass
# records candidate freshness only and never claims full-store freshness.
CANDIDATE_TASK_STATES = ("proposed", "planned", "awaiting_approval", "approved", "paused", "running")
CANDIDATE_JOB_STATES = ("authorized", "dispatched", "running", "reported", "retrying", "interrupted")

# The fields an owner approval covers. They are exactly the fields
# ``curator.tasks._scope_digest`` digests; comparing the digest before a merge
# is how "sync never silently changes approved scope/branch/digest" is enforced.
TASK_SCOPE_FIELDS = (
    "project_id",
    "repository",
    "branch",
    "allowed_paths",
    "allowed_tools",
    "plan",
    "acceptance",
    "tool_requests",
)
TASK_APPROVAL_FIELDS = (
    "approver",
    "approval_note",
    "approved_at",
    "approval_digest",
)
# Owner-facing values that ride along with the winning copy. None of them is in
# the approval digest, so taking the winner's value never changes what was
# approved.
TASK_OWNER_FIELDS = (
    "display_name",
    "eta_minutes",
    "eta_at",
    "picked_up_at",
    "depends_on",
    "queue_digest",
    "queue_priority",
    "kind",
    "idea_id",
)

# Job 286: the queue clear of Dec 11, 2026 (16:18-16:33 PT) moved already-folded
# approved tasks to complete on the Mac and the Dell. A sync round brought the
# stale approved copies back, so the queue refilled with work that had landed.
# These are the states a clear sets, and the only history an owner reopen can
# use to undo one. Anything else is a regression and is never applied or pushed.
CLEARED_TASK_STATES = frozenset({"complete", "cancelled", "rejected"})
REOPEN_STATES = frozenset({"approved", "planned", "proposed", "awaiting_approval"})
# The actors whose own history entry is an owner reopen. A clearing actor or a
# sync merge is never one: only the owner can put cleared work back in the queue.
OWNER_ACTORS = frozenset({"owner", "vincent", "maxim"})


class StateSyncError(ValueError):
    """Raised when a sync configuration or record cannot be used."""


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat(timespec="seconds")


def _epoch(stamp: object) -> float | None:
    if not isinstance(stamp, str) or not stamp.strip():
        return None
    try:
        return parse_time(stamp).timestamp()
    except Exception:
        return None


def _later(left: object, right: object) -> str:
    """The later of two ISO stamps; the left one wins a tie (deterministic)."""
    left_epoch, right_epoch = _epoch(left), _epoch(right)
    if right_epoch is None:
        return str(left or "")
    if left_epoch is None or right_epoch > left_epoch:
        return str(right)
    return str(left)


def _earlier(left: object, right: object) -> str:
    left_epoch, right_epoch = _epoch(left), _epoch(right)
    if right_epoch is None:
        return str(left or "")
    if left_epoch is None or right_epoch < left_epoch:
        return str(right)
    return str(left)


def _state_rank(state: object, terminal, order) -> int:
    """A deterministic rank: a terminal state outranks a working one."""
    name = str(state or "")
    if name in terminal:
        return 100 + (order.index(name) if name in order else 0)
    return 0


def _union(primary, secondary) -> list:
    """The two lists, primary order first, deduplicated by canonical bytes."""
    seen: set[str] = set()
    merged: list = []
    for item in list(primary or []) + list(secondary or []):
        key = canonical(item)
        if key in seen:
            continue
        seen.add(key)
        merged.append(copy.deepcopy(item))
    return merged


def _history_entries(record) -> list[dict]:
    """One record's history entries that are readable mappings."""
    history = getattr(record, "history", ())
    if not isinstance(history, (list, tuple)):
        return []
    return [entry for entry in history if isinstance(entry, dict)]


def _last_state_epoch(history, states) -> float | None:
    """The newest time one of ``states`` was recorded in a history, or None."""
    epochs = [
        epoch
        for epoch in (
            _epoch(entry.get("at"))
            for entry in history
            if str(entry.get("state") or "").strip() in states
        )
        if epoch is not None
    ]
    return max(epochs) if epochs else None


def _newest_history_epoch(record) -> float:
    """The newest history time a copy carries; 0.0 when none does."""
    epochs = [
        epoch
        for epoch in (_epoch(entry.get("at")) for entry in _history_entries(record))
        if epoch is not None
    ]
    return max(epochs) if epochs else 0.0


def owner_reopen(record, *, after=None):
    """The newest explicit owner reopen in a copy's history, or ``None`` (job 286).

    A cleared task is only reopened by the owner, and only by a history entry
    the owner wrote (``OWNER_ACTORS``) that records one of ``REOPEN_STATES``
    after a clear the same history records. An owner ``approved`` entry with no
    clear behind it is the original approval, never a reopen.

    ``after`` is the time of the clear it must also be newer than; with no clear
    time any owner entry after this record's own clear counts, because nothing
    in the other history contests it.
    """
    entries = _history_entries(record)
    cleared_at = _last_state_epoch(entries, CLEARED_TASK_STATES)
    if cleared_at is None:
        return None
    best = None
    for entry in entries:
        if str(entry.get("state") or "").strip() not in REOPEN_STATES:
            continue
        if str(entry.get("actor") or "").strip().casefold() not in OWNER_ACTORS:
            continue
        at = _epoch(entry.get("at"))
        if at is None or at <= cleared_at:
            continue
        if after is not None and at <= after:
            continue
        if best is None or at > best[0]:
            best = (at, entry)
    return best[1] if best else None


def _cleared_push_regression(*, host: str, local, theirs) -> str:
    """Why a local task must not be pushed over a cleared host copy, or ``""``.

    Job 286: this is the push direction that put the queue back after the Dec 11
    clear. A host whose copy reads complete/cancelled/rejected is never
    overwritten by an older or stale approved/proposed copy, in either
    direction. The one exception is the owner: a local copy whose history
    records the owner's own reopen after the host's clear is a deliberate act
    and is pushed, exactly as the owner wrote it.
    """
    if theirs is None:
        return ""
    our_state = str(getattr(local, "state", "") or "")
    their_state = str(getattr(theirs, "state", "") or "")
    if their_state not in CLEARED_TASK_STATES or our_state in CLEARED_TASK_STATES:
        return ""
    cleared_epoch = _last_state_epoch(_history_entries(theirs), CLEARED_TASK_STATES)
    if cleared_epoch is None:
        cleared_epoch = _epoch(getattr(theirs, "updated_at", "")) or 0.0
    if owner_reopen(local, after=cleared_epoch) is not None:
        return ""
    if (_epoch(getattr(local, "updated_at", "")) or 0.0) > cleared_epoch:
        # The job 190 correction direction: a newer local copy still reaches a
        # host whose clear it came after. Only the older copy is held back.
        return ""
    return (
        f"the {host} copy is {their_state} (cleared) and the local copy is "
        f"{our_state} with no owner reopen in its history; the stale state was "
        "not pushed over the clear"
    )


def _report_with_fold_last(reports: list) -> list:
    """Keep a folded report last, so ``latest_report`` reads the fold.

    A union of a folded remote copy and a local copy can bury the fold report in
    the middle; the surfaces read the last report, so the fold is moved to the
    end. The operation is stable, which keeps the merge idempotent.
    """
    folded = [item for item in reports if isinstance(item, dict) and item.get("folded") is True]
    if not folded:
        return reports
    rest = [item for item in reports if not (isinstance(item, dict) and item.get("folded") is True)]
    return rest + folded


class MergeDecision:
    """What one merge decided: the record to save, or why nothing was saved."""

    __slots__ = ("record", "action", "reason")

    def __init__(self, record, action: str, reason: str):
        self.record = record
        self.action = action  # adopted | kept | unchanged | conflict
        self.reason = reason

    def to_dict(self) -> dict:
        return {"action": self.action, "reason": self.reason}


# -- deterministic record merges ---------------------------------------------


def merge_task(local, remote, *, host: str):
    """Merge one remote task copy into the local one (job 183).

    The rules, in the order they are applied:

    1. identical records are unchanged (idempotency);
    2. a locally approved record whose remote copy has a different scope (or
       whose own digest no longer matches its scope) is a conflict: nothing is
       merged, so an approval is never widened, narrowed or rewritten;
    3. a terminal local state never regresses from a non-terminal remote copy;
    4. a terminal remote state wins over a non-terminal local one (the wound:
       a Dell fold must reach the Mac);
    5. otherwise the later ``updated_at`` wins, then the higher state rank, then
       the canonical bytes -- no host and no clock can decide differently.
    """
    if canonical(local.to_dict()) == canonical(remote.to_dict()):
        return MergeDecision(None, "unchanged", "the records already agree")

    if local.approval_digest:
        local_scope = scope_digest(local)
        if local_scope != local.approval_digest:
            return MergeDecision(
                None,
                "conflict",
                "the local approval digest does not match its own scope; nothing was merged",
            )
        if scope_digest(remote) != local_scope:
            return MergeDecision(
                None,
                "conflict",
                f"the {host} copy has a different approved scope (branch, paths or digest); "
                "sync never changes an approved task's scope",
            )

    local_terminal = local.state in TASK_TERMINAL_STATES
    remote_terminal = remote.state in TASK_TERMINAL_STATES
    local_epoch = _epoch(local.updated_at) or 0.0
    remote_epoch = _epoch(remote.updated_at) or 0.0
    if local_terminal and not remote_terminal:
        # Job 286: a cleared task (complete/cancelled/rejected) is monotonic. The
        # Dec 11 stale approved copies had a later stamp but no owner act behind
        # them, and reading that as newer put 32-33 finished tasks back in the
        # queue. Only an owner reopen recorded after the clear may undo it.
        reopen = owner_reopen(
            remote,
            after=_last_state_epoch(_history_entries(local), CLEARED_TASK_STATES),
        )
        if reopen is None:
            return MergeDecision(
                None,
                "kept",
                f"the local task is {local.state} (terminal); the {host} copy says "
                f"{remote.state} with no owner reopen in its history, so it does "
                "not regress it",
            )
        take_remote = True
    elif remote_terminal and not local_terminal:
        # Job 200: only a landed fold closes a task from an older copy. A
        # non-landed terminal state (cancelled/blocked/rejected) that is not
        # strictly newer than the local correction is an artifact — the shape
        # where a sync overwrote job 190's manual repair — so it is held back
        # and named, never applied backwards.
        if str(remote.state) != "complete" and remote_epoch <= local_epoch:
            return MergeDecision(
                None,
                "held",
                (
                    f"the {host} copy was {remote.state} at {remote.updated_at}, no newer "
                    f"than the local {local.state} at {local.updated_at}; the older "
                    "artifact was not applied and the local corrected state stands"
                ),
            )
        take_remote = True
    else:
        if remote_epoch != local_epoch:
            take_remote = remote_epoch > local_epoch
        else:
            # Job 286: with equal stamps the newer history wins. The history is
            # the record of what happened; a copy still carrying an older one is
            # the older copy, whatever its state rank.
            local_history = _newest_history_epoch(local)
            remote_history = _newest_history_epoch(remote)
            if remote_history != local_history:
                take_remote = remote_history > local_history
            else:
                order = ("complete", "cancelled", "blocked", "rejected")
                local_rank = _state_rank(local.state, TASK_TERMINAL_STATES, order)
                remote_rank = _state_rank(remote.state, TASK_TERMINAL_STATES, order)
                if remote_rank != local_rank:
                    take_remote = remote_rank > local_rank
                else:
                    take_remote = canonical(remote.to_dict()) > canonical(local.to_dict())
    if not take_remote:
        return MergeDecision(
            None,
            "kept",
            f"the local copy is newer or equal; the {host} copy was not applied",
        )

    merged = copy.deepcopy(local)
    merged.state = remote.state
    # 813/816: a remote ev0-complete copy never closes a local approved
    # task; the union evidence must qualify (probe/live/review PASS,
    # post-reopen) or the merge is held by name.
    if merged.state == "complete" and local.state != "complete":
        from curator.tasks import qualifying_evidence
        probe = copy.deepcopy(merged)
        probe.evidence = _union(remote.evidence, local.evidence)
        probe.history = _union(remote.history, local.history)
        if qualifying_evidence(probe) is None:
            return MergeDecision(
                None,
                "held",
                f"evidence gate 813/816: the {host} copy is complete with "
                "no qualifying probe/live evidence; local "
                f"{local.state} stands until Melisa verifies live",
            )
    merged.updated_at = _later(local.updated_at, remote.updated_at)
    merged.created_at = _earlier(local.created_at, remote.created_at)
    merged.history = _union(remote.history, local.history)
    merged.evidence = _union(remote.evidence, local.evidence)
    merged.rejection_reason = remote.rejection_reason or local.rejection_reason
    for name in TASK_OWNER_FIELDS:
        setattr(merged, name, copy.deepcopy(getattr(remote, name)))
    if not local.approval_digest:
        # Nothing was approved locally, so adopting the approved scope changes
        # no approval; this is the forward direction of an approval, not a
        # silent edit of one.
        for name in TASK_SCOPE_FIELDS + TASK_APPROVAL_FIELDS:
            setattr(merged, name, copy.deepcopy(getattr(remote, name)))
    if canonical(merged.to_dict()) == canonical(local.to_dict()):
        return MergeDecision(None, "unchanged", "the merge would not change the local record")
    detail = (
        f"the {host} copy was {remote.state} at {remote.updated_at}; "
        f"the local copy was {local.state}"
    )
    return MergeDecision(merged, "adopted", detail)


def _fold_head(job) -> str:
    reports = getattr(job, "reports", []) if isinstance(getattr(job, "reports", []), list) else []
    for report in reversed(reports):
        if isinstance(report, dict) and str(report.get("head_sha") or "").strip():
            return str(report["head_sha"]).strip()
    return ""


def merge_job(local, remote, *, host: str):
    """Merge one remote job copy into the local one (job 183).

    A folded remote copy always wins over a non-folded local one and carries its
    head SHA with it. A folded local copy never loses to a stale non-folded
    remote one. Two folded copies keep the one that names a head SHA; otherwise
    ``updated_at``, state rank and canonical bytes decide, as for tasks. The
    job's ``spec`` is its authorization: two different specs are a conflict, and
    the local authorization is kept.
    """
    if canonical(local.to_dict()) == canonical(remote.to_dict()):
        return MergeDecision(None, "unchanged", "the records already agree")
    if canonical(local.spec) != canonical(remote.spec):
        return MergeDecision(
            None,
            "conflict",
            f"the {host} record for {local.job_id} is a different authorization; "
            "the local record was kept",
        )

    local_folded = job_folded(local)
    remote_folded = job_folded(remote)
    if local_folded and not remote_folded:
        return MergeDecision(
            None,
            "kept",
            f"the local job is folded; the {host} copy ({remote.state}) does not regress it",
        )
    if remote_folded and not local_folded:
        take_remote = True
    else:
        local_epoch = _epoch(local.updated_at) or 0.0
        remote_epoch = _epoch(remote.updated_at) or 0.0
        # Job 200: an older non-landed terminal copy (failed/cancelled/blocked)
        # never replaces a newer live or corrected local state. That artifact is
        # exactly what curator-clear cancelled live builds on (job 164 read
        # cancelled while Dan was building).
        if (
            str(remote.state) in JOB_TERMINAL_STATES
            and str(remote.state) not in JOB_LANDED_STATES
            and str(local.state) not in JOB_TERMINAL_STATES
            and remote_epoch <= local_epoch
        ):
            return MergeDecision(
                None,
                "held",
                (
                    f"the {host} copy was {remote.state} at {remote.updated_at}, no newer "
                    f"than the local {local.state} at {local.updated_at}; the older "
                    "artifact was not applied and the local corrected state stands"
                ),
            )
        local_head, remote_head = _fold_head(local), _fold_head(remote)
        if local_head and not remote_head:
            take_remote = False
        elif remote_head and not local_head:
            take_remote = True
        else:
            if remote_epoch != local_epoch:
                take_remote = remote_epoch > local_epoch
            else:
                order = ("folded", "accepted", "cancelled", "rejected", "failed", "blocked")
                local_rank = _state_rank(local.state, JOB_TERMINAL_STATES, order)
                remote_rank = _state_rank(remote.state, JOB_TERMINAL_STATES, order)
                if remote_rank != local_rank:
                    take_remote = remote_rank > local_rank
                else:
                    take_remote = canonical(remote.to_dict()) > canonical(local.to_dict())
    if not take_remote:
        return MergeDecision(
            None,
            "kept",
            f"the local job is newer or already folded; the {host} copy was not applied",
        )

    merged = copy.deepcopy(local)
    merged.state = remote.state
    merged.updated_at = _later(local.updated_at, remote.updated_at)
    merged.created_at = _earlier(local.created_at, remote.created_at)
    merged.attempts = max(int(local.attempts or 0), int(remote.attempts or 0))
    merged.task_plan = copy.deepcopy(remote.task_plan or local.task_plan)
    merged.review = copy.deepcopy(remote.review if remote.review is not None else local.review)
    merged.reports = _report_with_fold_last(_union(remote.reports, local.reports))
    merged.evidence = _union(remote.evidence, local.evidence)
    merged.history = _union(remote.history, local.history)
    merged.runs = _union(remote.runs, local.runs)
    merged.worktree = str(remote.worktree or local.worktree)
    if canonical(merged.to_dict()) == canonical(local.to_dict()):
        return MergeDecision(None, "unchanged", "the merge would not change the local record")
    head = _fold_head(merged)
    detail = (
        f"the {host} copy was {remote.state} at {remote.updated_at}"
        + (f" with head {head[:12]}" if head else "")
        + f"; the local copy was {local.state}"
    )
    return MergeDecision(merged, "adopted", detail)


# -- per-host sync freshness -------------------------------------------------


class SyncStateStore:
    """The durable record of what each host's last sync saw (job 183).

    ``last_ok`` is only written by a successful read of that host's stores, so
    an unreachable host keeps its last good time and its age; there is no path
    that turns a failure into a fresh reading.
    """

    def __init__(self, path):
        self.path = Path(path)

    def load(self) -> dict:
        try:
            # Job 360: a state file written with a UTF-8 BOM (a Windows host
            # writes one) still loads; it is not a reason to forget every host.
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        hosts = raw.get("hosts")
        return hosts if isinstance(hosts, dict) else {}

    def _write(self, hosts: dict) -> None:
        payload = json.dumps(
            {"schema": SCHEMA_VERSION, "hosts": hosts},
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temp_name = tempfile.mkstemp(prefix=".sync-state-", dir=self.path.parent, text=True)
        try:
            chmod_fd(fd)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self.path)
        except BaseException:
            Path(temp_name).unlink(missing_ok=True)
            raise

    def _entry(self, hosts: dict, host: str) -> dict:
        value = hosts.get(host)
        return dict(value) if isinstance(value, dict) else {}

    def record(self, host: str, *, at: str, outcome: str, **detail) -> dict:
        hosts = self.load()
        entry = self._entry(hosts, host)
        entry.update({name: detail[name] for name in detail if detail[name] is not None})
        entry["last_attempt"] = at
        entry["last_outcome"] = outcome
        if outcome == "synced":
            entry["last_ok"] = at
            entry["candidate_last_ok"] = at
            entry["last_error"] = ""
        elif outcome == "candidate_synced":
            entry["candidate_last_ok"] = at
            entry["last_error"] = ""
        else:
            entry["last_error"] = str(detail.get("error") or entry.get("last_error") or "")[:400]
        hosts[host] = entry
        try:
            self._write(hosts)
        except OSError:
            pass
        return entry

    def record_ok(self, host: str, *, at: str, **detail) -> dict:
        return self.record(host, at=at, outcome="synced", **detail)

    def record_failure(self, host: str, *, at: str, error: str) -> dict:
        return self.record(host, at=at, outcome="unreadable", error=error)

    def record_skipped(self, host: str, *, at: str, reason: str) -> dict:
        return self.record(host, at=at, outcome="not_participating", error=reason)

    def freshness(self, host: str, *, clock=None, ttl_seconds: int = SYNC_TTL_SECONDS) -> dict:
        entry = self._entry(self.load(), host)
        if clock is None:
            now = datetime.now(timezone.utc).timestamp()
        else:
            now = float(clock() if callable(clock) else clock)
        last_ok = str(entry.get("last_ok") or "")
        last_attempt = str(entry.get("last_attempt") or "")
        age = None
        parsed = _epoch(last_ok)
        if parsed is not None:
            age = max(0, int(now - parsed))
        failed_now = (
            str(entry.get("last_outcome") or "") == "unreadable"
            and not last_ok
        ) or (
            str(entry.get("last_outcome") or "") == "unreadable"
            and (last_attempt or "") >= last_ok
        )
        if failed_now:
            was = f"last good sync {age}s ago" if age is not None else "no successful sync has been recorded"
            return {
                "host": host,
                "state": "unreadable",
                "age_seconds": age,
                "last_ok": last_ok,
                "detail": (
                    f"the {host} is not answering ({entry.get('last_error') or 'no reason recorded'}); "
                    f"{was}"
                ),
            }
        if not last_ok:
            return {
                "host": host,
                "state": "unknown",
                "age_seconds": None,
                "last_ok": "",
                "detail": (
                    "no cross-host sync has been recorded for this host"
                    + (f": {entry.get('last_error')}" if entry.get("last_error") else "")
                ),
            }
        if age is not None and age > int(ttl_seconds):
            return {
                "host": host,
                "state": "stale",
                "age_seconds": age,
                "last_ok": last_ok,
                "detail": (
                    f"last good sync was {age}s ago (stale after {int(ttl_seconds)}s)"
                ),
            }
        return {
            "host": host,
            "state": "fresh",
            "age_seconds": age,
            "last_ok": last_ok,
            "detail": f"last good sync {age if age is not None else '?'}s ago",
        }

    def candidate_fresh(self, host: str, *, clock=None, ttl_seconds: int = SYNC_TTL_SECONDS) -> bool:
        """Job 392: candidate-scoped sync inside the TTL proves dispatch truth."""
        entry = self._entry(self.load(), host)
        parsed = _epoch(str(entry.get("candidate_last_ok") or ""))
        if parsed is None:
            return False
        now = float(clock() if callable(clock) else clock) if clock is not None else datetime.now(timezone.utc).timestamp()
        return 0 <= now - parsed <= int(ttl_seconds)

    def snapshot(self, hosts, *, clock=None, ttl_seconds: int = SYNC_TTL_SECONDS) -> list[dict]:
        return [
            self.freshness(host, clock=clock, ttl_seconds=ttl_seconds)
            for host in hosts
        ]


def sync_freshness(data_dir, *, clock=None, stale_after: int = SYNC_TTL_SECONDS) -> list[dict]:
    """The sync freshness rows a status panel can show; empty until sync runs.

    A host with no state file is not reported: no sync claim exists yet, so the
    panel must not invent a green row or a failing one. Once a host is recorded,
    its state is fresh, stale or unreadable with its age.
    """
    if data_dir is None:
        return []
    path = Path(data_dir) / "sync" / "state.json"
    if not path.is_file():
        return []
    store = SyncStateStore(path)
    return store.snapshot(sorted(store.load()), clock=clock, ttl_seconds=stale_after)


# -- the sync itself ---------------------------------------------------------


def task_payload(task) -> bytes:
    """A task record exactly as the local ``TaskStore`` saves it."""
    return json.dumps(task.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")


def job_payload(job) -> bytes:
    """A job record exactly as the local ``JobStore`` saves it."""
    return json.dumps(job.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")


def _strictly_newer(*, local, theirs) -> bool:
    """True when the local copy's stamp is strictly newer than the host copy."""
    local_epoch = _epoch(getattr(local, "updated_at", "")) or 0.0
    theirs_epoch = _epoch(getattr(theirs, "updated_at", "")) or 0.0
    return local_epoch > theirs_epoch


def _push_regression(*, host: str, local, theirs, terminal, landed) -> str:
    """Why this push must not overwrite the host's copy, or ``""`` (job 200).

    An older local terminal-but-not-landed record (a ``failed``/``cancelled``
    adapter artifact) must never be written over a newer copy that reads
    building: that is the same overwrite in the other direction. A fold
    (``complete``/``folded``/``accepted``) is still pushed, because a landed
    fold must reach every host.
    """
    if theirs is None:
        return ""
    their_state = str(getattr(theirs, "state", "") or "")
    our_state = str(getattr(local, "state", "") or "")
    if our_state not in terminal or our_state in landed:
        return ""
    if their_state in terminal:
        return ""
    theirs_epoch = _epoch(getattr(theirs, "updated_at", "")) or 0.0
    ours_epoch = _epoch(getattr(local, "updated_at", "")) or 0.0
    if theirs_epoch <= ours_epoch:
        return ""
    return (
        f"the local copy is {our_state} at {getattr(local, 'updated_at', '')} and the "
        f"{host} copy is {their_state} at {getattr(theirs, 'updated_at', '')}, which is "
        "newer; the older local copy was not pushed over it"
    )


# -- Job 476: the overall list as pullable supply to the Surface ------------
#
# The Surface runs its own Melisa and pulls from the same overall approved list
# as the Mac and the Dell. This is that list's supply view: one canonical entry
# per task, approved records only, the four states an owner ends or parks work
# in excluded by name, a live claim held by another host excluded (one claim
# fleet-wide), app/iOS work kept on the Mac, and every record's age named with
# a stale threshold. The same input always produces the same digest, and a
# push writes only the records the host does not already hold.
SUPPLY_HOST = "surface"
SUPPLY_EXCLUDED_STATES = ("complete", "cancelled", "paused", "superseded")
SUPPLY_STALE_SECONDS = SYNC_TTL_SECONDS


def _supply_field(task, name: str, default=None):
    if isinstance(task, dict):
        return task.get(name, default)
    return getattr(task, name, default)


def _supply_record(task) -> dict:
    """One task as a plain dict, whether it is a record or a mapping."""
    if isinstance(task, dict):
        return dict(task)
    to_dict = getattr(task, "to_dict", None)
    if callable(to_dict):
        try:
            value = to_dict()
        except Exception:
            return {}
        return dict(value) if isinstance(value, dict) else {}
    return {}


def _supply_now(now) -> float:
    if now is None:
        return float(datetime.now(timezone.utc).timestamp())
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return float(now)
    stamp = _epoch(now)
    return stamp if stamp is not None else float(datetime.now(timezone.utc).timestamp())


def pullable_supply(
    tasks,
    *,
    host: str = SUPPLY_HOST,
    claims=None,
    now=None,
    stale_after: int = SUPPLY_STALE_SECONDS,
) -> dict:
    """The overall approved list as pullable supply for one host (job 476).

    ``tasks`` is the overall list, in queue order. A task id appears once: the
    canonical record with the later ``updated_at`` wins, and equal stamps are
    decided by their canonical bytes, so two runs never disagree. A record that
    is not ``approved`` is not supply; ``complete``, ``cancelled``, ``paused``
    and ``superseded`` are counted in ``excluded`` and named in ``skips``. A
    live claim held by another host is a named ``claim-held`` skip (one claim
    fleet-wide), and a claim this host already holds reads ``already-pulled``.
    App/iOS work carries the standing Mac-only routing reason. Every entry
    names its age in seconds and whether it is older than ``stale_after``; an
    age that cannot be read is named too, never guessed.

    Nothing is written here. ``digest`` covers the pullable records only, so
    the same list produces the same digest on every host.
    """
    name = str(host or SUPPLY_HOST).strip().lower()
    moment = _supply_now(now)
    threshold = max(0, int(stale_after))

    winners: dict[str, tuple] = {}
    bad: list[dict] = []
    for task in tasks or ():
        record = _supply_record(task)
        task_id = str(record.get("task_id") or "").strip()
        if not task_id:
            bad.append({"code": "record", "reason": "a supply record has no task id"})
            continue
        stamp = _epoch(str(record.get("updated_at") or ""))
        rank = (stamp if stamp is not None else float("-inf"), canonical(record))
        current = winners.get(task_id)
        if current is None or rank > current[0]:
            winners[task_id] = (rank, record)

    excluded: dict[str, int] = {}
    supply: list[dict] = []
    skips: list[dict] = list(bad)
    stale: list[str] = []
    records: dict[str, dict] = {}
    for task_id in sorted(winners):
        record = winners[task_id][1]
        state = str(record.get("state") or "").strip().lower()
        if state in SUPPLY_EXCLUDED_STATES:
            excluded[state] = excluded.get(state, 0) + 1
            skips.append(
                {
                    "task_id": task_id,
                    "code": "excluded",
                    "reason": (
                        f"its state is {state}; {state} work is excluded from pullable "
                        "supply"
                    ),
                }
            )
            continue
        if state != "approved":
            label = state or "unknown"
            excluded[label] = excluded.get(label, 0) + 1
            skips.append(
                {
                    "task_id": task_id,
                    "code": "not-approved",
                    "reason": (
                        f"its state is {label}; only an approved task is pullable supply"
                    ),
                }
            )
            continue
        if not str(record.get("approval_digest") or "").strip():
            excluded["unapproved"] = excluded.get("unapproved", 0) + 1
            skips.append(
                {
                    "task_id": task_id,
                    "code": "approval",
                    "reason": "it carries no owner approval digest, so it is not authorized supply",
                }
            )
            continue
        if claims is not None:
            try:
                holder = claims.holder(task_id, now=moment)
            except TypeError:
                holder = claims.holder(task_id)
            except Exception as exc:
                holder = {
                    "state": "unreadable",
                    "reason": f"{type(exc).__name__}: {exc}"[:200],
                }
            holder = holder if isinstance(holder, dict) else {}
            if str(holder.get("state") or "") == "unreadable":
                skips.append(
                    {
                        "task_id": task_id,
                        "code": "claim-unreadable",
                        "reason": str(holder.get("reason") or "its claim could not be read"),
                    }
                )
                continue
            if holder and not holder.get("expired"):
                holder_host = str(holder.get("host") or "").strip().lower()
                if holder_host and holder_host != name:
                    skips.append(
                        {
                            "task_id": task_id,
                            "code": "claim-held",
                            "reason": (
                                f"it is already claimed by {holder_host} until "
                                f"{holder.get('expires_iso') or 'an unrecorded time'}; one "
                                "claim is held fleet-wide"
                            ),
                        }
                    )
                    continue
                if holder_host == name:
                    skips.append(
                        {
                            "task_id": task_id,
                            "code": "already-pulled",
                            "reason": (
                                f"the {name} already holds the claim on it, so it is not "
                                "offered again"
                            ),
                        }
                    )
                    continue
        routing = routing_skip_reason(name, _SupplyView(record))
        if routing:
            skips.append({"task_id": task_id, "code": "routing", "reason": routing})
            continue
        updated_at = str(record.get("updated_at") or "")
        stamp = _epoch(updated_at)
        age = int(max(0, moment - stamp)) if stamp is not None else None
        entry = {
            "task_id": task_id,
            "project_id": str(record.get("project_id") or ""),
            "branch": str(record.get("branch") or ""),
            "title": str(record.get("title") or ""),
            "display_name": str(record.get("display_name") or ""),
            "state": state,
            "updated_at": updated_at,
            "age_seconds": age,
            "stale": bool(age is not None and age > threshold),
            "stale_after_seconds": threshold,
        }
        if age is None:
            entry["age_reason"] = (
                "its record carries no readable updated_at, so its age is unknown"
            )
        elif entry["stale"]:
            stale.append(task_id)
            entry["age_reason"] = (
                f"its record is {age}s old; supply older than {threshold}s is named stale"
            )
        supply.append(entry)
        records[task_id] = record

    body = {task_id: records[task_id] for task_id in sorted(records)}
    reason = (
        f"the overall approved list gives the {name} {len(supply)} pullable task(s)"
    )
    if excluded:
        reason += "; excluded " + ", ".join(
            f"{state} {count}" for state, count in sorted(excluded.items())
        )
    if stale:
        reason += f"; {len(stale)} stale record(s) named"
    if skips:
        reason += f"; {len(skips)} skip(s) named"
    return {
        "job": "476",
        "host": name,
        "at": _iso(moment),
        "count": len(supply),
        "supply": supply,
        "records": body,
        "excluded": excluded,
        "skips": skips,
        "stale": stale,
        "stale_after_seconds": threshold,
        "digest": digest([body[task_id] for task_id in sorted(body)]),
        "reason": reason,
    }


class _SupplyView:
    """The routing facts of one supply record, read like a task record."""

    def __init__(self, record: dict):
        self.task_id = str(record.get("task_id") or "")
        self.project_id = str(record.get("project_id") or "")
        self.branch = str(record.get("branch") or "")
        self.title = str(record.get("title") or "")
        self.display_name = str(record.get("display_name") or "")
        paths = record.get("allowed_paths") or ()
        self.allowed_paths = [str(item) for item in paths]
        spec = record.get("spec")
        self.spec = spec if isinstance(spec, dict) else {}


class SupplySync:
    """Push the pullable supply for one host, writing only what changed.

    The host's task store is read once per push. A record whose canonical form
    the host already holds is counted ``unchanged`` and not written, so a second
    push of the same list writes nothing. A host that cannot be read is named
    and nothing is written to it; a write that fails is named and retried next
    cycle. Only the pullable records are ever written: excluded work never
    reaches the host through this path.
    """

    def __init__(
        self,
        tasks,
        remote,
        *,
        host: str = SUPPLY_HOST,
        claims=None,
        clock=None,
        stale_after: int = SUPPLY_STALE_SECONDS,
    ):
        self.tasks = tasks
        self.remote = remote
        self.host = str(host or SUPPLY_HOST).strip().lower()
        self.claims = claims
        self.clock = clock or (lambda: datetime.now(timezone.utc).timestamp())
        self.stale_after = int(stale_after)

    def _all_tasks(self) -> list:
        reader = getattr(self.tasks, "all", None)
        if callable(reader):
            return list(reader())
        return list(self.tasks or ())

    def view(self) -> dict:
        return pullable_supply(
            self._all_tasks(),
            host=self.host,
            claims=self.claims,
            now=float(self.clock()),
            stale_after=self.stale_after,
        )

    def _held(self) -> tuple[dict[str, str] | None, str]:
        """The host's task records by canonical form, or a named refusal."""
        reader = getattr(self.remote, "read_state", None)
        if not callable(reader):
            return None, "this remote helper cannot read the host's task store"
        try:
            try:
                value = reader(self.host, "tasks")
            except TypeError:
                value = reader(self.host, kind="tasks")
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"[:300]
        if not isinstance(value, tuple) or len(value) != 2:
            return None, "the host read returned no answer"
        body, problem = value
        if body is None:
            return None, str(problem or "the host did not answer")[:300]
        records = body.get("records") if isinstance(body, dict) else None
        if not isinstance(records, list):
            return None, "the host read carried no task list"
        held: dict[str, str] = {}
        for raw in records:
            record = _supply_record(raw)
            task_id = str(record.get("task_id") or "").strip()
            if task_id:
                held[task_id] = canonical(record)
        return held, ""

    def push(self) -> dict:
        view = self.view()
        held, problem = self._held()
        answer = {
            "job": "476",
            "host": self.host,
            "view": view,
            "pushed": [],
            "unchanged": 0,
            "errors": [],
            "read": problem,
        }
        if held is None:
            answer["reason"] = (
                f"the {self.host} supply was not pushed: {problem or 'the host did not answer'}; "
                "nothing was written and the next cycle retries"
            )
            return answer
        for task_id in sorted(view["records"]):
            record = view["records"][task_id]
            key = canonical(record)
            if held.get(task_id) == key:
                answer["unchanged"] += 1
                continue
            payload = json.dumps(
                record, ensure_ascii=False, indent=2
            ).encode("utf-8")
            try:
                self.remote.write_record(self.host, "tasks", task_id, payload)
            except Exception as exc:
                answer["errors"].append(
                    {
                        "task_id": task_id,
                        "error": f"{type(exc).__name__}: {exc}"[:300],
                    }
                )
                continue
            held[task_id] = key
            answer["pushed"].append(task_id)
        answer["reason"] = (
            f"the {self.host} supply has {view['count']} pullable task(s); "
            f"{len(answer['pushed'])} written and {answer['unchanged']} already held"
        )
        if answer["errors"]:
            answer["reason"] += f"; {len(answer['errors'])} write(s) failed and retry next cycle"
        return answer


class StateSync:
    """Pull each host's records, merge them locally, then push the truth back.

    One driver (the Mac loop) keeps all three stores converged: a fold on the
    Dell is adopted on the Mac and pushed back to any host whose copy is behind,
    and a Mac fold reaches the Dell the same way. The merge half is what makes
    the order safe; the push half is what makes the reverse direction real
    without a loop on every host. Every read is recorded in the state store, so
    the loop can refuse to dispatch from a store it cannot prove is current.
    """

    def __init__(
        self,
        *,
        tasks,
        jobs,
        remote,
        host: str = "mac",
        hosts=SYNC_HOSTS,
        state=None,
        clock=None,
        ttl_seconds: int = SYNC_TTL_SECONDS,
        write_back: bool = True,
        deadline: float | None = None,
    ):
        self.tasks = tasks
        self.jobs = jobs
        self.remote = remote
        self.host = str(host or "mac").strip().lower()
        self.hosts = tuple(str(name).strip().lower() for name in hosts if str(name).strip())
        self.state = state or SyncStateStore(Path(getattr(tasks, "directory", ".")) / "sync-state.json")
        self.clock = clock or (lambda: datetime.now(timezone.utc).timestamp())
        self.ttl_seconds = int(ttl_seconds)
        self.write_back = bool(write_back)
        # Job 360: an absolute epoch bound on one pass. ``None`` keeps a manual
        # run (``curator-team sync-state``) unbounded, as it was before.
        self.deadline = None if deadline is None else float(deadline)
        self.supports_deadline = True

    # -- gates ---------------------------------------------------------------

    def not_participating(self, host: str) -> str:
        """The plain reason this host is not syncing, or ``""``.

        Job 217: participation is "can its records be read", not "can it
        launch". The two are different facts: a Surface whose Windows launch
        lane is not ready can still have built jobs by hand (202/203), and its
        task/job store is exactly where those completions live. Asking the
        launch gate here hid every such record and left the loop offering work
        already done. So the read capability is asked first
        (:meth:`RemoteLauncher.read_refusal`); a transport that has only the
        launch refusal answers with that, as before.
        """
        reader = getattr(self.remote, "read_refusal", None)
        if callable(reader):
            try:
                return str(reader(host) or "")
            except Exception:
                return "the host's readable state could not be read"
        refusal = getattr(self.remote, "refusal", None)
        if callable(refusal):
            try:
                return str(refusal(host) or "")
            except Exception:
                return "the host's participation could not be read"
        return ""

    def _read_claims(self, host: str, *, jobs_dir: str) -> dict:
        """This host's live launch claims, read once per pass (job 217).

        A claim is written before any side effect, so it is the earliest evidence
        a host holds work. It is read here — like the stores, and not behind the
        launch lane — and reported with the directory it came from, each live
        claim's host/task id/state/claimed_at and the age of its last beat. An
        unreadable claim set is ``readable: false`` with the reason, never a
        confident empty list.
        """
        now = float(self.clock())
        read_at = _iso(now)
        source = f"{str(jobs_dir).rstrip('/')}/claims" if jobs_dir else ""
        reader = getattr(self.remote, "read_claims", None)
        if not callable(reader):
            return {
                "readable": False,
                "source": source,
                # Job 270: an unread claim set has no count. ``0`` here was the
                # shape that read as "the host owns nothing" while its worktrees
                # were building; ``None`` reads as unknown everywhere.
                "count": None,
                "live": [],
                "error": "this remote helper cannot read launch claims",
                "read_at": read_at,
            }
        try:
            value = reader(host)
        except Exception as exc:
            value = (None, f"{type(exc).__name__}: {exc}"[:300])
        if not isinstance(value, tuple) or len(value) != 2:
            value = (None, "the claims read returned no answer")
        records, problem = value
        if records is None:
            return {
                "readable": False,
                "source": source,
                "count": None,
                "live": [],
                "error": str(problem or "the host did not answer")[:300],
                "read_at": read_at,
            }
        live: list[dict] = []
        for raw in records:
            if not isinstance(raw, dict):
                continue
            state = str(raw.get("state") or "live").strip().lower()
            if state != "live":
                continue
            claimed_at = str(raw.get("claimed_at") or "")
            beat = _epoch(str(raw.get("heartbeat_at") or claimed_at))
            live.append(
                {
                    "host": host,
                    "task_id": str(raw.get("task_id") or ""),
                    "job_id": str(raw.get("job_id") or ""),
                    "state": state,
                    "kind": str(raw.get("kind") or ""),
                    "owner": str(raw.get("owner") or ""),
                    "claimed_at": claimed_at,
                    "age_seconds": max(0, int(now - beat)) if beat else None,
                }
            )
        live.sort(key=lambda item: (item["task_id"], item["claimed_at"]))
        return {
            "readable": True,
            "source": source,
            "count": len(records),
            "live": live,
            "error": "",
            "read_at": read_at,
        }

    def dispatch_gate(self, *, clock=None, hosts=None) -> list[str]:
        """Every participating host whose state is not current, in plain words.

        A host that is not participating (its live lane probe says it cannot
        launch) is not a reason to stop dispatching: nothing can fold there. A
        participating host that is unreadable, stale or never synced is -- the
        loop must not dispatch from a store whose truth it cannot prove.
        """
        problems: list[str] = []
        wanted = None if hosts is None else {str(h).strip().lower() for h in hosts}
        for name in self.hosts:
            if name == self.host:
                continue
            if wanted is not None and name not in wanted:
                continue
            if self.not_participating(name):
                continue
            fresh = self.state.freshness(name, clock=clock or self.clock, ttl_seconds=self.ttl_seconds)
            if fresh["state"] != "fresh" and not self.state.candidate_fresh(
                name, clock=clock or self.clock, ttl_seconds=self.ttl_seconds
            ):
                problems.append(f"{name}: {fresh['detail']}")
        return problems

    # -- Job 476: the overall list as pullable supply ------------------------

    def supply_view(
        self,
        host: str = SUPPLY_HOST,
        *,
        claims=None,
        clock=None,
        stale_after: int = SUPPLY_STALE_SECONDS,
    ) -> dict:
        """This host's view of the overall approved list (job 476)."""
        moment = (clock or self.clock)()
        return pullable_supply(
            self.tasks.all(),
            host=host,
            claims=claims,
            now=moment,
            stale_after=stale_after,
        )

    def push_supply(
        self,
        host: str = SUPPLY_HOST,
        *,
        claims=None,
        clock=None,
        stale_after: int = SUPPLY_STALE_SECONDS,
    ) -> dict:
        """Write the pullable supply to one host, idempotently (job 476)."""
        return SupplySync(
            self.tasks,
            self.remote,
            host=host,
            claims=claims,
            clock=clock or self.clock,
            stale_after=stale_after,
        ).push()

    # -- one pass ------------------------------------------------------------

    def _expired(self, stop_at: float | None, clock=None) -> bool:
        """Whether the pass has reached its deadline (job 360)."""
        if stop_at is None:
            return False
        now = clock or self.clock
        return float(now()) >= float(stop_at)

    def sync(self, *, deadline=None, clock=None) -> dict:
        """One pass, bounded by ``deadline`` (jobs 341 and 360).

        Per-host failures are reported, never raised.

        Job 341: ``deadline`` (an epoch, read with ``clock``) bounds the pass so
        it cannot spend the loop's reserved time before the pickup. The bound is
        checked between hosts and between records, so the work already done is
        kept and every host or record not reached is named in ``deferred`` with
        the reason. A deferred host keeps the state it already had: nothing is
        reported as synced when it was not read, and nothing is called stale
        because the pass ran out of time.

        Job 360: a constructor ``deadline`` is the default bound, the pass
        reports ``deadline``/``deadline_reached``, and a host the bound did not
        reach is recorded unreadable, so the pickup gate never reads a
        half-finished pass as a current store.
        """
        now = clock or self.clock
        at = _iso(now())
        stop_at = self.deadline if deadline is None else float(deadline)
        report: dict = {
            "at": at,
            "host": self.host,
            "hosts": {},
            "applied": [],
            "kept": 0,
            "unchanged": 0,
            "held": [],
            "protected": [],
            "conflicts": [],
            "pushed": [],
            "errors": [],
            "warnings": [],
            # Job 341 + 360: what the deadline kept out, by host and by record,
            # and the absolute bound it stopped at, so a partial pass is never
            # read as a converged store.
            "deferred": [],
            "deferred_reason": "",
            "deadline": _iso(stop_at) if stop_at is not None else "",
            "deadline_reached": False,
        }

        def out_of_time(what: str, *, host: str = "", kind: str = "") -> bool:
            """True once the pass must stop; names the work it kept out, once."""
            if stop_at is None:
                return False
            if float(now()) < float(stop_at):
                return False
            if not report["deferred_reason"]:
                report["deferred_reason"] = (
                    "the state sync stopped at its pre-pickup deadline before "
                    f"{what}; the work it did is kept, and the rest is named here "
                    "and taken next pass"
                )
            report["deadline_reached"] = True
            report["deferred"].append(
                {
                    "what": what,
                    "host": host,
                    "kind": kind,
                    "reason": report["deferred_reason"],
                }
            )
            return True
        conflicts: set[tuple[str, str, str]] = set()
        remote_copies: dict[str, dict[str, dict]] = {}
        # Job 392: oldest last_ok first. Fixed dell->surface order expired
        # inside the Dell apply every cycle, Surface was never reached, and
        # its stale gate then blocked dispatch to the fresh Dell forever.
        recorded = self.state.load()
        def _age_key(item):
            index, name = item
            parsed = _epoch(str((recorded.get(name) or {}).get("last_ok") or ""))
            return (parsed if parsed is not None else float("-inf"), index)
        ordered_hosts = [name for _i, name in sorted(enumerate(self.hosts), key=_age_key)]
        report["host_order"] = ordered_hosts
        partial_hosts: set[str] = set()
        for host_index, name in enumerate(ordered_hosts):
            if name == self.host:
                continue
            reason = self.not_participating(name)
            if reason:
                report["hosts"][name] = {"outcome": "not_participating", "reason": reason}
                self.state.record_skipped(name, at=at, reason=reason)
                continue
            # Job 341: the deadline is checked before every host, so a slow peer
            # cannot spend the pass and leave the dispatch decision late.
            # Job 360: a host the bound did not reach is recorded unreadable, so
            # the pickup gate never reads a half-finished pass as current.
            if out_of_time(f"the {name} read", host=name, kind="all"):
                report["hosts"][name] = {
                    "outcome": "deferred",
                    "reason": report["deferred_reason"],
                }
                self.state.record_failure(
                    name, at=at, error=report["deferred_reason"]
                )
                continue
            bounded = stop_at is not None
            # Phase F: fair share per host. Oldest-first ordering put the
            # Surface first every pass; its ssh read burned the whole
            # pre-pickup deadline (2s timeout) and the Dell was deferred
            # unread every cycle for 15h, so web truth showed Mac only.
            # Each remaining host gets an equal slice of what is left; a
            # slow host goes partial alone and the next host still reads.
            host_stop = stop_at
            if stop_at is not None:
                remaining_hosts = max(1, len(ordered_hosts) - host_index)
                host_stop = float(now()) + max(
                    0.0, (float(stop_at) - float(now())) / remaining_hosts
                )
            task_records, problem, tasks_dir = self._read(
                name, "tasks", stop_at=host_stop,
                states=CANDIDATE_TASK_STATES if bounded else None,
            )
            if task_records is None:
                report["hosts"][name] = {"outcome": "unreadable", "reason": problem}
                report["errors"].append({"host": name, "kind": "tasks", "error": problem})
                self.state.record_failure(name, at=at, error=problem or "the host did not answer")
                continue
            job_records, problem, jobs_dir = self._read(
                name, "jobs", stop_at=host_stop,
                states=CANDIDATE_JOB_STATES if bounded else None,
            )
            if job_records is None:
                report["hosts"][name] = {"outcome": "unreadable", "reason": problem}
                report["errors"].append({"host": name, "kind": "jobs", "error": problem})
                self.state.record_failure(name, at=at, error=problem or "the host did not answer")
                continue
            counts = {"tasks": 0, "jobs": 0, "adopted": 0, "unchanged": 0, "conflicts": 0, "kept": 0, "held": 0}
            partial = False
            copies: dict[str, dict] = {"tasks": {}, "jobs": {}}
            for raw in task_records:
                # Job 341: a store-wide read is bounded too: the records already
                # applied stay applied, the rest are named and taken next pass.
                # Phase F: the bound is this host's fair slice, so one host's
                # backlog cannot starve the next host's read.
                if host_stop is not None and float(now()) >= float(host_stop):
                    partial = True
                    break
                try:
                    remote_task = self.tasks.parse(raw)
                except (TaskError, ValueError, TypeError) as exc:
                    report["errors"].append(
                        {"host": name, "kind": "tasks", "id": str(raw.get("task_id") if isinstance(raw, dict) else ""),
                         "error": f"not a readable task record: {exc}"[:400]}
                    )
                    continue
                copies["tasks"][remote_task.task_id] = remote_task
                counts["tasks"] += 1
                self._apply_task(remote_task, host=name, report=report, counts=counts,
                                 conflicts=conflicts)
            for raw in job_records:
                if host_stop is not None and float(now()) >= float(host_stop):
                    partial = True
                    break
                try:
                    from curator_team.contracts import Job

                    remote_job = Job.from_dict(raw)
                except Exception as exc:
                    report["errors"].append(
                        {"host": name, "kind": "jobs", "id": str(raw.get("job_id") if isinstance(raw, dict) else ""),
                         "error": f"not a readable job record: {exc}"[:400]}
                    )
                    continue
                copies["jobs"][remote_job.job_id] = remote_job
                counts["jobs"] += 1
                self._apply_job(remote_job, host=name, report=report, counts=counts,
                                conflicts=conflicts)
            claims = self._read_claims(name, jobs_dir=jobs_dir)
            remote_copies[name] = copies
            if partial:
                partial_hosts.add(name)
            entry = {
                "outcome": "partial" if partial else ("candidate_synced" if bounded else "synced"),
                "candidate_scoped": bounded,
                **{key: counts[key] for key in ("tasks", "jobs", "adopted", "unchanged", "conflicts", "kept", "held")},
                # Job 185: name the store each kind was actually read from, so a
                # path drift is visible in the cycle's own report.
                "tasks_dir": tasks_dir,
                "jobs_dir": jobs_dir,
                # Job 217: the host's live claims, with their source and age.
                "claims": claims,
            }
            warning = self._empty_tasks_warning(
                name, tasks_dir=tasks_dir, tasks=counts["tasks"], jobs=counts["jobs"]
            )
            if warning:
                entry["warning"] = warning
                report["warnings"].append(
                    {"host": name, "kind": "tasks", "dir": tasks_dir, "warning": warning}
                )
            if not claims["readable"]:
                claim_warning = (
                    f"the {name} launch claims at {claims['source'] or 'an unnamed path'} "
                    f"could not be read ({claims['error'] or 'no reason recorded'}); the "
                    "pickup names that host unreadable and dispatches nothing from it"
                )
                report["warnings"].append(
                    {
                        "host": name,
                        "kind": "claims",
                        "dir": claims["source"],
                        "warning": claim_warning,
                    }
                )
            report["hosts"][name] = entry
            if partial:
                # Job 392: a partial apply is never recorded fresh.
                self.state.record_failure(
                    name, at=at,
                    error=report["deferred_reason"] or "the sync applied only part of this host",
                )
                continue
            self.state.record(
                name,
                at=at,
                outcome="candidate_synced" if bounded else "synced",
                tasks=counts["tasks"],
                jobs=counts["jobs"],
                adopted=counts["adopted"],
                conflicts=counts["conflicts"],
                tasks_dir=tasks_dir,
                jobs_dir=jobs_dir,
                claims=claims,
                warning=warning,
            )
        if self.write_back:
            for name, copies in remote_copies.items():
                if name in partial_hosts:
                    continue
                pushed, errors = self._push_back(name, copies, conflicts, report, stop_at=stop_at)
                report["hosts"][name]["pushed"] = pushed
                if errors:
                    report["hosts"][name]["push_errors"] = errors
        # Job 286: the approved queue each host holds after this pass. A task
        # pushed to the host now reads the local state; one protected, skipped
        # or failed keeps the host's own copy, which is the fact to report.
        for name, copies in remote_copies.items():
            pushed_ids = {
                str(item.get("id"))
                for item in report["pushed"]
                if item.get("host") == name and item.get("kind") == "tasks"
            }
            approved_ids: list[str] = []
            for task_id, remote_task in copies["tasks"].items():
                state = str(remote_task.state)
                if task_id in pushed_ids:
                    try:
                        state = str(self.tasks.load(task_id).state)
                    except (TaskError, ValueError, OSError):
                        state = str(remote_task.state)
                if state == "approved":
                    approved_ids.append(str(task_id))
            entry = report["hosts"].get(name)
            if isinstance(entry, dict):
                entry["approved_task_ids"] = sorted(approved_ids)
                entry["approved"] = len(approved_ids)
        report["approved_task_ids"] = sorted(
            str(getattr(task, "task_id", ""))
            for task in self.tasks.all()
            if str(getattr(task, "state", "")) == "approved"
        )
        report["approved"] = len(report["approved_task_ids"])
        return report

    def _read(self, host: str, kind: str, *, stop_at: float | None = None, states=None) -> tuple[list | None, str, str]:
        """One host's records for one kind, plus the directory they were read from.

        Job 185: the directory is carried back so the report can name the store
        each kind came from (tasks: the Curator data dir, jobs: the team data
        dir) instead of only a count. Job 360: the read is handed the pass
        deadline when the transport can honour it, so a 553-record store is
        paged inside the bound instead of after it.
        """
        try:
            reader = self.remote.read_state
            kwargs = {}
            if stop_at is not None and getattr(self.remote, "supports_deadline", False):
                kwargs["deadline"] = stop_at
            if states:
                kwargs["states"] = tuple(states)
                kwargs["recent_since"] = float(self.clock()) - 2 * self.ttl_seconds
            try:
                payload = reader(host, kind, **kwargs)
            except TypeError:
                # A transport without candidate scoping reads the full store;
                # the pass is still deadline-bounded between records.
                kwargs.pop("states", None)
                kwargs.pop("recent_since", None)
                payload = reader(host, kind, **kwargs)
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"[:300], ""
        if not isinstance(payload, tuple) or len(payload) != 2:
            return None, "the remote read returned no answer", ""
        body, problem = payload
        if body is None:
            return None, str(problem or "the host did not answer")[:300], ""
        records = body.get("records") if isinstance(body, dict) else None
        directory = str(body.get("directory") or "") if isinstance(body, dict) else ""
        if not isinstance(records, list):
            return None, "the read-back carried no record list", directory
        return records, "", directory

    @staticmethod
    def _empty_tasks_warning(name: str, *, tasks_dir: str, tasks: int, jobs: int) -> str:
        """The plain warning when tasks read empty while jobs read fine (job 185).

        An empty authoritative task store next to a readable job store is the
        asymmetry that hid the job 183 path bug: the old read pointed at the
        ``cos-team/tasks`` shadow and reported a confident ``tasks=0``. Empty is
        reported by name, never passed off as a synced store.
        """
        if tasks or not jobs:
            return ""
        return (
            f"the {name} task store at {tasks_dir or 'an unnamed path'} returned no task "
            f"record while {jobs} job record(s) read fine — that is an empty path, not a "
            "store that agrees with this host"
        )

    def _apply_task(self, remote_task, *, host: str, report: dict, counts: dict,
                    conflicts: set[tuple[str, str, str]]) -> None:
        try:
            local = self.tasks.load(remote_task.task_id)
        except TaskError:
            local = None
        except ValueError:
            local = None
        if local is None:
            try:
                self.tasks.save(remote_task)
            except OSError as exc:
                report["errors"].append(
                    {"host": host, "kind": "tasks", "id": remote_task.task_id,
                     "error": f"the record could not be saved: {exc}"[:300]}
                )
                return
            counts["adopted"] += 1
            report["applied"].append(
                {"host": host, "kind": "tasks", "id": remote_task.task_id,
                 "action": "added", "state": remote_task.state}
            )
            return
        decision = merge_task(local, remote_task, host=host)
        self._record_decision(
            decision, host=host, kind="tasks", record_id=local.task_id,
            report=report, counts=counts, conflicts=conflicts,
            save=lambda record: self.tasks.save(record),
        )

    def _apply_job(self, remote_job, *, host: str, report: dict, counts: dict,
                   conflicts: set[tuple[str, str, str]]) -> None:
        try:
            local = self.jobs.load(remote_job.job_id)
        except ValueError:
            local = None
        except Exception:
            local = None
        if local is None:
            try:
                self.jobs.save(remote_job)
            except OSError as exc:
                report["errors"].append(
                    {"host": host, "kind": "jobs", "id": remote_job.job_id,
                     "error": f"the record could not be saved: {exc}"[:300]}
                )
                return
            counts["adopted"] += 1
            report["applied"].append(
                {"host": host, "kind": "jobs", "id": remote_job.job_id,
                 "action": "added", "state": remote_job.state,
                 "head_sha": _fold_head(remote_job)}
            )
            return
        decision = merge_job(local, remote_job, host=host)
        self._record_decision(
            decision, host=host, kind="jobs", record_id=local.job_id,
            report=report, counts=counts, conflicts=conflicts,
            save=lambda record: self.jobs.save(record),
        )

    def _record_decision(self, decision, *, host: str, kind: str, record_id: str,
                         report: dict, counts: dict,
                         conflicts: set[tuple[str, str, str]], save) -> None:
        if decision.action == "conflict":
            counts["conflicts"] += 1
            conflicts.add((host, kind, record_id))
            report["conflicts"].append(
                {"host": host, "kind": kind, "id": record_id, "reason": decision.reason}
            )
            return
        if decision.action == "unchanged":
            counts["unchanged"] += 1
            report["unchanged"] += 1
            return
        if decision.action == "kept":
            counts["kept"] += 1
            report["kept"] += 1
            return
        if decision.action == "held":
            # Job 200: an older artifact was not applied over a newer correction.
            # It is named in the report, and the local corrected copy is pushed
            # back below, so the two hosts converge on the correction.
            counts["held"] += 1
            report["kept"] += 1
            report["held"].append(
                {"host": host, "kind": kind, "id": record_id, "reason": decision.reason}
            )
            return
        try:
            save(decision.record)
        except OSError as exc:
            report["errors"].append(
                {"host": host, "kind": kind, "id": record_id,
                 "error": f"the merged record could not be saved: {exc}"[:300]}
            )
            return
        counts["adopted"] += 1
        merged = decision.record
        entry = {
            "host": host,
            "kind": kind,
            "id": record_id,
            "action": "adopted",
            "state": getattr(merged, "state", ""),
            "reason": decision.reason,
        }
        if kind == "jobs":
            entry["head_sha"] = _fold_head(merged)
        report["applied"].append(entry)

    # -- reverse direction ---------------------------------------------------

    def _push_back(self, host: str, copies: dict, conflicts: set[tuple[str, str, str]],
                   report: dict, *, stop_at: float | None = None) -> tuple[int, list]:
        """Write the converged local records to a host whose copy is behind.

        Never pushes over a host that is mid-write (its active job is the
        authority for that record) and never pushes a record the merge called a
        scope conflict. A push that fails is reported, and the next cycle
        retries; nothing is claimed to have landed.
        """
        pushed = 0
        errors: list = []
        for task in self.tasks.all():
            # Job 360: the deadline is read between records, so one slow host can
            # never hold the pass open past the pickup reserve.
            if self._expired(stop_at):
                reason = f"{SYNC_DEADLINE_REASON}; the {host} task push stopped at {pushed} record(s)"
                report["deadline_reached"] = True
                report["deferred"].append({"host": host, "kind": "tasks", "reason": reason})
                return pushed, errors
            key = (host, "tasks", task.task_id)
            if key in conflicts:
                continue
            theirs = copies["tasks"].get(task.task_id)
            if theirs is not None and canonical(theirs.to_dict()) == canonical(task.to_dict()):
                continue
            if task.approval_digest and scope_digest(task) != task.approval_digest:
                errors.append({"kind": "tasks", "id": task.task_id,
                               "error": "the local approval digest does not match its scope; not pushed"})
                continue
            regression = _push_regression(
                host=host,
                local=task,
                theirs=theirs,
                terminal=TASK_TERMINAL_STATES,
                landed=frozenset({"complete"}),
            )
            if regression:
                report["protected"].append(
                    {"host": host, "kind": "tasks", "id": task.task_id, "reason": regression}
                )
                continue
            cleared = _cleared_push_regression(host=host, local=task, theirs=theirs)
            if cleared:
                # Job 286: this is the silent revert the clear could not survive.
                # It is journaled as a protection, never written, and stays in
                # the report so a person can see why the host still reads old.
                report["protected"].append(
                    {"host": host, "kind": "tasks", "id": task.task_id, "reason": cleared}
                )
                continue
            if (
                theirs is not None
                and str(theirs.state) in WRITE_IN_PROGRESS_STATES
                and task.state not in TASK_TERMINAL_STATES
                and not _strictly_newer(local=task, theirs=theirs)
            ):
                continue
            try:
                self.remote.write_record(host, "tasks", task.task_id, task_payload(task))
            except Exception as exc:
                errors.append({"kind": "tasks", "id": task.task_id,
                               "error": f"{type(exc).__name__}: {exc}"[:300]})
                continue
            pushed += 1
            report["pushed"].append({"host": host, "kind": "tasks", "id": task.task_id})
        for job in self.jobs.all():
            if self._expired(stop_at):
                reason = f"{SYNC_DEADLINE_REASON}; the {host} job push stopped at {pushed} record(s)"
                report["deadline_reached"] = True
                report["deferred"].append({"host": host, "kind": "jobs", "reason": reason})
                return pushed, errors
            key = (host, "jobs", job.job_id)
            if key in conflicts:
                continue
            theirs = copies["jobs"].get(job.job_id)
            if theirs is not None and canonical(theirs.to_dict()) == canonical(job.to_dict()):
                continue
            regression = _push_regression(
                host=host,
                local=job,
                theirs=theirs,
                terminal=JOB_TERMINAL_STATES,
                landed=JOB_LANDED_STATES,
            )
            if regression:
                report["protected"].append(
                    {"host": host, "kind": "jobs", "id": job.job_id, "reason": regression}
                )
                continue
            if (
                theirs is not None
                and str(theirs.state) in WRITE_IN_PROGRESS_STATES
                and job.state not in JOB_TERMINAL_STATES
                and not _strictly_newer(local=job, theirs=theirs)
            ):
                continue
            try:
                self.remote.write_record(host, "jobs", job.job_id, job_payload(job))
            except Exception as exc:
                errors.append({"kind": "jobs", "id": job.job_id,
                               "error": f"{type(exc).__name__}: {exc}"[:300]})
                continue
            pushed += 1
            report["pushed"].append({"host": host, "kind": "jobs", "id": job.job_id})
        return pushed, errors


def approved_count_check(report: dict) -> dict:
    """The approved queue each host holds after one pass: agreed, or named (job 286).

    The spec's queue truth is exact: Mac, Dell and Surface either count the same
    approved tasks after a sync round, or the difference is named with the host
    and the task ids. A host whose count cannot be read is not invented; it is
    the absence of a row here, and its own sync entry says why.
    """
    body = report if isinstance(report, dict) else {}
    ids: dict[str, list[str]] = {}
    hosts = body.get("hosts")
    if isinstance(hosts, dict):
        for name, entry in hosts.items():
            if not isinstance(entry, dict) or entry.get("outcome") not in ("synced", "candidate_synced"):
                continue
            if "approved_task_ids" not in entry:
                continue
            ids[str(name)] = sorted(str(item) for item in entry.get("approved_task_ids") or [])
    local_name = str(body.get("host") or "local")
    ids[local_name] = sorted(str(item) for item in body.get("approved_task_ids") or [])
    counts = {name: len(items) for name, items in ids.items()}
    union = set().union(*ids.values()) if ids else set()
    differing = sorted(name for name, items in ids.items() if set(items) != union)
    if not differing:
        quote = (
            f"every synced host counts the same approved queue: "
            f"{len(union)} task(s)"
            + (f" ({', '.join(sorted(union))})" if union else "")
        )
    else:
        quote = "the approved counts disagree: " + "; ".join(
            f"{name}={counts[name]}"
            + (f" [{', '.join(ids[name])}]" if ids[name] else " [none]")
            for name in sorted(ids)
        )
    return {
        "reconciled": not differing,
        "approved": counts,
        "task_ids": ids,
        "differing_hosts": differing,
        "quote": quote,
    }


__all__ = [
    "CLEARED_TASK_STATES",
    "JOB_TERMINAL_STATES",
    "OWNER_ACTORS",
    "REOPEN_STATES",
    "STATE_KINDS",
    "SYNC_HOSTS",
    "SYNC_TTL_SECONDS",
    "StateSync",
    "StateSyncError",
    "SyncStateStore",
    "TASK_TERMINAL_STATES",
    "approved_count_check",
    "job_payload",
    "merge_job",
    "merge_task",
    "owner_reopen",
    "scope_digest",
    "sync_freshness",
    "task_payload",
]
