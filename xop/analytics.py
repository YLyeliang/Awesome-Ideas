from __future__ import annotations

import time
from typing import Any

from xop.config import AppConfig
from xop.db import Database
from xop.publisher import Publisher


class AnalyticsEngine:
    """Low-frequency read-only collector for account follower snapshots and post metrics."""

    def __init__(self, cfg: AppConfig, db: Database, publisher: Publisher) -> None:
        self.cfg = cfg
        self.db = db
        self.publisher = publisher

    @property
    def account(self) -> str:
        return self.cfg.normalized_account

    def compute_gate_status(self, now_ts: float | None = None) -> dict[str, Any]:
        """Fail-closed gate for outbound discovery based on recent real followers_count."""
        ts = now_ts if now_ts is not None else time.time()
        dc = self.cfg.discovery
        snap = self.db.latest_account_snapshot(self.account)
        if not snap or snap.get("followers_count") is None:
            return {
                "allowed": False,
                "reason": "no_snapshot",
                "message": "尚无有效粉丝快照（Fail-Closed 自动关闭主动获客）",
                "followers_count": None,
                "gate_limit": dc.max_followers_gate,
                "snapshot_age_hours": None,
            }
        age_hours = max(0.0, (ts - float(snap["captured_at"])) / 3600.0)
        count = int(snap["followers_count"])
        if age_hours > dc.snapshot_max_age_hours:
            return {
                "allowed": False,
                "reason": "snapshot_stale",
                "message": f"粉丝快照已过期（{age_hours:.1f}h > {dc.snapshot_max_age_hours}h，自动关闭）",
                "followers_count": count,
                "gate_limit": dc.max_followers_gate,
                "snapshot_age_hours": round(age_hours, 2),
            }
        if count >= dc.max_followers_gate:
            return {
                "allowed": False,
                "reason": "gate_reached",
                "message": f"已达到冷启动目标（{count} >= {dc.max_followers_gate}，主动获客自动停用）",
                "followers_count": count,
                "gate_limit": dc.max_followers_gate,
                "snapshot_age_hours": round(age_hours, 2),
            }
        return {
            "allowed": True,
            "reason": "cold_start",
            "message": f"冷启动模式生效（{count} / {dc.max_followers_gate}）",
            "followers_count": count,
            "gate_limit": dc.max_followers_gate,
            "snapshot_age_hours": round(age_hours, 2),
        }

    async def maybe_snapshot_profile(
        self, *, force: bool = False, now_ts: float | None = None
    ) -> dict[str, Any] | None:
        if not self.cfg.analytics.enabled or not self.account:
            return None
        ts = now_ts if now_ts is not None else time.time()
        interval = max(1800.0, self.cfg.analytics.profile_interval_hours * 3600.0)
        last = self.db.kv_get_float(f"last_profile_snapshot:{self.account}", 0.0)
        if not force and last and (ts - last) < interval:
            return None

        self.db.kv_set(f"last_profile_snapshot:{self.account}", ts)
        try:
            has_auth = await self.publisher.session.has_auth_token()
        except Exception:
            return None
        if not has_auth:
            return None

        snap = await self.publisher.fetch_account_profile(self.account)
        if snap.challenge:
            self.db.set_paused(True)
            self.db.log_event(
                self.account,
                f"采集粉丝快照时出现登录/验证挑战，已自动暂停：{snap.error}",
                level="error",
                category="security",
            )
            return {"ok": False, "challenge": True, "error": snap.error}
        if snap.error or snap.followers_count is None:
            self.db.log_event(
                self.account,
                f"采集账号快照失败：{snap.error or 'missing followers_count'}",
                level="warn",
                category="analytics",
            )
            return {"ok": False, "error": snap.error}

        sid = self.db.record_account_snapshot(
            account=self.account,
            followers_count=snap.followers_count,
            following_count=snap.following_count,
            posts_count=snap.posts_count,
            captured_at=ts,
        )
        self.db.log_event(
            self.account,
            f"已记录账号快照：粉丝 {snap.followers_count} / 关注 {snap.following_count or 0} / 帖子 {snap.posts_count or 0}",
            category="analytics",
        )
        return {
            "ok": True,
            "id": sid,
            "followers_count": snap.followers_count,
            "following_count": snap.following_count,
            "posts_count": snap.posts_count,
        }

    async def maybe_collect_metrics(
        self, *, force: bool = False, now_ts: float | None = None
    ) -> dict[str, Any]:
        if not self.cfg.analytics.enabled or not self.account:
            return {"ok": False, "collected": 0, "reason": "disabled"}
        ts = now_ts if now_ts is not None else time.time()
        interval = max(1800.0, self.cfg.analytics.metrics_interval_hours * 3600.0)
        last = self.db.kv_get_float(f"last_metrics_collect:{self.account}", 0.0)
        if not force and last and (ts - last) < interval:
            return {"ok": True, "collected": 0, "reason": "cooldown"}

        self.db.kv_set(f"last_metrics_collect:{self.account}", ts)
        try:
            has_auth = await self.publisher.session.has_auth_token()
        except Exception:
            return {"ok": False, "collected": 0, "reason": "browser_unavailable"}
        if not has_auth:
            return {"ok": False, "collected": 0, "reason": "missing_auth"}

        posts = self.db.list_posts_needing_metrics(
            self.account,
            lookback_hours=self.cfg.analytics.metrics_lookback_hours,
            limit=self.cfg.analytics.metrics_max_posts_per_run,
            now_ts=ts,
        )
        collected = 0
        for p in posts:
            tid = str(p.get("tweet_id") or "")
            if not tid:
                continue
            url = f"https://x.com/{self.account}/status/{tid}"
            m = await self.publisher.fetch_post_metrics(url, tid)
            if m.challenge:
                self.db.set_paused(True)
                self.db.log_event(
                    self.account,
                    f"采集帖子指标时出现登录/验证挑战，已自动暂停：{m.error}",
                    level="error",
                    category="security",
                )
                return {"ok": False, "collected": collected, "challenge": True, "error": m.error}
            if not m.ok:
                continue
            self.db.record_post_metric(
                account=self.account,
                post_id=int(p["id"]),
                tweet_id=tid,
                channel=str(p.get("channel") or "autopost"),
                category_slug=str(p.get("category_slug") or ""),
                views=m.views,
                likes=m.likes,
                replies=m.replies,
                reposts=m.reposts,
                bookmarks=m.bookmarks,
                captured_at=time.time(),
            )
            collected += 1

        if collected > 0:
            self.db.log_event(
                self.account,
                f"效果回流采集完成：更新 {collected}/{len(posts)} 条内容指标",
                category="analytics",
            )
        return {"ok": True, "collected": collected, "checked": len(posts)}
