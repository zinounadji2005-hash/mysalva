"""YouTube Creator Discovery & Enrichment.

Discovers AI / productivity / tech / workflow YouTube channels in the
US / UK / Canada English-speaking space (2K–500K subscribers), extracts
business email from channel About pages or web search, and persists each
creator as a Company + Prospect (side='creator') + CreatorProfile in the
Sellbird state so the outreach pipeline can follow up.

No manual list entry required: search queries run against the YouTube
Data API v3 (YOUTUBE_API_KEY) with a free-search fallback via TinyFish /
Serper / DuckDuckGo scraping when the key is absent.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote_plus, urljoin, urlparse

from bs4 import BeautifulSoup

from sellbird.config import EnvConfig, SellbirdConfig, live_do_not_contact
from sellbird.gate import do_not_contact_match
from sellbird.models.company import Company
from sellbird.models.matchmaking import CreatorProfile
from sellbird.models.prospect import COMPANY_INBOX_SOURCE, Prospect
from sellbird.public_http import public_http_client
from sellbird.state import StateManager

logger = logging.getLogger("sellbird.discovery.creators")

HTTP_TIMEOUT = 15.0
MAX_CREATORS_PER_CYCLE = 8
MIN_SUBSCRIBERS = 2_000
MAX_SUBSCRIBERS = 500_000

# YouTube Data API v3 endpoints
YT_SEARCH_URL = "https://www.googleapis.com/youtube/v3/search"
YT_CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"
YT_ABOUT_URL = "https://www.youtube.com/channel/{channel_id}/about"

_CREATOR_SEARCH_QUERIES = (
    "AI tools productivity YouTube channel",
    "best AI tools review YouTube creator",
    "ChatGPT workflow automation creator",
    "productivity SaaS software review channel",
    "no-code automation AI YouTube",
    "AI productivity tips YouTube channel",
    "LLM tools workflow YouTube creator",
    "AI software review tech YouTube",
    "automation tools productivity YouTuber",
    "best AI apps review channel English",
)

_TOPIC_KEYWORDS = (
    "ai", "artificial intelligence", "chatgpt", "llm", "gpt", "claude",
    "copilot", "automation", "productivity", "workflow", "saas", "no-code",
    "nocode", "tool", "tools", "review", "app", "software", "tech",
    "workspace", "notion", "zapier", "make", "n8n",
)

_BUSINESS_EMAIL_RE = re.compile(
    r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,10}",
)

_FREE_EMAIL_DOMAINS = frozenset({
    "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com",
    "icloud.com", "proton.me", "protonmail.com", "me.com",
})

_USER_AGENTS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _new_id() -> str:
    return str(uuid.uuid4())


def _is_business_email(email: str) -> bool:
    domain = email.split("@")[-1].lower() if "@" in email else ""
    return bool(domain) and domain not in _FREE_EMAIL_DOMAINS


def _topic_fit_score(text: str, tags: list[str]) -> int:
    """Score 0-100 based on keyword density in description + tags."""
    combined = (text + " " + " ".join(tags)).lower()
    hits = sum(1 for kw in _TOPIC_KEYWORDS if kw in combined)
    return min(100, int(hits * 10))


def _extract_emails_from_html(html: str) -> list[str]:
    emails = _BUSINESS_EMAIL_RE.findall(html)
    seen: list[str] = []
    for e in emails:
        e = e.lower().strip(".,;:")
        if e not in seen:
            seen.append(e)
    return seen


def _pick_best_email(emails: list[str]) -> str:
    """Prefer business emails; among those prefer known business-y prefixes."""
    biz = [e for e in emails if _is_business_email(e)]
    if not biz:
        return ""
    priority = ("business", "collab", "partner", "sponsor", "media", "brand",
                 "contact", "hello", "info", "team", "press", "pr")
    for prefix in priority:
        for e in biz:
            if e.split("@")[0].startswith(prefix):
                return e
    return biz[0]


class CreatorDiscoverer:
    """Autonomously discovers YouTube creators in the AI / productivity niche."""

    def __init__(
        self,
        state: StateManager,
        config: SellbirdConfig,
        env: EnvConfig,
        brain=None,
    ):
        self.state = state
        self.config = config
        self.env = env
        self.brain = brain
        self._youtube_api_key = (
            getattr(env, "youtube_api_key", "") or ""
        ).strip()
        self._serper_api_key = (
            getattr(env, "serper_api_key", "") or ""
        ).strip()
        self._tinyfish_api_key = (
            getattr(env, "tinyfish_api_key", "") or ""
        ).strip()

    def _safe_dnc(self) -> list[str]:
        try:
            return live_do_not_contact(self.config)
        except Exception:
            return []

    def _matchmaking_config(self):
        return getattr(self.config, "matchmaking", None)

    def _min_subscribers(self) -> int:
        return int(getattr(self._matchmaking_config(), "min_creator_subscribers", 0) or MIN_SUBSCRIBERS)

    def _max_subscribers(self) -> int:
        return int(getattr(self._matchmaking_config(), "max_creator_subscribers", 0) or MAX_SUBSCRIBERS)

    def _min_avg_views(self) -> int:
        return int(getattr(self._matchmaking_config(), "min_creator_avg_views", 0) or 0)

    def _target_countries(self) -> set[str]:
        """Normalised country codes; UK and GB are treated as the same market."""
        raw = list(getattr(self._matchmaking_config(), "target_countries", []) or [])
        codes = {str(c).strip().upper() for c in raw if str(c).strip()}
        if not codes:
            codes = {"US", "GB", "CA", "AU", "NZ"}
        if "UK" in codes:
            codes.add("GB")
        if "GB" in codes:
            codes.add("UK")
        return codes

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    async def run(
        self,
        *,
        limit: int = MAX_CREATORS_PER_CYCLE,
        dry_run: bool = False,
    ) -> dict:
        """Discover and persist up to `limit` new YouTube creators.

        Returns a summary dict: {found, skipped, persisted, errors}.
        """
        limit = min(limit, MAX_CREATORS_PER_CYCLE)
        summary = {
            "found": 0,
            "discovered": 0,
            "skipped": 0,
            "persisted": 0,
            "saved": 0,
            "would_persist": 0,
            "errors": 0,
            "dry_run": dry_run,
            "creators": [],
        }
        dnc_entries = self._safe_dnc()

        mm_config = self._matchmaking_config()
        queries = (
            list(getattr(mm_config, "creator_discovery_queries", []) or [])
            or list(_CREATOR_SEARCH_QUERIES)
        )

        channels_seen: list[dict] = []
        for query in queries:
            if len(channels_seen) >= limit * 2:
                break
            try:
                found = await self._search_creators(query, limit=limit)
                channels_seen.extend(found)
            except Exception as e:
                logger.warning("Creator search query %r failed: %s", query, e)
                summary["errors"] += 1

        # Deduplicate by channel_id
        seen_ids: set[str] = set()
        unique_channels: list[dict] = []
        for ch in channels_seen:
            cid = ch.get("channel_id", "")
            if cid and cid not in seen_ids:
                seen_ids.add(cid)
                unique_channels.append(ch)
        summary["found"] = len(unique_channels)

        for ch in unique_channels[:limit]:
            try:
                # Reads are safe in a dry run, but avoid reporting a creator
                # we would actually skip as an already-known duplicate.
                if await self.state.get_creator_by_channel(ch.get("channel_id", "")):
                    summary["skipped"] += 1
                    continue
                enriched = await self._enrich_creator(ch)
                if enriched is None:
                    summary["skipped"] += 1
                    continue

                email = enriched.get("business_email") or ""
                if email and do_not_contact_match(email, dnc_entries):
                    logger.debug("Skipping DNC creator email for %s", enriched.get("channel_id"))
                    summary["skipped"] += 1
                    continue
                if email and not dry_run and await self.state.is_suppressed(email):
                    summary["skipped"] += 1
                    continue

                summary["discovered"] += 1
                summary["creators"].append({
                    "name": enriched.get("channel_name"),
                    "channel_id": enriched.get("channel_id"),
                    "channel_url": enriched.get("channel_url"),
                    "subscribers": enriched.get("subscribers", 0),
                    "avg_views": enriched.get("avg_views", 0),
                    "business_email": email,
                    "email_status": enriched.get("email_status") or "guess",
                })
                if dry_run:
                    logger.info(
                        "[DRY RUN] Would persist creator: %s (%s subs)",
                        enriched.get("channel_name"),
                        enriched.get("subscribers", 0),
                    )
                    summary["would_persist"] += 1
                    continue
                await self._persist_creator(enriched)
                summary["persisted"] += 1
                summary["saved"] += 1
            except Exception as e:
                logger.warning(
                    "Failed to enrich/persist channel %s: %s",
                    ch.get("channel_id", "?"),
                    e,
                    exc_info=True,
                )
                summary["errors"] += 1

        logger.info(
            "Creator discovery complete: found=%d persisted=%d skipped=%d errors=%d",
            summary["found"], summary["persisted"],
            summary["skipped"], summary["errors"],
        )
        return summary

    # ------------------------------------------------------------------
    # Search layer
    # ------------------------------------------------------------------

    async def _search_creators(
        self, query: str, *, limit: int = 10
    ) -> list[dict]:
        """Search for creator channels. Tries YouTube API first, then web."""
        if self._youtube_api_key:
            try:
                return await self._yt_api_search(query, limit=limit)
            except Exception as e:
                logger.warning("YouTube API search failed (%s); trying web fallback", e)

        return await self._web_search_creators(query, limit=limit)

    async def _yt_api_search(
        self, query: str, *, limit: int = 10
    ) -> list[dict]:
        """Call YouTube Data API v3 search endpoint."""
        params = {
            "part": "snippet",
            "type": "channel",
            "q": query,
            "maxResults": min(limit, 50),
            "relevanceLanguage": "en",
            "key": self._youtube_api_key,
        }
        async with public_http_client(timeout=HTTP_TIMEOUT) as client:
            resp = await client.get(YT_SEARCH_URL, params=params)
            if resp.status_code == 403:
                logger.warning("YouTube API quota exhausted (HTTP 403)")
                return []
            if resp.status_code != 200:
                logger.warning("YouTube API search HTTP %s", resp.status_code)
                return []
            data = resp.json()

        channels: list[dict] = []
        for item in data.get("items") or []:
            snippet = item.get("snippet") or {}
            channel_id = (item.get("id") or {}).get("channelId") or ""
            if not channel_id:
                continue
            channels.append({
                "channel_id": channel_id,
                "channel_name": snippet.get("title") or "",
                "description": snippet.get("description") or "",
                "published_at": snippet.get("publishedAt") or "",
            })
        return channels

    async def _web_search_creators(
        self, query: str, *, limit: int = 10
    ) -> list[dict]:
        """Extract YouTube channel URLs from web search results."""
        channels: list[dict] = []
        try:
            results = await self._do_web_search(
                f"{query} site:youtube.com/channel OR site:youtube.com/@",
                num=limit,
            )
        except Exception as e:
            logger.debug("Web search for creators failed: %s", e)
            return channels

        channel_re = re.compile(
            r"youtube\.com/(?:channel/|@)([\w\-]+)", re.I
        )
        seen: set[str] = set()
        for item in results:
            url = item.get("link") or item.get("url") or ""
            m = channel_re.search(url)
            if not m:
                continue
            handle_or_id = m.group(1)
            if handle_or_id in seen:
                continue
            seen.add(handle_or_id)
            # Treat handle-style as channel_id placeholder; enrich will resolve
            channels.append({
                "channel_id": handle_or_id if handle_or_id.startswith("UC") else "",
                "handle": handle_or_id if not handle_or_id.startswith("UC") else "",
                "channel_name": item.get("title") or "",
                "description": item.get("snippet") or "",
                "channel_url": url,
            })
        return channels

    async def _do_web_search(self, query: str, num: int = 10) -> list[dict]:
        """Run a web search via TinyFish → Serper → DuckDuckGo fallback."""
        if self._tinyfish_api_key:
            return await self._tinyfish_search(query, num=num)
        if self._serper_api_key:
            return await self._serper_search(query, num=num)
        return await self._ddg_search(query, num=num)

    async def _tinyfish_search(self, query: str, num: int = 10) -> list[dict]:
        """Use the canonical TinyFish Search API endpoint (same as Scout)."""
        headers = {
            "X-API-Key": self._tinyfish_api_key,
            "Accept": "application/json",
        }
        async with public_http_client(timeout=HTTP_TIMEOUT) as client:
            resp = await client.get(
                "https://api.search.tinyfish.ai",
                params={"query": query},
                headers=headers,
            )
        if resp.status_code != 200:
            return []
        data = resp.json()
        return data.get("results") or data.get("organic") or []

    async def _serper_search(self, query: str, num: int = 10) -> list[dict]:
        headers = {
            "X-API-KEY": self._serper_api_key,
            "Content-Type": "application/json",
        }
        payload = {"q": query, "num": num}
        async with public_http_client(timeout=HTTP_TIMEOUT) as client:
            resp = await client.post(
                "https://google.serper.dev/search",
                json=payload,
                headers=headers,
            )
        if resp.status_code != 200:
            return []
        data = resp.json()
        return data.get("organic") or []

    async def _ddg_search(self, query: str, num: int = 10) -> list[dict]:
        """DuckDuckGo HTML scrape (no API key needed but heavily rate-limited)."""
        url = "https://html.duckduckgo.com/html/"
        params = {"q": query}
        async with public_http_client(timeout=HTTP_TIMEOUT) as client:
            resp = await client.post(url, data=params)
        if resp.status_code != 200:
            return []
        soup = BeautifulSoup(resp.text, "html.parser")
        results: list[dict] = []
        for a in soup.select(".result__a")[:num]:
            href = a.get("href") or ""
            title = a.get_text(strip=True)
            results.append({"link": href, "title": title, "snippet": ""})
        return results

    # ------------------------------------------------------------------
    # Enrichment layer
    # ------------------------------------------------------------------

    async def _enrich_creator(self, channel: dict) -> dict | None:
        """Fetch full channel stats + business email. Returns None to skip."""
        channel_id = channel.get("channel_id") or ""
        handle = channel.get("handle") or ""

        # Resolve channel_id from handle via web if needed
        if not channel_id and handle:
            channel_id = await self._resolve_handle_to_channel_id(handle)
        if not channel_id:
            return None

        # Fetch channel statistics from YouTube Data API
        stats: dict = {}
        if self._youtube_api_key:
            stats = await self._yt_channel_stats(channel_id)
        else:
            # Fallback: parse /about page for basic info
            stats = await self._scrape_about_page(channel_id)

        min_subs = self._min_subscribers()
        max_subs = self._max_subscribers()
        subscribers = int(stats.get("subscriberCount") or 0)
        if subscribers < min_subs or subscribers > max_subs:
            logger.debug(
                "Skipping %s: %d subs (outside %d-%d range)",
                channel_id, subscribers, min_subs, max_subs,
            )
            return None

        description = stats.get("description") or channel.get("description") or ""
        country = stats.get("country") or ""
        # Only keep configured English-speaking markets (unset is allowed).
        if country and country.upper() not in self._target_countries():
            logger.debug("Skipping %s: country=%s", channel_id, country)
            return None

        total_views = int(stats.get("viewCount") or 0)
        video_count = int(stats.get("videoCount") or 1)
        avg_views = int(total_views / max(video_count, 1))
        min_avg = self._min_avg_views()
        if min_avg and avg_views < min_avg:
            logger.debug(
                "Skipping %s: avg views %d below configured minimum %d",
                channel_id, avg_views, min_avg,
            )
            return None

        niche_tags = [
            kw for kw in _TOPIC_KEYWORDS
            if kw in description.lower()
        ]
        fit_score = _topic_fit_score(description, niche_tags)
        if fit_score < 20:
            logger.debug(
                "Skipping %s: low topic fit score %d", channel_id, fit_score
            )
            return None

        channel_url = (
            channel.get("channel_url")
            or f"https://www.youtube.com/channel/{channel_id}"
        )
        custom_url = stats.get("customUrl") or ""
        if custom_url:
            channel_url = f"https://www.youtube.com/{custom_url}"

        channel_name = (
            stats.get("title")
            or channel.get("channel_name")
            or channel_id
        )

        # Try to get business email
        business_email = await self._get_business_email(channel_id, description)

        return {
            "channel_id": channel_id,
            "channel_name": channel_name,
            "channel_url": channel_url,
            "handle": custom_url or handle or "",
            "country": country,
            "subscribers": subscribers,
            "total_views": total_views,
            "video_count": video_count,
            "avg_views": avg_views,
            "topic_fit_score": fit_score,
            "niche_tags": niche_tags[:10],
            "description": description,
            "business_email": business_email,
            "email_status": "published" if business_email else "guess",
        }

    async def _yt_channel_stats(self, channel_id: str) -> dict:
        """Fetch channel statistics via YouTube Data API v3."""
        params = {
            "part": "statistics,snippet,brandingSettings",
            "id": channel_id,
            "key": self._youtube_api_key,
        }
        async with public_http_client(timeout=HTTP_TIMEOUT) as client:
            resp = await client.get(YT_CHANNELS_URL, params=params)
        if resp.status_code != 200:
            return {}
        data = resp.json()
        items = data.get("items") or []
        if not items:
            return {}
        item = items[0]
        snippet = item.get("snippet") or {}
        stats = item.get("statistics") or {}
        branding = (item.get("brandingSettings") or {}).get("channel") or {}
        return {
            "title": snippet.get("title") or "",
            "description": snippet.get("description") or "",
            "country": snippet.get("country") or "",
            "customUrl": snippet.get("customUrl") or "",
            "publishedAt": snippet.get("publishedAt") or "",
            "subscriberCount": stats.get("subscriberCount") or 0,
            "viewCount": stats.get("viewCount") or 0,
            "videoCount": stats.get("videoCount") or 0,
            "keywords": branding.get("keywords") or "",
        }

    async def _scrape_about_page(self, channel_id: str) -> dict:
        """Scrape the YouTube /about page for stats when no Data API key exists."""
        url = YT_ABOUT_URL.format(channel_id=channel_id)
        try:
            async with public_http_client(timeout=HTTP_TIMEOUT) as client:
                resp = await client.get(
                    url,
                    follow_redirects=True,
                    headers={"User-Agent": _USER_AGENTS[0], "Accept-Language": "en-US,en;q=0.9"},
                )
            if resp.status_code != 200:
                return {}
            html = resp.text or ""

            title_m = re.search(r"<title>([^<]+)</title>", html, re.I)
            country_m = re.search(r'"country(?:Code)?"\s*:\s*"([A-Za-z]{2})"', html)
            custom_m = re.search(r'"customUrl"\s*:\s*"@?([^"\\]+)"', html)

            return {
                "title": (title_m.group(1).replace(" - YouTube", "").strip() if title_m else ""),
                "description": _extract_yt_description(html),
                "subscriberCount": _parse_count(_extract_yt_label(html, "subscriberCountText")),
                "viewCount": _parse_count(_extract_yt_label(html, "viewCountText")),
                "videoCount": _parse_count(_extract_yt_label(html, "videoCountText")) or 1,
                "country": country_m.group(1).upper() if country_m else "",
                "customUrl": custom_m.group(1) if custom_m else "",
            }
        except Exception as e:
            logger.debug("About page scrape for %s failed: %s", channel_id, e)
            return {}

    async def _resolve_handle_to_channel_id(self, handle: str) -> str:
        """Try to resolve a @handle to a channel_id via YouTube API or scraping."""
        if self._youtube_api_key:
            params = {
                "part": "id",
                "forHandle": handle.lstrip("@"),
                "key": self._youtube_api_key,
            }
            try:
                async with public_http_client(timeout=HTTP_TIMEOUT) as client:
                    resp = await client.get(YT_CHANNELS_URL, params=params)
                if resp.status_code == 200:
                    data = resp.json()
                    items = data.get("items") or []
                    if items:
                        return items[0].get("id") or ""
            except Exception:
                pass

        # Fallback: scrape the /@handle page
        url = f"https://www.youtube.com/@{handle.lstrip('@')}"
        try:
            async with public_http_client(timeout=HTTP_TIMEOUT) as client:
                resp = await client.get(url, follow_redirects=True)
            final_url = str(resp.url)
            m = re.search(r"/channel/(UC[\w\-]{22})", final_url)
            if m:
                return m.group(1)
            # Also try in page source
            m = re.search(r'"channelId":"(UC[\w\-]{22})"', resp.text)
            if m:
                return m.group(1)
        except Exception:
            pass
        return ""

    async def _get_business_email(
        self, channel_id: str, description: str
    ) -> str:
        """Extract business email: description → About page → web search."""
        # 1. Check channel description first
        emails = _extract_emails_from_html(description)
        biz = _pick_best_email(emails)
        if biz:
            return biz

        # 2. Scrape About page for contact email
        about_url = f"https://www.youtube.com/channel/{channel_id}/about"
        try:
            async with public_http_client(timeout=HTTP_TIMEOUT) as client:
                resp = await client.get(about_url, follow_redirects=True)
            if resp.status_code == 200:
                # YouTube embeds email behind a "View email address" JS click
                # but sometimes it appears plaintext in the initial HTML
                emails = _extract_emails_from_html(resp.text)
                biz = _pick_best_email(emails)
                if biz:
                    return biz
        except Exception:
            pass

        # 3. Web search fallback: "channel_id business email contact"
        try:
            results = await self._do_web_search(
                f'youtube channel "{channel_id}" business email contact',
                num=5,
            )
            for r in results:
                snippet = (r.get("snippet") or "") + (r.get("title") or "")
                emails = _extract_emails_from_html(snippet)
                biz = _pick_best_email(emails)
                if biz:
                    return biz
        except Exception:
            pass

        return ""

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    async def _persist_creator(self, enriched: dict) -> None:
        """Save a discovered creator as Company + Prospect (side='creator') + CreatorProfile."""
        channel_id = enriched["channel_id"]
        channel_name = enriched.get("channel_name") or channel_id
        channel_url = enriched.get("channel_url") or f"https://www.youtube.com/channel/{channel_id}"
        business_email = enriched.get("business_email") or ""

        if business_email:
            if do_not_contact_match(business_email, self._safe_dnc()):
                logger.debug("Skipping persist: DNC creator email %s", business_email)
                return
            if await self.state.is_suppressed(business_email):
                logger.debug("Skipping persist: suppressed creator email %s", business_email)
                return

        # Check if already persisted (by channel URL as domain-equivalent)
        existing = await self.state.get_creator_by_channel(channel_id)
        if existing:
            logger.debug("Creator %s already in DB (id=%s)", channel_id, existing.id)
            return

        # 1. Upsert Company (use channel URL as "website", channel name as company)
        fake_domain = f"{channel_id}.youtube-creator.local"
        company = Company(
            name=channel_name,
            domain=fake_domain,
            website=channel_url,
            source="creator_discovery",
            side="creator",
        )
        company_id = await self.state.add_company(company)

        # 2. Upsert Prospect (business email or empty)
        email_status = enriched.get("email_status") or "guess"
        # We need a name for the prospect — use channel name
        first, *rest = channel_name.split(maxsplit=1)
        last = rest[0] if rest else ""
        prospect = Prospect(
            first_name=first,
            last_name=last,
            email=business_email,
            company_id=company_id,
            company_name=channel_name,
            company_domain=fake_domain,
            email_status=email_status,
            source=COMPANY_INBOX_SOURCE,
            side="creator",
        )
        prospect_id = await self.state.add_prospect(prospect)

        # 3. Upsert CreatorProfile
        creator = CreatorProfile(
            company_id=company_id,
            prospect_id=prospect_id,
            channel_id=channel_id,
            channel_name=channel_name,
            channel_url=channel_url,
            handle=enriched.get("handle") or "",
            country=enriched.get("country") or "",
            subscribers=enriched.get("subscribers") or 0,
            total_views=enriched.get("total_views") or 0,
            video_count=enriched.get("video_count") or 0,
            avg_views=enriched.get("avg_views") or 0,
            topic_fit_score=enriched.get("topic_fit_score") or 0,
            niche_tags=enriched.get("niche_tags") or [],
            business_email=business_email,
            email_status=email_status,
            outreach_status="discovered",
        )
        await self.state.upsert_creator(creator)
        logger.info(
            "Persisted creator: %s (%d subs, fit=%d, email=%s)",
            channel_name,
            enriched.get("subscribers", 0),
            enriched.get("topic_fit_score", 0),
            business_email or "none",
        )


def _extract_yt_label(html: str, key: str) -> str:
    """Pull a text value out of YouTube's initial-data JSON blobs."""
    patterns = (
        rf'"{key}"\s*:\s*\{{[\s\S]{{0,300}}?"accessibilityData"\s*:\s*\{{"label"\s*:\s*"([^"]+)"',
        rf'"{key}"\s*:\s*\{{[\s\S]{{0,300}}?"simpleText"\s*:\s*"([^"]+)"',
        rf'"{key}"\s*:\s*\{{[\s\S]{{0,300}}?"runs"\s*:\s*\[\s*\{{"text"\s*:\s*"([^"]+)"',
        rf'"{key}"\s*:\s*"([^"]+)"',
    )
    for pattern in patterns:
        m = re.search(pattern, html or "")
        if m:
            return m.group(1).replace("\\n", "\n").replace('\\"', '"')
    return ""


def _extract_yt_description(html: str) -> str:
    patterns = (
        r'"description"\s*:\s*\{"simpleText"\s*:\s*"([^"]+)"',
        r'"attributedDescription"\s*:\s*\{"content"\s*:\s*"([^"]+)"',
        r'"description"\s*:\s*"([^"]+)"',
    )
    for pattern in patterns:
        m = re.search(pattern, html or "")
        if m:
            return m.group(1).replace("\\n", "\n").replace('\\"', '"')
    return ""


def _parse_count(raw: str) -> int:
    """Parse '1.2M subscribers', '12.5K views' or '1,234 videos' into an int."""
    text = (raw or "").strip().upper().replace(",", "")
    m = re.search(r"(\d+(?:\.\d+)?)\s*([KMB]?)", text)
    if not m:
        return 0
    val = float(m.group(1))
    suffix = m.group(2)
    if suffix == "K":
        val *= 1_000
    elif suffix == "M":
        val *= 1_000_000
    elif suffix == "B":
        val *= 1_000_000_000
    return int(val)


def _parse_sub_count(raw: str) -> int:
    """Backwards-compatible alias for subscriber-count parsing."""
    return _parse_count(raw)
