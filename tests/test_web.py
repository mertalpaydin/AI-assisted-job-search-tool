"""Tests for web UI routes including German level filtering."""
from __future__ import annotations

from unittest.mock import patch

import pytest
from job_search.core.database import DatabaseManager, ScreeningResult
from job_search.web.app import init_app


@pytest.fixture()
def client(db: DatabaseManager):
    app = init_app(db)
    app.config["TESTING"] = True
    with app.test_client() as client:
        yield client


@pytest.fixture()
def configured_client(db: DatabaseManager):
    """A client whose app has a Config, which the generate routes require."""
    from job_search.core.config import Config

    app = init_app(db, config=Config.model_validate({
        "search": {
            "keywords": ["AI Engineer"],
            "locations": [{"geo_id": "1", "name": "Frankfurt"}],
        },
    }))
    app.config["TESTING"] = True
    with app.test_client() as client:
        yield client


def test_jobs_route_german_filter(db: DatabaseManager, client) -> None:
    # Setup test jobs
    db.insert_job(40001, "kw", "loc1")
    db.insert_job(40002, "kw", "loc2")
    db.update_job_details(40001, {"title": "Python Eng", "company_name": "Co 1"})
    db.update_job_details(40002, {"title": "Data Eng", "company_name": "Co 2"})
    db.save_screening_result(40001, ScreeningResult(0.9, "none", True, "Reason"))
    db.save_screening_result(40002, ScreeningResult(0.8, "high", True, "Reason"))

    # Selected jobs filtered by German=none
    response = client.get("/jobs?german=none")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Python Eng" in html
    assert "Data Eng" not in html

    # Selected jobs filtered by German=high
    response = client.get("/jobs?german=high")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Data Eng" in html
    assert "Python Eng" not in html

    # All jobs filtered by German=max_low
    response = client.get("/jobs/all?german=max_low")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Python Eng" in html
    assert "Data Eng" not in html


def test_clean_cover_letter_text() -> None:
    from job_search.utils.formatting import clean_cover_letter_text

    raw = "Dear Manager,\n\n\nI am writing to apply.\n\nThank you.\n\n"
    expected = "Dear Manager,\nI am writing to apply.\nThank you."
    assert clean_cover_letter_text(raw) == expected
    assert clean_cover_letter_text(None) == ""


def test_cover_letter_update_and_rendering(db: DatabaseManager, client) -> None:
    db.insert_job(50001, "kw", "loc")
    db.update_job_details(50001, {"title": "AI Engineer", "company_name": "AI Co"})
    db.save_screening_result(50001, ScreeningResult(0.95, "none", True, "Great candidate"))
    
    # Post cover letter text with paragraph breaks
    raw_cl = "Paragraph 1\n\nParagraph 2\n\nParagraph 3"
    res = client.post(
        "/jobs/50001/cover-letter/update",
        data={"cover_letter_text": raw_cl},
        follow_redirects=True,
    )
    assert res.status_code == 200

    # Verify database retains original paragraph breaks for Web UI display
    job = db.get_selected_job(50001)
    assert job is not None
    assert job.cover_letter_text == raw_cl

    # Verify detail HTML includes non-scrollable textarea, JS formatting logic, and Generate PDF button
    html = res.get_data(as_text=True)
    assert "overflow: hidden" in html
    assert "textarea.value.replace(/\\r\\n/g, \"\\n\").replace(/\\n\\s*\\n+/g, \"\\n\")" in html
    assert "Paragraph 1\n\nParagraph 2\n\nParagraph 3" in html
    assert "Generate PDF" in html


def test_get_a_or_an_article() -> None:
    from job_search.export.latex_exporter import get_a_or_an
    assert get_a_or_an("AI Engineer") == "an"
    assert get_a_or_an("ERP Specialist") == "an"
    assert get_a_or_an("Data Scientist") == "a"
    assert get_a_or_an("ML Engineer") == "an"
    assert get_a_or_an("Procurement Manager") == "a"


def test_cover_letter_pdf_route(db: DatabaseManager, client, tmp_path) -> None:
    from unittest.mock import patch
    db.insert_job(60001, "kw", "loc")
    db.update_job_details(60001, {"title": "Data Engineer", "company_name": "Tech Corp"})
    db.save_screening_result(60001, ScreeningResult(0.9, "none", True, "Reason"))
    db.save_cover_letter(60001, "Dear Hiring Manager,\n\nI am writing to express my interest in the role.\n\nSincerely,\nTest Applicant", "model", 0)

    # Use isolated tmp_path for test PDF output so real export directories are not affected
    dummy_pdf = tmp_path / "Applicant_Name_CoverLetter_Tech_Corp.pdf"
    dummy_pdf.write_bytes(b"%PDF-1.4 header test content " + b"0" * 1000)

    with patch("job_search.export.latex_exporter.generate_cover_letter_pdf", return_value=dummy_pdf):
        # Test direct GET download
        res = client.get("/jobs/60001/cover-letter/pdf")
        assert res.status_code == 200
        assert res.mimetype == "application/pdf"
        assert len(res.data) > 1000

        # Test POST with live unsaved overrides returning JSON status
        post_res = client.post(
            "/jobs/60001/cover-letter/pdf",
            data={
                "job_title": "AI Architect",
                "company_name": "Live Corp",
                "cover_letter_text": "Dear Hiring Manager,\n\nLive unsaved edit text.\n\nSincerely,\nTest Applicant",
            },
        )
        assert post_res.status_code == 200
        json_data = post_res.get_json()
        assert json_data["success"] is True


