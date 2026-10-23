from __future__ import annotations

import pytest

from job_search.core.database import (
    DatabaseManager,
    is_potentially_remote,
)


def test_is_potentially_remote_title():
    assert is_potentially_remote("Senior Software Engineer (Remote)", "Work with us.")
    assert is_potentially_remote("Account Executive - 100% Remote", "Great role.")
    assert is_potentially_remote("Procurement Manager - Fully Remote", "Apply now.")
    assert is_potentially_remote("Data Analyst - Home Office", "Berlin based company.")


def test_is_potentially_remote_description():
    assert is_potentially_remote("Software Engineer", "This role is 100% remote within Germany.")
    assert is_potentially_remote("Product Manager", "We are a remote-first team based in Berlin.")
    assert is_potentially_remote("Backend Developer", "Work from anywhere in Germany.")
    assert is_potentially_remote("Frontend Developer", "Location: Remote.")
    assert is_potentially_remote("Sales Lead", "Location: Berlin office or remote in Germany.")
    assert is_potentially_remote("Operations Manager", "Office optional in Berlin-Mitte or work ortsunabhängig.")


def test_is_potentially_remote_negative_clauses():
    # Negative phrases should return False
    assert not is_potentially_remote(
        "Business Development Manager",
        "A hybrid working model. (This role is not open to 100% remote.)"
    )
    assert not is_potentially_remote(
        "Marketing Specialist",
        "This is not a fully remote role and requires on-site attendance."
    )
    assert not is_potentially_remote(
        "Data Analyst",
        "Please note: not available as a fully remote position."
    )


def test_is_potentially_remote_technical_and_perks():
    # Technical "remote sensing" or "remote control"
    assert not is_potentially_remote(
        "Earth Observation Specialist",
        "Experience in remote sensing and GIS applications."
    )
    # Conditional pregnancy perk
    assert not is_potentially_remote(
        "Software Engineer",
        "We offer regular company events and 100% remote work option during pregnancy."
    )


def test_database_potentially_remote_filter(tmp_path):
    db_path = tmp_path / "test_pot_remote.db"
    db = DatabaseManager(db_path)

    # Insert test jobs
    with db._cursor() as cur:
        cur.execute("""
            INSERT INTO jobs (job_id, title, description, scraped, search_scope, potentially_remote)
            VALUES (101, 'Remote Dev', 'Some text', 1, 'wide', 1),
                   (102, 'Onsite Dev', 'Office only', 1, 'wide', 0),
                   (103, 'Selected Remote', 'Remote role', 1, 'local', 1),
                   (104, 'Selected Onsite', 'Office role', 1, 'local', 0)
        """)
        cur.execute("UPDATE jobs SET is_selected = 1 WHERE job_id IN (103, 104)")

    # Filter get_all_jobs
    jobs, total = db.get_all_jobs(scope="wide", potentially_remote_filter="1")
    assert total == 1
    assert jobs[0].job_id == 101
    assert jobs[0].potentially_remote == 1

    jobs_all, total_all = db.get_all_jobs(scope="wide")
    assert total_all == 2

    # Filter get_selected_jobs
    sel_jobs, sel_total = db.get_selected_jobs(potentially_remote_filter="1")
    assert sel_total == 1
    assert sel_jobs[0].job_id == 103

    db.close()


def test_web_routes_potentially_remote_filter(db: DatabaseManager) -> None:
    from job_search.web.app import init_app
    app = init_app(db)
    app.config["TESTING"] = True

    # Setup jobs: 1 potentially remote, 1 not
    db.insert_job(50001, "kw", "loc1")
    db.insert_job(50002, "kw", "loc2")
    db.update_job_details(50001, {
        "title": "Remote Software Engineer",
        "description": "100% remote within Germany.",
        "company_name": "RemoteCo",
        "potentially_remote": 1,
    })
    db.update_job_details(50002, {
        "title": "Onsite Office Manager",
        "description": "Must be in office 5 days.",
        "company_name": "OnsiteCo",
        "potentially_remote": 0,
    })

    with app.test_client() as client:
        # 1. All jobs page
        resp_all = client.get("/jobs/all")
        assert resp_all.status_code == 200
        assert b"RemoteCo" in resp_all.data
        assert b"OnsiteCo" in resp_all.data

        resp_all_pr = client.get("/jobs/all?pr=1")
        assert resp_all_pr.status_code == 200
        assert b"RemoteCo" in resp_all_pr.data
        assert b"OnsiteCo" not in resp_all_pr.data

        # 2. Wide jobs page
        with db._cursor() as cur:
            cur.execute("UPDATE jobs SET search_scope = 'wide' WHERE job_id IN (50001, 50002)")

        resp_wide = client.get("/wide?pr=1")
        assert resp_wide.status_code == 200
        assert b"RemoteCo" in resp_wide.data
        assert b"OnsiteCo" not in resp_wide.data

        # 3. Selected jobs page
        with db._cursor() as cur:
            cur.execute("UPDATE jobs SET is_selected = 1, search_scope = 'local' WHERE job_id IN (50001, 50002)")

        resp_sel = client.get("/jobs?pr=1")
        assert resp_sel.status_code == 200
        assert b"RemoteCo" in resp_sel.data
        assert b"OnsiteCo" not in resp_sel.data

        # 4. Unscreened jobs page
        with db._cursor() as cur:
            cur.execute("UPDATE jobs SET is_selected = NULL, cv_match_score = NULL, prefilter_reason = NULL WHERE job_id IN (50001, 50002)")

        resp_unscreened = client.get("/jobs/unscreened?pr=1")
        assert resp_unscreened.status_code == 200
        assert b"RemoteCo" in resp_unscreened.data
        assert b"OnsiteCo" not in resp_unscreened.data

