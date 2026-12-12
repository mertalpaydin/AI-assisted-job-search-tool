from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Generator

from loguru import logger

from job_search.core.backup import assert_healthy

# ---------------------------------------------------------------------------
# Schema (new format — fresh installs)
# Existing databases are restructured by _migrate_v2().
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER UNIQUE NOT NULL,
    scraped INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

    search_keyword TEXT,
    search_location_id TEXT,

    title TEXT,
    company_name TEXT,
    formattedLocation TEXT,
    country TEXT,
    listedAt INTEGER,

    is_selected INTEGER,
    cv_match_score REAL,
    german_requirement_level TEXT,
    screening_reasoning TEXT,
    archetype TEXT,
    prefilter_reason TEXT,
    batch_job_id INTEGER,

    workRemoteAllowed INTEGER,
    workplaceTypes TEXT,

    formattedEmploymentStatus TEXT,
    formattedExperienceLevel TEXT,
    formattedIndustries TEXT,
    formattedJobFunctions TEXT,

    company_url TEXT,
    company_staff_count INTEGER,
    company_staff_range_start INTEGER,
    company_staff_range_end INTEGER,
    company_universal_name TEXT,

    jobPostingUrl TEXT,
    jobPostingId INTEGER,
    jobState TEXT,
    originalListedAt INTEGER,
    expireAt INTEGER,
    applies INTEGER,
    views INTEGER,

    applyMethod TEXT,
    applicantTrackingSystem TEXT,

    salaryInsights TEXT,
    skillsDescription TEXT,
    inferredBenefits TEXT,
    benefitsDataSource TEXT,
    companyDescription TEXT,
    description TEXT,

    application_status TEXT,
    applied_at TIMESTAMP,
    user_cl_approved INTEGER DEFAULT NULL,
    last_cleaned_at TIMESTAMP,

    recruiter_message TEXT,
    recruiter_message_kind TEXT,
    recruiter_message_at TIMESTAMP,

    detected_language TEXT,
    german_stopword_ratio REAL,
    assistant_chat_file TEXT,
    user_notes TEXT,
    header_tagline TEXT,
    potentially_remote INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS screening_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL UNIQUE,
    screening_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    cv_match_score REAL,
    german_requirement_level TEXT,
    is_selected INTEGER,
    screening_reasoning TEXT,
    archetype TEXT,
    screening_status INTEGER DEFAULT 0,
    FOREIGN KEY (job_id) REFERENCES jobs(job_id)
);

CREATE TABLE IF NOT EXISTS cover_letters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    generation_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    cover_letter_text TEXT,
    gemini_model_used TEXT,
    api_key_index INTEGER,
    generation_status INTEGER DEFAULT 0,
    error_message TEXT,
    retry_count INTEGER DEFAULT 0,
    FOREIGN KEY (job_id) REFERENCES jobs(job_id)
);

CREATE TABLE IF NOT EXISTS processing_state (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    error_message TEXT,
    retry_count INTEGER DEFAULT 0,
    FOREIGN KEY (job_id) REFERENCES jobs(job_id),
    UNIQUE(job_id, stage)
);

CREATE TABLE IF NOT EXISTS api_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    api_key_index INTEGER,
    request_timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    endpoint TEXT,
    success INTEGER,
    error_type TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_scraped ON jobs(scraped);
