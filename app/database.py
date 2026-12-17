from __future__ import annotations

import json
import math
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from app.config import settings


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalized_title(title: str) -> str:
    return re.sub(r"[\W_]+", "", title.casefold(), flags=re.UNICODE)


def matches_query(query: str, text: str) -> bool:
    normalized_query = normalized_title(query)
    normalized_text = normalized_title(text)
    if not normalized_query or not normalized_text:
        return False
    if normalized_query in normalized_text:
        return True

    query_tokens = re.findall(r"[a-z]+|\d+|[^\W\d_]+", query.casefold())
    text_tokens = re.findall(r"[a-z]+|\d+|[^\W\d_]+", text.casefold())
    return bool(query_tokens) and all(
        any(
            token == query_token
            if query_token.isascii()
            else query_token in token
            for token in text_tokens
        )
        for query_token in query_tokens
    )


@contextmanager
def connection() -> Iterator[sqlite3.Connection]:
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.database_path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()
    finally:
        conn.close()


def initialize_database() -> None:
    with connection() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS monitors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                query TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('keyword', 'topic')),
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_monitors_query
                ON monitors(lower(query));

            CREATE TABLE IF NOT EXISTS stories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                unique_key TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                title_normalized TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                published_at TEXT,
                first_seen_at TEXT NOT NULL,
                relevance_score REAL NOT NULL DEFAULT 0,
                confidence_score REAL NOT NULL DEFAULT 0,
                importance_level TEXT NOT NULL DEFAULT 'medium',
                heat_score INTEGER NOT NULL DEFAULT 0,
                heat_level INTEGER NOT NULL DEFAULT 1,
                heat_data_available INTEGER NOT NULL DEFAULT 0,
                evidence_status TEXT NOT NULL DEFAULT 'needs_review',
                assessment_reason TEXT NOT NULL DEFAULT '',
                source_names TEXT NOT NULL DEFAULT '[]',
                publisher_names TEXT NOT NULL DEFAULT '[]',
                evidence_urls TEXT NOT NULL DEFAULT '[]',
                matched_queries TEXT NOT NULL DEFAULT '[]',
                source_popularity TEXT NOT NULL DEFAULT '[]',
                notified_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_stories_first_seen
                ON stories(first_seen_at DESC);

            CREATE TABLE IF NOT EXISTS source_states (
                source_key TEXT PRIMARY KEY,
                source_name TEXT NOT NULL,
                checked_at TEXT NOT NULL,
                status TEXT NOT NULL,
                item_count INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS source_health (
                source_key TEXT PRIMARY KEY,
                source_name TEXT NOT NULL,
                last_attempt_at TEXT,
                last_success_at TEXT,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                item_count INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                poll_interval_minutes INTEGER NOT NULL DEFAULT 60
            );

            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS scan_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                started_at TEXT,
                completed_at TEXT,
                status TEXT NOT NULL DEFAULT 'idle',
                error TEXT NOT NULL DEFAULT ''
            );
            INSERT OR IGNORE INTO scan_state (id, status) VALUES (1, 'idle');

            CREATE TABLE IF NOT EXISTS browser_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                story_id INTEGER NOT NULL UNIQUE REFERENCES stories(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                read_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_browser_notifications_created
                ON browser_notifications(created_at DESC);
            """
        )
        story_columns = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(stories)").fetchall()
        }
        if "title_normalized" not in story_columns:
            conn.execute(
                "ALTER TABLE stories ADD COLUMN title_normalized TEXT NOT NULL DEFAULT ''"
            )
        if "source_popularity" not in story_columns:
            conn.execute(
                "ALTER TABLE stories ADD COLUMN source_popularity TEXT NOT NULL DEFAULT '[]'"
            )
        for column, definition in (
            ("importance_level", "TEXT NOT NULL DEFAULT 'medium'"),
            ("heat_score", "INTEGER NOT NULL DEFAULT 0"),
            ("heat_level", "INTEGER NOT NULL DEFAULT 1"),
            ("heat_data_available", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in story_columns:
                conn.execute(f"ALTER TABLE stories ADD COLUMN {column} {definition}")
        rows = conn.execute(
            "SELECT id, title FROM stories WHERE title_normalized = ''"
        ).fetchall()
        conn.executemany(
            "UPDATE stories SET title_normalized = ? WHERE id = ?",
            [(normalized_title(str(row["title"])), int(row["id"])) for row in rows],
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_stories_title_normalized
            ON stories(title_normalized)
            """
        )
        heat_rows = conn.execute(
            "SELECT id, publisher_names, source_popularity FROM stories"
        ).fetchall()
        for row in heat_rows:
            heat_score, heat_level, heat_data_available = calculate_heat(
                json.loads(row["source_popularity"]),
                len(json.loads(row["publisher_names"])),
            )
            conn.execute(
                """
                UPDATE stories SET heat_score = ?, heat_level = ?,
                    heat_data_available = ? WHERE id = ?
                """,
                (heat_score, heat_level, int(heat_data_available), row["id"]),
            )


