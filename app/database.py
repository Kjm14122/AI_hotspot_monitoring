from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app.config import settings


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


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
                url TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                published_at TEXT,
                first_seen_at TEXT NOT NULL,
                relevance_score REAL NOT NULL DEFAULT 0,
                confidence_score REAL NOT NULL DEFAULT 0,
                evidence_status TEXT NOT NULL DEFAULT 'needs_review',
                assessment_reason TEXT NOT NULL DEFAULT '',
                source_names TEXT NOT NULL DEFAULT '[]',
                publisher_names TEXT NOT NULL DEFAULT '[]',
                evidence_urls TEXT NOT NULL DEFAULT '[]',
                matched_queries TEXT NOT NULL DEFAULT '[]',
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
            "SELECT * FROM stories ORDER BY first_seen_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    stories = _dict_rows(rows)
    for story in stories:
        for field in ("source_names", "publisher_names", "evidence_urls", "matched_queries"):
            story[field] = json.loads(story[field])
    return stories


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
) -> tuple[int, bool, bool]:
    with connection() as conn:
        existing = conn.execute(
            "SELECT id, notified_at FROM stories WHERE unique_key = ?",
            (unique_key,),
        ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE stories SET summary = ?, published_at = ?,
                    relevance_score = ?, confidence_score = ?, evidence_status = ?,
                    assessment_reason = ?, source_names = ?, publisher_names = ?,
                    evidence_urls = ?, matched_queries = ?
                WHERE id = ?
                """,
                (
                    summary,
                    published_at,
                    relevance_score,
                    confidence_score,
                    evidence_status,
                    assessment_reason,
                    json.dumps(source_names, ensure_ascii=False),
                    json.dumps(publisher_names, ensure_ascii=False),
                    json.dumps(evidence_urls, ensure_ascii=False),
                    json.dumps(matched_queries, ensure_ascii=False),
                    existing["id"],
                ),
            )
            return int(existing["id"]), existing["notified_at"] is not None, False

        cursor = conn.execute(
            """
            INSERT INTO stories (
                unique_key, title, url, summary, published_at, first_seen_at,
                relevance_score, confidence_score, evidence_status, assessment_reason,
                source_names, publisher_names, evidence_urls, matched_queries
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                unique_key,
                title,
                url,
                summary,
                published_at,
                utc_now(),
                relevance_score,
                confidence_score,
                evidence_status,
                assessment_reason,
                json.dumps(source_names, ensure_ascii=False),
                json.dumps(publisher_names, ensure_ascii=False),
                json.dumps(evidence_urls, ensure_ascii=False),
                json.dumps(matched_queries, ensure_ascii=False),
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
