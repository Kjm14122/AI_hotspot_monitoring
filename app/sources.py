from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, quote_plus, urlencode, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import feedparser
import httpx
from bs4 import BeautifulSoup

from app.config import settings

logger = logging.getLogger(__name__)
MIN_HOST_DELAY_SECONDS = 10.0
MAX_FEED_ENTRIES = 35


class SourceError(RuntimeError):
    """A public source could not be fetched or parsed safely."""


@dataclass(frozen=True)
class SourceItem:
    source_key: str
    source_name: str
    title: str
    url: str
    summary: str
    published_at: str | None
    publisher: str
    is_primary: bool


@dataclass(frozen=True)
class SourceResult:
    source_key: str
    source_name: str
    items: list[SourceItem]
    error: str = ""


@dataclass(frozen=True)
class SourceDefinition:
    key: str
    name: str
    url: str
    kind: str
    is_primary: bool = False


STATIC_SOURCES = (
    SourceDefinition(
        "ithome",
        "IT之家",
        "https://www.ithome.com/rss/",
        "feed",
    ),
    SourceDefinition(
        "sspai",
        "少数派",
        "https://sspai.com/feed",
        "feed",
    ),
    SourceDefinition(
        "infoq-cn",
        "InfoQ 中文",
        "https://www.infoq.cn/feed",
        "feed",
    ),
    SourceDefinition(
        "oschina-news",
        "开源中国",
        "https://www.oschina.net/news/rss",
        "feed",
    ),
)
DOMESTIC_SOURCE_KEYS = frozenset(source.key for source in STATIC_SOURCES)
RETIRED_SOURCE_KEYS = frozenset(
    {"openai-news", "deepmind-blog", "nvidia-cn-news", "jiqizhixin", "github-trending"}
)


