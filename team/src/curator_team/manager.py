"""Curator as manager: one approved COS task, dispatched, babysat and folded.

Owner direction (Dec 4, 2026): *"Curator should babysit tmux. Curator should
slowly be taking the reins from you completely and running on its own before you
allow him to touch Hustler HQ."*

This module is the part of that handover that can be written and tested today: a
job runner that does what the building manager still does by hand.

1. load the stored COS task, require an approved state and re-verify the owner
   approval digest (constant-time compare) before anything is built;
2. build the established ``{spec, owner}`` job request, with ``base_sha`` taken
   from the batch branch's current head;
3. dispatch through Melisa's builder step (authorize + ``melisa.dispatch``), so
   the job worktree is created on the launch path; the builder's Freebuff
   handoff runs no non-interactive probe and the manager then drives the
   prepared worktree in Dan's interactive tmux session (job 179: a fresh
   launch must never be a ``launch``-only handoff that never builds);
4. start the Freebuff session in the job worktree (tmux on the Mac/Dell, the
   ConPTY session lane on Windows — job 180), wait for its input prompt to
   appear in the pane, and only then send the short prompt that points at the
   prepared Dan prompt file;
5. poll for completion — a new commit on the job branch, or Freebuff back at its
   input prompt — inside a bounded runtime and re-prompt budget, handling any
   Freebuff ad on the way (close it with its own key, or close and reopen the
   app with ``--continue`` so the same session continues; job 138);
6. verify: the diff is limited to the task's allowed paths, the worktree is
   clean, and the full suite passes with the project venv;
7. fold: fetch origin's batch head, replay the job branch onto that exact head
   (a clean rebase only, conflicts stop and report), re-run the suite, and push
   only the gated SHA with a lease expecting the fetched origin head, so a batch
   that moved mid-fold refuses the push instead of being overwritten; then read
   origin back, fast-forward the local batch checkout to it, stop the job's tmux
   session, restart the Mac services and check web health;
8. write a status report, record the outcome on the job record so the briefing,
   the notifier and the dashboard read a folded job as folded, and iMessage the
   report through ``curator_apple`` only when it is outside quiet hours.

Hard bounds, enforced by the code (not by convention):

- the merge target is never ``main``/``master``/``trunk``/``develop``/``release``
  nor the project default branch — a protected batch branch is refused outright;
- no branch, worktree or data is ever deleted, and no stale tip is ever forced:
  the only Git writes are a ``fetch``, a clean ``rebase`` of the job branch onto
  the fetched origin head, an exact-SHA ``--force-with-lease=<branch>:<origin>``
  push of the gated commit, and a local ``merge --ff-only``/``reset --hard`` to
  the head origin was read back holding;
- a job worktree is claimed in the job store with the manager's pid, host and a
  heartbeat; another agent may not remove or reuse it while the claim is live or
  blocked, and the slot frees only on a fold, a cancel or a proven-dead manager;
- every subprocess call is argv-only with ``shell=False`` and a timeout, and the
  tmux/git/launchctl/pytest paths sit behind one injectable runner;
- ``manage()`` never raises: refusals and failures come back as a
  :class:`ManagerResult`, and every step is audited to a JSONL file under the
  team data directory.

Job 123: the job record's own ``task_plan`` is the progress plan. It is written
before any work starts, and a step is marked done only on the proof this
manager observed (dispatch confirmed the scope, the checkout is present and
claimed, a new commit landed, the checks passed, the fold landed). The percent
every bar reads is steps done / steps total, in ``curator_team.progress``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

from curator.audit import AuditLog
from curator.learning import Measurement, SolvedJob
from curator_team.approvals import classify
from curator_team.one_list import adopts_at_head_after_reopen as _adopts_at_head_after_reopen
from curator_team.vision import COS_VISION
from curator_team import (
    fleet_accounts,
    freebuff_accounts,
    freebuff_ads,
    freebuff_login,
    gitops,
    progress as job_progress,
    repo_views,
    windows_lane,
)
from curator_team.attempts import (
    BLOCKER_TERMINAL,
    BLOCKER_TRANSIENT,
    TRANSIENT_BACKOFF_SECONDS,
    TRANSIENT_RETRY_LIMIT,
    AttemptLedger,
    attempt_fingerprint,
)
from curator_team.bridge import BridgeError
from curator_team.build_host import BUILD_HOSTS
# Job 294: one host-level full-suite gate. A gate run and a Dan full-suite
# check on this host serialize through it; the bounded wait is one suite.
from curator_team.gate_lock import (
    MAX_WAIT_SECONDS as SUITE_GATE_WAIT_SECONDS,
    HostGate,
)
from curator_team.launch_claim import (
    CLAIM_MANUAL,
    LaunchClaimHeld,
    LaunchClaimStore,
    RELEASE_FOLDED,
    launch_kind,
)
from curator_team import melisa_pull
from curator_team.melisa import MelisaLaunchError
from curator_team.checks import safe_env
from curator_team.git_preflight import (
    MANAGER_COMMIT_OUTCOME,
    ManagerCommitHandoffStore,
    manager_commit_record,
)
from curator_team import tiered_verify, tmp_cleanup, verify_scope, zombie_reap
from curator_team.config import TeamSettings
from curator_team.contracts import (
    FORBIDDEN_BRANCHES,
    Check,
    OwnerApproval,
    TeamContractError,
    now_iso,
    path_in_scope,
)
from curator_team.approvals import ApprovalStore
from curator_team.store import SLOT_CLAIMED_STATES, SLOT_RELEASE_FOLDED
from curator_team.terminal_naming import (
    NAME as TERMINAL_NAMING_NAME,
    TerminalNamingStore,
    naming_detail,
    naming_signature,
)
from curator_team.workflow import (
    SIGNED_TASK_STATES,
    load_request,
    verify_request_digest,
)

TMUX_SOCKET = "cos-test"
HOMEBREW_BIN = "/opt/homebrew/bin"
MAC_SERVICES = ("com.cos.curator-web", "com.cos.status-peer", "com.cos.melisa")
PROTECTED_BRANCHES = frozenset(set(FORBIDDEN_BRANCHES) | {"main", "master"})

DEFAULT_BATCH_BRANCH = "cos/batch"
DEFAULT_MAX_RUNTIME_SECONDS = 1800
DEFAULT_MAX_RETRIES = 1
DEFAULT_POLL_SECONDS = 10
MAX_RUNTIME_LIMIT = 14_400
MAX_RETRIES_LIMIT = 5
# Job 225: the batch can move while a job is verified and rebased (211 folded
# during 222's verify, 219 during 223's gate). The fold therefore retries a
# bounded number of times, and every attempt re-fetches origin, replays the job
# branch onto the origin head it just read, re-runs the gate and leases exactly
# that head. An origin that never settles stops inside this budget with a named
# ``push_failed``, never an endless manual fold.
FOLD_ATTEMPT_LIMIT = 3
MAX_FOLD_ATTEMPTS = 5
FOLD_BACKOFF_SECONDS = 15
FOLD_BACKOFF_MAX_SECONDS = 60
FOLD_FETCH_TIMEOUT_SECONDS = 120
FOLD_PUSH_TIMEOUT_SECONDS = 180
SUITE_TIMEOUT_SECONDS = 1800
# Job 483: verify runs only the focused files and holds a hard 600s bound, so a
# job no longer spends its whole 1800s window on a full suite it never needed.
FOCUSED_SUITE_TIMEOUT_SECONDS = verify_scope.FOCUSED_SUITE_TIMEOUT_SECONDS
# The live manager re-affirms its worktree slot this often while it supervises;
# the store treats a beat older than its own TTL as blocked, never dead.
SLOT_HEARTBEAT_SECONDS = 60
# A restarted Mac service answers ``/health`` a few seconds after
# ``launchctl kickstart`` returns, so one immediate probe is a false failure.
# Retry with backoff inside this budget before declaring the service unhealthy;
# the same shape as ``probe_with_retry`` in scripts/ops/cos_update.py.
HEALTH_RETRY_TOTAL_SECONDS = 30.0
HEALTH_RETRY_INITIAL_SECONDS = 2.0
HEALTH_RETRY_MAX_INTERVAL_SECONDS = 5.0
# The job's true terminal state after a fold. It is written both as the
# record's top-level state and as its history entry, which briefing, notify and
# the dashboard already read as the full folded bar.
FOLDED_JOB_STATE = "folded"
# Job 184: Freebuff's login screen is a stop that needs a human, reported as its
# own outcome so the record, the report and the blocker flag all name it.
LOGIN_OUTCOME = "blocked_on_login"
# Job 188: a blocked dispatch stops the run before any tmux session. A terminal
# block is a completed manager run (the CLI exits 0, so a supervisor's
# KeepAlive={SuccessfulExit:false} does not restart it); a transient block waits
# out the ledger's persisted backoff and exits 1, so the only retries are the
# bounded ones the ledger allows.
TERMINAL_BLOCKED_OUTCOME = "blocked_terminal"
BLOCKED_WAITING_OUTCOME = "blocked_waiting"
# Job 199: another launcher owns this task's claim. The run stands down before
# any branch, worktree or session exists and its record names that owner; the
# CLI exits 0 because nothing failed (a supervisor must not restart a loser).
CLAIM_HELD_OUTCOME = "claim_held"
# The release reason recorded on a claim this run hands back without folding.
CLAIM_FAILED_REASON = "launch_failed"
DEFAULT_CHECK_LABEL = "suite"
SUITE_ARGV = ("python3", "-m", "pytest", "tests/", "-q")
# Job 193: verify must use a runner this interpreter actually has. The Surface's
# melisa venv has no pytest, so ``python -m pytest`` exited 1 with "No module
# named pytest" and a clean job was recorded tests_failed although the suite
# never ran. unittest discover is the fallback (the suite is unittest-based); a
# host with neither runner gets a named unavailable outcome that claims no
# failure, never a false tests_failed.
UNITTEST_ARGV = ("-m", "unittest", "discover", "-s", "tests", "-q")
SUITE_RUNNERS = ("pytest", "unittest")
VERIFY_UNAVAILABLE_OUTCOME = "verify_unavailable"
IDLE_MARKERS = ("❯", "> ", "freebuff>")
# Freebuff's TUI only accepts a prompt once it has drawn its input placeholder,
# and it draws a footer underneath it, so the placeholder is never the last
# line of the pane. Both signals are matched anywhere in the whole capture.
READY_MARKER = "Enter a coding task"
IDLE_PROMPT_MARKER = "Enter a coding task or / for commands"
# Job 283: the nudge sent when an ad persists over a usable input box, so Dan
# continues the same work instead of sitting idle behind the banner (the live
# Dell run ended ad_blocked and needed a hand-sent continue).
AD_RESUME_PROMPT = (
    "Continue the task from where you left off and commit on this branch. "
    "Ignore the ad banner in the pane and do not restart the work."
)
WORKING_MARKER = "working..."
INTERRUPT_MARKER = "esc to interrupt"
DEFAULT_READY_TIMEOUT_SECONDS = 60
READY_POLL_SECONDS = 2
MAX_READY_TIMEOUT_SECONDS = 600
# Job 216: a pane that showed no input prompt is rechecked in the same session
# and worktree before the run declares ``session_not_ready``. The recheck is
# bounded and short, so an eight-second wait still fails inside a minute.
READY_RECHECK_SECONDS = 10
READY_RECHECK_LIMIT = 2
# Job 279: an *empty* pane is a Freebuff process that has not drawn anything
# yet, not a rendered screen that failed to show the prompt. The Dell manage
# launches at 13:32 and 13:46 PT polled 80.28s/80.25s and found the pane empty
# on every capture, while the same tmux command drew its prompt 24-35s into a
# manual start with two suites and two Dans on the box. So an empty pane gets
# one longer bounded start window, and only while every capture was empty. A
# rendered non-ready pane keeps the normal window, and a login screen still
# fails at once (job 184). Bounded like every other window.
EMPTY_START_TIMEOUT_SECONDS = 240
# Job 279: the startup fields the first wait measures. The recaptures and
# rechecks that follow may set their own verdict, but they must not erase what
# the first wait saw of the start of the session (an empty window used, the
# first non-empty capture), so the report keeps these from the first wait.
STARTUP_WAIT_FIELDS = (
    "first_pane_seconds",
    "first_pane_state",
    "empty_polls",
    "empty_window_seconds",
)
# Job 216: a pre-199 strand (a branch_exists block with no claim file at all)
# is adopted once when the branch holds no commits beyond its base. A branch
# that does hold commits is never touched: its head is saved as evidence and a
# resume/adopt card waits for the owner.
STRAND_NEEDS_OWNER_OUTCOME = "strand_needs_owner"
# Dec 14 2026 Mac root: every dispatchable Mac task's branch already held
# commits beyond the base, so the strand plan carded for the owner on every
# ~25s Melisa cycle, the producer re-offered the same tasks, and Dan never
# started (0/3 beside open acct-5/6). Resuming a committed strand in its
# own worktree is scoped, reversible, no-money, no-delete work Melisa owns:
# commits and dirty work are preserved untouched (never rebased/reset).
# Bounded per branch head so a Dan that makes no new commit cannot loop:
# past the bound the owner card returns, and the producer stops re-offering.
STRAND_ADOPT_WITH_COMMITS_LIMIT = 2
STRAND_UNAVAILABLE_OUTCOME = "strand_unavailable"
STRAND_BLOCK_CODES = frozenset({"branch_exists", "branch_owned"})
# Job 222: a run that stopped before Dan could build (the prompt never appeared,
# the pane went idle without a commit, the build was interrupted, or the session
# could not start) is resumed in the SAME worktree and branch by the next run.
# The resume is bounded on disk and paced with a backoff, so it can never become
# the endless relaunch the 198/201/205..219 batch was.
# Job 250: a Dan session can vanish mid-build — the 247 session disappeared
# three times (07:28, 07:38, 07:43 PT) and its tmux server went away once. The
# supervisor detects the missing session on its next poll, re-enters the SAME
# worktree with the SAME claim (dirty work untouched) and re-sends the prompt
# inside this bound; past it the run stops as the named ``session_vanished`` and
# the next run's bounded strand resume takes over, never a silent idle slot.
SESSION_VANISHED_OUTCOME = "session_vanished"
SESSION_VANISHED_RESUME_LIMIT = 3
# Dec 15 2026 Dell wedge (696/738): the prompt was typed into Dan's input
# box and Enter was pressed, but the chat never started -- the pane sat on
# the welcome screen (not_started) with the prompt unsent while the manager
# polled to its 1800s runtime and Melisa counted the slot full. Submission
# is now verified from the pane, Enter is retried a bounded number of
# times, and a proven-unsent prompt fails named in seconds, never silently.
PROMPT_ENTER_ATTEMPTS = 5
# Burst typing is paste-detected by the TUI and Enter is swallowed as a
# paste newline (Dec 15 Dell proof rounds 1-3, prompt visible, 3 Enters,
# never submitted). Type at a human pace instead.
PROMPT_TYPE_CHUNK_CHARS = 20
PROMPT_TYPE_CHUNK_SETTLE_SECONDS = 0.1
PROMPT_VISIBLE_TIMEOUT_SECONDS = 20
PROMPT_SUBMIT_SETTLE_SECONDS = 2
# Dec 15 2026 Dell proof root (live stty evidence): a wedged pane's tty was
# still cooked (icanon echo isig) minutes after the welcome screen rendered
# -- Freebuff had drawn the input box but never set raw mode, so the typed
# prompt echoed by the line discipline BELOW the status line, never entered
# the input box, and Enter was a cooked newline, not a submit. A healthy
# pane is raw (-icanon -echo) within seconds. Never type into a cooked
# pane: wait bounded for raw mode, fail named if it never comes, and count
# the prompt visible only inside the input box (cooked echo below the box
# false-positived the old whole-pane fragment match).
PROMPT_RAW_TIMEOUT_SECONDS = 240
# Cooked past this bound: set raw termios on the pane tty ourselves
# (TUI drew its input box; cooked echo is the only blocker), then keep
# waiting bounded. P6/P7/P8 fresh panes stayed cooked past 60s.
PROMPT_RAW_FORCE_AFTER_SECONDS = 20
PROMPT_UNSENT_OUTCOME = "prompt_unsent"
# Poll-side backstop: a not_started pane with no commit for this many
# consecutive polls past the idle grace is wedged, not working. One extra
# Enter is tried (the prompt may already sit in the box); past the bound
# the run ends named prompt_unsent and its session is reaped so the slot
# frees for refill instead of holding to the runtime deadline.
WEDGE_CONFIRM_POLLS = 6
WEDGE_ENTER_ATTEMPTS = 2
WEDGE_PANE_AGE_SECONDS = 180
RESUME_OUTCOMES = frozenset(
    {
        "session_not_ready",
        "idle_without_commit",
        PROMPT_UNSENT_OUTCOME,
        "interrupted",
        "timeout",
        "tmux_failed",
        SESSION_VANISHED_OUTCOME,
    }
)
RESUME_ATTEMPT_LIMIT = 3
RESUME_BACKOFF_SECONDS = 60
RESUME_EXHAUSTED_OUTCOME = "resume_exhausted"
# Job 222: one failed adoption attempt is named, so an unadoptable strand is
# never retried for ever; the branch and worktree are kept either way.
STRAND_UNAVAILABLE_CODE = "strand_unavailable"
# Job 247: a folded task is never adopted again. The 06:51 PT wound: 243 had
# folded (7b70113), yet the manage242/243 supervisors strand-adopted folded
# duplicates j-f1070f07e23e/j-5ef4e96c703e from clean worktrees at the batch,
# because strand adoption never consulted the fold-skip job 243 added to the
# loop. Every dispatch and every adoption now asks it first and stops with
# this named outcome: no adoption, no Dan session, no new claim or slot. It is
# terminal (``ok`` is true, so the CLI exits 0 and a supervisor does not
# restart it) and it writes nothing to the folded record it reads.
FOLDED_SKIP_OUTCOME = "folded_skip"
# Freebuff keeps its input placeholder on screen for a few seconds after a
# prompt is typed, before it draws the working indicator. Idle is therefore
# ignored for a grace window after every send, and only counts after it has
# persisted across consecutive polls.
DEFAULT_IDLE_GRACE_SECONDS = 30
MAX_IDLE_GRACE_SECONDS = 600
# Dec 15 2026 Dell ledger slices (connectors, fleet-8-of-8): Dan was
# actively working (session log through the whole window, commits landed
# minutes later) while his pane showed the idle placeholder without the
# working/interrupt markers, so 2 idle polls settled both runs
# idle_without_commit at ~100s. Idle now needs more consecutive polls
# AND an unchanged pane across them (see _poll): a working Dan's pane
# keeps changing even when the markers are absent.
IDLE_CONFIRM_POLLS = 4
TEST_COUNT_PATTERN = re.compile(r"(\d+) passed")
UNITTEST_RAN_PATTERN = re.compile(r"Ran (\d+) tests?")
UNITTEST_FAILED_PATTERN = re.compile(r"FAILED \((.+?)\)")
# Job 232: the tmp audit-dir cleanup race (a late writer creating a file while
# its owner removes a temp dir) failed job 228's 5,004-test gate with
# ``OSError: [Errno 39] Directory not empty: '/tmp/tmpp87ue92_/audit'`` and left
# a committed clean job stranded on a manual rebase+regate (5,047 PASS). Only
# that named class is retried, exactly once, in the same worktree with the
# claim held; both runs are quoted. Anything else is a real failure and stops
# at once, so the retry can never mask a red suite and can never loop.
VERIFY_FLAKE_RETRY_LIMIT = 1
VERIFY_FLAKE_PATTERNS = ("Directory not empty", "Errno 39")
VERIFY_FLAKE_TMP_MARKERS = ("/tmp/", "/var/folders/", "/private/var/", "tempfile")

# Job states whose record a later run must never track: there is no work in
# them to resume (job 179, the cancelled first attempt at 175).
UNTRACKABLE_JOB_STATES = frozenset({"cancelled"})

# Outcomes that stop the run before any work is dispatched.
REFUSAL_OUTCOMES = frozenset(
    {
        "bad_limits",
        "missing_task",
        "not_approved",
        "digest_mismatch",
        "no_batch_branch",
        "owner_gated",
        "protected_branch",
        "prompt_unavailable",
        # Job 149: the launch could not go through Melisa. It is a reported
        # stop with its reason, never a blocked job or an approval card.
        "melisa_unavailable",
    }
)


class ManagerError(RuntimeError):
    """Internal failure; never escapes ``manage()``."""


@dataclass(frozen=True)
class CommandResult:
    """One bounded argv call's result."""

    ok: bool
    code: int = 0
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    # Job 483: what a timed-out run's bounded process-group reap proved.
    reaped: dict | None = None

    @property
    def detail(self) -> str:
        return ((self.stderr or self.stdout or "").strip())[-600:]


class SubprocessRunner:
    """The only place this module starts a process: argv, no shell, a timeout."""

    def run(self, argv, *, cwd=None, timeout: int = 120, env=None) -> CommandResult:
        arguments = [str(item) for item in argv]
        if not arguments:
            return CommandResult(False, 126, "", "an empty command is not runnable")
        # ``subprocess`` raises the same FileNotFoundError for a missing program
        # and a missing cwd, which reported a deleted worktree as "command not
        # found: tmux". Check the cwd, and attribute the error if it slips past.
        if cwd is not None and not Path(cwd).is_dir():
            return CommandResult(False, 2, "", f"working directory does not exist: {cwd}")
        # Job 483: a timed-out command is killed with its whole process group,
        # not just its own pid, so pytest's children and Dan's shell cannot
        # linger holding a slot. POSIX starts a new session; Windows keeps the
        # old single-pid kill (the ConPTY lane owns its own session stop).
        start_new_session = os.name != "nt"
        effective_env = dict(env) if env else safe_env()
        # Dec 13 2026 Mac session_vanished root: launchd gives Melisa (and the
        # manage drivers she orders) PATH=/usr/bin:/bin:/usr/sbin:/sbin, with
        # no Homebrew, and tmux lives only in /opt/homebrew/bin. Session start,
        # capture and send-keys passed _tmux_env() (Homebrew first) so Dan
        # started and took the prompt, but the bare has-session probe in
        # _session_alive ran here with the launchd PATH, got 127 command not
        # found, and read a live Dan as vanished: resume hit duplicate
        # session three times, then the reap stopped the real session. Every
        # tmux argv through this runner therefore gets the Homebrew PATH the
        # manager has always used, whoever the caller is (clearing, Melisa
        # and takeover probes share this runner and the same false-absent).
        if arguments[0] == "tmux" and os.name != "nt":
            path = effective_env.get("PATH") or "/usr/bin:/bin:/usr/sbin:/sbin"
            if HOMEBREW_BIN not in path.split(":"):
                effective_env["PATH"] = f"{HOMEBREW_BIN}:{path}"
        try:
            proc = subprocess.Popen(
                arguments,
                cwd=str(cwd) if cwd is not None else None,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=effective_env,
                shell=False,
                start_new_session=start_new_session,
            )
        except FileNotFoundError as exc:
            if cwd is not None and str(getattr(exc, "filename", "") or "") == str(cwd):
                return CommandResult(False, 2, "", f"working directory does not exist: {cwd}")
            return CommandResult(False, 127, "", f"command not found: {arguments[0]}")
        except OSError as exc:
            return CommandResult(False, 126, "", f"{arguments[0]} could not start: {exc}")
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            reap = {"reaped": False, "reason": "timeout_before_reap"}
            if start_new_session:
                reap = zombie_reap.reap_group(proc.pid)
            else:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                out, err = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                out, err = "", ""
            return CommandResult(
                False,
                124,
                (out or "")[:400_000],
                (
                    (err or "")
                    + f"\n{arguments[0]} timed out after {timeout}s; "
                    f"process group {'reaped' if reap.get('reaped') else 'not reaped'}"
                )[:400_000],
                timed_out=True,
                reaped=reap,
            )
        return CommandResult(
            ok=proc.returncode == 0,
            code=proc.returncode,
            stdout=(out or "")[:400_000],
            stderr=(err or "")[:400_000],
        )


def default_health_check(url: str, *, timeout: float = 5.0) -> dict:
    """Answer ``/health`` on loopback only; anything else is simply not ok."""
    import urllib.request

    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - loopback
            return {"ok": 200 <= int(response.status) < 300, "status": int(response.status)}
    except Exception as exc:  # a probe must never raise into the run
        return {"ok": False, "error": str(exc)[:200]}


def default_python() -> str:
    """The project venv interpreter when it exists, otherwise this one."""
    candidate = Path.home() / "Desktop" / "COS" / ".venv" / "bin" / "python"
    return str(candidate) if candidate.exists() else sys.executable


@dataclass
class ManagerResult:
    """What one ``manage()`` call did. Always returned, never raised."""

    task_id: str
    outcome: str = "pending"
    ok: bool = False
    refused: bool = False
    dry_run: bool = False
    job_id: str | None = None
    tracked_job_id: str | None = None
    attempt: int | None = None
    worktree: str | None = None
    manager_pid: int | None = None
    started_at: str | None = None
    finished_at: str | None = None
    seconds: float | None = None
    started_seconds: float | None = None
    branch: str | None = None
    base_sha: str | None = None
    head_sha: str | None = None
    test_count: int | None = None
    changed_paths: tuple[str, ...] = ()
    # Job 697: deterministic tiered verify evidence (affected set, Tier B
    # harness, known-red baseline and acceptance mapping).
    tiered_verify: dict = field(default_factory=dict)
    re_prompts: int = 0
    request: dict | None = None
    report: dict | None = None
    report_path: str | None = None
    steps: list[dict] = field(default_factory=list)
    # Job 188: the builder's machine-readable blocker code for a stopped run.
    blocker_code: str = ""
    # Branch head this run adopted with commits beyond the base, if any;
    # recorded on the run so the per-head adoption bound survives restarts.
    strand_adopted_head: str = ""
    # Job 222: the measured prompt-ready latency (seconds, polls, window) when a
    # pane was waited on, so the report says what was observed, not what was slept.
    prompt_ready: dict | None = None
    error: str = ""

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "job_id": self.job_id,
            "tracked_job_id": self.tracked_job_id,
            "attempt": self.attempt,
            "worktree": self.worktree,
            "manager_pid": self.manager_pid,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "seconds": self.seconds,
            "branch": self.branch,
            "base_sha": self.base_sha,
            "head_sha": self.head_sha,
            "outcome": self.outcome,
            "ok": self.ok,
            "refused": self.refused,
            "dry_run": self.dry_run,
            "test_count": self.test_count,
            "changed_paths": list(self.changed_paths),
            "tiered_verify": dict(self.tiered_verify or {}),
            "re_prompts": self.re_prompts,
            "request": self.request,
            "report": self.report,
            "report_path": self.report_path,
            "steps": list(self.steps),
            "blocker_code": self.blocker_code,
            "strand_adopted_head": self.strand_adopted_head,
            "prompt_ready": dict(self.prompt_ready or {}),
            "error": self.error,
        }

    def markdown(self) -> str:
        lines = [
            f"## COS curator-manager — {self.job_id or self.task_id}",
            "",
            f"- task: {self.task_id}",
            f"- job: {self.job_id or 'not dispatched'}",
        ]
        if self.tracked_job_id and self.tracked_job_id != self.job_id:
            lines.append(f"- tracked job: {self.tracked_job_id}")
        if self.attempt is not None:
            lines.append(f"- attempt: {self.attempt}")
        if self.worktree:
            lines.append(f"- worktree: `{self.worktree}`")
        lines.append(f"- outcome: **{self.outcome}**")
        if self.branch:
            lines.append(f"- branch: `{self.branch}`")
        if self.base_sha:
            lines.append(f"- base: `{self.base_sha[:12]}`")
        if self.head_sha:
            lines.append(f"- head: `{self.head_sha[:12]}`")
        if self.test_count is not None:
            lines.append(f"- tests: {self.test_count} passed")
        if self.changed_paths:
            lines.append("- changed paths: " + ", ".join(self.changed_paths[:10]))
        if self.re_prompts:
            lines.append(f"- re-prompts: {self.re_prompts}")
        if self.blocker_code:
            lines.append(f"- blocker: `{self.blocker_code}`")
        if self.report_path:
            lines.append(f"- report: `{self.report_path}`")
        if self.steps:
            lines.append("- steps:")
            for step in self.steps:
                lines.append(f"  - {step.get('step')}: {step.get('detail') or 'ok'}")
        if self.error:
            lines.append(f"- error: {self.error}")
        lines.append("")
        if self.outcome == "folded":
            lines.append("_The batch branch was fast-forwarded and pushed; nothing was merged to main._")
        else:
            lines.append("_Nothing was merged or pushed._")
        return "\n".join(lines)


