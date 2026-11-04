"""`/plansheet` drafts a build sheet on the card: read-only, retried and paged."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot  # noqa: E402
import planner  # noqa: E402
import projects  # noqa: E402
import roadmap  # noqa: E402
import sheet_card  # noqa: E402
from manager import PlanResult, SheetLimits, build_sheet_messages  # noqa: E402

GOOD_SHEET = """## Job 1
kind: task
project: hustler
Count the waiting jobs on the board.
Files: ios-app/RootView.swift.
Acceptance: the board shows "queue: 0 waiting".
Out of scope: the prompt text.

## Job 2
kind: dan
project: hustler
Document the count in the README.
Acceptance: the README names the count.
"""


def sheet_of(count: int) -> str:
    return "\n\n".join(
        f"## Job {number}\nkind: {'dan' if number % 2 else 'task'}\n"
        f"Job {number} does its own small change.\n"
        f"Acceptance: job {number} is visible."
        for number in range(1, count + 1))


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.edited: str | None = None
        self.modals: list[object] = []
        self.deferred = False

    def is_done(self) -> bool:
        return self.deferred

    async def defer(self, **_kwargs: object) -> None:
        self.deferred = True

    async def send_message(self, content: str, **_kwargs: object) -> None:
        self.sent.append(content)

    async def edit_message(self, content: str | None = None, **_kwargs: object) -> None:
        self.edited = content

    async def send_modal(self, modal: object) -> None:
        self.modals.append(modal)


class FakeFollowup:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def send(self, content: str | None = None, **kwargs: object) -> None:
        self.calls.append({"content": content, **kwargs})
        attachment = kwargs.get("file")
        if hasattr(attachment, "close"):
            attachment.close()  # type: ignore[union-attr]

    @property
    def last(self) -> str:
        return str(self.calls[-1]["content"])


class FakeInteraction:
    def __init__(self, user_id: int = 42) -> None:
        self.user = SimpleNamespace(id=user_id)
        self.response = FakeResponse()
        self.followup = FakeFollowup()
        self.channel_id = 1
        self.data: dict[str, list[str]] = {"values": ["0"]}


class FakeChannel:
    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []
        self.fetch_message = mock.AsyncMock(
            return_value=SimpleNamespace(edit=mock.AsyncMock()))

    async def send(self, content: str | None = None, **kwargs: object):
        self.sent.append({"content": content, **kwargs})
        attachment = kwargs.get("file")
        if hasattr(attachment, "close"):
            attachment.close()  # type: ignore[union-attr]
        return SimpleNamespace(id=555)

    @property
    def body(self) -> str:
        return str(self.sent[0]["content"])


class FakeManager:
    enabled = True

    def __init__(self, *replies: PlanResult) -> None:
        self.replies = list(replies) or [PlanResult(text=GOOD_SHEET)]
        self.calls: list[dict[str, object]] = []

    async def plan_sheet(self, inputs: planner.PlanInputs, limits: SheetLimits, *,
                         retry_error: str = "") -> PlanResult:
        self.calls.append({"inputs": inputs, "limits": limits, "retry_error": retry_error})
        return self.replies[min(len(self.calls) - 1, len(self.replies) - 1)]


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.log_dir = self.root / "logs"
        self.log_dir.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.channel = FakeChannel()

    def registry(self) -> projects.Registry:
        return projects.Registry([
            projects.synthesize(
                repo_dir=self.repo, authorized_branch="freebuff/abc",
                project_name="Hustler", remote="git@github.com:owner/hustler.git")])

    def fake_bot(self, *, allowed: tuple[int, ...] = (42,), manager: object = None,
                 draft: object = None, registry: object = None):
        instance = bot.MacBuilderBot.__new__(bot.MacBuilderBot)
        instance.settings = SimpleNamespace(
            log_dir=self.log_dir, allowed_user_ids=frozenset(allowed),
            repo_dir=self.repo, max_diff_lines=250, project=None, projects=registry)
        instance.manager = manager if manager is not None else FakeManager()
        instance.queue = SimpleNamespace(
            submit=mock.AsyncMock(side_effect=AssertionError("a sheet queued a job")),
            waiting=lambda: [])
        instance._sheet_draft = draft
        instance._target_channel = lambda channel_id: self.channel
        return instance

    async def test_a_valid_reply_becomes_a_draft_and_creates_no_job(self) -> None:
        instance = self.fake_bot()
        interaction = FakeInteraction()

        with mock.patch.object(bot.jobs, "make_job") as make_job:
            await instance.cmd_plansheet(interaction, "count the queue")

        make_job.assert_not_called()
        instance.queue.submit.assert_not_awaited()
        self.assertFalse((self.log_dir / "roadmap.json").exists())

        draft = instance._sheet_draft
        self.assertIsNotNone(draft)
        assert draft is not None
        self.assertEqual(len(draft.steps), 2)
        self.assertEqual([step.kind for step in draft.steps], ["task", "dan"])
        self.assertEqual([step.project for step in draft.steps], ["hustler", "hustler"])
        self.assertIn("Build sheet draft", self.channel.body)
        self.assertIn("2 job(s)", self.channel.body)
        self.assertEqual(draft.message_id, 555)

        attached = self.channel.sent[0]["file"]
        self.assertRegex(attached.filename, r"^plansheet-\d{8}-\d{6}(-\d+)?\.md$")
        self.assertTrue((self.log_dir / attached.filename).exists())
        self.assertIn("2 job(s)", interaction.followup.last)

    async def test_a_bad_reply_gets_one_retry_then_the_raw_text_is_attached(self) -> None:
        manager = FakeManager(PlanResult(text="Here is a plan, not a sheet."),
                              PlanResult(text="Still not a sheet."))
        old = sheet_card.Draft(roadmap.parse("## Job\nKeep me.\n"), 1, 42)
        old.message_id = 100
        instance = self.fake_bot(manager=manager, draft=old)
        interaction = FakeInteraction()

        await instance.cmd_plansheet(interaction, "fix the build")

        self.assertEqual(len(manager.calls), 2)
        self.assertIn('no "## Job" heading', str(manager.calls[1]["retry_error"]))
        self.assertIs(instance._sheet_draft, old)
        self.assertEqual([step.text for step in old.steps], ["Keep me."])
        self.assertEqual(self.channel.sent, [], "a failed draft posts no card")
        self.assertIn("Nothing was drafted", interaction.followup.last)

        attached = interaction.followup.calls[-1]["file"]
        saved = (self.log_dir / attached.filename).read_text(encoding="utf-8")
        self.assertIn("Still not a sheet.", saved)

    async def test_prose_around_the_sheet_is_refused_with_a_plain_message(self) -> None:
        manager = FakeManager(
            PlanResult(text="Here is the sheet you asked for:\n\n" + GOOD_SHEET))
        instance = self.fake_bot(manager=manager)
        interaction = FakeInteraction()

        await instance.cmd_plansheet(interaction, "count the queue")

        self.assertEqual(len(manager.calls), 1, "prose is a refusal, not a retry")
        self.assertIsNone(instance._sheet_draft)
        self.assertEqual(self.channel.sent, [])
        self.assertIn("not only a sheet", interaction.followup.last)
        self.assertIsNone(interaction.followup.calls[-1].get("file"))

    async def test_a_truncated_reply_is_refused(self) -> None:
        manager = FakeManager(PlanResult(text=GOOD_SHEET, truncated=True))
        instance = self.fake_bot(manager=manager)
        interaction = FakeInteraction()

        await instance.cmd_plansheet(interaction, "count the queue")

        self.assertIn("token limit", interaction.followup.last)
        self.assertIsNone(instance._sheet_draft)
        self.assertEqual(self.channel.sent, [])

    async def test_an_unknown_project_in_the_sheet_is_refused(self) -> None:
        manager = FakeManager(PlanResult(text="## Job\nproject: ghost\nDo the thing.\n"))
        instance = self.fake_bot(manager=manager, registry=self.registry())
        interaction = FakeInteraction()

        await instance.cmd_plansheet(interaction, "do the thing")

        self.assertIn("unknown project", interaction.followup.last)
        self.assertIn("hustler", interaction.followup.last)
        self.assertIsNone(instance._sheet_draft)
        self.assertEqual(self.channel.sent, [])

    async def test_an_unknown_project_argument_is_refused_before_the_manager(self) -> None:
        manager = FakeManager()
        instance = self.fake_bot(manager=manager, registry=self.registry())
        interaction = FakeInteraction()

        await instance.cmd_plansheet(interaction, "do the thing", "ghost")

        self.assertIn("unknown project", interaction.followup.last)
        self.assertEqual(manager.calls, [])
        self.assertEqual(self.channel.sent, [])

    async def test_an_unconfigured_manager_says_what_to_set(self) -> None:
        instance = self.fake_bot(manager=SimpleNamespace(enabled=False))
        interaction = FakeInteraction()

        await instance.cmd_plansheet(interaction, "count the queue")

        self.assertIn("MANAGER_API_KEY", interaction.followup.last)
        self.assertIn("not configured", interaction.followup.last)
        self.assertIsNone(instance._sheet_draft)
        self.assertEqual(self.channel.sent, [])

    async def test_an_unallowlisted_user_is_refused_before_the_manager(self) -> None:
        manager = FakeManager()
        instance = self.fake_bot(allowed=(42,), manager=manager)
        interaction = FakeInteraction(user_id=7)

        await instance.cmd_plansheet(interaction, "count the queue")

        self.assertIn("allowlist", interaction.response.sent[0])
        self.assertEqual(manager.calls, [])
        self.assertEqual(interaction.followup.calls, [])
        self.assertEqual(self.channel.sent, [])

    async def test_a_protected_path_is_warned_about_not_blocked(self) -> None:
        manager = FakeManager(PlanResult(text=(
            "## Job\nkind: task\nUpdate .github/workflows/ios.yml so CI runs the "
            "parser.\nAcceptance: CI runs it.\n")))
        instance = self.fake_bot(manager=manager)
        interaction = FakeInteraction()

        await instance.cmd_plansheet(interaction, "run the parser in CI")

        self.assertIn("Warning, not blocked", self.channel.body)
        self.assertIn(".github/workflows/ios.yml", self.channel.body)
        assert instance._sheet_draft is not None
        self.assertEqual(len(instance._sheet_draft.steps), 1)

    async def test_a_new_sheet_replaces_the_old_draft_and_says_so(self) -> None:
        old = sheet_card.Draft(roadmap.parse("## Job\nOld one.\n"), 1, 42)
        old.message_id = 100
        instance = self.fake_bot(draft=old)

        await instance.cmd_plansheet(FakeInteraction(), "count the queue")

        self.assertIsNot(instance._sheet_draft, old)
        self.assertIn("replaced", self.channel.body)
        self.assertIsNotNone(self.channel.sent[0].get("file"))
        assert instance._sheet_draft is not None
        self.assertEqual(instance._sheet_draft.message_id, 555)

    async def test_a_sheet_of_thirty_jobs_drafts_on_the_card(self) -> None:
        instance = self.fake_bot(manager=FakeManager(PlanResult(text=sheet_of(30))))

        await instance.cmd_plansheet(FakeInteraction(), "thirty small jobs")

        assert instance._sheet_draft is not None
        self.assertEqual(len(instance._sheet_draft.steps), 30)
        self.assertIn("30 job(s)", self.channel.body)
        self.assertLessEqual(len(self.channel.body), 1900)
        attached = self.channel.sent[0]["file"]
        saved = (self.log_dir / attached.filename).read_text(encoding="utf-8")
        self.assertEqual(saved.count("## Job"), 30)

    async def test_the_picker_pages_to_job_twenty_six_through_thirty(self) -> None:
        instance = self.fake_bot(manager=FakeManager(PlanResult(text=sheet_of(30))))
        await instance.cmd_plansheet(FakeInteraction(), "thirty small jobs")

        first = sheet_card.JobPicker(instance, "edit", 0)
        last = sheet_card.JobPicker(instance, "edit", 1)
        self.assertEqual([option.value for option in first.children[0].options],
                         [str(index) for index in range(25)])
        self.assertEqual([option.value for option in last.children[0].options],
                         [str(index) for index in range(25, 30)])
        self.assertIn("Next", [getattr(child, "label", None) for child in first.children])
        self.assertIn("Previous", [getattr(child, "label", None) for child in last.children])

        chosen = FakeInteraction()
        chosen.data = {"values": ["29"]}
        await last._chosen(chosen)
        self.assertEqual(len(chosen.response.modals), 1)
        self.assertIn("Edit job 30", chosen.response.modals[0].title)

        remove = sheet_card.JobPicker(instance, "remove", 1)
        chosen = FakeInteraction()
        chosen.data = {"values": ["25"]}
        await remove._chosen(chosen)
        self.assertIn("Removed job 26", chosen.response.edited)
        assert instance._sheet_draft is not None
        self.assertEqual(len(instance._sheet_draft.steps), 29)

    def test_project_survives_edit_save_and_load(self) -> None:
        steps = roadmap.parse("## Job\nproject: notes\nDo a thing.\n"
                              "## Job\nproject: hustler\nDo another.\n")
        draft = sheet_card.Draft(steps, 1, 42)
        draft.edit(0, "Do the other thing.")
        self.assertEqual([step.project for step in draft.steps], ["notes", "hustler"])

        path = self.log_dir / sheet_card.DRAFT_FILE
        sheet_card.save(path, draft)
        loaded = sheet_card.load(path)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual([(step.project, step.kind, step.text) for step in loaded.steps],
                         [("notes", "task", "Do the other thing."),
                          ("hustler", "task", "Do another.")])


class PromptTests(unittest.TestCase):
    def inputs(self) -> planner.PlanInputs:
        return planner.PlanInputs(goal="count the queue", project_block="", recent=(),
                                  file_map=("ios-app/",), known_gaps=())

    def test_the_prompt_fills_in_the_live_limits_and_the_job_rules(self) -> None:
        system = build_sheet_messages(
            self.inputs(), SheetLimits(max_diff_lines=250, max_job_chars=6000)
        )[0]["content"]
        self.assertIn("250 changed lines", system)
        self.assertIn("6000 characters", system)
        self.assertIn("no limit on the number of jobs", system)
        self.assertIn("## Job", system)
        self.assertIn("Approve and merge", system)

    def test_a_retry_appends_the_rejection_reason(self) -> None:
        messages = build_sheet_messages(self.inputs(), SheetLimits(),
                                        retry_error='no "## Job" heading')
        self.assertIn('no "## Job" heading', messages[1]["content"])


if __name__ == "__main__":
    unittest.main()
