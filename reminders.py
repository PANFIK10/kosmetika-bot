"""Ежемесячные напоминания. Храним подписки и отметки отправки, без диалогов."""

import asyncio
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramForbiddenError


MOSCOW = timezone(timedelta(hours=3), name="Europe/Moscow")
REMINDERS = {
    "20:30": (
        "🔔 <b>Пора оплатить интернет 💛</b>\n\n"
        "Сегодня <b>23-е число</b> — день оплаты.\n"
        "🌐 Нужно положить <b>1 800 ₽ на интернет</b>.\n\n"
        "Пара минут сейчас — и можно спокойно вычеркнуть это дело ✨\n\n"
        "<i>В 22:30 напомню ещё раз.</i>"
    ),
    "22:30": (
        "🌙 <b>Ещё одно напоминание про интернет</b>\n\n"
        "Если ещё не успела, нужно положить <b>1 800 ₽</b> 🌐\n"
        "Удобно закрыть это маленькое дело перед сном.\n\n"
        "<i>Если уже оплатила — всё готово, отдыхай спокойно 💛</i>"
    ),
}


class ReminderStore:
    def __init__(self, path: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS subscribers (chat_id INTEGER PRIMARY KEY)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS deliveries ("
                "chat_id INTEGER, scheduled_at TEXT, PRIMARY KEY (chat_id, scheduled_at))"
            )

    def subscribe(self, chat_id: int):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR IGNORE INTO subscribers VALUES (?)", (chat_id,))

    def unsubscribe(self, chat_id: int):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM subscribers WHERE chat_id = ?", (chat_id,))

    def subscribers(self) -> list[int]:
        with closing(sqlite3.connect(self.path)) as db:
            return [row[0] for row in db.execute("SELECT chat_id FROM subscribers")]

    def was_sent(self, chat_id: int, scheduled_at: str) -> bool:
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT 1 FROM deliveries WHERE chat_id = ? AND scheduled_at = ?",
                (chat_id, scheduled_at),
            ).fetchone() is not None

    def mark_sent(self, chat_id: int, scheduled_at: str):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR IGNORE INTO deliveries VALUES (?, ?)", (chat_id, scheduled_at))


def due_reminders(now: datetime) -> list[tuple[str, str]]:
    if now.tzinfo is None:
        raise ValueError("Для расписания требуется дата с часовым поясом")
    local_now = now.astimezone(MOSCOW)
    if local_now.day != 23:
        return []
    due = []
    for slot, text in REMINDERS.items():
        hour, minute = map(int, slot.split(":"))
        scheduled = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        # Короткое окно позволяет повторить неудачную отправку или пережить перезапуск.
        if scheduled <= local_now < scheduled + timedelta(minutes=10):
            due.append((scheduled.isoformat(), text))
    return due


async def send_due_reminders(bot: Bot, store: ReminderStore, now: datetime):
    for scheduled_at, text in due_reminders(now):
        for chat_id in store.subscribers():
            if store.was_sent(chat_id, scheduled_at):
                continue
            try:
                await bot.send_message(chat_id, text, parse_mode=ParseMode.HTML)
            except TelegramForbiddenError:
                store.unsubscribe(chat_id)
                logging.info("Подписка отключена: бот заблокирован пользователем")
            except Exception as exc:
                # Сбой одного чата не должен мешать остальным подписчикам.
                logging.warning("Не удалось отправить напоминание: %s", type(exc).__name__)
            else:
                store.mark_sent(chat_id, scheduled_at)
                logging.info("Напоминание за %s отправлено", scheduled_at)


async def run_reminders(bot: Bot, store: ReminderStore):
    while True:
        try:
            await send_due_reminders(bot, store, datetime.now(MOSCOW))
        except Exception as exc:
            logging.error("Ошибка планировщика: %s", type(exc).__name__)
        await asyncio.sleep(20)
