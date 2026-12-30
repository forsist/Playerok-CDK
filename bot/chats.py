import re
import aiosqlite
from aiogram import Router, types, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.database import DB_PATH, is_user_authorized
from bot.chat_ui import format_chat_history
from bot.states import ReplyWizard, ChatReplyState
from bot.keyboards import build_main_menu

router = Router()
CHATS_PER_PAGE = 10

# Кэш chat_id -> username собеседника, чтобы не показывать UUID
_CHAT_NAMES: dict[str, str] = {}


def _attach_file_links(messages: list[dict]) -> list[dict]:
    """Добавляет ссылку на изображение в текст сообщения, если есть вложение."""
    prepared = []
    for m in messages:
        node = dict(m)
        file_info = node.get("file") or {}
        file_url = file_info.get("url")
        if file_url:
            text = (node.get("text") or "").strip()
            link_line = f"🖼 Скрин: {file_url}"
            node["text"] = f"{text}\n{link_line}" if text else link_line
        prepared.append(node)
    return prepared


async def _resolve_chat_name(api, chat_id: str) -> str:
    """Возвращает ник собеседника из кэша или догружает из последних сообщений."""
    if chat_id in _CHAT_NAMES and _CHAT_NAMES[chat_id]:
        return _CHAT_NAMES[chat_id]
    try:
        info = await api.get_account_info()
        my_id = info.get("id")
        messages = await api.get_chat_messages(chat_id, limit=10)
        for m in messages:
            u = m.get("user") or {}
            if u.get("id") and u.get("id") != my_id and u.get("username"):
                _CHAT_NAMES[chat_id] = u["username"]
                return u["username"]
    except Exception:
        pass
    return "Покупатель"


async def _safe_edit(message: types.Message, text: str, reply_markup=None, parse_mode: str = "HTML"):
    try:
        await message.edit_text(
            text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            disable_web_page_preview=True,
        )
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            await message.answer(
                text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
                disable_web_page_preview=True,
            )


