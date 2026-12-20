#!/usr/bin/env python3
"""Run the project's configured source collector for the Hotspot Monitor skill."""

from __future__ import annotations

import asyncio
import json
import math
import sys
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[4]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app import database
from app.sources import SourceCollector, SourceDefinition, SourceResult


def _parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _source_status(
    definition: SourceDefinition,
    result: SourceResult | None,
    health: dict[str, Any] | None,
    *,
    now: datetime,
) -> dict[str, Any]:
    if not definition.enabled:
        return {
            "source_key": definition.key,
            "source_name": definition.name,
            "state": "disabled",
            "status_text": "已禁用",
            "item_count": 0,
            "error": "",
            "items": [],
        }

    if result is not None:
        if result.error:
            return {
                "source_key": definition.key,
                "source_name": definition.name,
                "state": "failed",
                "status_text": f"抓取失败（{result.error}）",
                "item_count": 0,
                "error": result.error,
                "items": [],
            }
        return {
            "source_key": definition.key,
            "source_name": definition.name,
            "state": "success",
            "status_text": f"抓取成功 {len(result.items)} 条",
            "item_count": len(result.items),
            "error": "",
            "items": [asdict(item) for item in result.items],
        }

    last_attempt = _parse_timestamp((health or {}).get("last_attempt_at"))
    is_cooling = (health or {}).get("status") in {"disabled", "error"}
    if is_cooling and last_attempt is not None:
        retry_at = last_attempt + timedelta(seconds=definition.cooldown_seconds)
        if retry_at > now:
            remaining = math.ceil((retry_at - now).total_seconds())
            return {
                "source_key": definition.key,
                "source_name": definition.name,
                "state": "cooldown",
                "status_text": f"冷却中（约 {remaining} 秒后重试）",
                "item_count": 0,
                "error": str((health or {}).get("error") or ""),
                "items": [],
            }

    reason = "本轮采集器未返回该来源结果"
    return {
        "source_key": definition.key,
        "source_name": definition.name,
        "state": "failed",
        "status_text": f"抓取失败（{reason}）",
        "item_count": 0,
        "error": reason,
        "items": [],
    }


def build_report(
    definitions: list[SourceDefinition],
    results: list[SourceResult],
    health_rows: list[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    current_time = current_time.astimezone(timezone.utc)

    results_by_key = {result.source_key: result for result in results}
    health_by_key = {str(row["source_key"]): row for row in health_rows}
    sources = [
        _source_status(
            definition,
            results_by_key.get(definition.key),
            health_by_key.get(definition.key),
            now=current_time,
        )
        for definition in definitions
    ]
    successful_count = sum(
        source["state"] == "success" and source["item_count"] > 0
        for source in sources
    )
    return {
        "generated_at": current_time.isoformat(timespec="seconds"),
        "successful_source_count": successful_count,
        "coverage_warning": successful_count < 3,
        "source_statuses": sources,
        "items": [
            item
            for source in sources
            if source["state"] == "success"
            for item in source["items"]
        ],
    }


async def collect_report() -> dict[str, Any]:
    database.initialize_database()
    collector = SourceCollector()
    try:
        definitions = collector.definitions_for([])
        health_rows = database.list_source_health()
        results = await collector.collect([], force=True)
        return build_report(definitions, results, health_rows)
    finally:
        await collector.close()


def main() -> int:
    report = asyncio.run(collect_report())
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