def test_cover_letter_short_and_long_generation(db: DatabaseManager, tmp_path) -> None:
    from pypdf import PdfReader
    from job_search.export.latex_exporter import generate_cover_letter_pdf

    db.insert_job(70001, "kw", "loc")
    db.update_job_details(70001, {"title": "AI Engineer", "company_name": "Test Co"})
    db.save_screening_result(70001, ScreeningResult(0.9, "none", True, "Reason"))

    # 1. Short cover letter
    short_text = "Dear Hiring Manager,\n\nShort cover letter test body.\n\nSincerely,\nApplicant Name"
    short_pdf = generate_cover_letter_pdf(
        70001, db, ".", output_pdf_path=tmp_path / "short.pdf", override_cl_text=short_text
    )
    assert short_pdf.exists()
    assert len(PdfReader(short_pdf).pages) == 1

    # 2. Long cover letter
    long_text = "Dear Hiring Manager,\n\n" + ("Paragraph text detailing machine learning projects and AI pipeline architectures. " * 8 + "\n\n") * 3 + "Sincerely,\nApplicant Name"
    long_pdf = generate_cover_letter_pdf(
        70001, db, ".", output_pdf_path=tmp_path / "long.pdf", override_cl_text=long_text
    )
    assert long_pdf.exists()
    assert len(PdfReader(long_pdf).pages) == 1

def test_quick_action_redirect_preserves_referrer_filters(db: DatabaseManager, client) -> None:
    db.insert_job(80001, "kw", "loc")
    db.update_job_details(80001, {"title": "Dev Ops", "company_name": "Cloud Co", "applyMethod": '{"easyApplyUrl": "http://example.com"}'})
    db.save_screening_result(80001, ScreeningResult(0.9, "none", True, "Pass"))

    target_referrer = "/jobs?page=1&sort=created_at&dir=desc&status=pending&min_match=0.85&apply_type=easy"
    
    # POST quick-apply sending Referer header
    res = client.post(
        "/jobs/80001/quick-apply",
        data={"status_filter": "pending"},
        headers={"Referer": target_referrer},
    )
    assert res.status_code == 302
    assert res.headers["Location"] == target_referrer


def test_company_inclusion_filter_web(db: DatabaseManager, client) -> None:
    db.insert_job(90001, "kw", "loc1")
    db.insert_job(90002, "kw", "loc2")
    db.update_job_details(90001, {"title": "Frontend Dev", "company_name": "Web Corp"})
    db.update_job_details(90002, {"title": "Backend Dev", "company_name": "Server Corp"})
    db.save_screening_result(90001, ScreeningResult(0.9, "none", True, "Pass"))
    db.save_screening_result(90002, ScreeningResult(0.85, "none", True, "Pass"))

    # Test inc parameter in web route
    res = client.get("/jobs?inc=Web+Corp")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "Frontend Dev" in html
    assert "Backend Dev" not in html
    assert "1 selected" in html
    assert "Filtered by company:" in html
    assert "Clear all filters" in html

    # Verify that filter and sort links retain the inc parameter
    assert "inc=Web%20Corp" in html or "inc=Web+Corp" in html
    assert 'href="/jobs/all"' in html or 'href="/jobs"' in html

    # Verify filtering further with status=pending retains the company filter
    res_status = client.get("/jobs?inc=Web+Corp&status=pending")
    assert res_status.status_code == 200
    html_status = res_status.get_data(as_text=True)
    assert "Frontend Dev" in html_status
    assert "Backend Dev" not in html_status
    assert "Filtered by company:" in html_status
    assert "inc=Web%20Corp" in html_status or "inc=Web+Corp" in html_status


def test_cover_letter_delete_route(db: DatabaseManager, client) -> None:
    db.insert_job(95001, "kw", "loc")
    db.update_job_details(95001, {"title": "Fullstack Dev", "company_name": "Tech Corp"})
    db.save_screening_result(95001, ScreeningResult(0.9, "none", True, "Pass"))
    db.save_cover_letter(95001, "Original Cover Letter", "gemini-3-flash", 0)

    # Verify cover letter exists before delete
    assert db.has_successful_cover_letter(95001)

    # Post to delete cover letter
    res = client.post("/jobs/95001/cover-letter/delete", follow_redirects=True)
    assert res.status_code == 200

    # Verify DB state: cover letter row removed, user_cl_approved=0, application_status='skipped'
    assert not db.has_successful_cover_letter(95001)
    job = db.get_selected_job(95001)
    assert job is not None
    assert job.user_cl_approved == 0
    assert job.application_status == "skipped"


