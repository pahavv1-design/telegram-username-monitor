import asyncio
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State

from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.channels import CreateChannelRequest

from config import BOT_TOKEN, API_ID, API_HASH, ADMIN_ID, ACCESS_PASSWORD
import database
import sniper

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

class AuthState(StatesGroup):
    password = State()

class AccountLinkState(StatesGroup):
    phone = State()
    code = State()
    password_2fa = State()

class SniperTargetState(StatesGroup):
    usernames = State()
    mode = State()
    account_id = State()

class MonitorOnlyState(StatesGroup):
    usernames = State()

temp_sessions = {}

def main_kb(user_id: int):
    kb = [
        [InlineKeyboardButton(text="🎯 Мои цели (Радар)", callback_data="my_targets")],
        [InlineKeyboardButton(text="⚡ Автозахват (Снайпер)", callback_data="set_sniper_target")],
        [InlineKeyboardButton(text="👁 Только мониторинг (Оповещение)", callback_data="add_monitor_only")],
        [InlineKeyboardButton(text="📱 Мои аккаунты (Проверка КД)", callback_data="my_accounts"),
         InlineKeyboardButton(text="➕ Подключить акк", callback_data="add_account")],
        [InlineKeyboardButton(text="📖 Инструкция", callback_data="instructions")]
    ]
    if user_id == ADMIN_ID:
        kb.append([InlineKeyboardButton(text="👑 Админ Панель", callback_data="admin_panel")])
    return InlineKeyboardMarkup(inline_keyboard=kb)

@dp.message(CommandStart())
async def start_handler(msg: Message, state: FSMContext):
    user = await database.get_user(msg.from_user.id)
    is_admin = (msg.from_user.id == ADMIN_ID)
    
    if not user:
        await database.add_or_update_user(msg.from_user.id, msg.from_user.username or "", is_authorized=is_admin)
        user = await database.get_user(msg.from_user.id)

    if not user["is_authorized"] and not is_admin:
        await msg.answer("🔒 Введите пароль для доступа к снайперу:")
        await state.set_state(AuthState.password)
        return

    await msg.answer(
        "⚡ **Telegram Sniper v4.0 (Zero-Flood Edition)**\n"
        "Сессии изолированы от проверок, КД при мониторинге исключено.",
        reply_markup=main_kb(msg.from_user.id),
        parse_mode="Markdown"
    )

@dp.message(AuthState.password)
async def check_password(msg: Message, state: FSMContext):
    if msg.text.strip() == ACCESS_PASSWORD:
        await database.authorize_user(msg.from_user.id)
        await state.clear()
        await msg.answer("✅ Доступ открыт!", reply_markup=main_kb(msg.from_user.id))
    else:
        await msg.answer("❌ Неверный пароль. Попробуйте еще раз:")

# --- МОНИТОРИНГ ---
@dp.callback_query(F.data == "add_monitor_only")
async def monitor_only_start(call: CallbackQuery, state: FSMContext):
    await call.message.edit_text(
        "👁 **Режим чистого мониторинга**\n\n"
        "Отправьте юзернейм или список юзернеймов (через пробел или запятую):\n"
        "Бот пришлет оповещение сразу при освобождении.",
        parse_mode="Markdown"
    )
    await state.set_state(MonitorOnlyState.usernames)

@dp.message(MonitorOnlyState.usernames)
async def monitor_only_process(msg: Message, state: FSMContext):
    raw = msg.text.replace("@", "").replace(",", " ")
    usernames = [u.strip().lower() for u in raw.split() if u.strip()]
    if not usernames:
        return await msg.answer("Введите хотя бы 1 юзернейм:")

    for u in usernames:
        await database.add_target(msg.from_user.id, None, u, "notify_only", None)

    await state.clear()
    await msg.answer(
        f"✅ Добавлено на радар: **{len(usernames)} шт.**\n"
        f"Список: `{', '.join(usernames)}`",
        reply_markup=main_kb(msg.from_user.id),
        parse_mode="Markdown"
    )

# --- АВТОЗАХВАТ ---
@dp.callback_query(F.data == "set_sniper_target")
async def sniper_target_start(call: CallbackQuery, state: FSMContext):
    accounts = await database.get_user_accounts(call.from_user.id)
    if not accounts:
        return await call.answer("Сначала подключите чистый аккаунт!", show_alert=True)

    await call.message.edit_text(
        "⚡ **Настройка Автоперехвата**\n\n"
        "Введите юзернейм(ы) для захвата (через запятую или пробел):",
        parse_mode="Markdown"
    )
    await state.set_state(SniperTargetState.usernames)

