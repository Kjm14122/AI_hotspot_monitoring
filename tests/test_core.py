from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app import database, notifier, siliconflow, scanner as scanner_module
from app import sources as sources_module
from app.database import matches_query
from app.main import app
from app.scanner import HotspotScanner
from app.sources import (
    DOMESTIC_SOURCE_KEYS,
    STATIC_SOURCES,
    SourceCollector,
    SourceDefinition,
    SourceError,
    SourceItem,
    SourceResult,
    RobotsPolicy,
    is_fresh,
)


@pytest.fixture
def temporary_database(monkeypatch: pytest.MonkeyPatch, tmp_path):
    monkeypatch.setattr(
        database,
        "settings",
        replace(database.settings, database_path=tmp_path / "signal-harbor.sqlite3"),
    )
    database.initialize_database()
    return tmp_path / "signal-harbor.sqlite3"


@pytest.fixture(autouse=True)
def prevent_live_query_expansion_during_unit_tests(
    monkeypatch: pytest.MonkeyPatch,
):
    async def no_expansions(_queries):
        return {}

    monkeypatch.setattr(scanner_module, "expand_queries", no_expansions)


def test_feed_parser_keeps_provenance_and_strips_markup():
    xml = """<?xml version="1.0"?>
    <rss version="2.0"><channel><title>Fixture</title><item>
      <title>New model update</title>
      <link>https://example.com/news/item?id=7&amp;utm_source=feed#section</link>
      <description><![CDATA[Release <b>notes</b> are live]]></description>
      <pubDate>Sun, 13 Dec 2026 10:00:00 GMT</pubDate>
    </item></channel></rss>"""
    from app.sources import SourceDefinition

    items = SourceCollector._parse_feed(
        xml,
        SourceDefinition("fixture", "Fixture feed", "https://example.com/feed", "feed"),
        now=datetime(2026, 12, 14, 12, tzinfo=timezone.utc),
    )

    assert len(items) == 1
    assert items[0].title == "New model update"
    assert items[0].summary == "Release notes are live"
    assert items[0].url == "https://example.com/news/item?id=7"
    assert items[0].published_at == "2026-12-13T10:00:00+00:00"
    assert items[0].source_name == "Fixture feed"


def test_feed_parser_parses_iso_dates_and_discards_items_older_than_72_hours():
    now = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
    xml = """<?xml version="1.0"?>
    <rss version="2.0"><channel>
      <item>
        <title>Fresh Codex release</title>
        <link>https://example.com/fresh</link>
        <pubDate>2026-12-14T12:00:00Z</pubDate>
      </item>
      <item>
        <title>Old Codex release</title>
        <link>https://example.com/old</link>
        <pubDate>2026-12-12T11:59:59Z</pubDate>
      </item>
      <item>
        <title>Undated Codex discussion</title>
        <link>https://example.com/undated</link>
      </item>
    </channel></rss>"""
    definition = SourceDefinition(
        "fixture",
        "Fixture",
        "https://example.com/feed",
        "feed",
    )

    items = SourceCollector._parse_feed(xml, definition, now=now)

    assert [item.title for item in items] == [
        "Fresh Codex release",
        "Undated Codex discussion",
    ]
    assert items[0].published_at == "2026-12-14T12:00:00+00:00"


def test_query_matching_handles_reordered_model_name_and_version_tokens():
    assert matches_query("codex 5.3", "Introducing GPT-5.3-Codex")
    assert matches_query("AI 编程", "最新 AI 编程工具")
    assert not matches_query("codex 5.3", "Codex 5.2 release")


def test_collector_uses_configured_sources_and_skips_disabled_source(
    temporary_database,
):
    async def run_test():
        collector = SourceCollector()
        definitions = []

        async def collect_definition(definition):
            definitions.append(definition)
            return SourceResult(definition.key, definition.name, [])

        collector._collect_definition = collect_definition
        try:
            await collector.collect([{"id": 7, "query": "AI 编程"}])
        finally:
            await collector.close()

        assert {source.key for source in STATIC_SOURCES} == {
            "openai-news",
            "baidu-hot",
            "ithome",
            "infoq-cn",
            "oschina-news",
            "github_releases",
            "hacker_news",
            "qbitai",
            "ai_hot",
            "zhihu_hot",
            "weibo_hot",
        }
        assert DOMESTIC_SOURCE_KEYS == {
            source.key
            for source in STATIC_SOURCES
            if source.key not in {"openai-news", "github_releases", "hacker_news"}
        }
        assert len(definitions) == 9
        assert "zhihu_hot" not in {source.key for source in definitions}
        assert "github_releases" not in {source.key for source in definitions}
        assert {
            source.key: source.poll_interval_minutes
            for source in definitions
            if source.key in {"openai-news", "baidu-hot", "ithome", "hacker_news"}
        } == {
            "openai-news": 30,
            "baidu-hot": 15,
            "ithome": 60,
            "hacker_news": 15,
        }

    asyncio.run(run_test())


def test_baidu_hotlist_parser_extracts_unique_ranked_entries():
    definition = SourceDefinition(
        "baidu-hot",
        "百度热搜",
        "https://top.baidu.com/api/board?platform=wise&tab=realtime",
        "baidu_json",
    )
    payload = {
        "success": True,
        "data": {
            "cards": [
                {
                    "content": [
                        [
                            {
                                "word": "AI模型更新",
                                "url": "https://m.baidu.com/s?word=AI%E6%A8%A1%E5%9E%8B",
                                "isTop": True,
                            },
                            {
                                "word": "AI模型更新",
                                "url": "https://m.baidu.com/s?word=AI%E6%A8%A1%E5%9E%8B",
                            },
                        ]
                    ]
                }
            ]
        },
    }

    items = SourceCollector._parse_baidu_hotlist(payload, definition)

    assert len(items) == 1
    assert items[0].title == "AI模型更新"
    assert items[0].publisher == "百度热搜"
    assert "第 1 位" in items[0].summary
    assert items[0].hotlist_rank == 1