def test_cover_letter_regenerate_route(db: DatabaseManager, client) -> None:
    db.insert_job(95002, "kw", "loc")
    db.update_job_details(95002, {"title": "ML Engineer", "company_name": "AI Corp"})
    db.save_screening_result(95002, ScreeningResult(0.95, "none", True, "Pass"))
    db.save_cover_letter(95002, "Old Cover Letter", "gemini-3-flash", 0)

    # Post to regenerate cover letter
    res = client.post("/jobs/95002/cover-letter/regenerate", follow_redirects=True)
    assert res.status_code == 200

    # Verify DB state: cover letter row removed, user_cl_approved=1, job is in get_jobs_pending_cover_letter
    assert not db.has_successful_cover_letter(95002)
    job = db.get_selected_job(95002)
    assert job is not None
    assert job.user_cl_approved == 1
    pending = db.get_jobs_pending_cover_letter(mode="user_approval")
    assert 95002 in pending




# ---------------------------------------------------------------------------
# Recruiter message
#
# The one route in this UI that calls Gemini inside the request, so the tests
# monkeypatch the generator and assert the plumbing around it: the length is
# validated, the result is persisted, and a failure comes back as JSON rather
# than a traceback.
# ---------------------------------------------------------------------------

def _seed_job(db: DatabaseManager, job_id: int) -> None:
    db.insert_job(job_id, "kw", "loc")
    db.update_job_details(job_id, {"title": "AI Engineer", "company_name": "Acme"})
    db.save_screening_result(job_id, ScreeningResult(0.9, "none", True, "Pass"))


def test_recruiter_message_generate_saves_and_returns_json(
    db: DatabaseManager, configured_client, monkeypatch
) -> None:
    _seed_job(db, 96001)

    from job_search.ai import recruiter_message as rm
    monkeypatch.setattr(
        rm, "generate_recruiter_message",
        lambda **kw: f"Hi, about the {kw['length']} role.",
    )

    res = configured_client.post(
        "/jobs/96001/recruiter-message/generate", data={"length": "inmail"}
    )
    assert res.status_code == 200
    payload = res.get_json()
    assert payload["success"] is True
    assert payload["kind"] == "inmail"
    assert payload["chars"] == len(payload["text"])
    assert payload["limit"] == 1500

    job = db.get_selected_job(96001)
    assert job.recruiter_message == payload["text"]
    assert job.recruiter_message_kind == "inmail"
    assert job.recruiter_message_at is not None


def test_recruiter_message_generate_rejects_unknown_length(
    db: DatabaseManager, configured_client
) -> None:
    _seed_job(db, 96002)
    res = configured_client.post(
        "/jobs/96002/recruiter-message/generate", data={"length": "telegram"}
    )
    assert res.status_code == 400
    assert "telegram" in res.get_json()["error"]
    assert db.get_selected_job(96002).recruiter_message is None


def test_recruiter_message_generate_reports_failure_as_json(
    db: DatabaseManager, configured_client, monkeypatch
) -> None:
    """A provider failure must not leave a half-written message behind."""
    _seed_job(db, 96003)

    from job_search.ai import recruiter_message as rm

    def _boom(**kw):
        raise rm.RecruiterMessageError("No Gemini API keys configured.")

    monkeypatch.setattr(rm, "generate_recruiter_message", _boom)

    res = configured_client.post(
        "/jobs/96003/recruiter-message/generate", data={"length": "note"}
    )
    assert res.status_code == 502
    assert "No Gemini API keys" in res.get_json()["error"]
    assert db.get_selected_job(96003).recruiter_message is None


def test_recruiter_message_update_and_clear(db: DatabaseManager, client) -> None:
    _seed_job(db, 96004)
    db.save_recruiter_message(96004, "Generated draft", kind="note")

    res = client.post(
        "/jobs/96004/recruiter-message/update",
        data={"recruiter_message": "  My edited draft  ", "source": "detail"},
        follow_redirects=True,
    )
    assert res.status_code == 200
    job = db.get_selected_job(96004)
    assert job.recruiter_message == "My edited draft"
    # An edit must not erase which form the text was generated as.
    assert job.recruiter_message_kind == "note"

    # Saving an empty box clears the message rather than storing "".
    client.post(
        "/jobs/96004/recruiter-message/update",
        data={"recruiter_message": "   ", "source": "detail"},
        follow_redirects=True,
    )
    assert db.get_selected_job(96004).recruiter_message is None


def test_recruiter_message_delete_route(db: DatabaseManager, client) -> None:
    _seed_job(db, 96005)
    db.save_recruiter_message(96005, "Draft to remove", kind="inmail")

    res = client.post("/jobs/96005/recruiter-message/delete",
                      data={"source": "detail"}, follow_redirects=True)
    assert res.status_code == 200
    job = db.get_selected_job(96005)
    assert job.recruiter_message is None
    assert job.recruiter_message_kind is None
    assert job.recruiter_message_at is None


