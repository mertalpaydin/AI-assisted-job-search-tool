from __future__ import annotations

import os
import sys
from pathlib import Path

# Reconfigure stdout/stderr to UTF-8 so emoji and other non-ASCII characters in
# job titles/descriptions don't cause UnicodeEncodeError on Windows (cp1252).
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# Ensure CWD is the project root so relative paths (config/, data/, logs/) work
# regardless of how the script is launched (IntelliJ, terminal, uv run, etc.).
_PROJECT_ROOT = Path(__file__).parents[2]  # src/job_search/__main__.py → project root
if Path.cwd() != _PROJECT_ROOT:
    os.chdir(_PROJECT_ROOT)

import click
from loguru import logger

from job_search.core.config import load_config
from job_search.core.database import APPLICATION_STATUSES
from job_search.utils.logging import setup_logging


@click.group()
def main() -> None:
    """AI-Assisted Job Search Tool"""


# ---------------------------------------------------------------------------
# run — main pipeline
# ---------------------------------------------------------------------------

@main.command()
@click.option("--config", default="config/config.yaml", show_default=True, help="Path to config file")
@click.option("--resume/--no-resume", default=True, show_default=True, help="Resume from last checkpoint")
@click.option("--log-level", default=None, help="Override log level (DEBUG, INFO, WARNING, ERROR)")
@click.option(
    "--stages", "-s", multiple=True,
    type=click.Choice(["search", "details", "screen", "cover-letter"]),
    help="Stages to run (default: all). Repeat for multiple: -s screen -s cover-letter",
)
@click.option("--no-interactive", is_flag=True, default=False,
              help="Never open a browser. Required for scheduled runs.")
@click.option("--scheduled", is_flag=True, default=False,
              help="Mark as a scheduled run: honours the schedule pause and implies --no-interactive.")
@click.option("--max-runtime", type=float, default=None,
              help="Override execution.max_runtime_hours for this run.")
@click.option("--once-daily", default=None, metavar="NAME",
              help="Skip if NAME already completed today; record it on success. "
                   "Lets a logon catch-up trigger re-run only what the morning missed.")
def run(config: str, resume: bool, log_level: str | None, stages: tuple[str, ...],
        no_interactive: bool, scheduled: bool, max_runtime: float | None,
        once_daily: str | None) -> None:
    """Run the full job search pipeline, or a subset of stages.

    \b
    Examples:
      uv run job-search run                          # all stages
      uv run job-search run -s screen                # screen pending jobs only
      uv run job-search run -s cover-letter          # generate cover letters only
      uv run job-search run -s screen -s cover-letter
      uv run job-search run -s search -s details     # scrape only (no AI)
    """
    cfg = load_config(config)
    setup_logging(level=log_level or cfg.logging.level, log_file=cfg.logging.file)

    from job_search.core import runcontrol
    from job_search.orchestration.coordinator import ALL_STAGES, JobSearchCoordinator

    # A scheduled run checks the pause first. Auto-resume happens here: if the
    # resume moment has passed, pause_state clears the file and we continue.
    if scheduled:
        no_interactive = True
        paused = runcontrol.pause_state(cfg.schedule.pause_file)
        if paused is not None:
            remaining = runcontrol.pause_remaining(cfg.schedule.pause_file)
            # Logged, not just echoed: a scheduled task has no console, so the
            # old click.echo made a skipped run invisible. Days of scrapes went
            # missing before anyone could see why.
            logger.info("Scheduled run skipped: schedule is paused ({} remaining)", remaining)
            click.echo(f"Schedule is paused ({remaining} remaining). Exiting.")
            return

    # The logon catch-up fires whether or not the morning run happened, so it
    # asks here rather than in the batch file.
    if once_daily and runcontrol.ran_today(cfg.execution.run_marker_file, once_daily):
        logger.info("'{}' already completed today — nothing to catch up", once_daily)
        click.echo(f"'{once_daily}' already ran today. Exiting.")
        return

    active_stages = set(stages) if stages else set(ALL_STAGES)
    coordinator = JobSearchCoordinator(
        cfg,
        stages=active_stages,
        interactive=not no_interactive,
        origin="scheduled" if scheduled else "manual",
        max_runtime_hours=max_runtime,
    )

    if cfg.web.auto_start:
        click.echo(f"Web UI: http://{cfg.web.host}:{cfg.web.port}/  (starts with pipeline)")

    import signal
    try:
        signal.signal(signal.SIGTERM, lambda *_: coordinator.cleanup())
    except (AttributeError, OSError):
        pass  # SIGTERM not available on all Windows configurations

    try:
        coordinator.start(resume=resume)
    except KeyboardInterrupt:
        pass
    finally:
        coordinator.cleanup()

    # Only mark the day done if this process actually held the run lock and
    # was not aborted without running stages (e.g. dropped due to dead session or offline network).
    if once_daily and getattr(coordinator, "_lock_held", False):
        if getattr(coordinator, "aborted_no_stages", False):
            logger.warning(
                "Skipping recording '{}' as completed for today: no stages were able to run",
                once_daily,
            )
        elif once_daily == "scrape" and getattr(coordinator, "linkedin_session_invalid", False):
            logger.warning(
                "Skipping recording '{}' as completed for today: LinkedIn scraping stages were dropped",
                once_daily,
            )
        else:
            runcontrol.mark_ran_today(cfg.execution.run_marker_file, once_daily)
            logger.info("Recorded '{}' as completed for today", once_daily)