def test_six_added_source_parsers_extract_items_and_keep_unknown_weibo_time():
    now = datetime.now(timezone.utc)
    definitions = {
        key: SourceDefinition(key, key, f"https://{key}.example/feed", kind)
        for key, kind in (
            ("github_releases", "github_releases"),
            ("hacker_news", "hacker_news"),
            ("qbitai", "feed"),
            ("ai_hot", "ai_hot"),
            ("zhihu_hot", "feed"),
            ("weibo_hot", "weibo_hot"),
        )
    }
    release = SourceCollector._parse_github_releases(
        [
            {
                "name": "v1.2",
                "html_url": "https://github.com/org/project/releases/tag/v1.2",
                "published_at": now.isoformat(),
            }
        ],
        definitions["github_releases"],
        "org/project",
    )
    hn = SourceCollector._parse_hacker_news(
        [
            {
                "objectID": "123",
                "title": "New AI research",
                "created_at": now.isoformat(),
                "points": 42,
                "num_comments": 8,
                "url": "https://example.com/research",
            }
        ],
        definitions["hacker_news"],
        now=now,
    )
    feed = f"""<rss version="2.0"><channel><item>
      <title>New AI research</title>
      <link>https://feed.example/story</link>
      <pubDate>{now.strftime("%a, %d %b %Y %H:%M:%S GMT")}</pubDate>
    </item></channel></rss>"""
    qbitai = SourceCollector._parse_feed(feed, definitions["qbitai"], now=now)
    zhihu = SourceCollector._parse_feed(feed, definitions["zhihu_hot"], now=now)
    ai_hot = SourceCollector._parse_ai_hot(
        {
            "schemaVersion": 1,
            "items": [
                {
                    "title": "New AI research",
                    "links": {"original": "https://publisher.example/story"},
                    "publishedAt": now.isoformat(),
                    "source": {"name": "Publisher"},
                }
            ],
        },
        definitions["ai_hot"],
    )
    weibo = SourceCollector._parse_weibo_hot(
        {
            "code": 200,
            "data": [
                {
                    "title": "AI 热搜",
                    "url": "https://s.weibo.com/weibo?q=AI",
                    "hot": "13.2万",
                }
            ],
        },
        definitions["weibo_hot"],
    )

    assert {
        "github_releases": len(release),
        "hacker_news": len(hn),
        "qbitai": len(qbitai),
        "ai_hot": len(ai_hot),
        "zhihu_hot": len(zhihu),
        "weibo_hot": len(weibo),
    } == {
        "github_releases": 1,
        "hacker_news": 1,
        "qbitai": 1,
        "ai_hot": 1,
        "zhihu_hot": 1,
        "weibo_hot": 1,
    }
    assert weibo[0].hot_value == 132_000
    assert weibo[0].published_at is None


def test_ai_hot_http_success_with_zero_items_is_reported_as_failure():
    async def run_test():
        collector = SourceCollector()
        definition = SourceDefinition(
            "ai_hot",
            "AI HOT",
            "https://aihot.example/api",
            "ai_hot",
            max_attempts=1,
        )

        async def get_public_url(_url: str, *, definition=None):
            return httpx.Response(200, json={"schemaVersion": 1, "items": []})

        collector._get_public_url = get_public_url
        try:
            result = await collector._collect_definition(definition)
        finally:
            await collector.close()

        assert result.items == []
        assert "no valid items" in result.error

    asyncio.run(run_test())


def test_new_source_configuration_uses_requested_defaults_and_zhihu_is_disabled():
    definitions = {
        item.key: item for item in SourceCollector.definitions_for([])
    }
    keys = {
        "github_releases",
        "hacker_news",
        "qbitai",
        "ai_hot",
        "zhihu_hot",
        "weibo_hot",
    }

    assert keys <= definitions.keys()
    for key in keys:
        assert definitions[key].enabled is (
            key not in {"zhihu_hot", "github_releases"}
        )
        assert definitions[key].failure_threshold == 3
        assert definitions[key].cooldown_seconds == 3600
        assert definitions[key].proxy is None
    assert definitions["zhihu_hot"].enabled is False
    assert definitions["github_releases"].enabled is False
    assert definitions["github_releases"].repositories == (
        "huggingface/transformers",
        "vllm-project/vllm",
        "ollama/ollama",
        "langchain-ai/langchain",
        "openai/openai-python",
    )
    overridden = SourceCollector._apply_source_config(
        definitions["qbitai"],
        {
            "enabled": False,
            "failure_threshold": 2,
            "cooldown_seconds": 30,
            "timeout_seconds": 3,
        },
    )
    assert not overridden.enabled
    assert overridden.failure_threshold == 2
    assert overridden.cooldown_seconds == 30
    assert overridden.timeout_seconds == 3


def test_source_proxy_config_is_used_for_robots_and_content_requests(
    monkeypatch: pytest.MonkeyPatch,
):
    async def run_test():
        proxy = "http://proxy-user:proxy-secret@proxy.example:8080"
        monkeypatch.setenv("SOURCE_WEIBO_HOT_PROXY", proxy)
        requested: list[tuple[str, float]] = []
        client_options: list[dict[str, object]] = []

        class FakeClient:
            async def get(self, url: str, *, timeout: float):
                requested.append((url, timeout))
                text = "User-agent: *\nAllow: /\n" if url.endswith("/robots.txt") else "ok"
                return httpx.Response(
                    200,
                    text=text,
                    request=httpx.Request("GET", url),
                )

            async def aclose(self):
                return None

        collector = SourceCollector()

        def fake_client(**options):
            client_options.append(options)
            return FakeClient()

        monkeypatch.setattr(sources_module.httpx, "AsyncClient", fake_client)
        definition = SourceCollector._apply_source_config(
            SourceDefinition(
                "weibo_hot",
                "微博热搜",
                "https://v2.xxapi.cn/api/weibohot",
                "html",
            ),
            {"timeout_seconds": 10},
        )
        try:
            response = await collector._get_public_url(
                definition.url,
                definition=definition,
            )
            assert response.text == "ok"
        finally:
            await collector.close()

        assert client_options[0]["proxy"] == proxy
        assert [url for url, _ in requested] == [
            "https://v2.xxapi.cn/robots.txt",
            definition.url,
        ]
        assert all(timeout == 10 for _, timeout in requested)

    asyncio.run(run_test())


def test_json_api_does_not_fetch_robots_txt():
    async def run_test():
        requests: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(str(request.url))
            return httpx.Response(200, json={"schemaVersion": 1, "items": [{}]})

        collector = SourceCollector()
        await collector._client.aclose()
        collector._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        definition = SourceDefinition(
            "ai_hot",
            "AI HOT",
            "https://aihot.news/api/v1/items",
            "ai_hot",
        )
        try:
            response = await collector._get_public_url(
                definition.url,
                definition=definition,
            )
            assert response.status_code == 200
            assert requests == [definition.url]
        finally:
            await collector.close()

    asyncio.run(run_test())


