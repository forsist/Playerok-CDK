import re
from html import escape
import aiosqlite
from aiogram import Router, types, F
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.database import (
    DB_PATH,
    is_user_authorized,
    get_setting,
    set_setting,
    toggle_setting,
    get_keyword_list,
)
from bot.states import FeatureKeywordWizard, SettingsWizard

router = Router()
RELIST_TARIFFS = {
    "playerok": ("Как на Playerok", "Для премиум-лотов бот сохраняет «Премиум». Для остальных выбирает самый дешёвый тариф."),
    "premium": ("Только Премиум", "Бот выставляет все выбранные товары только по тарифу «Премиум»."),
    "cheapest": ("Самый дешёвый", "Бот выбирает самый дешёвый доступный тариф для всех товаров."),
}


async def _authorized(event):
    message = event.message if isinstance(event, types.CallbackQuery) else event
    return bool(message and message.chat.type == "private" and await is_user_authorized(event.from_user.id))


router.callback_query.filter(_authorized)
router.message.filter(_authorized)


async def show_feature_menu(target: types.Message, feature: str, is_edit: bool = True):
    kb = InlineKeyboardBuilder()

    if feature == "bump":
        enabled = await get_setting("auto_bump") == "1"
        f_mode = await get_setting("bump_filter_mode")
        s_mode = await get_setting("bump_schedule_mode")
        hours = await get_setting("bump_interval_hours")
        timings = await get_setting("bump_timings_msk")
        kw_list = await get_keyword_list("bump")

        list_label = "🚫 Исключения" if f_mode == "all" else "✅ Включённые"
        sched_label = "⏱ Интервальный" if s_mode == "interval" else "🕒 По таймингу (МСК)"

        kb.button(text=f"Статус: {'🟢 Включено' if enabled else '🔴 Выключено'}", callback_data="feat:tog:bump")
        kb.button(text=f"Поднимать: {'Все товары' if f_mode == 'all' else 'Указанные товары'}", callback_data="feat:fmode:bump")
        kb.button(text=f"{list_label} ({len(kw_list)} шт.)", callback_data="feat:kwlist:bump")
        kb.button(text=f"Режим: {sched_label}", callback_data="feat:smode:bump")
        if s_mode == "interval":
            kb.button(text=f"⏳ Интервал: {hours} ч. (изменить)", callback_data="feat:set:bump_hours")
        else:
            kb.button(text=f"⏰ Тайминги МСК (изменить)", callback_data="feat:set:bump_timings")
        kb.button(text="🔙 В главное меню", callback_data="menu:main")
        kb.adjust(1)

        sched_desc = (
            f"⏱ <b>Интервал:</b> каждые <code>{hours} ч.</code>"
            if s_mode == "interval"
            else f"🕒 <b>Тайминги (МСК):</b> <code>{timings}</code>"
        )
        text = (
            f"⬆️ <b>Настройка автоподнятия лотов</b>\n\n"
            f"🔘 <b>Статус:</b> {'🟢 Включено' if enabled else '🔴 Выключено'}\n"
            f"📦 <b>Поднимать:</b> {'Все товары (кроме исключений)' if f_mode == 'all' else 'Только указанные товары'}\n"
            f"🎛 <b>Режим:</b> {sched_label}\n"
            f"{sched_desc}"
        )

    elif feature == "relist":
        enabled = await get_setting("auto_relist") == "1"
        exp_on = await get_setting("relist_expired") == "1"
        f_mode = await get_setting("relist_filter_mode")
        max_cost = await get_setting("max_relist_cost")
        tariff, explanation = RELIST_TARIFFS.get(await get_setting("relist_tariff"), RELIST_TARIFFS["playerok"])
        kw_list = await get_keyword_list("relist")

        list_label = "🚫 Исключения" if f_mode == "all" else "✅ Включённые"

        kb.button(text=f"Статус: {'🟢 Включено' if enabled else '🔴 Выключено'}", callback_data="feat:tog:relist")
        kb.button(text=f"Истекшие: {'🟢 Включено' if exp_on else '🔴 Выключено'}", callback_data="feat:exp:relist")
        kb.button(text=f"Восстанавливать: {'Все товары' if f_mode == 'all' else 'Указанные товары'}", callback_data="feat:fmode:relist")
        kb.button(text=f"{list_label} ({len(kw_list)} шт.)", callback_data="feat:kwlist:relist")
        kb.button(text=f"⭐ Тариф: {tariff}", callback_data="feat:tariff:relist")
        kb.button(text=f"💰 Лимит цены: {max_cost} ₽ (изменить)", callback_data="set:relist_limit")
        kb.button(text="🔙 В главное меню", callback_data="menu:main")
        kb.adjust(1)

        text = (
            f"♻️ <b>Настройка автовыставления</b>\n\n"
            f"🔘 <b>Статус:</b> {'🟢 Включено' if enabled else '🔴 Выключено'}\n"
            f"⌛ <b>Истекшие:</b> {'🟢 Включено' if exp_on else '🔴 Выключено'}\n"
            f"📦 <b>Восстанавливать:</b> {'Все товары (кроме исключений)' if f_mode == 'all' else 'Только указанные товары'}\n"
            f"⭐ <b>Тариф:</b> {tariff}\n"
            f"💰 <b>Лимит за одну публикацию:</b> <code>{escape(max_cost)} ₽</code>\n\n"
            f"{explanation} При лимите 0 ₽ платная публикация отключена."
            + ("\n\n⚠️ Добавьте ключевые слова или выберите «Все товары»."
               if f_mode == "selected" and not kw_list else "")
        )

    else:
        enabled = await get_setting("auto_confirm") == "1"
        f_mode = await get_setting("confirm_filter_mode")
        kw_list = await get_keyword_list("confirm")

        list_label = "🚫 Исключения" if f_mode == "all" else "✅ Включённые"

        kb.button(text=f"Статус: {'🟢 Включено' if enabled else '🔴 Выключено'}", callback_data="feat:tog:confirm")
        kb.button(text=f"Подтверждать: {'Все товары' if f_mode == 'all' else 'Указанные товары'}", callback_data="feat:fmode:confirm")
        kb.button(text=f"{list_label} ({len(kw_list)} шт.)", callback_data="feat:kwlist:confirm")
        kb.button(text="🔙 В главное меню", callback_data="menu:main")
        kb.adjust(1)

        text = (
            f"✅ <b>Настройка автоподтверждения сделок</b>\n\n"
            f"🔘 <b>Статус:</b> {'🟢 Включено' if enabled else '🔴 Выключено'}\n"
            f"📦 <b>Подтверждать:</b> {'Все товары (кроме исключений)' if f_mode == 'all' else 'Только указанные товары'}"
        )

    if is_edit:
        await target.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML")
    else:
        await target.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")