# ---------------------------------------------------------------------------
# reset-errors — clear pipeline error rows so jobs are retried on next run
# ---------------------------------------------------------------------------

@main.command("reset-errors")
@click.option("--config", default="config/config.yaml", show_default=True)
@click.option(
    "--stage", "stages", multiple=True,
    type=click.Choice(["details", "screening", "cover-letter"]),
    help="Which error type to reset (default: all). Repeat for multiple.",
)
def reset_errors(config: str, stages: tuple[str, ...]) -> None:
    """Clear pipeline error rows so affected jobs are retried on the next run.

    \b
    --stage details      Reset jobs stuck with detail-scraping errors (scraped = -1)
    --stage screening    Delete screening error rows so jobs are re-screened
    --stage cover-letter Delete failed cover letter rows
    """
    from job_search.core.database import DatabaseManager

    cfg = load_config(config)
    db = DatabaseManager(cfg.database.path)
    targets = set(stages) if stages else {"details", "screening", "cover-letter"}

    try:
        if "details" in targets:
            n = db.reset_detail_errors()
            click.echo(f"Details:      {n} job(s) reset to pending")
        if "screening" in targets:
            n = db.reset_screening_errors()
            click.echo(f"Screening:    {n} error row(s) deleted")
        if "cover-letter" in targets:
            n = db.purge_cover_letter_errors()
            click.echo(f"Cover letter: {n} error row(s) deleted")
        click.echo("Done — run with --resume to retry.")
    finally:
        db.close()


# ---------------------------------------------------------------------------
# export — write cover letter files
# ---------------------------------------------------------------------------

@main.command()
@click.option("--config", default="config/config.yaml", show_default=True)
@click.option("--output-dir", default="data/export", show_default=True,
              help="Directory to write export files")
@click.option("--all", "include_pending", is_flag=True, default=False,
              help="Include jobs whose cover letter is not yet generated")
def export(config: str, output_dir: str, include_pending: bool) -> None:
    """Export selected jobs and cover letters to text files + CSV index."""
    from job_search.core.database import DatabaseManager
    from job_search.export.exporter import export_cover_letters

    cfg = load_config(config)
    setup_logging(level=cfg.logging.level, log_file=cfg.logging.file)
    db = DatabaseManager(cfg.database.path)
    try:
        result = export_cover_letters(
            db,
            output_dir=output_dir,
            only_with_cover_letter=not include_pending,
        )
        click.echo(
            f"Exported {result['exported']} files  |  "
            f"Skipped {result['skipped']} (no CL)  |  "
            f"Total selected: {result['total']}"
        )
        click.echo(f"Output: {output_dir}/")
    finally:
        db.close()


# ---------------------------------------------------------------------------
# track — mark a job's application status
# ---------------------------------------------------------------------------

@main.command()
@click.argument("job_id", type=int)
@click.argument("status", type=click.Choice(list(APPLICATION_STATUSES) + ["clear"]))
@click.option("--config", default="config/config.yaml", show_default=True)
def track(job_id: int, status: str, config: str) -> None:
    """Update application status for a job.

    STATUS: applied | rejected | interviewing | offered | clear
    """
    from job_search.core.database import DatabaseManager

    cfg = load_config(config)
    db = DatabaseManager(cfg.database.path)
    try:
        if status == "clear":
            db.mark_application_status(job_id, None)
            click.echo(f"Cleared status for job {job_id}")
        else:
            db.mark_application_status(job_id, status)
            click.echo(f"Job {job_id} marked as: {status}")
    finally:
        db.close()


# ---------------------------------------------------------------------------
# list — print selected jobs to terminal
# ---------------------------------------------------------------------------

@main.command(name="list")
@click.option("--config", default="config/config.yaml", show_default=True)
@click.option("--status", default=None,
              type=click.Choice(list(APPLICATION_STATUSES) + ["pending"]),
              help="Filter by application status")
def list_jobs(config: str, status: str | None) -> None:
    """List AI-selected jobs in the terminal."""
    from job_search.core.database import DatabaseManager

    cfg = load_config(config)
    db = DatabaseManager(cfg.database.path)
    try:
        jobs, _ = db.get_selected_jobs(status=status or "", limit=100_000)

        if not jobs:
            click.echo("No jobs found.")
            return

        click.echo(f"\n{'ID':>10}  {'Match':>6}  {'Status':<12}  {'CL':>3}  Job\n" + "-" * 80)
        for j in jobs:
            pct = f"{j.cv_match_score:.0%}" if j.cv_match_score is not None else "  ?"
            st = j.application_status or "pending"
            cl = "Yes" if j.cover_letter_text else " No"
            title = f"{j.title or 'N/A'} @ {j.company_name or '?'}"
            click.echo(f"{j.job_id:>10}  {pct:>6}  {st:<12}  {cl:>3}  {title}")
        click.echo()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# web — start the Flask UI
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# batch — submit and collect asynchronous screening batches
# ---------------------------------------------------------------------------

def _batch_screener(cfg):
    from job_search.ai.batch_screener import BatchScreener
    from job_search.core.config import load_secrets
    from job_search.core.database import DatabaseManager

    keys = load_secrets().gemini_api_keys
    if not keys:
        raise click.ClickException("No Gemini API keys configured in config/.env")
    db = DatabaseManager(cfg.database.path)
    return BatchScreener(cfg, db, api_key=keys[0]), db


@main.group()
def batch() -> None:
    """Asynchronous screening: half price, results within 24h."""


