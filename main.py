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

# --- ГЛАВНОЕ МЕНЮ ---
def main_kb(user_id: int):
    kb = [
        [InlineKeyboardButton(text="🎯 Мои цели (Радар)", callback_data="my_targets")],
        [InlineKeyboardButton(text="⚡ Поставить юз на захват", callback_data="set_target")],
        [InlineKeyboardButton(text="📱 Мои аккаунты", callback_data="my_accounts"),
         InlineKeyboardButton(text="➕ Подключить акк", callback_data="add_account")],
        [InlineKeyboardButton(text="🕵️ Быстрый чек юзера", callback_data="check_user")],
        [InlineKeyboardButton(text="📖 Инструкция по работе", callback_data="instructions")]
    ]
    if user_id == ADMIN_ID:
        kb.append([InlineKeyboardButton(text="👑 Админ Панель", callback_data="admin_panel")])
    return InlineKeyboardMarkup(inline_keyboard=kb)

# --- СТАРТ И АВТОРИЗАЦИЯ ПО ПАРОЛЮ ---
@dp.message(CommandStart())
async def start_handler(msg: Message, state: FSMContext):
    user = await database.get_user(msg.from_user.id)
    is_admin = (msg.from_user.id == ADMIN_ID)
    
    if not user:
        await database.add_or_update_user(msg.from_user.id, msg.from_user.username or "", is_authorized=is_admin)
        user = await database.get_user(msg.from_user.id)

    if not user["is_authorized"] and not is_admin:
        await msg.answer("🔒 **Доступ ограничен.**\nПожалуйста, введите пароль для входа:")
        await state.set_state(AuthState.password)
        return

    await msg.answer(
        "⚡ **Telegram Username Sniper** активен!\n"
        "Управляйте целями и аккаунтами через меню ниже:",
        reply_markup=main_kb(msg.from_user.id),
        parse_mode="Markdown"
    )

@dp.message(AuthState.password)
async def check_password(msg: Message, state: FSMContext):
    if msg.text.strip() == ACCESS_PASSWORD:
        await database.authorize_user(msg.from_user.id)
        await state.clear()
        await msg.answer("✅ Пароль принят! Доступ открыт.", reply_markup=main_kb(msg.from_user.id))
    else:
        await msg.answer("❌ Неверный пароль. Попробуйте снова:")

# --- ПУНКТ 1: МОНИТОРИНГ ЦЕЛЕЙ (РАДАР) ---
@dp.callback_query(F.data == "my_targets")
async def list_my_targets(call: CallbackQuery):
    targets = await database.get_user_targets(call.from_user.id)
    if not targets:
        return await call.message.edit_text(
            "📡 **На радаре пусто.**\nУ вас пока нет юзернеймов на захвате.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🎯 Добавить юзернейм", callback_data="set_target")],
                [InlineKeyboardButton(text="◀️ Главное меню", callback_data="back_main")]
            ]),
            parse_mode="Markdown"
        )
    
    text = "📡 **РАДАР МОНИТОРИНГА И ПЕРЕХВАТА:**\n\n"
    buttons = []
    
    for t in targets:
        if t["status"] == "monitoring":
            status_text = "🟢 На радаре (Мониторится)"
        elif t["status"] == "claimed":
            status_text = "🏆 Захвачен!"
        else:
            status_text = "🔴 Остановлен"

        dest = "👤 Профиль" if t["mode"] == "profile" else "📢 Канал"
        phone = t["phone"] if t["phone"] else "Удален"

        text += (
            f"🎯 `@{t['target_username']}`\n"
            f"• Статус: **{status_text}**\n"
            f"• Куда: `{dest}` | Аккаунт: `{phone}`\n"
            f"─────────────────────\n"
        )
        # Кнопка удаления для каждой цели
        buttons.append([InlineKeyboardButton(text=f"🗑 Снять @{t['target_username']}", callback_data=f"deltarget_{t['id']}")])

    buttons.append([InlineKeyboardButton(text="⚡ Добавить еще юз", callback_data="set_target")])
    buttons.append([InlineKeyboardButton(text="◀️ Назад в меню", callback_data="back_main")])
    
    await call.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons), parse_mode="Markdown")

@dp.callback_query(F.data.startswith("deltarget_"))
async def del_target_handler(call: CallbackQuery):
    t_id = int(call.data.split("_")[1])
    await database.delete_target(t_id, call.from_user.id)
    await call.answer("Цель успешно снята с мониторинга!", show_alert=True)
    await list_my_targets(call)

