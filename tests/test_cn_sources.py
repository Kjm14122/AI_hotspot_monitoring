from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

import feedparser
import httpx
import yaml
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / ".env")
source_config_path = Path(
    os.getenv("SOURCE_CONFIG_PATH", str(PROJECT_ROOT / "sources.yaml"))
)
if not source_config_path.is_absolute():
    source_config_path = PROJECT_ROOT / source_config_path
with source_config_path.open(encoding="utf-8") as source_file:
    SOURCE_CONFIGS = yaml.safe_load(source_file)["sources"]

USER_AGENT = "SignalHarbor/0.1 (+local research monitor)"
HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": (
        "application/json, application/rss+xml, application/atom+xml, "
        "application/xml, text/xml;q=0.9, */*;q=0.8"
    ),
}
SOURCES = {
    "github_releases": {
        "enabled": SOURCE_CONFIGS["github_releases"]["enabled"],
        "urls": [
            f"{SOURCE_CONFIGS['github_releases']['endpoint']}/repos/{repository}/releases?per_page=5"
            for repository in SOURCE_CONFIGS["github_releases"]["repositories"]
        ],
        "robots_url": "https://api.github.com/robots.txt",
        "format": "JSON",
    },
    "hacker_news": {
        "enabled": SOURCE_CONFIGS["hacker_news"]["enabled"],
        "url": f"{SOURCE_CONFIGS['hacker_news']['endpoint']}/topstories.json",
        "robots_url": "https://hacker-news.firebaseio.com/robots.txt",
        "format": "JSON",
    },
    "qbitai": {
        "enabled": SOURCE_CONFIGS["qbitai"]["enabled"],
        "url": SOURCE_CONFIGS["qbitai"]["endpoint"],
        "robots_url": "https://www.qbitai.com/robots.txt",
        "format": "RSS",
    },
    "ai_hot": {
        "enabled": SOURCE_CONFIGS["ai_hot"]["enabled"],
        "url": SOURCE_CONFIGS["ai_hot"]["endpoint"],
        "robots_url": "https://aihot.news/robots.txt",
        "format": "JSON",
    },
    "zhihu_hot": {
        "enabled": SOURCE_CONFIGS["zhihu_hot"]["enabled"],
        "url": SOURCE_CONFIGS["zhihu_hot"]["endpoint"],
        "robots_url": "https://rsshub.app/robots.txt",
        "format": "RSS",
    },
    "weibo_hot": {
        "enabled": SOURCE_CONFIGS["weibo_hot"]["enabled"],
        "url": SOURCE_CONFIGS["weibo_hot"]["endpoint"],
        "robots_url": "https://v2.xxapi.cn/robots.txt",
        "format": "JSON",
    },
}


def _robots_allows(robots_text: str, user_agent: str, target_url: str) -> bool:
    groups: list[tuple[list[str], list[tuple[str, str]]]] = []
    agents: list[str] = []
    rules: list[tuple[str, str]] = []
    for raw_line in robots_text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        field, value = (part.strip() for part in line.split(":", 1))
        field = field.lower()
        if field == "user-agent":
            if rules:
                groups.append((agents, rules))
                agents, rules = [], []
            agents.append(value.lower())
        elif field in {"allow", "disallow"} and agents and value:
            rules.append((field, value))
    if agents:
        groups.append((agents, rules))

    ua = user_agent.lower().split("/", 1)[0]
    specific_agents = [
        agent
        for agents_in_group, _ in groups
        for agent in agents_in_group
        if agent != "*" and agent in ua
    ]
    if specific_agents:
        specificity = max(map(len, specific_agents))
        selected_agents = {
            agent for agent in specific_agents if len(agent) == specificity
        }
        matches = [
            group for group in groups if any(agent in selected_agents for agent in group[0])
        ]
    else:
        matches = [group for group in groups if "*" in group[0]]
    if not matches:
        return True
    selected_rules = [
        rule
        for _, group_rules in matches
        for rule in group_rules
    ]
    parts = urlsplit(target_url)
    target_path = parts.path or "/"
    if parts.query:
        target_path += f"?{parts.query}"

    matching_rules: list[tuple[int, bool]] = []
    for directive, pattern in selected_rules:
        escaped = re.escape(pattern).replace(r"\*", ".*")
        if escaped.endswith(r"\$"):
            expression = f"^{escaped[:-2]}$"
        else:
            expression = f"^{escaped}"
        if re.search(expression, target_path):
            matching_rules.append((len(pattern.replace("*", "").replace("$", "")), directive == "allow"))
    if not matching_rules:
        return True
    longest = max(length for length, _ in matching_rules)
    return any(allowed for length, allowed in matching_rules if length == longest)


