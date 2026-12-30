import re
from aiogram import Router, types, F
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.database import get_setting, set_setting, toggle_setting
from bot.states import SettingsWizard

router = Router()

TEMPLATES_PER_PAGE = 8

WATERMARK_TEMPLATES = [
    # Страница 1 — Премиум и молнии
    "⚡ <b>Автоматическая выдача</b>",
    "🚀 Быстрая автовыдача 24/7",
    "💎 <b>VIP-сервис • Автовыдача</b>",
    "🔥 Моментальная доставка товара",
    "⚡ <b>Система автовыдачи • 24/7</b>",
    "✨ <b>Надёжный продавец • Автовыдача</b>",
    "👑 <b>Премиум-магазин • Быстрая выдача</b>",
    "⚙️ <b>Умный бот автовыдачи</b>",
    # Страница 2 — Галочки и безопасность
    "✅ <b>Автоматическая выдача</b>",
    "🛡 Проверено • Автовыдача 24/7",
    "🔒 <b>Безопасная сделка • Автовыдача</b>",
    "☑️ <b>Официальная автовыдача магазина</b>",
    "✔️ Мгновенная выдача после оплаты",
    "🛡️ <b>Гарантия качества • Автовыдача</b>",
    "💠 <b>Сертифицированная автовыдача</b>",
    "🟢 <b>Онлайн 24/7 • Автовыдача</b>",
    # Страница 3 — Игровые и кибер
    "🎮 <b>Игровой магазин • Автовыдача</b>",
    "🕹️ Быстрая выдача игровых товаров",
    "👾 <b>Cyber-Shop • Автовыдача</b>",
    "🏆 <b>Топ-продавец • Автовыдача</b>",
    "⚔️ <b>GameStore • Мгновенная доставка</b>",
    "🎯 Точная и быстрая автовыдача",
    "🎲 <b>PlayMarket • Автовыдача 24/7</b>",
    "🚀 <b>Boost-выдача без ожидания</b>",
    # Страница 4 — Строгие и минималистичные
    "▪️ <b>Автовыдача</b>",
    "▫️ Автоматическая доставка",
    "• <b>Автовыдача 24/7</b> •",
    "— <b>Автоматический сервис</b> —",
    "▸ <b>Быстрая выдача</b>",
    "❖ <b>Автовыдача магазина</b>",
    "◈ <b>Система автовыдачи</b>",
    "✦ <b>Автодоставка товара</b>",
    # Страница 5 — С призывом к отзыву
    "⭐ <b>Автовыдача • Будем рады отзыву!</b>",
    "🌟 Мгновенная выдача • Оставьте отзыв 5⭐",
    "💫 <b>Автовыдача 24/7 • Спасибо за покупку!</b>",
    "🎁 <b>Ваш заказ доставлен автоматически!</b>",
    "❤️ <b>Спасибо за доверие • Автовыдача</b>",
    "✨ <b>Быстрая выдача • Ждём ваш отзыв!</b>",
    "🏅 <b>Лучший сервис • Автовыдача 24/7</b>",
    "🎉 <b>Покупка выдана автоматически</b>",
    # Страница 6 — Роботы и технологии
    "🤖 <b>Автоматический помощник продавца</b>",
    "🦾 <b>Робот-выдача 24/7</b>",
    "📡 <b>Авто-система доставки заказов</b>",
    "💻 <b>Digital-Shop • Автовыдача</b>",
    "🔋 <b>Работаем без выходных • Автовыдача</b>",
    "⚙️ Автоматическая обработка заказа",
    "🛰️ <b>Мгновенный отклик • Автовыдача</b>",
    "📲 <b>24/7 Авто-доставка</b>",
    # Страница 7 — Яркие акцентные
    "💥 <b>МОМЕНТАЛЬНАЯ АВТОВЫДАЧА</b>",
    "⚡ <b>АВТОВЫДАЧА 24/7 БЕЗ ЗАДЕРЖЕК</b>",
    "🔥 <b>БЫСТРАЯ ДОСТАВКА • 24/7</b>",
    "💎 <b>ГАРАНТИЯ • СКОРОСТЬ • КАЧЕСТВО</b>",
    "👑 <b>МАГАЗИН №1 • АВТОВЫДАЧА</b>",
    "🚀 <b>СВЕРХБЫСТРАЯ ВЫДАЧА ТОВАРА</b>",
    "✅ <b>ЗАКАЗ ВЫДАН АВТОМАТИЧЕСКИ</b>",
    "🌟 <b>НАДЁЖНЫЙ МАГАЗИН • АВТОВЫДАЧА</b>",
]


