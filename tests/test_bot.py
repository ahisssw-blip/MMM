import asyncio
import datetime
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import config
from telegram.error import BadRequest, Forbidden, NetworkError

# Use a disposable path before importing modules that load configuration.
os.environ.setdefault("BOT_DATABASE_PATH", str(Path(tempfile.gettempdir()) / "unused-bot-test.db"))

import database
import main


class FakeUser:
    def __init__(self, user_id=1001, first_name="Test_User", username="tester"):
        self.id = user_id
        self.first_name = first_name
        self.username = username
        self.last_name = ""


class FakeMessage:
    def __init__(self, text=""):
        self.text = text
        self.caption = None
        self.photo = None
        self.document = None
        self.chat = SimpleNamespace(type="private", id=1001)
        self.chat_id = 1001
        self.replies = []
        self.deleted = False
        self.message_id = 9001

    async def delete(self):
        self.deleted = True

    async def reply_text(self, text, **kwargs):
        self.replies.append((text, kwargs))
        return FakeStatusMessage()


class FakeStatusMessage:
    def __init__(self):
        self.edits = []

    async def edit_text(self, text, **kwargs):
        self.edits.append((text, kwargs))


class FakeBot:
    def __init__(self, forbidden_ids=()):
        self.sent = []
        self.forbidden_ids = set(forbidden_ids)
        self.deleted = []
        self.copied = []

    async def send_message(self, chat_id, **kwargs):
        self.sent.append((chat_id, kwargs))
        if chat_id in self.forbidden_ids:
            from telegram.error import Forbidden

            raise Forbidden("bot was blocked by the user")
        return SimpleNamespace(message_id=7000 + len(self.sent), chat=SimpleNamespace(id=chat_id))

    async def edit_message_text(self, chat_id, message_id, text, **kwargs):
        self.edited = getattr(self, "edited", [])
        self.edited.append((chat_id, message_id, text, kwargs))
        return SimpleNamespace(message_id=message_id, chat=SimpleNamespace(id=chat_id))

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))

    async def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
        self.markup_edits = getattr(self, "markup_edits", [])
        self.markup_edits.append((chat_id, message_id, reply_markup))

    async def copy_message(self, chat_id, from_chat_id, message_id):
        self.copied.append((chat_id, from_chat_id, message_id))
        return SimpleNamespace(message_id=message_id)


class FakeQuery:
    def __init__(self, data):
        self.data = data
        self.answers = []
        self.edits = []
        self.captions = []
        self.markup_edits = []
        self.from_user = FakeUser()
        self.message = SimpleNamespace(
            text="admin payment request",
            caption=None,
            message_id=500,
            chat_id=1001,
            chat=SimpleNamespace(id=1001),
        )

    async def answer(self, *args, **kwargs):
        self.answers.append((args, kwargs))

    async def edit_message_text(self, text, **kwargs):
        self.message.text = text
        self.edits.append((text, kwargs))

    async def edit_message_caption(self, caption, **kwargs):
        self.message.caption = caption
        self.captions.append((caption, kwargs))

    async def edit_message_reply_markup(self, reply_markup=None, **kwargs):
        self.message.reply_markup = reply_markup
        self.markup_edits.append((reply_markup, kwargs))


class BotIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="telegram-bot-test-")
        database.close_db()
        database.DB_PATH = Path(self.temp_dir.name) / "database.db"
        database.init_db()
        main.ADMIN_IDS[:] = [777]
        main.spam_tracker.clear()
        main.spam_warned.clear()

    def test_blocked_user_is_reactivated_after_returning(self):
        user = FakeUser(90021)
        database.db_upsert_user(user)
        database.db_mark_user_blocked(user.id)

        database.db_upsert_user(user)
        row = database.get_db().execute(
            "SELECT is_blocked FROM users WHERE user_id=?", (user.id,)
        ).fetchone()
        self.assertEqual(row["is_blocked"], 0)

        database.db_mark_user_blocked(user.id)
        database.db_touch_user_activity(user)
        row = database.get_db().execute(
            "SELECT is_blocked FROM users WHERE user_id=?", (user.id,)
        ).fetchone()
        self.assertEqual(row["is_blocked"], 0)

    def tearDown(self):
        database.close_db()
        self.temp_dir.cleanup()

    def _offer_deadline(self, minutes=60):
        return datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=minutes)

    def _new_offer(self, capacity=2, duration=60):
        raw_token = hashlib.sha256(os.urandom(24)).hexdigest()
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        offer_id, _ = database.db_create_offer(
            token_hash,
            "اختبار عرض",
            capacity,
            self._offer_deadline(duration),
            {"usdt": {"price": "5", "wallet_trc20": "T-wallet"}},
            777,
        )
        return offer_id, token_hash

    def _add_test_user(self, user_id):
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with database.db_lock:
            database.get_db().execute(
                "INSERT INTO users(user_id,username,first_name,join_date) VALUES (?,?,?,?)",
                (int(user_id), "", "Test", now),
            )
            database.get_db().commit()

    def test_maintenance_mode_defaults_off_and_persists_valid_modes(self):
        self.assertEqual(database.db_get_maintenance_mode(), "off")
        self.assertFalse(database.db_user_exists(90001))
        self._add_test_user(90001)
        self.assertTrue(database.db_user_exists(90001))

        for mode in ("existing_only", "admins_only", "off"):
            self.assertEqual(database.db_set_maintenance_mode(mode), mode)
            self.assertEqual(database.db_get_maintenance_mode(), mode)
        with self.assertRaises(ValueError):
            database.db_set_maintenance_mode("invalid")

    def test_referral_start_bypasses_every_maintenance_mode_without_activity_touch(self):
        user = FakeUser(90011)
        message = FakeMessage("/start free_referrals")
        update = SimpleNamespace(
            effective_user=user,
            effective_message=message,
            effective_chat=message.chat,
        )
        context = SimpleNamespace(bot=FakeBot())

        for mode in ("existing_only", "admins_only", "off"):
            with self.subTest(mode=mode), patch.object(
                main, "db_get_maintenance_mode", return_value=mode
            ) as get_mode, patch.object(main, "db_get_user_last_activity") as get_profile, patch.object(
                main, "db_touch_user_activity"
            ) as touch:
                asyncio.run(main.handle_maintenance_gate(update, context))
                get_mode.assert_not_called()
                get_profile.assert_not_called()
                touch.assert_not_called()
                self.assertFalse(message.deleted)

    def test_only_valid_private_referral_callbacks_bypass_maintenance(self):
        user = FakeUser(90012)
        for mode in ("existing_only", "admins_only", "off"):
            for data in ("ref:refresh", "ref:details:0", "ref:create", "ref:request", "ref:explain"):
                query = FakeQuery(data)
                update = SimpleNamespace(
                    effective_user=user,
                    effective_chat=SimpleNamespace(type="private"),
                    callback_query=query,
                )
                with self.subTest(mode=mode, data=data), patch.object(
                    main, "db_get_maintenance_mode", return_value=mode
                ) as get_mode:
                    asyncio.run(main.handle_maintenance_callback(update, SimpleNamespace()))
                    get_mode.assert_not_called()

        query = FakeQuery("ref:outside_bot:1")
        update = SimpleNamespace(
            effective_user=user,
            effective_chat=SimpleNamespace(type="private"),
            callback_query=query,
        )
        with patch.object(main, "db_get_maintenance_mode", return_value="admins_only"), patch.object(
            main, "db_get_user_last_activity", return_value=None
        ):
            from telegram.ext import ApplicationHandlerStop

            with self.assertRaises(ApplicationHandlerStop):
                asyncio.run(main.handle_maintenance_callback(update, SimpleNamespace()))
        self.assertTrue(query.answers)

    def test_referral_start_does_not_register_or_reactivate_user(self):
        from handlers.user import REFERRAL_START_PAYLOAD

        user = FakeUser(90013)
        message = FakeMessage("/start free_referrals")
        update = SimpleNamespace(
            effective_user=user,
            message=message,
            effective_chat=message.chat,
        )
        context = SimpleNamespace(user_data={}, args=[REFERRAL_START_PAYLOAD])
        with patch("handlers.user.db_upsert_user") as upsert, patch(
            "handlers.user.is_user_banned", return_value=False
        ), patch("handlers.user.show_referrals", new=AsyncMock()) as show:
            asyncio.run(main.cmd_start(update, context))
        upsert.assert_not_called()
        show.assert_awaited_once_with(update, context)

    def test_latest_maintenance_reply_id_can_be_replaced_and_cleared(self):
        self.assertIsNone(database.db_get_maintenance_reply_message_id(90003))
        database.db_set_maintenance_reply_message_id(90003, 1201)
        self.assertEqual(database.db_get_maintenance_reply_message_id(90003), 1201)
        database.db_set_maintenance_reply_message_id(90003, 1202)
        self.assertEqual(database.db_get_maintenance_reply_message_id(90003), 1202)
        database.db_clear_maintenance_reply_message_id(90003)
        self.assertIsNone(database.db_get_maintenance_reply_message_id(90003))

    def test_payment_history_repairs_stale_opener_from_temporary_link(self):
        token_hash = hashlib.sha256(b"stale-payment-history-token").hexdigest()
        database.db_create_temporary_payment_link(
            token_hash, "sham", {"payment_code": "test"}, 10
        )
        link, status = database.db_claim_temporary_payment_link(token_hash, 90025)
        self.assertEqual(status, "ok")

        # Simulate a stale history snapshot while the authoritative link is claimed.
        with database.db_lock:
            conn = database.get_db()
            conn.execute(
                """UPDATE payment_link_history SET status='active',claimed_user_id=NULL
                   WHERE gateway='sham' AND link_seq=?""",
                (int(link["link_seq"]),),
            )
            conn.commit()

        history = database.db_get_payment_link_history_by_sequence(
            "sham", int(link["link_seq"])
        )
        self.assertEqual(history["status"], "claimed")
        self.assertEqual(history["claimed_user_id"], 90025)
        self.assertEqual(database.db_count_payment_link_history("sham", "claimed"), 1)

    def test_temporary_payment_expiry_reminder_is_persisted_and_sent_once(self):
        from handlers.payment import cleanup_expired_payment_links

        token_hash = hashlib.sha256(b"temporary-reminder-token").hexdigest()
        database.db_create_temporary_payment_link(
            token_hash, "sham", {"payment_code": "SECRET-CODE"}, 30
        )
        link, status = database.db_claim_temporary_payment_link(token_hash, 90026)
        self.assertEqual(status, "ok")
        deadline = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=8)).isoformat()
        with database.db_lock:
            database.get_db().execute(
                "UPDATE temporary_payment_links SET expires_at=? WHERE token_hash=?",
                (deadline, token_hash),
            )
            database.get_db().commit()
        bot = FakeBot()
        context = SimpleNamespace(bot=bot, application=SimpleNamespace(user_data={}))

        asyncio.run(cleanup_expired_payment_links(context))
        asyncio.run(cleanup_expired_payment_links(context))

        self.assertEqual(len(bot.sent), 1)
        reminder = bot.sent[0][1]["text"]
        self.assertIn("بيانات الاشتراك والدفع", reminder)
        self.assertIn("بتوقيت دمشق", reminder)
        self.assertIn("أكمل الدفع", reminder)
        self.assertEqual(
            database.db_get_temporary_payment_link(token_hash)["expiry_reminder_sent"], 1
        )

    def test_temporary_payment_expiry_edits_original_card_and_scrubs_payment_details(self):
        from handlers.payment import EXPIRED_PAYMENT_TEXT, cleanup_expired_payment_links

        token_hash = hashlib.sha256(b"temporary-expiry-card-token").hexdigest()
        database.db_create_temporary_payment_link(
            token_hash, "sham", {"payment_code": "SECRET-CODE"}, 30
        )
        link, _ = database.db_claim_temporary_payment_link(token_hash, 90027)
        database.db_add_temporary_payment_message(token_hash, 6201)
        expired_at = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)).isoformat()
        with database.db_lock:
            database.get_db().execute(
                "UPDATE temporary_payment_links SET expires_at=? WHERE token_hash=?",
                (expired_at, token_hash),
            )
            database.get_db().commit()
        bot = FakeBot()
        context = SimpleNamespace(bot=bot, application=SimpleNamespace(user_data={}))

        asyncio.run(cleanup_expired_payment_links(context))

        self.assertEqual(len(bot.edited), 1)
        self.assertEqual(bot.edited[0][0:2], (90027, 6201))
        self.assertIn(EXPIRED_PAYMENT_TEXT, bot.edited[0][2])
        self.assertNotIn("SECRET-CODE", bot.edited[0][2])
        self.assertIsNone(bot.edited[0][3]["reply_markup"])
        self.assertEqual(bot.sent, [])
        self.assertEqual(database.db_get_temporary_payment_link(token_hash)["payload_json"], "{}")

    def test_temporary_payment_expiry_sends_fallback_after_card_cannot_be_edited(self):
        from handlers.payment import EXPIRED_PAYMENT_TEXT, cleanup_expired_payment_links

        class CannotEditPaymentBot(FakeBot):
            async def edit_message_text(self, chat_id, message_id, text, **kwargs):
                raise BadRequest("Message to edit not found")

        token_hash = hashlib.sha256(b"temporary-expiry-fallback-token").hexdigest()
        database.db_create_temporary_payment_link(
            token_hash, "sham", {"payment_code": "SECRET-CODE"}, 30
        )
        database.db_claim_temporary_payment_link(token_hash, 90029)
        database.db_add_temporary_payment_message(token_hash, 6203)
        expired_at = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)).isoformat()
        with database.db_lock:
            database.get_db().execute(
                "UPDATE temporary_payment_links SET expires_at=? WHERE token_hash=?",
                (expired_at, token_hash),
            )
            database.get_db().commit()
        bot = CannotEditPaymentBot()
        context = SimpleNamespace(bot=bot, application=SimpleNamespace(user_data={}))

        asyncio.run(cleanup_expired_payment_links(context))

        self.assertEqual(bot.deleted, [(90029, 6203)])
        self.assertEqual(len(bot.sent), 1)
        self.assertIn(EXPIRED_PAYMENT_TEXT, bot.sent[0][1]["text"])
        self.assertNotIn("SECRET-CODE", bot.sent[0][1]["text"])

    def test_submitted_temporary_payment_expiry_card_stays_under_review(self):
        from handlers.payment import PAYMENT_UNDER_REVIEW_TEXT, cleanup_expired_payment_links

        token_hash = hashlib.sha256(b"temporary-submitted-expiry-token").hexdigest()
        database.db_create_temporary_payment_link(
            token_hash, "sham", {"payment_code": "SECRET-CODE"}, 30
        )
        database.db_claim_temporary_payment_link(token_hash, 90028)
        database.db_add_temporary_payment_message(token_hash, 6202)
        expired_at = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)).isoformat()
        with database.db_lock:
            database.get_db().execute(
                "UPDATE temporary_payment_links SET expires_at=?,status='submitted',payment_id=99 WHERE token_hash=?",
                (expired_at, token_hash),
            )
            database.get_db().commit()
        bot = FakeBot()
        context = SimpleNamespace(bot=bot, application=SimpleNamespace(user_data={}))

        asyncio.run(cleanup_expired_payment_links(context))

        self.assertEqual(len(bot.edited), 1)
        self.assertIn(PAYMENT_UNDER_REVIEW_TEXT, bot.edited[0][2])
        self.assertNotIn("انتهى", bot.edited[0][2])
        self.assertIsNone(bot.edited[0][3]["reply_markup"])

    def test_custom_maintenance_reply_preserves_telegram_entities(self):
        entities = [
            {"type": "bold", "offset": 0, "length": 5},
            {"type": "italic", "offset": 6, "length": 4},
        ]
        database.db_set_maintenance_reply("عريض مائل", entities)
        self.assertEqual(
            database.db_get_maintenance_reply(),
            {"text": "عريض مائل", "entities": entities},
        )
        database.db_reset_maintenance_reply()
        self.assertEqual(
            database.db_get_maintenance_reply()["text"],
            database.DEFAULT_MAINTENANCE_REPLY,
        )

    def test_inactive_maintenance_notice_preserves_entities_and_resets_to_default(self):
        self.assertEqual(
            database.db_get_inactive_maintenance_message(),
            {"text": database.DEFAULT_INACTIVE_MAINTENANCE_MESSAGE, "entities": []},
        )
        entities = [
            {"type": "bold", "offset": 0, "length": 4},
            {"type": "text_link", "offset": 0, "length": 4, "url": "https://example.com"},
        ]
        database.db_set_inactive_maintenance_message("تواصل", entities)
        self.assertEqual(
            database.db_get_inactive_maintenance_message(),
            {"text": "تواصل", "entities": entities},
        )
        database.db_reset_inactive_maintenance_message()
        self.assertEqual(
            database.db_get_inactive_maintenance_message()["text"],
            database.DEFAULT_INACTIVE_MAINTENANCE_MESSAGE,
        )

    def test_activity_touch_does_not_register_unknown_users(self):
        user = FakeUser(90004, first_name="Active_User")
        database.db_touch_user_activity(user)
        self.assertFalse(database.db_user_exists(user.id))
        self._add_test_user(user.id)
        before = database.db_get_user_last_activity(user.id)["last_seen"]
        database.db_touch_user_activity(user)
        after = database.db_get_user_last_activity(user.id)["last_seen"]
        self.assertGreaterEqual(after, before)

    def test_inactive_access_request_can_be_reopened_after_prior_approval(self):
        user = FakeUser(90005, first_name="Returning_User")
        last_active = "2020-01-01T00:00:00+00:00"
        self.assertTrue(database.db_add_maintenance_access_request(
            user, request_type="inactive", last_active_at=last_active
        ))
        request = database.db_list_maintenance_access_requests("pending")[0]
        self.assertEqual(request["request_type"], "inactive")
        self.assertEqual(request["last_active_at"], last_active)
        self.assertFalse(database.db_add_maintenance_access_request(
            user, request_type="inactive", last_active_at=last_active
        ))
        self.assertIsNotNone(database.db_decide_maintenance_access(user.id, 777, True))
        self.assertTrue(database.db_add_maintenance_access_request(
            user, request_type="inactive", last_active_at=last_active
        ))
        self.assertEqual(
            database.db_list_maintenance_access_requests("pending")[0]["request_type"],
            "inactive",
        )

    def test_maintenance_access_request_queue_and_approval(self):
        user = FakeUser(90002, first_name="Queue_User", username="queueuser")
        self.assertTrue(database.db_add_maintenance_access_request(user, "+15550001111"))
        self.assertFalse(database.db_add_maintenance_access_request(user))
        pending = database.db_list_maintenance_access_requests()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["phone"], "+15550001111")
        self.assertFalse(database.db_user_exists(user.id))

        approval_entities = [{"type": "bold", "offset": 0, "length": 4}]
        database.db_set_access_granted_message("مسموح", approval_entities)
        self.assertEqual(
            database.db_get_access_granted_message(),
            {"text": "مسموح", "entities": approval_entities},
        )
        request = database.db_decide_maintenance_access(user.id, 777, True)
        self.assertEqual(request["user_id"], user.id)
        self.assertTrue(database.db_user_exists(user.id))
        self.assertEqual(database.db_list_maintenance_access_requests(), [])
        self.assertEqual(database.db_list_maintenance_access_requests("allowed")[0]["status"], "allowed")

    def test_vip_details_config_accepts_pretty_lines_without_changing_text(self):
        raw_config = json.loads(Path(config.CONFIG_FILE).read_text(encoding="utf-8"))
        detail_lines = raw_config["SUBSCRIPTIONS"]["VIP"]["details"]
        self.assertIsInstance(detail_lines, list)
        expected_text = "\n".join(detail_lines)
        self.assertEqual(config.SUBS["VIP"]["details"], expected_text)
        self.assertEqual(config.load_config()["SUBSCRIPTIONS"]["VIP"]["details"], expected_text)

        with tempfile.TemporaryDirectory() as temp_dir:
            legacy_path = Path(temp_dir) / "config.json"
            legacy_path.write_text(
                json.dumps(
                    {"SUBSCRIPTIONS": {"VIP": {"details": "سطر أول\nسطر ثان"}}},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            with patch.object(config, "CONFIG_FILE", legacy_path):
                legacy_config = config.load_config()
        self.assertEqual(legacy_config["SUBSCRIPTIONS"]["VIP"]["details"], "سطر أول\nسطر ثان")

    def test_individual_channel_prices_use_the_correct_currency_fields(self):
        from handlers import individual_channels

        channels = config.load_single_private_channels()
        self.assertEqual(len(channels), 25)
        for channel in channels:
            with self.subTest(channel=channel["id"]):
                expected_syp = f"{float(channel['price_syp'] or 0):g}"
                expected_usd = f"{float(channel['price_usd'] or 0):g}"
                self.assertEqual(
                    individual_channels._format_amount(channel, "sham_syp"),
                    (expected_syp, "SYP"),
                )
                self.assertEqual(
                    individual_channels._format_amount(channel, "sham_usd"),
                    (expected_usd, "USD"),
                )

    def test_individual_channel_pricing_supports_uniform_and_per_channel_modes(self):
        channel_rows = [
            {"id": "sc01", "name": "الأولى", "url": "https://t.me/first", "price_syp": 100, "price_usd": 1, "price_stars": 10},
            {"id": "sc02", "name": "الثانية", "url": "https://t.me/second", "price_syp": 200, "price_usd": 2, "price_stars": 20},
        ]
        shared_prices = {"price_syp": 900, "price_usd": 9, "price_stars": 90}

        with tempfile.TemporaryDirectory() as temp_dir:
            channels_file = Path(temp_dir) / "channels.json"
            for mode, expected_prices in (
                ("uniform", [shared_prices, shared_prices]),
                (
                    "per_channel",
                    [
                        {"price_syp": 100, "price_usd": 1, "price_stars": 10},
                        {"price_syp": 200, "price_usd": 2, "price_stars": 20},
                    ],
                ),
            ):
                channels_file.write_text(
                    json.dumps(
                        {
                            "single_private_channels": channel_rows,
                            "individual_subscription": {
                                "pricing": {"mode": mode, **shared_prices}
                            },
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                with patch.object(config, "CHANNELS_FILE", channels_file):
                    channels = config.load_single_private_channels()

                actual_prices = [
                    {
                        key: int(channel[key])
                        for key in ("price_syp", "price_usd", "price_stars")
                    }
                    for channel in channels
                ]
                self.assertEqual(actual_prices, expected_prices)

    def test_individual_channel_menu_matches_vip_button_style_and_three_column_layout(self):
        from handlers import individual_channels

        _, markup = individual_channels.individual_channel_menu()
        rows = markup.inline_keyboard[:-1]
        buttons = [button for row in rows for button in row]
        self.assertEqual(len(buttons), 25)
        self.assertTrue(all(button.style == "danger" for button in buttons))
        self.assertEqual([len(row) for row in rows], [3] * 8 + [1])

    def test_individual_order_is_pending_without_changing_vip_or_broadcast_rules(self):
        self._add_test_user(8101)
        self.assertTrue(database.db_is_broadcast_target(8101))
        order_id, status = database.db_create_individual_channel_order(
            8101, "sc01", "قناة اختبار", "sham_syp", "100000", "SYP"
        )
        self.assertEqual(status, "created")
        self.assertIsNotNone(order_id)
        self.assertFalse(database.db_has_active_individual_channel_entitlement(8101))
        self.assertTrue(database.db_is_broadcast_target(8101))
        denied, _, decision = database.db_decide_individual_channel_order(order_id, 777, True, 30)
        self.assertFalse(denied)
        self.assertEqual(decision, "instructions_required")
        self.assertTrue(database.db_set_individual_channel_instructions(order_id, 777, "تعليمات الدفع"))
        denied, _, decision = database.db_decide_individual_channel_order(order_id, 777, True, 30)
        self.assertFalse(denied)
        self.assertEqual(decision, "payment_proof_required")
        with database.db_lock:
            vip = database.get_db().execute(
                "SELECT sub_status,sub_type FROM users WHERE user_id=8101"
            ).fetchone()
            self.assertEqual(database.get_db().execute(
                "SELECT COUNT(*) FROM subscriptions WHERE user_id=8101"
            ).fetchone()[0], 0)
        self.assertEqual((vip["sub_status"], vip["sub_type"]), ("none", ""))

    def test_individual_payment_details_persist_until_changed(self):
        self.assertEqual(database.db_get_individual_channel_payment_details("sham_syp"), "")
        self.assertTrue(
            database.db_set_individual_channel_payment_details(
                "sham_syp", "رقم التحويل: 12345", 777
            )
        )
        self.assertEqual(
            database.db_get_individual_channel_payment_details("sham_syp"),
            "رقم التحويل: 12345",
        )
        self.assertTrue(
            database.db_set_individual_channel_payment_details(
                "sham_syp", "رقم التحويل الجديد: 67890", 777
            )
        )
        self.assertEqual(
            database.db_get_individual_channel_payment_details("sham_syp"),
            "رقم التحويل الجديد: 67890",
        )
        self.assertTrue(database.db_clear_individual_channel_payment_details("sham_syp"))
        self.assertEqual(database.db_get_individual_channel_payment_details("sham_syp"), "")

    def test_individual_auto_payment_can_be_toggled_from_admin_panel(self):
        from handlers import individual_channels

        self.assertFalse(database.db_get_individual_auto_payment_enabled())
        _, markup = individual_channels.individual_payment_settings_view()
        toggle = next(
            button
            for row in markup.inline_keyboard
            for button in row
            if button.callback_data == "adm_ich:auto_payment"
        )
        self.assertIn("موقوف", toggle.text)
        context = SimpleNamespace(user_data={})
        update = SimpleNamespace(effective_user=FakeUser(777))

        query = FakeQuery(toggle.callback_data)
        update.callback_query = query
        self.assertTrue(
            asyncio.run(individual_channels.handle_individual_admin_callback(update, context))
        )
        self.assertTrue(database.db_get_individual_auto_payment_enabled())
        updated_buttons = [
            button
            for row in query.edits[0][1]["reply_markup"].inline_keyboard
            for button in row
        ]
        updated_toggle = next(
            button for button in updated_buttons if button.callback_data == "adm_ich:auto_payment"
        )
        self.assertIn("مفعّل", updated_toggle.text)

        query = FakeQuery(toggle.callback_data)
        update.callback_query = query
        asyncio.run(individual_channels.handle_individual_admin_callback(update, context))
        self.assertFalse(database.db_get_individual_auto_payment_enabled())

    def test_individual_subscription_lock_can_be_toggled_from_admin_settings(self):
        from handlers import individual_channels

        self.assertFalse(database.db_get_individual_subscription_locked())
        _, markup = individual_channels.individual_payment_settings_view()
        callbacks = {
            button.callback_data
            for row in markup.inline_keyboard
            for button in row
        }
        self.assertIn("adm_ich:orders", callbacks)
        self.assertIn("adm_section:settings", callbacks)
        toggle = next(
            button
            for row in markup.inline_keyboard
            for button in row
            if button.callback_data == "adm_ich:subscription_lock"
        )
        self.assertIn("مفتوحة", toggle.text)
        context = SimpleNamespace(user_data={})

        async def invoke_toggle():
            query = FakeQuery("adm_ich:subscription_lock")
            update = SimpleNamespace(effective_user=FakeUser(777), callback_query=query)
            await individual_channels.handle_individual_admin_callback(update, context)
            return query

        opened_query = asyncio.run(invoke_toggle())
        self.assertTrue(database.db_get_individual_subscription_locked())
        updated_lock_button = next(
            button
            for row in opened_query.edits[0][1]["reply_markup"].inline_keyboard
            for button in row
            if button.callback_data == "adm_ich:subscription_lock"
        )
        self.assertIn(
            "مغلقة",
            updated_lock_button.text,
        )

        asyncio.run(invoke_toggle())
        self.assertFalse(database.db_get_individual_subscription_locked())

    def test_individual_subscription_lock_blocks_direct_links_callbacks_and_order_creation(self):
        from handlers import individual_channels

        user = FakeUser(8190)
        database.db_upsert_user(user)
        self.assertTrue(database.db_set_individual_subscription_locked(True))
        message = FakeMessage()
        update = SimpleNamespace(
            effective_user=user,
            message=message,
            effective_message=message,
            callback_query=None,
        )
        context = SimpleNamespace(user_data={}, args=["individual_channels"])

        asyncio.run(main.cmd_start(update, context))

        self.assertIn("متوقف حاليًا", message.replies[0][0])
        callbacks = [
            button.callback_data
            for row in message.replies[0][1]["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertEqual(callbacks, ["private_channels"])

        query = FakeQuery("ich:channel:sc01")
        callback_update = SimpleNamespace(effective_user=user, callback_query=query)
        self.assertTrue(
            asyncio.run(
                individual_channels.handle_individual_channel_callback(
                    callback_update, SimpleNamespace(user_data={}), "ich:channel:sc01"
                )
            )
        )
        self.assertIn("متوقف حاليًا", query.edits[0][0])
        self.assertEqual(
            database.db_create_individual_channel_order(
                user.id, "sc01", "قناة اختبار", "sham_syp", "1000", "SYP"
            ),
            (None, "locked"),
        )
        self.assertEqual(database.db_list_individual_channel_orders(), [])

    def test_saved_individual_payment_details_wait_for_admin_to_send(self):
        self._add_test_user(8104)
        database.db_set_individual_channel_payment_details(
            "sham_syp", "رقم التحويل: 123456789", 777
        )
        from handlers import individual_channels

        query = FakeQuery("ich:confirm:sc01:sham_syp")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(8104))
        bot = FakeBot()
        context = SimpleNamespace(bot=bot, user_data={})
        channel = {
            "id": "sc01",
            "name": "قناة اختبار",
            "price_syp": 5000,
            "price_usd": 5,
            "price_stars": 100,
        }
        with (
            patch.object(individual_channels, "ADMIN_IDS", [777]),
            patch.object(individual_channels, "_channel", return_value=channel),
            patch.object(
                individual_channels,
                "load_individual_subscription_settings",
                return_value={"payment_methods": {"sham_syp": True}, "duration_days": 30},
            ),
        ):
            asyncio.run(
                individual_channels.handle_individual_channel_callback(
                    update, context, "ich:confirm:sc01:sham_syp"
                )
            )
            order = database.db_get_individual_channel_order(1)
            self.assertEqual(order["status"], "pending")
            self.assertEqual(order["payment_instructions"], "")
            self.assertEqual(len(bot.sent), 1)
            self.assertEqual(bot.sent[0][0], 777)
            self.assertIn("يرجى متابعة رسائل البوت لإكمال الدفع", query.edits[0][0])
            self.assertNotIn("تلقائيًا", query.edits[0][0])
            self.assertNotIn("بعد مراجعة الأدمن", query.edits[0][0])

            admin_query = FakeQuery("adm_ich:send:1")
            admin_update = SimpleNamespace(
                callback_query=admin_query, effective_user=FakeUser(777)
            )
            asyncio.run(
                individual_channels.handle_individual_admin_callback(admin_update, context)
            )
            choices = admin_query.edits[0][1]["reply_markup"].inline_keyboard
            self.assertEqual(choices[0][0].callback_data, "adm_ich:send_saved:1")
            self.assertEqual(choices[1][0].callback_data, "adm_ich:send_manual:1")
            self.assertEqual(len(bot.sent), 1)

            admin_query = FakeQuery("adm_ich:send_saved:1")
            admin_update.callback_query = admin_query
            asyncio.run(
                individual_channels.handle_individual_admin_callback(admin_update, context)
            )

        order = database.db_get_individual_channel_order(1)
        self.assertEqual(order["status"], "instructions_sent")
        self.assertEqual(order["payment_instructions"], "رقم التحويل: 123456789")
        self.assertEqual(bot.sent[1][0], 8104)
        self.assertIn("<code>123456789</code>", bot.sent[1][1]["text"])
        self.assertEqual(
            bot.sent[1][1]["reply_markup"].inline_keyboard[0][0].callback_data,
            "ich:proof:1",
        )
        self.assertIn("أُرسلت بيانات الدفع المحفوظة", admin_query.edits[0][0])

    def test_auto_individual_payment_sends_details_and_notifies_admin(self):
        from handlers import individual_channels

        user_id = 8115
        self._add_test_user(user_id)
        database.db_set_individual_channel_payment_details(
            "sham_syp", "رقم التحويل: 7654321", 777
        )
        database.db_set_individual_auto_payment_enabled(True)
        query = FakeQuery("ich:confirm:sc01:sham_syp")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(user_id))
        bot = FakeBot()
        context = SimpleNamespace(bot=bot, user_data={})
        channel = {
            "id": "sc01",
            "name": "قناة اختبار",
            "price_syp": 5000,
            "price_usd": 5,
            "price_stars": 100,
        }
        with (
            patch.object(individual_channels, "ADMIN_IDS", [777]),
            patch.object(individual_channels, "_channel", return_value=channel),
            patch.object(
                individual_channels,
                "load_individual_subscription_settings",
                return_value={"payment_methods": {"sham_syp": True}, "duration_days": 30},
            ),
        ):
            asyncio.run(
                individual_channels.handle_individual_channel_callback(
                    update, context, "ich:confirm:sc01:sham_syp"
                )
            )

        order = database.db_get_individual_channel_order(1)
        self.assertEqual(order["status"], "instructions_sent")
        self.assertEqual(order["payment_instructions"], "رقم التحويل: 7654321")
        self.assertEqual(order["decided_by"], 0)
        approved, _, decision = database.db_decide_individual_channel_order(
            1, 777, True, 30
        )
        self.assertFalse(approved)
        self.assertEqual(decision, "payment_proof_required")
        self.assertIn("يرجى متابعة رسائل البوت لإكمال الدفع", query.edits[0][0])
        self.assertNotIn("تلقائيًا", query.edits[0][0])
        user_messages = [entry for entry in bot.sent if entry[0] == user_id]
        admin_messages = [entry for entry in bot.sent if entry[0] == 777]
        self.assertEqual(len(user_messages), 1)
        self.assertIn("7654321", user_messages[0][1]["text"])
        auto_notice = next(entry[1]["text"] for entry in admin_messages if "تم إرسال بيانات الدفع تلقائيًا" in entry[1]["text"])
        self.assertIn("7654321", auto_notice)
        self.assertIn("بانتظار الدفع", auto_notice)
        self.assertIn("قناة اختبار", auto_notice)
        self.assertIn(str(user_id), auto_notice)
        self.assertFalse(
            any(
                button.callback_data.startswith("adm_ich:send:")
                for row in admin_messages[0][1]["reply_markup"].inline_keyboard
                for button in row
            )
        )
        deadline = order["payment_deadline_at"]
        duplicate_id, status = database.db_create_individual_channel_order(
            user_id, "sc02", "قناة ثانية", "sham_syp", "5000", "SYP"
        )
        self.assertEqual((duplicate_id, status), (1, "cooldown"))
        self.assertEqual(
            database.db_get_individual_channel_order(1)["payment_deadline_at"], deadline
        )

    def test_auto_individual_payment_falls_back_when_data_is_missing(self):
        from handlers import individual_channels

        user_id = 8116
        self._add_test_user(user_id)
        database.db_set_individual_auto_payment_enabled(True)
        query = FakeQuery("ich:confirm:sc01:sham_syp")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(user_id))
        bot = FakeBot()
        context = SimpleNamespace(bot=bot, user_data={})
        channel = {
            "id": "sc01",
            "name": "قناة اختبار",
            "price_syp": 5000,
            "price_usd": 5,
            "price_stars": 100,
        }
        with (
            patch.object(individual_channels, "ADMIN_IDS", [777]),
            patch.object(individual_channels, "_channel", return_value=channel),
            patch.object(
                individual_channels,
                "load_individual_subscription_settings",
                return_value={"payment_methods": {"sham_syp": True}, "duration_days": 30},
            ),
        ):
            asyncio.run(
                individual_channels.handle_individual_channel_callback(
                    update, context, "ich:confirm:sc01:sham_syp"
                )
            )

        order = database.db_get_individual_channel_order(1)
        self.assertEqual(order["status"], "pending")
        self.assertEqual(order["payment_instructions"], "")
        self.assertEqual([entry[0] for entry in bot.sent], [777])
        self.assertIn("لم يتم الإرسال التلقائي", bot.sent[0][1]["text"])
        self.assertIn("أرسل البيانات يدويًا", bot.sent[0][1]["text"])
        self.assertEqual(
            bot.sent[0][1]["reply_markup"].inline_keyboard[0][0].callback_data,
            "adm_ich:send:1",
        )
        self.assertIn("يرجى متابعة رسائل البوت لإكمال الدفع", query.edits[0][0])
        self.assertNotIn("تلقائيًا", query.edits[0][0])

    def test_auto_individual_payment_failure_keeps_admin_manual_fallback_and_cooldown(self):
        from handlers import individual_channels

        user_id = 8117
        self._add_test_user(user_id)
        database.db_set_individual_channel_payment_details(
            "sham_syp", "رقم التحويل: 9988776", 777
        )
        database.db_set_individual_auto_payment_enabled(True)
        query = FakeQuery("ich:confirm:sc01:sham_syp")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(user_id))
        bot = FakeBot(forbidden_ids={user_id})
        context = SimpleNamespace(bot=bot, user_data={})
        channel = {
            "id": "sc01",
            "name": "قناة اختبار",
            "price_syp": 5000,
            "price_usd": 5,
            "price_stars": 100,
        }
        with (
            patch.object(individual_channels, "ADMIN_IDS", [777]),
            patch.object(individual_channels, "_channel", return_value=channel),
            patch.object(
                individual_channels,
                "load_individual_subscription_settings",
                return_value={"payment_methods": {"sham_syp": True}, "duration_days": 30},
            ),
        ):
            asyncio.run(
                individual_channels.handle_individual_channel_callback(
                    update, context, "ich:confirm:sc01:sham_syp"
                )
            )

        order = database.db_get_individual_channel_order(1)
        self.assertEqual(order["status"], "pending")
        self.assertEqual(order["payment_deadline_at"], "")
        admin_notice = next(entry[1] for entry in bot.sent if entry[0] == 777)
        self.assertIn("تعذر إرسال البيانات", admin_notice["text"])
        self.assertEqual(
            admin_notice["reply_markup"].inline_keyboard[0][0].callback_data,
            "adm_ich:send:1",
        )
        self.assertIn(user_id, bot.forbidden_ids)
        duplicate_id, status = database.db_create_individual_channel_order(
            user_id, "sc02", "قناة ثانية", "sham_syp", "5000", "SYP"
        )
        self.assertEqual((duplicate_id, status), (1, "cooldown"))

    def test_individual_card_checkout_url_is_sent_as_a_button(self):
        from handlers import individual_channels

        self._add_test_user(8108)
        order_id, _ = database.db_create_individual_channel_order(
            8108, "sc01", "قناة اختبار", "card", "10", "USD"
        )
        order = database.db_get_individual_channel_order(order_id)
        checkout_url = "https://pay.example.test/checkout/abc?ref=one"
        bot = FakeBot()
        context = SimpleNamespace(bot=bot, user_data={})

        sent = asyncio.run(
            individual_channels._send_order_instructions(
                context, order, 777, checkout_url
            )
        )

        self.assertTrue(sent)
        message = bot.sent[0][1]
        rows = message["reply_markup"].inline_keyboard
        self.assertEqual(rows[0][0].url, checkout_url)
        self.assertEqual(rows[1][0].callback_data, f"ich:proof:{order_id}")
        self.assertNotIn(checkout_url, message["text"])
        self.assertIn("أكمل الدفع عبر الزر أدناه", message["text"])

    def test_individual_payment_deadline_is_formatted_in_damascus_time(self):
        from zoneinfo import ZoneInfo

        from handlers import individual_channels

        deadline = datetime.datetime(2026, 12, 19, 12, 0, tzinfo=datetime.timezone.utc)
        label = individual_channels._deadline_label(
            {"payment_deadline_at": deadline.isoformat()}
        )
        expected_local = deadline.astimezone(ZoneInfo("Asia/Damascus")).strftime(
            "%Y-%m-%d %H:%M"
        )
        self.assertEqual(label, f"{expected_local} (بتوقيت دمشق)")
        self.assertNotIn("UTC", label)

    def test_individual_payment_timeout_is_configurable_from_admin_panel(self):
        from handlers import individual_channels

        _, markup = individual_channels.individual_payment_settings_view()
        self.assertIn(
            "adm_ich:timeout",
            [button.callback_data for row in markup.inline_keyboard for button in row],
        )
        query = FakeQuery("adm_ich:timeout")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(777))
        context = SimpleNamespace(user_data={})
        self.assertTrue(
            asyncio.run(individual_channels.handle_individual_admin_callback(update, context))
        )
        self.assertEqual(context.user_data["admin_action"]["kind"], "individual_payment_timeout")

        message = FakeMessage()
        admin_update = SimpleNamespace(message=message, effective_user=FakeUser(777))
        self.assertTrue(
            asyncio.run(individual_channels.handle_individual_admin_text(admin_update, context, "45"))
        )
        self.assertEqual(database.db_get_individual_payment_timeout_minutes(), 45)
        self.assertIn("45 دقيقة", message.replies[0][0])
        self.assertFalse(database.db_set_individual_payment_timeout_minutes(0))
        self.assertFalse(database.db_set_individual_payment_timeout_minutes(10081))

    def test_individual_payment_deadline_starts_when_instructions_are_sent(self):
        from handlers import individual_channels

        user_id = 8109
        self._add_test_user(user_id)
        order_id, status = database.db_create_individual_channel_order(
            user_id, "sc01", "قناة المهلة", "sham_syp", "5000", "SYP"
        )
        self.assertEqual(status, "created")
        order = database.db_get_individual_channel_order(order_id)
        self.assertEqual(order["payment_deadline_at"], "")
        started_before_send = datetime.datetime.now(datetime.timezone.utc)
        bot = FakeBot()
        sent = asyncio.run(
            individual_channels._send_order_instructions(
                SimpleNamespace(bot=bot), order, 777, "رقم التحويل: TEST-CODE"
            )
        )
        self.assertTrue(sent)
        updated = database.db_get_individual_channel_order(order_id)
        self.assertEqual(updated["status"], "instructions_sent")
        deadline = datetime.datetime.fromisoformat(updated["payment_deadline_at"])
        remaining = (deadline - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
        self.assertGreater(remaining, 59 * 60)
        self.assertLessEqual(remaining, 60 * 60)
        self.assertGreater(deadline, started_before_send)
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("مهلة الدفع حتى", bot.sent[0][1]["text"])

    def test_individual_payment_send_failure_leaves_order_pending_without_started_deadline(self):
        from handlers import individual_channels

        user_id = 8108
        self._add_test_user(user_id)
        order_id, _ = database.db_create_individual_channel_order(
            user_id, "sc01", "قناة المهلة", "sham_syp", "5000", "SYP"
        )
        bot = FakeBot(forbidden_ids={user_id})
        sent = asyncio.run(
            individual_channels._send_order_instructions(
                SimpleNamespace(bot=bot), database.db_get_individual_channel_order(order_id),
                777, "رقم التحويل: TEST-CODE",
            )
        )
        order = database.db_get_individual_channel_order(order_id)
        self.assertFalse(sent)
        self.assertEqual(order["status"], "pending")
        self.assertEqual(order["payment_deadline_at"], "")

    def test_individual_payment_reminder_is_sent_once_and_proof_suppresses_it(self):
        from handlers import individual_channels

        unpaid_user, paid_user = 8106, 8107
        self._add_test_user(unpaid_user)
        self._add_test_user(paid_user)
        unpaid_id, _ = database.db_create_individual_channel_order(
            unpaid_user, "sc01", "قناة تنبيه", "sham_syp", "5000", "SYP"
        )
        paid_id, _ = database.db_create_individual_channel_order(
            paid_user, "sc02", "قناة مدفوعة", "crypto", "10", "USD"
        )
        self.assertTrue(database.db_set_individual_channel_instructions(unpaid_id, 777, "PAY-1"))
        self.assertTrue(database.db_set_individual_channel_instructions(paid_id, 777, "PAY-2"))
        deadline = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=8)).isoformat()
        with database.db_lock:
            conn = database.get_db()
            conn.execute(
                "UPDATE individual_channel_orders SET payment_deadline_at=? WHERE id IN (?,?)",
                (deadline, unpaid_id, paid_id),
            )
            conn.commit()
        self.assertTrue(database.db_set_individual_channel_payment_proof(paid_id, paid_user, "reference", "TX-OK"))
        bot = FakeBot()
        context = SimpleNamespace(bot=bot, application=SimpleNamespace(user_data={}))

        asyncio.run(individual_channels.cleanup_expired_individual_channel_orders_job(context))
        asyncio.run(individual_channels.cleanup_expired_individual_channel_orders_job(context))

        self.assertEqual(len(bot.sent), 1)
        reminder = bot.sent[0][1]["text"]
        self.assertIn("قناة تنبيه", reminder)
        self.assertIn("بتوقيت دمشق", reminder)
        self.assertIn("أكمل الدفع وأرسل إثباتك", reminder)
        self.assertEqual(database.db_get_individual_channel_order(unpaid_id)["expiry_reminder_sent"], 1)
        self.assertEqual(database.db_get_individual_channel_order(paid_id)["expiry_reminder_sent"], 0)
        self.assertEqual(database.db_get_individual_channel_order(paid_id)["status"], "instructions_sent")

    def test_individual_payment_timeout_blocks_second_open_order_and_expires_old_data(self):
        self._add_test_user(8110)
        self.assertTrue(database.db_set_individual_payment_timeout_minutes(30))
        first_order_id, status = database.db_create_individual_channel_order(
            8110, "sc01", "قناة أولى", "sham_syp", "5000", "SYP"
        )
        self.assertEqual(status, "created")
        first_order = database.db_get_individual_channel_order(first_order_id)
        self.assertEqual(first_order["payment_deadline_at"], "")
        self.assertTrue(
            database.db_set_individual_channel_instructions(
                first_order_id, 777, "بيانات الدفع الأولى"
            )
        )
        first_order = database.db_get_individual_channel_order(first_order_id)
        remaining = (
            datetime.datetime.fromisoformat(first_order["payment_deadline_at"])
            - datetime.datetime.now(datetime.timezone.utc)
        ).total_seconds()
        self.assertGreater(remaining, 29 * 60)
        self.assertLessEqual(remaining, 30 * 60)

        self.assertTrue(database.db_set_individual_payment_timeout_minutes(7))
        duplicate_id, status = database.db_create_individual_channel_order(
            8110, "sc02", "قناة ثانية", "crypto", "10", "USD"
        )
        self.assertEqual((duplicate_id, status), (first_order_id, "cooldown"))
        self.assertEqual(
            database.db_get_individual_channel_order(first_order_id)["payment_deadline_at"],
            first_order["payment_deadline_at"],
        )

        past = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)).isoformat()
        with database.db_lock:
            database.get_db().execute(
                """UPDATE individual_channel_orders
                   SET status='instructions_sent',payment_instructions='بيانات دفع سرية',
                       payment_deadline_at=? WHERE id=?""",
                (past, first_order_id),
            )
            database.get_db().commit()
        second_order_id, status = database.db_create_individual_channel_order(
            8110, "sc02", "قناة ثانية", "crypto", "10", "USD"
        )
        self.assertEqual(status, "created")
        expired = database.db_get_individual_channel_order(first_order_id)
        self.assertEqual(expired["status"], "expired")
        self.assertEqual(expired["payment_instructions"], "")
        self.assertFalse(
            database.db_set_individual_channel_payment_proof(
                first_order_id, 8110, "reference", "LATE-TX"
            )
        )
        new_order = database.db_get_individual_channel_order(second_order_id)
        self.assertEqual(new_order["payment_deadline_at"], "")
        self.assertTrue(
            database.db_set_individual_channel_instructions(
                second_order_id, 777, "بيانات الدفع الجديدة"
            )
        )
        new_order = database.db_get_individual_channel_order(second_order_id)
        new_remaining = (
            datetime.datetime.fromisoformat(new_order["payment_deadline_at"])
            - datetime.datetime.now(datetime.timezone.utc)
        ).total_seconds()
        self.assertLessEqual(new_remaining, 7 * 60)

    def test_second_individual_order_shows_visible_waiting_for_admin_message(self):
        from handlers import individual_channels

        user_id = 8114
        self._add_test_user(user_id)
        first_order_id, status = database.db_create_individual_channel_order(
            user_id, "sc01", "قناة أولى", "sham_syp", "5000", "SYP"
        )
        self.assertEqual(status, "created")
        self.assertEqual(
            database.db_get_individual_channel_order(first_order_id)["status"], "pending"
        )

        query = FakeQuery("ich:confirm:sc02:sham_syp")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(user_id))
        context = SimpleNamespace(bot=FakeBot(), user_data={})
        channel = {
            "id": "sc02",
            "name": "قناة ثانية",
            "price_syp": 5000,
            "price_usd": 10,
            "price_stars": 100,
        }
        with (
            patch.object(individual_channels, "_channel", return_value=channel),
            patch.object(
                individual_channels,
                "load_individual_subscription_settings",
                return_value={"payment_methods": {"sham_syp": True}, "duration_days": 30},
            ),
        ):
            asyncio.run(
                individual_channels.handle_individual_channel_callback(
                    update, context, "ich:confirm:sc02:sham_syp"
                )
            )

        self.assertEqual(len(query.answers), 1)
        response = query.edits[0][0]
        self.assertIn("لم يتم إنشاء طلب جديد", response)
        self.assertIn("بانتظار المعالجة", response)
        self.assertIn(f"#{first_order_id}", response)
        buttons = query.edits[0][1]["reply_markup"].inline_keyboard
        self.assertEqual(buttons[0][0].callback_data, "ich:list")
        self.assertEqual(len(database.db_list_individual_channel_orders()), 1)

    def test_expired_individual_order_clears_payment_data_and_edits_tracked_messages(self):
        from handlers import individual_channels

        self._add_test_user(8111)
        order_id, _ = database.db_create_individual_channel_order(
            8111, "sc01", "قناة اختبار", "sham_syp", "5000", "SYP"
        )
        self.assertTrue(database.db_set_individual_channel_instructions(order_id, 777, "رقم التحويل: SECRET"))
        past = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)).isoformat()
        with database.db_lock:
            database.get_db().execute(
                "UPDATE individual_channel_orders SET payment_deadline_at=? WHERE id=?",
                (past, order_id),
            )
            database.get_db().commit()
        for chat_id, message_id, kind in (
            (8111, 1001, "user_order"),
            (8111, 1002, "payment_instructions"),
            (8111, 1003, "user_proof_prompt"),
            (777, 2001, "admin_order"),
        ):
            database.db_track_individual_channel_order_message(order_id, chat_id, message_id, kind)

        bot = FakeBot()
        application = SimpleNamespace(user_data={8111: {"individual_payment_proof_order_id": order_id}})
        context = SimpleNamespace(bot=bot, application=application)
        asyncio.run(individual_channels.cleanup_expired_individual_channel_orders_job(context))

        expired = database.db_get_individual_channel_order(order_id)
        self.assertEqual(expired["status"], "expired")
        self.assertEqual(expired["payment_instructions"], "")
        self.assertEqual(expired["payment_proof_type"], "")
        self.assertEqual(bot.deleted, [])
        self.assertEqual(
            {(chat_id, message_id) for chat_id, message_id, _, _ in bot.edited},
            {(8111, 1001), (8111, 1002), (8111, 1003), (777, 2001)},
        )
        self.assertTrue(all("انتهت مهلة" in text for _, _, text, _ in bot.edited))
        payment_card = next(text for chat_id, message_id, text, _ in bot.edited if message_id == 1002)
        self.assertNotIn("SECRET", payment_card)
        self.assertIn("يمكنك تقديم طلب جديد", payment_card)
        card_markup = next(kwargs["reply_markup"] for _, message_id, _, kwargs in bot.edited if message_id == 1002)
        self.assertEqual(card_markup.inline_keyboard[0][0].text, "إنشاء طلب جديد")
        self.assertNotIn("individual_payment_proof_order_id", application.user_data[8111])
        self.assertEqual(database.db_list_expired_individual_order_messages(), [])

    def test_expired_payment_message_is_redacted_in_place_even_when_delete_would_fail(self):
        from handlers import individual_channels

        class CannotDeleteBot(FakeBot):
            async def delete_message(self, chat_id, message_id):
                raise BadRequest("message is too old to delete")

        self._add_test_user(8112)
        order_id, _ = database.db_create_individual_channel_order(
            8112, "sc01", "قناة اختبار", "card", "10", "USD"
        )
        database.db_set_individual_channel_instructions(order_id, 777, "https://checkout.example/secret")
        past = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)).isoformat()
        with database.db_lock:
            database.get_db().execute(
                "UPDATE individual_channel_orders SET payment_deadline_at=? WHERE id=?",
                (past, order_id),
            )
            database.get_db().commit()
        database.db_track_individual_channel_order_message(
            order_id, 8112, 3001, "payment_instructions"
        )

        bot = CannotDeleteBot()
        context = SimpleNamespace(bot=bot, application=SimpleNamespace(user_data={}))
        asyncio.run(individual_channels.cleanup_expired_individual_channel_orders_job(context))

        self.assertEqual(len(bot.edited), 1)
        self.assertIn("تمت إزالة تفاصيل الدفع", bot.edited[0][2])
        self.assertNotIn("checkout.example", bot.edited[0][2])
        self.assertEqual(database.db_list_expired_individual_order_messages(), [])

    def test_expired_individual_card_sends_fallback_when_edit_fails(self):
        from handlers import individual_channels

        class CannotEditIndividualBot(FakeBot):
            async def edit_message_text(self, chat_id, message_id, text, **kwargs):
                raise BadRequest("Message to edit not found")

        user_id = 8113
        self._add_test_user(user_id)
        order_id, _ = database.db_create_individual_channel_order(
            user_id, "sc01", "قناة fallback", "card", "10", "USD"
        )
        self.assertTrue(
            database.db_set_individual_channel_instructions(
                order_id, 777, "https://checkout.example/private"
            )
        )
        past = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)).isoformat()
        with database.db_lock:
            database.get_db().execute(
                "UPDATE individual_channel_orders SET payment_deadline_at=? WHERE id=?",
                (past, order_id),
            )
            database.get_db().commit()
        database.db_track_individual_channel_order_message(
            order_id, user_id, 3002, "payment_instructions"
        )
        bot = CannotEditIndividualBot()
        context = SimpleNamespace(bot=bot, application=SimpleNamespace(user_data={}))

        asyncio.run(individual_channels.cleanup_expired_individual_channel_orders_job(context))

        self.assertEqual(bot.deleted, [(user_id, 3002)])
        self.assertEqual(len(bot.sent), 1)
        self.assertNotIn("checkout.example", bot.sent[0][1]["text"])
        self.assertIn("يمكنك تقديم طلب جديد", bot.sent[0][1]["text"])
        self.assertEqual(bot.sent[0][1]["reply_markup"].inline_keyboard[0][0].text, "إنشاء طلب جديد")

    def test_individual_payment_reference_and_pdf_reach_admin_and_gate_approval(self):
        from handlers import individual_channels

        self._add_test_user(8105)
        order_id, _ = database.db_create_individual_channel_order(
            8105, "sc01", "قناة اختبار", "sham_syp", "1600", "SYP"
        )
        database.db_set_individual_channel_instructions(order_id, 777, "تعليمات")
        context = SimpleNamespace(bot=FakeBot(), user_data={"individual_payment_proof_order_id": order_id})
        message = FakeMessage("TX-ABC123")
        message.chat_id = 8105
        message.message_id = 9105
        update = SimpleNamespace(effective_message=message, effective_user=FakeUser(8105))
        with patch.object(individual_channels, "ADMIN_IDS", [777]):
            self.assertTrue(asyncio.run(individual_channels.handle_individual_payment_proof(update, context)))
            order = database.db_get_individual_channel_order(order_id)
            self.assertEqual(order["payment_proof_type"], "reference")
            self.assertEqual(order["payment_proof_value"], "TX-ABC123")
            self.assertEqual(context.bot.sent[0][0], 777)
            self.assertIn("TX-ABC123", context.bot.sent[0][1]["text"])
            approved, _, decision = database.db_decide_individual_channel_order(order_id, 777, True, 30)
            self.assertTrue(approved)
            self.assertEqual(decision, "approved")

        self._add_test_user(8106)
        pdf_order_id, _ = database.db_create_individual_channel_order(
            8106, "sc02", "قناة اختبار ثانية", "sham_usd", "10", "USD"
        )
        database.db_set_individual_channel_instructions(pdf_order_id, 777, "تعليمات")
        pdf_context = SimpleNamespace(
            bot=FakeBot(), user_data={"individual_payment_proof_order_id": pdf_order_id}
        )
        pdf_message = FakeMessage()
        pdf_message.chat_id = 8106
        pdf_message.message_id = 9106
        pdf_message.document = SimpleNamespace(
            file_id="pdf-file-id", file_name="receipt.pdf", mime_type="application/pdf"
        )
        pdf_update = SimpleNamespace(
            effective_message=pdf_message, effective_user=FakeUser(8106)
        )
        with patch.object(individual_channels, "ADMIN_IDS", [777]):
            self.assertTrue(
                asyncio.run(individual_channels.handle_individual_payment_proof(pdf_update, pdf_context))
            )
        self.assertEqual(database.db_get_individual_channel_order(pdf_order_id)["payment_proof_type"], "pdf")
        self.assertEqual(pdf_context.bot.copied, [(777, 8106, 9106)])

        self._add_test_user(8107)
        photo_order_id, _ = database.db_create_individual_channel_order(
            8107, "sc03", "قناة اختبار ثالثة", "crypto", "10", "USD"
        )
        database.db_set_individual_channel_instructions(photo_order_id, 777, "تعليمات")
        photo_context = SimpleNamespace(
            bot=FakeBot(), user_data={"individual_payment_proof_order_id": photo_order_id}
        )
        photo_message = FakeMessage()
        photo_message.chat_id = 8107
        photo_message.message_id = 9107
        photo_message.photo = [SimpleNamespace(file_id="receipt-photo-id")]
        photo_update = SimpleNamespace(
            effective_message=photo_message, effective_user=FakeUser(8107)
        )
        with patch.object(individual_channels, "ADMIN_IDS", [777]):
            self.assertTrue(
                asyncio.run(
                    individual_channels.handle_individual_payment_proof(photo_update, photo_context)
                )
            )
        self.assertEqual(database.db_get_individual_channel_order(photo_order_id)["payment_proof_type"], "photo")
        self.assertEqual(photo_context.bot.copied, [(777, 8107, 9107)])

    def test_individual_approval_grants_only_one_channel_excludes_broadcast_and_blocks_offers(self):
        self._add_test_user(8102)
        order_id, _ = database.db_create_individual_channel_order(
            8102, "sc01", "قناة اختبار", "stars_gift", "5", "STAR_GIFT"
        )
        self.assertTrue(
            database.db_set_individual_channel_instructions(order_id, 777, "أرسل الهدية المحددة.")
        )
        self.assertTrue(
            database.db_set_individual_channel_payment_proof(order_id, 8102, "reference", "GIFT-12345")
        )
        ok, order, result = database.db_decide_individual_channel_order(order_id, 777, True, 30)
        self.assertTrue(ok)
        self.assertEqual(result, "approved")
        self.assertTrue(database.db_has_active_individual_channel_entitlement(8102, "sc01"))
        self.assertFalse(database.db_has_active_individual_channel_entitlement(8102, "sc02"))
        self.assertFalse(database.db_is_broadcast_target(8102))
        self.assertNotIn(8102, database.db_broadcast_targets())
        with database.db_lock:
            self.assertEqual(database.get_db().execute(
                "SELECT COUNT(*) FROM subscriptions WHERE user_id=8102"
            ).fetchone()[0], 0)
        _, _, claim_result = database.db_claim_offer(self._new_offer()[1], 8102)
        self.assertEqual(claim_result, "individual_subscriber")

    def test_expired_individual_entitlement_no_longer_blocks_broadcast_or_offer(self):
        self._add_test_user(8103)
        order_id, _ = database.db_create_individual_channel_order(
            8103, "sc03", "قناة اختبار", "crypto", "5", "USD"
        )
        database.db_set_individual_channel_instructions(order_id, 777, "تعليمات اختبار")
        database.db_set_individual_channel_payment_proof(order_id, 8103, "reference", "REF-12345")
        database.db_decide_individual_channel_order(order_id, 777, True, 30)
        past = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5)).isoformat()
        with database.db_lock:
            database.get_db().execute(
                "UPDATE individual_channel_entitlements SET expires_at=? WHERE user_id=8103",
                (past,),
            )
            database.get_db().commit()
        self.assertFalse(database.db_has_active_individual_channel_entitlement(8103))
        self.assertTrue(database.db_is_broadcast_target(8103))
        _, _, claim_result = database.db_claim_offer(self._new_offer()[1], 8103)
        self.assertEqual(claim_result, "claimed")

    def test_offer_capacity_is_unique_per_user_and_atomic(self):
        offer_id, token_hash = self._new_offer(capacity=2)
        first, first_claim, first_status = database.db_claim_offer(token_hash, 1101)
        repeated_offer, repeated_claim, repeated_status = database.db_claim_offer(token_hash, 1101)
        second_offer, second_claim, second_status = database.db_claim_offer(token_hash, 1102)
        full_offer, full_claim, full_status = database.db_claim_offer(token_hash, 1103)

        self.assertEqual(first_status, "claimed")
        self.assertEqual(repeated_status, "existing")
        self.assertEqual(first_claim["id"], repeated_claim["id"])
        self.assertEqual(second_status, "claimed")
        self.assertEqual(full_status, "sold_out")
        self.assertIsNone(full_claim)
        self.assertEqual(database.db_get_offer(offer_id)["claimed_count"], 2)
        self.assertEqual(second_offer["status"], "sold_out")

    def test_bulk_offer_delete_cascades_and_recomputes_display_numbers(self):
        older_id, _ = self._new_offer()
        deleted_id, deleted_token = self._new_offer()
        newer_id, _ = self._new_offer()
        _, claim, claim_status = database.db_claim_offer(deleted_token, 2201)
        self.assertEqual(claim_status, "claimed")
        payment_id, payment_status = database.db_create_offer_payment(
            deleted_id, claim["id"], 2201, "usdt", "5"
        )
        self.assertIsNotNone(payment_id)
        self.assertEqual(payment_status, "ok")
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with database.db_lock:
            database.get_db().execute(
                """INSERT INTO payment_transactions
                   (normalized_txid,raw_txid,pay_method,amount,currency,source_type,source_id,
                    user_id,status,created_at,updated_at)
                   VALUES (?,?,?,?,?,'offer_payment',?,?,'approved',?,?)""",
                (
                    "delete-test-tx",
                    "delete-test-tx",
                    "usdt",
                    "5",
                    "USD",
                    payment_id,
                    2201,
                    now,
                    now,
                ),
            )
            database.get_db().commit()

        self.assertEqual(database.db_get_offer(older_id)["display_number"], 1)
        self.assertEqual(database.db_get_offer(deleted_id)["display_number"], 2)
        self.assertEqual(database.db_get_offer(newer_id)["display_number"], 3)
        self.assertEqual(database.db_delete_offers([deleted_id, deleted_id, -10], 777), 1)
        self.assertIsNone(database.db_get_offer(deleted_id))
        self.assertEqual(database.db_count_offers(), 2)
        self.assertEqual(database.db_get_offer(older_id)["display_number"], 1)
        self.assertEqual(database.db_get_offer(newer_id)["display_number"], 2)
        with database.db_lock:
            conn = database.get_db()
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM offer_claims WHERE offer_id=?", (deleted_id,)
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM offer_payments WHERE offer_id=?", (deleted_id,)
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM payment_transactions WHERE source_type='offer_payment' AND source_id=?",
                    (payment_id,),
                ).fetchone()[0],
                0,
            )

    def test_offer_delete_admin_flow_selects_reviews_and_confirms(self):
        from handlers.offers import offer_admin_callback

        _, _ = self._new_offer()
        deleted_id, _ = self._new_offer()
        context = SimpleNamespace(user_data={}, bot=FakeBot())

        async def invoke(data):
            query = FakeQuery(data)
            update = SimpleNamespace(effective_user=FakeUser(777), callback_query=query)
            await offer_admin_callback(update, context, data)
            return query

        list_query = asyncio.run(invoke("offer_admin:delete_list:0"))
        first_offer_button = next(
            button
            for row in list_query.edits[0][1]["reply_markup"].inline_keyboard
            for button in row
            if button.callback_data.startswith("offer_admin:delete_toggle:")
        )
        asyncio.run(invoke(first_offer_button.callback_data))
        self.assertEqual(context.user_data["offer_delete_selection"], [deleted_id])

        review_query = asyncio.run(invoke("offer_admin:delete_review:0"))
        self.assertIn("تأكيد الحذف النهائي", review_query.edits[0][0])
        confirm_button = next(
            button
            for row in review_query.edits[0][1]["reply_markup"].inline_keyboard
            for button in row
            if button.callback_data == "offer_admin:delete_confirm"
        )
        confirm_query = asyncio.run(invoke(confirm_button.callback_data))
        self.assertIn("تم حذف 1", confirm_query.edits[0][0])
        self.assertIsNone(database.db_get_offer(deleted_id))
        self.assertNotIn("offer_delete_selection", context.user_data)

    def test_additional_offer_link_token_and_original_link_both_work(self):
        offer_id, original_hash = self._new_offer(capacity=3)
        raw_token = secrets.token_urlsafe(24)
        additional_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        saved_link = database.db_get_or_create_offer_link(offer_id, additional_hash, raw_token)
        self.assertEqual(saved_link["token_value"], raw_token)

        original_offer, original_claim, original_status = database.db_claim_offer(
            original_hash, 1101
        )
        extra_offer, extra_claim, extra_status = database.db_claim_offer(additional_hash, 1102)

        self.assertEqual((original_status, extra_status), ("claimed", "claimed"))
        self.assertEqual(original_offer["id"], offer_id)
        self.assertEqual(extra_offer["id"], offer_id)
        self.assertNotEqual(original_claim["id"], extra_claim["id"])

    def test_offer_link_is_reused_until_explicitly_changed(self):
        offer_id, _ = self._new_offer(capacity=3)
        first_token = secrets.token_urlsafe(24)
        first_hash = hashlib.sha256(first_token.encode("utf-8")).hexdigest()
        first_link = database.db_get_or_create_offer_link(offer_id, first_hash, first_token)
        self.assertEqual(first_link["token_value"], first_token)

        unused_token = secrets.token_urlsafe(24)
        unused_hash = hashlib.sha256(unused_token.encode("utf-8")).hexdigest()
        repeated_link = database.db_get_or_create_offer_link(offer_id, unused_hash, unused_token)
        self.assertEqual(repeated_link["token_value"], first_token)

        replacement_token = secrets.token_urlsafe(24)
        replacement_hash = hashlib.sha256(replacement_token.encode("utf-8")).hexdigest()
        replacement_link = database.db_get_or_create_offer_link(
            offer_id, replacement_hash, replacement_token, force_new=True
        )
        self.assertEqual(replacement_link["token_value"], replacement_token)
        current_link = database.db_get_or_create_offer_link(offer_id, unused_hash, unused_token)
        self.assertEqual(current_link["token_value"], replacement_token)

        self.assertEqual(database.db_claim_offer(first_hash, 1111)[2], "claimed")
        self.assertEqual(database.db_claim_offer(replacement_hash, 1112)[2], "claimed")

    def test_offer_creation_saves_the_initial_fixed_link(self):
        token = secrets.token_urlsafe(24)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        offer_id, _ = database.db_create_offer(
            token_hash,
            "رابط ثابت",
            3,
            self._offer_deadline(60),
            {"usdt": {"price": "5", "wallet_trc20": "T-wallet"}},
            777,
            link_token=token,
        )
        candidate = secrets.token_urlsafe(24)
        candidate_hash = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
        saved = database.db_get_or_create_offer_link(offer_id, candidate_hash, candidate)
        self.assertEqual(saved["token_value"], token)
        self.assertEqual(saved["token_hash"], token_hash)

    def test_legacy_offer_link_hash_table_migrates_for_fixed_link_storage(self):
        with database.db_lock:
            conn = database.get_db()
            conn.execute("DROP INDEX idx_offer_links_current")
            conn.execute("ALTER TABLE offer_links DROP COLUMN token_value")
            conn.execute("ALTER TABLE offer_links DROP COLUMN is_current")
            conn.commit()

        database.init_db()
        with database.db_lock:
            columns = {
                row[1] for row in database.get_db().execute("PRAGMA table_info(offer_links)")
            }
        self.assertIn("token_value", columns)
        self.assertIn("is_current", columns)

    def test_offer_can_be_stopped_restarted_and_reenabled_after_deadline_edit(self):
        offer_id, _ = self._new_offer()
        self.assertTrue(database.db_set_offer_status(offer_id, "closed"))
        self.assertEqual(database.db_get_offer(offer_id)["status"], "closed")
        self.assertTrue(database.db_set_offer_status(offer_id, "active"))
        self.assertEqual(database.db_get_offer(offer_id)["status"], "active")

        with database.db_lock:
            database.get_db().execute("UPDATE offers SET status='expired' WHERE id=?", (offer_id,))
            database.get_db().commit()
        self.assertFalse(database.db_set_offer_status(offer_id, "active"))
        new_deadline = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=3)
        self.assertTrue(database.db_update_offer_expiry(offer_id, new_deadline))
        self.assertEqual(database.db_get_offer(offer_id)["status"], "active")

    def test_offer_deadline_update_syncs_open_claims_and_unsubmitted_payments(self):
        offer_id, token_hash = self._new_offer(capacity=3, duration=120)
        _, claim_waiting, _ = database.db_claim_offer(token_hash, 1101)
        _, claim_pending, _ = database.db_claim_offer(token_hash, 1102)
        old_expiry = claim_waiting["expires_at"]
        waiting_payment_id, waiting_status = database.db_create_offer_payment(
            offer_id, claim_waiting["id"], 1101, "usdt", "5"
        )
        pending_payment_id, pending_status = database.db_create_offer_payment(
            offer_id, claim_pending["id"], 1102, "usdt", "5"
        )
        self.assertEqual(waiting_status, "ok")
        self.assertEqual(pending_status, "ok")
        with database.db_lock:
            conn = database.get_db()
            conn.execute(
                "UPDATE offer_payments SET status='pending' WHERE id=?", (pending_payment_id,)
            )
            conn.commit()

        deadline = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=4)
        self.assertTrue(database.db_update_offer_expiry(offer_id, deadline))
        new_expiry = datetime.datetime.fromisoformat(database.db_get_offer(offer_id)["expires_at"])
        self.assertEqual(new_expiry, deadline.astimezone(datetime.timezone.utc))
        self.assertEqual(
            datetime.datetime.fromisoformat(
                database.db_get_offer_claim(claim_waiting["id"], 1101)["expires_at"]
            ),
            new_expiry,
        )
        self.assertEqual(
            datetime.datetime.fromisoformat(
                database.db_get_offer_payment(waiting_payment_id)["expires_at"]
            ),
            new_expiry,
        )
        self.assertEqual(
            database.db_get_offer_payment(pending_payment_id)["expires_at"], old_expiry
        )

    def test_offer_detail_shows_link_expiry_and_status_controls(self):
        from handlers.offers import _offer_detail

        offer_id, _ = self._new_offer()
        _, keyboard = _offer_detail(offer_id)
        callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
        self.assertIn(f"offer_admin:methods:{offer_id}", callbacks)
        self.assertIn(f"offer_admin:link:{offer_id}", callbacks)
        self.assertIn(f"offer_admin:change_link:{offer_id}", callbacks)
        self.assertIn(f"offer_admin:expiry:{offer_id}", callbacks)
        self.assertIn(f"offer_admin:close:{offer_id}", callbacks)
        fixed_url = "https://t.me/example_bot?start=offer_stable-token"
        link_text, link_keyboard = _offer_detail(offer_id, fixed_url)
        self.assertIn(f"<code>{fixed_url}</code>", link_text)
        self.assertTrue(
            any(button.url == fixed_url for row in link_keyboard.inline_keyboard for button in row)
        )
        database.db_set_offer_status(offer_id, "closed")
        _, keyboard = _offer_detail(offer_id)
        callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
        self.assertIn(f"offer_admin:activate:{offer_id}", callbacks)

    def test_admin_can_edit_payment_methods_for_one_offer(self):
        from handlers.offers import offer_admin_callback

        offer_id, _ = self._new_offer()
        database.db_set_offer_payment_settings("usdt", "5", wallet_trc20="T-wallet")
        database.db_set_offer_payment_enabled("usdt", True)
        database.db_set_offer_payment_settings("sham_usd", "10", payment_code="SHAM-CODE")
        database.db_set_offer_payment_enabled("sham_usd", True)
        context = SimpleNamespace(user_data={}, bot=FakeBot())

        async def invoke(data):
            query = FakeQuery(data)
            update = SimpleNamespace(effective_user=FakeUser(777), callback_query=query)
            await offer_admin_callback(update, context, data)
            return query

        with patch("config.OWNER_ID", 777), patch("handlers.offers.OWNER_ID", 777):
            screen = asyncio.run(invoke(f"offer_admin:methods:{offer_id}"))
            callbacks = [
                button.callback_data
                for row in screen.edits[0][1]["reply_markup"].inline_keyboard
                for button in row
            ]
            self.assertIn(f"offer_admin:method_toggle:{offer_id}:usdt", callbacks)
            self.assertIn(f"offer_admin:method_toggle:{offer_id}:sham_usd", callbacks)

            asyncio.run(invoke(f"offer_admin:method_toggle:{offer_id}:sham_usd"))
            saved = json.loads(database.db_get_offer(offer_id)["payment_settings_json"])
            self.assertEqual(set(saved), {"usdt", "sham_usd"})

            asyncio.run(invoke(f"offer_admin:method_toggle:{offer_id}:usdt"))
            saved = json.loads(database.db_get_offer(offer_id)["payment_settings_json"])
            self.assertEqual(set(saved), {"sham_usd"})
            self.assertTrue(database.db_get_offer_payment_settings("usdt")["enabled"])

    def test_admin_offer_card_reuses_fixed_link_and_change_button_rotates_it(self):
        from handlers.offers import offer_admin_callback

        class BotWithUsername(FakeBot):
            async def get_me(self):
                return SimpleNamespace(username="example_bot")

        offer_id, _ = self._new_offer(capacity=4)
        context = SimpleNamespace(bot=BotWithUsername(), user_data={})
        first_query = FakeQuery(f"offer_admin:detail:{offer_id}")
        update = SimpleNamespace(callback_query=first_query, effective_user=FakeUser(777))
        asyncio.run(offer_admin_callback(update, context, first_query.data))
        first_text = first_query.edits[0][0]
        first_link = database.db_get_current_offer_link(offer_id)
        self.assertIn(first_link["token_value"], first_text)

        second_query = FakeQuery(f"offer_admin:detail:{offer_id}")
        update.callback_query = second_query
        asyncio.run(offer_admin_callback(update, context, second_query.data))
        second_link = database.db_get_current_offer_link(offer_id)
        self.assertEqual(first_link["token_value"], second_link["token_value"])
        self.assertIn(first_link["token_value"], second_query.edits[0][0])

        change_query = FakeQuery(f"offer_admin:change_link:{offer_id}")
        update.callback_query = change_query
        asyncio.run(offer_admin_callback(update, context, change_query.data))
        changed_link = database.db_get_current_offer_link(offer_id)
        self.assertNotEqual(first_link["token_value"], changed_link["token_value"])
        self.assertIn(changed_link["token_value"], change_query.edits[0][0])
        self.assertEqual(database.db_claim_offer(first_link["token_hash"], 1121)[2], "claimed")
        self.assertEqual(database.db_claim_offer(changed_link["token_hash"], 1122)[2], "claimed")

    def test_referral_lifecycle_is_counted_on_channel_acceptance_and_revocable(self):
        settings = database.db_get_referral_settings()
        self.assertEqual(settings["enabled"], 0)
        database.db_set_referral_settings(
            enabled=True, channel_id=-1001, count_hours=48, points_required=2, actor_id=777
        )
        link = database.db_create_user_invite_link(2001, -1001, "https://t.me/+ref-one")
        self.assertEqual(link["invite_link"], "https://t.me/+ref-one")
        inserted, referral = database.db_create_referral_join_request(
            2001, 3001, -1001, "https://t.me/+ref-one"
        )
        self.assertTrue(inserted)
        duplicate, duplicate_row = database.db_create_referral_join_request(
            2001, 3001, -1001, "https://t.me/+ref-one"
        )
        self.assertFalse(duplicate)
        self.assertEqual(duplicate_row["id"], referral["id"])
        self.assertEqual(database.db_referral_stats(2001)["pending"], 1)
        self.assertTrue(database.db_approve_referral(referral["id"], 0))
        self.assertEqual(database.db_referral_stats(2001)["counted"], 0)
        with database.db_lock:
            database.get_db().execute(
                "UPDATE referrals SET count_expires_at=? WHERE id=?",
                (
                    (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)).isoformat(),
                    referral["id"],
                ),
            )
            database.get_db().commit()
        self.assertEqual(len(database.db_list_due_referrals()), 1)
        self.assertTrue(database.db_promote_due_referral(referral["id"], True))
        self.assertEqual(database.db_referral_stats(2001)["counted"], 1)
        self.assertTrue(database.db_revoke_referral_if_member_left(referral["id"]))
        self.assertEqual(database.db_referral_stats(2001)["revoked"], 1)
        change = database.db_change_referral_channel(-1002, 777)
        self.assertEqual(change["affected_users"], 1)
        pending_notifications = database.db_list_referral_channel_notifications()
        self.assertEqual(len(pending_notifications), 1)
        self.assertTrue(database.db_mark_referral_channel_notification_sent(
            pending_notifications[0]["change_id"], pending_notifications[0]["user_id"]
        ))
        self.assertEqual(database.db_list_referral_channel_notifications(), [])
        self.assertEqual(database.db_get_user_invite_link(2001, -1001)["invite_link"], "https://t.me/+ref-one")
        self.assertEqual(database.db_get_referral_settings()["channel_id"], -1002)

    def test_referral_write_failure_rolls_back_shared_sqlite_transaction(self):
        database.db_set_referral_settings(enabled=True, channel_id=-1001, actor_id=777)
        database.db_create_user_invite_link(2101, -1001, "https://t.me/+rollback-test")
        with database.db_lock:
            conn = database.get_db()
            conn.execute(
                """CREATE TRIGGER reject_referral_insert BEFORE INSERT ON referrals
                   BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END"""
            )
            conn.commit()

        with self.assertRaises(sqlite3.IntegrityError):
            database.db_create_referral_join_request(
                2101, 3101, -1001, "https://t.me/+rollback-test"
            )
        self.assertFalse(database.get_db().in_transaction)

        with database.db_lock:
            database.get_db().execute("DROP TRIGGER reject_referral_insert")
            database.get_db().commit()
        created, referral = database.db_create_referral_join_request(
            2101, 3101, -1001, "https://t.me/+rollback-test"
        )
        self.assertTrue(created)
        self.assertIsNotNone(referral)

    def test_referral_refresh_answers_with_success_notice_and_rebuilds_view(self):
        from handlers.referrals import handle_referral_callback

        query = FakeQuery("ref:refresh")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(2001))
        handled = asyncio.run(handle_referral_callback(update, SimpleNamespace()))

        self.assertTrue(handled)
        self.assertEqual(query.answers, [(("✅ تم تحديث البيانات.",), {})])
        self.assertEqual(len(query.edits), 1)
        self.assertIn("اشتراك مجاني بالدعوات", query.edits[0][0])

    def test_referral_create_button_saves_link_and_disappears(self):
        from handlers.referrals import handle_referral_callback, referral_view

        user_id = 2301
        database.db_set_referral_settings(enabled=True, channel_id=-1001, actor_id=777)
        _, initial_markup = referral_view(user_id)
        initial_callbacks = [
            button.callback_data
            for row in initial_markup.inline_keyboard
            for button in row
            if button.callback_data
        ]
        self.assertIn("ref:create", initial_callbacks)

        class CreateInviteBot(FakeBot):
            async def create_chat_invite_link(self, chat_id, name, creates_join_request):
                self.created_invite = (chat_id, name, creates_join_request)
                return SimpleNamespace(invite_link="https://t.me/+created-referral")

        query = FakeQuery("ref:create")
        context = SimpleNamespace(bot=CreateInviteBot())
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(user_id))
        asyncio.run(handle_referral_callback(update, context))

        saved = database.db_get_user_invite_link(user_id, -1001)
        self.assertEqual(saved["invite_link"], "https://t.me/+created-referral")
        self.assertEqual(query.answers, [(("✅ تم إنشاء رابط الدعوة وحفظه.",), {})])
        final_markup = query.edits[-1][1]["reply_markup"]
        final_callbacks = [
            button.callback_data
            for row in final_markup.inline_keyboard
            for button in row
            if button.callback_data
        ]
        self.assertNotIn("ref:create", final_callbacks)
        self.assertIn("ref:request", final_callbacks)

    def test_referral_details_hide_referred_user_identity_and_paginate(self):
        from handlers.referrals import handle_referral_callback

        database.db_set_referral_settings(enabled=True, channel_id=-1001, actor_id=777)
        database.db_create_user_invite_link(2302, -1001, "https://t.me/+safe-ref")
        inserted, referral = database.db_create_referral_join_request(
            2302, 3302, -1001, "https://t.me/+safe-ref"
        )
        self.assertTrue(inserted)
        query = FakeQuery("ref:details:0")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(2302))
        asyncio.run(handle_referral_callback(update, SimpleNamespace()))
        rendered = query.edits[0][0]
        self.assertIn(f"إحالة #{referral['id']}", rendered)
        self.assertNotIn("3302", rendered)

    def test_referral_explanation_is_read_only_and_share_card_uses_saved_link(self):
        from handlers.referrals import handle_referral_callback, referral_view

        user_id = 2304
        database.db_set_referral_settings(enabled=True, channel_id=-1001, actor_id=777)
        saved_link = "https://t.me/+saved-card"
        database.db_create_user_invite_link(user_id, -1001, saved_link)
        before = database.db_count_user_referrals(user_id)
        query = FakeQuery("ref:explain")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(user_id))
        asyncio.run(handle_referral_callback(update, SimpleNamespace()))
        self.assertIn("تبدأ فترة التحقق", query.edits[0][0])
        self.assertEqual(before, database.db_count_user_referrals(user_id))
        _, markup = referral_view(user_id)
        copy_texts = [
            button.copy_text.text
            for row in markup.inline_keyboard
            for button in row
            if button.copy_text
        ]
        self.assertTrue(any(saved_link in value for value in copy_texts))

    def test_referral_is_created_and_counted_when_channel_admin_accepts_member(self):
        from handlers.referrals import handle_chat_member_update

        database.db_set_referral_settings(enabled=True, channel_id=-1001, actor_id=777)
        database.db_create_user_invite_link(2306, -1001, "https://t.me/+member-ref")
        update = SimpleNamespace(
            chat_member=SimpleNamespace(
                chat=SimpleNamespace(id=-1001, type="channel"),
                old_chat_member=SimpleNamespace(status="left"),
                new_chat_member=SimpleNamespace(
                    status="member", user=SimpleNamespace(id=3306)
                ),
                invite_link=SimpleNamespace(invite_link="https://t.me/+member-ref"),
            )
        )
        asyncio.run(handle_chat_member_update(update, SimpleNamespace()))
        row = database.get_db().execute(
            "SELECT status FROM referrals WHERE referred_user_id=?", (3306,)
        ).fetchone()
        self.assertEqual(row["status"], "approved_pending")
        self.assertEqual(database.db_referral_stats(2306)["counted"], 0)

    def test_offer_defaults_are_persisted_and_independent_from_payment_settings(self):
        database.db_set_offer_default("title", "عنوان افتراضي")
        database.db_set_offer_default("description", "تفاصيل افتراضية")
        database.db_set_offer_payment_settings("usdt", "12", "", "BEP-wallet", "TRC-wallet")
        database.init_db()
        defaults = database.db_get_offer_defaults()
        payment = database.db_get_offer_payment_settings("usdt")
        self.assertEqual(
            (defaults["title"], defaults["description"]), ("عنوان افتراضي", "تفاصيل افتراضية")
        )
        self.assertEqual(
            (payment["price"], payment["wallet_trc20"], payment["wallet_bep20"]),
            ("12", "TRC-wallet", "BEP-wallet"),
        )

    def test_admin_referrals_ignores_unchanged_message_bad_request(self):
        from handlers.admin import handle_admin_callback

        class UnchangedQuery(FakeQuery):
            async def edit_message_text(self, text, **kwargs):
                raise BadRequest("Message is not modified")

        query = UnchangedQuery("adm_referrals")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(777))
        asyncio.run(handle_admin_callback(update, SimpleNamespace()))

        self.assertEqual(query.answers, [(("✅ تم تحديث بيانات نظام الدعوات.",), {})])

    def test_referral_admin_accepts_verification_duration(self):
        from handlers.referrals import handle_referral_admin_input

        context = SimpleNamespace(user_data={"admin_action": "referral_setting:count_hours"})
        update = SimpleNamespace(effective_user=FakeUser(777), message=FakeMessage("72"))
        handled = asyncio.run(handle_referral_admin_input(update, context, "72"))

        self.assertTrue(handled)
        self.assertEqual(database.db_get_referral_settings()["count_hours"], 72)
        self.assertEqual(context.user_data, {})

    def test_referral_channel_notification_retries_after_telegram_failure(self):
        from handlers.referrals import referral_channel_notification_job

        database.db_set_referral_settings(channel_id=-1001)
        database.db_create_user_invite_link(2101, -1001, "https://t.me/+ref-two")
        change = database.db_change_referral_channel(-1002, 777)
        self.assertIsNone(database.db_change_referral_channel(-1002, 777))
        self.assertEqual(change["affected_users"], 1)

        class NotificationBot(FakeBot):
            async def get_me(self):
                return SimpleNamespace(username="test_bot")

        failed_bot = NotificationBot(forbidden_ids={2101})
        asyncio.run(referral_channel_notification_job(SimpleNamespace(bot=failed_bot)))
        self.assertEqual(len(database.db_list_referral_channel_notifications()), 1)

        successful_bot = NotificationBot()
        asyncio.run(referral_channel_notification_job(SimpleNamespace(bot=successful_bot)))
        self.assertEqual(database.db_list_referral_channel_notifications(), [])
        self.assertEqual(successful_bot.sent[0][0], 2101)

    def test_legacy_helper_bot_tables_are_preserved_without_migration(self):
        with database.db_lock:
            conn = database.get_db()
            conn.execute(
                "CREATE TABLE backup_bot_verifications (user_id INTEGER PRIMARY KEY, legacy_marker TEXT)"
            )
            conn.execute(
                "CREATE TABLE backup_resume_tokens (token_hash TEXT PRIMARY KEY, legacy_marker TEXT)"
            )
            conn.execute(
                "INSERT INTO backup_bot_verifications(user_id, legacy_marker) VALUES (?, ?)",
                (9801, "keep-verification"),
            )
            conn.execute(
                "INSERT INTO backup_resume_tokens(token_hash, legacy_marker) VALUES (?, ?)",
                ("legacy-token", "keep-token"),
            )
            conn.commit()

        database.init_db()

        with database.db_lock:
            conn = database.get_db()
            verification = conn.execute(
                "SELECT legacy_marker FROM backup_bot_verifications WHERE user_id=?", (9801,)
            ).fetchone()
            resume = conn.execute(
                "SELECT legacy_marker FROM backup_resume_tokens WHERE token_hash=?",
                ("legacy-token",),
            ).fetchone()
        self.assertEqual(verification["legacy_marker"], "keep-verification")
        self.assertEqual(resume["legacy_marker"], "keep-token")

    def test_offer_expiry_is_enforced_before_claim(self):
        offer_id, token_hash = self._new_offer(capacity=5, duration=60)
        expired_at = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5)
        ).isoformat()
        with database.db_lock:
            conn = database.get_db()
            conn.execute(
                "UPDATE offers SET expires_at=?,expiration_mode='global' WHERE id=?",
                (expired_at, offer_id),
            )
            conn.commit()
        _, claim, status = database.db_claim_offer(token_hash, 1201)
        self.assertEqual(status, "expired")
        self.assertIsNone(claim)
        self.assertEqual(database.db_get_offer(offer_id)["status"], "expired")

    def test_offer_deadline_parser_uses_absolute_damascus_time(self):
        from handlers.offers import _parse_offer_deadline

        damascus_tz = datetime.timezone(datetime.timedelta(hours=3))
        local_future = (datetime.datetime.now(damascus_tz) + datetime.timedelta(hours=2)).replace(
            second=0, microsecond=0
        )
        parsed = _parse_offer_deadline(local_future.strftime("%Y-%m-%d %H:%M"))
        self.assertEqual(parsed, local_future.astimezone(datetime.timezone.utc))
        with self.assertRaises(ValueError):
            _parse_offer_deadline("invalid date")
        local_past = (datetime.datetime.now(damascus_tz) - datetime.timedelta(hours=1)).strftime(
            "%Y-%m-%d %H:%M"
        )
        with self.assertRaises(ValueError):
            _parse_offer_deadline(local_past)

    def test_offer_claims_share_campaign_expiry_from_creation_time(self):
        offer_id, token_hash = self._new_offer(capacity=3, duration=30)
        campaign_expiry = datetime.datetime.fromisoformat(
            database.db_get_offer(offer_id)["expires_at"]
        )
        _, first_claim, first_status = database.db_claim_offer(token_hash, 1211)
        _, second_claim, second_status = database.db_claim_offer(token_hash, 1212)
        self.assertEqual((first_status, second_status), ("claimed", "claimed"))
        for claim, expected_user_id in ((first_claim, 1211), (second_claim, 1212)):
            self.assertEqual(claim["user_id"], expected_user_id)
            self.assertEqual(datetime.datetime.fromisoformat(claim["expires_at"]), campaign_expiry)

    def test_legacy_per_user_offer_keeps_its_individual_expiry(self):
        offer_id, token_hash = self._new_offer(capacity=3, duration=30)
        with database.db_lock:
            conn = database.get_db()
            conn.execute("UPDATE offers SET expiration_mode='per_user' WHERE id=?", (offer_id,))
            conn.commit()
        before = datetime.datetime.now(datetime.timezone.utc)
        _, claim, status = database.db_claim_offer(token_hash, 1213)
        self.assertEqual(status, "claimed")
        expiry = datetime.datetime.fromisoformat(claim["expires_at"])
        self.assertGreaterEqual(expiry, before + datetime.timedelta(minutes=30))
        self.assertLessEqual(expiry, before + datetime.timedelta(minutes=30, seconds=1))

    def test_offer_card_shows_offer_times_and_hides_visa_url_in_button(self):
        import json
        from handlers.offers import _claim_card, _fmt_user_deadline

        future = (
            datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=30)
        ).isoformat()
        claim = {
            "id": 82,
            "user_id": 1282,
            "title": "عرض تجريبي",
            "duration_minutes": 30,
            "claim_expires_at": future,
            "expiration_mode": "global",
            "offer_status": "active",
            "payment_settings_json": json.dumps({"visa": {"price": "12.50"}}, ensure_ascii=False),
        }
        text, _ = _claim_card(claim, None)
        self.assertIn("● ينتهي العرض بتاريخ:\n<b>", text)
        self.assertIn(_fmt_user_deadline(future), text)
        self.assertIn("باقي <b>", text)
        self.assertNotIn("من لحظة دخولك", text)
        self.assertNotIn("بدأ العرض لحسابك", text)
        visa_payment = {
            "gateway": "visa",
            "status": "awaiting_external_payment",
            "visa_url": "https://payments.example.test/offer?a=1&b=2",
            "amount": "12.50",
            "id": 91,
        }
        text, keyboard = _claim_card(claim, visa_payment)
        self.assertNotIn(visa_payment["visa_url"], text)
        self.assertNotIn("رابط الدفع:", text)
        self.assertTrue(
            any(
                button.url == visa_payment["visa_url"]
                for row in keyboard.inline_keyboard
                for button in row
            )
        )

    def test_visa_link_update_notifies_with_one_replacement_card(self):
        from handlers.offers import _replace_claim_card_with_notification

        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, _ = database.db_claim_offer(token_hash, 1283)
        database.db_set_offer_claim_view(claim["id"], 1283, 1283, 8111)
        payment_id, _ = database.db_create_offer_payment(
            offer_id, claim["id"], 1283, "visa", "12.50"
        )
        url = "https://payments.example.test/secure-card-page"
        self.assertTrue(database.db_attach_offer_visa_url(payment_id, url)[0])
        payment = database.db_get_offer_payment(payment_id)
        claim = database.db_get_offer_claim(claim["id"], 1283)
        bot = FakeBot()

        asyncio.run(_replace_claim_card_with_notification(SimpleNamespace(bot=bot), claim, payment))

        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(bot.deleted, [(1283, 8111)])
        sent_text = bot.sent[0][1]["text"]
        self.assertNotIn(url, sent_text)
        buttons = [
            button for row in bot.sent[0][1]["reply_markup"].inline_keyboard for button in row
        ]
        self.assertTrue(
            any(button.text == "فتح صفحة الدفع" and button.url == url for button in buttons)
        )
        self.assertEqual(database.db_get_offer_claim(claim["id"], 1283)["view_message_id"], 7001)

    def test_offer_callback_edit_timeout_is_handled_as_transient_network_failure(self):
        from handlers.offers import _safe_edit_callback_text
        from telegram.error import TimedOut

        class TimeoutQuery(FakeQuery):
            async def edit_message_text(self, text, **kwargs):
                raise TimedOut("simulated Telegram timeout")

        query = TimeoutQuery("offer:back:1")
        result = asyncio.run(
            _safe_edit_callback_text(
                SimpleNamespace(bot=FakeBot()),
                query,
                "بطاقة عرض تجريبية",
            )
        )
        self.assertIsNone(result)
        self.assertEqual(query.edits, [])

    def test_offer_description_is_saved_shown_and_returns_to_current_payment_card(self):
        from handlers.offers import _claim_card, offer_user_callback

        raw_token = hashlib.sha256(os.urandom(24)).hexdigest()
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        offer_id, _ = database.db_create_offer(
            token_hash,
            "عرض التفاصيل",
            2,
            self._offer_deadline(60),
            {"usdt": {"price": "5", "wallet_trc20": "T-wallet"}},
            777,
            description="وصف الاشتراك\nيشمل جميع المزايا.",
        )
        _, claim, result = database.db_claim_offer(token_hash, 1291)
        self.assertEqual(result, "claimed")
        saved = database.db_get_offer_claim(claim["id"], 1291)
        self.assertEqual(saved["description"], "وصف الاشتراك\nيشمل جميع المزايا.")
        text, keyboard = _claim_card(saved, None)
        detail_button = next(
            button
            for row in keyboard.inline_keyboard
            for button in row
            if button.callback_data == f"offer:details:{claim['id']}"
        )
        self.assertEqual(detail_button.text, "📄 تفاصيل الاشتراك")
        self.assertTrue(
            any(
                button.callback_data == f"offer:refresh:{claim['id']}"
                for row in keyboard.inline_keyboard
                for button in row
            )
        )

        payment_id, status = database.db_create_offer_payment(
            offer_id, claim["id"], 1291, "usdt", "5"
        )
        self.assertEqual(status, "ok")
        self.assertTrue(
            database.db_submit_offer_payment_txid(payment_id, 1291, "details-test-txid")[0]
        )
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        update = SimpleNamespace(effective_user=FakeUser(1291))
        details_query = FakeQuery(f"offer:details:{claim['id']}")
        update.callback_query = details_query
        asyncio.run(offer_user_callback(update, context, details_query.data))
        self.assertIn("وصف الاشتراك", details_query.edits[0][0])
        self.assertIn("يشمل جميع المزايا.", details_query.edits[0][0])
        self.assertEqual(
            details_query.edits[0][1]["reply_markup"].inline_keyboard[-1][0].callback_data,
            f"offer:back:{claim['id']}",
        )

        back_query = FakeQuery(f"offer:back:{claim['id']}")
        back_query.message.chat_id = 1291
        update.callback_query = back_query
        asyncio.run(offer_user_callback(update, context, back_query.data))
        self.assertIn("🎁 <b>عرض التفاصيل</b>", back_query.edits[0][0])
        self.assertNotIn("قيد المراجعة اليدوية", back_query.edits[0][0])
        self.assertEqual(context.user_data.get("offer_waiting_payment_id"), None)
        self.assertTrue(
            any(
                button.callback_data == f"offer:refresh:{claim['id']}"
                for row in back_query.edits[0][1]["reply_markup"].inline_keyboard
                for button in row
            )
        )

    def test_payment_card_keeps_offer_refresh_and_details_buttons(self):
        from handlers.offers import _claim_card

        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, _ = database.db_claim_offer(token_hash, 1297)
        claim["description"] = "تفاصيل الاشتراك التجريبية"
        payment_id, _ = database.db_create_offer_payment(
            offer_id, claim["id"], 1297, "usdt", "5"
        )
        payment = database.db_get_offer_payment(payment_id)
        _, keyboard = _claim_card(claim, payment)

        callbacks = [
            button.callback_data
            for row in keyboard.inline_keyboard
            for button in row
            if button.callback_data
        ]
        self.assertIn(f"offer:details:{claim['id']}", callbacks)
        self.assertIn(f"offer:refresh:{claim['id']}", callbacks)

    def test_offer_deeplink_with_open_payment_shows_refresh_and_details(self):
        from handlers.offers import start_offer_from_deeplink

        user_id = 1298
        raw_token = hashlib.sha256(b"offer-open-payment-buttons").hexdigest()
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        offer_id, _ = database.db_create_offer(
            token_hash,
            "عرض ببطاقة دفع مفتوحة",
            1,
            self._offer_deadline(60),
            {"usdt": {"price": "5", "wallet_trc20": "T-wallet"}},
            777,
            description="تفاصيل العرض التي يجب أن تبقى ظاهرة.",
        )
        _, claim, result = database.db_claim_offer(token_hash, user_id)
        self.assertEqual(result, "claimed")
        payment_id, payment_status = database.db_create_offer_payment(
            offer_id, claim["id"], user_id, "usdt", "5"
        )
        self.assertTrue(payment_id)
        self.assertEqual(payment_status, "ok")

        user = FakeUser(user_id)
        database.db_upsert_user(user)
        message = FakeMessage("/start")
        message.chat.id = user_id
        message.chat_id = user_id
        bot = FakeBot()
        update = SimpleNamespace(effective_user=user, effective_message=message)
        context = SimpleNamespace(user_data={}, bot=bot)

        handled = asyncio.run(
            start_offer_from_deeplink(update, context, f"offer_{raw_token}")
        )

        self.assertTrue(handled)
        self.assertEqual(len(bot.sent), 1)
        keyboard = bot.sent[0][1]["reply_markup"].inline_keyboard
        callbacks = [button.callback_data for row in keyboard for button in row]
        self.assertIn(f"offer:refresh:{claim['id']}", callbacks)
        self.assertIn(f"offer:details:{claim['id']}", callbacks)
        self.assertIn(f"offer:methods:{claim['id']}", callbacks)

    def test_offer_refresh_callback_rebuilds_current_offer_card(self):
        from handlers.offers import offer_user_callback

        user_id = 1298
        _, token_hash = self._new_offer(capacity=1)
        _, claim, _ = database.db_claim_offer(token_hash, user_id)
        payment_id, payment_status = database.db_create_offer_payment(
            claim["offer_id"], claim["id"], user_id, "usdt", "5"
        )
        self.assertTrue(payment_id)
        self.assertEqual(payment_status, "ok")
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        query = FakeQuery(f"offer:refresh:{claim['id']}")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(user_id))

        handled = asyncio.run(offer_user_callback(update, context, query.data))

        self.assertTrue(handled)
        self.assertEqual(query.answers, [(('✅ تم تحديث العرض.',), {})])
        self.assertTrue(query.edits)
        self.assertIn("🎁", query.edits[0][0])
        self.assertNotIn("طريقة الدفع:", query.edits[0][0])
        refreshed_keyboard = query.edits[0][1]["reply_markup"]
        self.assertTrue(
            any(
                button.callback_data == f"offer:refresh:{claim['id']}"
                for row in refreshed_keyboard.inline_keyboard
                for button in row
            )
        )

    def test_captionless_offer_media_callback_sends_text_card_and_removes_old_buttons(self):
        from handlers.offers import offer_user_callback

        raw_token = hashlib.sha256(os.urandom(24)).hexdigest()
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        _, _ = database.db_create_offer(
            token_hash,
            "عرض بصورة",
            1,
            self._offer_deadline(60),
            {"usdt": {"price": "5", "wallet_trc20": "T-wallet"}},
            777,
            description="تفاصيل العرض",
        )
        _, claim, status = database.db_claim_offer(token_hash, 1292)
        self.assertEqual(status, "claimed")
        bot = FakeBot()
        context = SimpleNamespace(user_data={}, bot=bot)
        update = SimpleNamespace(effective_user=FakeUser(1292))
        query = FakeQuery(f"offer:details:{claim['id']}")
        query.message.text = None
        query.message.caption = None
        query.message.chat_id = 1292
        query.message.chat = SimpleNamespace(id=1292)
        update.callback_query = query

        handled = asyncio.run(offer_user_callback(update, context, query.data))

        self.assertTrue(handled)
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("تفاصيل العرض", bot.sent[0][1]["text"])
        self.assertEqual(query.edits, [])
        self.assertEqual(query.markup_edits, [(None, {})])
        self.assertEqual(database.db_get_offer_claim(claim["id"], 1292)["view_message_id"], 7001)

    def test_blocked_user_on_offer_deeplink_is_marked_without_unhandled_forbidden(self):
        from handlers.offers import start_offer_from_deeplink

        raw_token = hashlib.sha256(os.urandom(24)).hexdigest()
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        database.db_create_offer(
            token_hash,
            "عرض محجوب",
            1,
            self._offer_deadline(60),
            {"usdt": {"price": "5", "wallet_trc20": "T-wallet"}},
            777,
        )
        user = FakeUser(1293)
        database.db_upsert_user(user)
        bot = FakeBot(forbidden_ids={user.id})
        message = FakeMessage("/start")
        context = SimpleNamespace(user_data={}, bot=bot)
        update = SimpleNamespace(effective_user=user, effective_message=message)

        with self.assertLogs("handlers.offers", level="INFO") as captured:
            handled = asyncio.run(start_offer_from_deeplink(update, context, f"offer_{raw_token}"))

        self.assertTrue(handled)
        self.assertEqual(len(bot.sent), 1)
        row = (
            database.get_db()
            .execute("SELECT is_blocked FROM users WHERE user_id=?", (user.id,))
            .fetchone()
        )
        self.assertEqual(row["is_blocked"], 1)
        self.assertFalse(database.db_is_broadcast_target(user.id))
        self.assertTrue(any("marked as blocked" in entry for entry in captured.output))
        self.assertFalse(any("ERROR:" in entry for entry in captured.output))

    def test_subscribed_users_cannot_open_offer_deeplink(self):
        from handlers.offers import start_offer_from_deeplink

        for user_id, status in ((1294, "active"), (1295, "pending")):
            raw_token = hashlib.sha256(f"subscribed-{user_id}".encode()).hexdigest()
            token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
            database.db_create_offer(
                token_hash,
                f"عرض {status}",
                1,
                self._offer_deadline(60),
                {"usdt": {"price": "5", "wallet_trc20": "T-wallet"}},
                777,
            )
            user = FakeUser(user_id)
            database.db_upsert_user(user)
            database.db_set_subscription_permanent(user_id, 777)
            if status == "pending":
                with database.db_lock:
                    database.get_db().execute(
                        "UPDATE users SET sub_status='pending' WHERE user_id=?", (user_id,)
                    )
                    database.get_db().execute(
                        "UPDATE subscriptions SET status='pending' WHERE user_id=?", (user_id,)
                    )
                    database.get_db().commit()
            bot = FakeBot()
            update = SimpleNamespace(effective_user=user, effective_message=FakeMessage("/start"))
            context = SimpleNamespace(user_data={}, bot=bot)

            handled = asyncio.run(start_offer_from_deeplink(update, context, f"offer_{raw_token}"))

            self.assertTrue(handled)
            self.assertIn("مشترك سابقًا", bot.sent[0][1]["text"])
            self.assertIn("غير المشتركين", bot.sent[0][1]["text"])

    def test_offer_description_column_migrates_existing_offer_rows(self):
        offer_id, _ = self._new_offer(capacity=2)
        with database.db_lock:
            conn = database.get_db()
            conn.execute("ALTER TABLE offers DROP COLUMN description")
            conn.commit()
        database.init_db()
        offer = database.db_get_offer(offer_id)
        self.assertEqual(offer["title"], "اختبار عرض")
        self.assertEqual(offer["description"], "")

    def test_offer_payment_methods_are_enabled_globally_and_visa_link_is_shared(self):
        from handlers.offers import (
            _enabled_configured_methods,
            _settings_menu,
            _claim_payment_snapshot,
        )

        database.db_set_offer_payment_settings("usdt", "5", wallet_trc20="T-wallet")
        database.db_set_offer_payment_settings("sham_usd", "10", payment_code="SHAM-CODE")
        database.db_set_offer_payment_enabled("usdt", True)
        database.db_set_offer_payment_enabled("sham_usd", False)

        settings = {
            method: database.db_get_offer_payment_settings(method)
            for method in ("usdt", "sham_usd", "visa")
        }
        self.assertEqual(_enabled_configured_methods(settings), ["usdt"])
        _, keyboard = _settings_menu()
        callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
        self.assertIn("offer_admin:toggle_active:usdt", callbacks)
        self.assertIn("offer_admin:toggle_active:sham_usd", callbacks)
        self.assertIn("offer_admin:public_visa_url", callbacks)

        visa_url = "https://payments.example.test/shared-checkout"
        database.db_set_offer_public_visa_url(visa_url)
        database.db_set_offer_payment_settings("visa", "12.50")
        visa_settings = database.db_get_offer_payment_settings("visa")
        self.assertEqual(visa_settings["public_visa_url"], visa_url)
        database.db_set_offer_payment_enabled("visa", True)

        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, _ = database.db_claim_offer(token_hash, 1288)
        with database.db_lock:
            database.get_db().execute(
                "UPDATE offers SET payment_settings_json=? WHERE id=?",
                ('{"visa":{"price":"12.50"}}', offer_id),
            )
            database.get_db().commit()
        claim = database.db_get_offer_claim(claim["id"], 1288)
        self.assertEqual(list(_claim_payment_snapshot(claim)), ["usdt", "visa"])
        self.assertEqual(_claim_payment_snapshot(claim)["visa"]["public_visa_url"], visa_url)
        payment_id, status = database.db_create_offer_payment(
            offer_id, claim["id"], 1288, "visa", "12.50", visa_url=visa_url
        )
        self.assertEqual(status, "ok")
        payment = database.db_get_offer_payment(payment_id)
        self.assertEqual(payment["status"], "awaiting_external_payment")
        self.assertEqual(payment["visa_url"], visa_url)

    def test_skip_offer_details_callback_creates_offer(self):
        class CreationBot(FakeBot):
            async def get_me(self):
                return SimpleNamespace(username="sample_offer_bot")

        user = FakeUser(777)
        database.db_set_offer_payment_settings("usdt", "5", wallet_trc20="T-wallet")
        database.db_set_offer_payment_enabled("usdt", True)
        context = SimpleNamespace(
            user_data={
                "offer_admin_flow": {
                    "kind": "offer_create",
                    "step": "description",
                    "title": "عرض بلا تفاصيل",
                    "capacity": 3,
                    "expires_at": self._offer_deadline(60).isoformat(),
                    "payment_snapshot": {"usdt": database.db_get_offer_payment_settings("usdt")},
                    "enabled_methods": ["usdt"],
                },
                "offer_admin_prompt": {"chat_id": user.id, "message_id": 501},
            },
            bot=CreationBot(),
        )
        update = SimpleNamespace(effective_user=user)
        query = FakeQuery("offer_admin:skip_details")
        query.message.chat_id = user.id
        update.callback_query = query

        asyncio.run(main.handle_callback(update, context))

        offers = database.db_list_offers(limit=10)
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0]["title"], "عرض بلا تفاصيل")
        self.assertEqual(offers[0]["description"], "")
        self.assertNotIn("offer_admin_flow", context.user_data)
        self.assertIn("تم إنشاء العرض", context.bot.edited[0][2])

    def test_legacy_offer_payment_settings_migrate_once_and_preserve_later_disable(self):
        database.db_set_offer_payment_settings("usdt", "5", wallet_trc20="T-wallet")
        with database.db_lock:
            conn = database.get_db()
            conn.execute("ALTER TABLE offer_payment_settings DROP COLUMN enabled")
            conn.execute("ALTER TABLE offer_payment_settings DROP COLUMN public_visa_url")
            conn.commit()

        database.init_db()
        self.assertEqual(database.db_get_offer_payment_settings("usdt")["enabled"], 1)
        database.db_set_offer_payment_enabled("usdt", False)
        database.init_db()
        self.assertEqual(database.db_get_offer_payment_settings("usdt")["enabled"], 0)

    def test_approved_offer_sends_success_with_private_channels_button_and_removes_offer_card(self):
        from handlers.offers import _notify_user_offer_decision

        user_id = 1292
        database.db_upsert_user(FakeUser(user_id))
        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, _ = database.db_claim_offer(token_hash, user_id)
        database.db_set_offer_claim_view(claim["id"], user_id, user_id, 8120)
        payment_id, _ = database.db_create_offer_payment(
            offer_id, claim["id"], user_id, "usdt", "5"
        )
        self.assertTrue(
            database.db_submit_offer_payment_txid(payment_id, user_id, "approved-offer-txid")[0]
        )
        self.assertTrue(database.db_decide_offer_payment(payment_id, True))
        payment = database.db_get_offer_payment(payment_id)
        bot = FakeBot()

        asyncio.run(_notify_user_offer_decision(SimpleNamespace(bot=bot), payment, True))

        self.assertEqual(len(bot.sent), 3)
        self.assertIn("تم تفعيل اشتراكك بنجاح", bot.sent[0][1]["text"])
        self.assertEqual(
            bot.sent[2][1]["reply_markup"].keyboard[0][0].text,
            "✅ تــأكــيــد ✅",
        )
        buttons = [
            button for row in bot.sent[0][1]["reply_markup"].inline_keyboard for button in row
        ]
        self.assertEqual(buttons[0].callback_data, "private_channels")
        self.assertEqual(bot.deleted, [(user_id, 8120)])
        self.assertEqual(database.db_get_offer_claim(claim["id"], user_id)["view_message_id"], 7001)

    def test_reject_offer_requires_confirmation_then_notifies_user(self):
        from handlers.offers import offer_admin_callback

        user_id = 1293
        database.db_upsert_user(FakeUser(user_id))
        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, _ = database.db_claim_offer(token_hash, user_id)
        database.db_set_offer_claim_view(claim["id"], user_id, user_id, 8121)
        payment_id, _ = database.db_create_offer_payment(
            offer_id, claim["id"], user_id, "usdt", "5"
        )
        self.assertTrue(
            database.db_submit_offer_payment_txid(payment_id, user_id, "reject-offer-txid")[0]
        )
        context = SimpleNamespace(user_data={}, bot=FakeBot())

        async def invoke(data):
            query = FakeQuery(data)
            update = SimpleNamespace(effective_user=FakeUser(777), callback_query=query)
            await offer_admin_callback(update, context, data)
            return query

        reject_query = asyncio.run(invoke(f"offer_admin:reject:{payment_id}"))
        self.assertIn("تأكيد رفض طلب العرض", reject_query.edits[0][0])
        self.assertNotIn("أرسل سبب رفض", reject_query.edits[0][0])
        confirm_button = next(
            button
            for row in reject_query.edits[0][1]["reply_markup"].inline_keyboard
            for button in row
            if button.callback_data == f"offer_admin:reject_confirm:{payment_id}"
        )
        self.assertEqual(database.db_get_offer_payment(payment_id)["status"], "pending")
        self.assertEqual(context.bot.sent, [])

        confirm_query = asyncio.run(invoke(confirm_button.callback_data))

        payment = database.db_get_offer_payment(payment_id)
        self.assertEqual(payment["status"], "rejected")
        self.assertEqual(payment["reject_reason"], "لم يتم تأكيد عملية الدفع.")
        self.assertEqual(len(context.bot.sent), 1)
        self.assertIn("لم يتم تأكيد عملية الدفع.", context.bot.sent[0][1]["text"])
        self.assertIn("تم تسجيل رفض طلب الدفع", confirm_query.edits[0][0])
        self.assertNotIn("offer_admin_flow", context.user_data)

    def test_submitted_offer_card_is_deleted_after_payment_notice(self):
        from handlers.offers import _delete_offer_claim_card, _notify_user_payment_received

        user_id = 1294
        database.db_upsert_user(FakeUser(user_id))
        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, _ = database.db_claim_offer(token_hash, user_id)
        database.db_set_offer_claim_view(claim["id"], user_id, user_id, 8124)
        payment_id, _ = database.db_create_offer_payment(
            offer_id, claim["id"], user_id, "usdt", "5"
        )
        bot = FakeBot()

        asyncio.run(
            _delete_offer_claim_card(
                SimpleNamespace(bot=bot), database.db_get_offer_payment(payment_id)
            )
        )

        self.assertEqual(bot.deleted, [(user_id, 8124)])
        saved_claim = database.db_get_offer_claim(claim["id"], user_id)
        self.assertIsNone(saved_claim["view_message_id"])
        self.assertIsNone(saved_claim["view_chat_id"])

        asyncio.run(
            _notify_user_payment_received(
                SimpleNamespace(bot=bot), database.db_get_offer_payment(payment_id)
            )
        )
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("تم استلام طلب اشتراكك", bot.sent[0][1]["text"])
        self.assertIn("يرجى الانتظار قليلاً", bot.sent[0][1]["text"])

    def test_changing_offer_payment_method_clears_txid_waiting_state(self):
        from handlers.offers import offer_user_callback

        user_id = 1295
        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, _ = database.db_claim_offer(token_hash, user_id)
        payment_id, _ = database.db_create_offer_payment(
            offer_id, claim["id"], user_id, "usdt", "5"
        )
        context = SimpleNamespace(
            user_data={"offer_waiting_payment_id": payment_id}, bot=FakeBot()
        )
        query = FakeQuery(f"offer:methods:{claim['id']}")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(user_id))

        handled = asyncio.run(offer_user_callback(update, context, query.data))

        self.assertTrue(handled)
        self.assertNotIn("offer_waiting_payment_id", context.user_data)

    def test_reopening_offer_after_payment_shows_only_received_confirmation(self):
        from handlers.offers import OFFER_PAYMENT_RECEIVED_TEXT, start_offer_from_deeplink

        user_id = 1296
        offer_id, _ = self._new_offer(capacity=1)
        raw_token = "reopen-after-payment"
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        with database.db_lock:
            database.get_db().execute(
                "UPDATE offers SET token_hash=? WHERE id=?", (token_hash, offer_id)
            )
            database.get_db().commit()
        _, claim, _ = database.db_claim_offer(token_hash, user_id)
        payment_id, _ = database.db_create_offer_payment(
            offer_id, claim["id"], user_id, "usdt", "5"
        )
        self.assertTrue(database.db_submit_offer_payment_txid(payment_id, user_id, "reopen-txid")[0])
        bot = FakeBot()
        context = SimpleNamespace(user_data={"offer_waiting_payment_id": payment_id}, bot=bot)
        message = FakeMessage("/start")
        message.chat = SimpleNamespace(type="private", id=user_id)
        update = SimpleNamespace(effective_user=FakeUser(user_id), effective_message=message)

        handled = asyncio.run(start_offer_from_deeplink(update, context, f"offer_{raw_token}"))

        self.assertTrue(handled)
        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(bot.sent[0][1]["text"], OFFER_PAYMENT_RECEIVED_TEXT)
        self.assertNotIn("offer_waiting_payment_id", context.user_data)

    def test_user_deadline_uses_clear_date_and_ampm_format(self):
        from handlers.offers import _fmt_user_deadline

        self.assertEqual(
            _fmt_user_deadline("2026-12-08T15:00:00+00:00"),
            "2026/12/08 بتمام الساعة 06:00 PM",
        )

    def test_offer_expiry_sweep_skips_submitted_review_requests(self):
        offer_id, token_hash = self._new_offer(capacity=2, duration=60)
        _, submitted_claim, _ = database.db_claim_offer(token_hash, 1221)
        _, unsubmitted_claim, _ = database.db_claim_offer(token_hash, 1222)
        submitted_payment, _ = database.db_create_offer_payment(
            offer_id, submitted_claim["id"], 1221, "usdt", "5"
        )
        database.db_submit_offer_payment_txid(submitted_payment, 1221, "review-before-expiry")
        waiting_payment, _ = database.db_create_offer_payment(
            offer_id, unsubmitted_claim["id"], 1222, "usdt", "5"
        )
        expired_at = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5)
        ).isoformat()
        with database.db_lock:
            conn = database.get_db()
            conn.execute(
                "UPDATE offer_claims SET expires_at=? WHERE id=?",
                (expired_at, unsubmitted_claim["id"]),
            )
            conn.execute(
                "UPDATE offer_payments SET expires_at=? WHERE id=?", (expired_at, waiting_payment)
            )
            conn.commit()
        expired = database.db_expire_due_offer_claims()
        self.assertEqual([row["id"] for row in expired], [unsubmitted_claim["id"]])
        self.assertEqual(database.db_get_offer_payment(submitted_payment)["status"], "pending")
        self.assertEqual(database.db_get_offer_payment(waiting_payment)["status"], "expired")

    def test_expired_offer_card_is_edited_in_place_and_payment_buttons_are_removed(self):
        from handlers.offers import expire_due_offer_claims_job

        offer_id, token_hash = self._new_offer(capacity=1, duration=30)
        _, claim, _ = database.db_claim_offer(token_hash, 1225)
        database.db_set_offer_claim_view(claim["id"], 1225, 1225, 8123)
        expired_at = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=2)
        ).isoformat()
        with database.db_lock:
            database.get_db().execute(
                "UPDATE offer_claims SET expires_at=? WHERE id=?", (expired_at, claim["id"])
            )
            database.get_db().commit()
        bot = FakeBot()
        asyncio.run(expire_due_offer_claims_job(SimpleNamespace(bot=bot)))
        self.assertEqual(bot.deleted, [])
        self.assertEqual(bot.sent, [])
        self.assertEqual(len(bot.edited), 1)
        self.assertIn("انتهى العرض", bot.edited[0][2])
        self.assertIsNotNone(bot.edited[0][3]["reply_markup"])
        buttons = bot.edited[0][3]["reply_markup"].inline_keyboard
        self.assertEqual(buttons[0][0].callback_data, "main_menu")
        saved = database.db_get_offer_claim(claim["id"], 1225)
        self.assertEqual(saved["view_message_id"], 8123)

    def test_offer_expiry_reminder_is_sent_once_before_deadline_with_title_and_damascus_time(self):
        from handlers.offers import expire_due_offer_claims_job

        offer_id, token_hash = self._new_offer(capacity=1, duration=60)
        _, claim, _ = database.db_claim_offer(token_hash, 1228)
        deadline = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=8)).isoformat()
        with database.db_lock:
            conn = database.get_db()
            conn.execute("UPDATE offers SET expires_at=? WHERE id=?", (deadline, offer_id))
            conn.execute("UPDATE offer_claims SET expires_at=? WHERE id=?", (deadline, claim["id"]))
            conn.commit()
        bot = FakeBot()
        context = SimpleNamespace(bot=bot)

        asyncio.run(expire_due_offer_claims_job(context))
        asyncio.run(expire_due_offer_claims_job(context))

        self.assertEqual(len(bot.sent), 1)
        reminder = bot.sent[0][1]["text"]
        self.assertIn("اختبار عرض", reminder)
        self.assertIn("بتوقيت دمشق", reminder)
        self.assertIn("أكمل", reminder)
        saved = database.db_get_offer_claim(claim["id"], 1228)
        self.assertEqual(saved["expiry_reminder_sent"], 1)

    def test_offer_expiration_job_defers_on_transient_sqlite_lock(self):
        from handlers.offers import expire_due_offer_claims_job

        bot = FakeBot()
        context = SimpleNamespace(bot=bot)
        with patch.object(
            database,
            "db_expire_due_offer_claims",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            asyncio.run(expire_due_offer_claims_job(context))
        self.assertEqual(bot.sent, [])

    def test_missing_expired_offer_card_is_ignored_and_notice_is_sent_once(self):
        from telegram.error import BadRequest
        from handlers.offers import expire_due_offer_claims_job

        _, token_hash = self._new_offer(capacity=1, duration=30)
        _, claim, _ = database.db_claim_offer(token_hash, 1226)
        database.db_set_offer_claim_view(claim["id"], 1226, 1226, 8999)
        expired_at = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=2)
        ).isoformat()
        with database.db_lock:
            database.get_db().execute(
                "UPDATE offer_claims SET expires_at=? WHERE id=?", (expired_at, claim["id"])
            )
            database.get_db().commit()

        class MissingCardBot(FakeBot):
            async def edit_message_text(self, chat_id, message_id, text, **kwargs):
                self.edited = getattr(self, "edited", [])
                self.edited.append((chat_id, message_id, text, kwargs))
                raise BadRequest("Message to edit not found")

            async def delete_message(self, chat_id, message_id):
                self.deleted.append((chat_id, message_id))
                raise BadRequest("Message to delete not found")

        bot = MissingCardBot()
        context = SimpleNamespace(bot=bot)
        asyncio.run(expire_due_offer_claims_job(context))
        asyncio.run(expire_due_offer_claims_job(context))

        self.assertEqual(bot.deleted, [(1226, 8999)])
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("انتهى العرض", bot.sent[0][1]["text"])
        self.assertEqual(
            database.db_get_offer_claim(claim["id"], 1226)["expiration_notice_sent"], 1
        )

    def test_blocked_user_expiration_notice_is_not_retried(self):
        from handlers.offers import expire_due_offer_claims_job

        user_id = 1227
        database.db_upsert_user(FakeUser(user_id))
        _, token_hash = self._new_offer(capacity=1, duration=30)
        _, claim, _ = database.db_claim_offer(token_hash, user_id)
        database.db_set_offer_claim_view(claim["id"], user_id, user_id, 9000)
        expired_at = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=2)
        ).isoformat()
        with database.db_lock:
            database.get_db().execute(
                "UPDATE offer_claims SET expires_at=? WHERE id=?", (expired_at, claim["id"])
            )
            database.get_db().commit()

        class CannotEditOfferBot(FakeBot):
            async def edit_message_text(self, chat_id, message_id, text, **kwargs):
                raise BadRequest("Message to edit not found")

        bot = CannotEditOfferBot(forbidden_ids={user_id})
        context = SimpleNamespace(bot=bot)
        asyncio.run(expire_due_offer_claims_job(context))
        asyncio.run(expire_due_offer_claims_job(context))

        self.assertEqual(len(bot.sent), 1)
        with database.db_lock:
            status = (
                database.get_db()
                .execute(
                    "SELECT expiration_notice_sent FROM offer_claims WHERE id=?", (claim["id"],)
                )
                .fetchone()[0]
            )
            blocked = (
                database.get_db()
                .execute("SELECT is_blocked FROM users WHERE user_id=?", (user_id,))
                .fetchone()[0]
            )
        self.assertEqual(status, 1)
        self.assertEqual(blocked, 1)

    def test_offer_txid_is_unique_and_decision_is_one_time(self):
        offer_id, token_hash = self._new_offer(capacity=2)
        _, claim, result = database.db_claim_offer(token_hash, 1301)
        self.assertEqual(result, "claimed")
        user = FakeUser(1301, "Offer_User", "offer_user")
        database.db_upsert_user(user)
        payment_id, status = database.db_create_offer_payment(
            offer_id, claim["id"], user.id, "usdt", "5"
        )
        self.assertEqual(status, "ok")
        submitted, code = database.db_submit_offer_payment_txid(
            payment_id, user.id, "offer-txid-unique"
        )
        self.assertTrue(submitted)
        self.assertEqual(code, "submitted")

        other_offer_id, other_token = self._new_offer(capacity=1)
        _, other_claim, _ = database.db_claim_offer(other_token, 1302)
        second_user = FakeUser(1302, "Other_User", "other_user")
        database.db_upsert_user(second_user)
        other_payment, other_status = database.db_create_offer_payment(
            other_offer_id, other_claim["id"], second_user.id, "usdt", "5"
        )
        self.assertEqual(other_status, "ok")
        duplicate, duplicate_code = database.db_submit_offer_payment_txid(
            other_payment, second_user.id, "offer-txid-unique"
        )
        self.assertFalse(duplicate)
        self.assertEqual(duplicate_code, "duplicate")

        self.assertTrue(database.db_decide_offer_payment(payment_id, True))
        self.assertFalse(database.db_decide_offer_payment(payment_id, True))
        with database.db_lock:
            vip = (
                database.get_db()
                .execute("SELECT sub_status,sub_type FROM users WHERE user_id=?", (user.id,))
                .fetchone()
            )
        self.assertEqual(tuple(vip), ("active", "VIP"))

    def test_offer_visa_return_enters_manual_review_without_standard_payment_record(self):
        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, result = database.db_claim_offer(token_hash, 1401)
        self.assertEqual(result, "claimed")
        user = FakeUser(1401, "Visa_User", "visa_user")
        database.db_upsert_user(user)
        payment_id, status = database.db_create_offer_payment(
            offer_id, claim["id"], user.id, "visa", "12.50"
        )
        self.assertEqual(status, "ok")
        payment = database.db_get_offer_payment(payment_id)
        self.assertEqual(payment["status"], "awaiting_admin_link")
        attached, attach_status = database.db_attach_offer_visa_url(
            payment_id, "https://payments.example.test/offer/1401"
        )
        self.assertTrue(attached)
        self.assertEqual(attach_status, "ok")
        submitted, submit_status = database.db_submit_offer_visa_paid(payment_id, user.id)
        self.assertTrue(submitted)
        self.assertEqual(submit_status, "submitted")
        self.assertEqual(database.db_get_offer_payment(payment_id)["status"], "pending")
        with database.db_lock:
            conn = database.get_db()
            offer_rows = conn.execute(
                "SELECT COUNT(*) FROM offer_payments WHERE id=?", (payment_id,)
            ).fetchone()[0]
            standard_rows = conn.execute(
                "SELECT COUNT(*) FROM payments WHERE user_id=?", (user.id,)
            ).fetchone()[0]
        self.assertEqual(offer_rows, 1)
        self.assertEqual(standard_rows, 0)

    def test_offer_receipts_are_saved_only_in_offer_payments_with_gateway_rules(self):
        offer_id, token_hash = self._new_offer(capacity=4)
        _, sham_claim, _ = database.db_claim_offer(token_hash, 1501)
        _, usdt_claim, _ = database.db_claim_offer(token_hash, 1502)
        _, visa_claim, _ = database.db_claim_offer(token_hash, 1503)
        _, sham_pdf_claim, _ = database.db_claim_offer(token_hash, 1504)
        sham_id, _ = database.db_create_offer_payment(
            offer_id, sham_claim["id"], 1501, "sham_usd", "10"
        )
        usdt_id, _ = database.db_create_offer_payment(offer_id, usdt_claim["id"], 1502, "usdt", "5")
        visa_id, _ = database.db_create_offer_payment(
            offer_id, visa_claim["id"], 1503, "visa", "12"
        )
        sham_pdf_id, _ = database.db_create_offer_payment(
            offer_id, sham_pdf_claim["id"], 1504, "sham_syp", "1000"
        )
        self.assertEqual(
            database.db_submit_offer_payment_receipt(sham_id, 1501, "telegram-photo", "photo")[0],
            True,
        )
        self.assertEqual(
            database.db_submit_offer_payment_receipt(
                sham_pdf_id, 1504, "telegram-sham-pdf", "pdf", "receipt.pdf"
            )[0],
            True,
        )
        self.assertEqual(
            database.db_submit_offer_payment_receipt(usdt_id, 1502, "telegram-pdf", "pdf")[1],
            "invalid",
        )
        self.assertEqual(
            database.db_submit_offer_payment_receipt(usdt_id, 1502, "telegram-usdt-photo", "photo")[
                0
            ],
            True,
        )
        self.assertEqual(
            database.db_submit_offer_payment_receipt(visa_id, 1503, "visa-photo", "photo")[1],
            "not_waiting",
        )
        self.assertEqual(database.db_get_offer_payment(sham_id)["proof_file_id"], "telegram-photo")
        self.assertEqual(database.db_get_offer_payment(sham_pdf_id)["proof_type"], "pdf")
        self.assertEqual(database.db_get_offer_payment(usdt_id)["proof_type"], "photo")
        with database.db_lock:
            standard_rows = database.get_db().execute("SELECT COUNT(*) FROM payments").fetchone()[0]
        self.assertEqual(standard_rows, 0)

    def test_offer_payment_settings_save_updates_the_current_admin_card(self):
        from handlers.offers import _replace_admin_current_card
        from telegram import InlineKeyboardMarkup, InlineKeyboardButton

        current = "⚙️ بوابات دفع العروض المستقلة\nشام كاش — دولار: جاهزة"
        context = SimpleNamespace(
            user_data={
                "offer_admin_prompt": {"chat_id": 777, "message_id": 501},
            },
            bot=FakeBot(),
        )
        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton("رجوع", callback_data="offer_admin:home")]]
        )
        asyncio.run(
            _replace_admin_current_card(
                context, 777, current, keyboard, "HTML"
            )
        )

        self.assertEqual(context.bot.edited[-1][2], current)
        self.assertIs(context.bot.edited[-1][3]["reply_markup"], keyboard)

    def test_offer_admin_card_edits_caption_for_media_message(self):
        from handlers.offers import _replace_admin_current_card

        class MediaCardBot(FakeBot):
            async def edit_message_text(self, **kwargs):
                raise BadRequest("There is no text in the message to edit")

            async def edit_message_caption(self, **kwargs):
                self.caption_edit = kwargs

        bot = MediaCardBot()
        state = {"chat_id": 777, "message_id": 501}
        context = SimpleNamespace(user_data={"offer_admin_prompt": state}, bot=bot)
        asyncio.run(_replace_admin_current_card(context, 777, "تحديث بطاقة الإدارة"))

        self.assertEqual(bot.caption_edit["caption"], "تحديث بطاقة الإدارة")
        self.assertEqual(state["content_kind"], "caption")

    def test_offer_admin_card_replaces_non_media_message_without_text(self):
        from handlers.offers import _replace_admin_current_card

        class PlainCardBot(FakeBot):
            def __init__(self):
                super().__init__()
                self.markup_edits = []

            async def edit_message_text(self, **kwargs):
                raise BadRequest("There is no text in the message to edit")

            async def edit_message_caption(self, **kwargs):
                raise BadRequest("There is no media in the message to edit")

            async def edit_message_reply_markup(self, **kwargs):
                self.markup_edits.append(kwargs)

        bot = PlainCardBot()
        state = {"chat_id": 777, "message_id": 501}
        context = SimpleNamespace(user_data={"offer_admin_prompt": state}, bot=bot)
        asyncio.run(_replace_admin_current_card(context, 777, "بطاقة إدارية جديدة"))

        self.assertEqual(bot.sent[0][1]["text"], "بطاقة إدارية جديدة")
        self.assertEqual(state["message_id"], 7001)
        self.assertEqual(state["content_kind"], "text")
        self.assertIsNone(bot.markup_edits[0]["reply_markup"])

    def test_offer_admin_back_buttons_follow_explicit_hierarchy(self):
        from handlers.offers import (
            _offer_admin_home,
            _settings_menu,
            _offer_list,
            _offer_detail,
            _payment_log,
        )

        def back_callback(markup):
            return markup.inline_keyboard[-1][0].callback_data

        _, home_keyboard = _offer_admin_home()
        _, settings_keyboard = _settings_menu()
        _, list_keyboard = _offer_list(0)
        offer_id, _ = self._new_offer(capacity=2)
        _, detail_keyboard = _offer_detail(offer_id)
        _, log_keyboard = _payment_log(offer_id, 0)
        self.assertEqual(back_callback(home_keyboard), "offer_admin:admin_home")
        self.assertEqual(back_callback(settings_keyboard), "offer_admin:home")
        self.assertEqual(back_callback(list_keyboard), "offer_admin:home")
        self.assertEqual(back_callback(detail_keyboard), "offer_admin:list:0")
        self.assertEqual(back_callback(log_keyboard), f"offer_admin:detail:{offer_id}")

    def test_offer_navigation_and_legacy_admin_back_use_explicit_destinations(self):
        from handlers.admin import handle_admin_callback

        context = SimpleNamespace(user_data={}, bot=FakeBot())
        query = FakeQuery("offer_admin:home")
        query.message.chat_id = 777
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(777))
        asyncio.run(handle_admin_callback(update, context))
        self.assertIn("إدارة العروض", query.edits[-1][0])

        root_query = FakeQuery("offer_admin:admin_home")
        root_update = SimpleNamespace(callback_query=root_query, effective_user=FakeUser(777))
        asyncio.run(handle_admin_callback(root_update, context))
        self.assertIn("لوحة الإدارة", root_query.edits[-1][0])

        legacy_query = FakeQuery("adm_back")
        legacy_query.message.text = "🎁 إدارة العروض\n"
        legacy_update = SimpleNamespace(callback_query=legacy_query, effective_user=FakeUser(777))
        asyncio.run(handle_admin_callback(legacy_update, context))
        self.assertIn("لوحة الإدارة", legacy_query.edits[-1][0])

    def test_bot_ban_then_admin_back_rebuilds_home(self):
        target_id = 1777
        database.db_upsert_user(FakeUser(target_id, "Target"))
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        update = SimpleNamespace(
            effective_user=FakeUser(777),
            callback_query=FakeQuery(f"admin_botban:ban:{target_id}"),
        )

        asyncio.run(main.handle_callback(update, context))
        self.assertTrue(database.is_user_banned(target_id))
        self.assertIn("محظور من البوت", update.callback_query.edits[-1][0])

        back = FakeQuery("adm_main")
        back.message.text = update.callback_query.edits[-1][0]
        back_update = SimpleNamespace(callback_query=back, effective_user=FakeUser(777))
        asyncio.run(main.handle_callback(back_update, context))

        self.assertIn("لوحة الإدارة", back.edits[-1][0])
        self.assertNotIn("محظور من البوت", back.edits[-1][0])

    def test_01_fresh_schema_matches_advanced_schema(self):
        conn = database.get_db()
        expected = {
            "payments": {"phone", "updated_at", "pay_code", "reject_reason"},
            "messages_log": {"msg_type"},
            "broadcast_log": {"targets_json", "last_index", "status", "blocked_count"},
            "users": {"is_blocked", "is_banned"},
            "support_tickets": {"user_id", "status", "created_at", "closed_at"},
            "support_ticket_messages": {"ticket_id", "sender_id", "sender_role", "message"},
        }
        for table, required in expected.items():
            actual = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            self.assertTrue(required <= actual, f"{table} missing {required - actual}")

    def test_02_legacy_schema_migrates_without_data_loss(self):
        database.close_db()
        legacy_path = Path(self.temp_dir.name) / "legacy.db"
        conn = sqlite3.connect(legacy_path)
        conn.executescript("""
            CREATE TABLE users(user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, last_name TEXT,
              phone TEXT, points INTEGER DEFAULT 0, referred_by INTEGER, join_date TEXT, last_seen TEXT,
              is_banned INTEGER DEFAULT 0, sub_status TEXT DEFAULT 'none', sub_type TEXT DEFAULT '');
            CREATE TABLE payments(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, sub_type TEXT,
              pay_method TEXT, pay_code TEXT, status TEXT DEFAULT 'pending', created_at TEXT);
            CREATE TABLE messages_log(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT,
              first_name TEXT, message TEXT, created_at TEXT);
            INSERT INTO users(user_id,first_name) VALUES (456,'Existing');
        """)
        conn.commit()
        conn.close()
        database.DB_PATH = legacy_path
        database.init_db()
        row = (
            database.get_db()
            .execute("SELECT first_name,is_blocked FROM users WHERE user_id=456")
            .fetchone()
        )
        self.assertEqual(row["first_name"], "Existing")
        self.assertEqual(row["is_blocked"], 0)
        self.assertTrue(
            {"updated_at", "reject_reason"}
            <= {r[1] for r in database.get_db().execute("PRAGMA table_info(payments)")}
        )

    def test_03_payment_txid_is_inserted_once_case_insensitively(self):
        database.db_upsert_user(FakeUser())
        first_id, duplicate = database.db_insert_payment_if_new(1001, "VIP", "usdt", "TxID-ABC")
        second_id, duplicate_again = database.db_insert_payment_if_new(
            2002, "VIP", "usdt", "txid-abc"
        )
        self.assertIsNotNone(first_id)
        self.assertFalse(duplicate)
        self.assertIsNone(second_id)
        self.assertTrue(duplicate_again)
        count = database.get_db().execute("SELECT COUNT(*) FROM payments").fetchone()[0]
        self.assertEqual(count, 1)

    def test_04_payment_decision_is_atomic_and_only_pending_once(self):
        database.db_upsert_user(FakeUser())
        payment_id, _ = database.db_insert_payment_if_new(1001, "VIP", "usdt", "unique-001")
        self.assertFalse(database.db_decide_payment(payment_id, 2002, approved=True))
        self.assertTrue(database.db_decide_payment(payment_id, 1001, approved=True))
        self.assertFalse(database.db_decide_payment(payment_id, 1001, approved=False))
        row = (
            database.get_db()
            .execute("SELECT status FROM payments WHERE id=?", (payment_id,))
            .fetchone()
        )
        user = (
            database.get_db().execute("SELECT sub_status FROM users WHERE user_id=1001").fetchone()
        )
        self.assertEqual(row["status"], "approved")
        self.assertEqual(user["sub_status"], "active")

    def test_05_non_admin_cannot_trigger_admin_callback(self):
        database.db_upsert_user(FakeUser())
        payment_id, _ = database.db_insert_payment_if_new(1001, "VIP", "usdt", "admin-check")
        query = FakeQuery(f"adm_pay_ok:{payment_id}:1001:0")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(9000))
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        asyncio.run(main.handle_callback(update, context))
        status = (
            database.get_db()
            .execute("SELECT status FROM payments WHERE id=?", (payment_id,))
            .fetchone()[0]
        )
        self.assertEqual(status, "pending")
        self.assertEqual(len(query.answers), 1)

    def test_vip_full_opens_payment_details_without_intermediate_screen(self):
        from handlers import user as user_handler

        user = FakeUser(8210)
        database.db_upsert_user(user)
        query = FakeQuery("vip_full")
        update = SimpleNamespace(callback_query=query, effective_user=user)
        context = SimpleNamespace(user_data={}, bot=FakeBot())

        asyncio.run(user_handler.handle_callback(update, context))

        response = query.edits[-1][0]
        self.assertIn("USDT", response)
        self.assertIn("BEP20", response)
        self.assertIn("TRC20", response)
        self.assertIn("TxID", response)
        self.assertNotIn("الاشتراك الفوري", response)
        self.assertEqual(context.user_data["pay_method"], "usdt")
        self.assertEqual(context.user_data["sub_type"], "VIP")
        self.assertTrue(context.user_data["waiting_code"])
        back_button = query.edits[-1][1]["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(back_button.callback_data, "private_channels")

    def test_variable_payment_buttons_persist_without_overwriting_legacy_url(self):
        database.db_set_variable_payment_url("https://legacy.example/pay")
        buttons = [
            {"label": "دفع", "url": "https://example.com/pay", "style": "success"},
            {"label": "الدعم", "url": "https://example.com/help", "style": "danger"},
        ]
        database.db_set_variable_payment_buttons(buttons, "vertical")

        details = database.db_get_variable_payment_details()
        self.assertEqual(details["url"], "https://legacy.example/pay")
        self.assertEqual(details["buttons"], buttons)
        self.assertEqual(details["button_layout"], "vertical")
        with self.assertRaises(ValueError):
            database.db_set_variable_payment_buttons(buttons * 2, "horizontal")

    def test_variable_payment_details_render_custom_buttons_and_vertical_layout(self):
        from handlers import user as user_handler

        database.db_set_variable_payment_details("تعليمات الدفع", [])
        database.db_set_variable_payment_buttons(
            [
                {"label": "ادفع", "url": "https://example.com/pay", "style": "success"},
                {"label": "تواصل", "url": "https://example.com/help", "style": "danger"},
            ],
            "vertical",
        )
        message = FakeMessage()
        update = SimpleNamespace(
            effective_user=FakeUser(8510),
            effective_chat=SimpleNamespace(type="private"),
            message=message,
            callback_query=None,
            update_id=8510,
        )
        context = SimpleNamespace(
            user_data={}, args=["payment_details"], bot=FakeBot()
        )

        asyncio.run(user_handler.cmd_start(update, context))

        keyboard = message.replies[-1][1]["reply_markup"]
        self.assertEqual(len(keyboard.inline_keyboard), 2)
        self.assertEqual(keyboard.inline_keyboard[0][0].text, "ادفع")
        self.assertEqual(keyboard.inline_keyboard[0][0].style, "success")
        self.assertEqual(keyboard.inline_keyboard[1][0].style, "danger")
        self.assertEqual(keyboard.inline_keyboard[1][0].url, "https://example.com/help")

    def test_admin_can_change_variable_payment_button_layout(self):
        from handlers import admin as admin_handler

        database.db_set_variable_payment_buttons(
            [{"label": "دفع", "url": "https://example.com/pay", "style": "primary"}],
            "horizontal",
        )
        query = FakeQuery("adm_vd:layout_vertical")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(777))
        context = SimpleNamespace(user_data={})

        asyncio.run(admin_handler.handle_admin_callback(update, context))

        self.assertEqual(database.db_get_variable_payment_details()["button_layout"], "vertical")

    def test_variable_payment_admin_input_adds_and_edits_button(self):
        from handlers import payment as payment_handler

        context = SimpleNamespace(
            user_data={
                "admin_action": {
                    "type": "variable_details",
                    "field": "button",
                    "mode": "add",
                }
            }
        )
        update = SimpleNamespace(message=FakeMessage("بوابة الدفع\nhttps://example.com/pay"))
        consumed = asyncio.run(
            payment_handler.process_payment_gateway_admin_input(
                update, context, "بوابة الدفع\nhttps://example.com/pay"
            )
        )
        self.assertTrue(consumed)
        from handlers import admin as admin_handler

        query = FakeQuery("adm_vd:button_style:0:success")
        asyncio.run(
            admin_handler.handle_admin_callback(
                SimpleNamespace(callback_query=query, effective_user=FakeUser(777)),
                SimpleNamespace(user_data={}),
            )
        )

        context.user_data["admin_action"] = {
            "type": "variable_details",
            "field": "button",
            "mode": "edit",
            "index": 0,
        }
        update.message = FakeMessage("دفع الآن\nhttps://example.com/checkout")
        asyncio.run(
            payment_handler.process_payment_gateway_admin_input(
                update, context, "دفع الآن\nhttps://example.com/checkout"
            )
        )

        button = database.db_get_variable_payment_details()["buttons"][0]
        self.assertEqual(button, {
            "label": "دفع الآن",
            "url": "https://example.com/checkout",
            "style": "success",
        })

    def test_06_payment_input_escapes_markdown_and_duplicate_sends_no_admin_alert(self):
        user = FakeUser(1001, "Name_[x]")
        bot = FakeBot()
        context = SimpleNamespace(
            user_data={"waiting_code": True, "pay_method": "usdt", "sub_type": "VIP"}, bot=bot
        )
        first_message = FakeMessage("https://example.test/tx?id=1&tag=*x*")
        update = SimpleNamespace(effective_user=user, message=first_message)
        asyncio.run(main.handle_text(update, context))
        self.assertEqual(len(bot.sent), 1)
        self.assertIn(r"\*x\*", bot.sent[0][1]["text"])
        self.assertEqual(len(first_message.replies), 1)
        duplicate_message = FakeMessage("https://example.test/tx?id=1&tag=*x*")
        update.message = duplicate_message
        asyncio.run(main.handle_text(update, context))
        self.assertEqual(len(bot.sent), 1)
        self.assertFalse(context.user_data["waiting_code"])
        self.assertEqual(
            database.get_db().execute("SELECT COUNT(*) FROM payments").fetchone()[0], 1
        )

    def test_07_overlong_txid_is_not_persisted_or_forwarded(self):
        bot = FakeBot()
        context = SimpleNamespace(user_data={"waiting_code": True}, bot=bot)
        message = FakeMessage("x" * (database.MAX_TXID_LENGTH + 1))
        update = SimpleNamespace(effective_user=FakeUser(), message=message)
        asyncio.run(main.handle_text(update, context))
        self.assertEqual(bot.sent, [])
        self.assertEqual(
            database.get_db().execute("SELECT COUNT(*) FROM payments").fetchone()[0], 0
        )
        self.assertTrue(context.user_data["waiting_code"])

    def test_08_broadcast_progress_resumes_and_marks_blocked_user(self):
        database.db_upsert_user(FakeUser(1001))
        database.db_upsert_user(FakeUser(1002))
        targets = [1001, 1002]
        broadcast_entities = [
            {"type": "bold", "offset": 0, "length": 5},
            {"type": "text_link", "offset": 0, "length": 5, "url": "https://example.com"},
        ]
        broadcast_id = database.db_create_broadcast(
            777, "hello users", targets, entities=broadcast_entities
        )
        bot = FakeBot(forbidden_ids={1002})
        status_message = FakeStatusMessage()
        asyncio.run(
            main.run_broadcast(
                bot, broadcast_id, "hello users", targets, 0, 0, 0,
                status_message, entities=broadcast_entities,
            )
        )
        record = (
            database.get_db()
            .execute(
                "SELECT last_index,sent_count,fail_count,status FROM broadcast_log WHERE id=?",
                (broadcast_id,),
            )
            .fetchone()
        )
        blocked = (
            database.get_db()
            .execute("SELECT is_blocked FROM users WHERE user_id=1002")
            .fetchone()[0]
        )
        self.assertEqual(tuple(record), (2, 1, 1, "completed"))
        self.assertEqual(blocked, 1)
        saved_entities = database.get_db().execute(
            "SELECT entities_json FROM broadcast_log WHERE id=?", (broadcast_id,)
        ).fetchone()[0]
        self.assertEqual(json.loads(saved_entities), broadcast_entities)
        self.assertEqual(bot.sent[0][1]["text"], "hello users")
        self.assertEqual(len(status_message.edits), 1)

    def test_09_welcome_copy_includes_formatted_first_name(self):
        welcome = main.TEXT["welcome"].format(first_name="Alice")

        self.assertTrue(welcome.startswith("✨ *أهـلاً و سـهـلاً Alice!* ✨"))
        self.assertNotIn("{first_name}", welcome)

    def test_10_public_channels_are_grouped_behind_one_main_menu_button(self):
        markup = main.build_channels_keyboard()
        rows = markup.inline_keyboard
        self.assertEqual(rows[0][0].text, "🆓 الـقـنـوات الـمـجـانـيـة 🆓")
        self.assertEqual(rows[0][0].callback_data, "public_channels")
        callbacks = [button.callback_data for row in rows for button in row]
        self.assertIn("private_channels", callbacks)
        self.assertIn("gift_code", callbacks)
        self.assertIn("subscription_status", callbacks)
        self.assertIn("support", callbacks)
        self.assertNotIn("private_sub", callbacks)

    def test_public_channels_subpage_lists_all_channels_and_back_button(self):
        from handlers.common import build_public_channels_keyboard
        from handlers.user import show_public_channels

        channels = [
            {"name": f"Channel {index}", "url": f"https://t.me/channel_{index}"}
            for index in range(1, 5)
        ]
        with patch("handlers.common.load_public_channels", return_value=channels):
            markup = build_public_channels_keyboard()

        buttons = [button for row in markup.inline_keyboard for button in row]
        channel_buttons = [button for button in buttons if button.url]
        self.assertEqual([button.url for button in channel_buttons], [item["url"] for item in channels])
        self.assertTrue(all(1 <= len(row) <= 3 for row in markup.inline_keyboard[:-1]))
        self.assertEqual(markup.inline_keyboard[-1][0].callback_data, "main_menu")

        query = FakeQuery("public_channels")
        update = SimpleNamespace(callback_query=query, effective_message=query.message)
        with patch("handlers.common.load_public_channels", return_value=channels):
            asyncio.run(show_public_channels(update, SimpleNamespace()))
        self.assertIn("القنوات العامة المجانية", query.edits[0][0])

    def test_11_start_command_renders_welcome_and_keyboard(self):
        user = FakeUser(1101, "Alice")
        message = FakeMessage()
        update = SimpleNamespace(effective_user=user, message=message)
        context = SimpleNamespace(
            user_data={"gift_waiting_code": True, "waiting_code": True}, args=[]
        )
        asyncio.run(main.cmd_start(update, context))
        self.assertEqual(message.replies[0][0], main.TEXT["welcome"].format(first_name="Alice"))
        self.assertIsNotNone(message.replies[0][1]["reply_markup"])
        self.assertEqual(message.replies[0][1]["parse_mode"], main.ParseMode.MARKDOWN)
        self.assertFalse(context.user_data.get("waiting_code", False))
        self.assertNotIn("gift_waiting_code", context.user_data)
        asyncio.run(main.cmd_start(update, SimpleNamespace(user_data={}, args=[])))

    def test_start_home_deep_link_opens_the_main_welcome_screen(self):
        from handlers.common import BOT_HOME_START_PAYLOAD

        user = FakeUser(1102, "Home_Link_User")
        message = FakeMessage()
        update = SimpleNamespace(effective_user=user, message=message)
        context = SimpleNamespace(user_data={}, args=[BOT_HOME_START_PAYLOAD])

        asyncio.run(main.cmd_start(update, context))

        self.assertEqual(
            message.replies[0][0],
            main.TEXT["welcome"].format(first_name="Home\\_Link\\_User"),
        )
        self.assertIsNotNone(message.replies[0][1]["reply_markup"])

    def test_start_deep_links_open_requested_channel_and_subscription_pages(self):
        opened_pages = []

        async def open_public_channels(update, context):
            opened_pages.append("public_channels")

        async def open_vip_payment(update, context):
            opened_pages.append("vip_full")

        async def open_individual_channels(update, context):
            opened_pages.append("individual_channels")

        payloads = ["public_channels", "vip_full", "individual_channels"]
        with (
            patch("handlers.user.show_public_channels", new=open_public_channels),
            patch("handlers.user.show_vip_payment_details", new=open_vip_payment),
            patch(
                "handlers.user.show_individual_channel_menu",
                new=open_individual_channels,
            ),
        ):
            for index, payload in enumerate(payloads):
                update = SimpleNamespace(
                    effective_user=FakeUser(1120 + index), message=FakeMessage()
                )
                context = SimpleNamespace(user_data={}, args=[payload])
                asyncio.run(main.cmd_start(update, context))

        self.assertEqual(opened_pages, payloads)

    def test_active_vip_direct_subscription_links_show_already_subscribed_notice(self):
        for index, payload in enumerate(("vip_full", "individual_channels")):
            user = FakeUser(1130 + index)
            database.db_upsert_user(user)
            database.db_extend_subscription(user.id, 777, 30)
            message = FakeMessage()
            update = SimpleNamespace(
                effective_user=user, message=message, callback_query=None
            )
            context = SimpleNamespace(user_data={}, args=[payload])

            asyncio.run(main.cmd_start(update, context))

            text, options = message.replies[0]
            self.assertIn("أنت مشترك VIP بالفعل", text)
            callbacks = [
                button.callback_data
                for row in options["reply_markup"].inline_keyboard
                for button in row
            ]
            self.assertIn("private_channels", callbacks)
            self.assertNotIn("waiting_code", context.user_data)

    def test_waiting_input_cancel_handler_is_awaitable(self):
        update = SimpleNamespace(effective_user=FakeUser(1151), callback_query=None)
        context = SimpleNamespace(user_data={"gift_waiting_code": True, "waiting_code": True})

        asyncio.run(main.clear_waiting_inputs(update, context))

        self.assertFalse(context.user_data["waiting_code"])
        self.assertNotIn("gift_waiting_code", context.user_data)

    def test_12_help_command_points_to_support_memos(self):
        message = FakeMessage()
        update = SimpleNamespace(effective_user=FakeUser(1201), message=message)
        asyncio.run(main.cmd_help(update, SimpleNamespace(user_data={})))
        self.assertIn("تواصل معنا", message.replies[0][0])
        self.assertNotIn("@VNBNV", message.replies[0][0])

    def test_13_admin_approval_callback_notifies_user_and_replay_is_ignored(self):
        database.db_upsert_user(FakeUser(1301))
        payment_id, _ = database.db_insert_payment_if_new(1301, "VIP", "usdt", "approve-once")
        bot = FakeBot()
        context = SimpleNamespace(user_data={}, bot=bot)
        update = SimpleNamespace(
            effective_user=FakeUser(777),
            callback_query=FakeQuery(f"adm_pay_ok:{payment_id}:1301:notice"),
        )
        asyncio.run(main.handle_callback(update, context))
        self.assertEqual(len(bot.sent), 0)
        choice_buttons = [
            button
            for row in update.callback_query.edits[0][1]["reply_markup"].inline_keyboard
            for button in row
        ]
        full_choice = next(
            button for button in choice_buttons if "adm_pay_accept_full:" in button.callback_data
        )
        update.callback_query = FakeQuery(full_choice.callback_data)
        asyncio.run(main.handle_callback(update, context))
        self.assertEqual(len(bot.sent), 3)
        self.assertEqual(
            bot.sent[2][1]["reply_markup"].keyboard[0][0].text,
            "✅ تــأكــيــد ✅",
        )
        self.assertIn("الموافقة الكاملة", update.callback_query.edits[0][0])
        replay = FakeQuery(f"adm_pay_ok:{payment_id}:1301:notice")
        update.callback_query = replay
        asyncio.run(main.handle_callback(update, context))
        self.assertEqual(len(bot.sent), 3)
        self.assertIn("هذا الطلب لم يعد معلقًا", replay.edits[0][0])

    def test_partial_acceptance_shows_status_without_activation_or_phone_keyboard(self):
        user = FakeUser(1302, "Partial_User")
        database.db_upsert_user(user)
        payment_id, _ = database.db_insert_payment_if_new(user.id, "VIP", "usdt", "partial-approve")
        bot = FakeBot()
        context = SimpleNamespace(user_data={}, bot=bot)
        update = SimpleNamespace(
            effective_user=FakeUser(777),
            callback_query=FakeQuery(f"adm_pay_ok:{payment_id}:{user.id}:notice"),
        )
        asyncio.run(main.handle_callback(update, context))
        buttons = [
            button
            for row in update.callback_query.edits[0][1]["reply_markup"].inline_keyboard
            for button in row
        ]
        partial_choice = next(
            button for button in buttons if "adm_pay_accept_partial:" in button.callback_data
        )
        update.callback_query = FakeQuery(partial_choice.callback_data)
        asyncio.run(main.handle_callback(update, context))
        self.assertEqual(len(bot.sent), 0)
        self.assertEqual(context.user_data["admin_action"], "payment_partial_amounts")
        amount_update = SimpleNamespace(
            effective_user=FakeUser(777),
            message=FakeMessage("10-5-USD-دفعة أولى"),
        )
        asyncio.run(main.handle_text(amount_update, context))
        self.assertEqual(database.db_get_subscription_status(user.id)["status"], "pending")
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("قيد إكمال الدفع", bot.sent[0][1]["text"])
        self.assertIn("المبلغ المدفوع: <b>10 USD</b>", bot.sent[0][1]["text"])
        self.assertIn("المبلغ المتبقي: <b>5 USD</b>", bot.sent[0][1]["text"])
        self.assertFalse(hasattr(bot.sent[0][1]["reply_markup"], "inline_keyboard"))
        payment_status = database.db_get_subscription_status(user.id)["payment_status"]
        self.assertEqual(payment_status["paid_amount"], "10")
        self.assertEqual(payment_status["remaining_amount"], "5")

        user_update = SimpleNamespace(
            effective_user=user, callback_query=FakeQuery("subscription_status")
        )
        asyncio.run(main.handle_callback(user_update, SimpleNamespace(user_data={}, bot=bot)))
        self.assertIn("قيد المعالجة", user_update.callback_query.edits[0][0])
        self.assertIn("دفعت: <b>10 USD</b>", user_update.callback_query.edits[0][0])
        self.assertIn("المبلغ المتبقي: <b>5 USD</b>", user_update.callback_query.edits[0][0])
        status_callbacks = [
            button.callback_data
            for row in user_update.callback_query.edits[0][1]["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertNotIn("subscription_pending", status_callbacks)
        user_update.callback_query = FakeQuery("subscription_pending")
        asyncio.run(main.handle_callback(user_update, SimpleNamespace(user_data={}, bot=bot)))
        self.assertIn("قيد المعالجة", user_update.callback_query.edits[0][0])

    def test_partial_acceptance_invalid_input_and_cancel_keep_payment_pending(self):
        user = FakeUser(1303, "Partial_Invalid")
        database.db_upsert_user(user)
        payment_id, _ = database.db_insert_payment_if_new(user.id, "VIP", "usdt", "partial-invalid")
        bot = FakeBot()
        context = SimpleNamespace(
            user_data={
                "admin_action": "payment_partial_amounts",
                "payment_partial_acceptance": {
                    "payment_id": payment_id,
                    "user_id": user.id,
                    "page": 0,
                    "source": "notice",
                },
            },
            bot=bot,
        )
        invalid_update = SimpleNamespace(
            effective_user=FakeUser(777), message=FakeMessage("10;;USD")
        )
        asyncio.run(main.handle_text(invalid_update, context))
        self.assertEqual(database.db_get_payment_status(payment_id, user.id), "pending")
        self.assertEqual(context.user_data["admin_action"], "payment_partial_amounts")
        self.assertIn("الصيغة غير صحيحة", invalid_update.message.replies[0][0])

        cancel_update = SimpleNamespace(
            effective_user=FakeUser(777), callback_query=FakeQuery("adm_pending")
        )
        asyncio.run(main.handle_callback(cancel_update, context))
        self.assertNotIn("payment_partial_acceptance", context.user_data)
        self.assertNotIn("admin_action", context.user_data)
        self.assertEqual(database.db_get_payment_status(payment_id, user.id), "pending")

    def test_subscription_can_be_granted_silently_as_full_or_partial(self):
        full_user = FakeUser(1310, "Quiet_Full")
        partial_user = FakeUser(1311, "Quiet_Partial")
        database.db_upsert_user(full_user)
        database.db_upsert_user(partial_user)
        bot = FakeBot()
        context = SimpleNamespace(user_data={}, bot=bot)

        full_update = SimpleNamespace(
            effective_user=FakeUser(777),
            callback_query=FakeQuery(f"adm_sub:quiet_full:{full_user.id}"),
        )
        asyncio.run(main.handle_callback(full_update, context))
        self.assertEqual(database.db_get_subscription_status(full_user.id)["status"], "active")
        self.assertIn("دون إرسال إشعار", full_update.callback_query.edits[0][0])
        self.assertEqual(bot.sent, [])

        partial_update = SimpleNamespace(
            effective_user=FakeUser(777),
            callback_query=FakeQuery(f"adm_sub:quiet_partial:{partial_user.id}"),
        )
        asyncio.run(main.handle_callback(partial_update, context))
        self.assertEqual(context.user_data["admin_action"]["action"], "quiet_partial")
        amount_update = SimpleNamespace(
            effective_user=FakeUser(777), message=FakeMessage("25-25-USD")
        )
        asyncio.run(main.handle_text(amount_update, context))
        partial_status = database.db_get_subscription_detail(partial_user.id)
        self.assertEqual(partial_status["status"], "active")
        self.assertEqual(partial_status["payment_status"]["paid_amount"], "25")
        self.assertEqual(partial_status["payment_status"]["remaining_amount"], "25")
        self.assertEqual(partial_status["payment_status"]["currency"], "USD")
        self.assertEqual(bot.sent, [])

        user_update = SimpleNamespace(
            effective_user=partial_user,
            callback_query=FakeQuery("subscription_status"),
        )
        asyncio.run(
            main.handle_callback(user_update, SimpleNamespace(user_data={}, bot=bot))
        )
        status_text = user_update.callback_query.edits[0][0]
        self.assertIn("مشترك VIP — دفعة جزئية", status_text)
        self.assertIn("دفعت: <b>25 USD</b>", status_text)
        self.assertIn("المبلغ المتبقي: <b>25 USD</b>", status_text)
        self.assertIn("إكمال المبلغ المتبقي", status_text)

    def test_14_support_and_start_callbacks_remain_functional(self):
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        update = SimpleNamespace(effective_user=FakeUser(1401))
        support = FakeQuery("support")
        update.callback_query = support
        asyncio.run(main.handle_callback(update, context))
        self.assertIn("المحادثة مع الدعم", support.edits[0][0])
        support_buttons = [
            button for row in support.edits[0][1]["reply_markup"].inline_keyboard for button in row
        ]
        self.assertIn("main_menu", [button.callback_data for button in support_buttons])
        self.assertFalse(any(button.url for button in support_buttons))
        context.user_data.update(
            {
                "admin_action": "broadcast_normal",
                "waiting_code": True,
                "broadcast_flow": {"message": "pending"},
            }
        )
        start = FakeQuery("main_menu")
        update.callback_query = start
        asyncio.run(main.handle_callback(update, context))
        self.assertTrue(start.edits)
        self.assertIn("Test", start.edits[0][0])
        self.assertIsNotNone(start.edits[0][1].get("reply_markup"))
        main_keyboard = start.edits[0][1]["reply_markup"].inline_keyboard
        self.assertTrue(
            any(button.callback_data == "support" for row in main_keyboard for button in row)
        )
        self.assertNotIn("admin_action", context.user_data)
        self.assertNotIn("broadcast_flow", context.user_data)
        self.assertFalse(context.user_data["waiting_code"])

    def test_any_button_cancels_all_pending_message_input_modes(self):
        user = FakeUser(1410)
        conversation = database.db_get_or_create_support_conversation(
            user.id, user.username or "", user.first_name or ""
        )
        database.db_set_support_conversation_view(
            int(conversation["id"]), "user", user.id, user.id, 501, True
        )
        context = SimpleNamespace(
            user_data={
                "waiting_code": True,
                "gift_waiting_code": True,
                "gift_waiting_phone": True,
                "gift_offer_url": "https://offers.example.test/1",
                "temporary_payment_token": "token",
                "pay_method": "usdt",
                "sub_type": "VIP",
                "offer_waiting_payment_id": 14,
                "offer_admin_flow": {"kind": "offer_default"},
            },
            bot=FakeBot(),
        )
        update = SimpleNamespace(effective_user=user, callback_query=FakeQuery("noop"))

        asyncio.run(main.handle_callback(update, context))

        self.assertFalse(context.user_data["waiting_code"])
        for key in (
            "gift_waiting_code",
            "gift_waiting_phone",
            "gift_offer_url",
            "temporary_payment_token",
            "pay_method",
            "sub_type",
            "offer_waiting_payment_id",
            "offer_admin_flow",
        ):
            self.assertNotIn(key, context.user_data)
        self.assertIsNone(database.db_get_pending_support_input("user", user.id))

    def test_15_regular_link_message_is_escaped_before_admin_forwarding(self):
        bot = FakeBot()
        message = FakeMessage("[click](https://example.test/a_b) and *bold*")
        update = SimpleNamespace(effective_user=FakeUser(1501), message=message)
        context = SimpleNamespace(user_data={}, bot=bot)
        asyncio.run(main.handle_text(update, context))
        self.assertEqual(len(bot.sent), 1)
        forwarded = bot.sent[0][1]["text"]
        self.assertIn(r"\[click\]", forwarded)
        self.assertIn(r"\*bold\*", forwarded)

    def test_16_payment_rejection_reason_is_saved_and_decision_is_one_time(self):
        database.db_upsert_user(FakeUser(1601, "Reject_Test"))
        payment_id, duplicate = database.db_insert_payment_if_new(
            1601, "VIP", "usdt", "reject-reason-1601"
        )
        self.assertFalse(duplicate)
        self.assertTrue(
            database.db_decide_payment(
                payment_id,
                1601,
                approved=False,
                reject_reason="إثبات الدفع غير واضح",
            )
        )
        self.assertFalse(
            database.db_decide_payment(
                payment_id,
                1601,
                approved=False,
                reject_reason="محاولة ثانية",
            )
        )
        payment = (
            database.get_db()
            .execute("SELECT status,reject_reason FROM payments WHERE id=?", (payment_id,))
            .fetchone()
        )
        self.assertEqual(payment["status"], "rejected")
        self.assertEqual(payment["reject_reason"], "إثبات الدفع غير واضح")
        self.assertEqual(database.db_get_stats()["rejected_total"], 1)

    def test_17_payment_filters_search_names_codes_and_statuses(self):
        database.db_upsert_user(FakeUser(1701, "Filter_Name", "filter_user"))
        database.db_upsert_user(FakeUser(1702, "Other_Name", "other_user"))
        first_id, _ = database.db_insert_payment_if_new(1701, "VIP", "usdt", "searchable-code-1701")
        second_id, _ = database.db_insert_payment_if_new(
            1702, "VIP", "visa", "searchable-code-1702"
        )
        self.assertTrue(database.db_decide_payment(first_id, 1701, approved=True))
        self.assertEqual(database.db_count_payments("pending"), 1)
        self.assertEqual(database.db_count_payments("approved"), 1)
        self.assertEqual(database.db_count_payments("all"), 2)
        matches = database.db_get_payments(status="all", query="searchable-code-1702", limit=10)
        self.assertEqual([row["id"] for row in matches], [second_id])
        named_matches = database.db_get_payments(status="pending", query="other_user", limit=10)
        self.assertEqual([row["user_id"] for row in named_matches], [1702])

    def test_18_broadcast_blocked_count_is_persisted_with_progress(self):
        broadcast_id = database.db_create_broadcast(777, "report", [1801, 1802])
        database.db_broadcast_progress(
            broadcast_id,
            last_index=2,
            sent_count=1,
            fail_count=1,
            blocked_count=1,
        )
        row = (
            database.get_db()
            .execute(
                "SELECT last_index,sent_count,fail_count,blocked_count FROM broadcast_log WHERE id=?",
                (broadcast_id,),
            )
            .fetchone()
        )
        self.assertEqual(tuple(row), (2, 1, 1, 1))

    def test_19_one_permanent_conversation_and_legacy_migration_is_idempotent(self):
        user = FakeUser(1901, "Memo_User")
        created_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with database.db_lock:
            conn = database.get_db()
            cursor = conn.execute(
                """INSERT INTO support_tickets
                   (user_id,username,first_name,status,created_at,updated_at)
                   VALUES (?,?,?,'waiting_admin',?,?)""",
                (user.id, user.username, user.first_name, created_at, created_at),
            )
            ticket_id = int(cursor.lastrowid)
            conn.execute(
                """INSERT INTO support_ticket_messages
                   (ticket_id,sender_id,sender_role,message,created_at)
                   VALUES (?,?,'user',?,?)""",
                (ticket_id, user.id, "رسالة قديمة محفوظة", created_at),
            )
            conn.execute(
                """INSERT INTO support_ticket_messages
                   (ticket_id,sender_id,sender_role,message,created_at)
                   VALUES (?,?,'admin',?,?)""",
                (ticket_id, 777, "رد قديم", created_at),
            )
            conn.commit()
        database.init_db()
        conversation = database.db_get_user_support_conversation(user.id)
        self.assertIsNotNone(conversation)
        conversation_id = int(conversation["id"])
        migrated_messages = database.db_get_support_conversation_messages(conversation_id)
        self.assertEqual(
            [row["message"] for row in migrated_messages],
            ["رسالة قديمة محفوظة", "رد قديم"],
        )
        database.init_db()
        same = database.db_get_user_support_conversation(user.id)
        self.assertIsNotNone(same)
        self.assertEqual(same["id"], conversation_id)
        messages = database.db_get_support_conversation_messages(conversation_id)
        self.assertEqual([row["message"] for row in messages], ["رسالة قديمة محفوظة", "رد قديم"])
        self.assertEqual(database.db_count_support_conversations(), 1)

    def test_healthcheck_is_admin_only_and_detects_missing_background_jobs(self):
        from telegram.ext import CommandHandler
        from handlers.healthcheck import (
            REQUIRED_COMMANDS,
            REQUIRED_JOB_NAMES,
            cmd_healthcheck,
            collect_health_checks,
            startup_healthcheck_job,
        )

        async def dummy_command(update, context):
            return None

        class HealthBot(FakeBot):
            async def get_me(self, **kwargs):
                return SimpleNamespace(id=42)

        class HealthMessage(FakeMessage):
            async def reply_text(self, text, **kwargs):
                self.progress_message = await super().reply_text(text, **kwargs)
                return self.progress_message

        class HealthJobQueue:
            def __init__(self, names):
                self.scheduler = SimpleNamespace(running=True)
                self._jobs = [SimpleNamespace(name=name) for name in names]

            def jobs(self):
                return list(self._jobs)

        bot = HealthBot()
        job_queue = HealthJobQueue(REQUIRED_JOB_NAMES)
        application = SimpleNamespace(
            bot=bot,
            handlers={
                1: [CommandHandler(command, dummy_command) for command in REQUIRED_COMMANDS]
            },
            error_handlers={main.global_error_handler: False},
            job_queue=job_queue,
        )

        unauthorized_message = FakeMessage()
        unauthorized_update = SimpleNamespace(
            effective_user=FakeUser(9999), effective_message=unauthorized_message
        )
        asyncio.run(cmd_healthcheck(unauthorized_update, SimpleNamespace()))
        self.assertEqual(unauthorized_message.replies, [])

        with patch("handlers.healthcheck.validate_config"):
            checks = asyncio.run(collect_health_checks(application))
            admin_message = HealthMessage()
            admin_update = SimpleNamespace(
                effective_user=FakeUser(777), effective_message=admin_message
            )

            async def collect_after_progress(app):
                self.assertEqual(
                    admin_message.replies[0][0],
                    "⏳ جارٍ فحص حالة البوت، يرجى الانتظار...",
                )
                return checks

            with patch(
                "handlers.healthcheck.collect_health_checks",
                new=collect_after_progress,
            ):
                asyncio.run(
                    cmd_healthcheck(
                        admin_update,
                        SimpleNamespace(application=application),
                    )
                )
            asyncio.run(startup_healthcheck_job(SimpleNamespace(application=application)))

        self.assertTrue(all(ok for _, ok, _ in checks), checks)
        self.assertIn(
            "نجحت الفحوص الأساسية كلها (6)",
            admin_message.progress_message.edits[0][0],
        )
        self.assertEqual([chat_id for chat_id, _ in bot.sent], [777])

        job_queue._jobs.pop()
        with patch("handlers.healthcheck.validate_config"):
            checks_with_missing_job = asyncio.run(collect_health_checks(application))
        job_check = next(check for check in checks_with_missing_job if check[0] == "المهام الخلفية")
        self.assertFalse(job_check[1])
        self.assertIn("مهام ناقصة", job_check[2])

    def test_20_user_support_input_is_saved_deleted_and_existing_message_updated(self):
        user = FakeUser(2001, "Ticket_User")
        database.db_upsert_user(user)
        conversation = database.db_get_or_create_support_conversation(
            user.id, user.username, user.first_name
        )
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        update = SimpleNamespace(effective_user=user)
        query = FakeQuery("support")
        update.callback_query = query
        asyncio.run(main.handle_callback(update, context))
        self.assertIn("المحادثة مع الدعم", query.edits[0][0])
        send_query = FakeQuery(f"conversation:send:{conversation['id']}")
        update.callback_query = send_query
        asyncio.run(main.handle_callback(update, context))
        pending = database.db_get_pending_support_input("user", user.id)
        self.assertIsNotNone(pending)
        message = FakeMessage("أواجه مشكلة في الاشتراك")
        update.message = message
        update.effective_message = message
        asyncio.run(main.handle_text(update, context))
        saved = database.db_get_support_conversation_messages(conversation["id"])
        self.assertEqual(saved[-1]["message"], "أواجه مشكلة في الاشتراك")
        self.assertTrue(message.deleted)
        self.assertEqual(message.replies, [])
        self.assertTrue(context.bot.edited)
        self.assertEqual(context.bot.edited[0][1], send_query.message.message_id)
        self.assertIsNotNone(database.db_get_pending_support_input("user", user.id))

    def test_21_admin_can_reply_in_persistent_conversation_and_user_view_is_refreshed(self):
        user = FakeUser(2101, "Admin_Ticket_User")
        database.db_upsert_user(user)
        conversation = database.db_get_or_create_support_conversation(
            user.id, user.username, user.first_name
        )
        database.db_add_support_conversation_message(conversation["id"], user.id, "user", "طلب دعم")
        database.db_set_support_conversation_view(
            conversation["id"], "user", user.id, user.id, 3001, False
        )
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        update = SimpleNamespace(effective_user=FakeUser(777))
        panel_query = FakeQuery("adm_conversations:0")
        update.callback_query = panel_query
        asyncio.run(main.handle_callback(update, context))
        self.assertIn(str(user.id), panel_query.edits[0][0])
        view_query = FakeQuery(f"adm_conversation:view:{conversation['id']}:0")
        update.callback_query = view_query
        asyncio.run(main.handle_callback(update, context))
        reply_query = FakeQuery(f"adm_conversation:send:{conversation['id']}")
        update.callback_query = reply_query
        asyncio.run(main.handle_callback(update, context))
        self.assertIsNotNone(database.db_get_pending_support_input("admin", 777))
        message = FakeMessage("سأراجع طلبك الآن")
        update.message = message
        update.effective_message = message
        asyncio.run(main.handle_text(update, context))
        messages = database.db_get_support_conversation_messages(conversation["id"])
        self.assertEqual(messages[-1]["message"], "سأراجع طلبك الآن")
        self.assertEqual(messages[-1]["sender_role"], "admin")
        self.assertTrue(message.deleted)
        self.assertEqual(len(context.bot.sent), 1)
        self.assertTrue(context.bot.edited)
        self.assertEqual(database.db_get_pending_support_input("admin", 777), None)

    def test_22_support_message_remains_saved_when_telegram_delete_fails(self):
        from telegram.error import Forbidden

        user = FakeUser(2201, "Delete_Failure_User")
        database.db_upsert_user(user)
        conversation = database.db_get_or_create_support_conversation(
            user.id, user.username, user.first_name
        )
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        update = SimpleNamespace(effective_user=user)
        send_query = FakeQuery(f"conversation:send:{conversation['id']}")
        update.callback_query = send_query
        asyncio.run(main.handle_callback(update, context))

        message = FakeMessage("احفظ الرسالة قبل محاولة حذفها")

        async def deny_delete():
            raise Forbidden("message cannot be deleted")

        message.delete = deny_delete
        update.message = message
        update.effective_message = message
        asyncio.run(main.handle_text(update, context))

        saved = database.db_get_support_conversation_messages(conversation["id"])
        self.assertEqual(saved[-1]["message"], "احفظ الرسالة قبل محاولة حذفها")
        self.assertFalse(message.deleted)

    def test_23_support_photo_without_caption_is_saved_and_copied_to_admin(self):
        user = FakeUser(2202, "Media_Support_User")
        database.db_upsert_user(user)
        conversation = database.db_get_or_create_support_conversation(
            user.id, user.username, user.first_name
        )
        bot = FakeBot()
        context = SimpleNamespace(user_data={}, bot=bot)
        update = SimpleNamespace(effective_user=user)
        query = FakeQuery(f"conversation:send:{conversation['id']}")
        update.callback_query = query
        asyncio.run(main.handle_callback(update, context))

        message = FakeMessage()
        message.photo = [SimpleNamespace(file_id="fake-photo")]
        update.message = message
        update.effective_message = message
        update.effective_chat = SimpleNamespace(id=user.id)
        asyncio.run(main.handle_text(update, context))

        saved = database.db_get_support_conversation_messages(conversation["id"])
        self.assertEqual(saved[-1]["message"], "[مرفق: صورة]")
        logged = (
            database.get_db()
            .execute("SELECT message,msg_type FROM messages_log WHERE user_id=?", (user.id,))
            .fetchone()
        )
        self.assertEqual(logged["message"], "[مرفق: صورة]")
        self.assertEqual(logged["msg_type"], "support:photo")
        self.assertEqual(bot.copied, [(777, user.id, message.message_id)])
        self.assertTrue(message.deleted)

    def test_24_general_photo_without_caption_is_logged_and_copied_to_admin(self):
        user = FakeUser(2302, "Media_General_User")
        bot = FakeBot()
        context = SimpleNamespace(user_data={}, bot=bot)
        message = FakeMessage()
        message.photo = [SimpleNamespace(file_id="fake-photo")]
        update = SimpleNamespace(
            effective_user=user,
            message=message,
            effective_message=message,
            effective_chat=SimpleNamespace(id=user.id),
        )

        asyncio.run(main.handle_text(update, context))

        logged = (
            database.get_db()
            .execute("SELECT message,msg_type FROM messages_log WHERE user_id=?", (user.id,))
            .fetchone()
        )
        self.assertEqual(logged["message"], "[مرفق: صورة]")
        self.assertEqual(logged["msg_type"], "photo")
        self.assertEqual(bot.copied, [(777, user.id, message.message_id)])
        self.assertTrue(message.deleted)


class SettingsValidationTests(unittest.TestCase):
    def test_repository_config_is_valid_json_and_keeps_runtime_placeholders_non_numeric(self):
        import json
        from config import CONFIG_FILE

        with CONFIG_FILE.open("r", encoding="utf-8") as config_file:
            config = json.load(config_file)
        self.assertIsInstance(config, dict)
        self.assertTrue({"BUTTONS", "SUBSCRIPTIONS", "WALLETS"}.issubset(config))
        self.assertNotIn("ADMIN_IDS", config)
        self.assertNotIn("TOKEN", config)
        with self.assertRaises(ValueError):
            from config import validate_config

            validate_config(config)

    def test_admin_ids_are_loaded_from_environment(self):
        with patch.dict(os.environ, {"BOT_ADMIN_IDS": "12345,67890"}):
            loaded = config.load_config()

        self.assertEqual(loaded["ADMIN_IDS"], ["12345", "67890"])

    def test_valid_runtime_settings_pass_validation(self):
        from config import validate_config

        validate_config({"TOKEN": "123456:valid-token", "ADMIN_IDS": [12345], "OWNER_ID": 12345})

    def test_token_placeholder_is_rejected(self):
        from config import validate_config

        with self.assertRaisesRegex(ValueError, "placeholder"):
            validate_config({"TOKEN": "سأعدل_التوكن", "ADMIN_IDS": [12345]})

    def test_invalid_admin_identifiers_are_rejected(self):
        from config import validate_config

        with self.assertRaisesRegex(ValueError, "non-numeric"):
            validate_config({"TOKEN": "123456:valid-token", "ADMIN_IDS": ["admin"]})

    def test_startup_validates_before_database_initialization(self):
        from unittest.mock import patch

        with (
            patch.object(main, "validate_config", side_effect=ValueError("invalid")),
            patch.object(main, "init_db") as init_db,
        ):
            with self.assertRaisesRegex(ValueError, "invalid"):
                main.main()
        init_db.assert_not_called()

    def test_global_error_handler_alerts_admin_without_exposing_exception_message(self):
        error = RuntimeError("secret-token-must-not-leak")
        bot = FakeBot()
        context = SimpleNamespace(error=error, bot=bot)

        asyncio.run(main.global_error_handler(SimpleNamespace(), context))

        self.assertEqual(len(bot.sent), 1)
        alert = bot.sent[0][1]["text"]
        self.assertIn("RuntimeError", alert)
        self.assertNotIn("secret-token-must-not-leak", alert)

    def test_global_error_handler_shows_redacted_typeerror_and_fallback_frames(self):
        def trigger_type_error():
            raise TypeError(
                "unsupported operand type(s) for +: 'int' and 'str' "
                "https://example.test/private?key=abc user@example.test 123456789"
            )

        try:
            trigger_type_error()
        except TypeError as error:
            bot = FakeBot()
            context = SimpleNamespace(error=error, bot=bot)

        old_admin_ids = main.ADMIN_IDS[:]
        main.ADMIN_IDS[:] = [777]
        try:
            asyncio.run(main.global_error_handler(SimpleNamespace(), context))
        finally:
            main.ADMIN_IDS[:] = old_admin_ids

        alert = bot.sent[0][1]["text"]
        self.assertIn("unsupported operand type(s)", alert)
        self.assertIn("test_bot.py:", alert)
        self.assertIn("[URL_REDACTED]", alert)
        self.assertIn("[EMAIL_REDACTED]", alert)
        self.assertIn("[NUMBER_REDACTED]", alert)
        self.assertNotIn("example.test", alert)
        self.assertNotIn("user@example.test", alert)
        self.assertNotIn("123456789", alert)

    def test_global_error_handler_reports_safe_sqlite_diagnostic(self):
        try:
            sqlite3.connect(":memory:").execute("SELECT * FROM private_user_data")
        except sqlite3.OperationalError as error:
            bot = FakeBot()
            context = SimpleNamespace(error=error, bot=bot)

        asyncio.run(main.global_error_handler(SimpleNamespace(), context))

        alert = bot.sent[0][1]["text"]
        self.assertIn("schema_mismatch", alert)
        self.assertIn("SQLITE_ERROR", alert)
        self.assertNotIn("no such table", alert)
        self.assertNotIn("private_user_data", alert)

    def test_expired_callback_error_does_not_send_admin_alert(self):
        from telegram.error import BadRequest

        bot = FakeBot()
        context = SimpleNamespace(
            error=BadRequest("Query is too old and response timeout expired"), bot=bot
        )

        asyncio.run(main.global_error_handler(SimpleNamespace(), context))

        self.assertEqual(bot.sent, [])

    def test_log_formatter_omits_exception_message_and_traceback(self):
        try:
            raise RuntimeError("private user input must not appear")
        except RuntimeError as exc:
            record = logging.LogRecord(
                "test",
                logging.ERROR,
                __file__,
                1,
                "Processing failed: %s",
                (exc,),
                (type(exc), exc, exc.__traceback__),
            )

        rendered = main._log_format.format(record)

        self.assertIn("RuntimeError", rendered)
        self.assertNotIn("private user input must not appear", rendered)
        self.assertNotIn("Traceback", rendered)
        self.assertIsNotNone(record.exc_info)

    def test_invalid_gateway_duration_does_not_echo_input(self):
        from handlers.payment import process_payment_gateway_admin_input

        input_value = "not-a-real-duration"
        bot = FakeBot()
        context = SimpleNamespace(
            user_data={
                "admin_action": {
                    "type": "payment_gateway",
                    "gateway": "visa",
                    "field": "duration",
                    "chat_id": 777,
                    "message_id": 501,
                }
            },
            bot=bot,
        )
        message = FakeMessage(input_value)
        update = SimpleNamespace(message=message)

        handled = asyncio.run(process_payment_gateway_admin_input(update, context, input_value))

        self.assertTrue(handled)
        prompt_text = bot.edited[-1][2]
        self.assertIn("تعذر التحقق من القيمة", prompt_text)
        self.assertNotIn(input_value, prompt_text)
        self.assertTrue(message.deleted)

    def test_callback_without_data_is_acknowledged_and_ignored(self):
        query = FakeQuery(None)
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser())
        context = SimpleNamespace(user_data={}, bot=FakeBot())

        asyncio.run(main.handle_callback(update, context))

        self.assertEqual(len(query.answers), 1)
        self.assertEqual(query.answers[0][0][0], "هذا الزر لا يحتوي على إجراء صالح.")
        self.assertTrue(query.answers[0][1]["show_alert"])

    def test_new_post_in_enabled_publisher_channel_gets_heart_immediately(self):
        from telegram import ReactionTypeEmoji

        class ReactionBot:
            def __init__(self):
                self.reactions = []

            async def set_message_reaction(self, **kwargs):
                self.reactions.append(kwargs)
                return True

        bot = ReactionBot()
        update = SimpleNamespace(
            channel_post=SimpleNamespace(chat_id=-100123, message_id=456)
        )

        with patch.object(
            main,
            "db_get_publisher_channels",
            return_value=[{"chat_id": -100123, "enabled": 1, "can_post": 1}],
        ):
            asyncio.run(main.auto_react_to_channel_post(update, SimpleNamespace(bot=bot)))

        self.assertEqual(len(bot.reactions), 1)
        self.assertEqual(bot.reactions[0]["chat_id"], -100123)
        self.assertEqual(bot.reactions[0]["message_id"], 456)
        self.assertEqual(bot.reactions[0]["reaction"], [ReactionTypeEmoji(emoji="❤️")])

    def test_new_post_in_unlinked_disabled_or_non_posting_channel_is_ignored(self):
        class ReactionBot:
            def __init__(self):
                self.reactions = []

            async def set_message_reaction(self, **kwargs):
                self.reactions.append(kwargs)
                return True

        bot = ReactionBot()
        context = SimpleNamespace(bot=bot)
        channel_rows = [
            {"chat_id": -100124, "enabled": 0, "can_post": 1},
            {"chat_id": -100125, "enabled": 1, "can_post": 0},
        ]
        with patch.object(main, "db_get_publisher_channels", return_value=channel_rows):
            for chat_id in (-100124, -100125, -100126):
                update = SimpleNamespace(
                    channel_post=SimpleNamespace(chat_id=chat_id, message_id=789)
                )
                asyncio.run(main.auto_react_to_channel_post(update, context))

        self.assertEqual(bot.reactions, [])

    def test_telegram_reaction_failure_is_logged_and_does_not_escape_handler(self):
        class FailingReactionBot:
            async def set_message_reaction(self, **kwargs):
                raise BadRequest("Reaction is not allowed")

        update = SimpleNamespace(
            channel_post=SimpleNamespace(chat_id=-100127, message_id=790)
        )

        with patch.object(
            main,
            "db_get_publisher_channels",
            return_value=[{"chat_id": -100127, "enabled": 1, "can_post": 1}],
        ):
            asyncio.run(
                main.auto_react_to_channel_post(update, SimpleNamespace(bot=FailingReactionBot()))
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)


class SubscriptionFeatureTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="subscription-feature-test-")
        database.close_db()
        database.DB_PATH = Path(self.temp_dir.name) / "database.db"
        database.init_db()
        database.db_upsert_user(FakeUser(4242, "Subscriber", "subscriber"))

    def tearDown(self):
        database.close_db()
        self.temp_dir.cleanup()

    def test_post_init_shows_only_start_to_users_and_keeps_admin_commands(self):
        bot = SimpleNamespace(set_my_commands=AsyncMock())
        application = SimpleNamespace(
            bot=bot,
            job_queue=SimpleNamespace(run_once=lambda *args, **kwargs: None),
        )

        with patch.object(main, "ADMIN_IDS", [777]), patch.object(
            main, "install_phone_keyboard_removal_middleware"
        ):
            asyncio.run(main.post_init(application))

        calls = bot.set_my_commands.await_args_list
        self.assertEqual(len(calls), 3)
        self.assertEqual([command.command for command in calls[0].args[0]], ["start"])
        self.assertEqual([command.command for command in calls[1].args[0]], ["start"])
        self.assertIsInstance(calls[1].kwargs["scope"], main.BotCommandScopeAllPrivateChats)
        admin_commands = [command.command for command in calls[2].args[0]]
        self.assertIn("start", admin_commands)
        self.assertIn("help", admin_commands)
        self.assertIn("admin", admin_commands)
        self.assertEqual(calls[2].kwargs["scope"].chat_id, 777)

    def test_post_fans_by_link_displays_available_username(self):
        from handlers.publisher import _render_post_fans

        text = _render_post_fans(
            [
                {
                    "first_name": "Reactor",
                    "last_name": "One",
                    "username": "reactor_one",
                    "phone": "",
                    "channel_title": "Test Channel",
                    "reaction": "heart",
                    "updated_at": "2026-01-01T12:00:00+00:00",
                    "user_id": 8188,
                }
            ],
            total=1,
            message_id=9001,
        )

        self.assertIn("اليوزرنيم: @reactor_one", text)

    def test_post_attendance_is_recorded_once_and_listed(self):
        from handlers.publisher import _keyboard_from_data

        database.db_upsert_managed_post(
            -100123, 9002, "text", "Post", "", "HTML", "", "[]", False, "[]", True
        )
        first = database.db_record_post_attendance(-100123, 9002, 4242)
        duplicate = database.db_record_post_attendance(-100123, 9002, 4242)
        rows, total = database.db_get_post_attendance_log(
            limit=10, offset=0, chat_id=-100123, message_id=9002
        )

        self.assertTrue(first[0])
        self.assertFalse(duplicate[0])
        self.assertEqual(total, 1)
        self.assertEqual(rows[0]["user_id"], 4242)
        markup = _keyboard_from_data([], None, None, attendance_enabled=True)
        button = markup.inline_keyboard[0][0]
        self.assertTrue(button.text.endswith("(0)"))
        self.assertEqual(button.callback_data, "pa:checkin")
        self.assertEqual(database.db_get_post_attendance_count(-100123, 9002), 1)

    def test_uniform_publisher_template_overrides_then_restores_channel_buttons(self):
        from handlers.publisher import apply_publisher_template

        chat_id = -10012345
        database.db_upsert_publisher_channel(chat_id, "قناة الاختبار", "", True, True, True)
        channel_buttons = [
            [
                {"text": "زر القناة 1", "url": "https://channel.example/1", "style": "danger"},
                {"text": "زر القناة 2", "url": "https://channel.example/2", "style": "primary"},
            ]
        ]
        database.db_set_publisher_template(
            chat_id,
            True,
            "[]",
            "زر القناة 1",
            "https://channel.example/1",
            "",
            "",
            json.dumps(channel_buttons, ensure_ascii=False),
        )
        database.db_set_publisher_uniform_template(
            {
                "reaction_keys": [],
                "buttons": [[
                    {"text": "زر موحد", "url": "https://shared.example/go", "style": "success"}
                ]],
                "copy_label": "",
                "copy_text": "",
            }
        )

        class Bot:
            def __init__(self):
                self.markups = []

            async def edit_message_reply_markup(self, **kwargs):
                self.markups.append(kwargs["reply_markup"])

        bot = Bot()

        def make_update(message_id):
            return SimpleNamespace(
                channel_post=SimpleNamespace(
                    chat_id=chat_id,
                    message_id=message_id,
                    text="Post",
                    caption="",
                    entities=None,
                    caption_entities=None,
                    photo=[],
                    video=None,
                    media_group_id=None,
                    reply_markup=None,
                    link_preview_options=None,
                )
            )

        database.db_toggle_publisher_uniform_template()
        asyncio.run(apply_publisher_template(make_update(5001), SimpleNamespace(bot=bot)))
        shared_button = bot.markups[-1].inline_keyboard[0][0]
        self.assertEqual(shared_button.text, "زر موحد")
        self.assertEqual(shared_button.style, "success")

        database.db_toggle_publisher_uniform_template()
        asyncio.run(apply_publisher_template(make_update(5002), SimpleNamespace(bot=bot)))
        restored_markup = bot.markups[-1]
        self.assertEqual(restored_markup.inline_keyboard[0][0].text, "زر القناة 1")
        self.assertEqual(restored_markup.inline_keyboard[0][0].style, "danger")
        self.assertEqual(restored_markup.inline_keyboard[0][1].style, "primary")
        self.assertTrue(database.db_get_publisher_template(chat_id)["template_enabled"])

    def test_template_color_callback_changes_only_selected_link_button(self):
        from handlers import publisher

        chat_id = -10012346
        database.db_upsert_publisher_channel(chat_id, "قناة اللون", "", True, True, True)
        buttons = [[
            {"text": "الأول", "url": "https://example.com/1", "style": "primary"},
            {"text": "الثاني", "url": "https://example.com/2", "style": "primary"},
        ]]
        database.db_set_publisher_template(
            chat_id, True, "[]", "الأول", "https://example.com/1", "", "",
            json.dumps(buttons, ensure_ascii=False),
        )
        context = SimpleNamespace(
            user_data={
                "publisher_template_draft": {
                    "scope": "channel",
                    "chat_id": chat_id,
                    "enabled": True,
                    "reaction_keys": [],
                    "buttons": buttons,
                    "copy_label": "",
                    "copy_text": "",
                }
            }
        )
        query = FakeQuery("pub:template_link_style:1:danger")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(777))

        with patch.object(publisher, "OWNER_ID", 777):
            asyncio.run(publisher.callback_router(update, context))

        stored = json.loads(database.db_get_publisher_template(chat_id)["buttons_json"])
        self.assertEqual(stored[0][0]["style"], "primary")
        self.assertEqual(stored[0][1]["style"], "danger")

    def test_uniform_template_menu_callback_toggles_shared_mode(self):
        from handlers import publisher

        database.db_set_publisher_uniform_template(
            {
                "reaction_keys": [],
                "buttons": [[
                    {"text": "رابط موحد", "url": "https://example.com", "style": "primary"}
                ]],
                "copy_label": "",
                "copy_text": "",
            }
        )
        context = SimpleNamespace(user_data={})

        for enabled in (True, False):
            query = FakeQuery("pub:uniform_toggle")
            update = SimpleNamespace(callback_query=query, effective_user=FakeUser(777))
            with patch.object(publisher, "OWNER_ID", 777):
                asyncio.run(publisher.callback_router(update, context))
            self.assertEqual(
                database.db_get_publisher_template_settings()["uniform_enabled"], enabled
            )
            menu_markup = query.edits[-1][1]["reply_markup"]
            self.assertEqual(menu_markup.inline_keyboard[0][0].callback_data, "pub:uniform_toggle")

    def test_template_input_saves_multiple_link_buttons_and_keeps_existing_color(self):
        from handlers.publisher import receive_template_link

        chat_id = -10012347
        database.db_upsert_publisher_channel(chat_id, "قناة الأزرار", "", True, True, True)
        existing = [[
            {"text": "الدفع", "url": "https://example.com/pay", "style": "success"}
        ]]
        database.db_set_publisher_template(
            chat_id, False, "[]", "الدفع", "https://example.com/pay", "", "",
            json.dumps(existing, ensure_ascii=False),
        )
        message = FakeMessage(
            "الدفع - https://example.com/pay; الدعم - https://example.com/help\n"
            "الشروط - https://example.com/terms"
        )
        context = SimpleNamespace(
            user_data={
                "publisher_template_draft": {
                    "scope": "channel",
                    "chat_id": chat_id,
                    "enabled": False,
                    "reaction_keys": [],
                    "buttons": existing,
                    "copy_label": "",
                    "copy_text": "",
                },
                "publisher_prompt_message_id": 987,
            },
            bot=FakeBot(),
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_chat=SimpleNamespace(id=777),
        )

        asyncio.run(receive_template_link(update, context))

        stored = json.loads(database.db_get_publisher_template(chat_id)["buttons_json"])
        self.assertEqual([len(row) for row in stored], [2, 1])
        self.assertEqual(stored[0][0]["style"], "success")
        self.assertEqual(stored[0][1]["style"], "primary")
        self.assertEqual(stored[1][0]["text"], "الشروط")

    def test_publisher_and_admin_navigation_stay_in_their_own_flows(self):
        from handlers import admin, publisher

        menu_callbacks = [
            button.callback_data
            for row in publisher._menu_keyboard().inline_keyboard
            for button in row
        ]
        creation_callbacks = [
            button.callback_data
            for row in publisher._create_post_page_keyboard().inline_keyboard
            for button in row
        ]
        self.assertNotIn("pub:templates", menu_callbacks)
        self.assertIn("pub:settings_back", menu_callbacks)
        self.assertIn("pub:templates", creation_callbacks)
        self.assertEqual(
            admin.linked_channels_keyboard([]).inline_keyboard[-1][0].callback_data,
            "adm_section:settings",
        )
        channel_rows = admin.linked_channels_keyboard(
            [
                {"chat_id": -1000000000000 - index, "title": f"Channel {index:02d}",
                 "enabled": True, "can_restrict": True}
                for index in range(23)
            ],
            page=1,
        ).inline_keyboard
        self.assertEqual(channel_rows[0][0].callback_data, "adm_ch_toggle:-1000000000010:1")
        self.assertEqual(channel_rows[0][1].callback_data, "adm_ch_delete:-1000000000010:1")
        self.assertTrue(any(
            button.callback_data == "adm_channels_page:0"
            for row in channel_rows for button in row
        ))
        self.assertTrue(any(
            button.callback_data == "adm_channels_page:2"
            for row in channel_rows for button in row
        ))
        self.assertEqual(
            publisher._channels_keyboard([], select=False).inline_keyboard[-1][0].callback_data,
            "pub:menu_back",
        )
        self.assertEqual(
            publisher._template_cancel_keyboard().inline_keyboard[-1][0].callback_data,
            "pub:template_editor",
        )

        context = SimpleNamespace(user_data={"admin_action": "link_channel"})
        cancel_query = FakeQuery("adm_ch_add")
        cancel_update = SimpleNamespace(
            callback_query=cancel_query, effective_user=FakeUser(777)
        )
        with patch.object(admin, "ADMIN_IDS", [777]):
            asyncio.run(admin.handle_admin_callback(cancel_update, context))
        cancel_markup = cancel_query.edits[-1][1]["reply_markup"]
        self.assertEqual(cancel_markup.inline_keyboard[-1][0].callback_data, "adm_channels")

        context = SimpleNamespace(user_data={})
        temporary_query = FakeQuery("adm_broadcast_temporary")
        temporary_update = SimpleNamespace(
            callback_query=temporary_query, effective_user=FakeUser(777)
        )
        with patch.object(admin, "ADMIN_IDS", [777]):
            asyncio.run(admin.handle_admin_callback(temporary_update, context))
        temporary_markup = temporary_query.edits[-1][1]["reply_markup"]
        self.assertEqual(temporary_markup.inline_keyboard[0][0].callback_data, "adm_broadcast")
        self.assertEqual(context.user_data["admin_action"], "broadcast_temp_duration")

    def test_non_publisher_callback_is_not_swallowed_by_active_publisher_state(self):
        from handlers import publisher

        context = SimpleNamespace(
            user_data={publisher._PUBLISHER_STATE_KEY: publisher.MENU}
        )
        query = FakeQuery("adm_section:settings")
        update = SimpleNamespace(callback_query=query)

        asyncio.run(publisher._publisher_callback_dispatcher(update, context))

        self.assertNotIn(publisher._PUBLISHER_STATE_KEY, context.user_data)
        self.assertEqual(query.edits, [])

    def test_starting_post_without_channels_keeps_creation_page_navigation(self):
        from handlers import publisher

        query = FakeQuery("pub:new")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(777))
        context = SimpleNamespace(user_data={})
        with patch.object(publisher, "OWNER_ID", 777), patch.object(
            publisher, "_eligible_channels", return_value=[]
        ):
            result = asyncio.run(publisher.start_new_post(update, context))

        self.assertEqual(result, publisher.MENU)
        markup = query.edits[-1][1]["reply_markup"]
        callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]
        self.assertIn("pub:templates", callbacks)
        self.assertNotIn("pub:settings_back", callbacks)

    def test_direct_channel_post_gets_uniform_formatted_footer_once_and_keeps_keyboard(self):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
        from handlers.publisher import apply_publisher_template

        chat_id = -10012348
        database.db_upsert_publisher_channel(chat_id, "قناة النص اللاحق", "", True, True, True)
        database.db_set_publisher_template(chat_id, False, "[]", "", "", "", "", "[]")
        footer = "اشترك الآن"
        footer_entities = [{"type": "italic", "offset": 0, "length": len(footer)}]
        database.db_set_publisher_uniform_template(
            {"footer_text": footer, "footer_entities": footer_entities}
        )
        database.db_toggle_publisher_uniform_template()
        base_text = "مساء 😊"
        existing_markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("رابط موجود", url="https://example.com")]]
        )
        post = SimpleNamespace(
            chat_id=chat_id,
            message_id=5501,
            text=base_text,
            caption=None,
            entities=[MessageEntity(MessageEntity.BOLD, 0, 4)],
            caption_entities=None,
            photo=[],
            video=None,
            media_group_id=None,
            reply_markup=existing_markup,
            link_preview_options=None,
        )
        update = SimpleNamespace(channel_post=post)
        bot = FakeBot()
        context = SimpleNamespace(bot=bot)

        asyncio.run(apply_publisher_template(update, context))

        self.assertEqual(len(bot.edited), 1)
        expected_text = base_text + "\n\n" + footer
        self.assertEqual(bot.edited[0][2], expected_text)
        self.assertIs(bot.edited[0][3]["reply_markup"], existing_markup)
        entities = bot.edited[0][3]["entities"]
        self.assertEqual(entities[0].type, MessageEntity.BOLD)
        self.assertEqual(entities[1].type, MessageEntity.ITALIC)
        expected_offset = len((base_text + "\n\n").encode("utf-16-le")) // 2
        self.assertEqual(entities[1].offset, expected_offset)

        post.text = expected_text
        post.entities = entities
        asyncio.run(apply_publisher_template(update, context))
        self.assertEqual(len(bot.edited), 1)

    def test_publisher_appends_formatted_template_footer_after_one_blank_line(self):
        from handlers import publisher

        chat_id = -10012348
        database.db_upsert_publisher_channel(chat_id, "قناة النص اللاحق", "", True, True, True)
        footer = "اشترك الآن"
        footer_entities = [{"type": "italic", "offset": 0, "length": len(footer)}]
        database.db_set_publisher_template(
            chat_id,
            True,
            "[]",
            "",
            "",
            "",
            "",
            "[]",
            footer,
            json.dumps(footer_entities, ensure_ascii=False),
        )
        base_text = "مساء الخير 😊"
        base_entities = [{"type": "bold", "offset": 0, "length": 4}]
        bot = FakeBot()
        context = SimpleNamespace(
            user_data={
                "publisher_draft": {
                    "chat_id": chat_id,
                    "text": base_text,
                    "text_entities": base_entities,
                    "media": [],
                    "blur": False,
                    "disable_preview": False,
                    "buttons": [],
                    "copy_button": None,
                    "reaction_keys": [],
                    "attendance_enabled": False,
                }
            },
            bot=bot,
        )
        query = FakeQuery("pub:publish")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(777))

        with patch.object(publisher, "OWNER_ID", 777), patch.object(
            publisher, "_refresh_rights", new=AsyncMock(return_value=(True, "قناة النص اللاحق"))
        ):
            asyncio.run(publisher._publish(update, context))

        sent_text = bot.sent[0][1]["text"]
        self.assertEqual(sent_text, base_text + "\n\n" + footer)
        sent_entities = bot.sent[0][1]["entities"]
        self.assertEqual(sent_entities[0].type, "bold")
        self.assertEqual(sent_entities[0].offset, 0)
        self.assertEqual(sent_entities[1].type, "italic")
        expected_offset = len((base_text + "\n\n").encode("utf-16-le")) // 2
        self.assertEqual(sent_entities[1].offset, expected_offset)

    def test_template_footer_editor_persists_telegram_entities_and_uniform_scope(self):
        from handlers.publisher import _active_template_footer

        chat_id = -10012349
        database.db_upsert_publisher_channel(chat_id, "قناة مخصصة", "", True, True, True)
        channel_entities = [{"type": "bold", "offset": 0, "length": 5}]
        database.db_set_publisher_template(
            chat_id, True, "[]", "", "", "", "", "[]", "قناة", json.dumps(channel_entities)
        )
        self.assertEqual(_active_template_footer(chat_id), ("قناة", channel_entities))

        uniform_entities = [{"type": "text_link", "offset": 0, "length": 6, "url": "https://example.com"}]
        database.db_set_publisher_uniform_template(
            {"footer_text": "موحد", "footer_entities": uniform_entities}
        )
        database.db_toggle_publisher_uniform_template()
        self.assertEqual(_active_template_footer(chat_id), ("موحد", uniform_entities))

        database.db_toggle_publisher_uniform_template()
        self.assertEqual(_active_template_footer(chat_id), ("قناة", channel_entities))

    def test_template_footer_input_saves_original_message_entities(self):
        from telegram import MessageEntity
        from handlers import publisher

        chat_id = -10012350
        database.db_upsert_publisher_channel(chat_id, "قناة التنسيق", "", True, True, True)
        message = FakeMessage("كلمة عريضة")
        message.entities = [MessageEntity(MessageEntity.BOLD, 0, 5)]
        context = SimpleNamespace(
            user_data={
                "publisher_template_draft": {
                    "scope": "channel",
                    "chat_id": chat_id,
                    "enabled": False,
                    "reaction_keys": [],
                    "buttons": [],
                    "copy_label": "",
                    "copy_text": "",
                    "footer_text": "",
                    "footer_entities": [],
                },
                "publisher_prompt_message_id": 987,
            },
            bot=FakeBot(),
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_chat=SimpleNamespace(id=777),
        )

        result = asyncio.run(publisher.receive_template_footer(update, context))

        row = database.db_get_publisher_template(chat_id)
        self.assertEqual(result, publisher.TEMPLATE_EDITOR)
        self.assertEqual(row["footer_text"], "كلمة عريضة")
        self.assertEqual(
            json.loads(row["footer_entities_json"]),
            [{"type": "bold", "offset": 0, "length": 5}],
        )

    def test_attendance_callback_confirms_first_press_and_reports_duplicate(self):
        from handlers.publisher import _keyboard_from_data, handle_post_attendance

        database.db_upsert_managed_post(
            -100124, 9003, "text", "Post", "", "HTML", "", "[]", False, "[]", True
        )
        database.db_record_post_attendance(-100124, 9003, 1111)
        user = FakeUser(5252, "Attendee", "attendee")
        edited_markups = []
        initial_markup = _keyboard_from_data([], None, None, attendance_enabled=True)

        class Bot:
            async def edit_message_reply_markup(self, **kwargs):
                edited_markups.append(kwargs["reply_markup"])

        context = SimpleNamespace(user_data={}, bot=Bot())
        answers = []

        class Query:
            data = "pa:checkin"
            message = SimpleNamespace(
                chat=SimpleNamespace(id=-100124), message_id=9003, reply_markup=initial_markup
            )

            async def answer(self, *args, **kwargs):
                answers.append((args[0] if args else "", kwargs))

        update = SimpleNamespace(callback_query=Query(), effective_user=user)
        asyncio.run(handle_post_attendance(update, context))
        asyncio.run(handle_post_attendance(update, context))

        first_prefix = "✅ تم إثبات حضورك.\n🕒 وقت التسجيل: "
        repeat_prefix = "حضورك مسجل مسبقًا.\n🕒 وقت التسجيل: "
        self.assertTrue(answers[0][0].startswith(first_prefix))
        self.assertTrue(answers[1][0].startswith(repeat_prefix))
        self.assertEqual(answers[0][0][len(first_prefix):], answers[1][0][len(repeat_prefix):])
        self.assertTrue(answers[0][1]["show_alert"])
        self.assertTrue(answers[1][1]["show_alert"])
        self.assertEqual(database.db_get_post_attendance_log(chat_id=-100124, message_id=9003)[1], 2)
        self.assertEqual(database.db_get_post_attendance_count(-100124, 9003), 2)
        self.assertEqual(len(edited_markups), 1)
        self.assertEqual(edited_markups[0].inline_keyboard[0][0].text[-3:], "(2)")

    def test_attendance_counter_retries_once_after_flood_control(self):
        from handlers.publisher import _keyboard_from_data, handle_post_attendance
        from telegram.error import RetryAfter

        database.db_upsert_managed_post(
            -100126, 9005, "text", "Post", "", "HTML", "", "[]", False, "[]", True
        )
        calls = []

        class Bot:
            async def edit_message_reply_markup(self, **kwargs):
                calls.append(kwargs)
                if len(calls) == 1:
                    raise RetryAfter(2)

        markup = _keyboard_from_data([], None, None, attendance_enabled=True)
        query = FakeQuery("pa:checkin")
        query.message.chat = SimpleNamespace(id=-100126)
        query.message.message_id = 9005
        query.message.reply_markup = markup
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(5253))
        context = SimpleNamespace(bot=Bot(), user_data={})

        with patch("handlers.publisher.asyncio.sleep", new=AsyncMock()) as sleep:
            asyncio.run(handle_post_attendance(update, context))

        sleep.assert_awaited_once_with(2.1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[-1]["reply_markup"].inline_keyboard[0][0].text[-3:], "(1)")
        self.assertEqual(database.db_get_post_attendance_count(-100126, 9005), 1)

    def test_attendance_counter_coalesces_and_reschedules_after_retry_after(self):
        from handlers.publisher import (
            _flush_attendance_counter_update,
            _keyboard_from_data,
            _schedule_attendance_counter_update,
        )
        from telegram.error import RetryAfter

        chat_id, message_id = -100128, 9007
        database.db_upsert_managed_post(
            chat_id, message_id, "text", "Post", "", "HTML", "", "[]", False, "[]", True
        )
        database.db_record_post_attendance(chat_id, message_id, 7001)
        database.db_record_post_attendance(chat_id, message_id, 7002)

        class Job:
            def __init__(self, callback, when, data, name):
                self.callback, self.when, self.data, self.name = callback, when, data, name
                self.removed = False

            def schedule_removal(self):
                self.removed = True

        class JobQueue:
            def __init__(self):
                self.jobs = []

            def get_jobs_by_name(self, name):
                return [job for job in self.jobs if job.name == name and not job.removed]

            def run_once(self, callback, when, data, name):
                job = Job(callback, when, data, name)
                self.jobs.append(job)
                return job

            async def run_next(self, context):
                job = next(job for job in self.jobs if not job.removed)
                job.removed = True
                context.job = job
                await job.callback(context)

        markup = _keyboard_from_data([], None, None, attendance_enabled=True)
        queue = JobQueue()
        calls = []

        class Bot:
            async def edit_message_reply_markup(self, **kwargs):
                calls.append(kwargs)
                if len(calls) == 1:
                    _schedule_attendance_counter_update(
                        context, chat_id, message_id, markup
                    )
                    raise RetryAfter(6)

        context = SimpleNamespace(job_queue=queue, bot=Bot(), job=None)
        self.assertTrue(_schedule_attendance_counter_update(context, chat_id, message_id, markup))
        self.assertTrue(_schedule_attendance_counter_update(context, chat_id, message_id, markup))
        self.assertEqual(len(queue.get_jobs_by_name(f"post-attendance-counter:{chat_id}:{message_id}")), 1)

        asyncio.run(queue.run_next(context))
        pending = queue.get_jobs_by_name(f"post-attendance-counter:{chat_id}:{message_id}")
        self.assertEqual(len(pending), 1)
        self.assertAlmostEqual(pending[0].when, 6.25)

        asyncio.run(queue.run_next(context))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[-1]["reply_markup"].inline_keyboard[0][0].text[-3:], "(2)")

    def test_attendance_counter_treats_unchanged_message_as_successful_noop(self):
        from handlers.publisher import _keyboard_from_data, handle_post_attendance

        database.db_upsert_managed_post(
            -100127, 9006, "text", "Post", "", "HTML", "", "[]", False, "[]", True
        )

        class Bot:
            async def edit_message_reply_markup(self, **kwargs):
                raise BadRequest("Message is not modified")

        query = FakeQuery("pa:checkin")
        query.message.chat = SimpleNamespace(id=-100127)
        query.message.message_id = 9006
        query.message.reply_markup = _keyboard_from_data([], None, None, attendance_enabled=True)
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(5254))

        asyncio.run(handle_post_attendance(update, SimpleNamespace(bot=Bot(), user_data={})))

        self.assertEqual(database.db_get_post_attendance_count(-100127, 9006), 1)

    def test_offer_admin_prompt_treats_unchanged_message_as_noop(self):
        from handlers.offers import _edit_admin_prompt

        class Bot:
            async def edit_message_text(self, **kwargs):
                raise BadRequest("Message is not modified")

        context = SimpleNamespace(
            user_data={"offer_admin_prompt": {"chat_id": 777, "message_id": 9010}},
            bot=Bot(),
        )

        asyncio.run(_edit_admin_prompt(context, {}, "unchanged"))

    def test_partial_payment_status_is_visible_and_audited(self):
        database.db_set_subscription_payment_status(4242, 777, "10", "5", "USD", "دفعة أولى")
        status = database.db_get_subscription_status(4242)
        self.assertEqual(status["status"], "none")
        self.assertEqual(status["payment_status"]["remaining_amount"], "5")
        audit = (
            database.get_db()
            .execute(
                "SELECT action,actor_id FROM admin_audit_log WHERE target_id='4242' ORDER BY id DESC LIMIT 1"
            )
            .fetchone()
        )
        self.assertEqual(
            (audit["action"], audit["actor_id"]), ("subscription_payment_status_updated", 777)
        )

    def test_extend_revoke_and_reactivate_subscription(self):
        extended = database.db_extend_subscription(4242, 777, 30)
        self.assertEqual(extended["status"], "active")
        self.assertFalse(extended["is_permanent"])
        self.assertTrue(database.db_revoke_subscription(4242, 777, "اختبار"))
        self.assertEqual(database.db_get_subscription_status(4242)["status"], "revoked")
        self.assertEqual(database.db_reactivate_subscription(4242, 777)["status"], "active")

    def test_subscription_revoke_shows_confirmation_before_revoking(self):
        from handlers.admin import handle_admin_callback

        user_id = 4243
        database.db_extend_subscription(user_id, 777, 30)
        context = SimpleNamespace(user_data={}, bot=FakeBot())

        async def invoke(data):
            query = FakeQuery(data)
            update = SimpleNamespace(effective_user=FakeUser(777), callback_query=query)
            await handle_admin_callback(update, context)
            return query

        revoke_query = asyncio.run(invoke(f"adm_sub:revoke:{user_id}"))
        self.assertIn("تأكيد سحب الاشتراك", revoke_query.edits[0][0])
        self.assertNotIn("اكتب سبب", revoke_query.edits[0][0])
        confirm_button = next(
            button
            for row in revoke_query.edits[0][1]["reply_markup"].inline_keyboard
            for button in row
            if button.callback_data == f"adm_sub:revoke_confirm:{user_id}"
        )
        self.assertEqual(database.db_get_subscription_status(user_id)["status"], "active")

        asyncio.run(invoke(confirm_button.callback_data))

        self.assertEqual(database.db_get_subscription_status(user_id)["status"], "revoked")

    def test_pending_subscription_is_supported_by_admin_list_and_count(self):
        database.db_extend_subscription(4242, 777, 30)
        with database.db_lock:
            database.get_db().execute(
                "UPDATE subscriptions SET status='pending' WHERE user_id=?", (4242,)
            )
            database.get_db().commit()
        self.assertEqual(database.db_count_subscriptions(status="pending"), 1)
        rows = database.db_list_subscriptions(status="pending")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "pending")

    def test_permanent_subscription_requires_no_expiry(self):
        permanent = database.db_set_subscription_permanent(4242, 777)
        self.assertEqual(permanent["status"], "active")
        self.assertEqual(permanent["is_permanent"], 1)
        self.assertIsNone(permanent["expires_at"])

    def test_admin_user_search_includes_non_subscribers_and_quiet_activation_button(self):
        from handlers.admin import subscriptions_view

        database.db_upsert_user(FakeUser(5151, "No Plan", "quiet_target"))

        self.assertEqual(database.db_count_bot_users("quiet_target"), 1)
        self.assertEqual(database.db_count_subscriptions("all", "quiet_target"), 0)
        result = database.db_search_bot_users("quiet_target")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["user_id"], 5151)
        self.assertEqual(result[0]["status"], "none")

        text, keyboard = subscriptions_view(0, "all", "quiet_target")
        self.assertIn("بحث في مستخدمي البوت", text)
        self.assertIn("غير مشترك", text)
        callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
        self.assertIn("adm_sub:quiet_activation:5151", callbacks)

    def test_admin_user_search_shows_active_subscription_state(self):
        from handlers.admin import subscriptions_view

        database.db_extend_subscription(4242, 777, 30)
        result = database.db_search_bot_users("subscriber")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["status"], "active")

        text, _ = subscriptions_view(0, "all", "subscriber")
        self.assertIn("✅ مشترك", text)

    def test_main_menu_ignores_telegram_unchanged_message_bad_request(self):
        from handlers.user import show_main_menu

        class UnchangedQuery(FakeQuery):
            async def edit_message_text(self, text, **kwargs):
                raise BadRequest("Message is not modified")

        query = UnchangedQuery("main_menu")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser())
        asyncio.run(show_main_menu(update, SimpleNamespace()))
        self.assertEqual(query.edits, [])

    def test_main_menu_callback_uses_the_canonical_welcome_text(self):
        from handlers.user import show_main_menu

        user = FakeUser(4902, first_name="Home_User")
        query = FakeQuery("main_menu")
        update = SimpleNamespace(callback_query=query, effective_user=user)
        asyncio.run(show_main_menu(update, SimpleNamespace()))

        expected = main.TEXT["welcome"].format(first_name=r"Home\_User")
        self.assertEqual(query.edits[0][0], expected)
        self.assertIsNotNone(query.edits[0][1]["reply_markup"])

    def test_global_error_handler_does_not_report_unchanged_message(self):
        bot = FakeBot()
        context = SimpleNamespace(error=BadRequest("Message is not modified"), bot=bot)
        asyncio.run(main.global_error_handler(None, context))
        self.assertEqual(bot.sent, [])

    def test_global_error_handler_does_not_report_user_blocked_bot(self):
        bot = FakeBot()
        context = SimpleNamespace(error=Forbidden("bot was blocked by the user"), bot=bot)
        asyncio.run(main.global_error_handler(None, context))
        self.assertEqual(bot.sent, [])

    def test_global_error_handler_does_not_report_telegram_network_failure(self):
        bot = FakeBot()
        context = SimpleNamespace(error=NetworkError("network unavailable"), bot=bot)
        asyncio.run(main.global_error_handler(None, context))
        self.assertEqual(bot.sent, [])

    def test_temp_broadcast_delete_bad_request_is_removed_without_retries(self):
        from handlers.common import cleanup_temp_broadcast_messages

        class PermanentDeleteFailureBot(FakeBot):
            async def delete_message(self, chat_id, message_id):
                self.deleted.append((chat_id, message_id))
                raise BadRequest("Message to delete not found")

        past = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)
        ).isoformat()
        database.db_schedule_temp_message_deletion(2001, 7001, past)
        bot = PermanentDeleteFailureBot()

        asyncio.run(cleanup_temp_broadcast_messages(SimpleNamespace(bot=bot)))

        self.assertEqual(bot.deleted, [(2001, 7001)])
        self.assertEqual(database.db_get_due_temp_message_deletions(past), [])
        with database.db_lock:
            remaining = (
                database.get_db()
                .execute("SELECT COUNT(*) FROM temp_broadcast_deletions")
                .fetchone()[0]
            )
        self.assertEqual(remaining, 0)

    def _gift_offer_fixture(self, code="OFFERGIFT"):
        raw_token = hashlib.sha256(os.urandom(24)).hexdigest()
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        offer_id, _ = database.db_create_offer(
            token_hash,
            "عرض كود الهدية",
            5,
            datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1),
            {"usdt": {"price": "5", "wallet_trc20": "T-wallet"}},
            777,
            link_token=raw_token,
        )
        url = f"https://t.me/TestBot?start=offer_{raw_token}"
        database.db_create_gift_code(code, 0, 2, 777, offer_url=url)
        return offer_id, token_hash, raw_token, code

    def test_offer_gift_code_counts_only_after_full_payment_approval(self):
        user_id = 8185
        database.db_upsert_user(FakeUser(user_id, "Offer Gift", "offer_gift"))
        offer_id, token_hash, _raw_token, code = self._gift_offer_fixture()

        status, details = database.db_redeem_gift_code(code, user_id, actor_id=user_id)
        self.assertEqual(status, "accepted")
        self.assertEqual(details["offer_id"], offer_id)
        self.assertEqual(database.get_db().execute(
            "SELECT status FROM gift_subscription_requests WHERE code=? AND user_id=?",
            (code, user_id),
        ).fetchone()["status"], "pending")
        self.assertEqual(database.get_db().execute(
            "SELECT used_count FROM gift_subscription_codes WHERE code=?", (code,)
        ).fetchone()[0], 0)
        self.assertEqual(database.db_list_gift_code_history()[0]["request_count"], 0)

        _, claim, claim_status = database.db_claim_offer(token_hash, user_id)
        self.assertEqual(claim_status, "claimed")
        self.assertEqual(database.db_redeem_gift_code(code, user_id)[0], "accepted")
        self.assertEqual(database.db_list_gift_code_history()[0]["request_count"], 0)
        self.assertEqual(database.get_db().execute(
            "SELECT used_count FROM gift_subscription_codes WHERE code=?", (code,)
        ).fetchone()[0], 0)
        payment_id, _ = database.db_create_offer_payment(offer_id, claim["id"], user_id, "usdt", "5")
        self.assertTrue(database.db_submit_offer_payment_txid(payment_id, user_id, "offer-gift-paid")[0])
        self.assertTrue(database.db_decide_offer_payment(payment_id, True))

        request = database.get_db().execute(
            "SELECT status FROM gift_subscription_requests WHERE code=? AND user_id=?",
            (code, user_id),
        ).fetchone()
        self.assertEqual(request["status"], "approved")
        self.assertEqual(database.get_db().execute(
            "SELECT used_count FROM gift_subscription_codes WHERE code=?", (code,)
        ).fetchone()[0], 1)
        self.assertEqual(database.db_list_gift_code_history()[0]["request_count"], 1)

    def test_partial_offer_payment_does_not_complete_gift_code_redemption(self):
        user_id = 8186
        database.db_upsert_user(FakeUser(user_id, "Partial Gift", "partial_gift"))
        offer_id, token_hash, _raw_token, code = self._gift_offer_fixture("PARTIALGIFT")
        self.assertEqual(database.db_redeem_gift_code(code, user_id)[0], "accepted")
        _, claim, _ = database.db_claim_offer(token_hash, user_id)
        payment_id, _ = database.db_create_offer_payment(offer_id, claim["id"], user_id, "usdt", "5")
        self.assertTrue(database.db_submit_offer_payment_txid(payment_id, user_id, "partial-gift-paid")[0])
        self.assertTrue(database.db_decide_offer_payment(
            payment_id, True, acceptance_type="partial", paid_amount="2", remaining_amount="3"
        ))
        request = database.get_db().execute(
            "SELECT status FROM gift_subscription_requests WHERE code=? AND user_id=?",
            (code, user_id),
        ).fetchone()
        self.assertEqual(request["status"], "pending")
        self.assertEqual(database.get_db().execute(
            "SELECT used_count FROM gift_subscription_codes WHERE code=?", (code,)
        ).fetchone()[0], 0)

    def test_gift_offer_migration_releases_uncompleted_legacy_redemptions(self):
        code = "LEGACYGIFT"
        users = (8187, 8188)
        for user_id in users:
            database.db_upsert_user(FakeUser(user_id, "Legacy", f"legacy_{user_id}"))
        offer_id, token_hash, _raw_token, code = self._gift_offer_fixture(code)
        claims = [database.db_claim_offer(token_hash, user_id)[1] for user_id in users]
        for user_id in users:
            self.assertEqual(database.db_redeem_gift_code(code, user_id)[0], "accepted")
        payment_id, _ = database.db_create_offer_payment(offer_id, claims[0]["id"], users[0], "usdt", "5")
        self.assertTrue(database.db_submit_offer_payment_txid(payment_id, users[0], "legacy-gift-paid")[0])
        self.assertTrue(database.db_decide_offer_payment(payment_id, True))
        with database.db_lock:
            conn = database.get_db()
            conn.execute(
                "UPDATE gift_subscription_requests SET status='approved',offer_id=NULL WHERE code=?",
                (code,),
            )
            conn.execute("UPDATE gift_subscription_codes SET used_count=2 WHERE code=?", (code,))
            conn.commit()

        database.init_db()

        rows = database.get_db().execute(
            "SELECT user_id,status,offer_id FROM gift_subscription_requests WHERE code=? ORDER BY user_id",
            (code,),
        ).fetchall()
        self.assertEqual([(row["user_id"], row["status"]) for row in rows], [
            (users[0], "approved"), (users[1], "pending")
        ])
        self.assertTrue(all(row["offer_id"] == offer_id for row in rows))
        self.assertEqual(database.get_db().execute(
            "SELECT used_count FROM gift_subscription_codes WHERE code=?", (code,)
        ).fetchone()[0], 1)

    def test_gift_code_history_lists_codes_and_details_show_subscriber_phone(self):
        from handlers.admin import handle_admin_callback

        user = FakeUser(8181, "Gift Subscriber", "gift_user")
        second_user = FakeUser(8182, "Second Subscriber", "gift_user_2")
        database.db_create_gift_code("HELLO2026", 30, 3, 777)
        for subscriber, phone in ((user, "+963900000001"), (second_user, "+963900000002")):
            database.db_upsert_user(subscriber)
            status, _ = database.db_redeem_gift_code(
                "hello2026", subscriber.id, actor_id=subscriber.id
            )
            self.assertEqual(status, "accepted")
            database.db_save_user_phone(subscriber.id, phone)
            database.db_record_gift_phone(subscriber.id, phone)

        history_query = FakeQuery("adm_gift:history")
        update = SimpleNamespace(
            effective_user=FakeUser(777), callback_query=history_query
        )
        context = SimpleNamespace(user_data={})
        with patch("handlers.admin.ADMIN_IDS", [777]):
            asyncio.run(handle_admin_callback(update, context))
        list_text, list_kwargs = history_query.edits[0]
        list_markup = list_kwargs["reply_markup"]
        buttons = [button for row in list_markup.inline_keyboard for button in row]
        code_button = next(button for button in buttons if button.callback_data.startswith("adm_gift:detail:"))
        self.assertIn("HELLO2026", code_button.text)
        self.assertIn("اختر كودًا", list_text)

        detail_query = FakeQuery(code_button.callback_data)
        update.callback_query = detail_query
        with patch("handlers.admin.ADMIN_IDS", [777]):
            asyncio.run(handle_admin_callback(update, context))
        detail_text = detail_query.edits[0][0]
        self.assertIn("HELLO2026", detail_text)
        self.assertIn("Gift Subscriber", detail_text)
        self.assertIn("@gift_user", detail_text)
        self.assertIn("8181", detail_text)
        self.assertIn("+963900000001", detail_text)
        self.assertIn("⬤ المشترك:", detail_text)
        self.assertIn("+963900000002", detail_text)

    def test_offer_gift_code_has_separate_completed_and_phone_verified_logs(self):
        from handlers.admin import gift_code_detail_view, handle_admin_callback

        completed_user = FakeUser(8191, "Completed User", "completed_user")
        verified_user = FakeUser(8192, "Verified Only", "verified_only")
        _offer_id, _token_hash, _raw_token, code = self._gift_offer_fixture("TWOLOGS")
        for user, phone in (
            (completed_user, "+963900000091"),
            (verified_user, "+963900000092"),
        ):
            database.db_upsert_user(user)
            self.assertEqual(database.db_redeem_gift_code(code, user.id)[0], "accepted")
            database.db_record_gift_phone(user.id, phone)
        database.get_db().execute(
            "UPDATE gift_subscription_requests SET status='approved' WHERE code=? AND user_id=?",
            (code, completed_user.id),
        )
        database.get_db().commit()

        history = database.db_list_gift_code_history()[0]
        self.assertEqual(history["completed_count"], 1)
        self.assertEqual(history["verified_count"], 1)

        completed_text, completed_markup = gift_code_detail_view(0, 0, "completed")
        verified_text, verified_markup = gift_code_detail_view(0, 0, "verified")
        self.assertIn("Completed User", completed_text)
        self.assertIn("+963900000091", completed_text)
        self.assertIn("Verified Only", verified_text)
        self.assertIn("+963900000092", verified_text)
        self.assertNotIn("Verified Only", completed_text)
        self.assertNotIn("Completed User", verified_text)
        self.assertIn("تحققوا من الرقم ولم يكملوا العرض", verified_text)
        callbacks = {
            button.callback_data
            for markup in (completed_markup, verified_markup)
            for row in markup.inline_keyboard
            for button in row
        }
        self.assertIn("adm_gift:detail:0:completed:0", callbacks)
        self.assertIn("adm_gift:detail:0:verified:0", callbacks)

        query = FakeQuery("adm_gift:detail:0:verified:0")
        update = SimpleNamespace(effective_user=FakeUser(777), callback_query=query)
        with patch("handlers.admin.ADMIN_IDS", [777]):
            asyncio.run(handle_admin_callback(update, SimpleNamespace(user_data={})))
        self.assertIn("Verified Only", query.edits[0][0])
        self.assertIn("+963900000092", query.edits[0][0])

    def test_gift_history_excludes_previously_saved_phone_without_new_share(self):
        from handlers.admin import gift_code_detail_view

        user = FakeUser(8193, "New Phone User", "new_phone_user")
        _offer_id, _token_hash, _raw_token, code = self._gift_offer_fixture("SAVEDPHONE")
        database.db_upsert_user(user)
        self.assertEqual(database.db_redeem_gift_code(code, user.id)[0], "accepted")
        database.db_save_user_phone(user.id, "+963900000093")

        history = database.db_list_gift_code_history(request_group="verified")[0]
        self.assertEqual(history["verified_count"], 0)
        self.assertEqual(history["request_count"], 0)
        self.assertEqual(history["requests"], [])
        detail, _markup = gift_code_detail_view(0, 0, "verified")
        self.assertNotIn("New Phone User", detail)
        self.assertNotIn("+963900000093", detail)

    def test_gift_redemption_reuses_saved_phone_without_contact_keyboard(self):
        from handlers.user import handle_text

        user = FakeUser(8194, "Returning User", "returning_user")
        database.db_upsert_user(user)
        database.db_save_user_phone(user.id, "+963900000094")
        database.db_create_gift_code("RETURNING", 30, 1, 777)
        message = FakeMessage("RETURNING")
        context = SimpleNamespace(user_data={"gift_waiting_code": True}, bot=FakeBot())
        update = SimpleNamespace(effective_user=user, message=message, update_id=819400)

        asyncio.run(handle_text(update, context))

        self.assertNotIn("gift_waiting_phone", context.user_data)
        self.assertEqual(context.bot.sent, [])
        request = database.get_db().execute(
            "SELECT phone FROM gift_subscription_requests WHERE code='RETURNING' AND user_id=?",
            (user.id,),
        ).fetchone()
        self.assertEqual(request["phone"], "")

    def test_new_phone_share_is_logged_only_for_the_gift_code_being_completed(self):
        user = FakeUser(8195, "Scoped User", "scoped_user")
        database.db_upsert_user(user)
        _offer_a, _hash_a, _raw_a, code_a = self._gift_offer_fixture("PHONEA")
        _offer_b, _hash_b, _raw_b, code_b = self._gift_offer_fixture("PHONEB")
        self.assertEqual(database.db_redeem_gift_code(code_a, user.id)[0], "accepted")
        self.assertEqual(database.db_redeem_gift_code(code_b, user.id)[0], "accepted")

        database.db_record_gift_phone(user.id, "+963900000095", code=code_a)

        history = {
            item["code"]["code"]: item
            for item in database.db_list_gift_code_history(request_group="verified")
        }
        self.assertEqual(history[code_a]["verified_count"], 1)
        self.assertEqual(history[code_a]["requests"][0]["phone"], "+963900000095")
        self.assertEqual(history[code_b]["verified_count"], 0)

    def test_contact_submission_records_phone_on_current_gift_code(self):
        from handlers.user import handle_contact

        user = FakeUser(8196, "Contact User", "contact_user")
        database.db_upsert_user(user)
        _offer_id, _token_hash, _raw_token, code = self._gift_offer_fixture("CONTACTLOG")
        self.assertEqual(database.db_redeem_gift_code(code, user.id)[0], "accepted")
        message = FakeMessage()
        message.contact = SimpleNamespace(user_id=user.id, phone_number="+963900000096")
        context = SimpleNamespace(
            user_data={"gift_waiting_phone": True, "gift_phone_code": code}
        )
        update = SimpleNamespace(effective_user=user, message=message)

        asyncio.run(handle_contact(update, context))

        history = database.db_list_gift_code_history(request_group="verified")[0]
        self.assertEqual(history["requests"][0]["phone"], "+963900000096")
        self.assertEqual(history["code"]["code"], code)
        self.assertFalse(context.user_data.get("gift_waiting_phone"))

    def test_admin_home_contains_operations_summary_without_operations_screen(self):
        from handlers.admin import _admin_home_view, _admin_section_view

        stats = {
            "new_week": 5,
            "new_previous_week": 4,
            "total": 100,
            "vip_active": 20,
            "bot_banned": 2,
            "new_today": 1,
            "new_month": 12,
            "pending": 3,
            "approved_this_month": 7,
            "rejected_this_month": 1,
            "linked_channels": 4,
            "enabled_channels": 3,
            "eligible_channels": 2,
            "broadcast_sent": 9,
            "broadcast_failed": 1,
        }
        with (
            patch("handlers.admin.db_get_stats", return_value=stats),
            patch("handlers.admin.db_count_payments", return_value=11),
            patch("handlers.admin.db_count_subscriptions", return_value=12),
            patch("handlers.admin.db_count_admin_support_notifications", return_value=13),
            patch("handlers.admin.db_count_pending_offer_payments", return_value=14),
        ):
            text, markup = asyncio.run(_admin_home_view(777, "@sample_bot"))

        callbacks = [
            button.callback_data
            for row in markup.inline_keyboard
            for button in row
        ]
        self.assertIn("💳 مدفوعات تحتاج مراجعة: <b>11</b>", text)
        self.assertIn("👥 اشتراكات قيد المعالجة: <b>12</b>", text)
        self.assertIn("💬 إشعارات دعم غير مقروءة: <b>13</b>", text)
        self.assertIn("🧾 دفعات عروض تنتظر المراجعة: <b>14</b>", text)
        self.assertLess(
            text.index("🧭 <b>ملخص المتابعة</b>"),
            text.index("🔗 <b>روابط البوت والقنوات</b>"),
        )
        expected_links = {
            "بدء البوت": "https://t.me/sample_bot?start=home",
            "الدعم الثابت": "https://t.me/sample_bot?start=support",
            "القنوات العامة": "https://t.me/Syri18bot?start=public_channels",
            "القنوات الخاصة": "https://t.me/Syri18bot?start=vip_full",
            "الاشتراك بقناة واحدة": "https://t.me/Syri18bot?start=individual_channels",
        }
        for label, link in expected_links.items():
            self.assertIn(f"{label}: <code>{link}</code>", text)
        self.assertTrue(
            all(
                button.copy_text is None
                for row in markup.inline_keyboard
                for button in row
            )
        )
        _, users_markup = asyncio.run(_admin_section_view("users", 777))
        users_callbacks = [
            button.callback_data for row in users_markup.inline_keyboard for button in row
        ]
        self.assertNotIn("adm_start_link", users_callbacks)
        self.assertNotIn("adm_support_link", users_callbacks)
        self.assertNotIn("مركز العمليات", text)
        self.assertNotIn("adm_operations", callbacks)
        self.assertIn("pub:new", callbacks)
        self.assertIn("adm_section:users", callbacks)
        self.assertIn("adm_section:payments", callbacks)
        self.assertIn("offer_admin:home", callbacks)

    def test_gift_code_menu_keeps_its_history_and_create_actions(self):
        from handlers.admin import gift_codes_menu_view

        menu_text, menu_markup = gift_codes_menu_view()
        callbacks = [
            button.callback_data
            for row in menu_markup.inline_keyboard
            for button in row
        ]
        self.assertNotIn("adm_gift:list", callbacks)
        self.assertNotIn("طلبات الأكواد", menu_text)
        self.assertIn("adm_gift:history", callbacks)
        self.assertIn("adm_gift:create", callbacks)

    def test_phone_confirmation_keyboard_keeps_contact_button_visible(self):
        from handlers.common import phone_confirmation_keyboard, send_phone_confirmation

        keyboard = phone_confirmation_keyboard()
        button = keyboard.keyboard[0][0]
        self.assertTrue(button.request_contact)
        self.assertEqual(button.text, "✅ تــأكــيــد ✅")
        self.assertTrue(keyboard.one_time_keyboard)
        self.assertFalse(keyboard.is_persistent)

        bot = FakeBot()
        asyncio.run(send_phone_confirmation(bot, 8181))
        self.assertEqual(len(bot.sent), 2)
        prompt_button = bot.sent[0][1]["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(prompt_button.callback_data, "phone_share:show")
        self.assertTrue(bot.sent[1][1]["reply_markup"].keyboard[0][0].request_contact)

        from handlers.user import handle_callback

        user = FakeUser(8181)
        query = FakeQuery("phone_share:show")
        update = SimpleNamespace(
            effective_user=user,
            effective_chat=SimpleNamespace(type="private"),
            callback_query=query,
        )
        context = SimpleNamespace(user_data={}, bot=bot)
        asyncio.run(handle_callback(update, context))
        self.assertTrue(bot.sent[-1][1]["reply_markup"].keyboard[0][0].request_contact)
        self.assertTrue(database.db_is_phone_confirmation_keyboard_pending(user.id))
        database.db_clear_phone_confirmation_keyboard(user.id)

    def test_phone_confirmation_is_not_resent_when_phone_is_already_stored(self):
        from handlers.common import send_phone_confirmation

        user_id = 8185
        database.db_upsert_user(FakeUser(user_id))
        database.db_save_user_phone(user_id, "+963900000085")
        bot = FakeBot()

        shown = asyncio.run(send_phone_confirmation(bot, user_id))

        self.assertFalse(shown)
        self.assertEqual(bot.sent, [])

    def test_show_phone_button_preserves_phone_wait_state(self):
        from handlers.user import clear_waiting_inputs

        user = FakeUser(8182)
        context = SimpleNamespace(
            user_data={"gift_waiting_phone": True, "gift_offer_url": "https://example.test"}
        )
        update = SimpleNamespace(
            effective_user=user,
            callback_query=FakeQuery("phone_share:show"),
            update_id=818200,
        )

        asyncio.run(clear_waiting_inputs(update, context))

        self.assertTrue(context.user_data["gift_waiting_phone"])
        self.assertEqual(context.user_data["gift_offer_url"], "https://example.test")

    def test_start_removes_legacy_phone_keyboard_without_tracking_record(self):
        from telegram import ReplyKeyboardRemove
        from handlers.common import (
            begin_phone_keyboard_removal_update,
            finish_phone_keyboard_removal_update,
            install_phone_keyboard_removal_middleware,
        )
        from handlers.user import cancel_phone_confirmation_on_interaction

        user = FakeUser(8184, "Legacy Phone User", "legacy_phone_user")
        message = FakeMessage("/start")
        update = SimpleNamespace(
            effective_user=user,
            effective_chat=SimpleNamespace(type="private"),
            message=message,
            update_id=818400,
        )
        bot = FakeBot()
        install_phone_keyboard_removal_middleware(bot)
        context = SimpleNamespace(user_data={}, bot=bot)

        async def process_start():
            token = begin_phone_keyboard_removal_update()
            await cancel_phone_confirmation_on_interaction(update, context)
            await finish_phone_keyboard_removal_update(bot, token)

        asyncio.run(process_start())

        self.assertEqual(message.replies, [])
        self.assertEqual(len(bot.sent), 1)
        self.assertIsInstance(bot.sent[0][1]["reply_markup"], ReplyKeyboardRemove)
        self.assertTrue(bot.sent[0][1]["disable_notification"])
        self.assertEqual(bot.deleted, [(user.id, 7001)])

    def test_phone_keyboard_removal_is_attached_to_normal_bot_reply(self):
        from telegram import ReplyKeyboardRemove
        from handlers.common import (
            begin_phone_keyboard_removal_update,
            finish_phone_keyboard_removal_update,
            install_phone_keyboard_removal_middleware,
            mark_phone_keyboard_removal_target,
        )

        user = FakeUser(8185)
        database.db_mark_phone_confirmation_keyboard_shown(user.id)
        bot = FakeBot()
        install_phone_keyboard_removal_middleware(bot)

        async def send_reply():
            token = begin_phone_keyboard_removal_update()
            mark_phone_keyboard_removal_target(user.id)
            await bot.send_message(chat_id=user.id, text="📩 للتواصل مع الإدارة")
            await finish_phone_keyboard_removal_update(bot, token)

        asyncio.run(send_reply())

        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(bot.sent[0][1]["text"], "📩 للتواصل مع الإدارة")
        self.assertIsInstance(bot.sent[0][1]["reply_markup"], ReplyKeyboardRemove)
        self.assertFalse(database.db_is_phone_confirmation_keyboard_pending(user.id))

    def test_inline_reply_uses_immediately_deleted_removal_message(self):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardRemove
        from handlers.common import (
            begin_phone_keyboard_removal_update,
            finish_phone_keyboard_removal_update,
            install_phone_keyboard_removal_middleware,
            mark_phone_keyboard_removal_target,
        )

        user = FakeUser(8186)
        database.db_mark_phone_confirmation_keyboard_shown(user.id)
        bot = FakeBot()
        install_phone_keyboard_removal_middleware(bot)
        inline_markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("متابعة", callback_data="continue")]]
        )

        async def send_reply():
            token = begin_phone_keyboard_removal_update()
            mark_phone_keyboard_removal_target(user.id)
            await bot.send_message(
                chat_id=user.id, text="الرد مع زر", reply_markup=inline_markup
            )
            await finish_phone_keyboard_removal_update(bot, token)

        asyncio.run(send_reply())

        self.assertEqual(len(bot.sent), 2)
        self.assertEqual(bot.sent[0][1]["text"], "\u2063")
        self.assertIsInstance(bot.sent[0][1]["reply_markup"], ReplyKeyboardRemove)
        self.assertEqual(bot.deleted, [(user.id, 7001)])
        self.assertIs(bot.sent[1][1]["reply_markup"], inline_markup)

    def test_phone_keyboard_removal_retries_once_after_timeout(self):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardRemove
        from telegram.error import TimedOut
        from handlers.common import (
            begin_phone_keyboard_removal_update,
            finish_phone_keyboard_removal_update,
            install_phone_keyboard_removal_middleware,
            mark_phone_keyboard_removal_target,
        )

        class FlakyBot(FakeBot):
            def __init__(self):
                super().__init__()
                self.attempts = 0

            async def send_message(self, chat_id, **kwargs):
                self.attempts += 1
                if self.attempts == 1:
                    raise TimedOut("simulated Telegram timeout")
                self.sent.append((chat_id, kwargs))
                return SimpleNamespace(
                    message_id=7000 + len(self.sent),
                    chat=SimpleNamespace(id=chat_id),
                )

        user = FakeUser(8188)
        database.db_mark_phone_confirmation_keyboard_shown(user.id)
        bot = FlakyBot()
        install_phone_keyboard_removal_middleware(bot)
        inline_markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("متابعة", callback_data="continue")]]
        )

        async def send_reply():
            token = begin_phone_keyboard_removal_update()
            mark_phone_keyboard_removal_target(user.id)
            await bot.send_message(
                chat_id=user.id, text="رد بعد إعادة المحاولة", reply_markup=inline_markup
            )
            await finish_phone_keyboard_removal_update(bot, token)

        asyncio.run(send_reply())

        self.assertEqual(bot.attempts, 3)
        self.assertIsInstance(bot.sent[0][1]["reply_markup"], ReplyKeyboardRemove)
        self.assertEqual(bot.sent[1][1]["text"], "رد بعد إعادة المحاولة")
        self.assertIs(bot.sent[1][1]["reply_markup"], inline_markup)
        self.assertFalse(database.db_is_phone_confirmation_keyboard_pending(user.id))

    def test_blocked_user_does_not_trigger_keyboard_or_reply_retries(self):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        from handlers.common import (
            begin_phone_keyboard_removal_update,
            finish_phone_keyboard_removal_update,
            install_phone_keyboard_removal_middleware,
            mark_phone_keyboard_removal_target,
        )

        user = FakeUser(8187)
        bot = FakeBot(forbidden_ids=(user.id,))
        install_phone_keyboard_removal_middleware(bot)
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("متابعة", callback_data="continue")]]
        )

        async def send_reply():
            token = begin_phone_keyboard_removal_update()
            mark_phone_keyboard_removal_target(user.id)
            try:
                await bot.send_message(chat_id=user.id, text="رد", reply_markup=markup)
            finally:
                await finish_phone_keyboard_removal_update(bot, token)

        with self.assertRaises(Forbidden):
            asyncio.run(send_reply())
        self.assertEqual(len(bot.sent), 1)

    def test_any_message_during_phone_wait_cancels_and_hides_keyboard(self):
        from handlers.user import cancel_phone_confirmation_on_interaction

        user = FakeUser(8183, "Phone User", "phone_user")
        database.db_upsert_user(user)
        database.db_grant_subscription_silently(user.id, user.id, 30)
        database.db_mark_phone_confirmation_keyboard_shown(user.id)
        message = FakeMessage("تأكيد")
        update = SimpleNamespace(
            effective_user=user,
            effective_chat=SimpleNamespace(type="private"),
            message=message,
            update_id=818300,
        )
        bot = FakeBot()
        context = SimpleNamespace(user_data={"gift_waiting_phone": True}, bot=bot)

        asyncio.run(cancel_phone_confirmation_on_interaction(update, context))

        self.assertEqual(len(bot.sent), 0)
        self.assertEqual(message.replies, [])
        self.assertEqual(
            context.user_data["_phone_confirmation_cancelled_update_id"], update.update_id
        )
        self.assertTrue(database.db_is_phone_confirmation_keyboard_pending(user.id))


