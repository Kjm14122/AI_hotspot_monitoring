from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import feedparser
import httpx
from bs4 import BeautifulSoup

from app import database
from app.database import matches_query
from app.config import settings

logger = logging.getLogger(__name__)
MIN_HOST_DELAY_SECONDS = 10.0
MAX_FEED_ENTRIES = 35
MAX_PUBLISHED_AGE_HOURS = 72


class SourceError(RuntimeError):
    """A public source could not be fetched or parsed safely."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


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
    hotlist_rank: int | None = None
    hot_value: float | None = None
    views: int | None = None
    likes: int | None = None
    favorites: int | None = None
    shares: int | None = None
    comments: int | None = None
    rating: float | None = None
    rating_count: int | None = None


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
    poll_interval_minutes: int = 60
    max_attempts: int = 2
    retry_base_seconds: float = 1.0
    max_backoff_minutes: int = 360


STATIC_SOURCES = (
    SourceDefinition(
        "openai-news",
        "OpenAI News",
        "https://openai.com/news/rss.xml",
        "feed",
        True,
        poll_interval_minutes=30,
    ),
    SourceDefinition(
        "baidu-hot",
        "百度热搜",
        "https://top.baidu.com/api/board?platform=wise&tab=realtime",
        "baidu_json",
        poll_interval_minutes=15,
    ),
    SourceDefinition(
        "toutiao-hot",
        "今日头条热榜",
        "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
        "toutiao_json",
        poll_interval_minutes=15,
    ),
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
    SourceDefinition(
        "ruanyifeng",
        "阮一峰的网络日志",
        "https://www.ruanyifeng.com/blog/atom.xml",
        "feed",
    ),
)
RETIRED_SOURCE_KEYS = frozenset(
    {"deepmind-blog", "nvidia-cn-news", "jiqizhixin", "github-trending"}
)
STATIC_SOURCE_KEYS = frozenset(source.key for source in STATIC_SOURCES)
DOMESTIC_SOURCE_KEYS = frozenset(
    source.key for source in STATIC_SOURCES if source.key != "openai-news"
)


class SourceCollector:
    def __init__(self) -> None:
        self._robots: dict[str, RobotFileParser] = {}
        self._last_request_at: dict[str, float] = {}
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._oschina_metrics: dict[str, dict[str, int]] = {}
        self._client = httpx.AsyncClient(
            timeout=settings.fetch_timeout_seconds,
            follow_redirects=False,
            headers={
                "User-Agent": self._user_agent(),
                "Accept": "application/json, application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
            },
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch_oschina_metrics(self, article_url: str) -> dict[str, int]:
        parsed_url = urlsplit(article_url)
        if (
            parsed_url.scheme != "https"
            or parsed_url.hostname not in {"oschina.net", "www.oschina.net"}
        ):
            raise SourceError("OSChina metrics require an OSChina article URL")
        match = re.match(r"/news/(\d+)(?:/|$)", parsed_url.path)
        if not match:
            raise SourceError("OSChina article URL has no numeric article ID")

        article_id = match.group(1)
        if article_id in self._oschina_metrics:
            return dict(self._oschina_metrics[article_id])

        metrics_url = (
            "https://apiv1.oschina.net/oschinapi/new/detail?"
            f"{urlencode({'id': article_id})}"
        )
        try:
            response = await self._get_public_url(metrics_url)
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SourceError(f"OSChina metrics request failed: {exc}") from exc

        if not isinstance(payload, dict) or payload.get("success") is not True:
            raise SourceError("OSChina metrics API returned an unsuccessful response")
        result = payload.get("result")
        if not isinstance(result, dict):
            raise SourceError("OSChina metrics API response has no article details")

        metrics: dict[str, int] = {}
        for field, api_field in (
            ("views", "viewCount"),
            ("likes", "voteCount"),
            ("favorites", "collectCount"),
            ("comments", "commentCount"),
        ):
            value = result.get(api_field)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise SourceError(
                    f"OSChina metrics API returned an invalid {api_field}"
                )
            metrics[field] = value

        self._oschina_metrics[article_id] = metrics
        return dict(metrics)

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
            for name, base_url, params in (
                (
                    "Google News RSS",
                    "https://news.google.com/rss/search",
                    {
                        "q": f"{query} when:1d",
                        "hl": "zh-CN",
                        "gl": "CN",
                        "ceid": "CN:zh-Hans",
                    },
                ),
                (
                    "Bing News RSS",
                    "https://www.bing.com/news/search",
                    {
                        "q": f"{query} when:1d",
                        "qft": "+filterui:age-lt1440",
                        "format": "RSS",
                    },
                ),
            ):
                key = f"{name.lower().replace(' ', '-')}-{monitor_id}"
                definition = SourceDefinition(
                    key=key,
                    name=f"{name} · {query}",
                    url=f"{base_url}?{urlencode(params)}",
                    kind="feed",
                    poll_interval_minutes=30,
                )
                definitions.append(definition)
        return definitions

    @staticmethod
    def _is_due(
        definition: SourceDefinition,
        health: dict[str, object] | None,
        now: datetime,
    ) -> bool:
        if health is None or not health.get("last_attempt_at"):
            return True
        try:
            last_attempt = datetime.fromisoformat(str(health["last_attempt_at"]))
        except ValueError:
            return True
        if last_attempt.tzinfo is None:
            last_attempt = last_attempt.replace(tzinfo=timezone.utc)
        failures = int(health.get("consecutive_failures", 0))
        multiplier = 1 if failures == 0 else 2 ** min(failures, 5)
        delay_minutes = min(
            definition.poll_interval_minutes * multiplier,
            definition.max_backoff_minutes,
        )
        return now >= last_attempt.astimezone(timezone.utc) + timedelta(
            minutes=delay_minutes
        )

    async def collect(
        self,
        monitors: list[dict[str, object]],
        *,
        force: bool = False,
    ) -> list[SourceResult]:
        health_by_key = {
            str(item["source_key"]): item for item in database.list_source_health()
        }
        now = datetime.now(timezone.utc)
        definitions = [
            definition
            for definition in self.definitions_for(monitors)
            if force or self._is_due(definition, health_by_key.get(definition.key), now)
        ]
        return list(
            await asyncio.gather(
                *(self._collect_definition(definition) for definition in definitions)
            )
        )

    async def _collect_definition(self, definition: SourceDefinition) -> SourceResult:
        for attempt in range(definition.max_attempts):
            try:
                response = await self._get_public_url(definition.url)
                if definition.kind == "feed":
                    items = self._parse_feed(response.text, definition)
                elif definition.kind == "baidu_json":
                    items = self._parse_baidu_hotlist(response.json(), definition)
                elif definition.kind == "toutiao_json":
                    items = self._parse_toutiao_hotlist(response.json(), definition)
                else:
                    items = self._parse_html(response.text, definition)
                return SourceResult(definition.key, definition.name, items)
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                if attempt + 1 < definition.max_attempts:
                    await asyncio.sleep(definition.retry_base_seconds * 2**attempt)
                    continue
                return self._failed_result(definition, exc)
            except SourceError as exc:
                if exc.retryable and attempt + 1 < definition.max_attempts:
                    await asyncio.sleep(definition.retry_base_seconds * 2**attempt)
                    continue
                return self._failed_result(definition, exc)
            except (httpx.HTTPError, ValueError) as exc:
                return self._failed_result(definition, exc)
        raise RuntimeError("Source collection ended without a result.")

    @staticmethod
    def _failed_result(
        definition: SourceDefinition,
        exc: Exception,
    ) -> SourceResult:
        logger.warning("Source %s failed: %s", definition.name, exc)
        detail = str(exc) or type(exc).__name__
        return SourceResult(
            definition.key,
            definition.name,
            [],
            error=f"{definition.name}: {detail}",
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
                        f"robots.txt returned HTTP {robots_response.status_code}; skipping this host",
                        retryable=robots_response.status_code >= 500,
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
            if response.status_code == 429:
                raise SourceError("source returned HTTP 429")
            if response.status_code >= 500:
                raise SourceError(
                    f"source returned HTTP {response.status_code}",
                    retryable=True,
                )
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
    def _parse_feed(
        xml: str,
        definition: SourceDefinition,
        *,
        now: datetime | None = None,
    ) -> list[SourceItem]:
        parsed = feedparser.parse(xml)
        if parsed.bozo and not parsed.entries:
            raise SourceError("Feed response could not be parsed")

        items: list[SourceItem] = []
        for entry in parsed.entries:
            title = re.sub(r"\s+", " ", str(entry.get("title", ""))).strip()
            link = str(entry.get("link", "")).strip()
            if not title or not link:
                continue
            source_meta = entry.get("source", {})
            publisher = str(source_meta.get("title", "")).strip() or definition.name
            published = entry.get("published") or entry.get("updated")
            published_at = (
                SourceCollector._parse_date(str(published)) if published else None
            )
            if published_at and not is_fresh(published_at, now=now):
                continue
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
            if len(items) >= MAX_FEED_ENTRIES:
                break
        return items

    @staticmethod
    def _parse_baidu_hotlist(
        payload: dict[str, object],
        definition: SourceDefinition,
    ) -> list[SourceItem]:
        if not isinstance(payload, dict) or payload.get("success") is not True:
            raise SourceError("Baidu hot-list response was not successful")
        data = payload.get("data")
        cards = data.get("cards", []) if isinstance(data, dict) else []
        if not isinstance(cards, list):
            raise SourceError("Baidu hot-list response had no card list")
        items: list[SourceItem] = []
        seen: set[str] = set()

        def find_entries(value: object) -> None:
            if isinstance(value, dict):
                title = str(value.get("word", "")).strip()
                url = str(value.get("url", "")).strip()
                if title and urlsplit(url).scheme == "https":
                    canonical_url = SourceCollector._canonical_url(url)
                    if canonical_url not in seen:
                        seen.add(canonical_url)
                        rank = len(items) + 1
                        items.append(
                            SourceItem(
                                source_key=definition.key,
                                source_name=definition.name,
                                title=title[:400],
                                url=canonical_url,
                                summary=f"百度实时热搜第 {rank} 位。",
                                published_at=None,
                                publisher=definition.name,
                                is_primary=False,
                                hotlist_rank=rank,
                            )
                        )
                for child in value.values():
                    find_entries(child)
            elif isinstance(value, list):
                for child in value:
                    find_entries(child)

        find_entries(cards)
        if not items:
            raise SourceError("Baidu hot-list contained no recognizable entries")
        return items[:MAX_FEED_ENTRIES]

    @staticmethod
    def _parse_toutiao_hotlist(
        payload: dict[str, object],
        definition: SourceDefinition,
    ) -> list[SourceItem]:
        if not isinstance(payload, dict) or payload.get("status") != "success":
            raise SourceError("Toutiao hot-list response was not successful")
        entries = payload.get("data")
        if not isinstance(entries, list):
            raise SourceError("Toutiao hot-list response had no entries")

        items: list[SourceItem] = []
        for entry in entries[:MAX_FEED_ENTRIES]:
            if not isinstance(entry, dict):
                continue
            title = str(entry.get("Title", "")).strip()
            url = str(entry.get("Url", "")).strip()
            if not title or urlsplit(url).scheme != "https":
                continue
            raw_hot_value = str(entry.get("HotValue", "")).replace(",", "").strip()
            try:
                hot_value = float(raw_hot_value)
            except ValueError:
                hot_value = None
            if hot_value is not None and not math.isfinite(hot_value):
                hot_value = None
            items.append(
                SourceItem(
                    source_key=definition.key,
                    source_name=definition.name,
                    title=title[:400],
                    url=SourceCollector._canonical_url(url),
                    summary=f"今日头条热榜热度值：{entry.get('HotValue', '未知')}。",
                    published_at=None,
                    publisher=definition.name,
                    is_primary=False,
                    hot_value=hot_value,
                )
            )
        if not items:
            raise SourceError("Toutiao hot-list contained no recognizable entries")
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
            try:
                parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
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


def is_fresh(
    published_at: str,
    *,
    now: datetime | None = None,
    max_age_hours: int = MAX_PUBLISHED_AGE_HOURS,
) -> bool:
    try:
        published = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return published.astimezone(timezone.utc) >= current.astimezone(
        timezone.utc
    ) - timedelta(hours=max_age_hours)
