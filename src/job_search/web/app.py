"""
Flask web UI for reviewing selected jobs, reading cover letters, and
tracking application status.

Run with:  job-search web
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from flask import (
    Flask, Response, abort, flash, jsonify, make_response, redirect, render_template, request,
    send_file, url_for,
)

from job_search.ai.prompt_manager import RECRUITER_MESSAGE_LENGTHS
from job_search.core.config import Config, load_config
from job_search.core.database import (
    APPLICATION_STATUSES,
    ARCHETYPE_LABELS,
    CLEAN_ORDERS,
    DatabaseManager,
)
from job_search.export.latex_exporter import (
    TAGLINE_PRESETS,
    default_tagline_for_archetype,
    get_cover_letter_pdf_path,
)
from job_search.scraping.external.orchestrator import DEFAULT_PROVIDERS
from job_search.skills.experimentation import ABTestEngine, HypothesisTestResult
from job_search.utils.formatting import clean_cover_letter_text

# Flask finds templates relative to this file's directory
app = Flask(__name__, template_folder="templates")
app.secret_key = "local-job-search-ui"
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0


@app.template_filter("clean_cl")
def clean_cl_filter(value: str | None) -> str:
    """Clean cover letter text by normalizing line breaks for MS Word compatibility."""
    return clean_cover_letter_text(value)


@app.template_filter("short_date")
def short_date_filter(value: str | None) -> str:
    """Format a datetime string (e.g. '2026-05-05 12:34:56') as '5 May'."""
    if not value:
        return "—"
    try:
        dt = datetime.fromisoformat(str(value).split(".")[0])
        return f"{dt.day} {dt.strftime('%b')}"
    except (ValueError, TypeError):
        return str(value)[:10]


@app.template_filter("long_date")
def long_date_filter(value: str | None) -> str:
    """Format a datetime string (e.g. '2026-09-12 12:34:56') as 'September 12, 2026'."""
    if not value:
        return "—"
    try:
        dt = datetime.fromisoformat(str(value).split(".")[0])
        return f"{dt.strftime('%B')} {dt.day}, {dt.year}"
    except (ValueError, TypeError):
        return str(value)[:10]


@app.template_filter("thousands")
def thousands_filter(value) -> str:
    """Format an integer with thousands separators (11350 -> '11,350')."""
    try:
        return f"{int(value):,}"
    except (ValueError, TypeError):
        return str(value) if value is not None else ""


@app.template_filter("drive")
def drive_filter(minutes) -> str:
    """Drive minutes as h:mm (165 -> '2h45')."""
    from job_search.utils.drive_time import format_minutes
    return format_minutes(minutes)


@app.template_filter("drive_badge")
def drive_badge_filter(minutes) -> str:
    """CSS class for a drive time, in 30-minute steps up to 3h (see base.html)."""
    if minutes is None:
        return "drive-0"
    for level, limit in enumerate((30, 60, 90, 120, 150, 180), start=1):
        if minutes <= limit:
            return f"drive-{level}"
    return "drive-7"


@app.template_filter("industry")
def industry_filter(value: str | None) -> str:
    """Render the primary industry from the stored JSON array of industries."""
    if not value:
        return ""
    try:
        arr = json.loads(value)
        if isinstance(arr, list) and arr:
            return str(arr[0])
    except (ValueError, TypeError):
        pass
    return str(value).strip('[]"')

_db: DatabaseManager | None = None
_ext_db = None
_config: Config | None = None
_cl_mode: str = "auto"

# Runner state
_runner_thread: threading.Thread | None = None
_runner_coordinator = None

# External Runner state
_ext_runner_thread: threading.Thread | None = None
_ext_runner_stop_event = threading.Event()
_ext_runner_stats: dict[str, Any] | None = None
_ext_runner_status_text: str = "Idle"
EXTERNAL_LOG_FILE: str = "logs/external_search.log"


def get_db() -> DatabaseManager:
    global _db
    if _db is None:
        cfg = _config or load_config()
        db_path = getattr(getattr(cfg, "database", None), "path", "data/jobs.db")
        _db = DatabaseManager(db_path)
    return _db


def get_ext_db():
    global _ext_db
    if _ext_db is None:
        from job_search.core.external_database import ExternalDatabaseManager
        _ext_db = ExternalDatabaseManager()
    return _ext_db


def get_cl_mode() -> str:
    return _cl_mode


def get_recruiter_limits() -> dict[str, int]:
    """Per-form character ceilings for the recruiter message card.

    Falls back to the model defaults when the app was initialised without a
    config, which is how the test client builds it.
    """
    if _config is None:
        from job_search.core.config import RecruiterMessageConfig
        return dict(RecruiterMessageConfig().max_chars)
    return dict(_config.recruiter_message.max_chars)


def get_blocked_companies() -> list[str]:
    """Return the blocked companies list from config (empty list if config not loaded)."""
    if _config is None:
        return []
    return list(_config.search.blocked_companies)


_snapshotter = None


def init_app(db: DatabaseManager, config: Config | None = None) -> Flask:
    global _db, _cl_mode, _config, _snapshotter
    _db = db
    _config = config
    if config is not None:
        _cl_mode = config.cover_letter.mode
        # init_app runs twice in one process: view_db calls it, and starting a
        # run from the UI builds a coordinator that calls it again. Without
        # this guard that is a second snapshotter on the same database, free to
        # VACUUM concurrently with the first and doubling the churn the
        # interval floor was added to bound.
        if _snapshotter is None:
            _snapshotter = _start_snapshotter(db, config)
    return app


def _start_snapshotter(db: DatabaseManager, config: Config):
    """Protect the decisions made in this UI.

    Applying, skipping, approving and note-taking happen here, and unlike
    scraped or screened data none of it can be reproduced by re-running
    anything. The pipeline's own snapshots fire at run boundaries, which a
    browsing session never reaches, so the UI needs its own trigger.
    """
    from job_search.core.backup import IdleSnapshotter, SnapshotManager

    cfg = config.backup
    if not cfg.enabled:
        return None

    manager = SnapshotManager(
        config.database.path, directory=cfg.dir, keep=cfg.keep,
        tier_hours=tuple(cfg.tier_hours), offsite=cfg.offsite_path or None,
    )
    snapshotter = IdleSnapshotter(
        manager, idle_seconds=cfg.idle_seconds,
        max_interval_seconds=cfg.max_interval_seconds,
        min_interval_seconds=cfg.min_interval_seconds, reason="webui",
    )
    # Coverage is closed at startup rather than at exit. Snapshotting on the
    # way out meant a 6-11s VACUUM during interpreter shutdown, which an IDE's
    # stop button killed mid-write; here there is no deadline to miss.
    snapshotter.catch_up()
    snapshotter.start()
    return snapshotter


@app.after_request
def _snapshot_after_write(response):
    """Mark the database dirty after any successful mutation.

    Hooked here rather than on each of the 21 POST routes so a route added
    later is covered without anyone remembering to opt in. Marking is cheap;
    the snapshot itself waits for the user to stop clicking.
    """
    if (_snapshotter is not None
            and request.method == "POST"
            and response.status_code < 400):
        _snapshotter.mark_dirty()
    if request.method == "POST" and response.status_code < 400:
        _invalidate_pipeline_stats_cache()
        _invalidate_company_counts_cache()
    return response


_company_counts_cache: dict[tuple, tuple[float, list[tuple[str, int]]]] = {}
_COMPANY_COUNTS_CACHE_TTL = 30.0  # seconds


def _get_cached_company_counts(db, **kwargs) -> list[tuple[str, int]]:
    now = time.monotonic()
    key = tuple(sorted((k, tuple(v) if isinstance(v, (list, set)) else v) for k, v in kwargs.items()))
    if key in _company_counts_cache:
        cached_time, cached_val = _company_counts_cache[key]
        if now - cached_time < _COMPANY_COUNTS_CACHE_TTL:
            return cached_val
    val = db.get_company_counts(**kwargs)
    _company_counts_cache[key] = (now, val)
    return val


def _invalidate_company_counts_cache():
    _company_counts_cache.clear()


_pipeline_stats_cache: dict[tuple, tuple[float, dict]] = {}
_STATS_CACHE_TTL = 4.0  # seconds


def _get_cached_pipeline_stats(db, days=None, cl_mode="auto", auto_screen_cfg=None, include_wide=False, force=False):
    now = time.monotonic()
    key = (days, cl_mode, str(auto_screen_cfg), bool(include_wide))
    if not force and key in _pipeline_stats_cache:
        cached_time, cached_val = _pipeline_stats_cache[key]
        if now - cached_time < _STATS_CACHE_TTL:
            return cached_val
    val = db.get_pipeline_stats(
        days=days, cl_mode=cl_mode, auto_screen_cfg=auto_screen_cfg,
        include_wide=include_wide,
    )
    _pipeline_stats_cache[key] = (now, val)
    return val


def _invalidate_pipeline_stats_cache():
    _pipeline_stats_cache.clear()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    db = get_db()
    days_param = request.args.get("days", "all").strip().lower()
    days_map = {"24h": 1, "14d": 14, "30d": 30, "90d": 90, "all": None}
    days_val = days_map.get(days_param, None)

    stats = db.get_stats()
    auto_cfg = _config.screening.auto_screen if _config else None
    include_wide = _config.search.wide.auto_screen if _config else False
    pipeline_stats = _get_cached_pipeline_stats(
        db, days=days_val, cl_mode=get_cl_mode(),
        auto_screen_cfg=auto_cfg, include_wide=include_wide,
    )
    app_counts = db.get_application_counts(days=days_val)
    cl_mode = get_cl_mode()
    _APPROVAL_DAYS = 30
    _RECENT_DAYS = 7
    pending_approval = len(db.get_jobs_pending_cl_approval(days=_APPROVAL_DAYS)) if cl_mode == "user_approval" else 0
    pending_cl_gen = len(db.get_jobs_pending_cover_letter(mode=cl_mode))
    recent_stats = db.get_recent_stats(days=_RECENT_DAYS)
    is_runner_active = _runner_thread is not None and _runner_thread.is_alive()
    return render_template(
        "index.html", stats=stats, pipeline_stats=pipeline_stats,
        app_counts=app_counts, statuses=APPLICATION_STATUSES,
        cl_mode=cl_mode, pending_approval=pending_approval,
        pending_cl_gen=pending_cl_gen,
        approval_period_days=_APPROVAL_DAYS,
        recent_stats=recent_stats,
        is_runner_active=is_runner_active,
        active_days=days_param,
        archetype_counts=db.get_archetype_counts(selected_only=True),
    )


_PAGE_SIZE = 25


def _get_page() -> int:
    try:
        return max(1, int(request.args.get("page", 1) or 1))
    except (ValueError, TypeError):
        return 1


def _parse_drive_hours(param: str) -> int | None:
    """Parse an hour string (e.g. '2.5') into non-negative minutes, or None."""
    if not param:
        return None
    try:
        val = float(param)
    except ValueError:
        return None
    if val < 0 or val != val:  # reject negative or NaN
        return None
    return int(val * 60)


def _parse_match_param(param: str) -> float | None:
    """Parse a match score ('0.8' or '80') into a 0..1 float, or None."""
    if not param:
        return None
    try:
        val = float(param)
    except ValueError:
        return None
    if val < 0 or val != val:
        return None
    return val / 100.0 if val > 1.0 else val


def _get_match_params() -> tuple[str, float | None, str, float | None]:
    """Return (min_param, min_val, max_param, max_val) from query args."""
    min_p = request.args.get("min_match", "").strip()
    max_p = request.args.get("max_match", "").strip()
    return min_p, _parse_match_param(min_p), max_p, _parse_match_param(max_p)


def _get_sort_params() -> tuple[str, str, str, str, str, str]:
    """Return (sort1, dir1, sort2, dir2, sort3, dir3) from query args."""
    return (
        request.args.get("sort", "created_at"),
        request.args.get("dir", "desc"),
        request.args.get("sort2", "").strip(),
        request.args.get("dir2", "asc").strip(),
        request.args.get("sort3", "").strip(),
        request.args.get("dir3", "desc").strip(),
    )


@app.route("/jobs")
def jobs():
    db = get_db()
    area = request.args.get("area", "local").strip()
    scope = area if area in _SEARCH_AREAS else "local"
    show_drive = scope != "local"
    max_drive_param = request.args.get("md", "").strip() if show_drive else ""
    min_drive_param = request.args.get("mind", "").strip() if show_drive else ""
    max_drive_val = _parse_drive_hours(max_drive_param)
    min_drive_val = _parse_drive_hours(min_drive_param)
    status_filter  = request.args.get("status", "")
    sort_by, sort_dir, sort2, dir2, sort3, dir3 = _get_sort_params()
    search         = request.args.get("search", "").strip()
    remote_filter  = request.args.get("remote", "")   # "1" remote-only, "-1" hide-remote
    potentially_remote_filter = request.args.get("pr", request.args.get("pot_remote", "")).strip()
    cl_filter      = request.args.get("cl_ready", "")
    date_from      = request.args.get("date_from", "")
    date_to        = request.args.get("date_to", "")
    exclude_companies = request.args.getlist("exc")
    include_companies = request.args.getlist("inc")
    keyword_filter = request.args.get("kw", "").strip()
    german_filter  = request.args.get("german", "").strip()
    apply_type     = request.args.get("apply_type", "").strip()
    archetype_filter = request.args.get("archetype", "").strip()
    prefilter_filter = request.args.get("prefiltered", "").strip()
    size_filter    = request.args.get("size", "").strip()
    language_filter = request.args.get("lang", "").strip()
    min_match_param, min_match_val, max_match_param, max_match_val = _get_match_params()
    page           = _get_page()
    offset         = (page - 1) * _PAGE_SIZE

    all_excluded = list(dict.fromkeys(exclude_companies))
    all_included = list(dict.fromkeys(include_companies))

    company_counts = _get_cached_company_counts(
        db,
        selected_only=True,
        status=status_filter, remote_filter=remote_filter,
        potentially_remote_filter=potentially_remote_filter,
        date_from=date_from, date_to=date_to,
        search=search, cl_ready=bool(cl_filter),
        exclude_companies=all_excluded or None,
        include_companies=all_included or None,
        keyword_filter=keyword_filter,
        german_filter=german_filter,
        min_match=min_match_val,
        max_match=max_match_val,
        apply_type=apply_type,
        archetype_filter=archetype_filter,
        prefilter_filter=prefilter_filter,
        size_filter=size_filter,
        language_filter=language_filter,
        scope=scope,
        max_drive_minutes=max_drive_val,
        min_drive_minutes=min_drive_val,
    )
    job_list, total = db.get_selected_jobs(
        sort_by=sort_by, sort_dir=sort_dir,
        search=search, status=status_filter,
        remote_filter=remote_filter,
        potentially_remote_filter=potentially_remote_filter,
        cl_ready=bool(cl_filter),
        date_from=date_from, date_to=date_to,
        exclude_companies=all_excluded or None,
        include_companies=all_included or None,
        limit=_PAGE_SIZE, offset=offset,
        keyword_filter=keyword_filter,
        german_filter=german_filter,
        min_match=min_match_val,
        max_match=max_match_val,
        apply_type=apply_type,
        archetype_filter=archetype_filter,
        prefilter_filter=prefilter_filter,
        size_filter=size_filter,
        language_filter=language_filter,
        scope=scope,
        max_drive_minutes=max_drive_val,
        min_drive_minutes=min_drive_val,
        secondary_sort_by=sort2 or None,
        secondary_sort_dir=dir2,
        tertiary_sort_by=sort3 or None,
        tertiary_sort_dir=dir3,
    )
    total_pages = max(1, (total + _PAGE_SIZE - 1) // _PAGE_SIZE)
    distinct_keywords = db.get_distinct_keywords()

    return render_template(
        "jobs.html", jobs=job_list, status_filter=status_filter,
        statuses=APPLICATION_STATUSES, show_all=False,
        show_drive=show_drive, max_drive=max_drive_param, min_drive=min_drive_param,
        search_area=scope, search_area_names=_search_area_names(),
        current_sort=sort_by, current_dir=sort_dir,
        current_sort2=sort2, current_dir2=dir2,
        current_sort3=sort3, current_dir3=dir3,
        cl_mode=get_cl_mode(),
        search_query=search,
        remote_filter=remote_filter, cl_filter=cl_filter,
        potentially_remote_filter=potentially_remote_filter,
        date_from=date_from, date_to=date_to,
        company_counts=company_counts,
        exclude_companies=exclude_companies,
        include_companies=include_companies,
        keyword_filter=keyword_filter,
        german_filter=german_filter,
        min_match=min_match_param,
        max_match=max_match_param,
        apply_type=apply_type,
        archetype_filter=archetype_filter,
        archetype_counts=db.get_archetype_counts(selected_only=True),
        archetype_labels=ARCHETYPE_LABELS,
        prefilter_filter=prefilter_filter,
        size_filter=size_filter,
        language_filter=language_filter,
        prefilter_counts=db.get_prefilter_counts(),
        distinct_keywords=distinct_keywords,
        page=page, total_pages=total_pages, total=total,
    )


_SEARCH_AREAS = ("local", "wide", "all")


@app.route("/jobs/all")
def jobs_all():
    area = request.args.get("area", "all").strip()
    return _all_jobs_view(scope=area if area in _SEARCH_AREAS else "all")


@app.route("/wide")
def jobs_wide():
    """Jobs from the Germany-wide search, kept apart from the local views."""
    return _all_jobs_view(
        scope="wide",
        base_url="/wide",
        page_title=f"{_config.search.wide.name if _config else 'Wide'} Search Jobs",
    )


def _all_jobs_view(scope: str, base_url: str | None = None, page_title: str | None = None):
    db = get_db()
    is_wide = base_url == "/wide"
    show_drive = scope != "local"
    max_drive_param = request.args.get("md", "").strip() if show_drive else ""
    min_drive_param = request.args.get("mind", "").strip() if show_drive else ""
    max_drive_val = _parse_drive_hours(max_drive_param)
    min_drive_val = _parse_drive_hours(min_drive_param)
    status_filter  = request.args.get("status", "")
    inc_exp        = request.args.get("inc_exp", "").strip()
    include_expired = True if status_filter else (inc_exp == "1")
    sort_by, sort_dir, sort2, dir2, sort3, dir3 = _get_sort_params()
    search         = request.args.get("search", "").strip()
    remote_filter  = request.args.get("remote", "")
    potentially_remote_filter = request.args.get("pr", request.args.get("pot_remote", "")).strip()
    cl_filter      = request.args.get("cl_ready", "")
    date_from      = request.args.get("date_from", "")
    date_to        = request.args.get("date_to", "")
    exclude_companies = request.args.getlist("exc")
    include_companies = request.args.getlist("inc")
    keyword_filter = request.args.get("kw", "").strip()
    german_filter  = request.args.get("german", "").strip()
    apply_type     = request.args.get("apply_type", "").strip()
    archetype_filter = request.args.get("archetype", "").strip()
    prefilter_filter = request.args.get("prefiltered", "").strip()
    size_filter    = request.args.get("size", "").strip()
    screened_filter = request.args.get("screened", "").strip()
    language_filter = request.args.get("lang", "").strip()
    selected_filter = request.args.get("sel", "").strip()
    min_match_param, min_match_val, max_match_param, max_match_val = _get_match_params()
    page           = _get_page()
    offset         = (page - 1) * _PAGE_SIZE

    all_excluded = list(dict.fromkeys(exclude_companies))
    all_included = list(dict.fromkeys(include_companies))

    company_counts = _get_cached_company_counts(
        db,
        selected_only=False,
        status=status_filter, remote_filter=remote_filter,
        potentially_remote_filter=potentially_remote_filter,
        date_from=date_from, date_to=date_to,
        search=search, cl_ready=bool(cl_filter),
        exclude_companies=all_excluded or None,
        include_companies=all_included or None,
        keyword_filter=keyword_filter,
        german_filter=german_filter,
        min_match=min_match_val,
        max_match=max_match_val,
        apply_type=apply_type,
        archetype_filter=archetype_filter,
        prefilter_filter=prefilter_filter,
        size_filter=size_filter,
        language_filter=language_filter,
        selected_filter=selected_filter,
        limit=200,
        scope=scope,
        max_drive_minutes=max_drive_val,
        min_drive_minutes=min_drive_val,
        include_expired=include_expired,
    )
    job_list, total = db.get_all_jobs(
        sort_by=sort_by, sort_dir=sort_dir,
        secondary_sort_by=sort2 or None, secondary_sort_dir=dir2,
        tertiary_sort_by=sort3 or None, tertiary_sort_dir=dir3,
        search=search, status=status_filter,
        remote_filter=remote_filter,
        potentially_remote_filter=potentially_remote_filter,
        cl_ready=bool(cl_filter),
        date_from=date_from, date_to=date_to,
        exclude_companies=all_excluded or None,
        include_companies=all_included or None,
        limit=_PAGE_SIZE, offset=offset,
        keyword_filter=keyword_filter,
        german_filter=german_filter,
        min_match=min_match_val,
        max_match=max_match_val,
        apply_type=apply_type,
        archetype_filter=archetype_filter,
        prefilter_filter=prefilter_filter,
        size_filter=size_filter,
        screened_filter=screened_filter,
        language_filter=language_filter,
        selected_filter=selected_filter,
        scope=scope,
        max_drive_minutes=max_drive_val,
        min_drive_minutes=min_drive_val,
        include_expired=include_expired,
    )
    total_pages = max(1, (total + _PAGE_SIZE - 1) // _PAGE_SIZE)
    distinct_keywords = db.get_distinct_keywords()

    return render_template(
        "jobs.html", jobs=job_list, status_filter=status_filter,
        include_expired=inc_exp,
        statuses=APPLICATION_STATUSES, show_all=True,
        is_wide=is_wide, show_drive=show_drive,
        max_drive=max_drive_param, min_drive=min_drive_param,
        search_area=scope if not is_wide else "", search_area_names=_search_area_names(),
        base_url=base_url, page_title=page_title,
        current_sort=sort_by, current_dir=sort_dir,
        current_sort2=sort2, current_dir2=dir2,
        current_sort3=sort3, current_dir3=dir3,
        cl_mode=get_cl_mode(),
        search_query=search,
        remote_filter=remote_filter, cl_filter=cl_filter,
        potentially_remote_filter=potentially_remote_filter,
        date_from=date_from, date_to=date_to,
        company_counts=company_counts,
        exclude_companies=exclude_companies,
        include_companies=include_companies,
        keyword_filter=keyword_filter,
        german_filter=german_filter,
        min_match=min_match_param,
        max_match=max_match_param,
        apply_type=apply_type,
        archetype_filter=archetype_filter,
        archetype_counts=db.get_archetype_counts(selected_only=True),
        archetype_labels=ARCHETYPE_LABELS,
        prefilter_filter=prefilter_filter,
        size_filter=size_filter,
        screened_filter=screened_filter,
        language_filter=language_filter,
        selected_filter=selected_filter,
        prefilter_counts=db.get_prefilter_counts(),
        distinct_keywords=distinct_keywords,
        page=page, total_pages=total_pages, total=total,
    )


@app.route("/jobs/unscreened")
def jobs_unscreened():
    db = get_db()
    area = request.args.get("area", "local").strip()
    scope = area if area in _SEARCH_AREAS else "local"
    show_drive = scope != "local"
    max_drive_param = request.args.get("md", "").strip() if show_drive else ""
    min_drive_param = request.args.get("mind", "").strip() if show_drive else ""
    max_drive_val = _parse_drive_hours(max_drive_param)
    min_drive_val = _parse_drive_hours(min_drive_param)
    status_filter  = request.args.get("status", "")
    sort_by, sort_dir, sort2, dir2, sort3, dir3 = _get_sort_params()
    search         = request.args.get("search", "").strip()
    remote_filter  = request.args.get("remote", "")
    potentially_remote_filter = request.args.get("pr", request.args.get("pot_remote", "")).strip()
    cl_filter      = request.args.get("cl_ready", "")
    date_from      = request.args.get("date_from", "")
    date_to        = request.args.get("date_to", "")
    exclude_companies = request.args.getlist("exc")
    include_companies = request.args.getlist("inc")
    keyword_filter = request.args.get("kw", "").strip()
    german_filter  = request.args.get("german", "").strip()
    apply_type     = request.args.get("apply_type", "").strip()
    archetype_filter = request.args.get("archetype", "").strip()
    prefilter_filter = request.args.get("prefiltered", "").strip()
    size_filter    = request.args.get("size", "").strip()
    screened_filter = "unscreened"
    language_filter = request.args.get("lang", "").strip()
    min_match_param, min_match_val, max_match_param, max_match_val = _get_match_params()
    page           = _get_page()
    offset         = (page - 1) * _PAGE_SIZE

    all_excluded = list(dict.fromkeys(exclude_companies))
    all_included = list(dict.fromkeys(include_companies))

    company_counts = _get_cached_company_counts(
        db,
        selected_only=False,
        status=status_filter, remote_filter=remote_filter,
        potentially_remote_filter=potentially_remote_filter,
        date_from=date_from, date_to=date_to,
        search=search, cl_ready=bool(cl_filter),
        exclude_companies=all_excluded or None,
        include_companies=all_included or None,
        keyword_filter=keyword_filter,
        german_filter=german_filter,
        min_match=min_match_val,
        max_match=max_match_val,
        apply_type=apply_type,
        archetype_filter=archetype_filter,
        prefilter_filter=prefilter_filter,
        size_filter=size_filter,
        screened_filter=screened_filter,
        language_filter=language_filter,
        limit=200,
        scope=scope,
        max_drive_minutes=max_drive_val,
        min_drive_minutes=min_drive_val,
    )
    job_list, total = db.get_all_jobs(
        sort_by=sort_by, sort_dir=sort_dir,
        secondary_sort_by=sort2 or None, secondary_sort_dir=dir2,
        tertiary_sort_by=sort3 or None, tertiary_sort_dir=dir3,
        search=search, status=status_filter,
        remote_filter=remote_filter,
        potentially_remote_filter=potentially_remote_filter,
        cl_ready=bool(cl_filter),
        date_from=date_from, date_to=date_to,
        exclude_companies=all_excluded or None,
        include_companies=all_included or None,
        limit=_PAGE_SIZE, offset=offset,
        keyword_filter=keyword_filter,
        german_filter=german_filter,
        min_match=min_match_val,
        max_match=max_match_val,
        apply_type=apply_type,
        archetype_filter=archetype_filter,
        prefilter_filter=prefilter_filter,
        size_filter=size_filter,
        screened_filter=screened_filter,
        language_filter=language_filter,
        scope=scope,
        max_drive_minutes=max_drive_val,
        min_drive_minutes=min_drive_val,
    )
    total_pages = max(1, (total + _PAGE_SIZE - 1) // _PAGE_SIZE)
    distinct_keywords = db.get_distinct_keywords()

    return render_template(
        "jobs.html", jobs=job_list, status_filter=status_filter,
        include_expired="",
        statuses=APPLICATION_STATUSES, show_all=True, is_unscreened=True,
        page_title="Unscreened Jobs",
        base_url="/jobs/unscreened",
        show_drive=show_drive, max_drive=max_drive_param, min_drive=min_drive_param,
        search_area=scope, search_area_names=_search_area_names(),
        current_sort=sort_by, current_dir=sort_dir,
        current_sort2=sort2, current_dir2=dir2,
        current_sort3=sort3, current_dir3=dir3,
        cl_mode=get_cl_mode(),
        search_query=search,
        remote_filter=remote_filter, cl_filter=cl_filter,
        potentially_remote_filter=potentially_remote_filter,
        date_from=date_from, date_to=date_to,
        company_counts=company_counts,
        exclude_companies=exclude_companies,
        include_companies=include_companies,
        keyword_filter=keyword_filter,
        german_filter=german_filter,
        min_match=min_match_param,
        max_match=max_match_param,
        apply_type=apply_type,
        archetype_filter=archetype_filter,
        archetype_counts=db.get_archetype_counts(selected_only=True),
        archetype_labels=ARCHETYPE_LABELS,
        prefilter_filter=prefilter_filter,
        size_filter=size_filter,
        screened_filter=screened_filter,
        language_filter=language_filter,
        prefilter_counts=db.get_prefilter_counts(),
        distinct_keywords=distinct_keywords,
        page=page, total_pages=total_pages, total=total,
    )


@app.route("/jobs/<int:job_id>")
def job_detail(job_id: int):
    db = get_db()
    job = db.get_selected_job(job_id)
    if job is None:
        abort(404)
    prev_job_id, next_job_id = db.get_adjacent_job_ids(job_id)
    skills = db.get_skills_for_job(job_id)
    skills_desc = getattr(job, "skillsDescription", None)
    job_desc = getattr(job, "description", None) or ""
    if not skills and (job_desc or skills_desc):
        try:
            from job_search.skills.open_extractor import OpenSkillExtractor
            extracted = OpenSkillExtractor().extract_all(job_desc, skills_desc)
            if extracted:
                db.index_job_skills(job_id, extracted)
                skills = sorted(list(extracted))
        except Exception:
            pass

    from job_search.ai.assistant import load_chat
    from job_search.ai.salary_research import load_salary_chat
    assistant_chat_history = load_chat(job.assistant_chat_file)
    assistant_model = getattr(getattr(_config, "assistant", None), "model", "gemini-4-hydrogen")
    chat_dir = getattr(getattr(_config, "salary_research", None), "chat_dir", "data/salary_chats")
    salary_chat_history = load_salary_chat(job_id, is_external=False, chat_dir=chat_dir)
    salary_model = getattr(getattr(_config, "salary_research", None), "model", "gemini-4-hydrogen")
    return render_template("job_detail.html", job=job, statuses=APPLICATION_STATUSES,
                           archetype_labels=ARCHETYPE_LABELS,
                           cl_mode=get_cl_mode(),
                           recruiter_limits=get_recruiter_limits(),
                           prev_job_id=prev_job_id,
                           next_job_id=next_job_id,
                           assistant_chat_history=assistant_chat_history,
                           assistant_model=assistant_model,
                           salary_chat_history=salary_chat_history,
                           salary_model=salary_model,
                           skills=skills,
                           tagline_presets=TAGLINE_PRESETS,
                           default_tagline=default_tagline_for_archetype(job.archetype))


@app.route("/jobs/<int:job_id>/status", methods=["POST"])
def update_status(job_id: int):
    db = get_db()
    status = request.form.get("status", "").strip()
    if status not in APPLICATION_STATUSES and status != "":
        abort(400)
    db.mark_application_status(job_id, status if status else None)
    return redirect(url_for("job_detail", job_id=job_id))


@app.route("/jobs/clean", methods=["POST"])
def clean_jobs():
    global _runner_thread, _runner_coordinator, _config
    if _runner_thread is None or not _runner_thread.is_alive():
        if _config is not None:
            from job_search.orchestration.coordinator import JobSearchCoordinator
            _runner_coordinator = JobSearchCoordinator(_config, stages={"clean"})

            def run_pipeline():
                from job_search.utils.logging import setup_logging
                setup_logging(level=_config.logging.level, log_file=_config.logging.file)
                try:
                    _runner_coordinator.start(resume=True)
                finally:
                    _runner_coordinator.cleanup()

            _runner_thread = threading.Thread(target=run_pipeline, name="runner-ui-thread", daemon=True)
            _runner_thread.start()

    return redirect(url_for("runner_dashboard"))


@app.route("/jobs/<int:job_id>/notes", methods=["POST"])
def update_notes(job_id: int):
    db = get_db()
    if db.get_selected_job(job_id) is None:
        abort(404)
    notes = request.form.get("notes", "").strip()
    db.update_user_notes(job_id, notes if notes else None)

    action = request.form.get("action", "save")
    if action == "save_and_regenerate":
        # 1. Clear existing cover letter record & export files
        db.prepare_cover_letter_regeneration(job_id)
        from job_search.export.exporter import delete_cover_letter_export
        project_root = Path(app.root_path).parents[2]
        delete_cover_letter_export(db, job_id, output_dir=str(project_root / "data" / "export"))

        # 2. Push job into live runner queue if active
        global _runner_coordinator, _runner_thread
        enqueued = False
        if _runner_coordinator is not None and _runner_thread is not None and _runner_thread.is_alive():
            try:
                _runner_coordinator._cover_letter_queue.put(job_id)
                enqueued = True
            except Exception as exc:
                from loguru import logger
                logger.warning("Could not push job {} to live queue: {}", job_id, exc)

        if enqueued:
            flash(f"Instructions saved and cover letter reset for job #{job_id}! Pushed to live generation queue.", "success")
        else:
            flash(f"Instructions saved and cover letter reset for job #{job_id} (marked approved). Start the runner to generate.", "info")
    else:
        flash("Cover letter instructions saved.", "success")

    return _redirect_back(request.form, job_id)


@app.route("/jobs/<int:job_id>/cover-letter/update", methods=["POST"])
def update_cover_letter(job_id: int):
    db = get_db()
    if db.get_selected_job(job_id) is None:
        abort(404)
    cl_text = request.form.get("cover_letter_text", "").strip()
    tagline = request.form.get("header_tagline", "").strip()
    job_title = (request.form.get("job_title") or request.form.get("pdf_job_title") or "").strip()
    company_name = (request.form.get("company_name") or request.form.get("pdf_company_name") or "").strip()

    if cl_text:
        db.save_cover_letter(job_id, cl_text, model="manual-edit", api_key_index=0)

    updates = {}
    if job_title:
        updates["title"] = job_title
    if company_name:
        updates["company_name"] = company_name
    if tagline:
        updates["header_tagline"] = tagline
    if updates:
        db.update_job_details(job_id, updates)

    flash("Cover letter and details saved successfully.", "success")
    return redirect(url_for("job_detail", job_id=job_id))


@app.route("/jobs/<int:job_id>/cover-letter/delete", methods=["POST"])
def delete_cover_letter(job_id: int):
    db = get_db()
    if db.get_selected_job(job_id) is None:
        abort(404)

    # 1. Clear database cover letter record and update status
    db.delete_cover_letter_record(job_id)

    # 2. Delete export files (.txt, .pdf) and update index.csv
    from job_search.export.exporter import delete_cover_letter_export
    project_root = Path(app.root_path).parents[2]
    delete_cover_letter_export(db, job_id, output_dir=str(project_root / "data" / "export"))

    flash(f"Cover letter deleted for job #{job_id}. Status updated in DB.", "success")
    return _redirect_back(request.form, job_id)


@app.route("/jobs/<int:job_id>/cover-letter/regenerate", methods=["POST"])
def regenerate_cover_letter(job_id: int):
    db = get_db()
    if db.get_selected_job(job_id) is None:
        abort(404)

    # 1. Clear existing cover letter record & export files
    db.prepare_cover_letter_regeneration(job_id)
    from job_search.export.exporter import delete_cover_letter_export
    project_root = Path(app.root_path).parents[2]
    delete_cover_letter_export(db, job_id, output_dir=str(project_root / "data" / "export"))

    # 2. Push job into live runner queue if active
    global _runner_coordinator, _runner_thread
    enqueued = False
    if _runner_coordinator is not None and _runner_thread is not None and _runner_thread.is_alive():
        try:
            _runner_coordinator._cover_letter_queue.put(job_id)
            enqueued = True
        except Exception as exc:
            from loguru import logger
            logger.warning("Could not push job {} to live queue: {}", job_id, exc)

    if enqueued:
        flash(f"Cover letter reset for job #{job_id} and pushed to live generation queue!", "success")
    else:
        flash(f"Cover letter reset for job #{job_id} and marked approved for generation. Start the runner to generate.", "info")

    return _redirect_back(request.form, job_id)



@app.route("/jobs/<int:job_id>/recruiter-message/generate", methods=["POST"])
def generate_recruiter_message_route(job_id: int):
    """Draft a LinkedIn outreach message now and return it as JSON.

    The only synchronous provider call on a job page. Everything else that
    reaches Gemini from the Web UI hands work to a background worker, but a
    recruiter message is worth nothing an hour later: you are looking at the
    posting, so the answer has to arrive in this request.
    """
    if _config is None:
        return jsonify({"error": "Configuration not loaded"}), 500

    db = get_db()
    job = db.get_selected_job(job_id)
    if job is None:
        abort(404)

    length = (request.form.get("length") or request.args.get("length") or "note").strip()
    if length not in RECRUITER_MESSAGE_LENGTHS:
        return jsonify({"error": f"Unknown message length: {length}"}), 400

    # Imported here, not at module scope, for the same reason as the batch
    # collect route: app.py must stay importable without secrets or the SDK.
    from job_search.ai import recruiter_message as rm
    from job_search.core.config import load_secrets

    try:
        api_keys = load_secrets().gemini_api_keys
        text = rm.generate_recruiter_message(
            config=_config, db=db, api_keys=api_keys, job=job, length=length,
        )
    except rm.RecruiterMessageError as exc:
        return jsonify({"error": str(exc)}), 502
    except Exception as exc:
        from loguru import logger
        logger.exception("Recruiter message route failed for job {}", job_id)
        return jsonify({"error": str(exc)}), 500

    db.save_recruiter_message(job_id, text, kind=length)
    return jsonify({
        "success": True, "text": text, "kind": length, "chars": len(text),
        "limit": _config.recruiter_message.max_chars.get(length),
    })


@app.route("/jobs/<int:job_id>/recruiter-message/update", methods=["POST"])
def update_recruiter_message(job_id: int):
    """Save an edited draft. kind is left as generated — this is an edit."""
    db = get_db()
    if db.get_selected_job(job_id) is None:
        abort(404)
    text = request.form.get("recruiter_message", "").strip()
    if text:
        db.save_recruiter_message(job_id, text)
    else:
        db.clear_recruiter_message(job_id)
    return _redirect_back(request.form, job_id)


@app.route("/jobs/<int:job_id>/recruiter-message/delete", methods=["POST"])
def delete_recruiter_message(job_id: int):
    db = get_db()
    if db.get_selected_job(job_id) is None:
        abort(404)
    db.clear_recruiter_message(job_id)
    flash(f"Recruiter message cleared for job #{job_id}.", "success")
    return _redirect_back(request.form, job_id)


@app.route("/jobs/<int:job_id>/assistant/chat", methods=["POST"])
def assistant_chat(job_id: int):
    """Ask a question to the AI assistant for a specific job."""
    db = get_db()
    job = db.get_selected_job(job_id)
    if job is None:
        abort(404)

    data = request.get_json(silent=True) or request.form
    message = (data.get("message") or "").strip()
    if not message:
        return jsonify({"error": "Message cannot be empty"}), 400

    if _config is None:
        return jsonify({"error": "Configuration not loaded"}), 500

    context_types = data.get("context_types")
    if isinstance(context_types, str):
        context_types = [c.strip() for c in context_types.split(",") if c.strip()]
    elif not isinstance(context_types, list):
        context_types = ["job_description", "cv"]

    from job_search.ai.assistant import (
        AssistantError,
        ask_assistant,
        load_chat,
        save_chat,
    )
    from job_search.ai.prompt_manager import PromptManager
    from job_search.core.config import load_secrets

    try:
        api_keys = load_secrets().gemini_api_keys
        if not api_keys:
            return jsonify({"error": "No Gemini API keys configured. Set GEMINI_API_KEY_1 in config/.env."}), 500

        try:
            prompts = PromptManager()
            cv_data = prompts._cv
            narrative_data = prompts._narrative
        except Exception:
            cv_data = None
            narrative_data = None

        history = load_chat(job.assistant_chat_file)
        reply, updated_messages = ask_assistant(
            config=_config,
            api_keys=api_keys,
            job=job,
            message=message,
            context_types=context_types,
            history=history,
            cv_data=cv_data,
            cover_letter_text=job.cover_letter_text,
            narrative_data=narrative_data,
        )

        chat_dir = getattr(getattr(_config, "assistant", None), "chat_dir", "data/chats")
        file_path = save_chat(job_id, updated_messages, chat_dir=chat_dir)
        if job.assistant_chat_file != file_path:
            db.save_assistant_chat_file(job_id, file_path)

        return jsonify({
            "success": True,
            "reply": reply,
            "history": updated_messages,
            "chat_file": file_path,
        })
    except AssistantError as exc:
        return jsonify({"error": str(exc)}), 502
    except Exception as exc:
        from loguru import logger
        logger.exception("Assistant chat route failed for job {}", job_id)
        return jsonify({"error": str(exc)}), 500


@app.route("/jobs/<int:job_id>/assistant/history", methods=["GET"])
def assistant_history(job_id: int):
    """Return existing conversation history for a job."""
    db = get_db()
    job = db.get_selected_job(job_id)
    if job is None:
        abort(404)

    from job_search.ai.assistant import load_chat
    history = load_chat(job.assistant_chat_file)
    return jsonify({"success": True, "history": history})


@app.route("/jobs/<int:job_id>/assistant/clear", methods=["POST"])
def assistant_clear(job_id: int):
    """Clear conversation history for a job and delete the chat file."""
    db = get_db()
    job = db.get_selected_job(job_id)
    if job is None:
        abort(404)

    from job_search.ai.assistant import delete_chat
    if job.assistant_chat_file:
        delete_chat(job.assistant_chat_file)
        db.save_assistant_chat_file(job_id, None)

    return jsonify({"success": True, "history": []})


@app.route("/jobs/<int:job_id>/salary-research", methods=["POST"])
def job_salary_research(job_id: int):
    """Execute grounded salary research or process follow-up messages."""
    db = get_db()
    job = db.get_selected_job(job_id)
    if job is None:
        abort(404)

    payload = request.get_json(silent=True) or {}
    message = (payload.get("message") or "").strip()
    user_note = (payload.get("user_note") or "").strip()
    is_initial = bool(payload.get("is_initial", False))

    from job_search.ai.salary_research import (
        SalaryResearchError,
        ask_salary_research,
        load_salary_chat,
        save_salary_chat,
    )
    from job_search.ai.prompt_manager import PromptManager
    from job_search.core.config import load_secrets

    try:
        api_keys = load_secrets().gemini_api_keys
        if not api_keys:
            return jsonify({"error": "No Gemini API keys configured. Set GEMINI_API_KEY_1 in config/.env."}), 500

        try:
            prompts = PromptManager()
            cv_data = prompts._cv
            narrative_data = prompts._narrative
        except Exception:
            cv_data = None
            narrative_data = None

        chat_dir = getattr(getattr(_config, "salary_research", None), "chat_dir", "data/salary_chats")
        history = load_salary_chat(job_id, is_external=False, chat_dir=chat_dir)
        reply, updated_messages = ask_salary_research(
            config=_config,
            api_keys=api_keys,
            job=job,
            message=message,
            user_note=user_note,
            is_initial=is_initial,
            history=history,
            cv_data=cv_data,
            narrative_data=narrative_data,
        )

        file_path = save_salary_chat(job_id, updated_messages, is_external=False, chat_dir=chat_dir)

        return jsonify({
            "success": True,
            "reply": reply,
            "history": updated_messages,
            "chat_file": file_path,
        })
    except SalaryResearchError as exc:
        return jsonify({"error": str(exc)}), 502
    except Exception as exc:
        from loguru import logger
        logger.exception("Salary research route failed for job {}", job_id)
        return jsonify({"error": str(exc)}), 500


@app.route("/jobs/<int:job_id>/salary-research/history", methods=["GET"])
def job_salary_research_history(job_id: int):
    """Return existing salary research conversation history for a job."""
    db = get_db()
    job = db.get_selected_job(job_id)
    if job is None:
        abort(404)

    from job_search.ai.salary_research import load_salary_chat
    chat_dir = getattr(getattr(_config, "salary_research", None), "chat_dir", "data/salary_chats")
    history = load_salary_chat(job_id, is_external=False, chat_dir=chat_dir)
    return jsonify({"success": True, "history": history})


@app.route("/jobs/<int:job_id>/salary-research/clear", methods=["POST"])
def job_salary_research_clear(job_id: int):
    """Clear salary research conversation history for a job and delete the chat file."""
    db = get_db()
    job = db.get_selected_job(job_id)
    if job is None:
        abort(404)

    from job_search.ai.salary_research import delete_salary_chat
    chat_dir = getattr(getattr(_config, "salary_research", None), "chat_dir", "data/salary_chats")
    delete_salary_chat(job_id, is_external=False, chat_dir=chat_dir)
    return jsonify({"success": True, "history": []})



@app.route("/jobs/<int:job_id>/cover-letter/pdf", methods=["GET", "POST"])
def download_cover_letter_pdf(job_id: int):
    db = get_db()
    job = db.get_selected_job(job_id)
    if job is None and request.method == "GET":
        abort(404)
    
    project_root = Path(app.root_path).parents[2]

    # Read live unsaved inputs from form / json / args with robust key fallbacks
    override_title = (
        request.form.get("job_title")
        or request.form.get("pdf_job_title")
        or request.args.get("job_title")
        or request.args.get("pdf_job_title")
    )
    override_company = (
        request.form.get("company_name")
        or request.form.get("pdf_company_name")
        or request.args.get("company_name")
        or request.args.get("pdf_company_name")
    )
    override_cl_text = (
        request.form.get("cover_letter_text")
        or request.args.get("cover_letter_text")
    )
    override_tagline = (
        request.form.get("header_tagline")
        or request.args.get("header_tagline")
    )

    is_live_generation = (
        request.method == "POST"
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or request.is_json
    )

    # Workaround / Auto-save live draft to DB so edits are preserved persistently
    if override_cl_text and override_cl_text.strip():
        try:
            db.save_cover_letter(job_id, override_cl_text.strip(), model="live-draft", api_key_index=0)
        except Exception as e:
            from loguru import logger
            logger.warning("Could not auto-save cover letter live draft: {}", e)

    updates = {}
    if override_title and override_title.strip():
        updates["title"] = override_title.strip()
    if override_company and override_company.strip():
        updates["company_name"] = override_company.strip()
    if override_tagline and override_tagline.strip():
        updates["header_tagline"] = override_tagline.strip()
    if updates:
        try:
            db.update_job_details(job_id, updates)
        except Exception as e:
            from loguru import logger
            logger.warning("Could not auto-save job details live draft: {}", e)

    try:
        from job_search.export.latex_exporter import generate_cover_letter_pdf

        effective_company = (
            override_company.strip()
            if override_company and override_company.strip()
            else (job.company_name if job else "Company")
        )
        expected_path = get_cover_letter_pdf_path(project_root, effective_company)

        # On GET requests (e.g. clicking 'View PDF' in new tab), if PDF already exists
        # and no re-generation requested, serve existing PDF directly without re-compiling with defaults!
        if not is_live_generation and expected_path.exists() and not request.args.get("regenerate"):
            pdf_path = expected_path
        else:
            effective_tagline = (
                override_tagline
                or getattr(job, "header_tagline", None)
                or default_tagline_for_archetype(getattr(job, "archetype", None) if job else None)
            )
            pdf_path = generate_cover_letter_pdf(
                job_id,
                db,
                project_root,
                override_title=override_title,
                override_company=override_company,
                override_cl_text=override_cl_text,
                override_tagline=effective_tagline,
            )
        
        rel_path = str(pdf_path.resolve())

        # Return JSON confirmation for POST/AJAX requests instead of forcing file download
        if is_live_generation:
            return jsonify({
                "success": True,
                "pdf_path": str(pdf_path.resolve()),
                "relative_path": rel_path,
                "filename": pdf_path.name,
                "message": f"PDF generated successfully at {rel_path}",
            })

        response = make_response(send_file(pdf_path, as_attachment=False))
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response
    except Exception as exc:
        from loguru import logger
        logger.error("Failed to generate PDF cover letter for job {}: {}", job_id, exc)
        return jsonify({"error": str(exc)}), 500


@app.route("/jobs/<int:job_id>/cover-letter/prompt")
def cover_letter_prompt(job_id: int):
    """Show the exact cover letter prompt for a job, ready to paste elsewhere.

    Useful for trying the same prompt against a different model without
    re-implementing the archetype selection or the CV rendering.
    """
    from job_search.ai.prompt_manager import PromptManager

    db = get_db()
    job = db.get_selected_job(job_id)
    if job is None:
        abort(404)

    prompts = PromptManager()
    system, user = prompts.format_cover_letter_prompt(
        job_title=job.title or "",
        company_name=job.company_name,
        job_location=job.formattedLocation,
        job_description=job.description,
        archetype=job.archetype,
        user_notes=job.user_notes,
    )
    combined = (
        "===== SYSTEM PROMPT =====\n\n" + system
        + "\n\n===== USER PROMPT =====\n\n" + user + "\n"
    )

    if request.args.get("download"):
        safe = re.sub(r"[^\w\-]", "_", (job.company_name or "job"))[:40]
        return Response(
            combined,
            mimetype="text/plain; charset=utf-8",
            headers={"Content-Disposition":
                     f'attachment; filename="cover_letter_prompt_{safe}_{job_id}.txt"'},
        )

    return render_template(
        "prompt_export.html", job=job, system_prompt=system,
        user_prompt=user, combined=combined,
        archetype_labels=ARCHETYPE_LABELS,
    )


@app.route("/stats")
def search_stats():
    db = get_db()
    days_param = request.args.get("days", 30, type=int)
    days = days_param if days_param in (7, 30, 90, 0) else 30
    combos = db.get_search_combo_stats(days=days if days > 0 else None)
    return render_template("stats.html", combos=combos, stats_period_days=days,
                           archetype_counts=db.get_archetype_counts(),
                           archetype_labels=ARCHETYPE_LABELS)


@app.route("/jobs/<int:job_id>/quick-apply", methods=["POST"])
def quick_apply(job_id: int):
    """Toggle applied status inline from the job list."""
    db = get_db()
    job = db.get_selected_job(job_id)
    if job is None:
        abort(404)
    new_status = None if job.application_status == "applied" else "applied"
    db.mark_application_status(job_id, new_status)
    return _redirect_to_list(request.form)


@app.route("/jobs/<int:job_id>/quick-skip", methods=["POST"])
def quick_skip(job_id: int):
    """Toggle skipped status inline from the job list."""
    db = get_db()
    job = db.get_selected_job(job_id)
    if job is None:
        abort(404)
    new_status = None if job.application_status == "skipped" else "skipped"
    db.mark_application_status(job_id, new_status)
    return _redirect_to_list(request.form)


@app.route("/jobs/<int:job_id>/cl-approve", methods=["POST"])
def cl_approve(job_id: int):
    """Mark job as approved for cover letter generation."""
    db = get_db()
    if db.get_selected_job(job_id) is None:
        abort(404)
    db.set_cl_approval(job_id, 1)
    return _redirect_back(request.form, job_id)


@app.route("/jobs/<int:job_id>/cl-reject", methods=["POST"])
def cl_reject(job_id: int):
    """Mark job as rejected for cover letter generation (user won't apply)."""
    db = get_db()
    if db.get_selected_job(job_id) is None:
        abort(404)
    db.set_cl_approval(job_id, 0)
    return _redirect_back(request.form, job_id)


@app.route("/jobs/<int:job_id>/cl-reset", methods=["POST"])
def cl_reset(job_id: int):
    """Clear the user CL approval decision."""
    db = get_db()
    if db.get_selected_job(job_id) is None:
        abort(404)
    db.set_cl_approval(job_id, None)
    return _redirect_back(request.form, job_id)


@app.route("/jobs/batch-status", methods=["POST"])
def batch_update_status():
    db = get_db()
    status = request.form.get("status", "").strip()
    raw_ids = request.form.getlist("job_ids")
    if status not in APPLICATION_STATUSES and status != "":
        abort(400)
    job_ids = [int(i) for i in raw_ids if str(i).isdigit()]
    if job_ids:
        db.mark_application_status_batch(job_ids, status if status else None)
    return _redirect_to_list(request.form)


@app.route("/jobs/batch-cl-approve", methods=["POST"])
def batch_cl_approve():
    db = get_db()
    action = request.form.get("action", "").strip()
    raw_ids = request.form.getlist("job_ids")
    job_ids = [int(i) for i in raw_ids if str(i).isdigit()]
    if job_ids:
        if action == "approve":
            db.set_cl_approval_batch(job_ids, 1)
        elif action == "reject":
            db.set_cl_approval_batch(job_ids, 0)
        elif action == "reset":
            db.set_cl_approval_batch(job_ids, None)
    return _redirect_to_list(request.form)


@app.route("/jobs/<int:job_id>/screen", methods=["POST"])
def screen_job_now(job_id: int):
    global _config
    if _config is None:
        abort(500, "Configuration not loaded")
    db = get_db()
    job = db.get_job_details(job_id)
    if job is None:
        abort(404, f"Job #{job_id} not found")

    try:
        from job_search.ai.screener import screen_single_job
        result = screen_single_job(job_id, _config, db)
        status_label = "SELECTED" if result.is_selected else "NOT SELECTED"
        pct = int(round((result.cv_match_score or 0) * 100))
        flash(f"Job #{job_id} screened successfully: {status_label} (Match: {pct}%)", "success")
    except Exception as exc:
        flash(f"Error screening job #{job_id}: {exc}", "danger")

    return _redirect_back(request.form, job_id)


@app.route("/jobs/<int:job_id>/fetch-details", methods=["POST"])
def fetch_job_details_now(job_id: int):
    """Fetch LinkedIn details for one job on demand.

    For jobs the title prefilter rejected before their details were scraped:
    without a description, screening them has nothing to work with. Unlike the
    pipeline's details worker this never deletes the job (blocked company,
    404) or re-applies prefilters — the user asked for this one explicitly, so
    the job and its existing prefilter reason are left as they are.
    """
    if _config is None:
        abort(500, "Configuration not loaded")
    db = get_db()
    if db.get_job_details(job_id) is None:
        abort(404, f"Job #{job_id} not found")

    from job_search.core.session_store import load_session
    from job_search.scraping.details import JobNotFoundError, fetch_job_details

    session = load_session(_config.auth.session_file)
    if session is None:
        flash("No saved LinkedIn session. Run `uv run job-search login`, then try again.", "danger")
        return _redirect_back(request.form, job_id)

    try:
        fields = fetch_job_details(session, job_id)
    except JobNotFoundError:
        flash(f"Job #{job_id} no longer exists on LinkedIn; nothing to fetch.", "warning")
        return _redirect_back(request.form, job_id)
    except Exception as exc:
        hint = " Your LinkedIn session may have expired: run `uv run job-search login`." \
            if " 401 " in f" {exc} " or " 403 " in f" {exc} " else ""
        flash(f"Could not fetch details for job #{job_id}: {str(exc)[:200]}.{hint}", "danger")
        return _redirect_back(request.form, job_id)

    db.update_job_details(job_id, fields)
    flash(f"Details fetched for job #{job_id}. You can screen it now.", "success")

    company = (fields.get("company_name") or "").strip()
    if company and company.lower() in {c.lower() for c in _config.search.blocked_companies}:
        flash(f"Note: '{company}' is on your blocked companies list.", "warning")

    return _redirect_back(request.form, job_id)


@app.route("/jobs/batch-screen", methods=["POST"])
def batch_screen_jobs():
    global _config
    if _config is None:
        abort(500, "Configuration not loaded")
    db = get_db()
    raw_ids = request.form.getlist("job_ids")
    job_ids = [int(i) for i in raw_ids if str(i).isdigit()]
    if not job_ids:
        flash("No jobs selected for batch screening.", "warning")
        return _redirect_to_list(request.form)

    from job_search.core.config import load_secrets
    api_keys = load_secrets().gemini_api_keys
    if not api_keys:
        flash("No Gemini API key configured, cannot reach the Batch API.", "danger")
        return _redirect_to_list(request.form)

    try:
        from job_search.ai.batch_screener import BatchScreener
        screener = BatchScreener(_config, db, api_key=api_keys[0])
        batch_id = screener.submit(job_ids)
        if batch_id is not None:
            flash(
                f"Submitted {len(job_ids)} job(s) for batch screening (Batch #{batch_id}). "
                "Collect results from the Runner tab once processing completes.",
                "success",
            )
        else:
            flash("No eligible jobs could be submitted for batch screening.", "warning")
    except Exception as exc:
        flash(f"Error submitting batch screening: {exc}", "danger")

    return _redirect_to_list(request.form)


def _redirect_back(form, job_id: int):
    """Redirect to job detail or job list depending on the 'source' form field."""
    if form.get("source") == "detail":
        return redirect(url_for("job_detail", job_id=job_id))
    return _redirect_to_list(form)


def _redirect_to_list(form) -> "Response":
    referrer = request.referrer
    if referrer:
        parsed = urlparse(referrer)
        if not parsed.netloc or parsed.netloc == request.host:
            return redirect(referrer)

    status_filter = form.get("status_filter", "")
    if form.get("is_wide", ""):
        return redirect(url_for("jobs_wide", status=status_filter) if status_filter else url_for("jobs_wide"))
    is_unscreened = form.get("is_unscreened", "")
    if is_unscreened:
        return redirect(url_for("jobs_unscreened", status=status_filter) if status_filter else url_for("jobs_unscreened"))
    show_all = form.get("show_all", "")
    if show_all:
        return redirect(url_for("jobs_all", status=status_filter) if status_filter else url_for("jobs_all"))
    if status_filter:
        return redirect(url_for("jobs", status=status_filter))
    return redirect(url_for("jobs"))


# ---------------------------------------------------------------------------
# Manual Job Import
# ---------------------------------------------------------------------------

# Matches a bare numeric ID or extracts the ID from a LinkedIn jobs URL.
# LinkedIn URL formats:
#   /jobs/view/4411863756/
#   /jobs/view/data-scientist-at-company-4411863756/
_JOB_ID_RE = re.compile(r"(?:linkedin\.com/jobs/view/[^/]*?[-/])?(\d{7,})")


def _parse_job_ids(raw: str) -> tuple[list[int], list[str]]:
    """Return (valid_ids, invalid_tokens) parsed from a free-form text input."""
    tokens = re.split(r"[\s,]+", raw.strip())
    valid, invalid = [], []
    seen = set()
    for token in tokens:
        if not token:
            continue
        m = _JOB_ID_RE.search(token)
        if m:
            job_id = int(m.group(1))
            if job_id not in seen:
                seen.add(job_id)
                valid.append(job_id)
        else:
            invalid.append(token)
    return valid, invalid


@app.route("/jobs/import", methods=["GET", "POST"])
def import_jobs():
    result = None
    if request.method == "POST":
        raw = request.form.get("job_ids", "")
        scope = "wide" if request.form.get("scope") == "wide" else "local"
        valid_ids, invalid_tokens = _parse_job_ids(raw)

        added, skipped = [], []
        db = get_db()
        for job_id in valid_ids:
            if db.job_exists(job_id):
                status = db.get_job_status(job_id)
                status["scope"] = db.get_job_scope(job_id)
                skipped.append(status)
            else:
                db.insert_job(job_id, keyword="manual", location_id="manual", scope=scope)
                # Push to the live details queue if the runner is running
                if _runner_coordinator is not None and _runner_thread is not None and _runner_thread.is_alive():
                    _runner_coordinator._details_queue.put(job_id)
                added.append(job_id)

        runner_live = _runner_thread is not None and _runner_thread.is_alive()
        result = {
            "added": added,
            "skipped": skipped,
            "invalid": invalid_tokens,
            "runner_live": runner_live,
            "scope": scope,
        }

    return render_template("import_jobs.html", result=result, scope_names=_scope_names())


def _search_area_names() -> dict[str, str]:
    wide = _config.search.wide.name if _config else "Germany"
    return {"local": "Frankfurt", "wide": f"{wide} (wide)", "all": "Both"}


def _scope_names() -> dict[str, str]:
    wide = _config.search.wide.name if _config else "Germany"
    return {"local": "Local search", "wide": f"{wide} (wide) search"}


# ---------------------------------------------------------------------------
# Drive times
# ---------------------------------------------------------------------------

@app.route("/jobs/<int:job_id>/drive-time", methods=["POST"])
def job_drive_time(job_id: int):
    """Compute (action=compute) or set by hand (minutes=...) a job's drive time."""
    from job_search.utils import drive_time

    db = get_db()
    job = db.get_selected_job(job_id)
    if job is None:
        abort(404)
    key = job.location_key or drive_time.normalize_city(job.formattedLocation)
    if not key:
        flash("This job's location names no single city, so there is nothing to drive to.", "warning")
        return redirect(url_for("job_detail", job_id=job_id))
    if not job.location_key:
        db.update_job_details(job_id, {"location_key": key})

    raw = request.form.get("minutes", "").strip()
    if raw:
        try:
            if ":" in raw:
                hours, mins = raw.split(":", 1)
                minutes = int(hours) * 60 + int(mins)
            else:
                minutes = round(float(raw.replace(",", ".")) * 60)
        except ValueError:
            flash("Enter the drive time as hours (2.5) or h:mm (2:30).", "danger")
            return redirect(url_for("job_detail", job_id=job_id))
        drive_time.set_manual(db, key, minutes, job.formattedLocation)
        flash(f"Drive time for {job.formattedLocation} set to {drive_time.format_minutes(minutes)}.", "success")
    else:
        # A fresh lookup: drop any cached failure first so ensure() retries.
        cached = db.get_drive_time(key)
        if cached and cached["source"] in ("failed", "unresolved"):
            db.upsert_drive_time(key, cached["display"], None, source="failed")
        minutes = drive_time.ensure(db, _config.drive_time, key, job.formattedLocation)
        if minutes is None:
            flash("Could not compute a drive time for this location. You can set it by hand.", "warning")
        else:
            flash(f"Drive time: {drive_time.format_minutes(minutes)}.", "success")
    return redirect(url_for("job_detail", job_id=job_id))



# ---------------------------------------------------------------------------
# Runner UI Routes
# ---------------------------------------------------------------------------

@app.route("/prefiltered")
def prefiltered():
    """Review what the deterministic prefilters caught, rule by rule.

    Separate from the jobs list because title-stage rejections are never
    scraped, and the jobs list requires scraped = 1. Filtering that list by a
    title rule returned an empty table, which read as "nothing matched" rather
    than "these are not in this table".
    """
    db = get_db()
    rules = db.get_prefilter_counts()
    reason = request.args.get("reason", "").strip()

    match = next((r for r in rules if r["reason"] == reason), None)
    jobs = db.get_prefiltered_jobs(reason) if match else []

    return render_template(
        "prefiltered.html",
        rules=rules,
        total=sum(r["count"] for r in rules),
        selected_reason=match["reason"] if match else "",
        selected_count=match["count"] if match else 0,
        selected_stage=match["stage"] if match else "",
        jobs=jobs,
    )


@app.route("/runner")
def runner_dashboard():
    global _runner_thread, _runner_coordinator
    from job_search.core import runcontrol
    from job_search.core.session_store import load_session, session_saved_at

    db = get_db()
    in_process = _runner_thread is not None and _runner_thread.is_alive()

    active_stages = []
    if in_process and _runner_coordinator is not None:
        active_stages = list(_runner_coordinator._stages)
    else:
        _runner_thread = None
        _runner_coordinator = None
        active_stages = ["search", "details", "screen", "cover-letter"]

    # The lock is the only thing that can see a scheduled run in another process.
    lock = runcontrol.is_locked(
        _config.execution.lock_file, _config.execution.lock_stale_after_minutes
    ) if _config else None
    is_running = in_process or lock is not None

    session_saved = session_saved_at(_config.auth.session_file) if _config else None
    auto_cfg = _config.screening.auto_screen if _config else None
    include_wide = _config.search.wide.auto_screen if _config else False
    pipeline_stats = _get_cached_pipeline_stats(
        db, cl_mode=get_cl_mode(), auto_screen_cfg=auto_cfg, include_wide=include_wide,
    )
    ext_in_process = _ext_runner_thread is not None and _ext_runner_thread.is_alive()
    return render_template(
        "runner.html",
        is_running=is_running,
        active_stages=active_stages,
        lock=lock,
        stopping=runcontrol.stop_requested(_config.execution.stop_file) if _config else False,
        pause_remaining=runcontrol.pause_remaining(_config.schedule.pause_file) if _config else None,
        session_saved_at=session_saved,
        open_batches=db.get_open_batch_jobs(),
        recent_batches=db.get_recent_batch_jobs(limit=8),
        clean_orders=CLEAN_ORDERS,
        clean_order_default=_config.cleaner.order if _config else "newest",
        clean_backlog=db.count_jobs_pending_clean(),
        pipeline_stats=pipeline_stats,
        ext_is_running=ext_in_process,
        ext_status_text=_ext_runner_status_text,
    )


@app.route("/runner/stop", methods=["POST"])
def runner_stop():
    """Ask the running pipeline to stop, whichever process owns it.

    Two mechanisms, because a run may live in this process (started from the
    web UI) or in a separate scheduled process. Signalling the in-process
    coordinator is immediate; the stop file is what a scheduled run sees.
    Threads are deliberately not joined here, the background run_pipeline()
    thread owns cleanup and joining would block the browser.
    """
    global _runner_coordinator
    from job_search.core import runcontrol

    if _runner_coordinator is not None:
        _runner_coordinator._shutdown.request_shutdown()

    runcontrol.request_stop(_config.execution.stop_file, reason="requested from web UI")
    flash("Stop requested. The run will finish its current item and exit.", "warning")
    return redirect(url_for("runner_dashboard"))


@app.route("/runner/force-stop", methods=["POST"])
def runner_force_stop():
    """Terminate the run by pid and clear the lock. Blunt, but it is your machine."""
    import signal

    from job_search.core import runcontrol

    lock = runcontrol.read_lock(_config.execution.lock_file)
    if lock is None:
        flash("Nothing is running.", "info")
        return redirect(url_for("runner_dashboard"))
    try:
        os.kill(lock.pid, signal.SIGTERM)
        flash(f"Sent SIGTERM to pid {lock.pid}.", "warning")
    except OSError as exc:
        flash(f"Could not terminate pid {lock.pid}: {exc}", "danger")
    runcontrol.release_lock(_config.execution.lock_file)
    runcontrol.clear_stop(_config.execution.stop_file)
    return redirect(url_for("runner_dashboard"))


@app.route("/runner/pause", methods=["POST"])
def runner_pause():
    from job_search.core import runcontrol

    preset = request.form.get("preset", _config.schedule.default_pause)
    resume_at = runcontrol.pause_schedule(
        _config.schedule.pause_file, preset=preset,
        morning_hour=_config.schedule.morning_resume_hour,
    )
    flash(
        f"Scheduled runs paused until {resume_at:%a %H:%M}." if resume_at
        else "Scheduled runs paused indefinitely. Remember to resume them.",
        "warning" if resume_at else "danger",
    )
    return redirect(url_for("runner_dashboard"))


@app.route("/runner/resume", methods=["POST"])
def runner_resume():
    from job_search.core import runcontrol

    runcontrol.resume_schedule(_config.schedule.pause_file)
    flash("Scheduled runs resumed.", "success")
    return redirect(url_for("runner_dashboard"))


@app.route("/runner/batch/collect", methods=["POST"])
def runner_collect_batches():
    """Poll every open batch now and write back whatever has finished.

    Safe to press at any time, including mid-run: a result is only written if
    the job still points at the batch it came from, so nothing here can
    overwrite a fresher answer.
    """
    if _config is None:
        abort(500, "Configuration not loaded")

    from job_search.ai.batch_screener import BatchScreener
    from job_search.core.config import load_secrets

    api_keys = load_secrets().gemini_api_keys
    if not api_keys:
        flash("No Gemini API key configured, cannot reach the Batch API.", "danger")
        return redirect(url_for("runner_dashboard"))

    if not get_db().get_open_batch_jobs():
        flash("No open batches to collect.", "info")
        return redirect(url_for("runner_dashboard"))

    try:
        screener = BatchScreener(_config, get_db(), api_key=api_keys[0])
        summary = screener.collect_all(
            stale_after_hours=_config.screening.batch_stale_after_hours
        )
    except Exception as exc:
        flash(f"Could not collect batches: {exc}", "danger")
        return redirect(url_for("runner_dashboard"))

    if summary.get("skipped"):
        flash(
            "A collection is already running (a scheduled task, or the run "
            "that just started). Its results land in the same place — refresh "
            "in a moment.",
            "info",
        )
        return redirect(url_for("runner_dashboard"))

    if summary["collected"]:
        flash(
            f"Collected {summary['collected']} screening result(s) from "
            f"{summary['checked']} batch(es).",
            "success",
        )
    elif summary["still_running"]:
        flash(
            f"{summary['still_running']} batch(es) are still running at the "
            f"provider. Nothing to write back yet.",
            "info",
        )
    else:
        flash(f"Checked {summary['checked']} batch(es), nothing new.", "info")
    return redirect(url_for("runner_dashboard"))


@app.route("/runner/batch/<int:batch_id>/abandon", methods=["POST"])
def runner_abandon_batch(batch_id: int):
    """Release a batch's jobs so they can be screened immediately."""
    released = get_db().abandon_batch_job(batch_id)
    flash(
        f"Batch {batch_id} abandoned, {released} job(s) released. "
        f"Those requests will be billed twice if the batch still completes.",
        "warning",
    )
    return redirect(url_for("runner_dashboard"))


@app.route("/runner/start", methods=["POST"])
def runner_start():
    global _runner_thread, _runner_coordinator, _config

    if _runner_thread is not None and _runner_thread.is_alive():
        return redirect(url_for("runner_dashboard"))

    if _config is None:
        abort(500, "Configuration not loaded")

    # Parse stages
    stages = request.form.getlist("stages")
    if not stages:
        from job_search.orchestration.coordinator import ALL_STAGES
        stages = list(ALL_STAGES)
        
    resume = request.form.get("resume") == "on"
    # Which end of the cleaner backlog to work from this time. Picked per run
    # rather than fixed, because the sweep never reaches the far end inside its
    # runtime budget — alternating is how the whole database gets covered.
    clean_order = request.form.get("clean_order", "").strip() or None

    from job_search.orchestration.coordinator import JobSearchCoordinator
    _runner_coordinator = JobSearchCoordinator(
        _config, stages=set(stages), clean_order=clean_order)

    def run_pipeline():
        from job_search.utils.logging import setup_logging
        setup_logging(level=_config.logging.level, log_file=_config.logging.file)
        try:
            _runner_coordinator.start(resume=resume)
        finally:
            _runner_coordinator.cleanup()

    _runner_thread = threading.Thread(target=run_pipeline, name="runner-ui-thread", daemon=True)
    _runner_thread.start()

    return redirect(url_for("runner_dashboard"))


@app.route("/runner/clear-errors", methods=["POST"])
def runner_clear_errors():
    db = get_db()
    db.reset_all_pipeline_errors()
    return redirect(url_for("runner_dashboard"))


@app.route("/runner/status")
def runner_status():
    global _runner_thread
    from job_search.core import runcontrol

    # Must match runner_dashboard's definition exactly: a scheduled run in
    # another process is only visible through the lock. If this checked the
    # in-process thread alone, it would report "not running" during a scheduled
    # run while the page was rendered "running", and the client would reload the
    # page on every poll trying to reconcile the two.
    in_process = _runner_thread is not None and _runner_thread.is_alive()
    lock = runcontrol.is_locked(
        _config.execution.lock_file, _config.execution.lock_stale_after_minutes
    ) if _config else None
    is_running = in_process or lock is not None

    db = get_db()
    auto_cfg = _config.screening.auto_screen if _config else None
    include_wide = _config.search.wide.auto_screen if _config else False
    pipeline_stats = _get_cached_pipeline_stats(
        db, cl_mode=get_cl_mode(), auto_screen_cfg=auto_cfg, include_wide=include_wide,
    )
    return jsonify({
        "is_running": is_running,
        "pipeline_stats": pipeline_stats,
    })


def _tail_log_file(log_path: Path, max_lines: int = 200) -> str:
    if not log_path.exists():
        return "Log file not found."
    try:
        with open(log_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            filesize = f.tell()
            block_size = 8192

            lines = []
            pos = max(0, filesize - block_size)
            f.seek(pos, os.SEEK_SET)

            data = f.read().decode("utf-8", errors="replace")
            lines = data.splitlines()

            while len(lines) < max_lines and pos > 0:
                pos = max(0, pos - block_size)
                f.seek(pos, os.SEEK_SET)
                data = f.read(block_size).decode("utf-8", errors="replace")
                lines = (data + lines[0]).splitlines() + lines[1:]

            last_lines = lines[-max_lines:]
            return "\n".join(last_lines)
    except Exception as e:
        return f"Error reading logs: {e}"


def start_external_search_background(
    providers: list[str],
    limit: int = 30,
    keyword_override: str | None = None,
    location_override: str | None = None,
) -> bool:
    global _ext_runner_thread, _ext_runner_stop_event, _ext_runner_stats, _ext_runner_status_text
    if _ext_runner_thread is not None and _ext_runner_thread.is_alive():
        return False

    _ext_runner_stop_event.clear()
    _ext_runner_status_text = "Running"
    _ext_runner_stats = None

    def worker():
        global _ext_runner_stats, _ext_runner_status_text
        from job_search.scraping.external.orchestrator import ExternalSearchOrchestrator
        from loguru import logger

        ext_log_path = Path(EXTERNAL_LOG_FILE)
        ext_log_path.parent.mkdir(parents=True, exist_ok=True)
        sink_id = logger.add(
            str(ext_log_path),
            level="INFO",
            format="{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {name}:{line} - {message}",
            rotation="10 MB",
            retention="7 days",
            encoding="utf-8",
        )
        try:
            logger.info("=== Starting External Search Pipeline ===")
            logger.info("Selected Providers: {}", providers)
            if keyword_override:
                logger.info("Keyword Override: '{}'", keyword_override)
            if location_override:
                logger.info("Location Override: '{}'", location_override)
            logger.info("Limit per provider/query: {}", limit)

            orchestrator = ExternalSearchOrchestrator(config=_config, external_db=get_ext_db())
            _ext_runner_stats = orchestrator.run_search(
                provider_names=providers,
                keywords_override=[keyword_override] if keyword_override else None,
                location_override=location_override,
                limit_per_search=limit,
                should_stop=lambda: _ext_runner_stop_event.is_set(),
            )
            if _ext_runner_stop_event.is_set():
                logger.warning("=== External Search Pipeline Stopped by User ===")
                _ext_runner_status_text = "Stopped"
            else:
                logger.info(
                    "=== External Job Search Finished! Total Found: {}, New Saved: {}, LinkedIn Matched: {} ===",
                    _ext_runner_stats.get("total_found", 0),
                    _ext_runner_stats.get("new_inserted", 0),
                    _ext_runner_stats.get("matched_linkedin", 0),
                )
                _ext_runner_status_text = "Completed"
        except Exception as e:
            logger.exception("=== External Search Pipeline Failed: {} ===", e)
            _ext_runner_status_text = f"Error: {e}"
        finally:
            try:
                logger.remove(sink_id)
            except Exception:
                pass

    _ext_runner_thread = threading.Thread(target=worker, name="ext-runner-thread", daemon=True)
    _ext_runner_thread.start()
    return True


@app.route("/runner/logs")
def runner_logs():
    global _config
    if _config is None or not _config.logging.file:
        return jsonify({"logs": "Log file not configured."})

    log_path = Path(_config.logging.file)
    return jsonify({"logs": _tail_log_file(log_path)})


@app.route("/runner/external/start", methods=["POST"])
def runner_external_start():
    providers = request.form.getlist("providers") or list(DEFAULT_PROVIDERS)
    limit = int(request.form.get("limit", 30) or 30)
    keyword_override = request.form.get("keyword", "").strip() or None
    location_override = request.form.get("location", "").strip() or None

    started = start_external_search_background(
        providers=providers,
        limit=limit,
        keyword_override=keyword_override,
        location_override=location_override,
    )
    if started:
        flash("External search started in background. Monitor progress in External Search Logs.", "info")
    else:
        flash("External search is already running.", "warning")
    return redirect(url_for("runner_dashboard"))


@app.route("/runner/external/stop", methods=["POST"])
def runner_external_stop():
    global _ext_runner_stop_event, _ext_runner_thread
    if _ext_runner_thread is not None and _ext_runner_thread.is_alive():
        _ext_runner_stop_event.set()
        flash("Stop requested for external search. It will exit shortly.", "warning")
    else:
        flash("External search is not running.", "info")
    return redirect(url_for("runner_dashboard"))


@app.route("/runner/external/status")
def runner_external_status():
    global _ext_runner_thread, _ext_runner_status_text, _ext_runner_stats
    is_running = _ext_runner_thread is not None and _ext_runner_thread.is_alive()
    return jsonify({
        "is_running": is_running,
        "status_text": _ext_runner_status_text,
        "stats": _ext_runner_stats,
    })


@app.route("/runner/external/logs")
def runner_external_logs():
    log_path = Path(EXTERNAL_LOG_FILE)
    if not log_path.exists():
        return jsonify({"logs": "No external search logs available yet. Start an external search to see live output."})
    return jsonify({"logs": _tail_log_file(log_path)})


# ---------------------------------------------------------------------------
# External Jobs Routes (Non-LinkedIn)
# ---------------------------------------------------------------------------

@app.route("/external-jobs")
def external_jobs():
    ext_db = get_ext_db()
    page = max(1, int(request.args.get("page", 1) or 1))
    
    # Sources filter (supports multi-select comma-separated or repeated param)
    sources_param = request.args.getlist("source")
    if len(sources_param) == 1 and "," in sources_param[0]:
        sources = [s.strip().lower() for s in sources_param[0].split(",") if s.strip()]
    elif sources_param:
        sources = [s.strip().lower() for s in sources_param if s.strip()]
    else:
        sources = []
    source_str = ",".join(sources) if sources else "all"

    # Status filter (supports 'all', 'pending', 'applied', 'skipped', 'expired')
    status_param = request.args.get("status", "").strip().lower()
    
    # LinkedIn Match filter (supports multi-select checkbox list or comma-separated string)
    matched_param_raw = request.args.getlist("matched") or request.args.getlist("mt")
    if len(matched_param_raw) == 1 and "," in matched_param_raw[0]:
        matched_items = [m.strip().lower() for m in matched_param_raw[0].split(",") if m.strip()]
    elif matched_param_raw:
        matched_items = [m.strip().lower() for m in matched_param_raw if m.strip()]
    else:
        matched_items = []

    if "all" in matched_items:
        matched_items = []

    matched_str = ",".join(matched_items) if matched_items else "all"

    keyword = request.args.get("kw", request.args.get("keyword", "all")).strip()
    lang = request.args.get("lang", "").strip().lower()
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()
    sort_by = request.args.get("sort", "created_at").strip()
    sort_dir = request.args.get("dir", "desc").strip()
    search_q = request.args.get("q", request.args.get("search", "")).strip()

    # Synchronize LinkedIn statuses for matched records from jobs.db
    ext_db.sync_matched_linkedin_statuses()

    filters = dict(
        source=sources if sources and "all" not in sources else None,
        application_status=status_param if status_param and status_param != "all" else None,
        prefilter_status="accepted",
        keyword=keyword if keyword != "all" else None,
        matched_only=matched_items if matched_items else None,
        search_query=search_q if search_q else None,
        language=lang if lang and lang != "all" else None,
        date_from=date_from if date_from else None,
        date_to=date_to if date_to else None,
    )
    jobs, total_count = ext_db.get_jobs(
        page=page, page_size=_PAGE_SIZE, sort_by=sort_by, sort_dir=sort_dir, **filters
    )
    total_pages = max(1, (total_count + _PAGE_SIZE - 1) // _PAGE_SIZE)
    # A page past the end (e.g. a stale link after a filter narrowed the list)
    # shows the last page instead of an empty table.
    if page > total_pages:
        page = total_pages
        jobs, total_count = ext_db.get_jobs(
            page=page, page_size=_PAGE_SIZE, sort_by=sort_by, sort_dir=sort_dir, **filters
        )

    stats = ext_db.get_stats()
    # Option counts in the filter dropdowns, given the other active filters.
    facets = ext_db.get_filter_counts(**filters)

    return render_template(
        "external_jobs.html",
        jobs=jobs,
        stats=stats,
        facets=facets,
        total_count=total_count,
        total_pages=total_pages,
        current_page=page,
        current_sources=sources,
        current_source_str=source_str,
        current_status=status_param,
        current_matched=matched_str,
        current_matched_list=matched_items,
        current_keyword=keyword,
        current_lang=lang,
        current_date_from=date_from,
        current_date_to=date_to,
        current_sort=sort_by,
        current_dir=sort_dir,
        search_query=search_q,
        ext_is_running=(_ext_runner_thread is not None and _ext_runner_thread.is_alive()),
    )


@app.route("/external-jobs/<int:job_id>")
def external_job_detail(job_id: int):
    ext_db = get_ext_db()
    job = ext_db.get_job(job_id)
    if not job:
        abort(404)

    from job_search.ai.assistant import load_chat
    from job_search.ai.salary_research import load_salary_chat
    chat_file = job.get("assistant_chat_file")
    assistant_chat_history = load_chat(chat_file) if chat_file else []
    assistant_model = getattr(getattr(_config, "assistant", None), "model", "gemini-4-hydrogen") if _config else "gemini-4-hydrogen"
    chat_dir = getattr(getattr(_config, "salary_research", None), "chat_dir", "data/salary_chats")
    salary_chat_history = load_salary_chat(job_id, is_external=True, chat_dir=chat_dir)
    salary_model = getattr(getattr(_config, "salary_research", None), "model", "gemini-4-hydrogen") if _config else "gemini-4-hydrogen"

    from job_search.scraping.external.providers import MARKDOWN_SOURCES

    skills = []
    if job.get("description"):
        try:
            from job_search.skills.open_extractor import OpenSkillExtractor
            skills = sorted(list(OpenSkillExtractor().extract_from_description(job.get("description", ""))))
        except Exception:
            pass

    return render_template(
        "external_job_detail.html",
        job=job,
        description_is_markdown=job.get("source") in MARKDOWN_SOURCES,
        assistant_chat_history=assistant_chat_history,
        assistant_model=assistant_model,
        salary_chat_history=salary_chat_history,
        salary_model=salary_model,
        skills=skills,
        tagline_presets=TAGLINE_PRESETS,
        default_tagline=default_tagline_for_archetype(job.get("archetype")),
    )


@app.route("/external-jobs/<int:job_id>/status", methods=["POST"])
def update_external_job_status(job_id: int):
    ext_db = get_ext_db()
    status = request.form.get("status", "").strip().lower()
    ext_db.update_application_status(job_id, status)
    if status:
        flash(f"Status updated to '{status.capitalize()}'.", "success")
    else:
        flash("Status reset to Pending.", "info")
    return redirect(request.referrer or url_for("external_job_detail", job_id=job_id))


@app.route("/external-jobs/<int:job_id>/screen", methods=["POST"])
def screen_external_job_route(job_id: int):
    ext_db = get_ext_db()
    job = ext_db.get_job(job_id)
    if not job:
        abort(404)

    try:
        from job_search.ai.external_ai import screen_external_job
        res = screen_external_job(job, config=_config)
        ext_db.update_screening_result(
            job_id,
            cv_match_score=res["cv_match_score"],
            archetype=res["archetype"],
            reasoning=res["screening_reasoning"],
        )
        flash(f"Screened job! CV Match Score: {int(res['cv_match_score'] * 100)}% (Archetype {res['archetype']})", "success")
    except Exception as e:
        from loguru import logger
        logger.error("Failed to screen external job #{}: {}", job_id, e)
        flash(f"Error screening job: {e}", "danger")

    return redirect(url_for("external_job_detail", job_id=job_id))


@app.route("/external-jobs/<int:job_id>/generate-cl", methods=["POST"])
def generate_external_cl_route(job_id: int):
    ext_db = get_ext_db()
    job = ext_db.get_job(job_id)
    if not job:
        abort(404)

    try:
        from job_search.ai.external_ai import generate_external_cover_letter
        cl_text = generate_external_cover_letter(job, config=_config)
        ext_db.update_cover_letter(job_id, cl_text)
        flash("Generated cover letter draft!", "success")
    except Exception as e:
        from loguru import logger
        logger.error("Failed to generate cover letter for external job #{}: {}", job_id, e)
        flash(f"Error generating cover letter: {e}", "danger")

    return redirect(url_for("external_job_detail", job_id=job_id))


@app.route("/external-jobs/<int:job_id>/notes", methods=["POST"])
def update_external_notes(job_id: int):
    ext_db = get_ext_db()
    job = ext_db.get_job(job_id)
    if not job:
        abort(404)
    notes = request.form.get("notes", "").strip()
    ext_db.update_user_notes(job_id, notes if notes else None)

    action = request.form.get("action", "save")
    if action == "save_and_regenerate":
        try:
            from job_search.ai.external_ai import generate_external_cover_letter
            updated_job = ext_db.get_job(job_id)
            cl_text = generate_external_cover_letter(updated_job, config=_config)
            ext_db.update_cover_letter(job_id, cl_text)
            flash("Instructions saved and cover letter regenerated!", "success")
        except Exception as exc:
            from loguru import logger
            logger.error("Failed to regenerate cover letter for external job #{}: {}", job_id, exc)
            flash(f"Instructions saved, but cover letter generation failed: {exc}", "danger")
    else:
        flash("Cover letter instructions saved.", "success")

    return redirect(url_for("external_job_detail", job_id=job_id))


@app.route("/external-jobs/<int:job_id>/save-cl", methods=["POST"])
@app.route("/external-jobs/<int:job_id>/cover-letter/update", methods=["POST"])
def save_external_cl_route(job_id: int):
    ext_db = get_ext_db()
    job = ext_db.get_job(job_id)
    if not job:
        abort(404)

    cl_text = request.form.get("cover_letter_text", "").strip()
    tagline = request.form.get("header_tagline", "").strip()
    job_title = (request.form.get("job_title") or request.form.get("pdf_job_title") or "").strip()
    company_name = (request.form.get("company_name") or request.form.get("pdf_company_name") or "").strip()

    updates = {}
    if cl_text:
        updates["cover_letter_text"] = cl_text
    if job_title:
        updates["title"] = job_title
    if company_name:
        updates["company_name"] = company_name
    if tagline:
        updates["header_tagline"] = tagline

    if updates:
        ext_db.update_job_details(job_id, updates)

    flash("Cover letter changes saved successfully.", "success")
    return redirect(url_for("external_job_detail", job_id=job_id))


@app.route("/external-jobs/<int:job_id>/cover-letter/pdf", methods=["GET", "POST"])
@app.route("/external-jobs/<int:job_id>/export-pdf", methods=["GET", "POST"])
def export_external_job_pdf(job_id: int):
    ext_db = get_ext_db()
    job = ext_db.get_job(job_id)
    if not job:
        abort(404)

    project_root = Path(app.root_path).parents[2]

    override_title = (
        request.form.get("job_title")
        or request.form.get("pdf_job_title")
        or request.args.get("job_title")
        or request.args.get("pdf_job_title")
    )
    override_company = (
        request.form.get("company_name")
        or request.form.get("pdf_company_name")
        or request.args.get("company_name")
        or request.args.get("pdf_company_name")
    )
    override_cl_text = (
        request.form.get("cover_letter_text")
        or request.args.get("cover_letter_text")
    )
    override_tagline = (
        request.form.get("header_tagline")
        or request.args.get("header_tagline")
    )

    is_live_generation = (
        request.method == "POST"
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or request.is_json
    )

    # Auto-save edits to external DB so edits are preserved persistently
    updates = {}
    if override_cl_text and override_cl_text.strip():
        updates["cover_letter_text"] = override_cl_text.strip()
    if override_title and override_title.strip():
        updates["title"] = override_title.strip()
    if override_company and override_company.strip():
        updates["company_name"] = override_company.strip()
    if override_tagline and override_tagline.strip():
        updates["header_tagline"] = override_tagline.strip()

    if updates:
        try:
            ext_db.update_job_details(job_id, updates)
        except Exception as e:
            from loguru import logger
            logger.warning("Could not auto-save external job details live draft: {}", e)

    effective_title = (override_title.strip() if override_title and override_title.strip() else job.get("title", ""))
    effective_company = (override_company.strip() if override_company and override_company.strip() else job.get("company_name", ""))
    cl_text = (override_cl_text.strip() if override_cl_text and override_cl_text.strip() else (job.get("cover_letter_text") or "").strip())

    if not cl_text:
        if is_live_generation:
            return jsonify({"error": "No cover letter text found to export. Generate or write one first."}), 400
        flash("No cover letter text found to export. Generate or write one first.", "warning")
        return redirect(url_for("external_job_detail", job_id=job_id))

    try:
        from job_search.export.latex_exporter import generate_cover_letter_pdf

        expected_path = get_cover_letter_pdf_path(project_root, effective_company)

        # On GET requests (e.g. clicking 'View PDF' in new tab), if PDF already exists
        # and no re-generation requested, serve existing PDF directly without re-compiling with defaults!
        if not is_live_generation and expected_path.exists() and not request.args.get("regenerate"):
            pdf_path = expected_path
        else:
            effective_tagline = (
                override_tagline
                or job.get("header_tagline")
                or default_tagline_for_archetype(job.get("archetype"))
            )
            pdf_path = generate_cover_letter_pdf(
                job_id=0,
                db=get_db(),
                project_root=project_root,
                override_title=effective_title,
                override_company=effective_company,
                override_cl_text=cl_text,
                override_tagline=effective_tagline,
            )
        rel_path = str(pdf_path.resolve())

        # Return JSON confirmation for POST/AJAX requests instead of forcing file download
        if is_live_generation:
            return jsonify({
                "success": True,
                "pdf_path": str(pdf_path.resolve()),
                "relative_path": rel_path,
                "filename": pdf_path.name,
                "message": f"PDF generated successfully at {rel_path}",
            })

        response = make_response(send_file(pdf_path, as_attachment=False))
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response
    except Exception as e:
        from loguru import logger
        logger.error("Failed to export PDF for external job #{}: {}", job_id, e)
        if is_live_generation:
            return jsonify({"error": str(e)}), 500
        flash(f"Error generating PDF: {e}", "danger")
        return redirect(url_for("external_job_detail", job_id=job_id))


@app.route("/external-jobs/<int:job_id>/assistant/chat", methods=["POST"])
def external_job_assistant_chat(job_id: int):
    """Ask AI assistant about an external job with full context selection parity."""
    ext_db = get_ext_db()
    job = ext_db.get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404

    data = request.get_json(silent=True) or request.form
    message = (data.get("message") or "").strip()
    if not message:
        return jsonify({"error": "Message cannot be empty"}), 400

    context_types = data.get("context_types")
    if isinstance(context_types, str):
        context_types = [c.strip() for c in context_types.split(",") if c.strip()]
    elif not isinstance(context_types, list):
        context_types = ["job_description", "cv"]

    from types import SimpleNamespace
    from job_search.ai.assistant import (
        AssistantError,
        ask_assistant,
        load_chat,
        save_chat,
    )
    from job_search.ai.prompt_manager import PromptManager
    from job_search.core.config import load_secrets

    try:
        api_keys = load_secrets().gemini_api_keys
        if not api_keys:
            return jsonify({"error": "No Gemini API keys configured. Set GEMINI_API_KEY_1 in config/.env."}), 500

        try:
            prompts = PromptManager()
            cv_data = prompts._cv
            narrative_data = prompts._narrative
        except Exception:
            cv_data = None
            narrative_data = None

        job_obj = SimpleNamespace(**job)
        chat_file = job.get("assistant_chat_file")
        history = load_chat(chat_file)

        reply, updated_messages = ask_assistant(
            config=_config,
            api_keys=api_keys,
            job=job_obj,
            message=message,
            context_types=context_types,
            history=history,
            cv_data=cv_data,
            cover_letter_text=job.get("cover_letter_text"),
            narrative_data=narrative_data,
        )

        chat_dir = getattr(getattr(_config, "assistant", None), "chat_dir", "data/chats")
        file_path = save_chat(job_id, updated_messages, chat_dir=chat_dir)
        ext_db.update_assistant_chat_file(job_id, file_path)

        return jsonify({
            "success": True,
            "reply": reply,
            "history": updated_messages,
            "chat_file": file_path,
        })
    except AssistantError as exc:
        return jsonify({"error": str(exc)}), 502
    except Exception as exc:
        from loguru import logger
        logger.exception("External assistant chat route failed for job {}", job_id)
        return jsonify({"error": str(exc)}), 500


@app.route("/external-jobs/<int:job_id>/assistant/clear", methods=["POST"])
def external_job_assistant_clear(job_id: int):
    """Clear conversation history for an external job."""
    ext_db = get_ext_db()
    job = ext_db.get_job(job_id)
    if not job:
        abort(404)

    from job_search.ai.assistant import delete_chat
    chat_file = job.get("assistant_chat_file")
    if chat_file:
        delete_chat(chat_file)
        ext_db.update_assistant_chat_file(job_id, "")

    return jsonify({"success": True})


@app.route("/external-jobs/<int:job_id>/salary-research", methods=["POST"])
def external_job_salary_research(job_id: int):
    """Execute grounded salary research or process follow-up messages for an external job."""
    ext_db = get_ext_db()
    job = ext_db.get_job(job_id)
    if not job:
        abort(404)

    payload = request.get_json(silent=True) or {}
    message = (payload.get("message") or "").strip()
    user_note = (payload.get("user_note") or "").strip()
    is_initial = bool(payload.get("is_initial", False))

    from job_search.ai.salary_research import (
        SalaryResearchError,
        ask_salary_research,
        load_salary_chat,
        save_salary_chat,
    )
    from job_search.ai.prompt_manager import PromptManager
    from job_search.core.config import load_secrets

    try:
        api_keys = load_secrets().gemini_api_keys
        if not api_keys:
            return jsonify({"error": "No Gemini API keys configured. Set GEMINI_API_KEY_1 in config/.env."}), 500

        try:
            prompts = PromptManager()
            cv_data = prompts._cv
            narrative_data = prompts._narrative
        except Exception:
            cv_data = None
            narrative_data = None

        job_obj = SimpleNamespace(**job)
        chat_dir = getattr(getattr(_config, "salary_research", None), "chat_dir", "data/salary_chats")
        history = load_salary_chat(job_id, is_external=True, chat_dir=chat_dir)
        reply, updated_messages = ask_salary_research(
            config=_config,
            api_keys=api_keys,
            job=job_obj,
            message=message,
            user_note=user_note,
            is_initial=is_initial,
            history=history,
            cv_data=cv_data,
            narrative_data=narrative_data,
        )

        file_path = save_salary_chat(job_id, updated_messages, is_external=True, chat_dir=chat_dir)

        return jsonify({
            "success": True,
            "reply": reply,
            "history": updated_messages,
            "chat_file": file_path,
        })
    except SalaryResearchError as exc:
        return jsonify({"error": str(exc)}), 502
    except Exception as exc:
        from loguru import logger
        logger.exception("External salary research route failed for job {}", job_id)
        return jsonify({"error": str(exc)}), 500


@app.route("/external-jobs/<int:job_id>/salary-research/history", methods=["GET"])
def external_job_salary_research_history(job_id: int):
    """Return existing salary research conversation history for an external job."""
    ext_db = get_ext_db()
    job = ext_db.get_job(job_id)
    if not job:
        abort(404)

    from job_search.ai.salary_research import load_salary_chat
    chat_dir = getattr(getattr(_config, "salary_research", None), "chat_dir", "data/salary_chats")
    history = load_salary_chat(job_id, is_external=True, chat_dir=chat_dir)
    return jsonify({"success": True, "history": history})


@app.route("/external-jobs/<int:job_id>/salary-research/clear", methods=["POST"])
def external_job_salary_research_clear(job_id: int):
    """Clear salary research conversation history for an external job and delete the chat file."""
    ext_db = get_ext_db()
    job = ext_db.get_job(job_id)
    if not job:
        abort(404)

    from job_search.ai.salary_research import delete_salary_chat
    chat_dir = getattr(getattr(_config, "salary_research", None), "chat_dir", "data/salary_chats")
    delete_salary_chat(job_id, is_external=True, chat_dir=chat_dir)
    return jsonify({"success": True, "history": []})



@app.route("/external-jobs/run-search", methods=["POST"])
def run_external_search_route():
    providers = request.form.getlist("providers") or list(DEFAULT_PROVIDERS)
    limit = int(request.form.get("limit", 10) or 10)
    keyword_override = request.form.get("keyword", "").strip() or None
    location_override = request.form.get("location", "").strip() or None

    started = start_external_search_background(
        providers=providers,
        limit=limit,
        keyword_override=keyword_override,
        location_override=location_override,
    )
    if started:
        flash("External search started in background. You can monitor live logs on the Runner page.", "info")
    else:
        flash("External search is already running.", "warning")

    return redirect(url_for("external_jobs"))


@app.route("/external-jobs/stop-search", methods=["POST"])
def stop_external_search_route():
    global _ext_runner_stop_event, _ext_runner_thread
    if _ext_runner_thread is not None and _ext_runner_thread.is_alive():
        _ext_runner_stop_event.set()
        flash("Stop requested for external search. It will exit shortly.", "warning")
    else:
        flash("External search is not running.", "info")
    return redirect(url_for("external_jobs"))


# ---------------------------------------------------------------------------
# Skills Analysis & A/B Testing Lab Routes
# ---------------------------------------------------------------------------

@app.route("/skills")
def skills_dashboard():
    db = get_db()
    keywords = db.get_distinct_keywords()

    days_param = request.args.get("days", "all").strip().lower()
    days_map = {"30d": 30, "90d": 90, "180d": 180, "all": None}
    days_val = days_map.get(days_param, None)

    keyword_filter = request.args.get("keyword", "").strip() or None
    try:
        min_count = max(1, int(request.args.get("min_count", 3)))
    except ValueError:
        min_count = 3

    sort_param = request.args.get("sort", "gap_desc").strip().lower()
    search_query = request.args.get("q", "").strip()

    stats = db.get_skill_stats(days=days_val, search_keyword=keyword_filter, min_frequency=min_count)
    total_jobs = stats["total_jobs"]
    total_applied = stats["total_applied"]
    total_skipped = stats["total_skipped"]
    raw_skills = stats["skills"]

    engine = ABTestEngine(alpha=0.05, target_power=0.80)

    # For Benjamini-Hochberg FDR control, test skills present in screened jobs
    screened_tests = []
    for s in raw_skills:
        s_name = s["skill_name"]
        app_c = s["applied_count"]
        skip_c = s["skipped_count"]
        if (app_c + skip_c > 0) and total_applied > 0 and total_skipped > 0:
            t = engine.two_proportion_z_test(
                skill_name=s_name,
                x1=app_c,
                n1=total_applied,
                x2=skip_c,
                n2=total_skipped,
                label1="Applied",
                label2="Skipped",
            )
            screened_tests.append(t)

    fdr_results = engine.apply_benjamini_hochberg(screened_tests)
    fdr_map = {r.skill_name: r for r in fdr_results}

    enriched_skills = []
    sig_deficits_count = 0
    sig_strengths_count = 0
    parity_count = 0

    for s in raw_skills:
        s_name = s["skill_name"]

        # Text query filtering
        if search_query and search_query.lower() not in s_name.lower():
            continue

        t = fdr_map.get(s_name)
        if not t and (total_applied > 0 and total_skipped > 0):
            t = engine.two_proportion_z_test(
                skill_name=s_name,
                x1=s["applied_count"],
                n1=total_applied,
                x2=s["skipped_count"],
                n2=total_skipped,
                label1="Applied",
                label2="Skipped",
            )

        gap_pct = (s["skipped_pct"] - s["applied_pct"]) if (total_skipped > 0 and total_applied > 0) else 0.0

        is_sig_fdr = t.is_significant_fdr if t else False
        is_sig_raw = t.is_significant_raw if t else False

        if is_sig_fdr:
            if gap_pct > 0:
                sig_deficits_count += 1
                badge_type = "deficit_fdr"
                badge_label = "Significant Deficit (FDR)"
            else:
                sig_strengths_count += 1
                badge_type = "strength_fdr"
                badge_label = "Candidate Advantage (FDR)"
        elif is_sig_raw:
            if gap_pct > 0:
                sig_deficits_count += 1
                badge_type = "deficit_raw"
                badge_label = "Skill Deficit (p < 0.05)"
            else:
                sig_strengths_count += 1
                badge_type = "strength_raw"
                badge_label = "Advantage (p < 0.05)"
        else:
            parity_count += 1
            if t and t.statistical_power < 0.30 and abs(gap_pct) > 1.0:
                badge_type = "underpowered"
                badge_label = "Underpowered"
            else:
                badge_type = "parity"
                badge_label = "Parity"

        enriched_skills.append({
            **s,
            "gap_pct": round(gap_pct, 2),
            "z_stat": round(t.z_stat, 2) if t else 0.0,
            "p_value": t.p_value if t else 1.0,
            "p_adjusted_fdr": t.p_adjusted_fdr if t else 1.0,
            "ci_lower": round(t.ci_lower * 100.0, 2) if t else 0.0,
            "ci_upper": round(t.ci_upper * 100.0, 2) if t else 0.0,
            "cohens_h": round(t.cohens_h, 3) if t else 0.0,
            "power": round((t.statistical_power * 100.0), 1) if t else 0.0,
            "is_significant_fdr": is_sig_fdr,
            "is_significant_raw": is_sig_raw,
            "interpretation": t.interpretation if t else "Parity",
            "badge_type": badge_type,
            "badge_label": badge_label,
        })

    # Sort
    if sort_param == "gap_desc":
        enriched_skills.sort(key=lambda x: (x["gap_pct"], x["all_count"]), reverse=True)
    elif sort_param == "gap_asc":
        enriched_skills.sort(key=lambda x: (x["gap_pct"], -x["all_count"]))
    elif sort_param == "market_desc":
        enriched_skills.sort(key=lambda x: x["all_count"], reverse=True)
    elif sort_param == "applied_desc":
        enriched_skills.sort(key=lambda x: (x["applied_count"], x["all_count"]), reverse=True)
    elif sort_param == "skipped_desc":
        enriched_skills.sort(key=lambda x: (x["skipped_count"], x["all_count"]), reverse=True)
    elif sort_param == "p_value_asc":
        enriched_skills.sort(key=lambda x: (x["p_value"], -abs(x["gap_pct"])))

    # Pagination
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1
    per_page = 50
    total_skills_count = len(enriched_skills)
    total_pages = max(1, (total_skills_count + per_page - 1) // per_page)
    start_idx = (page - 1) * per_page
    skills_page = enriched_skills[start_idx:start_idx + per_page]

    # Prepopulate top skills for dropdowns
    top_lab_skills = [
        s["skill_name"] for s in sorted(raw_skills, key=lambda x: x["all_count"], reverse=True)[:35]
    ]
    if "A/B Testing" not in top_lab_skills:
        top_lab_skills.insert(0, "A/B Testing")

    return render_template(
        "skills.html",
        skills=skills_page,
        total_skills_count=total_skills_count,
        total_jobs=total_jobs,
        total_applied=total_applied,
        total_skipped=total_skipped,
        sig_deficits_count=sig_deficits_count,
        sig_strengths_count=sig_strengths_count,
        parity_count=parity_count,
        keywords=keywords,
        selected_keyword=keyword_filter,
        selected_days=days_param,
        selected_sort=sort_param,
        min_count=min_count,
        search_query=search_query,
        page=page,
        total_pages=total_pages,
        top_lab_skills=top_lab_skills,
    )


@app.route("/api/skills/time-series")
def api_skill_time_series():
    skill_name = request.args.get("skill", "A/B Testing").strip()
    db = get_db()
    timeline = db.get_skill_time_series(skill_name)
    return jsonify({
        "skill": skill_name,
        "timeline": timeline,
    })


@app.route("/api/skills/test")
def api_skill_ab_test():
    skill_name = request.args.get("skill", "A/B Testing").strip()
    db = get_db()
    days_param = request.args.get("days", "all").strip().lower()
    days_map = {"30d": 30, "90d": 90, "180d": 180, "all": None}
    days_val = days_map.get(days_param, None)
    keyword = request.args.get("keyword", "").strip() or None

    stats = db.get_skill_stats(days=days_val, search_keyword=keyword, min_frequency=1)
    tot_app = stats["total_applied"]
    tot_skip = stats["total_skipped"]

    target = None
    for s in stats["skills"]:
        if s["skill_name"].lower() == skill_name.lower():
            target = s
            break

    engine = ABTestEngine(alpha=0.05, target_power=0.80)
    if target and tot_app > 0 and tot_skip > 0:
        x1 = target["applied_count"]
        x2 = target["skipped_count"]
        res = engine.two_proportion_z_test(
            skill_name=target["skill_name"],
            x1=x1,
            n1=tot_app,
            x2=x2,
            n2=tot_skip,
            label1="Applied",
            label2="Skipped",
        )
        data = {
            "skill_name": target["skill_name"],
            "total_market_jobs": target["all_count"],
            "market_pct": round(target["all_pct"], 2),
            "company_count": target["company_count"],
            "n_applied": tot_app,
            "x_applied": x1,
            "p_applied_pct": round(res.p_group1 * 100.0, 2),
            "n_skipped": tot_skip,
            "x_skipped": x2,
            "p_skipped_pct": round(res.p_group2 * 100.0, 2),
            "diff_pct": round(res.diff * 100.0, 2),
            "gap_pct": round((res.p_group2 - res.p_group1) * 100.0, 2),
            "ci_lower_pct": round(res.ci_lower * 100.0, 2),
            "ci_upper_pct": round(res.ci_upper * 100.0, 2),
            "z_stat": round(res.z_stat, 3),
            "p_value": res.p_value,
            "cohens_h": round(res.cohens_h, 4),
            "power": round(res.statistical_power * 100.0, 1),
            "mde_pct": round(res.mde_abs * 100.0, 2),
            "is_significant": res.is_significant_raw,
            "interpretation": res.interpretation,
            "contingency": {
                "applied_with": x1,
                "applied_without": tot_app - x1,
                "skipped_with": x2,
                "skipped_without": tot_skip - x2,
                "total_screened": tot_app + tot_skip,
            },
        }
    else:
        data = {
            "skill_name": skill_name,
            "total_market_jobs": 0,
            "market_pct": 0.0,
            "company_count": 0,
            "n_applied": tot_app,
            "x_applied": 0,
            "p_applied_pct": 0.0,
            "n_skipped": tot_skip,
            "x_skipped": 0,
            "p_skipped_pct": 0.0,
            "diff_pct": 0.0,
            "gap_pct": 0.0,
            "ci_lower_pct": 0.0,
            "ci_upper_pct": 0.0,
            "z_stat": 0.0,
            "p_value": 1.0,
            "cohens_h": 0.0,
            "power": 0.0,
            "mde_pct": 0.0,
            "is_significant": False,
            "interpretation": "Insufficient data in selected segment",
            "contingency": {
                "applied_with": 0,
                "applied_without": tot_app,
                "skipped_with": 0,
                "skipped_without": tot_skip,
                "total_screened": tot_app + tot_skip,
            },
        }
    return jsonify(data)


@app.route("/api/skills/jobs")
def api_skill_jobs():
    skill_name = request.args.get("skill", "").strip()
    status = request.args.get("status", "").strip() or None
    try:
        limit = min(100, max(1, int(request.args.get("limit", 30))))
    except ValueError:
        limit = 30
    db = get_db()
    jobs = db.get_jobs_for_skill(skill_name=skill_name, status=status, limit=limit)
    return jsonify({
        "skill": skill_name,
        "status": status,
        "jobs": jobs,
    })