async def show_watermark_menu(target: types.Message, page: int = 0, is_edit: bool = True):
    enabled = await get_setting("branding_enabled") == "1"
    wm_text = await get_setting("branding_text")
    total_pages = (len(WATERMARK_TEMPLATES) - 1) // TEMPLATES_PER_PAGE + 1
    page = max(0, min(page, total_pages - 1))

    start = page * TEMPLATES_PER_PAGE
    chunk = WATERMARK_TEMPLATES[start:start + TEMPLATES_PER_PAGE]

    kb = InlineKeyboardBuilder()
    kb.button(
        text="💧 Водяной знак: 🟢 Включен" if enabled else "💧 Водяной знак: 🔴 Выключен",
        callback_data=f"wm:toggle:{page}",
    )
    kb.button(text="✏️ Изменить текст", callback_data="wm:edit")

    for idx, tpl in enumerate(chunk, start=start):
        clean_preview = re.sub(r"<[^>]+>", "", tpl)
        kb.button(text=clean_preview, callback_data=f"wm:tpl:{idx}:{page}")

    nav_row = []
    if page > 0:
        kb.button(text="⬅️ Назад", callback_data=f"menu:watermark:{page - 1}")
        nav_row.append(1)
    kb.button(text=f"📄 {page + 1}/{total_pages}", callback_data="wm:noop")
    nav_row.append(1)
    if page < total_pages - 1:
        kb.button(text="Вперёд ➡️", callback_data=f"menu:watermark:{page + 1}")
        nav_row.append(1)

    kb.button(text="🔙 В главное меню", callback_data="menu:main")
    kb.adjust(1, 1, *([1] * len(chunk)), len(nav_row), 1)

    text = (
        f"💧 <b>Водяной знак под сообщениями</b>\n\n"
        f"ℹ️ <i>Водяной знак — это фирменная подпись, которая автоматически добавляется в самый низ каждого сообщения, отправленного ботом покупателю.</i>\n\n"
        f"🔘 <b>Статус:</b> {'🟢 Включено' if enabled else '🔴 Выключено'}\n"
        f"📝 <b>Текущий текст:</b>\n"
        f"<blockquote>{wm_text}</blockquote>\n\n"
        f"🎨 <b>Готовые шаблоны (нажмите, чтобы применить):</b>"
    )
    if is_edit:
        await target.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML")
    else:
        await target.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")


@router.callback_query(F.data.startswith("menu:watermark:"))
async def cb_watermark_menu(call: types.CallbackQuery):
    page = int(call.data.split(":")[2])
    await show_watermark_menu(call.message, page=page, is_edit=True)


@router.callback_query(F.data == "wm:noop")
async def cb_wm_noop(call: types.CallbackQuery):
    await call.answer()


@router.callback_query(F.data.startswith("wm:toggle:"))
async def cb_wm_toggle(call: types.CallbackQuery):
    page = int(call.data.split(":")[2])
    state = await toggle_setting("branding_enabled")
    await call.answer("🟢 Водяной знак включен" if state else "🔴 Водяной знак выключен")
    await show_watermark_menu(call.message, page=page, is_edit=True)


@router.callback_query(F.data.startswith("wm:tpl:"))
async def cb_wm_apply_tpl(call: types.CallbackQuery):
    _, _, idx_str, page_str = call.data.split(":")
    idx, page = int(idx_str), int(page_str)
    await set_setting("branding_text", WATERMARK_TEMPLATES[idx])
    await call.answer("✅ Шаблон применён!")
    await show_watermark_menu(call.message, page=page, is_edit=True)


@router.callback_query(F.data == "wm:edit")
async def cb_wm_edit(call: types.CallbackQuery, state: FSMContext):
    await state.set_state(SettingsWizard.waiting_branding_text)
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data="menu:watermark:0")
    await call.message.edit_text(
        "✏️ Введите свой текст водяного знака (поддерживается HTML, например <code>&lt;b&gt;жирный&lt;/b&gt;</code>):",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@router.message(SettingsWizard.waiting_branding_text)
async def proc_wm_edit(message: types.Message, state: FSMContext):
    await set_setting("branding_text", message.text.strip())
    await state.clear()
    await show_watermark_menu(message, page=0, is_edit=False)