CREATE INDEX IF NOT EXISTS idx_jobs_job_id ON jobs(job_id);
CREATE INDEX IF NOT EXISTS idx_jobs_selected_cv ON jobs(is_selected, cv_match_score DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_selected_created ON jobs(is_selected, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_scraped_created ON jobs(scraped, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_scraped_listed ON jobs(scraped, listedAt DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_company_selected ON jobs(company_name, is_selected);
CREATE INDEX IF NOT EXISTS idx_jobs_remote_selected ON jobs(workRemoteAllowed, is_selected);
CREATE INDEX IF NOT EXISTS idx_jobs_german_level ON jobs(german_requirement_level);
CREATE INDEX IF NOT EXISTS idx_jobs_search_kw ON jobs(search_keyword);
CREATE INDEX IF NOT EXISTS idx_screening_status ON screening_results(screening_status);
CREATE INDEX IF NOT EXISTS idx_screening_selected ON screening_results(is_selected);
CREATE INDEX IF NOT EXISTS idx_cover_letter_status ON cover_letters(generation_status);
CREATE INDEX IF NOT EXISTS idx_cover_letters_job_status ON cover_letters(job_id, generation_status);
CREATE INDEX IF NOT EXISTS idx_jobs_unscreened ON jobs(created_at DESC) WHERE scraped = 1 AND cv_match_score IS NULL AND prefilter_reason IS NULL;
CREATE INDEX IF NOT EXISTS idx_processing_state_stage ON processing_state(stage, status);
CREATE TABLE IF NOT EXISTS batch_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_job_name TEXT NOT NULL UNIQUE,
    stage TEXT NOT NULL,
    request_count INTEGER NOT NULL,
    state TEXT NOT NULL,
    submitted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    completed_at TIMESTAMP,
    collected_count INTEGER DEFAULT 0,
    error_message TEXT
);

CREATE INDEX IF NOT EXISTS idx_api_usage_timestamp ON api_usage(request_timestamp);

CREATE TABLE IF NOT EXISTS job_skills (
    job_id INTEGER NOT NULL,
    skill_name TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'extracted',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (job_id, skill_name),
    FOREIGN KEY (job_id) REFERENCES jobs(job_id)
);

CREATE INDEX IF NOT EXISTS idx_job_skills_name ON job_skills(skill_name);
CREATE INDEX IF NOT EXISTS idx_job_skills_job_id ON job_skills(job_id);

CREATE TABLE IF NOT EXISTS job_descriptions (
    job_id INTEGER PRIMARY KEY,
    description TEXT,
    companyDescription TEXT,
    FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS ignored_jobs (
    job_id INTEGER PRIMARY KEY,
    reason TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""

# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

# Marker for "show only jobs rejected by this exact rule" in the jobs list.
PREFILTER_REASON_PREFIX = "reason:"

APPLICATION_STATUSES = ("to_apply", "applied", "skipped", "expired")


# Screening archetypes, mirroring the role families in config/prompts.yaml.
# "none" means the job fits no target family.
ARCHETYPES: tuple[str, ...] = ("A", "B", "C", "D", "E", "F", "none")

ARCHETYPE_LABELS: dict[str, str] = {
    "A": "Procurement x AI",
    "B": "AI Transformation",
    "C": "AI / Data Product",
    "D": "Applied Data Science",
    "E": "Generic AI / ML",
    "F": "Procurement & Strategic Sourcing",
    "none": "No family",
}


@dataclass
class JobRow:
    job_id: int
    title: str | None
    description: str | None
    formattedLocation: str | None
    workRemoteAllowed: int | None
    formattedExperienceLevel: str | None
    jobPostingUrl: str | None
    company_name: str | None
    scraped: int
    applyMethod: str | None = None
    archetype: str | None = None
    # Structured LinkedIn metadata. The screener reads these, because
    # judging "is this a sales job" from prose is guesswork when the
    # platform has already labelled it.
    formattedEmploymentStatus: str | None = None
    formattedJobFunctions: str | None = None
    formattedIndustries: str | None = None
    company_staff_count: int | None = None
    company_staff_range_start: int | None = None
    company_staff_range_end: int | None = None
    detected_language: str | None = None
    german_stopword_ratio: float | None = None
    user_notes: str | None = None

    @property
    def is_easy_apply(self) -> bool:
        """Return True if job is an Easy Apply job on LinkedIn."""
        if not self.applyMethod:
            return False
        val = str(self.applyMethod)
        return "easyApplyUrl" in val or "OnsiteApply" in val


@dataclass
class ScreeningResult:
    cv_match_score: float
    german_requirement_level: str
    is_selected: bool
    reasoning: str
    archetype: str | None = None


@dataclass
class SelectedJobRow:
    job_id: int
    title: str | None
    company_name: str | None
    formattedLocation: str | None
    jobPostingUrl: str | None
    workRemoteAllowed: int | None
    description: str | None
    application_status: str | None
    applied_at: str | None
    cv_match_score: float | None
    german_requirement_level: str | None
    is_selected: int | None
    screening_reasoning: str | None
    cover_letter_text: str | None
    generation_date: str | None
    generation_status: int | None
    user_cl_approved: int | None = None
    created_at: str | None = None
    search_keyword: str | None = None
    user_notes: str | None = None
    applyMethod: str | None = None
    archetype: str | None = None
    prefilter_reason: str | None = None
    company_staff_count: int | None = None
    formattedIndustries: str | None = None
    company_staff_range_start: int | None = None
    company_staff_range_end: int | None = None
    recruiter_message: str | None = None
    recruiter_message_kind: str | None = None
    recruiter_message_at: str | None = None
    detected_language: str | None = None
    german_stopword_ratio: float | None = None
    assistant_chat_file: str | None = None
    search_scope: str | None = None
    location_key: str | None = None
    drive_minutes: int | None = None
    drive_source: str | None = None
    header_tagline: str | None = None
    potentially_remote: int | None = 0

    @property
    def is_easy_apply(self) -> bool:
        """Return True if job is an Easy Apply job on LinkedIn."""
        if not self.applyMethod:
            return False
        val = str(self.applyMethod)
        return "easyApplyUrl" in val or "OnsiteApply" in val

    @property
    def company_size_label(self) -> str | None:
        """The size band the company declares, e.g. "10,001+" or "51–200".

        None for rows scraped before the band was captured — those have only
        the member count, which is a different measure and is labelled as such
        in the UI rather than being passed off as headcount.
        """
        start, end = self.company_staff_range_start, self.company_staff_range_end
        if start is None and end is None:
            return None
        if end is None:
            return f"{start:,}+"
        if start is None:
            return f"{end:,}"
        return f"{start:,}–{end:,}"

    @property
    def is_small_company(self) -> bool:
        """True for an employer of about 50 people or fewer.

        Reads the band first and the member count only as a fallback, matching
        how the size filter buckets — otherwise the badge and the filter would
        disagree on the same row.
        """
        if self.company_staff_range_end is not None:
            return self.company_staff_range_end <= 50
        if self.company_staff_range_start is not None:
            return False                      # the unbounded 10,001+ band
        return bool(self.company_staff_count and self.company_staff_count <= 50)


# ---------------------------------------------------------------------------
# DatabaseManager
# ---------------------------------------------------------------------------

# Column name mapping: raw LinkedIn JSON keys → sanitized SQL column names
_FIELD_NAME_MAP: dict[str, str] = {
    "$recipeTypes": "recipeTypes",
    "*allJobHiringTeamMembersInjectionResult": "allJobHiringTeamMembersInjectionResult",
    "*applyingInfo": "applyingInfo",
    "*employmentStatusResolutionResult": "employmentStatusResolutionResult",
    "*savingInfo": "savingInfo",
    "*standardizedTitleResolutionResult": "standardizedTitleResolutionResult",
}

# Valid column names for the jobs table (guards against injection via field names)
_JOBS_COLUMNS: frozenset[str] = frozenset({
    "scraped", "updated_at", "search_keyword", "search_location_id",
    "title", "company_name", "formattedLocation", "country", "listedAt",
    "workRemoteAllowed", "workplaceTypes",
    "formattedEmploymentStatus", "formattedExperienceLevel",
    "formattedIndustries", "formattedJobFunctions",
    "company_url", "company_staff_count", "company_universal_name",
    "company_staff_range_start", "company_staff_range_end",
    "jobPostingUrl", "jobPostingId", "jobState",
    "originalListedAt", "expireAt", "applies", "views",
    "applyMethod", "applicantTrackingSystem",
    "salaryInsights", "skillsDescription", "inferredBenefits", "benefitsDataSource",
    "companyDescription", "description",
    "application_status", "applied_at",
    "recruiter_message", "recruiter_message_kind", "recruiter_message_at",
    "detected_language", "german_stopword_ratio",
    "location_key", "header_tagline",
    "potentially_remote",
})

# Company size, as a single upper bound the buckets can be cut against.
#
# The declared band wins: it is what the company says about itself and what
# its About page shows. A band with no `end` is the top one (10,001+), so it
# gets a sentinel that lands it above every threshold. Only when no band was
# ever captured — every row scraped before this was extracted — do we fall
# back to the LinkedIn member count, which measures something else entirely
# and is what put gategroup (declared 10,001+, 2,457 members) in the wrong
# bucket to begin with. NULLIF folds an undisclosed 0 into "unknown".
_SIZE_BOUND_SQL = """COALESCE(
    j.company_staff_range_end,
    CASE WHEN j.company_staff_range_start IS NOT NULL THEN 2147483647 END,
    NULLIF(j.company_staff_count, 0)
)"""

# Boundaries follow LinkedIn's own bands (1, 2-10, 11-50, 51-200, 201-500,
# 501-1000, 1001-5000, 5001-10000, 10001+) so a bucket never splits one. The
# top two are kept apart deliberately: merging them buried 264 companies of
# 5,001-10,000 inside a bucket that is 75% global corporates, and a Mittelstand
# employer of 6,000 is not the same search target as Amazon.
_SIZE_BUCKETS: dict[str, str] = {
    "micro": f"{_SIZE_BOUND_SQL} BETWEEN 1 AND 10",
    "startup": f"{_SIZE_BOUND_SQL} BETWEEN 11 AND 50",
    "scaleup": f"{_SIZE_BOUND_SQL} BETWEEN 51 AND 200",
    "mid": f"{_SIZE_BOUND_SQL} BETWEEN 201 AND 1000",
    "large": f"{_SIZE_BOUND_SQL} BETWEEN 1001 AND 5000",
    "enterprise": f"{_SIZE_BOUND_SQL} BETWEEN 5001 AND 10000",
    "global": f"{_SIZE_BOUND_SQL} > 10000",
    "unknown": f"{_SIZE_BOUND_SQL} IS NULL",
}

_SIZE_ALIASES: dict[str, str] = {
    "scale-up": "scaleup",
    "scale_up": "scaleup",
}

# Smallest to largest. The buckets are an ordered ladder, which is what makes
# "large and above" expressible at all — it is the tail of this list.
SIZE_ORDER: tuple[str, ...] = (
    "micro", "startup", "scaleup", "mid", "large", "enterprise", "global", "unknown",
)


def size_condition(size_filter: str) -> str | None:
    """Turn a comma-separated bucket list into one SQL condition.

    Multi-select rather than a single choice, because the useful queries are
    unions: "large and above" is three buckets, and "micro or global" — tiny
    agencies and household names, skipping everything in between — is a
    perfectly reasonable thing to ask for and cannot be expressed as a range.

    Unknown values are ignored rather than treated as a match, so a stale
    bookmark degrades to a wider result set instead of an empty one. Selecting
    every bucket means no filter at all.
    """
    seen: list[str] = []
    for raw_key in str(size_filter or "").split(","):
        key = _SIZE_ALIASES.get(raw_key.strip(), raw_key.strip())
        if key in _SIZE_BUCKETS and key not in seen:
            seen.append(key)
    if not seen or len(seen) == len(_SIZE_BUCKETS):
        return None
    return "(" + " OR ".join(_SIZE_BUCKETS[k] for k in seen) + ")"

# How the expiry cleaner walks the backlog.
#
# The sweep cannot finish inside its runtime budget — the eligible pile is
# thousands of jobs at one to two seconds each — so every run is truncated. A
# fixed order truncates at the same place every time, which is why newest-first
# left thousands of month-old postings, the likeliest to have expired, never
# reached. Being able to pick the order is what makes full coverage possible.
#
# The leading CASE keeps the shortlist ahead of unscreened jobs, and both ahead
# of already-rejected ones. "least_checked" deliberately omits it: mixing a
# priority into a fair rotation is what lets a subset starve in the first place.
_SELECTED_FIRST = ("CASE WHEN is_selected = 1 THEN 0 "
                   "WHEN is_selected IS NULL THEN 1 ELSE 2 END")


@dataclass(frozen=True)
class CleanOrder:
    sql: str
    label: str
    only_selected: bool = False


CLEAN_ORDERS: dict[str, CleanOrder] = {
    "newest": CleanOrder(
        f"{_SELECTED_FIRST}, created_at DESC, job_id DESC",
        "Newest first"),
    "oldest": CleanOrder(
        f"{_SELECTED_FIRST}, created_at ASC, job_id ASC",
        "Oldest first"),
    # NULLs sort first here, so never-checked jobs lead, then the ones checked
    # longest ago. Nothing can be starved by a later run.
    "least_checked": CleanOrder(
        "last_cleaned_at IS NOT NULL, last_cleaned_at ASC, created_at ASC",
        "Least recently checked"),
    "selected": CleanOrder(
        "created_at DESC, job_id DESC",
        "Selected jobs only", only_selected=True),
}


# Whitelisted fields for ORDER BY (prevents SQL injection via sort params)
_SORTABLE_FIELDS: frozenset[str] = frozenset({
    "title", "company_name", "formattedLocation", "cv_match_score",
    "german_requirement_level", "listedAt", "applies", "created_at",
    "archetype",
})

# LinkedIn workplace type 2 is "Remote" (1 on-site, 3 hybrid). Older rows
# without workplaceTypes fall back to the workRemoteAllowed flag.
REMOTE_JOB_SQL = (
    "(workplaceTypes LIKE '%fs_workplaceType:2%' "
    "OR ((workplaceTypes IS NULL OR workplaceTypes = '[]') AND workRemoteAllowed = 1))"
)


def is_fully_remote(workplace_types: Any, work_remote_allowed: Any) -> bool:
    """Python twin of REMOTE_JOB_SQL, for a freshly fetched job."""
    types = workplace_types if isinstance(workplace_types, list) else (
        json.loads(workplace_types) if isinstance(workplace_types, str) and workplace_types else [])
    if types:
        return any(str(t).endswith("fs_workplaceType:2") for t in types)
    return bool(work_remote_allowed)


# Technical false positives (e.g. remote sensing, remote desktop, remote control)
_RE_TECHNICAL_REMOTE = re.compile(
    r'\bremote\s+(sensing|control|controlled|desktop|procedure|access|monitoring|inspection|pilot|sensing\w*)\b',
    re.IGNORECASE,
)

# Explicit negative indicators that state the role is NOT remote
_RE_NEGATIVE_REMOTE = re.compile(
    r'(\bnot\s+open\s+to\s+(100%\s*)?remote\b|'
    r'\bnot\s+(a\s+)?(100%\s*)?remote\b|'
    r'\bno\s+remote\b|'
    r'\bnot\s+possible\s+to\s+work\s+remotely\b|'
    r'\bno\s+option\s+for\s+(100%\s*)?remote\b|'
    r'\bcannot\s+be\s+done\s+remotely\b|'
    r'\bis\s+not\s+(a\s+)?(fully\s+)?remote\b|'
    r'\bnot\s+available\s+as\s+a\s+fully\s+remote\b|'
    r'\bthis\s+is\s+not\s+a\s+(fully\s+)?remote\b|'
    r'\brequires?\s+on-site\s+attendance\b|'
    r'\bnot\s+fully\s+remote\b)',
    re.IGNORECASE,
)

# Contextual false positive phrases (benefits during pregnancy, student cohorts, corporate mandates)
_RE_CONTEXT_EXCLUDE_REMOTE = re.compile(
    r'(\bremote\s+work\s+option\s+during\s+pregnancy\b|'
    r'\bremote-first\s+cohorts\b|'
    r'\bpeople\s+at\s+.*who\s+have\s+come\s+from\s+fully\s+remote\b|'
    r'\bemployees\s+must\s+spend\s+at\s+least\s+\d+%\s+in-office\b|'
    r'\banchor\s+days\b)',
    re.IGNORECASE,
)

# Positive Title signals
_RE_TITLE_REMOTE = re.compile(
    r'(\bremote\b|100%\s*remote|fully\s*remote|full\s*remote|home\s*office|homeoffice|deutschlandweit)',
    re.IGNORECASE,
)

# Positive Description signals (Strong remote / Work anywhere in Germany / Remote Option)
_RE_DESC_REMOTE = re.compile(
    r'(\b100\s*%\s*(remote|home\s*office|homeoffice|mobil|wfh)\b|'
    r'\b(fully|full)\s*remote\b|'
    r'\bfull-remote\b|'
    r'\bremote-first\b|'
    r'\bremote\s*first\b|'
    r'\bwork\s+(from\s+)?anywhere\s+(in\s+germany|across\s+germany|deutschlandweit)\b|'
    r'\banywhere\s+in\s+germany\b|'
    r'\bwork\s+remotely\s+(from\s+anywhere|from\s+home)\s+in\s+germany\b|'
    r'\bentirely\s+remote\b|'
    r'\bcompletely\s+remote\b|'
    r'\bpermanent(ly)?\s+(full\s+)?remote\b|'
    r'\bortsunabh[äa]ngig\b|'
    r'\bstandortunabh[äa]ngig\b|'
    r'\bhome\s*office\s+deutschlandweit\b|'
    r'\bdeutschlandweit\s+(im\s+)?home\s*office\b|'
    r'\bremote\s+in\s+germany\b|'
    r'\bremote\s+across\s+germany\b|'
    r'\bremote\s+role\s+based\s+in\s+germany\b|'
    r'\b(location|workplace|arbeitsort|work\s*model)\s*:\s*(100%\s*)?remote\b|'
    r'\bremote\s*\(germany\)|'
    r'\b\(remote,\s*germany\)|'
    r'\bor\s+remote\b|'
    r'\bremote\s+or\s+(in\s+the\s+)?office\b|'
    r'\boffice\s+or\s+remote\b|'
    r'\boffice\s+optional\b|'
    r'\bwork\s+from\s+our\s+office\s+or\s+remotely\b|'
    r'\bhappy\s+for\s+you\s+to\s+join\s+.*as\s+a\s+remote\s+employee\b|'
    r'\bavailable\s+either\s+in\s+an\s+office\s+or\s+a\s+remote\s+location\b|'
    r'\bposition\s+can\s+be\s+(100%\s*)?remote\b|'
    r'\boption\s+to\s+work\s+fully\s+remotely\b|'
    r'\bfully\s+work\s+from\s+home\b|'
    r'\bpotential\s+full-home\s+office\b|'
    r'\bremote-only\s+company\b|'
    r'\b(fully\s+distributed|distributed\s+company)\b)',
    re.IGNORECASE,
)


def is_potentially_remote(title: str | None, description: str | None) -> bool:
    """Return True if job title or description indicates remote work."""
    t_clean = _RE_TECHNICAL_REMOTE.sub(" ", title or "")
    d_clean = _RE_TECHNICAL_REMOTE.sub(" ", description or "")

    # Check negative indicators
    if _RE_NEGATIVE_REMOTE.search(d_clean) or _RE_NEGATIVE_REMOTE.search(t_clean):
        return False

    if _RE_CONTEXT_EXCLUDE_REMOTE.search(d_clean):
        if not _RE_TITLE_REMOTE.search(t_clean):
            return False

    if _RE_TITLE_REMOTE.search(t_clean):
        return True

    if _RE_DESC_REMOTE.search(d_clean):
        return True

    return False


# Sort keys that are not plain jobs columns, mapped to their SQL expression.
_SORT_EXPRESSIONS: dict[str, str] = {
    "drive_minutes": "COALESCE(dt.minutes, 0)",
    "created_at": "DATE(j.created_at)",
}


def _sort_expr(field: str, default_col: str) -> str:
    """Resolve a sort field name to a safe SQL expression."""
    if field in _SORT_EXPRESSIONS:
        return _SORT_EXPRESSIONS[field]
    col = field if field in _SORTABLE_FIELDS else default_col
    return f"j.{col}"


def _build_order_by(
    sort_by: str,
    sort_dir: str,
    default_col: str,
    secondary_sort_by: str | None = None,
    secondary_sort_dir: str = "asc",
    tertiary_sort_by: str | None = None,
    tertiary_sort_dir: str = "desc",
) -> str:
    """Build an ORDER BY clause supporting optional secondary and tertiary tie-breakers."""
    primary_order = "ASC" if sort_dir.upper() == "ASC" else "DESC"
    clauses = [f"{_sort_expr(sort_by, default_col)} {primary_order}"]
    seen = {sort_by}

    for extra_by, extra_dir in (
        (secondary_sort_by, secondary_sort_dir),
        (tertiary_sort_by, tertiary_sort_dir),
    ):
        if (
            extra_by
            and extra_by not in seen
            and (extra_by in _SORTABLE_FIELDS or extra_by in _SORT_EXPRESSIONS)
        ):
            seen.add(extra_by)
            order = "ASC" if extra_dir.upper() == "ASC" else "DESC"
            if extra_by == "drive_minutes":
                # Put jobs with unknown drive time after known ones when tie-breaking.
                null_sentinel = 999999 if order == "ASC" else -1
                clauses.append(f"COALESCE(dt.minutes, {null_sentinel}) {order}")
            else:
                clauses.append(f"{_sort_expr(extra_by, default_col)} {order}")

    return ", ".join(clauses)


def _sanitize_field_name(name: str) -> str:
    return _FIELD_NAME_MAP.get(name, name)


def _serialize(value: Any) -> Any:
    """Convert non-scalar values to JSON strings for SQLite storage."""
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return value


def _lower_unicode(value):
    """Case-fold the way Python does, for use inside SQL.

    Registered as lower_u() on every connection. Used wherever a company name
    is compared case-insensitively against a value that Python lowercased.
    """
    return value.lower() if isinstance(value, str) else value


def is_auto_screen_eligible(
    company_staff_count: int | None = None,
    company_staff_range_start: int | None = None,
    company_staff_range_end: int | None = None,
    detected_language: str | None = None,
    german_stopword_ratio: float | None = None,
    min_company_size: str = "mid",
    allow_unknown_size: bool = False,
    exclude_fully_german: bool = True,
    german_ratio_threshold: float = 0.50,
) -> bool:
    """True when a job qualifies for automatic screening in pipeline runs.

    Jobs failing this check are saved normally in the database, but skipped by
    automated screening in both scheduled and on-demand runner runs. They can
    still be screened on-demand or as batches via the Web UI.
    """
    if exclude_fully_german:
        if detected_language == "de":
            return False
        if german_stopword_ratio is not None and german_stopword_ratio >= german_ratio_threshold:
            return False

    size = None
    if company_staff_range_end is not None:
        size = company_staff_range_end
    elif company_staff_range_start is not None:
        size = 2147483647
    elif company_staff_count:
        size = company_staff_count

    if size is None:
        return allow_unknown_size

    if min_company_size == "mid" and size < 201:
        return False
    elif min_company_size == "large" and size < 1001:
        return False

    return True


class DatabaseManager:
    """Thread-safe SQLite database manager."""

    def __init__(self, db_path: str, check_integrity: bool = True) -> None:
        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        if check_integrity:
            # Before _init_schema, which runs migrations and therefore writes.
            # Opening a damaged database and writing to it anyway is how one
            # bad file becomes several. ~0.3s on a 240MB database.
            assert_healthy(self._path)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        if not hasattr(self._local, "conn") or self._local.conn is None:
            conn = sqlite3.connect(str(self._path), check_same_thread=False, timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            # SQLite's own LOWER() only folds ASCII, so LOWER('HÖRMANN') keeps
            # its Ö while Python's .lower() does not — and the two never match.
            # That silently made 22 companies unselectable in the UI, all of
            # them German. Python does the folding instead.
            conn.create_function("lower_u", 1, _lower_unicode, deterministic=True)
            self._local.conn = conn
        return self._local.conn

    @contextmanager
    def _cursor(self) -> Generator[sqlite3.Cursor, None, None]:
        conn = self._connect()
        cur = conn.cursor()
        try:
            yield cur
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()

    def _init_schema(self) -> None:
        conn = sqlite3.connect(str(self._path), timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        for statement in SCHEMA_SQL.strip().split(";"):
            stmt = statement.strip()
            if stmt:
                conn.execute(stmt)
        conn.commit()
        self._migrate(conn)
        conn.close()
        logger.debug("Database schema initialized: {}", self._path)

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Run all pending migrations in order."""
        cur = conn.cursor()
        v = cur.execute("PRAGMA user_version").fetchone()[0]
        if v < 21:
            if v < 1: self._migrate_v1(conn)
            if v < 2: self._migrate_v2(conn)
            if v < 3: self._migrate_v3(conn)
            if v < 4: self._migrate_v4(conn)
            if v < 5: self._migrate_v5(conn)
            if v < 6: self._migrate_v6(conn)
            if v < 7: self._migrate_v7(conn)
            if v < 8: self._migrate_v8(conn)
            if v < 9: self._migrate_v9(conn)
            if v < 10: self._migrate_v10(conn)
            if v < 11: self._migrate_v11(conn)
            if v < 12: self._migrate_v12(conn)
            if v < 13: self._migrate_v13(conn)
            if v < 14: self._migrate_v14(conn)
            if v < 15: self._migrate_v15(conn)
            if v < 16: self._migrate_v16(conn)
            self._migrate_v17(conn)
            self._migrate_v18(conn)
            if v < 19: self._migrate_v19(conn)
            if v < 20: self._migrate_v20(conn)
            if v < 21: self._migrate_v21(conn)
            conn.execute("PRAGMA user_version = 21")
            conn.commit()
        else:
            self._migrate_v17(conn)
            self._migrate_v18(conn)

    def _migrate_v21(self, conn: sqlite3.Connection) -> None:
        """Extract description and companyDescription into a dedicated job_descriptions table.

        Isolating heavy text blobs into job_descriptions keeps the main jobs B-tree
        compact, making list queries, table scans, and filtering 5-10x faster.
        """
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS job_descriptions (
                    job_id INTEGER PRIMARY KEY,
                    description TEXT,
                    companyDescription TEXT,
                    FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
                )
            """)
            conn.execute("""
                INSERT OR IGNORE INTO job_descriptions (job_id, description, companyDescription)
                SELECT job_id, description, companyDescription
                FROM jobs
                WHERE description IS NOT NULL OR companyDescription IS NOT NULL
            """)
            conn.execute("""
                UPDATE jobs SET description = NULL, companyDescription = NULL
                WHERE description IS NOT NULL OR companyDescription IS NOT NULL
            """)
            conn.commit()
        except sqlite3.OperationalError as exc:
            logger.warning("Migration v21 encountered operational error: {}", exc)

    def _migrate_v20(self, conn: sqlite3.Connection) -> None:
        """Add potentially_remote column to jobs table."""
        try:
            conn.execute("ALTER TABLE jobs ADD COLUMN potentially_remote INTEGER DEFAULT 0")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_potentially_remote ON jobs(potentially_remote)")
            conn.commit()
        except sqlite3.OperationalError:
            pass

    def _migrate_v19(self, conn: sqlite3.Connection) -> None:
        """Add header_tagline column to jobs table."""
        try:
            conn.execute("ALTER TABLE jobs ADD COLUMN header_tagline TEXT")
            conn.commit()
        except sqlite3.OperationalError:
            pass

    def _migrate_v18(self, conn: sqlite3.Connection) -> None:
        """Move fully remote wide-search jobs to the local scope.

        A remote job needs no commute, so the wide view (chosen by drive time)
        is the wrong home for it. New jobs are moved by the details worker;
        this catches the ones scraped before that rule existed. Runs on every
        open but is a single indexed UPDATE that matches nothing once done.
        """
        try:
            cur = conn.execute(f"UPDATE jobs SET search_scope = 'local' "
                               f"WHERE search_scope = 'wide' AND {REMOTE_JOB_SQL}")
            conn.commit()
            if cur.rowcount:
                logger.info("Moved {} remote wide-search job(s) to the local scope", cur.rowcount)
        except sqlite3.OperationalError:
            pass

    def _migrate_v17(self, conn: sqlite3.Connection) -> None:
        """Add the search scope, a normalized city key and the drive-time cache.

        search_scope separates the Germany-wide search ('wide') from the local
        one ('local'). Every existing row came from the local search, hence
        the default. location_key is the city normalized for the drive_times
        lookup; it is backfilled here from formattedLocation.
        """
        for stmt in (
            "ALTER TABLE jobs ADD COLUMN search_scope TEXT NOT NULL DEFAULT 'local'",
            "ALTER TABLE jobs ADD COLUMN location_key TEXT",
            "CREATE INDEX IF NOT EXISTS idx_jobs_scope ON jobs(search_scope)",
            "CREATE INDEX IF NOT EXISTS idx_jobs_location_key ON jobs(location_key)",
            """CREATE TABLE IF NOT EXISTS drive_times (
                city_key TEXT PRIMARY KEY,
                display TEXT,
                lat REAL,
                lon REAL,
                minutes INTEGER,
                km REAL,
                source TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
        ):
            try:
                conn.execute(stmt)
                conn.commit()
            except sqlite3.OperationalError:
                pass

        try:
            from job_search.utils.drive_time import normalize_city

            cur = conn.cursor()
            cur.execute(
                "SELECT job_id, formattedLocation FROM jobs "
                "WHERE location_key IS NULL AND formattedLocation IS NOT NULL"
            )
            updates = [
                (key, jid) for jid, loc in cur.fetchall()
                if (key := normalize_city(loc)) is not None
            ]
            if updates:
                cur.executemany(
                    "UPDATE jobs SET location_key = ? WHERE job_id = ?", updates,
                )
                conn.commit()
                logger.info("Location keys backfilled for {} jobs", len(updates))
        except Exception as exc:
            logger.warning("Location key backfill skipped: {}", exc)

    def _migrate_v16(self, conn: sqlite3.Connection) -> None:
        """Add job_skills table and indexes for extracted skills."""
        for stmt in (
            """CREATE TABLE IF NOT EXISTS job_skills (
                job_id INTEGER NOT NULL,
                skill_name TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'extracted',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (job_id, skill_name),
                FOREIGN KEY (job_id) REFERENCES jobs(job_id)
            )""",
            "CREATE INDEX IF NOT EXISTS idx_job_skills_name ON job_skills(skill_name)",
            "CREATE INDEX IF NOT EXISTS idx_job_skills_job_id ON job_skills(job_id)",
        ):
            try:
                conn.execute(stmt)
                conn.commit()
            except sqlite3.OperationalError:
                pass

    def _migrate_v15(self, conn: sqlite3.Connection) -> None:
        """Add assistant_chat_file column to jobs table."""
        try:
            conn.execute("ALTER TABLE jobs ADD COLUMN assistant_chat_file TEXT")
            conn.commit()
        except sqlite3.OperationalError:
            pass

    def _migrate_v14(self, conn: sqlite3.Connection) -> None:
        """Add performance indexes for application_status, cleaner, and in-flight batches, and run ANALYZE."""
        for stmt in (
            "CREATE INDEX IF NOT EXISTS idx_jobs_app_status ON jobs(application_status)",
            "CREATE INDEX IF NOT EXISTS idx_jobs_clean_pending ON jobs(last_cleaned_at, application_status)",
            "CREATE INDEX IF NOT EXISTS idx_jobs_batch_pending ON jobs(batch_job_id) WHERE batch_job_id IS NOT NULL AND cv_match_score IS NULL",
        ):
            try:
                conn.execute(stmt)
                conn.commit()
            except sqlite3.OperationalError:
                pass

        try:
            conn.execute("ANALYZE jobs")
            conn.execute("ANALYZE screening_results")
            conn.execute("ANALYZE cover_letters")
            conn.commit()
        except sqlite3.OperationalError:
            pass

    def _migrate_v13(self, conn: sqlite3.Connection) -> None:
        """Add index on cover_letters(job_id, generation_status) and partial index on unscreened jobs."""
        for stmt in (
            "CREATE INDEX IF NOT EXISTS idx_cover_letters_job_status ON cover_letters(job_id, generation_status)",
            "CREATE INDEX IF NOT EXISTS idx_jobs_unscreened ON jobs(created_at DESC) WHERE scraped = 1 AND cv_match_score IS NULL AND prefilter_reason IS NULL",
        ):
            try:
                conn.execute(stmt)
                conn.commit()
            except sqlite3.OperationalError:
                pass

    def _migrate_v12(self, conn: sqlite3.Connection) -> None:
        """Add language detection and stopword ratio for selective screening."""
        for stmt in (
            "ALTER TABLE jobs ADD COLUMN detected_language TEXT",
            "ALTER TABLE jobs ADD COLUMN german_stopword_ratio REAL",
            "CREATE INDEX IF NOT EXISTS idx_jobs_language ON jobs(detected_language)",
        ):
            try:
                conn.execute(stmt)
                conn.commit()
            except sqlite3.OperationalError:
                pass

        # Backfill detected_language and german_stopword_ratio for existing scraped jobs
        try:
            from job_search.utils.language import detect_language

            cur = conn.cursor()
            cur.execute(
                "SELECT job_id, description FROM jobs "
                "WHERE scraped = 1 AND description IS NOT NULL AND detected_language IS NULL"
            )
            rows = cur.fetchall()
            if rows:
                logger.info("Backfilling language classification for {} jobs...", len(rows))
                updates = []
                for jid, desc in rows:
                    lang, ratio = detect_language(desc)
                    updates.append((lang, ratio, jid))
                cur.executemany(
                    "UPDATE jobs SET detected_language = ?, german_stopword_ratio = ? WHERE job_id = ?",
                    updates,
                )
                conn.commit()
                logger.info("Language classification backfilled for {} jobs", len(updates))
        except Exception as exc:
            logger.warning("Language classification backfill skipped: {}", exc)

    def _migrate_v11(self, conn: sqlite3.Connection) -> None:
        """Add the on-demand recruiter outreach message.

        Columns on jobs rather than a table of its own: cover_letters is a
        table because a background worker needs generation_status,
        error_message and retry_count to survive a crash mid-generation. This
        one is produced synchronously from a button press, so a failure is
        reported in the HTTP response and never becomes state.

        _kind records which form was generated ("note" or "inmail"), so the
        page can reopen on the length you last used instead of resetting.
        """
        for stmt in (
            "ALTER TABLE jobs ADD COLUMN recruiter_message TEXT",
            "ALTER TABLE jobs ADD COLUMN recruiter_message_kind TEXT",
            "ALTER TABLE jobs ADD COLUMN recruiter_message_at TIMESTAMP",
        ):
            try:
                conn.execute(stmt)
                conn.commit()
            except sqlite3.OperationalError:
                pass

    def _migrate_v10(self, conn: sqlite3.Connection) -> None:
        """Add the declared company size band alongside the member count.

        company_staff_count is how many LinkedIn members list the company as
        their employer, which is not headcount and can be off by orders of
        magnitude in either direction — gategroup declares 10,001+ employees
        and has 2,457 members; SAP's member count exceeds its real headcount.
        The band is what the About page shows, and what the size filter now
        buckets on.

        Existing rows keep NULL for both, and the filter falls back to the
        member count for them, so nothing disappears from the lists before a
        re-scrape fills the band in.
        """
        for stmt in (
            "ALTER TABLE jobs ADD COLUMN company_staff_range_start INTEGER",
            "ALTER TABLE jobs ADD COLUMN company_staff_range_end INTEGER",
            "CREATE INDEX IF NOT EXISTS idx_jobs_staff_range "
            "ON jobs(company_staff_range_end)",
        ):
            try:
                conn.execute(stmt)
                conn.commit()
            except sqlite3.OperationalError:
                pass

    def _migrate_v9(self, conn: sqlite3.Connection) -> None:
        """Add batch screening support: the batch_jobs table and the in-flight link.

        jobs.batch_job_id is the guard that stops an on-demand run re-screening
        work already sitting in a submitted batch.
        """
        for stmt in (
            "ALTER TABLE jobs ADD COLUMN batch_job_id INTEGER",
            "CREATE INDEX IF NOT EXISTS idx_jobs_batch ON jobs(batch_job_id)",
            """CREATE TABLE IF NOT EXISTS batch_jobs (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   provider_job_name TEXT NOT NULL UNIQUE,
                   stage TEXT NOT NULL,
                   request_count INTEGER NOT NULL,
                   state TEXT NOT NULL,
                   submitted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                   completed_at TIMESTAMP,
                   collected_count INTEGER DEFAULT 0,
                   error_message TEXT
               )""",
        ):
            try:
                conn.execute(stmt)
                conn.commit()
            except sqlite3.OperationalError:
                pass

    def _migrate_v8(self, conn: sqlite3.Connection) -> None:
        """Add prefilter_reason to jobs.

        Existing rows keep NULL, so the deterministic prefilters only ever
        apply to jobs discovered after this migration runs.
        """
        for stmt in (
            "ALTER TABLE jobs ADD COLUMN prefilter_reason TEXT",
            "CREATE INDEX IF NOT EXISTS idx_jobs_prefilter ON jobs(prefilter_reason)",
        ):
            try:
                conn.execute(stmt)
                conn.commit()
            except sqlite3.OperationalError:
                pass

    def _migrate_v7(self, conn: sqlite3.Connection) -> None:
        """Add archetype column to jobs and screening_results."""
        for stmt in (
            "ALTER TABLE jobs ADD COLUMN archetype TEXT",
            "ALTER TABLE screening_results ADD COLUMN archetype TEXT",
            "CREATE INDEX IF NOT EXISTS idx_jobs_archetype ON jobs(archetype)",
        ):
            try:
                conn.execute(stmt)
                conn.commit()
            except sqlite3.OperationalError:
                pass

    def _migrate_v6(self, conn: sqlite3.Connection) -> None:
        """Add last_cleaned_at column and index to jobs table."""
        try:
            conn.execute("ALTER TABLE jobs ADD COLUMN last_cleaned_at TIMESTAMP")
            conn.commit()
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_last_cleaned ON jobs(last_cleaned_at)")
            conn.commit()
        except sqlite3.OperationalError:
            pass

    def _migrate_v5(self, conn: sqlite3.Connection) -> None:
        """Add user_notes column to jobs table."""
        try:
            conn.execute("ALTER TABLE jobs ADD COLUMN user_notes TEXT")
            conn.commit()
        except sqlite3.OperationalError:
            pass

    def _migrate_v4(self, conn: sqlite3.Connection) -> None:
        """Add compound performance indexes for web UI queries and pagination."""
        indexes = [
            "CREATE INDEX IF NOT EXISTS idx_jobs_selected_cv ON jobs(is_selected, cv_match_score DESC)",
            "CREATE INDEX IF NOT EXISTS idx_jobs_selected_created ON jobs(is_selected, created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_jobs_scraped_created ON jobs(scraped, created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_jobs_scraped_listed ON jobs(scraped, listedAt DESC)",
            "CREATE INDEX IF NOT EXISTS idx_jobs_company_selected ON jobs(company_name, is_selected)",
            "CREATE INDEX IF NOT EXISTS idx_jobs_remote_selected ON jobs(workRemoteAllowed, is_selected)",
            "CREATE INDEX IF NOT EXISTS idx_jobs_german_level ON jobs(german_requirement_level)",
            "CREATE INDEX IF NOT EXISTS idx_jobs_search_kw ON jobs(search_keyword)",
        ]
        for sql in indexes:
            try:
                conn.execute(sql)
            except sqlite3.OperationalError:
                pass
        conn.commit()

    def _migrate_v1(self, conn: sqlite3.Connection) -> None:
        """Add columns introduced after the initial old schema."""
        migrations = [
            "ALTER TABLE jobs ADD COLUMN application_status TEXT",
            "ALTER TABLE jobs ADD COLUMN applied_at TIMESTAMP",
        ]
        for sql in migrations:
            try:
                conn.execute(sql)
                conn.commit()
            except sqlite3.OperationalError:
                pass  # Column already exists or table already has new schema

    def _migrate_v2(self, conn: sqlite3.Connection) -> None:
        """
        Full schema restructuring:
          - Merge companies table into jobs (company_name, company_url, etc.)
          - Denormalize screening results into jobs (is_selected, cv_match_score, etc.)
          - Drop location_match from screening_results
          - Purge cover letter error rows
          - Strip 'urn:li:fs_country:' prefix from country field

        Guard: checks for company_name column. Idempotent.
        """
        cur = conn.execute(
            "SELECT COUNT(*) FROM pragma_table_info('jobs') WHERE name='company_name'"
        )
        if cur.fetchone()[0] > 0:
            return  # Already on new schema

        logger.info("Running database migration v2 — restructuring schema...")

        # Foreign key enforcement must be OFF during table restructuring.
        # SQLite requires a commit before changing this pragma.
        conn.commit()
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.commit()

        # Clean up any partial state from a previously failed migration attempt
        conn.execute("DROP TABLE IF EXISTS jobs_new")
        conn.commit()

        conn.execute("""
            CREATE TABLE jobs_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER UNIQUE NOT NULL,
                scraped INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                search_keyword TEXT,
                search_location_id TEXT,
                title TEXT,
                company_name TEXT,
                formattedLocation TEXT,
                country TEXT,
                listedAt INTEGER,
                is_selected INTEGER,
                cv_match_score REAL,
                german_requirement_level TEXT,
                screening_reasoning TEXT,
                workRemoteAllowed INTEGER,
                workplaceTypes TEXT,
                formattedEmploymentStatus TEXT,
                formattedExperienceLevel TEXT,
                formattedIndustries TEXT,
                formattedJobFunctions TEXT,
                company_url TEXT,
                company_staff_count INTEGER,
                company_universal_name TEXT,
                jobPostingUrl TEXT,
                jobPostingId INTEGER,
                jobState TEXT,
                originalListedAt INTEGER,
                expireAt INTEGER,
                applies INTEGER,
                views INTEGER,
                applyMethod TEXT,
                applicantTrackingSystem TEXT,
                salaryInsights TEXT,
                skillsDescription TEXT,
                inferredBenefits TEXT,
                benefitsDataSource TEXT,
                companyDescription TEXT,
                description TEXT,
                application_status TEXT,
                applied_at TIMESTAMP
            )
        """)

        conn.execute("""
            INSERT INTO jobs_new (
                job_id, scraped, created_at, updated_at,
                search_keyword, search_location_id,
                title, company_name, formattedLocation, country, listedAt,
                is_selected, cv_match_score, german_requirement_level, screening_reasoning,
                workRemoteAllowed, workplaceTypes,
                formattedEmploymentStatus, formattedExperienceLevel,
                formattedIndustries, formattedJobFunctions,
                company_url, company_staff_count, company_universal_name,
                jobPostingUrl, jobPostingId, jobState,
                originalListedAt, expireAt, applies, views,
                applyMethod, applicantTrackingSystem,
                salaryInsights, skillsDescription, inferredBenefits, benefitsDataSource,
                companyDescription, description,
                application_status, applied_at
            )
            SELECT
                j.job_id, j.scraped, j.created_at, j.updated_at,
                j.search_keyword, j.search_location_id,
                j.title, c.name, j.formattedLocation,
                REPLACE(COALESCE(j.country, ''), 'urn:li:fs_country:', ''),
                j.listedAt,
                sr.is_selected, sr.cv_match_score, sr.german_requirement_level, sr.screening_reasoning,
                j.workRemoteAllowed, j.workplaceTypes,
                j.formattedEmploymentStatus, j.formattedExperienceLevel,
                j.formattedIndustries, j.formattedJobFunctions,
                c.url, c.staffCount, c.universalName,
                j.jobPostingUrl, j.jobPostingId, j.jobState,
                j.originalListedAt, j.expireAt, j.applies, j.views,
                j.applyMethod, j.applicantTrackingSystem,
                j.salaryInsights, j.skillsDescription, j.inferredBenefits, j.benefitsDataSource,
                j.companyDescription, j.description,
                j.application_status, j.applied_at
            FROM jobs j
            LEFT JOIN companies c ON j.company_id = c.id
            LEFT JOIN screening_results sr ON j.job_id = sr.job_id
        """)

        conn.execute("DROP TABLE IF EXISTS jobs")
        conn.execute("DROP TABLE IF EXISTS companies")
        conn.execute("ALTER TABLE jobs_new RENAME TO jobs")

        # Drop location_match (SQLite >= 3.35 only — silently skip if unsupported)
        try:
            conn.execute("ALTER TABLE screening_results DROP COLUMN location_match")
        except sqlite3.OperationalError:
            pass

        # Purge failed cover letter attempts
        conn.execute("DELETE FROM cover_letters WHERE generation_status = -1")

        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_scraped ON jobs(scraped)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_job_id ON jobs(job_id)")
        conn.commit()
        conn.execute("PRAGMA foreign_keys=ON")
        conn.commit()
        logger.info("Database migration v2 complete")

    def _migrate_v3(self, conn: sqlite3.Connection) -> None:
        """Add user_cl_approved column for manual/approval-mode CL control."""
        cur = conn.execute(
            "SELECT COUNT(*) FROM pragma_table_info('jobs') WHERE name='user_cl_approved'"
        )
        if cur.fetchone()[0]:
            return  # already migrated
        conn.execute("ALTER TABLE jobs ADD COLUMN user_cl_approved INTEGER DEFAULT NULL")
        conn.commit()
        logger.info("DB migration v3: added user_cl_approved column")

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------

    def job_exists(self, job_id: int) -> bool:
        with self._cursor() as cur:
            cur.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,))
            return cur.fetchone() is not None

    def get_job_status(self, job_id: int) -> dict | None:
        """Return a minimal status dict for import UI feedback, or None if not found."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT scraped, is_selected FROM jobs WHERE job_id = ?",
                (job_id,),
            )
            row = cur.fetchone()
        if row is None:
            return None
        scraped, is_selected = row["scraped"], row["is_selected"]
        if scraped == -1:
            label, badge = "fetch error", "danger"
        elif scraped == 0:
            label, badge = "pending details", "secondary"
        elif is_selected is None:
            label, badge = "pending screening", "secondary"
        elif is_selected == 1:
            label, badge = "selected", "success"
        else:
            label, badge = "rejected", "warning"
        return {"job_id": job_id, "label": label, "badge": badge, "selected": is_selected == 1}

    def insert_job(
        self,
        job_id: int,
        keyword: str,
        location_id: str,
        prefilter_reason: str | None = None,
        title: str | None = None,
        scope: str = "local",
    ) -> None:
        """Insert a discovered job.

        A prefilter_reason records that the job was rejected on its title alone,
        so it is stored for auditing but never queued for details or screening.
        The title is stored with it: the rule matched on that string, and
        without it there is no way to judge afterwards whether the rule was too
        aggressive. Details scraping overwrites the title later for jobs that
        survive, so keeping it here costs nothing.
        """
        with self._cursor() as cur:
            cur.execute(
                "INSERT OR IGNORE INTO jobs "
                "(job_id, search_keyword, search_location_id, prefilter_reason, title, "
                "search_scope) VALUES (?, ?, ?, ?, ?, ?)",
                (job_id, keyword, location_id, prefilter_reason, title, scope),
            )

    def get_job_scope(self, job_id: int) -> str | None:
        """Return the job's search scope ('local' or 'wide'), or None if unknown."""
        with self._cursor() as cur:
            cur.execute("SELECT search_scope FROM jobs WHERE job_id = ?", (job_id,))
            row = cur.fetchone()
        return row[0] if row else None

    def promote_to_local(self, job_id: int) -> bool:
        """Move a wide-search job into the local scope.

        Called when the local search finds a job the wide search stored
        first: the job then belongs to the local view and becomes eligible
        for automated screening. Returns True when a row changed.
        """
        with self._cursor() as cur:
            cur.execute(
                "UPDATE jobs SET search_scope = 'local', updated_at = CURRENT_TIMESTAMP "
                "WHERE job_id = ? AND search_scope != 'local'",
                (job_id,),
            )
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Drive times
    # ------------------------------------------------------------------

    def get_drive_time(self, city_key: str) -> dict | None:
        with self._cursor() as cur:
            cur.execute("SELECT * FROM drive_times WHERE city_key = ?", (city_key,))
            row = cur.fetchone()
        return dict(row) if row else None

    def upsert_drive_time(
        self,
        city_key: str,
        display: str | None,
        minutes: int | None,
        km: float | None = None,
        lat: float | None = None,
        lon: float | None = None,
        source: str = "osrm",
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO drive_times
                       (city_key, display, lat, lon, minutes, km, source, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(city_key) DO UPDATE SET
                       display = COALESCE(excluded.display, drive_times.display),
                       lat = COALESCE(excluded.lat, drive_times.lat),
                       lon = COALESCE(excluded.lon, drive_times.lon),
                       minutes = excluded.minutes,
                       km = excluded.km,
                       source = excluded.source,
                       updated_at = CURRENT_TIMESTAMP""",
                (city_key, display, lat, lon, minutes, km, source),
            )

    def list_drive_times(self) -> list[dict]:
        """Every cached city with the number of jobs located there."""
        with self._cursor() as cur:
            cur.execute("""
                SELECT dt.*, COUNT(j.job_id) AS job_count
                FROM drive_times dt
                LEFT JOIN jobs j ON j.location_key = dt.city_key
                WHERE dt.source != 'origin'
                GROUP BY dt.city_key
                ORDER BY dt.minutes IS NULL, dt.minutes
            """)
            return [dict(r) for r in cur.fetchall()]

    def get_locations_missing_drive_time(
        self, scope: str | None = "wide", limit: int | None = None,
    ) -> list[tuple[str, str]]:
        """(location_key, formattedLocation) pairs with no usable drive time.

        A 'failed' row counts as missing so a transient outage is retried.
        scope=None covers every job.
        """
        conditions = ["j.location_key IS NOT NULL",
                      "(dt.city_key IS NULL OR dt.source = 'failed')"]
        params: list = []
        if scope:
            conditions.append("j.search_scope = ?")
            params.append(scope)
        limit_clause = f" LIMIT {int(limit)}" if limit is not None else ""
        with self._cursor() as cur:
            cur.execute(f"""
                SELECT j.location_key, MIN(j.formattedLocation)
                FROM jobs j
                LEFT JOIN drive_times dt ON dt.city_key = j.location_key
                WHERE {" AND ".join(conditions)}
                GROUP BY j.location_key
                ORDER BY MAX(j.created_at) DESC
                {limit_clause}
            """, params)
            return [(r[0], r[1]) for r in cur.fetchall()]

    def mark_prefiltered(self, job_id: int, reason: str) -> None:
        """Flag an already-scraped job as rejected before screening."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE jobs SET prefilter_reason = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE job_id = ?",
                (reason, job_id),
            )

    def get_prefilter_counts(self) -> list[dict]:
        """Return prefilter reasons with counts, most frequent first."""
        with self._cursor() as cur:
            cur.execute("""
                SELECT prefilter_reason,
                       COUNT(*) AS n,
                       SUM(CASE WHEN scraped = 1 THEN 1 ELSE 0 END) AS scraped_n
                FROM jobs
                WHERE prefilter_reason IS NOT NULL
                GROUP BY prefilter_reason
                ORDER BY n DESC
            """)
            # stage matters for display: a title-stage rule fires on the search
            # result stub, so those rows have no description and never appear in
            # the All Jobs table, which requires scraped = 1.
            return [
                {
                    "reason": r[0],
                    "count": r[1],
                    "scraped_count": r[2],
                    "stage": "details" if r[2] else "title",
                }
                for r in cur.fetchall()
            ]

    def get_prefiltered_jobs(self, reason: str, limit: int = 500) -> list[dict]:
        """Return the jobs one prefilter rule caught, scraped or not.

        Deliberately does not join screening or cover letter tables and does not
        require scraped = 1: title-stage rejections only ever have the search
        stub, and that stub is exactly what you need to judge whether the rule
        is too aggressive.
        """
        with self._cursor() as cur:
            cur.execute("""
                SELECT job_id, title, company_name, formattedLocation,
                       jobPostingUrl, created_at, scraped
                FROM jobs
                WHERE prefilter_reason = ?
                ORDER BY created_at DESC, job_id DESC
                LIMIT ?
            """, (reason, limit))
            return [dict(r) for r in cur.fetchall()]

    def update_job_details(self, job_id: int, fields: dict[str, Any]) -> None:
        """Update job row with scraped details. Unknown field names are silently skipped."""
        sanitized = {_sanitize_field_name(k): _serialize(v) for k, v in fields.items()}
        valid = {k: v for k, v in sanitized.items() if k in _JOBS_COLUMNS}

        # Strip LinkedIn URN prefix from country field
        if "country" in valid and valid["country"]:
            valid["country"] = str(valid["country"]).replace("urn:li:fs_country:", "")

        valid["scraped"] = 1
        valid["updated_at"] = "CURRENT_TIMESTAMP"

        # Separate description and companyDescription into job_descriptions table
        desc = valid.pop("description", None)
        comp_desc = valid.pop("companyDescription", None)
        has_desc = desc is not None or comp_desc is not None

        if not valid and not has_desc:
            return

        with self._cursor() as cur:
            if has_desc:
                cur.execute("""
                    INSERT INTO job_descriptions (job_id, description, companyDescription)
                    VALUES (?, ?, ?)
                    ON CONFLICT(job_id) DO UPDATE SET
                        description = COALESCE(excluded.description, job_descriptions.description),
                        companyDescription = COALESCE(excluded.companyDescription, job_descriptions.companyDescription)
                """, (job_id, desc, comp_desc))

            if valid:
                set_clause = ", ".join(f"{col} = ?" for col in valid if col != "updated_at")
                set_clause += ", updated_at = CURRENT_TIMESTAMP"
                values = [v for col, v in valid.items() if col != "updated_at"]
                values.append(job_id)
                cur.execute(f"UPDATE jobs SET {set_clause} WHERE job_id = ?", values)

    def mark_job_error(self, job_id: int) -> None:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE jobs SET scraped = -1, updated_at = CURRENT_TIMESTAMP WHERE job_id = ?",
                (job_id,),
            )

    def find_jobs_by_company_names(self, names) -> list[tuple[int, str, str | None, str | None]]:
        """Return (job_id, company_name, title, application_status) for matching companies.

        Matching is case-insensitive, mirroring the DetailsWorker block-list check.
        """
        lowered = sorted({n.strip().lower() for n in names if n and n.strip()})
        if not lowered:
            return []
        out: list[tuple[int, str, str | None, str | None]] = []
        with self._cursor() as cur:
            # Chunked to stay under SQLite's bound-parameter limit.
            for i in range(0, len(lowered), 500):
                chunk = lowered[i:i + 500]
                placeholders = ",".join("?" * len(chunk))
                cur.execute(
                    f"SELECT job_id, company_name, title, application_status FROM jobs "
                    f"WHERE lower_u(company_name) IN ({placeholders}) "
                    f"ORDER BY company_name, job_id",
                    chunk,
                )
                out.extend((r[0], r[1], r[2], r[3]) for r in cur.fetchall())
        return out

    def delete_job(self, job_id: int, ignore_reason: str | None = None) -> None:
        with self._cursor() as cur:
            cur.execute("DELETE FROM cover_letters WHERE job_id = ?", (job_id,))
            cur.execute("DELETE FROM screening_results WHERE job_id = ?", (job_id,))
            cur.execute("DELETE FROM processing_state WHERE job_id = ?", (job_id,))
            cur.execute("DELETE FROM job_descriptions WHERE job_id = ?", (job_id,))
            cur.execute("DELETE FROM job_skills WHERE job_id = ?", (job_id,))
            cur.execute("DELETE FROM jobs WHERE job_id = ?", (job_id,))
            if ignore_reason is not None:
                cur.execute(
                    "INSERT OR REPLACE INTO ignored_jobs (job_id, reason) VALUES (?, ?)",
                    (job_id, ignore_reason),
                )

    def is_job_ignored(self, job_id: int) -> bool:
        """Return True if the job was previously deleted and marked to skip."""
        with self._cursor() as cur:
            cur.execute("SELECT 1 FROM ignored_jobs WHERE job_id = ?", (job_id,))
            return cur.fetchone() is not None

    def get_jobs_pending_details(self) -> list[int]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT job_id FROM jobs "
                "WHERE scraped = 0 AND prefilter_reason IS NULL "
                "ORDER BY created_at DESC, job_id DESC"
            )
            return [row[0] for row in cur.fetchall()]

    def get_jobs_pending_screening(
        self,
        auto_only: bool = False,
        min_size: str = "mid",
        allow_unknown_size: bool = False,
        exclude_german: bool = True,
        german_ratio_threshold: float = 0.50,
        include_wide: bool = False,
    ) -> list[int]:
        if include_wide:
            # Forward-looking: include wide-search jobs scraped today alongside
            # local jobs; older wide jobs remain on-demand only.
            scope_cond = (
                "(j.search_scope = 'local' OR "
                "(j.search_scope = 'wide' AND date(j.created_at, 'localtime') = date('now', 'localtime')))"
            )
        else:
            # Wide-search jobs are never screened automatically; they are only
            # screened on demand from the Web UI.
            scope_cond = "j.search_scope = 'local'"
        conditions = [
            "j.scraped = 1",
            "sr.id IS NULL",
            "j.prefilter_reason IS NULL",
            "j.batch_job_id IS NULL",
            scope_cond,
        ]
        if auto_only:
            if exclude_german:
                conditions.append(
                    f"(j.detected_language != 'de' OR j.detected_language IS NULL) "
                    f"AND (j.german_stopword_ratio < {german_ratio_threshold} OR j.german_stopword_ratio IS NULL)"
                )
            if min_size == "mid":
                if allow_unknown_size:
                    conditions.append(f"({_SIZE_BOUND_SQL} >= 201 OR {_SIZE_BOUND_SQL} IS NULL)")
                else:
                    conditions.append(f"{_SIZE_BOUND_SQL} >= 201")
            elif min_size == "large":
                if allow_unknown_size:
                    conditions.append(f"({_SIZE_BOUND_SQL} >= 1001 OR {_SIZE_BOUND_SQL} IS NULL)")
                else:
                    conditions.append(f"{_SIZE_BOUND_SQL} >= 1001")

        where_clause = " AND ".join(conditions)
        with self._cursor() as cur:
            cur.execute(f"""
                SELECT j.job_id FROM jobs j
                LEFT JOIN screening_results sr ON j.job_id = sr.job_id
                WHERE {where_clause}
                ORDER BY COALESCE(j.workRemoteAllowed, 0) ASC, j.created_at DESC, j.job_id DESC
            """)
            return [row[0] for row in cur.fetchall()]

    def get_jobs_pending_cover_letter(self, mode: str = "auto") -> list[int]:
        # A job needs a CL generated if:
        #   - no cover_letter row at all (cl.id IS NULL), OR
        #   - a "success" row exists but text is empty/null (stuck from a prior empty-response bug)
        # Error rows (generation_status = -1) are intentionally excluded — use
        # purge_cover_letter_errors() to reset those before re-queuing.
        # In auto mode, Easy Apply jobs are skipped by default unless user explicitly approved them (user_cl_approved = 1).
        # In user_approval mode, any approved job (including Easy Apply) is queued.
        stuck_or_missing = "(cl.id IS NULL OR (cl.generation_status = 1 AND (cl.cover_letter_text IS NULL OR cl.cover_letter_text = '')))"
        not_easy_apply = "(j.applyMethod IS NULL OR NOT (j.applyMethod LIKE '%easyApplyUrl%' OR j.applyMethod LIKE '%OnsiteApply%'))"
        if mode == "user_approval":
            sql = f"""
                SELECT j.job_id FROM jobs j
                LEFT JOIN cover_letters cl ON j.job_id = cl.job_id
                WHERE j.user_cl_approved = 1 AND {stuck_or_missing}
                ORDER BY j.created_at DESC, COALESCE(j.originalListedAt, j.listedAt, j.job_id) DESC
            """
        else:
            sql = f"""
                SELECT j.job_id FROM jobs j
                LEFT JOIN cover_letters cl ON j.job_id = cl.job_id
                WHERE (j.user_cl_approved = 1 OR (j.is_selected = 1 AND {not_easy_apply})) AND {stuck_or_missing}
                ORDER BY j.created_at DESC, COALESCE(j.originalListedAt, j.listedAt, j.job_id) DESC
            """
        with self._cursor() as cur:
            cur.execute(sql)
            return [row[0] for row in cur.fetchall()]

    def get_job_remote_info(self, job_id: int) -> tuple[str | None, int | None]:
        """Return (search_location_id, workRemoteAllowed) for a job."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT search_location_id, workRemoteAllowed FROM jobs WHERE job_id = ?",
                (job_id,),
            )
            row = cur.fetchone()
            if row is None:
                return None, None
            return row["search_location_id"], row["workRemoteAllowed"]

    def get_job_details(self, job_id: int) -> JobRow | None:
        with self._cursor() as cur:
            cur.execute("""
                SELECT j.job_id, j.title, COALESCE(jd.description, j.description) as description, j.formattedLocation,
                       j.workRemoteAllowed, j.formattedExperienceLevel, j.jobPostingUrl,
                       j.company_name, j.scraped, j.archetype,
                       j.formattedEmploymentStatus, j.formattedJobFunctions,
                       j.formattedIndustries, j.company_staff_count,
                       j.user_notes
                FROM jobs j
                LEFT JOIN job_descriptions jd ON jd.job_id = j.job_id
                WHERE j.job_id = ?
            """, (job_id,))
            row = cur.fetchone()
            if row is None:
                return None
            return JobRow(**dict(row))

    # ------------------------------------------------------------------
    # Screening
    # ------------------------------------------------------------------

    def save_screening_result(self, job_id: int, result: ScreeningResult) -> None:
        with self._cursor() as cur:
            cur.execute("""
                INSERT INTO screening_results
                    (job_id, cv_match_score, german_requirement_level,
                     is_selected, screening_reasoning, archetype, screening_status)
                VALUES (?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(job_id) DO UPDATE SET
                    cv_match_score = excluded.cv_match_score,
                    german_requirement_level = excluded.german_requirement_level,
                    is_selected = excluded.is_selected,
                    screening_reasoning = excluded.screening_reasoning,
                    archetype = excluded.archetype,
                    screening_status = 1,
                    screening_date = CURRENT_TIMESTAMP
            """, (
                job_id,
                result.cv_match_score,
                result.german_requirement_level,
                int(result.is_selected),
                result.reasoning,
                result.archetype,
            ))
            # Denormalize into jobs for easy single-table queries
            cur.execute("""
                UPDATE jobs SET
                    is_selected = ?,
                    cv_match_score = ?,
                    german_requirement_level = ?,
                    screening_reasoning = ?,
                    archetype = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE job_id = ?
            """, (
                int(result.is_selected),
                result.cv_match_score,
                result.german_requirement_level,
                result.reasoning,
                result.archetype,
                job_id,
            ))

    def mark_screening_error(self, job_id: int, error: str) -> None:
        with self._cursor() as cur:
            cur.execute("""
                INSERT INTO screening_results (job_id, screening_status, screening_reasoning)
                VALUES (?, -1, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    screening_status = -1,
                    screening_reasoning = excluded.screening_reasoning
            """, (job_id, error))

    # ------------------------------------------------------------------
    # Recruiter messages
    # ------------------------------------------------------------------

    def save_recruiter_message(
        self, job_id: int, text: str, kind: str | None = None
    ) -> None:
        """Store the outreach draft for a job, replacing any previous one.

        ``kind`` is left alone when None so a manual edit through the Web UI
        does not erase which form the text was generated as.
        """
        with self._cursor() as cur:
            if kind is None:
                cur.execute("""
                    UPDATE jobs SET recruiter_message = ?,
                                    recruiter_message_at = CURRENT_TIMESTAMP,
                                    updated_at = CURRENT_TIMESTAMP
                    WHERE job_id = ?
                """, (text, job_id))
            else:
                cur.execute("""
                    UPDATE jobs SET recruiter_message = ?,
                                    recruiter_message_kind = ?,
                                    recruiter_message_at = CURRENT_TIMESTAMP,
                                    updated_at = CURRENT_TIMESTAMP
                    WHERE job_id = ?
                """, (text, kind, job_id))

    def clear_recruiter_message(self, job_id: int) -> None:
        with self._cursor() as cur:
            cur.execute("""
                UPDATE jobs SET recruiter_message = NULL,
                                recruiter_message_kind = NULL,
                                recruiter_message_at = NULL,
                                updated_at = CURRENT_TIMESTAMP
                WHERE job_id = ?
            """, (job_id,))

    # ------------------------------------------------------------------
    # Cover Letters
    # ------------------------------------------------------------------

    def save_cover_letter(
        self,
        job_id: int,
        text: str,
        model: str,
        api_key_index: int,
    ) -> None:
        with self._cursor() as cur:
            # Remove any prior attempt rows (error or stuck null-text rows) so
            # there is always at most one cover_letter row per job.
            cur.execute("DELETE FROM cover_letters WHERE job_id = ?", (job_id,))
            cur.execute("""
                INSERT INTO cover_letters
                    (job_id, cover_letter_text, gemini_model_used, api_key_index, generation_status)
                VALUES (?, ?, ?, ?, 1)
            """, (job_id, text, model, api_key_index))

    def delete_cover_letter_record(self, job_id: int) -> None:
        """Delete cover letter row for job_id and mark user_cl_approved=0 and application_status='skipped'."""
        with self._cursor() as cur:
            cur.execute("DELETE FROM cover_letters WHERE job_id = ?", (job_id,))
            cur.execute(
                "UPDATE jobs SET user_cl_approved = 0, application_status = 'skipped', updated_at = CURRENT_TIMESTAMP WHERE job_id = ?",
                (job_id,),
            )

    def prepare_cover_letter_regeneration(self, job_id: int) -> None:
        """Delete cover letter row for job_id and set user_cl_approved=1 for re-queuing."""
        with self._cursor() as cur:
            cur.execute("DELETE FROM cover_letters WHERE job_id = ?", (job_id,))
            cur.execute(
                "UPDATE jobs SET user_cl_approved = 1, updated_at = CURRENT_TIMESTAMP WHERE job_id = ?",
                (job_id,),
            )


    def mark_cover_letter_error(self, job_id: int, error: str, retry_count: int = 0) -> None:
        with self._cursor() as cur:
            # Replace any existing row to avoid accumulating duplicate error rows.
            cur.execute("DELETE FROM cover_letters WHERE job_id = ?", (job_id,))
            cur.execute("""
                INSERT INTO cover_letters
                    (job_id, generation_status, error_message, retry_count)
                VALUES (?, -1, ?, ?)
            """, (job_id, error, retry_count))

    def has_successful_cover_letter(self, job_id: int) -> bool:
        """Return True if a non-empty cover letter has already been generated for this job."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT 1 FROM cover_letters WHERE job_id = ? AND generation_status = 1 "
                "AND cover_letter_text IS NOT NULL AND cover_letter_text != ''",
                (job_id,),
            )
            return cur.fetchone() is not None

    def purge_cover_letter_errors(self) -> list[int]:
        """Delete all failed cover letter rows. Returns the job_ids that were cleared."""
        with self._cursor() as cur:
            cur.execute("SELECT job_id FROM cover_letters WHERE generation_status = -1")
            job_ids = [row[0] for row in cur.fetchall()]
            if job_ids:
                cur.execute("DELETE FROM cover_letters WHERE generation_status = -1")
            return job_ids

    def purge_cover_letter_nulls(self) -> int:
        """Delete 'success' rows with empty text (stuck from empty-response bug)."""
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM cover_letters WHERE generation_status = 1 "
                "AND (cover_letter_text IS NULL OR cover_letter_text = '')"
            )
            return cur.rowcount

    def reset_screening_errors(self) -> list[int]:
        """
        Delete failed screening rows so those jobs are re-queued.
        Returns the job_ids that were cleared.
        """
        with self._cursor() as cur:
            cur.execute("""
                SELECT sr.job_id FROM screening_results sr
                LEFT JOIN jobs j ON sr.job_id = j.job_id
                WHERE sr.screening_status = -1
                ORDER BY j.created_at DESC, COALESCE(j.originalListedAt, j.listedAt, j.job_id) DESC
            """)
            job_ids = [row[0] for row in cur.fetchall()]
            if job_ids:
                cur.execute("DELETE FROM screening_results WHERE screening_status = -1")
            return job_ids

    def reset_detail_errors(self) -> list[int]:
        """
        Reset jobs that failed detail scraping (scraped = -1) back to pending (scraped = 0)
        so they are re-queued. Returns the job_ids that were reset.
        """
        with self._cursor() as cur:
            cur.execute("SELECT job_id FROM jobs WHERE scraped = -1 ORDER BY created_at DESC, job_id DESC")
            job_ids = [row[0] for row in cur.fetchall()]
            if job_ids:
                cur.execute(
                    "UPDATE jobs SET scraped = 0, updated_at = CURRENT_TIMESTAMP WHERE scraped = -1"
                )
            return job_ids

    # ------------------------------------------------------------------
    # API usage
    # ------------------------------------------------------------------

    def log_api_usage(
        self,
        api_key_index: int,
        endpoint: str,
        success: bool,
        error_type: str | None = None,
    ) -> None:
        with self._cursor() as cur:
            cur.execute("""
                INSERT INTO api_usage (api_key_index, endpoint, success, error_type)
                VALUES (?, ?, ?, ?)
            """, (api_key_index, endpoint, int(success), error_type))

    # ------------------------------------------------------------------
    # Stats
    # ------------------------------------------------------------------

    def get_stats(self) -> dict[str, int]:
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM jobs")
            total = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM jobs WHERE scraped = 1")
            with_details = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM screening_results WHERE screening_status = 1")
            screened = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM jobs WHERE is_selected = 1")
            selected = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM cover_letters WHERE generation_status = 1")
            cover_letters = cur.fetchone()[0]
        return {
            "total_jobs": total,
            "with_details": with_details,
            "screened": screened,
            "selected": selected,
            "cover_letters_generated": cover_letters,
        }

    def get_pipeline_stats(self, days: float | int | None = None,
                           cl_mode: str = "auto",
                           auto_screen_cfg: Any = None,
                           include_wide: bool = False) -> dict[str, Any]:
        """Detailed funnel counts at every pipeline stage, including error and pending sub-states.

        cl_mode mirrors get_jobs_pending_cover_letter: under "user_approval" a
        cover letter is only ever generated for a job the user approved, so
        cl_pending counts those alone.
        """
        where_date = ""
        if days is not None and days > 0:
            if days == 1:
                where_date = "AND j.created_at >= datetime('now', '-1 day')"
            else:
                where_date = f"AND j.created_at >= datetime('now', '-{int(days)} days')"

        if include_wide:
            scope_cond = (
                "(search_scope = 'local' OR "
                "(search_scope = 'wide' AND date(created_at, 'localtime') = date('now', 'localtime')))"
            )
            scope_cond_j = (
                "(j.search_scope = 'local' OR "
                "(j.search_scope = 'wide' AND date(j.created_at, 'localtime') = date('now', 'localtime')))"
            )
        else:
            scope_cond = "search_scope = 'local'"
            scope_cond_j = "j.search_scope = 'local'"

        with self._cursor() as cur:
            date_cond = where_date.replace("AND j.", "WHERE ") if where_date else ""

            cur.execute(f"""
                SELECT
                    COUNT(*) AS total_found,
                    SUM(CASE WHEN scraped = 1 THEN 1 ELSE 0 END) AS details_scraped,
                    SUM(CASE WHEN scraped = 0 AND prefilter_reason IS NULL THEN 1 ELSE 0 END) AS details_pending,
                    SUM(CASE WHEN scraped = -1 THEN 1 ELSE 0 END) AS details_error,
                    SUM(CASE WHEN is_selected = 1 THEN 1 ELSE 0 END) AS screen_pass,
                    SUM(CASE WHEN is_selected = 0 AND cv_match_score IS NOT NULL THEN 1 ELSE 0 END) AS screen_fail,
                    SUM(CASE WHEN scraped = 1 AND cv_match_score IS NULL AND prefilter_reason IS NULL AND batch_job_id IS NULL AND {scope_cond} THEN 1 ELSE 0 END) AS screen_pending,
                    SUM(CASE WHEN batch_job_id IS NOT NULL AND cv_match_score IS NULL THEN 1 ELSE 0 END) AS screen_in_flight,
                    SUM(CASE WHEN prefilter_reason IS NOT NULL THEN 1 ELSE 0 END) AS prefiltered_total,
                    SUM(CASE WHEN application_status = 'expired' THEN 1 ELSE 0 END) AS expired_count,
                    SUM(CASE WHEN is_selected = 1 AND cv_match_score >= 0.80 AND (application_status IS NULL OR application_status = '') THEN 1 ELSE 0 END) AS top_matches_pending
                FROM jobs
                {date_cond}
            """)
            row = cur.fetchone()
            (
                total_found,
                details_scraped,
                details_pending,
                details_error,
                screen_pass,
                screen_fail,
                screen_pending,
                screen_in_flight,
                prefiltered_total,
                expired_count,
                top_matches_pending,
            ) = (r or 0 for r in row)

            sr_join = f"JOIN jobs j ON sr.job_id = j.job_id WHERE 1=1 {where_date}" if where_date else ""
            cur.execute(f"""
                SELECT
                    SUM(CASE WHEN sr.screening_status = 1 THEN 1 ELSE 0 END),
                    SUM(CASE WHEN sr.screening_status = -1 THEN 1 ELSE 0 END)
                FROM screening_results sr
                {sr_join}
            """)
            sr_row = cur.fetchone()
            screened_ok = (sr_row[0] or 0) if sr_row else 0
            screened_error = (sr_row[1] or 0) if sr_row else 0

            cl_join_date = f"JOIN jobs j ON cl.job_id = j.job_id WHERE 1=1 {where_date}" if where_date else ""
            cur.execute(f"""
                SELECT
                    SUM(CASE WHEN cl.generation_status = 1 THEN 1 ELSE 0 END),
                    SUM(CASE WHEN cl.generation_status = -1 THEN 1 ELSE 0 END)
                FROM cover_letters cl
                {cl_join_date}
            """)
            cl_row = cur.fetchone()
            cl_generated = (cl_row[0] or 0) if cl_row else 0
            cl_error = (cl_row[1] or 0) if cl_row else 0

            not_easy_apply = "(j.applyMethod IS NULL OR NOT (j.applyMethod LIKE '%easyApplyUrl%' OR j.applyMethod LIKE '%OnsiteApply%'))"
            if cl_mode == "user_approval":
                cl_pending_where = "j.user_cl_approved = 1"
            else:
                cl_pending_where = f"(j.user_cl_approved = 1 OR (j.is_selected = 1 AND {not_easy_apply}))"
            cur.execute(f"""
                SELECT COUNT(*) FROM jobs j
                LEFT JOIN cover_letters cl ON j.job_id = cl.job_id
                WHERE {cl_pending_where}
                  AND cl.id IS NULL AND (j.application_status IS NULL OR j.application_status = '' OR j.application_status = 'to_apply') {where_date}
            """)
            cl_pending = cur.fetchone()[0] or 0

            if auto_screen_cfg is not None and not getattr(auto_screen_cfg, "enabled", True):
                screen_pending_auto = screen_pending
                screen_deferred = 0
            else:
                min_size = getattr(auto_screen_cfg, "min_company_size", "mid") if auto_screen_cfg else "mid"
                allow_unknown = getattr(auto_screen_cfg, "allow_unknown_size", False) if auto_screen_cfg else False
                exclude_de = getattr(auto_screen_cfg, "exclude_fully_german", True) if auto_screen_cfg else True
                ratio_th = getattr(auto_screen_cfg, "german_ratio_threshold", 0.50) if auto_screen_cfg else 0.50

                conds = []
                if exclude_de:
                    conds.append(
                        f"(j.detected_language != 'de' OR j.detected_language IS NULL) "
                        f"AND (j.german_stopword_ratio < {ratio_th} OR j.german_stopword_ratio IS NULL)"
                    )
                if min_size == "mid":
                    if allow_unknown:
                        conds.append(f"({_SIZE_BOUND_SQL} >= 201 OR {_SIZE_BOUND_SQL} IS NULL)")
                    else:
                        conds.append(f"{_SIZE_BOUND_SQL} >= 201")
                elif min_size == "large":
                    if allow_unknown:
                        conds.append(f"({_SIZE_BOUND_SQL} >= 1001 OR {_SIZE_BOUND_SQL} IS NULL)")
                    else:
                        conds.append(f"{_SIZE_BOUND_SQL} >= 1001")

                auto_cond = " AND ".join(conds) if conds else "1=1"
                cur.execute(f"""
                    SELECT COUNT(*) FROM jobs j
                    WHERE j.scraped = 1 AND j.cv_match_score IS NULL
                      AND j.prefilter_reason IS NULL AND j.batch_job_id IS NULL
                      AND {scope_cond_j}
                      AND {auto_cond} {where_date}
                """)
                screen_pending_auto = cur.fetchone()[0] or 0
                screen_deferred = max(0, screen_pending - screen_pending_auto)

            cur.execute(f"""
                SELECT COUNT(*) FROM jobs j
                JOIN cover_letters cl ON j.job_id = cl.job_id
                WHERE j.is_selected = 1 AND cl.generation_status = 1 AND (j.application_status IS NULL OR j.application_status = '' OR j.application_status = 'to_apply') {where_date}
            """)
            ready_to_apply = cur.fetchone()[0] or 0

        pass_rate_pct = round(100.0 * screen_pass / screened_ok, 1) if screened_ok > 0 else 0.0

        return {
            "total_found": total_found,
            "details_scraped": details_scraped,
            "details_pending": details_pending,
            "details_error": details_error,
            "screened_ok": screened_ok,
            "screened_error": screened_error,
            "screen_pending": screen_pending,
            "screen_pending_auto": screen_pending_auto,
            "screen_deferred": screen_deferred,
            "screen_in_flight": screen_in_flight,
            "prefiltered_total": prefiltered_total,
            "screen_pass": screen_pass,
            "screen_fail": screen_fail,
            "screen_pass_rate_pct": pass_rate_pct,
            "cl_generated": cl_generated,
            "cl_pending": cl_pending,
            "cl_error": cl_error,
            "expired_count": expired_count,
            "ready_to_apply": ready_to_apply,
            "top_matches_pending": top_matches_pending,
        }

    def get_recent_stats(self, days: int = 7) -> dict[str, int]:
        """Counts for jobs found, selected, and cover letters in the last *days* days."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM jobs WHERE created_at >= datetime('now', ?)",
                (f"-{days} days",),
            )
            found = cur.fetchone()[0]
            cur.execute(
                "SELECT COUNT(*) FROM jobs WHERE is_selected = 1 AND created_at >= datetime('now', ?)",
                (f"-{days} days",),
            )
            selected = cur.fetchone()[0]
            cur.execute(
                """SELECT COUNT(*) FROM cover_letters cl
                   JOIN jobs j ON cl.job_id = j.job_id
                   WHERE cl.generation_status = 1 AND j.created_at >= datetime('now', ?)""",
                (f"-{days} days",),
            )
            cover_letters = cur.fetchone()[0]
        return {"found": found, "selected": selected, "cover_letters": cover_letters, "days": days}

    def get_search_combo_stats(self, days: int | None = None) -> list[dict]:
        """
        Per keyword+location breakdown: found, with details, screened, selected,
        selection rate %, and avg CV match score.

        If *days* is given, only jobs created within the last *days* days are included.
        """
        where = ""
        params: list = []
        if days is not None:
            where = f"WHERE created_at >= datetime('now', '-{int(days)} days')"

        with self._cursor() as cur:
            cur.execute(f"""
                SELECT
                    search_keyword,
                    search_location_id,
                    COUNT(*) AS total_found,
                    SUM(CASE WHEN scraped = 1 THEN 1 ELSE 0 END) AS with_details,
                    SUM(CASE WHEN cv_match_score IS NOT NULL THEN 1 ELSE 0 END) AS screened,
                    SUM(CASE WHEN is_selected = 1 THEN 1 ELSE 0 END) AS selected,
                    ROUND(
                        AVG(CASE WHEN cv_match_score IS NOT NULL THEN cv_match_score * 100 END)
                    ) AS avg_match_pct,
                    CASE
                        WHEN SUM(CASE WHEN cv_match_score IS NOT NULL THEN 1 ELSE 0 END) > 0
                        THEN ROUND(
                            100.0 * SUM(CASE WHEN is_selected = 1 THEN 1 ELSE 0 END) /
                            SUM(CASE WHEN cv_match_score IS NOT NULL THEN 1 ELSE 0 END)
                        )
                        ELSE NULL
                    END AS selection_rate_pct
                FROM jobs
                {where}
                GROUP BY search_keyword, search_location_id
                ORDER BY selected DESC, total_found DESC
            """, params)
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    # ------------------------------------------------------------------
    # Application tracking
    # ------------------------------------------------------------------

    def mark_application_status(self, job_id: int, status: str | None) -> None:
        if status == "applied":
            with self._cursor() as cur:
                cur.execute(
                    "UPDATE jobs SET application_status = ?, applied_at = CURRENT_TIMESTAMP WHERE job_id = ?",
                    (status, job_id),
                )
        else:
            with self._cursor() as cur:
                cur.execute(
                    "UPDATE jobs SET application_status = ? WHERE job_id = ?",
                    (status, job_id),
                )

    def set_cl_approval(self, job_id: int, approved: int | None) -> None:
        """Set user_cl_approved: 1=approved for CL, 0=rejected by user, None=clear."""
        with self._cursor() as cur:
            if approved == 1:
                cur.execute(
                    "UPDATE jobs SET user_cl_approved = 1, "
                    "application_status = CASE WHEN application_status IS NULL OR application_status = '' "
                    "THEN 'to_apply' ELSE application_status END WHERE job_id = ?",
                    (job_id,),
                )
            elif approved is None:
                cur.execute(
                    "UPDATE jobs SET user_cl_approved = NULL, "
                    "application_status = CASE WHEN application_status = 'to_apply' "
                    "THEN NULL ELSE application_status END WHERE job_id = ?",
                    (job_id,),
                )
            else:
                cur.execute(
                    "UPDATE jobs SET user_cl_approved = ? WHERE job_id = ?",
                    (approved, job_id),
                )

    def mark_application_status_batch(self, job_ids: list[int], status: str | None) -> None:
        if not job_ids:
            return
        placeholders = ",".join("?" for _ in job_ids)
        if status == "applied":
            with self._cursor() as cur:
                cur.execute(
                    f"UPDATE jobs SET application_status = ?, applied_at = CURRENT_TIMESTAMP WHERE job_id IN ({placeholders})",
                    [status] + list(job_ids),
                )
        else:
            with self._cursor() as cur:
                cur.execute(
                    f"UPDATE jobs SET application_status = ? WHERE job_id IN ({placeholders})",
                    [status] + list(job_ids),
                )

    def set_cl_approval_batch(self, job_ids: list[int], approved: int | None) -> None:
        if not job_ids:
            return
        placeholders = ",".join("?" for _ in job_ids)
        with self._cursor() as cur:
            if approved == 1:
                cur.execute(
                    f"UPDATE jobs SET user_cl_approved = 1, "
                    f"application_status = CASE WHEN application_status IS NULL OR application_status = '' "
                    f"THEN 'to_apply' ELSE application_status END WHERE job_id IN ({placeholders})",
                    list(job_ids),
                )
            elif approved is None:
                cur.execute(
                    f"UPDATE jobs SET user_cl_approved = NULL, "
                    f"application_status = CASE WHEN application_status = 'to_apply' "
                    f"THEN NULL ELSE application_status END WHERE job_id IN ({placeholders})",
                    list(job_ids),
                )
            else:
                cur.execute(
                    f"UPDATE jobs SET user_cl_approved = ? WHERE job_id IN ({placeholders})",
                    [approved] + list(job_ids),
                )

    def get_jobs_pending_cl_approval(self, days: int | None = None) -> list[SelectedJobRow]:
        """Jobs screened-and-selected with no approval decision yet (for user_approval mode).

        If *days* is given, only jobs created within the last *days* days are included.
        """
        extra = ""
        if days is not None:
            extra = f"AND j.created_at >= datetime('now', '-{int(days)} days')"

        with self._cursor() as cur:
            cur.execute(f"""
                SELECT
                    j.job_id, j.title, j.company_name, j.formattedLocation,
                    j.jobPostingUrl, j.workRemoteAllowed,
                    COALESCE(jd.description, j.description) as description,
                    j.application_status, j.applied_at,
                    j.cv_match_score, j.german_requirement_level, j.is_selected,
                    j.screening_reasoning,
                    cl.cover_letter_text, cl.generation_date, cl.generation_status,
                    j.user_cl_approved, j.created_at
                FROM jobs j
                LEFT JOIN job_descriptions jd ON jd.job_id = j.job_id
                LEFT JOIN cover_letters cl ON j.job_id = cl.job_id AND cl.generation_status = 1
                WHERE j.is_selected = 1
                  AND j.user_cl_approved IS NULL
                  AND cl.id IS NULL
                  {extra}
                ORDER BY j.cv_match_score DESC NULLS LAST
            """)
            return [SelectedJobRow(**dict(row)) for row in cur.fetchall()]

    def get_application_counts(self, days: float | int | None = None) -> dict[str, int]:
        where = ""
        if days is not None and days > 0:
            if days == 1:
                where = "AND created_at >= datetime('now', '-1 day')"
            else:
                where = f"AND created_at >= datetime('now', '-{int(days)} days')"
        with self._cursor() as cur:
            cur.execute(f"""
                SELECT application_status, COUNT(*) FROM jobs
                WHERE application_status IS NOT NULL {where}
                GROUP BY application_status
            """)
            return {row[0]: row[1] for row in cur.fetchall()}

    # ------------------------------------------------------------------
    # Selected jobs and all jobs (for export and web UI)
    # ------------------------------------------------------------------

    def get_company_counts(
        self,
        selected_only: bool = False,
        status: str = "",
        remote_filter: str = "",
        date_from: str = "",
        date_to: str = "",
        search: str = "",
        cl_ready: bool = False,
        exclude_companies: list[str] | None = None,
        include_companies: list[str] | None = None,
        keyword_filter: str = "",
        german_filter: str = "",
        company_search: str = "",
        limit: int | None = None,
        min_match: float | None = None,
        max_match: float | None = None,
        apply_type: str = "",
        archetype_filter: str = "",
        prefilter_filter: str = "",
        size_filter: str = "",
        screened_filter: str = "",
        language_filter: str = "",
        selected_filter: str = "",
        scope: str = "local",
        max_drive_minutes: int | None = None,
        min_drive_minutes: int | None = None,
        potentially_remote_filter: str = "",
        include_expired: bool = True,
    ) -> list[tuple[str, int]]:
        """Return (company_name, job_count) sorted by count desc.

        Applies the same filters as get_selected_jobs / get_all_jobs so the
        company list always reflects what is visible in the current view.

        Every filter the job queries understand has to be repeated here or the
        promise above quietly breaks: the dropdown keeps offering companies
        that the active filters have already removed from the list, with counts
        that do not match anything on screen.
        """
        conditions: list[str] = ["j.is_selected = 1" if selected_only else "j.scraped = 1"]
        conditions.append("j.company_name IS NOT NULL")
        conditions.append("j.company_name != ''")
        params: list = []
        if scope != "all":
            conditions.append("j.search_scope = ?")
            params.append(scope)

        if max_drive_minutes is not None:
            conditions.append("(dt.minutes IS NULL OR dt.minutes <= ?)")
            params.append(max_drive_minutes)

        if min_drive_minutes is not None:
            conditions.append("dt.minutes >= ?")
            params.append(min_drive_minutes)

        if min_match is not None:
            conditions.append("j.cv_match_score >= ?")
            params.append(min_match)

        if max_match is not None:
            conditions.append("j.cv_match_score <= ?")
            params.append(max_match)

        if company_search:
            conditions.append("lower_u(j.company_name) LIKE ?")
            params.append(f"%{company_search.lower()}%")

        if search:
            conditions.append(
                "(LOWER(j.title) LIKE ? OR LOWER(j.company_name) LIKE ?"
                " OR CAST(j.job_id AS TEXT) = ?)"
            )
            like = f"%{search.lower()}%"
            params.extend([like, like, search.strip()])

        if status == "pending":
            conditions.append("(j.application_status IS NULL OR j.application_status = '')")
        elif status:
            conditions.append("j.application_status = ?")
            params.append(status)
        elif not include_expired:
            conditions.append("(j.application_status IS NULL OR j.application_status != 'expired')")

        if remote_filter == "1":
            conditions.append("j.workRemoteAllowed = 1")
        elif remote_filter == "-1":
            conditions.append("(j.workRemoteAllowed IS NULL OR j.workRemoteAllowed != 1)")

        if potentially_remote_filter == "1":
            conditions.append("j.potentially_remote = 1")
        elif potentially_remote_filter == "-1":
            conditions.append("(j.potentially_remote IS NULL OR j.potentially_remote = 0)")

        if apply_type == "easy":
            conditions.append("(j.applyMethod LIKE '%easyApplyUrl%' OR j.applyMethod LIKE '%OnsiteApply%')")
        elif apply_type == "company":
            conditions.append("(j.applyMethod IS NULL OR NOT (j.applyMethod LIKE '%easyApplyUrl%' OR j.applyMethod LIKE '%OnsiteApply%'))")

        if selected_filter == "0":
            conditions.append("j.is_selected = 0")
        elif selected_filter == "1":
            conditions.append("j.is_selected = 1")

        if date_from:
            conditions.append("j.created_at >= ?")
            params.append(date_from if len(date_from) > 10 else f"{date_from} 00:00:00")

        if date_to:
            conditions.append("j.created_at <= ?")
            params.append(date_to if len(date_to) > 10 else f"{date_to} 23:59:59")

        if cl_ready:
            conditions.append("cl.cover_letter_text IS NOT NULL")

        if include_companies:
            placeholders = ",".join("?" * len(include_companies))
            conditions.append(f"lower_u(j.company_name) IN ({placeholders})")
            params.extend(c.lower() for c in include_companies)
        elif exclude_companies:
            placeholders = ",".join("?" * len(exclude_companies))
            conditions.append(f"(j.company_name IS NULL OR lower_u(j.company_name) NOT IN ({placeholders}))")
            params.extend(c.lower() for c in exclude_companies)

        if keyword_filter:
            conditions.append("LOWER(j.search_keyword) = LOWER(?)")
            params.append(keyword_filter)

        if german_filter == "max_low":
            conditions.append("LOWER(j.german_requirement_level) IN ('none', 'low')")
        elif german_filter == "max_medium":
            conditions.append("LOWER(j.german_requirement_level) IN ('none', 'low', 'medium')")
        elif german_filter:
            conditions.append("LOWER(j.german_requirement_level) = LOWER(?)")
            params.append(german_filter)

        if archetype_filter == "unclassified":
            conditions.append("(j.archetype IS NULL OR j.archetype = '' OR j.archetype = 'none')")
        elif archetype_filter:
            conditions.append("UPPER(j.archetype) = UPPER(?)")
            params.append(archetype_filter)

        size_sql = size_condition(size_filter)
        if size_sql:
            conditions.append(size_sql)

        if prefilter_filter == "only":
            conditions.append("j.prefilter_reason IS NOT NULL")
        elif prefilter_filter == "hide":
            conditions.append("j.prefilter_reason IS NULL")
        elif prefilter_filter.startswith(PREFILTER_REASON_PREFIX):
            conditions.append("j.prefilter_reason = ?")
            params.append(prefilter_filter[len(PREFILTER_REASON_PREFIX):])

        if screened_filter == "unscreened":
            conditions.append("j.cv_match_score IS NULL")
            if not prefilter_filter:
                conditions.append("j.prefilter_reason IS NULL")
        elif screened_filter == "screened":
            conditions.append("j.cv_match_score IS NOT NULL")

        if language_filter:
            conditions.append("j.detected_language = ?")
            params.append(language_filter)

        where = " AND ".join(conditions)
        joins: list[str] = []
        if cl_ready:
            joins.append("LEFT JOIN cover_letters cl ON j.job_id = cl.job_id AND cl.generation_status = 1")
        if max_drive_minutes is not None or min_drive_minutes is not None:
            joins.append("LEFT JOIN drive_times dt ON dt.city_key = j.location_key")
        join = (" " + " ".join(joins)) if joins else ""
        limit_clause = f" LIMIT {int(limit)}" if limit is not None else ""

        with self._cursor() as cur:
            cur.execute(f"""
                SELECT j.company_name, COUNT(*) AS cnt
                FROM jobs j
                {join}
                WHERE {where}
                GROUP BY j.company_name
                ORDER BY cnt DESC, j.company_name ASC
                {limit_clause}
            """, params)
            return [(row[0], row[1]) for row in cur.fetchall()]

    def get_selected_jobs(
        self,
        sort_by: str = "cv_match_score",
        sort_dir: str = "desc",
        search: str = "",
        status: str = "",
        remote_filter: str = "",   # "1" = remote only, "-1" = hide remote
        cl_ready: bool = False,
        date_from: str = "",
        date_to: str = "",
        exclude_companies: list[str] | None = None,
        include_companies: list[str] | None = None,
        limit: int = 50,
        offset: int = 0,
        keyword_filter: str = "",
        german_filter: str = "",
        min_match: float | None = None,
        max_match: float | None = None,
        apply_type: str = "",
        archetype_filter: str = "",
        prefilter_filter: str = "",
        size_filter: str = "",
        language_filter: str = "",
        scope: str = "local",
        max_drive_minutes: int | None = None,
        min_drive_minutes: int | None = None,
        potentially_remote_filter: str = "",
        secondary_sort_by: str | None = None,
        secondary_sort_dir: str = "asc",
        tertiary_sort_by: str | None = None,
        tertiary_sort_dir: str = "desc",
    ) -> tuple[list[SelectedJobRow], int]:
        """Return paginated AI-selected jobs with optional filters.

        Returns (rows, total_count).  description is omitted from list rows
        (fetched only in get_selected_job) to keep the response small.
        """
        order_by = _build_order_by(
            sort_by, sort_dir, "cv_match_score",
            secondary_sort_by=secondary_sort_by,
            secondary_sort_dir=secondary_sort_dir,
            tertiary_sort_by=tertiary_sort_by,
            tertiary_sort_dir=tertiary_sort_dir,
        )

        conditions: list[str] = ["j.is_selected = 1"]
        params: list = []
        if scope != "all":
            conditions.append("j.search_scope = ?")
            params.append(scope)

        if max_drive_minutes is not None:
            conditions.append("(dt.minutes IS NULL OR dt.minutes <= ?)")
            params.append(max_drive_minutes)

        if min_drive_minutes is not None:
            conditions.append("dt.minutes >= ?")
            params.append(min_drive_minutes)

        if min_match is not None:
            conditions.append("j.cv_match_score >= ?")
            params.append(min_match)

        if max_match is not None:
            conditions.append("j.cv_match_score <= ?")
            params.append(max_match)

        if search:
            conditions.append(
                "(LOWER(j.title) LIKE ? OR LOWER(j.company_name) LIKE ?"
                " OR CAST(j.job_id AS TEXT) = ?)"
            )
            like = f"%{search.lower()}%"
            params.extend([like, like, search.strip()])

        if status == "pending":
            conditions.append("(j.application_status IS NULL OR j.application_status = '')")
        elif status:
            conditions.append("j.application_status = ?")
            params.append(status)

        if remote_filter == "1":
            conditions.append("j.workRemoteAllowed = 1")
        elif remote_filter == "-1":
            conditions.append("(j.workRemoteAllowed IS NULL OR j.workRemoteAllowed != 1)")

        if potentially_remote_filter == "1":
            conditions.append("j.potentially_remote = 1")
        elif potentially_remote_filter == "-1":
            conditions.append("(j.potentially_remote IS NULL OR j.potentially_remote = 0)")

        if apply_type == "easy":
            conditions.append("(j.applyMethod LIKE '%easyApplyUrl%' OR j.applyMethod LIKE '%OnsiteApply%')")
        elif apply_type == "company":
            conditions.append("(j.applyMethod IS NULL OR NOT (j.applyMethod LIKE '%easyApplyUrl%' OR j.applyMethod LIKE '%OnsiteApply%'))")

        if cl_ready:
            conditions.append("cl.cover_letter_text IS NOT NULL")

        if date_from:
            conditions.append("j.created_at >= ?")
            params.append(date_from if len(date_from) > 10 else f"{date_from} 00:00:00")

        if date_to:
            conditions.append("j.created_at <= ?")
            params.append(date_to if len(date_to) > 10 else f"{date_to} 23:59:59")

        if include_companies:
            placeholders = ",".join("?" * len(include_companies))
            conditions.append(f"lower_u(j.company_name) IN ({placeholders})")
            params.extend(c.lower() for c in include_companies)
        elif exclude_companies:
            placeholders = ",".join("?" * len(exclude_companies))
            conditions.append(f"(j.company_name IS NULL OR lower_u(j.company_name) NOT IN ({placeholders}))")
            params.extend(c.lower() for c in exclude_companies)

        if keyword_filter:
            conditions.append("LOWER(j.search_keyword) = LOWER(?)")
            params.append(keyword_filter)

        if german_filter == "max_low":
            conditions.append("LOWER(j.german_requirement_level) IN ('none', 'low')")
        elif german_filter == "max_medium":
            conditions.append("LOWER(j.german_requirement_level) IN ('none', 'low', 'medium')")
        elif german_filter:
            conditions.append("LOWER(j.german_requirement_level) = LOWER(?)")
            params.append(german_filter)

        if archetype_filter == "unclassified":
            conditions.append("(j.archetype IS NULL OR j.archetype = '' OR j.archetype = 'none')")
        elif archetype_filter:
            conditions.append("UPPER(j.archetype) = UPPER(?)")
            params.append(archetype_filter)

        # Company size buckets, cut against the declared band (see _SIZE_BUCKETS).
        # size_filter is a comma-separated list: "large,enterprise,global".
        size_sql = size_condition(size_filter)
        if size_sql:
            conditions.append(size_sql)

        if prefilter_filter == "only":
            conditions.append("j.prefilter_reason IS NOT NULL")
        elif prefilter_filter == "hide":
            conditions.append("j.prefilter_reason IS NULL")
        elif prefilter_filter.startswith(PREFILTER_REASON_PREFIX):
            # "reason:<text>" narrows to one rule, so you can see exactly what a
            # single deny word caught before deciding to keep or drop it.
            conditions.append("j.prefilter_reason = ?")
            params.append(prefilter_filter[len(PREFILTER_REASON_PREFIX):])

        if language_filter:
            conditions.append("j.detected_language = ?")
            params.append(language_filter)

        where = " AND ".join(conditions)

        with self._cursor() as cur:
            cl_join = "LEFT JOIN cover_letters cl ON j.job_id = cl.job_id AND cl.generation_status = 1"
            count_join = cl_join if cl_ready else ""
            dt_join = (
                "LEFT JOIN drive_times dt ON dt.city_key = j.location_key"
                if (max_drive_minutes is not None or min_drive_minutes is not None)
                else ""
            )
            cur.execute(f"""
                SELECT COUNT(*) FROM jobs j
                {count_join}
                {dt_join}
                WHERE {where}
            """, params)
            total: int = cur.fetchone()[0]

            cur.execute(f"""
                SELECT
                    j.job_id, j.title, j.company_name, j.formattedLocation,
                    j.jobPostingUrl, j.workRemoteAllowed,
                    NULL as description,
                    j.application_status, j.applied_at,
                    j.cv_match_score, j.german_requirement_level, j.is_selected,
                    j.screening_reasoning,
                    CASE WHEN cl.cover_letter_text IS NOT NULL THEN 'yes' ELSE NULL END
                        as cover_letter_text,
                    cl.generation_date, cl.generation_status,
                    j.user_cl_approved, j.created_at, j.search_keyword,
                    j.user_notes, j.applyMethod, j.archetype, j.prefilter_reason,
                    j.company_staff_count, j.formattedIndustries,
                    j.company_staff_range_start, j.company_staff_range_end,
                    j.recruiter_message, j.recruiter_message_kind,
                    j.recruiter_message_at,
                    j.detected_language, j.german_stopword_ratio,
                    j.assistant_chat_file,
                    j.search_scope, j.location_key,
                    j.potentially_remote,
                    dt.minutes AS drive_minutes, dt.source AS drive_source
                FROM jobs j
                {cl_join}
                LEFT JOIN drive_times dt ON dt.city_key = j.location_key
                WHERE {where}
                ORDER BY {order_by}
                LIMIT ? OFFSET ?
            """, params + [limit, offset])
            return [SelectedJobRow(**dict(row)) for row in cur.fetchall()], total

    def get_selected_job(self, job_id: int) -> SelectedJobRow | None:
        """Return a single job by ID (selected or not)."""
        with self._cursor() as cur:
            cur.execute("""
                SELECT
                    j.job_id, j.title, j.company_name, j.formattedLocation,
                    j.jobPostingUrl, j.workRemoteAllowed,
                    COALESCE(jd.description, j.description) as description,
                    j.application_status, j.applied_at,
                    j.cv_match_score, j.german_requirement_level, j.is_selected,
                    j.screening_reasoning,
                    cl.cover_letter_text, cl.generation_date, cl.generation_status,
                    j.user_cl_approved, j.created_at, j.search_keyword,
                    j.user_notes, j.applyMethod, j.archetype, j.prefilter_reason,
                    j.company_staff_count, j.formattedIndustries,
                    j.company_staff_range_start, j.company_staff_range_end,
                    j.recruiter_message, j.recruiter_message_kind,
                    j.recruiter_message_at,
                    j.detected_language, j.german_stopword_ratio,
                    j.assistant_chat_file,
                    j.search_scope, j.location_key,
                    j.header_tagline,
                    j.potentially_remote,
                    dt.minutes AS drive_minutes, dt.source AS drive_source
                FROM jobs j
                LEFT JOIN job_descriptions jd ON jd.job_id = j.job_id
                LEFT JOIN cover_letters cl ON j.job_id = cl.job_id AND cl.generation_status = 1
                LEFT JOIN drive_times dt ON dt.city_key = j.location_key
                WHERE j.job_id = ?
            """, (job_id,))
            row = cur.fetchone()
            return SelectedJobRow(**dict(row)) if row else None

    def update_user_notes(self, job_id: int, notes: str | None) -> None:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE jobs SET user_notes = ? WHERE job_id = ?",
                (notes, job_id),
            )

    def save_assistant_chat_file(self, job_id: int, file_path: str | None) -> None:
        """Update or clear the assistant chat file path for a job."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE jobs SET assistant_chat_file = ? WHERE job_id = ?",
                (file_path, job_id),
            )

    def get_adjacent_job_ids(self, job_id: int) -> tuple[int | None, int | None]:
        with self._cursor() as cur:
            cur.execute("""
                SELECT job_id FROM jobs
                WHERE is_selected = 1
                ORDER BY cv_match_score DESC NULLS LAST, created_at DESC, job_id DESC
            """)
            ids = [row[0] for row in cur.fetchall()]
            if job_id not in ids:
                return None, None
            idx = ids.index(job_id)
            prev_id = ids[idx - 1] if idx > 0 else None
            next_id = ids[idx + 1] if idx < len(ids) - 1 else None
            return prev_id, next_id

    def get_all_jobs(
        self,
        sort_by: str = "listedAt",
        sort_dir: str = "desc",
        search: str = "",
        status: str = "",
        remote_filter: str = "",
        cl_ready: bool = False,
        date_from: str = "",
        date_to: str = "",
        exclude_companies: list[str] | None = None,
        include_companies: list[str] | None = None,
        limit: int = 50,
        offset: int = 0,
        keyword_filter: str = "",
        german_filter: str = "",
        min_match: float | None = None,
        max_match: float | None = None,
        apply_type: str = "",
        archetype_filter: str = "",
        prefilter_filter: str = "",
        size_filter: str = "",
        screened_filter: str = "",
        language_filter: str = "",
        selected_filter: str = "",
        scope: str = "local",
        max_drive_minutes: int | None = None,
        min_drive_minutes: int | None = None,
        potentially_remote_filter: str = "",
        include_expired: bool = True,
        secondary_sort_by: str | None = None,
        secondary_sort_dir: str = "asc",
        tertiary_sort_by: str | None = None,
        tertiary_sort_dir: str = "desc",
    ) -> tuple[list[SelectedJobRow], int]:
        """Return paginated scraped jobs (selected or not) with optional filters.

        Returns (rows, total_count).  description is omitted from list rows.
        """
        order_by = _build_order_by(
            sort_by, sort_dir, "listedAt",
            secondary_sort_by=secondary_sort_by,
            secondary_sort_dir=secondary_sort_dir,
            tertiary_sort_by=tertiary_sort_by,
            tertiary_sort_dir=tertiary_sort_dir,
        )

        conditions: list[str] = ["j.scraped = 1"]
        params: list = []
        if scope != "all":
            conditions.append("j.search_scope = ?")
            params.append(scope)

        if max_drive_minutes is not None:
            conditions.append("(dt.minutes IS NULL OR dt.minutes <= ?)")
            params.append(max_drive_minutes)

        if min_drive_minutes is not None:
            conditions.append("dt.minutes >= ?")
            params.append(min_drive_minutes)

        if min_match is not None:
            conditions.append("j.cv_match_score >= ?")
            params.append(min_match)

        if max_match is not None:
            conditions.append("j.cv_match_score <= ?")
            params.append(max_match)

        if search:
            conditions.append(
                "(LOWER(j.title) LIKE ? OR LOWER(j.company_name) LIKE ?"
                " OR CAST(j.job_id AS TEXT) = ?)"
            )
            like = f"%{search.lower()}%"
            params.extend([like, like, search.strip()])

        if status == "pending":
            conditions.append("(j.application_status IS NULL OR j.application_status = '')")
        elif status:
            conditions.append("j.application_status = ?")
            params.append(status)
        elif not include_expired:
            conditions.append("(j.application_status IS NULL OR j.application_status != 'expired')")

        if remote_filter == "1":
            conditions.append("j.workRemoteAllowed = 1")
        elif remote_filter == "-1":
            conditions.append("(j.workRemoteAllowed IS NULL OR j.workRemoteAllowed != 1)")

        if potentially_remote_filter == "1":
            conditions.append("j.potentially_remote = 1")
        elif potentially_remote_filter == "-1":
            conditions.append("(j.potentially_remote IS NULL OR j.potentially_remote = 0)")

        if apply_type == "easy":
            conditions.append("(j.applyMethod LIKE '%easyApplyUrl%' OR j.applyMethod LIKE '%OnsiteApply%')")
        elif apply_type == "company":
            conditions.append("(j.applyMethod IS NULL OR NOT (j.applyMethod LIKE '%easyApplyUrl%' OR j.applyMethod LIKE '%OnsiteApply%'))")

        if selected_filter == "0":
            conditions.append("j.is_selected = 0")
        elif selected_filter == "1":
            conditions.append("j.is_selected = 1")

        if cl_ready:
            conditions.append("cl.cover_letter_text IS NOT NULL")

        if date_from:
            conditions.append("j.created_at >= ?")
            params.append(date_from if len(date_from) > 10 else f"{date_from} 00:00:00")

        if date_to:
            conditions.append("j.created_at <= ?")
            params.append(date_to if len(date_to) > 10 else f"{date_to} 23:59:59")

        if include_companies:
            placeholders = ",".join("?" * len(include_companies))
            conditions.append(f"lower_u(j.company_name) IN ({placeholders})")
            params.extend(c.lower() for c in include_companies)
        elif exclude_companies:
            placeholders = ",".join("?" * len(exclude_companies))
            conditions.append(f"(j.company_name IS NULL OR lower_u(j.company_name) NOT IN ({placeholders}))")
            params.extend(c.lower() for c in exclude_companies)

        if keyword_filter:
            conditions.append("LOWER(j.search_keyword) = LOWER(?)")
            params.append(keyword_filter)

        if german_filter == "max_low":
            conditions.append("LOWER(j.german_requirement_level) IN ('none', 'low')")
        elif german_filter == "max_medium":
            conditions.append("LOWER(j.german_requirement_level) IN ('none', 'low', 'medium')")
        elif german_filter:
            conditions.append("LOWER(j.german_requirement_level) = LOWER(?)")
            params.append(german_filter)

        if archetype_filter == "unclassified":
            conditions.append("(j.archetype IS NULL OR j.archetype = '' OR j.archetype = 'none')")
        elif archetype_filter:
            conditions.append("UPPER(j.archetype) = UPPER(?)")
            params.append(archetype_filter)

        # Company size buckets, cut against the declared band (see _SIZE_BUCKETS).
        # size_filter is a comma-separated list: "large,enterprise,global".
        size_sql = size_condition(size_filter)
        if size_sql:
            conditions.append(size_sql)

        if prefilter_filter == "only":
            conditions.append("j.prefilter_reason IS NOT NULL")
        elif prefilter_filter == "hide":
            conditions.append("j.prefilter_reason IS NULL")
        elif prefilter_filter.startswith(PREFILTER_REASON_PREFIX):
            # "reason:<text>" narrows to one rule, so you can see exactly what a
            # single deny word caught before deciding to keep or drop it.
            conditions.append("j.prefilter_reason = ?")
            params.append(prefilter_filter[len(PREFILTER_REASON_PREFIX):])

        if screened_filter == "unscreened":
            conditions.append("j.cv_match_score IS NULL")
            if not prefilter_filter:
                conditions.append("j.prefilter_reason IS NULL")
        elif screened_filter == "screened":
            conditions.append("j.cv_match_score IS NOT NULL")

        if language_filter:
            conditions.append("j.detected_language = ?")
            params.append(language_filter)

        where = " AND ".join(conditions)

        with self._cursor() as cur:
            cl_join = "LEFT JOIN cover_letters cl ON j.job_id = cl.job_id AND cl.generation_status = 1"
            count_join = cl_join if cl_ready else ""
            dt_join = (
                "LEFT JOIN drive_times dt ON dt.city_key = j.location_key"
                if (max_drive_minutes is not None or min_drive_minutes is not None)
                else ""
            )
            cur.execute(f"""
                SELECT COUNT(*) FROM jobs j
                {count_join}
                {dt_join}
                WHERE {where}
            """, params)
            total: int = cur.fetchone()[0]

            cur.execute(f"""
                SELECT
                    j.job_id, j.title, j.company_name, j.formattedLocation,
                    j.jobPostingUrl, j.workRemoteAllowed,
                    NULL as description,
                    j.application_status, j.applied_at,
                    j.cv_match_score, j.german_requirement_level, j.is_selected,
                    j.screening_reasoning,
                    CASE WHEN cl.cover_letter_text IS NOT NULL THEN 'yes' ELSE NULL END
                        as cover_letter_text,
                    cl.generation_date, cl.generation_status,
                    j.user_cl_approved, j.created_at, j.search_keyword,
                    j.user_notes, j.applyMethod, j.archetype, j.prefilter_reason,
                    j.company_staff_count, j.formattedIndustries,
                    j.company_staff_range_start, j.company_staff_range_end,
                    j.recruiter_message, j.recruiter_message_kind,
                    j.recruiter_message_at,
                    j.detected_language, j.german_stopword_ratio,
                    j.assistant_chat_file,
                    j.search_scope, j.location_key,
                    j.potentially_remote,
                    dt.minutes AS drive_minutes, dt.source AS drive_source
                FROM jobs j
                {cl_join}
                LEFT JOIN drive_times dt ON dt.city_key = j.location_key
                WHERE {where}
                ORDER BY {order_by}
                LIMIT ? OFFSET ?
            """, params + [limit, offset])
            return [SelectedJobRow(**dict(row)) for row in cur.fetchall()], total

    # ------------------------------------------------------------------
    # Company size backfill
    # ------------------------------------------------------------------

    def get_companies_missing_size_band(self, limit: int | None = None) -> list[dict]:
        """Companies whose jobs predate the size band being captured.

        Grouped by universalName because that is what the company endpoint is
        keyed on: one request fills in every job row for that company. Biggest
        first, so an interrupted run has already fixed the companies that
        appear most often in the lists.
        """
        sql = """
            SELECT company_universal_name AS universal_name,
                   MIN(company_name) AS company_name,
                   COUNT(*) AS job_count
            FROM jobs
            WHERE company_universal_name IS NOT NULL
              AND company_universal_name <> ''
              AND company_staff_range_start IS NULL
              AND company_staff_range_end IS NULL
            GROUP BY company_universal_name
            ORDER BY job_count DESC, company_universal_name
        """
        params: list = []
        if limit is not None and limit > 0:
            sql += " LIMIT ?"
            params.append(limit)
        with self._cursor() as cur:
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]

    def save_company_size(self, universal_name: str, staff_count: int | None,
                          range_start: int | None, range_end: int | None) -> int:
        """Write one company's size onto every job row it owns.

        ``updated_at`` is deliberately left alone: the job posting was not
        re-fetched, only the company behind it, and that column is what tells
        us when a job's own details last changed.

        The member count is refreshed too, since the same response carries a
        current one — job rows scraped on different days had already drifted
        apart (gategroup held both 2,394 and 2,457). COALESCE keeps whatever
        was there if this response omits it.
        """
        with self._cursor() as cur:
            cur.execute("""
                UPDATE jobs SET
                    company_staff_range_start = ?,
                    company_staff_range_end = ?,
                    company_staff_count = COALESCE(?, company_staff_count)
                WHERE company_universal_name = ?
            """, (range_start, range_end, staff_count, universal_name))
            return cur.rowcount

    def count_jobs_without_size_band(self) -> int:
        with self._cursor() as cur:
            cur.execute("""
                SELECT COUNT(*) FROM jobs
                WHERE company_staff_range_start IS NULL
                  AND company_staff_range_end IS NULL
            """)
            return int(cur.fetchone()[0])

    # ------------------------------------------------------------------
    # Batch screening
    # ------------------------------------------------------------------

    def create_batch_job(self, provider_job_name: str, stage: str,
                         job_ids: list[int]) -> int:
        """Record a submitted batch and mark its jobs as in flight."""
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO batch_jobs (provider_job_name, stage, request_count, state) "
                "VALUES (?, ?, ?, 'submitted')",
                (provider_job_name, stage, len(job_ids)),
            )
            batch_id = int(cur.lastrowid)
            cur.executemany(
                "UPDATE jobs SET batch_job_id = ? WHERE job_id = ?",
                [(batch_id, jid) for jid in job_ids],
            )
        return batch_id

    def get_open_batch_jobs(self) -> list[dict]:
        with self._cursor() as cur:
            cur.execute("""
                SELECT id, provider_job_name, stage, request_count, state,
                       submitted_at, collected_count,
                       CAST((julianday('now') - julianday(submitted_at)) * 24 AS REAL) AS age_hours
                FROM batch_jobs
                WHERE state = 'submitted'
                ORDER BY submitted_at
            """)
            return [dict(r) for r in cur.fetchall()]

    def get_recent_batch_jobs(self, limit: int = 20) -> list[dict]:
        with self._cursor() as cur:
            # Age freezes once the batch finishes: measure to completed_at when
            # set, else to now. Otherwise a collected batch's age keeps climbing
            # forever even though nothing more will happen to it.
            cur.execute("""
                SELECT id, provider_job_name, stage, request_count, state,
                       submitted_at, completed_at, collected_count, error_message,
                       CAST((julianday(COALESCE(completed_at, 'now')) - julianday(submitted_at)) * 24 AS REAL) AS age_hours
                FROM batch_jobs
                ORDER BY submitted_at DESC
                LIMIT ?
            """, (limit,))
            return [dict(r) for r in cur.fetchall()]

    def get_batch_job_ids(self, batch_id: int) -> list[int]:
        with self._cursor() as cur:
            cur.execute("SELECT job_id FROM jobs WHERE batch_job_id = ?", (batch_id,))
            return [r[0] for r in cur.fetchall()]

    def job_belongs_to_batch(self, job_id: int, batch_id: int) -> bool:
        """True when the job still points at this batch.

        This is the ordering guarantee for the whole batch design: a result is
        only written if the job has not since been abandoned or re-submitted,
        so a late arrival can never overwrite a fresher answer.
        """
        with self._cursor() as cur:
            cur.execute("SELECT batch_job_id FROM jobs WHERE job_id = ?", (job_id,))
            row = cur.fetchone()
            return row is not None and row[0] == batch_id

    def claim_batch_result(self, job_id: int, batch_id: int) -> bool:
        """Take exclusive ownership of one batch response, atomically.

        Reading ``job_belongs_to_batch`` and then clearing the link is two
        statements, so two collectors polling the same finished batch can both
        pass the check and both write the same row. Folding the check into the
        UPDATE's WHERE clause makes the claim indivisible: exactly one caller
        sees rowcount 1, and everyone else knows to discard its copy.

        The link is dropped as part of claiming, so a caller that then fails to
        parse the response must mark the job as an error (or leave it pending)
        rather than assume it is still in flight.
        """
        with self._cursor() as cur:
            cur.execute(
                "UPDATE jobs SET batch_job_id = NULL "
                "WHERE job_id = ? AND batch_job_id = ?",
                (job_id, batch_id),
            )
            return cur.rowcount == 1

    def clear_batch_link(self, job_ids: list[int]) -> None:
        """Release jobs from a batch so the normal screening path can take them."""
        with self._cursor() as cur:
            cur.executemany(
                "UPDATE jobs SET batch_job_id = NULL WHERE job_id = ?",
                [(jid,) for jid in job_ids],
            )

    def finish_batch_job(self, batch_id: int, state: str, collected: int = 0,
                         error_message: str | None = None) -> None:
        """Close a batch, adding to its collected count rather than replacing it.

        Two collectors that split a batch between them each report only their
        own share. Overwriting would leave whichever finished last on record,
        which reads as "half the results vanished" when in fact both halves
        were written.
        """
        with self._cursor() as cur:
            cur.execute(
                "UPDATE batch_jobs SET state = ?, "
                "collected_count = COALESCE(collected_count, 0) + ?, "
                "error_message = ?, completed_at = CURRENT_TIMESTAMP WHERE id = ?",
                (state, collected, error_message, batch_id),
            )

    def abandon_batch_job(self, batch_id: int) -> int:
        """Give up on a batch and release its jobs for immediate screening.

        Any result that arrives later is discarded, because job_belongs_to_batch
        will no longer match.
        """
        job_ids = self.get_batch_job_ids(batch_id)
        self.clear_batch_link(job_ids)
        self.finish_batch_job(batch_id, "abandoned", error_message="abandoned by user")
        return len(job_ids)

    def get_archetype_counts(self, selected_only: bool = False) -> list[dict]:
        """Return per-archetype counts for the stats page and filter dropdowns.

        Ordered A..F, then unclassified. Jobs screened before archetypes
        existed have a NULL archetype and are grouped under "none".
        """
        where = "WHERE is_selected = 1" if selected_only else ""
        with self._cursor() as cur:
            cur.execute(f"""
                SELECT
                    COALESCE(NULLIF(archetype, ''), 'none') AS archetype,
                    COUNT(*) AS total,
                    SUM(CASE WHEN is_selected = 1 THEN 1 ELSE 0 END) AS selected,
                    SUM(CASE WHEN application_status = 'applied' THEN 1 ELSE 0 END) AS applied
                FROM jobs
                {where}
                GROUP BY 1
            """)
            rows = {r[0]: {"archetype": r[0], "total": r[1],
                           "selected": r[2] or 0, "applied": r[3] or 0}
                    for r in cur.fetchall()}
        ordered = [rows[a] for a in ARCHETYPES if a in rows and a != "none"]
        ordered.extend(r for k, r in rows.items() if k not in ARCHETYPES)
        if "none" in rows:
            ordered.append(rows["none"])
        for row in ordered:
            row["label"] = ARCHETYPE_LABELS.get(row["archetype"], row["archetype"])
        return ordered

    def get_distinct_keywords(self) -> list[str]:
        """Return a sorted list of all distinct search keywords present in the database."""
        with self._cursor() as cur:
            cur.execute("""
                SELECT DISTINCT search_keyword 
                FROM jobs 
                WHERE search_keyword IS NOT NULL AND search_keyword != '' 
                ORDER BY search_keyword ASC
            """)
            return [row[0] for row in cur.fetchall()]

    def get_pending_jobs_for_cleaner(
        self,
        limit: int = 500,
        exclude_ids: set[int] | None = None,
        min_clean_interval_days: int = 3,
        order: str = "newest",
    ) -> list[dict]:
        """Return pending jobs to inspect for expired status.

        Jobs checked within the last ``min_clean_interval_days`` are skipped.

        ``order`` matters more than it looks. A sweep of the current backlog
        takes longer than the runtime budget allows, so every run is cut off
        part-way — and with a fixed order it is cut off at the same place every
        time. Newest-first leaves the oldest postings, the ones most likely to
        have actually expired, permanently at the back of the queue.
        See CLEAN_ORDERS for what each value is for.
        """
        clause = CLEAN_ORDERS.get(order, CLEAN_ORDERS["newest"])

        conditions = [
            "(application_status IS NULL OR application_status = 'to_apply')",
            f"(last_cleaned_at IS NULL OR last_cleaned_at < datetime('now', '-{int(min_clean_interval_days)} days'))",
        ]
        if clause.only_selected:
            conditions.append("is_selected = 1")

        params: list = []
        if exclude_ids:
            placeholders = ",".join("?" * len(exclude_ids))
            conditions.append(f"job_id NOT IN ({placeholders})")
            params.extend(exclude_ids)
        params.append(limit)

        sql = f"""
            SELECT job_id, jobPostingUrl
            FROM jobs
            WHERE {" AND ".join(conditions)}
            ORDER BY {clause.sql}
            LIMIT ?
        """
        with self._cursor() as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]

    def count_jobs_pending_clean(self, min_clean_interval_days: int = 3) -> int:
        """How many jobs the cleaner would consider right now.

        Shown next to the order picker: the sweep runs at roughly one to two
        seconds a job, so this number is what tells you whether a run can
        realistically reach the far end of the backlog.
        """
        with self._cursor() as cur:
            cur.execute(f"""
                SELECT COUNT(*) FROM jobs
                WHERE application_status IS NULL
                  AND (last_cleaned_at IS NULL
                       OR last_cleaned_at < datetime('now', '-{int(min_clean_interval_days)} days'))
            """)
            return int(cur.fetchone()[0])

    def mark_jobs_cleaned_batch(self, job_ids: list[int]) -> int:
        """Batch update last_cleaned_at = CURRENT_TIMESTAMP for specified job_ids."""
        if not job_ids:
            return 0
        with self._cursor() as cur:
            placeholders = ",".join("?" * len(job_ids))
            cur.execute(
                f"UPDATE jobs SET last_cleaned_at = CURRENT_TIMESTAMP WHERE job_id IN ({placeholders})",
                job_ids,
            )
            return cur.rowcount

    def mark_jobs_expired_batch(self, job_ids: list[int]) -> int:
        """Batch update application_status = 'expired' and last_cleaned_at = CURRENT_TIMESTAMP for specified job_ids."""
        if not job_ids:
            return 0
        with self._cursor() as cur:
            placeholders = ",".join("?" * len(job_ids))
            cur.execute(
                f"UPDATE jobs SET application_status = 'expired', last_cleaned_at = CURRENT_TIMESTAMP WHERE job_id IN ({placeholders})",
                job_ids,
            )
            return cur.rowcount

    def reset_all_pipeline_errors(self) -> dict[str, int]:
        """Clear all detail, screening, and cover letter pipeline errors."""
        return {
            "details": self.reset_detail_errors(),
            "screening": self.reset_screening_errors(),
            "cover_letter": self.purge_cover_letter_errors(),
        }

    # -----------------------------------------------------------------------
    # Skill Extraction & Gap Analytics
    # -----------------------------------------------------------------------

    def index_job_skills(self, job_id: int, skills: Iterable[str], source: str = "extracted") -> int:
        """Insert skills for a job, ignoring duplicates. Returns count of inserted skills."""
        if not skills:
            return 0
        rows = [(job_id, s.strip(), source) for s in skills if s.strip()]
        if not rows:
            return 0
        with self._cursor() as cur:
            cur.executemany(
                "INSERT OR IGNORE INTO job_skills (job_id, skill_name, source) VALUES (?, ?, ?)",
                rows,
            )
            return cur.rowcount

    def index_jobs_skills_batch(self, batch_skills: list[tuple[int, str, str]]) -> int:
        """Batch insert (job_id, skill_name, source) tuples efficiently."""
        if not batch_skills:
            return 0
        with self._cursor() as cur:
            cur.executemany(
                "INSERT OR IGNORE INTO job_skills (job_id, skill_name, source) VALUES (?, ?, ?)",
                batch_skills,
            )
            return cur.rowcount

    def get_skills_for_job(self, job_id: int) -> list[str]:
        """Return list of skill names extracted for a given job_id."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT skill_name FROM job_skills WHERE job_id = ? ORDER BY skill_name ASC",
                (job_id,),
            )
            return [row[0] for row in cur.fetchall()]

    def get_skills_for_jobs_batch(self, job_ids: list[int]) -> dict[int, list[str]]:
        """Return mapping of job_id -> list of skills for multiple jobs."""
        if not job_ids:
            return {}
        result: dict[int, list[str]] = {jid: [] for jid in job_ids}
        with self._cursor() as cur:
            placeholders = ",".join("?" * len(job_ids))
            cur.execute(
                f"SELECT job_id, skill_name FROM job_skills WHERE job_id IN ({placeholders}) ORDER BY skill_name ASC",
                job_ids,
            )
            for row in cur.fetchall():
                result[row[0]].append(row[1])
        return result

    def get_skill_stats(
        self,
        days: int | None = None,
        search_keyword: str | None = None,
        min_frequency: int = 1,
    ) -> dict[str, Any]:
        """
        Aggregate skill demand statistics across applied vs. skipped vs. all jobs.
        Returns a dict with overall baseline totals and a list of skill breakdown records.
        """
        with self._cursor() as cur:
            where_clauses = ["j.scraped = 1"]
            params: list[Any] = []

            if days:
                where_clauses.append(f"j.created_at >= datetime('now', '-{int(days)} days')")
            if search_keyword:
                where_clauses.append("j.search_keyword = ?")
                params.append(search_keyword)

            where_sql = " AND ".join(where_clauses)

            cur.execute(f"""
                SELECT 
                    COUNT(*) as total_jobs,
                    SUM(CASE WHEN application_status = 'applied' THEN 1 ELSE 0 END) as total_applied,
                    SUM(CASE WHEN application_status = 'skipped' THEN 1 ELSE 0 END) as total_skipped
                FROM jobs j
                WHERE {where_sql}
            """, params)
            base_row = cur.fetchone()
            total_jobs = int(base_row[0] or 0)
            total_applied = int(base_row[1] or 0)
            total_skipped = int(base_row[2] or 0)

            cur.execute(f"""
                SELECT 
                    js.skill_name,
                    COUNT(DISTINCT j.job_id) as all_count,
                    SUM(CASE WHEN j.application_status = 'applied' THEN 1 ELSE 0 END) as applied_count,
                    SUM(CASE WHEN j.application_status = 'skipped' THEN 1 ELSE 0 END) as skipped_count,
                    COUNT(DISTINCT j.company_name) as company_count
                FROM job_skills js
                JOIN jobs j ON js.job_id = j.job_id
                WHERE {where_sql}
                GROUP BY js.skill_name
                HAVING all_count >= ?
                ORDER BY all_count DESC
            """, params + [min_frequency])

            skills_list = []
            for r in cur.fetchall():
                all_c = int(r["all_count"])
                app_c = int(r["applied_count"] or 0)
                skip_c = int(r["skipped_count"] or 0)
                comp_c = int(r["company_count"] or 0)
                skills_list.append({
                    "skill_name": r["skill_name"],
                    "all_count": all_c,
                    "all_pct": (all_c / total_jobs * 100.0) if total_jobs > 0 else 0.0,
                    "applied_count": app_c,
                    "applied_pct": (app_c / total_applied * 100.0) if total_applied > 0 else 0.0,
                    "skipped_count": skip_c,
                    "skipped_pct": (skip_c / total_skipped * 100.0) if total_skipped > 0 else 0.0,
                    "gap": ((skip_c / total_skipped * 100.0) - (app_c / total_applied * 100.0)) if (total_skipped > 0 and total_applied > 0) else 0.0,
                    "company_count": comp_c,
                })

            return {
                "total_jobs": total_jobs,
                "total_applied": total_applied,
                "total_skipped": total_skipped,
                "skills": skills_list,
            }

    def get_skill_time_series(self, skill_name: str) -> list[dict[str, Any]]:
        """Return monthly timeline of skill demand in market, applied, and skipped jobs."""
        with self._cursor() as cur:
            cur.execute("""
                SELECT 
                    substr(created_at, 1, 7) as month,
                    COUNT(*) as total_jobs,
                    SUM(CASE WHEN application_status = 'applied' THEN 1 ELSE 0 END) as total_applied,
                    SUM(CASE WHEN application_status = 'skipped' THEN 1 ELSE 0 END) as total_skipped
                FROM jobs
                WHERE scraped = 1 AND created_at IS NOT NULL
                GROUP BY month
                ORDER BY month ASC
            """)
            baselines = {
                r["month"]: (int(r["total_jobs"] or 0), int(r["total_applied"] or 0), int(r["total_skipped"] or 0))
                for r in cur.fetchall()
            }

            cur.execute("""
                SELECT 
                    substr(j.created_at, 1, 7) as month,
                    COUNT(DISTINCT j.job_id) as market_count,
                    SUM(CASE WHEN j.application_status = 'applied' THEN 1 ELSE 0 END) as applied_count,
                    SUM(CASE WHEN j.application_status = 'skipped' THEN 1 ELSE 0 END) as skipped_count
                FROM job_skills js
                JOIN jobs j ON js.job_id = j.job_id
                WHERE js.skill_name = ? AND j.created_at IS NOT NULL
                GROUP BY month
                ORDER BY month ASC
            """, (skill_name,))
            skill_by_month = {r["month"]: r for r in cur.fetchall()}

            result = []
            for month, (tot_jobs, tot_app, tot_skip) in baselines.items():
                r = skill_by_month.get(month)
                m_count = int(r["market_count"]) if r else 0
                a_count = int(r["applied_count"]) if r else 0
                s_count = int(r["skipped_count"]) if r else 0
                result.append({
                    "month": month,
                    "market_count": m_count,
                    "applied_count": a_count,
                    "skipped_count": s_count,
                    "market_pct": round((m_count / tot_jobs * 100.0), 2) if tot_jobs > 0 else 0.0,
                    "applied_pct": round((a_count / tot_app * 100.0), 2) if tot_app > 0 else 0.0,
                    "skipped_pct": round((s_count / tot_skip * 100.0), 2) if tot_skip > 0 else 0.0,
                    "total_jobs": tot_jobs,
                    "total_applied": tot_app,
                    "total_skipped": tot_skip,
                })
            return result

    def get_jobs_for_skill(
        self,
        skill_name: str,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return jobs requiring a specific skill for drilldown modal."""
        with self._cursor() as cur:
            where_sql = "js.skill_name = ?"
            params: list[Any] = [skill_name]
            if status:
                where_sql += " AND j.application_status = ?"
                params.append(status)

            cur.execute(f"""
                SELECT 
                    j.job_id, j.title, j.company_name, j.formattedLocation,
                    j.application_status, j.cv_match_score, j.created_at,
                    substr(COALESCE(jd.description, j.description), 1, 250) as snippet
                FROM job_skills js
                JOIN jobs j ON js.job_id = j.job_id
                LEFT JOIN job_descriptions jd ON jd.job_id = j.job_id
                WHERE {where_sql}
                ORDER BY j.created_at DESC
                LIMIT ?
            """, params + [limit])
            return [dict(r) for r in cur.fetchall()]

    def get_unindexed_skill_jobs(self, limit: int | None = None) -> list[tuple[int, str | None, str | None, str | None]]:
        """Return (job_id, company_name, description, skillsDescription) for jobs not yet indexed in job_skills."""
        with self._cursor() as cur:
            limit_clause = f"LIMIT {int(limit)}" if limit else ""
            cur.execute(f"""
                SELECT j.job_id, j.company_name, COALESCE(jd.description, j.description) as description, j.skillsDescription
                FROM jobs j
                LEFT JOIN job_descriptions jd ON jd.job_id = j.job_id
                LEFT JOIN (SELECT DISTINCT job_id FROM job_skills) js ON j.job_id = js.job_id
                WHERE j.scraped = 1 
                  AND (jd.description IS NOT NULL OR j.description IS NOT NULL OR j.skillsDescription IS NOT NULL)
                  AND js.job_id IS NULL
                ORDER BY j.job_id DESC
                {limit_clause}
            """)
            return [(r[0], r[1], r[2], r[3]) for r in cur.fetchall()]

    def backfill_potentially_remote(self, batch_size: int = 1000) -> int:
        """Scan all scraped jobs and populate potentially_remote based on text heuristics."""
        with self._cursor() as cur:
            cur.execute("""
                SELECT j.job_id, j.title, COALESCE(jd.description, j.description) as description
                FROM jobs j
                LEFT JOIN job_descriptions jd ON jd.job_id = j.job_id
                WHERE j.scraped = 1
            """)
            rows = cur.fetchall()

        updates: list[tuple[int, int]] = []
        for row in rows:
            jid = row["job_id"]
            is_pot = 1 if is_potentially_remote(row["title"], row["description"]) else 0
            updates.append((is_pot, jid))

        total_updated = 0
        with self._cursor() as cur:
            for i in range(0, len(updates), batch_size):
                chunk = updates[i:i + batch_size]
                cur.executemany("UPDATE jobs SET potentially_remote = ? WHERE job_id = ?", chunk)
                total_updated += len(chunk)

        logger.info("Backfilled potentially_remote for {} jobs", total_updated)
        return total_updated

    def close(self) -> None:
        if hasattr(self._local, "conn") and self._local.conn:
            try:
                self._local.conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except Exception:
                pass
            self._local.conn.close()
            self._local.conn = None
