"""Telegram Bot notifier for Matchmaking Handoff Alerts.

Sends structured deal summaries ONLY when a real match is ready for human
review and signing (READY_FOR_REVIEW_AND_SIGNING) — never for routine
discovery, follow-ups, or non-matching leads.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
from dataclasses import dataclass

import httpx

from sellbird.models.matchmaking import BrandProfile, CreatorProfile, DealMatch

logger = logging.getLogger("sellbird.telegram")

TELEGRAM_API_BASE = "https://api.telegram.org"
REQUEST_TIMEOUT = httpx.Timeout(connect=8.0, read=15.0, write=10.0, pool=8.0)


@dataclass
class TelegramResult:
    ok: bool
    message_id: str = ""
    error: str = ""


# Only a live handoff is worth a notification, and each handoff is sent at
# most once. A failed send leaves telegram_notified_at empty, so the operator
# (or the next explicit retry) can still deliver it without creating a second
# alert for a deal Telegram already accepted.
NOTIFIABLE_MATCH_STATUSES = frozenset({"READY_FOR_REVIEW_AND_SIGNING", "paused"})


def can_notify_match(match: DealMatch) -> bool:
    """Whether this deal is eligible for a Telegram handoff send."""
    return (
        match.status in NOTIFIABLE_MATCH_STATUSES
        and not (match.telegram_notified_at or "").strip()
    )


def format_match_alert(
    match: DealMatch,
    brand: BrandProfile | None = None,
    creators: list[CreatorProfile] | None = None,
) -> str:
    """Format a structured HTML message for Telegram Bot ``parse_mode=HTML``."""
    esc = html.escape
    brand_name = esc(match.brand_name or (brand.name if brand else "") or "Unknown Brand")
    brand_domain = esc(match.brand_domain or (brand.domain if brand else "") or "")
    brand_website = esc((brand.website if brand else "") or (f"https://{brand_domain}" if brand_domain else ""))
    brand_email = esc(match.brand_email or (brand.contact_email if brand else "") or "n/a")
    goal = esc((brand.campaign_goal if brand else "") or "YouTube creator sponsorship")
    audience = esc((brand.target_audience if brand else "") or "AI / Productivity SaaS buyers")
    timeline = esc((brand.timeline if brand else "") or "Flexible")

    b_min = match.brand_budget_min_usd or (brand.budget_min_usd if brand else 0)
    b_max = match.brand_budget_max_usd or (brand.budget_max_usd if brand else 0)
    if b_min > 0 and b_max > 0 and b_min != b_max:
        budget_str = f"${b_min:,.0f} - ${b_max:,.0f}"
    elif b_max > 0:
        budget_str = f"up to ${b_max:,.0f}"
    elif b_min > 0:
        budget_str = f"${b_min:,.0f}+"
    else:
        budget_str = "TBD"

    creator_lines: list[str] = []
    if creators:
        for idx, c in enumerate(creators, 1):
            rate = c.effective_rate_usd()
            kind = "integration" if c.integration_rate_usd > 0 else "dedicated"
            creator_lines.append(
                f"{idx}. <b>{esc(c.channel_name or c.handle or c.channel_id)}</b> "
                f"({c.subscribers:,} subs | ~{c.avg_views:,} avg views | fit {c.topic_fit_score}/100)\n"
                f"   Rate: <b>${rate:,.0f}</b> ({kind}) | {esc(c.channel_url)}\n"
                f"   Email: {esc(c.business_email or 'n/a')}"
            )
    else:
        for idx, item in enumerate(match.creators_summary or [], 1):
            name = esc(str(item.get("channel_name") or item.get("handle") or "Creator"))
            rate = float(item.get("rate_usd") or 0)
            subs = int(item.get("subscribers") or 0)
            avg_v = int(item.get("avg_views") or 0)
            url = esc(str(item.get("channel_url") or ""))
            creator_lines.append(
                f"{idx}. <b>{name}</b> ({subs:,} subs | ~{avg_v:,} avg views) — <b>${rate:,.0f}</b>\n"
                f"   {url}"
            )

    creators_block = "\n".join(creator_lines) if creator_lines else "No creator details attached."
    est_profit = max(0.0, float(match.suggested_brand_price_usd) - float(match.total_creator_cost_usd))

    lines = [
        "<b>MATCH READY FOR REVIEW &amp; SIGNING</b>",
        f"Status: <code>{esc(match.status)}</code> | Deal ID: <code>{esc(match.id)}</code>",
        f"Fit Score: <b>{int(match.fit_score)}/100</b>",
        "",
        "<b>Brand</b>",
        f"• Name: <b>{brand_name}</b> ({brand_website or brand_domain})",
        f"• Contact: {brand_email}",
        f"• Goal: {goal}",
        f"• Audience: {audience}",
        f"• Stated Budget: <b>{esc(budget_str)}</b> | Timeline: {timeline}",
        "",
        f"<b>Matched YouTube Creators ({len(creator_lines)})</b>",
        creators_block,
        "",
        "<b>Pricing &amp; Margin</b>",
        f"• Total Creator Cost: <b>${match.total_creator_cost_usd:,.0f}</b>",
        f"• Agency Margin: <b>{match.agency_margin_pct:.0f}%</b> (~${est_profit:,.0f})",
        f"• Suggested Brand Price: <b>${match.suggested_brand_price_usd:,.0f}</b>",
    ]
    if match.match_reason:
        lines.extend(["", f"<i>Why it fits: {esc(match.match_reason[:300])}</i>"])
    lines.extend([
        "",
        "Autonomous negotiation is <b>paused</b> on this deal. Draft the proposal/contract and sign manually.",
    ])
    return "\n".join(lines)[:4000]


class TelegramNotifier:
    """Async Telegram Bot API client."""

    def __init__(self, bot_token: str = "", chat_id: str = ""):
        self.bot_token = (bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "")).strip()
        self.chat_id = (chat_id or os.getenv("TELEGRAM_CHAT_ID", "")).strip()

    @classmethod
    def from_env(cls, env=None) -> "TelegramNotifier":
        if env is not None:
            return cls(
                bot_token=getattr(env, "telegram_bot_token", "") or "",
                chat_id=getattr(env, "telegram_chat_id", "") or "",
            )
        return cls()

    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    async def test_connection(self) -> tuple[bool, str]:
        if not self.bot_token:
            return False, "TELEGRAM_BOT_TOKEN is not set."
        url = f"{TELEGRAM_API_BASE}/bot{self.bot_token}/getMe"
        try:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
                resp = await client.get(url)
            if resp.status_code != 200:
                return False, f"Telegram API returned HTTP {resp.status_code}"
            data = resp.json()
            if not data.get("ok"):
                return False, str(data.get("description") or "Telegram getMe returned ok=false")
            username = (data.get("result") or {}).get("username") or "bot"
            return True, f"Connected as @{username}" + (
                "" if self.chat_id else " (warning: TELEGRAM_CHAT_ID is empty)"
            )
        except Exception as e:
            return False, f"Telegram connection check failed ({type(e).__name__})"

    async def send_message(self, text: str, *, parse_mode: str = "HTML") -> TelegramResult:
        if not self.is_configured():
            return TelegramResult(ok=False, error="TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing")

        url = f"{TELEGRAM_API_BASE}/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": text[:4096],
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }

        last_err = ""
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            for attempt in range(3):
                try:
                    resp = await client.post(url, json=payload)
                except (httpx.TimeoutException, httpx.TransportError) as e:
                    last_err = f"network error ({type(e).__name__})"
                    if attempt < 2:
                        await asyncio.sleep(1.5 * (attempt + 1))
                        continue
                    return TelegramResult(ok=False, error=last_err)

                if resp.status_code in (429, 500, 502, 503, 504):
                    last_err = f"HTTP {resp.status_code}"
                    if attempt < 2:
                        await asyncio.sleep(2.0 * (attempt + 1))
                        continue
                    return TelegramResult(ok=False, error=last_err)

                try:
                    data = resp.json()
                except ValueError:
                    return TelegramResult(ok=False, error=f"non-JSON response ({resp.status_code})")

                if resp.status_code == 200 and data.get("ok"):
                    msg_id = str((data.get("result") or {}).get("message_id") or "")
                    return TelegramResult(ok=True, message_id=msg_id)

                return TelegramResult(
                    ok=False,
                    error=str(data.get("description") or f"HTTP {resp.status_code}"),
                )

        return TelegramResult(ok=False, error=last_err or "Telegram send failed")

    async def send_match_alert(
        self,
        match: DealMatch,
        brand: BrandProfile | None = None,
        creators: list[CreatorProfile] | None = None,
    ) -> TelegramResult:
        text = format_match_alert(match, brand=brand, creators=creators)
        result = await self.send_message(text, parse_mode="HTML")
        if result.ok:
            logger.info("Telegram match alert sent for deal %s (msg=%s)", match.id, result.message_id)
        else:
            logger.warning("Telegram match alert failed for deal %s: %s", match.id, result.error)
        return result
