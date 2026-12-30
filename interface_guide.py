"""Stable interface IDs and admin-only numbering for Telegram bot screens.

The catalog is intentionally keyed by callback family: page/item IDs are data,
not separate interfaces. Update this catalog and INTERFACE_GUIDE.md whenever a
new callback family or admin input state is introduced.
"""
from __future__ import annotations

import contextvars
from copy import copy
from functools import wraps

from telegram import CallbackQuery, Message

from config import ADMIN_IDS

# Each entry: (stable numeric ID, Arabic screen family, source module).
INTERFACES = {
    "adm_main": (1, "لوحة الإدارة الرئيسية", "handlers/admin.py"),
    "adm_section:broadcast": (2, "قسم الإذاعة", "handlers/admin.py"),
    "adm_section:settings": (3, "إعدادات الإدارة", "handlers/admin.py"),
    "adm_section:users": (4, "إدارة المستخدمين", "handlers/admin.py"),
    "adm_section:payments": (5, "إدارة المدفوعات", "handlers/admin.py"),
    "adm_section:tools": (6, "أدوات الإدارة", "handlers/admin.py"),
    "adm_sub": (7, "إدارة الاشتراكات", "handlers/admin.py"),
    "adm_bot_bans_page": (8, "المحظورون من البوت", "handlers/admin.py"),
    "adm_bot_bans": (8, "المحظورون من البوت", "handlers/admin.py"),
    "adm_bot_unban": (8, "المحظورون من البوت", "handlers/admin.py"),
    "admin_botban": (9, "بحث/بطاقة حظر مستخدم", "handlers/user.py"),
    "adm_ban_confirm": (9, "بحث/بطاقة حظر مستخدم", "handlers/user.py"),
    "botban": (9, "بحث/بطاقة حظر مستخدم", "handlers/user.py"),
    "adm_channels": (10, "القنوات المرتبطة", "handlers/admin.py"),
    "adm_channels_page": (10, "القنوات المرتبطة", "handlers/admin.py"),
    "adm_ch_toggle": (10, "القنوات المرتبطة", "handlers/admin.py"),
    "adm_ch_delete": (10, "القنوات المرتبطة", "handlers/admin.py"),
    "adm_ch_delete_confirm": (10, "القنوات المرتبطة", "handlers/admin.py"),
    "adm_ch_add": (11, "إضافة قناة مرتبطة", "handlers/admin.py"),
    "adm_broadcast": (12, "اختيار نوع الرسالة الجماعية", "handlers/admin.py"),
    "adm_broadcast_normal": (13, "إعداد رسالة جماعية عادية", "handlers/admin.py"),
    "adm_broadcast_temporary": (14, "إعداد رسالة جماعية مؤقتة", "handlers/admin.py"),
    "bcast": (15, "معاينة/إدارة الإذاعة", "handlers/user.py"),
    "adm_pay": (16, "طلبات الدفع", "handlers/admin.py"),
    "adm_pay_accept_full": (16, "طلبات الدفع", "handlers/admin.py"),
    "adm_pay_accept_partial": (16, "طلبات الدفع", "handlers/admin.py"),
    "adm_pay_accept_temporary": (16, "طلبات الدفع", "handlers/admin.py"),
    "adm_pay_clear": (16, "طلبات الدفع", "handlers/admin.py"),
    "adm_pay_filter": (16, "طلبات الدفع", "handlers/admin.py"),
    "adm_pay_no": (16, "طلبات الدفع", "handlers/admin.py"),
    "adm_pay_ok": (16, "طلبات الدفع", "handlers/admin.py"),
    "adm_pay_page": (16, "طلبات الدفع", "handlers/admin.py"),
    "adm_pay_search": (16, "طلبات الدفع", "handlers/admin.py"),
    "adm_pending": (16, "طلبات الدفع المعلقة", "handlers/admin.py"),
    "adm_pay_no_default": (16, "طلبات الدفع", "handlers/admin.py"),
    "adm_payment_gateways": (17, "بوابات الدفع", "handlers/admin.py"),
    "adm_pg": (18, "إعدادات بوابة الدفع", "handlers/admin.py"),
    "adm_pg_copy": (18, "إعدادات بوابة الدفع", "handlers/admin.py"),
    "adm_pg_link": (18, "إعدادات بوابة الدفع", "handlers/admin.py"),
    "adm_pg_send": (18, "إعدادات بوابة الدفع", "handlers/admin.py"),
    "adm_pgd": (18, "إعدادات بوابة الدفع", "handlers/admin.py"),
    "adm_pgh": (18, "سجل بوابة الدفع", "handlers/admin.py"),
    "adm_pghc": (18, "سجل بوابة الدفع", "handlers/admin.py"),
    "adm_pghs": (18, "سجل بوابة الدفع", "handlers/admin.py"),
    "adm_referrals": (19, "إدارة الدعوات", "handlers/referrals.py"),
    "adm_ref_channel": (19, "إدارة الدعوات", "handlers/referrals.py"),
    "adm_ref_channels": (19, "إدارة الدعوات", "handlers/referrals.py"),
    "adm_ref_leaderboard": (19, "لوحة ترتيب الدعوات", "handlers/referrals.py"),
    "adm_ref_setting": (19, "إعدادات الدعوات", "handlers/referrals.py"),
    "adm_ref_toggle": (19, "إعدادات الدعوات", "handlers/referrals.py"),
    "ref": (20, "الدعوات والإحالات للمستخدم", "handlers/referrals.py"),
    "adm_audit": (21, "سجل تدقيق الإدارة", "handlers/admin.py"),
    "adm_activity": (22, "نشاط المستخدمين", "handlers/admin.py"),
    "adm_operations": (23, "مركز العمليات", "handlers/admin.py"),
    "adm_maintenance": (24, "إعدادات الصيانة", "handlers/admin.py"),
    "adm_vd": (45, "تفاصيل الواجهة/الأزرار المتغيرة", "handlers/admin.py"),
    "adm_gift": (25, "إدارة أكواد/هدايا الاشتراك", "handlers/admin.py"),
    "gift_code": (26, "استرداد كود هدية", "handlers/common.py"),
    "phone_share": (46, "تأكيد/مشاركة رقم الهاتف", "handlers/common.py"),
    "adm_ich": (27, "إدارة القنوات الفردية", "handlers/individual_channels.py"),
    "ich": (28, "الاشتراك الفردي", "handlers/individual_channels.py"),
    "adm_monitored": (29, "الرسائل المراقبة", "handlers/monitoring.py"),
    "reply_to_user_id": (30, "الرد على مستخدم", "handlers/monitoring.py"),
    "reply_to_target_id": (30, "الرد على مستخدم", "handlers/user.py"),
    "offer_admin": (31, "إدارة العروض", "handlers/offers.py"),
    "offer": (32, "استعراض/حجز عرض", "handlers/offers.py"),
    "adm_cbr": (33, "تقارير حظر القنوات", "handlers/admin.py"),
    "adm_cbr_back": (33, "تقارير حظر القنوات", "handlers/admin.py"),
    "adm_cbs": (33, "تقارير حظر القنوات", "handlers/admin.py"),
    "adm_cbt": (33, "تقارير حظر القنوات", "handlers/admin.py"),
    "adm_users_export": (34, "تصدير المستخدمين", "handlers/admin.py"),
    "pub": (35, "ناشر المنشورات", "handlers/publisher.py"),
    "prefix": (35, "ناشر المنشورات", "handlers/publisher.py"),
    "pa": (35, "ناشر المنشورات", "handlers/publisher.py"),
    "pr": (35, "ناشر المنشورات", "handlers/publisher.py"),
    "subscription_status": (36, "حالة الاشتراك", "handlers/common.py"),
    "subscription_pending": (36, "حالة الاشتراك", "handlers/common.py"),
    "private_channels": (37, "القنوات الخاصة", "handlers/common.py"),
    "public_channels": (38, "القنوات العامة", "handlers/common.py"),
    "vip_full": (39, "خيارات الاشتراك والدفع", "handlers/user.py"),
    "main_menu": (40, "القائمة الرئيسية للمستخدم", "handlers/user.py"),
    "back_to_start": (40, "القائمة الرئيسية للمستخدم", "handlers/user.py"),
    "support": (41, "الدعم الفني", "handlers/support.py"),
    "ticket": (41, "الدعم الفني", "handlers/support.py"),
    "conversation": (42, "محادثة الدعم", "handlers/support.py"),
    "adm_conversations": (43, "قائمة محادثات الدعم للإدارة", "handlers/support.py"),
    "adm_conversation": (44, "محادثة دعم للإدارة", "handlers/support.py"),
    "individual_channels": (28, "الاشتراك الفردي", "handlers/individual_channels.py"),
    "meth_": (39, "خيارات الاشتراك والدفع", "handlers/user.py"),
    "meth_usdt": (39, "خيارات الاشتراك والدفع", "handlers/user.py"),
}