class InterfaceGuideTests(unittest.TestCase):
    def test_interface_numbering_rebuilds_immutable_message_entities(self):
        from telegram import MessageEntity
        from interface_guide import _decorate

        original = MessageEntity(MessageEntity.BOLD, offset=2, length=5)
        updated_text, kwargs = _decorate(
            "عنوان",
            (7, "اختبار"),
            {"entities": [original]},
        )

        prefix = "【واجهة: (7) اختبار】\n\n\n"
        self.assertTrue(updated_text.startswith(prefix))
        self.assertEqual(original.offset, 2)
        self.assertEqual(
            kwargs["entities"][0].offset,
            2 + len(prefix.encode("utf-16-le")) // 2,
        )
        self.assertEqual(kwargs["entities"][0].length, 5)
        self.assertEqual(kwargs["entities"][0].type, MessageEntity.BOLD)

    def test_route_catalog_resolves_dynamic_callbacks_and_unifies_home_aliases(self):
        from interface_guide import ROUTES, resolve_interface

        for callback in ("adm_channels_page:4", "adm_ch_delete_confirm:-100123:3", "adm_bot_bans_page:7", "reply_to_12345"):
            resolved = resolve_interface(callback)
            self.assertIsNotNone(resolved, callback)
            self.assertGreater(resolved[0], 0)
        self.assertEqual(resolve_interface("offer_admin:detail:17")[0], 235)
        self.assertIsNotNone(resolve_interface("offer_admin:methods:17"))
        self.assertIsNotNone(resolve_interface("offer_admin:method_toggle:17:usdt"))
        self.assertEqual(resolve_interface("main_menu"), resolve_interface("back_to_start"))
        self.assertEqual(resolve_interface("main_menu")[1], "القائمة الرئيسية")
        self.assertEqual(resolve_interface("adm_main")[0], 68)
        self.assertIsNone(resolve_interface("adm_operations"))
        self.assertIsNone(resolve_interface("adm_audit:0"))
        self.assertIsNone(resolve_interface("adm_sub:list:pending:0"))
        home_routes = [route for route in ROUTES if route.get("screen_group") == "main_menu"]
        self.assertEqual({route["pattern"] for route in home_routes}, {"main_menu", "back_to_start"})
        self.assertEqual(len({route["id"] for route in home_routes}), 1)
        numbers = [route["id"] for route in ROUTES if route.get("screen_group") != "main_menu"]
        self.assertEqual(len(numbers), len(set(numbers)))

    def test_interface_prefix_and_text_state_catalog(self):
        from interface_guide import ROUTES, _prefix_text, interface_context_for_state

        labeled, _ = _prefix_text("نص الشاشة", (10, "القنوات المرتبطة"))
        self.assertTrue(labeled.startswith("【واجهة: (10) القنوات المرتبطة】\n\n\n"))
        self.assertEqual(labeled.split("\n", 3)[:3], ["【واجهة: (10) القنوات المرتبطة】", "", ""])
        self.assertEqual(_prefix_text("رسالة مستخدم", None)[0], "رسالة مستخدم")
        route = next(item for item in ROUTES if item.get("kind") == "admin_state" and item.get("state") == "broadcast_temp_duration")
        self.assertEqual(interface_context_for_state({"admin_action": "broadcast_temp_duration"}),
                         (route["id"], route["title"]))
        self.assertIsNone(interface_context_for_state({"admin_action": "unknown_user_state"}))

    def test_callback_interface_number_is_admin_only(self):
        from telegram import CallbackQuery, User
        from interface_guide import install_interface_numbering

        admin = CallbackQuery("admin-query", User(777, "admin", False), "chat", data="adm_channels_page:2")
        regular_user = CallbackQuery("user-query", User(888, "user", False), "chat", data="adm_channels_page:2")

        async def exercise():
            await admin.edit_message_text("القائمة")
            await regular_user.edit_message_text("القائمة")

        with (
            patch.object(CallbackQuery, "edit_message_text", new=AsyncMock()) as raw_edit,
            patch.object(__import__("telegram").Message, "reply_text", new=AsyncMock()),
            patch("interface_guide.ADMIN_IDS", [777]),
        ):
            install_interface_numbering()
            asyncio.run(exercise())

        admin_text = raw_edit.await_args_list[0].args[-1]
        self.assertTrue(admin_text.startswith("【واجهة: ("))
        self.assertEqual(admin_text.count("\n"), 3)
        bold_entity = raw_edit.await_args_list[0].kwargs["entities"][0]
        self.assertEqual(bold_entity.type, "bold")
        self.assertEqual(raw_edit.await_args_list[1].args[-1], "القائمة")

    def test_caption_interface_number_uses_caption_entities(self):
        from telegram import CallbackQuery, Chat, Message, MessageEntity, User
        from interface_guide import install_interface_numbering

        admin = CallbackQuery(
            "admin-caption", User(777, "admin", False), "chat", data="adm_channels_page:2"
        )
        message = Message(
            123,
            datetime.datetime.now(datetime.timezone.utc),
            Chat(777, "private"),
            caption="صورة القنوات",
        )
        markup_admin = CallbackQuery(
            "admin-caption-markup",
            User(777, "admin", False),
            "chat",
            message=message,
            data="adm_channels_page:2",
        )

        async def exercise():
            await admin.edit_message_caption(caption="نص جديد")
            await markup_admin.edit_message_reply_markup(reply_markup=None)

        with (
            patch.object(CallbackQuery, "edit_message_text", new=AsyncMock()),
            patch.object(
                CallbackQuery, "edit_message_caption", new=AsyncMock()
            ) as raw_caption_edit,
            patch.object(CallbackQuery, "edit_message_reply_markup", new=AsyncMock()),
            patch.object(__import__("telegram").Message, "reply_text", new=AsyncMock()),
            patch("interface_guide.ADMIN_IDS", [777]),
        ):
            install_interface_numbering()
            asyncio.run(exercise())

        self.assertEqual(len(raw_caption_edit.await_args_list), 2)
        for call in raw_caption_edit.await_args_list:
            self.assertNotIn("entities", call.kwargs)
            self.assertIn("caption_entities", call.kwargs)
            self.assertTrue(
                any(entity.type == MessageEntity.BOLD for entity in call.kwargs["caption_entities"])
            )

    def test_markup_only_button_transition_gets_a_number(self):
        from telegram import CallbackQuery, Chat, Message, User
        from interface_guide import install_interface_numbering

        message = Message(123, datetime.datetime.now(datetime.timezone.utc), Chat(777, "private"), text="قائمة المستخدمين")
        admin = CallbackQuery("admin-markup", User(777, "admin", False), "chat", message=message, data="adm_bot_unban:900:1")

        async def exercise():
            await admin.edit_message_reply_markup(reply_markup=None)

        with (
            patch.object(CallbackQuery, "edit_message_text", new=AsyncMock()) as raw_text_edit,
            patch.object(CallbackQuery, "edit_message_reply_markup", new=AsyncMock()),
            patch("interface_guide.ADMIN_IDS", [777]),
        ):
            install_interface_numbering()
            asyncio.run(exercise())

        numbered = raw_text_edit.await_args.args[-1]
        self.assertTrue(numbered.startswith("【واجهة: ("))
        self.assertIn("\n\n\n", numbered)

    def test_every_inline_button_call_site_is_in_the_route_catalog(self):
        import ast
        import glob
        from interface_guide import ROUTES

        indexed_sites = {
            (source["file"], source["line"])
            for route in ROUTES
            for source in route.get("sources", [])
        }
        missing = []
        for path in glob.glob("handlers/*.py"):
            tree = ast.parse(Path(path).read_text(encoding="utf-8"), filename=path)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                is_button = (isinstance(node.func, ast.Name) and node.func.id == "InlineKeyboardButton") or (
                    isinstance(node.func, ast.Attribute) and node.func.attr == "InlineKeyboardButton"
                )
                if is_button and any(keyword.arg == "callback_data" for keyword in node.keywords):
                    if (path, node.lineno) not in indexed_sites:
                        missing.append((path, node.lineno))
        self.assertEqual(missing, [])
