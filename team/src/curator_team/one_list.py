"""One literal list (Vincent, Dec 13 2026): Curator adds, Melisas remove.

There is exactly one shared list, hosted on the Mac (Curator's host) at
``<data_dir>/one-list.json`` and served to the Dell/Surface Melisas over a
signed private bridge (port 8772). Curator adds approved jobs to the list;
a Melisa takes a job by atomically removing its entry under a file lock
before she orders Dan. First removal wins across all three hosts: a second
Melisa that pulled the same entry fails the take, releases her local claim
and does not dispatch. No entry on the list means no dispatchable supply;
there is no per-host task-store fallback supply.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
import tempfile
import time
from datetime import datetime, timezone

from curator_team.add_validation import gate_taken_block, validate_melisa_add
from curator_team.contracts import TeamContractError, now_iso
from curator_team.job_meta import (
    canonical_task_label, eta_for_plan, eta_phrase, plain_name, plan_steps)

LIST_NAME = "one-list.json"
DEFAULT_HOST = "100.119.189.67"  # Mac tailnet; the one list lives there
DEFAULT_PORT = 8772
ALLOWED_CALLERS = ("curator", "melisa-mac", "melisa-dell", "melisa-surface")
# Job 666 / Dec 14 routing+supply correction: successor copies are invented
# supply and never enter the one list, whoever offers them (a peer producer
# on old code re-added cancelled successors within a minute of each purge).
# A task the Mac store already cancelled/completed is likewise refused, so
# stale peer stores cannot resurrect burned work.
SUCCESSOR_TITLE_RE = re.compile(
    r"\b\d{2,4}\s+(fold-prep|live-retest|bundle-verify|strand-adopt)\s+successor\b"
    r"|^successor gate-prep:",
    re.IGNORECASE)
BURNED_TASK_STATES = frozenset({"cancelled", "complete", "failed", "rejected"})
# Dec 15 2026 18:15 PT live: each host's ledger copy replenishes
# independently, so a stale copy re-added a slice another host had just
# taken and was building (status taken Mac 18:12, re-listed 18:15;
# curator-queues taken Mac 18:04, taken again Surface 18:14; sync taken
# Surface 18:14 and Dell 18:16). The Mac-hosted list is the fleet choke
# point: a resume reopen whose recorded failure predates the latest
# take is a stale-copy duplicate, refused while that take is recent.
# A genuine terminal settle records a failure AFTER its take, so its
# reopen passes. Old-code hosts send no failure time: their reopen
# waits out the window and retries next cycle.
RECENT_TAKEN_REOPEN_SECONDS = 12 * 60

# Priority categories on the queued tiles (Vincent, Dec 16 02:02 PT:
# "Add priority categories to the qued tiles. And allow for changes").
# The numeric queue_priority stays the dispatch key Melisa sorts by
# (descending, then added_at); a category is its plain name, and
# choosing a category sets the canonical numeric value for that band,
# so a change really moves the entry in dispatch order.
PRIORITY_CATEGORIES = {
    "critical": 220,
    "high": 160,
    "normal": 100,
    "low": 40,
}


def priority_category(priority) -> str:
    """Category name for a numeric queue_priority."""
    try:
        value = int(priority or 0)
    except (TypeError, ValueError):
        value = 0
    if value >= 200:
        return "critical"
    if value >= 120:
        return "high"
    if value >= 60:
        return "normal"
    return "low"


def category_priority(category) -> int:
    """Canonical numeric priority for a category; unknown refuses."""
    key = str(category or "").strip().lower()
    if key not in PRIORITY_CATEGORIES:
        raise TeamContractError(
            "priority category must be critical, high, normal, or low")
    return PRIORITY_CATEGORIES[key]


def dispatch_order(entries):
    """Entries in Melisa's take order: priority, then added, then id."""
    def key(entry):
        try:
            priority = int((entry or {}).get("queue_priority") or 0)
        except (TypeError, ValueError):
            priority = 0
        # Real entries always carry added_at; a row without one is
        # not dispatchable supply and sorts last, never first.
        return (-priority,
                str((entry or {}).get("added_at") or "9999-12-31"),
                str((entry or {}).get("task_id") or "~"))
    return sorted(entries or [], key=key)


def _parse_iso(value):
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
# Dec 15 2026 owner stop: "Stop all work on COS. Get Melisa doing her job.
# Then continue." The hold lives beside the list on the Mac so every
# Melisa (Mac local store, Dell/Surface signed client) is refused at the
# one literal list itself: no COS take and no COS add fleet-wide, queue
# and taken audit preserved exactly. Only MELISA-PROOF entries (harmless
# proof jobs that prove Melisa herself) may be added/taken while held.
# Removing the hold file is the resume; nothing is cancelled or deleted.
HOLD_NAME = "one-list-hold.json"
PROOF_MARKER = "MELISA-PROOF"


def hold_state(data_dir) -> dict | None:
    """Active one-list hold beside the list, else None.

    A present-but-unreadable hold file holds (fail closed): a stop order
    must never silently lapse because its record was corrupt.
    """
    path = Path(data_dir) / HOLD_NAME
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"active": True,
                "reason": f"hold file unreadable ({type(exc).__name__}); held fail-closed"}
    if not isinstance(data, dict) or not data.get("active"):
        return None
    return data


def _is_proof(title: str) -> bool:
    return PROOF_MARKER in str(title or "")


def enabled() -> bool:
    return os.environ.get("COS_ONE_LIST", "1") != "0"


def list_host() -> str:
    return os.environ.get("COS_ONE_LIST_HOST", DEFAULT_HOST)


def list_port() -> int:
    try:
        return int(os.environ.get("COS_ONE_LIST_PORT", DEFAULT_PORT))
    except ValueError:
        return DEFAULT_PORT


def entry_gate_id(entry) -> str:
    """Ledger gate identity of an entry: field, else slice title.

    Dec 16 09:13 PT: listed ledger slices carried no ledger_gate
    field (curator-lane adds), so duplicate/cover/depth checks that
    read only the field treated them as named work forever. Identity
    is the gate, however the entry names it.
    """
    entry = entry if isinstance(entry, dict) else {}
    gate_id = str(entry.get("ledger_gate") or "").strip()
    if gate_id:
        return gate_id
    match = re.match(r"Job \d+ ledger slice ([^:]+):",
                     str(entry.get("title") or ""))
    return match.group(1).strip() if match else ""


