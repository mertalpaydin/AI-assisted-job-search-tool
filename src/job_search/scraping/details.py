from __future__ import annotations

import json
import queue
from pathlib import Path
from typing import Any

import requests
from loguru import logger

from job_search.core.config import Config
from job_search.core.database import (
    DatabaseManager,
    is_auto_screen_eligible,
    is_fully_remote,
    is_potentially_remote,
)
from job_search.core.prefilter import DetailsPrefilter
from job_search.core.state import ShutdownCoordinator
from job_search.scraping.auth import make_headers
from job_search.scraping.models import CompanyData, ParsedJobDetails
from job_search.utils import drive_time
from job_search.utils.drive_time import normalize_city
from job_search.utils.language import detect_language

class JobNotFoundError(Exception):
    """LinkedIn returned 404: the posting no longer exists."""

    def __init__(self, job_id: int) -> None:
        super().__init__(f"Job {job_id} returned 404 — no longer on LinkedIn")
        self.job_id = job_id


_DETAILS_URL = (
    "https://www.linkedin.com/voyager/api/jobs/jobPostings/{job_id}"
    "?decorationId=com.linkedin.voyager.deco.jobs.web.shared.WebFullJobPosting-65"
)

_COMPANY_TYPE_SUFFIX = "Company"

# Loaded once at import time from the Phase 0 discovery output
_MAPPINGS_PATH = Path("data/samples/field_mappings.json")


def _load_field_mappings() -> tuple[list[dict], list[dict]]:
    """Return (job_fields, company_fields) from field_mappings.json."""
    with _MAPPINGS_PATH.open(encoding="utf-8") as f:
        data = json.load(f)
    return data.get("job_fields", []), data.get("company_fields", [])


_JOB_FIELDS, _COMPANY_FIELDS = _load_field_mappings()


def _get_nested(obj: dict, dotpath: str) -> Any:
    """Walk a dot-separated path like 'data.description.text' into a dict."""
    for key in dotpath.split("."):
        if not isinstance(obj, dict) or key not in obj:
            return None
        obj = obj[key]
    return obj


def _extract_job_fields(response: dict) -> dict[str, Any]:
    """Extract all mapped job fields from the API response."""
    fields: dict[str, Any] = {}
    for mapping in _JOB_FIELDS:
        name = mapping["field_name"]
        path = mapping["json_path"]
        value = _get_nested(response, path)

        # description is a nested object — pull the plain text
        if name == "description" and isinstance(value, dict):
            value = value.get("text")

        if value is not None:
            fields[name] = value

    return fields


def _extract_company(response: dict) -> CompanyData | None:
    """Find the Company entry in the included array and extract its fields."""
    for item in response.get("included", []):
        item_type: str = item.get("$type", "")
        if not item_type.endswith(_COMPANY_TYPE_SUFFIX):
            continue
        company_urn: str | None = item.get("entityUrn")
        if not company_urn:
            continue

        company_fields: dict[str, Any] = {}
        for mapping in _COMPANY_FIELDS:
            name = mapping["field_name"]
            path = mapping["json_path"]
            # Company paths are relative to the item itself (no leading key)
            value = _get_nested(item, path)
            if value is not None:
                company_fields[name] = value

        # Always capture these even if not in mappings. (The mapped paths in
        # field_mappings.json are written as "included_company.<field>" but are
        # walked relative to the item, so none of them ever resolve — this loop
        # is what actually populates the company fields we use.)
        for key in ("name", "url", "staffCount", "staffCountRange", "universalName"):
            if key in item and key not in company_fields:
                company_fields[key] = item[key]

        return CompanyData(company_urn=company_urn, fields=company_fields)

    return None


def _staff_range(raw: Any) -> tuple[int | None, int | None]:
    """Split a staffCountRange object into (start, end).

    The top band omits ``end`` entirely rather than sending null — LinkedIn's
    10,001+ companies come back as ``{"start": 10001}`` — so a missing end
    means "no upper bound", not "unknown".
    """
    if not isinstance(raw, dict):
        return None, None

    def _int(value: Any) -> int | None:
        return value if isinstance(value, int) else None

    return _int(raw.get("start")), _int(raw.get("end"))


