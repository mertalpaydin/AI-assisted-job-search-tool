"""
Tests for External Job Search module:
- ExternalDatabaseManager (CRUD, filtering, multi-source, language detection, date range, stats)
- LinkedInMatcher (local jobs.db fuzzy/exact matching & status extraction)
- Title & Blocked Company Prefiltering in ExternalSearchOrchestrator
- Provider Quota and Error Resilience
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from job_search.core.config import load_config
from job_search.core.external_database import ExternalDatabaseManager
from job_search.scraping.external.matcher import LinkedInMatcher
from job_search.scraping.external.orchestrator import ExternalSearchOrchestrator
from job_search.scraping.external.providers import BaseProvider


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def ext_db(tmp_path: Path) -> ExternalDatabaseManager:
    db_path = tmp_path / "test_external_jobs.db"
    return ExternalDatabaseManager(db_path=db_path)


@pytest.fixture
def linkedin_db(tmp_path: Path) -> Path:
    """Create a minimal mock LinkedIn jobs.db database with real schema rows."""
    db_path = tmp_path / "mock_linkedin_jobs.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("""
        CREATE TABLE jobs (
            job_id INTEGER PRIMARY KEY,
            title TEXT,
            company_name TEXT,
            location TEXT,
            application_status TEXT DEFAULT 'pending',
            is_selected INTEGER DEFAULT 0,
            cv_match_score REAL DEFAULT NULL
        )
    """)
    conn.execute("""
        INSERT INTO jobs (job_id, title, company_name, location, application_status, is_selected, cv_match_score)
        VALUES 
            (101, 'AI Solutions Architect', 'Cisco Systems', 'Frankfurt', 'applied', 1, 0.88),
            (102, 'Machine Learning Engineer', 'SAP SE', 'Walldorf', 'pending', 1, 0.92),
            (103, 'Junior Data Analyst', 'Siemens AG', 'Munich', 'skipped', 0, 0.40)
    """)
    conn.commit()
    conn.close()
    return db_path


# ---------------------------------------------------------------------------
# 1. ExternalDatabaseManager Tests
# ---------------------------------------------------------------------------

def test_external_db_upsert_and_retrieve(ext_db: ExternalDatabaseManager):
    job_data = {
        "source": "indeed",
        "external_id": "ind-12345",
        "title": "Senior AI Engineer",
        "company_name": "Tech Corp",
        "location": "Frankfurt, Germany",
        "url": "https://de.indeed.com/viewjob?jk=ind-12345",
        "description": "We are seeking a senior AI engineer with deep knowledge of Python, machine learning, and cloud architecture to lead our team.",
        "prefilter_status": "accepted",
        "application_status": "new",
    }

    # 1. Insert new job
    job_id, is_new = ext_db.upsert_job(job_data)
    assert is_new is True
    assert isinstance(job_id, int)
    assert job_id > 0

    # 2. Fetch job by ID
    job = ext_db.get_job(job_id)
    assert job is not None
    assert job["title"] == "Senior AI Engineer"
    assert job["company_name"] == "Tech Corp"
    assert job["source"] == "indeed"
    # Lingo normalization: 'new' is normalized to 'pending'
    assert job["application_status"] == "pending"
    # Auto language detection for English description
    assert job["detected_language"] == "en"

    # 3. Update existing job (same source + external_id)
    updated_data = dict(job_data)
    updated_data["title"] = "Lead AI Engineer"
    same_job_id, is_new2 = ext_db.upsert_job(updated_data)
    assert is_new2 is False
    assert same_job_id == job_id

    refetched = ext_db.get_job(job_id)
    assert refetched["title"] == "Lead AI Engineer"


def test_external_db_filtering_and_stats(ext_db: ExternalDatabaseManager):
    jobs = [
        {
            "source": "indeed", "external_id": "1", "title": "AI Specialist", "company_name": "Alpha",
            "application_status": "pending", "prefilter_status": "accepted",
            "description": "This is an English job posting for an experienced AI Specialist."
        },
        {
            "source": "arbeitsagentur", "external_id": "2", "title": "Data Scientist", "company_name": "Beta",
            "application_status": "applied", "prefilter_status": "accepted",
            "description": "Wir suchen für unseren Standort einen Data Scientist für maschinelles Lernen und statistische Datenanalyse."
        },
        {
            "source": "serpapi", "external_id": "3", "title": "ML Engineer", "company_name": "Gamma",
            "application_status": "skipped", "prefilter_status": "accepted",
            "description": "We are looking for an ML Engineer to develop state of the art models."
        },
        {
            "source": "rapidapi", "external_id": "4", "title": "Senior Accountant", "company_name": "Delta",
            "application_status": "pending", "prefilter_status": "filtered_title",
            "description": "General accounting and financial auditing position."
        },
    ]
    for j in jobs:
        ext_db.upsert_job(j)

    # 1. Multi-source filter (indeed + serpapi)
    multi_jobs, count = ext_db.get_jobs(source=["indeed", "serpapi"])
    assert count == 2
    sources = {j["source"] for j in multi_jobs}
    assert sources == {"indeed", "serpapi"}

    # 2. Filter by status: applied
    applied_jobs, count = ext_db.get_jobs(application_status="applied")
    assert count == 1
    assert applied_jobs[0]["company_name"] == "Beta"

    # 3. Filter by status: skipped
    skipped_jobs, count = ext_db.get_jobs(application_status="skipped")
    assert count == 1
    assert skipped_jobs[0]["company_name"] == "Gamma"

    # 4. Filter by language: German
    de_jobs, count = ext_db.get_jobs(language="de")
    assert count == 1
    assert de_jobs[0]["company_name"] == "Beta"

    # 5. Free text search
    search_res, count = ext_db.get_jobs(search_query="Alpha")
    assert count == 1
    assert search_res[0]["company_name"] == "Alpha"

    # 6. Stats validation
    stats = ext_db.get_stats()
    assert stats["total_accepted"] == 3
    assert stats["total_prefiltered"] == 1
    assert stats["by_status"]["pending"] == 1
    assert stats["by_status"]["applied"] == 1
    assert stats["by_status"]["skipped"] == 1
    assert stats["by_source"]["indeed"] == 1
    assert stats["by_source"]["arbeitsagentur"] == 1
    assert stats["by_language"]["de"] == 1
    assert stats["by_language"]["en"] == 2

    # 7. Test matched LinkedIn status filtering
    ext_db.upsert_job({
        "source": "indeed", "external_id": "matched-1", "title": "AI Lead", "company_name": "Epsilon",
        "matched_linkedin_job_id": 101, "matched_linkedin_status": "LinkedIn: Applied",
        "prefilter_status": "accepted", "description": "English lead position."
    })
    ext_db.upsert_job({
        "source": "indeed", "external_id": "matched-2", "title": "AI Director", "company_name": "Zeta",
        "matched_linkedin_job_id": 102, "matched_linkedin_status": "LinkedIn: Selected (0.88)",
        "prefilter_status": "accepted", "description": "English director position."
    })

    # Test hide_applied
    hide_applied_jobs, count_hide = ext_db.get_jobs(matched_only="hide_applied")
    applied_on_li = [j for j in hide_applied_jobs if j.get("matched_linkedin_status") == "LinkedIn: Applied"]
    assert len(applied_on_li) == 0

    # Test applied filter
    applied_jobs, count_applied = ext_db.get_jobs(matched_only="applied")
    assert count_applied == 1
    assert applied_jobs[0]["company_name"] == "Epsilon"

    # Test selected filter
    sel_jobs, count_sel = ext_db.get_jobs(matched_only="selected")
    assert count_sel == 1
    assert sel_jobs[0]["company_name"] == "Zeta"

    # Test multi-status matched filter (net_new + selected)
    # Total accepted so far: 3 original (net_new) + 1 matched-1 (applied) + 1 matched-2 (selected) = 5
    # net_new (3) + selected (1) = 4
    multi_jobs, count_multi = ext_db.get_jobs(matched_only=["net_new", "selected"])
    assert count_multi == 4
    multi_companies = {j["company_name"] for j in multi_jobs}
    assert "Epsilon" not in multi_companies  # Epsilon is applied
    assert "Zeta" in multi_companies
    assert "Alpha" in multi_companies

    # Verify by_linkedin_status in stats
    stats_updated = ext_db.get_stats()
    assert stats_updated["by_linkedin_status"]["applied"] == 1
    assert stats_updated["by_linkedin_status"]["selected"] == 1
    assert stats_updated["by_linkedin_status"]["net_new"] == 3
    assert stats_updated["by_linkedin_status"]["hide_applied"] == 4


def test_external_db_cover_letter_and_status_buttons(ext_db: ExternalDatabaseManager):
    job_id, _ = ext_db.upsert_job({
        "source": "indeed",
        "external_id": "test-cl-1",
        "title": "AI Consultant",
        "company_name": "Consulting Ltd",
        "application_status": "pending",
    })

    # Update to applied
    ext_db.update_application_status(job_id, status="applied")
    job = ext_db.get_job(job_id)
    assert job["application_status"] == "applied"
    assert job["applied_at"] is not None

    # Update to skipped (using button)
    ext_db.update_application_status(job_id, status="skipped")
    job_skipped = ext_db.get_job(job_id)
    assert job_skipped["application_status"] == "skipped"

    # Clear status (reset to pending)
    ext_db.update_application_status(job_id, status="")
    job_reset = ext_db.get_job(job_id)
    assert job_reset["application_status"] == "pending"

    # Save cover letter
    cl_text = "Dear Hiring Manager, I am excited to apply..."
    ext_db.update_cover_letter(job_id, cl_text=cl_text)
    job_after_cl = ext_db.get_job(job_id)
    assert job_after_cl["cover_letter_text"] == cl_text


# ---------------------------------------------------------------------------
# 2. LinkedInMatcher Tests
# ---------------------------------------------------------------------------

def test_linkedin_matcher_exact_and_fuzzy(linkedin_db: Path):
    matcher = LinkedInMatcher(db_path=linkedin_db)

    # 1. Exact / High fuzzy match: "Cisco Systems" vs "Cisco", "AI Solutions Architect"
    res1 = matcher.find_match(company_name="Cisco", title="AI Solutions Architect (m/f/d)")
    assert res1 is not None
    assert res1["matched_linkedin_job_id"] == 101
    assert "Applied" in res1["matched_linkedin_status"]
    assert res1["matched_similarity"] >= 0.70

    # 2. Matching SAP SE with exact title
    res2 = matcher.find_match(company_name="SAP", title="Machine Learning Engineer")
    assert res2 is not None
    assert res2["matched_linkedin_job_id"] == 102
    assert "Selected" in res2["matched_linkedin_status"]

    # 3. Non-match
    res3 = matcher.find_match(company_name="Completely Unknown GmbH", title="Quantum Specialist")
    assert res3 is None


# ---------------------------------------------------------------------------
# 3. Orchestrator Prefiltering & Provider Error Resilience
# ---------------------------------------------------------------------------

class DummyWorkingProvider(BaseProvider):
    name = "dummy_working"

    def search(self, keyword: str, location: str, limit: int = 10) -> list[dict[str, Any]]:
        return [
            {
                "source": "dummy_working",
                "external_id": "dummy-1",
                "title": "AI Innovation Lead",
                "company_name": "Valid Innovations Corp",
                "location": location,
                "url": "https://example.com/job1",
                "description": "AI engineering role with Python.",
            },
            {
                "source": "dummy_working",
                "external_id": "dummy-2",
                "title": "Senior Werkstudent Office Assistant",  # Negatively prefiltered title
                "company_name": "Random Corp",
                "location": location,
                "url": "https://example.com/job2",
                "description": "Office assistance work.",
            },
            {
                "source": "dummy_working",
                "external_id": "dummy-3",
                "title": "Lead AI Architect",
                "company_name": "Blocked Company Ltd",  # Blocked company
                "location": location,
                "url": "https://example.com/job3",
                "description": "Architecture work.",
            },
        ]


class DummyFailingProvider(BaseProvider):
    name = "dummy_failing"

    def search(self, keyword: str, location: str, limit: int = 10) -> list[dict[str, Any]]:
        raise RuntimeError("API Rate Limit exceeded (429 Too Many Requests)")


def test_orchestrator_prefiltering_and_fault_tolerance(tmp_path: Path):
    ext_db = ExternalDatabaseManager(db_path=tmp_path / "test_ext_orch.db")
    mock_li_db = tmp_path / "empty_li.db"
    conn = sqlite3.connect(str(mock_li_db))
    conn.execute("CREATE TABLE jobs (job_id INTEGER PRIMARY KEY, title TEXT, company_name TEXT, application_status TEXT, is_selected INTEGER, cv_match_score REAL)")
    conn.commit()
    conn.close()

    # Create dummy config with blocked companies
    config = load_config("config/config.yaml")
    orchestrator = ExternalSearchOrchestrator(
        config=config,
        external_db=ext_db,
    )
    # Explicitly configure blocked companies & matcher
    orchestrator.blocked_companies = frozenset(["blocked company ltd"])
    orchestrator.matcher = LinkedInMatcher(db_path=mock_li_db)

    # Plug in dummy providers
    working = DummyWorkingProvider()
    failing = DummyFailingProvider()
    orchestrator.providers = {
        "dummy_working": working,
        "dummy_failing": failing,
    }

    # Run search across both
    stats = orchestrator.run_search(
        provider_names=["dummy_working", "dummy_failing"],
        keywords_override=["AI Innovation"],
        location_override="Frankfurt",
        limit_per_search=5,
    )

    # Verify that the failing provider did not stop the run
    assert stats["total_found"] == 3
    assert stats["prefiltered_company"] == 1
    assert stats["prefiltered_title"] >= 1

    # Check database records (query all prefilter statuses)
    jobs, count = ext_db.get_jobs(prefilter_status=None)
    assert count == 3
    by_ext = {j["external_id"]: j for j in jobs}

    # dummy-1: Accepted
    assert by_ext["dummy-1"]["prefilter_status"] == "accepted"

    # dummy-2: Filtered by title (werkstudent / assistant)
    assert by_ext["dummy-2"]["prefilter_status"] == "filtered_title"

    # dummy-3: Filtered by blocked company
    assert by_ext["dummy-3"]["prefilter_status"] == "filtered_company"


def test_external_runner_web_routes(tmp_path: Path):
    from job_search.core.database import DatabaseManager
    from job_search.web.app import init_app
    mock_db = DatabaseManager(db_path=tmp_path / "mock_app_jobs.db")
    app = init_app(mock_db)
    client = app.test_client()

    # 1. Status route
    r_status = client.get("/runner/external/status")
    assert r_status.status_code == 200
    data = r_status.get_json()
    assert "is_running" in data
    assert "status_text" in data

    # 2. Logs route
    r_logs = client.get("/runner/external/logs")
    assert r_logs.status_code == 200
    assert "logs" in r_logs.get_json()

    # 3. Stop when not running
    r_stop = client.post("/runner/external/stop")
    assert r_stop.status_code == 302


# ---------------------------------------------------------------------------
# 4. Regression tests for review fixes
# ---------------------------------------------------------------------------

def _make_orchestrator(tmp_path: Path, provider: BaseProvider, li_db: Path | None = None) -> ExternalSearchOrchestrator:
    ext_db = ExternalDatabaseManager(db_path=tmp_path / "ext.db")
    orch = ExternalSearchOrchestrator(config=load_config("config/config.yaml"), external_db=ext_db)
    orch.config.backup.enabled = False  # keep test snapshots out of data/backups
    orch.blocked_companies = frozenset()
    orch.matcher = LinkedInMatcher(db_path=li_db or tmp_path / "missing_li.db")
    orch.providers = {provider.name: provider}
    return orch


class _ListProvider(BaseProvider):
    name = "listprov"

    def __init__(self, jobs: list[dict[str, Any]]) -> None:
        self.jobs = jobs

    def search(self, keyword: str, location: str, limit: int = 10) -> list[dict[str, Any]]:
        return [dict(j) for j in self.jobs]


def _job(ext_id: str, title: str = "AI Solutions Architect", company: str = "Acme") -> dict[str, Any]:
    return {"source": "listprov", "external_id": ext_id, "title": title, "company_name": company}


def _run(orch: ExternalSearchOrchestrator) -> dict[str, Any]:
    return orch.run_search(provider_names=["listprov"], keywords_override=["AI"], location_override="Frankfurt")


def test_one_bad_job_does_not_drop_the_batch(tmp_path: Path):
    provider = _ListProvider([_job("a"), _job("bad", company=""), _job("c")])
    orch = _make_orchestrator(tmp_path, provider)

    stats = _run(orch)

    assert stats["errors"] == 1
    assert stats["new_inserted"] == 2
    ids = {j["external_id"] for j in orch.ext_db.get_jobs(prefilter_status=None)[0]}
    assert ids == {"a", "c"}


def test_stale_linkedin_match_is_cleared(tmp_path: Path, linkedin_db: Path):
    provider = _ListProvider([_job("m1", company="Cisco Systems")])
    orch = _make_orchestrator(tmp_path, provider, li_db=linkedin_db)
    _run(orch)
    job = orch.ext_db.get_jobs()[0][0]
    assert job["matched_linkedin_job_id"] == 101

    # Next run: the LinkedIn job is gone, so the posting no longer matches.
    orch.matcher = LinkedInMatcher(db_path=tmp_path / "missing_li.db")
    _run(orch)
    job = orch.ext_db.get_job(job["id"])
    assert job["matched_linkedin_job_id"] is None
    assert job["matched_linkedin_status"] is None
    assert job["matched_similarity"] is None


def test_stable_id_is_deterministic_across_processes():
    import os
    import subprocess
    import sys

    code = (
        "from job_search.scraping.external.providers import _stable_id;"
        "print(_stable_id('Acme', 'AI Lead', 'Berlin'))"
    )
    outs = {
        subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=True,
            env={**os.environ, "PYTHONHASHSEED": seed},
        ).stdout.strip()
        for seed in ("1", "2")
    }
    assert len(outs) == 1


def test_indeed_provider_handles_nan_and_formats_salary(monkeypatch: pytest.MonkeyPatch):
    import sys
    import types

    import pandas as pd

    from job_search.scraping.external.providers import IndeedProvider, _stable_id

    nan = float("nan")
    df = pd.DataFrame([
        {"id": nan, "title": "AI Lead", "company": "Acme", "location": "Berlin", "job_url": "https://x/1",
         "description": nan, "date_posted": nan, "min_amount": 50000.0, "max_amount": 65000.0,
         "currency": "EUR", "interval": "yearly"},
        {"id": "in-2", "title": "ML Engineer", "company": nan, "location": nan, "job_url": nan,
         "description": nan, "date_posted": nan, "min_amount": nan, "max_amount": nan,
         "currency": nan, "interval": nan},
    ])
    fake = types.ModuleType("jobspy")
    fake.scrape_jobs = lambda **kwargs: df
    monkeypatch.setitem(sys.modules, "jobspy", fake)

    results = IndeedProvider(delay_between_calls=0).search("AI", "Berlin", limit=5)

    assert len(results) == 1  # the row without a company is skipped
    job = results[0]
    assert job["external_id"] == _stable_id("Acme", "AI Lead", "Berlin")
    assert job["description"] == ""
    assert job["posted_at"] is None
    assert job["salary_info"] == "EUR 50,000 - 65,000 / yearly"
    assert "nan" not in {str(v) for v in job.values()}


def test_matcher_rejects_short_and_substring_companies(tmp_path: Path):
    db_path = tmp_path / "li.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE jobs (job_id INTEGER PRIMARY KEY, title TEXT, company_name TEXT, "
                 "application_status TEXT, is_selected INTEGER, cv_match_score REAL)")
    conn.executemany("INSERT INTO jobs VALUES (?, ?, ?, 'pending', NULL, NULL)", [
        (1, "Data Scientist", "Sapient"),
        (2, "Data Scientist", "AG"),  # normalizes to an empty name
    ])
    conn.commit()
    conn.close()
    matcher = LinkedInMatcher(db_path=db_path)

    assert matcher.find_match("SAP", "Data Scientist") is None
    assert matcher.find_match("GmbH", "Data Scientist") is None
    assert matcher.find_match("Sapient GmbH", "Data Scientist")["matched_linkedin_job_id"] == 1


def _li_db(tmp_path: Path, rows: list[tuple[int, str, str]]) -> Path:
    db_path = tmp_path / "li.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE jobs (job_id INTEGER PRIMARY KEY, title TEXT, company_name TEXT, "
                 "application_status TEXT, is_selected INTEGER, cv_match_score REAL)")
    conn.executemany("INSERT INTO jobs VALUES (?, ?, ?, 'pending', NULL, NULL)", rows)
    # Unrelated employers so word rarity (IDF) resembles a real corpus.
    conn.executemany("INSERT INTO jobs VALUES (?, 'Analyst', ?, 'pending', NULL, NULL)",
                     [(1000 + i, f"Filler{i} Business Solutions Global") for i in range(20)])
    conn.commit()
    conn.close()
    return db_path


def test_matcher_finds_company_variants_and_short_names(tmp_path: Path):
    matcher = LinkedInMatcher(db_path=_li_db(tmp_path, [
        (1, "Data Analyst", "Accenture"),
        (2, "Senior Applied AI Engineer (all genders)", "Accenture DACH"),
        (3, "Senior Consultant AI Specialist", "EY"),
        (4, "NPM Purchasing - Strategic Category Buyer", "Continental Industry"),
    ]))

    # The exact name "accenture" exists but the identical title is under a variant.
    assert matcher.find_match("Accenture", "Senior Applied AI Engineer (all genders)")[
        "matched_linkedin_job_id"] == 2
    assert matcher.find_match("EY Consulting GmbH", "Senior Consultant AI Specialist")[
        "matched_linkedin_job_id"] == 3
    assert matcher.find_match("Continental Group Sector ContiTech", "NPM Purchasing - Strategic Category Buyer")[
        "matched_linkedin_job_id"] == 4


def test_matcher_title_containment(tmp_path: Path):
    matcher = LinkedInMatcher(db_path=_li_db(tmp_path, [
        (1, "Consultant GenAI & Agentic AI (m/w/d) in Frankfurt (Main)", "Deloitte"),
        (2, "Head of Recruiting (m/w/d) in Frankfurt (Main)", "Deloitte"),
        (3, "AI Tech Consultant (all genders) - BCG Platinion", "BCG Platinion"),
        (4, "Senior Financial Analyst", "Abbott"),
        (5, "Sales Manager", "Adastra"),
        (6, "(Senior) Manager (m/f/d) M&A", "Heraeus"),
        (7, "Senior Project Engineer", "IPS-Integrated Project Services"),
    ]))

    # Location / company suffixes on the same role still match.
    assert matcher.find_match("Deloitte", "Consultant GenAI & Agentic AI (m/w/d)")["matched_linkedin_job_id"] == 1
    assert matcher.find_match("Deloitte", "Head of Recruiting (m/w/d)")["matched_linkedin_job_id"] == 2
    assert matcher.find_match("BCG Platinion", "AI Tech Consultant (all genders)")["matched_linkedin_job_id"] == 3
    # Seniority differences, generic two-word titles, "M&A" and company words inside titles do not.
    assert matcher.find_match("Abbott", "Financial Analyst") is None
    assert matcher.find_match("Adastra", "Sales Manager – AI Data Management & Digital Transformation") is None
    assert matcher.find_match("Heraeus", "Strategic Growth & Technology Ventures Senior Manager") is None
    assert matcher.find_match("IPS-Integrated Project Services", "Senior Electrical Engineer") is None


def test_matcher_rejects_lookalike_companies(tmp_path: Path):
    matcher = LinkedInMatcher(db_path=_li_db(tmp_path, [
        (1, "Senior Software Engineer (f/m/d)", "Awin Global"),
        (2, "Senior Sales Engineer", "Executas HR and Business Solutions"),
    ]))

    assert matcher.find_match("TechBiz Global GmbH", "Senior Software Engineer (f/m/d)") is None
    assert matcher.find_match("cbs Corporate Business Solutions", "Senior Sales Engineer") is None


def test_rematch_all_updates_stored_rows(tmp_path: Path):
    li_db = _li_db(tmp_path, [(1, "Data Engineer", "Acme Analytics")])
    orch = _make_orchestrator(tmp_path, DummyWorkingProvider(), li_db=li_db)
    keep_id, _ = orch.ext_db.upsert_job({"source": "x", "external_id": "1", "title": "Data Engineer",
                                         "company_name": "Acme Analytics"})
    stale_id, _ = orch.ext_db.upsert_job({"source": "x", "external_id": "2", "title": "Cook",
                                          "company_name": "Other Co", "matched_linkedin_job_id": 1,
                                          "matched_similarity": 0.7})

    stats = orch.rematch_all()

    assert stats == {"checked": 2, "matched": 1, "added": 1, "removed": 1, "changed": 0}
    assert orch.ext_db.get_job(keep_id)["matched_linkedin_job_id"] == 1
    assert orch.ext_db.get_job(stale_id)["matched_linkedin_job_id"] is None
    assert orch.ext_db.get_job(stale_id)["matched_similarity"] is None


def test_language_backfill_runs_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "ext.db"
    ExternalDatabaseManager(db_path=db_path)
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("PRAGMA user_version").fetchone()[0] >= 1
    conn.close()

    calls = []
    monkeypatch.setattr(ExternalDatabaseManager, "_backfill_language", staticmethod(lambda c: calls.append(c)))
    ExternalDatabaseManager(db_path=db_path)
    assert calls == []


@pytest.fixture
def _external_ai(monkeypatch: pytest.MonkeyPatch, config_dir: Path):
    """external_ai with a real PromptManager on test config and a fake Gemini client."""
    from types import SimpleNamespace

    from job_search.ai import external_ai
    from job_search.ai.prompt_manager import PromptManager

    monkeypatch.setattr(external_ai, "PromptManager", lambda: PromptManager(
        prompts_path=str(config_dir / "prompts.yaml"),
        cv_path=str(config_dir / "cv.yaml"),
        draft_cover_letter_path=str(config_dir / "missing_draft.txt"),
    ))
    monkeypatch.setattr(external_ai, "load_secrets", lambda: SimpleNamespace(gemini_api_keys=["test-key"]))

    replies: list[str] = []
    fake_client = SimpleNamespace(models=SimpleNamespace(
        generate_content=lambda **kw: SimpleNamespace(text=replies.pop(0))
    ))
    monkeypatch.setattr(external_ai.genai, "Client", lambda api_key: fake_client)
    return external_ai, replies


_EXT_JOB = {"id": 1, "title": "AI Lead", "company_name": "Acme", "location": "Berlin", "description": "Build AI."}


def test_screen_external_job_runs(_external_ai):
    external_ai, replies = _external_ai
    replies.append('{"cv_match_score": 0.8, "archetype": "a", "reasoning": "fits"}')

    res = external_ai.screen_external_job(_EXT_JOB, config=load_config("config/config.yaml"))

    assert res == {"cv_match_score": 0.8, "archetype": "A", "screening_reasoning": "fits"}


def test_generate_external_cover_letter_runs(_external_ai):
    external_ai, replies = _external_ai
    replies.append("Dear Hiring Team,\n\nI am applying.")

    text = external_ai.generate_external_cover_letter(_EXT_JOB, config=load_config("config/config.yaml"))

    assert "I am applying." in text

def test_generate_external_cover_letter_preserves_paragraphs(_external_ai):
    external_ai, replies = _external_ai
    replies.append("Dear Hiring Team,\n\nParagraph one.\n\nParagraph two.\n\nSincerely,\nCandidate")

    text = external_ai.generate_external_cover_letter(_EXT_JOB, config=load_config("config/config.yaml"))

    assert "Paragraph one.\n\nParagraph two." in text


def test_filter_counts_match_results_under_other_filters(ext_db: ExternalDatabaseManager):
    """The number next to a filter option equals the result count when it is ticked."""
    rows = [
        ("indeed", "1", "LinkedIn: Unscreened", 1, "pending", "Wir suchen einen Data Scientist für unser Team und die Entwicklung von Modellen."),
        ("indeed", "2", "LinkedIn: Unscreened", 2, "applied", "We are looking for an engineer to join the team and build models."),
        ("arbeitsagentur", "3", "LinkedIn: Unscreened", 3, "pending", "We are looking for an engineer to join the team and build models."),
        ("arbeitsagentur", "4", None, None, "pending", "Wir suchen einen Data Scientist für unser Team und die Entwicklung von Modellen."),
        ("indeed", "5", "LinkedIn: Applied", 5, "skipped", "We are looking for an engineer to join the team and build models."),
    ]
    for src, ext_id, li_status, li_id, status, desc in rows:
        ext_db.upsert_job({
            "source": src, "external_id": ext_id, "title": f"Job {ext_id}", "company_name": "Acme",
            "matched_linkedin_status": li_status, "matched_linkedin_job_id": li_id,
            "application_status": status, "description": desc,
        })

    active = {"source": ["indeed"], "application_status": "pending", "matched_only": ["unscreened"]}
    facets = ext_db.get_filter_counts(**active)

    def count(**overrides):
        return ext_db.get_jobs(**{**active, **overrides})[1]

    # Each option's count equals the result of selecting only that option in its own group.
    assert facets["by_linkedin_status"]["unscreened"] == count(matched_only=["unscreened"]) == 1
    assert facets["by_linkedin_status"]["net_new"] == count(matched_only=["net_new"]) == 0
    assert facets["by_source"]["arbeitsagentur"] == count(source=["arbeitsagentur"]) == 1
    assert facets["by_status"]["applied"] == count(application_status="applied") == 1
    assert facets["by_status"]["all"] == count(application_status=None) == 2
    assert facets["by_language"]["de"] == count(language="de") == 1

    # The whole-table stats are unchanged by filters.
    assert ext_db.get_stats()["by_linkedin_status"]["unscreened"] == 3
