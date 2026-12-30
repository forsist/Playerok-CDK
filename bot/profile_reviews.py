import aiosqlite
from aiogram import Router, types, F
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.database import DB_PATH, is_user_authorized
from core.utils import format_reg_date
from bot.states import LoginState

router = Router()
REVIEWS_PER_PAGE = 10


async def _check_auth(message: types.Message, state: FSMContext) -> bool:
    if await is_user_authorized(message.from_user.id):
        return True
    await state.set_state(LoginState.waiting_password)
    await message.answer("🔐 <b>Доступ закрыт.</b>\nВведите пароль от бота:", parse_mode="HTML")
    return False


async def render_profile(target: types.Message, api, is_edit: bool = False):
    info = await api.get_account_info()
    bal = info.get("balance", {})
    avail = bal.get("available", 0)
    frozen = bal.get("frozen", 0)
    total = bal.get("total", 0)

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COALESCE(SUM(amount), 0) FROM sales_history")
        revenue = float((await cur.fetchone())[0] or 0)
        cur_top = await db.execute(
            "SELECT lot_title, COUNT(*) as cnt FROM sales_history GROUP BY lot_title ORDER BY cnt DESC LIMIT 1"
        )
        top_row = await cur_top.fetchone()
        top_item = top_row[0] if top_row else "Нет продаж за время работы бота"

    reg_date = format_reg_date(info.get("createdAt") or "—")

    text = (
        f"👤 <b>Профиль</b> <code>{info.get('username')}</code>\n\n"
        f"🆔 <b>ID:</b> <code>{info.get('id')}</code>\n"
        f"📧 <b>Email:</b> <code>{info.get('email', '—')}</code>\n"
        f"💬 <b>Отзывы:</b> {info.get('reviewsCount')} (Рейтинг: {info.get('rating')} ⭐)\n\n"
        f"💰 <b>Баланс:</b> {total:g}₽\n"
        f"├ 👛 <b>Доступно:</b> {avail:g}₽\n"
        f"└ ⏳ <b>Ожидает поступления:</b> {frozen:g}₽\n\n"
        f"💵 <b>Выручка за время работы бота:</b> {revenue:.2f}₽\n"
        f"🔥 <b>Самый популярный товар:</b>\n"
        f"<blockquote>{top_item}</blockquote>\n\n"
        f"📅 <b>Дата регистрации:</b> {reg_date}\n\n"
        f"Выберите действие ↓"
    )
    kb = InlineKeyboardBuilder()
    kb.button(text="👛 Кошелёк", callback_data="prof:wallet")
    kb.button(text="⭐ Отзывы", callback_data="rev:list:all:0:0")
    kb.adjust(2)

    if is_edit:
        await target.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML")
    else:
        await target.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")


@router.message(F.text == "👤 Профиль")
async def bottom_profile(message: types.Message, state: FSMContext, api):
    if not await _check_auth(message, state):
        return
    try:
        await render_profile(message, api, is_edit=False)
    except Exception as e:
        await message.answer(f"❌ Ошибка загрузки профиля: <code>{e}</code>", parse_mode="HTML")


@router.callback_query(F.data == "prof:open")
async def cb_prof_open(call: types.CallbackQuery, api):
    try:
        await render_profile(call.message, api, is_edit=True)
    except Exception as e:
        await call.answer(f"❌ Ошибка: {e}", show_alert=True)


@router.callback_query(F.data == "prof:wallet")
async def cb_prof_wallet(call: types.CallbackQuery, api):
    try:
        info = await api.get_account_info()
        bal = info.get("balance", {})
        kb = InlineKeyboardBuilder()
        kb.button(text="⬅️ В профиль", callback_data="prof:open")
        await call.message.edit_text(
            f"💰 <b>Кошелек Playerok</b>\n\n"
            f"• Доступно к выводу: <code>{bal.get('available', 0):g} ₽</code>\n"
            f"• Ожидает поступления (холд): <code>{bal.get('frozen', 0):g} ₽</code>\n"
            f"• Общий баланс: <b><code>{bal.get('total', 0):g} ₽</code></b>",
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
        )
    except Exception as e:
        await call.answer(f"❌ Ошибка: {e}", show_alert=True)


@router.message(F.text == "💰 Кошелек")
async def bottom_wallet(message: types.Message, state: FSMContext, api):
    if not await _check_auth(message, state):
        return
    try:
        info = await api.get_account_info()
        bal = info.get("balance", {})
        await message.answer(
            f"💰 <b>Кошелек Playerok</b>\n\n"
            f"• Доступно к выводу: <code>{bal.get('available', 0):g} ₽</code>\n"
            f"• Ожидает поступления (холд): <code>{bal.get('frozen', 0):g} ₽</code>\n"
            f"• Общий баланс: <b><code>{bal.get('total', 0):g} ₽</code></b>",
            parse_mode="HTML",
        )
    except Exception as e:
        await message.answer(f"❌ Ошибка загрузки кошелька: <code>{e}</code>", parse_mode="HTML")