# States that can produce a new prompt/reply via a plain text update.
ADMIN_STATE_INTERFACES = {
    "link_channel": 11,
    "broadcast_normal": 13,
    "broadcast_temp_duration": 14,
    "broadcast_temp_message": 14,
    "broadcast_confirm": 15,
    "ban": 9,
    "channel_ban": 10,
    "maintenance_reply": 24,
    "maintenance_access_message": 24,
    "maintenance_inactive_message": 24,
    "offer": 31,
    "support_reply": 44,
    "publisher": 35,
    "payment_partial_amounts": 16,
    "payment_rejection_reason": 16,
    "payment_search": 16,
    "monitored_search": 29,
    "user_activity_search": 22,
}

_current_interface = contextvars.ContextVar("current_admin_interface", default=None)
_PREFIX_TEMPLATE = "【واجهة: ({number}) {name}】\n"


def resolve_interface(callback_data: str | None) -> tuple[int, str] | None:
    """Resolve a callback to a stable interface family; dynamic IDs/pages are ignored."""
    if not callback_data:
        return None
    parts = str(callback_data).split(":")
    candidates = [":".join(parts[:index]) for index in range(len(parts), 0, -1)]
    for candidate in candidates:
        if candidate in INTERFACES:
            number, name, _source = INTERFACES[candidate]
            return number, name
    root = parts[0]
    if root in INTERFACES:
        number, name, _source = INTERFACES[root]
        return number, name
    if root.startswith("reply_to_"):
        number, name, _source = INTERFACES["reply_to_user_id"]
        return number, name
    return None