def test_recruiter_message_routes_404_on_unknown_job(client) -> None:
    assert client.post("/jobs/99999/recruiter-message/update",
                       data={"recruiter_message": "x"}).status_code == 404
    assert client.post("/jobs/99999/recruiter-message/delete").status_code == 404


def test_job_detail_renders_the_recruiter_card(db: DatabaseManager, client) -> None:
    _seed_job(db, 96006)
    db.save_recruiter_message(96006, "Existing draft", kind="inmail")

    body = client.get("/jobs/96006").get_data(as_text=True)
    assert "Recruiter Message" in body
    assert "Existing draft" in body
    # The card must open on the length the message was generated as.
    assert '"inmail"' in body
    assert '"note": 300' in body or '"note":300' in body


def test_job_detail_renders_scrape_date(db: DatabaseManager, client) -> None:
    from job_search.web.app import long_date_filter
    _seed_job(db, 96007)
    res = client.get("/jobs/96007")
    assert res.status_code == 200
    body = res.get_data(as_text=True)
    assert "Scrape Date" in body
    job = db.get_selected_job(96007)
    assert job is not None and job.created_at is not None
    assert long_date_filter(job.created_at) in body
    # Verify format like 'September 12, 2026'
    assert long_date_filter("2026-09-12 14:30:00") == "September 12, 2026"


def test_pipeline_stats_caching_and_invalidation(db: DatabaseManager, client) -> None:
    from job_search.web.app import _get_cached_pipeline_stats, _invalidate_pipeline_stats_cache, _pipeline_stats_cache

    _invalidate_pipeline_stats_cache()
    stats1 = _get_cached_pipeline_stats(db)
    assert len(_pipeline_stats_cache) == 1

    # Second call uses cache
    stats2 = _get_cached_pipeline_stats(db)
    assert stats1 is stats2

    # Invalidation clears the cache
    _invalidate_pipeline_stats_cache()
    assert len(_pipeline_stats_cache) == 0

    # Post route invalidates cache
    _get_cached_pipeline_stats(db)
    assert len(_pipeline_stats_cache) == 1
    _seed_job(db, 96008)
    client.post("/jobs/96008/status", data={"status": "applied"})
    assert len(_pipeline_stats_cache) == 0


def test_assistant_routes_404_on_unknown_job(client) -> None:
    assert client.post("/jobs/99999/assistant/chat", json={"message": "hello"}).status_code == 404
    assert client.get("/jobs/99999/assistant/history").status_code == 404
    assert client.post("/jobs/99999/assistant/clear").status_code == 404


def test_assistant_chat_validation(db: DatabaseManager, client) -> None:
    _seed_job(db, 96009)
    # Empty message
    res = client.post("/jobs/96009/assistant/chat", json={"message": "   "})
    assert res.status_code == 400
    assert "Message cannot be empty" in res.get_json()["error"]


def test_assistant_chat_success_and_clear(db: DatabaseManager, configured_client, tmp_path) -> None:
    from unittest.mock import patch, MagicMock

    _seed_job(db, 96010)
    mock_reply = "I am an AI assistant and you are a great fit."
    mock_history = [
        {"role": "user", "content": "Hello", "timestamp": "2026-09-21 10:00:00"},
        {"role": "model", "content": mock_reply, "timestamp": "2026-09-21 10:00:05"},
    ]

    secrets_mock = MagicMock()
    secrets_mock.gemini_api_keys = ["test-key-1"]

    with patch("job_search.core.config.load_secrets", return_value=secrets_mock), \
         patch("job_search.ai.assistant.ask_assistant", return_value=(mock_reply, mock_history)):
        res = configured_client.post(
            "/jobs/96010/assistant/chat",
            json={"message": "Hello", "context_types": ["job_description", "cv"]},
        )
        assert res.status_code == 200
        data = res.get_json()
        assert data["success"] is True
        assert data["reply"] == mock_reply
        assert len(data["history"]) == 2
        assert data["chat_file"] is not None

        # Verify job row updated with chat file
        job = db.get_selected_job(96010)
        assert job is not None
        assert job.assistant_chat_file == data["chat_file"]

        # Test history endpoint
        hist_res = configured_client.get("/jobs/96010/assistant/history")
        assert hist_res.status_code == 200
        hist_data = hist_res.get_json()
        assert hist_data["success"] is True
        assert len(hist_data["history"]) == 2

        # Test job_detail page renders the card
        detail_res = configured_client.get("/jobs/96010")
        assert detail_res.status_code == 200
        body = detail_res.get_data(as_text=True)
        assert "AI Application Assistant" in body
        assert "Recruiter Message" in body
        assert body.index("AI Application Assistant") < body.index("Recruiter Message")
        assert 'id="ctx_narrative" value="narrative" checked' in body
        assert 'rows="8"' in body
        assert "user-bubble" in body
        assert "model-bubble" in body
        assert "Hello" in body
        assert mock_reply in body

        # Test clear endpoint
        clear_res = configured_client.post("/jobs/96010/assistant/clear")
        assert clear_res.status_code == 200
        job_cleared = db.get_selected_job(96010)
        assert job_cleared.assistant_chat_file is None


