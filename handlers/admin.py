"""Admin command and callback handlers."""

import asyncio
import datetime
from io import BytesIO
import logging
import secrets
import hashlib
import json
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs, urlparse
from telegram import (
    InputFile,
    MessageEntity,
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardRemove,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes
from html import escape

from config import ADMIN_IDS, OWNER_ID
from handlers.common import (
    BOT_HOME_START_PAYLOAD,
    admin_only,
    backup_database,
    safe_send,
    send_phone_confirmation,
)
from database import (
    DEFAULT_MAINTENANCE_REPLY,
    DEFAULT_INACTIVE_MAINTENANCE_MESSAGE,
    db_get_stats,
    db_get_payments,
    db_count_payments,
    db_get_bot_bans,
    db_set_banned,
    db_count_bot_bans,
    db_decide_payment,
    db_get_payment_status,
    db_get_linked_channels,
    db_toggle_linked_channel,
    db_delete_linked_channel,
    db_add_global_ban,
    db_save_channel_ban_result,
    db_remove_global_ban,
    db_save_channel_ban_report,
    db_get_channel_ban_report,
    db_get_payment_gateway_settings,
    db_get_active_temporary_payment_links,
    db_refresh_expired_temporary_payment_links,
    db_count_payment_link_history,
    db_get_payment_link_history,
    db_get_payment_link_history_by_sequence,
    db_get_payment_link_events,
    db_get_temporary_payment_link_by_hash,
    db_get_variable_payment_details,
    db_set_variable_payment_details,
    db_set_variable_payment_buttons,
    db_list_subscriptions,
    db_count_subscriptions,
    db_search_bot_users,
    db_count_bot_users,
    db_get_subscription_detail,
    db_grant_subscription_silently,
    db_extend_subscription,
    db_set_subscription_permanent,
    db_revoke_subscription,
    db_reactivate_subscription,
    db_set_subscription_note,
    db_set_subscription_payment_status,
    db_get_referral_settings,
    db_set_referral_settings,
    db_change_referral_channel,
    db_count_free_subscription_requests,
    db_get_referral_promoter_stats,
    db_count_admin_support_notifications,
    db_count_pending_offer_payments,
    db_list_admin_audit,
    db_get_user_activity,
    db_create_gift_code,
    db_get_offer_by_token,
    db_list_gift_code_history,
    db_count_gift_codes,
    db_get_monitoring_enabled,
    db_set_monitoring_enabled,
    db_get_maintenance_mode,
    db_set_maintenance_mode,
    db_get_maintenance_reply,
    db_reset_maintenance_reply,
    db_list_maintenance_access_requests,
    db_decide_maintenance_access,
    db_allow_all_maintenance_access_requests,
    db_get_access_granted_message,
    db_set_access_granted_message,
    db_get_maintenance_reply_message_id,
    db_clear_maintenance_reply_message_id,
    db_get_inactive_maintenance_message,
    db_reset_inactive_maintenance_message,
    db_get_users_with_phone,
)
from handlers.payment import (
    GATEWAY_NAMES,
    _format_damascus_time,
    create_temporary_gateway_link,
    gateway_share_text,
    gateway_copy_text,
    telegram_share_url,
    payment_price_summary,
)
from handlers.support import handle_support_admin_callback
from handlers.offers import offer_admin_button, offer_admin_callback, remember_offer_admin_prompt
from handlers.individual_channels import handle_individual_admin_callback
from utils.user_export import build_users_pdf, build_users_txt

logger = logging.getLogger(__name__)


def payment_gateways_keyboard():
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("شام كاش", callback_data="adm_pg:sham")],
            [InlineKeyboardButton("سيريتل كاش", callback_data="adm_pg:syriatel")],
            [InlineKeyboardButton("فيزا أو ماستر كارد", callback_data="adm_pg:visa")],
            [InlineKeyboardButton("🔙 رجوع إلى لوحة الأدمن", callback_data="adm_main")],
        ]
    )


def payment_gateway_settings_keyboard(gateway: str, settings: dict):
    rows = []
    if gateway in ("sham", "syriatel"):
        code_status = "مضبوط" if settings.get("payment_code") else "غير مضبوط"
        rows.append(
            [
                InlineKeyboardButton(
                    f"كود الدفع: {code_status} — تحديث الكود",
                    callback_data=f"adm_pg:{gateway}:code",
                )
            ]
        )
    else:
        info_status = (
            "جاهزة لرابط واحد" if settings.get("visa_ready") else "يلزم تحديثها قبل كل رابط"
        )
        rows.append(
            [
                InlineKeyboardButton(
                    f"معلومات صفحة الدفع: {info_status}",
                    callback_data="adm_pg:visa:visa_info",
                )
            ]
        )
    rows.extend(
        [
            [
                InlineKeyboardButton(
                    f"المدة الافتراضية: {int(settings.get('duration_minutes') or 10)} دقيقة — تغيير",
                    callback_data=f"adm_pg:{gateway}:duration",
                )
            ],
            [InlineKeyboardButton("إنشاء رابط مؤقت", callback_data=f"adm_pg:{gateway}:generate")],
            [InlineKeyboardButton("💰 الأسعار", callback_data=f"adm_pg:{gateway}:prices")],
            [
                InlineKeyboardButton(
                    "🔗 الروابط الفعالة حاليًا", callback_data=f"adm_pg:{gateway}:active:0"
                )
            ],
            [
                InlineKeyboardButton(
                    "🔄 تحديث تتبع الروابط", callback_data=f"adm_pg:{gateway}:refresh:0"
                )
            ],
            [InlineKeyboardButton("🗂 سجل الروابط", callback_data=f"adm_pgh:{gateway}:all:0")],
            [
                InlineKeyboardButton(
                    "🔙 رجوع إلى بوابات الدفع", callback_data="adm_payment_gateways"
                )
            ],
        ]
    )
    return InlineKeyboardMarkup(rows)


def payment_gateway_settings_text(gateway: str, settings: dict) -> str:
    text = f"إعداد بوابة {GATEWAY_NAMES[gateway]}\n\n"
    if gateway in ("sham", "syriatel"):
        text += "كود التحويل: " + ("تم ضبطه." if settings.get("payment_code") else "لم يُضبط بعد.")
    else:
        text += (
            "معلومات صفحة الدفع جاهزة لإنشاء رابط واحد."
            if settings.get("visa_ready")
            else "يجب إدخال كلمة العرض ورابط HTTPS قبل كل رابط جديد."
        )
    text += f"\nمدة الصلاحية الافتراضية: {int(settings.get('duration_minutes') or 10)} دقيقة."
    price_line = payment_price_summary(
        gateway,
        settings.get("price_syp"),
        settings.get("price_usd"),
    )
    text += "\n" + (price_line + "." if price_line else "السعر: لم يُضبط بعد.")
    return text


PAYMENT_HISTORY_STATUSES = {
    "all": "الكل",
    "active": "لم يُفتح",
    "claimed": "فُتح",
    "submitted": "أُرسل الرقم",
    "expired": "منتهي",
    "approved": "مقبول",
    "rejected": "مرفوض",
}


def payment_link_history_keyboard(
    gateway: str,
    status: str,
    page: int,
    total_pages: int,
    records: list[dict],
    search: str = "",
) -> InlineKeyboardMarkup:
    rows = []
    labels = list(PAYMENT_HISTORY_STATUSES.items())
    for start in range(0, len(labels), 3):
        row = []
        for key, label in labels[start : start + 3]:
            title = f"【{label}】" if key == status else label
            row.append(
                InlineKeyboardButton(
                    title,
                    callback_data=f"adm_pgh:{gateway}:{key}:0",
                )
            )
        rows.append(row)

    rows.append(
        [
            InlineKeyboardButton(
                "🔎 بحث برقم الرابط أو المستخدم",
                callback_data=f"adm_pghs:{gateway}:{status}:{page}",
            ),
            InlineKeyboardButton("✖ مسح البحث", callback_data=f"adm_pghc:{gateway}:{status}"),
        ]
    )
    navigation = []
    if page > 0:
        navigation.append(
            InlineKeyboardButton("⬅️ السابق", callback_data=f"adm_pgh:{gateway}:{status}:{page - 1}")
        )
    if page + 1 < total_pages:
        navigation.append(
            InlineKeyboardButton("التالي ➡️", callback_data=f"adm_pgh:{gateway}:{status}:{page + 1}")
        )
    if navigation:
        rows.append(navigation)

    for record in records:
        rows.append(
            [
                InlineKeyboardButton(
                    f"تفاصيل الرابط #{int(record['link_seq'])}",
                    callback_data=f"adm_pgd:{gateway}:{int(record['link_seq'])}:{status}:{page}",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton("🔙 رجوع لإعدادات البوابة", callback_data=f"adm_pg:{gateway}")]
    )
    return InlineKeyboardMarkup(rows)


def _history_status_label(status: str) -> str:
    return PAYMENT_HISTORY_STATUSES.get(status, status)


def _history_price_line(gateway: str, record: dict) -> str:
    value = payment_price_summary(
        gateway,
        record.get("price_syp"),
        record.get("price_usd"),
    )
    return value or "السعر: غير مسجل"


def _history_card(record: dict, gateway: str) -> str:
    user_id = record.get("claimed_user_id")
    payment_id = record.get("payment_id")
    created = escape(_format_damascus_time(record["created_at"]))
    expires = escape(_format_damascus_time(record["expires_at"]))
    updated = escape(_format_damascus_time(record["last_updated_at"]))
    return (
        f"<b>رابط #{int(record['link_seq'])}</b> — {escape(_history_status_label(record['status']))}\n"
        f"المستخدم: <code>{user_id if user_id else 'لم يفتح الرابط'}</code> | "
        f"طلب الدفع: <code>{payment_id if payment_id else '—'}</code>\n"
        f"أُنشئ: {created}\n"
        f"الصلاحية: {int(record['duration_minutes'])} دقيقة — ينتهي: {expires}\n"
        f"{escape(_history_price_line(gateway, record))}\n"
        f"آخر تحديث: {updated}"
    )


async def render_payment_link_history_message(
    bot,
    chat_id: int,
    message_id: int,
    gateway: str,
    status: str = "all",
    page: int = 0,
    search: str = "",
) -> None:
    if gateway not in GATEWAY_NAMES or status not in PAYMENT_HISTORY_STATUSES:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text="مرشح سجل الروابط غير صالح.",
        )
        return
    page_size = 3
    total = db_count_payment_link_history(gateway, status, search)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(int(page), total_pages - 1))
    records = db_get_payment_link_history(
        gateway, status, search, limit=page_size, offset=page * page_size
    )
    search_summary = f"\nالبحث: <code>{escape(search)}</code>" if search else ""
    header = (
        f"<b>سجل روابط {escape(GATEWAY_NAMES[gateway])}</b>\n"
        f"الحالة: {escape(_history_status_label(status))} | "
        f"النتائج: {total} | الصفحة {page + 1}/{total_pages}{search_summary}"
    )
    if records:
        body = "\n\n────────────\n\n".join(_history_card(record, gateway) for record in records)
        text = header + "\n\n" + body
    else:
        text = header + "\n\nلا توجد روابط مطابقة لهذا الاختيار."
    await bot.edit_message_text(
        chat_id=chat_id,
        message_id=message_id,
        text=text,
        parse_mode=ParseMode.HTML,
        reply_markup=payment_link_history_keyboard(
            gateway, status, page, total_pages, records, search
        ),
        disable_web_page_preview=True,
    )


async def create_gateway_link_card(context: ContextTypes.DEFAULT_TYPE, gateway: str):
    """Create a temporary link and return the regular admin card content and buttons."""
    url, expires_at, error = await create_temporary_gateway_link(context.bot, gateway)
    settings = db_get_payment_gateway_settings(gateway)
    if error:
        return (
            f"تعذر إنشاء الرابط: {error}",
            payment_gateway_settings_keyboard(gateway, settings),
            True,
        )

    expiry = _format_damascus_time(expires_at)
    token = url.split("start=pay_", 1)[1]
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    record = db_get_temporary_payment_link_by_hash(token_hash) or {}
    sequence = int(record.get("link_seq") or 0)
    duration = int(record.get("duration_minutes") or settings.get("duration_minutes") or 10)
    try:
        payload = json.loads(record.get("payload_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        payload = {}
    price_line = payment_price_summary(
        gateway,
        payload.get("price_syp"),
        payload.get("price_usd"),
    )

    cache = context.user_data.setdefault("generated_payment_links", {})
    cache[f"{gateway}:{sequence}"] = url
    while len(cache) > 100:
        cache.pop(next(iter(cache)))

    details = f"مدة الرابط: <b>{duration} دقيقة</b>.\nينتهي في: <b>{escape(expiry)}</b>."
    if price_line:
        details += "\n" + escape(price_line) + "."
    else:
        details += "\nالسعر: لم يُضبط بعد."
    text = (
        f"✅ رابط {GATEWAY_NAMES[gateway]} رقم <b>#{sequence}</b> جاهز.\n"
        f"{details}\n"
        "أرسله لمستخدم واحد؛ أول مستخدم يفتحه سيُخصص له الرابط.\n\n"
        f"{gateway_share_text(gateway, url)}"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "📋 نسخ الرابط", callback_data=f"adm_pg_copy:{gateway}:{sequence}"
                )
            ],
            [InlineKeyboardButton("📨 إرسال الرابط لمستخدم", url=telegram_share_url(gateway, url))],
            [
                InlineKeyboardButton(
                    "🤖 إرسال الرابط عبر البوت", callback_data=f"adm_pg_send:{gateway}:{sequence}"
                )
            ],
            [
                InlineKeyboardButton(
                    "🔙 رجوع إلى إعدادات البوابة", callback_data=f"adm_pg:{gateway}"
                )
            ],
        ]
    )
    return text, keyboard, False


async def cmd_admin_bot_ban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Open the existing admin bot-ban/unban user lookup flow."""
    user = update.effective_user
    message = update.effective_message
    if not user or user.id not in ADMIN_IDS:
        if message:
            await message.reply_text("هذا الأمر مخصص للأدمن فقط.")
        return
    context.user_data["admin_action"] = "ban"
    if message:
        await message.reply_text(
            "🚫 أرسل ID أو @username للمستخدم، أو أعد توجيه رسالة تظهر هوية مرسلها.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 إلغاء ورجوع", callback_data="adm_main")]]
            ),
        )


async def cmd_admin_channel_ban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Open the existing linked-channel ban/unban user lookup flow."""
    user = update.effective_user
    message = update.effective_message
    if not user or user.id not in ADMIN_IDS:
        if message:
            await message.reply_text("هذا الأمر مخصص للأدمن فقط.")
        return
    context.user_data["admin_action"] = "channel_ban"
    if message:
        await message.reply_text(
            "🚫 أرسل ID أو @username للمستخدم، أو أعد توجيه رسالة تظهر هوية مرسلها.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 إلغاء ورجوع", callback_data="adm_main")]]
            ),
        )