@batch.command("submit")
@click.option("--config", default="config/config.yaml", show_default=True)
@click.option("--limit", default=None, type=int, help="Cap how many pending jobs to submit")
def batch_submit(config: str, limit: int | None) -> None:
    """Submit pending screening work as a batch and exit.

    The process does not wait. Results are picked up by any later run, by the
    scheduled collect task, or by 'job-search batch collect'.
    """
    cfg = load_config(config)
    setup_logging(level=cfg.logging.level, log_file=cfg.logging.file)
    screener, db = _batch_screener(cfg)
    try:
        pending = db.get_jobs_pending_screening()
        if limit:
            pending = pending[:limit]
        if not pending:
            click.echo("Nothing pending. (Jobs already out with a batch are skipped.)")
            return
        batch_id = screener.submit(pending)
        if batch_id is None:
            click.echo("Nothing eligible to submit.")
        else:
            click.echo(f"Submitted batch {batch_id} with {len(pending)} job(s).")
            click.echo("Collect later with: uv run job-search batch collect")
    finally:
        db.close()


@batch.command("collect")
@click.option("--config", default="config/config.yaml", show_default=True)
def batch_collect(config: str) -> None:
    """Poll open batches and write back any that have finished."""
    cfg = load_config(config)
    setup_logging(level=cfg.logging.level, log_file=cfg.logging.file)
    screener, db = _batch_screener(cfg)
    try:
        summary = screener.collect_all(
            stale_after_hours=cfg.screening.batch_stale_after_hours
        )
        if summary.get("skipped"):
            click.echo("Another process is already collecting batches; nothing to do.")
            return
        click.echo(
            f"Batches checked: {summary['checked']}  |  results written: {summary['collected']}"
            f"  |  still running: {summary['still_running']}  |  failed: {summary['failed']}"
        )
    finally:
        db.close()


@batch.command("list")
@click.option("--config", default="config/config.yaml", show_default=True)
def batch_list(config: str) -> None:
    """Show recent batches and their state."""
    from job_search.core.database import DatabaseManager

    cfg = load_config(config)
    db = DatabaseManager(cfg.database.path)
    try:
        rows = db.get_recent_batch_jobs()
        if not rows:
            click.echo("No batches submitted yet.")
            return
        click.echo(f"\n{'ID':>4}  {'STATE':<10}  {'JOBS':>5}  {'GOT':>5}  {'AGE':>7}  SUBMITTED")
        click.echo("-" * 70)
        for r in rows:
            click.echo(
                f"{r['id']:>4}  {r['state']:<10}  {r['request_count']:>5}  "
                f"{r['collected_count']:>5}  {r['age_hours']:>6.1f}h  {r['submitted_at']}"
            )
        click.echo()
    finally:
        db.close()


@batch.command("abandon")
@click.argument("batch_id", type=int)
@click.option("--config", default="config/config.yaml", show_default=True)
def batch_abandon(batch_id: int, config: str) -> None:
    """Give up on a batch and release its jobs for immediate screening.

    You will pay for those requests twice: the batch may still complete on the
    provider's side. Any result that arrives afterwards is discarded.
    """
    from job_search.core.database import DatabaseManager

    cfg = load_config(config)
    db = DatabaseManager(cfg.database.path)
    try:
        released = db.abandon_batch_job(batch_id)
        click.echo(f"Batch {batch_id} abandoned, {released} job(s) released for screening.")
        click.echo("Note: those requests will be billed twice if the batch completes.")
    finally:
        db.close()


# ---------------------------------------------------------------------------
# login — refresh the stored LinkedIn session (the one interactive step)
# ---------------------------------------------------------------------------

@main.command()
@click.option("--config", default="config/config.yaml", show_default=True)
@click.option("--force", is_flag=True, default=False,
              help="Log in again even if the stored session still works")
def login(config: str, force: bool) -> None:
    """Sign in to LinkedIn and store the session for unattended runs.

    This is the only step that needs you present, because of 2FA. Once stored,
    scheduled runs reuse the session until LinkedIn invalidates it.
    """
    from job_search.core.config import load_secrets
    from job_search.core.session_store import (
        clear_session, load_session, session_saved_at, validate_session,
    )
    from job_search.scraping.auth import get_session

    cfg = load_config(config)
    setup_logging(level=cfg.logging.level, log_file=cfg.logging.file)
    secrets = load_secrets()
    path = cfg.auth.session_file

    if force:
        clear_session(path)
    else:
        existing = load_session(path)
        if existing is not None and validate_session(existing):
            click.echo(f"Stored session is still valid (saved {session_saved_at(path)}).")
            click.echo("Use --force to sign in again anyway.")
            return

    click.echo("Opening a browser. Approve the sign-in on your phone if prompted.")
    session = get_session(
        email=secrets.linkedin_username,
        password=secrets.linkedin_password,
        session_file=path,
        interactive=True,
        interactive_timeout=cfg.auth.interactive_timeout,
    )
    if session is None:
        click.echo("Login failed. See debug/ for screenshots.")
        raise SystemExit(1)
    click.echo(f"Session stored at {path}. Scheduled runs can now go unattended.")


# ---------------------------------------------------------------------------
# session / schedule — inspect and control unattended running
# ---------------------------------------------------------------------------