def _parse_details_response(job_id: int, response: dict) -> ParsedJobDetails:
    job_fields = _extract_job_fields(response)
    company = _extract_company(response)
    return ParsedJobDetails(job_id=job_id, job_fields=job_fields, company=company)


def fetch_job_details(
    session: requests.Session,
    job_id: int,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Fetch one job's full record from the Voyager API.

    Returns the job fields ready for DatabaseManager.update_job_details,
    including company size and detected ad language. Raises JobNotFoundError
    on 404 and RuntimeError on any other non-200 response. No filtering or
    database writes happen here; callers decide what to do with the result.
    """
    url = _DETAILS_URL.format(job_id=job_id)
    resp = session.get(url, headers=headers or make_headers(session), timeout=15)

    if resp.status_code == 404:
        raise JobNotFoundError(job_id)
    if resp.status_code != 200:
        raise RuntimeError(
            f"HTTP {resp.status_code} for job {job_id}: {resp.text}"
        )

    parsed = _parse_details_response(job_id, resp.json())
    fields = parsed.job_fields

    if parsed.company:
        cf = parsed.company.fields
        fields["company_name"] = cf.get("name")
        fields["company_url"] = cf.get("url")
        fields["company_staff_count"] = cf.get("staffCount")
        fields["company_universal_name"] = cf.get("universalName")

        # Two different numbers, and they disagree badly. staffCount is how
        # many LinkedIn members list the company as their employer;
        # staffCountRange is the band the company declares, which is what
        # its About page shows. gategroup declares 10,001+ and has 2,457
        # members. Keep both: the band is authoritative for size but
        # saturates at 10,001+, so the count is the only thing that
        # separates a 20k employer from a 700k one.
        start, end = _staff_range(cf.get("staffCountRange"))
        fields["company_staff_range_start"] = start
        fields["company_staff_range_end"] = end

    lang, ratio = detect_language(fields.get("description"))
    fields["detected_language"] = lang
    fields["german_stopword_ratio"] = ratio
    fields["location_key"] = normalize_city(fields.get("formattedLocation"))
    return fields


class DetailsWorker:
    """
    Pulls job IDs from the details queue, fetches full job data from the
    LinkedIn Voyager API, and saves everything to the database before pushing
    job IDs onto the screening queue.
    """

    def __init__(
        self,
        config: Config,
        session: requests.Session,
        db: DatabaseManager,
        shutdown: ShutdownCoordinator,
        details_queue: queue.Queue,
        screening_queue: queue.Queue,
        promoted_remote: set[int] | None = None,
    ) -> None:
        self._config = config
        # Wide-search jobs this run moved to the local scope for being remote.
        # Shared with the coordinator, which batch-screens them at the end of
        # a run that has no screening stage of its own.
        self._promoted_remote = promoted_remote if promoted_remote is not None else set()
        self._session = session
        self._headers = make_headers(session)
        self._db = db
        self._shutdown = shutdown
        self._details_queue = details_queue
        self._screening_queue = screening_queue
        self._max_errors = 10
        self._error_count = 0
        # Geo IDs configured as remote-only — jobs from these geos that come
        # back non-remote are discarded before reaching the screening queue.
        self._remote_geo_ids: frozenset[str] = frozenset(
            loc.geo_id
            for loc in config.search.locations
            if loc.work_type == "remote"
        )
        # Lowercase set for O(1) case-insensitive company blocking
        self._blocked_companies: frozenset[str] = frozenset(
            c.lower() for c in config.search.blocked_companies
        )
        self._prefilter = DetailsPrefilter(config)

    def run(self) -> None:
        logger.info("Details worker started")
        delay = self._config.search.rate_limits.delay_between_requests

        while not self._shutdown.should_shutdown():
            try:
                job_id: int = self._details_queue.get(timeout=5)
            except queue.Empty:
                continue

            try:
                self._fetch_and_save(job_id)
                self._error_count = 0
            except JobNotFoundError:
                logger.debug("Job {} no longer exists on LinkedIn — removing from DB", job_id)
                self._db.delete_job(job_id, ignore_reason="404")
            except Exception as exc:
                logger.warning("Details error for job {}: {}", job_id, exc)
                self._error_count += 1
                self._db.mark_job_error(job_id)
                if self._error_count >= self._max_errors:
                    logger.error("Too many consecutive details errors — stopping worker")
                    self._shutdown.request_shutdown()
                    break
            finally:
                self._details_queue.task_done()

            if self._shutdown.wait(timeout=delay):
                break

        logger.info("Details worker stopped")

    def _fetch_and_save(self, job_id: int) -> None:
        fields = fetch_job_details(self._session, job_id, self._headers)

        company_name: str | None = fields.get("company_name")
        if company_name and company_name.lower() in self._blocked_companies:
            logger.debug("Blocked company '{}' — deleting job {}", company_name, job_id)
            self._db.delete_job(job_id, ignore_reason="blocked_company")
            return

        lang = fields["detected_language"]
        ratio = fields["german_stopword_ratio"]

        fields["potentially_remote"] = 1 if is_potentially_remote(
            fields.get("title"), fields.get("description")
        ) else 0

        self._db.update_job_details(job_id, fields)

        # If this job came from a remote-only geo search but LinkedIn says it's
        # not remote, the API filter didn't apply correctly — discard it.
        if self._remote_geo_ids:
            geo_id, work_remote = self._db.get_job_remote_info(job_id)
            if geo_id in self._remote_geo_ids and not work_remote:
                logger.debug(
                    "Job {} is not remote despite remote-geo search — discarding", job_id
                )
                self._db.delete_job(job_id)
                return

        # Deterministic checks that need the full record. A match records the
        # reason and skips the screening call; the row is kept for auditing.
        reason = self._prefilter.reason(
            employment_status=fields.get("formattedEmploymentStatus"),
            experience_level=fields.get("formattedExperienceLevel"),
            description=fields.get("description"),
        )
        if reason:
            self._db.mark_prefiltered(job_id, reason)
            logger.debug("Prefiltered ({}) after details: job {}", reason, job_id)
            return

        # A fully remote job needs no commute, so it belongs to the local
        # scope whichever search found it, and goes through the usual
        # auto-screen gate below.
        if self._db.get_job_scope(job_id) == "wide" and is_fully_remote(
            fields.get("workplaceTypes"), fields.get("workRemoteAllowed"),
        ):
            self._db.promote_to_local(job_id)
            self._promoted_remote.add(job_id)
            logger.debug("Wide-search job {} is remote — moved to local scope", job_id)

        # Wide-search jobs always get a drive time. When wide.auto_screen is
        # disabled they stop here (screened only on demand from the Web UI);
        # when enabled they fall through to the same auto-screen gate below.
        if self._db.get_job_scope(job_id) == "wide":
            drive_time.ensure(
                self._db, self._config.drive_time,
                fields.get("location_key"), fields.get("formattedLocation"),
            )
            if not self._config.search.wide.auto_screen:
                logger.debug("Details saved for wide-search job {} (not queued for screening)", job_id)
                return

        # Selective automated screening: German ads and small companies are
        # saved normally in the DB, but deferred from automated pipeline screening.
        # They remain available for on-demand or batch screening via the Web UI.
        auto_cfg = self._config.screening.auto_screen
        if auto_cfg.enabled:
            eligible = is_auto_screen_eligible(
                company_staff_count=fields.get("company_staff_count"),
                company_staff_range_start=fields.get("company_staff_range_start"),
                company_staff_range_end=fields.get("company_staff_range_end"),
                detected_language=lang,
                german_stopword_ratio=ratio,
                min_company_size=auto_cfg.min_company_size,
                allow_unknown_size=auto_cfg.allow_unknown_size,
                exclude_fully_german=auto_cfg.exclude_fully_german,
                german_ratio_threshold=auto_cfg.german_ratio_threshold,
            )
            if not eligible:
                logger.debug(
                    "Job {} saved but deferred from automated screening (lang={}, ratio={:.2f})",
                    job_id, lang, ratio,
                )
                return

        self._screening_queue.put(job_id)
        logger.debug("Details saved for job {}", job_id)
