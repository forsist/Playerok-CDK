from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from html import escape
from time import monotonic

from aiogram import F, Router, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.keyboards import build_main_menu
from bot.states import LotSearchState
from core.database import is_user_authorized
from core.utils import STATUS_ICON_MAP, short_text

router = Router()
LOTS_PER_PAGE = 10
BUMP_TTL = 300


@dataclass(frozen=True)
class _BumpOffer:
  name: str
  priority_id: str
  cost: Decimal

  @property
  def price_text(self):
    return f"{self.cost:.2f} ₽".replace(".", ",")


@dataclass(frozen=True)
class _BumpPrompt:
  offer: _BumpOffer
  user_id: int
  chat_id: int
  message_id: int
  expires: float


_bump_prompts: dict[str, _BumpPrompt] = {}
_bump_busy: set[str] = set()


def _is_rate_limit_error(err: Exception) -> bool:
  s = str(err)
  return "429" in s or "TOO_MANY_REQUESTS" in s


async def _safe_edit_text(
    message: types.Message, text: str, reply_markup=None, parse_mode: str = "HTML"
):
  try:
    await message.edit_text(
        text, reply_markup=reply_markup, parse_mode=parse_mode
    )
  except TelegramBadRequest as e:
    if "message is not modified" not in str(e).lower():
      raise


