"""Safe startup and on-demand diagnostics for the Telegram bot."""

import asyncio
import logging

from telegram.error import TelegramError
from telegram.ext import CommandHandler

from config import ADMIN_IDS, CFG, validate_config
from database import db_lock, get_db
from handlers.common import admin_only

logger = logging.getLogger(__name__)

REQUIRED_TABLES = frozenset(
    {
        "users",
        "subscriptions",
        "payments",
        "payment_transactions",
        "background_jobs",
        "support_tickets",
        "support_ticket_messages",
        "support_conversations",
        "support_conversation_messages",
    }
)

REQUIRED_COMMANDS = frozenset(
    {
        "start",
        "admin",
        "sham_cash_link",
        "ban_user_bot",
        "ban_user_channels",
        "help",
        "healthcheck",
    }
)

REQUIRED_JOB_NAMES = frozenset(
    {
        "admin-error-reports",
        "durable-background-worker",
        "database-backup",
        "cleanup-spam-trackers",
        "cleanup-logged-messages",
        "referral-membership-check",
        "referral-channel-notifications",
        "cleanup-expired-payment-links",
        "expire-due-offer-claims",
        "cleanup-expired-individual-orders",
        "cleanup-temp-broadcast-messages",
    }
)


def _check_configuration() -> tuple[str, bool, str]:
    try:
        validate_config(CFG)
    except Exception as exc:
        logger.warning("Health check: configuration validation failed (%s)", type(exc).__name__)
        return "إعدادات التشغيل", False, "إعدادات التوكن أو المشرفين غير صالحة"
    return "إعدادات التشغيل", True, "مقبولة"


def _check_database_sync() -> tuple[str, bool, str]:
    try:
        with db_lock:
            conn = get_db()
            quick_rows = [str(row[0]) for row in conn.execute("PRAGMA quick_check").fetchall()]
            existing_tables = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            foreign_key_rows = conn.execute("PRAGMA foreign_key_check").fetchmany(10)

        missing_tables = sorted(REQUIRED_TABLES - existing_tables)
        quick_ok = quick_rows == ["ok"]
        foreign_keys_ok = not foreign_key_rows
        healthy = quick_ok and not missing_tables and foreign_keys_ok
        if healthy:
            detail = f"SQLite سليم؛ {len(REQUIRED_TABLES)} جداول أساسية موجودة"
        else:
            issues = []
            if not quick_ok:
                issues.append("فشل فحص SQLite")
            if missing_tables:
                issues.append("جداول ناقصة: " + ", ".join(missing_tables))
            if not foreign_keys_ok:
                count = len(foreign_key_rows)
                suffix = " أو أكثر" if count == 10 else ""
                issues.append(f"مخالفات مفاتيح خارجية: {count}{suffix}")
            detail = "; ".join(issues)
        return "قاعدة البيانات", healthy, detail
    except Exception as exc:
        logger.warning("Health check: database inspection failed (%s)", type(exc).__name__)
        return "قاعدة البيانات", False, f"تعذر الفحص ({type(exc).__name__})"


def _check_command_handlers(application) -> tuple[str, bool, str]:
    registered_commands: set[str] = set()
    for handlers in getattr(application, "handlers", {}).values():
        for handler in handlers:
            if isinstance(handler, CommandHandler):
                registered_commands.update(str(command).lower() for command in handler.commands)

    missing = sorted(REQUIRED_COMMANDS - registered_commands)
    if missing:
        return "تسجيل أوامر البوت", False, "أوامر ناقصة: " + ", ".join(missing)
    return "تسجيل أوامر البوت", True, f"{len(REQUIRED_COMMANDS)} أوامر أساسية مسجلة"


def _check_error_handler(application) -> tuple[str, bool, str]:
    error_handlers = getattr(application, "error_handlers", {})
    installed = any(
        getattr(callback, "__name__", "") == "global_error_handler"
        for callback in error_handlers
    )
    return (
        "معالج الأخطاء",
        installed,
        "مسجل" if installed else "معالج الأخطاء العام غير مسجل",
    )


def _check_job_queue(application) -> tuple[str, bool, str]:
    job_queue = getattr(application, "job_queue", None)
    if job_queue is None:
        return "المهام الخلفية", False, "JobQueue غير متاح"

    try:
        jobs = job_queue.jobs()
        registered_names = {str(job.name) for job in jobs}
        missing = sorted(REQUIRED_JOB_NAMES - registered_names)
        scheduler = getattr(job_queue, "scheduler", None)
        scheduler_running = bool(getattr(scheduler, "running", False))
        if missing:
            return "المهام الخلفية", False, "مهام ناقصة: " + ", ".join(missing)
        if not scheduler_running:
            return "المهام الخلفية", False, "المجدول غير نشط"
        return "المهام الخلفية", True, f"المجدول نشط و{len(REQUIRED_JOB_NAMES)} مهام أساسية مسجلة"
    except Exception as exc:
        logger.warning("Health check: JobQueue inspection failed (%s)", type(exc).__name__)
        return "المهام الخلفية", False, f"تعذر الفحص ({type(exc).__name__})"


async def _check_telegram_connection(application) -> tuple[str, bool, str]:
    try:
        await application.bot.get_me(
            connect_timeout=10,
            read_timeout=10,
            write_timeout=10,
            pool_timeout=5,
        )
    except Exception as exc:
        logger.warning("Health check: Telegram API request failed (%s)", type(exc).__name__)
        return "اتصال Telegram", False, f"فشل طلب getMe ({type(exc).__name__})"
    return "اتصال Telegram", True, "الاتصال والتوكن صالحان"


async def collect_health_checks(application) -> list[tuple[str, bool, str]]:
    """Run read-only configuration, DB, Telegram, handler, and job checks."""
    database_result = await asyncio.to_thread(_check_database_sync)
    telegram_result = await _check_telegram_connection(application)
    return [
        _check_configuration(),
        database_result,
        telegram_result,
        _check_command_handlers(application),
        _check_error_handler(application),
        _check_job_queue(application),
    ]


def format_health_report(checks: list[tuple[str, bool, str]]) -> str:
    failures = sum(not ok for _, ok, _ in checks)
    lines = ["🩺 فحص الحالة الأساسية للبوت"]
    lines.extend(
        f"{'✅' if ok else '❌'} {name}: {detail}"
        for name, ok, detail in checks
    )
    if failures:
        lines.append(f"النتيجة: فشل {failures} من {len(checks)} فحوص.")
    else:
        lines.append(f"النتيجة: نجحت الفحوص الأساسية كلها ({len(checks)}).")
    lines.append("هذا الفحص لا ينفذ عمليات دفع ولا يختبر كل الأزرار والقنوات.")
    return "\n".join(lines)


@admin_only
async def cmd_healthcheck(update, context) -> None:
    """Run diagnostics on demand; only configured administrators can invoke it."""
    message = getattr(update, "effective_message", None)
    if message is None:
        return
    progress_message = await message.reply_text("⏳ جارٍ فحص حالة البوت، يرجى الانتظار...")
    checks = await collect_health_checks(context.application)
    await progress_message.edit_text(format_health_report(checks))


async def send_startup_health_report(application) -> None:
    """Run diagnostics after startup and send the result only to configured admins."""
    checks = await collect_health_checks(application)
    report = format_health_report(checks)
    for admin_id in ADMIN_IDS:
        try:
            await application.bot.send_message(chat_id=admin_id, text=report)
        except TelegramError as exc:
            logger.warning(
                "Could not deliver startup health report (%s)",
                type(exc).__name__,
            )


async def startup_healthcheck_job(context) -> None:
    await send_startup_health_report(context.application)
