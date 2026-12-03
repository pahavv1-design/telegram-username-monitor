import asyncio
import io
import logging
import os
import re
import secrets
import sqlite3
import time
from pathlib import Path

import qrcode

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from telethon import TelegramClient, errors, functions, types
from telethon.sessions import StringSession


# ============================================================
# Настройки
# ============================================================

logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

log = logging.getLogger("username-monitor")

BOT_TOKEN = os.environ["BOT_TOKEN"]
ACCESS_PASSWORD = os.environ["ACCESS_PASSWORD"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]

DB_PATH = os.getenv("DB_PATH", "/data/pairs.db")

# Пауза между проверками одного аккаунта.
BASE_DELAY = max(5.0, float(os.getenv("BASE_DELAY", "15")))
MAX_DELAY = max(BASE_DELAY, float(os.getenv("MAX_DELAY", "300")))

MAX_PAIRS = max(
    1,
    min(100, int(os.getenv("MAX_PAIRS", "20"))),
)

STABLE_SECONDS = 24 * 60 * 60

if not ACCESS_PASSWORD:
    raise ValueError("ACCESS_PASSWORD не должен быть пустым")


# ============================================================
# База данных
# ============================================================

Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)

db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row

db.executescript(
    """
    CREATE TABLE IF NOT EXISTS users (
        telegram_id INTEGER PRIMARY KEY,
        name TEXT NOT NULL DEFAULT '',
        username TEXT NOT NULL DEFAULT '',
        allowed INTEGER NOT NULL DEFAULT 0,
        blocked INTEGER NOT NULL DEFAULT 0,
        session TEXT,
        account_id INTEGER,
        flood_until INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS pairs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        telegram_id INTEGER NOT NULL,
        channel_label TEXT NOT NULL,
        channel_id INTEGER NOT NULL,
        channel_hash INTEGER NOT NULL,
        target TEXT NOT NULL,
        priority INTEGER NOT NULL DEFAULT 0,
        active INTEGER NOT NULL DEFAULT 1,
        UNIQUE(telegram_id, channel_id),
        UNIQUE(telegram_id, target)
    );

    CREATE TABLE IF NOT EXISTS profile_targets (
        telegram_id INTEGER PRIMARY KEY,
        target TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 1,
        priority INTEGER NOT NULL DEFAULT 0
    );
    """
)

# Миграция базы предыдущей версии с парами.
columns = {
    row["name"]
    for row in db.execute("PRAGMA table_info(users)").fetchall()
}

migrations = {
    "adaptive_delay": "REAL",
    "stable_since": "INTEGER NOT NULL DEFAULT 0",
    "mode": "TEXT NOT NULL DEFAULT 'channels'",
}

for name, definition in migrations.items():
    if name not in columns:
        db.execute(
            f"ALTER TABLE users ADD COLUMN {name} {definition}"
        )

db.commit()


def execute(sql, params=()):
    cursor = db.execute(sql, params)
    db.commit()
    return cursor


def get_user(user_id):
    return db.execute(
        "SELECT * FROM users WHERE telegram_id = ?",
        (user_id,),
    ).fetchone()


def get_pairs(user_id, active_only=False):
    sql = "SELECT * FROM pairs WHERE telegram_id = ?"

    if active_only:
        sql += " AND active = 1"

    sql += " ORDER BY id"

    return db.execute(sql, (user_id,)).fetchall()


def get_profile_target(user_id):
    return db.execute(
        """
        SELECT * FROM profile_targets
        WHERE telegram_id = ?
        """,
        (user_id,),
    ).fetchone()


def register_user(user):
    now = int(time.time())

    execute(
        """
        INSERT INTO users (
            telegram_id,
            name,
            username,
            allowed,
            adaptive_delay,
            stable_since,
            created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(telegram_id) DO UPDATE SET
            name = excluded.name,
            username = excluded.username
        """,
        (
            user.id,
            user.full_name or "",
            user.username or "",
            1 if user.id == ADMIN_ID else 0,
            BASE_DELAY,
            now,
            now,
        ),
    )


def is_allowed(user_id):
    if user_id == ADMIN_ID:
        return True

    row = get_user(user_id)

    return bool(
        row
        and row["allowed"]
        and not row["blocked"]
    )


def current_delay(row):
    value = row["adaptive_delay"]

    if value is None:
        return BASE_DELAY

    return max(BASE_DELAY, min(MAX_DELAY, float(value)))


