"""Jobs 813/816: no complete without qualifying evidence; cancelled terminal.

Canaries: stale (pre-reopen fold/evidence), unknown (ev0/commit-subject
only), duplicate (duplicate of an ev0 original is not cancelled).
"""
import copy
import tempfile
import unittest
from pathlib import Path

from curator.tasks import Task, TaskStateError, TaskStore
from curator_team.candidates import reconcile_candidates
from curator_team.evidence_gate import ensure_completion_evidence
from curator_team.state_sync import merge_task
from curator_team.store import JobStore
from team_support import REPOSITORY, job_record, make_spec

NOW = "2026-12-16T18:40:00+00:00"
OLD = "2026-12-16T10:00:00+00:00"
REOPEN = "2026-12-16T18:08:00+00:00"
FRESH = "2026-12-16T18:39:00+00:00"
PROOF = {
    "kind": "fold-verify-816", "verdict": "PASS",
    "probe": "tests/test_job816_evidence_gate.py", "test_count": 9,
    "live_retest": "verified", "live_source": "http://127.0.0.1:8765/progress",
    "at": FRESH, "source": "probe + rendered live retest",
}


def make_task(task_id="t-813813813813", *, title="Job 813: proof-close", **kw):
    return Task(
        task_id=task_id, project_id="cos", title=title, goal="verify live",
        repository=REPOSITORY, branch="cos/job813", allowed_paths=["src/"],
        allowed_tools=[], state=kw.pop("state", "approved"),
        plan=["inspect", "verify"], **kw,
    )


class EvidenceGateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.tasks = TaskStore(self.base / "tasks")
        self.jobs = JobStore(self.base / "jobs")

    def tearDown(self):
        self._tmp.cleanup()

    def test_note_complete_ev0_refused_stays_approved(self):
        task = make_task()
        with self.assertRaises(TaskStateError) as ctx:
            task.note("complete", "curator-candidates", "its job folded")
        self.assertIn("evidence gate 813/816", str(ctx.exception))
        self.assertEqual(task.state, "approved")

    def test_preset_approved_over_complete_history_still_gated(self):
        task = make_task(history=[
            {"state": "complete", "at": OLD, "actor": "curator-candidates",
             "detail": "folded at e6d2d760"}])
        with self.assertRaises(TaskStateError):
            task.note("complete", "curator-candidates", "its job folded")
        self.assertEqual(task.state, "approved")

    def test_commit_subject_alone_never_completes(self):
        self.tasks.save(make_task())
        report = reconcile_candidates(
            self.tasks, self.jobs,
            commit_log=[("a" * 40, "job 813: proof-close landed")],
        )
        task = self.tasks.load("t-813813813813")
        self.assertEqual(task.state, "approved")
        self.assertEqual(report["cleared"], 0)
        self.assertIn("evidence gate 813/816", report["offered"][0]["reason"])

    def test_stale_pre_reopen_evidence_refused_fresh_proof_closes(self):
        task = make_task(
            evidence=[dict(PROOF, at=OLD)],
            history=[
                {"state": "complete", "at": OLD, "actor": "curator-candidates",
                 "detail": "folded"},
                {"state": "approved", "at": REOPEN, "actor": "manager",
                 "detail": "REOPEN incoming135 p400 ev=0"},
            ],
        )
        with self.assertRaises(TaskStateError):
            task.note("complete", "curator-candidates", "its job folded")
        task.evidence.append(dict(PROOF))
        task.note("complete", "curator-candidates", "verified live")
        self.assertEqual(task.state, "complete")

    def test_folded_job_verify_evidence_recorded_on_task_816(self):
        task = make_task()
        self.tasks.save(task)
        job = job_record(
            make_spec("1" * 40, task_id=task.task_id, branch="cos/job813"))
        job.state = "folded"
        job.reports = [{
            "outcome": "folded", "verdict": "PASS", "test_count": 9,
            "head_sha": "b" * 40, "finished_at": FRESH,
            "health": {"ok": True, "url": "http://127.0.0.1:8765/health"},
            "tiered_verify": {"outcome": "passed"},
        }]
        self.jobs.save(job)
        report = reconcile_candidates(self.tasks, self.jobs)
        task = self.tasks.load(task.task_id)
        self.assertEqual(task.state, "complete")
        self.assertEqual(report["cleared"], 1)
        self.assertEqual(len(task.evidence), 1)
        self.assertEqual(task.evidence[0]["kind"], "fold-verify-816")
        self.assertEqual(task.evidence[0]["test_count"], 9)

    def test_manager_report_without_verdict_is_not_evidence(self):
        task = make_task()
        ok, reason, attach = ensure_completion_evidence(
            task, report={"outcome": "folded", "head_sha": "c" * 40,
                          "finished_at": FRESH, "summary": "fast-forwarded"})
        self.assertFalse(ok)
        self.assertIsNone(attach)
        self.assertIn("813/816", reason)

    def test_duplicate_of_ev0_original_not_cancelled(self):
        self.tasks.save(make_task("t-813813813813", title="Job 813: proof-close"))
        self.tasks.save(make_task("t-813813813814", title="Job 813: proof-close again"))
        reconcile_candidates(
            self.tasks, self.jobs,
            commit_log=[("a" * 40, "job 813: proof-close landed")],
        )
        self.assertEqual(self.tasks.load("t-813813813814").state, "approved")

    def test_cancelled_terminal_for_automation_curator_reopen_logged(self):
        task = make_task(state="cancelled", history=[
            {"state": "cancelled", "at": OLD, "actor": "owner",
             "detail": "cancelled by owner"}])
        self.tasks.save(task)
        with self.assertRaises(TaskStateError):
            task.note("approved", "melisa", "re-approved on this host")
        # Preset-state bypass is caught at save against the disk record.
        task.state = "approved"
        with self.assertRaises(TaskStateError):
            self.tasks.save(task)
        task = self.tasks.load(task.task_id)
        task.note("approved", "curator", "Curator reopen: Vincent directed retry")
        self.tasks.save(task)
        self.assertEqual(self.tasks.load(task.task_id).state, "approved")

    def test_sync_merge_holds_ev0_complete_adopts_proven(self):
        local = make_task(updated_at=OLD)
        remote = copy.deepcopy(local)
        remote.state = "complete"
        remote.updated_at = NOW
        remote.history = [{"state": "complete", "at": NOW,
                           "actor": "curator-candidates", "detail": "folded"}]
        decision = merge_task(local, remote, host="surface")
        self.assertIsNone(decision.record)
        self.assertEqual(decision.action, "held")
        self.assertIn("813/816", decision.reason)
        remote.evidence = [dict(PROOF)]
        decision = merge_task(local, remote, host="surface")
        self.assertIsNotNone(decision.record)
        self.assertEqual(decision.record.state, "complete")


if __name__ == "__main__":
    unittest.main()
