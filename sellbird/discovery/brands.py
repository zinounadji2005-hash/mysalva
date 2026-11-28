"""Autonomous AI Tools & Productivity SaaS Brand Discovery & Enrichment.

Discovers English-speaking AI Tools & Productivity SaaS brands (US/UK/CA)
without manual list entry, extracts website, pricing/team pages, active
marketing/growth signals, decision-maker / partnerships contact emails, and
honest verification status.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from urllib.parse import quote_plus, urljoin, urlparse

from bs4 import BeautifulSoup

from sellbird.collectors.discover import business_name, is_junk, normalize_domain
from sellbird.collectors.people import emails_on_page, find_people
from sellbird.collectors.profile import looks_like_challenge
from sellbird.config import EnvConfig, SellbirdConfig, live_do_not_contact
from sellbird.gate import do_not_contact_domain_match, do_not_contact_match
from sellbird.integrations.email_finder import find_email, verify_published_address
from sellbird.integrations.tech_detect import detect_tech
from sellbird.models.company import Company
from sellbird.models.matchmaking import BrandProfile
from sellbird.models.prospect import COMPANY_INBOX_SOURCE, Prospect
from sellbird.public_http import public_http_client
from sellbird.state import StateManager

logger = logging.getLogger("sellbird.discovery.brands")

HTTP_TIMEOUT = 12.0
MAX_BRANDS_PER_CYCLE = 8
MAX_SUBPAGES_PER_SITE = 4

_BRAND_FIT_KEYWORDS = (
    "ai", "artificial intelligence", "llm", "gpt", "claude", "copilot",
    "assistant", "automation", "workflow", "productivity", "workspace",
    "saas", "no-code", "nocode", "meeting notes", "knowledge base",
    "task management", "project management", "chrome extension", "api",
)

_GROWTH_SIGNAL_PATTERNS = (
    ("hiring_marketing", re.compile(r"\b(hiring|careers|open roles?).{0,40}(growth|marketing|content|creator|influencer|partner)", re.I)),
    ("creator_or_affiliate_program", re.compile(r"\b(affiliate|creator program|partner program|ambassador|influencer)\b", re.I)),
    ("active_saas_pricing", re.compile(r"(\$\s?\d+\s*/\s*(?:mo|month|user|seat)|free trial|pricing|enterprise)", re.I)),
    ("active_blog_changelog", re.compile(r"\b(changelog|what's new|release notes|blog)\b", re.I)),
)

_MARKETING_INBOX_PRIORITY = (
    "partnerships", "partner", "creators", "marketing", "growth",
    "founders", "founder", "hello", "team", "contact", "info",
)

_TITLE_PRIORITY_KEYWORDS = (
    "head of growth", "vp marketing", "cmo", "marketing", "growth",
    "partnerships", "founder", "co-founder", "ceo",
)

_USER_AGENTS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
)


class BrandDiscoverer:
    """Autonomously finds and enriches AI Tools & Productivity SaaS brands."""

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

    async def run(self, *, limit: int = MAX_BRANDS_PER_CYCLE, dry_run: bool = False) -> dict:
        """Run one autonomous brand discovery & enrichment pass."""
        logger.info("BrandDiscoverer: Starting autonomous AI/SaaS brand discovery...")
        candidates = await self._gather_candidates(
            limit=max(limit * 3, 15), dry_run=dry_run
        )
        dnc_entries = self._safe_dnc()

        discovered: list[dict] = []
        skipped = 0
        saved = 0

        for cand in candidates:
            if len(discovered) >= limit:
                break
            domain = normalize_domain(cand.get("url") or cand.get("domain") or "")
            if not domain or is_junk(domain, cand.get("name", "")):
                skipped += 1
                continue
            if do_not_contact_domain_match(domain, dnc_entries):
                logger.debug("BrandDiscoverer: Skipping DNC domain %s", domain)
                skipped += 1
                continue
            if not dry_run:
                if await self.state.is_suppressed_domain(domain):
                    skipped += 1
                    continue
                if await self.state.get_brand_by_domain(domain):
                    skipped += 1
                    continue

            enriched = await self._enrich_brand(domain, cand, dry_run=dry_run)
            if not enriched:
                skipped += 1
                continue

            if not dry_run:
                await self._persist_brand(enriched, dnc_entries)
                saved += 1

            discovered.append({
                "name": enriched["brand"].name,
                "domain": domain,
                "website": enriched["brand"].website,
                "contact_email": enriched["brand"].contact_email,
                "email_status": enriched["brand"].email_status,
                "signals": enriched["brand"].growth_signals,
            })

        if not dry_run:
            await self.state.log_action(
                action_type="discover_brands",
                agent="brand_discoverer",
                details={"found": saved, "skipped": skipped},
            )

        logger.info(
            "BrandDiscoverer: Completed (%d discovered, %d saved, %d skipped).",
            len(discovered),
            saved,
            skipped,
        )
        return {
            "discovered": len(discovered),
            "saved": saved,
            "skipped": skipped,
            "dry_run": dry_run,
            "brands": discovered,
        }

    def _safe_dnc(self) -> list[str]:
        try:
            return live_do_not_contact(self.config)
        except Exception:
            return []

    def _matchmaking_config(self):
        return getattr(self.config, "matchmaking", None)

    def _niche(self) -> str:
        value = str(getattr(self._matchmaking_config(), "niche", "") or "").strip()
        return value or "AI Tools & Productivity SaaS"

    def _country_label(self) -> str:
        countries = list(getattr(self._matchmaking_config(), "target_countries", []) or [])
        return "/".join(countries) or "US/GB/CA"

    def _primary_country(self) -> str:
        countries = list(getattr(self._matchmaking_config(), "target_countries", []) or [])
        return (countries[0] if countries else "US").upper()

    async def _next_query(self, dry_run: bool = False) -> str:
        queries = list(
            getattr(getattr(self.config, "matchmaking", None), "brand_discovery_queries", None)
            or [
                '"AI tool" SaaS pricing workflow productivity',
                '"AI assistant" SaaS pricing team',
            ]
        )
        idx_raw = await self.state.get_setting("brand_discovery_query_idx")
        try:
            idx = int(idx_raw) if idx_raw else 0
        except ValueError:
            idx = 0
        query = queries[idx % len(queries)]
        # A dry run must not change state: the "no data persisted" promise
        # includes this query-rotation counter.
        if not dry_run:
            await self.state.set_setting(
                "brand_discovery_query_idx", str((idx + 1) % len(queries))
            )
        return query

    async def _gather_candidates(
        self, *, limit: int = 24, dry_run: bool = False
    ) -> list[dict]:
        """Gather candidate SaaS URLs from HN Show HN (free) + web search."""
        candidates: list[dict] = []
        seen_domains: set[str] = set()

        def _add(url: str, name: str = "", source: str = "", snippet: str = ""):
            dom = normalize_domain(url)
            if not dom or dom in seen_domains or is_junk(dom, name):
                return
            seen_domains.add(dom)
            candidates.append({
                "url": url if url.startswith("http") else f"https://{dom}",
                "domain": dom,
                "name": name,
                "source": source,
                "snippet": snippet,
            })

        # 1. Free Show HN Algolia search for AI & productivity tools
        for item in await self._fetch_hn_ai_tools(limit=15):
            _add(item["url"], item.get("name", ""), "hackernews_show_hn", item.get("snippet", ""))

        # 2. Web search (Serper / TinyFish / DuckDuckGo fallback)
        if len(candidates) < limit:
            query = await self._next_query(dry_run=dry_run)
            for url, snippet in await self._web_search(query):
                _add(url, "", "web_search", snippet)
                if len(candidates) >= limit:
                    break

        return candidates[:limit]

    async def _fetch_hn_ai_tools(self, *, limit: int = 15) -> list[dict]:
        """Fetch recent Show HN AI/productivity SaaS launches (free, no key)."""
        try:
            async with public_http_client(timeout=HTTP_TIMEOUT) as client:
                resp = await client.get(
                    "https://hn.algolia.com/api/v1/search_by_date",
                    params={
                        "tags": "show_hn",
                        "query": "AI productivity OR workflow OR SaaS OR assistant",
                        "hitsPerPage": limit,
                    },
                )
                if resp.status_code != 200:
                    return []
                hits = (resp.json() or {}).get("hits") or []
        except Exception as e:
            logger.debug("BrandDiscoverer: HN fetch failed: %s", e)
            return []

        out = []
        for hit in hits:
            url = (hit.get("url") or "").strip()
            title = (hit.get("title") or "").strip()
            if not url or not url.startswith(("http://", "https://")):
                continue
            name = re.sub(r"^Show HN:\s*", "", title, flags=re.I).split("–")[0].split("-")[0].strip()[:80]
            out.append({"url": url, "name": name, "snippet": title})
        return out

    async def _web_search(self, query: str) -> list[tuple[str, str]]:
        serper_key = getattr(self.env, "serper_api_key", "") or ""
        tinyfish_key = getattr(self.env, "tinyfish_api_key", "") or ""
        if serper_key:
            res = await self._search_serper(query, serper_key)
            if res:
                return res
        if tinyfish_key:
            res = await self._search_tinyfish(query, tinyfish_key)
            if res:
                return res
        return await self._search_duckduckgo(query)

    async def _search_serper(self, query: str, api_key: str) -> list[tuple[str, str]]:
        try:
            async with public_http_client(timeout=HTTP_TIMEOUT) as client:
                resp = await client.post(
                    "https://google.serper.dev/search",
                    json={"q": query, "num": 10, "gl": "us", "hl": "en"},
                    headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
                )
                if resp.status_code != 200:
                    return []
                items = (resp.json() or {}).get("organic") or []
                return [
                    (it.get("link", ""), f"{it.get('title', '')} — {it.get('snippet', '')}")
                    for it in items if it.get("link")
                ]
        except Exception as e:
            logger.debug("BrandDiscoverer Serper search failed: %s", e)
            return []

    async def _search_tinyfish(self, query: str, api_key: str) -> list[tuple[str, str]]:
        """Use the same canonical TinyFish Search endpoint as the Scout agent."""
        try:
            async with public_http_client(timeout=HTTP_TIMEOUT) as client:
                resp = await client.get(
                    "https://api.search.tinyfish.ai",
                    params={"query": query},
                    headers={"X-API-Key": api_key, "Accept": "application/json"},
                )
                if resp.status_code != 200:
                    return []
                data = resp.json() or {}
                items = data.get("results") or data.get("organic") or []
                return [
                    (it.get("url") or it.get("link") or "", it.get("snippet") or it.get("title") or "")
                    for it in items if it.get("url") or it.get("link")
                ]
        except Exception as e:
            logger.debug("BrandDiscoverer TinyFish search failed: %s", e)
            return []

    async def _search_duckduckgo(self, query: str) -> list[tuple[str, str]]:
        try:
            async with public_http_client(timeout=HTTP_TIMEOUT) as client:
                resp = await client.get(
                    f"https://html.duckduckgo.com/html/?q={quote_plus(query)}",
                    headers={"User-Agent": random.choice(_USER_AGENTS)},
                )
                if resp.status_code != 200:
                    return []
                soup = BeautifulSoup(resp.text, "html.parser")
                out = []
                for a in soup.select("a.result__a"):
                    href = a.get("href") or ""
                    if href.startswith("http"):
                        out.append((href, a.get_text(" ", strip=True)))
                return out[:12]
        except Exception as e:
            logger.debug("BrandDiscoverer DDG search failed: %s", e)
            return []

    async def _fetch_page(self, url: str) -> tuple[str, str] | None:
        try:
            async with public_http_client(timeout=HTTP_TIMEOUT) as client:
                resp = await client.get(
                    url,
                    headers={"User-Agent": random.choice(_USER_AGENTS), "Accept-Language": "en-US,en;q=0.9"},
                )
            if resp.status_code != 200:
                return None
            text = resp.text or ""
            if looks_like_challenge(text, resp.status_code):
                return None
            return str(resp.url), text
        except Exception:
            return None

    async def _enrich_brand(self, domain: str, candidate: dict, *, dry_run: bool = False) -> dict | None:
        base_url = f"https://{domain}"
        home = await self._fetch_page(base_url)
        if not home:
            return None
        final_url, home_html = home
        soup = BeautifulSoup(home_html, "html.parser")
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        meta_desc = ""
        meta_el = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
        if meta_el and meta_el.get("content"):
            meta_desc = str(meta_el["content"]).strip()

        visible_text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
        combined_lower = f"{title} {meta_desc} {visible_text[:4000]} {candidate.get('snippet', '')}".lower()

        if not any(kw in combined_lower for kw in _BRAND_FIT_KEYWORDS):
            logger.debug("BrandDiscoverer: %s did not match AI/Productivity SaaS keywords", domain)
            return None

        # Discover pricing / team / about / careers / contact pages
        pages: list[tuple[str, str]] = [(final_url, home_html)]
        pricing_url = ""
        team_url = ""
        sub_paths = self._discover_subpages(soup, final_url)
        for kind, sub_url in sub_paths[:MAX_SUBPAGES_PER_SITE]:
            res = await self._fetch_page(sub_url)
            if res:
                resolved, sub_html = res
                pages.append((resolved, sub_html))
                if kind == "pricing" and not pricing_url:
                    pricing_url = resolved
                elif kind in ("about", "team") and not team_url:
                    team_url = resolved

        all_html = "\n".join(h for _, h in pages)
        all_text = "\n".join(
            re.sub(r"\s+", " ", BeautifulSoup(h, "html.parser").get_text(" ", strip=True))[:4000]
            for _, h in pages
        )

        # Tech & marketing growth signals
        tech = detect_tech(home_html)
        signals: list[str] = [f"tech:{t}" for t in tech]
        for sig_name, pattern in _GROWTH_SIGNAL_PATTERNS:
            if pattern.search(all_text):
                signals.append(sig_name)
        if pricing_url:
            signals.append("has_pricing_page")
        if team_url:
            signals.append("has_team_page")

        brand_name = business_name(title, domain) or candidate.get("name") or domain
        company = Company(
            name=brand_name,
            domain=domain,
            website=final_url,
            description=(meta_desc or title)[:400],
            industry=self._niche(),
            location=self._country_label(),
            source=f"discover_brands:{candidate.get('source', 'web')}",
            source_url=final_url,
            tech_stack=tech,
            signals=[{"type": "growth_signal", "detail": s} for s in signals],
            side="brand",
        )

        # Contact & email extraction
        published_emails: list[str] = []
        for _, h in pages:
            for em in emails_on_page(h):
                if em not in published_emails:
                    published_emails.append(em)

        people = find_people(pages, domain, brand_name)
        prospect = await self._pick_brand_prospect(
            domain=domain,
            brand_name=brand_name,
            website=final_url,
            people=people,
            published_emails=published_emails,
            signals=signals,
            dry_run=dry_run,
        )

        brand = BrandProfile(
            name=brand_name,
            domain=domain,
            website=final_url,
            pricing_url=pricing_url,
            team_url=team_url,
            category=self._niche(),
            country=self._primary_country(),
            growth_signals=signals,
            contact_email=prospect.email if prospect else "",
            email_status=prospect.email_status if prospect else "guess",
            qualification_status="discovered",
            notes=(meta_desc or title)[:300],
        )
        return {"company": company, "prospect": prospect, "brand": brand}

    def _discover_subpages(self, soup: BeautifulSoup, base_url: str) -> list[tuple[str, str]]:
        base_host = urlparse(base_url).netloc.lower()
        found: dict[str, str] = {}
        for a in soup.find_all("a", href=True):
            href = (a.get("href") or "").strip()
            if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
                continue
            abs_url = urljoin(base_url, href)
            parsed = urlparse(abs_url)
            if parsed.netloc.lower() != base_host:
                continue
            path_l = parsed.path.lower()
            text_l = a.get_text(" ", strip=True).lower()
            if "pricing" not in found and ("pricing" in path_l or "pricing" in text_l):
                found["pricing"] = abs_url
            elif "team" not in found and any(k in path_l for k in ("/team", "/leadership", "/founders")):
                found["team"] = abs_url
            elif "about" not in found and ("/about" in path_l or "about us" in text_l):
                found["about"] = abs_url
            elif "careers" not in found and any(k in path_l for k in ("/careers", "/jobs")):
                found["careers"] = abs_url
            elif "contact" not in found and "/contact" in path_l:
                found["contact"] = abs_url

        ordered: list[tuple[str, str]] = []
        for key in ("pricing", "team", "about", "careers", "contact"):
            if key in found:
                ordered.append((key, found[key]))
            else:
                ordered.append((key, urljoin(base_url, f"/{key}")))
        return ordered

    async def _pick_brand_prospect(
        self,
        *,
        domain: str,
        brand_name: str,
        website: str,
        people: list[dict],
        published_emails: list[str],
        signals: list[str],
        dry_run: bool = False,
    ) -> Prospect | None:
        """Select the best decision-maker or marketing/partnerships contact and verify email."""
        dnc_entries = self._safe_dnc()
        niche = self._niche()

        def _title_score(p: dict) -> int:
            t = (p.get("title") or "").lower()
            for idx, kw in enumerate(_TITLE_PRIORITY_KEYWORDS):
                if kw in t:
                    return 100 - idx * 5
            return 30

        ranked_people = sorted(people, key=_title_score, reverse=True)
        known_tuples = [(em, "", "") for em in published_emails]

        for person in ranked_people[:3]:
            first = (person.get("first_name") or "").strip()
            last = (person.get("last_name") or "").strip()
            title = (person.get("title") or "Founder / Marketing Lead").strip()
            if not (first and last):
                continue
            res = await find_email(
                first,
                last,
                domain,
                verify=not dry_run,
                env=self.env,
                state=None if dry_run else self.state,
                known_emails=known_tuples,
            )
            if res.email and not do_not_contact_match(res.email, dnc_entries):
                return Prospect(
                    first_name=first,
                    last_name=last,
                    email=res.email,
                    email_verified=(res.status == "verified"),
                    email_status=res.status,
                    title=title,
                    source="brand_discoverer",
                    source_url=person.get("evidence_url") or website,
                    score=80 if signals else 65,
                    personalization_notes=f"{niche} with signals: {', '.join(signals[:4])}",
                    company=brand_name,
                    industry=niche,
                    side="brand",
                )

        # Fallback to published marketing / partnerships / founders / hello email on site
        same_domain_emails = [
            em for em in published_emails
            if em.endswith("@" + domain) or em.endswith("." + domain)
        ]
        chosen_email = ""
        for prefix in _MARKETING_INBOX_PRIORITY:
            match = next((em for em in same_domain_emails if em.split("@", 1)[0] == prefix), "")
            if match:
                chosen_email = match
                break
        if not chosen_email and same_domain_emails:
            chosen_email = same_domain_emails[0]
        elif not chosen_email and published_emails:
            chosen_email = published_emails[0]

        if not chosen_email or do_not_contact_match(chosen_email, dnc_entries):
            return None

        # A dry run never probes live mail servers (no outbound SMTP).
        status = "guess" if dry_run else await verify_published_address(chosen_email, env=self.env)
        return Prospect(
            first_name="",
            last_name="",
            email=chosen_email,
            email_verified=(status == "verified"),
            email_status=status,
            title="Partnerships / Marketing Team",
            source=COMPANY_INBOX_SOURCE,
            source_url=website,
            score=75 if signals else 60,
            personalization_notes=f"{niche} with signals: {', '.join(signals[:4])}",
            company=brand_name,
            industry=niche,
            side="brand",
        )

    async def _persist_brand(self, enriched: dict, dnc_entries: list[str]) -> None:
        company: Company = enriched["company"]
        brand: BrandProfile = enriched["brand"]
        prospect: Prospect | None = enriched["prospect"]

        company_id = await self.state.add_company(company)
        brand.company_id = company_id

        if prospect is not None and prospect.email:
            if not await self.state.is_suppressed(prospect.email) and not do_not_contact_match(
                prospect.email, dnc_entries
            ):
                prospect.company_id = company_id
                prospect_id = await self.state.add_prospect(prospect)
                brand.prospect_id = prospect_id

        await self.state.upsert_brand(brand)
