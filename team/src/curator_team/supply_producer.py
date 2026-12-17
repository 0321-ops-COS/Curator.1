"""Curator supply producer (Dec 13 2026 sustained Melisa 8/8).

Root cause of the drain: Dan finishes in 3-5 minutes, but supply was manual.
The online producer counted approved tasks that were never put on the one
literal list, returned ``no_slot``/``filled`` while every slot was busy, and
nobody re-offered blocked work or released stranded claims -- so the list
emptied (629 Mac / 646 Dell only, then limbo) while 50+ approved tasks sat
in each host's store.

This producer is Curator's hand, run once per serve cycle on each host
before Melisa pulls. It only *adds* to the one list (``added_by=curator``);
Melisa still removes entries as she takes them and is the only one who
orders Dan. Per host it maintains at least ``DEPTH`` dispatchable entries
routed to that host, sourced from real standing work only:

* approved local tasks routed to this host, deduped by root/branch and
  with fold-prep bundles superseding the jobs they bundle;
* blocked jobs with a transient blocker (worktree_limit et al.) re-offered
  after a cooldown instead of vanishing from supply;
* stranded claims (claimed, never taken/dispatched, entry still listed)
  released after a grace so the entry is dispatchable again;
* when the approved pool cannot reach depth, one fold-prep successor per
  terminal job (blocked/interrupted/folded), deduped by source job number,
  standing-approved and host-directed -- never invented work.

Job 666 (Vincent, Dec 14 16:48 PT): the 44-entry list was mostly producer
successor churn -- fold-prep, live-retest, bundle-verify and strand-adopt
copies, not real work. Successor minting is therefore **OFF by default**
(``COS_PRODUCER_SUCCESSORS`` must be an explicit truthy value to switch it
on). With minting off the producer keeps depth only from real approved
substantive work: approved tasks that are not successor copies. When no such
work is dispatchable the pass names LIMBO instead of inventing supply. A
source whose successor title was cancelled or failed is burned and is never
re-minted, even with minting on.

It also carries the serve singleton: one Melisa serve per host, with a
heartbeat lock file. A second serve that finds a fresh owner exits by name;
a stale owner (dead pid or heartbeat past the TTL) is replaced.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import secrets
import time
from types import SimpleNamespace

from curator_team import one_list
from curator_team.build_host import routing_skip_reason
from curator_team.contracts import now_iso

DEPTH = 12
# Dec 16 09:13 PT eligible-supply refill: the target is eligible
# dispatchable depth for seats that can actually start (empty seats
# on a host with an open/owned account label), plus a small buffer
# ahead of Dan finishing -- never listed entries. Holders targeted
# at another host, duplicates, building gates and dead slices do
# not count. An account-blocked host targets 0 and mints nothing.
SUPPLY_BUFFER = 2
INSTANT_SETTLE_STREAK = 3
INSTANT_SETTLE_QUARANTINE_SECONDS = 15 * 60
STALE_TAKEN_SECONDS = 12 * 60
STRANDED_CLAIM_SECONDS = 180
# Mirror of melisa.STRAND_OWNER_GATE_SECONDS: an owner-carded strand
# (strand_needs_owner) is out of Melisa's supply for 6h after the card.
# The producer must count depth the same way approved_supply filters,
# or depth reads full (12) beside a supply Melisa may take none of
# (Dec 14 2026 Surface: depth 12, Dan 0/3, only a Dell-routed entry
# dispatchable; all 12 counted entries were owner-gated strands).
STRAND_OWNER_GATE_SECONDS = 6 * 60 * 60
BLOCKED_REOFFER_COOLDOWN_SECONDS = 120
# Dec 16 2026 audit (producer spam): 1,123 entries added in 2h, 81
# unique, same job 130x. Root: the reoffer cooldown was WAIVED whenever
# eligible depth was below target -- exactly when churn happens -- so a
# job that settled in seconds was re-added, re-taken and re-settled
# every cycle, each settle minting a fresh reopen_id. The cooldown is
# never waived now, and a task settling repeatedly inside an hour is
# quarantined by name instead of re-added.
SPAM_SETTLE_WINDOW_SECONDS = 60 * 60
SPAM_SETTLE_THRESHOLD = 3
SPAM_QUARANTINE_SECONDS = 30 * 60
# Full eligible pool (Vincent Dec 15: Queue is the one list, no limit;
# Dec 16 audit: entries 4-6 rotating beside 56 approved incomplete):
# a live produce() lists every dispatchable approved task once,
# deduped against entries/taken/building -- not just depth-many.
FULL_POOL_MAX_ADDS_PER_CYCLE = 120
PRODUCER_JOURNAL_MAX_BYTES = 8 * 1024 * 1024
PRODUCER_JOURNAL_KEEP_BYTES = 1024 * 1024
MAX_SUCCESSORS_PER_CYCLE = 4
# Successor phases per root, deduped by title: fold-prep, then live
# retest, then bundle verify, then strand-adopt. Each phase is
# distinct standing work (gate, live proof, bundle, adopting the
# stranded branch commits onto the current batch) and only minted to
# reach depth. Dec 14 2026 Surface: all 21 Surface roots had burned
# the first three phases (the last four supply entries fold-skipped
# as already-landed), candidates were 0 and successor sources were
# 0, so depth drained 4 -> 0 and Dan finished unrefilled. The Mac
# producer already mints strand-adopt (4000+source, e.g. job 4643
# Mac 643); Surface roots are mostly strand_needs_owner/unmerged
# branches, which is exactly the work this phase names.
SUCCESSOR_PHASES = ((1000, "fold-prep"), (2000, "live-retest"),
                    (3000, "bundle-verify"), (4000, "strand-adopt"))
# Dec 14 Mac supply root: every Mac-routed approved task was excluded
# (12 strand_needs_owner at the adopt limit, 10 superseded, fold_failed
# spent, empty_diff, busy) and all three successor phases already existed
# for the strand sources, so Mac depth stayed 0 beside 11 strands holding
# real unlanded commits (cherry "+" vs batch). Re-offering the original
# is churn (manager resumes the same head, Dan makes no new commit); the
# legitimate next phase is a fresh successor that adopts the stranded
# commits onto the current batch head and verifies them there. It is
# minted only when the first three phases are exhausted AND the latest
# outcome is strand_needs_owner, never as a generic fourth bundle phase.
STRAND_ADOPT_PHASE = (4000, "strand-adopt")
# Job 666: successor minting is off unless the owner switches it on. The
# gate accepts an env value or a ``producer_successors`` attribute on the
# settings object; nothing else turns it on.
SUCCESSOR_MINTING_ENV = "COS_PRODUCER_SUCCESSORS"
TRUTHY = frozenset({"1", "true", "yes", "on", "enable", "enabled"})
# The producer's own successor title shape: "Job 1604 Mac 720 fold-prep
# successor on the Mac: ...". The captured number is the SOURCE job, so a
# cancelled copy burns the source root and no phase is minted for it again.
SUCCESSOR_TITLE_RE = re.compile(
    r"\b(\d{2,4})\s+(fold-prep|live-retest|bundle-verify|strand-adopt)\s+successor\b",
    re.IGNORECASE)
BURNED_SUCCESSOR_STATES = frozenset({"cancelled", "failed"})
# Halted blockers are not revived by supply (Dec 13 sole focus: Melisa;
# silent-call deploy halted until Vincent reopens it).
STRAND_ADOPT_HELD = ("silent-call", "silent call")
SINGLETON_TTL_SECONDS = 180
HOST_LABEL = {"mac": "Mac", "dell": "Dell", "surface": "Surface"}
HELD_WORDS = ("radio", "flash mode", "big brain", "testflight")
RETRYABLE_BLOCKERS = frozenset({
    "worktree_limit", "slot_full", "concurrent_limit", "thermal",
    "thermal_hold", "session_not_ready", "launch_failed", "worktree_add_race",
})
BUSY_STATES = frozenset({"dispatched", "running", "reported"})
# Owner-carded outcomes are not dispatchable supply once Melisa has spent
# her bounded strand adoptions at that head: re-offering them was the
# Dec 14 Mac claim churn (same tasks claimed, carded, re-added every
# cycle, Dan 0/3). A strand carded before the bound is adoptable supply.
OWNER_CARDED_OUTCOMES = frozenset({"resume_exhausted"})
STRAND_ADOPT_LIMIT = 2  # mirrors manager.STRAND_ADOPT_WITH_COMMITS_LIMIT
TERMINAL_STATES = frozenset({"blocked", "interrupted", "folded", "failed"})


def _text(value) -> str:
    return str(value or "").strip()


def successor_minting_enabled(settings=None, env=None) -> bool:
    """Is successor minting switched on? Off unless explicitly enabled.

    Job 666: the default is off, so an unset env var means no successor is
    ever minted. A boolean (or truthy string) ``producer_successors``
    attribute on the settings object is the config gate and wins over the
    environment.
    """
    override = getattr(settings, "producer_successors", None)
    if isinstance(override, bool):
        return override
    if isinstance(override, str):
        return override.strip().lower() in TRUTHY
    source = os.environ if env is None else env
    return _text(source.get(SUCCESSOR_MINTING_ENV)).lower() in TRUTHY


def is_successor_title(title) -> bool:
    """True for a producer successor title (any phase, or gate-prep copy)."""
    text = _text(title)
    return bool(SUCCESSOR_TITLE_RE.search(text)) or text.casefold().startswith(
        "successor gate-prep:"
    )


def burned_successor_sources(tasks) -> set[int]:
    """Source job numbers whose successor was cancelled or failed (job 666).

    The manager cancels churn instead of deleting it, so the cancelled
    titles stay in the store. Counting them as burn marks keeps the producer
    from re-minting the same root under a new phase name.
    """
    burned: set[int] = set()
    for task in tasks or ():
        if _text(getattr(task, "state", "")) not in BURNED_SUCCESSOR_STATES:
            continue
        for match in SUCCESSOR_TITLE_RE.finditer(_text(getattr(task, "title", ""))):
            burned.add(int(match.group(1)))
    return burned


def job_number(title) -> int:
    match = re.search(r"\bjob\s*(\d+)\b", _text(title), re.IGNORECASE)
    return int(match.group(1)) if match else 0


def superseded_numbers(tasks) -> set[int]:
    """Job numbers a newer approved fold-prep/bundle/successor already covers."""
    superseded: set[int] = set()
    for task in tasks or ():
        if _text(getattr(task, "state", "")) != "approved":
            continue
        title = _text(getattr(task, "title", ""))
        lowered = title.lower()
        if not any(word in lowered for word in ("fold-prep", "foldprep", "bundle", "successor")):
            continue
        own = job_number(title)
        for match in re.finditer(r"\b(\d{2,4})\s*-\s*(\d{2,4})\b", title):
            lo, hi = int(match.group(1)), int(match.group(2))
            if 0 < hi - lo <= 12:
                superseded.update(range(lo, hi + 1))
        for match in re.finditer(r"\((\d+)\s+successor\)", lowered):
            superseded.add(int(match.group(1)))
        if own:
            superseded.discard(own)
    return superseded


def _root(title) -> str:
    text = _text(title).lower().replace("-", " ")
    text = re.sub(r"\bjob\s*\d+\b", " ", text)
    text = re.sub(r"\b(successor|fold prep|foldprep|gate prep|bundle gate)\b", " ", text)
    text = re.sub(r"\b(mac|dell|surface)\b", " ", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())[:120]


def _age_seconds(stamp, now=None):
    text = _text(stamp)
    if not text:
        return None
    try:
        from datetime import datetime, timezone
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        from datetime import timezone
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0.0, float(now or time.time()) - moment.timestamp())


def _jobs_by_task(jobs):
    by_task: dict[str, list] = {}
    for job in jobs or ():
        spec = getattr(job, "spec", None) or {}
        task_id = _text(spec.get("task_id"))
        if task_id:
            by_task.setdefault(task_id, []).append(job)
    return by_task


def _latest_job(rows):
    return max(rows, key=lambda j: _text(getattr(j, "updated_at", ""))) if rows else None


def _latest_outcome(job) -> str:
    for report in reversed(list(getattr(job, "reports", None) or [])):
        if isinstance(report, dict) and _text(report.get("outcome")):
            return _text(report.get("outcome"))
    return ""
_UNMERGED_CACHE: dict = {}
_UNMERGED_TTL_SECONDS = 120.0


def _unmerged_branches(settings) -> set:
    """Local branches holding commits not in the batch HEAD.

    Dec 14 2026 Surface refill churn: the producer offered tasks whose
    branch already held old-base commits (569/547/551/647/648); the
    manager read the old head as a fresh commit and killed each Dan in
    ~90s with out_of_scope on intervening batch paths, so slots
    refilled forever without sustained building. Such a task is a
    strand/successor question, not dispatchable supply: its successor
    (fresh branch) is the supply. A git failure answers empty and the
    old behaviour holds, never starving supply on a probe error."""
    batch = getattr(settings, "batch_worktree", None)
    if not batch:
        return set()
    # Dec 16 11:54 PT: git branch --merged over 615 branches ran
    # every ~10s cycle (~1.25s under load). Branch truth for supply
    # filtering tolerates 120s; cache per batch worktree.
    _key = str(batch)
    _hit = _UNMERGED_CACHE.get(_key)
    if _hit is not None and time.monotonic() - _hit[0] < _UNMERGED_TTL_SECONDS:
        return set(_hit[1])
    try:
        import subprocess
        def refs(args):
            out = subprocess.run(
                ["git", "-C", str(batch)] + args,
                capture_output=True, text=True, timeout=15)
            if out.returncode != 0:
                return None
            return {line.strip().lstrip("*+ ").strip()
                    for line in out.stdout.splitlines() if line.strip()}
        all_branches = refs(
            ["for-each-ref", "--format=%(refname:short)", "refs/heads"])
        merged = refs(["branch", "--merged", "HEAD",
                       "--format=%(refname:short)"])
        if all_branches is None or merged is None:
            return set()
        _result = all_branches - merged
        _UNMERGED_CACHE[_key] = (time.monotonic(), set(_result))
        return _result
    except Exception:
        return set()


def _owner_gated(rows, moment, task=None) -> bool:
    """True when a blocked strand_needs_owner card gates this task out
    of supply, exactly as melisa.approved_supply decides it: the latest
    report of a blocked record is the strand card and it is younger
    than STRAND_OWNER_GATE_SECONDS. An unreadable stamp gates (age 0),
    matching approved_supply. With the task row, a strand card
    whose adopt budget was burned by infra settles does not gate
    (Dec 16 13:11 PT Mac eligible 0 beside listed 59)."""
    if task is not None:
        return one_list.strand_owner_gated(
            task, rows, float(moment),
            gate_seconds=STRAND_OWNER_GATE_SECONDS,
            adopt_limit=STRAND_ADOPT_LIMIT)
    for job in rows or ():
        if _text(getattr(job, "state", "")) != "blocked":
            continue
        for report in reversed(list(getattr(job, "reports", None) or [])):
            if not isinstance(report, dict):
                continue
            if _text(report.get("outcome")) != "strand_needs_owner" \
                    and _text(report.get("blocker_code")) \
                    != "strand_with_commits":
                break
            stamp = _text(report.get("finished_at")
                          or report.get("reported_at"))
            age = _age_seconds(stamp, moment)
            if age is None:
                age = 0.0
            if age < STRAND_OWNER_GATE_SECONDS:
                return True
            break
    return False


def _blocker_code(job) -> str:
    for report in reversed(list(getattr(job, "reports", None) or [])):
        if isinstance(report, dict):
            code = _text(report.get("blocker_code"))
            if code:
                return code
            blocker = report.get("blocker")
            if isinstance(blocker, dict) and _text(blocker.get("code")):
                return _text(blocker.get("code"))
    return ""


class ServeSingleton:
    """One Melisa serve per host: heartbeat lock, stale owner replaced."""

    def __init__(self, data_dir, host, *, pid=None, ttl=SINGLETON_TTL_SECONDS,
                 code_stamp=""):
        self.path = Path(data_dir) / "melisa" / "serve-singleton.json"
        self.host = _text(host).lower()
        self.pid = int(pid or os.getpid())
        self.ttl = int(ttl)
        self.code_stamp = _text(code_stamp)
        self.acquired = False
        self.reason = ""

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"pid": self.pid, "host": self.host,
                   "code_stamp": self.code_stamp,
                   "heartbeat_at": now_iso(), "heartbeat_epoch": time.time()}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def acquire(self) -> bool:
        from curator_team.store import process_alive
        current = self._read()
        owner = int(current.get("pid") or 0)
        age = time.time() - float(current.get("heartbeat_epoch") or 0)
        owner_stamp = _text(current.get("code_stamp"))
        stale_code = bool(self.code_stamp
                          and owner_stamp != self.code_stamp)
        if owner and owner != self.pid and age <= self.ttl \
                and process_alive(owner) and not stale_code:
            self.reason = (
                f"another Melisa serve (pid {owner}) already owns the {self.host} "
                f"singleton (heartbeat {age:.0f}s ago); this serve exits, one serve only")
            return False
        self._write()
        self.acquired = True
        self.reason = f"serve singleton acquired by pid {self.pid} on {self.host}"
        if owner and owner != self.pid and stale_code \
                and age <= self.ttl and process_alive(owner):
            self.reason += (
                f" (took over from stale-code owner pid {owner}: owner "
                f"code stamp {owner_stamp or 'none'} != on-disk "
                f"{self.code_stamp}; the stale serve exits on its next "
                "heartbeat, deployed code runs without a manual kill)")
        elif owner and owner != self.pid:
            self.reason += f" (replaced stale owner pid {owner}, heartbeat {age:.0f}s ago)"
        return True

    def heartbeat(self) -> bool:
        """Refresh ownership; False when another serve took over (exit)."""
        current = self._read()
        if int(current.get("pid") or 0) not in (0, self.pid):
            self.reason = "serve singleton taken over by another serve; this serve exits"
            return False
        self._write()
        return True

    def release(self) -> None:
        if int(self._read().get("pid") or 0) == self.pid:
            try:
                self.path.unlink()
            except OSError:
                pass


def _strand_info(job) -> dict:
    for report in reversed(list(getattr(job, "reports", None) or [])):
        if isinstance(report, dict) and isinstance(report.get("strand"), dict):
            return report["strand"]
    return {}


def _create_successor(store, source_task, source_job, host, number, phase="fold-prep"):
    """One standing-approved fold-prep successor task, host-directed."""
    from curator.tasks import Task, scope_digest
    label = HOST_LABEL.get(host, host.title())
    src_num = job_number(getattr(source_task, "title", ""))
    src_title = _text(getattr(source_task, "title", ""))
    state = _text(getattr(source_job, "state", ""))
    if phase == STRAND_ADOPT_PHASE[1]:
        strand = _strand_info(source_job)
        title = (f"Job {number} {label} {src_num} {phase} successor on the "
                 f"{label}: adopt stranded commits onto current batch")[:200]
        goal = (
            f"strand-adopt successor for job {src_num} ('{src_title}'): the "
            f"original strand branch '{_text(strand.get('branch'))}' at "
            f"{_text(strand.get('branch_head'))[:12]} holds "
            f"{strand.get('commits') or 'unlanded'} commit(s) Melisa already "
            "resumed at the adopt limit with no new commit, so re-offering "
            "the original is churn. Adopt the work properly on this fresh "
            "branch: cherry-pick/rebase the stranded commits in order onto "
            "the current batch head, resolve conflicts keeping both sides' "
            "intent, run the focused tests for the touched modules, commit "
            "EARLY <=15min. If the work already landed on batch, prove it "
            "with git cherry/ancestor evidence and make no duplicate change. "
            "If a commit cannot land, card the exact conflict/failure "
            "evidence instead of re-stranding silently. Melisa-routed only, "
            "one-list take-remove before Dan order, no manager/loop direct "
            "Dan. Focused tests only (no full-suite pytest on Dell). Preserve the "
            "strand branch, no login/cred/Radio/silent-call re-enable/merge "
            f"main. {label} only. Original goal: "
            + (_text(getattr(source_task, "goal", "")) or src_title)
        )[:8000]
    else:
        title = (f"Job {number} {label} {src_num} {phase} successor on the {label}: "
                 f"bundle gate live retest")[:200]
        goal = (
            f"{phase} successor for job {src_num} ('{src_title}', terminal state {state}) "
            f"on the {label}: verify against the current batch head, bundle the focused "
            "tests, fold/deploy same head (check origin, no rollback), live retest that "
            "the slot refills. If the original work already landed, prove it with git "
            "evidence and make no duplicate change. Melisa-routed only, one-list "
            "take-remove before Dan order, no manager/loop direct Dan. Focused tests "
            "only, commit EARLY <=15min (no full-suite pytest on Dell). "
            "Preserve backups, no login/cred/"
            f"Radio/merge main. {label} only. Original goal: "
            + (_text(getattr(source_task, "goal", "")) or src_title)
        )[:8000]
    task = Task(
        task_id="t-" + secrets.token_hex(6),
        project_id=_text(getattr(source_task, "project_id", "")) or "cos",
        title=title,
        goal=goal,
        repository=_text(getattr(source_task, "repository", "")) or "0321-ops-COS/COS",
        branch=f"cos/{host}-{phase}-{src_num}-{number}-20261213"[:120],
        allowed_paths=list(getattr(source_task, "allowed_paths", None)
                           or ["src/curator_team/", "tests/", "docs/"]),
        allowed_tools=list(getattr(source_task, "allowed_tools", None)
                           or ["project-info", "git-status", "git-log"]),
        plan=list(getattr(source_task, "plan", None) or []),
        acceptance=list(getattr(source_task, "acceptance", None) or []),
        tool_requests=list(getattr(source_task, "tool_requests", None) or []),
        queue_priority=75,
    )
    task.note("proposed", "curator", "supply producer fold-prep successor staged")
    task.note("planned", "curator", "plan drafted; no tool has run")
    task.note("awaiting_approval", "curator", "submitted under standing direction")
    task.approver = "owner-standing-direction"
    task.approval_note = ("Dec 13 2026 sustained Melisa 8/8: Curator supply producer "
                          "keeps dispatchable depth ahead of Dan finish; Melisa removes as she takes.")
    task.approved_at = now_iso()
    task.approval_digest = scope_digest(task)
    task.note("approved", "curator",
              f"standing-approved fold-prep successor of job {src_num} ({state})")
    store.save(task)
    return task


def _release_idle_slots(coordinator, host, now_epoch) -> list:
    """Idle-done Dan must not hold a building slot (Dec 13 23:58 PT:
    Mac 1651 idle_prompt 9 min, manage driver polling, slot-full cycles
    beside depth-12 supply). A dispatched job on this host whose pane
    reads idle/dead and whose record has settled >240s releases its
    live slot for refill; the worktree and record are preserved held
    for harvest/fold, and a working/fresh pane is never touched.
    Surface has no tmux pane proof over SSH, so it is skipped here."""
    if host == "surface":
        return []
    released = []
    try:
        from curator_team.clearing import _pane_kind
        from datetime import datetime, timezone
        for job in coordinator.store.all():
            if _text(getattr(job, "state", "")) not in BUSY_STATES:
                continue
            if _text(getattr(job, "build_host", "")).lower() not in ("", host):
                continue
            # Age from the dispatched history stamp, not updated_at:
            # the manage driver refreshes updated_at while polling an
            # idle pane, so a finished Dan never looked settled.
            stamp = ""
            for row in reversed(list(getattr(job, "history", []) or [])):
                if isinstance(row, dict) and row.get("state") == "dispatched":
                    stamp = _text(row.get("at")); break
            stamp = stamp or _text(getattr(job, "created_at", ""))
            try:
                age = now_epoch - datetime.fromisoformat(
                    stamp.replace("Z", "+00:00")).timestamp()
            except Exception:
                continue
            if age < 120:
                continue
            if _pane_kind(job.job_id) not in ("idle", "dead"):
                continue
            try:
                if coordinator.store.release_slot(job.job_id, "terminal"):
                    released.append(job.job_id)
            except Exception:
                continue
    except Exception:
        return released
    return released


def _entry_gate_id(entry) -> str:
    entry = entry if isinstance(entry, dict) else {}
    gate_id = _text(entry.get("ledger_gate"))
    if gate_id:
        return gate_id
    match = re.match(r"Job \d+ ledger slice ([^:]+):",
                     _text(entry.get("title")))
    return match.group(1).strip() if match else ""


def _settle_epochs(rows, moment) -> list:
    """Terminal settle epochs across a task's job records."""
    epochs = []
    for job in rows or ():
        if _text(getattr(job, "state", "")) not in TERMINAL_STATES:
            continue
        for report in getattr(job, "reports", None) or ():
            if not isinstance(report, dict):
                continue
            age = _age_seconds(
                report.get("finished_at") or report.get("reported_at"),
                moment)
            if age is not None:
                epochs.append(moment - age)
        age = _age_seconds(getattr(job, "updated_at", ""), moment)
        if age is not None:
            epochs.append(moment - age)
    # One settle writes both a report stamp and updated_at; collapse
    # epochs <180s apart so a single settle never counts twice
    # (live Dec 16: double-count quarantined 24 of 30 pool tasks).
    deduped = []
    for epoch in sorted(epochs):
        if deduped and epoch - deduped[-1] < 180:
            deduped[-1] = epoch
        else:
            deduped.append(epoch)
    return deduped


