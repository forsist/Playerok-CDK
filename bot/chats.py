from hashlib import blake2s
from html import escape
import aiosqlite
from aiogram import Router, types, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.chat_media import MAX_IMAGE, image_type
from core.database import DB_PATH, is_user_authorized
from bot.chat_ui import format_chat_history, format_outgoing_message
from bot.states import ReplyWizard, ChatReplyState
from bot.keyboards import build_main_menu

router = Router()
CHATS_PER_PAGE = 10
IMAGE_LOOKUP_LIMIT = 24

# Кэш chat_id -> username собеседника, чтобы не показывать UUID
_CHAT_NAMES: dict[str, str] = {}


async def _check_chat_access(call: types.CallbackQuery) -> bool:
    if call.message and call.message.chat.type == "private" and await is_user_authorized(call.from_user.id):
        return True
    await call.answer("Войдите в личном чате с ботом через /start.", show_alert=True)
    return False


def image_callback(chat_id: str, message_id: str, index: int = 0) -> str:
    # Два UUID не помещаются в 64 байта Telegram. Не кладём в кнопку URL
    # или порядковый номер сообщения, который изменится при обновлении чата.
    token = blake2s(f"{message_id}:{index}".encode(), digest_size=8).hexdigest()
    return f"chat:img:{chat_id}:{token}"


def _image_urls(message: dict) -> list[str]:
    attachments = [message.get("file"), *(message.get("images") or []), *(message.get("attachments") or [])]
    return list(dict.fromkeys(f["url"] for f in attachments
                              if isinstance(f, dict) and isinstance(f.get("url"), str) and f["url"]))


def _history_images(chat_id: str, messages: list[dict]):
    prepared = []
    callbacks = []
    for m in messages:
        node = dict(m)
        labels = []
        for index, _ in enumerate(_image_urls(m)):
            if not m.get("id") or len(callbacks) >= 90:
                break
            callbacks.append(image_callback(chat_id, m["id"], index))
            labels.append(f"🖼 №{len(callbacks)}")
        if labels:
            node["text"] = "  ".join(labels) + "\n" + (m.get("text") or "")
        prepared.append(node)
    return prepared, callbacks


