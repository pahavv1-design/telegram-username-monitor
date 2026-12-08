import asyncio
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State

from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.channels import CreateChannelRequest
from telethon.tl.functions.contacts import ResolveUsernameRequest

from config import BOT_TOKEN, API_ID, API_HASH, ADMIN_ID, ACCESS_PASSWORD
import database
import sniper

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# FSM Состояния
class AuthState(StatesGroup):
    password = State()

class AccountLinkState(StatesGroup):
    phone = State()
    code = State()
    password_2fa = State()

class TargetState(StatesGroup):
    username = State()
    mode = State()
    account_id = State()

class CheckStatusState(StatesGroup):
    username = State()

temp_sessions = {}

# --- КЛАВИАТУРЫ ---
def main_kb(user_id: int):
    kb = [
        [InlineKeyboardButton(text="📱 Мои аккаунты", callback_data="my_accounts")],
        [InlineKeyboardButton(text="➕ Подключить аккаунт", callback_data="add_account")],
        [InlineKeyboardButton(text="🎯 Добавить юзернейм на захват", callback_data="set_target")],
        [InlineKeyboardButton(text="🕵️ Проверить статус юзера", callback_data="check_user")]
    ]
    if user_id == ADMIN_ID:
        kb.append([InlineKeyboardButton(text="👑 Админ Панель", callback_data="admin_panel")])
    return InlineKeyboardMarkup(inline_keyboard=kb)

# --- ПРОВЕРКА ПАРОЛЯ И СТАРТ ---
@dp.message(CommandStart())
async def start_handler(msg: Message, state: FSMContext):
    user = await database.get_user(msg.from_user.id)
    is_admin = (msg.from_user.id == ADMIN_ID)
    
    if not user:
        await database.add_or_update_user(msg.from_user.id, msg.from_user.username or "", is_authorized=is_admin)
        user = await database.get_user(msg.from_user.id)

    if not user["is_authorized"] and not is_admin:
        await msg.answer("🔒 **Доступ закрыт!**\nВведите пароль для использования снайпера:")
        await state.set_state(AuthState.password)
        return

    await msg.answer(
        "⚡ **Sniper Bot готов к перехвату.**\nВыберите действие в меню ниже:",
        reply_markup=main_kb(msg.from_user.id),
        parse_mode="Markdown"
    )

@dp.message(AuthState.password)
async def check_password(msg: Message, state: FSMContext):
    if msg.text.strip() == ACCESS_PASSWORD:
        await database.authorize_user(msg.from_user.id)
        await state.clear()
        await msg.answer("✅ Пароль верный! Добро пожаловать.", reply_markup=main_kb(msg.from_user.id))
    else:
        await msg.answer("❌ Неверный пароль! Попробуйте еще раз:")

# --- АДМИН ПАНЕЛЬ ---
@dp.callback_query(F.data == "admin_panel")
async def admin_panel(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return await call.answer("Отказано в доступе!", show_alert=True)
    
    total = await database.get_all_users_count()
    auth = await database.get_authorized_users_count()
    
    text = (
        f"👑 **Статистика Бота:**\n\n"
        f"👥 Всего запускали: `{total}`\n"
        f"🔓 Авторизовано по паролю: `{auth}`\n"
        f"🔑 Текущий пароль: `{ACCESS_PASSWORD}`"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")]])
    await call.message.edit_text(text, reply_markup=kb, parse_mode="Markdown")

@dp.callback_query(F.data == "back_main")
async def back_main(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.edit_text("Главное меню:", reply_markup=main_kb(call.from_user.id))

# --- МОНИТОРИНГ СВОИХ АККАУНТОВ ---
@dp.callback_query(F.data == "my_accounts")
async def list_my_accounts(call: CallbackQuery):
    accounts = await database.get_user_accounts(call.from_user.id)
    if not accounts:
        return await call.message.edit_text(
            "У вас нет привязанных аккаунтов.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="➕ Подключить аккаунт", callback_data="add_account")],
                [InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")]
            ])
        )
    
    text = f"📱 **Ваши аккаунты ({len(accounts)} шт.):**\n\n"
    buttons = []
    for acc in accounts:
        text += f"• `{acc['phone']}` (ID: {acc['id']})\n"
        buttons.append([InlineKeyboardButton(text=f"🗑 Удалить {acc['phone']}", callback_data=f"del_{acc['id']}")])
    
    buttons.append([InlineKeyboardButton(text="➕ Добавить еще", callback_data="add_account")])
    buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")])
    await call.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons), parse_mode="Markdown")

