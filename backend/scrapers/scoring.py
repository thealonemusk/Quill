"""Heuristic relevance scoring for discovered jobs."""

from __future__ import annotations

from typing import List, Optional, Tuple

from backend.autopilot.select import Tier, company_tier
from backend.scrapers.filter_utils import parse_experience_years, ENTRY_TITLE_SIGNALS

# Company quality comes from `autopilot.select.company_tier`, which is the
# curated FAANG/ELITE/STRONG/KNOWN ranking and matches on whole words.
#
# This used to score against TOP_COMPANIES — the list of career boards the
# scrapers crawl, which is not a quality ranking at all. Two consequences:
# Google, Microsoft, Amazon and Uber got no bonus because they run their own
# ATS and live in bigtech.py, while "Accenture India" and "Adobe India" did.
# The test was also `premium in company or company in premium`, and the
# reversed half is true for any short string — an empty company name matched
# every premium name and scored a perfect 100.


def _title_matches_role(title: str, roles: List[str]) -> Tuple[bool, bool]:
    """Return (exact_match, partial_match)."""
    title_lower = title.lower()
    for role in roles:
        rl = role.lower().strip()
        if not rl:
            continue
        if rl in title_lower:
            return True, False
        words = rl.split()
        if len(words) > 1 and all(w in title_lower for w in words):
            return False, True
    return False, False


def _score_platform(platform: str, jd_text: str) -> Tuple[float, Optional[str]]:
    if platform == "company_careers":
        if len(jd_text) >= 200:
            return 14.0, "Direct career site (with JD)"
        return 4.0, "Direct career site"
    if platform == "linkedin":
        return 8.0, "LinkedIn listing"
    if platform == "naukri":
        return 10.0, "Naukri (0-2 yr filter)"
    return 0.0, None


def _score_role_and_entry(title: str, title_lower: str, target_roles: List[str]) -> Tuple[float, List[str]]:
    delta = 0.0
    reasons: List[str] = []
    exact, partial = _title_matches_role(title, target_roles)
    if exact:
        delta += 20
        reasons.append("Strong role match")
    elif partial:
        delta += 12
        reasons.append("Partial role match")
    if any(sig in title_lower for sig in ENTRY_TITLE_SIGNALS):
        delta += 14
        reasons.append("Entry-level signals")
    return delta, reasons


def _score_location(
    location: str, title_lower: str, jd_lower: str, preferred_locations: List[str]
) -> Tuple[float, Optional[str]]:
    for loc in preferred_locations:
        ll = loc.lower().strip()
        if ll and (ll in location or ll in jd_lower):
            return 10.0, f"Location: {loc}"
    if ("remote" in location or "remote" in title_lower) and any(
        m in location
        for m in ("india", "bengaluru", "bangalore", "hyderabad", "pune", "noida", "gurgaon", "gurugram")
    ):
        return 8.0, "Remote-friendly"
    return 0.0, None


def _score_tier(job_data: dict) -> Tuple[Tier, float, Optional[str]]:
    tier = company_tier(job_data.get("company", ""))
    if tier >= Tier.ELITE:
        return tier, 14.0, f"{tier.name.capitalize()} company"
    if tier is Tier.STRONG:
        return tier, 10.0, "Well-known company"
    if tier is Tier.KNOWN:
        return tier, 5.0, "Recognised company"
    return tier, 0.0, None


def _score_experience(
    job_data: dict, title_lower: str, jd_lower: str, experience_years: int
) -> Tuple[float, Optional[str]]:
    exp_str = job_data.get("experience_required", "")
    exp_range = (
        parse_experience_years(exp_str)
        or parse_experience_years(title_lower)
        or parse_experience_years(jd_lower)
    )
    if not exp_range:
        return 0.0, None
    min_y, _max_y = exp_range
    if min_y <= experience_years + 0.5:
        return 8.0, "Experience fits profile"
    if min_y <= experience_years + 1.5:
        return 3.0, None
    return -10.0, None


def score_job(
    job_data: dict,
    target_roles: List[str],
    preferred_locations: List[str],
    experience_years: int = 1,
) -> Tuple[float, str]:
    """Score 0–100 with a short human-readable reason."""
    score = 52.0
    reasons: List[str] = []

    title = job_data.get("title", "")
    title_lower = title.lower()
    platform = job_data.get("platform", "")
    location = job_data.get("location", "").lower()
    jd_text = job_data.get("jd_text", "") or ""
    jd_lower = jd_text[:3000].lower()

    delta, reason = _score_platform(platform, jd_text)
    score += delta
    if reason:
        reasons.append(reason)

    delta, role_reasons = _score_role_and_entry(title, title_lower, target_roles)
    score += delta
    reasons.extend(role_reasons)

    delta, reason = _score_location(location, title_lower, jd_lower, preferred_locations)
    score += delta
    if reason:
        reasons.append(reason)

    tier, delta, reason = _score_tier(job_data)
    score += delta
    if reason:
        reasons.append(reason)

    delta, reason = _score_experience(job_data, title_lower, jd_lower, experience_years)
    score += delta
    if reason:
        reasons.append(reason)

    if len(jd_text) > 400:
        score += 5
        reasons.append("Detailed JD")
    elif platform == "company_careers" and len(jd_text) < 80:
        score -= 10
        reasons.append("Thin career listing")

    # Same source as the bonus above, so the two can never disagree — the old
    # STAFFING_KEYWORDS list was a second, shorter copy of EXCLUDED_MARKERS.
    if tier is Tier.EXCLUDED:
        score -= 15
        reasons.append("Staffing / IT services")

    if job_data.get("easy_apply"):
        score += 4

    score = max(0.0, min(100.0, round(score, 1)))
    fit_reason = "; ".join(reasons[:4]) if reasons else "Matched search criteria"
    return score, fit_reason