def test_salary_research_routes(db: DatabaseManager, configured_client, tmp_path) -> None:
    db.insert_job(96020, "kw", "loc")
    db.update_job_details(96020, {"title": "Senior AI Lead", "company_name": "DeepTech GmbH", "description": "AI Lead position in Munich."})

    # 404 for unknown job
    assert configured_client.post("/jobs/99999/salary-research", json={"message": "hello"}).status_code == 404
    assert configured_client.get("/jobs/99999/salary-research/history").status_code == 404
    assert configured_client.post("/jobs/99999/salary-research/clear").status_code == 404

    # Card rendering & positioning on job_detail page
    detail_res = configured_client.get("/jobs/96020")
    assert detail_res.status_code == 200
    body = detail_res.get_data(as_text=True)
    assert "AI Application Assistant" in body
    assert "Grounded Salary Research & Fit" in body
    assert "Recruiter Message" in body
    # Strict order: AI Assistant -> Salary Research -> Recruiter Message
    assert body.index("AI Application Assistant") < body.index("Grounded Salary Research & Fit") < body.index("Recruiter Message")
    assert "gehalt.de" in body
    assert "stepstone.de" in body
    assert "kununu.com" in body
    assert "robert half" in body

    mock_report = "### Grounded Salary Report\nEstimated: €110,000 - €125,000"
    mock_history = [
        {"role": "user", "content": "Initial request", "timestamp": "2026-10-20 12:00:00"},
        {"role": "model", "content": mock_report, "timestamp": "2026-10-20 12:01:00"},
    ]

    with patch("job_search.ai.salary_research.ask_salary_research", return_value=(mock_report, mock_history)), \
         patch("job_search.core.config.load_secrets") as mock_secrets:
        mock_secrets.return_value.gemini_api_keys = ["mock-key-123"]

        res = configured_client.post(
            "/jobs/96020/salary-research",
            json={"is_initial": True, "user_note": "Targeting 15% bonus"},
        )
        assert res.status_code == 200
        data = res.get_json()
        assert data["success"] is True
        assert data["reply"] == mock_report
        assert len(data["history"]) == 2

        # History endpoint
        hist_res = configured_client.get("/jobs/96020/salary-research/history")
        assert hist_res.status_code == 200
        assert hist_res.get_json()["success"] is True

        # Clear endpoint
        clear_res = configured_client.post("/jobs/96020/salary-research/clear")
        assert clear_res.status_code == 200
        assert clear_res.get_json()["success"] is True



def test_update_notes_save(db: DatabaseManager, client) -> None:
    db.insert_job(97001, "kw", "loc")
    db.update_job_details(97001, {"title": "Full Stack Dev", "company_name": "Tech Corp"})
    db.save_screening_result(97001, ScreeningResult(0.9, "none", True, "Good fit"))

    res = client.post("/jobs/97001/notes", data={
        "notes": "Emphasize React and Django",
        "action": "save",
        "source": "detail",
    }, follow_redirects=True)
    assert res.status_code == 200

    job = db.get_selected_job(97001)
    assert job is not None
    assert job.user_notes == "Emphasize React and Django"

    html = res.get_data(as_text=True)
    assert "Cover Letter Instructions" in html
    assert "Emphasize React and Django" in html


def test_update_notes_save_and_regenerate(db: DatabaseManager, client) -> None:
    db.insert_job(97002, "kw", "loc")
    db.update_job_details(97002, {"title": "Backend Dev", "company_name": "Dev Corp"})
    db.save_screening_result(97002, ScreeningResult(0.95, "none", True, "Great fit"))
    db.save_cover_letter(97002, "Old cover letter text", "gemini-test", 0)

    # Job has generated cover letter
    job = db.get_selected_job(97002)
    assert job.cover_letter_text == "Old cover letter text"

    # Post with save_and_regenerate
    res = client.post("/jobs/97002/notes", data={
        "notes": "Focus on high throughput data pipelines",
        "action": "save_and_regenerate",
        "source": "detail",
    }, follow_redirects=True)
    assert res.status_code == 200

    job_after = db.get_selected_job(97002)
    assert job_after.user_notes == "Focus on high throughput data pipelines"
    # Cover letter was cleared for regeneration
    assert job_after.cover_letter_text is None
    assert job_after.user_cl_approved == 1


def test_cover_letter_prompt_includes_user_notes(db: DatabaseManager, client) -> None:
    db.insert_job(97003, "kw", "loc")
    db.update_job_details(97003, {
        "title": "ML Engineer",
        "company_name": "AI Studio",
        "description": "Develop LLM apps.",
    })
    db.save_screening_result(97003, ScreeningResult(0.92, "none", True, "Fit"))
    db.update_user_notes(97003, "Mention open-source LangChain contribution")

    res = client.get("/jobs/97003/cover-letter/prompt")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "Mention open-source LangChain contribution" in html


