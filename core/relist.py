"""Автовыставление проданных и истёкших лотов через журнал SQLite."""
import logging
import re
from dataclasses import dataclass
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


async def _fresh_sale(api, did):
    try:
        return await api.get_deal_by_id(did)
    except RuntimeError as exc:
        # A schema mismatch on 'deal' need not block the working 'deals' query
        # used by the sales worker. Never use its old snapshot to approve a debit.
        error = str(exc).upper()
        if not any(code in error for code in (
            "GRAPHQL_VALIDATION_FAILED", "CANNOT QUERY FIELD", "UNKNOWN FIELD",
            "UNKNOWN ARGUMENT", "PERSISTED_QUERY_NOT_FOUND",
        )):
            raise
        logging.warning("Проверка продажи: запрос deal несовместим, обновляю список продаж")
        sales = await api.get_recent_deals(limit=40)
        return next((d for d in sales if d.get("id") == did), None)


@dataclass(frozen=True)
class PublicationOffer:
    kind: str
    priority_id: str
    cost: Decimal

    @property
    def label(self):
        return "Премиум" if self.kind == "PREMIUM" else "Обычный"


class PublicationCheckError(Exception):
    """A pre-publication message suitable for an administrator."""


def _failure_reason(exc):
    # Never include raw HTTP bodies, GraphQL variables or credentials in Telegram.
    error = str(exc).upper()
    if "429" in error or "TOO_MANY_REQUESTS" in error:
        return "Playerok ограничил частоту запросов (429)"
    if "HTTP 401" in error or "UNAUTHENTICATED" in error or "UNAUTHORIZED" in error:
        return "проверьте авторизацию Playerok (401)"
    if "HTTP 403" in error or "FORBIDDEN" in error:
        return "Playerok отказал в доступе (403)"
    if "GRAPHQL_VALIDATION_FAILED" in error or "CANNOT QUERY FIELD" in error:
        return "Playerok не поддерживает формат запроса"
    if "GRAPHQL" in error:
        return "Playerok отклонил запрос GraphQL"
    if isinstance(exc, TimeoutError):
        return "Playerok не ответил вовремя"
    if isinstance(exc, OSError) or type(exc).__name__ == "PlayerokUnavailable":
        return "нет связи с Playerok"
    return f"ошибка {type(exc).__name__}"


async def _check(stage, request):
    try:
        return await request
    except Exception as exc:
        reason = _failure_reason(exc)
        logging.warning("Проверка публикации (%s, %s): %s", stage, type(exc).__name__, reason)
        raise PublicationCheckError(f"{stage} — {reason}.") from exc


async def _lookup_item(request):
    try:
        return await request
    except RuntimeError as exc:
        # A sale can contain an ID for a snapshot which 'item' cannot open.
        # Do not mask auth, network or persisted-query errors as missing lots.
        if not re.search(r"\b(?:ITEM_)?NOT_FOUND\b|\bHTTP 404\b", str(exc), re.I):
            raise
        return None


async def publication_item(api, lid, *, slug=None, deal_id=None, expired=False):
    # Prefer the stable product URL for sales. A deal's ID may point to a copy.
    by_url_first = bool(deal_id and slug)
    if not by_url_first:
        item = await _check("Карточка товара", _lookup_item(api.get_item_by_id(lid, force_refresh=True)))
        if item and item.get("id") == lid:
            return item
        if deal_id:
            # Rows queued before the upgrade only contain the snapshot ID.
            deal = await _check("Проверка продажи", _fresh_sale(api, deal_id))
            if not _valid_sale(deal, lid) or deal.get("id") != deal_id:
                raise PublicationCheckError("Не удалось подтвердить продажу товара.")
            slug = deal["item"].get("slug")
    if slug:
        item = await _check("Карточка по ссылке", _lookup_item(api.get_item_by_slug(slug)))
        if (item and item.get("slug") == slug and item.get("id")
                and (deal_id or item["id"] == lid)):
            return item
    if by_url_first:
        item = await _check("Карточка товара", _lookup_item(api.get_item_by_id(lid, force_refresh=True)))
        if item and item.get("id") == lid:
            return item
    # Sold/expired lots may still exist in MyItemProfile when the detail
    # endpoint returns NOT_FOUND. Require an exact ID or the verified sale URL.
    groups = await _check("Список товаров", api.get_all_lots_detailed(
        force_refresh=True, relist_only=expired,
    ))
    for group in (("expired",) if expired else ("completed", "expired")):
        for row in groups.get(group, []):
            if row.get("id") != lid and not (deal_id and slug and row.get("slug") == slug):
                continue
            owner = (row.get("user") or {}).get("id")
            if (row.get("id") and owner and owner == api.my_user_id
                    and row.get("__typename", "MyItemProfile") == "MyItemProfile"):
                return row
    raise PublicationCheckError("Лот не найден в ваших товарах по ID или ссылке (404).")


