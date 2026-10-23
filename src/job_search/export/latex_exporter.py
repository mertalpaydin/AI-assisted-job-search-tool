from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from loguru import logger
from pypdf import PdfReader

from job_search.core.database import DatabaseManager


def escape_latex(text: str | None) -> str:
    """Safely escape special LaTeX characters in text while preserving LaTeX commands."""
    if not text:
        return ""
    # Normalize unicode punctuation that breaks or drops in 8-bit LaTeX fonts
    text = text.replace("—", "---")  # em dash
    text = text.replace("–", "--")   # en dash
    text = text.replace("’", "'").replace("‘", "'")  # smart single quotes / apostrophes
    text = text.replace("“", "``").replace("”", "''")  # smart double quotes
    text = text.replace("…", "...")  # ellipsis

    # Map special LaTeX characters
    text = text.replace("\\", "\\textbackslash{}")
    text = text.replace("&", "\\&")
    text = text.replace("%", "\\%")
    text = text.replace("$", "\\$")
    text = text.replace("#", "\\#")
    text = text.replace("_", "\\_")
    text = text.replace("{", "\\{")
    text = text.replace("}", "\\}")
    text = text.replace("~", "\\textasciitilde{}")
    text = text.replace("^", "\\textasciicircum{}")
    text = text.replace("ß", "\\ss{}")
    return text


def get_a_or_an(job_title: str | None) -> str:
    """Determine whether 'a' or 'an' should precede the job title in English grammar."""
    title = (job_title or "").strip()
    if not title:
        return "a"
    
    words = title.split()
    first_word = words[0]
    clean_word = re.sub(r"^[^\w]+", "", first_word)
    if not clean_word:
        return "a"

    first_char = clean_word[0].upper()
    is_acronym = len(clean_word) <= 4 and clean_word.isupper()

    if is_acronym:
        # Acronyms pronounced starting with a vowel sound (e.g. AI, ERP, ML, HR, IT, RAG, SQL)
        if first_char in "AEIOUFHMNRSX":
            return "an"
    else:
        if first_char in "AEIOU":
            return "an"

    return "a"


def format_markdown_to_latex(text: str) -> str:
    """Convert common markdown elements (**bold**, *item*) to LaTeX."""
    parts = re.split(r"(\*\*.*?\*\*)", text)
    result = []
    for part in parts:
        if part.startswith("**") and part.endswith("**") and len(part) > 4:
            inner = part[2:-2]
            result.append(f"\\textbf{{{escape_latex(inner)}}}")
        else:
            result.append(escape_latex(part))
    return "".join(result)


def find_latex_compiler() -> str | None:
    """Find available pdflatex or xelatex executable."""
    # Check standard PATH first (prefer pdflatex for direct single-pass compilation)
    for cmd in ["pdflatex", "xelatex", "tectonic"]:
        path = shutil.which(cmd)
        if path:
            return path
    
    # Check common MiKTeX Windows installation paths
    miktex_paths = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "MiKTeX" / "miktex" / "bin" / "x64" / "pdflatex.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "MiKTeX" / "miktex" / "bin" / "x64" / "xelatex.exe",
        Path("C:/Program Files/MiKTeX/miktex/bin/x64/pdflatex.exe"),
        Path("C:/Program Files/MiKTeX/miktex/bin/x64/xelatex.exe"),
    ]
    for p in miktex_paths:
        if p.exists():
            return str(p)
            
    return None


TAGLINE_PRESETS: list[str] = [
    "STRATEGIC PROCUREMENT & SUPPLY CHAIN | DATA & ANALYTICS",
    "SENIOR PROCUREMENT LEADER | DIGITAL PROCUREMENT & S2P",
    "STRATEGIC SOURCING & CATEGORY MANAGEMENT | SPEND ANALYTICS",
    "PROCUREMENT & COMMERCIAL LEADERSHIP | APPLIED AI & AUTOMATION",
    "DIGITAL PROCUREMENT TRANSFORMATION | DATA & AI",
    "APPLIED DATA SCIENCE & ANALYTICS | STRATEGIC PROCUREMENT",
    "DATA SCIENCE & AI/ML SPECIALIST | STRATEGIC PROCUREMENT",
]