def test_ai_hot_retries_406_with_json_headers(monkeypatch: pytest.MonkeyPatch):
    async def run_test():
        collector = SourceCollector()
        requests: list[tuple[str, dict[str, str] | None]] = []

        async def request_after_delay(
            host: str,
            url: str,
            delay: float = 10,
            *,
            definition=None,
            headers: dict[str, str] | None = None,
        ) -> httpx.Response:
            requests.append((url, headers))
            if len(requests) == 1:
                return httpx.Response(
                    406,
                    text="unsupported accept",
                    request=httpx.Request("GET", url),
                )
            return httpx.Response(
                200,
                json={"schemaVersion": 1, "items": []},
                request=httpx.Request("GET", url),
            )

        monkeypatch.setattr(collector, "_request_after_delay", request_after_delay)
        definition = SourceDefinition(
            "ai_hot",
            "AI HOT",
            "https://aihot.news/api/v1/items",
            "ai_hot",
        )
        expected_user_agent = collector._user_agent()
        try:
            response = await collector._get_public_url(
                definition.url,
                definition=definition,
            )
        finally:
            await collector.close()

        assert response.status_code == 200
        assert requests == [
            (definition.url, None),
            (
                definition.url,
                {
                    "User-Agent": expected_user_agent,
                    "Accept": "application/json",
                },
            ),
        ]

    asyncio.run(run_test())


def test_ai_hot_final_406_reports_url_and_response_prefix(
    monkeypatch: pytest.MonkeyPatch,
):
    async def run_test():
        collector = SourceCollector()
        response_body = "x" * 250

        async def request_after_delay(*_args, **_kwargs) -> httpx.Response:
            return httpx.Response(
                406,
                text=response_body,
                request=httpx.Request(
                    "GET",
                    "https://aihot.news/api/v1/items",
                ),
            )

        monkeypatch.setattr(collector, "_request_after_delay", request_after_delay)
        definition = SourceDefinition(
            "ai_hot",
            "AI HOT",
            "https://aihot.news/api/v1/items",
            "ai_hot",
        )
        try:
            with pytest.raises(SourceError) as error:
                await collector._get_public_url(
                    definition.url,
                    definition=definition,
                )
        finally:
            await collector.close()

        assert definition.url in str(error.value)
        assert response_body[:200] in str(error.value)
        assert len(str(error.value).split("response=", 1)[1]) == 200

    asyncio.run(run_test())


def test_source_failure_is_isolated_and_proxy_credentials_are_redacted(
    temporary_database,
    caplog: pytest.LogCaptureFixture,
):
    async def run_test():
        collector = SourceCollector()
        failing = SourceDefinition(
            "failing",
            "Failing source",
            "https://failing.example/feed",
            "feed",
            max_attempts=1,
        )
        working = SourceDefinition(
            "working",
            "Working source",
            "https://working.example/feed",
            "feed",
            max_attempts=1,
        )
        collector.definitions_for = lambda _monitors: [failing, working]

        async def get_public_url(url: str, *, definition=None):
            if definition and definition.key == "failing":
                raise httpx.ConnectError(
                    "connection failed via https://proxy-user:proxy-secret@proxy.example"
                )
            return httpx.Response(
                200,
                text="""<rss version="2.0"><channel><item>
                  <title>Working result</title>
                  <link>https://working.example/story</link>
                </item></channel></rss>""",
            )

        collector._get_public_url = get_public_url
        try:
            results = await collector.collect([], force=True)
        finally:
            await collector.close()

        by_key = {result.source_key: result for result in results}
        assert by_key["failing"].error
        assert by_key["working"].items[0].title == "Working result"
        assert "proxy-user:proxy-secret" not in by_key["failing"].error
        assert "proxy-user:proxy-secret" not in caplog.text

    asyncio.run(run_test())