def _ledger_gate_block(data_dir, gate_id: str, task_id: str = "") -> str:
    """Why the Mac ledger forbids supplying this gate now, else ''.

    Dec 15 19:50 PT live: live-label was proven/completed on the Mac
    ledger at 19:36 PT, yet stale per-host ledger copies re-added and
    re-took it at 19:37/19:40/19:44/19:46/19:48/19:51 PT. The Mac-hosted
    list is the fleet choke point, so it checks its own ledger: a proven
    gate, or a gate in churn-cooldown park, is refused at add and take
    whoever offers it. Unreadable/absent ledger never blocks (legacy).
    """
    gate_id = str(gate_id or "").strip()
    if not gate_id:
        return ""
    try:
        ledger = json.loads(
            (Path(data_dir) / "project-ledger.json").read_text(
                encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    for gate in ledger.get("gates") or []:
        if not isinstance(gate, dict) or gate.get("id") != gate_id:
            continue
        if gate.get("status") == "proven":
            return (f"ledger gate {gate_id} is proven on the Mac ledger; "
                    "stale-copy re-add refused, completed work is not supply")
        if gate.get("held") or gate.get("status") == "held":
            return (f"ledger gate {gate_id} is held on the Mac ledger; "
                    "held work is never auto-added or taken")
        # Dec 15 20:55 PT: infra deaths (session_not_ready,
        # manager_dead_heartbeat_stale) never park, here or in the
        # ledger; an explicit parked_until from an infra settle is
        # ignored. Only work-content churn parks.
        parked = None
        if int(gate.get("failures") or 0) >= 6 and \
                str(gate.get("last_failure_cause") or "") in {
                    "out_of_scope", "fold_failed", "strand_with_commits",
                    "tests_failed"}:
            parked = _parse_iso(gate.get("parked_until"))
            if parked is None:
                failed_at = _parse_iso(gate.get("last_failure_at"))
                if failed_at is not None:
                    from datetime import timedelta
                    parked = failed_at + timedelta(minutes=30)
        if parked is not None and parked > datetime.now(timezone.utc):
            return (f"ledger gate {gate_id} is parked until "
                    f"{gate.get('parked_until')} (churn cooldown); "
                    "other gates supply first")
        # Building gate choke: this check sat after a return "" and
        # never ran (Dec 16 09:13 PT). A gate building as another
        # task is never re-queued beside its seat; it returns only
        # on terminal evidence + release through the taken choke.
        if str(gate.get("slice_state") or "") == "building" \
                and str(gate.get("slice_task_id") or "") \
                and str(gate.get("slice_task_id")) != str(task_id or ""):
            return (f"ledger gate {gate_id} is building as "
                    f"{gate.get('slice_task_id')}; duplicate gate refused")
        return ""
    return ""


class _Lock:
    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.path, "a+")
        try:
            import fcntl
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX)
        except ImportError:  # Windows fallback; the list host is the Mac
            import msvcrt
            self.handle.seek(0)
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_LOCK, 1)
        return self

    def __exit__(self, *exc):
        try:
            import fcntl
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        except ImportError:
            import msvcrt
            self.handle.seek(0)
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
        self.handle.close()
        return False


def reopen_at(task) -> str:
    """Latest explicit Curator/manager reopen stamp on a task, else ''.

    A reopen is a history entry whose detail starts with ``REOPEN`` (the
    staging scripts stamp it with the owner's go). Strand-adopt budgets
    and producer dispatchability count only adopts after this stamp, so a
    legitimate reopen gets a fresh bounded budget exactly once, while
    producer re-adds without a reopen stay blocked by the taken audit.
    """
    latest = ""
    history = task.get("history") if isinstance(task, dict) \
        else getattr(task, "history", None)
    for entry in list(history or []):
        if not isinstance(entry, dict):
            continue
        if str(entry.get("detail") or "").strip().upper().startswith("REOPEN"):
            at = str(entry.get("at") or "")
            if at > latest:
                latest = at
    return latest


# Dec 16 13:11 PT Mac eligible-0 root: every one of the 56 mapped
# queue entries was owner-gated by a strand card whose adopt budget
# was burned by infra settles (blocked_waiting account/concurrent,
# tmux_failed, session_not_ready, verify_unavailable) -- Dan never
# got a substantive run at the stranded head, yet the manager
# carded "resumed 2 times with no new commit" and Melisa excluded
# the whole queue for 6h beside listed 59, Mac 0/6. An adopt that
# settles on infra before Dan can work does not spend the bounded
# strand-adopt budget; only a substantive run (tests/out-of-scope/
# unknown outcome) does. Unknown outcomes still count (fail closed).
INFRA_ADOPT_OUTCOMES = frozenset({
    "blocked_waiting", "tmux_failed", "session_not_ready",
    "prompt_unsent", "ad_blocked", "verify_unavailable",
    "session_vanished", "launch_failed", "worktree_limit",
    "slot_full", "concurrent_limit", "daily_limit",
})
# Infra adopts after a strand card are still bounded: this many
# post-card infra settles at the same head re-gates the task for
# the owner window, so a permanently infra-blocked strand cannot
# churn Melisa takes forever.
INFRA_ADOPTS_AFTER_CARD_LIMIT = 4


def adopts_at_head_after_reopen(task, related, head: str) -> int:
    """Substantive strand adopts at ``head`` since the latest reopen.

    Infra settles (INFRA_ADOPT_OUTCOMES) never spend the budget:
    Dan was blocked before he could make a commit, so counting
    them carded the whole Mac queue Dec 16 13:11 PT.
    """
    since = reopen_at(task)
    count = 0
    for job in related or []:
        runs = job.get("runs") if isinstance(job, dict) else getattr(job, "runs", [])
        for run in list(runs or []):
            if not isinstance(run, dict):
                continue
            if str(run.get("strand_adopted_head") or "") != head:
                continue
            if str(run.get("outcome") or "") in INFRA_ADOPT_OUTCOMES:
                continue
            if since and str(run.get("finished_at") or "") <= since:
                continue
            count += 1
    return count


def _stamp_after(a: str, b: str) -> bool:
    pa, pb = _parse_iso(a), _parse_iso(b)
    if pa is not None and pb is not None:
        return pa > pb
    return bool(a) and bool(b) and str(a) > str(b)


def strand_card_stamp(related) -> str:
    """Latest strand_needs_owner card stamp among related jobs, else ''."""
    stamp = ""
    for job in related or []:
        state = job.get("state") if isinstance(job, dict) \
            else getattr(job, "state", "")
        if str(state or "") not in {"blocked", "interrupted", "failed"}:
            continue
        reports = job.get("reports") if isinstance(job, dict) \
            else getattr(job, "reports", [])
        for report in reversed(list(reports or [])):
            if not isinstance(report, dict):
                continue
            if str(report.get("outcome") or "") != "strand_needs_owner" \
                    and str(report.get("blocker_code") or "") \
                    != "strand_with_commits":
                break
            cand = str(report.get("finished_at")
                       or report.get("reported_at") or "")
            if cand > stamp:
                stamp = cand
            break
    return stamp


