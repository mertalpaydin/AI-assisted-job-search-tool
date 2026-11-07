from __future__ import annotations

from unittest.mock import MagicMock, patch
import pytest
import requests

from job_search.core.session_store import (
    SessionStatus,
    check_session_validity,
    validate_session,
)
from job_search.scraping.auth import get_session


def test_session_validity_success():
    session = requests.Session()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.url = "https://www.linkedin.com/voyager/api/..."

    with patch.object(session, "get", return_value=mock_resp):
        status, reason = check_session_validity(session, retries=1)
        assert status == SessionStatus.VALID
        assert validate_session(session, retries=1) is True


def test_session_validity_expired_401():
    session = requests.Session()
    mock_resp = MagicMock()
    mock_resp.status_code = 401
    mock_resp.url = "https://www.linkedin.com/voyager/api/..."

    with patch.object(session, "get", return_value=mock_resp):
        status, reason = check_session_validity(session, retries=1)
        assert status == SessionStatus.EXPIRED
        assert "401" in reason
        assert validate_session(session, retries=1) is False


def test_session_validity_redirect_to_login():
    session = requests.Session()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.url = "https://www.linkedin.com/login"

    with patch.object(session, "get", return_value=mock_resp):
        status, reason = check_session_validity(session, retries=1)
        assert status == SessionStatus.EXPIRED
        assert "redirected" in reason
        assert validate_session(session, retries=1) is False


def test_session_validity_retry_on_transient_network_error():
    session = requests.Session()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.url = "https://www.linkedin.com/voyager/api/..."

    # Fails first with ConnectionError, succeeds on second attempt
    with patch.object(session, "get", side_effect=[requests.ConnectionError("DNS failed"), mock_resp]) as mock_get:
        status, reason = check_session_validity(session, retries=2, retry_delay=0.01)
        assert status == SessionStatus.VALID
        assert mock_get.call_count == 2

    # Verify validate_session also succeeds with retry
    with patch.object(session, "get", side_effect=[requests.ConnectionError("DNS failed"), mock_resp]) as mock_get:
        assert validate_session(session, retries=2, retry_delay=0.01) is True
        assert mock_get.call_count == 2


def test_session_validity_unreachable_when_retries_exhausted():
    session = requests.Session()

    with patch.object(session, "get", side_effect=requests.ConnectionError("getaddrinfo failed")) as mock_get:
        status, reason = check_session_validity(session, retries=3, retry_delay=0.01)
        assert status == SessionStatus.UNREACHABLE
        assert "getaddrinfo failed" in reason
        assert mock_get.call_count == 3
        assert validate_session(session, retries=3, retry_delay=0.01) is False


def test_get_session_unreachable_does_not_call_interactive(tmp_path):
    session_file = tmp_path / "linkedin_session.json"
    session_file.write_text('{"cookies": {"li_at": "token", "JSESSIONID": "token"}}', encoding="utf-8")

    with patch("job_search.core.session_store.check_session_validity", return_value=(SessionStatus.UNREACHABLE, "offline")):
        with patch("job_search.scraping.auth.create_session") as mock_create:
            s = get_session("user", "pass", session_file=str(session_file), interactive=False)
            assert s is None
            mock_create.assert_not_called()


def test_coordinator_aborts_when_all_stages_dropped_by_session_failure(tmp_path):
    from job_search.core.config import Config
    from job_search.orchestration.coordinator import JobSearchCoordinator

    cfg = Config.model_validate({
        "search": {
            "keywords": ["Procurement"],
            "locations": [{"geo_id": "1", "name": "Frankfurt"}],
        },
        "database": {"path": str(tmp_path / "jobs.db")},
        "execution": {
            "max_runtime_hours": 8,
            "lock_file": str(tmp_path / "runner.lock"),
            "stop_file": str(tmp_path / "runner.stop"),
        },
    })
    coord = JobSearchCoordinator(cfg, stages={"search", "details"}, interactive=False)
    coord._db.close()
    with patch("job_search.orchestration.coordinator.get_session", return_value=None):
        coord._start_workers()
        assert coord.aborted_no_stages is True
        assert coord.linkedin_session_invalid is True
        assert coord._shutdown.should_shutdown() is True
