"""Owner-only channel publishing with a simple, raw-content workflow."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import asyncio
import datetime
from html import escape
from typing import Any

from telegram import (
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    MessageEntity,
    Update,
)
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import (
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from config import OWNER_ID
from interface_guide import (
    interface_context_for_publisher_state,
    reset_current_interface,
    set_current_interface,
)
from database import (
    db_get_managed_post,
    db_get_publisher_channels,
    db_get_publisher_template,
    db_get_publisher_template_settings,
    db_get_publisher_templates,
    db_get_post_reaction_counts,
    db_get_post_reaction_log,
    db_get_post_attendance_log,
    db_get_post_attendance_count,
    db_record_post_attendance,
    db_upsert_user,
    db_set_post_reaction,
    db_set_publisher_uniform_template,
    db_delete_publisher_channel,
    db_set_publisher_template,
    db_toggle_publisher_channel,
    db_toggle_publisher_template,
    db_toggle_publisher_uniform_template,
    db_upsert_managed_post,
    db_upsert_publisher_channel,
)

logger = logging.getLogger(__name__)

MENU, WAIT_CHANNEL, CHOOSE_CHANNEL, OPTIONS, WAIT_TEXT, WAIT_MEDIA, WAIT_BUTTON = range(7)
REACTION_MENU = 7
TEMPLATE_MENU, TEMPLATE_EDITOR, TEMPLATE_REACTIONS, TEMPLATE_WAIT_LINK = range(8, 12)
EDIT_POST_WAIT_LINK, EDIT_POST_MENU, EDIT_POST_REACTIONS, EDIT_POST_WAIT_BUTTON = range(12, 16)
WAIT_COPY_BUTTON = 16
TEMPLATE_WAIT_COPY = 17
WAIT_FANS_LINK = 18
WAIT_ATTENDANCE_LINK = 19
TEMPLATE_WAIT_FOOTER = 20

CANCEL = "pub:cancel"
REACTIONS = {
    "heart": "❤️",
    "fire": "🔥",
    "hundred": "💯",
}
REACTION_CHOICES = REACTIONS.copy()


def _is_owner(update: Update) -> bool:
    user = update.effective_user
    return bool(user and OWNER_ID and user.id == OWNER_ID)


def _cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔙 إلغاء", callback_data="pub:back")]])


def _template_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔙 رجوع للقالب", callback_data="pub:template_editor")]]
    )


def _edit_post_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔙 صفحة إنشاء منشور", callback_data="pub:create_post_page")]]
    )


def _menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("➕ إضافة قناة نشر", callback_data="pub:add_channel"),
                InlineKeyboardButton("📡 قنوات النشر", callback_data="pub:channels"),
            ],
            [InlineKeyboardButton("🔙 رجوع", callback_data="pub:settings_back")],
        ]
    )


def _post_publish_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📝 اختيار قناة لمنشور جديد", callback_data="pub:after_new")],
            [InlineKeyboardButton("🧩 قوالب النشر لكل قناة", callback_data="pub:templates")],
            [InlineKeyboardButton("🔙 العودة إلى لوحة التحكم", callback_data="pub:after_admin")],
        ]
    )


def _create_post_page_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📡 اختيار قناة", callback_data="pub:show_channels")],
            [InlineKeyboardButton("🧩 قوالب النشر لكل قناة", callback_data="pub:templates")],
            [InlineKeyboardButton("💖 سجل المعجبين", callback_data="pub:fans:0")],
            [InlineKeyboardButton("🔎 معجبو منشور عبر الرابط", callback_data="pub:fans_post")],
            [InlineKeyboardButton("📋 سجل التفقد", callback_data="pub:attendance:0")],
            [InlineKeyboardButton("🔎 تفقد منشور عبر الرابط", callback_data="pub:attendance_post")],
            [InlineKeyboardButton("✏️ تعديل منشور", callback_data="pub:edit_post")],
            [InlineKeyboardButton("🔙 لوحة التحكم", callback_data="pub:admin_back")],
        ]
    )


def _eligible_channels() -> list[Any]:
    return [
        channel
        for channel in db_get_publisher_channels()
        if channel["enabled"] and channel["can_post"]
    ]


def _channels_keyboard(channels: list[Any], select: bool = False) -> InlineKeyboardMarkup:
    rows = []
    for channel in channels:
        title = str(channel["title"] or channel["chat_id"])
        if select:
            label = f"اختيار · {title[:42]}"
            data = f"pub:channel:{channel['chat_id']}"
        else:
            status = "مفعّلة" if channel["enabled"] else "متوقفة"
            label = f"{'تعطيل' if channel['enabled'] else 'تفعيل'} · {status} · {title[:30]}"
            data = f"pub:toggle:{channel['chat_id']}"
        if select:
            rows.append([InlineKeyboardButton(label, callback_data=data)])
        else:
            rows.append([
                InlineKeyboardButton(label, callback_data=data),
                InlineKeyboardButton("🗑 حذف", callback_data=f"pub:delete_channel:{channel['chat_id']}"),
            ])
    rows.append(
        [
            InlineKeyboardButton(
                "🔙 صفحة إنشاء منشور" if select else "🔙 إدارة قنوات النشر",
                callback_data="pub:create_post_page" if select else "pub:menu_back",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def _draft(context: ContextTypes.DEFAULT_TYPE) -> dict[str, Any]:
    return context.user_data.setdefault(
        "publisher_draft",
        {
            "chat_id": None,
            "text": "",
            "text_entities": [],
            "media": [],
            "blur": False,
            "disable_preview": False,
            "buttons": [],
            "copy_button": None,
            "reaction_keys": [],
            "attendance_enabled": False,
        },
    )


def _template_buttons(
    value: Any, legacy_text: str = "", legacy_url: str = ""
) -> list[list[dict[str, str]]]:
    if isinstance(value, str):
        try:
            value = json.loads(value or "[]")
        except (TypeError, json.JSONDecodeError):
            value = []
    if isinstance(value, list) and value and isinstance(value[0], dict):
        value = [value]
    if not isinstance(value, list):
        value = []
    result = []
    for raw_row in value[:8]:
        if not isinstance(raw_row, list):
            continue
        row = []
        for item in raw_row[:8]:
            if not isinstance(item, dict):
                continue
            label = str(item.get("text") or item.get("label") or "").strip()
            url = str(item.get("url") or "").strip()
            if not label or len(label) > 64 or not url:
                continue
            style = str(item.get("style") or "primary")
            row.append(
                {"text": label, "url": url, "style": style if style in {"primary", "success", "danger"} else "primary"}
            )
        if row:
            result.append(row)
    if not result and legacy_text and legacy_url:
        result = [[{"text": str(legacy_text), "url": str(legacy_url), "style": "primary"}]]
    return result


def _template_from_row(context: ContextTypes.DEFAULT_TYPE, row: Any) -> dict[str, Any]:
    try:
        reaction_keys = json.loads(row["reaction_keys_json"] or "[]")
    except (TypeError, json.JSONDecodeError):
        reaction_keys = []
    if not isinstance(reaction_keys, list):
        reaction_keys = []
    template = {
        "scope": "channel",
        "chat_id": int(row["chat_id"]),
        "enabled": bool(row["template_enabled"]),
        "reaction_keys": [key for key in reaction_keys if key in REACTIONS][:2],
        "buttons": _template_buttons(
            row["buttons_json"] if "buttons_json" in row.keys() else "[]",
            str(row["link_text"] or ""),
            str(row["link_url"] or ""),
        ),
        "copy_label": str(row["copy_label"] or ""),
        "copy_text": str(row["copy_text"] or ""),
        "footer_text": str(row["footer_text"] or "") if "footer_text" in row.keys() else "",
        "footer_entities": _template_entities(
            row["footer_entities_json"] if "footer_entities_json" in row.keys() else "[]"
        ),
    }
    context.user_data["publisher_template_draft"] = template
    return template


def _template_from_settings(context: ContextTypes.DEFAULT_TYPE) -> dict[str, Any]:
    settings = db_get_publisher_template_settings()
    stored = settings.get("template") or {}
    reaction_keys = stored.get("reaction_keys", [])
    if not isinstance(reaction_keys, list):
        reaction_keys = []
    template = {
        "scope": "uniform",
        "chat_id": None,
        "enabled": bool(settings.get("uniform_enabled")),
        "reaction_keys": [key for key in reaction_keys if key in REACTIONS][:2],
        "buttons": _template_buttons(stored.get("buttons", [])),
        "copy_label": str(stored.get("copy_label") or ""),
        "copy_text": str(stored.get("copy_text") or ""),
        "footer_text": str(stored.get("footer_text") or ""),
        "footer_entities": _template_entities(stored.get("footer_entities", [])),
    }
    context.user_data["publisher_template_draft"] = template
    return template


def _template(context: ContextTypes.DEFAULT_TYPE) -> dict[str, Any]:
    return context.user_data.setdefault(
        "publisher_template_draft",
        {
            "scope": "channel",
            "chat_id": None,
            "enabled": False,
            "reaction_keys": [],
            "buttons": [],
            "copy_label": "",
            "copy_text": "",
            "footer_text": "",
            "footer_entities": [],
        },
    )


def _template_channels_keyboard() -> InlineKeyboardMarkup:
    settings = db_get_publisher_template_settings()
    rows = [
        [
            InlineKeyboardButton(
                "✅ القالب الموحد: مفعّل" if settings["uniform_enabled"] else "▫️ القالب الموحد: متوقف",
                callback_data="pub:uniform_toggle",
            )
        ],
        [InlineKeyboardButton("⚙️ تعديل القالب الموحد", callback_data="pub:uniform_edit")],
    ]
    for channel in db_get_publisher_templates():
        title = str(channel["title"] or channel["chat_id"])
        status = "مفعّل" if channel["template_enabled"] else "متوقف"
        rows.append(
            [
                InlineKeyboardButton(
                    f"{title[:38]} · القالب {status}",
                    callback_data=f"pub:template:{channel['chat_id']}",
                )
            ]
        )
    rows.append([InlineKeyboardButton("🔙 صفحة إنشاء منشور", callback_data="pub:create_post_page")])
    return InlineKeyboardMarkup(rows)


def _template_editor_keyboard(template: dict[str, Any]) -> InlineKeyboardMarkup:
    reactions = "، ".join(REACTIONS[key] for key in template["reaction_keys"]) or "غير محددين"
    link_count = sum(len(row) for row in template["buttons"])
    copy_label = template["copy_label"] or "غير مضاف"
    footer_label = "مضاف" if template.get("footer_text") else "غير مضاف"
    toggle = (
        ("⏸ إيقاف القالب الموحد" if template["enabled"] else "▶️ تشغيل القالب الموحد")
        if template.get("scope") == "uniform"
        else ("⏸ إيقاف القالب" if template["enabled"] else "▶️ تشغيل القالب")
    )
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"التفاعلات: {reactions}", callback_data="pub:template_reactions"
                )
            ],
            [
                InlineKeyboardButton(
                    f"أزرار الروابط: {link_count}", callback_data="pub:template_link"
                )
            ],
            [
                InlineKeyboardButton(
                    f"زر النص القابل للنسخ: {copy_label[:28]}",
                    callback_data="pub:template_copy",
                )
            ],
            *(
                [[InlineKeyboardButton("🗑 حذف زر النص القابل للنسخ", callback_data="pub:template_copy_delete")]]
                if template.get("copy_label") and template.get("copy_text")
                else []
            ),
            [InlineKeyboardButton(f"النص اللاحق: {footer_label}", callback_data="pub:template_footer")],
            [InlineKeyboardButton(toggle, callback_data="pub:template_toggle")],
            [InlineKeyboardButton("🔙 قوالب القنوات", callback_data="pub:templates")],
        ]
    )


def _template_has_content(template: dict[str, Any]) -> bool:
    return bool(
        any(template.get("buttons") or [])
        or template.get("copy_label") and template.get("copy_text")
        or template.get("footer_text")
        or template.get("reaction_keys")
    )


def _template_reaction_keyboard(template: dict[str, Any]) -> InlineKeyboardMarkup:
    rows = []
    choices = list(REACTION_CHOICES.items())
    for start in range(0, len(choices), 4):
        rows.append(
            [
                InlineKeyboardButton(
                    ("✅ " if key in template["reaction_keys"] else "▫️ ") + emoji,
                    callback_data=f"pub:template_reaction:{key}",
                )
                for key, emoji in choices[start : start + 4]
            ]
        )
    rows.append([InlineKeyboardButton("🔙 رجوع للقالب", callback_data="pub:template_editor")])
    return InlineKeyboardMarkup(rows)


def _template_links_keyboard(template: dict[str, Any]) -> InlineKeyboardMarkup:
    count = sum(len(row) for row in template.get("buttons", []))
    rows = [[InlineKeyboardButton("✏️ إضافة أو استبدال أزرار الروابط", callback_data="pub:template_link_input")]]
    if count:
        rows.append([InlineKeyboardButton("🎨 اختيار لون كل زر", callback_data="pub:template_link_colors")])
        rows.append([InlineKeyboardButton("🗑 حذف جميع أزرار الروابط", callback_data="pub:template_link_delete")])
    rows.append([InlineKeyboardButton("🔙 رجوع للقالب", callback_data="pub:template_editor")])
    return InlineKeyboardMarkup(rows)


def _template_link_color_list_keyboard(template: dict[str, Any]) -> InlineKeyboardMarkup:
    rows = []
    for index, button in enumerate(button for row in template.get("buttons", []) for button in row):
        color = {"primary": "أزرق", "success": "أخضر", "danger": "أحمر"}.get(
            button.get("style"), "أزرق"
        )
        rows.append(
            [
                InlineKeyboardButton(
                    f"{button['text'][:42]} · {color}",
                    callback_data=f"pub:template_link_color:{index}",
                )
            ]
        )
    rows.append([InlineKeyboardButton("🔙 رجوع لأزرار الروابط", callback_data="pub:template_link")])
    return InlineKeyboardMarkup(rows)


def _template_link_style_keyboard(index: int, style: str) -> InlineKeyboardMarkup:
    labels = {"primary": "أزرق", "success": "أخضر", "danger": "أحمر"}
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    ("✅ " if style == key else "") + label,
                    callback_data=f"pub:template_link_style:{index}:{key}",
                )
                for key, label in labels.items()
            ],
            [InlineKeyboardButton("🔙 رجوع لقائمة الأزرار", callback_data="pub:template_link_colors")],
        ]
    )


def _parse_post_link(raw: str) -> tuple[int | str, int]:
    value = raw.strip().split()[0] if raw.strip() else ""
    match = re.match(
        r"^https?://(?:t\.me|telegram\.me)/(?:c/(\d+)/|([A-Za-z0-9_]+)/)(\d+)(?:\?.*)?$",
        value,
        re.I,
    )
    if not match:
        raise ValueError("أرسل رابط منشور صحيحًا من القناة مثل: https://t.me/channel/123")
    private_id, username, message_id = match.groups()
    chat_ref: int | str = int(f"-100{private_id}") if private_id else "@" + username
    return chat_ref, int(message_id)


def _edit_post(context: ContextTypes.DEFAULT_TYPE) -> dict[str, Any]:
    return context.user_data.setdefault(
        "publisher_edit_post",
        {"chat_id": None, "message_id": None, "buttons": [], "reaction_keys": []},
    )


def _edit_post_keyboard(post: dict[str, Any]) -> InlineKeyboardMarkup:
    link_count = sum(len(row) for row in post["buttons"])
    reaction_count = len(post["reaction_keys"])
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"✏️ تعديل زر الرابط ({link_count})", callback_data="pub:edit_link")],
            [InlineKeyboardButton("🗑 حذف زر الرابط", callback_data="pub:delete_link")],
            [InlineKeyboardButton("🗑 حذف زر النص القابل للنسخ", callback_data="pub:delete_copy_button_existing")],
            [InlineKeyboardButton(f"✏️ تعديل التفاعلات ({reaction_count})", callback_data="pub:edit_reactions")],
            [InlineKeyboardButton("🗑 حذف أزرار التفاعلات", callback_data="pub:delete_reactions")],
            [InlineKeyboardButton("🔙 صفحة إنشاء منشور", callback_data="pub:create_post_page")],
        ]
    )


def _edit_reactions_keyboard(post: dict[str, Any]) -> InlineKeyboardMarkup:
    rows = []
    choices = list(REACTION_CHOICES.items())
    for start in range(0, len(choices), 4):
        rows.append(
            [
                InlineKeyboardButton(
                    ("✅ " if key in post["reaction_keys"] else "▫️ ") + emoji,
                    callback_data=f"pub:edit_reaction:{key}",
                )
                for key, emoji in choices[start : start + 4]
            ]
        )
    rows.append([InlineKeyboardButton("🔙 رجوع للمنشور", callback_data="pub:edit_menu")])
    return InlineKeyboardMarkup(rows)


def _persist_template(template: dict[str, Any]) -> None:
    buttons = template.get("buttons") or []
    first_button = next((button for row in buttons for button in row), {})
    if template.get("scope") == "uniform":
        db_set_publisher_uniform_template(
            {
                "reaction_keys": template["reaction_keys"][:2],
                "buttons": buttons,
                "copy_text": template["copy_text"],
                "copy_label": template["copy_label"],
                "footer_text": template.get("footer_text", ""),
                "footer_entities": template.get("footer_entities", []),
            }
        )
        return
    db_set_publisher_template(
        int(template["chat_id"]),
        bool(template["enabled"]),
        json.dumps(template["reaction_keys"][:2], ensure_ascii=False),
        str(first_button.get("text") or ""),
        str(first_button.get("url") or ""),
        template["copy_text"],
        template["copy_label"],
        json.dumps(buttons, ensure_ascii=False),
        template.get("footer_text", ""),
        json.dumps(template.get("footer_entities", []), ensure_ascii=False),
    )


def _options_keyboard(draft: dict[str, Any]) -> InlineKeyboardMarkup:
    text_state = "✅ النص مضاف" if draft["text"] else "➕ إضافة نص"
    media_count = len(draft["media"])
    media_state = f"✅ المحتوى ({media_count})" if media_count else "➕ إضافة محتوى"
    blur = "✅ تشويش المحتوى" if draft["blur"] else "▫️ تشويش المحتوى"
    preview = "✅ إلغاء معاينة الروابط" if draft["disable_preview"] else "▫️ معاينة الروابط"
    reactions = "✅ أزرار التفاعلات" if draft["reaction_keys"] else "➕ أزرار التفاعلات"
    link = "✅ زر رابط مضاف" if draft["buttons"] else "➕ إضافة زر رابط"
    copy_button = draft.get("copy_button")
    copy_state = (
        f"✅ زر قابل للنسخ: {copy_button['label'][:24]}"
        if copy_button
        else "➕ إضافة زر نص قابل للنسخ"
    )
    attendance = "✅ زر إثبات الحضور" if draft.get("attendance_enabled") else "➕ إضافة زر إثبات الحضور"
    rows = [
            [InlineKeyboardButton(text_state, callback_data="pub:add_text")],
            [InlineKeyboardButton(media_state, callback_data="pub:add_media")],
            [
                InlineKeyboardButton(blur, callback_data="pub:toggle_blur"),
                InlineKeyboardButton(preview, callback_data="pub:toggle_preview"),
            ],
            [
                InlineKeyboardButton(reactions, callback_data="pub:reaction_menu"),
                InlineKeyboardButton(link, callback_data="pub:add_button"),
            ],
            [InlineKeyboardButton(copy_state, callback_data="pub:add_copy_button")],
            [InlineKeyboardButton(attendance, callback_data="pub:toggle_attendance")],
            [InlineKeyboardButton("👁 معاينة الملخص", callback_data="pub:preview")],
            [InlineKeyboardButton("🚀 نشر المنشور", callback_data="pub:publish")],
            [InlineKeyboardButton("🔙 اختيار قناة أخرى", callback_data="pub:choose_channel")],
        ]
    if copy_button:
        rows.insert(
            5,
            [InlineKeyboardButton("🗑 حذف زر النص القابل للنسخ", callback_data="pub:delete_copy_button")],
        )
    return InlineKeyboardMarkup(rows)


def _reaction_keyboard(draft: dict[str, Any]) -> InlineKeyboardMarkup:
    keys = draft["reaction_keys"]
    rows = []
    choices = list(REACTION_CHOICES.items())
    for start in range(0, len(choices), 4):
        rows.append(
            [
                InlineKeyboardButton(
                    ("✅ " if key in keys else "▫️ ") + emoji,
                    callback_data=f"pub:reaction:{key}",
                )
                for key, emoji in choices[start : start + 4]
            ]
        )
    rows.append(
        [
            InlineKeyboardButton("تحديد الكل", callback_data="pub:reaction_all"),
            InlineKeyboardButton("مسح", callback_data="pub:reaction_clear"),
        ]
    )
    rows.append([InlineKeyboardButton("🔙 رجوع للخيارات", callback_data="pub:options")])
    return InlineKeyboardMarkup(rows)


def _serialized_entities(entities: list[MessageEntity] | None) -> list[dict[str, Any]]:
    return [entity.to_dict() for entity in (entities or [])]


def _template_entities(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except (TypeError, json.JSONDecodeError):
            return []
    if not isinstance(raw, list):
        return []
    return [dict(entity) for entity in raw if isinstance(entity, dict)]


def _restored_entities(raw: list[dict[str, Any]], bot: Any) -> list[MessageEntity] | None:
    return [entity for item in raw if (entity := MessageEntity.de_json(item, bot))] or None


def _append_formatted_text(
    base_text: str,
    base_entities: list[dict[str, Any]] | None,
    footer_text: str,
    footer_entities: list[dict[str, Any]] | None,
) -> tuple[str, list[dict[str, Any]]]:
    base_text = str(base_text or "")
    footer_text = str(footer_text or "")
    entities = _template_entities(base_entities or [])
    if not footer_text:
        return base_text, entities
    separator = "\n\n" if base_text else ""
    offset_shift = len((base_text + separator).encode("utf-16-le")) // 2
    for entity in _template_entities(footer_entities or []):
        shifted = dict(entity)
        try:
            shifted["offset"] = int(shifted["offset"]) + offset_shift
        except (KeyError, TypeError, ValueError):
            continue
        entities.append(shifted)
    return base_text + separator + footer_text, entities


def _fans_keyboard(
    offset: int,
    total: int,
    page_size: int = 10,
) -> InlineKeyboardMarkup:
    rows = []
    if offset > 0:
        rows.append([InlineKeyboardButton("⬅️ السابق", callback_data=f"pub:fans:{max(0, offset-page_size)}")])
    if offset + page_size < total:
        rows.append([InlineKeyboardButton("التالي ➡️", callback_data=f"pub:fans:{offset+page_size}")])
    rows.append([InlineKeyboardButton("🔙 صفحة إنشاء منشور", callback_data="pub:create_post_page")])
    return InlineKeyboardMarkup(rows)


def _post_fans_keyboard(
    chat_id: int,
    message_id: int,
    offset: int,
    total: int,
    page_size: int = 10,
) -> InlineKeyboardMarkup:
    rows = []
    if offset > 0:
        rows.append(
            [InlineKeyboardButton("⬅️ السابق", callback_data=f"pub:fanspost:{chat_id}:{message_id}:{max(0, offset-page_size)}")]
        )
    if offset + page_size < total:
        rows.append(
            [InlineKeyboardButton("التالي ➡️", callback_data=f"pub:fanspost:{chat_id}:{message_id}:{offset+page_size}")]
        )
    rows.append([InlineKeyboardButton("🔙 صفحة إنشاء منشور", callback_data="pub:create_post_page")])
    return InlineKeyboardMarkup(rows)


def _format_reaction_time(value: str) -> str:
    try:
        timestamp = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=datetime.timezone.utc)
        timezone = datetime.timezone(datetime.timedelta(hours=3))
        return timestamp.astimezone(timezone).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return "وقت غير معروف"


def _format_copyable_phone(value: str) -> str:
    """Render Syrian phone numbers as separately copyable international/local forms."""
    raw = str(value or "").strip()
    digits = "".join(char for char in raw if char.isdigit())
    if digits.startswith("00963"):
        digits = digits[2:]
    if digits.startswith("+963"):
        digits = digits[1:]
    if digits.startswith("963"):
        national = digits[3:]
        international = "+963" + national
        local = "0" + national
    elif digits.startswith("0"):
        national = digits[1:]
        international = "+963" + national
        local = "0" + national
    else:
        international = "+963" + digits
        local = "0" + digits
    return f"<code>{escape(international)}</code> | <code>{escape(local)}</code>"


def _render_post_fans(rows: list[Any], total: int, message_id: int) -> str:
    if not rows:
        return f"💖 معجبو المنشور {message_id}\n\nلا توجد تفاعلات مسجلة لهذا المنشور."
    cards = []
    for row in rows:
        name = escape(" ".join(part for part in (row["first_name"], row["last_name"]) if part).strip())
        username = f"@{escape(row['username'])}" if row["username"] else "غير متوفر"
        phone = f"\nرقم الهاتف: {_format_copyable_phone(row['phone'])}" if row["phone"] else ""
        title = escape(row["channel_title"] or str(row["chat_id"]))
        emoji = REACTIONS.get(row["reaction"], row["reaction"])
        cards.append(
            f"المستخدم: {emoji} {name or 'اسم غير متوفر'}\n"
            f"اليوزرنيم: {username}\n"
            f"الوقت: {_format_reaction_time(row['updated_at'])}\n"
            f"معرّف تلغرام: <code>{row['user_id']}</code>{phone}\n"
            f"القناة: {title}"
        )
    return f"💖 معجبو المنشور {message_id} — {total} تفاعل\n\n" + "\n\n".join(cards)


def _render_attendance(rows: list[Any], total: int, message_id: int | None = None) -> str:
    heading = "📋 سجل التفقد" + (f" للمنشور {message_id}" if message_id else "")
    if not rows:
        return heading + "\n\nلا توجد أسماء مسجلة لهذا المنشور حتى الآن."
    cards = []
    for row in rows:
        name = escape(" ".join(part for part in (row["first_name"], row["last_name"]) if part).strip())
        username = f"@{escape(row['username'])}" if row["username"] else "غير متوفر"
        phone = f"\nرقم الهاتف: {_format_copyable_phone(row['phone'])}" if row["phone"] else ""
        title = escape(row["channel_title"] or str(row["chat_id"]))
        cards.append(
            f"✅ {name or 'اسم غير متوفر'} — 🕒 {_format_reaction_time(row['checked_in_at'])}\n"
            f"اليوزرنيم: {username}\nمعرّف Telegram: <code>{row['user_id']}</code>{phone}\n"
            f"المنشور: {title} — {row['message_id']}"
        )
    return f"{heading} — {total} إثبات حضور\n\n" + "\n\n".join(cards)


def _attendance_keyboard(offset: int, total: int, chat_id: int | None = None, message_id: int | None = None) -> InlineKeyboardMarkup:
    prefix = "pub:attendance_postpage" if chat_id is not None else "pub:attendance"
    args = f":{chat_id}:{message_id}" if chat_id is not None else ""
    rows = []
    if offset > 0:
        rows.append([InlineKeyboardButton("⬅️ السابق", callback_data=f"{prefix}:{max(0, offset - 10)}{args}")])
    if offset + 10 < total:
        rows.append([InlineKeyboardButton("التالي ➡️", callback_data=f"{prefix}:{offset + 10}{args}")])
    rows.append([InlineKeyboardButton("🔙 صفحة إنشاء منشور", callback_data="pub:create_post_page")])
    return InlineKeyboardMarkup(rows)


def _parse_url_buttons(raw: str) -> list[list[dict[str, str]]]:
    if not raw.strip() or raw.strip().lower() in {"لا", "بدون", "حذف", "none", "remove"}:
        return []
    rows: list[list[dict[str, str]]] = []
    for line in raw.splitlines():
        row = []
        for item in line.split(";"):
            if " - " not in item:
                raise ValueError("اكتب الزر بهذه الصيغة: اسم الزر - https://example.com")
            label, url = (part.strip() for part in item.split(" - ", 1))
            if not label or len(label) > 64 or not re.match(r"^(https?://|tg://)", url, re.I):
                raise ValueError("الرابط يجب أن يبدأ بـ https:// أو http:// أو tg://")
            row.append({"text": label, "url": url})
        if row:
            if len(row) > 8:
                raise ValueError("الحد الأقصى 8 أزرار في الصف الواحد.")
            rows.append(row)
    if len(rows) > 8:
        raise ValueError("الحد الأقصى 8 صفوف للأزرار.")
    return rows


def _parse_copy_button(raw: str) -> dict[str, str] | None:
    value = raw.strip()
    if value.lower() in {"لا", "بدون", "حذف", "none", "remove"}:
        return None
    if " - " not in value:
        raise ValueError("اكتب الزر بهذه الصيغة: اسم الزر - النص أو الكود الذي سيُنسخ")
    label, text = (part.strip() for part in value.split(" - ", 1))
    if not label or not text:
        raise ValueError("يجب إدخال اسم الزر والنص الذي سيُنسخ.")
    if len(label) > 64:
        raise ValueError("اسم الزر يجب ألا يتجاوز 64 حرفًا.")
    if len(text) > 256:
        raise ValueError("النص القابل للنسخ يجب ألا يتجاوز 256 حرفًا.")
    return {"label": label, "text": text}


def _keyboard_from_data(
    rows: list[list[dict[str, str]]],
    reaction_counts: dict[str, int] | None = None,
    reaction_keys: list[str] | None = None,
    copy_button: dict[str, str] | None = None,
    attendance_enabled: bool = False,
    attendance_count: int = 0,
) -> InlineKeyboardMarkup | None:
    keyboard = []
    for row in rows:
        rendered_row = []
        for button in row:
            kwargs = {"url": button["url"]}
            if button.get("style") in {"primary", "success", "danger"}:
                kwargs["style"] = button["style"]
            rendered_row.append(InlineKeyboardButton(button["text"], **kwargs))
        keyboard.append(rendered_row)
    if copy_button and copy_button.get("label") and copy_button.get("text"):
        keyboard.append(
            [
                InlineKeyboardButton(
                    copy_button["label"],
                    copy_text=CopyTextButton(text=copy_button["text"]),
                )
            ]
        )
    if reaction_counts is not None and reaction_keys:
        keyboard.append(
            [
                InlineKeyboardButton(
                    f"{REACTIONS[key]} {reaction_counts.get(key, 0)}",
                    callback_data=f"pr:{key}",
                )
                for key in (reaction_keys or REACTIONS)
                if key in REACTIONS
            ]
        )
    if attendance_enabled:
        keyboard.append([InlineKeyboardButton(_attendance_button_label(attendance_count), callback_data="pa:checkin")])
    return InlineKeyboardMarkup(keyboard) if keyboard else None


def _attendance_button_label(count: int) -> str:
    return f"🙋‍♂️ اثـبـت حـضورك ✅ ({max(0, int(count))})"


def _markup_with_attendance_count(markup: InlineKeyboardMarkup | None, count: int) -> InlineKeyboardMarkup | None:
    if markup is None:
        return None
    rows = []
    changed = False
    label = _attendance_button_label(count)
    for row in markup.inline_keyboard:
        updated_row = []
        for button in row:
            if button.callback_data == "pa:checkin" and button.text != label:
                updated_row.append(InlineKeyboardButton(label, callback_data="pa:checkin"))
                changed = True
            else:
                updated_row.append(button)
        rows.append(updated_row)
    return InlineKeyboardMarkup(rows) if changed else None


_ATTENDANCE_COUNTER_UPDATE_DELAY = 1.2


def _attendance_counter_job_name(chat_id: int, message_id: int) -> str:
    return f"post-attendance-counter:{int(chat_id)}:{int(message_id)}"


def _schedule_attendance_counter_update(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    markup: InlineKeyboardMarkup,
    delay: float = _ATTENDANCE_COUNTER_UPDATE_DELAY,
    replace_pending: bool = False,
) -> bool:
    """Coalesce rapid check-ins into one delayed edit for each Telegram post."""
    job_queue = getattr(context, "job_queue", None)
    if job_queue is None:
        return False
    name = _attendance_counter_job_name(chat_id, message_id)
    data = {"chat_id": int(chat_id), "message_id": int(message_id), "markup": markup}
    pending = job_queue.get_jobs_by_name(name)
    if pending and not replace_pending:
        # Keep only one job, but use the freshest markup supplied by the callback.
        pending[0].data.update(data)
        for duplicate in pending[1:]:
            duplicate.schedule_removal()
        return True
    for old_job in pending:
        old_job.schedule_removal()
    job_queue.run_once(
        _flush_attendance_counter_update,
        when=max(0.1, float(delay)),
        data=data,
        name=name,
    )
    return True


async def _flush_attendance_counter_update(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Render the latest persisted attendance count, respecting Telegram flood limits."""
    job = getattr(context, "job", None)
    data = getattr(job, "data", None) or {}
    try:
        chat_id = int(data["chat_id"])
        message_id = int(data["message_id"])
        markup = data.get("markup")
        latest_count = db_get_post_attendance_count(chat_id, message_id)
        updated_markup = _markup_with_attendance_count(markup, latest_count)
        if updated_markup is None:
            return
        await context.bot.edit_message_reply_markup(
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=updated_markup,
        )
    except RetryAfter as exc:
        retry_after = exc.retry_after
        if hasattr(retry_after, "total_seconds"):
            retry_after = retry_after.total_seconds()
        retry_delay = max(0.1, float(retry_after)) + 0.25
        logger.info(
            "Telegram rate-limited attendance counter; rescheduling after %.2f seconds for chat_id=%s message_id=%s",
            retry_delay,
            data.get("chat_id"),
            data.get("message_id"),
        )
        _schedule_attendance_counter_update(
            context,
            int(data["chat_id"]),
            int(data["message_id"]),
            data["markup"],
            delay=retry_delay,
            replace_pending=True,
        )
    except BadRequest as exc:
        if "message is not modified" in str(exc).lower():
            logger.debug(
                "Attendance counter was already current for chat_id=%s message_id=%s",
                data.get("chat_id"),
                data.get("message_id"),
            )
        else:
            logger.warning(
                "Attendance was recorded but the public counter update was rejected for chat_id=%s message_id=%s",
                data.get("chat_id"),
                data.get("message_id"),
                exc_info=True,
            )
    except TelegramError:
        logger.warning(
            "Attendance was recorded but the public counter update failed for chat_id=%s message_id=%s",
            data.get("chat_id"),
            data.get("message_id"),
            exc_info=True,
        )
    except Exception:
        logger.exception("Unexpected failure while updating attendance counter")


