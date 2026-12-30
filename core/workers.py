import asyncio
import logging
from datetime import datetime, timedelta, timezone
from html import escape
from time import monotonic, time
from aiogram.utils.keyboard import InlineKeyboardBuilder
import aiosqlite
from core.playerok_api import PLAYEROK_UNAVAILABLE
from core.database import (
    DB_PATH,
    find_matching_delivery_rule,
    get_authorized_user_ids,
    get_delivery_rule,
    get_setting,
    is_lot_allowed_by_filter,
    pop_rule_stock,
)

MSK_TZ = timezone(timedelta(hours=3))


PROBLEM_TAGS = {
    "{{DEAL_HAS_PROBLEM}}": True,
    "{{DEAL_PROBLEM_RESOLVED}}": False,
}
PROBLEM_EVENTS = {"PROBLEM_REPORTED": True, "PROBLEM_RESOLVED": False}
STATUS_TITLES = {
    "PAID": "💰 Сделка оплачена",
    "PENDING": "⏳ Сделка ожидает отправки",
    "SENT": "📦 Сделка подтверждена вами",
    "ROLLED_BACK": "↩️ Произошёл возврат по сделке",
    "CONFIRMED": "✅ Покупатель подтвердил сделку",
    "CANCELED": "❌ Сделка отменена",
    "CANCELLED": "❌ Сделка отменена",
}
for _status in ("CONFIRMED_BY_SYSTEM", "COMPLETED_BY_SYSTEM",
                "AUTO_CONFIRMED", "CONFIRMED_AUTOMATICALLY"):
  STATUS_TITLES[_status] = "⏳ Система подтвердила сделку за покупателя"


def _problem_status(status):
  if any(word in status for word in ("PROBLEM", "DISPUTE", "COMPLAINT")):
    return not any(word in status for word in ("RESOLVED", "CLOSED", "SOLVED"))
  return None


def _problem_state(deal, old_status, was_open):
  # A dispute can open and close while the deal remains SENT.
  status = (deal.get("status") or "").upper()
  flag = deal.get("hasProblem")
  if not isinstance(flag, bool):
    flag = _problem_status(status)
  latest = max(
      (e for e in deal.get("logs") or [] if e.get("event") in PROBLEM_EVENTS),
      key=lambda e: e.get("createdAt") or "", default={},
  )
  if flag is None:
    flag = PROBLEM_EVENTS.get(latest.get("event"))
  if flag is None:
    closed = status in ("ROLLED_BACK", "CONFIRMED", "CONFIRMED_AUTOMATICALLY")
    if old_status and status != old_status and (closed or _problem_status(old_status) is True):
      flag = False
    else:
      flag = was_open
  support = (latest.get("event") == "PROBLEM_RESOLVED"
             and (latest.get("user") or {}).get("role") in ("MODERATOR", "SUPPORT"))
  return flag, support


def _problem_title(opened, support):
  if opened:
    return "⚠️ Открыта проблема по сделке"
  if support:
    return "🛡 Поддержка решила проблему по сделке"
  return "✅ Проблема по сделке решена"


