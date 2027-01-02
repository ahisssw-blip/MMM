"""Independent individual-channel purchase path and its admin review actions."""

from __future__ import annotations

import html
import logging
import re
import datetime
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import ContextTypes

from config import ADMIN_IDS, load_individual_subscription_settings, load_single_private_channels
from database import (
    db_create_individual_channel_order,
    db_decide_individual_channel_order,
    db_get_individual_channel_order,
    db_get_individual_channel_payment_details,
    db_get_individual_auto_payment_enabled,
    db_get_individual_subscription_locked,
    db_get_individual_payment_timeout_minutes,
    db_claim_due_individual_channel_order_reminders,
    db_has_active_individual_channel_entitlement,
    db_list_expired_individual_order_messages,
    db_list_individual_channel_orders,
    db_list_individual_channel_payment_details,
    db_expire_due_individual_channel_orders,
    db_remove_individual_channel_order_message,
    db_set_individual_channel_payment_details,
    db_set_individual_auto_payment_enabled,
    db_set_individual_subscription_locked,
    db_set_individual_payment_timeout_minutes,
    db_track_individual_channel_order_message,
    db_clear_individual_channel_payment_details,
    db_set_individual_channel_instructions,
    db_set_individual_channel_payment_proof,
    db_retry_individual_channel_order_reminder,
)

logger = logging.getLogger(__name__)

METHODS = {
    "sham_syp": ("شام كاش — ليرة سورية", "SYP", "price_syp"),
    "sham_usd": ("شام كاش — دولار", "USD", "price_usd"),
    "crypto": ("عملات رقمية USDT-BEP20", "USD", "price_usd"),
    "card": ("Visa / Mastercard", "USD", "price_usd"),
    "stars_gift": ("نجوم تلغرام", "STAR_GIFT", "price_stars"),
}

_LABELED_PAYMENT_CODE = re.compile(
    r"((?:كود(?: الدفع)?|الرمز|رمز الدفع|رقم الحساب|رقم التحويل|رقم العملية|"
    r"رقم الهاتف|رقم المستلم|المحفظة|wallet|account|code)\s*[:：-]?\s*)"
    r"([A-Za-z0-9+/_=-]{5,})",
    re.IGNORECASE,
)
_STANDALONE_PAYMENT_CODE = re.compile(r"\s*([A-Za-z0-9+/_=-]{5,})\s*")
_HTTPS_URL = re.compile(r'https://[^\s<>"\']+', re.IGNORECASE)


def _extract_checkout_url(instructions: str) -> tuple[str, str] | None:
    """Return a valid HTTPS checkout URL and the remaining explanatory text."""
    for match in _HTTPS_URL.finditer(str(instructions)):
        url = match.group(0).rstrip(".,;،؛!?")
        try:
            parsed = urlsplit(url)
            hostname = parsed.hostname
            parsed.port
        except ValueError:
            continue
        if (
            parsed.scheme.lower() != "https"
            or not hostname
            or parsed.username
            or parsed.password
        ):
            continue
        remaining = (
            str(instructions)[: match.start()]
            + str(instructions)[match.start() + len(url) :]
        ).strip()
        return url, remaining
    return None


def _deadline_label(order: dict[str, Any]) -> str:
    value = str(order.get("payment_deadline_at") or "")
    try:
        deadline = datetime.datetime.fromisoformat(value)
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=datetime.timezone.utc)
        try:
            local_timezone = ZoneInfo("Asia/Damascus")
        except Exception:
            local_timezone = datetime.timezone(datetime.timedelta(hours=3))
        local_deadline = deadline.astimezone(local_timezone)
        return f"{local_deadline.strftime('%Y-%m-%d %H:%M')} (بتوقيت دمشق)"
    except (OverflowError, TypeError, ValueError):
        return "غير محددة"


def _format_payment_instructions(instructions: str) -> str:
    """Render obvious payment codes as Telegram code entities for easy copying."""
    rendered = []
    for line in str(instructions).splitlines():
        standalone = _STANDALONE_PAYMENT_CODE.fullmatch(line)
        if standalone:
            rendered.append(f"<code>{html.escape(standalone.group(1))}</code>")
            continue
        match = _LABELED_PAYMENT_CODE.search(line)
        if not match:
            rendered.append(html.escape(line))
            continue
        rendered.append(
            html.escape(line[:match.start()])
            + html.escape(match.group(1))
            + f"<code>{html.escape(match.group(2))}</code>"
            + html.escape(line[match.end():])
        )
    return "\n".join(rendered)


def _catalog() -> list[dict[str, Any]]:
    return [c for c in load_single_private_channels() if c.get("active")]


def _channel(channel_key: str) -> dict[str, Any] | None:
    return next((c for c in _catalog() if c["id"] == channel_key), None)


def _individual_subscription_closed_view() -> tuple[str, InlineKeyboardMarkup]:
    return (
        "⏸ <b>الاشتراك بقناة واحدة متوقف حاليًا.</b>\n\n"
        "سيتم تفعيله في أوقات محددة، وسيتم نشر مواعيد التفعيل عبر القنوات العامة.",
        InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔙 رجــوع", callback_data="private_channels")]]
        ),
    )


def individual_channel_menu() -> tuple[str, InlineKeyboardMarkup]:
    if db_get_individual_subscription_locked():
        return _individual_subscription_closed_view()
    channels = _catalog()
    rows = []
    row = []
    for channel in channels:
        label = str(channel["name"])[:45]
        row.append(
            InlineKeyboardButton(
                label, callback_data=f"ich:channel:{channel['id']}", style="danger"
            )
        )
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="private_channels")])
    text = "🧩 <b>الاشتراك بقناة واحدة</b>\n\nاختر قناة لعرض وصفها المختصر والسعر وطرق الدفع.\nالاشتراك بقناة واحدة مستقل عن اشتراك VIP."
    if not channels:
        text += "\n\nلا توجد قنوات فردية مفعّلة حاليًا."
    return text, InlineKeyboardMarkup(rows)


async def show_individual_channel_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text, markup = individual_channel_menu()
    query = update.callback_query
    if query:
        await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    else:
        await update.effective_message.reply_text(
            text, reply_markup=markup, parse_mode=ParseMode.HTML
        )


def _money(value: Any, currency: str) -> str:
    try:
        amount = float(value)
    except (TypeError, ValueError):
        amount = 0
    if amount <= 0:
        return "غير محدد — اضبط السعر في channels.json"
    return f"{amount:g} {currency}"


