from html import escape
from aiogram.fsm.state import State, StatesGroup
from aiogram import Router, types, F
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.database import get_setting, set_setting, toggle_setting
from bot.states import SettingsWizard

router = Router()

NOTIF_ITEMS = [
    ("notif_user_msg", "🔔 Новое сообщение от пользователя"),
    ("notif_sys_msg", "🔔 Новое системное сообщение"),
    ("notif_command", "🔔 Получена команда"),
    ("notif_new_deal", "🔔 Новая сделка"),
    ("notif_delivery", "🔔 Выдача товара из автовыдачи"),
    ("notif_bumped", "🔔 Товар поднят"),
    ("notif_review", "🔔 Новый отзыв"),
    ("notif_complaint", "🔔 Открытие и решение проблем по сделкам"),
    ("notif_deal_status", "🔔 Статус сделки изменился"),
]


class ReminderTime(StatesGroup):
    minutes = State()


async def show_reminder_menu(target: types.Message, is_edit: bool = True):
    enabled = await get_setting("auto_confirm_msg") == "1"
    reminder = await get_setting("confirm_reminder_text")
    first = await get_setting("reminder_first_minutes")
    repeat = await get_setting("reminder_repeat_minutes")
    interval = f"каждые {repeat} мин" if repeat != "0" else "выключены"
    kb = InlineKeyboardBuilder()
    kb.button(
        text="🔴 Выключить напоминание" if enabled else "🟢 Включить напоминание",
        callback_data="rem:toggle",
    )
    kb.button(text=f"⏳ Первое через {first} мин", callback_data="rem:first")
    kb.button(text=f"🔁 Повторы · {interval}", callback_data="rem:repeat")
    kb.button(text="✏️ Изменить текст напоминания", callback_data="rem:edit")
    kb.button(text="🔙 В главное меню", callback_data="menu:main")
    kb.adjust(1)

    text = (
        f"🔔 <b>Автонапоминание о подтверждении и отзыве</b>\n\n"
        f"🔘 <b>Статус:</b> {'🟢 Включено' if enabled else '🔴 Выключено'}\n"
        f"Первое через {first} мин после вашей отправки. Повторы — {interval}.\n"
        "Пока открыт спор, бот молчит. После подтверждения или возврата напоминания прекращаются.\n\n"
        "📝 <b>Текст отдельного сообщения</b>\n"
        f"<blockquote>{escape(reminder)}</blockquote>"
    )
    if is_edit:
        await target.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML")
    else:
        await target.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")


@router.callback_query(F.data == "menu:reminder")
async def cb_reminder_menu(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await show_reminder_menu(call.message, is_edit=True)


@router.callback_query(F.data == "rem:toggle")
async def cb_rem_toggle(call: types.CallbackQuery):
    state = await toggle_setting("auto_confirm_msg")
    await call.answer("🟢 Включено" if state else "🔴 Выключено")
    await show_reminder_menu(call.message, is_edit=True)


@router.callback_query(F.data.in_({"rem:first", "rem:repeat"}))
async def cb_rem_time(call: types.CallbackQuery, state: FSMContext):
    first = call.data == "rem:first"
    await state.set_state(ReminderTime.minutes)
    await state.update_data(first=first)
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data="menu:reminder")
    await call.message.edit_text(
        "Через сколько минут после вашей отправки напомнить впервые? Введите от 1 до 43200."
        if first else "Через сколько минут повторять напоминание? Введите от 1 до 43200 или 0, чтобы отключить повторы.",
        reply_markup=kb.as_markup(),
    )


@router.message(ReminderTime.minutes)
async def proc_rem_time(message: types.Message, state: FSMContext):
    first = (await state.get_data())["first"]
    raw = (message.text or "").strip()
    low = 1 if first else 0
    if not raw.isdecimal() or len(raw) > 5 or not low <= int(raw) <= 43200:
        return await message.answer(f"Введите целое число от {low} до 43200 минут.")
    await set_setting("reminder_first_minutes" if first else "reminder_repeat_minutes", str(int(raw)))
    await state.clear()
    await show_reminder_menu(message, is_edit=False)


@router.callback_query(F.data == "rem:edit")
async def cb_rem_edit(call: types.CallbackQuery, state: FSMContext):
    await state.set_state(SettingsWizard.waiting_reminder_text)
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data="menu:reminder")
    await call.message.edit_text(
        "✏️ Отправь новый текст напоминания о подтверждении заказа и отзыве:",
        reply_markup=kb.as_markup(),
    )


@router.message(SettingsWizard.waiting_reminder_text)
async def proc_rem_edit(message: types.Message, state: FSMContext):
    text = (message.text or "").strip()
    if not 1 <= len(text) <= 2000:
        return await message.answer("Отправьте текст от 1 до 2000 символов.")
    await set_setting("confirm_reminder_text", text)
    await state.clear()
    await show_reminder_menu(message, is_edit=False)


async def show_notifs_menu(target: types.Message):
    kb = InlineKeyboardBuilder()
    for key, label in NOTIF_ITEMS:
        is_on = await get_setting(key) == "1"
        status_icon = "🔊" if is_on else "🔇"
        kb.button(text=f"{status_icon} {label}", callback_data=f"notif:tog:{key}")

    kb.button(text="🔊 Включить все", callback_data="notif:all:1")
    kb.button(text="🔇 Замьютить все", callback_data="notif:all:0")
    kb.button(text="🔙 В главное меню", callback_data="menu:main")
    kb.adjust(*([1] * len(NOTIF_ITEMS)), 2, 1)

    await target.edit_text(
        "📢 <b>Типы уведомлений:</b>\n\n"
        "Нажмите на любой пункт, чтобы включить (🔊) или замьютить (🔇) уведомления этого типа:",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "menu:notifs")
async def cb_notifs_menu(call: types.CallbackQuery):
    await show_notifs_menu(call.message)


@router.callback_query(F.data.startswith("notif:tog:"))
async def cb_notif_toggle(call: types.CallbackQuery):
    key = call.data.split(":")[2]
    state = await toggle_setting(key)
    await call.answer("🔊 Уведомление включено" if state else "🔇 Уведомление замьючено")
    await show_notifs_menu(call.message)


@router.callback_query(F.data.startswith("notif:all:"))
async def cb_notif_all(call: types.CallbackQuery):
    val = call.data.split(":")[2]
    for key, _ in NOTIF_ITEMS:
        await set_setting(key, val)
    await call.answer("🔊 Все уведомления включены" if val == "1" else "🔇 Все уведомления замьючены")
    await show_notifs_menu(call.message)
