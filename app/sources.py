from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import feedparser
import httpx
import yaml
from bs4 import BeautifulSoup

from app import database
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


class RobotsPolicy:
    def __init__(self, lines: list[str]) -> None:
        self._groups: list[tuple[list[str], list[tuple[str, str]]]] = []
        agents: list[str] = []
        rules: list[tuple[str, str]] = []
        for raw_line in lines:
            line = raw_line.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            field, value = (part.strip() for part in line.split(":", 1))
            field = field.lower()
            if field == "user-agent":
                if rules:
                    self._groups.append((agents, rules))
                    agents, rules = [], []
                agents.append(value.lower())
            elif field in {"allow", "disallow"} and agents and value:
                rules.append((field, value))
            elif field == "crawl-delay" and agents and value:
                try:
                    rules.append(("crawl-delay", str(float(value))))
                except ValueError:
                    logger.warning("Ignoring invalid robots.txt crawl-delay.")
        if agents:
            self._groups.append((agents, rules))

    def _matching_groups(
        self,
        user_agent: str,
    ) -> list[tuple[list[str], list[tuple[str, str]]]]:
        product = user_agent.lower().split("/", 1)[0]
        matched_agents = [
            agent
            for agents, _ in self._groups
            for agent in agents
            if agent != "*" and agent in product
        ]
        if matched_agents:
            specificity = max(map(len, matched_agents))
            selected = {
                agent for agent in matched_agents if len(agent) == specificity
            }
            return [
                group
                for group in self._groups
                if any(agent in selected for agent in group[0])
            ]
        return [group for group in self._groups if "*" in group[0]]

    def crawl_delay(self, user_agent: str) -> float | None:
        for _, rules in self._matching_groups(user_agent):
            for directive, value in rules:
                if directive == "crawl-delay":
                    try:
                        return float(value)
                    except ValueError:
                        return None
        return None

    def can_fetch(self, user_agent: str, url: str) -> bool:
        groups = self._matching_groups(user_agent)
        if not groups:
            return True

        parsed_url = urlsplit(url)
        path = parsed_url.path or "/"
        if parsed_url.query:
            path += f"?{parsed_url.query}"
        matches: list[tuple[int, bool]] = []
        for _, rules in groups:
            for directive, pattern in rules:
                if directive not in {"allow", "disallow"}:
                    continue
                expression = re.escape(pattern).replace(r"\*", ".*")
                if expression.endswith(r"\$"):
                    expression = f"^{expression[:-2]}$"
                else:
                    expression = f"^{expression}"
                if re.search(expression, path):
                    specificity = len(pattern.replace("*", "").replace("$", ""))
                    matches.append((specificity, directive == "allow"))
        if not matches:
            return True
        longest_match = max(length for length, _ in matches)
        return any(
            allowed for length, allowed in matches if length == longest_match
        )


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
    enabled: bool = True
    proxy: str | None = None
    failure_threshold: int = 3
    cooldown_seconds: int = 3600
    timeout_seconds: float = 15.0
    minimum_host_delay_seconds: float = MIN_HOST_DELAY_SECONDS
    repositories: tuple[str, ...] = ()
    item_limit: int = 10
    config_key: str = ""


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
        "ithome",
        "IT之家",
        "https://www.ithome.com/rss/",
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
        "github_releases",
        "GitHub Releases",
        "https://api.github.com",
        "github_releases",
        poll_interval_minutes=30,
        max_attempts=1,
        minimum_host_delay_seconds=1,
        enabled=False,
    ),
    SourceDefinition(
        "hacker_news",
        "Hacker News",
        "https://hn.algolia.com/api/v1",
        "hacker_news",
        poll_interval_minutes=15,
        max_attempts=1,
        minimum_host_delay_seconds=1,
    ),
    SourceDefinition(
        "qbitai",
        "QbitAI（量子位）",
        "https://www.qbitai.com/feed",
        "feed",
        poll_interval_minutes=30,
        max_attempts=1,
    ),
    SourceDefinition(
        "ai_hot",
        "AI HOT",
        "https://aihot.news/api/v1/items",
        "ai_hot",
        poll_interval_minutes=30,
        max_attempts=1,
    ),
    SourceDefinition(
        "zhihu_hot",
        "知乎热榜",
        "https://rsshub.app/zhihu/hot",
        "feed",
        poll_interval_minutes=30,
        max_attempts=1,
    ),
    SourceDefinition(
        "weibo_hot",
        "微博热搜",
        "https://v2.xxapi.cn/api/weibohot",
        "weibo_hot",
        poll_interval_minutes=15,
        max_attempts=1,
    ),
)
RETIRED_SOURCE_KEYS = frozenset(
    {
        "deepmind-blog",
        "nvidia-cn-news",
        "jiqizhixin",
        "github-trending",
        "toutiao-hot",
        "sspai",
        "ruanyifeng",
    }
)
STATIC_SOURCE_KEYS = frozenset(source.key for source in STATIC_SOURCES)
DOMESTIC_SOURCE_KEYS = frozenset(
    source.key
    for source in STATIC_SOURCES
    if source.key not in {"openai-news", "github_releases", "hacker_news"}
)


