"""Sales list, live detail cards and single-use seller confirmations."""
import logging
import secrets
from dataclasses import dataclass
from html import escape
from time import monotonic

from aiogram import F, Router, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.database import is_user_authorized
from core.playerok_api import PLAYEROK_UNAVAILABLE

router = Router()
PER_PAGE = 10
LABELS = {
    "PAID": "💰 Оплачено, ожидает отправки",
    "PENDING": "🕓 Ожидает отправки",
    "SENT": "⏳ Вы отправили, ждём покупателя",
    "CONFIRMED": "✅ Подтверждено обеими сторонами",
    "CONFIRMED_AUTOMATICALLY": "✅ Подтверждено автоматически",
    "ROLLED_BACK": "🛑 Возврат",
    "CANCELED": "❌ Отменено",
    "CANCELLED": "❌ Отменено",
}
ACTIONS = {"send": "📦 Подтвердить отправку", "refund": "↩️ Возврат"}


def status_label(deal):
    code = deal.get("status")
    if deal.get("hasProblem") and code != "ROLLED_BACK":
        return "⚠️ Открыт спор"
    return LABELS.get(code, f"ℹ️ {code or 'Статус неизвестен'}")


def available_actions(deal):
    if deal.get("direction") != "OUT" or deal.get("price") is None:
        return ()
    code = deal.get("status")
    if code not in ("PENDING", "PAID", "SENT"):
        return ()
    if code == "SENT" or deal.get("hasProblem") or (deal.get("props") or {}).get("confirmationRestriction"):
        return ("refund",)
    return ("send", "refund")


def money(deal):
    return f"{deal['price']:.2f} ₽" if deal.get("price") is not None else "сумма не указана"


