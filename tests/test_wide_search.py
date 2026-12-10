"""Tests for the Germany-wide ("wide") search scope and drive times."""
from __future__ import annotations

import queue
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from job_search.core.config import Config, DriveTimeConfig, KeywordConfig, LocationConfig
from job_search.core.database import DatabaseManager, ScreeningResult
from job_search.scraping import details as details_mod
from job_search.scraping.search import SearchWorker
from job_search.utils import drive_time


def _config(**wide) -> Config:
    return Config.model_validate({
        "search": {
            "keywords": ["AI Engineer"],
            "locations": [{"geo_id": "90009714", "name": "Frankfurt"}],
            "wide": wide,
        },
    })


def _scraped(db: DatabaseManager, job_id: int, scope: str, location: str = "Wesel, North Rhine-Westphalia, Germany",
             title: str = "Procurement Lead") -> None:
    db.insert_job(job_id, "Procurement", "geo", scope=scope)
    db.update_job_details(job_id, {
        "title": title, "company_name": f"Co {job_id}",
        "formattedLocation": location,
        "location_key": drive_time.normalize_city(location),
    })


# ---------------------------------------------------------------------------
# Config and search pairs
# ---------------------------------------------------------------------------

class TestWideConfig:
    def test_disabled_by_default(self) -> None:
        cfg = _config()
        assert cfg.search.wide.enabled is False
        assert cfg.search.wide.geo_id == "101282230"

    def test_keywords_accept_plain_strings(self) -> None:
        cfg = _config(enabled=True, keywords=["Procurement", {"term": "Sourcing", "tier": 2}])
        assert [(k.term, k.tier) for k in cfg.search.wide.keywords] == [("Procurement", 1), ("Sourcing", 2)]


class TestWidePairs:
    def _worker(self, cfg: Config) -> SearchWorker:
        return SearchWorker(cfg, MagicMock(cookies=MagicMock(get=lambda *_: "x")), MagicMock(),
                            MagicMock(), MagicMock(), queue.Queue())

    def test_wide_pairs_follow_local_pairs(self) -> None:
        w = self._worker(_config(enabled=True, keywords=["Procurement"]))
        pairs = w._pairs_for_cycle(0)
        assert [(k.term, loc.scope) for k, loc in pairs] == [
            ("AI Engineer", "local"), ("Procurement", "wide"),
        ]
        assert pairs[1][1].geo_id == "101282230"

    def test_disabled_wide_adds_nothing(self) -> None:
        w = self._worker(_config(enabled=False, keywords=["Procurement"]))
        assert [loc.scope for _, loc in w._pairs_for_cycle(0)] == ["local"]

    def test_wide_max_pages_is_the_default_for_its_terms(self) -> None:
        w = self._worker(_config(enabled=True, max_pages=2,
                                 keywords=["Procurement", {"term": "Deep", "max_pages": 7}]))
        wide = {k.term: k.max_pages for k, loc in w._pairs_for_cycle(0) if loc.scope == "wide"}
        assert wide == {"Procurement": 2, "Deep": 7}

    def test_wide_tiers_are_honoured(self) -> None:
        w = self._worker(_config(enabled=True, keywords=[{"term": "Rare", "tier": 2}]))
        assert [loc.scope for _, loc in w._pairs_for_cycle(1)] == ["local"]
        assert [loc.scope for _, loc in w._pairs_for_cycle(2)] == ["local", "wide"]


# ---------------------------------------------------------------------------
# Search worker: scope on insert, promotion to local
# ---------------------------------------------------------------------------

def _search_worker(db: DatabaseManager, job_ids: list[int]) -> tuple[SearchWorker, queue.Queue]:
    payload = {"included": [
        {"$type": "com.linkedin.voyager.dash.jobs.JobPostingCard",
         "jobPostingUrn": f"urn:li:fsd_jobPosting:{jid}", "jobPostingTitle": "Procurement Lead"}
        for jid in job_ids
    ]}
    resp = MagicMock(status_code=200)
    resp.json.return_value = payload
    w = object.__new__(SearchWorker)
    w._session = MagicMock(get=MagicMock(return_value=resp))
    w._headers = {}
    w._db = db
    w._state = MagicMock()
    w._shutdown = MagicMock(should_shutdown=lambda: False, wait=lambda timeout: False)
    w._config = _config()
    w._default_max_pages = 1
    w._title_prefilter = MagicMock(reason=lambda title: None)
    w._details_queue = queue.Queue()
    return w, w._details_queue


