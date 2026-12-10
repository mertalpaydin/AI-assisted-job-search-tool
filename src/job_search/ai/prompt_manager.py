from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml


# Expanded into the cover letter prompt so the model does not have to infer
# what a bare letter means. Keys mirror ARCHETYPES in core.database.
_ARCHETYPE_DESCRIPTIONS: dict[str, str] = {
    "A": "A - procurement / supply chain meets AI and analytics",
    "B": "B - AI transformation, enablement, adoption and strategy",
    "C": "C - AI / data product, delivery and solution consulting",
    "D": "D - applied data science with a domain angle",
    "E": "E - generic AI / ML / data engineering",
    "F": "F - pure procurement, sourcing or supply chain",
    "none": "not classified",
}

# The two recruiter-message forms. "note" is a LinkedIn connection request,
# which the platform truncates at 300 characters; "inmail" is a direct message
# with no hard ceiling. Keys mirror recruiter_message.length_guidance in
# config/prompts.yaml.
RECRUITER_MESSAGE_LENGTHS: tuple[str, ...] = ("note", "inmail")


class PromptManager:
    """Loads prompts.yaml and cv.yaml, formats prompts for screening and cover letters."""

    def __init__(
        self,
        prompts_path: str = "config/prompts.yaml",
        cv_path: str = "config/cv.yaml",
        draft_cover_letter_path: str = "config/cover_letter_draft.txt",
        narrative_path: str = "config/narrative.yaml",
        screening_criteria: Any = None,
    ) -> None:
        self._prompts = self._load_yaml(prompts_path)
        self._cv = self._load_yaml(cv_path)
        self._narrative = self._load_optional_yaml(narrative_path)
        self._cv_text = self._render_cv_text()
        self._draft_cover_letter = self._load_draft(draft_cover_letter_path)
        self._screening_criteria = screening_criteria

    @staticmethod
    def _load_draft(path: str) -> str:
        p = Path(path)
        if not p.exists():
            return "(No draft cover letter provided.)"
        return p.read_text(encoding="utf-8").strip()

    @staticmethod
    def _load_optional_yaml(path: str) -> dict[str, Any]:
        """Load a YAML file if present, otherwise return an empty mapping.

        The narrative file is optional: without it the cover letter prompt
        simply carries no story material and falls back to CV facts.
        """
        p = Path(path)
        if not p.exists():
            return {}
        with p.open(encoding="utf-8") as f:
            return yaml.safe_load(f) or {}

    def render_narrative(self, archetype: str | None = None) -> str:
        """Render the story material relevant to one role family.

        cv.yaml supplies the facts; this supplies the reasoning, obstacles and
        outcomes behind them. Proof points are tagged by archetype so a family D
        job never sees the procurement stories and vice versa.
        """
        data = (self._narrative or {}).get("narrative", {})
        if not data:
            return ""

        key = self._archetype_key(archetype)
        lines: list[str] = []

        pos = data.get("positioning", {})
        if pos:
            lines.append("POSITIONING")
            for field in ("one_liner", "what_i_want", "why_the_pivot", "risk_taken"):
                text = (pos.get(field) or "").strip()
                if text:
                    lines.append(f"- {field.replace('_', ' ')}: {text}")

        fit = data.get("company_fit", {})
        if fit:
            lines.append("\nWHAT ATTRACTS ME TO AN EMPLOYER (use for the company paragraph)")
            for item in fit.get("what_attracts_me", []):
                lines.append(f"- {item.strip()}")
            for item in fit.get("dealbreakers", []):
                lines.append(f"- avoid: {item.strip()}")

        # "none" gets everything, since we cannot tell which story fits.
        points = [
            pt for pt in data.get("proof_points", [])
            if key == "none" or key in [a.upper() for a in pt.get("archetypes", [])]
        ]
        if points:
            lines.append("\nPROOF POINTS (the source for anything the CV cannot say)")
            for pt in points:
                lines.append(f"\n### {pt.get('headline', pt.get('id', ''))}")
                for field in ("situation", "decision", "obstacle", "outcome", "transferable"):
                    text = (pt.get(field) or "").strip()
                    if text:
                        lines.append(f"{field.upper()}: {text}")

        themes = data.get("themes", [])
        if themes:
            lines.append("\nRECURRING THEMES (show through a proof point, never claim outright)")
            lines.extend(f"- {t}" for t in themes)

        return "\n".join(lines).strip()

    @staticmethod
    def _load_yaml(path: str) -> dict[str, Any]:
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"File not found: {p}")
        with p.open(encoding="utf-8") as f:
            return yaml.safe_load(f)

    def _render_cv_text(self) -> str:
        """Flatten cv.yaml into a plain-text representation for prompt injection."""
        cv = self._cv.get("cv", {})
        lines: list[str] = []

        info = cv.get("personal_info", {})
        if info.get("name"):
            lines.append(f"Name: {info['name']}")
        if info.get("location"):
            lines.append(f"Location: {info['location']}")

        if cv.get("summary"):
            lines.append(f"\nSummary:\n{cv['summary'].strip()}")

        skills = cv.get("skills", {})
        tech = skills.get("technical", [])
        if tech:
            lines.append(f"\nTechnical Skills: {', '.join(tech)}")

        langs = skills.get("languages", [])
        if langs:
            lang_str = ", ".join(f"{l['language']} ({l['level']})" for l in langs)
            lines.append(f"Languages: {lang_str}")

        for exp in cv.get("experience", []):
            lines.append(
                f"\nExperience: {exp.get('title')} at {exp.get('company')} "
                f"({exp.get('duration')})\n{exp.get('description', '').strip()}"
            )

        for edu in cv.get("education", []):
            lines.append(
                f"\nEducation: {edu.get('degree')} — {edu.get('institution')} ({edu.get('year')})"
            )

        projects = cv.get("projects", [])
        if projects:
            lines.append("\nProjects:")
            for proj in projects:
                name = proj.get("name", "")
                desc = (proj.get("description") or "").strip()
                lines.append(f"- {name}: {desc}" if desc else f"- {name}")

        prefs = cv.get("preferences", {})
        if prefs.get("desired_roles"):
            lines.append(f"\nDesired Roles: {', '.join(prefs['desired_roles'])}")
        if prefs.get("location_preference"):
            lines.append(f"Location Preference: {prefs['location_preference']}")
        if prefs.get("german_requirement"):
            lines.append(f"German Requirement Preference: {prefs['german_requirement']}")

        return "\n".join(lines)

    @property
    def cv_text(self) -> str:
        return self._cv_text

    @property
    def cv_summary(self) -> str:
        """Shorter CV summary for cover letter prompts."""
        cv = self._cv.get("cv", {})
        info = cv.get("personal_info", {})
        summary = cv.get("summary", "").strip()
        skills = ", ".join(cv.get("skills", {}).get("technical", []))
        projects = ", ".join(p.get("name", "") for p in cv.get("projects", []))
        out = f"{info.get('name', '')} - {summary}\nKey skills: {skills}"
        if projects:
            out += f"\nProjects: {projects}"
        return out

    @staticmethod
    def _render_selection_thresholds(criteria: Any) -> str:
        """Render active selection thresholds from config.yaml for the screener prompt."""
        if criteria is None:
            return (
                "Downstream selection thresholds are configured in config.yaml "
                "(exceeding max_german_level auto-eliminates the job regardless of "
                "cv_match_score; each role family has its own minimum cv_match_score)."
            )

        levels = ("none", "low", "medium", "high")
        max_german = str(getattr(criteria, "max_german_level", "medium")).strip().lower()
        if max_german not in levels:
            max_german = "medium"
        max_idx = levels.index(max_german)
        allowed = ", ".join(levels[: max_idx + 1])
        eliminated = [lvl for lvl in levels[max_idx + 1 :]]

        lines: list[str] = []
        if eliminated:
            elim_str = " or ".join(f'"{lvl}"' for lvl in eliminated)
            lines.append(
                f'- German requirement cutoff: max allowed is "{max_german}" '
                f"(passes: {allowed}). Rating {elim_str} AUTO-ELIMINATES the job "
                f"regardless of cv_match_score."
            )
        else:
            lines.append(
                '- German requirement cutoff: all levels ("none" through "high") are allowed.'
            )

        default_min = float(getattr(criteria, "min_cv_match_score", 0.65))
        overrides_raw = getattr(criteria, "min_cv_match_score_by_archetype", None) or {}
        overrides = {str(k).strip().upper(): float(v) for k, v in overrides_raw.items()}

        lines.append("- Minimum cv_match_score required for selection by archetype:")
        for family in ("A", "B", "C", "D", "E", "F"):
            bar = overrides.get(family, default_min)
            lines.append(f"    * Family {family}: >= {bar:.2f}")
        lines.append(f'    * Unclassified ("none"): >= {default_min:.2f}')
        return "\n".join(lines)

    def format_screening_prompt(
        self,
        job_title: str,
        company_name: str | None,
        job_location: str | None,
        remote_allowed: bool | None,
        job_description: str | None,
        employment_status: str | None = None,
        experience_level: str | None = None,
        job_functions: str | None = None,
        industries: str | None = None,
        company_staff_count: int | None = None,
        screening_criteria: Any = None,
    ) -> tuple[str, str]:
        """Return (system_prompt, user_prompt) for the screening task.

        The five optional arguments are LinkedIn's own structured labels. They
        default to None so an older prompts.yaml without the matching
        placeholders still renders, and so callers that predate them still work.
        """
        cfg = self._prompts["screening"]
        system = cfg["system_prompt"].strip()
        if "{selection_thresholds}" in system:
            criteria = screening_criteria if screening_criteria is not None else self._screening_criteria
            system = system.replace(
                "{selection_thresholds}",
                self._render_selection_thresholds(criteria),
            )
        user = cfg["user_prompt_template"].format(
            cv_text=self._cv_text,
            job_title=job_title or "",
            company_name=company_name or "Unknown",
            job_location=job_location or "Unknown",
            remote_allowed="Yes" if remote_allowed else "No",
            employment_status=(employment_status or "Unknown"),
            experience_level=(experience_level or "Unknown"),
            job_functions=self._readable_list(job_functions),
            industries=self._readable_list(industries),
            company_size=self._readable_size(company_staff_count),
            job_description=(job_description or ""),
        )
        return system, user

    @staticmethod
    def _readable_list(value: str | None) -> str:
        """Turn LinkedIn's JSON list columns into a plain comma-separated list.

        Stored as text like '["Business Development", "Sales"]'. Handing that
        to the model raw invites it to read the brackets as structure that
        means something.
        """
        if not value:
            return "Unknown"
        text = str(value).strip()
        if text.startswith("["):
            try:
                items = json.loads(text)
            except (ValueError, TypeError):
                return text
            if isinstance(items, list):
                cleaned = [str(i).strip() for i in items if str(i).strip()]
                return ", ".join(cleaned) if cleaned else "Unknown"
        return text or "Unknown"

    @staticmethod
    def _readable_size(count: int | None) -> str:
        """Company headcount as words, or Unknown. Zero is not a real size."""
        try:
            n = int(count)
        except (TypeError, ValueError):
            return "Unknown"
        return f"{n:,} employees" if n > 0 else "Unknown"

    @staticmethod
    def _escape(text: str) -> str:
        """Escape literal { and } in user-supplied text so str.format() won't choke on them."""
        return text.replace("{", "{{").replace("}", "}}")

    @staticmethod
    def _archetype_key(archetype: str | None) -> str:
        """Normalise a screener archetype to a guidance key ("A".."F" or "none")."""
        key = (archetype or "").strip().upper()
        return key if key in _ARCHETYPE_DESCRIPTIONS and key != "NONE" else "none"

    def archetype_guidance(self, archetype: str | None) -> str:
        """Return the cover letter guidance block for a single role family.

        Only this block reaches the model. Falls back to the "none" block when
        the job was never classified or carries an unknown family.
        """
        cfg = self._prompts.get("cover_letter", {})
        blocks = cfg.get("archetype_guidance") or {}
        key = self._archetype_key(archetype)
        return str(blocks.get(key) or blocks.get("none") or "").rstrip()

    def length_guidance(self, length: str) -> str:
        """Return the recruiter-message guidance block for one message length.

        Only this block reaches the model, for the same reason the archetype
        blocks are split: guidance written for the 300-character note has no
        business shaping an InMail.
        """
        cfg = self._prompts.get("recruiter_message", {})
        blocks = cfg.get("length_guidance") or {}
        key = self._length_key(length)
        return str(blocks.get(key) or "").rstrip()

    @staticmethod
    def _length_key(length: str | None) -> str:
        """Normalise a recruiter-message length to a guidance key."""
        key = (length or "").strip().lower()
        return key if key in RECRUITER_MESSAGE_LENGTHS else "note"

    def format_recruiter_message_prompt(
        self,
        job_title: str,
        company_name: str | None,
        job_location: str | None,
        job_description: str | None,
        archetype: str | None = None,
        length: str = "note",
    ) -> tuple[str, str]:
        """Return (system_prompt, user_prompt) for a recruiter outreach message.

        The system prompt is the shared instruction set with one length block
        and one role-family block substituted in. Same split as the cover
        letter: the model never sees guidance written for the other cases.
        """
        cfg = self._prompts["recruiter_message"]
        key = self._archetype_key(archetype)

        # Plain replace rather than str.format, for the same reason as the
        # cover letter system prompt: it contains literal punctuation that
        # format() would misread as a field.
        system = (
            cfg["system_prompt"]
            .replace("{length_guidance}", self.length_guidance(length))
            .replace("{archetype_guidance}", self.archetype_guidance(archetype))
            .strip()
        )

        user = cfg["user_prompt_template"].format(
            cv_text=self._escape(self._cv_text),
            job_title=self._escape(job_title or ""),
            company_name=self._escape(company_name or "Unknown"),
            job_location=self._escape(job_location or "Unknown"),
            job_description=self._escape(job_description or ""),
            archetype=self._escape(_ARCHETYPE_DESCRIPTIONS[key]),
            narrative=self._escape(self.render_narrative(archetype)
                                   or "(No narrative material provided.)"),
        )
        return system, user

    def format_cover_letter_prompt(
        self,
        job_title: str,
        company_name: str | None,
        job_location: str | None,
        job_description: str | None,
        archetype: str | None = None,
        user_notes: str | None = None,
    ) -> tuple[str, str]:
        """Return (system_prompt, user_prompt) for cover letter generation.

        The system prompt is the shared instruction set with the one guidance
        block for this job's role family substituted in. Guidance written for
        the other families is never sent.
        """
        cfg = self._prompts["cover_letter"]
        key = self._archetype_key(archetype)

        # Plain replace rather than str.format: the system prompt contains
        # literal bracketed [Review: ...] markers and other punctuation that
        # format() would misread.
        system = cfg["system_prompt"].replace(
            "{archetype_guidance}", self.archetype_guidance(archetype)
        ).strip()

        notes_str = (user_notes or "").strip()
        rendered_notes = self._escape(notes_str) if notes_str else "(No additional notes provided.)"

        user = cfg["user_prompt_template"].format(
            cv_text=self._escape(self._cv_text),
            draft_cover_letter=self._escape(self._draft_cover_letter),
            job_title=self._escape(job_title or ""),
            company_name=self._escape(company_name or "Unknown"),
            job_location=self._escape(job_location or "Unknown"),
            job_description=self._escape(job_description or ""),
            archetype=self._escape(_ARCHETYPE_DESCRIPTIONS[key]),
            narrative=self._escape(self.render_narrative(archetype)
                                   or "(No narrative material provided.)"),
            user_notes=rendered_notes,
        )

        if "{user_notes}" not in cfg["user_prompt_template"] and notes_str:
            user += f"\n\n--- CANDIDATE'S ADDITIONAL NOTES & INSTRUCTIONS FOR THIS JOB ---\n{self._escape(notes_str)}\n"

        return system, user