def _iso_date(value: object) -> str | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _valid_records(rows: object, source_key: str) -> list[dict[str, str | None]]:
    if not isinstance(rows, list):
        raise ValueError("response records are not a list")
    records: list[dict[str, str | None]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or row.get("name") or row.get("tag_name") or "").strip()
        links = row.get("links")
        link = (
            row.get("html_url")
            or row.get("url")
            or row.get("link")
            or (links.get("original") if isinstance(links, dict) else None)
        )
        if source_key == "hacker_news" and not link and row.get("id"):
            link = f"https://news.ycombinator.com/item?id={row['id']}"
        published = (
            row.get("published_at")
            or row.get("publishedAt")
            or row.get("created_at")
            or row.get("time")
            or row.get("pubDate")
        )
        parsed_date = _iso_date(published)
        parsed_link = urlsplit(link) if isinstance(link, str) else None
        if (
            title
            and parsed_link is not None
            and parsed_link.scheme == "https"
            and parsed_link.hostname
            and parsed_link.username is None
            and parsed_link.password is None
        ):
            records.append({"title": title, "url": link, "published_at": parsed_date})
    return records


async def _fetch(
    client: httpx.AsyncClient,
    source_key: str,
    url: str,
    proxy: str | None = None,
) -> httpx.Response:
    timeout = httpx.Timeout(float(SOURCE_CONFIGS[source_key]["timeout_seconds"]))
    if proxy:
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            headers=HEADERS,
            proxy=proxy,
            trust_env=False,
        ) as proxy_client:
            return await proxy_client.get(url)
    return await client.get(url, timeout=timeout)


