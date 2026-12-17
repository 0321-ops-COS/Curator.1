"""Clearing old work: stale tasks, mislabelled records and leftover worktrees.

Job 167 (Dec 9, 2026): clearing old jobs did not work. Three separate mechanisms
were broken, and each left debris behind:

1. **Stale tasks were skipped forever.** ``CuratorOnline.pickup`` skipped an
   approved task as soon as ``JobStore.by_task`` had a record for it, and nothing
   ever moved that task out of ``approved``. A task whose job had folded read
   ``approved`` for ever, so the loop logged "already dispatched as j-… (accepted)"
   every cycle (29 tasks, Dec 3-7) and cleared none of them.
2. **Blocked records outlived their job.** A first attempt whose non-interactive
   probe failed wrote ``blocked``; the manager then recovered through the
   interactive tmux session and the work folded, but the record only moved when
   the manager's own run rewrote the record it tracked. A record whose fold
   arrived another way stayed ``blocked`` while the work sat on the batch branch
   — and a record could read ``blocked`` while Dan was building in a live tmux
   session (job 128).
3. **A folded job kept its worktree.** ``CuratorManager._fold`` stopped the pane
   and released the slot but never removed the directory, so the worktree root
   kept one ``j-*`` directory per fold and every slot looked busy (job 138's
   ``j-489a6d6661cd`` re-clogged the Mac after the 126/127 leftovers were
   cleared by hand).

This module is the one clearing path. It resolves a task from the evidence its
job records carry, reconciles a mislabelled record to the live state (a live
slot claim, a live tmux session, a folded sibling attempt, the batch head), and
frees a folded job's leftover worktree — after checking that no live tmux
**server** sits in it. Job 95 is the reason for that check: the long-lived
``cos-test`` server keeps its cwd inside a worktree, and removing that worktree
poisons every later pane opened against the same server.

Rules kept here, because clearing that invents work is worse than no clearing:

* a task with pending work is never marked complete (job 151's two-direction
  rule): only a fold, or every attempt being abandoned, resolves a task, and a
  pending task wrongly reading complete is restored to ``approved``;
* the two-direction label audit (:func:`task_label_audit`) checks every task —
  done work reads complete, pending work reads approved — and is repeatable, so
  the loop runs it every cycle instead of relying on a hand count;
* nothing is ever deleted — a task is relabelled ``complete`` or ``cancelled``,
  a job record is relabelled ``folded`` or ``running``;
* the batch worktree is never removed, and neither is a worktree a live job or
  a live tmux server holds — those are reported and left in place.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import time

from curator_team.contracts import TERMINAL_STATES as JOB_TERMINAL_STATES
from curator_team.contracts import now_iso, parse_time
from curator_team.launch_claim import CLAIM_LIVE, RELEASE_CANCELLED, RELEASE_FOLDED
from curator_team.launch_death import reconcile_dead_slot
from curator_team.slot_sweep import sweep_slot_claims
from curator_team.store import SLOT_CLAIMED_STATES

# The actor every relabel is recorded under, so the history says who cleared it.
CLEARING_ACTOR = "curator-clear"
# The actor a label-audit correction is recorded under.
AUDIT_ACTOR = "curator-task-audit"

# A label the audit may correct. An owner's own ``cancelled``/``rejected`` is a
# decision, not a mislabel, so the audit never overrules it.
AUDIT_CORRECTABLE_STATES = frozenset(
    {"approved", "paused", "running", "interrupted", "blocked", "complete"}
)

# The batch checkout is a worktree too, and it is never a leftover.
BATCH_WORKTREE_ID = "j-dbafd76556bd"

# Job 230 -- the one directory name a folded job can leave behind on its own.
# A fold that could not finish removing the worktree (a Windows virtualenv is
# usually held open) leaves no ``.git`` and no tracked files: only the
# untracked ``.venv``. Two such leftovers made the Surface read full with
# nothing building and blocked job 224 on ``worktree_limit``.
FOLDED_LEFTOVER_CONTENTS = frozenset({".venv"})

# A job in these states has landed on the batch branch.
LANDED_STATES = frozenset({"folded", "accepted"})
# A job in these states left nothing behind; a task whose every attempt is here
# is abandoned rather than pending.
ABANDONED_STATES = frozenset({"cancelled", "rejected", "failed"})
# A record in these states may be a mislabel rather than the job's truth.
MISLABELLED_STATES = frozenset({"blocked", "failed", "interrupted"})
# Job 200: a record in one of these states may be a mislabel, a real verdict, or
# the 149 adapter's artifact (``failed``/``cancelled`` written while Dan builds).
# Live building evidence decides between them before any clear or cancel.
LIVE_REVISABLE_STATES = MISLABELLED_STATES | frozenset({"cancelled"})
# How recent a worktree write or a record history entry must be to count as
# "Dan is building right now". A build touches its worktree every few seconds;
# fifteen minutes is several missed polls, not one slow command.
LIVE_ACTIVITY_SECONDS = 900


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _ok(result: object) -> bool:
    return bool(getattr(result, "ok", False))


def _stdout(result: object) -> str:
    return str(getattr(result, "stdout", "") or "")


def _detail(result: object) -> str:
    return str(getattr(result, "detail", "") or "")


def _invoke(run, argv, **kwargs):
    """Call a runner given either as a callable or as an object with ``run``.

    The loop hands in its bound ``_run``; the manager hands in its own runner
    object. Both shapes are accepted so there is one clearing path.
    """
    method = run if not hasattr(run, "run") else run.run
    return method([str(item) for item in argv], **kwargs)


@dataclass(frozen=True)
class _Absent:
    """The shape ``_ok``/``_stdout``/``_detail`` read, for a command not present."""

    detail: str
    ok: bool = False
    stdout: str = ""


def _tmux(run, argv, **kwargs):
    """Run a tmux command, treating a host without tmux as having no server.

    Job 229: the Surface is Windows and runs its panes through the ConPTY lane;
    there is no ``tmux`` binary. ``subprocess`` therefore raised
    ``FileNotFoundError`` from ``free_folded_worktree`` and the whole
    ``job done`` failed at the last step, after the fold had already landed.
    A host with no tmux cannot have a live tmux pane, so the answer is the same
    empty result an absent socket directory already gives — not an exception.
    """
    try:
        return _invoke(run, argv, **kwargs)
    except OSError as exc:
        return _Absent(f"tmux is not available on this host: {exc}")


def _task_id(job) -> str:
    spec = getattr(job, "spec", {}) or {}
    return _text(spec.get("task_id")) if isinstance(spec, dict) else ""


def reports_of(job) -> list[dict]:
    reports = getattr(job, "reports", [])
    return [item for item in reports if isinstance(item, dict)] if isinstance(reports, list) else []


def latest_report(job) -> dict:
    for report in reversed(reports_of(job)):
        return report
    return {}


def _nested_task_ids(entry) -> set[str]:
    """Every task id one evidence/run entry names, at either level."""
    if not isinstance(entry, dict):
        return set()
    named: set[str] = set()
    for source in (entry, entry.get("evidence")):
        if isinstance(source, dict) and _text(source.get("task_id")):
            named.add(_text(source.get("task_id")))
    return named


def records_naming_task(records, task_id: str) -> list:
    """Every record that names one task anywhere it can be named.

    Job 148: a fold was only ever read from ``spec.task_id``. Job 75's record
    carried its task id in the report alone, so the pickup saw no job for the
    task and launched it again. The link is looked for in the spec, in every
    report and in every evidence or run entry, so one missing field cannot hide
    a task that already folded.
    """
    wanted = _text(task_id)
    if not wanted:
        return []
    return list(records_by_task(records).get(wanted, []))


def _named_task_ids(job) -> set[str]:
    named = {_task_id(job)} if _task_id(job) else set()
    for report in reports_of(job):
        if _text(report.get("task_id")):
            named.add(_text(report.get("task_id")))
    for entry in getattr(job, "evidence", []) or []:
        named |= _nested_task_ids(entry)
    for entry in getattr(job, "runs", []) or []:
        named |= _nested_task_ids(entry)
    named.discard("")
    return named


def records_by_task(records) -> dict[str, list]:
    """Job 453: index records by every task id they name, once per pass.

    Pickup judged ~141 approved tasks against ~700 records by rescanning
    every record (reports/evidence/runs) per task; that quadratic scan was
    most of the 53-89s pickup. One index pass, same naming rules.
    """
    index: dict[str, list] = {}
    for job in records or ():
        if job is None:
            continue
        for task_id in _named_task_ids(job):
            index.setdefault(task_id, []).append(job)
    return index


def job_folded(job) -> bool:
    """True only when the record itself shows the fold landed."""
    if str(getattr(job, "state", "")) == "folded":
        return True
    return any(report.get("folded") is True for report in reports_of(job))


# -- paths and evidence ------------------------------------------------------


def _norm(value) -> str:
    return os.path.realpath(os.path.expanduser(str(value)))


def same_path(left, right) -> bool:
    return _norm(left) == _norm(right)


def path_inside(path, parent) -> bool:
    child, root = _norm(path), _norm(parent)
    return child == root or child.startswith(root.rstrip(os.sep) + os.sep)


def is_batch_worktree(path, batch_worktree=None) -> bool:
    if batch_worktree is not None and same_path(path, batch_worktree):
        return True
    return Path(str(path)).name == BATCH_WORKTREE_ID


def is_folded_leftover(path) -> bool:
    """Whether one ``j-*`` directory is a fold's leftover, not a worktree.

    Job 230: a real worktree -- live, dirty or freshly created -- always carries
    its own ``.git`` entry and its files. A fold that could not finish removing
    the directory on Windows leaves the untracked virtualenv and nothing else.
    Only that exact shape is excused: no ``.git``, at least one entry, and every
    entry named ``.venv``. An empty directory still counts, because a build that
    has just created its worktree can look empty for a moment; nothing is
    deleted here either way -- the fold proof is still what frees a worktree.
    """
    item = Path(str(path or ""))
    if (item / ".git").exists():
        return False
    try:
        entries = list(item.iterdir())
    except OSError:
        return False
    if not entries:
        return False
    return {entry.name for entry in entries} <= FOLDED_LEFTOVER_CONTENTS


def worktree_slot_usage(worktree_root, batch_worktree=None) -> dict:
    """Which ``j-*`` directories count, and which folded leftovers do not.

    The paths are the proof a slot report can quote: a leftover excused by
    :func:`is_folded_leftover` is named in ``folded_leftovers`` instead of being
    silently dropped from the count.
    """
    usage: dict[str, list[str]] = {"counted": [], "folded_leftovers": []}
    try:
        entries = sorted(Path(str(worktree_root)).iterdir())
    except OSError:
        return usage
    for item in entries:
        if not item.is_dir() or not item.name.startswith("j-"):
            continue
        if is_batch_worktree(item, batch_worktree):
            continue
        bucket = "folded_leftovers" if is_folded_leftover(item) else "counted"
        usage[bucket].append(str(item))
    return usage


def count_job_worktrees(worktree_root, batch_worktree=None) -> int:
    """Directories under the worktree root that consume a worktree slot.

    Only ``j-*`` directories are job worktrees; anything else under the root is
    not a build slot. The batch checkout also lives under that same root on the
    Mac (``j-dbafd76556bd``) but it is the manager's own tree, not a slot.
    Counting it made the Mac read "(3/1)" and refuse every new job with nothing
    building (job 158), so only real job worktrees consume a slot.

    Job 230: a folded job's leftover (no ``.git``, only a ``.venv`` inside) is
    not a build slot either. Live and dirty worktrees always carry their
    ``.git`` and their files, so they always count.
    """
    return len(worktree_slot_usage(worktree_root, batch_worktree)["counted"])


# -- Job 458: one worktree/slot truth -----------------------------------------

# A job record in one of these states cannot prove a build by itself. Its
# ``j-*`` directory is *held*: preserved on disk, named with its evidence, and
# never counted as a build slot. A live claim heartbeat or a working pane keeps
# such a directory counted, so a real build is never made invisible.
HELD_SLOT_RECORD_STATES = JOB_TERMINAL_STATES | frozenset({"interrupted"})


@dataclass(frozen=True)
class HeldWorktree:
    """One ``j-*`` directory kept out of the slot count, with its evidence."""

    path: str
    job_id: str
    state: str = ""
    reason: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class SlotTruth:
    """The one slot count a launch and a preflight both read (job 458).

    ``counted`` is what can be building: a live claim heartbeat, a working
    pane, a live job record, or a directory nothing proves either way (an empty
    directory a build has just made, or an unreadable record). ``held`` is what
    is provably not building: a terminal, interrupted or folded record with no
    live claim and no working pane. A held directory is preserved on disk and
    never counted, so a stale tree cannot block a launch the loop just chose.
    """

    root: str
    counted: tuple[str, ...] = ()
    held: tuple[HeldWorktree, ...] = ()
    # Dec 15 22:10 PT: counted dirs proven not building (live record,
    # idle/dead pane past startup: Dan done, manage gating). They stay
    # in ``counted`` for the total holder bound, never in building cap.
    gating: tuple[str, ...] = ()

    @property
    def count(self) -> int:
        return len(self.counted)

    @property
    def building_count(self) -> int:
        return len(self.counted) - len(self.gating)

    def verdict(self, limit=None) -> str:
        """A plain sentence naming the count and every held directory."""
        text = f"{self.count} worktree slot(s) counted under {self.root}"
        if limit is not None:
            text += f" of {int(limit)}"
        if not self.held:
            return text + "; no directory is held"
        return text + "; " + ", ".join(
            f"{item.job_id} held ({item.reason})" for item in self.held
        )

    def to_dict(self) -> dict:
        return {
            "root": self.root,
            "count": self.count,
            "counted": list(self.counted),
            "gating": list(self.gating),
            "building_count": self.building_count,
            "held": [item.to_dict() for item in self.held],
        }


def _holder_for(holder, path: str) -> str:
    """The live slot claim that holds ``path``, or ``""``; never raises."""
    if holder is None:
        return ""
    try:
        return _text(holder(path))
    except Exception:
        return ""


def _working_at(working, path: str) -> bool:
    """True when a probe proves a working pane sits in ``path``; never raises."""
    if working is None:
        return False
    try:
        return bool(working(path))
    except Exception:
        return False



# Dec 14 2026 Surface blocked churn: the ConPTY lane has no tmux pane to
# capture, so _pane_kind always read "unknown" there. Two idle-done Dan
# (committed clean, final report, idle prompt in the session log) held
# worktree slots for ever while Melisa's pull read them as phantoms and
# ordered a new driver every cycle; each driver blocked worktree_limit
# and wrote another blocked record (1210 -> 1216 in minutes). The session
# log is the Surface pane transcript: an idle-prompt marker in its tail,
# a stale log, and a clean worktree are the sightless idle-done proof.
SIGHTLESS_IDLE_SECONDS = 180.0
# Dec 14 16:05 PT silent Dan (j-7b4450963d8b): finished, worktree clean,
# idle prompt in the log -- but post-finish ad/redraw spam pushed the
# prompt 16,552 bytes from EOF, past the old 16,384-byte tail window, so
# the tail classified "working" for ever and Melisa never reaped him;
# the slot read 3/3 while only 2 Dan worked. Scan a wide tail and let
# the LATEST marker decide (a transcript is not a pane: classify_pane's
# takeover-first priority would let an old takeover prompt from the
# session start veto a later idle prompt). The idle prompt must still
# sit near EOF: a Dan who resumed work after an idle prompt writes far
# past it, and that stale prompt must not reap him.
SIGHTLESS_TAIL_BYTES = 262144
SIGHTLESS_IDLE_PROMPT_MAX_TAIL = 65536


def sightless_idle_done(job_id, worktree, *, data_dir=None, now=None,
                        min_age=SIGHTLESS_IDLE_SECONDS, run=None):
    """Named idle-done evidence without pane sight, or ``None``.

    All three must hold: the ``fb-<job>`` session log tail shows
    Freebuff's idle prompt, the log has been quiet for ``min_age``
    seconds, and the worktree is git-clean (work saved, nothing to
    lose). A dirty worktree or a fresh log is never idle-done.
    """
    try:
        if not job_id or not worktree:
            return None
        base = Path(data_dir) if data_dir else Path(worktree).parent.parent
        log = base / "sessions" / f"fb-{job_id}.log"
        if not log.is_file():
            return None
        age = float(now if now is not None else time.time()) - log.stat().st_mtime
        if age < float(min_age):
            # Post-reap window: ending Dan writes to his log, so the
            # quiet-age proof lapses for min_age seconds and the slot
            # recounts (Dec 14 refill race). Melisa's reap journal is
            # persistent proof for this job; the clean-worktree and
            # idle-marker checks below still gate it.
            journal = base / "melisa-reap-journal.jsonl"
            reaped = False
            try:
                if journal.is_file():
                    reaped = f'"job_id": "{job_id}"' in journal.read_text(
                        encoding="utf-8", errors="replace")
            except OSError:
                reaped = False
            if not reaped:
                return None
        with open(log, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - SIGHTLESS_TAIL_BYTES))
            tail = handle.read().decode("utf-8", "replace")
        tail = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", " ", tail)
        from curator_team.takeover_ack import (
            IDLE_PROMPT_MARKERS, PICKER_MARKERS, TAKEOVER_MARKERS)
        folded = " ".join(tail.lower().split())
        def _latest(markers):
            return max((folded.rfind(marker) for marker in markers),
                       default=-1)
        idle_at = _latest(IDLE_PROMPT_MARKERS)
        if idle_at < 0:
            return None
        if idle_at < max(_latest(TAKEOVER_MARKERS),
                         _latest(PICKER_MARKERS)):
            return None
        if len(folded) - idle_at > SIGHTLESS_IDLE_PROMPT_MAX_TAIL:
            return None
        runner = run
        if runner is None:
            import subprocess as _subprocess
            runner = _subprocess.run
        out = runner(
            ["git", "-C", str(worktree), "status", "--porcelain"],
            capture_output=True, text=True, timeout=15, check=False,
        )
        if out.returncode != 0 or (out.stdout or "").strip():
            return None
        return {
            "job_id": str(job_id),
            "log_age_seconds": int(age),
            "reason": (
                f"sightless idle-done: session log quiet {int(age)}s with "
                "the idle prompt in its tail and a git-clean worktree "
                "(work saved); the slot is held/preserved, not counted"
            ),
        }
    except Exception:
        return None


def _pane_kind(job_id: str, worktree=None, data_dir=None,
               idle_min_age=SIGHTLESS_IDLE_SECONDS) -> str:
    """``idle`` / ``dead`` / ``other`` / ``unknown`` for a job's Dan pane.

    Dec 13 23:24 PT: idle dispatched worktrees counted toward the
    worktree limit, so every refill blocked worktree_limit and supply
    was consumed (Mac 639-641). Dec 13 23:42 PT: the same for a finished
    job whose session was already cleared (Mac 650) and for idle 607 --
    a live manager claim counted both, so refill 608 blocked at 3/3
    with one Dan actually working. A settled record whose pane is idle
    or gone is held (preserved, not counted) even while a claim lives.
    """
    # Sightless lane (Surface ConPTY): the session log is the pane.
    if worktree is not None and sightless_idle_done(
        job_id, worktree, data_dir=data_dir, min_age=idle_min_age
    ):
        return "idle"
    try:
        import shutil as _shutil
        import subprocess as _subprocess
        tmux = _shutil.which("tmux") or next(
            (c for c in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux",
                         "/usr/bin/tmux") if os.path.exists(c)), "tmux")
        out = _subprocess.run(
            [tmux, "-L", _tmux_socket_name(), "capture-pane", "-p",
             "-t", f"fb-{job_id}"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if out.returncode != 0:
            err = (out.stderr or "").lower()
            if "can't find" in err or "no server" in err or "no session" in err:
                return "dead"
            return "unknown"
        if not out.stdout.strip():
            # Dec 16 17:43 PT Mac: 6 blank resumed panes (stripped
            # capture 0 chars, node CPU 0) read "unknown", which
            # every layer counts building forever -- slot-full-
            # worktree building 6/6 beside seats 0/6. Blank is its
            # own kind; the age bound in slot_truth decides when it
            # stops counting building (young blank still builds).
            return "blank"
        from curator_team.takeover_ack import (
            KIND_IDLE_PROMPT,
            KIND_NOT_STARTED,
            classify_pane,
        )
        return (
            "idle"
            if classify_pane(out.stdout).kind
            in (KIND_IDLE_PROMPT, KIND_NOT_STARTED)
            else "other"
        )
    except Exception:
        return "unknown"


def _idle_done_pane(job_id: str) -> bool:
    return _pane_kind(job_id) == "idle"

def slot_truth(
    worktree_root,
    batch_worktree=None,
    *,
    holder=None,
    jobs=None,
    working=None,
) -> SlotTruth:
    """One slot count for the loop and the builder preflight (job 458).

    Dec 13, 2026: the online loop and Dan's preflight counted two different
    truths. The loop offered a launch to a host it read as free, and the
    preflight then counted a terminal ``j-*`` directory (``j-071e752d5714``,
    idle for days) and blocked the job instantly on ``worktree_limit``.

    Every countable ``j-*`` directory is judged by evidence, in this order:

    * a live slot claim holds it (``holder(path)``) — counted;
    * a probe proves a working pane sits in it (``working(path)``) — counted;
    * its job record reads a live state (dispatched, running, reported,
      retrying) — counted;
    * its job record reads a terminal, interrupted or folded state — **held**:
      preserved, named with that state, never counted;
    * no record, an unreadable record, or no record store at all — counted.
      An unknown is never turned into a free slot, and an empty directory a
      build has just made still counts (job 230).

    The batch checkout and a fold's ``.venv``-only leftover are handled by
    :func:`worktree_slot_usage`, so they are neither counted nor held.
    """
    usage = worktree_slot_usage(worktree_root, batch_worktree)
    counted: list[str] = []
    gating: list[str] = []
    held: list[HeldWorktree] = []

    def _is_gating(path, job_id, state, created_age,
                   updated_age=None) -> bool:
        # Proven not building: live-state record past startup whose
        # pane reads idle/dead (Surface: idle log quiet 45s+). A young
        # dispatch (pane not drawn yet) and an unknown pane build.
        # Dec 16 17:43 PT: a blank pane past the 180s wedge bound
        # (record stamp ~= pane age on the adopt/dispatch path) is
        # proven not building too -- resumed strands polled 263s
        # blank, settled session_not_ready, and held building 6/6
        # beside seats 0/6. Young blank (<180s) still builds.
        if state not in {"dispatched", "running", "reported", "retrying"}:
            return False
        if created_age is None or created_age < 60:
            return False
        kind = _pane_kind(
            job_id, worktree=path,
            data_dir=Path(worktree_root).parent,
            idle_min_age=45)
        if kind in ("idle", "dead"):
            return True
        return kind == "blank" and updated_age is not None \
            and updated_age > 180
    for path in usage["counted"]:
        job_id = Path(path).name
        if _working_at(working, path):
            counted.append(path)
            continue
        record, problem = _record_for(jobs, job_id)
        state = _text(getattr(record, "state", "")) if record is not None else ""
        _age = None
        _created_age = None
        if record is not None and not problem:
            try:
                from datetime import datetime, timezone
                _stamp = str(getattr(record, "updated_at", "") or "")
                _age = (datetime.now(timezone.utc)
                        - datetime.fromisoformat(_stamp.replace("Z", "+00:00"))
                        ).total_seconds()
            except Exception:
                _age = None
            try:
                from datetime import datetime, timezone
                _stamp = str(getattr(record, "created_at", "") or "")
                _created_age = (datetime.now(timezone.utc)
                        - datetime.fromisoformat(_stamp.replace("Z", "+00:00"))
                        ).total_seconds()
            except Exception:
                _created_age = None
        # Dec 14 2026 Surface refill race: Melisa reaps an idle-done Dan,
        # the manager harvests and stamps the record fresh, and the
        # age>180 gate below then recounts the directory while its slot
        # claim still lives -- the refill Melisa just ordered blocks
        # worktree_limit (12:40-12:41 PT, three drivers in a row). The
        # sightless idle-done proof (reap journal + idle prompt + clean
        # worktree) on a terminal/interrupted record is held at any
        # record age; a dispatched/running record never takes this path,
        # so a live or resumed Dan is never made invisible.
        if record is not None and not problem \
                and state in HELD_SLOT_RECORD_STATES:
            _ev = sightless_idle_done(
                job_id, path, data_dir=Path(worktree_root).parent)
            if _ev:
                held.append(
                    HeldWorktree(
                        path=path, job_id=job_id, state=state,
                        reason=(
                            f"{_ev['reason']}; record reads '{state}' "
                            "after the reap, so a fresh record stamp and "
                            "a still-live slot claim do not recount it"
                        ),
                    )
                )
                continue
        # Dec 15 2026 MELISA-PROOF 741: gate FAIL (tests_failed) settled
        # the job, Melisa reaped the finished pane, but the record still
        # read dispatched and the worktree counted for the full 180s age
        # gate; every cycle claimed 742 and released it slot-full-worktree.
        # A gate-fail report plus an idle/dead pane is settled proof now:
        # held/preserved, never counted, refill proceeds.
        if record is not None and not problem:
            _reports = [r for r in (getattr(record, "reports", None) or [])
                        if isinstance(r, dict)]
            _outcome = str((_reports[-1].get("outcome") if _reports else "")
                           or "")
            if _outcome in {"tests_failed", "blocked", "failed"}:
                _pane = _pane_kind(
                    job_id, worktree=path,
                    data_dir=Path(worktree_root).parent,
                )
                if _pane in ("idle", "dead"):
                    held.append(
                        HeldWorktree(
                            path=path, job_id=job_id, state=state,
                            reason=(
                                f"gate settled '{_outcome}' and pane "
                                f"{_pane}; directory preserved and not "
                                "counted, slot refills"
                            ),
                        )
                    )
                    continue
        if record is not None and not problem and _age is not None and _age > 180:
            # Settled + idle/dead pane (or terminal record) = held, even
            # while a manager claim lives: the directory is preserved for
            # fold/harvest, but it must not block refill (Mac 607/650).
            pane = _pane_kind(
                job_id, worktree=path,
                data_dir=Path(worktree_root).parent,
            )
            if state in HELD_SLOT_RECORD_STATES \
                    and pane in ("unknown", "blank"):
                pane = "dead"
            if pane in ("idle", "dead", "blank"):
                held.append(
                    HeldWorktree(
                        path=path, job_id=job_id, state=state,
                        reason=(
                            f"idle-done: pane {pane} and record settled "
                            f"{int(_age)}s; directory preserved and not counted"
                        ),
                    )
                )
                continue
        if _holder_for(holder, path):
            counted.append(path)
            if _is_gating(path, job_id, state, _created_age, _age):
                gating.append(path)
            continue
        if record is not None and not problem and state in HELD_SLOT_RECORD_STATES:
            held.append(
                HeldWorktree(
                    path=path,
                    job_id=job_id,
                    state=state,
                    reason=(
                        f"its job record reads '{state or 'unknown'}', no live claim "
                        "holds it and no working pane sits in it; the directory is "
                        "preserved and not counted"
                    ),
                )
            )
            continue
        counted.append(path)
        if _is_gating(path, job_id, state, _created_age, _age):
            gating.append(path)
    return SlotTruth(
        root=str(worktree_root), counted=tuple(counted), held=tuple(held),
        gating=tuple(gating)
    )


def _tmux_socket_name() -> str:
    """The socket the manager starts its panes on; one source of truth."""
    from curator_team.manager import TMUX_SOCKET

    return TMUX_SOCKET


def tmux_socket_dir() -> Path:
    """Where this host's tmux servers keep their sockets."""
    base = os.environ.get("TMUX_TMPDIR") or "/tmp"
    return Path(base) / f"tmux-{getattr(os, 'getuid', lambda: 0)()}"


