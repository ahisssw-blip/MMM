import asyncio
import datetime
import logging
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from telegram import Chat, Message, Update, User

import background_jobs
import main
from handlers.user import handle_text
from error_reporting import _format_record


class ErrorReportTimezoneTests(unittest.TestCase):
    def test_error_timestamp_is_formatted_in_damascus_timezone(self):
        record = logging.LogRecord(
            name="test",
            level=logging.ERROR,
            pathname="example.py",
            lineno=1,
            msg="sample error",
            args=(),
            exc_info=None,
        )
        created = datetime.datetime(2026, 12, 24, 0, 10, 2, tzinfo=datetime.timezone.utc)
        record.created = created.timestamp()

        formatted = _format_record(record)
        expected = created.astimezone(ZoneInfo("Asia/Damascus")).isoformat(timespec="seconds")
        self.assertIn(f"الوقت (بتوقيت دمشق): {expected}", formatted)


class MessageRoutingRegressionTests(unittest.TestCase):
    @staticmethod
    def _message_update(*, channel_post=False):
        now = datetime.datetime.now(datetime.timezone.utc)
        if channel_post:
            message = Message(
                message_id=1,
                date=now,
                chat=Chat(id=-100123, type=Chat.CHANNEL),
                text="channel announcement",
            )
            return Update(update_id=1, channel_post=message)

        message = Message(
            message_id=2,
            date=now,
            chat=Chat(id=123, type=Chat.PRIVATE),
            from_user=User(id=123, first_name="Test", is_bot=False),
            text="hello bot",
        )
        return Update(update_id=2, message=message)

    def test_general_user_message_filter_rejects_channel_posts(self):
        update = self._message_update(channel_post=True)
        self.assertFalse(main._USER_MESSAGE_FILTER.check_update(update))

    def test_general_user_message_filter_accepts_regular_text_messages(self):
        update = self._message_update()
        self.assertTrue(main._USER_MESSAGE_FILTER.check_update(update))

    def test_handle_text_logs_and_returns_for_update_without_message_user(self):
        update = self._message_update(channel_post=True)
        with patch("handlers.user.logger.error") as error_log:
            asyncio.run(handle_text(update, SimpleNamespace()))
        error_log.assert_called_once()


class BackgroundJobCancellationTests(unittest.TestCase):
    def test_cancelled_job_is_released_for_retry_and_cancellation_propagates(self):
        job = {"id": 42, "job_type": "delete_message", "payload_json": "{}"}
        with (
            patch.object(background_jobs, "db_claim_background_jobs", return_value=[job]) as claim,
            patch.object(
                background_jobs,
                "_run_job",
                new_callable=AsyncMock,
                side_effect=asyncio.CancelledError,
            ),
            patch.object(background_jobs, "db_fail_background_job") as fail_job,
        ):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(background_jobs.run_background_jobs(SimpleNamespace()))

        claim.assert_called_once_with(limit=1)
        fail_job.assert_called_once_with(42, "Worker cancelled before completion")


if __name__ == "__main__":
    unittest.main()