@router.callback_query(F.data == "rep:list")
async def cb_rep_list(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id, trigger_word, response_text, is_active FROM auto_replies ORDER BY id DESC")
        rows = await cur.fetchall()

    kb = InlineKeyboardBuilder()
    for r_id, trig, resp, active in rows:
        icon = "🟢" if active else "🔴"
        kb.button(text=f"{icon} {trig} → {resp[:20]}...", callback_data=f"rep:view:{r_id}")

    kb.button(text="➕ Добавить команду / автоответ", callback_data="rep:add")
    kb.button(text="🔙 В главное меню", callback_data="menu:main")
    kb.adjust(1)

    await _safe_edit(
        call.message,
        "💬 <b>Автоответчик по ключевым словам и командам</b>\n\n"
        "Например, покупатель пишет <code>!инструкция</code> — бот автоматически отправляет заданный текст.",
        reply_markup=kb.as_markup(),
    )


@router.callback_query(F.data.startswith("rep:view:"))
async def cb_rep_view(call: types.CallbackQuery):
    r_id = int(call.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT trigger_word, response_text, is_active FROM auto_replies WHERE id = ?", (r_id,))
        row = await cur.fetchone()
    if not row:
        return await call.answer("Не найдено", show_alert=True)

    trig, resp, active = row
    kb = InlineKeyboardBuilder()
    kb.button(text="🔴 Выключить" if active else "🟢 Включить", callback_data=f"rep:tog:{r_id}")
    kb.button(text="🗑 Удалить автоответ", callback_data=f"rep:del:{r_id}")
    kb.button(text="🔙 К списку", callback_data="rep:list")
    kb.adjust(1)

    await _safe_edit(
        call.message,
        f"💬 <b>Команда:</b> <code>{trig}</code>\n"
        f"🔘 <b>Статус:</b> {'🟢 Включен' if active else '🔴 Выключен'}\n\n"
        f"📄 <b>Текст ответа:</b>\n{resp}",
        reply_markup=kb.as_markup(),
    )


@router.callback_query(F.data.startswith("rep:tog:"))
async def cb_rep_tog(call: types.CallbackQuery):
    r_id = int(call.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE auto_replies SET is_active = 1 - is_active WHERE id = ?", (r_id,))
        await db.commit()
    await call.answer("Статус изменен")
    call.data = f"rep:view:{r_id}"
    await cb_rep_view(call)


@router.callback_query(F.data.startswith("rep:del:"))
async def cb_rep_del(call: types.CallbackQuery, state: FSMContext):
    r_id = int(call.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM auto_replies WHERE id = ?", (r_id,))
        await db.commit()
    await call.answer("🗑 Автоответ удален")
    await cb_rep_list(call, state)


@router.callback_query(F.data == "rep:add")
async def cb_rep_add(call: types.CallbackQuery, state: FSMContext):
    await state.set_state(ReplyWizard.waiting_trigger)
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data="rep:list")
    await _safe_edit(
        call.message,
        "✏️ Введи команду/триггер (например <code>!инструкция</code>):",
        reply_markup=kb.as_markup(),
    )


@router.message(ReplyWizard.waiting_trigger)
async def proc_rep_trigger(message: types.Message, state: FSMContext):
    await state.update_data(trigger=message.text.strip())
    await state.set_state(ReplyWizard.waiting_response)
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data="rep:list")
    await message.answer("📝 Отправь текст ответа покупателю:", reply_markup=kb.as_markup())


@router.message(ReplyWizard.waiting_response)
async def proc_rep_response(message: types.Message, state: FSMContext):
    data = await state.get_data()
    trig = data["trigger"]
    resp = message.text.strip()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR REPLACE INTO auto_replies (trigger_word, response_text, is_active) VALUES (?, ?, 1)", (trig, resp))
        await db.commit()
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="🔙 К автоответам", callback_data="rep:list")
    await message.answer(f"✅ Автоответ на <code>{trig}</code> сохранен!", reply_markup=kb.as_markup(), parse_mode="HTML")


@router.callback_query(F.data.startswith("chats:list:"))
async def cb_chats_list(call: types.CallbackQuery, api, pm):
    page = int(call.data.split(":")[2])
    await call.answer("Загружаю чаты...")
    try:
        deals = await api.get_recent_deals(limit=70)
    except Exception as e:
        return await _safe_edit(
            call.message,
            f"❌ Ошибка загрузки чатов: <code>{e}</code>",
            reply_markup=build_main_menu(pm=pm),
        )

    seen_chats = set()
    unique_chats = []
    for d in deals:
        chat_id = (d.get("chat") or {}).get("id")
        if not chat_id or chat_id in seen_chats:
            continue
        seen_chats.add(chat_id)
        username = (d.get("user") or {}).get("username") or "Покупатель"
        _CHAT_NAMES[chat_id] = username
        lot_name = ((d.get("item") or {}).get("name") or "")[:18]
        unique_chats.append((chat_id, username, lot_name))

    if not unique_chats:
        kb = InlineKeyboardBuilder()
        kb.button(text="🔙 В главное меню", callback_data="menu:main")
        return await _safe_edit(
            call.message,
            "💬 <b>Чаты со сделок</b>\n\n📭 В последних 70 сделках чаты не найдены.",
            reply_markup=kb.as_markup(),
        )

    total = len(unique_chats)
    total_pages = max(1, (total - 1) // CHATS_PER_PAGE + 1)
    page = max(0, min(page, total_pages - 1))
    start = page * CHATS_PER_PAGE
    chunk = unique_chats[start:start + CHATS_PER_PAGE]

    kb = InlineKeyboardBuilder()
    for chat_id, username, lot_name in chunk:
        label = f"👤 {username}" + (f" · {lot_name}" if lot_name else "")
        kb.button(text=label[:40], callback_data=f"chat:hist:{chat_id}")

    kb.button(text="⬅️", callback_data=f"chats:list:{max(0, page - 1)}")
    kb.button(text=f"📄 {page + 1}/{total_pages}", callback_data="wm:noop")
    kb.button(text="➡️", callback_data=f"chats:list:{min(total_pages - 1, page + 1)}")
    kb.button(text="🔄 Обновить", callback_data=f"chats:list:{page}")
    kb.button(text="🔙 В главное меню", callback_data="menu:main")
    kb.adjust(*([1] * len(chunk)), 3, 2)

    await _safe_edit(
        call.message,
        f"💬 <b>Чаты по последним 70 сделкам</b>\n\n"
        f"👥 <b>Найдено собеседников:</b> {total}\n"
        f"📄 <b>Страница:</b> {page + 1}/{total_pages}\n\n"
        f"👇 Нажмите на ник, чтобы открыть переписку и написать:",
        reply_markup=kb.as_markup(),
    )


@router.callback_query(F.data.startswith("deal:view:"))
async def cb_deal_view(call: types.CallbackQuery, api):
    deal_id = call.data.split(":")[2]
    await call.answer("Загружаю сделку...")
    d = await api.get_deal_by_id(deal_id)
    if not d:
        return await call.message.answer(f"🧾 Сделка <code>{deal_id}</code> не найдена в последних 60 заказах.", parse_mode="HTML")

    chat_id = (d.get("chat") or {}).get("id", "")
    buyer_name = (d.get("user") or {}).get("username") or "Покупатель"
    if chat_id:
        _CHAT_NAMES[chat_id] = buyer_name

    kb = InlineKeyboardBuilder()
    kb.button(text="💬 Написать", callback_data=f"chat:reply:{chat_id}")
    kb.button(text="📜 Просмотр чата", callback_data=f"chat:hist:{chat_id}")
    kb.button(text="🔗 Открыть сделку", url=f"https://playerok.com/deal/{deal_id}")
    kb.adjust(2, 1)

    await _safe_edit(
        call.message,
        f"🧾 <b>Сделка</b> <code>{deal_id}</code>\n\n"
        f"📊 <b>Статус:</b> <code>{d.get('status')}</code>\n"
        f"👤 <b>Покупатель:</b> {buyer_name}\n"
        f"📦 <b>Товар:</b> {(d.get('item') or {}).get('name', '—')}\n"
        f"💰 <b>Сумма:</b> {float(d.get('price') or 0):g}₽",
        reply_markup=kb.as_markup(),
    )


@router.callback_query(F.data.startswith("chat:presets:"))
async def cb_chat_presets(call: types.CallbackQuery):
    chat_id = call.data.split(":")[2]
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id, trigger_word FROM auto_replies WHERE is_active = 1 LIMIT 10")
        rows = await cur.fetchall()
    if not rows:
        return await call.answer("У вас нет сохранённых заготовок в Автоответчике", show_alert=True)

    kb = InlineKeyboardBuilder()
    for r_id, trig in rows:
        kb.button(text=f"📋 {trig}", callback_data=f"chat:sendpreset:{chat_id}:{r_id}")
    kb.button(text="🔙 Назад к чату", callback_data=f"chat:hist:{chat_id}")
    kb.adjust(1)
    await _safe_edit(
        call.message,
        "📋 <b>Выберите заготовку для отправки покупателю:</b>",
        reply_markup=kb.as_markup(),
    )


@router.callback_query(F.data.startswith("chat:sendpreset:"))
async def cb_chat_send_preset(call: types.CallbackQuery, api):
    _, _, chat_id, r_id = call.data.split(":")
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT response_text FROM auto_replies WHERE id = ?", (int(r_id),))
        row = await cur.fetchone()
    if not row:
        return await call.answer("Заготовка не найдена", show_alert=True)
    await api.send_message(chat_id, row[0], use_branding=True)
    await call.answer("✅ Заготовка отправлена!", show_alert=True)


@router.callback_query(F.data.startswith("chat:hist:"))
async def cb_chat_history(call: types.CallbackQuery, api):
    chat_id = call.data.split(":")[2]
    await call.answer("Загружаю историю...")
    try:
        info = await api.get_account_info()
        my_id = info.get("id")
        messages = await api.get_chat_messages(chat_id, limit=15)
        if not messages:
            kb = InlineKeyboardBuilder()
            kb.button(text="🔙 К чатам", callback_data="chats:list:0")
            return await _safe_edit(call.message, "📭 История сообщений пуста.", reply_markup=kb.as_markup())

        buyer_name = _CHAT_NAMES.get(chat_id) or "Покупатель"
        for m in messages:
            u = m.get("user") or {}
            if u.get("id") and u.get("id") != my_id and u.get("username"):
                buyer_name = u["username"]
                _CHAT_NAMES[chat_id] = buyer_name
                break

        prepared = _attach_file_links(messages)
        text = format_chat_history(messages=prepared, my_user_id=my_id, buyer_name=buyer_name)

        kb = InlineKeyboardBuilder()
        kb.button(text="✍️ Ответить в этот чат", callback_data=f"chat:reply:{chat_id}")
        kb.button(text="📋 Заготовки", callback_data=f"chat:presets:{chat_id}")
        kb.button(text="🔄 Обновить историю", callback_data=f"chat:hist:{chat_id}")
        kb.button(text="🔙 К чатам", callback_data="chats:list:0")
        kb.adjust(1, 2, 1)
        await _safe_edit(call.message, text, reply_markup=kb.as_markup())
    except Exception as e:
        await _safe_edit(call.message, f"❌ Не удалось загрузить историю: <code>{e}</code>")


@router.callback_query(F.data.startswith("chat:reply:"))
async def cb_chat_reply_btn(call: types.CallbackQuery, state: FSMContext, api):
    chat_id = call.data.split(":")[2]
    buyer_name = await _resolve_chat_name(api, chat_id)
    await state.update_data(chat_id=chat_id, buyer_name=buyer_name)
    await state.set_state(ChatReplyState.waiting_text)
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data=f"chat:hist:{chat_id}")
    await _safe_edit(
        call.message,
        f"✍️ Напиши сообщение для отправки пользователю <b>{buyer_name}</b>:",
        reply_markup=kb.as_markup(),
    )


@router.message(ChatReplyState.waiting_text)
async def proc_chat_reply_btn(message: types.Message, state: FSMContext, api):
    data = await state.get_data()
    chat_id = data["chat_id"]
    buyer_name = data.get("buyer_name", "покупателю")
    try:
        await api.send_message(chat_id, message.text, use_branding=True)
        await state.clear()
        await message.answer(f"✅ Сообщение отправлено пользователю <b>{buyer_name}</b>!", parse_mode="HTML")
    except Exception as e:
        await state.clear()
        await message.answer(f"❌ Ошибка отправки: <code>{e}</code>", parse_mode="HTML")


@router.message(F.reply_to_message)
async def handle_swipe_reply(message: types.Message, api):
    if not await is_user_authorized(message.from_user.id):
        return
    chat_id = None
    # Берём chat_id прямо из кнопок под уведомлением (без UUID в тексте)
    rm = message.reply_to_message.reply_markup
    if rm and rm.inline_keyboard:
        for row in rm.inline_keyboard:
            for btn in row:
                cb = btn.callback_data or ""
                if cb.startswith(("chat:reply:", "chat:hist:", "chat:presets:")):
                    chat_id = cb.split(":")[2]
                    break
            if chat_id:
                break
    # Запасной вариант для старых уведомлений с [uuid]
    if not chat_id:
        orig = message.reply_to_message.text or message.reply_to_message.html_text or ""
        match = re.search(r"\[([a-zA-Z0-9\-_]+)\]", orig)
        if match:
            chat_id = match.group(1)
    if not chat_id:
        return

    try:
        await api.send_message(chat_id, message.text, use_branding=True)
        await message.reply("✅ Отправлено в чат Playerok!")
    except Exception as e:
        await message.reply(f"❌ Ошибка отправки: <code>{e}</code>", parse_mode="HTML")