def test_disabled_source_cooldown_cannot_be_bypassed_by_force(
    temporary_database,
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level("INFO")

    async def run_test():
        collector = SourceCollector()
        definition = SourceDefinition(
            "cooldown-fixture",
            "Cooldown fixture",
            "https://cooldown.example/feed",
            "feed",
            cooldown_seconds=3600,
        )
        collector.definitions_for = lambda _monitors: [definition]
        for _ in range(3):
            database.record_source_health(
                definition.key,
                definition.name,
                succeeded=False,
                error="fixture unavailable",
                failure_threshold=3,
            )
        with database.connection() as conn:
            conn.execute(
                "UPDATE source_health SET status = 'error' WHERE source_key = ?",
                (definition.key,),
            )
        called = False

        async def collect_definition(_definition):
            nonlocal called
            called = True
            return SourceResult(definition.key, definition.name, [])

        collector._collect_definition = collect_definition
        try:
            results = await collector.collect([], force=True)
            assert results == []
            assert called is False
            assert "cooldown_remaining_seconds=" in caplog.text

            with database.connection() as conn:
                conn.execute(
                    "UPDATE source_health SET last_attempt_at = ? WHERE source_key = ?",
                    (
                        (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
                        definition.key,
                    ),
                )
            results = await collector.collect([])
            assert len(results) == 1
            assert called is True
            database.record_source_health(
                definition.key,
                definition.name,
                succeeded=True,
                item_count=1,
                failure_threshold=3,
            )
            health = database.list_source_health()[0]
            assert health["status"] == "ok"
            assert health["consecutive_failures"] == 0
        finally:
            await collector.close()

    asyncio.run(run_test())


def test_candidate_groups_match_domestic_keywords_and_monitor_specific_items():
    recent = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    matching = SourceItem(
        "ithome",
        "IT之家",
        "AI 编程工具发布更新",
        "https://ithome.example/match",
        "开发者可用。",
        recent,
        "IT之家",
        False,
    )
    unrelated = SourceItem(
        "ithome",
        "IT之家",
        "手机新品发布",
        "https://ithome.example/unrelated",
        "与监控主题无关。",
        recent,
        "IT之家",
        False,
    )
    searched = SourceItem(
        "monitor-search-4",
        "Monitor search · AI 编程",
        "AI 编程工具发布更新",
        "https://news.example/release",
        "English-language result.",
        recent,
        "Publisher",
        False,
    )

    groups = HotspotScanner._candidate_groups(
        4,
        "AI 编程",
        [
            SourceResult("ithome", "IT之家", [matching, unrelated]),
            SourceResult("monitor-search-4", "Monitor search", [searched]),
        ],
    )

    assert {item.url for group in groups for item in group} == {
        "https://ithome.example/match",
        "https://news.example/release",
    }


def test_candidate_groups_match_expanded_query_without_literal_original_terms():
    expanded_match = SourceItem(
        "ai_hot",
        "AI HOT",
        "OpenAI introduces GPT-5.3-Codex for software engineering",
        "https://news.example/codex",
        "A new coding agent model is released.",
        None,
        "OpenAI",
        False,
    )
    unrelated = SourceItem(
        "ai_hot",
        "AI HOT",
        "Apple unveils the latest iPhone model",
        "https://news.example/iphone",
        "The phone adds a camera sensor.",
        None,
        "Apple",
        False,
    )

    groups = HotspotScanner._candidate_groups(
        1,
        "AI 编程代理",
        [SourceResult("ai_hot", "AI HOT", [expanded_match, unrelated])],
        expanded_queries=["GPT-5.3-Codex"],
    )

    assert [group[0].url for group in groups] == ["https://news.example/codex"]


def test_candidate_groups_match_codex_version_on_official_feed():
    published_at = datetime.now(timezone.utc).isoformat()
    official = SourceItem(
        "openai-news",
        "OpenAI News",
        "Introducing GPT-5.3-Codex",
        "https://openai.com/index/introducing-gpt-5-3-codex/",
        "GPT-5.3-Codex is a new coding model.",
        published_at,
        "OpenAI",
        True,
    )

    groups = HotspotScanner._candidate_groups(
        7,
        "codex 5.3",
        [SourceResult("openai-news", "OpenAI News", [official])],
    )

    assert len(groups) == 1
    assert groups[0][0].title == "Introducing GPT-5.3-Codex"


def test_freshness_filter_keeps_undated_items_and_discards_stale_publication():
    now = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)

    assert is_fresh("2026-12-12T12:00:00+00:00", now=now)
    assert not is_fresh("2026-12-12T11:59:59+00:00", now=now)


def test_remove_source_states_clears_only_retired_sources(temporary_database):
    database.record_source_state("retired", "Old source", "ok", item_count=1)
    database.record_source_state("current", "Current source", "ok", item_count=2)

    database.remove_source_states({"retired"})

    assert [source["source_key"] for source in database.list_source_states()] == [
        "current"
    ]


def test_removed_search_source_prefixes_are_cleared_from_health_and_state(
    temporary_database,
):
    retired_keys = ("google-news-rss-4", "bing-news-rss-4")
    for key in (*retired_keys, "current"):
        database.record_source_state(key, key, "error", error="old state")
        database.record_source_health(
            key,
            key,
            succeeded=False,
            error="old health",
        )

    prefixes = ("google-news-rss-", "bing-news-rss-")
    database.remove_source_states_by_prefixes(prefixes)
    database.remove_source_health_by_prefixes(prefixes)

    assert [item["source_key"] for item in database.list_source_states()] == [
        "current"
    ]
    assert [item["source_key"] for item in database.list_source_health()] == [
        "current"
    ]


def test_robots_disallow_prevents_page_request():
    async def run_test():
        requests: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(str(request.url))
            return httpx.Response(200, text="unexpected")

        collector = SourceCollector()
        await collector._client.aclose()
        collector._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        from urllib.robotparser import RobotFileParser

        robots = RobotFileParser()
        robots.parse(["User-agent: *", "Disallow: /private"])
        collector._robots["example.com"] = robots
        try:
            with pytest.raises(SourceError, match="robots.txt disallows"):
                await collector._get_public_url("https://example.com/private/story")
            assert requests == []
        finally:
            await collector.close()

    asyncio.run(run_test())


def test_robots_allow_wildcard_json_path_overrides_general_disallow():
    policy = RobotsPolicy(
        [
            "User-agent: *",
            "Disallow: /",
            "Allow: /*.json$",
        ]
    )

    assert policy.can_fetch(
        "SignalHarbor/0.1",
        "https://hacker-news.firebaseio.com/v0/item/123.json",
    )
    assert not policy.can_fetch(
        "SignalHarbor/0.1",
        "https://hacker-news.firebaseio.com/v0/private",
    )


def test_oschina_metrics_are_mapped_and_cached():
    async def run_test():
        requests: list[str] = []
        collector = SourceCollector()

        async def get_public_url(
            url: str,
            *,
            definition: SourceDefinition | None = None,
        ) -> httpx.Response:
            requests.append(url)
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": {
                        "viewCount": 4465,
                        "voteCount": 1,
                        "collectCount": 2,
                        "commentCount": 0,
                    },
                },
            )

        collector._get_public_url = get_public_url
        try:
            metrics = await collector.fetch_oschina_metrics(
                "https://www.oschina.net/news/504301/example"
            )
            cached_metrics = await collector.fetch_oschina_metrics(
                "https://www.oschina.net/news/504301/example"
            )

            assert metrics == {
                "views": 4465,
                "likes": 1,
                "favorites": 2,
                "comments": 0,
            }
            assert cached_metrics == metrics
            assert len(requests) == 1
            assert parse_qs(urlsplit(requests[0]).query) == {"id": ["504301"]}
        finally:
            await collector.close()

    asyncio.run(run_test())


def test_oschina_metrics_reject_non_article_urls():
    async def run_test():
        collector = SourceCollector()
        try:
            with pytest.raises(SourceError, match="OSChina article URL"):
                await collector.fetch_oschina_metrics("https://example.com/news/1")
        finally:
            await collector.close()

    asyncio.run(run_test())


def test_candidate_payload_preserves_favorites_and_engagement_counts():
    item = SourceItem(
        "oschina-news",
        "开源中国",
        "AI 编程工具更新",
        "https://www.oschina.net/news/504301/example",
        "文章摘要",
        None,
        "开源中国",
        False,
        views=4465,
        likes=1,
        favorites=2,
    )

    candidate = HotspotScanner._candidate_payload(1, "AI 编程", [item])

    assert candidate["sources"][0]["views"] == 4465
    assert candidate["sources"][0]["likes"] == 1
    assert candidate["sources"][0]["favorites"] == 2


def test_scan_persists_oschina_engagement_metrics(
    temporary_database,
    monkeypatch: pytest.MonkeyPatch,
):
    async def run_test():
        database.add_monitor("AI 编程", "topic")
        requested_urls: list[str] = []

        async def collect(_monitors, *, force=False):
            return [
                SourceResult(
                    "oschina-news",
                    "开源中国",
                    [
                        SourceItem(
                            "oschina-news",
                            "开源中国",
                            "AI 编程工具更新",
                            "https://www.oschina.net/news/504301/example",
                            "新工具已发布。",
                            datetime.now(timezone.utc).isoformat(),
                            "开源中国",
                            False,
                        )
                    ],
                )
            ]

        async def assess(_candidates):
            assert _candidates[0]["expanded_queries"] == ["AI 编程工具"]
            return {
                1: {
                    "relevant": True,
                    "relevance_score": 0.9,
                    "confidence_score": 0.7,
                    "evidence_status": "unverified",
                    "importance_level": "medium",
                    "summary": "AI 编程工具更新。",
                    "rationale": "单一来源。",
                }
            }

        async def fetch_metrics(url):
            requested_urls.append(url)
            return {"views": 4465, "likes": 1, "favorites": 2}

        monkeypatch.setattr(scanner_module, "assess_candidates", assess)
        monkeypatch.setattr(
            scanner_module,
            "expand_queries",
            lambda _queries: asyncio.sleep(0, result={1: ["AI 编程工具"]}),
        )
        scanner = HotspotScanner()
        scanner.collector.collect = collect
        scanner.collector.fetch_oschina_metrics = fetch_metrics
        try:
            await scanner.scan_all()
        finally:
            await scanner.close()

        story = database.list_stories()[0]
        popularity = story["source_popularity"][0]
        assert requested_urls == [
            "https://www.oschina.net/news/504301/example"
        ]
        assert popularity["views"] == 4465
        assert popularity["likes"] == 1
        assert popularity["favorites"] == 2
        assert story["heat_data_available"] == 1
        assert story["heat_level"] == 2

    asyncio.run(run_test())