def _dict_rows(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def list_monitors() -> list[dict[str, Any]]:
    with connection() as conn:
        return _dict_rows(
            conn.execute(
                "SELECT id, query, kind, enabled, created_at FROM monitors ORDER BY id DESC"
            ).fetchall()
        )


def add_monitor(query: str, kind: str) -> dict[str, Any]:
    with connection() as conn:
        cursor = conn.execute(
            "INSERT INTO monitors (query, kind, created_at) VALUES (?, ?, ?)",
            (query.strip(), kind, utc_now()),
        )
        return dict(
            conn.execute(
                "SELECT id, query, kind, enabled, created_at FROM monitors WHERE id = ?",
                (cursor.lastrowid,),
            ).fetchone()
        )


def set_monitor_enabled(monitor_id: int, enabled: bool) -> bool:
    with connection() as conn:
        cursor = conn.execute(
            "UPDATE monitors SET enabled = ? WHERE id = ?",
            (int(enabled), monitor_id),
        )
        return cursor.rowcount > 0


def remove_monitor(monitor_id: int) -> bool:
    with connection() as conn:
        cursor = conn.execute("DELETE FROM monitors WHERE id = ?", (monitor_id,))
        return cursor.rowcount > 0


def get_email_recipient() -> str:
    with connection() as conn:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'email_recipient'"
        ).fetchone()
        return row["value"] if row else ""


def set_email_recipient(email: str) -> None:
    with connection() as conn:
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES ('email_recipient', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (email.strip(),),
        )