@main.command()
@click.option("--config", default="config/config.yaml", show_default=True)
def status(config: str) -> None:
    """Show LinkedIn session, runner lock and schedule pause state."""
    from job_search.core import runcontrol
    from job_search.core.session_store import load_session, session_saved_at, validate_session

    cfg = load_config(config)

    session = load_session(cfg.auth.session_file)
    if session is None:
        click.echo("LinkedIn session: none stored        (run: job-search login)")
    else:
        from job_search.core.session_store import SessionStatus, check_session_validity
        status, reason = check_session_validity(session)
        if status == SessionStatus.VALID:
            click.echo(f"LinkedIn session: valid              (saved {session_saved_at(cfg.auth.session_file)})")
        elif status == SessionStatus.UNREACHABLE:
            click.echo(f"LinkedIn session: UNREACHABLE        (network issue: {reason})")
        else:
            click.echo(f"LinkedIn session: EXPIRED            ({reason} - run: job-search login)")

    holder = runcontrol.is_locked(
        cfg.execution.lock_file, cfg.execution.lock_stale_after_minutes
    )
    if holder:
        click.echo(f"Runner:           running            (pid {holder.pid}, {holder.origin}, "
                   f"{holder.age_minutes:.0f} min, stages: {holder.stages})")
    else:
        click.echo("Runner:           idle")

    remaining = runcontrol.pause_remaining(cfg.schedule.pause_file)
    click.echo(f"Schedule:         paused, {remaining} left" if remaining else "Schedule:         active")


@main.command("pause")
@click.option("--config", default="config/config.yaml", show_default=True)
@click.argument("preset", type=click.Choice(list(("12h", "tomorrow_morning", "24h", "indefinite"))),
                required=False)
def pause_cmd(config: str, preset: str | None) -> None:
    """Suppress scheduled runs until a resume time (default: tomorrow morning)."""
    from job_search.core import runcontrol

    cfg = load_config(config)
    resume_at = runcontrol.pause_schedule(
        cfg.schedule.pause_file,
        preset=preset or cfg.schedule.default_pause,
        morning_hour=cfg.schedule.morning_resume_hour,
    )
    click.echo(f"Schedule paused until {resume_at}" if resume_at
               else "Schedule paused indefinitely. Resume with: job-search resume")


@main.command("resume")
@click.option("--config", default="config/config.yaml", show_default=True)
def resume_cmd(config: str) -> None:
    """Resume scheduled runs immediately."""
    from job_search.core import runcontrol

    cfg = load_config(config)
    runcontrol.resume_schedule(cfg.schedule.pause_file)
    click.echo("Schedule resumed.")


@main.command("stop")
@click.option("--config", default="config/config.yaml", show_default=True)
def stop_cmd(config: str) -> None:
    """Ask the running pipeline to stop gracefully, whoever started it."""
    from job_search.core import runcontrol

    cfg = load_config(config)
    holder = runcontrol.is_locked(
        cfg.execution.lock_file, cfg.execution.lock_stale_after_minutes
    )
    if holder is None:
        click.echo("Nothing is running.")
        return
    runcontrol.request_stop(cfg.execution.stop_file, reason="requested from CLI")
    click.echo(f"Stop requested for pid {holder.pid} ({holder.origin} run).")


@main.command()
@click.option("--config", default="config/config.yaml", show_default=True)
@click.option("--limit", default=None, type=int, help="Number of pending jobs to check for expiration (default: all pending jobs)")
@click.option("--no-interactive", is_flag=True, default=False,
              help="Never open a browser. Required for scheduled runs.")
@click.option("--scheduled", is_flag=True, default=False,
              help="Honour the schedule pause and imply --no-interactive.")
@click.option("--max-runtime", type=float, default=None,
              help="Stop the sweep gracefully after this many hours, releasing the "
                   "lock before Task Scheduler's hard limit can force-kill it. "
                   "Defaults to cleaner.scheduled_max_runtime_hours under "
                   "--scheduled, and to no bound at all otherwise.")
@click.option("--order", default=None,
              type=click.Choice(["newest", "oldest", "least_checked", "selected"]),
              help="Which end of the backlog to work from (default: cleaner.order).")
def clean(config: str, limit: int | None, no_interactive: bool, scheduled: bool,
          max_runtime: float | None, order: str | None) -> None:
    """Discover expired/closed jobs on LinkedIn and mark them as 'expired'."""
    from job_search.core import runcontrol
    from job_search.core.database import DatabaseManager
    from job_search.cleaner.cleaner import JobCleaner

    cfg = load_config(config)
    setup_logging(level=cfg.logging.level, log_file=cfg.logging.file)

    if scheduled:
        no_interactive = True
        if runcontrol.pause_state(cfg.schedule.pause_file) is not None:
            click.echo("Schedule is paused. Exiting.")
            return

    if not runcontrol.acquire_lock(
        cfg.execution.lock_file, origin="scheduled" if scheduled else "manual",
        stages="clean", stale_after_minutes=cfg.execution.lock_stale_after_minutes,
    ):
        click.echo("Another run is in progress. Exiting.")
        return

    _snapshot_before(cfg, "pre-clean")
    db = DatabaseManager(cfg.database.path)
    try:
        # `job-search stop` should end a standalone sweep too, not only one
        # running inside the pipeline.
        cleaner = JobCleaner(
            db,
            should_stop=lambda: runcontrol.stop_requested(cfg.execution.stop_file),
        )
        # An explicit --max-runtime always wins. Otherwise only a scheduled
        # sweep is bounded: it shares the machine with the daily legs. A sweep
        # you started by hand runs until it is done.
        if max_runtime is None and scheduled:
            max_runtime = cfg.cleaner.scheduled_max_runtime_hours
        if max_runtime is not None and max_runtime <= 0:
            max_runtime = None
        logger.info(
            "Cleaner runtime bound: {}",
            f"{max_runtime:.1f}h" if max_runtime else "none (runs to completion)",
        )
        result = cleaner.clean_pending_jobs(
            limit=limit, max_runtime_hours=max_runtime,
            order=order or cfg.cleaner.order,
            # Keep the lock alive across a long sweep so nothing starts beside it.
            on_batch=lambda: runcontrol.refresh_lock(cfg.execution.lock_file),
        )
        click.echo(f"Cleaner finished: Checked {result['checked']} jobs, marked {result['expired']} as expired.")
    finally:
        db.close()
        runcontrol.release_lock(cfg.execution.lock_file)


