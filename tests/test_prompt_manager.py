"""Tests for job_search.ai.prompt_manager — PromptManager."""
from __future__ import annotations

from pathlib import Path

import pytest

from job_search.ai.prompt_manager import PromptManager


@pytest.fixture()
def pm(config_dir: Path) -> PromptManager:
    return PromptManager(
        prompts_path=str(config_dir / "prompts.yaml"),
        cv_path=str(config_dir / "cv.yaml"),
    )


class TestPromptManagerInit:
    def test_loads_without_error(self, pm: PromptManager) -> None:
        assert pm is not None

    def test_raises_on_missing_prompts_file(self, config_dir: Path) -> None:
        with pytest.raises(FileNotFoundError):
            PromptManager(
                prompts_path=str(config_dir / "no_such.yaml"),
                cv_path=str(config_dir / "cv.yaml"),
            )

    def test_raises_on_missing_cv_file(self, config_dir: Path) -> None:
        with pytest.raises(FileNotFoundError):
            PromptManager(
                prompts_path=str(config_dir / "prompts.yaml"),
                cv_path=str(config_dir / "no_such.yaml"),
            )


class TestCvTextRendering:
    def test_cv_text_contains_name(self, pm: PromptManager) -> None:
        assert "Test User" in pm.cv_text

    def test_cv_text_contains_location(self, pm: PromptManager) -> None:
        assert "Frankfurt" in pm.cv_text

    def test_cv_text_contains_summary(self, pm: PromptManager) -> None:
        assert "Experienced Python developer" in pm.cv_text

    def test_cv_text_contains_technical_skills(self, pm: PromptManager) -> None:
        assert "Python" in pm.cv_text
        assert "FastAPI" in pm.cv_text

    def test_cv_text_contains_languages(self, pm: PromptManager) -> None:
        assert "English" in pm.cv_text
        assert "German" in pm.cv_text

    def test_cv_text_contains_experience(self, pm: PromptManager) -> None:
        assert "Backend Developer" in pm.cv_text
        assert "Acme Corp" in pm.cv_text

    def test_cv_text_contains_education(self, pm: PromptManager) -> None:
        assert "B.Sc. Computer Science" in pm.cv_text
        assert "Test University" in pm.cv_text

    def test_cv_summary_contains_name_and_skills(self, pm: PromptManager) -> None:
        summary = pm.cv_summary
        assert "Test User" in summary
        assert "Python" in summary


class TestScreeningPrompt:
    def test_returns_two_strings(self, pm: PromptManager) -> None:
        system, user = pm.format_screening_prompt(
            job_title="Python Engineer",
            company_name="Acme",
            job_location="Frankfurt",
            remote_allowed=True,
            job_description="Build APIs.",
        )
        assert isinstance(system, str) and len(system) > 0
        assert isinstance(user, str) and len(user) > 0

    def test_user_prompt_contains_job_title(self, pm: PromptManager) -> None:
        _, user = pm.format_screening_prompt(
            "Data Scientist", "Corp", "Berlin", False, "Analyse data."
        )
        assert "Data Scientist" in user

    def test_user_prompt_contains_cv_text(self, pm: PromptManager) -> None:
        _, user = pm.format_screening_prompt("Dev", None, None, None, None)
        assert "Test User" in user  # cv_text injected

    def test_handles_none_fields_gracefully(self, pm: PromptManager) -> None:
        system, user = pm.format_screening_prompt(None, None, None, None, None)
        assert "Unknown" in user  # falls back to 'Unknown'

    def test_remote_allowed_renders(self, pm: PromptManager) -> None:
        _, user_yes = pm.format_screening_prompt("Dev", "Co", "loc", True, "desc")
        _, user_no = pm.format_screening_prompt("Dev", "Co", "loc", False, "desc")
        assert "Yes" in user_yes
        assert "No" in user_no

    def test_selection_thresholds_injected_from_criteria(self, config_dir: Path, tmp_path: Path) -> None:
        from job_search.core.config import ScreeningCriteriaConfig

        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(
            "screening:\n"
            "  system_prompt: |\n"
            "    Thresholds:\n"
            "    {selection_thresholds}\n"
            "  user_prompt_template: 'Job: {job_title} CV: {cv_text}'\n",
            encoding="utf-8",
        )
        criteria = ScreeningCriteriaConfig(
            min_cv_match_score=0.65,
            max_german_level="medium",
            min_cv_match_score_by_archetype={"A": 0.55, "F": 0.55, "C": 0.75, "E": 0.85},
        )
        pm_with_criteria = PromptManager(
            prompts_path=str(prompts_file),
            cv_path=str(config_dir / "cv.yaml"),
            screening_criteria=criteria,
        )
        system, _ = pm_with_criteria.format_screening_prompt("Lead", "Co", "Munich", False, "desc")
        assert "{selection_thresholds}" not in system
        assert 'max allowed is "medium"' in system
        assert 'Rating "high" AUTO-ELIMINATES' in system
        assert "Family A: >= 0.55" in system
        assert "Family E: >= 0.85" in system
        assert 'Unclassified ("none"): >= 0.65' in system

    def test_selection_thresholds_fallback_when_criteria_is_none(self, config_dir: Path, tmp_path: Path) -> None:
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(
            "screening:\n"
            "  system_prompt: |\n"
            "    Thresholds:\n"
            "    {selection_thresholds}\n"
            "  user_prompt_template: 'Job: {job_title} CV: {cv_text}'\n",
            encoding="utf-8",
        )
        pm_no_criteria = PromptManager(
            prompts_path=str(prompts_file),
            cv_path=str(config_dir / "cv.yaml"),
        )
        system, _ = pm_no_criteria.format_screening_prompt("Lead", "Co", "Munich", False, "desc")
        assert "{selection_thresholds}" not in system
        assert "config.yaml" in system