def _channel_card(channel: dict[str, Any], user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    settings = load_individual_subscription_settings()
    payments = settings["payment_methods"]
    saved_payment_details = db_list_individual_channel_payment_details()
    active = db_has_active_individual_channel_entitlement(user_id, channel["id"])
    description = html.escape(str(channel.get("description") or "لم يُضف وصف بعد."))
    text = (
        f"📺 <b>{html.escape(str(channel['name']))}</b>\n\n{description}\n\n"
        f"المدة: {int(settings['duration_days'])} يومًا\n\n\n"
        f"شام كاش ل.س: <b>{html.escape(_money(channel.get('price_syp'), 'ليرة جديدة.'))}</b>\n\n"
        f"شام دولار/USDT/فيزا-ماستر كارد: <b>{html.escape(_money(channel.get('price_usd'), 'USD'))}</b>\n\n"
        f"نجوم تلغرام: <b>{html.escape(_money(channel.get('price_stars'), 'Stars'))}</b>"
    )
    rows = []
    if active:
        text += "\n\n✅ لديك استحقاق فعال لهذه القناة."
        rows.append([InlineKeyboardButton("🔗 فتح القناة", url=channel["url"])])
    else:
        for key, title, currency, price_key in (
            ("sham_syp", "شام كاش ليرة", "SYP", "price_syp"),
            ("sham_usd", "شام كاش دولار", "USD", "price_usd"),
            ("crypto", "عملات رقمية USDT-BEP20", "USD", "price_usd"),
            ("card", "Visa / Mastercard", "USD", "price_usd"),
            ("stars_gift", "نجوم تلغرام", "Stars", "price_stars"),
        ):
            ready = bool(payments.get(key)) and float(channel.get(price_key) or 0) > 0
            if key == "stars_gift":
                ready = (
                    ready
                    and (
                        (bool(settings.get("stars_recipient_username"))
                         and bool(settings.get("stars_gift_type")))
                        or bool(saved_payment_details.get("stars_gift"))
                    )
                )
            if ready:
                rows.append(
                    [InlineKeyboardButton(title, callback_data=f"ich:method:{channel['id']}:{key}")]
                )
        if not rows:
            text += "\n\nلم تُضبط الأسعار أو طرق الدفع بعد؛ يرجى التواصل مع الإدارة."
    rows.append([InlineKeyboardButton("🔙 قائمة القنوات", callback_data="ich:list")])
    return text, InlineKeyboardMarkup(rows)


def _format_amount(channel: dict[str, Any], method: str) -> tuple[str, str]:
    title, currency, price_key = METHODS[method]
    try:
        amount = float(channel.get(price_key) or 0)
    except (TypeError, ValueError):
        amount = 0
    return f"{amount:g}", currency


def _automatic_payment_instructions(order: dict[str, Any]) -> str:
    method_key = str(order.get("payment_method") or "")
    saved_details = db_get_individual_channel_payment_details(method_key)
    if saved_details:
        return saved_details
    if method_key == "stars_gift":
        settings = load_individual_subscription_settings()
        username = str(settings.get("stars_recipient_username") or "").strip().lstrip("@")
        gift_type = str(settings.get("stars_gift_type") or "").strip()
        if username and gift_type:
            return f"أرسل هدية Telegram من نوع {gift_type} إلى @{username}."
    return ""


async def _notify_order_admins(
    context: ContextTypes.DEFAULT_TYPE,
    order: dict[str, Any],
    auto_sent_details: str = "",
    auto_issue: str = "",
) -> None:
    name = " ".join(x for x in (order.get("first_name"), order.get("last_name")) if x) or "بدون اسم"
    username = f"@{order['username']}" if order.get("username") else "لا يوجد"
    saved_details = _automatic_payment_instructions(order)
    if auto_sent_details:
        payment_status = "✅ أُرسلت بيانات الدفع تلقائيًا؛ المستخدم بانتظار الدفع."
    elif auto_issue:
        payment_status = (
            f"⚠️ لم يتم الإرسال التلقائي: {html.escape(auto_issue)} "
            "أرسل البيانات يدويًا لهذا الطلب."
        )
    elif saved_details:
        payment_status = "توجد بيانات دفع محفوظة؛ أرسلها من زر الإرسال بعد مراجعة الطلب."
    else:
        payment_status = "أرسل تعليمات الدفع يدويًا بعد مراجعة الطلب، ثم طابق الدفع ووافق عليه."
    text = (
        "🧩 <b>طلب اشتراك بقناة واحدة</b>\n\n"
        f"رقم الطلب: <code>#{int(order['id'])}</code>\n"
        f"القناة: <b>{html.escape(str(order['channel_name']))}</b>\n"
        f"الدفع: {html.escape(METHODS.get(order['payment_method'], (order['payment_method'],))[0])}\n"
        f"المبلغ: <b>{html.escape(str(order['amount']))} {html.escape(str(order['currency']))}</b>\n"
        f"مهلة الدفع حتى: <b>{html.escape(_deadline_label(order))}</b>\n"
        f"المستخدم: {html.escape(name)} ({html.escape(username)})\n"
        f"المعرّف: <code>{int(order['user_id'])}</code>\n\n"
        f"{payment_status} لا تطلب بيانات البطاقة أو CVV في المحادثة."
    )
    keyboard_rows = []
    if not auto_sent_details:
        keyboard_rows.append(
            [InlineKeyboardButton("📨 إرسال تعليمات الدفع", callback_data=f"adm_ich:send:{order['id']}")]
        )
    keyboard_rows.extend(
        [
            [InlineKeyboardButton("📋 تفاصيل الطلب", callback_data=f"adm_ich:detail:{order['id']}")],
            [InlineKeyboardButton("❌ رفض الطلب", callback_data=f"adm_ich:reject:{order['id']}")],
        ]
    )
    keyboard = InlineKeyboardMarkup(keyboard_rows)
    for admin_id in ADMIN_IDS:
        try:
            sent = await context.bot.send_message(
                chat_id=admin_id, text=text, reply_markup=keyboard, parse_mode=ParseMode.HTML
            )
            db_track_individual_channel_order_message(
                int(order["id"]), int(admin_id), int(sent.message_id), "admin_order"
            )
        except TelegramError:
            logger.warning("Could not notify admin about individual channel order %s", order["id"])
        if auto_sent_details:
            auto_notice = (
                "✅ <b>تم إرسال بيانات الدفع تلقائيًا</b>\n"
                f"الطلب: <code>#{int(order['id'])}</code>\n"
                f"المستخدم: {html.escape(name)} ({html.escape(username)}) — "
                f"<code>{int(order['user_id'])}</code>\n"
                f"القناة: <b>{html.escape(str(order['channel_name']))}</b>\n"
                "الحالة: بانتظار الدفع.\n\n"
                f"<b>البيانات المرسلة:</b>\n<pre>{html.escape(auto_sent_details)}</pre>"
            )
            try:
                sent = await context.bot.send_message(
                    chat_id=admin_id, text=auto_notice, parse_mode=ParseMode.HTML
                )
                db_track_individual_channel_order_message(
                    int(order["id"]), int(admin_id), int(sent.message_id), "admin_auto_payment"
                )
            except TelegramError:
                logger.warning(
                    "Could not send auto-payment details to admin for order %s", order["id"]
                )


async def _send_order_instructions(
    context: ContextTypes.DEFAULT_TYPE,
    order: dict[str, Any],
    actor_id: int,
    instructions: str,
) -> bool:
    checkout_url = None
    display_instructions = instructions
    if str(order.get("payment_method") or "") == "card":
        checkout = _extract_checkout_url(instructions)
        if not checkout:
            return False
        checkout_url, display_instructions = checkout
    current_order = db_get_individual_channel_order(int(order["id"]))
    if (
        not current_order
        or current_order.get("status") not in {"pending", "instructions_sent"}
        or str(current_order.get("payment_proof_type") or "").strip()
    ):
        return False
    now = datetime.datetime.now(datetime.timezone.utc)
    deadline = (now + datetime.timedelta(minutes=db_get_individual_payment_timeout_minutes())).isoformat()
    message_order = {**current_order, "payment_deadline_at": deadline}
    keyboard_rows = []
    if checkout_url:
        keyboard_rows.append(
            [
                InlineKeyboardButton(
                    "💳 ادفع الآن عبر Visa / Mastercard",
                    url=checkout_url,
                    style="success",
                )
            ]
        )
    keyboard_rows.append(
        [
            InlineKeyboardButton(
                "📤 إرسال إثبات الدفع", callback_data=f"ich:proof:{int(order['id'])}"
            )
        ]
    )
    extra_instructions = _format_payment_instructions(display_instructions)
    if checkout_url:
        extra_instructions = "\n\n".join(
            part for part in (extra_instructions, "أكمل الدفع عبر الزر أدناه.") if part
        )
    if extra_instructions:
        extra_instructions += "\n\n"
    try:
        sent_message = await context.bot.send_message(
            chat_id=int(order["user_id"]),
            text=(
                f"💳 <b>تعليمات الدفع لطلبك #{int(order['id'])}</b>\n\n"
                f"القناة: <b>{html.escape(str(order['channel_name']))}</b>\n\n"
                f"المبلغ: <b>{html.escape(str(order['amount']))} {html.escape(str(order['currency']))}</b>\n\n"
                f"مهلة الدفع حتى: <b>{html.escape(_deadline_label(message_order))}</b>\n\n"
                f"{extra_instructions}"
                "بعد الدفع اضغط «إرسال إثبات الدفع» وأرسل رقم العملية أو صورة الإيصال أو ملف PDF.\n"
                "ثم يتم تفعيل الاشتراك لك بشكل آلي"
            ),
            reply_markup=InlineKeyboardMarkup(keyboard_rows),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except TelegramError:
        logger.warning("Could not send payment instructions for individual order %s", order["id"])
        return False
    try:
        saved = db_set_individual_channel_instructions(
            int(order["id"]), actor_id, instructions, payment_deadline_at=deadline
        )
    except Exception:
        logger.exception("Could not save delivered payment instructions for order %s", order["id"])
        saved = False
    if not saved:
        try:
            await context.bot.delete_message(
                chat_id=int(order["user_id"]), message_id=int(sent_message.message_id)
            )
        except TelegramError:
            try:
                await context.bot.edit_message_text(
                    chat_id=int(order["user_id"]),
                    message_id=int(sent_message.message_id),
                    text="تعذر اعتماد تعليمات الدفع لهذا الطلب؛ تواصل مع الإدارة قبل الدفع.",
                    reply_markup=None,
                )
            except TelegramError:
                logger.error("Could not redact unregistered payment instructions order=%s", order["id"])
        return False
    db_track_individual_channel_order_message(
        int(order["id"]), int(order["user_id"]), int(sent_message.message_id),
        "payment_instructions",
    )
    return True


async def handle_individual_channel_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE, data: str
) -> bool:
    if not data.startswith("ich:"):
        return False
    query = update.callback_query
    user = update.effective_user
    parts = data.split(":")
    if len(parts) == 3 and parts[1] == "proof" and parts[2].isdigit():
        order_id = int(parts[2])
        order = db_get_individual_channel_order(order_id)
        if (
            not order
            or int(order["user_id"]) != int(user.id)
            or order["status"] != "instructions_sent"
            or not order.get("payment_instructions")
        ):
            await query.answer("لا يوجد طلب بانتظار إثبات الدفع لهذا الحساب.", show_alert=True)
            return True
        context.user_data["individual_payment_proof_order_id"] = order_id
        prompt_message = await context.bot.send_message(
            chat_id=user.id,
            text=(
                f"أرسل الآن إثبات الدفع للطلب <b>#{order_id}</b>:\n"
                "• رقم العملية كنص، أو\n• صورة واضحة للإيصال، أو\n• ملف PDF.\n\n"
                "سيتم التحقق الآلي من صحة المرفق ويتم ادخالك بشكل فوري."
            ),
            parse_mode=ParseMode.HTML,
        )
        db_track_individual_channel_order_message(
            order_id, user.id, int(prompt_message.message_id), "user_proof_prompt"
        )
        return True
    if db_get_individual_subscription_locked():
        text, markup = _individual_subscription_closed_view()
        await query.answer("الاشتراك بقناة واحدة متوقف حاليًا.", show_alert=True)
        await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        return True
    if len(parts) == 2 and parts[1] == "list":
        await show_individual_channel_menu(update, context)
        return True
    if len(parts) == 3 and parts[1] == "channel":
        channel = _channel(parts[2])
        if not channel:
            await query.answer("هذه القناة غير متاحة.", show_alert=True)
            return True
        text, markup = _channel_card(channel, user.id)
        await query.edit_message_text(
            text, reply_markup=markup, parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )
        return True
    if len(parts) == 4 and parts[1] == "method":
        channel = _channel(parts[2])
        method = parts[3]
        if not channel or method not in METHODS:
            await query.answer("بيانات الطلب غير صالحة.", show_alert=True)
            return True
        settings = load_individual_subscription_settings()
        price_key = METHODS[method][2]
        if not settings["payment_methods"].get(method) or float(channel.get(price_key) or 0) <= 0:
            await query.answer("طريقة الدفع أو السعر غير مضبوط.", show_alert=True)
            return True
        if method == "stars_gift" and not (
            (settings.get("stars_recipient_username") and settings.get("stars_gift_type"))
            or db_get_individual_channel_payment_details("stars_gift")
        ):
            await query.answer("نجوم تلغرام غير مكتملة.", show_alert=True)
            return True
        amount, currency = _format_amount(channel, method)
        method_name = METHODS[method][0]
        details = ""
        if method == "stars_gift":
            details = "\nتتم المراجعة الآلية."
        text = (
            f"تأكيد إنشاء الطلب؟\n\nالقناة: <b>{html.escape(channel['name'])}</b>\n"
            f"طريقة الدفع: <b>{html.escape(method_name)}</b>\n"
            f"المبلغ: <b>{html.escape(amount)} {html.escape(currency)}</b>"
            f"{details}\n\nبعد التأكيد يتم انشاء بوابة اشتراك افرادي خاصة لك؛\nويتم إرسال بيانات الدفع المناسبة لك."
        )
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✅ تأكيد وإنشاء الطلب",
                        callback_data=f"ich:confirm:{channel['id']}:{method}",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "🔙 اختيار طريقة أخرى", callback_data=f"ich:channel:{channel['id']}"
                    )
                ],
            ]
        )
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        return True
    if len(parts) == 4 and parts[1] == "confirm":
        channel = _channel(parts[2])
        method = parts[3]
        if not channel or method not in METHODS:
            await query.answer("بيانات الطلب غير صالحة.", show_alert=True)
            return True
        settings = load_individual_subscription_settings()
        price_key = METHODS[method][2]
        if not settings["payment_methods"].get(method) or float(channel.get(price_key) or 0) <= 0:
            await query.answer("طريقة الدفع أو السعر غير مضبوط.", show_alert=True)
            return True
        amount, currency = _format_amount(channel, method)
        order_id, result = db_create_individual_channel_order(
            user.id, channel["id"], channel["name"], method, amount, currency
        )
        if result == "locked":
            text, markup = _individual_subscription_closed_view()
            await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
            return True
        if result == "already_active":
            await query.answer("اشتراكك في هذه القناة فعال بالفعل.", show_alert=True)
            return True
        if result in {"cooldown", "proof_pending"}:
            active_order = db_get_individual_channel_order(int(order_id))
            active_order = active_order or {}
            if result == "proof_pending":
                blocked_reason = (
                    f"أرسلْت إثبات الدفع للطلب رقم <b>#{int(order_id)}</b>، "
                    "وهو بانتظار المراجعة. لا يمكن فتح طلب آخر الآن."
                )
            elif active_order.get("status") == "pending":
                blocked_reason = (
                    f"طلبك الأول رقم <b>#{int(order_id)}</b> للقناة "
                    f"<b>{html.escape(str(active_order.get('channel_name') or ''))}</b> "
                    "ما زال بانتظار المعالجة. لا يمكن فتح طلب آخر قبل انتهاء مهلة الدفع."
                )
            else:
                blocked_reason = (
                    f"لديك طلب مفتوح رقم <b>#{int(order_id)}</b> للقناة "
                    f"<b>{html.escape(str(active_order.get('channel_name') or ''))}</b>. "
                    "لا يمكن فتح طلب آخر قبل انتهاء مهلة الدفع."
                )
            if result == "cooldown":
                blocked_reason += f"\nمهلة الطلب الحالي تنتهي في <b>{html.escape(_deadline_label(active_order))}</b>."
            blocked_text = "⏳ <b>لم يتم إنشاء طلب جديد.</b>\n\n" + blocked_reason
            markup = InlineKeyboardMarkup(
                [[InlineKeyboardButton("قنوات الاشتراك الفردي", callback_data="ich:list")]]
            )
            try:
                await query.answer()
            except TelegramError:
                logger.debug("Could not acknowledge blocked individual-order callback")
            try:
                await query.edit_message_text(
                    blocked_text, reply_markup=markup, parse_mode=ParseMode.HTML
                )
            except TelegramError:
                await context.bot.send_message(
                    chat_id=int(user.id),
                    text=blocked_text,
                    reply_markup=markup,
                    parse_mode=ParseMode.HTML,
                )
            return True
        if not order_id:
            await query.answer("تعذر تسجيل الطلب. حاول لاحقًا.", show_alert=True)
            return True
        order = db_get_individual_channel_order(order_id)
        if result == "created" and order:
            auto_sent_details = ""
            auto_issue = ""
            if db_get_individual_auto_payment_enabled():
                saved_details = _automatic_payment_instructions(order)
                if not saved_details:
                    auto_issue = "لا توجد بيانات محفوظة لهذه الطريقة"
                elif await _send_order_instructions(
                    context, order, 0, saved_details
                ):
                    auto_sent_details = saved_details
                else:
                    auto_issue = "تعذر إرسال البيانات إلى المستخدم"
            order = db_get_individual_channel_order(order_id) or order
            await _notify_order_admins(
                context, order, auto_sent_details, auto_issue
            )
        if order and order.get("payment_instructions"):
            result_text = (
                f"✅ طلبك رقم <code>#{order_id}</code> مسجّل مسبقًا للقناة "
                f"<b>{html.escape(channel['name'])}</b>.\n"
                "يرجى متابعة رسائل البوت لإكمال الدفع.\n"
                f"مهلة الدفع حتى: <b>{html.escape(_deadline_label(order))}</b>."
            )
        else:
            result_text = (
                f"✅ تم تسجيل طلبك رقم <code>#{order_id}</code> للقناة\n"
                f"<b>{html.escape(channel['name'])}</b>.\n"
                "يرجى متابعة رسائل البوت لإكمال الدفع.\n"
                f"مهلة الدفع حتى: <b>{html.escape(_deadline_label(order or {}))}</b>."
            )
        await query.edit_message_text(
            result_text,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("قنوات الاشتراك الفردي", callback_data="ich:list")]]
            ),
            parse_mode=ParseMode.HTML,
        )
        callback_message = getattr(query, "message", None)
        callback_message_id = getattr(callback_message, "message_id", None)
        if result == "created" and callback_message_id:
            db_track_individual_channel_order_message(
                int(order_id), int(user.id), int(callback_message_id), "user_order"
            )
        return True
    await query.answer("الإجراء غير معروف.", show_alert=True)
    return True


