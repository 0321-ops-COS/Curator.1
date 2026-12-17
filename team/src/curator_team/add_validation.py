"""Validate tasks as Melisa adds them (Vincent, Dec 15 2026 21:43 PT).

"Please validate tasks as Melisa adds them."

Every Melisa add is a ledger slice she derived herself, so the add
path is where a bad task must stop: thin one-line specs, held work,
ETA fields, full-suite slice checks, flat priorities, duplicate
gates from per-host ledger copies, proven/completed gates re-added,
and unjustified host pins were all seen live Dec 15. This validator
runs in project_ledger.replenish before a slice task is created and
again at the Mac-hosted one-list choke point, so a stale peer on old
code cannot list what replenish would refuse.

Deterministic repairs (ETA fields stripped, app work pinned Mac, an
unjustified host pin dropped to Any) are applied and named in
``repaired``; everything else is refused with named ``reasons``.
Nothing invalid is silently listed, and a refusal mints no successor.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from types import SimpleNamespace

HOSTS = ("mac", "dell", "surface")
# Held work is never auto-added (Vincent's majors). Phrases are scoped
# so ordinary product words ("delete a stale row") do not false-fire;
# the gate id itself is checked exactly.
HELD_GATE_IDS = frozenset({
    "radio-on", "hustler-hq", "security", "testflight", "phone-calls",
    "spend", "main", "delete", "password", "login",
})
HELD_PHRASES = (
    r"\bradio on\b", r"\bhustler\b", r"\bsecurity changes?\b",
    r"\btestflight\b", r"\bphone calls?\b", r"\bspend\b",
    r"\bpurchases?\b", r"\bmain branch\b", r"\bmerge (to )?main\b",
    r"\bdelete data\b", r"\bdeleting data\b", r"\bpasswords?\b",
    r"\blogin cards?\b", r"\bsign-in\b",
)
FULL_SUITE_RES = (
    re.compile(r"\bpytest\s+tests/?\s*(?:-|;|&&|\||$)"),
    re.compile(r"\bpytest\s+tests/\s"),
    re.compile(r"\bslice check\b[^.]*\bfull[- ]suite\b"),
    re.compile(r"\brun the full[- ]suite\b"),
)
PROBE_RE = re.compile(r"^tests/test_[A-Za-z0-9_*-]+\.py$")


def _text(value) -> str:
    return str(value or "").strip()


def _is_app(entry: dict) -> bool:
    """App/iOS evidence, the same evidence Melisa routing uses."""
    if any(entry.get(key) is True for key in (
            "app", "ios", "native", "is_app", "is_ios", "mac_only")):
        return True
    if _text(entry.get("kind") or entry.get("type")).lower() in (
            "app", "ios", "native", "iphone", "xcode"):
        return True
    try:
        from curator_team.build_host import is_mac_only_work
        return bool(is_mac_only_work(SimpleNamespace(
            title=_text(entry.get("title")),
            display_name=_text(entry.get("name")),
            branch=_text(entry.get("branch")),
            task_id=_text(entry.get("task_id")),
            allowed_paths=entry.get("allowed_paths") or [],
            spec=entry.get("spec") if isinstance(entry.get("spec"), dict) else {},
        )))
    except Exception:
        return False


def _parse_time(value):
    try:
        moment = datetime.fromisoformat(
            str(value or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(
        tzinfo=timezone.utc)


# A gate taken within this window with no terminal evidence after
# the take is building/taken, however long Dan needs: a successor
# beside it is the duplicate Vincent saw Dec 15 22:41 PT.
TAKEN_GATE_BLOCK_SECONDS = 2 * 3600


def gate_taken_block(entry, taken, *, now=None,
                     require_release=False) -> str:
    """Refusal when this gate/fingerprint is already taken/building.

    Identity is the gate, not the task: per-host ledger copies mint
    different task_ids for the same gate (live Dec 15: melisa-ledger
    building on Mac2 and queued beside it; a Dell successor added
    1s after the base take with a release stamp from before it).
    A successor is allowed only with terminal failure evidence AND
    a release stamp, both after the latest other-task take of the
    gate; at validation time (release not yet stamped) failure
    evidence after the take is enough, the one-list choke then
    requires the stamped release too.
    """
    entry = entry if isinstance(entry, dict) else {}
    gate_id = _text(entry.get("ledger_gate"))
    if not gate_id:
        # A successor re-listed through the curator lane may carry
        # no ledger_gate field (live Dec 15 23:01 PT: melisa-ledger
        # s2 queued beside its building seat, added_by curator).
        # The title names the gate plainly; identity is the gate.
        match = re.match(r"Job \d+ ledger slice ([^:]+):",
                         _text(entry.get("title")))
        gate_id = match.group(1).strip() if match else ""
    fingerprint = _text(entry.get("ledger_fingerprint"))
    if not gate_id and not fingerprint:
        return ""
    task_id = _text(entry.get("task_id"))
    latest = None
    latest_task = ""
    for row in taken or ():
        if not isinstance(row, dict):
            continue
        # Same task counts too (live Dec 15 23:05 PT: Counts taken
        # on Dell, re-listed queued beside its building seat with a
        # release stamp but failure evidence from before the take).
        if not ((gate_id and _text(row.get("ledger_gate")) == gate_id)
                or (fingerprint
                    and _text(row.get("ledger_fingerprint")) == fingerprint)):
            continue
        taken_at = _parse_time(row.get("taken_at"))
        if taken_at is not None and (latest is None or taken_at > latest):
            latest, latest_task = taken_at, _text(row.get("task_id"))
    if latest is None:
        return ""
    failure_at = _parse_time(entry.get("ledger_failure_at"))
    release_at = _parse_time(entry.get("ledger_release_at"))
    if failure_at is not None and failure_at > latest and (
            (release_at is not None and release_at > latest)
            or (release_at is None and not require_release)):
        return ""
    moment = now or datetime.now(timezone.utc)
    if (latest - moment).total_seconds() > 300:
        return ""
    if (moment - latest).total_seconds() > TAKEN_GATE_BLOCK_SECONDS:
        return ""
    return (f"gate {gate_id or fingerprint} is already taken/building "
            f"as {latest_task} (duplicate gate refused; a successor "
            "needs terminal evidence and a release stamp after the "
            "latest take)")


def validate_melisa_add(entry, *, existing=(), ledger=None, gate=None,
                        taken=(), now=None) -> dict:
    """One Melisa add, judged. Returns ok/reasons/repaired/entry."""
    clean = dict(entry or {})
    reasons: list[str] = []
    repaired: list[str] = []

    # ETA fields: stripped deterministically, never listed (Dec 15:
    # ETAs out completely), and the repair is named.
    for key in [k for k in clean if k == "eta" or k.startswith("eta_")]:
        clean.pop(key, None)
        repaired.append(f"stripped {key} (no ETA fields on Melisa adds)")

    task_id = _text(clean.get("task_id"))
    title = _text(clean.get("title"))
    name = _text(clean.get("name") or clean.get("plain_name"))
    gate_id = _text(clean.get("ledger_gate"))
    # Audit lane (Dec 16 2026): a catalogued Melisa audit finding
    # promotes as a validated detailed task instead of a ledger
    # slice. Same choke, same thin/held/duplicate refusals; the
    # identity is the finding, approval is standing direction.
    audit_finding = _text(clean.get("audit_finding_id"))
    proof_batch = _text(clean.get("proof_validation_batch_id"))
    acceptance = _text(clean.get("gate"))
    probe_acceptance = _text(clean.get("acceptance"))
    failure = _text(clean.get("failure_evidence"))
    probe = _text(clean.get("probe_test"))

    if not task_id:
        reasons.append("no task_id")
    if audit_finding:
        if gate_id:
            reasons.append(
                "audit finding also names a ledger gate; one "
                "identity only (finding or gate, never both)")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{2,80}",
                            audit_finding):
            reasons.append("audit finding id malformed")
        if title and not title.startswith(
                f"Melisa audit finding {audit_finding}:"):
            reasons.append(
                f"title does not name audit finding {audit_finding} "
                "(stale or invented reference refused)")
        if _text(clean.get("overall_project")) != "COS":
            reasons.append(
                "audit task Overall project must be COS, named")
        if _text(clean.get("part")) not in (
                "Curator", "OS", "Curator.1"):
            reasons.append(
                "audit task Part must be Curator, OS or Curator.1")
        if not _text(clean.get("audit_evidence_source")):
            reasons.append(
                "no audit evidence source named (source+age proof)")
        try:
            audit_seen = int(clean.get("audit_seen_count") or 0)
        except (TypeError, ValueError):
            audit_seen = 0
        if audit_seen < 2:
            reasons.append(
                "audit finding seen fewer than 2 times; one "
                "transient reading never becomes a task")
        approver = _text(clean.get("approver"))
        if approver != "owner-standing-direction":
            reasons.append(
                "audit task approver must be owner standing "
                "direction; Melisa never self-approves")
        if len(_text(clean.get("goal"))) < 400:
            reasons.append(
                "thin spec: audit task goal missing root/evidence/"
                "files/probe/constraints/proof detail")
        plan = clean.get("plan")
        if not isinstance(plan, list) or len(plan) < 3 or not all(
                len(_text(step)) >= 20 for step in plan):
            reasons.append(
                "thin spec: audit task plan needs 3+ concrete steps")
    elif proof_batch:
        # Proof-validation lane (Dec 16 2026): Melisa combed the
        # proof-incomplete records; a same-Part batch of originals
        # proof-closes per-task. Same choke, same refusals; the
        # identity is the batch, approval is standing direction.
        if gate_id:
            reasons.append(
                "proof-validation batch also names a ledger gate; "
                "one identity only (batch or gate, never both)")
        if not re.fullmatch(r"proof-[a-z0-9][a-z0-9-]{2,80}",
                            proof_batch):
            reasons.append("proof-validation batch id malformed")
        if title and not title.startswith(
                f"Melisa proof-validation batch {proof_batch}:"):
            reasons.append(
                f"title does not name proof-validation batch "
                f"{proof_batch} (stale or invented reference refused)")
        if _text(clean.get("overall_project")) != "COS":
            reasons.append(
                "proof-validation task Overall project must be "
                "COS, named")
        if _text(clean.get("part")) not in (
                "Curator", "OS", "Curator.1"):
            reasons.append(
                "proof-validation task Part must be Curator, OS "
                "or Curator.1")
        if not _text(clean.get("proof_validation_evidence_source")):
            reasons.append(
                "no proof-validation evidence source named "
                "(source+age proof)")
        originals = clean.get("proof_validation_task_ids")
        if not isinstance(originals, list) or not originals or \
                len(originals) > 12 or len(set(originals)) != \
                len(originals):
            reasons.append(
                "proof-validation batch must name 1-12 deduped "
                "original task ids (grouping cap, per-task proof)")
        if _text(clean.get("approver")) != \
                "owner-standing-direction":
            reasons.append(
                "proof-validation approver must be owner standing "
                "direction; Melisa never self-approves")
        if len(_text(clean.get("goal"))) < 400:
            reasons.append(
                "thin spec: proof-validation goal missing "
                "root/evidence/files/probe/constraints/proof detail")
        plan = clean.get("plan")
        if not isinstance(plan, list) or len(plan) < 3 or not all(
                len(_text(step)) >= 20 for step in plan):
            reasons.append(
                "thin spec: proof-validation plan needs 3+ "
                "concrete steps")
    elif not gate_id:
        reasons.append("no ledger gate named (Melisa adds name their gate)")
    if len(title) < 12 or not name:
        reasons.append("thin spec: title/name missing or one-line thin")
    if gate_id and title and not title.startswith(
            f"Job 743 ledger slice {gate_id}:"):
        reasons.append(
            f"title does not name gate {gate_id} as a Job 743 ledger "
            "slice (stale or invented reference refused)")
    if len(acceptance) < 20:
        reasons.append("thin spec: gate acceptance missing or too short")
    if len(failure) < 20 or failure.lower().startswith("no evidence"):
        reasons.append("no concrete failure evidence recorded for the gate")
    if not PROBE_RE.match(probe):
        reasons.append("no probe test named (tests/test_*.py)")
    elif probe.replace("*", "") not in probe_acceptance.replace("*", "") \
            and probe.split("*")[0] not in probe_acceptance:
        reasons.append("acceptance does not map to the named probe test")

    paths = clean.get("allowed_paths")
    if not isinstance(paths, list) or not paths:
        reasons.append("no allowed_paths (scope must be named)")
    else:
        for path in paths:
            p = _text(path)
            if (not p or p in (".", "/", "*") or p.startswith("/")
                    or ".." in p.split("/") or "\\" in p):
                reasons.append(f"allowed_path not sane: {p!r}")
                break
        else:
            if not any(_text(p).startswith("tests/") for p in paths):
                reasons.append("allowed_paths name no tests/ path for the probe")

    haystack = " ".join(
        _text(clean.get(k)) for k in (
            "title", "name", "gate", "acceptance", "failure_evidence",
            "added_reason", "slice_check", "test_command")).lower()
    if any(rx.search(haystack) for rx in FULL_SUITE_RES):
        reasons.append("full-suite slice check refused (focused tests only)")

    priority = clean.get("queue_priority")
    if isinstance(priority, bool) or not isinstance(priority, int) \
            or not 1 <= priority <= 100:
        reasons.append("queue_priority not set (product above meta ordering)")
    elif clean.get("observation_only") and priority > 20:
        reasons.append(
            f"meta/observation slice priority {priority} ranks with "
            "product work (must be <=20, product first)")
    elif not clean.get("observation_only") and priority < 40:
        reasons.append(
            f"product slice priority {priority} ranks below meta work "
            "(must be >=40, product first)")

    # Held work never enters, by gate id, ledger flag, or named phrase.
    if gate_id in HELD_GATE_IDS:
        reasons.append(f"held gate {gate_id}: never auto-added")
    named = (f"{title} {name} {gate_id} {audit_finding} "
             f"{proof_batch}").lower()
    if any(re.search(rx, named) for rx in HELD_PHRASES):
        reasons.append("held work named in title/gate: never auto-added")

    # Ledger truth: unknown, held, proven, or completed gates refuse.
    ledger_gate = gate if isinstance(gate, dict) else None
    if ledger_gate is None and isinstance(ledger, dict) and gate_id:
        for row in ledger.get("gates") or []:
            if isinstance(row, dict) and _text(row.get("id")) == gate_id:
                ledger_gate = row
                break
        else:
            reasons.append(
                f"gate {gate_id} is not in the project ledger "
                "(invented gate refused)")
        completed_ids = {
            _text(r.get("id")) for r in ledger.get("completed") or []
            if isinstance(r, dict)}
        # A completed record closes supply only with proven ledger
        # status (seed sight records name non-gate work); the
        # proven-status check below carries the same refusal.
        if gate_id in completed_ids and (
                ledger_gate is None
                or _text(ledger_gate.get("status")) == "proven"):
            reasons.append(
                f"gate {gate_id} is completed/proven; "
                "completed work is not supply")
    if ledger_gate is not None:
        if ledger_gate.get("held") or _text(
                ledger_gate.get("status")) == "held":
            reasons.append(f"held gate {gate_id}: never auto-added")
        if _text(ledger_gate.get("status")) == "proven":
            reasons.append(
                f"gate {gate_id} is proven; completed work is not supply")

    # Dedupe against the queue as listed: same task, branch, gate, or
    # fingerprint already listed is already supply, whoever offers it
    # (per-host ledger copies re-added duplicate gates Dec 15).
    branch = _text(clean.get("branch"))
    fingerprint = _text(clean.get("ledger_fingerprint"))
    for row in existing or ():
        if not isinstance(row, dict):
            continue
        if task_id and _text(row.get("task_id")) == task_id:
            reasons.append("already on the one list (same task)")
            break
        row_gate = _text(row.get("ledger_gate"))
        if not row_gate:
            _match = re.match(r"Job \d+ ledger slice ([^:]+):",
                              _text(row.get("title")))
            row_gate = _match.group(1).strip() if _match else ""
        if gate_id and row_gate == gate_id:
            reasons.append(
                f"already on the one list: gate {gate_id} is listed "
                f"as {_text(row.get('task_id'))} (duplicate gate refused)")
            break
        if audit_finding and _text(
                row.get("audit_finding_id")) == audit_finding:
            reasons.append(
                f"already on the one list: audit finding "
                f"{audit_finding} is listed as "
                f"{_text(row.get('task_id'))} (duplicate finding "
                "refused)")
            break
        if proof_batch and _text(
                row.get("proof_validation_batch_id")) == proof_batch:
            reasons.append(
                f"already on the one list: proof-validation batch "
                f"{proof_batch} is listed as "
                f"{_text(row.get('task_id'))} (duplicate batch "
                "refused)")
            break
        if branch and _text(row.get("branch")) == branch:
            reasons.append("already on the one list (same branch)")
            break
        if fingerprint and _text(row.get("ledger_fingerprint")) == fingerprint:
            reasons.append("already on the one list (same gate fingerprint)")
            break

    # Taken/building gate (Dec 15 22:41 PT): listed-entry dedupe
    # above cannot see a gate that left the list into a Dan seat.
    taken_reason = gate_taken_block(clean, taken, now=now)
    if taken_reason:
        reasons.append(taken_reason)
    if audit_finding:
        # Same finding taken recently is building/taken work; a
        # detail flap must not mint a duplicate beside it. An old
        # take with fresh repeated evidence is a regression and may
        # promote under its new task id (burned id still refuses).
        moment = now or datetime.now(timezone.utc)
        for row in taken or ():
            if not isinstance(row, dict) or _text(
                    row.get("audit_finding_id")) != audit_finding:
                continue
            taken_at = _parse_time(row.get("taken_at"))
            if taken_at is not None and abs(
                    (moment - taken_at).total_seconds()) <= (
                    TAKEN_GATE_BLOCK_SECONDS):
                reasons.append(
                    f"audit finding {audit_finding} already taken "
                    f"as {_text(row.get('task_id'))} (duplicate "
                    "finding refused while taken/building)")
                break

    # Routing: app/iOS pins Mac; any other pin needs a named reason,
    # else it is dropped to Any (every device may take it).
    routed = _text(clean.get("routed_host")).lower()
    if routed and routed not in HOSTS and routed != "any":
        reasons.append(f"routed_host {routed!r} is not a device")
        routed = ""
    if _is_app(clean):
        if routed != "mac":
            clean["routed_host"] = "mac"
            repaired.append("app/iOS work pinned to Mac (routed_host=mac)")
    elif routed in HOSTS:
        if not _text(clean.get("routing_reason") or clean.get("host_reason")):
            clean.pop("routed_host", None)
            repaired.append(
                f"dropped unjustified {routed} pin (Any device may take it)")
    elif routed == "any":
        clean.pop("routed_host", None)
        repaired.append("dropped routed_host=any (Any is the default)")

    # De-dupe reasons, keep order.
    seen = set()
    unique = []
    for reason in reasons:
        if reason not in seen:
            seen.add(reason)
            unique.append(reason)
    return {"ok": not unique, "reasons": unique, "repaired": repaired,
            "entry": clean}
