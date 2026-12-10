from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


# ---------------------------------------------------------------------------
# Sub-models
# ---------------------------------------------------------------------------

class LocationConfig(BaseModel):
    geo_id: str
    name: str
    work_type: str | None = None  # "remote" | "onsite" | "hybrid" | None = any
    # "local" jobs are auto-screened and listed in the main views; "wide" jobs
    # come from search.wide and are listed separately. Set by the search
    # worker, not in config.yaml.
    scope: str = "local"


class RateLimitConfig(BaseModel):
    requests_per_minute: int = 30
    delay_between_requests: float = 2.0
    max_retries: int = 3
    idle_cycle_delay: float = 60.0  # seconds to wait after a full cycle with 0 new jobs


class KeywordConfig(BaseModel):
    """A single search term with its polling cadence and pagination depth.

    tier controls how often the term is searched: a term is included in cycle N
    only when N % tier == 0. tier 1 = every cycle, tier 2 = every second cycle,
    and so on. max_pages overrides SearchConfig.max_pages for this term only.
    """

    term: str
    tier: int = Field(default=1, ge=1)
    max_pages: int | None = None


# Title tokens marking a role as AI/data flavoured. Used by exclude_unless_ai.
_DEFAULT_AI_SIGNAL = [
    "ai", "ml", "genai", "llm", "nlp", "agentic", "artificial", "machine learning",
    "data", "analytics", "scientist", "mlops",
]


class TitleFilterConfig(BaseModel):
    require_any: list[str] = []  # at least one must match (word-boundary, case-insensitive); empty = disabled
    exclude_any: list[str] = []  # any match rejects the title outright
    exclude_unless_ai: list[str] = []  # rejects only when the title has no AI/data signal
    # German role nouns that satisfy require_any even when glued to the end of a
    # compound: "entwickler" here means "Softwareentwickler" passes the gate.
    # Deliberately NOT the whole require_any list, because a suffix match on a
    # short term is dangerous ("ki" would fire on Helsinki, "ai" on Dubai).
    require_any_compound: list[str] = []
    ai_signal: list[str] = Field(default_factory=lambda: list(_DEFAULT_AI_SIGNAL))


class PrefilterConfig(BaseModel):
    """Deterministic checks applied after the detail fetch, before screening."""

    enabled: bool = True
    allowed_employment_status: list[str] = Field(default_factory=list)
    excluded_experience_levels: list[str] = ["Internship"]
    reject_fluent_german: bool = True


def _coerce_keyword_list(value: Any) -> Any:
    """Accept plain strings as well as mappings, so older configs keep working."""
    if not isinstance(value, list):
        return value
    return [{"term": v} if isinstance(v, str) else v for v in value]


class WideSearchConfig(BaseModel):
    """A second, broader search whose jobs are kept apart from the local ones.

    Jobs found here are stored with search_scope='wide': details, language
    detection and drive-time lookup run as usual. When auto_screen is False
    they are screened only on demand from the Web UI; when auto_screen is True,
    wide jobs discovered today that pass the auto_screen filters are queued for
    automated screening alongside local jobs. They remain listed on their own
    page in the Web UI. A job the local search also finds belongs to the local
    scope.
    """

    enabled: bool = False
    auto_screen: bool = False
    geo_id: str = "101282230"  # Germany
    name: str = "Germany"
    keywords: list[KeywordConfig] = []
    max_pages: int = 3  # default per term; a term's own max_pages still wins

    @field_validator("keywords", mode="before")
    @classmethod
    def _coerce_keywords(cls, value: Any) -> Any:
        return _coerce_keyword_list(value)


class SearchConfig(BaseModel):
    keywords: list[KeywordConfig]
    locations: list[LocationConfig]
    rate_limits: RateLimitConfig = Field(default_factory=RateLimitConfig)
    max_pages: int = 5  # pages of 100 results each, per keyword+location
    # Stop paging a term after this many pages in a row with nothing new.
    # Results are newest first, so on a daily run that point is where
    # yesterday's intake begins. Raise it for a one-off backfill, which has to
    # page past known jobs to reach older ones.
    stop_after_empty_pages: int = Field(default=3, ge=1)
    title_filter: TitleFilterConfig = Field(default_factory=TitleFilterConfig)
    prefilter: PrefilterConfig = Field(default_factory=PrefilterConfig)
    blocked_companies: list[str] = []  # company names to skip entirely (case-insensitive)
    wide: WideSearchConfig = Field(default_factory=WideSearchConfig)

    @field_validator("keywords", mode="before")
    @classmethod
    def _coerce_keywords(cls, value: Any) -> Any:
        return _coerce_keyword_list(value)