@dp.callback_query(F.data.startswith("del_"))
async def del_acc(call: CallbackQuery):
    acc_id = int(call.data.split("_")[1])
    await database.delete_account(acc_id, call.from_user.id)
    await call.answer("Аккаунт успешно удален!", show_alert=True)
    await list_my_accounts(call)

# --- ПРИВЯЗКА АККАУНТОВ ПОЛЬЗОВАТЕЛЯМИ ---
@dp.callback_query(F.data == "add_account")
async def add_acc_start(call: CallbackQuery, state: FSMContext):
    await call.message.edit_text("Введите номер телефона привязываемого аккаунта (в формате `+79991234567`):")
    await state.set_state(AccountLinkState.phone)

@dp.message(AccountLinkState.phone)
async def process_phone(msg: Message, state: FSMContext):
    phone = msg.text.strip().replace(" ", "")
    client = TelegramClient(StringSession(), API_ID, API_HASH)
    await client.connect()
    try:
        code_hash = await client.send_code_request(phone)
        temp_sessions[msg.from_user.id] = {
            "client": client,
            "phone": phone,
            "phone_code_hash": code_hash.phone_code_hash
        }
        await state.set_state(AccountLinkState.code)
        await msg.answer("Введите код подтверждения (напишите код **через пробелы**, например `1 2 3 4 5`):")
    except Exception as e:
        await client.disconnect()
        await state.clear()
        await msg.answer(f"❌ Ошибка отправки кода: {e}", reply_markup=main_kb(msg.from_user.id))

@dp.message(AccountLinkState.code)
async def process_code(msg: Message, state: FSMContext):
    data = temp_sessions.get(msg.from_user.id)
    if not data:
        await state.clear()
        return await msg.answer("Сессия истекла. Начните заново.", reply_markup=main_kb(msg.from_user.id))

    client: TelegramClient = data["client"]
    code = msg.text.replace(" ", "").strip()
    
    try:
        await client.sign_in(phone=data["phone"], code=code, phone_code_hash=data["phone_code_hash"])
        session_str = client.session.save()
        await database.save_account(msg.from_user.id, data["phone"], session_str)
        await client.disconnect()
        del temp_sessions[msg.from_user.id]
        await state.clear()
        await msg.answer("✅ Аккаунт успешно подключен!", reply_markup=main_kb(msg.from_user.id))
    except Exception as e:
        if "SessionPasswordNeededError" in str(type(e)):
            await state.set_state(AccountLinkState.password_2fa)
            await msg.answer("🔐 Введите ваш облачный 2FA пароль:")
        else:
            await client.disconnect()
            await state.clear()
            await msg.answer(f"❌ Ошибка авторизации: {e}", reply_markup=main_kb(msg.from_user.id))

@dp.message(AccountLinkState.password_2fa)
async def process_2fa(msg: Message, state: FSMContext):
    data = temp_sessions.get(msg.from_user.id)
    client: TelegramClient = data["client"]
    try:
        await client.sign_in(password=msg.text.strip())
        session_str = client.session.save()
        await database.save_account(msg.from_user.id, data["phone"], session_str)
        await client.disconnect()
        del temp_sessions[msg.from_user.id]
        await state.clear()
        await msg.answer("✅ Аккаунт с 2FA успешно подключен!", reply_markup=main_kb(msg.from_user.id))
    except Exception as e:
        await msg.answer(f"❌ Неверный пароль 2FA: {e}")

# --- ПРОВЕРКА ДАТЫ АКТИВНОСТИ ---
@dp.callback_query(F.data == "check_user")
async def check_user_init(call: CallbackQuery, state: FSMContext):
    await call.message.edit_text("Введите `@юзернейм` для проверки активности:")
    await state.set_state(CheckStatusState.username)

