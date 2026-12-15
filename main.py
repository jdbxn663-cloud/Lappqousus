
import asyncio
import os
import sqlite3
import csv
import io
import secrets
import time
import hmac

from datetime import datetime, timezone

from aiohttp import web

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
    ReplyKeyboardRemove, InlineKeyboardMarkup, InlineKeyboardButton,
    BufferedInputFile
)


# =========================
# CONFIG
# =========================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS_RAW = os.getenv("ADMIN_IDS", "").strip()
DB_PATH = os.getenv("DB_PATH", "applications.db")

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
SITE_ORIGIN = os.getenv("SITE_ORIGIN", "").rstrip("/")

PORT = int(os.getenv("PORT", "8080"))

TOKEN_LIFETIME = 12 * 60 * 60
admin_tokens = {}

if not BOT_TOKEN:
    raise RuntimeError("Не задана переменная BOT_TOKEN")

ADMIN_IDS = {
    int(value.strip())
    for value in ADMIN_IDS_RAW.split(",")
    if value.strip().isdigit()
}

if not ADMIN_IDS:
    raise RuntimeError("Не заданы ADMIN_IDS.")


bot = Bot(BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())


# =========================
# FSM
# =========================

class Application(StatesGroup):
    ranks = State()
    team_id = State()
    team_name = State()
    captain = State()
    screenshots = State()