class ScreeningModelConfig(BaseModel):
    path: str = "data/models/gemma-4-E4B-it-UD-Q4_K_XL.gguf"
    n_gpu_layers: int = -1      # -1 = all layers on GPU
    n_ctx: int = 4096
    max_new_tokens: int = 512
    temperature: float = 0.1


class ScreeningCriteriaConfig(BaseModel):
    min_cv_match_score: float = 0.65
    max_german_level: str = "low"
    # Optional per-role-family override of min_cv_match_score, keyed by
    # archetype letter. Empty means every family uses the single global bar.
    min_cv_match_score_by_archetype: dict[str, float] = Field(default_factory=dict)


class GeminiScreeningConfig(BaseModel):
    model: str = "gemini-3.5-flash-lite-preview"  # verify exact ID at ai.google.dev/gemini-api/docs/models
    temperature: float = 0.1
    # Fixed sampling seed, sent on every screening call. None leaves the API to
    # pick one per request, which is how the same advert scored 0.10 on one
    # pass and 0.20 on the next.
    seed: int | None = None
    # Covers the answer AND the model's own thinking: Gemini 3.x thinks by
    # default and bills those tokens here. The prompt asks for a quoted,
    # multi-part reasoning field before the score, which alone runs 300-400
    # tokens, so 512 left nothing for the JSON and answers arrived truncated.
    max_tokens: int = 2048
    requests_per_minute: int = 15         # per API key


class AutoScreenConfig(BaseModel):
    enabled: bool = True
    min_company_size: str = "mid"         # "mid" = 201+, "large" = 1001+, etc.
    allow_unknown_size: bool = False      # whether undisclosed company sizes auto-screen
    exclude_fully_german: bool = True     # exclude predominantly German ads from auto-screening
    german_ratio_threshold: float = 0.50   # German stopword ratio cutoff


class ScreeningConfig(BaseModel):
    backend: str = "local"                # "local" | "gemini"
    # auto routes on who is waiting: a scheduled run batches (nobody is
    # watching, so the 24h latency is free and the 50% saving is pure gain),
    # a manual run screens instantly.
    mode: str = "auto"                    # instant | batch | auto
    # Only applies to MANUAL runs under auto: a backlog too large to sit
    # through goes to batch even though you started it by hand.
    batch_threshold: int = 50
    batch_stale_after_hours: float = 36.0 # warn about a batch open longer than this
    # How often a running pipeline checks open batches and decides whether
    # enough new work has piled up to submit another one. Cheap: with no open
    # batches and nothing pending it is two indexed COUNT queries.
    batch_poll_minutes: float = 10.0
    model: ScreeningModelConfig = Field(default_factory=ScreeningModelConfig)
    gemini: GeminiScreeningConfig = Field(default_factory=GeminiScreeningConfig)
    criteria: ScreeningCriteriaConfig = Field(default_factory=ScreeningCriteriaConfig)
    auto_screen: AutoScreenConfig = Field(default_factory=AutoScreenConfig)


class CoverLetterRateLimitConfig(BaseModel):
    requests_per_minute: int = 15
    retry_delay: int = 60
    max_retries: int = 5


class CoverLetterConfig(BaseModel):
    mode: str = "auto"   # "auto" | "user_approval"
    model: str = "gemini-1.5-flash"
    temperature: float = 0.7
    max_tokens: int = 5000
    use_search_grounding: bool = True  # enable Google Search so Gemini can research the company
    rate_limits: CoverLetterRateLimitConfig = Field(default_factory=CoverLetterRateLimitConfig)


class RecruiterMessageConfig(BaseModel):
    """On-demand LinkedIn outreach drafts, generated from the Web UI job page.

    No worker, no queue and no rate limiter: this fires once when a button is
    pressed and somebody is watching the spinner, so it gets a small retry
    budget and no search grounding — a recruiter note is not worth a
    multi-second web search on top of the generation.
    """

    model: str = "gemini-4-hydrogen"
    temperature: float = 0.5
    max_tokens: int = 2048
    use_search_grounding: bool = False
    max_retries: int = 2
    retry_delay: int = 5
    # Hard ceilings per form. LinkedIn refuses a connection note over 300
    # characters outright, so that number is the platform's, not a preference.
    max_chars: dict[str, int] = Field(
        default_factory=lambda: {"note": 300, "inmail": 1500}
    )


