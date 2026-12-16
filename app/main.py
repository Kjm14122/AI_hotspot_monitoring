from __future__ import annotations

import asyncio
import re
import sqlite3
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator

from app import database
from app.config import PROJECT_ROOT, settings
from app.scanner import HotspotScanner, polling_loop
from app.sources import RETIRED_SOURCE_KEYS, SourceCollector


class MonitorInput(BaseModel):
    query: str = Field(min_length=1, max_length=100)
    kind: Literal["keyword", "topic"] = "keyword"

    @field_validator("query")
    @classmethod
    def normalize_query(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("关键词或领域不能为空。")
        return normalized


class EnabledInput(BaseModel):
    enabled: bool


class EmailInput(BaseModel):
    recipient: str = Field(max_length=254)

    @field_validator("recipient")
    @classmethod
    def validate_recipient(cls, value: str) -> str:
        value = value.strip()
        if value and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
            raise ValueError("请输入有效的邮箱地址。")
        return value


@asynccontextmanager
async def lifespan(app: FastAPI):
    database.initialize_database()
    database.delete_stale_stories()
    database.remove_source_states(RETIRED_SOURCE_KEYS)
    database.remove_source_health(RETIRED_SOURCE_KEYS)
    scanner = HotspotScanner()
    app.state.scanner = scanner
    poll_task = asyncio.create_task(polling_loop(scanner), name="signal-harbor-polling")
    try:
        yield
    finally:
        poll_task.cancel()
        with suppress(asyncio.CancelledError):
            await poll_task
        await scanner.close()


app = FastAPI(title="Signal Harbor", lifespan=lifespan)
app.mount(
    "/static",
    StaticFiles(directory=str(PROJECT_ROOT / "app" / "static")),
    name="static",
)
templates = Jinja2Templates(directory=str(PROJECT_ROOT / "app" / "templates"))


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"poll_interval_minutes": settings.poll_interval_minutes},
    )


@app.get("/api/overview")
async def overview(
    request: Request,
    search: str = Query("", max_length=200),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    sort_by: Literal[
        "published_at", "relevance_score", "source_count", "evidence_status", "popularity"
    ] = "published_at",
    sort_direction: Literal["asc", "desc"] = "desc",
    evidence_group: Literal["all", "verified", "review"] = "all",
    evidence_status: Literal[
        "primary_confirmed", "corroborated", "unverified", "suspicious", "needs_review"
    ] | None = None,
    monitor: str | None = Query(None, max_length=100),
    publisher: str | None = Query(None, max_length=200),
    time_range: Literal["all", "24h", "7d", "30d", "custom"] = "all",
    date_basis: Literal["published", "discovered"] = "published",
    date_from: date | None = None,
    date_to: date | None = None,
    timezone_offset_minutes: int = Query(0, ge=-840, le=840),
    read_status: Literal["all", "unread", "read"] = "all",
    min_relevance: float = Query(0, ge=0, le=1),
    min_confidence: float = Query(0, ge=0, le=1),
    corroboration: Literal["all", "primary", "multiple", "single"] = "all",
    email_status: Literal["all", "sent", "unsent"] = "all",
    hotlist_source: Literal["baidu-hot", "toutiao-hot"] | None = None,
    rank_max: int | None = Query(None, ge=1, le=1000),
    hot_value_min: float | None = Query(None, ge=0),
) -> dict[str, object]:
    scanner: HotspotScanner = request.app.state.scanner
    date_after: str | None = None
    date_before: str | None = None
    if time_range in {"24h", "7d", "30d"}:
        hours = {"24h": 24, "7d": 24 * 7, "30d": 24 * 30}[time_range]
        date_after = (
            datetime.now(timezone.utc) - timedelta(hours=hours)
        ).isoformat(timespec="seconds")
    elif time_range == "custom":
        if date_from and date_to and date_from > date_to:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="开始日期不能晚于结束日期。",
            )
        if not date_from and not date_to:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="自定义时间范围至少需要填写一个日期。",
            )
        if date_from:
            date_after = datetime.combine(
                date_from,
                datetime.min.time(),
                tzinfo=timezone(timedelta(minutes=timezone_offset_minutes)),
            ).astimezone(timezone.utc).isoformat(timespec="seconds")
        if date_to:
            date_before = datetime.combine(
                date_to + timedelta(days=1),
                datetime.min.time(),
                tzinfo=timezone(timedelta(minutes=timezone_offset_minutes)),
            ).astimezone(timezone.utc).isoformat(timespec="seconds")
    if (rank_max is not None or hot_value_min is not None) and not hotlist_source:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="热榜名次或热度筛选需要先选择一个热榜来源。",
        )
    if sort_by == "popularity" and not hotlist_source:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="热度排序需要先选择一个热榜来源；不同平台的热度不跨来源比较。",
        )

    stories, story_total = database.search_stories(
        {
            "search": search,
            "evidence_group": evidence_group,
            "evidence_status": evidence_status,
            "monitor": monitor,
            "publisher": publisher,
            "date_basis": date_basis,
            "date_after": date_after,
            "date_before": date_before,
            "read_status": read_status,
            "min_relevance": min_relevance,
            "min_confidence": min_confidence,
            "corroboration": corroboration,
            "email_status": email_status,
            "hotlist_source": hotlist_source,
            "rank_max": rank_max,
            "hot_value_min": hot_value_min,
            "sort_by": sort_by,
            "sort_direction": sort_direction,
        },
        limit=page_size,
        offset=(page - 1) * page_size,
    )
    monitors = database.list_monitors()
    enabled_monitors = [monitor for monitor in monitors if monitor["enabled"]]
    definitions = SourceCollector.definitions_for(enabled_monitors)
    scheduler_interval = min(
        settings.poll_interval_minutes,
        *(definition.poll_interval_minutes for definition in definitions),
    )
    saved_sources = {
        source["source_key"]: source for source in database.list_source_health()
    }
    sources = []
    for definition in definitions:
        state = saved_sources.get(definition.key, {})
        sources.append(
            {
                "source_key": definition.key,
                "source_name": definition.name,
                "status": state.get("status", "pending"),
                "item_count": state.get("item_count", 0),
                "error": state.get("error", ""),
                "last_attempt_at": state.get("last_attempt_at"),
                "last_success_at": state.get("last_success_at"),
                "consecutive_failures": state.get("consecutive_failures", 0),
                "poll_interval_minutes": definition.poll_interval_minutes,
                "max_attempts": definition.max_attempts,
                "retry_base_seconds": definition.retry_base_seconds,
            }
        )
    return {
        "monitors": monitors,
        "stories": stories,
        "story_total": story_total,
        "story_page": page,
        "story_page_size": page_size,
        "story_page_count": (story_total + page_size - 1) // page_size,
        "story_counts": database.story_counts(),
        "filter_options": database.story_filter_options(),
        "browser_notifications": database.list_browser_notifications(),
        "unread_notification_count": database.unread_browser_notification_count(),
        "sources": sources,
        "scan": database.get_scan_state(),
        "email_recipient": database.get_email_recipient(),
        "siliconflow_configured": bool(settings.siliconflow_api_key),
        "smtp_configured": bool(settings.smtp_host and settings.smtp_from),
        "poll_interval_minutes": scheduler_interval,
        "scan_running": scanner.is_running,
    }