class TestSearchScope:
    def test_wide_search_inserts_wide_jobs(self, db: DatabaseManager) -> None:
        w, q = _search_worker(db, [111])
        w._search_once(KeywordConfig(term="Procurement"),
                       LocationConfig(geo_id="101282230", name="Germany", scope="wide"))
        assert db.get_job_scope(111) == "wide"
        assert q.get_nowait() == 111

    def test_local_hit_promotes_a_wide_job(self, db: DatabaseManager) -> None:
        db.insert_job(222, "Procurement", "101282230", scope="wide")
        w, q = _search_worker(db, [222])
        new = w._search_once(KeywordConfig(term="Procurement"),
                             LocationConfig(geo_id="90009714", name="Frankfurt"))
        assert new == 0
        assert db.get_job_scope(222) == "local"
        assert q.empty()

    def test_wide_hit_never_demotes_a_local_job(self, db: DatabaseManager) -> None:
        db.insert_job(333, "Procurement", "90009714")
        w, _ = _search_worker(db, [333])
        w._search_once(KeywordConfig(term="Procurement"),
                       LocationConfig(geo_id="101282230", name="Germany", scope="wide"))
        assert db.get_job_scope(333) == "local"


# ---------------------------------------------------------------------------
# Database: screening exclusion, list scoping, drive-time join
# ---------------------------------------------------------------------------

