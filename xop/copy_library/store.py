from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from xop.copy_library.seeds import DEFAULT_CATEGORIES, DEFAULT_ITEMS

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;

CREATE TABLE IF NOT EXISTS copy_categories (
    slug TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL CHECK (mode IN ('ai_live', 'library', 'hybrid')),
    enabled INTEGER NOT NULL DEFAULT 1,
    weight INTEGER NOT NULL DEFAULT 10,
    min_per_day INTEGER NOT NULL DEFAULT 0,
    max_per_day INTEGER NOT NULL DEFAULT 0,
    hashtags TEXT NOT NULL DEFAULT '',
    prompt_hint TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 100,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS copy_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category_slug TEXT NOT NULL,
    text TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    use_count INTEGER NOT NULL DEFAULT 0,
    last_used_at REAL,
    created_at REAL NOT NULL,
    FOREIGN KEY (category_slug) REFERENCES copy_categories(slug) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_copy_items_cat
    ON copy_items(category_slug, enabled, use_count);

CREATE TABLE IF NOT EXISTS copy_library_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""

LEGACY_KV_PREFIXES = (
    "autopost_selection_mode:",
    "last_post_category:",
    "autopost_rr_index:",
)


class CopyLibraryStore:
    """Standalone SQLite persistence for copy categories, items, and strategy metadata."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        legacy_db_path: str | Path | None = None,
        seed_defaults: bool = True,
    ) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self.migrated_from_legacy = False
        self.migration_summary: dict[str, int] = {}

        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.executescript(SCHEMA_SQL)
            self._conn.commit()

        if legacy_db_path is not None and not self.list_categories():
            self._migrate_from_legacy_readonly(Path(legacy_db_path))

        if seed_defaults and not self.list_categories():
            self.seed_defaults()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _now(self) -> float:
        return time.time()

    def _migrate_from_legacy_readonly(self, legacy_path: Path) -> None:
        """Copies copy_categories/copy_items and library kv keys from operator.db without mutating it."""
        if not legacy_path.exists() or legacy_path.resolve() == self.path.resolve():
            return
        try:
            src_uri = f"file:{legacy_path.resolve()}?mode=ro"
            src = sqlite3.connect(src_uri, uri=True, timeout=10.0)
            src.row_factory = sqlite3.Row
        except sqlite3.Error:
            return

        try:
            tables = {
                r["name"]
                for r in src.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "copy_categories" not in tables:
                return

            cats = src.execute("SELECT * FROM copy_categories").fetchall()
            if not cats:
                return

            cat_cols = {r["name"] for r in src.execute("PRAGMA table_info(copy_categories)").fetchall()}
            items = src.execute("SELECT * FROM copy_items").fetchall() if "copy_items" in tables else []
            meta_rows: list[sqlite3.Row] = []
            if "kv" in tables:
                like_clauses = " OR ".join("key LIKE ?" for _ in LEGACY_KV_PREFIXES)
                params = [f"{p}%" for p in LEGACY_KV_PREFIXES]
                meta_rows = src.execute(
                    f"SELECT key, value, updated_at FROM kv WHERE {like_clauses}", params
                ).fetchall()

            with self._lock:
                for c in cats:
                    hashtags = c["hashtags"] if "hashtags" in cat_cols else ""
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO copy_categories(
                            slug, name, description, mode, enabled, weight,
                            min_per_day, max_per_day, hashtags, prompt_hint, sort_order, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            c["slug"],
                            c["name"],
                            c["description"],
                            c["mode"],
                            c["enabled"],
                            c["weight"],
                            c["min_per_day"],
                            c["max_per_day"],
                            hashtags,
                            c["prompt_hint"],
                            c["sort_order"],
                            c["updated_at"],
                        ),
                    )
                for i in items:
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO copy_items(
                            id, category_slug, text, enabled, use_count, last_used_at, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            i["id"],
                            i["category_slug"],
                            i["text"],
                            i["enabled"],
                            i["use_count"],
                            i["last_used_at"],
                            i["created_at"],
                        ),
                    )
                for m in meta_rows:
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO copy_library_meta(key, value, updated_at)
                        VALUES (?, ?, ?)
                        """,
                        (m["key"], m["value"], m["updated_at"]),
                    )
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO copy_library_meta(key, value, updated_at)
                    VALUES ('migrated_from_legacy', ?, ?)
                    """,
                    (str(legacy_path.resolve()), self._now()),
                )
                self._conn.commit()

            self.migrated_from_legacy = True
            self.migration_summary = {
                "categories": len(cats),
                "items": len(items),
                "meta_keys": len(meta_rows),
            }
        except sqlite3.Error:
            return
        finally:
            try:
                src.close()
            except sqlite3.Error:
                pass

    def seed_defaults(self) -> None:
        if self.list_categories():
            return
        for cat in DEFAULT_CATEGORIES:
            self.upsert_category(**cat)
        for slug, texts in DEFAULT_ITEMS.items():
            for txt in texts:
                self.add_copy_item(slug, txt, enabled=True)

    # ---------- metadata ----------

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM copy_library_meta WHERE key = ?", (key,)
            ).fetchone()
            return row["value"] if row else default

    def get_meta_int(self, key: str, default: int = 0) -> int:
        val = self.get_meta(key)
        if val is None:
            return default
        try:
            return int(float(val))
        except ValueError:
            return default

    def set_meta(self, key: str, value: Any) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO copy_library_meta(key, value, updated_at) VALUES(?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, str(value), self._now()),
            )
            self._conn.commit()

    # ---------- categories ----------

    def list_categories(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT c.*,
                    (SELECT COUNT(*) FROM copy_items i WHERE i.category_slug = c.slug) AS item_count,
                    (SELECT COUNT(*) FROM copy_items i WHERE i.category_slug = c.slug AND i.enabled = 1) AS active_item_count
                FROM copy_categories c
                ORDER BY c.sort_order ASC, c.slug ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def get_category(self, slug: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM copy_categories WHERE slug = ?", (slug,)
            ).fetchone()
            return dict(row) if row else None

    def upsert_category(
        self,
        *,
        slug: str,
        name: str,
        description: str = "",
        mode: str = "library",
        enabled: bool = True,
        weight: int = 10,
        min_per_day: int = 0,
        max_per_day: int = 0,
        hashtags: str = "",
        prompt_hint: str = "",
        sort_order: int = 100,
    ) -> None:
        now = self._now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO copy_categories(
                    slug, name, description, mode, enabled, weight,
                    min_per_day, max_per_day, hashtags, prompt_hint, sort_order, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(slug) DO UPDATE SET
                    name=excluded.name,
                    description=excluded.description,
                    mode=excluded.mode,
                    enabled=excluded.enabled,
                    weight=excluded.weight,
                    min_per_day=excluded.min_per_day,
                    max_per_day=excluded.max_per_day,
                    hashtags=excluded.hashtags,
                    prompt_hint=excluded.prompt_hint,
                    sort_order=excluded.sort_order,
                    updated_at=excluded.updated_at
                """,
                (
                    slug.strip(),
                    name.strip(),
                    description.strip(),
                    mode,
                    1 if enabled else 0,
                    max(0, int(weight)),
                    max(0, int(min_per_day)),
                    max(0, int(max_per_day)),
                    hashtags.strip(),
                    prompt_hint.strip(),
                    int(sort_order),
                    now,
                ),
            )
            self._conn.commit()

    def update_category(self, slug: str, fields: dict[str, Any]) -> bool:
        allowed = {
            "name",
            "description",
            "mode",
            "enabled",
            "weight",
            "min_per_day",
            "max_per_day",
            "hashtags",
            "prompt_hint",
            "sort_order",
        }
        sets: list[str] = ["updated_at = ?"]
        vals: list[Any] = [self._now()]
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k == "enabled":
                v = 1 if v else 0
            elif k in ("weight", "min_per_day", "max_per_day", "sort_order"):
                v = max(0, int(v)) if k != "sort_order" else int(v)
            sets.append(f"{k} = ?")
            vals.append(v)
        vals.append(slug)
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE copy_categories SET {', '.join(sets)} WHERE slug = ?", vals
            )
            self._conn.commit()
            return cur.rowcount > 0

    # ---------- items ----------

    def list_copy_items(self, category_slug: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if category_slug:
                rows = self._conn.execute(
                    "SELECT * FROM copy_items WHERE category_slug = ? ORDER BY id DESC",
                    (category_slug,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM copy_items ORDER BY category_slug ASC, id DESC"
                ).fetchall()
            return [dict(r) for r in rows]

    def add_copy_item(self, category_slug: str, text: str, enabled: bool = True) -> int:
        now = self._now()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO copy_items(category_slug, text, enabled, use_count, created_at)
                VALUES (?, ?, ?, 0, ?)
                """,
                (category_slug, text.strip(), 1 if enabled else 0, now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def update_copy_item(
        self, item_id: int, *, text: str | None = None, enabled: bool | None = None
    ) -> bool:
        sets: list[str] = []
        vals: list[Any] = []
        if text is not None:
            sets.append("text = ?")
            vals.append(text.strip())
        if enabled is not None:
            sets.append("enabled = ?")
            vals.append(1 if enabled else 0)
        if not sets:
            return False
        vals.append(item_id)
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE copy_items SET {', '.join(sets)} WHERE id = ?", vals
            )
            self._conn.commit()
            return cur.rowcount > 0

    def delete_copy_item(self, item_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM copy_items WHERE id = ?", (item_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def mark_copy_item_used(self, item_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE copy_items SET use_count = use_count + 1, last_used_at = ? WHERE id = ?",
                (self._now(), item_id),
            )
            self._conn.commit()