def sweep_socket_paths(directory=None) -> list[Path]:
    """Every socket file under the tmux socket directory, sorted (job 285).

    The sweep listed the directory inline twice. One helper keeps the bounded
    incremental pass and a full operator pass reading the same sockets, and an
    unreadable directory is an empty list instead of an exception.
    """
    base = Path(directory) if directory is not None else tmux_socket_dir()
    try:
        return sorted(
            item for item in base.iterdir() if item.is_file() or item.is_socket()
        )
    except OSError:
        return []


def _sweep_socket_queue(directory, sockets):
    """The sockets this pass may open, in order (job 285).

    An explicit slice wins (the loop's bounded, rotated pass); a caller with no
    slice reads every socket, exactly as an operator's clear always has.
    """
    if sockets is not None:
        return [Path(item) for item in sockets]
    return sweep_socket_paths(directory)


# Job 285: a pass reuses the verdict for a session whose pane did not change.
# The cache is per loop process and bounded, so a long-running host cannot grow
# it without limit.
MAX_SWEEP_CACHE_KEYS = 200


def _trim_sweep_cache(cache: dict) -> None:
    """Keep the sweep cache bounded; the oldest entries go first."""
    if len(cache) <= MAX_SWEEP_CACHE_KEYS:
        return
    ordered = sorted(
        cache.items(), key=lambda item: float(item[1].get("at") or 0.0), reverse=True
    )
    keep = {key: value for key, value in ordered[:MAX_SWEEP_CACHE_KEYS]}
    cache.clear()
    cache.update(keep)


def tmux_server_hits(worktree, *, run, socket_dir=None) -> list[str]:
    """Every live tmux pane whose server cwd sits inside ``worktree``.

    The job's own session being gone proves nothing (job 95): a long-lived
    server keeps its cwd, and a later pane opened against that server inherits
    the removed directory. So the check is over every socket on this host, not
    just the manager's own.
    """
    directory = Path(socket_dir) if socket_dir is not None else tmux_socket_dir()
    hits: list[str] = []
    try:
        sockets = sorted(item for item in directory.iterdir() if item.is_file() or item.is_socket())
    except OSError:
        return hits
    for socket in sockets:
        listed = _tmux(
            run,
            (
                "tmux",
                "-S",
                str(socket),
                "list-panes",
                "-a",
                "-F",
                "#{session_name} #{pane_current_path}",
            ),
            timeout=10,
        )
        if not _ok(listed):
            continue
        for line in _stdout(listed).splitlines():
            name, _, current = line.strip().partition(" ")
            current = current.strip()
            if current and path_inside(current, worktree):
                hits.append(f"{socket.name}:{name or '(unnamed)'}")
    return hits