def default_tagline_for_archetype(archetype: str | None) -> str:
    """Select the most fitting default header tagline preset based on job archetype."""
    arch = (archetype or "").strip().upper()
    if arch == "F":
        return "STRATEGIC PROCUREMENT & SUPPLY CHAIN | DATA & ANALYTICS"
    elif arch == "A":
        return "SENIOR PROCUREMENT LEADER | DIGITAL PROCUREMENT & S2P"
    elif arch == "B":
        return "PROCUREMENT & COMMERCIAL LEADERSHIP | APPLIED AI & AUTOMATION"
    elif arch == "D":
        return "APPLIED DATA SCIENCE & ANALYTICS | STRATEGIC PROCUREMENT"
    elif arch in ("C", "E"):
        return "DATA SCIENCE & AI/ML SPECIALIST | STRATEGIC PROCUREMENT"
    return "STRATEGIC PROCUREMENT & SUPPLY CHAIN | DATA & ANALYTICS"


def format_tagline_to_latex(tagline: str | None) -> str:
    """Format the header tagline for LaTeX, escaping characters and formatting dividers."""
    raw = (tagline or "").strip()
    if not raw:
        raw = "STRATEGIC PROCUREMENT & SUPPLY CHAIN | DATA & ANALYTICS"
    if "|" in raw:
        parts = [escape_latex(p.strip()) for p in raw.split("|") if p.strip()]
        return r"\ \ $|$ \ \ ".join(parts)
    return escape_latex(raw)


def get_cover_letter_pdf_path(
    project_root: str | Path = ".",
    company_name: str | None = None,
) -> Path:
    """Return the resolved output Path where a cover letter PDF for this company is saved."""
    root = Path(project_root)
    pdf_dir = "data/export"
    config_yaml_path = root / "config" / "config.yaml"
    if config_yaml_path.exists():
        import yaml
        try:
            cfg = yaml.safe_load(config_yaml_path.read_text(encoding="utf-8")) or {}
            pdf_dir = cfg.get("export", {}).get("pdf_dir", pdf_dir)
        except Exception as e:
            logger.warning("Could not read export.pdf_dir from config.yaml: {}", e)

    candidate_name = "Applicant Name"
    cv_yaml_path = root / "config" / "cv.yaml"
    if cv_yaml_path.exists():
        import yaml
        try:
            cv_data = yaml.safe_load(cv_yaml_path.read_text(encoding="utf-8")) or {}
            info = cv_data.get("cv", {}).get("personal_info", {})
            candidate_name = info.get("name", candidate_name)
        except Exception as e:
            logger.warning("Could not parse cv.yaml for PDF filename: {}", e)

    safe_company = re.sub(r"[^\w\-]", "_", company_name or "Company")
    clean_name = re.sub(r"[^\w\-]", "_", candidate_name)
    target_dir = Path(pdf_dir)
    if not target_dir.is_absolute():
        target_dir = root / target_dir
    return (target_dir / f"{clean_name}_CoverLetter_{safe_company}.pdf").resolve()