async def render_lots_page(
    target: types.Message,
    api,
    status_filter: str = "all",
    sort_mode: str = "desc",
    search_q: str = "",
    page: int = 0,
    is_edit: bool = True,
    force_refresh: bool = False,
):
  grouped = await api.get_all_lots_detailed(force_refresh=force_refresh)
  all_items = []
  for cat_key, lst in grouped.items():
    for it in lst:
      it["_cat"] = cat_key
      all_items.append(it)

  filtered = []
  q_low = search_q.lower().strip()
  for it in all_items:
    if status_filter != "all" and it["_cat"] != status_filter:
      continue
    if q_low and q_low not in (it.get("name") or "").lower():
      continue
    filtered.append(it)

  filtered.sort(
      key=lambda x: float(x.get("price") or 0), reverse=(sort_mode == "desc")
  )

  total = len(filtered)
  total_pages = max(1, (total - 1) // LOTS_PER_PAGE + 1)
  page = max(0, min(page, total_pages - 1))
  start = page * LOTS_PER_PAGE
  chunk = filtered[start : start + LOTS_PER_PAGE]

  st_names = {
      "all": "Все статусы",
      "active": "Одобренные",
      "completed": "Проданные",
      "blocked": "Заблок./Отклон.",
      "expired": "Истёкшие",
      "pending": "На модерации",
  }
  sort_label = (
      "дороже -> дешевле" if sort_mode == "desc" else "дешевле -> дороже"
  )
  search_line = f"\n🔎 <b>Поиск:</b> <code>{search_q}</code>" if search_q else ""

  text = (
      "📦 <b>Товары аккаунта</b>\n\n"
      "ℹ️ <i>Отображаются только последние 70 товаров.</i>\n\n"
      f"📊 <b>Найдено:</b> {total} из {len(all_items)} загруженных\n"
      f"📄 <b>Страница:</b> {page + 1}/{total_pages}\n\n"
      "🎛 <b>Текущие фильтры</b>\n"
      f"📌 <b>Статусы:</b> {st_names.get(status_filter, status_filter)}\n"
      f"💳 <b>Сортировка:</b> {sort_label}{search_line}\n\n"
      "🏷 <b>Легенда статусов</b>\n"
      "✅ Одобрен · 🔍 На модерации · 💰 Продан · ⛔ Заблок./Отклон. · 📄 Черновик"
      " · ⌛ Истёк\n\n"
      "👇 Выберите товар кнопкой ниже."
  )

  kb = InlineKeyboardBuilder()
  for it in chunk:
    st_icon = STATUS_ICON_MAP.get((it.get("status") or "").upper(), "📄")
    short_n = short_text(it.get("name") or "Товар", 22)
    price_val = float(it.get("price") or 0)
    kb.button(
        text=f"{short_n} | {price_val:.2f} ₽ | {st_icon}",
        callback_data=f"lot:view:{it['id']}:{it['_cat']}:{page}",
    )

  kb.button(
      text="⬅️",
      callback_data=f"lots_p:{status_filter}:{sort_mode}:{max(0, page - 1)}",
  )
  kb.button(text=f"📄 {page + 1}/{total_pages}", callback_data="wm:noop")
  kb.button(
      text="➡️",
      callback_data=(
          f"lots_p:{status_filter}:{sort_mode}:{min(total_pages - 1, page + 1)}"
      ),
  )

  kb.button(
      text="🔎 Фильтр", callback_data=f"lots_flt:{status_filter}:{sort_mode}"
  )
  kb.button(
      text="🔄 Обновить",
      callback_data=f"lots_r:{status_filter}:{sort_mode}:{page}",
  )
  kb.button(text="🔤 Поиск по названию", callback_data="lots_search")

  kb.adjust(*([1] * len(chunk)), 3, 2, 1)
  if is_edit:
    await _safe_edit_text(
        target, text, reply_markup=kb.as_markup(), parse_mode="HTML"
    )
  else:
    await target.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")


@router.callback_query(F.data == "lots:summary")
async def cb_lots_summary(call: types.CallbackQuery, api, pm):
  await call.answer("Загружаю товары...")
  try:
    await render_lots_page(
        call.message, api, "all", "desc", "", 0, is_edit=True
    )
  except Exception as e:
    if _is_rate_limit_error(e):
      await call.answer(
          "⏳ Playerok временно ограничил запросы (429). Подожди 15–30 сек.",
          show_alert=True,
      )
      return
    await _safe_edit_text(
        call.message,
        f"❌ Ошибка загрузки лотов: <code>{e}</code>",
        reply_markup=build_main_menu(pm=pm),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("lots_p:"))
async def cb_lots_page(call: types.CallbackQuery, api):
  _, status_filter, sort_mode, page_str = call.data.split(":")
  try:
    await render_lots_page(
        call.message,
        api,
        status_filter,
        sort_mode,
        "",
        int(page_str),
        is_edit=True,
    )
    await call.answer()
  except Exception as e:
    if _is_rate_limit_error(e):
      await call.answer(
          "⏳ Playerok временно ограничил запросы (429). Подожди 15–30 сек.",
          show_alert=True,
      )
    else:
      await call.answer(f"❌ Ошибка: {str(e)[:120]}", show_alert=True)


@router.callback_query(F.data.startswith("lots_r:"))
async def cb_lots_refresh(call: types.CallbackQuery, api):
  _, status_filter, sort_mode, page_str = call.data.split(":")
  await call.answer("Обновляю список...")
  try:
    await render_lots_page(
        call.message,
        api,
        status_filter,
        sort_mode,
        "",
        int(page_str),
        is_edit=True,
        force_refresh=True,
    )
  except Exception as e:
    if _is_rate_limit_error(e):
      await call.answer(
          "⏳ Playerok временно ограничил запросы (429). Подожди 15–30 сек.",
          show_alert=True,
      )
    else:
      await call.answer(f"❌ Ошибка: {str(e)[:120]}", show_alert=True)


@router.callback_query(F.data.startswith("lots_flt:"))
async def cb_lots_filter_menu(call: types.CallbackQuery):
  _, cur_st, cur_sort = call.data.split(":")
  kb = InlineKeyboardBuilder()
  for val, lbl in [
      ("all", "Все статусы"),
      ("active", "✅ Одобренные"),
      ("completed", "💰 Проданные"),
      ("blocked", "⛔ Заблок./Отклон."),
      ("expired", "⌛ Истёкшие"),
      ("pending", "🔍 На модерации"),
  ]:
    mark = "🔘 " if cur_st == val else ""
    kb.button(text=f"{mark}{lbl}", callback_data=f"lots_p:{val}:{cur_sort}:0")

  next_sort = "asc" if cur_sort == "desc" else "desc"
  sort_btn = "💳 Сначала дешевле" if cur_sort == "desc" else "💳 Сначала дороже"
  kb.button(text=sort_btn, callback_data=f"lots_p:{cur_st}:{next_sort}:0")
  kb.button(
      text="🔙 Назад к товарам", callback_data=f"lots_p:{cur_st}:{cur_sort}:0"
  )
  kb.adjust(2, 2, 2, 1, 1)
  await _safe_edit_text(
      call.message,
      "🔎 <b>Выберите фильтр и сортировку товаров:</b>",
      reply_markup=kb.as_markup(),
      parse_mode="HTML",
  )


@router.callback_query(F.data == "lots_search")
async def cb_lots_search(call: types.CallbackQuery, state: FSMContext):
  await state.set_state(LotSearchState.waiting_query)
  kb = InlineKeyboardBuilder()
  kb.button(text="❌ Отмена", callback_data="lots:summary")
  await _safe_edit_text(
      call.message,
      "🔤 <b>Введите слово или часть названия товара для поиска:</b>",
      reply_markup=kb.as_markup(),
      parse_mode="HTML",
  )


@router.message(LotSearchState.waiting_query)
async def proc_lots_search(message: types.Message, state: FSMContext, api):
  q = message.text.strip()
  await state.clear()
  try:
    await render_lots_page(message, api, "all", "desc", q, 0, is_edit=False)
  except Exception as e:
    if _is_rate_limit_error(e):
      await message.answer(
          "⏳ Playerok временно ограничил запросы (429). Подожди 15–30 сек."
      )
    else:
      await message.answer(f"❌ Ошибка поиска: <code>{e}</code>", parse_mode="HTML")


def format_lot_card(item, info, status):
  def value(raw):
    text = str(raw).strip() if raw is not None else ""
    return "" if text in ("—", "-", "–") else text

  def date(key):
    return value(item.get(key))[:19].replace("T", " ")

  parts = [f"📦 <b>Товар</b> <code>#{escape(item['id'][:8])}</code>"]

  def section(title, fields):
    rows = [f"{label} <b>{name}:</b> {escape(value(raw))}"
            for label, name, raw in fields if value(raw)]
    if rows:
      parts.append(title + "\n<blockquote>" + "\n".join(rows) + "</blockquote>")

  username = value(info.get("username"))
  section("👤 <b>Продавец</b>", [
      ("👤", "Пользователь", username + " (ваш аккаунт)" if username else ""),
      ("⭐", "Рейтинг", info.get("rating")),
      ("🧾", "Отзывы", info.get("reviewsCount")),
  ])
  price = value(item.get("price"))
  section("📦 <b>Товар</b>", [
      ("📝", "Название", item.get("name")),
      ("💳", "Цена", f"{float(price):.2f} ₽" if price else ""),
      ("🏷", "Статус", status),
      ("🎮", "Игра", (item.get("game") or {}).get("name")),
      ("📦", "Категория", (item.get("category") or {}).get("name")),
      ("📄", "Описание", value(item.get("description"))[:1200]),
  ])
  section("⚙️ <b>Детали товара</b>", [
      ("🛒", "Продаж", item.get("salesCount")),
      ("🚀", "Приоритет", item.get("priority")),
      ("👁", "Просмотры", item.get("viewsCount")),
      ("📅", "Создан", date("createdAt")),
      ("🛠", "Обновлён", date("updatedAt")),
  ])
  section("📂 <b>Поля товара</b>", [
      ("🔹", "Комментарий", value(item.get("comment"))[:300]),
  ])
  return "\n\n".join(parts)


async def render_single_lot(
    call: types.CallbackQuery,
    api,
    item_id: str,
    category: str,
    page: int,
    pm,
    force_refresh: bool = False,
):
  try:
    item = await api.get_item_by_id(item_id, force_refresh=force_refresh)
  except Exception as e:
    if _is_rate_limit_error(e):
      await call.answer(
          "⏳ Playerok временно ограничил запросы (429). Подожди 15–30 сек.",
          show_alert=True,
      )
      return
    await call.answer(f"❌ Ошибка: {str(e)[:120]}", show_alert=True)
    return

  if not item:
    return await call.answer(
        "Лот не найден или его статус изменился", show_alert=True
    )

  try:
    info = await api.get_account_info()
  except Exception:
    info = {}

  st = (item.get("status") or "").upper()
  st_map = {
      "APPROVED": "✅ Одобрен",
      "ACTIVE": "✅ Одобрен",
      "SOLD": "💰 Продан",
      "ARCHIVE": "💰 В архиве",
      "EXPIRED": "⌛ Истёк",
      "DECLINED": "⛔ Отклонён",
      "BLOCKED": "⛔ Заблокирован",
      "PENDING": "🔍 На модерации",
  }
  st_label = st_map.get(st, st)
  slug = item.get("slug") or item["id"]
  text = format_lot_card(item, info, st_label)

  kb = InlineKeyboardBuilder()
  if st in ("APPROVED", "ACTIVE"):
    kb.button(
        text="⬆️ Поднять лот сейчас",
        callback_data=f"lot:act:bump:{item_id}:{category}:{page}",
    )
    if pm.get_plugin("auto_smm") is not None:
      kb.button(text="📈 Настроить Auto-SMM", callback_data=f"smm:lot:{item_id}")
    kb.button(
        text="📦 Снять с продажи (в архив)",
        callback_data=f"lot:act:unpub:{item_id}:{category}:{page}",
    )
  elif st in ("SOLD", "ARCHIVE", "CLOSED", "EXPIRED"):
    kb.button(
        text="♻️ Выставить заново",
        callback_data=f"lot:act:pub:{item_id}:{category}:{page}",
    )

  kb.button(
      text="🔄 Обновить",
      callback_data=f"lot:refresh:{item_id}:{category}:{page}",
  )
  kb.button(
      text="🔗 Открыть на Playerok", url=f"https://playerok.com/products/{slug}"
  )
  kb.button(text="🔙 Назад к товарам", callback_data=f"lots_p:all:desc:{page}")
  kb.adjust(1)

  await _safe_edit_text(
      call.message, text, reply_markup=kb.as_markup(), parse_mode="HTML"
  )


@router.callback_query(F.data.startswith("lot:view:"))
async def cb_lot_view(call: types.CallbackQuery, api, pm):
  _, _, item_id, category, page_str = call.data.split(":")
  await render_single_lot(call, api, item_id, category, int(page_str), pm)


@router.callback_query(F.data.startswith("lot:refresh:"))
async def cb_lot_refresh(call: types.CallbackQuery, api, pm):
  _, _, item_id, category, page_str = call.data.split(":")
  await call.answer("Обновляю товар...")
  await render_single_lot(
      call, api, item_id, category, int(page_str), pm, force_refresh=True
  )


async def _bump_offer(api, item_id: str, *, refresh=False):
  item = await api.get_item_by_id(item_id, force_refresh=refresh)
  if not item or (item.get("status") or "").upper() not in ("ACTIVE", "APPROVED"):
    return None
  if item.get("canBump") is False:
    return None
  item_price = item.get("price") or item.get("rawPrice")
  if item_price is None:
    return None
  statuses = await api.get_item_priority_statuses(item_id, item_price)
  # Match bump_item's default tariff. A missing fee never means free.
  if not statuses or not statuses[0].get("id"):
    return None
  tariff = statuses[0]
  try:
    cost = Decimal(str(tariff.get("price")))
    if not cost.is_finite() or cost < 0 or cost != cost.quantize(Decimal("0.01")):
      return None
  except InvalidOperation:
    return None
  return _BumpOffer(item.get("name") or item_id, tariff["id"], cost)


async def _send_bump_prompt(call, item_id, offer):
  kb = InlineKeyboardBuilder()
  kb.button(text="✅ Подтвердить", callback_data=f"lot:bump:ok:{item_id}")
  kb.button(text="❌ Отмена", callback_data=f"lot:bump:cancel:{item_id}")
  kb.adjust(2)
  prompt = await call.message.answer(
      "⬆️ <b>Поднять товар?</b>\n\n"
      f"📦 {escape(offer.name)}\n"
      f"💳 Стоимость поднятия — <b>{offer.price_text}</b>\n\n"
      "<i>Подтверждение действует 5 минут.</i>",
      reply_markup=kb.as_markup(), parse_mode="HTML",
  )
  now = monotonic()
  for key, pending in list(_bump_prompts.items()):
    if pending.expires <= now:
      del _bump_prompts[key]
  _bump_prompts[item_id] = _BumpPrompt(
      offer, call.from_user.id, prompt.chat.id, prompt.message_id, now + BUMP_TTL,
  )


async def _request_bump(call, api, item_id):
  if not await is_user_authorized(call.from_user.id):
    return await call.answer("Нет доступа", show_alert=True)
  if item_id in _bump_busy:
    return await call.answer("Запрос уже обрабатывается")
  _bump_busy.add(item_id)
  try:
    await call.answer("Проверяю стоимость поднятия…")
    try:
      offer = await _bump_offer(api, item_id)
    except Exception as exc:
      if _is_rate_limit_error(exc):
        return await call.message.answer("⏳ Лимит запросов Playerok. Попробуйте через 30 секунд.")
      offer = None
    if not offer:
      return await call.message.answer(
          "Не удалось получить стоимость поднятия. Обновите карточку товара и попробуйте снова."
      )
    await _send_bump_prompt(call, item_id, offer)
  finally:
    _bump_busy.discard(item_id)


@router.callback_query(F.data.startswith("lot:bump:"))
async def cb_bump_decision(call: types.CallbackQuery, api):
  _, _, decision, item_id = call.data.split(":", 3)
  if decision not in ("ok", "cancel") or not await is_user_authorized(call.from_user.id):
    return await call.answer("Нет доступа", show_alert=True)
  if item_id in _bump_busy:
    return await call.answer("Запрос уже обрабатывается")
  pending = _bump_prompts.get(item_id)
  if (not pending or pending.chat_id != call.message.chat.id
      or pending.message_id != call.message.message_id or pending.expires <= monotonic()):
    return await call.answer("Запрос устарел. Нажмите «Поднять лот сейчас» ещё раз.", show_alert=True)
  if pending.user_id != call.from_user.id:
    return await call.answer("Решение может принять только автор запроса.", show_alert=True)

  # Consume before the first await so concurrent clicks cannot spend twice.
  del _bump_prompts[item_id]
  if decision == "cancel":
    await call.answer()
    return await _safe_edit_text(call.message, "❌ Поднятие отменено.")

  _bump_busy.add(item_id)
  try:
    await call.answer()
    await _safe_edit_text(call.message, "⏳ Проверяю стоимость поднятия…")
    try:
      current = await _bump_offer(api, item_id, refresh=True)
    except Exception:
      current = None
    if not current:
      return await _safe_edit_text(
          call.message, "Не удалось проверить стоимость. Запрос на поднятие не отправлен."
      )
    if current != pending.offer or pending.expires <= monotonic():
      await _safe_edit_text(call.message, "Условия изменились или время вышло. Подтвердите заново.")
      return await _send_bump_prompt(call, item_id, current)
    try:
      result = await api.bump_item(item_id, priority_status_id=current.priority_id)
    except Exception:
      result = False
    if not result:
      return await _safe_edit_text(
          call.message, "⚠️ Playerok не подтвердил поднятие. Проверьте лот и баланс перед повтором."
      )
    await _safe_edit_text(
        call.message,
        f"✅ <b>Товар поднят</b>\n\n📦 {escape(current.name)}\n"
        f"💳 Стоимость поднятия — <b>{current.price_text}</b>",
    )
  finally:
    _bump_busy.discard(item_id)


@router.callback_query(F.data.startswith("lot:act:"))
async def cb_lot_action(call: types.CallbackQuery, api, pm):
  _, _, action, item_id, category, page_str = call.data.split(":")
  page = int(page_str)
  if action == "bump":
    return await _request_bump(call, api, item_id)
  try:
    if action == "unpub":
      await api.unpublish_item(item_id)
      await call.answer("📦 Лот снят с продажи!", show_alert=True)
      category = "completed"
      page = 0
    elif action == "pub":
      await api.publish_item(item_id)
      await call.answer("♻️ Лот выставлен заново!", show_alert=True)
      category = "active"
      page = 0
    await render_single_lot(
        call, api, item_id, category, page, pm, force_refresh=True
    )
  except Exception as e:
    if _is_rate_limit_error(e):
      await call.answer(
          "⏳ Playerok временно ограничил запросы (429). Подожди 15–30 сек.",
          show_alert=True,
      )
    else:
      await call.answer(f"❌ Ошибка: {str(e)[:120]}", show_alert=True)