def check_availability(item):
    if item.get("mayBePublished") is False or item.get("republishAvailable") is False:
        raise PublicationCheckError("Playerok пока не разрешает повторную публикацию.")
    quantity = item.get("quantity")
    stock = quantity.get("stock") if isinstance(quantity, dict) else quantity
    if stock is not None:
        try:
            count = Decimal(str(stock))
        except InvalidOperation:
            count = None
        if count is None or not count.is_finite() or count != count.to_integral_value():
            raise PublicationCheckError("Playerok вернул некорректный остаток товара.")
        if count <= 0:
            raise PublicationCheckError("Нет остатка на Playerok. Пополните товар на сайте.")


async def publication_offers(api, item):
    price = _money(item.get("rawPrice") if item.get("rawPrice") is not None else item.get("price"))
    if price is None:
        raise PublicationCheckError("Playerok не сообщил цену товара.")
    rows = await _check("Тарифы публикации", api.get_item_priority_statuses(item["id"], float(price)))
    offers = {}
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        pid = row.get("id")
        kind = str(row.get("type") or "").strip().upper()
        cost = _money(row.get("price"))
        if (kind not in ("DEFAULT", "PREMIUM") or not isinstance(pid, str)
                or not pid.strip() or cost is None):
            continue
        prev = offers.get(kind)
        if prev is None or (cost, pid) < (prev.cost, prev.priority_id):
            offers[kind] = PublicationOffer(kind, pid, cost)
    if not offers:
        raise PublicationCheckError("Нет тарифа с известной стоимостью.")
    return offers


def _select_offer(offers, item, mode):
    if mode == "premium" or (mode == "playerok" and item.get("priority") == "PREMIUM"):
        if "PREMIUM" not in offers:
            raise PublicationCheckError("Playerok не предложил тариф «Премиум» для этого товара.")
        return offers["PREMIUM"]
    return min(offers.values(), key=lambda o: (o.cost, o.kind))


