"""Unit tests for the on-demand Grounded Salary Research module."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from job_search.ai.salary_research import (
    SalaryResearchError,
    ask_salary_research,
    build_salary_research_prompt,
    delete_salary_chat,
    load_salary_chat,
    save_salary_chat,
)
from job_search.core.config import Config
from job_search.core.database import SelectedJobRow


@pytest.fixture
def dummy_job() -> SelectedJobRow:
    return SelectedJobRow(
        job_id=98765,
        title="Senior AI Transformation Manager",
        company_name="AutoCorp AG",
        formattedLocation="Munich, Germany",
        jobPostingUrl="https://linkedin.com/jobs/view/98765",
        workRemoteAllowed=1,
        description="We are seeking a Senior AI Transformation Manager to lead enterprise procurement automation. Requires 5+ years experience.",
        application_status="pending",
        applied_at=None,
        cv_match_score=0.92,
        german_requirement_level="none",
        is_selected=1,
        screening_reasoning="Outstanding fit with candidate dual background.",
        cover_letter_text="Dear Hiring Team...",
        generation_date="2026-10-20 12:00:00",
        generation_status=1,
        archetype="B",
    )


@pytest.fixture
def minimal_config() -> Config:
    return Config.model_validate({
        "search": {
            "keywords": ["AI"],
            "locations": [{"geo_id": "1", "name": "Munich"}],
        }
    })


def test_load_save_delete_salary_chat(tmp_path: Path) -> None:
    # Empty on non-existent
    assert load_salary_chat(98765, is_external=False, chat_dir=tmp_path) == []

    messages = [
        {"role": "user", "content": "Initial request", "timestamp": "2026-10-20 10:00:00"},
        {"role": "model", "content": "Benchmark: 110k-130k", "timestamp": "2026-10-20 10:01:00"},
    ]
    saved_path = save_salary_chat(98765, messages, is_external=False, chat_dir=tmp_path)
    assert Path(saved_path).exists()

    loaded = load_salary_chat(98765, is_external=False, chat_dir=tmp_path)
    assert len(loaded) == 2
    assert loaded[0]["content"] == "Initial request"
    assert loaded[1]["content"] == "Benchmark: 110k-130k"

    # External job prefix
    ext_saved = save_salary_chat(98765, messages, is_external=True, chat_dir=tmp_path)
    assert "ext_98765.json" in ext_saved
    assert len(load_salary_chat(98765, is_external=True, chat_dir=tmp_path)) == 2

    # Delete
    delete_salary_chat(98765, is_external=False, chat_dir=tmp_path)
    assert not Path(saved_path).exists()
    assert load_salary_chat(98765, is_external=False, chat_dir=tmp_path) == []


def test_build_salary_research_prompt(dummy_job: SelectedJobRow) -> None:
    cv_data = {"name": "Candidate", "skills": ["Procurement", "Applied AI"]}
    narrative_data = {"story": "Proven leader with $50M spend budget."}

    prompt = build_salary_research_prompt(
        job=dummy_job,
        cv_data=cv_data,
        narrative_data=narrative_data,
        user_note="Target 15% bonus in Munich",
    )

    # Job description check
    assert "Complete Job Description:" in prompt
    assert dummy_job.description in prompt
    assert "Senior AI Transformation Manager" in prompt
    assert "AutoCorp AG" in prompt
    assert "Munich, Germany" in prompt

    # Sources check
    assert "gehalt.de" in prompt
    assert "stepstone.de" in prompt
    assert "kununu.com" in prompt
    assert "pageexecutive.com" in prompt
    assert "roberthalf.de" in prompt

    # Calculation and recency check
    assert "RECENCY & INFLATION / AGING CALCULATIONS" in prompt
    assert "Target 15% bonus in Munich" in prompt


def test_ask_salary_research_validation(minimal_config: Config, dummy_job: SelectedJobRow) -> None:
    with pytest.raises(SalaryResearchError, match="No Gemini API keys"):
        ask_salary_research(minimal_config, [], dummy_job)

    with pytest.raises(SalaryResearchError, match="Follow-up message cannot be empty"):
        ask_salary_research(
            minimal_config,
            ["key1"],
            dummy_job,
            message="",
            is_initial=False,
            history=[{"role": "user", "content": "prior"}],
        )


def test_ask_salary_research_initial_and_followup(minimal_config: Config, dummy_job: SelectedJobRow) -> None:
    mock_reply_initial = "### Market Benchmark\nRange: €115,000 - €135,000\nSources: Gehalt.de, StepStone"
    mock_reply_followup = "With a 15% bonus, target €140,000 OTE."

    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = mock_reply_initial
    mock_response.candidates = [MagicMock(finish_reason=None, grounding_metadata=None)]
    mock_client.models.generate_content.return_value = mock_response

    with patch("job_search.ai.salary_research.genai.Client", return_value=mock_client):
        # Initial turn
        reply, updated_history = ask_salary_research(
            config=minimal_config,
            api_keys=["test-key-123"],
            job=dummy_job,
            user_note="Targeting upper quartile",
            is_initial=True,
        )

        assert reply == mock_reply_initial
        assert len(updated_history) == 2
        assert updated_history[0]["role"] == "user"
        assert updated_history[0]["content"] == "Targeting upper quartile"
        assert updated_history[1]["role"] == "model"
        assert updated_history[1]["content"] == mock_reply_initial

        # Follow-up turn
        mock_response.text = mock_reply_followup
        reply2, updated_history2 = ask_salary_research(
            config=minimal_config,
            api_keys=["test-key-123"],
            job=dummy_job,
            message="What about bonus components?",
            is_initial=False,
            history=updated_history,
        )

        assert reply2 == mock_reply_followup
        assert len(updated_history2) == 4
        assert updated_history2[2]["content"] == "What about bonus components?"
        assert updated_history2[3]["content"] == mock_reply_followup
