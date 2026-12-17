"""Curator online: his own pickup loop, live build management and the reports.

Owner direction (Dec 8, 2026 21:40 PT): *"Curator needs to be online and active
during work/builds."*

Before this module Curator was a set of services and a task store with no agent
loop: an approved task sat in the store until a person (or a coordinator) ran
``curator-team manage`` by hand, nobody observed the build, and a fold changed
the record without telling Vincent. This module is the loop that closes those
three gaps, and it belongs to Curator, not to a scheduler someone else owns:

1. **Pickup** — on his own cycle (a schedule, and again after every fold) he
   reads the Mac task store for approved work in queue order, gives the next job
   a NAME and an ETA (Dec 8 20:04), and launches the manager himself through the
   documented ``curator-team manage`` command. He respects the worktree slot
   limit, a task's ``depends_on`` and a branch/scope collision with a live job,
   and when a job cannot start he records why plainly instead of forcing it or
   skipping it in silence (Dec 8 15:23: evidence first).
2. **Active during builds** — while Dan builds he reads the manager's job record,
   the worktree slot and the tmux pane, derives the stage from the record,
   appends what he observed and what he did to ``audit/activity.jsonl``, and when
   a build blocks or stalls he surfaces it on the Approvals tab (Dec 8 09:39)
   instead of sitting silent.
3. **Reports and updates** — every building update is one event carried by the
   app, and only the app (job 161, Vincent Dec 9 2026: "All texts coming to me
   as building updates instead need to be routed to the app to this live status
   tile"). Job started, a build stage reached, the fold/completion report and a
   blocker are all written once to the app's update feed and never texted (job
   147 removed the fold text; this loop has no text branch for a building update
   at all). There is no flag that turns one back on, and an update whose feed
   write fails is recorded undelivered rather than falling back to iMessage. Each
   update states name + ETA in plain language and carries the running job's real
   step progress (job 123), so the Progress tab's live status tile reads live
   state. The day rule's own messages (a reason ask, a no-show notice) are not
   building updates and keep their channel. A send that does not happen is
   recorded as it happened and surfaced for the owner — never reported as sent.

Boundaries kept on purpose:

* job 128 owns how a notification is RENDERED (``notifier.compose``,
  ``notify.compose``); this module never composes those, it emits the update;
* job 123 owns the planned-step format, so the ETA's basis is the task's
  existing ``plan`` — no step vocabulary is defined here;
* job 121 owns the address, so ``curator_apple.address.with_address`` is reused;
* this loop never merges to ``main``, never deploys, never spends, and the only
  process it starts is the established manager CLI for one approved task —
  locally, or on the Dell/Surface through the remote-dispatch helper (job 181),
  which is a helper to this one loop and never a second picker.

Everything is injectable (clock, sleep, runner, launcher, gateway, stores) and
``cycle()`` never raises: a loop that dies on one bad record is not online.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from curator.audit import AuditLog
from curator_apple.address import with_address
from curator_apple.gateway import in_quiet_window
from curator_team.approvals import ApprovalStore
from curator_team.attempts import AttemptLedger
from curator_team.blockers import (
    FLAG_CLEARED,
    FLAG_NOTIFIED,
    FLAG_QUEUED,
    BlockerFlagStore,
    compose_blocker_update,
    flag_key,
)
from curator_team.candidates import reconcile_candidates
from curator_team.build_host import (
    BUILD_HOSTS,
    TOTAL_WORKTREE_SLOTS,
    WORKTREE_SLOTS_PER_HOST,
    max_worktrees_for_host,
    route_hosts_for_task,
    routing_skip_reason,
    should_host_take,
)
from curator_team.checks import safe_env
from curator_team.clearing import (
    CLEARING_ACTOR,
    LANDED_STATES,
    TaskResolution,
    batch_head,
    clear_old_jobs,
    count_job_worktrees,
    folded_in_batch_resolution,
    live_evidence,
    slot_truth,
)
from curator_team.clearing import job_folded as _record_shows_fold
from curator_team.clearing import (
    landed_work_proven,
    records_by_task,
    records_naming_task,
    task_branch_folded,
    task_branch_merged,
    task_resolution,
)
from curator_team.contracts import (
    ACTIVE_STATES,
    TERMINAL_STATES,
    TeamContractError,
    now_iso,
)
from curator_team.day import (
    ACTION_CLOCK_OUT,
    ACTION_REASON,
    ASK_TEXT,
    AUTOPILOT_QUESTION,
    BRANCH_ASK,
    BRANCH_CONTINUE,
    BRANCH_LIMBO,
    MODE_AUTOPILOT,
    NO_SHOW_CALL_REASON,
    NO_SHOW_NOTICE,
    NO_SHOW_NOTICE_UNWIRED,
    VIA_CALL,
    VIA_TEXT,
    DayState,
    DayStore,
    autopilot_policy,
    classify_owner_message,
    clock_out_reply,
    no_show_due,
    reason_branch,
)
from curator_team.blocked_retry import (
    RETRYABLE_BLOCKER_CODES,
    SKIP_REOFFERED,
    AdoptionLedger,
    blocked_retry_decision,
    latest_blocked_report,
    window_key,
)
from curator_team.fold_skip import SKIP_CODES, folded_task_skip
from curator_team.health import health_record, loop_health
from curator_team.host_cooldown import (
    cooldown_state as _host_cooldown_state,
    host_key as _host_cooldown_key,
    record_failure as _record_cooldown_failure,
    record_success as _record_cooldown_success,
    record_task_failure as _record_task_cooldown_failure,
    task_cooldown_state as _task_cooldown_state,
    task_key as _task_cooldown_key,
)
from curator_team.job_meta import backfill_store
from curator_team.launch_claim import (
    CLAIM_KIND_ENV,
    CLAIM_LIVE,
    CLAIM_LOOP,
    CLAIM_REMOTE,
    CROSS_HOST_STALE_SECONDS,
    LaunchClaim,
    LaunchClaimHeld,
    LaunchClaimStore,
)
from curator_team.limbo import LimboState, LimboStore, scheduled_tasks
from curator_team.loop_decisions import annotate as annotate_decision
from curator_team.loop_decisions import decision_line, idle_line
from curator_team.loop_dispatch import attach_record, record_naming, slot_for

# Job 341: the pass's clock plan for the stages before the pickup, and the
# reader that says why a pass launched nothing. Both are pure; the wiring that
# hands each stage its deadline is on ``CuratorOnline``.
from curator_team.loop_launch_proof import (
    POST_PICKUP_STEPS,
    diagnose_cycle as diagnose_launch_cycle,
    pre_pickup_plan,
    skip_counts as cycle_skip_counts,
    stage_cap_deadlines,
    stage_deadlines,
)
from curator_team.manager import (
    HOMEBREW_BIN,
    RESUME_OUTCOMES,
    TMUX_SOCKET,
    SubprocessRunner,
)
from curator_team.need_him import blocked_records, blocked_reason, notify_new_approvals
from curator_team.ownership import claim_rows, marker_owners, unreadable_reason
from curator_team.progress import steps_progress
from curator_team.queueing import queue_order
from curator_team.remote_dispatch import RemoteLauncher
from curator_team.schedule import publish as publish_schedule
from curator_team.scope import file_conflict, job_is_live
from curator_team.staging import age_text
from curator_team.staging import publish as publish_queue
from curator_team.staging import job_strand_kind, normalized_root, stage_next_job
from curator_team.store import SLOT_CLAIMED_STATES, JobStore, process_alive
from curator_team.truth import (
    republish_truth,
    slot_reading_from_claims,
    team_truth,
    truth_path,
)

# The fleet total is eight worktree slots, but the limit is enforced per
# device (Mac 3, Dell 2, Surface 3 — see build_host). This loop counts the
# directories under its own host's worktree root, so its default is that
# host's limit, not the fleet total; an explicit max_worktrees still wins.
DEFAULT_MAX_WORKTREES = TOTAL_WORKTREE_SLOTS
DEFAULT_INTERVAL_SECONDS = 120
MIN_INTERVAL_SECONDS = 15
MAX_INTERVAL_SECONDS = 3600
DEFAULT_BATCH_BRANCH = "cos/batch"
# Quiet hours are local time: Vincent is not texted at night.
QUIET_START = "21:30"
QUIET_END = "06:30"
MAX_NAME_CHARS = 70
MAX_UPDATE_CHARS = 900
MAX_MESSAGE_CHARS = 900
MAX_FEED_RECORDS = 200
MAX_LEDGER_KEYS = 500
MAX_FEED_BYTES = 512 * 1024
# A launch is recorded before the job record exists (the manager writes that),
# so the same task is not started twice in the gap. After this window a launch
# that produced no record is retried instead of stalling the queue forever.
LAUNCH_GRACE_SECONDS = 1800
# Job 465: a remote launch marker is a live dispatched slot until the marker
# window closes. Live Dec 13 03:03 PT: Job 463 was dispatched to the Surface and
# never landed, but selection counted no marker for it, saw Surface 0/3 free and
# sent Job 464 there too while the Dell 0/2 starved. A marker whose record reads
# landed, folded or terminal is finished work, never an occupied slot.
REMOTE_MARKER_WINDOW_SECONDS = LAUNCH_GRACE_SECONDS
# Job 467: an old candidate skipped/not reached this many cycles rises
# above other old work (fresh supply still first), so fresh-first can
# never starve the old queue for ever.
PICKUP_RISE_AFTER_CYCLES = 5
REMOTE_MARKER_SETTLED_STATES = LANDED_STATES | TERMINAL_STATES | frozenset(
    {"complete", "completed", "done", "interrupted"}
)
# Job 246: the loop's own cycle journal, and the bound on reconciliation work
# per pass. A pass must leave a readable record of itself on disk while it is
# still running, and a converged store must stop being rewritten every cycle.
DEFAULT_CYCLE_JOURNAL = "cycles.jsonl"
MAX_CYCLE_JOURNAL_RECORDS = 500
MAX_CYCLE_JOURNAL_BYTES = 512 * 1024
MAX_RECONCILED_KEYS = 500
MAX_CONVERGE_PER_CYCLE = 8
CYCLE_STALL_GRACE_SECONDS = 60
# Job 252: two missed intervals is no longer "between passes". The journal read
# names the newest cycle's age and warns when it is older than this, so a pass
# that stopped at 06:16 is visible instead of waiting ~45 minutes to be noticed.
JOURNAL_STALE_INTERVALS = 2
# Job 251: the loop's Clear step also runs the merged 241+248 fb-j session
# sweep, but not on every 120s pass: one sweep opens every tmux socket on the
# host. Fifteen minutes is bounded (four sweeps an hour at most) and still far
# below the hours a leaked session has sat (fb-j-deb26c6601bd, 06:11 PT). A
# pass inside the window names the deferral in the clear report, and an
# operator's ``curator-team clear`` still sweeps on every invocation.
SESSION_SWEEP_CADENCE_SECONDS = 900
# Job 285: the Dec 11, 2026 16:18 wound. Cycles 37-44 took 339-438s against the
# 60s budget: the Clear step's merged session sweep sat between ``begin`` and
# the next phase for ~300-380s, the pickup was never reached, and launch_count
# stayed 0 while 28-29 skips repeated. One sweep opens every tmux socket on the
# host, so it is now bounded three ways: a per-pass step deadline inside the
# dispatch reserve, an incremental slice of sockets (the rest are named and
# taken next pass), and a per-session cache that reuses an unchanged verdict.
SESSION_SWEEP_STEP_SECONDS = 10
SESSION_SWEEP_MAX_SOCKETS_PER_PASS = 4
SESSION_SWEEP_CACHE_SECONDS = 600
# Job 285: a stale dispatched/interrupted strand used to read "waiting to run or
# fold" for ever. The pickup counts the passes it has read the same non-live
# state the same way and, past this bound, names it terminal instead.
STALE_STRAND_MAX_PASSES = 3
STALE_STRAND_TERMINAL_CODE = "stale_strand_terminal"
# Job 405: a strand the pickup named terminal can never run or fold, so its
# task must leave ``approved``. Cycle 150 (Dec 12 14:29 PT) launched nothing on
# 28 skips -- 27 ``stale_strand_terminal`` and one ``worktree_limit`` -- and the
# queue still read as supply, because no task had ever been moved. These are the
# codes that end a task, and the terminal state it is moved to.
LANDED_BRANCH_CODE = "landed-branch"
TERMINAL_STRAND_STATE = "cancelled"
TERMINAL_STRAND_CODES = frozenset(
    {STALE_STRAND_TERMINAL_CODE, LANDED_BRANCH_CODE, "worktree_limit"}
)
# Job 253 (Mac 246 keep-both): the share of one interval the pre-pickup passes
# may spend before the optional ones are named-skipped. The pickup decision
# itself always runs: a cycle that spends the whole interval reconciling and
# never reaches the pickup is the 06:52-06:59 stall.
CYCLE_PICKUP_RESERVE_SECONDS = 20
CYCLE_BUDGET_SHARE = 0.8
# Steps the cycle may name-skip when an earlier pass has used the interval
# budget. Everything that frees a slot, reports a fold or makes the pickup
# decision is never skipped.
OPTIONAL_STEPS = frozenset({"look_around", "call_back"})  # job 415: producer always runs
MAX_NAMED_SKIPS = 40
# Job 254: the live 08:09 PT wound. A pass spent minutes reading old tasks and
# never reached the pickup or closed its journal inside the 120s interval, so a
# free slot with queued work dispatched nothing. The budget is the hard bound on
# the reconciliation phase BEFORE the pickup: when it is spent the loop stops
# that work, names what it skipped and truncated, and still runs the pickup and
# writes its journal. The pickup itself is never behind the budget.
DEFAULT_CYCLE_BUDGET_SECONDS = 60
# Old-task reconciliation is a capped continuation: this many approved tasks are
# considered per pass, and the next pass starts after the last one considered,
# so many old folded tasks are worked through across cycles instead of being
# re-read every pass or starving the ones after them.
MAX_RECONCILE_TASKS_PER_CYCLE = 12
# Peer hosts (Dell/Surface) are read at most this many times per pass outside
# the pickup; the pickup gets its own bounded allowance. An old folded remote
# marker is read once ever and then remembered, never polled every cycle.
MAX_PEER_READS_PER_CYCLE = 4
# A pass with hundreds of old folded tasks names each one ONCE ever (persisted),
# so the journal stays a readable decision record instead of a repeated dump.
MAX_JOURNAL_SKIPS = 40
# Job 254/253 keep-both: the expensive observation/reconciliation steps the hard
# pre-pickup budget may truncate. Everything that frees a slot, reconciles the
# labels, reports a fold, stages the queue or makes the pickup decision always
# runs; the budget bounds old-task work, never the steps that keep the queue
# moving.
BUDGETED_STEPS = frozenset(
    {
        "report_folds",
        "observe",
        # Job 341: the candidate reconciliation probes git per candidate, so a
        # spent budget must not start another one ahead of the pickup.
        "candidates",
        "candidates_post_fold",
        "drain_folded_sessions",
        "converge_fold_skips",
        "look_around",
        # Job 360: the cross-host sync is reconciliation work. A spent budget
        # skips it by name and keeps the pickup reserve intact.
        "sync_state",
    }
)


def sync_state_deadline(
    hard_deadline,
    now,
    *,
    reserve_seconds: int = CYCLE_PICKUP_RESERVE_SECONDS,
) -> tuple[float | None, str]:
    """The instant the cross-host state sync must stop, and why it may not start.

    Job 360: the Dec 12, 2026 06:31 pass sat in the sync for ~50 minutes, pushing
    hundreds of records one ssh at a time, and never reached its finish. The sync
    is now bounded by the pass's hard deadline minus the pickup reserve, and the
    reserve is never spent here: a sync that cannot start before it is deferred
    by name and the pickup still runs this pass.
    """
    if hard_deadline is None:
        return None, ""
    deadline = float(hard_deadline) - float(reserve_seconds)
    if deadline <= float(now):
        return None, (
            f"the cycle budget has no room left before the {int(reserve_seconds)}s "
            "pickup reserve, so the cross-host state sync was deferred and the "
            "pickup still runs this pass"
        )
    return deadline, ""

# Job 256: the loop compares the git head its own process loaded with the live
# batch head every pass. A loop loaded before a fold keeps running pre-fold code
# until it re-executes; on Dec 11 cycle 5 (pid 55366) journaled stamp c0bb8c70
# while the batch had already folded 7dc6448/2d55020, and nothing named that
# mismatch. The stamp (job 182) only sees the source next to this process; a
# loop loaded from another checkout sees neither the fold nor the difference.
STALE_CODE = "stale_code"
STALE_CODE_DEFERRED = "stale_code_deferred"
STALE_CODE_RESTART = "restart"
STALE_CODE_DEFER = "defer"
STALE_CODE_MIN_HEAD_CHARS = 7


def loop_code_fingerprint(root=None) -> str:
    """A short stamp of the loop's own source, so a fold can go live.

    Python does not hot-reload: the process that loaded before a fold keeps
    running the old code. Dec 10, 2026 was that failure -- the loop ran pre-175
    code all day and the first new-code cycle only came after a restart at
    ~16:28:40 that nobody can explain. The stamp is the size and mtime of every
    ``curator_team/*.py`` module; the CLI compares it between cycles and
    re-executes itself when it changed.
    """
    base = Path(root) if root is not None else Path(__file__).resolve().parent
    digest = hashlib.sha256()
    try:
        paths = sorted(base.glob("*.py"))
    except OSError:
        return ""
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            continue
        digest.update(
            f"{path.name}:{stat.st_size}:{stat.st_mtime_ns}".encode("utf-8")
        )
    return digest.hexdigest()[:16]


def loop_git_head(root=None) -> str:
    """Job 256: the git HEAD of the checkout this module was loaded from.

    The CLI injects this at construction, so the loop can name the commit its
    process actually loaded. An installed copy outside a git checkout returns
    ``""`` and the stale-code check stays quiet instead of inventing a head.
    """
    base = Path(root) if root is not None else Path(__file__).resolve().parent
    try:
        done = subprocess.run(
            ("git", "-C", str(base), "rev-parse", "HEAD"),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (done.stdout or "").strip() if done.returncode == 0 else ""


def loop_batch_head(branch: str = DEFAULT_BATCH_BRANCH, root=None) -> str:
    """Job 256: the live head of the batch branch, read from the local checkout.

    The CLI wires this as the loop's live-batch-head provider. A branch that
    does not resolve or a checkout that is not a repository returns ``""``: an
    unreadable head is never a stale claim.
    """
    name = _text(branch) or DEFAULT_BATCH_BRANCH
    base = Path(root) if root is not None else Path(__file__).resolve().parent
    try:
        done = subprocess.run(
            (
                "git",
                "-C",
                str(base),
                "rev-parse",
                "--verify",
                f"refs/heads/{name}^{{commit}}",
            ),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (done.stdout or "").strip() if done.returncode == 0 else ""


def _same_head(left: object, right: object) -> bool:
    """True when two git heads name the same commit (full or abbreviated)."""
    first = _text(left).lower()
    second = _text(right).lower()
    if not first or not second:
        return False
    if first == second:
        return True
    if len(first) >= STALE_CODE_MIN_HEAD_CHARS and len(second) >= STALE_CODE_MIN_HEAD_CHARS:
        return first.startswith(second) or second.startswith(first)
    return False


def _digest(value: object) -> str:
    """A short stable digest of a piece of evidence, for a once-only key."""
    return hashlib.sha256(_text(value).encode("utf-8")).hexdigest()[:16]


class CycleJournal:
    """Job 246 — one durable line per cycle phase, so a pass is readable live.

    The 06:52 PT restart (batch 7b70113) sat for seven minutes with no completed
    cycle in any journal: the activity heartbeat is written at the END of a pass,
    so a cycle stuck in a step — or one that never returned — looked exactly like
    a dead loop. This journal writes ``begin`` before the first step and
    ``finish`` after the last, each line flushed and fsynced. A reader therefore
    sees the code stamp, the interval and the pass in progress, then the launches
    and the named skips the pass decided, without waiting for the loop to die.

    The file is bounded (oldest lines dropped first), so a loaded loop cannot
    grow it without limit, and a missing or broken file reads as no journaled
    pass rather than a fabricated one.
    """

    def __init__(self, path):
        self.path = Path(path).expanduser()

    def record(self, payload: dict) -> dict:
        entry = dict(payload or {})
        entry.setdefault("at", now_iso())
        entry.setdefault("pid", os.getpid())
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        line = json.dumps(entry, ensure_ascii=False, sort_keys=True, default=str) + "\n"
        fd = os.open(self.path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        self._trim_if_needed()
        return entry

    def begin(
        self, *, cycle, at: str = "", code_stamp: str = "", interval_seconds: int = 0,
        host: str = "", budget_seconds: int = 0, pid=None,
    ) -> dict:
        payload = {
            "kind": "cycle",
            "phase": "begin",
            "cycle": int(cycle),
            "at": _text(at) or now_iso(),
            "code_stamp": _text(code_stamp),
            "interval_seconds": int(interval_seconds or 0),
            "budget_seconds": int(budget_seconds or 0),
            "host": _text(host) or "mac",
        }
        if pid is not None:
            payload["pid"] = int(pid)
        return self.record(payload)

    def finish(
        self,
        *,
        cycle,
        began_at: str = "",
        at: str = "",
        duration_seconds: float = 0.0,
        next_cycle_at: str = "",
        code_stamp: str = "",
        interval_seconds: int = 0,
        host: str = "",
        launches=(),
        skips=(),
        already_named=(),
        truncated=(),
        reconciliation: dict | None = None,
        budget_seconds: int = 0,
        skips_truncated: int = 0,
        # Job 285: each step's start offset and duration, so a reader can quote
        # which stage ate the interval (the 16:18 wound needed exactly that).
        stages=(),
        # Job 256: the loaded-head / live-batch-head comparison, with both heads
        # and the age, so the read surface can name a stale-loaded loop.
        stale_code: dict | None = None,
        # Job 341: the skips by code, so a launch-0 pass carries its reason's
        # weight ("sync x16") instead of only sixteen prose lines.
        skip_counts: dict | None = None,
        # Job 405: the queue supply, counted apart from the terminal strands, so
        # a launch-0 pass is read as "0 fresh, 27 terminal" not as supply.
        supply: dict | None = None,
        error: str = "",
        pid=None,
    ) -> dict:
        launches = list(launches or ())
        skips = list(skips or ())
        error_text = _text(error)
        already_named = list(already_named or ())
        truncated = list(truncated or ())
        stages = list(stages or ())
        payload = {
            "kind": "cycle",
            "phase": "finish",
            "cycle": int(cycle),
            "at": _text(at) or now_iso(),
            "began_at": _text(began_at),
            "duration_seconds": round(float(duration_seconds or 0.0), 3),
            "next_cycle_at": _text(next_cycle_at),
            "code_stamp": _text(code_stamp),
            "interval_seconds": int(interval_seconds or 0),
            "host": _text(host) or "mac",
            "launches": launches,
            "launch_count": len(launches),
            "skips": skips,
            # Job 452: skip_count is every non-launch decision, reconciling
            # with skip_counts; skips_named is the capped named list length.
            "skip_count": sum(int(v or 0) for v in (skip_counts or {}).values()) or len(skips),
            "skips_named": len(skips),
            "skips_truncated": int(skips_truncated or 0),
            "fold_skips": sum(1 for row in skips if _text(row.get("code")) in SKIP_CODES),
            # Job 254: a fold already named on an earlier pass is not re-named.
            "already_named": already_named,
            "already_named_count": len(already_named),
            # Job 254: what the budget kept out of this pass, by step name.
            "truncated": truncated,
            "truncated_count": len(truncated),
            "budget_seconds": int(budget_seconds or 0),
            "budget_exhausted": bool(truncated),
            "stages": stages,
            "stage_seconds": {
                _text(row.get("step")): round(float(row.get("seconds") or 0.0), 3)
                for row in stages
                if isinstance(row, dict) and _text(row.get("step"))
            },
            "reconciliation": dict(reconciliation or {}),
            "skip_counts": dict(skip_counts or {}),
            "supply": dict(supply or {}),
            "stale_code": dict(stale_code or {}),
            "error": error_text,
            # Job 252: a finish row that carries an error is a failed pass. The
            # read names it as such instead of reporting a clean completion.
            "failed": bool(error_text),
        }
        if pid is not None:
            payload["pid"] = int(pid)
        return self.record(payload)

    def recent(self, limit: int = 40) -> list[dict]:
        """The journal in file order (oldest first); a broken file is empty."""
        if limit <= 0:
            return []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        rows: list[dict] = []
        for line in lines[-limit:]:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows

    def last_cycle_number(self) -> int:
        """The newest cycle number on disk, so a restart continues the count."""
        numbers = [
            int(row.get("cycle") or 0)
            for row in self.recent(MAX_CYCLE_JOURNAL_RECORDS)
            if isinstance(row.get("cycle"), int)
        ]
        return max(numbers) if numbers else 0

    def _trim_if_needed(self) -> None:
        """Keep the journal bounded; trimming is best effort and never raises."""
        try:
            if self.path.stat().st_size <= MAX_CYCLE_JOURNAL_BYTES:
                return
            lines = self.path.read_text(encoding="utf-8").splitlines()[-MAX_CYCLE_JOURNAL_RECORDS:]
        except OSError:
            return
        try:
            temp = self.path.with_name(self.path.name + ".tmp")
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self.path)
        except OSError:
            return


def read_cycle_journal(
    path, *, now=None, interval_seconds: int = DEFAULT_INTERVAL_SECONDS
) -> dict:
    """The newest journaled cycle, honest about a pass that never finished.

    ``complete`` is a begin/finish pair for the same cycle number. ``running`` is
    a begin whose finish has not been written yet, inside the interval plus a
    short grace. ``stalled`` is a begin older than that: the loop is loaded but
    its pass never closed, which is exactly the 06:52 shape and is named as a
    stall with its age instead of being reported as a dead process.
    """
    journal_path = Path(path).expanduser()
    rows = CycleJournal(journal_path).recent(MAX_CYCLE_JOURNAL_RECORDS)
    if not rows:
        return {
            "phase": "none",
            "journal": str(journal_path),
            "reason": "no cycle has been journaled yet",
        }
    begins = [row for row in rows if _text(row.get("phase")) == "begin"]
    finishes = [row for row in rows if _text(row.get("phase")) == "finish"]
    begin = begins[-1] if begins else {}
    number = begin.get("cycle") if begin else (finishes[-1].get("cycle") if finishes else None)
    finish = next(
        (row for row in reversed(finishes) if row.get("cycle") == number), None
    )
    if isinstance(now, datetime):
        current = now.timestamp()
    elif now is None:
        current = time.time()
    else:
        current = float(now)
    common = {
        "cycle": number,
        "journal": str(journal_path),
        "interval_seconds": int(
            (begin or finish or {}).get("interval_seconds") or interval_seconds
        ),
        "code_stamp": _text((begin or finish or {}).get("code_stamp")),
        "host": _text((begin or finish or {}).get("host")),
        "pid": (begin or finish or {}).get("pid"),
    }
    if finish is not None:
        ended = _stamp_epoch(finish.get("at"))
        age = max(0, int(current - ended)) if ended else None
        return {
            **common,
            "phase": "complete",
            "at": _text(finish.get("at")),
            "began_at": _text(finish.get("began_at")) or _text((begin or {}).get("at")),
            "finished_at": _text(finish.get("at")),
            "duration_seconds": finish.get("duration_seconds"),
            "next_cycle_at": _text(finish.get("next_cycle_at")),
            "launches": list(finish.get("launches") or []),
            "skips": list(finish.get("skips") or []),
            "fold_skips": int(finish.get("fold_skips") or 0),
            "fold_skips_already_named": list(finish.get("already_named") or []),
            "skips_truncated": int(finish.get("skips_truncated") or 0),
            "truncated": list(finish.get("truncated") or []),
            "budget_seconds": int(finish.get("budget_seconds") or 0),
            "budget_exhausted": bool(finish.get("budget_exhausted")),
            # Job 285: the stage durations of the pass, so one read quotes them.
            "stages": list(finish.get("stages") or []),
            "stage_seconds": dict(finish.get("stage_seconds") or {}),
            "reconciliation": dict(finish.get("reconciliation") or {}),
            # Job 341: the skip counts the pass wrote, by code.
            "skip_counts": dict(finish.get("skip_counts") or {}),
            # Job 405: fresh dispatchable supply, counted apart from terminal
            # strands, so the queue never reads as silently stocked.
            "supply": dict(finish.get("supply") or {}),
            # Job 256: a stale-loaded loop is named on the newest cycle too.
            "stale_code": dict(finish.get("stale_code") or {}),
            "error": _text(finish.get("error")),
            "failed": bool(_text(finish.get("error"))),
            "age_seconds": age,
            "age_text": age_text(age) if age is not None else "unknown",
        }
    began = _stamp_epoch((begin or {}).get("at"))
    stalled_after = int(common["interval_seconds"]) + CYCLE_STALL_GRACE_SECONDS
    age = max(0, int(current - began)) if began else None
    if began is None:
        phase = "unknown"
        reason = "the newest cycle has a begin record with no readable time"
    elif age <= stalled_after:
        phase = "running"
        reason = (
            f"cycle {number} began {age_text(age)} and has not finished yet; "
            f"it is inside the {common['interval_seconds']}s interval"
        )
    else:
        phase = "stalled"
        reason = (
            f"cycle {number} began {age_text(age)} and never wrote its finish "
            f"record; a loaded loop whose pass did not close is a stall, not a "
            f"stopped service (stale after {stalled_after}s)"
        )
    return {
        **common,
        "phase": phase,
        "at": _text((begin or {}).get("at")),
        "began_at": _text((begin or {}).get("at")),
        "stale_code": dict((begin or {}).get("stale_code") or {}),
        "age_seconds": age,
        "age_text": age_text(age) if age is not None else "unknown",
        "stalled_after_seconds": stalled_after,
        "reason": reason,
    }


def read_cycle_journal_history(
    path,
    *,
    limit: int = 5,
    now=None,
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS,
) -> dict:
    """Job 252 — the last ``limit`` journaled cycles, newest first, with ages.

    ``read_cycle_journal`` answers "what is the newest pass doing". After a fold
    the operator's question is different: which passes ran, with what code, what
    did they launch, what did they skip, and how long ago was the newest one?
    The 06:16 PT pass sat invisible for ~45 minutes because nothing named its
    age. The newest cycle older than two intervals is a named stale warning
    here, so a loop that stopped cycling is visible without waiting for a log.
    """
    journal_path = Path(path).expanduser()
    rows = CycleJournal(journal_path).recent(MAX_CYCLE_JOURNAL_RECORDS)
    if isinstance(now, datetime):
        current = now.timestamp()
    elif now is None:
        current = time.time()
    else:
        current = float(now)
    interval = int(interval_seconds or DEFAULT_INTERVAL_SECONDS)
    stale_after = max(1, interval) * JOURNAL_STALE_INTERVALS

    # One entry per cycle number, in file order: a begin and its finish are the
    # same pass even when a trimmed journal lost the begin (a finish alone is
    # still a readable completed pass).
    parts_by_cycle: dict = {}
    order: list[int] = []
    for row in rows:
        phase = _text(row.get("phase"))
        if phase not in {"begin", "finish"}:
            continue
        number = row.get("cycle")
        if not isinstance(number, int):
            continue
        if number not in parts_by_cycle:
            parts_by_cycle[number] = {"begin": {}, "finish": {}}
            order.append(number)
        parts_by_cycle[number][phase] = row

    cycles: list[dict] = []
    for number in order:
        parts = parts_by_cycle[number]
        begin = parts["begin"] or {}
        finish = parts["finish"] or {}
        record = finish or begin
        ended = _stamp_epoch(record.get("at"))
        age = max(0, int(current - ended)) if ended else None
        error = _text(finish.get("error"))
        reason = ""
        if finish:
            phase = "complete"
        else:
            began = _stamp_epoch(begin.get("at"))
            stalled_after = int(begin.get("interval_seconds") or 0) + CYCLE_STALL_GRACE_SECONDS
            if not began:
                phase = "unknown"
                reason = "the cycle has a begin record with no readable time"
            elif max(0, int(current - began)) <= stalled_after:
                phase = "running"
                reason = f"cycle {number} has not finished yet"
            else:
                phase = "stalled"
                reason = (
                    f"cycle {number} began {age_text(max(0, int(current - began)))} "
                    "and never wrote its finish record"
                )
        cycles.append(
            {
                "cycle": number,
                "phase": phase,
                "at": _text(record.get("at")),
                "began_at": _text(finish.get("began_at")) or _text(begin.get("at")),
                "finished_at": _text(finish.get("at")),
                "duration_seconds": finish.get("duration_seconds"),
                "next_cycle_at": _text(finish.get("next_cycle_at")),
                "code_stamp": _text(record.get("code_stamp")),
                "host": _text(record.get("host")),
                "pid": record.get("pid"),
                "interval_seconds": int(record.get("interval_seconds") or 0) or interval,
                "launches": list(finish.get("launches") or []),
                "skips": list(finish.get("skips") or []),
                "fold_skips": int(finish.get("fold_skips") or 0),
                # Job 285: the stage durations of each journaled cycle.
                "stages": list(finish.get("stages") or []),
                "stage_seconds": dict(finish.get("stage_seconds") or {}),
                "reconciliation": dict(finish.get("reconciliation") or {}),
                # Job 256: both heads and the loaded process's age, per cycle.
                "stale_code": dict(finish.get("stale_code") or {}),
                "error": error,
                "failed": bool(error),
                "age_seconds": age,
                "age_text": age_text(age) if age is not None else "unknown",
                "reason": reason,
            }
        )

    newest_first = list(reversed(cycles))
    shown = newest_first[: max(1, int(limit or 1))]
    newest = shown[0] if shown else None
    stale = bool(
        newest
        and newest.get("age_seconds") is not None
        and newest["age_seconds"] > stale_after
    )
    warning = ""
    if stale:
        warning = (
            f"the newest cycle ({newest['cycle']}) last moved {newest['age_text']}, "
            f"more than {JOURNAL_STALE_INTERVALS} intervals ({stale_after}s): "
            "the loop is not cycling"
        )
    return {
        "journal": str(journal_path),
        "interval_seconds": interval,
        "stale_after_seconds": stale_after,
        "count": len(shown),
        "cycles": shown,
        "newest": newest,
        "age_seconds": newest.get("age_seconds") if newest else None,
        "age_text": newest.get("age_text", "unknown") if newest else "unknown",
        "stale": stale,
        "warning": warning,
        "reason": "" if shown else "no cycle has been journaled yet",
    }


def render_cycle_journal(payload: dict) -> str:
    """Job 252 — the journal read as plain lines for a terminal or a record."""
    payload = payload or {}
    lines = [
        f"Cycle journal: {payload.get('journal') or 'unknown'} — "
        f"{payload.get('count', 0)} cycle(s), newest first; "
        f"interval {payload.get('interval_seconds')}s, "
        f"stale after {payload.get('stale_after_seconds')}s"
    ]
    if not payload.get("cycles"):
        lines.append(
            "  no cycle has been journaled yet: "
            f"{payload.get('reason') or 'the journal is missing or empty'}"
        )
        return "\n".join(lines)
    for entry in payload["cycles"]:
        lines.append(
            f"  cycle {entry.get('cycle')} {entry.get('phase')} at "
            f"{entry.get('at') or 'an unknown time'} — {entry.get('age_text')}, "
            f"code {entry.get('code_stamp') or 'unknown'}, "
            f"host {entry.get('host') or 'unknown'}, "
            f"pid {entry.get('pid') if entry.get('pid') is not None else 'unknown'}"
        )
        launches = entry.get("launches") or []
        lines.append(f"    launches: {len(launches)}")
        for launch in launches:
            lines.append(
                f"      {launch.get('task_id') or '?'} "
                f"'{launch.get('name') or ''}' "
                f"host={launch.get('host') or '?'} "
                f"action={launch.get('action') or '?'}: "
                f"{launch.get('reason') or 'no reason recorded'}"
            )
        skips = entry.get("skips") or []
        lines.append(
            f"    named skips: {len(skips)} ({entry.get('fold_skips') or 0} fold)"
        )
        for skip in skips:
            lines.append(
                f"      {skip.get('task_id') or '?'} "
                f"'{skip.get('name') or ''}' "
                f"[{skip.get('code') or 'no code'}]: "
                f"{skip.get('reason') or 'no reason recorded'}"
            )
        supply = entry.get("supply") or {}
        if supply:
            # Job 405: supply and terminal strands are separate numbers.
            lines.append(
                f"    supply: {int(supply.get('fresh_dispatchable') or 0)} fresh "
                f"dispatchable, {int(supply.get('terminal_strands') or 0)} "
                f"terminal strand(s) named, "
                f"{int(supply.get('terminated_tasks') or 0)} task(s) moved out of "
                "approved"
            )
        stages = entry.get("stages") or []
        if stages:
            # Job 285: the stage durations, so the read names where the interval
            # went instead of leaving a 300s sweep to be inferred.
            shown = ", ".join(
                f"{row.get('step') or '?'} "
                f"{float(row.get('seconds') or 0.0):.1f}s"
                for row in stages[:10]
                if isinstance(row, dict)
            )
            lines.append(f"    stages: {shown}")
        stale = entry.get("stale_code") or {}
        if stale.get("stale") or stale.get("code"):
            # Job 256: the stale-loaded loop is named with both heads and its
            # age, so a reader sees why the process is not running the batch.
            lines.append(
                f"    {str(stale.get('code') or STALE_CODE).upper()}: loaded "
                f"{(stale.get('loaded_head') or 'unknown')[:12]} != live batch "
                f"{(stale.get('batch_head') or 'unknown')[:12]} "
                f"({stale.get('age_text') or 'age unknown'}) — "
                f"{stale.get('action') or 'no restart decision'}"
                + (f": {stale.get('reason')}" if stale.get("reason") else "")
            )
        if entry.get("error"):
            lines.append(f"    FAILED: {entry['error']}")
        if entry.get("reason") and entry.get("phase") != "complete":
            lines.append(f"    {entry['reason']}")
    if payload.get("warning"):
        lines.append(f"STALE WARNING: {payload['warning']}")
    return "\n".join(lines)


class ReconciledStore:
    """Job 246 — what was reconciled once, so a converged store stops writing.

    Two writes in the 06:52 wound repeated every pass: a terminal task was
    resolved complete, the duplicate strand beside the fold still read pending,
    and the label audit put the task back to ``approved``; each pass then
    re-reported the same strand with a new attempt number (attempt 262+). The
    loop got the same answer every cycle and rewrote the same records. This
    store remembers the answer already applied, keyed by its evidence, so a
    second cycle with the same evidence writes nothing: the records converge and
    then stay byte for byte as they read. It is bounded and never deletes a
    task or a job record.
    """

    def __init__(self, path):
        self.path = Path(path).expanduser()

    def _load(self) -> dict:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def seen(self, key: str) -> dict:
        entry = self._load().get(str(key))
        return entry if isinstance(entry, dict) else {}

    def count(self) -> int:
        return len(self._load())

    # Job 254: a capped continuation needs a durable cursor, so the next pass
    # resumes after the last task this one considered instead of re-reading the
    # same head of the approved list every cycle.
    def cursor(self, name: str) -> str:
        entry = self.seen(f"_cursor:{name}")
        value = entry.get("task_id") if isinstance(entry, dict) else ""
        return value if isinstance(value, str) else ""

    def set_cursor(self, name: str, task_id: str = "") -> None:
        key = f"_cursor:{name}"
        if not task_id:
            state = self._load()
            if key in state:
                state.pop(key, None)
                self._write(state)
            return
        self.remember(key, task_id=task_id)

    def remember(self, key: str, **fields) -> dict:
        state = self._load()
        entry = state.get(str(key))
        entry = dict(entry) if isinstance(entry, dict) else {}
        entry.update({name: value for name, value in fields.items() if value is not None})
        entry.setdefault("first_at", now_iso())
        entry["at"] = now_iso()
        state[str(key)] = entry
        if len(state) > MAX_RECONCILED_KEYS:
            ordered = sorted(
                state.items(), key=lambda item: str(item[1].get("at") or ""), reverse=True
            )
            state = dict(ordered[:MAX_RECONCILED_KEYS])
        self._write(state)
        return entry

    def _write(self, state: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(state, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, self.path)


# The ETA's basis is the task's planned steps (job 123 owns that format). Eight
# minutes a step is a real estimate from the runs seen so far, bounded so a job
# never promises a whole day or a suspicious two minutes.
MINUTES_PER_PLAN_STEP = 8
MIN_ETA_MINUTES = 10
MAX_ETA_MINUTES = 240
STAGES = ("starting", "building", "verifying", "folding", "folded")
# Stages worth an update while the build runs; the fold gets its own report.
UPDATE_STAGES = frozenset({"building", "verifying", "folding"})
VERIFY_OUTCOMES = frozenset(
    {
        "no_commit",
        "empty_diff",
        "out_of_scope",
        "verify_failed",
        "dirty_worktree",
        "tests_failed",
        # Job 193: no runner was available, so nothing was verified. It is a
        # verify stop, never a suite failure.
        "verify_unavailable",
    }
)
FOLD_OUTCOMES = frozenset(
    {"fold_failed", "push_failed", "fold_conflict", "rebase_blocked", "rebase_failed"}
)
FAILED_OUTCOMES = VERIFY_OUTCOMES | FOLD_OUTCOMES | {
    "error",
    "worktree_missing",
    "slot_busy",
    "tmux_failed",
    "session_not_ready",
    "timeout",
    "idle_without_commit",
}
SENT_OUTCOMES = frozenset({"sent", "dry_run"})
# Job 147 removed the fold text; job 161 removed the rest. EVERY building
# update — job started, progress/stage, fold/completion and a blocker — is app
# only. This is a removal, not a setting: no flag turns a building-update text
# back on, and nothing falls back to text when the app feed cannot be written
# (that update is recorded undelivered). Keyed by the ``publish`` event name, so
# no caller can route a building update through the gateway. The day rule's own
# messages (``reason_ask``, ``no_show_notice``) are not building updates and keep
# their channel.
APP_ONLY_EVENTS = frozenset(
    {
        "fold",
        "completion",
        "build_started",
        "started",
        "progress",
        "stage",
        "blocked",
        # Job 218: a new owner approval card is app-only, like a blocker.
        "approval",
    }
)
APPROVAL_ACTOR = "owner"

_LABEL = re.compile(r"^\s*(?:Job|Task)\s+#?\d+\s*[:.\-—]\s*", re.IGNORECASE)


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _compact(value: object, limit: int) -> str:
    text = " ".join(_text(value).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _stage_outcome(outcome) -> str:
    """A one-word result for a timed step, for the journal (job 285)."""
    if isinstance(outcome, dict):
        return _compact(
            outcome.get("outcome") or outcome.get("decision") or "", 40
        )
    if isinstance(outcome, (list, tuple)):
        return f"{len(outcome)} item(s)"
    return _text(outcome)


FLAG_BLOCKERS_UNKNOWN = "UNKNOWN"


def flag_blockers_step(runtime, *, source: str = "", now: float | None = None) -> dict:
    """Job 712: run the real flag_blockers capability or report UNKNOWN.

    The online cycle step must complete on every runtime object shape. A shape
    with no callable ``flag_blockers`` (or one whose capability raises the live
    tuple AttributeError) is named UNKNOWN with its source and age; it never
    raises and never invents zero blockers.
    """
    observed_at = float(now if now is not None else time.time())
    stamp = _iso(datetime.fromtimestamp(observed_at, timezone.utc))
    source_text = source or (
        f"{type(runtime).__module__}.{type(runtime).__qualname__}.flag_blockers"
    )
    method = getattr(runtime, "flag_blockers", None)
    problem = ""
    if not callable(method):
        problem = (
            f"the runtime object {type(runtime).__name__} has no callable "
            "flag_blockers method, so blockers are UNKNOWN (not zero)"
        )
    else:
        try:
            result = method()
        except AttributeError as exc:
            problem = (
                f"the flag_blockers capability on {type(runtime).__name__} raised "
                f"AttributeError: {exc}; blockers are UNKNOWN (not zero)"
            )
        else:
            if isinstance(result, dict):
                return result
            problem = (
                f"flag_blockers on {type(runtime).__name__} returned "
                f"{type(result).__name__}, not a mapping; blockers are UNKNOWN (not zero)"
            )
    return {
        "outcome": FLAG_BLOCKERS_UNKNOWN,
        "status": FLAG_BLOCKERS_UNKNOWN,
        "blockers": FLAG_BLOCKERS_UNKNOWN,
        "capability": "flag_blockers",
        "runtime_type": type(runtime).__name__,
        "source": source_text,
        "observed_at": stamp,
        "age_seconds": 0.0,
        "age_text": "0s",
        "reason": problem,
    }


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _epoch(value: object) -> float:
    """A recorded epoch, or 0 for anything that is not a number (never a guess)."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return 0.0


def _stamp_epoch(value: object) -> float:
    """An ISO timestamp as an epoch, or 0 when it is not one (never a guess)."""
    if not isinstance(value, str) or not value.strip():
        return 0.0
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


# -- names and ETAs (Dec 8 20:04 rule) ---------------------------------------


def plan_steps(task) -> list[str]:
    """The task's planned steps as they exist; no new step vocabulary here.

    Job 123 owns the planned-step format, so this reads whatever ``plan`` holds
    and never rewrites it. A task with no plan is one step.
    """
    plan = list(getattr(task, "plan", []) or [])
    return [str(step).strip() for step in plan if str(step).strip()]


def job_name(task, *, fallback: str = "") -> str:
    """A short, plain-language name for a job: its title, without the number.

    A name Curator already recorded is returned unchanged, so a re-run never
    renames a job the owner has already seen.
    """
    recorded = _compact(getattr(task, "display_name", ""), MAX_NAME_CHARS)
    if recorded:
        return recorded
    title = _compact(_LABEL.sub("", _text(getattr(task, "title", ""))), MAX_NAME_CHARS)
    if title:
        return title
    task_id = _text(getattr(task, "task_id", "")) or ""
    if task_id:
        return f"Task {task_id[2:8]}" if task_id.startswith("t-") else task_id
    return _compact(fallback, MAX_NAME_CHARS) or "Untitled job"


def estimate_eta(task, *, now: datetime | None = None) -> tuple[int, str]:
    """``(minutes, eta_at)`` for a job, derived from its planned steps."""
    count = max(1, len(plan_steps(task)))
    minutes = min(MAX_ETA_MINUTES, max(MIN_ETA_MINUTES, count * MINUTES_PER_PLAN_STEP))
    moment = now or _utcnow()
    return minutes, _iso(moment + timedelta(minutes=minutes))


def eta_text(minutes: int) -> str:
    """How an ETA is said to the owner: minutes under an hour, else h/m."""
    value = max(0, int(minutes or 0))
    if value < 60:
        return f"about {value} minutes"
    hours, rest = divmod(value, 60)
    if not rest:
        return f"about {hours} hour{'s' if hours != 1 else ''}"
    return f"about {hours}h {rest}m"


# -- the channels (folds app-only; stages and blockers keep the text) ---------


def compose_stage_update(*, name: str, eta: str, what: str) -> str:
    """One plain-language line for a build that started or reached a stage."""
    body = f"'{name}' is in progress ({eta}). {what}"
    return _compact(with_address(body), MAX_MESSAGE_CHARS)


def compose_fold_report(
    *,
    name: str,
    landed: str,
    proven: str,
    next_name: str = "",
    next_eta: str = "",
) -> str:
    """The team report for a fold: what landed, what was proven, what is next."""
    parts = [f"'{name}' has landed. What landed: {landed}. What was proven: {proven}."]
    if next_name:
        parts.append(f"What is next: {next_name} ({next_eta}).")
    else:
        parts.append("What is next: nothing else is approved, so I am waiting for the next task.")
    return _compact(with_address(" ".join(parts)), MAX_MESSAGE_CHARS)


class UpdateFeed:
    """The app's notification feed: one JSON line per update, newest read first.

    The app surfaces the SAME update the owner was messaged about (Vincent, Dec
    8 21:44 PT). Rendering is job 128's work; this store holds the update itself
    — event, job, name, ETA, plain-language text.
    """

    def __init__(self, path):
        self.path = Path(path).expanduser()

    def append(self, record: dict) -> dict:
        payload = dict(record or {})
        payload.setdefault("at", now_iso())
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
        fd = os.open(self.path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        self._trim_if_needed()
        return payload

    def recent(self, limit: int = 20) -> list[dict]:
        """The newest updates first; a missing or broken feed is an empty list."""
        if limit <= 0:
            return []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        records: list[dict] = []
        for line in reversed(lines):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                records.append(item)
            if len(records) >= limit:
                break
        return records

    def _trim_if_needed(self) -> None:
        """Keep the feed bounded; trimming is best effort and never raises."""
        try:
            if self.path.stat().st_size <= MAX_FEED_BYTES:
                return
            lines = self.path.read_text(encoding="utf-8").splitlines()[-MAX_FEED_RECORDS:]
        except OSError:
            return
        try:
            temp = self.path.with_name(self.path.name + ".tmp")
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self.path)
        except OSError:
            return


def _surface_identity(summary: str) -> str:
    """Stable identity of a surfaced card, ignoring volatile detail.

    Stall/block summaries embed the changing reason/attempt, so exact
    text never dedupes; job name + stage does. Everything else is exact.
    """
    text = " ".join(str(summary or "").split())
    match = re.match(r"^'(.+?)' is (?:at the|blocked at the) (\w+) stage", text)
    if match:
        return f"job-stage:{match.group(1)}:{match.group(2)}"
    match = re.match(r"^Resume branch '([^']+)'", text)
    if match:
        return f"strand:{match.group(1)}"
    return f"exact:{text}"


class UpdateLedger:
    """What was notified and messaged, so one event is never reported twice.

    The ledger survives a restart, which is what makes the report trigger
    idempotent: the same fold is not texted again on the next cycle.
    """

    def __init__(self, path):
        self.path = Path(path).expanduser()

    def _load(self) -> dict:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def get(self, key: str) -> dict:
        entry = self._load().get(str(key))
        return entry if isinstance(entry, dict) else {}

    def entries(self) -> dict:
        """A copy of the whole ledger, for the loop's remote-tracking pass."""
        try:
            return dict(self._load())
        except OSError:
            return {}

    def mark(self, key: str, **fields) -> dict:
        state = self._load()
        entry = state.get(str(key))
        entry = dict(entry) if isinstance(entry, dict) else {}
        entry.update({name: value for name, value in fields.items() if value is not None})
        entry.setdefault("first_at", now_iso())
        entry["at"] = now_iso()
        state[str(key)] = entry
        if len(state) > MAX_LEDGER_KEYS:
            # Audit Dec 16 13:58: surface: dedupe keys were evicted by
            # fold/stage churn at the 500 cap, so _surface re-created the
            # same stall/block cards every cycle (1,298 kind=other).
            # Dedupe keys are never evicted; other keys trim to fit.
            surface = {k: v for k, v in state.items() if k.startswith("surface:")}
            rest = sorted(
                ((k, v) for k, v in state.items() if not k.startswith("surface:")),
                key=lambda item: str(item[1].get("at") or ""), reverse=True,
            )
            keep = max(0, MAX_LEDGER_KEYS - len(surface))
            state = dict(rest[:keep]); state.update(surface)
        self._write(state)
        return entry

    def _write(self, state: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(state, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, self.path)


class TeamUpdater:
    """Publish one update once per event, to the channel the event allows.

    Every building update is app-only (job 161, extending job 147): job started,
    progress/stage, fold/completion and a blocker are written to the app feed
    and never texted. A day-rule message keeps the gateway path.

    The gateway owns the send guards (enable switch, allowlist, sender identity,
    rate limits, quiet hours, dry run); this class owns the update's identity:
    its key, its plain-language text, the quiet-hours deferral for the messages
    that still go out, and the honest record of a send that did not happen.
    """

    def __init__(
        self,
        *,
        feed: UpdateFeed,
        ledger: UpdateLedger,
        gateway=None,
        audit=None,
        clock=time.time,
        local_now=None,
        quiet_start: str = QUIET_START,
        quiet_end: str = QUIET_END,
        dry_run: bool = False,
    ):
        self.feed = feed
        self.ledger = ledger
        self.gateway = gateway
        self.audit = audit
        self.clock = clock
        self.local_now = local_now or (lambda: datetime.now())
        self.quiet_start = quiet_start
        self.quiet_end = quiet_end
        self.dry_run = bool(dry_run)

    def publish(
        self,
        *,
        key: str,
        event: str,
        text: str,
        payload: dict | None = None,
    ) -> dict:
        """Write the notification once and send a text only if the event allows; never raises."""
        body = _compact(text, MAX_MESSAGE_CHARS)
        result = {"key": str(key), "event": str(event), "notification": "duplicate", "message": {}}
        if not body:
            self._audit("update_empty", key=key, event=event)
            result["message"] = {"outcome": "empty", "reason": "there was nothing to say"}
            return result
        try:
            record = self.ledger.get(key)
        except OSError as exc:
            record = {}
            self._audit("ledger_unreadable", key=key, error=str(exc)[:300])
        app_only = str(event) in APP_ONLY_EVENTS
        if not record.get("notified_at"):
            details = dict(payload or {})
            feed_written = True
            try:
                self.feed.append(
                    {
                        "kind": "update",
                        "event": str(event),
                        "key": str(key),
                        "text": body,
                        "payload": details,
                        **{name: details[name] for name in ("job_id", "task_id", "name", "eta") if name in details},
                    }
                )
            except OSError as exc:
                # The app channel failed: say so, and do not pretend the update
                # was surfaced. An app-only event is never texted as a fallback
                # (job 147), so a fold with no feed is recorded as undelivered.
                feed_written = False
                self._audit("update_feed_failed", key=key, error=str(exc)[:300])
                result["notification"] = "failed"
            else:
                result["notification"] = "written"
            if feed_written or not app_only:
                try:
                    self.ledger.mark(key, notified_at=now_iso(), event=str(event))
                except OSError as exc:
                    self._audit("ledger_write_failed", key=key, error=str(exc)[:300])

        if app_only:
            # The feed is the only channel for this event. There is no text
            # branch, no quiet-hour deferral, and no flag to turn one on.
            outcome = (
                {
                    "outcome": "app_only",
                    "reason": "fold and completion news goes to the app feed only; nothing is texted",
                }
                if result["notification"] != "failed"
                else {
                    "outcome": "undelivered",
                    "reason": "the app feed could not be written; a fold is never texted instead",
                }
            )
            self._mark_message(key, outcome)
            result["message"] = outcome
            self._audit(
                "update_app_only",
                key=key,
                event=event,
                notification=result["notification"],
                outcome=outcome["outcome"],
            )
            return result

        message = record.get("message") if isinstance(record.get("message"), dict) else {}
        if str(message.get("outcome") or "") in SENT_OUTCOMES:
            result["message"] = dict(message)
            return result

        if self._quiet_now():
            self._mark_message(key, {"outcome": "deferred", "reason": f"quiet hours {self.quiet_start}-{self.quiet_end}"})
            result["message"] = {"outcome": "deferred", "reason": f"quiet hours {self.quiet_start}-{self.quiet_end}"}
            self._audit("update_deferred", key=key, event=event)
            return result

        if self.dry_run:
            self._mark_message(key, {"outcome": "dry_run", "reason": "the loop was run with --dry-run"})
            result["message"] = {"outcome": "dry_run", "reason": "the loop was run with --dry-run"}
            self._audit("update_dry_run", key=key, event=event)
            return result

        if self.gateway is None:
            outcome = {"outcome": "unconfigured", "reason": "no Apple gateway is wired in"}
            self._mark_message(key, outcome)
            result["message"] = outcome
            self._audit("update_unconfigured", key=key, event=event)
            return result

        try:
            sent = self.gateway.send(body)
        except Exception as exc:  # a sender must never take the loop down
            outcome = {"outcome": "blocked", "reason": f"{type(exc).__name__}: {exc}"[:300]}
        else:
            outcome = sent.to_dict() if hasattr(sent, "to_dict") else dict(sent or {})
            outcome = {
                "outcome": str(outcome.get("outcome") or "unknown"),
                "reason": _compact(outcome.get("reason"), 300),
                "text_len": outcome.get("text_len"),
                "at": outcome.get("at"),
            }
        self._mark_message(key, outcome)
        result["message"] = outcome
        self._audit(
            "update_message",
            key=key,
            event=event,
            outcome=outcome.get("outcome"),
            reason=outcome.get("reason"),
        )
        return result

    # -- helpers -------------------------------------------------------------

    def _quiet_now(self) -> bool:
        try:
            return in_quiet_window(self.quiet_start, self.quiet_end, self.local_now())
        except Exception:
            # An unreadable clock is not permission to text at night.
            return True

    def _mark_message(self, key: str, outcome: dict) -> None:
        try:
            self.ledger.mark(key, message=dict(outcome), message_at=now_iso())
        except OSError as exc:
            self._audit("ledger_write_failed", key=key, error=str(exc)[:300])

    def _audit(self, name: str, **detail) -> None:
        if self.audit is None:
            return
        try:
            self.audit.record(
                {
                    "kind": "curator-online",
                    "event": name,
                    "detail": json.dumps(detail, sort_keys=True, default=str)[:1500],
                }
            )
        except Exception:
            pass


# -- launching the manager ---------------------------------------------------


# Job 284: the launcher hands its host identity to the manager it spawns, so a
# refill journaled by the child names the same host as the fold that freed it.
HOST_ENV = "COS_TEAM_HOST"


@dataclass
class ManagerLauncher:
    """Start the documented ``curator-team manage`` command for one task.

    This is the established launch pattern: the subcommand comes before the
    batch options, ``PYTHONPATH=src`` and Homebrew on PATH, from the batch
    worktree, and no ``--notify`` (the loop reports, the manager does not).
    """

    python: str
    batch_branch: str
    batch_worktree: Path
    team_config: Path | None = None
    log_dir: Path | None = None
    # Job 284: this launcher's host, carried into the manager it spawns.
    host: str = ""

    def argv(self, task_id: str) -> list[str]:
        argv = [str(self.python), "-m", "curator_team.cli", "manage", str(task_id)]
        if self.team_config is not None:
            argv.extend(["--config", str(self.team_config)])
        argv.extend(
            [
                "--batch-branch",
                str(self.batch_branch),
                "--batch-worktree",
                str(self.batch_worktree),
            ]
        )
        return argv

    def __call__(self, task) -> dict:
        task_id = _text(getattr(task, "task_id", ""))
        worktree = Path(self.batch_worktree)
        if not task_id:
            raise TeamContractError("the task has no id, so the manager cannot be launched")
        if not worktree.is_dir():
            raise TeamContractError(f"the batch worktree does not exist: {worktree}")
        # Job 199: the manager records which launcher it is, so the claim and
        # the loop's own record can name a manual launch and a loop launch
        # apart while both pass the same lock.
        env = safe_env({"PYTHONPATH": "src", CLAIM_KIND_ENV: CLAIM_LOOP})
        if self.host:
            # Job 284: the child manager journals and refills as this host.
            env[HOST_ENV] = str(self.host)
        path = env.get("PATH") or "/usr/bin:/bin"
        if not path.startswith(HOMEBREW_BIN + ":"):
            path = f"{HOMEBREW_BIN}:{path}"
        env["PATH"] = path
        log_dir = Path(self.log_dir) if self.log_dir is not None else worktree / ".online-logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"manage-{task_id}.log"
        argv = self.argv(task_id)
        with open(log_path, "ab") as handle:
            proc = subprocess.Popen(
                argv,
                cwd=str(worktree),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        return {"pid": proc.pid, "log": str(log_path), "argv": argv}


# -- the loop ----------------------------------------------------------------


@dataclass
class CycleSummary:
    """What one pass of the loop did, for the log and the CLI output."""

    at: str = ""
    picks: list[dict] = field(default_factory=list)
    observed: list[dict] = field(default_factory=list)
    reported: list[dict] = field(default_factory=list)
    surfaced: list[dict] = field(default_factory=list)
    cleared: dict = field(default_factory=dict)
    # Job 246: what the fold-skip reconciliation did, and the pass's journal row.
    reconciliation: dict = field(default_factory=dict)
    journal: dict = field(default_factory=dict)
    # Job 254: what the cycle budget kept out of this pass, and the bounded
    # folded-session drain report.
    truncated: list[dict] = field(default_factory=list)
    sessions: dict = field(default_factory=dict)
    peer: dict = field(default_factory=dict)
    # Job 256: the loaded-head / live-batch-head comparison for this pass.
    stale_code: dict = field(default_factory=dict)
    done: list[dict] = field(default_factory=list)
    limbo: dict = field(default_factory=dict)
    day: dict = field(default_factory=dict)
    inbox: dict = field(default_factory=dict)
    blockers: dict = field(default_factory=dict)
    approvals: dict = field(default_factory=dict)
    candidates: dict = field(default_factory=dict)
    # Job 226: the pass that runs again after this cycle's folds landed.
    candidates_post_fold: dict = field(default_factory=dict)
    # Job 267: the fold-triggered refill decision and its one-line quote.
    fold_refill: dict = field(default_factory=dict)
    sync: dict = field(default_factory=dict)
    looking: dict = field(default_factory=dict)
    staged: dict = field(default_factory=dict)
    # Job 214: Call Me Back — the notification-first, one-call pass.
    callback: dict = field(default_factory=dict)
    # Job 405: the queue supply this pass published, with the fresh
    # dispatchable count kept apart from the terminal strands.
    supply: dict = field(default_factory=dict)
    # Job 128: the jobs this pass gave a name and an ETA (id -> what was set).
    named: list[str] = field(default_factory=list)
    # Job 253 (Mac 246 keep-both): every step/candidate this pass named as
    # skipped, and the pass's own code/duration stamp.
    skips: list[dict] = field(default_factory=list)
    # Job 285: each step's start offset and duration, for the journal.
    stages: list[dict] = field(default_factory=list)
    code_stamp: str = ""
    duration_seconds: float = 0.0
    health: dict = field(default_factory=dict)
    error: str = ""

    def to_dict(self) -> dict:
        return {
            "at": self.at,
            "picks": list(self.picks),
            "observed": list(self.observed),
            "reported": list(self.reported),
            "surfaced": list(self.surfaced),
            "cleared": dict(self.cleared),
            "reconciliation": dict(self.reconciliation),
            "journal": dict(self.journal),
            "truncated": list(self.truncated),
            "sessions": dict(self.sessions),
            "peer": dict(self.peer),
            "stale_code": dict(self.stale_code),
            "done": list(self.done),
            "limbo": dict(self.limbo),
            "day": dict(self.day),
            "inbox": dict(self.inbox),
            "blockers": dict(self.blockers),
            "approvals": dict(self.approvals),
            "candidates": dict(self.candidates),
            "candidates_post_fold": dict(self.candidates_post_fold),
            "fold_refill": dict(self.fold_refill),
            "sync": dict(self.sync),
            "looking": dict(self.looking),
            "staged": dict(self.staged),
            "callback": dict(self.callback),
            "supply": dict(self.supply),
            "named": list(self.named),
            "skips": list(self.skips),
            "stages": list(self.stages),
            "code_stamp": self.code_stamp,
            "duration_seconds": self.duration_seconds,
            "health": dict(self.health),
            "error": self.error,
        }

    def markdown(self) -> str:
        launched = [pick for pick in self.picks if pick.get("action") == "launch"]
        lines = [
            "## Curator online — one cycle",
            "",
            f"- at: {self.at}",
            f"- code stamp: {self.code_stamp or 'unknown'}",
            f"- launches: {len(launched)}",
            f"- builds observed: {len(self.observed)}",
            f"- updates reported: {len(self.reported)}",
            f"- surfaced for the owner: {len(self.surfaced)}",
            *(
                [
                    "- blocker flags: UNKNOWN — "
                    f"{(self.blockers or {}).get('reason') or 'the capability did not report'}; "
                    f"source {(self.blockers or {}).get('source') or 'unknown'}, "
                    f"age {(self.blockers or {}).get('age_text') or 'unknown'}"
                ]
                if str((self.blockers or {}).get("outcome") or "").upper()
                == FLAG_BLOCKERS_UNKNOWN
                else [
                    f"- blocker flags queued: {len((self.blockers or {}).get('queued') or [])}",
                    f"- blocker notifications sent: {len((self.blockers or {}).get('notified') or [])}",
                ]
            ),
            (
                f"- candidates reconciled: {(self.candidates or {}).get('cleared', 0)} "
                f"({len((self.candidates or {}).get('offered') or [])} still offered)"
            ),
            f"- stale work cleared: {self.cleared.get('cleared', 0) if self.cleared else 0}",
            (
                f"- fold-skip reconciliation: {self.reconciliation.get('outcome')} — "
                f"{len(self.reconciliation.get('settled') or [])} settled, "
                f"{len(self.reconciliation.get('restored') or [])} restored, "
                f"{len(self.reconciliation.get('already') or [])} already converged, "
                f"{len(self.reconciliation.get('deferred') or [])} deferred"
                if self.reconciliation
                else "- fold-skip reconciliation: not run"
            ),
            (
                f"- fold refill: {self.fold_refill.get('decision')} — "
                f"{self.fold_refill.get('quote') or 'no quote recorded'}"
                if self.fold_refill
                else "- fold refill: not run"
            ),
            (
                f"- journal: cycle {self.journal.get('cycle')} "
                f"{self.journal.get('phase')}, "
                f"{len(self.journal.get('launches') or [])} launch(es), "
                f"{len(self.journal.get('skips') or [])} skip(s), "
                f"{self.journal.get('fold_skips') or 0} fold skip(s), code "
                f"{self.journal.get('code_stamp') or 'unknown'}"
                if self.journal
                else "- journal: this pass has no journal entry"
            ),
            (
                f"- budget: {self.journal.get('budget_seconds', 0)}s, "
                f"{self.journal.get('truncated_count', 0)} step(s) named as "
                f"truncated, {self.journal.get('already_named_count', 0)} fold name(s) "
                "already reported"
                if self.journal
                else "- budget: no journaled pass"
            ),
            (
                f"- sessions: {self.sessions.get('outcome')} — "
                f"{len(self.sessions.get('stopped') or [])} stopped, "
                f"{len(self.sessions.get('respawned') or [])} respawned and drained, "
                f"{self.sessions.get('sockets_scanned', 0)} of "
                f"{self.sessions.get('sockets_total', 0)} socket(s) scanned, "
                f"{len(self.sessions.get('deferred_sockets') or [])} deferred, "
                f"{self.sessions.get('cached', 0)} cached"
                if self.sessions
                else "- sessions: not drained"
            ),
            (
                "- stages: "
                + ", ".join(
                    f"{row.get('step')} {float(row.get('seconds') or 0.0):.0f}s"
                    for row in self.stages[:8]
                )
                if self.stages
                else "- stages: no step was timed"
            ),
            (
                f"- stale code: loaded {self.stale_code.get('loaded_head') or 'unknown'} "
                f"!= live batch {self.stale_code.get('batch_head') or 'unknown'} "
                f"({self.stale_code.get('age_text') or 'age unknown'}) — "
                f"{self.stale_code.get('action') or 'no restart decision'}"
                if self.stale_code.get("stale")
                else "- stale code: the loaded head matches the live batch head"
            ),
            (
                "- limbo: active since " + (self.limbo.get("entered_at") or "an unknown time")
                + " — no job launches"
                if self.limbo.get("active")
                else "- limbo: off"
            ),
        ]
        if self.looking:
            outcome = self.looking.get("outcome") or "not looked"
            devices = ", ".join(self.looking.get("devices") or []) or "no device"
            lines.append(
                f"- looking: {outcome} ({devices}); {self.looking.get('sightings', 0)} "
                f"sighting(s), {len(self.looking.get('problems') or [])} problem(s)"
            )
        if self.sync:
            synced = [
                f"{name} {entry.get('outcome')}"
                for name, entry in sorted((self.sync.get("hosts") or {}).items())
            ]
            lines.append(
                "- state sync: " + ("; ".join(synced) if synced else "no host answered")
                + f"; {len(self.sync.get('applied') or [])} record(s) applied, "
                f"{len(self.sync.get('conflicts') or [])} conflict(s)"
            )
        if self.day:
            lines.append(
                "- day: clocked in" if self.day.get("clocked_in") else "- day: not clocked in"
            )
            if self.day.get("mode"):
                lines.append(f"- day mode: {self.day.get('mode')}")
        if self.health:
            lines.append(
                f"- Curator: {self.health.get('state')} "
                f"(healthy: {self.health.get('healthy')}) — {self.health.get('detail')}"
            )
        for entry in (self.cleared or {}).get("tasks_resolved", []):
            lines.append(f"- resolved task {entry.get('task_id')}: {entry.get('state')} — {entry.get('reason')}")
        for entry in self.done:
            lines.append(
                f"- done {entry.get('job_id')}: saved at "
                f"{(entry.get('saved_head') or '(none)')[:12]}, "
                f"slot {entry.get('slots_before')} → {entry.get('slots_after')}"
                + (f" — {entry.get('reason')}" if entry.get("reason") else "")
            )
        if self.callback:
            lines.append(
                f"- call me back: {self.callback.get('outcome')} "
                f"({len(self.callback.get('notified') or [])} notified, "
                f"{len(self.callback.get('called') or [])} called, "
                f"{len(self.callback.get('held') or [])} held)"
            )
        for entry in (self.cleared or {}).get("records_reconciled", []):
            lines.append(
                f"- reconciled {entry.get('job_id')}: {entry.get('previous')} → {entry.get('state')}"
            )
        for entry in (self.cleared or {}).get("worktrees_freed", []):
            lines.append(f"- freed worktree {entry.get('worktree')}: {entry.get('reason')}")
        for entry in (self.cleared or {}).get("worktrees_kept", []):
            lines.append(f"- kept worktree {entry.get('worktree')}: {entry.get('reason')}")
        for pick in self.picks:
            host = f" [{pick.get('host')}]" if pick.get("host") and pick.get("host") != "mac" else ""
            lines.append(
                f"- pickup {pick.get('task_id')}{host}: {pick.get('action')} — {pick.get('reason')}"
            )
        for skip in self.skips:
            lines.append(
                f"- skipped {skip.get('step') or skip.get('task_id') or 'step'}: "
                f"{skip.get('reason')}"
            )
        if self.staged:
            staged = self.staged
            lines.append(
                f"- self-stage: {staged.get('outcome')} — {staged.get('reason')}"
                + (
                    f" (job {staged.get('job_number')}, {staged.get('task_id')}, "
                    f"origin {staged.get('origin')}, {staged.get('eta')})"
                    if staged.get("job_number")
                    else ""
                )
            )
        for item in self.observed:
            lines.append(
                f"- observed {item.get('job_id')}: stage {item.get('stage')}, "
                f"builder {'alive' if item.get('builder_alive') else 'not running'}"
            )
        for item in self.reported:
            lines.append(
                f"- reported {item.get('key')}: notification {item.get('notification')}, "
                f"message {item.get('message', {}).get('outcome')}"
            )
        for item in self.surfaced:
            lines.append(f"- surfaced {item.get('key')}: {item.get('outcome')}")
        for item in (self.blockers or {}).get("queued") or []:
            lines.append(f"- blocker flagged {item.get('key')}: {item.get('job_id')}")
        for item in (self.blockers or {}).get("notified") or []:
            lines.append(f"- blocker notified {item.get('key')}: {item.get('job_id')}")
        for item in (self.blockers or {}).get("failed") or []:
            lines.append(
                f"- blocker held {item.get('key')}: {item.get('reason')}"
            )
        if self.error:
            lines.append(f"- error: {self.error}")
        return "\n".join(lines)


def summarize_cycle(summary: dict) -> str:
    """One line for a running loop's stdout, from a cycle's own summary."""
    picks = summary.get("picks") or []
    launched = [pick for pick in picks if pick.get("action") == "launch"]
    observed = summary.get("observed") or []
    reported = summary.get("reported") or []
    surfaced = summary.get("surfaced") or []
    cleared = summary.get("cleared") or {}
    blockers = summary.get("blockers") or {}
    health = summary.get("health") or {}
    if str(blockers.get("outcome") or blockers.get("status") or "").upper() == FLAG_BLOCKERS_UNKNOWN:
        blocker_line = (
            "blockers UNKNOWN — "
            f"source {blockers.get('source') or 'unknown'}, "
            f"age {blockers.get('age_text') or 'unknown'}"
        )
    else:
        blocker_line = (
            f"blockers queued {len(blockers.get('queued') or [])}, "
            f"sent {len(blockers.get('notified') or [])}"
        )
    line = (
        f"{summary.get('at') or now_iso()} · launches {len(launched)} · "
        f"builds observed {len(observed)} · updates reported {len(reported)} · "
        f"surfaced {len(surfaced)} · cleared {cleared.get('cleared', 0)} · "
        f"done {len(summary.get('done') or [])} · "
        f"{blocker_line} · "
        f"Curator {health.get('state') or 'unknown'}"
    )
    for pick in picks:
        if pick.get("action") in {"skip", "launch_failed"}:
            line += f" · {pick.get('task_id')}: {pick.get('reason')}"
    limbo = summary.get("limbo") or {}
    if limbo.get("active"):
        line += " · limbo since " + (limbo.get("entered_at") or "an unknown time")
    synced = summary.get("sync") or {}
    if synced:
        line += f" · state sync {len(synced.get('applied') or [])} applied, " \
                f"{len(synced.get('conflicts') or [])} conflict(s)"
    staged = summary.get("staged") or {}
    if staged.get("outcome") == "staged":
        line += (
            f" · staged job {staged.get('job_number')} '{staged.get('title')}' "
            f"({staged.get('origin')})"
        )
    elif staged and staged.get("outcome") not in {"filled", "no_slot", "waiting"}:
        line += f" · staging {staged.get('outcome')}: {staged.get('reason')}"
    day = summary.get("day") or {}
    if day.get("mode") == MODE_AUTOPILOT:
        line += " · autopilot"
    elif day.get("clocked_in"):
        line += " · clocked in"
    elif day.get("action") == "called":
        line += f" · no-show call at {day.get('hour')}:00"
    if summary.get("error"):
        line += f" · error: {summary.get('error')}"
    return line


def job_folded(job) -> bool:
    """True only when the record itself shows the fold landed."""
    return _record_shows_fold(job)


def latest_report(job) -> dict:
    reports = getattr(job, "reports", []) if isinstance(getattr(job, "reports", []), list) else []
    for report in reversed(reports):
        if isinstance(report, dict):
            return report
    return {}


def stage_for(job) -> str:
    """The stage the record supports, never a guess past the evidence."""
    report = latest_report(job)
    if str(getattr(job, "state", "")) == "folded" or report.get("folded") is True:
        return "folded"
    outcome = str(report.get("outcome") or "")
    if outcome in FOLD_OUTCOMES:
        return "folding"
    if outcome in VERIFY_OUTCOMES:
        return "verifying"
    if report or str(getattr(job, "state", "")) in {"running"}:
        return "building"
    return "starting"


def _scope_overlap(left, right) -> str:
    """The exact file both scopes can write; a shared tree is not a conflict.

    Job 244: a directory entry is a grant, not a claim, so two jobs with the
    same whole-tree scope may run beside each other. Only a concrete file path
    (equal, or inside the other scope) can collide at launch.
    """
    return file_conflict(left, right)


# Job 541 (Dec 13 Mac drain): the local producer release had no guard the
# remote release (job 416) already had. Dan finished 534/536/538, his pane
# went idle/absent while Melisa's manager was still verifying/folding in
# the worktree, and _release_idle_slots moved the tree to worktrees-held
# mid-test: "working directory does not exist", job left dispatched, branch
# stranded, task excluded as existing-branch supply, Mac starved 0/3.
# A worktree is never moved while its manager may still be in it: a live or
# blocked slot claim, a live manager pid, or a dispatched/running record
# that moved inside the same 900s stale window the remote release uses.
WORKTREE_RELEASE_STALE_SECONDS = 900.0


def worktree_release_guard(job, *, now, slot_state="", manager_alive=None,
                           driver_pids=()):
    """Why this job's worktree must not be moved, or "" when it may be.

    ``driver_pids`` are pids named for this job by its slot claim, launch
    claim, or suite-gate ticket/owner. Dec 14 2026 Mac: supply released
    jobs 1564/1543's slots as "terminal" while their drivers verified /
    gate-queued, the record went stale past 900s during the full suite,
    and manager_pid only lands in reports at finish -- so every older
    guard read clear and the producer moved both trees mid-verify
    ("working directory does not exist", false tests_failed, no fold).
    A named driver pid that is alive holds the tree whatever the slot
    state or record age says.
    """
    if str(slot_state or "") in {"live", "blocked"}:
        return f"its slot claim reads {slot_state}; its manager may still verify/fold in it"
    alive = manager_alive
    if alive is None:
        from curator_team.store import process_alive
        alive = process_alive
    for raw_pid in driver_pids or ():
        try:
            driver_pid = int(raw_pid or 0)
        except (TypeError, ValueError):
            continue
        if not driver_pid:
            continue
        try:
            if alive(driver_pid):
                return (f"its driver pid {driver_pid} is alive; it may still "
                        "verify/fold in it")
        except Exception:
            return f"its driver pid {driver_pid} could not be proven dead"
    reports = list(getattr(job, "reports", None) or [])
    pid = 0
    for report in reversed(reports):
        if isinstance(report, dict) and report.get("manager_pid"):
            try:
                pid = int(report["manager_pid"])
            except (TypeError, ValueError):
                pid = 0
            break
    if pid:
        alive = manager_alive
        if alive is None:
            from curator_team.store import process_alive
            alive = process_alive
        try:
            if alive(pid):
                return f"its manager pid {pid} is alive; it may still verify/fold in it"
        except Exception:
            return f"its manager pid {pid} could not be proven dead"
    state = str(getattr(job, "state", "") or "")
    if state in {"dispatched", "running"}:
        stamp = str(getattr(job, "updated_at", "") or getattr(job, "created_at", "") or "")
        try:
            moved = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        except ValueError:
            moved = None
        if moved is None or float(now) - moved <= WORKTREE_RELEASE_STALE_SECONDS:
            return (
                f"its record reads {state} and moved inside the "
                f"{int(WORKTREE_RELEASE_STALE_SECONDS)}s stale window"
            )
    return ""


class CuratorOnline:
    """Curator's own cycle: pick up work, manage the build, report the fold."""

    def __init__(
        self,
        settings,
        *,
        tasks=None,
        jobs=None,
        approvals=None,
        audit=None,
        activity=None,
        updater=None,
        gateway=None,
        feed=None,
        ledger=None,
        blockers=None,
        runner=None,
        launcher=None,
        remote=None,
        sync=None,
        # Job 188: the persisted bounded-attempt ledger. The loop never
        # relaunches a task the ledger has terminally blocked.
        attempts=None,
        # Job 199: the shared launch claim. The loop reads it before every
        # dispatch, so a manual launch is never re-dispatched or counted free.
        claims=None,
        # Job 462: the once-per-backoff-window mark for a re-offered
        # blocked_waiting record. Injectable so a test can read exactly what
        # one pass wrote.
        adoptions=None,
        looking=None,
        limbo=None,
        day=None,
        caller=None,
        inbox=None,
        # Job 214: Call Me Back. It is attached by the host that holds the
        # owner's apple.toml (the CLI), so the core loop and its tests need no
        # dialer and no live feed; unwired is reported, never pretended.
        callback=None,
        # Job 246: the cycle journal and the once-only reconciliation memo. Both
        # are injectable, so a test can read exactly what one pass wrote.
        journal=None,
        reconciled=None,
        code_stamp=None,
        # Job 256: the git head this process loaded and the provider for the live
        # batch head. Both are injectable; an unwired loop stays quiet instead of
        # inventing a head or claiming a stale one.
        loaded_head=None,
        live_batch_head=None,
        clock=time.time,
        sleep=time.sleep,
        local_now=None,
        worktree_count=None,
        max_worktrees: int | None = None,
        batch_branch: str = DEFAULT_BATCH_BRANCH,
        batch_worktree=None,
        python: str | None = None,
        team_config=None,
        interval_seconds: int = DEFAULT_INTERVAL_SECONDS,
        dry_run: bool = False,
        schedule_publisher=None,
        # Job 205: the queue hand Curator stages through on his own cycle. It is
        # injected by the host that holds the task queue (the CLI); a loop built
        # without it reports staging unwired instead of pretending it queued.
        queuer=None,
        # Job 251: the merged 241+248 session sweep is opted into by the socket
        # directory, like ``looking``/``remote``. The CLI that owns a live tmux
        # host wires it; a loop built with fakes never reads or kills this
        # machine's sockets. The cadence is injectable for tests and bounded so
        # a loaded host does not open every socket on every cycle.
        session_sweep_socket_dir=None,
        session_sweep_cadence_seconds: int = SESSION_SWEEP_CADENCE_SECONDS,
        # Job 254: the hard bound on the pre-pickup reconciliation phase, the
        # capped continuation, the peer-read allowance and the folded-session
        # drain. All are injectable so a test can set an exact pass shape.
        cycle_budget_seconds: int | None = None,
        reconcile_tasks_per_cycle: int | None = None,
        max_peer_reads_per_cycle: int | None = None,
        session_sweep=None,
        # Job 285: the bounded, incremental session sweep and the bound on a
        # stale strand's wait before it is named terminal. Both injectable so a
        # test can shape one pass exactly (a slow host, three stranded passes).
        session_sweep_step_seconds: int = SESSION_SWEEP_STEP_SECONDS,
        session_sweep_sockets_per_pass: int | None = None,
        stale_strand_max_passes: int | None = None,
    ):
        self.settings = settings
        self.queuer = queuer
        self.cycle_budget_seconds = max(
            0,
            int(
                DEFAULT_CYCLE_BUDGET_SECONDS
                if cycle_budget_seconds is None
                else cycle_budget_seconds
            ),
        )
        self.reconcile_tasks_per_cycle = max(
            1,
            int(
                MAX_RECONCILE_TASKS_PER_CYCLE
                if reconcile_tasks_per_cycle is None
                else reconcile_tasks_per_cycle
            ),
        )
        self.max_peer_reads_per_cycle = max(
            0,
            int(
                MAX_PEER_READS_PER_CYCLE
                if max_peer_reads_per_cycle is None
                else max_peer_reads_per_cycle
            ),
        )
        self.session_sweep = session_sweep
        self.session_sweep_step_seconds = max(1, int(session_sweep_step_seconds))
        self.session_sweep_sockets_per_pass = max(
            1,
            int(
                SESSION_SWEEP_MAX_SOCKETS_PER_PASS
                if session_sweep_sockets_per_pass is None
                else session_sweep_sockets_per_pass
            ),
        )
        self.stale_strand_max_passes = max(
            1,
            int(
                STALE_STRAND_MAX_PASSES
                if stale_strand_max_passes is None
                else stale_strand_max_passes
            ),
        )
        # Job 285: where the next bounded sweep starts, and the verdict cache it
        # reuses for a session whose pane rows did not change.
        self._sweep_socket_cursor = 0
        self._sweep_cache: dict = {}
        self.tasks = tasks
        self.jobs = jobs or JobStore(settings.data_dir / "jobs")
        self.attempts = attempts or AttemptLedger(settings.data_dir / "jobs" / "attempts")
        self.claims = claims or LaunchClaimStore(settings.data_dir / "jobs" / "claims")
        self.adoptions = adoptions or AdoptionLedger(
            settings.data_dir / "jobs" / "adoptions"
        )
        self.approvals = approvals or ApprovalStore(settings.data_dir / "approvals")
        self.audit = audit or AuditLog(settings.data_dir / "audit" / "online.jsonl")
        self.activity = activity or AuditLog(settings.data_dir / "audit" / "activity.jsonl")
        # Job 246: the pass's own journal, flushed on every cycle, and the memo of
        # what was already reconciled once so a converged store stops writing.
        self.journal = journal or CycleJournal(
            settings.data_dir / "online" / DEFAULT_CYCLE_JOURNAL
        )
        self.reconciled = reconciled or ReconciledStore(
            settings.data_dir / "online" / "reconciled.json"
        )
        # One git ancestry probe per branch per pickup (Mac 246), cleared at the
        # top of every pass, never reused after the batch moves.
        self._merged_heads: dict[str, str] | None = None
        # The cycle's own budget window, set by ``_begin_cycle``.
        self._cycle_deadline: float | None = None
        try:
            self._cycle_number = self.journal.last_cycle_number()
        except OSError:
            self._cycle_number = 0
        self._cycle_started = 0.0
        self._cycle_finished = True
        self._cycle_writes = {"settled": 0, "resolved": 0, "already": 0, "deferred": 0}
        self._cycle_decisions: list[dict] = []
        # Job 251: the last merged sweep, so the clear cadence is bounded. A
        # restart sweeps on its first clear, which is the safe direction.
        self.session_sweep_socket_dir = (
            Path(session_sweep_socket_dir)
            if session_sweep_socket_dir is not None
            else None
        )
        self.session_sweep_cadence_seconds = max(0, int(session_sweep_cadence_seconds))
        self._last_session_sweep = 0.0
        # Job 254/251 keep-both: the last sweep's report, so the folded-session
        # drain names respawns from the cadence-bounded sweep the Clear step
        # already ran instead of opening every socket a second time.
        self._last_sweep_outcome: dict = {}
        # Job 254: the hard budget deadline, the truncation names, the pickup
        # phase flag and the bounded peer-read counters, all reset per pass.
        self._hard_deadline = 0.0
        self._cycle_truncated: list[dict] = []
        self._cycle_already_named: list[str] = []
        self._cycle_skips_dropped = 0
        self._in_pickup = False
        self._peer_reads = 0
        self._peer_suppressed = 0
        self._peer_named_once = 0
        # Job 285: this pass's stage durations, reset with the journal.
        self._cycle_stages: list[dict] = []
        # Job 341: this pass's clock plan for the stages before the pickup, the
        # instant the pickup itself is reserved to start by, and the skip counts
        # the journal carries so a launch-0 pass is diagnosed, not inferred.
        self._pickup_plan: dict = {}
        self._pickup_deadline = 0.0
        # Job 438: whether the dispatch decision has run, so the budget check
        # that guards the stages in front of it cannot also refuse the report
        # work behind it; and the instant the report window after it closes.
        self._pickup_ran = False
        self._post_pickup_deadline: float | None = None
        self._cycle_skip_counts: dict = {}
        # Job 405: the queue supply this pass published (fresh dispatchable
        # counted apart from terminal strands) and the tasks moved out of
        # ``approved`` by a terminal strand answer.
        self._cycle_supply: dict = {}
        self._cycle_terminal_tasks: dict[str, str] = {}
        # Job 267: this pass's folds and the done evidence that a fold really
        # freed a slot; both reset with the pass and never survive it.
        self._folds_this_pass: list[dict] = []
        self._done_this_pass: dict[str, dict] = {}
        self.clock = clock
        self.sleep = sleep
        self.local_now = local_now or (lambda: datetime.now())
        self.runner = runner or SubprocessRunner()
        self.dry_run = bool(dry_run)
        # Job 176: the scheduled task list publisher (injectable so a test never
        # reads the machine it happens to run on).
        self.schedule_publisher = schedule_publisher or publish_schedule
        # Job 174: limbo is a real state the loop reads every cycle, not a note.
        self.limbo = limbo or LimboStore(settings.data_dir / "limbo.json")
        # Job 175: clock-in / autopilot. The call channel is injected: with none
        # wired (the Dell core today) the rule records that no call was placed
        # and surfaces it, instead of claiming one.
        self.day = day or DayStore(settings.data_dir / "day.json")
        self.caller = caller
        # Job 182: the live inbox poll. It is injected (the Mac CLI builds it
        # from apple.toml) so the core loop and its tests need no chat.db.
        self.inbox = inbox
        self.callback = callback
        # Job 182: the loop's own code stamp, so a fold on these modules can go
        # live on the next cycle instead of waiting for an unexplained restart.
        self._code_stamp_provider = code_stamp or loop_code_fingerprint
        try:
            self._code_stamp = self._code_stamp_provider()
        except Exception:
            self._code_stamp = ""
        # Job 256: the loaded head is captured once, at load, so a later fold
        # can be compared against it. The age is how long this process has run.
        self._loaded_head_provider = loaded_head
        try:
            self._loaded_head = _text(
                loaded_head() if callable(loaded_head) else loaded_head
            )
        except Exception:
            self._loaded_head = ""
        try:
            self._loaded_at = float(clock())
        except Exception:
            self._loaded_at = 0.0
        if callable(live_batch_head):
            self._batch_head_provider = live_batch_head
        elif batch_worktree is not None:
            self._batch_head_provider = lambda: batch_head(
                self._run, self.batch_worktree, self.batch_branch
            )
        else:
            self._batch_head_provider = None
        # Job 256: "no dispatch in flight" is a counted fact, not an assumption:
        # the launch call and any launch this pass took are both named here.
        self._dispatch_in_flight = 0
        self._cycle_dispatched: list[str] = []
        # Job 416: launches this pickup, by host, so a second dispatch in
        # the same cycle cannot overfill a host whose new worktree/claim
        # is not visible to the slot count yet.
        self._pickup_launched_by_host: dict[str, int] = {}
        self._pickup_baseline_by_host: dict[str, int] = {}
        # Job 465: which tasks and worktree names each host's slot count already
        # covers this cycle, so a live remote marker is never counted twice.
        self._claim_counted_tasks: dict[str, set[str]] = {}
        self._claim_slot_names: dict[str, set[str]] = {}
        self._stale_code: dict = {}
        self._restart_deferral = ""
        # A code-stamp change that the gate refused to re-exec for is kept
        # pending across cycles, so an unsafe moment never loses the restart.
        self._pending_restart = False
        self.batch_branch = batch_branch
        self.batch_worktree = Path(batch_worktree) if batch_worktree is not None else None
        self.interval_seconds = max(MIN_INTERVAL_SECONDS, min(MAX_INTERVAL_SECONDS, int(interval_seconds)))
        if max_worktrees is None:
            limit = max_worktrees_for_host(getattr(settings, "host", "mac") or "mac")
        else:
            limit = int(max_worktrees)
        self.max_worktrees = max(1, limit)
        self._worktree_count = worktree_count
        self.updater = updater or TeamUpdater(
            feed=feed or UpdateFeed(settings.data_dir / "updates" / "feed.jsonl"),
            ledger=ledger or UpdateLedger(settings.data_dir / "updates" / "ledger.json"),
            gateway=gateway,
            audit=self.audit,
            clock=clock,
            local_now=self.local_now,
            dry_run=self.dry_run,
        )
        # The dashboard reads the loop's own heartbeat from this same feed, so
        # the feed has to be reachable whether the updater was injected or built
        # here.
        self.feed = getattr(self.updater, "feed", None) or feed
        self.blockers = blockers or BlockerFlagStore(settings.data_dir / "blockers" / "flags.json")
        self.launcher = launcher
        if self.launcher is None and self.batch_worktree is not None:
            self.launcher = ManagerLauncher(
                python=python or sys.executable,
                batch_branch=batch_branch,
                batch_worktree=self.batch_worktree,
                team_config=Path(team_config) if team_config is not None else None,
                log_dir=settings.data_dir / "logs",
                # Job 284: the loop's own host identity reaches the manager.
                host=str(getattr(settings, "host", "") or "mac").strip().lower(),
            )
        # Job 284: a loop with no launcher says why. Its fold refill then
        # journals a named no-launcher stall instead of a bare refusal.
        self._refill_note = ""
        if self.launcher is None:
            loop_host = str(getattr(settings, "host", "") or "mac").strip().lower()
            self._refill_note = (
                f"the loop on the {loop_host} has no batch worktree, so no refill "
                "launcher could be wired"
            )
        # Job 181: the one Mac loop's helper for the hosts it cannot start a
        # subprocess on. It is opt-in here (the CLI wires the SSH-backed
        # launcher in), so a loop constructed with fakes stays offline and the
        # Mac-local path is unchanged.
        self.remote = remote
        self._remote_cache: dict[tuple[str, str], tuple[dict | None, str]] = {}
        # Job 204: one read-only claims read per remote host per cycle, so a
        # manual build there is visible before its job record is synced.
        self._remote_claims_cache: dict[str, tuple[list | None, str]] = {}
        # Job 224: which counted job worktrees each task's record names, built
        # once per cycle so a claim whose own path is a task-id tree is credited
        # to the ``j-*`` tree its manager is really building in.
        self._claim_worktree_cache: dict[str, set[str]] | None = None
        # Job 183: cross-host task/job state sync. It is opt-in here (the Mac
        # CLI wires it in), so a loop built with fakes stays offline and the
        # local pickup path is unchanged.
        self.sync = sync
        # Job 124: the quiet look around the home that feeds his sighted
        # memory. Injected by the host that has the live feed; an unwired loop
        # says it did not look rather than pretending it did.
        self.looking = looking

    # -- the cycle -----------------------------------------------------------

    def cycle(self) -> dict:
        """One pass: report folded jobs, observe live builds, pick up the next.

        A fold is the trigger to look for the next job, so reports come first,
        then the live builds are observed, then the next approved task is picked
        up. Never raises: a loop that dies on one bad record is not online.
        """
        summary = CycleSummary(at=now_iso())
        # Job 246: the pass is journaled before its first step, so a live reader
        # sees the code stamp and the pass in progress even when a step hangs and
        # the finish record is never reached.
        # Job 252: the begin is best effort too. A surprise here is named on the
        # pass and audited, then the cycle still runs and still writes a finish
        # row naming the error, so a broken begin is never a silent dead cycle.
        try:
            self._begin_cycle(summary)
        except Exception as exc:
            detail = f"the cycle could not journal its begin: {type(exc).__name__}: {exc}"
            summary.error = "; ".join(filter(None, [summary.error, detail]))
            self._audit("cycle_journal_failed", phase="begin", error=detail[:600])
        try:
            self._cycle_body(summary)
        except Exception as exc:  # the journal must close, even on a surprise
            detail = f"the cycle failed: {type(exc).__name__}: {exc}"
            summary.error = "; ".join(filter(None, [summary.error, detail]))
            self._audit("cycle_failed", error=detail[:600])
        finally:
            if not self._cycle_finished:
                self._journal_finish(summary)
        return summary.to_dict()

    def _cycle_body(self, summary: CycleSummary) -> None:
        """The steps of one pass; each step reports its own failure."""
        # One remote read per host/task per cycle, so observe and pickup see the
        # same fact instead of opening the same SSH session twice. The remote
        # claims are read once per host for the same reason.
        self._remote_cache = {}
        self._remote_claims_cache = {}
        self._claim_counted_tasks = {}
        self._claim_slot_names = {}
        self._claim_worktree_cache = None
        self._host_selection_cache = {}
        self._ancestor_cache = {}
        self._live_cache = {}
        self._builder_cache = {}
        # Read limbo once per cycle: it gates launches, never the scheduled
        # steps below. A broken state file holds launches (see LimboStore).
        limbo = self._limbo_state()
        summary.limbo = limbo.to_dict()
        pickup_done = False
        # clock_inbox comes before day_rule: a text he sent this cycle stops this
        # cycle's no-show call instead of arriving one cycle too late.
        for step in (
            "clock_inbox",
            "day_rule",
            # Job 453 pickup-first: fold/done free slots, then producer +
            # pickup launch decision, THEN sync reconciliation.
            # Cycles 324-326 spent sync ~21s + candidates ~31s before
            # stage_next/pickup, so launch landed at ~66s and the cycle ran
            # 116-155s vs the 60s budget. Pickup gates (claims, remote
            # markers, landed branch, terminal ledger, sync freshness from
            # the previous cycle) still guard every dispatch; sync and
            # sync refreshes truth for the next cycle and can no longer
            # starve this cycle's launch.
            "done",
            # Converge + candidates before pickup: landed/folded work must
            # be resolved, never relaunched (job 206). Their git probes are
            # batched (job 453), so this no longer costs ~31s. Sync, the
            # other ~21s pre-pickup stage, moves after the launch decision;
            # the pickup sync gate reads the previous cycle's freshness.
            "drain_folded_sessions",
            "converge_fold_skips",
            "candidates",
            "stage_next",
            "pickup",
            # Job 453: report_folds scanned 379/700 records in 45s ahead of
            # pickup (cycle 329) and starved candidates/converge. Fold
            # reports are notifications, not launch gates: after pickup,
            # newest first, step-local 10s cap in report_folds itself.
            # It stays ahead of refill_after_fold so a fold reported this
            # pass still triggers the same-pass slot refill (job 267).
            "report_folds",
            "refill_after_fold",
            "sync_state",
            "backfill",
            "observe",
            "candidates_post_fold",
            "call_back",
            "flag_blockers",
            "notify_approvals",
            "clear",
            "look_around",
        ):
            # Job 285: time every step, so the cycle journal can quote where the
            # interval went instead of leaving a 300s sweep to be inferred.
            started = float(self.clock())
            if step in OPTIONAL_STEPS and self._over_budget():
                # Job 253 (Mac 246 keep-both): a named skip, not silence. The
                # cycle still reaches the pickup and ends with a heartbeat and
                # a journal line.
                reason = (
                    f"the earlier passes used {self._cycle_elapsed():.0f}s of the "
                    f"{self.interval_seconds}s interval budget, so '{step}' was "
                    "skipped this pass to leave room for the pickup decision"
                )
                summary.skips.append(
                    {"step": step, "reason": reason, "at": now_iso()}
                )
                self._activity("cycle_step_skipped", step=step, reason=reason)
                self._record_stage(step, started, skipped=True, reason=reason)
                continue
            elif step in POST_PICKUP_STEPS:
                # Job 438: report work keeps its own window after the pickup. A
                # step that cannot start inside it is named, journaled and
                # taken next pass; the dispatch decision it runs behind is
                # already made, so the launch count is never starved.
                deferred = self._post_pickup_bound()
                if deferred:
                    self._mark_truncated(step, deferred)
                    summary.skips.append(
                        {"step": step, "reason": deferred, "at": now_iso()}
                    )
                    self._activity("cycle_step_deferred", step=step, reason=deferred)
                    self._record_stage(step, started, truncated=True, reason=deferred)
                    continue
            # Job 254: a spent budget stops the reconciliation work ahead of
            # the pickup, names every step it skipped, and never skips the
            # pickup or stage_next. That is the whole point of the bound: a
            # filled slot with queued work must still dispatch this pass.
            if (
                step in BUDGETED_STEPS
                and step not in {"sync_state", "report_folds", "observe"}
                and not pickup_done
                and not self._in_pickup
                # Job 438: the pre-pickup budget bounds the stages in front of
                # the dispatch decision only. The report work behind it has its
                # own window, so a spent pre-pickup budget cannot silence it.
                and not self._pickup_ran
                and self._budget_spent()
            ):
                truncated_reason = (
                    f"the {self.cycle_budget_seconds}s cycle budget was spent before "
                    "this step; it is named here and taken next pass, and the "
                    "pickup below still runs"
                )
                self._mark_truncated(step, truncated_reason)
                self._record_stage(
                    step, started, truncated=True, reason=truncated_reason
                )
                continue
            try:
                if step == "stage_next":
                    launched = len(
                        [
                            pick
                            for pick in summary.picks
                            if pick.get("action") in {"launch", "would_launch"}
                        ]
                    )
                    outcome = self.stage_next(launched=launched)
                elif step == "flag_blockers":
                    # Job 712: the step calls the real implementation or names
                    # the missing capability UNKNOWN with source and age.
                    outcome = flag_blockers_step(self, now=self.clock())
                else:
                    outcome = getattr(self, step)()
            except Exception as exc:  # each step reports, the cycle survives
                detail = f"{step} failed: {type(exc).__name__}: {exc}"
                summary.error = "; ".join(filter(None, [summary.error, detail]))
                self._audit("cycle_step_failed", step=step, error=detail[:600])
                if step == "pickup":
                    self._pickup_ran = True
                self._record_stage(step, started, reason=detail)
                continue
            if step == "pickup":
                # Job 438+453: dispatch decision has run; report
                # window open, pre-pickup budget no longer applies.
                self._pickup_ran = True
                pickup_done = True
            if step == "pickup":
                summary.picks = outcome
                # Job 405: the two supply counts travel on the pass.
                summary.supply = dict(self._cycle_supply)
            elif step == "stage_next":
                summary.staged = outcome if isinstance(outcome, dict) else {}
            elif step == "observe":
                summary.observed = [item["observation"] for item in outcome]
                summary.surfaced = [item["surface"] for item in outcome if item.get("surface")]
            elif step == "done":
                summary.done = outcome
            elif step == "refill_after_fold":
                summary.fold_refill = outcome if isinstance(outcome, dict) else {}
                if summary.fold_refill.get("decision") in {"stalled", "launch_failed"}:
                    summary.skips.append(
                        {
                            "task_id": summary.fold_refill.get("task_id") or "",
                            "name": summary.fold_refill.get("name") or "fold refill",
                            "code": summary.fold_refill.get("stall") or "fold-refill",
                            "reason": summary.fold_refill.get("reason") or "",
                            "at": summary.fold_refill.get("at") or summary.at,
                        }
                    )
            elif step == "call_back":
                summary.callback = outcome if isinstance(outcome, dict) else {}
            elif step == "clear":
                summary.cleared = outcome
            elif step == "drain_folded_sessions":
                summary.sessions = outcome if isinstance(outcome, dict) else {}
            elif step == "converge_fold_skips":
                summary.reconciliation = outcome if isinstance(outcome, dict) else {}
            elif step == "candidates":
                summary.candidates = outcome if isinstance(outcome, dict) else {}
            elif step == "candidates_post_fold":
                summary.candidates_post_fold = (
                    outcome if isinstance(outcome, dict) else {}
                )
            elif step == "day_rule":
                summary.day = outcome
            elif step == "clock_inbox":
                summary.inbox = outcome
            elif step == "flag_blockers":
                summary.blockers = outcome
            elif step == "notify_approvals":
                summary.approvals = outcome if isinstance(outcome, dict) else {}
            elif step == "sync_state":
                summary.sync = outcome if isinstance(outcome, dict) else {}
            elif step == "look_around":
                summary.looking = outcome if isinstance(outcome, dict) else {}
            elif step == "backfill":
                summary.named = list(outcome or [])
            else:
                summary.reported = outcome
            self._record_stage(step, started, outcome=_stage_outcome(outcome))
        # Job 253 (Mac 246 keep-both): the named skips the pickup made travel
        # on the cycle's own record, so "zero dispatch" is readable as a reason
        # rather than as silence.
        for pick in summary.picks:
            if str(pick.get("action")) not in {"skip", "launch_failed"}:
                continue
            if len(summary.skips) >= MAX_NAMED_SKIPS:
                break
            summary.skips.append(
                {
                    "task_id": pick.get("task_id") or "",
                    "name": pick.get("name") or "",
                    "code": pick.get("skip") or pick.get("action") or "",
                    "reason": pick.get("reason") or "",
                    "at": pick.get("at") or summary.at,
                }
            )
        # Job 256: compare the loaded git head with the live batch head before
        # the pass closes, so the finish row names both heads and the age. The
        # decision is made with every step done; the CLI re-execs only when the
        # gate proves the loop idle between cycles.
        self._stale_code = self.stale_code_decision()
        summary.stale_code = dict(self._stale_code)
        if summary.stale_code.get("stale"):
            self._audit(
                STALE_CODE,
                loaded_head=summary.stale_code.get("loaded_head"),
                batch_head=summary.stale_code.get("batch_head"),
                age_seconds=summary.stale_code.get("age_seconds"),
                action=summary.stale_code.get("action"),
                reason=summary.stale_code.get("reason"),
            )
            self._activity(
                STALE_CODE,
                loaded_head=summary.stale_code.get("loaded_head"),
                batch_head=summary.stale_code.get("batch_head"),
                age_seconds=summary.stale_code.get("age_seconds"),
                action=summary.stale_code.get("action"),
                reason=summary.stale_code.get("reason"),
            )
            if summary.stale_code.get("action") == STALE_CODE_DEFER:
                self._audit(
                    STALE_CODE_DEFERRED,
                    loaded_head=summary.stale_code.get("loaded_head"),
                    batch_head=summary.stale_code.get("batch_head"),
                    reason=summary.stale_code.get("reason"),
                )
        summary.duration_seconds = round(
            max(
                0.0,
                float(self.clock()) - float(self._cycle_started or self.clock()),
            ),
            3,
        )
        # Job 254: the budget's own record travels with the pass, so a journal
        # can be quoted for the truncation it named and the peer reads it kept.
        summary.truncated = list(self._cycle_truncated)
        # Job 285: the stage durations travel with the pass and its journal.
        summary.stages = list(self._cycle_stages)
        summary.peer = {
            "reads": self._peer_reads,
            "suppressed": self._peer_suppressed,
            "named_once": self._peer_named_once,
            "limit": self.max_peer_reads_per_cycle,
        }
        # Job 246: close the journal before the heartbeat, so the heartbeat and
        # the audit summary both carry the finished pass's journal entry.
        self._journal_finish(summary)
        # One heartbeat per pass. Everything else in activity.jsonl is written by
        # a live build, so an idle loop wrote nothing at all: a loaded service and
        # a dead one looked the same on disk, which is how "no activity.jsonl"
        # could mean either. The heartbeat is what makes the service observable.
        self._activity(
            "cycle",
            launches=len([pick for pick in summary.picks if pick.get("action") == "launch"]),
            observed=len(summary.observed),
            reported=len(summary.reported),
            surfaced=len(summary.surfaced),
            cleared=(summary.cleared or {}).get("cleared", 0),
            done=len(summary.done),
            mismatches=(summary.cleared or {}).get("mismatches", 0),
            reconciled=(summary.candidates or {}).get("cleared", 0),
            candidates_offered=len((summary.candidates or {}).get("offered") or []),
            reconciled_post_fold=(summary.candidates_post_fold or {}).get("cleared", 0),
            limbo=limbo.active,
            limbo_since=limbo.entered_at,
            day_mode=(summary.day or {}).get("mode", ""),
            clocked_in=(summary.day or {}).get("clocked_in", False),
            staged=(summary.staged or {}).get("outcome", ""),
            callback=(summary.callback or {}).get("outcome", ""),
            callback_calls=len((summary.callback or {}).get("called") or []),
            callback_notified=len((summary.callback or {}).get("notified") or []),
            staged_job=(summary.staged or {}).get("job_number", 0),
            inbox_outcome=(summary.inbox or {}).get("outcome", ""),
            inbox_seen=int((summary.inbox or {}).get("seen") or 0),
            approvals_notified=len((summary.approvals or {}).get("notified") or []),
            approvals_outcome=(summary.approvals or {}).get("outcome", ""),
            # Job 228: the heartbeat names the code this process loaded, so the
            # live read can prove (or refuse to prove) that a fold is running.
            code_stamp=self._code_stamp,
            # Job 256: the loaded head against the live batch head, named on
            # every heartbeat so a stale-loaded loop is visible in the audit.
            stale_code=(summary.stale_code or {}).get("code", ""),
            stale_loaded_head=(summary.stale_code or {}).get("loaded_head", ""),
            stale_batch_head=(summary.stale_code or {}).get("batch_head", ""),
            # Job 246: the heartbeat names the journaled pass it belongs to.
            cycle=self._cycle_number,
            journal_phase=(summary.journal or {}).get("phase", ""),
            # Job 254: the budget and what it kept out, so a live reader can
            # quote the truncation instead of inferring silence.
            budget_seconds=self.cycle_budget_seconds,
            truncated=[item.get("step") for item in (summary.truncated or [])],
            peer_reads=(summary.peer or {}).get("reads", 0),
            peer_suppressed=(summary.peer or {}).get("suppressed", 0),
            sessions_drained=len((summary.sessions or {}).get("stopped") or []),
            sessions_respawned=len((summary.sessions or {}).get("respawned") or []),
            error=summary.error,
        )
        summary.health = self._publish_health()
        # Job 176: the scheduled task list rides the same app feed, so the app's
        # list is live state on every pass and its ages are read at read time.
        self._publish_schedule()
        self._audit("cycle", summary=summary.to_dict())

    def run_forever(self, *, iterations: int | None = None) -> int:
        """Run the cycle on Curator's own schedule until stopped or bounded.

        Job 246: the wait is the rest of the interval measured from the pass's
        START, not a full interval added after it ended. A pass that takes a
        third of the interval used to push every later decision out (the 06:52
        restart made no completed cycle by 06:59); now a decision lands on every
        interval and a slow pass never compounds its own delay.
        """
        cycles = 0
        while iterations is None or cycles < iterations:
            started = float(self.clock())
            cycles += 1
            self.cycle()
            if iterations is not None and cycles >= iterations:
                break
            elapsed = max(0.0, float(self.clock()) - started)
            self.sleep(max(0.0, self.interval_seconds - elapsed))
        return cycles

    # -- § the cycle journal (job 246) ----------------------------------------

    def _begin_cycle(self, summary: CycleSummary) -> None:
        """Journal the pass before its first step, so it is live-readable."""
        self._cycle_number += 1
        self._cycle_started = float(self.clock())
        self._cycle_finished = False
        self._cycle_writes = {"settled": 0, "resolved": 0, "already": 0, "deferred": 0}
        self._cycle_decisions = []
        # Job 285: no stage duration survives a pass.
        self._cycle_stages = []
        # Job 256: no dispatch or stale-code decision survives a pass.
        self._cycle_dispatched = []
        self._stale_code = {}
        self._restart_deferral = ""
        # Job 253 (Mac 246 keep-both): the interval budget and the per-pass
        # branch memo, both reset with the journal so no answer survives a pass.
        self._merged_heads = {}
        self._cycle_deadline = float(self.clock()) + self._cycle_budget()
        summary.code_stamp = self._code_stamp
        # Job 254: the budget deadline is measured from the pass's own start, so
        # a slow pass cannot borrow time from the interval the next decision is
        # due in. The truncation and peer counters reset with it.
        self._hard_deadline = self._cycle_started + float(self.cycle_budget_seconds)
        self._cycle_truncated = []
        self._cycle_already_named = []
        self._cycle_skips_dropped = 0
        self._in_pickup = False
        self._peer_reads = 0
        self._peer_suppressed = 0
        self._peer_named_once = 0
        self._cycle_skip_counts = {}
        # Job 405: no supply reading and no terminal answer survives a pass.
        self._cycle_supply = {}
        self._cycle_terminal_tasks = {}
        # Job 341: the sync and the clear may not spend the pickup's reserve. The
        # plan is measured from the pass's own start, like the job 254 budget, so
        # a pass that reads 600s can no longer be one whose dispatch decision was
        # three minutes late.
        self._pickup_plan = pre_pickup_plan(
            self.interval_seconds, self.cycle_budget_seconds
        )
        self._pickup_deadline = self._cycle_started + float(
            self._pickup_plan.get("pickup_deadline_seconds") or 0.0
        )
        # Job 438: the dispatch decision has not run yet this pass, and the
        # report window after it opens at the pickup's own deadline plus its cap.
        self._pickup_ran = False
        window = self._pickup_plan.get("post_pickup_deadline_seconds")
        self._post_pickup_deadline = (
            None if window is None else self._cycle_started + float(window)
        )
        # Job 267: no fold or done evidence survives a pass.
        self._folds_this_pass = []
        self._done_this_pass = {}
        try:
            self.journal.begin(
                cycle=self._cycle_number,
                at=summary.at,
                code_stamp=self._code_stamp,
                interval_seconds=self.interval_seconds,
                budget_seconds=self.cycle_budget_seconds,
                host=str(getattr(self.settings, "host", "") or ""),
                pid=os.getpid(),
            )
        except OSError as exc:
            self._audit("cycle_journal_failed", phase="begin", error=str(exc)[:300])

    def _journal_finish(self, summary: CycleSummary) -> None:
        """Close this pass in the journal; runs even after a step that raised."""
        if self._cycle_finished:
            return
        self._cycle_finished = True
        finished = float(self.clock())
        elapsed = max(0.0, finished - float(self._cycle_started or finished))
        next_at = finished + max(0.0, self.interval_seconds - elapsed)
        try:
            record = self.journal.finish(
                cycle=self._cycle_number,
                began_at=summary.at,
                at=_iso(datetime.fromtimestamp(finished, timezone.utc)),
                duration_seconds=elapsed,
                next_cycle_at=_iso(datetime.fromtimestamp(next_at, timezone.utc)),
                code_stamp=self._code_stamp,
                interval_seconds=self.interval_seconds,
                host=str(getattr(self.settings, "host", "") or ""),
                launches=self._cycle_launches(summary),
                skips=self._cycle_skips(summary)
                + [dict(row) for row in summary.skips if row.get("step")],
                already_named=list(self._cycle_already_named),
                truncated=list(self._cycle_truncated),
                reconciliation=dict(self._cycle_writes),
                budget_seconds=self.cycle_budget_seconds,
                skips_truncated=int(self._cycle_skips_dropped),
                skip_counts=dict(self._cycle_skip_counts),
                # Job 405: the supply reading is separate from the skip counts.
                supply=dict(self._cycle_supply),
                stages=list(summary.stages),
                stale_code=dict(summary.stale_code or {}),
                error=summary.error,
                pid=os.getpid(),
            )
        except Exception as exc:  # the finish row must never escape the finally
            self._audit("cycle_journal_failed", phase="finish", error=str(exc)[:300])
            summary.journal = {"phase": "unwritten", "reason": str(exc)[:300]}
            return
        summary.journal = {
            name: record.get(name)
            for name in (
                "phase",
                "cycle",
                "at",
                "began_at",
                "duration_seconds",
                "next_cycle_at",
                "code_stamp",
                "interval_seconds",
                "launches",
                "skips",
                "skips_truncated",
                "fold_skips",
                "already_named",
                "already_named_count",
                "truncated",
                "truncated_count",
                "budget_seconds",
                "budget_exhausted",
                "skip_counts",
                "supply",
                "stages",
                "stage_seconds",
                "reconciliation",
                "stale_code",
                "error",
            )
        }

    def _cycle_launches(self, summary: CycleSummary) -> list[dict]:
        """The named launches this pass took, as the journal carries them."""
        return [
            {
                "task_id": _text(pick.get("task_id")),
                "name": _text(pick.get("name")),
                # Job 262: the journal's launch row is the dispatch record:
                # task, branch, host and the named slot it took.
                "branch": _text(pick.get("branch")),
                "host": _text(pick.get("host")),
                "slot": _text(pick.get("slot")),
                "action": _text(pick.get("action")),
                "reason": _compact(pick.get("reason"), 300),
            }
            for pick in summary.picks
            if _text(pick.get("action")) in {"launch", "would_launch"}
        ]

    def _cycle_skips(self, summary: CycleSummary) -> list[dict]:
        """Every non-launch decision by name, with its code and its reason.

        A cycle whose queue is empty still made a decision (the idle line the
        pickup recorded), so the journal names that too: an empty skip list must
        mean "no decision was written", never "nothing happened".

        Job 254: a folded/terminal task is named ONCE EVER, not re-reported every
        pass. The journal key is persisted (``journal_named:<task>:<code>``), so
        a restart does not restart the dump either. The suppressed names travel
        as ``already_named`` so the pass still says it read them and chose the
        same answer; the pickup itself still skips the task every cycle. The
        named list is capped, with the remainder counted, so one pass with a
        large legacy store still writes a readable line.
        """
        rows: list[tuple[str, dict]] = []
        already: list[str] = []
        decisions = self._cycle_decisions or list(summary.picks)
        for pick in decisions:
            action = _text(pick.get("action"))
            if action in {"launch", "would_launch"}:
                continue
            # Job 341: the gate a skip stopped at is named by its code whether
            # the decision wrote ``skip`` or ``code``, so the counts by code are
            # complete. A row with neither falls back to its action.
            code = _text(pick.get("skip")) or _text(pick.get("code"))
            task_id = _text(pick.get("task_id"))
            key = ""
            if code in SKIP_CODES and task_id:
                key = f"journal_named:{task_id}:{code}"
                try:
                    named_before = bool(self.reconciled.seen(key))
                except OSError:
                    named_before = False
                if named_before:
                    already.append(task_id)
                    continue
            rows.append(
                (
                    key,
                    {
                        "task_id": task_id,
                        "name": _text(pick.get("name")),
                        "branch": _text(pick.get("branch")),
                        "action": action,
                        "code": code,
                        "host": _text(pick.get("host")),
                        "reason": _compact(pick.get("reason"), 300),
                    },
                )
            )
        # Only a name that actually lands in the journal is remembered as named.
        # A row the cap drops must be named on the next pass, never marked seen
        # and silently lost.
        kept = rows[:MAX_JOURNAL_SKIPS]
        for key, row in kept:
            if not key:
                continue
            try:
                self.reconciled.remember(
                    key, task=row["task_id"], code=row["code"]
                )
            except OSError as exc:
                self._audit(
                    "journal_name_failed", task=row["task_id"], error=str(exc)[:300]
                )
        self._cycle_already_named = already
        self._cycle_skips_dropped = max(0, len(rows) - len(kept))
        # Job 341: the counts by code travel with the pass, so a launch-0 journal
        # row can be read as "sync x16" instead of sixteen prose lines. The skips
        # named on an earlier pass are counted too: they are the same decision.
        # Job 452: count every non-launch decision (named + already-named +
        # cap-dropped), so sum(skip_counts) == skip_count and the buckets
        # reconcile instead of 40 named vs 68 counted vs 65 dropped.
        self._cycle_skip_counts = cycle_skip_counts(
            [
                {
                    "task_id": _text(pick.get("task_id")),
                    "code": _text(pick.get("skip")) or _text(pick.get("code")),
                    "action": _text(pick.get("action")),
                }
                for pick in decisions
                if _text(pick.get("action")) not in {"launch", "would_launch"}
            ]
        )
        return [row for _key, row in kept]

    def last_cycle_journal(self) -> dict:
        """Job 246: read this loop's newest journaled pass, complete or not."""
        return read_cycle_journal(
            self.journal.path, now=self.clock(), interval_seconds=self.interval_seconds
        )

    # -- § the interval budget and the strand mark (job 253, Mac 246 keep-both) --

    def _cycle_budget(self) -> float:
        """How far into one interval the pre-pickup passes may run."""
        interval = max(1.0, float(self.interval_seconds))
        budget = interval - CYCLE_PICKUP_RESERVE_SECONDS
        if budget < interval * 0.5:
            budget = interval * CYCLE_BUDGET_SHARE
        return max(1.0, budget)

    def _cycle_elapsed(self) -> float:
        if self._cycle_deadline is None:
            return 0.0
        return max(0.0, self.clock() - (self._cycle_deadline - self._cycle_budget()))

    def _over_budget(self) -> bool:
        if self._cycle_deadline is None:
            return False
        return self.clock() >= self._cycle_deadline
    # -- § the per-cycle budget (job 254) ------------------------------------

    def _budget_spent(self) -> bool:
        """True once this pass has used its pre-pickup reconciliation budget.

        A budget of zero is a deliberately spent budget: a test (or an operator
        bound) can prove the pickup still runs and the journal still closes. It
        reads the loop's own clock, so a fake clock drives it exactly.
        """
        if not self._hard_deadline or self._cycle_finished:
            # No pass is in flight (a caller using the step directly, or a
            # finished pass): the budget bounds a pass, not a method call.
            return False
        if self.cycle_budget_seconds <= 0:
            return True
        # Job 341: the reserve is the pickup's, so a pre-pickup step is refused
        # while there is still room for the dispatch decision rather than at the
        # last instant before it. The stages before the pickup can therefore
        # never spend it.
        deadline = float(self._hard_deadline or 0.0) - float(
            self._pickup_plan.get("pickup_reserve_seconds") or 0.0
        )
        return float(self.clock()) >= deadline

    def _step_deadline(self, step: str) -> float | None:
        """Job 341: the instant ``step`` must stop, from this pass's own plan.

        Only the stages before the pickup have a plan deadline; every other step
        returns ``None`` and keeps its own rules. A finished pass, or a caller
        using a step directly, is never bounded.
        """
        if self._cycle_finished or not self._pickup_plan:
            return None
        # Job 453 pickup-first: sync/clear run after the launch decision,
        # so their cap is measured from when they start, not from a
        # pre-pickup plan offset that has already passed.
        if any(row.get("step") == "pickup" for row in self._cycle_stages):
            caps = {"sync_state": 20, "clear": 10}
            if step in caps:
                return float(self.clock()) + caps[step]
            return None
        offset = stage_deadlines(self._pickup_plan).get(step)
        if offset is None:
            # Job 438: the per-stage caps and the report window. A step with no
            # cap anywhere keeps its own rules.
            offset = stage_cap_deadlines(self._pickup_plan).get(step)
        if offset is None:
            return None
        return float(self._cycle_started or self.clock()) + float(offset)

    def _stage_bound(self, step: str) -> str:
        """Job 438: the named reason ``step`` must stop now, or ``""``.

        Cycles 288/289 read the candidates pass at 24s and the pickup at 75s of a
        60s budget. Each pre-pickup stage now has its own cap from the pass's
        plan, and a stage that reaches it keeps what it did, names what it did
        not reach and is taken next pass. The pickup keeps its reserve.
        """
        if self._cycle_finished or self._in_pickup:
            return ""
        deadline = self._step_deadline(step)
        if deadline is None:
            return ""
        if float(self.clock()) < float(deadline):
            return ""
        offset = float(deadline) - float(self._cycle_started or 0.0)
        return (
            f"'{step}' reached its {offset:.0f}s cap for this pass; what it "
            "reached is kept and the rest is taken next pass, so the pickup "
            "still runs inside the budget (job 438)"
        )

    def _post_pickup_bound(self) -> str:
        """Job 438: the named reason a report step must not start, if any.

        Report work runs after the dispatch decision. It is deferred by name
        when its own window closes, never silently: the journal carries the step
        and the reason, and the launches the pickup took are untouched.
        """
        if self._cycle_finished:
            return ""
        if self.cycle_budget_seconds <= 0:
            return (
                f"the {self.cycle_budget_seconds}s pass budget is spent by "
                "definition, so this report step is deferred by name and taken "
                "next pass; the pickup already ran (job 438)"
            )
        deadline = self._post_pickup_deadline
        if deadline is None:
            return ""
        if float(self.clock()) < float(deadline):
            return ""
        offset = float(deadline) - float(self._cycle_started or 0.0)
        return (
            f"the {offset:.0f}s report window after the pickup is closed, so "
            "this report step is deferred by name and taken next pass; the "
            "pickup's launches are not affected (job 438)"
        )

    def launch_proof(self, record: dict | None = None) -> dict:
        """Job 341: why the newest (or the given) pass launched what it did.

        Read-only: it quotes the journal row this loop already wrote, with the
        skip counts and the stage that spent the interval. Nothing is launched.
        """
        if record is None:
            read = self.last_cycle_journal()
            record = read if read.get("phase") == "complete" else {}
        return diagnose_launch_cycle(record or {})

    def _record_stage(
        self,
        step: str,
        started: float,
        *,
        skipped: bool = False,
        truncated: bool = False,
        reason: str = "",
        outcome: str = "",
    ) -> None:
        """Job 285: one stage's start offset and duration, for the journal.

        The 16:18 wound read ``begin`` then nothing until a change ~340s later;
        nothing named the sweep as the stage that ate the interval. Each entry
        carries the start offset from the pass's own start and the seconds it
        took, so a reader can compute both the stage time and the gap after it.
        """
        now = float(self.clock())
        began = float(self._cycle_started or started)
        self._cycle_stages.append(
            {
                "step": step,
                "started_at": _iso(datetime.fromtimestamp(started, timezone.utc)),
                "offset_seconds": round(max(0.0, started - began), 3),
                "seconds": round(max(0.0, now - started), 3),
                "skipped": bool(skipped),
                "truncated": bool(truncated),
                "outcome": _text(outcome),
                "reason": _compact(reason, 300),
            }
        )

    def _mark_truncated(self, step: str, reason: str) -> None:
        """Name one step the budget kept out of this pass, once per step."""
        if any(item.get("step") == step for item in self._cycle_truncated):
            return
        entry = {"step": step, "reason": _compact(reason, 300)}
        self._cycle_truncated.append(entry)
        self._audit("cycle_truncated", step=step, reason=entry["reason"])

    def _peer_read_allowed(self) -> tuple[bool, str]:
        """``(allowed, reason)`` for the next peer read outside the pickup.

        The pickup has its own refreshed allowance, so a bounded observation
        phase can never leave the dispatch blind; old terminal markers are read
        once ever (see ``_observe_remote``) rather than polled every cycle.
        """
        if self._in_pickup or getattr(self, "_in_producer", False):
            return True, ""
        if self._budget_spent():
            return (
                False,
                f"the {self.cycle_budget_seconds}s cycle budget was spent before "
                "this peer read; it is named and taken next pass",
            )
        if self._peer_reads >= self.max_peer_reads_per_cycle:
            return (
                False,
                f"this pass is bounded to {self.max_peer_reads_per_cycle} peer "
                "read(s) before the pickup; this one is taken next pass",
            )
        return True, ""

    # -- § folded sessions drained, once named (job 254) ---------------------

    def drain_folded_sessions(self) -> dict:
        """Name and drain a folded job's respawned session, once named.

        Job 248 built the folded-record drain and job 251 put the merged sweep on
        the loop's Clear step behind a 900s cadence, so one pass never opens every
        tmux socket. This step runs after Clear and reuses that report: a session
        this loop already drained and that a supervisor recreated (the deb26
        class) is named ``respawned`` with its source and drained again; nothing
        is ever recreated here. An injected ``session_sweep`` (a test, or a host
        with its own sweep) is honoured directly.
        """
        report: dict = {
            "at": now_iso(),
            "outcome": "idle",
            "reason": "",
            "stopped": [],
            "respawned": [],
            "skipped": [],
            "failed": [],
            "summary": "",
        }

        def value(entry, name: str) -> str:
            if isinstance(entry, dict):
                return _text(entry.get(name))
            return _text(getattr(entry, name, ""))

        def row(entry) -> dict:
            return {
                "session": value(entry, "session"),
                "job_id": value(entry, "job_id"),
                "source": value(entry, "source"),
                "age": value(entry, "age"),
                "reason": value(entry, "reason"),
            }

        rows: list[tuple[dict, bool]] = []
        sweeper = self.session_sweep
        if sweeper is not None:
            jobs_dir = getattr(self.jobs, "directory", None)
            try:
                from curator_team.clearing import tmux_socket_dir

                socket_dir = tmux_socket_dir()
            except Exception as exc:
                report.update(
                    outcome="unreadable",
                    reason=f"the tmux socket directory could not be read: {exc}"[:300],
                )
                return report
            try:
                swept = sweeper(
                    run=self._run,
                    jobs=self.jobs,
                    jobs_dir=jobs_dir,
                    socket_dir=socket_dir,
                    now=self.clock(),
                    dry_run=self.dry_run,
                )
            except Exception as exc:  # a broken sweep never takes the cycle down
                detail = f"{type(exc).__name__}: {exc}"[:300]
                self._audit("session_sweep_failed", error=detail)
                report.update(outcome="failed", reason=detail)
                return report
            report["summary"] = str(getattr(swept, "summary", lambda: "")() or "")
            for entry in getattr(swept, "stopped", ()) or ():
                rows.append((row(entry), False))
            for entry in getattr(swept, "would_stop", ()) or ():
                rows.append((row(entry), True))
            report["skipped"] = [
                value(entry, "session")
                for entry in (getattr(swept, "skipped", ()) or ())
            ]
            report["failed"] = [
                value(entry, "session")
                for entry in (getattr(swept, "failed", ()) or ())
            ]
        else:
            last = getattr(self, "_last_sweep_outcome", None) or {}
            report["at"] = _text(last.get("at")) or now_iso()
            if not last.get("ran"):
                report["outcome"] = _text(last.get("outcome")) or "unwired"
                report["reason"] = _text(last.get("reason")) or (
                    "no session sweep ran this pass, so there is nothing to drain"
                )
                return report
            report["summary"] = _text(last.get("summary"))
            for entry in last.get("entries") or []:
                action = _text(entry.get("action"))
                if action == "stopped":
                    rows.append((row(entry), False))
                elif action == "would_stop":
                    rows.append((row(entry), True))
                elif action == "skipped":
                    report["skipped"].append(_text(entry.get("session")))
                elif action == "failed":
                    report["failed"].append(_text(entry.get("session")))
        for data, would_stop in rows:
            if would_stop:
                data["would_stop"] = True
                report["stopped"].append(data)
                continue
            name = data["session"]
            key = f"swept:{name}"
            try:
                seen = bool(self.reconciled.seen(key))
            except OSError:
                seen = False
            report["stopped"].append(data)
            if seen:
                # The deb26 class: a supervisor recreated a session this loop
                # already drained. It is named and drained again, never ignored.
                report["respawned"].append(data)
                self._audit(
                    "session_respawned_drained",
                    session=name,
                    job=data["job_id"],
                    source=data["source"],
                )
                self._activity(
                    "session_respawned_drained", session=name, job=data["job_id"]
                )
            if not self.dry_run:
                try:
                    self.reconciled.remember(key, session=name, job=data["job_id"])
                except OSError as exc:
                    self._audit(
                        "session_sweep_note_failed",
                        session=name,
                        error=str(exc)[:300],
                    )
        if any(not would_stop for _data, would_stop in rows):
            report["outcome"] = "drained"
        elif any(would_stop for _data, would_stop in rows):
            report["outcome"] = "would_drain"
        if report["respawned"] or report["stopped"]:
            self._activity(
                "folded_sessions_drained",
                stopped=[
                    row_data["session"]
                    for row_data in report["stopped"]
                    if not row_data.get("would_stop")
                ],
                respawned=[row_data["session"] for row_data in report["respawned"]],
                outcome=report["outcome"],
            )
        return report

    # -- § look around the home (job 124) --------------------------------------

    def look_around(self) -> dict:
        """Look at the home's desktops and remember what was seen.

        It is quiet background work: no window is opened, no notification is
        sent, no pointer moves and nothing leaves the device. The memory of
        looking is injected, because only the host with the live feed can look;
        a loop built without it records that it did not look rather than
        claiming a sighting it never made.
        """
        memory = self.looking
        at = now_iso()
        if memory is None:
            return {
                "at": at,
                "outcome": "unwired",
                "reason": "no live sight is wired on this host",
                "devices": [],
                "sightings": 0,
                "problems": [],
            }
        try:
            reports = memory.look_around()
        except Exception as exc:  # one broken look must not end the cycle
            detail = f"{type(exc).__name__}: {exc}"
            self._audit("look_around_failed", error=detail[:300])
            return {
                "at": at,
                "outcome": "failed",
                "reason": detail[:300],
                "devices": [],
                "sightings": 0,
                "problems": [detail[:300]],
            }
        reports = tuple(reports or ())
        sightings = sum(len(report.sightings) for report in reports)
        problems = [
            f"{report.device}: {problem}"
            for report in reports
            for problem in report.problems
        ]
        devices = [report.device for report in reports]
        self._activity(
            "look_around",
            devices=devices,
            sightings=sightings,
            dropped=sum(len(report.dropped) for report in reports),
            problems=problems[:10],
        )
        return {
            "at": at,
            "outcome": "looked" if devices else "no-devices",
            "devices": devices,
            "sightings": sightings,
            "problems": problems,
            "reports": [report.to_dict() for report in reports],
        }

    # -- §0 limbo (job 174) ---------------------------------------------------

    def _limbo_state(self) -> LimboState:
        """The state the loop reads; a broken file holds launches, safely."""
        try:
            return self.limbo.load()
        except TeamContractError as exc:
            return LimboState(
                active=True,
                reason=f"the limbo state could not be read, so launches are held: {exc}",
            )

    def enter_limbo(self, *, by: str = "owner", reason: str = "") -> dict:
        """Pause launches. Nothing is texted and no running build is killed."""
        state = self.limbo.enter(by=by, reason=reason)
        now = self.local_now()
        day = self._mark_day_limbo(now)
        try:
            running = [job.job_id for job in self._live_jobs()]
        except Exception as exc:  # a broken job store must not undo the pause
            running = []
            self._audit("limbo_running_unreadable", error=f"{type(exc).__name__}: {exc}"[:300])
        self._audit(
            "limbo_enter", by=state.entered_by, reason=state.reason, at=state.entered_at
        )
        self._activity(
            "limbo_enter", by=state.entered_by, at=state.entered_at, running=running
        )
        return {
            "at": now_iso(),
            "limbo": state.to_dict(),
            "day": day.to_dict() if day is not None else {},
            "running_jobs": running,
            "scheduled_tasks": scheduled_tasks(),
        }

    # -- §0 clock in / autopilot (job 175) ------------------------------------

    def _day_state(self, now=None):
        """Today's state, rolled on disk; ``None`` when it cannot be read.

        Job 259: the stale Dec 10 file sat at ``clocked_in: true`` through Dec
        11 because nothing wrote the rollover. Every cycle now persists the
        new day here. A broken day state is not a clock-in: the caller holds
        new launches and places no calls rather than guess, and the failure is
        audited.
        """
        moment = now or self.local_now()
        day = moment.strftime("%Y-%m-%d")
        roll = getattr(self.day, "roll", None)
        if not callable(roll):
            # A caller may inject a read-only day store (the callback tests do);
            # it still gets today's state, it just has no file to write.
            try:
                return self.day.load(day)
            except TeamContractError as exc:
                self._audit(
                    "day_state_unreadable",
                    error=f"{type(exc).__name__}: {exc}"[:300],
                )
                return None
        try:
            return roll(day)
        except TeamContractError as exc:
            self._audit("day_state_unreadable", error=f"{type(exc).__name__}: {exc}"[:300])
            return None
        except OSError as exc:
            # The roll could not be persisted. Read today's state in memory so
            # the 11:00 no-show is not disarmed by a disk error, and say plainly
            # that day.json still carries the old date.
            self._audit(
                "day_rollover_failed",
                error=f"{type(exc).__name__}: {exc}"[:300],
            )
            try:
                return self.day.load(day)
            except TeamContractError:
                return None

    def _mark_day_limbo(self, now) -> DayState | None:
        try:
            return self.day.enter_limbo(
                day=now.strftime("%Y-%m-%d"), at=now.isoformat(timespec="seconds")
            )
        except (OSError, TeamContractError) as exc:
            self._audit("day_write_failed", step="limbo", error=f"{type(exc).__name__}: {exc}"[:300])
            return None

    def clock_inbox(self) -> dict:
        """Job 182: read the owner's messages and answered calls into the day.

        The inbox watcher/loop decision is recorded in
        ``curator_team.clockinbox``: the loop owns this poll, with its own
        cursor and a stable per-message key, so catch-up and dedup hold.
        """
        poller = self.inbox
        if poller is None:
            return {
                "at": now_iso(),
                "outcome": "unwired",
                "reason": "no inbox poll is wired on this host",
                "seen": 0,
                "processed": [],
            }
        try:
            result = poller.poll_once()
        except Exception as exc:  # a poll failure must never take the cycle down
            detail = f"{type(exc).__name__}: {exc}"
            self._audit("clock_inbox_failed", error=detail[:300])
            return {
                "at": now_iso(),
                "outcome": "failed",
                "reason": detail[:300],
                "seen": 0,
                "processed": [],
            }
        processed = [item for item in (result.get("processed") or []) if isinstance(item, dict)]
        if processed or result.get("events_error"):
            self._activity(
                "clock_inbox",
                outcome=result.get("outcome"),
                seen=int(result.get("seen") or 0),
                processed=[item.get("action") for item in processed][-10:],
                error=str(result.get("events_error") or "")[:200],
            )
        return result

    def code_changed(self) -> bool:
        """True once when the loop's own source no longer matches what loaded.

        Python does not hot-reload. The job 182 failure was a loop that ran the
        pre-fold code all day and only changed after an unexplained restart;
        this is the check the CLI uses between cycles to re-execute itself.
        """
        try:
            current = self._code_stamp_provider()
        except Exception:
            return False
        if not self._code_stamp or not current or current == self._code_stamp:
            return False
        previous = self._code_stamp
        self._code_stamp = current
        self._pending_restart = True
        self._audit("loop_code_changed", previous=previous, current=current)
        self._activity("loop_code_changed", previous=previous, current=current)
        return True

    # -- § stale code: loaded head vs live batch head (job 256) ---------------

    def _dispatch_idle(self) -> tuple[bool, str]:
        """True only when nothing is being dispatched right now, else the reason.

        A launch is in flight while its call is still running, and for the rest
        of the pass that took it: the manager writes the job record after it
        starts, so a re-exec in that window would drop a dispatch the loop had
        just made. A later pass that dispatched nothing is idle again.
        """
        if int(self._dispatch_in_flight or 0) > 0:
            return (
                False,
                "a dispatch is in flight (the launch call has not returned yet)",
            )
        # Job 451 deploy deadlock: a finished cycle that launched work is
        # not a dispatch in flight -- the manager is a separate process and
        # writes its own record. Treating every launching cycle as busy
        # deferred the stale-code re-exec forever (every spam cycle
        # launched 2-3), so a fold could never go live under load.
        return True, ""

    def stale_code_decision(self) -> dict:
        """Job 256: compare the loaded git head with the live batch head.

        Both heads are named, with the loaded process's age, so a journal read
        can quote why the loop is not running the batch. An unwired or
        unreadable head is never a stale claim: the comparison stays quiet and
        says why. When the heads differ, this pass also decides whether a
        self-restart is provably safe now or names the deferral.
        """
        loaded = _text(self._loaded_head)
        age = (
            max(0, int(float(self.clock()) - self._loaded_at))
            if self._loaded_at
            else None
        )
        state = {
            "code": "",
            "stale": False,
            "loaded_head": loaded,
            "batch_head": "",
            "loaded_at": (
                _iso(datetime.fromtimestamp(self._loaded_at, timezone.utc))
                if self._loaded_at
                else ""
            ),
            "age_seconds": age,
            "age_text": age_text(age) if age is not None else "unknown",
            "action": "",
            "reason": "",
        }
        if not loaded:
            state["reason"] = (
                "the loop's loaded git head is not recorded on this host, so no "
                "stale-code claim is made"
            )
            return state
        provider = self._batch_head_provider
        if provider is None:
            state["reason"] = (
                "no live batch head is wired on this host, so no stale-code claim "
                "is made"
            )
            return state
        try:
            live = _text(provider())
        except Exception as exc:
            live = ""
            problem = (
                "the live batch head could not be read "
                f"({type(exc).__name__}: {exc})"
            )
        else:
            problem = (
                "the live batch head is not readable, so no stale-code claim is made"
            )
        state["batch_head"] = live
        if not live:
            state["reason"] = problem
            return state
        if _same_head(loaded, live):
            state["reason"] = (
                f"the loaded head {loaded[:12]} matches the live batch head {live[:12]}"
            )
            return state
        detail = (
            f"the loop loaded {loaded[:12]} {state['age_text']} and the live batch "
            f"head is {live[:12]}: this process is running pre-fold code"
        )
        idle, deferral = self._dispatch_idle()
        state.update(
            code=STALE_CODE,
            stale=True,
            action=STALE_CODE_RESTART if idle else STALE_CODE_DEFER,
            reason=(
                detail
                if idle
                else f"{detail}; the restart is deferred because {deferral}"
            ),
            deferral="" if idle else deferral,
        )
        return state

    def safe_to_restart(self) -> dict:
        """Job 256: the provable-idle gate, named when it is closed.

        Safe only between cycles (the pass has closed) and with no dispatch in
        flight. Anything else is a named deferral, never a restart that drops a
        pass or a dispatch.
        """
        if not self._cycle_finished:
            return {
                "safe": False,
                "reason": (
                    "a cycle is still running, so a self-restart would drop the pass"
                ),
            }
        idle, deferral = self._dispatch_idle()
        if not idle:
            return {"safe": False, "reason": deferral}
        return {"safe": True, "reason": ""}

    def restart_requested(self) -> bool:
        """Job 256: True when a restart is pending and the loop is provably idle.

        ``pending`` is a code-stamp change the gate deferred on an earlier cycle,
        or the stale-code decision this pass named as safe to restart.
        """
        stale_restart = bool(self._stale_code) and (
            self._stale_code.get("action") == STALE_CODE_RESTART
        )
        if not (self._pending_restart or stale_restart):
            return False
        return bool(self.safe_to_restart().get("safe"))

    def record_restart_deferral(self, reason: str = "") -> dict:
        """Job 256: name a self-restart the gate refused, instead of doing it anyway."""
        detail = _text(reason) or (
            "a stale-code self-restart was not provably idle, so it was deferred"
        )
        self._restart_deferral = detail
        self._audit(
            STALE_CODE_DEFERRED,
            loaded_head=self._loaded_head,
            batch_head=_text(self._stale_code.get("batch_head")),
            reason=detail,
        )
        self._activity(
            STALE_CODE_DEFERRED,
            loaded_head=self._loaded_head,
            batch_head=_text(self._stale_code.get("batch_head")),
            reason=detail,
        )
        return {"code": STALE_CODE_DEFERRED, "reason": detail}

    def clock_in(
        self,
        *,
        by: str = "owner",
        reason: str = "clock-in",
        via: str = "manual",
        text: str = "",
        at=None,
    ) -> dict:
        """A text or a call from Vincent clocks him in for the day.

        ``at`` is the moment he sent it (job 182): an inbox poll must record
        16:29 when he texted at 16:29, not the moment the poll ran.
        """
        now = at or self.local_now()
        day = None
        try:
            day = self.day.clock_in(
                day=now.strftime("%Y-%m-%d"),
                at=now.isoformat(timespec="seconds"),
                via=via,
                text=text,
            )
        except (OSError, TeamContractError) as exc:
            self._audit("day_write_failed", step="clock_in", error=f"{type(exc).__name__}: {exc}"[:300])
        state = self.limbo.resume(by=by)
        self._audit("limbo_resume", by=by, reason=reason, at=state.resumed_at)
        self._audit(
            "clock_in",
            by=by,
            via=via,
            reason=reason,
            at=day.clocked_in_at if day is not None else now.isoformat(timespec="seconds"),
        )
        self._activity("clock_in", by=by, via=via, reason=reason)
        picks = self.pickup()
        return {
            "at": now_iso(),
            "limbo": state.to_dict(),
            "day": day.to_dict() if day is not None else {},
            "picks": picks,
        }

    def clock_out(
        self, *, by: str = "owner", reason: str = "owner said he is done", at=None
    ) -> dict:
        """His "done" text means work continues without him (job 207).

        Clocking out is not limbo and not a session end: the policy is Vincent's
        own answer (``day.autopilot_policy``), so the pickup keeps launching
        approved work in queue order. No scope question is surfaced — it was
        answered on Dec 10, 2026. The payload carries the exact ``reply`` for a
        clock-out owner message, chosen by live limbo state: limbo still holds
        builds, but a clock-out neither enters it nor clears it.
        """
        now = at or self.local_now()
        day = None
        try:
            day = self.day.clock_out(
                day=now.strftime("%Y-%m-%d"),
                at=now.isoformat(timespec="seconds"),
                reason=reason,
            )
        except (OSError, TeamContractError) as exc:
            self._audit("day_write_failed", step="clock_out", error=f"{type(exc).__name__}: {exc}"[:300])
        self._audit("clock_out", by=by, reason=reason[:300])
        self._activity("clock_out", by=by, reason=reason[:300])
        state = day or self._day_state(now) or DayState(date=now.strftime("%Y-%m-%d"))
        limbo = self._limbo_state()
        return {
            "at": now_iso(),
            "day": state.to_dict(),
            "autopilot": autopilot_policy(state),
            "reply": clock_out_reply(limbo_active=bool(limbo.active)),
        }

    def record_owner_message(
        self, text: str = "", *, kind: str = "text", at=None, key: str = ""
    ) -> dict:
        """Handle one text or call from Vincent; every path is recorded.

        The decision of what counts as a clock-in is :func:`classify_owner_message`:
        any call, any text that is neither "done" nor a reason. The branch a
        reason text takes is continue / ask / limbo, never a silent default.

        ``key`` (job 182) identifies the message itself -- ``chat:<rowid>`` or
        ``call:<at>`` -- so a poll that re-reads it reports a duplicate instead
        of clocking him in twice.
        """
        now = at or self.local_now()
        today = now.strftime("%Y-%m-%d")
        key = str(key or "").strip()
        if key:
            state = self._day_state(now)
            if state is not None and any(
                str(contact.get("key") or "") == key for contact in state.contacts
            ):
                self._audit("owner_message_duplicate", key=key, kind=kind)
                return {
                    "at": now_iso(),
                    "action": "duplicate",
                    "key": key,
                    "kind": kind,
                    "reason": "this message was already recorded",
                    "day": state.to_dict(),
                }
        if kind == VIA_CALL:
            result = self.clock_in(
                by="Vincent",
                reason="call from the owner",
                via=VIA_CALL,
                text=text,
                at=now,
            )
            payload = {"action": "clock_in", "via": VIA_CALL, **result}
        else:
            action = classify_owner_message(text)
            if not action:
                return {
                    "at": now_iso(),
                    "action": "none",
                    "reason": "the message was empty",
                    "day": {"date": today},
                }
            if action == ACTION_CLOCK_OUT:
                result = self.clock_out(
                    by="Vincent",
                    reason=text or "Vincent said he is done",
                    at=now,
                )
                payload = {"action": "clock_out", "via": VIA_TEXT, **result}
            elif action == ACTION_REASON:
                payload = self._reason_message(text, now=now, day=today)
            else:
                result = self.clock_in(
                    by="Vincent",
                    reason="text from the owner",
                    via=VIA_TEXT,
                    text=text,
                    at=now,
                )
                payload = {"action": "clock_in", "via": VIA_TEXT, **result}
        if key:
            payload["key"] = key
            self._remember_contact(today, key, str(payload.get("action") or ""), now)
        return payload

    def _remember_contact(self, day: str, key: str, action: str, now) -> None:
        """Remember a handled contact so a re-read of it is a duplicate."""
        try:
            self.day.record_contact(
                day=day,
                at=now.isoformat(timespec="seconds"),
                key=key,
                action=action,
            )
        except (OSError, TeamContractError) as exc:
            self._audit(
                "day_write_failed",
                step="contact",
                error=f"{type(exc).__name__}: {exc}"[:300],
            )

    def _reason_message(self, text: str, *, now, day: str) -> dict:
        """A reason text: continue what is given, ask him, or go to limbo."""
        has_work = self._work_queued_or_running()
        branch = reason_branch(has_work=has_work, can_ask=True)
        try:
            state = self.day.record_reason(
                day=day,
                at=now.isoformat(timespec="seconds"),
                text=text,
                branch=branch,
            )
        except (OSError, TeamContractError) as exc:
            self._audit("day_write_failed", step="reason", error=f"{type(exc).__name__}: {exc}"[:300])
            state = DayState(date=day, reason=text, reason_branch=branch)
        ask = None
        limbo = None
        if branch in {BRANCH_ASK, BRANCH_CONTINUE}:
            self._audit(
                "reason_text",
                branch=branch,
                has_work=has_work,
                reason=text[:300],
            )
            self._activity("reason_text", branch=branch, has_work=has_work)
        if branch == BRANCH_ASK:
            ask = self.updater.publish(
                key=f"reason_ask:{day}",
                event="reason_ask",
                text=ASK_TEXT,
                payload={"date": day},
            )
            message = (ask or {}).get("message") or {}
            delivered = str(message.get("outcome") or "") in {
                "sent",
                "dry_run",
                "deferred",
            }
            if not delivered and not self.dry_run:
                # Nothing can reach him, so the spec's fallback is limbo, with
                # the failed ask recorded for the owner surface.
                limbo = self.enter_limbo(
                    by="owner", reason="a reason text needed an answer and no message channel is wired"
                )
                branch = BRANCH_LIMBO
            elif state is not None:
                try:
                    state = self.day.record_reason(
                        day=day,
                        at=now.isoformat(timespec="seconds"),
                        text=text,
                        branch=branch,
                    )
                except (OSError, TeamContractError):
                    pass
                try:
                    state = self.day.mark_ask(
                        day=day, at=now.isoformat(timespec="seconds")
                    )
                except (OSError, TeamContractError):
                    pass
        return {
            "at": now_iso(),
            "action": ACTION_REASON,
            "branch": branch,
            "reason": text,
            "has_work": has_work,
            "day": state.to_dict() if state is not None else {},
            "ask": ask,
            "limbo": limbo.get("limbo") if limbo else None,
        }

    def answer_autopilot_scope(self, answer: str = "") -> dict:
        """Record Vincent's answer to the open autopilot-scope question."""
        now = self.local_now()
        day = None
        try:
            day = self.day.answer_scope(
                day=now.strftime("%Y-%m-%d"),
                at=now.isoformat(timespec="seconds"),
                answer=answer,
            )
        except (OSError, TeamContractError) as exc:
            self._audit("day_write_failed", step="scope_answer", error=f"{type(exc).__name__}: {exc}"[:300])
        self._audit("autopilot_scope_answer", answer=answer[:500])
        self._activity("autopilot_scope_answer", answer=answer[:500])
        state = day or self._day_state(now) or DayState(date=now.strftime("%Y-%m-%d"))
        return {"at": now_iso(), "day": state.to_dict(), "autopilot": autopilot_policy(state)}

    def day_status(self) -> dict:
        """What the app and iMessage report on request; rolls a stale day file."""
        now = self.local_now()
        state = self._day_state(now) or DayState(date=now.strftime("%Y-%m-%d"))
        return {
            "at": now_iso(),
            "day": state.to_dict(),
            "autopilot": autopilot_policy(state),
            "scheduled_tasks": scheduled_tasks(),
        }

    def day_rule(self) -> dict:
        """The 11 AM no-show rule: one notification, then one call per hour."""
        now = self.local_now()
        today = now.strftime("%Y-%m-%d")
        state = self._day_state(now)
        result = {
            "date": today,
            "mode": state.mode if state is not None else "unreadable",
            "clocked_in": bool(state.clocked_in) if state is not None else False,
            "action": "none",
            "hour": int(now.hour),
            "notification": None,
            "call": None,
            "surfaced": None,
        }
        if state is None:
            result["action"] = "unreadable"
            return result
        if self._limbo_state().active:
            # Limbo's own contract: entering and sitting in limbo sends nothing.
            result["action"] = "held_by_limbo"
            return result
        due = no_show_due(state, now)
        if due is None:
            if state.is_autopilot:
                result["action"] = "autopilot"
            elif state.has_signal:
                result["action"] = "clocked"
            return result
        hour = due["hour"]
        if due["notice"]:
            # Job 182: the notice says what is actually happening. Without a
            # call channel it must not claim a call is being placed.
            notice_text = (
                NO_SHOW_NOTICE if self.caller is not None else NO_SHOW_NOTICE_UNWIRED
            )
            notice = self.updater.publish(
                key=f"no_show:{today}:notice",
                event="no_show_notice",
                text=notice_text.format(hour=hour),
                payload={"date": today, "hour": hour},
            )
            result["notification"] = notice
            if not self.dry_run and str(notice.get("notification") or "") in {
                "written",
                "duplicate",
            }:
                try:
                    state = self.day.mark_notified(
                        day=today, at=now.isoformat(timespec="seconds")
                    )
                except (OSError, TeamContractError):
                    pass
        if self.caller is None:
            call = {
                "outcome": "unconfigured",
                "reason": (
                    "no call channel is wired on this host; the no-show is surfaced "
                    "and the Mac/app loop places the call"
                ),
            }
        else:
            try:
                raw = self.caller(reason=NO_SHOW_CALL_REASON)
                call = raw.to_dict() if hasattr(raw, "to_dict") else dict(raw or {})
            except Exception as exc:  # a caller must never take the cycle down
                call = {
                    "outcome": "blocked",
                    "reason": f"the call could not be placed: {type(exc).__name__}: {exc}"[:300],
                }
        placed = str(call.get("outcome") or "") in {"started", "placed", "sent", "dry_run"}
        result["action"] = "called" if placed else "call_failed"
        result["call"] = call
        self._audit(
            "no_show_call",
            date=today,
            hour=hour,
            outcome=call.get("outcome"),
            reason=call.get("reason"),
        )
        self._activity(
            "no_show_call", date=today, hour=hour, outcome=call.get("outcome"), placed=placed
        )
        if not self.dry_run:
            try:
                state = self.day.record_call(
                    day=today,
                    at=now.isoformat(timespec="seconds"),
                    hour=hour,
                    outcome=str(call.get("outcome") or ""),
                )
            except (OSError, TeamContractError):
                pass
        if not placed and not self.dry_run:
            result["surfaced"] = self._surface(
                key=f"no_show_call:{today}:{hour}",
                summary=(
                    f"The {hour}:00 no-show call could not be placed: "
                    f"{call.get('reason') or 'no reason recorded'}"
                ),
            )
        result["mode"] = state.mode
        return result

    # -- job 214: Call Me Back -----------------------------------------------

    def attach_call_back(self, apple_config, *, audit=None, **settings) -> object | None:
        """Wire Call Me Back from the owner's own ``apple.toml``.

        The owner handle comes from the FaceTime allowlist (never a guess), the
        app notification goes through this loop's updater, and the call goes
        through the same gated FaceTime path as the no-show call. Job events
        never fall back to iMessage (job 261); a failed call is one app card.
        The call path is off unless ``[apple.call_back] enabled = true``. A
        host with no allowlisted owner stays unwired and says so.
        """
        from curator_team.callback import CALLBACK_APPROVAL_NOTE, CallMeBack
        from curator_team.caller import facetime_caller, no_show_owner_recipient

        owner = no_show_owner_recipient(apple_config)
        if not owner:
            self.callback = None
            self._audit("call_back_unwired", reason="no allowlisted owner handle is configured")
            return None
        caller = facetime_caller(apple_config, audit=audit, note=CALLBACK_APPROVAL_NOTE)
        self.callback = CallMeBack(
            jobs=self.jobs,
            state_path=self.settings.data_dir / "call-back.json",
            evidence_path=self.settings.data_dir / "audit" / "call-back-evidence.jsonl",
            updater=self.updater,
            caller=caller,
            day=self.day,
            limbo=self.limbo,
            next_queue=self._queued_name,
            owner_handle=owner,
            quiet_start=getattr(apple_config, "quiet_start", "22:00"),
            quiet_end=getattr(apple_config, "quiet_end", "07:00"),
            dry_run=self.dry_run,
            enabled=bool(getattr(apple_config, "call_back_enabled", False)),
            audit=self._audit,
            **settings,
        )
        return self.callback

    def call_back(self) -> dict:
        """One Call Me Back pass; unwired is reported, never pretended."""
        if self.callback is None:
            return {
                "at": now_iso(),
                "outcome": "unwired",
                "reason": (
                    "Call Me Back is not wired on this host: it needs the app feed "
                    "and the owner's allowlisted FaceTime handle"
                ),
            }
        try:
            result = self.callback.scan()
        except Exception as exc:  # a call path must never take the loop down
            result = {
                "at": now_iso(),
                "outcome": "error",
                "reason": f"{type(exc).__name__}: {exc}"[:300],
            }
        self._audit(
            "call_back",
            outcome=result.get("outcome"),
            notified=len(result.get("notified") or []),
            called=len(result.get("called") or []),
            held=len(result.get("held") or []),
            answered=len(result.get("answered") or []),
        )
        return result

    def _queued_name(self) -> str:
        """The next approved task's plain name, for the call script."""
        task, _eta = self._next_in_queue()
        return job_name(task) if task is not None else ""

    def _work_queued_or_running(self) -> bool:
        """Is there work given (approved in the queue or in flight)?"""
        try:
            if any(str(task.state) == "approved" for task in self._task_store().all()):
                return True
        except Exception:
            pass
        try:
            return any(str(job.state) in ACTIVE_STATES for job in self.jobs.all())
        except Exception:
            return False

    def limbo_status(self) -> dict:
        """What the app and iMessage report on request; reads, creates nothing."""
        return {
            "at": now_iso(),
            "limbo": self._limbo_state().to_dict(),
            "scheduled_tasks": scheduled_tasks(),
        }

    # -- §3 reports ----------------------------------------------------------

    def report_folds(self) -> list[dict]:
        """Write one app notification per folded job; never text a fold (job 147)."""
        results: list[dict] = []
        # Job 453: newest first, so a new fold is reported this pass and
        # the old backlog after it.
        jobs = list(reversed(list(self.jobs.all())))
        step_started = float(self.clock())
        for index, job in enumerate(jobs):
            if not self._in_pickup:
                # Job 438 stage cap first; job 453 step-local 10s cap after
                # the pickup (the spent pre-pickup budget must not zero the
                # report: it runs behind the launch decision now).
                bound = self._stage_bound("report_folds") or (
                    index
                    and float(self.clock()) - step_started > 10.0
                    and (
                        "the 10s report_folds cap was spent; the records it "
                        "did not reach are reported next pass"
                    )
                )
                if bound:
                    self._mark_truncated(
                        "report_folds",
                        f"{bound} {index} of {len(jobs)} record(s) were reported "
                        "this pass",
                    )
                    break
            if not job_folded(job):
                continue
            report = latest_report(job)
            runs = job.runs if isinstance(job.runs, list) else []
            head = _text(report.get("head_sha")) or _text((runs[-1] if runs else {}).get("head_sha"))
            attempt = report.get("attempt") or ((runs[-1] if runs else {}).get("attempt"))
            key = f"fold:{job.job_id}:{head[:12] or attempt or 'folded'}"
            recorded = self.updater.ledger.get(key)
            if recorded.get("notified_at"):
                # One fold, one app notification: a restart or a second cycle
                # never writes the same fold again.
                continue
            if str((recorded.get("message") or {}).get("outcome") or "") in SENT_OUTCOMES:
                # A fold already reported through the old text channel is part
                # of the cleared backlog; it is never re-sent, as text or app.
                continue
            task = self._task_for(job)
            # The record's own name and ETA lead; the task's are the fallback so
            # the update and the record never tell two different stories.
            name = _text(getattr(job, "name", "")) or job_name(
                task, fallback=_text((job.spec or {}).get("title"))
            )
            eta_minutes = (
                int(getattr(job, "eta_minutes", 0) or 0)
                or int(getattr(task, "eta_minutes", 0) or 0)
                or estimate_eta(task)[0]
            )
            changed = report.get("changed_paths") or []
            tests = report.get("test_count")
            branch = _text(report.get("branch")) or _text((job.spec or {}).get("branch"))
            landed = (
                f"{len(changed)} file(s) changed on {branch}"
                if changed
                else f"the change is on {branch or 'the batch branch'}"
            )
            proven = (
                f"the full suite passed with {tests} tests"
                if isinstance(tests, int)
                else "the diff stayed inside the approved paths and the manager verified it"
            )
            next_task, next_minutes = self._next_in_queue()
            text = compose_fold_report(
                name=name,
                landed=landed,
                proven=proven,
                next_name=job_name(next_task) if next_task is not None else "",
                next_eta=eta_text(next_minutes) if next_task is not None else "",
            )
            # Job 271: a completion update carries name, ETA and the real
            # percent; the fold is the proof the whole plan landed (100%).
            plan = steps_progress(getattr(job, "task_plan", []) or [], complete=True)
            outcome = self.updater.publish(
                key=key,
                event="fold",
                text=text,
                payload={
                    "job_id": job.job_id,
                    "task_id": _text((job.spec or {}).get("task_id")),
                    "name": name,
                    "eta": eta_text(eta_minutes),
                    "percent": plan["percent"],
                    "progress_known": True,
                    "steps_done": plan["done"],
                    "steps_total": plan["total"],
                    "changed_paths": list(changed)[:10],
                    "test_count": tests,
                    "branch": branch,
                    "next_name": job_name(next_task) if next_task is not None else "",
                    "next_eta": eta_text(next_minutes) if next_task is not None else "",
                },
            )
            message = outcome.get("message") if isinstance(outcome.get("message"), dict) else {}
            if str(outcome.get("notification") or "") == "failed" or str(
                message.get("outcome") or ""
            ) == "undelivered":
                self._surface(
                    key=f"report:{key}",
                    summary=(
                        f"The fold report for '{name}' could not be written to the app feed: "
                        f"{_text(message.get('reason')) or 'no reason recorded'}; "
                        "it was not texted."
                    ),
                    job_id=job.job_id,
                    branch=branch,
                )
            results.append(outcome)
            # Job 267: this pass's fold is the refill trigger; the job, task and
            # branch travel so the refill quote can name them.
            self._folds_this_pass.append(
                {
                    "job_id": str(job.job_id),
                    "task_id": _text((job.spec or {}).get("task_id")),
                    "branch": branch,
                }
            )
        return results

    # -- §2 active during builds ---------------------------------------------

    def observe(self) -> list[dict]:
        """Watch every live build: stage, builder, progress; handle blocks."""
        observed: list[dict] = []
        # Job 453: newest first, step-local 10s cap (cycle 329 observe ran
        # 34s after pickup; truncating it outright starves stall truth, and
        # the spent pre-pickup budget zeroed it behind the pickup).
        jobs = list(reversed(list(self.jobs.all())))
        step_started = float(self.clock())
        for index, job in enumerate(jobs):
            if not self._in_pickup:
                # Job 438 stage cap first, then the job 453 step-local cap.
                bound = self._stage_bound("observe") or (
                    index
                    and float(self.clock()) - step_started > 10.0
                    and (
                        "the 10s observe cap was spent; the records it did "
                        "not reach are observed next pass"
                    )
                )
                if bound:
                    self._mark_truncated(
                        "observe",
                        f"{bound} {index} of {len(jobs)} record(s) were observed "
                        "this pass",
                    )
                    break
            active = str(getattr(job, "state", "")) in ACTIVE_STATES
            slot = ""
            try:
                slot = self.jobs.slot_state(job.job_id)
            except TeamContractError:
                slot = ""
            if not active and slot not in SLOT_CLAIMED_STATES:
                continue
            task = self._task_for(job)
            name = _text(getattr(job, "name", "")) or job_name(
                task, fallback=_text((job.spec or {}).get("title"))
            )
            eta_minutes = (
                int(getattr(job, "eta_minutes", 0) or 0)
                or int(getattr(task, "eta_minutes", 0) or 0)
                or estimate_eta(task)[0]
            )
            eta = eta_text(eta_minutes)
            stage = stage_for(job)
            report = latest_report(job)
            worktree = Path(job.worktree) if _text(job.worktree) else (
                self.settings.worktree_root / job.job_id
            )
            if float(self.clock()) - step_started > 10.0:
                self._mark_truncated(
                    "observe",
                    f"the 10s observe cap was spent after {index} of {len(jobs)} record(s); "
                    "the rest are observed next pass",
                )
                break
            builder = self._builder_state(job.job_id)
            observation = {
                "at": now_iso(),
                "job_id": job.job_id,
                "task_id": _text((job.spec or {}).get("task_id")),
                "name": name,
                "stage": stage,
                "state": str(job.state),
                "slot": slot,
                "worktree": str(worktree),
                "worktree_exists": worktree.is_dir(),
                "builder_alive": builder["alive"],
                "pane": builder["pane"],
                "attempt": report.get("attempt"),
                "outcome": _text(report.get("outcome")),
                "head_sha": _text(report.get("head_sha")),
                "eta": eta,
                "percent": steps_progress(
                    getattr(job, "task_plan", []) or []
                )["percent"],
            }
            entry = {"observation": observation}
            self._activity(
                "observed",
                job=job.job_id,
                stage=stage,
                slot=slot,
                builder_alive=builder["alive"],
                pane=builder["pane"],
                worktree=str(worktree),
                outcome=observation["outcome"],
            )
            # A stall: the builder is not running and the record has not moved.
            if not builder["alive"] and stage not in {"folded"} and slot in SLOT_CLAIMED_STATES:
                entry["surface"] = self._surface(
                    key=f"stall:{job.job_id}:{stage}",
                    summary=(
                        f"'{name}' is at the {stage} stage but its builder is not running, "
                        "so it cannot finish on its own"
                    ),
                    job_id=job.job_id,
                    branch=_text((job.spec or {}).get("branch")),
                )
            # A block the record names: surface it once, in the record's words.
            outcome = _text(report.get("outcome"))
            if outcome in FAILED_OUTCOMES and not job_folded(job):
                # Job 206: a first attempt's failure is not the job's truth when
                # a later attempt for the same task folded. The old line was
                # notified as a failed build after the work landed; it is now
                # recorded as superseded instead of raised.
                landed = self._landed_sibling(job)
                if landed:
                    entry["superseded"] = {
                        "job_id": job.job_id,
                        "landed_job": landed,
                        "outcome": outcome,
                        "detail": (
                            f"attempt {job.job_id} reported {outcome}, but {landed} "
                            "folded for the same task, so this is not a live block"
                        ),
                    }
                    self._audit(
                        "block_superseded", job=job.job_id, landed=landed, outcome=outcome
                    )
                else:
                    reason = _text(report.get("summary")) or _text(report.get("error")) or outcome
                    entry["surface"] = self._surface(
                        key=f"block:{job.job_id}:{observation['attempt']}:{outcome}",
                        summary=f"'{name}' is blocked at the {stage} stage: {reason}",
                        job_id=job.job_id,
                        branch=_text((job.spec or {}).get("branch")),
                    )
            if stage in UPDATE_STAGES:
                key = f"stage:{job.job_id}:{stage}"
                if not self.updater.ledger.get(key).get("notified_at"):
                    # Job 161: the app tile shows a running job's REAL progress
                    # (job 123's steps done over total), carried with the stage
                    # update so the tile never has to guess a percentage.
                    plan = steps_progress(getattr(job, "task_plan", []) or [])
                    self.updater.publish(
                        key=key,
                        event="stage",
                        text=compose_stage_update(
                            name=name,
                            eta=eta,
                            what=f"The build has reached the {stage} stage.",
                        ),
                        payload={
                            "job_id": job.job_id,
                            "task_id": observation["task_id"],
                            "name": name,
                            "eta": eta,
                            "eta_minutes": eta_minutes,
                            "stage": stage,
                            "percent": plan["percent"],
                            "progress_known": plan["known"],
                            "steps_done": plan["done"],
                            "steps_total": plan["total"],
                            "step_name": plan["current_name"],
                        },
                    )
            observed.append(entry)
        self._observe_remote(observed)
        return observed

    def _observe_remote(self, observed: list[dict]) -> None:
        """Watch the jobs this loop dispatched to another host, once per cycle.

        The remote record is read over the same key-only SSH path the dispatch
        used, so the loop is active during a build it started on the Dell or
        Surface, not only during Mac builds. A remote block is surfaced in the
        record's own words, once.
        """
        if self.remote is None:
            return
        for task_id, marker in self._remote_markers():
            host = _text(marker.get("host"))
            # Job 254: an old folded/terminal remote marker is read ONCE EVER and
            # then remembered, instead of one SSH read per old task every cycle
            # (the 08:09 wound). A still-approved task keeps its live read.
            try:
                task_state = str(getattr(self._task_store().load(task_id), "state", ""))
            except Exception:
                task_state = ""
            terminal = bool(task_state) and task_state != "approved"
            seen_key = f"peer_seen:{task_id}"
            if terminal:
                try:
                    if self.reconciled.seen(seen_key):
                        self._peer_named_once += 1
                        continue
                except OSError:
                    pass
            record, _reason = self._remote_record(host, task_id)
            if record is None:
                continue  # the pickup gate surfaces a host that stopped answering
            jobs = [item for item in record.get("records") or [] if isinstance(item, dict)]
            if not jobs:
                continue
            job = jobs[-1]
            if terminal and not self.dry_run:
                try:
                    self.reconciled.remember(
                        seen_key,
                        task=task_id,
                        host=host,
                        state=task_state,
                        remote_state=_text(job.get("state")),
                    )
                except OSError as exc:
                    self._audit("peer_note_failed", task=task_id, error=str(exc)[:300])
            job_id = _text(job.get("job_id")) or _text(marker.get("remote_job_id"))
            state = _text(job.get("state")) or "unknown"
            outcome = _text(job.get("outcome"))
            try:
                self.updater.ledger.mark(
                    f"remote_launch:{task_id}",
                    remote_job_id=job_id,
                    remote_state=state,
                    checked_at=now_iso(),
                )
            except OSError as exc:
                self._audit("ledger_write_failed", task=task_id, error=str(exc)[:300])
            stage = (
                "folded"
                if state == "folded"
                else "folding"
                if outcome in FOLD_OUTCOMES
                else "verifying"
                if outcome in VERIFY_OUTCOMES
                else "building"
            )
            try:
                task = self._task_store().load(task_id)
            except Exception:
                task = None
            name = job_name(task) if task is not None else task_id
            # Job 206: the remote row carries the same name, ETA and real step
            # percentage as a local one, so a Dell build is not a nameless bar.
            eta_minutes = 0
            if task is not None:
                eta_minutes = int(getattr(task, "eta_minutes", 0) or 0) or estimate_eta(task)[0]
            remote_plan = steps_progress(job.get("task_plan") or [])
            observation = {
                "at": now_iso(),
                "job_id": job_id,
                "task_id": task_id,
                "name": name,
                "host": host,
                "stage": stage,
                "state": state,
                "slot": "",
                "worktree": _text(job.get("worktree")),
                # The path is on the other host; nothing is claimed about its
                # existence from here.
                "worktree_exists": None,
                "builder_alive": state in ACTIVE_STATES,
                "pane": "remote",
                "attempt": None,
                "outcome": outcome,
                "head_sha": "",
                "eta": eta_text(eta_minutes) if eta_minutes else "",
                "eta_minutes": eta_minutes,
                "percent": remote_plan["percent"],
                "progress_known": remote_plan["known"],
            }
            entry: dict = {"observation": observation}
            self._activity(
                "observed_remote",
                job=job_id,
                host=host,
                task=task_id,
                stage=stage,
                state=state,
                outcome=outcome,
            )
            if outcome in FAILED_OUTCOMES and state != "folded":
                entry["surface"] = self._surface(
                    key=f"remote_block:{host}:{job_id}:{outcome}",
                    summary=(
                        f"'{name}' on the {host} is blocked at the {stage} stage: "
                        f"{outcome}"
                    ),
                    job_id=job_id,
                    task_id=task_id,
                )
            observed.append(entry)
    # -- §3 blockers flag Curator to notify Vincent (job 162) -----------------

    def flag_blockers(self) -> dict:
        """Queue one flag per genuine blocker, then tell Vincent once.

        Job 160 owns what "genuinely blocked" means and this reads that exact
        condition (``need_him.blocked_records``) — it never redefines it. A
        record that is running again, or whose work already landed, queues
        nothing, so the false-blocked case never notifies.

        A flag is queued at the moment the block is determined (this pass), and
        stays queued until Vincent has been told and the blocker is resolved or
        he has decided. Exactly one notification is sent per blocker: the flag
        and the ledger both remember it. Quiet hours hold it; a failed notify
        leaves it queued for the next pass.
        """
        result: dict = {"queued": [], "notified": [], "waiting": [], "failed": [], "cleared": []}
        try:
            genuine = blocked_records(self.jobs)
        except Exception as exc:  # a broken store must not take the cycle down
            self._audit("blocker_read_failed", error=f"{type(exc).__name__}: {exc}"[:300])
            genuine = []
        genuine_job_ids: set[str] = set()
        for job in genuine:
            report = latest_report(job)
            stage = stage_for(job)
            attempt = report.get("attempt")
            task = self._task_for(job)
            name = job_name(task, fallback=_text((job.spec or {}).get("title")))
            spec = job.spec if isinstance(job.spec, dict) else {}
            try:
                flag, created = self.blockers.queue(
                    job_id=job.job_id,
                    task_id=_text(spec.get("task_id")),
                    name=name,
                    reason=blocked_reason(job),
                    branch=_text(spec.get("branch")),
                    stage=stage,
                    attempt=attempt,
                )
            except (OSError, ValueError) as exc:
                self._audit("blocker_queue_failed", job=job.job_id, error=str(exc)[:300])
                continue
            genuine_job_ids.add(job.job_id)
            if created:
                self._activity("blocker_flagged", key=flag.get("key"), job=job.job_id)
                self._audit("blocker_flagged", key=flag.get("key"), job=job.job_id)
                result["queued"].append({"key": flag.get("key"), "job_id": job.job_id})
        try:
            flags = self.blockers.all()
        except Exception as exc:
            self._audit("blocker_read_failed", error=f"{type(exc).__name__}: {exc}"[:300])
            return result
        for flag in flags:
            if str(flag.get("state") or "") == FLAG_CLEARED:
                continue
            key = str(flag.get("key") or "")
            job_id = _text(flag.get("job_id"))
            if job_id not in genuine_job_ids:
                # The blocker no longer exists: the job recovered, folded, or the
                # owner decided. A notified flag closes because he was told and
                # it is resolved; an unnotified one closes because there is
                # nothing to tell him — never a false alarm.
                notified = bool(flag.get("notified_at"))
                reason = (
                    "the blocker was resolved or decided after Vincent was told"
                    if notified
                    else "the blocker resolved before Vincent was notified, so nothing was sent"
                )
                try:
                    self.blockers.clear(key, reason)
                except OSError as exc:
                    self._audit("blocker_clear_failed", key=key, error=str(exc)[:300])
                    continue
                self._activity("blocker_cleared", key=key, job=job_id, reason=reason)
                result["cleared"].append({"key": key, "job_id": job_id, "reason": reason})
                continue
            if flag.get("notified_at"):
                continue
            if self.dry_run:
                result["waiting"].append({"key": key, "reason": "dry run"})
                continue
            # Job 161: a blocker is app-only (the Approvals tab plus the update
            # feed), so quiet hours never hold it — nothing is texted at night
            # and the owner sees it on the tab that needs his decision.
            outcome = self.updater.publish(
                key=f"blocker:{key}",
                event="blocked",
                text=compose_blocker_update(
                    name=_text(flag.get("name")) or job_id,
                    reason=_text(flag.get("reason")),
                ),
                payload={
                    "job_id": job_id,
                    "task_id": _text(flag.get("task_id")),
                    "name": _text(flag.get("name")),
                    "branch": _text(flag.get("branch")),
                    "reason": _text(flag.get("reason")),
                    "stage": _text(flag.get("stage")),
                },
            )
            notification = str(outcome.get("notification") or "")
            message = outcome.get("message") if isinstance(outcome.get("message"), dict) else {}
            message_outcome = str(message.get("outcome") or "")
            # Delivered means one of the two channels actually carried it: the
            # app feed was written, or the gated iMessage was sent. "duplicate"
            # alone is not proof when the earlier feed write failed.
            if notification == "written" or message_outcome in SENT_OUTCOMES:
                try:
                    self.blockers.mark(
                        key,
                        state=FLAG_NOTIFIED,
                        notified_at=now_iso(),
                        notification=notification,
                        message_outcome=message_outcome,
                        waiting_reason="",
                    )
                except OSError as exc:
                    self._audit("blocker_mark_failed", key=key, error=str(exc)[:300])
                self._activity(
                    "blocker_notified", key=key, job=job_id, notification=notification,
                    message=message_outcome,
                )
                result["notified"].append(
                    {"key": key, "job_id": job_id, "notification": notification,
                     "message": message_outcome}
                )
            else:
                reason = _text(message.get("reason")) or notification or "the notify did not land"
                try:
                    self.blockers.mark(
                        key,
                        state=FLAG_QUEUED,
                        last_attempt_at=now_iso(),
                        last_outcome=reason,
                        waiting_reason="",
                    )
                except OSError as exc:
                    self._audit("blocker_mark_failed", key=key, error=str(exc)[:300])
                self._activity("blocker_notify_failed", key=key, job=job_id, reason=reason)
                result["failed"].append({"key": key, "job_id": job_id, "reason": reason})
        return result

    # -- §4 approvals reach Vincent once (job 218) ---------------------------

    def notify_approvals(self) -> dict:
        """Announce each new owner-gated card exactly once, then go quiet.

        Job 201 wrote ``need_him.notify_new_approvals`` but no live pass called
        it, so a new owner card never notified in real use. This is that caller:
        every never-announced pending card is written to the app's update feed
        once, with its name and plain description, and the record is marked
        announced so a repeat cycle cannot notify about it again. An idle or
        empty queue writes nothing and sends nothing. A store that cannot be
        read notifies nothing and is reported ``unreadable``, never ``empty``.

        The sink is the app-only update feed, the same channel as a blocker:
        nothing is texted, and an approval card never goes through the gateway.
        """
        try:
            status = self.approvals.queue_status()
        except Exception as exc:  # a broken store must not take the cycle down
            detail = f"{type(exc).__name__}: {exc}"[:300]
            self._audit("approval_read_failed", error=detail)
            return {"outcome": "unreadable", "notified": [], "reason": detail}
        if not status.get("available", True):
            reason = _text(status.get("reason")) or "an approval record could not be read"
            return {"outcome": "unreadable", "notified": [], "reason": reason}
        if self.dry_run:
            cards = notify_new_approvals(self.approvals)
            return {
                "outcome": "dry_run" if cards else "idle",
                "notified": [],
                "would_notify": [card["id"] for card in cards],
            }
        delivered = notify_new_approvals(
            self.approvals, notify=self._publish_approval_card
        )
        for card in delivered:
            # Ids, names and the channel only: an approval card carries no token.
            self._activity(
                "approval_notified",
                approval=card["approval_id"],
                kind=card.get("kind", ""),
                name=card.get("name", ""),
                channel="app",
            )
            self._audit(
                "approval_notified",
                approval=card["approval_id"],
                kind=card.get("kind", ""),
            )
        return {
            "outcome": "notified" if delivered else "idle",
            "notified": [
                {"approval": card["approval_id"], "name": card.get("name", "")}
                for card in delivered
            ],
        }

    def _publish_approval_card(self, card: dict) -> None:
        """Write one approval card to the app feed; raise when it did not land."""
        outcome = self.updater.publish(
            key=f"approval:{card['approval_id']}",
            event="approval",
            text=f"{card['name']}: {card['text']}",
            payload={
                "approval_id": card["approval_id"],
                "kind": card.get("kind", ""),
                "name": card.get("name", ""),
                "created_at": card.get("created_at", ""),
            },
        )
        if str(outcome.get("notification") or "") not in {"written", "duplicate"}:
            raise RuntimeError("the approval update could not be written")

    def _quiet_now(self) -> bool:
        try:
            return in_quiet_window(QUIET_START, QUIET_END, self.local_now())
        except Exception:
            # An unreadable clock is not permission to text at night.
            return True

    def team_truth(self) -> dict:
        """One snapshot for panels, health and notifications (job 206).

        The local job store is read here; every host this loop dispatched to is
        read through its existing durable marker and one cached remote read per
        task. The sync state names each host's freshness, and this host's
        worktree count is the only slot count actually known here -- a remote
        slot count is left unknown rather than guessed to zero.
        """
        local_host = _text(getattr(self.settings, "host", "mac")) or "mac"
        remote_records: dict[str, list] = {}
        markers: list[tuple[str, dict]] = []
        for task_id, marker in self._remote_markers():
            markers.append((task_id, dict(marker)))
            host = _text(marker.get("host"))
            if not host:
                continue
            record, _reason = self._remote_record(host, task_id)
            if isinstance(record, dict):
                remote_records.setdefault(host, []).extend(
                    item for item in (record.get("records") or []) if isinstance(item, dict)
                )
        sync_rows: list[dict] = []
        slot_readings: dict[str, dict] = {}
        if self.sync is not None:
            try:
                sync_rows = self.sync.state.snapshot(
                    self.sync.hosts, clock=self.clock, ttl_seconds=self.sync.ttl_seconds
                )
            except Exception as exc:
                self._audit("truth_sync_unreadable", error=f"{type(exc).__name__}: {exc}"[:300])
            # Job 234: a remote slot count comes from that host's own launch
            # claims, which the sync reads each pass. It carries the claim
            # source, the read time and each claim's last beat, so a host that
            # stopped answering reads STALE/UNKNOWN with its age instead of a
            # frozen slot count.
            try:
                stored = self.sync.state.load()
            except Exception:
                stored = {}
            for remote_host in self.sync.hosts:
                entry = stored.get(remote_host) if isinstance(stored, dict) else None
                claims = entry.get("claims") if isinstance(entry, dict) else None
                slot_readings[remote_host] = slot_reading_from_claims(
                    remote_host, claims, now=self.clock()
                )
        try:
            tasks = self._task_store()
        except Exception:
            tasks = None
        return team_truth(
            host=local_host,
            jobs=self.jobs,
            tasks=tasks,
            remote_records=remote_records,
            markers=markers,
            sync_rows=sync_rows,
            slot_counts={local_host: self._worktree_usage()},
            slot_readings=slot_readings,
            clock=self.clock,
        )

    def _publish_health(self) -> dict:
        """Write the dashboard's one honest status record for this pass.

        The reading is the loop's own heartbeat (job 139) and the one cross-host
        truth snapshot (job 206), at this moment. A build on the Dell or the
        Surface is in flight here too, and each host carries its source and
        age. A dry run writes nothing, so a rehearsal never looks like a live
        status.
        """
        try:
            snapshot = self.team_truth()
        except Exception as exc:
            snapshot = {}
            self._audit("truth_failed", error=f"{type(exc).__name__}: {exc}"[:300])
        health = loop_health(
            activity_path=getattr(self.activity, "path", None),
            jobs=self.jobs,
            truth=snapshot or None,
            now=self.clock(),
            interval_seconds=self.interval_seconds,
        )
        if self.dry_run or self.feed is None:
            return health
        if snapshot:
            try:
                # Job 288: republish under the freshness budget. A stale
                # snapshot is written with unknown counts, never the numbers
                # that were true when it was built.
                republish_truth(truth_path(self.settings.data_dir), snapshot, clock=self.clock)
            except (OSError, ValueError) as exc:
                self._audit("truth_write_failed", error=str(exc)[:300])
            if snapshot.get("mismatches"):
                self._audit(
                    "truth_mismatches",
                    count=len(snapshot["mismatches"]),
                    details=[str(item.get("detail"))[:300] for item in snapshot["mismatches"][:6]],
                )
        try:
            open_flags = len(self.blockers.open())
        except Exception:
            open_flags = 0
        try:
            self.feed.append(health_record(health, at=now_iso(), open_blockers=open_flags))
        except OSError as exc:
            self._audit("health_feed_failed", error=str(exc)[:300])
        return health

    def _publish_schedule(self) -> dict:
        """Job 176: publish the scheduled task list to the app feed.

        The list is read live here (the loop's own last run is this cycle), and
        an unchanged list is re-written at most every ``SCHEDULE_REFRESH_SECONDS``
        so fold and blocker records keep their place in the feed. A dry run
        writes nothing, so a rehearsal never looks like a live list.
        """
        if self.dry_run or self.feed is None:
            return {"written": False, "reason": "a dry run writes nothing"}
        try:
            result = self.schedule_publisher(
                self.feed, self.settings.data_dir, clock=self.clock
            )
        except Exception as exc:  # a schedule read must never take the cycle down
            self._audit("schedule_feed_failed", error=f"{type(exc).__name__}: {exc}"[:300])
            return {"written": False, "reason": "the schedule record could not be published"}
        if result.get("written"):
            self._activity(
                "schedule_published",
                fingerprint=result.get("fingerprint"),
                reason=result.get("reason"),
            )
            self._audit(
                "schedule_published",
                fingerprint=result.get("fingerprint"),
                reason=result.get("reason"),
            )
        return result

    # -- §1 pickup -----------------------------------------------------------

    def clear(self) -> dict:
        """Resolve stale tasks, reconcile mislabelled records, free leftover worktrees.

        Job 167: the loop used to skip a stale approved task every cycle and
        never resolve it, leave a first-attempt ``blocked`` record in place after
        the work folded, and never free a folded job's worktree. This step runs
        every cycle, before pickup, so the next fold and the next stale task are
        cleared without anyone running anything by hand. A dry run writes
        nothing and says what it would have done.
        """
        # Job 341: the clear stops at its deadline (``CLEAR_STEP_SECONDS`` of the
        # pass) and names what it kept, so the dispatch decision is never behind
        # a store-wide sweep. Job 254's budget would not have stopped it: clear
        # was not one of the steps the budget could refuse to start.
        report = clear_old_jobs(
            tasks=self._task_store(),
            jobs=self.jobs,
            run=self._run,
            worktree_root=self.settings.worktree_root,
            batch_worktree=self.batch_worktree,
            batch_branch=self.batch_branch,
            dry_run=self.dry_run,
            claims=self.claims,
            audit=self._audit,
            deadline=self._step_deadline("clear"),
            clock=self.clock,
        )
        if report.get("deadline_stopped"):
            self._mark_truncated(
                "clear",
                str(report.get("deadline_reason") or "the clear stopped at its "
                    "deadline and named what it kept"),
            )
        # Job 251: the same merged sweep an operator's ``clear`` runs, so a
        # folded fb-j session is named on the loop's own clear path instead of
        # waiting for the next CLI clear (248's named OPEN gap).
        report["sessions"] = self.sweep_sessions()
        # Job 257: the same Clear step archives released slot residue, and the
        # journal names what was archived and skipped, so the disposition is
        # readable live without opening the store. Job 251's session cadence is
        # untouched: both sweeps run in this step, each keeping its own rules.
        slots = report.get("slots") or {}
        named = (
            list(slots.get("archived") or [])
            + list(slots.get("would_archive") or [])
            + list(slots.get("skipped") or [])
            + list(slots.get("unreadable") or [])
        )
        if slots and named:
            try:
                self.journal.record(
                    {
                        "kind": "cycle",
                        "phase": "slot_sweep",
                        "cycle": int(self._cycle_number),
                        "at": slots.get("at"),
                        "dry_run": bool(slots.get("dry_run")),
                        "archived": list(slots.get("archived") or []),
                        "would_archive": list(slots.get("would_archive") or []),
                        "protected": list(slots.get("protected") or []),
                        "skipped": list(slots.get("skipped") or []),
                        "unreadable": list(slots.get("unreadable") or []),
                        "live": list(slots.get("live") or []),
                    }
                )
            except OSError as exc:
                self._audit("slot_sweep_journal_failed", error=str(exc)[:300])
        return report

    def sweep_sessions(self) -> dict:
        """Job 251: run the merged 241+248 sweep on the loop's bounded cadence.

        Job 248 wired the merged sweep into ``curator-team clear``; the loop's
        Clear step called :func:`clear_old_jobs` directly, so between operator
        clears a folded ``fb-j`` session (``fb-j-deb26c6601bd`` leaked from
        06:11 PT) accumulated with nothing to name it. This runs the same sweep
        in the loop's mode — apply unless a dry run — through the 248 save-check,
        so a live record, a live/blocked slot claim, a running pane or an
        unreadable record/claim is a named skip and is never stopped.

        One sweep opens every tmux socket on the host, so it is bounded to one
        pass per ``session_sweep_cadence_seconds``; a pass inside the window
        reports the deferral with its remaining seconds instead of sweeping.
        Every real pass writes a journal line naming each leaked, stopped and
        skipped session with its source and age, so the disposition is readable
        live without reading the stores.

        Job 285: the cadence said *how often* but not *how long*. The Dec 11
        16:18 cycles spent 300-380s inside this step and never reached the
        pickup. Now a real pass is bounded three ways: it opens at most
        ``session_sweep_sockets_per_pass`` sockets (the rest are named and taken
        next pass), it stops before the ``CYCLE_PICKUP_RESERVE_SECONDS`` reserve
        (so the dispatch decision always has room), and it reuses the previous
        verdict for a session whose pane rows did not change. The journal line
        quotes the sockets scanned, deferred and cached, and the step's seconds
        ride the cycle journal's stage timings.
        """
        now = float(self.clock())
        at_iso = _iso(datetime.fromtimestamp(now, timezone.utc))
        cadence = int(self.session_sweep_cadence_seconds)
        if self.session_sweep_socket_dir is None:
            outcome = {
                "at": at_iso,
                "outcome": "unwired",
                "ran": False,
                "cadence_seconds": cadence,
                "reason": (
                    "no tmux socket directory is wired on this host, so no fb-j "
                    "session is swept and none is claimed stopped"
                ),
            }
            self._last_sweep_outcome = dict(outcome)
            return outcome
        last = float(self._last_session_sweep or 0.0)
        if last and now - last < cadence:
            outcome = {
                "at": at_iso,
                "outcome": "deferred",
                "ran": False,
                "last_swept_at": _iso(datetime.fromtimestamp(last, timezone.utc)),
                "next_in_seconds": max(0, int(cadence - (now - last))),
                "cadence_seconds": cadence,
                "reason": (
                    f"the merged session sweep ran {int(now - last)}s ago; it is "
                    f"bounded to once every {cadence}s so a cycle does not open "
                    "every tmux socket on every pass"
                ),
            }
            self._last_sweep_outcome = dict(outcome)
            return outcome
        deadline, deferral = self._sweep_deadline(now)
        if deadline is None:
            # Job 285: the pickup reserve owns the rest of the interval. Nothing
            # is swept on a pass that has no room before the dispatch.
            outcome = {
                "at": at_iso,
                "outcome": "deferred",
                "ran": False,
                "cadence_seconds": cadence,
                "reason": deferral,
            }
            self._last_sweep_outcome = dict(outcome)
            self._mark_truncated("session_sweep", deferral)
            self._audit("session_sweep_deferred", reason=deferral[:600])
            return outcome
        sockets, unvisited = self._sweep_socket_slice()
        if not sockets:
            outcome = {
                "at": at_iso,
                "outcome": "idle",
                "ran": False,
                "cadence_seconds": cadence,
                "socket_dir": str(self.session_sweep_socket_dir),
                "sockets_total": 0,
                "sockets_scanned": 0,
                "deferred_sockets": [],
                "cached": 0,
                "reason": (
                    "the socket directory holds no tmux socket, so there is nothing "
                    "to sweep"
                ),
            }
            self._last_sweep_outcome = dict(outcome)
            return outcome
        self._last_session_sweep = now
        from curator_team.cli import session_sweep_runner, sweep_sessions_with_folded

        jobs_dir = Path(
            getattr(self.jobs, "directory", None) or self.settings.data_dir / "jobs"
        )
        report = sweep_sessions_with_folded(
            run=session_sweep_runner(self._run, jobs_dir),
            jobs=self.jobs,
            jobs_dir=jobs_dir,
            socket_dir=self.session_sweep_socket_dir,
            now=now,
            dry_run=self.dry_run,
            sockets=sockets,
            deadline=deadline,
            clock=self.clock,
            cache=self._sweep_cache,
            cache_ttl=SESSION_SWEEP_CACHE_SECONDS,
        )
        deferred_sockets = unvisited + [name for name in report.deferred]
        if report.deferred:
            # A socket the step deadline kept out is a named, bounded deferral,
            # never silence: the next pass takes it.
            self._mark_truncated(
                "session_sweep",
                f"the session sweep stopped at its {self.session_sweep_step_seconds}s "
                f"step deadline with {len(report.deferred)} socket(s) named and taken "
                "next pass; the pickup below still runs",
            )
        entries = [
            {
                "session": entry.session,
                "action": entry.action,
                "source": entry.source,
                "age": entry.age,
                "reason": _compact(entry.reason, 300),
            }
            for entry in report.entries
        ]
        outcome = {
            "at": report.observed_at,
            "outcome": "swept" if entries or report.unreadable else "idle",
            "ran": True,
            "dry_run": report.dry_run,
            "socket_dir": report.socket_dir,
            "cadence_seconds": cadence,
            "next_run_at": _iso(datetime.fromtimestamp(now + cadence, timezone.utc)),
            # Job 285: what this bounded pass covered, what it left, and what it
            # did not have to read again, all named in the same journal line.
            "sockets_scanned": max(0, len(sockets) - len(report.deferred)),
            "sockets_total": len(sockets) + len(unvisited),
            "deferred_sockets": deferred_sockets,
            "cached": int(report.cached),
            "step_seconds": round(max(0.0, float(self.clock()) - now), 3),
            "deadline_at": _iso(datetime.fromtimestamp(deadline, timezone.utc)),
            "summary": report.summary(),
            "leaked": [entry.session for entry in report.leaked],
            "stopped": [entry.session for entry in report.stopped],
            "skipped": [entry.session for entry in report.skipped],
            "failed": [entry.session for entry in report.failed],
            "unreadable": list(report.unreadable),
            "entries": entries,
        }
        # Job 254 keep-both: the drain step reads this pass's sweep rather than
        # opening every socket again.
        self._last_sweep_outcome = dict(outcome)
        self._audit(
            "sessions_swept",
            dry_run=report.dry_run,
            leaked=outcome["leaked"],
            stopped=outcome["stopped"],
            failed=outcome["failed"],
            unreadable=outcome["unreadable"],
        )
        self._activity(
            "sessions_swept",
            dry_run=report.dry_run,
            leaked=outcome["leaked"],
            stopped=outcome["stopped"],
            skipped=outcome["skipped"],
        )
        try:
            self.journal.record(
                {
                    "kind": "cycle",
                    "phase": "session_sweep",
                    "cycle": int(self._cycle_number),
                    "at": report.observed_at,
                    "dry_run": report.dry_run,
                    "cadence_seconds": cadence,
                    "socket_dir": report.socket_dir,
                    "leaked": outcome["leaked"],
                    "stopped": outcome["stopped"],
                    "skipped": outcome["skipped"],
                    "failed": outcome["failed"],
                    "unreadable": outcome["unreadable"],
                    "sockets_scanned": outcome["sockets_scanned"],
                    "sockets_total": outcome["sockets_total"],
                    "deferred_sockets": outcome["deferred_sockets"],
                    "cached": outcome["cached"],
                    "step_seconds": outcome["step_seconds"],
                    "sessions": entries,
                }
            )
        except OSError as exc:
            self._audit("session_sweep_journal_failed", error=str(exc)[:300])
        return outcome

    def _sweep_deadline(self, now: float) -> tuple[float | None, str]:
        """Job 285: the instant this pass's sweep must stop, or None to skip it.

        The bound is the earlier of the step's own allowance and the point where
        only the pickup reserve is left. The reserve is never spent here: a pass
        that cannot reach the pickup has no dispatch decision, which is exactly
        the 16:18 wound.
        """
        step_end = now + float(self.session_sweep_step_seconds)
        if self._hard_deadline and not self._cycle_finished:
            reserve_end = float(self._hard_deadline) - CYCLE_PICKUP_RESERVE_SECONDS
            deadline = min(step_end, reserve_end)
            if deadline <= now:
                return None, (
                    f"the {self.cycle_budget_seconds}s cycle budget has no room "
                    f"left before the {CYCLE_PICKUP_RESERVE_SECONDS}s pickup "
                    "reserve, so the session sweep is deferred and the pickup "
                    "still runs this pass"
                )
            return deadline, ""
        return step_end, ""

    def _sweep_socket_slice(self) -> tuple[list, list[str]]:
        """Job 285: the sockets this pass may open, rotated across passes.

        A host with many sockets is worked through across passes instead of
        every pass opening every socket (the 300-380s stage). The cursor is kept
        on the loop, so no socket is starved and the next pass names the rest.
        """
        from curator_team.clearing import sweep_socket_paths

        all_sockets = sweep_socket_paths(self.session_sweep_socket_dir)
        total = len(all_sockets)
        if not total:
            self._sweep_socket_cursor = 0
            return [], []
        count = min(int(self.session_sweep_sockets_per_pass), total)
        start = int(self._sweep_socket_cursor) % total
        visit = [all_sockets[(start + index) % total] for index in range(count)]
        self._sweep_socket_cursor = (start + count) % total
        deferred = [str(item.name or item) for item in all_sockets if item not in visit]
        return visit, deferred

    # -- §1.4b fold-skip reconciliation, once (job 246) ----------------------

    def converge_fold_skips(self) -> dict:
        """Settle the debris beside a fold ONCE, so repeated cycles converge.

        Job 243 made a folded task a named skip, but the duplicate strand beside
        it still read pending, so the label audit put the task back to
        ``approved`` on the same pass: the same task record was rewritten twice
        every cycle, and the same strand was re-reported with a new attempt
        number every minute (``j-fd638ad7e908``, attempt 262+). The fold is the
        durable answer, so each record that names the task and is not itself
        folded is settled ``folded`` once, quoting the fold, when its own
        builder session is not alive. The next pass reads the same evidence, sees
        the settled record and writes nothing: the store reaches a fixed point.

        Bounded: at most ``MAX_CONVERGE_PER_CYCLE`` records are settled per pass;
        the rest are named as deferred and taken next cycle. Nothing is deleted,
        a live builder is never touched (it is named instead), and a dry run
        writes nothing.
        """
        report: dict = {
            "at": now_iso(),
            "outcome": "converged",
            "considered": 0,
            "settled": [],
            "restored": [],
            "already": [],
            "deferred": [],
            "live": [],
            # Job 254: what was named once, and what this pass moved to the
            # continuation because the task cap or the budget ran out.
            "named": [],
            "already_named": [],
            "truncated": [],
            "continuation": {},
            "reason": "",
        }
        if self.dry_run:
            report.update(outcome="dry_run", reason="a dry run writes nothing")
            return report
        try:
            approved = [
                task
                for task in self._task_store().all()
                if str(getattr(task, "state", "")) == "approved"
            ]
        except Exception as exc:
            report.update(
                outcome="unreadable",
                reason=f"the task store is not readable: {type(exc).__name__}: {exc}"[:300],
            )
            self._audit("fold_skip_converge_unreadable", error=report["reason"])
            return report
        if not approved:
            report.update(
                outcome="idle", reason="no approved candidate, so nothing to settle"
            )
            return report
        try:
            records = list(self.jobs.all())
            related_by_task = records_by_task(records)
        except Exception as exc:
            report.update(
                outcome="unreadable",
                reason=f"the job store is not readable: {type(exc).__name__}: {exc}"[:300],
            )
            self._audit("fold_skip_converge_unreadable", error=report["reason"])
            return report
        batch_sha = (
            batch_head(self._run, self.batch_worktree, self.batch_branch)
            if self.batch_worktree is not None
            else ""
        )
        # Job 254: a capped continuation. Sort order is the store's own (stable
        # between passes), the cursor is the last task considered, and the next
        # pass resumes after it (wrapping once), so hundreds of old folded tasks
        # are all reached across cycles without re-reading the same head every
        # pass and without starving the tasks behind it.
        ordered = list(approved)
        ids = [_text(getattr(task, "task_id", "")) for task in ordered]
        cursor = self.reconciled.cursor("converge_fold_skips")
        start = 0
        if cursor and cursor in ids:
            start = ids.index(cursor) + 1
            if start >= len(ordered):
                start = 0
        window = ordered[start : start + self.reconcile_tasks_per_cycle]
        remaining = max(0, len(ordered) - len(window))
        report["continuation"] = {
            "cursor": cursor,
            "start": start,
            "limit": self.reconcile_tasks_per_cycle,
            "remaining": remaining,
        }
        for task in ordered[start + len(window) :]:
            report["truncated"].append(
                {
                    "task_id": _text(getattr(task, "task_id", "")),
                    "reason": (
                        f"the reconciliation is capped at "
                        f"{self.reconcile_tasks_per_cycle} task(s) this pass; this one "
                        "is taken next pass from the saved continuation"
                    ),
                }
            )
        written = 0
        last_done = ""
        for offset, task in enumerate(window):
            if self._budget_spent():
                self._mark_truncated(
                    "converge_fold_skips",
                    f"the cycle budget was spent after {len([r for r in report['settled'] + report['already']])} "
                    "record(s); the rest are taken next pass from the continuation",
                )
                remaining_ids = [
                    _text(getattr(item, "task_id", "")) for item in window[offset:]
                ]
                report["truncated"].extend(
                    {
                        "task_id": task_id,
                        "reason": "the cycle budget was spent; taken next pass",
                    }
                    for task_id in remaining_ids
                )
                break
            task_id = _text(getattr(task, "task_id", ""))
            related = related_by_task.get(task_id, [])
            if not related:
                last_done = task_id
                continue
            skip = folded_task_skip(
                task,
                related,
                run=self._run,
                batch_worktree=self.batch_worktree,
                batch_branch=self.batch_branch,
                batch_sha=batch_sha,
                source=str(getattr(self.jobs, "directory", "") or ""),
                resumable=self._resumable_strand(task, related),
                now=self.clock(),
            )
            if not skip.get("skip"):
                last_done = task_id
                continue
            report["considered"] += 1
            name_key = f"converge_named:{task_id}:{skip['code']}"
            try:
                named_before = bool(self.reconciled.seen(name_key))
            except OSError:
                named_before = False
            if named_before:
                report["already_named"].append(
                    {"task_id": task_id, "code": skip["code"]}
                )
            else:
                report["named"].append({"task_id": task_id, "code": skip["code"]})
                if not self.dry_run:
                    try:
                        self.reconciled.remember(
                            name_key, task=task_id, code=skip["code"]
                        )
                    except OSError as exc:
                        self._audit(
                            "fold_skip_name_failed",
                            task=task_id,
                            error=str(exc)[:300],
                        )
            for job in related:
                job_id = _text(getattr(job, "job_id", ""))
                if job_folded(job):
                    report["already"].append(
                        {
                            "task_id": task_id,
                            "job_id": job_id,
                            "state": str(getattr(job, "state", "")),
                            "reason": "already folded; left exactly as it reads",
                        }
                    )
                    continue
                key = f"settle:{job_id}:{skip['code']}"
                remembered = self.reconciled.seen(key)
                if not remembered:
                    if written >= MAX_CONVERGE_PER_CYCLE:
                        report["deferred"].append(
                            {
                                "task_id": task_id,
                                "job_id": job_id,
                                "state": str(getattr(job, "state", "")),
                                "reason": (
                                    f"the bounded reconciliation wrote {MAX_CONVERGE_PER_CYCLE} "
                                    "record(s) this pass; this one is taken next cycle"
                                ),
                            }
                        )
                        self._cycle_writes["deferred"] += 1
                        continue
                    builder = self._builder_state(job_id)
                    if builder.get("alive"):
                        report["live"].append(
                            {
                                "task_id": task_id,
                                "job_id": job_id,
                                "pane": builder.get("pane"),
                                "reason": (
                                    "its own builder session is alive, so the record is "
                                    "left building and not settled"
                                ),
                            }
                        )
                        continue
                    reason = (
                        f"its work already landed and this record was strand debris "
                        f"beside the fold ({skip['code']}: {skip['reason']}); it is "
                        f"settled once by job 246 so the loop stops rewriting it "
                    )
                    job.note("folded", CLEARING_ACTOR, _compact(reason, 900))
                    try:
                        self.jobs.save(job)
                    except OSError as exc:
                        self._audit(
                            "fold_skip_settle_failed",
                            task=task_id,
                            job=job_id,
                            error=str(exc)[:300],
                        )
                        continue
                    self.reconciled.remember(
                        key,
                        task=task_id,
                        job=job_id,
                        code=skip["code"],
                        state="folded",
                        reason=_compact(skip["reason"], 300),
                    )
                    written += 1
                    self._cycle_writes["settled"] += 1
                    report["settled"].append(
                        {
                            "task_id": task_id,
                            "job_id": job_id,
                            "code": skip["code"],
                            "reason": _compact(reason, 300),
                        }
                    )
                    self._audit(
                        "fold_skip_settled",
                        task=task_id,
                        job=job_id,
                        code=skip["code"],
                        reason=skip["reason"],
                    )
                    continue
                # Settled once already. A stale sync can put the debris back to
                # a pending read; the same settled state is restored quietly,
                # with no new history line, so the record converges again
                # instead of accumulating an attempt every cycle.
                if str(getattr(job, "state", "")) == "folded":
                    report["already"].append(
                        {
                            "task_id": task_id,
                            "job_id": job_id,
                            "state": "folded",
                            "reason": "already settled once; no write this cycle",
                        }
                    )
                    continue
                job.state = "folded"
                try:
                    self.jobs.save(job)
                except OSError as exc:
                    self._audit(
                        "fold_skip_restore_failed",
                        task=task_id,
                        job=job_id,
                        error=str(exc)[:300],
                    )
                    continue
                self._cycle_writes["already"] += 1
                report["restored"].append(
                    {
                        "task_id": task_id,
                        "job_id": job_id,
                        "code": skip["code"],
                        "reason": "a stale read put the settled record back; restored quietly",
                    }
                )
                self._audit(
                    "fold_skip_restored", task=task_id, job=job_id, code=skip["code"]
                )
            # The task was fully considered, whatever its records' dispositions:
            # the continuation moves past it so the next pass reaches the rest.
            last_done = task_id
        # Job 254: save or clear the continuation so the next pass starts where
        # this one stopped. A pass that processed nothing keeps the old cursor.
        if last_done:
            try:
                if remaining == 0 and len(window) < self.reconcile_tasks_per_cycle:
                    self.reconciled.set_cursor("converge_fold_skips", "")
                else:
                    self.reconciled.set_cursor("converge_fold_skips", last_done)
            except OSError as exc:
                self._audit("fold_skip_cursor_failed", error=str(exc)[:300])
            report["continuation"]["next_cursor"] = (
                ""
                if remaining == 0 and len(window) < self.reconcile_tasks_per_cycle
                else last_done
            )
        if report["settled"]:
            report["outcome"] = "settled"
        elif report["restored"]:
            report["outcome"] = "restored"
        elif report["deferred"]:
            report["outcome"] = "deferred"
        elif report["truncated"]:
            report["outcome"] = "truncated"
        elif report["already"]:
            report["outcome"] = "converged"
        else:
            report["outcome"] = "idle"
        report["reason"] = (
            f"{report['considered']} approved task(s) had a fold skip; "
            f"{len(report['settled'])} record(s) settled, "
            f"{len(report['restored'])} restored, "
            f"{len(report['already'])} already converged, "
            f"{len(report['deferred'])} deferred, "
            f"{len(report['live'])} left building; "
            f"{len(report['named'])} named once, "
            f"{len(report['already_named'])} already named, "
            f"{len(report['truncated'])} continuation task(s)"
        )
        self._activity(
            "fold_skip_converge",
            outcome=report["outcome"],
            considered=report["considered"],
            settled=len(report["settled"]),
            restored=len(report["restored"]),
            already=len(report["already"]),
            deferred=len(report["deferred"]),
            live=len(report["live"]),
        )
        return report

    # -- §1.4 candidates reconciled with evidence (job 206) ------------------

    def candidates(self) -> dict:
        """Resolve every approved candidate whose work already landed.

        Job 206: jobs 193/194/190/199 were committed (or duplicates of landed
        work) and still approved, so the loop kept offering them as ghosts.
        The fold checks only look at job records and branches; a task whose
        work landed on another host or by hand has neither. This pass adds the
        batch branch's own commit citations and duplicate evidence, and turns
        each decision (and the ones that stay offered) into an audited record.
        """
        batch_sha = (
            batch_head(self._run, self.batch_worktree, self.batch_branch)
            if self.batch_worktree is not None
            else ""
        )

        # Job 453: batched merged-head probe (was ~31s per-candidate).
        merged = self._batch_merged_heads(batch_sha)
        if merged:
            self._merged_heads = merged
        # Job 438: candidates probes stop at the stage cap; probes not
        # made are named and reconciled next pass.
        cap = self._step_deadline("candidates")
        capped = [0]

        def probe_capped() -> bool:
            if cap is None or self._cycle_finished:
                return False
            if float(self.clock()) < float(cap):
                return False
            capped[0] += 1
            return True

        def branch_merged(task) -> str:
            branch = _text(getattr(task, "branch", ""))
            task_id = _text(getattr(task, "task_id", ""))
            if branch in merged:
                # Job 468: a batched "merged" answer names every branch at or
                # behind the batch head, including one created there with no
                # commit of its own. Only a branch tip with cited work of its
                # own completes the candidate.
                head = _text(merged[branch])
                if not head:
                    return ""
                if not landed_work_proven(
                    head,
                    run=self._run,
                    batch_worktree=self.batch_worktree,
                    batch_sha=batch_sha,
                    cites=(task_id,),
                ):
                    return ""
                return head
            if merged:
                # Job 453: batch probe succeeded; absent = not merged.
                # Falling back to a git probe per unmerged candidate was
                # most of candidates 30s.
                return ""
            if probe_capped():
                return ""
            return task_branch_folded(
                branch,
                run=self._run,
                batch_worktree=self.batch_worktree,
                batch_branch=self.batch_branch,
                batch_sha=batch_sha,
                cites=(task_id,),
            )

        records = list(self.jobs.all())
        related_by_task = records_by_task(records)

        def fold_proof(task) -> str:
            """Job 226: a folded attempt in the batch is completion evidence."""
            task_id = _text(getattr(task, "task_id", ""))
            related = related_by_task.get(task_id, [])
            if not related:
                return ""
            if probe_capped():
                return ""
            resolution = folded_in_batch_resolution(
                task,
                related,
                run=self._run,
                batch_worktree=self.batch_worktree,
                batch_branch=self.batch_branch,
                batch_sha=batch_sha,
                live=self._job_is_live,
            )
            return resolution.reason if resolution is not None else ""

        report = reconcile_candidates(
            self._task_store(),
            records,
            commit_log=self._commit_log(),
            branch_merged=branch_merged,
            fold_proof=fold_proof,
            dry_run=self.dry_run,
            audit=self._audit,
        )
        if capped[0]:
            self._mark_truncated(
                "candidates",
                f"the candidates pass reached its cap and stopped "
                f"{capped[0]} evidence probe(s); what it read is kept, the rest "
                "is reconciled next pass and the pickup still runs (job 438)",
            )
            report["probes_capped"] = capped[0]
        self._activity(
            "candidates",
            checked=report.get("checked", 0),
            cleared=report.get("cleared", 0),
            offered=len(report.get("offered") or []),
            duplicates=len(report.get("duplicates") or []),
            unpaired=len(report.get("unpaired_duplicates") or []),
        )
        return report

    def candidates_post_fold(self) -> dict:
        """Job 226: reconcile the folded-but-approved class on the fold, too.

        The candidates pass above runs at the start of a cycle, so a job that
        folds later in the same pass (report/done/observe) leaves its task
        approved until the next cycle - up to two minutes of re-dispatch risk
        and candidate pollution, and exactly the 216/219/222/223 shape after
        job 221. A fold reported or completed in this cycle is the trigger: the
        same evidence pass runs again here, before the pickup reads the store.
        The pass is idempotent, so a converged store is a no-op and nothing is
        deleted; terminal states never regress because only approved candidates
        are ever considered.
        """
        try:
            approved = [
                task
                for task in self._task_store().all()
                if str(getattr(task, "state", "")) == "approved"
            ]
        except Exception as exc:
            reason = (
                "the task store is not readable, so no post-fold reconciliation "
                f"ran: {type(exc).__name__}: {exc}"[:300]
            )
            self._audit("candidates_post_fold", outcome="unreadable", reason=reason)
            return {"outcome": "unreadable", "reason": reason, "cleared": 0}
        if not approved:
            return {
                "outcome": "skipped",
                "reason": "no approved candidate to reconcile after the fold",
                "cleared": 0,
            }
        records = list(self.jobs.all())
        related_by_task = records_by_task(records)
        pending = [
            task
            for task in approved
            if any(
                _record_shows_fold(job)
                for job in related_by_task.get(_text(getattr(task, "task_id", "")), [])
            )
        ]
        if not pending:
            return {
                "outcome": "skipped",
                "reason": (
                    "no approved candidate has a folded record, so the fold "
                    "trigger found nothing to reconcile"
                ),
                "cleared": 0,
            }
        report = self.candidates()
        report["outcome"] = "reconciled"
        report["trigger"] = "fold"
        self._activity(
            "candidates_post_fold",
            outcome="reconciled",
            cleared=report.get("cleared", 0),
            offered=len(report.get("offered") or []),
        )
        return report

    def _commit_log(self) -> list[str]:
        """The batch branch's recent ``sha<TAB>subject`` lines, or nothing.

        The log is read once per pass from the batch worktree. A read that
        fails is audited and returns no citations: the pass then reconciles on
        records and branches only, never on imagined commits.
        """
        if self.batch_worktree is None:
            return []
        result = self._run(
            [
                "git",
                "log",
                "--format=%H%x09%s",
                "-n",
                "300",
                self.batch_branch,
            ],
            cwd=self.batch_worktree,
            timeout=30,
        )
        if not getattr(result, "ok", False):
            self._audit(
                "commit_log_unreadable",
                branch=self.batch_branch,
                error=str(getattr(result, "stderr", "") or getattr(result, "stdout", ""))[:300],
            )
            return []
        return [line for line in str(getattr(result, "stdout", "") or "").splitlines() if line.strip()]

    # -- §1.5 call a folded job done (job 150) --------------------------------

    def done(self) -> list[dict]:
        """Call every folded job done, so a fold never leaves its slot occupied.

        Job 150: the loop observed a fold, kept the worktree and then cycled
        with ``launches: 0`` because two folded jobs still held slots. This step
        runs after the fold report and the observation, and before clearing and
        pickup: it saves whatever is unsaved, records the done state and frees
        the slot through the one done path. A job whose done-call already ran
        (its report carries ``called_done``) is left to the clearing pass; a dry
        run writes nothing at all.
        """
        if self.dry_run:
            return []
        from curator_team.done import call_job_done

        results: list[dict] = []
        for job in self.jobs.all():
            if not job_folded(job):
                continue
            latest = latest_report(job)
            if latest.get("called_done"):
                continue
            worktree = Path(job.worktree) if _text(job.worktree) else (
                self.settings.worktree_root / job.job_id
            )
            if not worktree.is_dir():
                continue
            outcome = call_job_done(
                job.job_id,
                jobs=self.jobs,
                run=self._run,
                worktree_root=self.settings.worktree_root,
                batch_worktree=self.batch_worktree,
                batch_branch=self.batch_branch,
                claims=self.claims,
                audit=self._audit,
            )
            payload = outcome.to_dict()
            results.append(payload)
            # Job 267: the done payload's own ``slot_freed`` is the evidence
            # the refill quotes; it is never inferred from a stale slot file.
            self._done_this_pass[job.job_id] = payload
            self._activity(
                "done",
                job=job.job_id,
                ok=payload.get("ok"),
                head=payload.get("saved_head"),
                removed=payload.get("worktree_removed"),
                slots_before=payload.get("slots_before"),
                slots_after=payload.get("slots_after"),
                reason=(payload.get("reason") or "")[:300],
            )
        return results

    def _refill_guard(self, task) -> str:
        """The pickup's own gates, so a fold refill cannot bypass one.

        A terminal block (job 188), an unmet dependency and an unreadable/stale
        host sync (job 183) are each a named skip here, exactly as they are in
        ``_pickup_one``; the refill only dispatches a task the pickup would.
        """
        task_id = _text(getattr(task, "task_id", ""))
        terminal = self._terminal_block(task_id)
        if terminal:
            return (
                f"blocked terminally as {terminal.get('code')} after "
                f"{terminal.get('attempts')} attempt(s): {terminal.get('reason')}"
            )
        problem = self._dependency_problem(task)
        if problem:
            return problem
        return self._sync_gate(task)

    def refill_after_fold(self) -> dict:
        """Job 267: a fold that just freed a slot fills it in this same pass.

        Job 263 folded at 11:30 PT and the Dell sat 1/2 with 30 approved tasks
        queued because nothing treated the fold as a dispatch trigger. This
        runs immediately after the done pass frees the folded job's slot: it
        selects the next dispatchable approved task **for this host** (the
        standing routing keeps app/iOS work on the Mac), claim-checks it as one
        owner, and launches it through the same ``manage()`` launcher the
        pickup uses. The freed-slot evidence is the done payload's own
        ``slot_freed``, never a stale slot file.

        Every outcome is one named decision: ``dispatched`` names the host,
        slot, task and branch; no fold, a fold that freed nothing, a full host,
        no dispatchable candidate, a claim conflict and a failed launch each
        return a stall code, a plain reason and a journal quote. A pass with no
        fold returns ``skipped`` (``no-fold``), so an idle slot is always
        readable with its reason.
        """
        return {"decision": "melisa-routed", "host": str(getattr(self.settings, "host", "") or "mac"),
                "reason": "refill routes through Melisa serve_cycle; the loop orders nothing"}
        from curator_team import refill as refill_decision

        host = str(getattr(self.settings, "host", "") or "mac").strip().lower()
        at = now_iso()
        folds = list(self._folds_this_pass)
        if not folds:
            reason = (
                "no fold completed in this pass, so no slot was freed and "
                "nothing is dispatched"
            )
            try:
                usage = refill_decision.live_usage(host)
            except ValueError:
                usage = {"host": host, "cap": 0, "used": 0, "free": 0, "jobs": []}
            outcome = {
                "at": at,
                "host": host,
                "slot": usage,
                "freed_job": "",
                "task_id": "",
                "branch": "",
                "decision": refill_decision.SKIPPED,
                "stall": refill_decision.STALL_NO_FOLD,
                "reason": reason,
                "skips": [],
                "archived": [],
                "quote": refill_decision.quote(
                    host=host,
                    usage=usage,
                    decision=refill_decision.SKIPPED,
                    reason=reason,
                ),
            }
        else:
            fold = folds[0]
            job_id = _text(fold.get("job_id"))
            done = self._done_this_pass.get(job_id) or {}
            freed = bool(done.get("slot_freed"))
            # Job 282: the fold's record is one witness of a freed slot. The
            # worktree it removed and the claim it released are the host's own
            # truth, so an interrupted/hand-sent record (freed=False, as jobs
            # 277/278 on the Dell) cannot hide a slot that was really freed.
            released_worktree = bool(done.get("worktree_removed"))
            released_claim = bool(done.get("claim_released"))
            released_session = bool(done.get("session_stopped"))
            dispatched_now = [
                _text(item) for item in self._cycle_dispatched if _text(item)
            ]
            if dispatched_now:
                try:
                    usage = refill_decision.live_usage(host)
                except ValueError:
                    usage = {
                        "host": host,
                        "cap": 0,
                        "used": 0,
                        "free": 0,
                        "jobs": [],
                    }
                reason = (
                    f"the pickup already launched {', '.join(dispatched_now)} this "
                    "pass, so the fold's freed slot is filled there and no second "
                    "dispatch is made"
                )
                outcome = {
                    "at": at,
                    "host": host,
                    "slot": usage,
                    "freed_job": job_id,
                    "task_id": dispatched_now[0],
                    "branch": _text(fold.get("branch")),
                    "decision": refill_decision.SKIPPED,
                    "stall": refill_decision.STALL_PICKUP_FILLED,
                    "reason": reason,
                    "skips": [],
                    "archived": [],
                    "quote": refill_decision.quote(
                        host=host,
                        usage=usage,
                        freed_job=job_id,
                        task_id=dispatched_now[0],
                        branch=_text(fold.get("branch")),
                        decision=refill_decision.SKIPPED,
                        reason=reason,
                    ),
                }
                return outcome
            try:
                live_job_ids, _live_task_ids = self.jobs.live_claims()
            except Exception:
                live_job_ids = frozenset()
            sessions = [
                {"host": host, "job_id": str(item)} for item in sorted(live_job_ids)
            ]
            store_error = ""
            try:
                tasks = queue_order(
                    [
                        task
                        for task in self._task_store().all()
                        if str(task.state) == "approved"
                    ]
                )
            except Exception as exc:
                tasks = []
                store_error = f"{type(exc).__name__}: {exc}"
            if store_error:
                reason = (
                    f"the fold of {job_id or 'the job'} freed a slot, but the task "
                    f"store could not be read ({store_error}), so nothing was "
                    "dispatched"
                )
                try:
                    usage = refill_decision.live_usage(
                        host, sessions=sessions
                    )
                except ValueError:
                    usage = {
                        "host": host,
                        "cap": 0,
                        "used": 0,
                        "free": 0,
                        "jobs": [],
                    }
                outcome = {
                    "at": at,
                    "host": host,
                    "slot": usage,
                    "freed_job": job_id,
                    "task_id": "",
                    "branch": "",
                    "decision": refill_decision.STALLED,
                    "stall": refill_decision.STALL_STORE_UNREADABLE,
                    "reason": reason,
                    "skips": [],
                    "archived": [],
                    "quote": refill_decision.quote(
                        host=host,
                        usage=usage,
                        freed_job=job_id,
                        decision=refill_decision.STALLED,
                        reason=reason,
                    ),
                }
            else:
                # Job 277: the fold refill reads the same launch markers and
                # claim ledgers the pickup does. Without them the Dell offered
                # job 270/273 (already building on the Surface) to its own
                # freed slot. An unreadable ledger is never "unowned": the
                # refill then dispatches nothing and names the problem.
                host_owners, ledger_claims, claim_problems = self._ownership_inputs()
                guard = self._refill_guard
                blocked = unreadable_reason(claim_problems)
                if blocked:

                    def guard(task):
                        return self._refill_guard(task) or blocked

                outcome = refill_decision.refill_after_fold(
                    host=host,
                    freed=freed,
                    freed_job=job_id,
                    freed_branch=_text(fold.get("branch")),
                    tasks=tasks,
                    jobs=self.jobs,
                    sessions=sessions,
                    claims=self.claims,
                    launcher=self.launcher,
                    launcher_note=self._refill_note,
                    host_owners=host_owners,
                    ledger_claims=ledger_claims,
                    # Job 289: a launch that dies at the prompt is a bounded
                    # resume in its own worktree, and an exhausted bound is a
                    # named Approvals blocker; another host's live claim on the
                    # task is never this host's duplicate dispatch. The claim
                    # store is read whole, so a claim stamped on another host
                    # keeps its own host name (the ledger rows are this host's).
                    other_host_claims=self.claims,
                    resume_launcher=self.launcher,
                    resume_journal=(
                        self.settings.data_dir
                        / "online"
                        / refill_decision.LAUNCH_DEATH_JOURNAL
                    ),
                    blockers=self.blockers,
                    batch_worktree=self.batch_worktree,
                    batch_branch=self.batch_branch,
                    run=self._run,
                    # Job 280: the local build evidence behind a building-here
                    # skip is read from this host's own worktree root.
                    worktree_root=self.settings.worktree_root,
                    now=self.clock(),
                    archive_path=(
                        self.settings.data_dir
                        / "online"
                        / refill_decision.ARCHIVE_NAME
                    ),
                    dry_run=self.dry_run,
                    guard=guard,
                    released_worktree=released_worktree,
                    released_claim=released_claim,
                    released_session=released_session,
                )
        task_id = _text(outcome.get("task_id"))
        if outcome.get("decision") == refill_decision.DISPATCHED and task_id:
            self._cycle_dispatched.append(task_id)
        # A pass with no fold has no refill event to journal: the pickup below
        # already names every decision, and the cycle journal keeps its shape.
        if not folds or outcome.get("stall") == refill_decision.STALL_PICKUP_FILLED:
            return outcome
        slot = outcome.get("slot") if isinstance(outcome.get("slot"), dict) else {}
        detail = {
            "host": outcome.get("host"),
            "slot": f"{int(slot.get('used') or 0)}/{int(slot.get('cap') or 0)}",
            "freed_job": outcome.get("freed_job"),
            # Job 284: the fold result journals the wiring, yes or no.
            "launcher_wired": bool(outcome.get("launcher_wired")),
            "task": task_id,
            "branch": outcome.get("branch"),
            "decision": outcome.get("decision"),
            "stall": outcome.get("stall"),
            "reason": outcome.get("reason"),
            "freed_from_host": outcome.get("freed_from_host"),
            "freed_evidence": list(outcome.get("freed_evidence") or ()),
            "quote": outcome.get("quote"),
        }
        try:
            self.journal.record(
                {
                    "kind": "cycle",
                    "phase": "fold_refill",
                    "cycle": int(self._cycle_number),
                    "at": outcome.get("at") or at,
                    "dry_run": bool(self.dry_run),
                    **detail,
                    "archived": [
                        row.get("task_id") for row in outcome.get("archived") or ()
                    ],
                    "skips": [
                        {
                            "task_id": row.get("task_id"),
                            "code": row.get("code"),
                            "reason": row.get("reason"),
                        }
                        for row in list(outcome.get("skips") or ())[:8]
                    ],
                }
            )
        except OSError as exc:
            self._audit("fold_refill_journal_failed", error=str(exc)[:300])
        self._activity("fold_refill", **detail)
        self._audit("fold_refill", **detail)
        return outcome

    # -- §4 cross-host state sync (job 183) -----------------------------------

    def sync_state(self) -> dict:
        """Converge the task and job stores with the other hosts, once a cycle.

        The sync is a helper to this one loop and is opt-in (a loop built
        without it stays exactly as it was). A host that cannot be read is
        recorded in the sync state with its last good time and the error, so the
        pickup gate can refuse to dispatch from a store it cannot prove is
        current; nothing here ever raises out of the sync itself.

        Job 341: the sync stops at its own deadline (``SYNC_STEP_SECONDS``) so it
        can never spend the pickup's reserved room. A sync that was cut short
        names the hosts it did not reach; the ones it reached keep the state they
        wrote, and the pickup still runs this pass.
        """
        if self.sync is None:
            return {}
        # Job 341: the pass's own plan gives the sync a deadline, so it cannot
        # spend the pickup's reserve. Job 360: the hard budget minus the pickup
        # reserve is a second, later bound, and a sync with no room before that
        # reserve is deferred by name instead of run into it.
        pickup_done = any(
            row.get("step") == "pickup" for row in self._cycle_stages
        )
        reserve_deadline, deferred_reason = sync_state_deadline(
            None if (self._cycle_finished or pickup_done) else self._hard_deadline,
            self.clock(),
        )
        if deferred_reason:
            # Job 360: the pickup reserve belongs to the pickup. A sync with no
            # room before it is named and skipped, never run into the reserve.
            self._audit("state_sync_deferred", at=now_iso(), reason=deferred_reason)
            self._activity("state_sync", deferred=True, reason=deferred_reason)
            return {
                "at": now_iso(),
                "deferred": True,
                "reason": deferred_reason,
                "deadline": "",
                "deadline_reached": True,
                "deferred_records": [],
                "hosts": {},
                "applied": [],
                "conflicts": [],
                "errors": [],
                "pushed": [],
            }
        bounds = [
            value
            for value in (self._step_deadline("sync_state"), reserve_deadline)
            if value is not None
        ]
        deadline = min(bounds) if bounds else None
        try:
            report = self.sync.sync(deadline=deadline, clock=self.clock)
        except TypeError:
            # A sync object from another host that takes no deadline: bounded by
            # the loop's own clock read instead of its cooperation.
            report = self.sync.sync()
        if not isinstance(report, dict):
            report = {}
        applied = list(report.get("applied") or [])
        conflicts = list(report.get("conflicts") or [])
        errors = list(report.get("errors") or [])
        self._audit(
            "state_sync",
            at=report.get("at") or now_iso(),
            hosts=report.get("hosts") or {},
            applied=applied,
            conflicts=conflicts,
            errors=errors,
            # Job 360: a bounded pass says what it did not reach.
            deadline=report.get("deadline") or "",
            deadline_reached=bool(report.get("deadline_reached")),
            deferred=list(report.get("deferred") or []),
        )
        self._activity(
            "state_sync",
            applied=len(applied),
            conflicts=len(conflicts),
            errors=len(errors),
            hosts=sorted((report.get("hosts") or {}).keys()),
            deadline_reached=bool(report.get("deadline_reached")),
            deferred=len(list(report.get("deferred") or [])),
        )
        if report.get("deferred"):
            # Job 341: a bounded sync names the hosts it did not reach, so the
            # pickup can be read against a partial sync instead of a silent one.
            self._mark_truncated(
                "sync_state",
                str(report.get("deferred_reason") or "the sync stopped at its "
                    "deadline and named the hosts it did not reach"),
            )
        return report

    def _sync_gate(self, task=None, target=None) -> str:
        """The named reason this cycle may not dispatch, or ``""``.

        Job 183: a task folded on another host must never be dispatched again
        from a stale local store. If a participating host's sync state is
        unreadable, stale or was never recorded, the pickup says so in plain
        words and launches nothing; it does not guess that the local store is
        current. Mac-only work (app/iOS) is exempt: the Dell and Surface never
        take it, so their stores cannot hold a newer copy of that task.
        """
        if self.sync is None:
            return ""
        if task is not None and route_hosts_for_task(task) == ("mac",):
            return ""
        local = str(getattr(self.settings, "host", "mac") or "mac").strip().lower()
        # Job 392: a remote dispatch gates on its target host (its store and
        # claims are the launch authority); a local launch still gates on
        # every host, because any of them may hold the folded copy.
        if target is not None and str(target).strip().lower() == local:
            target = None
        try:
            if target is not None:
                try:
                    problems = list(self.sync.dispatch_gate(clock=self.clock, hosts=(target,)))
                except TypeError:
                    problems = list(self.sync.dispatch_gate(clock=self.clock))
            else:
                problems = list(self.sync.dispatch_gate(clock=self.clock))
        except Exception as exc:
            return (
                f"the cross-host state sync state is unreadable "
                f"({type(exc).__name__}: {exc}), so I will not dispatch from a possibly "
                "stale task store"
            )
        if not problems:
            return ""
        return (
            "the cross-host task and job state is not current ("
            + "; ".join(str(item) for item in problems)
            + "), so I will not dispatch from a possibly stale store"
        )

    # -- § staging: Curator fills his own queue (job 205) ----------------------

    def _host_owners(self) -> dict[str, str]:
        """Task id -> the host a launch marker says owns it (job 231).

        A task already dispatched to another host is not a candidate for this
        host's free slots, even while it still reads ``approved`` here. The
        marker is read, never inferred; a missing or unreadable ledger says
        nothing about ownership.

        Job 239: a peer ledger claim is recorded as a ``ledger_claim`` marker so
        later cycles agree without a second peer read. A real dispatch marker
        always wins, and a ledger-claim observation is trusted only inside the
        ledger's own cross-host window: a claim that stops being observed ages
        out, so a released claim cannot block a task for ever.
        """
        try:
            entries = self.updater.ledger.entries()
        except Exception:
            return {}
        # Job 277: the same shared read the fold refill uses, so the two
        # dispatch paths cannot disagree about who owns a task.
        return marker_owners(entries, now=self.clock())

    def _ownership_inputs(self) -> tuple[dict[str, str], dict[str, dict], list[str]]:
        """One read of the ownership evidence the dispatch paths share (job 277).

        The peer claims are read once (cached per host per cycle), each observed
        peer claim is recorded as a durable marker, and the owners are read
        after that so this cycle's observation counts. Both the fold refill and
        the staging pass call this, so neither can dispatch on a different
        picture of who owns a task.
        """
        ledger_claims, problems = self._ledger_claims()
        self._record_ledger_claim_markers(ledger_claims)
        return self._host_owners(), ledger_claims, problems

    def _ledger_claims(self) -> tuple[dict[str, dict], list[str]]:
        """Every host's live launch claim, read from its own ledger (job 239).

        Job 231's gap: ownership that existed only in a host's ledger was
        excluded only on that host. The local claims store and each peer's
        ``claims/`` directory are read here (one read-only probe per host per
        cycle) with the ledger source and the beat age, so the fill arithmetic
        can exclude the task on every host and the decision line names where the
        claim was read.

        A ledger that cannot be read is a named problem, never a confident
        "unowned"; the caller turns it into a named skip.
        """
        local = str(getattr(self.settings, "host", "mac") or "mac").strip().lower()
        # Job 277: the local half is the shared ownership read; only the peer
        # probe below stays the loop's own.
        rows, problems = claim_rows(self.claims, host=local, clock=self.clock)
        if self.remote is None:
            return rows, problems
        configured = getattr(self.remote, "hosts", None)
        if isinstance(configured, dict):
            peers = [name for name in BUILD_HOSTS if name in configured and name != local]
        else:
            peers = [name for name in BUILD_HOSTS if name != local]
        for host in peers:
            claims, problem = self._remote_claims(host)
            if claims is None:
                problems.append(
                    f"the launch claims on the {host} could not be read "
                    f"({problem or 'no reason recorded'})"
                )
                continue
            for raw in claims:
                if not isinstance(raw, dict):
                    continue
                task_id = _text(raw.get("task_id"))
                if not task_id or task_id in rows:
                    continue
                if str(raw.get("state") or CLAIM_LIVE) != CLAIM_LIVE:
                    continue
                beat = _stamp_epoch(raw.get("heartbeat_at") or raw.get("claimed_at"))
                rows[task_id] = {
                    "task_id": task_id,
                    "host": host,
                    "source": _text(raw.get("source")) or f"the {host} claims directory",
                    "state": CLAIM_LIVE,
                    "kind": _text(raw.get("kind")),
                    "owner": _text(raw.get("owner")),
                    "claimed_at": _text(raw.get("claimed_at")),
                    "age_seconds": max(0, int(self.clock() - beat)) if beat else None,
                }
        return rows, problems

    def _record_ledger_claim_markers(self, claims: dict[str, dict]) -> None:
        """Record each observed peer ledger claim as a sync marker (job 239).

        The claim file itself is never edited, moved or deleted: this only writes
        the observation into the loop's own ledger, so a later cycle still agrees
        about who owns the task. Only a task whose record still reads
        ``approved`` is marked (a terminal task never regresses), a real dispatch
        marker is never overwritten, and a dry run writes nothing.
        """
        if self.dry_run or not claims:
            return
        local = str(getattr(self.settings, "host", "mac") or "mac").strip().lower()
        for task_id, claim in claims.items():
            host = _text(claim.get("host"))
            if not host or host == local:
                continue
            try:
                task = self._task_store().load(task_id)
            except Exception:
                continue
            if str(getattr(task, "state", "") or "") != "approved":
                continue
            key = f"ledger_claim:{task_id}"
            try:
                existing = self.updater.ledger.get(key)
            except Exception:
                existing = {}
            current = _text(existing.get("host")) if isinstance(existing, dict) else ""
            if current and current != host:
                # Another host's observation is not overwritten; the ledger's
                # own rule is to honour what is already recorded.
                continue
            try:
                self.updater.ledger.mark(
                    key,
                    host=host,
                    source=_text(claim.get("source")),
                    owner=_text(claim.get("owner")),
                    kind=_text(claim.get("kind")),
                    claimed_at=_text(claim.get("claimed_at")),
                    age_seconds=claim.get("age_seconds"),
                    observed_at=now_iso(),
                    observed_epoch=self.clock(),
                )
            except OSError as exc:
                self._audit("ledger_write_failed", task=task_id, error=str(exc)[:300])

    def stage_next(self, *, launched: int = 0) -> dict:
        """Job 415 queue producer: COS keeps its own queue supplied.

        Vincent Dec 12 15:11 PT: quit puppeteering, COS self-launches and
        refills sustained. Each cycle, before the pickup, the producer
        (1) releases finished/idle/blocked-question slots, preserving the
        worktree under worktrees-held (never deleted), then (2) produces
        fresh approved supply until dispatchable approved work can fill the
        free slots plus the floor. Staged jobs are approved under the
        owner's standing direction (recorded on the task), so the pickup
        launches them the same cycle with no per-job tap and no manual
        refill. Stale strands do not count as supply.
        """
        at = now_iso()
        queuer = self.queuer
        if queuer is None:
            return {
                "at": at,
                "outcome": "unwired",
                "reason": "no queue hand is wired on this host, so Curator cannot stage a job here",
            }
        # The owner panel reads this record every cycle, even one that stages
        # nothing: who queued each item, from where and how long it has waited.
        feed_result = publish_queue(
            self.feed, queuer.store, queuer.tasks.store, now=self.clock()
        )
        limbo = self._limbo_state()
        if limbo.active:
            return {
                "at": at,
                "outcome": "held",
                "reason": "COS is in limbo: the queue is held, so nothing was staged",
                "feed": feed_result,
            }
        # Job 239: the peer ledgers, read once with source+age, and recorded as
        # durable sync markers so a later cycle agrees even if that host stops
        # answering. A ledger that cannot be read becomes a named skip below.
        # Job 277: the owners come from the same shared read the fold refill
        # uses, after the markers are written.
        host_owners, ledger_claims, claim_problems = self._ownership_inputs()
        try:
            usage = self._worktree_usage()
        except Exception as exc:
            return {
                "at": at,
                "outcome": "unreadable",
                "reason": (
                    "the worktree slots could not be read, so nothing was staged: "
                    f"{type(exc).__name__}: {exc}"[:300]
                ),
                "feed": feed_result,
            }
        host = str(getattr(self.settings, "host", "mac") or "mac").strip().lower()
        released = [] if self.dry_run else self._release_idle_slots()
        if released:
            try:
                usage = self._worktree_usage()
            except Exception:
                pass
        # Job 416: supply is fleet-wide. Release idle/stale remote slots
        # (preserved, working untouched) and count free slots on every
        # host, so a full Mac no longer starves an idle Dell/Surface.
        fleet_free, fleet_hosts, fleet_rows, remote_released = self._fleet_slots(
            host, usage=usage, launched=launched
        )
        if remote_released:
            released = released + remote_released
        produced: list[dict] = []
        last_staged: dict = {}
        outcome: dict = {}
        landed_probe = self._producer_landed_probe()
        for _ in range(TOTAL_WORKTREE_SLOTS + 2):
            outcome = self._produce_one(
                queuer=queuer, host=host, usage=usage, launched=launched,
                host_owners=host_owners, ledger_claims=ledger_claims,
                claim_problems=claim_problems,
                fleet_free_slots=fleet_free, fleet_hosts=fleet_hosts,
                landed_probe=landed_probe,
            )
            if outcome.get("outcome") in {"staged", "approved_waiting"}:
                produced.append(
                    {k: outcome.get(k) for k in ("outcome", "job_number", "task_id", "title", "state")}
                )
                last_staged = dict(outcome)
                continue
            break
        if produced:
            outcome["produced"] = produced
            outcome["supply_outcome"] = outcome.get("outcome")
            outcome.update({k: v for k, v in last_staged.items() if v is not None})
            outcome["outcome"] = "staged"
            outcome["reason"] = (
                f"producer supplied {len(produced)} approved job(s) under the "
                "standing direction; pickup launches without a per-job tap"
            )
        if released:
            outcome["released_slots"] = released
        if fleet_rows:
            outcome["fleet_slots"] = fleet_rows
        if produced:
            outcome["approval"] = self._stage_card({**outcome, **produced[-1]})
            # Read again now, so the panel shows the job the moment it exists.
            feed_result = publish_queue(
                self.feed, queuer.store, queuer.tasks.store, now=self.clock()
            )
        outcome["feed"] = feed_result
        if produced or released or outcome.get("outcome") not in {"filled", "no_slot"}:
            detail = {
                key: outcome.get(key)
                for key in (
                    "outcome",
                    "job_number",
                    "task_id",
                    "idea_id",
                    "origin",
                    "free_slots",
                    "fleet_hosts",
                    "supply_target",
                    "approved_eligible",
                    "reason",
                )
                if outcome.get(key) is not None
            }
            if outcome.get("fleet_slots"):
                detail["fleet"] = "; ".join(
                    f"{row.get('host')} used={row.get('used')}/{row.get('limit')} "
                    f"free={row.get('free')}"
                    + (f" ({row.get('reason')})" if row.get("reason") else "")
                    for row in outcome["fleet_slots"]
                    if isinstance(row, dict)
                )[:600]
            self._activity("self_stage", **detail)
            self._audit("self_stage", **detail)
        return outcome

    def _produce_one(self, *, queuer, host, usage, launched, host_owners, ledger_claims, claim_problems, fleet_free_slots=None, fleet_hosts=None, landed_probe=None) -> dict:
        """One producer pass: stage+standing-approve one job if supply is thin."""
        return stage_next_job(
            queuer=queuer,
            queue_store=queuer.store,
            tasks=queuer.tasks.store,
            ideas=queuer.ideas,
            host=host,
            max_worktrees=self.max_worktrees,
            usage=usage,
            launched=launched,
            dry_run=self.dry_run,
            now=self.clock(),
            jobs=self.jobs,
            host_owners=host_owners,
            ledger_claims=ledger_claims,
            claim_problems=claim_problems,
            auto_approve=True,
            fleet_free_slots=fleet_free_slots,
            fleet_hosts=fleet_hosts,
            landed_probe=landed_probe or self._producer_landed_probe(),
        )

    def _producer_landed_probe(self):
        """Job 417: git proof a strand already landed, for successor supply.

        Computed lazily (batch head once) and only called when Ideas are
        exhausted and a successor candidate is considered, so a filled
        queue pays no git probes. A branch at the batch tip proves nothing
        (job 222, via ``_landed_branch_head``).
        """
        cache: dict = {}

        def probe(task) -> bool:
            if "merged" not in cache:
                sha = (
                    batch_head(self._run, self.batch_worktree, self.batch_branch)
                    if self.batch_worktree is not None
                    else ""
                )
                cache["sha"] = sha
                # Job 453: one batch git call for all branches, not a
                # rev-parse+merge-base per approved task per producer pass.
                cache["merged"] = self._batch_merged_heads(sha)
            branch = str(getattr(task, "branch", "") or "")
            if not cache["merged"]:
                return bool(self._landed_branch_head(task, cache["sha"]))
            head = cache["merged"].get(branch, "")
            # Equal tip proves nothing (job 222); ancestor tip is landed.
            return bool(head) and head.lower() != str(cache["sha"]).lower()

        return probe

    def _fleet_slots(self, host: str, *, usage: int, launched: int = 0):
        """``(fleet_free, fleet_hosts, rows, remote_released)`` across hosts.

        Job 416: the Mac loop is the one producer for the fleet. Each
        remote host first releases idle/stale slots (worktrees preserved
        in worktrees-held, patch saved where feasible, working untouched),
        then its free count is limit minus the claim-aware effective
        usage. A host that cannot be read contributes zero free slots and
        a named row — never a guessed free slot. Releases run in parallel
        with a bounded timeout so the producer cannot eat the pickup
        reserve one slow host at a time. Off the Mac (or with no remote
        wired) this returns ``(None, [], [], [])`` and the producer keeps
        its local-only arithmetic.
        """
        if host != "mac" or self.remote is None:
            return None, [], [], []
        # Job 416c live root: stage_next runs after sync/candidates/clear
        # spent the pre-pickup budget, so _remote_claims was budget-
        # suppressed and cached unreadable for both peers — Dell/Surface
        # counted 0 free every cycle (fleet_hosts=["mac"] live) even with
        # Dell used=0. Fleet counting is pickup-critical and bounded to
        # the two peers, so it gets the pickup's refreshed allowance and
        # a fresh claims cache, exactly as pickup() itself does.
        self._in_producer = True
        self._peer_reads = 0
        self._remote_claims_cache = {}
        try:
            return self._fleet_slots_counted(host, usage=usage, launched=launched)
        finally:
            self._in_producer = False

    def _fleet_slots_counted(self, host: str, *, usage: int, launched: int = 0):
        configured = getattr(self.remote, "hosts", None)
        if isinstance(configured, dict):
            peers = [name for name in BUILD_HOSTS if name in configured and name != host]
        else:
            peers = [name for name in BUILD_HOSTS if name != host]
        effective, _claims, _problem = self._claim_slot_usage(host, usage)
        local_used = int(usage) if effective is None else int(effective)
        local_free = max(0, int(self.max_worktrees) - local_used - int(launched or 0))
        rows: list[dict] = [
            {"host": host, "used": local_used, "limit": int(self.max_worktrees),
             "free": local_free}
        ]
        fleet_free = local_free
        fleet_hosts = [host] if local_free else []
        released: list[dict] = []

        def release_one(peer: str):
            releaser = getattr(self.remote, "release_idle_slots", None)
            if not callable(releaser) or self.dry_run:
                return peer, None, ""
            try:
                return peer, *releaser(peer, timeout=25)
            except TypeError:
                try:
                    return peer, *releaser(peer)
                except Exception as exc:
                    return peer, None, f"{type(exc).__name__}: {exc}"[:300]
            except Exception as exc:
                return peer, None, f"{type(exc).__name__}: {exc}"[:300]

        results: dict[str, tuple] = {}
        if peers:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=len(peers)) as pool:
                for peer, payload, why in pool.map(release_one, peers):
                    results[peer] = (payload, why)
        for peer in peers:
            limit = WORKTREE_SLOTS_PER_HOST.get(peer, 0)
            payload, why = results.get(peer, (None, ""))
            count = None
            if isinstance(payload, dict) and isinstance(payload.get("used"), int):
                count = int(payload["used"])
                for row in payload.get("released") or []:
                    if isinstance(row, dict):
                        entry = {"host": peer, **row}
                        released.append(entry)
                        self._activity("producer_slot_released", **entry)
                        self._audit("producer_slot_released", **entry)
            else:
                release_why = why
                reader = getattr(self.remote, "slot_usage", None)
                if callable(reader):
                    try:
                        count, why = reader(peer, timeout=15)
                    except TypeError:
                        count, why = reader(peer)
                    except Exception as exc:
                        count, why = None, f"{type(exc).__name__}: {exc}"[:300]
                if release_why:
                    why = f"slot release failed: {release_why}"[:300]
            if count is None:
                rows.append({"host": peer, "used": None, "limit": limit, "free": 0,
                             "reason": str(why or "slot count unreadable")[:300]})
                continue
            effective, claims, problem = self._claim_slot_usage(peer, int(count))
            if effective is None:
                rows.append({"host": peer, "used": None, "limit": limit, "free": 0,
                             "reason": str(problem)[:300]})
                continue
            free = max(0, limit - int(effective))
            row = {"host": peer, "used": int(effective), "limit": limit,
                   "free": free, "claims": claims}
            if why:
                row["reason"] = str(why)[:300]
            rows.append(row)
            fleet_free += free
            if free:
                fleet_hosts.append(peer)
        return fleet_free, fleet_hosts, rows, released

    def _driver_pids(self, job_id: str, job) -> list[int]:
        """Pids named for this job by slot/launch claims and the suite gate.

        Read-only and best-effort: an unreadable record contributes no pid
        (the other guards still apply), never a guessed one.
        """
        pids: list[int] = []
        try:
            slot = self.jobs.load_slot(job_id)
            if int(getattr(slot, "pid", 0) or 0):
                pids.append(int(slot.pid))
        except Exception:
            pass
        try:
            spec = getattr(job, "spec", None) or {}
            task_id = str(spec.get("task_id") or "") if isinstance(spec, dict) else ""
            if task_id:
                claim = self.claims.load(task_id)
                if claim is not None and int(getattr(claim, "pid", 0) or 0):
                    if not getattr(claim, "job_id", "") or claim.job_id == job_id:
                        pids.append(int(claim.pid))
        except Exception:
            pass
        try:
            gate_dir = Path(str(self.settings.data_dir)) / "gate"
            records = [gate_dir / "owner.json"]
            queue = gate_dir / "queue"
            if queue.is_dir():
                records.extend(sorted(queue.glob("*.json")))
            for record_path in records:
                try:
                    record = json.loads(record_path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(record, dict) and record.get("job") == job_id:
                    pid = int(record.get("pid") or 0)
                    if pid:
                        pids.append(pid)
        except Exception:
            pass
        return sorted(set(pids))

    def _release_idle_slots(self) -> list[dict]:
        """Free slots held by finished/idle/blocked Dan sessions, preserving work.

        A worktree counts against the slot limit forever until something moves
        it; an idle prompt, a blocked question, or an absent session will never
        commit on its own. The producer saves a patch, moves the whole worktree
        under worktrees-held (never deletes), and drains the idle pane, so the
        pickup can refill the slot this cycle. A working pane is never touched.
        """
        released: list[dict] = []
        try:
            root = Path(str(self.settings.worktree_root))
            entries = sorted(root.iterdir())
        except Exception:
            return released
        batch = Path(str(self.batch_worktree)) if self.batch_worktree else None
        held_root = root.parent / "worktrees-held"
        for entry in entries:
            if not entry.is_dir() or not entry.name.startswith("j-"):
                continue
            if batch is not None and entry.resolve() == batch.resolve():
                continue
            job_id = entry.name
            try:
                job = next((j for j in self.jobs.all() if j.job_id == job_id), None)
            except Exception:
                job = None
            if job is None:
                continue
            # Job 541: never move a tree its manager may still be in.
            slot_state = ""
            probe = getattr(self.jobs, "slot_state", None)
            if callable(probe):
                try:
                    slot_state = str(probe(job_id))
                except Exception:
                    slot_state = "blocked"
            guard = worktree_release_guard(
                job, now=self.clock(), slot_state=slot_state,
                driver_pids=self._driver_pids(job_id, job),
            )
            if guard:
                self._audit(
                    "producer_slot_release_held", job_id=job_id, reason=guard
                )
                continue
            try:
                if self.clock() - entry.stat().st_mtime < 120:
                    continue
            except Exception:
                continue
            builder = self._builder_state(job_id)
            pane = builder.get("pane", "")
            if pane == "working":
                continue
            reason = ""
            if pane == "idle":
                reason = "builder returned to its prompt (idle) without freeing the slot"
            elif pane == "absent":
                reason = "no builder session holds this worktree"
            elif pane == "unknown":
                text = (
                    self._run(
                        ("tmux", "-L", TMUX_SOCKET, "capture-pane", "-p", "-t", f"fb-{job_id}"),
                        timeout=15,
                    ).stdout
                    or ""
                ).casefold()
                if "some questions for you" in text or "cannot commit" in text:
                    reason = "builder is blocked on a question and cannot commit"
            if not reason:
                continue
            stamp = int(self.clock())
            held = held_root / f"{job_id}-producer-{stamp}"
            patch = held_root / f"{job_id}-producer-{stamp}.patch"
            try:
                held_root.mkdir(parents=True, exist_ok=True)
                diff = self._run(("git", "-C", str(entry), "diff", "HEAD"), timeout=30)
                status = self._run(
                    ("git", "-C", str(entry), "status", "--porcelain"), timeout=30
                )
                patch.write_text(
                    f"# producer slot release {job_id}: {reason}\n"
                    f"# status:\n{status.stdout or ''}\n{diff.stdout or ''}",
                    encoding="utf-8",
                )
                if builder.get("alive"):
                    self._run(
                        ("tmux", "-L", TMUX_SOCKET, "kill-session", "-t", f"fb-{job_id}"),
                        timeout=15,
                    )
                entry.rename(held)
            except Exception as exc:
                released.append(
                    {"job_id": job_id, "released": False, "reason": f"{type(exc).__name__}: {exc}"[:300]}
                )
                continue
            row = {
                "job_id": job_id,
                "released": True,
                "pane": pane,
                "reason": reason,
                "held": str(held),
                "patch": str(patch),
            }
            released.append(row)
            self._activity("producer_slot_released", **row)
            self._audit("producer_slot_released", **row)
        return released

    def _stage_card(self, staged: dict) -> dict:
        """One plain-language Approvals card: name, why and ETA. Never a tap."""
        name = _text(staged.get("title")) or "the next job"
        source = _text(staged.get("source")) or "his own queue"
        eta = _text(staged.get("eta")) or "next up"
        summary = _compact(
            f"{name} — produced by Curator from {source}. ETA: {eta}. "
            "Approved under your standing direction; loop launches it itself.",
            480,
        )
        return self._surface(
            key=f"stage:{_text(staged.get('task_id'))}",
            summary=summary,
            task_id=_text(staged.get("task_id")),
            branch=_text(staged.get("branch")),
        )

    def _batch_merged_heads(self, batch_sha: str, branches=()) -> dict:
        """One git call for every merged branch tip (job 453).

        Per-candidate rev-parse + merge-base probes over ~136 approved
        tasks were the pickup's 76-89s. ``git branch --merged`` answers
        all of them at once; branches not listed are not merged ("").
        """
        heads: dict[str, str] = {str(b): "" for b in branches if str(b)}
        if self.batch_worktree is None or not batch_sha:
            return heads
        try:
            result = self._run(
                ("git", "branch", "--merged", batch_sha,
                 "--format=%(refname:short) %(objectname)"),
                cwd=self.batch_worktree, timeout=30,
            )
        except Exception:
            return heads
        if not getattr(result, "ok", False):
            return {}
        lines = (getattr(result, "stdout", "") or "").splitlines()
        if not lines:
            # A real repo always lists at least the batch branch merged
            # into itself; empty output is a failed probe, not proof that
            # nothing merged. Return no cache so per-task probes decide.
            return {}
        for line in lines:
            parts = line.strip().split()
            if len(parts) == 2:
                heads[parts[0]] = parts[1]
        return heads

    def pickup(self) -> list[dict]:
        """Melisa-routed (518): the pre-Melisa loop orders nothing.

        Approved supply is handed to per-device Melisa, who pulls and orders
        Dan herself. This step only names that routing; it launches nothing.
        """
        decision = {"at": now_iso(), "task_id": "", "name": "", "action": "melisa-routed",
                    "source": "approved task store",
                    "reason": "ordering routes through Melisa: she pulls the approved list and orders Dan; the loop launches nothing"}
        return self._record_decisions([decision])

    def _pickup_pre_melisa_retired(self) -> list[dict]:
        """Launch approved tasks Curator may start, in queue order.

        Job 416: bounded multi-launch. One launch per cycle filled the
        Mac over three cycles and never reached the Dell/Surface; the
        pickup now keeps offering candidates until the fleet bound
        (``TOTAL_WORKTREE_SLOTS`` launches) or the queue is exhausted.
        Per-host slot limits still gate every launch, and launches this
        pickup are counted per host so a host cannot be overfilled
        before its new worktree/claim is visible.
        """
        decisions: list[dict] = []
        self._pickup_launched_by_host = {}
        self._pickup_baseline_by_host = {}
        self._claim_counted_tasks = {}
        self._claim_slot_names = {}
        # Job 253 (Mac 246 keep-both): one branch ancestry probe per pass, not
        # one per candidate.
        self._merged_heads = {}
        # Job 254: the pickup always gets a full peer-read allowance and fresh
        # per-cycle caches, so the bounded observation phase can never leave the
        # dispatch reading a stale "unreadable" answer from its own budget.
        self._in_pickup = True
        self._peer_reads = 0
        self._peer_suppressed = 0
        self._remote_cache = {}
        self._remote_claims_cache = {}
        self._claim_counted_tasks = {}
        self._claim_slot_names = {}
        # Job 461: host facts are probed once per pickup (see _select_host).
        self._host_selection_cache = {}
        try:
            # Job 135: Curator's own queue order — priority first, then age. A
            # task with no priority keeps the old creation-time order.
            approved = queue_order(
                [
                    task
                    for task in self._task_store().all()
                    if str(task.state) == "approved"
                ]
            )
        except Exception as exc:
            self._audit("task_store_unreadable", error=f"{type(exc).__name__}: {exc}"[:600])
            return self._record_decisions(
                [
                    {
                        "at": now_iso(),
                        "task_id": "",
                        "name": "",
                        "action": "idle",
                        "source": "approved task store",
                        "age_text": "unknown",
                        "hosts": [],
                        "reason": f"the task store is not readable: {exc}",
                    }
                ]
            )
        if not approved:
            # Job 226: a free slot with no candidate is a quoted decision, not
            # silence. The line names the empty store and the read time.
            reason = (
                "no approved candidate is in the task store, so there is nothing "
                f"to dispatch and no free slot could be filled (read at {now_iso()})"
            )
            self._record_decisions(
                [
                    {
                        "at": now_iso(),
                        "task_id": "",
                        "name": "no candidate",
                        "action": "idle",
                        "source": "approved task store",
                        "age_text": "unknown",
                        "hosts": [],
                        "reason": reason,
                        "line": idle_line(at=now_iso(), reason=reason),
                        "custom_line": True,
                    }
                ]
            )
            return decisions
        limbo = self._limbo_state()
        if limbo.active:
            # Job 174: limbo pauses launches, not the loop. The queue is held,
            # no slot is claimed, and the decision says why in the record.
            task = approved[0]
            since = (
                f"since {limbo.entered_at}"
                if limbo.entered_at
                else (limbo.reason or "for an unknown reason")
            )
            decision = {
                "at": now_iso(),
                "task_id": _text(getattr(task, "task_id", "")),
                "name": job_name(task),
                "action": "limbo",
                "reason": (
                    f"COS is in limbo {since}: no job launches until clock-in "
                    "or 'curator-team limbo resume'"
                ),
            }
            annotate_decision(decision, task, now=self.clock())
            attach_record(decision, task)
            self._pickup_audit(decision)
            return self._record_decisions([decision])
        day = self._day_state()
        if day is None:
            task = approved[0]
            decision = {
                "at": now_iso(),
                "task_id": _text(getattr(task, "task_id", "")),
                "name": job_name(task),
                "action": "skip",
                "reason": (
                    "the day state is not readable, so no new job launches until "
                    "it is fixed"
                ),
            }
            annotate_decision(decision, task, now=self.clock())
            attach_record(decision, task)
            self._pickup_audit(decision)
            return self._record_decisions([decision])
        # Job 207: a clock-out does NOT hold the queue. Vincent's answered policy
        # is that work continues — the task list, teams, build slots (new jobs in
        # queue order), scheduled tasks and auditing. Only limbo above holds
        # launches, and an unreadable day state fails closed before this point.
        usage = self._worktree_usage()
        # Job 148: the fold checks read the whole store and the batch head once
        # per pass, so every task in the queue is judged against the same facts.
        records = list(self.jobs.all())
        batch_sha = (
            batch_head(self._run, self.batch_worktree, self.batch_branch)
            if self.batch_worktree is not None
            else ""
        )
        # Job 453: one batch git probe, not one per candidate.
        self._merged_heads = self._batch_merged_heads(
            batch_sha, [_text(getattr(t, "branch", "")) for t in approved]
        )
        # Job 452: canonical jobs before successor copies, whatever the
        # old priority-90 queue entries say; dedupe below then keeps the
        # canonical and names the copies duplicate-root.
        # Job 453: proven-dead canonicals (landed branch, terminal strand)
        # go to the tail so fresh/retryable work launches first instead of
        # waiting behind 34 stale-terminal scans (cycle 329 launch 0). One
        # records index for the whole pickup, not a rescan per candidate.
        related_by_task = records_by_task(records)
        # Job 467: fresh-first ordering. Cycles 359-368 (launch 0, wait
        # 83-105) offered old already-building/skip-repeat canonicals
        # first; each paid full _pickup_one remote/claim probes, the 30s
        # scan cap broke, and fresh supply at the tail (460/463/464/
        # 467/468/469) was never offered. The fixes for scan cost were
        # behind the scan. Now, within explicit priority (which still
        # wins) and behind the successor/landed/terminal tail demotion:
        # class 0 = never-attempted canonicals; class 1 = 462-adoptable
        # blocked_waiting records (live cycle 371: adoptable-old age order
        # alone still starved the fresh tail behind dozens of blocked
        # records); class 2 = old candidates skipped/not reached for
        # PICKUP_RISE_AFTER_CYCLES cycles (no starvation); class 3 = old
        # already-attempted canonicals. Age order (the
        # queue_order input) is preserved within each class.
        wait_counts = self._pickup_wait_counts()

        def _pickup_class(t):
            related = related_by_task.get(_text(getattr(t, "task_id", "")), [])
            if not related:
                return 0
            if latest_blocked_report(related[-1]):
                return 1
            if int(wait_counts.get(_text(getattr(t, "task_id", "")), 0) or 0) >= PICKUP_RISE_AFTER_CYCLES:
                return 2
            return 3

        def _pickup_order(item):
            index, t = item
            successor = _text(getattr(t, "title", "")).casefold().startswith(
                "successor gate-prep:"
            )
            branch = _text(getattr(t, "branch", ""))
            head = (self._merged_heads or {}).get(branch, "")
            landed = bool(head and batch_sha and head != batch_sha)
            related = related_by_task.get(_text(getattr(t, "task_id", "")), [])
            terminal = bool(related) and job_strand_kind(related[-1]) == "terminal"
            priority = int(getattr(t, "queue_priority", 0) or 0)
            return (bool(successor or landed or terminal), -priority,
                    _pickup_class(t), index)

        approved = [t for _, t in sorted(enumerate(approved), key=_pickup_order)]
        pickup_class_by_task = {
            _text(getattr(t, "task_id", "")): _pickup_class(t) for t in approved
        }
        launched_this_pickup = 0
        seen_roots: set[str] = set()
        scan_capped = False
        pickup_started = float(self.clock())
        for task in approved:
            if launched_this_pickup >= TOTAL_WORKTREE_SLOTS:
                break
            # Job 452: one dispatchable canonical per normalized root.
            # Successor copies of a root already offered this cycle are a
            # named duplicate skip with no git/remote probes.
            root = normalized_root(_text(getattr(task, "title", "")))
            is_successor = _text(getattr(task, "title", "")).casefold().startswith(
                "successor gate-prep:"
            )
            if is_successor and root and root in seen_roots:
                decision = {
                    "at": now_iso(),
                    "task_id": _text(getattr(task, "task_id", "")),
                    "name": job_name(task),
                    "branch": _text(getattr(task, "branch", "")),
                    "action": "skip",
                    "skip": "duplicate-root",
                    "code": "duplicate-root",
                    "reason": (
                        "a canonical job for this normalized root was already "
                        "offered this cycle; duplicate successor copies are "
                        "not dispatchable supply"
                    ),
                }
                annotate_decision(decision, task, now=self.clock())
                self._pickup_audit(decision)
                decisions.append(decision)
                continue
            if root:
                seen_roots.add(root)
            # Job 453: proven-dead tail is a cheap named skip, no probes.
            # _pickup_one on 42 landed/terminal canonicals cost ~0.55s
            # each in cycle 331; candidates/converge own their resolution.
            _branch = _text(getattr(task, "branch", ""))
            _head = self._merged_heads.get(_branch, "")
            _related = related_by_task.get(_text(getattr(task, "task_id", "")), [])
            _dead_code = ""
            _dead_reason = ""
            if _head and batch_sha and _head != batch_sha:
                _dead_code = "landed-branch"
                _dead_reason = f"branch {_branch!r} tip {_head[:12]} is already an ancestor of the batch head {batch_sha[:12]}; landed work is not dispatchable supply"
            elif _related and job_strand_kind(_related[-1]) == "terminal":
                _dead_code = STALE_STRAND_TERMINAL_CODE
                _dead_reason = f"{_related[-1].job_id} is a proven terminal strand ({_related[-1].state}); terminal strands are not dispatchable supply and spawn no successor"
            if _dead_code:
                # Job 405: a proven-dead strand's task leaves ``approved`` once,
                # with its reason in the history, so the queue never keeps
                # reading it as supply (cycle 150: 27 strands, launch 0).
                answer = self._terminal_strand_answer(
                    task,
                    _dead_code,
                    job_id=_text(_related[-1].job_id) if _related else "",
                )
                if answer.get("applied"):
                    _dead_reason += (
                        f"; the task was moved out of approved to {answer['state']} "
                        "with the reason in its history (no record was deleted)"
                    )
                decision = {
                    "at": now_iso(),
                    "task_id": _text(getattr(task, "task_id", "")),
                    "name": job_name(task),
                    "branch": _branch,
                    "action": "skip",
                    "skip": _dead_code,
                    "code": _dead_code,
                    "reason": _dead_reason,
                }
                annotate_decision(decision, task, now=self.clock())
                self._pickup_audit(decision)
                decisions.append(decision)
                continue
            # Job 467 cheap pre-skip: a canonical whose latest related
            # record is already dispatched/running (not a 462-adoptable
            # blocked record or a resumable strand) is a named
            # already-building skip from the records index alone, zero
            # remote/claim/git probes, and does not consume the scan cap.
            # Candidates/converge own its resolution.
            if _related and not latest_blocked_report(_related[-1]):
                _latest = _related[-1]
                _reports = [i for i in (getattr(_latest, "reports", []) or [])
                            if isinstance(i, dict)]
                _outcome = _text((_reports[-1] if _reports else {}).get("outcome"))
                # Stack integration (405+467): only a *live* build gets the
                # cheap skip. A non-live active record is a stale strand;
                # it must reach _pickup_one so the bounded stale-strand
                # passes (285/405) can name it terminal and end its task,
                # instead of reading already-building for ever.
                try:
                    _live_build = job_is_live(_latest, jobs=self.jobs)
                except Exception:
                    _live_build = True
                if (_live_build
                        and _text(getattr(_latest, "state", "")) in ACTIVE_STATES
                        and _outcome not in RESUME_OUTCOMES):
                    decision = {
                        "at": now_iso(),
                        "task_id": _text(getattr(task, "task_id", "")),
                        "name": job_name(task), "branch": _branch,
                        "action": "skip", "skip": "already-building",
                        "code": "already-building",
                        "reason": (
                            f"already dispatched as {_latest.job_id} "
                            f"({_latest.state}); waiting for it to run or fold "
                            "(records-index skip, no remote probes)"),
                    }
                    annotate_decision(decision, task, now=self.clock())
                    self._pickup_audit(decision)
                    decisions.append(decision)
                    continue
            # Job 453 hard pickup scan budget: fresh-first ordering means
            # launchable work is offered early; a scan past 30s (or the
            # cycle budget, if smaller) defers the tail by name instead
            # of probing every remote gate for 53-89s (cycles 324-331).
            if (
                self.cycle_budget_seconds > 0
                and float(self.clock()) - pickup_started
                > min(30.0, float(self.cycle_budget_seconds))
            ):
                scan_capped = True
                break
            decision = self._pickup_one(
                task,
                usage=usage,
                records=records,
                batch_sha=batch_sha,
                related_records=related_by_task.get(
                    _text(getattr(task, "task_id", "")), []
                ),
            )
            decisions.append(decision)
            if decision["action"] in {"launch", "would_launch"}:
                launched_this_pickup += 1
                host_name = _text(decision.get("host")) or str(
                    getattr(self.settings, "host", "mac") or "mac"
                ).strip().lower()
                self._pickup_launched_by_host[host_name] = (
                    self._pickup_launched_by_host.get(host_name, 0) + 1
                )
        # Job 226: every candidate gets a line, including the ones this cycle
        # never reached because the launch bound was spent. They are added
        # to the app-readable journal only.
        offered = {_text(decision.get("task_id")) for decision in decisions}
        not_reached = [t for t in approved
                       if _text(getattr(t, "task_id", ""))
                       and _text(getattr(t, "task_id", "")) not in offered]
        fresh_not_reached = sum(
            1 for t in not_reached
            if pickup_class_by_task.get(_text(getattr(t, "task_id", ""))) == 0)
        # Job 467: the wait reason tells the truth. Bounded-launches
        # wording only when the launch bound was actually spent; a scan
        # cap names itself and how many fresh candidates it starved.
        if launched_this_pickup >= TOTAL_WORKTREE_SLOTS:
            wait_reason = ("not offered this cycle: the bounded launches for "
                           "this cycle were spent on earlier approved candidates")
        elif scan_capped:
            wait_reason = (
                "not offered this cycle: the pickup scan cap was reached "
                f"after {float(self.clock()) - pickup_started:.0f}s with "
                f"{launched_this_pickup} launch(es) spent; "
                f"{fresh_not_reached} fresh candidate(s) were not reached")
        else:
            wait_reason = ("not offered this cycle: earlier approved candidates "
                           f"were offered first ({launched_this_pickup} launch(es) spent)")
        for task in not_reached:
            remaining = {"at": now_iso(),
                         "task_id": _text(getattr(task, "task_id", "")),
                         "name": job_name(task), "action": "wait",
                         "reason": wait_reason}
            annotate_decision(remaining, task, now=self.clock())
            self._record_decisions([remaining])
        self._remember_pickup_waits(wait_counts, approved=approved,
                                    decisions=decisions, not_reached=not_reached)
        return self._record_decisions(decisions)

    # -- job 467/468 helpers ------------------------------------------------

    def _pickup_wait_counts(self) -> dict:
        store = getattr(self, "reconciled", None)
        if store is None:
            return {}
        try:
            entry = store.seen("pickup_wait_counts") or {}
        except Exception:
            return {}
        counts = entry.get("counts") if isinstance(entry, dict) else None
        return dict(counts) if isinstance(counts, dict) else {}

    def _remember_pickup_waits(self, counts, *, approved, decisions, not_reached):
        """One store write per pickup: waits/skips rise, launches reset."""
        store = getattr(self, "reconciled", None)
        if store is None:
            return
        approved_ids = {_text(getattr(t, "task_id", "")) for t in approved}
        counts = {k: int(v or 0) for k, v in dict(counts or {}).items()
                  if k in approved_ids}
        for task in not_reached:
            tid = _text(getattr(task, "task_id", ""))
            counts[tid] = counts.get(tid, 0) + 1
        for decision in decisions:
            tid = _text(decision.get("task_id"))
            if not tid:
                continue
            if decision.get("action") in {"launch", "would_launch"}:
                counts.pop(tid, None)
            elif decision.get("code") == "already-building":
                counts[tid] = counts.get(tid, 0) + 1
        try:
            store.remember("pickup_wait_counts", counts=counts)
        except Exception:
            pass

    def _cooldown_now(self) -> float:
        clock = getattr(self, "clock", None)
        try:
            return float(clock()) if callable(clock) else time.time()
        except Exception:
            return time.time()

    def _cooldown_entry(self, key: str) -> dict:
        cache = getattr(self, "_host_cooldown_cache", None)
        if cache is None:
            cache = self._host_cooldown_cache = {}
        if key not in cache:
            entry, store = {}, getattr(self, "reconciled", None)
            if store is not None:
                try:
                    entry = store.seen(key) or {}
                except Exception:
                    entry = {}
            cache[key] = dict(entry) if isinstance(entry, dict) else {}
        return dict(cache[key])

    def _cooldown_store(self, key: str, entry: dict) -> None:
        cache = getattr(self, "_host_cooldown_cache", None)
        if cache is None:
            cache = self._host_cooldown_cache = {}
        cache[key] = dict(entry)
        store = getattr(self, "reconciled", None)
        if store is not None:
            try:
                store.remember(key, **entry)
            except Exception:
                pass

    def _host_cooldown(self, host: str, task_id: str = "") -> dict:
        """Cooled state for ``host`` (and this task on it), job 468."""
        now = self._cooldown_now()
        state = _host_cooldown_state(
            self._cooldown_entry(_host_cooldown_key(host)), now=now)
        if task_id:
            task_state = _task_cooldown_state(
                self._cooldown_entry(_task_cooldown_key(host, task_id)), now=now)
            if task_state["cooled"] and (
                    not state["cooled"]
                    or task_state["remaining_seconds"] > state["remaining_seconds"]):
                return dict(task_state, task_cooldown=True)
            state = dict(state)
            state["half_open"] = bool(state.get("half_open")
                                      or task_state.get("half_open"))
        return state

    def _record_host_failure(self, host, *, kind="dispatch", task_id="") -> dict:
        host = _text(host).lower()
        if not host:
            return {}
        now = self._cooldown_now()
        entry = _record_cooldown_failure(
            self._cooldown_entry(_host_cooldown_key(host)),
            now=now, kind=kind, task_id=task_id)
        self._cooldown_store(_host_cooldown_key(host), entry)
        if task_id:
            self._cooldown_store(
                _task_cooldown_key(host, task_id),
                _record_task_cooldown_failure(
                    self._cooldown_entry(_task_cooldown_key(host, task_id)),
                    now=now, kind=kind))
        state = _host_cooldown_state(entry, now=now)
        audit = getattr(self, "_audit", None)
        if callable(audit):
            try:
                audit("host_cooldown_failure", host=host, kind=kind,
                      task=task_id, failures=state["failures"],
                      cooled=state["cooled"],
                      remaining_seconds=state["remaining_seconds"])
            except Exception:
                pass
        return state

    def _record_host_success(self, host, *, task_id="") -> None:
        host = _text(host).lower()
        if not host:
            return
        now = self._cooldown_now()
        self._cooldown_store(_host_cooldown_key(host), _record_cooldown_success(
            self._cooldown_entry(_host_cooldown_key(host)), now=now))
        if task_id:
            self._cooldown_store(
                _task_cooldown_key(host, task_id),
                _record_cooldown_success(
                    self._cooldown_entry(_task_cooldown_key(host, task_id)),
                    now=now))

    def _stale_strand_attempt(self, record) -> dict:
        """Job 285: count the passes a non-live strand has read the same state.

        The COUNT is only advanced for a record that is not live (no active state
        with a live slot claim, and not folded): a live build is never declared
        stale. The answer is persisted in the bounded reconciliation store, keyed
        by job and state, so it survives a restart and starts fresh when the
        record changes state. Past ``stale_strand_max_passes`` the pickup names
        the strand terminal instead of waiting on it for ever.
        """
        job_id = _text(getattr(record, "job_id", ""))
        state = _text(getattr(record, "state", "")) or "unknown"
        try:
            live = job_is_live(record, jobs=self.jobs)
        except Exception:  # an unprovable record is never declared stale
            live = True
        if live:
            return {"passes": 0, "terminal": False, "live": True}
        key = f"stale-strand:{job_id}:{state}"
        entry: dict = {}
        try:
            entry = self.reconciled.seen(key)
        except Exception:
            entry = {}
        passes = int(entry.get("passes") or 0) + 1
        terminal = passes > self.stale_strand_max_passes
        try:
            self.reconciled.remember(
                key, passes=passes, job=job_id, state=state, terminal=terminal
            )
        except OSError:
            pass
        if terminal and not bool(entry.get("terminal")):
            detail = (
                f"{job_id} read {state} on {passes} passes with no live claim, no "
                "live session and no resumable strand; it is named terminal, not "
                "waiting"
            )
            self._audit(STALE_STRAND_TERMINAL_CODE, job=job_id, state=state, passes=passes, reason=detail)
            self._activity(STALE_STRAND_TERMINAL_CODE, job=job_id, state=state, passes=passes)
        return {"passes": passes, "terminal": terminal, "live": False}

    def _terminal_block(self, task_id: str) -> dict:
        """The task's terminal attempt record, or {}; never fails the pickup."""
        try:
            return self.attempts.terminal_for(task_id)
        except Exception:
            return {}

    def _terminal_strand_adoptable(self, task, terminal: dict, batch_sha: str) -> bool:
        """True for an empty adoptable branch the manager may now adopt.

        Job 216: a terminal ``branch_exists`` record normally keeps the loop
        from relaunching (job 188), but the pre-199 201 strand had no claim file,
        the branch was still there, and it held no commit that was not already on
        the batch. The manager adopts it once instead of blocking it for ever.

        Job 222: a *released* claim is the 214 shape, not a reason to skip. Job
        199 wrote and released its claim before the run blocked ``branch_exists``;
        the branch is clean and empty, so the manager may still adopt it. Only a
        live claim keeps the job 188 skip, and a missing branch or unreadable git
        still keeps it too.
        """
        task_id = _text(getattr(task, "task_id", ""))
        branch = _text(getattr(task, "branch", ""))
        code = _text(terminal.get("code"))
        if code not in {"branch_exists", "branch_owned"}:
            return False
        if not task_id or not branch or self.batch_worktree is None or not batch_sha:
            return False
        try:
            claim = self.claims.load(task_id)
        except Exception:
            return False
        if claim is not None and claim.state == CLAIM_LIVE:
            return False
        resolved = self._run(
            ("git", "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}"),
            cwd=self.batch_worktree,
            timeout=60,
        )
        if not resolved.ok or not (resolved.stdout or "").strip():
            return False
        counted = self._run(
            ("git", "rev-list", "--count", f"{batch_sha}..{branch}"),
            cwd=self.batch_worktree,
            timeout=60,
        )
        try:
            count = int((counted.stdout or "").strip())
        except ValueError:
            return False
        return bool(counted.ok) and count == 0

    def _landed_branch_head(self, task, batch_sha: str) -> str:
        """The branch head when git proves committed work landed, else "".

        Job 222: a branch that sits exactly at the live batch head holds no
        commit of its own, so it proves nothing about work landing — the 214
        strand and every prompt-not-ready job look exactly like that. Landed
        means an ancestor that is behind the batch (or a folded record, which
        ``task_resolution`` already reads).
        """
        branch = _text(getattr(task, "branch", ""))
        task_id = _text(getattr(task, "task_id", ""))
        if self._merged_heads is not None and branch in self._merged_heads:
            head = _text(self._merged_heads.get(branch))
            # Job 468: a batched answer is only containment; the branch tip
            # must still hold a commit of its own that cites this task.
            if head and not landed_work_proven(
                head,
                run=self._run,
                batch_worktree=self.batch_worktree,
                batch_sha=batch_sha,
                cites=(task_id,),
            ):
                return ""
        else:
            head = task_branch_merged(
                branch,
                run=self._run,
                batch_worktree=self.batch_worktree,
                batch_branch=self.batch_branch,
                batch_sha=batch_sha,
            )
        if head and batch_sha and head == batch_sha:
            return ""
        return head

    def _resumable_strand(self, task, related: list) -> bool:
        """True when the latest job is a pre-build stop the loop may resume.

        Job 222: a job whose prompt never appeared (or that went idle, was
        interrupted, or could not start its session) is not "already dispatched"
        for ever. Its own worktree still holds the branch, and the manager's
        bounded resume re-enters that same worktree and session with no new job
        and no second Dan. A branch that is gone, or a latest report that is not
        one of those outcomes, keeps the job 188 skip.
        """
        latest = related[-1] if related else None
        if latest is None:
            return False
        reports = [
            item
            for item in (getattr(latest, "reports", []) or [])
            if isinstance(item, dict)
        ]
        outcome = str((reports[-1] if reports else {}).get("outcome") or "")
        # Job 451: a transient blocked_waiting canonical (worktree_limit /
        # slot_held) is retryable itself; the manager attempt gate paces it
        # with backoff. It must never read as already-dispatched forever
        # while a successor copy is spawned to block the same way.
        if outcome == "blocked_waiting":
            code = str((reports[-1] if reports else {}).get("blocker_code") or "")
            return code in {"worktree_limit", "slot_held", "session_not_ready", ""}
        if outcome not in RESUME_OUTCOMES:
            return False
        branch = _text(getattr(task, "branch", ""))
        if not branch:
            return False
        for root in (
            _text(getattr(latest, "worktree", "")),
            _text(self.batch_worktree),
        ):
            if not root:
                continue
            try:
                resolved = self._run(
                    ("git", "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}"),
                    cwd=root,
                    timeout=60,
                )
            except Exception:
                continue
            if resolved.ok and (resolved.stdout or "").strip():
                return True
        return False

    def _fold_skip_decision(
        self, task, related, decision: dict, *, batch_sha: str, resuming: bool
    ):
        """Job 243: the named skip when the task's work already landed, else None.

        Read from the task's own job records and git's batch ancestry only, so
        the same cycle answer repeats on every cycle: never a dispatch, never a
        new job record, never a Dan session, never a claim. A resumable pre-build
        strand (job 222) is passed through unless a folded record names the task.
        """
        fold_skip = folded_task_skip(
            task,
            related,
            run=self._run,
            batch_worktree=self.batch_worktree,
            batch_branch=self.batch_branch,
            batch_sha=batch_sha,
            source=str(getattr(self.jobs, "directory", "") or ""),
            resumable=resuming,
            now=self.clock(),
            merged_heads=self._merged_heads,
        )
        if not fold_skip["skip"]:
            return None
        decision.update(
            action="skip",
            reason=fold_skip["reason"],
            skip=fold_skip["code"],
            skip_evidence=fold_skip["evidence"],
        )
        self._pickup_audit(decision)
        return decision

    def _pickup_one(self, task, *, usage: int, records=None, batch_sha: str = "", related_records=None) -> dict:
        task_id = _text(getattr(task, "task_id", ""))
        name = job_name(task)
        eta_minutes, eta_at = estimate_eta(
            task, now=datetime.fromtimestamp(self.clock(), timezone.utc)
        )
        decision = {
            "at": now_iso(),
            "task_id": task_id,
            "name": name,
            # Job 262: the branch travels with the decision, so a dispatch or a
            # skip names the branch it decided about, not only the task.
            "branch": _text(getattr(task, "branch", "")),
            "eta_minutes": eta_minutes,
            "eta_at": eta_at,
            "action": "wait",
            "reason": "",
        }
        # Job 226: source, age, routing and Dell eligibility travel with every
        # decision, so a skip (or a dispatch) reads who, where, how old and why.
        annotate_decision(decision, task, now=self.clock())
        if records is None:
            records = list(self.jobs.all())
        # Job 188: a task the builder blocked terminally is never launched again,
        # however long it has been approved. The on-disk ledger names the code and
        # the attempts; only a fingerprint change (the branch folds/disappears, or
        # the task is re-approved) or the owner's retry/cancel clears it.
        terminal = self._terminal_block(task_id)
        if terminal and not self._landed_branch_head(task, batch_sha):
            if self._terminal_strand_adoptable(task, terminal, batch_sha):
                # Job 216/222: the empty strand is adopted once; the manager
                # proves it again before it starts anything.
                self._audit(
                    "strand_terminal_released",
                    task=task_id,
                    code=terminal.get("code"),
                    branch=_text(getattr(task, "branch", "")),
                    blocker=terminal.get("reason"),
                    reason=(
                        "a branch_exists strand whose claim is not live and whose "
                        "branch holds no commits beyond the batch is adoptable"
                    ),
                )
            else:
                decision.update(
                    action="skip",
                    reason=(
                        f"blocked terminally as {terminal.get('code')} after "
                        f"{terminal.get('attempts')} attempt(s): "
                        f"{terminal.get('reason')} It clears only when that changes "
                        "or the owner retries or cancels it."
                    ),
                )
                self._pickup_audit(decision)
                return decision
        # Job 148: a task is linked to a job by any field that names it, not just
        # ``spec.task_id``. Job 75's record (``j-0e513eec1644``) carried its task
        # id in the report only, so the pickup saw no job and launched the task
        # again; this link catches it.
        related = list(related_records) if related_records is not None else records_naming_task(records, task_id)
        # Job 222: a pre-build stop is resumed in its own worktree, so the
        # "branch head is an ancestor of the batch" shortcut must not read that
        # empty branch as landed work.
        resuming = False
        # Job 462: set when this task's blocked_waiting record was adopted this
        # pass; the one-per-window mark is written only at dispatch, so a gate
        # that stops the launch does not consume the offer.
        adoption = None
        if related:
            # Job 167: a task whose job already landed was skipped for ever as
            # "already dispatched". Its own records are the proof: resolve it
            # now (complete or cancelled) instead of logging the same skip every
            # cycle. Pending work still returns None and is left approved.
            resolution = task_resolution(task, related)
            if resolution is not None:
                self._apply_task_resolution(task, resolution)
                decision.update(
                    action="cleared" if not self.dry_run else "would_clear",
                    reason=resolution.reason,
                )
                self._pickup_audit(decision)
                return decision
            # Job 221: a duplicate or clean-strand attempt can sit beside the
            # attempt that landed. When that attempt's fold commit is in the
            # batch ancestry and nothing is live, the task is complete with the
            # fold quoted — the 202/203/207/190/153-154 class.
            folded = folded_in_batch_resolution(
                task,
                related,
                run=self._run,
                batch_worktree=self.batch_worktree,
                batch_branch=self.batch_branch,
                batch_sha=batch_sha,
                live=self._job_is_live,
            )
            if folded is not None:
                self._apply_task_resolution(task, folded)
                decision.update(
                    action="cleared" if not self.dry_run else "would_clear",
                    reason=folded.reason,
                )
                self._pickup_audit(decision)
                return decision
            last = related[-1]
            resuming = self._resumable_strand(task, related)
            # Job 462: a transient blocked_waiting record is not "already
            # building" for ever. The adoption decision names why it can (or
            # cannot) be offered again as the same canonical task, before any
            # other skip can read the record as a live build.
            adoption = self._blocked_waiting_adoption(task, related)
            if adoption is not None:
                if not adoption["adopt"]:
                    decision.update(
                        action="skip",
                        skip=adoption["skip"],
                        reason=adoption["reason"],
                        skip_evidence=adoption["evidence"],
                    )
                    self._pickup_audit(decision)
                    return decision
                if self.adoptions.seen(adoption["window"]):
                    decision.update(
                        action="skip",
                        skip=SKIP_REOFFERED,
                        reason=(
                            f"it was re-offered once already in this backoff window "
                            f"(job {adoption['job_id']}, {adoption['code']} attempt "
                            f"{adoption['attempt']} of {adoption['bound']}, after "
                            f"{adoption['next_not_before'] or 'no recorded time'}); "
                            "exactly one re-offer is made per window, so nothing is "
                            "launched again and no duplicate is made"
                        ),
                        skip_evidence=adoption["evidence"],
                    )
                    self._pickup_audit(decision)
                    return decision
                self._audit(
                    "blocked_waiting_adopted",
                    task=task_id,
                    job=adoption["job_id"],
                    branch=_text(getattr(task, "branch", "")),
                    blocker=adoption["code"],
                    attempt=adoption["attempt"],
                    bound=adoption["bound"],
                    next_not_before=adoption["next_not_before"],
                    evidence=adoption["evidence"],
                    reason=adoption["reason"],
                )
                decision["adoption"] = adoption["evidence"]
                resuming = True
            # Job 243: a folded/complete record naming the task is the first
            # word here, so a duplicate or strand attempt beside the fold can
            # never turn into the "already dispatched" line on one cycle and a
            # fresh dispatch on the next. Multiple cycles read the same skip.
            folded_skip = self._fold_skip_decision(
                task, related, decision, batch_sha=batch_sha, resuming=resuming
            )
            if folded_skip is not None:
                return folded_skip
            if resuming:
                # Job 222: the latest run stopped before Dan could build, and its
                # branch survived. The manager resumes it in the same worktree
                # under the shared claim, bounded, instead of the loop skipping
                # it as "already dispatched" for ever.
                #
                resuming = True
                self._audit(
                    "strand_resume_launch",
                    task=task_id,
                    job=last.job_id,
                    branch=_text(getattr(task, "branch", "")),
                    worktree=_text(getattr(last, "worktree", "")),
                    reason=(
                        "the latest run stopped before Freebuff drew its prompt and "
                        "its branch survived, so the bounded same-worktree resume "
                        "may launch it"
                    ),
                )
            else:
                spec = last.spec if isinstance(last.spec, dict) else {}
                linked = _text(spec.get("task_id")) == task_id
                # Job 285: a record that is not live, is not a resumable
                # pre-build strand, and whose work already landed or vanished
                # used to read "waiting to run or fold" for ever. The pass count
                # is persisted and bounded; past the bound it is named terminal.
                strand = self._stale_strand_attempt(last)
                if strand["terminal"]:
                    decision.update(
                        action="skip",
                        code=STALE_STRAND_TERMINAL_CODE,
                        reason=(
                            f"{last.job_id} has read {last.state} on "
                            f"{strand['passes']} passes with no live slot claim and no "
                            "live session, so it will never run or fold; it is named "
                            "terminal here and is not waiting again. Retry or cancel "
                            "the task to clear it."
                        ),
                    )
                    # Job 405: the task the pickup just named terminal leaves
                    # ``approved``, so the next pass does not count it as supply.
                    answer = self._terminal_strand_answer(
                        task, STALE_STRAND_TERMINAL_CODE, job_id=_text(last.job_id)
                    )
                    if answer.get("applied"):
                        decision["reason"] += (
                            f" The task was moved out of approved to "
                            f"{answer['state']} with the reason in its history "
                            "(no record was deleted)."
                        )
                    self._pickup_audit(decision)
                    return decision
                counted = (
                    f" (pass {strand['passes']} of {self.stale_strand_max_passes} "
                    "before a terminal answer)"
                    if strand["passes"] > 1
                    else ""
                )
                decision.update(
                    action="skip",
                    reason=(
                        f"already dispatched as {last.job_id} ({last.state}); "
                        + (
                            "waiting for it to run or fold"
                            if linked
                            else "its record names this task, so it is waiting to run or fold"
                        )
                        + counted
                    ),
                )
                self._pickup_audit(decision)
                return decision
        # Job 148: the durable proof of a fold is git, not a record. A task whose
        # branch head is already an ancestor of the batch head has landed, so it
        # is resolved here and never launched again, whatever its records say.
        merged_head = "" if resuming else self._landed_branch_head(task, batch_sha)
        if merged_head:
            branch = _text(getattr(task, "branch", ""))
            resolution = TaskResolution(
                task_id,
                "complete",
                (
                    f"its branch '{branch}' is already merged into {self.batch_branch} "
                    f"(head {merged_head[:12]}), so it folded before this pickup"
                ),
            )
            applied = self._apply_task_resolution(task, resolution)
            decision.update(
                action=("cleared" if not self.dry_run else "would_clear")
                if applied else "skip",
                reason=resolution.reason if applied else (
                    "evidence gate 813/816: branch merged but no qualifying "
                    "probe/live evidence recorded; task stays approved"),
            )
            self._pickup_audit(decision)
            return decision
        # Job 243: an approved task whose own work already landed is a NAMED
        # skip on every cycle. A folded/complete record naming the task, or a
        # branch tip at or behind the batch head, is proof enough: no dispatch,
        # no new job record, no Dan session and no claim for it, however many
        # cycles pass. This is the backstop the 233/234/235 refill loop fell
        # through: records that resolved to nothing (a duplicate or strand
        # attempt beside the fold, a folded record with no head sha) and a
        # branch sitting exactly at the batch tip still reached host selection.
        # The resolutions above keep their own labels; this only refuses the
        # dispatch. A resumable pre-build strand (job 222) is the one exception,
        # and only a folded record can stop it.
        landed_skip = self._fold_skip_decision(
            task, related, decision, batch_sha=batch_sha, resuming=resuming
        )
        if landed_skip is not None:
            return landed_skip
        # Job 199: a task another launcher has claimed is never dispatched
        # again. The claim is on disk and written before any side effect, so the
        # loop sees a manual launch, a build on this host, or a stale claim it
        # must honour, on its very next cycle rather than after a grace window.
        claimed = self._launch_claim_gate(task)
        if claimed:
            decision.update(action="skip", reason=claimed)
            self._pickup_audit(decision)
            return decision
        # Job 204: the same claim rule across hosts. A manual build on the Dell
        # or Surface writes its claim there before any job record exists; an
        # unread Surface claim is exactly what let the loop dispatch a second
        # copy of a task a person was already building.
        foreign_claim = self._foreign_claim_gate(task)
        if foreign_claim:
            decision.update(action="skip", reason=foreign_claim)
            self._pickup_audit(decision)
            return decision
        # Job 181: a task dispatched to another host is tracked by a durable
        # marker, read back from that host every cycle, so it is never sent a
        # second time after the local launch window closes.
        tracked = self._remote_marker_gate(task, decision)
        if tracked is not None:
            self._pickup_audit(tracked)
            return tracked
        launch = self.updater.ledger.get(f"launch:{task_id}")
        launched_epoch = launch.get("launched_epoch")
        if isinstance(launched_epoch, (int, float)) and not isinstance(launched_epoch, bool):
            age = self.clock() - float(launched_epoch)
            if 0 <= age < LAUNCH_GRACE_SECONDS:
                decision.update(
                    action="skip",
                    reason=(
                        f"launched {int(age)}s ago; waiting for the manager to write its "
                        "job record"
                    ),
                )
                self._pickup_audit(decision)
                return decision
        problem = self._dependency_problem(task)
        if problem:
            decision.update(action="skip", reason=problem)
            self._pickup_audit(decision)
            return decision
        # Job 183: dispatch reads synced truth. A host whose state sync is
        # unreadable or stale is a named skip, never a confident launch from a
        # store that may still say "approved" for work that already folded.
        # Job 392: the sync gate is per target host, checked after host
        # selection below. A stale Surface must not block dispatch to a
        # fresh Dell (the launch-0 livelock); live claims and landed-branch
        # gates above still guard duplicates on every host.
        # Job 181 host selection. The Mac is filled first (the proven local
        # path stays first); when its slots are full the task is dispatched to
        # the first routed host with a free slot. App/iOS work routes to the 
        # Mac only and therefore never leaves it. A host whose usage cannot be
        # read is a plain skip, never a guess that dispatches anyway.
        target, host_problem, selection = self._select_host(task, usage=usage)
        # Job 224: the per-host counts the choice was made from ride the pick, so
        # one cycle line can be quoted as host-selection evidence.
        decision["selection"] = selection
        if host_problem:
            decision.update(action="skip", skip="host-slots", reason=host_problem)
            self._pickup_audit(decision)
            return decision
        local_host = str(getattr(self.settings, "host", "mac") or "mac").strip().lower()
        # Job 468: a sync-held remote target is a host failure, not a
        # dead end for the candidate: record it (sync failures count
        # toward cooldown) and reroute to the next eligible host in the
        # same cycle. Explicit single-host routing is never rerouted.
        route = route_hosts_for_task(task)
        explicit_route = len(route) == 1
        tried_hosts: list[str] = []
        rerouted_from: list[str] = []
        while True:
            decision["host"] = target
            sync_problem = self._sync_gate(task, target=target)
            if not sync_problem:
                break
            if explicit_route or target == local_host:
                decision.update(action="skip", skip="sync", reason=sync_problem)
                self._pickup_audit(decision)
                return decision
            self._record_host_failure(target, kind="sync", task_id=task_id)
            tried_hosts.append(target)
            rerouted_from.append(f"{target} (sync held)")
            fallback, problem, selection = self._select_host(
                task, usage=usage, exclude=tried_hosts
            )
            decision["selection"] = selection
            if problem or not fallback:
                decision.update(
                    action="skip", skip="sync",
                    reason=(
                        f"{sync_problem}; reroute exhausted after "
                        f"{', '.join(rerouted_from)}: {problem or 'no eligible host'}"
                    ),
                )
                self._pickup_audit(decision)
                return decision
            target = fallback
        if rerouted_from:
            decision["rerouted_from"] = list(rerouted_from)
        collision = self._collision(task, related)
        if collision:
            decision.update(action="skip", reason=collision)
            self._pickup_audit(decision)
            return decision
        if target == local_host and self.launcher is None:
            decision.update(action="skip", reason="no batch worktree is configured, so nothing can be launched")
            self._pickup_audit(decision)
            return decision
        if target != local_host and self.remote is None:
            decision.update(
                action="skip",
                reason=f"no remote dispatch is wired in, so '{name}' cannot go to the {target}",
            )
            self._pickup_audit(decision)
            return decision
        # Job 262: name the slot this dispatch takes, from the same host-selection
        # evidence the choice was made from ("dell slot 1/2"). A skip before here
        # names no slot, because no slot was taken.
        decision["slot"] = slot_for(target, selection)

        if self.dry_run:
            if target == local_host:
                reason = f"the queue is clear; '{name}' would be launched ({eta_text(eta_minutes)})"
            else:
                reason = (
                    f"the Mac is full; '{name}' would be dispatched to the {target} "
                    f"({eta_text(eta_minutes)})"
                )
            decision.update(action="would_launch", reason=reason)
            self._pickup_audit(decision)
            return decision

        # The name and ETA are Curator's when he picks the job up (Dec 8 20:04),
        # so they are on the record before the manager starts building.
        task.display_name = name
        task.eta_minutes = eta_minutes
        task.eta_at = eta_at
        task.picked_up_at = now_iso()
        try:
            self._task_store().save(task)
        except OSError as exc:
            self._audit("task_name_failed", task=task_id, error=str(exc)[:300])

        if target != local_host:
            # Job 418: a remote launch failure tries the next routed host
            # in the same cycle. Job 468 completes it: the fallback chain
            # walks past sync-held hosts and may land on the local Mac —
            # cycles 365-368 selected mac 1/3 as fallback and then
            # rejected it for being local, so a dead Surface ate the
            # whole scan and launch stayed 0. Explicit single-host
            # routing is never rerouted.
            while True:
                if target not in tried_hosts:
                    tried_hosts.append(target)
                decision["host"] = target
                decision["slot"] = slot_for(target, selection)
                outcome = self._dispatch_remote(
                    task, target, decision=decision, name=name,
                    eta_minutes=eta_minutes,
                )
                if outcome.get("action") != "launch_failed":
                    if rerouted_from:
                        outcome["rerouted_from"] = list(rerouted_from)
                    return outcome
                if explicit_route:
                    return outcome
                rerouted_from.append(f"{target} (dispatch failed)")
                fallback, problem, selection = self._select_host(
                    task, usage=usage, exclude=tried_hosts
                )
                decision["selection"] = selection
                # Walk past sync-held remote fallbacks, recording each
                # sync failure toward that host's cooldown.
                while fallback and fallback != local_host and not problem:
                    sync_problem = self._sync_gate(task, target=fallback)
                    if not sync_problem:
                        break
                    self._record_host_failure(
                        fallback, kind="sync", task_id=task_id
                    )
                    tried_hosts.append(fallback)
                    rerouted_from.append(f"{fallback} (sync held)")
                    fallback, problem, selection = self._select_host(
                        task, usage=usage, exclude=tried_hosts
                    )
                    decision["selection"] = selection
                if problem or not fallback:
                    outcome["reason"] = (
                        f"{outcome.get('reason')}; reroute exhausted after "
                        f"{', '.join(rerouted_from)}: "
                        f"{problem or 'no eligible host'}"
                    )
                    outcome["rerouted_from"] = list(rerouted_from)
                    return outcome
                if fallback == local_host:
                    if self.launcher is None:
                        return outcome
                    sync_problem = self._sync_gate(task, target=local_host)
                    if sync_problem:
                        outcome["reason"] = (
                            f"{outcome.get('reason')}; local fallback held: "
                            f"{sync_problem}"
                        )
                        outcome["rerouted_from"] = list(rerouted_from)
                        return outcome
                    target = local_host
                    decision["host"] = target
                    decision["slot"] = slot_for(target, selection)
                    decision["rerouted_from"] = list(rerouted_from)
                    break
                target = fallback

        # Job 462: the adoption mark is written at the dispatch itself, so a
        # gate that stopped the launch never consumed the one re-offer.
        adopted_line = ""
        if adoption is not None and adoption.get("adopt"):
            try:
                self.adoptions.remember(
                    adoption["window"],
                    task=task_id,
                    job=adoption["job_id"],
                    branch=_text(getattr(task, "branch", "")),
                    attempt=int(adoption.get("attempt") or 0),
                )
            except OSError as exc:
                self._audit(
                    "blocked_waiting_adopt_mark_failed",
                    task=task_id,
                    error=f"{type(exc).__name__}: {exc}"[:300],
                )
            adopted_line = (
                f"; adopted the same task after its {adoption['code']} block "
                f"(attempt {adoption['attempt']} of {adoption['bound']})"
            )

        # Job 256: the launch is the dispatch in flight; the stale-code restart
        # gate reads this, so a re-exec can never interrupt a dispatch.
        self._dispatch_in_flight += 1
        try:
            launched = self.launcher(task)
        except Exception as exc:
            decision.update(
                action="launch_failed",
                reason=f"the manager could not be started: {type(exc).__name__}: {exc}",
            )
            self._pickup_audit(decision)
            self._surface(
                key=f"launch:{task_id}",
                summary=f"'{name}' could not be started: {decision['reason']}",
                task_id=task_id,
                branch=_text(getattr(task, "branch", "")),
            )
            return decision
        finally:
            self._dispatch_in_flight = max(0, self._dispatch_in_flight - 1)

        self._record_host_success(local_host, task_id=task_id)
        reroute_line = (
            f"; rerouted from {', '.join(rerouted_from)}"
            if rerouted_from else ""
        )
        decision.update(
            action="launch",
            reason=(
                f"launched '{name}' from Curator's own cycle "
                f"({eta_text(eta_minutes)}){adopted_line}{reroute_line}"
            ),
            pid=(launched or {}).get("pid"),
            log=(launched or {}).get("log"),
        )
        self._cycle_dispatched.append(task_id)
        self._pickup_audit(decision)
        self._record_launch(task, decision, name=name, eta_minutes=eta_minutes)
        return decision

    def _record_launch(self, task, decision: dict, *, name: str, eta_minutes: int) -> None:
        """Record a started job in the ledger and tell Vincent, once.

        The same record for the Mac path and a remote dispatch: the launch
        marker carries the host, so the pickup gate and the report can both say
        where the work is.
        """
        task_id = _text(getattr(task, "task_id", ""))
        host = _text(decision.get("host")) or "mac"
        try:
            self.updater.ledger.mark(
                f"launch:{task_id}",
                launched_at=now_iso(),
                launched_epoch=self.clock(),
                host=host,
                branch=_text(getattr(task, "branch", "")),
                slot=_text(decision.get("slot")),
                pid=decision.get("pid"),
                log=decision.get("log"),
            )
        except OSError as exc:
            self._audit("ledger_write_failed", task=task_id, error=str(exc)[:300])
        what = (
            "The build has started and I am watching it."
            if host == "mac"
            else f"The build has started on the {host} and I am watching it."
        )
        # Job 271: a start update carries name, ETA and the real percent. At
        # the start nothing is done yet, so this is 0% of a known plan or
        # "planning" when the task has no plan to count; it never claims work.
        plan = steps_progress(getattr(task, "plan", []) or [])
        self.updater.publish(
            key=f"started:{task_id}",
            event="build_started",
            text=compose_stage_update(name=name, eta=eta_text(eta_minutes), what=what),
            payload={
                "task_id": task_id,
                "name": name,
                "eta": eta_text(eta_minutes),
                "percent": plan["percent"],
                "progress_known": plan["known"],
                "steps_done": plan["done"],
                "steps_total": plan["total"],
                "branch": _text(getattr(task, "branch", "")),
                "host": host,
                "slot": _text(decision.get("slot")),
            },
        )

    def _claim_slot_usage(
        self, host: str, worktrees: int
    ) -> tuple[int | None, int, str]:
        """``(effective_usage, claim_count, problem)`` for one host's slots.

        Job 221: a manual ``manage()`` claim is written before its worktree
        exists, so counting only the ``j-*`` directories under-reads the host —
        the 204 shape, where the Dell read 1/2 and the loop dispatched a third
        job while a person already owned the second slot. Live claims are
        counted too, and the effective count is the larger of the worktree
        count and the distinct claimed tasks, so a claim already represented by
        its worktree is never double-counted.

        An unreadable claim set is ``None`` with the plain reason, never a
        silent zero: the caller skips that host rather than dispatch on a count
        it cannot prove.
        """
        local = str(getattr(self.settings, "host", "mac") or "mac").strip().lower()
        if host == local:
            try:
                claims = self.claims.all()
            except Exception as exc:
                return None, 0, (
                    f"the launch claims on {host} could not be read "
                    f"({type(exc).__name__}: {exc})"
                )
            live = []
            for claim in claims:
                if str(getattr(claim, "state", "")) != CLAIM_LIVE:
                    continue
                try:
                    state = self.claims.state(claim.task_id, now=self.clock())
                except Exception:
                    # An unreadable claim is honoured, never counted as free.
                    state = CLAIM_LIVE
                if state in {"live", "blocked", "stale_foreign"}:
                    live.append(claim)
            # Job 224: one claim per task, and a claim counts as represented
            # when its own path or the job record it names already holds a
            # counted tree. A manager writes several worktree names for the same
            # build (the claim carries the task-id tree, the build runs in
            # ``j-<job>``), so matching paths alone double-counted one build as
            # two occupied slots and made an idle host look full.
            distinct: dict[str, object] = {}
            for claim in live:
                distinct.setdefault(str(claim.task_id), claim)
            names = self._local_worktree_names()
            represented = sum(
                1
                for task_id, claim in distinct.items()
                if self._claim_represented(task_id, claim.worktree, names)
            )
            # Job 465: remember what this count already covers, so a live
            # remote marker for one of these tasks adds no second slot.
            self._note_counted_slots(host, distinct, names)
            effective = int(worktrees) + max(0, len(distinct) - represented)
            return effective, len(distinct), ""
        claims, problem = self._remote_claims(host)
        if claims is None:
            return None, 0, (
                f"the launch claims on the {host} could not be read "
                f"({problem or 'no reason recorded'})"
            )
        distinct: dict[str, dict] = {}
        for item in claims:
            task_id = _text(item.get("task_id"))
            if not task_id:
                continue
            # Job 416: a claim whose beat is past the cross-host stale
            # window is stale_foreign — adoptable, not a building slot.
            # Counting it for ever (Dell t-c76aedc41430, beat ~19h old)
            # made an idle host read occupied. A claim with no readable
            # beat is still honoured, never assumed stale.
            beat = _stamp_epoch(item.get("heartbeat_at") or item.get("claimed_at"))
            if beat and self.clock() - beat > CROSS_HOST_STALE_SECONDS:
                continue
            distinct.setdefault(task_id, item)
        count = len(distinct)
        names, _why = self._remote_slot_names(host)
        if names is None:
            # No name list from this helper: be conservative rather than let a
            # manual claim disappear behind a worktree count.
            self._note_counted_slots(host, distinct, ())
            return int(worktrees) + count, count, ""
        known = set(names)
        represented = sum(
            1
            for task_id, item in distinct.items()
            if self._claim_represented(task_id, item.get("worktree"), known)
        )
        self._note_counted_slots(host, distinct, known)
        return int(worktrees) + max(0, count - represented), count, ""

    def _note_counted_slots(self, host: str, tasks, names) -> None:
        """Remember the tasks and trees a host's slot count covers (job 465)."""
        counted = getattr(self, "_claim_counted_tasks", None)
        if counted is None:
            counted = self._claim_counted_tasks = {}
        counted[host] = set(tasks or ())
        slot_names = getattr(self, "_claim_slot_names", None)
        if slot_names is None:
            slot_names = self._claim_slot_names = {}
        slot_names[host] = set(names or ())

    def _remote_marker_slots(self, host: str) -> tuple[int, int, list[str], str]:
        """``(counted, seen, stale, problem)`` for live remote markers on ``host``.

        Job 465: a remote dispatch writes ``remote_launch:<task>`` in the ledger
        and hands its local claim back, so the marker is the only local trace of
        that build between dispatch and its worktree. Selection counted only
        worktrees and live claims, so a host that never landed a dispatched job
        read empty for ever and took every next dispatch (Job 463 to the Surface
        at 03:03 PT, then Job 464) while the Dell starved.

        A marker counts when it names this host, its record has not read landed,
        folded or terminal, its dispatch is inside
        ``REMOTE_MARKER_WINDOW_SECONDS``, and its task is not already counted
        through a claim or a job worktree, so one build is never counted twice.
        A marker past the window is named in ``stale`` and stops counting; the
        existing marker gate owns its removal. An unreadable ledger is
        ``problem``, never a guessed zero.
        """
        ledger = getattr(getattr(self, "updater", None), "ledger", None)
        reader = getattr(ledger, "entries", None)
        if not callable(reader):
            return 0, 0, [], ""
        try:
            entries = reader()
        except Exception as exc:
            return 0, 0, [], (
                "the ledger holding the remote launch markers could not be read "
                f"({type(exc).__name__}: {exc})"
            )
        if not isinstance(entries, dict):
            return 0, 0, [], (
                "the ledger holding the remote launch markers returned no answer"
            )
        counted = set(getattr(self, "_claim_counted_tasks", {}).get(host, ()))
        trees = set(getattr(self, "_claim_slot_names", {}).get(host) or ())
        clock = getattr(self, "clock", time.time)
        now = float(clock())
        seen = 0
        live = 0
        stale: list[str] = []
        for key, marker in entries.items():
            name = str(key)
            if not name.startswith("remote_launch:") or not isinstance(marker, dict):
                continue
            if _text(marker.get("host")).strip().lower() != host:
                continue
            task_id = name.split(":", 1)[1].strip()
            if not task_id:
                continue
            seen += 1
            if task_id in counted:
                continue  # already one of the counted claims
            state = _text(marker.get("remote_state")).strip().lower()
            if state in REMOTE_MARKER_SETTLED_STATES:
                continue  # landed, folded or terminal work holds no slot
            job_id = _text(marker.get("remote_job_id"))
            if job_id and f"j-{job_id}" in trees:
                continue  # its worktree is already one of the counted slots
            moment = _epoch(marker.get("dispatched_epoch")) or _stamp_epoch(
                marker.get("dispatched_at")
            )
            if moment and now - moment >= REMOTE_MARKER_WINDOW_SECONDS:
                stale.append(task_id)
                continue
            # A marker with no readable dispatch time is honoured, never
            # assumed stale: it is evidence a dispatch happened.
            counted.add(task_id)  # one marker per task, counted once
            live += 1
        return live, seen, stale, ""

    def _marker_effective(
        self, host: str, effective: int | None, problem: str
    ) -> tuple[int | None, str, dict]:
        """A host's effective usage plus its live remote markers (job 465).

        ``(effective, problem, extra)``: ``extra`` carries the marker counts and
        the stale marker names for the selection evidence. A host whose ledger
        cannot be read is ``None`` with the plain problem, never a guessed zero.
        """
        if effective is None:
            return None, problem, {}
        live, seen, stale, why = self._remote_marker_slots(host)
        extra: dict = {"markers": live, "markers_seen": seen}
        if stale:
            extra["stale_markers"] = stale
        if why:
            return None, why, extra
        return int(effective) + live, "", extra

    @staticmethod
    def _worktree_name(path) -> str:
        """The ``j-…`` basename of a claim's worktree path, or ``""``."""
        label = str(path or "").replace("\\", "/").rstrip("/")
        return label.rsplit("/", 1)[-1] if label else ""

    def _local_worktree_names(self) -> set[str]:
        """The job worktrees under this host's root, by name (job 221)."""
        try:
            entries = list(Path(str(self.settings.worktree_root)).iterdir())
        except OSError:
            return set()
        return {
            item.name
            for item in entries
            if item.is_dir() and item.name.startswith("j-")
        }

    def _claim_represented(self, task_id: str, worktree, names) -> bool:
        """Is this live claim already one of the counted job worktrees? (job 224)

        Two kinds of evidence count: the claim's own ``j-*`` path, and a job
        record that names this task and lives in one of the counted trees. The
        second is the manual Surface shape: the claim records
        ``worktrees\\t-<task>`` while the manager builds in ``worktrees\\j-<job>``,
        so a path-only match counted one build twice and read an idle or
        half-full host as fuller than it was.
        """
        tree = self._worktree_name(worktree)
        known = names if isinstance(names, set) else set(names or ())
        if tree and tree in known:
            return True
        if not task_id:
            return False
        return bool(self._job_worktree_task_ids().get(task_id, set()) & known)

    def _job_worktree_task_ids(self) -> dict[str, set[str]]:
        """Which counted job worktrees each task's record names, once per cycle."""
        if self._claim_worktree_cache is not None:
            return self._claim_worktree_cache
        mapping: dict[str, set[str]] = {}
        try:
            records = list(self.jobs.all())
        except Exception:
            records = []
        for job in records:
            spec = getattr(job, "spec", {}) or {}
            task_id = _text(spec.get("task_id")) if isinstance(spec, dict) else ""
            tree = self._worktree_name(getattr(job, "worktree", ""))
            if task_id and tree:
                mapping.setdefault(task_id, set()).add(tree)
        self._claim_worktree_cache = mapping
        return mapping

    def _remote_slot_names(self, host: str) -> tuple[list[str] | None, str]:
        """One read-only worktree-name list per host, when the helper has one."""
        reader = getattr(self.remote, "slot_names", None)
        if not callable(reader):
            return None, "this remote helper cannot list worktrees"
        try:
            value = reader(host)
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"[:300]
        if not isinstance(value, tuple) or len(value) != 2:
            return None, "the worktree list returned no answer"
        return value

    def _pickup_effective(self, host: str, observed: int) -> int:
        """Effective usage incl. this pickup's launches on ``host`` (job 416).

        The first observation this pickup is the baseline; later counts
        are at least baseline + launches here. ``max`` avoids double
        counting once the new claim/worktree becomes visible, and the
        baseline term covers the window before it does.
        """
        launched = int(getattr(self, "_pickup_launched_by_host", {}).get(host, 0))
        baseline = self._pickup_baseline_by_host.setdefault(
            host, int(observed) - launched
        )
        return max(int(observed), baseline + launched)

    def _cached_claim_usage(self, host: str, worktrees: int):
        """``_claim_slot_usage`` once per host per pickup (job 461).

        The raw effective count is cached; ``_pickup_effective`` is applied
        by the caller on every candidate, so launches made this pickup still
        raise the host's ratio and it cannot overfill on a cached reading.
        """
        cache = getattr(self, "_host_selection_cache", None)
        if cache is None:
            cache = self._host_selection_cache = {}
        key = ("claim", host, int(worktrees))
        if key not in cache:
            cache[key] = self._claim_slot_usage(host, worktrees)
        return cache[key]

    def _cached_remote_facts(self, host: str) -> dict:
        """Refusal + slot count for a remote host, once per pickup (job 461).

        Job 458's emptiest-ratio routing probes every routed host for every
        candidate; uncached, that was an SSH slot probe per candidate and
        pickup burned its 30s scan cap on ~26 candidates (cycles 348-349,
        wait 95/96, launch 0) while Dell/Surface sat empty.
        """
        cache = getattr(self, "_host_selection_cache", None)
        if cache is None:
            cache = self._host_selection_cache = {}
        key = ("remote", host)
        if key not in cache:
            refusal = self.remote.refusal(host)
            if refusal:
                cache[key] = {"refusal": refusal, "count": None, "why": ""}
            else:
                count, why = self.remote.slot_usage(host)
                cache[key] = {"refusal": "", "count": count, "why": why}
        return cache[key]

    def _select_host(self, task, *, usage: int, exclude=()) -> tuple[str, str, list[dict]]:
        """``(host, problem, evidence)``: where this task may start, or the skip.

        Job 458: the task goes to the routed host with the emptiest slot
        **ratio** (Mac 3 / Dell 2 / Surface 3), the Mac included. A host at 0/2
        takes the launch while another sits at 1/3, so no machine idle while
        another takes its 2nd or 3rd build. An equal ratio goes to the host with
        more free slots, then to the routed order (dell, then surface) —
        app/iOS work routes to the Mac only, so it never leaves, and a task
        whose title names a device stays on that device (job 458). ``problem``
        is a named skip: a full host names its own usage, an unreadable count
        says so, and a host whose live lane probe says it cannot launch names
        that evidence and its age (job 204). The Surface is a real three-slot
        host here, not a gate.

        Job 221: every host's count includes its live launch claims, so a
        manual build is never invisible to the free-slot arithmetic. A claim set
        that cannot be read is a named skip, not a guessed zero.

        Job 224: the order used to stop at the first free host, so the Dell was
        taken whenever it had one slot free and an idle Surface was never
        offered anything — every Surface job so far was dispatched by hand. The
        choice now fills the emptiest routed host. The third value is the live
        count each host was judged on, so the cycle's pick line can be quoted as
        host-selection evidence without a second read of the hosts.
        """
        local = str(getattr(self.settings, "host", "mac") or "mac").strip().lower()
        route = route_hosts_for_task(task)
        evidence: list[dict] = []
        # Job 468: explicit routing (app/iOS Mac-only, or a title naming
        # its device) is honoured even when that host is cooled down —
        # never rerouted. Multi-host tasks skip a cooled host with zero
        # remote probes and reroute to the next eligible host.
        explicit_route = len(route) == 1
        task_id = _text(getattr(task, "task_id", ""))
        if local != "mac" or self.remote is None:
            reason = routing_skip_reason(local, task)
            if reason:
                return "", reason, evidence
            effective, claims, problem = self._cached_claim_usage(local, usage)
            effective, problem, markers = self._marker_effective(
                local, effective, problem
            )
            if effective is not None:
                effective = self._pickup_effective(local, effective)
            if effective is None:
                return "", (
                    f"the {local} worktree slots include live launch claims the loop "
                    f"cannot prove: {problem}, so nothing is dispatched"
                ), evidence
            evidence.append(
                {
                    "host": local,
                    "effective": effective,
                    "limit": self.max_worktrees,
                    "claims": claims,
                    "outcome": "selected" if effective < self.max_worktrees else "full",
                    **markers,
                }
            )
            if effective >= self.max_worktrees:
                claimed = f", including {claims} live claim(s)" if claims else ""
                return "", (
                    f"all {self.max_worktrees} worktree slots on {local} are in use "
                    f"({effective}/{self.max_worktrees}{claimed})"
                ), evidence
            return local, "", evidence
        effective, claims, problem = self._cached_claim_usage("mac", usage)
        effective, problem, mac_markers = self._marker_effective(
            "mac", effective, problem
        )
        if effective is not None:
            effective = self._pickup_effective("mac", effective)
        if effective is None:
            return "", (
                f"the mac worktree slots include live launch claims the loop cannot "
                f"prove: {problem}, so nothing is dispatched"
            ), evidence
        mac_limit = int(self.max_worktrees)
        mac_free = effective < mac_limit
        evidence.append(
            {
                "host": "mac",
                "effective": effective,
                "limit": mac_limit,
                "claims": claims,
                "outcome": "free" if mac_free else "full",
                **mac_markers,
            }
        )
        claimed = f", including {claims} live claim(s)" if claims else ""
        if route == ("mac",):
            if mac_free:
                return "mac", "", evidence
            return "", (
                f"all {mac_limit} worktree slots on mac are in use "
                f"({effective}/{mac_limit}{claimed}); app/iOS work never "
                "leaves the Mac; "
                + (routing_skip_reason("dell", task) or "it is Mac-only work")
            ), evidence
        notes = []
        if not mac_free:
            notes.append(
                f"mac {effective}/{mac_limit} in use"
                + (f" ({claims} live claim(s))" if claims else "")
            )
        # Job 458: every routed host is a candidate, the Mac included, and the
        # emptiest *ratio* wins across Mac 3 / Dell 2 / Surface 3. The old order
        # filled the Mac first, so a Mac at 1/3 took every launch while the Dell
        # sat at 0/2 (Dec 13, cycles 325-330): a host at 0 never watches another
        # take its 2nd or 3rd while it has room. A host that is lane-down, past
        # its thermal cutoff or unreadable is a named skip, never a guessed 0.
        candidates: list[tuple[str, int, int, int]] = []
        mac_cooldown = self._host_cooldown("mac", task_id)
        if "mac" not in route:
            evidence.append({"host": "mac", "outcome": "not-routed",
                             "reason": f"explicit route is {route[0] if route else 'none'}; never rerouted"})
        elif mac_cooldown["cooled"] and not explicit_route:
            evidence.append({"host": "mac", "outcome": "cooled",
                             "cooldown_remaining_seconds": mac_cooldown["remaining_seconds"],
                             "failures": mac_cooldown["failures"],
                             "reason": (f"mac cooled down after {mac_cooldown['failures']} "
                                        f"consecutive failure(s), {mac_cooldown['remaining_seconds']}s "
                                        "remaining; rerouted with zero probes")})
            notes.append(f"mac cooled down ({mac_cooldown['remaining_seconds']}s remaining)")
        elif mac_free:
            candidates.append(("mac", effective, mac_limit, claims))
        excluded_hosts = {str(name).strip().lower() for name in exclude or ()}
        for host in [name for name in route if name != "mac"]:
            if host in excluded_hosts:
                evidence.append({"host": host, "outcome": "excluded-after-failure"})
                continue
            cooldown = self._host_cooldown(host, task_id)
            if cooldown["cooled"] and not explicit_route:
                # Job 468: zero remote probes for a cooled host.
                evidence.append({"host": host, "outcome": "cooled",
                                 "cooldown_remaining_seconds": cooldown["remaining_seconds"],
                                 "failures": cooldown["failures"],
                                 "task_cooldown": bool(cooldown.get("task_cooldown")),
                                 "reason": (f"{host} cooled down after {cooldown['failures']} "
                                            f"consecutive {cooldown.get('kind') or 'dispatch'} "
                                            f"failure(s), {cooldown['remaining_seconds']}s "
                                            "remaining; rerouted with zero remote probes")})
                notes.append(f"{host} cooled down ({cooldown['remaining_seconds']}s remaining)")
                continue
            facts = self._cached_remote_facts(host)
            refusal = facts["refusal"]
            if refusal:
                notes.append(f"{host} refused: {refusal}")
                evidence.append({"host": host, "outcome": "refused", "reason": refusal})
                continue
            count, why = facts["count"], facts["why"]
            if count is None:
                notes.append(f"cannot read {host.capitalize()} slots ({why})")
                evidence.append(
                    {"host": host, "outcome": "unreadable", "reason": str(why)}
                )
                continue
            effective, claims, problem = self._cached_claim_usage(host, count)
            effective, problem, markers = self._marker_effective(
                host, effective, problem
            )
            if effective is not None:
                effective = self._pickup_effective(host, effective)
            if effective is None:
                notes.append(f"cannot count {host.capitalize()} slots: {problem}")
                evidence.append(
                    {
                        "host": host,
                        "outcome": "unreadable",
                        "reason": str(problem),
                        **markers,
                    }
                )
                continue
            limit = WORKTREE_SLOTS_PER_HOST.get(host, 0)
            free = max(0, limit - effective)
            evidence.append(
                {
                    "host": host,
                    "effective": effective,
                    "limit": limit,
                    "claims": claims,
                    "outcome": "free" if free else "full",
                    **({"half_open": True} if cooldown.get("half_open") else {}),
                    **markers,
                }
            )
            if free:
                candidates.append((host, effective, limit, claims))
                continue
            claim_note = f", {claims} live claim(s)" if claims else ""
            marker_note = (
                f", {markers['markers']} live remote marker(s)"
                if markers.get("markers")
                else ""
            )
            stale_note = (
                ", stale marker(s) past the window: "
                + ", ".join(markers["stale_markers"])
                if markers.get("stale_markers")
                else ""
            )
            notes.append(
                f"{host} {effective}/{limit} in use{claim_note}{marker_note}{stale_note}"
            )
        if not candidates:
            return "", "no build host has a free slot: " + "; ".join(notes), evidence
        # Emptiest ratio first; then most free slots, then the routed order
        # (job 224's tie rule, kept for an equal reading).
        order = list(route)
        chosen = min(
            candidates,
            key=lambda item: (
                (item[1] / item[2]) if item[2] else 1.0,
                -(item[2] - item[1]),
                order.index(item[0]) if item[0] in order else len(order),
            ),
        )
        for row in evidence:
            if row.get("host") == chosen[0]:
                row["outcome"] = "selected"
        return chosen[0], "", evidence

    def _remote_marker_gate(self, task, decision: dict) -> dict | None:
        """Skip a task already dispatched remotely; read its record back first.

        The marker lives in the ledger, so it survives a cycle and the 30-minute
        local launch window. A live remote job is never sent again; a host that
        stops answering is surfaced as a block, not re-launched; a host that
        answers and has no record past the window is a stale marker, recorded
        and cleared (the same rule as a local launch that wrote nothing).
        """
        task_id = _text(getattr(task, "task_id", ""))
        marker = self.updater.ledger.get(f"remote_launch:{task_id}")
        host = _text(marker.get("host"))
        if not host or self.remote is None:
            return None
        record, reason = self._remote_record(host, task_id)
        if record is None:
            self._surface(
                key=f"remote_lost:{host}:{task_id}",
                summary=(
                    f"'{job_name(task)}' was dispatched to the {host}, but the host is not "
                    f"answering: {reason or 'no reason recorded'}. I have not re-dispatched it; "
                    "a missing key or access grant is an owner-approved setup step on this tab."
                ),
                task_id=task_id,
                branch=_text(getattr(task, "branch", "")),
            )
            decision.update(
                action="skip",
                reason=(
                    f"dispatched to the {host} and the host is not answering "
                    f"({reason or 'no reason recorded'}); it is not re-dispatched"
                ),
            )
            return decision
        jobs = [item for item in record.get("records") or [] if isinstance(item, dict)]
        if jobs:
            job = jobs[-1]
            job_id = _text(job.get("job_id")) or _text(marker.get("remote_job_id"))
            state = _text(job.get("state")) or "unknown"
            try:
                self.updater.ledger.mark(
                    f"remote_launch:{task_id}",
                    remote_job_id=job_id,
                    remote_state=state,
                    checked_at=now_iso(),
                )
            except OSError as exc:
                self._audit("ledger_write_failed", task=task_id, error=str(exc)[:300])
            # Job 204: a landed remote record is completion, not a wait. It is
            # reconciled into the task store here so a finished Surface job can
            # never keep the task approved and be re-offered.
            if state in LANDED_STATES:
                resolution = TaskResolution(
                    task_id,
                    "complete",
                    (
                        f"the {host} job {job_id} is {state}, so the work landed; "
                        "completion was reconciled from the remote record"
                    ),
                )
                applied = self._apply_task_resolution(task, resolution)
                decision.update(
                    action=("cleared" if not self.dry_run else "would_clear")
                    if applied else "skip",
                    reason=resolution.reason if applied else (
                        "evidence gate 813/816: remote job landed but no "
                        "qualifying probe/live evidence recorded; task "
                        "stays approved"),
                )
                return decision
            decision.update(
                action="skip",
                reason=f"dispatched to the {host} as {job_id} ({state}); waiting for it to fold",
            )
            return decision
        age = self.clock() - _epoch(marker.get("dispatched_epoch"))
        if 0 <= age < LAUNCH_GRACE_SECONDS:
            decision.update(
                action="skip",
                reason=(
                    f"dispatched to the {host} {int(age)}s ago; waiting for the remote "
                    "manager to write its record"
                ),
            )
            return decision
        self._audit("remote_marker_stale", task=task_id, host=host, age=int(age))
        return None

    def _remote_record(self, host: str, task_id: str) -> tuple[dict | None, str]:
        """One remote read per host/task per cycle; never raises."""
        if self.remote is None:
            return None, "no remote dispatch is wired in"
        key = (host, task_id)
        if key in self._remote_cache:
            return self._remote_cache[key]
        allowed, why = self._peer_read_allowed()
        if not allowed:
            self._peer_suppressed += 1
            value = (None, why)
            self._remote_cache[key] = value
            return value
        self._peer_reads += 1
        try:
            value = self.remote.read_job(host, task_id)
        except Exception as exc:  # a broken SSH path is a read failure, not a crash
            value = (None, f"{type(exc).__name__}: {exc}"[:300])
        if not isinstance(value, tuple) or len(value) != 2:
            value = (None, "the remote read returned no answer")
        self._remote_cache[key] = value
        return value

    def _launch_claim_gate(self, task) -> str:
        """The loop's read of the shared launch claim, before any dispatch.

        Job 199: the claim is the same on-disk record a manual ``manage()``
        writes, so the loop names its owner and dispatches nothing. An
        unreadable claim is honoured, never guessed past: the loop does not
        launch work it cannot prove is unowned.
        """
        task_id = _text(getattr(task, "task_id", ""))
        if not task_id:
            return ""
        try:
            claim = self.claims.load(task_id)
        except Exception as exc:
            return (
                f"the launch claim for '{task_id}' is not readable "
                f"({type(exc).__name__}: {exc}), so it is honoured and nothing is dispatched"
            )
        if claim is None:
            return ""
        try:
            state = self.claims.state(task_id)
        except Exception as exc:
            return (
                f"the launch claim for '{task_id}' cannot be read "
                f"({type(exc).__name__}: {exc}), so it is honoured"
            )
        if state not in {"live", "blocked", "stale_foreign"}:
            return ""
        source = str(getattr(self.claims, "directory", "") or "")
        return (
            f"claimed by {claim.label} since {claim.claimed_at} "
            f"({state}; source {source or 'the launch claims directory'}); exactly "
            "one launcher owns it, so the loop will not dispatch it"
        )

    def _remote_claims(self, host: str) -> tuple[list | None, str]:
        """One read-only claims read per remote host per cycle; never raises."""
        if self.remote is None:
            return None, "no remote dispatch is wired in"
        reader = getattr(self.remote, "read_claims", None)
        if not callable(reader):
            return None, "this remote helper cannot read claims"
        if host in self._remote_claims_cache:
            return self._remote_claims_cache[host]
        allowed, why = self._peer_read_allowed()
        if not allowed:
            self._peer_suppressed += 1
            value = (None, why)
            self._remote_claims_cache[host] = value
            return value
        self._peer_reads += 1
        try:
            value = reader(host)
        except Exception as exc:  # a broken SSH path is a read failure, not a crash
            value = (None, f"{type(exc).__name__}: {exc}"[:300])
        if not isinstance(value, tuple) or len(value) != 2:
            value = (None, "the remote claims read returned no answer")
        self._remote_claims_cache[host] = value
        return value

    def _foreign_claim_gate(self, task) -> str:
        """A live launch claim on another host stops the dispatch (job 204).

        Job 199 made one claim the only way to start a task, but the loop read
        only this host's claim files. A manual ``manage`` on the Surface writes
        its claim there, so the Mac saw an unclaimed approved task and sent a
        duplicate to the Dell. The remote claims are read once per host per
        cycle, read-only, and a live one is honoured exactly as a local claim
        is.

        Job 217: a claim set the loop cannot read is a named skip, not a
        silence to dispatch through. "I could not see whether the Surface owns
        this" is exactly the state that produced the 202/203 duplicates, so the
        loop says the host and the read failure in plain words and starts
        nothing.
        """
        if self.remote is None:
            return ""
        task_id = _text(getattr(task, "task_id", ""))
        if not task_id:
            return ""
        local = str(getattr(self.settings, "host", "mac") or "mac").strip().lower()
        for host in (name for name in route_hosts_for_task(task) if name != local):
            claims, problem = self._remote_claims(host)
            if claims is None:
                return (
                    f"the launch claims on the {host} could not be read "
                    f"({problem or 'no reason recorded'}), so I cannot prove '{task_id}' "
                    "is unowned there and I dispatch nothing"
                )
            raw = next(
                (item for item in claims if _text(item.get("task_id")) == task_id),
                None,
            )
            if raw is None:
                continue
            try:
                claim = LaunchClaim.from_dict(raw, task_id=task_id)
            except Exception:
                return (
                    f"the launch claim for '{task_id}' on the {host} is not readable, "
                    "so it is honoured and nothing is dispatched"
                )
            if claim.state != CLAIM_LIVE:
                continue
            beat = _stamp_epoch(claim.heartbeat_at or claim.claimed_at)
            age = max(0, int(self.clock() - beat)) if beat else None
            hold = "live"
            if age is not None and age > CROSS_HOST_STALE_SECONDS:
                hold = "stale_foreign"
            since = f" since {claim.claimed_at}" if claim.claimed_at else ""
            beat_text = f", last beat {age}s ago" if age is not None else ""
            where = "" if host in claim.label else f" on the {host}"
            source = _text(raw.get("source")) or f"{host}'s claims directory"
            return (
                f"claimed by {claim.label}{where}{since} ({hold}{beat_text}; "
                f"source {source}); exactly one launcher owns it, so the loop will "
                "not dispatch it"
            )
        return ""

    def _phantom_worktrees(self) -> list[str]:
        """Worktrees a stopped launch left behind, proven to hold no build.

        Job 199: a launch that failed after creating its worktree used to hold a
        slot for ever (195/196: worktrees present, no Dan session, the loop
        counting phantom slots and blocking 171/191). A released claim whose
        reason is a launch failure, whose worktree still exists and whose slot no
        live or blocked claim holds, is phantom: reported as evidence here and
        not counted as a build slot. Nothing is removed.
        """
        phantoms: list[str] = []
        try:
            claims = self.claims.all()
        except Exception:
            return phantoms
        for claim in claims:
            if claim.state != "released" or not claim.worktree:
                continue
            if not str(claim.release_reason or "").startswith("launch_failed"):
                continue
            path = Path(claim.worktree)
            if not path.is_dir():
                continue
            try:
                holder = self.jobs.slot_holder(path)
            except Exception:
                continue
            if holder:
                continue
            phantoms.append(str(path))
        return phantoms

    def _remote_markers(self) -> list[tuple[str, dict]]:
        """Every durable remote-launch marker the ledger holds."""
        markers: list[tuple[str, dict]] = []
        for key, entry in self.updater.ledger.entries().items():
            name = str(key)
            if not name.startswith("remote_launch:") or not isinstance(entry, dict):
                continue
            if not _text(entry.get("host")):
                continue
            markers.append((name.split(":", 1)[1], entry))
        return markers

    def _dispatch_remote(
        self, task, host: str, *, decision: dict, name: str, eta_minutes: int
    ) -> dict:
        """Stage, verify, dry-run and start the job on ``host``; never guess."""
        task_id = _text(getattr(task, "task_id", ""))
        # Job 199: a remote dispatch claims the task too, through the same lock
        # a manual manage() uses, so the handoff cannot race a local launch. The
        # claim is handed back once the durable remote marker is written (or the
        # handoff fails): the marker, not the claim, is what tracks a remote job.
        claim = None
        try:
            claim = self.claims.try_claim(
                task_id,
                branch=_text(getattr(task, "branch", "")),
                worktree=str(Path(self.settings.worktree_root) / task_id),
                kind=CLAIM_REMOTE,
            )
        except LaunchClaimHeld as exc:
            decision.update(action="skip", reason=str(exc))
            self._pickup_audit(decision)
            return decision
        except Exception as exc:
            decision.update(
                action="skip",
                reason=(
                    f"the launch claim for '{task_id}' cannot be taken "
                    f"({type(exc).__name__}: {exc}), so nothing was dispatched"
                ),
            )
            self._pickup_audit(decision)
            return decision
        # Job 256: a remote handoff is a dispatch in flight too.
        self._dispatch_in_flight += 1
        try:
            handle = self.remote.dispatch(task, host)
        except Exception as exc:  # the SSH path reports, the cycle survives
            reason = f"{type(exc).__name__}: {exc}"[:400]
            # Job 468: the failure is remembered (host + task), so the
            # same dead host does not eat the next cycle's scan too.
            cooldown = self._record_host_failure(host, kind="dispatch",
                                                 task_id=task_id)
            decision["cooldown"] = {"host": host,
                                    "failures": cooldown.get("failures"),
                                    "cooled": cooldown.get("cooled"),
                                    "remaining_seconds": cooldown.get("remaining_seconds")}
            decision.update(
                action="launch_failed",
                reason=f"the {host} dispatch did not start: {reason}",
            )
            self._pickup_audit(decision)
            self._surface(
                key=f"remote_setup:{host}",
                summary=(
                    f"Curator could not dispatch '{name}' to the {host}: {reason}. "
                    f"If the {host} refused the key, the access grant is an owner-approved "
                    "setup step on this tab; no credential is stored anywhere."
                ),
                task_id=task_id,
                branch=_text(getattr(task, "branch", "")),
            )
            self._release_remote_claim(claim, f"launch_failed:remote")
            return decision
        finally:
            self._dispatch_in_flight = max(0, self._dispatch_in_flight - 1)
        handle = dict(handle or {})
        # Job 468: success clears the host/task failure count.
        self._record_host_success(host, task_id=task_id)
        try:
            self.updater.ledger.mark(
                f"remote_launch:{task_id}",
                host=host,
                remote_job_id=_text(handle.get("remote_job_id")),
                log=_text(handle.get("log")),
                remote_task=_text(handle.get("remote_task")),
                dispatched_at=now_iso(),
                dispatched_epoch=self.clock(),
            )
        except OSError as exc:
            self._audit("ledger_write_failed", task=task_id, error=str(exc)[:300])
        decision.update(
            action="launch",
            host=host,
            pid=handle.get("pid"),
            log=_text(handle.get("log")),
            reason=(
                f"dispatched '{name}' to the {host} from Curator's own cycle "
                f"({eta_text(eta_minutes)})"
            ),
        )
        self._cycle_dispatched.append(task_id)
        self._release_remote_claim(claim, f"handed_off:{host}")
        self._pickup_audit(decision)
        self._record_launch(task, decision, name=name, eta_minutes=eta_minutes)
        return decision

    def _release_remote_claim(self, claim, reason: str) -> None:
        """Hand the remote handoff's claim back; a failure is audited, not raised."""
        if claim is None:
            return
        try:
            freed = self.claims.release(claim.task_id, reason, owner=claim.owner)
        except Exception as exc:
            self._audit(
                "claim_release_failed", task=claim.task_id, reason=reason, error=str(exc)[:300]
            )
            return
        self._audit("claim_released", task=claim.task_id, reason=reason, freed=freed)

    def backfill(self) -> list[str]:
        """Name and estimate every job on the record, once per cycle.

        The rule covers the jobs already in flight or staged (121, 122, 123,
        126, 127, 128): the name comes from the job's title, the ETA from its
        planned steps. A recorded name is never changed and a recorded ETA is
        only moved by the slip path, so running this every pass is idempotent.
        """
        now = datetime.fromtimestamp(self.clock(), timezone.utc)
        changed = backfill_store(self.jobs, self._task_store(), now=now)
        if changed:
            self._audit("jobs_named", count=len(changed), jobs=changed[:20])
            self._activity("named", count=len(changed), jobs=changed[:20])
        return changed

    # -- pickup gates --------------------------------------------------------

    def _apply_task_resolution(self, task, resolution) -> None:
        """Relabel one stale task ``complete``/``cancelled``; never delete it.

        Job 246: a terminal resolution is applied ONCE per piece of evidence. A
        later pass that reads the same evidence (a synced copy that still says
        ``approved``) does not append another history line: the memo names what
        was already applied, so the record converges instead of being rewritten
        on every cycle.
        """
        if str(getattr(task, "state", "")) in {"cancelled", "rejected"} and \
                str(resolution.state) != str(getattr(task, "state", "")):
            self._audit(
                "task_resolution_refused_terminal",
                task=resolution.task_id,
                state=str(getattr(task, "state", "")),
                reason="cancelled/rejected terminal (855); automation "
                       "cannot relabel it",
            )
            return False
        if str(resolution.state) == "complete" and \
                str(getattr(task, "state", "")) != "complete":
            # 813/816: merged branch / remote landed / fold alone never
            # completes ev0. Import folded-job verify evidence when it
            # qualifies; otherwise refuse by name, task stays approved.
            from curator_team.evidence_gate import (
                attach_evidence, ensure_completion_evidence)
            jobs = []
            if getattr(resolution, "job_id", ""):
                try:
                    jobs = [self.jobs.load(resolution.job_id)]
                except Exception:
                    jobs = []
            ok, gate_reason, attach = ensure_completion_evidence(task, jobs)
            if not ok:
                self._audit(
                    "task_completion_refused_evidence_gate",
                    task=resolution.task_id, state="approved",
                    reason=gate_reason,
                )
                return False
            if not self.dry_run:
                attach_evidence(task, attach)
        if self.dry_run:
            self._audit(
                "task_resolved_dry_run",
                task=resolution.task_id,
                state=resolution.state,
                reason=resolution.reason,
            )
            return True
        key = f"task:{resolution.task_id}:{resolution.state}:{_digest(resolution.reason)}"
        memo = self.reconciled.seen(key)
        if memo:
            known_state = str(getattr(task, "state", ""))
            if known_state == str(resolution.state):
                # The record already carries this terminal answer: nothing to do.
                self._audit(
                    "task_resolved_already",
                    task=resolution.task_id,
                    state=resolution.state,
                    reason=resolution.reason,
                )
                return True
            # This exact terminal answer was applied once and a stale read (a
            # peer sync, or the label audit's restore direction) put the record
            # back. Restore the same state quietly, with no new history line, so
            # the task converges instead of accumulating a correction per cycle.
            task.state = str(resolution.state)
            try:
                self._task_store().save(task)
            except OSError as exc:
                self._audit(
                    "task_record_failed", task=resolution.task_id, error=str(exc)[:300]
                )
                return False
            self._cycle_writes["already"] += 1
            self._audit(
                "task_resolved_restored",
                task=resolution.task_id,
                state=resolution.state,
                previous=known_state,
                memo=str(memo.get("at") or ""),
                reason=resolution.reason,
            )
            return True
        known = str(getattr(task, "state", ""))
        history = list(getattr(task, "history", []) or ())
        newest = history[-1] if history and isinstance(history[-1], dict) else {}
        already_applied = (
            known == str(resolution.state)
            and _text(newest.get("state")) == str(resolution.state)
            and _text(newest.get("detail")) == _text(resolution.reason)
        )
        if already_applied:
            # The record already carries this terminal answer (a prior pass or a
            # sync wrote it): remember it and write nothing.
            self.reconciled.remember(
                key,
                task=resolution.task_id,
                state=resolution.state,
                reason=_compact(resolution.reason, 300),
            )
            return True
        task.note(resolution.state, CLEARING_ACTOR, resolution.reason)
        try:
            self._task_store().save(task)
        except OSError as exc:
            self._audit("task_record_failed", task=resolution.task_id, error=str(exc)[:300])
            return False
        self.reconciled.remember(
            key,
            task=resolution.task_id,
            state=resolution.state,
            job=resolution.job_id,
            reason=_compact(resolution.reason, 300),
        )
        self._cycle_writes["resolved"] += 1
        self._audit(
            "task_resolved",
            task=resolution.task_id,
            state=resolution.state,
            job=resolution.job_id,
            reason=resolution.reason,
        )
        return True

    def _terminal_strand_answer(self, task, code: str, *, job_id: str = "") -> dict:
        """Job 405: move a proven-terminal strand's task out of ``approved``.

        Cycle 150 (Dec 12 14:29 PT) launched nothing on 28 skips -- 27
        ``stale_strand_terminal`` and one ``worktree_limit`` -- and the queue
        still read as supply, because the pickup named the strands and never
        moved the tasks. A strand that can never run or fold ends its task here:
        one terminal state, the reason in the task's own history, applied once
        per task and answer. The whole record is kept -- nothing is deleted, and
        the history shows the move -- so the owner can still retry or cancel.
        """
        task_id = _text(getattr(task, "task_id", ""))
        known = str(getattr(task, "state", "") or "")
        code = _text(code)
        if not task_id or known != "approved":
            return {"applied": False, "state": known, "task_id": task_id, "code": code}
        # Stack integration: __new__-built loops (467 harness) may not have
        # run __init__; the once-per-pass ledger starts empty, never crashes.
        answered = getattr(self, "_cycle_terminal_tasks", None)
        if not isinstance(answered, dict):
            answered = self._cycle_terminal_tasks = {}
        if answered.get(task_id) == code:
            return {
                "applied": False,
                "state": known,
                "task_id": task_id,
                "code": code,
                "reason": "already answered this pass",
            }
        answered[task_id] = code
        target = "complete" if code == LANDED_BRANCH_CODE else TERMINAL_STRAND_STATE
        named = _text(job_id) or "no job"
        detail = (
            (
                f"its branch already landed in the batch ({named}), so the work is "
                "done and the task is complete instead of approved supply"
            )
            if code == LANDED_BRANCH_CODE
            else (
                f"its strand {named} was proven terminal ({code}) with no live claim "
                "and no session, so the task is cancelled instead of reading as "
                "approved supply; the whole record is kept, so the owner can "
                "retry or cancel"
            )
        )
        resolution = TaskResolution(task_id, target, detail, _text(job_id))
        applied = self._apply_task_resolution(task, resolution)
        answer = {"applied": bool(applied and not self.dry_run),
                  "state": target if applied else known,
                  "task_id": task_id, "code": code}
        self._audit(
            "strand_task_terminal",
            task=task_id,
            state=target,
            code=code,
            job=_text(job_id),
            reason=detail,
        )
        self._activity("strand_task_terminal", task=task_id, state=target, code=code)
        return answer

    def _queue_supply(self, decisions: list[dict]) -> dict:
        """Job 405: publish queue supply apart from the terminal strands.

        The wound: zero fresh dispatchable work, 27 terminal strands, and a
        queue that still read as supply. The two counts are separate here, so a
        reader sees the launches the pickup offered as their own number and the
        tasks it proved terminal as another, never added together.
        """
        dispatchable: set[str] = set()
        terminal: set[str] = set()
        offered: set[str] = set()
        for pick in decisions or ():
            if not isinstance(pick, dict):
                continue
            task_id = _text(pick.get("task_id"))
            if task_id:
                offered.add(task_id)
            code = _text(pick.get("code")) or _text(pick.get("skip"))
            action = _text(pick.get("action"))
            if code in TERMINAL_STRAND_CODES:
                terminal.add(task_id or code)
            elif action in {"launch", "would_launch"}:
                dispatchable.add(task_id or action)
        return {
            "fresh_dispatchable": len(dispatchable),
            "terminal_strands": len(terminal),
            "approved_offered": len(offered),
            "terminated_tasks": len(self._cycle_terminal_tasks),
        }

    def _worktree_usage(self) -> int:
        if self._worktree_count is not None:
            value = self._worktree_count
            return int(value() if callable(value) else value)
        # Job 158: the batch worktree sits under this root on the Mac and is
        # not a build slot; counting it blocked every pickup (3/1).
        # Job 458: this is the same count Dan's preflight takes
        # (:func:`slot_truth`), so the loop cannot offer a launch the builder
        # then blocks on a terminal record's stale directory.
        try:
            truth = slot_truth(
                self.settings.worktree_root,
                self.batch_worktree,
                holder=self.jobs.slot_holder,
                jobs=self.jobs,
            )
        except Exception:
            truth = None
        counted = (
            truth.count
            if truth is not None
            else count_job_worktrees(self.settings.worktree_root, self.batch_worktree)
        )
        # Job 199: a worktree a failed launch left behind with no live claim is
        # phantom, not building, so it never blocks the queue for ever.
        phantoms = set(self._phantom_worktrees())
        phantom_count = (
            sum(1 for path in truth.counted if path in phantoms)
            if truth is not None
            else len(phantoms)
        )
        return max(0, counted - phantom_count)

    def _dependency_problem(self, task) -> str:
        unmet: list[str] = []
        for dependency in getattr(task, "depends_on", []) or []:
            dep = _text(dependency)
            if not dep:
                continue
            try:
                dep_task = self._task_store().load(dep)
            except Exception:
                unmet.append(f"{dep} is not in the task store")
                continue
            if str(getattr(dep_task, "state", "")) == "complete":
                continue
            if any(job_folded(job) for job in self.jobs.by_task(dep)):
                continue
            unmet.append(f"{dep} is {getattr(dep_task, 'state', 'unknown')} and has not folded")
        if unmet:
            return "waiting on " + "; ".join(unmet[:4])
        return ""

    def _landed_sibling(self, job) -> str:
        """A folded record that names this job's task, or ``""``.

        Job 206: a failed report from an earlier attempt is superseded once any
        attempt for the same task has folded. Read across every field a record
        can name the task in (job 148's link), so a missing ``spec.task_id``
        cannot hide the landed attempt.
        """
        task_id = _text((job.spec or {}).get("task_id"))
        if not task_id:
            return ""
        try:
            records = [item for item in self.jobs.all() if item.job_id != job.job_id]
        except Exception:
            return ""
        for other in records_naming_task(records, task_id):
            if job_folded(other):
                return other.job_id
        return ""

    def _job_is_live(self, job) -> bool:
        """True when this attempt is building, never guessed from a failed probe.

        Job 221: the fold reconciliation must not close a task whose duplicate
        attempt is genuinely in flight, and an unreadable liveness answer is
        honoured rather than treated as a stop.
        """
        cache = getattr(self, "_live_cache", None)
        if cache is not None and job.job_id in cache:
            return cache[job.job_id]
        try:
            if self.jobs.slot_state(job.job_id) in SLOT_CLAIMED_STATES:
                result = True
            else:
                evidence = live_evidence(
                    job,
                    alive=lambda job_id: bool(self._builder_state(job_id).get("alive")),
                    worktree_root=self.settings.worktree_root,
                    run=self._run,
                )
                result = bool(evidence.live)
        except Exception:
            result = True
        if cache is not None:
            cache[job.job_id] = result
        return result

    def _live_jobs(self) -> list:
        """Jobs that can really be building: a live slot, never a stale label.

        Job 244: a dispatched/running label with a dead or free slot behind it
        is stale (or folded) and blocks nothing. A live slot claim is proof.
        """
        try:
            claimed_job_ids, _ = self.jobs.live_claims()
        except Exception:
            claimed_job_ids = frozenset()
        return [
            job
            for job in self.jobs.all()
            if job_is_live(
                job, claimed_job_ids=claimed_job_ids, jobs=self.jobs
            )
        ]

    def _blocked_waiting_adoption(self, task, related) -> dict | None:
        """Job 462: the named answer for a blocked_waiting canonical record.

        The Dec 13 strand: jobs 457/459/460 sat blocked on a transient
        ``worktree_limit`` with the backoff long passed and no manager process
        left, and every pickup named them "already building". Here the same
        record becomes an explicit adoption decision: offer it once more, as
        the same canonical task, or name the exact reason it cannot be
        offered. ``None`` means the latest record is not a blocked_waiting
        block at all, so the job 222/451 paths keep owning it.
        """
        latest = related[-1] if related else None
        if latest is None or not latest_blocked_report(latest):
            return None
        task_id = _text(getattr(task, "task_id", ""))
        branch = _text(getattr(task, "branch", ""))
        record: dict = {}
        try:
            entries = list(self.attempts.entries(task_id=task_id, branch=branch))
            retryable = [
                entry
                for entry in entries
                if _text(entry.get("code")).casefold() in RETRYABLE_BLOCKER_CODES
            ]
            chosen = retryable or entries
            record = chosen[-1] if chosen else {}
        except Exception:
            record = {}
        claim_state = ""
        claim_label = ""
        try:
            claim = self.claims.load(task_id)
            if claim is not None:
                claim_state = str(self.claims.state(task_id))
                claim_label = str(getattr(claim, "label", "") or "")
        except Exception:
            # An unreadable claim is honoured below by the claim gate, never
            # guessed free here.
            claim_state = "unreadable"
        try:
            pane = str(self._builder_state(latest.job_id).get("pane") or "")
        except Exception:
            pane = ""
        decision = blocked_retry_decision(
            job=latest,
            record=record,
            claim_state=claim_state,
            claim_label=claim_label,
            pane=pane,
            manager_alive=process_alive,
            now=self.clock(),
        )
        if not decision.get("blocked"):
            return None
        job_id = _text(getattr(latest, "job_id", ""))
        decision["job_id"] = job_id
        decision["window"] = window_key(
            task_id=task_id,
            branch=branch,
            job_id=job_id,
            attempt=int(decision.get("attempt") or 0),
        )
        return decision

    def _strand_blocker(self, task, related) -> str:
        """The job 222 pre-build strand still holding this task's branch, or ``""``.

        Job 244 was right to stop an active label with no slot claim from
        counting as a live build: a prompt-not-ready strand consumes no build
        slot, so it must not make the fill arithmetic lie. It is not nothing,
        though. Its worktree still holds the branch and the manager's bounded
        resume owns it, so launching the task again would mint a duplicate job
        and a second Dan session (the job 222 wound). The pickup names that
        record instead, with its task and branch, and the fold-skip guard stays
        out of it (job 243).
        """
        task_id = _text(getattr(task, "task_id", ""))
        branch = _text(getattr(task, "branch", ""))
        if not task_id or not branch or not related:
            return ""
        records = list(related)
        latest = records[-1] if records else None
        if latest is not None and latest_blocked_report(latest):
            # Job 462: a transient blocked_waiting record is not a live build.
            # The pickup's own adoption decision owns it, so this guard must
            # not name it "already building" on every cycle for ever.
            return ""
        if not self._resumable_strand(task, records):
            return ""
        last = records[-1]
        return (
            f"branch '{branch}' is already building as job {last.job_id} "
            f"(task {task_id}); its prompt never appeared, so the manager's "
            "bounded same-worktree resume owns it"
        )

    def _collision(self, task, related=()) -> str:
        branch = _text(getattr(task, "branch", ""))
        paths = list(getattr(task, "allowed_paths", []) or [])
        strand = self._strand_blocker(task, related)
        if strand:
            return strand
        for job in self._live_jobs():
            spec = job.spec if isinstance(job.spec, dict) else {}
            job_task = _text(spec.get("task_id"))
            blocker = f"live job {job.job_id}" + (
                f" (task {job_task})" if job_task else ""
            )
            other_branch = _text(spec.get("branch"))
            if branch and branch == other_branch:
                return f"branch '{branch}' is already building as {blocker}"
            overlap = _scope_overlap(paths, spec.get("allowed_paths") or [])
            if overlap:
                return (
                    f"scope overlaps {blocker} on '{overlap}', a concrete file "
                    "claim"
                )
        return ""

    # -- §2 helpers ----------------------------------------------------------

    def _builder_state(self, job_id: str) -> dict:
        """Is the job's own tmux pane alive, and is it working or idle?"""
        cache = getattr(self, "_builder_cache", None)
        if cache is not None and job_id in cache:
            return cache[job_id]
        result = self._builder_state_uncached(job_id)
        if cache is not None:
            cache[job_id] = result
        return result

    def _builder_state_uncached(self, job_id: str) -> dict:
        session = f"fb-{job_id}"
        alive = self._run(
            ("tmux", "-L", TMUX_SOCKET, "has-session", "-t", session), timeout=15
        )
        if not alive.ok:
            return {"alive": False, "pane": "absent"}
        pane = self._run(
            ("tmux", "-L", TMUX_SOCKET, "capture-pane", "-p", "-t", session), timeout=15
        ).stdout or ""
        folded = pane.casefold()
        if "working..." in folded or "esc to interrupt" in folded:
            return {"alive": True, "pane": "working"}
        if "enter a coding task" in folded:
            return {"alive": True, "pane": "idle"}
        return {"alive": True, "pane": "unknown"}

    def _run(self, argv, *, cwd=None, timeout: int = 30):
        # Job 453: fold proof probes merge-base --is-ancestor per related
        # record; the same head/batch pair repeats across candidates and
        # pickup. Cache that one read-only probe per cycle.
        cache_key = None
        argv_list = [str(item) for item in argv]
        if argv_list[:3] == ["git", "merge-base", "--is-ancestor"]:
            cache_key = (tuple(argv_list), str(cwd or ""))
            cached = getattr(self, "_ancestor_cache", {}).get(cache_key)
            if cached is not None:
                return cached
        env = safe_env()
        path = env.get("PATH") or "/usr/bin:/bin"
        if not path.startswith(HOMEBREW_BIN + ":"):
            path = f"{HOMEBREW_BIN}:{path}"
        env["PATH"] = path
        try:
            result = self.runner.run(
                argv_list,
                cwd=str(cwd) if cwd is not None else None,
                timeout=timeout,
                env=env,
            )
            if cache_key is not None:
                if not hasattr(self, "_ancestor_cache"):
                    self._ancestor_cache = {}
                self._ancestor_cache[cache_key] = result
            return result
        except Exception as exc:
            from curator_team.manager import CommandResult

            return CommandResult(False, 126, "", f"runner error: {type(exc).__name__}: {exc}")

    # -- shared stores and records -------------------------------------------

    def _task_store(self):
        if self.tasks is None:
            from curator.config import load_settings
            from curator.tasks import TaskStore

            self.tasks = TaskStore(load_settings().data_dir / "tasks")
        return self.tasks

    def _task_for(self, job):
        task_id = _text((getattr(job, "spec", {}) or {}).get("task_id"))
        if not task_id:
            return None
        try:
            return self._task_store().load(task_id)
        except Exception:
            return None

    def _next_in_queue(self):
        """The next approved task with no job yet, and its ETA in minutes.

        Job 148: this must agree with ``pickup`` about a folded task. A task
        whose job record names it in any field, or whose branch is already
        merged into the batch branch, is not "next" — the queue starts after it.
        """
        try:
            approved = queue_order(
                [
                    task
                    for task in self._task_store().all()
                    if str(task.state) == "approved"
                ]
            )
            records = list(self.jobs.all())
        except Exception:
            return None, 0
        batch_sha = (
            batch_head(self._run, self.batch_worktree, self.batch_branch)
            if self.batch_worktree is not None
            else ""
        )
        for task in approved:
            task_id = _text(getattr(task, "task_id", ""))
            if records_naming_task(records, task_id):
                continue
            if task_branch_merged(
                getattr(task, "branch", ""),
                run=self._run,
                batch_worktree=self.batch_worktree,
                batch_branch=self.batch_branch,
                batch_sha=batch_sha,
            ):
                continue
            # "What is next" is the next task this host may actually take, not
            # one routed to another host (standing routing, Dec 10 2026).
            if not should_host_take(
                getattr(self.settings, "host", "mac") or "mac", task
            ):
                continue
            return task, estimate_eta(
                task, now=datetime.fromtimestamp(self.clock(), timezone.utc)
            )[0]
        return None, 0

    # -- §2 blocks on the one owner surface ---------------------------------

    def _surface(self, *, key: str, summary: str, job_id: str = "", task_id: str = "", branch: str = "") -> dict:
        """Put one item on the Approvals tab, once per key, plainly.

        Dedupe is authoritative in the approvals store itself, not only
        the ledger: ledger eviction / attempt-numbered keys re-created
        identical cards (audit Dec 16 13:58, 1,298 kind=other). A pending
        card with the same identity (job + stage for stall/block cards,
        exact summary otherwise) is reused and the ledger re-marked.
        """
        recorded = self.updater.ledger.get(f"surface:{key}")
        if recorded.get("approval_id"):
            return {
                "key": key,
                "outcome": "already_surfaced",
                "approval_id": recorded["approval_id"],
            }
        try:
            identity = _surface_identity(_compact(summary, 500))
            for existing in self.approvals.pending():
                if _surface_identity(str(getattr(existing, "summary", ""))) == identity:
                    try:
                        self.updater.ledger.mark(
                            f"surface:{key}", approval_id=existing.approval_id)
                    except OSError:
                        pass
                    return {
                        "key": key,
                        "outcome": "already_surfaced",
                        "approval_id": existing.approval_id,
                    }
        except Exception as exc:
            self._audit("surface_dedupe_failed", key=key,
                        error=f"{type(exc).__name__}: {exc}"[:300])
        request = {
            "kind": "other",
            "branch": _text(branch) or "cos/online",
            "requester": "curator",
            "scope": [],
            "reversible": True,
            "money": False,
            "delete": False,
            "external_message": False,
            "external_call": False,
            "credential_disclosure": False,
            "directed_by_owner": False,
            "owner_imessage": False,
        }
        try:
            approval, _ = self.approvals.submit(request, summary=_compact(summary, 500))
        except Exception as exc:
            self._audit("surface_failed", key=key, error=f"{type(exc).__name__}: {exc}"[:300])
            return {"key": key, "outcome": "failed", "reason": str(exc)[:300]}
        try:
            self.updater.ledger.mark(f"surface:{key}", approval_id=approval.approval_id)
        except OSError as exc:
            self._audit("ledger_write_failed", key=key, error=str(exc)[:300])
        self._activity(
            "surfaced",
            key=key,
            job=job_id,
            task=task_id,
            approval=approval.approval_id,
            summary=_compact(summary, 300),
        )
        self._audit("surfaced", key=key, job=job_id, task=task_id, approval=approval.approval_id)
        return {"key": key, "outcome": "surfaced", "approval_id": approval.approval_id}

    # -- logging -------------------------------------------------------------

    def _pickup_audit(self, decision: dict) -> None:
        decision["line"] = decision_line(decision)
        # Job 262: every pickup decision carries its branch and its named
        # dispatch/skip record, so the audit log itself answers where a launch
        # went and which exact gate refused a skip.
        attach_record(decision)
        self._audit(
            "pickup",
            task=decision.get("task_id"),
            action=decision.get("action"),
            reason=decision.get("reason"),
            name=decision.get("name"),
            branch=decision.get("branch"),
            slot=decision.get("slot"),
            record=record_naming(decision.get("record") or {}),
            eta_minutes=decision.get("eta_minutes"),
            pid=decision.get("pid"),
            # Job 226: the decision names its source and age, and the routing
            # route, so the audit answers "why was the Dell idle" directly.
            source=decision.get("source"),
            age_text=decision.get("age_text"),
            hosts=decision.get("hosts"),
            host=decision.get("host"),
            line=decision["line"],
            selection=decision.get("selection"),
        )

    def _record_decisions(self, decisions: list[dict]) -> list[dict]:
        """Job 226: write one app-readable line per candidate to the activity log.

        ``audit/activity.jsonl`` is the loop's own trail that the app feed and
        the dashboard read (job 162). Each line carries task, name, action,
        source, age, route and the exact reason, so a free slot that did not
        dispatch names why instead of stalling in silence.
        """
        for decision in decisions:
            attach_record(decision)
            self._cycle_decisions.append(decision)
            line = (
                _text(decision.get("line"))
                if decision.get("custom_line")
                else decision_line(decision)
            )
            decision["line"] = line
            self._activity(
                "loop_decision",
                task=decision.get("task_id") or "",
                name=decision.get("name") or "",
                action=decision.get("action") or "",
                host=decision.get("host") or "",
                branch=decision.get("branch") or "",
                slot=decision.get("slot") or "",
                record=record_naming(decision.get("record") or {}),
                hosts=decision.get("hosts") or [],
                source=decision.get("source") or "",
                age_seconds=decision.get("age_seconds"),
                age_text=decision.get("age_text") or "",
                dell_eligible=bool(decision.get("dell_eligible")),
                dell_note=decision.get("dell_note") or "",
                reason=decision.get("reason") or "",
                line=line,
                # Job 236: the per-host counts behind the pick ride the
                # app-readable line too, so a later read can quote why this
                # host was chosen (job 224 wrote them only to the audit log).
                selection=decision.get("selection") or [],
            )
        # Job 405: the queue supply reading is published with the decisions, so
        # the fresh count and the terminal strands are never added together.
        self._cycle_supply = self._queue_supply(self._cycle_decisions)
        return decisions

    def _activity(self, event: str, **detail) -> None:
        if self.activity is None:
            return
        try:
            self.activity.record(
                {
                    "kind": "curator-activity",
                    "event": event,
                    "detail": _detail_json(detail),
                }
            )
        except Exception:
            pass

    def _audit(self, event: str, **detail) -> None:
        if self.audit is None:
            return
        try:
            self.audit.record(
                {
                    "kind": "curator-online",
                    "event": event,
                    "detail": _detail_json(detail),
                }
            )
        except Exception:
            pass


def _detail_json(detail: dict, limit: int = 1500) -> str:
    """One journal ``detail`` under ``limit`` that is always valid JSON.

    Job 262: the named dispatch record made some pickup rows longer than the
    journal's bound, and slicing the serialized JSON left an unterminated string
    that no reader could parse — a dispatch line could vanish from the live read
    it was written for. An over-long row now trims its longest string values
    (marked ``…[trimmed]``) or falls back to the naming fields, so the row is
    always readable.
    """
    payload = json.dumps(detail, sort_keys=True, default=str)
    if len(payload) <= limit:
        return payload
    trimmed = dict(detail)
    keys = sorted(
        (name for name, value in trimmed.items() if isinstance(value, str)),
        key=lambda name: len(trimmed[name]),
        reverse=True,
    )
    for name in keys:
        if len(json.dumps(trimmed, sort_keys=True, default=str)) <= limit:
            break
        trimmed[name] = trimmed[name][:160] + "…[trimmed]"
    payload = json.dumps(trimmed, sort_keys=True, default=str)
    if len(payload) <= limit:
        return payload
    compact = {
        name: trimmed[name]
        for name in ("action", "task", "branch", "host", "slot", "reason", "line")
        if name in trimmed
    }
    compact["detail_trimmed"] = True
    payload = json.dumps(compact, sort_keys=True, default=str)
    return payload if len(payload) <= limit else json.dumps({"detail_trimmed": True})


__all__ = [
    "CuratorOnline",
    "CycleSummary",
    "CycleJournal",
    "ReconciledStore",
    "read_cycle_journal",
    "read_cycle_journal_history",
    "render_cycle_journal",
    "JOURNAL_STALE_INTERVALS",
    "loop_git_head",
    "loop_batch_head",
    "STALE_CODE",
    "STALE_CODE_DEFERRED",
    "DEFAULT_INTERVAL_SECONDS",
    "DEFAULT_MAX_WORKTREES",
    "LAUNCH_GRACE_SECONDS",
    "APP_ONLY_EVENTS",
    "AUTOPILOT_QUESTION",
    "autopilot_policy",
    "ManagerLauncher",
    "QUIET_END",
    "QUIET_START",
    "STAGES",
    "TeamUpdater",
    "UpdateFeed",
    "UpdateLedger",
    "classify_owner_message",
    "compose_blocker_update",
    "FLAG_BLOCKERS_UNKNOWN",
    "flag_blockers_step",
    "compose_fold_report",
    "compose_stage_update",
    "no_show_due",
    "estimate_eta",
    "eta_text",
    "flag_key",
    "job_folded",
    "job_name",
    "latest_report",
    "plan_steps",
    "stage_for",
    "summarize_cycle",
]