async def reserve_manual_publication(lid, slug, requested_at):
    """Do not let a queued auto-relist repeat a manually confirmed payment."""
    async with aiosqlite.connect(db.DB_PATH) as conn:
        await conn.execute("BEGIN IMMEDIATE")
        cur = await conn.execute(
            """SELECT 1 FROM relist_queue WHERE (lot_id=? OR lot_slug=?)
               AND (state='sending' OR (state IN ('done','review') AND retry_at>=?))""",
            (lid, slug, requested_at),
        )
        if await cur.fetchone():
            return False
        await conn.execute(
            "UPDATE relist_queue SET state='skipped' WHERE (lot_id=? OR lot_slug=?) AND state='waiting'",
            (lid, slug),
        )
        await conn.commit()
        return True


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
                rows.append((f"sale:{did}", did, lid, item.get("slug") or None, item.get("name") or lid, created, did))
        if rows:
            async with aiosqlite.connect(db.DB_PATH) as conn:
                await conn.executemany("""
                    INSERT OR IGNORE INTO relist_queue(job_id,deal_id,lot_id,lot_slug,title,created)
                    SELECT ?,?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM sales_history WHERE order_id=?)
                """, rows)
                await conn.commit()

    async def _scan_expired(self, now):
        groups = await self.api.get_all_lots_detailed(force_refresh=True, relist_only=True)
        async with aiosqlite.connect(db.DB_PATH) as conn:
            # One expiry event per item until it is actually seen active again.
            await conn.executemany("""
                DELETE FROM relist_queue WHERE job_id=? AND state <> 'sending'
            """, [(f"expired:{it['id']}",) for it in groups.get("active", [])])
            await conn.executemany("""
                INSERT INTO relist_queue(job_id,lot_id,lot_slug,title,created)
                VALUES (?,?,?,?,?)
                ON CONFLICT(job_id) DO UPDATE SET lot_slug=excluded.lot_slug WHERE state='waiting'
            """, [(f"expired:{it['id']}", it["id"], it.get("slug") or None, it.get("name") or it["id"], now)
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

    async def _reserve(self, job, cost, tariff_mode, item):
        """Commit before the mutation. A crash or timeout must never cause another debit."""
        async with aiosqlite.connect(db.DB_PATH) as conn:
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute("SELECT value FROM settings WHERE key='max_relist_cost'")
            limit = _money((await cur.fetchone() or ("0",))[0])
            if limit is None or cost > limit:
                return False
            cur = await conn.execute("SELECT value FROM settings WHERE key='relist_tariff'")
            if (await cur.fetchone() or ("playerok",))[0] != tariff_mode:
                return False
            cur = await conn.execute("""
                UPDATE relist_queue SET state='sending', retry_at=?, lot_id=?
                WHERE job_id=? AND state='waiting'
                AND NOT EXISTS (SELECT 1 FROM relist_queue WHERE (lot_id=? OR lot_slug=?) AND state='sending')
                AND EXISTS (SELECT 1 FROM settings WHERE key='auto_relist' AND value='1')
                AND (deal_id IS NOT NULL OR EXISTS
                     (SELECT 1 FROM settings WHERE key='relist_expired' AND value='1'))
            """, (time() + 120, item["id"], job["job_id"], item["id"], item.get("slug") or None))
            await conn.commit()
            return cur.rowcount == 1

    async def _attempt(self, job):
        source_id, did = job["lot_id"], job["deal_id"]
        slug = job["lot_slug"]
        # The list cache often still has APPROVED immediately after a sale.
        item = await publication_item(self.api, source_id, slug=slug, deal_id=did, expired=not did)
        lid = item["id"]
        if did and not slug and item.get("slug"):
            slug = item["slug"]
            async with aiosqlite.connect(db.DB_PATH) as conn:
                await conn.execute("UPDATE relist_queue SET lot_slug=? WHERE job_id=? AND state='waiting'",
                                   (slug, job["job_id"]))
                await conn.commit()
        status = item.get("status")
        if did and item.get("keepInSale") is True:
            return await self._record(job, "skipped")
        if status != ("SOLD" if did else "EXPIRED"):
            if did and status in {"APPROVED", "ACTIVE", None}:
                return await self._wait(job)
            return await self._record(job, "skipped")

        title = item.get("name") or job["title"]
        mode = await db.get_setting("relist_filter_mode")
        if not await db.is_lot_allowed_by_filter("relist", mode, title):
            return await self._record(job, "skipped" if did else "waiting", delay=180)
        check_availability(item)
        tariff_mode = await db.get_setting("relist_tariff")
        offers = await publication_offers(self.api, item)
        if did:
            deal = await _check("Проверка продажи", _fresh_sale(self.api, did))
            if not deal:
                return await self._wait(job, "Не удалось обновить сделку перед публикацией.")
            if deal.get("id") != did or not (_valid_sale(deal, source_id) or _valid_sale(deal, lid)):
                return await self._record(job, "skipped")
            if lid != source_id and (not slug or deal["item"].get("slug") != slug or item.get("slug") != slug):
                return await self._record(job, "skipped")
            # Priority may have been reset on the sold listing, but is still
            # present in the sale snapshot.
            if tariff_mode == "playerok" and deal["item"].get("priority") == "PREMIUM":
                item = dict(item, priority="PREMIUM")
        offer = _select_offer(offers, item, tariff_mode)
        cost = offer.cost
        limit = _money(await db.get_setting("max_relist_cost"))
        if limit is None:
            return await self._wait(job, "Задайте корректный лимит цены в настройках.")
        if cost > limit:
            return await self._wait(job, f"Тариф «{offer.label}» стоит {cost} ₽, что выше лимита "
                                    f"{limit} ₽. Измените лимит в разделе «Автовыставление».")

        if did:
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
        if offer != _select_offer(await publication_offers(self.api, item), item, tariff_mode):
            return await self._wait(job, "Тариф изменился. Перепроверю стоимость позже.")
        if not await self._reserve(job, cost, tariff_mode, item):
            return
        try:
            ok = await self.api.publish_item(lid, priority_status_id=offer.priority_id)
        except Exception as exc:
            logging.warning("Автовыставление: нет подтверждения публикации (%s)", type(exc).__name__)
            ok = False
        if not ok:
            return await self._record(job, "review", _UNCERTAIN, expected="sending")
        await self._record(job, "done", f"Товар выставлен заново за {cost} ₽. Тариф «{offer.label}».",
                           expected="sending")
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
                    SELECT 1 FROM relist_queue other WHERE (other.lot_id=q.lot_id OR other.lot_slug=q.lot_slug)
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
            except PublicationCheckError as exc:
                await self._wait(job, f"{exc} Повторю проверку позже.")
            except Exception as exc:
                # A failed preflight is safe to retry. Once reserved, the conditional
                # update cannot move an ambiguous purchase back into the queue.
                logging.warning("Очередь автовыставления (%s)", type(exc).__name__)
                await self._wait(job, f"Очередь автовыставления — {_failure_reason(exc)}. Повторю проверку позже.")