def list_stories(limit: int = 60) -> list[dict[str, Any]]:
    with connection() as conn:
        rows = conn.execute(
            """
            SELECT id, unique_key, title, url, summary, published_at, first_seen_at,
                   relevance_score, confidence_score, evidence_status,
                   importance_level, heat_score, heat_level, heat_data_available,
                   assessment_reason, source_names, publisher_names, evidence_urls,
                   matched_queries, source_popularity, notified_at
            FROM stories
            ORDER BY first_seen_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    stories = _dict_rows(rows)
    for story in stories:
        for field in (
            "source_names",
            "publisher_names",
            "evidence_urls",
            "matched_queries",
            "source_popularity",
        ):
            story[field] = json.loads(story[field])
    return stories


ENGAGEMENT_WEIGHTS = {
    "views": 0.3,
    "likes": 0.25,
    "favorites": 0.2,
    "shares": 0.15,
    "comments": 0.1,
}
ENGAGEMENT_CAPS = {
    "views": 10_000_000,
    "likes": 1_000_000,
    "favorites": 1_000_000,
    "shares": 100_000,
    "comments": 50_000,
}


def _normalized_count(value: Any, cap: int) -> float | None:
    try:
        count = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(count) or count < 0:
        return None
    return min(100.0, 100.0 * math.log1p(count) / math.log1p(cap))


def calculate_heat(
    source_popularity: list[dict[str, Any]],
    publisher_count: int,
) -> tuple[int, int, bool]:
    source_scores: list[float] = []
    has_metrics = False
    for metric in source_popularity:
        components: list[tuple[float, float]] = []
        rank = metric.get("rank")
        if isinstance(rank, int) and not isinstance(rank, bool) and rank > 0:
            components.append(
                (max(0.0, 100.0 * (1 - (rank - 1) / 34)), 0.45)
            )
            has_metrics = True
        hot_value = _normalized_count(metric.get("hot_value"), 10_000_000)
        if hot_value is not None:
            components.append((hot_value, 0.45))
            has_metrics = True

        engagement_components = [
            (score, ENGAGEMENT_WEIGHTS[name])
            for name, cap in ENGAGEMENT_CAPS.items()
            if (score := _normalized_count(metric.get(name), cap)) is not None
            and metric.get(name) is not None
        ]
        rating = metric.get("rating")
        rating_count = metric.get("rating_count")
        if rating is not None:
            try:
                rating_value = float(rating)
            except (TypeError, ValueError):
                rating_value = math.nan
            if math.isfinite(rating_value):
                normalized_rating = max(0.0, min(100.0, rating_value * 20))
                try:
                    rating_total = max(0, int(rating_count or 0))
                except (TypeError, ValueError):
                    rating_total = 0
                confidence = min(1.0, math.log1p(rating_total) / math.log1p(100))
                engagement_components.append(
                    (normalized_rating, max(0.025, 0.1 * confidence))
                )
                has_metrics = True
        if engagement_components:
            engagement_weight = sum(weight for _, weight in engagement_components)
            engagement_score = sum(
                score * weight for score, weight in engagement_components
            ) / engagement_weight
            components.append((engagement_score, 0.55))
            has_metrics = True

        if components:
            total_weight = sum(weight for _, weight in components)
            source_scores.append(
                sum(score * weight for score, weight in components) / total_weight
            )

    cross_source_score = min(100, max(0, (publisher_count - 1) * 25))
    if source_scores:
        score = round(0.8 * max(source_scores) + 0.2 * cross_source_score)
    else:
        score = cross_source_score
    level = 1 if score < 10 else 2 if score < 25 else 3 if score < 50 else 4
    return score, level, has_metrics


def update_story_source_popularity(
    story_id: int,
    source_key: str,
    source_name: str,
    metrics: dict[str, int],
) -> bool:
    if not metrics:
        return False
    if any(
        name not in ENGAGEMENT_CAPS
        or isinstance(value, bool)
        or not isinstance(value, int)
        or value < 0
        for name, value in metrics.items()
    ):
        raise ValueError("Source engagement metrics must be non-negative counts.")

    with connection() as conn:
        row = conn.execute(
            """
            SELECT publisher_names, source_popularity
            FROM stories WHERE id = ?
            """,
            (story_id,),
        ).fetchone()
        if row is None:
            return False

        popularity = json.loads(row["source_popularity"])
        popularity_by_source = {
            str(item["source_key"]): item
            for item in popularity
            if isinstance(item, dict) and item.get("source_key")
        }
        source_metrics = popularity_by_source.setdefault(
            source_key,
            {"source_key": source_key, "source_name": source_name},
        )
        source_metrics["source_name"] = source_name
        source_metrics.update(metrics)
        merged_popularity = list(popularity_by_source.values())
        heat_score, heat_level, heat_data_available = calculate_heat(
            merged_popularity,
            len(json.loads(row["publisher_names"])),
        )
        conn.execute(
            """
            UPDATE stories
            SET source_popularity = ?, heat_score = ?, heat_level = ?,
                heat_data_available = ?
            WHERE id = ?
            """,
            (
                json.dumps(merged_popularity, ensure_ascii=False),
                heat_score,
                heat_level,
                int(heat_data_available),
                story_id,
            ),
        )
    return True


def delete_stale_stories(
    *,
    retention_days: int = 7,
    now: datetime | None = None,
) -> int:
    if retention_days < 1:
        raise ValueError("retention_days must be at least one.")
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    cutoff = (current_time.astimezone(timezone.utc) - timedelta(days=retention_days))
    cutoff_text = cutoff.isoformat(timespec="seconds")
    stale_condition = """
        datetime(first_seen_at) < datetime(?)
        OR (
            published_at IS NOT NULL
            AND datetime(published_at) < datetime(?)
        )
    """
    with connection() as conn:
        stale_ids = [
            int(row["id"])
            for row in conn.execute(
                f"SELECT id FROM stories WHERE {stale_condition}",
                (cutoff_text, cutoff_text),
            ).fetchall()
        ]
        if not stale_ids:
            return 0
        placeholders = ", ".join("?" for _ in stale_ids)
        conn.execute(
            f"DELETE FROM browser_notifications WHERE story_id IN ({placeholders})",
            stale_ids,
        )
        conn.execute(
            f"DELETE FROM stories WHERE id IN ({placeholders})",
            stale_ids,
        )
        return len(stale_ids)


def _story_filter_clause(filters: dict[str, Any]) -> tuple[str, list[Any]]:
    conditions: list[str] = []
    parameters: list[Any] = []

    search = str(filters.get("search", "")).strip().lower()
    if search:
        pattern = f"%{search}%"
        conditions.append(
            """
            (
                lower(s.title) LIKE ? OR lower(s.summary) LIKE ?
                OR EXISTS (
                    SELECT 1 FROM json_each(s.matched_queries) AS query
                    WHERE lower(query.value) LIKE ?
                )
            )
            """
        )
        parameters.extend((pattern, pattern, pattern))

    monitor = filters.get("monitor")
    if monitor:
        conditions.append(
            "EXISTS (SELECT 1 FROM json_each(s.matched_queries) AS query WHERE query.value = ?)"
        )
        parameters.append(monitor)

    source = filters.get("source")
    if source:
        conditions.append(
            """
            (
                EXISTS (SELECT 1 FROM json_each(s.source_names) AS source WHERE source.value = ?)
                OR EXISTS (SELECT 1 FROM json_each(s.publisher_names) AS name WHERE name.value = ?)
            )
            """
        )
        parameters.extend((source, source))

    importance = filters.get("importance")
    if importance:
        conditions.append("s.importance_level = ?")
        parameters.append(importance)

    date_after = filters.get("date_after")
    if date_after:
        conditions.append("datetime(COALESCE(s.published_at, s.first_seen_at)) >= datetime(?)")
        parameters.append(date_after)

    email_status = filters.get("email_status", "all")
    if email_status == "sent":
        conditions.append("s.notified_at IS NOT NULL")
    elif email_status == "unsent":
        conditions.append("s.notified_at IS NULL")

    return (" AND ".join(conditions) if conditions else "1 = 1", parameters)


def search_stories(
    filters: dict[str, Any],
    *,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, Any]], int]:
    where_clause, parameters = _story_filter_clause(filters)
    sort_by = filters.get("sort_by", "heat_score")
    sort_columns = {
        "heat_score": "s.heat_score DESC",
        "relevance_score": "s.relevance_score DESC",
        "published_at": "s.published_at IS NULL ASC, s.published_at DESC",
        "first_seen_at": "s.first_seen_at DESC",
        "importance_level": (
            "CASE s.importance_level WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
            "WHEN 'medium' THEN 2 WHEN 'low' THEN 3 ELSE 4 END ASC"
        ),
    }
    if sort_by not in sort_columns:
        raise ValueError(f"Unsupported story sort field: {sort_by}")
    order_clause = sort_columns[sort_by]

    with connection() as conn:
        total = int(
            conn.execute(
                f"SELECT COUNT(*) AS count FROM stories AS s WHERE {where_clause}",
                parameters,
            ).fetchone()["count"]
        )
        rows = conn.execute(
            f"""
            SELECT s.id, s.unique_key, s.title, s.url, s.summary, s.published_at,
                   s.first_seen_at, s.relevance_score, s.confidence_score,
                   s.importance_level, s.heat_score, s.heat_level,
                   s.heat_data_available,
                   s.evidence_status, s.assessment_reason, s.source_names,
                   s.publisher_names, s.evidence_urls, s.matched_queries,
                   s.source_popularity, s.notified_at,
                   n.read_at AS notification_read_at
            FROM stories AS s
            LEFT JOIN browser_notifications AS n ON n.story_id = s.id
            WHERE {where_clause}
            ORDER BY {order_clause}, s.first_seen_at DESC, s.id DESC
            LIMIT ? OFFSET ?
            """,
            [*parameters, limit, offset],
        ).fetchall()
    stories = _dict_rows(rows)
    for story in stories:
        for field in (
            "source_names",
            "publisher_names",
            "evidence_urls",
            "matched_queries",
            "source_popularity",
        ):
            story[field] = json.loads(story[field])
        story["is_read"] = story["notification_read_at"] is not None
    return stories, total


def story_filter_options() -> dict[str, list[str]]:
    with connection() as conn:
        sources = conn.execute(
            """
            SELECT DISTINCT source.value AS value
            FROM stories, json_each(stories.source_names) AS source
            ORDER BY value COLLATE NOCASE
            """
        ).fetchall()
        publishers = conn.execute(
            """
            SELECT DISTINCT publisher.value AS value
            FROM stories, json_each(stories.publisher_names) AS publisher
            ORDER BY value COLLATE NOCASE
            """
        ).fetchall()
    return {
        "sources": [str(row["value"]) for row in sources],
        "publishers": [str(row["value"]) for row in publishers],
    }


def story_counts() -> dict[str, int]:
    with connection() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN evidence_status IN ('primary_confirmed', 'corroborated')
                       THEN 1 ELSE 0 END) AS verified
            FROM stories
            """
        ).fetchone()
    return {"total": int(row["total"]), "verified": int(row["verified"] or 0)}