def record_flood(user_id, seconds):
    row = get_user(user_id)

    if not row:
        return BASE_DELAY

    now = int(time.time())
    until = now + int(seconds) + 5

    new_delay = min(
        MAX_DELAY,
        max(BASE_DELAY, current_delay(row) * 2),
    )

    execute(
        """
        UPDATE users
        SET flood_until = MAX(flood_until, ?),
            adaptive_delay = ?,
            stable_since = ?
        WHERE telegram_id = ?
        """,
        (until, new_delay, until, user_id),
    )

    return new_delay


def maybe_reduce_delay(user_id):
    row = get_user(user_id)

    if not row:
        return

    now = int(time.time())
    stable_since = row["stable_since"] or now

    if now - stable_since < STABLE_SECONDS:
        return

    new_delay = max(
        BASE_DELAY,
        current_delay(row) * 0.9,
    )

    execute(
        """
        UPDATE users
        SET adaptive_delay = ?,
            stable_since = ?
        WHERE telegram_id = ?
        """,
        (new_delay, now, user_id),
    )


def make_client(session=""):
    return TelegramClient(
        StringSession(session),
        API_ID,
        API_HASH,
        flood_sleep_threshold=0,
    )


# ============================================================
# Фоновые задачи
# ============================================================

workers = {}
login_tasks = {}
password_attempts = {}


async def stop_task(collection, user_id):
    task = collection.pop(user_id, None)

    if not task:
        return

    task.cancel()

    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        log.exception("Ошибка остановки задачи user=%s", user_id)


async def stop_worker(user_id):
    await stop_task(workers, user_id)


async def stop_login(user_id):
    await stop_task(login_tasks, user_id)


async def notify(application, user_id, text):
    try:
        await application.bot.send_message(
            chat_id=user_id,
            text=text,
        )
    except Exception:
        log.warning("Не удалось отправить сообщение user=%s", user_id)


async def delete_message(message):
    try:
        await message.delete()
    except Exception:
        pass


# ============================================================
# Меню
# ============================================================

def keyboard(user_id):
    rows = [
        [
            InlineKeyboardButton(
                "📱 Аккаунт",
                callback_data="account",
            ),
            InlineKeyboardButton(
                "🔀 Режим",
                callback_data="mode",
            ),
        ],
        [
            InlineKeyboardButton(
                "👤 Цель профиля",
                callback_data="profile",
            ),
            InlineKeyboardButton(
                "➕ Добавить канал",
                callback_data="add_channel",
            ),
        ],
        [
            InlineKeyboardButton(
                "📋 Мои цели",
                callback_data="list",
            ),
            InlineKeyboardButton(
                "⭐ Приоритет",
                callback_data="priority",
            ),
        ],
        [
            InlineKeyboardButton(
                "➖ Удалить цель",
                callback_data="remove",
            ),
            InlineKeyboardButton(
                "📊 Статус",
                callback_data="status",
            ),
        ],
        [
            InlineKeyboardButton(
                "🚪 Отключить аккаунт",
                callback_data="disconnect",
            ),
        ],
    ]

    if user_id == ADMIN_ID:
        rows.append(
            [
                InlineKeyboardButton(
                    "⚙️ Админ-панель",
                    callback_data="admin",
                )
            ]
        )

    return InlineKeyboardMarkup(rows)


def mode_keyboard():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "👤 Только профиль",
                    callback_data="mode_profile",
                )
            ],
            [
                InlineKeyboardButton(
                    "📺 Только каналы",
                    callback_data="mode_channels",
                )
            ],
            [
                InlineKeyboardButton(
                    "🔀 Вместе",
                    callback_data="mode_both",
                )
            ],
        ]
    )


async def show_menu(message, user_id, text="Главное меню:"):
    await message.reply_text(
        text,
        reply_markup=keyboard(user_id),
    )


INSTRUCTIONS = (
    "3Как начать:\n\n"
    "1. Нажмите «📱 Аккаунт» и отсканируйте QR-код "
    "в Telegram: Настройки → Устройства → Подключить устройство.\n"
    "2. Выберите режим: профиль, каналы или вместе.\n"
    "3. Добавьте цель профиля и/или пары каналов.\n"
    "4. Проверьте состояние через «📊 Статус».\n\n"
    "⚠️ При успехе текущий основной username выбранного "
    "профиля или канала будет заменён.\n\n"
    "🔐 Сессия аккаунта хранится на хостинге бота. "
    "Подключайте аккаунт только при доверии к владельцу "
    "бота и хостинга.\n\n"
    "Если Telegram запросит пароль двухэтапной защиты, "
    "эта версия не завершит QR-вход."
)


# ============================================================
# Мониторинг
# ============================================================

async def start_worker(application, user_id):
    task = workers.get(user_id)

    if task and not task.done():
        return

    row = get_user(user_id)

    if not row or not is_allowed(user_id) or not row["session"]:
        return

    workers[user_id] = asyncio.create_task(
        monitor_user(application, user_id)
    )