def _prefix_text(text, interface):
    if not isinstance(text, str) or interface is None:
        return text, {}
    number, name = interface
    prefix = _PREFIX_TEMPLATE.format(number=number, name=name)
    if text.startswith(prefix):
        return text, {}
    kwargs = {}
    return prefix + text, kwargs


def _prepend_entities(entities, prefix: str):
    if entities is None:
        return entities
    units = len(prefix.encode("utf-16-le")) // 2
    shifted = []
    for entity in entities:
        new_entity = copy(entity)
        new_entity.offset += units
        shifted.append(new_entity)
    return shifted


def install_interface_numbering() -> None:
    """Install idempotent admin-only wrappers for callback edits and replies."""
    if getattr(CallbackQuery.edit_message_text, "_interface_numbering", False) is True:
        return
    original_edit = CallbackQuery.edit_message_text
    original_reply = Message.reply_text

    @wraps(original_edit)
    async def edit_message_text(query, text, *args, **kwargs):
        user = getattr(query, "from_user", None)
        interface = resolve_interface(getattr(query, "data", None))
        if user is not None and int(user.id) in ADMIN_IDS and interface is not None:
            updated, _ = _prefix_text(text, interface)
            if updated != text and kwargs.get("entities") is not None:
                kwargs["entities"] = _prepend_entities(kwargs["entities"], updated[:updated.find(text)])
            text = updated
        return await original_edit(query, text, *args, **kwargs)

    @wraps(original_reply)
    async def reply_text(message, text, *args, **kwargs):
        user = getattr(message, "from_user", None)
        interface = _current_interface.get()
        incoming = str(getattr(message, "text", "") or "").split(maxsplit=1)[0].split("@", 1)[0]
        if incoming == "/admin":
            interface = (1, INTERFACES["adm_main"][1])
        if user is not None and int(user.id) in ADMIN_IDS and interface is not None:
            updated, _ = _prefix_text(text, interface)
            if updated != text and kwargs.get("entities") is not None:
                kwargs["entities"] = _prepend_entities(kwargs["entities"], updated[:updated.find(text)])
            text = updated
        return await original_reply(message, text, *args, **kwargs)

    edit_message_text._interface_numbering = True
    reply_text._interface_numbering = True
    CallbackQuery.edit_message_text = edit_message_text
    Message.reply_text = reply_text


def interface_context_for_state(user_data: dict):
    action = user_data.get("admin_action")
    number = ADMIN_STATE_INTERFACES.get(str(action))
    if number is None:
        return None
    # Find the stable catalog label for this screen ID.
    for interface_number, name, _source in INTERFACES.values():
        if interface_number == number:
            return number, name
    return number, "واجهة البوت"


def set_current_interface(interface):
    return _current_interface.set(interface)


def reset_current_interface(token):
    _current_interface.reset(token)