async def _safe_edit(
    query,
    text: str,
    markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = None,
) -> None:
    try:
        kwargs = {"reply_markup": markup}
        if parse_mode:
            kwargs["parse_mode"] = parse_mode
        await query.edit_message_text(text, **kwargs)
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def _refresh_rights(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> tuple[bool, str]:
    chat = await context.bot.get_chat(chat_id)
    me = await context.bot.get_me()
    member = await context.bot.get_chat_member(chat_id, me.id)
    status = getattr(member, "status", "")
    can_post = status == "creator" or (
        status == "administrator" and bool(getattr(member, "can_post_messages", False))
    )
    return can_post, str(chat.title or chat_id)


async def start_publisher(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _is_owner(update):
        if update.callback_query:
            await update.callback_query.answer("هذه الميزة مخصصة لمالك البوت فقط.", show_alert=True)
        return ConversationHandler.END
    await update.callback_query.answer()
    await _safe_edit(update.callback_query, "إدارة قنوات النشر:", _menu_keyboard())
    return MENU


async def start_new_post(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _is_owner(update):
        await update.callback_query.answer("هذه الميزة مخصصة لمالك البوت فقط.", show_alert=True)
        return ConversationHandler.END
    context.user_data.pop("publisher_draft", None)
    channels = _eligible_channels()
    await update.callback_query.answer()
    if not channels:
        await _safe_edit(
            update.callback_query,
            "لا توجد قناة نشر مفعّلة. أضف قناة أولًا من إدارة قنوات النشر.",
            _create_post_page_keyboard(),
        )
        return MENU
    await _safe_edit(
        update.callback_query,
        "إنشاء منشور جديد — اختر الإجراء المطلوب:",
        _create_post_page_keyboard(),
    )
    return CHOOSE_CHANNEL


async def return_to_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _is_owner(update):
        await update.callback_query.answer("هذه الميزة مخصصة لمالك البوت فقط.", show_alert=True)
        return ConversationHandler.END
    from handlers.admin import edit_admin_panel_message

    await update.callback_query.answer()
    await edit_admin_panel_message(update.callback_query, update.effective_user.id)
    context.user_data.pop("publisher_draft", None)
    return ConversationHandler.END


async def _cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("publisher_draft", None)
    context.user_data.pop("publisher_edit_post", None)
    context.user_data.pop("publisher_template_draft", None)
    context.user_data.pop("publisher_media_message_id", None)
    context.user_data.pop("publisher_prompt_message_id", None)
    if update.callback_query:
        await update.callback_query.answer("تم الإلغاء.")
        await _safe_edit(update.callback_query, "تم إلغاء إنشاء المنشور.", _menu_keyboard())
    return MENU


async def _delete_input(message: Message | None) -> None:
    if message is None:
        return
    try:
        await message.delete()
    except TelegramError:
        logger.debug("Could not delete publisher input message", exc_info=True)


async def _show_prompt_result(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    markup: InlineKeyboardMarkup,
    parse_mode: str | None = None,
) -> None:
    prompt_id = context.user_data.pop("publisher_prompt_message_id", None)
    if prompt_id and update.effective_chat:
        try:
            kwargs = {"chat_id": update.effective_chat.id, "message_id": int(prompt_id), "text": text, "reply_markup": markup}
            if parse_mode:
                kwargs["parse_mode"] = parse_mode
            await context.bot.edit_message_text(
                **kwargs,
            )
            return
        except TelegramError:
            logger.debug("Could not update publisher prompt", exc_info=True)
    if update.effective_chat:
        kwargs = {
            "chat_id": update.effective_chat.id,
            "text": text,
            "reply_markup": markup,
        }
        if parse_mode:
            kwargs["parse_mode"] = parse_mode
        await context.bot.send_message(
            **kwargs,
        )


async def _save_edited_post(context: ContextTypes.DEFAULT_TYPE, post: dict[str, Any]) -> None:
    record = db_get_managed_post(int(post["chat_id"]), int(post["message_id"]))
    if record is None:
        raise ValueError("managed post not found")
    counts = db_get_post_reaction_counts(int(post["chat_id"]), int(post["message_id"]))
    markup = _keyboard_from_data(
        post["buttons"],
        counts,
        post["reaction_keys"],
        attendance_enabled=bool(record["attendance_enabled"]),
        attendance_count=db_get_post_attendance_count(int(post["chat_id"]), int(post["message_id"])),
    )
    await context.bot.edit_message_reply_markup(
        chat_id=int(post["chat_id"]),
        message_id=int(post["message_id"]),
        reply_markup=markup,
    )
    db_upsert_managed_post(
        int(post["chat_id"]),
        int(post["message_id"]),
        str(record["kind"]),
        str(record["text"] or ""),
        str(record["caption"] or ""),
        str(record["parse_mode"] or ""),
        str(record["media_file_id"] or ""),
        json.dumps(post["buttons"], ensure_ascii=False),
        bool(post["reaction_keys"]),
        json.dumps(post["reaction_keys"], ensure_ascii=False),
        bool(record["attendance_enabled"]),
    )


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    data = query.data or ""
    if not _is_owner(update):
        await query.answer("هذه الميزة مخصصة لمالك البوت فقط.", show_alert=True)
        return ConversationHandler.END
    if data == CANCEL:
        return await _cancel(update, context)
    if data == "pub:menu_back":
        await query.answer()
        await _safe_edit(query, "إدارة قنوات النشر:", _menu_keyboard())
        return MENU
    if data == "pub:settings_back":
        from handlers.admin import _admin_section_view

        text, markup = await _admin_section_view("settings", update.effective_user.id)
        await query.answer()
        await _safe_edit(query, text, markup)
        return ConversationHandler.END
    if data == "pub:admin_back":
        from handlers.admin import edit_admin_panel_message

        await query.answer()
        await edit_admin_panel_message(query, update.effective_user.id)
        context.user_data.pop("publisher_draft", None)
        return ConversationHandler.END
    if data == "pub:back":
        draft = context.user_data.get("publisher_draft")
        if draft and draft.get("chat_id"):
            await query.answer()
            await _safe_edit(query, "خيارات المنشور:", _options_keyboard(draft))
            return OPTIONS
        await query.answer()
        await _safe_edit(query, "إدارة قنوات النشر:", _menu_keyboard())
        return MENU
    if data == "pub:choose_channel":
        channels = _eligible_channels()
        await query.answer()
        await _safe_edit(query, "منشور جديد — اختر القناة المستهدفة:", _channels_keyboard(channels, True))
        return CHOOSE_CHANNEL
    if data == "pub:show_channels":
        channels = _eligible_channels()
        await query.answer()
        if not channels:
            await _safe_edit(
                query,
                "لا توجد قناة نشر مفعّلة. أضف قناة أولًا من إدارة قنوات النشر.",
                _create_post_page_keyboard(),
            )
            return MENU
        await _safe_edit(query, "اختر قناة النشر:", _channels_keyboard(channels, True))
        return CHOOSE_CHANNEL
    if data == "pub:new":
        return await start_new_post(update, context)
    if data == "pub:add_channel":
        await query.answer()
        await _safe_edit(
            query,
            "أرسل معرّف القناة أو @username. يجب أن يكون البوت مشرفًا بصلاحية النشر.",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 رجوع", callback_data="pub:menu_back")]]),
        )
        return WAIT_CHANNEL
    if data == "pub:channels":
        await query.answer()
        await _safe_edit(query, "قنوات النشر المسجلة:", _channels_keyboard(db_get_publisher_channels()))
        return MENU
    if data.startswith("pub:delete_channel:"):
        try:
            chat_id = int(data.rsplit(":", 1)[1])
        except ValueError:
            await query.answer("معرّف القناة غير صالح.", show_alert=True)
            return MENU
        channel = next((item for item in db_get_publisher_channels() if int(item["chat_id"]) == chat_id), None)
        if channel is None:
            await query.answer("القناة غير موجودة.", show_alert=True)
            return MENU
        title = str(channel["title"] or chat_id)
        await query.answer()
        await _safe_edit(
            query,
            f"هل تريد حذف قناة النشر <b>{escape(title)}</b>؟\nسيُحذف قالبها، لكن المنشورات السابقة المحفوظة لن تُحذف.",
            InlineKeyboardMarkup([
                [InlineKeyboardButton("🗑 نعم، احذف القناة", callback_data=f"pub:delete_confirm:{chat_id}")],
                [InlineKeyboardButton("إلغاء", callback_data="pub:channels")],
            ]),
            parse_mode=ParseMode.HTML,
        )
        return MENU
    if data.startswith("pub:delete_confirm:"):
        try:
            chat_id = int(data.rsplit(":", 1)[1])
        except ValueError:
            await query.answer("معرّف القناة غير صالح.", show_alert=True)
            return MENU
        if not db_delete_publisher_channel(chat_id):
            await query.answer("القناة غير موجودة أو حُذفت مسبقًا.", show_alert=True)
            return MENU
        await query.answer("تم حذف قناة النشر وقالبها.")
        await _safe_edit(query, "✅ تم حذف القناة. قنوات النشر المسجلة:", _channels_keyboard(db_get_publisher_channels()))
        return MENU
    if data == "pub:templates":
        await query.answer()
        await _safe_edit(
            query,
            "إدارة قوالب النشر\n"
            "عند تشغيل القالب الموحد يُطبّق على قنوات النشر المفعّلة بدل قوالبها الفردية. "
            "عند إيقافه تعود القوالب الخاصة بكل قناة كما كانت محفوظة.",
            _template_channels_keyboard(),
        )
        return TEMPLATE_MENU
    if data == "pub:uniform_toggle":
        settings = db_get_publisher_template_settings()
        if not settings["uniform_enabled"]:
            template = _template_from_settings(context)
            if not _template_has_content(template):
                await query.answer(
                    "أضف زر رابط أو زر نسخ أو تفاعلًا أو نصًا لاحقًا إلى القالب الموحد قبل تشغيله.",
                    show_alert=True,
                )
                return TEMPLATE_MENU
        enabled = db_toggle_publisher_uniform_template()
        await query.answer("تم تفعيل القالب الموحد." if enabled else "تم إيقافه؛ عادت قوالب القنوات.")
        await _safe_edit(
            query,
            "إدارة قوالب النشر\n"
            "عند تشغيل القالب الموحد يُطبّق على قنوات النشر المفعّلة بدل قوالبها الفردية. "
            "عند إيقافه تعود القوالب الخاصة بكل قناة كما كانت محفوظة.",
            _template_channels_keyboard(),
        )
        return TEMPLATE_MENU
    if data == "pub:uniform_edit":
        template = _template_from_settings(context)
        await query.answer()
        await _safe_edit(query, "إعداد القالب الموحد لكل قنوات النشر:", _template_editor_keyboard(template))
        return TEMPLATE_EDITOR
    if data.startswith("pub:attendance:"):
        try:
            offset = max(0, int(data.rsplit(":", 1)[1]))
        except ValueError:
            offset = 0
        rows, total = db_get_post_attendance_log(limit=10, offset=offset)
        await query.answer()
        await _safe_edit(query, _render_attendance(rows, total), _attendance_keyboard(offset, total), parse_mode=ParseMode.HTML)
        return CHOOSE_CHANNEL
    if data == "pub:attendance_post":
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(
            query,
            "أرسل رابط منشور القناة لعرض سجل التفقد، مثل:\nhttps://t.me/channel/123",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 رجوع", callback_data="pub:create_post_page")]]),
        )
        return WAIT_ATTENDANCE_LINK
    if data.startswith("pub:attendance_postpage:"):
        try:
            _, _, raw_offset, raw_chat_id, raw_message_id = data.split(":", 4)
            offset, chat_id, message_id = max(0, int(raw_offset)), int(raw_chat_id), int(raw_message_id)
            record = db_get_managed_post(chat_id, message_id)
            if record is None or not record["attendance_enabled"]:
                raise ValueError("attendance unavailable")
            rows, total = db_get_post_attendance_log(10, offset, chat_id, message_id)
            await query.answer()
            await _safe_edit(query, _render_attendance(rows, total, message_id), _attendance_keyboard(offset, total, chat_id, message_id), parse_mode=ParseMode.HTML)
        except (TypeError, ValueError, KeyError):
            await query.answer("تعذر العثور على سجل التفقد.", show_alert=True)
        return CHOOSE_CHANNEL
    if data.startswith("pub:fans:"):
        try:
            offset = max(0, int(data.rsplit(":", 1)[1]))
        except ValueError:
            offset = 0
        rows, total = db_get_post_reaction_log(limit=10, offset=offset)
        if rows:
            cards = []
            for row in rows:
                name = escape(" ".join(part for part in (row["first_name"], row["last_name"]) if part).strip())
                username = f"@{escape(row['username'])}" if row["username"] else "غير متوفر"
                phone = f"\nرقم الهاتف: {_format_copyable_phone(row['phone'])}" if row["phone"] else ""
                title = escape(row["channel_title"] or str(row["chat_id"]))
                emoji = REACTIONS.get(row["reaction"], row["reaction"])
                cards.append(
                    f"{emoji} {name or 'اسم غير متوفر'} — 🕒 {_format_reaction_time(row['updated_at'])} (+03:00)\n"
                    f"اليوزرنيم: {username}\n"
                    f"معرّف Telegram: <code>{row['user_id']}</code>{phone}\n"
                    f"المنشور: {title} — {row['message_id']}"
                )
            text = f"💖 سجل المعجبين — {total} تفاعل مسجل\n\n" + "\n\n".join(cards)
        else:
            text = "💖 سجل المعجبين\n\nلا توجد تفاعلات مسجلة حتى الآن."
        await query.answer()
        await _safe_edit(query, text, _fans_keyboard(offset, total), parse_mode=ParseMode.HTML)
        return CHOOSE_CHANNEL
    if data == "pub:fans_post":
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(
            query,
            "أرسل رابط منشور القناة الذي تريد استخراج معجبيه، مثل:\nhttps://t.me/channel/123",
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 رجوع", callback_data="pub:create_post_page")]]
            ),
        )
        return WAIT_FANS_LINK
    if data.startswith("pub:fanspost:"):
        try:
            _, _, raw_chat_id, raw_message_id, raw_offset = data.split(":", 4)
            chat_id, message_id, offset = int(raw_chat_id), int(raw_message_id), max(0, int(raw_offset))
            record = db_get_managed_post(chat_id, message_id)
            if record is None:
                raise ValueError("missing post")
            rows, total = db_get_post_reaction_log(
                limit=10, offset=offset, chat_id=chat_id, message_id=message_id
            )
            text = _render_post_fans(rows, total, message_id)
            await query.answer()
            await _safe_edit(
                query,
                text,
                _post_fans_keyboard(chat_id, message_id, offset, total),
                parse_mode=ParseMode.HTML,
            )
            return CHOOSE_CHANNEL
        except (TypeError, ValueError):
            await query.answer("تعذر العثور على المنشور أو قراءة سجله.", show_alert=True)
            return CHOOSE_CHANNEL
    if data == "pub:create_post_page":
        context.user_data.pop("publisher_template_draft", None)
        channels = _eligible_channels()
        await query.answer()
        if not channels:
            await _safe_edit(
                query,
                "لا توجد قناة نشر مفعّلة. أضف قناة أولًا من إدارة قنوات النشر.",
                _menu_keyboard(),
            )
            return MENU
        await _safe_edit(
            query,
            "إنشاء منشور جديد — اختر الإجراء المطلوب:",
            _create_post_page_keyboard(),
        )
        return CHOOSE_CHANNEL
    if data == "pub:template_editor":
        template = _template(context)
        await query.answer()
        title = "إعداد القالب الموحد لكل قنوات النشر:" if template.get("scope") == "uniform" else "قالب النشر للقناة:"
        await _safe_edit(query, title, _template_editor_keyboard(template))
        return TEMPLATE_EDITOR
    if data.startswith("pub:template:"):
        try:
            chat_id = int(data.rsplit(":", 1)[1])
            row = db_get_publisher_template(chat_id)
            if row is None:
                raise ValueError("missing channel")
            template = _template_from_row(context, row)
            await query.answer()
            await _safe_edit(query, "قالب النشر للقناة:", _template_editor_keyboard(template))
            return TEMPLATE_EDITOR
        except (TypeError, ValueError):
            await query.answer("القناة غير موجودة.", show_alert=True)
            return TEMPLATE_MENU
    if data == "pub:template_reactions":
        template = _template(context)
        await query.answer()
        await _safe_edit(
            query,
            "اختر زري التفاعل (يمكن تحديد زرين فقط):",
            _template_reaction_keyboard(template),
        )
        return TEMPLATE_REACTIONS
    if data.startswith("pub:template_reaction:"):
        key = data.rsplit(":", 1)[1]
        template = _template(context)
        if key in REACTION_CHOICES:
            if key in template["reaction_keys"]:
                template["reaction_keys"].remove(key)
            elif len(template["reaction_keys"]) < 2:
                template["reaction_keys"].append(key)
            else:
                await query.answer("القالب يسمح بزرّي تفاعل فقط.", show_alert=True)
                return TEMPLATE_REACTIONS
            _persist_template(template)
        await query.answer()
        await _safe_edit(
            query,
            "اختر زري التفاعل (يمكن تحديد زرين فقط):",
            _template_reaction_keyboard(template),
        )
        return TEMPLATE_REACTIONS
    if data == "pub:template_link":
        template = _template(context)
        await query.answer()
        await _safe_edit(
            query,
            "إدارة أزرار الروابط في القالب. يمكن إدخال عدة أزرار؛ كل سطر صف، والفاصل ; يضع أزرارًا في الصف نفسه. "
            "يمكن تغيير لون كل زر على حدة.",
            _template_links_keyboard(template),
        )
        return TEMPLATE_EDITOR
    if data == "pub:template_link_input":
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(
            query,
            "أرسل أزرار الروابط، كل زر بهذه الصيغة: اسم الزر - https://example.com\n"
            "يمكن وضع عدة أزرار في الصف نفسه بفاصل ;، وكل صف في سطر.\n"
            "أرسل «بدون» لحذف جميع أزرار الروابط.",
            _template_cancel_keyboard(),
        )
        return TEMPLATE_WAIT_LINK
    if data == "pub:template_link_colors":
        template = _template(context)
        if not any(template.get("buttons") or []):
            await query.answer("أضف أزرار روابط أولًا.", show_alert=True)
            return TEMPLATE_EDITOR
        await query.answer()
        await _safe_edit(
            query,
            "اختر الزر الذي تريد تغيير لونه:",
            _template_link_color_list_keyboard(template),
        )
        return TEMPLATE_EDITOR
    if data.startswith("pub:template_link_color:"):
        template = _template(context)
        try:
            index = int(data.rsplit(":", 1)[1])
            button = [button for row in template["buttons"] for button in row][index]
        except (ValueError, IndexError, KeyError, TypeError):
            await query.answer("الزر غير موجود. أعد فتح قائمة الألوان.", show_alert=True)
            return TEMPLATE_EDITOR
        await query.answer()
        await _safe_edit(
            query,
            f"اختر لون الزر «{button['text']}»:",
            _template_link_style_keyboard(index, button.get("style", "primary")),
        )
        return TEMPLATE_EDITOR
    if data.startswith("pub:template_link_style:"):
        template = _template(context)
        try:
            _, _, raw_index, style = data.split(":", 3)
            index = int(raw_index)
            if style not in {"primary", "success", "danger"}:
                raise ValueError("invalid color")
            flat_index = 0
            selected = None
            for row in template["buttons"]:
                for button in row:
                    if flat_index == index:
                        button["style"] = style
                        selected = button
                        break
                    flat_index += 1
                if selected is not None:
                    break
            if selected is None:
                raise IndexError(index)
            _persist_template(template)
        except (ValueError, IndexError, KeyError, TypeError):
            await query.answer("تعذر تغيير اللون؛ أعد فتح قائمة الأزرار.", show_alert=True)
            return TEMPLATE_EDITOR
        color = {"primary": "الأزرق", "success": "الأخضر", "danger": "الأحمر"}[style]
        await query.answer(f"تم اختيار اللون {color}.")
        await _safe_edit(
            query,
            f"تم تحديث لون «{selected['text']}» إلى {color}.",
            _template_link_style_keyboard(index, style),
        )
        return TEMPLATE_EDITOR
    if data == "pub:template_link_delete":
        template = _template(context)
        template["buttons"] = []
        _persist_template(template)
        await query.answer("تم حذف أزرار الروابط.")
        await _safe_edit(query, "تم حذف جميع أزرار الروابط.", _template_editor_keyboard(template))
        return TEMPLATE_EDITOR
    if data == "pub:template_copy_delete":
        template = _template(context)
        template["copy_label"] = ""
        template["copy_text"] = ""
        _persist_template(template)
        await query.answer("تم حذف زر النص القابل للنسخ من القالب.")
        await _safe_edit(query, "تم حذف زر النص القابل للنسخ.", _template_editor_keyboard(template))
        return TEMPLATE_EDITOR
    if data == "pub:template_copy":
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(
            query,
            "أرسل البيانات بهذه الصيغة:\nاسم الزر - النص أو الكود الذي سيُنسخ\nأرسل «بدون» لحذف زر النسخ.",
            _template_cancel_keyboard(),
        )
        return TEMPLATE_WAIT_COPY
    if data == "pub:template_footer":
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(
            query,
            "أرسل النص الذي سيُلحق بنص المنشور مع تنسيقه في Telegram؛ سيظهر بعده بسطر فارغ واحد. "
            "سيُحفظ العريض والمائل والتسطير والروابط والتنسيقات المدعومة كما هي.\n"
            "أرسل «بدون» لحذف النص اللاحق.",
            _template_cancel_keyboard(),
        )
        return TEMPLATE_WAIT_FOOTER
    if data == "pub:template_toggle":
        template = _template(context)
        if not template["enabled"] and not _template_has_content(template):
            await query.answer(
                "أضف زر رابط أو زر نسخ أو تفاعلًا أو نصًا لاحقًا قبل تشغيل القالب.",
                show_alert=True,
            )
            return TEMPLATE_EDITOR
        template["enabled"] = (
            db_toggle_publisher_uniform_template()
            if template.get("scope") == "uniform"
            else db_toggle_publisher_template(int(template["chat_id"]))
        )
        await query.answer("تم تحديث حالة القالب.")
        title = "إعداد القالب الموحد لكل قنوات النشر:" if template.get("scope") == "uniform" else "قالب النشر للقناة:"
        await _safe_edit(query, title, _template_editor_keyboard(template))
        return TEMPLATE_EDITOR
    if data == "pub:edit_post":
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(
            query,
            "أرسل رابط المنشور الذي تريد تعديل أزراره.",
            _edit_post_cancel_keyboard(),
        )
        return EDIT_POST_WAIT_LINK
    if data == "pub:edit_menu":
        post = _edit_post(context)
        await query.answer()
        await _safe_edit(query, "تعديل أزرار المنشور:", _edit_post_keyboard(post))
        return EDIT_POST_MENU
    if data == "pub:edit_link":
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(
            query,
            "أرسل زر الرابط الجديد بهذه الصيغة: اسم الزر - https://example.com",
            _edit_post_cancel_keyboard(),
        )
        return EDIT_POST_WAIT_BUTTON
    if data == "pub:delete_copy_button_existing":
        post = _edit_post(context)
        post["copy_button"] = None
        try:
            await _save_edited_post(context, post)
            await query.answer("تم حذف زر النص القابل للنسخ.")
            await _safe_edit(query, "تم حذف زر النص القابل للنسخ من المنشور.", _edit_post_keyboard(post))
        except (TelegramError, ValueError):
            await query.answer("تعذر حذف زر النص القابل للنسخ من المنشور.", show_alert=True)
        return EDIT_POST_MENU
    if data == "pub:delete_link":
        post = _edit_post(context)
        post["buttons"] = []
        try:
            await _save_edited_post(context, post)
            await query.answer("تم حذف زر الرابط.")
            await _safe_edit(query, "تعديل أزرار المنشور:", _edit_post_keyboard(post))
        except (TelegramError, ValueError):
            await query.answer("تعذر تعديل المنشور.", show_alert=True)
        return EDIT_POST_MENU
    if data == "pub:edit_reactions":
        post = _edit_post(context)
        await query.answer()
        await _safe_edit(query, "اختر أزرار التفاعلات للمنشور:", _edit_reactions_keyboard(post))
        return EDIT_POST_REACTIONS
    if data.startswith("pub:edit_reaction:"):
        key = data.rsplit(":", 1)[1]
        post = _edit_post(context)
        if key in REACTION_CHOICES:
            if key in post["reaction_keys"]:
                post["reaction_keys"].remove(key)
            else:
                post["reaction_keys"].append(key)
            try:
                await _save_edited_post(context, post)
            except (TelegramError, ValueError):
                await query.answer("تعذر تعديل أزرار التفاعلات.", show_alert=True)
                return EDIT_POST_REACTIONS
        await query.answer()
        await _safe_edit(query, "اختر أزرار التفاعلات للمنشور:", _edit_reactions_keyboard(post))
        return EDIT_POST_REACTIONS
    if data == "pub:delete_reactions":
        post = _edit_post(context)
        post["reaction_keys"] = []
        try:
            await _save_edited_post(context, post)
            await query.answer("تم حذف أزرار التفاعلات.")
            await _safe_edit(query, "تعديل أزرار المنشور:", _edit_post_keyboard(post))
        except (TelegramError, ValueError):
            await query.answer("تعذر تعديل المنشور.", show_alert=True)
        return EDIT_POST_MENU
    if data.startswith("pub:toggle:"):
        try:
            enabled = db_toggle_publisher_channel(int(data.rsplit(":", 1)[1]))
            await query.answer("تم التحديث.")
            await _safe_edit(query, "تم " + ("تفعيل" if enabled else "تعطيل") + " القناة.", _channels_keyboard(db_get_publisher_channels()))
        except (ValueError, KeyError):
            await query.answer("تعذر تحديث القناة.", show_alert=True)
        return MENU
    if data.startswith("pub:channel:"):
        chat_id = int(data.rsplit(":", 1)[1])
        try:
            can_post, title = await _refresh_rights(context, chat_id)
            if not can_post:
                raise ValueError("permissions")
            context.user_data["publisher_draft"] = {**_draft(context), "chat_id": chat_id}
            await query.answer()
            await _safe_edit(query, f"تم اختيار القناة: {title}\n\nاختر ما تريد إضافته للمنشور:", _options_keyboard(_draft(context)))
            return OPTIONS
        except (TelegramError, ValueError):
            await query.answer("تعذر التحقق من صلاحيات القناة.", show_alert=True)
            return CHOOSE_CHANNEL
    draft = _draft(context)
    if data == "pub:options":
        await query.answer()
        await _safe_edit(query, "خيارات المنشور:", _options_keyboard(draft))
        return OPTIONS
    if data == "pub:add_text":
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(query, "أرسل نص المنشور مع تنسيقه في تيليجرام؛ سيُحفظ العريض والمائل والروابط والتنسيقات المدعومة كما هي.", _cancel_keyboard())
        return WAIT_TEXT
    if data == "pub:add_media":
        draft["media"] = draft.get("media", [])
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        prompt = (
            "أرسل صورة أو فيديو واحدًا لاستبدال المحتوى الحالي."
            if draft["media"]
            else "أرسل صورة أو فيديو واحدًا فقط."
        )
        await _safe_edit(
            query,
            prompt,
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 رجوع", callback_data="pub:options")]]
            ),
        )
        return WAIT_MEDIA
    if data == "pub:toggle_blur":
        draft["blur"] = not draft["blur"]
        await query.answer("تم تحديث التشويش.")
        await _safe_edit(query, "خيارات المنشور:", _options_keyboard(draft))
        return OPTIONS
    if data == "pub:toggle_preview":
        draft["disable_preview"] = not draft["disable_preview"]
        await query.answer("تم تحديث معاينة الروابط.")
        await _safe_edit(query, "خيارات المنشور:", _options_keyboard(draft))
        return OPTIONS
    if data == "pub:toggle_attendance":
        draft["attendance_enabled"] = not draft.get("attendance_enabled", False)
        await query.answer("تم تفعيل زر إثبات الحضور." if draft["attendance_enabled"] else "تم إلغاء زر إثبات الحضور.")
        await _safe_edit(query, "خيارات المنشور:", _options_keyboard(draft))
        return OPTIONS
    if data == "pub:reaction_menu":
        await query.answer()
        await _safe_edit(query, "اختر أزرار التفاعلات التي ستظهر أسفل المنشور:", _reaction_keyboard(draft))
        return REACTION_MENU
    if data.startswith("pub:reaction:"):
        key = data.rsplit(":", 1)[1]
        if key in REACTION_CHOICES:
            if key in draft["reaction_keys"]:
                draft["reaction_keys"].remove(key)
            else:
                draft["reaction_keys"].append(key)
        await query.answer()
        await _safe_edit(query, "اختر أزرار التفاعلات التي ستظهر أسفل المنشور:", _reaction_keyboard(draft))
        return REACTION_MENU
    if data == "pub:reaction_all":
        draft["reaction_keys"] = list(REACTION_CHOICES)
        await query.answer()
        await _safe_edit(query, "تم تحديد كل التفاعلات.", _reaction_keyboard(draft))
        return REACTION_MENU
    if data == "pub:reaction_clear":
        draft["reaction_keys"] = []
        await query.answer()
        await _safe_edit(query, "تم إلغاء التفاعلات.", _reaction_keyboard(draft))
        return REACTION_MENU
    if data == "pub:add_button":
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(query, "أرسل زر الرابط بهذه الصيغة: اسم الزر - https://example.com\nيمكن وضع عدة أزرار في الصف نفسه بفاصل ;، وكل صف في سطر. أرسل «بدون» للحذف.", _cancel_keyboard())
        return WAIT_BUTTON
    if data == "pub:add_copy_button":
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(
            query,
            "أرسل البيانات بهذه الصيغة:\nاسم الزر - النص أو الكود الذي سيُنسخ\nأرسل «بدون» لحذف زر النسخ.",
            _cancel_keyboard(),
        )
        return WAIT_COPY_BUTTON
    if data == "pub:delete_copy_button":
        draft["copy_button"] = None
        await query.answer("تم حذف زر النص القابل للنسخ.")
        await _safe_edit(query, "تم حذف زر النص القابل للنسخ من المسودة.", _options_keyboard(draft))
        return OPTIONS
    if data == "pub:preview":
        media_count = len(draft["media"])
        summary = (
            f"📋 ملخص المنشور\n\n"
            f"النص: {'مضاف' if draft['text'] else 'غير مضاف'}\n"
            f"المحتوى: {media_count} ملف\n"
            f"التشويش: {'مفعّل' if draft['blur'] else 'متوقف'}\n"
            f"معاينة الروابط: {'مخفية' if draft['disable_preview'] else 'مفعّلة'}\n"
            f"التفاعلات: {len(draft['reaction_keys'])}\n"
            f"إثبات الحضور: {'مفعّل' if draft.get('attendance_enabled') else 'متوقف'}\n"
            f"أزرار الروابط: {sum(len(row) for row in draft['buttons'])}"
        )
        await query.answer()
        await _safe_edit(query, summary, InlineKeyboardMarkup([[InlineKeyboardButton("🚀 نشر الآن", callback_data="pub:publish")], [InlineKeyboardButton("🔙 تعديل الخيارات", callback_data="pub:options")]]))
        return OPTIONS
    if data == "pub:publish":
        return await _publish(update, context)
    if data.startswith("pr:"):
        await query.answer("التفاعل متاح بعد النشر فقط.")
        return OPTIONS
    await query.answer()
    return OPTIONS


async def receive_channel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw = (update.effective_message.text or "").strip()
    try:
        chat_ref: int | str = int(raw) if raw.lstrip("-").isdigit() else raw
        chat = await context.bot.get_chat(chat_ref)
        if chat.type != ChatType.CHANNEL:
            raise ValueError("not_channel")
        can_post, title = await _refresh_rights(context, chat.id)
        if not can_post:
            raise ValueError("permissions")
        db_upsert_publisher_channel(chat.id, title, chat.username or "", True, can_post, True)
        await _delete_input(update.effective_message)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"تم ربط قناة النشر: {title}",
            reply_markup=_menu_keyboard(),
        )
        return MENU
    except (TelegramError, ValueError):
        await _delete_input(update.effective_message)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="تعذر ربط القناة. تحقق من المعرّف وصلاحية البوت.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 رجوع", callback_data="pub:menu_back")]]
            ),
        )
        return WAIT_CHANNEL