def individual_orders_view() -> tuple[str, InlineKeyboardMarkup]:
    orders = db_list_individual_channel_orders()
    rows = []
    for order in orders:
        label = f"#{order['id']} {order['channel_name']} — {order['amount']} {order['currency']}"[
            :60
        ]
        rows.append([InlineKeyboardButton(label, callback_data=f"adm_ich:detail:{order['id']}")])
    rows.append([InlineKeyboardButton("🔙 إعداد الاشتراك الفردي", callback_data="adm_ich:settings")])
    return (
        "🧩 <b>طلبات الاشتراك بقناة واحدة</b>\n\nاختر طلبًا لمراجعته. الطلبات التي أُرسلت تعليماتها تبقى هنا حتى الموافقة أو الرفض.",
        InlineKeyboardMarkup(rows),
    )


def individual_payment_settings_view() -> tuple[str, InlineKeyboardMarkup]:
    saved = db_list_individual_channel_payment_details()
    rows = [
        [
            InlineKeyboardButton(
                f"{title} — {'مضبوطة' if saved.get(key) else 'غير مضبوطة'}",
                callback_data=f"adm_ich:payinfo:{key}",
            )
        ]
        for key, (title, _, _) in METHODS.items()
    ]
    timeout_minutes = db_get_individual_payment_timeout_minutes()
    auto_payment_enabled = db_get_individual_auto_payment_enabled()
    subscription_locked = db_get_individual_subscription_locked()
    rows.append(
        [
            InlineKeyboardButton(
                f"⏳ مهلة الدفع: {timeout_minutes} دقيقة",
                callback_data="adm_ich:timeout",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                f"⚡ الإرسال التلقائي لبيانات الدفع: {'مفعّل' if auto_payment_enabled else 'موقوف'}",
                callback_data="adm_ich:auto_payment",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                f"🔒 لوحة الاشتراك بقناة واحدة: {'مغلقة' if subscription_locked else 'مفتوحة'}",
                callback_data="adm_ich:subscription_lock",
            )
        ]
    )
    rows.append([InlineKeyboardButton("📋 طلبات الاشتراك الفردي", callback_data="adm_ich:orders")])
    rows.append([InlineKeyboardButton("🔙 إعدادات البوت", callback_data="adm_section:settings")])
    return (
        "💳 <b>إعداد الاشتراك الفردي</b>\n\n"
        "اضبط بيانات الاستلام لكل طريقة مرة واحدة؛ تُحفظ في قاعدة بيانات البوت وتبقى حتى تغيّرها. "
        "عند تفعيل الإرسال التلقائي تُرسل البيانات المحفوظة فور تأكيد الطلب ويُشعَر الأدمن بالتفاصيل؛ "
        "إذا لم توجد بيانات محفوظة لطريقة ما، يُترك الطلب للمراجعة والإرسال اليدوي. "
        "التغيير يطبّق على الطلبات الجديدة فقط.\n"
        "يمكن إغلاق لوحة الاشتراك بقناة واحدة مؤقتًا؛ وسيظهر للمستخدمين إشعار بالتوقف ومواعيد التفعيل المنشورة في القنوات العامة.\n"
        "تبدأ مهلة الدفع عند إرسال بيانات الدفع للمستخدم؛ وعند انتهائها بلا إثبات، يُغلق الطلب وتُزال بياناته ورسائله.",
        InlineKeyboardMarkup(rows),
    )


