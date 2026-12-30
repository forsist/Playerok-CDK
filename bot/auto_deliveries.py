import html
import io
import aiosqlite
from aiogram import Router, types, F, Bot
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.database import (
    DB_PATH,
    get_all_delivery_rules,
    get_delivery_rule,
    get_rule_stock_items,
    add_rule_stock,
)
from bot.states import DeliveryWizard

router = Router()


def _format_buyer_preview(template: str, payload_text: str) -> str:
    tpl = template or "{лог выдачи}"
    if "{лог выдачи}" in tpl:
        out = tpl.replace("{лог выдачи}", payload_text)
    elif "{товар}" in tpl:
        out = tpl.replace("{товар}", payload_text)
    else:
        out = f"{tpl}\n\n{payload_text}" if tpl.strip() else payload_text
    return out.replace("{покупатель}", "Username").replace("{количество}", "1")


@router.callback_query(F.data == "deliv:hub")
async def cb_deliv_hub(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    single_rules = await get_all_delivery_rules("single")
    multi_rules = await get_all_delivery_rules("multi")

    kb = InlineKeyboardBuilder()
    kb.button(text=f"♾ Обычная автовыдача ({len(single_rules)} шт.)", callback_data="deliv:list:single")
    kb.button(text=f"📦 Мультивыдача ({len(multi_rules)} шт.)", callback_data="deliv:list:multi")
    kb.button(text="🔙 В главное меню", callback_data="menu:main")
    kb.adjust(1)

    await call.message.edit_text(
        "📦 <b>Выберите тип автовыдачи:</b>\n\n"
        "• <b>♾ Обычная автовыдача:</b> один фиксированный текст/ссылка отправляется каждому покупателю до бесконечности.\n"
        "• <b>📦 Мультивыдача:</b> загружаете список строк (текстом или <code>.txt</code>), бот выдаёт по 1 строке на каждую купленную единицу и удаляет выданные строки.",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("deliv:list:"))
async def cb_deliv_list(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    mode = call.data.split(":")[2]
    rules = await get_all_delivery_rules(mode)
    kb = InlineKeyboardBuilder()

    for r in rules:
        st_icon = "🟢" if r["is_active"] else "🔴"
        info_txt = f"{r['stock_count']} шт." if mode == "multi" else "♾"
        kb.button(text=f"{st_icon} {r['keyword']} ({info_txt})", callback_data=f"deliv:view:{r['id']}")

    btn_add_txt = "➕ Создать обычную автовыдачу" if mode == "single" else "➕ Создать мультивыдачу"
    kb.button(text=btn_add_txt, callback_data=f"deliv:new:{mode}")
    kb.button(text="🔙 К выбору типа выдачи", callback_data="deliv:hub")
    kb.adjust(1)

    title = "♾ Обычная автовыдача (бесконечная)" if mode == "single" else "📦 Мультивыдача (построчно со склада)"
    await call.message.edit_text(
        f"<b>{title}</b>\n\nВыберите правило для управления или создайте новое:",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("deliv:view:"))
async def cb_deliv_view(call: types.CallbackQuery, state: FSMContext):
    if state:
        await state.clear()
    rule_id = int(call.data.split(":")[2])
    r = await get_delivery_rule(rule_id)
    if not r:
        return await call.answer("Правило не найдено", show_alert=True)

    mode = r["mode"]
    st_txt = "🟢 Включено" if r["is_active"] else "🔴 Выключено"
    mode_name = "📦 МУЛЬТИ" if mode == "multi" else "♾ ОДИНАРНАЯ"
    template = r.get("template") or "{лог выдачи}"

    if mode == "multi":
        next_items = await get_rule_stock_items(rule_id, limit=1)
        next_raw = (next_items[0] if next_items else "").strip() or "— склад пуст —"
        stock_line = f"📦 <b>Осталось товаров:</b> <b>{r['stock_count']}</b>"
    else:
        next_raw = (r.get("single_content") or "").strip() or "— не задано —"
        stock_line = "📦 <b>Осталось товаров:</b> <b>♾</b>"

    # Ограничиваем длину превью, чтобы не упереться в лимит сообщения Telegram
    next_preview = next_raw if len(next_raw) <= 600 else next_raw[:600] + "…"
    buyer_preview = _format_buyer_preview(template, next_preview)
    if len(buyer_preview) > 800:
        buyer_preview = buyer_preview[:800] + "…"

    text = (
        f"✏️ <b>Редактирование авто-выдачи #{r['id']}</b>\n\n"
        f"Тип: {mode_name}\n"
        f"Статус: {st_txt}\n"
        f"🔑 Ключевые фразы: <code>{html.escape(r['keyword'])}</code>\n"
        f"🧩 Формат выдачи: <code>{html.escape(template)}</code>\n\n"
        f"{stock_line}\n"
        f"🔜 <b>Следующий товар:</b>\n"
        f"<blockquote>{html.escape(next_preview)}</blockquote>\n\n"
        f"👀 <b>Так увидит покупатель:</b>\n"
        f"<blockquote>{html.escape(buyer_preview)}</blockquote>\n\n"
        f"Выберите параметр для изменения ↓"
    )

    kb = InlineKeyboardBuilder()
    kb.button(text="🔴 Выключить" if r["is_active"] else "🟢 Включить", callback_data=f"deliv:tog:{rule_id}")
    if mode == "multi":
        kb.button(text="➕ Добавить товар (текст / .txt)", callback_data=f"deliv:stock:add:{rule_id}")
        kb.button(text="🔄 Обновить полностью (заменить)", callback_data=f"deliv:stock:rep:{rule_id}")
        kb.button(text="👁 Посмотреть остаток (первые 15 шт.)", callback_data=f"deliv:peek:{rule_id}")
    else:
        kb.button(text="✏️ Изменить текст выдачи", callback_data=f"deliv:stock:rep:{rule_id}")

    kb.button(text="🎨 Формат выдачи ({лог выдачи})", callback_data=f"deliv:tpl:{rule_id}")
    kb.button(text="🗑 Удалить авто-выдачу", callback_data=f"deliv:del:{rule_id}")
    kb.button(text="🔙 Назад к списку", callback_data=f"deliv:list:{mode}")
    kb.adjust(1)

    await call.message.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML")


@router.callback_query(F.data.startswith("deliv:peek:"))
async def cb_deliv_peek(call: types.CallbackQuery):
    rule_id = int(call.data.split(":")[2])
    items = await get_rule_stock_items(rule_id, limit=15)
    if not items:
        return await call.answer("📭 Склад по этому правилу пуст", show_alert=True)
    preview = "\n".join(f"{i+1}. <code>{html.escape(x)}</code>" for i, x in enumerate(items))
    await call.message.answer(f"👁 <b>Первые {len(items)} позиций на складе:</b>\n\n{preview}", parse_mode="HTML")
    await call.answer()


@router.callback_query(F.data.startswith("deliv:tog:"))
async def cb_deliv_toggle(call: types.CallbackQuery):
    rule_id = int(call.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE delivery_rules SET is_active = 1 - is_active WHERE id = ?", (rule_id,))
        await db.commit()
    await call.answer("Статус изменен")
    call.data = f"deliv:view:{rule_id}"
    await cb_deliv_view(call, None)


@router.callback_query(F.data.startswith("deliv:del:"))
async def cb_deliv_delete(call: types.CallbackQuery, state: FSMContext):
    rule_id = int(call.data.split(":")[2])
    r = await get_delivery_rule(rule_id)
    mode = r["mode"] if r else "multi"
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM delivery_rules WHERE id = ?", (rule_id,))
        await db.execute("DELETE FROM delivery_stock WHERE rule_id = ?", (rule_id,))
        await db.commit()
    await call.answer("🗑 Удалено")
    call.data = f"deliv:list:{mode}"
    await cb_deliv_list(call, state)


@router.callback_query(F.data.startswith("deliv:new:"))
async def cb_deliv_new(call: types.CallbackQuery, state: FSMContext):
    mode = call.data.split(":")[2]
    await state.update_data(mode=mode)
    await state.set_state(DeliveryWizard.waiting_keyword)
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data=f"deliv:list:{mode}")
    await call.message.edit_text(
        "🔑 <b>Шаг 1 из 3: Ключевое слово</b>\n\n"
        "Введи слово или фразу из названия лота на Playerok, к которому привязать эту автовыдачу:",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@router.message(DeliveryWizard.waiting_keyword)
async def proc_deliv_keyword(message: types.Message, state: FSMContext):
    kw = message.text.strip()
    data = await state.get_data()
    mode = data["mode"]
    await state.update_data(keyword=kw)
    await state.set_state(DeliveryWizard.waiting_content)

    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data=f"deliv:list:{mode}")

    if mode == "multi":
        txt = (
            f"📄 <b>Шаг 2 из 3: Загрузка товаров для «{html.escape(kw)}» (Мультивыдача)</b>\n\n"
            f"Отправь список товаров <b>сообщением</b> (каждый с новой строки) <b>ИЛИ прикрепи .txt файл</b>:"
        )
    else:
        txt = (
            f"📄 <b>Шаг 2 из 3: Текст выдачи для «{html.escape(kw)}» (Обычная выдача)</b>\n\n"
            f"Отправь текст/ссылку/инструкцию, которая будет отправляться каждому покупателю:"
        )
    await message.answer(txt, reply_markup=kb.as_markup(), parse_mode="HTML")


async def _extract_text_or_txt(message: types.Message, bot: Bot) -> str:
    if message.document and message.document.file_name.endswith(".txt"):
        file = await bot.get_file(message.document.file_id)
        buf = io.BytesIO()
        await bot.download_file(file.file_path, buf)
        return buf.getvalue().decode("utf-8", errors="ignore")
    return message.text or ""


@router.message(DeliveryWizard.waiting_content)
async def proc_deliv_content(message: types.Message, state: FSMContext, bot: Bot):
    raw = await _extract_text_or_txt(message, bot)
    if not raw.strip():
        return await message.answer("⚠️ Отправь текст или .txt файл!")

    data = await state.get_data()
    mode = data["mode"]
    await state.update_data(content=raw)
    await state.set_state(DeliveryWizard.waiting_template)

    kb = InlineKeyboardBuilder()
    kb.button(text="⏭ Оставить без обертки (только товар)", callback_data="deliv_tpl:default")
    kb.button(text="❌ Отмена", callback_data=f"deliv:list:{mode}")
    kb.adjust(1)

    await message.answer(
        "🎨 <b>Шаг 3 из 3: Шаблон оформления выдачи</b>\n\n"
        "Напиши текст вокруг тега <code>{лог выдачи}</code> (в начале, в конце или с двух сторон):\n\n"
        "<b>Пример:</b>\n"
        "<code>Спасибо за покупку!\n{лог выдачи}\nОставьте отзыв, пожалуйста!</code>",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


async def _save_new_delivery(target_msg: types.Message, state: FSMContext, template: str):
    data = await state.get_data()
    kw = data["keyword"]
    mode = data["mode"]
    content = data["content"]

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO delivery_rules (keyword, mode, template, single_content, is_active) VALUES (?, ?, ?, ?, 1)",
            (kw, mode, template, content if mode == "single" else ""),
        )
        cur = await db.execute("SELECT id FROM delivery_rules WHERE keyword = ?", (kw,))
        rule_id = (await cur.fetchone())[0]
        await db.commit()

    added_info = ""
    if mode == "multi":
        cnt = await add_rule_stock(rule_id, content.splitlines(), replace=True)
        added_info = f"\n📦 Загружено на склад: <b>{cnt} шт.</b>"

    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="⚙️ Открыть эту автовыдачу", callback_data=f"deliv:view:{rule_id}")
    kb.button(text="🔙 Назад к списку", callback_data=f"deliv:list:{mode}")
    kb.adjust(1)

    await target_msg.answer(
        f"✅ <b>Автовыдача по ключу «{html.escape(kw)}» создана!</b>{added_info}",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@router.callback_query(DeliveryWizard.waiting_template, F.data == "deliv_tpl:default")
async def cb_deliv_tpl_default(call: types.CallbackQuery, state: FSMContext):
    await _save_new_delivery(call.message, state, "{лог выдачи}")


@router.message(DeliveryWizard.waiting_template)
async def proc_deliv_template(message: types.Message, state: FSMContext):
    await _save_new_delivery(message, state, message.text.strip())


@router.callback_query(F.data.startswith("deliv:stock:"))
async def cb_deliv_stock_action(call: types.CallbackQuery, state: FSMContext):
    _, _, action, rule_id_str = call.data.split(":")
    rule_id = int(rule_id_str)
    await state.update_data(rule_id=rule_id, action=action)
    await state.set_state(DeliveryWizard.waiting_stock_update)

    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data=f"deliv:view:{rule_id}")

    title = (
        "➕ Добавление товара к текущему остатку"
        if action == "add"
        else "🔄 Полная замена товара (старый остаток удалится)"
    )
    await call.message.edit_text(
        f"<b>{title}</b>\n\nОтправь новые строки текстом или прикрепи <code>.txt</code> файл:",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@router.message(DeliveryWizard.waiting_stock_update)
async def proc_deliv_stock_update(message: types.Message, state: FSMContext, bot: Bot):
    raw = await _extract_text_or_txt(message, bot)
    if not raw.strip():
        return await message.answer("⚠️ Отправь текст или .txt файл!")

    data = await state.get_data()
    rule_id = data["rule_id"]
    action = data["action"]
    r = await get_delivery_rule(rule_id)

    if r["mode"] == "single":
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("UPDATE delivery_rules SET single_content = ? WHERE id = ?", (raw.strip(), rule_id))
            await db.commit()
        msg_txt = "✅ Текст обычной выдачи обновлен!"
    else:
        cnt = await add_rule_stock(rule_id, raw.splitlines(), replace=(action == "rep"))
        updated = await get_delivery_rule(rule_id)
        msg_txt = f"✅ Загружено <b>{cnt} шт.</b>! Теперь в выдаче: <b>{updated['stock_count']} шт.</b>"

    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="🔙 Вернуться к выдаче", callback_data=f"deliv:view:{rule_id}")
    await message.answer(msg_txt, reply_markup=kb.as_markup(), parse_mode="HTML")


@router.callback_query(F.data.startswith("deliv:tpl:"))
async def cb_deliv_tpl_edit(call: types.CallbackQuery, state: FSMContext):
    rule_id = int(call.data.split(":")[2])
    await state.update_data(rule_id=rule_id)
    await state.set_state(DeliveryWizard.waiting_template_edit)

    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data=f"deliv:view:{rule_id}")
    await call.message.edit_text(
        "🎨 Отправь новый шаблон с тегом <code>{лог выдачи}</code>:",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@router.message(DeliveryWizard.waiting_template_edit)
async def proc_deliv_tpl_edit(message: types.Message, state: FSMContext):
    data = await state.get_data()
    rule_id = data["rule_id"]
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE delivery_rules SET template = ? WHERE id = ?", (message.text.strip(), rule_id))
        await db.commit()
    await state.clear()

    kb = InlineKeyboardBuilder()
    kb.button(text="🔙 Вернуться к выдаче", callback_data=f"deliv:view:{rule_id}")
    await message.answer("✅ Шаблон оформления обновлен!", reply_markup=kb.as_markup())