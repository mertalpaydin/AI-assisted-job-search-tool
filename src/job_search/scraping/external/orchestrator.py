"""
External Search Orchestrator.
Coordinates searches across Indeed, Arbeitsagentur, SerpApi, and RapidAPI,
applying the exact same config, title prefilters, and blocked companies as LinkedIn,
cross-referencing with jobs.db, and saving to data/external_jobs.db without autoscreening.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from loguru import logger

from job_search.core.config import Config, load_config
from job_search.core.external_database import ExternalDatabaseManager
from job_search.core.prefilter import TitlePrefilter
from job_search.scraping.external.matcher import LinkedInMatcher
from job_search.scraping.external.providers import (
    ArbeitsagenturProvider,
    BaseProvider,
    IndeedProvider,
    RapidApiProvider,
    SerpApiProvider,
)

# Providers used when none are named. SerpApi and RapidAPI need paid keys (and
# Google for Jobs is suppressed in Germany), so they are opt-in.
DEFAULT_PROVIDERS: tuple[str, ...] = ("indeed", "arbeitsagentur")

# Match columns reset to NULL when a posting no longer matches a LinkedIn job,
# so a stale match from an earlier run does not survive.
_MATCH_FIELDS = (
    "matched_linkedin_job_id",
    "matched_similarity",
    "matched_linkedin_status",
    "matched_linkedin_title",
    "matched_linkedin_company",
)


class ExternalSearchOrchestrator:
    """Manages multi-source external job extraction."""

    def __init__(
        self,
        config: Config | None = None,
        config_path: str | Path = "config/config.yaml",
        external_db: ExternalDatabaseManager | None = None,
    ) -> None:
        self.config = config or load_config(config_path)
        self.ext_db = external_db or ExternalDatabaseManager()
        self.title_prefilter = TitlePrefilter(self.config)
        self.blocked_companies = frozenset(
            c.lower().strip() for c in self.config.search.blocked_companies if c and c.strip()
        )
        self.matcher = LinkedInMatcher(self.config.database.path)

        # Initialize providers
        self.providers: dict[str, BaseProvider] = {
            "indeed": IndeedProvider(),
            "arbeitsagentur": ArbeitsagenturProvider(),
            "serpapi": SerpApiProvider(),
            "rapidapi": RapidApiProvider(),
        }

    def run_search(
        self,
        provider_names: list[str] | None = None,
        keywords_override: list[str] | None = None,
        location_override: str | None = None,
        limit_per_search: int = 30,
        progress_callback: Callable[[str], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """
        Run searches across selected external providers.
        """
        # Determine providers
        selected_providers = []
        target_names = [p.lower().strip() for p in (provider_names or list(self.providers.keys()))]
        if "all" in target_names:
            target_names = list(self.providers.keys())

        for name in target_names:
            if name in self.providers:
                selected_providers.append(self.providers[name])

        # Determine keywords from config
        if keywords_override:
            keywords = keywords_override
        else:
            # Use top tier keywords by default
            keywords = [kw.term for kw in self.config.search.keywords]

        # Determine location from config
        if location_override:
            location = location_override
        else:
            location_entry = self.config.search.locations[0] if self.config.search.locations else None
            location = location_entry.name if location_entry else "Frankfurt, Germany"
            # Simplify location name for search queries
            if "Rhine-Main" in location:
                location = "Frankfurt, Germany"

        stats = {
            "total_found": 0,
            "new_inserted": 0,
            "updated": 0,
            "prefiltered_title": 0,
            "prefiltered_company": 0,
            "matched_linkedin": 0,
            "errors": 0,
            "by_provider": {p.name: 0 for p in selected_providers},
        }

        def log_msg(msg: str) -> None:
            logger.info(msg)
            if progress_callback:
                progress_callback(msg)

        snap_mgr = self._snapshot("external_search")

        log_msg(f"Starting external search with {len(selected_providers)} providers for {len(keywords)} keywords in '{location}'")

        for kw in keywords:
            if should_stop and should_stop():
                log_msg("External search stopped by user request.")
                break

            for provider in selected_providers:
                if should_stop and should_stop():
                    log_msg("External search stopped by user request.")
                    break

                try:
                    log_msg(f"[{provider.name.upper()}] Searching for '{kw}'...")
                    raw_jobs = provider.search(keyword=kw, location=location, limit=limit_per_search)
                    stats["by_provider"][provider.name] += len(raw_jobs)
                    stats["total_found"] += len(raw_jobs)

                except Exception as pe:
                    logger.error("Error running provider {} on '{}': {}", provider.name, kw, pe)
                    continue

                for job_dict in raw_jobs:
                    if should_stop and should_stop():
                        log_msg("External search stopped by user request during processing.")
                        break
                    # One malformed posting must not drop the rest of the batch.
                    try:
                        self._process_job(job_dict, stats)
                    except Exception as je:
                        stats["errors"] += 1
                        logger.warning(
                            "Skipping {} job '{}' ({}): {}",
                            provider.name, job_dict.get("title"), job_dict.get("external_id"), je,
                        )

        log_msg(
            f"External search finished. Found: {stats['total_found']} total, "
            f"New: {stats['new_inserted']}, Updated: {stats['updated']}, "
            f"LinkedIn Matched: {stats['matched_linkedin']}, "
            f"Prefiltered (Title): {stats['prefiltered_title']}, "
            f"Prefiltered (Company): {stats['prefiltered_company']}, "
            f"Errors: {stats['errors']}"
        )
        if snap_mgr and (stats["new_inserted"] > 0 or stats["updated"] > 0):
            try:
                snap_mgr.take(reason="external_post")
            except Exception as e:
                logger.warning("Could not snapshot external database after search: {}", e)

        return stats

    def _snapshot(self, reason: str) -> Any:
        """Snapshot external_jobs.db before a write-heavy run; returns the manager or None."""
        if not (getattr(self.config, "backup", None) and self.config.backup.enabled):
            return None
        from job_search.core.backup import SnapshotManager
        try:
            snap_mgr = SnapshotManager(
                self.ext_db.path,
                directory=self.config.backup.dir,
                keep=self.config.backup.keep,
                tier_hours=tuple(self.config.backup.tier_hours),
                offsite=self.config.backup.offsite_path or None,
            )
            snap_mgr.take(reason=reason)
            return snap_mgr
        except Exception as e:
            logger.warning("Could not snapshot external database before {}: {}", reason, e)
            return None

    def rematch_all(self) -> dict[str, int]:
        """Re-run LinkedIn matching on every stored accepted posting, so matcher
        changes apply to existing rows, not only to newly scraped ones."""
        self._snapshot("external_rematch")
        stats = {"checked": 0, "matched": 0, "added": 0, "removed": 0, "changed": 0}
        for row in self.ext_db.get_match_inputs():
            match = self.matcher.find_match(row["company_name"], row["title"])
            new_id = match["matched_linkedin_job_id"] if match else None
            old_id = row["matched_linkedin_job_id"]
            stats["checked"] += 1
            stats["matched"] += new_id is not None
            if new_id != old_id:
                stats["added" if old_id is None else "removed" if new_id is None else "changed"] += 1
            self.ext_db.set_match(row["id"], match)
        logger.info("External re-match finished: {}", stats)
        return stats

    def _process_job(self, job_dict: dict[str, Any], stats: dict[str, Any]) -> None:
        """Prefilter, match against jobs.db and save one posting."""
        title = job_dict.get("title", "")
        comp = job_dict.get("company_name", "")

        # 1. Blocked company filter
        if comp and comp.lower().strip() in self.blocked_companies:
            job_dict["prefilter_status"] = "filtered_company"
            job_dict["prefilter_reason"] = f"company:blocked ({comp})"
            stats["prefiltered_company"] += 1
        else:
            # 2. Title prefilter (same as LinkedIn)
            title_reason = self.title_prefilter.reason(title)
            if title_reason:
                job_dict["prefilter_status"] = "filtered_title"
                job_dict["prefilter_reason"] = title_reason
                stats["prefiltered_title"] += 1
            else:
                job_dict["prefilter_status"] = "accepted"

        # 3. Match against LinkedIn jobs in jobs.db; clear any stale match
        match = None
        if job_dict["prefilter_status"] == "accepted":
            match = self.matcher.find_match(comp, title)
        if match:
            job_dict.update(match)
            stats["matched_linkedin"] += 1
        else:
            job_dict.update(dict.fromkeys(_MATCH_FIELDS))

        # 4. Save to external_jobs.db
        _, is_new = self.ext_db.upsert_job(job_dict, clear_match=match is None)
        if is_new:
            stats["new_inserted"] += 1
        else:
            stats["updated"] += 1