# =========================
# DATABASE
# =========================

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

        conn.execute("""
            CREATE TABLE IF NOT EXISTS players (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nickname TEXT NOT NULL,
                elo INTEGER NOT NULL DEFAULT 1000,
                wins INTEGER NOT NULL DEFAULT 0,
                losses INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)


def format_date(value):
    try:
        date = datetime.fromisoformat(value)
        return date.strftime("%d.%m.%Y %H:%M UTC")
    except (ValueError, TypeError):
        return value or "Не указана"


# =========================
# KEYBOARDS
# =========================

def user_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📝 Подать заявку")],
            [KeyboardButton(text="📋 Мои заявки")]
        ],
        resize_keyboard=True
    )


def done_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Готово, отправить заявку")]],
        resize_keyboard=True
    )


def admin_keyboard(app_id: int):
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="✅ Принять",
                callback_data=f"decision:accept:{app_id}"
            ),
            InlineKeyboardButton(
                text="❌ Отклонить",
                callback_data=f"decision:reject:{app_id}"
            )
        ],
        [
            InlineKeyboardButton(
                text="🗑 Удалить заявку",
                callback_data=f"delete:{app_id}"
            )
        ]
    ])


def delete_confirm_keyboard(app_id: int):
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="✅ Да, удалить",
                callback_data=f"delete_confirm:{app_id}"
            ),
            InlineKeyboardButton(
                text="↩ Отмена",
                callback_data=f"delete_cancel:{app_id}"
            )
        ]
    ])


def user_label(message: Message):
    user = message.from_user

    if not user:
        return "Неизвестно"

    return f"@{user.username}" if user.username else user.full_name


# =========================
# BOT: START
# =========================

@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()

    await message.answer(
        "Привет! Это бот подачи заявок команд Standoff 2.\n\n"
        "Нажми «Подать заявку», чтобы заполнить анкету.",
        reply_markup=user_keyboard()
    )


@dp.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext):
    await state.clear()

    await message.answer(
        "Заполнение отменено.",
        reply_markup=ReplyKeyboardRemove()
    )


# =========================
# BOT: APPLICATIONS
# =========================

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
            f"📅 {format_date(row['created_at'])}\n"
            f"{status_names.get(row['status'], row['status'])}"
        )

    await message.answer("\n\n".join(lines))


@dp.message(Command("export_teams"))
async def export_teams(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("У тебя нет прав администратора.")
        return

    with db() as conn:
        rows = conn.execute(
            "SELECT id, team_name, created_at, status "
            "FROM applications ORDER BY id DESC"
        ).fetchall()

    if not rows:
        await message.answer("Заявок пока нет.")
        return

    output = io.StringIO(newline="")
    writer = csv.writer(output, delimiter=";")

    writer.writerow([
        "Номер заявки",
        "Название команды",
        "Дата подачи",
        "Статус"
    ])

    status_names = {
        "pending": "На рассмотрении",
        "accepted": "Принята",
        "rejected": "Отклонена"
    }

    for row in rows:
        writer.writerow([
            row["id"],
            row["team_name"],
            format_date(row["created_at"]),
            status_names.get(row["status"], row["status"])
        ])

    file = BufferedInputFile(
        output.getvalue().encode("utf-8-sig"),
        filename="teams_export.csv"
    )

    await message.answer_document(
        file,
        caption=f"📊 Экспорт заявок. Всего: {len(rows)}"
    )


# =========================
# BOT: FORM
# =========================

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


@dp.message(
    Application.screenshots,
    F.text == "Готово, отправить заявку"
)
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
            (user_id, username, ranks, team_id, team_name, captain,
             photos, status, created_at)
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
        "Статус: ⏳ На рассмотрении.",
        reply_markup=user_keyboard()
    )

    caption = (
        f"🆕 ЗАЯВКА №{app_id}\n\n"
        f"Команда: {data['team_name']}\n"
        f"Ранги: {data['ranks']}\n"
        f"ID команды: {data['team_id']}\n"
        f"Капитан: {data['captain']}\n"
        f"Пользователь: {user_label(message)}\n"
        f"Telegram ID: {user.id}\n"
        f"📅 Дата: {format_date(created)}\n"
        f"Скриншотов: {len(photos)}\n\n"
        "Статус: ⏳ На рассмотрении"
    )

    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                caption,
                reply_markup=admin_keyboard(app_id)
            )

            for index, file_id in enumerate(photos, start=1):
                await bot.send_photo(
                    admin_id,
                    file_id,
                    caption=f"Заявка №{app_id} · Скриншот {index}/{len(photos)}"
                )

        except Exception as error:
            print(
                f"Не удалось отправить заявку администратору "
                f"{admin_id}: {error}"
            )


# =========================
# BOT: DECISIONS
# =========================

@dp.callback_query(F.data.startswith("decision:"))
async def process_decision(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Нет прав администратора.", show_alert=True)
        return

    try:
        _, action, app_id_text = callback.data.split(":")
        app_id = int(app_id_text)
    except (ValueError, AttributeError):
        await callback.answer("Некорректная команда.")
        return

    if action not in ("accept", "reject"):
        await callback.answer("Неизвестное действие.")
        return

    new_status = "accepted" if action == "accept" else "rejected"

    with db() as conn:
        row = conn.execute(
            "SELECT user_id, team_name, status FROM applications WHERE id=?",
            (app_id,)
        ).fetchone()

        if not row:
            await callback.answer("Заявка не найдена.", show_alert=True)
            return

        if row["status"] != "pending":
            await callback.answer(
                "Эту заявку уже обработали.",
                show_alert=True
            )
            return

        conn.execute(
            "UPDATE applications SET status=?, decided_by=?, decision_at=? "
            "WHERE id=? AND status='pending'",
            (
                new_status,
                callback.from_user.id,
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                app_id
            )
        )

    if new_status == "accepted":
        result_text = (
            f"✅ Заявка №{app_id} команды "
            f"«{row['team_name']}» принята."
        )

        user_text = (
            f"🎉 Твоя заявка №{app_id} команды "
            f"«{row['team_name']}» принята!"
        )
    else:
        result_text = (
            f"❌ Заявка №{app_id} команды "
            f"«{row['team_name']}» отклонена."
        )

        user_text = (
            f"❌ Твоя заявка №{app_id} команды "
            f"«{row['team_name']}» отклонена.\n"
            "Если нужна дополнительная информация, обратись к организаторам."
        )

    await callback.message.edit_text(result_text)
    await callback.answer("Решение сохранено.")

    try:
        await bot.send_message(row["user_id"], user_text)
    except Exception as error:
        print(f"Не удалось уведомить пользователя: {error}")


# =========================
# BOT: DELETE APPLICATION
# =========================

@dp.callback_query(F.data.startswith("delete:"))
async def ask_delete(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Нет прав администратора.", show_alert=True)
        return

    try:
        app_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        await callback.answer("Некорректная заявка.")
        return

    with db() as conn:
        row = conn.execute(
            "SELECT id FROM applications WHERE id=?",
            (app_id,)
        ).fetchone()

    if not row:
        await callback.answer("Заявка уже отсутствует.", show_alert=True)
        return

    await callback.message.edit_reply_markup(
        reply_markup=delete_confirm_keyboard(app_id)
    )

    await callback.answer("Подтверди удаление.")


@dp.callback_query(F.data.startswith("delete_cancel:"))
async def cancel_delete(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Нет прав администратора.", show_alert=True)
        return

    try:
        app_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        await callback.answer("Некорректная заявка.")
        return

    await callback.message.edit_reply_markup(
        reply_markup=admin_keyboard(app_id)
    )

    await callback.answer("Удаление отменено.")


@dp.callback_query(F.data.startswith("delete_confirm:"))
async def confirm_delete(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Нет прав администратора.", show_alert=True)
        return

    try:
        app_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        await callback.answer("Некорректная заявка.")
        return

    with db() as conn:
        cursor = conn.execute(
            "DELETE FROM applications WHERE id=?",
            (app_id,)
        )

    if cursor.rowcount == 0:
        await callback.answer("Заявка уже удалена.", show_alert=True)
        return

    await callback.message.edit_text(
        f"🗑 Заявка №{app_id} удалена администратором."
    )

    await callback.answer("Заявка удалена.")


# =========================
# API: AUTH
# =========================

def check_admin(request):
    auth = request.headers.get("Authorization", "")

    if not auth.startswith("Bearer "):
        return False

    token = auth[7:]
    expires = admin_tokens.get(token)

    if not expires:
        return False

    if expires < time.time():
        admin_tokens.pop(token, None)
        return False

    return True


async def api_login(request):
    if not ADMIN_PASSWORD:
        return web.json_response(
            {"error": "ADMIN_PASSWORD не настроен"},
            status=503
        )

    try:
        data = await request.json()
        password = str(data.get("password", ""))
    except Exception:
        return web.json_response(
            {"error": "Некорректный JSON"},
            status=400
        )

    if not hmac.compare_digest(password, ADMIN_PASSWORD):
        return web.json_response(
            {"error": "Неверный пароль"},
            status=401
        )

    token = secrets.token_urlsafe(32)
    admin_tokens[token] = time.time() + TOKEN_LIFETIME

    return web.json_response({
        "success": True,
        "token": token
    })


# =========================
# API: PLAYERS
# =========================

async def api_players(request):
    with db() as conn:
        rows = conn.execute("""
            SELECT id, nickname, elo, wins, losses, created_at
            FROM players
            ORDER BY elo DESC, wins DESC, id ASC
        """).fetchall()

    return web.json_response({
        "players": [dict(row) for row in rows]
    })


async def api_add_player(request):
    if not check_admin(request):
        return web.json_response(
            {"error": "Нет доступа"},
            status=401
        )

    try:
        data = await request.json()

        nickname = str(data.get("nickname", "")).strip()
        elo = int(data.get("elo", 1000))
        wins = int(data.get("wins", 0))
        losses = int(data.get("losses", 0))

        if not nickname or len(nickname) > 40:
            raise ValueError()

        if not 0 <= elo <= 100000:
            raise ValueError()

        if not 0 <= wins <= 1000000:
            raise ValueError()

        if not 0 <= losses <= 1000000:
            raise ValueError()

    except Exception:
        return web.json_response(
            {"error": "Проверь ник, ELO, победы и поражения"},
            status=400
        )

    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    with db() as conn:
        cursor = conn.execute("""
            INSERT INTO players
            (nickname, elo, wins, losses, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, (nickname, elo, wins, losses, created_at))

        player_id = cursor.lastrowid

    return web.json_response({
        "success": True,
        "id": player_id
    }, status=201)


async def api_edit_player(request):
    if not check_admin(request):
        return web.json_response(
            {"error": "Нет доступа"},
            status=401
        )

    try:
        player_id = int(request.match_info["player_id"])
        data = await request.json()

        allowed = {"nickname", "elo", "wins", "losses"}

        if not data or not set(data.keys()).issubset(allowed):
            raise ValueError()

        with db() as conn:
            row = conn.execute(
                "SELECT * FROM players WHERE id=?",
                (player_id,)
            ).fetchone()

            if not row:
                return web.json_response(
                    {"error": "Игрок не найден"},
                    status=404
                )

            nickname = str(
                data.get("nickname", row["nickname"])
            ).strip()

            elo = int(data.get("elo", row["elo"]))
            wins = int(data.get("wins", row["wins"]))
            losses = int(data.get("losses", row["losses"]))

            if not nickname or len(nickname) > 40:
                raise ValueError()

            if not 0 <= elo <= 100000:
                raise ValueError()

            if not 0 <= wins <= 1000000:
                raise ValueError()

            if not 0 <= losses <= 1000000:
                raise ValueError()

            conn.execute("""
                UPDATE players
                SET nickname=?, elo=?, wins=?, losses=?
                WHERE id=?
            """, (nickname, elo, wins, losses, player_id))

    except Exception:
        return web.json_response(
            {"error": "Некорректные данные"},
            status=400
        )

    return web.json_response({"success": True})


async def api_delete_player(request):
    if not check_admin(request):
        return web.json_response(
            {"error": "Нет доступа"},
            status=401
        )

    try:
        player_id = int(request.match_info["player_id"])
    except ValueError:
        return web.json_response(
            {"error": "Некорректный ID"},
            status=400
        )

    with db() as conn:
        cursor = conn.execute(
            "DELETE FROM players WHERE id=?",
            (player_id,)
        )

    if cursor.rowcount == 0:
        return web.json_response(
            {"error": "Игрок не найден"},
            status=404
        )

    return web.json_response({"success": True})


# =========================
# API: CORS
# =========================

@web.middleware
async def cors_middleware(request, handler):
    origin = request.headers.get("Origin", "")

    if request.method == "OPTIONS":
        response = web.Response(status=204)
    else:
        response = await handler(request)

    if origin and origin == SITE_ORIGIN:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Headers"] = (
            "Content-Type, Authorization"
        )
        response.headers["Access-Control-Allow-Methods"] = (
            "GET, POST, PATCH, DELETE, OPTIONS"
        )

    return response


def create_api():
    app = web.Application(middlewares=[cors_middleware])

    app.router.add_post("/api/admin/login", api_login)
    app.router.add_get("/api/players", api_players)
    app.router.add_post("/api/players", api_add_player)

    app.router.add_patch(
        "/api/players/{player_id}",
        api_edit_player
    )

    app.router.add_delete(
        "/api/players/{player_id}",
        api_delete_player
    )

    app.router.add_route(
        "OPTIONS",
        "/{tail:.*}",
        lambda request: web.Response(status=204)
    )

    return app


# =========================
# START
# =========================

async def main():
    init_db()

    api_app = create_api()
    runner = web.AppRunner(api_app)

    await runner.setup()

    site = web.TCPSite(
        runner,
        "0.0.0.0",
        PORT
    )

    await site.start()

    print(f"API started on port {PORT}")
    print("Telegram bot started.")

    try:
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