# --- ИНСТРУКЦИЯ ---
@dp.callback_query(F.data == "instructions")
async def show_instructions(call: CallbackQuery):
    text = (
        "📖 **ИНСТРУКЦИЯ ПО РАБОТЕ СО СНАЙПЕРОМ**\n\n"
        "1️⃣ **Подключение аккаунтов:**\n"
        "• Нажмите `➕ Подключить акк` и введите номер телефона.\n"
        "• Код подтверждения от Telegram отправляйте **через пробелы** (пример: `5 1 2 9 0`).\n"
        "• Если стоит облачный пароль (2FA), бот запросит его.\n\n"
        "2️⃣ **Куда занимать юзы?**\n"
        "• **На профиль:** Самый быстрый перехват (1 сетевой запрос). Бот моментально меняет ник вашего профиля.\n"
        "• **На канал:** Бот заранее создает пустой канал под этот юзернейм и держит наготове.\n\n"
        "3️⃣ **Раздел «🎯 Мои цели (Радар)»:**\n"
        "• Там в реальном времени отображаются все ваши задачи.\n"
        "• Как только юз освободится, бот моментально перехватит его и пришлет вам победное уведомление прямо в этот чат!"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад в меню", callback_data="back_main")]])
    await call.message.edit_text(text, reply_markup=kb, parse_mode="Markdown")

# --- АДМИН ПАНЕЛЬ ---
@dp.callback_query(F.data == "admin_panel")
async def admin_panel(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return await call.answer("Отказано в доступе!", show_alert=True)
    
    total = await database.get_all_users_count()
    auth = await database.get_authorized_users_count()
    
    text = (
        f"👑 **Панель Администратора**\n\n"
        f"👤 Всего юзеров в базе: `{total}`\n"
        f"🔓 Успешно вошли по паролю: `{auth}`\n"
        f"🔑 Текущий пароль: `{ACCESS_PASSWORD}`"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")]])
    await call.message.edit_text(text, reply_markup=kb, parse_mode="Markdown")

@dp.callback_query(F.data == "back_main")
async def back_main(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.edit_text("Главное меню:", reply_markup=main_kb(call.from_user.id))

# --- СПИСОК АККАУНТОВ ---
@dp.callback_query(F.data == "my_accounts")
async def list_my_accounts(call: CallbackQuery):
    accounts = await database.get_user_accounts(call.from_user.id)
    if not accounts:
        return await call.message.edit_text(
            "У вас пока нет привязанных аккаунтов.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="➕ Подключить аккаунт", callback_data="add_account")],
                [InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")]
            ])
        )
    
    text = f"📱 **Ваши активные аккаунты ({len(accounts)}):**\n\n"
    buttons = []
    for acc in accounts:
        text += f"• `{acc['phone']}` (ID: {acc['id']})\n"
        buttons.append([InlineKeyboardButton(text=f"🗑 Отвязать {acc['phone']}", callback_data=f"del_{acc['id']}")])
    
    buttons.append([InlineKeyboardButton(text="➕ Добавить еще", callback_data="add_account")])
    buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")])
    await call.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons), parse_mode="Markdown")

@dp.callback_query(F.data.startswith("del_"))
async def del_acc(call: CallbackQuery):
    acc_id = int(call.data.split("_")[1])
    await database.delete_account(acc_id, call.from_user.id)
    await call.answer("Аккаунт удален из базы!", show_alert=True)
    await list_my_accounts(call)

# --- ПОДКЛЮЧЕНИЕ АККАУНТОВ ---
@dp.callback_query(F.data == "add_account")
async def add_acc_start(call: CallbackQuery, state: FSMContext):
    await call.message.edit_text(
        "Введите номер телефона аккаунта в международном формате:\nНапример: `+79991234567`",
        parse_mode="Markdown"
    )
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
        await msg.answer("Введите код подтверждения **через пробелы** (пример: `1 2 3 4 5`):", parse_mode="Markdown")
    except Exception as e:
        await client.disconnect()
        await state.clear()
        await msg.answer(f"❌ Ошибка отправки кода: {e}", reply_markup=main_kb(msg.from_user.id))

@dp.message(AccountLinkState.code)
async def process_code(msg: Message, state: FSMContext):
    data = temp_sessions.get(msg.from_user.id)
    if not data:
        await state.clear()
        return await msg.answer("Время сессии истекло. Начните сначала.", reply_markup=main_kb(msg.from_user.id))

    client: TelegramClient = data["client"]
    code = msg.text.replace(" ", "").strip()
    
    try:
        await client.sign_in(phone=data["phone"], code=code, phone_code_hash=data["phone_code_hash"])
        session_str = client.session.save()
        await database.save_account(msg.from_user.id, data["phone"], session_str)
        await client.disconnect()
        del temp_sessions[msg.from_user.id]
        await state.clear()
        await msg.answer("✅ Аккаунт успешно подключен и готов к снайпингу!", reply_markup=main_kb(msg.from_user.id))
    except Exception as e:
        if "SessionPasswordNeededError" in str(type(e)):
            await state.set_state(AccountLinkState.password_2fa)
            await msg.answer("🔐 На аккаунте стоит 2FA. Введите пароль двухфакторки:")
        else:
            await client.disconnect()
            await state.clear()
            await msg.answer(f"❌ Ошибка входа: {e}", reply_markup=main_kb(msg.from_user.id))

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

# --- ПРОВЕРКА ПОСЛЕДНЕГО ОНЛАЙНА ---
@dp.callback_query(F.data == "check_user")
async def check_user_init(call: CallbackQuery, state: FSMContext):
    await call.message.edit_text("Введите `@юзернейм` (без пробелов) для проверки активности:")
    await state.set_state(CheckStatusState.username)

@dp.message(CheckStatusState.username)
async def check_user_exec(msg: Message, state: FSMContext):
    username = msg.text.replace("@", "").strip()
    accounts = await database.get_user_accounts(msg.from_user.id)
    if not accounts:
        await state.clear()
        return await msg.answer("Для проверки подключите хотя бы 1 свой аккаунт!", reply_markup=main_kb(msg.from_user.id))

    client = TelegramClient(StringSession(accounts[0]["session_string"]), API_ID, API_HASH)
    await client.connect()
    try:
        res = await client(ResolveUsernameRequest(username=username))
        if res.users:
            u = res.users[0]
            status = sniper.parse_last_seen(u.status)
            await msg.answer(f"👤 **Информация о @{username}:**\n\n• ID: `{u.id}`\n• Статус активности: **{status}**", parse_mode="Markdown")
        else:
            await msg.answer(f"@{username} — канал, чат, бот или свободен.")
    except Exception as e:
        await msg.answer(f"Не удалось получить информацию (возможно, юзернейм свободен): {e}")
    finally:
        await client.disconnect()
        await state.clear()

# --- ДОБАВЛЕНИЕ ЮЗЕРНЕЙМА НА РАДАР ---
@dp.callback_query(F.data == "set_target")
async def set_target_init(call: CallbackQuery, state: FSMContext):
    accounts = await database.get_user_accounts(call.from_user.id)
    if not accounts:
        return await call.answer("Сначала привяжите хотя бы 1 аккаунт!", show_alert=True)
    
    await call.message.edit_text("Введите юзернейм, который хотите занять (например: `durov`):")
    await state.set_state(TargetState.username)

@dp.message(TargetState.username)
async def set_target_name(msg: Message, state: FSMContext):
    await state.update_data(username=msg.text.replace("@", "").strip())
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👤 На профиль (Макс. скорость)", callback_data="claim_profile")],
        [InlineKeyboardButton(text="📢 На канал (Подготовить канал)", callback_data="claim_channel")]
    ])
    await msg.answer("Куда занять юзернейм при освобождении?", reply_markup=kb)
    await state.set_state(TargetState.mode)

