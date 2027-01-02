"""Route-level interface index and admin-only screen numbering."""
from __future__ import annotations

import contextvars
import json
import re
from functools import wraps
from pathlib import Path

from telegram import CallbackQuery, Message, MessageEntity

from config import ADMIN_IDS

_INDEX_PATH = Path(__file__).with_name("interface_routes.json")
with _INDEX_PATH.open(encoding="utf-8") as _index_file:
    ROUTES = json.load(_index_file)


def _route_title(route):
    title = route.get("title") or route.get("label") or route["pattern"]
    if "⟪*⟫" in title:
        return f"وجهة الزر {route['pattern']}"
    return title.removeprefix("وجهة زر: ")


def _pattern_regex(pattern):
    escaped = re.escape(pattern).replace(re.escape("⟪*⟫"), r"[^:]*")
    return re.compile(r"^" + escaped + r"$")


_CALLBACK_ROUTES = [
    (route, _pattern_regex(route["pattern"]))
    for route in ROUTES
    if route.get("kind") == "callback"
]
_CALLBACK_ROUTES.sort(
    key=lambda pair: (
        sum(1 for char in pair[0]["pattern"] if char not in "⟪*⟫"),
        len(pair[0]["pattern"]),
    ),
    reverse=True,
)
_STATE_ROUTES = {
    route["state"]: route
    for route in ROUTES
    if route.get("kind") in {"admin_state", "publisher_state"} and "state" in route
}
# Backwards-compatible lookup for code/tests that inspect the catalog.
INTERFACES = {
    route["pattern"]: (route["id"], _route_title(route), route.get("sources", [{}])[0].get("file", ""))
    for route in ROUTES
}
ADMIN_STATE_INTERFACES = {
    state: route["id"] for state, route in _STATE_ROUTES.items()
}
_current_interface = contextvars.ContextVar("current_admin_interface", default=None)


def resolve_interface(callback_data: str | None) -> tuple[int, str] | None:
    """Resolve concrete callback_data to the exact indexed callback pattern."""
    if not callback_data:
        return None
    value = str(callback_data)
    for route, matcher in _CALLBACK_ROUTES:
        if matcher.fullmatch(value):
            return route["id"], _route_title(route)
    return None


def _prefix_text(text, interface):
    if not isinstance(text, str) or interface is None:
        return text, {}
    text = re.sub(r"^【واجهة: \(\d+\) .*?】\n\n\n", "", text, count=1)
    number, name = interface
    plain_prefix = f"【واجهة: ({number}) {name}】\n\n\n"
    if text.startswith(plain_prefix):
        return text, {}
    return plain_prefix + text, {"prefix": plain_prefix, "number": str(number)}


def _utf16_length(value):
    return len(value.encode("utf-16-le")) // 2


def _decorate(text, interface, kwargs, bot=None):
    updated, metadata = _prefix_text(text, interface)
    if not metadata:
        return updated, kwargs
    prefix = metadata["prefix"]
    number = metadata["number"]
    entities = kwargs.get("entities")
    parse_mode = kwargs.get("parse_mode")
    if parse_mode is None and bot is not None:
        defaults = getattr(bot, "defaults", None)
        parse_mode = getattr(defaults, "parse_mode", None)
    mode = str(getattr(parse_mode, "value", parse_mode) or "").lower()
    if entities is not None:
        shift = _utf16_length(prefix)
        shifted = []
        for entity in entities:
            # python-telegram-bot TelegramObjects (including MessageEntity) are
            # immutable. A shallow copy retains that behavior and assigning to
            # ``offset`` raises AttributeError. Rebuild each entity from its
            # serialized data so all optional fields survive unchanged.
            entity_data = entity.to_dict() if hasattr(entity, "to_dict") else dict(entity)
            entity_data["offset"] = int(entity_data.get("offset", 0)) + shift
            shifted.append(MessageEntity.de_json(entity_data, bot))
        number_offset = _utf16_length(prefix[:prefix.index(number)])
        shifted.append(MessageEntity(type=MessageEntity.BOLD, offset=number_offset, length=_utf16_length(number)))
        kwargs["entities"] = shifted
    elif "html" in mode:
        markup_prefix = f"【واجهة: (<b>{number}</b>) {_escape_html(_route_name(interface))}】\n\n\n"
        updated = markup_prefix + text
    elif "markdown" in mode:
        name = _route_name(interface)
        if "v2" in mode:
            name = re.sub(r"([_\*\[\]\(\)~`>#+\-=|{}.!\\])", r"\\\1", name)
        updated = f"【واجهة: (*{number}*) {name}】\n\n\n" + text
    else:
        number_offset = _utf16_length(prefix[:prefix.index(number)])
        kwargs["entities"] = [MessageEntity(type=MessageEntity.BOLD, offset=number_offset, length=_utf16_length(number))]
    return updated, kwargs


