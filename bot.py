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

log = logging.getLogger("username-monitor")

# Не выводим в лог HTTP-запросы к Bot API с токеном в URL.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

BOT_TOKEN = os.environ["BOT_TOKEN"]
ACCESS_PASSWORD = os.environ["ACCESS_PASSWORD"]
ADMIN_ID = int(os.environ["ADMIN_ID"])

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]

DB_PATH = os.getenv("DB_PATH", "/data/pairs.db")

# Минимальная пауза между проверками.
BASE_DELAY = max(5.0, float(os.getenv("BASE_DELAY", "15")))

# Максимум адаптивного интервала.
MAX_DELAY = max(BASE_DELAY, float(os.getenv("MAX_DELAY", "300")))

MAX_PAIRS = max(
    1,
    min(100, int(os.getenv("MAX_PAIRS", "20"))),
)

# После такого времени без FloodWait интервал осторожно снижается.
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
    """
)

# Миграция базы предыдущей версии с парами.
user_columns = {
    row["name"]
    for row in db.execute("PRAGMA table_info(users)").fetchall()
}

if "adaptive_delay" not in user_columns:
    db.execute(
        "ALTER TABLE users ADD COLUMN adaptive_delay REAL"
    )

if "stable_since" not in user_columns:
    db.execute(
        "ALTER TABLE users "
        "ADD COLUMN stable_since INTEGER NOT NULL DEFAULT 0"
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


def register_user(user):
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
            int(time.time()),
            int(time.time()),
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


def get_pairs(user_id, active_only=False):
    sql = "SELECT * FROM pairs WHERE telegram_id = ?"

    if active_only:
        sql += " AND active = 1"

    sql += " ORDER BY id"

    return db.execute(sql, (user_id,)).fetchall()


def current_delay(row):
    value = row["adaptive_delay"]

    if value is None:
        return BASE_DELAY

    return max(BASE_DELAY, min(MAX_DELAY, float(value)))


def record_flood(user_id, seconds):
    """
    Сохраняем обязательную паузу Telegram и увеличиваем
    интервал последующих проверок.
    """
    row = get_user(user_id)

    if not row:
        return 0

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
        (
            until,
            new_delay,
            until,
            user_id,
        ),
    )

    return new_delay


def maybe_reduce_delay(user_id):
    """
    Раз в сутки стабильной работы снижаем интервал на 10%,
    но не ниже BASE_DELAY.
    """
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
        (
            new_delay,
            now,
            user_id,
        ),
    )


def make_client(session=""):
    return TelegramClient(
        StringSession(session),
        API_ID,
        API_HASH,
        flood_sleep_threshold=0,
    )


# ============================================================
# Задачи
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
        log.exception(
            "Ошибка остановки задачи пользователя %s",
            user_id,
        )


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
        log.warning(
            "Не удалось отправить сообщение пользователю %s",
            user_id,
        )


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
                "📱 Подключить аккаунт",
                callback_data="account",
            ),
            InlineKeyboardButton(
                "➕ Добавить пару",
                callback_data="add",
            ),
        ],
        [
            InlineKeyboardButton(
                "📋 Мои пары",
                callback_data="list",
            ),
            InlineKeyboardButton(
                "⭐ Приоритет",
                callback_data="priority",
            ),
        ],
        [
            InlineKeyboardButton(
                "➖ Удалить пару",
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


async def show_menu(message, user_id, text="Главное меню:"):
    await message.reply_text(
        text,
        reply_markup=keyboard(user_id),
    )


INSTRUCTIONS = (
    "✅ 1Доступ открыт!\n\n"
    "Как начать:\n\n"
    "1. Нажмите «📱 Подключить аккаунт».\n"
    "2. В Telegram откройте Настройки → Устройства → "
    "Подключить устройство и отсканируйте QR-код.\n"
    "3. Нажмите «➕ Добавить пару».\n"
    "4. Укажите текущий публичный username своего канала.\n"
    "5. Укажите username, который хотите назначить каналу.\n"
    "6. При необходимости настройте приоритет пары.\n\n"
    "⚠️ При успехе текущий основной username канала будет заменён.\n\n"
    "🔐 Сессия аккаунта хранится на хостинге бота. "
    "Подключайте аккаунт, только если доверяете владельцу "
    "бота и хостинга.\n\n"
    "Если Telegram запросит пароль двухэтапной защиты, "
    "эта версия не завершит подключение."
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

            # Обязательная пауза Telegram сохраняется в базе.
            remaining = row["flood_until"] - time.time()

            if remaining > 0:
                await asyncio.sleep(remaining)
                continue

            pairs = get_pairs(user_id, active_only=True)

            if not pairs:
                schedule.clear()
                await asyncio.sleep(10)
                continue

            active_ids = {pair["id"] for pair in pairs}

            schedule = {
                pair_id: value
                for pair_id, value in schedule.items()
                if pair_id in active_ids
            }

            baseline = min(schedule.values(), default=0.0)

            for pair in pairs:
                schedule.setdefault(pair["id"], baseline)

            pair = min(
                pairs,
                key=lambda item: (
                    schedule[item["id"]],
                    item["id"],
                ),
            )

            # Высокий приоритет получает примерно вдвое
            # больше проверок, чем обычный.
            schedule[pair["id"]] += (
                0.5 if pair["priority"] else 1.0
            )

            channel = types.InputChannel(
                channel_id=pair["channel_id"],
                access_hash=pair["channel_hash"],
            )

            try:
                available = await client(
                    functions.channels.CheckUsernameRequest(
                        channel=channel,
                        username=pair["target"],
                    )
                )

                if available:
                    # Проверяем, что пользователь не удалил пару,
                    # пока выполнялся запрос.
                    current = db.execute(
                        """
                        SELECT * FROM pairs
                        WHERE id = ?
                          AND telegram_id = ?
                          AND active = 1
                        """,
                        (pair["id"], user_id),
                    ).fetchone()

                    if current and is_allowed(user_id):
                        await client(
                            functions.channels.UpdateUsernameRequest(
                                channel=channel,
                                username=pair["target"],
                            )
                        )

                        execute(
                            """
                            UPDATE pairs
                            SET active = 0,
                                channel_label = ?
                            WHERE id = ?
                            """,
                            (
                                "@" + pair["target"],
                                pair["id"],
                            ),
                        )

                        await notify(
                            application,
                            user_id,
                            (
                                f"✅ @{pair['target']} назначен каналу "
                                f"{pair['channel_label']}.\n\n"
                                "Эта пара остановлена. Остальные активные "
                                "пары продолжат проверяться."
                            ),
                        )

                maybe_reduce_delay(user_id)

                row = get_user(user_id)
                await asyncio.sleep(current_delay(row))

            except errors.FloodWaitError as exc:
                new_delay = record_flood(user_id, exc.seconds)

                await notify(
                    application,
                    user_id,
                    (
                        "⏳ Telegram ограничил частоту запросов.\n"
                        f"Обязательная пауза: {exc.seconds + 5} сек.\n"
                        f"Новый интервал проверок после паузы: "
                        f"{new_delay:.0f} сек.\n\n"
                        "Мониторинг продолжится автоматически."
                    ),
                )

            except errors.UsernameOccupiedError:
                row = get_user(user_id)
                await asyncio.sleep(current_delay(row))

            except (
                errors.UsernameInvalidError,
                errors.UsernameNotModifiedError,
            ) as exc:
                execute(
                    "UPDATE pairs SET active = 0 WHERE id = ?",
                    (pair["id"],),
                )

                await notify(
                    application,
                    user_id,
                    (
                        f"⚠️ Пара #{pair['id']} остановлена: "
                        f"{type(exc).__name__}."
                    ),
                )

                row = get_user(user_id)
                await asyncio.sleep(current_delay(row))

            except (
                errors.ChatAdminRequiredError,
                errors.ChannelPrivateError,
                errors.ChannelsAdminPublicTooMuchError,
            ) as exc:
                execute(
                    "UPDATE pairs SET active = 0 WHERE id = ?",
                    (pair["id"],),
                )

                await notify(
                    application,
                    user_id,
                    (
                        f"❌ Пара #{pair['id']} остановлена: "
                        f"{type(exc).__name__}.\n"
                        "Проверьте права аккаунта и ограничения Telegram."
                    ),
                )

                row = get_user(user_id)
                await asyncio.sleep(current_delay(row))

            except errors.RPCError as exc:
                log.warning(
                    "Telegram RPC error: user=%s pair=%s error=%s",
                    user_id,
                    pair["id"],
                    type(exc).__name__,
                )

                row = get_user(user_id)
                await asyncio.sleep(max(30, current_delay(row)))

            except (OSError, ConnectionError):
                log.warning("Ошибка сети пользователя %s", user_id)
                await asyncio.sleep(60)

    except asyncio.CancelledError:
        raise

    except Exception:
        log.exception(
            "Мониторинг остановлен пользователя %s",
            user_id,
        )

        await notify(
            application,
            user_id,
            (
                "⚠️ Мониторинг остановился из-за ошибки. "
                "Проверьте логи хостинга."
            ),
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
            await asyncio.wait_for(
                qr_login.wait(),
                timeout=90,
            )

        except errors.SessionPasswordNeededError:
            await notify(
                application,
                user_id,
                (
                    "🔐 Telegram запросил пароль двухэтапной защиты. "
                    "Эта версия бота не принимает его, поэтому "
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
                (
                    "Этот Telegram-аккаунт уже подключён "
                    "другим пользователем бота."
                ),
            )
            return

        old = get_user(user_id)

        if old and old["account_id"] and old["account_id"] != me.id:
            execute(
                "DELETE FROM pairs WHERE telegram_id = ?",
                (user_id,),
            )

        execute(
            """
            UPDATE users
            SET session = ?,
                account_id = ?
            WHERE telegram_id = ?
            """,
            (
                client.session.save(),
                me.id,
                user_id,
            ),
        )

        await notify(
            application,
            user_id,
            "✅ Аккаунт подключён. Теперь добавьте пару в меню.",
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
        # Не выводим QR-код и строку сессии в логи.
        log.warning("Ошибка QR-входа пользователя %s", user_id)

        await notify(
            application,
            user_id,
            (
                "❌ Не удалось подключить аккаунт. "
                "Проверьте настройки API на хостинге "
                "и попробуйте позже."
            ),
        )

    finally:
        if qr_message:
            try:
                await qr_message.delete()
            except Exception:
                pass

        await client.disconnect()

        # При успешном повторном подключении старые пары продолжат работу.
        # Если вход не завершился, прежняя сохранённая сессия тоже
        # сможет продолжить мониторинг.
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

        await show_menu(
            update.message,
            user_id,
            "Действие отменено.",
        )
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
        SET blocked = 1,
            allowed = 0,
            session = NULL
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

    user_id = query.from_user.id

    # Не обслуживаем кнопки в группах.
    if query.message.chat.type != "private":
        return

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
            "Создаю QR-код. Текущий мониторинг временно остановлен."
        )

        login_tasks[user_id] = asyncio.create_task(
            login_by_qr(context.application, user_id)
        )

    elif action == "add":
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
            "Канал должен принадлежать вам или управляться "
            "подключённым аккаунтом.\n\n"
            "Его текущий основной username будет заменён "
            "при успешном перехвате.\n\n"
            "Отмена: /cancel"
        )

    elif action == "list":
        pairs = get_pairs(user_id)

        if not pairs:
            await query.message.reply_text("Список пар пуст.")
            return

        lines = ["📋 Ваши пары:\n"]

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
            await query.message.reply_text(
                text[pos:pos + 4000]
            )

    elif action == "priority":
        context.user_data["state"] = "priority"

        await query.message.reply_text(
            "⭐ Отправьте номер пары и приоритет:\n\n"
            "12 high — высокий\n"
            "12 normal — обычный\n\n"
            "Номер пары виден в разделе «Мои пары».\n"
            "Отмена: /cancel"
        )

    elif action == "remove":
        context.user_data["state"] = "remove"

        await query.message.reply_text(
            "➖ Отправьте номер пары из раздела «Мои пары».\n"
            "Отмена: /cancel"
        )

    elif action == "status":
        row = get_user(user_id)
        pairs = get_pairs(user_id, active_only=True)

        task = workers.get(user_id)
        running = bool(task and not task.done())

        remaining = max(
            0,
            int(row["flood_until"] - time.time()),
        )

        await query.message.reply_text(
            "📊 Статус\n\n"
            f"Аккаунт: "
            f"{'подключён' if row['session'] else 'не подключён'}\n"
            f"Активных пар: {len(pairs)}\n"
            f"Мониторинг: "
            f"{'работает' if running else 'остановлен'}\n"
            f"Текущий интервал: {current_delay(row):.0f} сек.\n"
            f"Минимальный интервал: {BASE_DELAY:.0f} сек.\n"
            f"Пауза Telegram: ещё {remaining} сек.\n\n"
            "Интервал указан между запросами аккаунта, "
            "а не между проверками одной пары."
        )

    elif action == "disconnect":
        await stop_login(user_id)
        await stop_worker(user_id)

        execute(
            """
            UPDATE users
            SET session = NULL
            WHERE telegram_id = ?
            """,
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

                await update.message.reply_text(
                    "Неверный пароль."
                )

            return

        password_attempts.pop(user_id, None)
        register_user(update.effective_user)

        execute(
            "UPDATE users SET allowed = 1 WHERE telegram_id = ?",
            (user_id,),
        )

        context.user_data.clear()

        await show_menu(
            update.message,
            user_id,
            INSTRUCTIONS,
        )
        return

    if not is_allowed(user_id):
        await update.message.reply_text(
            "Для входа отправьте /start."
        )
        return

    if not state:
        await show_menu(update.message, user_id)
        return

    if state == "add_channel":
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
            "Теперь отправьте username, который хотите "
            "назначить этому каналу.\n\n"
            "Например: promen\n"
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

        # Останавливаем мониторинг на время использования сессии.
        await stop_worker(user_id)

        client = make_client(row["session"])
        saved = False

        try:
            await client.connect()

            if not await client.is_user_authorized():
                await update.message.reply_text(
                    "Сессия недействительна. "
                    "Подключите аккаунт заново."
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
            log.exception(
                "Ошибка добавления пары пользователя %s",
                user_id,
            )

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
                    "Права на изменение username проверит Telegram "
                    "во время мониторинга."
                ),
            )

    elif state == "remove":
        if not text.isdigit():
            await update.message.reply_text(
                "Отправьте числовой номер пары."
            )
            return

        cursor = execute(
            """
            DELETE FROM pairs
            WHERE id = ? AND telegram_id = ?
            """,
            (
                int(text),
                user_id,
            ),
        )

        context.user_data.clear()

        await show_menu(
            update.message,
            user_id,
            (
                "✅ Пара удалена."
                if cursor.rowcount
                else "Пара не найдена."
            ),
        )

    elif state == "priority":
        parts = text.split()

        if (
            len(parts) != 2
            or not parts[0].isdigit()
            or parts[1].lower() not in ("high", "normal")
        ):
            await update.message.reply_text(
                "Формат: 12 high или 12 normal"
            )
            return

        pair_id = int(parts[0])
        value = parts[1].lower()

        cursor = execute(
            """
            UPDATE pairs
            SET priority = ?
            WHERE id = ? AND telegram_id = ?
            """,
            (
                1 if value == "high" else 0,
                pair_id,
                user_id,
            ),
        )

        if not cursor.rowcount:
            await update.message.reply_text("Пара не найдена.")
            return

        context.user_data.clear()

        await show_menu(
            update.message,
            user_id,
            (
                f"✅ Приоритет пары #{pair_id}: "
                f"{'высокий' if value == 'high' else 'обычный'}."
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

    log.warning(
        "Бот запущен. Восстановлено задач: %s",
        len(rows),
    )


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

    application.add_handler(
        CallbackQueryHandler(button)
    )

    application.add_handler(
        MessageHandler(
            private & filters.TEXT & ~filters.COMMAND,
            handle_text,
        )
    )

    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
