"""On-demand Grounded Salary Research & Fit Analysis.

Performs live web search grounded compensation research for specific job postings
using authoritative German salary benchmark sources (Gehalt.de, StepStone, Kununu,
Page Executive, Robert Half, and industry compensation studies).
Persists multi-turn conversations in data/salary_chats/{job_id}.json.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from google import genai
from google.genai import types as genai_types
from loguru import logger
from tenacity import (
    Retrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from job_search.ai.errors import RateLimitError, TemporaryError, classify_exception
from job_search.core.config import Config
from job_search.utils.api_rotation import GeminiAPIRotator


class SalaryResearchError(Exception):
    """Errors encountered while performing salary research."""


_KEY_WAIT_SECONDS = 20.0


def get_salary_chat_path(job_id: int | str, is_external: bool = False, chat_dir: str | Path = "data/salary_chats") -> Path:
    """Return the filesystem path for a salary chat file."""
    d = Path(chat_dir)
    prefix = "ext_" if is_external else ""
    return d / f"{prefix}{job_id}.json"


def load_salary_chat(
    job_id: int | str,
    is_external: bool = False,
    chat_dir: str | Path = "data/salary_chats",
) -> list[dict[str, Any]]:
    """Load conversation messages from disk."""
    p = get_salary_chat_path(job_id, is_external=is_external, chat_dir=chat_dir)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data.get("messages", [])
    except Exception as exc:
        logger.warning("Could not read salary chat file {}: {}", p, exc)
        return []


def save_salary_chat(
    job_id: int | str,
    messages: list[dict[str, Any]],
    is_external: bool = False,
    chat_dir: str | Path = "data/salary_chats",
) -> str:
    """Save conversation messages to disk and return the path."""
    p = get_salary_chat_path(job_id, is_external=is_external, chat_dir=chat_dir)
    p.parent.mkdir(parents=True, exist_ok=True)

    payload = {
        "job_id": job_id,
        "is_external": is_external,
        "updated_at": datetime.now().astimezone().isoformat(),
        "messages": messages,
    }
    p.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return str(p).replace("\\", "/")


def delete_salary_chat(
    job_id: int | str,
    is_external: bool = False,
    chat_dir: str | Path = "data/salary_chats",
) -> None:
    """Delete a salary chat file from disk if it exists."""
    p = get_salary_chat_path(job_id, is_external=is_external, chat_dir=chat_dir)
    if p.exists():
        try:
            p.unlink()
        except OSError as exc:
            logger.warning("Could not delete salary chat file {}: {}", p, exc)


def build_salary_research_prompt(
    job: Any,
    cv_data: dict[str, Any] | None = None,
    narrative_data: dict[str, Any] | None = None,
    user_note: str | None = None,
) -> str:
    """Construct the initial prompt instructing Gemini to perform grounded salary research."""
    title = getattr(job, "title", None) or "Unknown Title"
    company = getattr(job, "company_name", None) or "Unknown Company"
    location = getattr(job, "formattedLocation", None) or getattr(job, "location", None) or "Germany"
    desc = getattr(job, "description", None) or "No description provided."

    parts = [
        f"Please perform grounded salary research for this specific position in Germany:\n",
        f"- **Job Title**: {title}",
        f"- **Company**: {company}",
        f"- **Location**: {location}",
        "",
        "### Complete Job Description:",
        desc.strip(),
    ]

    if user_note and user_note.strip():
        parts.extend([
            "",
            "### Candidate's Specific Note / Constraints for this Research:",
            user_note.strip(),
        ])

    parts.extend([
        "",
        "### Research Mandate & Grounding Instructions:",
        "1. **MANDATORY GROUNDED SEARCH**: Search and synthesize live data specifically from:",
        "   - gehalt.de",
        "   - stepstone.de (StepStone Gehaltsplaner / Gehaltsreport)",
        "   - kununu.com (company-specific salaries and job title averages)",
        "   - pageexecutive.com / Michael Page Gehaltsübersicht",
        "   - roberthalf.de (Robert Half Gehaltsübersicht)",
        "   - other reputable German compensation benchmarks (e.g. Kienbaum, Hays, relevant tariff/collective agreements like IG Metall or TVöD if applicable).",
        "2. **RECENCY & INFLATION / AGING CALCULATIONS**:",
        "   - Prioritize recent (2024-2026) data.",
        "   - If citing data from 2-4 years ago (e.g., 2022 or 2023), explicitly state the year and calculate an annualized wage growth / inflation adjustment (~3.0% to 4.0% per annum in Germany) to bring the benchmark to current 2026 levels.",
        "3. **CANDIDATE FIT & SENIORITY POSITIONING**:",
        "   - Pinpoint where in the salary band (e.g. Median, 75th percentile, or 90th percentile) the candidate realistically belongs based on their background (10+ yrs procurement/spend leadership + Applied AI/LLM Master's with 1.2 grade).",
        "4. **OUTPUT FORMAT & BREVITY CONSTRAINTS (CRITICAL)**:",
        "   - Target length: **250 to 350 words total**. Deliver a high-density, scannable executive summary card suitable for a live chat widget.",
        "   - **DO NOT** regurgitate the candidate's CV or re-quote long excerpts from the job description.",
        "   - **DO NOT** write full conversational role-play scripts in this initial turn (summarize anchors as bullets; detailed scripts will be generated on request in follow-up chat turns).",
        "   - Structure your output strictly as follows:",
        "     - **🎯 Target Compensation Recommendation**: A compact markdown table with columns [Component, Conservative / Floor, Target / Median, High Anchor] for Base Salary, Variable/Bonus, and Total Target Cash (OTE), followed by 1 line noting the percentile positioning.",
        "     - **📊 Grounded Market Benchmarks (2026 Adjusted)**: A concise table with max 3-4 grounded sources: columns [Source, Benchmark Role / Scope, Reported Data, 2026 Equivalent].",
        "     - **⚖️ Fit Rationale & Tactical Levers**: Exactly 3 concise bullet points: (1) dual-domain advantage vs JD requirements, (2) company/location nuance (e.g. tariff vs AT, Frankfurt/Munich factor), (3) key high anchor & walk-away floor rationale.",
        "     - **Follow-up Prompt**: End with a single italicized sentence: *'💡 Ask below for full interview negotiation scripts, specific benefit/bonus trade-offs, or company-specific Kununu breakdowns.'*",
    ])

    return "\n".join(parts)


def _call_gemini_salary(
    cfg: Any,
    api_key: str,
    system_instruction: str,
    contents: list[genai_types.Content],
) -> str:
    """Execute Gemini call with Google Search Grounding enabled."""
    client = genai.Client(api_key=api_key)

    # Enable Google Search grounding tool
    tools = [genai_types.Tool(google_search=genai_types.GoogleSearch())]

    model_name = getattr(cfg, "model", "gemini-4-hydrogen")
    temperature = getattr(cfg, "temperature", 0.2)
    max_tokens = getattr(cfg, "max_tokens", 2048)

    response = client.models.generate_content(
        model=model_name,
        contents=contents,
        config=genai_types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=temperature,
            max_output_tokens=max_tokens,
            tools=tools,
            thinking_config=genai_types.ThinkingConfig(thinking_level="low"),
        ),
    )

    if response.candidates:
        finish = response.candidates[0].finish_reason
        if finish is not None and finish.name == "MAX_TOKENS":
            raise TemporaryError("Response was truncated due to max token limits.")

    text = response.text or ""

    # Check if grounding metadata contains search chunks/queries to append if not already in text
    if response.candidates and response.candidates[0].grounding_metadata:
        meta = response.candidates[0].grounding_metadata
        chunks = getattr(meta, "grounding_chunks", None) or []
        web_sources = []
        for ch in chunks:
            web = getattr(ch, "web", None)
            if web:
                uri = getattr(web, "uri", None)
                title = getattr(web, "title", None) or uri
                if uri and uri not in [s[1] for s in web_sources]:
                    web_sources.append((title, uri))

        lower_text = text.lower()
        has_sources = any(k in lower_text for k in ["retrieved web sources", "retrieved grounding sources", "### sources", "## sources"])
        if web_sources and not has_sources:
            text += "\n\n### Retrieved Web Sources:\n"
            for t, u in web_sources[:4]:
                text += f"- [{t}]({u})\n"

    return text


def ask_salary_research(
    config: Config,
    api_keys: list[str],
    job: Any,
    message: str | None = None,
    user_note: str | None = None,
    is_initial: bool = False,
    history: list[dict[str, Any]] | None = None,
    cv_data: dict[str, Any] | None = None,
    narrative_data: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Process an initial or follow-up salary research request with live search grounding."""
    if not api_keys:
        raise SalaryResearchError("No Gemini API keys configured.")

    cfg = getattr(config, "salary_research", None)
    if cfg is None:
        cfg = getattr(config, "assistant", None)

    rotator = GeminiAPIRotator(api_keys)

    # Candidate profile context
    cand_blocks = []
    if cv_data:
        cand_blocks.append("### Candidate CV:\n" + yaml.dump(cv_data, sort_keys=False, allow_unicode=True))
    if narrative_data:
        cand_blocks.append("### Candidate Career Narrative & Proof Points:\n" + yaml.dump(narrative_data, sort_keys=False, allow_unicode=True))

    cand_context = "\n\n---\n\n".join(cand_blocks) if cand_blocks else "Candidate background: 10+ yrs leadership in procurement/supply chain + Master's in Applied Data Science (AI/LLM)."

    system_instruction = (
        "You are an elite executive compensation advisor and talent intelligence consultant specializing in the German job market.\n"
        "Your mission is to provide rigorous, grounded salary intelligence for job positions in Germany.\n\n"
        "CORE RULES:\n"
        "1. STRICT GROUNDING: You MUST use Google Search to retrieve current, real-world salary data. Do not hallucinate or guess salary figures. "
        "Explicitly ground your research on gehalt.de, stepstone.de, kununu.com, pageexecutive.com, and roberthalf.de.\n"
        "2. RECENCY & CALCULATIONS: Give recent figures (2024-2026) the highest weight. When citing older benchmarks (e.g. 2022-2023), "
        "transparently calculate standard annual cost-of-living / wage inflation adjustments (~3-4% p.a.) to arrive at the current 2026 equivalent.\n"
        "3. EVIDENCE-BASED CANDIDATE FIT: Use the candidate's profile to evaluate where their seniority and dual-domain "
        "expertise (leadership + modern applied AI) falls within the market range.\n"
        "4. CONCISENESS & CONVERSATION-FIRST DESIGN (CRITICAL): The user reads your output in a live web chat widget. "
        "Keep initial research answers concise (~250-350 words). Never regurgitate their resume or copy large job description text back to them. "
        "Summarize benchmarks and levers cleanly. Detailed negotiation scripts, benefit trade-offs, and tariff drilldowns belong in follow-up chat turns when asked.\n"
        "5. HONESTY: If data for a specific small employer is sparse on Kununu, use comparable companies of similar size, industry, and city.\n\n"
        f"### Candidate Profile:\n{cand_context}"
    )

    messages = list(history or [])

    # If initial request or history is empty, generate initial prompt
    if is_initial or not messages:
        user_prompt = build_salary_research_prompt(
            job=job,
            cv_data=cv_data,
            narrative_data=narrative_data,
            user_note=user_note or message,
        )
        display_user_msg = (user_note or "").strip()
        if not display_user_msg:
            display_user_msg = "Please perform grounded market salary research for this role."
    else:
        if not message or not message.strip():
            raise SalaryResearchError("Follow-up message cannot be empty.")
        user_prompt = message.strip()
        display_user_msg = message.strip()

    contents: list[genai_types.Content] = []
    for past_msg in messages:
        role = "user" if past_msg.get("role") == "user" else "model"
        content_text = past_msg.get("raw_prompt") or past_msg.get("content", "")
        if content_text:
            contents.append(
                genai_types.Content(
                    role=role,
                    parts=[genai_types.Part.from_text(text=content_text)],
                )
            )

    contents.append(
        genai_types.Content(
            role="user",
            parts=[genai_types.Part.from_text(text=user_prompt)],
        )
    )

    retrier = Retrying(
        retry=retry_if_exception_type((RateLimitError, TemporaryError)),
        stop=stop_after_attempt(len(api_keys) * 2 + 1),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        reraise=True,
    )

    reply = ""
    try:
        for attempt in retrier:
            with attempt:
                key_idx, api_key = rotator.get_next_available_key(timeout=_KEY_WAIT_SECONDS)
                try:
                    reply = _call_gemini_salary(cfg, api_key, system_instruction, contents)
                    rotator.record_success(key_idx)
                except Exception as exc:
                    err = classify_exception(exc)
                    rotator.record_error(key_idx, type(err).__name__)
                    raise err
    except RateLimitError as exc:
        raise SalaryResearchError("All Gemini API keys are currently rate-limited.") from exc
    except TemporaryError as exc:
        raise SalaryResearchError(f"Gemini API temporary error: {exc}") from exc
    except Exception as exc:
        logger.exception("Salary research call failed: {}", exc)
        raise SalaryResearchError(f"Salary research request failed: {exc}") from exc

    now_iso = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    messages.append({
        "role": "user",
        "content": display_user_msg,
        "raw_prompt": user_prompt,
        "timestamp": now_iso,
    })
    messages.append({
        "role": "model",
        "content": reply,
        "timestamp": now_iso,
    })

    return reply, messages
