import pytest
from job_search.core.database import DatabaseManager
from job_search.web.app import (
    _company_counts_cache,
    _get_cached_company_counts,
    _invalidate_company_counts_cache,
)


@pytest.fixture
def clean_db(tmp_path):
    path = tmp_path / "test_perf.db"
    db = DatabaseManager(str(path))
    yield db
    db.close()


def test_job_descriptions_storage_separation(clean_db):
    db = clean_db
    job_id = 9001
    db.insert_job(job_id, "python", "berlin", title="Backend Engineer", scope="local")
    db.update_job_details(job_id, {
        "title": "Backend Engineer",
        "company_name": "Tech Corp",
        "description": "Looking for senior Python dev.",
        "companyDescription": "Fast-growing AI startup.",
        "formattedLocation": "Berlin, Germany",
    })

    # 1. Verify get_job_details fetches description seamlessly from job_descriptions
    details = db.get_job_details(job_id)
    assert details is not None
    assert details.description == "Looking for senior Python dev."

    # 2. Verify get_selected_job also gets the description
    sel = db.get_selected_job(job_id)
    assert sel is not None
    assert sel.description == "Looking for senior Python dev."

    # 3. Verify underlying SQL separation: jobs table has NULL, job_descriptions has text
    with db._cursor() as cur:
        row_jobs = cur.execute("SELECT description, companyDescription FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        assert row_jobs[0] is None
        assert row_jobs[1] is None

        row_desc = cur.execute(
            "SELECT description, companyDescription FROM job_descriptions WHERE job_id = ?", (job_id,)
        ).fetchone()
        assert row_desc is not None
        assert row_desc[0] == "Looking for senior Python dev."
        assert row_desc[1] == "Fast-growing AI startup."

    # 4. Verify cascade deletion
    db.delete_job(job_id)
    with db._cursor() as cur:
        assert cur.execute("SELECT COUNT(*) FROM jobs WHERE job_id = ?", (job_id,)).fetchone()[0] == 0
        assert cur.execute("SELECT COUNT(*) FROM job_descriptions WHERE job_id = ?", (job_id,)).fetchone()[0] == 0


def test_user_version_migration(clean_db, tmp_path):
    db = clean_db
    with db._cursor() as cur:
        v = cur.execute("PRAGMA user_version").fetchone()[0]
        assert v >= 21

    # Reopening should preserve version
    db_path = str(tmp_path / "test_perf.db")
    db2 = DatabaseManager(db_path)
    with db2._cursor() as cur:
        v2 = cur.execute("PRAGMA user_version").fetchone()[0]
        assert v2 == v
    db2.close()


def test_include_expired_filter(clean_db):
    db = clean_db
    # Insert active job
    db.insert_job(8001, "python", "berlin", title="Active Job", scope="local")
    db.update_job_details(8001, {"company_name": "ActiveCo", "formattedLocation": "Berlin"})

    # Insert expired job
    db.insert_job(8002, "python", "berlin", title="Expired Job", scope="local")
    db.update_job_details(8002, {"company_name": "ExpiredCo", "formattedLocation": "Berlin"})
    with db._cursor() as cur:
        cur.execute("UPDATE jobs SET application_status = 'expired' WHERE job_id = 8002")

    # When include_expired=False (default on web all-jobs view), expired job is excluded
    jobs, total = db.get_all_jobs(scope="all", include_expired=False)
    job_ids = [j.job_id for j in jobs]
    assert total == 1
    assert 8001 in job_ids
    assert 8002 not in job_ids

    # When include_expired=True, both jobs appear
    jobs_all, total_all = db.get_all_jobs(scope="all", include_expired=True)
    job_ids_all = [j.job_id for j in jobs_all]
    assert total_all == 2
    assert 8001 in job_ids_all
    assert 8002 in job_ids_all

    # When filtering explicitly by status='expired', it always shows expired jobs
    jobs_exp, total_exp = db.get_all_jobs(scope="all", status="expired", include_expired=False)
    assert total_exp == 1
    assert jobs_exp[0].job_id == 8002

    # Verify get_company_counts respects include_expired
    counts_active = dict(db.get_company_counts(scope="all", include_expired=False))
    assert "ActiveCo" in counts_active
    assert "ExpiredCo" not in counts_active

    counts_all = dict(db.get_company_counts(scope="all", include_expired=True))
    assert "ActiveCo" in counts_all
    assert "ExpiredCo" in counts_all


def test_company_counts_cache(clean_db):
    db = clean_db
    _invalidate_company_counts_cache()

    db.insert_job(7001, "python", "berlin", title="Dev", scope="local")
    db.update_job_details(7001, {"company_name": "CachedCo", "formattedLocation": "Berlin"})

    # First call fills cache
    counts1 = _get_cached_company_counts(db, scope="all", include_expired=True)
    assert len(counts1) == 1
    assert counts1[0][0] == "CachedCo"
    assert len(_company_counts_cache) == 1

    # Add another job directly in SQL without invalidating cache
    db.insert_job(7002, "python", "berlin", title="Dev 2", scope="local")
    db.update_job_details(7002, {"company_name": "NewCo", "formattedLocation": "Berlin"})

    # Second call returns cached value
    counts_cached = _get_cached_company_counts(db, scope="all", include_expired=True)
    assert len(counts_cached) == 1

    # Invalidate cache
    _invalidate_company_counts_cache()
    assert len(_company_counts_cache) == 0

    # Third call gets fresh data
    counts_fresh = _get_cached_company_counts(db, scope="all", include_expired=True)
    assert len(counts_fresh) == 2


def test_include_expired_web_ui(tmp_path):
    from job_search.web.app import init_app

    db_path = str(tmp_path / "web_test.db")
    db = DatabaseManager(db_path)
    db.insert_job(9101, "python", "berlin", title="Active Alpha Listing", scope="local")
    db.update_job_details(9101, {"company_name": "TestCo", "formattedLocation": "Berlin"})
    db.insert_job(9102, "python", "berlin", title="Stale Beta Listing", scope="local")
    db.update_job_details(9102, {"company_name": "TestCo", "formattedLocation": "Berlin"})
    with db._cursor() as cur:
        cur.execute("UPDATE jobs SET application_status = 'expired' WHERE job_id = 9102")

    app = init_app(db)
    app.config["TESTING"] = True

    with app.test_client() as client:
        # Default all-jobs view: hides expired, button offers "Include expired"
        resp = client.get("/jobs/all")
        html = resp.get_data(as_text=True)
        assert "Active Alpha Listing" in html
        assert "Stale Beta Listing" not in html
        assert "Include expired" in html

        # With inc_exp=1: includes expired, button shows "Expired included" with active style
        resp_exp = client.get("/jobs/all?inc_exp=1")
        html_exp = resp_exp.get_data(as_text=True)
        assert "Active Alpha Listing" in html_exp
        assert "Stale Beta Listing" in html_exp
        assert "Expired included" in html_exp
        assert "btn-warning" in html_exp
        assert "inc_exp=1" in html_exp


