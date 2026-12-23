from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;

CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL CHECK (kind IN ('post', 'reply')),
    text TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('draft', 'approved', 'scheduled', 'posting', 'posted', 'unknown', 'failed', 'skipped', 'dry_run')
    ),
    scheduled_at REAL,
    posted_at REAL,
    target_url TEXT,
    target_user TEXT,
    source_id TEXT,
    window_key TEXT,
    tweet_id TEXT,
    meta TEXT NOT NULL DEFAULT '{}',
    note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_posts_window_key
    ON posts(account, window_key) WHERE window_key IS NOT NULL AND window_key != '';

CREATE UNIQUE INDEX IF NOT EXISTS idx_posts_source_id
    ON posts(account, source_id) WHERE source_id IS NOT NULL AND source_id != '';

CREATE INDEX IF NOT EXISTS idx_posts_status_sched
    ON posts(account, status, scheduled_at);

CREATE TABLE IF NOT EXISTS follows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL DEFAULT '',
    username TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('pending', 'followed', 'skipped', 'failed', 'dry_run')
    ),
    reason TEXT NOT NULL DEFAULT '',
    due_at REAL,
    detected_at REAL NOT NULL,
    followed_at REAL,
    attempts INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_follows_account_user
    ON follows(account, lower(username));

CREATE INDEX IF NOT EXISTS idx_follows_status_due
    ON follows(account, status, due_at);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL DEFAULT '',
    level TEXT NOT NULL DEFAULT 'info',
    category TEXT NOT NULL DEFAULT 'system',
    message TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_account_time
    ON events(account, id DESC);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS account_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL DEFAULT '',
    followers_count INTEGER,
    following_count INTEGER,
    posts_count INTEGER,
    source TEXT NOT NULL DEFAULT 'profile',
    captured_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_snapshots_account_time
    ON account_snapshots(account, captured_at DESC);

CREATE TABLE IF NOT EXISTS post_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL DEFAULT '',
    post_id INTEGER,
    tweet_id TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'autopost',
    category_slug TEXT NOT NULL DEFAULT '',
    views INTEGER NOT NULL DEFAULT 0,
    likes INTEGER NOT NULL DEFAULT 0,
    replies INTEGER NOT NULL DEFAULT 0,
    reposts INTEGER NOT NULL DEFAULT 0,
    bookmarks INTEGER NOT NULL DEFAULT 0,
    captured_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_metrics_account_post_time
    ON post_metrics(account, post_id, captured_at DESC);

CREATE INDEX IF NOT EXISTS idx_metrics_account_time
    ON post_metrics(account, captured_at DESC);
