import asyncio
from aiogram import Bot
from telethon import TelegramClient, types, errors
from telethon.sessions import StringSession
from telethon.tl.functions.account import UpdateUsernameRequest, CheckUsernameRequest
from telethon.tl.functions.channels import UpdateUsernameRequest as ChannelUpdateUsernameRequest
from config import API_ID, API_HASH
import database

# Глобальный пул горячих сессий, постоянно держащих открытый TCP-сокет к Telegram
HOT_CLIENTS_POOL = {}

async def get_or_create_client(session_string: str) -> TelegramClient:
    """Возвращает прогретую сессию с мгновенным откликом (без повторных рукопожатий)"""
    if session_string in HOT_CLIENTS_POOL:
        client = HOT_CLIENTS_POOL[session_string]
        if client.is_connected():
            return client
    
    client = TelegramClient(StringSession(session_string), API_ID, API_HASH)
    await client.connect()
    HOT_CLIENTS_POOL[session_string] = client
    return client

def parse_last_seen(status) -> str:
    if isinstance(status, types.UserStatusOnline):
        return "В сети прямо сейчас 🟢"
    elif isinstance(status, types.UserStatusOffline):
        return f"Был в сети: {status.was_online.strftime('%d.%m.%Y %H:%M')} UTC"
    elif isinstance(status, types.UserStatusRecently):
        return "Был недавно (до 3 дней назад)"
    elif isinstance(status, types.UserStatusLastWeek):
        return "На этой неделе (3-7 дней)"
    elif isinstance(status, types.UserStatusLastMonth):
        return "В этом месяце (7-30 дней)"
    elif isinstance(status, types.UserStatusEmpty):
        return "⚠️ Был очень давно (более месяца). Заброшенный аккаунт!"
    return "Скрыто настройками приватности"

async def fast_claim(client: TelegramClient, username: str, mode: str, channel_id: int = None):
    """
    Выстрел на прогретом клиенте. Время реакции — десятки миллисекунд.
    """
    try:
        if mode == "profile":
            await client(UpdateUsernameRequest(username=username))
            return True, "Успешно занято на профиль"
        elif mode == "channel" and channel_id:
            await client(ChannelUpdateUsernameRequest(channel=channel_id, username=username))
            return True, "Успешно занято на канал"
    except errors.FloodWaitError as e:
        return False, f"FloodWait:{e.seconds}"
    except Exception as e:
        return False, str(e)
    return False, "Неизвестная ошибка"

async def sniper_engine(bot: Bot):
    """
    Нетипичный многопоточный скаут:
    - Распределяет проверку по пулу аккаунтов (Round-Robin).
    - Исключает 1-часовой бан, проверяя юз через CheckUsernameRequest.
    - Выполняет захват в ту же миллисекунду без переподключения.
    """
    print("🚀 Высокоскоростной Scout Engine запущен...")
    account_index = 0

    while True:
        try:
            targets = await database.get_active_targets()
            if not targets:
                await asyncio.sleep(1.5)
                continue

            active_accounts = await database.get_all_active_accounts()
            if not active_accounts:
                # Если аккаунтов нет, но стоят задачи на мониторинг
                await asyncio.sleep(2)
                continue

            for target in targets:
                username = target["target_username"].replace("@", "").strip()
                user_id = target["user_id"]
                target_id = target["id"]
                mode = target["mode"]

                # Выбираем следующий аккаунт из пула для распределения нагрузки (0% риска КД)
                scout_account = active_accounts[account_index % len(active_accounts)]
                account_index += 1

                try:
                    scout_client = await get_or_create_client(scout_account["session_string"])
                    if not await scout_client.is_user_authorized():
                        continue

                    # Проверяем доступность юзернейма на уровне Telegram MTProto
                    is_free = await scout_client(CheckUsernameRequest(username=username))

                except errors.FloodWaitError as e:
                    # Если конкретный скаут поймал паузу — он просто пропускается, остальные работают
                    print(f"[Scout Pause] Аккаунт {scout_account['phone']} отдыхает {e.seconds}с")
                    await asyncio.sleep(1)
                    continue
                except Exception as e:
                    continue

                # ЕСЛИ ЮЗЕРНЕЙМ ДЕЙСТВИТЕЛЬНО ОСВОБОДИЛСЯ
                if is_free:
                    print(f"⚡ [ДРОП ОБНАРУЖЕН] Юзернейм @{username} свободен прямо сейчас!")

                    # ВАРИАНТ А: ТОЛЬКО МОНИТОРИНГ (МГНОВЕННЫЙ ПУШ)
                    if mode == "notify_only":
                        await database.update_target_status(target_id, "notified")
                        try:
                            await bot.send_message(
                                chat_id=user_id,
                                text=(
                                    f"🚨 **МОЛНИЕНОСНЫЙ РАДАР: ЮЗ СВОБОДЕН!**\n\n"
                                    f"🎯 **Юзернейм:** `@{username}`\n"
                                    f"⚡ Статус: **СВОБОДЕН В ЭТУ СЕКУНДУ!**\n\n"
                                    f"👉 [Кликните сюда, чтобы занять](https://t.me/{username})"
                                ),
                                parse_mode="Markdown"
                            )
                        except Exception:
                            pass
                        continue

                    # ВАРИАНТ Б: МГНОВЕННЫЙ АВТОЗАХВАТ (ГОРЯЧИЙ СНАЙПЕР)
                    target_session = target["session_string"]
                    if not target_session:
                        await database.update_target_status(target_id, "stopped", "Нет сессии для захвата")
                        continue

                    shooter_client = await get_or_create_client(target_session)
                    success, msg = await fast_claim(
                        client=shooter_client,
                        username=username,
                        mode=mode,
                        channel_id=target["channel_id"]
                    )

                    if success:
                        await database.update_target_status(target_id, "claimed")
                        dest = "👤 Профиль" if mode == "profile" else f"📢 Канал (`{target['channel_id']}`)"
                        try:
                            await bot.send_message(
                                chat_id=user_id,
                                text=(
                                    f"🏆 **ЮЗЕРНЕЙМ ПЕРЕХВАЧЕН МЕНЕЕ ЧЕМ ЗА СЕКУНДУ!**\n\n"
                                    f"🎯 **Юзернейм:** `@{username}`\n"
                                    f"📍 **Куда отправлен:** {dest}\n"
                                    f"📱 **Аккаунт-снайпер:** `{target['phone']}`"
                                ),
                                parse_mode="Markdown"
                            )
                        except Exception:
                            pass
                    else:
                        # При ошибке задача сразу глушится, спама нет
                        await database.update_target_status(target_id, "stopped", msg)
                        try:
                            await bot.send_message(
                                chat_id=user_id,
                                text=f"⚠️ Не удалось захватить `@{username}`: {msg}",
                                parse_mode="Markdown"
                            )
                        except Exception:
                            pass

                # Пауза между ротацией скаутов (0.15 - 0.25 сек для субсекундного мониторинга)
                await asyncio.sleep(0.2)

        except Exception as global_err:
            print(f"[Ошибка главного цикла]: {global_err}")
            await asyncio.sleep(1)
