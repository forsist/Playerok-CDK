import os

from aiogram.types import ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder
from core.database import get_setting
from core.i18n import t
from core.fonts import apply_font


def build_bottom_keyboard(lang: str = "ru") -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=t("btn_main_menu", lang)), KeyboardButton(text=t("btn_profile", lang))],
            [KeyboardButton(text=t("btn_deals", lang)), KeyboardButton(text=t("btn_reviews", lang)), KeyboardButton(text=t("btn_wallet", lang))],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def build_main_menu(lang: str = "ru", *, pm=None):
    kb = InlineKeyboardBuilder()
    kb.button(text=t("btn_delivery", lang), callback_data="deliv:hub")
    kb.button(text=t("btn_bump", lang), callback_data="feat:bump")
    kb.button(text=t("btn_relist", lang), callback_data="feat:relist")
    kb.button(text=t("btn_confirm", lang), callback_data="feat:confirm")
    kb.button(text=t("btn_watermark", lang), callback_data="menu:watermark:0")
    kb.button(text=t("btn_reminder", lang), callback_data="menu:reminder")
    kb.button(text=t("btn_autoreply", lang), callback_data="rep:list")
    kb.button(text=t("btn_notifs", lang), callback_data="menu:notifs")
    kb.button(text=t("btn_chats", lang), callback_data="chats:list:0")
    kb.button(text=t("btn_lots", lang), callback_data="lots:summary")
    kb.button(text=t("btn_stats", lang), callback_data="menu:stats")
    kb.button(text=t("btn_plugins", lang), callback_data="menu:plugins")
    if pm and pm.get_plugin("auto_smm") is not None:
        kb.button(text="📈 Auto-SMM", callback_data="smm:menu")
    kb.button(text=t("btn_logs", lang), callback_data="menu:logs")
    kb.button(text=t("btn_toggles", lang), callback_data="menu:toggles")
    kb.button(text=t("btn_lang", lang), callback_data="menu:lang")
    kb.button(text="\U0001f524 \u0428\u0440\u0438\u0444\u0442" if lang == "ru" else "\U0001f524 Font", callback_data="menu:fonts")
    kb.button(text=t("btn_token", lang), callback_data="auth:start")
    support = os.environ.get("CDX_SUPPORT_URL", "").strip()
    github = os.environ.get("CDX_GITHUB_URL", "").strip()
    if not support.startswith("https://t.me/"):
        support = "https://t.me/xxxhug0"
    if not github.startswith("https://github.com/"):
        github = "https://github.com/forsist/Playerok-CDK"
    kb.adjust(1, 2, 1, 2, 2, 2, 2, 2, 2, 2)
    kb.row(
        InlineKeyboardButton(text=t("btn_dev", lang), url=support),
        InlineKeyboardButton(text="🐙 GitHub", url=github),
    )
    return kb.as_markup()


async def build_toggles_menu(lang: str = "ru"):
    kb = InlineKeyboardBuilder()
    toggles = [
        ("auto_delivery", "📦 Автовыдача товаров" if lang == "ru" else "📦 Auto-Delivery"),
        ("auto_bump", "⬆️ Автоподнятие лотов" if lang == "ru" else "⬆️ Auto-Bump"),
        ("auto_relist", "♻️ Автовыставление после продажи" if lang == "ru" else "♻️ Auto-Relist after sale"),
        ("auto_confirm", "✅ Автоподтверждение сделок" if lang == "ru" else "✅ Auto-Confirm deals"),
        ("auto_reply", "💬 Автоответчик в чатах" if lang == "ru" else "💬 Auto-Reply in chats"),
        ("auto_unpublish", "🛑 Анти-оверселл (снимать при 0 шт.)" if lang == "ru" else "🛑 Anti-oversell (unpublish at 0)"),
        ("auto_confirm_msg", "🔔 Напоминание об отзыве" if lang == "ru" else "🔔 Review reminder"),
        ("branding_enabled", "💧 Водяной знак под сообщениями" if lang == "ru" else "💧 Watermark under messages"),
    ]
    for key, label in toggles:
        icon = "🟢" if await get_setting(key) == "1" else "🔴"
        kb.button(text=f"{icon} {label}", callback_data=f"toggle:{key}")

    kb.button(text=t("btn_back_main", lang), callback_data="menu:main")
    kb.adjust(1)
    return kb.as_markup()