class TestDatabaseScope:
    def test_existing_rows_default_to_local(self, db: DatabaseManager) -> None:
        db.insert_job(1, "kw", "loc")
        assert db.get_job_scope(1) == "local"

    def test_wide_jobs_are_never_pending_screening(self, db: DatabaseManager) -> None:
        _scraped(db, 10, "local")
        _scraped(db, 11, "wide")
        assert db.get_jobs_pending_screening() == [10]
        assert db.get_jobs_pending_screening(auto_only=True, allow_unknown_size=True) == [10]

    def test_pipeline_stats_do_not_count_wide_as_pending(self, db: DatabaseManager) -> None:
        _scraped(db, 10, "local")
        _scraped(db, 11, "wide")
        assert db.get_pipeline_stats()["screen_pending"] == 1

    def test_include_wide_only_screens_todays_wide_jobs(self, db: DatabaseManager) -> None:
        _scraped(db, 100, "local")
        _scraped(db, 101, "wide")  # today, eligible
        _scraped(db, 102, "wide")  # yesterday, eligible -> excluded
        _scraped(db, 103, "wide")  # today, German -> excluded by auto_only
        with db._cursor() as cur:
            cur.execute(
                "UPDATE jobs SET company_staff_count = 500, detected_language = 'en', "
                "german_stopword_ratio = 0.0 WHERE job_id IN (100, 101, 102)"
            )
            cur.execute(
                "UPDATE jobs SET company_staff_count = 500, detected_language = 'de', "
                "german_stopword_ratio = 0.8 WHERE job_id = 103"
            )
            cur.execute(
                "UPDATE jobs SET created_at = datetime('now', '-2 days') WHERE job_id IN (100, 102)"
            )
        # Local old job (100) + today's eligible wide job (101) pass; old wide (102) and German wide (103) do not.
        pending = db.get_jobs_pending_screening(auto_only=True, include_wide=True)
        assert set(pending) == {100, 101}
        # Without include_wide, only local job (100) is pending.
        assert db.get_jobs_pending_screening(auto_only=True, include_wide=False) == [100]

    def test_pipeline_stats_include_wide_only_counts_todays_wide_jobs(self, db: DatabaseManager) -> None:
        _scraped(db, 110, "local")
        _scraped(db, 111, "wide")  # today, eligible
        _scraped(db, 112, "wide")  # old, eligible -> excluded
        with db._cursor() as cur:
            cur.execute(
                "UPDATE jobs SET company_staff_count = 500, detected_language = 'en', "
                "german_stopword_ratio = 0.0 WHERE job_id IN (110, 111, 112)"
            )
            cur.execute(
                "UPDATE jobs SET created_at = datetime('now', '-2 days') WHERE job_id = 112"
            )
        stats_local = db.get_pipeline_stats(include_wide=False)
        assert stats_local["screen_pending"] == 1
        assert stats_local["screen_pending_auto"] == 1

        stats_wide = db.get_pipeline_stats(include_wide=True)
        assert stats_wide["screen_pending"] == 2
        assert stats_wide["screen_pending_auto"] == 2

    def test_lists_are_scoped(self, db: DatabaseManager) -> None:
        _scraped(db, 20, "local", title="Local Job")
        _scraped(db, 21, "wide", title="Wide Job")
        for jid in (20, 21):
            db.save_screening_result(jid, ScreeningResult(0.9, "none", True, "ok"))
        assert [j.job_id for j in db.get_all_jobs()[0]] == [20]
        assert [j.job_id for j in db.get_all_jobs(scope="wide")[0]] == [21]
        assert [j.job_id for j in db.get_selected_jobs()[0]] == [20]
        assert dict(db.get_company_counts(scope="wide")) == {"Co 21": 1}

    def test_drive_time_join_filter_and_sort(self, db: DatabaseManager) -> None:
        _scraped(db, 30, "wide", location="Wesel, North Rhine-Westphalia, Germany")
        _scraped(db, 31, "wide", location="Mainz, Rhineland-Palatinate, Germany")
        _scraped(db, 32, "wide", location="Hamburg, Germany")
        db.upsert_drive_time("wesel|north rhine-westphalia", "Wesel", 175)
        db.upsert_drive_time("mainz|rhineland-palatinate", "Mainz", 50)

        rows, _ = db.get_all_jobs(scope="wide", sort_by="drive_minutes", sort_dir="asc")
        assert [(r.job_id, r.drive_minutes) for r in rows] == [(32, None), (31, 50), (30, 175)]
        rows, _ = db.get_all_jobs(scope="wide", sort_by="drive_minutes", sort_dir="desc")
        assert [r.job_id for r in rows] == [30, 31, 32]  # unknown (treated as 0) is last in desc

        rows, total = db.get_all_jobs(scope="wide", max_drive_minutes=120)
        # Job 31 (50 min <= 120 min) and Job 32 (missing drive time, treated as 0) are included; Job 30 (175 min) is excluded
        assert total == 2 and {r.job_id for r in rows} == {31, 32}
        assert db.get_selected_job(30).drive_minutes == 175

    def test_drive_time_sort_treats_missing_as_zero(self, db: DatabaseManager) -> None:
        _scraped(db, 501, "wide", location="Hesse, Germany")
        _scraped(db, 502, "wide", location="Wesel, North Rhine-Westphalia, Germany")
        db.upsert_drive_time("wesel|north rhine-westphalia", "Wesel", 175)

        rows_asc, _ = db.get_all_jobs(scope="wide", sort_by="drive_minutes", sort_dir="asc")
        assert [r.job_id for r in rows_asc if r.job_id in (501, 502)] == [501, 502]

        rows_desc, _ = db.get_all_jobs(scope="wide", sort_by="drive_minutes", sort_dir="desc")
        assert [r.job_id for r in rows_desc if r.job_id in (501, 502)] == [502, 501]

        # Verify missing drive time job remains included when drive time filter is active
        filtered_rows, total_f = db.get_all_jobs(scope="wide", max_drive_minutes=120)
        filtered_ids = [r.job_id for r in filtered_rows]
        assert 501 in filtered_ids
        assert 502 not in filtered_ids

    def test_missing_drive_times_include_failed(self, db: DatabaseManager) -> None:
        _scraped(db, 40, "wide", location="Wesel, Germany")
        _scraped(db, 41, "wide", location="Kassel, Hesse, Germany")
        _scraped(db, 42, "local", location="Fulda, Hesse, Germany")
        db.upsert_drive_time("wesel", "Wesel", None, source="failed")
        db.upsert_drive_time("kassel|hesse", "Kassel", 100)
        assert [k for k, _ in db.get_locations_missing_drive_time()] == ["wesel"]
        assert {k for k, _ in db.get_locations_missing_drive_time(scope=None)} == {"wesel", "fulda|hesse"}

    def test_migration_backfills_location_key(self, tmp_path) -> None:
        path = tmp_path / "jobs.db"
        db = DatabaseManager(str(path))
        db.insert_job(50, "kw", "loc")
        db.update_job_details(50, {"formattedLocation": "Wesel, North Rhine-Westphalia, Germany"})
        with db._cursor() as cur:
            cur.execute("UPDATE jobs SET location_key = NULL")
        db.close()
        db = DatabaseManager(str(path))
        assert db.get_selected_job(50).location_key == "wesel|north rhine-westphalia"
        db.close()


# ---------------------------------------------------------------------------
# Details worker: wide jobs are not queued for screening
# ---------------------------------------------------------------------------