class CuratorManager:
    """One approved task, taken from the task store to a folded branch."""

    # Job 432b: class default so a manager built without __init__ (the job
    # 431 wiring tests) reads "no Melisa start yet" instead of AttributeError
    # in _start_session. __init__ and the builder step set the instance value.
    _dan_start_via = ""

    def __init__(
        self,
        settings: TeamSettings,
        curator,
        *,
        runner=None,
        store=None,
        windows_sessions=None,
        health_check=None,
        notifier=None,
        clock=time.time,
        sleep=time.sleep,
        python: str | None = None,
        batch_branch: str = DEFAULT_BATCH_BRANCH,
        batch_worktree: Path | None = None,
        prompt_dir: Path | None = None,
        reports_dir: Path | None = None,
        max_runtime_seconds: int = DEFAULT_MAX_RUNTIME_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        poll_seconds: int = DEFAULT_POLL_SECONDS,
        idle_grace_seconds: int = DEFAULT_IDLE_GRACE_SECONDS,
        ready_timeout_seconds: int = DEFAULT_READY_TIMEOUT_SECONDS,
        # Job 188: retries are bounded on disk, not in memory. The first
        # dispatch plus these retries is the whole budget for a transient block.
        attempt_retry_limit: int = TRANSIENT_RETRY_LIMIT,
        attempt_backoff_seconds: tuple[int, ...] = TRANSIENT_BACKOFF_SECONDS,
        # Job 225: the fold's own bounded retry when the batch moves under it.
        fold_attempt_limit: int = FOLD_ATTEMPT_LIMIT,
        fold_backoff_seconds: int = FOLD_BACKOFF_SECONDS,
        services=MAC_SERVICES,
        quiet_start: str = "22:00",
        quiet_end: str = "07:00",
        checks=None,
        # Job 431: the Dan session must launch the binary the team configured.
        # ``None`` means "read it from [team.freebuff] binary, else bare
        # freebuff" -- a bare default silently ignored a Dell team.toml path.
        freebuff_binary: str | None = None,
        audit=None,
        learning=None,
        # Job 199: the shared launch claim. Injected so a test can point two
        # launchers at one store; otherwise it lives beside the job records.
        launch_claims=None,
        # Job 267: the launcher a fold uses to fill the slot it just freed. It
        # is the loop's own ``manage()`` launcher; unwired, the fold journals a
        # named stall instead of pretending a dispatch happened.
        refill=None,
        # Job 275: why no refill launcher is wired (the batch checkout paths the
        # launch path tried), so the named stall quotes them instead of silence.
        refill_note: str = "",
    ):
        self.settings = settings
        self.curator = curator
        self.runner = runner or SubprocessRunner()
        self.store = store
        self.job_store = None
        # Job 180: the Windows lane is selected by host/platform. An injected
        # lane (a fake in the tests, or the real ConPTY lane) is used as-is;
        # otherwise a Windows host gets the ConPTY lane, and every other host
        # keeps the tmux path untouched.
        self._windows_sessions = windows_sessions
        self._windows_lane_instance = None
        self.health_check = health_check or default_health_check
        self.notifier = notifier
        self.clock = clock
        self.sleep = sleep
        self.python = python or default_python()
        if self._protected(batch_branch):
            raise TeamContractError(
                f"batch branch '{batch_branch}' is protected; the manager never folds into it"
            )
        self.batch_branch = batch_branch
        self.batch_worktree = Path(batch_worktree) if batch_worktree is not None else None
        self.prompt_dir = Path(prompt_dir) if prompt_dir is not None else settings.data_dir / "prompts"
        self.reports_dir = (
            Path(reports_dir) if reports_dir is not None else settings.data_dir / "reports"
        )
        self.max_runtime_seconds = max_runtime_seconds
        self.max_retries = max_retries
        self.poll_seconds = max(1, int(poll_seconds))
        grace = self._limit(
            idle_grace_seconds,
            DEFAULT_IDLE_GRACE_SECONDS,
            0,
            MAX_IDLE_GRACE_SECONDS,
            "idle_grace_seconds",
        )
        self.idle_grace_seconds = DEFAULT_IDLE_GRACE_SECONDS if grace is None else grace
        self.ready_timeout_seconds = self._limit(
            ready_timeout_seconds,
            DEFAULT_READY_TIMEOUT_SECONDS,
            1,
            MAX_READY_TIMEOUT_SECONDS,
            "ready_timeout_seconds",
        ) or DEFAULT_READY_TIMEOUT_SECONDS
        retry_limit = self._limit(
            attempt_retry_limit,
            TRANSIENT_RETRY_LIMIT,
            0,
            MAX_RETRIES_LIMIT,
            "attempt_retry_limit",
        )
        self.attempt_retry_limit = (
            TRANSIENT_RETRY_LIMIT if retry_limit is None else retry_limit
        )
        backoff = tuple(
            int(item)
            for item in (attempt_backoff_seconds or ())
            if isinstance(item, int) and not isinstance(item, bool) and item > 0
        )
        self.attempt_backoff_seconds = backoff or TRANSIENT_BACKOFF_SECONDS
        fold_limit = self._limit(
            fold_attempt_limit,
            FOLD_ATTEMPT_LIMIT,
            1,
            MAX_FOLD_ATTEMPTS,
            "fold_attempt_limit",
        )
        self.fold_attempt_limit = FOLD_ATTEMPT_LIMIT if fold_limit is None else fold_limit
        fold_pause = self._limit(
            fold_backoff_seconds,
            FOLD_BACKOFF_SECONDS,
            0,
            FOLD_BACKOFF_MAX_SECONDS,
            "fold_backoff_seconds",
        )
        self.fold_backoff_seconds = (
            FOLD_BACKOFF_SECONDS if fold_pause is None else fold_pause
        )
        self._attempt_ledger_store = None
        # Job 258: the durable memo of the last terminal naming per task, so an
        # unchanged blocked/terminal answer is not re-reported every cycle.
        self._terminal_naming_store = None
        self.services = tuple(services)
        self.quiet_start = quiet_start
        self.quiet_end = quiet_end
        self.checks = tuple(checks) if checks else (Check(DEFAULT_CHECK_LABEL, SUITE_ARGV, 900),)
        configured_binary = getattr(getattr(settings, "freebuff", None), "binary", "")
        self.freebuff_binary = str(
            freebuff_binary or configured_binary or "freebuff"
        ).strip()
        # Job 432: which layer started Dan for this run. Only Melisa's builder
        # step (``builder``) or her launch ticket (``melisa``) may start Dan;
        # anything else is a manager-direct start and is refused by name.
        self._dan_start_via = ""
        self.audit = audit or AuditLog(settings.data_dir / "audit" / "manager.jsonl")
        # The learning loop is optional wiring: a manager without one behaves
        # exactly as before. With one, a matching skill is loaded into the job
        # prompt and the fold's measured time either refines or measures it.
        self.learning = learning
        self.launch_claims = launch_claims
        self.refill_launcher = refill
        self.refill_note = str(refill_note or "")
        # Job 199: which task this run claimed and as whom, so exactly this
        # run hands the claim back and never touches another launcher's.
        self._claim_task = ""
        self._claim_owner = ""
        self._loaded_skills: dict[str, str] = {}
        # Job 138: one bounded ad handler per run; reset in ``_manage``.
        self._ad_guard = freebuff_ads.AdGuard()
        # Job 222: the last measured prompt-ready wait, so a late prompt is
        # reported with the time it actually took (never a fixed-sleep guess).
        self._ready_measurement: dict = {}
        # Dec 14 2026: Freebuff CLI account rotation. Melisa orders Dan; the
        # manager she orders starts him on the next open account profile and
        # rotates him off a daily-limited one. No password is ever handled.
        self._account_rotation = None
        self._session_accounts: dict[str, str] = {}
        self._account_switches = 0
        self._last_limit_detail = ""

    # -- public API ----------------------------------------------------------

    def manage(
        self,
        task_id: str,
        *,
        dry_run: bool = False,
        max_runtime_seconds: int | None = None,
        max_retries: int | None = None,
    ) -> ManagerResult:
        """Run one task end to end. Never raises; returns a ``ManagerResult``."""
        result = ManagerResult(task_id=str(task_id or ""), dry_run=bool(dry_run))
        try:
            return self._manage(
                result,
                dry_run=dry_run,
                max_runtime_seconds=max_runtime_seconds,
                max_retries=max_retries,
            )
        except Exception as exc:  # the manager reports, it never propagates
            result.ok = False
            result.outcome = "error" if result.outcome == "pending" else result.outcome
            result.error = f"{type(exc).__name__}: {exc}"
            self._release_launch_claim("error")
            self._audit("error", task=result.task_id, job=result.job_id, error=result.error[:600])
            return result

    # -- the run -------------------------------------------------------------

    def _manage(
        self,
        result: ManagerResult,
        *,
        dry_run: bool,
        max_runtime_seconds: int | None,
        max_retries: int | None,
    ) -> ManagerResult:
        runtime = self._limit(
            max_runtime_seconds, self.max_runtime_seconds, 1, MAX_RUNTIME_LIMIT, "max_runtime_seconds"
        )
        retries = self._limit(max_retries, self.max_retries, 0, MAX_RETRIES_LIMIT, "max_retries")
        if runtime is None or retries is None:
            return self._refuse(
                result,
                "bad_limits",
                f"max runtime must be 1..{MAX_RUNTIME_LIMIT}s and max retries 0..{MAX_RETRIES_LIMIT}",
            )
        self._ad_guard = freebuff_ads.AdGuard()
        self._account_switches = 0
        self._last_limit_detail = ""
        self._claim_task = ""
        self._claim_owner = ""
        self._dan_start_via = ""
        self._audit("start", task=result.task_id, dry_run=dry_run, runtime=runtime, retries=retries)

        task, error = self._load_task(result.task_id)
        if task is None:
            return self._refuse(result, "missing_task", error)

        problem = self._approval_problem(task)
        if problem is not None:
            outcome, detail = problem
            return self._refuse(result, outcome, detail)
        self._note(result, "approval", "task is approved and the approval digest matches")

        worktree = self._batch_worktree(task)
        if worktree is None:
            return self._refuse(
                result,
                "no_batch_branch",
                f"project '{task.project_id}' has no checkout root for the batch worktree",
            )
        base_sha = self._batch_head(worktree)
        if not base_sha:
            return self._refuse(
                result,
                "no_batch_branch",
                f"batch branch '{self.batch_branch}' has no commit in {worktree}",
            )
        result.base_sha = base_sha
        result.branch = task.branch

        request = self._build_request(task, base_sha)
        result.request = request
        self._note(result, "request", f"job request built against {base_sha[:12]}")
        self._audit(
            "request_built",
            task=task.task_id,
            base=base_sha,
            branch=task.branch,
            paths=list(request["spec"]["allowed_paths"]),
        )

        if dry_run:
            result.ok = True
            result.outcome = "dry_run"
            self._note(result, "dry-run", "request built; nothing was dispatched")
            return result

        # Job 188: the on-disk ledger gates the dispatch itself. A terminal
        # record, or one still inside its backoff window, returns here — before
        # authorize and submit — so no job is minted and no session can start.
        fingerprint = self._attempt_fingerprint(
            task, task.branch, self._branch_head(worktree, task.branch)
        )
        ledger = self._attempt_ledger()
        # Job 216: a pre-199 strand has no claim file at all and a terminal
        # branch_exists record from before the claim mechanism existed. It is a
        # one-time adoption, not a retry: the empty branch is reused (rebased to
        # the live batch), and the stale terminal record is released so exactly
        # one dispatch can adopt it. A branch that holds commits is never
        # silently discarded — it is preserved and surfaced for the owner.
        strand = self._strand_plan(task, worktree, fingerprint, base_sha)
        # Job 247: the fold-skip is spoken before the strand plan acts. A task
        # whose own record folded, or whose branch tip is at or behind the live
        # batch without a record saying it never ran, is a named terminal skip:
        # no adoption, no resume, no dispatch, no Dan session and no claim or
        # slot. A pre-build strand the manager legitimately resumes (job 222)
        # passes the branch half and is stopped only by a folded record, exactly
        # as the loop's skip reads it.
        fold_skip = self._fold_skip(
            task,
            worktree,
            base_sha,
            resumable=strand["action"] in {"adopt", "resume"},
        )
        if fold_skip["skip"]:
            return self._folded_skip_result(result, task, fold_skip)
        if strand["action"] == "card":
            return self._strand_with_commits(result, task, strand)
        if strand["action"] == "exhausted":
            return self._strand_resume_exhausted(result, task, strand, fingerprint)
        if strand["action"] == "backoff":
            return self._strand_hold(result, task, strand)
        if strand["action"] in {"adopt", "resume"}:
            if int(strand.get("commits") or 0) > 0:
                result.strand_adopted_head = str(strand.get("branch_head") or "")
            ledger.reset(task.task_id, task.branch)
            self._audit(
                "strand_adoptable",
                task=task.task_id,
                job=strand.get("job_id"),
                branch=task.branch,
                head=strand.get("branch_head"),
                commits=int(strand.get("commits") or 0),
                worktree=strand.get("worktree"),
                mode=strand["action"],
            )
        prior = ledger.lookup(
            task_id=task.task_id, branch=task.branch, fingerprint=fingerprint
        )
        cleared = self._blocking_condition_cleared(
            prior, task=task, worktree=worktree, base_sha=base_sha)
        gate = ledger.gate(
            task_id=task.task_id,
            branch=task.branch,
            fingerprint=fingerprint,
            now=self.clock(),
            condition_cleared=cleared,
        )
        if gate.get("cleared"):
            self._audit(
                "attempt_released",
                task=task.task_id,
                branch=task.branch,
                code=str(prior.get("code") or ""),
                condition=prior.get("condition") or {},
            )
        if gate["action"] != "dispatch":
            return self._blocked_by_ledger(result, gate, fingerprint)

        # Job 199: the launch claim is taken here — after the on-disk ledger has
        # said this dispatch is allowed, and before authorize, the builder, the
        # worktree or the session. Manual manage(), the loop's dispatch and a
        # remote dispatch all pass through this one lock, so exactly one of them
        # can own the task; a loser stops with no branch, no worktree, no
        # session and no retry.
        claim, claim_problem = self._take_launch_claim(task, worktree)
        if claim is None:
            return self._stand_down(result, claim_problem)

        result.started_seconds = self.clock()
        result.started_at = datetime.fromtimestamp(
            result.started_seconds, timezone.utc
        ).isoformat()
        # Job 199: a claim taken over from a proven-dead owner means the work
        # that owner left (branch, worktree, record) is this run's to resume.
        # Adopting is claim-first by construction: the claim above is what makes
        # this launcher the one that may resume it.
        adopted = None
        if strand["action"] in {"adopt", "resume"}:
            # Job 247: re-read the fold-skip at the last moment. A fold the batch
            # received while this run waited for its claim must not be adopted:
            # the claim goes straight back and nothing is started.
            late_skip = self._fold_skip(task, worktree, base_sha, resumable=True)
            if late_skip["skip"]:
                return self._folded_skip_result(result, task, late_skip)
            adopted, strand_problem = self._adopt_strand(task, strand, claim, result)
            if adopted is None:
                detail = strand_problem or (
                    "the stranded work could not be resumed safely"
                )
                if strand.get("action") == "adopt":
                    # The one adoption attempt failed to prepare the worktree.
                    # Keep the bounded ledger guarantee: it is not retried for
                    # ever, and the branch is still untouched.
                    self._attempt_ledger().record_block(
                        task_id=task.task_id,
                        branch=task.branch,
                        code=STRAND_UNAVAILABLE_CODE,
                        kind=BLOCKER_TERMINAL,
                        fingerprint=fingerprint,
                        reason=detail,
                        job_id=strand.get("job_id") or "",
                        now=self.clock(),
                    )
                    self._audit(
                        "strand_adoption_failed",
                        task=task.task_id,
                        job=strand.get("job_id"),
                        branch=task.branch,
                        error=detail[:600],
                    )
                self._release_launch_claim(STRAND_UNAVAILABLE_OUTCOME)
                return self._finish(result, STRAND_UNAVAILABLE_OUTCOME, detail)
        else:
            existing = self._existing_launch(task, worktree, claim, batch_sha=base_sha)
            if existing.get("fold_skip"):
                # Job 247: the claim was adopted from a dead owner, but the work
                # it would resume has already folded; the claim goes back.
                return self._folded_skip_result(result, task, existing["fold_skip"])
            if existing["action"] == "stand_down":
                detail = str(existing.get("detail") or "another launcher already owns this job")
                self._release_launch_claim(CLAIM_HELD_OUTCOME)
                return self._stand_down(result, detail)
            adopted = existing.get("dispatched")
        if adopted is not None:
            dispatched = adopted
        else:
            try:
                dispatched = self._dispatch(request)
            except MelisaLaunchError as exc:
                # Job 149: no launch through Melisa is a stop with the reason; no
                # job record is blocked and no Retry/Cancel/Dismiss card is made.
                return self._refuse(
                    result, "melisa_unavailable", f"the launch did not go through Melisa: {exc}"
                )
            except TeamContractError as exc:
                return self._refuse(result, "not_approved", str(exc))
            except Exception as exc:
                return self._refuse(result, "error", f"dispatch failed: {type(exc).__name__}: {exc}")
        # Job 432: what started this job decides whether a pane may be opened.
        # ``builder`` and ``melisa`` are Melisa's own paths; ``adopted`` is the
        # bounded resume of a job she already accepted, in its own claimed
        # worktree. An empty origin is a manager-direct start and is refused.
        self._dan_start_via = str(dispatched.get("launched_via") or "")
        # Job 188: the builder blocked the job. Stop here, whatever the tracked
        # worktree looks like: this is exactly the incident shape (the branch's
        # worktree still existed), and a session must never be started for a job
        # the builder refused.
        if str(dispatched.get("state") or "") == "blocked":
            return self._dispatch_blocked(result, task, dispatched, fingerprint)
        job_id = dispatched["job_id"]
        if dispatched.get("launched_via") == "builder":
            self._note(
                result,
                "builder",
                f"dispatched as {job_id} through Melisa's builder step: the job "
                "worktree is created on the launch path",
            )
        elif dispatched.get("launched_via") == "melisa":
            self._note(
                result,
                "melisa",
                f"launched as {job_id} through Melisa's interactive "
                f"{dispatched.get('driver') or 'tmux'} session "
                f"{dispatched.get('session') or ''}".strip(),
            )
        elif dispatched.get("launched_via") == "adopted":
            self._note(
                result,
                "adopted",
                f"adopted {job_id} from {claim.adopted_from or 'a dead owner'}: the "
                f"existing branch and worktree are resumed in {dispatched.get('session')}",
            )
            self._audit(
                "launch_adopted",
                task=task.task_id,
                job=job_id,
                adopted_from=claim.adopted_from,
                evidence=claim.evidence[:600],
            )
        result.job_id = job_id
        # A re-dispatch mints a new job id, so the parent keeps tracking the
        # original job for the task; every run rewrites that job's report and
        # record. The worktree is therefore resolved through the TRACKED job's
        # record, never the id just minted: a timed-out job resumes in the
        # worktree that holds its prior work instead of looking for a dir named
        # after the new id, which no builder made (job 157). A genuinely new
        # job has no earlier record, so it still gets its fresh per-job dir.
        result.tracked_job_id = self._tracked_job_id(task.task_id, job_id)
        # Mark which build team took this job before anything else reads it. The
        # marker is the manager's own host, never inferred from a branch or a
        # title, so the Status tab's build-teams view can group jobs honestly.
        self._stamp_build_host(job_id, result.tracked_job_id)
        job_worktree = self._job_worktree(result.tracked_job_id)
        if dispatched.get("launched_via") == "adopted":
            # Job 199: the adopted record is the one this run resumes, whatever
            # older attempts exist, so both ids and the dir come from it.
            # Dec 14: the strand may live in a holder worktree that is not
            # named for the job; that tree is the resume tree.
            result.tracked_job_id = job_id
            job_worktree = Path(str(dispatched.get("worktree") or "")) \
                if dispatched.get("worktree") else self._job_worktree(job_id)
        result.worktree = str(job_worktree)
        # Job 250: the claim names the concrete job it launched, so a sweep can
        # see that a live claim holds this worktree and never stop its Dan.
        self._note_launch_build(job_id, job_worktree)
        self._note(result, "dispatch", f"authorized and handed off as {job_id}")
        self._audit(
            "dispatched",
            task=task.task_id,
            job=job_id,
            tracked=result.tracked_job_id,
            worktree=str(job_worktree),
            state=dispatched.get("state"),
        )
        # Job 171: every dispatched job carries its repo's view brief — the
        # three views it may show and a LOCAL digest stamped with the commit the
        # job builds on. Offline by construction: nothing about a private repo
        # (COS's own included) leaves the Mac.
        self._record_repo_view(result, task, job_worktree)
        # Job 123: the job's plan is on the record before any work is done, so
        # the owner's bar reads 0% until a step is really complete.
        self._plan_job_progress(result, task)
        self._update_job_progress(
            result, ("confirm",), detail="approved scope confirmed and the job dispatched"
        )

        prompt_path = self._prompt_dir() / f"{job_id}.md"
        guidance, _ = self._load_skill_for_job(job_id, request["spec"], result)
        try:
            prompt_written = self._ensure_prompt(
                prompt_path, request["spec"], guidance=guidance
            )
        except OSError as exc:
            return self._refuse(
                result, "prompt_unavailable", f"the job prompt could not be written: {exc}"
            )
        self._audit(
            "prompt_ready", job=job_id, path=str(prompt_path), written=prompt_written
        )

        # The worktree must exist (the builder creates it on the launch path and
        # leaves it behind on the handoff path) and its slot must be ours before
        # a pane is opened in it.
        if not job_worktree.is_dir():
            detail = (
                f"the job worktree {job_worktree} does not exist, so no session was "
                "started in it"
            )
            builder_reason = self._builder_stop_reason(result.tracked_job_id)
            if builder_reason:
                detail = f"{detail}; the builder stopped first: {builder_reason}"
            return self._finish(result, "worktree_missing", detail)
        slot_problem = self._claim_slot(job_id, job_worktree)
        if slot_problem:
            return self._finish(result, "slot_busy", slot_problem)
        self._update_job_progress(
            result,
            ("inspect",),
            detail=f"checkout present and slot claimed at {job_worktree}",
        )

        session = f"fb-{job_id}"
        driver = "windows-session" if self._windows_lane() is not None else "tmux"
        session_started_at = self.clock()
        # Job 216: a session_not_ready resume re-enters the same pane instead of
        # starting a second Dan. The claim (job 199) makes this run the one owner
        # either way, so there is no duplicate dispatch.
        if dispatched.get("session_alive"):
            self._note(
                result,
                "resume",
                f"reusing the prompt-not-ready {driver} session {session} in {job_worktree}",
            )
            self._audit(
                "session_reused",
                job=job_id,
                session=session,
                driver=driver,
                worktree=str(job_worktree),
            )
        else:
            started = self._start_session(session, job_worktree)
            if not started.ok:
                if str(started.detail or "").startswith("slot_full"):
                    result.blocker_code = "slot_full"
                    return self._finish(
                        result, BLOCKED_WAITING_OUTCOME, str(started.detail)
                    )
                return self._finish(
                    result,
                    "tmux_failed",
                    f"the {driver} session could not be started: {started.detail or started.code}",
                )
            self._note(result, driver, f"session {session} started in {job_worktree}")
            self._audit(
                "session_started",
                job=job_id,
                session=session,
                driver=driver,
                worktree=str(job_worktree),
            )

        # Freebuff drops typing that arrives before its TUI has drawn the input
        # prompt, so wait for it instead of sending into a booting pane. A login
        # screen is not that prompt and is never waited out (job 184).
        ready_started = self.clock()
        first_wait = self._wait_for_ready(session, worktree=job_worktree, result=result)
        startup = self._startup_fields(self._ready_measurement)
        if not first_wait:
            login = self._login_screen(session)
            if login.present:
                return self._blocked_on_login(result, job_id, session, login)
            # An ad can cover the input prompt at startup too, so read the pane
            # for one before the run is called not-ready (job 138).
            acted = self._ad_action(
                session, job_worktree, result, self._capture_pane(session), phase="startup"
            )
            if acted == "ad_blocked":
                return self._finish(result, "ad_blocked", self._ad_guard.blocked_detail)
            if acted:
                ready = self._wait_for_ready(session, worktree=job_worktree, result=result)
            else:
                # Job 276: one in-place re-capture before any recheck waits, so
                # a pane that drew its prompt during the last poll is used.
                ready = self._recapture_ready(session) or self._recheck_ready(
                    session, job_worktree, result, job_id
                )
            if not ready:
                # Job 279: one last look at the same pane before the session is
                # called not ready. A pane that only just became non-empty, or
                # just drew its box, at the end of every wait is used instead of
                # dropped. The re-capture is in place: nothing is re-sent,
                # restarted or killed by it.
                ready = self._recapture_ready(session)
            if not ready:
                login = self._login_screen(session)
                if login.present:
                    return self._blocked_on_login(result, job_id, session, login)
                measured = round(max(0.0, self.clock() - ready_started), 3)
                # Job 276: journal a bounded, redacted tail of the last capture,
                # so the next run reads what was really on screen instead of
                # guessing why the prompt was never seen. Job 279 adds the
                # startup timing and names the last pane state: an empty pane is
                # a process still starting, a rendered one is a screen that
                # never drew its prompt.
                pane = self._capture_pane(session)
                tail = freebuff_login.pane_tail(pane)
                pane_state = freebuff_login.startup_state(pane, READY_MARKER)
                result.prompt_ready = dict(self._ready_measurement or {})
                result.prompt_ready.update(startup)
                result.prompt_ready["seconds"] = measured
                result.prompt_ready["pane_tail"] = tail
                result.prompt_ready["last_pane_state"] = pane_state
                self._note(result, "pane_tail", tail or "(the pane was empty)")
                self._note(
                    result,
                    "startup",
                    self._startup_note(result.prompt_ready, pane_state, ready=False),
                )
                self._audit(
                    "session_not_ready_pane",
                    job=job_id,
                    session=session,
                    tail=tail,
                    state=pane_state,
                )
                last_seen = (
                    "the pane never drew anything (it was empty on every capture)"
                    if pane_state == freebuff_login.PANE_EMPTY
                    else f"the pane last showed {pane_state} screen content"
                )
                return self._finish(
                    result,
                    "session_not_ready",
                    (
                        f"Freebuff's input prompt did not appear in {session} within "
                        f"{self.ready_timeout_seconds}s, and {READY_RECHECK_LIMIT} "
                        "prompt-ready recheck(s) in the same worktree did not either "
                        f"(measured {measured}s of polling); {last_seen}; the prompt "
                        "was not sent and no second job was dispatched"
                    ),
                )
        measured_seconds = round(max(0.0, self.clock() - ready_started), 3)
        result.prompt_ready = dict(self._ready_measurement or {})
        result.prompt_ready.update(startup)
        result.prompt_ready["seconds"] = measured_seconds
        # Job 279: the startup timing is quoted in the report, not only the
        # total: session start, the first non-empty pane and the prompt.
        self._note(
            result,
            "startup",
            self._startup_note(
                result.prompt_ready, freebuff_login.PANE_READY, ready=True
            ),
        )
        self._note(
            result,
            "ready",
            f"Freebuff showed its input prompt after {measured_seconds}s of polling "
            f"({result.prompt_ready.get('polls') or '?'} pane capture(s), "
            f"{self.ready_timeout_seconds}s window)",
        )
        self._audit(
            "session_ready", job=job_id, session=session, **result.prompt_ready
        )

        _spec = request.get("spec") or {}
        prompt = short_prompt(prompt_path, title=getattr(task, "title", ""),
                              goal=str(_spec.get("goal") or ""))
        delivery = self._send_prompt(session, prompt)
        if not delivery:
            # Job 249: the lane names why the prompt did not submit (a paste
            # that never showed, an Enter the app ignored, a dead pipe) and
            # whether it cleared the input. The record carries that reason.
            self._audit(
                "prompt_failed",
                job=job_id,
                session=session,
                driver=driver,
                reason=delivery.reason,
                paste_attempts=delivery.paste_attempts,
                enter_attempts=delivery.enter_attempts,
                cleared=delivery.cleared,
            )
            if "never submitted" in str(delivery.reason or ""):
                # Proven unsent wedge: reap this run's own session so the
                # slot frees at once; worktree, branch and prompt file are
                # preserved for the bounded resume.
                self._reap_stopped_run(result, session)
                return self._finish(
                    result,
                    PROMPT_UNSENT_OUTCOME,
                    f"the prompt could not be sent to Freebuff through the "
                    f"{driver} session: {delivery.reason}",
                )
            return self._finish(
                result,
                "tmux_failed",
                f"the prompt could not be sent to Freebuff through the {driver} "
                f"session: {delivery.reason}",
            )
        if (
            delivery.cleared
            or delivery.paste_attempts > 1
            or delivery.enter_attempts > 1
        ):
            self._note(result, "prompt_retry", delivery.describe())
            self._audit(
                "prompt_retried",
                job=job_id,
                session=session,
                driver=driver,
                paste_attempts=delivery.paste_attempts,
                enter_attempts=delivery.enter_attempts,
                cleared=delivery.cleared,
                evidence=delivery.evidence,
            )
        self._audit("prompt_sent", job=job_id, session=session)
        # Job 160: the manager has recovered through interactive tmux, so the
        # record must read running. A first-probe ``blocked`` record is the
        # reason a running job was shown as blocked to Vincent; correct it here,
        # at the recovery point, so every reader sees the truth.
        self._correct_recovered_state(result, session)

        deadline = self.clock() + runtime
        outcome, re_prompts = self._poll(
            result,
            worktree=job_worktree,
            session=session,
            base_sha=base_sha,
            prompt=prompt,
            deadline=deadline,
            retries=retries,
        )
        result.re_prompts = re_prompts
        if outcome in {"timeout", "interrupted", SESSION_VANISHED_OUTCOME, PROMPT_UNSENT_OUTCOME}:
            self._reap_stopped_run(result, session)
        elif outcome in {"committed", "idle_without_commit",
                         "account_limit", "ad_blocked"}:
            # Dec 16 13:52 PT settle rate: Dan is done/idle and the
            # work is in the worktree (committed, or dirty-preserved
            # for the manager-commit handoff). Stop his session NOW,
            # before verify/fold, so the Freebuff concurrent session
            # frees for Melisa's refill while this manager settles.
            # Holding the idle pane through verify starved refill:
            # Dell 1 working + 4 idle-clean panes, queue ~40.
            stopped = self._stop_session(session)
            self._audit("settled_session_stopped", job=job_id,
                        session=session, outcome=outcome, ok=stopped)
            self._note(result, "settle",
                       f"Dan session stopped on {outcome} before "
                       "verify/fold; concurrent session freed for refill")
        if outcome != "committed":
            # Job 298: an idle prompt with finished, uncommitted work is a named
            # manager-commit handoff (branch, file list, focused test result),
            # never an idle_without_commit strand that needs a rescue later.
            if outcome == "idle_without_commit":
                handoff = self._dirty_idle_handoff(result, job_worktree, request["spec"])
                if handoff is not None:
                    return self._finish(
                        result,
                        MANAGER_COMMIT_OUTCOME,
                        handoff["detail"],
                        extra={"manager_commit": handoff},
                    )
            detail = {
                "timeout": f"Freebuff did not commit within {runtime}s",
                PROMPT_UNSENT_OUTCOME: (
                    "the prompt sat unsent in Dan's input on the welcome "
                    "screen (not_started) past the wedge bound; the session "
                    "was reaped, the worktree and branch are preserved, and "
                    "the slot is free for refill"
                ),
                "idle_without_commit": "Freebuff returned to its prompt without committing",
                "ad_blocked": self._ad_guard.blocked_detail
                or "Freebuff is showing an ad COS cannot close; nothing was restarted",
                "account_limit": self._last_limit_detail
                or "every configured Freebuff account is limited or signed out",
                SESSION_VANISHED_OUTCOME: (
                    f"Dan's session {session} vanished mid-build and the bounded "
                    f"in-run resume ({SESSION_VANISHED_RESUME_LIMIT} re-entries) did "
                    "not carry it to a commit; the same worktree, branch and dirty "
                    "work are kept and the next run resumes them, so this is a named "
                    "stop, never a silent idle slot"
                ),
            }.get(outcome, outcome)
            return self._finish(result, outcome, detail)
        self._note(result, "commit", f"new commit {(result.head_sha or '')[:12]}")
        self._audit("commit_seen", job=job_id, head=result.head_sha)
        self._update_job_progress(
            result, ("implement",), detail=f"new commit {(result.head_sha or '')[:12]}"
        )

        problem = self._verify(result, job_worktree, request["spec"])
        if problem is not None:
            problem = self._retry_flaky_verify(
                result, job_worktree, request["spec"], job_id, problem
            )
        if problem is not None:
            outcome, detail = problem
            return self._finish(result, outcome, detail)
        self._note(result, "verify", f"scope clean and {result.test_count} tests passed")
        self._update_job_progress(
            result,
            ("verify",),
            detail=f"scope clean and {result.test_count} tests passed",
        )

        folded = self._fold(result, worktree)
        self._learn_after_fold(result, request["spec"], session_started_at)
        return folded

    # -- gate ----------------------------------------------------------------

    def _load_task(self, task_id: str):
        from curator.tasks import TaskError

        try:
            return self._task_store().load(task_id), ""
        except TaskError as exc:
            return None, f"task '{task_id}' is not in the task store: {exc}"

    def _task_store(self):
        if self.store is None:
            from curator.config import load_settings
            from curator.tasks import TaskStore

            self.store = TaskStore(load_settings().data_dir / "tasks")
        return self.store

    def _approval_problem(self, task):
        """``(outcome, detail)`` when the task may not be built, else ``None``."""
        task_id = getattr(task, "task_id", "?")
        state = getattr(task, "state", "unknown")
        # Job 115: taking the curation of an idea is not building it. A curation
        # task is refused by construction here, whatever its state or digest,
        # so a Task tap can never become a Dan build job. A build starts only
        # when Vincent approves the shaped task afterwards.
        from curator.tasks import CURATION_KIND

        if getattr(task, "kind", "build") == CURATION_KIND:
            return "not_approved", (
                f"task '{task_id}' is a curation task; Curator takes it with Vincent "
                "over iMessage and never dispatches it as a build"
            )
        if state not in SIGNED_TASK_STATES:
            return "not_approved", (
                f"task '{task_id}' is {state}; only an approved task can be managed"
            )
        if not task.approver or not task.approval_note or not task.approved_at:
            return "not_approved", f"task '{task_id}' has no recorded owner approval"
        if not task.approval_digest:
            return "not_approved", f"task '{task_id}' has no recorded approval digest"
        from curator.tasks import _scope_digest

        expected = _scope_digest(task)
        if not hmac.compare_digest(
            str(task.approval_digest).strip().encode("utf-8"), expected.encode("utf-8")
        ):
            return "digest_mismatch", (
                f"task '{task_id}' changed after approval; the owner must re-approve it"
            )
        # The manager's own approvals follow the same policy as every other
        # basic action: only work scoped to a feature branch, reversible, with
        # no money, no delete, no credential and no external message or call
        # except the report iMessage to the owner. Anything else is surfaced for
        # the owner instead of being taken on Curator's own authority.
        decision = classify(approval_request_for_task(task))
        self._audit(
            "approval_policy",
            task=task_id,
            branch=decision.branch,
            auto_approvable=decision.auto_approvable,
            reasons=list(decision.reasons),
        )
        if not decision.auto_approvable:
            return "owner_gated", (
                f"task '{task_id}' is outside what Curator may approve himself "
                f"({decision.summary()}); it is surfaced for the owner"
            )
        return None

    def _batch_worktree(self, task) -> Path | None:
        if self.batch_worktree is not None:
            return self.batch_worktree
        try:
            project = self.settings.project(task.project_id)
        except TeamContractError:
            return None
        return project.root

    def _protected(self, branch: str) -> bool:
        return str(branch or "").strip().lower() in PROTECTED_BRANCHES

    # -- request -------------------------------------------------------------

    def _build_request(self, task, base_sha: str) -> dict:
        project = self.settings.project(task.project_id)
        return {
            "spec": {
                "task_id": task.task_id,
                "project_id": task.project_id,
                "repository": task.repository,
                "title": task.title,
                "goal": task.goal,
                "branch": task.branch,
                "base_sha": base_sha,
                "allowed_paths": list(task.allowed_paths),
                "acceptance": list(task.acceptance),
                "checks": [check.to_dict() for check in self.checks],
                "default_branch": project.default_branch,
                "max_attempts": self.settings.max_attempts,
            },
            "owner": {
                "task_id": task.task_id,
                "approver": task.approver,
                "approved_at": task.approved_at,
                "note": task.approval_note,
                "task_digest": task.approval_digest,
            },
        }

    def _dispatch(self, request: dict) -> dict:
        """Authorize and run Melisa's builder step, so the worktree is created.

        Job 179: a fresh launch runs Dan's builder step (``CuratorTeam.submit``
        → ``melisa.dispatch``). The builder preflight still gates the job (slot
        count, scope, digest, base commit), creates the worktree, creates the
        branch and records the real directory before the executor runs. The
        Freebuff handoff then stops without a non-interactive probe and keeps
        the worktree; the manager recovers by driving it in its own tmux session
        — the pre-149 recovery, kept.

        A ``launch``-only handoff (job 149) marks the job dispatched without
        ever running the builder, so no worktree exists and the manager failed
        ``worktree_missing`` within milliseconds; it is never the path a fresh
        job takes. It remains only for a curator object with no builder step at
        all.
        """
        spec_kwargs, owner_kwargs = load_request(request, self.settings)
        verify_request_digest(spec_kwargs, owner_kwargs, store=self._task_store())
        spec = self.curator.make_spec(**spec_kwargs)
        owner = OwnerApproval(**owner_kwargs)
        envelope = self.curator.authorize(spec, owner)
        submitter = getattr(self.curator, "submit", None)
        if callable(submitter):
            try:
                job = submitter(envelope)
            except BridgeError as exc:
                # A stop with the reason, exactly as Melisa's own launch error.
                raise MelisaLaunchError(f"Melisa is not reachable: {exc}") from None
            worktree = self._job_worktree(job["job_id"])
            dispatched = {
                "job_id": job["job_id"],
                "state": job.get("state"),
                "launched_via": "builder",
                "session": f"fb-{job['job_id']}",
                **_dispatch_blocker_fields(job),
            }
            # Job 432: Melisa's builder step started this job, so her start
            # path may open the pane for it.
            self._dan_start_via = "builder"
            self._audit(
                "launched_via_builder",
                task=spec_kwargs.get("task_id"),
                job=job["job_id"],
                state=dispatched["state"],
                worktree=str(worktree),
                worktree_created=worktree.is_dir(),
            )
            return dispatched
        launcher = getattr(self.curator, "launch", None)
        if not callable(launcher):
            raise TeamContractError(
                "this curator has neither a builder step (submit) nor an interactive "
                "launch; nothing was dispatched"
            )
        # Job 432: the launch ticket alone never builds, so a fresh job that
        # takes it would have the manager start Dan in a worktree the builder
        # never made — the manager-direct bypass. Refuse it by name and keep
        # the dispatch on Melisa's builder step.
        raise TeamContractError(
            melisa_pull.manager_direct_refusal(
                "manager", host=getattr(self.settings, "host", "")
            )
            + "; this curator has no builder step (submit), so nothing was dispatched"
        )

    # -- bounded attempts (job 188) ------------------------------------------

    def _attempt_ledger(self) -> AttemptLedger:
        """The ledger lives beside the job records, so it survives a restart."""
        if self._attempt_ledger_store is None:
            self._attempt_ledger_store = AttemptLedger(
                Path(self._job_store().directory) / "attempts"
            )
        return self._attempt_ledger_store

    def _terminal_naming(self) -> TerminalNamingStore:
        """Job 258: the naming memo lives with the records it describes."""
        if self._terminal_naming_store is None:
            self._terminal_naming_store = TerminalNamingStore(
                Path(self._job_store().directory) / TERMINAL_NAMING_NAME
            )
        return self._terminal_naming_store

    def _terminal_naming_signature(self, outcome: str, record: dict, fingerprint: str) -> str:
        """What this terminal answer is about; a state change changes it."""
        return naming_signature(
            outcome=outcome,
            code=str(record.get("code") or ""),
            fingerprint=fingerprint,
            attempts=record.get("attempts"),
            job_id=str(record.get("job_id") or ""),
        )

    def _attempt_fingerprint(self, task, branch: str, branch_head: str) -> str:
        return attempt_fingerprint(
            task_id=str(getattr(task, "task_id", "") or ""),
            branch=str(branch or ""),
            approval_digest=str(getattr(task, "approval_digest", "") or ""),
            branch_head=branch_head,
        )

    @staticmethod
    def _branch_head(worktree, branch: str) -> str:
        """The blocked branch's head, or "" when it is absent or unreadable."""
        if not str(branch or "").strip():
            return ""
        try:
            return gitops.branch_head(worktree, branch)
        except Exception:
            return ""

    @staticmethod
    def _terminal_block_detail(
        code: str, reason: str, branch: str, attempts: int
    ) -> str:
        """The plain-language stop: what blocked it and what would clear it."""
        clearing = (
            f"the branch '{branch}' folds or merges, the owner removes it, or the task "
            "is re-approved on a new branch"
            if str(branch or "").strip()
            else "the task is re-approved on a new branch"
        )
        return (
            f"{reason} [{code or 'blocked'}] after {attempts} dispatched attempt(s); "
            f"retrying cannot help until {clearing}. Nothing was deleted, no session "
            "was started, and no new job will be minted for this block."
        )

    def _blocked_by_ledger(
        self, result: ManagerResult, gate: dict, fingerprint: str
    ) -> ManagerResult:
        """A repeat run against a block the ledger already knows: no dispatch."""
        record = gate.get("record") or {}
        result.started_seconds = self.clock()
        result.branch = result.branch or str(record.get("branch") or "") or None
        result.blocker_code = str(record.get("code") or "")
        tracked = str(record.get("job_id") or "").strip()
        result.tracked_job_id = tracked or self._tracked_job_id(result.task_id, "")
        if result.tracked_job_id:
            result.worktree = str(self._job_worktree(result.tracked_job_id))
        attempts = int(record.get("attempts") or 0)
        reason = str(record.get("reason") or "the builder blocked this job")
        naming: dict = {}
        if gate["action"] == "terminal":
            outcome = TERMINAL_BLOCKED_OUTCOME
            detail = self._terminal_block_detail(
                result.blocker_code, reason, result.branch or "", attempts
            )
            # Job 258: a terminal answer is named once per state change, not once
            # per cycle. An unchanged repeat writes no journal line, no report,
            # no job record and no progress close; the memo only counts it, and
            # the count and age travel on the next naming that does change.
            naming = self._terminal_naming().decide(
                result.task_id,
                self._terminal_naming_signature(outcome, record, fingerprint),
                now=self.clock(),
            )
            if naming["suppress"]:
                return self._suppressed_terminal_block(result, naming, detail)
        else:
            outcome = BLOCKED_WAITING_OUTCOME
            detail = (
                f"{reason} [{result.blocker_code or 'blocked'}]; attempt {attempts} of "
                f"{record.get('max_attempts')}, and the next one is not before "
                f"{record.get('not_before')}"
            )
        self._note(
            result,
            "attempt_ledger",
            f"no dispatch: a {record.get('state')} record for {result.blocker_code}",
        )
        extra: dict = {"blocker": dict(record), "fingerprint": fingerprint}
        if naming:
            self._note(result, "terminal_naming", naming_detail(naming))
            extra["terminal_naming"] = naming
            self._audit(
                "attempt_gated",
                task=result.task_id,
                branch=result.branch,
                code=result.blocker_code,
                action=gate["action"],
                attempts=attempts,
                naming=naming,
            )
        else:
            self._audit(
                "attempt_gated",
                task=result.task_id,
                branch=result.branch,
                code=result.blocker_code,
                action=gate["action"],
                attempts=attempts,
            )
        return self._finish(result, outcome, detail, extra=extra)

    def _suppressed_terminal_block(
        self, result: ManagerResult, naming: dict, detail: str
    ) -> ManagerResult:
        """Job 258: a repeat run against an unchanged terminal block.

        The block was named before, so this run re-emits nothing: no
        ``attempt_gated``/``finished`` journal line, no report file, no job
        record rewrite, no new attempt number and no progress close. The result
        still carries the truthful terminal outcome, blocker code and the
        ledger's own detail, so the CLI's exit-0 contract and a supervisor's
        behaviour are unchanged; only the repeat noise is gone. The memo's own
        suppressed count is what a later state change reports.
        """
        result.outcome = TERMINAL_BLOCKED_OUTCOME
        result.ok = False
        result.refused = False
        result.error = detail
        self._note(result, "terminal_naming", naming_detail(naming))
        return result

    def _dispatch_blocked(
        self, result: ManagerResult, task, dispatched: dict, fingerprint: str
    ) -> ManagerResult:
        """Record the builder's block once and stop before any tmux session."""
        job_id = str(dispatched.get("job_id") or "")
        result.job_id = job_id
        result.tracked_job_id = self._tracked_job_id(task.task_id, job_id)
        if result.tracked_job_id:
            result.worktree = str(self._job_worktree(result.tracked_job_id))
        code, reason, retryable = self._dispatched_blocker(
            dispatched, result.tracked_job_id or job_id
        )
        kind = BLOCKER_TRANSIENT if retryable else BLOCKER_TERMINAL
        record = self._attempt_ledger().record_block(
            task_id=task.task_id,
            branch=task.branch,
            code=code,
            kind=kind,
            fingerprint=fingerprint,
            reason=reason,
            job_id=result.tracked_job_id or job_id,
            now=self.clock(),
            retry_limit=self.attempt_retry_limit,
            backoff_seconds=self.attempt_backoff_seconds,
            condition=self._block_condition(code, result.worktree or ""),
        )
        result.blocker_code = code
        attempts = int(record.get("attempts") or 1)
        self._note(
            result,
            "dispatch",
            f"{job_id} is blocked; no session was started",
        )
        self._audit(
            "dispatch_blocked",
            task=task.task_id,
            job=job_id,
            code=code,
            kind=kind,
            retryable=retryable,
            attempts=attempts,
            state=record.get("state"),
            worktree=result.worktree,
        )
        extra: dict = {"blocker": dict(record), "fingerprint": fingerprint}
        if record.get("state") == "terminal":
            outcome = TERMINAL_BLOCKED_OUTCOME
            detail = self._terminal_block_detail(code, reason, task.branch, attempts)
            # Job 258: this dispatch is a new attempt, so it names immediately.
            # Remembering it is what lets the next gated run recognise the
            # unchanged repeat and stay quiet.
            naming = self._terminal_naming().remember(
                task.task_id,
                self._terminal_naming_signature(outcome, record, fingerprint),
                now=self.clock(),
            )
            self._note(result, "terminal_naming", naming_detail(naming))
            extra["terminal_naming"] = naming
        else:
            outcome = BLOCKED_WAITING_OUTCOME
            detail = (
                f"{reason} [{code}]; attempt {attempts} of {record.get('max_attempts')}, "
                f"and the next one is not before {record.get('not_before')}"
            )
        return self._finish(result, outcome, detail, extra=extra)

    def _dispatched_blocker(
        self, dispatched: dict, tracked_job_id: str | None
    ) -> tuple[str, str, bool]:
        """``(code, reason, retryable)`` for a blocked dispatch, never a guess.

        The builder's own report is the source of truth; the fallback reads the
        tracked record when the handoff only carried the state. A block with no
        code and no retryable flag is treated as terminal: retrying a stop the
        builder did not call retryable is how the storm grew.
        """
        code = str(dispatched.get("blocker_code") or "").strip()
        reason = str(dispatched.get("reason") or "").strip()
        retryable = matched = False
        if "retryable" in dispatched:
            retryable = matched = bool(dispatched.get("retryable"))
        if not code or not reason or not matched:
            try:
                job = self._job_store().load(
                    str(tracked_job_id or dispatched.get("job_id") or "")
                )
            except Exception:
                job = None
            if job is not None:
                for report in reversed(list(getattr(job, "reports", []) or [])):
                    if not isinstance(report, dict):
                        continue
                    code = code or str(report.get("blocker_code") or "")
                    reason = reason or str(report.get("reason") or "")
                    if not matched and "retryable" in report:
                        retryable = bool(report.get("retryable"))
                        matched = True
                    if code and reason and matched:
                        break
        if not code:
            code = "blocked"
        if not reason:
            reason = "the builder blocked this job before a session was started"
        return code, reason, retryable

    def _block_condition(self, code: str, worktree) -> dict:
        """The slot facts at block time, so a later run can prove they cleared."""
        if code == "worktree_limit":
            from curator_team.clearing import count_job_worktrees

            try:
                active = count_job_worktrees(
                    self.settings.worktree_root, self.batch_worktree
                )
            except Exception:
                active = -1
            return {"active": int(active), "max": int(self.settings.max_worktrees)}
        if code == "slot_held":
            holder = ""
            try:
                holder = self._job_store().slot_holder(worktree) or ""
            except Exception:
                holder = ""
            return {"worktree": str(worktree or ""), "slot_holder": holder}
        return {}

    def _blocking_condition_cleared(self, record: dict, task=None,
                                    worktree=None, base_sha: str = "") -> bool:
        """True when a transient block's cause is gone before its timer.

        Job 216: job 191's worktree_limit backoff still held the queue after the
        slot had actually freed, because only the clock was consulted. The
        recorded condition is the proof: the same count must have dropped, or
        the holder named on the record must no longer hold a live/blocked slot.
        An unknown or missing condition never releases early.
        """
        if not record:
            return False
        # Dec 14: environment terminal blocks reopen only on proof the
        # environment changed: the batch worktree origin now matches the
        # approved repository (origin_mismatch / mmap builder_error), the
        # checkout exists, or the base commit is present.
        code0 = str(record.get("code") or "")
        if code0 in {"origin_mismatch", "builder_error"}:
            if task is None or worktree is None:
                return False
            if code0 == "builder_error" and "mmap" not in str(
                    record.get("reason") or "").lower() and "deadlock" not in str(
                    record.get("reason") or "").lower():
                return False
            try:
                return bool(gitops.origin_matches(
                    worktree, str(getattr(task, "repository", "") or "")))
            except Exception:
                return False
        if code0 == "checkout_missing":
            return worktree is not None and Path(worktree).is_dir()
        if code0 == "base_missing":
            if worktree is None or not base_sha:
                return False
            try:
                return bool(gitops.ref_exists(worktree, base_sha))
            except Exception:
                return False
        if str(record.get("kind") or "") != BLOCKER_TRANSIENT:
            return False
        condition = record.get("condition")
        if not isinstance(condition, dict):
            condition = {}
        code = str(record.get("code") or "")
        from curator_team.clearing import count_job_worktrees

        if code == "worktree_limit":
            recorded = condition.get("active")
            if isinstance(recorded, bool) or not isinstance(recorded, int) or recorded < 0:
                return False
            try:
                current = count_job_worktrees(
                    self.settings.worktree_root, self.batch_worktree
                )
            except Exception:
                return False
            return current < recorded and current < int(self.settings.max_worktrees)
        if code == "slot_held":
            holder = str(condition.get("slot_holder") or "").strip()
            if not holder:
                return False
            try:
                state = self._job_store().slot_state(holder)
            except Exception:
                return False
            return state not in SLOT_CLAIMED_STATES
        return False
    def _record_repo_view(self, result: ManagerResult, task, worktree: Path) -> None:
        """Job 171: the repo's views plus a local digest, for the loop to reason over.

        Curator's loop reaches this at every dispatch, so viewing a repo is part
        of the loop rather than a one-off script. It is offline: the digest is
        built from the job's own checkout and stamped with its commit, and a
        private repo's brief is the same shape as a public one because nothing
        is uploaded either way. A repo view never stops a job.
        """
        try:
            brief = repo_views.loop_brief(
                getattr(task, "repository", ""),
                worktree,
                reports_dir=self.reports_dir,
                job_id=result.job_id or "",
            )
        except Exception as exc:  # the loop reports, it never propagates
            self._audit("repo_view_failed", task=result.task_id, error=str(exc)[:300])
            return
        digest = brief.get("digest") or {}
        self._note(result, "repo-view", repo_views.brief_note(brief))
        self._audit(
            "repo_view_ready",
            task=result.task_id,
            job=result.job_id,
            repo=brief.get("repo"),
            hosted=brief.get("hosted_allowed"),
            commit=digest.get("commit"),
            digest_path=digest.get("path"),
        )

    def _prompt_dir(self) -> Path:
        return Path(self.prompt_dir)

    def _ensure_prompt(self, path: Path, spec: dict,
                       guidance: str = "") -> bool:
        """Write the spec prompt file, refreshing a stale one.

        Dec 15 22:41 PT: building jobs whose prompt files predate
        the ETA ask stayed ETA pending forever because an existing
        prompt was reused as-is. A prompt with the vision but no
        ETA rule gains the rule in place; a prompt without the
        vision is regenerated whole. Returns True when written.
        """
        from curator_team.dan_eta import ETA_RULE

        if path.exists():
            text = path.read_text(encoding="utf-8", errors="ignore")
            if "COS vision" in text and "ETA:" in text:
                return False
            if "COS vision" in text:
                with path.open("a", encoding="utf-8") as fh:
                    fh.write("\n" + ETA_RULE + "\n")
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
                return True
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text(prompt_body(spec, guidance=guidance),
                        encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return True


    # -- learning ------------------------------------------------------------

    def _load_skill_for_job(self, job_id: str, spec: dict, result) -> tuple[str, str]:
        """Auto-load the best learned skill into this job's prompt.

        Returns ``(guidance, skill_name)``. A missing or broken learning loop
        never stops a job: the prompt is simply written without guidance.
        """
        if self.learning is None:
            return "", ""
        query = f"{spec.get('title') or ''} {spec.get('goal') or ''}".strip()
        try:
            loaded = self.learning.load(query, project_id=spec.get("project_id"))
        except Exception as exc:
            self._audit(
                "learning_load_failed",
                job=job_id,
                error=f"{type(exc).__name__}: {exc}"[:300],
            )
            return "", ""
        if loaded is None:
            return "", ""
        self._loaded_skills[job_id] = loaded.skill.name
        self._note(
            result,
            "skill",
            f"reused learned skill '{loaded.skill.name}' (match {loaded.score:.2f})",
        )
        self._audit(
            "skill_loaded", job=job_id, skill=loaded.skill.name, score=loaded.score
        )
        return loaded.block, loaded.skill.name

    def _learn_after_fold(self, result, spec: dict, started: float) -> None:
        """Measure the folded job: a reuse if a skill was loaded, else learn.

        Runs after the fold, never inside it: a learning failure is audited and
        can never turn a folded job into a failure.
        """
        if self.learning is None or result.outcome != "folded" or not result.job_id:
            return
        elapsed = round(max(0.0, self.clock() - started), 3)
        skill_name = self._loaded_skills.pop(result.job_id, "")
        try:
            if skill_name:
                reuse = self.learning.reuse(
                    result.job_id,
                    skill_name,
                    Measurement(seconds=elapsed),
                    note="manager fold: the learned skill was in the job prompt",
                )
                self._note(result, "learning", reuse.summary())
                self._audit(
                    "skill_reused",
                    job=result.job_id,
                    skill=skill_name,
                    helped=reuse.helped,
                    seconds_saved=reuse.seconds_saved,
                    percent_faster=reuse.percent_faster,
                    tokens_saved=reuse.tokens_saved,
                    cost_saved=reuse.cost_saved,
                    retired=reuse.retired,
                )
                return
            solved = SolvedJob(
                job_id=result.job_id,
                project_id=str(spec.get("project_id") or ""),
                goal=str(spec.get("goal") or ""),
                title=str(spec.get("title") or ""),
                task_id=str(spec.get("task_id") or result.task_id or ""),
                steps=tuple(
                    str(item.get("detail") or item.get("step") or "")
                    for item in result.steps
                    if item.get("step") not in {"learning", "skill"}
                ),
                checks=tuple(
                    str(item.get("label"))
                    for item in spec.get("checks") or ()
                    if isinstance(item, dict) and item.get("label")
                ),
                measurement=Measurement(seconds=elapsed),
            )
            learned = self.learning.learn(solved)
        except Exception as exc:
            self._audit(
                "learning_failed",
                job=result.job_id,
                error=f"{type(exc).__name__}: {exc}"[:300],
            )
            return
        self._note(
            result,
            "learning",
            f"{learned.action} skill '{learned.skill.name}' v{learned.skill.version}",
        )
        self._audit(
            "skill_learned",
            job=result.job_id,
            skill=learned.skill.name,
            action=learned.action,
            version=learned.skill.version,
        )

    # -- the session layer (tmux on POSIX, ConPTY on Windows) ----------------

    def _windows_lane(self):
        """The ConPTY lane when this host uses it, else ``None`` (job 180)."""
        if self._windows_sessions is not None:
            return self._windows_sessions
        if not windows_lane.is_windows_host():
            return None
        if self._windows_lane_instance is None:
            self._windows_lane_instance = windows_lane.WindowsLane()
        return self._windows_lane_instance

    def _windows_env(self) -> dict[str, str]:
        """The environment a Windows session is started with.

        ``safe_env`` keeps only the minimal POSIX keys; a Windows process also
        needs its system directories to resolve ``freebuff`` and its runtime.
        """
        env = safe_env()
        path = os.environ.get("PATH") or env.get("PATH") or ""
        if path:
            env["PATH"] = path
        for key in (
            "SYSTEMROOT",
            "WINDIR",
            "APPDATA",
            "LOCALAPPDATA",
            "USERPROFILE",
            "PATHEXT",
            "TEMP",
            "TMP",
            "COMSPEC",
        ):
            if key in os.environ:
                env[key] = os.environ[key]
        # Dell per-slot lease wins on Windows too: its home is the
        # authority, Surface select must not choose a second account.
        _lease_home = os.environ.get("COS_FREEBUFF_HOME") or ""
        if _lease_home and Path(_lease_home).is_dir():
            env["HOME"] = _lease_home
            env["USERPROFILE"] = _lease_home
            if os.environ.get("COS_FREEBUFF_ACCOUNT"):
                env["COS_FREEBUFF_ACCOUNT"] = os.environ["COS_FREEBUFF_ACCOUNT"]
            return env
        # Dec 16 2026 fleet lease: no Surface select() fallback. Dan
        # runs under Melisa's leased profile home above, or the start
        # refuses by name in _start_session_inner -- never a locally
        # selected account another host may own.
        return env


    # -- Freebuff CLI account rotation (Dec 14 2026) --------------------------

    def _rotation(self):
        if self._account_rotation is None:
            self._account_rotation = freebuff_accounts.rotation_from_settings(
                self.settings, clock=self.clock
            )
        return self._account_rotation

    def _fleet_authority(self):
        cached = getattr(self, "_fleet_authority_cache", None)
        if cached is None:
            host = str(getattr(self.settings, "host", "") or "").lower()
            key = None
            if host != "mac":
                from curator_team import signing as _signing
                key = _signing.load_key(self.settings.key_path)
            cached = fleet_accounts.authority(
                self.settings, key, clock=self.clock)
            self._fleet_authority_cache = cached
        return cached

    def _fleet_swap_grant(self, session, excluded):
        """Grant a new host-owned label before releasing the old one.

        The swap leases under the same lease key Melisa granted, so the
        store replaces the old record only once the new grant exists.
        Stacking onto a label this host already owns is a valid grant;
        a label another host owns is refused by name. A hold (scarcity,
        fleet limit, bridge down) grants nothing and the caller stands
        down to Melisa refill -- never a local re-choose.
        """
        host = str(getattr(self.settings, "host", "") or "mac").lower()
        key = os.environ.get("COS_FREEBUFF_LEASE_KEY") or session
        rotation = self._rotation()
        data = rotation._load()
        now = float(self.clock())
        enrolled, candidates = [], []
        for profile in rotation.profiles:
            label = fleet_accounts.normalize_label(profile.account_id)
            if not label:
                continue
            if profile.enrolled:
                enrolled.append(label)
            if rotation.is_open(profile, data, now) \
                    and label not in excluded:
                candidates.append(label)
        counts: dict[str, int] = {}
        for name, lease in (data.get("leases") or {}).items():
            if not isinstance(lease, dict) or str(name) == str(key):
                continue
            label = fleet_accounts.normalize_label(lease.get("account"))
            if label:
                counts[label] = counts.get(label, 0) + 1
        candidates = [
            label for _count, _index, label in sorted(
                (counts.get(label, 0), index, label)
                for index, label in enumerate(candidates))]
        try:
            # Identity hashes collapse duplicate profiles to the
            # canonical label: swapping off acct-1 can never grant
            # its acct-3 duplicate of the same account.
            grant = self._fleet_authority().lease(
                host=host, lease_key=key, candidates=candidates,
                enrolled=enrolled, exclude=sorted(excluded),
                identities=rotation.identity_fingerprints())
        except Exception as exc:
            return fleet_accounts.bridge_hold(host, key, exc)
        return grant

    def _fleet_report_limit(self, label, until, evidence=""):
        try:
            identities = self._rotation().identity_fingerprints()
            identity = identities.get(
                fleet_accounts.normalize_label(label), "")
            return self._fleet_authority().report_limit(
                host=str(getattr(self.settings, "host", "")
                         or "mac").lower(),
                label=label, until_epoch=float(until),
                evidence=str(evidence or "")[:200], identity=identity,
                identities=identities)
        except Exception:
            return {}

    def _rotate_account(self, session, worktree, *, screen=None, login=None,
                        result=None, prompt=None) -> tuple[bool, str]:
        """Move Dan's session to the next open account profile.

        The limited/signed-out profile is recorded with its reset time, the
        session is stopped and restarted in the same worktree on the next
        open profile (same job, same claim, dirty work untouched), and the
        prompt is re-sent when one was already in flight. Bounded by the
        number of configured accounts; never a retry storm, never a password.
        """
        rotation = self._rotation()
        if not rotation.enabled:
            return False, "no Freebuff account profiles are configured"
        current_id = self._session_accounts.get(session, "")
        if not current_id:
            held = rotation.session_account(session)
            current_id = held.account_id if held else ""
        if screen is not None and current_id:
            until = rotation.mark_limited(current_id, screen)
            self._fleet_report_limit(current_id, until, screen.evidence)
            self._last_limit_detail = (
                f"Freebuff account {current_id} hit its {screen.kind} limit "
                f"({screen.evidence}); it is out of rotation until "
                f"{time.strftime('%H:%M', time.localtime(until))}"
            )
        if login is not None and current_id:
            rotation.mark_needs_login(current_id)
            self._last_limit_detail = (
                f"Freebuff account {current_id} showed its login screen "
                f"({login.evidence}); Vincent signs that profile in himself "
                "(secure entry) and it stays out of rotation until he does"
            )
        excluded = {current_id} if current_id else set()
        for _attempt in range(len(rotation.profiles)):
            # Fleet swap: grant the new host-owned label BEFORE the old
            # session stops / old lease record is replaced. Stacking on
            # this host's own label is allowed; another host's label is
            # refused by name. No grant stands down to Melisa refill.
            grant = self._fleet_swap_grant(session, excluded)
            if grant.get("decision") != "leased":
                detail = (grant.get("reason")
                          or "account-lease hold: no host-owned account "
                             "to swap to")
                detail += ("; standing down to Melisa refill, which "
                           "leases an account for this host when one "
                           "frees")
                self._last_limit_detail = detail
                self._audit("account_rotation_hold", session=session,
                            **{"from": current_id}, detail=detail[:600])
                if screen is not None:
                    # The old label is fleet-limited; releasing its
                    # lease cannot grant it to anyone until the reset.
                    try:
                        self._fleet_authority().release(
                            host=str(getattr(self.settings, "host", "")
                                     or "mac").lower(),
                            lease_key=os.environ.get(
                                "COS_FREEBUFF_LEASE_KEY") or session)
                    except Exception:
                        pass
                return False, detail
            new_profile = rotation.profile(
                str(grant.get("profile_label") or grant.get("label")
                    or ""))
            if new_profile is not None:
                os.environ["COS_FREEBUFF_ACCOUNT"] = \
                    new_profile.account_id
                os.environ["COS_FREEBUFF_CONFIG_DIR"] = \
                    str(new_profile.config_dir)
            self._stop_session(session)
            self._session_accounts.pop(session, None)
            started = self._start_session(
                session, worktree, via="resume", exclude_accounts=excluded
            )
            if not started.ok:
                detail = started.detail or str(started.code)
                self._last_limit_detail = detail
                self._audit("account_rotation_failed", session=session,
                            **{"from": current_id}, detail=detail[:600])
                return False, detail
            new_id = self._session_accounts.get(session, "")
            if self._wait_for_ready(session, allow_rotation=False):
                if prompt:
                    delivery = self._send_prompt(session, prompt)
                    if not delivery:
                        detail = (
                            f"rotated to Freebuff account {new_id} but the "
                            f"prompt could not be re-sent: {delivery.reason}"
                        )
                        self._audit("account_rotation_prompt_failed",
                                    session=session, **{"from": current_id, "to": new_id},
                                    detail=detail[:600])
                        return False, detail
                self._account_switches += 1
                detail = (
                    f"rotated Dan from Freebuff account {current_id or '(none)'} "
                    f"to {new_id}; same session {session}, same worktree"
                )
                self._audit("account_rotated", session=session,
                            **{"from": current_id, "to": new_id,
                               "kind": screen.kind if screen else "login",
                               "switches": self._account_switches})
                if result is not None:
                    self._note(result, "account_rotation", detail)
                return True, detail
            # The new profile is itself limited or signed out: record it and
            # try the next open one, still bounded by the account count.
            pane = self._capture_pane(session)
            limit = freebuff_accounts.find_limit(pane)
            login_screen = freebuff_login.find_login(pane)
            if limit.rotatable and new_id:
                until = rotation.mark_limited(new_id, limit)
                self._fleet_report_limit(new_id, until, limit.evidence)
                excluded.add(new_id)
                continue
            if login_screen.present and new_id:
                rotation.mark_needs_login(new_id)
                excluded.add(new_id)
                continue
            detail = (
                f"rotated to Freebuff account {new_id} but it showed no input "
                f"prompt within {self.ready_timeout_seconds}s"
            )
            self._last_limit_detail = detail
            return False, detail
        detail = ("account-lease hold: no Freebuff account available "
                  "to this host to swap to; standing down to Melisa "
                  "refill")
        self._last_limit_detail = detail
        self._audit("account_rotation_exhausted", session=session,
                    **{"from": current_id}, detail=detail[:600])
        return False, detail

    def _live_dan_sessions(self, exclude: str = "") -> list[str]:
        """Every fb-j session that exists now (cap truth).

        Dec 14 Mac over-cap root: counting only working/unreadable panes
        let a 4th Dan start beside 3 panes whenever one read idle_prompt
        between turns (or had just started and not drawn "working" yet);
        it then flipped working and Mac held 4 panes against cap 3.
        A pane that exists holds a slot until the sweep reaps it.
        Never raises.
        """
        try:
            listed = self._run(
                ("tmux", "-L", TMUX_SOCKET, "list-sessions", "-F", "#{session_name}"),
                timeout=15, env=self._tmux_env(),
            )
            if not listed.ok:
                return []
            return [name.strip() for name in (listed.stdout or "").splitlines()
                    if name.strip().startswith("fb-j-")
                    and name.strip() != exclude]
        except Exception:
            return []

    def _dan_session_truth(self, exclude: str = ""):
        """(building, gating) Dan panes on this host; never raises.

        Dec 15 22:10 PT: Dan-done panes whose manage still gates held
        the building cap (panes 8/8, building ~4/8, slot-full beside
        supply). A proven idle/end-session pane past the wedge age is
        gating: it counts only toward the total holder bound
        (melisa_pull.holder_bound), never the building cap. Working,
        unreadable, picker/takeover and young panes count building
        (Dec 14 Mac idle-between-turns lesson: unknown is building).
        A proven wedged welcome-screen pane counts neither; the reap
        clears it (Dec 15 Dell 696/738).
        """
        building, gating = [], []
        for name in self._live_dan_sessions(exclude=exclude):
            try:
                shown = self._run(
                    ("tmux", "-L", TMUX_SOCKET, "display-message", "-p",
                     "-t", name, "#{session_created}"),
                    timeout=15, env=self._tmux_env(),
                )
                created = float((shown.stdout or "").strip().splitlines()[0])
                age = self.clock() - created
            except Exception:
                building.append(name)
                continue
            try:
                from curator_team.takeover_ack import (
                    KIND_IDLE,
                    KIND_IDLE_PROMPT,
                    KIND_NOT_STARTED,
                    classify_pane,
                )

                kind = classify_pane(self._capture_pane(name)).kind
            except Exception:
                kind = ""
            # Dec 15 22:55 PT: a proven idle/done pane is gating
            # at any age. Young age alone counted an interrupted
            # canary's idle_prompt pane as building 3/3 while
            # seats read 2/3, and every refill start died
            # slot_full in this guard. Young working/unknown/
            # not-started still counts building (startup grace).
            if kind in (KIND_IDLE_PROMPT, KIND_IDLE):
                gating.append(name)
                continue
            if age <= WEDGE_PANE_AGE_SECONDS:
                building.append(name)
                continue
            if kind == KIND_NOT_STARTED:
                continue
            # Dec 16 17:43 PT Mac: blank resumed panes (unreadable
            # capture, node CPU 0) counted building past every
            # bound, so the start guard refused fresh Dan slot_full
            # beside seats 0/6. Blank past the wedge age is gating
            # (holder bound only); young blank still builds above.
            from curator_team.takeover_ack import KIND_UNREADABLE
            if kind == KIND_UNREADABLE:
                gating.append(name)
                continue
            building.append(name)
        return building, gating

    def _counted_dan_sessions(self, exclude: str = "") -> list[str]:
        """Every slot-holding pane (building + gating), wedged excluded."""
        building, gating = self._dan_session_truth(exclude=exclude)
        return building + gating

    def _start_session(
        self,
        session: str,
        worktree: Path,
        extra_args: tuple[str, ...] = (),
        *,
        via: str = "",
        exclude_accounts=(),
    ) -> CommandResult:
        # Dec 14 Mac: cap check + account choose + tmux new-session are one
        # serialized step. The cap check used to run outside the start lock,
        # so concurrent drivers each saw <cap panes and all started (4-5
        # panes vs cap 3, acct double-leased by racing choose() calls).
        if self._windows_lane() is not None:
            return self._start_session_inner(
                session, worktree, extra_args, via=via,
                exclude_accounts=exclude_accounts)
        with freebuff_accounts.serialized_start(
            Path(self.settings.data_dir) / freebuff_accounts.STATE_NAME
        ):
            return self._start_session_inner(
                session, worktree, extra_args, via=via,
                exclude_accounts=exclude_accounts)

    def _start_session_inner(
        self,
        session: str,
        worktree: Path,
        extra_args: tuple[str, ...] = (),
        *,
        via: str = "",
        exclude_accounts=(),
    ) -> CommandResult:
        if not Path(worktree).is_dir():
            return CommandResult(False, 2, "", f"working directory does not exist: {worktree}")
        # Job 432: Dan is started only through Melisa's builder step. A start
        # around her is the manager-direct bypass that ran a bare ``freebuff``
        # and died on an empty pane, so it is refused with its name and reason.
        # A resume of a session this run already started names ``resume``.
        origin = via or self._dan_start_via
        refusal = melisa_pull.manager_direct_refusal(
            origin,
            host=getattr(getattr(self, "settings", None), "host", ""),
            worktree=str(worktree),
        )
        if refusal:
            self._audit(
                "dan_start_refused",
                session=session,
                worktree=str(worktree),
                via=origin,
                reason=refusal[:600],
            )
            return CommandResult(False, 3, "", refusal)
        # Job 432 (431 follow-on): the one start argv, with this host's
        # configured binary first and a fail-fast named refusal when it is not
        # executable.
        try:
            dan_argv = melisa_pull.dan_start_argv(
                getattr(self, "settings", None),
                extra_args=extra_args,
                worktree=worktree,
                binary=self.freebuff_binary,
            )
        except melisa_pull.MelisaPullError as exc:
            self._audit(
                "dan_start_refused",
                session=session,
                worktree=str(worktree),
                binary=self.freebuff_binary,
                reason=str(exc)[:600],
            )
            return CommandResult(False, 3, "", str(exc))
        # Dec 14 2026 cap enforcement at the start itself: manager retries
        # bypassed Melisa's pull gate and spawned 7-9 fb-j panes against
        # cap 3. Live working panes are the truth; at cap this start is a
        # named slot_full capacity block (retry when a slot frees), never
        # another pane. Own session excluded so resume/reopen still works.
        if self._windows_lane() is None:
            host = str(getattr(getattr(self, "settings", None), "host", "") or "").lower()
            try:
                # Dynamic capacity: config-added and Melisa-learned
                # slots start here too, not only on the tiles.
                _configured = (
                    getattr(self.settings, "max_worktrees", None)
                    if str(getattr(self.settings, "host", "") or ""
                           ).lower() == host
                    and getattr(self.settings,
                                "max_worktrees_explicit", False)
                    else None)
                cap = melisa_pull.effective_cap(
                    host, configured=_configured,
                    data_dir=getattr(self.settings, "data_dir", None))
            except Exception:
                cap = int(getattr(self.settings, "max_worktrees", 0) or 0)
            if cap:
                building, gating = self._dan_session_truth(
                    exclude=session)
                try:
                    bound = melisa_pull.holder_bound(host, cap)
                except Exception:
                    bound = cap + 2
                # Gating holders never block a start beside empty
                # building seats (Dec 16 09:28 PT); cap is building.
                if len(building) >= cap:
                    detail = (
                        f"slot_full: {host or 'this host'} building "
                        f"{len(building)}/{cap}, gating {len(gating)}, "
                        f"holders {len(building) + len(gating)}/{bound} "
                        f"({', '.join(building + gating)}); no new Dan "
                        "session was started, retry when a slot frees"
                    )
                    self._audit("dan_start_refused", session=session,
                                worktree=str(worktree), reason=detail[:600])
                    return CommandResult(False, 5, "", detail)
        # Dec 14 2026: pick the next open account profile. An unenrolled or
        # limited profile is never started, so it can never raise a keychain
        # dialog (job 655) or burn a start on a daily limit.
        rotation = self._rotation()
        profile = None
        # Fleet lease (Dec 16 2026): Melisa already leased this
        # dispatch's account for this host (stacking on the host's own
        # label allowed) and names it in the order env (Mac
        # COS_FREEBUFF_CONFIG_DIR, Dell/Surface COS_FREEBUFF_HOME).
        # The manager starts only on that grant: local choose() and
        # the Surface select() fallback are retired as selection paths.
        _leased_home = os.environ.get("COS_FREEBUFF_HOME") or ""
        _grant_dir = os.environ.get("COS_FREEBUFF_CONFIG_DIR") or ""
        _grant_account = os.environ.get("COS_FREEBUFF_ACCOUNT") or ""
        if _grant_dir and rotation.enabled:
            profile = rotation.profile(
                fleet_accounts.normalize_label(_grant_account))
            if profile is None or str(profile.config_dir) != _grant_dir \
                    or not profile.enrolled \
                    or not rotation.is_open(
                        profile, rotation._load(), float(self.clock())) \
                    or profile.account_id in {
                        fleet_accounts.normalize_label(a)
                        for a in exclude_accounts}:
                detail = ("account-lease hold: the fleet grant "
                          f"{_grant_account or '(none)'} is not an "
                          "enrolled open profile on this host; Dan is "
                          "not started on a locally chosen account")
                self._last_limit_detail = detail
                self._audit("dan_start_refused", session=session,
                            worktree=str(worktree), reason=detail[:600])
                return CommandResult(False, 4, "", detail)
            self._session_accounts[session] = profile.account_id
            # Dec 16 17:43 PT: a signed Mac profile without the CLI
            # binary in its config dir launches a blank node pane
            # (acct-5 signed in, Dan never drew). Link the runtime
            # files first; never credentials.
            try:
                profile.ensure_links()
            except Exception:
                pass
            self._audit("account_selected", session=session,
                        account=profile.account_id)
        elif rotation.enabled and not (
                _leased_home and Path(_leased_home).is_dir()):
            detail = ("account-lease hold: no fleet account lease grant "
                      "for this start; Melisa leases an account for "
                      "this host before ordering Dan (no local choose)")
            self._last_limit_detail = detail
            self._audit("dan_start_refused", session=session,
                        worktree=str(worktree), reason=detail[:600])
            return CommandResult(False, 4, "", detail)
        elif not rotation.enabled and not (
                _leased_home and Path(_leased_home).is_dir()) \
                and freebuff_accounts.load_state(
                    self.settings.data_dir) is not None:
            detail = ("account-lease hold: no fleet account lease grant "
                      "for this start; Melisa leases an account for "
                      "this host before ordering Dan (no select "
                      "fallback)")
            self._last_limit_detail = detail
            self._audit("dan_start_refused", session=session,
                        worktree=str(worktree), reason=detail[:600])
            return CommandResult(False, 4, "", detail)
        # Dec 14 account rotation: under a rotated profile home the npm
        # launcher would re-download the 124MB binary into that profile;
        # launch the installed CLI binary directly instead.
        # No Surface select() fallback (Dec 16 2026 fleet lease): the
        # leased profile home above is the only account authority.
        self._dan_profile = {}
        lane = self._windows_lane()
        if lane is not None:
            log_path = self.settings.data_dir / "sessions" / f"{session}.log"
            windows_env = self._windows_env()
            if profile is not None:
                windows_env.update(profile.env())
            try:
                lane.start(
                    session,
                    Path(worktree),
                    extra_args=tuple(extra_args),
                    env=windows_env,
                    binary=dan_argv[0],
                    log_path=log_path,
                )
            except Exception as exc:
                return CommandResult(
                    False,
                    1,
                    "",
                    f"the Windows session could not be started: "
                    f"{type(exc).__name__}: {exc}",
                )
            return CommandResult(True, 0, "", "")
        poisoned = self._tmux_server_deleted_cwd(worktree)
        if poisoned:
            return CommandResult(False, 2, "", poisoned)
        # Job 431: name a missing binary before the pane dies instantly. A bare
        # name is looked up on the tmux PATH only; never on this process's PATH.
        env = self._tmux_env()
        binary = self.freebuff_binary
        if "/" in binary:
            found = Path(binary).is_file() and os.access(binary, os.X_OK)
        else:
            found = shutil.which(binary, path=env.get("PATH")) is not None
        if not found:
            return CommandResult(
                False,
                127,
                "",
                f"freebuff binary {binary!r} is not executable on the tmux PATH "
                f"{env.get('PATH')!r}; set [team.freebuff] binary to an "
                f"absolute path to the Freebuff executable",
            )
        if profile is not None:
            dan_argv = [
                "env",
                f"{freebuff_accounts.CONFIG_DIR_ENV}={profile.config_dir}",
                *dan_argv,
            ]
        # Job 655 keychain-storm guard lives in _start_session's wrapper:
        # one Freebuff CLI start at a time on this host (cap check and
        # account choose included), builds still run parallel.
        # Account rotation (Dec 14 Dell): Melisa's order names the
        # Freebuff account profile home; the pane's HOME is that profile
        # so Dan's CLI sign-in is that Google account slot. tmux -e sets
        # the session environment on the already-running server (a client
        # env would not reach the pane). Absent the order env, unchanged.
        session_env = []
        profile_home = os.environ.get("COS_FREEBUFF_HOME") or ""
        if profile_home and Path(profile_home).is_dir():
            session_env = ["-e", f"HOME={profile_home}"]
            account = os.environ.get("COS_FREEBUFF_ACCOUNT") or ""
            if account:
                session_env += ["-e", f"COS_FREEBUFF_ACCOUNT={account}"]
        if profile is not None:
            # The fleet grant rides tmux -e so the pane itself carries
            # the host-owned label + config dir (env pass-through).
            session_env += [
                "-e", f"{freebuff_accounts.CONFIG_DIR_ENV}="
                      f"{profile.config_dir}",
                "-e", f"COS_FREEBUFF_ACCOUNT={profile.account_id}",
            ]
            lease_key = os.environ.get("COS_FREEBUFF_LEASE_KEY") or ""
            if lease_key:
                session_env += ["-e", f"COS_FREEBUFF_LEASE_KEY={lease_key}"]
        # Rotated profile home rides tmux -e so the pane (not just the
        # tmux client) resolves Freebuff sign-in from that profile.
        profile_env = []
        selected = getattr(self, "_dan_profile", {}) or {}
        if selected.get("home") and Path(selected["home"]) != \
                freebuff_accounts.real_home():
            profile_env = ["-e", f"HOME={selected['home']}",
                           "-e", f"USERPROFILE={selected['home']}",
                           "-e", f"COS_FREEBUFF_PROFILE={selected['label']}"]
            gitconfig = freebuff_accounts.real_home() / ".gitconfig"
            if gitconfig.is_file():
                profile_env += ["-e", f"GIT_CONFIG_GLOBAL={gitconfig}"]
        return self._run(
            (
                "tmux",
                "-L",
                TMUX_SOCKET,
                "new-session",
                "-d",
                # Dec 15 Dell: an 80x24 detached pane garbles Freebuff's
                # TUI (welcome box over the input, prompt text wrapped
                # through the footer), which hid the ready/working
                # markers the loop reads. A wider pane renders clean.
                "-x", "160",
                "-y", "48",
                "-s",
                session,
                "-c",
                str(worktree),
                *session_env, *profile_env,
                *dan_argv,
            ),
            cwd=worktree,
            timeout=60,
            env=env,
        )

    def _tmux_server_deleted_cwd(self, worktree=None) -> str:
        """Restart a tmux server sitting in a deleted cwd, or name why not.

        Job 422 (Dell live Dec 12): the long-lived ``cos-test`` server's
        cwd was a removed worktree, so every new Dan pane drew empty and
        the job died ``session_not_ready`` after 240s of empty captures,
        while old idle panes still read prompt-ready. When the server
        cwd is deleted and no pane is working (idle prompt / empty
        only), kill the server so this session starts a fresh one from
        a live cwd; worktrees and files are untouched. A working pane
        keeps the server and the start refuses by name instead of
        stranding another empty pane. Returns "" when safe to start.

        Dec 15 22:28 PT Dell slot 2: new-session passes -c <worktree>
        explicitly, and a probe pane beside the working Dan drew and
        printed its cwd despite the deleted server cwd. A live
        worktree cwd is safe; refusing starved the empty slot.
        """
        if worktree and Path(worktree).is_dir():
            return ""
        listed = self._run(
            ("tmux", "-L", TMUX_SOCKET, "list-panes", "-a", "-F",
             "#{pane_pid} #{session_name}"),
            timeout=15, env=self._tmux_env(),
        )
        if not listed.ok or not (listed.stdout or "").strip():
            return ""  # no server yet; new-session starts a fresh one
        server = self._run(
            ("tmux", "-L", TMUX_SOCKET, "display-message", "-p", "#{pid}"),
            timeout=15, env=self._tmux_env(),
        )
        pid = (server.stdout or "").strip().splitlines()
        pid = pid[0].strip() if pid else ""
        if not pid.isdigit():
            return ""
        cwd = ""
        proc_cwd = Path(f"/proc/{pid}/cwd")
        try:
            if proc_cwd.is_symlink() or proc_cwd.exists():
                cwd = os.readlink(proc_cwd)
        except OSError:
            cwd = ""
        if not cwd:
            lsof = self._run(
                ("lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"),
                timeout=15, env=self._tmux_env(),
            )
            for line in (lsof.stdout or "").splitlines():
                if line.startswith("n/"):
                    cwd = line[1:].strip()
        if not cwd or Path(cwd).is_dir():
            return ""
        # Deleted server cwd. Only restart when nothing is working.
        for line in (listed.stdout or "").splitlines():
            parts = line.split(None, 1)
            if len(parts) != 2:
                continue
            pane = self._capture_pane(parts[1].strip())
            text = (pane or "").strip()
            if text and "Enter a coding task" not in text:
                return (
                    f"the tmux {TMUX_SOCKET} server cwd {cwd} is deleted "
                    f"and session {parts[1].strip()} is working, so a new "
                    "Dan pane would draw empty; refusing to strand it"
                )
        killed = self._run(
            ("tmux", "-L", TMUX_SOCKET, "kill-server"),
            timeout=15, env=self._tmux_env(),
        )
        self._audit(
            "tmux_server_restarted", socket=TMUX_SOCKET, deleted_cwd=cwd,
            ok=killed.ok, detail=killed.detail[:300],
        )
        if not killed.ok:
            return (
                f"the tmux {TMUX_SOCKET} server cwd {cwd} is deleted and "
                f"the idle server could not be restarted: {killed.detail}"
            )
        return ""

    def _with_eta_ask(self, session: str, text: str) -> str:
        """Carry the ETA ask on every send to Dan (Dec 15 22:41 PT).

        Initial dispatch already asks; continue/resume/rotate/ad
        sends did not, so jobs started before the ask existed (or
        Dan simply had not answered) stayed ETA pending. Append the
        ask when missing and record asked_at in dan-eta.json once
        per job as proof the ask was sent. This rides the existing
        send lane at its natural continue point; it never interrupts
        Dan mid-tool-call on its own.
        """
        try:
            from curator_team.dan_eta import ETA_ASK, mark_asked

            if "ETA:" not in text:
                text = text.rstrip() + " " + ETA_ASK
            job_id = session[3:] if str(session).startswith("fb-") else ""
            if job_id:
                mark_asked(self.settings.data_dir, job_id)
        except Exception:
            pass
        return text

    def _send_prompt(self, session: str, text: str) -> windows_lane.PromptDelivery:
        text = self._with_eta_ask(session, text)
        """Send the prompt, and say why when it did not submit (job 249)."""
        lane = self._windows_lane()
        if lane is not None:
            try:
                return windows_lane.as_delivery(lane.send_prompt(session, text))
            except Exception as exc:
                return windows_lane.PromptDelivery(
                    False,
                    reason=f"the Windows lane raised {type(exc).__name__}: {exc}",
                )
        # Dec 15 2026 Dell wedge, second layer: typing + Enter is not
        # submission on the CPU-starved Dell (Melisa+manage+Dan share a
        # 1-core CPUQuota cgroup). The TUI had not registered the typed
        # prompt when Enter arrived, so Enter hit an empty input and the
        # prompt sat unsent on the welcome screen (696/738, proof P2) or
        # vanished unstarted (proof P1). Type in chunks, wait until the
        # prompt's own text is visible in the pane, only then Enter, and
        # verify submission from the pane with bounded Enter retries.
        # A prompt that never becomes visible is cleared and retyped
        # once; a proven-unsent prompt fails named, never silently.
        paste_attempts = 0
        last_kind = ""
        for paste in range(1, 3):
            paste_attempts = paste
            if not self._wait_pane_raw(session):
                return windows_lane.PromptDelivery(
                    False,
                    reason=(
                        "the prompt was never typed: Dan's pane tty stayed "
                        "cooked (icanon/echo) past "
                        f"{PROMPT_RAW_TIMEOUT_SECONDS}s, so Freebuff drew "
                        "its welcome screen without taking keyboard input "
                        "and any typing would echo below the input box "
                        "unsubmitted; the worktree and prompt file are kept"
                    ),
                    paste_attempts=paste_attempts,
                    evidence="pane tty cooked",
                )
            # Ads steal the input focus on the Dell (adsEnabled, banner
            # over the welcome screen): Enter lands on the ad, not the
            # prompt. Dismiss a named ad control before typing, bounded,
            # and only keys the ad itself names (freebuff_ads guard).
            # After the raw wait: keys into a cooked pane are line input.
            for _ in range(2):
                try:
                    action = self._ad_guard.observe(
                        self._capture_pane(session))
                except Exception:
                    break
                if not getattr(action, "dismiss_keys", ()):
                    break
                if not self._send_dismiss(session,
                                          tuple(action.dismiss_keys)):
                    break
                self.sleep(PROMPT_SUBMIT_SETTLE_SECONDS)
            typed_ok = True
            for index in range(0, len(text), PROMPT_TYPE_CHUNK_CHARS):
                chunk = text[index:index + PROMPT_TYPE_CHUNK_CHARS]
                typed = self._run(
                    ("tmux", "-L", TMUX_SOCKET, "send-keys", "-t", session,
                     "-l", "--", chunk),
                    timeout=30, env=self._tmux_env(),
                )
                if not typed.ok:
                    return windows_lane.PromptDelivery(
                        False,
                        reason=(
                            "tmux could not type the prompt: "
                            f"{typed.detail or f'exit {typed.code}'}"
                        ),
                        paste_attempts=paste_attempts,
                    )
                self.sleep(PROMPT_TYPE_CHUNK_SETTLE_SECONDS)
            visible, last_kind = self._wait_prompt_visible(session, text)
            if not visible:
                if paste == 1:
                    # Clear whatever partial input landed and retype once.
                    self._run(
                        ("tmux", "-L", TMUX_SOCKET, "send-keys", "-t",
                         session, "C-u"),
                        timeout=15, env=self._tmux_env(),
                    )
                    self.sleep(PROMPT_SUBMIT_SETTLE_SECONDS)
                    continue
                return windows_lane.PromptDelivery(
                    False,
                    reason=(
                        "the prompt was typed but never submitted: its text "
                        f"never became visible in the pane (pane reads "
                        f"{last_kind or 'unreadable'}) after "
                        f"{paste_attempts} typing attempt(s), so Dan never "
                        "started; the worktree and prompt file are kept"
                    ),
                    paste_attempts=paste_attempts,
                    evidence=f"pane kind {last_kind}",
                )
            enter_attempts = 0
            # Submit keys in order, each verified from the pane: Enter,
            # C-j (LF, raw-mode TUIs), Escape+Enter (modal/ad focus),
            # KPEnter, M-Enter. Dec 15 Dell: plain Enter never submitted
            # with the prompt visible in the box.
            for attempt, keys in enumerate(
                    (("Enter",), ("C-j",), ("Escape", "Enter"),
                     ("KPEnter",), ("M-Enter",))[:PROMPT_ENTER_ATTEMPTS], 1):
                sent = self._run(
                    ("tmux", "-L", TMUX_SOCKET, "send-keys", "-t", session,
                     *keys),
                    timeout=15, env=self._tmux_env(),
                )
                enter_attempts = attempt
                if not sent.ok:
                    return windows_lane.PromptDelivery(
                        False,
                        reason=(
                            "tmux could not press Enter for the prompt: "
                            f"{sent.detail or f'exit {sent.code}'}"
                        ),
                        paste_attempts=paste_attempts,
                        enter_attempts=enter_attempts,
                    )
                self.sleep(PROMPT_SUBMIT_SETTLE_SECONDS)
                pane = self._capture_pane(session)
                unsent, last_kind = self._prompt_unsent_pane(pane, text)
                if not unsent:
                    return windows_lane.PromptDelivery(
                        True,
                        paste_attempts=paste_attempts,
                        enter_attempts=enter_attempts,
                        evidence=(
                            f"prompt visible before Enter; pane read "
                            f"{last_kind or 'unreadable'} after Enter "
                            f"{enter_attempts}/{PROMPT_ENTER_ATTEMPTS}"
                        ),
                        cleared=paste_attempts > 1,
                    )
            return windows_lane.PromptDelivery(
                False,
                reason=(
                    f"the prompt was typed but never submitted: the pane "
                    f"still reads {last_kind} after {enter_attempts} Enter "
                    "press(es), so Dan never started; the worktree and "
                    "prompt file are kept and the run stops named instead "
                    "of polling a wedged pane to the runtime deadline"
                ),
                paste_attempts=paste_attempts,
                enter_attempts=enter_attempts,
                evidence=f"pane kind {last_kind}",
            )
        return windows_lane.PromptDelivery(
            False, reason="the prompt was not submitted",
            paste_attempts=paste_attempts)

    def _pane_tty_raw(self, session: str):
        """True raw tty, False cooked, None unreadable (never raises).

        Raw means the TUI owns the keyboard (-icanon -echo). A cooked
        pane echoes typing below the rendered screen and Enter never
        submits (Dec 15 Dell proof root). Unreadable sight (no pane_tty,
        no termios) answers None so delivery keeps its old behavior
        instead of failing on a guess.
        """
        try:
            shown = self._run(
                ("tmux", "-L", TMUX_SOCKET, "display-message", "-t",
                 session, "-p", "#{pane_tty}"),
                timeout=15, env=self._tmux_env(),
            )
            tty = (shown.stdout or "").strip()
            if not shown.ok or not tty.startswith("/dev/"):
                return None
            import termios

            fd = os.open(tty, os.O_RDONLY | os.O_NOCTTY)
            try:
                attrs = termios.tcgetattr(fd)
            finally:
                os.close(fd)
            lflag = attrs[3]
            return not (lflag & termios.ICANON) and not (lflag & termios.ECHO)
        except Exception:
            return None

    def _force_pane_raw(self, session: str) -> bool:
        """Set raw termios on Dan's pane tty; never raises.

        The TUI drew its input box but never took the keyboard (cooked
        icanon/echo), so typed keys echo below the box and Enter is a
        cooked newline. Clearing ICANON/ECHO (VMIN=1) hands keystrokes
        to Freebuff char by char, the mode a healthy pane sets itself
        within seconds. ISIG stays, so interrupt keys still signal.
        """
        try:
            shown = self._run(
                ("tmux", "-L", TMUX_SOCKET, "display-message", "-t",
                 session, "-p", "#{pane_tty}"),
                timeout=15, env=self._tmux_env(),
            )
            tty = (shown.stdout or "").strip()
            if not shown.ok or not tty.startswith("/dev/"):
                return False
            import termios

            fd = os.open(tty, os.O_RDWR | os.O_NOCTTY)
            try:
                attrs = termios.tcgetattr(fd)
                attrs[3] &= ~(termios.ICANON | termios.ECHO)
                attrs[6][termios.VMIN] = 1
                attrs[6][termios.VTIME] = 0
                termios.tcsetattr(fd, termios.TCSANOW, attrs)
            finally:
                os.close(fd)
            return True
        except Exception:
            return False

    def _wait_pane_raw(self, session: str) -> bool:
        """Wait bounded for the pane tty to go raw; unreadable passes.

        A pane still cooked past PROMPT_RAW_FORCE_AFTER_SECONDS gets
        raw termios set for it once, then the bounded wait continues;
        a pane that still never reads raw fails named at the deadline.
        """
        started = self.clock()
        deadline = started + PROMPT_RAW_TIMEOUT_SECONDS
        forced = False
        while True:
            raw = self._pane_tty_raw(session)
            if raw is None or raw:
                return True
            if self.clock() >= deadline:
                return False
            if (not forced
                    and self.clock() - started
                    >= PROMPT_RAW_FORCE_AFTER_SECONDS):
                forced = True
                self._force_pane_raw(session)
            self.sleep(1)

    @staticmethod
    def _fragment_in_input_box(pane: str, fragment: str) -> bool:
        """Prompt fragment inside the input box, not cooked echo below it.

        Box interior lines start with the box border; cooked-mode echo
        lands below the status line with no border. A pane with no box
        lines at all (older TUI) keeps the whole-pane match.
        """
        lines = str(pane or "").splitlines()
        boxed = [line for line in lines if line.lstrip().startswith("│")]
        scope = "\n".join(boxed) if boxed else str(pane or "")
        folded = " ".join(scope.lower().split())
        return fragment in folded

    def _wait_prompt_visible(self, session: str, text: str):
        """Wait until the typed prompt's text shows in the pane.

        Returns (visible, pane kind). A working pane counts as visible
        (submission already happened); an unreadable capture keeps
        waiting inside the bound, then answers not visible named.
        """
        fragment = " ".join(str(text or "").lower().split())[:40]
        deadline = self.clock() + PROMPT_VISIBLE_TIMEOUT_SECONDS
        kind = ""
        while True:
            pane = self._capture_pane(session)
            unsent, kind = self._prompt_unsent_pane(pane, text)
            if fragment and self._fragment_in_input_box(pane, fragment):
                return True, kind
            if kind == "working":
                return True, kind
            if self.clock() >= deadline:
                return False, kind
            self.sleep(1)

    @staticmethod
    def _prompt_unsent_pane(pane: str, text: str) -> tuple[bool, str]:
        """(proven unsent, pane kind) for a prompt just typed + Entered.

        Proven unsent is narrow on purpose: the welcome screen
        (not_started) after Enter, or an idle prompt with this prompt's
        own text still sitting in the input. A working pane, a started
        chat, or an unreadable capture proves nothing against submission
        and is treated as submitted, so Dan is never double-prompted on a
        guess.
        """
        try:
            from curator_team.takeover_ack import (
                KIND_IDLE_PROMPT,
                KIND_NOT_STARTED,
                classify_pane,
            )

            kind = classify_pane(pane).kind
        except Exception:
            return False, ""
        if kind == KIND_NOT_STARTED:
            return True, kind
        if kind == KIND_IDLE_PROMPT:
            fragment = " ".join(str(text or "").lower().split())[:60]
            folded = " ".join(str(pane or "").lower().split())
            if fragment and fragment in folded:
                return True, kind
        return False, kind

    def _stop_session(self, session: str) -> bool:
        """Stop this job's own tmux session; never the shared server.

        A session whose cwd was deleted keeps a stale tmux server alive, and a
        later job started against that server inherits the dead directory. Only
        this job's session is killed, so a parallel job on the same socket is
        not disturbed. Returns True only when a session was really stopped
        (job 282: that is a freed-slot witness the refill may quote).
        """
        lane = self._windows_lane()
        if lane is not None:
            lane.stop(session)
            self._audit("session_stopped", session=session, driver="windows-session", ok=True)
            return True
        stopped = self._run(
            ("tmux", "-L", TMUX_SOCKET, "kill-session", "-t", session),
            timeout=15,
            env=self._tmux_env(),
        )
        self._audit(
            "session_stopped", session=session, ok=stopped.ok, detail=stopped.detail[:300]
        )
        return bool(stopped.ok)

    def _capture_pane(self, session: str) -> str:
        lane = self._windows_lane()
        if lane is not None:
            try:
                return str(lane.pane(session))
            except Exception:
                return ""
        captured = self._run(
            ("tmux", "-L", TMUX_SOCKET, "capture-pane", "-p", "-t", session),
            timeout=15,
            env=self._tmux_env(),
        )
        return (captured.stdout or "") if captured.ok else ""

    # -- Freebuff's ads (job 138) ---------------------------------------------

    def _send_dismiss(self, session: str, keys: tuple[str, ...]) -> bool:
        """Press the close control the ad itself named; never a guessed key."""
        lane = self._windows_lane()
        if lane is not None:
            for key in keys:
                if not lane.send_key(session, key):
                    return False
            return True
        for key in keys:
            sent = self._run(
                ("tmux", "-L", TMUX_SOCKET, "send-keys", "-t", session, key),
                timeout=15,
                env=self._tmux_env(),
            )
            if not sent.ok:
                return False
        return True

    def _reopen_freebuff(self, session: str, worktree: Path) -> str:
        """Close Freebuff and reopen it on the same conversation.

        The worktree, the job task and the prompt are untouched and the prompt
        is never re-sent: ``--continue`` resumes the session that was running,
        so the build continues where it left off. Returns a problem, or "".
        """
        self._stop_session(session)
        started = self._start_session(
            session, worktree, freebuff_ads.reuse_argv(), via="resume"
        )
        if not started.ok:
            return f"Freebuff could not be reopened after the ad: {started.detail or started.code}"
        if not self._wait_for_ready(session, worktree=worktree):
            login = self._login_screen(session)
            if login.present:
                return freebuff_login.blocked_detail(login)
            return (
                "Freebuff was reopened after the ad but showed no input prompt "
                f"within {self.ready_timeout_seconds}s; the ad is still covering "
                "the input box, so no resume can be typed"
            )
        return ""

    def _ad_action(self, session: str, worktree: Path, result, pane: str, *, phase: str) -> str:
        """Handle an ad in one pane capture.

        Returns ``""`` when there is nothing to do, ``"acted"`` when Freebuff was
        changed (so the caller waits for the next capture) or ``"ad_blocked"``
        when the bounded retries are spent and the run must report plainly.

        Job 283: an ad that persists over a usable input box sends a resume nudge
        instead of blocking, so a live session is never left idle on an ad.
        ``ad_blocked`` is only reported when the ad covers the input box.
        """
        action = self._ad_guard.observe(pane)
        if action.kind == "none":
            return ""
        if action.kind == "resume":
            # Only the supervisor nudges: at startup the real prompt has not been
            # typed yet, so a nudge would be the wrong first message.
            if phase != "supervise":
                return ""
            sent = self._send_prompt(session, AD_RESUME_PROMPT)
            self._audit(
                "ad_seen",
                job=result.job_id,
                phase=phase,
                marker=action.marker,
                placement=action.placement,
                input_usable=action.input_usable,
                evidence=action.evidence[:300],
            )
            self._audit(
                "ad_resume",
                job=result.job_id,
                phase=phase,
                attempt=action.attempt,
                sent=sent.submitted,
                cleared=sent.cleared,
                reason=sent.reason[:300],
                marker=action.marker,
                input_usable=action.input_usable,
                detail=action.detail,
            )
            self._note(
                result,
                "ad",
                action.detail
                if sent
                else f"{action.detail}; the resume prompt did not submit: {sent.reason}",
            )
            return "acted"
        self._audit(
            "ad_seen",
            job=result.job_id,
            phase=phase,
            marker=action.marker,
            placement=action.placement,
            input_usable=action.input_usable,
            evidence=action.evidence[:300],
        )
        if action.kind == "dismiss":
            sent = self._send_dismiss(session, action.keys)
            self._audit(
                "ad_dismiss",
                job=result.job_id,
                phase=phase,
                keys=list(action.keys),
                control=action.control,
                attempt=action.attempt,
                pressed=sent,
                marker=action.marker,
                input_usable=action.input_usable,
                detail=action.detail,
            )
            self._note(
                result,
                "ad",
                f"Freebuff showed an ad; pressed {action.control} to close it ({action.detail})",
            )
            return "acted"
        if action.kind == "verified":
            self._audit("ad_cleared", job=result.job_id, phase=phase, detail=action.detail)
            self._note(result, "ad", action.detail)
            return "acted"
        if action.kind == "reopen":
            problem = self._reopen_freebuff(session, worktree)
            if problem:
                # Carry the real cause into the terminal detail: the ad is still
                # covering the input, so the plain ``ad_blocked`` message is not
                # a generic fallback.
                self._ad_guard.blocked_detail = problem
                self._audit(
                    "ad_reopen_failed", job=result.job_id, phase=phase, detail=problem
                )
                self._audit(
                    "ad_blocked",
                    job=result.job_id,
                    phase=phase,
                    marker=action.marker,
                    input_usable=action.input_usable,
                    detail=problem,
                )
                self._note(result, "ad", problem)
                return "ad_blocked"
            self._audit(
                "ad_reopen",
                job=result.job_id,
                phase=phase,
                worktree=str(worktree),
                attempt=self._ad_guard.reopens,
                detail=action.detail,
            )
            self._note(
                result,
                "ad",
                "Freebuff showed an ad COS cannot close; closed and reopened it with "
                "--continue in the same worktree, so the job continues where it left "
                "off (nothing restarted)",
            )
            return "acted"
        self._audit("ad_blocked", job=result.job_id, phase=phase, detail=action.detail)
        self._note(result, "ad", action.detail)
        return "ad_blocked"

    def _pane_state(self, session: str, pane: str | None = None) -> str:
        """What the captured pane shows: a login screen, the prompt, or neither."""
        pane = self._capture_pane(session) if pane is None else pane
        return freebuff_login.pane_state(pane, READY_MARKER)

    def _login_screen(self, session: str, pane: str | None = None):
        """The login screen on the pane right now, or none; never invented."""
        pane = self._capture_pane(session) if pane is None else pane
        return freebuff_login.find_login(pane)

    def _pane_ready(self, session: str, pane: str | None = None) -> bool:
        """True once Freebuff has drawn its input prompt, never at a login screen.

        Job 184: login detection takes precedence over any prompt-shaped text on
        the same screen, so a login screen can never read as ready.
        """
        return self._pane_state(session, pane) == freebuff_login.PANE_READY

    def _wait_for_ready(
        self,
        session: str,
        timeout: int | None = None,
        empty_start_seconds: int | None = None,
        *,
        worktree: Path | None = None,
        result=None,
        allow_rotation: bool = True,
    ) -> bool:
        """Poll for Freebuff's input prompt, bounded; never raises.

        A login screen ends the wait at once (job 184): it is not a slow startup
        to sit out, it is a stop that needs the owner's browser.

        Job 222: the wait is *measured*, not assumed. Every outcome records how
        long the pane actually took, how many captures it took to see the real
        prompt marker, and the window it was given. A prompt that appears after
        the job 222 evidence's 60s window is therefore named with its measured
        latency instead of a fixed-sleep guess, and the next run resumes it in
        the same worktree rather than starting a second Dan.

        Job 279: a pane that is *empty* on every capture is a process still
        starting, not a rendered screen that failed. The live Dell launches
        polled 80.28s/80.25s into an empty pane and the same tmux command drew
        its prompt 24-35s into a manual start, so an all-empty wait gets one
        longer bounded window (``EMPTY_START_TIMEOUT_SECONDS``). The extension is
        given once, only while every capture so far was empty, and only when it
        is longer than the window already given; a short recheck that passes
        ``empty_start_seconds=0`` never extends. Startup timing is kept in the
        measurement: the first non-empty capture and the prompt-ready time.
        """
        seconds = self.ready_timeout_seconds if timeout is None else max(1, int(timeout))
        empty_limit = (
            EMPTY_START_TIMEOUT_SECONDS
            if empty_start_seconds is None
            else max(0, int(empty_start_seconds))
        )
        started = self.clock()
        deadline = started + seconds
        attempts = 0
        empty_polls = 0
        empty_window: int | None = None
        first_pane_seconds: float | None = None
        first_pane_state = freebuff_login.PANE_EMPTY
        last_state = freebuff_login.PANE_EMPTY
        while True:
            attempts += 1
            pane = self._capture_pane(session)
            if freebuff_login.pane_empty(pane):
                empty_polls += 1
                state = freebuff_login.PANE_EMPTY
            else:
                state = freebuff_login.pane_state(pane, READY_MARKER)
                if first_pane_seconds is None:
                    first_pane_seconds = round(max(0.0, self.clock() - started), 3)
                    first_pane_state = state
                    self._audit(
                        "session_pane_first",
                        session=session,
                        seconds=first_pane_seconds,
                        state=state,
                    )
            last_state = state
            # Dec 14 2026: a daily/plan limit ends the wait at once and, when
            # account profiles are configured, rotates Dan to the next open
            # account instead of stranding the slot until the reset.
            limit = freebuff_accounts.find_limit(pane)
            if limit.rotatable:
                self._ready_measurement = self._ready_wait_measurement(
                    started, attempts, seconds, False, "account_limit",
                    first_pane_seconds=first_pane_seconds,
                    first_pane_state=first_pane_state,
                    empty_polls=empty_polls,
                    empty_window_seconds=empty_window,
                    last_pane_state="account_limit",
                )
                self._audit("account_limit_seen", session=session,
                            kind=limit.kind, marker=limit.marker,
                            evidence=limit.evidence,
                            account=self._session_accounts.get(session, ""))
                if (
                    allow_rotation and worktree is not None
                    and self._rotation().enabled
                    and self._account_switches < len(self._rotation().profiles)
                ):
                    rotated, _detail = self._rotate_account(
                        session, worktree, screen=limit, result=result
                    )
                    if rotated:
                        return True
                return False
            if state == freebuff_login.PANE_LOGIN:
                # A signed-out profile rotates to the next signed-in one;
                # with no profiles configured this is job 184 unchanged.
                if (
                    allow_rotation and worktree is not None
                    and self._rotation().enabled
                    and self._account_switches < len(self._rotation().profiles)
                ):
                    rotated, _detail = self._rotate_account(
                        session, worktree,
                        login=freebuff_login.find_login(pane), result=result,
                    )
                    if rotated:
                        return True
                self._ready_measurement = self._ready_wait_measurement(
                    started,
                    attempts,
                    seconds,
                    False,
                    "login",
                    first_pane_seconds=first_pane_seconds,
                    first_pane_state=first_pane_state,
                    empty_polls=empty_polls,
                    empty_window_seconds=empty_window,
                    last_pane_state=state,
                )
                return False
            if state == freebuff_login.PANE_READY:
                self._ready_measurement = self._ready_wait_measurement(
                    started,
                    attempts,
                    seconds,
                    True,
                    "",
                    first_pane_seconds=first_pane_seconds,
                    first_pane_state=first_pane_state,
                    empty_polls=empty_polls,
                    empty_window_seconds=empty_window,
                    last_pane_state=state,
                    prompt_ready_seconds=round(max(0.0, self.clock() - started), 3),
                )
                self._audit(
                    "session_ready_wait", session=session, **self._ready_measurement
                )
                return True
            if self.clock() >= deadline:
                all_empty = empty_polls == attempts
                if all_empty and empty_window is None and empty_limit > seconds:
                    # Job 279: nothing has been drawn since the session started,
                    # so this is a slow start under load, not a failed screen.
                    empty_window = empty_limit
                    deadline = started + empty_window
                    self._audit(
                        "session_start_empty_window",
                        session=session,
                        polls=attempts,
                        empty_window_seconds=empty_window,
                    )
                    self.sleep(READY_POLL_SECONDS)
                    continue
                break
            self.sleep(READY_POLL_SECONDS)
        reason = "empty_timeout" if empty_polls == attempts else "timeout"
        self._ready_measurement = self._ready_wait_measurement(
            started,
            attempts,
            seconds,
            False,
            reason,
            first_pane_seconds=first_pane_seconds,
            first_pane_state=first_pane_state,
            empty_polls=empty_polls,
            empty_window_seconds=empty_window,
            last_pane_state=last_state,
        )
        self._audit("session_ready_wait", session=session, **self._ready_measurement)
        return False

    def _ready_wait_measurement(
        self,
        started: float,
        polls: int,
        seconds: int,
        ready: bool,
        reason: str,
        *,
        first_pane_seconds: float | None = None,
        first_pane_state: str = "",
        prompt_ready_seconds: float | None = None,
        empty_polls: int = 0,
        empty_window_seconds: int | None = None,
        last_pane_state: str = "",
    ) -> dict:
        """One measured prompt-ready wait: what was seen, and how long it took.

        Job 279: the startup timing rides with the result, so a report quotes
        the first non-empty pane and the prompt-ready moment, not only a total.
        """
        return {
            "ready": bool(ready),
            "seconds": round(max(0.0, self.clock() - started), 3),
            "polls": int(polls),
            "window_seconds": int(seconds),
            "reason": reason,
            "first_pane_seconds": first_pane_seconds,
            "first_pane_state": first_pane_state or "",
            "prompt_ready_seconds": prompt_ready_seconds if ready else None,
            "empty_polls": int(empty_polls),
            "empty_window_seconds": empty_window_seconds,
            "last_pane_state": last_pane_state or "",
        }

    def _startup_fields(self, measurement: dict | None) -> dict:
        """The first wait's startup evidence, kept across the later waits."""
        data = dict(measurement or {})
        return {key: data.get(key) for key in STARTUP_WAIT_FIELDS}

    def _startup_note(self, measurement: dict, last_state: str, *, ready: bool) -> str:
        """One sentence of startup timing for the run's steps (job 279).

        The session start is the zero point, so the sentence quotes the three
        moments the spec asks for: the session created, the first non-empty
        pane, and the prompt (drawn, or never drawn).
        """
        first = measurement.get("first_pane_seconds")
        if first is None:
            first_at = "the pane never drew anything"
        else:
            first_at = (
                f"the first non-empty pane at {first}s "
                f"({measurement.get('first_pane_state') or 'unknown'})"
            )
        if ready:
            end = (
                f"the input prompt at {measurement.get('prompt_ready_seconds')}s "
                f"after {measurement.get('polls') or '?'} capture(s)"
            )
        else:
            end = (
                "no input prompt before the wait ended, last pane state "
                f"{last_state or 'unknown'}"
            )
        extended = measurement.get("empty_window_seconds")
        window = f"; the empty-pane start window was {extended}s" if extended else ""
        return (
            f"session created at 0s, {first_at}, {end}; "
            f"{int(measurement.get('empty_polls') or 0)} empty capture(s){window}"
        )

    def _recapture_ready(self, session: str) -> bool:
        """One in-place re-capture of the same pane before it is called not ready.

        Job 276: the live false negative was a prompt that was on screen and was
        never read. The recheck below waits before it looks; this looks at once,
        with the same detector, so a pane that drew its box during the last poll
        is used instead of discarded and the session is never killed for it.
        """
        state = self._pane_state(session)
        self._ready_measurement = dict(self._ready_measurement or {})
        self._ready_measurement["recapture"] = state
        if state == freebuff_login.PANE_READY:
            self._audit("session_ready_recapture", session=session, state=state)
            return True
        self._audit("session_not_ready_recapture", session=session, state=state)
        return False

    def _recheck_ready(self, session: str, worktree: Path, result, job_id: str) -> bool:
        """Recheck the same session for its prompt before calling it not ready.

        Job 216: the 198 shape was a pane that drew its input prompt late; the
        previous run declared ``session_not_ready`` and a human resumed it by
        hand. Each recheck gets a short bounded wait, a login screen still ends
        it at once, and an ad is handled exactly as the first wait does. Nothing
        is re-sent and nothing is restarted: it is the same session and the same
        worktree.
        """
        for attempt in range(1, READY_RECHECK_LIMIT + 1):
            state = self._pane_state(session)
            if state == freebuff_login.PANE_LOGIN:
                return False
            if state == freebuff_login.PANE_READY:
                self._audit("session_ready_recheck", job=job_id, attempt=attempt)
                return True
            self._audit("session_not_ready_recheck", job=job_id, attempt=attempt)
            # Job 279: the recheck is short by design; it never gets the longer
            # empty-pane start window, so two empty rechecks stay bounded.
            if self._wait_for_ready(
                session, READY_RECHECK_SECONDS, empty_start_seconds=0,
                worktree=worktree, result=result,
            ):
                return True
            acted = self._ad_action(
                session, worktree, result, self._capture_pane(session), phase="startup"
            )
            if acted == "ad_blocked":
                return False
        return False

    def _blocked_on_login(self, result, job_id: str, session: str, screen) -> ManagerResult:
        """Job 184: report blocked-on-login plainly and stop the dispatch here.

        Nothing is typed into a login screen: no prompt, no Enter, and no login
        attempt. The report carries the blocker flag and the job record reads
        ``blocked``, which is where the Approvals tab and job 162's flag look.
        """
        detail = freebuff_login.blocked_detail(screen)
        self._note(result, "login", detail)
        self._audit(
            "blocked_on_login",
            job=job_id,
            session=session,
            marker=screen.marker,
            evidence=screen.evidence,
        )
        return self._finish(
            result,
            LOGIN_OUTCOME,
            detail,
            extra={
                "blocker": {
                    "code": LOGIN_OUTCOME,
                    "scope": "freebuff-login",
                    "reason": detail,
                    "evidence": screen.evidence,
                }
            },
        )

    def _pane_idle(self, session: str, pane: str | None = None) -> bool:
        """True when Freebuff is back at its prompt and is not working.

        The prompt placeholder is not the last line of the pane \u2014 Freebuff draws
        a footer (``/ for commands``, ``? for help``) under it. Only the drawn
        tail is read: the Windows capture carries scrollback, and a stale
        placeholder / End session / Chat footer in history read seven
        building Surface slices idle at the grace expiry (Dec 15 2026),
        re-prompting Dan mid-build. The current busy shapes (the "Add to
        the current task" box, the letter-spaced spinner) are never idle.
        """
        pane = self._capture_pane(session) if pane is None else pane
        if not pane.strip():
            return False
        lines = [line for line in pane.splitlines() if line.strip()]
        tail = "\n".join(lines[-freebuff_login.PANE_VERDICT_TAIL_LINES:])
        folded = tail.casefold()
        working = bool(freebuff_login.busy_indicator(pane)) or (
            WORKING_MARKER.casefold() in folded
            and INTERRUPT_MARKER.casefold() in folded
        )
        if working:
            return False
        if IDLE_PROMPT_MARKER.casefold() in folded:
            return True
        # Dec 15 Dell proof P3: Dan finished and committed, pane shows
        # "End session" with no idle placeholder and no working marker.
        # Neither idle nor wedge, the poll sat to the runtime deadline
        # holding the slot. End session + not working is finished-idle.
        if "end session" in folded:
            return True
        # Dec 15 2026 Mac job 724: Dan finished, pane drew an empty input
        # box and the Chat footer, no End session, no idle placeholder, no
        # working marker. Neither idle nor wedge, the poll sat to the
        # runtime deadline holding the slot. Empty box + Chat footer +
        # not working is finished-idle (welcome/not-started is named by
        # the wedge check in _poll before this verdict matters).
        if "chat:" in folded and "\u258d" in tail:
            return True
        # Simple markers stay as an additional signal for older TUI shapes.
        if not lines:
            return False
        last = lines[-1].strip()
        return last in {"\u276f", ">"} or last.startswith(IDLE_MARKERS)

    def _reap_stopped_run(self, result: ManagerResult, session: str) -> None:
        """Stop this run's own Dan and reap its group on a timeout (job 483).

        Jobs 479-482 timed out and left Dan, manager and pytest processes
        behind, holding the worktree slot and the host gate. The pane pid is
        read first, the session is stopped, and the group gets one bounded
        TERM/KILL pass whose result is audited. The slot is released by name;
        the worktree and claim are kept so the next run resumes the same work.
        """
        pgid = self._session_pgid(session)
        stopped = self._stop_session(session)
        reap = {"reaped": False, "reason": "no_pane_pid"}
        if pgid:
            reap = zombie_reap.reap_group(pgid)
        freed = self._release_slot(
            result.job_id, f"reaped:{result.outcome or 'stopped'}"
        )
        self._audit(
            "timeout_reap",
            job=result.job_id,
            session=session,
            stopped=bool(stopped),
            pgid=pgid,
            reap=reap,
            slot_freed=bool(freed),
            claim_owner=self._claim_owner,
        )
        self._note(
            result,
            "reap",
            (
                f"stopped Dan session {session} on {result.outcome} and reaped "
                f"its process group {pgid or '(none read)'}: "
                f"{'dead' if reap.get('reaped') else reap.get('reason', 'not reaped')}; "
                f"slot {'freed' if freed else 'not freed'}"
            ),
        )

    def _session_pgid(self, session: str) -> int:
        """The pane pid of this job's own session, or 0 when it cannot be read."""
        lane = self._windows_lane()
        if lane is not None:
            return 0
        shown = self._run(
            (
                "tmux",
                "-L",
                TMUX_SOCKET,
                "display-message",
                "-p",
                "-t",
                session,
                "#{pane_pid}",
            ),
            timeout=15,
            env=self._tmux_env(),
        )
        lines = (shown.stdout or "").strip().splitlines()
        if not shown.ok or not lines or not lines[0].strip().isdigit():
            return 0
        return int(lines[0].strip())

    def _record_settled_by_wedge_reap(self, job_id: str) -> bool:
        """True when Melisa's wedge reap already settled this record."""
        try:
            job = self._job_store().load(job_id)
        except Exception:
            return False
        if str(getattr(job, "state", "") or "") not in {
            "interrupted", "blocked", "failed", "cancelled",
        }:
            return False
        history = getattr(job, "history", None) or []
        for entry in history:
            text = str(entry.get("reason") or entry.get("detail") or "") \
                if isinstance(entry, dict) else str(entry)
            if "prompt_unsent" in text or "wedged" in text.lower():
                return True
        return False

    def _poll(self, result, *, worktree, session, base_sha, prompt, deadline, retries):
        """Wait for a commit, or for a confirmed idle Freebuff, within bounds.

        An idle pane is only believed once it has been idle on
        ``IDLE_CONFIRM_POLLS`` consecutive polls and the grace window that
        follows every prompt send has passed; Freebuff shows its input
        placeholder for a few seconds while it starts working.
        """
        re_prompts = 0
        iterations = 0
        idle_polls = 0
        last_idle_pane = None
        wedge_polls = 0
        wedge_enters = 0
        vanished_resumes = 0
        grace_until = self.clock() + self.idle_grace_seconds
        # Dec 14 Mac: an adopted strand already holds commits beyond the
        # base, so head != base fired "committed" on the first poll, the
        # manager verified/exited while Dan was still working, and the
        # orphaned pane freed its slot for over-dispatch. A commit is the
        # head moving from where this run started; pre-existing commits
        # verify only once Dan is confirmed idle (below).
        start_head = self._head(worktree)
        next_heartbeat = self.clock() + SLOT_HEARTBEAT_SECONDS
        budget = max(1, int((deadline - self.clock()) // self.poll_seconds)) + retries + 5
        # Dec 14 2026 Surface churn: a worktree adopted from an old-base
        # branch starts with head != base_sha before Dan has done
        # anything; reading that as "committed" verified the old head
        # against the new base and killed Dan in ~90s out_of_scope on
        # intervening batch paths. A commit is a head that moves during
        # this run, from wherever the worktree started.
        initial_head = self._head(worktree)
        while iterations < budget:
            iterations += 1
            # Keep the worktree claim provably live for the whole run; a long
            # job otherwise looks blocked to every other agent after the TTL.
            if self.clock() >= next_heartbeat:
                self._heartbeat_slot(result.job_id)
                # Job 199: the launch claim beats with the slot, so a long
                # build keeps reading live to the loop and to a manual run.
                self._heartbeat_launch_claim()
                next_heartbeat = self.clock() + SLOT_HEARTBEAT_SECONDS
            # Phase F root fix: a commit alone is not completion. Every
            # staged prompt says "commit branch early", so Dan's first
            # commit is routinely a docs/probe stub minutes into a 60-120m
            # job; returning "committed" on the first head move verified
            # that stub (689 docs-only, no probe file yet; 703/711 partial)
            # and blocked the job verify_unavailable while Dan was still
            # building. Record the commit, keep supervising, and finish
            # only on the confirmed-idle verdict below with a head beyond
            # the base (new or adopted).
            head = self._head(worktree)
            committed_head = bool(head and head != base_sha)
            if committed_head:
                result.head_sha = head
            # Job 250: a vanished Dan (its session or the whole tmux server gone)
            # is detected before any idle verdict, so the run never sleeps out its
            # whole budget on a pane that no longer exists. The resume keeps this
            # run's claim and worktree; dirty work is never touched.
            if not self._session_alive(session):
                if self._record_settled_by_wedge_reap(result.job_id):
                    # Melisa reaped this wedged pane and settled the record
                    # named; resuming would re-enter a job the loop already
                    # closed and double-dispatch against the refilled slot.
                    self._audit("prompt_unsent_reaped", job=result.job_id,
                                session=session)
                    return PROMPT_UNSENT_OUTCOME, re_prompts
                if vanished_resumes < SESSION_VANISHED_RESUME_LIMIT:
                    vanished_resumes += 1
                    if self._resume_vanished_session(
                        result, session, worktree, prompt, vanished_resumes
                    ):
                        idle_polls = 0
                        grace_until = self.clock() + self.idle_grace_seconds
                        continue
                    self.sleep(self.poll_seconds)
                    continue
                self._audit(
                    "session_vanished_exhausted",
                    job=result.job_id,
                    session=session,
                    resumes=vanished_resumes,
                    limit=SESSION_VANISHED_RESUME_LIMIT,
                    worktree=str(worktree),
                )
                return SESSION_VANISHED_OUTCOME, re_prompts
            if self.clock() >= grace_until or committed_head:
                pane = self._capture_pane(session)
                # Dec 14 2026: a limit (or expired sign-in) mid-build rotates
                # Dan to the next open account and re-sends the prompt in the
                # same worktree; dirty work is preserved untouched.
                # Only a non-working pane can be a limit/login screen; Dan's
                # own output quoting these words while building must not
                # rotate him (this job's pane quotes them).
                busy = bool(freebuff_login.busy_indicator(pane))
                # Dec 15 2026 Dell wedge backstop: a welcome-screen
                # (not_started) pane with no commit is Dan never started,
                # not Dan working. It is neither idle (placeholder gone,
                # prompt in the box) nor busy, so the old poll sat on it
                # to the runtime deadline. Try Enter (the prompt may
                # already sit in the box), then end named and reap.
                if not busy and not committed_head:
                    try:
                        from curator_team.takeover_ack import (
                            KIND_NOT_STARTED,
                            classify_pane,
                        )

                        _kind = classify_pane(pane).kind
                    except Exception:
                        _kind = ""
                    if _kind == KIND_NOT_STARTED:
                        wedge_polls += 1
                        if wedge_polls >= WEDGE_CONFIRM_POLLS:
                            self._audit(
                                "prompt_unsent_wedge", job=result.job_id,
                                session=session, polls=wedge_polls,
                                enter_attempts=wedge_enters)
                            return PROMPT_UNSENT_OUTCOME, re_prompts
                        if wedge_polls in (2, 4) and wedge_enters < WEDGE_ENTER_ATTEMPTS:
                            wedge_enters += 1
                            self._send_dismiss(session, ("Enter",))
                            self._audit(
                                "prompt_unsent_enter", job=result.job_id,
                                session=session, attempt=wedge_enters,
                                polls=wedge_polls)
                        self.sleep(self.poll_seconds)
                        continue
                    wedge_polls = 0
                limit = freebuff_accounts.LimitScreen() if busy else freebuff_accounts.find_limit(pane)
                login_screen = freebuff_login.LoginScreen() if busy else freebuff_login.find_login(pane)
                if limit.network_cap:
                    self._last_limit_detail = (
                        f"Freebuff network cap ({limit.evidence}); rotating "
                        "accounts cannot fix an IP cap, so Dan stops named "
                        "instead of burning the other accounts"
                    )
                    self._audit("account_network_cap", session=session,
                                evidence=limit.evidence)
                    return "account_limit", re_prompts
                if limit.rotatable or login_screen.present:
                    if (
                        self._rotation().enabled
                        and self._account_switches < len(self._rotation().profiles)
                    ):
                        rotated, _detail = self._rotate_account(
                            session, worktree,
                            screen=limit if limit.rotatable else None,
                            login=login_screen if login_screen.present else None,
                            result=result,
                            prompt=prompt + " Continue from the work already "
                            "in this worktree; do not restart finished steps.",
                        )
                        if rotated:
                            idle_polls = 0
                            grace_until = self.clock() + self.idle_grace_seconds
                            continue
                    if limit.rotatable and not self._last_limit_detail:
                        self._last_limit_detail = (
                            f"Freebuff {limit.kind} limit ({limit.evidence}) "
                            "and no open account profile to rotate to"
                        )
                    return "account_limit", re_prompts
                acted = self._ad_action(session, worktree, result, pane, phase="supervise")
                if acted == "ad_blocked":
                    return "ad_blocked", re_prompts
                if acted:
                    # Closing an ad changes the pane, so let it settle before an
                    # idle verdict; the ad itself never counts as idle.
                    grace_until = self.clock() + self.idle_grace_seconds
                    self.sleep(self.poll_seconds)
                    continue
                if self._pane_idle(session, pane=pane):
                    # An idle-looking pane that keeps changing is Dan
                    # working without the working/interrupt markers
                    # (Dec 15 Dell ledger slices), not Dan finished:
                    # only an unchanged pane counts toward confirmation.
                    if pane == last_idle_pane:
                        idle_polls += 1
                    else:
                        idle_polls = 1
                        last_idle_pane = pane
                else:
                    idle_polls = 0
                    last_idle_pane = None
                if idle_polls >= IDLE_CONFIRM_POLLS:
                    if committed_head:
                        # Dan settled idle with commits beyond the base
                        # (his own early+final commits, or adopted work):
                        # only now is the job done building.
                        result.head_sha = self._head(worktree) or head
                        return "committed", re_prompts
                    if re_prompts < retries:
                        re_prompts += 1
                        idle_polls = 0
                        self._audit("reprompt", job=result.job_id, attempt=re_prompts)
                        reprompt = self._send_prompt(
                            session,
                            prompt
                            + " You have not committed yet: finish the task and commit on this branch.",
                        )
                        if not reprompt:
                            # Job 249: a re-prompt that did not submit is
                            # recorded with its reason; the poll still runs to
                            # its own outcome and the record says both.
                            self._audit(
                                "reprompt_failed",
                                job=result.job_id,
                                attempt=re_prompts,
                                reason=reprompt.reason,
                                cleared=reprompt.cleared,
                            )
                        # The re-prompt gets its own grace window for the same
                        # reason the first one did.
                        grace_until = self.clock() + self.idle_grace_seconds
                        continue
                    return "idle_without_commit", re_prompts
            if self.clock() >= deadline:
                return "timeout", re_prompts
            self.sleep(self.poll_seconds)
        return "timeout", re_prompts

    def _resume_vanished_session(
        self, result, session: str, worktree: Path, prompt: str, attempt: int
    ) -> bool:
        """Job 250: re-enter a vanished Dan's own worktree and re-send the prompt.

        The session and even the tmux server can disappear mid-build (the 247
        session vanished three times). This run still holds the launch claim, so
        the restart is not a second launcher and cannot double Dan. The worktree
        is never rebased, reset or cleaned: uncommitted work stays exactly as Dan
        left it. Every step is bounded and audited; a failed re-entry is retried
        only up to ``SESSION_VANISHED_RESUME_LIMIT`` and then named.
        """
        dirty = self._strand_worktree_dirty(worktree)
        self._audit(
            "session_vanished",
            job=result.job_id,
            session=session,
            worktree=str(worktree),
            attempt=attempt,
            limit=SESSION_VANISHED_RESUME_LIMIT,
            dirty=dirty,
            claim_owner=self._claim_owner,
        )
        self._note(
            result,
            "resume",
            f"Dan's session {session} vanished mid-build; re-entering the same "
            f"worktree {worktree} and re-sending the prompt "
            f"(resume {attempt}/{SESSION_VANISHED_RESUME_LIMIT}); "
            + (
                "the uncommitted work is preserved untouched"
                if dirty
                else "the worktree is clean"
            ),
        )
        started = self._start_session(session, worktree, via="resume")
        if not started.ok:
            self._audit(
                "session_resume_failed",
                job=result.job_id,
                session=session,
                attempt=attempt,
                detail=(started.detail or str(started.code))[:600],
            )
            return False
        if not self._wait_for_ready(session, worktree=worktree, result=result):
            login = self._login_screen(session)
            self._audit(
                "session_resume_not_ready",
                job=result.job_id,
                session=session,
                attempt=attempt,
                dirty=dirty,
                login=login.present,
                marker=login.marker,
            )
            return False
        if not self._send_prompt(session, prompt):
            self._audit(
                "session_resume_prompt_failed",
                job=result.job_id,
                session=session,
                attempt=attempt,
                worktree=str(worktree),
            )
            return False
        self._audit(
            "session_resumed",
            job=result.job_id,
            session=session,
            attempt=attempt,
            worktree=str(worktree),
            dirty=dirty,
            claim_owner=self._claim_owner,
        )
        return True

    # -- verification --------------------------------------------------------

    def _verify(self, result: ManagerResult, worktree: Path, spec: dict):
        head = result.head_sha or ""
        if not head:
            return "no_commit", "the job branch has no new commit"
        # Adopted strand: scope is what Dan changed this run, from the
        # adopted head; the branch's older bundle commits were approved
        # under their own tasks and re-litigating them as out_of_scope
        # stranded every fold-prep successor (Dec 14 Mac).
        adopted = result.strand_adopted_head or ""
        if adopted and head == adopted:
            # Job 682: a re-offered strand at its adopted head has no new
            # commit this run. Compare its commits against the spec base
            # (three-dot merge-base with the batch), never head against
            # itself, so real unlanded work is not mislabeled empty_diff.
            diff_base = spec["base_sha"]
        else:
            diff_base = adopted or spec["base_sha"]
        changed = self._changed_paths(worktree, diff_base, head)
        result.changed_paths = changed
        allowed = spec.get("allowed_paths") or []
        outside = [path for path in changed if not path_in_scope(path, allowed)]
        if outside:
            return "out_of_scope", (
                "the job changed path(s) outside the approved scope: " + ", ".join(outside[:8])
            )
        if not changed:
            return "empty_diff", "the job branch has no changes against the batch head"
        dirty = self._run(("git", "status", "--porcelain"), cwd=worktree, timeout=60)
        if not dirty.ok:
            return "verify_failed", f"git status failed in the job worktree: {dirty.detail}"
        if (dirty.stdout or "").strip():
            return "dirty_worktree", "the job worktree still has uncommitted changes"
        return self._run_suite(result, worktree, phase="verify", spec=spec)

    def _dirty_idle_handoff(self, result, worktree: Path, spec: dict) -> dict | None:
        """Job 298: name an idle session's finished, uncommitted work for commit.

        Dec 11 2026: Dan finished jobs 291/292/293 but could not commit them
        (macOS TCC denied ``.git``), every run read ``idle_without_commit``, and
        the manager hand-committed them afterwards. This turns that moment into
        one named handoff — branch, file list and the focused test result — so
        the commit is a recorded step rather than a rescue.

        Returns ``None`` when nothing is uncommitted, because a clean idle
        session has nothing to hand off and keeps its usual outcome.
        """
        status = self._run(("git", "status", "--porcelain"), cwd=worktree, timeout=60)
        if not status.ok:
            self._audit(
                "manager_commit_handoff_skipped",
                job=result.job_id,
                detail=(status.detail or "git status failed")[:300],
            )
            return None
        files = [
            (line[3:] if len(line) > 3 else line).strip()
            for line in (status.stdout or "").splitlines()
            if line.strip()
        ]
        files = [path for path in files if path]
        if not files:
            return None
        # The dirty paths are this work's changed paths, so the focused check
        # covers the work that is about to be committed.
        result.changed_paths = tuple(files)
        check: dict = {
            "ok": None,
            "label": "",
            "detail": "no focused check ran before the idle stop",
        }
        try:
            problem = self._run_suite(result, worktree, phase="verify", spec=spec)
        except Exception as exc:  # a handoff record must survive a broken suite
            problem = ("verify_failed", f"the focused check could not run: {type(exc).__name__}: {exc}")
        if problem is None:
            check = {"ok": True, "label": "focused", "tests": result.test_count}
        elif isinstance(problem, tuple) and problem[0] == VERIFY_UNAVAILABLE_OUTCOME:
            check = {"ok": None, "label": str(problem[0]), "detail": str(problem[1])[:600]}
        elif isinstance(problem, tuple):
            check = {"ok": False, "label": str(problem[0]), "detail": str(problem[1])[:600]}
        record = manager_commit_record(
            task_id=result.task_id,
            job_id=result.job_id,
            branch=str(spec.get("branch") or result.branch or ""),
            worktree=str(worktree),
            files=files,
            focused_check=check,
            reason="the session returned to its prompt without committing",
        )
        self._audit(
            "manager_commit_handoff",
            job=result.job_id,
            branch=record["branch"],
            files=record["files"][:20],
            file_count=record["file_count"],
            focused_check=check,
        )
        try:
            path = ManagerCommitHandoffStore(
                Path(self.settings.data_dir) / "manager-commit"
            ).save(record)
            record["record_path"] = str(path)
        except (OSError, ValueError) as exc:
            self._audit("manager_commit_handoff_unsaved", job=result.job_id, detail=str(exc)[:300])
        return record

    def _suite_runner(
        self, worktree: Path, env: dict[str, str] | None = None
    ) -> tuple[str, str, str]:
        """(runner, detail, python) probed by import, with fallback.

        Dec 16 2026 Mac: 13 settles verify_unavailable because both
        import probes failed on the preferred venv interpreter and the
        probe detail was discarded, although other interpreters on the
        host import pytest/unittest fine. A failed probe on one
        interpreter now falls through to the next candidate (this
        process's interpreter, Homebrew python3, PATH python3) and the
        unavailable detail names each probe's code and tail.
        """
        env = self._suite_env() if env is None else env
        candidates: list[str] = []
        for candidate in (self.python, sys.executable,
                          f"{HOMEBREW_BIN}/python3",
                          shutil.which("python3") or ""):
            if candidate and candidate not in candidates:
                candidates.append(str(candidate))
        fallback: tuple[str, str] | None = None
        failures: list[str] = []
        for python in candidates:
            for name in SUITE_RUNNERS:
                probe = self._run(
                    (python, "-c", f"import {name}"),
                    cwd=worktree,
                    timeout=60,
                    env=env,
                )
                if probe.ok:
                    if name == "pytest":
                        return name, "", python
                    if fallback is None:
                        fallback = (name, python)
                    break
                tail = " ".join(
                    str(probe.stderr or probe.stdout
                        or probe.detail or "").split())[-120:]
                failures.append(
                    f"{Path(python).name} import {name} "
                    f"code={probe.code} {tail}".strip())
        if fallback is not None:
            return fallback[0], "", fallback[1]
        return "", (
            "neither pytest nor unittest is importable by any "
            f"candidate interpreter ({'; '.join(failures)}); "
            "the suite was never run"
        ), self.python

    def _run_suite(
        self,
        result: ManagerResult,
        worktree: Path,
        *,
        phase: str = "verify",
        spec: dict | None = None,
    ) -> tuple[str, str] | None:
        """Job 697 tiered verify gate: deterministic, no LLM pass/fail.

        Tier A runs only the affected-set tests (touched modules + importers,
        computed from the diff and recorded in evidence) under one <=600s host
        budget; a timeout fails and names the hanging test. Tier B maps changed
        web/native product files to their named harness or stops as
        ``verify_unavailable`` with the cause. Tier C (full suite) never runs or
        blocks here: it is requested only for a limbo/low-load window and its
        result is recorded against the head. Known-red baseline entries are
        reported and do not block; new red and expired entries fail. Every
        acceptance line must map to a verified probe/assertion.

        Job 193: pytest when it imports, unittest discover when it does not,
        and a named ``verify_unavailable`` stop when neither does.
        """
        job_id = result.job_id
        changed = list(result.changed_paths or ())
        timeout = min(FOCUSED_SUITE_TIMEOUT_SECONDS, tiered_verify.TIER_A_BUDGET_SECONDS)
        env = self._suite_env(job_id)
        runner, unavailable, verify_python = self._suite_runner(
            worktree, env)
        if runner:
            # Harnesses and focused argv below must use the interpreter
            # that actually probed importable, not a broken preferred one.
            self.python = verify_python
        affected = tiered_verify.affected_set(changed, spec, worktree)
        product = tiered_verify.product_harnesses(changed, python=self.python)
        focused_files: tuple[str, ...] = tuple(affected.get("test_files") or ())
        evidence = {
            "tier_a": {
                "gate": "blocking",
                "budget_seconds": timeout,
                "changed_paths": changed,
                "touched_modules": affected.get("touched_modules", []),
                "importers": affected.get("importers", []),
                "test_files": list(focused_files),
                "missing": affected.get("missing", []),
                "truncated": bool(affected.get("truncated")),
                "reason": affected.get("reason", ""),
            },
            "tier_b": {
                "gate": "blocking",
                "selected": [
                    {"path": item["path"], "harness": item["harness"], "argv": list(item["argv"])}
                    for item in product.get("selected", [])
                ],
                "unavailable": list(product.get("unavailable", [])),
            },
            "tier_c": {"blocks_fold": False, "window": "limbo", "requested": True},
            "known_red_baseline": {"source": "", "entries": 0},
            "acceptance": [],
        }
        result.tiered_verify = evidence
        self._audit(
            "tiered_verify",
            job=job_id,
            phase=phase,
            tier_a=evidence["tier_a"],
            tier_b=evidence["tier_b"],
            tier_c=evidence["tier_c"],
        )
        self._audit(
            "verify_scope",
            job=job_id,
            phase=phase,
            changed=changed,
            files=list(focused_files),
            candidates=list(focused_files),
            missing=list(affected.get("missing", [])),
            truncated=bool(affected.get("truncated")),
            full_suite=False,
            reason=affected.get("reason", ""),
            tier=tiered_verify.TIER_A,
            touched_modules=list(affected.get("touched_modules", [])),
            importers=list(affected.get("importers", [])),
        )
        if product.get("unavailable"):
            cause = "; ".join(item["cause"] for item in product["unavailable"])
            result.test_count = None
            evidence["outcome"] = VERIFY_UNAVAILABLE_OUTCOME
            evidence["detail"] = cause
            self._audit(
                "suite",
                job=job_id,
                phase=phase,
                ok=False,
                runner="",
                available=False,
                files=[],
                argv=[],
                timeout=timeout,
                full_suite=False,
                reason="product_harness_unavailable",
                detail=cause[:600],
            )
            return (
                VERIFY_UNAVAILABLE_OUTCOME,
                (
                    f"{cause}; verify ran nothing for those files and no pass "
                    "is claimed"
                ),
            )
        if not runner:
            result.test_count = None
            evidence["outcome"] = VERIFY_UNAVAILABLE_OUTCOME
            evidence["detail"] = unavailable
            self._audit(
                "suite",
                job=job_id,
                phase=phase,
                ok=False,
                runner="",
                available=False,
                files=[],
                argv=[],
                timeout=timeout,
                full_suite=False,
                tail=unavailable[:600],
            )
            return (
                VERIFY_UNAVAILABLE_OUTCOME,
                f"{unavailable}; nothing was verified and no test failure is claimed",
            )
        selected_harnesses = list(product.get("selected") or ())
        if not focused_files and not selected_harnesses:
            result.test_count = None
            evidence["outcome"] = VERIFY_UNAVAILABLE_OUTCOME
            evidence["detail"] = affected.get("reason", "")
            self._audit(
                "suite",
                job=job_id,
                phase=phase,
                ok=False,
                runner=runner,
                available=True,
                files=[],
                argv=[],
                timeout=timeout,
                full_suite=False,
                reason="no_focused_test_files",
                detail=affected.get("reason", "")[:600],
            )
            return (
                VERIFY_UNAVAILABLE_OUTCOME,
                (
                    "no focused test file covers this job's changed paths or "
                    "is named by its spec ("
                    f"{affected.get('reason') or 'no match'}), so verify ran no "
                    "tests; the full suite is never run at verify, and no test "
                    "failure is claimed"
                ),
            )
        runs: list[tuple[tuple[str, ...], int]] = []
        if focused_files:
            if runner == "pytest":
                runs.append(
                    (verify_scope.focused_pytest_argv(self.python, focused_files), timeout)
                )
            else:
                runs.extend(
                    (verify_scope.focused_unittest_argv(self.python, name), timeout)
                    for name in focused_files
                )
        for harness in selected_harnesses:
            runs.append((tuple(harness["argv"]), timeout))
        # Job 294: a focused verify is exempt by name and takes no lock. The
        # full suite is no longer run in the fold path at all (job 697).
        gate = HostGate(Path(self.settings.data_dir) / "gate")
        # Focused verify is exempt by name (gate_lock's own rule): only a
        # full suite (after_rebase) serializes. Dec 14 2026 Dell: focused
        # verifies queued behind 24 dead gate tickets, waited 1800s and
        # failed without running a test, wedging finish->clear->refill.
        ticket = gate.acquire(
            job=result.job_id,
            owner=f"manager:{os.getpid()}",
            kind="gate",
            focused=True,
            wait_seconds=SUITE_GATE_WAIT_SECONDS,
        )
        if ticket.exempt:
            self._audit(
                "suite_gate_exempt",
                job=result.job_id,
                phase=phase,
                gate=ticket.name,
                owner=ticket.owner,
                detail=ticket.detail,
            )
        elif not ticket.held:
            self._audit(
                "suite_gate_busy",
                job=result.job_id,
                phase=phase,
                state=ticket.state,
                position=ticket.position,
                detail=ticket.detail[:600],
            )
            return (
                "verify_failed",
                (
                    "the host full-suite gate is held by another run, so this "
                    f"suite never started: {ticket.detail}"
                ),
            )
        if ticket.held:
            self._audit(
                "suite_gate_held",
                job=result.job_id,
                phase=phase,
                gate=ticket.name,
                owner=ticket.owner,
                started_at=ticket.started_at,
            )
        outputs: list[str] = []
        ok = True
        code = 0
        timed_out = False
        # Job 697: one total host budget for Tier A + Tier B, not one per
        # harness. Each run gets only what is left; an exhausted budget is
        # a timeout that names the hanging test.
        budget_started = time.monotonic()
        budget_deadline = budget_started + timeout
        try:
            for run_argv, run_timeout in runs:
                remaining = int(budget_deadline - time.monotonic())
                if remaining <= 0:
                    hanging = tiered_verify.hanging_test_name(
                        "\n".join(outputs), focused_files or [item["path"] for item in selected_harnesses]
                    )
                    evidence["hanging_test"] = hanging
                    evidence["outcome"] = "tests_failed"
                    return (
                        "tests_failed",
                        (
                            f"the Tier A/B budget of {timeout}s was exhausted; "
                            f"hanging test: {hanging}"
                        ),
                    )
                effective_timeout = max(1, min(int(run_timeout), remaining))
                suite = self._run(run_argv, cwd=worktree, timeout=effective_timeout, env=env)
                self._audit(
                    "suite_run",
                    job=job_id,
                    phase=phase,
                    argv=list(run_argv),
                    files=list(focused_files),
                    timeout=effective_timeout,
                    budget_seconds=timeout,
                    full_suite=False,
                    ok=suite.ok,
                    code=suite.code,
                    timed_out=bool(getattr(suite, "timed_out", False)),
                )
                outputs.append((suite.stdout or "") + "\n" + (suite.stderr or ""))
                timed_out = timed_out or bool(getattr(suite, "timed_out", False))
                if not suite.ok:
                    ok = False
                    code = suite.code
                    break
        finally:
            if ticket.held:
                gate.release(ticket.token)
        output = "\n".join(outputs)
        if ok and not timed_out:
            self._cleanup_suite_tmp(job_id)
        if runner == "pytest":
            collected = count_passed_tests(output)
            result.test_count = collected
        else:
            collected = count_unittest_tests(output)
            result.test_count = count_unittest_passed(output)
        baseline = tiered_verify.load_known_red_baseline(worktree)
        failures = [] if (ok and not timed_out) else tiered_verify.parse_pytest_failures(
            output, focused_files
        )
        classification = tiered_verify.classify_failures(
            failures, baseline.get("entries") or ()
        )
        evidence["known_red_baseline"] = {
            "source": baseline.get("source", ""),
            "error": baseline.get("error", ""),
            "entries": len(baseline.get("entries") or ()),
            "new": classification.get("new", []),
            "expired": classification.get("expired", []),
            "baseline_red": classification.get("baseline_red", []),
            "reported": classification.get("reported", []),
            "ok": bool(classification.get("ok")),
            "summary": classification.get("summary", ""),
        }
        baseline_only_red = (
            not ok
            and not timed_out
            and bool(classification.get("baseline_red"))
            and bool(classification.get("ok"))
        )
        if baseline_only_red:
            # Known-red baseline entries are reported and do not block.
            self._audit(
                "baseline_red_reported",
                job=job_id,
                phase=phase,
                reported=classification.get("reported", []),
                summary=classification.get("summary", ""),
            )
            self._note(
                result,
                "baseline_red",
                (
                    "known-red baseline failures reported, not blocking: "
                    + ", ".join(
                        str(item.get("test") or item.get("module") or "")
                        for item in classification.get("baseline_red", [])[:8]
                    )
                ),
            )
            ok = True
            code = 0
        self._audit(
            "suite",
            job=job_id,
            phase=phase,
            ok=ok,
            runner=runner,
            count=result.test_count,
            collected=collected,
            code=code,
            files=list(focused_files),
            argv=[list(item) for item, _seconds in runs],
            timeout=runs[0][1] if runs else timeout,
            full_suite=False,
            timed_out=timed_out,
            baseline_red=len(classification.get("baseline_red", [])),
            new_red=len(classification.get("new", [])),
            expired_baseline=len(classification.get("expired", [])),
            tail=output.strip()[-600:],
        )
        label = "pytest" if runner == "pytest" else "unittest discover (pytest not importable)"
        scope_label = (
            f"affected-set suite ({len(focused_files)} file(s))"
            if focused_files
            else f"product harness ({len(selected_harnesses)})"
        )
        if not ok:
            tail = output.strip()[-300:]
            if timed_out:
                hanging = tiered_verify.hanging_test_name(
                    output, focused_files or [item["path"] for item in selected_harnesses]
                )
                evidence["outcome"] = "tests_failed"
                evidence["hanging_test"] = hanging
                return (
                    "tests_failed",
                    (
                        f"the {scope_label} timed out after its hard bound "
                        f"({label}, {timeout}s); hanging test: {hanging}; "
                        f"nothing is claimed as passing: {tail}"
                    ),
                )
            detail = (
                f"the {scope_label} did not pass ({label}, exit {code}); "
                f"{classification.get('summary', '')}"
            )
            if classification.get("expired"):
                detail += "; expired baseline: " + ", ".join(
                    str(item.get("test") or item.get("module"))
                    for item in classification["expired"][:6]
                )
            if classification.get("new"):
                detail += "; new red: " + ", ".join(
                    str(item.get("test") or item.get("module"))
                    for item in classification["new"][:6]
                )
            detail += f": {tail}"
            evidence["outcome"] = "tests_failed"
            evidence["detail"] = detail
            return ("tests_failed", detail)
        if not collected and not baseline_only_red and not selected_harnesses:
            return (
                "tests_failed",
                (
                    f"the suite collected no tests ({label}); "
                    "an empty run is a failure, never a pass"
                ),
            )
        acceptance_lines = list((spec or {}).get("acceptance") or ())
        mapping = tiered_verify.acceptance_mapping(
            acceptance_lines,
            changed_paths=changed,
            test_files=focused_files,
            checks=[{"label": "tier-a", "ok": True}, {"label": "tier-b", "ok": bool(selected_harnesses)}],
            worktree=worktree,
        )
        evidence["acceptance"] = mapping
        unverified = tiered_verify.unverified_acceptance(acceptance_lines, mapping)
        self._audit(
            "acceptance_map",
            job=job_id,
            phase=phase,
            verified=len(mapping) - len(unverified),
            unverified=unverified,
        )
        if unverified:
            result.test_count = None
            evidence["outcome"] = VERIFY_UNAVAILABLE_OUTCOME
            evidence["detail"] = "; ".join(
                f"{item['line']}: {item['problem']}" for item in unverified
            )
            return (
                VERIFY_UNAVAILABLE_OUTCOME,
                (
                    "an acceptance line is unverified and unchecked acceptance "
                    "cannot pass: "
                    + "; ".join(f"{item['line']} ({item['problem']})" for item in unverified)
                ),
            )
        evidence["outcome"] = "passed" if not baseline_only_red else "baseline_red"
        self._note(
            result,
            "tiered_verify",
            (
                f"tier A affected set {len(focused_files)} file(s), "
                f"{len(affected.get('importers', []))} importer(s); "
                f"tier B harnesses {len(selected_harnesses)}; "
                f"baseline red reported {len(classification.get('baseline_red', []))}"
            ),
        )
        return None

    def _retry_flaky_verify(
        self,
        result: ManagerResult,
        worktree: Path,
        spec: dict,
        job_id: str,
        problem: tuple[str, str],
    ) -> tuple[str, str] | None:
        """Retry one named tmp-cleanup flake once, quoting both runs (job 232).

        The retry happens in the same worktree with the launch claim held, so it
        cannot mint a second job or lose the clean commit. Only the named
        flake class is retried; a real failure is returned untouched. A retry
        that fails again is ``tests_failed`` with both runs quoted, never a
        pass and never another attempt.
        """
        outcome, detail = problem
        flake = verify_flake_reason(detail)
        if outcome != "tests_failed" or not flake:
            return problem
        first = detail
        self._audit(
            "verify_flake",
            job=job_id,
            pattern=flake,
            attempt=1,
            retry_limit=VERIFY_FLAKE_RETRY_LIMIT,
            detail=first[:600],
        )
        self._note(
            result,
            "verify_flake",
            (
                f"the verify named the known tmp cleanup flake ({flake}); "
                f"retrying verify once in the same worktree, claim held: "
                f"{first[-300:]}"
            ),
        )
        retried = self._verify(result, worktree, spec)
        if retried is None:
            self._audit(
                "verify_flake_cleared",
                job=job_id,
                pattern=flake,
                attempt=2,
                count=result.test_count,
                first=first[:600],
            )
            self._note(
                result,
                "verify_retry",
                (
                    f"the retried verify passed with {result.test_count} tests; "
                    f"the first run is quoted: {first[-300:]}"
                ),
            )
            return None
        outcome, detail = retried
        self._audit(
            "verify_flake_persisted",
            job=job_id,
            pattern=flake,
            second_pattern=verify_flake_reason(detail),
            attempt=2,
            first=first[:600],
            second=detail[:600],
        )
        return (
            outcome,
            (
                f"the verify's tmp cleanup flake ({flake}) was retried once in "
                f"the same worktree and failed again; first run: {first[-300:]} "
                f"| second run: {detail[-300:]}"
            ),
        )

    def _changed_paths(self, worktree: Path, base_sha: str, head_sha: str) -> tuple[str, ...]:
        # Three-dot: scope is what this branch changed since it diverged
        # from the batch, not the two-dot divergence (batch-side commits
        # since the branch point read as the job's out-of-scope changes,
        # Dec 14 Mac adopted strands).
        listed = self._run(
            ("git", "diff", "--name-only", "--relative", f"{base_sha}...{head_sha}"),
            cwd=worktree,
            timeout=120,
        )
        if not listed.ok:
            return ()
        return tuple(
            sorted({line.strip() for line in listed.stdout.splitlines() if line.strip()})
        )

    def _head(self, worktree: Path) -> str:
        done = self._run(("git", "rev-parse", "HEAD"), cwd=worktree, timeout=60)
        return done.stdout.strip() if done.ok else ""

    def _batch_head(self, worktree: Path) -> str:
        done = self._run(
            ("git", "rev-parse", "--verify", f"{self.batch_branch}^{{commit}}"),
            cwd=worktree,
            timeout=60,
        )
        return done.stdout.strip() if done.ok else ""

    # -- fold ----------------------------------------------------------------

    def _fold(self, result: ManagerResult, batch_worktree: Path) -> ManagerResult:
        """Fold the verified job branch onto the live origin batch, bounded.

        Job 225: the batch moves while a job is verified and rebased (211 folded
        during 222's verify, 219 folded during 223's gate), so a fold that
        trusts the local batch ref pushes a tip that is already stale. Each
        attempt re-fetches origin, replays the job branch onto the origin head it
        just read, re-runs the gate, and pushes only that gated SHA with a lease
        expecting exactly the fetched origin head. A rejected lease is a retry
        signal, never a force. When the bounded attempts are spent the run
        reports ``push_failed`` quoting both heads and keeps the branch and its
        worktree.
        """
        if self._protected(self.batch_branch):
            return self._finish(
                result, "protected_branch", f"refusing to fold into '{self.batch_branch}'"
            )
        # Job 284: a fold says whether it can refill **before** it starts. A
        # hand-built manager (a direct fold script) that never wired a launcher
        # used to fold silently and hand the next claim back afterwards; the
        # Dell's job 284 fold is that wound. The audit, the result step and the
        # folded report now name the missing wiring up front.
        wiring = self._refill_wiring()
        self._audit(
            "fold_refill_wiring",
            job=result.job_id,
            launcher_wired=wiring["wired"],
            host=wiring["host"],
            launcher=wiring["launcher"],
            reason=wiring["reason"],
        )
        result.steps.append(
            {
                "step": "refill_wiring",
                "detail": wiring["reason"],
                "launcher_wired": wiring["wired"],
            }
        )
        limit = self.fold_attempt_limit
        detail = "the batch moved under every fold attempt"
        for attempt in range(1, limit + 1):
            if attempt > 1:
                pause = min(
                    self.fold_backoff_seconds * (2 ** (attempt - 2)),
                    FOLD_BACKOFF_MAX_SECONDS,
                )
                if pause > 0:
                    self.sleep(pause)
                self._audit("fold_retry", job=result.job_id, attempt=attempt, pause=pause)
            outcome, detail, retryable = self._fold_attempt(
                result, batch_worktree, attempt
            )
            if outcome is None:
                return self._folded(result, batch_worktree)
            self._note(result, "fold_attempt", f"attempt {attempt}: {detail}")
            if not retryable:
                return self._finish(result, outcome, detail)
        self._audit("fold_exhausted", job=result.job_id, attempts=limit, detail=detail)
        return self._finish(
            result,
            "push_failed",
            (
                f"the fold did not land inside {limit} bounded attempts: {detail}. "
                f"{result.branch} is saved and its worktree is kept; origin "
                f"{self.batch_branch} was left at the head it held"
            ),
        )

    def _fold_attempt(
        self, result: ManagerResult, batch_worktree: Path, attempt: int
    ) -> tuple[str | None, str, bool]:
        """One bounded fold attempt: fetch, replay, gate, lease-push, verify.

        Returns ``(None, "", False)`` once origin is read back holding the gated
        SHA, an ``(outcome, detail)`` that is final (a conflict, a rewritten
        batch), or a retryable ``(outcome, detail)`` when the batch moved again.
        """
        fetched = self._run(
            self._fetch_batch_argv(),
            cwd=batch_worktree,
            timeout=FOLD_FETCH_TIMEOUT_SECONDS,
        )
        if not fetched.ok:
            return (
                "push_failed",
                f"git fetch origin {self.batch_branch} failed: {fetched.detail}",
                True,
            )
        origin_head = self._origin_head(batch_worktree)
        self._audit("fold_fetched", job=result.job_id, attempt=attempt, origin=origin_head)
        if not origin_head:
            return (
                "fold_failed",
                f"origin has no {self.batch_branch} tip to fold onto; nothing was pushed",
                False,
            )
        # Dec 14 2026 Mac churn root: local batch ahead of origin (731a092/
        # b28e7f7 pushed only to a backup branch) is NOT a rewritten batch.
        # Every job based on the local head fold_failed forever, Dan was
        # re-offered the same strand and committed again (attempts 29-37).
        # Origin ancestor of base = fast-forward fold: the gated head
        # contains origin, so the lease push advances origin through the
        # local batch commits. Refuse only a truly diverged batch.
        if not self._is_ancestor(batch_worktree, result.base_sha, origin_head) \
                and not self._is_ancestor(batch_worktree, origin_head, result.base_sha):
            return (
                "fold_failed",
                (
                    f"{self.batch_branch} no longer contains {result.base_sha[:12]}; "
                    f"refusing to fold onto a rewritten batch at {origin_head[:12]} "
                    "and nothing was pushed"
                ),
                False,
            )
        worktree = self._run_worktree(result)
        if not result.job_id or not worktree.is_dir():
            return (
                "rebase_blocked",
                (
                    f"the batch is at {origin_head[:12]}, but the job worktree "
                    f"{worktree} for {result.job_id or 'the job'} is gone; "
                    f"{result.branch} was not rebased and nothing was pushed"
                ),
                False,
            )
        gated = self._head(worktree)
        if not gated:
            return (
                "rebase_failed",
                f"the job worktree {worktree} has no head commit; nothing was pushed",
                False,
            )
        if not self._is_ancestor(worktree, origin_head, gated):
            problem = self._rebase_onto_origin(result, worktree, origin_head)
            if problem is not None:
                outcome, detail = problem
                return (outcome, detail, False)
            gated = self._head(worktree)
            if not gated:
                return (
                    "rebase_failed",
                    (
                        f"the rebase onto {origin_head[:12]} left no head commit; "
                        "nothing was pushed"
                    ),
                    False,
                )
        # Never the local batch ref: the refspec source is the exact gated
        # commit and the lease expects the origin head this attempt fetched.
        pushed = self._run(
            self._lease_push_argv(gated, origin_head),
            cwd=batch_worktree,
            timeout=FOLD_PUSH_TIMEOUT_SECONDS,
        )
        self._audit(
            "lease_push",
            job=result.job_id,
            attempt=attempt,
            gated=gated,
            expect=origin_head,
            ok=pushed.ok,
            detail="" if pushed.ok else pushed.detail,
        )
        if not pushed.ok:
            return (
                "push_failed",
                (
                    f"the lease push of the gated head {gated[:12]} expecting origin "
                    f"{origin_head[:12]} was rejected: {pushed.detail}"
                ),
                True,
            )
        # The push result is not the proof: read origin again and only then sync
        # the local batch checkout. A local ref never becomes the truth here.
        refetched = self._run(
            self._fetch_batch_argv(),
            cwd=batch_worktree,
            timeout=FOLD_FETCH_TIMEOUT_SECONDS,
        )
        observed = self._origin_head(batch_worktree) if refetched.ok else ""
        self._audit(
            "origin_verified",
            job=result.job_id,
            attempt=attempt,
            head=gated,
            origin=observed,
            ok=bool(observed) and observed == gated,
        )
        if not refetched.ok:
            return (
                "push_failed",
                (
                    f"the gated head {gated[:12]} was pushed, but origin could not be "
                    f"re-read to verify it: {refetched.detail}"
                ),
                True,
            )
        if observed != gated:
            return (
                "push_failed",
                (
                    f"origin moved to {observed[:12] or 'an unreadable tip'} after the "
                    f"lease push of {gated[:12]}; nothing is claimed and the gated "
                    "head is replayed onto the live origin head"
                ),
                True,
            )
        self._note(
            result, "push", f"pushed the gated head {gated[:12]} to origin under a lease"
        )
        self._audit(
            "pushed",
            job=result.job_id,
            branch=self.batch_branch,
            head=gated,
            expect=origin_head,
        )
        self._sync_batch(result, batch_worktree, gated)
        return (None, "", False)

    def _fetch_batch_argv(self) -> tuple[str, ...]:
        """Fetch argv that actually updates the origin batch tracking ref.

        Job 531 fold root: ``git fetch origin <branch>`` writes only
        FETCH_HEAD when remote.origin.fetch maps another branch (Mac
        mapped only cos/team-migration-apple-gateway), so _origin_head
        read a stale origin/<batch> forever (32f5ac3) and every fold
        refused "rewritten batch" while origin truly held canonical.
        The explicit refspec updates the tracking ref _origin_head reads.
        """
        return (
            "git", "fetch", "origin",
            f"+refs/heads/{self.batch_branch}:refs/remotes/origin/{self.batch_branch}",
        )

    def _origin_head(self, batch_worktree: Path) -> str:
        """The origin batch tip the last fetch brought in, or "" when absent."""
        done = self._run(
            (
                "git",
                "rev-parse",
                "--verify",
                f"refs/remotes/origin/{self.batch_branch}^{{commit}}",
            ),
            cwd=batch_worktree,
            timeout=60,
        )
        return done.stdout.strip() if done.ok else ""

    def _lease_push_argv(self, gated: str, expected: str) -> tuple[str, ...]:
        """Push exactly the gated SHA, leased to the origin head just fetched.

        The refspec source is a commit, so a stale local batch ref can never be
        what lands, and ``--force-with-lease`` makes a moved origin refuse the
        push instead of being overwritten.
        """
        return (
            "git",
            "push",
            "origin",
            f"--force-with-lease=refs/heads/{self.batch_branch}:{expected}",
            f"{gated}:refs/heads/{self.batch_branch}",
        )

    def _sync_batch(
        self, result: ManagerResult, batch_worktree: Path, gated: str
    ) -> None:
        """Move the local batch checkout to the SHA origin was proved to hold.

        This runs only after origin was read back as ``gated``, so the local ref
        can never run ahead of the truth. A fast-forward is the normal path; a
        clean checkout that cannot fast-forward is reset to the proven head, and
        a dirty one is left alone and named, never cleaned.

        Job 469: Dec 13 03:21:54 PT a reset to the fetched head dropped the Mac
        folds of jobs 461 (7aee3ae) and 462 (0ccb928), and both had to be
        re-cherry-picked by hand at 03:26. A reset therefore never runs while
        the local batch ref holds commits the proved head does not reach: those
        commits are other jobs' folded work. Their head is preserved under a
        named ref (never deleted) and replayed onto ``gated``; a clean replay
        names both hashes, and a conflicting one refuses by name, names both
        heads and leaves the checkout exactly as it was.
        """
        local = self._batch_head(batch_worktree)
        self._audit("batch_sync", job=result.job_id, local=local, gated=gated)
        if local == gated:
            return
        if local and self._is_ancestor(batch_worktree, local, gated):
            forwarded = self._run(
                ("git", "merge", "--ff-only", gated), cwd=batch_worktree, timeout=180
            )
            if forwarded.ok:
                self._note(result, "merge", f"fast-forwarded {self.batch_branch} to {gated[:12]}")
                self._audit("merged", job=result.job_id, branch=self.batch_branch, head=gated)
                return
        status = self._run(("git", "status", "--porcelain"), cwd=batch_worktree, timeout=60)
        if not status.ok or (status.stdout or "").strip():
            self._audit(
                "batch_sync_skipped",
                job=result.job_id,
                head=gated,
                reason="the batch checkout has uncommitted changes; it was left as it is",
            )
            return
        ahead: tuple[str, ...] = ()
        equivalent: tuple[str, ...] = ()
        if local:
            folds = self._batch_folds(batch_worktree, local, gated)
            if folds is None:
                self._audit(
                    "batch_sync_skipped",
                    job=result.job_id,
                    local=local,
                    head=gated,
                    reason="the local commits could not be read; the batch checkout was left as it is",
                )
                return
            ahead, equivalent = folds
        preserved = f"refs/cos-preserved/batch-{local}" if local else ""
        if ahead and preserved:
            keep = self._run(
                ("git", "update-ref", preserved, local), cwd=batch_worktree, timeout=60
            )
            if not keep.ok:
                self._audit(
                    "batch_sync_skipped",
                    job=result.job_id,
                    local=local,
                    head=gated,
                    preserved=preserved,
                    reason="the local head could not be preserved; nothing was reset",
                )
                self._note(
                    result,
                    "merge",
                    f"refused the batch reset: could not preserve {local[:12]} under "
                    f"{preserved}, so {self.batch_branch} was left as it is",
                )
                return
        reset = self._run(("git", "reset", "--hard", gated), cwd=batch_worktree, timeout=120)
        self._audit(
            "batch_reset",
            job=result.job_id,
            head=gated,
            ok=reset.ok,
            detail="" if reset.ok else reset.detail,
        )
        if not reset.ok:
            return
        if not ahead:
            if equivalent:
                self._audit(
                    "batch_equivalent",
                    job=result.job_id,
                    head=gated,
                    preserved=preserved,
                    commits=list(equivalent),
                )
            self._note(result, "merge", f"reset {self.batch_branch} to origin's {gated[:12]}")
            return
        replay = self._run(
            ("git", "cherry-pick", "-x", "--empty=drop", *ahead),
            cwd=batch_worktree,
            timeout=300,
        )
        if replay.ok:
            self._audit(
                "batch_preserved",
                job=result.job_id,
                local=local,
                head=gated,
                preserved=preserved,
                commits=list(ahead),
            )
            self._note(
                result,
                "merge",
                f"replayed {len(ahead)} local fold commit(s) onto origin's {gated[:12]} "
                f"(local {local[:12]} preserved as {preserved})",
            )
            return
        self._run(("git", "cherry-pick", "--abort"), cwd=batch_worktree, timeout=60)
        restored = self._run(("git", "reset", "--hard", local), cwd=batch_worktree, timeout=120)
        self._audit(
            "batch_sync_refused",
            job=result.job_id,
            local=local,
            head=gated,
            preserved=preserved,
            commits=list(ahead),
            restored=restored.ok,
            reason="local fold commit(s) conflict with origin's head; the batch checkout was left as it is",
        )
        self._note(
            result,
            "merge",
            f"refused the batch reset: local fold commit(s) {', '.join(sha[:12] for sha in ahead)} "
            f"conflict with origin's {gated[:12]}; local {local[:12]} kept, preserved as "
            f"{preserved}",
        )

    def _batch_folds(
        self, worktree: Path, local: str, target: str
    ) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
        """The local batch commits a reset to ``target`` would drop (job 469).

        Returns ``(ahead, equivalent)``: ``ahead`` are commits whose patch the
        fetched head does not hold, ``equivalent`` are those it already holds
        by patch (``git cherry``'s ``-``), which a reset can drop without
        losing work. ``None`` means the comparison could not be read, so the
        caller must not reset.
        """
        done = self._run(("git", "cherry", target, local), cwd=worktree, timeout=60)
        if done.ok:
            ahead: list[str] = []
            equivalent: list[str] = []
            for line in done.stdout.splitlines():
                mark, space, sha = line.strip().partition(" ")
                if not space or not sha.strip():
                    continue
                (equivalent if mark == "-" else ahead).append(sha.strip())
            return tuple(ahead), tuple(equivalent)
        listed = self._run(
            ("git", "rev-list", "--reverse", f"{target}..{local}"),
            cwd=worktree,
            timeout=60,
        )
        if not listed.ok:
            return None
        return tuple(sha.strip() for sha in listed.stdout.splitlines() if sha.strip()), ()

    def _folded(self, result: ManagerResult, batch_worktree: Path) -> ManagerResult:
        """The side effects of a fold origin has proved it holds."""
        # The fold is complete: stop this job's pane (its cwd may be removed
        # next) and free the worktree slot for the next job. Only this job's
        # session is stopped, so a parallel job keeps running.
        stopped_session = self._stop_session(f"fb-{result.job_id}")
        freed_slot = self._release_slot(result.job_id, SLOT_RELEASE_FOLDED)

        # Job 167: the fold frees the slot but the directory stayed behind and
        # kept eating a worktree slot, so the next job was refused for space a
        # folded job still held. Free it here, through the one safe path: the
        # tmux-server cwd check first, and never the batch worktree.
        freed = self._free_fold_worktree(result, batch_worktree)
        result.steps.append(freed)

        services = self._restart_services()
        failed = [item["service"] for item in services if not item["ok"]]
        health = self._health()
        self._audit("services", job=result.job_id, restarted=services, health=health)
        result.steps.append(
            {
                "step": "services",
                "detail": (
                    "restarted " + ", ".join(item["service"] for item in services)
                    + ("; failed: " + ", ".join(failed) if failed else "")
                    + f"; web health {'ok' if health.get('ok') else 'not ok'}"
                ),
            }
        )
        # Job 267: the fold completion is the dispatch trigger. The freed slot
        # is filled now, or the decision names exactly why it was not, so the
        # slot never sits idle on an unnoticed fold (job 263, Dec 11 11:30 PT).
        # Job 282: the record's slot release is one witness. The worktree this
        # fold really removed, the session it stopped and the claim it freed
        # are the others, so an interrupted/hand-sent record cannot hide a slot
        # that was really freed (jobs 277/278 on the Dell, Dec 11).
        refill = self._refill_after_fold(
            result,
            freed=bool(freed_slot),
            released_worktree=bool(freed.get("removed")),
            released_session=bool(stopped_session),
            released_claim=bool(freed_slot),
        )
        result.steps.append(
            {
                "step": "refill",
                "detail": refill["quote"],
                "decision": refill["decision"],
                "stall": refill["stall"],
                "launcher_wired": bool(
                    refill.get("launcher_wired", self.refill_launcher is not None)
                ),
            }
        )
        return self._finish(
            result,
            "folded",
            f"fast-forwarded {self.batch_branch}, pushed it and restarted the Mac services",
            extra={
                "services": services,
                "health": health,
                "worktree_removed": bool(freed.get("removed")),
                "fold_refill": refill,
                # Job 284: the fold result journals the wiring itself, so a
                # reader never has to infer it from the refill decision.
                "refill_wiring": self._refill_wiring(),
            },
        )

    def _free_fold_worktree(self, result, batch_worktree: Path) -> dict:
        """Free the folded job's worktree, or say plainly why it stayed.

        A worktree a live tmux server sits in is never removed (job 95: the
        long-lived ``cos-test`` server keeps its cwd inside a worktree and
        removing it poisons every later pane), and neither is the batch
        checkout or a worktree another live job holds. Everything else is
        removed here, so the next fold leaves no leftover behind.
        """
        from curator_team import clearing

        worktree = self._run_worktree(result)
        outcome = clearing.free_folded_worktree(
            worktree,
            run=self._clearing_run,
            batch_worktree=batch_worktree,
        )
        self._audit(
            "fold_worktree",
            job=result.job_id,
            worktree=outcome.worktree,
            removed=outcome.removed,
            reason=outcome.reason,
        )
        return {
            "step": "worktree",
            "detail": outcome.reason,
            "removed": outcome.removed,
            "worktree": outcome.worktree,
        }

    def _clearing_run(self, argv, *, cwd=None, timeout: int = 30) -> CommandResult:
        """The runner shape the clearing path uses, on this manager's runner.

        A tmux probe is given the same environment every other tmux call gets
        (launchd hands out a PATH without Homebrew), so the server check cannot
        fail for want of a binary the manager has always used.
        """
        argv = tuple(str(item) for item in argv)
        return self._run(
            argv,
            cwd=cwd,
            timeout=timeout,
            env=self._tmux_env() if argv and argv[0] == "tmux" else None,
        )

    def _rebase_onto_origin(
        self, result: ManagerResult, worktree: Path, origin_head: str
    ) -> tuple[str, str] | None:
        """Replay the job branch onto the fetched origin head, then re-gate it.

        Returns ``None`` when the branch is ready to push, otherwise the
        terminal ``(outcome, detail)`` to report. Only a clean rebase proceeds;
        conflicts are aborted and reported, and a suite that fails after the
        rebase stops the fold with nothing pushed.
        """
        branch = self._run(
            ("git", "rev-parse", "--abbrev-ref", "HEAD"), cwd=worktree, timeout=60
        )
        if not branch.ok or branch.stdout.strip() != result.branch:
            return (
                "rebase_blocked",
                (
                    f"the job worktree {worktree} is not on {result.branch}; "
                    "refusing to rebase and pushing nothing"
                ),
            )
        dirty = self._run(("git", "status", "--porcelain"), cwd=worktree, timeout=60)
        if not dirty.ok or (dirty.stdout or "").strip():
            return (
                "rebase_blocked",
                (
                    f"the job worktree {worktree} is not clean; "
                    "refusing to rebase and pushing nothing"
                ),
            )
        rebased = self._run(("git", "rebase", origin_head), cwd=worktree, timeout=300)
        if not rebased.ok:
            self._run(("git", "rebase", "--abort"), cwd=worktree, timeout=120)
            self._audit(
                "rebase_conflict",
                job=result.job_id,
                onto=origin_head,
                detail=rebased.detail[:600],
            )
            return (
                "fold_conflict",
                (
                    f"rebasing {result.branch} onto {origin_head[:12]} conflicts; the "
                    f"rebase was aborted and nothing was pushed: {rebased.detail}"
                ),
            )
        head = self._head(worktree)
        if not head:
            return (
                "rebase_failed",
                f"the rebase onto {origin_head[:12]} left no head commit; nothing was pushed",
            )
        result.head_sha = head
        self._note(result, "rebase", f"rebased onto {self.batch_branch} at {origin_head[:12]}")
        self._audit("rebased", job=result.job_id, onto=origin_head, head=head)
        # Job 697: Tier C (the full suite) NEVER runs or blocks the fold path.
        # It is requested for a limbo/low-load window and recorded against head.
        self._request_tier_c(result, head)
        return None

    def _request_tier_c(self, result: ManagerResult, head: str) -> None:
        """Record a Tier C full-suite request vs head; never blocks a fold."""
        tier_c = tiered_verify.tier_c_result(
            head,
            status="requested",
            ran=False,
            window="limbo",
            failures=(),
            ok=None,
        )
        tier_c["requested"] = True
        self._audit(
            "tier_c_queued",
            job=result.job_id,
            head=head,
            window=tier_c["window"],
            low_load=tier_c["low_load"],
            blocks_fold=False,
        )
        self._note(
            result,
            "tier_c",
            (
                f"full suite requested for a limbo/low-load window against head "
                f"{head[:12]}; it never blocks this fold"
            ),
        )
        if isinstance(result.tiered_verify, dict):
            result.tiered_verify["tier_c"] = tier_c

    def _is_ancestor(self, worktree: Path, ancestor: str, descendant: str) -> bool:
        done = self._run(
            ("git", "merge-base", "--is-ancestor", ancestor, descendant),
            cwd=worktree,
            timeout=60,
        )
        return done.ok

    def _restart_services(self) -> list[dict]:
        uid = getattr(os, "getuid", lambda: 0)()
        restarted: list[dict] = []
        for label in self.services:
            done = self._run(
                ("launchctl", "kickstart", "-k", f"gui/{uid}/{label}"), timeout=60
            )
            restarted.append(
                {"service": label, "ok": done.ok, "detail": done.detail[:200] if not done.ok else ""}
            )
        return restarted

    def _health(self) -> dict:
        """Probe ``/health`` until it answers, inside a bounded retry budget.

        The service is still coming up right after a restart, so a refused first
        probe is not yet an unhealthy deployment: probe again after 2s, then with
        a doubling pause capped at 5s, and only report unhealthy once the ~30s
        budget is spent. Every attempt is audited with its number and outcome;
        the returned shape is unchanged (``ok``, ``url`` and a detail/error).
        """
        url = f"{str(self.settings.status.service_url).rstrip('/')}/health"
        started = self.clock()
        interval = HEALTH_RETRY_INITIAL_SECONDS
        attempt = 0
        payload: dict = {}
        while True:
            attempt += 1
            try:
                payload = self.health_check(url) or {}
            except Exception as exc:  # a probe must never raise into the run
                payload = {"ok": False, "error": str(exc)[:200]}
            healthy = bool(payload.get("ok"))
            self._audit(
                "health_probe",
                attempt=attempt,
                ok=healthy,
                url=url,
                detail=str(payload)[:300],
            )
            if healthy:
                return {"ok": True, "url": url, "detail": str(payload)[:300]}
            remaining = HEALTH_RETRY_TOTAL_SECONDS - (self.clock() - started)
            pause = min(interval, HEALTH_RETRY_MAX_INTERVAL_SECONDS, remaining)
            if pause <= 0:
                break
            self.sleep(pause)
            interval = min(interval * 2, HEALTH_RETRY_MAX_INTERVAL_SECONDS)
        if payload.get("error"):
            return {"ok": False, "url": url, "error": str(payload.get("error"))[:200]}
        return {"ok": False, "url": url, "detail": str(payload)[:300]}

    # -- reporting -----------------------------------------------------------

    def _finish(
        self, result: ManagerResult, outcome: str, detail: str, *, extra: dict | None = None
    ) -> ManagerResult:
        """Record a terminal outcome, rewrite the tracked report and record."""
        # Job 199: every terminal outcome hands the launch claim back, with the
        # reason on the record (folded, or launch_failed:<outcome>), so the task
        # is claimable again and the file itself says why the launch stopped.
        self._release_launch_claim(outcome)
        result.outcome = outcome
        result.ok = outcome == "folded"
        if not result.ok:
            result.error = detail
        self._note(result, outcome, detail)
        self._stamp_run(result)
        self._audit("finished", task=result.task_id, job=result.job_id, outcome=outcome, detail=detail)
        report = self._build_report(result, outcome, detail, extra or {})
        result.report = report
        try:
            result.report_path = self._write_report(report)
        except OSError as exc:
            self._audit("report_failed", job=result.job_id, error=str(exc)[:300])
        notification = self._notify(report)
        report["notification"] = notification
        result.report["notification"] = notification
        self._record_run(result, report)
        self._close_job_progress(result, outcome, detail)
        return result

    def _stamp_run(self, result: ManagerResult) -> None:
        """Close this run's attempt number and timings before the report exists."""
        now = self.clock()
        if result.started_seconds is None:
            result.started_seconds = now
        result.finished_at = datetime.fromtimestamp(now, timezone.utc).isoformat()
        result.seconds = round(max(0.0, now - result.started_seconds), 3)
        result.manager_pid = os.getpid()
        result.tracked_job_id = result.tracked_job_id or result.job_id
        result.attempt = self._next_attempt(result)

    def _next_attempt(self, result: ManagerResult) -> int:
        """The attempt number this run is, counted on the tracked record.

        The first manager run is attempt 1. A re-dispatch is one more than the
        tracked job's own builder attempt, and each recorded run moves the
        count on, so the original record tells the whole story.
        """
        tracked = result.tracked_job_id or result.job_id
        if not tracked:
            return 1
        try:
            job = self._job_store().load(tracked)
        except Exception:
            return 1
        prior = [
            int(entry.get("attempt") or 0)
            for entry in job.runs
            if isinstance(entry, dict)
        ]
        counted = 0 if tracked == result.job_id else int(job.attempts or 0)
        return 1 + max([0, counted, *prior])

    def _record_run(self, result: ManagerResult, report: dict) -> None:
        """Rewrite the tracked job's record and report for this run.

        The briefing, the notifier and the dashboard read the job store, not
        this run's result. A re-dispatch mints a new job id, so a fold that only
        touches the new record leaves the original reading ``blocked`` with a
        ``worktree_missing`` report (job 96, Dec 8 2026). Every run therefore
        writes the real worktree dir, its run summary and this run's report onto
        the job the parent tracks, replacing the earlier refusal; a fold also
        moves that record to its true terminal state, ``folded``. A missing or
        unreadable record is audited and never fails the run.
        """
        if report.get("folded"):
            self._complete_task(report)
        tracked = result.tracked_job_id or result.job_id
        if not tracked:
            return
        try:
            job = self._job_store().load(tracked)
        except Exception as exc:
            self._audit("job_record_unavailable", job=tracked, error=str(exc)[:300])
            return
        attempt = int(report.get("attempt") or result.attempt or 1)
        blocker = report.get("blocker") if isinstance(report.get("blocker"), dict) else {}
        outcome_name = str(report.get("outcome") or "")
        login_blocked = outcome_name == LOGIN_OUTCOME
        # Job 188: a terminal block is a stop that needs the owner, exactly as
        # the login block is, so the record reads ``blocked`` for both.
        needs_owner = login_blocked or outcome_name in {
            TERMINAL_BLOCKED_OUTCOME,
            RESUME_EXHAUSTED_OUTCOME,
            # Job 298: finished work with no commit needs the manager to commit
            # it, so the record reads ``blocked`` with the handoff's files.
            MANAGER_COMMIT_OUTCOME,
        }
        run = {
            "attempt": attempt,
            "worktree": str(report.get("worktree") or ""),
            "manager_pid": report.get("manager_pid"),
            "outcome": report.get("outcome"),
            "head_sha": report.get("head_sha") or "",
            "strand_adopted_head": report.get("strand_adopted_head") or "",
            "started_at": report.get("started_at"),
            "finished_at": report.get("finished_at"),
            "seconds": report.get("seconds"),
        }
        if needs_owner:
            # Job 184/188: the blocker flag lives on the run as well as the report.
            run["blocker"] = dict(blocker)
        job.worktree = run["worktree"]
        job.runs = [
            entry for entry in job.runs if entry.get("attempt") != attempt
        ] + [run]
        # This run replaces the last one as the record's account of the job.
        job.reports = [dict(report)]
        # Job 128: the name and ETA the app renders live on this record; a run
        # that did not fold moves the ETA, with the old one and the reason kept.
        self._apply_job_meta(job, report)
        if report.get("folded"):
            job.note(FOLDED_JOB_STATE, "curator-manager", f"fast-forwarded {self.batch_branch}")
        # A login block or a terminal builder block is a stop that needs the
        # owner, so the record reads ``blocked``: that is the state the Approvals
        # tab and job 162's flag read. Every other outcome keeps the state it had.
        if needs_owner:
            job.note(
                "blocked",
                "curator-manager",
                str(report.get("summary") or blocker.get("reason") or "")[:1000],
            )
        elif not report.get("folded") and job.state in {"dispatched", "running", "retrying"}:
            # Dec 14 2026 Mac root: blocked_waiting / strand_needs_owner /
            # out_of_scope finishes kept state "running" with a fresh
            # heartbeat and no pane, so slot truth counted phantom slots
            # (slot-full 3/3-4/3 beside 0-1 working Dan). A finished run
            # is not running: blocked outcomes read blocked, interrupted
            # outcomes read interrupted (adoptable, sweepable pane).
            blocked_outcomes = {
                BLOCKED_WAITING_OUTCOME, "out_of_scope",
                STRAND_NEEDS_OWNER_OUTCOME, "strand_unavailable",
                "ad_blocked", "slot_busy", "worktree_missing",
                "claim_held", "verify_unavailable", LOGIN_OUTCOME,
                # Dec 14 Mac: fold_failed/empty_diff finishes kept state
                # "running" beside an idle pane, so the sweep never reaped
                # the pane and slot truth flapped phantom/live (4 panes).
                "fold_failed", "empty_diff", "push_failed",
                "rebase_blocked", "rebase_failed", "protected_branch",
            }
            interrupted_outcomes = {
                "interrupted", "session_not_ready", "idle_without_commit",
                "tmux_failed", SESSION_VANISHED_OUTCOME,
            }
            if outcome_name in blocked_outcomes:
                job.note("blocked", "curator-manager",
                         f"run finished {outcome_name}; not building")
            elif outcome_name in interrupted_outcomes:
                job.note("interrupted", "curator-manager",
                         f"run finished {outcome_name}; not building")
        job.updated_at = now_iso()
        try:
            self._job_store().save(job)
        except Exception as exc:
            self._audit("job_record_failed", job=tracked, error=str(exc)[:300])
            return
        self._audit(
            "job_record_updated",
            job=tracked,
            run_job=result.job_id,
            attempt=attempt,
            state=job.state,
            outcome=report.get("outcome"),
            worktree=job.worktree,
        )

    def _apply_job_meta(self, job, report: dict) -> None:
        """Keep the job's name and ETA current on the record (job 128).

        A notification reads these LIVE from the record, so a job created before
        the fields existed is backfilled here (title -> name, planned steps ->
        ETA) and a run that did not fold MOVES the ETA to a fresh estimate: the
        old ETA, the new ETA and why it slipped are all recorded. The progress
        percentage (job 123) and the tab state (job 127) are not touched.
        """
        from curator_team.job_meta import backfill_record, eta_for_plan

        task = None
        spec = job.spec if isinstance(job.spec, dict) else {}
        task_id = str(spec.get("task_id") or "").strip()
        if task_id:
            try:
                task = self._task_store().load(task_id)
            except Exception:
                task = None
        moment = datetime.fromtimestamp(self.clock(), timezone.utc)
        backfill_record(job, task, now=moment)
        if not report.get("folded"):
            outcome = str(report.get("outcome") or "not folded").strip() or "not folded"
            plan = getattr(task, "plan", None) or job.task_plan
            minutes, eta_at, basis = eta_for_plan(plan, now=moment)
            job.set_eta(
                eta_at,
                minutes=minutes,
                basis=basis,
                actor="curator",
                reason=(
                    f"the run ended {outcome}; the ETA moved to a fresh estimate "
                    "from the planned steps"
                ),
            )

    def _complete_task(self, report: dict) -> None:
        """Move the approved task to ``complete`` when its job folds.

        The task store is what the app's task rows read, and a fold is the
        moment the approved work landed: leaving the task at ``approved`` made
        every folded job's task read 2/6 (job 127). The job record and the task
        record advance together; a missing or unreadable task is audited, never
        a failed fold.
        """
        task_id = str(report.get("task_id") or "").strip()
        if not task_id:
            return
        try:
            task = self._task_store().load(task_id)
        except Exception as exc:
            self._audit("task_record_unavailable", task=task_id, error=str(exc)[:300])
            return
        if str(getattr(task, "state", "")) == "complete":
            return
        # 816: record the fold's verify evidence (probe tests, tiered
        # acceptance, live health, verdict) on the task before it may
        # read complete. 813: with no qualifying evidence -- or only
        # pre-reopen evidence -- completion is refused by name and the
        # task stays approved; a fold alone is not proof.
        from curator_team.evidence_gate import (
            attach_evidence, ensure_completion_evidence)
        jobs = []
        job_id = str(report.get("job_id") or report.get("tracked_job_id") or "")
        if job_id:
            try:
                jobs = [self._job_store().load(job_id)]
            except Exception:
                jobs = []
        ok, gate_reason, attach = ensure_completion_evidence(
            task, jobs, report=report)
        if not ok:
            self._audit(
                "task_completion_refused_evidence_gate",
                task=task_id, state=str(getattr(task, "state", "")),
                reason=gate_reason,
            )
            return
        attach_evidence(task, attach)
        detail = "job folded: the approved work landed"
        summary = str(report.get("summary") or "").strip()
        if summary:
            detail = f"{detail} ({summary})"
        try:
            task.note("complete", "curator-manager", detail[:1000])
        except Exception as exc:
            self._audit(
                "task_completion_refused_evidence_gate",
                task=task_id, reason=str(exc)[:300])
            return
        try:
            self._task_store().save(task)
        except Exception as exc:
            self._audit("task_record_failed", task=task_id, error=str(exc)[:300])
            return
        self._audit("task_record_completed", task=task_id, state=task.state)

    def _tracked_job_id(self, task_id: str, job_id: str) -> str:
        """The job the parent tracks: the oldest earlier attempt worth resuming.

        The store already links a task's attempts by ``spec.task_id`` — the same
        link ``by_authorization`` keeps within one authorization — so the
        original record is found even when a re-dispatch minted a new job id.

        Job 179: not every earlier attempt is worth tracking. A cancelled
        attempt has no work to resume, and an attempt whose worktree is gone
        cannot be supervised — tracking either made the next launch fail
        ``worktree_missing`` on a directory nothing would create again (175's
        cancelled first attempt ``j-66bf999bdb2e``). Both are skipped and the
        next candidate is tried; with none left, the run tracks the job it just
        minted. A live earlier attempt (a timed-out job, job 157) is still the
        record it resumes in.
        """
        try:
            earlier = [
                job for job in self._job_store().by_task(task_id) if job.job_id != job_id
            ]
        except Exception as exc:
            self._audit("job_lookup_failed", task=task_id, error=str(exc)[:300])
            return job_id
        for job in earlier:
            if str(getattr(job, "state", "") or "") in UNTRACKABLE_JOB_STATES:
                self._audit(
                    "job_skipped", task=task_id, job=job.job_id, reason="cancelled"
                )
                continue
            if not self._job_has_worktree(job):
                self._audit(
                    "job_skipped", task=task_id, job=job.job_id, reason="worktree_missing"
                )
                continue
            return job.job_id
        return job_id

    def _job_has_worktree(self, job) -> bool:
        """True when a record names or implies a worktree that is really there."""
        recorded = self._recorded_worktree(job)
        if recorded:
            return Path(recorded).is_dir()
        return (self.settings.worktree_root / job.job_id).is_dir()

    def _job_worktree(self, job_id: str) -> Path:
        """The real worktree dir for a job, resolved through its record.

        Job 179: a recorded dir that no longer exists is not a live worktree, so
        the builder's own per-job directory is used when it exists (a first
        attempt whose builder has not written the record yet, or a stale record
        whose work was moved). When neither exists, the recorded path is
        returned as-is, so the run reports the real path as missing instead of
        guessing another one.
        """
        try:
            job = self._job_store().load(job_id)
        except Exception:
            job = None
        recorded = self._recorded_worktree(job)
        if recorded and Path(recorded).is_dir():
            return Path(recorded)
        fallback = self.settings.worktree_root / job_id
        if fallback.is_dir():
            return fallback
        return Path(recorded) if recorded else fallback

    def _builder_stop_reason(self, job_id: str | None) -> str:
        """The builder's own last reason, when no worktree was left behind."""
        if not job_id:
            return ""
        try:
            job = self._job_store().load(job_id)
        except Exception:
            return ""
        for report in reversed(list(getattr(job, "reports", []) or [])):
            reason = str((report or {}).get("reason") or "").strip()
            if reason:
                return reason[:300]
        return ""

    @staticmethod
    def _recorded_worktree(job) -> str:
        """The worktree dir a job record already carries, if any."""
        if job is None:
            return ""
        recorded = str(getattr(job, "worktree", "") or "").strip()
        if recorded:
            return recorded
        for report in reversed(list(getattr(job, "reports", []) or [])):
            record = report.get("record") if isinstance(report, dict) else None
            if isinstance(record, dict) and record.get("worktree"):
                return str(record["worktree"])
        for entry in reversed(list(getattr(job, "evidence", []) or [])):
            evidence = entry.get("evidence") if isinstance(entry, dict) else None
            if isinstance(evidence, dict) and evidence.get("worktree"):
                return str(evidence["worktree"])
        return ""

    def _run_worktree(self, result: ManagerResult) -> Path:
        """The dir this run really used, for the rebase-after-divergence step."""
        if result.worktree:
            return Path(result.worktree)
        return self._job_worktree(str(result.job_id or ""))

    def _job_store(self):
        if self.job_store is None:
            from curator_team.store import JobStore

            self.job_store = JobStore(self.settings.data_dir / "jobs")
        return self.job_store

    # -- real planned steps (job 123) ----------------------------------------

    def _plan_job_progress(self, result: ManagerResult, task) -> None:
        """Record the job's own planned steps before any work is done.

        The record Melisa wrote already carries ``task_plan``; this keeps those
        names and their order, sets every step pending, and shares out the ETA
        the pickup recorded. A record this manager cannot read is audited and
        skipped — it never invents a job record it does not own.
        """
        job_id = result.tracked_job_id or result.job_id
        if not job_id:
            return
        try:
            job = self._job_store().load(job_id)
        except Exception as exc:
            self._audit("job_plan_unavailable", job=job_id, error=str(exc)[:300])
            return
        # A resumed run keeps the steps a previous attempt really proved; only a
        # plan with no progress at all is (re)issued as the pending plan.
        if any(
            step["status"] != job_progress.STEP_PENDING
            for step in job_progress.steps_from(job.task_plan)
        ):
            return
        try:
            eta = int(getattr(task, "eta_minutes", 0) or 0)
        except (TypeError, ValueError):
            eta = 0
        job.task_plan = job_progress.plan_steps(job.task_plan, eta_minutes=eta)
        job.updated_at = now_iso()
        try:
            self._job_store().save(job)
        except Exception as exc:
            self._audit("job_plan_failed", job=job_id, error=str(exc)[:300])
            return
        self._audit(
            "job_plan", job=job_id, steps=len(job.task_plan), eta_minutes=max(0, eta)
        )

    def _correct_recovered_state(self, result: ManagerResult, session: str) -> None:
        """Move a recovered record to ``running`` at the recovery point (job 160).

        The first non-interactive Freebuff probe once wrote ``blocked``; the
        manager then recovered through the interactive tmux session and the job
        really was building. A blocked (or owner-retried) record therefore moves
        to ``running`` the moment the prompt is live, so the record and live
        state agree for the app, the loop and the manager. A record that already
        reads running, or a terminal one, is left untouched. Every failure is
        audited and never fails the run.
        """
        job_id = result.tracked_job_id or result.job_id
        if not job_id:
            return
        try:
            job = self._job_store().load(job_id)
        except Exception as exc:
            self._audit("job_state_unavailable", job=job_id, error=str(exc)[:300])
            return
        previous = str(job.state)
        if previous not in {"blocked", "retrying"}:
            return
        detail = (
            f"recovered: the interactive {session} session is live, so the job is "
            "running, not blocked"
        )
        try:
            job.move("running", "curator-manager", detail)
        except TeamContractError as exc:
            self._audit("job_state_correction_refused", job=job_id, previous=previous, error=str(exc)[:300])
            return
        try:
            self._job_store().save(job)
        except Exception as exc:
            self._audit("job_state_correction_failed", job=job_id, error=str(exc)[:300])
            return
        self._audit(
            "job_state_corrected", job=job_id, previous=previous, state="running", session=session
        )
        self._note(result, "recovered", f"record {job_id} corrected {previous} -> running")

    def _update_job_progress(
        self,
        result: ManagerResult,
        kinds,
        *,
        status: str = job_progress.STEP_DONE,
        detail: str = "",
    ) -> None:
        """Mark the plan steps a real observation proves, and nothing else.

        A plan with no step of that kind is left alone: the manager does not
        manufacture a step to make a bar move. Every failure is audited and
        never fails the run.
        """
        job_id = result.tracked_job_id or result.job_id
        if not job_id:
            return
        try:
            job = self._job_store().load(job_id)
        except Exception:
            return
        before = job_progress.steps_from(job.task_plan)
        steps = job_progress.mark_steps(
            before, kinds, status=status, detail=detail, at=now_iso()
        )
        if steps == before:
            return
        job.task_plan = steps
        job.updated_at = now_iso()
        try:
            self._job_store().save(job)
        except Exception as exc:
            self._audit("job_progress_failed", job=job_id, error=str(exc)[:300])
            return
        plan = job_progress.steps_progress(steps)
        self._audit(
            "job_progress",
            job=job_id,
            status=str(status),
            steps=plan["label"],
            percent=plan["percent"],
        )

    def _close_job_progress(
        self, result: ManagerResult, outcome: str, detail: str
    ) -> None:
        """Close the plan: a fold completes it, a stop fails the step it stopped on.

        The fold is the proof that the remaining work (the report step included)
        happened; any other terminal outcome proves the step the run stopped on
        did not complete, so it is recorded failed with the real reason.
        """
        job_id = result.tracked_job_id or result.job_id
        if not job_id:
            return
        try:
            job = self._job_store().load(job_id)
        except Exception:
            return
        steps = job_progress.steps_from(job.task_plan)
        if not steps:
            return
        if outcome == "folded":
            steps = job_progress.mark_steps(
                steps, [step["kind"] for step in steps], detail="folded"
            )
        else:
            stopped = next(
                (
                    step["kind"]
                    for step in steps
                    if step["status"] != job_progress.STEP_DONE
                ),
                "",
            )
            if not stopped:
                return
            steps = job_progress.mark_steps(
                steps, (stopped,), status=job_progress.STEP_FAILED, detail=detail
            )
        job.task_plan = steps
        job.updated_at = now_iso()
        try:
            self._job_store().save(job)
        except Exception as exc:
            self._audit("job_progress_failed", job=job_id, error=str(exc)[:300])
            return
        plan = job_progress.steps_progress(steps)
        self._audit(
            "job_progress_closed",
            job=job_id,
            outcome=outcome,
            steps=plan["label"],
            percent=plan["percent"],
        )

    # -- launch claim (job 199) ----------------------------------------------

    def _launch_claim_store(self) -> LaunchClaimStore:
        """The shared claim store: beside the job records, so it survives a restart."""
        if self.launch_claims is None:
            self.launch_claims = LaunchClaimStore(
                Path(self._job_store().directory) / "claims"
            )
        return self.launch_claims

    def _take_launch_claim(self, task, batch_worktree: Path):
        """``(claim, problem)``: the task's launch claim, or why it is not ours."""
        task_id = str(getattr(task, "task_id", "") or "")
        try:
            claim = self._launch_claim_store().try_claim(
                task_id,
                branch=str(getattr(task, "branch", "") or ""),
                worktree=str(self.settings.worktree_root / task_id),
                kind=launch_kind(),
            )
        except LaunchClaimHeld as exc:
            detail = str(exc)
            self._audit(
                "claim_refused",
                task=task_id,
                state=exc.state,
                owner=exc.owner,
                detail=detail[:600],
            )
            return None, detail
        except TeamContractError as exc:
            detail = f"the launch claim for '{task_id}' cannot be taken: {exc}"
            self._audit("claim_failed", task=task_id, detail=detail[:600])
            return None, detail
        self._claim_task = task_id
        self._claim_owner = claim.owner
        self._audit(
            "claim_taken",
            task=task_id,
            owner=claim.owner,
            kind=claim.kind,
            worktree=claim.worktree,
            adopted_from=claim.adopted_from,
            evidence=claim.evidence[:600],
        )
        return claim, ""

    def _stand_down(self, result: ManagerResult, detail: str) -> ManagerResult:
        """Lose the claim cleanly: no branch, worktree, session or retry storm.

        A plain report is written so the loser's record names the owner, but the
        tracked job record is left untouched: this run built nothing, and
        rewriting the owner's record with a stand-down report would hide the
        real run (job 199's 195/196 collision).
        """
        result.outcome = CLAIM_HELD_OUTCOME
        result.ok = False
        result.refused = True
        result.blocker_code = CLAIM_HELD_OUTCOME
        result.error = detail
        self._note(result, "claim", detail)
        self._stamp_run(result)
        self._audit(
            "claim_stood_down", task=result.task_id, outcome=CLAIM_HELD_OUTCOME, detail=detail[:600]
        )
        report = self._build_report(
            result, CLAIM_HELD_OUTCOME, detail, {"claim_held": True}
        )
        result.report = report
        try:
            result.report_path = self._write_report(report)
        except OSError as exc:
            self._audit("report_failed", task=result.task_id, error=str(exc)[:300])
        return result

    def _release_launch_claim(self, outcome: str) -> None:
        """Hand this run's claim back, with the reason the run ended."""
        task_id, owner = self._claim_task, self._claim_owner
        self._claim_task = ""
        self._claim_owner = ""
        if not task_id or not owner:
            return
        reason = RELEASE_FOLDED if outcome == "folded" else f"{CLAIM_FAILED_REASON}:{outcome}"
        try:
            freed = self._launch_claim_store().release(task_id, reason, owner=owner)
        except Exception as exc:
            self._audit(
                "claim_release_failed", task=task_id, reason=reason, error=str(exc)[:300]
            )
            return
        self._audit("claim_released", task=task_id, owner=owner, reason=reason, freed=freed)

    def _heartbeat_launch_claim(self) -> None:
        if not self._claim_task or not self._claim_owner:
            return
        try:
            self._launch_claim_store().heartbeat(self._claim_task, owner=self._claim_owner)
        except Exception as exc:
            self._audit("claim_heartbeat_failed", task=self._claim_task, error=str(exc)[:300])

    def _note_launch_build(self, job_id: str, worktree: Path) -> None:
        """Record the job and worktree this run's claim actually holds (job 250).

        The claim is taken before the builder mints the job id, so the job is
        written onto the claim as soon as it exists. A leaked-session sweep reads
        it and treats the session as claimed-live; a released claim no longer
        holds anything.
        """
        task_id, owner = self._claim_task, self._claim_owner
        if not task_id or not owner:
            return
        try:
            noted = self._launch_claim_store().note_build(
                task_id,
                job_id=str(job_id or ""),
                worktree=str(worktree or ""),
                owner=owner,
            )
        except Exception as exc:
            self._audit(
                "claim_build_failed", task=task_id, job=job_id, error=str(exc)[:300]
            )
            return
        self._audit(
            "claim_build_recorded",
            task=task_id,
            job=job_id,
            worktree=str(worktree or ""),
            recorded=bool(noted),
        )

    def _session_alive(self, session: str) -> bool:
        """True while a Dan session for this job may still be driving its worktree.

        Conservative: a lane that cannot be probed (a fake lane without
        ``alive``) and a probe that fails both read as alive, so adoption never
        races a session it cannot see. The Windows ConPTY lane is probed through
        its own ``alive`` (job 229): answering *alive* for every session there
        meant a stranded branch could never be adopted on the Surface.
        """
        lane = self._windows_lane()
        if lane is not None:
            probe = getattr(lane, "alive", None)
            if probe is None:
                return True
            try:
                return bool(probe(session))
            except Exception:
                return True
        # Same tmux environment as start/capture/send (Dec 13 2026): under
        # launchd the inherited PATH has no Homebrew, so a bare probe got
        # 127 and read a live Dan as vanished.
        result = self._run(
            ("tmux", "-L", TMUX_SOCKET, "has-session", "-t", session),
            timeout=15,
            env=self._tmux_env(),
        )
        return bool(result.ok)

    def _existing_launch(self, task, batch_worktree: Path, claim, *, batch_sha: str = "") -> dict:
        """Decide what a claim taken over from a dead owner may do.

        ``dispatch`` — there is nothing to resume, so the normal launch runs.
        ``adopt`` — the branch, the tracked record's worktree and no live Dan:
        this run resumes that work (claim-first by construction).
        ``stand_down`` — a Dan session is still alive in that worktree, so this
        launcher reports who owns it instead of starting a second Dan.

        Only a claim this run adopted (``claim.adopted_from``) may resume: a
        fresh claim always dispatches, so the attempt ledger keeps governing its
        own retries. Nothing is removed, and no worktree is reused on a guess.
        """
        if not getattr(claim, "adopted_from", ""):
            return {"action": "dispatch"}
        branch = str(getattr(task, "branch", "") or "").strip()
        if not branch:
            return {"action": "dispatch"}
        tracked = self._tracked_job_id(task.task_id, "")
        if not tracked:
            return {"action": "dispatch"}
        worktree = self._job_worktree(tracked)
        if not worktree.is_dir():
            return {"action": "dispatch"}
        # The strand's own worktree holds the branch, so that is where the
        # branch is read: a stale record naming a dir that is not a worktree of
        # this repository never adopts anything.
        try:
            if not gitops.branch_exists(worktree, branch):
                return {"action": "dispatch"}
        except Exception:
            return {"action": "dispatch"}
        # Job 247: an adoption of a dead owner's claim is still an adoption, so
        # it asks the fold-skip first. Work that folded must never be resumed as
        # a duplicate, whatever the dead owner left in its worktree.
        fold_skip = self._fold_skip(task, batch_worktree, batch_sha, resumable=True)
        if fold_skip["skip"]:
            self._audit(
                "adoption_refused",
                task=task.task_id,
                job=tracked,
                code=fold_skip["code"],
                reason=fold_skip["reason"],
            )
            return {
                "action": "stand_down",
                "detail": fold_skip["reason"],
                "fold_skip": fold_skip,
            }
        session = f"fb-{tracked}"
        if self._session_alive(session):
            self._audit(
                "adoption_refused",
                task=task.task_id,
                job=tracked,
                reason="a Dan session is still alive in the worktree",
            )
            return {
                "action": "stand_down",
                "detail": (
                    f"{claim.adopted_from or 'another launcher'} left branch '{branch}' "
                    f"and a live Dan session {session} in {worktree}; exactly one Dan may "
                    "build there, so this launch stood down and started nothing"
                ),
            }
        self._audit(
            "adoption_candidate",
            task=task.task_id,
            job=tracked,
            branch=branch,
            worktree=str(worktree),
        )
        return {
            "action": "adopt",
            "dispatched": {
                "job_id": tracked,
                "state": "adopted",
                "launched_via": "adopted",
                "session": session,
                "worktree": str(worktree),
            },
        }

    # -- strands (job 216) ---------------------------------------------------

    def _fold_skip(
        self, task, batch_worktree: Path | None, batch_sha: str = "", *, resumable: bool = False
    ) -> dict:
        """Job 247: the named skip when this task's work already landed, else ``skip: False``.

        The one decision every dispatch and every adoption asks before it acts,
        built on job 243's ``folded_task_skip`` so the loop and the manager can
        never disagree. A folded/complete record naming the task (in its spec,
        a report or an evidence/run entry) always wins; otherwise git's own
        ancestry is read against the batch tip already resolved at the start of
        the run. ``resumable`` is the caller's own job 222 answer: a pre-build
        strand the manager legitimately resumes is stopped only by a folded
        record, never by its branch sitting at the batch tip.

        Pure and read-only: it starts nothing, writes nothing to any record and
        returns the same answer on every cycle. An unreadable store or an
        unreadable branch is ``skip: False`` — nothing is assumed in either
        direction, so the normal gates still decide.
        """
        from curator_team.clearing import records_naming_task
        from curator_team.fold_skip import NO_SKIP, folded_records, folded_task_skip

        task_id = str(getattr(task, "task_id", "") or "").strip()
        if not task_id or batch_worktree is None:
            return dict(NO_SKIP)
        try:
            store = self._job_store()
            related = records_naming_task(store.all(), task_id)
            source = str(getattr(store, "directory", "") or "")
        except Exception as exc:
            self._audit("fold_skip_records_unreadable", task=task_id, error=str(exc)[:300])
            return dict(NO_SKIP)
        if not related:
            # Job 216/222: a task with no job record has never been attempted, so
            # an existing empty branch is the pre-build strand the manager adopts
            # (or the builder stops with branch_exists and the next run adopts).
            # Only a record — a fold — may stop that; branch ancestry has nothing
            # to prove about work this task never did, and reading it as landed
            # here is exactly what stranded the 201/214 class.
            resumable = True
        try:
            skip = folded_task_skip(
                task,
                related,
                run=self._run,
                batch_worktree=batch_worktree,
                batch_branch=self.batch_branch,
                batch_sha=batch_sha or self._batch_head(batch_worktree),
                source=source,
                resumable=resumable,
                now=self.clock(),
            )
        except Exception as exc:
            self._audit("fold_skip_unreadable", task=task_id, error=str(exc)[:300])
            return dict(NO_SKIP)
        if skip["skip"]:
            landed = folded_records(related, task_id)
            skip["job_id"] = str(getattr(landed[-1], "job_id", "") or "") if landed else ""
        return skip

    def _folded_skip_result(self, result: ManagerResult, task, skip: dict) -> ManagerResult:
        """Record Job 247's named terminal skip: nothing dispatched or adopted.

        The folded record is never rewritten — its own reports are the fold's
        evidence — so this run only writes its own report, reconciles the task
        label to ``complete`` once (idempotent on every later cycle, skipped
        when the task already reads complete) and audits the skip by name.
        ``ok`` is true so the CLI exits 0 and a supervisor never restarts a
        folded run: the retry loop the 06:51 PT duplicates came from can only
        run once.
        """
        detail = str(skip.get("reason") or "the task's work already landed")
        task_id = str(getattr(task, "task_id", "") or "")
        result.outcome = FOLDED_SKIP_OUTCOME
        result.ok = True
        result.branch = str(getattr(task, "branch", "") or "") or None
        result.job_id = str(skip.get("job_id") or "") or None
        result.blocker_code = str(skip.get("code") or FOLDED_SKIP_OUTCOME)
        result.error = ""
        self._note(result, "fold_skip", detail)
        self._stamp_run(result)
        # Job 247: the folded record is evidence, not this run's to overwrite.
        result.tracked_job_id = None
        self._release_launch_claim(FOLDED_SKIP_OUTCOME)
        self._audit(
            "folded_skip",
            task=task_id,
            job=result.job_id,
            code=skip.get("code"),
            evidence=list(skip.get("evidence") or []),
            detail=detail[:600],
        )
        report = self._build_report(
            result, FOLDED_SKIP_OUTCOME, detail, {"fold_skip": dict(skip)}
        )
        result.report = report
        try:
            # A skip is this task's event, not a new account of the folded job.
            result.report_path = self._write_report(report, name=f"task-{task_id}")
        except OSError as exc:
            self._audit("report_failed", task=task_id, error=str(exc)[:300])
        # Dec 15, 2026: an empty/timeout branch at the batch tip is not
        # proof the work landed. Only a folded record (or a batch subject
        # naming the folded job) may reconcile the task to complete; a
        # branch-ancestry skip alone leaves the task approved for an
        # explicit Curator reopen, never a false complete.
        if str(skip.get("code") or "") in {"folded-record", "named-job-folded"}:
            self._complete_task({**report, "task_id": task_id, "summary": detail})
        else:
            self._audit(
                "fold_skip_not_completed",
                task=task_id,
                code=skip.get("code"),
                detail="branch ancestry alone is not landed proof; task stays approved",
            )
        return result

    @staticmethod
    def _latest_outcome(job) -> str:
        """The outcome on a record's newest report, or ""."""
        for report in reversed(list(getattr(job, "reports", []) or [])):
            if isinstance(report, dict) and str(report.get("outcome") or "").strip():
                return str(report.get("outcome")).strip()
        return ""

    def _strand_plan(self, task, batch_worktree: Path, fingerprint: str, base_sha: str) -> dict:
        """What, if anything, a previous block left behind that may be resumed.

        Three shapes are covered, each with its own proof:

        * **branch_exists** — a terminal ``branch_exists``/``branch_owned``
          ledger record for a branch that still exists, with no live Dan session.
          The branch may carry no claim file (the pre-199 201 shape) or a
          *released* claim (the 214 shape: job 199 wrote and released its claim,
          then the terminal record hid the existing clean branch from every
          later run). With no commits beyond the base, or a head that is already
          contained in the live batch, it is adopted once; a branch with commits
          not on the batch is left untouched, saved and surfaced.
        * **prompt-not-ready / idle / interrupted / session failed** — the latest
          job for the task stopped before Dan built, and its own worktree still
          holds the branch. The run re-enters that session and worktree instead
          of dispatching a duplicate. The resume is bounded and paced: past
          ``RESUME_ATTEMPT_LIMIT`` it becomes the named stop ``resume_exhausted``
          and inside ``RESUME_BACKOFF_SECONDS`` it waits, naming when it may run.

        Anything ambiguous returns ``dispatch``: a live/blocked/foreign claim is
        honoured, an unreadable branch is not guessed past, and a live session
        is never doubled.
        """
        plan = {"action": "dispatch"}
        task_id = str(getattr(task, "task_id", "") or "").strip()
        branch = str(getattr(task, "branch", "") or "").strip()
        if not task_id:
            return plan
        try:
            claims = self._launch_claim_store()
            claim_file = claims.load(task_id)
            claim_state = claims.state(task_id) if claim_file is not None else "free"
        except Exception as exc:
            self._audit("strand_claim_unreadable", task=task_id, error=str(exc)[:300])
            return plan
        if claim_state in {"live", "blocked", "stale_foreign"}:
            return plan
        try:
            related = list(self._job_store().by_task(task_id))
        except Exception:
            related = []
        latest = related[-1] if related else None
        latest_outcome = self._latest_outcome(latest) if latest is not None else ""
        # Job 222: a prompt-not-ready, idle, interrupted or session-failed run is
        # resumed in the same worktree and branch. The resume is bounded on disk
        # and paced, so it is automatic without becoming an endless relaunch.
        if latest is not None and latest_outcome in RESUME_OUTCOMES:
            attempts = self._resume_attempts(latest)
            if attempts >= RESUME_ATTEMPT_LIMIT:
                return {
                    "action": "exhausted",
                    "job_id": latest.job_id,
                    "worktree": str(self._job_worktree(latest.job_id)),
                    "attempts": attempts,
                    "outcome": latest_outcome,
                    "evidence": (
                        f"{attempts} bounded resume(s) in the same worktree never got "
                        f"Freebuff to its input prompt after {latest_outcome}"
                    ),
                }
            # Job 222: only the unattended launches are paced. A manual
            # ``manage()`` resume always runs now, so a human is never made to
            # wait out the loop's backoff.
            wait = 0 if launch_kind() == CLAIM_MANUAL else self._resume_wait_seconds(latest)
            if wait > 0:
                return {
                    "action": "backoff",
                    "job_id": latest.job_id,
                    "worktree": str(self._job_worktree(latest.job_id)),
                    "wait_seconds": wait,
                    "attempts": attempts,
                    "outcome": latest_outcome,
                }
            resume = self._resume_plan(task, latest, related, base_sha=base_sha)
            if resume is not None:
                resume["attempts"] = attempts + 1
                return resume
        try:
            record = self._attempt_ledger().lookup(
                task_id=task_id, branch=branch, fingerprint=fingerprint
            )
        except Exception:
            record = {}
        code = str(record.get("code") or "")
        # Dec 14 Mac: a strand whose last block was out_of_scope /
        # tests_failed (not branch_exists) fell through to builder
        # dispatch, died branch_owned against its own live worktree, and
        # churned. Branch + related-job evidence below is the adoption
        # proof; the ledger code only names how it stranded. A task with
        # no related job still returns dispatch further down.
        # Job 222: a *released* claim is not a reason to block an adoptable strand
        # for ever. The 214 case is exactly this shape: job 199 wrote and released
        # its claim, then the terminal branch_exists record stopped every later
        # run at blocked_terminal although the branch was clean and empty. A
        # live/blocked/foreign claim was already honoured above, so only a free
        # claim (none, or released) reaches here.
        if claim_file is not None and claim_state != "free":
            return plan
        if not branch or batch_worktree is None:
            return plan
        try:
            if not gitops.branch_exists(batch_worktree, branch):
                return plan
            head = gitops.branch_head(batch_worktree, branch)
            if not head:
                return plan
            commits = gitops.commit_count(batch_worktree, base_sha, head)
            # Job 222: fast-forward the live batch only when it is proven safe.
            # The branch head being an ancestor of the batch head means every
            # commit it holds is already on the batch; nothing can be lost.
            contained = bool(base_sha) and gitops.is_ancestor(
                batch_worktree, head, base_sha
            )
        except Exception as exc:
            self._audit("strand_unreadable", task=task_id, branch=branch, error=str(exc)[:300])
            return plan
        live = [
            job.job_id
            for job in related
            if self._session_alive(f"fb-{job.job_id}")
        ]
        live_idle_job = None
        if live:
            # Dec 14 Mac: a working pane stands this run down (never
            # doubled), but an idle orphan pane (manager exited, Dan
            # settled) is resumed in place instead of blocking adoption
            # for ever behind branch_owned.
            working = [
                job_id for job_id in live
                if freebuff_login.busy_indicator(
                    self._capture_pane(f"fb-{job_id}"))
            ]
            self._audit(
                "strand_live_session",
                task=task_id,
                branch=branch,
                sessions=list(live),
                working=list(working),
            )
            if working:
                return plan
            live_idle_job = next(
                (job for job in related if job.job_id == live[0]), None)
        job = live_idle_job or latest
        if job is None:
            job_id = str(record.get("job_id") or "")
            if not job_id:
                return plan
            try:
                job = self._job_store().load(job_id)
            except Exception:
                return plan
        worktree = self._job_worktree(job.job_id)
        detail = (
            f"branch '{branch}' at {head[:12]} holds {commits} commit(s) beyond the "
            f"base {base_sha[:12]}"
        )
        if commits <= 0 or contained:
            return {
                "action": "adopt",
                "job_id": job.job_id,
                "worktree": str(worktree),
                "branch_head": head,
                "commits": commits,
                "session_alive": live_idle_job is not None,
                # Only an ancestor head is fast-forwarded onto the live batch;
                # dirty work is preserved untouched by ``_adopt_strand``.
                "ff_to": base_sha if contained and head != base_sha else "",
                "evidence": (
                    f"strand: {detail}; no live session, so the existing branch and "
                    "worktree are adopted once rather than blocked for ever"
                    + (
                        f", and its head is an ancestor of the batch {base_sha[:12]}, "
                        "so it is fast-forwarded only when the worktree is clean"
                        if contained and head != base_sha
                        else ""
                    )
                ),
            }
        # A branch checked out in a different live worktree is never doubled.
        try:
            holder = gitops.branch_worktree(batch_worktree, branch)
        except Exception:
            holder = ""
        adopted_at_head = _adopts_at_head_after_reopen(task, related, head)
        if holder and Path(holder).is_dir() and Path(holder) != worktree:
            # Adopt where the branch actually lives when that tree is live;
            # a prunable registration (dir already gone) is not a holder.
            worktree = Path(holder)
        if adopted_at_head >= STRAND_ADOPT_WITH_COMMITS_LIMIT:
            return {
                "action": "card",
                "job_id": job.job_id,
                "worktree": str(worktree),
                "branch_head": head,
                "commits": commits,
                "evidence": (
                    f"strand: {detail}; Melisa already resumed this head "
                    f"{adopted_at_head} time(s) with no new commit, so it is "
                    "preserved in place and the owner decides how to resume"
                ),
            }
        return {
            "action": "adopt",
            "job_id": job.job_id,
            "worktree": str(worktree),
            "branch_head": head,
            "commits": commits,
            "session_alive": live_idle_job is not None,
            "ff_to": "",
            "evidence": (
                f"strand: {detail}; no live session, so Melisa resumes the "
                "existing branch and worktree in place (commits and dirty "
                "work preserved, never rebased or discarded; adoption "
                f"{adopted_at_head + 1} of {STRAND_ADOPT_WITH_COMMITS_LIMIT} "
                "at this head)"
            ),
        }

    def _resume_plan(self, task, latest, related: list, base_sha: str = "") -> dict | None:
        """A prompt-not-ready strand that this run may re-enter; else None."""
        branch = str(getattr(task, "branch", "") or "").strip()
        if not branch:
            return None
        try:
            worktree = self._job_worktree(latest.job_id)
            # Dec 15, 2026: a timed-out/interrupted strand whose worktree
            # was cleaned is still resumable — _adopt_strand recreates the
            # worktree for the existing branch. Returning None here made
            # fold-skip read the empty branch as landed and skip forever.
            probe = worktree if worktree.is_dir() else self._batch_worktree(task)
            if probe is None or not gitops.branch_exists(probe, branch):
                return None
            head = gitops.branch_head(probe, branch)
            if (
                not worktree.is_dir()
                and base_sha
                and head
                and not gitops.is_ancestor(probe, head, base_sha)
            ):
                # Real unlanded commits with no worktree: preserved and
                # surfaced (strand card), never silently resumed over.
                return None
        except Exception:
            return None
        others = [
            job.job_id
            for job in related
            if job.job_id != latest.job_id and self._session_alive(f"fb-{job.job_id}")
        ]
        if others:
            # A supervisor for another attempt is alive; never start a second Dan.
            return None
        session = f"fb-{latest.job_id}"
        return {
            "action": "resume",
            "job_id": latest.job_id,
            "worktree": str(worktree),
            "branch_head": head,
            "commits": 0,
            "session": session,
            "session_alive": self._session_alive(session),
            "evidence": (
                f"the previous run for {latest.job_id} stopped session_not_ready; its "
                f"worktree {worktree} still holds branch '{branch}', so the same "
                "session is resumed instead of dispatching a duplicate"
            ),
        }

    def _resume_attempts(self, job) -> int:
        """How many bounded same-worktree resumes this job has already had."""
        counted = sum(
            1
            for run in list(getattr(job, "runs", []) or [])
            if isinstance(run, dict)
            and str(run.get("outcome") or "") in RESUME_OUTCOMES
        )
        if counted:
            return counted
        return 1 if self._latest_outcome(job) in RESUME_OUTCOMES else 0

    def _resume_wait_seconds(self, job) -> int:
        """Seconds until the next automatic resume may start; 0 means now.

        Job 222: the resume is paced, not hammered. The last resume's own
        ``finished_at`` is the clock, so a manager restarted mid-wait honours the
        same window rather than relaunching every cycle. An unknown or unreadable
        timestamp never blocks the resume.
        """
        finished = ""
        for run in reversed(list(getattr(job, "runs", []) or [])):
            if isinstance(run, dict) and str(run.get("outcome") or "") in RESUME_OUTCOMES:
                finished = str(run.get("finished_at") or "")
                break
        if not finished:
            return 0
        try:
            moment = datetime.fromisoformat(finished.replace("Z", "+00:00"))
        except ValueError:
            return 0
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        age = self.clock() - moment.timestamp()
        return max(0, int(RESUME_BACKOFF_SECONDS - max(0.0, age)))

    def _strand_worktree_dirty(self, worktree: Path) -> bool:
        """True when the strand's worktree holds uncommitted work.

        Job 222: dirty work is preserved untouched. A status that cannot be read
        counts as dirty, so nothing is ever rebased or cleaned on a guess.
        """
        if not Path(worktree).is_dir():
            return False
        status = self._run(("git", "status", "--porcelain"), cwd=worktree, timeout=60)
        return (not status.ok) or bool((status.stdout or "").strip())

    def _strand_hold(self, result: ManagerResult, task, strand: dict) -> ManagerResult:
        """Wait out the resume backoff without touching the tracked record.

        Job 222: writing this wait as the job's report would erase the
        ``session_not_ready`` evidence the next run needs to resume, so only this
        run's report is written and the tracked record is left as it was. That is
        also why this is not ``blocked_terminal``: the work is pending, not dead.
        """
        job_id = str(strand.get("job_id") or "")
        wait = int(strand.get("wait_seconds") or 0)
        detail = (
            f"the previous run for {job_id or 'this task'} stopped "
            f"{strand.get('outcome') or 'unfinished'}; the bounded automatic resume "
            f"waits {wait}s before re-entering the same worktree "
            f"{strand.get('worktree') or ''} (no new job, branch or session was created)"
        )
        result.outcome = BLOCKED_WAITING_OUTCOME
        result.ok = False
        result.error = detail
        result.blocker_code = "resume_backoff"
        result.branch = str(getattr(task, "branch", "") or "") or None
        result.job_id = job_id or None
        result.tracked_job_id = job_id or None
        result.worktree = str(strand.get("worktree") or "") or None
        self._note(result, "resume", detail)
        self._stamp_run(result)
        self._audit(
            "strand_resume_backoff",
            task=getattr(task, "task_id", ""),
            job=job_id,
            wait_seconds=wait,
            attempts=int(strand.get("attempts") or 0),
        )
        report = self._build_report(
            result, BLOCKED_WAITING_OUTCOME, detail, {"resume": dict(strand)}
        )
        result.report = report
        try:
            result.report_path = self._write_report(report)
        except OSError as exc:
            self._audit("report_failed", task=result.task_id, error=str(exc)[:300])
        return result

    def _strand_resume_exhausted(
        self, result: ManagerResult, task, strand: dict, fingerprint: str
    ) -> ManagerResult:
        """Spend the bounded resume as a named stop, never a silent strand.

        Job 222: after ``RESUME_ATTEMPT_LIMIT`` resumes in the same worktree with
        no prompt, the next run writes a terminal ledger record naming
        ``resume_exhausted`` and reports that plain state. The branch, worktree
        and any dirty work are kept; the owner retries, resumes by hand or
        cancels. Nothing is deleted and no new job is minted.
        """
        task_id = str(getattr(task, "task_id", "") or "")
        branch = str(getattr(task, "branch", "") or "")
        job_id = str(strand.get("job_id") or "")
        attempts = int(strand.get("attempts") or 0)
        detail = (
            f"Freebuff was resumed in the same worktree {attempts} time(s) after "
            f"{strand.get('outcome') or 'an unfinished run'} and never drew its input "
            "prompt; the bounded automatic resume is spent, so this is a named stop "
            "(resume_exhausted) that needs the owner. Nothing was deleted or "
            "re-dispatched, and the branch and worktree are kept."
        )
        result.branch = branch or None
        result.job_id = job_id or None
        result.tracked_job_id = job_id or None
        result.worktree = str(strand.get("worktree") or "") or None
        result.blocker_code = RESUME_EXHAUSTED_OUTCOME
        record: dict = {}
        try:
            record = self._attempt_ledger().record_block(
                task_id=task_id,
                branch=branch,
                code=RESUME_EXHAUSTED_OUTCOME,
                kind=BLOCKER_TERMINAL,
                fingerprint=fingerprint,
                reason=detail,
                job_id=job_id,
                now=self.clock(),
            )
        except Exception as exc:
            self._audit(
                "strand_resume_record_failed", task=task_id, error=str(exc)[:300]
            )
        self._audit(
            "strand_resume_exhausted",
            task=task_id,
            job=job_id,
            branch=branch,
            attempts=attempts,
            outcome=strand.get("outcome"),
            state=record.get("state"),
        )
        return self._finish(
            result,
            RESUME_EXHAUSTED_OUTCOME,
            detail,
            extra={"blocker": dict(record), "resume": dict(strand)},
        )

    def _adopt_strand(self, task, strand: dict, claim, result):
        """Prepare an existing strand's worktree and return its dispatch, or None.

        Nothing is deleted: a worktree that is missing is created for the branch
        that already exists, an empty branch is rebased onto the live batch (a
        clean rebase only), and a branch with commits is resumed in place
        untouched (Dec 14: bounded per head by the strand plan).
        """
        job_id = str(strand.get("job_id") or "")
        branch = str(getattr(task, "branch", "") or "").strip()
        if not job_id or not branch:
            return None, "the strand has no resumable job or branch, so nothing was started"
        worktree = Path(str(strand.get("worktree") or self._job_worktree(job_id)))
        if not worktree.is_dir():
            batch = self._batch_worktree(task)
            if batch is not None:
                # Dec 14 Mac: branches stayed registered to prunable
                # worktrees (dirs already deleted), so worktree add died
                # "already checked out" and adoption carded for ever.
                # Pruning drops only dead registrations, never data.
                self._run(("git", "worktree", "prune"), cwd=batch, timeout=120)
            if batch is None:
                return None, (
                    f"branch '{branch}' is a strand but there is no batch checkout to add "
                    "a worktree from; nothing was deleted or started"
                )
            added = self._run(
                ("git", "worktree", "add", str(worktree), branch),
                cwd=batch,
                timeout=180,
            )
            if not added.ok or not worktree.is_dir():
                return None, (
                    f"branch '{branch}' is a strand but its worktree {worktree} could not "
                    f"be prepared: {added.detail or added.code}; nothing was deleted or started"
                )
        try:
            self._job_store().record_worktree(job_id, worktree)
        except Exception as exc:
            self._audit("strand_worktree_record_failed", job=job_id, error=str(exc)[:300])
        dirty = self._strand_worktree_dirty(worktree)
        if strand.get("action") == "adopt" and int(strand.get("commits") or 0) <= 0:
            head = str(strand.get("branch_head") or "")
            if dirty:
                # Job 222: uncommitted work is preserved untouched. Resuming in
                # place is safe; rebasing, resetting or cleaning it is not.
                strand["dirty_preserved"] = True
                self._audit(
                    "strand_dirty_preserved",
                    job=job_id,
                    branch=branch,
                    worktree=str(worktree),
                    detail=(
                        "the strand's worktree has uncommitted work; it is resumed in "
                        "place and never rebased, reset or cleaned"
                    ),
                )
            elif head and result.base_sha and head != result.base_sha:
                ff_to = str(strand.get("ff_to") or "")
                if ff_to:
                    moved = self._run(
                        ("git", "merge", "--ff-only", ff_to), cwd=worktree, timeout=180
                    )
                else:
                    moved = self._run(
                        ("git", "rebase", result.base_sha), cwd=worktree, timeout=180
                    )
                if not moved.ok:
                    if not ff_to:
                        self._run(("git", "rebase", "--abort"), cwd=worktree, timeout=120)
                    return None, (
                        f"the strand branch '{branch}' could not be brought onto the "
                        f"live batch {result.base_sha[:12]}: {moved.detail or moved.code}; "
                        "the branch and its worktree were kept and nothing was started"
                    )
                strand["rebased_to"] = result.base_sha
        session = f"fb-{job_id}"
        alive = bool(strand.get("session_alive"))
        if strand.get("action") == "adopt" and not alive:
            # Re-check at the last moment: a Dan that appeared since the plan was
            # made must never be doubled. An idle pane the plan already
            # proved settled is reused, not refused.
            alive = self._session_alive(session)
            if alive:
                return None, (
                    f"a Dan session {session} appeared in {worktree} while the strand was "
                    "being adopted; exactly one Dan may build there, so nothing was started"
                )
        try:
            job = self._job_store().load(job_id)
            job.note(
                "running",
                "curator-manager",
                (
                    f"adopted {'prompt-not-ready ' if strand.get('action') == 'resume' else ''}"
                    f"strand on branch '{branch}' in {worktree} (claim {claim.owner}); "
                    f"{strand.get('evidence') or 'existing work is resumed'}"
                )[:1000],
            )
            self._job_store().save(job)
        except Exception as exc:
            self._audit("strand_record_note_failed", job=job_id, error=str(exc)[:300])
        self._audit(
            "strand_adopted",
            task=getattr(task, "task_id", ""),
            job=job_id,
            branch=branch,
            worktree=str(worktree),
            session=session,
            session_alive=alive,
            rebased_to=strand.get("rebased_to") or "",
            dirty_preserved=bool(strand.get("dirty_preserved")),
            evidence=str(strand.get("evidence") or "")[:600],
        )
        return {
            "job_id": job_id,
            "state": "adopted",
            "launched_via": "adopted",
            "session": session,
            "worktree": str(worktree),
            "session_alive": alive,
            "dirty_preserved": bool(strand.get("dirty_preserved")),
        }, ""

    def _strand_with_commits(self, result: ManagerResult, task, strand: dict) -> ManagerResult:
        """Preserve a committed strand, save its origin and surface one card."""
        job_id = str(strand.get("job_id") or "")
        head = str(strand.get("branch_head") or "")
        branch = str(getattr(task, "branch", "") or "")
        result.branch = branch
        result.job_id = job_id or None
        result.tracked_job_id = job_id or None
        result.worktree = str(strand.get("worktree") or "") or None
        result.blocker_code = "strand_with_commits"
        card = self._surface_strand_card(task, strand)
        detail = (
            f"branch '{branch}' already holds {int(strand.get('commits') or 0)} commit(s) "
            f"at {head[:12]} beyond the base; they were preserved in place, nothing was "
            "deleted or re-dispatched, and a resume/adopt card waits for the owner"
            + (
                f" (card {card.get('approval_id')})"
                if card.get("approval_id")
                else f" (card not surfaced: {card.get('reason') or card.get('outcome')})"
            )
        )
        self._audit(
            "strand_with_commits",
            task=getattr(task, "task_id", ""),
            job=job_id,
            branch=branch,
            head=head,
            commits=int(strand.get("commits") or 0),
            worktree=str(strand.get("worktree") or ""),
            card=card,
        )
        return self._finish(
            result,
            STRAND_NEEDS_OWNER_OUTCOME,
            detail,
            extra={
                "strand": {
                    "branch": branch,
                    "branch_head": head,
                    "commits": int(strand.get("commits") or 0),
                    "worktree": str(strand.get("worktree") or ""),
                    "preserved": True,
                    "evidence": strand.get("evidence") or "",
                },
                "card": card,
            },
        )

    def _surface_strand_card(self, task, strand: dict) -> dict:
        """One pending owner card per stranded branch, never a duplicate."""
        branch = str(getattr(task, "branch", "") or "")
        head = str(strand.get("branch_head") or "")
        commits = int(strand.get("commits") or 0)
        prefix = f"Resume branch '{branch}'"
        summary = (
            f"{prefix}: it holds {commits} commit(s) at {head[:12]} that are not on the "
            "batch. They are preserved in place; nothing was discarded or deleted. Allow "
            "to resume this work in its own worktree, or leave it for a manual fold."
        )
        try:
            store = ApprovalStore(Path(self.settings.data_dir) / "approvals")
            for approval in store.pending():
                if str(getattr(approval, "summary", "")).startswith(prefix):
                    return {
                        "outcome": "already_surfaced",
                        "approval_id": approval.approval_id,
                    }
            request = {
                "kind": "other",
                "branch": branch or "cos/strand",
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
            approval, _ = store.submit(request, summary=summary[:500])
        except Exception as exc:
            self._audit(
                "strand_card_failed",
                task=getattr(task, "task_id", ""),
                branch=branch,
                error=f"{type(exc).__name__}: {exc}"[:300],
            )
            return {"outcome": "failed", "reason": f"{type(exc).__name__}: {exc}"[:300]}
        self._audit(
            "strand_card_surfaced",
            task=getattr(task, "task_id", ""),
            branch=branch,
            head=head,
            approval=approval.approval_id,
        )
        return {"outcome": "surfaced", "approval_id": approval.approval_id}

    # -- worktree slot -------------------------------------------------------

    def _stamp_build_host(self, *job_ids: str) -> None:
        """Record this manager's build team on each job record it dispatched.

        ``team.host`` is validated to a known build host when the settings load;
        an unknown host stamps nothing and is audited, because a guessed team
        would be worse than an unassigned job. A missing or unreadable record is
        audited and never fails the run: the job still has its dispatch.
        """
        host = str(getattr(self.settings, "host", "") or "").strip().lower()
        if host not in BUILD_HOSTS:
            self._audit("build_host_not_stamped", host=host, jobs=list(job_ids))
            return
        for job_id in dict.fromkeys(
            str(item or "").strip() for item in job_ids if str(item or "").strip()
        ):
            try:
                job = self._job_store().load(job_id)
            except Exception as exc:
                self._audit("build_host_unavailable", job=job_id, error=str(exc)[:300])
                continue
            if job.build_host == host:
                continue
            job.build_host = host
            job.updated_at = now_iso()
            try:
                self._job_store().save(job)
            except Exception as exc:
                self._audit("build_host_failed", job=job_id, error=str(exc)[:300])
                continue
            self._audit("build_host_stamped", job=job_id, host=host)

    def _claim_slot(self, job_id: str, worktree: Path) -> str:
        """Claim the job's worktree for this manager; "" or the refusal detail."""
        try:
            self._job_store().claim_slot(
                job_id, worktree, pid=os.getpid()
            )
        except TeamContractError as exc:
            self._audit(
                "slot_refused", job=job_id, worktree=str(worktree), error=str(exc)[:600]
            )
            return str(exc)
        self._audit(
            "slot_claimed", job=job_id, worktree=str(worktree), pid=os.getpid()
        )
        return ""

    def _heartbeat_slot(self, job_id: str | None) -> None:
        if not job_id:
            return
        try:
            self._job_store().heartbeat_slot(job_id)
        except Exception as exc:
            self._audit("slot_heartbeat_failed", job=job_id, error=str(exc)[:300])

    def _release_slot(self, job_id: str | None, reason: str) -> bool:
        """Free this job's slot; True only when a live claim was really freed."""
        if not job_id:
            return False
        try:
            freed = self._job_store().release_slot(job_id, reason)
        except Exception as exc:
            self._audit("slot_release_failed", job=job_id, reason=reason, error=str(exc)[:300])
            return False
        self._audit("slot_released", job=job_id, reason=reason, freed=freed)
        return bool(freed)

    def _launch_claim_store(self):
        """The shared launch claim, or the one beside the job records (job 267)."""
        if self.launch_claims is not None:
            return self.launch_claims
        from curator_team.launch_claim import LaunchClaimStore

        self.launch_claims = LaunchClaimStore(
            self.settings.data_dir / "jobs" / "claims"
        )
        return self.launch_claims

    def _refill_wiring(self) -> dict:
        """Job 284: is a refill launcher wired, and if not, why — said loudly.

        A manager built by hand (a direct fold script) that never wired a
        launcher folds correctly and then frees its slot into silence: the
        refill claims the next task, cannot launch it and hands the claim back
        with ``STALL_NO_LAUNCHER``. The live evidence is the Dell's Dec 11 fold
        of job 284, whose journal read "no refill launcher is wired on the
        dell; claim handed back, next pickup must dispatch".

        The wiring belongs in ``curator_team.fold_manager.fold_manager``, which
        wires it by default. This reads the wiring a manager was built with, so
        the fold can name a missing launcher before its first attempt, in the
        audit (``fold_refill_wiring``), the result step and the folded report.
        """
        host = str(getattr(self.settings, "host", "") or "mac").strip().lower()
        wired = self.refill_launcher is not None
        note = str(self.refill_note or "")
        if wired:
            reason = (
                f"a {type(self.refill_launcher).__name__} is wired for the {host}, "
                "so the slot this fold frees is dispatched in the same step"
            )
        else:
            reason = (
                f"NO refill launcher is wired on the {host}: this fold will free a "
                "slot and dispatch nothing (the refill journals no-launcher and "
                "hands the next claim back). Build the manager through "
                "curator_team.fold_manager.fold_manager(...), which wires the "
                "launcher by default"
            )
            if note:
                reason = f"{reason}; {note}"
        return {
            "wired": wired,
            "host": host,
            "launcher": type(self.refill_launcher).__name__ if wired else "",
            "note": note,
            "reason": reason,
        }

    def _refill_after_fold(
        self,
        result: ManagerResult,
        *,
        freed: bool,
        released_worktree: bool = False,
        released_session: bool = False,
        released_claim: bool = False,
    ) -> dict:
        """Job 267: fill the slot this fold freed, or journal the exact stall.

        The fold completion is the trigger: the next dispatchable approved task
        for this host is claim-checked (one owner) and launched through the
        wired ``manage()`` launcher. A fold that freed nothing, a full host, an
        app/iOS task that may not leave the Mac, no dispatchable candidate, a
        claim conflict and a failed launch are each a **named** decision in the
        manager journal and the report, never a silent idle slot. A dry run
        writes nothing and launches nothing.

        Job 282: ``freed`` is only the record's answer. ``released_worktree``,
        ``released_session`` and ``released_claim`` are the host truth this fold
        left (the removed worktree, the stopped session, the freed claim), so a
        fold that really freed a slot dispatches even when its record was
        interrupted/hand-sent and reads ``freed=False``.
        """
        # Dec 14 2026: this early return omitted quote/stall, so _folded
        # died KeyError: 'quote' on every fold and finish->clear->refill
        # never completed. Keep the full shape the caller indexes.
        return {"decision": "melisa-routed",
                "stall": "",
                "quote": "the freed slot refills through Melisa serve_cycle; "
                         "the driver orders no next Dan",
                "reason": "the freed slot refills through Melisa serve_cycle; the driver orders no next Dan"}
        from curator_team import refill as refill_decision
        from curator_team.ownership import claim_rows, marker_owners, unreadable_reason

        host = str(getattr(self.settings, "host", "") or "mac").strip().lower()
        freed_job = str(result.job_id or result.tracked_job_id or "")
        try:
            tasks = self._task_store()
            jobs = self._job_store()
            live_job_ids, _live_task_ids = jobs.live_claims()
            sessions = [
                {"host": host, "job_id": str(job_id)}
                for job_id in sorted(live_job_ids)
            ]
            # Job 277: the fold refill reads the same ownership the pickup does.
            # A task a launch marker or a claim ledger gives to another host is
            # a named skip; it is never dispatched here. The ledger is read
            # through the loop's own reader, so this is not a second format.
            try:
                from curator_team.online import UpdateLedger

                entries = UpdateLedger(
                    self.settings.data_dir / "updates" / "ledger.json"
                ).entries()
            except Exception:
                entries = {}
            host_owners = marker_owners(entries, now=self.clock())
            ledger_claims, claim_problems = claim_rows(
                self._launch_claim_store(), host=host, clock=self.clock
            )
            guard = None
            blocked = unreadable_reason(claim_problems)
            if blocked:

                def guard(task):
                    return blocked

            # Job 289: the launch-death blocker is queued on the same flag store
            # the loop notifies from, so an exhausted resume reaches Approvals.
            try:
                from curator_team.blockers import BlockerFlagStore

                blocker_store = BlockerFlagStore(
                    self.settings.data_dir / "blockers" / "flags.json"
                )
            except Exception:
                blocker_store = None

            outcome = refill_decision.refill_after_fold(
                host=host,
                freed=freed,
                freed_job=freed_job,
                freed_branch=str(result.branch or ""),
                tasks=list(tasks.all()),
                jobs=jobs,
                sessions=sessions,
                claims=self._launch_claim_store(),
                launcher=self.refill_launcher,
                launcher_note=self.refill_note,
                host_owners=host_owners,
                ledger_claims=ledger_claims,
                # Job 289: another host's live claim on the task is never this
                # host's duplicate dispatch. The claim store is read whole, so a
                # claim stamped on another host keeps its own host name.
                other_host_claims=self._launch_claim_store(),
                resume_launcher=self.refill_launcher,
                resume_journal=(
                    self.settings.data_dir
                    / "online"
                    / refill_decision.LAUNCH_DEATH_JOURNAL
                ),
                blockers=blocker_store,
                guard=guard,
                # Job 280: the local build evidence behind a building-here skip
                # is read from this host's own worktree root.
                worktree_root=self.settings.worktree_root,
                batch_worktree=self.batch_worktree,
                batch_branch=self.batch_branch,
                run=self._clearing_run,
                now=self.clock(),
                archive_path=(
                    self.settings.data_dir / "online" / refill_decision.ARCHIVE_NAME
                ),
                dry_run=bool(result.dry_run),
                released_worktree=released_worktree,
                released_session=released_session,
                released_claim=released_claim,
            )
        except Exception as exc:
            reason = (
                f"the fold of {freed_job or 'the job'} freed a slot, but the refill "
                f"decision could not be made ({type(exc).__name__}: {exc}), so "
                "nothing was launched"
            )
            usage = {"host": host, "used": 0, "cap": 0}
            outcome = {
                "at": now_iso(),
                "host": host,
                "slot": usage,
                "freed_job": freed_job,
                "task_id": "",
                "branch": "",
                "decision": "stalled",
                "stall": refill_decision.STALL_STORE_UNREADABLE,
                "reason": reason,
                "skips": [],
                "archived": [],
                "quote": refill_decision.quote(
                    host=host,
                    usage=usage,
                    freed_job=freed_job,
                    decision="stalled",
                    reason=reason,
                ),
            }
        slot = outcome.get("slot") if isinstance(outcome.get("slot"), dict) else {}
        # Job 284: the fold result journals yes/no, whatever the decision was.
        outcome["launcher_wired"] = self.refill_launcher is not None
        self._audit(
            "fold_refill",
            host=outcome.get("host"),
            launcher_wired=bool(outcome["launcher_wired"]),
            slot=f"{int(slot.get('used') or 0)}/{int(slot.get('cap') or 0)}",
            freed_job=freed_job,
            task=outcome.get("task_id"),
            branch=outcome.get("branch"),
            decision=outcome.get("decision"),
            stall=outcome.get("stall"),
            reason=outcome.get("reason"),
            released_worktree=bool(released_worktree),
            released_session=bool(released_session),
            released_claim=bool(released_claim),
            freed_from_host=bool(outcome.get("freed_from_host")),
            quote=outcome.get("quote"),
        )
        return outcome

    def _build_report(
        self, result: ManagerResult, outcome: str, detail: str, extra: dict
    ) -> dict:
        folded = outcome == "folded"
        report = {
            "task_id": result.task_id,
            "job_id": result.job_id,
            "tracked_job_id": result.tracked_job_id,
            "attempt": result.attempt,
            "worktree": result.worktree,
            "manager_pid": result.manager_pid,
            "started_at": result.started_at,
            "finished_at": result.finished_at,
            "seconds": result.seconds,
            "branch": result.branch,
            "base_sha": result.base_sha,
            "head_sha": result.head_sha,
            "test_count": result.test_count,
            "outcome": outcome,
            "state": FOLDED_JOB_STATE if folded else outcome,
            "verdict": "PASS" if folded else "FAIL",
            "blocker_code": result.blocker_code,
            "strand_adopted_head": result.strand_adopted_head,
            "summary": detail,
            "changed_paths": list(result.changed_paths),
            "tiered_verify": dict(result.tiered_verify or {}),
            "re_prompts": result.re_prompts,
            "folded": folded,
            "steps": list(result.steps),
            # Job 222: the measured prompt-ready wait, when one was observed.
            "prompt_ready": dict(result.prompt_ready or {}),
            "reported_at": now_iso(),
            "notification": None,
        }
        report.update(extra)
        return report

    def _report_markdown(self, report: dict) -> str:
        head = report.get("head_sha") or ""
        base = report.get("base_sha") or ""
        count = report.get("test_count")
        tracked = report.get("tracked_job_id") or report.get("job_id")
        lines = [
            f"## COS curator-manager — {tracked or report.get('task_id')}",
            "",
            f"- task: {report.get('task_id')}",
            f"- job: {tracked}",
        ]
        if report.get("tracked_job_id") and report.get("tracked_job_id") != report.get("job_id"):
            lines.append(f"- run job: {report.get('job_id')}")
        lines.extend(
            [
                f"- attempt: {report.get('attempt') if report.get('attempt') is not None else 'unknown'}",
                f"- worktree: `{report.get('worktree') or 'not recorded'}`",
                f"- manager pid: {report.get('manager_pid')}",
                f"- branch: `{report.get('branch')}`",
                f"- base: `{base[:12]}`",
                f"- head: `{head[:12]}`",
                f"- tests passed: {count if count is not None else 'none recorded'}",
                f"- outcome: {report.get('outcome')}",
                f"- timings: started {report.get('started_at') or 'unknown'}, "
                f"finished {report.get('finished_at') or 'unknown'}"
                f" ({report.get('seconds') if report.get('seconds') is not None else '?'}s)",
                f"- detail: {report.get('summary')}",
            ]
        )
        if report.get("changed_paths"):
            lines.append("- changed paths: " + ", ".join(report["changed_paths"][:10]))
        for step in report.get("steps") or []:
            lines.append(f"- {step.get('step')}: {step.get('detail')}")
        lines.append("")
        lines.append(
            "_Folded into the batch branch only; main was never touched._"
            if report.get("folded")
            else "_Nothing was merged or pushed._"
        )
        return "\n".join(lines)

    def _write_report(self, report: dict, *, name: str = "") -> str:
        directory = Path(self.reports_dir)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        name = name or (
            report.get("tracked_job_id")
            or report.get("job_id")
            or f"task-{report.get('task_id')}"
        )
        target = directory / f"{name}.md"
        target.write_text(self._report_markdown(report) + "\n", encoding="utf-8")
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        self._audit("report_written", path=str(target), outcome=report.get("outcome"))
        return str(target)

    def _notify(self, report: dict) -> dict:
        """A building update is app-only; nothing is ever texted (job 161).

        Job 147 removed the fold text; job 161 removed the rest. A fold, a
        failure, a timeout and every other terminal report is a building
        update: it belongs on the app's live status tile, and a job that
        stopped and needs the owner is the Approvals tab's card (job 160),
        never an iMessage. ``notifier`` is still accepted so an existing
        caller does not break, and is never called.
        """
        return {
            "outcome": "app_only",
            "reason": "building updates go to the app only; nothing is texted",
        }

    # -- helpers -------------------------------------------------------------

    def _refuse(self, result: ManagerResult, outcome: str, detail: str) -> ManagerResult:
        result.outcome = outcome
        result.ok = False
        result.refused = True
        result.error = detail
        self._note(result, outcome, detail)
        self._audit("refused", task=result.task_id, job=result.job_id, outcome=outcome, detail=detail)
        return result

    def _note(self, result: ManagerResult, step: str, detail: str) -> None:
        result.steps.append({"step": step, "detail": detail})

    def _limit(self, value, default: int, low: int, high: int, name: str) -> int | None:
        candidate = default if value is None else value
        if isinstance(candidate, bool) or not isinstance(candidate, int):
            return None
        if not low <= candidate <= high:
            return None
        return candidate

    def _tmux_env(self) -> dict[str, str]:
        env = safe_env()
        path = env.get("PATH") or "/usr/bin:/bin:/usr/sbin:/sbin"
        if not path.startswith(HOMEBREW_BIN + ":"):
            path = f"{HOMEBREW_BIN}:{path}"
        # Job 229: tmux is a POSIX program, so the PATH it gets is POSIX. A
        # Windows host cannot supply /usr/bin through its own PATH, so the
        # standard directories are appended when they are missing instead of
        # only being assumed when PATH is empty.
        for directory in ("/usr/bin", "/bin", "/usr/sbin", "/sbin"):
            if f":{directory}:" not in f":{path}:":
                path = f"{path}:{directory}"
        env["PATH"] = path
        return env

    def _suite_env(self, job_id: str | None = None) -> dict[str, str]:
        env = safe_env({"PYTHONPATH": "src"})
        path = env.get("PATH") or "/usr/bin:/bin"
        if not path.startswith(HOMEBREW_BIN + ":"):
            path = f"{HOMEBREW_BIN}:{path}"
        env["PATH"] = path
        if job_id:
            tmp = self._suite_tmp_dir(job_id)
            env["TMPDIR"] = env["TMP"] = env["TEMP"] = str(tmp)
            # pytest's own temp root is the same per-job dir, so basetemp and
            # tmp_path cleanup cannot walk into a worktree (job 483).
            env["PYTEST_DEBUG_TEMPROOT"] = str(tmp)
        return env

    def _cleanup_suite_tmp(self, job_id: str) -> None:
        """Remove this job's suite temp tree through the guarded cleanup.

        A path inside a live worktree or the batch checkout is refused by name
        and preserved (job 483); a late writer is retried by ``cleanup_tree``.
        A cleanup problem is audited, never raised into the run.
        """
        tmp = Path(self.settings.data_dir) / "tmp" / str(job_id or "manager")
        refused: list[str] = []
        batch = [self.batch_worktree] if self.batch_worktree is not None else []
        worktree_root = getattr(self.settings, "worktree_root", None)
        try:
            removed = tmp_cleanup.cleanup_tree(
                tmp,
                protected_roots=[worktree_root] if worktree_root is not None else [],
                batch_checkouts=batch,
                on_refuse=refused.append,
            )
        except OSError as exc:
            self._audit(
                "suite_tmp_cleanup_failed",
                job=job_id,
                path=str(tmp),
                error=str(exc)[:300],
            )
            return
        self._audit(
            "suite_tmp_cleanup",
            job=job_id,
            path=str(tmp),
            removed=bool(removed),
            refused=refused[:1],
        )

    def _suite_tmp_dir(self, job_id: str) -> Path:
        """A per-job suite temp dir outside every worktree (job 483).

        A suite cleanup that reached a live worktree deleted it on Dec 12. The
        temp root is therefore ``data_dir/tmp/<job>``, and a root that would
        sit inside a worktree or the batch checkout is refused by name and
        replaced with the host temp dir.
        """
        tmp = Path(self.settings.data_dir) / "tmp" / str(job_id or "manager")
        worktree_root = getattr(self.settings, "worktree_root", None)
        protected = [worktree_root] if worktree_root is not None else []
        batch = [self.batch_worktree] if self.batch_worktree is not None else []
        reason = tmp_cleanup.protected_reason(
            tmp, worktrees=protected, batch_checkouts=batch
        )
        if reason:
            fallback = Path(
                os.environ.get("TMPDIR") or os.environ.get("TEMP") or "/tmp"
            ) / f"cos-suite-{job_id}"
            self._audit(
                "suite_tmp_refused",
                job=job_id,
                path=str(tmp),
                reason=reason,
                fallback=str(fallback),
            )
            tmp = fallback
        try:
            tmp.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as exc:
            self._audit(
                "suite_tmp_failed", job=job_id, path=str(tmp), error=str(exc)[:300]
            )
        return tmp

    def _run(self, argv, *, cwd=None, timeout: int = 120, env=None) -> CommandResult:
        try:
            return self.runner.run(
                [str(item) for item in argv],
                cwd=str(cwd) if cwd is not None else None,
                timeout=timeout,
                env=dict(env) if env else None,
            )
        except Exception as exc:  # a broken runner must still produce a result
            return CommandResult(False, 126, "", f"runner error: {type(exc).__name__}: {exc}")

    def _audit(self, event: str, **detail) -> None:
        if getattr(self, "audit", None) is None:
            return
        try:
            self.audit.record(
                {
                    "kind": "team-manager",
                    "event": event,
                    "detail": json.dumps(detail, sort_keys=True, default=str)[:1500],
                }
            )
        except Exception:
            # Auditing must never take a run down with it.
            pass


def approval_request_for_task(task) -> dict:
    """The facts the manager states about its own job for the approval policy.

    The manager writes one feature branch, fast-forwards the batch branch and
    pushes that batch branch. It deletes nothing, moves no money, discloses no
    credential, and its one external message is the report iMessage to the
    owner. ``directed_by_owner`` is never set here: Curator does not direct work
    on the owner's behalf, so it cannot use the owner-directed exception.
    """
    return {
        "kind": "repository-write",
        "branch": str(getattr(task, "branch", "") or "").strip(),
        "requester": "curator",
        "scope": [str(path) for path in getattr(task, "allowed_paths", ()) or ()],
        "reversible": True,
        "money": False,
        "delete": False,
        "external_message": True,
        "external_call": False,
        "credential_disclosure": False,
        "directed_by_owner": False,
        "owner_imessage": True,
    }


def prompt_body(spec: dict, guidance: str = "") -> str:
    """The bounded job prompt, matching the shape Dan's handoff writes.

    ``guidance`` is a learned-skill block loaded for this job. It is reference
    material from an already verified job and is placed above the scope rules,
    which it never changes.
    """

    lines = [
        "# COS delegated job",
        "",
        f"- task: {spec.get('task_id')}",
        f"- project: {spec.get('project_id')}",
        f"- repository: {spec.get('repository')}",
        f"- base commit: {spec.get('base_sha')}",
        f"- branch (already checked out in this worktree): {spec.get('branch')}",
        "",
        COS_VISION,
        "",
        "## Goal",
        str(spec.get("goal") or ""),
        "",
        "## Acceptance",
        *[f"- {item}" for item in spec.get("acceptance") or ()],
        "",
    ]
    if guidance.strip():
        lines.extend([""] + guidance.strip().splitlines())
    lines.extend(
        [
            "",
            "## Allowed paths (only these may change)",
            *[f"- {item}" for item in spec.get("allowed_paths") or ()],
            "",
            "## Rules",
            "- Work only inside this worktree and only inside the allowed paths.",
            "- Do not create, edit or delete .env files, credentials or private keys.",
            "- Do not run git push, merge, rebase, reset, tag, or switch to a protected branch.",
            "- Commit your work on this branch as soon as the implementation is complete, before any long test run.",
            "- Run only the focused tests that cover your change; COS runs the focused verify on your committed work.",
        ]
    )
    # Vincent Dec 15 22:37 PT: Dan states an ETA before starting and
    # updates it in every progress reply; it shows on his slot tile.
    from curator_team.dan_eta import ETA_RULE

    lines.append(ETA_RULE)
    return "\n".join(lines).strip() + "\n"


def short_prompt(prompt_path: Path, title: str = "", goal: str = "") -> str:
    """The instruction typed into the Freebuff pane (Dec 13 22:34 PT).

    It names the actual job and its goal first: the old template was the
    same message for every job except the prompt path, and Freebuff
    refused it on the Dell as scripted/automated use (strike 15, job 558
    Dan never started). Each order now carries its own task.
    """
    head = " ".join(str(title or "").split())[:220]
    first = " ".join(str(goal or "").split())[:300]
    parts = []
    if head:
        parts.append(f"{head}.")
    if first:
        parts.append(first)
    parts.append(
        f"The full spec is in {prompt_path}; read it and complete that task "
        "inside this worktree, only inside its allowed paths. Commit on "
        "this branch as soon as the work is complete, run only the focused "
        "tests for your change, and do not push or merge."
    )
    # Vincent Dec 15 22:37 PT: ask for the ETA before the job starts,
    # in the typed order itself, not only in the spec file.
    from curator_team.dan_eta import ETA_ASK

    parts.append(ETA_ASK)
    return " ".join(parts)


def _dispatch_blocker_fields(job) -> dict:
    """The blocker fields a submitted job's last report carries, if any."""
    if not isinstance(job, dict):
        return {"blocker_code": "", "reason": "", "retryable": False}
    last: dict = {}
    reports = job.get("reports")
    if isinstance(reports, list):
        for report in reversed(reports):
            if isinstance(report, dict):
                last = report
                break
    retryable = job["retryable"] if "retryable" in job else last.get("retryable")
    return {
        "blocker_code": str(job.get("blocker_code") or last.get("blocker_code") or ""),
        "reason": str(job.get("reason") or last.get("reason") or ""),
        "retryable": bool(retryable),
    }


def verify_flake_reason(detail: str) -> str:
    """The named verify flake in ``detail``, or ``""`` for a real failure.

    Job 232: only the tmp audit-dir cleanup race is retryable — an OSError
    "Directory not empty" (errno 39) naming a temp path. An assertion, an
    import error or a collection failure is a real red and is never retried,
    so a genuine tests_failed is never masked.
    """
    text = detail or ""
    if not any(marker in text for marker in VERIFY_FLAKE_TMP_MARKERS):
        return ""
    for pattern in VERIFY_FLAKE_PATTERNS:
        if pattern in text:
            return pattern
    return ""


def count_passed_tests(output: str) -> int | None:
    """The number of passing tests a pytest -q run reported."""
    matches = TEST_COUNT_PATTERN.findall(output or "")
    return int(matches[-1]) if matches else None


def count_unittest_tests(output: str) -> int | None:
    """The number of tests a unittest run reported running (``Ran N tests``)."""
    match = UNITTEST_RAN_PATTERN.search(output or "")
    return int(match.group(1)) if match else None


def count_unittest_passed(output: str) -> int | None:
    """The tests a unittest run passed: ran minus its failures and errors."""
    ran = count_unittest_tests(output)
    if ran is None:
        return None
    failed = 0
    match = UNITTEST_FAILED_PATTERN.search(output or "")
    if match:
        for part in match.group(1).split(","):
            key, _, value = part.strip().partition("=")
            if key.strip() in {"failures", "errors"} and value.strip().isdigit():
                failed += int(value.strip())
    return max(ran - failed, 0)


def build_manager(
    settings: TeamSettings,
    curator,
    **kwargs,
) -> CuratorManager:
    """Convenience constructor used by the CLI and by the tests."""
    return CuratorManager(settings, curator, **kwargs)


__all__ = [
    "CommandResult",
    "CuratorManager",
    "EMPTY_START_TIMEOUT_SECONDS",
    "FOLDED_JOB_STATE",
    "HOMEBREW_BIN",
    "MAC_SERVICES",
    "ManagerResult",
    "PROTECTED_BRANCHES",
    "REFUSAL_OUTCOMES",
    "SubprocessRunner",
    "TMUX_SOCKET",
    "approval_request_for_task",
    "build_manager",
    "count_passed_tests",
    "count_unittest_passed",
    "count_unittest_tests",
    "VERIFY_UNAVAILABLE_OUTCOME",
    "default_health_check",
    "default_python",
    "prompt_body",
    "short_prompt",
]
