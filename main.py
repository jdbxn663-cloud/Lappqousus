
import asyncio
import os
import sqlite3
import csv
import io
import secrets
import time
import hmac
import hashlib
import re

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

# =========================================================
# CONFIG
# =========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS_RAW = os.getenv("ADMIN_IDS", "").strip()
DB_PATH = os.getenv("DB_PATH", "applications.db")

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
SITE_ORIGIN = os.getenv("SITE_ORIGIN", "").rstrip("/")
PORT = int(os.getenv("PORT", "8080"))

TOKEN_LIFETIME = 12 * 60 * 60

admin_tokens = {}
player_tokens = {}

if not BOT_TOKEN:
    raise RuntimeError("Не задана переменная BOT_TOKEN")

ADMIN_IDS = {
    int(value.strip())
    for value in ADMIN_IDS_RAW.split(",")
    if value.strip().isdigit()
}

if not ADMIN_IDS:
    raise RuntimeError("Не заданы ADMIN_IDS")

bot = Bot(BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())


# =========================================================
# DATABASE
# =========================================================

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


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

        player_columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(players)")
        }

        if "password_hash" not in player_columns:
            conn.execute(
                "ALTER TABLE players ADD COLUMN password_hash TEXT"
            )

        if "approved" not in player_columns:
            conn.execute(
                "ALTER TABLE players ADD COLUMN approved INTEGER NOT NULL DEFAULT 1"
            )

        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS
            idx_players_nickname_unique
            ON players(nickname COLLATE NOCASE)
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS clans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                tag TEXT NOT NULL UNIQUE,
                captain_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(captain_id) REFERENCES players(id)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS clan_members (
                clan_id INTEGER NOT NULL,
                player_id INTEGER NOT NULL UNIQUE,
                joined_at TEXT NOT NULL,
                PRIMARY KEY(clan_id, player_id),
                FOREIGN KEY(clan_id) REFERENCES clans(id)
                    ON DELETE CASCADE,
                FOREIGN KEY(player_id) REFERENCES players(id)
                    ON DELETE CASCADE
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS clan_join_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                clan_id INTEGER NOT NULL,
                player_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                UNIQUE(clan_id, player_id),
                FOREIGN KEY(clan_id) REFERENCES clans(id)
                    ON DELETE CASCADE,
                FOREIGN KEY(player_id) REFERENCES players(id)
                    ON DELETE CASCADE
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS matches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mode TEXT NOT NULL,
                winner TEXT NOT NULL,
                created_at TEXT NOT NULL,
                created_by INTEGER NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS match_players (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id INTEGER NOT NULL,
                player_id INTEGER NOT NULL,
                side TEXT NOT NULL,
                elo_change INTEGER NOT NULL,
                FOREIGN KEY(match_id) REFERENCES matches(id)
                    ON DELETE CASCADE,
                FOREIGN KEY(player_id) REFERENCES players(id)
            )
        """)


# =========================================================
# HELPERS
# =========================================================

def format_date(value):
    try:
        date = datetime.fromisoformat(value)
        return date.strftime("%d.%m.%Y %H:%M UTC")
    except (ValueError, TypeError):
        return value or "Не указана"


def normalize_username(value):
    username = str(value or "").strip()

    if username.startswith("@"):
        username = username[1:]

    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
        raise ValueError("Некорректный Telegram username")

    return username.lower()


def password_hash(password):
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=16384,
        r=8,
        p=1
    )
    return salt.hex() + ":" + derived.hex()


def verify_password(password, stored):
    try:
        salt_hex, hash_hex = stored.split(":", 1)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)

        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=16384,
            r=8,
            p=1
        )

        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def get_bearer(request):
    auth = request.headers.get("Authorization", "")

    if not auth.startswith("Bearer "):
        return ""

    return auth[7:]


def check_admin(request):
    token = get_bearer(request)
    expires = admin_tokens.get(token)

    if not expires:
        return False

    if expires < time.time():
        admin_tokens.pop(token, None)
        return False

    return True


def current_player(request):
    token = get_bearer(request)
    info = player_tokens.get(token)

    if not info:
        return None

    if info["expires"] < time.time():
        player_tokens.pop(token, None)
        return None

    with db() as conn:
        return conn.execute(
            "SELECT * FROM players WHERE id=?",
            (info["player_id"],)
        ).fetchone()


def player_required(request):
    return current_player(request)


def json_error(message, status=400):
    return web.json_response({"error": message}, status=status)


def public_player(row):
    return {
        "id": row["id"],
        "nickname": row["nickname"],
        "elo": row["elo"],
        "wins": row["wins"],
        "losses": row["losses"],
        "winrate": round(
            row["wins"] / (row["wins"] + row["losses"]) * 100,
            1
        ) if row["wins"] + row["losses"] else 0,
        "created_at": row["created_at"]
    }


# =========================================================
# FSM
# =========================================================

class Application(StatesGroup):
    ranks = State()
    team_id = State()
    team_name = State()
    captain = State()
    screenshots = State()


# =========================================================
# BOT KEYBOARDS
# =========================================================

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


def admin_keyboard(app_id):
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


def delete_confirm_keyboard(app_id):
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


# КНОПКИ ЗАЯВОК В КЛАН

def clan_request_keyboard(request_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="✅ Принять",
                callback_data=f"clanreq:accept:{request_id}"
            ),
            InlineKeyboardButton(
                text="❌ Отклонить",
                callback_data=f"clanreq:reject:{request_id}"
            )
        ]
    ])


def user_label(message):
    user = message.from_user

    if not user:
        return "Неизвестно"

    return f"@{user.username}" if user.username else user.full_name


# =========================================================
# BOT: START
# =========================================================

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


# =========================================================
# BOT: APPLICATIONS
# =========================================================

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


# =========================================================
# BOT: APPLICATION FORM
# =========================================================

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
    created = now()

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
            print(f"Ошибка отправки заявки админу {admin_id}: {error}")


# =========================================================
# BOT: APPLICATION DECISIONS
# =========================================================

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
            await callback.answer("Эту заявку уже обработали.", show_alert=True)
            return

        conn.execute(
            "UPDATE applications SET status=?, decided_by=?, decision_at=? "
            "WHERE id=? AND status='pending'",
            (new_status, callback.from_user.id, now(), app_id)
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
        print(f"Не удалось уведомить пользователя: {error}")


# =========================================================
# BOT: DELETE APPLICATION
# =========================================================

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


# =========================================================
# BOT: CLAN REQUEST DECISIONS
# =========================================================

@dp.callback_query(F.data.startswith("clanreq:"))
async def process_clan_request(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer(
            "Нет прав администратора.",
            show_alert=True
        )
        return

    try:
        _, action, request_id_text = callback.data.split(":")
        request_id = int(request_id_text)
    except (ValueError, AttributeError):
        await callback.answer("Некорректная заявка.")
        return

    if action not in ("accept", "reject"):
        await callback.answer("Неизвестное действие.")
        return

    try:
        with db() as conn:
            row = conn.execute("""
                SELECT
                    r.id,
                    r.clan_id,
                    r.player_id,
                    r.status,
                    p.nickname,
                    c.name AS clan_name
                FROM clan_join_requests r
                JOIN players p ON p.id = r.player_id
                JOIN clans c ON c.id = r.clan_id
                WHERE r.id = ?
            """, (request_id,)).fetchone()

            if not row:
                await callback.answer(
                    "Заявка не найдена.",
                    show_alert=True
                )
                return

            if row["status"] != "pending":
                await callback.answer(
                    "Заявка уже обработана.",
                    show_alert=True
                )
                return

            if action == "accept":
                existing = conn.execute(
                    "SELECT clan_id FROM clan_members WHERE player_id=?",
                    (row["player_id"],)
                ).fetchone()

                if existing:
                    await callback.answer(
                        "Игрок уже состоит в клане.",
                        show_alert=True
                    )
                    return

                conn.execute("""
                    INSERT INTO clan_members
                    (clan_id, player_id, joined_at)
                    VALUES (?, ?, ?)
                """, (row["clan_id"], row["player_id"], now()))

                conn.execute("""
                    UPDATE clan_join_requests
                    SET status='accepted'
                    WHERE id=?
                """, (request_id,))

                result = (
                    f"✅ ЗАЯВКА ПРИНЯТА\n\n"
                    f"Игрок: {row['nickname']}\n"
                    f"Клан: {row['clan_name']}"
                )

            else:
                conn.execute("""
                    UPDATE clan_join_requests
                    SET status='rejected'
                    WHERE id=?
                """, (request_id,))

                result = (
                    f"❌ ЗАЯВКА ОТКЛОНЕНА\n\n"
                    f"Игрок: {row['nickname']}\n"
                    f"Клан: {row['clan_name']}"
                )

    except sqlite3.IntegrityError:
        await callback.answer(
            "Не удалось добавить игрока. Возможно, он уже в другом клане.",
            show_alert=True
        )
        return

    await callback.message.edit_text(result)
    await callback.answer("Решение сохранено.")


# =========================================================
# API: HEALTH
# =========================================================

async def health(request):
    return web.json_response({
        "status": "ok",
        "service": "ELITE DOMINION API"
    })


# =========================================================
# API: ADMIN LOGIN
# =========================================================

async def api_login(request):
    if not ADMIN_PASSWORD:
        return json_error("ADMIN_PASSWORD не настроен", 503)

    try:
        data = await request.json()
        password = str(data.get("password", ""))
    except Exception:
        return json_error("Некорректный JSON")

    if not hmac.compare_digest(password, ADMIN_PASSWORD):
        return json_error("Неверный пароль", 401)

    token = secrets.token_urlsafe(32)
    admin_tokens[token] = time.time() + TOKEN_LIFETIME

    return web.json_response({
        "success": True,
        "token": token
    })


# =========================================================
# API: PLAYER REGISTER / LOGIN / LOGOUT
# =========================================================

async def api_register(request):
    try:
        data = await request.json()

        nickname = normalize_username(data.get("username"))
        password = str(data.get("password", ""))

        if len(password) < 8 or len(password) > 128:
            return json_error("Пароль должен содержать от 8 до 128 символов")

        if not re.search(r"[A-Za-z]", password) or not re.search(r"[0-9]", password):
            return json_error("Добавь в пароль хотя бы одну букву и одну цифру")

        hashed = password_hash(password)

    except ValueError as error:
        return json_error(str(error))
    except Exception:
        return json_error("Проверь введённые данные")

    created = now()

    try:
        with db() as conn:
            cursor = conn.execute("""
                INSERT INTO players
                (nickname, elo, wins, losses, created_at, password_hash, approved)
                VALUES (?, 1000, 0, 0, ?, ?, 1)
            """, (nickname, created, hashed))

            player_id = cursor.lastrowid

    except sqlite3.IntegrityError:
        return json_error("Этот username уже зарегистрирован", 409)

    token = secrets.token_urlsafe(32)
    player_tokens[token] = {
        "player_id": player_id,
        "expires": time.time() + TOKEN_LIFETIME
    }

    return web.json_response({
        "success": True,
        "token": token,
        "player": {
            "id": player_id,
            "nickname": nickname,
            "elo": 1000,
            "wins": 0,
            "losses": 0,
            "winrate": 0
        }
    }, status=201)


async def api_player_login(request):
    try:
        data = await request.json()
        nickname = normalize_username(data.get("username"))
        password = str(data.get("password", ""))
    except Exception:
        return json_error("Проверь username и пароль")

    with db() as conn:
        player = conn.execute(
            "SELECT * FROM players WHERE nickname=? COLLATE NOCASE",
            (nickname,)
        ).fetchone()

    if not player or not player["password_hash"]:
        return json_error("Неверный username или пароль", 401)

    if not verify_password(password, player["password_hash"]):
        return json_error("Неверный username или пароль", 401)

    if not player["approved"]:
        return json_error("Аккаунт временно заблокирован", 403)

    token = secrets.token_urlsafe(32)
    player_tokens[token] = {
        "player_id": player["id"],
        "expires": time.time() + TOKEN_LIFETIME
    }

    return web.json_response({
        "success": True,
        "token": token,
        "player": public_player(player)
    })


async def api_player_logout(request):
    token = get_bearer(request)
    player_tokens.pop(token, None)
    return web.json_response({"success": True})


async def api_me(request):
    player = player_required(request)

    if not player:
        return json_error("Нужно войти в аккаунт", 401)

    return web.json_response({
        "player": public_player(player)
    })


# =========================================================
# API: PLAYERS / LEADERBOARD
# =========================================================

async def api_players(request):
    with db() as conn:
        rows = conn.execute("""
            SELECT id, nickname, elo, wins, losses, created_at
            FROM players
            WHERE approved=1
            ORDER BY elo DESC, wins DESC, id ASC
        """).fetchall()

    return web.json_response({
        "players": [public_player(row) for row in rows]
    })


async def api_player_history(request):
    player = player_required(request)

    if not player:
        return json_error("Нужно войти в аккаунт", 401)

    with db() as conn:
        rows = conn.execute("""
            SELECT
                m.id,
                m.mode,
                m.winner,
                m.created_at,
                mp.side,
                mp.elo_change
            FROM match_players mp
            JOIN matches m ON m.id=mp.match_id
            WHERE mp.player_id=?
            ORDER BY m.id DESC
            LIMIT 50
        """, (player["id"],)).fetchall()

    return web.json_response({
        "matches": [dict(row) for row in rows]
    })


# =========================================================
# API: ADMIN PLAYER MANAGEMENT
# =========================================================

async def api_add_player(request):
    if not check_admin(request):
        return json_error("Нет доступа", 401)

    try:
        data = await request.json()
        nickname = normalize_username(data.get("nickname"))
        elo = int(data.get("elo", 1000))
        wins = int(data.get("wins", 0))
        losses = int(data.get("losses", 0))

        if not 0 <= elo <= 100000:
            raise ValueError()

        if not 0 <= wins <= 1000000:
            raise ValueError()

        if not 0 <= losses <= 1000000:
            raise ValueError()

    except Exception:
        return json_error("Проверь username, ELO, победы и поражения")

    try:
        with db() as conn:
            cursor = conn.execute("""
                INSERT INTO players
                (nickname, elo, wins, losses, created_at, approved)
                VALUES (?, ?, ?, ?, ?, 1)
            """, (nickname, elo, wins, losses, now()))

            player_id = cursor.lastrowid

    except sqlite3.IntegrityError:
        return json_error("Такой username уже существует", 409)

    return web.json_response({"success": True, "id": player_id}, status=201)


async def api_edit_player(request):
    if not check_admin(request):
        return json_error("Нет доступа", 401)

    try:
        player_id = int(request.match_info["player_id"])
        data = await request.json()

        allowed = {"nickname", "elo", "wins", "losses", "approved"}

        if not data or not set(data.keys()).issubset(allowed):
            raise ValueError()

        with db() as conn:
            row = conn.execute(
                "SELECT * FROM players WHERE id=?",
                (player_id,)
            ).fetchone()

            if not row:
                return json_error("Игрок не найден", 404)

            nickname = normalize_username(
                data.get("nickname", row["nickname"])
            )
            elo = int(data.get("elo", row["elo"]))
            wins = int(data.get("wins", row["wins"]))
            losses = int(data.get("losses", row["losses"]))
            approved = int(data.get("approved", row["approved"]))

            if not 0 <= elo <= 100000:
                raise ValueError()

            if not 0 <= wins <= 1000000:
                raise ValueError()

            if not 0 <= losses <= 1000000:
                raise ValueError()

            if approved not in (0, 1):
                raise ValueError()

            conn.execute("""
                UPDATE players
                SET nickname=?, elo=?, wins=?, losses=?, approved=?
                WHERE id=?
            """, (nickname, elo, wins, losses, approved, player_id))

    except sqlite3.IntegrityError:
        return json_error("Этот username уже занят", 409)
    except Exception:
        return json_error("Некорректные данные")

    return web.json_response({"success": True})


async def api_delete_player(request):
    if not check_admin(request):
        return json_error("Нет доступа", 401)

    try:
        player_id = int(request.match_info["player_id"])
    except ValueError:
        return json_error("Некорректный ID")

    with db() as conn:
        exists = conn.execute(
            "SELECT id FROM players WHERE id=?",
            (player_id,)
        ).fetchone()

        if not exists:
            return json_error("Игрок не найден", 404)

        for row in conn.execute(
            "SELECT id FROM clans WHERE captain_id=?", (player_id,)
        ).fetchall():
            conn.execute(
                "DELETE FROM clan_join_requests WHERE clan_id=?",
                (row["id"],)
            )
            conn.execute(
                "DELETE FROM clan_members WHERE clan_id=?",
                (row["id"],)
            )
            conn.execute(
                "DELETE FROM clans WHERE id=?",
                (row["id"],)
            )

        conn.execute(
            "DELETE FROM match_players WHERE player_id=?",
            (player_id,)
        )
        conn.execute(
            "DELETE FROM clan_join_requests WHERE player_id=?",
            (player_id,)
        )
        conn.execute(
            "DELETE FROM clan_members WHERE player_id=?",
            (player_id,)
        )
        conn.execute(
            "DELETE FROM players WHERE id=?",
            (player_id,)
        )

    return web.json_response({"success": True})


# =========================================================
# API: CLANS
# =========================================================

async def api_clans(request):
    with db() as conn:
        rows = conn.execute("""
            SELECT
                c.id,
                c.name,
                c.tag,
                c.captain_id,
                p.nickname AS captain,
                c.created_at,
                COUNT(DISTINCT cm.player_id) AS members,
                COALESCE(SUM(pl.elo), 0) AS total_elo
            FROM clans c
            JOIN players p ON p.id=c.captain_id
            LEFT JOIN clan_members cm ON cm.clan_id=c.id
            LEFT JOIN players pl ON pl.id=cm.player_id
            GROUP BY c.id
            ORDER BY total_elo DESC, members DESC
        """).fetchall()

    return web.json_response({
        "clans": [dict(row) for row in rows]
    })


async def api_create_clan(request):
    player = player_required(request)

    if not player:
        return json_error("Нужно войти в аккаунт", 401)

    try:
        data = await request.json()
        name = str(data.get("name", "")).strip()
        tag = str(data.get("tag", "")).strip().upper()

        if len(name) < 3 or len(name) > 30:
            raise ValueError()

        if not re.fullmatch(r"[A-Z0-9]{2,6}", tag):
            raise ValueError()

    except Exception:
        return json_error("Название: 3–30 символов. Тег: 2–6 букв или цифр.")

    try:
        with db() as conn:
            existing = conn.execute(
                "SELECT clan_id FROM clan_members WHERE player_id=?",
                (player["id"],)
            ).fetchone()

            if existing:
                return json_error("Ты уже состоишь в клане")

            cursor = conn.execute("""
                INSERT INTO clans (name, tag, captain_id, created_at)
                VALUES (?, ?, ?, ?)
            """, (name, tag, player["id"], now()))

            clan_id = cursor.lastrowid

            conn.execute("""
                INSERT INTO clan_members (clan_id, player_id, joined_at)
                VALUES (?, ?, ?)
            """, (clan_id, player["id"], now()))

    except sqlite3.IntegrityError:
        return json_error("Такое название или тег уже заняты", 409)

    return web.json_response({
        "success": True,
        "clan_id": clan_id
    }, status=201)


async def api_clan_detail(request):
    try:
        clan_id = int(request.match_info["clan_id"])
    except ValueError:
        return json_error("Некорректный ID клана")

    with db() as conn:
        clan = conn.execute("""
            SELECT c.*, p.nickname AS captain
            FROM clans c
            JOIN players p ON p.id=c.captain_id
            WHERE c.id=?
        """, (clan_id,)).fetchone()

        if not clan:
            return json_error("Клан не найден", 404)

        members = conn.execute("""
            SELECT p.id, p.nickname, p.elo, p.wins, p.losses, p.created_at
            FROM clan_members cm
            JOIN players p ON p.id=cm.player_id
            WHERE cm.clan_id=?
            ORDER BY p.elo DESC
        """, (clan_id,)).fetchall()

    return web.json_response({
        "clan": dict(clan),
        "members": [public_player(row) for row in members]
    })


# =========================================================
# API: JOIN CLAN + TELEGRAM NOTIFICATION
# =========================================================

async def api_join_clan(request):
    player = player_required(request)

    if not player:
        return json_error("Нужно войти в аккаунт", 401)

    try:
        clan_id = int(request.match_info["clan_id"])
    except ValueError:
        return json_error("Некорректный ID клана")

    with db() as conn:
        clan = conn.execute(
            "SELECT id, name FROM clans WHERE id=?",
            (clan_id,)
        ).fetchone()

        if not clan:
            return json_error("Клан не найден", 404)

        membership = conn.execute(
            "SELECT clan_id FROM clan_members WHERE player_id=?",
            (player["id"],)
        ).fetchone()

        if membership:
            return json_error("Ты уже состоишь в клане")

        old_request = conn.execute("""
            SELECT id, status
            FROM clan_join_requests
            WHERE clan_id=? AND player_id=?
        """, (clan_id, player["id"])).fetchone()

        if old_request:
            if old_request["status"] == "pending":
                return json_error("Заявка уже отправлена")

            conn.execute("""
                UPDATE clan_join_requests
                SET status='pending', created_at=?
                WHERE id=?
            """, (now(), old_request["id"]))

            request_id = old_request["id"]

        else:
            cursor = conn.execute("""
                INSERT INTO clan_join_requests
                (clan_id, player_id, created_at, status)
                VALUES (?, ?, ?, 'pending')
            """, (clan_id, player["id"], now()))

            request_id = cursor.lastrowid

        player_nickname = player["nickname"]
        clan_name = clan["name"]

    message_text = (
        "🆕 НОВАЯ ЗАЯВКА В КЛАН\n\n"
        f"👤 Игрок: {player_nickname}\n"
        f"🏆 Клан: {clan_name}\n"
        f"🆔 ID заявки: {request_id}\n\n"
        "Выберите действие:"
    )

    sent_count = 0

    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                message_text,
                reply_markup=clan_request_keyboard(request_id)
            )
            sent_count += 1
        except Exception as error:
            print(
                f"Ошибка отправки заявки администратору "
                f"{admin_id}: {error}"
            )

    if sent_count == 0:
        print(
            f"ВНИМАНИЕ: заявка {request_id} сохранена, "
            "но Telegram-уведомление никому не отправлено."
        )

    return web.json_response({
        "success": True,
        "message": "Заявка отправлена администраторам",
        "request_id": request_id
    })


# =========================================================
# API: CLAN REQUESTS
# =========================================================

async def api_clan_requests(request):
    player = player_required(request)

    if not player:
        return json_error("Нужно войти в аккаунт", 401)

    try:
        clan_id = int(request.match_info["clan_id"])
    except ValueError:
        return json_error("Некорректный ID")

    with db() as conn:
        clan = conn.execute(
            "SELECT captain_id FROM clans WHERE id=?",
            (clan_id,)
        ).fetchone()

        if not clan:
            return json_error("Клан не найден", 404)

        if clan["captain_id"] != player["id"]:
            return json_error("Только капитан может смотреть заявки", 403)

        rows = conn.execute("""
            SELECT r.id, r.player_id, p.nickname, r.created_at
            FROM clan_join_requests r
            JOIN players p ON p.id=r.player_id
            WHERE r.clan_id=? AND r.status='pending'
            ORDER BY r.id DESC
        """, (clan_id,)).fetchall()

    return web.json_response({
        "requests": [dict(row) for row in rows]
    })


async def api_decide_clan_request(request):
    player = player_required(request)

    if not player:
        return json_error("Нужно войти в аккаунт", 401)

    try:
        request_id = int(request.match_info["request_id"])
        data = await request.json()
        decision = str(data.get("decision", ""))
    except Exception:
        return json_error("Некорректные данные")

    if decision not in ("accept", "reject"):
        return json_error("Решение должно быть accept или reject")

    with db() as conn:
        row = conn.execute("""
            SELECT r.*, c.captain_id
            FROM clan_join_requests r
            JOIN clans c ON c.id=r.clan_id
            WHERE r.id=?
        """, (request_id,)).fetchone()

        if not row:
            return json_error("Заявка не найдена", 404)

        if row["captain_id"] != player["id"]:
            return json_error("Только капитан может принять решение", 403)

        if row["status"] != "pending":
            return json_error("Заявка уже обработана")

        if decision == "accept":
            existing = conn.execute(
                "SELECT clan_id FROM clan_members WHERE player_id=?",
                (row["player_id"],)
            ).fetchone()

            if existing:
                return json_error("Игрок уже состоит в другом клане")

            conn.execute("""
                INSERT INTO clan_members (clan_id, player_id, joined_at)
                VALUES (?, ?, ?)
            """, (row["clan_id"], row["player_id"], now()))

            conn.execute(
                "UPDATE clan_join_requests SET status='accepted' WHERE id=?",
                (request_id,)
            )
        else:
            conn.execute(
                "UPDATE clan_join_requests SET status='rejected' WHERE id=?",
                (request_id,)
            )

    return web.json_response({"success": True})


async def api_remove_clan_member(request):
    player = player_required(request)

    if not player:
        return json_error("Нужно войти в аккаунт", 401)

    try:
        clan_id = int(request.match_info["clan_id"])
        target_id = int(request.match_info["player_id"])
    except ValueError:
        return json_error("Некорректный ID")

    with db() as conn:
        clan = conn.execute(
            "SELECT captain_id FROM clans WHERE id=?",
            (clan_id,)
        ).fetchone()

        if not clan:
            return json_error("Клан не найден", 404)

        if clan["captain_id"] != player["id"]:
            return json_error("Только капитан может удалять участников", 403)

        if target_id == player["id"]:
            return json_error("Капитан не может удалить самого себя")

        conn.execute(
            "DELETE FROM clan_members WHERE clan_id=? AND player_id=?",
            (clan_id, target_id)
        )

    return web.json_response({"success": True})


# =========================================================
# API: ADMIN DELETE CLAN
# =========================================================

async def api_admin_delete_clan(request):
    if not check_admin(request):
        return json_error("Нет доступа", 401)

    try:
        clan_id = int(request.match_info["clan_id"])
    except (ValueError, TypeError):
        return json_error("Некорректный ID клана")

    with db() as conn:
        clan = conn.execute(
            "SELECT id, name, tag FROM clans WHERE id=?",
            (clan_id,)
        ).fetchone()

        if not clan:
            return json_error("Клан не найден", 404)

        conn.execute(
            "DELETE FROM clan_join_requests WHERE clan_id=?",
            (clan_id,)
        )

        conn.execute(
            "DELETE FROM clan_members WHERE clan_id=?",
            (clan_id,)
        )

        conn.execute(
            "DELETE FROM clans WHERE id=?",
            (clan_id,)
        )

    return web.json_response({
        "success": True,
        "message": "Клан удалён",
        "clan_id": clan_id,
        "name": clan["name"],
        "tag": clan["tag"]
    })


# =========================================================
# API: MATCHES
# =========================================================

async def api_create_match(request):
    if not check_admin(request):
        return json_error("Нет доступа", 401)

    try:
        data = await request.json()

        mode = str(data.get("mode", ""))
        team_a = data.get("team_a")
        team_b = data.get("team_b")
        winner = str(data.get("winner", ""))

        sizes = {
            "1v1": 1,
            "3v3": 3,
            "5v5": 5
        }

        if mode not in sizes:
            raise ValueError()

        if winner not in ("A", "B"):
            raise ValueError()

        if not isinstance(team_a, list) or not isinstance(team_b, list):
            raise ValueError()

        expected = sizes[mode]

        if len(team_a) != expected or len(team_b) != expected:
            raise ValueError()

        team_a = [int(x) for x in team_a]
        team_b = [int(x) for x in team_b]

        all_ids = team_a + team_b

        if len(set(all_ids)) != len(all_ids):
            raise ValueError()

    except Exception:
        return json_error(
            "Проверь формат матча, составы и победителя"
        )

    with db() as conn:
        placeholders = ",".join("?" for _ in all_ids)

        players = conn.execute(
            f"SELECT id, approved FROM players WHERE id IN ({placeholders})",
            all_ids
        ).fetchall()

        if len(players) != len(all_ids):
            return json_error("Один или несколько игроков не найдены")

        if any(not row["approved"] for row in players):
            return json_error("В матче есть заблокированный игрок")

        cursor = conn.execute("""
            INSERT INTO matches (mode, winner, created_at, created_by)
            VALUES (?, ?, ?, ?)
        """, (mode, winner, now(), 0))

        match_id = cursor.lastrowid

        winning_team = team_a if winner == "A" else team_b
        losing_team = team_b if winner == "A" else team_a

        for player_id in winning_team:
            conn.execute("""
                UPDATE players
                SET elo=elo+10, wins=wins+1
                WHERE id=?
            """, (player_id,))

            conn.execute("""
                INSERT INTO match_players
                (match_id, player_id, side, elo_change)
                VALUES (?, ?, 'win', 10)
            """, (match_id, player_id))

        for player_id in losing_team:
            conn.execute("""
                UPDATE players
                SET elo=MAX(0, elo-10), losses=losses+1
                WHERE id=?
            """, (player_id,))

            conn.execute("""
                INSERT INTO match_players
                (match_id, player_id, side, elo_change)
                VALUES (?, ?, 'loss', -10)
            """, (match_id, player_id))

    return web.json_response({
        "success": True,
        "match_id": match_id,
        "message": "Результат сохранён, ELO обновлён"
    }, status=201)


async def api_matches(request):
    with db() as conn:
        rows = conn.execute("""
            SELECT id, mode, winner, created_at
            FROM matches
            ORDER BY id DESC
            LIMIT 100
        """).fetchall()

    return web.json_response({
        "matches": [dict(row) for row in rows]
    })


# =========================================================
# API: ADMIN PLAYER APPROVAL
# =========================================================

async def api_admin_players(request):
    if not check_admin(request):
        return json_error("Нет доступа", 401)

    with db() as conn:
        rows = conn.execute("""
            SELECT id, nickname, elo, wins, losses, approved, created_at
            FROM players
            ORDER BY id DESC
        """).fetchall()

    return web.json_response({
        "players": [dict(row) for row in rows]
    })


# =========================================================
# CORS + REQUEST LOGGING
# =========================================================

@web.middleware
async def cors_middleware(request, handler):
    origin = request.headers.get("Origin", "")

    print(
        f"HTTP {request.method} {request.path} "
        f"origin={origin or 'none'}"
    )

    if request.method == "OPTIONS":
        response = web.Response(status=204)
    else:
        try:
            response = await handler(request)
        except web.HTTPException as error:
            response = json_error(error.reason or "Ошибка", error.status)
        except Exception as error:
            print(f"API ERROR: {type(error).__name__}: {error}")
            response = json_error("Внутренняя ошибка сервера", 500)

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


# =========================================================
# API ROUTES
# =========================================================

def create_api():
    app = web.Application(middlewares=[cors_middleware])

    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    # Авторизация
    app.router.add_post("/api/admin/login", api_login)
    app.router.add_post("/api/auth/register", api_register)
    app.router.add_post("/api/auth/login", api_player_login)
    app.router.add_post("/api/auth/logout", api_player_logout)
    app.router.add_get("/api/me", api_me)

    # Игроки
    app.router.add_get("/api/players", api_players)
    app.router.add_get("/api/me/history", api_player_history)

    app.router.add_post("/api/players", api_add_player)
    app.router.add_patch(
        "/api/players/{player_id}",
        api_edit_player
    )
    app.router.add_delete(
        "/api/players/{player_id}",
        api_delete_player
    )

    # Админский список игроков
    app.router.add_get("/api/admin/players", api_admin_players)

    # Кланы
    app.router.add_get("/api/clans", api_clans)

    app.router.add_delete(
        "/api/admin/clans/{clan_id}",
        api_admin_delete_clan
    )

    app.router.add_delete(
        "/api/clans/{clan_id}",
        api_admin_delete_clan
    )

    app.router.add_post("/api/clans", api_create_clan)
    app.router.add_get("/api/clans/{clan_id}", api_clan_detail)

    app.router.add_post(
        "/api/clans/{clan_id}/join",
        api_join_clan
    )

    app.router.add_get(
        "/api/clans/{clan_id}/requests",
        api_clan_requests
    )

    app.router.add_post(
        "/api/clan-requests/{request_id}/decision",
        api_decide_clan_request
    )

    app.router.add_delete(
        "/api/clans/{clan_id}/members/{player_id}",
        api_remove_clan_member
    )

    # Матчи
    app.router.add_get("/api/matches", api_matches)
    app.router.add_post("/api/admin/matches", api_create_match)

    return app


# =========================================================
# START
# =========================================================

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
    print(f"Health check: http://0.0.0.0:{PORT}/health")
    print("Telegram bot started.")

    try:
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