async def probe_source(
    client: httpx.AsyncClient,
    source_key: str,
    config: dict[str, str],
) -> dict[str, object]:
    urls = config.get("urls") or [config["url"]]
    urls = [str(url) for url in urls]
    result: dict[str, object] = {
        "source": source_key,
        "format": config["format"],
        "http_status": None,
        "parsed_count": 0,
        "missing_published_at": 0,
        "proxy_retried": False,
        "enabled": bool(config.get("enabled", True)),
    }
    proxy = (
        os.getenv(f"SOURCE_{source_key.upper()}_PROXY")
        or SOURCE_CONFIGS[source_key].get("proxy")
    )
    if not result["enabled"]:
        try:
            robots = await _fetch(client, source_key, config["robots_url"])
        except httpx.HTTPError as direct_error:
            if not proxy:
                result["status"] = (
                    "disabled_by_configuration; robots_probe_failed: "
                    f"{type(direct_error).__name__}; proxy not configured"
                )
                return result
            try:
                robots = await _fetch(
                    client,
                    source_key,
                    config["robots_url"],
                    str(proxy),
                )
                result["proxy_retried"] = True
                result["robots_http_status"] = robots.status_code
            except httpx.HTTPError as proxy_error:
                result["status"] = (
                    "disabled_by_configuration; robots_proxy_failed: "
                    f"{type(proxy_error).__name__}"
                )
                return result
        else:
            result["robots_http_status"] = robots.status_code
        result["status"] = (
            "disabled_by_configuration; content_not_requested; "
            f"robots_http_status={result.get('robots_http_status', 'unknown')}"
        )
        return result

    proxy_used = False
    try:
        robots = await _fetch(client, source_key, config["robots_url"])
    except httpx.HTTPError as exc:
        if not proxy:
            result["status"] = f"probe_failed: robots {type(exc).__name__}; proxy not configured"
            return result
        try:
            robots = await _fetch(client, source_key, config["robots_url"], proxy)
            proxy_used = True
            result["proxy_retried"] = True
        except httpx.HTTPError as proxy_error:
            result["status"] = f"probe_failed: robots proxy {type(proxy_error).__name__}"
            return result

    if robots.status_code == 404:
        robots_text = ""
    elif robots.status_code != 200:
        if not proxy or proxy_used:
            result["status"] = f"probe_failed: robots.txt HTTP {robots.status_code}"
            return result
        try:
            robots = await _fetch(client, source_key, config["robots_url"], proxy)
            proxy_used = True
            result["proxy_retried"] = True
        except httpx.HTTPError as exc:
            result["status"] = f"probe_failed: robots proxy {type(exc).__name__}"
            return result
        if robots.status_code == 404:
            robots_text = ""
        elif robots.status_code == 200:
            robots_text = robots.text
        else:
            result["status"] = f"probe_failed: robots.txt HTTP {robots.status_code}"
            return result
    else:
        robots_text = robots.text
    if not all(_robots_allows(robots_text, USER_AGENT, url) for url in urls):
        result["status"] = "skipped: disallowed by robots.txt"
        return result

    async def get_with_fallback(url: str) -> httpx.Response:
        nonlocal proxy_used
        if not _robots_allows(robots_text, USER_AGENT, url):
            raise ValueError("robots.txt disallows requested URL")
        if proxy_used:
            return await _fetch(client, source_key, url, proxy)
        try:
            response = await _fetch(client, source_key, url)
            if response.status_code == 200 or not proxy:
                return response
        except httpx.HTTPError:
            if not proxy:
                raise
        result["proxy_retried"] = True
        proxy_used = True
        return await _fetch(client, source_key, url, proxy)

    try:
        responses = []
        for index, url in enumerate(urls):
            if index:
                await asyncio.sleep(1)
            responses.append(await get_with_fallback(url))
    except httpx.HTTPError as exc:
        result["status"] = (
            f"proxy_failed: {type(exc).__name__}"
            if result["proxy_retried"]
            else f"direct_failed: {type(exc).__name__}; proxy not configured"
        )
        return result

    status_codes = [response.status_code for response in responses]
    result["http_status"] = status_codes[0] if len(status_codes) == 1 else status_codes
    if any(status_code != 200 for status_code in status_codes):
        result["status"] = f"http_error: {status_codes}"
        return result

    try:
        if source_key in {"qbitai", "zhihu_hot"}:
            response = responses[0]
            parsed = feedparser.parse(response.text)
            rows = [
                {
                    "title": item.get("title"),
                    "url": item.get("link"),
                    "published_at": item.get("published") or item.get("updated"),
                }
                for item in parsed.entries
            ]
        elif source_key == "hacker_news":
            ids = responses[0].json()
            if not isinstance(ids, list):
                raise ValueError("topstories response is not a list")
            rows = []
            for index, item_id in enumerate(ids[:10]):
                if index:
                    await asyncio.sleep(1)
                item_response = await get_with_fallback(
                    f"{SOURCE_CONFIGS['hacker_news']['endpoint']}/item/{item_id}.json"
                )
                if item_response.status_code != 200:
                    continue
                item = item_response.json()
                if isinstance(item, dict):
                    rows.append(item)
        elif source_key == "github_releases":
            rows = []
            for response in responses:
                payload = response.json()
                if not isinstance(payload, list):
                    raise ValueError("release response is not a list")
                rows.extend(payload)
        elif source_key == "ai_hot":
            payload = responses[0].json()
            if not isinstance(payload, dict) or payload.get("schemaVersion") != 1:
                raise ValueError("unrecognized AI HOT response schema")
            rows = payload.get("items")
        else:
            payload = responses[0].json()
            if isinstance(payload, list):
                rows = payload
            elif isinstance(payload, dict):
                data = payload.get("data")
                rows = (
                    data.get("realtime")
                    if isinstance(data, dict)
                    else data if isinstance(data, list) else None
                )
            else:
                rows = None

        records = _valid_records(rows, source_key)
        result["parsed_count"] = len(records)
        result["missing_published_at"] = sum(
            record["published_at"] is None for record in records
        )
        result["sample"] = records[0] if records else None
        result["status"] = (
            "ok" if records and not result["missing_published_at"]
            else "partial: publication timestamps unavailable"
            if records
            else "parse_error: zero valid records"
        )
    except (ValueError, TypeError, KeyError, httpx.HTTPError) as exc:
        result["status"] = f"parse_error: {type(exc).__name__}"
    return result


