import json
import os

CONFIG_FILE = "config.json"

DEFAULT_CONFIG = {
    "tg_token": "",
    "bot_password": "",
    "tg_proxy": None,
    "playerok_proxy": None,
    "playerok_token": "",
    "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "deals_interval": 7,
    "chats_interval": 6,
    "bans_interval": 120,
    "low_stock_threshold": 3
}


def load_config() -> dict:
    if not os.path.exists(CONFIG_FILE):
        return run_setup_wizard()
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    for k, v in DEFAULT_CONFIG.items():
        data.setdefault(k, v)
    if not data.get("bot_password"):
        while not data["bot_password"]:
            data["bot_password"] = input("🔑 Задайте пароль для входа в Telegram-бота: ").strip()
        save_config(data)
    return data


def save_config(data: dict):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def run_setup_wizard() -> dict:
    print("\n" + "=" * 50)
    print("⚡ ПЕРВОНАЧАЛЬНАЯ НАСТРОЙКА PLAYEROCK CDX")
    print("=" * 50)

    cfg = DEFAULT_CONFIG.copy()

    while not cfg["tg_token"]:
        cfg["tg_token"] = input("1. Введите Telegram Bot Token (от @BotFather): ").strip()

    while not cfg["bot_password"]:
        cfg["bot_password"] = input("2. Задайте пароль для входа в Telegram-бота: ").strip()

    tg_p = input("3. Прокси для Telegram (http://user:pass@ip:port) [Enter — если включен VPN]: ").strip()
    cfg["tg_proxy"] = tg_p if tg_p else None

    pl_p = input("4. Прокси для Playerok (http://user:pass@ip:port) [Enter — пропустить]: ").strip()
    cfg["playerok_proxy"] = pl_p if pl_p else None

    save_config(cfg)
    print("\n✅ Конфиг сохранен в config.json!\n")
    return cfg