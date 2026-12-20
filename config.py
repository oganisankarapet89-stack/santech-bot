import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
# Владелец бота (Telegram ID). Можно переопределить в .env или переменных окружения.
OWNER_ID = int(os.getenv("OWNER_ID", "5279217930") or 0)

CHECK_INTERVAL_MINUTES = int(os.getenv("CHECK_INTERVAL_MINUTES", "60") or 60)
LOW_STOCK_THRESHOLD = float(os.getenv("LOW_STOCK_THRESHOLD", "10") or 10)
REQUEST_DELAY_SEC = float(os.getenv("REQUEST_DELAY_SEC", "2") or 2)
# 0 = новые пользователи допускаются только после одобрения владельцем
AUTO_APPROVE = os.getenv("AUTO_APPROVE", "0").strip() == "1"

DB_NAME = os.getenv("DB_NAME", "santech_bot.db")
# Постоянное хранилище: на Bothost это /app/data (переменная DATA_DIR задаётся хостингом)
DATA_DIR = os.getenv("DATA_DIR", "").strip()
DB_DIR = Path(DATA_DIR) if DATA_DIR else BASE_DIR
DB_PATH = DB_DIR / DB_NAME

# Необязательно: базовый URL релея для Telegram Bot API, если api.telegram.org недоступен напрямую
TELEGRAM_API_BASE = os.getenv("TELEGRAM_API_BASE", "").strip().rstrip("/") or None

SANTECH_BASE_URL = "https://www.santech.ru"
USER_AGENT = os.getenv(
    "USER_AGENT",
    "Mozilla/5.0 (compatible; SantechPriceBot/1.0; +https://t.me/)",
)