class TestDetailsWide:
    def _worker(self, db: DatabaseManager) -> tuple[details_mod.DetailsWorker, queue.Queue]:
        screening_q: queue.Queue = queue.Queue()
        cfg = _config()
        cfg.screening.auto_screen.enabled = False
        w = details_mod.DetailsWorker(cfg, MagicMock(cookies=MagicMock(get=lambda *_: "x")), db,
                                      MagicMock(), queue.Queue(), screening_q)
        return w, screening_q

    def _fields(self, location: str) -> dict:
        return {
            "title": "Procurement Lead", "company_name": "Acme", "description": "We need a lead.",
            "formattedLocation": location, "location_key": drive_time.normalize_city(location),
            "detected_language": "en", "german_stopword_ratio": 0.0,
        }

    def test_wide_job_gets_drive_time_and_is_not_queued(self, db, monkeypatch) -> None:
        calls = []
        monkeypatch.setattr(details_mod, "fetch_job_details",
                            lambda *a, **k: self._fields("Wesel, Germany"))
        monkeypatch.setattr(details_mod.drive_time, "ensure", lambda *a, **k: calls.append(a[2]))
        db.insert_job(60, "Procurement", "101282230", scope="wide")
        w, screening_q = self._worker(db)
        w._fetch_and_save(60)
        assert screening_q.empty()
        assert calls == ["wesel"]

    def test_local_job_is_still_queued(self, db, monkeypatch) -> None:
        monkeypatch.setattr(details_mod, "fetch_job_details",
                            lambda *a, **k: self._fields("Frankfurt, Hesse, Germany"))
        monkeypatch.setattr(details_mod.drive_time, "ensure", lambda *a, **k: pytest.fail("no lookup"))
        db.insert_job(61, "AI Engineer", "90009714")
        w, screening_q = self._worker(db)
        w._fetch_and_save(61)
        assert screening_q.get_nowait() == 61

    def test_wide_job_queued_when_auto_screen_enabled_and_eligible(self, db, monkeypatch) -> None:
        calls = []
        fields = self._fields("Munich, Bavaria, Germany")
        fields["company_staff_count"] = 500
        monkeypatch.setattr(details_mod, "fetch_job_details", lambda *a, **k: fields)
        monkeypatch.setattr(details_mod.drive_time, "ensure", lambda *a, **k: calls.append(a[2]))
        db.insert_job(62, "Procurement", "101282230", scope="wide")
        cfg = _config(enabled=True, auto_screen=True)
        cfg.screening.auto_screen.enabled = True
        screening_q: queue.Queue = queue.Queue()
        w = details_mod.DetailsWorker(cfg, MagicMock(cookies=MagicMock(get=lambda *_: "x")), db,
                                      MagicMock(), queue.Queue(), screening_q)
        w._fetch_and_save(62)
        assert calls == ["munich|bavaria"]
        assert screening_q.get_nowait() == 62

    def test_wide_job_deferred_when_auto_screen_enabled_but_ineligible(self, db, monkeypatch) -> None:
        calls = []
        fields = self._fields("Hamburg, Germany")
        fields["company_staff_count"] = 25  # below mid (201+)
        monkeypatch.setattr(details_mod, "fetch_job_details", lambda *a, **k: fields)
        monkeypatch.setattr(details_mod.drive_time, "ensure", lambda *a, **k: calls.append(a[2]))
        db.insert_job(63, "Procurement", "101282230", scope="wide")
        cfg = _config(enabled=True, auto_screen=True)
        cfg.screening.auto_screen.enabled = True
        screening_q: queue.Queue = queue.Queue()
        w = details_mod.DetailsWorker(cfg, MagicMock(cookies=MagicMock(get=lambda *_: "x")), db,
                                      MagicMock(), queue.Queue(), screening_q)
        w._fetch_and_save(63)
        assert calls == ["hamburg"]
        assert screening_q.empty()


# ---------------------------------------------------------------------------
# Drive-time service
# ---------------------------------------------------------------------------

class TestNormalizeCity:
    @pytest.mark.parametrize("raw,key", [
        ("Wesel, North Rhine-Westphalia, Germany", "wesel|north rhine-westphalia"),
        ("Frankfurt am Main, Hesse, Germany", "frankfurt am main|hesse"),
        ("Greater Munich Metropolitan Area", "munich"),
        ("Berlin, Germany", "berlin"),
        ("Hesse, Germany", None),
        ("Germany", None),
        ("European Union", None),
        ("European Economic Area", None),
        ("", None),
        (None, None),
    ])
    def test_cases(self, raw, key) -> None:
        assert drive_time.normalize_city(raw) == key

    def test_format_minutes(self) -> None:
        assert drive_time.format_minutes(175) == "2h55"
        assert drive_time.format_minutes(None) == "?"


