"""Matchmaking Engine — matches qualified brands with confirmed creators.

Runs after the discovery and outreach pipelines have populated the DB
with brands that have shown interest + confirmed their budget, and
creators that have confirmed their sponsorship rates.

For each qualifying brand:
  1. Scores every rate-confirmed creator on audience fit (niche, subs, views)
  2. Picks the top 1–5 creators whose combined rate stays within budget
  3. Creates a DealMatch with status=READY_FOR_REVIEW_AND_SIGNING
  4. Pauses autonomous outreach on that specific deal
  5. Sends a Telegram alert with the full deal summary

The user then manually drafts the proposal and signs the deal.
No live emails are sent by this module.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from sellbird.models.matchmaking import (
    BrandProfile,
    CreatorProfile,
    DealMatch,
)
from sellbird.state import StateManager

if TYPE_CHECKING:
    from sellbird.config import SellbirdConfig

logger = logging.getLogger("sellbird.agents.matchmaker")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _score_creator_brand_fit(
    creator: CreatorProfile,
    brand: BrandProfile,
) -> int:
    """Score 0–100: how well this creator fits this brand's campaign.

    Considers:
    - Topic/niche keyword overlap between creator tags and brand category
    - Subscriber size (sweet spot: 10K–200K for AI/SaaS micro-influencers)
    - Average views per video (engagement proxy)
    - Creator's own topic fit score
    """
    score = 0

    # 1. Niche keyword overlap (up to 40 pts)
    brand_keywords = {
        kw.lower().strip()
        for kw in (brand.category or "AI Tools & Productivity SaaS").replace(
            "&", " "
        ).replace(",", " ").split()
        if len(kw) > 2
    }
    creator_tags = {t.lower().strip() for t in (creator.niche_tags or [])}
    # Also include words from channel name
    creator_tags.update(
        w.lower() for w in creator.channel_name.split() if len(w) > 3
    )
    overlap = len(brand_keywords & creator_tags)
    score += min(40, overlap * 10)

    # 2. Subscriber sweet spot (up to 30 pts)
    subs = creator.subscribers
    if subs < 2_000:
        sub_pts = 0
    elif subs < 10_000:
        sub_pts = 10
    elif subs < 50_000:
        sub_pts = 25
    elif subs < 200_000:
        sub_pts = 30
    elif subs < 500_000:
        sub_pts = 20
    else:
        sub_pts = 10  # mega-channels usually too expensive
    score += sub_pts

    # 3. Average views engagement (up to 20 pts)
    avg = creator.avg_views
    if avg >= 10_000:
        score += 20
    elif avg >= 5_000:
        score += 15
    elif avg >= 2_000:
        score += 10
    elif avg >= 500:
        score += 5

    # 4. Creator's own topic fit score bonus (up to 10 pts)
    score += min(10, int(creator.topic_fit_score / 10))

    return min(100, score)


def _creators_within_budget(
    creators: list[CreatorProfile],
    budget_max: float,
    agency_margin_pct: float,
    max_creators: int,
) -> list[CreatorProfile]:
    """Select top-N creators whose combined cost (before margin) stays ≤ budget_max."""
    if budget_max <= 0:
        # No budget set → return top-3 regardless
        return creators[:max_creators]

    # Agency pays creators; brand is charged cost / (1 - margin_pct)
    # i.e. if margin is 25%, brand price = cost / 0.75
    # We need: total_creator_cost ≤ budget_max * (1 - margin_pct/100)
    creator_budget = budget_max * (1 - agency_margin_pct / 100)

    selected: list[CreatorProfile] = []
    running_cost = 0.0
    for c in creators:
        rate = c.effective_rate_usd()
        if rate <= 0:
            continue
        if running_cost + rate <= creator_budget:
            selected.append(c)
            running_cost += rate
        if len(selected) >= max_creators:
            break
    return selected


class Matchmaker:
    """Matches qualified brands with rate-confirmed creators and fires Telegram alerts."""

    def __init__(
        self,
        state: StateManager,
        config: "SellbirdConfig",
        env=None,
    ):
        self.state = state
        self.config = config
        self.env = env

    async def run(self, *, dry_run: bool = False) -> dict:
        """Run one matching cycle.

        Returns a summary: {brands_checked, creators_available, matches_created,
        errors, dry_run, preview}. In a dry run nothing is written, paused or
        sent — ``preview`` holds the deals that *would* be created.
        """
        mm = getattr(self.config, "matchmaking", None)
        if mm is None or not getattr(mm, "enabled", False):
            logger.debug("Matchmaking disabled (matchmaking.enabled=false)")
            return {
                "brands_checked": 0, "creators_available": 0,
                "matches_created": 0, "errors": 0,
                "dry_run": dry_run, "preview": [],
            }

        # A 100% margin would divide by zero. Config validates it, but a
        # hand-built config object must not be able to break the matcher.
        agency_margin_pct: float = min(
            max(float(getattr(mm, "agency_margin_pct", 25.0)), 0.0), 99.9
        )
        min_match_score: int = int(getattr(mm, "min_match_score", 65))
        min_creators: int = int(getattr(mm, "min_creators_per_match", 1))
        max_creators: int = int(getattr(mm, "max_creators_per_match", 5))
        auto_pause: bool = bool(getattr(mm, "auto_pause_matched_deal", True))

        summary = {
            "brands_checked": 0,
            "creators_available": 0,
            "matches_created": 0,
            "errors": 0,
            "dry_run": dry_run,
            "preview": [],
        }

        # 1. Load qualified brands and confirmed creators
        brands: list[BrandProfile] = await self.state.get_qualified_brands_for_matching()
        creators: list[CreatorProfile] = await self.state.get_confirmed_creators_for_matching()

        summary["brands_checked"] = len(brands)
        summary["creators_available"] = len(creators)

        if not brands:
            logger.info("Matchmaking: no qualified brands to match.")
            return summary
        if not creators:
            logger.info("Matchmaking: no rate-confirmed creators available.")
            return summary

        logger.info(
            "Matchmaking: checking %d qualified brands against %d confirmed creators",
            len(brands),
            len(creators),
        )

        for brand in brands:
            try:
                matched = await self._match_brand(
                    brand=brand,
                    creators=creators,
                    agency_margin_pct=agency_margin_pct,
                    min_match_score=min_match_score,
                    min_creators=min_creators,
                    max_creators=max_creators,
                    auto_pause=auto_pause,
                    dry_run=dry_run,
                )
                if matched:
                    if dry_run:
                        summary["preview"].append(matched)
                    else:
                        summary["matches_created"] += 1
            except Exception as e:
                logger.error(
                    "Matchmaker error for brand %s (%s): %s",
                    brand.name,
                    brand.id,
                    e,
                    exc_info=True,
                )
                summary["errors"] += 1

        return summary

    async def _match_brand(
        self,
        *,
        brand: BrandProfile,
        creators: list[CreatorProfile],
        agency_margin_pct: float,
        min_match_score: int,
        min_creators: int,
        max_creators: int,
        auto_pause: bool,
        dry_run: bool = False,
    ) -> dict | None:
        """Find creators for one brand. Returns a deal summary, or None to skip."""
        # Skip if brand already has an active match. Discovery-created brands
        # may not have a prospect id, so check the brand id as well.
        existing = await self.state.has_paused_match_for_prospect(brand.prospect_id)
        if not existing:
            existing = await self.state.has_active_match_for_brand(brand.id)
        if existing:
            logger.debug(
                "Brand %s already has an active paused match — skipping", brand.name
            )
            return None

        # Score every creator
        scored: list[tuple[int, CreatorProfile]] = []
        for c in creators:
            score = _score_creator_brand_fit(c, brand)
            if score >= min_match_score:
                scored.append((score, c))
        if not scored:
            logger.debug(
                "Brand %s: no creators reached min_match_score=%d",
                brand.name,
                min_match_score,
            )
            return None

        # Sort by score descending; also put rate-confirmed first
        scored.sort(key=lambda x: x[0], reverse=True)
        top_creators = [c for _, c in scored]

        # Budget-aware selection
        budget_max = brand.budget_max_usd or brand.budget_min_usd or 0.0
        selected = _creators_within_budget(
            top_creators, budget_max, agency_margin_pct, max_creators
        )
        if len(selected) < min_creators:
            logger.debug(
                "Brand %s: only %d creators fit (min=%d) — skipping",
                brand.name, len(selected), min_creators,
            )
            return None

        # Compute pricing
        total_creator_cost = sum(c.effective_rate_usd() for c in selected)
        suggested_brand_price = total_creator_cost / (1 - agency_margin_pct / 100)

        # Overall fit score = average of individual scores
        avg_fit = int(
            sum(_score_creator_brand_fit(c, brand) for c in selected) / len(selected)
        )

        # Reason string
        top_names = ", ".join(c.channel_name for c in selected[:3])
        match_reason = (
            f"Top creators by audience fit: {top_names}. "
            f"Combined rate ${total_creator_cost:,.0f}, "
            f"suggested price ${suggested_brand_price:,.0f} "
            f"({agency_margin_pct:.0f}% agency margin)."
        )

        creators_summary = [
            {
                "creator_id": c.id,
                "channel_name": c.channel_name,
                "channel_url": c.channel_url,
                "handle": c.handle,
                "subscribers": c.subscribers,
                "avg_views": c.avg_views,
                "topic_fit_score": c.topic_fit_score,
                "rate_usd": c.effective_rate_usd(),
                "rate_type": "integration" if c.integration_rate_usd > 0 else "dedicated",
                "business_email": c.business_email,
                "fit_score": _score_creator_brand_fit(c, brand),
            }
            for c in selected
        ]

        deal = DealMatch(
            brand_id=brand.id,
            brand_name=brand.name,
            brand_domain=brand.domain,
            brand_email=brand.contact_email,
            brand_budget_min_usd=brand.budget_min_usd,
            brand_budget_max_usd=brand.budget_max_usd,
            creator_ids=[c.id for c in selected],
            creators_summary=creators_summary,
            total_creator_cost_usd=total_creator_cost,
            agency_margin_pct=agency_margin_pct,
            suggested_brand_price_usd=suggested_brand_price,
            fit_score=avg_fit,
            match_reason=match_reason,
            status="READY_FOR_REVIEW_AND_SIGNING",
        )

        preview = {
            "brand": brand.name,
            "brand_id": brand.id,
            "brand_email": brand.contact_email,
            "creators": [
                {
                    "channel_name": c.channel_name,
                    "rate_usd": c.effective_rate_usd(),
                    "business_email": c.business_email,
                }
                for c in selected
            ],
            "creator_cost_usd": total_creator_cost,
            "agency_margin_pct": agency_margin_pct,
            "suggested_brand_price_usd": suggested_brand_price,
            "fit_score": avg_fit,
            "status": deal.status,
        }

        if dry_run:
            logger.info(
                "[DRY RUN] Would create match: brand=%s × %d creators | fit=%d | "
                "cost=$%s | price=$%s (nothing written, paused or sent)",
                brand.name, len(selected), avg_fit,
                f"{total_creator_cost:,.0f}", f"{suggested_brand_price:,.0f}",
            )
            return preview

        match_id = await self.state.create_match(deal)
        logger.info(
            "Match created: brand=%s × %d creators | fit=%d | "
            "cost=$%s | price=$%s | id=%s",
            brand.name,
            len(selected),
            avg_fit,
            f"{total_creator_cost:,.0f}",
            f"{suggested_brand_price:,.0f}",
            match_id,
        )

        # Auto-pause BOTH sides of this deal. No further autonomous email or
        # negotiation happens until a human reviews and signs the handoff.
        if auto_pause:
            await self.state.update_brand(brand.id, qualification_status="matched")
            for creator in selected:
                await self.state.update_creator(creator.id, outreach_status="matched")
            await self.state.log_action(
                action_type="matchmaking_handoff",
                agent="matchmaker",
                details={
                    "match_id": match_id,
                    "brand": brand.name,
                    "creators": [c.channel_name for c in selected],
                    "status": deal.status,
                },
            )
            logger.info(
                "Autonomous negotiation paused for %s and %d creator(s)",
                brand.name, len(selected),
            )

        # Telegram is the human handoff; failures are logged, never fatal.
        await self._notify_telegram(deal, brand, selected, match_id)

        return {**preview, "match_id": match_id}

    async def _notify_telegram(
        self,
        deal: DealMatch,
        brand: BrandProfile,
        creators: list[CreatorProfile],
        match_id: str,
    ) -> None:
        """Send Telegram alert. Logs failures but never raises (never kills the loop)."""
        try:
            from sellbird.integrations.telegram import TelegramNotifier, can_notify_match

            if not can_notify_match(deal):
                logger.debug(
                    "Match %s is not eligible for a Telegram handoff (status=%s, notified=%s)",
                    match_id, deal.status, bool(deal.telegram_notified_at),
                )
                return

            notifier = TelegramNotifier.from_env(self.env)
            if not notifier.is_configured():
                logger.info(
                    "Telegram not configured (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing). "
                    "Match %s logged in DB only.", match_id
                )
                return

            # Reload deal from DB to get real id populated
            saved_deal = await self.state.get_match(match_id)
            result = await notifier.send_match_alert(
                saved_deal or deal,
                brand=brand,
                creators=creators,
            )
            if result.ok:
                await self.state.update_match(
                    match_id,
                    telegram_notified_at=_utcnow().isoformat(),
                    telegram_message_id=result.message_id or "",
                )
            else:
                logger.warning(
                    "Telegram alert for match %s failed: %s", match_id, result.error
                )
        except Exception as e:
            logger.warning("Telegram notify failed for match %s: %s", match_id, e)