def test_external_job_pdf_export_and_overrides(tmp_path, client, monkeypatch) -> None:
    from unittest.mock import patch
    from job_search.core.external_database import ExternalDatabaseManager
    import job_search.web.app as web_app

    ext_db = ExternalDatabaseManager(db_path=tmp_path / "test_ext_jobs.db")
    job_id, _ = ext_db.upsert_job({
        "source": "indeed",
        "external_id": "test-ext-123",
        "title": "Smart Manufacturing Graduate Programme, Germany, 2027 (f/m/d)",
        "company_name": "GSK",
        "cover_letter_text": "Dear Hiring Manager,\n\nOriginal draft.\n\nSincerely,\nApplicant",
    })
    monkeypatch.setattr(web_app, "_ext_db", ext_db)

    dummy_pdf = tmp_path / "Applicant_CoverLetter_GSK.pdf"
    dummy_pdf.write_bytes(b"%PDF-1.4 mock pdf content " + b"1" * 500)

    # 1. Test POST with live overrides returning JSON confirmation (live compilation)
    with patch("job_search.export.latex_exporter.generate_cover_letter_pdf", return_value=dummy_pdf) as mock_gen:
        res = client.post(
            f"/external-jobs/{job_id}/cover-letter/pdf",
            data={
                "job_title": "Smart Manufacturing Graduate Programme",
                "company_name": "GlaxoSmithKline",
                "cover_letter_text": "Dear Hiring Manager,\n\nUpdated text.\n\nSincerely,\nApplicant",
            },
        )
        assert res.status_code == 200
        json_data = res.get_json()
        assert json_data["success"] is True
        assert json_data["relative_path"] == str(dummy_pdf.resolve())

        # Verify generate_cover_letter_pdf was called with overridden title and company
        mock_gen.assert_called_once()
        _, kwargs = mock_gen.call_args
        assert kwargs["override_title"] == "Smart Manufacturing Graduate Programme"
        assert kwargs["override_company"] == "GlaxoSmithKline"
        assert kwargs["override_cl_text"] == "Dear Hiring Manager,\n\nUpdated text.\n\nSincerely,\nApplicant"

        # Verify external DB was persistently updated with the overrides
        updated_job = ext_db.get_job(job_id)
        assert updated_job["title"] == "Smart Manufacturing Graduate Programme"
        assert updated_job["company_name"] == "GlaxoSmithKline"
        assert updated_job["cover_letter_text"] == "Dear Hiring Manager,\n\nUpdated text.\n\nSincerely,\nApplicant"

    # 1b. Test GET returning PDF stream
    with patch("job_search.export.latex_exporter.generate_cover_letter_pdf", return_value=dummy_pdf):
        get_res = client.get(f"/external-jobs/{job_id}/cover-letter/pdf")
        assert get_res.status_code == 200
        assert get_res.mimetype == "application/pdf"
        assert get_res.data == dummy_pdf.read_bytes()

    # 2. Test saving via /save-cl
    save_res = client.post(
        f"/external-jobs/{job_id}/save-cl",
        data={
            "job_title": "Lead Manufacturing Engineer",
            "company_name": "GSK Marburg",
            "cover_letter_text": "Dear Hiring Manager,\n\nSaved text.\n\nSincerely,\nApplicant",
        },
        follow_redirects=True,
    )
    assert save_res.status_code == 200
    saved_job = ext_db.get_job(job_id)
    assert saved_job["title"] == "Lead Manufacturing Engineer"
    assert saved_job["company_name"] == "GSK Marburg"
    assert saved_job["cover_letter_text"] == "Dear Hiring Manager,\n\nSaved text.\n\nSincerely,\nApplicant"

    # 3. Test saving notes via /external-jobs/{job_id}/notes
    notes_res = client.post(
        f"/external-jobs/{job_id}/notes",
        data={"notes": "Emphasize smart manufacturing and Industry 4.0 expertise", "action": "save"},
        follow_redirects=True,
    )
    assert notes_res.status_code == 200
    noted_job = ext_db.get_job(job_id)
    assert noted_job["user_notes"] == "Emphasize smart manufacturing and Industry 4.0 expertise"