class TestEnsure:
    CFG = DriveTimeConfig()

    def test_computes_and_caches(self, db, monkeypatch) -> None:
        geo = MagicMock(side_effect=[(50.36, 8.75), (51.66, 6.62)])
        monkeypatch.setattr(drive_time, "geocode", lambda q, cfg: geo(q))
        monkeypatch.setattr(drive_time, "route", lambda o, d, cfg: (175, 251.3))
        assert drive_time.ensure(db, self.CFG, "wesel", "Wesel, Germany") == 175
        # Second call is served from the cache: no more geocoding.
        assert drive_time.ensure(db, self.CFG, "wesel", "Wesel, Germany") == 175
        assert geo.call_count == 2
        assert geo.call_args_list[1].args[0] == "wesel, Germany"
        assert db.get_drive_time("wesel")["km"] == 251.3

    def test_network_failure_is_recorded_and_retried(self, db, monkeypatch) -> None:
        def boom(q, cfg):
            raise ConnectionError("offline")
        monkeypatch.setattr(drive_time, "geocode", boom)
        assert drive_time.ensure(db, self.CFG, "wesel", "Wesel") is None
        assert db.get_drive_time("wesel")["source"] == "failed"

        monkeypatch.setattr(drive_time, "geocode", lambda q, cfg: (51.0, 6.0))
        monkeypatch.setattr(drive_time, "route", lambda o, d, cfg: (170, 250.0))
        assert drive_time.ensure(db, self.CFG, "wesel", "Wesel") == 170

    def test_unknown_place_is_not_retried(self, db, monkeypatch) -> None:
        answers = iter([(50.36, 8.75), None])
        monkeypatch.setattr(drive_time, "geocode", lambda q, cfg: next(answers))
        assert drive_time.ensure(db, self.CFG, "atlantis", "Atlantis") is None
        assert db.get_drive_time("atlantis")["source"] == "unresolved"
        monkeypatch.setattr(drive_time, "geocode", lambda q, cfg: pytest.fail("retried"))
        assert drive_time.ensure(db, self.CFG, "atlantis", "Atlantis") is None

    def test_manual_value_wins(self, db, monkeypatch) -> None:
        drive_time.set_manual(db, "wesel", 180, "Wesel")
        monkeypatch.setattr(drive_time, "geocode", lambda q, cfg: pytest.fail("looked up"))
        assert drive_time.ensure(db, self.CFG, "wesel", "Wesel") == 180

    def test_route_parses_osrm(self, monkeypatch) -> None:
        resp = MagicMock()
        resp.json.return_value = {"code": "Ok", "routes": [{"duration": 9000, "distance": 251300}]}
        monkeypatch.setattr(drive_time.requests, "get", lambda *a, **k: resp)
        cfg = DriveTimeConfig(traffic_factor=1.2)
        assert drive_time.route((50.0, 8.0), (51.0, 6.0), cfg) == (180, 251.3)


# ---------------------------------------------------------------------------
# Web UI
# ---------------------------------------------------------------------------

@pytest.fixture()
def client(db: DatabaseManager):
    from job_search.web.app import init_app

    app = init_app(db, config=_config(enabled=True, keywords=["Procurement"]))
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