def session_alive(job_id: str, *, run) -> bool:
    """True while this job's own tmux session still exists."""
    done = _tmux(
        run,
        ("tmux", "-L", _tmux_socket_name(), "has-session", "-t", f"fb-{job_id}"),
        timeout=15,
    )
    return _ok(done)


def live_session_names(*, run) -> set[str] | None:
    """Every tmux session name on this host's manager socket in one call.

    Job 743 speed: a manager read checks dozens of blocked jobs, and one
    ``has-session`` subprocess per job cost ~1 s of the 2 s read budget. This
    returns the same live-session truth in one read-only tmux call. ``None``
    means tmux could not be listed (missing or unreadable), never an empty
    claim, so the caller can fall back to the per-job probe.
    """
    listed = _tmux(
        run,
        (
            "tmux",
            "-L",
            _tmux_socket_name(),
            "list-sessions",
            "-F",
            "#{session_name}",
        ),
        timeout=15,
    )
    if not _ok(listed):
        return None
    return {
        line.strip()
        for line in _stdout(listed).splitlines()
        if line.strip()
    }


# -- leaked suite sessions (job 241) -----------------------------------------

# A suite-spawned Dan session outlives the test that made it. On Dec 11, 2026
# three of them (fb-j-854381dd55a8, fb-j-a66a7a257e50, fb-j-36031c23d086) sat on
# the live socket with a deleted cwd, no job record and an idle pane after their
# manager was killed at 05:41 PT; the save-check server kept cwd ``/``. The
# sweep below is the production answer: it names each candidate with its source
# and age, and stops only record-less, deleted-cwd, idle ``fb-j-<id>`` sessions.
# A session with any job record, a dirty (or unreadable) worktree or a running
# process is a named skip and is never stopped. Job 471: a held worktree (a
# terminal, interrupted or folded record with no live claim) beside an idle or
# takeover pane is not work either, so its pane is reaped past the age threshold
# below while the worktree and its patch are preserved untouched. Job 474: a
# pane showing only Freebuff's own idle coding-task prompt is not work either,
# even while its ``node`` interface still runs.
LEAKED_SESSION_NAME = re.compile(r"^fb-j-[0-9a-f]{12}$")
# One print-safe delimiter, and the cwd last: the manager's tmux environment
# sets LC_ALL=C, which makes tmux render a literal tab as ``_`` (a tab format
# silently collapsed every field into one and the first live run listed
# nothing). ``|`` survives the C locale, and splitting with a max of four keeps
# a cwd that itself contains the delimiter intact.
SESSION_SWEEP_FORMAT = (
    "#{session_name}|#{session_created}|#{pane_current_command}"
    "|#{pane_dead}|#{pane_current_path}"
)
# A shell (or a dead pane) is an idle pane. Anything else is a builder still
# running and is never a leak.
IDLE_PANE_COMMANDS = frozenset(
    {"sh", "bash", "dash", "zsh", "fish", "ksh", "mksh", "csh", "tcsh", "tmux"}
)

# Job 458: Freebuff's concurrent-session limit opens a takeover prompt ("another
# session is already running", "take over this session"). The pane keeps a
# builder command in the foreground while it waits, so a command check alone
# read it as a working pane: the Dell's ``fb-j-af9dd0da57bb`` held a concurrent
# slot that way for days. The markers below classify that pane as a takeover,
# which is not work.
TAKEOVER_MARKERS = (
    "concurrent session",
    "another session",
    "session limit",
    "maximum number of sessions",
    "already has a session",
    "take over this session",
    "take over the session",
    # Dec 14 2026 Dell: Freebuff's new wording. Blocked panes fb-j-aaff86dc7e1c
    # and fb-j-17948bb8da82 sat on this prompt, were read as "working" (node,
    # no idle prompt), and were never reaped, holding the paid session while
    # Melisa refilled into the same prompt.
    "paid session is in use elsewhere",
    "take over to move it here",
    "enter: take over",
    "esc: back to draft",
)
# How many lines of a pane are read when classifying a non-idle pane.
TAKEOVER_CAPTURE_LINES = 40

# Job 474: Freebuff's interface is itself a ``node`` process, so a settled app
# keeps ``node`` in the foreground. With no chat running it draws its idle
# prompt, "Enter a coding task or / for commands", and the Dell's
# ``fb-j-804fe4dc5aba`` (interrupted, 7h), ``fb-j-f21dbc04efa7`` (interrupted,
# 4h) and three older held-clean orphans were skipped on every pass for that
# reason while the pane text showed only that prompt. The markers below name
# the idle prompt; the working markers name a pane that is really building, and
# any one of them keeps the pane alive.
FREEBUFF_IDLE_PROMPT_MARKERS = (
    "enter a coding task",
    "or / for commands",
    "/ for commands",
    "type a message",
)
FREEBUFF_WORKING_MARKERS = (
    "esc to interrupt",
    "ctrl+c to stop",
    "ctrl-c to stop",
    "working...",
    "working\u2026",
    "thinking...",
    "thinking\u2026",
    "running tool",
    "running command",
)
# A spinner is drawn as a braille or dotted glyph while Freebuff works.
FREEBUFF_WORKING_GLYPH = re.compile(r"[\u2800-\u28ff\u2234\u2731\u2733\u2736\u273b\u273d]")
# Dec 14 2026 16:03 PT Dell job 650: a dispatched Dan whose prompt was
# typed into Freebuff's welcome screen but never submitted (launch
# verification failed out_of_scope, claim released, no manager left).
# No idle placeholder is visible (the unsubmitted prompt replaces it)
# and no working indicator draws, so the pane read "working" for ever
# and held account-2's slot at a claimed 2/2 with 1 building. The
# welcome screen's own furniture (streak box, refer/invite, training
# note), two markers or more and no working indicator, names a
# not-started pane: Dan did no work in it, so clearing the pane past
# the idle-dispatched grace ages preserves the worktree/held directory
# and branch untouched and frees the slot for Melisa's refill.
FREEBUFF_WELCOME_MARKERS = (
    "day streak",
    "refer friends",
    "copy invite link",
    "may use data for ai training",
)


def _pane_text(run, socket, name: str) -> str:
    """The visible text of one pane, or ``""`` when it cannot be read."""
    captured = _invoke(
        run,
        (
            "tmux",
            "-S",
            str(socket),
            "capture-pane",
            "-p",
            "-t",
            name,
        ),
        timeout=10,
    )
    if not _ok(captured):
        return ""
    lines = _stdout(captured).splitlines()[-int(TAKEOVER_CAPTURE_LINES) :]
    return "\n".join(lines)


def _working_indicator(text: str) -> str:
    """The working indicator the pane draws, or ``""`` when it draws none.

    Job 474: the idle-prompt path below must never mistake a building pane for
    a settled one, so every spinner, working line and interrupt hint counts.
    """
    folded = " ".join(text.lower().split())
    for marker in FREEBUFF_WORKING_MARKERS:
        if marker in folded:
            return marker
    glyph = FREEBUFF_WORKING_GLYPH.search(text)
    return glyph.group(0) if glyph else ""


def _idle_prompt_classification(text: str) -> tuple[str, str]:
    """``(kind, note)`` for a pane that may show Freebuff's idle prompt.

    The prompt is the empty input box's placeholder: Freebuff replaces it with
    whatever the owner types, so a visible placeholder proves there is no
    unsent draft. A working indicator anywhere, or no prompt line at all, is
    ``working`` -- a pane with a draft or a running turn is never called idle.
    """
    if _working_indicator(text):
        return "working", ""
    for line in text.splitlines():
        folded = " ".join(line.lower().split())
        if not any(marker in folded for marker in FREEBUFF_IDLE_PROMPT_MARKERS):
            continue
        return (
            "idle-prompt",
            f"the pane shows Freebuff's idle coding-task prompt "
            f"('{line.strip()[:120]}') and no working indicator, which is not "
            "work",
        )
    return "working", ""


def _pane_classification(run, socket, name, commands) -> tuple[str, str]:
    """``(kind, note)`` for a pane whose command is not an idle shell.

    ``kind`` is ``takeover`` when the pane shows Freebuff's concurrent-session
    prompt, ``idle-prompt`` when it shows Freebuff's idle coding-task prompt
    with no working indicator and no unsent draft, else ``working``. An
    unreadable pane is ``working``: nothing is stopped on a pane the sweep
    could not read.
    """
    text = _pane_text(run, socket, name)
    folded = " ".join(text.lower().split())
    if not folded:
        return "working", ""
    for marker in TAKEOVER_MARKERS:
        if marker not in folded:
            continue
        line = next(
            (
                item.strip()
                for item in text.splitlines()
                if marker in " ".join(item.lower().split())
            ),
            "",
        )
        return (
            "takeover",
            f"the pane shows the concurrent-session takeover prompt "
            f"('{line[:120]}'), which is not work",
        )
    # Dec 14 2026 Dell: "Your free session ended, so the agent stopped
    # here" above the idle prompt is an error pane, not a finished Dan.
    # Named apart so the sweep/report say error, never building/done.
    if ("free session ended" in folded or "session ended" in folded) \
            and not _working_indicator(text):
        kind, note = _idle_prompt_classification(text)
        if kind == "idle-prompt":
            return (
                "session-ended",
                "the pane shows Freebuff's session-ended error above "
                "the idle prompt and no working indicator, which is "
                "not work",
            )
    # Dec 15 2026 Mac job 707: Dan finished, pane drew "End session"
    # with a non-placeholder input ("xx"), no working indicator. The
    # placeholder-only idle proof read it working for ever, the sweep
    # never reaped it and slot truth held Mac 3/3 with 2 building.
    # A working pane draws its interrupt hint instead of End session.
    if "end session" in folded and not _working_indicator(text):
        return (
            "session-ended",
            "the pane shows Freebuff's End session control and no "
            "working indicator, which is a finished Dan, not work",
        )
    # Dec 15 2026 Mac job 724: finished Dan, empty input box + Chat
    # footer, no End session/placeholder/working indicator.
    if not _working_indicator(text) and "chat:" in folded and "\u258d" in text:
        welcome = [
            marker for marker in FREEBUFF_WELCOME_MARKERS if marker in folded
        ]
        if len(welcome) < 2:
            return (
                "idle-prompt",
                "the pane shows Freebuff's empty input box and Chat footer "
                "with no working indicator, which is a finished Dan, not work",
            )
    if not _working_indicator(text):
        welcome = [
            marker for marker in FREEBUFF_WELCOME_MARKERS if marker in folded
        ]
        if len(welcome) >= 2:
            return (
                "not-started",
                "the pane shows Freebuff's welcome screen "
                f"('{welcome[0]}') with no working indicator, so Dan "
                "never started and the prompt was never submitted, "
                "which is not work",
            )
    return _idle_prompt_classification(text)


# Job 471: a held worktree is not work either. A session whose record reads a
# terminal, interrupted or folded state, whose worktree still exists clean, no
# live claim names and whose pane is idle or a takeover prompt kept holding a
# Freebuff concurrent slot for ever: the Dell's ``fb-j-804fe4dc5aba``
# (interrupted, 6h), ``fb-j-af9dd0da57bb`` (interrupted, 5h) and
# ``fb-j-f21dbc04efa7`` (interrupted, 3h) were each named "worktree-held still
# exists and clean" and skipped every pass. The pane is reaped once it is past
# this age; the held worktree and its patch are preserved untouched and named
# as the evidence.
HELD_PANE_REAP_MIN_AGE_SECONDS = 3600
# Dec 13 22:40 PT: a finished Dan at the idle prompt (or on the takeover
# prompt) with a terminal record and a clean held worktree holds the
# Freebuff paid session; keeping its pane 3600s starved Dell refill
# (556/557/558 idle, 581/582 blocked concurrent_limit). Such a pane is
# proven done, so it is reaped after a short grace, not an hour.
IDLE_TERMINAL_PANE_REAP_MIN_AGE_SECONDS = 120
# Dec 14 2026 Dell sustained 2/2: a dispatched Dan that finished (idle
# prompt) or errored (session ended) kept its pane because the record
# still read dispatched; the pane held the account's concurrent session
# and heat, the next Dan hit the takeover prompt, and refill churned.
# Such a pane is cleared once the session is this old, the record has
# been settled this long, and the worktree is clean (committed work and
# the branch are preserved; only the pane goes). A dirty worktree, a
# working pane, a takeover prompt (the ack pass owns it) or a fresh
# record is never cleared here.
IDLE_DISPATCHED_PANE_REAP_MIN_AGE_SECONDS = 120
IDLE_DISPATCHED_RECORD_STALE_SECONDS = 90
# Dec 14 2026 14:53 PT Dell wedge: job 554's idle dispatched pane sat
# 77m on account-6 because its worktree had been moved to
# worktrees-held/ and its .git pointer named a pruned gitdir, so
# `git status` was unreadable (clean=None) and the clean-only rule
# skipped it for ever; the account-lease guard then saw a live Dan on
# account-6 and held every refill (1/2, supply 12). Killing a pane
# deletes nothing on disk: the held directory (committed or not) and
# the branch stay exactly where they are. So an idle/session-ended
# dispatched pane whose worktree state is unreadable or whose cwd is
# gone is still reaped once session and record are both this old --
# far past any transient git failure -- while a readable dirty
# worktree and a working pane are still never cleared here.
IDLE_DISPATCHED_UNREADABLE_REAP_SECONDS = 1800


def _orphan_reason(
    record_state: str, cwd: str, pane_note: str, age: str, source: str
) -> str:
    """The plain reason one orphan session is stopped, naming its evidence."""
    if record_state:
        return (
            f"orphan: job record reads '{record_state}', its worktree {cwd} is "
            f"gone, no live claim names it{pane_note}; created {age} ago on "
            f"{source}"
        )
    return (
        f"record-less, deleted cwd {cwd}, idle pane{pane_note}; created {age} ago "
        f"on {source}"
    )


def _held_orphan_reason(
    record_state: str, cwd: str, pane_note: str, age: str, source: str
) -> str:
    """The reason one held-worktree orphan pane is stopped, naming its evidence.

    Job 471: the worktree stays exactly where it is, patch included; only the
    pane that holds no work is reaped, and the reason says so.
    """
    return (
        f"orphan pane: job record reads '{record_state}' and its held worktree "
        f"{cwd} exists clean, preserved untouched with its patch, no live claim "
        f"names it{pane_note}; created {age} ago on {source}"
    )


def _plain_age(seconds: float) -> str:
    """An age a person can read, from seconds."""
    total = int(max(0.0, float(seconds)))
    if total < 90:
        return f"{total}s"
    if total < 5400:
        return f"{total // 60}m"
    if total < 172800:
        return f"{total // 3600}h"
    return f"{total // 86400}d"