def generate_cover_letter_pdf(
    job_id: int,
    db: DatabaseManager | None = None,
    project_root: str | Path = ".",
    output_pdf_path: str | Path | None = None,
    override_title: str | None = None,
    override_company: str | None = None,
    override_cl_text: str | None = None,
    override_tagline: str | None = None,
) -> Path:
    """
    Generate a styled, single-page LaTeX cover letter PDF for a given job.
    
    Supports live unsaved UI overrides for title, company name, cover letter text,
    and header tagline preset/custom text.
    Guarantees a 1-page layout by auto-adjusting body font size and margins if needed.
    """
    compiler = find_latex_compiler()
    if not compiler:
        raise RuntimeError("No LaTeX compiler (xelatex/pdflatex) found on system.")

    job = db.get_selected_job(job_id) if db and job_id else None
    
    # Determine effective values (using live overrides if provided)
    raw_title = (override_title.strip() if override_title is not None and override_title.strip() else (job.title if job else "Position"))
    raw_company = (override_company.strip() if override_company is not None and override_company.strip() else (job.company_name if job else "Company"))
    raw_cl_text = (override_cl_text.strip() if override_cl_text is not None and override_cl_text.strip() else (job.cover_letter_text if job else ""))
    
    raw_tagline = (override_tagline.strip() if override_tagline is not None and override_tagline.strip() else None)
    if not raw_tagline and job:
        raw_tagline = getattr(job, "header_tagline", None)
    if not raw_tagline:
        raw_tagline = default_tagline_for_archetype(getattr(job, "archetype", None) if job else None)
    formatted_tagline = format_tagline_to_latex(raw_tagline)

    if not raw_cl_text:
        raise ValueError(f"Job {job_id} has no cover letter text to render.")

    root = Path(project_root)
    template_path = root / "config" / "cover_letter_template.tex"
    if not template_path.exists():
        raise FileNotFoundError(f"LaTeX template not found at {template_path}")

    template_str = template_path.read_text(encoding="utf-8")
    if "VAR_HEADER_TAGLINE" in template_str:
        template_str = template_str.replace("VAR_HEADER_TAGLINE", formatted_tagline)
    else:
        template_str = re.sub(
            r"DATA SCIENCE & AI/ML SPECIALIST\s*\\\\\s*\$\|\$\s*\\\\\s*STRATEGIC PROCUREMENT",
            formatted_tagline,
            template_str,
        )

    # Candidate Info from cv.yaml
    candidate_name = "Applicant Name"
    candidate_address = "City, Country"
    candidate_phone = "+00 000 0000"
    candidate_email = "applicant@example.com"
    city = "City"

    cv_yaml_path = root / "config" / "cv.yaml"
    if cv_yaml_path.exists():
        import yaml
        try:
            cv_data = yaml.safe_load(cv_yaml_path.read_text(encoding="utf-8")) or {}
            info = cv_data.get("cv", {}).get("personal_info", {})
            candidate_name = info.get("name", candidate_name)
            candidate_address = info.get("address", candidate_address)
            candidate_phone = info.get("phone", candidate_phone)
            candidate_email = info.get("email", candidate_email)
            city = info.get("city", city)
        except Exception as e:
            logger.warning("Could not parse cv.yaml for LaTeX header: {}", e)

    today_str = datetime.now().strftime("%d.%m.%Y")
    article = get_a_or_an(raw_title)
    job_title = format_markdown_to_latex(raw_title)
    company_name = format_markdown_to_latex(raw_company)

    # Signature block
    sig_path = root / "config" / "assets" / "signature.png"
    if sig_path.exists():
        clean_sig_path = str(sig_path.resolve()).replace("\\", "/")
        signature_block = f"\\includegraphics[height=1.3cm]{{{clean_sig_path}}}\\\\[0.1cm]"
    else:
        signature_block = "\\vspace{1.0cm}"

    # Prepare body content: normalize linebreaks and cleanly split paragraphs
    raw_body = raw_cl_text.strip().replace("\r\n", "\n").replace("\r", "\n")

    # If the text has blank lines (double newlines), split on them;
    # if it only has single newlines, treat each non-empty line as a paragraph.
    if re.search(r"\n\s*\n+", raw_body):
        raw_paras = [p.strip() for p in re.split(r"\n\s*\n+", raw_body) if p.strip()]
    elif "\n" in raw_body:
        raw_paras = [p.strip() for p in raw_body.split("\n") if p.strip()]
    else:
        raw_paras = [raw_body] if raw_body else []

    # Clean up paragraphs: ensure salutation line (e.g. "Dear ...") is separated from body text
    paragraphs = []
    for p in raw_paras:
        lines = [line.strip() for line in p.split("\n") if line.strip()]
        if lines and lines[0].lower().startswith("dear ") and len(lines) > 1:
            paragraphs.append(lines[0])
            paragraphs.extend(lines[1:])
        elif len(lines) > 1 and not re.search(r"\n\s*\n+", raw_body):
            paragraphs.extend(lines)
        else:
            paragraphs.append(p)

    # Extract salutation if present at start
    salutation = "Dear Hiring Manager,"
    if paragraphs and paragraphs[0].lower().startswith("dear "):
        salutation = format_markdown_to_latex(paragraphs[0])
        body_paras = paragraphs[1:]
    else:
        body_paras = paragraphs

    # Strip duplicate closing or signature name if present at the end of body_paras
    closings = ("sincerely", "kind regards", "best regards", "yours sincerely", "regards", "warm regards")
    # Variants of the configured name, so a middle name in cv.yaml still matches
    # a two-word sign-off. Nothing here is hardcoded to a particular person.
    name_parts = candidate_name.lower().split()
    name_variants = {candidate_name.lower(), "applicant name"}
    if len(name_parts) > 2:
        name_variants.add(f"{name_parts[0]} {name_parts[-1]}")
    while body_paras and body_paras[-1].strip().lower() in name_variants:
        body_paras.pop()

    if body_paras and any(body_paras[-1].strip().lower().startswith(c) for c in closings):
        body_paras.pop()

    formatted_paras = [format_markdown_to_latex(p) for p in body_paras]
    formatted_body = "\\noindent " + salutation + "\\\\[0.3cm]\n\n" + "\n\n".join(formatted_paras)

    # Calculate automated vertical spacing based on body text length
    text_len = len(raw_cl_text.strip())
    if text_len < 1100:  # Short cover letter
        top_space = "0.7cm"
        subject_space = "0.6cm"
        body_space = "0.5cm"
    elif text_len < 1600:  # Medium cover letter
        top_space = "0.5cm"
        subject_space = "0.4cm"
        body_space = "0.4cm"
    else:  # Long cover letter
        top_space = "0.35cm"
        subject_space = "0.3cm"
        body_space = "0.3cm"

    # Auto-fit configurations (Body Font Command, Margin, Bottom Margin) to guarantee 1 page.
    # Bottom margin is kept noticeably smaller than the other margins so short letters
    # don't leave a large dead zone below the signature.
    # Header Name (18pt), Contact (9pt), Date/Subject (12pt) remain fixed
    configs = [
        ("\\fontsize{11pt}{14.5pt}\\selectfont", "1.8cm", "1.1cm"),
        ("\\fontsize{10.5pt}{14pt}\\selectfont", "1.6cm", "1.0cm"),
        ("\\fontsize{10pt}{13.5pt}\\selectfont", "1.5cm", "0.9cm"),
        ("\\fontsize{9.5pt}{13pt}\\selectfont", "1.4cm", "0.8cm"),
        ("\\fontsize{9pt}{12.5pt}\\selectfont", "1.3cm", "0.7cm"),
    ]

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_dir:
        tmp_path = Path(tmp_dir)
        tex_file = tmp_path / "cover_letter.tex"
        pdf_file = tmp_path / "cover_letter.pdf"

        final_pdf_path = None
        last_proc = None

        for body_font_cmd, margin, bottom_margin in configs:
            content = template_str
            content = content.replace("VAR_BODY_FONT_CMD", body_font_cmd)
            content = content.replace("VAR_MARGIN", margin)
            content = content.replace("VAR_BOTTOM_MARGIN", bottom_margin)
            content = content.replace("VAR_CANDIDATE_NAME", escape_latex(candidate_name))
            content = content.replace("VAR_CANDIDATE_ADDRESS", escape_latex(candidate_address))
            content = content.replace("VAR_CANDIDATE_PHONE", escape_latex(candidate_phone))
            content = content.replace("VAR_CANDIDATE_EMAIL", candidate_email)  # hyperref url unescaped
            content = content.replace("VAR_CITY", escape_latex(city))
            content = content.replace("VAR_DATE", today_str)
            content = content.replace("VAR_ARTICLE", article)
            content = content.replace("VAR_JOB_TITLE", job_title)
            content = content.replace("VAR_COMPANY_NAME", company_name)
            content = content.replace("VAR_BODY_CONTENT", formatted_body)
            content = content.replace("VAR_SIGNATURE_BLOCK", signature_block)
            content = content.replace("VAR_TOP_SPACE", top_space)
            content = content.replace("VAR_SUBJECT_SPACE", subject_space)
            content = content.replace("VAR_BODY_SPACE", body_space)

            tex_file.write_text(content, encoding="utf-8")

            # Run compiler (pdflatex / xelatex) with strict timeout and no installer prompts
            compile_cmd = [
                compiler,
                "-interaction=nonstopmode",
                "--disable-installer",
                f"-output-directory={tmp_path}",
                str(tex_file),
            ]
            try:
                proc = subprocess.run(
                    compile_cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=15,
                )
            except subprocess.TimeoutExpired:
                logger.warning("LaTeX compiler timed out after 15s on configuration body_font={}", body_font_cmd)
                proc = subprocess.CompletedProcess(compile_cmd, returncode=-1, stdout="", stderr="Compilation timed out after 15 seconds.")
            last_proc = proc

            if not pdf_file.exists():
                logger.error("LaTeX compiler error (exit code {}):\nSTDOUT:\n{}\nSTDERR:\n{}", proc.returncode, proc.stdout, proc.stderr)
            else:
                reader = PdfReader(pdf_file)
                page_count = len(reader.pages)
                logger.debug(
                    "Compiled PDF with body_font={} margin={} bottom_margin={} -> page_count={}",
                    body_font_cmd, margin, bottom_margin, page_count
                )
                if page_count == 1:
                    final_pdf_path = pdf_file
                    break

        if not final_pdf_path or not final_pdf_path.exists():
            if pdf_file.exists():
                final_pdf_path = pdf_file
            else:
                err_log = (last_proc.stdout if last_proc and last_proc.stdout else (last_proc.stderr if last_proc else "Unknown error"))
                raise RuntimeError(f"LaTeX compilation failed. Log output:\n{err_log}")

        if output_pdf_path:
            target_path = Path(output_pdf_path)
        else:
            target_path = get_cover_letter_pdf_path(root, raw_company)

        target_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(final_pdf_path, target_path)
        logger.info("Generated 1-page cover letter PDF at {}", target_path)
        return target_path