def latest_terminal_stamp(related) -> str:
    """Latest report/settle stamp among related jobs, else ''."""
    stamp = ""
    for job in related or []:
        updated = job.get("updated_at") if isinstance(job, dict) \
            else getattr(job, "updated_at", "")
        if str(updated or "") > stamp:
            stamp = str(updated or "")
        reports = job.get("reports") if isinstance(job, dict) \
            else getattr(job, "reports", [])
        for report in list(reports or []):
            if not isinstance(report, dict):
                continue
            cand = str(report.get("finished_at")
                       or report.get("reported_at") or "")
            if cand > stamp:
                stamp = cand
    return stamp


def resume_exempt(entry, *stamps) -> bool:
    """Fresh explicit resume: resume+reopen_id listed AFTER the card/settle.

    Dec 16 16:57 PT incoming-135 root: manual/detailed entries carrying a
    fresh resume were holder-pruned / owner-gated by the very card/settle
    the resume answered, so 135 detailed tasks vanished untaken. An entry
    added after every named stamp is the owner-approved answer to that
    evidence and must stay listed and dispatchable. No resume, no
    reopen_id, no added_at, or an unparseable stamp: not exempt
    (fail closed, old behaviour).
    """
    entry = entry if isinstance(entry, dict) else {}
    if not (entry.get("resume") and str(entry.get("reopen_id") or "").strip()):
        return False
    added = _parse_iso(entry.get("added_at"))
    if added is None:
        return False
    for stamp in stamps:
        if not stamp:
            continue
        parsed = _parse_iso(stamp)
        if parsed is None or added <= parsed:
            return False
    return True


def strand_owner_gated(task, related, now_epoch: float, *,
                       gate_seconds: int = 6 * 60 * 60,
                       adopt_limit: int = 2) -> bool:
    """True when a strand card truly gates this task out of supply.

    A strand_needs_owner card inside the owner window gates only
    when the substantive adopt budget at the stranded head is
    spent, or infra adopts after the card hit their bound. A card
    with no stranded head recorded gates (fail closed, old
    behaviour). No card inside the window: not gated.
    """
    card_stamp = ""
    card_head = ""
    for job in related or []:
        state = job.get("state") if isinstance(job, dict) else getattr(job, "state", "")
        if str(state or "") not in {"blocked", "interrupted", "failed"}:
            continue
        reports = job.get("reports") if isinstance(job, dict) else getattr(job, "reports", [])
        for report in reversed(list(reports or [])):
            if not isinstance(report, dict):
                continue
            if str(report.get("outcome") or "") != "strand_needs_owner" \
                    and str(report.get("blocker_code") or "") \
                    != "strand_with_commits":
                break
            stamp = str(report.get("finished_at")
                        or report.get("reported_at") or "")
            if stamp >= card_stamp:
                card_stamp = stamp
                strand = report.get("strand")
                card_head = str((strand or {}).get("branch_head") or "") \
                    if isinstance(strand, dict) else ""
            break
    if not card_stamp:
        return False
    parsed = _parse_iso(card_stamp)
    age = (now_epoch - parsed.timestamp()) if parsed else 0.0
    if age >= gate_seconds:
        return False
    # Dec 16 16:57 PT: an explicit reopen stamped after the card answers
    # it -- including a headless card, which used to gate forever inside
    # the window beside a fresh detailed listing. A later settle re-cards
    # with a newer stamp and gates again, so this stays bounded.
    if _stamp_after(reopen_at(task), card_stamp):
        return False
    if not card_head:
        return True
    if adopts_at_head_after_reopen(task, related, card_head) >= adopt_limit:
        return True
    since = reopen_at(task)
    infra_after_card = 0
    for job in related or []:
        runs = job.get("runs") if isinstance(job, dict) else getattr(job, "runs", [])
        for run in list(runs or []):
            if not isinstance(run, dict):
                continue
            if str(run.get("strand_adopted_head") or "") != card_head:
                continue
            if str(run.get("outcome") or "") not in INFRA_ADOPT_OUTCOMES:
                continue
            finished = str(run.get("finished_at") or "")
            if finished <= card_stamp:
                continue
            if since and finished <= since:
                continue
            infra_after_card += 1
    return infra_after_card >= INFRA_ADOPTS_AFTER_CARD_LIMIT


