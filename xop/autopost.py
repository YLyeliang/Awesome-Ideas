from __future__ import annotations

import random
import time

from xop.ai import ContentGenerator
from xop.config import AppConfig
from xop.copy_library import CopyLibraryService
from xop.db import Database, day_bounds_ts
from xop.library import build_copy_library
from xop.service import Operator


class Autoposter:
    """Schedules at most one post per window using the CopyLibrary category strategy."""

    def __init__(
        self,
        cfg: AppConfig,
        db: Database,
        ai: ContentGenerator,
        operator: Operator,
        library: CopyLibraryService | None = None,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.ai = ai
        self.operator = operator
        self.library = library or build_copy_library(cfg, db, ai)
        self._rng = random.Random()

    async def maybe_schedule(self, now_ts: float | None = None) -> int | None:
        ap = self.cfg.autopost
        if not ap.enabled:
            return None

        ts = now_ts if now_ts is not None else time.time()
        account = self.cfg.normalized_account

        if self.operator.is_daily_follow_stopped(now_ts=ts):
            self.db.skip_pending_posts_today(account, "daily_total_stop reached", now_ts=ts)
            return None

        planned_today = self.db.count_posts_today(
            account,
            "post",
            ("scheduled", "approved", "posting", "posted", "unknown", "dry_run"),
            now_ts=ts,
        )
        if planned_today >= ap.max_per_day:
            return None

        day_start, _, day_str = day_bounds_ts(self.cfg.timezone, ts)
        windows = max(1, min(24, ap.windows_per_day))
        window_len = 86400.0 / windows
        idx = int((ts - day_start) // window_len)
        idx = max(0, min(windows - 1, idx))
        window_key = f"{day_str}#{idx}"

        if self.db.has_window(account, window_key):
            return None

        win_start = day_start + idx * window_len
        win_end = win_start + window_len
        pad = min(ap.edge_padding_seconds, int(window_len * 0.2))
        usable_start = win_start + pad
        usable_end = win_end - pad

        if ts > usable_end + ap.grace_seconds or ts > win_end:
            pid = self.db.insert_post(
                account=account,
                kind="post",
                text="",
                status="skipped",
                scheduled_at=ts,
                window_key=window_key,
                note="missed window (no backfill)",
            )
            if pid:
                self.db.log_event(
                    account,
                    f"错过发帖窗口 {window_key}，已跳过（不补发）",
                    level="warn",
                    category="autopost",
                )
            return None

        earliest = max(ts + 5, usable_start)
        scheduled_at = (
            ts + 5 if earliest >= usable_end else self._rng.uniform(earliest, usable_end)
        )

        remaining_windows = max(1, min(windows - idx, ap.max_per_day - planned_today))
        # Defer AI-live content generation until publish time so market briefs are always fresh!
        chosen_cat = self.library.select_category(
            remaining_windows_today=remaining_windows,
            now_ts=ts,
        )
        if chosen_cat and str(chosen_cat.get("mode")) == "ai_live" and (scheduled_at - ts) > 120:
            cat_slug = str(chosen_cat["slug"])
            cat_name = str(chosen_cat["name"])
            pid = self.db.insert_post(
                account=account,
                kind="post",
                text="",
                status="scheduled",
                scheduled_at=scheduled_at,
                window_key=window_key,
                meta={
                    "generator": "deferred:ai_live",
                    "generate_on_publish": True,
                    "window_key": window_key,
                    "category_slug": cat_slug,
                    "category_name": cat_name,
                    "category_mode": "ai_live",
                    "library_item_id": None,
                },
                note=f"[{cat_name}] 到点实时生成并发布（避免内容滞后）",
            )
            if pid:
                self.db.log_event(
                    account,
                    f"已预约实时窗口 #{pid}（{cat_name}｜窗口 {window_key}｜到点生成确保最新）",
                    category="autopost",
                )
            return pid

        recent = self.db.recent_texts(account, "post", limit=8)
        result = await self.library.generate_for_category(
            recent_texts=recent,
            explicit_slug=str(chosen_cat["slug"]) if chosen_cat else None,
            remaining_windows_today=remaining_windows,
            commit_usage=True,
            now_ts=ts,
        )
        text = str(result["text"])
        source = str(result["source"])
        cat_slug = str(result.get("category_slug") or "market_brief")
        cat_name = str(result.get("category_name") or cat_slug)

        pid = self.db.insert_post(
            account=account,
            kind="post",
            text=text,
            status="scheduled",
            scheduled_at=scheduled_at,
            window_key=window_key,
            meta={
                "generator": source,
                "window_key": window_key,
                "category_slug": cat_slug,
                "category_name": cat_name,
                "library_item_id": result.get("library_item_id"),
            },
            note=f"[{cat_name}] scheduled via {source}",
        )
        if pid:
            self.db.log_event(
                account,
                f"已排期自动发帖 #{pid}（{cat_name}｜窗口 {window_key}｜来源 {source}）",
                category="autopost",
                detail=text[:180],
            )
        return pid
