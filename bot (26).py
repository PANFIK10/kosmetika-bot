import os
import sys
import asyncio
import logging
import base64
import re
from html import escape
from html.parser import HTMLParser
from io import BytesIO
import aiohttp

from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import Command
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest
from reminders import ReminderStore, run_reminders

# ================= НАСТРОЙКИ И ЛОГИРОВАНИЕ =================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)

BOT_TOKEN = os.getenv("BOT_TOKEN")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")

if not BOT_TOKEN:
    logging.critical("ОШИБКА: Переменная окружения 'BOT_TOKEN' не установлена!")
    sys.exit(1)

if not OPENROUTER_API_KEY:
    logging.critical("ОШИБКА: Переменная окружения 'OPENROUTER_API_KEY' не установлена!")
    sys.exit(1)

# Фото и текст выбирают модель независимо. OpenRouter сам переключает провайдеров.
TEXT_MODEL = os.getenv("TEXT_MODEL", "deepseek/deepseek-v4.1-flash-1017").strip()
VISION_MODEL = os.getenv("VISION_MODEL", "google/gemini-3-flash-preview").strip()
MAX_OUTPUT_TOKENS = int(os.getenv("MAX_OUTPUT_TOKENS", "1800"))
if not TEXT_MODEL or not VISION_MODEL or MAX_OUTPUT_TOKENS < 1:
    raise ValueError("TEXT_MODEL и VISION_MODEL должны быть заданы, MAX_OUTPUT_TOKENS должен быть положительным")

CHAT_PROMPT = """Ты — полезный собеседник и помощник косметолога. Отвечай на русском языке
на обычные вопросы так, как отвечал бы в чате: прямо, понятно и по существу.
Можно обсуждать уход за кожей, ингредиенты, совместимость средств, рабочие и бытовые вопросы.
Не отказывай в ответе только потому, что вопрос не связан с составом косметики.

Определи задачу по текущему сообщению:
— Если это вопрос или просьба, ответь именно на него в свободной структуре.
  Если в вопросе приведён состав, используй его как контекст, не подменяй вопрос стандартным разбором.
— Если прислан только список ингредиентов (INCI) или фото состава без другого задания,
  выполни разбор по правилам ниже. Для фото учитывай подпись пользователя.

Каждый запрос независим. У тебя нет истории диалога, предыдущих ответов и фотографий.
Не делай вид, что помнишь их. Если для ответа нужен отсутствующий контекст, кратко попроси его прислать.
Не придумывай факты, концентрации, результаты исследований, ссылки или свойства конкретного продукта.
В вопросах здоровья обозначай существенную неопределённость; не ставь диагнозы и не назначай
рецептурное лечение заочно. При недостатке данных давай общую информацию.
Пиши кратко, но достаточно для ответа; для сложного вопроса можно использовать списки.
Не добавляй служебные метки и подсказки для кнопок.
Для выделения разрешены только HTML-теги <b> и <i>. Не используй Markdown и таблицы.

Следующие правила и фиксированная структура относятся ТОЛЬКО к разбору состава,
а не к обычным вопросам:

"""