@dp.message(CheckStatusState.username)
async def check_user_exec(msg: Message, state: FSMContext):
    username = msg.text.replace("@", "").strip()
    accounts = await database.get_user_accounts(msg.from_user.id)
    if not accounts:
        await state.clear()
        return await msg.answer("Для проверки подключите хотя бы 1 аккаунт!", reply_markup=main_kb(msg.from_user.id))

    client = TelegramClient(StringSession(accounts[0]["session_string"]), API_ID, API_HASH)
    await client.connect()
    try:
        res = await client(ResolveUsernameRequest(username=username))
        if res.users:
            u = res.users[0]
            status = sniper.parse_last_seen(u.status)
            await msg.answer(f"👤 **@{username}**\n• ID: `{u.id}`\n• Статус: **{status}**", parse_mode="Markdown")
        else:
            await msg.answer(f"@{username} — канал/бот или свободен.")
    except Exception as e:
        await msg.answer(f"Не удалось получить данные: {e}")
    finally:
        await client.disconnect()
        await state.clear()

# --- ДОБАВЛЕНИЕ ЮЗЕРНЕЙМА НА ЗАХВАТ ---
@dp.callback_query(F.data == "set_target")
async def set_target_init(call: CallbackQuery, state: FSMContext):
    accounts = await database.get_user_accounts(call.from_user.id)
    if not accounts:
        return await call.answer("Сначала привяжите аккаунт!", show_alert=True)
    
    await call.message.edit_text("Введите юзернейм для перехвата (без @):")
    await state.set_state(TargetState.username)

@dp.message(TargetState.username)
async def set_target_name(msg: Message, state: FSMContext):
    await state.update_data(username=msg.text.replace("@", "").strip())
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👤 На профиль (Быстрее всего)", callback_data="claim_profile")],
        [InlineKeyboardButton(text="📢 На канал (Подготовка канала)", callback_data="claim_channel")]
    ])
    await msg.answer("Выберите способ захвата:", reply_markup=kb)
    await state.set_state(TargetState.mode)

@dp.callback_query(F.data.startswith("claim_"))
async def set_target_mode(call: CallbackQuery, state: FSMContext):
    mode = "profile" if call.data == "claim_profile" else "channel"
    await state.update_data(mode=mode)
    
    accounts = await database.get_user_accounts(call.from_user.id)
    kb = []
    for acc in accounts:
        kb.append([InlineKeyboardButton(text=f"Аккаунт: {acc['phone']}", callback_data=f"selacc_{acc['id']}")])
    
    await call.message.edit_text("Выберите аккаунт-перехватчик:", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))
    await state.set_state(TargetState.account_id)

@dp.callback_query(F.data.startswith("selacc_"))
async def set_target_finish(call: CallbackQuery, state: FSMContext):
    account_id = int(call.data.split("_")[1])
    data = await state.get_data()
    username = data["username"]
    mode = data["mode"]
    channel_id = None

    if mode == "channel":
        accounts = await database.get_user_accounts(call.from_user.id)
        acc = next(a for a in accounts if a["id"] == account_id)
        
        # Предварительное создание канала (лимит до 10-20 каналов на аккаунт)
        client = TelegramClient(StringSession(acc["session_string"]), API_ID, API_HASH)
        await client.connect()
        try:
            created = await client(CreateChannelRequest(
                title=f"Reserved {username}",
                about="Auto-claimed placeholder"
            ))
            channel_id = created.chats[0].id
        except Exception as e:
            await client.disconnect()
            await state.clear()
            return await call.message.edit_text(
                f"❌ Не удалось создать канал (возможно, превышен лимит каналов на аккаунте): {e}",
                reply_markup=main_kb(call.from_user.id)
            )
        await client.disconnect()

    await database.add_target(call.from_user.id, account_id, username, mode, channel_id)
    await state.clear()
    
    await call.message.edit_text(
        f"🎯 **Цель @{username} поставлена на радар!**\n\n"
        f"• Режим: `{mode}`\n"
        f"• Предсозданный канал ID: `{channel_id if channel_id else 'Нет (профиль)'}`\n\n"
        f"Система мониторит дроп юзернейма без риска КД и сразу займет его при освобождении.",
        reply_markup=main_kb(call.from_user.id),
        parse_mode="Markdown"
    )

# --- ЗАПУСК БОТА ---
async def main():
    await database.init_db()
    # Запуск параллельного движка снайпинга
    asyncio.create_task(sniper.sniper_engine())
    print("Бот и система перехвата успешно стартовали!")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