async def receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    _draft(context)["text"] = message.text or ""
    _draft(context)["text_entities"] = _serialized_entities(message.entities)
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        "تم حفظ النص وتنسيقه كما أرسلته.",
        _options_keyboard(_draft(context)),
    )
    return OPTIONS


async def receive_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message: Message = update.effective_message
    draft = _draft(context)
    item = None
    if message.photo:
        item = {
            "kind": "photo",
            "file_id": message.photo[-1].file_id,
            "caption": message.caption or "",
            "caption_entities": _serialized_entities(message.caption_entities),
        }
    elif message.video:
        item = {
            "kind": "video",
            "file_id": message.video.file_id,
            "caption": message.caption or "",
            "caption_entities": _serialized_entities(message.caption_entities),
        }
    if not item:
        await _delete_input(message)
        await _show_prompt_result(
            update,
            context,
            "أرسل صورة أو فيديو فقط.",
            _cancel_keyboard(),
        )
        return WAIT_MEDIA
    draft["media"] = [item]
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        "تم حفظ الصورة/الفيديو. يمكنك الآن تعديل الخيارات أو النشر.",
        _options_keyboard(draft),
    )
    return OPTIONS


async def receive_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    try:
        _draft(context)["buttons"] = _parse_url_buttons(message.text or "")
    except ValueError as exc:
        await _delete_input(message)
        await _show_prompt_result(update, context, str(exc), _cancel_keyboard())
        return WAIT_BUTTON
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        "تم حفظ أزرار الروابط.",
        _options_keyboard(_draft(context)),
    )
    return OPTIONS