@router.callback_query(F.data.in_({"feat:bump", "feat:relist", "feat:confirm"}))
async def cb_feature_open(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await show_feature_menu(call.message, call.data.split(":")[1], is_edit=True)


@router.callback_query(F.data.startswith("feat:tog:"))
async def cb_feature_toggle(call: types.CallbackQuery):
    feature = call.data.split(":")[2]
    key_map = {"bump": "auto_bump", "relist": "auto_relist", "confirm": "auto_confirm"}
    state = await toggle_setting(key_map[feature])
    await call.answer("🟢 Включено" if state else "🔴 Выключено")
    await show_feature_menu(call.message, feature, is_edit=True)


@router.callback_query(F.data == "feat:tariff:relist")
async def cb_relist_tariff(call: types.CallbackQuery):
    current = await get_setting("relist_tariff")
    kb = InlineKeyboardBuilder()
    for mode, (title, _) in RELIST_TARIFFS.items():
        kb.button(text=("✅ " if mode == current else "") + title, callback_data=f"relist:tariff:{mode}")
    kb.button(text="🔙 Назад", callback_data="feat:relist")
    kb.adjust(1)
    await call.answer()
    await call.message.edit_text(
        "⭐ <b>Тариф автовыставления</b>\n\n"
        + "\n\n".join(f"<b>{title}</b>\n{description}" for title, description in RELIST_TARIFFS.values())
        + "\n\nЛимит цены действует для любого тарифа.",
        reply_markup=kb.as_markup(), parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("relist:tariff:"))
async def cb_select_relist_tariff(call: types.CallbackQuery):
    mode = call.data.split(":")[-1]
    if mode not in RELIST_TARIFFS:
        return await call.answer("Неизвестный тариф", show_alert=True)
    await set_setting("relist_tariff", mode)
    await call.answer("Тариф сохранён")
    await show_feature_menu(call.message, "relist")


@router.callback_query(F.data == "feat:exp:relist")
async def cb_relist_expired_toggle(call: types.CallbackQuery):
    state = await toggle_setting("relist_expired")
    await call.answer("🟢 Восстановление истекших включено" if state else "🔴 Выключено")
    await show_feature_menu(call.message, "relist", is_edit=True)


@router.callback_query(F.data.startswith("feat:fmode:"))
async def cb_feature_fmode(call: types.CallbackQuery):
    feature = call.data.split(":")[2]
    key_map = {"bump": "bump_filter_mode", "relist": "relist_filter_mode", "confirm": "confirm_filter_mode"}
    cur = await get_setting(key_map[feature])
    await set_setting(key_map[feature], "selected" if cur == "all" else "all")
    await call.answer("Режим фильтра изменён")
    await show_feature_menu(call.message, feature, is_edit=True)


@router.callback_query(F.data == "feat:smode:bump")
async def cb_bump_smode(call: types.CallbackQuery):
    cur = await get_setting("bump_schedule_mode")
    await set_setting("bump_schedule_mode", "timing" if cur == "interval" else "interval")
    await call.answer("Режим поднятия изменён")
    await show_feature_menu(call.message, "bump", is_edit=True)


@router.callback_query(F.data == "feat:set:bump_hours")
async def cb_set_bump_hours(call: types.CallbackQuery, state: FSMContext):
    await state.set_state(SettingsWizard.waiting_bump_hours)
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data="feat:bump")
    await call.message.edit_text(
        "⏳ Введите интервал автоподнятия в часах (например <code>1</code>, <code>2</code> или <code>0.5</code>):",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@router.message(SettingsWizard.waiting_bump_hours)
async def proc_bump_hours(message: types.Message, state: FSMContext):
    val = message.text.strip().replace(",", ".")
    try:
        hours = float(val)
        if hours <= 0:
            raise ValueError
    except ValueError:
        return await message.answer("❌ Введите корректное число часов (например <code>2</code>):", parse_mode="HTML")
    await set_setting("bump_interval_hours", str(hours))
    await state.clear()
    await show_feature_menu(message, "bump", is_edit=False)


@router.callback_query(F.data == "feat:set:bump_timings")
async def cb_set_bump_timings(call: types.CallbackQuery, state: FSMContext):
    await state.set_state(SettingsWizard.waiting_bump_timings)
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data="feat:bump")
    await call.message.edit_text(
        "🕒 Введите время поднятия по <b>МСК</b> через запятую:\n\n<i>Пример:</i> <code>09:00, 13:30, 18:00, 22:15</code>",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@router.message(SettingsWizard.waiting_bump_timings)
async def proc_bump_timings(message: types.Message, state: FSMContext):
    raw = message.text.strip()
    parts = [p.strip() for p in raw.split(",") if re.match(r"^\d{1,2}:\d{2}$", p.strip())]
    if not parts:
        return await message.answer(
            "❌ Неверный формат времени. Укажите ЧЧ:ММ через запятую (например <code>10:00, 16:00, 21:00</code>):",
            parse_mode="HTML",
        )
    normalized = ", ".join(f"{int(p.split(':')[0]):02d}:{int(p.split(':')[1]):02d}" for p in parts)
    await set_setting("bump_timings_msk", normalized)
    await state.clear()
    await show_feature_menu(message, "bump", is_edit=False)


@router.callback_query(F.data.startswith("feat:kwlist:"))
async def cb_feature_kwlist(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    feature = call.data.split(":")[2]
    key_map = {"bump": "bump_filter_mode", "relist": "relist_filter_mode", "confirm": "confirm_filter_mode"}
    f_mode = await get_setting(key_map[feature])
    list_title = "🚫 Слова-исключения" if f_mode == "all" else "✅ Включённые слова"
    items = await get_keyword_list(feature)

    kb = InlineKeyboardBuilder()
    for kw_id, kw in items:
        kb.button(text=f"🗑 {kw}", callback_data=f"feat:kwdel:{feature}:{kw_id}")
    kb.button(text="➕ Добавить ключевое слово", callback_data=f"feat:kwadd:{feature}")
    kb.button(text="🔙 Назад", callback_data=f"feat:{feature}")
    kb.adjust(1)

    desc = (
        "Товары, содержащие эти слова в названии, будут <b>пропускаться</b>."
        if f_mode == "all"
        else "Обрабатываться будут <b>только</b> товары, содержащие эти слова в названии."
    )
    await call.message.edit_text(f"<b>{list_title}</b>\n\n{desc}", reply_markup=kb.as_markup(), parse_mode="HTML")


@router.callback_query(F.data.startswith("feat:kwadd:"))
async def cb_feature_kwadd(call: types.CallbackQuery, state: FSMContext):
    feature = call.data.split(":")[2]
    await state.update_data(feature=feature)
    await state.set_state(FeatureKeywordWizard.waiting_keyword)
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data=f"feat:kwlist:{feature}")
    await call.message.edit_text("✏️ Введите ключевое слово из названия лота:", reply_markup=kb.as_markup())


@router.message(FeatureKeywordWizard.waiting_keyword)
async def proc_feature_kwadd(message: types.Message, state: FSMContext):
    data = await state.get_data()
    feature = data["feature"]
    kw = (message.text or "").strip()
    if not kw:
        return await message.answer("Пришлите непустое ключевое слово.")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO keyword_exceptions (feature, keyword) VALUES (?, ?)", (feature, kw))
        await db.commit()
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="🔙 К списку слов", callback_data=f"feat:kwlist:{feature}")
    await message.answer(f"✅ Ключевое слово <b>«{escape(kw)}»</b> добавлено!", reply_markup=kb.as_markup(), parse_mode="HTML")


@router.callback_query(F.data.startswith("feat:kwdel:"))
async def cb_feature_kwdel(call: types.CallbackQuery, state: FSMContext):
    _, _, feature, kw_id = call.data.split(":")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM keyword_exceptions WHERE id = ?", (int(kw_id),))
        await db.commit()
    await call.answer("🗑 Удалено")
    await cb_feature_kwlist(call.model_copy(update={"data": f"feat:kwlist:{feature}"}), state)


@router.callback_query(F.data == "set:relist_limit")
async def cb_set_relist_limit(call: types.CallbackQuery, state: FSMContext):
    await state.set_state(SettingsWizard.waiting_relist_limit)
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data="feat:relist")
    await call.message.edit_text(
        "💰 Введите максимальную стоимость перевыставления в рублях (например <code>0</code> — только бесплатно, или <code>15</code>):",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@router.message(SettingsWizard.waiting_relist_limit)
async def proc_relist_limit(message: types.Message, state: FSMContext):
    value = (message.text or "").strip().replace(",", ".")
    if not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?", value):
        return await message.answer("Введите неотрицательную сумму в рублях, например 0 или 15,50.")
    await set_setting("max_relist_cost", value)
    await state.clear()
    await show_feature_menu(message, "relist", is_edit=False)