class OneListStore:
    """The single shared list. Every mutation is lock + atomic rename."""

    def __init__(self, path):
        self.path = Path(path)

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        data.setdefault("entries", [])
        data.setdefault("taken", [])
        return data

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".one-list-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=1, sort_keys=True)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def peek(self) -> dict:
        with _Lock(self.path.with_suffix(".lock")):
            data = self._load()
        # Full taken audit (capped at 500 by take): returning only the
        # last 50 blinded the producer to older takes, so it re-added
        # taken work the add choke then had to refuse (Dec 16 spam).
        return {"entries": list(data["entries"]),
                "taken": list(data["taken"]),
                "taken_count": len(data["taken"]),
                "pruned": list(data.get("pruned") or [])[-100:],
                "pruned_count": len(data.get("pruned") or []),
                # Dec 16 18:38 PT Mac refill root: taken rows are
                # pruned (194) while consumed_reopen_ids keeps 2000;
                # a producer that cannot see consumed ids re-mints
                # them and add refuses forever. Expose the set.
                "consumed_reopen_ids": list(
                    data.get("consumed_reopen_ids") or []),
                "count": len(data["entries"]),
                "hold": hold_state(self.path.parent)}

    def add(self, entry: dict, *, added_by: str = "curator", successor_minting: bool = False,
            resume: bool = False, reopen_id: str = "", now=None) -> dict:
        task_id = str((entry or {}).get("task_id") or "").strip()
        if not task_id:
            raise TeamContractError("one-list add needs a task_id")
        # Job 743: honest added_by is Curator or Melisa herself (ledger-driven
        # self-supply). Managers, loops, peers and melisa-<host> client labels
        # are still refused.
        if added_by not in ("curator", "melisa"):
            raise TeamContractError("only Curator adds to the one list (or Melisa from the project ledger)")
        title = str((entry or {}).get("title") or "")
        minting_on = successor_minting or os.environ.get(
            "COS_PRODUCER_SUCCESSORS", "").strip().lower() in {
            "1", "true", "yes", "on", "enable", "enabled"}
        if SUCCESSOR_TITLE_RE.search(title) and not minting_on:
            return {"added": False, "task_id": task_id, "count": len(self.peek()["entries"]),
                    "reason": "successor minting is off (job 666): invented supply never enters the one list"}
        hold = hold_state(self.path.parent)
        if hold and not _is_proof(title):
            return {"added": False, "task_id": task_id,
                    "count": len(self.peek()["entries"]),
                    "hold": hold,
                    "reason": ("one-list hold active (owner stop Dec 15 2026: "
                               f"{hold.get('reason') or 'COS work stopped'}); "
                               "COS supply is stopped fleet-wide, only "
                               "MELISA-PROOF entries may be added")}
        gate_block = _ledger_gate_block(
            self.path.parent, str((entry or {}).get("ledger_gate") or ""), task_id=task_id)
        if gate_block:
            return {"added": False, "task_id": task_id,
                    "count": len(self.peek()["entries"]),
                    "reason": gate_block}
        reopen_id = str(reopen_id or (entry or {}).get("reopen_id") or "").strip()
        resume = bool(resume or (entry or {}).get("resume"))
        burned = self._burned_task_state(task_id)
        if burned and resume and reopen_id and (entry or {}).get("ledger_gate"):
            # Ledger reopen of an unproven gate (folded is not done):
            # the slice task settling complete must not burn the gate.
            burned = ""
        if burned:
            return {"added": False, "task_id": task_id, "count": len(self.peek()["entries"]),
                    "reason": f"task is {burned} in the Mac store; burned work is never re-offered"}
        with _Lock(self.path.with_suffix(".lock")):
            data = self._load()
            # Validate as Melisa adds (Dec 15 21:43 PT) at the fleet
            # choke point: a stale peer on old code cannot list a
            # thin/held/duplicate/ETA/full-suite slice replenish
            # would refuse. Repairs are applied and named.
            # Gate choke (Dec 15 22:41 PT): a gate already taken
            # into a Dan seat refuses a successor beside it,
            # whoever offers it and whatever task_id it carries,
            # until terminal evidence + a release stamp land after
            # the latest take.
            taken_block = gate_taken_block(
                entry, data.get("taken") or [], require_release=True)
            if taken_block:
                return {"added": False, "task_id": task_id,
                        "count": len(data["entries"]),
                        "reason": taken_block}
            validation_repaired = []
            if added_by == "melisa":
                try:
                    ledger = json.loads(
                        (self.path.parent / "project-ledger.json").read_text(
                            encoding="utf-8"))
                    if not isinstance(ledger, dict):
                        ledger = None
                except (OSError, ValueError):
                    ledger = None
                verdict = validate_melisa_add(
                    entry, existing=data["entries"], ledger=ledger,
                    taken=data.get("taken") or [])
                if not verdict["ok"]:
                    return {"added": False, "task_id": task_id,
                            "count": len(data["entries"]),
                            "reason": ("validation refused: "
                                       + "; ".join(verdict["reasons"])),
                            "validation": {
                                "reasons": verdict["reasons"],
                                "repaired": verdict["repaired"]}}
                entry = verdict["entry"]
                validation_repaired = verdict["repaired"]
            elif entry_gate_id(entry):
                # Duplicate gate/branch/fingerprint refuses whoever
                # offers it; one gate, one listed slice. Identity is
                # the gate field or the slice title naming it.
                gate_id = entry_gate_id(entry)
                branch_in = str(entry.get("branch") or "").strip()
                fp_in = str(entry.get("ledger_fingerprint") or "").strip()
                for row in data["entries"]:
                    if entry_gate_id(row) == gate_id \
                            and str(row.get("task_id") or "") != task_id:
                        return {"added": False, "task_id": task_id,
                                "count": len(data["entries"]),
                                "reason": (f"already on the one list: gate "
                                           f"{gate_id} is listed as "
                                           f"{row.get('task_id')} "
                                           "(duplicate gate refused)")}
                    if branch_in and str(row.get("branch") or "") == branch_in \
                            and str(row.get("task_id") or "") != task_id:
                        return {"added": False, "task_id": task_id,
                                "count": len(data["entries"]),
                                "reason": "already on the one list (same branch)"}
                    if fp_in and str(row.get("ledger_fingerprint") or "") == fp_in \
                            and str(row.get("task_id") or "") != task_id:
                        return {"added": False, "task_id": task_id,
                                "count": len(data["entries"]),
                                "reason": ("already on the one list "
                                           "(same gate fingerprint)")}
            if any(e.get("task_id") == task_id for e in data["entries"]):
                return {"added": False, "task_id": task_id, "count": len(data["entries"]),
                        "reason": "already on the one list"}
            # Dec 15, 2026: the producer re-added taken/running jobs every
            # cycle (699 x117 takes) because add() never read the taken
            # audit. A taken task (or a taken branch under another id) is
            # refused unless Curator explicitly resumes it with a fresh
            # reopen_id; that reopen_id is consumed by the take audit, so
            # the same reopen can never supply the job twice.
            branch = str((entry or {}).get("branch") or "").strip()
            taken_rows = [
                e for e in data["taken"]
                if e.get("task_id") == task_id
                or (branch and str(e.get("branch") or "") == branch)
            ]
            if resume and taken_rows:
                latest_take = max(
                    (t for t in (_parse_iso(e.get("taken_at"))
                                 for e in taken_rows) if t is not None),
                    default=None)
                failure_at = _parse_iso(
                    (entry or {}).get("ledger_failure_at")
                    or (entry or {}).get("settled_at"))
                # Job 749: a stale taken-not-building release proved by
                # terminal or missing job/pane evidence on every host may
                # reopen within 2 minutes, so the release stamp after the
                # latest take also clears the recent-take guard.
                release_at = _parse_iso((entry or {}).get("ledger_release_at"))
                if latest_take is not None:
                    moment = _parse_iso(now) or datetime.now(timezone.utc)
                    age = (moment - latest_take).total_seconds()
                    if 0 <= age < RECENT_TAKEN_REOPEN_SECONDS and not (
                            (failure_at is not None and failure_at > latest_take)
                            or (release_at is not None and release_at > latest_take)):
                        return {"added": False, "task_id": task_id,
                                "count": len(data["entries"]),
                                "reason": ("recently taken; stale-copy duplicate "
                                           "reopen refused (recorded failure "
                                           "predates the latest take)")}
            if taken_rows and not resume:
                return {"added": False, "task_id": task_id,
                        "count": len(data["entries"]),
                        "reason": "already taken (taken audit); producer re-add refused, Curator resume with reopen_id required"}
            if resume and reopen_id and (
                reopen_id in {str(x or "") for x in
                              data.get("consumed_reopen_ids") or []}
                or any(
                str(e.get("reopen_id") or "") == reopen_id for e in data["taken"]
            )):
                return {"added": False, "task_id": task_id,
                        "count": len(data["entries"]),
                        "reason": f"reopen_id {reopen_id} already consumed; reopen works exactly once"}
            if resume and taken_rows and not reopen_id:
                return {"added": False, "task_id": task_id,
                        "count": len(data["entries"]),
                        "reason": "resume of a taken task needs a fresh reopen_id"}
            # Every queued task names its project (Dec 15 23:24 PT).
            # This is the COS one list; another project's task names
            # its own project on the entry (entry_for_task does).
            if not str(entry.get("project") or entry.get("project_id") or "").strip():
                entry = {**entry, "project": "cos", "project_id": "cos"}
            row = {
                "task_id": task_id,
                "title": str(entry.get("title") or ""),
                "branch": str(entry.get("branch") or ""),
                "queue_priority": entry.get("queue_priority") or 0,
                "priority_category": priority_category(
                    entry.get("queue_priority")),
                "added_by": added_by,
                "added_at": now_iso(),
            }
            # Job 667: the add names a plain name, the real ETA and the gate,
            # so the take and the journal can quote them without guessing.
            for key in ("name", "plain_name", "eta", "eta_at", "eta_minutes", "eta_basis", "gate",
                        "routed_host", "routing_reason", "melisa_proof", "ledger_gate",
                        "ledger_fingerprint", "ledger_failure_at",
                        "ledger_release_at", "added_reason", "settled_at",
                        "allowed_paths", "probe_test", "failure_evidence",
                        "acceptance", "observation_only",
                        "project", "project_id", "workstream", "origin_host",
                        "part", "overall_project"):
                # Vincent Dec 15 2026: ETAs out completely on ledger
                # supply; strip eta* at the list boundary too, so a
                # stale task record can never reintroduce one.
                if entry.get("ledger_gate") and key.startswith("eta"):
                    continue
                if entry.get(key) not in (None, ""):
                    row[key] = entry[key]
            if resume and reopen_id:
                row["reopen_id"] = reopen_id
                row["resume"] = True
            if validation_repaired:
                row["validation_repaired"] = validation_repaired
            data["entries"].append(row)
            self._save(data)
            answer = {"added": True, "task_id": task_id,
                      "count": len(data["entries"])}
            if validation_repaired:
                answer["validation"] = {"repaired": validation_repaired}
            return answer

    def _burned_task_state(self, task_id: str) -> str:
        """The Mac task store's terminal state for task_id, else ''."""
        tasks = self.path.parent.parent / "cos-curator" / "tasks" / f"{task_id}.json"
        try:
            state = str(json.loads(tasks.read_text(encoding="utf-8")).get("state") or "")
        except (OSError, ValueError, AttributeError):
            return ""
        return state if state in BURNED_TASK_STATES else ""

    def take(self, task_id: str, *, host: str) -> dict:
        """Atomic claim-remove: first Melisa to remove the entry owns it."""
        task_id = str(task_id or "").strip()
        host = str(host or "").strip().lower()
        with _Lock(self.path.with_suffix(".lock")):
            data = self._load()
            hold = hold_state(self.path.parent)
            for index, entry in enumerate(data["entries"]):
                if entry.get("task_id") == task_id:
                    if hold and not _is_proof(entry.get("title")):
                        return {"taken": False, "task_id": task_id,
                                "host": host, "count": len(data["entries"]),
                                "hold": hold, "code": "one-list-hold",
                                "reason": ("one-list hold active (owner stop "
                                           "Dec 15 2026); no COS take fleet-wide, "
                                           "entry stays on the list")}
                    gate_block = _ledger_gate_block(
                        self.path.parent,
                        str(entry.get("ledger_gate") or ""), task_id=task_id)
                    if gate_block:
                        return {"taken": False, "task_id": task_id,
                                "host": host,
                                "count": len(data["entries"]),
                                "reason": gate_block}
                    removed = data["entries"].pop(index)
                    audit = dict(removed)
                    audit.update({"taken_by": f"melisa-{host}", "taken_at": now_iso()})
                    data["taken"] = (data["taken"] + [audit])[-500:]
                    self._save(data)
                    return {"taken": True, "task_id": task_id, "host": host,
                            "count": len(data["entries"]), "entry": removed}
            return {"taken": False, "task_id": task_id, "host": host,
                    "count": len(data["entries"]),
                    "reason": "not on the one list (already taken or never added)"}

    def set_priority(self, task_id: str, category: str, *,
                     changed_by: str = "vincent") -> dict:
        """Change one queued entry's priority category, atomically.

        The entry's numeric queue_priority becomes the category's
        canonical value and the list is re-sorted into dispatch
        order under the same lock, so the Queue tile and every
        Melisa's next peek agree on the new order. A task no longer
        queued (already taken) refuses plainly; nothing is invented.
        """
        task_id = str(task_id or "").strip()
        if not task_id:
            raise TeamContractError("set_priority needs a task_id")
        value = category_priority(category)
        key = str(category or "").strip().lower()
        with _Lock(self.path.with_suffix(".lock")):
            data = self._load()
            for entry in data["entries"]:
                if str(entry.get("task_id") or "") == task_id:
                    entry["queue_priority"] = value
                    entry["priority_category"] = key
                    entry["priority_changed_by"] = str(changed_by or "vincent")
                    entry["priority_changed_at"] = now_iso()
                    data["entries"] = dispatch_order(data["entries"])
                    self._save(data)
                    return {"changed": True, "task_id": task_id,
                            "priority_category": key,
                            "queue_priority": value,
                            "count": len(data["entries"]),
                            "order": [str(e.get("task_id") or "")
                                      for e in data["entries"]]}
            return {"changed": False, "task_id": task_id,
                    "count": len(data["entries"]),
                    "reason": "not on the one list (already taken or never added)"}

    def prune(self, task_ids, *, reason: str = "",
              holders: bool = False, host: str = "") -> dict:
        """Remove dead entries by task id (Melisa ledger replenish).

        Dec 15 20:55 PT: a folded/complete/strand listed entry stayed
        queued forever beside its successor (Queued 8, 5 gates, Local
        routing x4) while approved_supply excluded every one, so the
        fleet read limbo beside a full queue. Pruning is not a take:
        no audit take is written, the entry is simply dead supply.
        Only ledger entries are prunable -- ledger_gate field or a
        ledger-slice title naming the gate (Dec 15 22:41 PT: a
        curator-lane successor carried no field and could not be
        pruned beside its building seat); Curator's own non-ledger
        entries are never removed here. ``holders=True`` is the
        producer's ineligible-holder prune (Dec 16 audit): entries the
        producer proved cannot dispatch (owner-gated/burned/proven
        gate) leave the list by name; the task record is preserved.
        """
        wanted = {str(t or "").strip() for t in task_ids or () if str(t or "").strip()}
        if not wanted:
            return {"pruned": [], "count": len(self.peek()["entries"])}
        host = str(host or "").strip().lower()
        with _Lock(self.path.with_suffix(".lock")):
            data = self._load()
            kept, pruned, audit = [], [], []
            for entry in data["entries"]:
                # Dec 16 16:57 PT: a producer holder-prune may only remove
                # its OWN origin entries. Origin-less manual/detailed
                # entries were prunable by every host and vanished
                # untaken; they are never producer-pruned now.
                origin = str(entry.get("origin_host") or "").strip().lower()
                holder_ok = bool(holders) and (not host or origin == host)
                if str(entry.get("task_id") or "") in wanted and (
                        holder_ok
                        or entry.get("ledger_gate")
                        or re.match(r"Job \d+ ledger slice [^:]+:",
                                    str(entry.get("title") or ""))):
                    pruned.append(str(entry.get("task_id")))
                    audit.append({
                        "task_id": str(entry.get("task_id") or ""),
                        "title": str(entry.get("title") or ""),
                        "host": host, "holders": bool(holders),
                        "origin_host": origin,
                        "reopen_id": str(entry.get("reopen_id") or ""),
                        "reason": str(reason or "")[:200],
                        "at": now_iso()})
                else:
                    kept.append(entry)
            if pruned:
                data["entries"] = kept
                # Prune audit: no entry vanishes silently again.
                data["pruned"] = (list(data.get("pruned") or [])
                                  + audit)[-500:]
                self._save(data)
            return {"pruned": pruned, "count": len(kept),
                    "prune_audit": audit,
                    "reason": str(reason or "")[:200]}

    def prune_duplicates(self, *, reason: str = "",
                         host: str = "") -> dict:
        """Prune duplicate queued gate entries, keeping the best one.

        Dec 16 09:13 PT: the same ledger gate sat listed twice and
        depth counted both, so eligible supply read full beside
        empty seats. One gate, one queued entry: keep the highest
        queue_priority, then the earliest added_at; prune the rest.
        Duplicate rows of the same task_id prune the same way. This
        is not a take: no audit row is written, nothing is deleted
        but the duplicate listing itself.
        """
        with _Lock(self.path.with_suffix(".lock")):
            data = self._load()
            entries = list(data.get("entries") or [])

            def rank(index_entry):
                index, entry = index_entry
                try:
                    priority = int(entry.get("queue_priority") or 0)
                except (TypeError, ValueError):
                    priority = 0
                return (-priority,
                        str(entry.get("added_at") or "9999-12-31"),
                        str(entry.get("task_id") or "~"), index)

            groups: dict[str, list] = {}
            for index, entry in enumerate(entries):
                gate_id = entry_gate_id(entry)
                if gate_id:
                    groups.setdefault(f"gate:{gate_id}", []).append(
                        (index, entry))
                task_id = str(entry.get("task_id") or "")
                if task_id:
                    groups.setdefault(f"task:{task_id}", []).append(
                        (index, entry))
            drop: set[int] = set()
            kept_rows = []
            for key, rows in groups.items():
                if len(rows) < 2:
                    continue
                rows = sorted(rows, key=rank)
                kept_rows.append({"key": key,
                                  "task_id": str(rows[0][1].get(
                                      "task_id") or "")})
                for index, _entry in rows[1:]:
                    drop.add(index)
            pruned = [str(entries[i].get("task_id") or "")
                      for i in sorted(drop)]
            if drop:
                data["entries"] = [e for i, e in enumerate(entries)
                                   if i not in drop]
                data["pruned"] = (list(data.get("pruned") or []) + [{
                    "task_id": str(entries[i].get("task_id") or ""),
                    "title": str(entries[i].get("title") or ""),
                    "host": str(host or "").strip().lower(),
                    "holders": False, "duplicate": True,
                    "origin_host": str(entries[i].get("origin_host") or ""),
                    "reopen_id": str(entries[i].get("reopen_id") or ""),
                    "reason": str(reason or "")[:200],
                    "at": now_iso()} for i in sorted(drop)])[-500:]
            # Taken-audit dedupe (Dec 16 audit: same task taken 115x):
            # keep the latest take per task/branch; every consumed
            # reopen_id is preserved in consumed_reopen_ids so a
            # pruned audit row can never resurrect a spent reopen.
            taken = list(data.get("taken") or [])
            latest_by_key: dict[str, int] = {}
            for index, row in enumerate(taken):
                if not isinstance(row, dict):
                    continue
                for key in (str(row.get("task_id") or ""),
                            str(row.get("branch") or "")):
                    if key:
                        latest_by_key[key] = index
            keep_taken = set(latest_by_key.values())
            consumed = {str(x or "") for x in
                        data.get("consumed_reopen_ids") or [] if x}
            for row in taken:
                if isinstance(row, dict) and str(row.get("reopen_id") or ""):
                    consumed.add(str(row["reopen_id"]))
            taken_pruned = 0
            if len(keep_taken) < len(taken):
                taken_pruned = len(taken) - len(keep_taken)
                data["taken"] = [row for i, row in enumerate(taken)
                                 if i in keep_taken]
            if consumed:
                data["consumed_reopen_ids"] = sorted(consumed)[-2000:]
            if drop or taken_pruned:
                self._save(data)
            return {"pruned": pruned, "kept": kept_rows,
                    "count": len(data.get("entries") or []),
                    "taken_pruned": taken_pruned,
                    "taken_count": len(data.get("taken") or []),
                    "reason": str(reason or "")[:200]}

    def handler(self, method: str, params: dict) -> dict:
        params = params or {}
        if method == "onelist.peek":
            return self.peek()
        if method == "onelist.add":
            return self.add(dict(params.get("entry") or {}),
                            added_by=str(params.get("added_by") or ""),
                            successor_minting=bool(params.get("successor_minting")),
                            resume=bool(params.get("resume")),
                            reopen_id=str(params.get("reopen_id") or ""),
                            now=params.get("now"))
        if method == "onelist.prune":
            return self.prune(list(params.get("task_ids") or []),
                              reason=str(params.get("reason") or ""),
                              holders=bool(params.get("holders")),
                              host=str(params.get("host") or ""))
        if method == "onelist.prune_duplicates":
            return self.prune_duplicates(
                reason=str(params.get("reason") or ""),
                host=str(params.get("host") or ""))
        if method == "onelist.set_priority":
            return self.set_priority(
                str(params.get("task_id") or ""),
                str(params.get("priority_category") or ""),
                changed_by=str(params.get("changed_by") or "vincent"))
        if method == "onelist.take":
            return self.take(str(params.get("task_id") or ""),
                             host=str(params.get("host") or ""))
        raise TeamContractError(f"unknown one-list method: {method}")


