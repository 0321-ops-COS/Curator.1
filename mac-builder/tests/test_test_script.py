"""The /test stage: scripts/test.sh, and the Test line the bot reports.

The stubs stand in for xcodegen, xcodebuild, xcrun and swift, so neither Xcode
nor Swift is needed. A missing SIMULATOR_NAME has to reach the build, the app
scheme reports "no test action" as it does on the Mini, and the HustlerCore
suite the script runs is what the job's Test line says.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import jobs  # noqa: E402
import rules  # noqa: E402

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "test.sh"
WANTED_UDID = "22222222-2222-2222-2222-222222222222"
FALLBACK_UDID = "11111111-1111-1111-1111-111111111111"

# The app scheme's answer on the Mini, and the line test.sh prints for the
# HustlerCore suite that runs before it.
NO_ACTION = [
    "** TEST FAILED **",
    "xcodebuild: error: Scheme Hustler is not currently configured for the test action.",
    "[test] exit 78 = the app tests are unavailable (not a diff failure).",
]
PASSED = "[test] HustlerCore: 140 tests passed"
FAILED = "[test] HustlerCore: 3 tests failed"
# What `swift test` prints, once for Swift Testing and once for XCTest.
SWIFT_TESTING = "✔ Test run with 140 tests passed after 0.512 seconds.\n"
XCTEST = "Executed 131 tests, with 0 failures (0 unexpected) in 2.104 seconds\n"

# Every stub appends its own name to calls.txt, so a test can tell which tools
# the script actually reached.
RECORD = 'echo "{name} $*" >> "$REPO_DIR/calls.txt"\n'
STUBS = {
    "xcodegen": RECORD.format(name="xcodegen")
    + 'if [ "$1" = "--version" ]; then echo "XcodeGen 2.38.0"; fi\nexit 0\n',
    "xcodebuild_ok": RECORD.format(name="xcodebuild")
    + 'echo "** TEST SUCCEEDED **"\nexit 0\n',
    "xcodebuild_no_action": RECORD.format(name="xcodebuild")
    + 'echo "xcodebuild: error: Scheme Hustler is not currently configured '
    'for the test action."\nexit 65\n',
}


def devices(*lines: str) -> str:
    """simctl's real format, which indents every device by four spaces."""
    body = [f"    {line}" for line in lines]
    return "\n".join(["== Devices ==", "-- iOS 18.0 --", *body]) + "\n"


