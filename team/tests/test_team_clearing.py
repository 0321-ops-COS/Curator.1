"""Clearing old work: stale tasks, mislabelled records and leftover worktrees.

Job 167. Every fixture here is local and offline: a throwaway Git repository for
the worktree removal, and a scripted tmux for the live-state checks. The suite
proves the three mechanisms, not just that a function returns a string.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from curator.tasks import Task, TaskStore
from curator_team.clearing import (
    LiveEvidence,
    clear_old_jobs,
    free_folded_worktree,
    live_evidence,
    record_fix,
    records_naming_task,
    task_branch_folded,
    task_branch_merged,
    task_label_audit,
    task_resolution,
    tmux_server_hits,
    worktree_activity,
)
from curator_team.manager import CommandResult
from curator_team.store import JobStore
from team_support import REPOSITORY, git as support_git, job_record, make_repo, make_spec, team_settings

JOB_ID = "j-0123456789ab"
OTHER_JOB_ID = "j-bbbbbbbbbbbb"
TASK_ID = "t-0123456789ab"


class RealRunner:
    """Runs the argv for real, so a worktree removal is actually a removal."""

    def __init__(self):
        self.calls = []

    def run(self, argv, *, cwd=None, timeout=120, env=None):
        argv = [str(item) for item in argv]
        self.calls.append(argv)
        done = subprocess.run(
            argv,
            cwd=str(cwd) if cwd is not None else None,
            timeout=timeout,
            text=True,
            capture_output=True,
            check=False,
        )
        return CommandResult(
            ok=done.returncode == 0,
            code=done.returncode,
            stdout=done.stdout or "",
            stderr=done.stderr or "",
        )


class ScriptedRunner(RealRunner):
    """Real git, scripted tmux: a live pane in a directory, or a live session."""

    def __init__(self, *, panes=(), alive=()):
        super().__init__()
        self.panes = tuple(panes)
        self.alive = frozenset(alive)

    def run(self, argv, *, cwd=None, timeout=120, env=None):
        argv = [str(item) for item in argv]
        if argv and argv[0] == "tmux":
            self.calls.append(argv)
            if "list-panes" in argv:
                return CommandResult(True, 0, "\n".join(self.panes), "")
            if "has-session" in argv:
                target = argv[argv.index("-t") + 1] if "-t" in argv else ""
                return CommandResult(target.removeprefix("fb-") in self.alive, 0, "", "")
            return CommandResult(True, 0, "", "")
        return super().run(argv, cwd=cwd, timeout=timeout, env=env)


def approved_task(*, task_id=TASK_ID, state="approved") -> Task:
    task = Task(
        task_id=task_id,
        project_id="cos",
        title="Clear the old jobs",
        goal="Make clearing actually work.",
        repository=REPOSITORY,
        branch="cos/clear-old-jobs",
        allowed_paths=["src/"],
        allowed_tools=["project-info"],
        state=state,
        evidence=[{"kind": "fold-verify-816", "verdict": "PASS",
                   "probe": "focused tests passed", "test_count": 3,
                   "live_retest": "verified",
                   "at": "2026-12-16T18:40:00+00:00",
                   "source": "probe + live retest"}],  # 813/816 gate
    )
    task.approver = "owner"
    task.approval_note = "Approved."
    task.approved_at = "2026-01-05T09:00:00+00:00"
    return task


def folded_job(sha, *, job_id=JOB_ID, task_id=TASK_ID, worktree=""):
    job = job_record(make_spec(sha, job_id=job_id, task_id=task_id))
    job.move("dispatched", "melisa", "test fixture")
    job.move("reported", "dan", "test fixture")
    job.move("folded", "curator-manager", "fast-forwarded cos/batch")
    job.worktree = worktree
    return job


def blocked_job(sha, *, job_id=JOB_ID, task_id=TASK_ID):
    job = job_record(make_spec(sha, job_id=job_id, task_id=task_id))
    job.move("dispatched", "melisa", "test fixture")
    job.move("blocked", "dan", "the non-interactive probe failed")
    return job


def failed_job(sha, *, job_id=JOB_ID, task_id=TASK_ID):
    """Job 149's artifact: ``failed`` written while Dan's session is building."""
    job = job_record(make_spec(sha, job_id=job_id, task_id=task_id))
    job.move("dispatched", "melisa", "test fixture")
    job.move(
        "failed",
        "dan",
        "Freebuff has no non-interactive mode, so nothing was launched.",
    )
    return job


def cancelled_job(sha, *, job_id=JOB_ID, task_id=TASK_ID):
    """Job 164's shape: the record reads cancelled while Dan verifiably builds."""
    job = job_record(make_spec(sha, job_id=job_id, task_id=task_id))
    job.move("dispatched", "melisa", "test fixture")
    job.move("cancelled", "curator-clear", "the record read cancelled while Dan built")
    return job


