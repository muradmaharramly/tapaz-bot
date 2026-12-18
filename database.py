"""Async SQLite persistence for filters and per-filter notification history."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import aiosqlite


async def init_db(path: str) -> None:
    # Re-parse saved queries after matcher improvements. This repairs filters
    # that were stored with older, less capable parser rules.
    from matcher import parse_filter

    async with aiosqlite.connect(path) as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS filters (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            query TEXT NOT NULL,
            parsed_json TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        await db.execute("""CREATE TABLE IF NOT EXISTS sent_ads (
            filter_id INTEGER NOT NULL,
            ad_id TEXT NOT NULL,
            sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (filter_id, ad_id),
            FOREIGN KEY (filter_id) REFERENCES filters(id) ON DELETE CASCADE
        )""")
        await db.execute("""CREATE TABLE IF NOT EXISTS checked_ads (
            filter_id INTEGER NOT NULL,
            ad_id TEXT NOT NULL,
            checked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (filter_id, ad_id),
            FOREIGN KEY (filter_id) REFERENCES filters(id) ON DELETE CASCADE
        )""")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_filters_active ON filters(active)")
        # Keep a precise audit timestamp for the last successfully completed scan.
        async with db.execute("PRAGMA table_info(filters)") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}
        if "last_scan_at" not in columns:
            await db.execute("ALTER TABLE filters ADD COLUMN last_scan_at TEXT")
        async with db.execute("SELECT id, query, parsed_json FROM filters") as cursor:
            saved_filters = await cursor.fetchall()
        for filter_id, query, parsed_json in saved_filters:
            try:
                current = parse_filter(query)
                previous = json.loads(parsed_json)
            except (ValueError, json.JSONDecodeError):
                continue
            if previous != current:
                await db.execute(
                    "UPDATE filters SET parsed_json = ? WHERE id = ?",
                    (json.dumps(current, ensure_ascii=False), filter_id),
                )
        await db.commit()


def _filter_row(row: aiosqlite.Row) -> dict[str, Any]:
    return {"id": row[0], "chat_id": row[1], "query": row[2], "parsed": json.loads(row[3]), "active": bool(row[4]), "created_at": row[5], "last_scan_at": row[6]}


async def add_filter(path: str, chat_id: int, query: str, parsed: dict[str, Any]) -> int:
    created_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute(
            "INSERT INTO filters(chat_id, query, parsed_json, created_at) VALUES (?, ?, ?, ?)",
            (chat_id, query, json.dumps(parsed, ensure_ascii=False), created_at),
        )
        await db.commit()
        return int(cursor.lastrowid)


async def advance_filter_scan(path: str, filter_id: int) -> None:
    """Record a successful scan boundary with sub-second precision in UTC."""
    scanned_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    async with aiosqlite.connect(path) as db:
        await db.execute("UPDATE filters SET last_scan_at = ? WHERE id = ?", (scanned_at, filter_id))
        await db.commit()


async def list_filters(path: str, chat_id: int, active_only: bool = False) -> list[dict[str, Any]]:
    async with aiosqlite.connect(path) as db:
        db.row_factory = aiosqlite.Row
        query = "SELECT id, chat_id, query, parsed_json, active, created_at, last_scan_at FROM filters WHERE chat_id = ?"
        if active_only:
            query += " AND active = 1"
        query += " ORDER BY id"
        async with db.execute(query, (chat_id,)) as cursor:
            return [_filter_row(row) for row in await cursor.fetchall()]


async def get_filter(path: str, filter_id: int, chat_id: int | None = None) -> dict[str, Any] | None:
    async with aiosqlite.connect(path) as db:
        db.row_factory = aiosqlite.Row
        query = "SELECT id, chat_id, query, parsed_json, active, created_at, last_scan_at FROM filters WHERE id = ?"
        params: tuple[Any, ...] = (filter_id,)
        if chat_id is not None:
            query += " AND chat_id = ?"
            params += (chat_id,)
        async with db.execute(query, params) as cursor:
            row = await cursor.fetchone()
            return _filter_row(row) if row else None


async def delete_filter(path: str, filter_id: int, chat_id: int) -> bool:
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        cursor = await db.execute("DELETE FROM filters WHERE id = ? AND chat_id = ?", (filter_id, chat_id))
        await db.commit()
        return cursor.rowcount > 0


async def delete_all_filters(path: str, chat_id: int) -> int:
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        cursor = await db.execute("DELETE FROM filters WHERE chat_id = ?", (chat_id,))
        await db.commit()
        return cursor.rowcount


async def update_filter(path: str, filter_id: int, chat_id: int, query: str, parsed: dict[str, Any]) -> bool:
    created_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute(
            "UPDATE filters SET query = ?, parsed_json = ?, active = 1, created_at = ?, last_scan_at = NULL WHERE id = ? AND chat_id = ?",
            (query, json.dumps(parsed, ensure_ascii=False), created_at, filter_id, chat_id),
        )
        if cursor.rowcount:
            await db.execute("DELETE FROM sent_ads WHERE filter_id = ?", (filter_id,))
            await db.execute("DELETE FROM checked_ads WHERE filter_id = ?", (filter_id,))
        await db.commit()
        return cursor.rowcount > 0


async def is_ad_sent(path: str, filter_id: int, ad_id: str) -> bool:
    async with aiosqlite.connect(path) as db:
        async with db.execute("SELECT 1 FROM sent_ads WHERE filter_id = ? AND ad_id = ?", (filter_id, ad_id)) as cursor:
            return await cursor.fetchone() is not None


async def sent_ad_ids(path: str, filter_id: int) -> set[str]:
    async with aiosqlite.connect(path) as db:
        async with db.execute("SELECT ad_id FROM sent_ads WHERE filter_id = ?", (filter_id,)) as cursor:
            return {str(row[0]) for row in await cursor.fetchall()}


async def checked_ad_ids(path: str, filter_id: int) -> set[str]:
    async with aiosqlite.connect(path) as db:
        async with db.execute("SELECT ad_id FROM checked_ads WHERE filter_id = ?", (filter_id,)) as cursor:
            return {str(row[0]) for row in await cursor.fetchall()}


async def mark_ads_checked(path: str, filter_id: int, ad_ids: list[str]) -> None:
    if not ad_ids:
        return
    async with aiosqlite.connect(path) as db:
        await db.executemany(
            "INSERT OR IGNORE INTO checked_ads(filter_id, ad_id) VALUES (?, ?)",
            [(filter_id, ad_id) for ad_id in ad_ids],
        )
        await db.commit()


async def mark_ad_sent(path: str, filter_id: int, ad_id: str) -> None:
    async with aiosqlite.connect(path) as db:
        await db.execute("INSERT OR IGNORE INTO sent_ads(filter_id, ad_id) VALUES (?, ?)", (filter_id, ad_id))
        await db.commit()


async def set_all_active(path: str, chat_id: int, active: bool) -> None:
    async with aiosqlite.connect(path) as db:
        await db.execute("UPDATE filters SET active = ? WHERE chat_id = ?", (int(active), chat_id))
        await db.commit()
