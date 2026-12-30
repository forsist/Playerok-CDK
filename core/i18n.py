from core.database import get_setting, set_setting

DEFAULT_LANG = "ru"

TEXTS = {
    "ru": {
        "main_menu_title": "⚡ <b>Playerock CDX</b>\nВыберите нужный раздел управления:",
        "bottom_activated": "⌨️ Нижняя панель управления активирована.",
        "btn_main_menu": "🏠 Главное меню",
        "btn_profile": "👤 Профиль",
        "btn_deals": "📦 Сделки",
        "btn_reviews": "⭐ Отзывы",
        "btn_wallet": "💰 Кошелек",
        "btn_delivery": "📦 Автовыдача",
        "btn_bump": "⬆️ Автоподнятие",
        "btn_relist": "♻️ Автовыставление",
        "btn_confirm": "✅ Автоподтверждение",
        "btn_watermark": "💧 Водяной знак",
        "btn_reminder": "🔔 Автонапоминание",
        "btn_autoreply": "💬 Автоответчик",
        "btn_notifs": "📢 Уведомления",
        "btn_chats": "💬 Чаты",
        "btn_lots": "🛍 Товары",
        "btn_stats": "📊 Статистика",
        "btn_plugins": "🔌 Плагины",
        "btn_logs": "📄 Логи",
        "btn_toggles": "⚙️ Переключатели",
        "btn_lang": "🌐 Язык: RU",
        "btn_token": "🔑 Токен Playerok",
        "btn_dev": "👨‍💻 Разработчик",
        "btn_back_main": "🔙 В главное меню",
        "toggles_title": "⚙️ <b>Быстрые переключатели модулей</b>",
        "lang_switched": "🌐 Язык изменён на Русский",
        "lang_menu_title": "🌐 <b>Выберите язык интерфейса / Choose language:</b>",
        "enabled": "🟢 Включено",
        "disabled": "🔴 Выключено",
    },
    "en": {
        "main_menu_title": "⚡ <b>Playerock CDX</b>\nChoose a section to manage:",
        "bottom_activated": "⌨️ Bottom control panel activated.",
        "btn_main_menu": "🏠 Main Menu",
        "btn_profile": "👤 Profile",
        "btn_deals": "📦 Deals",
        "btn_reviews": "⭐ Reviews",
        "btn_wallet": "💰 Wallet",
        "btn_delivery": "📦 Auto-Delivery",
        "btn_bump": "⬆️ Auto-Bump",
        "btn_relist": "♻️ Auto-Relist",
        "btn_confirm": "✅ Auto-Confirm",
        "btn_watermark": "💧 Watermark",
        "btn_reminder": "🔔 Auto-Reminder",
        "btn_autoreply": "💬 Auto-Reply",
        "btn_notifs": "📢 Notifications",
        "btn_chats": "💬 Chats",
        "btn_lots": "🛍 Items",
        "btn_stats": "📊 Statistics",
        "btn_plugins": "🔌 Plugins",
        "btn_logs": "📄 Logs",
        "btn_toggles": "⚙️ Toggles",
        "btn_lang": "🌐 Language: EN",
        "btn_token": "🔑 Playerok Token",
        "btn_dev": "👨‍💻 Developer",
        "btn_back_main": "🔙 Back to Main Menu",
        "toggles_title": "⚙️ <b>Quick Module Toggles</b>",
        "lang_switched": "🌐 Language switched to English",
        "lang_menu_title": "🌐 <b>Choose language / Выберите язык интерфейса:</b>",
        "enabled": "🟢 Enabled",
        "disabled": "🔴 Disabled",
    },
}


async def get_lang() -> str:
    val = (await get_setting("bot_lang") or "").strip().lower()
    return val if val in TEXTS else DEFAULT_LANG


async def set_lang(lang: str) -> str:
    lang = lang.strip().lower()
    if lang not in TEXTS:
        lang = DEFAULT_LANG
    await set_setting("bot_lang", lang)
    return lang


def t(key: str, lang: str = DEFAULT_LANG) -> str:
    return TEXTS.get(lang, TEXTS[DEFAULT_LANG]).get(key, TEXTS[DEFAULT_LANG].get(key, key))
