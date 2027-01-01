from time import time

import aiosqlite

DB_PATH = "playerock_cdx.db"

DEFAULT_SETTINGS = {
    "auto_delivery": "1",
    "auto_reply": "1",
    "auto_unpublish": "1",
    "auto_confirm_msg": "1",
    "reminder_first_minutes": "60",
    "reminder_repeat_minutes": "0",
    "confirm_reminder_text": "Не забудьте проверить товар, подтвердить выполнение заказа и оставить отзыв!",

    # Водяной знак
    "branding_enabled": "0",
    "branding_text": "⚡ <b>Автоматическая выдача</b>",

    # Автоподнятие
    "auto_bump": "0",
    "bump_filter_mode": "all",        # all | selected
    "bump_schedule_mode": "interval", # interval | timing
    "bump_interval_hours": "2",
    "bump_timings_msk": "10:00, 14:00, 18:00, 22:00",

    # Автовыставление
    "auto_relist": "0",
    "relist_expired": "1",

    # Автоподтверждение
    "auto_confirm": "0",
    "confirm_filter_mode": "all",     # all | selected

    # 9 типов уведомлений (1 = вкл, 0 = замьючено)
    "notif_user_msg": "1",
    "notif_sys_msg": "1",
    "notif_command": "1",
    "notif_new_deal": "1",
    "notif_delivery": "1",
    "notif_bumped": "1",
    "notif_review": "1",
    "notif_complaint": "1",
    "notif_deal_status": "1",

    "commission_rate": "0.15",
}


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
        for k, v in DEFAULT_SETTINGS.items():
            await db.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

        await db.execute("""
            CREATE TABLE IF NOT EXISTS authorized_users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                authorized_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS delivery_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                keyword TEXT UNIQUE,
                mode TEXT DEFAULT 'multi',
                template TEXT DEFAULT '{лог выдачи}',
                single_content TEXT DEFAULT '',
                is_active INTEGER DEFAULT 1
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS delivery_stock (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rule_id INTEGER,
                item_data TEXT,
                is_used INTEGER DEFAULT 0,
                order_id TEXT
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS keyword_exceptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                feature TEXT,
                keyword TEXT,
                UNIQUE(feature, keyword)
            )
        """)
        # Older versions used the same rows for inclusions and exclusions.
        # Preserve a previous inclusion list without turning it into exclusions.
        await db.execute("""
            UPDATE keyword_exceptions SET feature='relist_included_legacy'
            WHERE feature='relist' AND EXISTS (
                SELECT 1 FROM settings WHERE key='relist_filter_mode' AND value='selected'
            )
        """)
        await db.execute("UPDATE settings SET value='all' WHERE key='relist_filter_mode' AND value='selected'")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS auto_replies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trigger_word TEXT UNIQUE,
                response_text TEXT,
                is_active INTEGER DEFAULT 1
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS sales_history (
                order_id TEXT PRIMARY KEY,
                lot_id TEXT,
                lot_title TEXT,
                buyer TEXT,
                quantity INTEGER,
                amount REAL,
                net_amount REAL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS tracked_deals (
                deal_id TEXT PRIMARY KEY,
                status TEXT,
                has_complaint INTEGER DEFAULT 0
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS relist_queue (
                job_id TEXT PRIMARY KEY,
                deal_id TEXT,
                lot_id TEXT NOT NULL,
                title TEXT NOT NULL,
                created REAL NOT NULL,
                state TEXT DEFAULT 'waiting',
                retry_at REAL DEFAULT 0,
                attempts INTEGER DEFAULT 0,
                reason TEXT DEFAULT ''
            )
        """)
        columns = await (await db.execute("PRAGMA table_info(relist_queue)")).fetchall()
        if not any(row[1] == "lot_slug" for row in columns):
            await db.execute("ALTER TABLE relist_queue ADD COLUMN lot_slug TEXT")
        await db.execute("CREATE INDEX IF NOT EXISTS relist_due ON relist_queue(state,retry_at)")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS deal_reminders (
                deal_id TEXT PRIMARY KEY,
                sent_at REAL NOT NULL,
                last_at REAL NOT NULL DEFAULT 0,
                retry_at REAL NOT NULL DEFAULT 0
            )
        """)
        await db.execute("CREATE TABLE IF NOT EXISTS known_bans (lot_id TEXT PRIMARY KEY)")
        await db.execute("CREATE TABLE IF NOT EXISTS known_reviews (review_id TEXT PRIMARY KEY)")
        await db.commit()


async def is_user_authorized(user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT 1 FROM authorized_users WHERE user_id = ?", (user_id,))
        return (await cur.fetchone()) is not None


async def authorize_user(user_id: int, username: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR REPLACE INTO authorized_users (user_id, username) VALUES (?, ?)", (user_id, username))
        await db.commit()


async def get_authorized_user_ids() -> list[int]:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT user_id FROM authorized_users")
        return [r[0] for r in await cur.fetchall()]


async def get_setting(key: str) -> str:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = await cur.fetchone()
        return row[0] if row else DEFAULT_SETTINGS.get(key, "0")


async def set_setting(key: str, value: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))
        if key == "auto_relist":
            # Re-enabling the feature must not publish orders from the disabled period.
            await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('relist_since', ?)",
                             (str(time()),))
            if value != "1":
                await db.execute("UPDATE relist_queue SET state='skipped' WHERE state='waiting' AND deal_id IS NOT NULL")
        await db.commit()


async def toggle_setting(key: str) -> bool:
    new_val = "0" if await get_setting(key) == "1" else "1"
    await set_setting(key, new_val)
    return new_val == "1"


async def get_all_delivery_rules(mode_filter: str = None) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        if mode_filter:
            cur = await db.execute(
                "SELECT id, keyword, mode, template, single_content, is_active FROM delivery_rules WHERE mode = ? ORDER BY id DESC",
                (mode_filter,)
            )
        else:
            cur = await db.execute("SELECT id, keyword, mode, template, single_content, is_active FROM delivery_rules ORDER BY id DESC")
        rows = await cur.fetchall()
        res = []
        for r in rows:
            c2 = await db.execute("SELECT COUNT(*) FROM delivery_stock WHERE rule_id = ? AND is_used = 0", (r[0],))
            cnt = (await c2.fetchone())[0]
            res.append({
                "id": r[0], "keyword": r[1], "mode": r[2],
                "template": r[3], "single_content": r[4],
                "is_active": bool(r[5]), "stock_count": cnt
            })
        return res


async def get_delivery_rule(rule_id: int) -> dict | None:
    rules = await get_all_delivery_rules()
    return next((x for x in rules if x["id"] == rule_id), None)


async def get_rule_stock_items(rule_id: int, limit: int = None) -> list[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        if limit:
            cur = await db.execute("SELECT item_data FROM delivery_stock WHERE rule_id = ? AND is_used = 0 LIMIT ?", (rule_id, limit))
        else:
            cur = await db.execute("SELECT item_data FROM delivery_stock WHERE rule_id = ? AND is_used = 0", (rule_id,))
        return [r[0] for r in await cur.fetchall()]


async def find_matching_delivery_rule(lot_title: str) -> dict | None:
    title_low = (lot_title or "").lower()
    rules = await get_all_delivery_rules()

    candidates = []
    for r in rules:
        keywords = [k.strip().lower() for k in (r["keyword"] or "").split(",") if k.strip()]
        for kw in keywords:
            candidates.append((kw, r))

    candidates.sort(key=lambda x: len(x[0]), reverse=True)

    for kw, r in candidates:
        if kw in title_low:
            return r
    return None


async def add_rule_stock(rule_id: int, lines: list[str], replace: bool = False) -> int:
    clean = [x.strip() for x in lines if x.strip()]
    async with aiosqlite.connect(DB_PATH) as db:
        if replace:
            await db.execute("DELETE FROM delivery_stock WHERE rule_id = ? AND is_used = 0", (rule_id,))
        if clean:
            await db.executemany(
                "INSERT INTO delivery_stock (rule_id, item_data) VALUES (?, ?)",
                [(rule_id, item) for item in clean]
            )
        await db.commit()
    return len(clean)


async def pop_rule_stock(rule_id: int, qty: int, order_id: str) -> list[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id, item_data FROM delivery_stock WHERE rule_id = ? AND is_used = 0 LIMIT ?",
            (rule_id, qty)
        )
        rows = await cur.fetchall()
        if len(rows) < qty:
            return []
        ids = [r[0] for r in rows]
        placeholders = ",".join("?" * len(ids))
        await db.execute(
            f"UPDATE delivery_stock SET is_used = 1, order_id = ? WHERE id IN ({placeholders})",
            [order_id, *ids]
        )
        await db.commit()
        return [r[1] for r in rows]


async def get_keyword_list(feature: str) -> list[tuple[int, str]]:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id, keyword FROM keyword_exceptions WHERE feature = ? ORDER BY id DESC", (feature,))
        return await cur.fetchall()


async def is_lot_allowed_by_filter(feature: str, filter_mode: str, title: str, *, connection=None) -> bool:
    def normalize(text: str) -> str:
        if feature == "confirm":
            return " ".join(text.casefold().split())
        return text.lower()

    title_low = normalize(title or "")
    if connection is None:
        items = await get_keyword_list(feature)
    else:
        cur = await connection.execute("SELECT id, keyword FROM keyword_exceptions WHERE feature=?", (feature,))
        items = await cur.fetchall()
    for _, raw_kw in items:
        words = raw_kw or ""
        if feature == "confirm":
            # Telegram may have saved several lines as a single list entry.
            words = words.replace("\n", ",")
        for word in words.split(","):
            keyword = normalize(word.strip())
            if keyword and keyword in title_low:
                return filter_mode != "all"
    return filter_mode == "all"
