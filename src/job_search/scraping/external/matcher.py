"""
Cross-reference external job postings against cached LinkedIn jobs in data/jobs.db.
Provides read-only matching with normalized employer names and titles.

A posting matches when both gates pass:
- company: the names share distinctive (IDF-weighted) words, or are near-identical
  spellings, scoring at least COMPANY_MIN_SCORE;
- title: character similarity of at least TITLE_MIN_SIMILARITY, or the shorter
  title's words are all contained in the longer one (same role with a location,
  team or company-name suffix) without a seniority difference.
"""
from __future__ import annotations

import difflib
import math
import re
import sqlite3
from pathlib import Path
from typing import Any

from loguru import logger

from job_search.core.external_database import linkedin_status_desc

TITLE_MIN_SIMILARITY = 0.85
COMPANY_MIN_SCORE = 0.5
# Character similarity at which two company names count as spelling variants
# even without shared words ("boehringer ingelheim" vs "böhringer ingelheim").
COMPANY_FUZZY_THRESHOLD = 0.85
# Company words shared by more employers than this ("deutschland", "consulting")
# are too generic to pull in candidates on their own.
MAX_TOKEN_COMPANIES = 150
# Containment needs this many meaningful words in the shorter title; a two-word
# title is only accepted when the longer one adds at most MAX_EXTRA_WORDS_SHORT.
MIN_CONTAINED_WORDS = 3
MAX_EXTRA_WORDS_SHORT = 2

_TITLE_NOISE = {
    "all", "genders", "gender", "diverse", "divers", "gn", "and", "und", "the", "of",
    "for", "in", "im", "to", "at", "with", "mit", "oder", "or",
}
_SENIORITY = {
    "senior", "sr", "junior", "jr", "lead", "principal", "staff", "head", "associate",
    "director", "chief", "vp", "intern", "werkstudent", "praktikant", "trainee",
    "graduate", "i", "ii", "iii", "iv",
}
# Gender markers left after punctuation removal: "f m x", "w m d", "d m w".
_GENDER_RE = re.compile(r"\b[mwfdx](?:\s+[mwfdx]){1,2}\b")
# Trailing location: "... in frankfurt main", "... am main".
_LOCATION_RE = re.compile(r"\b(?:in|am|bei)\s+[^\W\d_]+(?:\s+(?:am|an der|main))*\s*$")


def normalize_text(text: str | None) -> str:
    """Normalize company name or title for fuzzy and exact matching."""
    if not text:
        return ""
    t = text.lower()
    # Remove gender indicators common in German postings
    t = re.sub(
        r"\(m/[wfd]/[dmf]\)|\(all genders\)|m/w/d|w/m/d|f/m/d|\(m/w/d\)|\[m/w/d\]|\(gn\)",
        "",
        t,
        flags=re.IGNORECASE,
    )
    # Remove common corporate entity suffixes
    t = re.sub(
        r"\b(gmbh|ag|se|co\.?\s*kg|kgaa|inc\.?|corp\.?|llc|ltd\.?|holding|group)\b",
        "",
        t,
        flags=re.IGNORECASE,
    )
    # Remove punctuation
    t = re.sub(r"[^\w\s]", " ", t)
    return " ".join(t.split())


def _strip_affix(title: str, company: str) -> str:
    """Drop a company name used as a title prefix or suffix ("ntt data: ...")."""
    if company and len(title) > len(company):
        if title.startswith(company + " "):
            return title[len(company) + 1:]
        if title.endswith(" " + company):
            return title[: -len(company) - 1]
    return title


def title_words(norm_title: str, companies: tuple[str, ...] = ()) -> list[str]:
    """Meaningful words of a normalized title, without company affixes,
    gender markers, a trailing location or filler words."""
    t = norm_title
    for c in companies:
        t = _strip_affix(t, c)
    t = _GENDER_RE.sub(" ", t)
    t = _LOCATION_RE.sub("", t.strip())
    return [w for w in t.split() if w not in _TITLE_NOISE]


def titles_contained(a: list[str], b: list[str]) -> bool:
    """True if every word of the shorter title appears in the longer one,
    the extra words carry no seniority, and the shorter title is specific enough."""
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    s, l_ = set(short), set(long_)
    if len(s) < 2 or not s <= l_:
        return False
    extra = l_ - s
    if extra & _SENIORITY:
        return False
    return len(s) >= MIN_CONTAINED_WORDS or len(extra) <= MAX_EXTRA_WORDS_SHORT