@app.post("/api/monitors", status_code=status.HTTP_201_CREATED)
async def create_monitor(payload: MonitorInput) -> dict[str, object]:
    active_monitors = [item for item in database.list_monitors() if item["enabled"]]
    if len(active_monitors) >= 8:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="MVP 最多同时启用 8 个监控项。",
        )
    try:
        monitor = database.add_monitor(payload.query, payload.kind)
    except sqlite3.IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="这个监控项已经存在。",
        ) from exc
    return monitor


@app.patch("/api/monitors/{monitor_id}")
async def update_monitor(
    monitor_id: int,
    payload: EnabledInput,
) -> dict[str, bool]:
    monitors = database.list_monitors()
    current = next((item for item in monitors if item["id"] == monitor_id), None)
    if current is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="监控项不存在。")
    if payload.enabled:
        active_count = sum(bool(item["enabled"]) for item in monitors)
        if not current["enabled"] and active_count >= 8:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="MVP 最多同时启用 8 个监控项。",
            )
    if not database.set_monitor_enabled(monitor_id, payload.enabled):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="监控项不存在。")
    return {"ok": True}


@app.delete("/api/monitors/{monitor_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_monitor(monitor_id: int) -> Response:
    if not database.remove_monitor(monitor_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="监控项不存在。")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.put("/api/settings/email")
async def update_email(payload: EmailInput) -> dict[str, str]:
    database.set_email_recipient(payload.recipient)
    return {"recipient": payload.recipient}


@app.patch("/api/notifications/{notification_id}/read")
async def mark_notification_read(notification_id: int) -> dict[str, bool]:
    if not database.mark_browser_notification_read(notification_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="通知不存在或已经读过。",
        )
    return {"ok": True}


@app.post("/api/notifications/read")
async def mark_all_notifications_read() -> dict[str, int]:
    return {"updated": database.mark_all_browser_notifications_read()}


@app.post("/api/scan", status_code=status.HTTP_202_ACCEPTED)
async def start_scan(request: Request) -> dict[str, str]:
    scanner: HotspotScanner = request.app.state.scanner
    if not scanner.start_manual_scan():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="扫描正在进行，请稍后再试。",
        )
    return {"status": "started"}


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}

if __name__=="__main__":
    import uvicorn
    uvicorn.run("app.main:app",host="127.0.0.1",port=8000,reload=True)