class OneListClient:
    """Signed client to the Mac-hosted one list (Dell/Surface Melisa, Curator)."""

    def __init__(self, key: bytes, *, caller: str, host: str | None = None,
                 port: int | None = None, timeout: float = 8.0):
        from curator_team.bridge import BridgeClient
        self._client = BridgeClient(key, host or list_host(),
                                    int(port or list_port()),
                                    caller=caller, timeout=timeout)

    def peek(self) -> dict:
        return self._client.call("onelist.peek", {})

    def add(self, entry: dict, *, added_by: str = "curator",
            successor_minting: bool = False,
            resume: bool = False, reopen_id: str = "", now=None) -> dict:
        return self._client.call("onelist.add",
                                 {"entry": entry, "added_by": added_by,
                                  "successor_minting": successor_minting,
                                  "resume": resume, "reopen_id": reopen_id,
                                  "now": now})

    def _burned_task_state(self, task_id: str) -> str:
        """The Mac task store's terminal state for task_id, else ''."""
        tasks = self.path.parent.parent / "cos-curator" / "tasks" / f"{task_id}.json"
        try:
            state = str(json.loads(tasks.read_text(encoding="utf-8")).get("state") or "")
        except (OSError, ValueError, AttributeError):
            return ""
        return state if state in BURNED_TASK_STATES else ""

    def take(self, task_id: str, *, host: str) -> dict:
        return self._client.call("onelist.take",
                                 {"task_id": task_id, "host": host})

    def set_priority(self, task_id: str, category: str, *,
                     changed_by: str = "vincent") -> dict:
        return self._client.call(
            "onelist.set_priority",
            {"task_id": task_id, "priority_category": category,
             "changed_by": changed_by})

    def prune(self, task_ids, *, reason: str = "",
              holders: bool = False, host: str = "") -> dict:
        return self._client.call("onelist.prune",
                                 {"task_ids": list(task_ids or []),
                                  "reason": str(reason or ""),
                                  "holders": bool(holders),
                                  "host": str(host or "")})

    def prune_duplicates(self, *, reason: str = "",
                         host: str = "") -> dict:
        return self._client.call("onelist.prune_duplicates",
                                 {"reason": str(reason or ""),
                                  "host": str(host or "")})


