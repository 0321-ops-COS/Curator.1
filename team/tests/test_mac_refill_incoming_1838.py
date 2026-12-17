"""Mac refill/incoming probe Dec 16 18:38 PT.

Live: Building 8/16 Q2 Mac 4/6 eligible 0. Q2 = 719/839 explicit
resume entries, record complete-ev0 (listed forever, never eligible).
Producer pool 17 added 0: 5 consumed-reopen add_rejections/cycle
(824/831/811/716/727) because peek hid consumed_reopen_ids (2000)
behind pruned taken rows (194).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

from curator.tasks import Task, TaskStore
from curator_team import one_list
from curator_team import project_ledger as pl
from curator_team import supply_producer as sp

NOW = 1797475000.0


def iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


class Claims:
    def holder(self, task_id, now=None):
        return {}

    def release(self, task_id, host=None):
        return {"released": True}


def named_task(num, state="approved"):
    return Task(task_id=f"t-{num:012d}", project_id="cos",
                title=f"Job {num} incoming slice {num}: gate",
                goal="goal", repository="0321-ops-COS/COS",
                branch=f"cos/job-{num}", allowed_paths=["src/"],
                allowed_tools=["git-status"], state=state,
                queue_priority=90)


def setup(tmp_path, monkeypatch, tasks, jobs=()):
    store = TaskStore(tmp_path / "tasks")
    for task in tasks:
        store.save(task)
    monkeypatch.setattr("curator.config.load_settings",
                        lambda: SimpleNamespace(data_dir=tmp_path))
    ledger = pl.seed_ledger(now=NOW)
    for gate in ledger["gates"]:
        gate["status"] = "held"
        gate["held"] = True
    pl.save_ledger(tmp_path, ledger, now=NOW)
    lst = one_list.OneListStore(tmp_path / "one-list.json")
    coord = SimpleNamespace(store=SimpleNamespace(all=lambda: list(jobs)),
                            claims=Claims(), _one_list=lambda: lst)
    return lst, coord


def job_row(task_id, *, outcome, settled_at, job_id="j-1"):
    return SimpleNamespace(
        job_id=job_id, state="blocked", build_host="mac",
        spec={"task_id": task_id}, updated_at=iso(settled_at),
        reports=[{"outcome": outcome, "finished_at": iso(settled_at)}],
        runs=[])


def test_peek_exposes_consumed_reopen_ids(tmp_path):
    lst = one_list.OneListStore(tmp_path / "one-list.json")
    lst.path.write_text(json.dumps(
        {"entries": [], "taken": [],
         "consumed_reopen_ids": ["r-old", "r-older"]}), encoding="utf-8")
    assert lst.peek()["consumed_reopen_ids"] == ["r-old", "r-older"]


def test_consumed_only_in_store_set_mints_chain_not_rejection(
        tmp_path, monkeypatch):
    task = named_task(824)
    settled = NOW - 7200
    jobs = [job_row(task.task_id, outcome="tests_failed",
                    settled_at=settled, job_id="j-824")]
    lst, coord = setup(tmp_path, monkeypatch, [task], jobs)
    digits = "".join(c for c in iso(settled) if c.isdigit())[:14]
    base_id = f"producer-reopen-{task.task_id}-j-824-{digits}"
    taken_at = NOW - 3600  # stale take under a different reopen id
    lst.path.write_text(json.dumps({
        "entries": [],
        "taken": [{"task_id": task.task_id, "branch": task.branch,
                   "title": task.title, "taken_at": iso(taken_at),
                   "taken_by": "melisa-mac",
                   "reopen_id": "incoming135-job824-r1"}],
        # base AND first chain id consumed, neither in taken rows
        "consumed_reopen_ids": [base_id, f"{base_id}-r{int(taken_at)}"],
    }), encoding="utf-8")
    result = sp.produce(host="mac",
                        settings=SimpleNamespace(data_dir=tmp_path),
                        coordinator=coord, now=NOW)
    assert result["add_rejections"] == [], result
    assert [r["task_id"] for r in result["added"]] == [task.task_id], result
    entry = lst.peek()["entries"][0]
    assert entry["reopen_id"] not in {
        base_id, f"{base_id}-r{int(taken_at)}"}


def test_complete_ev0_resume_entry_counts_eligible(tmp_path, monkeypatch):
    task = named_task(719, state="complete")  # evidence []
    lst, coord = setup(tmp_path, monkeypatch, [task], [])
    lst.path.write_text(json.dumps({"entries": [{
        "task_id": task.task_id, "title": task.title,
        "branch": task.branch, "queue_priority": 184,
        "origin_host": "mac", "resume": True,
        "reopen_id": "incoming135-job719-r1",
        "added_at": iso(NOW - 3600)}], "taken": []}), encoding="utf-8")
    result = sp.produce(host="mac",
                        settings=SimpleNamespace(data_dir=tmp_path),
                        coordinator=coord, now=NOW)
    assert result["holders_pruned"] == [], result
    assert result["eligible_before"] == 1, result
    assert result["ineligible_before"] == 0, result
    assert [e["task_id"] for e in lst.peek()["entries"]] == [task.task_id]


def test_complete_with_evidence_resume_not_eligible(tmp_path, monkeypatch):
    task = named_task(720, state="complete")
    task.evidence = [{"criterion": "gate", "result": "pass"}]
    lst, coord = setup(tmp_path, monkeypatch, [task], [])
    lst.path.write_text(json.dumps({"entries": [{
        "task_id": task.task_id, "title": task.title,
        "branch": task.branch, "queue_priority": 184,
        "origin_host": "mac", "resume": True,
        "reopen_id": "incoming135-job720-r1",
        "added_at": iso(NOW - 3600)}], "taken": []}), encoding="utf-8")
    result = sp.produce(host="mac",
                        settings=SimpleNamespace(data_dir=tmp_path),
                        coordinator=coord, now=NOW)
    assert result["eligible_before"] == 0, result