class AssistantConfig(BaseModel):
    """On-demand AI application assistant for answering form questions."""

    model: str = "gemini-4-hydrogen"
    temperature: float = 0.5
    max_tokens: int = 2048
    chat_dir: str = "data/chats"


class SalaryResearchConfig(BaseModel):
    """On-demand grounded salary research for job postings."""

    model: str = "gemini-4-hydrogen"
    temperature: float = 0.2
    max_tokens: int = 4096
    chat_dir: str = "data/salary_chats"


class ConcurrencyConfig(BaseModel):
    max_search_workers: int = 2
    max_details_workers: int = 3
    max_screening_workers: int = 3
    max_cover_letter_workers: int = 3


class AuthConfig(BaseModel):
    """LinkedIn session persistence and interactive login behaviour."""

    session_file: str = "data/linkedin_session.json"
    interactive_timeout: int = 300   # seconds to wait for a 2FA approval
    validate_on_start: bool = True


class ScheduleConfig(BaseModel):
    pause_file: str = "data/schedule.paused"
    default_pause: str = "tomorrow_morning"   # 12h | tomorrow_morning | 24h | indefinite
    morning_resume_hour: int = 7


class ShutdownConditionsConfig(BaseModel):
    no_new_jobs_minutes: int = 30
    check_interval_seconds: int = 60


class ExecutionConfig(BaseModel):
    max_runtime_hours: int = 8
    lock_file: str = "data/runner.lock"
    lock_stale_after_minutes: int = 120
    # Batch collection has its own lock: it runs from the scheduled collect task,
    # from a run's startup, and from the web UI button, none of which hold the
    # runner lock. A collect pass is minutes at most, so it goes stale quickly.
    collect_lock_file: str = "data/collect.lock"
    collect_lock_stale_after_minutes: int = 30
    stop_file: str = "data/runner.stop"
    # Records which daily legs have completed today, so the logon catch-up
    # trigger can skip work the morning run already did.
    run_marker_file: str = "data/last_run.json"
    force_stop_grace_seconds: int = 30
    idle_drain_minutes: int = 2   # exit this soon after queues empty (non-search runs)
    shutdown_conditions: ShutdownConditionsConfig = Field(default_factory=ShutdownConditionsConfig)
    pickup_on_restart: bool = True
    checkpoint_interval_minutes: int = 5
    retry_errors_interval_minutes: int = 1  # 0 = disabled; retries errored jobs automatically


class BackupConfig(BaseModel):
    """Verified snapshots. See job_search.core.backup for the reasoning."""
    enabled: bool = True
    dir: str = "data/backups"
    # Three verified snapshots beat five unverified ones; what the count buys
    # is span, which is why the tiers matter more than the number.
    keep: int = 3
    tier_hours: tuple[int, ...] = (0, 12, 168)     # newest, ~12h old, ~1 week old
    # Optional path in a synced folder. A stable filename gives you the sync
    # provider's own version history, off this machine.
    offsite_path: str = ""
    # Interactive edits (apply/skip/notes/approvals) are snapshotted once the
    # user stops clicking, not once per click.
    idle_seconds: float = 120.0
    max_interval_seconds: float = 1800.0
    # ...and no more often than this. Every pause in an editing session used to
    # trigger a full VACUUM: eleven snapshots and ~3GB written per browsing
    # hour. Nothing is lost by waiting — a snapshot copies the whole database,
    # so the next one covers everything the skipped one would have.
    min_interval_seconds: float = 900.0


class CleanerConfig(BaseModel):
    """Expiry sweep. See database.CLEAN_ORDERS for what the orders mean."""
    # Scheduled runs get the fair rotation: nobody is watching to alternate,
    # and a fixed order truncated at the same place every week is what left
    # thousands of old postings unchecked.
    order: str = "least_checked"
    # Bounds a SCHEDULED sweep only. The Sunday clean shares the machine with
    # the daily scrape and screen legs, and a sweep that runs into them is
    # what made this necessary. An on-demand sweep gets no bound at all:
    # you started it deliberately, nothing is queued behind it, and stopping
    # half way only means checking the same postings again next time.
    scheduled_max_runtime_hours: float = 2.0


class DatabaseConfig(BaseModel):
    path: str = "data/jobs.db"
    # Every open runs migrations, so every open is a write. Checking first is
    # what stops a damaged file quietly accumulating more damage.
    check_integrity_on_open: bool = True


class LoggingConfig(BaseModel):
    level: str = "INFO"
    file: str = "logs/job_search.log"