def active_jobs(user_id, mode):
    jobs = []

    if mode in ("profile", "both"):
        target = get_profile_target(user_id)

        if target and target["active"]:
            jobs.append(
                {
                    "key": "profile",
                    "kind": "profile",
                    "target": target["target"],
                    "priority": target["priority"],
                }
            )

    if mode in ("channels", "both"):
        for pair in get_pairs(user_id, active_only=True):
            jobs.append(
                {
                    "key": f"channel:{pair['id']}",
                    "kind": "channel",
                    "id": pair["id"],
                    "target": pair["target"],
                    "priority": pair["priority"],
                    "channel_id": pair["channel_id"],
                    "channel_hash": pair["channel_hash"],
                    "channel_label": pair["channel_label"],
                }
            )

    return jobs


def job_still_active(user_id, job):
    row = get_user(user_id)

    if not row or not is_allowed(user_id):
        return False

    if job["kind"] == "profile":
        if row["mode"] not in ("profile", "both"):
            return False

        target = get_profile_target(user_id)

        return bool(
            target
            and target["active"]
            and target["target"] == job["target"]
        )

    if row["mode"] not in ("channels", "both"):
        return False

    pair = db.execute(
        """
        SELECT * FROM pairs
        WHERE id = ?
          AND telegram_id = ?
          AND active = 1
        """,
        (job["id"], user_id),
    ).fetchone()

    return bool(pair and pair["target"] == job["target"])


def deactivate_job(user_id, job):
    if job["kind"] == "profile":
        execute(
            """
            UPDATE profile_targets
            SET active = 0
            WHERE telegram_id = ? AND target = ?
            """,
            (user_id, job["target"]),
        )
    else:
        execute(
            """
            UPDATE pairs
            SET active = 0
            WHERE id = ? AND telegram_id = ?
            """,
            (job["id"], user_id),
        )


async def monitor_user(application, user_id):
    client = None
    schedule = {}

    try:
        row = get_user(user_id)

        if not row or not row["session"]:
            return

        client = make_client(row["session"])
        await client.connect()

        if not await client.is_user_authorized():
            await notify(
                application,
                user_id,
                "Сессия недействительна. Подключите аккаунт заново.",
            )
            return

        while True:
            row = get_user(user_id)

            if not row or not is_allowed(user_id) or not row["session"]:
                return

            remaining = row["flood_until"] - time.time()

            if remaining > 0:
                await asyncio.sleep(remaining)
                continue

            jobs = active_jobs(user_id, row["mode"])

            if not jobs:
                schedule.clear()
                await asyncio.sleep(10)
                continue

            active_keys = {job["key"] for job in jobs}

            schedule = {
                key: value
                for key, value in schedule.items()
                if key in active_keys
            }

            baseline = min(schedule.values(), default=0.0)

            for job in jobs:
                schedule.setdefault(job["key"], baseline)

            job = min(
                jobs,
                key=lambda item: (
                    schedule[item["key"]],
                    item["key"],
                ),
            )

            # Высокий приоритет получает примерно вдвое
            # больше проверок, чем обычный.
            schedule[job["key"]] += (
                0.5 if job["priority"] else 1.0
            )

            try:
                if job["kind"] == "profile":
                    available = await client(
                        functions.account.CheckUsernameRequest(
                            username=job["target"],
                        )
                    )
                else:
                    channel = types.InputChannel(
                        channel_id=job["channel_id"],
                        access_hash=job["channel_hash"],
                    )

                    available = await client(
                        functions.channels.CheckUsernameRequest(
                            channel=channel,
                            username=job["target"],
                        )
                    )

                if available and job_still_active(user_id, job):
                    if job["kind"] == "profile":
                        await client(
                            functions.account.UpdateUsernameRequest(
                                username=job["target"],
                            )
                        )
                    else:
                        await client(
                            functions.channels.UpdateUsernameRequest(
                                channel=channel,
                                username=job["target"],
                            )
                        )

                    # Останавливаем только успешную цель.
                    deactivate_job(user_id, job)

                    if job["kind"] == "profile":
                        destination = "профилю"
                    else:
                        destination = (
                            f"каналу {job['channel_label']}"
                        )

                        execute(
                            """
                            UPDATE pairs
                            SET channel_label = ?
                            WHERE id = ? AND telegram_id = ?
                            """,
                            (
                                "@" + job["target"],
                                job["id"],
                                user_id,
                            ),
                        )

                    await notify(
                        application,
                        user_id,
                        (
                            f"✅ @{job['target']} назначен {destination}.\n\n"
                            "Эта цель остановлена. Другие активные цели "
                            "продолжат проверяться."
                        ),
                    )

                maybe_reduce_delay(user_id)

                row = get_user(user_id)

                if row:
                    await asyncio.sleep(current_delay(row))

            except errors.FloodWaitError as exc:
                new_delay = record_flood(user_id, exc.seconds)

                await notify(
                    application,
                    user_id,
                    (
                        "⏳ Telegram ограничил частоту запросов.\n"
                        f"Обязательная пауза: {exc.seconds + 5} сек.\n"
                        f"Интервал после паузы: {new_delay:.0f} сек.\n\n"
                        "Проверки продолжатся автоматически."
                    ),
                )

            except errors.UsernameOccupiedError:
                row = get_user(user_id)

                if row:
                    await asyncio.sleep(current_delay(row))

            except (
                errors.UsernameInvalidError,
                errors.UsernameNotModifiedError,
            ) as exc:
                deactivate_job(user_id, job)

                await notify(
                    application,
                    user_id,
                    (
                        f"⚠️ Цель @{job['target']} остановлена: "
                        f"{type(exc).__name__}."
                    ),
                )

                row = get_user(user_id)

                if row:
                    await asyncio.sleep(current_delay(row))

            except (
                errors.ChatAdminRequiredError,
                errors.ChannelPrivateError,
                errors.ChannelsAdminPublicTooMuchError,
            ) as exc:
                deactivate_job(user_id, job)

                await notify(
                    application,
                    user_id,
                    (
                        f"❌ Цель @{job['target']} остановлена: "
                        f"{type(exc).__name__}.\n"
                        "Проверьте права и ограничения Telegram."
                    ),
                )

                row = get_user(user_id)

                if row:
                    await asyncio.sleep(current_delay(row))

            except errors.RPCError as exc:
                log.warning(
                    "Telegram RPC error: user=%s target=%s error=%s",
                    user_id,
                    job["target"],
                    type(exc).__name__,
                )

                row = get_user(user_id)

                if row:
                    await asyncio.sleep(
                        max(30, current_delay(row))
                    )

            except (OSError, ConnectionError):
                log.warning("Ошибка сети user=%s", user_id)
                await asyncio.sleep(60)

    except asyncio.CancelledError:
        raise

    except Exception:
        log.exception("Мониторинг остановлен user=%s", user_id)

        await notify(
            application,
            user_id,
            "⚠️ Мониторинг остановился из-за ошибки. Проверьте логи.",
        )

    finally:
        if client:
            await client.disconnect()