class TaskResolutionTests(unittest.TestCase):
    """A task is resolved from its records, and pending work is never rounded up."""

    def test_a_folded_job_completes_its_task(self):
        task = approved_task()
        resolution = task_resolution(task, [folded_job("1" * 40)])
        self.assertEqual(resolution.state, "complete")
        self.assertIn(JOB_ID, resolution.reason)

    def test_a_reviewed_accepted_job_also_completes_its_task(self):
        # The 29 stale Dec 3-7 tasks read "already dispatched as j-… (accepted)".
        job = job_record(make_spec("1" * 40, job_id=JOB_ID))
        job.move("dispatched", "melisa", "")
        job.move("reported", "dan", "")
        job.move("accepted", "curator", "review recorded")
        resolution = task_resolution(approved_task(), [job])
        self.assertEqual(resolution.state, "complete")

    def test_an_abandoned_task_is_cancelled_with_a_plain_reason(self):
        job = job_record(make_spec("1" * 40, job_id=JOB_ID))
        job.move("cancelled", "curator", "cancelled by Curator")
        resolution = task_resolution(approved_task(), [job])
        self.assertEqual(resolution.state, "cancelled")
        self.assertIn("abandoned", resolution.reason)

    def test_a_task_still_building_is_left_approved(self):
        job = job_record(make_spec("1" * 40, job_id=JOB_ID))
        job.move("dispatched", "melisa", "")
        self.assertIsNone(task_resolution(approved_task(), [job]))

    def test_a_task_whose_only_record_is_blocked_is_left_approved(self):
        self.assertIsNone(task_resolution(approved_task(), [blocked_job("1" * 40)]))

    def test_a_task_with_no_job_is_left_approved(self):
        self.assertIsNone(task_resolution(approved_task(), []))

    def test_a_folded_attempt_does_not_complete_a_task_with_pending_work(self):
        # An earlier attempt landed, but a later retry is still building: the
        # task is not done, and clearing must not round it up.
        pending = job_record(make_spec("1" * 40, job_id=OTHER_JOB_ID))
        pending.move("dispatched", "melisa", "")
        self.assertIsNone(task_resolution(approved_task(), [folded_job("1" * 40), pending]))

    def test_a_folded_attempt_completes_a_task_whose_other_attempts_are_closed(self):
        closed = job_record(make_spec("1" * 40, job_id=OTHER_JOB_ID))
        closed.move("cancelled", "curator", "cancelled by Curator")
        resolution = task_resolution(approved_task(), [folded_job("1" * 40), closed])
        self.assertEqual(resolution.state, "complete")
        self.assertIn(JOB_ID, resolution.reason)

    def test_a_curation_task_is_never_resolved_by_a_job(self):
        task = approved_task()
        task.kind = "curation"
        self.assertIsNone(task_resolution(task, [folded_job("1" * 40)]))

    # -- Job 200: live evidence wins over an abandoned-looking record ---------

    def test_live_evidence_keeps_an_abandoned_task_pending(self):
        resolution = task_resolution(
            approved_task(),
            [cancelled_job("1" * 40)],
            live=True,
            live_detail=f"tmux session fb-{JOB_ID} is alive at 2026-12-10T23:00:00+00:00",
        )
        self.assertIsNone(resolution)

    def test_without_live_evidence_the_same_task_is_still_cancelled(self):
        resolution = task_resolution(approved_task(), [cancelled_job("1" * 40)])
        self.assertEqual(resolution.state, "cancelled")