class SourceCollector:
    def __init__(self) -> None:
        self._robots: dict[str, RobotsPolicy | RobotFileParser] = {}
        self._last_request_at: dict[str, float] = {}
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._oschina_metrics: dict[str, dict[str, int]] = {}
        self._proxy_clients: dict[str, httpx.AsyncClient] = {}
        self._client = httpx.AsyncClient(
            timeout=settings.fetch_timeout_seconds,
            follow_redirects=False,
            trust_env=False,
            headers={
                "User-Agent": self._user_agent(),
                "Accept": "application/json, application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
            },
        )

    async def close(self) -> None:
        await self._client.aclose()
        await asyncio.gather(
            *(client.aclose() for client in self._proxy_clients.values())
        )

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
        definition = next(
            source
            for source in self.definitions_for([])
            if source.key == "oschina-news"
        )
        if not definition.enabled:
            raise SourceError("OSChina metrics source is disabled by configuration")
        try:
            response = await self._get_public_url(metrics_url, definition=definition)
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
        del monitors
        source_configs = SourceCollector._load_source_configs()
        return [
            SourceCollector._apply_source_config(
                definition,
                source_configs.get(definition.config_key or definition.key, {}),
            )
            for definition in STATIC_SOURCES
        ]

    @staticmethod
    def _load_source_configs() -> dict[str, dict[str, object]]:
        try:
            with settings.source_config_path.open("r", encoding="utf-8") as file:
                payload = yaml.safe_load(file)
        except (OSError, yaml.YAMLError) as exc:
            raise RuntimeError(
                f"Unable to load source configuration: {type(exc).__name__}"
            ) from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("sources"), dict):
            raise RuntimeError("Source configuration must contain a sources mapping.")
        configs: dict[str, dict[str, object]] = {}
        for key, value in payload["sources"].items():
            if not isinstance(key, str) or not isinstance(value, dict):
                raise RuntimeError("Source configuration entries must be mappings.")
            configs[key] = value
        return configs

    @staticmethod
    def _apply_source_config(
        definition: SourceDefinition,
        config: dict[str, object],
    ) -> SourceDefinition:
        config_key = definition.config_key or definition.key

        def integer(name: str, default: int, minimum: int) -> int:
            value = config.get(name, default)
            if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                raise RuntimeError(f"Invalid {name} for source {config_key}.")
            return value

        def number(name: str, default: float, minimum: float) -> float:
            value = config.get(name, default)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise RuntimeError(f"Invalid {name} for source {config_key}.")
            converted = float(value)
            if not math.isfinite(converted) or converted < minimum:
                raise RuntimeError(f"Invalid {name} for source {config_key}.")
            return converted

        enabled = config.get("enabled", True)
        if not isinstance(enabled, bool):
            raise RuntimeError(f"Invalid enabled setting for source {config_key}.")
        proxy_env = f"SOURCE_{config_key.upper().replace('-', '_')}_PROXY"
        proxy_value = os.getenv(proxy_env) or config.get("proxy")
        if proxy_value is not None and not isinstance(proxy_value, str):
            raise RuntimeError(f"Invalid proxy setting for source {config_key}.")
        proxy = proxy_value.strip() if isinstance(proxy_value, str) else None
        if proxy:
            proxy_url = urlsplit(proxy)
            if proxy_url.scheme not in {"http", "https"} or not proxy_url.netloc:
                raise RuntimeError(f"Invalid proxy URL for source {config_key}.")

        endpoint = config.get("endpoint", definition.url)
        endpoint_url = urlsplit(endpoint) if isinstance(endpoint, str) else None
        if (
            endpoint_url is None
            or endpoint_url.scheme != "https"
            or not endpoint_url.hostname
            or endpoint_url.username is not None
            or endpoint_url.password is not None
        ):
            raise RuntimeError(f"Invalid HTTPS endpoint for source {config_key}.")

        repositories_value = config.get("repositories", [])
        if not isinstance(repositories_value, list) or not all(
            isinstance(repository, str)
            and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
            for repository in repositories_value
        ):
            raise RuntimeError(f"Invalid repositories for source {config_key}.")

        return replace(
            definition,
            url=endpoint,
            enabled=enabled,
            proxy=proxy or None,
            failure_threshold=integer(
                "failure_threshold", definition.failure_threshold, 1
            ),
            cooldown_seconds=integer(
                "cooldown_seconds", definition.cooldown_seconds, 0
            ),
            timeout_seconds=number(
                "timeout_seconds", settings.fetch_timeout_seconds, 0.1
            ),
            minimum_host_delay_seconds=number(
                "min_request_interval_seconds",
                definition.minimum_host_delay_seconds,
                0,
            ),
            repositories=tuple(repositories_value),
            item_limit=integer("item_limit", definition.item_limit, 1),
            config_key=config_key,
        )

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
        definitions: list[SourceDefinition] = []
        for definition in self.definitions_for(monitors):
            health = health_by_key.get(definition.key)
            if not definition.enabled:
                logger.warning(
                    "Source %s status=disabled reason=configuration.",
                    definition.name,
                )
                continue
            if health and health.get("status") in {"disabled", "error"}:
                last_attempt_value = health.get("last_attempt_at")
                try:
                    last_attempt = datetime.fromisoformat(str(last_attempt_value))
                except (TypeError, ValueError):
                    last_attempt = now - timedelta(seconds=definition.cooldown_seconds)
                if last_attempt.tzinfo is None:
                    last_attempt = last_attempt.replace(tzinfo=timezone.utc)
                retry_at = last_attempt.astimezone(timezone.utc) + timedelta(
                    seconds=definition.cooldown_seconds
                )
                if now < retry_at:
                    remaining = math.ceil((retry_at - now).total_seconds())
                    logger.warning(
                        "Source %s status=disabled reason=%s cooldown_remaining_seconds=%d.",
                        definition.name,
                        self._safe_error_text(
                            str(health.get("error") or "failure threshold reached")
                        ),
                        remaining,
                    )
                    continue
                logger.warning(
                    "Source %s status=probing reason=cooldown expired; retrying.",
                    definition.name,
                )
                definitions.append(definition)
                continue
            if force or self._is_due(definition, health, now):
                definitions.append(definition)
        return list(
            await asyncio.gather(
                *(self._collect_definition(definition) for definition in definitions)
            )
        )

    async def _collect_definition(self, definition: SourceDefinition) -> SourceResult:
        for attempt in range(definition.max_attempts):
            try:
                if definition.kind == "github_releases":
                    items = await self._fetch_github_releases(definition)
                elif definition.kind == "hacker_news":
                    items = await self._fetch_hacker_news(definition)
                else:
                    response = await self._get_public_url(
                        definition.url, definition=definition
                    )
                    if definition.kind == "feed":
                        items = self._parse_feed(response.text, definition)
                    elif definition.kind == "baidu_json":
                        items = self._parse_baidu_hotlist(response.json(), definition)
                    elif definition.kind == "ai_hot":
                        items = self._parse_ai_hot(response.json(), definition)
                    elif definition.kind == "weibo_hot":
                        items = self._parse_weibo_hot(response.json(), definition)
                    else:
                        items = self._parse_html(response.text, definition)
                if not items:
                    raise SourceError("source response contained no valid items")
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
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                return self._failed_result(definition, exc)
        raise RuntimeError("Source collection ended without a result.")

    @staticmethod
    def _failed_result(
        definition: SourceDefinition,
        exc: Exception,
    ) -> SourceResult:
        detail = SourceCollector._safe_error_text(exc)
        logger.warning("Source %s status=failed reason=%s", definition.name, detail)
        return SourceResult(
            definition.key,
            definition.name,
            [],
            error=f"{definition.name}: {detail}",
        )

    @staticmethod
    def _safe_error_text(exc: Exception | str) -> str:
        detail = (
            str(exc) or type(exc).__name__ if isinstance(exc, Exception) else exc
        )
        detail = re.sub(r"(https?://)[^/@\s]+:[^/@\s]+@", r"\1[redacted]@", detail)
        detail = re.sub(
            r"(?i)(https?://)[^/\s@]+@",
            r"\1[redacted]@",
            detail,
        )
        detail = re.sub(
            r"(?i)(proxy-authorization|authorization):\s*\S+",
            r"\1: [redacted]",
            detail,
        )
        return detail

    async def _fetch_github_releases(
        self,
        definition: SourceDefinition,
    ) -> list[SourceItem]:
        if not definition.repositories:
            raise SourceError("No GitHub repositories are configured")
        items: list[SourceItem] = []
        failed_repositories = 0
        for repository in definition.repositories:
            url = f"{definition.url.rstrip('/')}/repos/{repository}/releases?per_page=5"
            try:
                response = await self._get_public_url(url, definition=definition)
                payload = response.json()
                if not isinstance(payload, list):
                    raise SourceError("GitHub releases response was not a list")
                items.extend(self._parse_github_releases(payload, definition, repository))
            except (httpx.HTTPError, SourceError, ValueError) as exc:
                failed_repositories += 1
                logger.warning(
                    "Source %s repository %s failed: %s",
                    definition.name,
                    repository,
                    self._safe_error_text(exc),
                )
        if failed_repositories == len(definition.repositories):
            raise SourceError("All configured GitHub release repositories failed")
        return items

    async def _fetch_hacker_news(
        self,
        definition: SourceDefinition,
    ) -> list[SourceItem]:
        url = (
            f"{definition.url.rstrip('/')}/search_by_date?"
            f"{urlencode({'query': 'AI', 'tags': 'story', 'hitsPerPage': definition.item_limit})}"
        )
        response = await self._get_public_url(
            url,
            definition=definition,
        )
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("hits"), list):
            raise SourceError("Hacker News Algolia response had no hits list")
        return self._parse_hacker_news(payload["hits"], definition)

    @staticmethod
    def _parse_github_releases(
        payload: list[object],
        definition: SourceDefinition,
        repository: str,
    ) -> list[SourceItem]:
        items: list[SourceItem] = []
        for release in payload:
            if not isinstance(release, dict):
                continue
            title = str(release.get("name") or release.get("tag_name") or "").strip()
            url = str(release.get("html_url") or "").strip()
            if not title or urlsplit(url).scheme != "https":
                continue
            published = release.get("published_at")
            published_at = (
                SourceCollector._parse_date(str(published)) if published else None
            )
            if not published_at:
                continue
            items.append(
                SourceItem(
                    source_key=definition.key,
                    source_name=definition.name,
                    title=f"{repository}: {title}"[:400],
                    url=SourceCollector._canonical_url(url),
                    summary=str(release.get("body") or "")[:1800],
                    published_at=published_at,
                    publisher=repository,
                    is_primary=False,
                )
            )
        return items

    @staticmethod
    def _parse_hacker_news(
        stories: list[object],
        definition: SourceDefinition,
        *,
        now: datetime | None = None,
    ) -> list[SourceItem]:
        items: list[SourceItem] = []
        for story in stories:
            if not isinstance(story, dict):
                continue
            title = str(story.get("title") or "").strip()
            story_id = story.get("objectID")
            if not title or not isinstance(story_id, (str, int)) or isinstance(story_id, bool):
                continue
            published = story.get("created_at")
            if not isinstance(published, str):
                continue
            published_at = SourceCollector._parse_date(published)
            if not published_at or not is_fresh(published_at, now=now):
                continue
            points = story.get("points")
            score = points if isinstance(points, int) and not isinstance(points, bool) and points >= 0 else None
            comments = story.get("num_comments")
            valid_comments = comments if isinstance(comments, int) and not isinstance(comments, bool) and comments >= 0 else None
            original_url = str(story.get("url") or "").strip()
            discussion_url = f"https://news.ycombinator.com/item?id={story_id}"
            summary = (
                f"原文：{original_url}"
                if urlsplit(original_url).scheme == "https"
                else ""
            )
            items.append(
                SourceItem(
                    source_key=definition.key,
                    source_name=definition.name,
                    title=title[:400],
                    url=discussion_url,
                    summary=summary[:1800],
                    published_at=published_at,
                    publisher="Hacker News",
                    is_primary=False,
                    hot_value=float(score) if score is not None else None,
                    likes=score,
                    comments=valid_comments,
                )
            )
        return items

    @staticmethod
    def _parse_ai_hot(
        payload: object,
        definition: SourceDefinition,
    ) -> list[SourceItem]:
        if not isinstance(payload, dict) or payload.get("schemaVersion") != 1:
            raise SourceError("AI HOT response schema was invalid")
        entries = payload.get("items")
        if not isinstance(entries, list):
            raise SourceError("AI HOT response had no items list")
        items: list[SourceItem] = []
        for entry in entries[:MAX_FEED_ENTRIES]:
            if not isinstance(entry, dict):
                continue
            title = str(entry.get("title") or "").strip()
            links = entry.get("links")
            link = (
                str(links.get("original") or "")
                if isinstance(links, dict)
                else ""
            )
            if not title or urlsplit(link).scheme != "https":
                continue
            published = entry.get("publishedAt")
            published_at = (
                SourceCollector._parse_date(str(published)) if published else None
            )
            if not published_at:
                continue
            source_meta = entry.get("source")
            publisher = (
                str(source_meta.get("name") or "")
                if isinstance(source_meta, dict)
                else ""
            )
            items.append(
                SourceItem(
                    source_key=definition.key,
                    source_name=definition.name,
                    title=title[:400],
                    url=SourceCollector._canonical_url(link),
                    summary=str(entry.get("summary") or "")[:1800],
                    published_at=published_at,
                    publisher=publisher[:200] or definition.name,
                    is_primary=False,
                )
            )
        return items

    @staticmethod
    def _parse_weibo_hot(
        payload: object,
        definition: SourceDefinition,
    ) -> list[SourceItem]:
        if not isinstance(payload, dict) or payload.get("code") != 200:
            raise SourceError("Weibo hot-list API response was unsuccessful")
        entries = payload.get("data")
        if not isinstance(entries, list):
            raise SourceError("Weibo hot-list API response had no data list")
        items: list[SourceItem] = []
        for rank, entry in enumerate(entries[:MAX_FEED_ENTRIES], 1):
            if not isinstance(entry, dict):
                continue
            title = str(entry.get("title") or "").strip()
            url = str(entry.get("url") or "").strip()
            if not title or urlsplit(url).scheme != "https":
                continue
            hot_value = SourceCollector._parse_count(entry.get("hot"))
            items.append(
                SourceItem(
                    source_key=definition.key,
                    source_name=definition.name,
                    title=title[:400],
                    url=SourceCollector._canonical_url(url),
                    summary="",
                    published_at=None,
                    publisher=definition.name,
                    is_primary=False,
                    hotlist_rank=rank,
                    hot_value=hot_value,
                )
            )
        return items

    @staticmethod
    def _parse_count(value: object) -> float | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value) if math.isfinite(value) and value >= 0 else None
        if not isinstance(value, str):
            return None
        text = value.strip().replace(",", "")
        match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([万亿]?)", text)
        if not match:
            return None
        number = float(match.group(1))
        multiplier = {"": 1, "万": 10_000, "亿": 100_000_000}[match.group(2)]
        return number * multiplier

    def _client_for(self, definition: SourceDefinition | None) -> httpx.AsyncClient:
        if definition is None or not definition.proxy:
            return self._client
        if definition.proxy not in self._proxy_clients:
            self._proxy_clients[definition.proxy] = httpx.AsyncClient(
                timeout=settings.fetch_timeout_seconds,
                proxy=definition.proxy,
                follow_redirects=False,
                trust_env=False,
                headers={
                    "User-Agent": self._user_agent(),
                    "Accept": "application/json, application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
                },
            )
        return self._proxy_clients[definition.proxy]

    async def _get_public_url(
        self,
        url: str,
        *,
        definition: SourceDefinition | None = None,
    ) -> httpx.Response:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise SourceError("Only absolute HTTPS source URLs are allowed")

        host = parsed.hostname.lower()
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            check_robots = definition is None or definition.kind == "html"
            robot = self._robots.get(host)
            if check_robots and robot is None:
                robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
                robots_response = await self._request_after_delay(
                    host,
                    robots_url,
                    definition=definition,
                )
                if robots_response.status_code == 404:
                    robot = RobotsPolicy([])
                elif robots_response.is_success:
                    robot = RobotsPolicy(robots_response.text.splitlines())
                else:
                    raise SourceError(
                        f"robots.txt returned HTTP {robots_response.status_code}; skipping this host",
                        retryable=robots_response.status_code >= 500,
                    )
                self._robots[host] = robot

            if check_robots and robot is not None and not robot.can_fetch(
                self._user_agent(), url
            ):
                raise SourceError("robots.txt disallows this URL")

            minimum_delay = (
                definition.minimum_host_delay_seconds
                if definition is not None
                else MIN_HOST_DELAY_SECONDS
            )
            crawl_delay = (
                robot.crawl_delay(self._user_agent())
                if check_robots and robot is not None
                else None
            )
            delay = max(minimum_delay, float(crawl_delay or 0))
            response = await self._request_after_delay(
                host,
                url,
                delay,
                definition=definition,
            )
            if response.status_code == 406 and definition and definition.key == "ai_hot":
                logger.warning(
                    "AI HOT returned HTTP 406; retrying with explicit JSON request headers."
                )
                response = await self._request_after_delay(
                    host,
                    url,
                    delay,
                    definition=definition,
                    headers={
                        "User-Agent": self._user_agent(),
                        "Accept": "application/json",
                    },
                )
                if not response.is_success:
                    raise SourceError(
                        f"AI HOT request failed: URL={url}; HTTP {response.status_code}; "
                        f"response={response.text[:200]}",
                        retryable=response.status_code >= 500,
                    )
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
        *,
        definition: SourceDefinition | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        last_request = self._last_request_at.get(host)
        if last_request is not None:
            wait_seconds = delay - (time.monotonic() - last_request)
            if wait_seconds > 0:
                await asyncio.sleep(wait_seconds)
        self._last_request_at[host] = time.monotonic()
        timeout = (
            definition.timeout_seconds
            if definition is not None
            else settings.fetch_timeout_seconds
        )
        client = self._client_for(definition)
        if headers is None:
            return await client.get(url, timeout=timeout)
        return await client.get(url, timeout=timeout, headers=headers)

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