# ============================================================
# QR-вход
# ============================================================

async def login_by_qr(application, user_id):
    client = make_client()
    qr_message = None

    try:
        await client.connect()
        qr_login = await client.qr_login()

        image = qrcode.make(qr_login.url)
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        buffer.seek(0)

        qr_message = await application.bot.send_photo(
            chat_id=user_id,
            photo=buffer,
            caption=(
                "📱 Отсканируйте QR-код в Telegram:\n\n"
                "Настройки → Устройства → Подключить устройство.\n\n"
                "Не пересылайте QR-код другим людям.\n"
                "Отмена: /cancel"
            ),
        )

        try:
            await asyncio.wait_for(qr_login.wait(), timeout=90)

        except errors.SessionPasswordNeededError:
            await notify(
                application,
                user_id,
                (
                    "🔐 Telegram запросил пароль двухэтапной защиты. "
                    "Эта версия не принимает пароль, поэтому "
                    "подключение остановлено."
                ),
            )
            return

        except asyncio.TimeoutError:
            await notify(
                application,
                user_id,
                "⌛ QR-код истёк. Начните подключение заново.",
            )
            return

        if not is_allowed(user_id):
            return

        me = await client.get_me()

        duplicate = db.execute(
            """
            SELECT telegram_id
            FROM users
            WHERE account_id = ?
              AND telegram_id != ?
              AND session IS NOT NULL
            """,
            (me.id, user_id),
        ).fetchone()

        if duplicate:
            await notify(
                application,
                user_id,
                "Этот аккаунт уже подключён другим пользователем бота.",
            )
            return

        old = get_user(user_id)

        if old and old["account_id"] and old["account_id"] != me.id:
            db.execute(
                "DELETE FROM pairs WHERE telegram_id = ?",
                (user_id,),
            )
            db.execute(
                "DELETE FROM profile_targets WHERE telegram_id = ?",
                (user_id,),
            )
            db.commit()

        execute(
            """
            UPDATE users
            SET session = ?, account_id = ?
            WHERE telegram_id = ?
            """,
            (client.session.save(), me.id, user_id),
        )

        await notify(
            application,
            user_id,
            "✅ Аккаунт подключён. Выберите режим и добавьте цели.",
        )

    except asyncio.CancelledError:
        raise

    except errors.FloodWaitError as exc:
        record_flood(user_id, exc.seconds)

        await notify(
            application,
            user_id,
            f"⏳ Telegram ограничил вход на {exc.seconds} сек.",
        )

    except Exception:
        # QR-код и строку сессии не выводим.
        log.warning("Ошибка QR-входа user=%s", user_id)

        await notify(
            application,
            user_id,
            "❌ Не удалось подключить аккаунт. Проверьте настройки API.",
        )

    finally:
        if qr_message:
            try:
                await qr_message.delete()
            except Exception:
                pass

        await client.disconnect()

        if is_allowed(user_id):
            await start_worker(application, user_id)


