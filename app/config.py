from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")


def _resolve_path(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else PROJECT_ROOT / path


@dataclass(frozen=True)
class Settings:
    siliconflow_api_key: str = os.getenv("SILICONFLOW_API_KEY", "")
    siliconflow_model: str = os.getenv(
        "SILICONFLOW_MODEL", "deepseek-ai/DeepSeek-V4-Flash"
    )
    siliconflow_base_url: str = os.getenv(
        "SILICONFLOW_BASE_URL", "https://api.siliconflow.cn/v1"
    )
    smtp_host: str = os.getenv("SMTP_HOST", "")
    smtp_port: int = int(os.getenv("SMTP_PORT", "587"))
    smtp_username: str = os.getenv("SMTP_USERNAME", "")
    smtp_password: str = os.getenv("SMTP_PASSWORD", "")
    smtp_from: str = os.getenv("SMTP_FROM", "")
    smtp_starttls: bool = os.getenv("SMTP_STARTTLS", "true").lower() in {"1", "true", "yes"}
    app_base_url: str = os.getenv("APP_BASE_URL", "http://127.0.0.1:8000")
    poll_interval_minutes: int = max(15, int(os.getenv("POLL_INTERVAL_MINUTES", "15")))
    database_path: Path = _resolve_path(os.getenv("DATABASE_PATH", "data/hotspots.sqlite3"))
    source_config_path: Path = _resolve_path(
        os.getenv("SOURCE_CONFIG_PATH", "sources.yaml")
    )
    fetch_timeout_seconds: float = float(os.getenv("FETCH_TIMEOUT_SECONDS", "15"))
    crawler_contact: str = os.getenv("CRAWLER_CONTACT", "")


settings = Settings()