# ---------------------------------------------------------------------------
# backup / restore: verified snapshots
# ---------------------------------------------------------------------------

def _snapshot_manager(cfg, db_name: str = "jobs"):
    from job_search.core.backup import SnapshotManager

    b = cfg.backup
    if db_name == "external":
        db_path = "data/external_jobs.db"
        prefix = "external_jobs"
    else:
        db_path = cfg.database.path
        prefix = "jobs"
    return SnapshotManager(db_path, directory=b.dir, keep=b.keep,
                           tier_hours=tuple(b.tier_hours),
                           offsite=b.offsite_path or None,
                           prefix=prefix)


def _snapshot_before(cfg, reason: str) -> None:
    """Snapshot ahead of a bulk or destructive command. Never fatal.

    These are the operations worth being able to undo — a purge, a mass
    expiry, a migration, a 6,500-company rewrite — and at well under a second
    there is no reason to rely on someone remembering to do it by hand.
    """
    if not getattr(cfg, "backup", None) or not cfg.backup.enabled:
        return
    try:
        _snapshot_manager(cfg).take(reason)
    except Exception as exc:
        logger.warning("Pre-operation snapshot skipped: {}", exc)


@main.command()
@click.option("--config", default="config/config.yaml", show_default=True)
@click.option("--db", "db_name", default="jobs", type=click.Choice(["jobs", "external", "all"]),
              show_default=True, help="Which database to snapshot: jobs, external, or all.")
@click.option("--list", "list_only", is_flag=True, default=False,
              help="Show existing snapshots instead of taking one.")
@click.option("--offsite", is_flag=True, default=False,
              help="Also write the compressed copy to backup.offsite_path.")
@click.option("--reason", default="manual", show_default=True,
              help="Short label recorded in the snapshot filename.")
def backup(config: str, db_name: str, list_only: bool, offsite: bool, reason: str) -> None:
    """Take a verified snapshot of the database, or list existing ones."""
    cfg = load_config(config)
    setup_logging(level=cfg.logging.level, log_file=cfg.logging.file)

    targets = ["jobs", "external"] if db_name == "all" else [db_name]
    for target_name in targets:
        manager = _snapshot_manager(cfg, target_name)
        if list_only:
            snaps = manager.list()
            if not snaps:
                click.echo(f"No {target_name} snapshots yet.")
                continue
            click.echo(f"=== {target_name.upper()} SNAPSHOTS ===")
            click.echo(f"{'snapshot':<45} {'size':>8}  {'age':>10}  reason")
            for s in snaps:
                hours = s.age.total_seconds() / 3600
                age = f"{hours:.1f}h" if hours < 48 else f"{hours / 24:.1f}d"
                click.echo(f"{s.path.name:<45} {s.size_mb:>7.0f}M  {age:>10}  {s.reason}")
            continue

        snap = manager.take(reason)
        if snap is None:
            raise click.ClickException(
                f"No snapshot taken for {target_name} — database failed integrity check. "
                f"See the log, and restore with: uv run job-search restore --db {target_name} latest"
            )
        click.echo(f"Snapshot {snap.path.name} ({snap.size_mb:.0f}MB)")
        if offsite:
            target = manager.push_offsite(snap)
            click.echo(f"Offsite copy: {target}" if target
                       else "No backup.offsite_path configured.")


@main.command()
@click.option("--config", default="config/config.yaml", show_default=True)
@click.option("--db", "db_name", default="jobs", type=click.Choice(["jobs", "external"]),
              show_default=True, help="Which database to restore: jobs or external.")
@click.argument("snapshot", default="latest")
@click.option("--yes", is_flag=True, default=False, help="Skip the confirmation.")
def restore(config: str, db_name: str, snapshot: str, yes: bool) -> None:
    """Restore a verified snapshot, keeping the current database alongside it.

    Pass a snapshot filename from 'job-search backup --list', or "latest".
    """
    from job_search.core import runcontrol
    from job_search.core.backup import DatabaseCorruptError

    cfg = load_config(config)
    setup_logging(level=cfg.logging.level, log_file=cfg.logging.file)

    holder = runcontrol.is_locked(cfg.execution.lock_file,
                                  cfg.execution.lock_stale_after_minutes)
    if holder is not None:
        raise click.ClickException(
            f"A run is in progress (pid {holder.pid}). Stop it first: job-search stop"
        )

    manager = _snapshot_manager(cfg, db_name)
    snaps = manager.list()
    if not snaps:
        raise click.ClickException(f"No {db_name} snapshots to restore from.")
    chosen = snaps[0] if snapshot == "latest" else next(
        (s for s in snaps if s.path.name in (snapshot, f"{snapshot}.db")), None)
    if chosen is None:
        raise click.ClickException(f"No snapshot named {snapshot}")

    hours = chosen.age.total_seconds() / 3600
    click.echo(f"Restoring {chosen.path.name} ({chosen.size_mb:.0f}MB, {hours:.1f}h old).")
    click.echo(f"The current database is kept as {manager._db.name}.replaced-<timestamp>.")
    if not yes:
        click.confirm("Proceed?", abort=True)

    try:
        path = manager.restore(chosen.path.name)
    except DatabaseCorruptError as exc:
        raise click.ClickException(str(exc))
    click.echo(f"Restored to {path} — verified.")