@dataclass(frozen=True)
class SessionSweepEntry:
    """One ``fb-j`` session the sweep saw, and what it did about it.

    ``action`` is ``stopped`` (the only action that kills), ``would_stop`` (a
    dry run), ``skipped`` (named, never touched) or ``failed`` (the kill did not
    take; the session is still alive and is reported as such).
    """

    session: str
    job_id: str
    socket: str
    cwd: str
    source: str
    age_seconds: float
    age: str
    action: str
    reason: str
    # Job 458: the record state that made this session an orphan, when it has
    # one. ``""`` is the record-less leak job 241 sweeps.
    record_state: str = ""

    @property
    def leaked(self) -> bool:
        return self.action in {"stopped", "would_stop"}

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class SessionSweepReport:
    """One sweep: every candidate, the sockets it could not read, and the count.

    ``deferred`` names the sockets this pass did not open (a bounded, incremental
    sweep, job 285) and ``cached`` counts the sessions whose unchanged verdict
    was reused instead of probed again.
    """

    observed_at: str
    socket_dir: str
    dry_run: bool = False
    entries: tuple[SessionSweepEntry, ...] = ()
    unreadable: tuple[str, ...] = ()
    deferred: tuple[str, ...] = ()
    cached: int = 0

    @property
    def stopped(self) -> tuple[SessionSweepEntry, ...]:
        return tuple(entry for entry in self.entries if entry.action == "stopped")

    @property
    def would_stop(self) -> tuple[SessionSweepEntry, ...]:
        return tuple(entry for entry in self.entries if entry.action == "would_stop")

    @property
    def leaked(self) -> tuple[SessionSweepEntry, ...]:
        return tuple(entry for entry in self.entries if entry.leaked)

    @property
    def skipped(self) -> tuple[SessionSweepEntry, ...]:
        return tuple(
            entry for entry in self.entries if entry.action in {"skipped", "failed"}
        )

    @property
    def failed(self) -> tuple[SessionSweepEntry, ...]:
        return tuple(entry for entry in self.entries if entry.action == "failed")

    def slot_note(self) -> str:
        """A leaked session holds no build slot; the count says so.

        Job 458: a reaped orphan may still have a job record (terminal,
        interrupted or folded), so the note only claims what is true of every
        leaked session: no live claim, no worktree, no slot.
        """
        if not self.leaked:
            return "no leaked fb-j session holds a build slot"
        names = ", ".join(entry.session for entry in self.leaked[:5])
        recorded = any(entry.record_state for entry in self.leaked)
        what = (
            "hold a dead record and no worktree slot"
            if recorded
            else "hold no job record and no worktree slot"
        )
        return (
            f"{len(self.leaked)} leaked fb-j session(s) {what}: {names}; they "
            "are named here and never counted as a build slot"
        )

    def summary(self) -> str:
        verb = "would be stopped" if self.dry_run else "stopped"
        parts = [
            f"{len(self.leaked)} leaked fb-j session(s) {verb}",
            f"{len(self.skipped)} named skip(s)",
        ]
        if self.unreadable:
            parts.append(f"{len(self.unreadable)} unreadable socket(s)")
        if self.deferred:
            parts.append(f"{len(self.deferred)} socket(s) deferred to the next pass")
        if self.cached:
            parts.append(f"{self.cached} unchanged session(s) reused from cache")
        return (
            f"swept {self.socket_dir} at {self.observed_at}: "
            + ", ".join(parts)
            + f"; {self.slot_note()}"
        )

    def to_dict(self) -> dict:
        return {
            "at": self.observed_at,
            "socket_dir": self.socket_dir,
            "dry_run": self.dry_run,
            "entries": [entry.to_dict() for entry in self.entries],
            "unreadable": list(self.unreadable),
            "stopped": [entry.session for entry in self.stopped],
            "would_stop": [entry.session for entry in self.would_stop],
            "skipped": [entry.session for entry in self.skipped],
            "failed": [entry.session for entry in self.failed],
            "deferred": list(self.deferred),
            "cached": self.cached,
            "slots": self.slot_note(),
        }


def _pane_rows(run, socket) -> tuple[list[tuple[str, str, str, str, str]], str]:
    """Every pane on one socket, or ``( [], problem )`` when it cannot be read."""
    listed = _invoke(
        run,
        ("tmux", "-S", str(socket), "list-panes", "-a", "-F", SESSION_SWEEP_FORMAT),
        timeout=10,
    )
    if not _ok(listed):
        return [], _detail(listed) or "list-panes failed"
    rows: list[tuple[str, str, str, str, str]] = []
    for line in _stdout(listed).splitlines():
        fields = line.split("|", 4)
        if len(fields) < 5:
            continue
        name, created, command, dead, cwd = (field.strip() for field in fields)
        rows.append((name, created, cwd, command, dead))
    return rows, ""


def _worktree_state(run, cwd: str) -> tuple[bool | None, str]:
    """``(clean, text)`` for an existing worktree; uncertainty is never a stop.

    ``clean`` is None when the state could not be read, so nothing is reaped on
    a guess (job 471).
    """
    status = _invoke(run, ("git", "-C", cwd, "status", "--porcelain"), timeout=15)
    if not _ok(status):
        return None, "its state could not be read"
    if _stdout(status).strip():
        return False, "it is dirty (uncommitted changes)"
    return True, "it is clean"


def _record_for(jobs, job_id: str):
    """``(record, problem)`` for one job id; a missing record is not a problem."""
    if jobs is None:
        return None, ""
    try:
        return jobs.load(job_id), ""
    except Exception as exc:  # the store shapes a missing record as a contract error
        text = str(exc)
        if "not found" in text:
            return None, ""
        return None, text or type(exc).__name__


def _claims_for_sweep(claims) -> tuple[list, str]:
    """Every readable launch claim, or the reason none may be trusted (job 250).

    The 241 sweep must never stop the Dan a live claim holds. An unreadable
    claim store is a named problem, not an empty one: a claimed session could be
    hiding behind it, so nothing is stopped on that guess.
    """
    if claims is None:
        return [], ""
    try:
        if hasattr(claims, "read_all_strict"):
            # A corrupt claim file must not be skipped: the claim it hides
            # could be the live one holding this session.
            items = claims.read_all_strict()
        else:
            items = claims.all() if hasattr(claims, "all") else list(claims)
        return list(items), ""
    except Exception as exc:
        return [], str(exc) or type(exc).__name__


def _live_claim_for(claims, job_id: str, cwd: str):
    """The live launch claim that names this session, or None (job 250).

    A claim names its session by the job it launched once the builder has minted
    it; a claim from before job 250 has no job id, so its recorded worktree is
    the second proof. Either match holds the session.
    """
    for claim in claims:
        if str(getattr(claim, "state", "")) != CLAIM_LIVE:
            continue
        if str(getattr(claim, "job_id", "") or "") == job_id:
            return claim
        worktree = str(getattr(claim, "worktree", "") or "")
        if worktree and cwd and worktree == cwd:
            return claim
    return None