class AutomationWorkers:

  def __init__(self, api, pm, bot, cfg: dict):
    self.api = api
    self.pm = pm
    self.bot = bot
    self.cfg = cfg
    self.my_user_id = None
    self.processed_messages = set()
    self._recent_resolutions = {}
    self.last_timing_minute = ""
    self.last_interval_bump_ts = 0.0
    self.last_expired_check_ts = 0.0
    self.last_smm_confirm_check_ts = 0.0
    self.reported_conn_state = "healthy"
    self.outage_started_ts = 0.0

  def _build_deal_kb(self, deal_id: str, chat_id: str):
    kb = InlineKeyboardBuilder()
    kb.button(text="💬 Написать", callback_data=f"chat:reply:{chat_id}")
    kb.button(text="📋 Заготовки", callback_data=f"chat:presets:{chat_id}")
    kb.button(text="🧾 Просмотр сделки", callback_data=f"deal:view:{deal_id}")
    kb.button(text="📜 Просмотр чата", callback_data=f"chat:hist:{chat_id}")
    kb.button(text="🔗 Ссылка", url=f"https://playerok.com/deal/{deal_id}")
    kb.adjust(2, 2, 1)
    return kb.as_markup()

  async def notify_admins(
      self, text: str, reply_markup=None, notif_key: str = None
  ):
    if notif_key and await get_setting(notif_key) != "1":
      return

    user_ids = await get_authorized_user_ids()
    for uid in user_ids:
      try:
        await self.bot.send_message(
            uid,
            text,
            reply_markup=reply_markup,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
      except Exception as exc:
        logging.warning("Не удалось отправить уведомление %s (%s)", notif_key, type(exc).__name__)

  def _format_delivery_message(
      self, template: str, payload_text: str, buyer: str, qty: int
  ) -> str:
    text = template
    if "{лог выдачи}" in text:
      text = text.replace("{лог выдачи}", payload_text)
    elif "{товар}" in text:
      text = text.replace("{товар}", payload_text)
    else:
      text = f"{text}\n\n{payload_text}" if text.strip() else payload_text

    return text.replace("{покупатель}", buyer).replace("{количество}", str(qty))

  async def _track_deals(self, deals, *, chat_event=False, moderator=False):
    # Both workers update the same row. Finish the transaction before Telegram I/O.
    notices = []
    async with aiosqlite.connect(DB_PATH) as db:
      await db.execute("BEGIN IMMEDIATE")
      now = monotonic()
      self._recent_resolutions = {
          did: until for did, until in self._recent_resolutions.items() if until > now
      }
      for deal in deals:
        did = deal["id"]
        async with db.execute(
            "SELECT status, has_complaint FROM tracked_deals WHERE deal_id = ?", (did,)
        ) as cur:
          prev = await cur.fetchone()
        old_status, old_flag = prev or ("", 0)
        was_open = bool(old_flag)
        status = (deal.get("status") or old_status or "").upper()
        opened, support = _problem_state(deal, old_status, was_open)
        # A standalone resolution tag matters even when both polls saw no problem.
        # Suppress the matching tag if the deal poll already announced it.
        standalone = chat_event and not opened and self._recent_resolutions.pop(did, None) is None
        if prev and not standalone and (status, opened) == (old_status, was_open):
          continue
        await db.execute(
            "INSERT INTO tracked_deals(deal_id, status, has_complaint) VALUES (?, ?, ?) "
            "ON CONFLICT(deal_id) DO UPDATE SET status=excluded.status, "
            "has_complaint=excluded.has_complaint", (did, status, int(opened))
        )
        # Do not message old SENT orders imported on the first scan.
        if status == "SENT" and old_status in ("PAID", "PENDING"):
          await db.execute(
              "INSERT OR IGNORE INTO deal_reminders(deal_id,sent_at) VALUES (?,?)", (did, time())
          )
        elif status != "SENT":
          await db.execute("DELETE FROM deal_reminders WHERE deal_id=?", (did,))
        if opened:
          self._recent_resolutions.pop(did, None)
        elif was_open and not chat_event:
          self._recent_resolutions[did] = now + max(60, 3 * int(self.cfg.get("chats_interval", 6)))
        if opened != was_open or standalone:
          notices.append((deal, _problem_title(opened, support or moderator), "notif_complaint"))
        if old_status and status != old_status and _problem_status(status) is None:
          title = STATUS_TITLES.get(status, "🔄 Статус сделки изменился")
          if status == "CONFIRMED" and (was_open or support):
            title = "✅ Сделка подтверждена"
          notices.append((deal, title, "notif_deal_status"))
      await db.commit()

    for deal, title, key in notices:
      did = deal["id"]
      chat_id = (deal.get("chat") or {}).get("id", "")
      lines = [f"<b>{title}</b>", "", f"🧾 <b>Сделка:</b> <code>{escape(str(did))}</code>"]
      if not chat_event:
        buyer = (deal.get("user") or {}).get("username") or "Покупатель"
        item = (deal.get("item") or {}).get("name") or "Лот"
        lines.extend([
            f"👤 <b>Покупатель:</b> {escape(buyer)}",
            f"📦 <b>Товар:</b> {escape(item)}",
            f"💰 <b>Сумма:</b> {float(deal.get('price') or 0):g}₽",
        ])
      await self.notify_admins(
          "\n".join(lines), reply_markup=self._build_deal_kb(did, chat_id), notif_key=key,
      )

  async def _send_reminders(self, deals):
    if await get_setting("auto_confirm_msg") != "1":
      return
    first = max(1, int(await get_setting("reminder_first_minutes"))) * 60
    repeat = max(0, int(await get_setting("reminder_repeat_minutes"))) * 60
    body = (await get_setting("confirm_reminder_text")).strip()
    if not body:
      return
    now = time()
    current = {d["id"]: d for d in deals}
    async with aiosqlite.connect(DB_PATH) as db:
      async with db.execute("""
          SELECT r.deal_id, r.last_at FROM deal_reminders r JOIN tracked_deals t USING(deal_id)
          WHERE t.status='SENT' AND t.has_complaint=0 AND retry_at<=?
          AND ((last_at=0 AND sent_at+?<=?) OR (last_at>0 AND ?>0 AND last_at+?<=?))
      """, (now, first, now, repeat, repeat, now)) as cur:
        due = await cur.fetchall()
      if any(did not in current for did, _ in due):
        for d in await self.api.get_unconfirmed_deals():
          current.setdefault(d["id"], d)
      for did, last in due:
        deal = current.get(did)
        if not deal:
          # Outside both pages. Never send without fresh confirmation of SENT.
          await db.execute("UPDATE deal_reminders SET retry_at=? WHERE deal_id=?", (now+600, did))
          await db.commit()
          continue
        chat = (deal.get("chat") or {}).get("id")
        if not chat or deal.get("status") != "SENT" or _problem_state(deal, "SENT", False)[0]:
          continue
        # Reserve before network I/O so another scan cannot resend a late reminder.
        claim = await db.execute("""
            UPDATE deal_reminders SET last_at=?,retry_at=0
            WHERE deal_id=? AND last_at=? AND retry_at<=?
            AND EXISTS (SELECT 1 FROM tracked_deals WHERE deal_id=? AND status='SENT' AND has_complaint=0)
            AND EXISTS (SELECT 1 FROM settings WHERE key='auto_confirm_msg' AND value='1')
        """, (now, did, last, now, did))
        await db.commit()
        if claim.rowcount:
          try:
            await self.api.send_message(chat, body, use_branding=False)
          except Exception as exc:
            logging.warning("Напоминание %s: %s", did, type(exc).__name__)
            await db.execute("UPDATE deal_reminders SET last_at=?,retry_at=? WHERE deal_id=? AND last_at=?",
                             (last, now+300, did, now))
            await db.commit()

  async def deals_worker(self):
    while True:
      if not self.cfg.get("playerok_token"):
        await asyncio.sleep(5)
        continue

      try:
        all_deals = await self.api.get_recent_deals(limit=40)
        await self._track_deals(all_deals)

        deals = [
            d for d in all_deals if (d.get("status") or "").upper() == "PAID"
        ]
        for deal in deals:
          deal_id = deal["id"]
          async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "SELECT 1 FROM sales_history WHERE order_id = ?", (deal_id,)
            )
            if await cur.fetchone():
              continue

          lot_id = deal["item"]["id"]
          lot_title = deal["item"]["name"]
          qty = deal.get("quantity", 1)
          amount = float(deal.get("price", 0))
          comm = float(await get_setting("commission_rate"))
          net_amount = round(amount * (1 - comm), 2)
          buyer = (deal.get("user") or {}).get("username") or "Покупатель"
          chat_id = (deal.get("chat") or {}).get("id") or ""

          await self.notify_admins(
              "📋 <b>Новая сделка</b>\n\n"
              f"🧾 <b>Сделка:</b> <code>{deal_id}</code>\n"
              f"👤 <b>Покупатель:</b> {escape(buyer)}\n"
              f"📦 <b>Товар:</b> {escape(lot_title)}\n"
              f"💰 <b>Сумма:</b> {amount:g}₽",
              reply_markup=self._build_deal_kb(deal_id, chat_id),
              notif_key="notif_new_deal",
          )

          await self.pm.trigger("on_new_order", deal=deal)

          # Проверяем, перехватывает ли сделку плагин Auto-SMM
          smm_handled = await _try_auto_smm(self.pm, deal, self.api.send_message, self.notify_admins)
          if smm_handled is None or (not smm_handled and not chat_id):
            # Unknown ownership: retry on the next poll, never fall back to delivery.
            continue

          delivered_ok = False
          if not smm_handled and await get_setting("auto_delivery") == "1":
            rule = await find_matching_delivery_rule(lot_title)
            if not rule:
              await self.notify_admins(
                  "ℹ️ <b>Заказ без автовыдачи:</b>\n"
                  f"Лот: <b>{lot_title}</b> (x{qty}) — подходящее ключевое"
                  " слово не найдено.",
                  reply_markup=self._build_deal_kb(deal_id, chat_id),
                  notif_key="notif_delivery",
              )
            elif not rule["is_active"]:
              await self.notify_admins(
                  f"⏸ <b>Автовыдача по ключу «{rule['keyword']}»"
                  " выключена!</b>\n"
                  f"Заказ <code>{deal_id}</code> ({lot_title}) ожидает ручной"
                  " выдачи.",
                  reply_markup=self._build_deal_kb(deal_id, chat_id),
                  notif_key="notif_delivery",
              )
            else:
              payload_text = None
              rem_cnt = 0

              if rule["mode"] == "single":
                payload_text = rule["single_content"]
              else:
                items = await pop_rule_stock(rule["id"], qty, deal_id)
                if items:
                  payload_text = (
                      "\n".join(f"{i+1}) {x}" for i, x in enumerate(items))
                      if qty > 1
                      else items[0]
                  )
                  updated_rule = await get_delivery_rule(rule["id"])
                  rem_cnt = updated_rule["stock_count"] if updated_rule else 0
                else:
                  await self.notify_admins(
                      "🚨 <b>Закончился товар в автовыдаче!</b>\n"
                      f"Ключ: <b>{rule['keyword']}</b> | Лот: {lot_title}"
                      f" (нужно {qty} шт.)",
                      reply_markup=self._build_deal_kb(deal_id, chat_id),
                      notif_key="notif_delivery",
                  )

              if payload_text:
                msg = self._format_delivery_message(
                    rule["template"], payload_text, buyer, qty
                )
                msg = await self.pm.trigger(
                    "before_delivery", deal=deal, data=msg
                )
                await self.api.send_message(chat_id, msg, use_branding=True)
                await self.api.confirm_deal_sent(deal_id)
                delivered_ok = True
                await self.pm.trigger("after_delivery", deal=deal)

                header_title = (
                    "🚀📦 <b>Выдан товар из мультивыдачи</b>"
                    if rule["mode"] == "multi"
                    else "🚀📦 <b>Выдан товар из автовыдачи</b>"
                )
                spoiler_block = f"<tg-spoiler>{payload_text}</tg-spoiler>"
                rem_line = (
                    f"\n\nОсталось: <b>{rem_cnt}</b>"
                    if rule["mode"] == "multi"
                    else "\n\nОсталось: ♾"
                )

                await self.notify_admins(
                    f"{header_title}\n\n"
                    f"🧾 <b>Сделка:</b> <code>{deal_id}</code>\n"
                    f"👤 <b>Покупатель:</b> {buyer}\n"
                    f"📦 <b>Товар:</b> {lot_title}\n"
                    f"💰 <b>Сумма:</b> {amount:g}₽\n"
                    f"🧩 <b>Ключевая фраза:</b> {rule['keyword']}\n"
                    f"<b>Выданная строка:</b>\n{spoiler_block}{rem_line}",
                    reply_markup=self._build_deal_kb(deal_id, chat_id),
                    notif_key="notif_delivery",
                )

                if rule["mode"] == "multi":
                  if (
                      rem_cnt == 0
                      and await get_setting("auto_unpublish") == "1"
                  ):
                    try:
                      await self.api.unpublish_item(lot_id)
                      await self.notify_admins(
                          f"🛑 <b>Анти-оверселл:</b> в выдаче"
                          f" «{rule['keyword']}» 0 шт., лот <b>{lot_title}</b>"
                          " снят с продажи.",
                          notif_key="notif_delivery",
                      )
                    except Exception:
                      pass

          # Для Auto-SMM подтверждение задаётся на карточке.
          if (
              not smm_handled
              and not delivered_ok
              and await get_setting("auto_confirm") == "1"
          ):
            c_mode = await get_setting("confirm_filter_mode")
            if await is_lot_allowed_by_filter("confirm", c_mode, lot_title):
              try:
                await self.api.confirm_deal_sent(deal_id)
                await self.notify_admins(
                    f"📦 <b>Автоподтверждение сделки:</b> заказ"
                    f" <code>{deal_id}</code> ({lot_title}) переведён в"
                    " «Отправлено».",
                    reply_markup=self._build_deal_kb(deal_id, chat_id),
                    notif_key="notif_deal_status",
                )
              except Exception:
                pass

          async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "INSERT INTO sales_history (order_id, lot_id, lot_title, buyer,"
                " quantity, amount, net_amount) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (deal_id, lot_id, lot_title, buyer, qty, amount, net_amount),
            )
            await db.commit()

          if await get_setting("auto_relist") == "1":
            r_mode = await get_setting("relist_filter_mode")
            if await is_lot_allowed_by_filter("relist", r_mode, lot_title):
              rule = await find_matching_delivery_rule(lot_title)
              can_relist = True
              if (
                  rule
                  and rule["mode"] == "multi"
                  and rule["stock_count"] == 0
                  and await get_setting("auto_unpublish") == "1"
              ):
                can_relist = False

              if can_relist:
                grouped = await self.api.get_all_lots_detailed()
                target = next(
                    (x for x in grouped["completed"] if x["id"] == lot_id), None
                )
                if target:
                  prem_cost = float(target.get("premiumPublishPrice") or 0)
                  max_cost = float(await get_setting("max_relist_cost"))
                  if prem_cost <= max_cost:
                    await asyncio.sleep(2)
                    await self.api.publish_item(lot_id)
                    await self.pm.trigger(
                        "on_lot_relisted", lot_id=lot_id, title=lot_title
                    )
                    await self.notify_admins(
                        f"♻️ <b>Автовыставление:</b> {lot_title} (цена:"
                        f" <code>{prem_cost} ₽</code>)",
                        notif_key="notif_deal_status",
                    )

        now_ts = datetime.now(MSK_TZ).timestamp()

        # Проверяем отложенные подтверждения Auto-SMM (раз в 30 сек.)
        if (now_ts - self.last_smm_confirm_check_ts) >= 30:
          self.last_smm_confirm_check_ts = now_ts
          await _try_auto_smm_confirms(self.pm, self.api, self.notify_admins, all_deals)
          try:
            await self._send_reminders(all_deals)
          except Exception as exc:
            logging.warning("Проверка напоминаний: %s", type(exc).__name__)

        if (
            await get_setting("auto_relist") == "1"
            and await get_setting("relist_expired") == "1"
            and (now_ts - self.last_expired_check_ts) >= 180
        ):
          self.last_expired_check_ts = now_ts
          grouped = await self.api.get_all_lots_detailed()
          r_mode = await get_setting("relist_filter_mode")
          max_cost = float(await get_setting("max_relist_cost"))
          for exp_item in grouped.get("expired", []):
            if await is_lot_allowed_by_filter(
                "relist", r_mode, exp_item["name"]
            ):
              prem_cost = float(exp_item.get("premiumPublishPrice") or 0)
              if prem_cost <= max_cost:
                try:
                  await self.api.publish_item(exp_item["id"])
                  await self.notify_admins(
                      f"♻️ <b>Восстановлен истекший товар:</b>"
                      f" {exp_item['name']}",
                      notif_key="notif_deal_status",
                  )
                  await asyncio.sleep(1.5)
                except Exception:
                  pass

      except Exception as e:
        print(f"[DealsWorker Error] {e}")
      await asyncio.sleep(int(self.cfg.get("deals_interval", 7)))

  async def bump_worker(self):
    while True:
      if not self.cfg.get("playerok_token"):
        await asyncio.sleep(5)
        continue

      try:
        if await get_setting("auto_bump") == "1":
          sched_mode = await get_setting("bump_schedule_mode")
          should_run = False
          now_msk = datetime.now(MSK_TZ)

          if sched_mode == "timing":
            cur_hm = now_msk.strftime("%H:%M")
            raw_timings = await get_setting("bump_timings_msk")
            timings = [t.strip() for t in raw_timings.split(",") if t.strip()]
            if cur_hm in timings and self.last_timing_minute != cur_hm:
              self.last_timing_minute = cur_hm
              should_run = True
          else:
            hours = float(await get_setting("bump_interval_hours") or 2)
            sec = max(300, int(hours * 3600))
            now_ts = now_msk.timestamp()
            if now_ts - self.last_interval_bump_ts >= sec:
              self.last_interval_bump_ts = now_ts
              should_run = True

          if should_run:
            grouped = await self.api.get_all_lots_detailed()
            f_mode = await get_setting("bump_filter_mode")
            bumped_names = []
            for item in grouped["active"]:
              if item.get("canBump") and await is_lot_allowed_by_filter(
                  "bump", f_mode, item["name"]
              ):
                await self.api.bump_item(item["id"])
                bumped_names.append(item["name"])
                await asyncio.sleep(1.5)
            if bumped_names:
              await self.pm.trigger("on_items_bumped", count=len(bumped_names))
              await self.notify_admins(
                  f"⬆️ <b>Товар поднят ({len(bumped_names)} шт.):</b>\n"
                  + "\n".join(f"• {n}" for n in bumped_names[:10]),
                  notif_key="notif_bumped",
              )
      except Exception as e:
        print(f"[BumpWorker Error] {e}")

      await asyncio.sleep(20)

  async def chat_worker(self):
    async with aiosqlite.connect(DB_PATH) as db:
      await db.execute(
          "CREATE TABLE IF NOT EXISTS processed_messages ("
          "msg_id TEXT PRIMARY KEY, "
          "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
      )
      await db.commit()
      cur = await db.execute("SELECT COUNT(*) FROM processed_messages")
      is_first_seed = (await cur.fetchone())[0] == 0

    seeded = not is_first_seed

    while True:
      if not self.cfg.get("playerok_token"):
        await asyncio.sleep(5)
        continue

      try:
        if not self.my_user_id:
          info = await self.api.get_account_info()
          self.my_user_id = info.get("id")

        chats = await self.api.get_unread_chats()

        if not seeded:
          async with aiosqlite.connect(DB_PATH) as db:
            for chat in chats:
              last_msg = chat.get("lastMessage")
              if last_msg and last_msg.get("id"):
                mid = last_msg["id"]
                self.processed_messages.add(mid)
                await db.execute(
                    "INSERT OR IGNORE INTO processed_messages (msg_id) VALUES (?)",
                    (mid,),
                )
            await db.commit()
          seeded = True
          await asyncio.sleep(int(self.cfg.get("chats_interval", 6)))
          continue

        for chat in chats:
          last_msg = chat.get("lastMessage")
          if not last_msg:
            continue
          msg_id = last_msg["id"]
          sender = last_msg.get("user") or {}
          msg_text = (last_msg.get("text") or "").strip()
          if msg_id in self.processed_messages:
            continue
          if self.my_user_id and sender.get("id") == self.my_user_id and msg_text not in PROBLEM_TAGS:
            continue

          async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "SELECT 1 FROM processed_messages WHERE msg_id = ?", (msg_id,)
            )
            if await cur.fetchone():
              self.processed_messages.add(msg_id)
              continue
            await db.execute(
                "INSERT OR IGNORE INTO processed_messages (msg_id) VALUES (?)",
                (msg_id,),
            )
            await db.commit()

          self.processed_messages.add(msg_id)

          chat_id = chat["id"]
          if msg_text in PROBLEM_TAGS:
            did = (last_msg.get("deal") or {}).get("id")
            moderator = bool(last_msg.get("moderator")) or (
                (sender.get("username") or "").lower() == "support"
            )
            opened = PROBLEM_TAGS[msg_text]
            if did:
              await self._track_deals(
                  [{"id": did, "chat": {"id": chat_id}, "hasProblem": opened}],
                  chat_event=True, moderator=moderator,
              )
            elif moderator or not sender.get("id") or (
                (sender.get("username") or "").lower() in ("system", "playerok")
            ):
              kb = InlineKeyboardBuilder()
              kb.button(text="📜 Просмотр чата", callback_data=f"chat:hist:{chat_id}")
              await self.notify_admins(
                  f"<b>{_problem_title(opened, moderator)}</b>",
                  reply_markup=kb.as_markup(), notif_key="notif_complaint",
              )
            continue
          if msg_text.startswith("{{") and msg_text.endswith("}}"):
            continue

          file_url = (last_msg.get("file") or {}).get("url")
          if file_url:
            link_line = f"🖼 Скрин: {file_url}"
            display_text = f"{msg_text}\n{link_line}" if msg_text else link_line
          else:
            display_text = msg_text or "(пустое сообщение)"

          display_text = escape(display_text)
          buyer_name = escape(sender.get("username") or "Покупатель")
          text_lower = msg_text.lower()

          is_system = (not sender.get("username")) or sender.get(
              "username", ""
          ).lower() in ("system", "playerok", "support")

          await self.pm.trigger("on_new_message", chat=chat, message=last_msg)

          kb = InlineKeyboardBuilder()
          kb.button(text="💬 Написать", callback_data=f"chat:reply:{chat_id}")
          kb.button(text="📋 Заготовки", callback_data=f"chat:presets:{chat_id}")
          kb.button(
              text="📜 Просмотр чата", callback_data=f"chat:hist:{chat_id}"
          )
          kb.adjust(2, 1)

          if is_system:
            await self.notify_admins(
                "🖥 <b>Новое системное сообщение</b>:\n\n"
                f"<blockquote>{display_text}</blockquote>",
                reply_markup=kb.as_markup(),
                notif_key="notif_sys_msg",
            )
          else:
            await self.notify_admins(
                f"💬 <b>Новое сообщение от {buyer_name}</b>:\n\n"
                f"<blockquote>{display_text}</blockquote>",
                reply_markup=kb.as_markup(),
                notif_key="notif_user_msg",
            )

          # Если по этому чату заказ Auto-SMM ждёт ссылку — запускаем накрутку
          if not is_system and msg_text:
            if await _try_auto_smm_chat(
                self.pm, chat_id, msg_text, self.api.send_message, self.notify_admins,
                sender_id=sender.get("id"), message_id=msg_id,
                get_deal=self.api.get_deal_by_id, created_at=last_msg.get("createdAt"),
                get_history=self.api.get_chat_messages,
            ):
              continue

          if not is_system and msg_text and await get_setting("auto_reply") == "1":
            async with aiosqlite.connect(DB_PATH) as db:
              cur = await db.execute(
                  "SELECT trigger_word, response_text FROM auto_replies WHERE is_active = 1"
              )
              rules = await cur.fetchall()

            for trigger, reply in rules:
              if trigger and trigger.lower() in text_lower:
                await self.api.send_message(chat_id, reply, use_branding=True)
                await self.notify_admins(
                    f"⚡ <b>Получена команда</b> <code>{escape(trigger)}</code> от"
                    f" <b>{buyer_name}</b>!\n"
                    "🤖 Автоответ отправлен.",
                    notif_key="notif_command",
                )
                break
      except Exception as e:
        print(f"[ChatWorker Error] {e}")
      await asyncio.sleep(int(self.cfg.get("chats_interval", 6)))

  async def ban_monitor_worker(self):
    while True:
      if not self.cfg.get("playerok_token"):
        await asyncio.sleep(5)
        continue

      try:
        grouped = await self.api.get_all_lots_detailed()
        async with aiosqlite.connect(DB_PATH) as db:
          for item in grouped["blocked"]:
            lot_id = item["id"]
            cur = await db.execute(
                "SELECT 1 FROM known_bans WHERE lot_id = ?", (lot_id,)
            )
            if await cur.fetchone():
              continue
            await db.execute(
                "INSERT INTO known_bans (lot_id) VALUES (?)", (lot_id,)
            )
            await db.commit()

            reason = item.get("declineReason") or "Не указана модератором"
            await self.pm.trigger("on_lot_banned", item=item)
            await self.notify_admins(
                "⛔ <b>Лот заблокирован / отклонен!</b>\n"
                f"Название: <b>{item['name']}</b>\n"
                f"Причина: <i>{reason}</i>",
                notif_key="notif_sys_msg",
            )

          reviews = await self.api.get_recent_reviews(limit=5)
          for r in reviews:
            rid = r.get("id")
            if not rid:
              continue
            cur = await db.execute(
                "SELECT 1 FROM known_reviews WHERE review_id = ?", (rid,)
            )
            if await cur.fetchone():
              continue
            await db.execute(
                "INSERT INTO known_reviews (review_id) VALUES (?)", (rid,)
            )
            await db.commit()
            stars = "⭐" * int(r.get("rating") or 5)
            author = (r.get("user") or {}).get("username", "Покупатель")
            rtxt = r.get("text") or "—"
            rdate = (r.get("createdAt") or "")[:19].replace("T", " ")
            await self.notify_admins(
                "✨ <b>Новый отзыв по сделке</b>\n\n"
                f"👤 <b>Покупатель:</b> {author}\n"
                f"⭐ <b>Оценка:</b> {stars}\n"
                f"📝 <b>Оставил:</b> {author}\n"
                f"💬 <b>Текст:</b> {rtxt}\n"
                f"📅 <b>Дата:</b> {rdate}",
                notif_key="notif_review",
            )
      except Exception as e:
        print(f"[BanMonitor Error] {e}")
      await asyncio.sleep(int(self.cfg.get("bans_interval", 120)))

  async def health_monitor_worker(self):
    while True:
      # Останавливаем задачу плагина и при удалении во время простоя.
      self.pm.get_plugin("auto_smm")
      if not self.cfg.get("playerok_token"):
        await asyncio.sleep(10)
        continue

      state = self.api.connection_state

      if state != self.reported_conn_state:
        if state == "fatal":
          self.outage_started_ts = datetime.now(MSK_TZ).timestamp()
          kb = InlineKeyboardBuilder()
          kb.button(text="🔑 Обновить Cookie Token", callback_data="auth:start")
          await self.notify_admins(
              "🔑 <b>Проверьте авторизацию в Playerok.</b>\n\n"
              "Если сессия истекла, обновите Cookie Token.",
              reply_markup=kb.as_markup(),
          )
          self.reported_conn_state = "fatal"

        elif state == "degraded":
          self.outage_started_ts = datetime.now(MSK_TZ).timestamp()
          await self.notify_admins(
              f"{PLAYEROK_UNAVAILABLE}\n"
              "Бот переподключится автоматически."
          )
          self.reported_conn_state = "degraded"

        elif state == "healthy" and self.reported_conn_state in (
            "degraded",
            "fatal",
        ):
          downtime = (
              int(datetime.now(MSK_TZ).timestamp() - self.outage_started_ts)
              if self.outage_started_ts
              else 0
          )
          await self.notify_admins(
              "🟢 <b>Соединение с серверами Playerok восстановлено!</b>\n"
              f"⏱ Время нестабильной работы: <code>{downtime} сек.</code> |"
              f" Пинг: <code>{self.api.last_latency_ms} мс</code>"
          )
          self.reported_conn_state = "healthy"
          self.outage_started_ts = 0.0

      await asyncio.sleep(5)


# Auto-SMM hooks
async def _try_auto_smm(pm, deal: dict, send_chat_msg, notify_admins=None) -> bool | None:
  smm = pm.get_plugin("auto_smm")
  if smm is None:
    return False
  try:
    return await smm.on_new_deal(deal, send_chat_msg, notify_admins)
  except Exception:
    logging.exception("Ошибка проверки Auto-SMM для сделки %s", deal.get("id"))
    return None


async def _try_auto_smm_chat(
    pm, chat_id: str, msg_text: str, send_chat_msg, notify_admins, **context
) -> bool:
  smm = pm.get_plugin("auto_smm")
  if smm is None:
    return False
  try:
    return await smm.on_chat_message(
        chat_id, msg_text, send_chat_msg, notify_admins, **context
    )
  except Exception as exc:
    logging.warning("Ошибка диалога Auto-SMM: %s", type(exc).__name__)
    return True


async def _try_auto_smm_confirms(pm, api, notify_admins, deals):
  smm = pm.get_plugin("auto_smm")
  if smm is None:
    return
  try:
    await smm.process_pending_confirms(api, notify_admins, deals)
  except Exception as e:
    print(f"[Auto-SMM Confirm Hook Error] {e}")