# ---------------------------------------------------------------------------
# backfill-sizes: fetch the declared size band for already-scraped companies
# ---------------------------------------------------------------------------

@main.command("backfill-sizes")
@click.option("--config", default="config/config.yaml", show_default=True)
@click.option("--limit", default=None, type=int,
              help="Only do this many companies (largest first), then stop.")
@click.option("--max-runtime", type=float, default=None,
              help="Stop gracefully after this many hours. Re-run to continue.")
@click.option("--no-interactive", is_flag=True, default=False,
              help="Never open a browser. Required for scheduled runs.")
@click.option("--scheduled", is_flag=True, default=False,
              help="Honour the schedule pause and imply --no-interactive.")
@click.option("--dry-run", is_flag=True, default=False,
              help="Report how much work is outstanding without fetching anything.")
def backfill_sizes(config: str, limit: int | None, max_runtime: float | None,
                   no_interactive: bool, scheduled: bool, dry_run: bool) -> None:
    """Fetch the declared company size band for jobs scraped before it was captured.

    Walks distinct companies rather than jobs — one request repairs every job
    row that company owns. Safe to interrupt: a company already written is
    skipped next time, so re-running continues where it stopped.
    """
    from job_search.core import runcontrol
    from job_search.core.database import DatabaseManager
    from job_search.core.config import load_secrets
    from job_search.scraping.auth import get_session
    from job_search.scraping.company_backfill import CompanySizeBackfiller

    cfg = load_config(config)
    setup_logging(level=cfg.logging.level, log_file=cfg.logging.file)

    if scheduled:
        no_interactive = True
        if runcontrol.pause_state(cfg.schedule.pause_file) is not None:
            click.echo("Schedule is paused. Exiting.")
            return

    db = DatabaseManager(cfg.database.path)
    try:
        pending = db.get_companies_missing_size_band()
        if not pending:
            click.echo("Every company already has a size band. Nothing to do.")
            return

        jobs_affected = sum(c["job_count"] for c in pending)
        click.echo(f"{len(pending)} companies without a size band, "
                   f"covering {jobs_affected} job(s).")
        if dry_run:
            click.echo("Largest first:")
            for company in pending[:10]:
                click.echo(f"  {company['job_count']:>5} jobs  {company['company_name']}")
            return

        if not runcontrol.acquire_lock(
            cfg.execution.lock_file, origin="scheduled" if scheduled else "manual",
            stages="backfill-sizes",
            stale_after_minutes=cfg.execution.lock_stale_after_minutes,
        ):
            click.echo("Another run is in progress. Exiting.")
            return

        try:
            secrets = load_secrets()
            auth_cfg = cfg.auth
            session = get_session(
                email=secrets.linkedin_username,
                password=secrets.linkedin_password,
                session_file=auth_cfg.session_file,
                interactive=not no_interactive,
                interactive_timeout=auth_cfg.interactive_timeout,
            )
            if session is None:
                click.echo("No valid LinkedIn session. Run 'job-search login' first.")
                return

            runcontrol.clear_stop(cfg.execution.stop_file)
            _snapshot_before(cfg, "pre-backfill")
            backfiller = CompanySizeBackfiller(
                db, session,
                delay=cfg.search.rate_limits.delay_between_requests,
            )
            summary = backfiller.run(
                limit=limit,
                max_runtime_hours=max_runtime,
                should_stop=lambda: runcontrol.stop_requested(cfg.execution.stop_file),
            )
        finally:
            runcontrol.release_lock(cfg.execution.lock_file)
            runcontrol.clear_stop(cfg.execution.stop_file)

        click.echo(
            f"Wrote {summary['companies']} companies onto {summary['updated_jobs']} job(s). "
            f"No band: {summary['no_band']}  |  failed: {summary['failed']}  |  "
            f"still to do: {summary['remaining']}"
        )
    finally:
        db.close()


# ---------------------------------------------------------------------------
# purge-blocked: delete jobs from companies that are on the block list
# ---------------------------------------------------------------------------

@main.command("purge-blocked")
@click.option("--config", default="config/config.yaml", show_default=True)
@click.option("--dry-run", is_flag=True, default=False,
              help="List matching jobs without deleting them")
def purge_blocked(config: str, dry_run: bool) -> None:
    """Delete jobs whose company is on search.blocked_companies.

    DetailsWorker already discards blocked companies at scrape time, but jobs
    scraped *before* a company was added to the list stay in the database.
    Run this after extending the block list.
    """
    from collections import Counter

    from job_search.core.database import DatabaseManager

    cfg = load_config(config)
    db = DatabaseManager(cfg.database.path)
    try:
        blocked = cfg.search.blocked_companies
        rows = db.find_jobs_by_company_names(blocked)

        if not rows:
            click.echo(f"No jobs found for the {len(blocked)} blocked companies.")
            return

        by_company = Counter(company for _, company, _, _ in rows)
        click.echo(f"{len(rows)} job(s) from {len(by_company)} blocked company/companies:")
        for company, n in by_company.most_common():
            click.echo(f"  {n:>4}  {company}")

        applied = [r for r in rows if r[3] == "applied"]
        if applied:
            click.echo("")
            click.echo(f"WARNING: {len(applied)} of these are marked 'applied'. "
                       f"Deleting loses that history.")
            for job_id, company, title, _ in applied:
                click.echo(f"  {job_id}  {company}  |  {title}")

        if dry_run:
            click.echo("")
            click.echo("Dry run: nothing deleted. Re-run without --dry-run to delete.")
            return

        _snapshot_before(cfg, "pre-purge")
        for job_id, _, _, _ in rows:
            db.delete_job(job_id)
        click.echo("")
        click.echo(f"Deleted {len(rows)} job(s) and their screening/cover-letter rows.")
    finally:
        db.close()