async def cmd_sham_cash_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only shortcut that immediately creates a Sham Cash link."""
    user = update.effective_user
    if not user or user.id not in ADMIN_IDS:
        await update.effective_message.reply_text("هذا الأمر مخصص للأدمن فقط.")
        return

    context.user_data.pop("admin_action", None)
    text, keyboard, is_error = await create_gateway_link_card(context, "sham")
    await update.effective_message.reply_text(
        text,
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    if not is_error:
        generated = context.user_data.get("generated_payment_links", {})
        url = next(
            (value for key, value in reversed(list(generated.items())) if key.startswith("sham:")),
            None,
        )
        if url:
            # Telegram bots cannot write to the admin's clipboard; send the same
            # ready-to-copy formatted message produced by the card's Copy button.
            await update.effective_message.reply_text(
                gateway_copy_text("sham", url),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )


def variable_details_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("إضافة نص شرحي أو تعديله", callback_data="adm_vd:text")],
            [InlineKeyboardButton("إدارة أزرار الصفحة", callback_data="adm_vd:buttons")],
            [InlineKeyboardButton("الرابط", callback_data="adm_vd:url")],
            [InlineKeyboardButton("🔙 رجوع", callback_data="adm_section:settings")],
        ]
    )


def variable_details_buttons_keyboard(details: dict) -> InlineKeyboardMarkup:
    buttons = details.get("buttons") or []
    rows = []
    for index, item in enumerate(buttons[:3]):
        label = str(item.get("label") or f"زر {index + 1}") if isinstance(item, dict) else f"زر {index + 1}"
        rows.append([InlineKeyboardButton(f"✏️ {label[:40]}", callback_data=f"adm_vd:button_edit:{index}")])
    if len(buttons) < 3:
        rows.append([InlineKeyboardButton("➕ إضافة زر", callback_data="adm_vd:button_add")])
    layout = details.get("button_layout", "horizontal")
    rows.append([
        InlineKeyboardButton(
            ("✅ " if layout == "horizontal" else "") + "بجانب بعض",
            callback_data="adm_vd:layout_horizontal",
        ),
        InlineKeyboardButton(
            ("✅ " if layout == "vertical" else "") + "فوق بعض",
            callback_data="adm_vd:layout_vertical",
        ),
    ])
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="adm_vd:menu")])
    return InlineKeyboardMarkup(rows)


def variable_details_button_editor_keyboard(index: int, style: str) -> InlineKeyboardMarkup:
    style_labels = {"primary": "أزرق", "success": "أخضر", "danger": "أحمر"}
    rows = [[InlineKeyboardButton("✏️ تعديل الاسم أو الرابط", callback_data=f"adm_vd:button_change:{index}")]]
    rows.append(
        [
            InlineKeyboardButton(
                ("✅ " if style == key else "") + label,
                callback_data=f"adm_vd:button_style:{index}:{key}",
            )
            for key, label in style_labels.items()
        ]
    )
    rows.extend(
        [
            [InlineKeyboardButton("🗑 حذف الزر", callback_data=f"adm_vd:button_delete:{index}")],
            [InlineKeyboardButton("🔙 رجوع للأزرار", callback_data="adm_vd:buttons")],
        ]
    )
    return InlineKeyboardMarkup(rows)


def variable_details_text_keyboard(has_text: bool) -> InlineKeyboardMarkup:
    rows = []
    if has_text:
        rows.append([InlineKeyboardButton("✏️ تعديل النص الحالي", callback_data="adm_vd:edit_text")])
        rows.append([InlineKeyboardButton("📝 كتابة نص جديد", callback_data="adm_vd:new_text")])
        rows.append([InlineKeyboardButton("🗑 حذف النص القديم", callback_data="adm_vd:delete_text")])
    else:
        rows.append([InlineKeyboardButton("📝 كتابة نص جديد", callback_data="adm_vd:new_text")])
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="adm_vd:menu")])
    return InlineKeyboardMarkup(rows)


def active_links_keyboard(
    gateway: str,
    page: int,
    total_pages: int,
    links: list[dict] | None = None,
) -> InlineKeyboardMarkup:
    rows = []
    navigation = []
    if page > 0:
        navigation.append(
            InlineKeyboardButton("⬅️ السابق", callback_data=f"adm_pg:{gateway}:active:{page - 1}")
        )
    if page + 1 < total_pages:
        navigation.append(
            InlineKeyboardButton("التالي ➡️", callback_data=f"adm_pg:{gateway}:active:{page + 1}")
        )
    if navigation:
        rows.append(navigation)

    for item in links or []:
        state = {
            "active": "لم يُفتح",
            "claimed": "فُتح",
            "submitted": "أُرسل الرقم",
        }.get(item["status"], str(item["status"]))
        rows.append(
            [
                InlineKeyboardButton(
                    f"#{int(item['link_seq'])} — {state}",
                    callback_data=f"adm_pg_link:{gateway}:{int(item['link_seq'])}:{page}",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton("🔄 تحديث القائمة", callback_data=f"adm_pg:{gateway}:active:{page}")]
    )
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data=f"adm_pg:{gateway}")])
    return InlineKeyboardMarkup(rows)


def linked_channels_keyboard(channels, page=0, page_size=10):
    rows = []
    ordered_channels = sorted(
        channels,
        key=lambda item: (not bool(item["enabled"]), not bool(item["can_restrict"]),
                          str(item["title"] or item["chat_id"]).casefold()),
    )
    total_pages = max(1, (len(ordered_channels) + page_size - 1) // page_size)
    page = max(0, min(int(page), total_pages - 1))
    visible_channels = ordered_channels[page * page_size : (page + 1) * page_size]

    for index, channel in enumerate(visible_channels, start=page * page_size + 1):
        title = channel["title"] or str(channel["chat_id"])
        safe_title = title[:30]

        if channel["can_restrict"]:
            mark = "✅ مفعّلة" if channel["enabled"] else "▫️ متوقفة"
            label = f"\u200e{index:02d} | {mark} | \u2066{safe_title}\u2069"
            toggle_callback = f"adm_ch_toggle:{channel['chat_id']}:{page}"
        else:
            label = f"\u200e{index:02d} | ⚠️ بلا صلاحية حظر | \u2066{safe_title}\u2069"
            toggle_callback = f"adm_channels_page:{page}"
        rows.append([
            InlineKeyboardButton(label, callback_data=toggle_callback),
            InlineKeyboardButton("🗑 حذف", callback_data=f"adm_ch_delete:{int(channel['chat_id'])}:{page}"),
        ])

    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton("⬅️ السابق", callback_data=f"adm_channels_page:{page - 1}"))
    if page + 1 < total_pages:
        navigation.append(InlineKeyboardButton("التالي ➡️", callback_data=f"adm_channels_page:{page + 1}"))
    if navigation:
        rows.append(navigation)

    page_buttons = []
    window_size = 10
    start_page = max(0, min(page - 4, total_pages - window_size))
    for page_index in range(start_page, min(total_pages, start_page + window_size)):
        label = f"【{page_index + 1}】" if page_index == page else str(page_index + 1)
        page_buttons.append(InlineKeyboardButton(label, callback_data=f"adm_channels_page:{page_index}"))
    for index in range(0, len(page_buttons), 5):
        rows.append(page_buttons[index:index + 5])

    rows.append([InlineKeyboardButton("➕ ربط قناة قديمة", callback_data="adm_ch_add")])
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="adm_section:settings")])

    return InlineKeyboardMarkup(rows)


def bot_bans_page_keyboard(page: int, total_pages: int, banned_users=()):
    rows = []

    for item in banned_users:
        user_id = int(item["user_id"])
        username = f"@{item['username']}" if item["username"] else str(user_id)
        rows.append(
            [InlineKeyboardButton(f"↩️ رفع حظر {username}"[:64], callback_data=f"adm_bot_unban:{user_id}:{page}")]
        )

    # أدوات الصفحات في الأسفل حتى لا تفصل بطاقات المستخدمين عن بعضها.
    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton("⬅️ السابق", callback_data=f"adm_bot_bans_page:{page - 1}"))
    if page + 1 < total_pages:
        navigation.append(InlineKeyboardButton("التالي ➡️", callback_data=f"adm_bot_bans_page:{page + 1}"))
    if navigation:
        rows.append(navigation)

    window_size = 10
    start_page = max(0, min(page - 4, total_pages - window_size))
    page_buttons = []
    for page_index in range(start_page, min(total_pages, start_page + window_size)):
        label = f"【{page_index + 1}】" if page_index == page else str(page_index + 1)
        page_buttons.append(InlineKeyboardButton(label, callback_data=f"adm_bot_bans_page:{page_index}"))
    for index in range(0, len(page_buttons), 5):
        rows.append(page_buttons[index : index + 5])

    rows.append([InlineKeyboardButton("🔙 إعدادات البوت", callback_data="adm_section:settings")])

    return InlineKeyboardMarkup(rows)


def channel_ban_report_keyboard(
    report_id: str,
    page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    rows = []
    navigation = []

    if page > 0:
        navigation.append(
            InlineKeyboardButton(
                "⬅️ السابق",
                callback_data=f"adm_cbr:{report_id}:{page - 1}",
            )
        )

    if page + 1 < total_pages:
        navigation.append(
            InlineKeyboardButton(
                "التالي ➡️",
                callback_data=f"adm_cbr:{report_id}:{page + 1}",
            )
        )

    if navigation:
        rows.append(navigation)

    window_size = 10
    start_page = max(0, min(page - 4, total_pages - window_size))
    end_page = min(total_pages, start_page + window_size)

    page_buttons = []
    for page_index in range(start_page, end_page):
        label = str(page_index + 1)
        if page_index == page:
            label = f"【{label}】"

        page_buttons.append(
            InlineKeyboardButton(
                label,
                callback_data=f"adm_cbr:{report_id}:{page_index}",
            )
        )

    for index in range(0, len(page_buttons), 5):
        rows.append(page_buttons[index : index + 5])

    rows.append(
        [
            InlineKeyboardButton("🔄 تبديل حالة الحظر", callback_data=f"adm_cbt:{report_id}"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton("🔎 بحث جديد عن مستخدم", callback_data=f"adm_cbs:{report_id}"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                "🔙 الرجوع للوحة التحكم",
                callback_data="adm_cbr_back",
            )
        ]
    )

    return InlineKeyboardMarkup(rows)


async def _admin_home_view(user_id: int):
    stats = await asyncio.to_thread(db_get_stats)
    week_change = stats["new_week"] - stats["new_previous_week"]
    if stats["new_previous_week"]:
        week_comparison = f"{week_change:+d} مستخدم ({week_change / stats['new_previous_week'] * 100:+.1f}%)"
    elif stats["new_week"]:
        week_comparison = f"+{week_change} مستخدم"
    else:
        week_comparison = "لا تغيير"
    text = (
        "🛡 <b>لوحة الإدارة</b>\n\n"
        "📊 <b>الإحصائيات — تتحدث تلقائيًا عند فتح اللوحة أو الرجوع إليها</b>\n"
        f"👥 المستخدمون: <b>{stats['total']}</b> | اشتراكات VIP الفعالة: <b>{stats['vip_active']}</b> | المحظورون: <b>{stats['bot_banned']}</b>\n"
        f"📈 الجدد: اليوم <b>{stats['new_today']}</b> | 7 أيام <b>{stats['new_week']}</b> ({week_comparison}) | 30 يومًا <b>{stats['new_month']}</b>\n"
        f"💳 الدفع هذا الشهر: معلّق <b>{stats['pending']}</b> | مقبول <b>{stats['approved_this_month']}</b> | مرفوض <b>{stats['rejected_this_month']}</b>\n"
        f"📡 القنوات: {stats['linked_channels']} إجمالي، {stats['enabled_channels']} مفعّلة، {stats['eligible_channels']} مؤهلة للحظر\n"
        f"📣 الإذاعة: {stats['broadcast_sent']} أُرسلت | {stats['broadcast_failed']} فشلت\n\n"
        "اختر القسم المطلوب:"
    )
    rows = [
        [InlineKeyboardButton("🧭 مركز العمليات", callback_data="adm_operations")],
        [InlineKeyboardButton("📝 إنشاء منشور", callback_data="pub:new")],
        [InlineKeyboardButton("👥 المستخدمون والدعم", callback_data="adm_section:users")],
        [InlineKeyboardButton("💳 المدفوعات", callback_data="adm_section:payments")],
        [offer_admin_button()],
        [InlineKeyboardButton("📣 الإذاعة", callback_data="adm_section:broadcast")],
        [InlineKeyboardButton("⚙️ إعدادات البوت", callback_data="adm_section:settings")],
    ]
    return text, InlineKeyboardMarkup(rows)



def _operations_view():
    pending_payments = db_count_payments(status="pending")
    pending_subscriptions = db_count_subscriptions(status="pending")
    pending_support = db_count_admin_support_notifications()
    pending_offers = db_count_pending_offer_payments()
    text = (
        "🧭 <b>مركز العمليات</b>\n\n"
        f"💳 مدفوعات تحتاج مراجعة: <b>{pending_payments}</b>\n"
        f"👥 اشتراكات قيد المعالجة: <b>{pending_subscriptions}</b>\n"
        f"💬 إشعارات دعم غير مقروءة: <b>{pending_support}</b>\n"
        f"🧾 دفعات عروض تنتظر المراجعة: <b>{pending_offers}</b>\n"
        "هذه الشاشة للمتابعة فقط؛ لا تُنفّذ قرارات تلقائية ولا تغيّر السياسات."
    )
    markup = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📋 المدفوعات المعلقة", callback_data="adm_pending")],
            [
                InlineKeyboardButton(
                    "👥 الاشتراكات قيد المعالجة", callback_data="adm_sub:list:pending:0"
                )
            ],
            [InlineKeyboardButton("🧾 مراجعة دفعات العروض", callback_data="offer_admin:home")],
            [InlineKeyboardButton("🧾 سجل التدقيق", callback_data="adm_audit:0")],
            [InlineKeyboardButton("🔄 تحديث", callback_data="adm_operations")],
            [InlineKeyboardButton("🔙 لوحة الإدارة", callback_data="adm_main")],
        ]
    )
    return text, markup


def _audit_view(offset: int = 0):
    rows = db_list_admin_audit(limit=10, offset=offset)
    text = "🧾 <b>سجل التدقيق</b>\n\n"
    if not rows:
        text += "لا توجد سجلات في هذه الصفحة."
    else:
        for row in rows:
            text += (
                f"#{int(row['id'])} — {escape(str(row['action']))}\n"
                f"الهدف: {escape(str(row['target_type']))} #{escape(str(row['target_id']))}\n"
                f"الوقت: {escape(str(row['created_at']))}\n\n"
            )
    nav = []
    if offset:
        nav.append(
            InlineKeyboardButton("⬅️ السابق", callback_data=f"adm_audit:{max(0, offset - 10)}")
        )
    if len(rows) == 10:
        nav.append(InlineKeyboardButton("التالي ➡️", callback_data=f"adm_audit:{offset + 10}"))
    markup_rows = [nav] if nav else []
    markup_rows += [[InlineKeyboardButton("🔙 مركز العمليات", callback_data="adm_operations")]]
    return text, InlineKeyboardMarkup(markup_rows)


async def _admin_section_view(section: str, user_id: int):
    sections = {
        "overview": (
            "📊 نظرة عامة",
            "الإحصائيات تظهر تلقائيًا في لوحة الإدارة.",
            [],
        ),
        "users": (
            "👥 المستخدمون والدعم",
            "الدعم ومتابعة المستخدمين:",
            [
                ("🔎 البحث عن نشاط مستخدم", "adm_activity:search"),
                ("👥 إدارة الاشتراكات", "adm_sub:list:active:0"),
                ("📬 محادثات الدعم", "adm_conversations:0"),
                ("📥 الرسائل المراقبة", "adm_monitored:0"),
                ("🔗 رابط بدء البوت", "adm_start_link"),
                ("🔗 رابط الدعم الثابت", "adm_support_link"),
                ("🚫 حظر/رفع حظر من البوت", "adm_ban_menu"),
                ("🚫 حظر/رفع حظر من القنوات", "adm_ban_channels"),
            ],
        ),
        "payments": (
            "💳 المدفوعات",
            "طلبات الدفع وإعداد وسائل الدفع:",
            [
                ("📋 طلبات الدفع المعلقة", "adm_pending"),
                ("💳 إدارة بوابات الدفع المؤقتة", "adm_payment_gateways"),
            ],
        ),
        "broadcast": (
            "📣 الإذاعة",
            "إنشاء رسالة جماعية ومراجعة الإرسال:",
            [("📣 رسالة جماعية", "adm_broadcast")],
        ),
        "settings": (
            "⚙️ إعدادات البوت",
            "إعداد القنوات والتفاصيل والصلاحيات:",
            [
                ("📄 صفحة التفاصيل المتغيرة", "adm_vd:menu"),
                ("📡 القنوات المرتبطة", "adm_channels"),
                ("💳 إعداد الاشتراك الفردي", "adm_ich:settings"),
                ("🎁 إدارة نظام الدعوات", "adm_referrals"),
                ("🚫 المحظورون من البوت", "adm_bot_bans"),
                ("🧰 أدوات الإدارة", "adm_section:tools"),
            ],
        ),
        "tools": (
            "🧰 أدوات الإدارة",
            "الأدوات التشغيلية والإجراءات الأقل استخداماً:",
            [
                (
                    f"🛠 وضع الصيانة الحالي: { {'off': 'متوقف', 'existing_only': 'المستخدمون السابقون فقط', 'admins_only': 'الجميع عدا المشرفين'}.get(db_get_maintenance_mode(), 'متوقف') }",
                    "adm_maintenance:menu",
                ),
                (
                    f"👁 وضع المراقبة: {'مفعّل' if db_get_monitoring_enabled() else 'معطّل'}",
                    "adm_monitoring:toggle",
                ),
                ("📥 تحميل المستخدمين", "adm_users_export"),
                ("💾 نسخة احتياطية فورية", "adm_backup"),
            ],
        ),
    }
    if section not in sections:
        return await _admin_home_view(user_id)
    title, description, actions = sections[section]
    rows = [[InlineKeyboardButton(label, callback_data=callback)] for label, callback in actions]
    if section == "settings" and user_id == OWNER_ID:
        rows.insert(-1, [InlineKeyboardButton("إدارة القنوات والصلاحيات", callback_data="pub:menu")])
    back_target = "adm_section:settings" if section == "tools" else "adm_main"
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data=back_target)])
    return f"{title}\n\n{description}", InlineKeyboardMarkup(rows)


def _maintenance_mode_view():
    labels = {
        "off": "متوقف",
        "existing_only": "المستخدمون المسجلون سابقًا فقط",
        "admins_only": "الجميع عدا المشرفين",
    }
    mode = db_get_maintenance_mode()
    descriptions = {
        "off": "البوت يعمل بصورة طبيعية.",
        "existing_only": "المستخدمون المسجلون سابقًا يستطيعون الاستخدام ما لم يتجاوز غيابهم 48 ساعة؛ عندها يُطلب تفعيل حسابهم من الإدارة. المستخدم الجديد تصله رسالة الصيانة.",
        "admins_only": "تُحجب وظائف البوت عن جميع المستخدمين غير المشرفين.",
    }
    rows = [
        [InlineKeyboardButton("🔧 تغيير وضع الصيانة", callback_data="adm_maintenance:modes")],
        [InlineKeyboardButton("✍️ إعداد رسائل الصيانة", callback_data="adm_maintenance:messages")],
    ]
    pending_requests = len(db_list_maintenance_access_requests("pending"))
    rows.append([InlineKeyboardButton(f"⏳ طلبات الوصول ({pending_requests})", callback_data="adm_maintenance:queue")])
    rows.append([InlineKeyboardButton("🧰 أدوات الإدارة", callback_data="adm_section:tools")])
    return (
        f"🛠 <b>وضع الصيانة</b>\n\nالحالة الحالية: <b>{labels[mode]}</b>\n{descriptions[mode]}\n\n"
        "كل رسالة من مستخدم محجوب تُحفظ في سجل الرسائل المراقبة. الرسائل العادية يُجاب عنها مرة كل دقيقة، والأوامر فورًا.",
        InlineKeyboardMarkup(rows),
    )


def _maintenance_modes_view():
    labels = {
        "off": "متوقف",
        "existing_only": "المستخدمون المسجلون سابقًا فقط",
        "admins_only": "الجميع عدا المشرفين",
    }
    mode = db_get_maintenance_mode()
    rows = []
    for value, label in labels.items():
        prefix = "✅ " if value == mode else ""
        rows.append([InlineKeyboardButton(prefix + label, callback_data=f"adm_maintenance:set:{value}")])
    rows.append([InlineKeyboardButton("🔙 رجوع إلى وضع الصيانة", callback_data="adm_maintenance:menu")])
    return "🔧 <b>تغيير وضع الصيانة</b>\nاختر الوضع المطلوب:", InlineKeyboardMarkup(rows)


def _maintenance_messages_view():
    custom_reply = db_get_maintenance_reply()["text"]
    reply_preview = "مخصص" if custom_reply != DEFAULT_MAINTENANCE_REPLY else "الافتراضي"
    inactive_text = db_get_inactive_maintenance_message()["text"]
    inactive_preview = "مخصص" if inactive_text != DEFAULT_INACTIVE_MAINTENANCE_MESSAGE else "الافتراضي"
    access_notice = "مفعّلة" if db_get_access_granted_message().get("text") else "معطّلة"
    rows = [
        [InlineKeyboardButton(f"✍️ تعديل رد الصيانة ({reply_preview})", callback_data="adm_maintenance:edit_reply")],
        [InlineKeyboardButton(f"♻️ تعديل رسالة إعادة التنشيط ({inactive_preview})", callback_data="adm_maintenance:edit_inactive_message")],
        [InlineKeyboardButton(f"📨 رسالة السماح ({access_notice})", callback_data="adm_maintenance:edit_access_message")],
        [InlineKeyboardButton("🔙 رجوع إلى وضع الصيانة", callback_data="adm_maintenance:menu")],
    ]
    return "✍️ <b>إعداد رسائل الصيانة</b>\nاختر الرسالة التي تريد تعديلها:", InlineKeyboardMarkup(rows)


def _maintenance_queue_view(page: int = 0):
    requests = db_list_maintenance_access_requests("pending")
    page_size = 5
    page_count = max(1, (len(requests) + page_size - 1) // page_size)
    page = max(0, min(int(page), page_count - 1))
    page_requests = requests[page * page_size:(page + 1) * page_size]
    rows = []
    lines = [f"⏳ <b>قائمة طلبات الوصول</b> — {len(requests)} طلبًا"]
    if requests:
        rows.append([InlineKeyboardButton("✅ السماح للجميع", callback_data="adm_maintenance:queue_allow_all")])
    for item in page_requests:
        username = f"@{escape(item['username'])}" if item["username"] else "بدون يوزرنيم"
        name = escape(" ".join(filter(None, (item["first_name"], item["last_name"]))) or "بدون اسم")
        request_kind = "إعادة تنشيط" if item.get("request_type") == "inactive" else "طلب استخدام جديد"
        lines.append(
            f"\n\n<b>{name}</b> ({username})\nنوع الطلب: {request_kind}\n"
            f"ID: <code>{int(item['user_id'])}</code>\n"
            f"تاريخ الطلب: {escape(_format_damascus_time(item['first_seen_at']))}\n"
            + (
                f"آخر نشاط مسجل: {escape(_format_damascus_time(item['last_active_at']))}\n"
                if item.get("request_type") == "inactive" and item.get("last_active_at")
                else ""
            )
            + f"الهاتف: {escape(item['phone'] or 'غير متوفر')}"
        )
        inactive = item.get("request_type") == "inactive"
        rows.append([
            InlineKeyboardButton(
                f"✅ {'إعادة التنشيط' if inactive else 'السماح'} {int(item['user_id'])}",
                callback_data=f"adm_maintenance:queue_{'reactivate' if inactive else 'allow'}:{int(item['user_id'])}:{page}",
            ),
            InlineKeyboardButton("⏳ إبقاء بالانتظار", callback_data=f"adm_maintenance:queue_keep:{int(item['user_id'])}:{page}"),
        ])
    if not requests:
        lines.append("\nلا توجد طلبات معلقة.")
    lines.append(f"\n\nالصفحة <b>{page + 1}</b> من <b>{page_count}</b>")
    if page_count > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ السابق", callback_data=f"adm_maintenance:queue_page:{page - 1}"))
        if page + 1 < page_count:
            nav.append(InlineKeyboardButton("التالي ➡️", callback_data=f"adm_maintenance:queue_page:{page + 1}"))
        rows.append(nav)

        if page_count <= 8:
            visible = [(str(index + 1), index) for index in range(page_count)]
        elif page < 3:
            visible = [(str(index + 1), index) for index in range(4)]
            visible += [("…", 4), (str(page_count), page_count - 1)]
        elif page >= page_count - 3:
            visible = [("1", 0), ("…", max(1, page_count - 5))]
            visible += [(str(index + 1), index) for index in range(page_count - 4, page_count)]
        else:
            visible = [("1", 0), ("…", page - 2)]
            visible += [(str(index + 1), index) for index in (page - 1, page, page + 1)]
            visible += [("…", page + 2), (str(page_count), page_count - 1)]
        page_buttons = []
        for label, index in visible:
            if label != "…" and index == page:
                label = f"✅ {label}"
            page_buttons.append(InlineKeyboardButton(label, callback_data=f"adm_maintenance:queue_page:{index}"))
        rows.append(page_buttons)
    rows.append([InlineKeyboardButton("🔙 إعدادات الصيانة", callback_data="adm_maintenance:menu")])
    return "".join(lines), InlineKeyboardMarkup(rows)


def _users_export_options_view() -> tuple[str, InlineKeyboardMarkup]:
    return (
        "📥 <b>تحميل المستخدمين</b>\n\n"
        "سيتم تضمين كل مستخدم لديه رقم هاتف محفوظ، سواء كان مشتركًا أم لا.\n"
        "اختر صيغة الملف:",
        InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("📄 تحميل PDF منسق", callback_data="adm_users_export:pdf")],
                [InlineKeyboardButton("📝 تحميل TXT", callback_data="adm_users_export:txt")],
                [InlineKeyboardButton("🔙 رجوع", callback_data="adm_section:tools")],
            ]
        ),
    )


def _activity_time(value: str) -> str:
    return escape(str(value or "غير معروف")[:19].replace("T", " "))


def _activity_identity(activity: dict) -> str:
    user = activity["user"]
    name = " ".join(str(item or "") for item in (user.get("first_name"), user.get("last_name"))).strip()
    username = f"@{user['username']}" if user.get("username") else "بدون يوزرنيم"
    profiles = []
    for row in activity.get("profiles", []):
        value = " ".join(
            part for part in (row.get("first_name"), row.get("last_name")) if part
        ).strip()
        if value and value not in profiles:
            profiles.append(value)
    names = "، ".join(profiles[:12]) or name or "بدون اسم مسجل"
    phone = str(user.get("phone") or "").strip()
    return (
        f"👤 <b>نشاط المستخدم</b>\n\n"
        f"الاسم الحالي: <b>{escape(name or 'بدون اسم')}</b>\n"
        f"الأسماء المسجلة: <b>{escape(names)}</b>\n"
        f"اليوزرنيم الحالي: <b>{escape(username)}</b>\n"
        f"رقم الهاتف: <b><code>{escape(phone or 'غير مسجل')}</code></b>\n"
        f"ID: <code>{int(user['user_id'])}</code>\n"
        f"تاريخ الانضمام للبوت: <b>{_activity_time(user.get('join_date'))}</b>\n"
        f"آخر نشاط مسجل: <b>{_activity_time(user.get('last_seen'))}</b>\n"
        f"حالة البوت: <b>{'محظور' if user.get('is_banned') else 'غير محظور'}</b>\n"
    )


def user_activity_view(user_id: int, mode: str = "summary", page: int = 0):
    activity = db_get_user_activity(int(user_id))
    if not activity:
        return "المستخدم غير موجود في قاعدة بيانات البوت.", InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔎 بحث جديد", callback_data="adm_activity:search")],
             [InlineKeyboardButton("🔙 رجوع", callback_data="adm_section:users")]]
        )
    user = activity["user"]
    uid = int(user["user_id"])
    if mode == "summary":
        text = _activity_identity(activity)
        text += (
            f"\n📨 رسائل المستخدم المسجلة: <b>{len(activity['messages'])}</b>\n"
            f"💬 رسائل الدعم: <b>{len(activity['support_messages'])}</b>\n"
            f"📡 أحداث القنوات: <b>{len(activity['membership_events'])}</b>\n"
            f"💳 الدفعات: <b>{len(activity['payments'])}</b>\n"
            f"📋 الاشتراكات: <b>{len(activity['subscriptions'])}</b>\n"
            f"🎁 الإحالات: <b>{len(activity['referrals'])}</b>\n"
        )
        text += "\n<b>القنوات المرتبطة:</b>\n"
        latest = {}
        for row in activity["membership_events"]:
            latest.setdefault(int(row["chat_id"]), row)
        if latest:
            for row in latest.values():
                title = row.get("chat_title") or row.get("chat_id")
                text += f"• {escape(str(title))}: {escape(str(row.get('new_status') or 'غير معروف'))}\n"
        else:
            text += "لا توجد أحداث عضوية مسجلة بعد.\n"
        text += "\n<b>آخر النشاط:</b>\n"
        timeline = []
        for row in activity["messages"][:8]:
            timeline.append((str(row.get("created_at") or ""), f"📨 {_activity_time(row.get('created_at'))} — {escape(str(row.get('message') or '')[:160])}"))
        for row in activity["support_messages"][:8]:
            timeline.append((str(row.get("created_at") or ""), f"💬 {_activity_time(row.get('created_at'))} — دعم: {escape(str(row.get('message') or '')[:160])}"))
        for row in activity["membership_events"][:8]:
            timeline.append((str(row.get("changed_at") or ""), f"📡 {_activity_time(row.get('changed_at'))} — {escape(str(row.get('chat_title') or row.get('chat_id')))}: {escape(str(row.get('new_status') or ''))}"))
        for _, line in sorted(timeline, reverse=True)[:10]:
            text += line + "\n"
        if not timeline:
            text += "لا يوجد نشاط تفصيلي محفوظ بعد.\n"
        keyboard = [
            [InlineKeyboardButton("📨 كل رسائل البوت", callback_data=f"adm_activity:messages:{uid}:0")],
            [InlineKeyboardButton("📡 القنوات المشترك بها", callback_data=f"adm_activity:current_channels:{uid}:0")],
            [InlineKeyboardButton("📡 سجل دخول/خروج القنوات", callback_data=f"adm_activity:channels:{uid}:0")],
            [InlineKeyboardButton("💬 رسائل الدعم", callback_data=f"adm_activity:support:{uid}:0")],
            [InlineKeyboardButton("💳 الدفعات والاشتراكات", callback_data=f"adm_activity:finance:{uid}:0")],
            [InlineKeyboardButton("🔎 بحث جديد", callback_data="adm_activity:search")],
            [InlineKeyboardButton("🔙 رجوع", callback_data="adm_section:users")],
        ]
        return text, InlineKeyboardMarkup(keyboard)

    if mode == "current_channels":
        latest = {}
        for row in activity["membership_events"]:
            latest.setdefault(int(row["chat_id"]), row)
        for row in activity["channel_bans"]:
            latest.setdefault(
                int(row["chat_id"]),
                {
                    "chat_id": row["chat_id"],
                    "chat_title": row.get("channel_title") or row.get("chat_id"),
                    "new_status": "مسجل في سجل القنوات",
                    "changed_at": row.get("updated_at"),
                },
            )
        text = f"📡 <b>القنوات المشترك بها أو المسجلة للمستخدم</b>\nالمستخدم: <code>{uid}</code>\n\n"
        if not latest:
            text += "لا توجد قنوات مسجلة لهذا المستخدم بعد.\n"
        else:
            for row in latest.values():
                title = row.get("chat_title") or row.get("chat_id")
                status = row.get("new_status") or "غير معروف"
                text += f"• <b>{escape(str(title))}</b> — {escape(str(status))}\n"
                text += f"  آخر تحديث: {_activity_time(row.get('changed_at'))}\n"
        keyboard = [
            [InlineKeyboardButton("📨 كل رسائل البوت", callback_data=f"adm_activity:messages:{uid}:0")],
            [InlineKeyboardButton("📡 سجل دخول/خروج القنوات", callback_data=f"adm_activity:channels:{uid}:0")],
            [InlineKeyboardButton("👤 ملخص المستخدم", callback_data=f"adm_activity:summary:{uid}:0")],
            [InlineKeyboardButton("🔙 المستخدمون والدعم", callback_data="adm_section:users")],
        ]
        return text, InlineKeyboardMarkup(keyboard)

    collections = {
        "messages": ("📨 رسائل المستخدم على البوت", activity["messages"], "created_at", "message"),
        "support": ("💬 رسائل الدعم", activity["support_messages"], "created_at", "message"),
        "channels": ("📡 سجل القنوات", activity["membership_events"], "changed_at", "new_status"),
        "finance": ("💳 الدفعات والاشتراكات", activity["payments"] + activity["subscriptions"], "created_at", "status"),
    }
    title, rows, time_key, value_key = collections.get(mode, collections["messages"])
    page_size = 8
    page_count = max(1, (len(rows) + page_size - 1) // page_size)
    page = max(0, min(int(page), page_count - 1))
    selected = rows[page * page_size : (page + 1) * page_size]
    text = f"{title}\nالمستخدم: <code>{uid}</code>\nالصفحة {page + 1}/{page_count}\n\n"
    for row in selected:
        extra = row.get(value_key) or row.get("detail") or row.get("chat_title") or ""
        text += f"• {_activity_time(row.get(time_key))} — {escape(str(extra)[:500])}\n"
    if not selected:
        text += "لا توجد بيانات محفوظة.\n"
    nav = []
    if page:
        nav.append(InlineKeyboardButton("⬅️ السابق", callback_data=f"adm_activity:{mode}:{uid}:{page - 1}"))
    if page + 1 < page_count:
        nav.append(InlineKeyboardButton("التالي ➡️", callback_data=f"adm_activity:{mode}:{uid}:{page + 1}"))
    keyboard = [nav] if nav else []
    keyboard += [
        [InlineKeyboardButton("👤 ملخص المستخدم", callback_data=f"adm_activity:summary:{uid}:0")],
        [InlineKeyboardButton("🔙 المستخدمون والدعم", callback_data="adm_section:users")],
    ]
    return text, InlineKeyboardMarkup(keyboard)


def user_activity_linked_channels_view(user_id: int, channels: list[dict]):
    """Render the live membership result for every channel linked for channel bans."""
    text = (
        "📡 <b>القنوات المرتبطـة بالحظر وحالة اشتراك المستخدم</b>\n"
        f"المستخدم: <code>{int(user_id)}</code>\n\n"
    )
    if not channels:
        text += "لا توجد قنوات مرتبطة في إعدادات حظر القنوات.\n"
    else:
        sections = (
            ("القنوات المشترك بها", "مشترك"),
            ("القنوات غير المشترك بها", "غير مشترك"),
            ("القنوات المحظور منها", "محظور"),
        )
        for heading, expected_status in sections:
            text += f"<b>{heading}</b>\n"
            matching = [
                channel
                for channel in channels
                if str(channel.get("membership_status") or "") == expected_status
            ]
            if not matching:
                text += "لا توجد\n\n"
                continue
            for channel in matching:
                title = channel.get("title") or channel.get("chat_id")
                text += f"قناة {escape(str(title))}\nــــ\n"
    keyboard = [
        [InlineKeyboardButton("📨 كل رسائل البوت", callback_data=f"adm_activity:messages:{int(user_id)}:0")],
        [InlineKeyboardButton("📡 سجل دخول/خروج القنوات", callback_data=f"adm_activity:channels:{int(user_id)}:0")],
        [InlineKeyboardButton("👤 ملخص المستخدم", callback_data=f"adm_activity:summary:{int(user_id)}:0")],
        [InlineKeyboardButton("🔙 المستخدمون والدعم", callback_data="adm_section:users")],
    ]
    return text, InlineKeyboardMarkup(keyboard)


def payments_view(page: int = 0, status: str = "pending", search: str = ""):
    page_size = 5
    status_labels = {
        "pending": "المعلقة",
        "approved": "المقبولة",
        "rejected": "المرفوضة",
        "all": "كل الطلبات",
    }
    if status not in status_labels:
        status = "pending"
    search = search.strip()[:100]
    total = db_count_payments(status=status, query=search)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    payments = db_get_payments(
        status=status,
        query=search,
        limit=page_size,
        offset=page * page_size,
    )
    rows = []

    if not payments:
        text = f"لا توجد طلبات {status_labels[status]} مطابقة."
    else:
        cards = []
        for payment in payments:
            payment_id = int(payment["id"])
            user_id = int(payment["user_id"])
            name = (
                " ".join(part for part in (payment["first_name"], payment["last_name"]) if part)
                or "اسم غير مسجل"
            )
            username = f"@{payment['username']}" if payment["username"] else "بدون يوزرنيم"
            status_label = {
                "pending": "⏳ معلّق",
                "approved": "✅ مقبول",
                "rejected": "❌ مرفوض",
            }.get(str(payment["status"]), str(payment["status"]))
            card = (
                f"📄 <b>طلب دفع #{payment_id}</b> — {status_label}\n"
                f"الاسم: {escape(name)}\n"
                f"المستخدم: {escape(username)}\n"
                f"ID: <code>{user_id}</code>\n"
                f"نوع الاشتراك: {escape(str(payment['sub_type'] or 'غير محدد'))}\n"
                f"طريقة الدفع: {escape(str(payment['pay_method'] or 'غير محددة'))}\n"
                f"كود الدفع: <code>{escape(str(payment['pay_code'] or 'غير موجود'))}</code>\n"
                f"رقم الهاتف: {escape(str(payment['phone'] or 'غير مسجل'))}"
            )
            if payment["status"] == "rejected" and payment["reject_reason"]:
                card += f"\nسبب الرفض: {escape(str(payment['reject_reason']))}"
            cards.append(card)
            if payment["status"] == "pending":
                rows.append(
                    [
                        InlineKeyboardButton(
                            f"✅ موافقة #{payment_id}",
                            callback_data=f"adm_pay_ok:{payment_id}:{user_id}:{page}",
                        ),
                        InlineKeyboardButton(
                            f"❌ رفض #{payment_id}",
                            callback_data=f"adm_pay_no:{payment_id}:{user_id}:{page}",
                        ),
                    ]
                )

        search_line = f"🔎 البحث: {escape(search)}\n" if search else ""
        text = (
            f"📋 <b>طلبات {status_labels[status]}: {total}</b>\n"
            f"{search_line}الصفحة {page + 1} من {total_pages}\n\n"
            + "\n\n──────────────\n\n".join(cards)
        )

    navigation = []
    if page > 0:
        navigation.append(
            InlineKeyboardButton("⬅️ السابق", callback_data=f"adm_pay_page:{page - 1}")
        )
    if page + 1 < total_pages:
        navigation.append(
            InlineKeyboardButton("التالي ➡️", callback_data=f"adm_pay_page:{page + 1}")
        )
    if navigation:
        rows.append(navigation)

    start_page = max(0, min(page - 4, total_pages - 10))
    end_page = min(total_pages, start_page + 10)
    page_buttons = []
    for page_index in range(start_page, end_page):
        label = f"【{page_index + 1}】" if page_index == page else str(page_index + 1)
        page_buttons.append(InlineKeyboardButton(label, callback_data=f"adm_pay_page:{page_index}"))
    for index in range(0, len(page_buttons), 5):
        rows.append(page_buttons[index : index + 5])

    rows.append(
        [
            InlineKeyboardButton("⏳ معلقة", callback_data="adm_pay_filter:pending"),
            InlineKeyboardButton("✅ مقبولة", callback_data="adm_pay_filter:approved"),
            InlineKeyboardButton("❌ مرفوضة", callback_data="adm_pay_filter:rejected"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton("📚 الكل", callback_data="adm_pay_filter:all"),
            InlineKeyboardButton("🔎 بحث", callback_data="adm_pay_search"),
            InlineKeyboardButton("🧹 مسح البحث", callback_data="adm_pay_clear"),
        ]
    )
    rows.append([InlineKeyboardButton("🔙 رجوع إلى المدفوعات", callback_data="adm_section:payments")])
    return text, InlineKeyboardMarkup(rows), page


def pending_payments_view(page: int = 0):
    """Preserve the pending-only view API for existing callers."""
    return payments_view(page=page, status="pending")


SUBSCRIPTION_STATUS_LABELS = {
    "active": "✅ الفعالون",
    "expired": "⏰ المنتهية",
    "revoked": "❌ المسحوبة",
    "cancelled": "🚫 الملغاة",
    "all": "📋 الكل",
}

SUBSCRIPTION_SEARCH_STATUS_LABELS = {
    "active": "✅ مشترك",
    "pending": "⏳ غير مشترك — الطلب قيد المعالجة",
    "expired": "⏰ غير مشترك — الاشتراك منتهٍ",
    "revoked": "❌ غير مشترك — الاشتراك مسحوب",
    "cancelled": "🚫 غير مشترك — الاشتراك ملغى",
    "none": "⚪ غير مشترك",
}


def subscriptions_view(page: int = 0, status: str = "active", query: str = ""):
    page_size = 8
    if status not in SUBSCRIPTION_STATUS_LABELS:
        status = "active"
    user_search = bool(str(query or "").strip()) and status == "all"
    total = db_count_bot_users(query) if user_search else db_count_subscriptions(status, query)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(int(page), total_pages - 1))
    rows = []
    cards = []
    items = (
        db_search_bot_users(query, page_size, page * page_size)
        if user_search
        else db_list_subscriptions(status, query, page_size, page * page_size)
    )
    for item in items:
        user_id = int(item["user_id"])
        name = " ".join(x for x in (item["first_name"], item["last_name"]) if x) or "بدون اسم"
        username = f"@{item['username']}" if item["username"] else "بدون يوزرنيم"
        expiry = "دائم" if item["is_permanent"] else str(item["expires_at"] or "غير محدد")[:10]
        state = (
            SUBSCRIPTION_SEARCH_STATUS_LABELS.get(str(item["status"] or "none"), "⚪ غير مشترك")
            if user_search
            else f"الحالة: {escape(str(item['status']))}"
        )
        cards.append(
            f"👤 <b>{escape(name)}</b> — {escape(username)}\n"
            f"ID: <code>{user_id}</code> | {state}\n"
            f"الانتهاء: <b>{escape(expiry)}</b>"
        )
        detail_button = InlineKeyboardButton(
            f"📄 تفاصيل {user_id}", callback_data=f"adm_sub:detail:{user_id}"
        )
        if user_search:
            rows.append(
                [
                    detail_button,
                    InlineKeyboardButton(
                        "🤫 تفعيل بصمت", callback_data=f"adm_sub:quiet_activation:{user_id}"
                    ),
                ]
            )
        else:
            rows.append([detail_button])
    text = (
        f"👥 <b>{'بحث في مستخدمي البوت' if user_search else 'إدارة الاشتراكات'}</b>\n\n"
        f"{'نتائج البحث' if user_search else SUBSCRIPTION_STATUS_LABELS[status]}: <b>{total}</b>\n"
        f"الصفحة {page + 1} من {total_pages}\n\n"
        + ("\n\n──────────────\n\n".join(cards) if cards else "لا توجد نتائج.")
    )
    nav = []
    if page > 0:
        nav.append(
            InlineKeyboardButton("⬅️ السابق", callback_data=f"adm_sub:list:{status}:{page - 1}")
        )
    if page + 1 < total_pages:
        nav.append(
            InlineKeyboardButton("التالي ➡️", callback_data=f"adm_sub:list:{status}:{page + 1}")
        )
    if nav:
        rows.append(nav)
    rows.extend(
        [
            [
                InlineKeyboardButton("✅ الفعالون", callback_data="adm_sub:list:active:0"),
                InlineKeyboardButton("⏰ المنتهية", callback_data="adm_sub:list:expired:0"),
            ],
            [
                InlineKeyboardButton("📋 الكل", callback_data="adm_sub:list:all:0"),
                InlineKeyboardButton("🔎 بحث", callback_data="adm_sub:search"),
            ],
            [InlineKeyboardButton("🧹 مسح البحث", callback_data="adm_sub:clear_search")],
            [InlineKeyboardButton("🎁 أكواد الاشتراك الهدية", callback_data="adm_gift:menu")],
            [InlineKeyboardButton("🔙 رجوع", callback_data="adm_section:users")],
        ]
    )
    return text, InlineKeyboardMarkup(rows)


def subscription_detail_view(user_id: int):
    item = db_get_subscription_detail(int(user_id))
    if not item or not item.get("user_id"):
        return "المستخدم غير موجود في قاعدة البيانات.", InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔙 رجوع", callback_data="adm_sub:list:active:0")]]
        )
    name = " ".join(x for x in (item.get("first_name"), item.get("last_name")) if x) or "بدون اسم"
    state = str(item.get("status") or "none")
    expiry = "دائم" if item.get("is_permanent") else str(item.get("expires_at") or "غير محدد")[:19]
    text = (
        f"👤 <b>تفاصيل الاشتراك</b>\n\nالاسم: {escape(name)}\n"
        f"المستخدم: <code>{int(user_id)}</code>\n"
        f"الحالة: <b>{escape(state)}</b>\nالانتهاء: <b>{escape(expiry)}</b>\n"
        f"ملاحظة الإدارة: {escape(str(item.get('admin_note') or 'لا توجد'))}"
    )
    payment = item.get("payment_status") or {}
    if payment.get("enabled"):
        text += f"\n\nدُفع: {escape(str(payment.get('paid_amount') or '0'))} {escape(str(payment.get('currency') or 'USD'))}\nالمتبقي: {escape(str(payment.get('remaining_amount') or ''))} {escape(str(payment.get('currency') or 'USD'))}\nملاحظة الدفع: {escape(str(payment.get('note') or ''))}"
    rows = [
        [
            InlineKeyboardButton("➕ 7 أيام", callback_data=f"adm_sub:extend:{user_id}:7"),
            InlineKeyboardButton("➕ شهر", callback_data=f"adm_sub:extend:{user_id}:30"),
        ],
        [
            InlineKeyboardButton("➕ شهران", callback_data=f"adm_sub:extend:{user_id}:60"),
            InlineKeyboardButton("➕ 3 أشهر", callback_data=f"adm_sub:extend:{user_id}:90"),
        ],
        [
            InlineKeyboardButton("➕ مدة مخصصة", callback_data=f"adm_sub:extend_custom:{user_id}"),
            InlineKeyboardButton("♾ دائم", callback_data=f"adm_sub:permanent:{user_id}"),
        ],
        [
            InlineKeyboardButton(
                "💰 حالة الدفعة الجزئية", callback_data=f"adm_sub:balance:{user_id}"
            ),
            InlineKeyboardButton("📝 ملاحظة", callback_data=f"adm_sub:note:{user_id}"),
        ],
        [
            InlineKeyboardButton(
                "🤫 تفعيل بصمت", callback_data=f"adm_sub:quiet_activation:{user_id}"
            )
        ],
    ]
    if state == "active":
        rows.append(
            [
                InlineKeyboardButton(
                    "❌ سحب الاشتراك فورًا", callback_data=f"adm_sub:revoke:{user_id}"
                )
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    "🔄 إعادة تفعيل شهر", callback_data=f"adm_sub:reactivate:{user_id}"
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton("🔙 قائمة الاشتراكات", callback_data="adm_sub:list:active:0")]
    )
    return text, InlineKeyboardMarkup(rows)


def _parse_subscription_payment_input(text: str) -> tuple[str, str, str, str]:
    """Parse payment balances, preferring the current hyphen-separated format."""
    separator = "-" if "-" in text else "؛" if "؛" in text else ";"
    parts = [part.strip() for part in text.split(separator, 3)]
    if len(parts) < 2 or not parts[0] or not parts[1]:
        raise ValueError("format")
    currency = parts[2] if len(parts) > 2 and parts[2] else "USD"
    note = parts[3] if len(parts) > 3 else ""
    return parts[0], parts[1], currency, note


async def _safe_edit_subscription_message(query, text, reply_markup=None):
    """Update subscription cards without surfacing harmless Telegram no-op errors."""
    try:
        await query.edit_message_text(
            text,
            reply_markup=reply_markup,
            parse_mode=ParseMode.HTML,
        )
    except BadRequest as exc:
        message = str(exc).lower()
        if (
            "message is not modified" in message
            or "query is too old" in message
            or "query id is invalid" in message
        ):
            logger.info("Ignored harmless subscription callback update: %s", type(exc).__name__)
            return False
        raise
    return True




GIFT_CODES_PAGE_SIZE = 10
GIFT_CODE_USERS_PAGE_SIZE = 10


def gift_codes_menu_view() -> tuple[str, InlineKeyboardMarkup]:
    """Render the main gift-code administration menu."""
    return (
        "🎁 <b>أكواد الاشتراك الهدية</b>\n\n"
        "اختر الإجراء المطلوب:",
        InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("📚 سجل الأكواد والمستخدمين", callback_data="adm_gift:history")],
                [InlineKeyboardButton("➕ إنشاء كود جديد", callback_data="adm_gift:create")],
                [InlineKeyboardButton("🔙 إدارة الاشتراكات", callback_data="adm_sub:list:active:0")],
            ]
        ),
    )


def gift_codes_history_view(page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    total = db_count_gift_codes()
    total_pages = max(1, (total + GIFT_CODES_PAGE_SIZE - 1) // GIFT_CODES_PAGE_SIZE)
    page = max(0, min(int(page), total_pages - 1))
    offset = page * GIFT_CODES_PAGE_SIZE
    items = db_list_gift_code_history(
        code_limit=GIFT_CODES_PAGE_SIZE, users_per_code=1, offset=offset
    )
    rows = [
        [InlineKeyboardButton(
            f"🎟 {str(item['code']['code'])[:45]} ({item['code']['used_count']}/{item['code']['max_uses']})",
            callback_data=f"adm_gift:detail:{offset + index}:0",
        )]
        for index, item in enumerate(items)
    ]
    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton("⬅️ السابق", callback_data=f"adm_gift:history:{page - 1}"))
    if page + 1 < total_pages:
        navigation.append(InlineKeyboardButton("التالي ➡️", callback_data=f"adm_gift:history:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.extend([
        [InlineKeyboardButton("➕ إنشاء كود جديد", callback_data="adm_gift:create")],
        [InlineKeyboardButton("🔙 إدارة الاشتراكات", callback_data="adm_sub:list:active:0")],
    ])
    text = (
        "🎟 <b>سجل أكواد الاشتراك الهدية</b>\n"
        f"اختر كودًا لعرض المشتركين وأرقامهم. الصفحة <b>{page + 1}/{total_pages}</b>\n\n"
        + ("اختر أحد الأكواد أدناه:" if items else "لا توجد أكواد منشأة بعد.")
    )
    return text, InlineKeyboardMarkup(rows)


def gift_code_detail_view(
    code_index: int, user_page: int = 0, request_group: str = "completed"
) -> tuple[str, InlineKeyboardMarkup]:
    code_index = max(0, int(code_index))
    user_page = max(0, int(user_page))
    if request_group not in {"completed", "verified"}:
        request_group = "completed"
    items = db_list_gift_code_history(
        code_limit=1,
        users_per_code=GIFT_CODE_USERS_PAGE_SIZE,
        offset=code_index,
        user_offset=user_page * GIFT_CODE_USERS_PAGE_SIZE,
        request_group=request_group,
    )
    if not items:
        return "لم يعد هذا الكود موجودًا.", InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔙 سجل الأكواد", callback_data="adm_gift:history")]]
        )
    item = items[0]
    code = item["code"]
    total_users = item["request_count"]
    is_offer_code = bool(str(code.get("offer_url") or "").strip())
    group_label = (
        "المشتركون الذين أكملوا العرض"
        if request_group == "completed"
        else "تحققوا من الرقم ولم يكملوا العرض"
    )
    lines = [
        f"🎟 <b>الكود: <code>{escape(str(code['code']))}</code></b>",
        f"المدة: {int(code['duration_days'])} يوم | الاستخدام: {int(code['used_count'])}/{int(code['max_uses'])}",
        f"الحالة: {escape(str(code['status']))}",
        (
            f"✅ أكملوا العرض: <b>{item['completed_count']}</b>\n"
            f"📱 تحققوا من الرقم فقط: <b>{item['verified_count']}</b>\n"
            f"<b>{escape(group_label)} — الصفحة {user_page + 1}</b>"
            if is_offer_code
            else f"المستخدمون المعتمدون: <b>{total_users}</b> — الصفحة {user_page + 1}"
        ),
        "",
    ]
    subscriber_cards = []
    for request in item["requests"]:
        name = " ".join(
            value for value in (request.get("first_name"), request.get("last_name")) if value
        ) or "بدون اسم"
        username = f" (@{escape(str(request['username']))})" if request.get("username") else ""
        phone = escape(str(request.get("phone") or "غير مسجل"))
        subscriber_cards.append(
            f"⬤ المشترك: {escape(name)}{username}\n ِ  الـID الخاص بالمشترك: <code>{int(request['user_id'])}</code>\n"
            f" ِ  الهاتف: <code>{phone}</code>"
        )
    if subscriber_cards:
        lines.append("\n\n\n".join(subscriber_cards))
    if not total_users:
        lines.append(
            "لا يوجد مستخدمون في هذا السجل بعد."
            if request_group == "verified"
            else "لم يشترك أحد عبر هذا الكود بعد."
        )
    rows = []
    if is_offer_code:
        rows.append([
            InlineKeyboardButton(
                f"✅ المكتملون ({item['completed_count']})",
                callback_data=f"adm_gift:detail:{code_index}:completed:0",
            ),
            InlineKeyboardButton(
                f"📱 تحققوا فقط ({item['verified_count']})",
                callback_data=f"adm_gift:detail:{code_index}:verified:0",
            ),
        ])
    user_pages = max(1, (total_users + GIFT_CODE_USERS_PAGE_SIZE - 1) // GIFT_CODE_USERS_PAGE_SIZE)
    navigation = []
    if user_page > 0:
        navigation.append(InlineKeyboardButton(
            "⬅️ السابق",
            callback_data=f"adm_gift:detail:{code_index}:{request_group}:{user_page - 1}",
        ))
    if user_page + 1 < user_pages:
        navigation.append(InlineKeyboardButton(
            "التالي ➡️",
            callback_data=f"adm_gift:detail:{code_index}:{request_group}:{user_page + 1}",
        ))
    if navigation:
        rows.append(navigation)
    rows.append([InlineKeyboardButton(
        "🔙 سجل الأكواد", callback_data=f"adm_gift:history:{code_index // GIFT_CODES_PAGE_SIZE}"
    )])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _safe_edit_gift_view(query, text: str, keyboard: InlineKeyboardMarkup) -> None:
    """Render gift-code pages without failing on repeated Telegram callbacks."""
    try:
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
    except BadRequest as exc:
        error_text = str(exc).lower()
        if "message is not modified" in error_text:
            await query.answer("هذه الصفحة محدثة بالفعل.")
            return
        raise


def _validate_gift_offer_url(value: str) -> str | None:
    """Return a valid existing offer URL, or None for an invalid/closed offer."""
    url = str(value or "").strip()
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.netloc.lower() not in {
        "t.me",
        "www.t.me",
        "telegram.me",
        "www.telegram.me",
    }:
        return None
    token = parse_qs(parsed.query).get("start", [""])[0]
    if not token.startswith("offer_") or not token[6:] or len(token) > 100:
        return None
    offer = db_get_offer_by_token(hashlib.sha256(token[6:].encode("utf-8")).hexdigest())
    if not offer or str(offer.get("status") or "").lower() != "active":
        return None
    return url


async def handle_gift_admin_input(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> bool:
    action = context.user_data.get("admin_action")
    if not isinstance(action, dict) or action.get("kind") != "gift":
        return False
    step = action.get("step")
    if step == "code":
        context.user_data["admin_action"] = {"kind": "gift", "step": "days", "code": text.strip()}
        await update.message.reply_text("اختر نوع الاشتراك:", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("شهر (30 يوم)", callback_data="adm_gift:type:30"), InlineKeyboardButton("3 أشهر", callback_data="adm_gift:type:90")],
            [InlineKeyboardButton("سنة", callback_data="adm_gift:type:365")],
            [InlineKeyboardButton("🎁 عرض خاص", callback_data="adm_gift:type:offer")],
        ]))
        return True
    if step == "offer_url":
        offer_url = _validate_gift_offer_url(text)
        if not offer_url:
            await update.message.reply_text(
                "❌ رابط العرض غير صالح أو العرض غير موجود/متوقف.\n"
                "أرسل رابط العرض الذي يبدأ بـ https://t.me/... وتأكد أن العرض فعّال."
            )
            return True
        context.user_data["admin_action"] = {
            **action,
            "step": "uses",
            "days": 0,
            "offer_url": offer_url,
        }
        await update.message.reply_text("أرسل عدد الأشخاص المسموح لهم باستخدام كود العرض.")
        return True
    if step == "uses":
        try:
            uses = int(text.strip())
            result = db_create_gift_code(
                action["code"],
                int(action["days"]),
                uses,
                update.effective_user.id,
                offer_url=str(action.get("offer_url") or ""),
            )
        except (ValueError, TypeError):
            await update.message.reply_text("القيمة غير صالحة. أرسل عددًا صحيحًا أكبر من صفر.")
            return True
        context.user_data.pop("admin_action", None)
        details = (
            f"الكود: <code>{escape(result['code'])}</code>\n"
            + (
                f"الرابط المرتبط: <code>{escape(result['offer_url'])}</code>\n"
                if result.get("offer_url")
                else f"المدة: {result['duration_days']} يوم\n"
            )
            + f"عدد الأشخاص: {result['max_uses']}"
        )
        await update.message.reply_text(
            f"✅ تم إنشاء كود الاشتراك الهدية.\n\n{details}",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🔙 رجوع إلى أكواد الهدية", callback_data="adm_gift:menu")],
                ]
            ),
        )
        return True
    return False


async def handle_subscription_admin_input(
    update: Update, context: ContextTypes.DEFAULT_TYPE, text: str
) -> bool:
    action = context.user_data.get("admin_action")
    if not isinstance(action, dict) or action.get("kind") != "subscription":
        return False
    actor_id = update.effective_user.id
    target_id = int(action.get("user_id", 0)) if action.get("user_id") else None
    try:
        if action["action"] == "search":
            query = text.strip()[:100]
            if query.startswith("@"):
                query = query[1:].strip()
            context.user_data["subscription_search"] = query
            context.user_data.pop("admin_action", None)
            view_text, keyboard = subscriptions_view(0, "all", query)
        elif action["action"] == "extend_custom":
            days = int(text.strip())
            db_extend_subscription(target_id, actor_id, days)
            context.user_data.pop("admin_action", None)
            view_text, keyboard = subscription_detail_view(target_id)
        elif action["action"] == "note":
            db_set_subscription_note(target_id, actor_id, text.strip())
            context.user_data.pop("admin_action", None)
            view_text, keyboard = subscription_detail_view(target_id)
        elif action["action"] == "balance":
            paid_amount, remaining_amount, currency, note = _parse_subscription_payment_input(text)
            db_set_subscription_payment_status(
                target_id,
                actor_id,
                paid_amount,
                remaining_amount,
                currency,
                note,
            )
            context.user_data.pop("admin_action", None)
            view_text, keyboard = subscription_detail_view(target_id)
        elif action["action"] == "quiet_partial":
            paid_amount, remaining_amount, currency, note = _parse_subscription_payment_input(text)
            db_grant_subscription_silently(
                target_id,
                actor_id,
                30,
                paid_amount,
                remaining_amount,
                currency,
                note,
            )
            context.user_data.pop("admin_action", None)
            view_text, keyboard = subscription_detail_view(target_id)
        else:
            return False
    except (ValueError, TypeError):
        await update.message.reply_text("القيمة غير صالحة. راجع الصيغة المطلوبة وحاول مجددًا.")
        return True
    await update.message.reply_text(view_text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
    return True


async def handle_payment_rejection_input(
    update: Update, context: ContextTypes.DEFAULT_TYPE, reason: str
) -> bool:
    """Store an admin-entered rejection reason and notify the payment owner once."""
    decision = context.user_data.get("payment_rejection")
    if not isinstance(decision, dict):
        return False
    context.user_data.pop("payment_rejection", None)
    context.user_data.pop("admin_action", None)

    payment_id = int(decision["payment_id"])
    user_id = int(decision["user_id"])
    page = int(decision.get("page", 0))
    source = str(decision.get("source", "0"))
    reason = reason.strip()[:1000] or "لم يتم تحديد سبب إضافي."
    changed = db_decide_payment(
        payment_id,
        user_id,
        approved=False,
        reject_reason=reason,
        actor_id=update.effective_user.id,
    )
    if changed:
        message = (
            f"❌ تم رفض طلب الدفع رقم #{payment_id}.\n\n"
            f"السبب: {escape(reason)}\n\n"
            "إذا كنت ترى أن هناك خطأ، يرجى مراجعة بيانات الدفع والتواصل مع الدعم."
        )
        await safe_send(context.bot, user_id, text=message, parse_mode=ParseMode.HTML)
        result = f"✅ رُفض الطلب #{payment_id} وحُفظ السبب وأُرسل للمستخدم."
    else:
        result = f"⚠️ لم يُرفض الطلب #{payment_id} لأنه لم يعد معلقاً؛ قد يكون عولج مسبقاً."

    if source == "notice":
        source_chat_id = decision.get("source_chat_id")
        source_message_id = decision.get("source_message_id")
        if source_chat_id is not None and source_message_id is not None:
            try:
                await context.bot.edit_message_text(
                    chat_id=int(source_chat_id),
                    message_id=int(source_message_id),
                    text=result,
                )
            except TelegramError:
                logger.exception("Could not update direct payment-decision notice")
                await update.effective_message.reply_text(result)
        else:
            await update.effective_message.reply_text(result)
        return True
    await update.effective_message.reply_text(result)
    status = str(context.user_data.get("payment_status", "pending"))
    search = str(context.user_data.get("payment_search", ""))
    text, keyboard, _ = payments_view(page, status, search)
    await update.effective_message.reply_text(
        text,
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
    )
    return True


async def handle_partial_payment_acceptance_input(
    update: Update, context: ContextTypes.DEFAULT_TYPE, text: str
) -> bool:
    decision = context.user_data.get("payment_partial_acceptance")
    if not isinstance(decision, dict):
        return False
    separator = "-" if "-" in text else ";"
    parts = [part.strip() for part in text.split(separator, 3)]
    if len(parts) < 2 or not parts[0] or not parts[1]:
        await update.message.reply_text(
            "الصيغة غير صحيحة. أرسل: المبلغ المدفوع-المبلغ المتبقي-العملة-ملاحظة اختيارية\n"
            "مثال: 10-5-USD-دفعة أولى"
        )
        return True
    paid_amount, remaining_amount = parts[0], parts[1]
    try:
        paid_value = Decimal(paid_amount)
        remaining_value = Decimal(remaining_amount)
        if (
            not paid_value.is_finite()
            or not remaining_value.is_finite()
            or paid_value < 0
            or remaining_value < 0
        ):
            raise InvalidOperation
    except InvalidOperation:
        await update.message.reply_text(
            "المبلغان يجب أن يكونا رقمين غير سالبين. أعد الإرسال بالقالب المطلوب."
        )
        return True
    currency = parts[2] if len(parts) > 2 and parts[2] else "USD"
    note = parts[3] if len(parts) > 3 else ""
    try:
        changed = db_decide_payment(
            int(decision["payment_id"]),
            int(decision["user_id"]),
            approved=True,
            actor_id=update.effective_user.id,
            acceptance_type="partial",
        )
        if not changed:
            context.user_data.pop("payment_partial_acceptance", None)
            context.user_data.pop("admin_action", None)
            await update.message.reply_text("هذا الطلب لم يعد معلقًا؛ ربما تمت معالجته سابقًا.")
            return True
        db_set_subscription_payment_status(
            int(decision["user_id"]),
            update.effective_user.id,
            paid_amount,
            remaining_amount,
            currency,
            note,
        )
    except (TypeError, ValueError):
        await update.message.reply_text("المبلغ أو الصيغة غير صالحة. أعد الإرسال بالقالب المطلوب.")
        return True
    context.user_data.pop("payment_partial_acceptance", None)
    context.user_data.pop("admin_action", None)
    user_id = int(decision["user_id"])
    await safe_send(
        context.bot,
        user_id,
        text=(
            "📋 <b>حالة اشتراكك</b>\n\n"
            "الحالة: ⏳ <b>قيد إكمال الدفع</b>\n\n"
            f"المبلغ المدفوع: <b>{escape(paid_amount)} {escape(currency)}</b>.\n"
            f"المبلغ المتبقي: <b>{escape(remaining_amount)} {escape(currency)}</b>.\n"
            "لإكمال الاشتراك تواصل مع إدارة البوت."
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=ReplyKeyboardRemove(),
    )
    result = f"⏳ تم قبول الدفعة جزئيًا للمستخدم {user_id} وتسجيل المبلغ المتبقي."
    if decision.get("source") == "notice":
        await update.message.reply_text(result)
    else:
        status = str(context.user_data.get("payment_status", "pending"))
        search = str(context.user_data.get("payment_search", ""))
        view_text, keyboard, _ = payments_view(int(decision.get("page", 0)), status, search)
        await update.message.reply_text(view_text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
    return True


async def execute_channel_toggle(update, context, target_id: int, report_id: str | None = None):
    """Toggle actual Telegram ban state across all active, eligible channels and persist a paginated report."""
    channels = [c for c in db_get_linked_channels() if c["enabled"] and c["can_restrict"]]
    states = []
    for ch in channels:
        try:
            member = await context.bot.get_chat_member(ch["chat_id"], target_id)
            states.append((ch, member.status == "kicked", True))
        except Exception:
            states.append((ch, False, False))
    unban_all = bool(states) and all(banned and checked for _, banned, checked in states)
    if report_id is None:
        # Initial display is a read-only status card; the button performs the toggle.
        verb = "رفع الحظر عن الكل" if unban_all else "حظر غير المحظورين"
        details = [
            f"{ch['title'] or ch['chat_id']} (ID {ch['chat_id']}): "
            f"{'محظور فعليًا' if banned else 'غير محظور' if checked else 'تعذّر التحقق من حالته'}"
            for ch, banned, checked in states
        ]
        pages = [
            f"حالة الحظر من القنوات\nID المستخدم: {target_id}\n"
            f"المؤهلون: {len(channels)}\nالإجراء المقترح: {verb}\n\n"
            + "\n\n".join(details[i : i + 5])
            for i in range(0, max(1, len(details)), 5)
        ]
        if not details:
            pages = [f"حالة الحظر من القنوات\nID المستخدم: {target_id}\nلا توجد قنوات مؤهلة."]
        report_id = secrets.token_hex(4)
        db_save_channel_ban_report(report_id, update.effective_user.id, pages)
        await update.callback_query.message.edit_text(
            pages[0], reply_markup=channel_ban_report_keyboard(report_id, 0, len(pages))
        )
        return
    verb = "رفع الحظر" if unban_all else "الحظر"
    await update.callback_query.message.edit_text(f"⏳ جاري {verb} والتحقق من القنوات...")
    results = []
    verified = 0
    failed = 0
    for ch, banned, checked in states:
        cid, title = ch["chat_id"], ch["title"] or str(ch["chat_id"])
        try:
            if unban_all:
                await context.bot.unban_chat_member(
                    chat_id=cid, user_id=target_id, only_if_banned=True
                )
                member = await context.bot.get_chat_member(chat_id=cid, user_id=target_id)
                if member.status == "kicked":
                    raise RuntimeError(
                        "ما زال Telegram يعرض حالة المستخدم kicked بعد طلب رفع الحظر"
                    )
                status, detail = "تم رفع الحظر والتحقق", f"حالة Telegram الحالية: {member.status}"
                db_save_channel_ban_result(target_id, cid, status, detail)
                verified += 1
            elif not banned:
                await context.bot.ban_chat_member(chat_id=cid, user_id=target_id)
                member = await context.bot.get_chat_member(chat_id=cid, user_id=target_id)
                if member.status != "kicked":
                    raise RuntimeError(f"حالة Telegram: {member.status}")
                status, detail = "نجح", "تم الحظر والتحقق من Telegram"
                db_save_channel_ban_result(target_id, cid, status, detail)
                verified += 1
            else:
                status, detail = "محظور مسبقًا", "لم يتغير"
            results.append(f"{title[:45]} (ID {cid}): {status} — {detail}")
        except Exception:
            # لا تستبدل سجل حظر ناجح بفشل محاولة لاحقة؛ أبقِ التقرير الحالي للفشل فقط.
            failed += 1
            results.append(f"{title[:45]} (ID {cid}): تعذر التنفيذ أو التحقق؛ راجع صلاحيات البوت.")
    if verified:
        db_add_global_ban(target_id, update.effective_user.id)
    if unban_all:
        db_remove_global_ban(target_id)
    summary = (
        f"تقرير حالة الحظر من القنوات\nID المستخدم: {target_id}\nالإجراء: {verb}\n"
        f"القنوات المفعّلة والمؤهلة: {len(channels)}\n"
        f"تم التحقق من الإجراء: {verified}\nفشل أو تعذّر التحقق: {failed}"
    )
    output = [
        summary + "\n\n" + "\n\n".join(results[i : i + 5]) for i in range(0, len(results), 5)
    ] or [summary + "\nلا توجد قنوات مؤهلة."]
    report_id = report_id or secrets.token_hex(4)
    db_save_channel_ban_report(report_id, update.effective_user.id, output)
    await update.callback_query.message.edit_text(
        output[0], reply_markup=channel_ban_report_keyboard(report_id, 0, len(output))
    )


@admin_only
async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from database import db_clear_support_input_mode

    if update.effective_user:
        await asyncio.to_thread(
            db_clear_support_input_mode, "admin", update.effective_user.id
        )
    context.user_data["waiting_code"] = False
    context.user_data.pop("temporary_payment_token", None)
    context.user_data.pop("pay_method", None)
    context.user_data.pop("sub_type", None)
    context.user_data.pop("admin_action", None)
    context.user_data.pop("replying_to_user", None)
    context.user_data.pop("broadcast_temp_minutes", None)
    context.user_data.pop("broadcast_flow", None)

    text, keyboard = await _admin_home_view(update.effective_user.id)
    await update.message.reply_text(
        text,
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
    )


async def edit_admin_panel_message(query, user_id: int) -> None:
    """Return to the dashboard by editing the current admin message."""
    text, keyboard = await _admin_home_view(user_id)
    await query.edit_message_text(
        text,
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
    )


def _admin_button_is_back(message, callback_data: str) -> bool:
    """Recognize only legacy generic admin back callbacks.

    Section-specific callbacks can have a label containing «رجوع» or «إلغاء»
    while their callback data points to a fresh DB-backed view. Treating the
    label as a generic back action used to intercept that explicit destination.
    """
    if callback_data in {"adm_back", "adm_main"}:
        return True
    return False




async def handle_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    if update.effective_user.id not in ADMIN_IDS:
        logger.warning("Rejected admin callback from user_id=%s", update.effective_user.id)
        return
    if data == "adm_maintenance:menu":
        text, keyboard = _maintenance_mode_view()
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        return
    if data == "adm_maintenance:modes":
        text, keyboard = _maintenance_modes_view()
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        return
    if data == "adm_maintenance:messages":
        text, keyboard = _maintenance_messages_view()
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        return
    if data == "adm_maintenance:queue":
        text, keyboard = _maintenance_queue_view()
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        return
    if data.startswith("adm_maintenance:queue_page:"):
        try:
            page = max(0, int(data.rsplit(":", 1)[1]))
        except ValueError:
            await query.answer("رقم الصفحة غير صالح.", show_alert=True)
            return
        text, keyboard = _maintenance_queue_view(page)
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        return
    if data == "adm_maintenance:queue_allow_all":
        count = len(db_list_maintenance_access_requests("pending"))
        if not count:
            text, keyboard = _maintenance_queue_view()
            await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
            await query.answer("لا توجد طلبات معلقة.")
            return
        await query.edit_message_text(
            f"⚠️ <b>تأكيد السماح لجميع الطلبات المعلقة</b>\n\nسيتم اعتماد {count} مستخدمًا دفعة واحدة. هل تريد المتابعة؟",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ نعم، اسمح للجميع", callback_data="adm_maintenance:queue_allow_all_confirm")],
                [InlineKeyboardButton("إلغاء والعودة للقائمة", callback_data="adm_maintenance:queue")],
            ]),
            parse_mode=ParseMode.HTML,
        )
        return
    if data == "adm_maintenance:queue_allow_all_confirm":
        approved = db_allow_all_maintenance_access_requests(update.effective_user.id)
        notification = db_get_access_granted_message()
        for request_item in approved:
            previous_reply_id = db_get_maintenance_reply_message_id(int(request_item["user_id"]))
            if previous_reply_id is not None:
                try:
                    await context.bot.delete_message(
                        chat_id=int(request_item["user_id"]), message_id=previous_reply_id
                    )
                except TelegramError:
                    logger.info("Could not remove old maintenance notice for user_id=%s", request_item["user_id"])
                finally:
                    db_clear_maintenance_reply_message_id(int(request_item["user_id"]))
            if request_item.get("request_type") != "inactive" and notification.get("text"):
                try:
                    await context.bot.send_message(
                        chat_id=int(request_item["user_id"]),
                        text=notification["text"],
                        entities=[
                            MessageEntity.de_json(item, context.bot)
                            for item in notification.get("entities", [])
                        ] or None,
                    )
                except TelegramError:
                    logger.info("Could not send access notice to user_id=%s", request_item["user_id"], exc_info=True)
        text, keyboard = _maintenance_queue_view()
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        await query.answer(f"تم السماح لـ {len(approved)} مستخدمًا.")
        return
    if data.startswith(("adm_maintenance:keep:", "adm_maintenance:queue_keep:")):
        queue_action = data.startswith("adm_maintenance:queue_keep:")
        try:
            parts = data.split(":")
            target_id = int(parts[-2]) if queue_action and len(parts) >= 4 else int(parts[-1])
            page = max(0, int(parts[-1])) if queue_action and len(parts) >= 4 else 0
        except ValueError:
            await query.answer("معرّف المستخدم غير صالح.", show_alert=True)
            return
        pending_ids = {
            int(item["user_id"]) for item in db_list_maintenance_access_requests("pending")
        }
        if target_id not in pending_ids:
            await query.answer("المستخدم ليس في قائمة الانتظار.", show_alert=True)
            return
        if queue_action:
            text, keyboard = _maintenance_queue_view(page)
            await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        else:
            pending_count = len(db_list_maintenance_access_requests("pending"))
            await query.edit_message_text(
                "⏳ <b>تم إبقاء المستخدم في قائمة الانتظار.</b>\nلن تصله رسالة، وستظل الصيانة ظاهرة له.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(f"عرض الطلبات المعلقة ({pending_count})", callback_data="adm_maintenance:queue")
                ]]),
                parse_mode=ParseMode.HTML,
            )
        await query.answer("سيبقى المستخدم في قائمة الانتظار وتظل الصيانة ظاهرة له.")
        return
    if data.startswith(("adm_maintenance:allow:", "adm_maintenance:reactivate:", "adm_maintenance:queue_allow:", "adm_maintenance:queue_reactivate:")):
        queue_action = data.startswith("adm_maintenance:queue_")
        is_reactivation = data.startswith(("adm_maintenance:reactivate:", "adm_maintenance:queue_reactivate:"))
        try:
            parts = data.split(":")
            target_id = int(parts[-2]) if queue_action and len(parts) >= 4 else int(parts[-1])
            page = max(0, int(parts[-1])) if queue_action and len(parts) >= 4 else 0
        except ValueError:
            await query.answer("معرّف المستخدم غير صالح.", show_alert=True)
            return
        request = db_decide_maintenance_access(target_id, update.effective_user.id, True)
        if request is None:
            await query.answer("لم يعد الطلب معلقًا أو سبق اتخاذ إجراء بشأنه.", show_alert=True)
            return
        previous_reply_id = db_get_maintenance_reply_message_id(target_id)
        if previous_reply_id is not None:
            try:
                await context.bot.delete_message(chat_id=target_id, message_id=previous_reply_id)
            except TelegramError:
                logger.info("Could not remove old maintenance notice for user_id=%s", target_id)
            finally:
                db_clear_maintenance_reply_message_id(target_id)
        # The same optional, formatted message is used for first-time approval and reactivation.
        notification = db_get_access_granted_message()
        if request.get("request_type") != "inactive" and notification.get("text"):
            try:
                await context.bot.send_message(
                    chat_id=target_id,
                    text=notification["text"],
                    entities=[
                        MessageEntity.de_json(item, context.bot)
                        for item in notification.get("entities", [])
                    ] or None,
                )
            except TelegramError:
                logger.info("Could not send access-granted notice to user_id=%s", target_id, exc_info=True)
        await query.answer(
            "تمت إعادة تنشيط المستخدم." if is_reactivation
            else "تم السماح للمستخدم؛ أصبح مسجلًا في البوت."
        )
        if queue_action:
            text, keyboard = _maintenance_queue_view(page)
            await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        else:
            pending_count = len(db_list_maintenance_access_requests("pending"))
            await query.edit_message_text(
                "✅ <b>تمت إعادة تنشيط المستخدم.</b>" if is_reactivation else "✅ <b>تمت الموافقة على المستخدم.</b>",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(f"عرض الطلبات المعلقة ({pending_count})", callback_data="adm_maintenance:queue")
                ]]) if pending_count else InlineKeyboardMarkup([[
                    InlineKeyboardButton("فتح قائمة الطلبات", callback_data="adm_maintenance:queue")
                ]]),
                parse_mode=ParseMode.HTML,
            )
        return
    if data == "adm_maintenance:edit_access_message":
        context.user_data["admin_action"] = "maintenance_access_message"
        current = db_get_access_granted_message()
        prompt = (
            "أرسل رسالة السماح الاختيارية. عند ضبطها ستصل الرسالة نفسها بعد موافقة المشرف على طلب السماح الأولي أو إعادة تنشيط الحساب."
            if not current.get("text") else f"رسالة السماح الحالية (تُرسل بعد السماح الأولي وإعادة التنشيط):\n{escape(current['text'])}\n\nأرسل النص الجديد مع تنسيقه من أدوات Telegram."
        )
        await query.edit_message_text(
            prompt,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("تعطيل رسالة الإشعار", callback_data="adm_maintenance:clear_access_message")],
                [InlineKeyboardButton("إلغاء", callback_data="adm_maintenance:cancel_message_edit")],
            ]),
        )
        return
    if data == "adm_maintenance:clear_access_message":
        db_set_access_granted_message("")
        context.user_data.pop("admin_action", None)
        text, keyboard = _maintenance_messages_view()
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        await query.answer("تم تعطيل رسالة الإشعار.")
        return
    if data == "adm_maintenance:edit_reply":
        context.user_data["admin_action"] = "maintenance_reply"
        await query.edit_message_text(
            "أرسل الآن نص رد الصيانة كما تريد ظهوره للمستخدم. استخدم أدوات تنسيق Telegram (عريض، مائل، روابط، وغيرها)؛ وسيُحفظ التنسيق كما أرسلته.\n\n"
            "لإلغاء العملية، اضغط الزر أدناه.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("↩️ استعادة الرد الافتراضي", callback_data="adm_maintenance:default_reply")],
                    [InlineKeyboardButton("إلغاء", callback_data="adm_maintenance:cancel_message_edit")],
                ]
            ),
        )
        return
    if data == "adm_maintenance:edit_inactive_message":
        context.user_data["admin_action"] = "maintenance_inactive_message"
        current = db_get_inactive_maintenance_message()
        prompt = (
            "أرسل رسالة إعادة التنشيط التي ستصل للمستخدم بعد غياب يتجاوز 48 ساعة. "
            "استخدم تنسيق Telegram المطلوب؛ سيُحفظ كما هو."
            if current["text"] == DEFAULT_INACTIVE_MAINTENANCE_MESSAGE
            else f"الرسالة الحالية:\n{escape(current['text'])}\n\nأرسل الرسالة الجديدة مع تنسيق Telegram."
        )
        await query.edit_message_text(
            prompt,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("↩️ استعادة الرسالة الافتراضية", callback_data="adm_maintenance:default_inactive_message")],
                [InlineKeyboardButton("إلغاء", callback_data="adm_maintenance:cancel_message_edit")],
            ]),
        )
        return
    if data == "adm_maintenance:default_inactive_message":
        db_reset_inactive_maintenance_message()
        context.user_data.pop("admin_action", None)
        text, keyboard = _maintenance_messages_view()
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        await query.answer("تم استعادة رسالة إعادة التنشيط الافتراضية.")
        return
    if data == "adm_maintenance:cancel_message_edit":
        context.user_data.pop("admin_action", None)
        text, keyboard = _maintenance_messages_view()
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        return
    if data == "adm_maintenance:cancel_edit":
        context.user_data.pop("admin_action", None)
        text, keyboard = _maintenance_mode_view()
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        return
    if data == "adm_maintenance:default_reply":
        db_reset_maintenance_reply()
        context.user_data.pop("admin_action", None)
        text, keyboard = _maintenance_messages_view()
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        await query.answer("تم استعادة رد الصيانة الافتراضي.")
        return
    if data.startswith("adm_maintenance:set:"):
        mode = data.rsplit(":", 1)[-1]
        if mode not in {"off", "existing_only", "admins_only"}:
            await query.answer("خيار الصيانة غير معروف.", show_alert=True)
            return
        db_set_maintenance_mode(mode)
        text, keyboard = _maintenance_mode_view()
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        await query.answer("تم تحديث وضع الصيانة.")
        return
    message = query.message
    if data.startswith("adm_ich:"):
        await handle_individual_admin_callback(update, context)
        return
    if data == "adm_users_export":
        text, keyboard = _users_export_options_view()
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        return
    if data in {"adm_users_export:pdf", "adm_users_export:txt"}:
        chat = update.effective_chat
        if not chat or getattr(chat, "type", "") != "private":
            await query.answer(
                "حمايةً لأرقام الهواتف، افتح أدوات الإدارة في المحادثة الخاصة مع البوت.",
                show_alert=True,
            )
            return
        export_format = data.rsplit(":", 1)[1]
        await query.answer("⏳ جارٍ تجهيز الملف…")
        try:
            users = await asyncio.to_thread(db_get_users_with_phone)
            if not users:
                await query.edit_message_text(
                    "لا يوجد مستخدمون لديهم أرقام هواتف محفوظة.",
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton("🔙 رجوع", callback_data="adm_section:tools")]]
                    ),
                )
                return
            generated_at = datetime.datetime.now(datetime.timezone.utc)
            file_data = await asyncio.to_thread(
                build_users_pdf if export_format == "pdf" else build_users_txt,
                users,
                generated_at,
            )
            extension = export_format
            filename = f"users_with_phones_{generated_at:%Y%m%d_%H%M%S}.{extension}"
            await query.edit_message_text("✅ تم تجهيز الملف، أرسله لك البوت في هذه المحادثة.")
            await context.bot.send_document(
                chat_id=int(chat.id),
                document=InputFile(BytesIO(file_data), filename=filename),
                caption=f"قائمة مرقّمة تضم {len(users)} مستخدمًا لديهم أرقام محفوظة.",
            )
        except Exception:
            logger.exception("Failed to generate/send private user phone export")
            await context.bot.send_message(
                chat_id=int(chat.id),
                text="تعذر تجهيز الملف أو إرساله. تحقق من إعدادات PDF أو مساحة التخزين وحاول مجددًا.",
            )
        return
    if data == "adm_activity:search":
        context.user_data["admin_action"] = "user_activity_search"
        await query.answer()
        await query.edit_message_text(
            "🔎 أرسل ID المستخدم أو @username للبحث عن نشاطه الكامل.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 رجوع", callback_data="adm_section:users")]]
            ),
        )
        return
    if data.startswith("adm_activity:"):
        parts = data.split(":")
        if len(parts) == 4 and parts[1] in {"summary", "messages", "current_channels", "channels", "support", "finance"}:
            try:
                target_id = int(parts[2])
                page = max(0, int(parts[3]))
            except ValueError:
                await query.answer("بيانات البحث غير صالحة.", show_alert=True)
                return
            if parts[1] == "current_channels":
                await query.answer("⏳ جارٍ فحص القنوات المرتبطة...")
                live_channels = []
                for channel in db_get_linked_channels():
                    item = dict(channel)
                    try:
                        member = await context.bot.get_chat_member(
                            chat_id=int(item["chat_id"]), user_id=target_id
                        )
                        status = str(getattr(member, "status", ""))
                        is_member = status in {"member", "administrator", "creator", "restricted"}
                        if status == "kicked":
                            item["membership_status"] = "محظور"
                        else:
                            item["membership_status"] = "مشترك" if is_member else "غير مشترك"
                    except TelegramError:
                        item["membership_status"] = "تعذر التحقق من Telegram"
                    live_channels.append(item)
                text, markup = user_activity_linked_channels_view(target_id, live_channels)
            else:
                text, markup = user_activity_view(target_id, parts[1], page)
            if parts[1] != "current_channels":
                await query.answer()
            await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
            return
    if data == "adm_operations":
        text, markup = _operations_view()
        await query.answer("✅ تم تحديث المؤشرات.")
        try:
            await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
        return
    if data.startswith("adm_audit:"):
        try:
            offset = max(0, int(data.split(":", 1)[1]))
        except ValueError:
            offset = 0
        text, markup = _audit_view(offset)
        await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        return
    if data == "adm_referrals":
        settings = db_get_referral_settings()
        pending_free_total = db_count_free_subscription_requests("pending")
        channel = settings.get("channel_id") or "غير محددة"
        text = (
            "🎁 إدارة نظام الدعوات\n\n"
            f"الحالة: {'مفعّل' if settings['enabled'] else 'معطّل'}\n"
            f"مدة التحقق: {settings['count_hours']} ساعة\n"
            f"النقاط المطلوبة: {settings['points_required']}\nمدة الاشتراك: {settings['free_duration_days']} يوم\n"
            f"طلبات الاشتراك المعلقة: {pending_free_total}\n\n"
            "لا تُمنح الاشتراكات دون موافقة صريحة من الأدمن."
        )
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "⏸ تعطيل النظام" if settings["enabled"] else "▶️ تفعيل النظام",
                        callback_data="adm_ref_toggle",
                    )
                ],
                [InlineKeyboardButton("📡 اختيار قناة الدعوات", callback_data="adm_ref_channels")],
                [
                    InlineKeyboardButton(
                        "🏆 سجل المروجين وترتيبهم", callback_data="adm_ref_leaderboard:0"
                    )
                ],
                [
                    InlineKeyboardButton(
                        "🎯 تعديل النقاط المطلوبة", callback_data="adm_ref_setting:points_required"
                    )
                ],
                [
                    InlineKeyboardButton(
                        "⏱ تعديل مدة التحقق", callback_data="adm_ref_setting:count_hours"
                    )
                ],
                [
                    InlineKeyboardButton(
                        "📅 تعديل مدة الاشتراك", callback_data="adm_ref_setting:free_duration_days"
                    )
                ],
                [InlineKeyboardButton("🔄 تحديث", callback_data="adm_referrals")],
                [InlineKeyboardButton("🔙 إعدادات البوت", callback_data="adm_section:settings")],
            ]
        )
        await query.answer("✅ تم تحديث بيانات نظام الدعوات.")
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
            logger.info("Referral admin view was already up to date")
        return
    if data.startswith("adm_ref_leaderboard:"):
        try:
            page = max(0, int(data.rsplit(":", 1)[1]))
        except ValueError:
            page = 0
        items = db_get_referral_promoter_stats(10, page * 10)
        text = f"🏆 سجل المروجين — الصفحة {page + 1}\nترتيب حسب الإحالات المحتسبة فعليًا\n\n"
        if not items:
            text += "لا توجد روابط دعوة مسجلة."
        for index, item in enumerate(items, page * 10 + 1):
            text += (
                f"{index}. المستخدم <code>{int(item['referrer_user_id'])}</code>\n"
                f"✅ منضمون محتسبون: {int(item['counted'])} | ⏳ معلقة: {int(item['pending'])}\n"
                f"الرابط: <code>{escape(str(item['invite_link']))}</code>\n"
                f"الحالة: {'نشط' if item['status'] == 'active' else 'ملغى'}\n\n"
            )
        nav = []
        if page:
            nav.append(
                InlineKeyboardButton("⬅️ السابق", callback_data=f"adm_ref_leaderboard:{page - 1}")
            )
        if len(items) == 10:
            nav.append(
                InlineKeyboardButton("التالي ➡️", callback_data=f"adm_ref_leaderboard:{page + 1}")
            )
        rows = [nav] if nav else []
        rows.append([InlineKeyboardButton("🔙 إدارة الدعوات", callback_data="adm_referrals")])
        await query.edit_message_text(
            text, reply_markup=InlineKeyboardMarkup(rows), parse_mode=ParseMode.HTML
        )
        return
    if data == "adm_ref_toggle":
        settings = db_get_referral_settings()
        db_set_referral_settings(
            enabled=not bool(settings["enabled"]), actor_id=update.effective_user.id
        )
        await query.answer("تم تحديث حالة نظام الدعوات.")
        await query.edit_message_text(
            "تم تحديث الإعدادات.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "🎁 العودة إلى إدارة الدعوات", callback_data="adm_referrals"
                        )
                    ]
                ]
            ),
        )
        return
    if data == "adm_ref_channels":
        channels = db_get_linked_channels()
        rows = []
        for channel in channels:
            title = str(channel.get("title") or channel.get("chat_id"))[:40]
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{title} ({channel['chat_id']})",
                        callback_data=f"adm_ref_channel:{int(channel['chat_id'])}",
                    )
                ]
            )
        if not rows:
            text = "لا توجد قنوات مسجلة. اربط القناة أولًا من قسم القنوات."
        else:
            text = "اختر قناة الدعوات. ستبقى الإحالات القديمة مرتبطة بقناتها ولن تُحذف."
        rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="adm_referrals")])
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows))
        return
    if data.startswith("adm_ref_channel:"):
        try:
            channel_id = int(data.split(":", 1)[1])
        except ValueError:
            await query.answer("معرّف القناة غير صالح.", show_alert=True)
            return
        if not any(int(item["chat_id"]) == channel_id for item in db_get_linked_channels()):
            await query.answer("القناة غير مسجلة.", show_alert=True)
            return
        change = db_change_referral_channel(channel_id, update.effective_user.id)
        if change is None:
            await query.answer("هذه القناة هي القناة الحالية.", show_alert=True)
            return
        await query.answer("تم اختيار قناة الدعوات ووضع الإشعارات في قائمة الإرسال.")
        await query.edit_message_text(
            "تم حفظ قناة الدعوات دون حذف الإحالات السابقة.\n"
            f"سيتم إشعار {change['affected_users']} مستخدمًا مرتبطًا بالنظام مرة واحدة.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "🎁 العودة إلى إدارة الدعوات", callback_data="adm_referrals"
                        )
                    ]
                ]
            ),
        )
        return
    if data.startswith("adm_ref_setting:"):
        setting = data.split(":", 1)[1]
        labels = {
            "count_hours": "أرسل مدة التحقق بالساعات (1 إلى 720).",
            "points_required": "أرسل عدد النقاط المطلوبة (1 إلى 100000).",
            "free_duration_days": "أرسل مدة الاشتراك المجاني بالأيام (1 إلى 3650).",
        }
        if setting not in labels:
            await query.answer("الإعداد غير صالح.", show_alert=True)
            return
        context.user_data["admin_action"] = f"referral_setting:{setting}"
        await query.edit_message_text(
            labels[setting],
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ إلغاء", callback_data="adm_referrals")]]
            ),
        )
        return
    legacy_offer_home_back = data == "adm_back" and str(
        getattr(message, "text", "") or ""
    ).startswith("🎁 إدارة العروض")
    if data == "offer_admin:admin_home" or legacy_offer_home_back:
        for key in (
            "admin_action",
            "payment_rejection",
            "payment_partial_acceptance",
            "broadcast_flow",
            "broadcast_temp_minutes",
            "replying_to_user",
            "offer_admin_flow",
        ):
            context.user_data.pop(key, None)
        await edit_admin_panel_message(query, update.effective_user.id)
        return
    if data.startswith("offer_admin:"):
        action = data.split(":", 2)[1]
        if action not in {"create", "setting", "reject", "visa_link", "skip_details"}:
            context.user_data.pop("offer_admin_flow", None)
        await remember_offer_admin_prompt(update, context)
        await offer_admin_callback(update, context, data)
        return
    support_in_place_callback = data.startswith(
        (
            "adm_conversation:send:",
            "adm_conversation:cancel:",
            "adm_conversation:notify:",
        )
    )
    if not support_in_place_callback and _admin_button_is_back(message, data):
        for key in (
            "admin_action",
            "payment_rejection",
            "payment_partial_acceptance",
            "broadcast_flow",
            "broadcast_temp_minutes",
            "replying_to_user",
            "offer_admin_flow",
        ):
            context.user_data.pop(key, None)
        if data in {"adm_back", "adm_main"}:
            await edit_admin_panel_message(query, update.effective_user.id)
            return
    if data.startswith("adm_section:"):
        section = data.split(":", 1)[1]
        if section == "broadcast":
            for key in ("admin_action", "broadcast_flow", "broadcast_temp_minutes"):
                context.user_data.pop(key, None)
        text, keyboard = await _admin_section_view(section, update.effective_user.id)
        await query.edit_message_text(text, reply_markup=keyboard)
        return
    if data.startswith("adm_gift:"):
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "menu":
            text, keyboard = gift_codes_menu_view()
            await _safe_edit_gift_view(query, text, keyboard)
            return
        if action == "history":
            page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
            text, keyboard = gift_codes_history_view(page)
            await _safe_edit_gift_view(query, text, keyboard)
            return
        if action == "detail" and len(parts) == 4 and parts[2].isdigit() and parts[3].isdigit():
            text, keyboard = gift_code_detail_view(int(parts[2]), int(parts[3]))
            await _safe_edit_gift_view(query, text, keyboard)
            return
        if (
            action == "detail"
            and len(parts) == 5
            and parts[2].isdigit()
            and parts[3] in {"completed", "verified"}
            and parts[4].isdigit()
        ):
            text, keyboard = gift_code_detail_view(
                int(parts[2]), int(parts[4]), parts[3]
            )
            await _safe_edit_gift_view(query, text, keyboard)
            return
        if action == "create":
            context.user_data["admin_action"] = {"kind": "gift", "step": "code"}
            await _safe_edit_gift_view(
                query,
                "أرسل كود الهدية كما تريد (أحرف أو أرقام، وسيُحفظ بأحرف كبيرة).",
                InlineKeyboardMarkup(
                    [[InlineKeyboardButton("إلغاء", callback_data="adm_gift:menu")]]
                ),
            )
            return
        if action == "type" and len(parts) == 3:
            if parts[2] == "offer":
                context.user_data["admin_action"] = {
                    **context.user_data.get("admin_action", {}),
                    "step": "offer_url",
                }
                await _safe_edit_gift_view(
                    query,
                    "أرسل رابط العرض الذي تريد ربطه بهذا الكود.",
                    InlineKeyboardMarkup(
                        [[InlineKeyboardButton("إلغاء", callback_data="adm_gift:menu")]]
                    ),
                )
                return
            context.user_data["admin_action"] = {
                **context.user_data.get("admin_action", {}), "step": "uses", "days": int(parts[2])
            }
            await _safe_edit_gift_view(
                query,
                "أرسل عدد الأشخاص المسموح لهم باستخدام الكود.",
                InlineKeyboardMarkup(
                    [[InlineKeyboardButton("إلغاء", callback_data="adm_gift:menu")]]
                ),
            )
            return
    if data.startswith("adm_sub:"):
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        actor_id = update.effective_user.id
        if action == "list" and len(parts) >= 4:
            status = parts[2]
            page = int(parts[3])
            text, keyboard = subscriptions_view(
                page, status, context.user_data.get("subscription_search", "")
            )
            await _safe_edit_subscription_message(query, text, keyboard)
            return
        if action == "search":
            context.user_data.pop("subscription_search", None)
            context.user_data["admin_action"] = {"kind": "subscription", "action": "search"}
            await query.edit_message_text(
                "أرسل ID المستخدم أو @username أو الاسم للبحث في جميع مستخدمي البوت، سواء كانوا مشتركين أم لا.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("إلغاء", callback_data="adm_sub:list:active:0")]]
                ),
            )
            return
        if action == "clear_search":
            context.user_data.pop("subscription_search", None)
            context.user_data.pop("admin_action", None)
            text, keyboard = subscriptions_view(0, "active", "")
            await _safe_edit_subscription_message(query, text, keyboard)
            return
        if action == "detail" and len(parts) == 3:
            text, keyboard = subscription_detail_view(int(parts[2]))
            await _safe_edit_subscription_message(query, text, keyboard)
            return
        if action == "quiet_activation" and len(parts) == 3:
            user_id = int(parts[2])
            await _safe_edit_subscription_message(
                query,
                "🤫 <b>تفعيل الاشتراك دون إشعار للمستخدم</b>\n\nاختر طريقة التفعيل. في الحالتين لن يرسل البوت رسالة للمستخدم.",
                InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "✅ كامل — شهر بصمت", callback_data=f"adm_sub:quiet_full:{user_id}"
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                "💰 جزئي — شهر بصمت",
                                callback_data=f"adm_sub:quiet_partial:{user_id}",
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                "🔙 رجوع", callback_data=f"adm_sub:detail:{user_id}"
                            )
                        ],
                    ]
                ),
            )
            return
        if action == "quiet_full" and len(parts) == 3:
            user_id = int(parts[2])
            db_grant_subscription_silently(user_id, actor_id, 30)
            text, keyboard = subscription_detail_view(user_id)
            await _safe_edit_subscription_message(
                query,
                "✅ تم تفعيل الاشتراك الكامل لمدة شهر دون إرسال إشعار للمستخدم.\n\n" + text,
                keyboard,
            )
            return
        if action == "quiet_partial" and len(parts) == 3:
            user_id = int(parts[2])
            context.user_data["admin_action"] = {
                "kind": "subscription",
                "action": "quiet_partial",
                "user_id": user_id,
            }
            await query.edit_message_text(
                "أرسل بيانات الدفعة الجزئية بالصيغة:\nالمبلغ المدفوع-المبلغ المتبقي-العملة-ملاحظة اختيارية\nمثال: 25-25-USD-دفعة أولى\n\nسيُفعّل الاشتراك لشهر ويُسجل الرصيد دون إرسال إشعار للمستخدم.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("إلغاء", callback_data=f"adm_sub:detail:{user_id}")]]
                ),
            )
            return
        if action == "extend" and len(parts) == 4:
            try:
                db_extend_subscription(int(parts[2]), actor_id, int(parts[3]))
                text, keyboard = subscription_detail_view(int(parts[2]))
                await _safe_edit_subscription_message(
                    query, "✅ تم تمديد الاشتراك.\n\n" + text, keyboard
                )
            except (ValueError, TypeError) as exc:
                await query.answer(str(exc), show_alert=True)
            return
        if action == "extend_custom" and len(parts) == 3:
            context.user_data["admin_action"] = {
                "kind": "subscription",
                "action": "extend_custom",
                "user_id": int(parts[2]),
            }
            await query.edit_message_text(
                "أرسل عدد الأيام رقمياً، من 1 إلى 3650.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("إلغاء", callback_data=f"adm_sub:detail:{parts[2]}")]]
                ),
            )
            return
        if action == "permanent" and len(parts) == 3:
            if actor_id != OWNER_ID:
                await query.answer("تحويل الاشتراك إلى دائم مخصص للمالك فقط.", show_alert=True)
                return
            context.user_data["subscription_permanent_target"] = int(parts[2])
            await query.edit_message_text(
                "⚠️ هل أنت متأكد من جعل الاشتراك دائمًا؟ لن ينتهي تلقائيًا.",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "✅ تأكيد", callback_data=f"adm_sub:permanent_confirm:{parts[2]}"
                            ),
                            InlineKeyboardButton(
                                "إلغاء", callback_data=f"adm_sub:detail:{parts[2]}"
                            ),
                        ]
                    ]
                ),
            )
            return
        if action == "permanent_confirm" and len(parts) == 3:
            if actor_id != OWNER_ID:
                await query.answer("هذا الإجراء للمالك فقط.", show_alert=True)
                return
            db_set_subscription_permanent(int(parts[2]), actor_id)
            text, keyboard = subscription_detail_view(int(parts[2]))
            await _safe_edit_subscription_message(
                query, "✅ تم تحويل الاشتراك إلى دائم.\n\n" + text, keyboard
            )
            return
        if action == "reactivate" and len(parts) == 3:
            db_reactivate_subscription(int(parts[2]), actor_id)
            text, keyboard = subscription_detail_view(int(parts[2]))
            await _safe_edit_subscription_message(
                query, "✅ تمت إعادة تفعيل الاشتراك لمدة شهر.\n\n" + text, keyboard
            )
            return
        if action == "revoke" and len(parts) == 3:
            target_id = int(parts[2])
            context.user_data.pop("admin_action", None)
            context.user_data.pop("subscription_revoke_reason", None)
            await query.edit_message_text(
                "⚠️ <b>تأكيد سحب الاشتراك فورًا</b>\n\n"
                "سيُمنع المستخدم من الوصول مباشرة. هل تريد المتابعة؟",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "✅ تأكيد السحب",
                                callback_data=f"adm_sub:revoke_confirm:{target_id}",
                            ),
                            InlineKeyboardButton(
                                "إلغاء", callback_data=f"adm_sub:detail:{target_id}"
                            ),
                        ]
                    ]
                ),
                parse_mode=ParseMode.HTML,
            )
            return
        if action == "revoke_confirm" and len(parts) == 3:
            context.user_data.pop("subscription_revoke_reason", None)
            if db_revoke_subscription(int(parts[2]), actor_id, "إجراء إداري"):
                text, keyboard = subscription_detail_view(int(parts[2]))
                await _safe_edit_subscription_message(
                    query, "✅ تم سحب الاشتراك فورًا.\n\n" + text, keyboard
                )
            else:
                await query.answer("لا يوجد اشتراك فعال لهذا المستخدم.", show_alert=True)
            return
        if action == "note" and len(parts) == 3:
            context.user_data["admin_action"] = {
                "kind": "subscription",
                "action": "note",
                "user_id": int(parts[2]),
            }
            await query.edit_message_text(
                "أرسل الملاحظة التي ستظهر للمستخدم في حالة اشتراكه.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("إلغاء", callback_data=f"adm_sub:detail:{parts[2]}")]]
                ),
            )
            return
        if action == "balance" and len(parts) == 3:
            context.user_data["admin_action"] = {
                "kind": "subscription",
                "action": "balance",
                "user_id": int(parts[2]),
            }
            await query.edit_message_text(
                "أرسل بالصيغة:\nالمبلغ المدفوع-المبلغ المتبقي-العملة-ملاحظة اختيارية\nمثال: 25-25-USD-دفعة أولى",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("إلغاء", callback_data=f"adm_sub:detail:{parts[2]}")]]
                ),
            )
            return
    if data == "adm_start_link":
        bot_user = await context.bot.get_me()
        link = (
            f"https://t.me/{bot_user.username}?start={BOT_HOME_START_PAYLOAD}"
            if bot_user.username
            else "تعذر تحديد اسم مستخدم البوت."
        )
        await query.edit_message_text(
            "رابط بدء البوت وفتح الواجهة الرئيسية:\n"
            f"<code>{escape(link)}</code>\n\n"
            "قد يحتاج المستخدم الجديد إلى الضغط على Start أول مرة.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 لوحة الإدارة", callback_data="adm_main")]]
            ),
        )
        return
    if data == "adm_support_link":
        bot_user = await context.bot.get_me()
        link = (
            f"https://t.me/{bot_user.username}?start=support"
            if bot_user.username
            else "تعذر تحديد اسم مستخدم البوت."
        )
        await query.edit_message_text(
            f"رابط الدعم الثابت:\n<code>{escape(link)}</code>\n\nقد يحتاج المستخدم الجديد إلى الضغط على Start أول مرة.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 لوحة الإدارة", callback_data="adm_main")]]
            ),
        )
        return
    if data == "adm_monitoring:toggle":
        enabled = db_set_monitoring_enabled(not db_get_monitoring_enabled())
        text, keyboard = await _admin_section_view("tools", update.effective_user.id)
        await query.edit_message_text(
            text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN
        )
        await query.answer(f"وضع المراقبة {'مفعّل' if enabled else 'معطّل'}.")
        return
    if data.startswith(
        ("adm_monitored:", "adm_tickets:", "adm_ticket:", "adm_conversations:", "adm_conversation:")
    ):
        if data.startswith("adm_monitored:"):
            from handlers.monitoring import handle_monitored_callback

            await handle_monitored_callback(update, context, data)
            return
        await handle_support_admin_callback(update, context, data)
        return
    if data == "adm_payment_gateways":
        await query.edit_message_text(
            "اختر بوابة الدفع التي تريد إعدادها:",
            reply_markup=payment_gateways_keyboard(),
        )
        return
    if data.startswith("adm_vd:"):
        action = data.split(":", 1)[1]
        details = db_get_variable_payment_details()
        if action == "menu":
            bot_user = await context.bot.get_me()
            permanent_url = (
                f"https://t.me/{bot_user.username}?start=payment_details"
                if bot_user.username
                else "اسم المستخدم غير مضبوط للبوت"
            )
            await query.edit_message_text(
                "صفحة التفاصيل المتغيرة\n"
                "الرابط الدائم الذي ترسله للمستخدمين:\n"
                f"<code>{escape(permanent_url)}</code>\n\n"
                "أضف النص المنسق كما يظهر في Telegram، واضبط رابط الزر المتغير.",
                reply_markup=variable_details_keyboard(),
                parse_mode=ParseMode.HTML,
            )
            return
        if action == "text":
            current_text = str(details.get("text") or "")
            if current_text:
                try:
                    entities = [
                        MessageEntity.de_json(item, context.bot)
                        for item in details.get("entities", [])
                    ]
                except Exception:
                    logger.exception("Could not restore variable payment text entities")
                    entities = []
                display_text = current_text
            else:
                entities = []
                display_text = "لم تقم بإضافة نص بعد."
            await query.edit_message_text(
                display_text,
                entities=entities or None,
                reply_markup=variable_details_text_keyboard(bool(current_text)),
            )
            return
        if action in {"edit_text", "new_text"}:
            current_text = str(details.get("text") or "")
            field = "text" if action == "edit_text" or not current_text else "append_text"
            context.user_data["admin_action"] = {"type": "variable_details", "field": field}
            prompt = (
                "أرسل النص الجديد الآن. سيُضاف أسفل النص الحالي مع الحفاظ على تنسيق Telegram."
                if field == "append_text"
                else "أرسل النص الشَرحي الآن. سيُحفظ تنسيق الخط والروابط كما تظهر في Telegram."
            )
            await query.edit_message_text(
                prompt,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("🔙 رجوع", callback_data="adm_vd:text")]]
                ),
            )
            return
        if action == "delete_text":
            db_set_variable_payment_details("", [])
            await query.edit_message_text(
                "تم حذف النص الشَرحي الحالي.\n\nلم تقم بإضافة نص بعد.",
                reply_markup=variable_details_text_keyboard(False),
            )
            return
        if action == "url":
            url = str(details.get("url") or "")
            text = "الرابط الحالي:\n" + (escape(url) if url else "لم يتم ضبط رابط بعد.")
            await query.edit_message_text(
                text,
                reply_markup=InlineKeyboardMarkup(
                    [
                        [InlineKeyboardButton("تغيير الرابط", callback_data="adm_vd:change_url")],
                        [InlineKeyboardButton("🔙 رجوع", callback_data="adm_vd:menu")],
                    ]
                ),
                parse_mode=ParseMode.HTML,
            )
            return
        if action == "change_url":
            context.user_data["admin_action"] = {"type": "variable_details", "field": "url"}
            await query.edit_message_text(
                "أرسل رابط HTTPS الجديد. سيظهر للمستخدم كزر أسفل تفاصيل الصفحة.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("🔙 رجوع", callback_data="adm_vd:url")]]
                ),
            )
            return
        if action == "buttons":
            buttons = details.get("buttons") or []
            summary = "\n".join(
                f"{i + 1}. {escape(str(item.get('label') or ''))} — "
                f"{ {'primary': 'أزرق', 'success': 'أخضر', 'danger': 'أحمر'}.get(item.get('style'), 'أزرق') }"
                for i, item in enumerate(buttons[:3])
                if isinstance(item, dict)
            ) or "لا توجد أزرار مخصصة بعد."
            await query.edit_message_text(
                "إدارة أزرار صفحة التفاصيل\n"
                "يمكن إضافة حتى 3 أزرار؛ لكل زر اسم ورابط ولون. الألوان المتاحة: أزرق، أخضر، أحمر.\n"
                "عند وجود أزرار مخصصة، تظهر بدل زر الرابط القديم للمستخدمين؛ وإذا حذفتها كلها يعود الرابط القديم.\n\n"
                + summary,
                reply_markup=variable_details_buttons_keyboard(details),
                parse_mode=ParseMode.HTML,
            )
            return
        if action in {"button_add", "button_change"} or action.startswith("button_change:"):
            if action == "button_add":
                if len(details.get("buttons") or []) >= 3:
                    await query.answer("الحد الأعلى ثلاثة أزرار.", show_alert=True)
                    return
                mode, index = "add", None
            else:
                try:
                    index = int(action.split(":", 1)[1])
                except (ValueError, IndexError):
                    index = -1
                if index < 0 or index >= len(details.get("buttons") or []):
                    await query.answer("هذا الزر لم يعد موجودًا. أعد فتح إدارة الأزرار.", show_alert=True)
                    return
                mode = "edit"
            context.user_data["admin_action"] = {
                "type": "variable_details",
                "field": "button",
                "mode": mode,
                "index": index,
            }
            await query.edit_message_text(
                "أرسل اسم الزر في السطر الأول ورابط HTTPS في السطر الثاني.\n"
                "مثال:\nالدفع عبر الموقع\nhttps://example.com/pay\n\n"
                "يمكن تغيير اللون بعد الحفظ من إعداد الزر.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("🔙 رجوع", callback_data="adm_vd:buttons")]]
                ),
            )
            return
        if action.startswith("button_edit:"):
            try:
                index = int(action.split(":", 1)[1])
                button = details["buttons"][index]
            except (ValueError, IndexError, KeyError, TypeError):
                await query.answer("هذا الزر لم يعد موجودًا. أعد فتح إدارة الأزرار.", show_alert=True)
                return
            style = button.get("style", "primary")
            style_name = {"primary": "أزرق", "success": "أخضر", "danger": "أحمر"}.get(style, "أزرق")
            await query.edit_message_text(
                f"<b>{escape(str(button.get('label') or ''))}</b>\n"
                f"الرابط: <code>{escape(str(button.get('url') or ''))}</code>\nاللون الحالي: {style_name}",
                reply_markup=variable_details_button_editor_keyboard(index, style),
                parse_mode=ParseMode.HTML,
            )
            return
        if action.startswith("button_style:"):
            try:
                _, raw_index, style = action.split(":", 2)
                index = int(raw_index)
                if style not in {"primary", "success", "danger"}:
                    raise ValueError
                buttons = list(details.get("buttons") or [])
                buttons[index]["style"] = style
                db_set_variable_payment_buttons(buttons, details.get("button_layout", "horizontal"))
            except (ValueError, IndexError, KeyError, TypeError):
                await query.answer("تعذر تحديث اللون؛ أعد فتح إعداد الزر.", show_alert=True)
                return
            style_name = {"primary": "الأزرق", "success": "الأخضر", "danger": "الأحمر"}[style]
            await query.answer(f"تم اختيار اللون {style_name}.")
            await query.edit_message_text(
                f"تم تحديث لون الزر إلى {style_name}.",
                reply_markup=variable_details_button_editor_keyboard(index, style),
            )
            return
        if action.startswith("button_delete:"):
            try:
                index = int(action.split(":", 1)[1])
                buttons = list(details.get("buttons") or [])
                del buttons[index]
                db_set_variable_payment_buttons(buttons, details.get("button_layout", "horizontal"))
            except (ValueError, IndexError, TypeError):
                await query.answer("هذا الزر لم يعد موجودًا.", show_alert=True)
                return
            details = db_get_variable_payment_details()
            await query.edit_message_text(
                "تم حذف الزر.\n\nإدارة أزرار صفحة التفاصيل",
                reply_markup=variable_details_buttons_keyboard(details),
            )
            return
        if action in {"layout_horizontal", "layout_vertical"}:
            layout = "horizontal" if action == "layout_horizontal" else "vertical"
            db_set_variable_payment_buttons(details.get("buttons") or [], layout)
            details = db_get_variable_payment_details()
            await query.edit_message_text(
                "تم تحديث ترتيب الأزرار.",
                reply_markup=variable_details_buttons_keyboard(details),
            )
            return
        await query.edit_message_text("الخيار غير معروف.", reply_markup=variable_details_keyboard())
        return
    if data.startswith("adm_pghs:"):
        try:
            _, gateway, status, raw_page = data.split(":", 3)
            page = int(raw_page)
        except (ValueError, TypeError):
            await query.answer("بيانات البحث غير صالحة.", show_alert=True)
            return
        if gateway not in GATEWAY_NAMES or status not in PAYMENT_HISTORY_STATUSES:
            await query.answer("بوابة أو حالة غير صالحة.", show_alert=True)
            return
        context.user_data["admin_action"] = {
            "type": "payment_link_history_search",
            "gateway": gateway,
            "status": status,
            "page": page,
            "chat_id": query.message.chat_id,
            "message_id": query.message.message_id,
        }
        await query.answer()
        await query.edit_message_text(
            "أرسل رقم الرابط أو ID المستخدم للبحث في السجل.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "🔙 رجوع للسجل", callback_data=f"adm_pgh:{gateway}:{status}:{page}"
                        )
                    ]
                ]
            ),
        )
        return
    if data.startswith("adm_pghc:"):
        try:
            _, gateway, status = data.split(":", 2)
        except ValueError:
            await query.answer("بيانات الفلتر غير صالحة.", show_alert=True)
            return
        if gateway not in GATEWAY_NAMES or status not in PAYMENT_HISTORY_STATUSES:
            await query.answer("بوابة أو حالة غير صالحة.", show_alert=True)
            return
        context.user_data.setdefault("payment_link_history_search", {}).pop(gateway, None)
        await query.answer("تم مسح البحث.")
        await render_payment_link_history_message(
            context.bot,
            query.message.chat_id,
            query.message.message_id,
            gateway,
            status,
            0,
            "",
        )
        return
    if data.startswith("adm_pgd:"):
        try:
            _, gateway, raw_seq, status, raw_page = data.split(":", 4)
            link_seq, page = int(raw_seq), int(raw_page)
        except (ValueError, TypeError):
            await query.answer("بيانات الرابط غير صالحة.", show_alert=True)
            return
        if gateway not in GATEWAY_NAMES or status not in PAYMENT_HISTORY_STATUSES:
            await query.answer("بوابة أو حالة غير صالحة.", show_alert=True)
            return
        record = db_get_payment_link_history_by_sequence(gateway, link_seq)
        if not record:
            await query.answer("لم أجد هذا الرابط في السجل.", show_alert=True)
            return
        events = db_get_payment_link_events(gateway, link_seq)
        event_labels = {
            "created": "إنشاء الرابط",
            "migrated": "ترحيل سجل سابق",
            "opened": "فتح الرابط",
            "submitted": "إرسال رقم العملية",
            "expired": "انتهاء الصلاحية",
            "approved": "قبول الدفع",
            "rejected": "رفض الدفع",
        }
        event_lines = [
            f"• {escape(event_labels.get(item['event'], item['event']))} — "
            f"{escape(_format_damascus_time(item['created_at']))}"
            for item in events
        ]
        detail_text = (
            f"<b>تفاصيل الرابط #{link_seq} — {escape(GATEWAY_NAMES[gateway])}</b>\n\n"
            f"{_history_card(record, gateway)}\n\n"
            "<b>سجل الأحداث</b>\n"
            + ("\n".join(event_lines) if event_lines else "لا توجد أحداث مسجلة.")
        )
        await query.answer()
        await query.edit_message_text(
            detail_text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "🔙 رجوع لسجل الروابط",
                            callback_data=f"adm_pgh:{gateway}:{status}:{page}",
                        )
                    ]
                ]
            ),
        )
        return
    if data.startswith("adm_pgh:"):
        try:
            _, gateway, status, raw_page = data.split(":", 3)
            page = int(raw_page)
        except (ValueError, TypeError):
            await query.answer("بيانات سجل الروابط غير صالحة.", show_alert=True)
            return
        if gateway not in GATEWAY_NAMES or status not in PAYMENT_HISTORY_STATUSES:
            await query.answer("بوابة أو حالة غير صالحة.", show_alert=True)
            return
        context.user_data.pop("admin_action", None)
        search = context.user_data.get("payment_link_history_search", {}).get(gateway, "")
        await query.answer()
        await render_payment_link_history_message(
            context.bot,
            query.message.chat_id,
            query.message.message_id,
            gateway,
            status,
            page,
            search,
        )
        return
    if data.startswith("adm_pg_link:"):
        try:
            _, gateway, raw_seq, raw_page = data.split(":", 3)
            link_seq, page = int(raw_seq), int(raw_page)
        except (ValueError, TypeError):
            await query.answer("بيانات الرابط غير صالحة.", show_alert=True)
            return
        if gateway not in GATEWAY_NAMES:
            await query.answer("بوابة الدفع غير معروفة.", show_alert=True)
            return
        db_refresh_expired_temporary_payment_links(gateway)
        record = db_get_payment_link_history_by_sequence(gateway, link_seq)
        if not record:
            await query.answer("لم أجد الرابط في السجل.", show_alert=True)
            return
        live_link = next(
            (
                item
                for item in db_get_active_temporary_payment_links(gateway)
                if int(item["link_seq"]) == link_seq
            ),
            None,
        )
        state = _history_status_label(record["status"])
        user_id = record.get("claimed_user_id")
        text = (
            f"<b>بطاقة الرابط #{link_seq} — {escape(GATEWAY_NAMES[gateway])}</b>\n\n"
            f"الحالة: <b>{escape(state)}</b>\n"
            f"ID المستخدم: <code>{user_id if user_id else 'لم يفتح الرابط'}</code>\n"
            f"رقم طلب الدفع: <code>{record.get('payment_id') or 'لا يوجد بعد'}</code>\n"
            f"وقت الإنشاء: {escape(_format_damascus_time(record['created_at']))}\n"
            f"المدة: {int(record['duration_minutes'])} دقيقة\n"
            f"الانتهاء: {escape(_format_damascus_time(record['expires_at']))}\n"
            f"{escape(_history_price_line(gateway, record))}\n"
            f"آخر تحديث: {escape(_format_damascus_time(record['last_updated_at']))}\n\n"
            + ("الرابط ما زال ساريًا." if live_link else "هذا الرابط لم يعد فعالًا.")
        )
        cached_url = context.user_data.get("generated_payment_links", {}).get(
            f"{gateway}:{link_seq}"
        )
        if cached_url and live_link:
            text += "\n\n" + gateway_share_text(gateway, cached_url)
        await query.answer("تم تحديث بيانات الرابط.")
        await query.edit_message_text(
            text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "🔄 تحديث البطاقة",
                            callback_data=f"adm_pg_link:{gateway}:{link_seq}:{page}",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            "🔙 رجوع إلى الروابط الفعالة",
                            callback_data=f"adm_pg:{gateway}:active:{page}",
                        )
                    ],
                ]
            ),
        )
        return
    if data.startswith("adm_pg_copy:"):
        try:
            _, gateway, raw_seq = data.split(":", 2)
            sequence = int(raw_seq)
        except (ValueError, TypeError):
            await query.answer("بيانات الرابط غير صالحة.", show_alert=True)
            return
        if gateway not in GATEWAY_NAMES:
            await query.answer("بوابة الدفع غير معروفة.", show_alert=True)
            return
        link_key = f"{gateway}:{sequence}"
        url = context.user_data.get("generated_payment_links", {}).get(link_key)
        if not url:
            await query.answer("تعذر استرجاع الرابط. أنشئ رابطًا جديدًا.", show_alert=True)
            return
        await query.answer("أرسلت لك الرسالة المنسقة الجاهزة للمشاركة.")
        await query.message.reply_text(
            gateway_copy_text(gateway, url),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        return
    if data.startswith("adm_pg_send:"):
        _, gateway, raw_seq = data.split(":", 2)
        seq = int(raw_seq)
        link_key = f"{gateway}:{seq}"
        url = context.user_data.get("generated_payment_links", {}).get(link_key)
        if not url:
            await query.edit_message_text(
                "تعذر استرجاع الرابط من جلسة البوت. أنشئ رابطًا جديدًا ثم أرسله.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("🔙 رجوع", callback_data=f"adm_pg:{gateway}")]]
                ),
            )
            return
        context.user_data["admin_action"] = {
            "type": "payment_gateway",
            "field": "send_recipient",
            "gateway": gateway,
            "url": url,
            "chat_id": query.message.chat_id,
            "message_id": query.message.message_id,
        }
        await query.edit_message_text(
            "أرسل ID المستخدم أو @username. يجب أن يكون المستخدم قد بدأ البوت من قبل، ويجب أن يكون @username مسجلًا في قاعدة مستخدمي البوت.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 رجوع", callback_data=f"adm_pg:{gateway}")]]
            ),
        )
        return
    if data.startswith("adm_pg:"):
        context.user_data.pop("admin_action", None)
        parts = data.split(":")
        gateway = parts[1] if len(parts) > 1 else ""
        if gateway not in GATEWAY_NAMES:
            await query.edit_message_text(
                "بوابة الدفع غير معروفة.",
                reply_markup=payment_gateways_keyboard(),
            )
            return
        if len(parts) == 2:
            settings = db_get_payment_gateway_settings(gateway)
            await query.edit_message_text(
                payment_gateway_settings_text(gateway, settings),
                reply_markup=payment_gateway_settings_keyboard(gateway, settings),
            )
            return
        action = parts[2]
        if action == "prices":
            context.user_data["admin_action"] = {
                "type": "payment_gateway",
                "gateway": gateway,
                "field": "prices",
                "chat_id": query.message.chat_id,
                "message_id": query.message.message_id,
            }
            prompt = (
                "أرسل السعرين بهذا الترتيب، كل سعر في سطر:\nالسعر بالليرة السورية (يمكن كتابة الفاصلة مثل 100,000)\nالسعر بالدولار"
                if gateway == "sham"
                else "أرسل السعر بالدولار فقط."
                if gateway == "visa"
                else "أرسل السعر بالليرة السورية فقط."
            )
            await query.edit_message_text(
                prompt,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("🔙 رجوع", callback_data=f"adm_pg:{gateway}")]]
                ),
            )
            return
        if action in {"active", "refresh"}:
            try:
                page = max(0, int(parts[3])) if len(parts) > 3 else 0
            except ValueError:
                page = 0
            refreshed_count = db_refresh_expired_temporary_payment_links(gateway)
            await query.answer(f"تم تحديث التتبع؛ {refreshed_count} رابط انتهت صلاحيته.")
            links = db_get_active_temporary_payment_links(gateway)
            page_size = 5
            total_pages = max(1, (len(links) + page_size - 1) // page_size)
            page = min(page, total_pages - 1)
            selected = links[page * page_size : (page + 1) * page_size]
            if not selected:
                text = (
                    f"الروابط الفعالة حاليًا — {GATEWAY_NAMES[gateway]}\nلا توجد روابط سارية الآن."
                )
            else:
                cards = []
                for item in selected:
                    state = {
                        "active": "لم يفتحها أحد",
                        "claimed": "فتحها المستخدم",
                        "submitted": "تم إرسال رقم العملية",
                    }.get(item["status"], item["status"])
                    user_id = item.get("claimed_user_id")
                    cards.append(
                        f"<b>رابط #{item['link_seq']}</b>\n"
                        f"الحالة: {escape(state)}\n"
                        f"ID المستخدم: <code>{user_id if user_id else 'لم يفتحها أحد'}</code>\n"
                        f"رقم طلب الدفع: <code>{item.get('payment_id') or 'لا يوجد بعد'}</code>\n"
                        f"أُنشئ: {escape(_format_damascus_time(item['created_at']))}\n"
                        f"مدة الصلاحية: {int(item['duration_minutes'])} دقيقة\n"
                        f"الانتهاء: {escape(_format_damascus_time(item['expires_at']))}"
                    )
                text = (
                    f"<b>الروابط الفعالة — {escape(GATEWAY_NAMES[gateway])}</b>\n"
                    f"الصفحة {page + 1} من {total_pages}\n\n" + "\n\n────────────\n\n".join(cards)
                )
            text += f"\n\nتم تحديث التتبع؛ روابط انتهت منذ آخر تحديث: {refreshed_count}."
            await query.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=active_links_keyboard(gateway, page, total_pages, selected),
            )
            return
        if action in {"code", "duration", "visa_info"}:
            if action == "visa_info" and gateway != "visa":
                await query.edit_message_text(
                    "هذا الإعداد مخصص لبوابة الفيزا.",
                    reply_markup=payment_gateways_keyboard(),
                )
                return
            if action == "code" and gateway not in {"sham", "syriatel"}:
                await query.edit_message_text(
                    "هذا الإعداد مخصص لشام كاش وسيريتل كاش.",
                    reply_markup=payment_gateways_keyboard(),
                )
                return
            prompts = {
                "code": "أرسل كود التحويل الذي سيظهر للمستخدم. سيُحفظ لاستخدامه في الروابط الجديدة.",
                "duration": "أرسل مدة صلاحية الرابط بالدقائق، من 1 إلى 1440. القيمة الافتراضية 10 دقائق.",
                "visa_info": (
                    "أرسل سطرين فقط:\n"
                    "السطر الأول: الكلمة التي ستظهر للمستخدم بخط عريض.\n"
                    "السطر الثاني: رابط صفحة الدفع الآمنة ويجب أن يبدأ بـ https://\n\n"
                    "يجب تحديث المعلومات قبل إنشاء كل رابط فيزا. لا ترسل أرقام بطاقات أو رموز CVV إلى البوت."
                ),
            }
            context.user_data["admin_action"] = {
                "type": "payment_gateway",
                "gateway": gateway,
                "field": action,
                "chat_id": query.message.chat_id,
                "message_id": query.message.message_id,
            }
            context.user_data.pop("replying_to_user", None)
            await query.edit_message_text(
                prompts[action],
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("🔙 رجوع", callback_data=f"adm_pg:{gateway}")]]
                ),
            )
            return
        if action == "generate":
            card_text, keyboard, _is_error = await create_gateway_link_card(
                context,
                gateway,
            )
            await query.edit_message_text(
                card_text,
                reply_markup=keyboard,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            return
        await query.edit_message_text(
            "الخيار غير معروف.",
            reply_markup=payment_gateways_keyboard(),
        )
        return
    if data.startswith("adm_cbr:"):
        try:
            _, report_id, raw_page = data.split(":", 2)
            page = int(raw_page)
        except ValueError:
            await query.message.reply_text("زر الصفحة غير صالح.")
            return

        pages = db_get_channel_ban_report(
            report_id,
            update.effective_user.id,
        )
        if not pages:
            await query.message.reply_text(
                "انتهت صلاحية بيانات هذا التقرير. أعد تنفيذ الحظر لعرض تقرير جديد."
            )
            return

        page = max(0, min(page, len(pages) - 1))

        await query.edit_message_text(
            pages[page],
            reply_markup=channel_ban_report_keyboard(
                report_id,
                page,
                len(pages),
            ),
        )
        return
    if data == "adm_cbr_back":
        await edit_admin_panel_message(query, update.effective_user.id)
        return
    if data == "adm_broadcast":
        for key in ("admin_action", "broadcast_flow", "broadcast_temp_minutes"):
            context.user_data.pop(key, None)
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "📣 رسالة جماعية",
                        callback_data="adm_broadcast_normal",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "⏱ رسالة جماعية مؤقتة",
                        callback_data="adm_broadcast_temporary",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "🔙 رجوع إلى الإذاعة",
                        callback_data="adm_section:broadcast",
                    ),
                ],
            ]
        )
        await query.edit_message_text(
            "اختر نوع الرسالة الجماعية:",
            reply_markup=keyboard,
        )
        return
    if data == "adm_broadcast_normal":
        context.user_data["admin_action"] = "broadcast_normal"
        context.user_data["broadcast_flow"] = {
            "kind": "normal",
            "chat_id": query.message.chat_id,
            "message_id": query.message.message_id,
            "minutes": 0,
        }
        await query.edit_message_text(
            "أرسل الآن نص الرسالة الجماعية.\nستصل الرسالة للمستخدمين غير المحظورين من البوت.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "🔙 رجوع لاختيار نوع الرسالة",
                            callback_data="adm_broadcast",
                        )
                    ]
                ]
            ),
        )
        return
    if data == "adm_broadcast_temporary":
        context.user_data["broadcast_flow"] = {
            "kind": "temporary",
            "step": "duration",
            "chat_id": query.message.chat_id,
            "message_id": query.message.message_id,
            "minutes": 0,
        }
        context.user_data["admin_action"] = "broadcast_temp_duration"
        await query.edit_message_text(
            "أرسل مدة بقاء الرسالة بالدقائق.\nالمدة المسموحة من 1 إلى 2879 دقيقة.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "❌ إلغاء والعودة إلى اختيار النوع",
                            callback_data="adm_broadcast",
                        )
                    ]
                ]
            ),
        )
        return
    if data.startswith("adm_bot_unban:"):
        try:
            _, user_id_raw, page_raw = data.split(":", 2)
            banned_user_id = int(user_id_raw)
            page = max(0, int(page_raw))
        except (TypeError, ValueError):
            await query.answer("بيانات فك الحظر غير صالحة.", show_alert=True)
            return
        db_set_banned(banned_user_id, False)
        await query.answer("تم رفع الحظر.")
        data = f"adm_bot_bans_page:{page}"

    if data == "adm_bot_bans" or data.startswith("adm_bot_bans_page:"):
        page = 0
        if data.startswith("adm_bot_bans_page:"):
            try:
                page = max(0, int(data.split(":", 1)[1]))
            except ValueError:
                await query.edit_message_text("رقم الصفحة غير صالح.")
                return
        page_size = 20
        total = db_count_bot_bans()
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, total_pages - 1)

        banned_users = db_get_bot_bans(
            limit=page_size,
            offset=page * page_size,
        )

        if not banned_users:
            text = "لا يوجد مستخدمون محظورون من البوت."
        else:
            cards = []

            for item in banned_users:
                name = (
                    " ".join(
                        part
                        for part in (
                            item["first_name"],
                            item["last_name"],
                        )
                        if part
                    )
                    or "اسم غير مسجل"
                )

                username = f"@{item['username']}" if item["username"] else "بدون يوزرنيم"

                # علامة LRM تجعل بداية كل بطاقة واتجاهها العام من اليسار.
                # وعلامتا LRI/PDI تعزلان اليوزرنيم والـID عن اتجاه العربية.
                cards.append(
                    "\u200e"
                    f"Name: {escape(name)}\n"
                    f"Username: \u2066{escape(username)}\u2069\n"
                    f"ID: <code>{item['user_id']}</code>"
                )

            text = (
                f"📋 المحظورون من البوت: {total}\n"
                f"الصفحة {page + 1} من {total_pages}\n\n" + "\n\n".join(cards)
            )

        await query.edit_message_text(
            text,
            reply_markup=bot_bans_page_keyboard(page, total_pages, banned_users),
            parse_mode=ParseMode.HTML,
        )
        return

    if data == "adm_channels":
        context.user_data.pop("admin_action", None)
        data = "adm_channels_page:0"

    if data.startswith("adm_channels_page:"):
        try:
            page = max(0, int(data.split(":", 1)[1]))
        except ValueError:
            await query.answer("رقم الصفحة غير صالح.", show_alert=True)
            return
        channels = db_get_linked_channels()
        total_pages = max(1, (len(channels) + 9) // 10)
        page = min(page, total_pages - 1)
        if not channels:
            text = "لا توجد قنوات مسجلة بعد.\nاضغط «ربط قناة قديمة» وأرسل @username أو chat ID."
        else:
            text = (
                f"القنوات المرتبطة ({len(channels)} قناة) — الصفحة {page + 1} من {total_pages}.\n"
                "اضغط اسم القناة لتفعيلها أو إيقافها للحظر الجماعي؛ زر 🗑 لإزالة تسجيلها."
            )
        await query.edit_message_text(
            text,
            reply_markup=linked_channels_keyboard(channels, page),
        )
        return

    if data.startswith("adm_ch_toggle:"):
        try:
            parts = data.split(":", 2)
            chat_id = int(parts[1])
            page = max(0, int(parts[2])) if len(parts) == 3 else 0
        except ValueError:
            await query.edit_message_text("معرّف القناة غير صالح.")
            return

        db_toggle_linked_channel(chat_id)
        channels = db_get_linked_channels()
        total_pages = max(1, (len(channels) + 9) // 10)
        page = min(page, total_pages - 1)
        await query.answer("تم تحديث التحديد.")
        await query.edit_message_text(
            f"القنوات المرتبطة ({len(channels)} قناة) — الصفحة {page + 1} من {total_pages}.\n"
            "القنوات المفعّلة تدخل في الحظر الجماعي.",
            reply_markup=linked_channels_keyboard(channels, page),
        )
        return

    if data.startswith("adm_ch_delete:"):
        try:
            parts = data.split(":", 2)
            chat_id = int(parts[1])
            page = max(0, int(parts[2])) if len(parts) == 3 else 0
        except ValueError:
            await query.answer("معرّف القناة غير صالح.", show_alert=True)
            return
        channel = next((item for item in db_get_linked_channels() if int(item["chat_id"]) == chat_id), None)
        if not channel:
            await query.answer("القناة غير موجودة في القائمة.", show_alert=True)
            return
        title = escape(str(channel.get("title") or chat_id))
        await query.edit_message_text(
            f"⚠️ هل تريد إزالة القناة <b>{title}</b> من قائمة القنوات المرتبطة؟\n"
            "سيزيل هذا تسجيلها من هذه القائمة فقط، ولن يغيّر عضويتها أو صلاحيات البوت في Telegram.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🗑 نعم، أزلها", callback_data=f"adm_ch_delete_confirm:{chat_id}:{page}")],
                [InlineKeyboardButton("إلغاء", callback_data=f"adm_channels_page:{page}")],
            ]),
            parse_mode=ParseMode.HTML,
        )
        return
    if data.startswith("adm_ch_delete_confirm:"):
        try:
            parts = data.split(":", 2)
            chat_id = int(parts[1])
            page = max(0, int(parts[2])) if len(parts) == 3 else 0
        except ValueError:
            await query.answer("معرّف القناة غير صالح.", show_alert=True)
            return
        deleted = db_delete_linked_channel(chat_id)
        channels = db_get_linked_channels()
        total_pages = max(1, (len(channels) + 9) // 10)
        page = min(page, total_pages - 1)
        await query.answer("تمت إزالة القناة من القائمة." if deleted else "القناة لم تعد موجودة.", show_alert=True)
        await query.edit_message_text(
            f"القنوات المرتبطة ({len(channels)} قناة) — الصفحة {page + 1} من {total_pages}.\n"
            "اختر قناة لتبديل حالتها أو أزل تسجيلها.",
            reply_markup=linked_channels_keyboard(channels, page),
        )
        return

    if data == "adm_ch_add":
        context.user_data["admin_action"] = "link_channel"
        await query.edit_message_text(
            "أرسل الآن @username للقناة العامة أو chat ID مثل -1001234567890.\n"
            "يجب أن يكون البوت أدمنًا فيها.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "🔙 رجوع",
                            callback_data="adm_channels",
                        )
                    ]
                ]
            ),
        )
        return

    if data == "adm_ban_channels":
        context.user_data["admin_action"] = "channel_ban"
        await query.edit_message_text(
            "أرسل ID أو @username مسجلًا في قاعدة بيانات البوت، أو أعد توجيه رسالة تظهر هوية مرسلها.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "❌ إلغاء والعودة للوحة الأدمن",
                            callback_data="adm_main",
                        )
                    ]
                ]
            ),
        )
        return

    if data.startswith("adm_ban_confirm:"):
        try:
            target_id = int(data.split(":", 1)[1])
        except ValueError:
            await query.edit_message_text("معرّف المستخدم غير صالح.")
            return
        await execute_channel_toggle(update, context, target_id)
        return
    if data.startswith("adm_cbs:"):
        context.user_data["admin_action"] = "channel_ban"
        await query.message.reply_text(
            "أرسل ID أو @username مسجلًا في قاعدة بيانات البوت، أو أعد توجيه رسالة تظهر هوية مرسلها.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ إلغاء والعودة للوحة الأدمن", callback_data="adm_main")]]
            ),
        )
        return
    if data.startswith("adm_cbt:"):
        report_id = data.split(":", 1)[1]
        saved = db_get_channel_ban_report(report_id, update.effective_user.id)
        if not saved:
            await query.message.reply_text("تعذر العثور على التقرير المحفوظ.")
            return
        import re

        match = re.search(r"ID المستخدم:\s*(\d+)", "\n".join(saved))
        if not match:
            await query.message.reply_text("بيانات التقرير المحفوظ غير صالحة.")
            return
        await execute_channel_toggle(update, context, int(match.group(1)), report_id)
        return
    if data == "adm_main":
        await edit_admin_panel_message(query, update.effective_user.id)
        return

    elif data == "adm_stats":
        await edit_admin_panel_message(query, update.effective_user.id)
        return

    elif data == "adm_backup":
        await query.answer("⏳ جارٍ إعداد النسخة الاحتياطية...")
        backup_sent = await backup_database(context)

        if backup_sent:
            result_text = "✅ تم إرسال النسخة الاحتياطية لقناة الأرشيف."
        else:
            result_text = (
                "❌ تعذّر إرسال النسخة الاحتياطية. تحقق من وجود قاعدة البيانات وصلاحية قناة الأرشيف."
            )

        if query.message:
            await query.message.reply_text(result_text)

    elif data == "adm_pending":
        context.user_data.pop("payment_partial_acceptance", None)
        if context.user_data.get("admin_action") == "payment_partial_amounts":
            context.user_data.pop("admin_action", None)
        context.user_data["payment_status"] = "pending"
        context.user_data["payment_search"] = ""
        text, keyboard, _ = payments_view()
        await query.answer()
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)

    elif data.startswith("adm_pay_page:"):
        try:
            page = max(0, int(data.split(":", 1)[1]))
        except ValueError:
            await query.answer("رقم الصفحة غير صالح.", show_alert=True)
            return
        status = str(context.user_data.get("payment_status", "pending"))
        search = str(context.user_data.get("payment_search", ""))
        text, keyboard, _ = payments_view(page, status, search)
        await query.answer()
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)

    elif data.startswith("adm_pay_filter:"):
        status = data.split(":", 1)[1]
        if status not in {"pending", "approved", "rejected", "all"}:
            await query.answer("حالة الفلترة غير صالحة.", show_alert=True)
            return
        context.user_data["payment_status"] = status
        text, keyboard, _ = payments_view(0, status, context.user_data.get("payment_search", ""))
        await query.answer()
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)

    elif data == "adm_pay_search":
        context.user_data["admin_action"] = "payment_search"
        await query.answer()
        await query.edit_message_text(
            "أرسل كلمة البحث أو رقم الطلب أو ID المستخدم أو اليوزرنيم أو كود الدفع.\n"
            "للإلغاء اضغط رجوع إلى لوحة الإدارة.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 رجوع", callback_data="adm_pending")]]
            ),
        )

    elif data == "adm_pay_clear":
        context.user_data["payment_search"] = ""
        status = str(context.user_data.get("payment_status", "pending"))
        text, keyboard, _ = payments_view(0, status, "")
        await query.answer("تم مسح كلمة البحث.")
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)

    elif data.startswith("adm_pay_no_default:"):
        try:
            _, raw_payment_id, raw_user_id, source = data.split(":")
            payment_id = int(raw_payment_id)
            user_id = int(raw_user_id)
            page = 0 if source == "notice" else int(source)
        except (ValueError, TypeError):
            await query.answer("بيانات الطلب غير صالحة.", show_alert=True)
            return
        changed = db_decide_payment(
            payment_id,
            user_id,
            approved=False,
            reject_reason="لم يتم تحديد سبب إضافي.",
            actor_id=update.effective_user.id,
        )
        context.user_data.pop("admin_action", None)
        if changed:
            await safe_send(
                context.bot,
                user_id,
                text=f"❌ تم رفض طلب الدفع رقم #{payment_id}.\n\n"
                "السبب: لم يتم تحديد سبب إضافي.\n\n"
                "إذا كنت ترى أن هناك خطأ، يرجى مراجعة بيانات الدفع والتواصل مع الدعم.",
            )
            await query.answer("تم رفض الطلب وإبلاغ المستخدم.")
        else:
            await query.answer("هذا الطلب لم يعد معلقاً؛ ربما عولج سابقاً.", show_alert=True)
        if source == "notice":
            await query.edit_message_text(
                f"{'✅ رُفض' if changed else '⚠️ لم يعد معلقاً'} طلب الدفع #{payment_id}."
            )
            return
        status = str(context.user_data.get("payment_status", "pending"))
        search = str(context.user_data.get("payment_search", ""))
        text, keyboard, _ = payments_view(page, status, search)
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)

    elif data.startswith("adm_pay_accept_"):
        try:
            kind, raw_payment_id, raw_user_id, source = data.split(":", 3)
            payment_id = int(raw_payment_id)
            user_id = int(raw_user_id)
            page = 0 if source == "notice" else int(source)
        except (ValueError, TypeError):
            await query.answer("بيانات القبول غير صالحة.", show_alert=True)
            return
        acceptance_type = kind.removeprefix("adm_pay_accept_")
        if acceptance_type not in {"full", "temporary", "partial"}:
            await query.answer("نوع القبول غير صالح.", show_alert=True)
            return
        if db_get_payment_status(payment_id, user_id) != "pending":
            await query.answer("هذا الطلب لم يعد معلقاً، ربما عولج سابقاً.", show_alert=True)
            return
        if acceptance_type == "partial":
            context.user_data["payment_partial_acceptance"] = {
                "payment_id": payment_id,
                "user_id": user_id,
                "page": page,
                "source": source,
            }
            context.user_data["admin_action"] = "payment_partial_amounts"
            await query.answer()
            await query.edit_message_text(
                f"أدخل بيانات القبول الجزئي لطلب الدفع #{payment_id} بالصيغة:\n"
                "المبلغ المدفوع-المبلغ المتبقي-العملة-ملاحظة اختيارية\n\n"
                "مثال: 10-5-USD-دفعة أولى",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("❌ إلغاء", callback_data="adm_pending")]]
                ),
            )
            return
        changed = db_decide_payment(
            payment_id,
            user_id,
            approved=True,
            actor_id=update.effective_user.id,
            acceptance_type=acceptance_type,
        )
        if not changed:
            await query.answer("هذا الطلب لم يعد معلقاً، ربما عولج سابقاً.", show_alert=True)
            if source == "notice":
                await query.edit_message_text("⚠️ هذا الطلب لم يعد معلقًا، ربما عولج سابقًا.")
            return
        labels = {
            "full": (
                "✅ تمت الموافقة الكاملة وتفعيل الاشتراك الدائم.",
                "✅ تمت الموافقة الكاملة على اشتراكك وتفعيله.",
            ),
            "temporary": (
                "✅ تمت الموافقة وتفعيل الاشتراك لمدة شهر.",
                "✅ تمت الموافقة على اشتراكك وتفعيله لمدة شهر.",
            ),
            "partial": (
                "⏳ تم قبول الدفعة جزئيًا ووضع الاشتراك قيد المعالجة.",
                "⏳ تم قبول دفعتك جزئيًا، واشتراكك الآن قيد المعالجة حتى إكمال الدفع.",
            ),
        }
        admin_text, user_text = labels[acceptance_type]
        await safe_send(context.bot, user_id, text=user_text, parse_mode=ParseMode.HTML)
        if acceptance_type in {"full", "temporary"}:
            try:
                await send_phone_confirmation(context.bot, user_id)
            except TelegramError:
                logger.warning("Could not request phone for approved payment user %s", user_id, exc_info=True)
        await query.answer(admin_text)
        if source == "notice":
            await query.edit_message_text(admin_text)
            return
        status = str(context.user_data.get("payment_status", "pending"))
        search = str(context.user_data.get("payment_search", ""))
        text, keyboard, _ = payments_view(page, status, search)
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)

    elif data.startswith("adm_pay_ok:") or data.startswith("adm_pay_no:"):
        try:
            action, raw_payment_id, raw_user_id, source = data.split(":")
            payment_id = int(raw_payment_id)
            user_id = int(raw_user_id)

            is_direct_notice = source == "notice"
            page = 0 if is_direct_notice else int(source)

        except (ValueError, TypeError):
            logger.warning("Malformed payment decision callback: %s", data)
            await query.answer("بيانات الطلب غير صالحة.", show_alert=True)
            return

        approved = data.startswith("adm_pay_ok:")
        if not approved:
            context.user_data["payment_rejection"] = {
                "payment_id": payment_id,
                "user_id": user_id,
                "page": page,
                "source": source,
                "source_chat_id": query.message.chat_id if query.message else None,
                "source_message_id": query.message.message_id if query.message else None,
            }
            context.user_data["admin_action"] = "payment_rejection_reason"
            await query.answer()
            await query.edit_message_text(
                f"اكتب سبب رفض طلب الدفع #{payment_id}، أو استخدم السبب الافتراضي.",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "رفض دون سبب إضافي",
                                callback_data=f"adm_pay_no_default:{payment_id}:{user_id}:{source}",
                            )
                        ],
                        [InlineKeyboardButton("❌ إلغاء", callback_data="adm_pending")],
                    ]
                ),
            )
            return
        if db_get_payment_status(payment_id, user_id) != "pending":
            await query.answer("هذا الطلب لم يعد معلقاً، ربما عولج سابقاً.", show_alert=True)
            if is_direct_notice:
                await query.edit_message_text("⚠️ هذا الطلب لم يعد معلقًا، ربما عولج سابقًا.")
            return
        await query.answer()
        await query.edit_message_text(
            f"اختر نوع قبول طلب الدفع #{payment_id} للمستخدم {user_id}:",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "✅ قبول كامل — دائم",
                            callback_data=f"adm_pay_accept_full:{payment_id}:{user_id}:{source}",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            "🗓 قبول مؤقت — شهر",
                            callback_data=f"adm_pay_accept_temporary:{payment_id}:{user_id}:{source}",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            "⏳ قبول جزئي — قيد المعالجة",
                            callback_data=f"adm_pay_accept_partial:{payment_id}:{user_id}:{source}",
                        )
                    ],
                    [InlineKeyboardButton("❌ إلغاء", callback_data="adm_pending")],
                ]
            ),
        )
        return
    elif data == "adm_ban_menu":
        context.user_data["admin_action"] = "ban"
        await query.edit_message_text(
            "🚫 *حظر مستخدم*\n\nأرسل ID أو @username مسجلًا في قاعدة بيانات البوت، أو أعد توجيه رسالة تظهر هوية مرسلها.",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙إلغاء وعودة❌", callback_data="adm_main")]]
            ),
        )
