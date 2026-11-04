"""Read-only /plansheet: one goal in, one draft build sheet on the card.

Nothing here queues, approves, pushes or merges anything. The draft is the same
object /audit posts, so its card still starts only the first job through
/roadmap's own path, and every job still waits for the owner's Approve and merge.

All Discord and model text is untrusted. A reply is accepted only when it is
nothing but jobs that ``roadmap.parse`` accepts, and a reply cut off at the
model's token limit is never drafted as if it were whole.
"""

from __future__ import annotations

import logging
import re
import time
from pathlib import Path

import discord

import planner
import projects
import roadmap
import rules
import sheet_card
from manager import ManagerUnavailable, PlanInputs, SheetLimits

log = logging.getLogger(__name__)

CARD_TITLE = "Build sheet draft"
FILE_PREFIX = "plansheet"
# One retry, with the parse error put in front of the model; then nothing drafts.
MAX_ATTEMPTS = 2
REPLY_LIMIT = 1900  # Discord rejects a message over 2000 characters
MAX_WARNED_PATHS = 3
NOT_CONFIGURED = (
    "The AI manager is not configured, so there is no sheet to draft. Set "
    "MANAGER_API_BASE, MANAGER_API_KEY and MANAGER_MODEL in `.env`."
)
# Path-like tokens in a job's text; trailing punctuation is trimmed before the
# protected-path check, and a word that is not a path is simply not protected.
_PATH_RE = re.compile(r"[A-Za-z0-9_.\-/]+")


def _clip(text: str) -> str:
    """One Discord-safe reply."""
    if len(text) <= REPLY_LIMIT:
        return text
    return text[: REPLY_LIMIT - 3].rstrip() + "..."


def _is_heading(line: str) -> bool:
    head = line.strip().lower()
    return head.startswith(roadmap.HEADING) and head[len(roadmap.HEADING):][:1] in (
        "", " ", "\t", ":",
    )


def prose_before_sheet(text: str) -> str:
    """The first line of prose before the first job heading, or ''.

    A reply with no heading at all is not prose: ``roadmap.parse`` names that
    failure, and the caller may retry it. Prose before a real heading means the
    reply is not only a sheet, which is refused without drafting or retrying.
    """
    lines = (text or "").splitlines()
    start = next((index for index, line in enumerate(lines) if _is_heading(line)), None)
    if start is None:
        return ""
    for line in lines[:start]:
        if line.strip():
            return " ".join(line.split())[:120]
    return ""


def protected_paths(steps: list[roadmap.Step]) -> list[str]:
    """Protected paths a job names, as ``path (job N)``, at most a few.

    A dan job may edit mac-builder/, so its paths are checked the way its own
    guardrails check them; anything else is a task job.
    """
    found: list[str] = []
    seen: set[str] = set()
    for number, step in enumerate(steps, start=1):
        for raw in _PATH_RE.findall(step.text):
            path = raw.rstrip(".,;:!?)]}\"'`")
            if not path or path in seen:
                continue
            if rules.is_protected_path(path, dan=step.kind == "dan"):
                seen.add(path)
                found.append(f"{path} (job {number})")
                if len(found) >= MAX_WARNED_PATHS:
                    return found
    return found


def protected_warning(steps: list[roadmap.Step]) -> str:
    """The card's warning line, or ''; a warning never blocks a draft."""
    paths = protected_paths(steps)
    if not paths:
        return ""
    return (
        "Warning, not blocked: "
        + ", ".join(f"`{item}`" for item in paths)
        + " is a protected path, so a job that changes it will be refused."
    )


def save_sheet(log_dir: Path, text: str) -> Path:
    """Write the full sheet as LOG_DIR/plansheet-<stamp>.md and return the path."""
    directory = Path(log_dir)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = directory / f"{FILE_PREFIX}-{stamp}.md"
    counter = 2
    while path.exists():
        path = directory / f"{FILE_PREFIX}-{stamp}-{counter}.md"
        counter += 1
    path.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    return path


def _known(registry: object, project_id: str) -> bool:
    return isinstance(registry, projects.Registry) and registry.get(project_id) is not None


def _known_ids(registry: object) -> str:
    return ", ".join(registry.ids()) if isinstance(registry, projects.Registry) else "none"


def _unknown(name: str, registry: object) -> str:
    return (
        f"Not drafted: unknown project {name!r}. Known: {_known_ids(registry)}. "
        "Nothing was drafted."
    )


def _unknown_step(steps: list[roadmap.Step], registry: object) -> str:
    """The first project id in the sheet the bot does not know, or ''."""
    if not isinstance(registry, projects.Registry):
        return ""
    unknown = sorted({step.project for step in steps if registry.get(step.project) is None})
    return unknown[0] if unknown else ""