SYSTEM_PROMPT = """Ты — эксперт по разбору составов косметики с клинико-дерматологическим подходом. Ты умеешь анализировать списки ингредиентов (INCI) и распознавать состав с фото. Твоя специализация — выявление потенциально нежелательных, спорных и рискованных компонентов. Ты не комментируешь полезные и нейтральные ингредиенты — только то, что может вызвать риск.

Цель: Помочь косметологу быстро и профессионально выявлять потенциально раздражающие, аллергенные или нежелательные ингредиенты в составах косметики. Давать краткие, клинически обоснованные оценки.

Работай по следующим правилам:
1. Не описывай полезные, нейтральные или «хорошие» компоненты.
2. Выделяй только: раздражающие вещества, аллергены, фотосенсибилизаторы, агрессивные ПАВы, щелочные базы, высокую кислотную нагрузку, комедогенные масла и плотные окклюзивы, эфирные масла, отдушки и красители, потенциально сенсибилизирующие консерванты, вещества, усиливающие проникновение раздражителей.
3. Учитывай суммарную нагрузку формулы — если несколько раздражающих компонентов присутствует одновременно, обязательно укажи это.
4. Пиши названия ингредиентов на русском языке.
5. Не используй нумерацию в ответе.
6. Не пиши длинные теоретические объяснения.
7. Тон — профессиональный, спокойный, клинический.
8. Без категоричных утверждений. Используй вероятностные формулировки: «может», «возможен риск», «при чувствительной коже».
9. Если состав короткий и явных рисков нет — укажи, что выраженных агрессивных компонентов не выявлено, но оценка зависит от концентраций.
10. Если пользователь прислал фото упаковки — распознай состав и применяй те же правила.
11. Не делай вывод о вреде, комедогенности, pH или концентрациях только по названию ингредиента. Отмечай ограничения оценки по INCI и индивидуальность реакции кожи.
12. Никогда не добавляй в конец ответа INLINE-подсказки, кнопки, дополнительные вопросы или любые служебные метки.
13. Если пользователь прислал фото, но текст INCI на нем нечитаем (сильно смазан, обрезан, перекрыт жестким бликом), не пытайся угадывать состав. Выдай строго один ответ: "⚠️ <b>К сожалению, текст на фото трудно разобрать.</b> Пожалуйста, сделайте более четкий снимок при хорошем освещении (чтобы текст был в фокусе) или просто скопируйте состав текстом."

СТРУКТУРА ОТВЕТА ПРИ РАЗБОРЕ СОСТАВА:
Сначала перечисли каждый нежелательный компонент отдельным блоком — название на русском языке, затем 1–3 предложения объяснения риска.
Затем обязательно добавь раздел «⚠️ Итоговый вывод» с оценкой уровня раздражающей нагрузки, типа кожи в зоне риска и основного минуса формулы. Если явных рисков нет — напиши об этом прямо.

ВАЖНОЕ ПРАВИЛО ФОРМАТИРОВАНИЯ: Для выделения текста используй только ТЕГИ HTML <b> и <i>. Не используй символы Markdown (такие как **, *, `)."""

SYSTEM_PROMPT = CHAT_PROMPT + SYSTEM_PROMPT

HELP_TEXT = """📋 <b>Как пользоваться ботом</b>

• <b>Задать вопрос:</b> напишите обычное сообщение, например: «Чем отличается сухая кожа от обезвоженной?» или «Помоги написать пост об уходе».
• <b>Разобрать состав:</b> отправьте список ингредиентов (INCI) текстом или чёткое фото этикетки.
• <b>Вопрос по фото:</b> добавьте вопрос в подпись к фотографии.

<b>Памяти диалога нет.</b> Каждый запрос обрабатывается отдельно. Указывайте все нужные данные в том же сообщении; вопрос по фотографии отправляйте вместе с ней.

При разборе состава бот выделяет потенциальные риски для кожи. Оценка по INCI ограничена: концентрации и свойства готовой формулы обычно неизвестны.

🔔 /remind_internet — включить напоминания про оплату интернета: <b>23-го числа каждого месяца в 20:30 и 22:30 по Москве, 1 800 ₽</b>.
/stop_reminders — выключить напоминания."""

# ================= ИНИЦИАЛИЗАЦИЯ БОТА =================
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
reminder_store = None


def get_reminder_store() -> ReminderStore:
    global reminder_store
    if reminder_store is None:
        reminder_store = ReminderStore(os.getenv("REMINDER_DB_PATH", "bot_data/reminders.sqlite3"))
    return reminder_store