# ============================================================
# Команды
# ============================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    register_user(user)
    context.user_data.clear()

    row = get_user(user.id)

    if user.id != ADMIN_ID and row["blocked"]:
        await update.message.reply_text(
            "Ваш доступ заблокирован администратором."
        )
        return

    if not is_allowed(user.id):
        context.user_data["state"] = "password"
        await update.message.reply_text(
            "🔒 Доступ закрыт. Отправьте пароль для входа."
        )
        return

    await show_menu(update.message, user.id, INSTRUCTIONS)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    context.user_data.clear()

    await stop_login(user_id)

    if is_allowed(user_id):
        await start_worker(context.application, user_id)
        await show_menu(update.message, user_id, "Действие отменено.")
    else:
        await update.message.reply_text(
            "Действие отменено. Для входа отправьте /start."
        )


async def block(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return

    if len(context.args) != 1 or not context.args[0].isdigit():
        await update.message.reply_text("Формат: /block ID")
        return

    user_id = int(context.args[0])

    if user_id == ADMIN_ID:
        await update.message.reply_text(
            "Нельзя заблокировать администратора."
        )
        return

    if not get_user(user_id):
        await update.message.reply_text("Пользователь не найден.")
        return

    execute(
        """
        UPDATE users
        SET blocked = 1, allowed = 0, session = NULL
        WHERE telegram_id = ?
        """,
        (user_id,),
    )

    await stop_login(user_id)
    await stop_worker(user_id)

    await update.message.reply_text(
        f"⛔ Пользователь {user_id} заблокирован."
    )

    await notify(
        context.application,
        user_id,
        (
            "Ваш доступ заблокирован. Завершите сессию бота "
            "в Telegram: Настройки → Устройства."
        ),
    )


async def unblock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return

    if len(context.args) != 1 or not context.args[0].isdigit():
        await update.message.reply_text("Формат: /unblock ID")
        return

    user_id = int(context.args[0])

    if not get_user(user_id):
        await update.message.reply_text("Пользователь не найден.")
        return

    execute(
        "UPDATE users SET blocked = 0 WHERE telegram_id = ?",
        (user_id,),
    )

    await update.message.reply_text(
        f"✅ Пользователь {user_id} разблокирован. "
        "Для входа нужен пароль."
    )


async def admin_list(message):
    rows = db.execute(
        """
        SELECT * FROM users
        ORDER BY created_at DESC
        LIMIT 100
        """
    ).fetchall()

    lines = ["👥 Последние 100 пользователей:\n"]

    for row in rows:
        if row["blocked"]:
            status = "⛔"
        elif row["allowed"]:
            status = "✅"
        else:
            status = "🔒"

        username = (
            f"@{row['username']}"
            if row["username"]
            else "без username"
        )

        connected = "да" if row["session"] else "нет"

        lines.append(
            f"{status} {row['telegram_id']} | "
            f"{row['name']} | {username} | аккаунт: {connected}"
        )

    lines.append("\nЗаблокировать: /block ID")
    lines.append("Разблокировать: /unblock ID")

    text = "\n".join(lines)

    for pos in range(0, len(text), 4000):
        await message.reply_text(text[pos:pos + 4000])


# ============================================================
# Кнопки
# ============================================================

async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if query.message.chat.type != "private":
        return

    user_id = query.from_user.id

    if not is_allowed(user_id):
        await query.message.reply_text(
            "Доступ закрыт. Отправьте /start."
        )
        return

    action = query.data
    context.user_data.clear()

    if action == "account":
        await stop_login(user_id)
        await stop_worker(user_id)

        await query.message.reply_text(
            "Создаю QR-код. Мониторинг временно остановлен."
        )

        login_tasks[user_id] = asyncio.create_task(
            login_by_qr(context.application, user_id)
        )

    elif action == "mode":
        await query.message.reply_text(
            "Выберите, какие цели проверять:",
            reply_markup=mode_keyboard(),
        )

    elif action in (
        "mode_profile",
        "mode_channels",
        "mode_both",
    ):
        mode = action.removeprefix("mode_")

        execute(
            "UPDATE users SET mode = ? WHERE telegram_id = ?",
            (mode, user_id),
        )

        await start_worker(context.application, user_id)

        labels = {
            "profile": "только профиль",
            "channels": "только каналы",
            "both": "профиль и каналы",
        }

        await show_menu(
            query.message,
            user_id,
            f"✅ Режим: {labels[mode]}.",
        )

    elif action == "profile":
        row = get_user(user_id)

        if not row["session"]:
            await query.message.reply_text(
                "Сначала подключите аккаунт."
            )
            return

        context.user_data["state"] = "profile_target"

        await query.message.reply_text(
            "👤 Отправьте один username для профиля.\n\n"
            "⚠️ При успехе текущий основной username профиля "
            "будет заменён.\n\n"
            "Если цель уже существует, она будет заменена новой.\n"
            "Отмена: /cancel"
        )

    elif action == "add_channel":
        row = get_user(user_id)

        if not row["session"]:
            await query.message.reply_text(
                "Сначала подключите аккаунт."
            )
            return

        if len(get_pairs(user_id)) >= MAX_PAIRS:
            await query.message.reply_text(
                f"Достигнут лимит: {MAX_PAIRS} пар."
            )
            return

        context.user_data["state"] = "add_channel"

        await query.message.reply_text(
            "📺 Отправьте текущий публичный username канала, "
            "например @my_channel.\n\n"
            "При успехе текущий основной username канала "
            "будет заменён.\n\n"
            "Отмена: /cancel"
        )

    elif action == "list":
        profile = get_profile_target(user_id)
        pairs = get_pairs(user_id)

        lines = ["📋 Ваши цели:\n"]

        if profile:
            status = "🟢 активна" if profile["active"] else "⚪ остановлена"
            priority = "⭐ высокий" if profile["priority"] else "обычный"

            lines.append(
                f"Профиль → @{profile['target']} | "
                f"{status} | {priority}"
            )
        else:
            lines.append("Профиль: цель не задана.")

        lines.append("")

        if not pairs:
            lines.append("Каналы: пар нет.")
        else:
            for pair in pairs:
                status = (
                    "🟢 активна"
                    if pair["active"]
                    else "⚪ остановлена"
                )

                priority = (
                    "⭐ высокий"
                    if pair["priority"]
                    else "обычный"
                )

                lines.append(
                    f"#{pair['id']} | {pair['channel_label']} → "
                    f"@{pair['target']} | {status} | {priority}"
                )

        text = "\n".join(lines)

        for pos in range(0, len(text), 4000):
            await query.message.reply_text(text[pos:pos + 4000])

    elif action == "priority":
        context.user_data["state"] = "priority"

        await query.message.reply_text(
            "⭐ Отправьте цель и приоритет:\n\n"
            "profile high — высокий для профиля\n"
            "profile normal — обычный для профиля\n"
            "12 high — высокий для канальной пары #12\n"
            "12 normal — обычный для пары #12\n\n"
            "Отмена: /cancel"
        )

    elif action == "remove":
        context.user_data["state"] = "remove"

        await query.message.reply_text(
            "➖ Отправьте:\n\n"
            "profile — удалить цель профиля\n"
            "12 — удалить канальную пару #12\n\n"
            "Отмена: /cancel"
        )

    elif action == "status":
        row = get_user(user_id)
        task = workers.get(user_id)
        running = bool(task and not task.done())

        remaining = max(
            0,
            int(row["flood_until"] - time.time()),
        )

        mode_labels = {
            "profile": "только профиль",
            "channels": "только каналы",
            "both": "профиль и каналы",
        }

        jobs = active_jobs(user_id, row["mode"])

        await query.message.reply_text(
            "📊 Статус\n\n"
            f"Аккаунт: "
            f"{'подключён' if row['session'] else 'не подключён'}\n"
            f"Режим: {mode_labels.get(row['mode'], row['mode'])}\n"
            f"Активных целей в режиме: {len(jobs)}\n"
            f"Мониторинг: {'работает' if running else 'остановлен'}\n"
            f"Текущий интервал: {current_delay(row):.0f} сек.\n"
            f"Пауза Telegram: ещё {remaining} сек.\n\n"
            "Интервал указан между проверками аккаунта, "
            "а не между проверками одной цели."
        )

    elif action == "disconnect":
        await stop_login(user_id)
        await stop_worker(user_id)

        execute(
            "UPDATE users SET session = NULL WHERE telegram_id = ?",
            (user_id,),
        )

        await query.message.reply_text(
            "Аккаунт отключён, сохранённая сессия удалена из базы.\n\n"
            "Для полного отзыва доступа завершите сессию "
            "в Telegram: Настройки → Устройства."
        )

    elif action == "admin" and user_id == ADMIN_ID:
        await admin_list(query.message)


# ============================================================
# Текстовые сообщения
# ============================================================

def normalize_channel(text):
    value = text.strip()

    if value.startswith("https://t.me/"):
        value = "@" + value.removeprefix(
            "https://t.me/"
        ).strip("/")

    if not re.fullmatch(
        r"@[A-Za-z][A-Za-z0-9_]{3,31}",
        value,
    ):
        return None

    return value


def normalize_target(text):
    value = text.strip().lstrip("@").lower()

    if not re.fullmatch(
        r"[a-z][a-z0-9_]{3,30}[a-z0-9]",
        value,
    ):
        return None

    return value


async def handle_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    user_id = update.effective_user.id
    text = update.message.text.strip()
    state = context.user_data.get("state")
    row = get_user(user_id)

    if user_id != ADMIN_ID and row and row["blocked"]:
        context.user_data.clear()

        await update.message.reply_text(
            "Ваш доступ заблокирован администратором."
        )
        return

    if state == "password":
        await delete_message(update.message)

        attempts, blocked_until = password_attempts.get(
            user_id,
            (0, 0),
        )

        if time.time() < blocked_until:
            await update.message.reply_text(
                "Слишком много попыток. Попробуйте позже."
            )
            return

        if not secrets.compare_digest(
            text.encode("utf-8"),
            ACCESS_PASSWORD.encode("utf-8"),
        ):
            attempts += 1

            if attempts >= 5:
                password_attempts[user_id] = (
                    0,
                    time.time() + 300,
                )

                await update.message.reply_text(
                    "Неверный пароль. Повторите через 5 минут."
                )
            else:
                password_attempts[user_id] = (attempts, 0)
                await update.message.reply_text("Неверный пароль.")

            return

        password_attempts.pop(user_id, None)
        register_user(update.effective_user)

        execute(
            "UPDATE users SET allowed = 1 WHERE telegram_id = ?",
            (user_id,),
        )

        context.user_data.clear()
        await show_menu(update.message, user_id, INSTRUCTIONS)
        return

    if not is_allowed(user_id):
        await update.message.reply_text(
            "Для входа отправьте /start."
        )
        return

    if not state:
        await show_menu(update.message, user_id)
        return

    if state == "profile_target":
        target = normalize_target(text)

        if not target:
            await update.message.reply_text(
                "Неверный формат username. Отправьте имя ещё раз."
            )
            return

        execute(
            """
            INSERT INTO profile_targets (
                telegram_id, target, active, priority
            )
            VALUES (?, ?, 1, 0)
            ON CONFLICT(telegram_id) DO UPDATE SET
                target = excluded.target,
                active = 1,
                priority = 0
            """,
            (user_id, target),
        )

        context.user_data.clear()
        await start_worker(context.application, user_id)

        await show_menu(
            update.message,
            user_id,
            (
                f"✅ Цель профиля: @{target}.\n"
                "Чтобы её проверять, выберите режим "
                "«Профиль» или «Вместе»."
            ),
        )

    elif state == "add_channel":
        channel = normalize_channel(text)

        if not channel:
            await update.message.reply_text(
                "Отправьте публичный username канала, "
                "например @my_channel."
            )
            return

        context.user_data["channel"] = channel
        context.user_data["state"] = "add_target"

        await update.message.reply_text(
            "Отправьте username, который хотите назначить каналу.\n"
            "Например: promen\n\n"
            "Отмена: /cancel"
        )

    elif state == "add_target":
        target = normalize_target(text)

        if not target:
            await update.message.reply_text(
                "Неверный формат username. Отправьте имя ещё раз."
            )
            return

        channel_label = context.user_data.get("channel")
        row = get_user(user_id)

        if not channel_label or not row or not row["session"]:
            context.user_data.clear()

            await show_menu(
                update.message,
                user_id,
                "Начните добавление пары заново.",
            )
            return

        if len(get_pairs(user_id)) >= MAX_PAIRS:
            context.user_data.clear()

            await show_menu(
                update.message,
                user_id,
                f"Достигнут лимит: {MAX_PAIRS} пар.",
            )
            return

        remaining = row["flood_until"] - time.time()

        if remaining > 0:
            await update.message.reply_text(
                f"Telegram установил паузу. Повторите примерно "
                f"через {int(remaining) + 1} сек."
            )
            return

        # На время разрешения канала останавливаем мониторинг,
        # чтобы не использовать одну сессию двумя клиентами.
        await stop_worker(user_id)

        client = make_client(row["session"])
        saved = False

        try:
            await client.connect()

            if not await client.is_user_authorized():
                await update.message.reply_text(
                    "Сессия недействительна. Подключите аккаунт заново."
                )
                return

            entity = await client.get_entity(channel_label)

            if (
                not isinstance(entity, types.Channel)
                or entity.access_hash is None
            ):
                await update.message.reply_text(
                    "Не удалось получить данные канала."
                )
                return

            execute(
                """
                INSERT INTO pairs (
                    telegram_id,
                    channel_label,
                    channel_id,
                    channel_hash,
                    target
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    channel_label,
                    entity.id,
                    entity.access_hash,
                    target,
                ),
            )

            saved = True
            context.user_data.clear()

        except sqlite3.IntegrityError:
            await update.message.reply_text(
                "Этот канал или username уже есть в ваших парах. "
                "Сначала удалите старую пару."
            )

        except errors.FloodWaitError as exc:
            new_delay = record_flood(user_id, exc.seconds)

            await update.message.reply_text(
                f"Telegram установил паузу на {exc.seconds + 5} сек.\n"
                f"Интервал проверок увеличен до {new_delay:.0f} сек."
            )

        except (ValueError, errors.RPCError):
            await update.message.reply_text(
                "Не удалось найти канал. Проверьте его username "
                "и доступ подключённого аккаунта."
            )

        except Exception:
            log.exception("Ошибка добавления пары user=%s", user_id)

            await update.message.reply_text(
                "Ошибка при добавлении пары. Проверьте логи хостинга."
            )

        finally:
            await client.disconnect()
            await start_worker(context.application, user_id)

        if saved:
            await show_menu(
                update.message,
                user_id,
                (
                    f"✅ Пара добавлена: {channel_label} → @{target}.\n"
                    "Для проверки выберите режим «Каналы» или «Вместе»."
                ),
            )

    elif state == "remove":
        if text.lower() == "profile":
            cursor = execute(
                """
                DELETE FROM profile_targets
                WHERE telegram_id = ?
                """,
                (user_id,),
            )
        elif text.isdigit():
            cursor = execute(
                """
                DELETE FROM pairs
                WHERE id = ? AND telegram_id = ?
                """,
                (int(text), user_id),
            )
        else:
            await update.message.reply_text(
                "Отправьте profile или числовой номер пары."
            )
            return

        context.user_data.clear()

        await show_menu(
            update.message,
            user_id,
            "✅ Цель удалена." if cursor.rowcount else "Цель не найдена.",
        )

    elif state == "priority":
        parts = text.lower().split()

        if (
            len(parts) != 2
            or parts[1] not in ("high", "normal")
        ):
            await update.message.reply_text(
                "Формат: profile high или 12 normal"
            )
            return

        value = 1 if parts[1] == "high" else 0

        if parts[0] == "profile":
            cursor = execute(
                """
                UPDATE profile_targets
                SET priority = ?
                WHERE telegram_id = ?
                """,
                (value, user_id),
            )
        elif parts[0].isdigit():
            cursor = execute(
                """
                UPDATE pairs
                SET priority = ?
                WHERE id = ? AND telegram_id = ?
                """,
                (value, int(parts[0]), user_id),
            )
        else:
            await update.message.reply_text(
                "Укажите profile или числовой номер пары."
            )
            return

        if not cursor.rowcount:
            await update.message.reply_text("Цель не найдена.")
            return

        context.user_data.clear()

        await show_menu(
            update.message,
            user_id,
            (
                "✅ Приоритет обновлён: "
                + ("высокий." if value else "обычный.")
            ),
        )


# ============================================================
# Запуск
# ============================================================

async def post_init(application):
    rows = db.execute(
        """
        SELECT telegram_id
        FROM users
        WHERE allowed = 1
          AND blocked = 0
          AND session IS NOT NULL
        """
    ).fetchall()

    for row in rows:
        await start_worker(application, row["telegram_id"])

    log.warning("Восстановлено задач: %s", len(rows))


async def post_shutdown(application):
    for user_id in list(login_tasks):
        await stop_login(user_id)

    for user_id in list(workers):
        await stop_worker(user_id)

    db.close()


def main():
    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    private = filters.ChatType.PRIVATE

    application.add_handler(
        CommandHandler("start", start, filters=private)
    )
    application.add_handler(
        CommandHandler("cancel", cancel, filters=private)
    )
    application.add_handler(
        CommandHandler("block", block, filters=private)
    )
    application.add_handler(
        CommandHandler("unblock", unblock, filters=private)
    )
    application.add_handler(CallbackQueryHandler(button))
    application.add_handler(
        MessageHandler(
            private & filters.TEXT & ~filters.COMMAND,
            handle_text,
        )
    )

    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
