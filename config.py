import os
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

# Пароль для входа в бота (задается в переменных хостинга)
ACCESS_PASSWORD = os.getenv("ACCESS_PASSWORD", "sniper2025")

if not BOT_TOKEN or not API_ID or not API_HASH:
    raise ValueError("ОШИБКА: Задайте BOT_TOKEN, API_ID, API_HASH на Bothost.ru!")