def list_browser_notifications(limit: int = 30) -> list[dict[str, Any]]:
    with connection() as conn:
        rows = conn.execute(
            """
            SELECT n.id, n.story_id, n.created_at, n.read_at,
                   s.title, s.summary, s.url, s.evidence_status, s.matched_queries
            FROM browser_notifications AS n
            JOIN stories AS s ON s.id = n.story_id
            ORDER BY n.created_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    notifications = _dict_rows(rows)
    for notification in notifications:
        notification["matched_queries"] = json.loads(notification["matched_queries"])
        notification["unread"] = notification["read_at"] is None
    return notifications


def unread_browser_notification_count() -> int:
    with connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS count FROM browser_notifications WHERE read_at IS NULL"
        ).fetchone()
    return int(row["count"])


def mark_browser_notification_read(notification_id: int) -> bool:
    with connection() as conn:
        cursor = conn.execute(
            """
            UPDATE browser_notifications SET read_at = ?
            WHERE id = ? AND read_at IS NULL
            """,
            (utc_now(), notification_id),
        )
        if cursor.rowcount > 0:
            return True
        row = conn.execute(
            "SELECT 1 FROM browser_notifications WHERE id = ?",
            (notification_id,),
        ).fetchone()
        return row is not None


def mark_all_browser_notifications_read() -> int:
    with connection() as conn:
        cursor = conn.execute(
            """
            UPDATE browser_notifications SET read_at = ?
            WHERE read_at IS NULL
            """,
            (utc_now(),),
        )
        return cursor.rowcount


def upsert_story(
    *,
    unique_key: str,
    title: str,
    url: str,
    summary: str,
    published_at: str | None,
    relevance_score: float,
    confidence_score: float,
    evidence_status: str,
    assessment_reason: str,
    source_names: list[str],
    publisher_names: list[str],
    evidence_urls: list[str],
    matched_queries: list[str],
    source_popularity: list[dict[str, Any]] | None = None,
    importance_level: str = "medium",
) -> tuple[int, bool, bool]:
    source_popularity = source_popularity or []
    if importance_level not in {"critical", "high", "medium", "low"}:
        raise ValueError("importance_level must be critical, high, medium, or low.")
    with connection() as conn:
        existing = conn.execute(
            """
            SELECT id, notified_at, source_names, publisher_names, evidence_urls,
                   matched_queries, source_popularity
            FROM stories
            WHERE unique_key = ? OR (? != '' AND title_normalized = ?)
            ORDER BY CASE WHEN unique_key = ? THEN 0 ELSE 1 END
            LIMIT 1
            """,
            (unique_key, normalized_title(title), normalized_title(title), unique_key),
        ).fetchone()
        if existing:
            merged_source_names = list(
                dict.fromkeys(
                    json.loads(existing["source_names"]) + source_names
                )
            )
            merged_publishers = list(
                dict.fromkeys(
                    json.loads(existing["publisher_names"]) + publisher_names
                )
            )
            merged_evidence_urls = list(
                dict.fromkeys(
                    json.loads(existing["evidence_urls"]) + evidence_urls
                )
            )
            merged_queries = list(
                dict.fromkeys(
                    json.loads(existing["matched_queries"]) + matched_queries
                )
            )
            popularity_by_source = {
                str(item["source_key"]): item
                for item in json.loads(existing["source_popularity"])
                if isinstance(item, dict) and item.get("source_key")
            }
            popularity_by_source.update(
                {
                    str(item["source_key"]): item
                    for item in source_popularity
                    if isinstance(item, dict) and item.get("source_key")
                }
            )
            merged_popularity = list(popularity_by_source.values())
            importance_order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
            existing_story = conn.execute(
                "SELECT importance_level FROM stories WHERE id = ?",
                (existing["id"],),
            ).fetchone()
            stored_importance = str(existing_story["importance_level"])
            merged_importance = min(
                (stored_importance, importance_level),
                key=lambda value: importance_order.get(value, 2),
            )
            heat_score, heat_level, heat_data_available = calculate_heat(
                merged_popularity,
                len(merged_publishers),
            )
            conn.execute(
                """
                UPDATE stories SET title = ?, title_normalized = ?,
                    summary = ?, published_at = ?,
                    relevance_score = MAX(relevance_score, ?),
                    confidence_score = MAX(confidence_score, ?), evidence_status = ?,
                    assessment_reason = ?, source_names = ?, publisher_names = ?,
                    evidence_urls = ?, matched_queries = ?, source_popularity = ?,
                    importance_level = ?, heat_score = ?, heat_level = ?,
                    heat_data_available = ?
                WHERE id = ?
                """,
                (
                    title,
                    normalized_title(title),
                    summary,
                    published_at,
                    relevance_score,
                    confidence_score,
                    evidence_status,
                    assessment_reason,
                    json.dumps(merged_source_names, ensure_ascii=False),
                    json.dumps(merged_publishers, ensure_ascii=False),
                    json.dumps(merged_evidence_urls, ensure_ascii=False),
                    json.dumps(merged_queries, ensure_ascii=False),
                    json.dumps(merged_popularity, ensure_ascii=False),
                    merged_importance,
                    heat_score,
                    heat_level,
                    int(heat_data_available),
                    existing["id"],
                ),
            )
            return int(existing["id"]), existing["notified_at"] is not None, False

        heat_score, heat_level, heat_data_available = calculate_heat(
            source_popularity,
            len(set(publisher_names)),
        )
        cursor = conn.execute(
            """
            INSERT INTO stories (
                unique_key, title, title_normalized, url, summary, published_at, first_seen_at,
                relevance_score, confidence_score, importance_level, heat_score,
                heat_level, heat_data_available, evidence_status, assessment_reason,
                source_names, publisher_names, evidence_urls, matched_queries,
                source_popularity
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                unique_key,
                title,
                normalized_title(title),
                url,
                summary,
                published_at,
                utc_now(),
                relevance_score,
                confidence_score,
                importance_level,
                heat_score,
                heat_level,
                int(heat_data_available),
                evidence_status,
                assessment_reason,
                json.dumps(source_names, ensure_ascii=False),
                json.dumps(publisher_names, ensure_ascii=False),
                json.dumps(evidence_urls, ensure_ascii=False),
                json.dumps(matched_queries, ensure_ascii=False),
                json.dumps(source_popularity, ensure_ascii=False),
            ),
        )
        story_id = int(cursor.lastrowid)
        conn.execute(
            "INSERT INTO browser_notifications (story_id, created_at) VALUES (?, ?)",
            (story_id, utc_now()),
        )
        return story_id, False, True


