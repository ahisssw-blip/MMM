"""Centralized, privacy-conscious admin reporting for logged application errors.

This reports exceptions and ERROR/CRITICAL log records. It cannot infer silent
logical bugs; those require explicit validation, metrics, and tests.
"""

from __future__ import annotations

import hashlib
import logging
import queue
import re
import threading
import time
import traceback
from collections import OrderedDict
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram.error import TelegramError

logger = logging.getLogger("error_reporting")
_REPORT_QUEUE: queue.Queue[tuple[str, int]] = queue.Queue(maxsize=200)
_ADMIN_IDS: tuple[int, ...] = ()
_HANDLER: "AdminErrorLogHandler | None" = None
_HANDLER_LOCK = threading.Lock()
_RECENT: OrderedDict[str, float] = OrderedDict()
_RECENT_LOCK = threading.Lock()
_DEDUP_SECONDS = 600
_MAX_REPORT_CHARS = 9000
_TELEGRAM_CHUNK_CHARS = 3300

_TOKEN_PATTERN = re.compile(r"\bbot\d+:[A-Za-z0-9_-]{20,}\b", re.IGNORECASE)
_URL_PATTERN = re.compile(r"\b(?:https?://|tg://)\S+", re.IGNORECASE)
_EMAIL_PATTERN = re.compile(r"\b[^\s@]+@[^\s@]+\.[^\s@]+\b")
_LONG_NUMBER_PATTERN = re.compile(r"(?<!\d)\+?\d[\d\s().-]{4,}\d(?!\d)")
_CREDENTIAL_PATTERN = re.compile(
    r"(?i)\b(?:api[_ -]?key|access[_ -]?token|bot[_ -]?token|password|passwd|secret|authorization)"
    r"\s*[:=]\s*[^\s,;]+"
)
_SECRET_TEXT_PATTERN = re.compile(
    r"(?i)\b(?:secret|token|password|passwd|api[_ -]?key|authorization)\b[^\r\n]*"
)


def redact_sensitive_text(value: str, limit: int = 1200) -> str:
    """Redact common credentials and personal identifiers from diagnostic text."""
    text = str(value or "")
    text = _TOKEN_PATTERN.sub("[TELEGRAM_TOKEN_REDACTED]", text)
    text = _URL_PATTERN.sub("[URL_REDACTED]", text)
    text = _EMAIL_PATTERN.sub("[EMAIL_REDACTED]", text)
    text = _CREDENTIAL_PATTERN.sub("[CREDENTIAL_REDACTED]", text)
    text = _SECRET_TEXT_PATTERN.sub("[SENSITIVE_TEXT_REDACTED]", text)
    text = _LONG_NUMBER_PATTERN.sub("[NUMBER_REDACTED]", text)
    if len(text) > limit:
        text = text[:limit] + "\n[التقرير اقتُطع لتفادي تجاوز حدود Telegram]"
    return text


def exception_details(error: BaseException, limit: int = 7000) -> str:
    """Format exception type, sanitized message, and source frames without locals."""
    lines = [f"نوع الاستثناء: {type(error).__name__}"]
    if isinstance(error, (KeyboardInterrupt, SystemExit)):
        message = "تفاصيل الاستثناء محجوبة لهذا النوع."
    else:
        message = str(error)

    # SQLite errors can contain SQL fragments/table names or user-supplied values.
    try:
        import sqlite3

        if isinstance(error, sqlite3.Error):
            message = "تفاصيل SQLite النصية مخفية؛ استخدم تصنيف ورمز SQLite الآمنين."
    except Exception:
        pass
    if message:
        lines.append(f"الرسالة: {redact_sensitive_text(message, limit=1000)}")

    tb = error.__traceback__
    if tb is not None:
        frames = traceback.extract_tb(tb)
        lines.append("مواضع الاستدعاء (من الأقدم إلى الأحدث):")
        for frame in frames[-30:]:
            lines.append(f"  {frame.filename}:{frame.lineno} داخل {frame.name}")
        if len(frames) > 30:
            lines.append(f"  ... تم اختصار {len(frames) - 30} إطارًا أقدم")
    else:
        lines.append("لا يتوفر traceback لهذا الاستثناء.")
    return redact_sensitive_text("\n".join(lines), limit=limit)