def test_latex_exporter_single_and_double_newline_handling(db: DatabaseManager, tmp_path) -> None:
    from pypdf import PdfReader
    from job_search.export.latex_exporter import generate_cover_letter_pdf

    db.insert_job(70002, "kw", "loc")
    db.update_job_details(70002, {"title": "AI Engineer", "company_name": "Test Co"})

    # Single-newline separated text (which previously merged into 1 paragraph)
    single_nl_text = (
        "Dear Hiring Manager,\n"
        "Paragraph one discussing industrial engineering background and leadership experience.\n"
        "Paragraph two discussing Python, machine learning, and Databricks pipelines.\n"
        "Paragraph three discussing continuous improvement and change management.\n"
        "Sincerely,\n"
        "Applicant Name"
    )
    pdf = generate_cover_letter_pdf(
        70002, db, ".", output_pdf_path=tmp_path / "single_nl.pdf", override_cl_text=single_nl_text
    )
    assert pdf.exists()
    reader = PdfReader(pdf)
    assert len(reader.pages) == 1
    text = reader.pages[0].extract_text()
    assert "Paragraph one" in text
    assert "Paragraph two" in text
    assert "Paragraph three" in text


def test_escape_latex_unicode_punctuation() -> None:
    from job_search.export.latex_exporter import escape_latex

    raw = "CSL’s diseases—such as rare disorders – with “quoted” text & 100% details…"
    escaped = escape_latex(raw)

    assert "---" in escaped
    assert "--" in escaped
    assert "CSL's" in escaped
    assert "``quoted''" in escaped
    assert "..." in escaped
    assert "\\&" in escaped
    assert "\\%" in escaped




def test_tagline_presets_and_latex_formatting() -> None:
    from job_search.export.latex_exporter import (
        TAGLINE_PRESETS,
        default_tagline_for_archetype,
        format_tagline_to_latex,
    )

    assert len(TAGLINE_PRESETS) >= 6
    assert "STRATEGIC PROCUREMENT & SUPPLY CHAIN | DATA & ANALYTICS" in TAGLINE_PRESETS

    # Test archetype defaults
    assert "PROCUREMENT" in default_tagline_for_archetype("F").upper()
    assert "DIGITAL" in default_tagline_for_archetype("A").upper()
    assert "DATA SCIENCE" in default_tagline_for_archetype("E").upper()

    # Test latex escaping and pipe divider conversion
    formatted = format_tagline_to_latex("PROCUREMENT & SOURCING | AI & DATA")
    assert r"\&" in formatted
    assert r"$|$" in formatted


def test_get_cover_letter_pdf_path(tmp_path: Path) -> None:
    from job_search.export.latex_exporter import get_cover_letter_pdf_path

    pdf_path = get_cover_letter_pdf_path(project_root=tmp_path, company_name="Acme Corp")
    assert pdf_path.name.endswith(".pdf")
    assert "Acme_Corp" in pdf_path.name


def test_tagline_persistence_and_no_recompile_reversion(client, db) -> None:
    from io import BytesIO
    from pathlib import Path
    from pypdf import PdfReader
    from unittest.mock import patch
    from job_search.export.latex_exporter import get_cover_letter_pdf_path

    # Insert a sample job with cover letter
    job_id = 999123
    db.insert_job(job_id, "kw", "loc")
    db.update_job_details(job_id, {"title": "Procurement Lead", "company_name": "Global Supplies GmbH"})
    db.save_screening_result(job_id, ScreeningResult(0.95, "none", True, "Great fit"))
    db.save_cover_letter(job_id, "Dear Hiring Manager,\n\nI am writing to apply.\n\nSincerely,\nCandidate", model="test", api_key_index=0)

    # Mock pdflatex compiler call to produce dummy valid PDFs with the injected tagline
    def fake_compile(jid, database, project_root, **kwargs):
        from pypdf import PdfWriter
        from job_search.export.latex_exporter import get_cover_letter_pdf_path
        tagline = kwargs.get("override_tagline") or "DEFAULT TAGLINE"
        pdf_file = get_cover_letter_pdf_path(project_root, kwargs.get("override_company") or "Global Supplies GmbH")
        pdf_file.parent.mkdir(parents=True, exist_ok=True)

        # Create a real minimal PDF with metadata containing the tagline
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.add_metadata({"/Tagline": tagline})
        with pdf_file.open("wb") as f:
            writer.write(f)
        return pdf_file

    with patch("job_search.export.latex_exporter.generate_cover_letter_pdf", side_effect=fake_compile):
        # 1. User generates PDF with custom Tagline A
        res_post1 = client.post(f"/jobs/{job_id}/cover-letter/pdf", data={"header_tagline": "TAGLINE A"})
        assert res_post1.status_code == 200
        assert res_post1.json["success"] is True

        # Check that header_tagline is saved to the database
        job_row = db.get_selected_job(job_id)
        assert job_row.header_tagline == "TAGLINE A"

        # 2. User clicks View PDF -> GET request
        res_get1 = client.get(f"/jobs/{job_id}/cover-letter/pdf")
        assert res_get1.status_code == 200
        assert res_get1.headers.get("Cache-Control") == "no-cache, no-store, must-revalidate"
        reader1 = PdfReader(BytesIO(res_get1.data))
        assert reader1.metadata.get("/Tagline") == "TAGLINE A"

        # 3. User selects Tagline B and clicks Generate PDF
        res_post2 = client.post(f"/jobs/{job_id}/cover-letter/pdf", data={"header_tagline": "TAGLINE B"})
        assert res_post2.status_code == 200
        assert res_post2.json["success"] is True

        # Check DB updated
        job_row2 = db.get_selected_job(job_id)
        assert job_row2.header_tagline == "TAGLINE B"

        # 4. User clicks View PDF again -> GET request must have TAGLINE B, not TAGLINE A or default
        res_get2 = client.get(f"/jobs/{job_id}/cover-letter/pdf")
        assert res_get2.status_code == 200
        reader2 = PdfReader(BytesIO(res_get2.data))
        assert reader2.metadata.get("/Tagline") == "TAGLINE B"

        # Close streaming responses so Windows releases file lock
        res_get1.close()
        res_get2.close()

        # Clean up test file
        test_pdf = get_cover_letter_pdf_path(".", "Global Supplies GmbH")
        if test_pdf.exists():
            test_pdf.unlink(missing_ok=True)