async def receive_copy_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    try:
        _draft(context)["copy_button"] = _parse_copy_button(message.text or "")
    except ValueError as exc:
        await _delete_input(message)
        await _show_prompt_result(update, context, str(exc), _cancel_keyboard())
        return WAIT_COPY_BUTTON
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        "تم حفظ زر النص القابل للنسخ.",
        _options_keyboard(_draft(context)),
    )
    return OPTIONS


async def receive_template_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    template = _template(context)
    try:
        buttons = _parse_url_buttons(message.text or "")
        old_styles = {
            (button.get("text"), button.get("url")): button.get("style", "primary")
            for row in template.get("buttons", [])
            for button in row
        }
        template["buttons"] = [
            [
                {
                    **button,
                    "style": old_styles.get((button["text"], button["url"]), "primary"),
                }
                for button in row
            ]
            for row in buttons
        ]
        _persist_template(template)
    except ValueError as exc:
        await _delete_input(message)
        await _show_prompt_result(update, context, str(exc), _template_cancel_keyboard())
        return TEMPLATE_WAIT_LINK
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        "تم حفظ أزرار الروابط في القالب.",
        _template_editor_keyboard(template),
    )
    return TEMPLATE_EDITOR


async def receive_template_copy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    template = _template(context)
    try:
        copy_button = _parse_copy_button(message.text or "")
        template["copy_label"] = copy_button["label"] if copy_button else ""
        template["copy_text"] = copy_button["text"] if copy_button else ""
        _persist_template(template)
    except ValueError as exc:
        await _delete_input(message)
        await _show_prompt_result(update, context, str(exc), _template_cancel_keyboard())
        return TEMPLATE_WAIT_COPY
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        "تم حفظ زر النص القابل للنسخ في قالب القناة.",
        _template_editor_keyboard(template),
    )
    return TEMPLATE_EDITOR