class TestWideWeb:
    def test_wide_page_lists_only_wide_jobs(self, db, client) -> None:
        _scraped(db, 70, "local", title="Local Role")
        _scraped(db, 71, "wide", title="Wide Role")
        db.upsert_drive_time("wesel|north rhine-westphalia", "Wesel", 175)
        html = client.get("/wide").get_data(as_text=True)
        assert "Wide Role" in html and "Local Role" not in html
        assert "2h55" in html
        html = client.get("/jobs/all").get_data(as_text=True)
        assert "Local Role" in html and "Wide Role" in html
        html_local = client.get("/jobs/all?area=local").get_data(as_text=True)
        assert "Local Role" in html_local and "Wide Role" not in html_local

    def test_wide_page_max_drive_filter(self, db, client) -> None:
        _scraped(db, 72, "wide", title="Far Role")
        db.upsert_drive_time("wesel|north rhine-westphalia", "Wesel", 200)
        assert "Far Role" not in client.get("/wide?md=3").get_data(as_text=True)
        assert "Far Role" in client.get("/wide?md=3.5").get_data(as_text=True)

    def test_wide_page_min_and_max_drive_filter(self, db, client) -> None:
        _scraped(db, 721, "wide", title="Near Role", location="Mainz, Rhineland-Palatinate, Germany")
        _scraped(db, 722, "wide", title="Mid Role", location="Wesel, North Rhine-Westphalia, Germany")
        _scraped(db, 723, "wide", title="Very Far Role", location="Munich, Bavaria, Germany")
        db.upsert_drive_time("mainz|rhineland-palatinate", "Mainz", 60)
        db.upsert_drive_time("wesel|north rhine-westphalia", "Wesel", 180)
        db.upsert_drive_time("munich|bavaria", "Munich", 240)

        # Min only: >= 3.5h (210 min)
        html_min = client.get("/wide?mind=3.5").get_data(as_text=True)
        assert "Near Role" not in html_min
        assert "Mid Role" not in html_min
        assert "Very Far Role" in html_min

        # Range: 2.5h..3.5h (150..210 min)
        html_range = client.get("/wide?mind=2.5&md=3.5").get_data(as_text=True)
        assert "Near Role" not in html_range
        assert "Mid Role" in html_range
        assert "Very Far Role" not in html_range

    def test_double_sort_match_then_drive(self, db, client) -> None:
        _scraped(db, 731, "wide", title="Far High Match", location="Munich, Bavaria, Germany")
        _scraped(db, 732, "wide", title="Close High Match", location="Mainz, Rhineland-Palatinate, Germany")
        _scraped(db, 733, "wide", title="Unknown Drive High Match", location="Hesse, Germany")
        _scraped(db, 734, "wide", title="Close Lower Match", location="Mainz, Rhineland-Palatinate, Germany")
        db.upsert_drive_time("munich|bavaria", "Munich", 240)
        db.upsert_drive_time("mainz|rhineland-palatinate", "Mainz", 50)
        with db._cursor() as cur:
            cur.execute("UPDATE jobs SET cv_match_score = 0.90 WHERE job_id IN (731, 732, 733)")
            cur.execute("UPDATE jobs SET cv_match_score = 0.80 WHERE job_id = 734")

        rows, _ = db.get_all_jobs(
            scope="wide",
            sort_by="cv_match_score",
            sort_dir="desc",
            secondary_sort_by="drive_minutes",
            secondary_sort_dir="asc",
        )
        ordered_ids = [r.job_id for r in rows if r.job_id in {731, 732, 733, 734}]
        assert ordered_ids == [732, 731, 733, 734]

        html = client.get("/wide?sort=cv_match_score&dir=desc&sort2=drive_minutes&dir2=asc").get_data(as_text=True)
        assert html.index("Close High Match") < html.index("Far High Match") < html.index("Unknown Drive High Match") < html.index("Close Lower Match")
        assert 'id="sortDropdownBtn"' in html

    def test_triple_sort_match_drive_newest(self, db, client) -> None:
        _scraped(db, 741, "wide", title="Older Tie", location="Mainz, Rhineland-Palatinate, Germany")
        _scraped(db, 742, "wide", title="Newer Tie", location="Mainz, Rhineland-Palatinate, Germany")
        db.upsert_drive_time("mainz|rhineland-palatinate", "Mainz", 50)
        with db._cursor() as cur:
            cur.execute("UPDATE jobs SET cv_match_score = 0.90, created_at = '2026-11-01 10:00:00' WHERE job_id = 741")
            cur.execute("UPDATE jobs SET cv_match_score = 0.90, created_at = '2026-11-20 10:00:00' WHERE job_id = 742")

        html = client.get(
            "/wide?sort=cv_match_score&dir=desc&sort2=drive_minutes&dir2=asc&sort3=created_at&dir3=desc"
        ).get_data(as_text=True)
        assert html.index("Newer Tie") < html.index("Older Tie")

    def test_scrape_date_sort_ignores_time_of_day(self, db, client) -> None:
        _scraped(db, 751, "wide", title="SameDay Lower Match", location="Mainz, Rhineland-Palatinate, Germany")
        _scraped(db, 752, "wide", title="SameDay Higher Match", location="Mainz, Rhineland-Palatinate, Germany")
        with db._cursor() as cur:
            cur.execute("UPDATE jobs SET cv_match_score = 0.70, created_at = '2026-11-20 22:00:00' WHERE job_id = 751")
            cur.execute("UPDATE jobs SET cv_match_score = 0.95, created_at = '2026-11-20 08:00:00' WHERE job_id = 752")

        html = client.get(
            "/wide?sort=created_at&dir=desc&sort2=cv_match_score&dir2=desc"
        ).get_data(as_text=True)
        assert html.index("SameDay Higher Match") < html.index("SameDay Lower Match")

    def test_import_into_wide_scope(self, db, client) -> None:
        resp = client.post("/jobs/import", data={"job_ids": "4411863756", "scope": "wide"})
        assert resp.status_code == 200
        assert db.get_job_scope(4411863756) == "wide"
        client.post("/jobs/import", data={"job_ids": "4411863757"})
        assert db.get_job_scope(4411863757) == "local"

    def test_set_drive_time_by_hand(self, db, client) -> None:
        _scraped(db, 73, "wide")
        resp = client.post("/jobs/73/drive-time", data={"minutes": "2:50"})
        assert resp.status_code == 302
        assert db.get_selected_job(73).drive_minutes == 170
        html = client.get("/jobs/73").get_data(as_text=True)
        assert "2h50 drive" in html and "Germany search" in html