async def _edit(message, text, kb):
    try:
        await message.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML")
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def show_list(message, api, page=0, *, edit=True, refresh=False):
    sales = (await api.sales_page_data(refresh=refresh))[:100]
    pages = max(1, (len(sales) + PER_PAGE - 1) // PER_PAGE)
    page = max(0, min(page, pages - 1))
    start = page * PER_PAGE
    try:
        paid, waiting, total = await api.sales_totals(refresh=refresh)
        amount = f" на {total:.2f} ₽" if total is not None else " · сумма недоступна"
    except Exception as exc:
        # A partial page of history is not a substitute for the full count.
        logging.warning("Не удалось подсчитать открытые сделки (%s)", type(exc).__name__)
        paid = waiting = "нет данных"
        amount = ""
    text = (
        f"📦 <b>Сделки</b>   ·   {page+1}/{pages}\n\n"
        f"Последние продажи · <b>{len(sales)}</b>\n"
        f"💰 К отправке · {paid}\n"
        f"⏳ Ждём покупателя · {waiting}{amount}\n"
        "✅ Завершено   🛑 Возврат   ⚠️ Спор\n\n"
        "Нажмите на сделку, чтобы открыть её."
    ) if sales else "📦 <b>Сделки</b>\n\nПродаж пока нет."
    kb = InlineKeyboardBuilder()
    for i, d in enumerate(sales[start:start + PER_PAGE], start + 1):
        icon = status_label(d).split()[0]
        title = " ".join(((d.get("item") or {}).get("name") or "Товар").split())
        buyer = (d.get("user") or {}).get("username") or "Покупатель"
        short = title[:21] + "…" if len(title) > 22 else title
        kb.button(text=f"{icon} {i}. {short} · {buyer[:12]} · {money(d)}",
                  callback_data=f"deal:view:{d['id']}:{page}")
    kb.adjust(1)
    nav = []
    if page:
        nav.append(types.InlineKeyboardButton(text="⬅️ Назад", callback_data=f"deal:list:{page-1}"))
    nav.append(types.InlineKeyboardButton(text=f"🔄 {page+1}/{pages}", callback_data=f"deal:reload:{page}"))
    if page + 1 < pages:
        nav.append(types.InlineKeyboardButton(text="Далее ➡️", callback_data=f"deal:list:{page+1}"))
    kb.row(*nav)
    kb.row(types.InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu:main"))
    if edit:
        await _edit(message, text, kb)
    else:
        await message.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")


def _summary(deal):
    buyer = (deal.get("user") or {}).get("username") or "Покупатель"
    name = (deal.get("item") or {}).get("name") or "Товар"
    return (f"🧾 <b>Сделка</b> <code>{escape(deal['id'])}</code>\n\n"
            f"<b>{escape(status_label(deal))}</b>\n"
            f"👤 Покупатель · {escape(buyer)}\n"
            f"📦 {escape(name[:500])} × {deal.get('quantity', 1)}\n"
            f"💰 Сумма · <b>{money(deal)}</b>")


async def show_deal(message, deal, page=0, notice=""):
    did = deal["id"]
    chat = (deal.get("chat") or {}).get("id")
    kb = InlineKeyboardBuilder()
    if chat:
        kb.button(text="💬 Написать", callback_data=f"chat:reply:{chat}")
        kb.button(text="📜 Просмотр чата", callback_data=f"chat:hist:{chat}")
        kb.adjust(2)
    for action in available_actions(deal):
        kb.row(types.InlineKeyboardButton(text=ACTIONS[action], callback_data=f"deal:{action}:{did}:{page}"))
    kb.row(types.InlineKeyboardButton(text="🔗 Открыть на Playerok", url=f"https://playerok.com/deal/{did}"))
    kb.row(types.InlineKeyboardButton(text="⬅️ Сделки", callback_data=f"deal:list:{page}"),
           types.InlineKeyboardButton(text="🔄 Обновить", callback_data=f"deal:view:{did}:{page}"))
    text = _summary(deal)
    if (deal.get("props") or {}).get("confirmationRestriction") and deal.get("status") in ("PAID", "PENDING"):
        text += "\n\nPlayerok ограничил подтверждение этой сделки."
    await _edit(message, text + (f"\n\n{notice}" if notice else ""), kb)


@dataclass(frozen=True)
class Decision:
    origin: tuple
    snapshot: tuple
    action: str
    page: int
    expires: float


_pending: dict[str, Decision] = {}
_busy = set()


def _origin(call):
    return call.from_user.id, call.message.chat.id, call.message.message_id


def _snapshot(deal):
    return (deal["id"], deal.get("status"), deal.get("price"), deal.get("quantity"),
            (deal.get("item") or {}).get("id"), (deal.get("user") or {}).get("id"),
            bool(deal.get("hasProblem")))


def _clear(origin):
    for token, request in list(_pending.items()):
        if request.origin == origin or request.expires <= monotonic():
            _pending.pop(token, None)


async def _ask(call, deal, action, page):
    if action not in available_actions(deal) or deal.get("price") is None:
        return await show_deal(call.message, deal, page, "Действие недоступно. Статус обновлён.")
    _clear(_origin(call))
    token = secrets.token_urlsafe(12)
    _pending[token] = Decision(_origin(call), _snapshot(deal), action, page, monotonic() + 120)
    if action == "refund":
        question = "Вернуть деньги покупателю? Отменить возврат в боте нельзя."
        button = f"↩️ Вернуть {money(deal)}"
    else:
        question = "Товар уже передан покупателю? Бот отметит заказ как отправленный."
        button = "✅ Да, товар отправлен"
    kb = InlineKeyboardBuilder()
    kb.button(text=button, callback_data=f"deal:ok:{token}")
    kb.button(text="Отмена", callback_data=f"deal:view:{deal['id']}:{page}")
    kb.adjust(1)
    await _edit(call.message, _summary(deal) + f"\n\n<b>{question}</b>\nПодтверждение действует 2 минуты.", kb)


async def _apply(call, api, token):
    request = _pending.get(token)
    if not request or request.origin != _origin(call) or request.expires <= monotonic():
        return await call.answer("Подтверждение устарело. Откройте сделку снова.", show_alert=True)
    del _pending[token]
    did = request.snapshot[0]
    if did in _busy:
        return await call.answer("Сделка уже обрабатывается.", show_alert=True)
    _busy.add(did)
    # A decision from a second open copy of the same deal must be reviewed again.
    for key, other in list(_pending.items()):
        if other.snapshot[0] == did:
            _pending.pop(key, None)
    try:
        await call.answer()
        async with api.deal_lock(did):
            current = await api.get_deal_by_id(did)
            if not current:
                return await call.message.answer("Сделка недоступна. Запрос не отправлен.")
            if (_snapshot(current) != request.snapshot or request.expires <= monotonic()
                    or request.action not in available_actions(current)):
                return await show_deal(call.message, current, request.page, "Условия изменились. Запрос не отправлен.")
            refund = request.action == "refund"
            change = api.refund_deal if refund else api.confirm_deal_sent
            try:
                accepted = await change(did)
            except Exception:
                accepted = False
            if not accepted:
                kb = InlineKeyboardBuilder()
                kb.button(text="🔄 Проверить сделку", callback_data=f"deal:view:{did}:{request.page}")
                return await _edit(call.message, "Playerok не подтвердил результат. Проверьте статус перед повтором.", kb)
            current = {**current, "status": "ROLLED_BACK" if refund else "SENT"}
            await show_deal(call.message, current, request.page, "Возврат оформлен." if refund else "Отправка подтверждена.")
    finally:
        _busy.discard(did)


@router.message(F.text.in_({"📦 Сделки", "📦 Deals"}))
async def bottom_deals(message: types.Message, state: FSMContext, api):
    if message.chat.type != "private" or not await is_user_authorized(message.from_user.id):
        return await message.answer("Войдите в личном чате с ботом через /start.")
    await state.clear()
    try:
        await show_list(message, api, edit=False, refresh=True)
    except Exception as exc:
        logging.warning("Не удалось открыть список сделок (%s)", type(exc).__name__)
        await message.answer(PLAYEROK_UNAVAILABLE + " Обновите список позже.")


@router.callback_query(F.data.startswith("deal:"))
async def deal_callback(call: types.CallbackQuery, api):
    if not call.message or call.message.chat.type != "private" or not await is_user_authorized(call.from_user.id):
        return await call.answer("Нет доступа.", show_alert=True)
    parts = call.data.split(":")
    if len(parts) not in (3, 4) or parts[1] not in ("view", "list", "reload", "ok", *ACTIONS):
        return await call.answer("Откройте сделку заново.")
    action, arg = parts[1:3]
    try:
        if action == "ok":
            return await _apply(call, api, arg)
        _clear(_origin(call))
        await call.answer()
        if action in ("list", "reload"):
            return await show_list(call.message, api, int(arg), refresh=action == "reload")
        page = min(9, max(0, int(parts[3]))) if len(parts) == 4 else 0
        deal = await api.get_deal_by_id(arg)
        if not deal:
            return await call.message.answer("Продажа не найдена или недоступна.")
        if action == "view":
            return await show_deal(call.message, deal, page)
        await _ask(call, deal, action, page)
    except Exception as exc:
        logging.warning("Не удалось обновить сделку (%s)", type(exc).__name__)
        await call.message.answer("Не удалось обновить данные. Проверьте сделку на Playerok.")