async def receive_template_footer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    template = _template(context)
    value = str(message.text or "")
    if value.strip().casefold() in {"بدون", "حذف", "لا", "none", "remove"}:
        template["footer_text"] = ""
        template["footer_entities"] = []
    elif not value.strip():
        await _delete_input(message)
        await _show_prompt_result(
            update,
            context,
            "أرسل نصًا غير فارغ، أو أرسل «بدون» لإزالة النص اللاحق.",
            _template_cancel_keyboard(),
        )
        return TEMPLATE_WAIT_FOOTER
    elif len(value) > 4096:
        await _delete_input(message)
        await _show_prompt_result(
            update,
            context,
            "النص اللاحق أطول من الحد الأقصى المسموح به في رسالة Telegram (4096 حرفًا).",
            _template_cancel_keyboard(),
        )
        return TEMPLATE_WAIT_FOOTER
    else:
        template["footer_text"] = value
        template["footer_entities"] = _serialized_entities(
            getattr(message, "entities", None)
        )
    _persist_template(template)
    await _delete_input(message)
    if template["footer_text"]:
        result_text = "تم حفظ النص اللاحق وتنسيقه في القالب."
        if not template["enabled"]:
            activation = (
                "فعّل القالب الموحد من زر «تشغيل القالب الموحد» ليُطبّق على قنوات النشر."
                if template.get("scope") == "uniform"
                else "فعّل القالب من زر «تشغيل القالب» حتى يُضاف إلى منشورات هذه القناة."
            )
            result_text += "\n" + activation
    else:
        result_text = "تم حذف النص اللاحق من القالب."
    await _show_prompt_result(
        update,
        context,
        result_text,
        _template_editor_keyboard(template),
    )
    return TEMPLATE_EDITOR