def entry_for_task(task, *, now=None) -> dict:
    """One task as a one-list entry: plain name, real ETA and its gate (667).

    The name is the task's ``display_name`` or its title without a job number;
    the ETA is the task's own, else the estimate from its planned steps. Nothing
    is invented: a task with no name, ETA or gate is refused by
    :func:`curator_team.queue_proof.entry_for_curator`, not queued without them.
    """
    from curator_team.queue_proof import gate_for_task

    title = str(getattr(task, "title", "") or "")
    name = canonical_task_label(
        getattr(task, "display_name", ""), title) or canonical_task_label(
        plain_name(title), title)
    minutes = int(getattr(task, "eta_minutes", 0) or 0)
    eta_at = str(getattr(task, "eta_at", "") or "")
    basis = "the approved task's estimate" if eta_at else ""
    if not eta_at:
        plan = getattr(task, "plan", None) or []
        if plan_steps(plan):
            minutes, eta_at, basis = eta_for_plan(plan, now=now)
    entry = {
        "task_id": str(getattr(task, "task_id", "") or ""),
        "title": title,
        "branch": str(getattr(task, "branch", "") or ""),
        "queue_priority": getattr(task, "queue_priority", 0) or 0,
    }
    if name:
        entry["name"] = name
    if eta_at:
        entry.update({"eta_at": eta_at, "eta_minutes": minutes,
                      "eta_basis": basis})
        entry["eta"] = eta_phrase(
            eta_at, minutes=minutes,
            base=str(getattr(task, "picked_up_at", "") or ""), now=now,
        )
    gate = gate_for_task(task)
    if gate:
        entry["gate"] = gate
    # Queue rows name their project (Vincent Dec 15 23:24 PT).
    project = str(getattr(task, "project_id", "") or "").strip()
    if project:
        entry["project"] = project
        entry["project_id"] = project
    part = str(getattr(task, "part", "") or "").strip()
    if part:
        entry["part"] = part
    overall = str(getattr(task, "overall_project", "") or "").strip()
    if overall:
        entry["overall_project"] = overall
    return entry


