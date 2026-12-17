"""Job 206 — reconcile approved candidates with evidence, every cycle.

The wound this module closes: jobs 193 and 194 were committed, job 190 was a
duplicate of landed work and job 199 was committed, yet all four tasks stayed
``approved`` in the Mac task store and the loop kept offering them. They had no
local job record (the work was done on another host or by hand), their branches
were gone, and the fold checks therefore had nothing to read. A candidate that
is still approved but whose work already landed is a ghost: it consumes a queue
place, it can be re-dispatched, and every panel that counts "approved" is
wrong.

The evidence, in the order it is trusted:

1. **A job record that names the task.** The existing
   :func:`curator_team.clearing.task_resolution` rules decide it (complete when
   every attempt landed, cancelled when every attempt is abandoned).
2. **Its branch merged into the batch branch.** Git is the durable proof a fold
   happened, even when the record is gone (job 148's rule).
3. **A commit on the batch branch that cites it.** This is the new evidence: a
   commit subject naming ``job 193``, the task id, or the task's own title means
   that work is in the batch history. The commit sha and subject are recorded
   on the task's own history entry, so a person can check the claim.
4. **A duplicate of a landed candidate.** Two approved tasks with the same
   branch (or, without a branch, the same normalised title) are one piece of
   work. When the other one has landed evidence, this one is cancelled as a
   duplicate naming the original — never silently deleted, and never resolved
   when neither has evidence.
5. **A folded attempt in the batch (job 226).** A related job record folded and
   its landed head is an ancestor of the batch branch, with no live attempt.
   This is the 216/219/222/223 class: folded in a batch, a duplicate attempt
   beside the fold still read open, and the task stayed approved and offered.

A candidate with none of these stays approved and is listed as ``offered`` with
the reason: the honest answer is "no evidence of landed work yet", not a guess
in either direction. Every decision carries an evidence list, and every honour
of a dry run leaves the store untouched.
"""

from __future__ import annotations

import re

from curator_team.clearing import (
    job_folded,
    records_by_task,
    task_resolution,
)
from curator_team.contracts import ACTIVE_STATES, now_iso
from curator_team.evidence_gate import attach_evidence, ensure_completion_evidence

CANDIDATE_ACTOR = "curator-candidates"
CANDIDATE_APPROVED = "approved"
CANDIDATE_COMPLETE = "complete"
CANDIDATE_CANCELLED = "cancelled"

MAX_COMMITS = 300

_LABEL = re.compile(r"^\s*(?:job|task)\s+#?(\d{1,5})\s*[:.\-—]\s*", re.IGNORECASE)
_JOB_NUMBER = re.compile(r"\bjob\s*#?(\d{1,5})\b", re.IGNORECASE)
_CITATION = re.compile(r"^([0-9a-fA-F]{7,40})\s+(.*)$")


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _compact(value: object, limit: int = 300) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: max(limit - 1, 0)].rstrip() + "…"


def _normal(value: object) -> str:
    """Lower-case words only, so two titles compare by what they say."""
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").lower()))


def _task_field(task: object, name: str, default=None):
    if isinstance(task, dict):
        return task.get(name, default)
    return getattr(task, name, default)


def _folded_head(job) -> str:
    """The landed head a folded record's own reports or runs quote, or ``""``.

    Job 226: a completed record is evidence, and the commit it folded at makes
    that evidence checkable on the task's own history. Nothing is inferred when
    the record carries no head.
    """
    for report in reversed(list(getattr(job, "reports", []) or [])):
        if isinstance(report, dict):
            head = _text(report.get("head_sha") or report.get("saved_head"))
            if head:
                return head
    for run in reversed(list(getattr(job, "runs", []) or [])):
        if isinstance(run, dict):
            head = _text(run.get("head_sha"))
            if head:
                return head
    return ""