@router.message(F.text == "📦 Сделки")
async def bottom_deals(message: types.Message, state: FSMContext, api):
    if not await _check_auth(message, state):
        return
    try:
        paid = await api.get_paid_deals()
        unconfirmed = await api.get_unconfirmed_deals()
        unconf_sum = sum(float(d.get("price") or 0) for d in unconfirmed)

        lines = [
            "📦 <b>Активные сделки</b>\n",
            f"🟡 <b>Ожидают подтверждения покупателем:</b> <b>{len(unconfirmed)} шт.</b> (на сумму <code>{unconf_sum:.2f} ₽</code>)",
            f"🔵 <b>Оплачены (ожидают выдачи):</b> <b>{len(paid)} шт.</b>\n",
        ]
        if unconfirmed:
            lines.append("<b>Список неподтвержденных:</b>")
            for d in unconfirmed[:10]:
                lines.append(
                    f"• {d['item']['name']} (x{d.get('quantity', 1)}) — "
                    f"{d['user']['username']} (<code>{d.get('price', 0)} ₽</code>)"
                )

        await message.answer("\n".join(lines), parse_mode="HTML")
    except Exception as e:
        await message.answer(f"❌ Ошибка загрузки сделок: <code>{e}</code>", parse_mode="HTML")


async def render_reviews_page(
    target: types.Message,
    api,
    rating_filter: str = "all",
    with_text: int = 0,
    page: int = 0,
    is_edit: bool = True,
):
    all_reviews = await api.get_recent_reviews(limit=100)
    filtered = []
    for r in all_reviews:
        if rating_filter != "all" and str(int(r.get("rating") or 0)) != rating_filter:
            continue
        if with_text and not (r.get("text") or "").strip():
            continue
        filtered.append(r)

    total = len(filtered)
    total_pages = max(1, (total - 1) // REVIEWS_PER_PAGE + 1)
    page = max(0, min(page, total_pages - 1))
    start = page * REVIEWS_PER_PAGE
    chunk = filtered[start:start + REVIEWS_PER_PAGE]

    f_label = "все отзывы" if rating_filter == "all" else f"{rating_filter}⭐"
    text = (
        f"🔎 <b>Фильтр:</b> {f_label}\n"
        f"📊 <b>Загружено:</b> {total} из {len(all_reviews)}\n"
        f"📄 <b>Страница:</b> {page + 1}/{total_pages}\n\n"
        f"👇 Выберите отзыв кнопкой ниже."
    )

    kb = InlineKeyboardBuilder()
    for val, lbl in [("all", "Все"), ("5", "5⭐"), ("4", "4⭐"), ("3", "3⭐"), ("2", "2⭐"), ("1", "1⭐")]:
        mark = "✅ " if rating_filter == val else ""
        kb.button(text=f"{mark}{lbl}", callback_data=f"rev:list:{val}:{with_text}:0")

    txt_mark = "✅" if with_text else "☑️"
    kb.button(text=f"{txt_mark} Только с текстом", callback_data=f"rev:list:{rating_filter}:{1 - with_text}:0")

    for r in chunk:
        item_name = ((r.get("item") or {}).get("name") or "Товар")[:20]
        if len((r.get("item") or {}).get("name") or "") > 20:
            item_name += "..."
        author = ((r.get("user") or {}).get("username") or "Покупатель")[:14]
        stars = int(r.get("rating") or 5)
        kb.button(text=f"{item_name} | {author} | {stars}⭐", callback_data=f"rev:view:{r.get('id', '')}")

    kb.button(text="⬅️", callback_data=f"rev:list:{rating_filter}:{with_text}:{max(0, page - 1)}")
    kb.button(text=f"📄 {page + 1}/{total_pages}", callback_data="wm:noop")
    kb.button(text="➡️", callback_data=f"rev:list:{rating_filter}:{with_text}:{min(total_pages - 1, page + 1)}")

    kb.button(text="🔄 Обновить", callback_data=f"rev:list:{rating_filter}:{with_text}:{page}")
    kb.button(text="⬅️ В профиль", callback_data="prof:open")

    kb.adjust(3, 3, 1, *([1] * len(chunk)), 3, 2)
    if is_edit:
        await target.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML")
    else:
        await target.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")


@router.message(F.text == "⭐ Отзывы")
async def bottom_reviews(message: types.Message, state: FSMContext, api):
    if not await _check_auth(message, state):
        return
    try:
        await render_reviews_page(message, api, "all", 0, 0, is_edit=False)
    except Exception as e:
        await message.answer(f"❌ Ошибка загрузки отзывов: <code>{e}</code>", parse_mode="HTML")


@router.callback_query(F.data.startswith("rev:list:"))
async def cb_rev_list(call: types.CallbackQuery, api):
    _, _, rating_filter, with_text_str, page_str = call.data.split(":")
    try:
        await render_reviews_page(call.message, api, rating_filter, int(with_text_str), int(page_str), is_edit=True)
    except Exception as e:
        await call.answer(f"❌ Ошибка: {e}", show_alert=True)


@router.callback_query(F.data.startswith("rev:view:"))
async def cb_rev_view(call: types.CallbackQuery, api):
    rid = call.data.split(":")[2]
    reviews = await api.get_recent_reviews(limit=100)
    r = next((x for x in reviews if str(x.get("id")) == rid), None)
    if not r:
        return await call.answer("Отзыв не найден", show_alert=True)
    stars = "⭐" * int(r.get("rating") or 5)
    author = (r.get("user") or {}).get("username", "Покупатель")
    item_name = (r.get("item") or {}).get("name", "—")
    rtxt = r.get("text") or "—"
    rdate = (r.get("createdAt") or "—")[:19].replace("T", " ")
    await call.answer()
    await call.message.answer(
        f"✨ <b>Отзыв от {author}</b>\n\n"
        f"📦 <b>Товар:</b> {item_name}\n"
        f"⭐ <b>Оценка:</b> {stars}\n"
        f"💬 <b>Текст:</b> {rtxt}\n"
        f"📅 <b>Дата:</b> {rdate}",
        parse_mode="HTML",
    )
