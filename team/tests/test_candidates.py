"""Job 206: stale approved candidates are reconciled with evidence.

The four ghost tasks from the report (193/194 committed, 190 a duplicate, 199
committed) had no local job record and no surviving branch, so the old fold
checks could not see them. These tests prove each evidence path, the duplicate
rule, and that a candidate with no evidence is left approved and reported -- not
silently cleared and not loop-offered as if resolved.
"""

import tempfile
from pathlib import Path
import unittest

from curator.tasks import Task, TaskStore
from curator_team import candidates
from curator_team.candidates import (
    candidate_key,
    commit_citations,
    reconcile_candidates,
    subject_cites,
)
from curator_team.store import JobStore
from team_support import REPOSITORY, job_record, make_spec

BASE_SHA = "1" * 40
COMMIT_193 = "a" * 40
COMMIT_199 = "b" * 40


def make_task(task_id, *, title, branch="cos/job", state="approved", plan=None):
    return Task(
        task_id=task_id,
        project_id="cos",
        title=title,
        goal=f"Build {title}",
        repository=REPOSITORY,
        branch=branch,
        allowed_paths=["src/"],
        allowed_tools=[],
        state=state,
        plan=list(plan or ["inspect", "implement", "verify"]),
        # 813/816: reconciliation completes only with qualifying
        # evidence recorded; ev0 refusal is covered in
        # tests/test_job816_evidence_gate.py.
        evidence=[{
            "kind": "fold-verify-816", "verdict": "PASS",
            "probe": "focused tests passed", "test_count": 3,
            "live_retest": "verified",
            "at": "2026-12-16T18:40:00+00:00",
            "source": "probe + live retest",
        }],
    )


class CandidateReconcileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.tasks = TaskStore(self.base / "tasks")
        self.jobs = JobStore(self.base / "jobs")
        self.audits = []

    def tearDown(self):
        self._tmp.cleanup()

    def audit(self, event, **detail):
        self.audits.append({"event": event, **detail})

    def save_task(self, task):
        self.tasks.save(task)
        return task

    def task(self, task_id):
        return self.tasks.load(task_id)

    # -- the committed ghost ------------------------------------------------

    def test_a_commit_that_cites_the_task_completes_it_with_the_sha(self):
        self.save_task(make_task("t-193193193193", title="Job 193: verify with a runner"))

        report = reconcile_candidates(
            self.tasks,
            self.jobs,
            commit_log=[f"{COMMIT_193}\tjob 193: verify with a runner the host actually has"],
            audit=self.audit,
        )

        task = self.task("t-193193193193")
        self.assertEqual(task.state, "complete")
        self.assertIn(COMMIT_193[:12], task.history[-1]["detail"])
        self.assertEqual(report["cleared"], 1)
        self.assertEqual(report["resolved"][0]["commit"], COMMIT_193)
        self.assertTrue(report["evidence"]["t-193193193193"])
        self.assertTrue(any(item["event"] == "candidate_reconciled" for item in self.audits))

    def test_a_commit_that_cites_the_task_title_completes_it(self):
        self.save_task(make_task("t-194194194194", title="Job 194: report the Surface power truth"))

        reconcile_candidates(
            self.tasks,
            self.jobs,
            commit_log=[(COMMIT_199, "job 194: report the Surface's power truth instead of reading a dead team")],
        )

        self.assertEqual(self.task("t-194194194194").state, "complete")

    def test_a_commit_with_no_citation_leaves_the_candidate_approved(self):
        self.save_task(make_task("t-193193193193", title="Job 193: verify with a runner"))

        report = reconcile_candidates(
            self.tasks,
            self.jobs,
            commit_log=[(COMMIT_199, "job 300: unrelated work on another task")],
        )

        self.assertEqual(self.task("t-193193193193").state, "approved")
        self.assertEqual(len(report["offered"]), 1)
        self.assertEqual(report["cleared"], 0)

    # -- the duplicate ------------------------------------------------------

    def test_a_duplicate_of_a_landed_candidate_is_cancelled_naming_the_original(self):
        self.save_task(make_task("t-190190190190", title="Job 190: tidy the desktop", branch="cos/tidy"))
        self.save_task(
            make_task("t-190190190191", title="Job 190 duplicate: tidy the desktop", branch="cos/tidy")
        )

        report = reconcile_candidates(
            self.tasks,
            self.jobs,
            commit_log=[(COMMIT_193, "job 190: a standing desktop tidy duty on the manager cycle")],
        )

        original = self.task("t-190190190190")
        duplicate = self.task("t-190190190191")
        self.assertEqual(original.state, "complete")
        self.assertEqual(duplicate.state, "cancelled")
        self.assertIn("duplicates", duplicate.history[-1]["detail"])
        self.assertIn("t-190190190190", duplicate.history[-1]["detail"])
        self.assertEqual(report["duplicates"][0]["duplicate_of"], "t-190190190190")
        self.assertEqual(report["cleared"], 2)

    def test_two_approved_candidates_with_no_evidence_are_reported_not_cancelled(self):
        self.save_task(make_task("t-190190190190", title="Job 190: tidy the desktop", branch="cos/tidy"))
        self.save_task(make_task("t-190190190191", title="Job 190: tidy the desktop again", branch="cos/tidy"))

        report = reconcile_candidates(self.tasks, self.jobs, commit_log=[])

        self.assertEqual(self.task("t-190190190190").state, "approved")
        self.assertEqual(self.task("t-190190190191").state, "approved")
        self.assertEqual(report["cleared"], 0)
        self.assertTrue(report["unpaired_duplicates"])
        self.assertEqual(len(report["offered"]), 2)

    # -- records and branches ----------------------------------------------

    def test_a_folded_job_record_completes_the_task(self):
        self.save_task(make_task("t-199199199199", title="Job 199: one launch claim per task"))
        job = job_record(make_spec(BASE_SHA, job_id="j-199199199199", task_id="t-199199199199"))
        job.state = "folded"
        job.reports.append({"folded": True, "head_sha": COMMIT_199})
        self.jobs.save(job)

        report = reconcile_candidates(self.tasks, self.jobs)

        self.assertEqual(self.task("t-199199199199").state, "complete")
        self.assertIn("j-199199199199", report["resolved"][0]["reason"])

    def test_a_merged_branch_completes_the_task(self):
        self.save_task(make_task("t-199199199199", title="Job 199: one launch claim", branch="cos/claim"))

        report = reconcile_candidates(
            self.tasks,
            self.jobs,
            branch_merged=lambda task: COMMIT_199 if task.branch == "cos/claim" else "",
        )

        self.assertEqual(self.task("t-199199199199").state, "complete")
        self.assertIn("merged", report["resolved"][0]["reason"])

    def test_a_live_attempt_blocks_the_merged_branch_proof(self):
        # Job 468: the 466 shape. A dispatched attempt that names the task is
        # work in flight, so a merged-branch answer must not complete it.
        self.save_task(make_task("t-199199199199", title="Job 199: one launch claim", branch="cos/claim"))
        job = job_record(
            make_spec(BASE_SHA, job_id="j-199199199199", task_id="t-199199199199", branch="cos/claim")
        )
        job.move("dispatched", "melisa", "test fixture")
        self.jobs.save(job)

        report = reconcile_candidates(
            self.tasks,
            self.jobs,
            branch_merged=lambda task: COMMIT_199,
        )

        self.assertEqual(self.task("t-199199199199").state, "approved")
        self.assertEqual(report["resolved"], [])
        self.assertEqual(len(report["offered"]), 1)
        self.assertIn("j-199199199199", report["offered"][0]["reason"])
        self.assertIn("job 468", report["offered"][0]["reason"])

    def test_a_folded_attempt_is_not_a_live_attempt(self):
        self.save_task(make_task("t-199199199199", title="Job 199: one launch claim", branch="cos/claim"))
        job = job_record(
            make_spec(BASE_SHA, job_id="j-199199199199", task_id="t-199199199199", branch="cos/claim")
        )
        job.move("dispatched", "melisa", "test fixture")
        job.move("reported", "dan", "test fixture")
        job.move("folded", "curator-manager", "fast-forwarded cos/batch")
        self.jobs.save(job)

        report = reconcile_candidates(
            self.tasks,
            self.jobs,
            branch_merged=lambda task: COMMIT_199,
        )

        self.assertEqual(self.task("t-199199199199").state, "complete")
        self.assertIn("folded", report["resolved"][0]["reason"])

    # -- dry run and parsing ------------------------------------------------

    def test_a_dry_run_reports_the_fix_and_writes_nothing(self):
        self.save_task(make_task("t-193193193193", title="Job 193: verify with a runner"))

        report = reconcile_candidates(
            self.tasks,
            self.jobs,
            commit_log=[(COMMIT_193, "job 193: verify with a runner")],
            dry_run=True,
        )

        self.assertEqual(self.task("t-193193193193").state, "approved")
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["cleared"], 1)

    def test_the_citation_parsers_read_only_real_commits(self):
        self.assertEqual(
            commit_citations([f"{COMMIT_193}\tjob 193: x", "nonsense", {"sha": COMMIT_199, "subject": "job 199: y"}]),
            [
                {"sha": COMMIT_193, "subject": "job 193: x"},
                {"sha": COMMIT_199, "subject": "job 199: y"},
            ],
        )
        task = make_task("t-193193193193", title="Job 193: verify with a runner")
        self.assertIn("job 193", subject_cites("job 193: verify with a runner", task))
        self.assertEqual(subject_cites("job 300: something else", task), "")
        self.assertEqual(candidate_key(task), "branch:cos/job")


class CandidateModuleTests(unittest.TestCase):
    def test_the_actor_is_named_on_the_history_entry(self):
        self.assertEqual(candidates.CANDIDATE_ACTOR, "curator-candidates")

    def test_a_citation_needs_a_real_sha(self):
        self.assertEqual(commit_citations(["abc\tjob 1: too short"]), [])


if __name__ == "__main__":
    unittest.main()