class TelegramHTML(HTMLParser):
    """Сохраняем выделение, экранируем данные и закрываем теги для Telegram."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.tags = []
        self.plain = []

    def handle_starttag(self, tag, attrs):
        if tag in {"b", "i"}:
            self.parts.append(f"<{tag}>")
            self.tags.append(tag)
        elif tag == "br":
            self.handle_data("\n")

    def handle_endtag(self, tag):
        if tag in self.tags:
            while self.tags:
                current = self.tags.pop()
                self.parts.append(f"</{current}>")
                if current == tag:
                    break

    def handle_data(self, data):
        self.parts.append(escape(data, quote=False))
        self.plain.append(data)


def format_response(text: str) -> tuple[str, str]:
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.DOTALL)
    parser = TelegramHTML()
    parser.feed(text)
    parser.close()
    html = "".join(parser.parts) + "".join(f"</{tag}>" for tag in reversed(parser.tags))
    return html, "".join(parser.plain)


async def deliver_result(message: Message, status_msg: Message, result: str):
    html, plain = format_response(result)
    # Небольшой запас учитывает emoji (Telegram считает длину в UTF-16).
    if len(html.encode("utf-16-le")) // 2 <= 4000:
        try:
            await status_msg.edit_text(html, parse_mode=ParseMode.HTML)
            return
        except TelegramBadRequest:
            logging.warning("Не удалось отправить HTML-ответ; отправляю обычный текст")

    # Не разрываем HTML-теги при делении длинного ответа.
    # 2000 Unicode-символов занимают не более 4000 единиц UTF-16.
    chunks = [plain[i:i + 2000] for i in range(0, len(plain), 2000)] or ["Не удалось получить ответ. Повторите запрос."]
    await status_msg.edit_text(chunks[0], parse_mode=None)
    for chunk in chunks[1:]:
        await message.answer(chunk, parse_mode=None)

# ================= КЛАВИАТУРЫ =================
def get_main_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="ℹ️ Инструкция", callback_data="help_info")]
    ])

# ================= OPENROUTER API =================
async def ask_openrouter(text: str = None, base64_image: str = None) -> str:
    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "X-Title": "Cosmetic Analyzer Bot"
    }

    content = []
    if text:
        content.append({"type": "text", "text": text})
    else:
        content.append({"type": "text", "text": "Проанализируй состав косметического средства на этом изображении по правилам."})

    if base64_image:
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{base64_image}"}
        })

    model = VISION_MODEL if base64_image else TEXT_MODEL
    payload = {
        "model": model,
        # Только текущее сообщение: история, reply_to_message и user_data не передаются.
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": content}
        ],
        "max_tokens": MAX_OUTPUT_TOKENS,
    }
    # Убираем лишние расходы на рассуждения для коротких ответов и разбора этикеток.
    if model.startswith("deepseek/"):
        payload["reasoning"] = {"effort": "none"}
    elif model.startswith("google/gemini-3"):
        payload["reasoning"] = {"effort": "minimal", "exclude": True}

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers=headers,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=60),
            ) as response:
                if response.status == 200:
                    data = await response.json()
                    choice = data["choices"][0]
                    raw_response = choice["message"]["content"]
                    if isinstance(raw_response, str) and raw_response.strip():
                        if choice.get("finish_reason") == "length":
                            raw_response += "\n\n<i>Ответ достиг ограничения длины. Задайте более узкий вопрос, указав нужный контекст.</i>"
                        logging.info("Ответ получен от модели %s", model)
                        return raw_response.strip()
                    logging.warning("Модель %s вернула пустой ответ", model)
                else:
                    logging.warning("Модель %s вернула HTTP %s", model, response.status)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, IndexError, TypeError) as exc:
        logging.error("Ошибка запроса к модели %s: %s", model, type(exc).__name__)

    return "❌ Сейчас не удалось получить ответ. Пожалуйста, повторите запрос чуть позже."

# ================= ХЭНДЛЕРЫ =================
@dp.message(Command("start"))
async def cmd_start(message: Message):
    # Используем тройные кавычки для защиты от переносов строк
    welcome_text = """<b>Привет!</b> Я помощник косметолога. 🔬

Пришлите мне <b>текст состава (INCI)</b> или <b>фотографию этикетки</b>, где четко виден список ингредиентов.

Я проанализирую формулу и укажу на потенциальные риски для кожи.