class ScriptRig:
    """A throwaway repo and a PATH of stubs for scripts/test.sh."""

    def run_script(
        self,
        *,
        simulator_name: str = "",
        simctl_output: str = devices(f"iPhone 16 ({FALLBACK_UDID}) (Shutdown)"),
        swift_output: str = SWIFT_TESTING,
        swift_exit: int = 0,
        with_package: bool = True,
        no_test_action: bool = True,
    ) -> tuple[subprocess.CompletedProcess[str], Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        repo = root / "repo"
        (repo / "ios-app").mkdir(parents=True)
        (repo / "ios-app" / "project.yml").write_text("name: Hustler\n", encoding="utf-8")
        if with_package:
            package = repo / "ios-app" / "HustlerCore"
            package.mkdir()
            (package / "Package.swift").write_text("// swift-tools-version:6.0\n", "utf-8")

        bin_dir = root / "bin"
        bin_dir.mkdir()
        stubs = dict(STUBS)
        stubs["xcodebuild"] = stubs.pop(
            "xcodebuild_no_action" if no_test_action else "xcodebuild_ok"
        )
        stubs["xcrun"] = "#!/bin/bash\ncat <<'SIMCTL'\n" + simctl_output + "SIMCTL\n"
        stubs["swift"] = (
            RECORD.format(name="swift")
            + "cat <<'SWIFT'\n" + swift_output.rstrip("\n") + "\nSWIFT\n"
            + f"exit {swift_exit}\n"
        )
        for name, body in stubs.items():
            path = bin_dir / name
            path.write_text(body, encoding="utf-8")
            path.chmod(0o755)

        env = dict(
            os.environ,
            PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            REPO_DIR=str(repo),
            SIMULATOR_NAME=simulator_name,
            XCODE_PROJECT="ios-app/Hustler.xcodeproj",
        )
        result = subprocess.run(
            ["/bin/bash", str(SCRIPT)], capture_output=True, text=True, env=env, timeout=120
        )
        return result, repo

    def calls(self, repo: Path) -> str:
        path = repo / "calls.txt"
        return path.read_text(encoding="utf-8") if path.is_file() else ""


class ScriptSimulatorTests(unittest.TestCase, ScriptRig):
    def test_a_missing_simulator_falls_back_and_says_so(self) -> None:
        result, _repo = self.run_script(simulator_name="iPhone 99", no_test_action=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "simulator 'iPhone 99' not found; using the first available iPhone",
            result.stdout,
        )
        self.assertIn(f"[test] simulator: {FALLBACK_UDID}", result.stdout)
        self.assertIn(f"tests passed on simulator {FALLBACK_UDID}", result.stdout)

    def test_an_installed_simulator_is_used_and_not_reported_missing(self) -> None:
        result, _repo = self.run_script(
            simulator_name="iPhone 99",
            no_test_action=False,
            simctl_output=devices(
                f"iPhone 99 ({WANTED_UDID}) (Shutdown)",
                f"iPhone 16 ({FALLBACK_UDID}) (Shutdown)",
            ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("not found; using the first available iPhone", result.stdout)
        self.assertIn(f"[test] simulator: {WANTED_UDID}", result.stdout)


class ScriptHustlerCoreTests(unittest.TestCase, ScriptRig):
    def test_the_core_suite_runs_before_xcodebuild_and_reports_its_count(self) -> None:
        result, repo = self.run_script()

        self.assertEqual(result.returncode, 78, result.stderr)
        self.assertIn(PASSED, result.stdout)
        self.assertIn("swift test --package-path ios-app/HustlerCore", self.calls(repo))
        tools = [line.split(" ", 1)[0] for line in self.calls(repo).splitlines()]
        self.assertLess(tools.index("swift"), tools.index("xcodebuild"))

    def test_a_failing_core_suite_fails_the_stage_and_skips_xcodebuild(self) -> None:
        result, repo = self.run_script(
            swift_output="✘ Test run with 3 tests failed after 0.2 seconds.\n",
            swift_exit=1,
        )

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(FAILED, result.stderr)
        self.assertNotIn("xcodebuild", self.calls(repo))

    def test_a_failure_without_a_summary_still_names_the_exit(self) -> None:
        result, _repo = self.run_script(swift_output="error: no such module\n", swift_exit=1)

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("HustlerCore: tests failed (exit 1)", result.stderr)

    def test_the_xctest_summary_is_understood(self) -> None:
        result, _repo = self.run_script(swift_output=XCTEST)

        self.assertEqual(result.returncode, 78, result.stderr)
        self.assertIn("[test] HustlerCore: 131 tests passed", result.stdout)

    def test_without_a_package_nothing_new_runs(self) -> None:
        result, repo = self.run_script(with_package=False)

        self.assertEqual(result.returncode, 78, result.stderr)
        self.assertNotIn("HustlerCore:", result.stdout)
        self.assertNotIn("swift", self.calls(repo))


class TestLineTests(unittest.TestCase):
    def test_the_printed_line_becomes_the_test_line(self) -> None:
        tail = "\n".join([*NO_ACTION, PASSED])
        self.assertEqual(jobs.hustlercore_state(tail), "HustlerCore: 140 tests passed")
        self.assertEqual(
            jobs.hustlercore_state(f"\x1b[1m{PASSED}\x1b[0m"), "HustlerCore: 140 tests passed"
        )

    def test_a_tail_without_the_line_reports_nothing(self) -> None:
        self.assertIsNone(jobs.hustlercore_state("\n".join(NO_ACTION)))
        self.assertIsNone(jobs.hustlercore_state("tests passed on simulator 1111"))


class TestStageReportingTests(unittest.IsolatedAsyncioTestCase):
    """_run_stage turns test.sh's exit code and tail into the Test line."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.runner = jobs.JobRunner.__new__(jobs.JobRunner)
        self.runner.settings = SimpleNamespace()
        self.runner._stage = lambda *args, **kwargs: None
        self.job = SimpleNamespace(kind="task", log_path=root / "job.log", id="job-1")
        self.env = SimpleNamespace(worktree=root)

    async def stage(self, code: int, lines: list[str]) -> tuple[str, str, bool | None]:
        outcome = jobs.ExecOutcome(code, False, list(lines), list(lines))
        with mock.patch.object(jobs, "_exec", new=mock.AsyncMock(return_value=outcome)):
            return await self.runner._run_stage(self.job, self.env, "test")

    async def test_a_passing_core_suite_is_the_test_line(self) -> None:
        state, _tail, ok = await self.stage(78, [*NO_ACTION, PASSED])

        self.assertEqual(state, "HustlerCore: 140 tests passed")
        self.assertIs(ok, True)
        self.assertIsNone(rules.force_revise_reason(check_ok=True, test_ok=ok))

    async def test_a_failing_core_suite_fails_the_test_stage(self) -> None:
        state, _tail, ok = await self.stage(1, ["error: no such module", FAILED])

        self.assertEqual(state, "HustlerCore: 3 tests failed")
        self.assertIs(ok, False)
        self.assertIsNotNone(rules.force_revise_reason(check_ok=True, test_ok=ok))

    async def test_exit_78_without_the_line_is_still_unavailable(self) -> None:
        state, _tail, ok = await self.stage(78, NO_ACTION)

        self.assertEqual(state, "unavailable (scheme has no test action)")
        self.assertIsNone(ok)


if __name__ == "__main__":
    unittest.main()