async def probe_failure_recovery() -> dict[str, object]:
    sys.path.insert(0, str(PROJECT_ROOT))
    from dataclasses import replace
    from datetime import timedelta

    from app import database
    from app.sources import SourceCollector, SourceDefinition, SourceResult

    original_settings = database.settings
    with tempfile.TemporaryDirectory(prefix="signal-harbor-probe-") as directory:
        database.settings = replace(
            original_settings,
            database_path=Path(directory) / "probe.sqlite3",
        )
        collector = SourceCollector()
        definition = SourceDefinition(
            "probe-state-machine",
            "Probe state machine",
            "https://probe.example/feed",
            "feed",
            failure_threshold=3,
            cooldown_seconds=30,
        )
        collector.definitions_for = lambda _monitors: [definition]
        try:
            database.initialize_database()
            for _ in range(3):
                database.record_source_health(
                    definition.key,
                    definition.name,
                    succeeded=False,
                    error="synthetic probe failure",
                    failure_threshold=definition.failure_threshold,
                )
            after_threshold = database.list_source_health()[0]

            async def fail_probe(_definition):
                return SourceResult(
                    definition.key,
                    definition.name,
                    [],
                    error="synthetic reprobe failure",
                )

            collector._collect_definition = fail_probe
            skipped = await collector.collect([], force=True)
            skipped_during_cooldown = not skipped

            with database.connection() as connection:
                connection.execute(
                    "UPDATE source_health SET last_attempt_at = ? WHERE source_key = ?",
                    (
                        (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(),
                        definition.key,
                    ),
                )
            failed_reprobe = await collector.collect([], force=True)
            database.record_source_health(
                definition.key,
                definition.name,
                succeeded=not failed_reprobe[0].error,
                error=failed_reprobe[0].error,
                failure_threshold=definition.failure_threshold,
            )
            after_failed_reprobe = database.list_source_health()[0]

            async def succeed_probe(_definition):
                return SourceResult(definition.key, definition.name, [])

            collector._collect_definition = succeed_probe
            with database.connection() as connection:
                connection.execute(
                    "UPDATE source_health SET last_attempt_at = ? WHERE source_key = ?",
                    (
                        (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(),
                        definition.key,
                    ),
                )
            recovered = await collector.collect([])
            database.record_source_health(
                definition.key,
                definition.name,
                succeeded=not recovered[0].error,
                item_count=1,
                failure_threshold=definition.failure_threshold,
            )
            after_recovery = database.list_source_health()[0]
            checks = {
                "disabled_after_three_failures": after_threshold["status"] == "disabled",
                "skipped_during_cooldown_even_when_forced": skipped_during_cooldown,
                "failed_reprobe_remains_disabled": (
                    after_failed_reprobe["status"] == "disabled"
                    and after_failed_reprobe["consecutive_failures"] == 4
                ),
                "success_clears_failures": (
                    after_recovery["status"] == "ok"
                    and after_recovery["consecutive_failures"] == 0
                ),
            }
            return {
                "status": "ok" if all(checks.values()) else "failed",
                "failures_at_threshold": after_threshold["consecutive_failures"],
                **checks,
            }
        finally:
            await collector.close()
            database.settings = original_settings


async def main() -> None:
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(8),
        follow_redirects=False,
        headers=HEADERS,
        trust_env=False,
    ) as client:
        results = await asyncio.gather(
            *(probe_source(client, key, config) for key, config in SOURCES.items())
        )
    for result in results:
        print(json.dumps(result, ensure_ascii=True))
    print(
        json.dumps(
            {"failure_recovery_test": await probe_failure_recovery()},
            ensure_ascii=True,
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