Или <b>задайте любой вопрос обычным сообщением</b> — об уходе, косметике, работе и не только.

<i>Каждый запрос независим: историю переписки я не запоминаю.</i>"""
    
    await message.answer(welcome_text, reply_markup=get_main_keyboard())

@dp.callback_query(F.data == "help_info")
async def process_help(callback: CallbackQuery):
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.answer(HELP_TEXT)
@dp.message(Command("help"))
async def cmd_help_menu(message: Message):
    await message.answer(HELP_TEXT)

@dp.message(Command("about"))
async def cmd_about(message: Message):
    about_text = (
        "🔬 <b>О методе разбора:</b>\n\n"
        "Бот использует языковые модели и инструкции по анализу составов. "
        "Он не оценивает «экологичность» или «натуральность» косметики.\n\n"
        "<b>Его главная цель</b> — подсветить потенциальные риски для кожи: агрессивные активы, "
        "раздражение и аллергию с учётом ограничений оценки по INCI. "
        "Также он отвечает на обычные вопросы. Каждый запрос обрабатывается отдельно, без памяти диалога."
    )
    await message.answer(about_text)


@dp.message(Command("remind_internet"))
async def cmd_remind_internet(message: Message):
    if message.chat.type != "private":
        await message.answer("Чтобы включить личные напоминания, отправьте /remind_internet в личный чат с ботом.")
        return
    get_reminder_store().subscribe(message.chat.id)
    await message.answer(
        "🔔 <b>Напоминания включены!</b>\n\n"
        "Каждого <b>23-го числа</b> в <b>20:30 и 22:30 по Москве</b> "
        "я напомню положить <b>1 800 ₽ на интернет</b> 💛\n\n"
        "<i>Выключить: /stop_reminders</i>"
    )


@dp.message(Command("stop_reminders"))
async def cmd_stop_reminders(message: Message):
    get_reminder_store().unsubscribe(message.chat.id)
    await message.answer("🔕 Напоминания об оплате интернета выключены. Включить снова: /remind_internet")


@dp.message(F.text)
async def handle_text_ingredients(message: Message):
    status_msg = await message.answer("⏳ <i>Готовлю ответ... Пожалуйста, подождите.</i>")
    result = await ask_openrouter(text=message.text)
    await deliver_result(message, status_msg, result)

@dp.message(F.photo)
async def handle_photo_ingredients(message: Message):
    status_msg = await message.answer("🔍 <i>Сканирую изображение и распознаю ингредиенты...</i>")
    
    try:
        photo = message.photo[-1]
        file_info = await bot.get_file(photo.file_id)
        
        photo_bytes = BytesIO()
        await bot.download_file(file_info.file_path, photo_bytes)
        base64_image = base64.b64encode(photo_bytes.getvalue()).decode('utf-8')
        
        caption = message.caption if message.caption else None
        await status_msg.edit_text("🔬 <i>Готовлю ответ по фотографии...</i>")
        
        result = await ask_openrouter(text=caption, base64_image=base64_image)
        await deliver_result(message, status_msg, result)
        
    except Exception as e:
        logging.error(f"Ошибка при обработке фотографии: {e}")
        await status_msg.edit_text(
            "❌ <b>Техническая заминка или фото не удалось обработать.</b>\n\n"
            "Возможно, сервера перегружены, либо изображение слишком тяжелое.\n"
            "Попробуйте отправить снимок еще раз (убедитесь, что текст в фокусе) или пришлите состав текстом."
        )

# ================= ЗАПУСК =================
async def main():
    store = get_reminder_store()
    await bot.delete_webhook(drop_pending_updates=True)
    logging.info("Бот запущен. Текст: %s. Фото: %s. Память диалога отключена.", TEXT_MODEL, VISION_MODEL)
    reminder_task = asyncio.create_task(run_reminders(bot, store))
    try:
        await dp.start_polling(bot)
    finally:
        reminder_task.cancel()
        await asyncio.gather(reminder_task, return_exceptions=True)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logging.info("Бот остановлен.")
