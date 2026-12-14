from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app import database, notifier, siliconflow, scanner as scanner_module
from app.main import app
from app.scanner import HotspotScanner
from app.sources import (
    DOMESTIC_SOURCE_KEYS,
    STATIC_SOURCES,
    SourceCollector,
    SourceError,
    SourceItem,
    SourceResult,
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
    )

    assert len(items) == 1
    assert items[0].title == "New model update"
    assert items[0].summary == "Release notes are live"
    assert items[0].url == "https://example.com/news/item?id=7"
    assert items[0].published_at == "2026-12-13T10:00:00+00:00"
    assert items[0].source_name == "Fixture feed"


def test_collector_uses_domestic_feeds_and_two_keyword_searches():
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
            "ithome",
            "sspai",
            "infoq-cn",
            "oschina-news",
        }
        assert DOMESTIC_SOURCE_KEYS == {source.key for source in STATIC_SOURCES}
        assert len(definitions) == 6
        keyword_sources = [source for source in definitions if source.key.endswith("-7")]
        assert {source.name.split(" · ")[0] for source in keyword_sources} == {
            "Google News RSS",
            "Bing News RSS",
        }
        assert all("AI+%E7%BC%96%E7%A8%8B" in source.url for source in keyword_sources)

    asyncio.run(run_test())


def test_candidate_groups_match_domestic_keywords_and_keep_search_results():
    matching = SourceItem(
        "ithome",
        "IT之家",
        "AI 编程工具发布更新",
        "https://ithome.example/match",
        "开发者可用。",
        "2026-12-13T10:00:00+00:00",
        "IT之家",
        False,
    )
    unrelated = SourceItem(
        "ithome",
        "IT之家",
        "手机新品发布",
        "https://ithome.example/unrelated",
        "与监控主题无关。",
        "2026-12-13T11:00:00+00:00",
        "IT之家",
        False,
    )
    searched = SourceItem(
        "google-news-rss-4",
        "Google News RSS · AI 编程",
        "AI coding release",
        "https://news.example/release",
        "English-language result.",
        "2026-12-13T12:00:00+00:00",
        "Publisher",
        False,
    )

    groups = HotspotScanner._candidate_groups(
        4,
        "AI 编程",
        [
            SourceResult("ithome", "IT之家", [matching, unrelated]),
            SourceResult("google-news-rss-4", "Google News RSS", [searched]),
        ],
    )

    assert {item.url for group in groups for item in group} == {
        "https://ithome.example/match",
        "https://news.example/release",
    }


def test_remove_source_states_clears_only_retired_sources(temporary_database):
    database.record_source_state("retired", "Old source", "ok", item_count=1)
    database.record_source_state("current", "Current source", "ok", item_count=2)

    database.remove_source_states({"retired"})

    assert [source["source_key"] for source in database.list_source_states()] == [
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
    assert result[1]["rationale"] == "独立发布方不足两家，暂不能视为多源佐证。"
    assert sent_request["url"] == "https://api.siliconflow.cn/v1/chat/completions"
    assert sent_request["headers"]["Authorization"] == "Bearer test-key"
    assert sent_request["json"]["model"] == "deepseek-ai/DeepSeek-V4-Flash"
    assert sent_request["json"]["response_format"] == {"type": "json_object"}
    assert sent_request["json"]["stream"] is False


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

        async def collect(_monitors):
            return [
                SourceResult(
                    "google-news-rss-1",
                    "News one",
                    [
                        SourceItem(
                            "google-news-rss-1",
                            "News one",
                            "AI coding release",
                            "https://first.example/story",
                            "The release is now available.",
                            "2026-12-13T10:00:00+00:00",
                            "First publisher",
                            False,
                        )
                    ],
                ),
                SourceResult(
                    "bing-news-rss-1",
                    "News two",
                    [
                        SourceItem(
                            "bing-news-rss-1",
                            "News two",
                            "AI coding release",
                            "https://second.example/story",
                            "Independent coverage confirms the release.",
                            "2026-12-13T10:10:00+00:00",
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
            assert overview.json()["siliconflow_configured"] is False
            assert overview.json()["smtp_configured"] is False
            sources = overview.json()["sources"]
            assert {source["source_key"] for source in sources[:4]} == {
                "ithome",
                "sspai",
                "infoq-cn",
                "oschina-news",
            }
            assert all(source["status"] == "pending" for source in sources)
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
                assessment_reason="Test",
                source_names=["Test source"],
                publisher_names=["Test publisher"],
                evidence_urls=["https://example.com/api-notification-test"],
                matched_queries=["test"],
            )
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
