from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage
from email.utils import parseaddr

from app.config import settings


class EmailNotConfigured(RuntimeError):
    """SMTP is not configured sufficiently to deliver email."""


def send_story_email(recipient: str, story: dict[str, object]) -> None:
    required = (settings.smtp_host, settings.smtp_from)
    if not all(required):
        raise EmailNotConfigured(
            "Set SMTP_HOST and SMTP_FROM in .env to enable email alerts."
        )
    if not recipient or parseaddr(recipient)[1] != recipient:
        raise ValueError("A valid recipient email address is required.")

    message = EmailMessage()
    message["Subject"] = f"Signal Harbor 热点提醒：{story['title']}"
    message["From"] = settings.smtp_from
    message["To"] = recipient
    message.set_content(_email_text(story))

    context = ssl.create_default_context()
    if settings.smtp_port == 465:
        with smtplib.SMTP_SSL(
            settings.smtp_host,
            settings.smtp_port,
            timeout=20,
            context=context,
        ) as server:
            _login_if_configured(server)
            refused = server.send_message(message)
            if refused:
                raise smtplib.SMTPRecipientsRefused(refused)
        return

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20) as server:
        server.ehlo()
        if settings.smtp_starttls:
            server.starttls(context=context)
            server.ehlo()
        _login_if_configured(server)
        refused = server.send_message(message)
        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)


def _login_if_configured(server: smtplib.SMTP | smtplib.SMTP_SSL) -> None:
    if settings.smtp_username:
        if not settings.smtp_password:
            raise EmailNotConfigured(
                "SMTP_USERNAME is set but SMTP_PASSWORD is missing."
            )
        server.login(settings.smtp_username, settings.smtp_password)


def _email_text(story: dict[str, object]) -> str:
    sources = story.get("source_names", [])
    urls = story.get("evidence_urls", [])
    matched_queries = story.get("matched_queries", [])
    text = [
        str(story["title"]),
        "",
        str(story.get("summary", "")),
        "",
        f"证据状态：{story.get('evidence_status', 'unknown')}",
        f"评估说明：{story.get('assessment_reason', '')}",
        f"匹配主题：{', '.join(str(item) for item in matched_queries)}",
        f"来源：{', '.join(str(item) for item in sources)}",
        "",
        "来源链接：",
    ]
    text.extend(str(url) for url in urls)
    if not urls:
        text.append(str(story["url"]))
    return "\n".join(text)