def test_scan_backfills_oschina_metrics_for_saved_stories(
    temporary_database,
):
    database.upsert_story(
        unique_key="https://www.oschina.net/news/504286",
        title="phimint 发布 AI 编程更新",
        url="https://www.oschina.net/news/504286",
        summary="更新摘要。",
        published_at=datetime.now(timezone.utc).isoformat(),
        relevance_score=0.9,
        confidence_score=0.7,
        evidence_status="unverified",
        assessment_reason="单一来源。",
        source_names=["开源中国"],
        publisher_names=["开源中国"],
        evidence_urls=["https://www.oschina.net/news/504286"],
        matched_queries=["AI 编程"],
    )

    async def run_test():
        scanner = HotspotScanner()
        requested_urls: list[str] = []

        async def collect(_monitors, *, force=False):
            return []

        async def fetch_metrics(url):
            requested_urls.append(url)
            return {"views": 4465, "likes": 1, "favorites": 2}

        scanner.collector.collect = collect
        scanner.collector.fetch_oschina_metrics = fetch_metrics
        try:
            await scanner.scan_all()
        finally:
            await scanner.close()

        story = database.list_stories()[0]
        popularity = story["source_popularity"][0]
        assert requested_urls == ["https://www.oschina.net/news/504286"]
        assert popularity["views"] == 4465
        assert popularity["likes"] == 1
        assert popularity["favorites"] == 2
        assert story["heat_data_available"] == 1
        assert story["heat_score"] > 0

    asyncio.run(run_test())


def test_source_health_marks_failure_after_three_attempts_and_recovers(
    temporary_database,
):
    for _ in range(2):
        database.record_source_health(
            "fixture",
            "Fixture",
            succeeded=False,
            error="temporary failure",
            poll_interval_minutes=15,
        )
    health = database.list_source_health()[0]
    assert health["status"] == "retrying"
    assert health["consecutive_failures"] == 2
    assert health["last_success_at"] is None

    database.record_source_health(
        "fixture",
        "Fixture",
        succeeded=False,
        error="still failing",
        poll_interval_minutes=15,
    )
    health = database.list_source_health()[0]
    assert health["status"] == "disabled"
    assert health["consecutive_failures"] == 3

    database.record_source_health(
        "fixture",
        "Fixture",
        succeeded=True,
        item_count=7,
        poll_interval_minutes=15,
    )
    health = database.list_source_health()[0]
    assert health["status"] == "ok"
    assert health["consecutive_failures"] == 0
    assert health["item_count"] == 7
    assert health["last_success_at"]


def test_source_retry_backoff_is_independent_and_capped():
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    definition = SourceDefinition(
        "fixture",
        "Fixture",
        "https://example.com/feed",
        "feed",
        poll_interval_minutes=15,
    )
    health = {
        "last_attempt_at": (now - timedelta(minutes=29)).isoformat(),
        "consecutive_failures": 1,
    }

    assert not SourceCollector._is_due(definition, health, now)
    health["last_attempt_at"] = (now - timedelta(minutes=30)).isoformat()
    assert SourceCollector._is_due(definition, health, now)
    health["consecutive_failures"] = 20
    health["last_attempt_at"] = (now - timedelta(hours=5, minutes=59)).isoformat()
    assert not SourceCollector._is_due(definition, health, now)
    health["last_attempt_at"] = (now - timedelta(hours=6)).isoformat()
    assert SourceCollector._is_due(definition, health, now)


def test_source_retries_transient_network_failure(monkeypatch: pytest.MonkeyPatch):
    async def run_test():
        collector = SourceCollector()
        calls = 0

        async def get_public_url(_url, *, definition=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise httpx.ReadTimeout("temporary timeout")
            return httpx.Response(
                200,
                text="""<rss version="2.0"><channel><item>
                  <title>Recovered feed item</title>
                  <link>https://example.com/recovered</link>
                </item></channel></rss>""",
            )

        monkeypatch.setattr(collector, "_get_public_url", get_public_url)
        try:
            result = await collector._collect_definition(
                SourceDefinition(
                    "fixture",
                    "Fixture",
                    "https://example.com/feed",
                    "feed",
                    retry_base_seconds=0,
                )
            )
        finally:
            await collector.close()

        assert calls == 2
        assert not result.error
        assert result.items[0].title == "Recovered feed item"

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    asyncio.run(run_test())


def test_story_upsert_deduplicates_normalized_titles_and_merges_sources(
    temporary_database,
):
    base = {
        "summary": "The release is now available.",
        "published_at": "2026-12-13T10:00:00+00:00",
        "relevance_score": 0.8,
        "confidence_score": 0.75,
        "evidence_status": "unverified",
        "assessment_reason": "Single source.",
        "matched_queries": ["AI"],
    }
    story_id, _, is_new = database.upsert_story(
        unique_key="https://first.example/story",
        title="AI：新 模型 4.0",
        url="https://first.example/story",
        source_names=["Source A"],
        publisher_names=["Publisher A"],
        evidence_urls=["https://first.example/story"],
        **base,
    )
    duplicate_id, already_notified, duplicate_is_new = database.upsert_story(
        unique_key="https://second.example/story",
        title="AI 新模型 4-0",
        url="https://second.example/story",
        source_names=["Source B"],
        publisher_names=["Publisher B"],
        evidence_urls=["https://second.example/story"],
        **base,
    )

    stories = database.list_stories()
    assert is_new is True
    assert duplicate_id == story_id
    assert already_notified is False
    assert duplicate_is_new is False
    assert len(stories) == 1
    assert stories[0]["source_names"] == ["Source A", "Source B"]
    assert stories[0]["evidence_urls"] == [
        "https://first.example/story",
        "https://second.example/story",
    ]
    assert database.unread_browser_notification_count() == 1


def test_delete_stale_stories_uses_discovery_and_publication_dates(
    temporary_database,
):
    now = datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc)
    stories = {}
    for key, published_at in (
        ("old-discovery", "2026-12-15T08:00:00+00:00"),
        ("old-publication", "2026-12-08T08:59:59+00:00"),
        ("exact-cutoff", "2026-12-09T09:00:00+00:00"),
        ("recent-undated", None),
        ("recent", "2026-12-15T08:00:00+00:00"),
    ):
        story_id, _, _ = database.upsert_story(
            unique_key=f"https://example.com/{key}",
            title=f"Story {key}",
            url=f"https://example.com/{key}",
            summary="Retention fixture.",
            published_at=published_at,
            relevance_score=0.8,
            confidence_score=0.8,
            evidence_status="unverified",
            assessment_reason="Test.",
            source_names=["Fixture"],
            publisher_names=["Fixture publisher"],
            evidence_urls=[f"https://example.com/{key}"],
            matched_queries=["retention"],
        )
        stories[key] = story_id

    with database.connection() as conn:
        conn.execute(
            "UPDATE stories SET first_seen_at = ? WHERE id = ?",
            (
                "2026-12-09T08:59:59+00:00",
                stories["old-discovery"],
            ),
        )
        conn.execute(
            "UPDATE stories SET first_seen_at = ? WHERE id = ?",
            (
                "2026-12-15T08:00:00+00:00",
                stories["old-publication"],
            ),
        )
        conn.execute(
            "UPDATE stories SET first_seen_at = ? WHERE id = ?",
            (
                "2026-12-15T08:00:00+00:00",
                stories["exact-cutoff"],
            ),
        )
        conn.execute(
            "UPDATE stories SET first_seen_at = ? WHERE id = ?",
            (
                "2026-12-15T08:00:00+00:00",
                stories["recent-undated"],
            ),
        )
        conn.execute(
            "UPDATE stories SET first_seen_at = ? WHERE id = ?",
            ("2026-12-15T08:00:00+00:00", stories["recent"]),
        )

    deleted = database.delete_stale_stories(now=now)

    assert deleted == 2
    remaining_ids = {story["id"] for story in database.list_stories()}
    assert remaining_ids == {
        stories["exact-cutoff"],
        stories["recent-undated"],
        stories["recent"],
    }
    assert database.unread_browser_notification_count() == 3