def individual_payment_detail_view(method_key: str) -> tuple[str, InlineKeyboardMarkup]:
    title = METHODS[method_key][0]
    instructions = db_get_individual_channel_payment_details(method_key)
    display = html.escape(instructions) if instructions else "لا توجد بيانات محفوظة لهذه الطريقة."
    rows = [
        [InlineKeyboardButton("✏️ ضبط / تحديث البيانات", callback_data=f"adm_ich:setpay:{method_key}")]
    ]
    if instructions:
        rows.append(
            [InlineKeyboardButton("🗑 حذف البيانات المحفوظة", callback_data=f"adm_ich:clearpay:{method_key}")]
        )
    rows.append([InlineKeyboardButton("🔙 طرق الدفع", callback_data="adm_ich:settings")])
    return (
        f"💳 <b>{html.escape(title)}</b>\n\n{display}",
        InlineKeyboardMarkup(rows),
    )


def _order_detail(order: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    name = " ".join(x for x in (order.get("first_name"), order.get("last_name")) if x) or "بدون اسم"
    status_label = str(order.get("status") or "")
    proof_type = str(order.get("payment_proof_type") or "")
    proof_labels = {"reference": "رقم عملية", "photo": "صورة إيصال", "pdf": "ملف PDF"}
    if proof_type == "reference":
        proof_status = f"{proof_labels[proof_type]}: <code>{html.escape(str(order.get('payment_proof_value') or ''))}</code>"
    elif proof_type:
        proof_status = f"{proof_labels.get(proof_type, 'مرفق')} — وصل إشعار الملف إلى الأدمن"
    else:
        proof_status = "بانتظار المستخدم"
    text = (
        f"🧩 <b>طلب قناة فردي #{int(order['id'])}</b>\n\n"
        f"القناة: <b>{html.escape(str(order['channel_name']))}</b>\n"
        f"المستخدم: {html.escape(name)} — <code>{int(order['user_id'])}</code>\n"
        f"طريقة الدفع: {html.escape(METHODS.get(order['payment_method'], (order['payment_method'],))[0])}\n"
        f"المبلغ: <b>{html.escape(str(order['amount']))} {html.escape(str(order['currency']))}</b>\n"
        f"مهلة الدفع حتى: <b>{html.escape(_deadline_label(order))}</b>\n"
        f"الحالة: <b>{html.escape(status_label)}</b>\n"
        f"تعليمات مرسلة: {html.escape(str(order.get('payment_instructions') or 'لم تُرسل'))}\n"
        f"إثبات الدفع: {proof_status}"
    )
    rows = []
    if status_label in {"pending", "instructions_sent"}:
        rows = [
            [
                InlineKeyboardButton(
                    "📨 إرسال / تحديث تعليمات الدفع", callback_data=f"adm_ich:send:{order['id']}"
                )
            ]
        ]
        if status_label == "instructions_sent" and proof_type:
            rows.append(
                [
                    InlineKeyboardButton(
                        "✅ مطابقة الدفع والموافقة", callback_data=f"adm_ich:approve:{order['id']}"
                    )
                ]
            )
        rows.append(
            [InlineKeyboardButton("❌ رفض الطلب", callback_data=f"adm_ich:reject:{order['id']}")]
        )
    rows.append([InlineKeyboardButton("🔙 قائمة الطلبات", callback_data="adm_ich:home")])
    return text, InlineKeyboardMarkup(rows)


async def handle_individual_admin_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    query = update.callback_query
    data = query.data or ""
    if not data.startswith("adm_ich:"):
        return False
    if update.effective_user.id not in ADMIN_IDS:
        await query.answer("هذا الإجراء للأدمن فقط.", show_alert=True)
        return True
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    if action == "settings":
        pending_action = context.user_data.get("admin_action")
        if isinstance(pending_action, dict) and pending_action.get("kind") == "individual_payment_timeout":
            context.user_data.pop("admin_action", None)
        text, markup = individual_payment_settings_view()
        await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        return True
    if action == "auto_payment":
        enabled = not db_get_individual_auto_payment_enabled()
        db_set_individual_auto_payment_enabled(enabled)
        text, markup = individual_payment_settings_view()
        await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        return True
    if action == "subscription_lock":
        locked = not db_get_individual_subscription_locked()
        db_set_individual_subscription_locked(locked)
        text, markup = individual_payment_settings_view()
        await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        return True
    if action == "timeout":
        context.user_data["admin_action"] = {"kind": "individual_payment_timeout"}
        await query.edit_message_text(
            "أرسل مهلة الدفع بالدقائق كرقم من 1 إلى 10080 (حتى 7 أيام).\n"
            "تبدأ المهلة عند إرسال بيانات الدفع للمستخدم، لا عند إنشاء الطلب. ويُسمح بطلب مفتوح واحد لكل مستخدم. "
            "يسري التغيير على الطلبات الجديدة فقط؛ الطلبات الحالية تحتفظ بموعدها الأصلي.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("إلغاء", callback_data="adm_ich:settings")]]
            ),
        )
        return True
    if action == "payinfo" and len(parts) == 3 and parts[2] in METHODS:
        text, markup = individual_payment_detail_view(parts[2])
        await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        return True
    if action == "setpay" and len(parts) == 3 and parts[2] in METHODS:
        method_key = parts[2]
        context.user_data["admin_action"] = {
            "kind": "individual_payment_details",
            "method_key": method_key,
        }
        delivery_note = (
            "قد تُرسل تلقائيًا للطلبات الجديدة عند تفعيل الخيار من إعدادات الدفع. "
            if db_get_individual_auto_payment_enabled()
            else "يرسلها الأدمن يدويًا للطلب بعد مراجعته. "
        )
        prompt = (
            f"أرسل الآن بيانات الاستلام الثابتة لطريقة {METHODS[method_key][0]}.\n"
            f"ستبقى محفوظة حتى تغيّرها؛ {delivery_note}"
            "أرسل رسالة نصية حتى 3500 حرف.\n"
            "اجعل كل كود أو رقم استلام في سطر مستقل، أو اكتبه بعد عنوان مثل «رقم الحساب:»؛ "
            "سيظهر للمستخدم بتنسيق قابل للنسخ."
        )
        if method_key == "card":
            prompt += "\nاستخدم رابط دفع HTTPS مستضافًا فقط؛ لا تحفظ أو تطلب أرقام البطاقات أو CVV."
        await query.edit_message_text(
            prompt,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("إلغاء", callback_data=f"adm_ich:payinfo:{method_key}")]]
            ),
        )
        return True
    if action == "clearpay" and len(parts) == 3 and parts[2] in METHODS:
        db_clear_individual_channel_payment_details(parts[2])
        text, markup = individual_payment_detail_view(parts[2])
        await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        return True
    if action == "home":
        text, markup = individual_orders_view()
        await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        return True
    if action == "detail" and len(parts) == 3 and parts[2].isdigit():
        order = db_get_individual_channel_order(int(parts[2]))
        if not order:
            await query.answer("الطلب غير موجود.", show_alert=True)
            return True
        text, markup = _order_detail(order)
        await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        return True
    if action == "send" and len(parts) == 3 and parts[2].isdigit():
        order = db_get_individual_channel_order(int(parts[2]))
        if not order or order["status"] not in {"pending", "instructions_sent"}:
            await query.answer("الطلب غير قابل للتحديث.", show_alert=True)
            return True
        saved_details = _automatic_payment_instructions(order)
        if saved_details:
            await query.edit_message_text(
                f"توجد بيانات دفع محفوظة لطريقة {html.escape(METHODS[order['payment_method']][0])}.\n"
                f"الطلب <code>#{int(order['id'])}</code> لم تُرسل له بيانات جديدة بعد. اختر الإجراء:",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "📨 إرسال البيانات المحفوظة للمستخدم",
                                callback_data=f"adm_ich:send_saved:{order['id']}",
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                "✏️ كتابة تعليمات مخصصة لهذا الطلب",
                                callback_data=f"adm_ich:send_manual:{order['id']}",
                            )
                        ],
                        [InlineKeyboardButton("🔙 تفاصيل الطلب", callback_data=f"adm_ich:detail:{order['id']}")],
                    ]
                ),
                parse_mode=ParseMode.HTML,
            )
            return True
        context.user_data["admin_action"] = {
            "kind": "individual_payment_instructions",
            "order_id": int(parts[2]),
        }
        await query.edit_message_text(
            f"أرسل الآن تعليمات الدفع الحالية للطلب <code>#{int(parts[2])}</code>.\n"
            "لطريقة Visa/Mastercard أرسل رابط checkout مستضافًا فقط؛ لا تطلب رقم البطاقة أو CVV.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("إلغاء", callback_data=f"adm_ich:detail:{parts[2]}")]]
            ),
            parse_mode=ParseMode.HTML,
        )
        return True
    if action in {"send_saved", "send_manual"} and len(parts) == 3 and parts[2].isdigit():
        order = db_get_individual_channel_order(int(parts[2]))
        if not order or order["status"] not in {"pending", "instructions_sent"}:
            await query.answer("الطلب غير قابل للتحديث.", show_alert=True)
            return True
        if action == "send_manual":
            context.user_data["admin_action"] = {
                "kind": "individual_payment_instructions",
                "order_id": int(parts[2]),
            }
            await query.edit_message_text(
                f"أرسل الآن تعليمات الدفع المخصصة للطلب <code>#{int(parts[2])}</code>.\n"
                "لطريقة Visa/Mastercard أرسل رابط checkout مستضافًا فقط؛ لا تطلب رقم البطاقة أو CVV.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("إلغاء", callback_data=f"adm_ich:detail:{parts[2]}")]]
                ),
                parse_mode=ParseMode.HTML,
            )
            return True
        saved_details = _automatic_payment_instructions(order)
        if not saved_details:
            await query.answer("لا توجد بيانات دفع محفوظة لهذه الطريقة.", show_alert=True)
            return True
        sent = await _send_order_instructions(
            context, order, update.effective_user.id, saved_details
        )
        if not sent:
            await query.edit_message_text(
                "تعذّر إرسال بيانات الدفع للمستخدم. تحقق من إمكانية مراسلته ثم أعد المحاولة أو أدخل تعليمات مخصصة.",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [InlineKeyboardButton("🔄 إعادة الإرسال", callback_data=f"adm_ich:send_saved:{order['id']}")],
                        [InlineKeyboardButton("✏️ إدخال تعليمات مخصصة", callback_data=f"adm_ich:send_manual:{order['id']}")],
                    ]
                ),
            )
            return True
        updated_order = db_get_individual_channel_order(int(order["id"])) or order
        text, markup = _order_detail(updated_order)
        await query.edit_message_text(
            "✅ أُرسلت بيانات الدفع المحفوظة للمستخدم. بعد مطابقة الدفع يمكنك الموافقة على الطلب.\n\n"
            + text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
        )
        return True
    if action in {"approve", "reject"} and len(parts) == 3 and parts[2].isdigit():
        order_id = int(parts[2])
        order = db_get_individual_channel_order(order_id)
        if not order:
            await query.answer("الطلب غير موجود.", show_alert=True)
            return True
        approved = action == "approve"
        settings = load_individual_subscription_settings()
        ok, decided, result = db_decide_individual_channel_order(
            order_id, update.effective_user.id, approved, int(settings["duration_days"])
        )
        if not ok:
            if result == "instructions_required":
                message = "أرسل تعليمات الدفع أولًا قبل الموافقة."
            elif result == "payment_proof_required":
                message = "لا يمكن الموافقة قبل أن يرسل المستخدم رقم العملية أو صورة/PDF للإيصال."
            else:
                message = "الطلب حُسم مسبقًا أو تعذر تحديثه."
            await query.answer(message, show_alert=True)
            return True
        text = "✅ تمت الموافقة وتفعيل الاستحقاق الفردي." if approved else "❌ تم رفض الطلب."
        await query.edit_message_text(
            text,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("قائمة الطلبات", callback_data="adm_ich:home")]]
            ),
        )
        try:
            if approved:
                channel = _channel(str(order["channel_key"]))
                message = f"✅ تمت مطابقة دفعتك والموافقة على اشتراكك الفردي في <b>{html.escape(str(order['channel_name']))}</b>.\nمدة الوصول: {int(settings['duration_days'])} يومًا."
                keyboard = (
                    InlineKeyboardMarkup(
                        [[InlineKeyboardButton("🔗 فتح القناة", url=channel["url"])]]
                    )
                    if channel
                    else None
                )
            else:
                message = f"تم رفض طلب الاشتراك الفردي رقم <code>#{order_id}</code>. يرجى التواصل مع الإدارة إذا احتجت إلى توضيح."
                keyboard = None
            await context.bot.send_message(
                chat_id=int(order["user_id"]),
                text=message,
                reply_markup=keyboard,
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            logger.warning(
                "Could not notify user after individual channel decision order=%s", order_id
            )
        return True
    await query.answer("تعذر تنفيذ الإجراء.", show_alert=True)
    return True


async def handle_individual_admin_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE, text: str
) -> bool:
    action = context.user_data.get("admin_action")
    if isinstance(action, dict) and action.get("kind") == "individual_payment_timeout":
        raw_minutes = str(text or "").strip()
        if not raw_minutes.isdecimal() or not db_set_individual_payment_timeout_minutes(
            int(raw_minutes) if raw_minutes.isdecimal() else 0
        ):
            await update.message.reply_text("أرسل عددًا صحيحًا من 1 إلى 10080 دقيقة.")
            return True
        minutes = int(raw_minutes)
        context.user_data.pop("admin_action", None)
        await update.message.reply_text(
            f"✅ تم ضبط مهلة الدفع على {minutes} دقيقة. يسري التغيير على الطلبات الجديدة فقط.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("💳 إعدادات الدفع الفردي", callback_data="adm_ich:settings")]]
            ),
        )
        return True
    if isinstance(action, dict) and action.get("kind") == "individual_payment_details":
        method_key = str(action.get("method_key") or "")
        if method_key not in METHODS:
            context.user_data.pop("admin_action", None)
            await update.message.reply_text("طريقة الدفع غير صالحة؛ افتح إعدادات الدفع من لوحة الإدارة.")
            return True
        instructions = str(text or "").strip()
        if not instructions or len(instructions) > 3500:
            await update.message.reply_text("البيانات فارغة أو أطول من الحد؛ أرسل نصًا حتى 3500 حرف.")
            return True
        if method_key == "card" and not _extract_checkout_url(instructions):
            await update.message.reply_text(
                "أرسل رابط checkout صالحًا يبدأ بـ HTTPS فقط، ولا ترسل بيانات البطاقة أو CVV."
            )
            return True
        if not db_set_individual_channel_payment_details(
            method_key, instructions, update.effective_user.id
        ):
            await update.message.reply_text("تعذر حفظ بيانات الدفع. تحقق من النص وحاول مجددًا.")
            return True
        context.user_data.pop("admin_action", None)
        delivery_note = (
            "قد تُرسل تلقائيًا للطلبات الجديدة ما دام خيار الإرسال التلقائي مفعّلًا."
            if db_get_individual_auto_payment_enabled()
            else "يستطيع الأدمن إرسالها يدويًا بعد مراجعة الطلب."
        )
        await update.message.reply_text(
            f"✅ تم حفظ بيانات {METHODS[method_key][0]}. ستبقى محفوظة حتى تغيّريها. {delivery_note}",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("💳 إعدادات بيانات الدفع", callback_data="adm_ich:settings")]]
            ),
        )
        return True
    if not isinstance(action, dict) or action.get("kind") != "individual_payment_instructions":
        return False
    order_id = int(action.get("order_id") or 0)
    order = db_get_individual_channel_order(order_id)
    if not order or order["status"] not in {"pending", "instructions_sent"}:
        context.user_data.pop("admin_action", None)
        await update.message.reply_text("لم يعد الطلب متاحًا لتحديث التعليمات.")
        return True
    instruction = str(text).strip()
    if not instruction or len(instruction) > 3500:
        await update.message.reply_text("التعليمات فارغة أو طويلة جدًا؛ أرسل نصًا حتى 3500 حرفًا.")
        return True
    if order.get("payment_method") == "card" and not _extract_checkout_url(instruction):
        await update.message.reply_text(
            "أرسل رابط checkout صالحًا يبدأ بـ HTTPS حتى يظهر للمستخدم كزر دفع. لا تطلب بيانات البطاقة أو CVV."
        )
        return True
    sent = await _send_order_instructions(
        context, order, update.effective_user.id, instruction
    )
    if not sent:
        await update.message.reply_text("تعذر حفظ أو إرسال التعليمات؛ تحقق من نصها وإمكانية مراسلة المستخدم.")
        return True
    context.user_data.pop("admin_action", None)
    try:
        await update.message.reply_text(
            "✅ تم حفظ التعليمات وإرسالها للمستخدم. سيُطلب منه إرسال رقم العملية أو صورة/PDF، ثم يصلك الإثبات للمراجعة.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "📋 مراجعة الطلب", callback_data=f"adm_ich:detail:{order_id}"
                        )
                    ]
                ]
            ),
        )
    except TelegramError:
        logger.exception(
            "Failed to send individual channel payment instructions order=%s", order_id
        )
        await update.message.reply_text(
            "حُفظت التعليمات، لكن تعذر إرسالها للمستخدم. تحقق من أنه بدأ محادثة البوت."
        )
    return True


