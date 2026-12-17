"""Melisa — coordinator. She organizes approved work; she never approves it.

Adapted from the Curator.1 manager/queue/job-index behaviour: durable per-job
records, a deterministic task plan, retries only where they are safe, restart
recovery that never resumes silently, and a status/health view. Job 179 removes
the one-job-at-a-time refusal: a job that is already building does not hold the
host's active slot, so two jobs can build at once up to the builder's worktree
slot gate (`team.max_worktrees`).

The authorization gate is the important difference from Curator.1. ``accept``
checks an HMAC signature produced by Curator's team key, the envelope's expiry,
a digest over the exact job, and this host's project registry. There is no method
here that creates, widens or approves a job, and no path from Melisa to a
protected branch.

Job 149 adds the launch path Vincent asked for: ``launch`` hands an accepted job
to Dan's **interactive** tmux session. Freebuff has no non-interactive mode, so
this is the only launch path Melisa offers to Curator's manager — there is no
probe that can fail first and turn the job into a blocked approval card. If the
interactive lane is not reachable (no tmux, no checkout, no builder), ``launch``
raises :class:`MelisaLaunchError` and the manager reports a stop with the reason.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import threading
import subprocess
import sys
import time

from curator_team import dan_eta, fleet_accounts, freebuff_accounts, melisa_pull, one_list, signing, slot_grouping, tiered_verify, windows_lane
from curator_team.config import TeamSettings
from curator_team.contracts import (
    Job,
    JobSpec,
    TeamContractError,
    authorization_body,
    now_iso,
    verify_authorization_shape,
)
from curator_team.dan import BuilderOutcome, DanBuilder
from curator_team.job_meta import canonical_task_label, eta_for_plan, plain_name
from curator_team.store import SLOT_CLAIMED_STATES, JobStore

# -- Job 466: this host reaps its own orphan panes ---------------------------

# The hosts whose Melisa serve runs the local sweep before every pull. Dec 14
# 2026 Mac: the online loop did not reap the Mac's idle orphan panes (an
# interrupted Dan sat at the idle prompt beside 3 working panes, 4 fb-j panes
# against cap 3), so Mac Melisa sweeps her own panes like Dell/Surface. The
# sweep only stops provably idle terminal/interrupted panes and preserves
# worktrees/commits, so running it on every host is safe.
LOCAL_SWEEP_HOSTS = frozenset({"mac", "dell", "surface"})
# One local sweep is bounded, so a slow socket can never hold a pull.
LOCAL_SWEEP_SECONDS = 20.0
# The journal a local sweep is named in, beside the job store.
LOCAL_SWEEP_JOURNAL_NAME = "melisa-sweep-journal.jsonl"
# Job 473: the named journal a takeover ack/blocker line is written in.
TAKEOVER_JOURNAL_NAME = "melisa-takeover-journal.jsonl"
# The bounded window a takeover ack is verified in before it is named terminal.
TAKEOVER_VERIFY_ATTEMPTS = 3
TAKEOVER_VERIFY_PAUSE_SECONDS = 2.0
# Dec 16 2026, Vincent: "Wipe thermal hold." Melisa never holds a Dan
# start for package temperature on any device. Temperature is still
# reported as device truth elsewhere; it gates nothing here.
# How long an owner-carded strand stays out of Melisa's supply before
# one re-probe (Dec 14 2026 Surface dispatch churn; see approved_supply).
STRAND_OWNER_GATE_SECONDS = 6 * 60 * 60
# Dec 14 2026 Dell daily-limit hold: a Dan pane naming Freebuff's free-model
# daily cap holds new dispatch until its named reset. Without it Melisa
# refilled 634/635/636 into the cap in minutes, removing each entry from
# the one list. The hold is a file beside the job store so a serve restart
# does not forget it and churn again.
DAILY_LIMIT_HOLD_NAME = "melisa-daily-limit-hold.json"
# Sessions whose limit pane was already sighted. A stale pane
# re-read after rotation must never mark the new current label
# (Dec 16 audit: one Dell pane, three labels marked in 41s).
DAILY_LIMIT_SEEN_NAME = "melisa-daily-limit-seen.json"
# Dec 15 owner stop: dispatch hold pauses new takes (reaps continue);
# allow_task_ids is the proof-only lane. Limbo holds everything.
DISPATCH_HOLD_NAME = "melisa-dispatch-hold.json"
# Job 746: Melisa's five-tab sight fetch is throttled so her 25s serve cycle
# reads the five 8765 tabs once per interval (or immediately when forced).
# Dec 16 11:54 PT: sight fetches 5 tabs serially (8s timeout each)
# inside the serve cycle; at 20s throttle under load it added up
# to ~40s per cycle and starved cycle publishing. 180s keeps the
# evidence fresh enough without blocking dispatch.
SIGHT_MIN_INTERVAL_SECONDS = 180
# Job 818 (Dec 16 2026 audit): Mac disk 11Gi/94% and falling -- the
# melisa serve log (650M, one ~150KB cycle JSON every ~10s) and the
# producer journal (578M) grew without rotation, and no floor stopped
# new work before the disk filled. The guard below rotates Melisa's
# own logs/journals tail-keep when free space crosses the soft floor
# and holds NEW Dan takes (reaps continue, building Dan undisturbed)
# below the hard floor, named in every cycle answer.
DISK_SOFT_FLOOR_BYTES = 15 * 1024 ** 3
DISK_HARD_FLOOR_BYTES = 4 * 1024 ** 3
LOG_ROTATE_MAX_BYTES = 10 * 1024 * 1024
LOG_ROTATE_KEEP_BYTES = 1024 * 1024
JOURNAL_ROTATE_MAX_BYTES = 8 * 1024 * 1024
JOURNAL_ROTATE_KEEP_LINES = 500
# Reap quarantine (Dec 16 audit: 658 reaps/hr, same task x629,
# quarantine=[]): a job whose reap keeps failing (killed=False, pane
# still present) is quarantined with backoff instead of re-journalling
# every serve cycle. Visible in the cycle answer; expires on its own.
REAP_QUARANTINE_NAME = "melisa-reap-quarantine.json"
REAP_QUARANTINE_THRESHOLD = 3
REAP_QUARANTINE_BASE_SECONDS = 30 * 60
REAP_QUARANTINE_MAX_SECONDS = 4 * 60 * 60


def tmux_binary() -> str:
    """The tmux binary on THIS host, LaunchAgent PATH or not.

    Dec 16 2026 reap root: reap kill sites fell back to /usr/bin/tmux,
    which does not exist on the Mac (Homebrew tmux), and the LaunchAgent
    PATH has no Homebrew -- so every reap kill failed, the dead pane
    stayed, and Melisa re-reaped the same job every cycle (658/hr).
    """
    found = shutil.which("tmux")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux",
                      "/usr/bin/tmux"):
        if Path(candidate).exists():
            return candidate
    return "tmux"


def rotate_file_tail(path, *, max_bytes=LOG_ROTATE_MAX_BYTES,
                     keep_bytes=LOG_ROTATE_KEEP_BYTES) -> dict:
    """Bound one log/journal file in place, keeping its tail.

    In-place truncate+rewrite (never rename): a launchd/systemd-held
    stdout fd keeps writing to the same inode. Returns bytes freed.
    A missing/small file is a named no-op, never an error.
    """
    target = Path(path)
    try:
        size = target.stat().st_size
    except OSError:
        return {"path": str(target), "rotated": False, "freed_bytes": 0}
    if size <= max_bytes:
        return {"path": str(target), "rotated": False, "freed_bytes": 0,
                "size_bytes": size}
    try:
        with open(target, "rb") as handle:
            handle.seek(max(0, size - keep_bytes))
            tail = handle.read()
        # Drop the partial first line so the kept tail stays parseable.
        newline = tail.find(b"\n")
        if newline >= 0:
            tail = tail[newline + 1:]
        with open(target, "r+b") as handle:
            handle.seek(0)
            handle.write(tail)
            handle.truncate(len(tail))
    except OSError as exc:
        return {"path": str(target), "rotated": False, "freed_bytes": 0,
                "error": f"{type(exc).__name__}: {exc}"[:200]}
    return {"path": str(target), "rotated": True,
            "freed_bytes": max(0, size - len(tail)),
            "size_bytes": len(tail)}


def disk_floor_state(data_dir, *, free_bytes=None) -> dict:
    """Free-space truth for the disk floor guard (job 818)."""
    if free_bytes is None:
        try:
            free_bytes = shutil.disk_usage(str(data_dir)).free
        except OSError:
            free_bytes = None
    if free_bytes is None:
        return {"free_bytes": None, "state": "unknown",
                "soft_floor_bytes": DISK_SOFT_FLOOR_BYTES,
                "hard_floor_bytes": DISK_HARD_FLOOR_BYTES,
                "reason": "disk free space unreadable; guard names it, "
                          "dispatch unchanged"}
    state = ("hard" if free_bytes < DISK_HARD_FLOOR_BYTES
             else "soft" if free_bytes < DISK_SOFT_FLOOR_BYTES else "ok")
    return {"free_bytes": int(free_bytes), "state": state,
            "soft_floor_bytes": DISK_SOFT_FLOOR_BYTES,
            "hard_floor_bytes": DISK_HARD_FLOOR_BYTES,
            "reason": (f"{free_bytes / 1024 ** 3:.1f}Gi free "
                       f"({state} floor)")}


class MelisaLaunchError(TeamContractError):
    """The job could not be handed to Dan's interactive session.

    A launch error is a *stop*, not a blocked job: the manager reports it with