class SourceCollector:
    def __init__(self) -> None:
        self._robots: dict[str, RobotFileParser] = {}
        self._last_request_at: dict[str, float] = {}
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._client = httpx.AsyncClient(
            timeout=settings.fetch_timeout_seconds,
            follow_redirects=False,
            headers={"User-Agent": self._user_agent()},
        )

    async def close(self) -> None:
        await self._client.aclose()

    @staticmethod
    def _user_agent() -> str:
        contact = f" ({settings.crawler_contact})" if settings.crawler_contact else ""
        return f"SignalHarbor/0.1 (+local research monitor){contact}"

    @staticmethod
    def definitions_for(
        monitors: list[dict[str, object]],
    ) -> list[SourceDefinition]:
        definitions = list(STATIC_SOURCES)
        for monitor in monitors[:8]:
            monitor_id = int(monitor["id"])
            query = str(monitor["query"])
            for name, template in (
                (
                    "Google News RSS",
                    "https://news.google.com/rss/search?q={query}&hl=zh-CN&gl=CN&ceid=CN:zh-Hans",
                ),
                (
                    "Bing News RSS",
                    "https://www.bing.com/news/search?q={query}&format=RSS",
                ),
            ):
                key = f"{name.lower().replace(' ', '-')}-{monitor_id}"
                definition = SourceDefinition(
                    key=key,
                    name=f"{name} · {query}",
                    url=template.format(query=quote_plus(query)),
                    kind="feed",
                )
                definitions.append(definition)
        return definitions

    async def collect(self, monitors: list[dict[str, object]]) -> list[SourceResult]:
        definitions = self.definitions_for(monitors)
        return list(
            await asyncio.gather(
                *(self._collect_definition(definition) for definition in definitions)
            )
        )

    async def _collect_definition(self, definition: SourceDefinition) -> SourceResult:
        try:
            response = await self._get_public_url(definition.url)
            if definition.kind == "feed":
                items = self._parse_feed(response.text, definition)
            else:
                items = self._parse_html(response.text, definition)
            return SourceResult(definition.key, definition.name, items)
        except (httpx.HTTPError, SourceError, ValueError) as exc:
            logger.warning("Source %s failed: %s", definition.name, exc)
            return SourceResult(
                definition.key,
                definition.name,
                [],
                error=f"{definition.name}: {exc}",
            )

    async def _get_public_url(self, url: str) -> httpx.Response:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise SourceError("Only absolute HTTPS source URLs are allowed")

        host = parsed.hostname.lower()
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            if host not in self._robots:
                robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
                robots_response = await self._request_after_delay(host, robots_url)
                parser = RobotFileParser()
                if robots_response.status_code == 404:
                    parser.parse([])
                elif robots_response.is_success:
                    parser.parse(robots_response.text.splitlines())
                else:
                    raise SourceError(
                        f"robots.txt returned HTTP {robots_response.status_code}; skipping this host"
                    )
                self._robots[host] = parser

            robot = self._robots[host]
            if not robot.can_fetch(self._user_agent(), url):
                raise SourceError("robots.txt disallows this URL")

            delay = max(
                MIN_HOST_DELAY_SECONDS,
                float(robot.crawl_delay(self._user_agent()) or 0),
            )
            response = await self._request_after_delay(host, url, delay)
            if response.status_code == 429 or response.status_code >= 500:
                raise SourceError(f"source returned HTTP {response.status_code}")
            if 300 <= response.status_code < 400:
                raise SourceError(
                    "source redirected; configure its final HTTPS URL instead"
                )
            response.raise_for_status()
            return response

    async def _request_after_delay(
        self,
        host: str,
        url: str,
        delay: float = MIN_HOST_DELAY_SECONDS,
    ) -> httpx.Response:
        last_request = self._last_request_at.get(host)
        if last_request is not None:
            wait_seconds = delay - (time.monotonic() - last_request)
            if wait_seconds > 0:
                await asyncio.sleep(wait_seconds)
        self._last_request_at[host] = time.monotonic()
        return await self._client.get(url)

    @staticmethod
    def _parse_feed(xml: str, definition: SourceDefinition) -> list[SourceItem]:
        parsed = feedparser.parse(xml)
        if parsed.bozo and not parsed.entries:
            raise SourceError("Feed response could not be parsed")

        items: list[SourceItem] = []
        for entry in parsed.entries[:MAX_FEED_ENTRIES]:
            title = re.sub(r"\s+", " ", str(entry.get("title", ""))).strip()
            link = str(entry.get("link", "")).strip()
            if not title or not link:
                continue
            source_meta = entry.get("source", {})
            publisher = str(source_meta.get("title", "")).strip() or definition.name
            published = entry.get("published") or entry.get("updated")
            published_at = SourceCollector._parse_date(str(published)) if published else None
            summary = BeautifulSoup(
                str(entry.get("summary", "")), "html.parser"
            ).get_text(" ", strip=True)
            items.append(
                SourceItem(
                    source_key=definition.key,
                    source_name=definition.name,
                    title=title[:400],
                    url=SourceCollector._canonical_url(link),
                    summary=summary[:1800],
                    published_at=published_at,
                    publisher=publisher[:200],
                    is_primary=definition.is_primary,
                )
            )
        return items

    @staticmethod
    def _parse_html(html: str, definition: SourceDefinition) -> list[SourceItem]:
        soup = BeautifulSoup(html, "html.parser")
        items: list[SourceItem] = []
        seen: set[str] = set()
        for link in soup.select("a[href]"):
            href = urljoin(definition.url, str(link.get("href", "")))
            parsed = urlsplit(href)
            title = re.sub(r"\s+", " ", link.get_text(" ", strip=True)).strip()
            if (
                parsed.scheme != "https"
                or parsed.hostname != urlsplit(definition.url).hostname
                or len(title) < 12
                or href in seen
                or any(part in parsed.path.lower() for part in ("/tag/", "/author/", "/search/"))
            ):
                continue
            seen.add(href)
            summary_node = link.find_parent(["article", "li", "div"])
            summary = summary_node.get_text(" ", strip=True) if summary_node else title
            items.append(
                SourceItem(
                    source_key=definition.key,
                    source_name=definition.name,
                    title=title[:400],
                    url=SourceCollector._canonical_url(href),
                    summary=summary[:1800],
                    published_at=None,
                    publisher=definition.name,
                    is_primary=False,
                )
            )
            if len(items) >= MAX_FEED_ENTRIES:
                break
        return items

    @staticmethod
    def _parse_date(value: str) -> str | None:
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")

    @staticmethod
    def _canonical_url(url: str) -> str:
        parsed = urlsplit(url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return url.strip()
        hostname = parsed.hostname.lower()
        netloc = hostname if parsed.port in (None, 80, 443) else f"{hostname}:{parsed.port}"
        path = parsed.path.rstrip("/") or "/"
        tracking_keys = {"fbclid", "gclid", "mc_cid", "mc_eid"}
        query = urlencode(
            [
                (key, value)
                for key, value in parse_qsl(parsed.query, keep_blank_values=True)
                if key.casefold() not in tracking_keys and not key.casefold().startswith("utm_")
            ]
        )
        return urlunsplit((parsed.scheme.lower(), netloc, path, query, ""))


def publisher_domain(publisher: str, url: str) -> str:
    hostname = (urlsplit(url).hostname or "").lower()
    if hostname in {"news.google.com", "www.bing.com"}:
        return re.sub(r"\s+", " ", publisher.strip().lower())
    return hostname.removeprefix("www.")


def normalized_title(title: str) -> str:
    return re.sub(r"[\W_]+", "", title.casefold(), flags=re.UNICODE)