async def _notify_payment_proof_admins(
    context: ContextTypes.DEFAULT_TYPE,
    order: dict[str, Any],
    source_message: Any,
) -> None:
    proof_type = str(order.get("payment_proof_type") or "")
    name = " ".join(x for x in (order.get("first_name"), order.get("last_name")) if x) or "بدون اسم"
    username = f"@{order['username']}" if order.get("username") else "لا يوجد"
    proof_value = str(order.get("payment_proof_value") or "")
    proof_text = (
        f"الإثبات: <code>{html.escape(proof_value)}</code>"
        if proof_type == "reference"
        else f"الإثبات: {'صورة إيصال' if proof_type == 'photo' else 'ملف PDF'} (مرفق أدناه)"
    )
    text = (
        "🔎 <b>وصل إثبات دفع — اشتراك قناة فردي</b>\n\n"
        f"الطلب: <code>#{int(order['id'])}</code>\n"
        f"القناة: <b>{html.escape(str(order['channel_name']))}</b>\n"
        f"المبلغ: <b>{html.escape(str(order['amount']))} {html.escape(str(order['currency']))}</b>\n"
        f"المستخدم: {html.escape(name)} ({html.escape(username)}) — <code>{int(order['user_id'])}</code>\n"
        f"{proof_text}\n\nراجع الإثبات وطابق العملية قبل الموافقة."
    )
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📋 تفاصيل الطلب", callback_data=f"adm_ich:detail:{order['id']}")],
            [InlineKeyboardButton("✅ مطابقة الدفع والموافقة", callback_data=f"adm_ich:approve:{order['id']}")],
            [InlineKeyboardButton("❌ رفض الطلب", callback_data=f"adm_ich:reject:{order['id']}")],
        ]
    )
    for admin_id in ADMIN_IDS:
        try:
            if proof_type in {"photo", "pdf"}:
                await context.bot.copy_message(
                    chat_id=admin_id,
                    from_chat_id=int(order["user_id"]),
                    message_id=int(source_message.message_id),
                )
            await context.bot.send_message(
                chat_id=admin_id, text=text, reply_markup=keyboard, parse_mode=ParseMode.HTML
            )
        except TelegramError:
            logger.warning("Could not deliver payment proof for individual order %s", order["id"])