the reason and no Retry/Cancel/Dismiss card is created for it.
"""


class MelisaCoordinator:
    def __init__(
        self,
        settings: TeamSettings,
        key: bytes,
        *,
        store: JobStore | None = None,
        audit=None,
        builder: DanBuilder | None = None,
        clock=time.time,
        launch_check=None,
        session_probe=None,
        driver_launcher=None,
        task_supply=None,
        temp_f=None,  # accepted for caller compat; ignored, no thermal hold
        tier_c_runner=None,
        limbo=None,
        low_load=None,
        pane_sightings=None,
        manage_processes=None,
    ):
        if not isinstance(key, (bytes, bytearray)):
            raise TeamContractError("Melisa needs Curator's team key")
        self.settings = settings
        self.key = bytes(key)
        self.store = store or JobStore(settings.data_dir / "jobs")
        self.audit = audit
        self.builder = builder or DanBuilder(settings, audit=audit)
        # Job 432: Melisa holds the overall approved list and one atomic claim
        # per task, so two devices can never pull the same task. The claims sit
        # beside the job store under this host's data directory.
        self.claims = melisa_pull.TaskClaimStore(
            Path(settings.data_dir) / melisa_pull.CLAIM_DIR_NAME
        )
        self.clock = clock
        # Dec 16 11:54 PT: seat publisher thread + serve cycle both
        # snapshot seats; serialize so cap learning never races.
        self._seat_snapshot_lock = threading.RLock()
        # Evidence that the interactive lane exists. It is a read-only check of
        # this host's own resources; a test or another host may inject one.
        self._launch_check = launch_check
        # Job 200: the live-session probe used before any ``failed`` verdict is
        # written. Injectable so a test (or another host's lane) can answer it.
        self._session_probe = session_probe
        self._driver_launcher = driver_launcher
        self._task_supply = task_supply
        # Job 697: Tier C is a real Melisa path, not dead code. The runner is
        # injectable so a test never runs the live full suite; limbo is read
        # from the real LimboStore file unless a test injects a state.
        self._tier_c_runner = tier_c_runner
        self._limbo = limbo
        self._low_load = low_load
        self._tier_c_results: dict[str, dict] = {}
        # Pane sightings cached one capture set per cycle.
        self._sightings_cache = (0.0, [])
        self._pane_sightings = pane_sightings
        # Dec 15 Surface over-cap: live manage processes are slot
        # evidence (adopted strands). Injectable for tests; None
        # scans this host only in a real serve (no injected probes).
        self._manage_processes = manage_processes
        self._manage_scan_cache = (0.0, [])
        self._one_list_error = ""
        # Job 746: Melisa's own five-tab sight cache (throttled manager read).
        self._sight_last_at = 0.0
        self._sight_cache = None
        # Job 269: recover only this host's jobs. A synced Dell/Surface record
        # names its own build host, whose slot and claim are not on this machine.
        self.recovered = self.store.recover(
            host=getattr(self.settings, "host", ""),
            session_alive=self._session_evidence)
        for job_id in self.recovered:
            self._audit(None, "interrupted", {"job": job_id})

    # -- intake --------------------------------------------------------------

    def accept(self, envelope: dict) -> dict:
        """Accept one signed job, or refuse it. Idempotent per authorization id."""
        if not isinstance(envelope, dict):
            raise TeamContractError("an authorization envelope must be a mapping")
        signature = envelope.get("signature")
        if not signing.verify(self.key, authorization_body(envelope), signature):
            self._audit(None, "authorization_refused", {"reason": "signature"})
            raise TeamContractError(
                "the authorization is not signed by Curator's team key; Melisa cannot accept it"
            )
        spec, owner, authorization_id = verify_authorization_shape(
            envelope, allowed_programs=self.settings.allowed_check_programs
        )
        existing = self.store.by_authorization(authorization_id)
        if existing is not None:
            return {
                "accepted": True,
                "duplicate": True,
                "job_id": existing.job_id,
                "state": existing.state,
            }
        project = self.settings.project(spec.project_id)
        if project.repository.lower() != spec.repository.lower():
            raise TeamContractError(
                f"job repository '{spec.repository}' does not match project "
                f"'{spec.project_id}' ({project.repository})"
            )
        if project.default_branch != spec.default_branch:
            raise TeamContractError(
                f"job default branch '{spec.default_branch}' does not match project "
                f"'{spec.project_id}' ({project.default_branch})"
            )
        job = Job(
            job_id=spec.job_id,
            authorization_id=authorization_id,
            spec=spec.to_dict(),
            task_plan=self.plan(spec),
        )
        # Job 128: the record carries the job's plain-language name and a real
        # ETA from its planned steps from the moment it exists, so every app
        # surface and notification reads them instead of only an id.
        job.set_name(
            (canonical_task_label(getattr(spec, "display_name", ""), spec.title)
             or plain_name(spec.title)), actor="curator", reason="named when the job was created"
        )
        minutes, eta_at, basis = eta_for_plan(job.task_plan)
        job.set_eta(
            eta_at,
            minutes=minutes,
            basis=basis,
            actor="curator",
            reason="estimated from the job's planned steps",
        )
        job.note("authorized", "melisa", f"accepted Curator authorization {authorization_id}")
        self.store.save(job)
        self._audit(
            job,
            "accepted",
            {
                "authorization": authorization_id,
                "approver": owner.approver,
                "branch": spec.branch,
                "base_sha": spec.base_sha,
            },
        )
        return {"accepted": True, "duplicate": False, "job_id": job.job_id, "state": job.state}

    def plan(self, spec: JobSpec) -> list[dict]:
        """A deterministic plan: no model, no invented scope."""
        steps = [
            {
                "step": 1,
                "kind": "confirm",
                "text": (
                    f"Confirm the approved scope: branch {spec.branch} from {spec.base_sha[:12]}, "
                    f"{len(spec.allowed_paths)} allowed path(s), {len(spec.checks)} check(s)."
                ),
            },
            {
                "step": 2,
                "kind": "inspect",
                "text": f"Inspect the checkout at the approved base commit for {spec.project_id}.",
            },
            {
                "step": 3,
                "kind": "implement",
                "text": f"Implement inside the approved paths: {spec.goal[:400]}",
            },
        ]
        for index, check in enumerate(spec.checks, start=4):
            steps.append(
                {
                    "step": index,
                    "kind": "verify",
                    "text": f"Run check '{check.label}': {' '.join(check.argv)}",
                }
            )
        steps.append(
            {
                "step": len(steps) + 1,
                "kind": "report",
                "text": "Commit on the feature branch and return diff, commit and check evidence. Never push.",
            }
        )
        return steps

    # -- coordination --------------------------------------------------------

    def dispatch(self, job_id: str) -> dict:
        """Run Dan's builder step for one authorized job.

        Job 179: a job that is already dispatched/running does not hold this
        host's active slot, so it no longer queues or refuses a second job. The
        builder's own worktree slot gate (`team.max_worktrees`) is the limiter;
        the dispatched flag is not.

        Job 432: this is the one builder step, and it holds a device claim for
        the job first. A job another device already holds is refused by name,
        so a manager can never start Dan twice for one task.
        """
        job = self.store.load(job_id)
        if job.state != "authorized":
            raise TeamContractError(
                f"job '{job_id}' is {job.state}; only an authorized job can be dispatched"
            )
        host = self._host()
        claim = self.claims.claim(job.job_id, host=host)
        if not claim.get("claimed"):
            raise TeamContractError(
                claim.get("reason")
                or f"job '{job_id}' is claimed by another device; it was not dispatched"
            )
        job.move("dispatched", "melisa", f"dispatched to Dan (attempt {job.attempts + 1})")
        job.attempts += 1
        self.store.save(job)

        outcome = self._run_builder(job)
        job = self.store.load(job_id)
        job.reports.append(
            {
                "attempt": job.attempts,
                "at": now_iso(),
                "status": outcome.status,
                "reason": outcome.reason,
                "ok": outcome.ok,
                # Job 188: the code and the honest retryable flag travel with
                # the report, so the manager and the surfaces never parse prose.
                "blocker_code": outcome.blocker_code,
                "retryable": outcome.retryable,
                "record": outcome.record,
            }
        )
        if outcome.ok and outcome.evidence:
            job.evidence.append({"attempt": job.attempts, "at": now_iso(), "evidence": outcome.evidence})
            job.move("reported", "dan", outcome.reason)
            # Job 667: the commit Dan made is journaled against the queued task.
            self._record_one_list_build(job, outcome, host)
        elif outcome.status == "deferred":
            # Job 200: the handoff is the interactive launch Dan's session is
            # about to take in the prepared worktree. No ``failed`` verdict is
            # written for it — that record was the artifact curator-clear
            # cancelled live builds on (jobs 190, 192 and 164).
            job.note(
                "dispatched",
                "melisa",
                (
                    "the builder deferred to Dan's interactive session; the worktree and "
                    "prompt are prepared and no failed verdict was written (job 200): "
                    + outcome.reason
                )[:1000],
            )
        elif outcome.status == "blocked":
            job.move("blocked", "dan", outcome.reason)
        else:
            attempts_allowed = min(job.spec_obj.max_attempts, self.settings.max_attempts)
            live = self._live_builder_evidence(job)
            if live:
                # Job 200: never write ``failed`` for a job whose Dan session
                # started or is alive; the history quotes what was seen.
                job.note(
                    "running",
                    "melisa",
                    (
                        f"the builder reported {outcome.status} at {now_iso()} but live "
                        f"evidence says Dan is building ({live}); the record stays "
                        "running, not failed (job 200): "
                        + outcome.reason
                    )[:1000],
                )
            elif outcome.retryable and job.attempts < attempts_allowed:
                job.move("failed", "dan", outcome.reason)
                job.move("authorized", "melisa", "retry authorized; the previous attempt changed nothing")
            else:
                job.move("failed", "dan", outcome.reason)
        self.store.save(job)
        if job.state not in {"dispatched", "running"}:
            # Job 432: the claim is only for a live build. A terminal answer
            # hands it back, so the task can be pulled again by this device.
            self.claims.release(job.job_id, host=host)
        # Job 743: fold/verify/live-retest updates the durable project ledger.
        # Folded is never done; only fresh product/live proof closes a gate.
        self._record_ledger_job(job)
        self._audit(
            job,
            "dispatched",
            {
                "state": job.state,
                "attempt": job.attempts,
                "status": outcome.status,
                "claim": claim.get("state"),
                "host": host,
            },
        )
        return {
            "dispatched": True,
            "queued": False,
            "job_id": job.job_id,
            "state": job.state,
            "attempt": job.attempts,
            "result": {
                "ok": outcome.ok,
                "status": outcome.status,
                "reason": outcome.reason,
                "retryable": outcome.retryable,
                "blocker_code": outcome.blocker_code,
                "evidence": outcome.evidence,
                "record": outcome.record,
            },
        }

    # -- pulling for this device (job 432) -----------------------------------

    def _host(self) -> str:
        return str(getattr(self.settings, "host", "") or "mac").strip().lower()

    def _daily_limit_hold_path(self):
        return Path(self.settings.data_dir) / DAILY_LIMIT_HOLD_NAME

    def _daily_limit_hold_record(self):
        try:
            raw = json.loads(self._daily_limit_hold_path().read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return raw if isinstance(raw, dict) else None

    def _daily_limit_hold(self, host: str, *, now=None):
        """The active daily-limit hold, or None when dispatch may proceed."""
        moment = float(now if now is not None else self.clock())
        raw = self._daily_limit_hold_record()
        if raw is None:
            return None
        try:
            until = float(raw.get("until_epoch") or 0)
        except (TypeError, ValueError):
            return None
        if until <= moment:
            return None
        return {
            "until_epoch": until,
            "first_seen_epoch": float(raw.get("first_seen_epoch") or 0),
            "reset_estimated": bool(raw.get("reset_estimated")),
            "reset_source": str(raw.get("reset_source") or ""),
            "evidence": str(raw.get("evidence") or ""),
            "sessions": list(raw.get("sessions") or []),
            "reason": (
                f"daily-limit hold: Dan on the {host} hit Freebuff's "
                f"free-model daily limit; Melisa starts no Dan and removes "
                f"nothing from the one list until the anchored reset "
                f"({raw.get('until') or 'unrecorded'}); "
                f"{str(raw.get('evidence') or '')[:200]}"
            ),
        }

    def _daily_limit_seen(self) -> dict:
        try:
            raw = json.loads((Path(self.settings.data_dir)
                              / DAILY_LIMIT_SEEN_NAME).read_text(
                                  encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        sessions = raw.get("sessions") if isinstance(raw, dict) else None
        return sessions if isinstance(sessions, dict) else {}

    def _record_daily_limit_seen(self, session, *, moment, until,
                                 evidence="") -> None:
        if not session:
            return
        sessions = self._daily_limit_seen()
        # Bound the ledger: a session id is one Dan job, never reused.
        cutoff = moment - 7 * 86400
        sessions = {k: v for k, v in sessions.items()
                    if isinstance(v, dict)
                    and float(v.get("at") or 0) > cutoff}
        sessions.setdefault(str(session), {
            "at": moment, "until_epoch": until,
            "evidence": str(evidence or "")[:200]})
        try:
            path = Path(self.settings.data_dir) / DAILY_LIMIT_SEEN_NAME
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(
                {"sessions": sessions}, sort_keys=True) + "\n",
                encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass

    def _session_account_label(self, hold, state=None) -> str:
        """Exact profile label the limit pane's Dan ran under, or "".

        Bound at dispatch: the fleet lease mirror records the label
        per task_id (Mac rotation leases / Dell-Surface state
        leases). Session -> job -> task_id -> mirrored label. No
        record = UNKNOWN identity; the caller burns NO label and
        never falls back to the current label (that fallback marked
        three labels off one pane, Dec 16 audit).
        """
        leases = {}
        if state is not None:
            leases = state.get("leases") or {}
        elif self._host() == "mac":
            try:
                rotation = freebuff_accounts.rotation_from_settings(
                    self.settings, clock=self.clock)
                leases = rotation._load().get("leases") or {}
            except Exception:
                leases = {}
        for session in (hold or {}).get("sessions") or []:
            session = str(session)
            job_id = session[len("fb-"):] \
                if session.startswith("fb-") else ""
            task_id = ""
            if job_id:
                try:
                    job = self.store.load(job_id)
                    task_id = str((getattr(job, "spec", None) or {}).get(
                        "task_id") or "")
                except Exception:
                    task_id = ""
            for key in (task_id, session, job_id):
                if not key:
                    continue
                row = leases.get(key) or {}
                label = str(row.get("account") or "") \
                    if isinstance(row, dict) else ""
                if label:
                    return label
        return ""

    def _note_daily_limit_panes(self, texts, *, now=None):
        """Anchor the hold at first sight; returns the hold or None.

        Dec 14 rolling-expiry bug: the stale pane keeps saying "resets in
        about 6 hours", and re-adding that to *now* every cycle pushed the
        expiry forward for ever (09:46 sighting -> 15:46 reset, rolled to
        16:46 within the hour). First sight anchors the reset; re-sightings
        of an active hold never extend it, and a pane session already
        recorded for an expired hold never re-anchors it -- that error is
        stale text above an idle prompt, not a fresh limit. A *new* Dan
        session naming the limit is a fresh sighting and anchors anew.
        ``texts`` items are pane texts or (session, text) sightings.
        """
        from curator_team.takeover_ack import (
            KIND_DAILY_LIMIT,
            classify_pane,
            daily_limit_reset,
        )

        moment = float(now if now is not None else self.clock())
        existing = self._daily_limit_hold(self._host(), now=moment)
        if existing is not None:
            return existing
        prior = self._daily_limit_hold_record() or {}
        # Stale-pane guard: any session already sighted (seen ledger
        # survives hold clearing on rotation) never re-anchors.
        stale_sessions = set(prior.get("sessions") or []) | set(
            self._daily_limit_seen())
        for item in texts or ():
            session, text = item if isinstance(item, (tuple, list)) else ("", item)
            if session and session in stale_sessions:
                continue
            reading = classify_pane(text)
            if reading.kind != KIND_DAILY_LIMIT:
                continue
            reset_seconds, reset_estimated, reset_source = \
                daily_limit_reset(text, now=moment)
            until = moment + reset_seconds
            from datetime import datetime, timezone

            record = {
                "host": self._host(),
                "until_epoch": until,
                "until": datetime.fromtimestamp(until, timezone.utc).isoformat(timespec="seconds"),
                "first_seen_epoch": moment,
                "reset_estimated": reset_estimated,
                "reset_source": reset_source,
                "sessions": [session] if session else [],
                "evidence": reading.line,
                "marker": reading.marker,
            }
            try:
                path = self._daily_limit_hold_path()
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
                os.replace(tmp, path)
            except OSError:
                pass
            self._record_daily_limit_seen(
                session, moment=moment, until=until,
                evidence=reading.line)
            return self._daily_limit_hold(self._host(), now=moment)
        return None

    # -- Freebuff account rotation (Dec 14 Dell) ---------------------------
    # Six account slots; Vincent signs each profile in himself in
    # the browser (secure entry, no password in chat/files/logs). Melisa
    # only selects which profile home Dan launches under and marks the
    # daily-limited slot until its anchored reset. Opt-in per host: with
    # no freebuff-accounts.json the hold behaviour above is unchanged.

    def _accounts_state(self):
        return freebuff_accounts.load_state(self.settings.data_dir)

    def _live_freebuff_accounts(self) -> set:
        """Account labels a live Dan process runs on (cmdline labels only).

        A profile Dan's binary path names its account; the default-home
        Dan is account-1. ``freebuff login`` waiters are enrollment, not
        Dan, and never count as holding a slot. Unreadable /proc answers
        empty: the lease startup window still prevents same-cycle sharing.
        """
        live = set()
        if os.name == "nt":
            for row in self._windows_processes():
                cmd = str(row.get("cmd") or "")
                if "freebuff" not in cmd.lower() or " login" in cmd:
                    continue
                if "--terminal-command-broker" in cmd:
                    continue
                matched = False
                for label in freebuff_accounts.ACCOUNT_LABELS[1:]:
                    if f"freebuff-profiles\\{label}\\" in cmd or \
                            f"freebuff-profiles/{label}/" in cmd or \
                            f"freebuff-profiles\\acct-{label.split('-')[1]}\\" in cmd:
                        live.add(label); matched = True
                if not matched and str(row.get("name", "")).lower() == "freebuff.exe":
                    live.add("account-1")
            return live
        try:
            entries = list(Path("/proc").glob("[0-9]*/cmdline"))
        except OSError:
            return live
        for entry in entries:
            try:
                raw = entry.read_bytes().replace(b"\0", b" ").decode(
                    "utf-8", "ignore")
            except OSError:
                continue
            if "manicode/freebuff" not in raw or " login" in raw:
                continue
            matched = False
            for label in freebuff_accounts.ACCOUNT_LABELS[1:]:
                if f"freebuff-profiles/{label}/" in raw:
                    live.add(label)
                    matched = True
            if not matched:
                live.add("account-1")
        return live

    # -- Per-host fleet account ownership (Dec 16 2026) ------------------
    # All accounts usable on all devices, never on two devices at the
    # same time; several Dan on the owning device may stack on its
    # label. The Mac-hosted fleet store (signed 8772 bridge, accounts.*
    # beside onelist.*) is the one authority; Melisa leases before the
    # one-list take so a hold burns no entry, mirrors the grant locally
    # so the driver env is unchanged, renews running keys each cycle,
    # and releases fleet-side at every existing release site. Bridge
    # down is a named hold -- no local-cache fallback, ever.

    def _fleet_active(self) -> bool:
        if os.environ.get("COS_FLEET_ACCOUNT_LEASE") == "1":
            return True
        if self._host() == "mac":
            return freebuff_accounts.rotation_from_settings(
                self.settings, clock=self.clock).enabled
        return self._accounts_state() is not None

    def _fleet_authority(self):
        return fleet_accounts.authority(
            self.settings, self.key, clock=self.clock)

    def _running_task_ids(self) -> set:
        return {str((j.spec or {}).get("task_id") or "")
                for j in self.store.all()
                if j.state in {"dispatched", "running"}}

    def _identity_facts(self) -> dict:
        """{fleet label: identity hash} for enrolled profiles here.

        Hashes only (Dec 16 2026 identity dedupe): two profiles signed
        into the same account collapse to one fleet label in the store,
        so a duplicate enrollment never leases as a spare into the
        canonical account's daily limit.
        """
        try:
            if self._host() == "mac":
                rotation = freebuff_accounts.rotation_from_settings(
                    self.settings, clock=self.clock)
                return {fleet_accounts.normalize_label(label): value
                        for label, value in
                        rotation.identity_fingerprints().items()
                        if fleet_accounts.normalize_label(label)}
            return {fleet_accounts.normalize_label(label): value
                    for label, value in
                    freebuff_accounts.dell_identity_fingerprints(
                        self.settings.data_dir, Path.home()).items()
                    if fleet_accounts.normalize_label(label)}
        except Exception:
            return {}

    def _account_candidates(self, task_id: str = "") -> dict:
        """Enrolled + locally-open fleet labels on this host, in order.

        Labels plus identity hashes; sign-in truth is credentials
        existence/stat, and identity is a salted hash of the id/email
        fields only. A label a live Dan on this host already holds IS
        a candidate -- ownership is per host, so this host may stack
        another Dan on it -- ordered least-held first so a free label
        spreads before a held one piles. The fleet store still refuses
        any label another host owns, limited, unenrolled or not open,
        and collapses duplicate-identity profiles to the canonical
        label before deciding.
        """
        host = self._host()
        if host == "mac":
            rotation = freebuff_accounts.rotation_from_settings(
                self.settings, clock=self.clock)
            data = rotation._load()
            now = float(self.clock())
            enrolled, candidates = [], []
            for profile in rotation.profiles:
                label = fleet_accounts.normalize_label(profile.account_id)
                if not label:
                    continue
                if profile.enrolled:
                    enrolled.append(label)
                if rotation.is_open(profile, data, now):
                    candidates.append(label)
            live_sessions = {name for name, _text
                             in self._live_pane_sightings()}
            running = self._running_task_ids()
            counts: dict[str, int] = {}
            for name, lease in (data.get("leases") or {}).items():
                if not isinstance(lease, dict) or name == str(task_id):
                    continue
                if name not in live_sessions and name not in running:
                    continue
                label = fleet_accounts.normalize_label(
                    lease.get("account"))
                if label:
                    counts[label] = counts.get(label, 0) + 1
            last_used = data.get("last_used") or {}
            candidates = [
                label for _count, _used, _index, label in sorted(
                    (counts.get(label, 0),
                     float(last_used.get(label) or 0), index, label)
                    for index, label in enumerate(candidates))]
            identities = self._identity_facts()
            return {"enrolled": enrolled, "candidates": candidates,
                    "identities": identities,
                    "duplicates": freebuff_accounts.duplicate_map(
                        identities)}
        state = self._accounts_state()
        if state is None:
            state = freebuff_accounts.init_state(
                self.settings.data_dir, host=host, real_home=Path.home())
        freebuff_accounts.ensure_profiles(self.settings.data_dir,
                                          Path.home())
        now = float(self.clock())
        rows = freebuff_accounts._open_signed(
            state, data_dir=self.settings.data_dir,
            real_home=Path.home(), now=now)
        enrolled = [fleet_accounts.normalize_label(label)
                    for label, signed, _limited in rows if signed]
        start = freebuff_accounts.ACCOUNT_LABELS.index(state["current"])
        order = [freebuff_accounts.ACCOUNT_LABELS[
                     (start + step) % len(freebuff_accounts.ACCOUNT_LABELS)]
                 for step in range(len(freebuff_accounts.ACCOUNT_LABELS))]
        usable = {label for label, signed, limited in rows
                  if signed and not limited}
        # Stacking on this host is allowed; order least-held first
        # (live Dan and unexpired local leases count as holders), with
        # the rotation order as tiebreak. The fleet store decides
        # cross-host ownership.
        counts: dict[str, int] = {}
        for label in self._live_freebuff_accounts():
            fleet_label = fleet_accounts.normalize_label(label)
            if fleet_label:
                counts[fleet_label] = counts.get(fleet_label, 0) + 1
        for name, lease in (state.get("leases") or {}).items():
            if not isinstance(lease, dict) or str(name) == str(task_id):
                continue
            if float(lease.get("expires_at_epoch") or 0) <= now:
                continue
            fleet_label = fleet_accounts.normalize_label(
                lease.get("account"))
            if fleet_label:
                counts[fleet_label] = counts.get(fleet_label, 0) + 1
        ordered = [fleet_accounts.normalize_label(label)
                   for label in order if label in usable]
        candidates = [
            label for _count, _index, label in sorted(
                (counts.get(label, 0), index, label)
                for index, label in enumerate(ordered))]
        identities = self._identity_facts()
        return {"enrolled": enrolled, "candidates": candidates,
                "identities": identities,
                "duplicates": freebuff_accounts.duplicate_map(
                    identities)}

    def _fleet_seed_records(self) -> list:
        """Current local leases of running Dan, to seed once per host.

        Stacked holders already building are honored as this host's
        ownership until release or expiry; same-host new starts may
        stack on them, other hosts wait. Nobody is killed.
        """
        now = float(self.clock())
        running = self._running_task_ids()
        records = []
        # Dec 16 13:42 PT: seeding from any live pane / running
        # record resurrected the holder renewal had just pruned, in
        # the same refill cycle. Seed working or truly-starting
        # keys only; orphan-not-building / settled never seeds.
        _working, _settled_pane, _unreadable, _readable = \
            self._lease_pane_evidence()
        settled = (self._settled_lease_keys(_working, _settled_pane)
                   if _readable else set())
        if self._host() == "mac":
            rotation = freebuff_accounts.rotation_from_settings(
                self.settings, clock=self.clock)
            data = rotation._load()
            live_sessions = {name for name in _working
                             if name.startswith("fb-")}
            by_job = {}
            for job in self.store.all():
                task = str((job.spec or {}).get("task_id") or "")
                if task and job.state in {"dispatched", "running"}:
                    by_job[str(job.job_id)] = task
            for name, lease in (data.get("leases") or {}).items():
                if not isinstance(lease, dict):
                    continue
                label = fleet_accounts.normalize_label(lease.get("account"))
                if not label:
                    continue
                if name in settled:
                    continue
                if name in running:
                    key = name
                elif name in live_sessions:
                    job_id = name[3:] if name.startswith("fb-") else name
                    key = by_job.get(job_id, name)
                else:
                    continue
                records.append({"lease_key": key, "label": label,
                                "expires_at": now
                                + fleet_accounts.LEASE_TTL_SECONDS})
            return records
        state = self._accounts_state()
        if state is None:
            return records
        for key, lease in (state.get("leases") or {}).items():
            if str(key) not in running or not isinstance(lease, dict):
                continue
            if str(key) in settled:
                continue
            label = fleet_accounts.normalize_label(lease.get("account"))
            if label:
                records.append({"lease_key": str(key), "label": label,
                                "expires_at": now
                                + fleet_accounts.LEASE_TTL_SECONDS})
        return records

    def _mirror_fleet_lease(self, task_id: str, fleet_label: str) -> str:
        """Mirror a fleet grant in local state; returns the local label."""
        now = float(self.clock())
        if self._host() == "mac":
            rotation = freebuff_accounts.rotation_from_settings(
                self.settings, clock=self.clock)
            data = rotation._prune(rotation._load(), now)
            data.setdefault("leases", {})[str(task_id)] = {
                "account": fleet_label, "at": now}
            data.setdefault("last_used", {})[fleet_label] = now
            rotation._save(data)
            return fleet_label
        local = fleet_accounts.local_label(fleet_label)
        state = self._accounts_state()
        if state is None:
            state = freebuff_accounts.init_state(
                self.settings.data_dir, host=self._host(),
                real_home=Path.home())
        # Dec 16 17:21 PT: re-leasing the same key (producer relist ->
        # Melisa retake) re-minted the mirror and refreshed its
        # startup clock, so a dead driver's holder renewed for ever
        # at stacking cap. Same key+label keeps its first lease time.
        _prior = (state.get("leases") or {}).get(str(task_id)) or {}
        _leased_at = now
        if _prior.get("account") == local:
            try:
                _leased_at = float(_prior.get("leased_at_epoch") or now)
            except (TypeError, ValueError):
                _leased_at = now
        state.setdefault("leases", {})[str(task_id)] = {
            "account": local, "leased_at_epoch": _leased_at,
            "expires_at_epoch": now + freebuff_accounts.LEASE_SECONDS}
        state["current"] = local
        try:
            freebuff_accounts.save_state(self.settings.data_dir, state)
        except OSError:
            pass
        return local

    def _lease_account(self, task_id: str):
        """Lease an account this host owns or may own, or hold by name.

        None means this host never opted into account rotation (legacy
        single sign-in, unchanged). A hold means no label is enrolled,
        open, unlimited and free-or-owned-by-this-host right now -- or
        the bridge is unreachable. Either way no Dan starts and the
        one-list entry stays put.
        """
        if not self._fleet_active():
            return None
        host = self._host()
        facts = self._account_candidates(str(task_id))
        try:
            lease = self._fleet_authority().lease(
                host=host, lease_key=str(task_id),
                candidates=facts["candidates"],
                enrolled=facts["enrolled"],
                seed=self._fleet_seed_records(),
                slot_cap=self._slot_cap(host),
                identities=facts.get("identities"))
        except Exception as exc:
            return fleet_accounts.bridge_hold(host, str(task_id), exc)
        if lease.get("decision") != "leased":
            return lease
        # The fleet lease is the canonical identity label; Dan runs
        # under the enrolled profile that holds that identity here
        # (a duplicate profile when that is where it is signed in).
        profile_label = str(lease.get("profile_label")
                            or lease.get("label") or "")
        local = self._mirror_fleet_lease(str(task_id), profile_label)
        return {**lease, "account": local,
                "fleet_label": str(lease.get("label") or ""),
                "profile_label": profile_label}

    def _fleet_report_limit(self, label: str, until_epoch: float,
                            evidence: str = "", *, job_id: str = "",
                            job_name: str = "", reset_estimated=None,
                            reset_source: str = "",
                            first_seen_epoch: float = 0,
                            session: str = "") -> dict:
        """Report the anchored limit timer fleet-wide (lease store)."""
        if not self._fleet_active():
            return {}
        try:
            identities = self._identity_facts()
            identity = identities.get(
                fleet_accounts.normalize_label(label), "")
            return self._fleet_authority().report_limit(
                host=self._host(), label=label,
                until_epoch=float(until_epoch), evidence=evidence,
                identity=identity, identities=identities,
                job_id=job_id, job_name=job_name,
                reset_estimated=reset_estimated,
                reset_source=reset_source,
                first_seen_epoch=first_seen_epoch, session=session)
        except Exception as exc:
            return {"label": fleet_accounts.normalize_label(label),
                    "reason": ("fleet limit report unreachable "
                               f"({type(exc).__name__}); local anchored "
                               "limit still holds on this host")}

    def _live_dan_process_count(self):
        """Live Dan process count, or None when unreadable.

        Login waiters and the terminal broker are not Dan. This is
        the Surface evidence lane (no tmux panes there) and the
        fallback count beside pane mapping on Mac/Dell.
        """
        try:
            if os.name == "nt":
                count = 0
                for row in self._windows_processes():
                    cmd = str(row.get("cmd") or "").lower()
                    if "freebuff" not in cmd or " login" in cmd:
                        continue
                    if "--terminal-command-broker" in cmd:
                        continue
                    if str(row.get("name", "")).lower() \
                            == "freebuff.exe":
                        count += 1
                return count
            entries = list(Path("/proc").glob("[0-9]*/cmdline"))
            if not entries:
                return None
            count = 0
            for entry in entries:
                try:
                    raw = entry.read_bytes().replace(
                        b"\0", b" ").decode("utf-8", "ignore")
                except OSError:
                    continue
                if "manicode/freebuff" in raw and " login" not in raw:
                    count += 1
            return count
        except Exception:
            return None

    def _lease_pane_evidence(self, fresh: bool = False):
        """(working, settled, unreadable, readable) lease-key evidence.

        Dec 16 13:42 PT: session existence renewed holders for
        orphan-not-building panes (Mac 1/6 seated, 6 panes, 5 orphans
        at holder cap 6/6), so stacking-cap held seats low beside a
        growing queue. Only a pane that reads WORKING renews now. A
        pane read not-working (idle prompt, picker, takeover, daily
        limit, not-started, empty) is settled evidence: it must not
        renew, must not ride the startup window, and must not be
        covered by a raw process count. A listed session whose
        capture fails is unreadable for that key only and is kept
        (fail closed); a failed tmux list is readable=False and the
        caller prunes nothing on pane evidence. Surface has no tmux
        Dan panes; its evidence is the live process count, so an
        empty pane list there is readable. Keys carry session, job
        and task spellings mirrors may use.
        """
        sightings = None
        unreadable_sessions: set = set()
        real_lane = self._pane_sightings is None and os.name != "nt"
        if self._pane_sightings is not None:
            sightings = [(str(name), str(text or ""))
                         for name, text in self._pane_sightings()]
            readable = True
        elif os.name == "nt":
            sightings, readable = [], True
        else:
            if not fresh:
                at, cached = getattr(self, "_lease_evidence_cache",
                                     (0.0, None))
                if cached is not None and time.time() - at < 10.0:
                    return cached
            try:
                from curator_team.manager import SubprocessRunner

                runner = SubprocessRunner().run
                listed = runner(
                    ("tmux", "-L", "cos-test", "list-sessions",
                     "-F", "#{session_name}"), timeout=10)
                if not getattr(listed, "ok",
                               getattr(listed, "returncode", 1) == 0):
                    # No server = no sessions is a real empty read;
                    # any other list failure stays unreadable.
                    if "no server" in str(
                            getattr(listed, "stderr", "") or "").lower():
                        sightings, readable = [], True
                    else:
                        return set(), set(), set(), False
                else:
                    sightings, readable = [], True
                    for line in str(getattr(listed, "stdout", "")
                                    or "").splitlines():
                        session = line.strip()
                        if not session.startswith("fb-"):
                            continue
                        cap = runner(
                            ("tmux", "-L", "cos-test", "capture-pane",
                             "-p", "-t", session), timeout=10)
                        if getattr(cap, "ok",
                                   getattr(cap, "returncode", 1) == 0):
                            sightings.append(
                                (session,
                                 str(getattr(cap, "stdout", "") or "")))
                        else:
                            unreadable_sessions.add(session)
            except Exception:
                return set(), set(), set(), False
        from curator_team.takeover_ack import KIND_WORKING, classify_pane

        by_job = {}
        for job in self.store.all():
            task = str((job.spec or {}).get("task_id") or "")
            if task:
                by_job[str(job.job_id)] = task

        def spellings(session: str) -> set:
            job_id = session[3:] if session.startswith("fb-") \
                else session
            out = {session, job_id}
            if by_job.get(job_id):
                out.add(by_job[job_id])
            return out

        working: set = set()
        settled: set = set()
        for session, text in sightings or []:
            if classify_pane(text).kind == KIND_WORKING:
                working |= spellings(session)
            else:
                settled |= spellings(session)
        unreadable: set = set()
        for session in unreadable_sessions:
            unreadable |= spellings(session)
        settled -= working
        unreadable -= working | settled
        result = (working, settled, unreadable, readable)
        if real_lane:
            self._lease_evidence_cache = (time.time(), result)
        return result

    def _live_lease_keys(self):
        """(keys with a WORKING pane, readable); see _lease_pane_evidence."""
        working, _settled, _unreadable, readable = \
            self._lease_pane_evidence()
        return working, readable

    def _settled_lease_keys(self, working: set,
                            settled_pane: set) -> set:
        """Keys with settled evidence: orphan pane or settled record.

        A known job record outside dispatched/running (terminal,
        interrupted, blocked, authorized-never-dispatched) is
        settled: its mirror must not ride the startup window or a
        process-count cover. A WORKING pane wins over its record --
        Dan is building on the account whatever the record reads,
        and freeing it could share the account to another device.
        An unknown key (no record, no pane) is not settled here: a
        young one is dispatch in flight, an old one prunes by age.
        """
        settled = set(settled_pane)
        for job in self.store.all():
            if str(getattr(job, "state", "") or "") in {
                    "dispatched", "running"}:
                continue
            job_id = str(getattr(job, "job_id", "") or "")
            task = str((getattr(job, "spec", None) or {}).get(
                "task_id") or "")
            for key in (job_id, f"fb-{job_id}" if job_id else "", task):
                if key:
                    settled.add(key)
        return settled - set(working)

    def _renew_fleet_leases(self) -> dict:
        """Renew running keys each cycle; release settled mirrors.

        Expiry sits ~5 minutes past the last renew. A bridge outage
        renews nothing and steals nothing: running Dan keep their
        labels until expiry plus grace, new starts hold by name.
        """
        if not self._fleet_active():
            return {}
        host = self._host()
        now = float(self.clock())
        # Every locally anchored limit is the account's limit, not
        # this host's: report all of them fleet-wide each cycle (the
        # store anchors at first sight, so re-reporting never extends
        # a reset). This seeds pre-existing local limits on deploy.
        try:
            if host == "mac":
                rotation = freebuff_accounts.rotation_from_settings(
                    self.settings, clock=self.clock)
                for label, until in (rotation._load().get(
                        "limited_until") or {}).items():
                    if float(until or 0) > now:
                        # Mac rotation carries no first-detection:
                        # seed the anchored reset, hit-at UNKNOWN.
                        self._fleet_report_limit(
                            label, float(until),
                            reset_source="seeded")
            else:
                state = self._accounts_state()
                for label, row in ((state or {}).get(
                        "accounts") or {}).items():
                    until = float((row or {}).get(
                        "limited_until_epoch") or 0)
                    if until > now:
                        seen = float((row or {}).get(
                            "first_seen_epoch") or 0)
                        self._fleet_report_limit(
                            label, until,
                            evidence=str((row or {}).get(
                                "evidence") or "")[:200],
                            first_seen_epoch=seen,
                            reset_source="" if seen else "seeded")
        except Exception:
            pass
        # Live evidence decides renewal, never job records alone
        # (Dec 16 13:17 PT: Mac 34 acct-5 holders vs 10 panes/cap 6,
        # Dell 7 vs 3 panes/cap 3 -- dispatched/running records with
        # no pane renewed stale holders for ever, and the assigned
        # device could not refill past its own phantom stack). A key
        # renews only on a WORKING pane, on a truly-starting mirror
        # inside the startup window (young, no settled evidence:
        # dispatch in flight), on an unreadable capture for its own
        # session, or when a live Dan process count covers it
        # (Surface lane: youngest non-settled mirrors up to the
        # process count). Orphan-not-building panes and settled
        # records renew NOTHING (Dec 16 13:42 PT: Mac 1/6 seated
        # beside 5 orphan panes at holder cap 6/6; the 300s window
        # kept settled young mirrors at cap and stacking-cap held
        # seats low while the queue grew). Settled holders release
        # fleet + mirror this cycle, young or old, so the pull that
        # follows refills the freed stacking room in the same cycle.
        # Unreadable evidence renews from records and prunes nothing
        # on pane evidence.
        startup = 300.0
        # Dec 16 17:21 PT Surface: 5/5 acct-4 holders renewing, zero
        # freebuff.exe, driver settled not_approved in seconds with
        # NO job record -- unknown keys rode the full 300s startup
        # window (and re-mint refreshed it), stacking-cap held 0/5.
        # A mirror with no dispatched/running record and no working
        # pane is dispatch-in-flight only for a short grace; past it
        # the driver is dead and the holder releases same cycle.
        # Assigned-account exclusivity means release frees only this
        # host's stacking room, never shares the account.
        dead_driver_grace = 90.0
        mirrors: dict[str, float] = {}
        try:
            if host == "mac":
                rotation = freebuff_accounts.rotation_from_settings(
                    self.settings, clock=self.clock)
                for name, lease in (rotation._load().get(
                        "leases") or {}).items():
                    if isinstance(lease, dict):
                        mirrors[str(name)] = float(
                            lease.get("at") or 0)
            else:
                state = self._accounts_state()
                for name, lease in ((state or {}).get(
                        "leases") or {}).items():
                    if isinstance(lease, dict):
                        mirrors[str(name)] = float(
                            lease.get("leased_at_epoch") or 0)
        except Exception:
            mirrors = {}
        live_keys, settled_pane, unreadable_keys, readable = \
            self._lease_pane_evidence(fresh=True)
        settled = (self._settled_lease_keys(live_keys, settled_pane)
                   if readable else set())
        proc_count = self._live_dan_process_count()
        if not readable and proc_count is None:
            keep = set(self._running_task_ids()) | set(mirrors)
            stale = []
        else:
            _running = self._running_task_ids()
            keep = {name for name in mirrors
                    if name in live_keys
                    or name in unreadable_keys
                    or (now - mirrors[name] <= startup
                        and name not in settled
                        and (name in _running
                             or now - mirrors[name]
                             <= dead_driver_grace))}
            # Process-count cover is the no-pane lane (Surface):
            # where panes already map live Dan (Mac/Dell), panes are
            # truth -- one Dan spawns several freebuff processes, so
            # covering to the raw process count kept stale mirrors
            # alive past the cap (Dell 5 procs vs 3 panes, 13:40 PT).
            if proc_count and not any(name in live_keys
                                      for name in mirrors):
                covered = len([name for name in keep
                               if name in mirrors])
                if covered < proc_count:
                    youngest = sorted(
                        (name for name in mirrors
                         if name not in keep
                         and name not in settled),
                        key=lambda name: -mirrors[name])
                    keep |= set(youngest[:proc_count - covered])
            # Working keys without a mirror (manager swap) renew.
            keep |= {key for key in live_keys
                     if key.startswith("t-")}
            stale = [name for name in mirrors
                     if name not in keep
                     and (now - mirrors[name] > dead_driver_grace
                          or name in settled)]
        seed = [row for row in self._fleet_seed_records()
                if row["lease_key"] in keep]
        keys = sorted(keep)
        result = {}
        try:
            result = self._fleet_authority().renew(
                host=host, lease_keys=keys, seed=seed,
                identities=self._identity_facts())
        except Exception as exc:
            result = {"host": host, "renewed": [], "missing": keys,
                      "reason": ("fleet lease renew unreachable "
                                 f"({type(exc).__name__}); running Dan "
                                 "keep their leases until expiry plus "
                                 "grace")}
        result = {**result, "live_keys": sorted(
            key for key in live_keys if key in mirrors),
            "settled_pruned": sorted(
                name for name in stale if name in settled),
            "stale_pruned": sorted(stale),
            "evidence_readable": bool(readable
                                      or proc_count is not None)}
        for name in stale:
            self._release_account_lease(name)
        self._fleet_renew_result = result
        return result

    def _release_account_lease(self, task_id: str) -> None:
        if self._fleet_active():
            try:
                self._fleet_authority().release(
                    host=self._host(), lease_key=str(task_id))
            except Exception:
                pass  # expiry + grace frees it; never steal it back
        state = self._accounts_state()
        if state is not None and freebuff_accounts.release_lease(
                state, str(task_id)):
            try:
                freebuff_accounts.save_state(self.settings.data_dir, state)
            except OSError:
                pass
        if self._host() == "mac":
            try:
                freebuff_accounts.rotation_from_settings(
                    self.settings, clock=self.clock).release(str(task_id))
            except Exception:
                pass

    def _hold_job(self, hold):
        """(job_id, job_name) of the Dan pane that hit the limit."""
        for session in (hold or {}).get("sessions") or []:
            job_id = str(session)[len("fb-"):] \
                if str(session).startswith("fb-") else ""
            if not job_id:
                continue
            name = ""
            try:
                job = self.store.load(job_id)
                spec = getattr(job, "spec", None) or {}
                name = str(spec.get("name") or spec.get("title")
                           or getattr(job, "title", "") or "")
            except Exception:
                name = ""
            return job_id, name
        return "", ""

    def _account_rotation(self, hold, *, now=None):
        """Rotate off a daily-limited account; returns (hold, rotation).

        A switch to an open, signed-in slot (or a detected manual swap by
        Vincent) clears the hold so this same cycle refills. An open but
        unsigned slot keeps the hold and names the exact blocker: one
        browser account pick by Vincent for that slot.
        """
        state = self._accounts_state()
        moment = float(now if now is not None else self.clock())
        if state is None:
            # Mac track: attribute the limit to the pane session's
            # leased label, anchor it locally and fleet-wide, and clear
            # the host hold -- the fleet lease decides whether another
            # host-owned label can start, scarcity waits by name there.
            if hold is None or not self._fleet_active():
                return hold, None
            rotation = freebuff_accounts.rotation_from_settings(
                self.settings, clock=self.clock)
            label = self._session_account_label(hold)
            if not label:
                # UNKNOWN identity: burn NO label. The seen ledger
                # stops this stale pane re-anchoring next cycle.
                try:
                    self._daily_limit_hold_path().unlink()
                except OSError:
                    pass
                return None, {
                    "decision": "limit-unknown-identity",
                    "account": "",
                    "reason": ("daily-limit pane with no recorded "
                               "session account; identity UNKNOWN, "
                               "no account label marked limited")}
            label = fleet_accounts.normalize_label(label) or label
            data = rotation._load()
            limited = dict(data.get("limited_until") or {})
            if float(limited.get(label) or 0) <= moment:
                limited[label] = float(hold["until_epoch"])
                data["limited_until"] = limited
                rotation._save(data)
            job_id, job_name = self._hold_job(hold)
            fleet = self._fleet_report_limit(
                label, float(hold["until_epoch"]),
                evidence=str(hold.get("evidence") or "")[:200],
                job_id=job_id, job_name=job_name,
                reset_estimated=hold.get("reset_estimated"),
                reset_source=str(hold.get("reset_source") or ""),
                first_seen_epoch=float(
                    hold.get("first_seen_epoch") or 0),
                session=str((hold.get("sessions") or [""])[0]))
            try:
                self._daily_limit_hold_path().unlink()
            except OSError:
                pass
            return None, {"decision": "fleet-limit-reported",
                          "account": label, "fleet": fleet,
                          "reason": (f"{label} daily-limited until its "
                                     "anchored reset, reported "
                                     "fleet-wide; Melisa swaps to an "
                                     "open account for this host or waits "
                                     "by name")}
        real_home = Path.home()
        freebuff_accounts.ensure_profiles(self.settings.data_dir, real_home)
        unknown_identity = False
        if hold is not None:
            # Attribute ONLY to the exact profile that Dan session
            # ran under (dispatch-bound lease mirror). Unknown
            # session account = UNKNOWN identity, burn NO label --
            # never the current label: after rotation the stale
            # pane re-read marked the new current, three labels
            # off one pane (Dec 16 audit).
            current = self._session_account_label(hold, state)
            if current not in freebuff_accounts.ACCOUNT_LABELS:
                unknown_identity = True
                current = state["current"]
            else:
                pass
            if not unknown_identity:
                _signed, mtime = freebuff_accounts.credentials_stat(
                    freebuff_accounts.profile_home(
                        self.settings.data_dir, current, real_home))
                # A limit on a duplicate profile is the canonical
                # identity's limit locally too.
                _duplicates = freebuff_accounts.duplicate_map(
                    freebuff_accounts.dell_identity_fingerprints(
                        self.settings.data_dir, real_home))
                freebuff_accounts.note_limit(
                    state, _duplicates.get(current, current),
                    until_epoch=hold["until_epoch"], now=moment,
                    evidence=hold.get("evidence", ""),
                    credentials_mtime=mtime)
                # The limit is the account's, not this host's:
                # report it fleet-wide, anchored at first
                # detection, so no other device leases the capped
                # label until the reset.
                job_id, job_name = self._hold_job(hold)
                self._fleet_report_limit(
                    current, float(hold["until_epoch"]),
                    evidence=str(hold.get("evidence") or "")[:200],
                    job_id=job_id, job_name=job_name,
                    reset_estimated=hold.get("reset_estimated"),
                    reset_source=str(hold.get("reset_source") or ""),
                    first_seen_epoch=float(
                        hold.get("first_seen_epoch") or 0),
                    session=str((hold.get("sessions") or [""])[0]))
        rotation = freebuff_accounts.rotation_decision(
            state, data_dir=self.settings.data_dir, real_home=real_home,
            binary=self.binary(), now=moment)
        if unknown_identity:
            rotation = {**rotation,
                        "decision": "limit-unknown-identity",
                        "reason": ("daily-limit pane with no recorded "
                                   "session account; identity "
                                   "UNKNOWN, no account label marked "
                                   "limited; " + str(
                                       rotation.get("reason") or ""))}
            # Hold clears: seen ledger prevents stale re-anchor.
            try:
                self._daily_limit_hold_path().unlink()
            except OSError:
                pass
            try:
                freebuff_accounts.save_state(
                    self.settings.data_dir, state)
            except OSError:
                pass
            return None, rotation
        try:
            freebuff_accounts.save_state(self.settings.data_dir, state)
        except OSError:
            pass
        if rotation["decision"] in ("switched", "manual-swap-detected",
                                    "current-open") \
                and rotation.get("signed_in"):
            if hold is not None:
                try:
                    self._daily_limit_hold_path().unlink()
                except OSError:
                    pass
            return None, rotation
        if hold is not None:
            hold = {**hold, "reason": hold["reason"] + "; " + rotation["reason"]}
            return hold, rotation
        # No daily-limit hold, but no usable signed-in account either:
        # gate the pull by name instead of ordering Dan into a login
        # screen / a limited slot and burning the one-list entry.
        return {"decision": rotation["decision"],
                "until_epoch": float(rotation.get("until_epoch") or moment),
                "reason": rotation.get("reason") or rotation["decision"]}, rotation

    def _live_pane_sightings(self, run=None, scrollback=False):
        """This host's (fb-j session, pane text) sightings, read-only.

        Cached 15s when no runner is injected: one serve cycle asks for
        sightings from the sweep, takeover, daily-limit, slot-truth and
        working-floor passes, and re-capturing every pane each time was
        a Dell heat driver. A fresh cycle still re-reads live panes.
        """
        if run is None:
            at, cached = self._sightings_cache
            if cached and float(self.clock()) - at < 15.0:
                return list(cached)
        try:
            from curator_team.manager import SubprocessRunner

            runner = run if run is not None else SubprocessRunner().run
            listed = runner(("tmux", "-L", "cos-test", "list-sessions", "-F", "#{session_name}"), timeout=10)
            out = str(getattr(listed, "stdout", "") or "")
            if not getattr(listed, "ok", getattr(listed, "returncode", 1) == 0):
                return []
            sightings = []
            for name in out.splitlines():
                name = name.strip()
                if not name.startswith("fb-j-"):
                    continue
                argv = ("tmux", "-L", "cos-test", "capture-pane", "-p")
                if scrollback:
                    # ETA lines scroll off the visible pane
                    # (Dec 15 22:41 PT); state detection keeps
                    # the visible pane only.
                    argv += ("-S", "-200")
                cap = runner(argv + ("-t", name), timeout=10)
                if getattr(cap, "ok", getattr(cap, "returncode", 1) == 0):
                    sightings.append((name, str(getattr(cap, "stdout", "") or "")))
            if run is None:
                self._sightings_cache = (float(self.clock()), list(sightings))
            return sightings
        except Exception:
            return []

    def _working_pane_sessions(self, host: str) -> list:
        """Sessions whose pane reads working right now; never raises.

        Injected sightings win (tests). On a real local-sweep host the
        panes are read live; a coordinator with an injected session
        probe is a test/other-host lane and reads no real tmux.
        """
        try:
            if self._pane_sightings is not None:
                sightings = list(self._pane_sightings() or [])
            elif host in LOCAL_SWEEP_HOSTS and self._session_probe is None:
                sightings = self._live_pane_sightings()
            else:
                return []
            from curator_team.takeover_ack import KIND_WORKING, classify_pane

            return [str(session) for session, text in sightings
                    if classify_pane(text).kind == KIND_WORKING]
        except Exception:
            return []

    def _slot_cap(self, host: str | None = None,
                  observed: int | None = None) -> int:
        """This device's effective Dan slot cap (dynamic).

        Base floor, raised by team.max_worktrees when this host's
        config adds a slot, raised again by the cap Melisa learned
        from observed building seats. Vincent Dec 16 02:16 PT:
        Surface building 4 against cap 3 -- the added slot is
        Melisa's to add to the Dan slots, tiles and refill alike.
        """
        name = str(host or self._host()).lower()
        configured = None
        if (str(getattr(self.settings, "host", "") or "").lower() == name
                and getattr(self.settings, "max_worktrees_explicit", False)):
            configured = getattr(self.settings, "max_worktrees", None)
        try:
            return melisa_pull.effective_cap(
                name, configured=configured,
                data_dir=getattr(self.settings, "data_dir", None),
                observed=observed)
        except Exception:
            return {"mac": 3, "dell": 2, "surface": 3}.get(name, 0)

    def _observe_slot_cap(self, host: str, building: int) -> int:
        """Persist a proven added slot; return the effective cap."""
        name = str(host or self._host()).lower()
        configured = None
        if (str(getattr(self.settings, "host", "") or "").lower() == name
                and getattr(self.settings, "max_worktrees_explicit", False)):
            configured = getattr(self.settings, "max_worktrees", None)
        return melisa_pull.observe_capacity(
            name, building, configured=configured,
            data_dir=getattr(self.settings, "data_dir", None),
            source="melisa distinct building seats")

    def seat_snapshot(self, host: str | None = None) -> dict:
        lock = getattr(self, "_seat_snapshot_lock", None)
        if lock is None:
            return self._seat_snapshot_locked(host)
        with lock:
            return self._seat_snapshot_locked(host)

    def _seat_snapshot_locked(self, host: str | None = None) -> dict:
        """Melisa's seats on this host right now, named (Dec 15 revamp).

        The dashboard Live jobs card is Melisa's slots, so the seat list
        comes from the same slot truth her pull uses -- live records with
        evidence, union working panes -- never from cross-host store sync
        (stale 24h/50h on Dec 15 while both hosts answered). A failure is
        UNKNOWN seats, never empty seats.
        """
        name = str(host or self._host()).lower()
        cap = self._slot_cap(name)
        try:
            jobs = list(self.store.all())
            truth = melisa_pull.slot_truth(
                jobs, host=name, claims=self.claims,
                session_alive=self._session_evidence,
                pane_working=self._pane_working,
            )
        except Exception as exc:
            return {"host": name, "cap": cap, "used": None, "seats": [],
                    "unknown": True,
                    "reason": f"seat truth unreadable: {type(exc).__name__}"}
        seats: list[dict] = []
        seen: set[str] = set()
        for row in truth.get("live") or []:
            key = str(row.get("job_id") or row.get("task_id") or "")
            if not key or key in seen:
                continue
            seen.add(key)
            seats.append({
                "job_id": str(row.get("job_id") or ""),
                "task_id": str(row.get("task_id") or ""),
                "name": str(row.get("name") or ""),
                "state": "building",
            })
        # A working pane holds a seat whatever its record reads.
        by_job = {str(getattr(j, "job_id", "") or ""): j for j in jobs}
        try:
            sessions = sorted(set(self._live_working_panes())
                              | set(self._working_pane_sessions(name)))
        except Exception:
            sessions = []
        for session in sessions:
            job_id = session[3:] if session.startswith("fb-") else session
            if not job_id or job_id in seen:
                continue
            seen.add(job_id)
            record = by_job.get(job_id)
            spec = getattr(record, "spec", None) or {}
            seats.append({
                "job_id": job_id,
                "task_id": str(spec.get("task_id") or ""),
                "name": str(getattr(record, "display_name", "")
                            or getattr(record, "name", "")
                            or spec.get("title") or ""),
                "state": "building",
            })
        seats.sort(key=lambda r: (r["name"].lower(), r["job_id"]))
        # Orphan Dan surfacing: a live pane that is not a building
        # seat is named with its age, never hidden behind empty
        # tiles (Mac 03:27 orphan, ~7.7h, audit Dec 16 11:07).
        orphan_panes = []
        pane_count = None
        try:
            all_panes = self._live_panes_or_none()
        except Exception:
            all_panes = None
        if all_panes is not None:
            pane_count = len(all_panes)
            seated_ids = {str(r.get("job_id") or "") for r in seats}
            for session in all_panes:
                job_id = session[3:] if session.startswith("fb-") else session
                if job_id in seated_ids:
                    continue
                record = by_job.get(job_id)
                spec = getattr(record, "spec", None) or {}
                orphan_panes.append({
                    "session": session, "job_id": job_id,
                    "task_id": str(spec.get("task_id") or ""),
                    "name": str(getattr(record, "display_name", "")
                                or getattr(record, "name", "")
                                or spec.get("title") or ""),
                    "age_seconds": self._session_age_seconds(session),
                    "state": "orphan-not-building",
                })
        self._attach_dan_eta(seats, name)
        # Distinct building seats past the cap prove the device can
        # work the added slot: Melisa learns it, tiles expand, and
        # refill fills it next time a seat frees.
        cap = self._observe_slot_cap(name, len(seats))
        try:
            base_cap = melisa_pull.device_cap(name)
        except Exception:
            base_cap = cap
        return {"host": name, "cap": cap, "base_cap": base_cap,
                "added_slots": max(0, cap - base_cap),
                "used": len(seats),
                "seats": seats, "unknown": False, "reason": "",
                "orphan_panes": orphan_panes,
                "pane_count": pane_count}

    def _attach_dan_eta(self, seats: list, host: str) -> None:
        """Attach Dan's own stated ETA to each building seat.

        Vincent Dec 15 22:37-22:38 PT: the ETA Dan gives before the
        job starts, updated each time he responds, shows on his slot
        tile next to Working. Source is Dan's own `ETA: Nm` line in
        his pane, captured with scrollback (-S -200, Dec 15 22:41
        PT) so the line is not lost when it scrolls off the visible
        pane; Surface reads its session log tail. No line captured
        yet means eta_minutes None -- the tile reads ETA pending
        (with the plain age of the ask when one was sent), never a
        fabricated number. Never raises: ETA capture must not break
        seat truth.
        """
        try:
            if self._pane_sightings is not None:
                sightings = dict(self._pane_sightings() or [])
            elif host != "surface" and os.name != "nt":
                sightings = dict(self._live_pane_sightings(scrollback=True))
            else:
                sightings = {}
        except Exception:
            sightings = {}
        for seat in seats:
            seat["eta_minutes"] = None
            seat["eta_age_seconds"] = None
            seat["eta_asked_age_seconds"] = None
            seat["eta_initial_minutes"] = None
            seat["eta_elapsed_seconds"] = None
            job_id = str(seat.get("job_id") or "")
            if not job_id:
                continue
            try:
                text = sightings.get(f"fb-{job_id}")
                if host != "surface" and os.name != "nt":
                    # Direct scrollback capture with the resolved
                    # tmux binary (launchd PATH has no bare tmux,
                    # live Dec 15 22:44 PT), even when a visible-pane
                    # sighting exists: the ETA line may have
                    # scrolled off it.
                    from curator_team.manager import TMUX_SOCKET

                    tmux = shutil.which("tmux") or next(
                        (c for c in ("/opt/homebrew/bin/tmux",
                                     "/usr/local/bin/tmux",
                                     "/usr/bin/tmux")
                         if os.path.exists(c)), "tmux")
                    cap = subprocess.run(
                        [tmux, "-L", TMUX_SOCKET, "capture-pane", "-p",
                         "-S", "-200", "-t", f"fb-{job_id}"],
                        capture_output=True, text=True, timeout=10,
                        check=False)
                    if cap.returncode == 0 and cap.stdout:
                        text = cap.stdout
                if text is None and (host == "surface" or os.name == "nt"):
                    log = (Path(self.settings.data_dir) / "sessions"
                           / f"fb-{job_id}.log")
                    with log.open("rb") as fh:
                        fh.seek(0, 2)
                        fh.seek(max(0, fh.tell() - 131072))
                        text = fh.read().decode("utf-8", "replace")
                minutes = dan_eta.parse_latest_eta(text)
                entry = dan_eta.record_eta(
                    self.settings.data_dir, job_id, minutes,
                    now=float(self.clock()))
                asked = dan_eta.asked_age_seconds(
                    self.settings.data_dir, job_id,
                    now=float(self.clock()))
                if asked is not None:
                    seat["eta_asked_age_seconds"] = asked
                if entry is not None:
                    seat["eta_minutes"] = entry["minutes"]
                    seat["eta_age_seconds"] = entry["age_seconds"]
                    seat["eta_initial_minutes"] = entry.get(
                        "initial_minutes")
                    seat["eta_elapsed_seconds"] = entry.get(
                        "elapsed_seconds")
            except Exception:
                continue


    def _live_pane_texts(self, run=None):
        """This host's fb-j pane texts (read-only sight for the hold)."""
        return [text for _session, text in self._live_pane_sightings(run=run)]

    def binary(self) -> str:
        """The Freebuff binary this device's Dan start uses (team config first)."""
        return melisa_pull.configured_binary(self.settings)

    def freebuff_account_status(self) -> dict:
        """Dec 14 2026: the six-account rotation truth Melisa owns.

        Enrolled/open/limited per profile label only; no email, token or
        password is ever read. ``login_command`` is the secure-entry command
        Vincent runs himself for a profile that is not signed in yet.
        """
        rotation = freebuff_accounts.rotation_from_settings(
            self.settings, clock=self.clock
        )
        status = rotation.status()
        status["host"] = self._host()
        # Dell lease track state, when this host opted in: labels only.
        lease_state = self._accounts_state()
        if lease_state is not None:
            status["lease"] = freebuff_accounts.status(
                lease_state, data_dir=self.settings.data_dir,
                real_home=Path.home(), binary=self.binary(),
                now=float(self.clock()),
            )
        # Fleet truth (Dec 16 2026): open / leased-here / leased-by
        # (owner host + holder count) / limited-til / not-enrolled-here
        # per label plus the waiting count, from the one Mac-hosted
        # authority. Cached briefly; an unreachable bridge is named,
        # never read as zero waiting.
        if self._fleet_active():
            at, cached = getattr(self, "_fleet_status_cache", (0.0, None))
            if cached is None or float(self.clock()) - at >= 10.0:
                facts = self._account_candidates()
                try:
                    cached = self._fleet_authority().peek(
                        host=self._host(), enrolled=facts["enrolled"],
                        candidates=facts["candidates"],
                        identities=facts.get("identities"))
                except Exception as exc:
                    cached = {"labels": [], "leases": [], "limits": {},
                              "waiting": [], "waiting_count": None,
                              "error": (f"fleet lease authority "
                                        f"unreachable "
                                        f"({type(exc).__name__})")}
                self._fleet_status_cache = (float(self.clock()), cached)
            status["fleet"] = cached
            status["waiting_count"] = cached.get("waiting_count")
            if cached.get("duplicates"):
                status["duplicates"] = cached["duplicates"]
            by_label = {row.get("label"): row
                        for row in cached.get("labels") or []}
            for row in list(status.get("accounts") or []) + list(
                    (status.get("lease") or {}).get("accounts") or []):
                fleet_row = by_label.get(
                    fleet_accounts.normalize_label(row.get("account")))
                if fleet_row:
                    row["fleet_state"] = fleet_row["state"]
                    if fleet_row.get("duplicate_of"):
                        # Duplicate profile: never open/a spare, named
                        # plainly with its canonical label.
                        row["open"] = False
                        if not row.get("duplicate_of"):
                            row["duplicate_of"] = \
                                fleet_row["duplicate_of"]
                        if not row.get("canonical_account"):
                            row["canonical_account"] = fleet_row.get(
                                "canonical_label") or ""
                        row["reason"] = fleet_row["reason"]
                    row["leased_by"] = fleet_row["leased_by"]
                    row["fleet_owner_host"] = \
                        fleet_row.get("owner_host") or ""
                    row["fleet_holder_count"] = int(
                        fleet_row.get("holder_count") or 0)
                    row["fleet_limited_until"] = \
                        fleet_row["limited_until"]
                    row["fleet_reason"] = fleet_row["reason"]
        return status

    def dan_start_argv(self, worktree=None, extra_args=()) -> list[str]:
        """The one Dan start argv, with the config binary wired and checked.

        A configured binary that is not executable raises
        :class:`MelisaPullError` by name before any pane is opened, so no start
        can fall back to a bare ``freebuff`` and burn 240 seconds of empty
        panes.
        """
        try:
            return melisa_pull.dan_start_argv(
                self.settings, extra_args=extra_args, worktree=worktree
            )
        except melisa_pull.MelisaPullError as exc:
            raise MelisaLaunchError(str(exc)) from None

    def claim(self, job_id: str, *, host: str | None = None) -> dict:
        """Claim one job for this device, or refuse it by name."""
        return self.claims.claim(str(job_id), host=str(host or self._host()).lower())

    def release(self, job_id: str, *, host: str | None = None) -> dict:
        """Release this device's claim on one job; another device's is kept."""
        return self.claims.release(str(job_id), host=str(host or self._host()).lower())

    def _sweep_claims(self):
        """The launch claims this host's panes are named in (job 466)."""
        from curator_team.launch_claim import LaunchClaimStore

        return LaunchClaimStore(Path(self.store.directory) / "claims")

    def _sweep_journal(self, journal=None):
        """The one journal a local sweep is named in (job 466)."""
        if journal is not None:
            return journal
        from curator_team.online import CycleJournal

        return CycleJournal(Path(self.settings.data_dir) / LOCAL_SWEEP_JOURNAL_NAME)

    def _record_local_sweep(self, host: str, outcome: dict, journal=None) -> None:
        """Write one named journal line; a journal failure is named, not raised."""
        try:
            self._sweep_journal(journal).record(
                {
                    "kind": "melisa-sweep",
                    "phase": "local_orphan_sweep",
                    "host": host,
                    "outcome": outcome.get("outcome"),
                    "socket_dir": outcome.get("socket_dir"),
                    "stopped": list(outcome.get("stopped") or []),
                    "skipped": list(outcome.get("skipped") or []),
                    "unreadable": list(outcome.get("unreadable") or []),
                    "deferred": list(outcome.get("deferred") or []),
                    "entries": list(outcome.get("named") or []),
                    "reason": outcome.get("reason"),
                }
            )
        except Exception as exc:
            outcome["journal_problem"] = (
                f"the local sweep journal could not be written "
                f"({type(exc).__name__}: {exc})"
            )

    def reap_local_orphans(
        self,
        *,
        run=None,
        claims=None,
        socket_dir=None,
        deadline=None,
        clock=None,
        journal=None,
    ) -> dict:
        """Job 466: reap THIS host's own orphan ``fb-j`` sessions, named.

        Job 458 taught ``clearing.sweep_leaked_sessions`` to reap a session whose
        job record is terminal, interrupted or folded once its worktree is gone,
        no live claim names it and its pane is idle or shows Freebuff's
        concurrent-session takeover prompt. Only the Mac online loop called it,
        so the Dell's three orphans (``fb-j-804fe4dc5aba``, ``fb-j-af9dd0da57bb``,
        ``fb-j-f21dbc04efa7``) stayed alive with nothing building and held the
        Dell's Freebuff concurrent slots.

        A Dell or Surface Melisa is the only process that sees its own panes, so
        it runs the same sweep on its own host. The pass is bounded (one
        deadline, ``LOCAL_SWEEP_SECONDS`` by default), always applies (a dry run
        never runs in production), and is written to one named journal line. A
        sweep that fails is named and returns; it never raises, so the pull that
        follows always proceeds.
        """
        clock = clock or self.clock
        host = self._host()
        if host not in LOCAL_SWEEP_HOSTS:
            return {
                "host": host,
                "outcome": "not-this-host",
                "ran": False,
                "stopped": [],
                "skipped": [],
                "unreadable": [],
                "deferred": [],
                "named": [],
                "reason": (
                    f"the {host} does not run its own local sweep; its online "
                    "loop's clearing pass sweeps its panes"
                ),
            }
        from curator_team.clearing import sweep_leaked_sessions, tmux_socket_dir
        from curator_team.manager import SubprocessRunner

        directory = Path(socket_dir) if socket_dir is not None else tmux_socket_dir()
        moment = float(clock())
        bound = float(deadline) if deadline is not None else moment + LOCAL_SWEEP_SECONDS
        try:
            report = sweep_leaked_sessions(
                run=run if run is not None else SubprocessRunner(),
                jobs=self.store,
                claims=claims if claims is not None else self._sweep_claims(),
                socket_dir=directory,
                now=moment,
                dry_run=False,
                deadline=bound,
                clock=clock,
            )
        except Exception as exc:
            outcome = {
                "host": host,
                "outcome": "failed",
                "ran": False,
                "socket_dir": str(directory),
                "stopped": [],
                "skipped": [],
                "unreadable": [],
                "deferred": [],
                "named": [],
                "reason": (
                    f"the local orphan sweep failed "
                    f"({type(exc).__name__}: {exc}); the pull continues and no "
                    "session is reaped"
                ),
            }
            self._record_local_sweep(host, outcome, journal)
            return outcome
        outcome = {
            "host": host,
            "outcome": "swept",
            "ran": True,
            "socket_dir": report.socket_dir,
            "at": report.observed_at,
            "stopped": [entry.session for entry in report.stopped],
            "skipped": [entry.session for entry in report.skipped],
            "unreadable": list(report.unreadable),
            "deferred": list(report.deferred),
            "named": [entry.to_dict() for entry in report.entries],
            "reason": report.summary(),
        }
        self._record_local_sweep(host, outcome, journal)
        return outcome

    def clear_concurrent_takeovers(
        self,
        *,
        reaped=None,
        run=None,
        pane=None,
        ack=None,
        verify=None,
        free_slot=None,
        ledger=None,
        clock=None,
    ) -> dict:
        """Job 473: ack a dispatched Dan stuck on the takeover prompt, once.

        The pass reads this host's own panes through the same tmux session the
        manager starts (``fb-<job>`` on ``TMUX_SOCKET``). The host's orphan reap
        runs first; an injected ``reaped`` carries the sweep this cycle already
        ran, so no socket is opened twice. A pane this host cannot see is named
        ``sight_limited`` and no key is sent - an SSH session's pane is never
        guessed at.

        One Enter is sent per dispatch attempt and the ledger remembers it, so
        a second cycle inside the same attempt sends nothing. A working,
        idle-prompt or picker pane and a terminal or folded record are named
        and left alone. A prompt that survives the bounded window becomes the
        named terminal ``concurrent_limit`` blocker with a backoff, the slot is
        freed and the job is never counted as building.
        """
        from curator_team.manager import SubprocessRunner
        from curator_team.online import CycleJournal
        from curator_team.takeover_ack import (
            AcknowledgementLedger,
            clear_concurrent_takeovers,
            tmux_takeover_ack,
            tmux_takeover_probe,
        )

        clock = clock or self.clock
        runner = run if run is not None else SubprocessRunner()
        host = self._host()
        pane_probe = pane if pane is not None else (
            lambda job_id: tmux_takeover_probe(runner.run, job_id)
        )
        ack_send = ack if ack is not None else (
            lambda job_id: tmux_takeover_ack(runner.run, job_id)
        )
        book = ledger if ledger is not None else AcknowledgementLedger(
            Path(self.store.directory) / "takeover-acks"
        )
        if free_slot is None:
            def free_slot(job_id):
                # A slot frees on the store's own proof (a dead manager) or it
                # stays named held. The claim follows the same answer.
                # Dec 13 22:59 PT: a job already named blocked/terminal by
                # the takeover pass frees its slot even if its manager is
                # still polling the dead pane (589 held Mac at 2/3 working
                # while history said freed); the worktree stays preserved.
                try:
                    freed = bool(self.store.reclaim_dead_slot(job_id))
                except Exception:
                    freed = False
                if not freed:
                    try:
                        record = self.store.load(job_id)
                        if str(getattr(record, "state", "")) in {
                            "blocked", "failed", "cancelled", "interrupted",
                        }:
                            freed = bool(
                                self.store.release_slot(job_id, "terminal")
                            )
                    except Exception:
                        pass
                try:
                    self.claims.release(job_id, host=host)
                except Exception:
                    pass
                return freed
        outcome = clear_concurrent_takeovers(
            jobs=self.store,
            pane=pane_probe,
            ack=ack_send,
            verify=verify,
            ledger=book,
            reaped=reaped,
            free_slot=free_slot,
            audit=self.audit.record if self.audit is not None else None,
            now=float(clock()),
            host=host,
            verify_attempts=TAKEOVER_VERIFY_ATTEMPTS,
            verify_pause=TAKEOVER_VERIFY_PAUSE_SECONDS,
            clock=clock,
        )
        # Dec 13 23:00 PT terminal-slot sweep: a job already named
        # blocked/terminal (589 concurrent_limit) is skipped by the
        # takeover pass forever (not ACTIVE), so its live slot was never
        # re-freed and Mac stayed 2/3 working. Release live slots of
        # this host's terminal records; worktrees stay preserved/held.
        terminal_freed = []
        try:
            for record in self.store.all():
                if str(getattr(record, "state", "")) not in {
                    "blocked", "failed", "cancelled", "interrupted",
                }:
                    continue
                if str(getattr(record, "build_host", "") or "").lower() not in {
                    "", host.lower(),
                }:
                    continue
                try:
                    claim = self.store.load_slot(record.job_id)
                except Exception:
                    continue
                if getattr(claim, "state", "") != "live":
                    continue
                if free_slot(record.job_id):
                    terminal_freed.append(record.job_id)
        except Exception:
            pass
        if terminal_freed:
            outcome["terminal_slots_freed"] = terminal_freed
        try:
            path = Path(self.settings.data_dir) / TAKEOVER_JOURNAL_NAME
            CycleJournal(path).record(
                {
                    "kind": "melisa-takeover",
                    "phase": "concurrent_takeover_ack",
                    "host": host,
                    "acked": list(outcome.get("acked") or []),
                    "verified": list(outcome.get("verified") or []),
                    "blocked": list(outcome.get("blocked") or []),
                    "sight_limited": list(outcome.get("sight_limited") or []),
                    "reaped": outcome.get("reaped"),
                    "entries": list(outcome.get("entries") or []),
                    "reason": outcome.get("reason"),
                }
            )
        except Exception as exc:
            outcome["journal_problem"] = (
                f"the takeover journal could not be written "
                f"({type(exc).__name__}: {exc})"
            )
        return outcome

    def reap_sightless_idle_done(self, *, host=None, processes=None,
                                 terminate=None) -> list:
        """Melisa ends her own idle-done Dan on the sightless lane.

        Windows only: a dispatched job with sightless idle-done proof
        (quiet session log, idle prompt, git-clean worktree -- work
        saved) has its Dan process ended by Melisa's order so the
        manager harvests, the slot/claim release, and the pull refills
        with a distinct task. Dan is identified strictly as a
        freebuff.exe descendant of the job's live slot-claim manager
        pid in this session; the terminal-command-broker child is not
        a Dan and is never counted or targeted on its own. Nothing
        dirty, fresh, or unproven is touched.
        """
        name = str(host or self._host()).lower()
        if processes is None and (os.name != "nt" or name != "surface"):
            return []
        from curator_team.clearing import sightless_idle_done
        rows = processes if processes is not None else self._windows_processes()
        by_pid = {int(r.get("pid") or 0): r for r in rows}
        _children = {}
        for row in rows:
            _children.setdefault(int(row.get("ppid") or 0), []).append(
                int(row.get("pid") or 0))
        def descendants(root_pid):
            seen, stack = [], [int(root_pid)]
            while stack:
                pid = stack.pop()
                for child in _children.get(pid, []):
                    if child not in seen:
                        seen.append(child)
                        stack.append(child)
            return [by_pid[pid] for pid in seen if pid in by_pid]
        out = []
        for record in self.store.all():
            if str(getattr(record, "state", "")) not in {"dispatched", "running"}:
                continue
            if str(getattr(record, "build_host", "") or "").lower() not in {"", name}:
                continue
            evidence = sightless_idle_done(
                record.job_id, getattr(record, "worktree", "") or "",
                data_dir=self.settings.data_dir,
            )
            if not evidence:
                continue
            try:
                slot = self.store.load_slot(record.job_id)
                manager_pid = int(getattr(slot, "pid", 0) or 0)
            except Exception:
                manager_pid = 0
            dan = [
                row for row in descendants(manager_pid)
                if str(row.get("name", "")).lower() == "freebuff.exe"
                and "--terminal-command-broker" not in str(row.get("cmd", ""))
            ] if manager_pid else []
            killed = []
            for row in dan:
                pid = int(row["pid"])
                try:
                    if terminate is not None:
                        terminate(pid)
                    else:
                        subprocess.run(
                            ["taskkill", "/PID", str(pid), "/T", "/F"],
                            capture_output=True, text=True, timeout=20,
                            check=False,
                        )
                    killed.append(pid)
                except Exception:
                    pass
            if not dan:
                # Already reaped on an earlier cycle: the journal entry
                # is the persistent proof; do not churn a line per cycle
                # while the manager harvests. Live Dec 14 proof: the
                # manager does not harvest on the sightless lane -- five
                # manage processes lingered 11-36 min after their Dan
                # was reaped (idle CPU, no Dan descendant, record still
                # dispatched, slot already freed). Clean that stale
                # manage up once, by exact slot-claim pid, only while
                # it is still alive with no Dan descendant; work is
                # git-clean per the idle-done evidence above.
                try:
                    journal = (Path(self.settings.data_dir)
                               / "melisa-reap-journal.jsonl")
                    already = False
                    if journal.is_file():
                        with journal.open("rb") as _fh:
                            _fh.seek(0, 2)
                            _fh.seek(max(0, _fh.tell() - 262144))
                            already = (
                                f'"job_id": "{record.job_id}"'.encode()
                                in _fh.read())
                except Exception:
                    already = False
                if already:
                    manager_alive = bool(manager_pid) and manager_pid in by_pid
                    if not manager_alive:
                        continue
                    try:
                        if terminate is not None:
                            terminate(manager_pid)
                        else:
                            subprocess.run(
                                ["taskkill", "/PID", str(manager_pid),
                                 "/T", "/F"],
                                capture_output=True, text=True, timeout=20,
                                check=False,
                            )
                    except Exception:
                        continue
                    entry = {"job_id": record.job_id,
                             "manager_pid": manager_pid,
                             "dan_pids": [], "killed": [manager_pid],
                             "evidence": evidence["reason"],
                             "outcome": "stale-manage-cleaned"}
                    out.append(entry)
                    try:
                        from curator_team.online import CycleJournal
                        CycleJournal(
                            Path(self.settings.data_dir)
                            / "melisa-reap-journal.jsonl"
                        ).record({"kind": "melisa-reap", "host": name,
                                  **entry})
                    except Exception:
                        pass
                    continue
            entry = {"job_id": record.job_id, "manager_pid": manager_pid,
                     "dan_pids": [int(r["pid"]) for r in dan],
                     "killed": killed, "evidence": evidence["reason"],
                     "outcome": "reaped" if killed else "idle-done-no-dan-found"}
            out.append(entry)
            try:
                from curator_team.online import CycleJournal
                CycleJournal(
                    Path(self.settings.data_dir) / "melisa-reap-journal.jsonl"
                ).record({"kind": "melisa-reap", "host": name, **entry})
            except Exception:
                pass
        return out

    _windows_processes_cache = (0.0, [])

    @classmethod
    def _windows_processes(cls) -> list:
        """One bounded CIM read: pid/ppid/name/cmd for this host.

        Cached 20s process-wide (Dec 16 14:03 PT Surface: serve
        cycle 83-516s, producer 16-44s; every reap pass re-ran a
        full PowerShell CIM enumeration of every process, and the
        10s seat publisher competed with the cycle). One scan now
        serves reap/lease/manage passes inside the window; a kill
        target is still exact-pid from that scan.
        """
        at, cached = cls._windows_processes_cache
        if cached and time.time() - at < 20.0:
            return list(cached)
        script = (
            "Get-CimInstance Win32_Process | ForEach-Object { "
            "[pscustomobject]@{pid=$_.ProcessId;ppid=$_.ParentProcessId;"
            "name=$_.Name;cmd=$_.CommandLine} } | ConvertTo-Json -Compress"
        )
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                capture_output=True, text=True, timeout=30, check=False,
            )
            import json as _json
            rows = _json.loads(out.stdout or "[]")
            rows = rows if isinstance(rows, list) else [rows]
            cls._windows_processes_cache = (time.time(), list(rows))
            return rows
        except Exception:
            return []

    def _live_manage_task_ids(self) -> list:
        """Task ids with a live ``curator_team.cli manage`` on this host.

        Dec 15 2026 Surface resume: Melisa adopted three interrupted
        strands (701/725/735) whose manages were still working/gating,
        but slot_truth counts only dispatched/running records and
        Surface has no tmux panes to count, so she pulled 712/727/708/
        728 on top -- 6 manages / 4 Dan against cap 3. A live manage
        holds a slot whatever its record reads. Never raises; an
        unreadable scan answers [] and the other evidence governs.
        Test isolation mirrors counted_panes: injected pane/session
        probes mean no real process scan unless manage_processes was
        injected explicitly.
        """
        try:
            if self._manage_processes is not None:
                rows = list(self._manage_processes() or [])
            elif self._pane_sightings is not None or \
                    self._session_probe is not None:
                return []
            else:
                cached_at, cached = self._manage_scan_cache
                if time.time() - cached_at < 20:
                    return list(cached)
                if os.name == "nt":
                    rows = self._windows_processes()
                else:
                    out = subprocess.run(
                        ["ps", "-axo", "pid=,command="],
                        capture_output=True, text=True, timeout=15,
                        check=False)
                    rows = []
                    for line in (out.stdout or "").splitlines():
                        parts = line.strip().split(None, 1)
                        if len(parts) == 2:
                            rows.append({"pid": parts[0], "cmd": parts[1]})
            import re as _re
            found = []
            for row in rows:
                if isinstance(row, dict):
                    cmd = str(row.get("cmd") or row.get("CommandLine") or "")
                    pid = row.get("pid") or row.get("ProcessId") or 0
                else:
                    cmd, pid = str(row or ""), 0
                try:
                    if int(pid) == os.getpid():
                        continue
                except (TypeError, ValueError):
                    pass
                match = _re.search(
                    r"curator_team\.cli\s+manage\s+"
                    r"([A-Za-z0-9][A-Za-z0-9_-]*)", cmd)
                if match and match.group(1) not in found:
                    found.append(match.group(1))
            if self._manage_processes is None:
                self._manage_scan_cache = (time.time(), list(found))
            return sorted(found)
        except Exception:
            return []

    def _dispatch_state(self) -> dict:
        """Shared Queue dispatch toggle, read before any claim.

        Mac reads the toggle file beside the one list; Dell/Surface
        read it over the signed bridge (mirrored locally, so a Mac
        outage keeps a seen stop in force and an unseen state stops
        fail-closed by name). Any read failure stops fail-closed:
        a stop order must never lapse because its record broke.
        """
        try:
            if self._host() == "mac" or not one_list.enabled():
                return one_list.dispatch_state(self.settings.data_dir)
            return self._one_list().dispatch_state()
        except Exception as exc:
            return {"enabled": False, "changed_by": "",
                    "changed_at": "",
                    "reason": (f"dispatch toggle unreadable "
                               f"({type(exc).__name__}: {exc}); "
                               "stopped fail-closed"),
                    "source": "unknown"}

    def _dispatch_hold(self):
        """Owner stop / limbo: no new takes; reaps still run.

        melisa-dispatch-hold.json {active, reason, allow_task_ids} is
        the proof-only lane. limbo.json is handled separately by
        _limbo_active (routed Melisa proof still dispatchable), so it
        is not folded into this hold. Unreadable hold fails closed.
        """
        path = Path(self.settings.data_dir) / DISPATCH_HOLD_NAME
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"active": True, "allow_task_ids": [],
                    "reason": f"dispatch hold unreadable ({exc}); "
                              "fail closed, no Dan ordered"}
        if not isinstance(raw, dict) or raw.get("active") is not True:
            return None
        allow = [str(x) for x in raw.get("allow_task_ids") or [] if str(x)]
        return {"active": True, "allow_task_ids": allow,
                "reason": str(raw.get("reason") or "dispatch hold")[:300]}

    def reap_dead_slots(self, *, host=None, processes=None, now=None) -> list:
        """Free a slot whose manager is dead and heartbeat is stale (all hosts).

        Dec 15 live: job 698 gate tests_failed, manager exited, slot
        still live and record dispatched, so the slot counted full.
        Manager pid dead + heartbeat stale + session log quiet means
        nobody drives it: record interrupted (work/commits preserved),
        slot/claim/account lease released, refill next pull. Bounded.

        Job 749 (Mac 18:48-18:56 PT): a manager died with a stale heartbeat
        while its running record still held a slot (silent drain to 1/3).
        The same proof now centres every host: the settle names the cause
        ``manager_dead_heartbeat_stale`` and releases slot, claims and the
        account lease so the same slice reopens once, never draining beside
        unproven gates.
        """
        name = str(host or self._host()).lower()
        if name not in LOCAL_SWEEP_HOSTS:
            return []
        rows = None
        if processes is not None:
            rows = processes
        elif os.name == "nt" and name == "surface":
            rows = self._windows_processes()
        alive = {int(r.get("pid") or 0) for r in rows} if rows is not None else None
        moment = float(now if now is not None else self.clock())
        try:
            live_manage_ids = set(self._live_manage_task_ids())
        except Exception:
            live_manage_ids = set()
        out = []
        for record in self.store.all():
            if len(out) >= 3:
                break
            if str(getattr(record, "state", "")) not in {"dispatched", "running"}:
                continue
            if str(getattr(record, "build_host", "") or "").lower() not in {"", name}:
                continue
            spec = getattr(record, "spec", None) or {}
            task_id = str(spec.get("task_id") or "") if isinstance(spec, dict) else ""
            if task_id and task_id in live_manage_ids:
                continue
            try:
                slot = self.store.load_slot(record.job_id)
                manager_pid = int(getattr(slot, "pid", 0) or 0)
                heartbeat = str(getattr(slot, "heartbeat_at", "") or "")
            except Exception:
                continue
            if not manager_pid:
                continue
            if alive is not None:
                manager_dead = manager_pid not in alive
            else:
                try:
                    from curator_team.store import process_alive
                    manager_dead = not process_alive(manager_pid)
                except Exception:
                    manager_dead = False
            if not manager_dead:
                continue
            try:
                from datetime import datetime as _dt
                hb_age = moment - _dt.fromisoformat(
                    heartbeat.replace("Z", "+00:00")).timestamp()
            except Exception:
                hb_age = 9999.0
            if hb_age < 45:
                continue
            log = (Path(self.settings.data_dir) / "sessions"
                   / f"fb-{record.job_id}.log")
            if log.is_file() and moment - log.stat().st_mtime < 30:
                continue
            try:
                if self._pane_working(record.job_id) is True:
                    continue
            except Exception:
                pass
            detail = (
                "dead-slot reap (manager_dead_heartbeat_stale): manager pid "
                f"{manager_pid} dead, heartbeat {hb_age:.0f}s stale, no working "
                "pane/session, session log quiet; work preserved, claims and "
                "slot freed, same task reopens once"
            )
            try:
                record.note("interrupted", "melisa", detail)
                self.store.save(record)
            except Exception:
                pass
            try:
                self.store.release_slot(record.job_id, "dead")
            except Exception:
                pass
            for claim_id in {task_id, record.job_id}:
                if claim_id:
                    try:
                        self.claims.release(claim_id, host=name)
                    except Exception:
                        pass
            if task_id:
                try:
                    self._release_account_lease(task_id)
                except Exception:
                    pass
            entry = {"job_id": record.job_id, "task_id": task_id,
                     "manager_pid": manager_pid,
                     "outcome": "dead-slot-reaped",
                     "cause": "manager_dead_heartbeat_stale",
                     "evidence": detail}
            out.append(entry)
            try:
                from curator_team.online import CycleJournal
                CycleJournal(Path(self.settings.data_dir)
                             / "melisa-reap-journal.jsonl").record(
                    {"kind": "melisa-reap", "host": name, **entry})
            except Exception:
                pass
        return out

    def reap_session_not_ready(self, *, host=None, kill_session=None,
                               now=None) -> list:
        """Job 749: reap a launch-dead (session_not_ready) strand, free slot.

        A job whose latest report ended ``session_not_ready`` (the prompt
        never started; adopt-strand resumes included) is not building,
        whatever its state reads. With no live manage and no working pane,
        kill the dead pane if present, release its claims and account lease,
        and settle the record interrupted with the named cause so the same
        slice reopens once in this or the next cycle.
        """
        name = str(host or self._host()).lower()
        if name not in LOCAL_SWEEP_HOSTS:
            return []
        try:
            live_manage_ids = set(self._live_manage_task_ids())
        except Exception:
            live_manage_ids = set()
        out = []
        for record in self.store.all():
            if len(out) >= 3:
                break
            if str(getattr(record, "build_host", "") or "").lower() not in {"", name}:
                continue
            spec = getattr(record, "spec", None) or {}
            task_id = str(spec.get("task_id") or "") if isinstance(spec, dict) else ""
            if task_id and task_id in live_manage_ids:
                continue
            outcome = ""
            for report in reversed(list(getattr(record, "reports", None) or ())):
                if isinstance(report, dict):
                    outcome = str(report.get("outcome") or report.get("status")
                                  or "").strip().lower()
                    if outcome:
                        break
            if outcome != "session_not_ready":
                continue
            state = str(getattr(record, "state", "") or "")
            session = f"fb-{record.job_id}"
            try:
                if self._pane_working(record.job_id) is True:
                    continue
            except Exception:
                pass
            pane_present = False
            try:
                if self._pane_sightings is not None:
                    pane_present = session in {
                        str(name_) for name_, _text in (self._pane_sightings() or [])}
                elif name in LOCAL_SWEEP_HOSTS and self._session_probe is None:
                    pane_present = session in set(self._live_panes())
            except Exception:
                pane_present = False
            if state not in {"dispatched", "running"} and not pane_present:
                # Already reaped/settled: re-journalling the same
                # three records every cycle burned the reap budget
                # and starved finished-pane reaps (Dec 16 09:28 PT).
                continue
            if pane_present and self._reap_quarantined(record.job_id):
                continue
            killed = False
            if pane_present:
                try:
                    if kill_session is not None:
                        killed = bool(kill_session(session))
                    else:
                        from curator_team.manager import TMUX_SOCKET
                        tmux = tmux_binary()
                        done = subprocess.run(
                            [tmux, "-L", TMUX_SOCKET, "kill-session", "-t", session],
                            capture_output=True, text=True, timeout=15, check=False,
                        )
                        killed = done.returncode == 0
                except Exception:
                    killed = False
            detail = (
                "launch-death reap (session_not_ready): the job's prompt never "
                "started, no live pane is working and no manage drives it; "
                "session killed, work preserved, claims and slot freed, same "
                "task reopens once"
            )
            if state in {"dispatched", "running"}:
                try:
                    record.note("interrupted", "melisa", detail)
                    self.store.save(record)
                except Exception:
                    pass
            try:
                self.store.release_slot(record.job_id, "dead")
            except Exception:
                pass
            for claim_id in {task_id, record.job_id}:
                if claim_id:
                    try:
                        self.claims.release(claim_id, host=name)
                    except Exception:
                        pass
            if task_id:
                try:
                    self._release_account_lease(task_id)
                except Exception:
                    pass
            self._record_reap_outcome(
                record.job_id, killed=killed, pane_present=pane_present)
            entry = {"job_id": record.job_id, "task_id": task_id,
                     "session": session, "killed": killed,
                     "outcome": "launch-death-reaped",
                     "cause": "session_not_ready", "evidence": detail}
            out.append(entry)
            try:
                from curator_team.online import CycleJournal
                CycleJournal(Path(self.settings.data_dir)
                             / "melisa-reap-journal.jsonl").record(
                    {"kind": "melisa-reap", "host": name, **entry})
            except Exception:
                pass
            try:
                self._audit(None, "session_not_ready_reaped", entry)
            except Exception:
                pass
        return out

    def _wedged_pane_sessions(self, host: str) -> list:
        """Sessions whose pane reads not_started (welcome, unsent prompt)."""
        try:
            if self._pane_sightings is not None:
                sightings = list(self._pane_sightings() or [])
            elif host in LOCAL_SWEEP_HOSTS and self._session_probe is None:
                sightings = self._live_pane_sightings()
            else:
                return []
            from curator_team.takeover_ack import KIND_NOT_STARTED, classify_pane

            return [str(session) for session, text in sightings
                    if classify_pane(text).kind == KIND_NOT_STARTED]
        except Exception:
            return []

    def _session_age_seconds(self, session: str):
        """Age of a tmux session in seconds, or None when unreadable."""
        try:
            from curator_team.manager import TMUX_SOCKET

            tmux = tmux_binary()
            out = subprocess.run(
                [tmux, "-L", TMUX_SOCKET, "display-message", "-p",
                 "-t", session, "#{session_created}"],
                capture_output=True, text=True, timeout=10, check=False,
            )
            created = float((out.stdout or "").strip().splitlines()[0])
            return max(0.0, float(self.clock()) - created)
        except Exception:
            return None

    def reap_wedged_panes(self, *, host=None, kill_session=None) -> list:
        """Clear proven wedged (prompt-unsent) panes; work preserved.

        Dec 15 2026 Dell 696/738: Dan's pane sat on the welcome screen
        with the prompt typed but never submitted, the manager polled to
        its runtime, and slot truth counted the dead pane full, so no
        reap and no refill ever happened. A pane is reaped only when it
        reads not_started AND is past the wedge age bound (or its manager
        is already dead): the session alone is killed, the worktree,
        branch, commits and prompt file are never touched, the record is
        settled interrupted named prompt_unsent, and the claim + account
        lease are released so the same cycle can refill the slot.
        """
        name = str(host or self._host()).lower()
        out = []
        for session in self._wedged_pane_sessions(name):
            job_id = session[3:] if session.startswith("fb-") else ""
            try:
                record = self.store.load(job_id) if job_id else None
            except Exception:
                record = None
            if record is None:
                continue
            if str(getattr(record, "state", "")) not in {"dispatched", "running"}:
                continue
            if str(getattr(record, "build_host", "") or "").lower() not in {"", name}:
                continue
            manager_pid = 0
            try:
                slot = self.store.load_slot(job_id)
                manager_pid = int(getattr(slot, "pid", 0) or 0)
            except Exception:
                manager_pid = 0
            manager_alive = False
            if manager_pid:
                try:
                    from curator_team.store import process_alive

                    manager_alive = bool(process_alive(manager_pid))
                except Exception:
                    manager_alive = False
            age = self._session_age_seconds(session)
            # Injected sightings (tests) have no tmux age; a live host
            # always reads one, and a young pane is never reaped.
            if age is not None and age <= 180 and manager_alive:
                continue
            if age is None and self._pane_sightings is None and manager_alive:
                continue
            killed = False
            try:
                if kill_session is not None:
                    killed = bool(kill_session(session))
                else:
                    from curator_team.manager import TMUX_SOCKET

                    tmux = tmux_binary()
                    done = subprocess.run(
                        [tmux, "-L", TMUX_SOCKET, "kill-session",
                         "-t", session],
                        capture_output=True, text=True, timeout=15,
                        check=False,
                    )
                    killed = done.returncode == 0
            except Exception:
                killed = False
            task_id = str((getattr(record, "spec", None) or {}).get(
                "task_id") or "")
            detail = (
                "prompt_unsent wedged pane reaped by Melisa: the pane read "
                "not_started (welcome screen, prompt typed but never "
                f"submitted) at age {int(age) if age is not None else '?'}s; "
                "session killed, worktree/branch/commits/prompt preserved, "
                "slot freed for refill"
            )
            try:
                record.note("interrupted", "melisa", detail)
                self.store.save(record)
            except Exception:
                pass
            if task_id:
                try:
                    self.claims.release(task_id, host=name)
                except Exception:
                    pass
                try:
                    self._release_account_lease(task_id)
                except Exception:
                    pass
            entry = {"job_id": job_id, "task_id": task_id,
                     "session": session, "killed": killed,
                     "age_seconds": int(age) if age is not None else None,
                     "manager_pid": manager_pid,
                     "manager_alive": manager_alive,
                     "outcome": "wedged-reaped", "evidence": detail}
            out.append(entry)
            try:
                from curator_team.online import CycleJournal

                CycleJournal(
                    Path(self.settings.data_dir) / "melisa-reap-journal.jsonl"
                ).record({"kind": "melisa-reap", "host": name, **entry})
            except Exception:
                pass
            self._audit(None, "wedged_pane_reaped", entry)
        return out

    def reap_finished_panes(self, *, host=None, kill_session=None) -> list:
        """Clear a finished Dan pane whose manager already exited (Mac).

        Dec 15 2026 Mac 726: Dan finished, gate tests_failed 40 blocking
        red, manager exited, but the record stayed dispatched and the
        idle-done pane held a counted slot -- no reap existed on POSIX
        (reap_dead_slots is Surface-only), so refill blocked forever on
        a dead slot. Criteria are all proof, never a guess: record
        dispatched/running on this host, slot manager pid present and
        dead, slot heartbeat stale, pane present and read not-working.
        A gating manager is alive, so gate/fold is never interrupted.
        Session killed only; worktree/branch/commits preserved; record
        settled interrupted named, claims + lease released.

        Dec 15 2026 Dell 721: record already settled interrupted
        (idle_without_commit) but its idle End-session pane stayed live
        and counted 1 of 2 Dell slots for 22+ min, blocking refill --
        reap only looked at dispatched/running. A settled record
        (interrupted/blocked/folded/failed/complete) with a not-working
        pane, no live manage for its task, a dead-or-absent slot
        manager, and a stale updated_at is the same proof: kill the
        session only, keep the settled state, release claims + lease.
        """
        name = str(host or self._host()).lower()
        if name not in LOCAL_SWEEP_HOSTS or os.name == "nt":
            return []
        try:
            if self._pane_sightings is not None:
                pane_sessions = {str(session) for session, _text
                                 in (self._pane_sightings() or [])}
            elif self._session_probe is None:
                pane_sessions = set(self._live_panes())
            else:
                return []
        except Exception:
            return []
        out = []
        settled_states = {"interrupted", "blocked", "folded", "failed",
                          "complete", "completed"}
        try:
            live_manage_ids = set(self._live_manage_task_ids())
        except Exception:
            live_manage_ids = set()
        for record in self.store.all():
            if len(out) >= 3:
                break
            state = str(getattr(record, "state", ""))
            settled = state in settled_states
            if state not in {"dispatched", "running"} and not settled:
                continue
            if str(getattr(record, "build_host", "") or "").lower() not in {"", name}:
                continue
            session = f"fb-{record.job_id}"
            if session not in pane_sessions:
                continue
            task_id_pre = str((getattr(record, "spec", None) or {}).get(
                "task_id") or "")
            if settled and task_id_pre and task_id_pre in live_manage_ids:
                continue
            try:
                slot = self.store.load_slot(record.job_id)
                manager_pid = int(getattr(slot, "pid", 0) or 0)
                heartbeat = str(getattr(slot, "heartbeat_at", "") or "")
            except Exception:
                if not settled:
                    continue
                manager_pid, heartbeat = 0, ""
            if not manager_pid and not settled:
                continue
            if manager_pid:
                try:
                    from curator_team.store import process_alive

                    if process_alive(manager_pid):
                        continue
                except Exception:
                    continue
            # Staleness proof: slot heartbeat for live records; the
            # settled record's own updated_at for settled ones (their
            # slot file may already be gone).
            stale_src = heartbeat
            if settled:
                stale_src = str(getattr(record, "updated_at", "") or "") \
                    or heartbeat
            try:
                from datetime import datetime as _dt

                hb_age = float(self.clock()) - _dt.fromisoformat(
                    stale_src.replace("Z", "+00:00")).timestamp()
            except Exception:
                continue
            if hb_age < 120:
                continue
            if self._pane_working(record.job_id) is not False:
                continue
            if self._reap_quarantined(record.job_id):
                continue
            killed = False
            try:
                if kill_session is not None:
                    killed = bool(kill_session(session))
                else:
                    from curator_team.manager import TMUX_SOCKET

                    tmux = tmux_binary()
                    done = subprocess.run(
                        [tmux, "-L", TMUX_SOCKET, "kill-session",
                         "-t", session],
                        capture_output=True, text=True, timeout=15,
                        check=False,
                    )
                    killed = done.returncode == 0
            except Exception:
                killed = False
            self._record_reap_outcome(
                record.job_id, killed=killed, pane_present=True)
            task_id = str((getattr(record, "spec", None) or {}).get(
                "task_id") or "")
            detail = (
                "finished pane reaped by Melisa: manager pid "
                f"{manager_pid} dead, slot heartbeat {int(hb_age)}s stale, "
                "pane read idle-done not-working; session killed, "
                "worktree/branch/commits preserved, slot freed for refill"
            )
            if settled:
                detail = (
                    "settled pane reaped by Melisa: record already "
                    f"{state}, no live manage, {int(hb_age)}s stale, "
                    "pane read idle-done not-working; session killed, "
                    "worktree/branch/commits preserved, slot freed "
                    "for refill"
                )
            try:
                if not settled:
                    record.note("interrupted", "melisa", detail)
                    self.store.save(record)
            except Exception:
                pass
            for claim_id in {task_id, record.job_id}:
                if claim_id:
                    try:
                        self.claims.release(claim_id, host=name)
                    except Exception:
                        pass
            if task_id:
                try:
                    self._release_account_lease(task_id)
                except Exception:
                    pass
            entry = {"job_id": record.job_id, "task_id": task_id,
                     "session": session, "killed": killed,
                     "manager_pid": manager_pid,
                     "outcome": "finished-reaped", "evidence": detail}
            out.append(entry)
            try:
                from curator_team.online import CycleJournal

                CycleJournal(
                    Path(self.settings.data_dir) / "melisa-reap-journal.jsonl"
                ).record({"kind": "melisa-reap", "host": name, **entry})
            except Exception:
                pass
            self._audit(None, "finished_pane_reaped", entry)
        return out


    def reap_blocked_takeover_panes(self, *, host=None,
                                    kill_session=None,
                                    stale_seconds=60.0) -> list:
        """Melisa clears her own blocked takeover panes (Dec 16 14:37 PT).

        Mac 1/6 seated, 6-7 panes, 5 orphan-not-building reading
        concurrent_takeover, records already blocked
        concurrent_limit -- yet every reap path vetoed itself: the
        sweep skips claimed-live, reap_finished skips a live manager /
        live manage, and the takeover pass skips non-active records.
        The dead sessions held the account's concurrent slots, so
        each refill Dan hit the same wall, blocked slot_full, and
        Melisa claimed 5 more next cycle (57 blocked records in
        15 min, queue starved). A blocked/terminal record whose pane
        still reads concurrent_takeover past the ack grace is proof
        Dan is not building: Melisa kills the session only (record,
        worktree, branch, commits preserved), releases claim, lease
        and slot, and her pull refills the freed concurrent room in
        the same cycle. A live manager polling that dead pane is the
        wedge, not a veto; killing the session lets it harvest/exit.
        Working, idle, picker and other-host panes are never touched.
        """
        name = str(host or self._host()).lower()
        if name not in LOCAL_SWEEP_HOSTS or os.name == "nt":
            return []
        try:
            if self._pane_sightings is not None:
                sightings = {str(session): str(text or "")
                             for session, text
                             in (self._pane_sightings() or [])}
            elif self._session_probe is None:
                sightings = {str(session): str(text or "")
                             for session, text
                             in self._live_pane_sightings()}
            else:
                return []
        except Exception:
            return []
        from curator_team.takeover_ack import (
            KIND_CONCURRENT_TAKEOVER, classify_pane)

        now = float(self.clock())
        out = []
        for record in self.store.all():
            if len(out) >= 6:
                break
            state = str(getattr(record, "state", "") or "")
            if state not in {"blocked", "failed", "cancelled",
                             "interrupted"}:
                continue
            if str(getattr(record, "build_host", "") or "").lower() \
                    not in {"", name}:
                continue
            session = f"fb-{record.job_id}"
            text = sightings.get(session)
            if text is None:
                continue
            if classify_pane(text).kind != KIND_CONCURRENT_TAKEOVER:
                continue
            try:
                from datetime import datetime as _dt

                updated = str(getattr(record, "updated_at", "") or "")
                age = now - _dt.fromisoformat(
                    updated.replace("Z", "+00:00")).timestamp()
            except Exception:
                continue
            if age < float(stale_seconds):
                continue
            if self._reap_quarantined(record.job_id):
                continue
            killed = False
            try:
                if kill_session is not None:
                    killed = bool(kill_session(session))
                else:
                    from curator_team.manager import TMUX_SOCKET

                    tmux = tmux_binary()
                    done = subprocess.run(
                        [tmux, "-L", TMUX_SOCKET, "kill-session",
                         "-t", session],
                        capture_output=True, text=True, timeout=15,
                        check=False,
                    )
                    killed = done.returncode == 0
            except Exception:
                killed = False
            self._record_reap_outcome(
                record.job_id, killed=killed, pane_present=True)
            if killed:
                # Same-cycle truth: drop cached sightings so the
                # pane-occupancy guard and pull re-read live panes.
                try:
                    self._sightings_cache = (0.0, [])
                except Exception:
                    pass
            task_id = str((getattr(record, "spec", None) or {}).get(
                "task_id") or "")
            for claim_id in {task_id, record.job_id}:
                if claim_id:
                    try:
                        self.claims.release(claim_id, host=name)
                    except Exception:
                        pass
            if task_id:
                try:
                    self._release_account_lease(task_id)
                except Exception:
                    pass
            try:
                self.store.release_slot(record.job_id, "terminal")
            except Exception:
                pass
            entry = {"job_id": record.job_id, "task_id": task_id,
                     "session": session, "killed": killed,
                     "state": state, "age_seconds": int(age),
                     "outcome": "blocked-takeover-reaped",
                     "evidence": (
                         f"record {state} {int(age)}s stale, pane "
                         "concurrent_takeover; session killed only, "
                         "worktree/branch/commits preserved, claim/"
                         "lease/slot released for Melisa refill")}
            out.append(entry)
            try:
                from curator_team.online import CycleJournal

                CycleJournal(
                    Path(self.settings.data_dir) / "melisa-reap-journal.jsonl"
                ).record({"kind": "melisa-reap", "host": name, **entry})
            except Exception:
                pass
            self._audit(None, "blocked_takeover_pane_reaped", entry)
        return out

    # -- settling idle panes + refill evidence (Dec 16 13:52 PT) -----
    #
    # Dan finished (idle prompt, clean worktree, commit beyond base)
    # while his manager verifies/folds for minutes. The idle pane
    # still holds a Freebuff concurrent session, so Melisa's refill
    # Dan hits concurrent_takeover / not_started and seats sit empty
    # beside a full queue (Dell 1 working + 4 idle-clean, Mac 3
    # working + 3 takeover). Melisa clears the proven-settled pane
    # herself: session killed only, record/claim/worktree untouched,
    # manager verify/fold continues. Continuous idle past the
    # manager's own idle-confirm window (4 polls x 10s + grace) is
    # required, so a Dan between turns or awaiting re-prompt (dirty
    # or no commit beyond base) is never cleared.

    def _refill_pending_path(self):
        return Path(self.settings.data_dir) / "slot-refill-pending.json"

    def _refill_pending(self) -> list:
        try:
            rows = json.loads(self._refill_pending_path().read_text(
                encoding="utf-8"))
            return rows if isinstance(rows, list) else []
        except Exception:
            return []

    def _save_refill_pending(self, rows) -> None:
        try:
            path = self._refill_pending_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(rows), encoding="utf-8")
        except Exception:
            pass

    def _record_refill_phase(self, host, slot, phase, task_id, source):
        try:
            from curator_team.slot_truth import RefillEvidenceRecorder

            RefillEvidenceRecorder(self.settings.data_dir).record(
                host=host, slot=slot, phase=phase, task_id=task_id,
                source=source, at=float(self.clock()))
        except Exception:
            pass

    def _assign_refill_starts(self, host, starts) -> None:
        """Bind ordered distinct starts to freed capacity units (FIFO)."""
        pending = self._refill_pending()
        changed = False
        for row in starts or []:
            if not row.get("started") or not row.get("task_id"):
                continue
            for unit in pending:
                if (unit.get("host") == host
                        and not unit.get("started_task_id")
                        and unit.get("task_id") != row["task_id"]):
                    unit["started_task_id"] = str(row["task_id"])
                    changed = True
                    break
        if changed:
            self._save_refill_pending(pending)

    def _record_pending_refills(self, host) -> list:
        """Refill phase only when the distinct Dan reads working."""
        pending = self._refill_pending()
        if not pending:
            return []
        working_tasks = set()
        try:
            by_job = {}
            for job in self.store.all():
                tid = str((getattr(job, "spec", None) or {}).get(
                    "task_id") or "")
                if tid:
                    by_job[str(job.job_id)] = tid
            for session in self._working_pane_sessions(host):
                jid = session[3:] if session.startswith("fb-") else session
                if by_job.get(jid):
                    working_tasks.add(by_job[jid])
        except Exception:
            working_tasks = set()
        now = float(self.clock())
        kept, done = [], []
        for unit in pending:
            started = str(unit.get("started_task_id") or "")
            if (unit.get("host") == host and started
                    and started in working_tasks):
                self._record_refill_phase(
                    host, int(unit.get("slot") or 1), "refill", started,
                    "melisa-refill-working-pane")
                done.append(unit)
                continue
            if now - float(unit.get("at") or now) > 900:
                continue  # expired unit: named by absence, never faked
            kept.append(unit)
        if len(kept) != len(pending):
            self._save_refill_pending(kept)
        return done

    def reap_settling_idle_panes(self, *, host=None, kill_session=None,
                                 worktree_state=None,
                                 idle_seconds=75.0) -> list:
        """Clear proven finished Dan panes while manager settles."""
        name = str(host or self._host()).lower()
        if name not in LOCAL_SWEEP_HOSTS or os.name == "nt":
            return []
        try:
            if self._pane_sightings is not None:
                sightings = {str(session): str(text or "")
                             for session, text
                             in (self._pane_sightings() or [])}
            elif self._session_probe is None:
                sightings = {str(session): str(text or "")
                             for session, text
                             in self._live_pane_sightings()}
            else:
                return []
        except Exception:
            return []
        from curator_team.takeover_ack import (
            KIND_IDLE, KIND_IDLE_PROMPT, classify_pane)

        now = float(self.clock())
        since = getattr(self, "_idle_pane_since", None)
        if not isinstance(since, dict):
            since = {}
            self._idle_pane_since = since
        idle_sessions = {
            session for session, text in sightings.items()
            if classify_pane(text).kind in (KIND_IDLE_PROMPT, KIND_IDLE)}
        for session in list(since):
            if session not in idle_sessions:
                since.pop(session, None)
        out = []
        for record in self.store.all():
            if len(out) >= 4:
                break
            if str(getattr(record, "state", "")) not in {
                    "dispatched", "running"}:
                continue
            if str(getattr(record, "build_host", "") or "").lower() \
                    not in {"", name}:
                continue
            session = f"fb-{record.job_id}"
            if session not in idle_sessions:
                continue
            spec = getattr(record, "spec", None) or {}
            task_id = str(spec.get("task_id") or "")
            base = str(spec.get("base_sha") or "")
            worktree = str(getattr(record, "worktree", "") or "") or str(
                Path(self.settings.data_dir) / "worktrees" / record.job_id)
            try:
                if worktree_state is not None:
                    clean, head = worktree_state(record, worktree)
                else:
                    dirty = subprocess.run(
                        ["git", "-C", worktree, "status", "--porcelain"],
                        capture_output=True, text=True, timeout=10,
                        check=False)
                    head_run = subprocess.run(
                        ["git", "-C", worktree, "rev-parse", "HEAD"],
                        capture_output=True, text=True, timeout=10,
                        check=False)
                    clean = dirty.returncode == 0 and not (
                        dirty.stdout or "").strip()
                    head = (head_run.stdout or "").strip() \
                        if head_run.returncode == 0 else ""
            except Exception:
                continue
            # Saved-work proof: clean + commit beyond base. Dirty or
            # uncommitted idle is the manager's re-prompt/handoff lane.
            if not clean or not head or (base and head == base):
                since.pop(session, None)
                continue
            first = since.get(session)
            if not first or first[1] != head:
                since[session] = (now, head)
                continue
            idle_for = now - float(first[0])
            if idle_for < float(idle_seconds):
                continue
            killed = False
            try:
                if kill_session is not None:
                    killed = bool(kill_session(session))
                else:
                    from curator_team.manager import TMUX_SOCKET

                    done = subprocess.run(
                        [tmux_binary(), "-L", TMUX_SOCKET,
                         "kill-session", "-t", session],
                        capture_output=True, text=True, timeout=15,
                        check=False)
                    killed = done.returncode == 0
            except Exception:
                killed = False
            if not killed:
                continue
            since.pop(session, None)
            cap = max(1, int(self._slot_cap(name) or 1))
            try:
                from curator_team.slot_truth import RefillEvidenceRecorder

                prior = sum(
                    1 for row in RefillEvidenceRecorder(
                        self.settings.data_dir).rows()
                    if row.get("host") == name
                    and row.get("phase") == "clear")
            except Exception:
                prior = 0
            slot = (prior % cap) + 1
            for phase in ("finish", "save", "clear"):
                self._record_refill_phase(
                    name, slot, phase, task_id or record.job_id,
                    "melisa-settling-idle-clean-commit")
            pending = self._refill_pending()
            pending.append({"host": name, "slot": slot,
                            "task_id": task_id or record.job_id,
                            "started_task_id": "", "at": now})
            self._save_refill_pending(pending)
            detail = (
                f"settling idle pane cleared by Melisa: idle "
                f"{int(idle_for)}s, worktree clean, head {head[:12]} "
                "beyond base; session killed only, record/claim/"
                "worktree preserved, manager verify/fold continues, "
                "concurrent session freed for refill")
            entry = {"job_id": record.job_id, "task_id": task_id,
                     "session": session, "killed": True, "slot": slot,
                     "outcome": "settling-idle-cleared",
                     "evidence": detail}
            out.append(entry)
            try:
                from curator_team.online import CycleJournal

                CycleJournal(
                    Path(self.settings.data_dir)
                    / "melisa-reap-journal.jsonl"
                ).record({"kind": "melisa-reap", "host": name, **entry})
            except Exception:
                pass
            self._audit(None, "settling_idle_cleared", entry)
        return out

    def _record_ledger_job(self, job) -> None:
        """Fold/verify/live-retest update to the durable ledger (never raises)."""
        try:
            from curator_team import project_ledger

            ledger = project_ledger.load_ledger(self.settings.data_dir)
            if ledger is None:
                return
            project_ledger.observe_job(ledger, job, now=self.clock())
            project_ledger.save_ledger(self.settings.data_dir, ledger,
                                       now=self.clock())
        except Exception:
            return

    def _ledger_self_supply(self, host=None, *, depth=None, now=None,
                            replenish_supply=True):
        """Job 743: read the durable project ledger every cycle.

        Observes completed/failed work and, when supply is low and an
        actionable unproven gate exists, adds the next named slice to the one
        list herself with honest ``added_by=melisa``. Held gates and the
        owner stop are never auto-added. Returns None when no ledger exists.
        """
        try:
            from curator_team import project_ledger

            ledger = project_ledger.load_ledger(self.settings.data_dir)
            if ledger is None:
                return None
            # Dec 16 09:13 PT eligible-supply refill: replenish to
            # eligible depth for seats that can actually start
            # (empty seats + buffer on a host with an open/owned
            # label). An account-blocked host targets 0 and mints
            # nothing; the host that can start mints the slice.
            # An explicit depth (tests/callers) still wins.
            target = depth
            if target is None:
                try:
                    _snap = self.seat_snapshot(
                        str(host or self._host()).lower())
                    if not _snap.get("unknown") \
                            and _snap.get("used") is not None:
                        _empty = max(0, int(_snap.get("cap") or 0)
                                     - int(_snap.get("used") or 0))
                        _facts = self._account_candidates()
                        _open = bool(_facts.get("candidates"))
                        if not _open and not self._fleet_active():
                            _open = True
                        target = (min(12, _empty + 2) if _open else 0)
                except Exception:
                    target = None
            allow = bool(replenish_supply)
            try:
                if (self._limbo_active() or self._dispatch_hold() is not None
                        or one_list.hold_state(self.settings.data_dir)):
                    allow = False
            except Exception:
                allow = False
            host_name = str(host or self._host()).lower()
            # Job 749 wiring (manager Dec 15 19:27 PT): feed this host
            # live pane sessions into the ledger cycle so a live pane
            # refuses duplicate re-list. Partial fleet coverage never
            # fast-releases (see _pane_tokens); terminal-job evidence
            # and the stale-taken window still release stranded takes.
            try:
                sessions = [str(session) for session, _text
                            in self._live_pane_sightings()]
            except Exception:
                sessions = []
            cycle = project_ledger.cycle(
                ledger, self, host=host_name,
                depth=target, added_by="melisa", now=now,
                replenish_supply=allow,
                host_panes={host_name: sessions},
            )
            project_ledger.save_ledger(self.settings.data_dir, ledger, now=now)
            return cycle
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"[:300]}

    def _five_tab_sight(self, host=None, *, now=None, force=False,
                        opener=None, data_dir=None, identity_file=None,
                        ledger_dir=None, jobs_dir=None, ideas_dir=None,
                        connectors_dir=None):
        """Job 746: Melisa reads all five 8765 tabs herself, read-only.

        Scoped read-only manager read in her producer/verify cycle. Throttled
        to one fetch per SIGHT_MIN_INTERVAL_SECONDS unless forced. The token
        comes from the on-device owner-only identity file in-process and is
        never printed, returned or logged. A 303/failure is UNKNOWN with age;
        source+age gate evidence is written into the project ledger and the
        five sight gates open/close from what she saw. Never raises.
        """
        try:
            from curator_team import melisa_sight

            moment = float(now) if isinstance(now, (int, float)) and not isinstance(now, bool) else self.clock()
            if (not force and self._sight_cache is not None
                    and moment - self._sight_last_at < SIGHT_MIN_INTERVAL_SECONDS):
                return self._sight_cache
            team_dir = Path(ledger_dir).expanduser() if ledger_dir else Path(self.settings.data_dir)
            url = str(getattr(getattr(self.settings, "status", None), "service_url", "")
                      or "http://127.0.0.1:8765")
            report = melisa_sight.sight_cycle(
                team_dir,
                url,
                data_dir=Path(data_dir).expanduser() if data_dir else None,
                identity_file=identity_file,
                jobs_dir=Path(jobs_dir).expanduser() if jobs_dir else None,
                ideas_dir=Path(ideas_dir).expanduser() if ideas_dir else None,
                connectors_dir=Path(connectors_dir).expanduser() if connectors_dir else None,
                host=str(host or self._host()).lower(),
                jobs=list(self.store.all()),
                claims=self.claims,
                # Dec 15 dashboard truth: sight slot truth must use the
                # same pane/session probes as Melisa's own slot cycle,
                # or live Dan panes read phantom (dead manage-driver
                # pid, unread pane) and Progress can never verify.
                session_alive=self._session_evidence,
                pane_working=self._pane_working,
                opener=opener,
                now=moment,
            )
            self._sight_last_at = moment
            self._sight_cache = report
            return report
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"[:300]}

    def _melisa_audit_cycle(self, host=None, *, sight=None):
        """Jobs 820-825: Melisa's audit inside her own cycle.

        Runs after five-tab sight and before the dispatch check, so it
        works while dispatch is stopped. Cadence config defaults OFF
        (Vincent Dec 16 2026; no 2-hour schedule restored); a shadow
        cycle runs only on explicit one-shot request, writes a
        Melisa-authored report (journal + ledger + artifact) with
        source+age evidence, holds findings as deduped tasks without
        touching the one list, and shadow-compares against an
        independent re-read. Never raises, never orders Dan.
        """
        try:
            from curator_team import melisa_audit_cycle

            return melisa_audit_cycle.run_audit_cycle(
                Path(self.settings.data_dir),
                host=str(host or self._host()).lower(),
                sight=sight if isinstance(sight, dict) else None)
        except Exception as exc:
            return {"kind": "melisa-audit-cycle", "ran": False,
                    "state": "error",
                    "reason": f"{type(exc).__name__}: {exc}"[:300]}

    def _melisa_proof_validation_cycle(self, host=None):
        """Dec 16 2026: Melisa combs proof-incomplete records.

        One-shot request runs the validation pass (proven-live on
        fresh qualifying proof only, retire duplicates/obsolete
        named, needs-Dan batches held); otherwise held batches
        promote on resume. Runs before the dispatch check so it
        works while stopped; never orders Dan, never raises.
        """
        try:
            from curator_team import melisa_proof_validation

            return melisa_proof_validation.run_proof_validation_cycle(
                Path(self.settings.data_dir),
                host=str(host or self._host()).lower())
        except Exception as exc:
            return {"kind": "melisa-proof-validation", "ran": False,
                    "state": "error",
                    "reason": f"{type(exc).__name__}: {exc}"[:300]}

    def project_ledger(self):
        """Read the durable overall-project ledger (None when absent)."""
        try:
            from curator_team import project_ledger

            return project_ledger.load_ledger(self.settings.data_dir)
        except Exception:
            return None

    def _limbo_active(self) -> bool:
        """Owner stop/limbo: launches hold. Unreadable limbo holds too."""
        try:
            from curator_team.limbo import LimboStore

            return bool(LimboStore(
                Path(self.settings.data_dir) / "limbo.json").load().active)
        except Exception:
            # A missing file loads inactive inside LimboStore; only an
            # unreadable/corrupt file raises, and that holds launches.
            path = Path(self.settings.data_dir) / "limbo.json"
            return path.exists()

    @staticmethod
    def _is_melisa_proof_for(task, host: str) -> bool:
        proof = getattr(task, "melisa_proof", None)
        if proof is None and isinstance(task, dict):
            proof = task.get("melisa_proof")
        routed = getattr(task, "routed_host", None)
        if routed is None and isinstance(task, dict):
            routed = task.get("routed_host")
        return bool(proof) and str(routed or "").lower() == host

    def _disk_guard(self, *, free_bytes=None) -> dict:
        """Job 818: rotate Melisa's own logs/journals at the soft
        floor; the hard floor holds new takes in serve_cycle."""
        state = disk_floor_state(self.settings.data_dir,
                                 free_bytes=free_bytes)
        state["rotated"] = []
        # Held-worktree growth is the Mac disk root (Dec 16: 925 held
        # dirs, 54G, 863 with empty patches -- clean regenerable
        # copies, same job up to 24x). Melisa never deletes worktrees;
        # the guard names the count so the prune decision is visible
        # before the floor, not after.
        try:
            held_root = Path(self.settings.data_dir) / "worktrees-held"
            held_count = sum(1 for entry in held_root.iterdir()
                             if entry.is_dir())
        except OSError:
            held_count = 0
        state["worktrees_held_count"] = held_count
        if held_count > 100:
            state["worktrees_held_alarm"] = (
                f"{held_count} held worktrees under worktrees-held; "
                "clean/merged held copies need an owner-approved "
                "prune (Melisa does not delete worktrees)")
        if state["state"] in {"soft", "hard"}:
            data_dir = Path(self.settings.data_dir)
            targets = [
                data_dir / "supply-producer" / "cycles.jsonl",
                data_dir / "melisa" / "cycles.jsonl",
                data_dir / "melisa-reap-journal.jsonl",
                data_dir / LOCAL_SWEEP_JOURNAL_NAME,
                data_dir / TAKEOVER_JOURNAL_NAME,
                Path.home() / "Library" / "Logs" / "cos-melisa.log",
                Path.home() / "Library" / "Logs" / "cos-melisa-error.log",
            ]
            for target in targets:
                outcome = rotate_file_tail(
                    target, max_bytes=JOURNAL_ROTATE_MAX_BYTES,
                    keep_bytes=LOG_ROTATE_KEEP_BYTES)
                if outcome.get("rotated"):
                    state["rotated"].append(outcome)
            state["freed_bytes"] = sum(
                int(row.get("freed_bytes") or 0)
                for row in state["rotated"])
            if state["rotated"]:
                refreshed = disk_floor_state(self.settings.data_dir)
                state["free_bytes_after"] = refreshed.get("free_bytes")
                if refreshed.get("free_bytes") is not None:
                    state["state"] = refreshed["state"]
        return state

    def _reap_quarantine_state(self) -> dict:
        path = Path(self.settings.data_dir) / REAP_QUARANTINE_NAME
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _reap_quarantined(self, job_id: str, *, now=None) -> dict:
        """{} when this job may be reaped; the quarantine row when not."""
        row = self._reap_quarantine_state().get(str(job_id or "")) or {}
        until = float(row.get("until_epoch") or 0)
        moment = float(now if now is not None else time.time())
        if until > moment:
            return {"job_id": str(job_id), "quarantined": True,
                    "until_epoch": until,
                    "retry_in_seconds": int(until - moment),
                    "failures": int(row.get("failures") or 0),
                    "outcome": "reap-quarantined",
                    "reason": ("reap quarantine: repeated reap failures "
                               "for this job; backoff enforced, no "
                               "per-cycle reap journal spam")}
        return {}

    def _record_reap_outcome(self, job_id: str, *, killed: bool,
                             pane_present: bool = True, now=None) -> dict:
        """Track reap failures per job; quarantine at the threshold.

        A successful kill (or a pane already gone) clears the record.
        A failed kill beside a still-present pane counts; at
        REAP_QUARANTINE_THRESHOLD the job is quarantined with doubling
        backoff (30m -> 4h cap), persisted across serve restarts.
        """
        job_id = str(job_id or "")
        if not job_id:
            return {}
        moment = float(now if now is not None else time.time())
        state = self._reap_quarantine_state()
        if killed or not pane_present:
            if job_id in state:
                del state[job_id]
                self._save_reap_quarantine(state)
            return {}
        row = dict(state.get(job_id) or {})
        failures = int(row.get("failures") or 0) + 1
        row.update({"failures": failures, "last_failure_epoch": moment})
        if failures >= REAP_QUARANTINE_THRESHOLD:
            steps = failures - REAP_QUARANTINE_THRESHOLD
            backoff = min(REAP_QUARANTINE_MAX_SECONDS,
                          REAP_QUARANTINE_BASE_SECONDS * (2 ** steps))
            row["until_epoch"] = moment + backoff
            row["backoff_seconds"] = backoff
        state[job_id] = row
        self._save_reap_quarantine(state)
        return row

    def _save_reap_quarantine(self, state: dict) -> None:
        path = Path(self.settings.data_dir) / REAP_QUARANTINE_NAME
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, sort_keys=True) + "\n",
                           encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass

    def serve_cycle(
        self,
        tasks=None,
        *,
        host: str | None = None,
        live_jobs: int | None = None,
        run=None,
        claims=None,
        socket_dir=None,
        deadline=None,
        clock=None,
        journal=None,
        takeover_pane=None,
        takeover_ack=None,
        takeover_verify=None,
        takeover_free_slot=None,
        takeover_ledger=None,
        daily_limit_panes=None,
    ) -> dict:
        """Job 466/473: one serve cycle: reap, clear takeovers, then pull.

        This is the cycle the Dell's and the Surface's Melisa serve runs. The
        local sweep runs first, so a dead pane cannot hold a concurrent slot the
        pull's Dan start needs. Job 473 then acks one dispatched pane stuck on
        the concurrent-session takeover prompt (reap-first, exactly once) and
        names a still-stuck pane ``concurrent_limit`` with its slot freed. The
        sweep and takeover outcomes ride the answer; neither can block the pull.
        A pull error is still a real error and is raised as before.
        Job 818 disk floor: soft floor rotates Melisa's logs/journals;
        hard floor holds new Dan takes (reaps continue) by name.

        Job 472: a claimed task starts Dan in this same cycle through Melisa's
        one builder step. ``slot-full`` and LIMBO start nothing and say so.
        """
        try:
            disk_guard = self._disk_guard()
        except Exception as exc:
            disk_guard = {"state": "unknown",
                          "reason": f"disk guard failed: {exc}"[:200]}
        # Dec 14 2026 Dell: dead gate-queue tickets wedged verify for
        # jobs 672/673 while the gate sat free. Melisa reaps proven-dead
        # tickets each cycle; a waiting manage driver then proceeds on
        # its own -- no restart, no puppeteering.
        try:
            from curator_team.gate_lock import HostGate as _HostGate
            _reaped = _HostGate(Path(self.settings.data_dir) / "gate").reap_stale_tickets()
        except Exception:
            _reaped = []
        sweep = self.reap_local_orphans(
            run=run,
            claims=claims,
            socket_dir=socket_dir,
            deadline=deadline,
            clock=clock,
            journal=journal,
        )
        try:
            reaped_settling = self.reap_settling_idle_panes(host=host)
        except Exception as exc:
            reaped_settling = [{"outcome": "failed",
                                "reason": f"{type(exc).__name__}: {exc}"[:300]}]
        try:
            self._record_pending_refills(
                str(host or self._host()).lower())
        except Exception:
            pass
        try:
            takeover = self.clear_concurrent_takeovers(
                reaped=sweep,
                run=run,
                pane=takeover_pane,
                ack=takeover_ack,
                verify=takeover_verify,
                free_slot=takeover_free_slot,
                ledger=takeover_ledger,
                clock=clock,
            )
        except Exception as exc:
            takeover = {
                "outcome": "failed",
                "reason": (
                    f"the concurrent takeover pass failed "
                    f"({type(exc).__name__}: {exc}); the pull continues"
                ),
            }
        # Dec 16 14:37 PT Mac refill root: blocked concurrent_limit
        # panes survived every reap (claimed-live / live manager /
        # non-active record) and held the account's concurrent
        # slots while refill churned slot_full. Melisa clears them
        # herself before the pull, same cycle.
        try:
            reaped_blocked_takeover = self.reap_blocked_takeover_panes(
                host=host)
        except Exception as exc:
            reaped_blocked_takeover = [{"outcome": "failed",
                                        "reason": f"{type(exc).__name__}: {exc}"[:300]}]
        # Dec 14 Surface churn: Melisa reaps her own sightless idle-done
        # Dan (saved work, idle prompt, quiet log) before she pulls, so a
        # finished Dan frees his concurrent session and slot for refill
        # instead of holding both while new drivers block worktree_limit.
        try:
            reaped_idle = self.reap_sightless_idle_done(host=host)
        except Exception as exc:
            reaped_idle = [{"outcome": "failed",
                            "reason": f"{type(exc).__name__}: {exc}"[:300]}]
        try:
            reaped_dead = self.reap_dead_slots(host=host)
        except Exception as exc:
            reaped_dead = [{"outcome": "failed",
                            "reason": f"{type(exc).__name__}: {exc}"[:300]}]
        # Dec 15 2026 Dell wedge: clear proven prompt-unsent panes before
        # the pull so the freed slot refills in this same cycle. Work is
        # preserved; only the dead session is killed and the record is
        # settled named prompt_unsent.
        try:
            reaped_wedged = self.reap_wedged_panes(host=host)
        except Exception as exc:
            reaped_wedged = [{"outcome": "failed",
                              "reason": f"{type(exc).__name__}: {exc}"[:300]}]
        # Dec 15 2026 Mac 726: gate-failed manager exited, record stayed
        # dispatched, idle-done pane held the counted slot. Clear proven
        # finished panes before the pull so refill is not blocked dead.
        try:
            reaped_finished = self.reap_finished_panes(host=host)
        except Exception as exc:
            reaped_finished = [{"outcome": "failed",
                                "reason": f"{type(exc).__name__}: {exc}"[:300]}]
        # Job 749: an adopt-strand launch death (session_not_ready) has no
        # working pane; reap it and free its slot in this same cycle so the
        # same slice reopens once instead of counting a phantom slot.
        try:
            reaped_session_not_ready = self.reap_session_not_ready(host=host)
        except Exception as exc:
            reaped_session_not_ready = [{"outcome": "failed",
                                         "reason": f"{type(exc).__name__}: {exc}"[:300]}]
        # Fleet account lease (Dec 16 2026): renew working Dan keys
        # every cycle, seed stacked holders once, release settled /
        # orphan holders. AFTER the reap passes above and before the
        # ledger, holds and pull below, so a holder settled by this
        # cycle's reaps frees its stacking room and refills in this
        # same cycle (Dec 16 13:42 PT prune+refill), while disk /
        # dispatch / limbo / daily-limit holds still return after
        # renewal. The Surface select() fallback is dead -- one
        # host-owned fleet grant or a named wait, on every host;
        # stacking only on the owning host.
        rotation = {}
        try:
            fleet_renew = self._renew_fleet_leases()
            if fleet_renew:
                rotation = {"fleet_renew": fleet_renew}
        except Exception as exc:
            rotation = {"reason": f"fleet lease renew failed "
                                  f"({type(exc).__name__}: {exc})"[:300]}
        # Job 743: read the durable project ledger every cycle. Self-supply
        # fills depth from actionable unproven gates before any pull happens.
        ledger_cycle = self._ledger_self_supply(host or self._host())
        # Job 746: Melisa sees all five 8765 tabs herself each cycle
        # (throttled read-only fetch) and writes gate evidence to the ledger.
        sight_cycle = self._five_tab_sight(host or self._host())
        # Jobs 820-825: Melisa audit in her cycle (cadence OFF by
        # config; shadow on explicit request). Audit-only: findings
        # held deduped, queue untouched, runs while dispatch stopped.
        audit_cycle = self._melisa_audit_cycle(
            host or self._host(), sight=sight_cycle)
        # Dec 16 2026: Melisa proof-validation comb / held batch
        # promotion. Audit-only while stopped: queue untouched, no
        # Dan ordered; batches promote when dispatch resumes.
        proof_validation_cycle = self._melisa_proof_validation_cycle(
            host or self._host())
        # Dispatch toggle (Vincent Dec 16 2026): Queue Stop dispatching
        # is honored before any claim on every device. Reaps/sweep
        # above already ran and building Dan is undisturbed; no entry
        # leaves the one list and no Dan is ordered while stopped.
        dispatch = self._dispatch_state()
        if not dispatch.get("enabled"):
            host_name = str(host or self._host()).lower()
            cap = self._slot_cap(host_name)
            working_now = len(self._working_pane_sessions(host_name))
            reason = (
                f"dispatching stopped by "
                f"{dispatch.get('changed_by') or 'owner'}"
                f"{' at ' + str(dispatch.get('changed_at')) if dispatch.get('changed_at') else ''}: "
                f"{dispatch.get('reason') or 'dispatching stopped'}; "
                "no new claim/take on this device, queue held, "
                "building Dan undisturbed, reaps continue")
            return {
                "decision": "dispatch-stopped", "host": host_name,
                "slot": f"{host_name} slot {working_now}/{cap}",
                "used": working_now, "cap": cap,
                "dispatch": dispatch, "disk_guard": disk_guard,
                "reap_quarantine": self._reap_quarantine_state(),
                "reason": reason,
                "start": {"started": False, "via": "dispatch-stopped",
                          "decision": "dispatch-stopped", "task_id": "",
                          "reason": reason},
                "starts": [{"started": False, "via": "dispatch-stopped",
                            "decision": "dispatch-stopped", "task_id": "",
                            "reason": reason}],
                "sweep": sweep, "takeover": takeover,
                "reaped_idle_done": reaped_idle,
                "reaped_dead_slots": reaped_dead,
                "reaped_wedged": reaped_wedged,
                "reaped_finished": reaped_finished,
                "reaped_session_not_ready": reaped_session_not_ready,
                "account_rotation": rotation,
                "project_ledger": ledger_cycle,
                "melisa_sight": sight_cycle,
                "melisa_audit": audit_cycle,
            }
        if disk_guard.get("state") == "hard":
            host_name = str(host or self._host()).lower()
            cap = self._slot_cap(host_name)
            working_now = len(self._working_pane_sessions(host_name))
            reason = (
                "disk floor: "
                f"{(disk_guard.get('free_bytes') or 0) / 1024 ** 3:.1f}Gi "
                "free is below the hard floor; new Dan takes held, "
                "building Dan undisturbed, reaps and log rotation "
                "continue until free space recovers")
            return {
                "decision": "disk-floor-hold", "host": host_name,
                "slot": f"{host_name} slot {working_now}/{cap}",
                "used": working_now, "cap": cap,
                "disk_guard": disk_guard,
                "reap_quarantine": self._reap_quarantine_state(),
                "reason": reason,
                "start": {"started": False, "via": "disk-floor-hold",
                          "decision": "disk-floor-hold", "task_id": "",
                          "reason": reason},
                "starts": [{"started": False, "via": "disk-floor-hold",
                            "decision": "disk-floor-hold", "task_id": "",
                            "reason": reason}],
                "sweep": sweep, "takeover": takeover,
                "reaped_idle_done": reaped_idle,
                "reaped_dead_slots": reaped_dead,
                "reaped_wedged": reaped_wedged,
                "reaped_finished": reaped_finished,
                "reaped_session_not_ready": reaped_session_not_ready,
                "account_rotation": rotation,
                "project_ledger": ledger_cycle,
                "melisa_sight": sight_cycle,
                "melisa_audit": audit_cycle,
            }
        try:
            self.relist_owed_group_subtasks(host=host)
        except Exception:
            pass
        dispatch_hold = self._dispatch_hold()
        if dispatch_hold is not None:
            allow = set(dispatch_hold["allow_task_ids"])
            supply = tasks if tasks is not None else self.approved_supply()
            def _tid_of(row):
                return str(getattr(row, "task_id", "") or
                           (row.get("task_id") if isinstance(row, dict) else ""))
            tasks = [row for row in list(supply or [])
                     if _tid_of(row) in allow]
            if not tasks:
                host_name = str(host or self._host()).lower()
                cap = self._slot_cap(host_name)
                used = len([j for j in self.store.all()
                            if j.state in {"dispatched", "running"}])
                return {
                    "decision": "dispatch-hold", "host": host_name,
                    "slot": f"{host_name} slot {used}/{cap}",
                    "used": used, "cap": cap,
                    "dispatch_hold": dispatch_hold,
                    "reason": (dispatch_hold["reason"] +
                               "; no new COS take, reaps continue"),
                    "start": {"started": False, "via": "dispatch-hold",
                              "decision": "dispatch-hold", "task_id": "",
                              "reason": dispatch_hold["reason"]},
                    "starts": [{"started": False, "via": "dispatch-hold",
                                "decision": "dispatch-hold", "task_id": "",
                                "reason": dispatch_hold["reason"]}],
                    "sweep": sweep, "takeover": takeover,
                    "reaped_idle_done": reaped_idle,
                    "reaped_dead_slots": reaped_dead,
                    "reaped_wedged": reaped_wedged,
                    "reaped_finished": reaped_finished,
                    "reaped_session_not_ready": reaped_session_not_ready,
                    "account_rotation": rotation,
                    "project_ledger": ledger_cycle,
                    "melisa_sight": sight_cycle,
                "melisa_audit": audit_cycle,
                }
        # Owner stop / limbo (Dec 15 2026: "Stop all work on COS. Get
        # Melisa doing her job. Then continue."): limbo.json active holds
        # every COS take on this host -- nothing leaves the one list and
        # no Dan is ordered -- while the reap passes above still run.
        # The only dispatch allowed in limbo is a Melisa proof task
        # explicitly routed to this host, so Melisa can be proven doing
        # her job while COS work stays stopped.
        host_name_early = str(host or self._host()).lower()
        if self._limbo_active():
            supply_rows = list(tasks) if tasks is not None else self.approved_supply()
            proof_rows = [t for t in supply_rows
                          if self._is_melisa_proof_for(t, host_name_early)]
            if not proof_rows:
                cap = self._slot_cap(host_name_early)
                working_now = len(self._working_pane_sessions(host_name_early))
                reason = (
                    "limbo: owner stop holds COS dispatch on the "
                    f"{host_name_early}; no entry leaves the one list and "
                    "no Dan is ordered until the owner resumes (Melisa "
                    "proof tasks routed to this host are the only "
                    "dispatch allowed)"
                )
                return {
                    "decision": melisa_pull.LIMBO,
                    "host": host_name_early,
                    "slot": f"{host_name_early} slot {working_now}/{cap}",
                    "used": working_now,
                    "cap": cap,
                    "limbo": True,
                    "reason": reason,
                    "start": {"started": False, "via": "limbo",
                              "decision": melisa_pull.LIMBO, "task_id": "",
                              "reason": reason},
                    "starts": [{"started": False, "via": "limbo",
                                "decision": melisa_pull.LIMBO, "task_id": "",
                                "reason": reason}],
                    "sweep": sweep,
                    "takeover": takeover,
                    "reaped_idle_done": reaped_idle,
                    "reaped_wedged": reaped_wedged,
                    "reaped_finished": reaped_finished,
                    "reaped_session_not_ready": reaped_session_not_ready,
                    "reaped_dead_slots": reaped_dead,
                    "account_rotation": rotation,
                    "project_ledger": ledger_cycle,
                    "melisa_sight": sight_cycle,
                "melisa_audit": audit_cycle,
                }
            tasks = proof_rows
        # Daily-limit hold (Dec 14 Dell): pane sight of the free-model cap
        # stops the pull itself, so no entry leaves the one list and no Dan
        # is ordered into a cap that resets hours later. Slots read 0/cap
        # by name, never as building.
        host_name = str(host or self._host()).lower()
        panes = daily_limit_panes if daily_limit_panes is not None else (
            self._live_pane_sightings(run=run) if host_name in LOCAL_SWEEP_HOSTS else []
        )
        cycle_now = clock() if clock else None
        hold = self._note_daily_limit_panes(panes, now=cycle_now)
        # Account rotation (Dec 14): a daily-limited slot rotates Dan to
        # the next open, signed-in account slot and this cycle
        # refills; an unsigned open slot holds with Vincent's one browser
        # account pick named as the blocker. No state file, no change.
        hold, _dell_rotation = self._account_rotation(hold, now=cycle_now)
        if _dell_rotation is not None:
            rotation = {**rotation, "dell": _dell_rotation}
        if hold is not None:
            cap = self._slot_cap(host_name)
            hold_decision = str(hold.get("decision") or "daily-limit-hold")
            # Slot truth under a hold: working panes still hold slots;
            # naming 0/cap while Dan builds was an overclaim in reverse.
            working_now = len(self._working_pane_sessions(host_name))
            return {
                "decision": hold_decision,
                "host": host_name,
                "slot": f"{host_name} slot {working_now}/{cap}",
                "used": working_now,
                "cap": cap,
                "daily_limit_hold": hold,
                "reason": hold["reason"],
                "start": {"started": False, "via": hold_decision,
                          "decision": hold_decision, "task_id": "",
                          "reason": hold["reason"]},
                "starts": [{"started": False, "via": hold_decision,
                            "decision": hold_decision, "task_id": "",
                            "reason": hold["reason"]}],
                "sweep": sweep,
                "takeover": takeover,
                "reaped_idle_done": reaped_idle,
                "reaped_wedged": reaped_wedged,
                    "reaped_finished": reaped_finished,
                    "reaped_settling_idle": reaped_settling,
                    "reaped_session_not_ready": reaped_session_not_ready,
                "account_rotation": rotation,
                "project_ledger": ledger_cycle,
                "melisa_sight": sight_cycle,
                "melisa_audit": audit_cycle,
            }
        # Dec 16 14:37 PT churn guard: seats read working only, so
        # 1/6 seated beside 6 panes ordered 5 more Dan into a full
        # concurrent lane; each blocked slot_full and burned supply.
        # Live panes at cap with seats below cap is a named
        # slot-full: no claim, no take, no Dan ordered, reaps above
        # already freed what was provably dead this cycle.
        if host_name in LOCAL_SWEEP_HOSTS and os.name != "nt":
            # Only blocked/terminal takeover panes count: gating
            # (verify/fold) and settling holders never block beside
            # empty building seats, and inflight claims precede
            # their panes. The churn lane is dead concurrent slots.
            try:
                if self._pane_sightings is not None:
                    _sight = {str(x): str(t or "") for x, t in
                              (self._pane_sightings() or [])}
                elif self._session_probe is None:
                    _sight = {str(x): str(t or "") for x, t in
                              self._live_pane_sightings()}
                else:
                    _sight = {}
                from curator_team.takeover_ack import (
                    KIND_CONCURRENT_TAKEOVER as _KT, classify_pane as _cp)
                _dead = {str(getattr(r, "job_id", "") or "")
                         for r in self.store.all()
                         if str(getattr(r, "state", "") or "") in
                         {"blocked", "failed", "cancelled",
                          "interrupted"}}
                _pane_sessions = [
                    x for x, t in _sight.items()
                    if (x[3:] if x.startswith("fb-") else x) in _dead
                    and _cp(t).kind == _KT]
            except Exception:
                _pane_sessions = []
            _cap_now = self._slot_cap(host_name)
            _working_now = len(self._working_pane_sessions(host_name))
            if (_cap_now and _pane_sessions
                    and _working_now + len(_pane_sessions) >= _cap_now
                    and _working_now < _cap_now):
                reason = (
                    f"slot-full-panes on the {host_name}: "
                    f"{len(_pane_sessions)} blocked takeover panes + "
                    f"{_working_now} building at cap "
                    f"{_cap_now} with {_working_now} building; no "
                    "claim, no one-list take and no Dan ordered "
                    "into the full concurrent lane -- Melisa reaps "
                    "provably dead panes and refills as room frees")
                return {
                    "decision": melisa_pull.SLOT_FULL,
                    "host": host_name,
                    "slot": f"{host_name} slot {_working_now}/{_cap_now}",
                    "used": _working_now, "cap": _cap_now,
                    "pane_count": len(_pane_sessions),
                    "reason": reason,
                    "start": {"started": False,
                              "via": "slot-full-panes",
                              "decision": melisa_pull.SLOT_FULL,
                              "task_id": "", "code": "slot-full-panes",
                              "reason": reason},
                    "starts": [{"started": False,
                                "via": "slot-full-panes",
                                "decision": melisa_pull.SLOT_FULL,
                                "task_id": "", "code": "slot-full-panes",
                                "reason": reason}],
                    "sweep": sweep, "takeover": takeover,
                    "reaped_blocked_takeover": reaped_blocked_takeover,
                    "reaped_idle_done": reaped_idle,
                    "reaped_dead_slots": reaped_dead,
                    "reaped_wedged": reaped_wedged,
                    "reaped_finished": reaped_finished,
                    "reaped_settling_idle": reaped_settling,
                    "reaped_session_not_ready": reaped_session_not_ready,
                    "account_rotation": rotation,
                    "project_ledger": ledger_cycle,
                    "melisa_sight": sight_cycle,
                "melisa_audit": audit_cycle,
                    "disk_guard": disk_guard,
                    "reap_quarantine": self._reap_quarantine_state(),
                }
        # Melisa-routed (518): fill every empty local slot in one cycle.
        starts = []
        # Dec 15 proof live: a static filtered supply re-pulled the
        # just-started task (record not yet dispatched, claim released
        # on taken-elsewhere) and burned the cycle. Exclude started
        # task ids from every later pull in this cycle.
        _started_ids = set()
        # Dec 16 13:32 PT Surface 0/5: lease-key-elsewhere heads
        # (task re-listed by producer resume while Mac still holds
        # its lease key) were re-pulled first every cycle; exclusion
        # was per-cycle only and the skip bound cap+3 stopped before
        # reaching dispatchable supply, so empty slots starved beside
        # queue 78 and free assigned acct-4. Remember held task ids
        # across cycles for a short cooldown and skip deep enough to
        # reach real work; expiry retries once the holder releases.
        _held_until = getattr(self, "_lease_held_until", None)
        if not isinstance(_held_until, dict):
            _held_until = {}
            self._lease_held_until = _held_until
        try:
            _now_s = float(self.clock())
        except Exception:
            _now_s = 0.0
        for _tid in [k for k, v in _held_until.items() if v <= _now_s]:
            _held_until.pop(_tid, None)
        _supply_cache = [None]
        # Dec 15 20:21 PT Dell wedge: the top eligible entry was a
        # status slice whose gate Mac had parked (Dell ledger copy had
        # not synced the park), the one-list take refused it, and the
        # refill loop re-pulled the same task 6x per cycle forever --
        # claimed beside supply 11, zero Dan ordered, slot 0/2. A
        # refused take must move to the next eligible entry this cycle:
        # exclude started AND taken-elsewhere-refused ids from every
        # later pull, fetching supply explicitly when the caller passed
        # none (pull(None) recomputes the same top entry).
        _excluded_ids = set()
        def _pull_excluding_started(live):
            excluded = _excluded_ids | set(_held_until)
            supply = tasks
            if excluded:
                if supply is None:
                    # One supply read per cycle: deep lease-held
                    # skipping must not re-read/rebuild supply per
                    # attempt (serve cycle already runs ~12s).
                    if _supply_cache[0] is None:
                        _supply_cache[0] = self.approved_supply()
                    supply = _supply_cache[0]
                supply = [row for row in supply
                          if str(getattr(row, "task_id", "") or
                                 (row.get("task_id") if isinstance(row, dict)
                                  else "")) not in excluded]
            return self.pull(supply, host=host, live_jobs=live)
        answer = _pull_excluding_started(live_jobs)
        # A passed/static task list (limbo proof rows) must drop each
        # ordered task before the refill pull, or the same task claims
        # again and Dan is ordered twice for one slot in one cycle.
        def _drop_ordered(rows):
            if rows is None:
                return None
            done = {str(r.get("task_id") or "") for r in starts if r.get("started")}
            return [t for t in rows
                    if str(getattr(t, "task_id", "") or
                           (t.get("task_id") if isinstance(t, dict) else ""))
                    not in done]
        # Slot string counts distinct building Dan only; the cap
        # guard additionally counts in-flight claims so one cycle
        # never orders past cap beside a claimed-not-yet-building Dan.
        _inflight = len((answer.get("slot_truth") or {}).get(
            "inflight_holders") or [])
        base_used = int(answer.get("used") or 0) + _inflight
        cap = int(answer.get("cap") or 1)
        while True:
            start = self.start_claimed(answer, host=host)
            starts.append(start)
            if start.get("started") and start.get("task_id"):
                _started_ids.add(str(start["task_id"]))
                _excluded_ids.add(str(start["task_id"]))
            if start.get("code") in ("one-list-taken-elsewhere",
                                     "lease-key-elsewhere") \
                    and start.get("task_id"):
                _excluded_ids.add(str(start["task_id"]))
                # Taken-elsewhere heads re-pulled first every cycle
                # burned Surface cycles (13 attempts, serve 516s,
                # Dec 16 13:54 PT): cool both refusal kinds down
                # across cycles; expiry retries if re-listed.
                _held_until[str(start["task_id"])] = _now_s + 180.0
            # Only a driver actually ordered fills a slot. Counting
            # refused starts (worktree-full / taken-elsewhere) toward
            # the cap both starved refill and, with a stale base_used,
            # let one cycle order past the device cap (Dec 14 Surface:
            # two drivers ordered in one cycle beside working Dan).
            ordered = sum(1 for row in starts if row.get("started"))
            if (answer.get("decision") == melisa_pull.CLAIMED
                    and start.get("code") in (
                        "one-list-taken-elsewhere",
                        "lease-key-elsewhere")
                    and len(starts) <= 20):
                nxt = _pull_excluding_started(base_used + ordered)
                if nxt.get("decision") != melisa_pull.CLAIMED:
                    answer = nxt
                    break
                answer = nxt
                continue
            if start.get("code") == "slot-full-worktree":
                # The worktree recount is the fuller truth: name the
                # cycle slot-full at the counted lane, not claimed at
                # the pull's stale used count, so the journal never
                # reads claimed/2-of-3 while three Dan build and the
                # next cycle re-checks instead of churning a claim.
                counted = int(start.get("building", start.get("counted"))
                              or cap)
                answer = {**answer, "decision": melisa_pull.SLOT_FULL,
                          "claimed": False, "used": counted,
                          "slot": f"{answer.get('host') or host} slot "
                                  f"{counted}/{cap}",
                          "reason": start.get("reason", "")}
                break
            if answer.get("decision") != melisa_pull.CLAIMED or not start.get("started"):
                break
            if base_used + ordered >= cap:
                break
            nxt = _pull_excluding_started(base_used + ordered)
            if nxt.get("decision") != melisa_pull.CLAIMED:
                # A driver was already ordered this cycle: the cycle
                # decision stays the claimed pull that ordered him, not
                # the empty refill pull (which reads limbo/slot-full and
                # would journal a started cycle as held).
                if not ordered:
                    answer = nxt
                break
            answer = nxt
        answer["start"] = starts[0] if starts else {}
        answer["starts"] = starts
        answer["gate_tickets_reaped"] = _reaped
        answer["sweep"] = sweep
        answer["takeover"] = takeover
        answer["reaped_idle_done"] = reaped_idle
        answer["reaped_dead_slots"] = reaped_dead
        answer["reaped_wedged"] = reaped_wedged
        answer["reaped_finished"] = reaped_finished
        answer["reaped_settling_idle"] = reaped_settling
        answer["reaped_session_not_ready"] = reaped_session_not_ready
        answer["reaped_blocked_takeover"] = reaped_blocked_takeover
        try:
            self._assign_refill_starts(
                str(host or self._host()).lower(), starts)
        except Exception:
            pass
        answer["account_rotation"] = rotation
        answer["project_ledger"] = ledger_cycle
        answer["melisa_sight"] = sight_cycle
        answer["melisa_audit"] = audit_cycle
        answer["disk_guard"] = disk_guard
        answer["reap_quarantine"] = self._reap_quarantine_state()
        # Job 743: supply 0 beside an actionable unproven gate is a named bug/
        # alarm, never LIMBO. Limbo is allowed only when every gate is proven
        # or every remaining gate is held/blocked and named.
        if ledger_cycle is not None and not ledger_cycle.get("error"):
            ledger_verdict = ledger_cycle.get("verdict") or {}
            supply_depth = int(ledger_verdict.get("supply") or 0)
            if (answer.get("decision") == melisa_pull.LIMBO
                    and not ledger_verdict.get("limbo", True)
                    and supply_depth > 0):
                # Dec 15 22:10 PT Dell: slot 2/2 decision limbo beside
                # supply 5. Listed supply existed; this host's eligible
                # supply was 0 that cycle (claimed/busy/routed rows).
                # That is no-dispatchable, never limbo: limbo is only
                # truly no eligible/listed supply (or owner stop).
                host_name = str(answer.get("host") or host
                                or self._host()).lower()
                reason = (
                    f"no-dispatchable on the {host_name}: eligible "
                    f"supply 0 beside listed supply {supply_depth}; "
                    "not limbo, Melisa re-pulls next cycle")
                answer["decision"] = melisa_pull.NO_DISPATCHABLE
                answer["limbo"] = False
                answer["reason"] = reason
                answer["start"] = {"started": False,
                                   "via": "no-dispatchable",
                                   "decision": melisa_pull.NO_DISPATCHABLE,
                                   "task_id": "", "reason": reason}
                answer["starts"] = [dict(answer["start"])]
            elif (answer.get("decision") == melisa_pull.LIMBO
                    and not ledger_verdict.get("limbo", True)
                    and supply_depth == 0):
                alarm = (ledger_verdict.get("alarm")
                         or "supply 0 beside unproven gates is a bug")
                answer["alarm"] = alarm
                answer["ledger_alarm"] = True
                answer["decision"] = "alarm"
                answer["limbo"] = False
                answer["reason"] = alarm
                answer["start"] = {"started": False, "via": "alarm",
                                   "decision": "alarm", "task_id": "",
                                   "reason": alarm}
                answer["starts"] = [dict(answer["start"])]
        return answer

    def grouping_decision(self, task_id: str, *, host: str | None = None,
                            supply=None) -> dict:
        """Melisa's recorded grouping decision for a claimed task.

        Grouped only with benefit evidence (same Part + shared
        files / dependency / quantified efficiency, both small,
        prompt in budget); otherwise single with the refusal named.
        The decision is journaled either way. Dispatch-stopped is
        honored by the caller before any claim/take: this only
        decides, it never starts Dan.
        """
        name = str(host or self._host()).lower()
        entries = getattr(self, "_one_list_entries", {}) or {}
        primary_row = None
        rows = supply
        if rows is None:
            rows = self.approved_supply()
        candidates = []
        for row in rows or []:
            row_id = str(getattr(row, "task_id", "") or
                         (row.get("task_id") if isinstance(row, dict)
                          else ""))
            normalized = slot_grouping.normalize(
                row, entries.get(row_id))
            if row_id == task_id:
                primary_row = normalized
            elif row_id:
                candidates.append(normalized)
        if primary_row is None:
            entry = entries.get(task_id) or {"task_id": task_id}
            task = None
            try:
                from curator.config import load_settings
                from curator.tasks import TaskStore

                task = TaskStore(
                    load_settings().data_dir / "tasks").load(task_id)
            except Exception:
                task = None
            primary_row = slot_grouping.normalize(
                task if task is not None else entry, entry)
        decision = slot_grouping.decide(
            primary_row, candidates, host=name)
        slot_grouping.record_decision(self.settings.data_dir, decision)
        return decision

    def relist_owed_group_subtasks(self, *, host: str | None = None) -> list:
        """Re-list grouped subtasks left open by a partial close.

        Runs only while dispatching is on (the caller checks the
        toggle first): while stopped the queue is held exactly.
        A subtask already listed/complete is dropped from owed.
        """
        name = str(host or self._host()).lower()
        folder = Path(self.settings.data_dir) / slot_grouping.GROUPS_DIR_NAME
        relisted = []
        if not folder.is_dir():
            return relisted
        for path in sorted(folder.glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            owed = list(payload.get("relist_owed") or [])
            if not owed:
                continue
            subtasks = {sub.get("task_id"): sub
                        for sub in payload.get("subtasks") or []}
            still_owed = []
            for task_id in owed:
                sub = subtasks.get(task_id) or {}
                primary = (payload.get("task_ids") or [""])[0]
                entry = {
                    "task_id": task_id,
                    "title": sub.get("title") or task_id,
                    "name": sub.get("title") or task_id,
                    "branch": sub.get("branch") or "",
                    "part": sub.get("part") or "",
                    "overall_project": sub.get("overall_project") or "",
                    "project_id": sub.get("project_id") or "cos",
                    "allowed_paths": sub.get("allowed_paths") or [],
                    "acceptance": sub.get("acceptance") or [],
                    "probe_test": sub.get("probe_test") or "",
                    "queue_priority": 100,
                    "group_relist": primary,
                    "settled_at": now_iso(),
                    "added_reason": (
                        "grouped slot partial close: subtask stayed "
                        "open on its own proof, Melisa re-lists it"),
                }
                try:
                    answer = self._one_list().add(
                        entry, added_by="melisa", resume=True,
                        reopen_id=(
                            f"group-relist-{primary}-{task_id}-"
                            f"{payload.get('decided_at') or ''}"))
                except Exception:
                    answer = {}
                if answer.get("added") or answer.get("duplicate"):
                    relisted.append(task_id)
                else:
                    still_owed.append(task_id)
            if still_owed != owed:
                payload["relist_owed"] = still_owed
                try:
                    path.write_text(
                        json.dumps(payload, indent=2, sort_keys=True),
                        encoding="utf-8")
                except OSError:
                    pass
        return relisted

    def start_claimed(self, answer: dict, *, host: str | None = None) -> dict:
        """Job 472: the task this host just claimed starts Dan now.

        The start is Melisa's one builder step (``dispatch``): the job's
        worktree and prompt are prepared and Dan is started with the configured
        Freebuff binary in this host's own session, holding the device claim the
        pull created. There is no second start path and no manager-direct or
        SSH start here: a start that did not come through this step is refused
        by name (``melisa_pull.manager_direct_refusal``). A ``slot-full`` or a
        LIMBO pull starts nothing and names why.
        """
        name = str(host or self._host()).lower()
        decision = str(answer.get("decision") or "")
        if decision != melisa_pull.CLAIMED:
            return {
                "started": False,
                "via": "builder",
                "task_id": str(answer.get("task_id") or ""),
                "decision": decision,
                "reason": (
                    f"the {name} pull decided {decision or 'nothing'}; no Dan was "
                    "started (slot-full and LIMBO are named, not started)"
                ),
            }
        task_id = str(answer.get("task_id") or "")
        # Dec 14 churn guard: never order a driver into a full worktree
        # lane. The manager would only block worktree_limit, write a new
        # blocked record, and burn the one-list take; repeat every cycle.
        # Counted worktrees are the manager's own truth (held idle-done
        # dirs excluded); at cap this is a named slot-full, claim
        # released, no take, no Dan ordered, no blocked record.
        if getattr(self.settings, "batch_worktree", None):
            try:
                from curator_team.clearing import slot_truth as _wt_truth
                _truth = _wt_truth(
                    Path(self.settings.data_dir) / "worktrees",
                    self.settings.batch_worktree,
                    holder=self.store.slot_holder,
                    jobs=self.store,
                )
                _counted = len(_truth.counted)
                _gating = len(getattr(_truth, "gating", ()) or ())
                _building = _counted - _gating
                _cap = self._slot_cap(name)
                _bound = melisa_pull.holder_bound(name, _cap)
            except Exception:
                _counted, _gating, _building, _cap, _bound = 0, 0, 0, 0, 0
            # Holder bound never blocks beside empty building seats
            # (Dec 16 09:28 PT); building cap is the only slot-full.
            if _cap and _building >= _cap:
                try:
                    self.claims.release(task_id, host=name)
                except Exception:
                    pass
                return {"started": False, "via": "slot-full-worktree",
                        "task_id": task_id, "decision": decision,
                        "code": "slot-full-worktree",
                        "counted": _counted, "cap": _bound,
                        "building": _building, "gating": _gating,
                        "reason": (f"the {name} worktree lane is full "
                                   f"(building {_building}/{_cap}, holders "
                                   f"{_counted}/{_bound} incl {_gating} "
                                   "gating); no driver was ordered, the "
                                   "one-list take was not burned, and no "
                                   "blocked record was written")}
        daily_hold = self._daily_limit_hold(name)
        if daily_hold is not None:
            try:
                self.claims.release(task_id, host=name)
            except Exception:
                pass
            return {
                "started": False,
                "via": "daily-limit-hold",
                "task_id": task_id,
                "decision": decision,
                "daily_limit_hold": daily_hold,
                "reason": daily_hold["reason"] + "; the claim is released, the entry stays on the one list, and no Dan was started",
            }
        # Per-host account lease: an account this host owns (stacking
        # allowed) or may own, leased before the one-list take so a
        # lease hold burns no entry. Another host's account is never
        # started on.
        lease = self._lease_account(task_id)
        if lease is not None and lease.get("decision") != "leased":
            try:
                self.claims.release(task_id, host=name)
            except Exception:
                pass
            _lease_code = str(lease.get("code")
                              or "account-lease-hold")
            if _lease_code == "account-lease-hold" and \
                    "lease key" in str(lease.get("reason") or "") and \
                    "already leases" in str(lease.get("reason") or ""):
                _lease_code = "lease-key-elsewhere"
            return {
                "started": False, "via": "account-lease-hold",
                "task_id": task_id, "decision": decision,
                "code": _lease_code,
                "account_lease": lease,
                "reason": lease.get("reason") or "account-lease hold",
            }
        leased_account = str((lease or {}).get("account") or "")
        # Dec 16 grouping: Melisa decides group-vs-single on benefit
        # evidence before any take; the decision is journaled either
        # way. Grouping only on the live one-list path; a grouping
        # failure downgrades to single, never blocks the slot.
        grouping = {"grouped": False, "task_ids": [task_id],
                    "refused_reason": "single: not the live one-list path"}
        group_secondary = ""
        if self._task_supply is None and one_list.enabled() \
                and getattr(self.settings, "batch_worktree", None):
            try:
                grouping = self.grouping_decision(task_id, host=name)
            except Exception as exc:
                grouping = {"grouped": False, "task_ids": [task_id],
                            "refused_reason":
                            f"single: grouping decision failed ({exc})"[:300]}
            if grouping.get("grouped"):
                group_secondary = str(grouping["task_ids"][1])
                try:
                    claim2 = self.claims.claim(group_secondary, host=name)
                except Exception as exc:
                    claim2 = {"claimed": False, "reason": str(exc)}
                if not claim2.get("claimed"):
                    grouping = {**grouping, "grouped": False,
                                "task_ids": [task_id],
                                "refused_reason":
                                f"single: grouped candidate "
                                f"{group_secondary} claim refused "
                                f"({claim2.get('reason')})"}
                    slot_grouping.record_decision(
                        self.settings.data_dir, grouping)
                    group_secondary = ""
        # One list (Vincent Dec 13): taking the job removes it from the
        # single shared list atomically, before Dan is ordered. A failed
        # take means another Melisa took it first: release and stand down.
        if self._task_supply is None and one_list.enabled():
            try:
                taken = self._one_list_take(task_id, name)
            except Exception as exc:
                taken = {"taken": False, "reason": f"one-list unreachable: {exc}"}
            if not taken.get("taken"):
                self._release_account_lease(task_id)
                try:
                    self.claims.release(task_id, host=name)
                except Exception:
                    pass
                if group_secondary:
                    try:
                        self.claims.release(group_secondary, host=name)
                    except Exception:
                        pass
                return {"started": False, "via": "one-list", "task_id": task_id,
                        "decision": decision, "code": "one-list-taken-elsewhere",
                        "grouping": grouping,
                        "reason": f"the {name} Melisa did not take {task_id}: "
                                  f"{taken.get('reason')}; no Dan was ordered"}
            # Job 667: the take-remove is journaled with its host, so the
            # proof names which Melisa took the entry off the list.
            self._record_one_list_take(task_id, name, taken)
            if group_secondary:
                try:
                    taken2 = self._one_list_take(group_secondary, name)
                except Exception as exc:
                    taken2 = {"taken": False, "reason": str(exc)}
                if taken2.get("taken"):
                    self._record_one_list_take(
                        group_secondary, name, taken2)
                    slot_grouping.write_group_record(
                        self.settings.data_dir, grouping, host=name)
                else:
                    # Secondary taken elsewhere: primary still runs
                    # single; grouping downgrade is recorded, the
                    # slot is never lost to a grouping race.
                    try:
                        self.claims.release(group_secondary, host=name)
                    except Exception:
                        pass
                    grouping = {**grouping, "grouped": False,
                                "task_ids": [task_id],
                                "refused_reason":
                                f"single: grouped candidate "
                                f"{group_secondary} taken elsewhere "
                                f"({taken2.get('reason')})"}
                    slot_grouping.record_decision(
                        self.settings.data_dir, grouping)
                    group_secondary = ""
        # Melisa-routed (518): with a batch configured, Melisa herself orders
        # Dan's driver for the task she claimed. The driver authorizes through
        # Melisa's builder step and drives Dan; nobody else orders him.
        if getattr(self.settings, "batch_worktree", None):
            try:
                ordered = self._order_driver(
                    task_id, host=name, account=leased_account,
                    group_task_ids=(grouping.get("task_ids")
                                    if group_secondary else None))
            except Exception as exc:
                self._release_account_lease(task_id)
                return {"started": False, "via": "melisa-order", "task_id": task_id,
                        "decision": decision, "grouping": grouping,
                        "reason": f"Melisa could not order Dan's driver: {type(exc).__name__}: {exc}"[:600]}
            return {"started": True, "via": "melisa-order", "task_id": task_id,
                    "decision": decision, "driver": ordered,
                    "grouping": grouping,
                    "account": leased_account, "account_lease": lease,
                    "reason": f"the {name} Melisa pulled {task_id} and ordered Dan's driver herself"
                              + (f" (grouped slot: {grouping.get('reason')})"
                                 if group_secondary else
                                 f" (single: {grouping.get('refused_reason')})")}
        job = self._authorized_job_for(task_id)
        if job is None:
            return {
                "started": False,
                "via": "builder",
                "task_id": task_id,
                "decision": decision,
                "reason": (
                    f"the {name} pulled {task_id}, but this host holds no authorized "
                    "job record for it; no Dan was started and the claim is kept"
                ),
            }
        refusal = melisa_pull.manager_direct_refusal("builder", host=name)
        if refusal:
            return {
                "started": False,
                "via": "builder",
                "task_id": task_id,
                "job_id": job.job_id,
                "decision": decision,
                "reason": refusal,
            }
        try:
            result = self.dispatch(job.job_id)
        except TeamContractError as exc:
            return {
                "started": False,
                "via": "builder",
                "task_id": task_id,
                "job_id": job.job_id,
                "decision": decision,
                "reason": str(exc)[:600],
            }
        return {
            "started": True,
            "via": "builder",
            "task_id": task_id,
            "job_id": job.job_id,
            "decision": decision,
            "state": result.get("state"),
            "result": result.get("result"),
            "reason": (
                f"the {name} pulled {task_id} and Melisa's builder step started "
                f"job {job.job_id} with the configured Freebuff binary"
            ),
        }

    def _authorized_job_for(self, task_id: str):
        """The authorized job record on this host for one task, or ``None``."""
        wanted = str(task_id or "").strip()
        if not wanted:
            return None
        for job in self.store.all():
            if job.state != "authorized":
                continue
            if str(job.spec.get("task_id") or "").strip() == wanted:
                return job
        return None

    def _one_list(self):
        """The one literal list: local store on the Mac, resilient client
        elsewhere. Dec 14: the Mac list server dies with Mac Melisa, so
        Dell/Surface go through ResilientOneList — cache + host-routed
        fallback + pending-take replay — instead of LIMBO supply 0."""
        host = str(getattr(self.settings, "host", "") or "").lower()
        if host == "mac":
            return one_list.OneListStore(Path(self.settings.data_dir) / one_list.LIST_NAME)
        cached = getattr(self, "_resilient_one_list", None)
        if cached is None:
            cached = one_list.ResilientOneList(
                # Dec 16 17:21 PT: a 3s bridge timeout under Mac
                # load read as list-unreachable; Dell/Surface sat
                # listed 0 / supply 0 beside Q135 for minutes.
                one_list.OneListClient(self.key, caller=f"melisa-{host}",
                                       timeout=8.0),
                data_dir=self.settings.data_dir, host=host)
            self._resilient_one_list = cached
        return cached

    def account_rotation(self):
        """This device's Freebuff Google-account rotation (labels only)."""
        return freebuff_accounts.AccountRotation(
            self.settings.data_dir, host=self._host())

    def _one_list_take(self, task_id: str, host: str) -> dict:
        return self._one_list().take(task_id, host=host)

    def _queue_journal(self):
        """Job 667: the journal Curator's queue proof is written in, or None."""
        try:
            from curator_team.queue_proof import JOURNAL_NAME, QueueJournal

            return QueueJournal(Path(self.settings.data_dir) / JOURNAL_NAME)
        except Exception:
            return None

    def _record_one_list_take(self, task_id: str, host: str, taken: dict) -> None:
        """Journal one take-remove; a journal failure is named, never raised."""
        journal = self._queue_journal()
        if journal is None:
            return
        try:
            from curator_team import queue_proof

            entry = dict(taken.get("entry") or {"task_id": task_id})
            record = queue_proof.record_take(
                journal, entry, host=host, removed=bool(taken.get("taken"))
            )
            if not record.get("recorded"):
                self._audit(
                    None,
                    "queue-proof-take-refused",
                    {"task": task_id, "host": host,
                     "reason": record.get("refused")},
                )
        except Exception:
            return

    def _record_one_list_build(self, job, outcome, host: str) -> None:
        """Job 667: journal Dan's build and its commit for the queued task."""
        journal = self._queue_journal()
        if journal is None:
            return
        spec = getattr(job, "spec", None) or {}
        task_id = str(spec.get("task_id") or "")
        if not task_id:
            return
        evidence = getattr(outcome, "evidence", None) or {}
        commit = str(evidence.get("head_sha") or "")
        if not commit:
            commits = list(evidence.get("commits") or [])
            commit = str(commits[-1]) if commits else ""
        try:
            from curator_team import queue_proof

            queue_proof.record_build(
                journal, task_id, host=host,
                commit=commit, via="builder",
            )
        except Exception:
            return

    def approved_supply(self) -> list:
        """Supply is the one literal list (Vincent Dec 13): Curator adds,
        Melisas remove as they take. Entries map to this host's approved
        task records; a job not on the list is never dispatchable, and an
        unreachable list means no supply (fail closed, named)."""
        if self._task_supply is not None:
            rows = list(self._task_supply() or [])
        elif not one_list.enabled():
            rows = []
        else:
            try:
                from curator.config import load_settings
                from curator.tasks import TaskStore
                from curator_team.queueing import queue_order
                peek = self._one_list().peek()
                entries = peek.get("entries") or []
                # Dec 15 2026 owner stop: under the one-list hold only
                # MELISA-PROOF entries are supply on this host; COS entries
                # stay listed, preserved, and are never claimed into a
                # refused take (claim churn beside a stopped list).
                if peek.get("hold"):
                    entries = [e for e in entries
                               if one_list.PROOF_MARKER in str(e.get("title") or "")]
                _task_store = TaskStore(load_settings().data_dir / "tasks")
                local = {str(getattr(t, "task_id", "")): t
                         for t in _task_store.all()
                         if str(getattr(t, "state", "")) == "approved"}
                # Dec 15 20:05 PT refill root: a ledger slice entry added
                # by the host whose task copy is approved is invisible on
                # hosts whose copy settled complete/interrupted, so Mac
                # and Dell read LIMBO beside listed supply while Surface
                # took every slice. A listed slice for an unproven,
                # unparked gate is dispatchable work on every host:
                # re-approve this host's settled copy (folded is not
                # proven). Proven/held/parked gates are never revived
                # here, and the Mac one-list take refusal still guards
                # a stale local ledger copy.
                try:
                    from curator_team import project_ledger as _pl
                    _ledger = _pl.load_ledger(self.settings.data_dir) or {}
                    _gates = {str(g.get("id") or ""): g
                              for g in (_ledger.get("gates") or [])
                              if isinstance(g, dict)}
                    _all_local = {str(getattr(t, "task_id", "")): t
                                  for t in _task_store.all()}
                    for _entry in entries:
                        _gate_id = str(_entry.get("ledger_gate") or "")
                        _tid = str(_entry.get("task_id") or "")
                        if not _gate_id or not _tid:
                            continue
                        _gate = _gates.get(_gate_id)
                        if _gate is None:
                            continue
                        if str(_gate.get("state") or _gate.get("status")
                               or "") in {"proven", "held", "blocked"}:
                            continue
                        if _pl._parked_until(_gate, _pl._moment(None)) is not None:
                            continue
                        if _tid in local:
                            continue
                        _task = _all_local.get(_tid)
                        if _task is None:
                            # Dec 15 22:34 PT Mac 1/3 beside listed 6:
                            # successor minted on Dell, no Mac task
                            # copy, eligible 0. Materialize from the
                            # validated shared entry itself.
                            _task = _pl.materialize_entry_task(
                                _task_store, _entry,
                                host=self._host())
                            if _task is None:
                                continue
                            local[_tid] = _task
                            continue
                        # 855 same-path: cancelled/rejected is terminal;
                        # Melisa never re-approves it (complete/blocked
                        # folded-not-done reopen below is preserved).
                        if str(getattr(_task, "state", "")) not in {
                                "blocked", "interrupted",
                                "complete", "failed", "paused"}:
                            continue
                        # Proven-complete is done: never revive it.
                        # Proof-incomplete (legacy complete-ev0) listed
                        # for an unproven gate is still work.
                        if str(getattr(_task, "state", "")) == "complete":
                            from curator.tasks import qualifying_evidence as _qe
                            if _qe(_task) is not None:
                                continue
                        _task.state = "approved"
                        try:
                            _task.note(
                                "approved", "melisa",
                                f"Job 743 listed slice for unproven gate "
                                f"{_gate_id} re-approved on this host; "
                                "settled copy is not proof")
                        except Exception:
                            pass
                        _task_store.save(_task)
                        local[_tid] = _task
                except Exception:
                    pass
                # Audit promotion supply: a promoted finding entry
                # minted on Mac is dispatchable on every host;
                # materialize the approved record from the validated
                # entry where this host has no copy. Cancelled/
                # rejected/complete copies never revive (materialize
                # returns None for them).
                try:
                    from curator_team.melisa_audit_promotion import (
                        materialize_audit_entry_task)
                    _all_local_audit = {
                        str(getattr(t, "task_id", "")): t
                        for t in _task_store.all()}
                    for _entry in entries:
                        _tid = str(_entry.get("task_id") or "")
                        if not _entry.get("audit_finding_id") or (
                                not _tid) or _tid in local:
                            continue
                        if _tid in _all_local_audit:
                            continue
                        _task = materialize_audit_entry_task(
                            _task_store, _entry, host=self._host())
                        if _task is not None:
                            local[_tid] = _task
                except Exception:
                    pass
                # Dec 16 18:38 PT Mac refill root: same settled-copy
                # trap for explicit resume entries (incoming-135
                # 719/839): record complete-ev0, entry resume-exempt
                # and durable, but local approved map excludes it, so
                # eligible supply read 0 beside Q2 and empty Mac
                # slots. Re-approve the settled copy when evidence
                # is zero; cancelled/rejected/paused and
                # complete-with-evidence never revive.
                try:
                    _all_local2 = {str(getattr(t, "task_id", "")): t
                                   for t in _task_store.all()}
                    for _entry in entries:
                        _tid = str(_entry.get("task_id") or "")
                        if not _tid or _tid in local:
                            continue
                        if not one_list.resume_exempt(_entry):
                            continue
                        _task = _all_local2.get(_tid)
                        if _task is None:
                            continue
                        if str(getattr(_task, "state", "")) not in {
                                "complete", "blocked", "interrupted",
                                "failed"}:
                            continue
                        # Proof-incomplete may carry non-qualifying
                        # evidence; only qualifying proof is done.
                        from curator.tasks import qualifying_evidence as _qe2
                        if _qe2(_task) is not None:
                            continue
                        _task.state = "approved"
                        try:
                            _task.note(
                                "approved", "melisa",
                                "explicit resume entry listed; settled "
                                "complete-ev0 copy re-approved on this "
                                "host, folded is not proven")
                        except Exception:
                            pass
                        _task_store.save(_task)
                        local[_tid] = _task
                except Exception:
                    pass
                # The one list is literal: its entry priority/added order is
                # the take order. Ordering by the task record priority
                # instead took 725 ahead of top-listed 719/714 (Dec 15).
                self._one_list_entries = {
                    str(e.get("task_id") or ""): e for e in entries}
                rows = [local[e["task_id"]] for e in sorted(
                    entries,
                    key=lambda e: (-int(e.get("queue_priority") or 0),
                                   str(e.get("added_at") or ""),
                                   str(e.get("task_id") or "")))
                    if e.get("task_id") in local]
                # Entry-carried dispatch flags ride the task row so the
                # pull can honor them: an explicit routed_host pin and
                # the Melisa-proof mark (the only dispatch limbo allows).
                for _row in rows:
                    _entry = self._one_list_entries.get(
                        str(getattr(_row, "task_id", "") or "")) or {}
                    try:
                        # The Mac-hosted list may run older code that drops
                        # unknown entry fields (Dec 15: routed_host and
                        # melisa_proof never survived the add), so the
                        # MELISA-PROOF title marker + explicit host
                        # direction in the entry title are read too.
                        _title = str(_entry.get("title") or "")
                        _row.routed_host = str(_entry.get("routed_host") or "")
                        if not _row.routed_host and "MELISA-PROOF" in _title:
                            from curator_team.build_host import device_hint

                            class _Hint:
                                title = _title
                                display_name = ""

                            _row.routed_host = device_hint(_Hint())
                        _row.melisa_proof = bool(
                            _entry.get("melisa_proof")
                            or "MELISA-PROOF" in _title)
                    except Exception:
                        pass
                self._one_list_error = ""
            except Exception as exc:
                self._one_list_error = f"{type(exc).__name__}: {exc}"[:300]
                rows = []
        records = list(self.store.all())
        # Dec 15 20:15-20:27 PT Dell limbo root: every listed slice
        # Dell could take carried a folded job record from Dell's own
        # earlier run, so eligible supply was 0 beside supply_depth 10.
        # Folded stays busy here -- the manager fold-skips a folded
        # task ("work landed, dispatches nothing"), proven live when
        # Dell ordered two revived slices and both fold-skipped. The
        # supply fix is in the ledger: a folded listed entry is dead
        # and its unproven gate mints a fresh successor slice with no
        # folded record, which this filter lets through.
        busy = {str((j.spec or {}).get("task_id") or "") for j in records
                if j.state in {"dispatched", "running", "reported", "folded"}}
        # Dec 14 2026 Surface dispatch churn: a strand_needs_owner task
        # (branch holds commits beyond base; resume/adopt card waits for
        # the owner) re-entered supply every cycle, so Melisa burned a
        # claim + manage + attempt (13 by 12:42 PT) on work only the
        # owner can unblock, rotating through stranded tasks instead of
        # refilling the slot. Owner-gated tasks are not supply for
        # STRAND_OWNER_GATE_SECONDS after the card; then one re-probe
        # re-cards if the strand is still there, so a strand the owner
        # resolved by hand is never stranded for ever by this guard.
        owner_gated = set()
        _now = time.time()
        def _resumed(row, stamps=()):
            # An explicit Curator resume (reopen_id on the list entry)
            # listed after the card/settle it answers is exempt from
            # that evidence (Dec 16 16:57 PT incoming-135 root: the
            # detailed entries were excluded by the very strand card
            # the resume answered, so Melisa never took them).
            _rt = str(getattr(row, "task_id", "") or
                      (row.get("task_id") if isinstance(row, dict)
                       else ""))
            entry = (getattr(self, "_one_list_entries", {}) or {}).get(_rt) or {}
            return one_list.resume_exempt(entry, *stamps)
        # Dec 16 13:11 PT: the blanket 6h strand gate excluded all
        # 56 mapped Mac queue entries (eligible 0 beside listed 59,
        # Mac 0/6) because their adopt budgets were burned by infra
        # settles, not substantive Dan runs. Gate only a strand
        # whose substantive budget is spent (one_list helper, same
        # truth the manager adopt limit and producer depth use).
        _records_by_task = {}
        for j in records:
            _rtid = str((j.spec or {}).get("task_id") or "")
            if _rtid:
                _records_by_task.setdefault(_rtid, []).append(j)
        for _row in rows:
            _rtid = str(getattr(_row, "task_id", "") or
                        (_row.get("task_id") if isinstance(_row, dict)
                         else ""))
            if not _rtid or _rtid in busy:
                continue
            _related = _records_by_task.get(_rtid, [])
            if one_list.strand_owner_gated(
                    _row, _related, _now,
                    gate_seconds=STRAND_OWNER_GATE_SECONDS) and not _resumed(
                    _row, (one_list.strand_card_stamp(_related),)):
                owner_gated.add(_rtid)
        def _tid(row):
            return str(getattr(row, "task_id", "") or (row.get("task_id") if isinstance(row, dict) else ""))
        def _branch(row):
            return str(getattr(row, "branch", "") or (row.get("branch") if isinstance(row, dict) else ""))
        # Dec 13 Dell refill root: excluding every task whose branch
        # exists (job 531) stranded ALL Dell supply — interrupted jobs
        # keep their branch after the worktree is deleted, so no Dell
        # task was ever dispatchable again and the freed slot stayed
        # empty beside approved work. The driver now adopts an unowned
        # branch checked out nowhere live (commits preserved; a head
        # contained in the base is refreshed), the manager fold-skips
        # landed work and completes its label, and a live owner claim
        # still stands the dispatch down by name. Supply therefore
        # excludes only busy records and live claims.
        # Dec 14 2026 Surface sustained refill: a task whose branch
        # already holds unmerged old-base commits is not supply either.
        # The producer stopped counting it toward depth, but Melisa
        # still took it in queue order as each owner gate lapsed, and
        # the third slot churned strand_needs_owner/out_of_scope cards
        # beside two sustained Dan instead of building fresh work
        # (611/612/2571/3569 sat dispatchable behind them). Its
        # successor on a fresh branch is the supply. Cached briefly:
        # pull runs every serve cycle and the branch set moves slowly.
        _cache = getattr(self, "_unmerged_branch_cache", None)
        if _cache is None or _now - _cache[0] > 60:
            try:
                from curator_team.supply_producer import _unmerged_branches
                _unmerged = _unmerged_branches(self.settings)
            except Exception:
                _unmerged = set()
            self._unmerged_branch_cache = (_now, _unmerged)
        else:
            _unmerged = _cache[1]
        # _resumed defined above with the owner-gate exemption.
        # Dec 15 22:47 PT Mac starvation: Queued 10, eligible 1,
        # Slot 3 empty, no-dispatchable. Every queued named job
        # was approved with latest outcome interrupted/
        # tests_failed -- resumable, branch commits preserved --
        # and the blanket unmerged-branch exclusion above made
        # all of them invisible on Mac. Strand churn is already
        # owner-gated by outcome (owner_gated) with an adopt
        # limit in the producer; an unmerged branch by itself is
        # a resume, not a strand. The driver adopts the unowned
        # branch and fold-skip completes landed work.
        return [t for t in rows
                if not one_list.SUCCESSOR_TITLE_RE.search(
                    str(getattr(t, "title", "") or ""))
                and _tid(t) not in busy
                and _tid(t) not in owner_gated
                and not (self.claims.holder(_tid(t)) and not self.claims.holder(_tid(t)).get("expired"))]

    def _existing_branches(self) -> set:
        """Local branch names in the batch checkout; empty on any failure.

        Job 531 supply guard. A git failure must never starve supply, so
        an unreadable checkout answers empty and the old behaviour holds.
        """
        batch = getattr(self.settings, "batch_worktree", None)
        if not batch:
            return set()
        try:
            out = subprocess.run(
                ["git", "-C", str(batch), "for-each-ref",
                 "--format=%(refname:short)", "refs/heads"],
                capture_output=True, text=True, timeout=10,
            )
        except Exception:
            return set()
        if out.returncode != 0:
            return set()
        return {line.strip() for line in out.stdout.splitlines() if line.strip()}

    def _order_driver(self, task_id: str, *, host: str,
                      account: str = "", group_task_ids=None) -> dict:
        if self._driver_launcher is not None:
            return dict(self._driver_launcher(task_id, host=host) or {})
        batch = Path(self.settings.batch_worktree)
        argv = [sys.executable, "-m", "curator_team.cli", "manage", task_id]
        if getattr(self.settings, "config_path", None):
            argv += ["--config", str(self.settings.config_path)]
        argv += ["--batch-branch", str(self.settings.batch_branch or "cos/operational-status-20261203"),
                 "--batch-worktree", str(batch)]
        env = dict(os.environ)
        env["PYTHONPATH"] = str(batch / "src")
        env["COS_MELISA_ORDER"] = f"{host}:{task_id}"
        if group_task_ids:
            # Grouped slot: the manager reads the group record for
            # the per-subtask prompt/close; ids ride the order too.
            env["COS_GROUP_TASKS"] = ",".join(group_task_ids)
            env["COS_GROUP_RECORD"] = str(slot_grouping.group_record_path(
                self.settings.data_dir, task_id))
        # Fleet account lease: Dan launches under the label Melisa
        # leased for this task on this host -- Mac by
        # FREEBUFF_CONFIG_DIR profile, Dell/Surface by profile HOME.
        # The manager starts only on this grant (no local choose, no
        # select fallback). Labels only, no credentials.
        accounts = self._accounts_state()
        label = str(account or "")
        if not label and accounts is not None \
                and not self._fleet_active():
            label = accounts["current"]
        if label:
            env["COS_FREEBUFF_ACCOUNT"] = label
            env["COS_FREEBUFF_LEASE_KEY"] = str(task_id)
            env["COS_FREEBUFF_HOST"] = host
            rotation = freebuff_accounts.rotation_from_settings(
                self.settings, clock=self.clock)
            profile = rotation.profile(
                fleet_accounts.normalize_label(label))
            if host == "mac" and profile is not None:
                env["COS_FREEBUFF_CONFIG_DIR"] = str(profile.config_dir)
            elif label in freebuff_accounts.ACCOUNT_LABELS:
                env["COS_FREEBUFF_HOME"] = str(
                    freebuff_accounts.profile_home(
                        self.settings.data_dir, label, Path.home()))
            elif fleet_accounts.local_label(label):
                env["COS_FREEBUFF_HOME"] = str(
                    freebuff_accounts.profile_home(
                        self.settings.data_dir,
                        fleet_accounts.local_label(label), Path.home()))
        elif self._fleet_active():
            raise MelisaLaunchError(
                "account-lease hold: no fleet account grant for "
                f"{task_id} on {host}; Dan is not ordered without a "
                "host-owned account grant")
        log_dir = Path(self.settings.data_dir) / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"melisa-manage-{task_id}.log"
        with open(log_path, "ab") as handle:
            proc = subprocess.Popen(argv, cwd=str(batch), env=env, stdin=subprocess.DEVNULL,
                                    stdout=handle, stderr=subprocess.STDOUT,
                                    start_new_session=True, close_fds=True)
        return {"pid": proc.pid, "log": str(log_path), "argv": argv, "order": env["COS_MELISA_ORDER"], "account": env.get("COS_FREEBUFF_ACCOUNT", "")}

    def pull(
        self,
        tasks=None,
        *,
        host: str | None = None,
        live_jobs: int | None = None,
        now=None,
    ) -> dict:
        """Pull one task for this device from the overall approved list.

        The list is this host's authorized jobs unless the caller passes the
        overall list. Slots are the device's own cap (Mac 3 / Dell 2 /
        Surface 3); a full device is a named ``slot-full`` and no list at all
        is a named LIMBO. The claim this pulls is the only claim on the task,
        so every device pulls a different task.

        Job 498: the supply adapter reads an authorized Job's task id, branch
        and title out of its spec, so the pull claims instead of raising. The
        used slots are the ones this host can prove (a live claim, its own
        session or a fresh heartbeat); a dead dispatch is a named phantom and
        does not keep the slot. The list source and its size ride the answer
        and the audit row.
        """
        name = str(host or self._host()).lower()
        dispatch = self._dispatch_state()
        if not dispatch.get("enabled"):
            reason = (
                f"dispatching stopped by "
                f"{dispatch.get('changed_by') or 'owner'}: "
                f"{dispatch.get('reason') or 'dispatching stopped'}; "
                "no claim made, building Dan undisturbed")
            return {"decision": "dispatch-stopped", "host": name,
                    "claimed": False, "claim": {},
                    "dispatch": dispatch, "reason": reason,
                    "start": {"started": False,
                              "via": "dispatch-stopped",
                              "decision": "dispatch-stopped",
                              "task_id": "", "reason": reason},
                    "starts": [{"started": False,
                                "via": "dispatch-stopped",
                                "decision": "dispatch-stopped",
                                "task_id": "", "reason": reason}]}
        if tasks is None:
            tasks = self.approved_supply()
            source = "the one literal list (Curator adds, Melisas remove)"
            if not tasks and (self._task_supply is not None or not one_list.enabled()):
                tasks = [job for job in self.store.all() if job.state == "authorized"]
                source = "the authorized jobs in this host's job store"
        else:
            source = "the overall approved list the caller passed"
        all_jobs = self.store.all()
        # Dec 14 2026 claim churn: a task whose manager finished blocked /
        # interrupted kept this host's 30-min claim, so approved_supply
        # excluded it and the slot starved beside supply. Release this
        # host's claim when the job record is settled and its pane is not
        # proven working; a working pane keeps its claim.
        try:
            by_task = {}
            for job in all_jobs:
                # Claims are keyed by job_id on the real dispatch path
                # (claim(job.job_id)) beside the task claim; task_id keys
                # alone never matched them, so settled jobs kept dead
                # claims (Dec 15 Mac 709 / Dell proof).
                for tid in {str((job.spec or {}).get("task_id") or ""),
                            str(job.job_id or "")}:
                    if tid:
                        by_task.setdefault(tid, []).append(job)
            for held in self.claims.all():
                if held.get("expired") or str(held.get("host") or "") != name:
                    continue
                tid = str(held.get("task_id") or "")
                jobs = by_task.get(tid) or []
                settled = [j for j in jobs if j.state in
                           {"blocked", "interrupted", "failed", "cancelled", "folded"}]
                if not settled or len(settled) != len(jobs):
                    continue
                if any(self._pane_working(j.job_id) is True for j in settled):
                    continue
                self.claims.release(tid, host=name)
        except Exception:
            pass
        truth = melisa_pull.slot_truth(
            all_jobs,
            host=name,
            claims=self.claims,
            session_alive=self._session_evidence,
            now=now,
            pane_working=self._pane_working,
        )
        # Slot truth union (Mac+Dell Dec 14): a working Dan pane holds a
        # slot whatever its record reads, and live_jobs is a floor for
        # in-flight starts, never a replacement for live truth.
        # Dec 15 2026 Dell wedge correction: counting EVERY live fb-j
        # pane (the old union) counted two welcome-screen not_started
        # panes (696/738, prompt unsent, zero work) as slot-full 2/2, so
        # Melisa never refilled and never reaped. A pane holds a slot
        # when it is working, or when its record evidence holds (young
        # dispatch, live claim/session inside the heartbeat window --
        # slot_truth above). A proven wedged pane is named in
        # wedged_panes and holds nothing; reap_wedged_panes clears it.
        working_panes = sorted(set(self._live_working_panes())
                               | set(self._working_pane_sessions(name)))
        truth["working_panes"] = working_panes
        live_panes = self._live_panes()
        truth["live_panes"] = live_panes
        truth["wedged_panes"] = self._wedged_pane_sessions(name)
        # In-flight ordered starts (Dec 15 proof P3): Melisa ordered P1+P2,
        # their drivers were still preparing worktrees (no pane, no job
        # record yet), slot truth read 1/2 and she ordered a third Dan
        # against cap 2. A fresh claim by this host is an ordered start
        # until its record/pane takes over the evidence; count it.
        inflight = []
        try:
            # A live job holds ONE slot under both its task claim and
            # its job claim; excluding only the task id double-counted
            # every fresh Mac dispatch (slot-full 4/3, 3 panes, Dec 15).
            live_task_ids = {str(r.get("task_id") or "")
                             for r in truth.get("live") or []}
            live_task_ids |= {str(r.get("job_id") or "")
                              for r in truth.get("live") or []}
            recorded_task_ids = {
                str((j.spec or {}).get("task_id") or "") for j in all_jobs} | {
                str(j.job_id or "") for j in all_jobs}
            for held in self.claims.all():
                if held.get("expired"):
                    continue
                if str(held.get("host") or "").lower() != name:
                    continue
                tid = str(held.get("task_id") or "")
                # Only a claim with no job record yet is in-flight: once
                # a record exists, record/pane evidence governs, and a
                # settled job's leftover claim must not block refill
                # (Dec 15 proof round 2 sat slot-full on dead claims).
                if not tid or tid in live_task_ids or tid in recorded_task_ids:
                    continue
                claimed_at = str(held.get("claimed_at") or "")
                age = None
                try:
                    from datetime import datetime as _dt

                    age = float(self.clock()) - _dt.fromisoformat(
                        claimed_at.replace("Z", "+00:00")).timestamp()
                except Exception:
                    age = None
                if age is None or age <= 600:
                    inflight.append(tid)
        except Exception:
            inflight = []
        truth["inflight_claims"] = inflight
        # Manager cap truth (Dec 15 Mac 731): the Dan-start guard counts
        # every existing fb-j pane except a proven wedged one, including
        # a Dan-done pane whose manage is still gating (726). Pull counted
        # only live-record/working panes (2/3), claimed 731, and the
        # manager refused slot_full 3/3 -- supply consumed, job blocked.
        # Pull counts the same slot-holding panes the guard counts.
        counted_panes = []
        try:
            if self._pane_sightings is not None:
                pane_sessions = [str(session) for session, _text
                                 in (self._pane_sightings() or [])]
            elif name in LOCAL_SWEEP_HOSTS and self._session_probe is None:
                pane_sessions = list(live_panes)
            else:
                pane_sessions = []
            wedged = set(truth["wedged_panes"])
            for session in pane_sessions:
                if session in wedged:
                    if self._pane_sightings is not None:
                        continue
                    age = self._session_age_seconds(session)
                    if age is not None and age > 180:
                        continue
                counted_panes.append(session)
        except Exception:
            counted_panes = []
        truth["counted_panes"] = counted_panes
        # Dec 15 Surface over-cap: adopted strands read interrupted
        # while their manage still works/gates, so neither slot_truth
        # nor pane counting sees them and Melisa pulled past cap 3
        # (6 manages). Union every distinct slot holder -- live
        # records, in-flight claims, working/counted panes, and live
        # manage processes -- and never take while at/over cap.
        live_manages = self._live_manage_task_ids()
        truth["live_manages"] = live_manages
        _job_to_task = {}
        for _job in all_jobs:
            _tid = str((_job.spec or {}).get("task_id") or "") \
                or str(_job.job_id or "")
            _job_to_task[str(_job.job_id or "")] = _tid
        slot_holders = {str(r.get("task_id") or "")
                        for r in truth.get("live") or []}
        slot_holders |= set(inflight) | set(live_manages)
        for _pane in list(working_panes) + list(counted_panes):
            _jid = str(_pane)[3:] if str(_pane).startswith("fb-") \
                else str(_pane)
            slot_holders.add(_job_to_task.get(_jid, _jid))
        slot_holders.discard("")
        truth["slot_holders"] = sorted(slot_holders)
        # Dec 15 22:10 PT: building is the cap that refill fills.
        # Holders with no building evidence (Dan-done pane, live
        # manage gating/folding, adopted strand) are gating: named,
        # bounded, never slot-full beside queued work while building
        # is under cap. Unknown/young/working evidence already sits
        # in live records, working panes or in-flight claims above.
        # Slot truth (Vincent Dec 16 09:34): seats_used == slot
        # string == distinct building Dan. In-flight claims are
        # ordered-not-yet-building; counting them made phantom
        # holders (Mac slot 5/6 beside 3 building). Claims still
        # guard the cap inside the claim loop (ordered count) and
        # are named separately here.
        building_holders = {str(r.get("task_id") or "")
                            for r in truth.get("live") or []}
        for _pane in working_panes:
            _jid = str(_pane)[3:] if str(_pane).startswith("fb-") \
                else str(_pane)
            building_holders.add(_job_to_task.get(_jid, _jid))
        building_holders.discard("")
        gating_holders = sorted(slot_holders - building_holders)
        _cap = self._slot_cap(name)
        # Slot truth: distinct working Dan panes are the seat count
        # when pane evidence exists (live records include takeover-
        # gating Dan who hold no building seat: slot 4/6 beside 3
        # building, Dec 16 09:39 PT). Holders/records are the
        # fallback only when no pane evidence is available.
        if working_panes or live_panes:
            building = len(set(working_panes))
        else:
            building = max(len(building_holders),
                           int(truth.get("used") or 0))
        if _cap and building > _cap:
            # Proven extra building seats add the slot before the
            # pull decision, so slot-full reads against the real
            # capacity and refill keeps the added seat filled.
            _cap = self._observe_slot_cap(name, building)
        _bound = melisa_pull.holder_bound(name, _cap) if _cap else 0
        # Displayed/pull slot count = seated distinct building Dan.
        # live_jobs (records/holders) never inflates it: Dell read
        # slot 2/3 beside seated 0 (audit Dec 16 11:07). Holders and
        # in-flight claims still guard separately above.
        used = building
        guard_used = max(building, int(live_jobs or 0))
        truth["live_jobs_floor"] = int(live_jobs or 0)
        truth["guard_used"] = guard_used
        # Dec 16 09:28 PT Vincent: non-empty list => no empty slot
        # on any device, subject only to true exclusive-account
        # scarcity. Gating holders (Dan-done/gating panes, live
        # manages) are named and reaped, but the holder bound must
        # never read slot-full beside empty building seats + supply
        # (Mac building 4/6, holders 9/9, slot-full, supply 4).
        bound_hit = bool(_bound and len(slot_holders) >= _bound
                         and used < _cap)
        truth["inflight_holders"] = sorted(set(inflight))
        truth["building_used"] = building
        truth["building_holders"] = sorted(building_holders)
        truth["gating_holders"] = gating_holders
        truth["total_holders"] = len(slot_holders)
        truth["holder_bound"] = _bound
        truth["gating_bound_hit"] = bound_hit
        truth["used"] = used
        answer = melisa_pull.pull_for_device(
            tasks,
            host=name,
            claims=self.claims,
            live_jobs=guard_used,
            seated_jobs=used,
            cap=_cap or None,
            session_alive=self._session_evidence,
            source=source,
            now=now,
        )
        answer["list_size"] = len(list(tasks or ()))
        answer["source"] = source
        answer["slot_truth"] = truth
        if truth.get("gating_bound_hit"):
            answer["gating_holders_named"] = (
                f"{truth['total_holders']}/{truth['holder_bound']} "
                f"holders (building {truth['building_used']}/"
                f"{answer.get('cap')}, gating "
                f"{len(truth['gating_holders'])}); gating holders "
                "are reaped by name and never block refill beside "
                "empty building seats")
        self._audit(
            None,
            "pull",
            {
                "host": name,
                "decision": answer.get("decision"),
                "task": answer.get("task_id"),
                "slot": answer.get("slot"),
                "list_size": answer["list_size"],
                "source": source,
                "phantoms": [row.get("job_id") for row in truth["phantoms"]],
                "skips": [
                    {"task_id": row.get("task_id"), "code": row.get("code")}
                    for row in answer.get("skips") or ()
                ],
                "reason": str(answer.get("reason"))[:600],
            },
        )
        return answer

    def overall_eta(
        self,
        tasks=None,
        *,
        host: str | None = None,
        now=None,
    ) -> dict:
        """Job 449: the one overall list, with each device's position named.

        Melisa holds the overall approved list; each device pulls from it in
        order. This read names every row's overall position, its position on
        every device, and only the ETA its own record carries. A row with no
        recorded ETA says ``no ETA set yet`` — no time is invented for a queued
        row. Each device's slots come from the same proof the pull uses, so a
        full device is a named ``slot-full`` and an empty list is a named LIMBO.
        Nothing is claimed, started or written.
        """
        name = str(host or self._host()).lower()
        if tasks is None:
            tasks = [job for job in self.store.all() if job.state == "authorized"]
            source = "the authorized jobs in this host's job store"
        else:
            source = "the overall approved list the caller passed"
        used = {}
        for device in melisa_pull.DEVICE_CAPS:
            truth = melisa_pull.slot_truth(
                self.store.all(),
                host=device,
                claims=self.claims,
                session_alive=self._session_evidence,
                now=now,
            )
            used[device] = truth["used"]
        answer = melisa_pull.overall_list_eta(
            tasks,
            host=name,
            claims=self.claims,
            used=used,
            now=now,
            session_alive=self._session_evidence,
        )
        answer["source"] = source
        self._audit(
            None,
            "overall_eta",
            {
                "host": name,
                "decision": answer.get("decision"),
                "slot": answer.get("slot"),
                "list_size": answer.get("list_size"),
                "source": source,
                "positions": {
                    row.get("task_id"): row.get("positions")
                    for row in answer.get("rows") or ()
                },
                "reason": str(answer.get("reason"))[:600],
            },
        )
        return answer

    def _session_evidence(self, job_id: str) -> bool:
        """Read-only proof that this job's session is alive; never raises.

        Job 498: a slot is held by live evidence. A probe that fails cannot
        prove the session, so it answers ``False`` and the slot stays free
        instead of a pull raising on its way to the claim.
        """
        # Sightless lane (Surface ConPTY): a fresh, working session
        # log is the alive session; the tmux probe can only read it
        # dead. Idle-done (pane read not-working) stays dead here.
        try:
            if self._pane_working(job_id) is True:
                return True
        except Exception:
            pass
        try:
            return bool(self._session_alive(job_id))
        except Exception:
            return False

    def _live_builder_evidence(self, job) -> str:
        """Why Dan is building this job right now, or ``""`` (job 200).

        The 149 adapter wrote ``failed`` for a job whose interactive session was
        being started; curator-clear then cancelled the live build on that
        artifact. So a failed builder result is never written while the job's
        own slot is claimed or its ``fb-<job>`` session is alive. A genuine
        failure (no session, manager gone) has neither and still records failed.
        """
        sources: list[str] = []
        try:
            slot = self.store.slot_state(job.job_id)
        except Exception:
            slot = ""
        if slot in SLOT_CLAIMED_STATES:
            sources.append(f"the manager's slot claim reads {slot} at {now_iso()}")
        try:
            alive = self._session_alive(job.job_id)
        except Exception:
            alive = False
        if alive:
            sources.append(f"tmux session fb-{job.job_id} is alive at {now_iso()}")
        return "; ".join(sources)

    def _live_working_panes(self) -> list:
        """Session names of fb-j panes proven working right now; never raises."""
        try:
            from curator_team.manager import TMUX_SOCKET
            tmux = shutil.which("tmux") or next(
                (c for c in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux",
                             "/usr/bin/tmux") if os.path.exists(c)), "tmux")
            out = subprocess.run(
                [tmux, "-L", TMUX_SOCKET, "list-sessions",
                 "-F", "#{session_name}"],
                capture_output=True, text=True, timeout=10, check=False,
            )
            if out.returncode != 0:
                return []
            sessions = [line.strip() for line in out.stdout.splitlines()
                        if line.strip().startswith("fb-j-")]
            return [name for name in sessions
                    if self._pane_working(name[3:]) is True]
        except Exception:
            return []

    def _live_panes_or_none(self):
        """Every fb-j session, or None when tmux cannot be read.

        Empty list = read successfully, no panes. None = UNKNOWN,
        never rendered as zero orphans.
        """
        try:
            from curator_team.manager import TMUX_SOCKET
            tmux = shutil.which("tmux") or next(
                (c for c in ("/opt/homebrew/bin/tmux",
                             "/usr/local/bin/tmux",
                             "/usr/bin/tmux") if os.path.exists(c)), "tmux")
            out = subprocess.run(
                [tmux, "-L", TMUX_SOCKET, "list-sessions",
                 "-F", "#{session_name}"],
                capture_output=True, text=True, timeout=10, check=False,
            )
            if out.returncode != 0:
                # No server = no sessions is a real empty read on
                # tmux hosts; other failures stay UNKNOWN.
                if "no server" in (out.stderr or "").lower():
                    return []
                return None
            return [line.strip() for line in out.stdout.splitlines()
                    if line.strip().startswith("fb-j-")]
        except Exception:
            return None

    def _live_panes(self) -> list:
        """Every fb-j session name that exists now; never raises."""
        try:
            from curator_team.manager import TMUX_SOCKET
            tmux = shutil.which("tmux") or next(
                (c for c in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux",
                             "/usr/bin/tmux") if os.path.exists(c)), "tmux")
            out = subprocess.run(
                [tmux, "-L", TMUX_SOCKET, "list-sessions",
                 "-F", "#{session_name}"],
                capture_output=True, text=True, timeout=10, check=False,
            )
            if out.returncode != 0:
                return []
            return [line.strip() for line in out.stdout.splitlines()
                    if line.strip().startswith("fb-j-")]
        except Exception:
            return []

    def _pane_working(self, job_id: str):
        """Tri-state pane proof: True working, False read-not-working,
        None unreadable (sight-limited); never raises. Dec 13 22:56 PT
        idle-done phantom fix (Mac 592 idle holding slot)."""
        # Sightless lane (Surface ConPTY, Dec 14): the session log is
        # the pane. Idle-done evidence reads not-working; a fresh log
        # reads working; anything else stays sight-limited (None).
        try:
            # Job 749: a session log alone is not a live pane on a tmux host
            # (Mac/Dell); it proved "working" for a dead pane and held the
            # slot past one cycle. The sightless lane (Surface ConPTY) is the
            # only host where the log is the pane.
            if self._host() == "surface" or os.name == "nt":
                from curator_team.clearing import sightless_idle_done
                record = self.store.load(job_id)
                worktree = getattr(record, "worktree", "") or ""
                if worktree and sightless_idle_done(
                    job_id, worktree, data_dir=self.settings.data_dir
                ):
                    return False
                log = (Path(self.settings.data_dir) / "sessions"
                       / f"fb-{job_id}.log")
                log_age = (time.time() - log.stat().st_mtime
                           if log.is_file() else None)
                # Dec 15 21:05 PT: a fresh log alone kept a dead seat
                # building up to 180s while another Dan lived (Surface
                # building 2, one freebuff.exe). Per-job process truth:
                # slot manager alive, no freebuff.exe descendant, log
                # quiet 45s+ past startup = read not-working.
                if (os.name == "nt" or self._manage_processes is not None) \
                        and (log_age is None or log_age > 45):
                    if self._manage_processes is not None:
                        rows = list(self._manage_processes() or [])
                    else:
                        cached_at, cached = getattr(
                            self, "_win_proc_cache", (0.0, []))
                        if time.time() - cached_at < 20:
                            rows = cached
                        else:
                            rows = self._windows_processes()
                            self._win_proc_cache = (time.time(), rows)
                    try:
                        slot = self.store.load_slot(job_id)
                        manager_pid = int(getattr(slot, "pid", 0) or 0)
                    except Exception:
                        manager_pid = 0
                    if rows and manager_pid:
                        by_pid = {int(r.get("pid") or 0): r for r in rows}
                        if manager_pid in by_pid:
                            seen, stack = [], [manager_pid]
                            while stack:
                                pid = stack.pop()
                                for row in rows:
                                    if int(row.get("ppid") or 0) == pid and \
                                            int(row.get("pid") or 0) not in seen:
                                        seen.append(int(row["pid"]))
                                        stack.append(int(row["pid"]))
                            dan = [by_pid[pid] for pid in seen
                                   if pid in by_pid and str(
                                       by_pid[pid].get("name", "")).lower()
                                   == "freebuff.exe" and
                                   "--terminal-command-broker" not in str(
                                       by_pid[pid].get("cmd", ""))]
                            if not dan:
                                return False
                if log_age is not None and log_age < 180:
                    return True
                # Dec 15 20:55 PT phantom seat: a stale/absent log fell
                # through to the tmux probe, which on Windows can only
                # answer unreadable (None), so a dead Dan seat read
                # building beside zero freebuff.exe processes. Process
                # truth decides: no Dan process anywhere on the host is
                # read not-working. A live Dan with a quiet log stays
                # unreadable (None); other evidence bounds that hold.
                if os.name == "nt" or self._manage_processes is not None:
                    if self._manage_processes is not None:
                        rows = list(self._manage_processes() or [])
                    else:
                        cached_at, cached = getattr(
                            self, "_win_proc_cache", (0.0, []))
                        if time.time() - cached_at < 20:
                            rows = cached
                        else:
                            rows = self._windows_processes()
                            self._win_proc_cache = (time.time(), rows)
                    dan = [r for r in rows
                           if str(r.get("name", "")).lower() == "freebuff.exe"
                           and "--terminal-command-broker"
                           not in str(r.get("cmd", ""))]
                    if rows and not dan:
                        return False
        except Exception:
            pass
        try:
            from curator_team.takeover_ack import KIND_WORKING, classify_pane
            if self._pane_sightings is not None:
                sightings = dict(self._pane_sightings() or [])
                text = sightings.get(f"fb-{job_id}")
                if text is None:
                    return False
                return classify_pane(text).kind == KIND_WORKING
            if self._host() in LOCAL_SWEEP_HOSTS:
                sightings = dict(self._live_pane_sightings())
                text = sightings.get(f"fb-{job_id}")
                if text is None:
                    return False
                return classify_pane(text).kind == KIND_WORKING
            from curator_team.manager import TMUX_SOCKET
            # launchd PATH has no homebrew: resolve tmux absolutely or
            # the pane probe silently reads None in serve (Dec 13 23:14).
            tmux = shutil.which("tmux") or next(
                (c for c in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux",
                             "/usr/bin/tmux") if os.path.exists(c)), "tmux")
            out = subprocess.run(
                [tmux, "-L", TMUX_SOCKET, "capture-pane", "-p",
                 "-t", f"fb-{job_id}"],
                capture_output=True, text=True, timeout=10, check=False,
            )
            if out.returncode != 0 or not out.stdout.strip():
                return None
            return classify_pane(out.stdout).kind == KIND_WORKING
        except Exception:
            return None

    def _session_alive(self, job_id: str) -> bool:
        """The job's own interactive session, read-only and bounded."""
        if self._session_probe is not None:
            return bool(self._session_probe(job_id))
        from curator_team.clearing import session_alive
        from curator_team.manager import SubprocessRunner

        return session_alive(job_id, run=SubprocessRunner())

    def launch_problems(self) -> list[str]:
        """Every reason the interactive launch lane is not usable, observed once."""
        if self._launch_check is not None:
            return [str(item) for item in (self._launch_check() or [])]
        problems: list[str] = []
        try:
            self.settings.data_dir.mkdir(parents=True, exist_ok=True)
            probe = self.settings.data_dir / ".launch-probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except OSError as exc:
            problems.append(f"the Melisa data directory is not writable: {exc}")
        if len(self.key) < 32:
            problems.append("Curator's team key is not loaded, so Melisa cannot accept the job")
        if not self.settings.builder_configured:
            problems.append("no builder executor is configured for Dan")
        # Job 432: the configured binary is checked before any session starts.
        # A binary that is named but not executable refuses the start by name
        # instead of dying later on an empty pane.
        if melisa_pull.binary_is_configured(self.settings):
            problem = melisa_pull.binary_problem(self.binary(), configured=True)
            if problem:
                problems.append(problem)
        # Job 180: the Windows lane drives Freebuff through ConPTY, so tmux is
        # a requirement of the POSIX lane only. The Mac/Dell check is unchanged.
        if not windows_lane.is_windows_host() and shutil.which("tmux") is None:
            problems.append("tmux is not on PATH, so Dan cannot be driven in a session")
        return problems

    def launch(self, job_id: str) -> dict:
        """Hand one accepted job to Dan's interactive tmux session.

        Job 149: this is the interactive lane, not a probe. No non-interactive
        probe runs, and nothing here can mark the job ``blocked``. The session
        ``fb-<job>`` is named here and started by the supervisor Melisa hands
        the job to (``curator-team manage``); Melisa keeps the record and the
        audit. A launch that cannot reach the interactive lane raises
        :class:`MelisaLaunchError`, which the manager reports as a stop.

        Job 179: this ticket alone never creates a worktree, so a fresh job's
        manager uses the builder step (``dispatch``) instead; it remains for an
        administrative handoff. Like ``dispatch``, it no longer refuses while
        another job is building — the builder's slot gate is the limiter.
        """
        job = self.store.load(job_id)
        session = f"fb-{job.job_id}"
        # Job 180: the host selects the driver. On the Surface the session is
        # ConPTY-backed; on the Mac and Dell it is the interactive tmux session
        # the launch has always named. This is chosen by platform, never by the
        # job name or its project.
        windows = windows_lane.is_windows_host()
        driver = "conpty" if windows else "tmux"
        if job.state == "dispatched":
            # A re-dispatch of the same attempt is idempotent; the record is
            # already handed to the supervisor and must not be re-run.
            return {
                "launched": True,
                "duplicate": True,
                "interactive": True,
                "driver": driver,
                "job_id": job.job_id,
                "state": job.state,
                "session": session,
                "worktree": job.worktree,
            }
        if job.state != "authorized":
            raise MelisaLaunchError(
                f"job '{job_id}' is {job.state}; only an authorized job can be launched"
            )
        spec = job.spec_obj
        try:
            project = self.settings.project(spec.project_id)
        except TeamContractError as exc:
            raise MelisaLaunchError(str(exc)) from None
        if project.root is None or not Path(project.root).is_dir():
            raise MelisaLaunchError(
                f"the checkout for project '{spec.project_id}' is not present on this host"
            )
        problems = self.launch_problems()
        if problems:
            lane = "the ConPTY session lane" if windows else "a tmux session"
            raise MelisaLaunchError(
                f"Melisa cannot launch Dan in {lane}: " + "; ".join(problems)
            )
        lane = "ConPTY session" if windows else "tmux session"
        job.move(
            "dispatched",
            "melisa",
            f"launched Dan in {lane} {session}; no non-interactive probe was run",
        )
        job.attempts += 1
        self.store.save(job)
        self._audit(
            job,
            "launched",
            {"session": session, "driver": driver, "interactive": True},
        )
        return {
            "launched": True,
            "duplicate": False,
            "interactive": True,
            "driver": driver,
            "job_id": job.job_id,
            "state": job.state,
            "session": session,
            "worktree": job.worktree or str(self.settings.worktree_root / job.job_id),
        }

    def work(self, limit: int = 1) -> dict:
        """Dispatch up to ``limit`` authorized jobs in submission order."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10:
            raise TeamContractError("work limit must be an integer between 1 and 10")
        results = []
        for job in self.store.all():
            if len(results) >= limit:
                break
            if job.state != "authorized":
                continue
            results.append(self.dispatch(job.job_id))
        return {"dispatched": results, "count": len(results)}

    def collect(self, job_id: str) -> dict:
        job = self.store.load(job_id)
        if job.state not in {"reported", "failed", "blocked"}:
            raise TeamContractError(
                f"job '{job_id}' is {job.state}; there is no result to collect yet"
            )
        return {
            "job_id": job.job_id,
            "authorization_id": job.authorization_id,
            "task_id": job.spec.get("task_id"),
            "project_id": job.spec.get("project_id"),
            "branch": job.spec.get("branch"),
            "base_sha": job.spec.get("base_sha"),
            "state": job.state,
            "attempts": job.attempts,
            "evidence": job.evidence[-1]["evidence"] if job.evidence else None,
            "report": job.reports[-1] if job.reports else None,
            "history": job.history[-8:],
        }

    def cancel(self, job_id: str, reason: str = "cancelled by Curator") -> dict:
        job = self.store.load(job_id)
        if job.state in {"accepted", "folded", "rejected", "cancelled"}:
            raise TeamContractError(f"job '{job_id}' is already {job.state}")
        self.claims.release(job_id, host=self._host())
        if job.state in {"dispatched", "running"}:
            # A cancel is one of the three proofs that frees a slot, so it is
            # released here, before the worktree is removed; a live or blocked
            # claim held by a still-running manager would otherwise (correctly)
            # refuse the cleanup.
            try:
                self.store.release_slot(job_id, "cancelled")
            except TeamContractError:
                pass
            try:
                self.builder.cleanup(job)
            except Exception:
                pass
        job.move("cancelled", "curator", str(reason)[:500])
        self.store.save(job)
        self._audit(job, "cancelled", {"reason": str(reason)[:300]})
        return {"job_id": job_id, "state": job.state}

    def record_review(self, job_id: str, review: dict) -> dict:
        """Store Curator's verdict. Melisa records it; she never decides it.

        Job 697: the live Melisa path enforces the deterministic review checks:
        a claimed PASS with any failed check (or an unverified acceptance line)
        is downgraded to FAIL, so no orphaned PASS can bypass the tiered gate.
        """
        job = self.store.load(job_id)
        verdict = str(review.get("verdict") or "")
        if verdict not in {"PASS", "FAIL", "BLOCKED"}:
            raise TeamContractError("a review verdict must be PASS, FAIL or BLOCKED")
        review = dict(review)
        checks = [dict(item) for item in review.get("checks") or () if isinstance(item, dict)]
        failed_checks = [
            str(item.get("name") or "check")
            for item in checks
            if item.get("ok") is False
        ]
        if verdict == "PASS" and failed_checks:
            verdict = "FAIL"
            reasons = list(review.get("reasons") or ())
            reasons.append("failed review check(s): " + ", ".join(failed_checks[:8]))
            review["verdict"] = verdict
            review["reasons"] = reasons
        job.review = dict(review)
        if job.state == "reported" and verdict in {"PASS", "FAIL"}:
            job.move("accepted" if verdict == "PASS" else "rejected", "curator", "review recorded")
        elif job.state == "reported" and verdict == "BLOCKED":
            job.note("reported", "curator", "review could not complete; the job stays reported")
        elif job.state in {"failed", "blocked"} and verdict in {"FAIL", "BLOCKED"}:
            job.move("rejected", "curator", "failed or blocked job closed by Curator review")
        self.store.save(job)
        self._audit(job, "review_recorded", {"verdict": verdict})
        return {"job_id": job_id, "state": job.state, "verdict": verdict}

    # -- Job 697 Tier C: full suite in limbo/low-load only --------------------

    def _tier_c_gate(self, *, low_load: bool = False) -> dict:
        """Read the real limbo state; a broken limbo file holds, never runs."""
        limbo_active = False
        if self._limbo is not None:
            state = self._limbo
            limbo_active = bool(getattr(state, "active", state)) if not isinstance(state, dict) else bool(state.get("active"))
        else:
            try:
                from curator_team.limbo import LimboStore

                limbo_active = bool(
                    LimboStore(Path(self.settings.data_dir) / "limbo.json").load().active
                )
            except Exception as exc:  # unreadable limbo holds launches and Tier C
                self._audit(None, "tier_c_limbo_unreadable", {"error": f"{type(exc).__name__}: {exc}"[:300]})
                limbo_active = False
        allowed_low = bool(low_load or self._low_load()) if callable(self._low_load) else bool(low_load or self._low_load)
        return tiered_verify.tier_c_gate(limbo_active, allowed_low)

    def record_tier_c_result(self, result: dict, *, low_load: bool = False) -> dict:
        """Record one Tier C result vs its head and reopen matching jobs.

        A malformed result raises before any job changes. A green result
        changes no job. Only terminal jobs in ``accepted`` or ``folded``
        whose touched modules are red are reopened; ``blocked`` jobs keep
        their own history and ``cancelled`` jobs stay cancelled. The same
        head red recorded twice reopens nothing the second time.
        """
        tiered_verify.validate_tier_c_result(result)
        recorded = tiered_verify.record_tier_c_result(result, self.store)
        self._tier_c_results[str(result.get("head_sha") or "")] = dict(result)
        for job_id in recorded["reopened"]:
            try:
                job = self.store.load(job_id)
            except Exception:
                continue
            self._audit(
                job,
                "tier_c_reopened",
                {
                    "head_sha": recorded["head_sha"],
                    "red_modules": recorded["red_modules"],
                    "blocks_fold": False,
                },
            )
        self._audit(
            None,
            "tier_c_recorded",
            {
                "head_sha": recorded["head_sha"],
                "red_modules": recorded["red_modules"],
                "reopened": recorded["reopened"],
                "skipped": recorded["skipped"],
                "blocks_fold": False,
            },
        )
        return recorded

    def run_tier_c(self, head_sha: str, worktree=None, *, low_load: bool = False) -> dict:
        """Run the full suite only in a limbo/low-load window, then record it.

        Outside limbo with no low-load signal this returns a named refusal
        and runs nothing. The runner is injectable; the default runner is
        the approved ``suite`` check argv shape (``python -m pytest tests/ -q``).
        """
        gate = self._tier_c_gate(low_load=low_load)
        if not gate["allowed"]:
            self._audit(None, "tier_c_refused", {"head_sha": str(head_sha or ""), "cause": gate["cause"]})
            return {"tier": "C", "head_sha": str(head_sha or ""), "blocks_fold": False, "ran": False, "refused": True, "cause": gate["cause"], "window": gate["window"], "low_load": False, "reopened": [], "skipped": []}
        root = Path(worktree) if worktree is not None else Path(getattr(self.settings, "data_dir", "."))
        if self._tier_c_runner is not None:
            output = str(self._tier_c_runner(root) or "")
            ran = True
        else:
            import subprocess as _subprocess

            python = sys.executable or "python3"
            try:
                done = _subprocess.run(
                    [python, "-m", "pytest", "tests/", "-q"],
                    cwd=str(root),
                    text=True,
                    capture_output=True,
                    timeout=1800,
                    shell=False,
                )
                output = (done.stdout or "") + (("\n" + done.stderr) if done.stderr else "")
                ran = True
            except Exception as exc:
                output = f"Tier C suite could not run: {type(exc).__name__}: {exc}"
                ran = False
        result = tiered_verify.tier_c_result(
            str(head_sha or ""),
            output=output,
            window=gate["window"] or "limbo",
            ran=ran,
        )
        recorded = self.record_tier_c_result(result, low_load=low_load)
        return {**result, **recorded, "ran": ran}

    # -- reporting -----------------------------------------------------------

    def job(self, job_id: str) -> dict:
        return self.store.load(job_id).to_dict()

    def jobs(self, limit: int = 20) -> dict:
        limit = max(1, min(int(limit), 200))
        jobs = self.store.all()[-limit:]
        return {
            "jobs": [
                {
                    "job_id": job.job_id,
                    "task_id": job.spec.get("task_id"),
                    "project_id": job.spec.get("project_id"),
                    "branch": job.spec.get("branch"),
                    "state": job.state,
                    "attempts": job.attempts,
                    "verdict": (job.review or {}).get("verdict"),
                    "updated_at": job.updated_at,
                }
                for job in jobs
            ],
            "counts": self.store.counts(),
        }

    def status(self) -> dict:
        active = [job for job in self.store.all() if job.state in {"dispatched", "running"}]
        authorized = [job for job in self.store.all() if job.state == "authorized"]
        return {
            "role": "melisa",
            "host": self.settings.host,
            "active": active[0].job_id if active else None,
            "queued": [job.job_id for job in authorized],
            "counts": self.store.counts(),
            "recovered": self.recovered,
            "builder": self.builder.executor.name,
            "data_dir": str(self.settings.data_dir),
            "projects": sorted(self.settings.projects),
            "freebuff_accounts": self.freebuff_account_status(),
        }

    def health(self) -> dict:
        checks: list[dict] = []

        def add(name: str, ok: bool, detail: str = "") -> None:
            checks.append({"name": name, "ok": bool(ok), "detail": str(detail)[:300]})

        data_dir = self.settings.data_dir
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            probe = data_dir / ".write-probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            add("data directory writable", True, str(data_dir))
        except OSError as exc:
            add("data directory writable", False, str(exc))
        try:
            self.settings.worktree_root.mkdir(parents=True, exist_ok=True)
            add("worktree root available", True, str(self.settings.worktree_root))
        except OSError as exc:
            add("worktree root available", False, str(exc))
        add("team key loaded", len(self.key) >= 32, f"{len(self.key)} bytes")
        add(
            "builder executor configured",
            self.settings.builder_configured,
            " ".join(self.settings.executor_command) or "team.executor.command is empty",
        )
        for project_id, project in sorted(self.settings.projects.items()):
            present = bool(project.root and project.root.is_dir())
            add(f"checkout for '{project_id}'", present, str(project.root or "(not configured)"))
        add(
            "interrupted jobs recorded",
            True,
            ", ".join(self.recovered) or "none",
        )
        return {
            "ok": all(item["ok"] for item in checks),
            "role": "melisa",
            "checks": checks,
            "builder_configured": self.settings.builder_configured,
        }

    def handle(self, method: str, params: dict) -> dict:
        """The only operations the bridge exposes."""
        params = params or {}
        routes = {
            "melisa.ping": lambda: {"pong": True, "at": now_iso()},
            "melisa.health": self.health,
            "melisa.status": self.status,
            "melisa.accounts": self.freebuff_account_status,
            "melisa.accept": lambda: self.accept(params.get("envelope")),
            "melisa.launch": lambda: self.launch(str(params.get("job_id"))),
            "melisa.work": lambda: self.work(int(params.get("limit", 1))),
            "melisa.dispatch": lambda: self.dispatch(str(params.get("job_id"))),
            "melisa.pull": lambda: self.pull(
                params.get("tasks"),
                host=params.get("host"),
                live_jobs=params.get("live_jobs"),
            ),
            "melisa.overall_eta": lambda: self.overall_eta(
                params.get("tasks"), host=params.get("host")
            ),
            "melisa.claim": lambda: self.claim(
                str(params.get("job_id")), host=params.get("host")
            ),
            "melisa.release": lambda: self.release(
                str(params.get("job_id")), host=params.get("host")
            ),
            "melisa.collect": lambda: self.collect(str(params.get("job_id"))),
            "melisa.cancel": lambda: self.cancel(
                str(params.get("job_id")), str(params.get("reason") or "cancelled by Curator")
            ),
            "melisa.review": lambda: self.record_review(
                str(params.get("job_id")), dict(params.get("review") or {})
            ),
            "melisa.jobs": lambda: self.jobs(int(params.get("limit", 20))),
            "melisa.job": lambda: self.job(str(params.get("job_id"))),
        }
        if method not in routes:
            raise TeamContractError(f"unknown bridge method: {method}")
        return routes[method]()

    # -- internals -----------------------------------------------------------

    def _run_builder(self, job: Job) -> BuilderOutcome:
        try:
            return self.builder.execute(job)
        except Exception as exc:  # a builder crash is a failed attempt, not a lost job
            return BuilderOutcome(
                ok=False,
                status="failed",
                reason=f"builder crashed: {type(exc).__name__}: {exc}",
                retryable=False,
            )

    def _audit(self, job: Job | None, event: str, detail: dict) -> None:
        if self.audit is None:
            return
        payload = {
            "kind": "team-coordinator",
            "event": event,
            "job": job.job_id if job else (detail.get("job") or ""),
            "detail": str(detail)[:1500],
        }
        if job is not None:
            payload["task"] = job.spec.get("task_id", "")
            payload["project"] = job.spec.get("project_id", "")
        self.audit.record(payload)


def coordinator_from_settings(settings: TeamSettings, key_path: Path | None = None, audit=None):
    """Wire Melisa from local configuration, failing closed on a bad key."""
    path = key_path or settings.key_path
    if path is None:
        raise TeamContractError("no team key is configured (team.key)")
    key = signing.load_key(Path(path))
    return MelisaCoordinator(settings, key, audit=audit)