def _route_name(interface):
    return interface[1]


def _escape_html(value):
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _admin(user):
    return user is not None and int(user.id) in ADMIN_IDS


def _safe_bot(obj):
    try:
        return obj.get_bot()
    except (AttributeError, RuntimeError):
        return None


def install_interface_numbering() -> None:
    """Install idempotent wrappers for admin callback text and caption screens."""
    if getattr(CallbackQuery.edit_message_text, "_interface_numbering", False) is True:
        return
    original_edit_text = CallbackQuery.edit_message_text
    original_edit_caption = CallbackQuery.edit_message_caption
    original_edit_markup = CallbackQuery.edit_message_reply_markup
    original_reply_text = Message.reply_text

    @wraps(original_edit_text)
    async def edit_message_text(query, text, *args, **kwargs):
        interface = resolve_interface(getattr(query, "data", None))
        if _admin(getattr(query, "from_user", None)) and interface is not None:
            kwargs = dict(kwargs)
            text, kwargs = _decorate(text, interface, kwargs, _safe_bot(query))
        return await original_edit_text(query, text, *args, **kwargs)

    @wraps(original_edit_caption)
    async def edit_message_caption(query, caption=None, *args, **kwargs):
        interface = resolve_interface(getattr(query, "data", None))
        if (
            _admin(getattr(query, "from_user", None))
            and interface is not None
            and caption is not None
        ):
            kwargs = dict(kwargs)
            caption_entities = kwargs.pop("caption_entities", None)
            if caption_entities is not None:
                kwargs["entities"] = caption_entities
            caption, kwargs = _decorate(caption, interface, kwargs, _safe_bot(query))
            entities = kwargs.pop("entities", None)
            if entities is not None:
                kwargs["caption_entities"] = entities
        return await original_edit_caption(query, caption, *args, **kwargs)

    @wraps(original_edit_markup)
    async def edit_message_reply_markup(query, reply_markup=None, *args, **kwargs):
        interface = resolve_interface(getattr(query, "data", None))
        message = getattr(query, "message", None)
        if _admin(getattr(query, "from_user", None)) and interface is not None and message is not None:
            text = getattr(message, "text", None)
            caption = getattr(message, "caption", None)
            entities = getattr(message, "entities", None) if text else getattr(message, "caption_entities", None)
            if text or caption:
                source_text = text if text else caption
                kwargs_for_text = {"entities": entities} if entities else {}
                updated, kwargs_for_text = _decorate(source_text, interface, kwargs_for_text, _safe_bot(query))
                if text:
                    return await original_edit_text(
                        query, updated, reply_markup=reply_markup, **kwargs_for_text
                    )
                caption_entities = kwargs_for_text.pop("entities", None)
                caption_kwargs = {"caption_entities": caption_entities} if caption_entities is not None else {}
                return await original_edit_caption(
                    query, updated, reply_markup=reply_markup, **caption_kwargs
                )
        return await original_edit_markup(query, reply_markup, *args, **kwargs)

    @wraps(original_reply_text)
    async def reply_text(message, text, *args, **kwargs):
        interface = _current_interface.get()
        command = str(getattr(message, "text", "") or "").split(maxsplit=1)[0].split("@", 1)[0]
        if command == "/admin":
            route = next((item for item in ROUTES if item.get("kind") == "command" and item.get("pattern") == "/admin"), None)
            if route:
                interface = (route["id"], _route_title(route))
        if _admin(getattr(message, "from_user", None)) and interface is not None:
            kwargs = dict(kwargs)
            text, kwargs = _decorate(text, interface, kwargs, _safe_bot(message))
        return await original_reply_text(message, text, *args, **kwargs)

    edit_message_text._interface_numbering = True
    edit_message_caption._interface_numbering = True
    edit_message_reply_markup._interface_numbering = True
    reply_text._interface_numbering = True
    CallbackQuery.edit_message_text = edit_message_text
    CallbackQuery.edit_message_caption = edit_message_caption
    CallbackQuery.edit_message_reply_markup = edit_message_reply_markup
    Message.reply_text = reply_text


def interface_context_for_state(user_data: dict):
    action = str(user_data.get("admin_action") or "")
    route = _STATE_ROUTES.get(action)
    if route is None:
        return None
    return route["id"], _route_title(route)


def interface_context_for_publisher_state(state):
    route = _STATE_ROUTES.get(str(state))
    if route is None or route.get("kind") != "publisher_state":
        return None
    return route["id"], _route_title(route)


def set_current_interface(interface):
    return _current_interface.set(interface)


def reset_current_interface(token):
    _current_interface.reset(token)
