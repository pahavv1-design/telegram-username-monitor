import asyncio
import aiohttp
from telethon import TelegramClient, types
from telethon.sessions import StringSession
from telethon.tl.functions.account import UpdateUsernameRequest
from telethon.tl.functions.channels import UpdateUsernameRequest as ChannelUpdateUsernameRequest
from config import API_ID, API_HASH
import database

def parse_last_seen(status) -> str:
    """Определение онлайна пользователя без ошибок импорта"""
    if isinstance(status, types.UserStatusOnline):
        return "В сети прямо сейчас 🟢"
    elif isinstance(status, types.UserStatusOffline):
        return f"Был в сети: {status.was_online.strftime('%d.%m.%Y %H:%M')} UTC"
    elif isinstance(status, types.UserStatusRecently):
        return "Был недавно (от 1 сек до 2-3 дней)"
    elif isinstance(status, types.UserStatusLastWeek):
        return "Был на этой неделе (от 3 до 7 дней назад)"
    elif isinstance(status, types.UserStatusLastMonth):
        return "Был в этом месяце (от 7 до 30 дней назад)"
    elif isinstance(status, types.UserStatusEmpty):
        return "⚠️ Был очень давно (более месяца назад). Аккаунт заброшен и кандидат на удаление!"
    return "Скрыто настройками приватности"

async def check_username_http(username: str) -> bool:
    """
    Быстрый веб-чекер без обращения к MTProto сессиям.
    Не расходует лимиты Telegram и исключает получение бана/FloodWait.
    """
    url = f"https://t.me/{username}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=2)) as resp:
                text = await resp.text()
                # Если страницы нет или юзернейм свободен
                if "tgme_page_extra" not in text and ("If you have Telegram, you can view and contact" not in text):
                    return True
    except Exception:
        return False
    return False

async def instant_claim(session_string: str, username: str, mode: str, channel_id: int = None) -> bool:
    """Мгновенный запрос на перехват в миллисекунды"""
    client = TelegramClient(StringSession(session_string), API_ID, API_HASH)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            return False

        if mode == "profile":
            await client(UpdateUsernameRequest(username=username))
            return True
        elif mode == "channel" and channel_id:
            await client(ChannelUpdateUsernameRequest(channel=channel_id, username=username))
            return True
    except Exception as e:
        print(f"[Ошибка захвата] {username}: {e}")
        return False
    finally:
        await client.disconnect()
    return False

async def sniper_engine():
    """Фоновый воркер: безопасный веб-мониторинг + мгновенный захват"""
    while True:
        try:
            targets = await database.get_active_targets()
            if not targets:
                await asyncio.sleep(2)
                continue

            for target in targets:
                username = target["target_username"].replace("@", "").strip()
                
                # Проверка без расхода лимитов Telegram
                is_dropped = await check_username_http(username)
                
                if is_dropped:
                    print(f"🔥 Юзернейм @{username} свободен! Мгновенный захват...")
                    success = await instant_claim(
                        session_string=target["session_string"],
                        username=username,
                        mode=target["mode"],
                        channel_id=target["channel_id"]
                    )
                    if success:
                        print(f"✅ УСПЕШНО ЗАХВАЧЕН ЮЗЕРНЕЙМ: @{username}")
                        await database.update_target_status(target["id"], "claimed")
                
                await asyncio.sleep(0.5)
        except Exception as e:
            print(f"[Критическая ошибка цикла]: {e}")
            await asyncio.sleep(2)
