"""Melisa proof-validation comb (Dec 16 2026): 648 classified,
proven only on fresh qualifying proof, batches held while stopped."""
import json
import time
from datetime import datetime, timedelta, timezone

from curator_team import melisa_proof_validation as mpv
from curator_team.add_validation import validate_melisa_add


def _iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _task(task_id, title, *, created_days_ago=2, branch=None):
    now = time.time()
    return {
        "task_id": task_id, "title": title, "kind": "build",
        "state": "complete", "proof_status": "proof-incomplete",
        "branch": branch or f"cos/{task_id}",
        "evidence": [], "history": [],
        "created_at": _iso(now - created_days_ago * 86400),
        "updated_at": _iso(now - 3600),
        "goal": "g" * 500, "acceptance": ["a"], "allowed_paths": ["src/"],
        "plan": ["p"],
    }


def _fold_job(task_id, *, days_ago=1, tests=9):
    now = time.time()
    return {
        "job_id": f"j-{task_id}", "state": "folded",
        "spec": {"task_id": task_id}, "evidence": [], "review": None,
        "reports": [{
            "verdict": "PASS", "test_count": tests,
            "finished_at": _iso(now - days_ago * 86400),
            "health": {"ok": True, "url": "http://127.0.0.1:8765"},
            "head_sha": "abc123",
        }],
    }


def test_classify_proven_stale_duplicate_obsolete_needs_dan():
    now = time.time()
    tasks = [
        _task("t-aaaaaaaaaaaa", "Job 1 Melisa slot truth"),
        _task("t-bbbbbbbbbbbb", "Job 2 Dashboard truth"),
        _task("t-cccccccccccc", "Job 743 ledger slice local-routing: Local routing",
              created_days_ago=3),
        _task("t-dddddddddddd", "Job 743 ledger slice local-routing: Local routing",
              created_days_ago=1),
        _task("t-eeeeeeeeeeee", "Job 757 Curator manages Radio Codex via Connectors"),
        _task("t-ffffffffffff", "Job 3 Curator voice reply"),
    ]
    jobs = [_fold_job("t-aaaaaaaaaaaa", days_ago=1),
            _fold_job("t-bbbbbbbbbbbb", days_ago=30)]
    rows = mpv.classify(tasks, jobs, now=now)
    by_id = {r["task_id"]: r for r in rows}
    assert by_id["t-aaaaaaaaaaaa"]["classification"] == "proven-live"
    assert by_id["t-aaaaaaaaaaaa"]["evidence_age_seconds"] <= 2 * 86400
    assert by_id["t-aaaaaaaaaaaa"]["evidence_source"]
    # stale proof never closes
    assert by_id["t-bbbbbbbbbbbb"]["classification"] == \
        "needs-dan-proof-close"
    assert by_id["t-bbbbbbbbbbbb"]["stale_proof"] is True
    # exact-title duplicate: older retires, newest kept
    assert by_id["t-cccccccccccc"]["classification"] == \
        "retire-obsolete-duplicate"
    assert by_id["t-cccccccccccc"]["kept_task_id"] == "t-dddddddddddd"
    assert by_id["t-dddddddddddd"]["classification"] == \
        "needs-dan-proof-close"
    # stopped Radio work retires named, never proof-closed
    assert by_id["t-eeeeeeeeeeee"]["classification"] == \
        "retire-obsolete-duplicate"
    assert by_id["t-ffffffffffff"]["classification"] == \
        "needs-dan-proof-close"
    # every row carries evidence source + age
    for row in rows:
        assert row["evidence_source"]
        assert row["record_age_seconds"] is not None


def test_batches_grouped_same_part_capped_and_validated():
    rows = []
    for i in range(30):
        rows.append({
            "task_id": f"t-{i:012d}", "title": f"Job {i} Melisa slot",
            "branch": f"cos/x{i}", "part": "Curator.1",
            "classification": "needs-dan-proof-close",
            "created_at": _iso(time.time() - i * 3600),
            "evidence_count": 0, "matched_jobs": 1,
            "stale_proof": i < 3,
        })
    batches = mpv.build_batches(rows)
    assert [len(b["task_ids"]) for b in batches] == [12, 12, 6]
    assert all(b["part"] == "Curator.1" for b in batches)
    entry = mpv.batch_entry(batches[0], at=_iso(time.time()))
    verdict = validate_melisa_add(entry, existing=[], taken=[])
    assert verdict["ok"], verdict["reasons"]
    # self-approval refused
    bad = dict(entry, approver="melisa")
    assert not validate_melisa_add(bad, existing=[], taken=[])["ok"]
    # duplicate batch listed refused
    dup = validate_melisa_add(entry, existing=[entry], taken=[])
    assert not dup["ok"]


def test_run_pass_dispatch_stopped_holds_batches(tmp_path):
    data = tmp_path / "cos-team"
    tasks_dir = tmp_path / "cos-curator" / "tasks"
    (data / "jobs").mkdir(parents=True)
    tasks_dir.mkdir(parents=True)
    (data / "dispatch-toggle.json").write_text(json.dumps(
        {"enabled": False, "changed_by": "vincent"}))
    (data / "one-list.json").write_text(json.dumps(
        {"entries": [{"task_id": "t-queued000001"}], "taken": []}))
    proven = _task("t-aaaaaaaaaaaa", "Job 1 Melisa slot truth")
    needs = _task("t-bbbbbbbbbbbb", "Job 2 Dashboard truth")
    for task in (proven, needs):
        (tasks_dir / f"{task['task_id']}.json").write_text(
            json.dumps(task))
    job = _fold_job("t-aaaaaaaaaaaa", days_ago=1)
    (data / "jobs" / "j1.json").write_text(json.dumps(job))

    report = mpv.run_validation_pass(data, host="mac")
    assert report["counts"] == {"proven-live": 1,
                                "needs-dan-proof-close": 1}
    assert report["queue_before"] == report["queue_after"] == 1
    assert report["taken_before"] == report["taken_after"] == 0
    assert report["promotion"]["state"] == \
        "ready-held-dispatch-stopped"
    assert len(report["promotion"]["ready_held"]) == 1
    # proven record carries evidence + proven, needs stays not done
    closed = json.loads(
        (tasks_dir / "t-aaaaaaaaaaaa.json").read_text())
    assert closed["proof_status"] == "proven"
    assert closed["evidence"]
    open_rec = json.loads(
        (tasks_dir / "t-bbbbbbbbbbbb.json").read_text())
    assert open_rec["proof_status"] == "proof-incomplete"
    assert open_rec["proof_validation"]["classification"] == \
        "needs-dan-proof-close"
    # rerun dedupes: proven no longer combed, batch id stable
    held1 = json.loads((data / mpv.HELD_NAME).read_text())
    report2 = mpv.run_validation_pass(data, host="mac")
    held2 = json.loads((data / mpv.HELD_NAME).read_text())
    assert report2["total"] == 1
    assert held1["batches"][0]["batch_id"] == \
        held2["batches"][0]["batch_id"]
    assert report2["queue_after"] == 1