async def receive_fans_post_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    try:
        chat_ref, message_id = _parse_post_link(message.text or "")
        chat = await context.bot.get_chat(chat_ref)
        if chat.type != ChatType.CHANNEL:
            raise ValueError("الرابط ليس لمنشور قناة.")
        record = db_get_managed_post(int(chat.id), message_id)
        if record is None:
            raise ValueError("هذا المنشور غير مسجل لدى البوت.")
        rows, total = db_get_post_reaction_log(
            limit=10, offset=0, chat_id=int(chat.id), message_id=message_id
        )
    except (TelegramError, TypeError, ValueError) as exc:
        await _delete_input(message)
        error = str(exc) if isinstance(exc, ValueError) else "تعذر الوصول إلى القناة أو المنشور."
        if update.effective_chat:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=f"{error}\nأرسل رابط منشور صحيحًا أو اضغط رجوع.",
            )
        return WAIT_FANS_LINK
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        _render_post_fans(rows, total, message_id),
        _post_fans_keyboard(int(chat.id), message_id, 0, total),
        parse_mode=ParseMode.HTML,
    )
    return CHOOSE_CHANNEL


async def receive_attendance_post_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    try:
        chat_ref, message_id = _parse_post_link(message.text or "")
        chat = await context.bot.get_chat(chat_ref)
        record = db_get_managed_post(int(chat.id), message_id)
        if chat.type != ChatType.CHANNEL or record is None or not record["attendance_enabled"]:
            raise ValueError("لا يوجد زر تفقد مفعّل لهذا المنشور.")
        rows, total = db_get_post_attendance_log(10, 0, int(chat.id), message_id)
    except (TelegramError, TypeError, ValueError) as exc:
        await _delete_input(message)
        error = str(exc) if isinstance(exc, ValueError) else "تعذر الوصول إلى القناة أو المنشور."
        if update.effective_chat:
            await context.bot.send_message(chat_id=update.effective_chat.id, text=f"{error}\nأرسل رابطًا صحيحًا أو اضغط رجوع.")
        return WAIT_ATTENDANCE_LINK
    await _delete_input(message)
    await _show_prompt_result(
        update, context, _render_attendance(rows, total, message_id),
        _attendance_keyboard(0, total, int(chat.id), message_id), parse_mode=ParseMode.HTML,
    )
    return CHOOSE_CHANNEL


