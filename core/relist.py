"""Автовыставление проданных и истёкших лотов через журнал SQLite."""
import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from html import escape
from time import time

import aiosqlite

from core import database as db


_SALE = {"PAID", "SENT", "CONFIRMED", "CONFIRMED_AUTOMATICALLY",
         "AUTO_CONFIRMED", "CONFIRMED_BY_SYSTEM", "COMPLETED_BY_SYSTEM"}
_DISCOVERY_WINDOW = 15 * 60
_RETRY_WINDOW = 30 * 60
_UNCERTAIN = ("Playerok не подтвердил публикацию. Проверьте лот и списания на сайте. "
              "Бот не будет повторять запрос для этого события.")


def _money(raw):
    try:
        value = Decimal(str(raw))
        if value.is_finite() and value >= 0 and value == value.quantize(Decimal("0.01")):
            return value
    except InvalidOperation:
        pass
    return None


def _created(deal):
    try:
        date = datetime.fromisoformat(deal.get("createdAt"))
        return (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def _valid_sale(deal, lot_id):
    return (deal and deal.get("direction") == "OUT" and deal.get("status") in _SALE
            and not deal.get("hasProblem") and (deal.get("item") or {}).get("id") == lot_id)


def _cheapest(statuses):
    offers = [(_money(row.get("price")), row["id"]) for row in statuses
              if row.get("id") and row.get("type") in ("DEFAULT", "PREMIUM")]
    return min((o for o in offers if o[0] is not None), default=None)


class RelistQueue:
    def __init__(self, api, pm, notify_admins, *, deal_lock=None):
        self.deal_lock = deal_lock
        self.api = api
        self.pm = pm
        self.notify = notify_admins
        self.next_expired = 0

    async def observe(self, deals):
        """Сохраняем событие до автовыдачи независимо от истории продаж."""
        if await db.get_setting("auto_relist") != "1":
            return
        now = time()
        earliest = max(now - _DISCOVERY_WINDOW, float(await db.get_setting("relist_since")))
        rows = []
        for deal in deals:
            item = deal.get("item") or {}
            did, lid = deal.get("id"), item.get("id")
            created = _created(deal)
            if did and lid and earliest <= created <= now + 60 and _valid_sale(deal, lid):
                rows.append((f"sale:{did}", did, lid, item.get("name") or lid, created, did))
        if rows:
            async with aiosqlite.connect(db.DB_PATH) as conn:
                await conn.executemany("""
                    INSERT OR IGNORE INTO relist_queue(job_id,deal_id,lot_id,title,created)
                    SELECT ?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM sales_history WHERE order_id=?)
                """, rows)
                await conn.commit()

    async def _scan_expired(self, now):
        groups = await self.api.get_all_lots_detailed(force_refresh=True)
        async with aiosqlite.connect(db.DB_PATH) as conn:
            # One expiry event per item until it is actually seen active again.
            await conn.executemany("""
                DELETE FROM relist_queue WHERE job_id=? AND state <> 'sending'
            """, [(f"expired:{it['id']}",) for it in groups.get("active", [])])
            await conn.executemany("""
                INSERT OR IGNORE INTO relist_queue(job_id,lot_id,title,created)
                VALUES (?,?,?,?)
            """, [(f"expired:{it['id']}", it["id"], it.get("name") or it["id"], now)
                  for it in groups.get("expired", []) if it.get("status") == "EXPIRED"])
            await conn.commit()

    async def _notice(self, job, message):
        await self.notify(f"♻️ <b>Автовыставление</b>\n{escape(job['title'])}\n{escape(message)}",
                          notif_key="notif_deal_status")

    async def _record(self, job, state, reason="", delay=0, expected="waiting"):
        async with aiosqlite.connect(db.DB_PATH) as conn:
            updated = await conn.execute("""
                UPDATE relist_queue SET state=?,reason=?,retry_at=?,attempts=attempts+1
                WHERE job_id=? AND state=?
            """, (state, reason, time() + delay, job["job_id"], expected))
            await conn.commit()
        if updated.rowcount and reason and reason != job["reason"]:
            await self._notice(job, reason)

    async def _wait(self, job, reason=""):
        delay = min(180, 10 * (2 ** min(job["attempts"], 5))) if job["deal_id"] else 180
        await self._record(job, "waiting", reason, delay)

    async def _reserve(self, job, cost):
        """Commit before the mutation. A crash or timeout must never cause another debit."""
        async with aiosqlite.connect(db.DB_PATH) as conn:
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute("SELECT value FROM settings WHERE key='max_relist_cost'")
            limit = _money((await cur.fetchone() or ("0",))[0])
            if limit is None or cost > limit:
                return False
            cur = await conn.execute("""
                UPDATE relist_queue SET state='sending', retry_at=?
                WHERE job_id=? AND state='waiting'
                AND NOT EXISTS (SELECT 1 FROM relist_queue WHERE lot_id=? AND state='sending')
                AND EXISTS (SELECT 1 FROM settings WHERE key='auto_relist' AND value='1')
                AND (deal_id IS NOT NULL OR EXISTS
                     (SELECT 1 FROM settings WHERE key='relist_expired' AND value='1'))
            """, (time() + 120, job["job_id"], job["lot_id"]))
            await conn.commit()
            return cur.rowcount == 1

    async def _attempt(self, job):
        lid, did = job["lot_id"], job["deal_id"]
        # The list cache often still has APPROVED immediately after a sale.
        item = await self.api.get_item_by_id(lid, force_refresh=True)
        if not item or item.get("id") != lid:
            return await self._wait(job, "Не удалось получить товар. Проверю ещё раз.")
        status = item.get("status")
        if status != ("SOLD" if did else "EXPIRED"):
            if did and status in {"APPROVED", "ACTIVE"} and item.get("keepInSale"):
                return await self._record(job, "skipped")
            if did and status in {"APPROVED", "ACTIVE", None}:
                return await self._wait(job)
            return await self._record(job, "skipped")

        title = item.get("name") or job["title"]
        mode = await db.get_setting("relist_filter_mode")
        if not await db.is_lot_allowed_by_filter("relist", mode, title):
            return await self._record(job, "skipped" if did else "waiting", delay=180)
        if item.get("mayBePublished") is False or item.get("republishAvailable") is False:
            return await self._wait(job, "Playerok пока не разрешает повторную публикацию.")
        stock = (item.get("quantity") or {}).get("stock")
        if stock is not None and int(stock) <= 0:
            return await self._wait(job, "Нет остатка на Playerok. Пополните товар на сайте.")
        price = _money(item.get("price") or item.get("rawPrice"))
        if price is None:
            return await self._wait(job, "Playerok не сообщил цену товара.")
        offer = _cheapest(await self.api.get_item_priority_statuses(lid, float(price)))
        if offer is None:
            return await self._wait(job, "Нет тарифа с известной стоимостью. Проверю ещё раз.")
        cost, priority_id = offer
        limit = _money(await db.get_setting("max_relist_cost"))
        if limit is None:
            return await self._wait(job, "Задайте корректный лимит цены в настройках.")
        if cost > limit:
            return await self._wait(job, f"Стоимость публикации {cost} ₽ выше лимита {limit} ₽.")

        if did:
            deal = await self.api.get_deal_by_id(did)
            if not deal:
                return await self._wait(job, "Не удалось обновить сделку перед публикацией.")
            if deal.get("id") != did or not _valid_sale(deal, lid):
                return await self._record(job, "skipped")
            async with aiosqlite.connect(db.DB_PATH) as conn:
                cur = await conn.execute(
                    "SELECT status, has_complaint FROM tracked_deals WHERE deal_id=?", (did,)
                )
                tracked = await cur.fetchone()
            if tracked and (tracked[0] not in _SALE or tracked[1]):
                return await self._record(job, "skipped")
        if await db.get_setting("auto_unpublish") == "1":
            rule = await db.find_matching_delivery_rule(title)
            if rule and rule["mode"] == "multi" and not rule["stock_count"]:
                return await self._wait(job, "В автовыдаче закончился товар. Пополните остаток.")
        if offer != _cheapest(await self.api.get_item_priority_statuses(lid, float(price))):
            return await self._wait(job, "Тариф изменился. Перепроверю стоимость позже.")
        if not await self._reserve(job, cost):
            return
        try:
            ok = await self.api.publish_item(lid, priority_status_id=priority_id)
        except Exception as exc:
            logging.warning("Автовыставление: нет подтверждения публикации (%s)", type(exc).__name__)
            ok = False
        if not ok:
            return await self._record(job, "review", _UNCERTAIN, expected="sending")
        await self._record(job, "done", f"Товар выставлен заново за {cost} ₽.", expected="sending")
        await self.pm.trigger("on_lot_relisted", lot_id=lid, title=title)

    async def process(self):
        if await db.get_setting("auto_relist") != "1":
            return
        now = time()
        expired_on = await db.get_setting("relist_expired") == "1"
        if expired_on and now >= self.next_expired:
            self.next_expired = now + 180
            try:
                await self._scan_expired(now)
            except Exception as exc:
                logging.warning("Не удалось получить истёкшие лоты (%s)", type(exc).__name__)

        async with aiosqlite.connect(db.DB_PATH) as conn:
            conn.row_factory = aiosqlite.Row
            # One listing may have multiple sales in the same polling interval.
            # Only the most recent event can refer to its current SOLD state.
            await conn.execute("""
                UPDATE relist_queue AS q SET state='skipped'
                WHERE q.state='waiting' AND q.deal_id IS NOT NULL AND EXISTS (
                    SELECT 1 FROM relist_queue other WHERE other.lot_id=q.lot_id
                    AND other.deal_id IS NOT NULL AND (other.created,other.job_id)>(q.created,q.job_id)
                )
            """)
            await conn.execute("""
                DELETE FROM relist_queue WHERE deal_id IS NOT NULL AND created < ?
                AND state IN ('done','skipped','review')
            """, (now - 86400,))
            cur = await conn.execute("""
                SELECT * FROM relist_queue WHERE state IN ('waiting','sending') AND retry_at<=?
                AND (? OR deal_id IS NOT NULL OR state='sending')
                ORDER BY deal_id IS NULL, retry_at, created DESC LIMIT 4
            """, (now, expired_on))
            jobs = await cur.fetchall()
            await conn.commit()

        for job in jobs:
            try:
                if job["state"] == "sending":
                    await self._record(job, "review", _UNCERTAIN, expected="sending")
                elif job["deal_id"] and job["created"] < now - _RETRY_WINDOW:
                    await self._record(job, "skipped", "Окно автовыставления истекло. Проверьте лот на сайте.")
                elif self.deal_lock and job["deal_id"]:
                    async with self.deal_lock(job["deal_id"]):
                        await self._attempt(job)
                else:
                    await self._attempt(job)
            except Exception as exc:
                # A failed preflight is safe to retry. Once reserved, the conditional
                # update cannot move an ambiguous purchase back into the queue.
                logging.warning("Проверка автовыставления (%s)", type(exc).__name__)
                await self._wait(job, "Не удалось проверить условия. Повторю проверку позже.")