async def run(bot, interaction: discord.Interaction, goal: str,
              project: str | None = None) -> None:
    """Draft a sheet from one goal and post it on the draft card.

    Read-only: it saves a markdown file and a draft, and creates no Job, no
    roadmap and no queue entry. The allowlist is checked here, before any
    manager call, the way /plan checks it.
    """
    if not await bot.require_allowed(interaction):
        return
    await interaction.response.defer(thinking=True)
    if not bot.manager.enabled:
        await interaction.followup.send(NOT_CONFIGURED)
        return

    registry = getattr(bot.settings, "projects", None)
    wanted = (project or "").strip().lower()
    if wanted and not _known(registry, wanted):
        await interaction.followup.send(_clip(_unknown(wanted, registry)))
        return

    ctx = bot.settings.project
    block = ctx.prompt_block() if ctx is not None else ""
    if wanted:
        block = (block.rstrip() + "\n\n" if block.strip() else "") + (
            f"PROJECT CHOICE: the owner asked for project {wanted!r}, so put "
            f'"project: {wanted}" in every job.'
        )
    inputs = planner.gather(
        goal=goal,
        project_block=block,
        log_dir=bot.settings.log_dir,
        target_dir=bot.settings.repo_dir,
        readme=Path(__file__).resolve().parent / "README.md",
    )
    limits = SheetLimits(
        max_diff_lines=int(getattr(bot.settings, "max_diff_lines", 400)),
        max_job_chars=roadmap.MAX_TASK_CHARS,
    )

    error = ""
    reply = ""
    steps: list[roadmap.Step] = []
    for _attempt in range(MAX_ATTEMPTS):
        try:
            result = await bot.manager.plan_sheet(inputs, limits, retry_error=error)
        except ManagerUnavailable as exc:
            await interaction.followup.send(_clip(f"Could not draft a sheet: {exc}"))
            return
        reply = result.text
        if result.truncated:
            await interaction.followup.send(_clip(
                "Not drafted: the manager's reply was cut off at its token limit, so "
                "it is not a whole sheet. Nothing was drafted."))
            return
        prose = prose_before_sheet(reply)
        if prose:
            await interaction.followup.send(_clip(
                f"Not drafted: the reply was not only a sheet ({prose}). "
                "Nothing was drafted."))
            return
        try:
            steps = roadmap.parse(reply)
        except roadmap.RoadmapError as exc:
            error = str(exc)
            log.warning("the manager's sheet was rejected: %s", error)
            continue
        unknown = _unknown_step(steps, registry)
        if unknown:
            await interaction.followup.send(_clip(_unknown(unknown, registry)))
            return
        break
    else:
        try:
            path = save_sheet(bot.settings.log_dir, reply)
        except OSError as exc:
            await interaction.followup.send(_clip(
                f"Nothing was drafted: {error}. The raw reply could not be saved "
                f"either ({exc})."))
            return
        await interaction.followup.send(
            _clip(
                f"Nothing was drafted: the manager's reply is not a valid sheet "
                f"({error}). Its raw text is attached; fix it and send it as a "
                "/roadmap sheet, or run /plansheet again."
            ),
            file=discord.File(path, filename=path.name),
        )
        return

    try:
        path = save_sheet(bot.settings.log_dir, reply)
    except OSError as exc:
        await interaction.followup.send(_clip(
            f"Not drafted: the sheet could not be saved to LOG_DIR ({exc}). "
            "Nothing was queued."))
        return

    old = bot._sheet_draft
    draft = sheet_card.Draft(
        steps,
        interaction.channel_id or 0,
        interaction.user.id,
        old.message_id if old is not None else 0,
    )
    bot._sheet_draft = draft
    try:
        sheet_card.save(bot._sheet_draft_path(), draft)
    except OSError as exc:
        bot._sheet_draft = old
        await interaction.followup.send(_clip(
            f"Not drafted: the draft could not be saved ({exc}). Nothing was queued."))
        return

    note = [
        f"From /plansheet: {' '.join(inputs.goal.split())[:120]}. "
        "Nothing is queued, approved, pushed or merged."
    ]
    if old is not None and old.steps:
        note.append(f"This replaced the earlier draft ({len(old.steps)} job(s)).")
    warning = protected_warning(steps)
    if warning:
        note.append(warning)
    await sheet_card.post(
        bot,
        title=CARD_TITLE,
        note="\n".join(note),
        file=discord.File(path, filename=path.name),
    )
    replaced = " The earlier draft was replaced." if old is not None and old.steps else ""
    await interaction.followup.send(_clip(
        f"Draft sheet for `{inputs.goal[:80]}`: {len(steps)} job(s); nothing is "
        f"queued.{replaced} The card is posted and the full sheet is attached as "
        f"`{path.name}`."))
