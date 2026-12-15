import asyncio
import os
import sqlite3
from datetime import datetime, timezone

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
    ReplyKeyboardRemove, InlineKeyboardMarkup, InlineKeyboardButton
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS_RAW = os.getenv("ADMIN_IDS", "").strip()
DB_PATH = os.getenv("DB_PATH", "applications.db")

if not BOT_TOKEN:
    raise RuntimeError("Не задана переменная BOT_TOKEN")
ADMIN_IDS = {
    int(value.strip())
    for value in ADMIN_IDS_RAW.split(",")
    if value.strip().isdigit()
}
if not ADMIN_IDS:
    raise RuntimeError("Не заданы ADMIN_IDS. Укажите Telegram ID администраторов через запятую.")

bot = Bot(BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())


class Application(StatesGroup):
    ranks = State()
    team_id = State()
    team_name = State()
    captain = State()
    screenshots = State()


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                ranks TEXT NOT NULL,
                team_id TEXT NOT NULL,
                team_name TEXT NOT NULL,
                captain TEXT NOT NULL,
                photos TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                decided_by INTEGER,
                decision_at TEXT
            )
        """)


def done_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Готово, отправить заявку")]],
        resize_keyboard=True,
        one_time_keyboard=False
    )


def admin_keyboard(app_id: int):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Принять", callback_data=f"decision:accept:{app_id}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"decision:reject:{app_id}")
    ]])


def user_label(message: Message):
    user = message.from_user
    if not user:
        return "Неизвестно"
    return f"@{user.username}" if user.username else user.full_name


@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    keyboard = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📝 Подать заявку")],
                  [KeyboardButton(text="📋 Мои заявки")]],
        resize_keyboard=True
    )
    await message.answer(
        "Привет! Это бот подачи заявок команд Standoff 2.\n\n"
        "Нажми «Подать заявку», чтобы заполнить анкету.",
        reply_markup=keyboard
    )


@dp.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Заполнение отменено.", reply_markup=ReplyKeyboardRemove())


@dp.message(F.text == "📝 Подать заявку")
async def new_application(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(Application.ranks)
    await message.answer(
        "Заявка на участие команды\n\n"
        "1/5. Напиши ранги всех игроков команды.",
        reply_markup=ReplyKeyboardRemove()
    )


@dp.message(F.text == "📋 Мои заявки")
async def my_applications(message: Message):
    with db() as conn:
        rows = conn.execute(
            "SELECT id, team_name, status, created_at FROM applications "
            "WHERE user_id=? ORDER BY id DESC LIMIT 10",
            (message.from_user.id,)
        ).fetchall()

    if not rows:
        await message.answer("У тебя пока нет отправленных заявок.")
        return

    status_names = {
        "pending": "⏳ На рассмотрении",
        "accepted": "✅ Принята",
        "rejected": "❌ Отклонена"
    }
    lines = ["Твои последние заявки:"]
    for row in rows:
        lines.append(
            f"№{row['id']} · {row['team_name']}\n"
            f"{status_names.get(row['status'], row['status'])}"
        )
    await message.answer("\n\n".join(lines))


@dp.message(Application.ranks)
async def get_ranks(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("Напиши ранги текстом.")
        return
    await state.update_data(ranks=message.text.strip())
    await state.set_state(Application.team_id)
    await message.answer("2/5. Напиши ID своей команды.")


@dp.message(Application.team_id)
async def get_team_id(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("Отправь ID команды текстом.")
        return
    await state.update_data(team_id=message.text.strip())
    await state.set_state(Application.team_name)
    await message.answer("3/5. Напиши название команды.")


@dp.message(Application.team_name)
async def get_team_name(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("Отправь название команды текстом.")
        return
    await state.update_data(team_name=message.text.strip())
    await state.set_state(Application.captain)
    await message.answer("4/5. Напиши игровой ник капитана команды.")


@dp.message(Application.captain)
async def get_captain(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("Отправь ник капитана текстом.")
        return
    await state.update_data(captain=message.text.strip(), photos=[])
    await state.set_state(Application.screenshots)
    await message.answer(
        "5/5. Отправь скриншоты подписок тиммейтов.\n\n"
        "Можно отправить несколько фотографий по одной. "
        "Когда закончишь, нажми «Готово, отправить заявку».\n"
        "Минимум одна фотография обязательна.",
        reply_markup=done_keyboard()
    )


@dp.message(Application.screenshots, F.photo)
async def get_screenshot(message: Message, state: FSMContext):
    data = await state.get_data()
    photos = data.get("photos", [])
    if len(photos) >= 10:
        await message.answer("Можно прикрепить не более 10 скриншотов.")
        return
    photos.append(message.photo[-1].file_id)
    await state.update_data(photos=photos)
    await message.answer(f"Скриншот добавлен: {len(photos)}.")


@dp.message(Application.screenshots, F.text == "Готово, отправить заявку")
async def submit_application(message: Message, state: FSMContext):
    data = await state.get_data()
    photos = data.get("photos", [])
    if not photos:
        await message.answer("Сначала отправь хотя бы один скриншот.")
        return

    user = message.from_user
    created = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with db() as conn:
        cursor = conn.execute(
            """INSERT INTO applications
            (user_id, username, ranks, team_id, team_name, captain, photos, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
            (
                user.id,
                user.username or "",
                data["ranks"],
                data["team_id"],
                data["team_name"],
                data["captain"],
                "|".join(photos),
                created
            )
        )
        app_id = cursor.lastrowid

    await state.clear()
    await message.answer(
        f"✅ Заявка №{app_id} отправлена!\n"
        "Статус: ⏳ На рассмотрении.\n"
        "Я сообщу тебе, когда администратор примет решение.",
        reply_markup=ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="📝 Подать заявку")],
                      [KeyboardButton(text="📋 Мои заявки")]],
            resize_keyboard=True
        )
    )

    caption = (
        f"🆕 ЗАЯВКА №{app_id}\n\n"
        f"Команда: {data['team_name']}\n"
        f"Ранги: {data['ranks']}\n"
        f"ID команды: {data['team_id']}\n"
        f"Капитан: {data['captain']}\n"
        f"Пользователь: {user_label(message)}\n"
        f"Telegram ID: {user.id}\n"
        f"Скриншотов: {len(photos)}\n\n"
        "Статус: ⏳ На рассмотрении"
    )

    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, caption, reply_markup=admin_keyboard(app_id))
            for index, file_id in enumerate(photos, start=1):
                await bot.send_photo(
                    admin_id, file_id,
                    caption=f"Заявка №{app_id} · Скриншот {index}/{len(photos)}"
                )
        except Exception as error:
            print(f"Не удалось отправить заявку администратору {admin_id}: {error}")


