from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock, patch

from scripts.collect_hotspots import build_report, collect_report
from app.sources import SourceDefinition, SourceItem, SourceResult


def _definitions() -> list[SourceDefinition]:
    return [
        SourceDefinition(
            "github_releases",
            "GitHub Releases",
            "https://api.github.com",
            "github_releases",
            enabled=False,
        ),
        SourceDefinition(
            "hacker_news",
            "Hacker News",
            "https://hn.algolia.com/api/v1",
            "hacker_news",
        ),
        SourceDefinition(
            "ai_hot",
            "AI HOT",
            "https://aihot.news/api/v1/items",
            "ai_hot",
        ),
        SourceDefinition(
            "oschina-news",
            "开源中国",
            "https://www.oschina.net/news/rss",
            "feed",
            cooldown_seconds=3600,
        ),
        SourceDefinition(
            "qbitai",
            "量子位",
            "https://www.qbitai.com/feed",
            "feed",
        ),
    ]


def _item(source_key: str, source_name: str) -> SourceItem:
    return SourceItem(
        source_key=source_key,
        source_name=source_name,
        title="Example AI release",
        url="https://example.com/release",
        summary="",
        published_at="2026-12-20T05:00:00+00:00",
        publisher=source_name,
        is_primary=False,
    )


def test_report_distinguishes_success_failure_disabled_and_cooldown() -> None:
    now = datetime(2026, 12, 20, 6, 0, tzinfo=timezone.utc)
    definitions = _definitions()
    results = [
        SourceResult(
            "hacker_news",
            "Hacker News",
            [_item("hacker_news", "Hacker News") for _ in range(10)],
        ),
        SourceResult("ai_hot", "AI HOT", [], error="HTTP 406"),
        SourceResult("qbitai", "量子位", [_item("qbitai", "量子位")]),
    ]
    health_rows = [
        {
            "source_key": "oschina-news",
            "status": "disabled",
            "last_attempt_at": (now - timedelta(minutes=5)).isoformat(),
            "error": "temporary source failure",
        }
    ]

    report = build_report(definitions, results, health_rows, now=now)

    states = {
        source["source_key"]: source
        for source in report["source_statuses"]
    }
    assert states["github_releases"]["status_text"] == "已禁用"
    assert states["hacker_news"]["status_text"] == "抓取成功 10 条"
    assert states["ai_hot"]["status_text"] == "抓取失败（HTTP 406）"
    assert states["oschina-news"]["state"] == "cooldown"
    assert states["qbitai"]["status_text"] == "抓取成功 1 条"
    assert report["successful_source_count"] == 2
    assert report["coverage_warning"] is True


def test_three_successful_sources_remove_incomplete_coverage_warning() -> None:
    definitions = [
        SourceDefinition(key, key, f"https://{key}.example/feed", "feed")
        for key in ("qbitai", "hacker_news", "ai_hot")
    ]
    results = [
        SourceResult(key, key, [_item(key, key)])
        for key in ("qbitai", "hacker_news", "ai_hot")
    ]

    report = build_report(
        definitions,
        results,
        [],
        now=datetime(2026, 12, 20, 6, 0, tzinfo=timezone.utc),
    )

    assert report["successful_source_count"] == 3
    assert report["coverage_warning"] is False


def test_skill_runner_uses_shared_source_collector_and_project_configuration() -> None:
    definition = _definitions()[1]
    collector = Mock()
    collector.definitions_for.return_value = [definition]
    collector.collect = AsyncMock(return_value=[
        SourceResult("hacker_news", "Hacker News", [_item("hacker_news", "Hacker News")])
    ])
    collector.close = AsyncMock()

    with (
        patch("scripts.collect_hotspots.database.initialize_database"),
        patch("scripts.collect_hotspots.database.list_source_health", return_value=[]),
        patch("scripts.collect_hotspots.SourceCollector", return_value=collector) as factory,
    ):
        report = asyncio.run(collect_report())

    factory.assert_called_once_with()
    collector.definitions_for.assert_called_once_with([])
    collector.collect.assert_awaited_once_with([], force=True)
    collector.close.assert_awaited_once()
    assert report["source_statuses"][0]["item_count"] == 1