@dp.message(SniperTargetState.usernames)
async def sniper_target_usernames(msg: Message, state: FSMContext):
    raw = msg.text.replace("@", "").replace(",", " ")
    usernames = [u.strip().lower() for u in raw.split() if u.strip()]
    if not usernames:
        return await msg.answer("Введите юзернейм:")

    await state.update_data(usernames=usernames)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 На канал (Надежно, без лимитов)", callback_data="snipmode_channel")],
        [InlineKeyboardButton(text="👤 На профиль", callback_data="snipmode_profile")]
    ])
    await msg.answer("Куда занять при дропе?", reply_markup=kb)
    await state.set_state(SniperTargetState.mode)

@dp.callback_query(F.data.startswith("snipmode_"))
async def sniper_target_mode(call: CallbackQuery, state: FSMContext):
    mode = "channel" if call.data == "snipmode_channel" else "profile"
    await state.update_data(mode=mode)
    
    accounts = await database.get_user_accounts(call.from_user.id)
    kb = [[InlineKeyboardButton(text=f"📱 {acc['phone']}", callback_data=f"snipacc_{acc['id']}")] for acc in accounts]
    
    await call.message.edit_text("Выберите аккаунт для выстрела:", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))
    await state.set_state(SniperTargetState.account_id)

@dp.callback_query(F.data.startswith("snipacc_"))
async def sniper_target_finish(call: CallbackQuery, state: FSMContext):
    account_id = int(call.data.split("_")[1])
    data = await state.get_data()
    usernames = data["usernames"]
    mode = data["mode"]

    accounts = await database.get_user_accounts(call.from_user.id)
    acc = next(a for a in accounts if a["id"] == account_id)

    added = 0
    for u in usernames:
        channel_id = None
        if mode == "channel":
            client = await sniper.get_client(acc["session_string"])
            try:
                created = await client(CreateChannelRequest(title=f"Reserved @{u}", about="Auto-claim"))
                channel_id = created.chats[0].id
            except Exception as e:
                await state.clear()
                return await call.message.edit_text(
                    f"❌ Не удалось создать канал: {e}\nВозможно, на аккаунте еще висит FloodWait.",
                    reply_markup=main_kb(call.from_user.id)
                )
        
        await database.add_target(call.from_user.id, account_id, u, mode, channel_id)
        added += 1

    await state.clear()
    await call.message.edit_text(
        f"🎯 Успешно поставлено на захват: **{added} юз.**\n"
        f"Режим: `{mode}`\n\n"
        f"Аккаунт спит и ждет момента дропа. КД исключено!",
        reply_markup=main_kb(call.from_user.id),
        parse_mode="Markdown"
    )

# --- ПРОВЕРКА АККАУНТОВ И КД ---
@dp.callback_query(F.data == "my_accounts")
async def list_my_accounts(call: CallbackQuery):
    accounts = await database.get_user_accounts(call.from_user.id)
    if not accounts:
        return await call.message.edit_text(
            "Нет подключенных аккаунтов.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="➕ Подключить аккаунт", callback_data="add_account")],
                [InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")]
            ])
        )

    await call.message.edit_text("⏳ Опрашиваем статус ваших аккаунтов на серверах Telegram...")
    
    text = "📱 **Ваши аккаунты:**\n\n"
    buttons = []
    for acc in accounts:
        is_ready, status_msg = await sniper.check_account_health(acc["session_string"])
        text += f"• `{acc['phone']}`\n  Статус: **{status_msg}**\n\n"
        buttons.append([InlineKeyboardButton(text=f"🗑 Удалить {acc['phone']}", callback_data=f"delacc_{acc['id']}")])

    buttons.append([InlineKeyboardButton(text="➕ Подключить еще", callback_data="add_account")])
    buttons.append([InlineKeyboardButton(text="◀️ Назад в меню", callback_data="back_main")])
    await call.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons), parse_mode="Markdown")

@dp.callback_query(F.data.startswith("delacc_"))
async def del_acc(call: CallbackQuery):
    acc_id = int(call.data.split("_")[1])
    await database.delete_account(acc_id, call.from_user.id)
    await call.answer("Аккаунт удален!", show_alert=True)
    await list_my_accounts(call)

# --- РАДАР ---
@dp.callback_query(F.data == "my_targets")
async def list_targets(call: CallbackQuery):
    targets = await database.get_user_targets(call.from_user.id)
    if not targets:
        return await call.message.edit_text(
            "📡 На радаре пусто.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⚡ Добавить цель", callback_data="set_sniper_target")],
                [InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")]
            ])
        )

    text = "📡 **ЦЕЛИ НА РАДАРЕ:**\n\n"
    buttons = []
    for t in targets:
        if t["status"] == "monitoring":
            st = "🟢 В слежке"
        elif t["status"] == "claimed":
            st = "🏆 Перехвачен!"
        elif t["status"] == "notified":
            st = "🔔 Освободился (Оповещен)"
        else:
            st = f"🔴 Остановлен ({t['error_info']})"

        type_text = "👁 Монитор" if t["mode"] == "notify_only" else f"⚡ Снайпер ({t['mode']})"
        text += f"• `@{t['target_username']}` | {type_text}\n  Статус: **{st}**\n"
        buttons.append([InlineKeyboardButton(text=f"🗑 Убрать @{t['target_username']}", callback_data=f"deltarget_{t['id']}")])

    buttons.append([InlineKeyboardButton(text="◀️ Главное меню", callback_data="back_main")])
    await call.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons), parse_mode="Markdown")