@dp.callback_query(F.data.startswith("decision:"))
async def process_decision(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("У тебя нет прав администратора.", show_alert=True)
        return

    try:
        _, action, app_id_text = callback.data.split(":")
        app_id = int(app_id_text)
    except (ValueError, AttributeError):
        await callback.answer("Некорректная команда.")
        return

    new_status = "accepted" if action == "accept" else "rejected"
    if action not in ("accept", "reject"):
        await callback.answer("Неизвестное действие.")
        return

    with db() as conn:
        row = conn.execute(
            "SELECT user_id, team_name, status FROM applications WHERE id=?",
            (app_id,)
        ).fetchone()
        if not row:
            await callback.answer("Заявка не найдена.", show_alert=True)
            return
        if row["status"] != "pending":
            await callback.answer("Эту заявку уже обработал администратор.", show_alert=True)
            return
        conn.execute(
            "UPDATE applications SET status=?, decided_by=?, decision_at=? "
            "WHERE id=? AND status='pending'",
            (new_status, callback.from_user.id,
             datetime.now(timezone.utc).isoformat(timespec="seconds"), app_id)
        )

    if new_status == "accepted":
        result_text = f"✅ Заявка №{app_id} команды «{row['team_name']}» принята."
        user_text = f"🎉 Твоя заявка №{app_id} команды «{row['team_name']}» принята!"
    else:
        result_text = f"❌ Заявка №{app_id} команды «{row['team_name']}» отклонена."
        user_text = (
            f"❌ Твоя заявка №{app_id} команды «{row['team_name']}» отклонена.\n"
            "Если нужна дополнительная информация, обратись к организаторам."
        )

    await callback.message.edit_text(result_text)
    await callback.answer("Решение сохранено.")
    try:
        await bot.send_message(row["user_id"], user_text)
    except Exception as error:
        print(f"Не удалось уведомить пользователя {row['user_id']}: {error}")


async def main():
    init_db()
    print("Bot started.")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