# ---------------------------------------------------------------------------
# Remote jobs belong to the local scope
# ---------------------------------------------------------------------------

REMOTE = ["urn:li:fs_workplaceType:2"]
HYBRID = ["urn:li:fs_workplaceType:3"]


class TestRemoteRule:
    @pytest.mark.parametrize("types,flag,expected", [
        (REMOTE, 0, True),
        (HYBRID, 1, False),
        ('["urn:li:fs_workplaceType:2"]', None, True),
        ([], 1, True),
        (None, 0, False),
    ])
    def test_is_fully_remote(self, types, flag, expected) -> None:
        from job_search.core.database import is_fully_remote
        assert is_fully_remote(types, flag) is expected

    def test_details_moves_remote_wide_job_to_local_and_queues_it(self, db, monkeypatch) -> None:
        fields = TestDetailsWide()._fields("Germany")
        fields.update(workplaceTypes=REMOTE, workRemoteAllowed=True)
        monkeypatch.setattr(details_mod, "fetch_job_details", lambda *a, **k: fields)
        monkeypatch.setattr(details_mod.drive_time, "ensure", lambda *a, **k: pytest.fail("no lookup"))
        db.insert_job(80, "Procurement", "101282230", scope="wide")
        w, screening_q = TestDetailsWide()._worker(db)
        w._fetch_and_save(80)
        assert db.get_job_scope(80) == "local"
        assert screening_q.get_nowait() == 80

    def test_hybrid_wide_job_stays_wide(self, db, monkeypatch) -> None:
        fields = TestDetailsWide()._fields("Bavaria, Germany")
        fields.update(workplaceTypes=HYBRID, workRemoteAllowed=False)
        monkeypatch.setattr(details_mod, "fetch_job_details", lambda *a, **k: fields)
        monkeypatch.setattr(details_mod.drive_time, "ensure", lambda *a, **k: None)
        db.insert_job(81, "Procurement", "101282230", scope="wide")
        w, screening_q = TestDetailsWide()._worker(db)
        w._fetch_and_save(81)
        assert db.get_job_scope(81) == "wide"
        assert screening_q.empty()

    def test_migration_moves_existing_remote_wide_jobs(self, tmp_path) -> None:
        path = tmp_path / "jobs.db"
        db = DatabaseManager(str(path))
        for jid, types in ((90, REMOTE), (91, HYBRID)):
            db.insert_job(jid, "kw", "101282230", scope="wide")
            db.update_job_details(jid, {"workplaceTypes": types})
        db.close()
        db = DatabaseManager(str(path))
        assert db.get_job_scope(90) == "local"
        assert db.get_job_scope(91) == "wide"
        db.close()


# ---------------------------------------------------------------------------
# End-of-run batch for remote jobs moved out of the wide scope
# ---------------------------------------------------------------------------

class TestPromotedRemoteBatch:
    def _coordinator(self, db, stages, promoted):
        from job_search.orchestration.coordinator import JobSearchCoordinator
        c = object.__new__(JobSearchCoordinator)
        c._db = db
        c._stages = set(stages)
        c._config = _config()
        c._config.screening.backend = "gemini"
        c._config.screening.auto_screen.allow_unknown_size = True
        c._secrets = SimpleNamespace(gemini_api_keys=["k"])
        c._promoted_remote = set(promoted)
        c._submitted = []
        c._submit_batch = lambda pending, key: c._submitted.append(list(pending)) or True
        return c

    def _remote_local(self, db, job_id, lang="en"):
        db.insert_job(job_id, "Procurement", "101282230")
        db.update_job_details(job_id, {"title": "Remote Buyer", "company_name": "Co",
                                       "detected_language": lang,
                                       "german_stopword_ratio": 0.9 if lang == "de" else 0.0})

    def test_search_run_batches_gate_passing_promoted_jobs(self, db) -> None:
        self._remote_local(db, 1)
        self._remote_local(db, 2, lang="de")      # held back by the gate
        self._remote_local(db, 3)                 # not promoted this run
        c = self._coordinator(db, {"search", "details"}, {1, 2})
        c._batch_promoted_remote()
        assert c._submitted == [[1]]

    def test_run_with_screen_stage_leaves_them_to_normal_screening(self, db) -> None:
        self._remote_local(db, 1)
        c = self._coordinator(db, {"search", "details", "screen"}, {1})
        c._batch_promoted_remote()
        assert c._submitted == []

    def test_nothing_promoted_submits_nothing(self, db) -> None:
        c = self._coordinator(db, {"search", "details"}, set())
        c._batch_promoted_remote()
        assert c._submitted == []

    def test_details_worker_records_promotion(self, db, monkeypatch) -> None:
        fields = TestDetailsWide()._fields("Germany")
        fields.update(workplaceTypes=REMOTE, workRemoteAllowed=True)
        monkeypatch.setattr(details_mod, "fetch_job_details", lambda *a, **k: fields)
        db.insert_job(85, "Procurement", "101282230", scope="wide")
        promoted: set[int] = set()
        cfg = _config()
        w = details_mod.DetailsWorker(cfg, MagicMock(cookies=MagicMock(get=lambda *_: "x")), db,
                                      MagicMock(), queue.Queue(), queue.Queue(),
                                      promoted_remote=promoted)
        w._fetch_and_save(85)
        assert promoted == {85}


