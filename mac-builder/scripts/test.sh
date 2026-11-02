#!/bin/bash
# /test: xcodegen, then the HustlerCore swift tests, then xcodebuild test on
# exactly one simulator, then shut it down.
#
# Exit codes:
#   0   tests passed
#   78  the scheme has no test action (this repository currently has none), so
#       the app tests are unavailable. The HustlerCore result is still printed
#       last and is what the job reports; this alone is not a failed diff.
#   *   a failing HustlerCore swift test (swift's own code), or xcodebuild's
#       own failure code
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="${REPO_DIR:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
PROJECT="${XCODE_PROJECT:-ios-app/Hustler.xcodeproj}"
SCHEME="${XCODE_SCHEME:-Hustler}"
WANTED_SIMULATOR="${SIMULATOR_NAME:-}"
BUILD_JOBS="${XCODEBUILD_JOBS:-2}"
CORE_DIR="${HUSTLERCORE_DIR:-ios-app/HustlerCore}"
SWIFT_JOBS="${SWIFT_JOBS:-2}"

cd "$REPO_DIR"
echo "[test] repo: $REPO_DIR"

for tool in xcodegen xcodebuild xcrun; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "[test] $tool not found." >&2
    echo "[test] Install Xcode and XcodeGen (brew install xcodegen)." >&2
    exit 127
  fi
done
echo "[test] $(xcodegen --version 2>&1 | head -n 1)"

if [ ! -f ios-app/project.yml ]; then
  echo "[test] ios-app/project.yml not found in $REPO_DIR" >&2
  exit 2
fi
(cd ios-app && xcodegen generate --spec project.yml)

# A template path, not -t: BSD (macOS) mktemp takes a prefix there, while GNU
# mktemp wants the X's in a template and fails with "too few X's".
sim_log="$(mktemp "${TMPDIR:-/tmp}/macbuilder-sim.XXXXXX")"
build_log="$(mktemp "${TMPDIR:-/tmp}/macbuilder-test.XXXXXX")"
core_log=""
core_summary=""
udid=""

cleanup() {
  if [ -n "$udid" ]; then
    echo "[test] shutting down simulator $udid"
    xcrun simctl shutdown "$udid" >/dev/null 2>&1 || true
  fi
  rm -f "$sim_log" "$build_log"
  if [ -n "$core_log" ]; then rm -f "$core_log"; fi
}
trap cleanup EXIT INT TERM

# The Hustler scheme has no test action, so the HustlerCore package is where
# the real tests are. Its pass/fail and test count are the Test line the bot
# reports. A failing swift test fails this stage like any other test failure,
# with swift's own exit code; only the "no test action" case exits 78.
if [ -f "$CORE_DIR/Package.swift" ]; then
  if ! command -v swift >/dev/null 2>&1; then
    echo "[test] swift not found, so $CORE_DIR cannot run." >&2
    echo "[test] Install Xcode, then: sudo xcode-select -s /Applications/Xcode.app" >&2
    exit 127
  fi
  core_log="$(mktemp "${TMPDIR:-/tmp}/macbuilder-core.XXXXXX")"
  echo "[test] swift test --package-path $CORE_DIR"
  set +e
  swift test --package-path "$CORE_DIR" -j "$SWIFT_JOBS" > "$core_log" 2>&1
  core_status=$?
  set -e
  # Swift Testing prints "Test run with 140 tests passed"; XCTest prints
  # "Executed 140 tests, with 0 failures". Take whichever the run printed.
  core_count="$(grep -oE 'Test run with [0-9]+ tests?' "$core_log" | tail -n 1 | grep -oE '[0-9]+' || true)"
  if [ -z "$core_count" ]; then
    core_count="$(grep -oE 'Executed [0-9]+ tests?' "$core_log" | tail -n 1 | grep -oE '[0-9]+' || true)"
  fi
  if [ "$core_status" -eq 0 ]; then
    if [ -n "$core_count" ]; then
      core_summary="HustlerCore: $core_count tests passed"
    else
      core_summary="HustlerCore: tests passed"
    fi
    echo "[test] $core_summary"
  else
    if [ -n "$core_count" ]; then
      core_summary="HustlerCore: $core_count tests failed"
    else
      core_summary="HustlerCore: tests failed (exit $core_status)"
    fi
    tail -n 40 "$core_log" >&2
    echo "[test] $core_summary" >&2
    exit "$core_status"
  fi
else
  echo "[test] no $CORE_DIR/Package.swift; only the app scheme could have tests"
fi

xcrun simctl list devices available > "$sim_log"
if [ -n "$WANTED_SIMULATOR" ]; then
  udid="$(grep -F "    $WANTED_SIMULATOR (" "$sim_log" | head -n 1 | sed -E 's/.*\(([0-9A-Fa-f-]{36})\).*/\1/' || true)"
fi
if [ -z "$udid" ]; then
  udid="$(grep -E '^[[:space:]]+iPhone .*\([0-9A-Fa-f-]{36}\)' "$sim_log" | head -n 1 | sed -E 's/.*\(([0-9A-Fa-f-]{36})\).*/\1/')"
  if [ -n "$udid" ] && [ -n "$WANTED_SIMULATOR" ]; then
    echo "[test] simulator '$WANTED_SIMULATOR' not found; using the first available iPhone"
  fi
fi
if [ -z "$udid" ]; then
  echo "[test] no available iPhone simulator." >&2
  echo "[test] Open Xcode once as this user, or: xcrun simctl create 'iPhone 16' com.apple.CoreSimulator.SimDeviceType.iPhone-16" >&2
  exit 2
fi
echo "[test] simulator: $udid"

set +e
xcodebuild test \
  -project "$PROJECT" \
  -scheme "$SCHEME" \
  -destination "platform=iOS Simulator,id=$udid" \
  -derivedDataPath ios-app/.build/DerivedData \
  -jobs "$BUILD_JOBS" \
  -parallel-testing-enabled NO \
  CODE_SIGNING_ALLOWED=NO \
  2>&1 | tee "$build_log"
status=${PIPESTATUS[0]}
set -e

if [ "$status" -ne 0 ]; then
  if grep -q "configured for the test action" "$build_log"; then
    echo "[test] scheme '$SCHEME' has no test action." >&2
    echo "[test] exit 78 = the app tests are unavailable (not a diff failure)." >&2
    # Last, on stdout, so the bot's tail always holds the HustlerCore result.
    if [ -n "$core_summary" ]; then
      echo "[test] $core_summary"
    fi
    exit 78
  fi
  echo "[test] xcodebuild test failed with exit $status" >&2
  exit "$status"
fi

echo "[test] tests passed on simulator $udid"