class WebUIConfig(BaseModel):
    auto_start: bool = True
    host: str = "127.0.0.1"
    port: int = 5000


class ExportConfig(BaseModel):
    output_dir: str = "data/export"
    pdf_dir: str = "data/export"


class DriveTimeConfig(BaseModel):
    """Approximate driving time from home to a job's city.

    Geocoding uses OpenStreetMap Nominatim and routing the public OSRM server.
    Both are free and keyless; results are cached per city in jobs.db, so each
    city costs two requests once.
    """

    enabled: bool = True
    origin: str = "Bad Nauheim, Germany"
    # OSRM reports free-flow time; real trips run longer.
    traffic_factor: float = 1.05
    # Nominatim's usage policy requires an identifying User-Agent.
    user_agent: str = "ai-assisted-job-search-tool/1.0 (personal use)"
    nominatim_url: str = "https://nominatim.openstreetmap.org/search"
    osrm_url: str = "https://router.project-osrm.org/route/v1/driving"
    timeout_seconds: float = 15.0
    # Cities to resolve at the start of a details stage. Nominatim allows one
    # request per second, so this keeps a backlog from stalling a run.
    backfill_per_run: int = 50


class Config(BaseModel):
    search: SearchConfig
    auth: AuthConfig = Field(default_factory=AuthConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    screening: ScreeningConfig = Field(default_factory=ScreeningConfig)
    cover_letter: CoverLetterConfig = Field(default_factory=CoverLetterConfig)
    recruiter_message: RecruiterMessageConfig = Field(default_factory=RecruiterMessageConfig)
    assistant: AssistantConfig = Field(default_factory=AssistantConfig)
    salary_research: SalaryResearchConfig = Field(default_factory=SalaryResearchConfig)
    concurrency: ConcurrencyConfig = Field(default_factory=ConcurrencyConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    backup: BackupConfig = Field(default_factory=BackupConfig)
    cleaner: CleanerConfig = Field(default_factory=CleanerConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    web: WebUIConfig = Field(default_factory=WebUIConfig)
    export: ExportConfig = Field(default_factory=ExportConfig)
    drive_time: DriveTimeConfig = Field(default_factory=DriveTimeConfig)


# ---------------------------------------------------------------------------
# Secrets (from .env)
# ---------------------------------------------------------------------------

class Secrets(BaseSettings):
    model_config = SettingsConfigDict(
        env_file="config/.env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    linkedin_username: str = ""
    linkedin_password: str = ""
    gemini_api_key_1: str = ""
    gemini_api_key_2: str = ""
    gemini_api_key_3: str = ""
    huggingface_token: str = ""
    serpapi_api_key: str = ""
    rapidapi_key: str = ""

    @property
    def gemini_api_keys(self) -> list[str]:
        return [k for k in [self.gemini_api_key_1, self.gemini_api_key_2, self.gemini_api_key_3] if k]


# ---------------------------------------------------------------------------
# Loaders
# ---------------------------------------------------------------------------

def _merge_filter_files(data: dict[str, Any], base_dir: Path) -> None:
    """Fold an external `search.filters_file` into the search config.

    The long title-filter keyword lists and the company block list are kept in
    their own document so config.yaml stays short. The referenced file supplies
    `title_filter` and/or `blocked_companies`; anything set inline in config.yaml
    still wins, so a one-off override does not require touching the shared file.
    """
    search = data.get("search")
    if not isinstance(search, dict):
        return
    ref = search.pop("filters_file", None)
    if not ref:
        return
    fpath = Path(ref)
    if not fpath.is_absolute():
        fpath = base_dir / fpath
    if not fpath.exists():
        raise FileNotFoundError(f"search.filters_file not found: {fpath}")
    with fpath.open(encoding="utf-8") as f:
        filters: dict[str, Any] = yaml.safe_load(f) or {}

    if "title_filter" in filters:
        merged = dict(filters.get("title_filter") or {})
        merged.update(search.get("title_filter") or {})  # inline overrides file
        search["title_filter"] = merged
    if "blocked_companies" in filters and "blocked_companies" not in search:
        search["blocked_companies"] = filters.get("blocked_companies") or []


def load_config(config_path: str = "config/config.yaml") -> Config:
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    with path.open(encoding="utf-8") as f:
        data: dict[str, Any] = yaml.safe_load(f)
    _merge_filter_files(data, path.parent)
    return Config.model_validate(data)


def load_secrets() -> Secrets:
    return Secrets()
