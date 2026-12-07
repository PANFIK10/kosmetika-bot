import importlib.util
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import EditMessageText, SendMessage

from reminders import MOSCOW, ReminderStore, due_reminders, send_due_reminders


with patch.dict(os.environ, {
    "BOT_TOKEN": "123456789:TEST_TOKEN_FOR_OFFLINE_TESTS_ONLY",
    "OPENROUTER_API_KEY": "test-key",
    "TEXT_MODEL": "deepseek/deepseek-v4.1-flash-1017",
    "VISION_MODEL": "google/gemini-3-flash-preview",
}):
    spec = importlib.util.spec_from_file_location("cosmetic_bot", Path(__file__).parents[1] / "bot (26).py")
    bot = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bot)


def api_session(content="Готовый ответ", status=200, data=None):
    response = MagicMock(status=status)
    response.json = AsyncMock(return_value=data if data is not None else {
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}]
    })
    session = MagicMock()
    session.post.return_value.__aenter__.return_value = response
    session.__aenter__.return_value = session
    return session


class ChatTests(unittest.IsolatedAsyncioTestCase):
    async def test_questions_and_ingredients_use_deepseek_without_history(self):
        session = api_session()
        with patch.object(bot.aiohttp, "ClientSession", return_value=session):
            await bot.ask_openrouter(text="Помоги написать пост об уходе")
            await bot.ask_openrouter(text="Aqua, Glycerin, Parfum")
        for call, text in zip(session.post.call_args_list, ["Помоги написать пост об уходе", "Aqua, Glycerin, Parfum"]):
            payload = call.kwargs["json"]
            self.assertEqual(payload["model"], "deepseek/deepseek-v4.1-flash-1017")
            self.assertEqual([m["role"] for m in payload["messages"]], ["system", "user"])
            self.assertEqual(payload["messages"][1]["content"], [{"type": "text", "text": text}])
            self.assertEqual(payload["reasoning"]["effort"], "none")
            self.assertGreater(payload["max_tokens"], 0)

    async def test_photo_uses_gemini_and_preserves_question_in_caption(self):
        session = api_session()
        with patch.object(bot.aiohttp, "ClientSession", return_value=session):
            result = await bot.ask_openrouter(text="Есть ли здесь отдушка?", base64_image="aW1hZ2U=")
        payload = session.post.call_args.kwargs["json"]
        self.assertEqual(payload["model"], "google/gemini-3-flash-preview")
        content = payload["messages"][1]["content"]
        self.assertEqual(content[0]["text"], "Есть ли здесь отдушка?")
        self.assertEqual(content[1]["image_url"]["url"], "data:image/jpeg;base64,aW1hZ2U=")
        self.assertEqual(result, "Готовый ответ")

    async def test_unreadable_photo_does_not_charge_for_more_models(self):
        session = api_session("Текст на фото трудно разобрать")
        with patch.object(bot.aiohttp, "ClientSession", return_value=session):
            result = await bot.ask_openrouter(base64_image="aW1hZ2U=")
        self.assertIn("трудно разобрать", result)
        self.assertEqual(session.post.call_count, 1)

    async def test_service_errors_and_malformed_answers_are_handled(self):
        cases = [api_session(status=402), api_session(data={"choices": []}),
                 api_session(content=None), api_session(content="   ")]
        for session in cases:
            with self.subTest(session=session), patch.object(bot.aiohttp, "ClientSession", return_value=session):
                self.assertIn("не удалось получить ответ", await bot.ask_openrouter(text="Вопрос"))

    async def test_text_handler_only_passes_current_text(self):
        message = MagicMock(text="Текущий вопрос", answer=AsyncMock())
        message.reply_to_message.text = "Секрет из прошлого сообщения"
        with patch.object(bot, "ask_openrouter", AsyncMock(return_value="Ответ")) as ask, \
             patch.object(bot, "deliver_result", AsyncMock()):
            await bot.handle_text_ingredients(message)
        ask.assert_awaited_once_with(text="Текущий вопрос")

    async def test_long_answers_are_delivered_in_full_with_telegram_limits(self):
        message = MagicMock(answer=AsyncMock())
        status = MagicMock(edit_text=AsyncMock())
        text = "🌐 Ответ < 1% & ещё текст. " * 500
        await bot.deliver_result(message, status, f"<b>{text}</b>")
        calls = status.edit_text.await_args_list + message.answer.await_args_list
        self.assertEqual("".join(call.args[0] for call in calls), text)
        for call in calls:
            self.assertIsNone(call.kwargs["parse_mode"])
            self.assertLessEqual(len(call.args[0].encode("utf-16-le")) // 2, 4096)

    async def test_telegram_html_error_falls_back_to_plain_text(self):
        error = TelegramBadRequest(method=EditMessageText(text="test", chat_id=1, message_id=1), message="can't parse entities")
        status = MagicMock(edit_text=AsyncMock(side_effect=[error, None]))
        await bot.deliver_result(MagicMock(), status, "<b>Ответ</b>")
        self.assertEqual(status.edit_text.await_args_list[-1].args, ("Ответ",))
        self.assertIsNone(status.edit_text.await_args_list[-1].kwargs["parse_mode"])

    def test_generated_html_is_escaped_and_balanced(self):
        html, plain = bot.format_response("<b>Состав < 1% & <i>текст</b> **Итог**")
        self.assertEqual(html, "<b>Состав &lt; 1% &amp; <i>текст</i></b> <b>Итог</b>")
        self.assertEqual(plain, "Состав < 1% & текст Итог")


class ReminderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "reminders.sqlite3")
        self.store = ReminderStore(self.path)
        self.telegram = MagicMock(send_message=AsyncMock())

    def tearDown(self):
        self.temp.cleanup()

    def test_schedule_is_23rd_at_moscow_times_independent_of_server_timezone(self):
        cases = [
            ("2026-12-23T17:29:59+00:00", 0),
            ("2026-12-23T17:30:00+00:00", 1),
            ("2026-12-23T19:30:00+00:00", 1),
            ("2026-12-23T17:39:59+00:00", 1),
            ("2026-12-23T17:40:00+00:00", 0),
            ("2026-12-22T17:30:00+00:00", 0),
            ("2026-12-24T17:30:00+00:00", 0),
            ("2027-02-23T17:30:00+00:00", 1),
        ]
        for iso, expected in cases:
            with self.subTest(iso=iso):
                self.assertEqual(len(due_reminders(datetime.fromisoformat(iso))), expected)

    async def test_two_monthly_messages_and_no_duplicates_after_restart(self):
        self.store.subscribe(123)
        self.store.subscribe(123)
        for hour in [20, 22]:
            now = datetime(2026, 12, 23, hour, 30, tzinfo=MOSCOW)
            await send_due_reminders(self.telegram, self.store, now)
            await send_due_reminders(self.telegram, ReminderStore(self.path), now)
        self.assertEqual(self.telegram.send_message.await_count, 2)
        for call in self.telegram.send_message.await_args_list:
            self.assertEqual(call.args[0], 123)
            self.assertIn("1 800 ₽", call.args[1])
        await send_due_reminders(self.telegram, self.store, datetime(2027, 1, 23, 20, 30, tzinfo=MOSCOW))
        self.assertEqual(self.telegram.send_message.await_count, 3)

    async def test_failed_delivery_is_retried(self):
        self.store.subscribe(123)
        self.telegram.send_message.side_effect = [TimeoutError(), None]
        now = datetime(2026, 12, 23, 20, 30, tzinfo=MOSCOW)
        await send_due_reminders(self.telegram, self.store, now)
        self.assertFalse(self.store.was_sent(123, due_reminders(now)[0][0]))
        await send_due_reminders(self.telegram, self.store, now)
        self.assertTrue(self.store.was_sent(123, due_reminders(now)[0][0]))

    async def test_blocked_bot_unsubscribes_without_stopping_others(self):
        self.store.subscribe(123)
        self.store.subscribe(456)
        error = TelegramForbiddenError(method=SendMessage(chat_id=123, text="test"), message="Forbidden")
        self.telegram.send_message.side_effect = [error, None]
        await send_due_reminders(self.telegram, self.store, datetime(2026, 12, 23, 20, 30, tzinfo=MOSCOW))
        self.assertEqual(self.store.subscribers(), [456])
        self.assertEqual(self.telegram.send_message.await_count, 2)

    async def test_private_command_enables_and_disables_persistent_subscription(self):
        message = MagicMock(answer=AsyncMock())
        message.chat.type = "private"
        message.chat.id = 123
        with patch.object(bot, "get_reminder_store", return_value=self.store):
            await bot.cmd_remind_internet(message)
            self.assertEqual(ReminderStore(self.path).subscribers(), [123])
            await bot.cmd_stop_reminders(message)
        await send_due_reminders(self.telegram, self.store, datetime(2026, 12, 23, 20, 30, tzinfo=MOSCOW))
        self.telegram.send_message.assert_not_awaited()

    async def test_groups_do_not_subscribe(self):
        message = MagicMock(answer=AsyncMock())
        message.chat.type = "group"
        with patch.object(bot, "get_reminder_store", return_value=self.store):
            await bot.cmd_remind_internet(message)
        self.assertEqual(self.store.subscribers(), [])


if __name__ == "__main__":
    unittest.main()