def _format_record(record: logging.LogRecord) -> str:
    timestamp = datetime.fromtimestamp(record.created, tz=ZoneInfo("Asia/Damascus"))
    lines = [
        "🚨 خطأ مسجّل في البوت",
        f"الوقت (بتوقيت دمشق): {timestamp.isoformat(timespec='seconds')}",
        f"المستوى: {record.levelname}",
        f"المصدر: {record.name}",
        f"الموضع: {record.pathname}:{record.lineno} داخل {record.funcName}",
    ]
    if record.exc_info and record.exc_info[1] is not None:
        lines.append(exception_details(record.exc_info[1]))
    else:
        try:
            message = record.getMessage()
        except Exception:
            message = "تعذر استخراج نص سجل الخطأ."
        lines.append(f"التفاصيل: {redact_sensitive_text(message, limit=3000)}")
    return "\n".join(lines)[:_MAX_REPORT_CHARS]


def _fingerprint(record: logging.LogRecord) -> str:
    exc_type = ""
    if record.exc_info and record.exc_info[0]:
        exc_type = record.exc_info[0].__name__
    try:
        message = record.getMessage()
    except Exception:
        message = record.msg.__class__.__name__
    parts = (
        record.name,
        record.pathname,
        str(record.lineno),
        exc_type,
        message[:500],
    )
    return hashlib.sha256("|".join(parts).encode("utf-8", "replace")).hexdigest()


class AdminErrorLogHandler(logging.Handler):
    """Queue unique error/exception records for delivery by the application JobQueue."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < logging.ERROR and record.exc_info is None:
            return
        if record.name.startswith("error_reporting"):
            return
        if record.name in {"main", "__main__"} and record.getMessage().startswith(
            (
                "Unhandled Telegram update failure",
                "Could not deliver error report",
                "SQLite diagnostic",
                "TypeError diagnostic",
            )
        ):
            # global_error_handler sends a richer report directly; do not duplicate it.
            return
        try:
            key = _fingerprint(record)
            now = time.monotonic()
            with _RECENT_LOCK:
                previous = _RECENT.get(key)
                if previous is not None and now - previous < _DEDUP_SECONDS:
                    _RECENT.move_to_end(key)
                    return
                _RECENT[key] = now
                while len(_RECENT) > 500:
                    _RECENT.popitem(last=False)

            report = _format_record(record)
            _REPORT_QUEUE.put_nowait((report, 0))
        except queue.Full:
            # Do not block a bot handler because an admin notification queue is full.
            self.handleError(record)
        except Exception:
            self.handleError(record)


def install_admin_error_log_handler(admin_ids) -> None:
    """Install one root logging handler; safe to call repeatedly."""
    global _ADMIN_IDS, _HANDLER
    _ADMIN_IDS = tuple(dict.fromkeys(int(admin_id) for admin_id in admin_ids))
    root = logging.getLogger()
    with _HANDLER_LOCK:
        if _HANDLER is None:
            _HANDLER = AdminErrorLogHandler()
            root.addHandler(_HANDLER)
        elif _HANDLER not in root.handlers:
            root.addHandler(_HANDLER)


def _chunks(report: str) -> list[str]:
    if len(report) <= _TELEGRAM_CHUNK_CHARS:
        return [report]
    chunks: list[str] = []
    remaining = report
    while remaining:
        cut = min(_TELEGRAM_CHUNK_CHARS, len(remaining))
        if cut < len(remaining):
            newline = remaining.rfind("\n", 0, cut)
            if newline > cut // 2:
                cut = newline
        chunks.append(remaining[:cut])
        remaining = remaining[cut:].lstrip("\n")
    return chunks


async def flush_admin_error_logs(context) -> None:
    """Deliver a small batch of queued diagnostics without blocking update handlers."""
    for _ in range(3):
        try:
            report, attempts = _REPORT_QUEUE.get_nowait()
        except queue.Empty:
            return

        delivery_failed = False
        chunks = _chunks(report)
        for admin_id in _ADMIN_IDS:
            try:
                for index, chunk in enumerate(chunks, start=1):
                    header = f"التقرير {index}/{len(chunks)}\n" if len(chunks) > 1 else ""
                    await context.bot.send_message(chat_id=admin_id, text=header + chunk)
            except TelegramError:
                delivery_failed = True
                logger.error(
                    "Could not deliver queued diagnostic to admin_id=%s; attempt=%s",
                    admin_id,
                    attempts + 1,
                    exc_info=True,
                )
                break

        if delivery_failed and attempts < 2:
            try:
                _REPORT_QUEUE.put_nowait((report, attempts + 1))
            except queue.Full:
                logger.error("Diagnostic queue is full; a report could not be retried")
        _REPORT_QUEUE.task_done()
