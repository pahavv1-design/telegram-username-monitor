import asyncio
import aiohttp
from telethon import TelegramClient, errors
from telethon.sessions import StringSession
from telethon.tl.functions.account import UpdateUsernameRequest
from telethon.tl.functions.channels import UpdateUsernameRequest as ChannelUpdateUsernameRequest
from telethon.tl.types import (
    UserStatusRecently, UserStatusLastWeek, UserStatusLastMonth,
    UserStatusLongAgo, UserStatusOnline, UserStatusOffline
)
from config import API_ID, API_HASH
import database

def parse_last_seen(status):
    """Анализ даты последнего входа юзера (Пункт 5 прошлого ТЗ)"""
    if isinstance(status, UserStatusOnline):
        return "В сети прямо сейчас"
    elif isinstance(status, UserStatusOffline):
        return f"Был в сети: {status.was_online.strftime('%d.%m.%Y %H:%M')} UTC"
    elif isinstance(status, UserStatusRecently):
        return "Недавно (до 3 дней назад)"
    elif isinstance(status, UserStatusLastWeek):
        return "На этой неделе (3-7 дней)"
    elif isinstance(status, UserStatusLastMonth):
        return "В этом месяце (до 30 дней)"
    elif isinstance(status, UserStatusLongAgo):
        return "⚠️ Очень давно (месяцы назад). Возможно, аккаунт скоро удалится!"
    return "Скрыто настройками приватности"

async def check_username_http(username: str) -> bool:
    """
    Быстрый веб-чекер без обращения к API Telegram (предотвращает FloodWait/КД сессий).
    Возвращает True, если юзернейм свободен.
    """
    url = f"https://t.me/{username}"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=2)) as resp:
                text = await resp.text()
                # Если страница содержит данный маркер, значит аккаунт/канал не существует
                if "tgme_page_extra" not in text and ("If you have Telegram, you can view and contact" not in text):
                    return True
    except Exception:
        return False
    return False

async def instant_claim(session_string: str, username: str, mode: str, channel_id: int = None) -> bool:
    """Мгновенный запрос на перехват через MTProto"""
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
        print(f"[Claim Error] {username}: {e}")
        return False
    finally:
        await client.disconnect()
    return False

async def sniper_engine():
    """Фоновый цикл мониторинга с защитой от банов сессий"""
    while True:
        targets = await database.get_active_targets()
        if not targets:
            await asyncio.sleep(2)
            continue

        for target in targets:
            username = target["target_username"].replace("@", "").strip()
            
            # Шаг 1: Проверка без КД через HTTP
            is_dropped = await check_username_http(username)
            
            if is_dropped:
                print(f"🔥 Юзернейм @{username} свободен! Запуск мгновенного перехвата...")
                success = await instant_claim(
                    session_string=target["session_string"],
                    username=username,
                    mode=target["mode"],
                    channel_id=target["channel_id"]
                )
                if success:
                    print(f"✅ УСПЕШНО ЗАХВАЧЕН: @{username}")
                    await database.update_target_status(target["id"], "claimed")
                else:
                    print(f"❌ Не удалось захватить @{username} (возможно, занял конкурент).")
            
            # Ротация задержки (минимальная пауза против лимитов IP)
            await asyncio.sleep(0.5)