def commit_citations(log) -> list[dict]:
    """The batch branch's commits as ``{"sha", "subject"}``, never guessed.

    Accepts the lines ``git log --format=%H\\t%s`` produces, dicts that already
    carry the two fields, or ``(sha, subject)`` pairs. A line that cannot be
    read is dropped, so a malformed log can never cite work that is not there.
    """
    citations: list[dict] = []
    for item in log or ():
        sha = subject = ""
        if isinstance(item, dict):
            sha = _text(item.get("sha") or item.get("commit") or "")
            subject = _text(item.get("subject") or item.get("message") or "")
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            sha = _text(item[0])
            subject = _text(item[1])
        elif isinstance(item, str):
            match = _CITATION.match(item.strip())
            if match:
                sha, subject = match.group(1), match.group(2).strip()
        if len(sha) < 7 or not subject:
            continue
        citations.append({"sha": sha, "subject": subject})
        if len(citations) >= MAX_COMMITS:
            break
    return citations


def task_job_numbers(task) -> set[str]:
    """The job numbers this task's own title/name cites (``Job 193`` → 193)."""
    numbers: set[str] = set()
    for field in ("title", "display_name"):
        text = _text(_task_field(task, field, ""))
        for match in _JOB_NUMBER.finditer(text):
            numbers.add(match.group(1))
        label = _LABEL.match(text)
        if label:
            numbers.add(label.group(1))
    return numbers


def task_title(task) -> str:
    """The task's title without a leading ``Job 193:`` label."""
    text = _text(_task_field(task, "title", ""))
    return _LABEL.sub("", text).strip() or text


def subject_cites(subject: str, task) -> str:
    """Why this commit subject cites the task, or ``""``.

    Only explicit evidence counts: the task id, an explicit ``job N`` number
    the task's own title carries, or the task's normalised title (at least ten
    characters, so a two-word generic title cannot claim an unrelated commit).
    """
    body = _text(subject)
    if not body:
        return ""
    folded = body.casefold()
    task_id = _text(_task_field(task, "task_id", ""))
    if task_id and task_id.casefold() in folded:
        return f"the commit subject names task {task_id}"
    for number in sorted(task_job_numbers(task)):
        if re.search(rf"\bjob\s*#?{re.escape(number)}\b", folded):
            return f"the commit subject names job {number}"
    title = _normal(task_title(task))
    if len(title) >= 10 and title in _normal(body):
        return f"the commit subject names the task's title '{task_title(task)[:80]}'"
    return ""


def candidate_key(task) -> str:
    """The key two candidates share when they are the same piece of work."""
    branch = _text(_task_field(task, "branch", "")).strip().lower()
    if branch:
        return f"branch:{branch}"
    title = _normal(task_title(task))
    return f"title:{title}" if title else ""


def _citations_for(task, citations) -> tuple[dict, str]:
    for citation in citations:
        why = subject_cites(citation["subject"], task)
        if why:
            return citation, why
    return {}, ""


def _live_attempt(related) -> str:
    """The job id of a related attempt that is dispatched or building, or ``""``.

    Job 468: a branch-merged proof must never complete a task while an attempt
    that names it is in flight. The record's state is honest evidence here; a
    folded record is terminal and never blocks (job 244).
    """
    for item in related or ():
        if job_folded(item):
            continue
        if _text(_task_field(item, "state", "")) in ACTIVE_STATES:
            return _text(_task_field(item, "job_id", ""))
    return ""


def _task_list(tasks) -> list:
    if tasks is None:
        return []
    try:
        return list(tasks.all()) if hasattr(tasks, "all") else list(tasks)
    except Exception:
        return []


def _record_list(jobs) -> list:
    if jobs is None:
        return []
    try:
        return list(jobs.all()) if hasattr(jobs, "all") else list(jobs)
    except Exception:
        return []


def _save_task(tasks, task) -> None:
    tasks.save(task)