def _instant_settle_streak(job) -> int:
    """Consecutive session_not_ready settles at the tail of a job."""
    rows = [r for r in (getattr(job, "runs", None) or [])
            if isinstance(r, dict)]
    streak = 0
    for row in reversed(rows):
        outcome = _text(row.get("outcome"))
        blocker = row.get("blocker")
        code = _text(blocker.get("code")) if isinstance(blocker, dict) \
            else _text(blocker)
        if outcome == "session_not_ready" or code == "session_not_ready":
            streak += 1
        else:
            break
    if rows:
        return streak
    for report in reversed(list(getattr(job, "reports", None) or [])):
        if not isinstance(report, dict):
            continue
        if _text(report.get("outcome")) == "session_not_ready" \
                or _text(report.get("blocker_code")) == "session_not_ready":
            streak += 1
        else:
            break
    return streak


def produce(*, host, settings, coordinator, depth=DEPTH, now=None,
            successor_minting=None, empty_seats=None,
            account_open=None) -> dict:
    """One Curator supply pass for this host. Adds only; never orders Dan.

    ``successor_minting`` is an explicit override for tests and the CLI; when
    it is ``None`` (the normal path) the config/env gate decides and the
    default is off (job 666).
    """
    host = _text(host).lower()
    moment = float(now or time.time())
    minting = (
        successor_minting_enabled(settings)
        if successor_minting is None
        else bool(successor_minting)
    )
    result = {"kind": "curator-supply-producer", "at": now_iso(), "host": host,
              "depth_target": int(depth), "depth_before": 0, "depth_after": 0,
              "added": [], "reoffers": [], "successors": [],
              "add_rejections": [],
              "entries_without_local_task": [],
              "idle_slots_released": [],
              "stranded_claims_released": [],
              "ledger_taken_not_building": [],
              "listed_total": 0, "eligible_before": 0,
              "eligible_after": 0, "ineligible_listed": 0,
              "duplicate_gate_entries": [], "skipped": [],
              "quarantined": [], "cooldown_waived": [],
              "holders_pruned": [], "full_pool": False,
              "pool_dispatchable": 0, "taken_duplicates_pruned": 0,
              "empty_seats": empty_seats, "account_open": account_open,
              "account_blocked": False, "target_reason": "",
              "successor_minting": "on" if minting else "off",
              "limbo": False, "burned_successor_sources": [], "reason": ""}
    # Dec 15 2026 owner stop: under the one-list hold the producer adds
    # nothing and releases nothing; COS supply stays exactly as held.
    try:
        from curator_team.one_list import hold_state as _hold_state
        _hold = _hold_state(settings.data_dir)
    except Exception:
        _hold = None
    if _hold:
        result["hold"] = _hold
        result["reason"] = ("one-list hold active (owner stop Dec 15 2026); "
                            "producer adds nothing, COS supply held")
        return result
    result["idle_slots_released"] = _release_idle_slots(coordinator, host, moment)
    try:
        from curator.config import load_settings
        from curator.tasks import TaskStore
        store = TaskStore(load_settings().data_dir / "tasks")
        tasks = store.all()
    except Exception as exc:
        result["reason"] = f"task store unreadable: {type(exc).__name__}: {exc}"[:300]
        return result
    try:
        peek = coordinator._one_list().peek()
    except Exception as exc:
        result["reason"] = f"one list unreachable: {type(exc).__name__}: {exc}"[:300]
        return result
    entries = list(peek.get("entries") or [])
    result["listed_before"] = len(entries)
    taken_rows = list(peek.get("taken") or [])
    # Duplicate queued gate entries prune at the choke (keep highest
    # priority / earliest); depth below counts distinct gates anyway.
    try:
        _dup = coordinator._one_list().prune_duplicates(
            reason="duplicate queued gate entry; one gate, one entry",
            host=host)
        result["duplicate_gate_entries"] = list(_dup.get("pruned") or [])
        if result["duplicate_gate_entries"]:
            peek = coordinator._one_list().peek()
            entries = list(peek.get("entries") or [])
            taken_rows = list(peek.get("taken") or [])
    except Exception:
        pass
    entry_ids = {_text(e.get("task_id")) for e in entries}
    by_id = {_text(getattr(t, "task_id", "")): t for t in tasks}
    # Holder prune (Dec 16 audit): listed entries that can never
    # dispatch here -- owner-gated strands (726-731 sat listed beside
    # eligible 0), owner-carded/empty-diff settles, burned task states,
    # proven/held gates -- are pruned from the list by name. The task
    # record is preserved; it re-lists when it is dispatchable again.
    # Building, live-claimed, routed-other-host and no-local-task
    # entries (another host's work, e.g. the Surface canary) are kept.
    _jobs_early = _jobs_by_task(coordinator.store.all())
    _gates_early = {}
    try:
        from curator_team import project_ledger as _pl_holder
        _ledger_holder = _pl_holder.load_ledger(settings.data_dir) or {}
        _gates_early = {_text(g.get("id")): g
                        for g in (_ledger_holder.get("gates") or [])
                        if isinstance(g, dict) and _text(g.get("id"))}
    except Exception:
        _gates_early = {}
    _holder_ids = []
    for _entry in entries:
        _tid = _text(_entry.get("task_id"))
        # Queue churn root (Dec 16 13:00 PT): Dell full-pool lists
        # ~43 eligible-on-Dell entries, Mac holder-pruned the same
        # 43 as ineligible-on-Mac, every 10s cycle. An entry another
        # host's producer listed is that host's eligible supply;
        # only its origin host may holder-prune it.
        _origin = _text(_entry.get("origin_host")).lower()
        # Dec 16 16:57 PT incoming-135 root: origin-less manual/detailed
        # entries were holder-prunable by EVERY host and vanished
        # untaken. Only the origin host's producer may holder-prune;
        # origin-less entries are never producer-pruned.
        if _origin != host:
            continue
        # Fresh explicit resume listed after the card/settle it answers
        # is exempt: pruning it for that evidence deletes the owner's
        # reopen. Cancelled/rejected stays prunable (terminal kill).
        _task0 = by_id.get(_tid)
        # A later settle (the resumed run finishing complete-ev0)
        # must not strip the exemption either: the entry stays in
        # the durable queue until taken with evidence or cancelled.
        if _text(getattr(_task0, "state", "")) not in {
                "cancelled", "rejected"} and one_list.resume_exempt(_entry):
            continue
        _task = by_id.get(_tid)
        if _task is None:
            continue
        _rows = _jobs_early.get(_tid, [])
        if any(_text(getattr(j, "state", "")) in BUSY_STATES
               for j in _rows):
            continue
        _held_claim = coordinator.claims.holder(_tid, now=moment)
        if _held_claim and not _held_claim.get("expired"):
            continue
        _gate = _gates_early.get(_entry_gate_id(_entry))
        _latest = _latest_job(_rows)
        _outcome = _latest_outcome(_latest) if _latest else ""
        if (_text(getattr(_task, "state", "")) in
                {"complete", "cancelled", "failed", "rejected"}
                or _owner_gated(_rows, moment, task=_task)
                or _outcome in OWNER_CARDED_OUTCOMES
                or _outcome == "empty_diff"
                or (_gate is not None and (
                    _gate.get("held")
                    or _text(_gate.get("status")) in {"proven", "held"}))):
            _holder_ids.append(_tid)
    if _holder_ids:
        try:
            _pruned = coordinator._one_list().prune(
                _holder_ids,
                reason="ineligible holder pruned by producer: "
                       "owner-gated/burned/proven-gate entry cannot "
                       "dispatch; task record preserved",
                holders=True, host=host)
            result["holders_pruned"] = list(_pruned.get("pruned") or [])
            if result["holders_pruned"]:
                peek = coordinator._one_list().peek()
                entries = list(peek.get("entries") or [])
                taken_rows = list(peek.get("taken") or [])
                entry_ids = {_text(e.get("task_id")) for e in entries}
        except TypeError:
            pass
        except Exception:
            pass
    # Entries with no local task are another host's work on the one
    # list (Dec 14 Surface: 11 Dell + Mac strand-adopt entries beside
    # depth 0). Name the routed host so the journal reads as sync
    # truth -- other-host supply present, none of it dispatchable
    # here -- never as missing local work.
    from curator_team.build_host import is_mac_only_work
    result["entries_without_local_task"] = [
        {"task_id": _text(e.get("task_id")), "title": _text(e.get("title")),
         "routed_host": "mac" if is_mac_only_work(SimpleNamespace(title=_text(e.get("title")), display_name="", branch=_text(e.get("branch")))) else "any"}
        for e in entries if _text(e.get("task_id")) not in by_id]
    jobs_by_task = _jobs_by_task(coordinator.store.all())
    superseded = superseded_numbers(tasks)
    burned = burned_successor_sources(tasks)
    result["burned_successor_sources"] = sorted(burned)
    unmerged_branches = _unmerged_branches(settings)
    claims = coordinator.claims

    def live_claim(task_id):
        held = claims.holder(task_id, now=moment)
        return held if held and not held.get("expired") else {}

    def dispatchable(task, *, resume_complete_ev0=False) -> bool:
        if task is None:
            return False
        _state = _text(getattr(task, "state", ""))
        if _state != "approved" and not (
                resume_complete_ev0 and _state == "complete"
                and not (getattr(task, "evidence", None) or [])):
            # Dec 16 18:38 PT: an explicit resume entry whose record
            # settled complete with zero evidence is false-complete
            # work Melisa must still process (719/839 sat listed,
            # eligible 0). Cancelled/rejected/complete-with-evidence
            # never revive here.
            return False
        title = _text(getattr(task, "title", ""))
        if any(word in title.lower() for word in HELD_WORDS):
            return False
        # Job 666: with minting off, a successor copy is not substantive
        # supply, so it never counts toward depth or fills a slot.
        if not minting and is_successor_title(title):
            return False
        if job_number(title) in superseded:
            return False
        # Dec 15 22:47 PT: unmerged branch alone is a resumable
        # interrupted job, not a strand (Mac eligible 1 beside
        # Queued 10). Strand owner outcome + adopt limit below
        # still gate true strands.
        if routing_skip_reason(host, task):
            return False
        rows = jobs_by_task.get(_text(getattr(task, "task_id", "")), [])
        if any(_text(getattr(j, "state", "")) in BUSY_STATES for j in rows):
            return False
        if any(_text(getattr(j, "state", "")) == "folded" for j in rows):
            return False
        latest = _latest_job(rows)
        _reopened = bool(latest is not None and one_list._stamp_after(
            one_list.reopen_at(task),
            one_list.latest_terminal_stamp(rows)))
        if latest is not None and not _reopened and _latest_outcome(latest) in OWNER_CARDED_OUTCOMES:
            return False
        # Dec 14 Mac churn: fold_failed/empty_diff strands were re-offered
        # every cycle (attempts 29-37, Dan re-committing proof docs).
        # empty_diff means no change against batch: settled, never supply.
        # fold_failed gets one retry (a fold fix may land), then it is an
        # owner-carded strand, not dispatchable supply.
        if latest is not None and not _reopened and _latest_outcome(latest) == "empty_diff":
            return False
        if latest is not None and _latest_outcome(latest) == "fold_failed":
            runs = sum(len(list(getattr(j, "runs", None) or [])) for j in rows)
            if runs >= 2:
                return False
        if latest is not None and _latest_outcome(latest) == "strand_needs_owner":
            head = ""
            for report in reversed(list(getattr(latest, "reports", None) or [])):
                if isinstance(report, dict) and isinstance(report.get("strand"), dict):
                    head = _text(report["strand"].get("branch_head"))
                    break
            adopted = (
                one_list.adopts_at_head_after_reopen(task, rows, head)
                if head else 0
            )
            if adopted >= STRAND_ADOPT_LIMIT:
                return False
        if _owner_gated(rows, moment, task=task):
            return False
        if live_claim(_text(getattr(task, "task_id", ""))):
            return False
        return True

    # Stranded claims: claimed but never taken/dispatched, or taken and
    # terminal (blocked/interrupted) with the claim still held. Dec 14 Mac
    # root: every Mac candidate was taken, blocked in seconds, and then
    # excluded by its own 30-min claim while off the list, so the producer
    # only re-offered one job per claim expiry and depth stayed 0 beside
    # 20 approved Mac tasks. Release stranded claims for approved work
    # routed to this host whether or not the entry is still listed; a
    # busy job or a fresh claim (< grace) is never touched.
    entry_titles = {_text(e.get("task_id")): _text(e.get("title")) for e in entries}
    stranded_ids = list(entry_titles)
    for task in tasks:
        task_id = _text(getattr(task, "task_id", ""))
        if not task_id or task_id in entry_ids:
            continue
        if _text(getattr(task, "state", "")) != "approved":
            continue
        if routing_skip_reason(host, task):
            continue
        stranded_ids.append(task_id)
    for task_id in stranded_ids:
        held = claims.holder(task_id, now=moment)
        if not held:
            continue
        rows = jobs_by_task.get(task_id, [])
        if any(_text(getattr(j, "state", "")) in BUSY_STATES for j in rows):
            continue
        age = _age_seconds(held.get("claimed_at"), moment)
        if age is not None and age > STRANDED_CLAIM_SECONDS:
            try:
                claims.release(task_id, host=_text(held.get("host")) or host)
                title = entry_titles.get(task_id) or _text(
                    getattr(by_id.get(task_id), "title", ""))
                result["stranded_claims_released"].append(
                    {"task_id": task_id, "title": title,
                     "claim_age_seconds": int(age),
                     "expired": bool(held.get("expired"))})
            except Exception:
                pass

    # Ledger gates for eligible counting (proven/held/parked slices
    # are not supply; a validated slice with its gate field
    # materializes on this host and counts without a local row).
    _gates_by_id = {}
    try:
        from curator_team import project_ledger as _pl_early
        _ledger_early = _pl_early.load_ledger(settings.data_dir) or {}
        _gates_by_id = {_text(g.get("id")): g
                        for g in (_ledger_early.get("gates") or [])
                        if isinstance(g, dict) and _text(g.get("id"))}
    except Exception:
        _pl_early = None
    _building_task_ids = {
        _text((getattr(j, "spec", None) or {}).get("task_id"))
        for j in coordinator.store.all()
        if _text(getattr(j, "state", "")) in BUSY_STATES}

    def entry_eligible(entry) -> bool:
        """Dispatchable on this host right now (Dec 16 09:13 PT).

        Listed is not eligible: Surface-targeted holders, duplicate
        gates, building gates, proven/held/parked slices, and
        entries with no local task and no materializable gate field
        never count toward depth.
        """
        tid = _text(entry.get("task_id"))
        title = _text(entry.get("title"))
        if not tid or tid in _building_task_ids:
            return False
        if any(word in title.lower() for word in HELD_WORDS):
            return False
        if not minting and is_successor_title(title):
            return False
        routed = _text(entry.get("routed_host")).lower()
        if routed and routed != host:
            return False
        if "MELISA-PROOF" in title:
            try:
                from curator_team.build_host import device_hint
                hint = device_hint(SimpleNamespace(
                    title=title, display_name=""))
            except Exception:
                hint = ""
            if hint and hint != host:
                return False
        gate_id = _entry_gate_id(entry)
        gate = _gates_by_id.get(gate_id) if gate_id else None
        if gate_id and gate is not None:
            if gate.get("held") or _text(gate.get("status")) in {
                    "proven", "held"}:
                return False
            if _pl_early is not None:
                try:
                    from datetime import datetime, timezone
                    _moment = datetime.fromtimestamp(moment, timezone.utc)
                    if _pl_early._parked_until(gate, _moment) is not None:
                        return False
                except Exception:
                    pass
            if _text(gate.get("slice_state")) == "building" \
                    and _text(gate.get("slice_task_id")) \
                    and _text(gate.get("slice_task_id")) != tid \
                    and _text(gate.get("slice_task_id")) \
                    in _building_task_ids:
                return False
        task = by_id.get(tid)
        if task is not None:
            return dispatchable(
                task, resume_complete_ev0=one_list.resume_exempt(entry))
        # No local row: only a validated ledger slice carrying its
        # gate field materializes here (approved_supply). A
        # fieldless slice or another host's named job does not.
        return bool(gate_id and _text(entry.get("ledger_gate"))
                    and gate is not None)

    def current_depth() -> int:
        """Eligible dispatchable depth, distinct gate/task."""
        keys = set()
        for e in entries:
            if entry_eligible(e):
                keys.add(_entry_gate_id(e) or _text(e.get("task_id")))
        return len(keys)

    result["depth_before"] = current_depth()
    result["eligible_before"] = result["depth_before"]
    result["listed_total"] = len(entries)
    result["ineligible_before"] = max(
        0, result["listed_before"] - result["depth_before"])
    result["ineligible_listed"] = max(
        0, len(entries) - result["depth_before"])

    # Account-aware eligible target (Dec 16 09:13 PT): empty seats
    # that can actually start on this host, plus buffer. Explicit
    # empty_seats/account_open win (tests, callers that know); live
    # serve auto-detects from Melisa's seat truth + account
    # candidates when depth is the default. Account-blocked = 0:
    # no minting for seats that cannot start.
    target_depth = int(depth)
    result["target_reason"] = f"explicit depth {int(depth)}"
    _empty, _open = empty_seats, account_open
    if _empty is None and _open is None and int(depth) == DEPTH \
            and hasattr(coordinator, "seat_snapshot") \
            and hasattr(coordinator, "_account_candidates"):
        try:
            _snap = coordinator.seat_snapshot(host)
            if not _snap.get("unknown") and _snap.get("used") is not None:
                _empty = max(0, int(_snap.get("cap") or 0)
                             - int(_snap.get("used") or 0))
                _facts = coordinator._account_candidates()
                _open = bool(_facts.get("candidates"))
                if not _open and hasattr(coordinator, "_fleet_active") \
                        and not coordinator._fleet_active():
                    _open = True  # legacy single sign-in, unchanged
        except Exception:
            _empty, _open = None, None
    if _empty is not None:
        result["empty_seats"] = int(_empty)
        result["account_open"] = bool(_open) if _open is not None else None
        if _open is False:
            target_depth = 0
            result["account_blocked"] = True
            result["target_reason"] = (
                f"account-blocked on {host}: {int(_empty)} empty seat(s) "
                "cannot start (no open/owned label); minting nothing")
        else:
            target_depth = min(DEPTH, int(_empty) + SUPPLY_BUFFER)
            result["target_reason"] = (
                f"{int(_empty)} startable empty seat(s) on {host} "
                f"+ buffer {SUPPLY_BUFFER}")
    result["depth_target"] = target_depth
    # Live serve (no explicit depth/seats): list the FULL eligible
    # pool once. Explicit-depth callers (tests, ledger) keep the
    # eligible-depth target. Account-blocked mints nothing either way.
    full_pool = bool(
        empty_seats is None and account_open is None
        and int(depth) == DEPTH and not result["account_blocked"])
    result["full_pool"] = full_pool
    eligible_target = target_depth

    # Candidates: approved, routed here, deduped by root and branch.
    candidates = []
    # Routing: only entries routed to THIS host dedupe its candidates.
    # Dec 14: the one list held Dell/Surface entries only, and their
    # host-stripped roots could block Mac candidates of the same root
    # even though that work can never dispatch here.
    # Only eligible listed work dedupes candidates: an ineligible
    # holder (other-host, dead slice, no local task) must not block
    # the named job that can actually dispatch here. Building work
    # dedupes too: a queued duplicate of a building root/gate is
    # not supply.
    seen_roots = {_root(e.get("title")) for e in entries
                  if entry_eligible(e)}
    seen_branches = {_text(e.get("branch")) for e in entries
                     if entry_eligible(e) and _text(e.get("branch"))}
    for _job in coordinator.store.all():
        if _text(getattr(_job, "state", "")) in BUSY_STATES:
            _spec = getattr(_job, "spec", None) or {}
            _title = _text(_spec.get("title")) or _text(
                getattr(_job, "display_name", ""))
            if _title:
                seen_roots.add(_root(_title))
    for task in tasks:
        task_id = _text(getattr(task, "task_id", ""))
        if task_id in entry_ids or not dispatchable(task):
            continue
        if _entry_gate_id({"title": _text(getattr(task, "title", ""))}):
            continue  # ledger slice: replenish owns its gate
        root = _root(getattr(task, "title", ""))
        branch = _text(getattr(task, "branch", ""))
        if root in seen_roots or (branch and branch in seen_branches):
            continue
        seen_roots.add(root)
        if branch:
            seen_branches.add(branch)
        candidates.append(task)
    # Blocked transient re-offers first (they were taken and bounced),
    # then queue priority, then oldest.
    def candidate_key(task):
        rows = jobs_by_task.get(_text(getattr(task, "task_id", "")), [])
        latest = _latest_job(rows)
        reoffer = 0
        if latest is not None and _text(getattr(latest, "state", "")) == "blocked" \
                and _blocker_code(latest) in RETRYABLE_BLOCKERS:
            age = _age_seconds(getattr(latest, "updated_at", ""), moment)
            reoffer = 1 if age is not None and age >= BLOCKED_REOFFER_COOLDOWN_SECONDS else -1
        return (-reoffer, -int(getattr(task, "queue_priority", 0) or 0),
                _text(getattr(task, "created_at", "")))
    candidates.sort(key=candidate_key)
    result["pool_dispatchable"] = len(candidates)

    add = coordinator._one_list().add
    # Taken audit truth for reopen decisions (Dec 16 09:13 PT):
    # latest take per task/branch and every consumed reopen_id.
    _latest_take: dict[str, float] = {}
    _consumed_reopens = {
        _text(_rid) for _rid in (peek.get("consumed_reopen_ids") or [])
        if _text(_rid)}
    _consumed_reopen_at: dict[str, float] = {}
    for _row in taken_rows:
        if not isinstance(_row, dict):
            continue
        if _text(_row.get("reopen_id")):
            _consumed_reopens.add(_text(_row.get("reopen_id")))
            _age0 = _age_seconds(_row.get("taken_at"), moment)
            if _age0 is not None:
                _rid0 = _text(_row.get("reopen_id"))
                _consumed_reopen_at[_rid0] = max(
                    _consumed_reopen_at.get(_rid0, 0.0), moment - _age0)
        _taken_age = _age_seconds(_row.get("taken_at"), moment)
        if _taken_age is None:
            continue
        _taken_at = moment - _taken_age
        _num = job_number(_text(_row.get("title")))
        for _key in (_text(_row.get("task_id")), _text(_row.get("branch")),
                     f"job:{_num}" if _num else ""):
            if _key:
                _latest_take[_key] = max(_latest_take.get(_key, 0.0),
                                         _taken_at)
    def _bounded_reopen(base_id, evidence_epoch, fallback_take=0.0):
        """Fresh reopen id when new evidence postdates a consumed reopen.

        Dec 16 16:57 PT exactly-once deadlock: a consumed reopen_id
        blocked re-listing forever even after new terminal evidence (or
        a stale, not-building take) proved the work still needs doing.
        Mint exactly one fresh id per consumed take, keyed on that
        take, only when evidence postdates it or the take went stale;
        cooldown + spam quarantine still bound the churn.
        """
        current = base_id
        for _ in range(8):
            if current not in _consumed_reopens:
                return current
            consumed_at = _consumed_reopen_at.get(
                current, fallback_take or 0.0)
            if consumed_at and (
                    (evidence_epoch and evidence_epoch > consumed_at)
                    or moment - consumed_at >= STALE_TAKEN_SECONDS):
                # Append to the CURRENT candidate: recomputing
                # f"{base}-r{consumed_at}" when that id is itself
                # consumed (824: base and base-r<take> both in the
                # store set, neither in taken rows) looped forever
                # and fell back to the consumed base (Dec 16 18:38).
                current = f"{current}-r{int(consumed_at)}"
                continue
            return ""
        return current if current not in _consumed_reopens else ""

    for task in candidates:
        if not full_pool and current_depth() >= target_depth:
            break
        if len(result["added"]) >= FULL_POOL_MAX_ADDS_PER_CYCLE:
            break
        task_id = _text(getattr(task, "task_id", ""))
        rows = jobs_by_task.get(task_id, [])
        latest = _latest_job(rows)
        # Instant-settle quarantine: repeated session_not_ready on
        # the same task is launch churn, named and bounded, never
        # re-added every cycle. It retries after the window; a
        # different settle outcome resets the streak.
        # Spam quarantine: repeated terminal settles inside an hour
        # (any outcome) quarantine the task by name; re-adding it
        # every cycle was the 130x same-job churn.
        _settles = _settle_epochs(rows, moment)
        _recent_settles = [e for e in _settles
                           if moment - e < SPAM_SETTLE_WINDOW_SECONDS]
        if len(_recent_settles) >= SPAM_SETTLE_THRESHOLD and _settles \
                and moment - _settles[-1] < SPAM_QUARANTINE_SECONDS:
            _row = {"task_id": task_id,
                    "title": _text(getattr(task, "title", "")),
                    "reason": ("quarantined: repeated terminal settles "
                               f"({len(_recent_settles)} in the last "
                               "hour); spam re-add refused until the "
                               "quarantine window passes"),
                    "settles_last_hour": len(_recent_settles)}
            result["quarantined"].append(_row)
            result["skipped"].append(_row)
            continue
        if latest is not None \
                and _instant_settle_streak(latest) >= INSTANT_SETTLE_STREAK:
            _age = _age_seconds(getattr(latest, "updated_at", ""), moment)
            if _age is not None \
                    and _age < INSTANT_SETTLE_QUARANTINE_SECONDS:
                _row = {"task_id": task_id,
                        "title": _text(getattr(task, "title", "")),
                        "reason": ("quarantined: repeated "
                                   "session_not_ready instant settles; "
                                   "retry after quarantine window"),
                        "streak": _instant_settle_streak(latest)}
                result["quarantined"].append(_row)
                result["skipped"].append(_row)
                continue
        # Resume only on local terminal evidence (Dec 16 01:56 PT),
        # and only when that settle is not stale beside a later
        # take: a task taken after our last settle may be building
        # on another host. A stale take (no building evidence for
        # STALE_TAKEN_SECONDS) may resume exactly once.
        is_reoffer = bool(latest is not None and _text(
            getattr(latest, "state", "")) in TERMINAL_STATES)
        _branch = _text(getattr(task, "branch", ""))
        _num = job_number(_text(getattr(task, "title", "")))
        _take_at = max(_latest_take.get(task_id, 0.0),
                       _latest_take.get(_branch, 0.0) if _branch else 0.0,
                       _latest_take.get(f"job:{_num}", 0.0) if _num else 0.0)
        _settled_at = _text(getattr(latest, "updated_at", "")) \
            if latest is not None else ""
        _settled_age = _age_seconds(_settled_at, moment)
        _settled_epoch = (moment - _settled_age) \
            if _settled_age is not None else None
        _stale_taken = bool(_take_at and not is_reoffer
                            and (moment - _take_at)
                            >= STALE_TAKEN_SECONDS)
        if _take_at and not is_reoffer and not _stale_taken:
            result["skipped"].append({
                "task_id": task_id,
                "title": _text(getattr(task, "title", "")),
                "reason": ("already taken, no local terminal settle; "
                           "may be building on another host, resume "
                           "refused")})
            continue
        if _take_at and _settled_epoch is not None \
                and _settled_epoch <= _take_at \
                and (moment - _take_at) < STALE_TAKEN_SECONDS:
            result["skipped"].append({
                "task_id": task_id,
                "title": _text(getattr(task, "title", "")),
                "reason": ("taken after the latest local settle; "
                           "terminal evidence predates the take, "
                           "duplicate resume refused until stale")})
            continue
        if is_reoffer:
            age = _settled_age
            if age is not None and age < BLOCKED_REOFFER_COOLDOWN_SECONDS:
                # Cooldown is NEVER waived (Dec 16 spam root: waiving
                # it below target re-added instant settles every
                # cycle). Other pool work fills the seats meanwhile.
                result["skipped"].append({
                    "task_id": task_id,
                    "title": _text(getattr(task, "title", "")),
                    "reason": ("reopen cooldown: fresh terminal settle; "
                               "re-add refused until cooldown passes"),
                    "settle_age_seconds": int(age)})
                continue
        entry = one_list.entry_for_task(task)
        entry["origin_host"] = host
        resume = False
        reopen_id = ""
        if _stale_taken:
            # Taken long ago, no local terminal evidence, no building
            # evidence anywhere the audit can see: resume exactly
            # once per take (deterministic id keyed on the take).
            resume = True
            reopen_id = "producer-reopen-{}-take-{}".format(
                task_id, int(_take_at))
            reopen_id = _bounded_reopen(
                reopen_id, _settled_epoch or 0.0, _take_at) or reopen_id
            if reopen_id in _consumed_reopens:
                result["skipped"].append({
                    "task_id": task_id,
                    "title": _text(getattr(task, "title", "")),
                    "reason": ("stale-taken resume already consumed "
                               "for this take; exactly once"),
                    "reopen_id": reopen_id})
                continue
            from datetime import datetime as _dt2, timezone as _tz2
            entry["settled_at"] = _dt2.fromtimestamp(
                moment, _tz2.utc).isoformat(timespec="seconds")
            entry["added_reason"] = (
                "producer stale-taken resume: taken {}s ago, no "
                "local terminal settle, no building evidence; "
                "approved work re-listed once per take".format(
                    int(moment - _take_at)))
        if is_reoffer:
            resume = True
            # Exactly once per SETTLE, deterministic: job records are
            # reused across settles (same job_id, new updated_at),
            # so the settle stamp rides the id. Keying on job_id
            # alone consumed the id forever after the first take
            # (62 consumed-id rejections/cycle, depth 0, Dec 16
            # 09:13 PT). A retry before the take mints the same id;
            # the next settle mints the next.
            _stamp = re.sub(r"[^0-9]", "", _settled_at)[:14] or "nostamp"
            reopen_id = "producer-reopen-{}-{}-{}".format(
                task_id,
                _text(getattr(latest, "job_id", "")) or "nojob",
                _stamp)
            reopen_id = _bounded_reopen(
                reopen_id, _settled_epoch or 0.0, _take_at) or reopen_id
            if reopen_id in _consumed_reopens:
                result["skipped"].append({
                    "task_id": task_id,
                    "title": _text(getattr(task, "title", "")),
                    "reason": ("reopen already consumed for this "
                               "settle; exactly once per settle"),
                    "reopen_id": reopen_id})
                continue
            entry["settled_at"] = _settled_at
            entry["added_reason"] = (
                "producer resume: latest local job settled {} "
                "({}); approved work re-listed once per settle".format(
                    _text(getattr(latest, "state", "")),
                    _latest_outcome(latest) or _blocker_code(latest)
                    or "terminal"))
        try:
            added = add(entry, added_by="curator",
                        resume=resume, reopen_id=reopen_id)
        except TypeError:
            added = add(entry)
        except Exception as exc:
            result["reason"] = f"one-list add failed: {type(exc).__name__}: {exc}"[:300]
            break
        if not added.get("added"):
            result["add_rejections"].append({
                "task_id": task_id,
                "title": _text(getattr(task, "title", "")),
                "reason": _text(added.get("reason")) or "add refused, no reason given",
            })
        if added.get("added"):
            entries.append(one_list.entry_for_task(task))
            entry_ids.add(task_id)
            row = {"task_id": task_id,
                   "title": _text(getattr(task, "title", ""))}
            result["added"].append(row)
            if is_reoffer:
                result["reoffers"].append({
                    **row, "blocker": _blocker_code(latest),
                    "outcome": _latest_outcome(latest),
                    "reopen_id": reopen_id})

    # Still thin: successors from terminal jobs, deduped -- only when
    # successor minting is switched on (job 666, default off).
    if current_depth() < eligible_target and minting:
        existing_titles = " ".join(_text(getattr(t, "title", "")).lower() for t in tasks)
        sources = []
        for task in tasks:
            if _text(getattr(task, "state", "")) != "approved":
                continue
            if routing_skip_reason(host, task):
                continue
            if any(word in _text(getattr(task, "title", "")).lower()
                   for word in HELD_WORDS):
                continue  # held work never spawns supply successors
            num = job_number(getattr(task, "title", ""))
            if not num or num in superseded:
                continue
            if num >= 1000:
                continue  # producer successors do not spawn successors
            if num in burned:
                continue  # job 666: a cancelled/failed successor is never re-minted
            rows = jobs_by_task.get(_text(getattr(task, "task_id", "")), [])
            latest = _latest_job(rows)
            if latest is None:
                continue
            phase = next(
                (name for _base, name in SUCCESSOR_PHASES
                 if name != STRAND_ADOPT_PHASE[1]
                 and f"{num} {name} successor" not in existing_titles),
                None,
            )
            if phase is None:
                # Phases exhausted: only a strand at the adopt limit gets
                # the strand-adopt phase; anything else is settled, and a
                # generic fourth bundle phase would be churn re-offer.
                title_lower = _text(getattr(task, "title", "")).lower()
                if _latest_outcome(latest) == "strand_needs_owner" \
                        and not any(word in title_lower
                                    for word in STRAND_ADOPT_HELD) \
                        and f"{num} {STRAND_ADOPT_PHASE[1]} successor" \
                        not in existing_titles:
                    phase = STRAND_ADOPT_PHASE[1]
                else:
                    continue
            state = _text(getattr(latest, "state", ""))
            if state in TERMINAL_STATES:
                # Never duplicate work already dispatchable/on the list: a
                # transient-blocked original re-offered above is itself
                # the supply; its successor would run the same root.
                if _text(getattr(task, "task_id", "")) in entry_ids or dispatchable(task):
                    continue
            elif state not in BUSY_STATES:
                continue
            # Building originals also get a fold-prep successor queued
            # behind them (the manual sustained-refill pattern): when Dan
            # finishes, the bundle gate is already on the list.
            sources.append((num, task, latest, phase))
        sources.sort(key=lambda row: -row[0])
        for _num, task, latest, _phase in sources[:MAX_SUCCESSORS_PER_CYCLE]:
            if current_depth() >= eligible_target:
                break
            try:
                # Producer successor numbers live above the manual fleet
                # numbering (1000+source) so hosts cannot mint colliding
                # job numbers from their local stores.
                successor = _create_successor(
                    store, task, latest, host,
                    dict((n, b) for b, n in
                         SUCCESSOR_PHASES + (STRAND_ADOPT_PHASE,))[_phase]
                    + _num,
                    phase=_phase)
            except Exception as exc:
                result["reason"] = f"successor failed: {type(exc).__name__}: {exc}"[:300]
                break
            by_id[successor.task_id] = successor
            try:
                added = add(one_list.entry_for_task(successor), added_by="curator",
                        successor_minting=minting) \
                    if host == "mac" else add(one_list.entry_for_task(successor),
                                              successor_minting=minting)
            except TypeError:
                added = add(one_list.entry_for_task(successor))
            if added.get("added"):
                entries.append(one_list.entry_for_task(successor))
                result["successors"].append(
                    {"task_id": successor.task_id, "title": successor.title,
                     "source_job": _num, "source_state": _text(getattr(latest, "state", ""))})
                result["added"].append({"task_id": successor.task_id,
                                        "title": successor.title})

    # Job 743: read the durable overall-project ledger every cycle. When a
    # gate is unproven and supply is below depth, Melisa self-supplies the
    # next named dedupe slice from that gate; LIMBO only when every gate is
    # proven or every remaining gate is held/blocked and named. A ledger file
    # that does not exist keeps the legacy behaviour for older fixtures.
    ledger_verdict = None
    try:
        from curator_team import project_ledger as _project_ledger
        _ledger = _project_ledger.load_ledger(settings.data_dir)
    except Exception:
        _project_ledger = None
        _ledger = None
    if _project_ledger is not None and _ledger is not None:
        try:
            _seen_taken = list(peek.get("taken") or [])
            _project_ledger.observe(
                _ledger, jobs=list(coordinator.store.all()), tasks=tasks,
                entries=entries, taken=_seen_taken, now=moment)
            _panes = []
            try:
                _panes = _project_ledger._panes_from_coordinator(coordinator, moment)
            except Exception:
                _panes = []
            _refill = _project_ledger.replenish(
                _ledger, coordinator, host=host, depth=eligible_target,
                entries=entries, taken=_seen_taken,
                jobs=list(coordinator.store.all()), now=moment,
                task_store=store,
                threshold=getattr(_project_ledger, "SUPPLY_DEPTH_THRESHOLD", 4),
                panes=_panes)
            entries = _refill.get("entries") or entries
            for _row in _refill.get("added") or []:
                result["added"].append({
                    "task_id": _row.get("task_id"),
                    "title": _row.get("title") or _row.get("name") or "",
                })
            result["ledger_added"] = _refill.get("added") or []
            result["ledger_skipped"] = _refill.get("skipped") or []
            result["ledger_validation_refused"] = (
                _refill.get("validation_refused") or [])
            result["ledger_taken_not_building"] = (
                _refill.get("taken_not_building") or [])
            result["ledger_target_depth"] = _refill.get("target_depth")
            result["ledger_eligible_depth"] = _refill.get("eligible_depth")
            result["ledger_listed_total"] = _refill.get("listed_total")
            result["ledger_eligible_open"] = _refill.get("eligible_open")
            if _refill.get("reopened"):
                result["ledger_reopened"] = _refill["reopened"]
            if _refill.get("alarm"):
                result["alarm"] = _refill["alarm"]
            _project_ledger.save_ledger(settings.data_dir, _ledger, now=moment)
            result["ledger"] = _project_ledger.summary(_ledger, now=moment)
            ledger_verdict = _project_ledger.verdict(_ledger, now=moment)
            result["ledger_verdict"] = ledger_verdict
        except Exception as exc:
            result["ledger_error"] = f"{type(exc).__name__}: {exc}"[:300]
    result["depth_after"] = current_depth()
    result["eligible_after"] = result["depth_after"]
    result["entries_total"] = len(entries)
    result["listed_total"] = len(entries)
    result["ineligible_listed"] = max(
        0, len(entries) - result["depth_after"])
    if result["account_blocked"]:
        result["outcome"] = "account-blocked"
        result["limbo"] = False
        result["alarm"] = ""
    elif result["depth_after"] >= target_depth and target_depth > 0:
        result["outcome"] = "filled"
        # Full slots/depth is not an alarm; never carry a stale alarm label.
        result["alarm"] = ""
    elif minting:
        result["outcome"] = "thin"
        result["alarm"] = ""
    elif ledger_verdict is not None:
        if ledger_verdict.get("limbo"):
            result["outcome"] = "limbo"
            result["limbo"] = True
            result["alarm"] = ""
        elif result["depth_after"] == 0 or result.get("alarm"):
            result["outcome"] = "alarm"
            result["limbo"] = False
            # Prefer the refill alarm built from the actual listed depth and
            # taken-not-building rows; the verdict alarm only fills in when
            # supply is truly 0. The reason must never name supply 0 while
            # supply is above 0.
            _base = result.get("alarm") or (
                ledger_verdict.get("alarm")
                if result["depth_after"] == 0 else "")
            _alarm = _base or (
                "supply below threshold beside unproven gates is a bug")
            _tnb = result.get("ledger_taken_not_building") or []
            if "taken-not-building" not in _alarm:
                _alarm += f"; taken-not-building {len(_tnb)}"
                if _tnb:
                    _alarm += " (" + ", ".join(
                        f"{row.get('gate')}={row.get('task_id')}" for row in _tnb[:8]
                    ) + ")"
            result["alarm"] = _alarm
        else:
            result["outcome"] = "thin"
            result["limbo"] = False
            result["alarm"] = ""
    else:
        # Job 666: no real approved work left to dispense. Name the gap; do
        # not mint a successor to hide it.
        result["outcome"] = "limbo"
        result["limbo"] = True
    if not result["reason"]:
        summary = (
            f"Curator supply on {host}: eligible depth "
            f"{result['depth_before']}->{result['depth_after']} "
            f"(target {target_depth}: {result['target_reason']}; "
            f"listed {result['listed_total']}, ineligible listed "
            f"{result['ineligible_listed']}), "
            f"added {len(result['added'])}, reoffers {len(result['reoffers'])}, "
            f"successors {len(result['successors'])}, stranded claims released "
            f"{len(result['stranded_claims_released'])}, "
            f"entries without a local task "
            f"{len(result['entries_without_local_task'])}")
        if result["limbo"]:
            summary += (
                f"; LIMBO (named) on {host}: no dispatchable approved work for "
                f"the remaining {max(0, target_depth - result['depth_after'])} slot(s), "
                f"and successor minting is off "
                f"({SUCCESSOR_MINTING_ENV} is unset or false), so no successor was "
                "invented"
            )
            if ledger_verdict is not None and ledger_verdict.get("reason"):
                summary += f"; {ledger_verdict['reason']}"
        if result.get("alarm"):
            summary += f"; ALARM: {result['alarm']}"
        result["reason"] = summary
    try:
        journal = Path(settings.data_dir) / "supply-producer" / "cycles.jsonl"
        journal.parent.mkdir(parents=True, exist_ok=True)
        # Job 818: the producer journal was 578M unrotated. Bound it
        # tail-keep in place, and journal a slim copy (counts + first
        # rows) -- the full result still returns to the caller.
        try:
            from curator_team.melisa import rotate_file_tail
            rotate_file_tail(
                journal, max_bytes=PRODUCER_JOURNAL_MAX_BYTES,
                keep_bytes=PRODUCER_JOURNAL_KEEP_BYTES)
        except Exception:
            pass
        slim = dict(result)
        for key in ("skipped", "add_rejections",
                    "entries_without_local_task", "ledger_skipped"):
            rows = slim.get(key) or []
            if len(rows) > 20:
                slim[key] = rows[:20]
                slim[f"{key}_count"] = len(rows)
        with open(journal, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(slim, sort_keys=True) + "\n")
    except Exception:
        pass
    return result
