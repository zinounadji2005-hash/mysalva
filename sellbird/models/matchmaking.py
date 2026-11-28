"""Data models for Dual-Sided Influencer Matchmaking (Brands, Creators, Matches)."""

from __future__ import annotations

from datetime import datetime, timezone

from pydantic import BaseModel, Field, field_validator


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


BRAND_QUALIFICATION_STATUSES = (
    "discovered",
    "contacted",
    "interested",
    "qualified",
    "matched",
    "paused",
    "disqualified",
)

CREATOR_OUTREACH_STATUSES = (
    "discovered",
    "contacted",
    "rate_requested",
    "rate_confirmed",
    "matched",
    "paused",
    "unavailable",
)

MATCH_STATUSES = (
    "READY_FOR_REVIEW_AND_SIGNING",
    "approved",
    "signed",
    "rejected",
    "paused",
)


class BrandProfile(BaseModel):
    """An AI Tools / Productivity SaaS brand discovered for creator sponsorship deals."""

    id: str = ""
    company_id: str = ""
    prospect_id: str = ""
    name: str = ""
    domain: str = ""
    website: str = ""
    pricing_url: str = ""
    team_url: str = ""
    category: str = "AI Tools & Productivity SaaS"
    country: str = ""
    growth_signals: list[str] = Field(default_factory=list)
    contact_email: str = ""
    email_status: str = "guess"
    campaign_goal: str = ""
    target_audience: str = ""
    target_platform: str = "youtube"
    budget_min_usd: float = 0.0
    budget_max_usd: float = 0.0
    timeline: str = ""
    qualification_status: str = "discovered"
    notes: str = ""
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    @field_validator("domain", "contact_email", mode="before")
    @classmethod
    def _lower_strip(cls, v: str) -> str:
        return (v or "").strip().lower()


class CreatorProfile(BaseModel):
    """A YouTube creator in the AI / productivity / tech / workflow niche."""

    id: str = ""
    company_id: str = ""
    prospect_id: str = ""
    channel_id: str = ""
    channel_name: str = ""
    channel_url: str = ""
    handle: str = ""
    country: str = ""
    language: str = "en"
    subscribers: int = 0
    total_views: int = 0
    video_count: int = 0
    avg_views: int = 0
    engagement_rate: float = 0.0
    topic_fit_score: int = 0
    niche_tags: list[str] = Field(default_factory=list)
    business_email: str = ""
    email_status: str = "guess"
    integration_rate_usd: float = 0.0
    dedicated_rate_usd: float = 0.0
    media_kit_url: str = ""
    availability: str = ""
    rate_confirmed: bool = False
    outreach_status: str = "discovered"
    notes: str = ""
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    @field_validator("business_email", mode="before")
    @classmethod
    def _lower_strip_email(cls, v: str) -> str:
        return (v or "").strip().lower()

    def effective_rate_usd(self) -> float:
        """Primary sponsorship rate (integration preferred, else dedicated)."""
        if self.integration_rate_usd > 0:
            return float(self.integration_rate_usd)
        if self.dedicated_rate_usd > 0:
            return float(self.dedicated_rate_usd)
        return 0.0


class DealMatch(BaseModel):
    """A matched deal between a qualified brand and 1-5 YouTube creators."""

    id: str = ""
    brand_id: str = ""
    brand_name: str = ""
    brand_domain: str = ""
    brand_email: str = ""
    brand_budget_min_usd: float = 0.0
    brand_budget_max_usd: float = 0.0
    creator_ids: list[str] = Field(default_factory=list)
    creators_summary: list[dict] = Field(default_factory=list)
    total_creator_cost_usd: float = 0.0
    agency_margin_pct: float = 25.0
    suggested_brand_price_usd: float = 0.0
    fit_score: int = 0
    match_reason: str = ""
    status: str = "READY_FOR_REVIEW_AND_SIGNING"
    telegram_notified_at: str = ""
    telegram_message_id: str = ""
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)
