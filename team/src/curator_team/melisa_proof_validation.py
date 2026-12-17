"""Melisa combs the proof-incomplete records and validates them.

Vincent Dec 16 2026 20:32 PT: the 648 legacy "complete" records with
zero qualifying evidence (relabeled proof-incomplete, not done) are
Melisa's to comb through and validate. This pass runs inside her own
cycle, dispatch stopped or on, and never orders Dan itself:

- proven-live: fresh qualifying proof already exists on the matched
  job records (fold verify PASS / review PASS / recorded evidence,
  source + timestamp, age <= 7d, newer than any reopen -- the same
  melisa_verify_live_proof gate that guards every close). The proof
  is attached to the task record and it reads proven. Nothing else
  closes here: a fold, merged branch or commit subject alone is not
  proof, and stale proof does not close.
- retire-obsolete-duplicate: exact-title duplicate records (the
  newest is kept as the live record; older copies retire) and work
  Vincent stopped/reversed (Radio station work, FaceTime voicemail
  feature). Classification is stamped with reason + evidence
  source/age; records are NOT cancelled by this pass -- retirement
  is named, held, and reversible, never a silent delete.
- needs-dan-proof-close: everything else. Grouped only where it is
  efficient -- same Part, same validation probe, batches of 12 --
  into detailed held batch tasks (Overall COS, Part, root/evidence,
  files, probe, constraints, proof, per-original-task list). While
  dispatch is stopped they stay ready-held: nothing is added to the
  one list, no approved record is minted around the stop, no Dan is
  ordered. On resume they promote through the one-list choke
  (validate_melisa_add proof-validation lane) and materialize.
  Dan verifies each original task live and records qualifying
  evidence per original; half-done stays open, named.

Every classification carries evidence source + age. Dedupe is by
task_id and deterministic batch id; a rerun re-judges from live
records and never double-lists a batch. Approval is Vincent's
standing direction (validate tasks as Melisa adds them; no done
without Melisa verifying live proof), recorded as approver
owner-standing-direction -- Melisa never self-approves.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from curator_team import one_list as one_list_module
from curator_team.add_validation import validate_melisa_add
from curator_team.evidence_gate import (
    job_evidence_entry, melisa_verify_live_proof)

HELD_NAME = "melisa-proof-validation-held.json"
REQUEST_NAME = "melisa-proof-validation-request.json"
JOURNAL_NAME = "melisa-proof-validation-ledger.jsonl"
REPORT_DIR_NAME = "melisa-proof-validation-reports"
APPROVER = "owner-standing-direction"
APPROVAL_NOTE = (
    "Vincent Dec 16 2026: Melisa combs the 648 proof-incomplete "
    "records and validates them; no task done without Melisa "
    "verifying live proof with source and age; tasks validated as "
    "Melisa adds them; grouping only when needed or more efficient. "
    "Melisa proposes from evidence; standing direction approves.")
BATCH_SIZE = 12
PART_ORDER = ("Curator.1", "Curator", "OS")
PART_PRIORITY = {"Curator.1": 92, "Curator": 88, "OS": 84}
PROBE = "tests/test_melisa_proof_validation.py"
# Work Vincent stopped or reversed: proof-closing it would resurrect
# held work. Named retire-obsolete, held, never promoted to Dan.
OBSOLETE_PATTERNS = (
    (re.compile(r"\bradio\b.*\b(codex|broadcast|station|dj|mixing)\b"
                r"|\bcurator manages radio\b", re.I),
     "Radio work stopped Dec 15 2026 until Vincent reopens it; "
     "station OFF AIR, held work is not proof-closed by Dan"),
    (re.compile(r"facetime voicemail|voicemail first|"
                r"call me: real facetime voicemail", re.I),
     "FaceTime voicemail idea reversed Dec 7 2026; morning "
     "briefings are text only, never re-offer voicemail"),
)


def _text(value) -> str:
    return str(value or "").strip()


def _now_iso(now=None) -> str:
    moment = (datetime.fromtimestamp(float(now), tz=timezone.utc)
              if isinstance(now, (int, float))
              and not isinstance(now, bool)
              else datetime.now(timezone.utc))
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(value):
    try:
        moment = datetime.fromisoformat(
            str(value or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _atomic_write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".proof-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=1, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def infer_part(task: dict) -> str:
    part = _text(task.get("part"))
    if part in PART_ORDER:
        return part
    haystack = (_text(task.get("title")) + " "
                + _text(task.get("branch"))).lower()
    if any(key in haystack for key in (
            "melisa", "dan ", "dan-", "slot", "queue", "one-list",
            "one list", "lease", "freebuff", "account", "dispatch",
            "refill", "takeover", "ledger slice", "job slot")):
        return "Curator.1"
    if any(key in haystack for key in (
            "dashboard", "web", "app", "ios", "native", "connector",
            "ideas", "radio", "progress", "iphone", "status tab")):
        return "OS"
    return "Curator"


def _norm_title(title) -> str:
    return re.sub(r"\s+", " ", _text(title).lower()).strip()


def classify(tasks, jobs, *, now=None) -> list:
    """Classify every proof-incomplete record. Pure: no I/O.

    Returns one row per proof-incomplete task, deduped by task_id,
    each with classification, reason, evidence source + age.
    """
    moment = float(now) if now is not None else time.time()
    at = _now_iso(moment)
    by_task = defaultdict(list)
    for job in jobs or ():
        if not isinstance(job, dict):
            continue
        task_id = _text((job.get("spec") or {}).get("task_id"))
        if task_id:
            by_task[task_id].append(job)
    records = {}
    for task in tasks or ():
        if not isinstance(task, dict):
            continue
        if _text(task.get("proof_status")) != "proof-incomplete":
            continue
        task_id = _text(task.get("task_id"))
        if task_id and task_id not in records:
            records[task_id] = task
    rows = {}
    for task_id, task in records.items():
        namespace = SimpleNamespace(
            kind=task.get("kind"), evidence=task.get("evidence") or [],
            history=task.get("history") or [])
        verdict = melisa_verify_live_proof(
            namespace, records=by_task.get(task_id, []), now=moment)
        updated = _epoch(task.get("updated_at"))
        record_age = (int(max(0, moment - updated))
                      if updated is not None else None)
        row = {
            "task_id": task_id,
            "title": _text(task.get("title")),
            "branch": _text(task.get("branch")),
            "part": infer_part(task),
            "created_at": _text(task.get("created_at")),
            "evidence_count": len(task.get("evidence") or []),
            "matched_jobs": len(by_task.get(task_id, [])),
            "classified_at": at,
            "record_source": "task record + matched job records, "
                             "direct read by Melisa validation pass",
            "record_age_seconds": record_age,
        }
        if verdict.get("ok"):
            entry = None
            for job in by_task.get(task_id, []):
                candidate = job_evidence_entry(job, namespace)
                if candidate is None:
                    continue
                check = melisa_verify_live_proof(
                    namespace, records=[candidate], now=moment)
                if check.get("ok"):
                    entry = candidate
                    break
            row.update({
                "classification": "proven-live",
                "reason": verdict.get("reason") or
                          "fresh qualifying proof verified by Melisa",
                "evidence_source": verdict.get("source") or "",
                "evidence_age_seconds": verdict.get("age_seconds"),
                "evidence_at": verdict.get("at") or "",
                "evidence_entry": entry,
            })
        else:
            stale = 0
            match = re.search(r"stale=(\d+)", verdict.get("reason") or "")
            if match:
                stale = int(match.group(1))
            row.update({
                "classification": "needs-dan-proof-close",
                "reason": ("stale proof only; Melisa re-verifies live "
                           "or Dan proof-closes with fresh evidence"
                           if stale else
                           "no qualifying proof on record; Dan "
                           "proof-closes live or it stays not done"),
                "evidence_source": verdict.get("reason") or "",
                "evidence_age_seconds": record_age,
                "evidence_at": _text(task.get("updated_at")),
                "stale_proof": bool(stale),
            })
        rows[task_id] = row
    # Retire exact-title duplicates among the not-proven: keep the
    # newest record as the live one, older copies retire named.
    by_title = defaultdict(list)
    for row in rows.values():
        if row["classification"] != "proven-live":
            by_title[_norm_title(row["title"])].append(row)
    for title, group in by_title.items():
        if len(group) < 2 or not title:
            continue
        group.sort(key=lambda r: (r["created_at"], r["task_id"]))
        kept = group[-1]
        for row in group[:-1]:
            row.update({
                "classification": "retire-obsolete-duplicate",
                "reason": f"exact-title duplicate of kept record "
                          f"{kept['task_id']} ({kept['created_at']}); "
                          "older copy retires, kept record carries "
                          "the validation",
                "kept_task_id": kept["task_id"],
            })
    # Retire stopped/reversed work: never proof-closed by Dan.
    for row in rows.values():
        if row["classification"] == "proven-live":
            continue
        for pattern, reason in OBSOLETE_PATTERNS:
            if pattern.search(row["title"]):
                row.update({
                    "classification": "retire-obsolete-duplicate",
                    "reason": reason,
                })
                break
    return sorted(rows.values(),
                  key=lambda r: (r["classification"], r["part"],
                                 r["created_at"], r["task_id"]))


def _batch_id(part: str, task_ids) -> str:
    digest = hashlib.sha256(
        "|".join(sorted(task_ids)).encode()).hexdigest()[:10]
    slug = part.lower().replace(".", "").replace(" ", "-")
    return f"proof-{slug}-{digest}"


def build_batches(rows) -> list:
    """Needs-Dan rows grouped efficiently: same Part, batches of 12,
    stale-proof first (closest to proven), then newest first."""
    needs = [r for r in rows
             if r["classification"] == "needs-dan-proof-close"]
    batches = []
    for part in PART_ORDER:
        group = [r for r in needs if r["part"] == part]
        group.sort(key=lambda r: (not r.get("stale_proof"),
                                  r["created_at"], r["task_id"]),
                   reverse=False)
        # stale first, newest first within each stale bucket
        group.sort(key=lambda r: r["created_at"], reverse=True)
        group.sort(key=lambda r: not r.get("stale_proof"))
        for start in range(0, len(group), BATCH_SIZE):
            chunk = group[start:start + BATCH_SIZE]
            task_ids = [r["task_id"] for r in chunk]
            batches.append({
                "batch_id": _batch_id(part, task_ids),
                "part": part,
                "task_ids": task_ids,
                "rows": chunk,
                "stale_proof": sum(1 for r in chunk
                                   if r.get("stale_proof")),
            })
    for index, batch in enumerate(batches):
        batch["queue_priority"] = max(
            40, PART_PRIORITY[batch["part"]] - (index % 10))
    return batches


def batch_entry(batch: dict, *, at: str = "") -> dict:
    """One held batch as a detailed validated-task entry."""
    batch_id = batch["batch_id"]
    part = batch["part"]
    rows = batch["rows"]
    task_id = "t-" + hashlib.sha256(
        batch_id.encode()).hexdigest()[:12]
    listing = "\n".join(
        f"- {r['task_id']} [{r['part']}] {r['title'][:140]} "
        f"(branch {r['branch'] or 'none'}, evidence "
        f"{r['evidence_count']}, matched jobs {r['matched_jobs']}, "
        f"{'stale proof' if r.get('stale_proof') else 'no proof'})"
        for r in rows)
    gate = (f"Proof-validation gate {batch_id}: every listed "
            "original task is verified live with qualifying "
            "evidence (probe/live/rendered/review PASS, source and "
            "age, newer than any reopen) recorded on its own record, "
            "or stays proof-incomplete named half-done. Probe "
            f"{PROBE} exists, changed in this job, and passes.")
    acceptance = (
        f"Gate: all {len(rows)} listed originals proof-closed with "
        f"per-task qualifying evidence or named still-open. Probe "
        f"{PROBE} passes (pytest {PROBE} -q, focused only); commit "
        "early on the named branch; Melisa verifies each close "
        "live/rendered with source and age before complete; ev0 "
        "close refused, folded is not done.")
    failure = (
        f"Melisa validation pass {at or 'Dec 16 2026'} combed the "
        "648 proof-incomplete records: these "
        f"{len(rows)} {part} records carry no fresh qualifying "
        f"proof ({batch.get('stale_proof', 0)} stale-proof only), "
        "so complete does not stick and half-done code/features "
        "hide as done. Source: task records + matched job records "
        "direct read, evidence gate verdict per record.")
    goal = (
        f"Overall: COS. Part: {part}. Vision: Curator is Vincent's "
        "one AI on one connected ecosystem; Melisa tasks Dan, "
        "verifies completion with live proof before calling a task "
        "done, and refills until the task list is empty. Shown "
        "data must be verified current truth with age plain.\n"
        f"Root/evidence: {failure}\n"
        f"Original tasks to validate (grouped only because same "
        f"Part and same validation probe is more efficient; each "
        f"closes on its own evidence, never as a lump):\n{listing}\n"
        "Files: src/curator/tasks.py evidence gate, "
        "src/curator_team/evidence_gate.py, "
        "src/curator_team/melisa_proof_validation.py, the listed "
        "tasks' own allowed_paths for any root fix a proof-close "
        "exposes.\n"
        f"Probe: {PROBE} must exist, change in this job, and pass; "
        "focused tests only, never the full suite as slice check.\n"
        "Constraints: dispatch toggle honored; cancelled/rejected "
        "stays terminal; held work (Radio, Hustler HQ, security, "
        "TestFlight, spend, main, password/login) never auto-added "
        "or proof-closed; no ETA fields; no self-approval -- "
        "standing direction approves, validator choke refuses "
        "thin/duplicate/held adds. A task that is half-done stays "
        "open with the gap named; do not manufacture proof.\n"
        "Proof: per original task, qualifying evidence recorded "
        "(probe result plus live/rendered retest, source and age) "
        "newer than any reopen, Melisa verify gate accepts; batch "
        "complete only when every original is proven or named "
        "still-open with its blocker.")
    return {
        "task_id": task_id,
        "title": f"Melisa proof-validation batch {batch_id}: "
                 f"proof-close {len(rows)} {part} records"[:200],
        "name": f"Proof-close {len(rows)} {part} records"[:120],
        "plain_name": f"Proof-close {len(rows)} {part} records"[:120],
        "branch": f"cos/melisa-{batch_id}",
        "project": "cos", "project_id": "cos",
        "overall_project": "COS", "part": part,
        "queue_priority": int(batch.get("queue_priority") or 80),
        "observation_only": False,
        "gate": gate, "acceptance": acceptance,
        "failure_evidence": failure,
        "allowed_paths": ["src/curator_team/", "src/curator/",
                          "src/curator_web/", "tests/",
                          "docs/proof/"],
        "probe_test": PROBE,
        "goal": goal,
        "plan": [
            "Re-read each listed original record and its matched "
            "job records live; note stale vs no proof per task.",
            "For each original, run its named probe / live or "
            "rendered retest; fix the root only where proof-close "
            "exposes a real gap, smallest true fix.",
            f"Add/change probe {PROBE} proving per-task evidence "
            "recording and ev0/stale refusal; focused pass, "
            "commit early.",
            "Record qualifying evidence per original with source "
            "and age; Melisa verifies each close; half-done stays "
            "open named, batch reports proven vs still-open.",
        ],
        "proof_validation_batch_id": batch_id,
        "proof_validation_task_ids": list(batch["task_ids"]),
        "proof_validation_evidence_source":
            "Melisa validation pass direct read of task + job "
            f"records at {at or 'classification time'}",
        "added_by": "melisa",
        "added_reason": (
            f"Melisa proof-validation batch {batch_id} from the "
            f"648-record comb; {APPROVAL_NOTE}"),
        "approver": APPROVER,
    }


def _default_task_store(data_dir: Path):
    candidate = data_dir.parent / "cos-curator" / "tasks"
    if not candidate.is_dir():
        return None
    try:
        from curator.tasks import TaskStore
        return TaskStore(candidate)
    except Exception:
        return None


def materialize_batch_task(task_store, entry: dict):
    """Approved record for a promoted batch; terminal never revived."""
    if task_store is None or not isinstance(entry, dict):
        return None
    batch_id = _text(entry.get("proof_validation_batch_id"))
    task_id = _text(entry.get("task_id"))
    if not batch_id or not task_id:
        return None
    if _text(entry.get("approver")) != APPROVER:
        return None
    try:
        existing = task_store.load(task_id)
    except Exception:
        existing = None
    if existing is not None:
        return existing if _text(getattr(existing, "state", "")) \
            == "approved" else None
    from curator.tasks import Task, scope_digest

    acceptance = _text(entry.get("acceptance"))
    task = Task(
        task_id=task_id, project_id="cos",
        title=_text(entry.get("title")),
        goal=_text(entry.get("goal")) or acceptance,
        repository="0321-ops-COS/COS",
        branch=_text(entry.get("branch")),
        allowed_paths=[str(p) for p in entry.get("allowed_paths")
                       or []],
        allowed_tools=["project-info", "git-status", "git-log"],
        plan=[str(p) for p in entry.get("plan") or []],
        acceptance=[acceptance] if acceptance else [],
        tool_requests=[],
        queue_priority=int(entry.get("queue_priority") or 80),
    )
    task.display_name = _text(entry.get("name")) or task.title
    task.note("proposed", "melisa",
              f"Melisa proof-validation batch {batch_id} from the "
              "648-record comb, grouped same-Part for efficiency")
    task.note("planned", "melisa",
              "plan: per-original live proof, evidence recorded, "
              "Melisa verifies each close")
    task.note("awaiting_approval", "melisa",
              "standing-approved validation batch, validator-checked")
    task.approver = APPROVER
    task.approval_note = APPROVAL_NOTE
    task.approved_at = _now_iso()
    task.approval_digest = scope_digest(task)
    task.note("approved", "melisa",
              f"standing-approved proof-validation batch {batch_id} "
              f"(Overall COS, Part {_text(entry.get('part'))})")
    task_store.save(task)
    return task


def promote_held_batches(data_dir, *, store=None, task_store=None,
                         now=None, host: str = "") -> dict:
    """Promote held batches; queue held while dispatch stopped."""
    data_dir = Path(data_dir)
    held_path = data_dir / HELD_NAME
    held = _read_json(held_path)
    dispatch = one_list_module.dispatch_state(data_dir)
    base = {"kind": "melisa-proof-validation-promotion",
            "at": _now_iso(now),
            "dispatch_enabled": bool(dispatch.get("enabled")),
            "promoted": [], "ready_held": [], "deduped": [],
            "refused": [], "materialized": [],
            "source": "Melisa proof-validation held batches"}
    if not isinstance(held, dict) or not held.get("batches"):
        return {**base, "state": "no-held-batches", "held": 0}
    rows = [r for r in held.get("batches") or [] if isinstance(r, dict)]

    def _settled(row):
        status = _text(row.get("status"))
        if status == "promoted":
            return True
        if status == "promotion-refused":
            return True
        if not dispatch.get("enabled") and status == \
                "ready-held-dispatch-stopped":
            return True
        return False

    if rows and all(_settled(r) for r in rows):
        return {**base, "state": "settled", "held": len(rows),
                "ready_held": [r.get("batch_id") for r in rows
                               if r.get("status") ==
                               "ready-held-dispatch-stopped"],
                "already_promoted": [r.get("batch_id") for r in rows
                                     if r.get("status") == "promoted"]}
    if store is None:
        store = one_list_module.OneListStore(
            data_dir / one_list_module.LIST_NAME)
    peek = store.peek()
    entries = peek.get("entries") or []
    taken = peek.get("taken") or []
    base["queue_before"] = len(entries)
    base["taken_before"] = len(taken)
    if task_store is None:
        task_store = _default_task_store(data_dir)
    ledger = _read_json(data_dir / "project-ledger.json")
    listed_ids = {_text(e.get("task_id")) for e in entries
                  if isinstance(e, dict)}
    listed_batches = {_text(e.get("proof_validation_batch_id"))
                      for e in entries if isinstance(e, dict)}
    changed = False
    for row in rows:
        batch_id = _text(row.get("batch_id"))
        if _text(row.get("status")) == "promoted":
            continue
        entry = row.get("entry") if isinstance(
            row.get("entry"), dict) else None
        if entry is None:
            row["status"] = "promotion-refused"
            row["promotion_reasons"] = ["held batch entry missing"]
            changed = True
            base["refused"].append({"batch_id": batch_id,
                                    "reasons": row["promotion_reasons"]})
            continue
        verdict = validate_melisa_add(
            entry, existing=entries, ledger=ledger, taken=taken)
        if not verdict["ok"]:
            if entry.get("task_id") in listed_ids or \
                    batch_id in listed_batches:
                row["status"] = "promoted"
                row["promotion_deduped"] = True
                row["promoted_at"] = row.get("promoted_at") \
                    or _now_iso(now)
                changed = True
                base["deduped"].append(batch_id)
                continue
            row["status"] = "promotion-refused"
            row["promotion_reasons"] = verdict["reasons"]
            changed = True
            base["refused"].append({"batch_id": batch_id,
                                    "reasons": verdict["reasons"]})
            continue
        entry = verdict["entry"]
        row["entry"] = entry
        if not dispatch.get("enabled"):
            row["status"] = "ready-held-dispatch-stopped"
            row["promotion_validated_at"] = _now_iso(now)
            row["promotion_reasons"] = []
            changed = True
            base["ready_held"].append(batch_id)
            continue
        answer = store.add(entry, added_by="melisa")
        if not answer.get("added"):
            reason = _text(answer.get("reason"))
            if "already on the one list" in reason:
                row["status"] = "promoted"
                row["promotion_deduped"] = True
                row["promoted_at"] = _now_iso(now)
                changed = True
                base["deduped"].append(batch_id)
            else:
                row["status"] = "promotion-refused"
                row["promotion_reasons"] = [reason or
                                            "one-list add refused"]
                changed = True
                base["refused"].append(
                    {"batch_id": batch_id,
                     "reasons": row["promotion_reasons"]})
            continue
        entries = store.peek().get("entries") or entries
        listed_ids.add(entry["task_id"])
        listed_batches.add(batch_id)
        task = materialize_batch_task(task_store, entry)
        row["status"] = "promoted"
        row["promoted_at"] = _now_iso(now)
        row["promotion_reasons"] = []
        changed = True
        base["promoted"].append(batch_id)
        if task is not None:
            base["materialized"].append(entry["task_id"])
    if changed:
        held["batches"] = rows
        held["at"] = _now_iso(now)
        held["dispatch_enabled"] = bool(dispatch.get("enabled"))
        _atomic_write_json(held_path, held)
    after = store.peek()
    base["queue_after"] = len(after.get("entries") or [])
    base["taken_after"] = len(after.get("taken") or [])
    base["held"] = len(rows)
    base["state"] = ("ready-held-dispatch-stopped"
                     if not dispatch.get("enabled")
                     else "promoted" if base["promoted"]
                     else "settled")
    return base


def run_validation_pass(data_dir, *, host: str = "", now=None,
                        task_store_dir=None) -> dict:
    """Comb every proof-incomplete record once, stamp, hold batches.

    Dispatch state is read and honored: while stopped, batches are
    ready-held only -- queue untouched, no Dan ordered. Proven-live
    records get their qualifying evidence attached and read proven;
    retire rows are stamped named, never cancelled here.
    """
    data_dir = Path(data_dir)
    moment = float(now) if now is not None else time.time()
    at = _now_iso(moment)
    tasks_dir = Path(task_store_dir) if task_store_dir else \
        data_dir.parent / "cos-curator" / "tasks"
    dispatch = one_list_module.dispatch_state(data_dir)
    one_list = _read_json(data_dir / one_list_module.LIST_NAME) or {}
    queue_before = len(one_list.get("entries") or [])
    taken_before = len(one_list.get("taken") or [])
    task_files = {}
    tasks = []
    if tasks_dir.is_dir():
        for path in sorted(tasks_dir.glob("*.json")):
            data = _read_json(path)
            if isinstance(data, dict) and data.get("task_id"):
                task_files[_text(data["task_id"])] = path
                tasks.append(data)
    jobs = []
    jobs_dir = data_dir / "jobs"
    if jobs_dir.is_dir():
        for path in jobs_dir.glob("*.json"):
            data = _read_json(path)
            if isinstance(data, dict):
                jobs.append(data)
    rows = classify(tasks, jobs, now=moment)
    counts = Counter(r["classification"] for r in rows)
    batches = build_batches(rows)
    batch_by_task = {}
    for batch in batches:
        for task_id in batch["task_ids"]:
            batch_by_task[task_id] = batch["batch_id"]
    # Backup the records this pass stamps, before stamping.
    backup_dir = tasks_dir.parent / (
        "tasks-backup-proof-validation-"
        + datetime.fromtimestamp(moment, tz=timezone.utc)
        .strftime("%Y%m%d-%H%M%S"))
    stamped = 0
    proven_closed = 0
    if rows and tasks_dir.is_dir():
        backup_dir.mkdir(parents=True, exist_ok=True)
    by_id = {_text(t.get("task_id")): t for t in tasks}
    for row in rows:
        task = by_id.get(row["task_id"])
        path = task_files.get(row["task_id"])
        if task is None or path is None:
            continue
        _atomic_write_json(backup_dir / path.name, task)
        stamp = {
            "classification": row["classification"],
            "at": at, "by": "melisa",
            "reason": row["reason"],
            "evidence_source": row["evidence_source"],
            "evidence_age_seconds": row["evidence_age_seconds"],
            "evidence_at": row["evidence_at"],
            "record_source": row["record_source"],
            "record_age_seconds": row["record_age_seconds"],
            "part": row["part"],
            "batch_id": batch_by_task.get(row["task_id"], ""),
            "kept_task_id": row.get("kept_task_id", ""),
        }
        if task.get("proof_validation") != stamp:
            task["proof_validation"] = stamp
            stamped += 1
        if row["classification"] == "proven-live":
            entry = row.get("evidence_entry")
            evidence = task.get("evidence")
            if not isinstance(evidence, list):
                evidence = []
                task["evidence"] = evidence
            if isinstance(entry, dict) and entry not in evidence:
                evidence.append(entry)
            if task.get("proof_status") != "proven":
                task["proof_status"] = "proven"
                history = task.get("history")
                if not isinstance(history, list):
                    history = []
                    task["history"] = history
                history.append({
                    "state": "complete", "at": at, "actor": "melisa",
                    "detail": "proof-validation Dec16: Melisa "
                              "verified fresh qualifying live proof "
                              f"({row['evidence_source']}, age "
                              f"{row['evidence_age_seconds']}s); "
                              "proven, not ev0 complete"})
                proven_closed += 1
        task["updated_at"] = at
        _atomic_write_json(path, task)
    held_rows = []
    for batch in batches:
        entry = batch_entry(batch, at=at)
        held_rows.append({
            "batch_id": batch["batch_id"],
            "part": batch["part"],
            "task_ids": batch["task_ids"],
            "count": len(batch["task_ids"]),
            "stale_proof": batch["stale_proof"],
            "queue_priority": entry["queue_priority"],
            "status": "held",
            "entry": entry,
        })
    held = {
        "kind": "melisa-proof-validation-held",
        "at": at, "host": _text(host).lower(),
        "dispatch_enabled": bool(dispatch.get("enabled")),
        "counts": dict(counts),
        "total": len(rows),
        "batches": held_rows,
        "retire": [r for r in rows if r["classification"] ==
                   "retire-obsolete-duplicate"],
        "proven": [{k: v for k, v in r.items()
                    if k != "evidence_entry"} for r in rows
                   if r["classification"] == "proven-live"],
        "source": "Melisa validation pass direct read of task + "
                  f"job records at {at}",
    }
    _atomic_write_json(data_dir / HELD_NAME, held)
    promotion = promote_held_batches(data_dir, now=moment, host=host)
    one_list_after = _read_json(
        data_dir / one_list_module.LIST_NAME) or {}
    report = {
        "kind": "melisa-proof-validation-report",
        "author": "melisa", "at": at, "host": _text(host).lower(),
        "dispatch_enabled": bool(dispatch.get("enabled")),
        "total": len(rows), "counts": dict(counts),
        "batches": len(batches),
        "batch_sizes": [len(b["task_ids"]) for b in batches],
        "batch_parts": dict(Counter(b["part"] for b in batches)),
        "stale_proof_needs_dan": sum(
            1 for r in rows if r.get("stale_proof")
            and r["classification"] == "needs-dan-proof-close"),
        "proven_closed": proven_closed,
        "stamped": stamped,
        "queue_before": queue_before, "taken_before": taken_before,
        "queue_after": len(one_list_after.get("entries") or []),
        "taken_after": len(one_list_after.get("taken") or []),
        "promotion": promotion,
        "backup": str(backup_dir) if rows else "",
        "source": held["source"],
        "evidence_age_seconds": 0,
    }
    report_dir = data_dir / REPORT_DIR_NAME
    report_dir.mkdir(parents=True, exist_ok=True)
    stamp_name = datetime.fromtimestamp(
        moment, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    _atomic_write_json(
        report_dir / f"melisa-proof-validation-{stamp_name}.json",
        {**report, "rows": [
            {k: v for k, v in r.items() if k != "evidence_entry"}
            for r in rows]})
    lines = [
        f"# Melisa proof-validation pass {at}",
        f"Dispatch {'on' if dispatch.get('enabled') else 'STOPPED'}"
        f" · queue {report['queue_before']}->{report['queue_after']}"
        f" · taken {report['taken_before']}->{report['taken_after']}",
        f"Combed {len(rows)} proof-incomplete records "
        f"(source: task + job records direct read, age 0s).",
        f"- proven-live: {counts.get('proven-live', 0)} "
        f"(evidence attached, reads proven)",
        f"- retire-obsolete-duplicate: "
        f"{counts.get('retire-obsolete-duplicate', 0)} "
        "(stamped named, not cancelled)",
        f"- needs-dan-proof-close: "
        f"{counts.get('needs-dan-proof-close', 0)} in "
        f"{len(batches)} held batches "
        f"({report['batch_parts']}, sizes {report['batch_sizes']})",
        f"Promotion: {promotion.get('state')} "
        f"ready-held {len(promotion.get('ready_held') or [])} "
        f"promoted {len(promotion.get('promoted') or [])} "
        f"refused {len(promotion.get('refused') or [])}",
    ]
    (report_dir / f"melisa-proof-validation-{stamp_name}.md") \
        .write_text("\n".join(lines) + "\n", encoding="utf-8")
    with open(data_dir / JOURNAL_NAME, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(report, sort_keys=True) + "\n")
    return report


def run_proof_validation_cycle(data_dir, *, host: str = "",
                               now=None) -> dict:
    """Melisa cycle hook: one-shot request runs the comb; otherwise
    held batches promote on resume. Never orders Dan, never raises
    into the cycle (caller guards), queue untouched while stopped."""
    data_dir = Path(data_dir)
    request = data_dir / REQUEST_NAME
    if request.exists():
        try:
            request.unlink()
        except OSError:
            pass
        return run_validation_pass(data_dir, host=host, now=now)
    if (data_dir / HELD_NAME).exists():
        return promote_held_batches(data_dir, now=now, host=host)
    return {"kind": "melisa-proof-validation", "ran": False,
            "state": "no-request-no-held",
            "at": _now_iso(now),
            "source": "Melisa proof-validation cycle check"}