def mark_story_notified(story_id: int) -> None:
    with connection() as conn:
        conn.execute(
            "UPDATE stories SET notified_at = ? WHERE id = ?",
            (utc_now(), story_id),
        )


def record_source_state(
    source_key: str,
    source_name: str,
    status: str,
    item_count: int = 0,
    error: str = "",
) -> None:
    with connection() as conn:
        conn.execute(
            """
            INSERT INTO source_states (source_key, source_name, checked_at, status, item_count, error)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_key) DO UPDATE SET
                source_name = excluded.source_name,
                checked_at = excluded.checked_at,
                status = excluded.status,
                item_count = excluded.item_count,
                error = excluded.error
            """,
            (source_key, source_name, utc_now(), status, item_count, error),
        )


def remove_source_states(source_keys: set[str]) -> None:
    if not source_keys:
        return
    keys = sorted(source_keys)
    placeholders = ", ".join("?" for _ in keys)
    with connection() as conn:
        conn.execute(
            f"DELETE FROM source_states WHERE source_key IN ({placeholders})",
            keys,
        )


def remove_source_states_by_prefixes(prefixes: tuple[str, ...]) -> None:
    if not prefixes:
        return
    clauses = " OR ".join("substr(source_key, 1, ?) = ?" for _ in prefixes)
    parameters = [
        value
        for prefix in prefixes
        for value in (len(prefix), prefix)
    ]
    with connection() as conn:
        conn.execute(
            f"DELETE FROM source_states WHERE {clauses}",
            parameters,
        )


