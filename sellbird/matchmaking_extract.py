"""Parse budget and creator-rate numbers from reply text (no extra model call).

Used after a brand or creator replies so qualification and rate confirmation
can happen on the cheap free/low-cost path. Conservative: only stores numbers
that clearly look like money, never invented values.
"""

from __future__ import annotations

import re

_MONEY = re.compile(
    r"(?<!\w)(?:usd|us\$|\$|£|cad\s*\$?|c\$)?\s*(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*"
    r"(k|m|thousand|million)?(?:\s*(?:usd|dollars?|gbp|cad))?",
    re.I,
)
_RANGE_SEP = re.compile(r"\s*(?:-|–|—|to|and)\s*", re.I)

_INTEGRATION_HINT = re.compile(
    r"\b(integration|sponsor spot|60[\s-]*sec|in[- ]video|mid[- ]roll|mention)\b",
    re.I,
)
_DEDICATED_HINT = re.compile(
    r"\b(dedicated|full video|sponsored video|custom video|long[- ]form)\b",
    re.I,
)
_BUDGET_HINT = re.compile(
    r"\b(budget|spend|we can do|we have|up to|around|roughly|range)\b",
    re.I,
)
_GOAL_HINT = re.compile(
    r"\b(awareness|signups?|trials?|installs?|downloads?|pipeline|demos?|leads?)\b",
    re.I,
)
_TIMELINE_HINT = re.compile(
    r"\b((?:next|this)\s+(?:week|month|quarter)|q[1-4]|30 days|60 days|90 days|"
    r"january|february|march|april|may|june|july|august|september|october|"
    r"november|december)\b",
    re.I,
)
_MEDIA_KIT = re.compile(
    r"https?://[^\s<>\"]*(?:mediakit|media-kit|presskit|rate[- ]?card)[^\s<>\"]*",
    re.I,
)


def _to_usd(amount: float, suffix: str, raw: str) -> float:
    s = (suffix or "").lower()
    if s in ("k", "thousand"):
        amount *= 1_000
    elif s in ("m", "million"):
        amount *= 1_000_000
    if "£" in raw or "gbp" in raw.lower():
        amount *= 1.27  # rough; stored as USD estimate
    return round(amount, 2)


def parse_money_values(text: str) -> list[float]:
    values: list[float] = []
    for m in _MONEY.finditer(text or ""):
        raw = m.group(0)
        try:
            num = float(m.group(1).replace(",", ""))
        except ValueError:
            continue
        if num <= 0:
            continue
        usd = _to_usd(num, m.group(2) or "", raw)
        if 20 <= usd <= 5_000_000:
            values.append(usd)
    return values


def extract_creator_rates(text: str) -> dict:
    """Return integration/dedicated rates and optional media-kit URL."""
    text = text or ""
    values = parse_money_values(text)
    out = {
        "integration_rate_usd": 0.0,
        "dedicated_rate_usd": 0.0,
        "media_kit_url": "",
        "availability": "",
    }
    kit = _MEDIA_KIT.search(text)
    if kit:
        out["media_kit_url"] = kit.group(0).rstrip(").,;")

    if not values:
        return out

    lo, hi = min(values), max(values)
    if _DEDICATED_HINT.search(text) and _INTEGRATION_HINT.search(text) and lo != hi:
        out["integration_rate_usd"] = lo
        out["dedicated_rate_usd"] = hi
    elif _DEDICATED_HINT.search(text):
        out["dedicated_rate_usd"] = lo
    elif _INTEGRATION_HINT.search(text):
        out["integration_rate_usd"] = lo
    else:
        # A single quoted rate with no type → treat as integration (the usual ask).
        out["integration_rate_usd"] = lo
        if hi > lo:
            out["dedicated_rate_usd"] = hi
    return out


def extract_brand_campaign(text: str) -> dict:
    """Return budget range plus any goal/timeline phrases found."""
    text = text or ""
    values = parse_money_values(text)
    out = {
        "budget_min_usd": 0.0,
        "budget_max_usd": 0.0,
        "campaign_goal": "",
        "timeline": "",
    }
    if values and (_BUDGET_HINT.search(text) or "$" in text or "usd" in text.lower()):
        out["budget_min_usd"] = min(values)
        out["budget_max_usd"] = max(values)
    goal = _GOAL_HINT.search(text)
    if goal:
        out["campaign_goal"] = goal.group(0)
    when = _TIMELINE_HINT.search(text)
    if when:
        out["timeline"] = when.group(0)
    return out