FALLBACK_NAME = "one-list-fallback.json"
# How long an unreachable Mac list is believed before it is probed again.
# Serve cycles run every ~25s; without this every producer/supply/take
# call would burn a full bridge timeout while the Mac is down.
# Dec 16 17:21 PT: 60s of believed-down beside Q135 starved
# Dell/Surface (listed 0, supply 0) long after the Mac list
# answered again; one cycle of belief is enough.
UNREACHABLE_SECONDS = 15.0


def _host_routed(entry: dict, host: str) -> bool:
    """True when an entry's title directs it to ``host`` (or nowhere).

    Fallback dispatch is only safe for work no other device can take:
    a title directing the job to this host, or app/iOS work on the Mac.
    Undirected work stays on the Mac list until it returns, so Dell and
    Surface can never fallback-take the same job.
    """
    from curator_team.build_host import device_hint, is_mac_only_work

    class _Row:
        pass

    row = _Row()
    row.title = str((entry or {}).get("title") or "")
    row.display_name = ""
    hint = device_hint(row)
    if hint:
        return hint == host
    if is_mac_only_work(row):
        return host == "mac"
    return False


class ResilientOneList:
    """The one list, survivable when the Mac host is down (Dec 14 2026).

    Root: the list server lived inside the Mac Melisa serve process, so
    pausing Mac Melisa (keychain dialog respawn) refused port 8772 and
    the Surface sat in LIMBO supply 0, Dan 0/3 beside 125 approved
    tasks. The list is still one literal list — Curator adds, Melisas
    remove — but a Dell/Surface Melisa now:

    * caches every successful peek locally;
    * when the Mac list is unreachable, peeks/takes/adds against the
      local fallback file, restricted to entries routed to her own
      host (see :func:`_host_routed`), so no cross-device double take;
    * records fallback takes as pending and replays them to the Mac
      list when it returns, and pushes fallback-only entries back with
      ``add`` (Curator adds), then clears the fallback. A replayed take
      that finds the entry already taken is journaled in the answer,
      never silently dropped.

    A reachable list that answers "not taken" is final: fallback never
    overrides a live answer.
    """

    def __init__(self, client, *, data_dir, host: str, clock=None):
        self._client = client
        self.host = str(host or "").strip().lower()
        self._clock = clock or time.time
        self._fallback = OneListStore(Path(data_dir) / FALLBACK_NAME)
        self._unreachable_until = 0.0
        self.last_error = ""

    # -- fallback file helpers ------------------------------------------
    def _fallback_data(self) -> dict:
        data = self._fallback._load()
        data.setdefault("pending_takes", [])
        data.setdefault("cached_entries", [])
        return data

    def _fallback_save(self, data: dict) -> None:
        with _Lock(self._fallback.path.with_suffix(".lock")):
            self._fallback._save(data)

    def _believed_down(self) -> bool:
        return self._clock() < self._unreachable_until

    def _mark_down(self, exc: Exception) -> None:
        self._unreachable_until = self._clock() + UNREACHABLE_SECONDS
        self.last_error = f"{type(exc).__name__}: {exc}"[:300]

    def _reconcile(self) -> dict:
        """Replay pending takes + push fallback entries to the live list."""
        data = self._fallback_data()
        pending = list(data.get("pending_takes") or [])
        local_entries = list(data.get("entries") or [])
        if not pending and not local_entries:
            return {"replayed": [], "pushed": [], "conflicts": []}
        replayed, pushed, conflicts = [], [], []
        for row in pending:
            task_id = str(row.get("task_id") or "")
            try:
                answer = self._client.take(task_id, host=self.host)
            except Exception as exc:
                self._mark_down(exc)
                return {"replayed": replayed, "pushed": pushed,
                        "conflicts": conflicts,
                        "reason": f"reconcile stopped: {self.last_error}"}
            replayed.append(task_id)
            if not answer.get("taken"):
                conflicts.append({"task_id": task_id,
                                  "reason": str(answer.get("reason") or "")})
        for entry in local_entries:
            try:
                try:
                    answer = self._client.add(
                        entry,
                        added_by=str(entry.get("added_by") or "curator"),
                        resume=bool(entry.get("resume")),
                        reopen_id=str(entry.get("reopen_id") or ""),
                    )
                except TypeError:
                    # Older client shape (entry only), as in add() below.
                    answer = self._client.add(entry)
            except Exception as exc:
                self._mark_down(exc)
                return {"replayed": replayed, "pushed": pushed,
                        "conflicts": conflicts,
                        "reason": f"reconcile stopped: {self.last_error}"}
            if answer.get("added"):
                pushed.append(str(entry.get("task_id") or ""))
        data["pending_takes"] = []
        data["entries"] = []
        self._fallback_save(data)
        return {"replayed": replayed, "pushed": pushed,
                "conflicts": conflicts,
                "reason": "fallback reconciled to the Mac one list"}

    def _remote_peek(self) -> dict:
        answer = self._client.peek()
        self._unreachable_until = 0.0
        self.last_error = ""
        reconcile = self._reconcile()
        if reconcile.get("replayed") or reconcile.get("pushed"):
            answer = self._client.peek()
            answer["reconcile"] = reconcile
        data = self._fallback_data()
        data["cached_entries"] = list(answer.get("entries") or [])
        self._fallback_save(data)
        answer["source"] = "mac one list"
        return answer

    # -- the OneList surface ---------------------------------------------
    def peek(self) -> dict:
        if not self._believed_down():
            try:
                return self._remote_peek()
            except Exception:
                # One retry before believing the list down: a single
                # slow Mac cycle must not zero Dell/Surface supply
                # beside a full queue (Dec 16 17:21 PT).
                try:
                    return self._remote_peek()
                except Exception as exc:
                    self._mark_down(exc)
        data = self._fallback_data()
        seen, entries = set(), []
        for entry in list(data.get("entries") or []) + \
                list(data.get("cached_entries") or []):
            task_id = str(entry.get("task_id") or "")
            if not task_id or task_id in seen:
                continue
            seen.add(task_id)
            if SUCCESSOR_TITLE_RE.search(str(entry.get("title") or "")):
                continue  # invented supply never serves from fallback
            if _host_routed(entry, self.host):
                entries.append(entry)
        return {"entries": entries, "taken": list(data.get("taken") or [])[-50:],
                "count": len(entries), "source": "local fallback",
                "reason": f"Mac one list unreachable ({self.last_error}); "
                          f"serving {len(entries)} {self.host}-routed "
                          f"fallback entr{'y' if len(entries) == 1 else 'ies'}"}

    def add(self, entry: dict, *, added_by: str = "curator",
            resume: bool = False, reopen_id: str = "") -> dict:
        if added_by not in ("curator", "melisa"):
            raise TeamContractError("only Curator adds to the one list (or Melisa from the project ledger)")
        if not self._believed_down():
            try:
                answer = self._client.add(entry, added_by=added_by,
                                          resume=resume, reopen_id=reopen_id)
                self._unreachable_until = 0.0
                return answer
            except TypeError:
                answer = self._client.add(entry)
                self._unreachable_until = 0.0
                return answer
            except Exception as exc:
                self._mark_down(exc)
        if not _host_routed(entry, self.host):
            return {"added": False,
                    "task_id": str((entry or {}).get("task_id") or ""),
                    "count": len(self._fallback_data().get("entries") or []),
                    "reason": "Mac one list unreachable and the entry is "
                              "not routed to this host; it waits for the "
                              "Mac list instead of a fallback add"}
        answer = self._fallback.add(entry, added_by=added_by, resume=resume,
                                    reopen_id=reopen_id)
        answer["source"] = "local fallback"
        answer["reason"] = (f"Mac one list unreachable "
                            f"({self.last_error}); added to the "
                            f"{self.host} fallback list")
        return answer

    def take(self, task_id: str, *, host: str) -> dict:
        if not self._believed_down():
            try:
                answer = self._client.take(task_id, host=host)
                self._unreachable_until = 0.0
                return answer
            except Exception as exc:
                self._mark_down(exc)
        data = self._fallback_data()
        known = {str(e.get("task_id") or ""): e
                 for e in list(data.get("entries") or [])
                 + list(data.get("cached_entries") or [])}
        entry = known.get(str(task_id or ""))
        if entry is not None and SUCCESSOR_TITLE_RE.search(
                str(entry.get("title") or "")):
            return {"taken": False, "task_id": task_id, "host": host,
                    "count": len(data.get("entries") or []),
                    "reason": "successor churn is never fallback supply; "
                              "no Dan ordered"}
        if entry is None or not _host_routed(entry, self.host):
            return {"taken": False, "task_id": task_id, "host": host,
                    "count": len(data.get("entries") or []),
                    "reason": f"Mac one list unreachable "
                              f"({self.last_error}) and {task_id} is not "
                              f"a {self.host}-routed fallback entry; "
                              f"no Dan ordered"}
        if not any(str(e.get("task_id") or "") == str(task_id)
                   for e in data.get("entries") or []):
            # Cached-only entry: materialise it so the take is atomic.
            self._fallback.add(entry, added_by="curator")
        answer = self._fallback.take(task_id, host=host)
        if answer.get("taken"):
            data = self._fallback_data()
            data["pending_takes"] = list(data.get("pending_takes") or []) + [
                {"task_id": task_id, "host": host, "taken_at": now_iso()}]
            data["cached_entries"] = [
                e for e in data.get("cached_entries") or []
                if str(e.get("task_id") or "") != str(task_id)]
            self._fallback_save(data)
            answer["source"] = "local fallback"
            answer["reason"] = (f"taken from the {self.host} fallback "
                                f"list while the Mac one list is "
                                f"unreachable; replay pending")
        return answer

    def prune(self, task_ids, *, reason: str = "",
              holders: bool = False, host: str = "") -> dict:
        if not self._believed_down():
            try:
                answer = self._client.prune(task_ids, reason=reason,
                                            holders=holders,
                                            host=host or self.host)
                self._unreachable_until = 0.0
                return answer
            except Exception as exc:
                self._mark_down(exc)
        return {"pruned": [], "count": 0,
                "reason": "Mac one list unreachable; dead entries wait "
                          "for the live list, never pruned from cache"}

    def prune_duplicates(self, *, reason: str = "",
                         host: str = "") -> dict:
        if not self._believed_down():
            try:
                answer = self._client.prune_duplicates(
                    reason=reason, host=host or self.host)
                self._unreachable_until = 0.0
                return answer
            except Exception as exc:
                self._mark_down(exc)
        return {"pruned": [], "kept": [], "count": 0,
                "reason": "Mac one list unreachable; duplicate gate "
                          "entries wait for the live list, never "
                          "pruned from cache"}