async def receive_edit_post_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    try:
        chat_ref, message_id = _parse_post_link(message.text or "")
        chat = await context.bot.get_chat(chat_ref)
        record = db_get_managed_post(int(chat.id), message_id)
        if record is None:
            raise ValueError("هذا المنشور غير مسجل لدى البوت أو لا يحتوي أزرارًا يديرها البوت.")
        try:
            buttons = json.loads(record["buttons_json"] or "[]")
            reaction_keys = json.loads(record["reaction_keys_json"] or "[]")
        except (TypeError, json.JSONDecodeError):
            raise ValueError("بيانات أزرار المنشور غير صالحة.") from None
        if not isinstance(buttons, list) or not isinstance(reaction_keys, list):
            raise ValueError("بيانات أزرار المنشور غير صالحة.")
        post = _edit_post(context)
        post.update(
            {
                "chat_id": int(chat.id),
                "message_id": int(message_id),
                "buttons": buttons,
                "reaction_keys": [key for key in reaction_keys if key in REACTIONS],
            }
        )
    except (TelegramError, ValueError) as exc:
        await _delete_input(message)
        await _show_prompt_result(update, context, str(exc), _edit_post_cancel_keyboard())
        return EDIT_POST_WAIT_LINK
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        "تم العثور على المنشور. اختر التعديل المطلوب:",
        _edit_post_keyboard(_edit_post(context)),
    )
    return EDIT_POST_MENU


async def receive_edit_link_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    try:
        buttons = _parse_url_buttons(message.text or "")
        if len(buttons) != 1 or len(buttons[0]) != 1:
            raise ValueError("أرسل زر رابط واحدًا فقط بهذه الصيغة: اسم الزر - https://example.com")
        post = _edit_post(context)
        post["buttons"] = buttons
        await _save_edited_post(context, post)
    except (TelegramError, ValueError) as exc:
        await _delete_input(message)
        await _show_prompt_result(update, context, str(exc), _edit_post_cancel_keyboard())
        return EDIT_POST_WAIT_BUTTON
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        "تم تعديل زر الرابط.",
        _edit_post_keyboard(_edit_post(context)),
    )
    return EDIT_POST_MENU


def _active_template_footer(chat_id: int) -> tuple[str, list[dict[str, Any]]]:
    settings = db_get_publisher_template_settings()
    if settings.get("uniform_enabled"):
        template = settings.get("template") or {}
        return (
            str(template.get("footer_text") or ""),
            _template_entities(template.get("footer_entities", [])),
        )
    row = db_get_publisher_template(chat_id)
    if row is None or not row["template_enabled"]:
        return "", []
    return (
        str(row["footer_text"] or "") if "footer_text" in row.keys() else "",
        _template_entities(
            row["footer_entities_json"] if "footer_entities_json" in row.keys() else "[]"
        ),
    )