def sweep_leaked_sessions(
    *,
    run,
    jobs=None,
    claims=None,
    socket_dir=None,
    now=None,
    dry_run: bool = False,
    sockets=None,
    deadline=None,
    clock=None,
    cache=None,
    cache_ttl: float = 0.0,
) -> SessionSweepReport:
    """List leaked ``fb-j`` sessions and stop only the provably dead ones.

    Every socket in ``socket_dir`` is read (``list-panes -a``) and every session
    whose name is ``fb-j-<12 hex>`` is classified. A session is stopped only when
    all of these hold: no live launch claim names it (job 250), its cwd no
    longer exists, and every pane is idle (a shell or dead) or shows a
    concurrent-session takeover prompt. A session a live claim holds — the
    claimed-live case of job 247, whose Dan vanished mid-build three times — a
    session with a live record (dispatched, running, reported, retrying), a
    dirty or unreadable worktree, or a working process or draft is a named skip,
    and a dry run stops nothing.

    Job 471: a session whose record reads a terminal, interrupted or folded
    state is an orphan even when its worktree still exists clean, once no live
    claim names it, its pane is idle or a takeover prompt and it is past
    ``HELD_PANE_REAP_MIN_AGE_SECONDS``. Its pane is reaped and the held worktree
    and patch are left exactly where they are, named as the evidence (the Dell's
    ``fb-j-804fe4dc5aba`` interrupted 6h, ``fb-j-af9dd0da57bb`` interrupted 5h
    and ``fb-j-f21dbc04efa7`` interrupted 3h each held a Freebuff concurrent slot
    that way). A recent session stays a named skip.

    Job 474: a pane whose visible text is Freebuff's own idle coding-task
    prompt, with no working indicator and no unsent draft, is idle even though
    its ``node`` interface still runs. On the Dell, ``fb-j-804fe4dc5aba``
    (interrupted, 7h), ``fb-j-f21dbc04efa7`` (interrupted, 4h) and three older
    held-clean orphans each held a concurrent slot that way. A pane that draws
    a working indicator (a spinner, "working", "thinking", an interrupt hint)
    or has replaced the placeholder with typed text is still a working pane and
    is never stopped.

    Job 458: a session whose job record reads a terminal, interrupted or folded
    state is an *orphan* once its worktree is gone, no live claim names it and
    its pane is idle or a takeover prompt. The loop's clearing pass reaps it and
    names the record state as evidence. The Dell kept three such sessions
    (``fb-j-804fe4dc5aba`` interrupted, ``fb-j-af9dd0da57bb`` interrupted on a
    takeover prompt, ``fb-j-f21dbc04efa7`` a supervisor that exited on an ad
    block) for days, holding concurrent slots with nothing building. A socket or claim store that cannot
    be read is named and contributes no stop. The report carries the source and
    age of every entry and never counts a leaked session as a build slot.

    Job 285: the scan is bounded. ``sockets`` is the explicit slice this pass
    may open, ``deadline`` (with ``clock``) stops it before the dispatch reserve,
    and a ``cache`` with ``cache_ttl`` reuses a skipped session's verdict while
    its pane rows are unchanged. A full operator sweep passes none of them and
    reads every socket exactly as before.
    """
    moment = float(now if now is not None else time.time())
    clock = clock or time.time
    directory = Path(socket_dir) if socket_dir is not None else tmux_socket_dir()
    claim_list, claim_problem = _claims_for_sweep(claims)
    entries: list[SessionSweepEntry] = []
    unreadable: list[str] = []
    queue = _sweep_socket_queue(directory, sockets)
    deferred: list[str] = []
    cached_count = 0
    for index, socket in enumerate(queue):
        # Job 285: one slow socket can cost minutes. The deadline is read while
        # scanning (not before the first listing), so the bound is real.
        if deadline is not None and float(clock()) >= float(deadline):
            deferred.extend(str(item.name or item) for item in queue[index:])
            break
        rows, problem = _pane_rows(run, socket)
        source = f"tmux socket {socket.name or socket}"
        if problem:
            unreadable.append(f"{socket.name or socket}: {problem}")
            continue
        sessions: dict[str, list[tuple[str, str, str, str, str]]] = {}
        for row in rows:
            sessions.setdefault(row[0], []).append(row)
        for name, panes in sessions.items():
            if not LEAKED_SESSION_NAME.match(name):
                # Never a candidate: the sweep only speaks for suite-shaped
                # ``fb-j-<id>`` sessions, so an owner's own session is invisible
                # to it even if its pane matches every leak shape.
                continue
            job_id = name[len("fb-"):]
            created = 0.0
            try:
                created = float(panes[0][1])
            except (TypeError, ValueError):
                created = 0.0
            age_seconds = max(0.0, moment - created) if created else 0.0
            age = _plain_age(age_seconds) if created else "unknown"
            cwd = panes[0][2]
            commands = {pane[3] for pane in panes if pane[3]}
            dead = all(pane[4] == "1" for pane in panes)
            idle = dead or (bool(commands) and commands <= IDLE_PANE_COMMANDS)
            record_state = ""
            signature = "|".join(
                [socket.name or str(socket)] + ["/".join(pane) for pane in panes]
            )

            def entry(action: str, reason: str) -> SessionSweepEntry:
                made = SessionSweepEntry(
                    session=name,
                    job_id=job_id,
                    socket=str(socket),
                    cwd=cwd,
                    source=source,
                    age_seconds=age_seconds,
                    age=age,
                    action=action,
                    reason=reason,
                    record_state=record_state,
                )
                if isinstance(cache, dict):
                    cache[name] = {
                        "signature": signature,
                        "at": moment,
                        "action": action,
                        "entry": asdict(made),
                    }
                    _trim_sweep_cache(cache)
                return made

            # Job 285: an unchanged session keeps its previous verdict. Only a
            # skipped session is reused: a stopped or would-stop session is
            # acted on, so it must be read again.
            held = cache.get(name) if isinstance(cache, dict) else None
            if (
                isinstance(held, dict)
                and float(cache_ttl or 0.0) > 0
                and held.get("signature") == signature
                and held.get("action") == "skipped"
                and isinstance(held.get("entry"), dict)
                and moment - float(held.get("at") or 0.0) <= float(cache_ttl)
            ):
                entries.append(SessionSweepEntry(**held["entry"]))
                cached_count += 1
                continue

            if claim_problem:
                entries.append(
                    entry(
                        "skipped",
                        f"the launch claims could not be read ({claim_problem}); a "
                        "claimed session could be live here, so nothing is stopped "
                        "on an unreadable claim",
                    )
                )
                continue
            claimed = _live_claim_for(claim_list, job_id, cwd)
            if claimed is not None:
                name_label = str(
                    getattr(claimed, "label", "")
                    or getattr(claimed, "owner", "")
                    or "an unknown launcher"
                )
                by = (
                    "by its job id"
                    if str(getattr(claimed, "job_id", "") or "") == job_id
                    else f"by its worktree {cwd}"
                )
                since = str(getattr(claimed, "claimed_at", "") or "")
                entries.append(
                    entry(
                        "skipped",
                        f"claimed-live: a live launch claim for task "
                        f"'{getattr(claimed, 'task_id', '')}' ({name_label}) names "
                        f"this session {by}"
                        + (f" since {since}" if since else "")
                        + "; a claimed live session is never swept",
                    )
                )
                continue
            live_idle_candidate = False
            record, record_problem = _record_for(jobs, job_id)
            if record_problem:
                entries.append(
                    entry(
                        "skipped",
                        f"the job store could not be read for {job_id} "
                        f"({record_problem}); nothing is stopped on an unreadable record",
                    )
                )
                continue
            if record is not None:
                state = str(getattr(record, "state", "") or "unknown")
                # Job 458: a record in a live state is a build, and stays. A
                # record that is terminal, interrupted or folded proves the
                # opposite: the job is over, so the session is an orphan once
                # its worktree is gone, no live claim names it, and the pane
                # is not working. Its state is quoted on every later reason.
                if state not in HELD_SLOT_RECORD_STATES:
                    # Idle/error dispatched pane (see constants above):
                    # clear only on pane sight + clean worktree + ages.
                    kind, note = ("working", "")
                    if not idle and cwd:
                        # Pane sight does not need the cwd to exist: a
                        # moved/pruned worktree must not make an idle
                        # pane read as working for ever (job 554 wedge).
                        kind, note = _pane_classification(
                            run, socket, name, commands)
                    record_age = _age_seconds(
                        str(getattr(record, "updated_at", "") or ""),
                        now=moment)
                    if kind in ("idle-prompt", "session-ended",
                                "not-started") \
                            and age_seconds >= \
                            IDLE_DISPATCHED_PANE_REAP_MIN_AGE_SECONDS \
                            and record_age is not None \
                            and record_age >= \
                            IDLE_DISPATCHED_RECORD_STALE_SECONDS:
                        if Path(cwd).exists():
                            clean, worktree_text = _worktree_state(
                                run, cwd)
                        else:
                            clean, worktree_text = (
                                None, "its worktree is gone")
                        unreadable_old = (
                            clean is None
                            and age_seconds
                            >= IDLE_DISPATCHED_UNREADABLE_REAP_SECONDS
                            and record_age
                            >= IDLE_DISPATCHED_UNREADABLE_REAP_SECONDS)
                        # A not-started pane did no work in its
                        # worktree: killing the pane deletes nothing
                        # on disk, so the 1800s unreadable wedge bound
                        # does not apply -- the grace ages above plus
                        # the claimed-live guard are the proof.
                        if clean or unreadable_old or kind == "not-started":
                            evidence = (
                                "is clean, so committed work is"
                                if clean else
                                f"({worktree_text}) and Dan never "
                                f"started in it, so the directory and "
                                f"branch are"
                                if kind == "not-started" else
                                f"state is unreadable/gone "
                                f"({worktree_text}) past the "
                                f"{IDLE_DISPATCHED_UNREADABLE_REAP_SECONDS}s"
                                f" wedge bound, and the directory and "
                                f"branch are")
                            reason = (
                                f"idle-dispatched: job {job_id} reads "
                                f"{state} but {note}; its worktree {cwd} "
                                f"{evidence} preserved untouched and "
                                f"only the pane is cleared, freeing the "
                                f"account's concurrent session for "
                                f"Melisa's refill "
                                f"({source}, session age {age})"
                            )
                            if dry_run:
                                entries.append(entry(
                                    "would_stop",
                                    reason + "; a dry run stops nothing"))
                                continue
                            killed = _invoke(
                                run,
                                ("tmux", "-S", str(socket),
                                 "kill-session", "-t", name),
                                timeout=15,
                            )
                            if not _ok(killed):
                                entries.append(entry(
                                    "failed",
                                    "kill-session failed "
                                    f"({_detail(killed) or 'no detail'}); "
                                    "the session is still alive"))
                                continue
                            verify = _invoke(
                                run,
                                ("tmux", "-S", str(socket),
                                 "has-session", "-t", name),
                                timeout=15,
                            )
                            if _ok(verify):
                                entries.append(entry(
                                    "failed",
                                    "kill-session returned but the "
                                    "session is still alive; it is "
                                    "reported, not claimed stopped"))
                                continue
                            record_state = state
                            entries.append(entry("stopped", reason))
                            continue
                    if state in {"dispatched", "running"} and not (
                            record_age is not None
                            and record_age
                            < IDLE_DISPATCHED_RECORD_STALE_SECONDS):
                        # Mac fall-through: live_idle_candidate path below
                        # (idle-prompt/takeover + clean + >=300s) decides.
                        # Dell fresh-record guard: a record updated inside
                        # the stale window is never cleared, however old
                        # the pane is.
                        pass
                    else:
                        entries.append(
                            entry(
                                "skipped",
                            f"live-record: job {job_id} still has a record reading "
                            f"{state} (created "
                            f"{getattr(record, 'created_at', 'unknown')}); "
                            "a session with a live record is never swept "
                            "unless its pane is proven idle/session-ended "
                            "with a clean worktree past the grace ages",
                            )
                        )
                        continue
                    record_state = state
                    live_idle_candidate = True
                else:
                    record_state = state
            if not cwd:
                entries.append(
                    entry("skipped", "the pane names no cwd, so the leak is not proven")
                )
                continue
            pane_note = ""
            pane_kind = ""
            if not idle:
                running = ", ".join(sorted(commands)) or "an unknown command"
                # Job 458: a pane showing Freebuff's concurrent-session
                # takeover prompt is not building anything. It holds a
                # concurrent slot for ever, so it is classified as a takeover
                # pane, not as a working one.
                # Job 474: Freebuff's idle coding-task prompt is not work
                # either, even though its ``node`` interface keeps running.
                kind, note = _pane_classification(run, socket, name, commands)
                pane_kind = kind
                if kind == "working":
                    entries.append(
                        entry(
                            "skipped",
                            f"a process is still running in the pane ({running}) "
                            "and the pane shows no idle prompt; an idle or "
                            "takeover pane is required, so it is never stopped",
                        )
                    )
                    continue
                pane_note = f"; {note}"
            if live_idle_candidate and not Path(cwd).exists():
                entries.append(entry("skipped",
                    f"live-record: job {job_id} record reads {record_state} and "
                    "its worktree is gone; a live record is never swept on a "
                    "deleted cwd"))
                continue
            if Path(cwd).exists():
                clean, worktree_text = _worktree_state(run, cwd)
                # Job 471: a record that is terminal, interrupted or folded is
                # proven dead above, and a pane that is idle or shows the
                # takeover prompt holds no work. A clean worktree beside it is
                # kept for the record, not for the pane; only a dirty (or
                # unreadable) one still keeps the session alive.
                reap_min_age = (
                    300
                    if live_idle_candidate
                    else IDLE_TERMINAL_PANE_REAP_MIN_AGE_SECONDS
                    if pane_kind in ("idle-prompt", "takeover",
                                     "session-ended", "not-started")
                    else HELD_PANE_REAP_MIN_AGE_SECONDS
                )
                if live_idle_candidate and pane_kind not in (
                        "idle-prompt", "takeover", "session-ended",
                        "not-started"):
                    # Live record + shell/idle command pane: not proven
                    # finished Freebuff work; keep the named skip.
                    entries.append(entry("skipped",
                        f"live-record: job {job_id} record reads {record_state} and "
                        "its pane is not a proven idle-prompt/takeover pane; never swept"))
                    continue
                # Dec 14 2026 Dell (job 553): terminal record, idle pane,
                # held worktree unreadable (its .git points at a pruned
                # gitdir) was skipped for ever, holding a third pane past
                # the 2 cap. Killing the pane deletes nothing: the held
                # directory and patch stay. Same bound as the dispatched
                # unreadable reap; a readable dirty worktree still never
                # reaps, and a working pane never reaches here.
                if (
                    record_state
                    and not live_idle_candidate
                    and clean is None
                    and (idle or pane_kind in ("idle-prompt", "takeover",
                                      "session-ended", "not-started"))
                    and age_seconds >= IDLE_DISPATCHED_UNREADABLE_REAP_SECONDS
                ):
                    reason = (
                        f"orphan pane: job record reads '{record_state}', its "
                        f"held worktree {cwd} is unreadable ({worktree_text}) "
                        "and is preserved untouched with its patch, no live "
                        f"claim names it{pane_note}; created {age} ago on "
                        f"{source}; only the pane is cleared"
                    )
                    if dry_run:
                        entries.append(entry("would_stop", reason + "; a dry run stops nothing"))
                        continue
                    killed = _invoke(run, ("tmux", "-S", str(socket), "kill-session", "-t", name), timeout=15)
                    if not _ok(killed):
                        entries.append(entry("failed", f"kill-session failed ({_detail(killed) or 'no detail'}); the session is still alive"))
                        continue
                    verify = _invoke(run, ("tmux", "-S", str(socket), "has-session", "-t", name), timeout=15)
                    if _ok(verify):
                        entries.append(entry("failed", "kill-session returned but the session is still alive; it is reported, not claimed stopped"))
                        continue
                    entries.append(entry("stopped", reason))
                    continue
                if record_state and clean and age_seconds >= reap_min_age:
                    held_reason = _held_orphan_reason(
                        record_state, cwd, pane_note, age, source
                    )
                    if dry_run:
                        entries.append(
                            entry("would_stop", held_reason + "; a dry run stops nothing")
                        )
                        continue
                    killed = _invoke(
                        run,
                        ("tmux", "-S", str(socket), "kill-session", "-t", name),
                        timeout=15,
                    )
                    if not _ok(killed):
                        entries.append(
                            entry(
                                "failed",
                                f"kill-session failed ({_detail(killed) or 'no detail'}); "
                                "the session is still alive",
                            )
                        )
                        continue
                    verify = _invoke(
                        run,
                        ("tmux", "-S", str(socket), "has-session", "-t", name),
                        timeout=15,
                    )
                    if _ok(verify):
                        entries.append(
                            entry(
                                "failed",
                                "kill-session returned but the session is still alive; "
                                "it is reported, not claimed stopped",
                            )
                        )
                        continue
                    entries.append(entry("stopped", held_reason))
                    continue
                if not record_state:
                    reason = (
                        f"worktree {cwd} still exists and {worktree_text}; only a "
                        "deleted cwd is leaked, so it is never stopped"
                    )
                elif clean:
                    reason = (
                        f"held worktree {cwd} still exists and {worktree_text}, but "
                        f"the session is {age} old, under the held-pane threshold "
                        f"of {reap_min_age}s; a recent session is "
                        "never stopped"
                    )
                elif clean is False:
                    reason = (
                        f"held worktree {cwd} still exists and {worktree_text}; a "
                        "dirty worktree is never reaped, so the session is never "
                        "stopped"
                    )
                else:
                    reason = (
                        f"held worktree {cwd} still exists but {worktree_text}, so "
                        "whether it is clean is unknown; an unreadable worktree is "
                        "never reaped, so the session is never stopped"
                    )
                entries.append(entry("skipped", reason))
                continue
            if dry_run:
                entries.append(
                    entry(
                        "would_stop",
                        _orphan_reason(record_state, cwd, pane_note, age, source)
                        + "; a dry run stops nothing",
                    )
                )
                continue
            killed = _invoke(
                run, ("tmux", "-S", str(socket), "kill-session", "-t", name), timeout=15
            )
            if not _ok(killed):
                entries.append(
                    entry(
                        "failed",
                        f"kill-session failed ({_detail(killed) or 'no detail'}); "
                        "the session is still alive",
                    )
                )
                continue
            verify = _invoke(
                run, ("tmux", "-S", str(socket), "has-session", "-t", name), timeout=15
            )
            if _ok(verify):
                entries.append(
                    entry(
                        "failed",
                        "kill-session returned but the session is still alive; "
                        "it is reported, not claimed stopped",
                    )
                )
                continue
            entries.append(
                entry(
                    "stopped",
                    _orphan_reason(record_state, cwd, pane_note, age, source),
                )
            )
    return SessionSweepReport(
        observed_at=_iso(moment),
        socket_dir=str(directory),
        dry_run=bool(dry_run),
        entries=tuple(entries),
        unreadable=tuple(unreadable),
        deferred=tuple(deferred),
        cached=cached_count,
    )


# -- live building evidence (job 200) ----------------------------------------


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat(timespec="seconds")


def _age_seconds(stamp: str, *, now: float) -> float | None:
    try:
        parsed = parse_time(stamp)
    except Exception:
        return None
    return max(0.0, float(now) - parsed.timestamp())


@dataclass(frozen=True)
class LiveEvidence:
    """What proves a job is building right now, and when it was seen.

    Job 200: curator-clear cancelled tasks about a minute after launch because
    the job record read ``failed`` (the 149 adapter artifact) while Dan was
    verifiably building. The evidence here is the answer to "is this job
    actually in flight?", and every sentence carries its own timestamp so the
    history entry that quotes it can be checked later.
    """

    job_id: str
    observed_at: str
    sources: tuple[str, ...] = ()

    @property
    def live(self) -> bool:
        return bool(self.sources)

    def summary(self) -> str:
        return "; ".join(self.sources)

    def to_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "observed_at": self.observed_at,
            "live": self.live,
            "sources": list(self.sources),
        }


def worktree_activity(
    worktree,
    *,
    now=None,
    activity_seconds: int = LIVE_ACTIVITY_SECONDS,
    limit: int = 2000,
) -> str:
    """A plain sentence when ``worktree`` was written recently, else ``""``.

    A Dan session that is building writes its worktree continuously (edits,
    test runs, git), so a write inside the window is live evidence even when the
    record says ``failed`` and no session probe answers. The walk is bounded:
    dot-directories (``.git``) and the file count are capped, so one clearing
    pass never crawls a large tree.
    """
    path = Path(str(worktree or ""))
    if not str(worktree or "").strip() or not path.is_dir():
        return ""
    newest = 0.0
    newest_path = ""
    seen = 0
    try:
        for root, dirs, files in os.walk(path):
            dirs[:] = sorted(item for item in dirs if not item.startswith("."))
            for name in sorted(files):
                if name.startswith("."):
                    continue
                seen += 1
                item = Path(root) / name
                try:
                    written = item.stat().st_mtime
                except OSError:
                    continue
                if written > newest:
                    newest, newest_path = written, str(item)
                if seen >= int(limit):
                    break
            if seen >= int(limit):
                break
    except OSError:
        return ""
    if not newest:
        return ""
    moment = float(now if now is not None else time.time())
    age = max(0, int(moment - newest))
    if age > int(activity_seconds):
        return ""
    return f"the worktree {path} was written at {_iso(newest)} ({age}s ago: {newest_path})"


def record_activity(
    job, *, now=None, activity_seconds: int = LIVE_ACTIVITY_SECONDS
) -> str:
    """A plain sentence when the record's own history moved on after a verdict.

    Spec 3: "newer timestamp + history wins". A newer history entry proves the
    record was corrected or progressed after the state its top-level field still
    carries; a record whose last entry is terminal (a genuine failure) says
    nothing here, so this never turns a real verdict into a live one.
    """
    history = [
        item for item in (getattr(job, "history", []) or []) if isinstance(item, dict)
    ]
    if not history:
        return ""
    last = history[-1]
    state = _text(last.get("state"))
    current = _text(getattr(job, "state", ""))
    at = _text(last.get("at"))
    if not state or state in JOB_TERMINAL_STATES or state == current or not at:
        # Job 221: a record whose last history entry is the state it still
        # reads has not "moved on"; without this a freshly dispatched job read
        # as live evidence of itself and no fold could ever be reconciled past
        # a clean strand.
        return ""
    moment = float(now if now is not None else time.time())
    age = _age_seconds(at, now=moment)
    if age is None or age > int(activity_seconds):
        return ""
    return (
        f"the record's own history moved on to {state} at {at} ({int(age)}s ago), "
        "after the state the record still reads"
    )


