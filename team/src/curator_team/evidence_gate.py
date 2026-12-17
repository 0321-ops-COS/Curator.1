"""Jobs 813/816 — evidence recording + completion gate for fold paths.

Melisa must verify task completion with live proof before a task reads
complete. The manager fold already runs that verification (focused
probe tests, tiered acceptance, live 8765 health, verdict PASS) but
never recorded it on the task, so every completion read evidence=0 and
reopen loops re-completed on the old fold alone (813, Dec 16 17:09-
17:18 PT, four times, Dan never re-seated).

This module is the one place fold paths ask: does this task carry
qualifying evidence (see curator.tasks.qualifying_evidence), or does
its folded job record carry verify evidence that can be recorded onto
the task now (816)? If neither, completion is refused by name and the
task stays approved. Pre-reopen evidence never closes a reopened task.
"""

from __future__ import annotations

from curator.tasks import evidence_gate_reason, qualifying_evidence, reopen_epoch


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _report_entry(report: dict, *, job_id: str = "") -> dict | None:
    """Qualifying evidence from one manager fold report, or None."""
    if not isinstance(report, dict):
        return None
    verdict = _text(report.get("verdict")).upper()
    tiered = report.get("tiered_verify") if isinstance(
        report.get("tiered_verify"), dict) else {}
    tiered_ok = _text(tiered.get("outcome")).casefold() == "passed"
    if verdict != "PASS" and not tiered_ok:
        return None
    try:
        tests = int(report.get("test_count") or 0)
    except (TypeError, ValueError):
        tests = 0
    if tests <= 0 and not tiered_ok:
        return None
    health = report.get("health") if isinstance(report.get("health"), dict) else {}
    live_ok = health.get("ok") is True
    at = _text(report.get("finished_at")) or _text(report.get("reported_at"))
    if not at:
        return None
    return {
        "kind": "fold-verify-816",
        "verdict": "PASS",
        "probe": f"focused tests {tests} passed" if tests else "tiered verify passed",
        "test_count": tests,
        "live_retest": "verified" if live_ok else "",
        "live_source": _text(health.get("url")) if live_ok else "",
        "live_ok": live_ok,
        "head_sha": _text(report.get("head_sha")),
        "job_id": job_id or _text(report.get("job_id")),
        "at": at,
        "source": "manager fold verify recorded on task (816): probe + "
                  "tiered acceptance + live health, verdict PASS",
    }


def job_evidence_entry(job, task=None) -> dict | None:
    """Importable qualifying evidence from a folded job record/dict."""
    candidates: list[dict] = []
    if isinstance(job, dict):
        for entry in job.get("evidence") or []:
            if isinstance(entry, dict):
                candidates.append(dict(entry))
        review = job.get("review") if isinstance(job.get("review"), dict) else {}
        if _text(review.get("verdict")).upper() == "PASS":
            candidates.append({
                "kind": "review-816", "verdict": "PASS",
                "checks": list(review.get("checks") or []),
                "probe": "curator review checks",
                "job_id": _text(job.get("job_id")),
                "at": _text(review.get("verified_at")),
                "source": "curator review PASS recorded on task (816)",
            })
        for report in reversed(job.get("reports") or []):
            entry = _report_entry(report, job_id=_text(job.get("job_id")))
            if entry:
                candidates.append(entry)
                break
        entry = _report_entry(job)
        if entry:
            candidates.append(entry)
    else:
        for entry in getattr(job, "evidence", []) or []:
            if isinstance(entry, dict):
                candidates.append(dict(entry))
        review = getattr(job, "review", None)
        if isinstance(review, dict) and _text(review.get("verdict")).upper() == "PASS":
            candidates.append({
                "kind": "review-816", "verdict": "PASS",
                "checks": list(review.get("checks") or []),
                "probe": "curator review checks",
                "job_id": _text(getattr(job, "job_id", "")),
                "at": _text(review.get("verified_at")),
                "source": "curator review PASS recorded on task (816)",
            })
        for report in reversed(list(getattr(job, "reports", []) or [])):
            entry = _report_entry(
                report, job_id=_text(getattr(job, "job_id", "")))
            if entry:
                candidates.append(entry)
                break
    if task is None:
        return candidates[0] if candidates else None
    # Reuse the task gate itself: probe the entry against the task's
    # reopen epoch by checking it as the task's only evidence.
    since = reopen_epoch(getattr(task, "history", []) or [])
    from curator.tasks import _entry_qualifies
    for entry in candidates:
        if _entry_qualifies(entry, since):
            return entry
    return None


def ensure_completion_evidence(task, jobs=(), report=None):
    """(ok, reason, entry_to_attach) for completing ``task`` (813/816).

    ``entry_to_attach`` is verify evidence found on a folded job/report
    that the caller must record on the task before completing it; it is
    None when the task already carries qualifying evidence. When not
    ok, the caller refuses by name and the task stays approved.
    """
    if qualifying_evidence(task) is not None:
        return True, "", None
    if report is not None:
        entry = job_evidence_entry(report, task)
        if entry is not None:
            return True, "", entry
    for job in jobs or ():
        if job is None:
            continue
        entry = job_evidence_entry(job, task)
        if entry is not None:
            return True, "", entry
    return False, evidence_gate_reason(task), None


def attach_evidence(task, entry) -> bool:
    """Record verify evidence on the task once (816)."""
    if not entry:
        return False
    key = (entry.get("kind"), entry.get("job_id"), entry.get("at"))
    for existing in getattr(task, "evidence", []) or []:
        if isinstance(existing, dict) and (
            existing.get("kind"), existing.get("job_id"), existing.get("at")
        ) == key:
            return False
    task.evidence = list(getattr(task, "evidence", []) or []) + [dict(entry)]
    return True


__all__ = [
    "attach_evidence",
    "ensure_completion_evidence",
    "job_evidence_entry",
]