class LinkedInMatcher:
    """Read-only matcher against local data/jobs.db."""

    def __init__(self, db_path: str | Path = "data/jobs.db") -> None:
        self._db_path = Path(db_path)
        self._indexed = False
        self._company_index: dict[str, list[dict[str, Any]]] = {}
        # word -> normalized company names containing it, to avoid scanning
        # every company for each posting.
        self._token_index: dict[str, set[str]] = {}
        self._idf: dict[str, float] = {}
        self._unseen_idf = 0.0

    def _load_index(self) -> None:
        if self._indexed:
            return
        if not self._db_path.exists():
            logger.warning("LinkedIn database not found at {}; matching disabled.", self._db_path)
            self._indexed = True
            return

        try:
            conn = sqlite3.connect(f"file:{self._db_path}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            cur.execute(
                """
                SELECT job_id, company_name, title, application_status, is_selected, cv_match_score
                FROM jobs
                WHERE company_name IS NOT NULL AND title IS NOT NULL
                """
            )
            rows = cur.fetchall()
            for r in rows:
                norm_c = normalize_text(r["company_name"])
                if not norm_c:
                    continue
                if norm_c not in self._company_index:
                    self._company_index[norm_c] = []
                    for token in set(norm_c.split()):
                        self._token_index.setdefault(token, set()).add(norm_c)

                status_desc = linkedin_status_desc(
                    r["application_status"], r["is_selected"], r["cv_match_score"]
                )

                self._company_index[norm_c].append({
                    "job_id": r["job_id"],
                    "company_name": r["company_name"],
                    "title": r["title"],
                    "norm_title": normalize_text(r["title"]),
                    "status_desc": status_desc,
                })
            conn.close()
            n = len(self._company_index)
            self._idf = {t: math.log((n + 1) / len(cs)) for t, cs in self._token_index.items()}
            self._unseen_idf = math.log(n + 1)
            self._indexed = True
            logger.info("LinkedInMatcher indexed {} companies from {}", n, self._db_path)
        except Exception as e:
            logger.warning("Failed to index LinkedIn jobs from {}: {}", self._db_path, e)
            self._indexed = True

    def company_score(self, a: str, b: str) -> float:
        """Similarity of two normalized company names in [0, 1].

        Shared words weighted by rarity, relative to the shorter name ("ey" vs
        "ey consulting" -> 1.0, "continental" shared with "continental industry"
        -> high, "business solutions" -> low). Character similarity only counts
        for near-identical spellings, so "awin global" never matches
        "techbiz global" on looks alone.
        """
        if not a or not b:
            return 0.0
        if a == b:
            return 1.0
        wa, wb = set(a.split()), set(b.split())
        idf = lambda t: self._idf.get(t, self._unseen_idf)  # noqa: E731
        denom = min(sum(map(idf, wa)), sum(map(idf, wb)))
        overlap = sum(map(idf, wa & wb)) / denom if denom else 0.0
        chars = difflib.SequenceMatcher(None, a, b).ratio()
        return max(overlap, chars) if chars >= COMPANY_FUZZY_THRESHOLD else overlap

    def _candidate_companies(self, norm_comp: str) -> set[str]:
        keys = {norm_comp} if norm_comp in self._company_index else set()
        for token in norm_comp.split():
            companies = self._token_index.get(token, set())
            if len(companies) <= MAX_TOKEN_COMPANIES:
                keys |= companies
        return keys

    def find_match(
        self,
        company_name: str | None,
        title: str | None,
        threshold: float = TITLE_MIN_SIMILARITY,
    ) -> dict[str, Any] | None:
        """
        Attempt to find a matching LinkedIn job in jobs.db.
        Returns the match with the most similar title among candidates passing
        both the company and title gates, else None.
        """
        self._load_index()
        if not company_name or not title or not self._company_index:
            return None

        norm_comp = normalize_text(company_name)
        norm_title = normalize_text(title)
        if len(norm_comp) < 2 or not norm_title:
            return None

        best: tuple[float, float] | None = None
        best_candidate = None
        for c_key in self._candidate_companies(norm_comp):
            c_score = self.company_score(norm_comp, c_key)
            if c_score < COMPANY_MIN_SCORE:
                continue
            words = title_words(norm_title, (norm_comp, c_key))
            for cand in self._company_index[c_key]:
                t_score = difflib.SequenceMatcher(None, norm_title, cand["norm_title"]).ratio()
                if t_score < threshold and not titles_contained(
                    words, title_words(cand["norm_title"], (norm_comp, c_key))
                ):
                    continue
                if best is None or (t_score, c_score) > best:
                    best = (t_score, c_score)
                    best_candidate = cand

        if best_candidate is None:
            return None
        return {
            "matched_linkedin_job_id": best_candidate["job_id"],
            "matched_similarity": round(best[0], 3),
            "matched_linkedin_status": best_candidate["status_desc"],
            "matched_linkedin_title": best_candidate["title"],
            "matched_linkedin_company": best_candidate["company_name"],
        }