def reconcile_candidates(
    tasks,
    jobs=(),
    *,
    commit_log=(),
    branch_merged=None,
    fold_proof=None,
    dry_run: bool = False,
    audit=None,
    at: str = "",
) -> dict:
    """Reconcile every approved candidate with the evidence that names it.

    ``tasks`` is the task store (or a list), ``jobs`` the job store (or a list),
    ``commit_log`` the batch branch's commits, and ``branch_merged`` an optional
    ``task -> merged head sha`` probe (the loop wires job 148's git check here).
    ``fold_proof`` is job 226's ``task -> fold reason`` probe: a related job
    record folded and its landed head is an ancestor of the batch branch, with
    no live attempt. It resolves the folded-but-approved class (216/219/222/223)
    even when a duplicate attempt beside the fold still reads open, and even when
    the task carries no job record of its own.
    Returns a report with one entry per decision and the evidence behind it; a
    dry run returns exactly what it would do and writes nothing.
    """
    now = str(at or now_iso())
    citations = commit_citations(commit_log)
    records = _record_list(jobs)
    # Job 453: one index, not a full record scan per candidate.
    related_by_task = records_by_task(records)
    approved = [
        task
        for task in _task_list(tasks)
        if str(_task_field(task, "state", "")) == CANDIDATE_APPROVED
    ]
    report: dict = {
        "at": now,
        "dry_run": bool(dry_run),
        "checked": len(approved),
        "resolved": [],
        "duplicates": [],
        "offered": [],
        "unpaired_duplicates": [],
        "failures": [],
        "evidence": {},
        "cleared": 0,
    }

    def note(event: str, **detail) -> None:
        if audit is None:
            return
        try:
            audit(event, **detail)
        except Exception:
            pass

    decisions: dict[str, dict] = {}
    for task in approved:
        task_id = _text(_task_field(task, "task_id", ""))
        entry: dict = {
            "task_id": task_id,
            "name": _compact(task_title(task), 90),
            "action": "offered",
            "state": CANDIDATE_APPROVED,
            "reason": "",
            "evidence": [],
            "job_id": "",
            "commit": "",
            "claim": "",
        }
        related = related_by_task.get(task_id, [])
        # Job 468: a live attempt blocks the branch-merged proof. A dispatched
        # or running record that names the task is work in flight, and the 466
        # strand was completed on a branch that held no work at all.
        live_attempt = _live_attempt(related)
        resolution = task_resolution(task, related)
        if resolution is not None:
            entry.update(
                action="resolved",
                state=str(resolution.state),
                reason=resolution.reason,
                job_id=str(resolution.job_id or ""),
            )
            entry["claim"] = f"record:{resolution.job_id}" if resolution.job_id else "record"
            if str(resolution.state) == CANDIDATE_COMPLETE:
                landed = next(
                    (
                        item
                        for item in related
                        if _text(getattr(item, "job_id", "")) == str(resolution.job_id)
                    ),
                    None,
                )
                head = _folded_head(landed) if landed is not None else ""
                if head:
                    entry["reason"] = f"{entry['reason']}; folded at {head[:12]}"
                    entry["evidence"].append(f"fold head {head[:12]}")
            entry["evidence"].append(
                f"job record {resolution.job_id} names the task "
                f"({', '.join(sorted({str(getattr(item, 'state', '')) for item in related}))})"
                if resolution.job_id
                else resolution.reason
            )
        else:
            merged = ""
            if branch_merged is not None and not live_attempt:
                try:
                    merged = _text(branch_merged(task))
                except Exception:
                    merged = ""
            if merged:
                branch = _text(_task_field(task, "branch", ""))
                entry.update(
                    action="resolved",
                    state=CANDIDATE_COMPLETE,
                    reason=(
                        f"its branch '{branch}' is already merged into the batch "
                        f"branch (head {merged[:12]}), so its work already landed"
                    ),
                )
                entry["claim"] = f"merged:{merged}"
                entry["evidence"].append(f"merged branch head {merged[:12]}")
            else:
                folded_reason = ""
                if fold_proof is not None:
                    try:
                        folded_reason = _text(fold_proof(task))
                    except Exception:  # an unreadable probe is no proof
                        folded_reason = ""
                if folded_reason:
                    entry.update(
                        action="resolved",
                        state=CANDIDATE_COMPLETE,
                        reason=folded_reason,
                    )
                    entry["claim"] = "fold"
                    entry["evidence"].append(folded_reason)
                else:
                    citation, why = _citations_for(task, citations)
                    if citation:
                        entry.update(
                            action="resolved",
                            state=CANDIDATE_COMPLETE,
                            reason=(
                                f"a commit in the batch history cites it: "
                                f"{why}; commit {citation['sha'][:12]} "
                                f"'{_compact(citation['subject'], 120)}'"
                            ),
                            commit=citation["sha"],
                        )
                        entry["claim"] = f"commit:{citation['sha']}"
                        entry["evidence"].append(
                            f"batch commit {citation['sha']}: "
                            f"{_compact(citation['subject'], 160)}"
                        )
        if entry["action"] == "resolved" and entry["state"] == CANDIDATE_COMPLETE:
            # 813/816: fold/merged/commit-subject alone never completes.
            # Record folded-job verify evidence when it exists and is
            # newer than the latest reopen; otherwise refuse by name
            # and the candidate stays approved/offered for live proof.
            ok, gate_reason, attach = ensure_completion_evidence(task, related)
            if not ok:
                entry.update(
                    action="offered",
                    state=CANDIDATE_APPROVED,
                    reason=f"{gate_reason}; refused proof was: {entry['reason']}",
                    commit="",
                    claim="",
                )
                entry["evidence"].append("evidence gate 813/816 refused ev0 completion")
                entry["_gate_refused"] = True
            elif attach is not None:
                entry["_attach_evidence"] = attach
                entry["evidence"].append(
                    f"verify evidence recorded (816): {attach.get('probe')} "
                    f"at {attach.get('at')}"
                )
        if entry["action"] == "offered":
            if live_attempt:
                entry["reason"] = (
                    f"{live_attempt} is dispatched or building and names the task, "
                    "so the branch-merged proof is not used; the candidate stays "
                    "approved and offered (job 468)"
                )
                entry["evidence"].append(
                    f"live attempt {live_attempt} blocks the merged-branch proof"
                )
            elif not entry.pop("_gate_refused", False):
                entry["reason"] = (
                    "no job record, folded-in-batch proof, merged branch or commit in "
                    "the batch history names it yet, so it stays approved and offered"
                )
        decisions[task_id] = entry

    # One commit or one merged branch is one piece of work. When it cites more
    # than one candidate, the candidates that share a key are one job: the
    # lowest task id claims it and the others are duplicates. Candidates with
    # different keys are left offered -- the evidence is ambiguous and this
    # pass does not pick a winner on a guess.
    claims: dict[str, list[str]] = {}
    for task in approved:
        task_id = _text(_task_field(task, "task_id", ""))
        claim = (decisions.get(task_id) or {}).get("claim") or ""
        if claim.startswith(("commit:", "merged:")):
            claims.setdefault(claim, []).append(task_id)
    for claim, task_ids in claims.items():
        if len(task_ids) <= 1:
            continue
        tasks_by_id = {
            _text(_task_field(task, "task_id", "")): task for task in approved
        }
        keys = {candidate_key(tasks_by_id.get(task_id)) for task_id in task_ids}
        if len(keys) != 1 or "" in keys:
            for task_id in task_ids:
                entry = decisions[task_id]
                entry.update(
                    action="offered",
                    state=CANDIDATE_APPROVED,
                    reason=(
                        f"the {claim.split(':', 1)[0]} evidence is shared by several "
                        "approved candidates with different scopes, so no candidate "
                        "is claimed on that evidence"
                    ),
                    commit="",
                )
            continue
        winner = sorted(task_ids)[0]
        original = decisions[winner]
        for task_id in task_ids:
            if task_id == winner:
                continue
            entry = decisions[task_id]
            entry.update(
                action="duplicate",
                state=CANDIDATE_CANCELLED,
                duplicate_of=winner,
                commit="",
                reason=(
                    f"it duplicates {winner}, and the same evidence names both: "
                    f"{original['reason']}"
                ),
            )
            entry["evidence"].append(f"{winner} claims the same evidence")

    # A landed candidate's key is the evidence a duplicate is cancelled against.
    landed_keys: dict[str, dict] = {}
    for task in approved:
        task_id = _text(_task_field(task, "task_id", ""))
        entry = decisions.get(task_id) or {}
        key = candidate_key(task)
        if key and entry.get("action") == "resolved":
            landed_keys.setdefault(key, entry)

    for task in approved:
        task_id = _text(_task_field(task, "task_id", ""))
        entry = decisions.get(task_id)
        if entry is None or entry["action"] != "offered":
            continue
        key = candidate_key(task)
        if not key:
            continue
        original = landed_keys.get(key)
        if original is not None:
            entry.update(
                action="duplicate",
                state=CANDIDATE_CANCELLED,
                reason=(
                    f"it duplicates {original['task_id']} ('{original['name']}'), "
                    f"whose work already landed: {original['reason']}"
                ),
                duplicate_of=original["task_id"],
            )
            entry["evidence"].extend(
                [f"the same candidate key {key}", f"{original['task_id']} landed"]
                + list(original.get("evidence") or [])
            )
            continue
        # Neither candidate has landed evidence: report the pair, cancel nothing.
        related = related_by_task.get(task_id, [])
        if related:
            continue
        siblings = [
            other
            for other in approved
            if _text(_task_field(other, "task_id", "")) != task_id
            and candidate_key(other) == key
            and (decisions.get(_text(_task_field(other, "task_id", ""))) or {}).get("action")
            == "offered"
        ]
        if siblings:
            entry["evidence"].append(
                "another approved candidate shares its key ("
                + ", ".join(_text(_task_field(other, "task_id", "")) for other in siblings[:4])
                + "); neither has landed evidence, so no one was cancelled"
            )
            report["unpaired_duplicates"].append(
                {
                    "task_id": task_id,
                    "key": key,
                    "also": [_text(_task_field(other, "task_id", "")) for other in siblings],
                }
            )

    for task in approved:
        task_id = _text(_task_field(task, "task_id", ""))
        entry = decisions.get(task_id)
        if entry is None:
            continue
        report["evidence"][task_id] = list(entry.get("evidence") or [])
        if entry["action"] == "offered":
            report["offered"].append(entry)
            note(
                "candidate_offered",
                task=task_id,
                reason=entry["reason"],
                evidence=entry["evidence"],
                applied=not dry_run,
            )
            continue
        if not dry_run:
            try:
                attach_evidence(task, entry.pop("_attach_evidence", None))
                task.note(entry["state"], CANDIDATE_ACTOR, entry["reason"])
                _save_task(tasks, task)
            except Exception as exc:  # one unreadable record never stops the pass
                failure = {
                    "task_id": task_id,
                    "error": f"{type(exc).__name__}: {exc}"[:300],
                }
                report["failures"].append(failure)
                note("candidate_save_failed", **failure)
                continue
        entry.pop("_attach_evidence", None)
        bucket = "resolved" if entry["action"] == "resolved" else "duplicates"
        report[bucket].append(entry)
        note(
            "candidate_reconciled",
            task=task_id,
            action=entry["action"],
            state=entry["state"],
            reason=entry["reason"],
            evidence=entry["evidence"],
            applied=not dry_run,
        )

    report["cleared"] = len(report["resolved"]) + len(report["duplicates"])
    report["at"] = now
    return report


__all__ = [
    "CANDIDATE_ACTOR",
    "CANDIDATE_APPROVED",
    "CANDIDATE_CANCELLED",
    "CANDIDATE_COMPLETE",
    "candidate_key",
    "commit_citations",
    "reconcile_candidates",
    "subject_cites",
    "task_job_numbers",
    "task_title",
]