class TaskLabelAuditTests(unittest.TestCase):
    """Job 151: the audit checks every task, both directions, and corrects what is proved."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.tasks = TaskStore(self.base / "curator" / "tasks")

    def tearDown(self):
        self._tmp.cleanup()

    def building_job(self, *, job_id=JOB_ID, task_id=TASK_ID):
        job = job_record(make_spec("1" * 40, job_id=job_id, task_id=task_id))
        job.move("dispatched", "melisa", "")
        return job

    def test_a_folded_task_left_approved_is_labelled_complete(self):
        self.tasks.save(approved_task())

        report = task_label_audit(self.tasks, [folded_job("1" * 40)], apply=True)

        self.assertEqual([entry["direction"] for entry in report["corrected"]], ["done_unlabeled"])
        self.assertEqual(self.tasks.load(TASK_ID).state, "complete")
        self.assertTrue(report["zero_mismatches"])
        self.assertEqual(report["counts"]["complete"], 1)

    def test_a_pending_task_stays_approved_and_is_never_flipped(self):
        self.tasks.save(approved_task())

        report = task_label_audit(self.tasks, [self.building_job()], apply=True)

        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")
        self.assertEqual(report["corrected"], [])
        self.assertEqual(report["pending"], [TASK_ID])
        self.assertTrue(report["zero_mismatches"])

    def test_a_pending_task_wrongly_marked_complete_is_restored(self):
        self.tasks.save(approved_task(state="complete"))

        report = task_label_audit(self.tasks, [self.building_job()], apply=True)

        self.assertEqual(
            [(entry["direction"], entry["state"]) for entry in report["mismatches"]],
            [("pending_complete", "approved")],
        )
        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")
        self.assertTrue(report["zero_mismatches"])

    def test_a_complete_task_with_no_pending_job_is_left_alone(self):
        # TaskQueue.run completes read-only work without a job record: no evidence
        # of pending work, so the audit must not invent any.
        self.tasks.save(approved_task(state="complete"))

        report = task_label_audit(self.tasks, [], apply=True)

        self.assertEqual(report["mismatches"], [])
        self.assertEqual(self.tasks.load(TASK_ID).state, "complete")
        self.assertTrue(report["zero_mismatches"])

    def test_a_curation_task_is_not_a_build_label(self):
        task = approved_task(state="complete")
        task.kind = "curation"
        self.tasks.save(task)

        report = task_label_audit(self.tasks, [folded_job("1" * 40)], apply=True)

        self.assertEqual(report["checked"], 0)
        self.assertEqual(report["curation"], [TASK_ID])
        self.assertEqual(self.tasks.load(TASK_ID).state, "complete")

    def test_the_audit_reports_without_writing_unless_applied(self):
        self.tasks.save(approved_task())

        report = task_label_audit(self.tasks, [folded_job("1" * 40)], apply=False)

        self.assertEqual(len(report["mismatches"]), 1)
        self.assertEqual(report["corrected"], [])
        self.assertFalse(report["zero_mismatches"])
        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")

    def test_the_audit_corrects_both_directions_in_one_pass(self):
        self.tasks.save(approved_task(task_id=TASK_ID))
        other_task_id = OTHER_JOB_ID.replace("j-", "t-")
        wrong = approved_task(task_id=other_task_id, state="complete")
        wrong.branch = "cos/other-build"
        self.tasks.save(wrong)

        report = task_label_audit(
            self.tasks,
            [folded_job("1" * 40, task_id=TASK_ID), self.building_job(task_id=other_task_id)],
            apply=True,
        )

        self.assertEqual(
            sorted(entry["direction"] for entry in report["corrected"]),
            ["done_unlabeled", "pending_complete"],
        )
        self.assertEqual(self.tasks.load(TASK_ID).state, "complete")
        self.assertEqual(self.tasks.load(other_task_id).state, "approved")
        self.assertTrue(report["zero_mismatches"])
        self.assertEqual(report["counts"]["mismatches"], 2)


class RecordFixTests(unittest.TestCase):
    """A mislabelled record is read against the live state, never guessed."""

    def test_a_folded_report_on_the_same_record_wins(self):
        job = blocked_job("1" * 40)
        job.reports = [{"outcome": "folded", "folded": True}]
        fix = record_fix(job)
        self.assertEqual(fix.state, "folded")

    def test_a_folded_sibling_attempt_folds_the_stale_record(self):
        stale = blocked_job("1" * 40, job_id=OTHER_JOB_ID)
        landed = folded_job("1" * 40, job_id=JOB_ID)
        fix = record_fix(stale, siblings=[stale, landed])
        self.assertEqual(fix.state, "folded")
        self.assertIn(JOB_ID, fix.reason)

    def test_the_batch_head_is_enough_proof(self):
        fix = record_fix(blocked_job("1" * 40), on_batch=True)
        self.assertEqual(fix.state, "folded")

    def test_a_live_session_makes_the_record_running(self):
        fix = record_fix(blocked_job("1" * 40), live=True)
        self.assertEqual(fix.state, "running")
        self.assertIn("running", fix.reason)

    def test_a_blocked_record_with_no_evidence_is_left_alone(self):
        self.assertIsNone(record_fix(blocked_job("1" * 40)))

    def test_a_running_record_is_not_relabelled(self):
        job = job_record(make_spec("1" * 40, job_id=JOB_ID))
        job.move("dispatched", "melisa", "")
        self.assertIsNone(record_fix(job, live=True))


class FreeWorktreeTests(unittest.TestCase):
    """The removal is real, and every refusal leaves the directory in place."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.repo, self.sha = make_repo(self.base)
        self.settings = team_settings(self.base, self.repo)
        self.settings.worktree_root.mkdir(parents=True, exist_ok=True)
        self.worktree = self.settings.worktree_root / JOB_ID
        support_git(self.repo, "worktree", "add", "--detach", str(self.worktree), self.sha)
        self.sockets = self.base / "sockets"
        self.sockets.mkdir()
        (self.sockets / "cos-test").write_text("", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def listed(self) -> str:
        return support_git(self.repo, "worktree", "list").stdout

    def test_a_folded_jobs_worktree_is_actually_removed(self):
        outcome = free_folded_worktree(
            self.worktree, run=RealRunner(), root=self.repo, socket_dir=self.sockets
        )
        self.assertTrue(outcome.removed, outcome.reason)
        self.assertFalse(self.worktree.exists())
        self.assertNotIn(str(self.worktree), self.listed())

    def test_the_checkout_is_found_from_the_worktree_when_no_root_is_given(self):
        outcome = free_folded_worktree(
            self.worktree, run=RealRunner(), socket_dir=self.sockets
        )
        self.assertTrue(outcome.removed, outcome.reason)
        self.assertFalse(self.worktree.exists())

    @unittest.skipIf(
        os.name != "posix",
        "a live tmux pane is found by listing Unix tmux sockets; Windows has "
        "no tmux (the Surface drives panes through the ConPTY lane) and cannot "
        "create the socket this fixture needs, so this guard is asserted on "
        "the Mac/Linux gate",
    )
    def test_a_worktree_a_live_tmux_server_sits_in_is_never_removed(self):
        runner = ScriptedRunner(panes=[f"cos-test {self.worktree}"])
        outcome = free_folded_worktree(
            self.worktree, run=runner, root=self.repo, socket_dir=self.sockets
        )
        self.assertFalse(outcome.removed)
        self.assertTrue(self.worktree.exists())
        self.assertIn("tmux server", outcome.reason)
        self.assertIn(str(self.worktree), self.listed())

    def test_a_worktree_a_live_job_holds_is_never_removed(self):
        outcome = free_folded_worktree(
            self.worktree, run=RealRunner(), root=self.repo, holder=JOB_ID
        )
        self.assertFalse(outcome.removed)
        self.assertTrue(self.worktree.exists())
        self.assertIn(JOB_ID, outcome.reason)

    def test_the_batch_worktree_is_never_removed(self):
        outcome = free_folded_worktree(
            self.worktree, run=RealRunner(), root=self.repo, batch_worktree=self.worktree
        )
        self.assertFalse(outcome.removed)
        self.assertTrue(self.worktree.exists())
        self.assertIn("batch", outcome.reason)

    def test_a_dry_run_removes_nothing(self):
        outcome = free_folded_worktree(
            self.worktree, run=RealRunner(), root=self.repo, dry_run=True
        )
        self.assertFalse(outcome.removed)
        self.assertTrue(self.worktree.exists())

    def test_an_already_gone_worktree_reads_free(self):
        support_git(self.repo, "worktree", "remove", "--force", str(self.worktree))
        outcome = free_folded_worktree(self.worktree, run=RealRunner(), root=self.repo)
        self.assertTrue(outcome.removed)
        self.assertIn("already gone", outcome.reason)

    def test_a_pane_outside_the_worktree_is_not_a_hit(self):
        runner = ScriptedRunner(panes=[f"other {self.base / 'elsewhere'}"])
        self.assertEqual(
            tmux_server_hits(self.worktree, run=runner, socket_dir=self.sockets), []
        )
        hits = tmux_server_hits(
            self.worktree,
            run=ScriptedRunner(panes=[f"cos-test {self.worktree / 'src'}"]),
            socket_dir=self.sockets,
        )
        self.assertEqual(hits, ["cos-test:cos-test"])


class ClearOldJobsTests(unittest.TestCase):
    """One pass: reconcile the records, resolve the tasks, free the worktrees."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.repo, self.sha = make_repo(self.base)
        self.settings = team_settings(self.base, self.repo)
        self.tasks = TaskStore(self.base / "curator" / "tasks")
        self.jobs = JobStore(self.settings.data_dir / "jobs")
        self.sockets = self.base / "sockets"
        self.sockets.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def worktree(self, job_id=JOB_ID) -> Path:
        path = self.settings.worktree_root / job_id
        self.settings.worktree_root.mkdir(parents=True, exist_ok=True)
        support_git(self.repo, "worktree", "add", "--detach", str(path), self.sha)
        return path

    def clear(self, **kwargs):
        options = dict(
            tasks=self.tasks,
            jobs=self.jobs,
            run=RealRunner(),
            worktree_root=self.settings.worktree_root,
            batch_worktree=self.repo,
            socket_dir=self.sockets,
        )
        options.update(kwargs)
        return clear_old_jobs(**options)

    # -- Job 148: stale approved tasks are reconciled, never rounded up ------

    def merged_branch(self, message: str) -> None:
        """A task branch with one commit of its own, folded behind the batch."""
        support_git(self.repo, "checkout", "-q", "-b", "cos/clear-old-jobs", self.sha)
        (self.repo / "src" / "app.py").write_text("print('clear')\n", encoding="utf-8")
        support_git(self.repo, "add", "-A")
        support_git(
            self.repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-q",
            "-m",
            message,
        )
        support_git(self.repo, "checkout", "-q", "-b", "cos/batch", "cos/clear-old-jobs")
        (self.repo / "README.md").write_text("# demo\n\nfolded\n", encoding="utf-8")
        support_git(self.repo, "add", "-A")
        support_git(
            self.repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-q",
            "-m",
            "fast-forward cos/batch past the task branch",
        )
        support_git(self.repo, "checkout", "-q", "main")

    def test_a_task_with_no_job_whose_branch_already_merged_is_reconciled(self):
        self.merged_branch(f"{TASK_ID}: clear the old jobs")
        self.tasks.save(approved_task())

        report = self.clear(batch_branch="cos/batch")

        self.assertEqual(
            [(entry["task_id"], entry["state"]) for entry in report["tasks_resolved"]],
            [(TASK_ID, "complete")],
        )
        self.assertIn("already merged into cos/batch", report["tasks_resolved"][0]["reason"])
        self.assertEqual(self.tasks.load(TASK_ID).state, "complete")

    def test_a_branch_that_only_sits_at_the_batch_head_is_not_reconciled(self):
        # Job 468: the 466 shape. The branch was created AT the batch head and
        # holds no commit of its own, so git's containment answer proves nothing.
        support_git(self.repo, "branch", "cos/clear-old-jobs", self.sha)
        support_git(self.repo, "branch", "cos/batch", self.sha)
        self.tasks.save(approved_task())

        report = self.clear(batch_branch="cos/batch")

        self.assertEqual(report["tasks_resolved"], [])
        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")

    def test_a_unique_commit_that_does_not_cite_the_task_is_not_reconciled(self):
        self.merged_branch("job 300: unrelated work on another task")
        self.tasks.save(approved_task())

        report = self.clear(batch_branch="cos/batch")

        self.assertEqual(report["tasks_resolved"], [])
        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")

    def test_a_merged_branch_does_not_complete_a_task_with_pending_work(self):
        self.merged_branch(f"{TASK_ID}: clear the old jobs")
        self.tasks.save(approved_task())
        self.jobs.save(blocked_job(self.sha))

        report = self.clear(batch_branch="cos/batch")

        self.assertEqual(report["tasks_resolved"], [])
        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")

    def test_a_task_named_only_in_a_report_is_reconciled(self):
        # Job 75's record carried the task id only in its report.
        self.tasks.save(approved_task())
        job = job_record(make_spec(self.sha, job_id=JOB_ID, task_id="t-cccccccccccc"))
        job.move("dispatched", "melisa", "test fixture")
        job.move("reported", "dan", "test fixture")
        job.move("accepted", "curator", "review recorded")
        job.reports = [{"outcome": "accepted", "task_id": TASK_ID}]
        self.jobs.save(job)

        report = self.clear()

        self.assertEqual(
            [(entry["task_id"], entry["state"]) for entry in report["tasks_resolved"]],
            [(TASK_ID, "complete")],
        )
        self.assertEqual(self.tasks.load(TASK_ID).state, "complete")

    def test_a_folded_job_completes_its_task_and_frees_its_worktree(self):
        worktree = self.worktree()
        self.tasks.save(approved_task())
        self.jobs.save(folded_job(self.sha, worktree=str(worktree)))

        report = self.clear()

        self.assertEqual(
            [(entry["task_id"], entry["state"]) for entry in report["tasks_resolved"]],
            [(TASK_ID, "complete")],
        )
        self.assertEqual(self.tasks.load(TASK_ID).state, "complete")
        self.assertTrue(report["worktrees_freed"])
        self.assertFalse(worktree.exists())
        self.assertEqual(report["mismatches"], 0)

    # -- Job 221: a fold in the batch reconciles a stale approved record -----

    def folded_with_head(self, head_sha="", *, job_id=JOB_ID, task_id=TASK_ID):
        job = folded_job(self.sha, job_id=job_id, task_id=task_id)
        job.reports = [
            {
                "outcome": "folded",
                "folded": True,
                "head_sha": head_sha or self.sha,
            }
        ]
        return job

    def open_strand(self, *, job_id=OTHER_JOB_ID):
        """A duplicate attempt that never built: dispatched, no session, no tree."""
        job = job_record(make_spec(self.sha, job_id=job_id, task_id=TASK_ID))
        job.move("dispatched", "melisa", "test fixture")
        return job

    def test_a_folded_head_in_the_batch_completes_a_task_with_an_open_strand(self):
        # 202/203's shape: the fold landed (a commit in the batch ancestry), but
        # a duplicate attempt still reads dispatched, so the task stayed
        # approved for ever. The record's fold is the evidence.
        task = approved_task()
        task.approval_digest = "d" * 64
        self.tasks.save(task)
        self.jobs.save(self.folded_with_head())
        self.jobs.save(self.open_strand())

        report = self.clear(batch_branch="main", session_probe=lambda job_id: False)

        self.assertEqual(
            [(entry["task_id"], entry["state"]) for entry in report["tasks_resolved"]],
            [(TASK_ID, "complete")],
        )
        self.assertIn(self.sha[:12], report["tasks_resolved"][0]["reason"])
        self.assertIn("no attempt is live", report["tasks_resolved"][0]["reason"])
        reloaded = self.tasks.load(TASK_ID)
        self.assertEqual(reloaded.state, "complete")
        self.assertEqual(reloaded.approval_digest, "d" * 64)
        # Nothing is deleted and the duplicate record is left exactly as it read.
        self.assertEqual(self.jobs.load(JOB_ID).state, "folded")
        self.assertEqual(self.jobs.load(OTHER_JOB_ID).state, "dispatched")

        # Job 221: the next pass is a no-op; terminal never regresses.
        again = self.clear(batch_branch="main", session_probe=lambda job_id: False)
        self.assertEqual(again["tasks_resolved"], [])
        self.assertEqual(self.tasks.load(TASK_ID).state, "complete")

    def test_a_live_strand_keeps_the_task_approved_beside_a_fold(self):
        self.tasks.save(approved_task())
        self.jobs.save(self.folded_with_head())
        self.jobs.save(self.open_strand())

        report = self.clear(
            batch_branch="main", session_probe=lambda job_id: job_id == OTHER_JOB_ID
        )

        self.assertEqual(report["tasks_resolved"], [])
        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")

    def test_a_fold_head_outside_the_batch_does_not_complete_the_task(self):
        self.tasks.save(approved_task())
        self.jobs.save(self.folded_with_head("f" * 40))
        self.jobs.save(self.open_strand())

        report = self.clear(batch_branch="main", session_probe=lambda job_id: False)

        self.assertEqual(report["tasks_resolved"], [])
        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")

    def test_pending_work_is_left_alone(self):
        self.tasks.save(approved_task())
        job = job_record(make_spec(self.sha, job_id=JOB_ID))
        job.move("dispatched", "melisa", "")
        self.jobs.save(job)

        report = self.clear()

        self.assertEqual(report["tasks_resolved"], [])
        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")

    def test_a_blocked_record_with_a_live_session_reads_running(self):
        # Job 128: the record says blocked while Dan builds in a live session.
        self.tasks.save(approved_task())
        job = blocked_job(self.sha)
        job.worktree = str(self.settings.worktree_root / JOB_ID)
        self.jobs.save(job)

        report = self.clear(session_probe=lambda job_id: job_id == JOB_ID)

        self.assertEqual([entry["state"] for entry in report["records_reconciled"]], ["running"])
        self.assertEqual(self.jobs.load(JOB_ID).state, "running")
        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")

    def test_live_evidence_beats_a_folded_sibling_attempt(self):
        # The sibling's fold is proof about another attempt; this one is in
        # flight, so it reads running rather than folded.
        self.tasks.save(approved_task())
        self.jobs.save(cancelled_job(self.sha, job_id=OTHER_JOB_ID))
        self.jobs.save(folded_job(self.sha, job_id=JOB_ID))

        report = self.clear(session_probe=lambda job_id: job_id == OTHER_JOB_ID)

        self.assertEqual(self.jobs.load(OTHER_JOB_ID).state, "running")
        self.assertEqual([entry["job_id"] for entry in report["live_kept"]], [OTHER_JOB_ID])
        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")

    def test_a_stale_blocked_record_folds_with_its_later_attempt(self):
        self.tasks.save(approved_task())
        self.jobs.save(blocked_job(self.sha, job_id=OTHER_JOB_ID))
        self.jobs.save(folded_job(self.sha, job_id=JOB_ID))

        report = self.clear(session_probe=lambda job_id: False)

        self.assertEqual([entry["state"] for entry in report["records_reconciled"]], ["folded"])
        self.assertEqual(self.jobs.load(OTHER_JOB_ID).state, "folded")
        self.assertEqual(self.tasks.load(TASK_ID).state, "complete")

    def test_a_blocked_record_with_nothing_behind_it_is_reported_not_relabelled(self):
        job = blocked_job(self.sha)
        self.jobs.save(job)

        report = self.clear(session_probe=lambda job_id: False)

        self.assertEqual(report["records_reconciled"], [])
        self.assertEqual(len(report["unresolved"]), 1)
        self.assertEqual(self.jobs.load(JOB_ID).state, "blocked")
        self.assertEqual(report["mismatches"], 1)
        # The report says what was looked for, so a human can adjudicate it.
        entry = report["unresolved"][0]
        self.assertEqual(entry["task_id"], TASK_ID)
        self.assertEqual(entry["head"], "")
        self.assertEqual(entry["siblings"], [])

    def test_a_live_sibling_does_not_relabel_this_record_running(self):
        # A retry is building; the old blocked attempt is still its own record.
        # Relabelling it running would freeze it there for ever.
        self.tasks.save(approved_task())
        self.jobs.save(blocked_job(self.sha, job_id=OTHER_JOB_ID))
        building = job_record(make_spec(self.sha, job_id=JOB_ID))
        building.move("dispatched", "melisa", "")
        building.move("running", "dan", "")
        self.jobs.save(building)

        report = self.clear(session_probe=lambda job_id: job_id == JOB_ID)

        self.assertEqual(report["records_reconciled"], [])
        self.assertEqual(self.jobs.load(OTHER_JOB_ID).state, "blocked")
        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")
        self.assertEqual([entry["job_id"] for entry in report["unresolved"]], [OTHER_JOB_ID])
        self.assertEqual(report["unresolved"][0]["live_sibling"], JOB_ID)
        self.assertIn(JOB_ID, report["unresolved"][0]["reason"])

    def test_a_dry_run_resolves_the_task_it_would_have_cleared(self):
        # The dry run must report what --apply would do, not what the unmodified
        # records read before the reconciliation pass.
        job = blocked_job(self.sha)
        job.reports = [{"outcome": "folded", "folded": True}]
        self.jobs.save(job)
        self.tasks.save(approved_task())

        report = self.clear(dry_run=True)

        self.assertEqual([entry["state"] for entry in report["records_reconciled"]], ["folded"])
        self.assertEqual([entry["state"] for entry in report["tasks_resolved"]], ["complete"])
        self.assertEqual(self.jobs.load(JOB_ID).state, "blocked")
        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")

    def test_a_folded_jobs_worktree_held_by_a_live_job_is_kept(self):
        worktree = self.worktree()
        self.jobs.save(folded_job(self.sha, worktree=str(worktree)))
        self.jobs.claim_slot(JOB_ID, worktree, pid=os.getpid())

        report = self.clear()

        self.assertEqual(report["worktrees_freed"], [])
        self.assertTrue(report["worktrees_kept"])
        self.assertTrue(worktree.exists())

    def test_the_clearing_pass_restores_a_pending_task_wrongly_marked_complete(self):
        self.tasks.save(approved_task(state="complete"))
        building = job_record(make_spec(self.sha, job_id=JOB_ID))
        building.move("dispatched", "melisa", "")
        self.jobs.save(building)

        report = self.clear()

        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")
        self.assertEqual(
            [entry["direction"] for entry in report["label_audit"]["corrected"]],
            ["pending_complete"],
        )
        self.assertEqual(report["label_mismatches"], 1)
        self.assertEqual(report["mismatches"], 0)

    def test_the_batch_worktree_is_never_freed(self):
        self.jobs.save(folded_job(self.sha, worktree=str(self.repo)))

        report = self.clear()

        self.assertEqual(report["worktrees_freed"], [])
        self.assertTrue(self.repo.exists())
        self.assertTrue(any("batch" in entry["reason"] for entry in report["worktrees_kept"]))

    def test_a_dry_run_writes_nothing_and_still_reports(self):
        worktree = self.worktree()
        self.tasks.save(approved_task())
        self.jobs.save(folded_job(self.sha, worktree=str(worktree)))

        report = self.clear(dry_run=True)

        self.assertTrue(report["dry_run"])
        self.assertTrue(report["tasks_resolved"])
        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")
        self.assertTrue(worktree.exists())

    # -- Job 200: clear must not cancel a live building task -----------------

    def test_a_failed_record_with_a_live_session_is_kept_running(self):
        # The 149 adapter artifact: the record reads failed about a minute after
        # launch while Dan is verifiably building (the 190/192 incident).
        self.tasks.save(approved_task())
        self.jobs.save(failed_job(self.sha))

        report = self.clear(session_probe=lambda job_id: job_id == JOB_ID)

        self.assertEqual(
            [(entry["job_id"], entry["state"]) for entry in report["records_reconciled"]],
            [(JOB_ID, "running")],
        )
        record = self.jobs.load(JOB_ID)
        self.assertEqual(record.state, "running")
        detail = record.history[-1]["detail"]
        self.assertIn("clear skipped", detail)
        self.assertIn(f"fb-{JOB_ID} is alive at", detail)
        # The evidence is quoted with its timestamp, not just a state tag.
        self.assertRegex(detail, r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
        self.assertEqual(record.history[-1]["actor"], "curator-clear")
        self.assertEqual(report["tasks_resolved"], [])
        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")
        self.assertEqual([entry["job_id"] for entry in report["live_kept"]], [JOB_ID])
        self.assertEqual(report["live_skips"], 1)

    def test_a_cancelled_record_with_a_live_session_is_restored_to_running(self):
        # Job 164 read cancelled while Dan built; the live session is the truth.
        self.tasks.save(approved_task())
        self.jobs.save(cancelled_job(self.sha))

        report = self.clear(session_probe=lambda job_id: job_id == JOB_ID)

        self.assertEqual(self.jobs.load(JOB_ID).state, "running")
        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")
        self.assertEqual(report["tasks_resolved"], [])
        self.assertTrue(report["live_kept"])

    def test_a_cancelled_record_with_no_live_evidence_still_clears(self):
        # Genuine stale still clears: the fix must not disable clearing.
        self.tasks.save(approved_task())
        self.jobs.save(cancelled_job(self.sha))

        report = self.clear(session_probe=lambda job_id: False)

        self.assertEqual(
            [(entry["task_id"], entry["state"]) for entry in report["tasks_resolved"]],
            [(TASK_ID, "cancelled")],
        )
        self.assertEqual(self.tasks.load(TASK_ID).state, "cancelled")
        self.assertEqual(self.jobs.load(JOB_ID).state, "cancelled")
        self.assertEqual(report["unresolved"], [])
        self.assertEqual(report["live_kept"], [])

    def test_recent_worktree_activity_is_enough_to_keep_a_building_task(self):
        # No session probe and no slot claim: a worktree Dan is writing is the
        # evidence (spec 1's "recent worktree activity").
        self.tasks.save(approved_task())
        self.jobs.save(failed_job(self.sha))
        worktree = self.settings.worktree_root / JOB_ID
        worktree.mkdir(parents=True)
        edited = worktree / "editing.py"
        edited.write_text("print('building')\n", encoding="utf-8")

        report = self.clear(session_probe=lambda job_id: False)

        record = self.jobs.load(JOB_ID)
        self.assertEqual(record.state, "running")
        detail = record.history[-1]["detail"]
        self.assertIn("was written at", detail)
        self.assertIn(str(worktree), detail)
        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")
        self.assertTrue(report["live_kept"])

    def test_a_live_slot_claim_alone_proves_the_job_is_building(self):
        self.tasks.save(approved_task())
        self.jobs.save(failed_job(self.sha))
        worktree = self.worktree()
        self.jobs.claim_slot(JOB_ID, worktree, pid=os.getpid())

        self.clear(session_probe=lambda job_id: False)

        record = self.jobs.load(JOB_ID)
        self.assertEqual(record.state, "running")
        self.assertIn("slot claim", record.history[-1]["detail"])
        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")

    def test_repeated_clear_cycles_never_cancel_a_live_building_task(self):
        # The clear cycle runs every couple of minutes; the ~1-minute mark is
        # where the incident happened, so repeat the pass and stay running.
        self.tasks.save(approved_task())
        self.jobs.save(failed_job(self.sha))

        for cycle in range(3):
            report = self.clear(session_probe=lambda job_id: job_id == JOB_ID)
            self.assertEqual(report["tasks_resolved"], [], f"cycle {cycle}")
            self.assertEqual(self.jobs.load(JOB_ID).state, "running", f"cycle {cycle}")

        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")

    def test_the_label_audit_skips_a_task_whose_job_is_live(self):
        self.tasks.save(approved_task())
        self.jobs.save(cancelled_job(self.sha))
        observed = "2026-12-10T23:00:00+00:00"
        evidence = LiveEvidence(
            JOB_ID, observed, (f"tmux session fb-{JOB_ID} is alive at {observed}",)
        )

        report = task_label_audit(
            self.tasks, self.jobs.all(), apply=True, live_probe=lambda records: evidence
        )

        self.assertEqual(self.tasks.load(TASK_ID).state, "approved")
        self.assertEqual([entry["task_id"] for entry in report["live_skips"]], [TASK_ID])
        self.assertEqual(report["corrected"], [])

    def test_worktree_activity_and_live_evidence_are_read_only(self):
        worktree = self.settings.worktree_root / JOB_ID
        worktree.mkdir(parents=True)
        (worktree / "note.txt").write_text("x\n", encoding="utf-8")
        self.assertTrue(worktree_activity(worktree))
        self.assertEqual(worktree_activity(self.settings.worktree_root / "missing"), "")
        job = failed_job(self.sha)
        self.jobs.save(job)
        evidence = live_evidence(job, jobs=self.jobs, alive=lambda job_id: False,
                                 worktree_root=self.settings.worktree_root)
        self.assertTrue(evidence.live)
        self.assertEqual(evidence.job_id, JOB_ID)
        self.assertEqual(self.jobs.load(JOB_ID).state, "failed")


class RecordsNamingTaskTests(unittest.TestCase):
    """Job 148: a task is linked by any field a record names it in."""

    def test_the_spec_task_id_is_found(self):
        job = job_record(make_spec("1" * 40, job_id=JOB_ID, task_id=TASK_ID))
        self.assertEqual(records_naming_task([job], TASK_ID), [job])

    def test_a_report_task_id_is_found(self):
        # Job 75's record carried the task id only in its report.
        job = job_record(make_spec("1" * 40, job_id=JOB_ID, task_id="t-cccccccccccc"))
        job.reports = [{"outcome": "accepted", "task_id": TASK_ID}]
        self.assertEqual(records_naming_task([job], TASK_ID), [job])

    def test_an_evidence_task_id_is_found(self):
        job = job_record(make_spec("1" * 40, job_id=JOB_ID, task_id="t-cccccccccccc"))
        job.evidence = [{"evidence": {"task_id": TASK_ID}}]
        self.assertEqual(records_naming_task([job], TASK_ID), [job])

    def test_a_record_that_never_names_the_task_is_not_returned(self):
        job = job_record(make_spec("1" * 40, job_id=JOB_ID, task_id="t-cccccccccccc"))
        job.reports = [{"outcome": "accepted"}]
        self.assertEqual(records_naming_task([job], TASK_ID), [])

    def test_an_empty_task_id_matches_nothing(self):
        job = job_record(make_spec("1" * 40, job_id=JOB_ID, task_id=TASK_ID))
        self.assertEqual(records_naming_task([job], ""), [])
        self.assertEqual(records_naming_task([job], "   "), [])


class ScriptedGit:
    """Answers the git probes a branch-proof check makes.

    ``messages`` is the branch tip commit's message (``git log -1``). Empty
    output is a tip that proves no work of its own.
    """

    def __init__(self, *, heads=None, merged=True, messages=None):
        self.heads = dict(heads or {})
        self.merged = merged
        self.messages = f"job work for {TASK_ID}" if messages is None else messages
        self.calls = []

    def run(self, argv, *, cwd=None, timeout=120, env=None):
        argv = [str(item) for item in argv]
        self.calls.append(argv)
        if argv[:2] == ["git", "rev-parse"]:
            ref = argv[-1].removesuffix("^{commit}")
            head = self.heads.get(ref, "")
            return CommandResult(bool(head), 0 if head else 128, head, "")
        if argv[:3] == ["git", "merge-base", "--is-ancestor"]:
            return CommandResult(self.merged, 0 if self.merged else 1, "", "")
        if argv[:2] == ["git", "log"]:
            head = argv[-1]
            body = f"{self.messages}\n" if head.lower() != self.heads.get("cos/batch", "").lower() and self.messages else ""
            return CommandResult(True, 0, body, "")
        return CommandResult(False, 1, "", f"unexpected command: {argv}")


class TaskBranchMergedTests(unittest.TestCase):
    """Job 148: the branch-merged check answers containment, and only that.

    Job 468: a skip decision may use containment alone; a completion may not,
    so it uses :func:`task_branch_folded` below.
    """

    def check(self, branch="cos/old", *, heads=None, merged=True, batch_sha=""):
        runner = ScriptedGit(heads=heads, merged=merged)
        head = task_branch_merged(
            branch,
            run=runner,
            batch_worktree=Path("/tmp/batch"),
            batch_branch="cos/batch",
            batch_sha=batch_sha,
        )
        return head, runner

    def test_a_merged_branch_returns_its_head(self):
        head, runner = self.check(
            heads={"cos/batch": "b" * 40, "cos/old": "a" * 40}
        )
        self.assertEqual(head, "a" * 40)
        self.assertIn(
            ["git", "merge-base", "--is-ancestor", "a" * 40, "b" * 40],
            runner.calls,
        )

    def test_a_branch_that_would_not_fast_forward_is_not_merged(self):
        head, _runner = self.check(
            heads={"cos/batch": "b" * 40, "cos/old": "a" * 40}, merged=False
        )
        self.assertEqual(head, "")

    def test_an_unknown_branch_is_not_merged(self):
        head, _runner = self.check(heads={"cos/batch": "b" * 40})
        self.assertEqual(head, "")

    def test_an_unknown_batch_head_means_nothing_is_assumed(self):
        head, _runner = self.check(heads={"cos/old": "a" * 40})
        self.assertEqual(head, "")

    def test_a_supplied_batch_head_is_reused(self):
        head, runner = self.check(
            heads={"cos/old": "a" * 40}, batch_sha="b" * 40
        )
        self.assertEqual(head, "a" * 40)
        self.assertNotIn(["git", "rev-parse", "--verify", "cos/batch^{commit}"], runner.calls)

    def test_a_task_without_a_branch_is_never_merged(self):
        head, runner = self.check("", heads={"cos/batch": "b" * 40})
        self.assertEqual(head, "")
        self.assertEqual(runner.calls, [])


class TaskBranchFoldedTests(unittest.TestCase):
    """Job 468: a completion needs a commit of the branch's own, cited.

    The 466 strand was completed on a branch created at the batch head: git's
    containment answer said "already merged" while no job had written a line.
    """

    def check(
        self,
        branch="cos/old",
        *,
        heads=None,
        merged=True,
        batch_sha="",
        cites=(),
        messages=None,
    ):
        runner = ScriptedGit(heads=heads, merged=merged, messages=messages)
        head = task_branch_folded(
            branch,
            run=runner,
            batch_worktree=Path("/tmp/batch"),
            batch_branch="cos/batch",
            batch_sha=batch_sha,
            cites=cites,
        )
        return head, runner

    def test_a_folded_branch_with_a_cited_tip_commit_is_merged(self):
        head, runner = self.check(
            heads={"cos/batch": "b" * 40, "cos/old": "a" * 40},
            cites=(TASK_ID,),
            messages=f"{TASK_ID}: clear the old jobs",
        )
        self.assertEqual(head, "a" * 40)
        self.assertIn(["git", "log", "-1", "--format=%B", "a" * 40], runner.calls)

    def test_a_branch_created_at_the_batch_head_is_not_merged(self):
        # The 466 shape: the branch points at the batch tip and holds no commit
        # of its own, so containment proves nothing about its work.
        head, runner = self.check(
            heads={"cos/batch": "b" * 40, "cos/old": "b" * 40},
            cites=(TASK_ID,),
        )
        self.assertEqual(head, "")
        self.assertNotIn(["git", "log", "-1", "--format=%B", "b" * 40], runner.calls)

    def test_a_tip_commit_that_does_not_cite_the_task_is_not_merged(self):
        head, _runner = self.check(
            heads={"cos/batch": "b" * 40, "cos/old": "a" * 40},
            cites=(TASK_ID,),
            messages="job 300: unrelated work on another task",
        )
        self.assertEqual(head, "")

    def test_a_branch_that_is_not_contained_is_not_merged(self):
        head, _runner = self.check(
            heads={"cos/batch": "b" * 40, "cos/old": "a" * 40}, merged=False
        )
        self.assertEqual(head, "")

    def test_an_unknown_branch_is_not_merged(self):
        head, _runner = self.check(heads={"cos/batch": "b" * 40})
        self.assertEqual(head, "")

    def test_a_task_without_a_branch_is_never_merged(self):
        head, runner = self.check("", heads={"cos/batch": "b" * 40})
        self.assertEqual(head, "")
        self.assertEqual(runner.calls, [])


if __name__ == "__main__":
    unittest.main()