def remove_source_health(source_keys: set[str]) -> None:
    if not source_keys:
        return
    keys = sorted(source_keys)
    placeholders = ", ".join("?" for _ in keys)
    with connection() as conn:
        conn.execute(
            f"DELETE FROM source_health WHERE source_key IN ({placeholders})",
            keys,
        )


def remove_source_health_by_prefixes(prefixes: tuple[str, ...]) -> None:
    if not prefixes:
        return
    clauses = " OR ".join("substr(source_key, 1, ?) = ?" for _ in prefixes)
    parameters = [
        value
        for prefix in prefixes
        for value in (len(prefix), prefix)
    ]
    with connection() as conn:
        conn.execute(
            f"DELETE FROM source_health WHERE {clauses}",
            parameters,
        )


def record_source_health(
    source_key: str,
    source_name: str,
    *,
    succeeded: bool,
    item_count: int = 0,
    error: str = "",
    poll_interval_minutes: int = 60,
    failure_threshold: int = 3,
) -> None:
    attempted_at = utc_now()
    status = (
        "ok"
        if succeeded
        else "disabled" if failure_threshold <= 1 else "retrying"
    )
    failures = 0 if succeeded else 1
    with connection() as conn:
        conn.execute(
            """
            INSERT INTO source_health (
                source_key, source_name, last_attempt_at, last_success_at,
                consecutive_failures, status, item_count, error,
                poll_interval_minutes
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_key) DO UPDATE SET
                source_name = excluded.source_name,
                last_attempt_at = excluded.last_attempt_at,
                last_success_at = CASE
                    WHEN excluded.status = 'ok' THEN excluded.last_attempt_at
                    ELSE source_health.last_success_at
                END,
                consecutive_failures = CASE
                    WHEN excluded.status = 'ok' THEN 0
                    ELSE source_health.consecutive_failures + 1
                END,
                status = CASE
                    WHEN excluded.status = 'ok' THEN 'ok'
                    WHEN source_health.consecutive_failures + 1 >= ? THEN 'disabled'
                    ELSE 'retrying'
                END,
                item_count = CASE
                    WHEN excluded.status = 'ok' THEN excluded.item_count
                    ELSE source_health.item_count
                END,
                error = excluded.error,
                poll_interval_minutes = excluded.poll_interval_minutes
            """,
            (
                source_key,
                source_name,
                attempted_at,
                attempted_at if succeeded else None,
                failures,
                status,
                item_count if succeeded else 0,
                error,
                poll_interval_minutes,
                failure_threshold,
            ),
        )