@main.command()
@click.option("--config", default="config/config.yaml", show_default=True)
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=5000, show_default=True)
@click.option("--debug", is_flag=True, default=False)
def web(config: str, host: str, port: int, debug: bool) -> None:
    """Start the web UI to review jobs and track applications."""
    from job_search.core.database import DatabaseManager
    from job_search.web.app import init_app

    cfg = load_config(config)
    db = DatabaseManager(cfg.database.path)
    flask_app = init_app(db, config=cfg)
    click.echo(f"Web UI running at http://{host}:{port}/")
    flask_app.run(host=host, port=port, debug=debug, threaded=True)


@main.command("external-search")
@click.option("--config", default="config/config.yaml", show_default=True, help="Path to config file")
@click.option(
    "--provider", "-p", multiple=True,
    type=click.Choice(["all", "indeed", "arbeitsagentur", "serpapi", "rapidapi"]),
    help="Providers to query (default: indeed, arbeitsagentur; 'all' adds serpapi and rapidapi). "
         "Repeat for multiple: -p indeed -p arbeitsagentur",
)
@click.option("--keyword", "-k", multiple=True, help="Override search keywords (default: all keywords from config)")
@click.option("--location", "-l", default=None, help="Override search location (default: location from config)")
@click.option("--limit", type=int, default=30, show_default=True, help="Max results per query per provider")
@click.option("--scheduled", is_flag=True, default=False, help="Mark as a scheduled run")
@click.option("--once-weekly", is_flag=True, default=False, help="Skip if already ran for the current week")
@click.option("--log-level", default=None, help="Override log level (DEBUG, INFO, WARNING, ERROR)")
def external_search(
    config: str,
    provider: tuple[str, ...],
    keyword: tuple[str, ...],
    location: str | None,
    limit: int,
    scheduled: bool,
    once_weekly: bool,
    log_level: str | None,
) -> None:
    """Search external job portals (Indeed, Arbeitsagentur, SerpApi, RapidAPI)."""
    cfg = load_config(config)
    setup_logging(level=log_level or cfg.logging.level, log_file=cfg.logging.file)

    from pathlib import Path
    from loguru import logger
    ext_log_path = Path("logs/external_search.log")
    ext_log_path.parent.mkdir(parents=True, exist_ok=True)
    logger.add(
        str(ext_log_path),
        level="INFO",
        format="{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {name}:{line} - {message}",
        rotation="10 MB",
        retention="7 days",
        encoding="utf-8",
    )

    from job_search.core import runcontrol
    from job_search.scraping.external.orchestrator import DEFAULT_PROVIDERS, ExternalSearchOrchestrator

    # A scheduled run checks the pause first. Auto-resume happens here: if the
    # resume moment has passed, pause_state clears the file and we continue.
    if scheduled:
        paused = runcontrol.pause_state(cfg.schedule.pause_file)
        if paused is not None:
            remaining = runcontrol.pause_remaining(cfg.schedule.pause_file)
            logger.info("External scheduled run skipped: schedule is paused ({} remaining)", remaining)
            click.echo(f"Schedule is paused ({remaining} remaining). Exiting.")
            return

    if once_weekly and runcontrol.ran_this_week(cfg.execution.run_marker_file, "external-search"):
        logger.info("'external-search' already completed for this week — nothing to catch up")
        click.echo("'external-search' already ran this week. Exiting.")
        return

    if not provider:
        providers_list = list(DEFAULT_PROVIDERS)
    elif "all" in provider:
        providers_list = None
    else:
        providers_list = list(provider)

    keywords_list = list(keyword) if keyword else None

    orchestrator = ExternalSearchOrchestrator(config=cfg)
    click.echo(
        f"Starting external search | Providers: {providers_list or 'all'} | "
        f"Keywords: {len(keywords_list) if keywords_list else 'from config'} | Limit: {limit}"
    )

    stats = orchestrator.run_search(
        provider_names=providers_list,
        keywords_override=keywords_list,
        location_override=location,
        limit_per_search=limit,
    )

    if once_weekly or scheduled:
        runcontrol.mark_ran_today(cfg.execution.run_marker_file, "external-search")
        logger.info("Recorded 'external-search' as completed for today")

    click.echo("\n" + "=" * 45)
    click.echo("EXTERNAL SEARCH SUMMARY")
    click.echo("=" * 45)
    click.echo(f"Total jobs extracted:        {stats.get('total_found', 0)}")
    click.echo(f"New jobs saved:              {stats.get('new_inserted', 0)}")
    click.echo(f"Existing jobs updated:       {stats.get('updated', 0)}")
    click.echo(f"LinkedIn matches identified: {stats.get('matched_linkedin', 0)}")
    click.echo(f"Prefiltered (Title):         {stats.get('prefiltered_title', 0)}")
    click.echo(f"Prefiltered (Company):       {stats.get('prefiltered_company', 0)}")
    click.echo(f"Skipped (errors):            {stats.get('errors', 0)}")
    click.echo("-" * 45)
    click.echo("By Provider:")
    for prov, count in stats.get("by_provider", {}).items():
        click.echo(f"  - {prov}: {count} raw found")
    click.echo("=" * 45)