def live_evidence(
    job,
    *,
    jobs=None,
    alive=None,
    worktree_root=None,
    run=None,
    socket_dir=None,
    now=None,
    activity_seconds: int = LIVE_ACTIVITY_SECONDS,
) -> LiveEvidence:
    """Every live-building fact about one job, each with its timestamp.

    Sources, in the order the spec names them: the supervising manager's slot
    claim, the job's own ``fb-<job>`` tmux session, a live pane sitting in the
    job's worktree, recent worktree activity, and a record whose own history
    moved on after the state it still reads. No source is invented: an
    unreadable probe contributes nothing, so a genuine stop still has no
    evidence and still clears.
    """
    job_id = _text(getattr(job, "job_id", ""))
    moment = float(now if now is not None else time.time())
    observed = _iso(moment)
    sources: list[str] = []
    if jobs is not None and job_id:
        if _slot_held(jobs, job_id):
            sources.append(f"the supervisor's slot claim for {job_id} is held at {observed}")
    if alive is not None and job_id:
        try:
            if bool(alive(job_id)):
                sources.append(f"tmux session fb-{job_id} is alive at {observed}")
        except Exception:
            pass
    worktree = _worktree_of(job, worktree_root)
    if worktree is not None:
        if run is not None and not sources:
            hits = tmux_server_hits(worktree, run=run, socket_dir=socket_dir)
            if hits:
                sources.append(
                    f"a live tmux pane sits in {worktree} at {observed} "
                    f"({', '.join(sorted(hits)[:3])})"
                )
        written = worktree_activity(worktree, now=moment, activity_seconds=activity_seconds)
        if written:
            sources.append(written)
    moved = record_activity(job, now=moment, activity_seconds=activity_seconds)
    if moved:
        sources.append(moved)
    return LiveEvidence(job_id, observed, tuple(sources))


def batch_head(run, batch_worktree, batch_branch: str) -> str:
    if batch_worktree is None:
        return ""
    done = _invoke(
        run,
        ("git", "rev-parse", "--verify", f"{batch_branch}^{{commit}}"),
        cwd=str(batch_worktree),
        timeout=60,
    )
    return _stdout(done).strip() if _ok(done) else ""


def _landed_head(job) -> str:
    for report in reversed(reports_of(job)):
        head = _text(report.get("head_sha"))
        if head:
            return head
    for entry in reversed(list(getattr(job, "evidence", []) or [])):
        evidence = entry.get("evidence") if isinstance(entry, dict) else None
        if isinstance(evidence, dict) and _text(evidence.get("head_sha")):
            return _text(evidence["head_sha"])
    for run_entry in reversed(list(getattr(job, "runs", []) or [])):
        if isinstance(run_entry, dict) and _text(run_entry.get("head_sha")):
            return _text(run_entry["head_sha"])
    return ""


def on_batch_branch(job, *, run, batch_worktree, batch_sha: str) -> bool:
    """True when the job's own head commit is contained in the batch branch."""
    head = _landed_head(job)
    if not head or not batch_sha or batch_worktree is None:
        return False
    done = _invoke(
        run,
        ("git", "merge-base", "--is-ancestor", head, batch_sha),
        cwd=str(batch_worktree),
        timeout=60,
    )
    return _ok(done)


def _tip_cites(run, batch_worktree, batch: str, head: str, cites=()) -> bool:
    """True when a contained branch tip holds work of its own, cited when asked.

    Job 468: a branch created AT the batch head points at the batch tip itself
    and holds no commit of its own, so its tip cannot prove a fold. A branch
    whose work folded is strictly behind the batch tip, and its tip commit is
    the commit the job wrote; when the caller knows the job/task, that commit
    must name it. An unreadable probe answers False, so no task is completed on
    a proof nobody could read.
    """
    if not batch or not head or head.lower() == batch.lower():
        return False
    done = _invoke(
        run,
        ("git", "log", "-1", "--format=%B", head),
        cwd=str(batch_worktree),
        timeout=60,
    )
    message = _stdout(done) if _ok(done) else ""
    if not message.strip():
        return False
    tokens = [str(item).strip() for item in (cites or ()) if _text(item)]
    if not tokens:
        return True
    folded = message.casefold()
    return any(token.casefold() in folded for token in tokens)


def task_branch_merged(
    branch, *, run, batch_worktree, batch_branch: str, batch_sha: str = ""
) -> str:
    """The task branch's head when git proves the branch is already in the batch.

    Job 148's durable proof of a fold: the branch's head is an ancestor of the
    batch branch's head, so the work has landed whatever any job record says.
    An unknown branch, an unreadable batch or a branch that is not an ancestor
    returns ``""`` — nothing is assumed from a missing answer.

    This is containment only, so it also answers for a branch that was created
    at the batch head (job 468). A caller that *completes* work uses
    :func:`task_branch_folded`, which demands a commit of the branch's own.
    """
    name = _text(branch)
    if not name or batch_worktree is None:
        return ""
    batch = _text(batch_sha) or batch_head(run, batch_worktree, batch_branch)
    if not batch:
        return ""
    resolved = _invoke(
        run,
        ("git", "rev-parse", "--verify", f"{name}^{{commit}}"),
        cwd=str(batch_worktree),
        timeout=60,
    )
    head = _stdout(resolved).strip() if _ok(resolved) else ""
    if not head:
        return ""
    contained = _invoke(
        run,
        ("git", "merge-base", "--is-ancestor", head, batch),
        cwd=str(batch_worktree),
        timeout=60,
    )
    return head if _ok(contained) else ""


def task_branch_folded(
    branch,
    *,
    run,
    batch_worktree,
    batch_branch: str,
    batch_sha: str = "",
    cites=(),
) -> str:
    """The branch head when its own commit proves the work folded (job 468).

    Containment alone is not proof of a fold. A branch created at the batch
    head is an ancestor of the batch and holds no commit of its own, so a job
    that never wrote a line still reads "already merged" (the 466 strand).

    This proof adds two checks a *completion* needs: the branch tip sits
    strictly behind the batch tip (its merge-base with the batch is not the tip
    itself), and, when ``cites`` names the job/task, the tip commit cites it.
    An unknown branch, an unreadable batch or an equal tip returns ``""``.
    """
    name = _text(branch)
    if not name or batch_worktree is None:
        return ""
    head = task_branch_merged(
        name,
        run=run,
        batch_worktree=batch_worktree,
        batch_branch=batch_branch,
        batch_sha=batch_sha,
    )
    if not head:
        return ""
    batch = _text(batch_sha) or batch_head(run, batch_worktree, batch_branch)
    if not _tip_cites(run, batch_worktree, batch, head, cites):
        return ""
    return head


def landed_work_proven(
    head, *, run, batch_worktree, batch_sha: str, cites=()
) -> bool:
    """True when ``head`` proves work of its own, cited when asked (job 468).

    A caller that already proved containment in one batched git call uses this
    for the part a batch listing cannot answer: whether the branch tip holds
    work of its own, and whether that work names the job/task it serves.
    """
    return _tip_cites(run, batch_worktree, _text(batch_sha), _text(head), cites)


# -- tasks -------------------------------------------------------------------


@dataclass(frozen=True)
class TaskResolution:
    """What an approved task's own records prove it should read."""

    task_id: str
    state: str
    reason: str
    job_id: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def task_resolution(task, jobs, *, live: bool = False, live_detail: str = "") -> TaskResolution | None:
    """``complete``/``cancelled`` from the job records, or None if work is pending.

    Never rounds a task up: no records, or one attempt that still needs work
    (active, blocked, or cut off), keeps the task approved even when an earlier
    attempt landed. A fold completes a task only when every attempt is landed or
    closed, so a retry that is still building never reads complete.

    Job 200: a task is never cancelled while live building evidence exists. The
    records may all read ``failed``/``cancelled`` (the 149 adapter artifact) and
    Dan may still be building, so live evidence keeps the task pending instead
    of closing it.
    """
    task_id = _text(getattr(task, "task_id", ""))
    if str(getattr(task, "kind", "build") or "build") == "curation":
        return None
    records = [job for job in (jobs or []) if job is not None]
    if not records:
        return None
    landed = {
        job.job_id
        for job in records
        if str(getattr(job, "state", "")) in LANDED_STATES or job_folded(job)
    }
    states = [str(getattr(job, "state", "")) for job in records]
    if landed:
        pending = [
            job
            for job in records
            if job.job_id not in landed
            and str(getattr(job, "state", "")) not in ABANDONED_STATES
        ]
        if pending:
            return None
        last = [job for job in records if job.job_id in landed][-1]
        return TaskResolution(
            task_id,
            "complete",
            f"its job {last.job_id} folded and no attempt is still pending",
            last.job_id,
        )
    if live:
        # The work is live whatever the records read; nothing is abandoned.
        return None
    if all(state in ABANDONED_STATES for state in states):
        last = records[-1]
        return TaskResolution(
            task_id,
            "cancelled",
            (
                f"its job {last.job_id} is {last.state} and nothing landed, so the task "
                "is abandoned rather than pending"
            ),
            last.job_id,
        )
    return None


# -- label audit -------------------------------------------------------------


@dataclass(frozen=True)
class LabelMismatch:
    """One task whose label contradicts what its own records prove."""

    task_id: str
    direction: str
    previous: str
    state: str
    reason: str
    job_id: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _job_records(jobs) -> list:
    """The job records for an audit, from a store or a list of records."""
    if jobs is None:
        return []
    records = jobs.all() if hasattr(jobs, "all") else list(jobs)
    return [record for record in records if record is not None]


def _pending_attempts(records) -> list:
    """Attempts whose work has neither landed nor been closed."""
    pending: list = []
    for job in records:
        state = str(getattr(job, "state", ""))
        if state in LANDED_STATES or state in ABANDONED_STATES or job_folded(job):
            continue
        pending.append(job)
    return pending


def folded_in_batch_resolution(
    task,
    jobs,
    *,
    run,
    batch_worktree=None,
    batch_branch: str = "cos/batch",
    batch_sha: str = "",
    live=None,
) -> TaskResolution | None:
    """``complete`` when a related fold is already in the batch (job 221).

    The stale-record wound: tasks 202/203/207/190/153-154 had folded in the
    batch (202 ``d107aa3``, 203 ``d45aa8b``) yet still read ``approved`` on the
    store, because a duplicate or clean-strand attempt (``session_not_ready``,
    a dispatched copy nobody built) stayed open beside the landed attempt and
    :func:`task_resolution` refuses to round pending work up.

    This is the missing evidence, and it is git's own: a related job record's
    landed head commit is an ancestor of the batch branch. The record's fold is
    quoted in the reason, so the reconciliation can be checked. Nothing is
    inferred from a missing sha, an unreadable batch or an unknown branch, and
    a live attempt anywhere in the group keeps the task ``approved`` — the same
    rule job 200 applies before a cancellation.

    Deliberately narrower than the branch-merged proof: when the only evidence
    is a merged task branch and a record still reads pending, this returns
    ``None`` (job 151's rule). A fold in the batch *and* the record that landed
    it is the stronger fact job 221 reconciles on.
    """
    task_id = _text(getattr(task, "task_id", ""))
    if not task_id:
        return None
    if str(getattr(task, "kind", "build") or "build") == "curation":
        return None
    records = [job for job in (jobs or ()) if job is not None]
    if not records or batch_worktree is None:
        return None
    batch = _text(batch_sha) or batch_head(run, batch_worktree, batch_branch)
    if not batch:
        return None
    if live is not None:
        for job in records:
            if str(getattr(job, "state", "")) in LANDED_STATES or job_folded(job):
                continue
            try:
                if live(job):
                    return None
            except Exception:
                # An unreadable liveness answer is never proof of a stop.
                return None
    for job in reversed(records):
        if str(getattr(job, "state", "")) not in LANDED_STATES and not job_folded(job):
            continue
        head = _landed_head(job)
        if not head:
            continue
        if not on_batch_branch(
            job, run=run, batch_worktree=batch_worktree, batch_sha=batch
        ):
            continue
        return TaskResolution(
            task_id,
            "complete",
            (
                f"its job {job.job_id} folded at {head[:12]}, and that commit is in "
                f"{batch_branch} (head {batch[:12]}); another attempt still reads "
                "open, but no attempt is live, so the work landed and the task is "
                "reconciled complete with the fold as evidence"
            ),
            job.job_id,
        )
    return None


