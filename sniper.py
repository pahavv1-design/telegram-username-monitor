import asyncio
import aiohttp
from aiogram import Bot
from telethon import TelegramClient, types, errors
from telethon.sessions import StringSession
from telethon.tl.functions.account import UpdateUsernameRequest
from telethon.tl.functions.channels import UpdateUsernameRequest as ChannelUpdateUsernameRequest
from config import API_ID, API_HASH
import database

# Глобальный кэш готовых сессий для мгновенного выстрела
READY_CLIENTS = {}

async def get_client(session_string: str) -> TelegramClient:
    """Возвращает готовый прогретый клиент"""
    if session_string in READY_CLIENTS:
        client = READY_CLIENTS[session_string]
        if client.is_connected():
            return client
    
    client = TelegramClient(StringSession(session_string), API_ID, API_HASH)
    await client.connect()
    READY_CLIENTS[session_string] = client
    return client

async def check_account_health(session_string: str):
    """Проверка, свободен ли аккаунт от FloodWait"""
    try:
        client = await get_client(session_string)
        if not await client.is_user_authorized():
            return False, "Сессия не авторизована"
        return True, "🟢 Чист (Готов к перехвату)"
    except errors.FloodWaitError as e:
        return False, f"⏳ КД еще {e.seconds // 60} мин."
    except Exception as e:
        return False, str(e)

async def check_username_dropped(username: str) -> bool:
    """
    Внешний веб-чекер.
    НЕ использует MTProto и НЕ тратит лимиты аккаунтов.
    """
    url = f"https://t.me/{username}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9"
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=2)) as resp:
                if resp.status != 200:
                    return False
                
                text = await resp.text()

                # Если юзернейм существует — на странице ВСЕГДА есть блок с деталями или аватар
                if "tgme_page_extra" in text:
                    return False
                if "tgme_page_photo" in text:
                    return False
                if "tgme_page_context_btn" in text:
                    return False
                
                # Признак того, что юзернейм свободен:
                if f"Telegram: Contact @{username.lower()}" in text or f"@{username.lower()}" in text:
                    if "If you have <strong>Telegram</strong>, you can contact" not in text:
                        return True
                        
    except Exception:
        return False
    return False

async def execute_claim(session_string: str, username: str, mode: str, channel_id: int = None):
    """Единственный мгновенный выстрел при дропе"""
    try:
        client = await get_client(session_string)

        if mode == "channel" and channel_id:
            await client(ChannelUpdateUsernameRequest(channel=channel_id, username=username))
            return True, "Успешно занято на канал"
        else:
            await client(UpdateUsernameRequest(username=username))
            return True, "Успешно занято на профиль"

    except errors.FloodWaitError as e:
        return False, f"FloodWait:{e.seconds}"
    except errors.UsernameOccupiedError:
        return False, "Занят другим пользователем"
    except Exception as e:
        return False, str(e)

async def sniper_engine(bot: Bot):
    """
    Движок:
    - Мониторит через HTTP (аккаунты спят и не ловят КД).
    - При обнаружении дропа делает ОДИН моментальный выстрел.
    """
    print("🚀 Безопасный Sniper Engine запущен. Аккаунты находятся в режиме ожидания.")
    
    while True:
        try:
            targets = await database.get_active_targets()
            if not targets:
                await asyncio.sleep(2)
                continue

            for target in targets:
                username = target["target_username"].replace("@", "").strip()
                user_id = target["user_id"]
                target_id = target["id"]
                mode = target["mode"]

                # Проверка через независимый веб-запрос
                is_free = await check_username_dropped(username)

                if is_free:
                    print(f"⚡ [ДРОП] Юзернейм @{username} свободен! Запуск перехвата...")

                    # 1. Режим чистого оповещения
                    if mode == "notify_only":
                        await database.update_target_status(target_id, "notified")
                        try:
                            await bot.send_message(
                                chat_id=user_id,
                                text=(
                                    f"🚨 **РАДАР: ЮЗЕРНЕЙМ СВОБОДЕН!**\n\n"
                                    f"🎯 **Юз:** `@{username}`\n"
                                    f"⚡ Статус: **СВОБОДЕН ПРЯМО СЕЙЧАС!**\n\n"
                                    f"👉 [Занять вручную в Telegram](https://t.me/{username})"
                                ),
                                parse_mode="Markdown"
                            )
                        except Exception:
                            pass
                        continue

                    # 2. Режим снайпера (Один выстрел)
                    if not target["session_string"]:
                        await database.update_target_status(target_id, "stopped", "Нет сессии")
                        continue

                    success, err_msg = await execute_claim(
                        session_string=target["session_string"],
                        username=username,
                        mode=mode,
                        channel_id=target["channel_id"]
                    )

                    if success:
                        await database.update_target_status(target_id, "claimed")
                        dest = f"📢 Канал (`{target['channel_id']}`)" if mode == "channel" else "👤 Профиль"
                        try:
                            await bot.send_message(
                                chat_id=user_id,
                                text=(
                                    f"🏆 **ЮЗЕРНЕЙМ УСПЕШНО ЗАХВАЧЕН!**\n\n"
                                    f"🎯 **Юз:** `@{username}`\n"
                                    f"📍 **Куда:** {dest}\n"
                                    f"📱 **Аккаунт:** `{target['phone']}`"
                                ),
                                parse_mode="Markdown"
                            )
                        except Exception:
                            pass
                    else:
                        # Фиксируем статус ошибки и останавливаемся (не спамим!)
                        await database.update_target_status(target_id, "stopped", err_msg)
                        
                        sec_info = ""
                        if "FloodWait:" in err_msg:
                            wait_s = int(err_msg.split(":")[1])
                            sec_info = f"\n⏱ Аккаунт в бане еще: {wait_s // 60} мин."

                        try:
                            await bot.send_message(
                                chat_id=user_id,
                                text=(
                                    f"⚠️ **Не удалось захватить @{username}**\n"
                                    f"Причина: `{err_msg}`{sec_info}\n\n"
                                    f"💡 *Если на аккаунте FloodWait, используйте другой (чистый) аккаунт.*"
                                ),
                                parse_mode="Markdown"
                            )
                        except Exception:
                            pass

                # Пауза между проверками целей
                await asyncio.sleep(0.3)

        except Exception as e:
            print(f"[Ошибка цикла]: {e}")
            await asyncio.sleep(2)