class TestCoverLetterPrompt:
    def test_returns_two_strings(self, pm: PromptManager) -> None:
        system, user = pm.format_cover_letter_prompt(
            job_title="Backend Engineer",
            company_name="StartupCo",
            job_location="Remote",
            job_description="Build microservices.",
        )
        assert isinstance(system, str) and len(system) > 0
        assert isinstance(user, str) and len(user) > 0

    def test_user_prompt_contains_company(self, pm: PromptManager) -> None:
        _, user = pm.format_cover_letter_prompt("Dev", "BigCorp", "Remote", "desc")
        assert "BigCorp" in user

    def test_handles_none_fields_gracefully(self, pm: PromptManager) -> None:
        system, user = pm.format_cover_letter_prompt(None, None, None, None)
        assert "Unknown" in user

    def test_full_description_passed_to_gemini(self, pm: PromptManager) -> None:
        """Cover letter prompt passes the full description — no truncation (Gemini has large context)."""
        long_desc = "y" * 5000
        _, user = pm.format_cover_letter_prompt("Dev", "Co", "loc", long_desc)
        assert "y" * 5000 in user

    def test_user_prompt_contains_custom_instructions(self, pm: PromptManager) -> None:
        """Cover letter prompt includes candidate custom instructions when provided."""
        _, user = pm.format_cover_letter_prompt(
            "Dev", "Co", "loc", "desc",
            user_notes="Emphasize Kubernetes leadership and talk about cloud cost reduction."
        )
        assert "Emphasize Kubernetes leadership and talk about cloud cost reduction." in user
        assert "CANDIDATE'S ADDITIONAL NOTES & INSTRUCTIONS FOR THIS JOB" in user

    def test_user_prompt_empty_custom_instructions_fallback(self, pm: PromptManager) -> None:
        """When no instructions are provided, graceful fallback text is rendered."""
        _, user = pm.format_cover_letter_prompt("Dev", "Co", "loc", "desc", user_notes=None)
        assert "No additional notes provided" in user

    def test_user_prompt_handles_braces_in_custom_instructions(self, pm: PromptManager) -> None:
        """Braces in custom instructions do not cause str.format syntax errors."""
        _, user = pm.format_cover_letter_prompt(
            "Dev", "Co", "loc", "desc",
            user_notes="Mention JSON config {key: value} and {{double braces}} safely."
        )
        assert "{key: value}" in user


class TestRecruiterMessagePrompt:
    """Two lengths share one instruction set; only one guidance block is sent."""

    def test_returns_two_strings(self, pm: PromptManager) -> None:
        system, user = pm.format_recruiter_message_prompt(
            job_title="AI Engineer", company_name="Acme", job_location="Frankfurt",
            job_description="Build things.", archetype="E", length="note",
        )
        assert isinstance(system, str) and isinstance(user, str)
        assert system and user

    def test_only_the_selected_length_block_is_sent(self, pm: PromptManager) -> None:
        note_system, _ = pm.format_recruiter_message_prompt(
            job_title="AI Engineer", company_name="Acme", job_location="Frankfurt",
            job_description="d", archetype="E", length="note",
        )
        inmail_system, _ = pm.format_recruiter_message_prompt(
            job_title="AI Engineer", company_name="Acme", job_location="Frankfurt",
            job_description="d", archetype="E", length="inmail",
        )
        assert "HARD 300 CHARACTER LIMIT." in note_system
        assert "ROOM FOR THREE SHORT PARAGRAPHS." not in note_system
        assert "ROOM FOR THREE SHORT PARAGRAPHS." in inmail_system
        assert "HARD 300 CHARACTER LIMIT." not in inmail_system

    def test_only_the_jobs_own_archetype_block_is_sent(self, pm: PromptManager) -> None:
        system, _ = pm.format_recruiter_message_prompt(
            job_title="Category Manager", company_name="Acme", job_location="Frankfurt",
            job_description="d", archetype="F", length="note",
        )
        assert "LEAD AS A PROCUREMENT CANDIDATE." in system
        assert "LEAD WITH THE FRAMEWORKS." not in system
        assert "BALANCE BOTH SIDES." not in system

    def test_no_placeholder_survives_substitution(self, pm: PromptManager) -> None:
        system, _ = pm.format_recruiter_message_prompt(
            job_title="AI Engineer", company_name="Acme", job_location="Frankfurt",
            job_description="d", archetype="E", length="inmail",
        )
        assert "{length_guidance}" not in system
        assert "{archetype_guidance}" not in system

    def test_unknown_length_falls_back_to_the_note(self, pm: PromptManager) -> None:
        """A bad length must not silently produce an unbounded message."""
        system, _ = pm.format_recruiter_message_prompt(
            job_title="AI Engineer", company_name="Acme", job_location="Frankfurt",
            job_description="d", archetype="E", length="telegram",
        )
        assert "HARD 300 CHARACTER LIMIT." in system

    def test_braces_in_the_description_do_not_break_formatting(
        self, pm: PromptManager
    ) -> None:
        _, user = pm.format_recruiter_message_prompt(
            job_title="AI Engineer", company_name="Acme", job_location="Frankfurt",
            job_description='Stack: {"python": true} and {curly}', archetype="E",
            length="note",
        )
        assert '{"python": true}' in user
        assert "{curly}" in user

    def test_handles_none_fields_gracefully(self, pm: PromptManager) -> None:
        system, user = pm.format_recruiter_message_prompt(
            job_title="", company_name=None, job_location=None,
            job_description=None, archetype=None, length="note",
        )
        assert "Unknown" in user
        assert "BALANCE BOTH SIDES." in system