class TestSearchAreaFilter:
    def test_all_jobs_area_filter(self, db, client) -> None:
        _scraped(db, 100, "local", title="Local Role")
        _scraped(db, 101, "wide", title="Wide Role")
        html = client.get("/jobs/all").get_data(as_text=True)
        assert "Local Role" in html and "Wide Role" in html
        assert "Search area: Both" in html
        assert "Germany (wide)</span>" in html          # row badge on wide jobs
        html = client.get("/jobs/all?area=wide").get_data(as_text=True)
        assert "Wide Role" in html and "Local Role" not in html
        html = client.get("/jobs/all?area=local").get_data(as_text=True)
        assert "Local Role" in html and "Wide Role" not in html
        html = client.get("/jobs/all?area=all").get_data(as_text=True)
        assert "Wide Role" in html and "Local Role" in html
        assert "Germany (wide)</span>" in html          # row badge on wide jobs
        assert "Local Role" in client.get("/jobs/all?area=bogus").get_data(as_text=True)
        assert "Wide Role" in client.get("/jobs/all?area=bogus").get_data(as_text=True)

    def test_company_counts_cover_both_areas(self, db) -> None:
        _scraped(db, 102, "local")
        _scraped(db, 103, "wide")
        assert dict(db.get_company_counts(scope="all")) == {"Co 102": 1, "Co 103": 1}
        assert db.get_all_jobs(scope="all")[1] == 2

    def test_unscreened_area_filter(self, db, client) -> None:
        _scraped(db, 110, "local", title="Local Unscreened")
        _scraped(db, 111, "wide", title="Wide Unscreened")
        db.upsert_drive_time("wesel|north rhine-westphalia", "Wesel", 175)
        html = client.get("/jobs/unscreened").get_data(as_text=True)
        assert "Local Unscreened" in html and "Wide Unscreened" not in html
        html = client.get("/jobs/unscreened?area=wide").get_data(as_text=True)
        assert "Wide Unscreened" in html and "Local Unscreened" not in html and "2h55" in html
        assert "/jobs/unscreened?page=" in html and "area=wide" in html
        html = client.get("/jobs/unscreened?area=all&md=2").get_data(as_text=True)
        assert "Wide Unscreened" not in html             # 2h55 is over the 2h limit

    def test_wide_job_with_cl_ready_appears_in_all_jobs(self, db, client) -> None:
        _scraped(db, 201, "wide", title="Wide Lead", location="Hesse, Germany")
        db.save_cover_letter(201, "Cover letter content", "model", 0)
        html = client.get("/jobs/all?page=1&sort=created_at&dir=desc&status=pending&cl_ready=1").get_data(as_text=True)
        assert "Wide Lead" in html


class TestStopAfterEmptyPages:
    def _run(self, db, stop_after: int) -> int:
        for jid in range(1, 501):
            db.insert_job(jid, "kw", "geo", scope="wide")
        pages = [[(p * 100) + i + 1 for i in range(100)] for p in range(5)]
        pages.append([9001])                          # page 6: one unseen job
        resps = []
        for ids in pages:
            r = MagicMock(status_code=200)
            r.json.return_value = {"included": [
                {"$type": "com.linkedin.voyager.dash.jobs.JobPostingCard",
                 "jobPostingUrn": f"urn:li:fsd_jobPosting:{j}", "jobPostingTitle": "T"} for j in ids]}
            resps.append(r)
        w, _ = _search_worker(db, [])
        w._session.get = MagicMock(side_effect=resps)
        w._config.search.stop_after_empty_pages = stop_after
        w._default_max_pages = 6
        return w._search_once(KeywordConfig(term="kw"),
                              LocationConfig(geo_id="101282230", name="Germany", scope="wide"))

    def test_default_stops_after_three_known_pages(self, db) -> None:
        assert self._run(db, 3) == 0

    def test_backfill_pages_past_known_jobs(self, db) -> None:
        assert self._run(db, 10) == 1
        assert db.get_job_scope(9001) == "wide"