@main.command("external-rematch")
@click.option("--config", default="config/config.yaml", show_default=True, help="Path to config file")
def external_rematch(config: str) -> None:
    """Re-run LinkedIn matching on all stored external jobs (after matcher changes)."""
    cfg = load_config(config)
    setup_logging(level=cfg.logging.level, log_file=cfg.logging.file)
    from job_search.scraping.external.orchestrator import ExternalSearchOrchestrator

    stats = ExternalSearchOrchestrator(config=cfg).rematch_all()
    click.echo(
        f"Checked {stats['checked']} | matched {stats['matched']} | added {stats['added']} | "
        f"removed {stats['removed']} | changed {stats['changed']}"
    )


# ---------------------------------------------------------------------------
# skills — open-vocabulary skill extraction & indexing
# ---------------------------------------------------------------------------

@main.group()
def skills() -> None:
    """Skill extraction and gap analysis tools."""


@skills.command("index")
@click.option("--config", default="config/config.yaml", show_default=True, help="Path to config file")
@click.option("--batch-size", default=1000, show_default=True, type=int, help="Batch size for database inserts")
@click.option("--limit", default=None, type=int, help="Limit number of jobs to process")
def skills_index(config: str, batch_size: int, limit: int | None) -> None:
    """Extract and index skills across all eligible jobs in the database."""
    from job_search.core.database import DatabaseManager
    from job_search.skills.indexer import index_all_skills

    cfg = load_config(config)
    db = DatabaseManager(cfg.database.path)
    click.echo(f"Indexing skills for jobs in {cfg.database.path}...")
    stats = index_all_skills(db, batch_size=batch_size, limit=limit)
    click.echo(
        f"Skill indexing complete: {stats['jobs_processed']} jobs processed, "
        f"{stats['skills_inserted']} skill mentions indexed in {stats['elapsed_seconds']:.2f}s."
    )


# ---------------------------------------------------------------------------
# drive-times — approximate driving time from home per job city
# ---------------------------------------------------------------------------

@main.group("drive-times")
def drive_times() -> None:
    """Approximate driving times from home to job cities."""


@drive_times.command("backfill")
@click.option("--config", default="config/config.yaml", show_default=True, help="Path to config file")
@click.option("--all-scopes", is_flag=True, help="Include local jobs too, not only wide-search jobs")
@click.option("--limit", default=None, type=int, help="Resolve at most this many cities")
def drive_times_backfill(config: str, all_scopes: bool, limit: int | None) -> None:
    """Compute drive times for cities that have none (or failed last time)."""
    from job_search.core.database import DatabaseManager
    from job_search.utils import drive_time

    cfg = load_config(config)
    setup_logging(level=cfg.logging.level, log_file=cfg.logging.file)
    db = DatabaseManager(cfg.database.path)
    scope = None if all_scopes else "wide"
    pending = len(db.get_locations_missing_drive_time(scope=scope, limit=limit))
    click.echo(f"Resolving {pending} city(ies) from {cfg.drive_time.origin} (about 2s each)...")
    done = drive_time.backfill(db, cfg.drive_time, scope=scope, limit=limit)
    click.echo(f"Done: {done} resolved, {pending - done} unresolved or failed.")


@drive_times.command("set")
@click.argument("city")
@click.argument("duration")
@click.option("--config", default="config/config.yaml", show_default=True, help="Path to config file")
def drive_times_set(city: str, duration: str, config: str) -> None:
    """Set a city's drive time by hand, e.g.  set "Wesel, North Rhine-Westphalia, Germany" 2:55

    CITY is written as LinkedIn shows it; DURATION is h:mm or hours (2.9).
    """
    from job_search.core.database import DatabaseManager
    from job_search.utils import drive_time

    key = drive_time.normalize_city(city)
    if key is None:
        raise click.BadParameter(f"{city!r} names no single city", param_hint="CITY")
    try:
        if ":" in duration:
            hours, mins = duration.split(":", 1)
            minutes = int(hours) * 60 + int(mins)
        else:
            minutes = round(float(duration) * 60)
    except ValueError:
        raise click.BadParameter("use h:mm or hours, e.g. 2:55 or 2.9", param_hint="DURATION")
    cfg = load_config(config)
    db = DatabaseManager(cfg.database.path)
    drive_time.set_manual(db, key, minutes, city)
    click.echo(f"{key}: {drive_time.format_minutes(minutes)} (manual)")


@drive_times.command("list")
@click.option("--config", default="config/config.yaml", show_default=True, help="Path to config file")
def drive_times_list(config: str) -> None:
    """Show every cached city, shortest drive first."""
    from job_search.core.database import DatabaseManager
    from job_search.utils.drive_time import format_minutes

    cfg = load_config(config)
    db = DatabaseManager(cfg.database.path)
    rows = db.list_drive_times()
    if not rows:
        click.echo("No drive times cached yet.")
        return
    click.echo(f"From {cfg.drive_time.origin}:")
    for r in rows:
        km = f"{r['km']:.0f} km" if r["km"] is not None else ""
        click.echo(
            f"  {format_minutes(r['minutes']):>6}  {km:>7}  {r['source']:<10} "
            f"{r['job_count']:>3} job(s)  {r['display'] or r['city_key']}"
        )


if __name__ == "__main__":
    main()
