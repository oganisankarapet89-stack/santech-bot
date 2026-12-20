from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import aiosqlite

from config import DB_PATH, LOW_STOCK_THRESHOLD


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


PRODUCTS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    article TEXT NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    price REAL,
    quantity REAL,
    threshold REAL NOT NULL DEFAULT 10,
    low_notified INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    last_checked TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(owner_id, article)
);
"""


class Database:
    def __init__(self, path: str | Path = DB_PATH) -> None:
        self.path = str(path)

    async def init(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.path) as db:
            await db.executescript(
                """
                PRAGMA journal_mode=WAL;

                CREATE TABLE IF NOT EXISTS users (
                    telegram_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    role TEXT NOT NULL DEFAULT 'user',
                    approved INTEGER NOT NULL DEFAULT 1,
                    blocked INTEGER NOT NULL DEFAULT 0,
                    check_interval INTEGER,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS price_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_id INTEGER NOT NULL,
                    price REAL,
                    quantity REAL,
                    checked_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            await db.commit()

            # Миграция users: персональный интервал проверки
            cur = await db.execute("PRAGMA table_info(users)")
            user_columns = {row[1] for row in await cur.fetchall()}
            if "check_interval" not in user_columns:
                await db.execute("ALTER TABLE users ADD COLUMN check_interval INTEGER")
                await db.commit()

            # Товары строго привязаны к аккаунту: уникальность (owner_id, article).
            # Если таблица старая (article UNIQUE глобально) — переносим данные.
            cur = await db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='products'"
            )
            row = await cur.fetchone()
            if row is not None and not await self._has_account_unique_index(db):
                await db.executescript(
                    """
                    ALTER TABLE products RENAME TO products_old;
                    """
                    + PRODUCTS_TABLE_SQL
                    + """
                    INSERT INTO products
                        (id, article, url, title, owner_id, price, quantity, threshold,
                         low_notified, active, last_checked, created_at)
                    SELECT id, article, url, title, owner_id, price, quantity, threshold,
                           low_notified, active, last_checked, created_at
                    FROM products_old;
                    DROP TABLE products_old;
                    DROP TABLE IF EXISTS subscribers;
                    """
                )
            else:
                await db.execute(PRODUCTS_TABLE_SQL)
            await db.commit()

    @staticmethod
    async def _has_account_unique_index(db: aiosqlite.Connection) -> bool:
        cur = await db.execute("PRAGMA index_list(products)")
        for index in await cur.fetchall():
            if not index[2]:  # unique
                continue
            cur2 = await db.execute(f"PRAGMA index_info('{index[1]}')")
            columns = [r[2] for r in await cur2.fetchall()]
            if columns == ["owner_id", "article"]:
                return True
        return False

    # ---------- users ----------

    async def register_user(
        self,
        telegram_id: int,
        username: str | None,
        first_name: str | None,
        *,
        approved: bool,
        is_owner: bool = False,
    ) -> tuple[bool, dict[str, Any]]:
        """Returns (is_new, user). Регистрация всегда по telegram_id аккаунта."""
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            )
            row = await cur.fetchone()
            if row:
                role = "owner" if is_owner else row["role"]
                approved_flag = 1 if (is_owner or row["approved"]) else 0
                await db.execute(
                    """UPDATE users
                       SET username = ?, first_name = ?, role = ?, approved = ?
                       WHERE telegram_id = ?""",
                    (username, first_name, role, approved_flag, telegram_id),
                )
                await db.commit()
                cur = await db.execute(
                    "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
                )
                row = await cur.fetchone()
                return False, dict(row)

            role = "owner" if is_owner else "user"
            await db.execute(
                """INSERT INTO users
                   (telegram_id, username, first_name, role, approved, blocked,
                    check_interval, created_at)
                   VALUES (?, ?, ?, ?, ?, 0, NULL, ?)""",
                (
                    telegram_id,
                    username,
                    first_name,
                    role,
                    1 if approved or is_owner else 0,
                    now(),
                ),
            )
            await db.commit()
            cur = await db.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            )
            row = await cur.fetchone()
            return True, dict(row)

    async def get_user(self, telegram_id: int) -> dict[str, Any] | None:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def is_allowed(self, telegram_id: int) -> bool:
        user = await self.get_user(telegram_id)
        return bool(user and user["approved"] and not user["blocked"])

    async def is_admin(self, telegram_id: int) -> bool:
        user = await self.get_user(telegram_id)
        return bool(user and user["role"] in ("admin", "owner") and not user["blocked"])

    async def is_owner(self, telegram_id: int) -> bool:
        user = await self.get_user(telegram_id)
        return bool(user and user["role"] == "owner")

    async def has_owner(self) -> bool:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "SELECT COUNT(*) FROM users WHERE role = 'owner' AND blocked = 0"
            )
            return (await cur.fetchone())[0] > 0

    async def set_role(self, telegram_id: int, role: str) -> bool:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "UPDATE users SET role = ? WHERE telegram_id = ?", (role, telegram_id)
            )
            await db.commit()
            return cur.rowcount > 0

    async def set_approved(self, telegram_id: int, value: bool) -> bool:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "UPDATE users SET approved = ? WHERE telegram_id = ?",
                (1 if value else 0, telegram_id),
            )
            await db.commit()
            return cur.rowcount > 0

    async def set_blocked(self, telegram_id: int, value: bool) -> bool:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "UPDATE users SET blocked = ? WHERE telegram_id = ?",
                (1 if value else 0, telegram_id),
            )
            await db.commit()
            return cur.rowcount > 0

    async def list_users(self) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT * FROM users ORDER BY created_at, telegram_id"
            )
            return [dict(row) for row in await cur.fetchall()]

    async def list_recipient_ids(self) -> list[int]:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "SELECT telegram_id FROM users WHERE approved = 1 AND blocked = 0"
            )
            return [row[0] for row in await cur.fetchall()]

    async def list_admin_ids(self) -> list[int]:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                """SELECT telegram_id FROM users
                   WHERE role IN ('admin', 'owner') AND approved = 1 AND blocked = 0"""
            )
            return [row[0] for row in await cur.fetchall()]

    async def set_check_interval(self, telegram_id: int, minutes: int) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                "UPDATE users SET check_interval = ? WHERE telegram_id = ?",
                (minutes, telegram_id),
            )
            await db.commit()

    async def set_all_check_intervals(self, minutes: int) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("UPDATE users SET check_interval = ?", (minutes,))
            await db.commit()

    # ---------- products (строго в рамках аккаунта-владельца) ----------

    async def add_product(
        self,
        *,
        article: str,
        url: str,
        title: str,
        owner_id: int,
        price: float | None,
        quantity: float | None,
        threshold: float = LOW_STOCK_THRESHOLD,
    ) -> tuple[int, bool, bool]:
        """Returns (product_id, is_new, reactivated)."""
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT * FROM products WHERE owner_id = ? AND article = ?",
                (owner_id, article),
            )
            row = await cur.fetchone()
            if row:
                product_id = row["id"]
                is_new = False
                reactivated = not bool(row["active"])
                await db.execute(
                    """UPDATE products
                       SET active = 1, url = ?, title = ?, price = COALESCE(?, price),
                           quantity = COALESCE(?, quantity), last_checked = ?
                       WHERE id = ?""",
                    (url, title, price, quantity, now(), product_id),
                )
            else:
                cur = await db.execute(
                    """INSERT INTO products
                       (article, url, title, owner_id, price, quantity, threshold,
                        low_notified, active, last_checked, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 0, 1, ?, ?)""",
                    (
                        article,
                        url,
                        title,
                        owner_id,
                        price,
                        quantity,
                        threshold,
                        now(),
                        now(),
                    ),
                )
                product_id = int(cur.lastrowid)
                is_new = True
                reactivated = False
            await db.commit()
            return product_id, is_new, reactivated

    async def get_product_by_id(self, product_id: int) -> dict[str, Any] | None:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT * FROM products WHERE id = ?", (product_id,)
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_user_product(
        self, owner_id: int, key: str
    ) -> dict[str, Any] | None:
        """Найти активный товар конкретного аккаунта по id или артикулу."""
        key = (key or "").strip()
        if not key:
            return None
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            if key.isdigit():
                cur = await db.execute(
                    """SELECT * FROM products
                       WHERE owner_id = ? AND id = ? AND active = 1""",
                    (owner_id, int(key)),
                )
            else:
                cur = await db.execute(
                    """SELECT * FROM products
                       WHERE owner_id = ? AND article = ? AND active = 1""",
                    (owner_id, key),
                )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def deactivate_product(self, product_id: int) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                "UPDATE products SET active = 0 WHERE id = ?", (product_id,)
            )
            await db.commit()

    async def list_products_for_user(self, telegram_id: int) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """SELECT * FROM products
                   WHERE owner_id = ? AND active = 1
                   ORDER BY id""",
                (telegram_id,),
            )
            return [dict(row) for row in await cur.fetchall()]

    async def list_products_for_check(
        self, default_interval: int
    ) -> list[dict[str, Any]]:
        """Все активные товары активных аккаунтов с их интервалом проверки."""
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """SELECT p.*, COALESCE(u.check_interval, ?) AS effective_interval
                   FROM products p
                   JOIN users u ON u.telegram_id = p.owner_id
                   WHERE p.active = 1 AND u.approved = 1 AND u.blocked = 0
                   ORDER BY p.id""",
                (default_interval,),
            )
            return [dict(row) for row in await cur.fetchall()]

    async def update_snapshot(
        self,
        product_id: int,
        *,
        price: float | None,
        quantity: float | None,
        low_notified: int,
    ) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                """UPDATE products
                   SET price = COALESCE(?, price), quantity = COALESCE(?, quantity),
                       low_notified = ?, last_checked = ?
                   WHERE id = ?""",
                (price, quantity, low_notified, now(), product_id),
            )
            await db.execute(
                """INSERT INTO price_history (product_id, price, quantity, checked_at)
                   VALUES (?, ?, ?, ?)""",
                (product_id, price, quantity, now()),
            )
            await db.commit()

    async def set_threshold(self, product_id: int, threshold: float) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                """UPDATE products SET threshold = ?, low_notified = 0
                   WHERE id = ?""",
                (threshold, product_id),
            )
            await db.commit()

    # ---------- settings ----------

    async def get_setting(self, key: str, default: str | None = None) -> str | None:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute("SELECT value FROM settings WHERE key = ?", (key,))
            row = await cur.fetchone()
            return row[0] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                """INSERT INTO settings (key, value) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                (key, value),
            )
            await db.commit()