def test_delete_stale_stories_rejects_nonpositive_retention(
    temporary_database,
):
    with pytest.raises(ValueError, match="at least one"):
        database.delete_stale_stories(retention_days=0)


def test_story_search_heat_importance_filters_sorts_and_paginates(temporary_database):
    base = {
        "summary": "A concise update.",
        "url": "https://example.com/story",
        "relevance_score": 0.8,
        "confidence_score": 0.75,
        "evidence_status": "corroborated",
        "assessment_reason": "Two independent reports.",
        "source_names": ["News"],
        "publisher_names": ["Publisher A", "Publisher B"],
        "evidence_urls": ["https://example.com/story"],
        "matched_queries": ["AI"],
    }
    critical_id, _, _ = database.upsert_story(
        unique_key="https://example.com/critical",
        title="GPT critical update",
        published_at="2026-12-10T10:00:00+00:00",
        importance_level="critical",
        source_popularity=[
            {"source_key": "baidu-hot", "source_name": "百度热搜", "rank": 30},
        ],
        **{
            **base,
            "url": "https://example.com/critical",
            "source_names": ["Source A"],
            "publisher_names": ["Publisher A"],
        },
    )
    newer_id, _, _ = database.upsert_story(
        unique_key="https://example.com/newer",
        title="GPT newer release",
        published_at="2026-12-14T10:00:00+00:00",
        importance_level="high",
        relevance_score=0.95,
        evidence_status="unverified",
        source_names=["Source B"],
        publisher_names=["Publisher C"],
        matched_queries=["AI"],
        evidence_urls=["https://example.com/newer"],
        source_popularity=[
            {"source_key": "baidu-hot", "source_name": "百度热搜", "rank": 1},
        ],
        assessment_reason="One report.",
        summary="A newer update.",
        url="https://example.com/newer",
        confidence_score=0.9,
    )
    with database.connection() as conn:
        conn.execute(
            "UPDATE stories SET first_seen_at = ? WHERE id = ?",
            ("2026-12-15T10:00:00+00:00", critical_id),
        )
        conn.execute(
            "UPDATE stories SET first_seen_at = ? WHERE id = ?",
            ("2026-12-14T10:00:00+00:00", newer_id),
        )
    database.mark_story_notified(critical_id)

    stories, total = database.search_stories(
        {"search": "gpt", "sort_by": "published_at"},
        limit=1,
        offset=0,
    )
    assert total == 2
    assert [story["id"] for story in stories] == [newer_id]

    heat_sorted, heat_total = database.search_stories(
        {"sort_by": "heat_score"},
        limit=10,
        offset=0,
    )
    assert heat_total == 2
    assert [story["id"] for story in heat_sorted] == [newer_id, critical_id]
    assert heat_sorted[0]["heat_level"] == 4
    assert heat_sorted[0]["heat_data_available"] == 1

    relevance_sorted, _ = database.search_stories(
        {"sort_by": "relevance_score"},
        limit=10,
        offset=0,
    )
    assert [story["id"] for story in relevance_sorted] == [newer_id, critical_id]

    importance_sorted, _ = database.search_stories(
        {"sort_by": "importance_level"},
        limit=10,
        offset=0,
    )
    assert [story["id"] for story in importance_sorted] == [critical_id, newer_id]

    discovered_sorted, _ = database.search_stories(
        {"sort_by": "first_seen_at"},
        limit=10,
        offset=0,
    )
    assert [story["id"] for story in discovered_sorted] == [critical_id, newer_id]

    filtered, filtered_total = database.search_stories(
        {"source": "Source A", "importance": "critical", "email_status": "sent"},
        limit=10,
        offset=0,
    )
    assert filtered_total == 1
    assert filtered[0]["id"] == critical_id


def test_calculate_heat_uses_available_signals_and_four_levels():
    hottest, hottest_level, has_metrics = database.calculate_heat(
        [{"source_key": "baidu-hot", "rank": 1}],
        1,
    )
    coldest, coldest_level, no_metrics = database.calculate_heat([], 1)
    interaction_heat, _, interaction_data = database.calculate_heat(
        [{"likes": 100_000, "shares": 5_000, "views": 2_000_000}],
        1,
    )
    moderate_engagement, moderate_level, moderate_data = database.calculate_heat(
        [{"likes": 1, "favorites": 2, "views": 4465}],
        1,
    )

    assert hottest == 80
    assert hottest_level == 4
    assert has_metrics is True
    assert coldest == 0
    assert coldest_level == 1
    assert no_metrics is False
    assert interaction_heat > 0
    assert interaction_data is True
    assert moderate_engagement > 0
    assert moderate_level == 2
    assert moderate_data is True