async def handle_individual_payment_proof(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    """Consume a user's selected transaction reference, photo receipt, or PDF."""
    order_id = context.user_data.get("individual_payment_proof_order_id")
    if not order_id:
        return False
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return False
    try:
        order_id = int(order_id)
    except (TypeError, ValueError):
        context.user_data.pop("individual_payment_proof_order_id", None)
        return False
    order = db_get_individual_channel_order(order_id)
    if (
        not order
        or int(order["user_id"]) != int(user.id)
        or order["status"] != "instructions_sent"
    ):
        context.user_data.pop("individual_payment_proof_order_id", None)
        await message.reply_text("هذا الطلب لم يعد بانتظار إثبات دفع.")
        return True

    proof_type = ""
    proof_value = ""
    file_id = ""
    if getattr(message, "photo", None):
        proof_type = "photo"
        file_id = str(message.photo[-1].file_id)
        proof_value = str(message.caption or "").strip()
    elif getattr(message, "document", None):
        document = message.document
        filename = str(getattr(document, "file_name", "") or "").lower()
        mime_type = str(getattr(document, "mime_type", "") or "").lower()
        if mime_type != "application/pdf" and not filename.endswith(".pdf"):
            await message.reply_text("أرسل ملف PDF فقط، أو أرسل صورة الإيصال أو رقم العملية كنص.")
            return True
        proof_type = "pdf"
        file_id = str(document.file_id)
        proof_value = str(message.caption or "").strip()
    else:
        proof_value = str(message.text or message.caption or "").strip()
        if not proof_value or len(proof_value) > 1000:
            await message.reply_text("أرسل رقم العملية كنص (حتى 1000 حرف)، أو صورة واضحة، أو ملف PDF.")
            return True
        proof_type = "reference"

    if not db_set_individual_channel_payment_proof(
        order_id, user.id, proof_type, proof_value, file_id
    ):
        await message.reply_text("تعذر حفظ الإثبات. تأكد أن تعليمات الدفع أُرسلت ثم أعد المحاولة.")
        return True
    context.user_data.pop("individual_payment_proof_order_id", None)
    updated_order = db_get_individual_channel_order(order_id) or order
    await _notify_payment_proof_admins(context, updated_order, message)
    await message.reply_text(
        f"✅ وصل إثبات الدفع للطلب <b>#{order_id}</b>.\n"
        "سيتم تفعيل الاشتراك بعد المطابقة والموافقة الآلية.",
        parse_mode=ParseMode.HTML,
    )
    return True


async def cleanup_expired_individual_channel_orders_job(
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Send persisted reminders, then redact expired unpaid-order cards in place."""
    try:
        due_reminders = db_claim_due_individual_channel_order_reminders(minutes_before=15)
    except Exception:
        logger.exception("Could not claim individual-channel expiry reminders")
        due_reminders = []
    for reminder in due_reminders:
        deadline = html.escape(_deadline_label(reminder))
        channel_name = html.escape(str(reminder.get("channel_name") or "القناة"))
        text = (
            f"⏳ تذكير: ستنتهي صلاحية بيانات الدفع لاشتراك قناة <b>{channel_name}</b> "
            f"في <b>{deadline}</b>.\n\n"
            "أكمل الدفع وأرسل إثباتك قبل هذا الموعد حتى لا ينتهي الطلب."
        )
        try:
            await context.bot.send_message(
                chat_id=int(reminder["user_id"]), text=text, parse_mode=ParseMode.HTML
            )
        except Forbidden:
            pass
        except TelegramError as exc:
            db_retry_individual_channel_order_reminder(int(reminder["id"]))
            logger.warning("Could not send individual-channel expiry reminder order=%s: %s", reminder["id"], exc)

    try:
        expired_orders = db_expire_due_individual_channel_orders()
        pending_messages = db_list_expired_individual_order_messages()
    except Exception:
        logger.exception("Could not expire individual channel orders")
        return

    expired_order_ids = {int(order["order_id"]) for order in expired_orders}
    expired_order_ids.update(int(message["order_id"]) for message in pending_messages)
    app_user_data = getattr(getattr(context, "application", None), "user_data", {})
    for user_data in app_user_data.values():
        try:
            active_order_id = int(user_data.get("individual_payment_proof_order_id") or 0)
        except (AttributeError, TypeError, ValueError):
            continue
        if active_order_id in expired_order_ids:
            user_data.pop("individual_payment_proof_order_id", None)

    for tracked in pending_messages:
        order_id = int(tracked["order_id"])
        chat_id = int(tracked["chat_id"])
        message_id = int(tracked["message_id"])
        kind = str(tracked["message_kind"] or "")
        order = db_get_individual_channel_order(order_id) or {}
        channel_name = html.escape(str(order.get("channel_name") or "القناة"))
        if kind == "payment_instructions":
            replacement = (
                f"انتهت مهلة بيانات الدفع لاشتراك قناة <b>{channel_name}</b>، "
                "وتمت إزالة تفاصيل الدفع. يمكنك تقديم طلب جديد الآن."
            )
            replacement_markup = InlineKeyboardMarkup(
                [[InlineKeyboardButton("إنشاء طلب جديد", callback_data="ich:list")]]
            )
        elif kind == "admin_order":
            replacement = f"انتهت مهلة الدفع لطلب قناة <b>{channel_name}</b>؛ أُغلق الطلب وأزيل من قائمة الطلبات المفتوحة."
            replacement_markup = None
        else:
            replacement = f"انتهت مهلة الدفع لطلب قناة <b>{channel_name}</b>، ويمكن للمستخدم تقديم طلب جديد الآن."
            replacement_markup = None
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=replacement,
                reply_markup=replacement_markup,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            db_remove_individual_channel_order_message(order_id, chat_id, message_id)
            continue
        except BadRequest as edit_error:
            if "message is not modified" in str(edit_error).lower():
                db_remove_individual_channel_order_message(order_id, chat_id, message_id)
                continue
        except TelegramError as edit_error:
            logger.info("Could not edit expired individual order message %s/%s: %s", chat_id, message_id, edit_error)
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
            db_remove_individual_channel_order_message(order_id, chat_id, message_id)
        except BadRequest as delete_error:
            if "message to delete not found" in str(delete_error).lower():
                db_remove_individual_channel_order_message(order_id, chat_id, message_id)
            else:
                logger.warning("Could not redact expired individual order message %s/%s: %s", chat_id, message_id, delete_error)
                continue
        except TelegramError as delete_error:
            logger.warning("Could not redact expired individual order message %s/%s: %s", chat_id, message_id, delete_error)
            continue
        if int(order.get("user_id") or 0) == chat_id:
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=replacement,
                    reply_markup=replacement_markup,
                    parse_mode=ParseMode.HTML,
                )
            except TelegramError:
                logger.warning("Could not send replacement expired-order notice order=%s", order_id)