def task_label_audit(
    tasks,
    jobs=None,
    *,
    apply: bool = False,
    audit=None,
    live_probe=None,
    fold_proof=None,
    deadline=None,
    clock=None,
) -> dict:
    """Audit every task label in both directions, correcting what is proved.

    Job 151, Vincent Dec 9, 2026: "Make sure tasks done have been labeled
    correctly and what needs to be done not labeled." The audit walks the whole
    store, never a sample:

    * direction (a) — a task whose own job records show the work landed, with no
      attempt still pending, must read ``complete`` (or ``cancelled`` when every
      attempt was abandoned). A done task left ``approved``/``running``/``blocked``
      is corrected;
    * direction (b) — a task with a job attempt still pending must not read
      ``complete``. It is restored to ``approved``, not cleared.

    Only evidence the store already carries is acted on. A task with no job
    record at all is left alone: ``TaskQueue.run`` completes read-only work
    without a job record, a curation task is not a build, and the audit must not
    invent work by flipping a label its records do not prove. An owner's
    ``cancelled``/``rejected`` decision is never overruled. Every decision and
    correction is returned and audited; a dry run writes nothing. Repeatable by
    design — the loop's clearing pass calls it every cycle, and the CLI exposes
    it on its own (:func:`clear_old_jobs` carries the report as ``label_audit``).

    Job 221: ``fold_proof`` is the optional git-backed check
    (:func:`folded_in_batch_resolution`). A task the clearing pass has just
    reconciled complete still has its duplicate attempt open, so without this
    the restore direction would put the stale label back on the next step and
    every cycle. A complete task with a fold in the batch and no live attempt
    stays complete; terminal never regresses and a re-sync is a no-op.
    """
    records = _job_records(jobs)
    now = clock or time.time
    report: dict = {
        "at": now_iso(),
        "applied": bool(apply),
        "checked": 0,
        # Job 341: the tasks a pass deadline kept out, named not silently left.
        "deferred": 0,
        "deferred_reason": "",
        "complete": [],
        "pending": [],
        "other": [],
        "curation": [],
        "mismatches": [],
        "corrected": [],
        "unresolved": [],
        "live_skips": [],
    }

    def note(event: str, **detail) -> None:
        if audit is None:
            return
        try:
            audit(event, **detail)
        except Exception:
            pass

    def correct(task, mismatch: LabelMismatch) -> bool:
        if mismatch.state == "complete":
            # 813/816: label audit never manufactures an ev0 complete.
            from curator_team.evidence_gate import (
                attach_evidence, ensure_completion_evidence)
            related = [r for r in _job_records(jobs)
                       if _task_id(r) == _text(getattr(task, "task_id", ""))]
            ok, gate_reason, attach = ensure_completion_evidence(task, related)
            if not ok:
                report["unresolved"].append({
                    "task_id": mismatch.task_id, "error": gate_reason})
                return False
            if apply:
                attach_evidence(task, attach)
        report["mismatches"].append(mismatch.to_dict())
        if not apply:
            return False
        task.note(mismatch.state, AUDIT_ACTOR, mismatch.reason[:1000])
        try:
            tasks.save(task)
        except Exception as exc:
            report["unresolved"].append(
                {**mismatch.to_dict(), "error": f"{type(exc).__name__}: {exc}"[:300]}
            )
            note("task_label_uncorrected", task=mismatch.task_id, error=str(exc)[:300])
            return False
        report["corrected"].append(mismatch.to_dict())
        note(
            "task_label_corrected",
            task=mismatch.task_id,
            direction=mismatch.direction,
            previous=mismatch.previous,
            state=mismatch.state,
            job=mismatch.job_id,
            reason=mismatch.reason,
        )
        return True

    all_tasks = list(tasks.all())
    visited = 0
    for task in all_tasks:
        # Job 341: the audit walks the whole store, so it is the second stage a
        # pass can lose an interval in. Past its deadline it stops and counts the
        # tasks it did not reach; the next pass starts from them again.
        if deadline is not None and float(now()) >= float(deadline):
            report["deferred_reason"] = (
                "the label audit stopped at its pre-pickup deadline; the tasks it "
                "did not reach are counted here and audited next pass"
            )
            note("task_label_audit_deferred", reason=report["deferred_reason"])
            break
        visited += 1
        if str(getattr(task, "kind", "build") or "build") == "curation":
            # A curation task has no build job and no pickup state to audit.
            report["curation"].append(_text(getattr(task, "task_id", "")))
            continue
        report["checked"] += 1
        task_id = _text(getattr(task, "task_id", ""))
        state = str(getattr(task, "state", ""))
        own = [record for record in records if _task_id(record) == task_id]
        resolution = task_resolution(task, own)

        if (
            resolution is not None
            and str(resolution.state) == "cancelled"
            and live_probe is not None
        ):
            # Job 200: the audit is a cancel sweep too. An abandoned-looking
            # task whose job is still building is kept pending, never closed.
            evidence = live_probe(own)
            if getattr(evidence, "live", False):
                report["live_skips"].append(
                    {
                        "task_id": task_id,
                        "state": state,
                        "job_id": getattr(evidence, "job_id", ""),
                        "evidence": evidence.to_dict()
                        if hasattr(evidence, "to_dict")
                        else {},
                        "reason": (
                            "live building evidence was seen, so the task is not "
                            "cancelled by a sweep"
                        ),
                    }
                )
                report["pending"].append(task_id)
                note(
                    "task_label_clear_skipped",
                    task=task_id,
                    job=getattr(evidence, "job_id", ""),
                    evidence=getattr(evidence, "summary", lambda: "")(),
                )
                continue

        if resolution is not None:
            if state == resolution.state:
                if state == "complete":
                    report["complete"].append(task_id)
                else:
                    report["other"].append({"task_id": task_id, "state": state})
                continue
            if state not in AUDIT_CORRECTABLE_STATES:
                # The owner's own rejection/cancellation is not a mislabel.
                report["other"].append(
                    {"task_id": task_id, "state": state, "reason": "owner decision left as it reads"}
                )
                continue
            direction = "done_unlabeled" if resolution.state == "complete" else "abandoned_unlabeled"
            correct(
                task,
                LabelMismatch(
                    task_id,
                    direction,
                    state,
                    resolution.state,
                    resolution.reason,
                    resolution.job_id,
                ),
            )
            if resolution.state == "complete":
                report["complete"].append(task_id)
            continue

        if state == "complete":
            pending = _pending_attempts(own)
            if not pending:
                # No evidence the work is pending (a read-only TaskQueue run, a
                # hand-made record): leave the label instead of inventing work.
                report["other"].append(
                    {
                        "task_id": task_id,
                        "state": state,
                        "reason": "complete with no job record showing pending work",
                    }
                )
                continue
            proof = ""
            if fold_proof is not None:
                try:
                    proof = _text(fold_proof(task))
                except Exception:
                    proof = ""
            if proof:
                # Job 221: the fold is in the batch and no attempt is live, so
                # the open duplicate is strand debris, not pending work.
                report["other"].append(
                    {
                        "task_id": task_id,
                        "state": state,
                        "reason": f"complete with fold evidence: {proof}",
                    }
                )
                continue
            job = pending[0]
            job_id = _text(getattr(job, "job_id", ""))
            correct(
                task,
                LabelMismatch(
                    task_id,
                    "pending_complete",
                    state,
                    "approved",
                    (
                        f"its job {job_id} is {getattr(job, 'state', 'unknown')} and has "
                        "not folded, so the task is not done"
                    ),
                    job_id,
                ),
            )
            report["pending"].append(task_id)
            continue

        if state == "approved":
            report["pending"].append(task_id)
        else:
            report["other"].append(
                {"task_id": task_id, "state": state, "reason": "not approved and not proved done"}
            )

    found = len(report["mismatches"])
    corrected = len(report["corrected"])
    unresolved = len(report["unresolved"])
    report["counts"] = {
        "checked": report["checked"],
        "complete": len(report["complete"]),
        "pending": len(report["pending"]),
        "mismatches": found,
        "corrected": corrected,
        "unresolved": unresolved,
        "live_skips": len(report["live_skips"]),
    }
    report["deferred"] = max(0, len(all_tasks) - visited)
    # Clean means every mismatch found this pass was corrected (or none was).
    report["zero_mismatches"] = (
        unresolved == 0 and corrected == found and report["deferred"] == 0
    )
    note(
        "task_labels_audited",
        checked=report["checked"],
        complete=len(report["complete"]),
        pending=len(report["pending"]),
        mismatches=found,
        corrected=corrected,
        unresolved=unresolved,
        applied=bool(apply),
    )
    return report


# -- records -----------------------------------------------------------------


@dataclass(frozen=True)
class RecordFix:
    """One mislabelled job record and the state its evidence supports."""

    job_id: str
    previous: str
    state: str
    reason: str

    def to_dict(self) -> dict:
        return asdict(self)


def record_fix(
    job, *, siblings=(), live: bool = False, on_batch: bool = False, live_detail: str = ""
) -> RecordFix | None:
    """The state this record should read, or None when its label can stand.

    The record's own fold wins over a live session (a folded job is not
    building). Live evidence wins over a folded *sibling* attempt and over the
    batch head, because those are proofs about other attempts while this one is
    demonstrably in flight; with no live evidence, a folded sibling wins over
    "blocked" (the work landed on a later attempt) and the batch head is the
    same proof from git.

    Job 200: live evidence also revisits a ``cancelled`` record, because the 149
    adapter wrote ``cancelled``/``failed`` for jobs whose Dan session was alive
    (job 164 read cancelled while Dan built). A cancelled record with no live
    evidence is a real decision and is left exactly as it reads.
    """
    state = str(getattr(job, "state", ""))
    if state not in LIVE_REVISABLE_STATES:
        return None
    if job_folded(job):
        return RecordFix(job.job_id, state, "folded", "the record's own report shows the fold landed")
    if live:
        why = live_detail or (
            "a live tmux session, slot claim or recent worktree write holds this job"
        )
        reason = f"clear skipped — {why}; the work is running, not {state}"
        if len(reason) > 1000:
            reason = reason[:997] + "…"
        return RecordFix(job.job_id, state, "running", reason)
    for other in siblings or ():
        if other is job:
            continue
        if str(getattr(other, "state", "")) in LANDED_STATES or job_folded(other):
            return RecordFix(
                job.job_id,
                state,
                "folded",
                f"its later attempt {other.job_id} for the same task folded",
            )
    if on_batch:
        return RecordFix(job.job_id, state, "folded", "its head commit is on the batch branch")
    return None


# -- worktrees ---------------------------------------------------------------


@dataclass(frozen=True)
class FreeOutcome:
    """What freeing one folded job's worktree did, and why."""

    worktree: str
    removed: bool
    reason: str

    def to_dict(self) -> dict:
        return asdict(self)


def main_checkout(worktree, *, run) -> Path | None:
    """The checkout a worktree belongs to: the parent of its common git dir."""
    done = _invoke(
        run,
        ("git", "rev-parse", "--path-format=absolute", "--git-common-dir"),
        cwd=str(worktree),
        timeout=60,
    )
    if not _ok(done):
        return None
    common = Path(_stdout(done).strip() or ".")
    return common.parent if common.name == ".git" else None


def free_folded_worktree(
    worktree,
    *,
    run,
    root=None,
    socket_dir=None,
    batch_worktree=None,
    holder: str = "",
    dry_run: bool = False,
) -> FreeOutcome:
    """Remove one folded job's leftover worktree, or say why it was left.

    The tmux-server cwd check runs first, every time, before anything is
    removed; a server sitting in the directory means the worktree stays and the
    refusal is reported. The batch worktree and a worktree a live job holds are
    never touched.
    """
    path = Path(str(worktree or ""))
    if not str(worktree or "").strip():
        return FreeOutcome("", False, "there is no recorded worktree to free")
    if is_batch_worktree(path, batch_worktree):
        return FreeOutcome(str(path), False, "the batch worktree is never removed")
    if holder:
        return FreeOutcome(
            str(path), False, f"live job '{holder}' holds this worktree, so it is left in place"
        )
    if not path.exists():
        return FreeOutcome(str(path), True, "already gone, so the slot is free")
    hits = tmux_server_hits(path, run=run, socket_dir=socket_dir)
    if hits:
        return FreeOutcome(
            str(path),
            False,
            "a live tmux server sits in it ("
            + ", ".join(sorted(hits)[:4])
            + "); the worktree is left in place",
        )
    if dry_run:
        return FreeOutcome(str(path), False, "would be removed after the tmux-server check (dry run)")
    checkout = Path(root) if root is not None else main_checkout(path, run=run)
    # A worktree git cannot place from its common dir is still worth the one
    # removal attempt from inside it: git resolves the checkout from there, and
    # a refusal is reported rather than turned into a silent no-op.
    cwd = str(checkout) if checkout is not None else str(path)
    removed = _invoke(
        run,
        ("git", "worktree", "remove", "--force", str(path)),
        cwd=cwd,
        timeout=180,
    )
    if not _ok(removed):
        _invoke(run, ("git", "worktree", "prune"), cwd=cwd, timeout=120)
    if path.exists():
        detail = _detail(removed) or "the path is still present"
        return FreeOutcome(str(path), False, f"git could not remove it: {detail[:200]}")
    return FreeOutcome(str(path), True, "removed; the slot is free")


def _worktree_of(job, worktree_root) -> Path | None:
    recorded = _text(getattr(job, "worktree", ""))
    if recorded:
        return Path(recorded)
    if worktree_root is None:
        return None
    return Path(worktree_root) / str(getattr(job, "job_id", ""))


# -- the cycle ---------------------------------------------------------------


def _slot_held(jobs, job_id: str) -> str:
    try:
        state = jobs.slot_state(job_id)
    except Exception:
        return ""
    return job_id if state in SLOT_CLAIMED_STATES else ""


def _release_task_claim(claims, task_id: str, state: str, *, report: dict, note, dry_run: bool) -> None:
    """Hand a resolved task's launch claim back, with the resolution as reason.

    Job 216 (the job 199 gap): clear and done resolved tasks but left the claim
    file live until its TTL. A resolved task is no longer being launched, so the
    file says so at once: ``folded`` for a completed task, ``cancelled`` for an
    abandoned one. Releasing an already-released or absent claim is a no-op.
    """
    if claims is None or dry_run or not task_id:
        return
    if state not in {"complete", "cancelled"}:
        # A correction back to ``approved`` is pending work, not a resolution.
        return
    reason = RELEASE_FOLDED if state == "complete" else RELEASE_CANCELLED
    try:
        freed = claims.release(task_id, reason)
    except Exception as exc:
        report.setdefault("claims_released", []).append(
            {
                "task_id": task_id,
                "reason": reason,
                "released": False,
                "error": f"{type(exc).__name__}: {exc}"[:300],
            }
        )
        note("claim_release_failed", task=task_id, reason=reason, error=str(exc)[:300])
        return
    report.setdefault("claims_released", []).append(
        {"task_id": task_id, "reason": reason, "released": bool(freed)}
    )
    note("claim_released", task=task_id, reason=reason, freed=bool(freed))