def list_source_health() -> list[dict[str, Any]]:
    with connection() as conn:
        rows = conn.execute(
            """
            SELECT source_key, source_name, last_attempt_at, last_success_at,
                   consecutive_failures, status, item_count, error,
                   poll_interval_minutes
            FROM source_health
            ORDER BY source_name, source_key
            """
        ).fetchall()
    return _dict_rows(rows)


def list_source_states() -> list[dict[str, Any]]:
    with connection() as conn:
        rows = conn.execute(
            "SELECT * FROM source_states ORDER BY checked_at DESC, source_name"
        ).fetchall()
    return _dict_rows(rows)


def update_scan_state(status: str, *, error: str = "", started_at: str | None = None) -> None:
    with connection() as conn:
        conn.execute(
            """
            UPDATE scan_state SET
                started_at = COALESCE(?, started_at),
                completed_at = CASE WHEN ? IN ('complete', 'partial', 'failed') THEN ? ELSE completed_at END,
                status = ?, error = ?
            WHERE id = 1
            """,
            (started_at, status, utc_now(), status, error),
        )


def get_scan_state() -> dict[str, Any]:
    with connection() as conn:
        row = conn.execute(
            "SELECT started_at, completed_at, status, error FROM scan_state WHERE id = 1"
        ).fetchone()
    return dict(row)