"""


def day_bounds_ts(tz_name: str, now_ts: float | None = None) -> tuple[float, float, str]:
    tz = ZoneInfo(tz_name)
    dt = datetime.fromtimestamp(now_ts if now_ts is not None else time.time(), tz=tz)
    start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    end_ts = start.timestamp() + 86400
    return start.timestamp(), end_ts, start.strftime("%Y-%m-%d")


class Database:
    def __init__(self, db_path: str | Path, tz_name: str = "Asia/Shanghai") -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.tz_name = tz_name
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.executescript(SCHEMA_SQL)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _now(self) -> float:
        return time.time()

    # ---------- kv ----------

    def kv_get(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def kv_get_float(self, key: str, default: float = 0.0) -> float:
        val = self.kv_get(key)
        if val is None:
            return default
        try:
            return float(val)
        except ValueError:
            return default

    def kv_get_int(self, key: str, default: int = 0) -> int:
        val = self.kv_get(key)
        if val is None:
            return default
        try:
            return int(float(val))
        except ValueError:
            return default

    def kv_set(self, key: str, value: Any) -> None:
        now = self._now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO kv(key, value, updated_at) VALUES(?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, str(value), now),
            )
            self._conn.commit()

    def is_paused(self) -> bool:
        return (self.kv_get("paused", "0") or "0") in ("1", "true", "True")

    def set_paused(self, paused: bool) -> None:
        self.kv_set("paused", "1" if paused else "0")

    # ---------- events ----------

    def log_event(
        self,
        account: str,
        message: str,
        *,
        level: str = "info",
        category: str = "system",
        detail: str = "",
    ) -> None:
        now = self._now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO events(account, level, category, message, detail, created_at)
                VALUES(?, ?, ?, ?, ?, ?)
                """,
                (account, level, category, message[:500], detail[:2000], now),
            )
            self._conn.commit()

    def list_events(self, account: str, limit: int = 60) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM events WHERE account = ? OR account = ''
                ORDER BY id DESC LIMIT ?
                """,
                (account, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- posts ----------

    def insert_post(
        self,
        *,
        account: str,
        kind: str,
        text: str,
        status: str = "scheduled",
        scheduled_at: float | None = None,
        target_url: str | None = None,
        target_user: str | None = None,
        source_id: str | None = None,
        window_key: str | None = None,
        meta: dict[str, Any] | None = None,
        note: str = "",
    ) -> int | None:
        now = self._now()
        try:
            with self._lock:
                cur = self._conn.execute(
                    """
                    INSERT INTO posts(
                        account, kind, text, status, scheduled_at,
                        target_url, target_user, source_id, window_key,
                        meta, note, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        account,
                        kind,
                        text,
                        status,
                        scheduled_at,
                        target_url,
                        target_user,
                        source_id,
                        window_key,
                        json.dumps(meta or {}, ensure_ascii=False),
                        note,
                        now,
                        now,
                    ),
                )
                self._conn.commit()
                return int(cur.lastrowid)
        except sqlite3.IntegrityError:
            return None

    def get_post(self, post_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            return dict(row) if row else None

    def update_post(
        self,
        post_id: int,
        *,
        status: str | None = None,
        text: str | None = None,
        scheduled_at: float | None = None,
        posted_at: float | None = None,
        tweet_id: str | None = None,
        meta: dict[str, Any] | None = None,
        note: str | None = None,
    ) -> None:
        fields: list[str] = ["updated_at = ?"]
        vals: list[Any] = [self._now()]
        if status is not None:
            fields.append("status = ?")
            vals.append(status)
        if text is not None:
            fields.append("text = ?")
            vals.append(text)
        if scheduled_at is not None:
            fields.append("scheduled_at = ?")
            vals.append(scheduled_at)
        if posted_at is not None:
            fields.append("posted_at = ?")
            vals.append(posted_at)
        if tweet_id is not None:
            fields.append("tweet_id = ?")
            vals.append(tweet_id)
        if meta is not None:
            fields.append("meta = ?")
            vals.append(json.dumps(meta, ensure_ascii=False))
        if note is not None:
            fields.append("note = ?")
            vals.append(note[:1000])
        vals.append(post_id)
        with self._lock:
            self._conn.execute(f"UPDATE posts SET {', '.join(fields)} WHERE id = ?", vals)
            self._conn.commit()

    def has_window(self, account: str, window_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM posts WHERE account = ? AND window_key = ? LIMIT 1",
                (account, window_key),
            ).fetchone()
            return row is not None

    def has_source(self, account: str, source_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM posts WHERE account = ? AND source_id = ? LIMIT 1",
                (account, source_id),
            ).fetchone()
            return row is not None

    def due_posts(self, account: str, now_ts: float, limit: int = 5) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM posts
                WHERE account = ? AND status IN ('scheduled', 'approved')
                  AND (scheduled_at IS NULL OR scheduled_at <= ?)
                ORDER BY COALESCE(scheduled_at, created_at) ASC, id ASC
                LIMIT ?
                """,
                (account, now_ts, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def recent_texts(self, account: str, kind: str, *, hours: float | None = None, limit: int = 8) -> list[str]:
        query = "SELECT text FROM posts WHERE account = ? AND kind = ? AND status IN ('posted', 'scheduled', 'approved', 'posting', 'unknown', 'dry_run')"
        params: list[Any] = [account, kind]
        if hours is not None:
            query += " AND created_at >= ?"
            params.append(self._now() - hours * 3600)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
            return [r["text"] for r in rows]

    def recent_posted_urls(self, account: str, limit: int = 3) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, text, tweet_id, note, posted_at FROM posts
                WHERE account = ? AND kind = 'post' AND status = 'posted'
                  AND tweet_id IS NOT NULL AND tweet_id != ''
                ORDER BY posted_at DESC LIMIT ?
                """,
                (account, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def count_posts_today(
        self,
        account: str,
        kind: str,
        statuses: tuple[str, ...],
        *,
        target_user: str | None = None,
        now_ts: float | None = None,
    ) -> int:
        start_ts, end_ts, _ = day_bounds_ts(self.tz_name, now_ts)
        placeholders = ",".join("?" for _ in statuses)
        ts_col = "COALESCE(posted_at, scheduled_at, created_at)"
        sql = f"""
            SELECT COUNT(*) AS cnt FROM posts
            WHERE account = ? AND kind = ? AND status IN ({placeholders})
              AND {ts_col} >= ? AND {ts_col} < ?
        """
        params: list[Any] = [account, kind, *statuses, start_ts, end_ts]
        if target_user is not None:
            sql += " AND lower(COALESCE(target_user, '')) = ?"
            params.append(target_user.lstrip("@").lower())
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
            return int(row["cnt"]) if row else 0

    def skip_pending_posts_today(self, account: str, reason: str, now_ts: float | None = None) -> int:
        start_ts, end_ts, _ = day_bounds_ts(self.tz_name, now_ts)
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE posts SET status='skipped', note=?, updated_at=?
                WHERE account = ? AND status IN ('scheduled', 'approved')
                  AND COALESCE(scheduled_at, created_at) >= ?
                  AND COALESCE(scheduled_at, created_at) < ?
                """,
                (reason, self._now(), account, start_ts, end_ts),
            )
            self._conn.commit()
            return cur.rowcount

    def list_failed_replies_for_retry(
        self, account: str, lookback_hours: float, now_ts: float | None = None
    ) -> list[dict[str, Any]]:
        cutoff = (now_ts if now_ts is not None else self._now()) - lookback_hours * 3600
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM posts
                WHERE account = ? AND kind = 'reply' AND status = 'failed'
                  AND updated_at >= ?
                ORDER BY updated_at ASC
                """,
                (account, cutoff),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_posts(self, account: str, limit: int = 40) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM posts WHERE account = ? ORDER BY id DESC LIMIT ?",
                (account, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def count_posts_by_category_today(
        self,
        account: str,
        statuses: tuple[str, ...] = ("scheduled", "approved", "posting", "posted", "unknown", "dry_run"),
        now_ts: float | None = None,
    ) -> dict[str, int]:
        start_ts, end_ts, _ = day_bounds_ts(self.tz_name, now_ts)
        placeholders = ",".join("?" for _ in statuses)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT meta FROM posts
                WHERE account = ? AND kind = 'post' AND status IN ({placeholders})
                  AND COALESCE(posted_at, scheduled_at, created_at) >= ?
                  AND COALESCE(posted_at, scheduled_at, created_at) < ?
                """,
                (account, *statuses, start_ts, end_ts),
            ).fetchall()
        counts: dict[str, int] = {}
        for r in rows:
            try:
                m = json.loads(r["meta"] or "{}")
            except Exception:
                m = {}
            slug = str(m.get("category_slug") or "market_brief")
            counts[slug] = counts.get(slug, 0) + 1
        return counts

    # ---------- follows ----------

    def get_follow(self, account: str, username: str) -> dict[str, Any] | None:
        u = username.strip().lstrip("@").lower()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM follows WHERE account = ? AND lower(username) = ?",
                (account, u),
            ).fetchone()
            return dict(row) if row else None

    def enqueue_follow(
        self, *, account: str, username: str, reason: str, due_at: float
    ) -> int | None:
        u = username.strip().lstrip("@")
        now = self._now()
        try:
            with self._lock:
                cur = self._conn.execute(
                    """
                    INSERT INTO follows(account, username, status, reason, due_at, detected_at, attempts, updated_at)
                    VALUES (?, ?, 'pending', ?, ?, ?, 0, ?)
                    """,
                    (account, u, reason, due_at, now, now),
                )
                self._conn.commit()
                return int(cur.lastrowid)
        except sqlite3.IntegrityError:
            return None

    def due_follows(self, account: str, now_ts: float, limit: int = 2) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM follows
                WHERE account = ? AND status = 'pending'
                  AND COALESCE(due_at, detected_at) <= ?
                ORDER BY COALESCE(due_at, detected_at) ASC, id ASC
                LIMIT ?
                """,
                (account, now_ts, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def update_follow(
        self,
        follow_id: int,
        *,
        status: str | None = None,
        reason: str | None = None,
        due_at: float | None = None,
        followed_at: float | None = None,
        attempts: int | None = None,
    ) -> None:
        fields = ["updated_at = ?"]
        vals: list[Any] = [self._now()]
        if status is not None:
            fields.append("status = ?")
            vals.append(status)
        if reason is not None:
            fields.append("reason = ?")
            vals.append(reason[:500])
        if due_at is not None:
            fields.append("due_at = ?")
            vals.append(due_at)
        if followed_at is not None:
            fields.append("followed_at = ?")
            vals.append(followed_at)
        if attempts is not None:
            fields.append("attempts = ?")
            vals.append(attempts)
        vals.append(follow_id)
        with self._lock:
            self._conn.execute(f"UPDATE follows SET {', '.join(fields)} WHERE id = ?", vals)
            self._conn.commit()

    def count_follows_today(
        self, account: str, statuses: tuple[str, ...], now_ts: float | None = None
    ) -> int:
        start_ts, end_ts, _ = day_bounds_ts(self.tz_name, now_ts)
        placeholders = ",".join("?" for _ in statuses)
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT COUNT(*) AS cnt FROM follows
                WHERE account = ? AND status IN ({placeholders})
                  AND updated_at >= ? AND updated_at < ?
                """,
                (account, *statuses, start_ts, end_ts),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def list_follows(self, account: str, limit: int = 40) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM follows WHERE account = ? ORDER BY id DESC LIMIT ?",
                (account, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def clear_dry_run(self, account: str) -> dict[str, int]:
        with self._lock:
            p = self._conn.execute(
                "DELETE FROM posts WHERE account = ? AND status = 'dry_run'", (account,)
            ).rowcount
            f = self._conn.execute(
                "DELETE FROM follows WHERE account = ? AND status = 'dry_run'", (account,)
            ).rowcount
            self._conn.commit()
            return {"posts_deleted": p, "follows_deleted": f}

    def stats(self, account: str, now_ts: float | None = None) -> dict[str, Any]:
        with self._lock:
            pending_replies = self._conn.execute(
                "SELECT COUNT(*) AS c FROM posts WHERE account=? AND kind='reply' AND status IN ('scheduled','approved')",
                (account,),
            ).fetchone()["c"]
            pending_posts = self._conn.execute(
                "SELECT COUNT(*) AS c FROM posts WHERE account=? AND kind='post' AND status IN ('scheduled','approved')",
                (account,),
            ).fetchone()["c"]
            failed_posts = self._conn.execute(
                "SELECT COUNT(*) AS c FROM posts WHERE account=? AND status='failed'",
                (account,),
            ).fetchone()["c"]
            unknown_posts = self._conn.execute(
                "SELECT COUNT(*) AS c FROM posts WHERE account=? AND status='unknown'",
                (account,),
            ).fetchone()["c"]
            pending_follows = self._conn.execute(
                "SELECT COUNT(*) AS c FROM follows WHERE account=? AND status='pending'",
                (account,),
            ).fetchone()["c"]
        latest_snap = self.latest_account_snapshot(account)
        return {
            "posts_today_posted": self.count_posts_today(account, "post", ("posted",), now_ts=now_ts),
            "posts_today_dry_run": self.count_posts_today(account, "post", ("dry_run",), now_ts=now_ts),
            "posts_today_planned": self.count_posts_today(
                account, "post", ("scheduled", "approved", "posting", "posted", "unknown", "dry_run"), now_ts=now_ts
            ),
            "replies_today_posted": self.count_posts_today(account, "reply", ("posted",), now_ts=now_ts),
            "replies_today_dry_run": self.count_posts_today(account, "reply", ("dry_run",), now_ts=now_ts),
            "follows_today_followed": self.count_follows_today(account, ("followed",), now_ts=now_ts),
            "follows_today_dry_run": self.count_follows_today(account, ("dry_run",), now_ts=now_ts),
            "outbound_today_posted": self.count_posts_by_channel_today(
                account, "outbound_discovery", ("posted",), now_ts=now_ts
            ),
            "outbound_today_dry_run": self.count_posts_by_channel_today(
                account, "outbound_discovery", ("dry_run",), now_ts=now_ts
            ),
            "outbound_drafts": len(self.list_discovery_drafts(account, limit=50)),
            "followers_count": latest_snap["followers_count"] if latest_snap else None,
            "followers_captured_at": latest_snap["captured_at"] if latest_snap else None,
            "followers_delta_24h": self.follower_delta(account, 24.0, now_ts=now_ts),
            "pending_posts": int(pending_posts),
            "pending_replies": int(pending_replies),
            "pending_follows": int(pending_follows),
            "failed_posts": int(failed_posts),
            "unknown_posts": int(unknown_posts),
            "paused": self.is_paused(),
            "follow_pause_until": self.kv_get_float(f"follow_pause_until:{account}", 0.0),
            "discovery_pause_until": self.kv_get_float(f"discovery_pause_until:{account}", 0.0),
            "last_notif_scan": self.kv_get_float(f"last_notif_scan:{account}", 0.0),
            "empty_notif_scans": self.kv_get_int(f"empty_notif_scans:{account}", 0),
        }

    # ---------- discovery & channel helpers ----------

    def _post_channel(self, row: dict[str, Any]) -> str:
        try:
            meta = json.loads(row.get("meta") or "{}")
        except Exception:
            meta = {}
        ch = str(meta.get("channel") or "").strip()
        if ch:
            return ch
        return "autopost" if row.get("kind") == "post" else "inbound_reply"

    def count_posts_by_channel_today(
        self,
        account: str,
        channel: str,
        statuses: tuple[str, ...],
        now_ts: float | None = None,
    ) -> int:
        start_ts, end_ts, _ = day_bounds_ts(self.tz_name, now_ts)
        placeholders = ",".join("?" for _ in statuses)
        ts_col = "COALESCE(posted_at, scheduled_at, created_at)"
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT kind, meta FROM posts
                WHERE account = ? AND status IN ({placeholders})
                  AND {ts_col} >= ? AND {ts_col} < ?
                """,
                (account, *statuses, start_ts, end_ts),
            ).fetchall()
        cnt = 0
        for r in rows:
            if self._post_channel(dict(r)) == channel:
                cnt += 1
        return cnt

    def count_replies_today_inbound(
        self,
        account: str,
        statuses: tuple[str, ...],
        *,
        target_user: str | None = None,
        now_ts: float | None = None,
    ) -> int:
        start_ts, end_ts, _ = day_bounds_ts(self.tz_name, now_ts)
        placeholders = ",".join("?" for _ in statuses)
        ts_col = "COALESCE(posted_at, scheduled_at, created_at)"
        sql = f"""
            SELECT kind, meta FROM posts
            WHERE account = ? AND kind = 'reply' AND status IN ({placeholders})
              AND {ts_col} >= ? AND {ts_col} < ?
        """
        params: list[Any] = [account, *statuses, start_ts, end_ts]
        if target_user is not None:
            sql += " AND lower(COALESCE(target_user, '')) = ?"
            params.append(target_user.lstrip("@").lower())
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return sum(1 for r in rows if self._post_channel(dict(r)) != "outbound_discovery")

    def last_outbound_time_for_author(self, account: str, author: str) -> float:
        want = author.strip().lstrip("@").lower()
        if not want:
            return 0.0
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT kind, meta, COALESCE(posted_at, scheduled_at, created_at) AS ts
                FROM posts
                WHERE account = ? AND kind = 'reply'
                  AND lower(COALESCE(target_user, '')) = ?
                  AND status IN ('draft', 'scheduled', 'approved', 'posting', 'posted', 'unknown', 'dry_run')
                ORDER BY ts DESC LIMIT 20
                """,
                (account, want),
            ).fetchall()
        for r in rows:
            if self._post_channel(dict(r)) == "outbound_discovery":
                return float(r["ts"] or 0.0)
        return 0.0

    def list_discovery_drafts(self, account: str, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM posts
                WHERE account = ? AND kind = 'reply' AND status = 'draft'
                ORDER BY id DESC LIMIT ?
                """,
                (account, limit),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            if self._post_channel(d) == "outbound_discovery":
                try:
                    d["meta_obj"] = json.loads(d.get("meta") or "{}")
                except Exception:
                    d["meta_obj"] = {}
                out.append(d)
        return out

    def approve_draft_post(self, account: str, post_id: int, scheduled_at: float | None = None) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, status FROM posts WHERE id = ? AND account = ?", (post_id, account)
            ).fetchone()
            if not row or row["status"] != "draft":
                return False
            self._conn.execute(
                "UPDATE posts SET status='approved', scheduled_at=?, note='approved from dashboard', updated_at=? WHERE id=?",
                (scheduled_at if scheduled_at is not None else self._now(), self._now(), post_id),
            )
            self._conn.commit()
            return True

    def dismiss_draft_post(self, account: str, post_id: int, reason: str = "dismissed from dashboard") -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, status FROM posts WHERE id = ? AND account = ?", (post_id, account)
            ).fetchone()
            if not row or row["status"] != "draft":
                return False
            self._conn.execute(
                "UPDATE posts SET status='skipped', note=?, updated_at=? WHERE id=?",
                (reason[:500], self._now(), post_id),
            )
            self._conn.commit()
            return True

    # ---------- analytics & snapshots ----------

    def record_account_snapshot(
        self,
        *,
        account: str,
        followers_count: int | None,
        following_count: int | None = None,
        posts_count: int | None = None,
        source: str = "profile",
        captured_at: float | None = None,
    ) -> int:
        ts = captured_at if captured_at is not None else self._now()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO account_snapshots(account, followers_count, following_count, posts_count, source, captured_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (account, followers_count, following_count, posts_count, source, ts),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def latest_account_snapshot(self, account: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM account_snapshots
                WHERE account = ? AND followers_count IS NOT NULL
                ORDER BY captured_at DESC, id DESC LIMIT 1
                """,
                (account,),
            ).fetchone()
            return dict(row) if row else None

    def list_account_snapshots(self, account: str, limit: int = 60) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM account_snapshots
                WHERE account = ? AND followers_count IS NOT NULL
                ORDER BY captured_at DESC, id DESC LIMIT ?
                """,
                (account, limit),
            ).fetchall()
        res = [dict(r) for r in rows]
        res.reverse()
        return res

    def follower_delta(
        self, account: str, hours: float, now_ts: float | None = None
    ) -> int | None:
        latest = self.latest_account_snapshot(account)
        if not latest or latest.get("followers_count") is None:
            return None
        cutoff = (now_ts if now_ts is not None else self._now()) - hours * 3600
        with self._lock:
            prev = self._conn.execute(
                """
                SELECT followers_count FROM account_snapshots
                WHERE account = ? AND followers_count IS NOT NULL AND captured_at <= ?
                ORDER BY captured_at DESC, id DESC LIMIT 1
                """,
                (account, cutoff),
            ).fetchone()
            if prev is None:
                prev = self._conn.execute(
                    """
                    SELECT followers_count FROM account_snapshots
                    WHERE account = ? AND followers_count IS NOT NULL AND captured_at >= ?
                    ORDER BY captured_at ASC, id ASC LIMIT 1
                    """,
                    (account, cutoff),
                ).fetchone()
        if not prev or prev["followers_count"] is None:
            return None
        return int(latest["followers_count"]) - int(prev["followers_count"])

    def record_post_metric(
        self,
        *,
        account: str,
        post_id: int | None,
        tweet_id: str,
        channel: str,
        category_slug: str = "",
        views: int = 0,
        likes: int = 0,
        replies: int = 0,
        reposts: int = 0,
        bookmarks: int = 0,
        captured_at: float | None = None,
    ) -> int:
        ts = captured_at if captured_at is not None else self._now()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO post_metrics(
                    account, post_id, tweet_id, channel, category_slug,
                    views, likes, replies, reposts, bookmarks, captured_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account,
                    post_id,
                    tweet_id,
                    channel,
                    category_slug,
                    max(0, int(views)),
                    max(0, int(likes)),
                    max(0, int(replies)),
                    max(0, int(reposts)),
                    max(0, int(bookmarks)),
                    ts,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def list_posts_needing_metrics(
        self,
        account: str,
        lookback_hours: float = 72.0,
        limit: int = 12,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        cutoff = (now_ts if now_ts is not None else self._now()) - lookback_hours * 3600
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT p.*,
                    (SELECT MAX(m.captured_at) FROM post_metrics m WHERE m.post_id = p.id) AS last_metric_at
                FROM posts p
                WHERE p.account = ? AND p.status = 'posted'
                  AND p.tweet_id IS NOT NULL AND p.tweet_id != ''
                  AND COALESCE(p.posted_at, p.created_at) >= ?
                ORDER BY COALESCE(last_metric_at, 0) ASC, p.posted_at DESC
                LIMIT ?
                """,
                (account, cutoff, limit),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                m = json.loads(d.get("meta") or "{}")
            except Exception:
                m = {}
            d["channel"] = self._post_channel(d)
            d["category_slug"] = str(m.get("category_slug") or "")
            out.append(d)
        return out

    def analytics_summary(
        self, account: str, days: int = 14, now_ts: float | None = None
    ) -> dict[str, Any]:
        ts = now_ts if now_ts is not None else self._now()
        cutoff = ts - days * 86400
        latest = self.latest_account_snapshot(account)
        snapshots = self.list_account_snapshots(account, limit=60)

        with self._lock:
            # Latest metric row per post_id within lookback window
            rows = self._conn.execute(
                """
                SELECT p.id AS post_id, p.kind, p.tweet_id, p.text, p.note, p.meta, p.posted_at, p.target_user,
                       m.channel, m.category_slug, m.views, m.likes, m.replies, m.reposts, m.bookmarks, m.captured_at
                FROM post_metrics m
                JOIN (
                    SELECT post_id, MAX(id) AS max_id
                    FROM post_metrics
                    WHERE account = ? AND post_id IS NOT NULL AND captured_at >= ?
                    GROUP BY post_id
                ) latest_m ON latest_m.max_id = m.id
                LEFT JOIN posts p ON p.id = m.post_id
                ORDER BY m.captured_at DESC
                """,
                (account, cutoff),
            ).fetchall()

        items: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                meta = json.loads(d.get("meta") or "{}")
            except Exception:
                meta = {}
            ch = d.get("channel") or self._post_channel(d)
            cat_slug = d.get("category_slug") or str(meta.get("category_slug") or "")
            cat_name = str(meta.get("category_name") or cat_slug or ch)
            views = int(d.get("views") or 0)
            eng = int(d.get("likes") or 0) + int(d.get("replies") or 0) + int(d.get("reposts") or 0) + int(d.get("bookmarks") or 0)
            er = round((eng / views) * 100.0, 2) if views > 0 else 0.0
            items.append(
                {
                    "post_id": d["post_id"],
                    "tweet_id": d["tweet_id"],
                    "channel": ch,
                    "category_slug": cat_slug,
                    "category_name": cat_name,
                    "target_user": d.get("target_user") or "",
                    "text": (d.get("text") or "")[:120],
                    "posted_at": d.get("posted_at") or 0.0,
                    "captured_at": d.get("captured_at") or 0.0,
                    "views": views,
                    "likes": int(d.get("likes") or 0),
                    "replies": int(d.get("replies") or 0),
                    "reposts": int(d.get("reposts") or 0),
                    "bookmarks": int(d.get("bookmarks") or 0),
                    "engagement": eng,
                    "engagement_rate": er,
                }
            )

        def _group(key_fn) -> list[dict[str, Any]]:
            buckets: dict[str, dict[str, Any]] = {}
            for it in items:
                k, label = key_fn(it)
                b = buckets.setdefault(
                    k,
                    {
                        "key": k,
                        "label": label,
                        "count": 0,
                        "views": 0,
                        "likes": 0,
                        "replies": 0,
                        "reposts": 0,
                        "bookmarks": 0,
                        "engagement": 0,
                    },
                )
                b["count"] += 1
                b["views"] += it["views"]
                b["likes"] += it["likes"]
                b["replies"] += it["replies"]
                b["reposts"] += it["reposts"]
                b["bookmarks"] += it["bookmarks"]
                b["engagement"] += it["engagement"]
            out: list[dict[str, Any]] = []
            for b in buckets.values():
                n = max(1, b["count"])
                v = b["views"]
                out.append(
                    {
                        "key": b["key"],
                        "label": b["label"],
                        "count": b["count"],
                        "avg_views": round(v / n, 1),
                        "avg_likes": round(b["likes"] / n, 1),
                        "avg_replies": round(b["replies"] / n, 1),
                        "avg_reposts": round(b["reposts"] / n, 1),
                        "avg_bookmarks": round(b["bookmarks"] / n, 1),
                        "engagement_rate": round((b["engagement"] / v) * 100.0, 2) if v > 0 else 0.0,
                    }
                )
            out.sort(key=lambda x: (x["avg_views"], x["engagement_rate"]), reverse=True)
            return out

        channel_labels = {
            "autopost": "原创发帖",
            "inbound_reply": "被动回复",
            "outbound_discovery": "主动获客评论",
        }
        by_channel = _group(lambda it: (it["channel"], channel_labels.get(it["channel"], it["channel"])))
        by_category = _group(
            lambda it: (
                it["category_slug"] or it["channel"],
                it["category_name"] if it["category_slug"] else channel_labels.get(it["channel"], it["channel"]),
            )
        )

        ranked = sorted(items, key=lambda x: (x["views"], x["engagement"]), reverse=True)
        return {
            "days": days,
            "followers_count": latest["followers_count"] if latest else None,
            "following_count": latest["following_count"] if latest else None,
            "posts_count": latest["posts_count"] if latest else None,
            "snapshot_captured_at": latest["captured_at"] if latest else None,
            "delta_24h": self.follower_delta(account, 24.0, now_ts=ts),
            "delta_7d": self.follower_delta(account, 168.0, now_ts=ts),
            "tracked_posts": len(items),
            "snapshots": snapshots,
            "by_channel": by_channel,
            "by_category": by_category,
            "top_posts": ranked[:5],
            "bottom_posts": list(reversed(ranked[-5:])) if len(ranked) > 5 else [],
        }


def utc_iso(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