def test_story_popularity_is_merged_by_source_key(temporary_database):
    story = {
        "unique_key": "https://example.com/ai-update",
        "title": "AI update",
        "url": "https://example.com/ai-update",
        "summary": "Update.",
        "published_at": None,
        "relevance_score": 0.8,
        "confidence_score": 0.7,
        "evidence_status": "unverified",
        "assessment_reason": "Single source.",
        "source_names": ["Baidu"],
        "publisher_names": ["Publisher"],
        "evidence_urls": ["https://example.com/ai-update"],
        "matched_queries": ["AI"],
    }
    database.upsert_story(
        **story,
        source_popularity=[
            {"source_key": "baidu-hot", "source_name": "百度热搜", "rank": 4}
        ],
    )
    database.upsert_story(
        **story,
        source_popularity=[
            {"source_key": "baidu-hot", "source_name": "百度热搜", "rank": 2},
            {"source_key": "weibo_hot", "source_name": "微博热搜", "hot_value": 900},
        ],
    )

    stored = database.list_stories()[0]["source_popularity"]
    by_source = {item["source_key"]: item for item in stored}
    assert by_source["baidu-hot"]["rank"] == 2
    assert by_source["weibo_hot"]["hot_value"] == 900


def test_siliconflow_demotes_uncorroborated_model_claim(monkeypatch: pytest.MonkeyPatch):
    sent_request: dict[str, Any] = {}
    candidate = {
        "candidate_id": 1,
        "query": "AI model",
        "title": "New model",
        "sources": [
            {
                "publisher": "One publisher",
                "url": "https://one.example/story",
                "is_primary": False,
            }
        ],
    }
    response_content = json.dumps(
        {
            "assessments": [
                {
                    "candidate_id": 1,
                    "relevant": True,
                    "relevance_score": 0.9,
                    "confidence_score": 0.95,
                    "evidence_status": "corroborated",
                    "importance_level": "high",
                    "summary": "模型更新",
                    "rationale": "模型认为多源支持",
                }
            ]
        }
    )

    class MockResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": response_content}}]}

    class MockClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, **kwargs):
            sent_request["url"] = url
            sent_request.update(kwargs)
            return MockResponse()

    monkeypatch.setattr(
        siliconflow,
        "settings",
        replace(
            siliconflow.settings,
            siliconflow_api_key="test-key",
            siliconflow_model="deepseek-ai/DeepSeek-V4-Flash",
            siliconflow_base_url="https://api.siliconflow.cn/v1",
        ),
    )
    monkeypatch.setattr(siliconflow.httpx, "AsyncClient", MockClient)

    result = asyncio.run(siliconflow.assess_candidates([candidate]))

    assert result[1]["evidence_status"] == "unverified"
    assert result[1]["importance_level"] == "high"
    assert result[1]["rationale"] == "独立发布方不足两家，暂不能视为多源佐证。"
    assert sent_request["url"] == "https://api.siliconflow.cn/v1/chat/completions"
    assert sent_request["headers"]["Authorization"] == "Bearer test-key"
    assert sent_request["json"]["model"] == "deepseek-ai/DeepSeek-V4-Flash"
    assert sent_request["json"]["response_format"] == {"type": "json_object"}
    assert sent_request["json"]["stream"] is False


def test_siliconflow_query_expansion_validates_and_deduplicates_output(
    monkeypatch: pytest.MonkeyPatch,
):
    async def request_completion(*_args, **_kwargs):
        return json.dumps(
            {
                "queries": [
                    {
                        "query_id": 7,
                        "expanded_queries": [
                            "GPT-5.3-Codex",
                            " GPT-5.3-Codex ",
                            "AI coding agent",
                            "Codex 5.3",
                        ],
                    }
                ]
            }
        )

    monkeypatch.setattr(siliconflow, "_request_completion", request_completion)

    expanded = asyncio.run(
        siliconflow.expand_queries(
            [{"query_id": 7, "query": "Codex 5.3"}]
        )
    )

    assert expanded == {7: ["GPT-5.3-Codex", "AI coding agent"]}


def test_relevance_evaluation_cases_cover_paraphrase_and_false_positive_ranges():
    from tests.evaluate_relevance import evaluate_case, load_cases

    cases = load_cases()
    assert len(cases) >= 5
    assert any(case["expected_relevant"] for case in cases)
    assert any(not case["expected_relevant"] for case in cases)

    for case in cases:
        result = evaluate_case(
            case,
            {
                "relevant": case["expected_relevant"],
                "relevance_score": (
                    case["min_relevance_score"] + case["max_relevance_score"]
                )
                / 2,
            },
        )
        assert result["passed"], case["case_id"]


def test_siliconflow_requires_api_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        siliconflow,
        "settings",
        replace(siliconflow.settings, siliconflow_api_key=""),
    )

    with pytest.raises(siliconflow.SiliconFlowNotConfigured):
        asyncio.run(siliconflow.assess_candidates([{"candidate_id": 1}]))


def test_siliconflow_base_url_rejects_non_official_hosts(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        siliconflow,
        "settings",
        replace(
            siliconflow.settings,
            siliconflow_base_url="https://example.com/v1",
        ),
    )

    with pytest.raises(siliconflow.SiliconFlowError, match="official SiliconFlow"):
        siliconflow._chat_completions_url()


def test_new_story_creates_one_readable_browser_notification(temporary_database):
    story = {
        "unique_key": "https://example.com/new-ai-model",
        "title": "New AI model announced",
        "url": "https://example.com/new-ai-model",
        "summary": "A concise launch summary.",
        "published_at": "2026-12-14T05:00:00+00:00",
        "relevance_score": 0.9,
        "confidence_score": 0.9,
        "evidence_status": "corroborated",
        "assessment_reason": "Two independent reports.",
        "source_names": ["News A", "News B"],
        "publisher_names": ["Publisher A", "Publisher B"],
        "evidence_urls": [
            "https://example.com/new-ai-model",
            "https://other.example/new-ai-model",
        ],
        "matched_queries": ["AI model"],
    }

    story_id, already_notified, is_new = database.upsert_story(**story)
    duplicate_id, duplicate_notified, duplicate_is_new = database.upsert_story(**story)

    assert story_id == duplicate_id
    assert (already_notified, is_new) == (False, True)
    assert (duplicate_notified, duplicate_is_new) == (False, False)
    assert database.unread_browser_notification_count() == 1
    notification = database.list_browser_notifications()[0]
    assert notification["story_id"] == story_id
    assert notification["title"] == "New AI model announced"
    assert notification["unread"] is True
    assert database.mark_browser_notification_read(notification["id"]) is True
    assert database.unread_browser_notification_count() == 0
    assert database.mark_browser_notification_read(notification["id"]) is True


