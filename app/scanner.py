from __future__ import annotations

import asyncio
import logging
import smtplib
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from app import database
from app.config import settings
from app.notifier import EmailNotConfigured, send_story_email
from app.siliconflow import SiliconFlowError, assess_candidates
from app.sources import (
    STATIC_SOURCE_KEYS,
    SourceCollector,
    SourceItem,
    SourceResult,
    is_fresh,
)
from app.database import matches_query, normalized_title

logger = logging.getLogger(__name__)
MAX_CANDIDATES_PER_MONITOR = 18
ALERT_CONFIDENCE_THRESHOLD = 0.8
ALERT_RELEVANCE_THRESHOLD = 0.65
ALERTABLE_EVIDENCE = {"primary_confirmed", "corroborated"}


class HotspotScanner:
    def __init__(self) -> None:
        self.collector = SourceCollector()
        self._scan_lock = asyncio.Lock()
        self._manual_task: asyncio.Task[None] | None = None

    @property
    def is_running(self) -> bool:
        return self._scan_lock.locked()

    async def close(self) -> None:
        if self._manual_task is not None and not self._manual_task.done():
            self._manual_task.cancel()
            try:
                await self._manual_task
            except asyncio.CancelledError:
                pass
        await self.collector.close()

    def start_manual_scan(self) -> bool:
        if self.is_running or (
            self._manual_task is not None and not self._manual_task.done()
        ):
            return False
        self._manual_task = asyncio.create_task(self.scan_all(force=True))
        return True

    async def scan_all(self, *, force: bool = False) -> None:
        async with self._scan_lock:
            started_at = database.utc_now()
            database.update_scan_state("in_progress", started_at=started_at)
            errors: list[str] = []
            monitors = [monitor for monitor in database.list_monitors() if monitor["enabled"]]
            try:
                database.delete_stale_stories()
                source_results = await self.collector.collect(monitors, force=force)
                definitions = {
                    definition.key: definition
                    for definition in self.collector.definitions_for(monitors)
                }
                for result in source_results:
                    definition = definitions[result.source_key]
                    database.record_source_health(
                        result.source_key,
                        result.source_name,
                        succeeded=not result.error,
                        item_count=len(result.items),
                        error=result.error,
                        poll_interval_minutes=definition.poll_interval_minutes,
                    )
                    if result.error:
                        errors.append(result.error)

                for monitor in monitors:
                    monitor_id = int(monitor["id"])
                    query = str(monitor["query"])
                    candidate_groups = self._candidate_groups(
                        monitor_id,
                        query,
                        source_results,
                    )
                    if not candidate_groups:
                        continue

                    candidates = [
                        self._candidate_payload(index, query, items)
                        for index, items in enumerate(
                            candidate_groups[:MAX_CANDIDATES_PER_MONITOR],
                            start=1,
                        )
                    ]
                    try:
                        assessments = await assess_candidates(candidates)
                    except SiliconFlowError as exc:
                        error = f"AI assessment for “{query}” failed: {exc}"
                        errors.append(error)
                        logger.warning("%s", error)
                        continue

                    for candidate in candidates:
                        assessment = assessments.get(candidate["candidate_id"])
                        if assessment is None or not assessment["relevant"]:
                            continue
                        if float(assessment["relevance_score"]) < 0.45:
                            continue

                        evidence = candidate["sources"]
                        first = evidence[0]
                        story_data: dict[str, Any] = {
                            "title": candidate["title"],
                            "url": first["url"],
                            "summary": assessment["summary"],
                            "published_at": candidate["published_at"],
                            "relevance_score": assessment["relevance_score"],
                            "confidence_score": assessment["confidence_score"],
                            "evidence_status": assessment["evidence_status"],
                            "assessment_reason": assessment["rationale"],
                            "source_names": sorted(
                                {str(item["source_name"]) for item in evidence}
                            ),
                            "publisher_names": sorted(
                                {str(item["publisher"]) for item in evidence}
                            ),
                            "evidence_urls": list(
                                dict.fromkeys(str(item["url"]) for item in evidence)
                            ),
                            "matched_queries": [query],
                            "source_popularity": [
                                {
                                    "source_key": str(item["source_key"]),
                                    "source_name": str(item["source_name"]),
                                    **(
                                        {"rank": int(item["hotlist_rank"])}
                                        if item["hotlist_rank"] is not None
                                        else {}
                                    ),
                                    **(
                                        {"hot_value": float(item["hot_value"])}
                                        if item["hot_value"] is not None
                                        else {}
                                    ),
                                }
                                for item in evidence
                                if item["hotlist_rank"] is not None
                                or item["hot_value"] is not None
                            ],
                        }
                        story_id, already_notified, _ = database.upsert_story(
                            unique_key=first["unique_key"],
                            **story_data,
                        )
                        if (
                            already_notified
                            or not self._eligible_for_email(assessment)
                        ):
                            continue
                        recipient = database.get_email_recipient()
                        if not recipient:
                            warning = (
                                f"A qualifying story matched “{query}”, but no recipient "
                                "email is configured."
                            )
                            errors.append(warning)
                            continue
                        try:
                            await asyncio.to_thread(
                                send_story_email,
                                recipient,
                                {**story_data, "id": story_id},
                            )
                        except (
                            EmailNotConfigured,
                            smtplib.SMTPException,
                            OSError,
                            ValueError,
                        ) as exc:
                            error = f"Email delivery failed for “{query}”: {exc}"
                            errors.append(error)
                            logger.warning("%s", error)
                        else:
                            database.mark_story_notified(story_id)

                status = "partial" if errors else "complete"
                database.update_scan_state(status, error="\n".join(errors[:20]))
            except asyncio.CancelledError:
                database.update_scan_state("failed", error="Scan was cancelled.")
                raise

    @staticmethod
    def _candidate_groups(
        monitor_id: int,
        query: str,
        results: list[SourceResult],
    ) -> list[list[SourceItem]]:
        groups: dict[str, list[SourceItem]] = defaultdict(list)
        for result in results:
            if result.error:
                continue
            is_static = result.source_key in STATIC_SOURCE_KEYS
            monitor_suffix = result.source_key.rsplit("-", 1)[-1]
            if not (is_static or monitor_suffix == str(monitor_id)):
                continue
            for item in result.items:
                if item.published_at and not is_fresh(item.published_at):
                    continue
                if is_static and not matches_query(
                    query, f"{item.title} {item.summary}"
                ):
                    continue
                title_key = normalized_title(item.title)
                if title_key:
                    groups[title_key].append(item)
        return sorted(
            groups.values(),
            key=lambda items: (
                max((item.published_at or "" for item in items), default=""),
                len(items),
            ),
            reverse=True,
        )

    @staticmethod
    def _candidate_payload(
        candidate_id: int,
        query: str,
        items: list[SourceItem],
    ) -> dict[str, Any]:
        evidence = [
            {
                "source_key": item.source_key,
                "source_name": item.source_name,
                "publisher": item.publisher,
                "url": item.url,
                "excerpt": item.summary[:1200],
                "is_primary": item.is_primary,
                "unique_key": item.url,
                "hotlist_rank": item.hotlist_rank,
                "hot_value": item.hot_value,
            }
            for item in items
        ]
        published_dates = [item.published_at for item in items if item.published_at]
        return {
            "candidate_id": candidate_id,
            "query": query,
            "title": items[0].title,
            "published_at": min(published_dates) if published_dates else None,
            "sources": evidence,
        }

    @staticmethod
    def _eligible_for_email(assessment: dict[str, Any]) -> bool:
        return (
            assessment["evidence_status"] in ALERTABLE_EVIDENCE
            and float(assessment["confidence_score"]) >= ALERT_CONFIDENCE_THRESHOLD
            and float(assessment["relevance_score"]) >= ALERT_RELEVANCE_THRESHOLD
        )


async def polling_loop(scanner: HotspotScanner) -> None:
    while True:
        monitors = [
            monitor for monitor in database.list_monitors() if monitor["enabled"]
        ]
        definitions = scanner.collector.definitions_for(monitors)
        scheduler_interval = min(
            settings.poll_interval_minutes,
            *(definition.poll_interval_minutes for definition in definitions),
        )
        await asyncio.sleep(scheduler_interval * 60)
        await scanner.scan_all()


def current_time_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