async def apply_publisher_template(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Apply the active shared or per-channel template to eligible direct posts."""
    post = update.channel_post
    if post is None or getattr(post, "media_group_id", None):
        return
    # Preserve any keyboard already attached to a direct post. The footer can
    # still be appended without replacing buttons the author deliberately set.
    existing_markup = getattr(post, "reply_markup", None)
    try:
        row = db_get_publisher_template(int(post.chat_id))
        settings = db_get_publisher_template_settings()
    except sqlite3.OperationalError:
        logger.warning("Publisher template storage is unavailable; skipping template injection")
        return
    if row is None or not row["enabled"] or not row["can_post"]:
        return
    if settings.get("uniform_enabled"):
        shared = settings.get("template") or {}
        buttons = _template_buttons(shared.get("buttons", []))
        reaction_keys = shared.get("reaction_keys", [])
        copy_label = shared.get("copy_label", "")
        copy_text = shared.get("copy_text", "")
        footer_text = str(shared.get("footer_text") or "")
        footer_entities = _template_entities(shared.get("footer_entities", []))
    else:
        if not row["template_enabled"]:
            return
        try:
            reaction_keys = json.loads(row["reaction_keys_json"] or "[]")
        except (TypeError, json.JSONDecodeError):
            return
        buttons = _template_buttons(
            row["buttons_json"] if "buttons_json" in row.keys() else "[]",
            str(row["link_text"] or ""),
            str(row["link_url"] or ""),
        )
        copy_label = row["copy_label"]
        copy_text = row["copy_text"]
        footer_text = str(row["footer_text"] or "") if "footer_text" in row.keys() else ""
        footer_entities = _template_entities(
            row["footer_entities_json"] if "footer_entities_json" in row.keys() else "[]"
        )
    if not isinstance(reaction_keys, list):
        return
    reaction_keys = [key for key in reaction_keys if key in REACTIONS]
    copy_button = None
    if copy_label and copy_text:
        copy_button = {"label": str(copy_label), "text": str(copy_text)}
    if not buttons and not copy_button and not reaction_keys and not footer_text:
        return
    if post.text:
        kind, text, caption, media_file_id = "text", post.text, "", ""
        source_entities = _serialized_entities(post.entities)
        current_text = text
        current_entities = source_entities
    elif post.photo:
        kind, text, caption, media_file_id = "photo", "", post.caption or "", post.photo[-1].file_id
        source_entities = _serialized_entities(post.caption_entities)
        current_text = caption
        current_entities = source_entities
    elif post.video:
        kind, text, caption, media_file_id = "video", "", post.caption or "", post.video.file_id
        source_entities = _serialized_entities(post.caption_entities)
        current_text = caption
        current_entities = source_entities
    else:
        return
    content_changed = False
    final_entities = current_entities
    if footer_text and not (
        current_text == footer_text
        or current_text.endswith("\n\n" + footer_text)
    ):
        updated_text, final_entities = _append_formatted_text(
            current_text, current_entities, footer_text, footer_entities
        )
        maximum_length = 1024 if kind in {"photo", "video"} else 4096
        if len(updated_text) <= maximum_length:
            content_changed = updated_text != current_text
            if kind == "text":
                text = updated_text
            else:
                caption = updated_text
        else:
            logger.warning(
                "Publisher template footer exceeds Telegram content limit for chat_id=%s message_id=%s",
                post.chat_id,
                post.message_id,
            )
    markup = existing_markup or _keyboard_from_data(buttons, {}, reaction_keys, copy_button)
    try:
        if content_changed and kind == "text":
            kwargs = {
                "chat_id": post.chat_id,
                "message_id": post.message_id,
                "text": text,
                "entities": _restored_entities(final_entities, context.bot),
                "reply_markup": markup,
            }
            if getattr(post, "link_preview_options", None) is not None:
                kwargs["link_preview_options"] = post.link_preview_options
            await context.bot.edit_message_text(**kwargs)
        elif content_changed:
            await context.bot.edit_message_caption(
                chat_id=post.chat_id,
                message_id=post.message_id,
                caption=caption,
                caption_entities=_restored_entities(final_entities, context.bot),
                reply_markup=markup,
            )
        elif markup is not None and existing_markup is None:
            await context.bot.edit_message_reply_markup(
                chat_id=post.chat_id,
                message_id=post.message_id,
                reply_markup=markup,
            )
        else:
            return
        db_upsert_managed_post(
            int(post.chat_id),
            int(post.message_id),
            kind,
            text,
            caption,
            "",
            media_file_id,
            json.dumps(buttons, ensure_ascii=False),
            True,
            json.dumps(reaction_keys, ensure_ascii=False),
        )
    except TelegramError:
        logger.warning(
            "Could not apply publisher template to chat_id=%s message_id=%s",
            post.chat_id,
            post.message_id,
            exc_info=True,
        )


async def _publish(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _draft(context)
    if not draft["text"] and not draft["media"]:
        await update.callback_query.answer("أضف نصًا أو محتوى قبل النشر.", show_alert=True)
        return OPTIONS
    chat_id = int(draft["chat_id"])
    query = update.callback_query
    try:
        can_post, title = await _refresh_rights(context, chat_id)
        if not can_post:
            raise TelegramError("publisher permissions missing")
        footer_text, footer_entities = _active_template_footer(chat_id)
        buttons_json = json.dumps(draft["buttons"], ensure_ascii=False)
        markup = _keyboard_from_data(
            draft["buttons"],
            {} if draft["reaction_keys"] else None,
            draft["reaction_keys"],
            draft.get("copy_button"),
            bool(draft.get("attendance_enabled")),
        )
        sent: Message | None = None
        media = draft["media"]
        if media:
            item = media[0]
            base_caption = draft["text"] or item["caption"]
            base_caption_entities = (
                draft.get("text_entities", [])
                if draft["text"]
                else item.get("caption_entities", [])
            )
            caption, caption_entities_data = _append_formatted_text(
                base_caption, base_caption_entities, footer_text, footer_entities
            )
            if len(caption) > 1024:
                await query.answer(
                    "النص مع نص القالب يتجاوز حد Telegram لتعليق الصورة أو الفيديو (1024 حرفًا).",
                    show_alert=True,
                )
                return OPTIONS
            kwargs = {
                "chat_id": chat_id,
                "caption": caption or None,
                "caption_entities": _restored_entities(caption_entities_data, context.bot),
                "reply_markup": markup,
                "disable_notification": False,
                "has_spoiler": draft["blur"],
            }
            if item["kind"] == "photo":
                sent = await context.bot.send_photo(photo=item["file_id"], **kwargs)
            else:
                sent = await context.bot.send_video(video=item["file_id"], **kwargs)
        else:
            message_text, message_entities_data = _append_formatted_text(
                draft["text"],
                draft.get("text_entities", []),
                footer_text,
                footer_entities,
            )
            if len(message_text) > 4096:
                await query.answer(
                    "النص مع نص القالب يتجاوز حد Telegram للرسالة (4096 حرفًا).",
                    show_alert=True,
                )
                return OPTIONS
            sent = await context.bot.send_message(
                chat_id=chat_id,
                text=message_text,
                entities=_restored_entities(message_entities_data, context.bot),
                reply_markup=markup,
                link_preview_options=LinkPreviewOptions(is_disabled=draft["disable_preview"]),
            )
        if sent is None:
            raise TelegramError("Telegram returned no message")
        interactive_kind = media[0]["kind"] if media else "text"
        db_upsert_managed_post(
            chat_id,
            sent.message_id,
            interactive_kind,
            "" if media else message_text,
            caption if media else "",
            "",
            media[0]["file_id"] if media else "",
            buttons_json,
            bool(draft["reaction_keys"]),
            json.dumps(draft["reaction_keys"], ensure_ascii=False),
            bool(draft.get("attendance_enabled")),
        )
        await query.edit_message_text(
            f"✅ تم نشر المنشور بنجاح على القناة: {title}",
            reply_markup=_post_publish_keyboard(),
        )
        context.user_data.pop("publisher_draft", None)
        return ConversationHandler.END
    except Exception:
        logger.exception("Channel post failed")
        await query.edit_message_text("لم يتم النشر. تحقق من الصلاحيات والمحتوى ثم حاول مجددًا.", reply_markup=_options_keyboard(draft))
        return OPTIONS


async def handle_post_reaction(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.message or not update.effective_user:
        return
    key = (query.data or "").split(":", 1)[-1]
    if key not in REACTIONS:
        await query.answer()
        return
    try:
        record = db_get_managed_post(query.message.chat.id, query.message.message_id)
        if not record or not record["reactions_enabled"]:
            await query.answer("هذا التفاعل غير متاح لهذا المنشور.", show_alert=True)
            return
        configured = json.loads(record["reaction_keys_json"] or "[]")
        if key not in configured:
            await query.answer("هذا التفاعل غير مفعّل.", show_alert=True)
            return
        await asyncio.to_thread(db_upsert_user, update.effective_user)
        counts = db_set_post_reaction(query.message.chat.id, query.message.message_id, update.effective_user.id, key)
        await query.answer("تم تسجيل تفاعلك.")
        buttons = json.loads(record["buttons_json"] or "[]")
        markup = _keyboard_from_data(
            buttons,
            counts,
            configured,
            attendance_enabled=bool(record["attendance_enabled"]),
            attendance_count=db_get_post_attendance_count(query.message.chat.id, query.message.message_id),
        )
        await context.bot.edit_message_reply_markup(
            chat_id=query.message.chat.id,
            message_id=query.message.message_id,
            reply_markup=markup,
        )
    except (TimedOut, RetryAfter, NetworkError) as exc:
        logger.warning(
            "Telegram temporarily unavailable while updating post reaction (%s)",
            type(exc).__name__,
        )
    except BadRequest as exc:
        logger.warning("Telegram rejected post reaction update (%s)", type(exc).__name__)
    except Exception:
        logger.exception("Could not process post reaction")
        try:
            await query.answer("تعذر تسجيل التفاعل.", show_alert=True)
        except TelegramError:
            logger.debug("Could not answer failed reaction callback", exc_info=True)


async def handle_post_attendance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.message or not update.effective_user:
        return
    try:
        chat_id, message_id = int(query.message.chat.id), int(query.message.message_id)
        record = db_get_managed_post(chat_id, message_id)
        if not record or not record["attendance_enabled"]:
            await query.answer("إثبات الحضور غير متاح لهذا المنشور.", show_alert=True)
            return
        await asyncio.to_thread(db_upsert_user, update.effective_user)
        inserted, checked_at = db_record_post_attendance(chat_id, message_id, update.effective_user.id)
        status = "✅ تم إثبات حضورك." if inserted else "حضورك مسجل مسبقًا."
        registered_time = _format_reaction_time(checked_at)
        attendance_count = db_get_post_attendance_count(chat_id, message_id)
        await query.answer(
            f"{status}\n🕒 وقت التسجيل: {registered_time}",
            show_alert=True,
        )
        current_markup = getattr(query.message, "reply_markup", None)
        if inserted and current_markup:
            if _schedule_attendance_counter_update(
                context, chat_id, message_id, current_markup
            ):
                return
            updated_markup = _markup_with_attendance_count(current_markup, attendance_count)
            if updated_markup is None:
                return
            try:
                await context.bot.edit_message_reply_markup(
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=updated_markup,
                )
            except RetryAfter as exc:
                retry_after = exc.retry_after
                if hasattr(retry_after, "total_seconds"):
                    retry_after = retry_after.total_seconds()
                await asyncio.sleep(max(0.0, float(retry_after)) + 0.1)
                latest_count = db_get_post_attendance_count(chat_id, message_id)
                retry_markup = (
                    _markup_with_attendance_count(updated_markup, latest_count)
                    or updated_markup
                )
                if retry_markup is not None:
                    try:
                        await context.bot.edit_message_reply_markup(
                            chat_id=chat_id,
                            message_id=message_id,
                            reply_markup=retry_markup,
                        )
                    except BadRequest as retry_exc:
                        if "message is not modified" in str(retry_exc).lower():
                            logger.debug(
                                "Attendance counter was already current for chat_id=%s message_id=%s",
                                chat_id,
                                message_id,
                            )
                        else:
                            logger.warning(
                                "Attendance was recorded but the public counter retry was rejected",
                                exc_info=True,
                            )
                    except RetryAfter as retry_exc:
                        retry_delay = retry_exc.retry_after
                        if hasattr(retry_delay, "total_seconds"):
                            retry_delay = retry_delay.total_seconds()
                        _schedule_attendance_counter_update(
                            context,
                            chat_id,
                            message_id,
                            updated_markup,
                            delay=float(retry_delay) + 0.25,
                        )
                    except TelegramError:
                        logger.warning(
                            "Attendance was recorded but the public counter retry failed",
                            exc_info=True,
                        )
            except BadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    logger.debug(
                        "Attendance counter was already current for chat_id=%s message_id=%s",
                        chat_id,
                        message_id,
                    )
                else:
                    logger.warning(
                        "Attendance was recorded but the public counter was rejected for chat_id=%s message_id=%s",
                        chat_id,
                        message_id,
                        exc_info=True,
                    )
            except TelegramError:
                logger.warning(
                    "Attendance was recorded but the public counter could not be updated for chat_id=%s message_id=%s",
                    chat_id,
                    message_id,
                    exc_info=True,
                )
    except (TimedOut, RetryAfter, NetworkError) as exc:
        logger.warning("Telegram temporarily unavailable during post check-in (%s)", type(exc).__name__)
    except Exception:
        logger.exception("Could not record post attendance")
        try:
            await query.answer("تعذر تسجيل حضورك، حاول مجددًا.", show_alert=True)
        except TelegramError:
            logger.debug("Could not answer failed attendance callback", exc_info=True)


_PUBLISHER_STATE_KEY = "_publisher_conversation_state"
_PUBLISHER_TEXT_FILTER = filters.TEXT & ~filters.COMMAND
_PUBLISHER_MEDIA_FILTER = filters.PHOTO | filters.VIDEO


def _set_publisher_state(context: ContextTypes.DEFAULT_TYPE, state: int) -> None:
    if state == ConversationHandler.END:
        context.user_data.pop(_PUBLISHER_STATE_KEY, None)
    else:
        context.user_data[_PUBLISHER_STATE_KEY] = state


async def _publisher_callback_dispatcher(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    data = str(query.data or "")
    state = context.user_data.get(_PUBLISHER_STATE_KEY, ConversationHandler.END)

    entry_points = {
        "pub:menu": start_publisher,
        "pub:new": start_new_post,
        "pub:after_new": start_new_post,
        "pub:after_admin": return_to_admin,
    }
    callback = entry_points.get(data)
    if callback is not None:
        _set_publisher_state(context, await callback(update, context))
        raise ApplicationHandlerStop

    if state == ConversationHandler.END:
        return

    if data.startswith("pub:"):
        _set_publisher_state(context, await callback_router(update, context))
    else:
        _set_publisher_state(context, ConversationHandler.END)
        return
    raise ApplicationHandlerStop


async def _publisher_message_dispatcher(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not _is_owner(update):
        return
    state = context.user_data.get(_PUBLISHER_STATE_KEY, ConversationHandler.END)
    message = update.effective_message
    if message is None:
        return

    text_states = {
        WAIT_CHANNEL: receive_channel,
        WAIT_TEXT: receive_text,
        WAIT_BUTTON: receive_button,
        WAIT_COPY_BUTTON: receive_copy_button,
        WAIT_FANS_LINK: receive_fans_post_link,
        WAIT_ATTENDANCE_LINK: receive_attendance_post_link,
        TEMPLATE_WAIT_LINK: receive_template_link,
        TEMPLATE_WAIT_COPY: receive_template_copy,
        TEMPLATE_WAIT_FOOTER: receive_template_footer,
        EDIT_POST_WAIT_LINK: receive_edit_post_link,
        EDIT_POST_WAIT_BUTTON: receive_edit_link_button,
    }
    if state in text_states:
        if not _PUBLISHER_TEXT_FILTER.filter(update):
            return
        handler = text_states[state]
    elif state == WAIT_MEDIA:
        if not _PUBLISHER_MEDIA_FILTER.filter(update):
            return
        handler = receive_media
    else:
        return

    token = set_current_interface(interface_context_for_publisher_state(state))
    try:
        _set_publisher_state(context, await handler(update, context))
    finally:
        reset_current_interface(token)
    raise ApplicationHandlerStop


async def _publisher_command_dispatcher(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if context.user_data.get(_PUBLISHER_STATE_KEY, ConversationHandler.END) == ConversationHandler.END:
        return
    await _cancel_command(update, context)
    _set_publisher_state(context, ConversationHandler.END)


def build_publisher_handlers() -> list[tuple[object, int]]:
    """Build publisher routers without mixing callback queries into ConversationHandler."""
    return [
        (CallbackQueryHandler(_publisher_callback_dispatcher), 0),
        (
            MessageHandler(
                filters.UpdateType.MESSAGE & ~filters.COMMAND,
                _publisher_message_dispatcher,
            ),
            0,
        ),
        (MessageHandler(filters.COMMAND, _publisher_command_dispatcher), 0),
    ]


async def _cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("publisher_draft", None)
    context.user_data.pop("publisher_edit_post", None)
    context.user_data.pop("publisher_template_draft", None)
    return ConversationHandler.END