def test_email_delivery_raises_for_partially_refused_recipient(
    monkeypatch: pytest.MonkeyPatch,
):
    class MockSMTP:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def ehlo(self):
            return None

        def starttls(self, **_kwargs):
            return None

        def login(self, *_args):
            return None

        def send_message(self, _message):
            return {"reader@example.com": (550, b"mailbox rejected")}

    monkeypatch.setattr(
        notifier,
        "settings",
        replace(
            notifier.settings,
            smtp_host="smtp.example.com",
            smtp_port=587,
            smtp_username="user",
            smtp_password="password",
            smtp_from="monitor@example.com",
            smtp_starttls=True,
        ),
    )
    monkeypatch.setattr(notifier.smtplib, "SMTP", MockSMTP)

    with pytest.raises(notifier.smtplib.SMTPRecipientsRefused):
        notifier.send_story_email(
            "reader@example.com",
            {
                "title": "Test alert",
                "summary": "Test",
                "evidence_status": "test",
                "assessment_reason": "",
                "source_names": [],
                "evidence_urls": [],
                "matched_queries": [],
                "url": "https://example.com",
            },
        )


def test_scan_sends_a_qualifying_email_only_once(
    temporary_database,
    monkeypatch: pytest.MonkeyPatch,
):
    async def run_test():
        database.add_monitor("AI 编程", "topic")
        database.set_email_recipient("reader@example.com")
        sent: list[tuple[str, dict[str, object]]] = []
        published = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()

        async def collect(_monitors, *, force=False):
            return [
                SourceResult(
                    "qbitai",
                    "QbitAI（量子位）",
                    [
                        SourceItem(
                            "qbitai",
                            "QbitAI（量子位）",
                            "AI 编程工具发布更新",
                            "https://first.example/story",
                            "The release is now available.",
                            published,
                            "First publisher",
                            False,
                        )
                    ],
                ),
                SourceResult(
                    "ai_hot",
                    "AI HOT",
                    [
                        SourceItem(
                            "ai_hot",
                            "AI HOT",
                            "AI 编程工具发布更新",
                            "https://second.example/story",
                            "Independent coverage confirms the release.",
                            published,
                            "Second publisher",
                            False,
                        )
                    ],
                ),
            ]

        async def assess(_candidates):
            return {
                1: {
                    "relevant": True,
                    "relevance_score": 0.91,
                    "confidence_score": 0.88,
                    "evidence_status": "corroborated",
                    "importance_level": "high",
                    "summary": "AI 编程工具更新已发布。",
                    "rationale": "两个独立发布方提供了相符报道。",
                }
            }

        monkeypatch.setattr(scanner_module, "assess_candidates", assess)
        monkeypatch.setattr(
            scanner_module,
            "send_story_email",
            lambda recipient, story: sent.append((recipient, story)),
        )
        scanner = HotspotScanner()
        scanner.collector.collect = collect
        try:
            await scanner.scan_all()
            await scanner.scan_all()
        finally:
            await scanner.close()

        assert len(sent) == 1
        assert sent[0][0] == "reader@example.com"
        stories = database.list_stories()
        assert len(stories) == 1
        assert stories[0]["evidence_status"] == "corroborated"
        assert len(stories[0]["evidence_urls"]) == 2
        assert stories[0]["notified_at"]
        assert database.unread_browser_notification_count() == 1

    asyncio.run(run_test())


def test_dashboard_and_monitor_api_work_without_external_credentials(
    temporary_database,
    monkeypatch: pytest.MonkeyPatch,
):
    async def run_test():
        from app import main as main_module

        monkeypatch.setattr(
            main_module,
            "settings",
            replace(
                main_module.settings,
                siliconflow_api_key="",
                smtp_host="",
                smtp_from="",
            ),
        )
        app.state.scanner = SimpleNamespace(is_running=False)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            page = await client.get("/")
            assert page.status_code == 200
            assert "比热搜早一步" in page.text

            created = await client.post(
                "/api/monitors",
                json={"query": "AI 大模型", "kind": "keyword"},
            )
            assert created.status_code == 201
            assert created.json()["query"] == "AI 大模型"

            duplicate = await client.post(
                "/api/monitors",
                json={"query": "ai 大模型", "kind": "topic"},
            )
            assert duplicate.status_code == 409

            invalid_email = await client.put(
                "/api/settings/email",
                json={"recipient": "not-an-email"},
            )
            assert invalid_email.status_code == 422

            overview = await client.get("/api/overview")
            assert overview.status_code == 200
            assert overview.json()["story_page_size"] == 10
            assert overview.json()["siliconflow_configured"] is False
            assert overview.json()["smtp_configured"] is False
            sources = overview.json()["sources"]
            assert {
                source["source_key"] for source in sources
            } >= {
                "baidu-hot",
                "ithome",
                "infoq-cn",
                "oschina-news",
                "github_releases",
                "hacker_news",
                "qbitai",
                "ai_hot",
                "zhihu_hot",
                "weibo_hot",
            }
            assert all(
                source["status"] == (
                    "disabled"
                    if source["source_key"] in {"zhihu_hot", "github_releases"}
                    else "pending"
                )
                for source in sources
            )
            assert "SILICONFLOW_API_KEY" in (await client.get("/static/app.js")).text

            story_id, _, _ = database.upsert_story(
                unique_key="https://example.com/api-notification-test",
                title="API notification test",
                url="https://example.com/api-notification-test",
                summary="Test notification.",
                published_at=None,
                relevance_score=0.8,
                confidence_score=0.8,
                evidence_status="unverified",
                importance_level="critical",
                assessment_reason="Test",
                source_names=["Test source"],
                publisher_names=["Test publisher"],
                evidence_urls=["https://example.com/api-notification-test"],
                matched_queries=["test"],
            )
            invalid_popularity = await client.get(
                "/api/overview",
                params={"sort_by": "popularity"},
            )
            assert invalid_popularity.status_code == 422
            paginated = await client.get(
                "/api/overview",
                params={
                    "search": "API notification",
                    "sort_by": "importance_level",
                    "page": 1,
                    "page_size": 1,
                    "importance": "critical",
                },
            )
            assert paginated.status_code == 200
            assert paginated.json()["story_total"] == 1
            assert paginated.json()["story_page_count"] == 1
            assert len(paginated.json()["stories"]) == 1
            assert paginated.json()["stories"][0]["importance_level"] == "critical"

            notifications = await client.get("/api/overview")
            notification = notifications.json()["browser_notifications"][0]
            assert notification["story_id"] == story_id
            assert notifications.json()["unread_notification_count"] == 1

            marked = await client.patch(
                f"/api/notifications/{notification['id']}/read"
            )
            assert marked.status_code == 200
            after_read = await client.get("/api/overview")
            assert after_read.json()["unread_notification_count"] == 0

    asyncio.run(run_test())