def test_to_apply_status_filter_and_cl_approve(client, db):
    """Status filter bar includes To Apply, and CL approval moves pending jobs to to_apply."""
    db.insert_job(991001, keyword="engineer", location_id="101282230")
    db.update_job_details(991001, {"title": "CL Queue Role", "company_name": "Acme"})

    html = client.get("/jobs/all").get_data(as_text=True)
    assert "status=to_apply" in html
    assert "To Apply" in html

    resp = client.post("/jobs/991001/cl-approve", data={"show_all": "1"})
    assert resp.status_code == 302
    job = db.get_selected_job(991001)
    assert job is not None
    assert job.user_cl_approved == 1
    assert job.application_status == "to_apply"


def test_sidebar_status_links_global_except_pending(client):
    """Sidebar To Apply/Applied/Skipped/Expired always point to /jobs/all; Pending stays scoped."""
    for page, expected_pending in [
        ("/jobs", "/jobs?status=pending"),
        ("/jobs/all", "/jobs/all?status=pending"),
        ("/wide", "/wide?status=pending"),
    ]:
        html = client.get(page).get_data(as_text=True)
        assert f'href="{expected_pending}"' in html
        for st in ("to_apply", "applied", "skipped", "expired"):
            assert f'href="/jobs/all?status={st}"' in html


def test_selected_jobs_search_area_filter(client, db):
    """Selected Jobs (/jobs) exposes Search area dropdown and filters local / wide / all."""
    db.insert_job(993001, keyword="procurement", location_id="90009714", scope="local")
    db.update_job_details(993001, {"title": "Local Selected Role", "company_name": "LocalCo"})
    db.save_screening_result(993001, ScreeningResult(0.85, "none", True, "great", archetype="A"))

    db.insert_job(993002, keyword="procurement", location_id="101282230", scope="wide")
    db.update_job_details(993002, {"title": "Wide Selected Role", "company_name": "WideCo"})
    db.save_screening_result(993002, ScreeningResult(0.85, "none", True, "great", archetype="A"))

    # Default (/jobs) is local only and renders the Search area dropdown
    html_local = client.get("/jobs").get_data(as_text=True)
    assert "Search area:" in html_local
    assert "Local Selected Role" in html_local
    assert "Wide Selected Role" not in html_local

    # area=wide shows only selected wide jobs
    html_wide = client.get("/jobs?area=wide").get_data(as_text=True)
    assert "Wide Selected Role" in html_wide
    assert "Local Selected Role" not in html_wide

    # area=all shows both selected local and selected wide jobs
    html_all = client.get("/jobs?area=all").get_data(as_text=True)
    assert "Local Selected Role" in html_all
    assert "Wide Selected Role" in html_all


def test_match_score_min_max_filter_across_job_pages(client, db):
    """Match (%) min/max filter works on /jobs, /jobs/all, and /wide."""
    for offset, scope in ((0, "local"), (10, "wide")):
        for jid, score, title in [
            (992001 + offset, 0.55, "Low Match Role"),
            (992002 + offset, 0.75, "Mid Match Role"),
            (992003 + offset, 0.92, "Top Match Role"),
        ]:
            db.insert_job(jid, keyword="engineer", location_id="101282230", scope=scope)
            db.update_job_details(jid, {"title": title, "company_name": "Acme"})
            with db._cursor() as cur:
                cur.execute(
                    "UPDATE jobs SET cv_match_score = ?, is_selected = 1 WHERE job_id = ?",
                    (score, jid),
                )

    for base in ("/jobs", "/jobs/all", "/wide"):
        html_base = client.get(base).get_data(as_text=True)
        assert 'id="match-min"' in html_base and 'id="match-max"' in html_base

        html_range = client.get(f"{base}?min_match=0.70&max_match=0.85").get_data(as_text=True)
        assert "Mid Match Role" in html_range
        assert "Low Match Role" not in html_range
        assert "Top Match Role" not in html_range

        # Percentage values in query params also work
        html_pct = client.get(f"{base}?min_match=80").get_data(as_text=True)
        assert "Top Match Role" in html_pct
        assert "Mid Match Role" not in html_pct

