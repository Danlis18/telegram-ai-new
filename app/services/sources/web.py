"""Web discovery from public RSS feeds.

Feeds are fetched once per cycle for all workspaces (conditional GET with ETag /
Last-Modified, so unchanged feeds cost a 304), clustered across publishers, ranked,
and only then offered to each workspace's pipeline.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin

import httpx

from app.core.config import Settings
from app.core.health import ONLINE, HealthRegistry
from app.core.timeutil import utc_now
from app.db import PostsRepo, WorkspaceRepo
from app.services.ai.images import AIImages
from app.services.pipeline import Candidate, Pipeline
from app.services.policy import is_blocked_geo, similarity, tokens

log = logging.getLogger(__name__)

FEEDS: tuple[tuple[str, str, float], ...] = (
    ("ESPN Soccer", "https://www.espn.com/espn/rss/soccer/news", 1.00),
    ("ESPN Tennis", "https://www.espn.com/espn/rss/tennis/news", 0.94),
    ("ESPN Motorsport", "https://www.espn.com/espn/rss/rpm/news", 0.94),
    ("ESPN NBA", "https://www.espn.com/espn/rss/nba/news", 0.90),
    ("ESPN Boxing", "https://www.espn.com/espn/rss/boxing/news", 0.96),
    ("The Guardian Sport", "https://www.theguardian.com/sport/rss", 1.00),
    ("BBC Sport", "https://feeds.bbci.co.uk/sport/rss.xml", 1.04),
    ("Sky News Sport", "https://feeds.skynews.com/feeds/rss/sports.xml", 0.92),
    ("Yahoo Sports", "https://sports.yahoo.com/rss/", 0.82),
    ("HLTV", "https://www.hltv.org/rss/news", 0.96),
)
HOT_HINTS = (
    "official",
    "confirmed",
    "signs",
    "signed",
    "transfer",
    "sacked",
    "fired",
    "resigns",
    "injury",
    "injured",
    "banned",
    "suspended",
    "record",
    "wins",
    "final",
    "semi-final",
    "derby",
    "shock",
    "upset",
    "eliminated",
    "qualifies",
    "champion",
    "title",
    "breaking",
    "deal",
    "contract",
    "return",
    "ruled out",
)
LOW_VALUE_HINTS = ("opinion", "newsletter", "podcast", "quiz", "watch", "live blog", "minute-by-minute", "gallery")
USER_AGENT = "Mozilla/5.0 (compatible; AutoPostingBot/2.0; +https://core.telegram.org/bots)"


CANDIDATES_PER_CYCLE = 3  # new web candidates per workspace and cycle; the curator picks among them


@dataclass
class WebItem:
    source: str
    url: str
    title: str
    summary: str
    published: datetime
    authority: float
    image_url: str = ""


@dataclass
class Cluster:
    items: list[WebItem] = field(default_factory=list)

    @property
    def newest(self) -> WebItem:
        return max(self.items, key=lambda item: item.published)

    @property
    def sources(self) -> list[str]:
        return sorted({item.source for item in self.items})

    @property
    def key(self) -> str:
        return hashlib.sha256(self.newest.url.encode()).hexdigest()[:16]


def _strip(value: str) -> str:
    value = html.unescape(value or "")
    value = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", value, flags=re.I | re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", value)).strip()


def _parse_date(value: str) -> datetime:
    value = (value or "").strip()
    for parser in (parsedate_to_datetime, lambda v: datetime.fromisoformat(v.replace("Z", "+00:00"))):
        try:
            parsed = parser(value)
            return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)
        except (TypeError, ValueError, IndexError):
            continue
    return utc_now()


def _child_text(node, names: tuple[str, ...]) -> str:
    for child in node:
        tag = child.tag.split("}")[-1].lower()
        if tag in names:
            if tag == "link" and child.attrib.get("href"):
                return child.attrib["href"]
            return "".join(child.itertext()).strip()
    return ""


def _image(node, base: str) -> str:
    for child in node.iter():
        tag = child.tag.split("}")[-1].lower()
        url = str(child.attrib.get("url") or child.attrib.get("href") or "").strip()
        mime = str(child.attrib.get("type") or "").lower()
        if url and (tag in {"thumbnail", "image"} or child.attrib.get("medium") == "image" or mime.startswith("image/")):
            return urljoin(base, url)
    return ""


def parse_feed(content: bytes, source: str, authority: float) -> list[WebItem]:
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return []
    items = []
    for node in [n for n in root.iter() if n.tag.split("}")[-1].lower() in {"item", "entry"}][:35]:
        title = _strip(_child_text(node, ("title",)))
        link = _child_text(node, ("link", "guid", "id")).strip()
        if not title or not link:
            continue
        items.append(
            WebItem(
                source=source,
                url=link,
                title=title[:500],
                summary=_strip(_child_text(node, ("description", "summary", "content", "encoded")))[:1800],
                published=_parse_date(_child_text(node, ("pubdate", "published", "updated", "date"))),
                authority=authority,
                image_url=_image(node, link),
            )
        )
    return items


def cluster_items(items: list[WebItem]) -> list[Cluster]:
    clusters: list[tuple[set[str], Cluster]] = []
    for item in sorted(items, key=lambda x: x.published, reverse=True):
        probe = tokens(item.title)
        for signature, cluster in clusters:
            if similarity(probe, signature) >= 0.48:
                cluster.items.append(item)
                break
        else:
            clusters.append((probe, Cluster([item])))
    return [cluster for _, cluster in clusters]


def score_cluster(cluster: Cluster, now: datetime, max_age_h: float) -> float:
    newest = cluster.newest
    text = f"{newest.title} {newest.summary}".casefold()
    age_h = max(0.0, (now - newest.published).total_seconds() / 3600)
    freshness = max(0.0, 34.0 * (1.0 - age_h / max_age_h))
    corroboration = min(22.0, max(0, len(cluster.sources) - 1) * 9.0)
    authority = max(item.authority for item in cluster.items) * 15.0
    hotness = min(18, sum(4 for hint in HOT_HINTS if hint in text)) - sum(7 for hint in LOW_VALUE_HINTS if hint in text)
    return freshness + corroboration + authority + hotness + 10.0


class WebDiscovery:
    def __init__(
        self, settings: Settings, workspace: WorkspaceRepo, posts: PostsRepo, pipeline: Pipeline, images: AIImages, health: HealthRegistry
    ) -> None:
        self.settings = settings
        self.workspace = workspace
        self.posts = posts
        self.pipeline = pipeline
        self.images = images
        self.health = health
        self._validators: dict[str, tuple[str, str]] = {}
        self._feed_items: dict[str, list[WebItem]] = {}
        self._unavailable: set[str] = set()
        self._http = httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT}, follow_redirects=True, timeout=20, limits=httpx.Limits(max_connections=8)
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def _fetch(self, name: str, url: str, authority: float) -> list[WebItem]:
        headers = {"Accept": "application/rss+xml,application/atom+xml,application/xml;q=0.9,*/*;q=0.5"}
        etag, modified = self._validators.get(url, ("", ""))
        if etag:
            headers["If-None-Match"] = etag
        if modified:
            headers["If-Modified-Since"] = modified
        try:
            response = await self._http.get(url, headers=headers)
            if response.status_code == 304:
                return self._feed_items.get(url, [])
            response.raise_for_status()
        except httpx.HTTPError as exc:
            log.info("Feed unavailable %s: %s", name, exc)
            self._unavailable.add(name)
            return self._feed_items.get(url, [])
        self._unavailable.discard(name)
        items = parse_feed(response.content, name, authority)
        self._validators[url] = (response.headers.get("ETag", ""), response.headers.get("Last-Modified", ""))
        self._feed_items[url] = items
        return items

    async def ranked(self, limit: int = 10) -> list[tuple[Cluster, float]]:
        max_age = self.settings.web_news_max_age_hours
        now = utc_now()
        groups = await asyncio.gather(*(self._fetch(*feed) for feed in FEEDS))
        fresh = [
            item
            for group in groups
            for item in group
            if -0.5 <= (now - item.published).total_seconds() / 3600 <= max_age
            and not is_blocked_geo(f"{item.title} {item.summary} {item.url}")
        ]
        ranked = [(cluster, score_cluster(cluster, now, max_age)) for cluster in cluster_items(fresh)]
        ranked.sort(key=lambda pair: pair[1], reverse=True)
        return ranked[:limit]

    async def _article_image(self, article_url: str, image_url: str = "") -> bytes | None:
        url = image_url
        if not url and article_url:
            try:
                response = await self._http.get(article_url, timeout=16)
                text = response.text[:600_000]
            except httpx.HTTPError:
                return None
            for pattern in (
                r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)',
                r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
                r'<meta[^>]+name=["\']twitter:image(?::src)?["\'][^>]+content=["\']([^"\']+)',
            ):
                match = re.search(pattern, text, re.I)
                if match:
                    url = urljoin(article_url, html.unescape(match.group(1)))
                    break
        if not url:
            return None
        try:
            response = await self._http.get(url, timeout=22)
            response.raise_for_status()
        except httpx.HTTPError:
            return None
        if "image" not in response.headers.get("content-type", "") or not 10_000 <= len(response.content) <= 15_000_000:
            return None
        return response.content

    def creative_for(self, ref: dict):
        """The post's picture: the article's own image cleaned up, or an original one."""

        async def make(user_id: int, rewritten_html: str) -> bytes:
            source = await self._article_image(ref.get("url") or "", ref.get("image_url") or "")
            if source:
                try:
                    return await self.images.clean(user_id, source, rewritten_html)
                except Exception:
                    log.info("Web image cleanup failed; generating an original creative", exc_info=True)
            return await self.images.generate(user_id, rewritten_html)

        return make

    @staticmethod
    def candidate(cluster: Cluster, score: float) -> Candidate:
        lines = [
            f"• {item.source}: {item.title}\n{item.summary[:650]}"
            for item in sorted(cluster.items, key=lambda x: x.published, reverse=True)[:4]
        ]
        text = (
            f"ІНТЕРНЕТ-НОВИНА (джерела: {', '.join(cluster.sources)}). "
            "Перепиши лише підтверджені факти; готовий пост до ~650 символів.\n\n" + "\n\n".join(lines)
        )
        primary = re.sub(r"[^a-z0-9]+", "_", cluster.newest.source.casefold()).strip("_")[:30] or "web"
        with_image = next((item for item in sorted(cluster.items, key=lambda x: x.published, reverse=True) if item.image_url), None)
        return Candidate(
            source=f"web:{primary}",
            message_id=int(cluster.key[:8], 16),
            text_html=html.escape(text, quote=False),
            origin_url=cluster.newest.url,
            dedupe_text=html.escape("\n".join(lines), quote=False),
            source_ref={"url": cluster.newest.url, "image_url": with_image.image_url if with_image else "", "web_score": round(score, 1)},
        )

    async def run_once(self) -> dict[int, int]:
        users = await self.workspace.users_with_setting("web_sources_enabled", "true")
        if not users:
            log.info("Web discovery: news from sites are off in every workspace")
            self.health.mark("web_discovery", ONLINE, "off in every workspace", last_run=utc_now().isoformat(timespec="seconds"))
            return {}
        ranked = await self.ranked(10)
        accepted: dict[int, int] = {}
        notes: list[str] = []
        start_of_day = datetime.now(self.settings.tz).replace(hour=0, minute=0, second=0, microsecond=0)
        for uid in users:
            ws = await self.workspace.settings(uid)
            today = await self.posts.count_active_between(uid, start_of_day, start_of_day + timedelta(days=1), source_prefix="web:")
            if today >= ws.web_max_per_day:
                notes.append(f"user {uid}: daily limit {today}/{ws.web_max_per_day}")
                continue
            note = f"nothing scores {ws.web_min_score}+"
            for cluster, score in ranked:
                if score < ws.web_min_score:
                    break
                if await self.posts.has_origin(uid, [item.url for item in cluster.items]):
                    note = "the important stories are already collected"
                    continue
                outcome = await self.pipeline.collect(self.candidate(cluster, score), uid)
                note = outcome.status
                if outcome.status == "candidate":
                    accepted[uid] = accepted.get(uid, 0) + 1
                if outcome.status == "paused" or accepted.get(uid, 0) >= CANDIDATES_PER_CYCLE:
                    break
            notes.append(f"user {uid}: {accepted[uid]} new candidates" if accepted.get(uid) else f"user {uid}: {note}")
        best = f"{ranked[0][1]:.0f}" if ranked else "-"
        feeds = f"{len(FEEDS) - len(self._unavailable)}/{len(FEEDS)} feeds"
        log.info("Web discovery: %d stories from %s, best score %s; %s", len(ranked), feeds, best, "; ".join(notes))
        self.health.mark(
            "web_discovery", ONLINE, f"{len(ranked)} stories, best {best}, {feeds}", last_run=utc_now().isoformat(timespec="seconds")
        )
        return accepted

    async def run(self) -> None:
        await asyncio.sleep(self.settings.web_news_initial_delay_seconds)
        while True:
            try:
                await self.run_once()
            except Exception:
                log.exception("Web discovery cycle failed")
            await asyncio.sleep(self.settings.web_news_interval_seconds)