@dp.callback_query(F.data.startswith("deltarget_"))
async def del_target_cb(call: CallbackQuery):
    t_id = int(call.data.split("_")[1])
    await database.delete_target(t_id, call.from_user.id)
    await call.answer("Цель снята!", show_alert=True)
    await list_targets(call)

# --- ПРИВЯЗКА АККАУНТА ---
@dp.callback_query(F.data == "add_account")
async def add_acc_start(call: CallbackQuery, state: FSMContext):
    await call.message.edit_text("Введите номер телефона (+79991234567):")
    await state.set_state(AccountLinkState.phone)

@dp.message(AccountLinkState.phone)
async def process_phone(msg: Message, state: FSMContext):
    phone = msg.text.strip().replace(" ", "")
    client = TelegramClient(StringSession(), API_ID, API_HASH)
    await client.connect()
    try:
        code_hash = await client.send_code_request(phone)
        temp_sessions[msg.from_user.id] = {"client": client, "phone": phone, "phone_code_hash": code_hash.phone_code_hash}
        await state.set_state(AccountLinkState.code)
        await msg.answer("Введите код **через пробелы** (например `1 2 3 4 5`):", parse_mode="Markdown")
    except Exception as e:
        await client.disconnect()
        await state.clear()
        await msg.answer(f"Ошибка: {e}", reply_markup=main_kb(msg.from_user.id))

@dp.message(AccountLinkState.code)
async def process_code(msg: Message, state: FSMContext):
    data = temp_sessions.get(msg.from_user.id)
    if not data:
        await state.clear()
        return await msg.answer("Сессия истекла.", reply_markup=main_kb(msg.from_user.id))
    client: TelegramClient = data["client"]
    code = msg.text.replace(" ", "").strip()
    try:
        await client.sign_in(phone=data["phone"], code=code, phone_code_hash=data["phone_code_hash"])
        session_str = client.session.save()
        await database.save_account(msg.from_user.id, data["phone"], session_str)
        del temp_sessions[msg.from_user.id]
        await state.clear()
        await msg.answer("✅ Аккаунт подключен! Он находится в режиме тишины.", reply_markup=main_kb(msg.from_user.id))
    except Exception as e:
        if "SessionPasswordNeededError" in str(type(e)):
            await state.set_state(AccountLinkState.password_2fa)
            await msg.answer("🔐 Введите 2FA пароль:")
        else:
            await client.disconnect()
            await state.clear()
            await msg.answer(f"Ошибка входа: {e}", reply_markup=main_kb(msg.from_user.id))

@dp.message(AccountLinkState.password_2fa)
async def process_2fa(msg: Message, state: FSMContext):
    data = temp_sessions.get(msg.from_user.id)
    client: TelegramClient = data["client"]
    try:
        await client.sign_in(password=msg.text.strip())
        session_str = client.session.save()
        await database.save_account(msg.from_user.id, data["phone"], session_str)
        del temp_sessions[msg.from_user.id]
        await state.clear()
        await msg.answer("✅ Аккаунт с 2FA подключен!", reply_markup=main_kb(msg.from_user.id))
    except Exception as e:
        await msg.answer(f"Ошибка 2FA: {e}")

@dp.callback_query(F.data == "instructions")
async def show_instructions(call: CallbackQuery):
    text = (
        "📖 **Архитектура Zero-Flood**\n\n"
        "1. Аккаунты больше не опрашивают Telegram и **не ловят FloodWait**.\n"
        "2. Мониторинг происходит через HTTP-запросы.\n"
        "3. При дропе аккаунт делает ровно 1 моментальный выстрел.\n"
        "4. Чтобы проверить, снялся ли старый бан с ваших номеров, перейдите в **«📱 Мои аккаунты»**."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")]])
    await call.message.edit_text(text, reply_markup=kb, parse_mode="Markdown")

@dp.callback_query(F.data == "back_main")
async def back_main(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.edit_text("Главное меню:", reply_markup=main_kb(call.from_user.id))

@dp.callback_query(F.data == "admin_panel")
async def admin_panel(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return await call.answer("Отказано!", show_alert=True)
    total = await database.get_all_users_count()
    auth = await database.get_authorized_users_count()
    await call.message.edit_text(
        f"👑 **Админ-Панель:**\n👥 Всего: `{total}`\n🔓 Авторизовано: `{auth}`",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")]]),
        parse_mode="Markdown"
    )

async def main():
    await database.init_db()
    asyncio.create_task(sniper.sniper_engine(bot))
    print("Zero-Flood Sniper запущен.")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