@dp.callback_query(F.data.startswith("claim_"))
async def set_target_mode(call: CallbackQuery, state: FSMContext):
    mode = "profile" if call.data == "claim_profile" else "channel"
    await state.update_data(mode=mode)
    
    accounts = await database.get_user_accounts(call.from_user.id)
    kb = []
    for acc in accounts:
        kb.append([InlineKeyboardButton(text=f"Аккаунт: {acc['phone']}", callback_data=f"selacc_{acc['id']}")])
    
    await call.message.edit_text("Выберите аккаунт, который выполнит перехват:", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))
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
        
        # Предсоздание канала заранее
        client = TelegramClient(StringSession(acc["session_string"]), API_ID, API_HASH)
        await client.connect()
        try:
            created = await client(CreateChannelRequest(
                title=f"Reserved @{username}",
                about="Auto-claimed channel"
            ))
            channel_id = created.chats[0].id
        except Exception as e:
            await client.disconnect()
            await state.clear()
            return await call.message.edit_text(
                f"❌ Не удалось создать канал (лимит каналов на аккаунте): {e}",
                reply_markup=main_kb(call.from_user.id)
            )
        await client.disconnect()

    await database.add_target(call.from_user.id, account_id, username, mode, channel_id)
    await state.clear()
    
    await call.message.edit_text(
        f"🎯 **Юзернейм @{username} поставлен на радар!**\n\n"
        f"• Режим: `{mode}`\n"
        f"• Канал ID: `{channel_id if channel_id else 'Нет (на профиль)'}`\n\n"
        f"Бот непрерывно мониторит цель и сразу займет её при освобождении, прислав вам отчет сюда!",
        reply_markup=main_kb(call.from_user.id),
        parse_mode="Markdown"
    )

# --- ТОЧКА ВХОДА ---
async def main():
    await database.init_db()
    # Передаем bot в движок снайпера для моментальных уведомлений
    asyncio.create_task(sniper.sniper_engine(bot))
    print("Бот и система радара успешно стартовали!")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