def clear_old_jobs(
    *,
    tasks,
    jobs,
    run,
    worktree_root=None,
    batch_worktree=None,
    batch_branch: str = "cos/batch",
    socket_dir=None,
    dry_run: bool = False,
    session_probe=None,
    claims=None,
    audit=None,
    deadline=None,
    clock=None,
) -> dict:
    """One clearing pass: records, then tasks, then folded worktrees.

    Order matters. A stale ``blocked`` record is reconciled first, so a task
    whose job folded on a later attempt is completed in the same pass; the
    worktrees are freed last, because a record that just turned ``folded`` is
    exactly the leftover that needs freeing. Job 148 extended the task pass to
    every record that names the task and to the branch-merged proof, so a stale
    approved task is reconciled here even when its record never carried
    ``spec.task_id``. Every decision is returned and audited, and a dry run
    writes nothing.

    Job 200 adds the live check before every cancellation: any live building
    evidence (the supervisor's slot claim, a live ``fb-<job>`` session, a live
    pane in the job's worktree, a recent worktree write, history that moved on
    after the state the record still reads) keeps the record ``running`` and the
    task approved, and the history entry quotes that evidence with its
    timestamps. A genuinely stale job has no such evidence and still clears.

    Job 341: ``deadline`` (an epoch, read with ``clock``) bounds the pass so the
    loop's dispatch decision keeps its reserve. The bound is checked between
    records, tasks and worktrees, so the work already done is kept; the rest is
    named in ``deferred`` with the reason and taken next pass. Nothing is
    half-applied: every unit of work is a whole record write.
    """
    alive = session_probe or (lambda job_id: session_alive(job_id, run=run))
    now = clock or time.time
    report: dict = {
        "at": now_iso(),
        "dry_run": bool(dry_run),
        # Job 341: what the pass deadline kept out, named not dropped.
        "deferred": [],
        "deadline_stopped": False,
        "deadline_reason": "",
        "records_reconciled": [],
        "tasks_resolved": [],
        "tasks_skipped": [],
        "live_kept": [],
        "worktrees_freed": [],
        "worktrees_kept": [],
        "claims_released": [],
        "unresolved": [],
        "mismatches": 0,
    }

    def out_of_time(what: str) -> bool:
        """True once the pass must stop; names the work it kept out, once."""
        if deadline is None:
            return False
        if float(now()) < float(deadline):
            return False
        report["deadline_stopped"] = True
        if not report["deadline_reason"]:
            report["deadline_reason"] = (
                "the clear stopped at its pre-pickup deadline in "
                f"'{what}'; the work it did is kept, and the rest is named here "
                "and taken next pass"
            )
        report["deferred"].append({"step": what, "reason": report["deadline_reason"]})
        note("clear_deferred", step=what, reason=report["deadline_reason"])
        return True

    def evidence_for(job) -> LiveEvidence:
        return live_evidence(
            job,
            jobs=jobs,
            alive=alive,
            worktree_root=worktree_root,
            run=run,
            socket_dir=socket_dir,
        )

    def first_live(related: list) -> LiveEvidence:
        """The first record in ``related`` that live evidence proves is building."""
        for candidate in related:
            if str(getattr(candidate, "state", "")) not in LIVE_REVISABLE_STATES:
                continue
            evidence = evidence_for(candidate)
            if evidence.live:
                return evidence
        return LiveEvidence("", now_iso())

    def note(event: str, **detail) -> None:
        if audit is None:
            return
        try:
            audit(event, **detail)
        except Exception:
            pass

    # Job 341: a pass whose deadline has already gone does not start a git
    # probe or a store-wide read at all; it names the whole pass deferred and
    # returns, so the loop's dispatch decision is not behind it.
    if deadline is not None and float(now()) >= float(deadline):
        out_of_time("records")
        records = []
        batch_sha = ""
    else:
        records = list(jobs.all())
        batch_sha = (
            batch_head(run, batch_worktree, batch_branch)
            if batch_worktree is not None
            else ""
        )

    for job in records:
        if out_of_time("records"):
            break
        state = str(getattr(job, "state", ""))
        if state not in LIVE_REVISABLE_STATES:
            continue
        task_id = _task_id(job)
        siblings = [item for item in records if _task_id(item) == task_id] if task_id else [job]
        # Job 200: live evidence decides whether an artifact is really a stopped
        # job. Only this record's own evidence makes it ``running``: a live
        # sibling attempt is that attempt's state, and relabelling this record
        # running would freeze it there for ever, because a running record is
        # never reconsidered and its worktree is never freed.
        evidence = evidence_for(job)
        live = evidence.live
        live_sibling = ""
        if not live:
            for other in siblings:
                if other is job:
                    continue
                if _slot_held(jobs, other.job_id) or alive(other.job_id):
                    live_sibling = str(getattr(other, "job_id", ""))
                    break
        landed = any(
            other is not job
            and (str(getattr(other, "state", "")) in LANDED_STATES or job_folded(other))
            for other in siblings
        )
        on_batch = False
        if not landed and not live and batch_sha:
            on_batch = on_batch_branch(
                job, run=run, batch_worktree=batch_worktree, batch_sha=batch_sha
            )
        fix = record_fix(
            job,
            siblings=siblings,
            live=live,
            on_batch=on_batch,
            live_detail=evidence.summary(),
        )
        if fix is None:
            if state not in MISLABELLED_STATES:
                # A cancelled record with no live evidence is a real decision
                # (an owner's or a completed sweep's), not a mismatch: it is
                # left exactly as it reads.
                continue
            report["unresolved"].append(
                {
                    "job_id": job.job_id,
                    "state": state,
                    "task_id": task_id,
                    "head": _landed_head(job),
                    "live_sibling": live_sibling,
                    "siblings": [
                        {"job_id": other.job_id, "state": str(getattr(other, "state", ""))}
                        for other in siblings
                        if other is not job
                    ],
                    "batch_checked": bool(batch_sha),
                    "reason": (
                        "no slot claim or tmux session of its own, no folded attempt for "
                        "the same task, and no recorded head on the batch; left as it reads"
                        + (
                            f"; attempt {live_sibling} is live, which is that attempt's state"
                            if live_sibling
                            else ""
                        )
                    ),
                }
            )
            continue
        job.note(fix.state, CLEARING_ACTOR, fix.reason)
        if fix.state == "running":
            # Spec 1: the history quotes the evidence (with its timestamps), so a
            # later reader can check what clear saw instead of trusting a tag.
            report["live_kept"].append(
                {
                    "job_id": job.job_id,
                    "task_id": task_id,
                    "previous": fix.previous,
                    "state": fix.state,
                    "observed_at": evidence.observed_at,
                    "evidence": list(evidence.sources),
                    "reason": fix.reason,
                }
            )
            note(
                "clear_skipped",
                job=job.job_id,
                task=task_id,
                previous=fix.previous,
                state=fix.state,
                evidence=evidence.summary(),
                applied=not dry_run,
            )
        if not dry_run:
            # A dry run writes nothing; the in-memory record still reads fixed so
            # the task and worktree passes below report what --apply would do.
            jobs.save(job)
        report["records_reconciled"].append(fix.to_dict())
        note(
            "record_reconciled",
            job=job.job_id,
            previous=fix.previous,
            state=fix.state,
            reason=fix.reason,
            applied=not dry_run,
        )

    if not dry_run:
        records = list(jobs.all())
    for task in list(tasks.all()):
        if out_of_time("tasks"):
            break
        if str(getattr(task, "state", "")) != "approved":
            continue
        task_id = _text(getattr(task, "task_id", ""))
        # Job 148: the link is any field a record names the task in, not just
        # ``spec.task_id``; and a task with no usable record whose branch is
        # already merged has still folded. Nothing is rounded up: a task whose
        # record still names pending work is left approved.
        related = records_naming_task(records, task_id)
        resolution = task_resolution(task, related)
        if resolution is not None and resolution.state == "cancelled":
            # Job 200: before this sweep cancels a task, prove the job is not
            # building. Any live evidence wins over the record's artifact.
            evidence = first_live(related)
            if evidence.live:
                record = next(
                    (item for item in related if item.job_id == evidence.job_id), None
                )
                reason = (
                    f"clear skipped — live evidence at {evidence.observed_at}: "
                    f"{evidence.summary()}; the task was not cancelled (job 200)"
                )
                if record is not None and not dry_run:
                    record.note("running", CLEARING_ACTOR, reason[:1000])
                    jobs.save(record)
                report["tasks_skipped"].append(
                    {
                        "task_id": task_id,
                        "state": "approved",
                        "job_id": evidence.job_id,
                        "observed_at": evidence.observed_at,
                        "evidence": list(evidence.sources),
                        "reason": reason,
                    }
                )
                note(
                    "clear_skipped",
                    task=task_id,
                    job=evidence.job_id,
                    evidence=evidence.summary(),
                    applied=not dry_run,
                )
                continue
        if resolution is None:
            # Job 221: a duplicate or clean-strand attempt can keep a folded task
            # approved. A related record whose landed head is in the batch
            # ancestry is the fold evidence; with no live attempt the work has
            # landed, so the task is reconciled complete with the sha quoted.
            resolution = folded_in_batch_resolution(
                task,
                related,
                run=run,
                batch_worktree=batch_worktree,
                batch_branch=batch_branch,
                batch_sha=batch_sha,
                live=lambda job: evidence_for(job).live,
            )
            if resolution is None:
                if related:
                    continue
                branch = _text(getattr(task, "branch", ""))
                merged = task_branch_folded(
                    branch,
                    run=run,
                    batch_worktree=batch_worktree,
                    batch_branch=batch_branch,
                    batch_sha=batch_sha,
                    cites=(task_id,),
                )
                if not merged:
                    continue
                resolution = TaskResolution(
                    task_id,
                    "complete",
                    (
                        f"its branch '{branch}' is already merged into {batch_branch} "
                        f"(head {merged[:12]}), so its work already folded"
                    ),
                )
        if resolution.state == "complete":
            # 813/816: no ev0 completion from clearing either; record
            # folded-job verify evidence or refuse by name, stay approved.
            from curator_team.evidence_gate import (
                attach_evidence, ensure_completion_evidence)
            ok, gate_reason, attach = ensure_completion_evidence(task, related)
            if not ok:
                report["tasks_skipped"].append({
                    "task_id": task_id, "state": "approved",
                    "job_id": resolution.job_id, "reason": gate_reason,
                })
                note("clear_skipped", task=task_id, job=resolution.job_id,
                     reason=gate_reason, applied=not dry_run)
                continue
            if not dry_run:
                attach_evidence(task, attach)
        if not dry_run:
            task.note(resolution.state, CLEARING_ACTOR, resolution.reason)
            tasks.save(task)
        report["tasks_resolved"].append(resolution.to_dict())
        _release_task_claim(
            claims, task_id, resolution.state, report=report, note=note, dry_run=dry_run
        )
        note(
            "task_resolved",
            task=task_id,
            state=resolution.state,
            job=resolution.job_id,
            reason=resolution.reason,
            applied=not dry_run,
        )

    # Job 151: the two-direction label audit runs last, over every task, so a task
    # left unlabelled by any other path and a task wrongly marked complete are
    # both caught (and corrected) in the same repeatable pass.
    def fold_proof(task) -> str:
        """The fold reason for an open duplicate, or ``""`` (job 221)."""
        task_id = _text(getattr(task, "task_id", ""))
        resolution = folded_in_batch_resolution(
            task,
            records_naming_task(records, task_id),
            run=run,
            batch_worktree=batch_worktree,
            batch_branch=batch_branch,
            batch_sha=batch_sha,
            live=lambda job: evidence_for(job).live,
        )
        return resolution.reason if resolution is not None else ""

    if out_of_time("label_audit"):
        label_audit = {
            "at": now_iso(),
            "checked": 0,
            "complete": [],
            "pending": [],
            "other": [],
            "curation": [],
            "mismatches": [],
            "corrected": [],
            "unresolved": [],
            "live_skips": [],
            "deferred": 0,
            "deferred_reason": "the clear ran out of time before the label audit",
            "counts": {},
            "zero_mismatches": False,
        }
    else:
        label_audit = task_label_audit(
            tasks,
            records,
            apply=not dry_run,
            audit=note,
            live_probe=first_live,
            fold_proof=fold_proof,
            deadline=deadline,
            clock=now,
        )
    report["label_audit"] = label_audit
    # Job 216: the label audit can resolve a task too, so its corrections hand
    # the claim back exactly as the task pass above does.
    for entry in label_audit.get("corrected") or []:
        _release_task_claim(
            claims,
            str(entry.get("task_id") or ""),
            str(entry.get("state") or ""),
            report=report,
            note=note,
            dry_run=dry_run,
        )

    for job in records:
        if out_of_time("worktrees"):
            break
        if str(getattr(job, "state", "")) not in LANDED_STATES and not job_folded(job):
            continue
        worktree = _worktree_of(job, worktree_root)
        if worktree is None or not worktree.exists():
            # Nothing to free: a folded job whose directory is already gone is
            # not re-reported every cycle as if it were work.
            continue
        outcome = free_folded_worktree(
            worktree,
            run=run,
            socket_dir=socket_dir,
            batch_worktree=batch_worktree,
            holder=_slot_held(jobs, job.job_id),
            dry_run=dry_run,
        )
        entry = {"job_id": job.job_id, **outcome.to_dict()}
        report["worktrees_freed" if outcome.removed else "worktrees_kept"].append(entry)
        note(
            "worktree_cleared",
            job=job.job_id,
            worktree=outcome.worktree,
            removed=outcome.removed,
            reason=outcome.reason,
            applied=not dry_run,
        )

    # Job 289: a live slot whose manager pid is proven dead, whose launch claim
    # is released and whose panes are gone is a dead slot holding a free one (the
    # Dec 11 17:41 Dell wound read 1/2 building with pid 2943814 dead and no
    # pane). The proof is the reconcile probe: it saves the slot record before it
    # frees it, and any fact that still holds the slot keeps it protected.
    reconcile_slot = None
    if claims is not None:
        by_job_id = {str(getattr(job, "job_id", "") or ""): job for job in records}
        slot_archive = Path(str(jobs.slots_directory)) / "archive"

        def reconcile_slot(raw):
            job_id = str((raw or {}).get("job_id") or "").strip()
            job = by_job_id.get(job_id)
            spec = getattr(job, "spec", {}) if job is not None else {}
            task_id = (
                str(spec.get("task_id") or "").strip() if isinstance(spec, dict) else ""
            )
            if not task_id:
                return {
                    "freed": False,
                    "reason": f"no job record names a task for {job_id or 'this slot'}",
                }
            try:
                claim_state = claims.state(task_id)
            except Exception as exc:
                return {
                    "freed": False,
                    "reason": (
                        "the launch claim could not be read "
                        f"({type(exc).__name__}: {exc})"
                    ),
                }
            found = _worktree_of(job, worktree_root) if job is not None else None
            try:
                panes = (
                    tmux_server_hits(found, run=run, socket_dir=socket_dir)
                    if found is not None
                    else []
                )
            except Exception as exc:
                return {
                    "freed": False,
                    "reason": f"the panes could not be read ({type(exc).__name__}: {exc})",
                }
            return reconcile_dead_slot(
                job_id=job_id,
                store=jobs,
                slot=dict(raw or {}),
                pane_present=bool(panes),
                claim_state="released" if claim_state == "free" else claim_state,
                worktree=str(found) if found is not None else "",
                archive_dir=slot_archive,
                dry_run=dry_run,
            )

    # Job 257: a released claim that outlived its folded job is residue (job
    # 252's j-a98fa4a38b80 sat there until a hand moved it aside). The sweep
    # archives it under slots/archive with its reason and age, never touches a
    # live claim, and names an unreadable one instead of guessing.
    slots = sweep_slot_claims(
        jobs, records=records, dry_run=dry_run, reconcile=reconcile_slot
    )
    report["slots"] = slots.to_dict()
    report["live_slot_claims"] = list(slots.live_claims)
    note(
        "slots_swept",
        archived=list(report["slots"]["archived"]),
        would_archive=list(report["slots"]["would_archive"]),
        protected=list(report["slots"]["protected"]),
        freed=list(report["slots"]["freed"]),
        skipped=list(report["slots"]["skipped"]),
        unreadable=list(slots.unreadable),
        live=slots.live_count,
        dry_run=dry_run,
    )

    report["mismatches"] = (
        len(report["unresolved"])
        + len(report["worktrees_kept"])
        + len(label_audit["unresolved"])
    )
    report["label_mismatches"] = len(label_audit["mismatches"])
    report["live_skips"] = (
        len(report["live_kept"])
        + len(report["tasks_skipped"])
        + len(label_audit.get("live_skips") or [])
    )
    report["cleared"] = (
        len(report["records_reconciled"])
        + len(report["tasks_resolved"])
        + len(report["worktrees_freed"])
        + len(label_audit["corrected"])
    )
    note(
        "cleared",
        records=len(report["records_reconciled"]),
        tasks=len(report["tasks_resolved"]),
        labels=len(label_audit["corrected"]),
        freed=len(report["worktrees_freed"]),
        kept=len(report["worktrees_kept"]),
        unresolved=len(report["unresolved"]),
        label_mismatches=report["label_mismatches"],
        skipped_live=report["live_skips"],
        dry_run=report["dry_run"],
    )
    return report


__all__ = [
    "AUDIT_ACTOR",
    "CLEARING_ACTOR",
    "LANDED_STATES",
    "LIVE_ACTIVITY_SECONDS",
    "LIVE_REVISABLE_STATES",
    "MISLABELLED_STATES",
    "FOLDED_LEFTOVER_CONTENTS",
    "FreeOutcome",
    "LiveEvidence",
    "LabelMismatch",
    "RecordFix",
    "TaskResolution",
    "batch_head",
    "clear_old_jobs",
    "folded_in_batch_resolution",
    "free_folded_worktree",
    "is_batch_worktree",
    "is_folded_leftover",
    "job_folded",
    "latest_report",
    "live_evidence",
    "main_checkout",
    "on_batch_branch",
    "path_inside",
    "record_fix",
    "record_activity",
    "records_naming_task",
    "same_path",
    "session_alive",
    "SessionSweepEntry",
    "SessionSweepReport",
    "LEAKED_SESSION_NAME",
    "sweep_leaked_sessions",
    "landed_work_proven",
    "task_branch_folded",
    "task_branch_merged",
    "task_label_audit",
    "task_resolution",
    "tmux_server_hits",
    "tmux_socket_dir",
    "worktree_slot_usage",
]