async def _resolve_chat_name(api, chat_id: str) -> str:
    """Возвращает ник собеседника из кэша или догружает из последних сообщений."""
    if chat_id in _CHAT_NAMES and _CHAT_NAMES[chat_id]:
        return _CHAT_NAMES[chat_id]
    try:
        my_id = getattr(api, "my_user_id", None) or (await api.get_account_info()).get("id")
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
        return await message.edit_text(
            text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            disable_web_page_preview=True,
        )
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            return await message.answer(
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
    if not await _check_chat_access(call):
        return
    page = int(call.data.split(":")[2])
    await call.answer("Загружаю чаты...")
    try:
        deals = await api.sales_page_data(refresh=call.data.endswith(":refresh"))
    except Exception:
        return await _safe_edit(
            call.message,
            "Не удалось загрузить чаты Playerok. Попробуйте позже.",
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
            "💬 <b>Чаты со сделок</b>\n\n📭 В последних 100 сделках чаты не найдены.",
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
    kb.button(text="🔄 Обновить", callback_data=f"chats:list:{page}:refresh")
    kb.button(text="🔙 В главное меню", callback_data="menu:main")
    kb.adjust(*([1] * len(chunk)), 3, 2)

    await _safe_edit(
        call.message,
        f"💬 <b>Чаты по последним 100 сделкам</b>\n\n"
        f"👥 <b>Найдено собеседников:</b> {total}\n"
        f"📄 <b>Страница:</b> {page + 1}/{total_pages}\n\n"
        f"👇 Нажмите на ник, чтобы открыть переписку и написать:",
        reply_markup=kb.as_markup(),
    )


@router.callback_query(F.data.startswith("chat:deals:"))
async def cb_chat_deals(call: types.CallbackQuery, api):
    from bot.deals import show_deal, status_label

    if not await _check_chat_access(call):
        return
    _, _, chat_id, page = call.data.split(":")
    await call.answer()
    try:
        deals = await api.sales_page_data()
    except Exception:
        return await call.message.answer("Не удалось загрузить сделки. Попробуйте позже.")
    matched = [(i // CHATS_PER_PAGE, d) for i, d in enumerate(deals)
               if (d.get("chat") or {}).get("id") == chat_id]
    if len(matched) == 1:
        deal_page, deal = matched[0]
        return await show_deal(call.message, deal, page=deal_page)

    kb = InlineKeyboardBuilder()
    pages = max(1, (len(matched) + CHATS_PER_PAGE - 1) // CHATS_PER_PAGE)
    page = max(0, min(int(page), pages - 1))
    start = page * CHATS_PER_PAGE
    for deal_page, deal in matched[start:start + CHATS_PER_PAGE]:
        item = (deal.get("item") or {}).get("name") or "Товар"
        marker = status_label(deal).split()[0]
        kb.button(text=f"{marker} #{deal['id'][:6]} · {item[:32]} · {deal.get('price') or 0:g} ₽",
                  callback_data=f"deal:view:{deal['id']}:{deal_page}")
    if page > 0:
        kb.button(text="⬅️ Предыдущие", callback_data=f"chat:deals:{chat_id}:{page - 1}")
    if page + 1 < pages:
        kb.button(text="Следующие ➡️", callback_data=f"chat:deals:{chat_id}:{page + 1}")
    kb.button(text="📜 Вернуться в чат", callback_data=f"chat:hist:{chat_id}")
    kb.adjust(1)
    title = (f"🧾 <b>Сделки в этом чате</b> · {page + 1}/{pages}\nВыберите заказ."
             if matched else "В последних 100 заказах нет сделок с этим чатом.")
    await _safe_edit(call.message, title, reply_markup=kb.as_markup())


def _reply_keyboard(chat_id):
    kb = InlineKeyboardBuilder()
    kb.button(text="📜 Просмотр чата", callback_data=f"chat:hist:{chat_id}")
    kb.button(text="✍️ Написать", callback_data=f"chat:reply:{chat_id}")
    return kb.as_markup()


@router.callback_query(F.data.startswith("chat:presets:"))
async def cb_chat_presets(call: types.CallbackQuery):
    if not await _check_chat_access(call):
        return
    chat_id = call.data.split(":")[2]
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id, trigger_word FROM auto_replies WHERE is_active = 1 LIMIT 10")
        rows = await cur.fetchall()
    if not rows:
        return await call.answer("У вас нет сохранённых заготовок в Автоответчике", show_alert=True)

    await call.answer()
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
    if not await _check_chat_access(call):
        return
    _, _, chat_id, r_id = call.data.split(":")
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT response_text FROM auto_replies WHERE id = ? AND is_active = 1", (int(r_id),))
        row = await cur.fetchone()
    if not row:
        return await call.answer("Заготовка не найдена", show_alert=True)
    await call.answer()
    try:
        if not await api.send_message(chat_id, row[0], use_branding=True):
            raise RuntimeError("Нет подтверждения от Playerok")
    except Exception:
        return await call.message.answer("Отправка не подтверждена. Перед повтором проверьте чат.",
                                         reply_markup=_reply_keyboard(chat_id))
    text = format_outgoing_message(_CHAT_NAMES.get(chat_id, "Покупатель"), row[0])
    await _safe_edit(call.message, text, reply_markup=_reply_keyboard(chat_id))


@router.callback_query(F.data.startswith("chat:hist:"))
async def cb_chat_history(call: types.CallbackQuery, api, state: FSMContext):
    if not await _check_chat_access(call):
        return
    chat_id = call.data.split(":")[2]
    if await state.get_state() == ChatReplyState.waiting_text.state:
        await state.clear()
    await call.answer()
    try:
        my_id = getattr(api, "my_user_id", None) or (await api.get_account_info()).get("id")
        messages = await api.get_chat_messages(chat_id, limit=15)
    except Exception:
        return await _safe_edit(call.message, "Не удалось загрузить историю. Попробуйте ещё раз.",
                                reply_markup=_reply_keyboard(chat_id))

    buyer_name = _CHAT_NAMES.get(chat_id) or "Покупатель"
    for m in messages:
        user = m.get("user") or {}
        if user.get("id") and user["id"] != my_id and user.get("username"):
            buyer_name = user["username"]
            _CHAT_NAMES[chat_id] = buyer_name
            break

    prepared, callbacks = _history_images(chat_id, messages)
    text = format_chat_history(messages=prepared, my_user_id=my_id, buyer_name=buyer_name)
    kb = InlineKeyboardBuilder()
    kb.button(text="✍️ Написать", callback_data=f"chat:reply:{chat_id}")
    kb.button(text="🧾 Просмотр сделки", callback_data=f"chat:deals:{chat_id}:0")
    kb.button(text="📋 Заготовки", callback_data=f"chat:presets:{chat_id}")
    kb.button(text="🔄 Обновить", callback_data=f"chat:hist:{chat_id}")
    for i, callback in enumerate(callbacks, start=1):
        kb.button(text=f"🖼 Скрин №{i}", callback_data=callback)
    kb.adjust(2, 2, 3)
    kb.row(types.InlineKeyboardButton(text="🔙 К чатам", callback_data="chats:list:0"))
    await _safe_edit(call.message, text, reply_markup=kb.as_markup())


def _image_filename(data):
    kind = image_type(data)
    return "screen.jpg" if kind == "jpeg" else "screen." + kind


@router.callback_query(F.data.startswith("chat:img:"))
async def cb_chat_image(call: types.CallbackQuery, api):
    if not await _check_chat_access(call):
        return
    chat_id = call.data.split(":")[2]
    await call.answer("Загружаю изображение…")
    try:
        messages = await api.get_chat_messages(chat_id, limit=IMAGE_LOOKUP_LIMIT)
        for msg in messages:
            for index, url in enumerate(_image_urls(msg)):
                if not msg.get("id") or call.data != image_callback(chat_id, msg["id"], index):
                    continue
                data = await api.get_chat_image(url)
                filename = _image_filename(data)
                caption = (msg.get("text") or "").strip()[:450] or "🖼 Скриншот из чата Playerok"
                kwargs = dict(caption=caption, parse_mode=None, reply_markup=_reply_keyboard(chat_id))
                if not filename.endswith(".webp"):
                    try:
                        return await call.message.answer_photo(types.BufferedInputFile(data, filename), **kwargs)
                    except TelegramBadRequest:
                        # Telegram может отклонить фото с нестандартными пропорциями.
                        pass
                return await call.message.answer_document(types.BufferedInputFile(data, filename), **kwargs)
    except Exception:
        return await call.message.answer("Не удалось открыть скриншот. Попробуйте обновить историю чата.",
                                         reply_markup=_reply_keyboard(chat_id))
    await call.message.answer(f"Скриншот не найден в последних {IMAGE_LOOKUP_LIMIT} сообщениях этого чата.",
                              reply_markup=_reply_keyboard(chat_id))


@router.callback_query(F.data.startswith("chat:reply:"))
async def cb_chat_reply_btn(call: types.CallbackQuery, state: FSMContext, api):
    if not await _check_chat_access(call):
        return
    chat_id = call.data.split(":")[2]
    await call.answer()
    buyer_name = await _resolve_chat_name(api, chat_id)
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data=f"chat:hist:{chat_id}")
    prompt = await _safe_edit(
        call.message,
        f"✍️ Напишите сообщение для <b>{escape(buyer_name)}</b> или отправьте скриншот.\n"
        "Можно добавить подпись. JPEG, PNG или WebP до 8 МБ.",
        reply_markup=kb.as_markup(),
    )
    prompt_id = prompt.message_id if isinstance(prompt, types.Message) else call.message.message_id
    await state.set_data({"chat_id": chat_id, "buyer_name": buyer_name, "prompt_id": prompt_id})
    await state.set_state(ChatReplyState.waiting_text)


async def _send_reply(message, api, chat_id, buyer_name):
    """Единый путь для ответа через кнопку и свайп в Telegram."""
    if message.media_group_id:
        await message.answer("Отправляйте изображения по одному, без альбома.")
        return
    file = message.photo[-1] if message.photo else message.document
    if not file and not (message.text or "").strip():
        await message.answer("Отправьте текст, фото или файл JPEG, PNG или WebP.")
        return
    if file:
        if (file.file_size or 0) > MAX_IMAGE:
            await message.answer("Размер изображения превышает 8 МБ.")
            return
        try:
            stream = await message.bot.download(file.file_id)
            data = stream.read()
        except Exception:
            await message.answer("Не удалось получить файл из Telegram. Пришлите его ещё раз.")
            return
        try:
            filename = _image_filename(data)
        except ValueError as exc:
            await message.answer(str(exc))
            return

    try:
        if file:
            caption = message.caption or ""
            result = await api.send_chat_image(chat_id, data, filename, caption=caption)
            sent = "🖼 Скриншот" + (f"\n{caption}" if caption else "")
        else:
            result = await api.send_message(chat_id, message.text, use_branding=True)
            sent = message.text
        if not result:
            raise RuntimeError("Нет подтверждения от Playerok")
    except Exception:
        await message.answer("Отправка не подтверждена. Перед повтором проверьте чат.",
                             reply_markup=_reply_keyboard(chat_id))
        return
    return format_outgoing_message(buyer_name, sent)


@router.message(ChatReplyState.waiting_text)
async def proc_chat_reply_btn(message: types.Message, state: FSMContext, api):
    if message.chat.type != "private" or not await is_user_authorized(message.from_user.id):
        await state.clear()
        return
    data = await state.get_data()
    chat_id = data.get("chat_id")
    if not chat_id:
        return await state.clear()
    # При открытой форме ответ свайпом на другое уведомление не должен
    # попасть покупателю из этой формы.
    if message.reply_to_message and message.reply_to_message.message_id != data.get("prompt_id"):
        return await message.answer(
            "Сообщение не отправлено. Нажмите «Написать» в нужном чате и отправьте его ещё раз.",
            reply_markup=_reply_keyboard(chat_id),
        )
    text = await _send_reply(message, api, chat_id, data.get("buyer_name", "Покупатель"))
    if not text:
        return
    if (await state.get_data()).get("prompt_id") == data.get("prompt_id"):
        await state.clear()
    kwargs = dict(text=text, parse_mode="HTML", reply_markup=_reply_keyboard(chat_id), disable_web_page_preview=True)
    if data.get("prompt_id"):
        try:
            return await message.bot.edit_message_text(chat_id=message.chat.id, message_id=data["prompt_id"], **kwargs)
        except TelegramAPIError:
            # Ответ уже отправлен. При удалённой подсказке достаточно нового сообщения.
            pass
    await message.answer(**kwargs)


@router.message(F.reply_to_message)
async def handle_swipe_reply(message: types.Message, api):
    if message.chat.type != "private" or not await is_user_authorized(message.from_user.id):
        return
    original = message.reply_to_message
    if not original.from_user or original.from_user.id != message.bot.id:
        return
    chat_id = None
    rm = original.reply_markup
    if rm and rm.inline_keyboard:
        for row in rm.inline_keyboard:
            for btn in row:
                cb = btn.callback_data or ""
                if cb.startswith(("chat:reply:", "chat:hist:", "chat:presets:")):
                    chat_id = cb.split(":")[2]
                    break
            if chat_id:
                break
    if not chat_id:
        return
    text = await _send_reply(message, api, chat_id, _CHAT_NAMES.get(chat_id, "Покупатель"))
    if text:
        await message.reply(text, parse_mode="HTML", reply_markup=_reply_keyboard(chat_id), disable_web_page_preview=True)
