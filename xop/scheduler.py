from __future__ import annotations

import asyncio
import time

from xop.analytics import AnalyticsEngine
from xop.autopost import Autoposter
from xop.config import AppConfig
from xop.db import Database
from xop.discovery import DiscoveryEngine
from xop.engage import EngageEngine
from xop.market_brief import MarketBriefGenerator
from xop.service import Operator


class Scheduler:
    """10-second heartbeat executing the core pipeline + analytics, discovery & market brief steps."""

    def __init__(
        self,
        cfg: AppConfig,
        db: Database,
        operator: Operator,
        autoposter: Autoposter,
        engage: EngageEngine,
        analytics: AnalyticsEngine | None = None,
        discovery: DiscoveryEngine | None = None,
        brief_gen: MarketBriefGenerator | None = None,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.operator = operator
        self.autoposter = autoposter
        self.engage = engage
        self.analytics = analytics
        self.discovery = discovery
        self.brief_gen = brief_gen
        self.browser_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @property
    def account(self) -> str:
        return self.cfg.normalized_account

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop(), name="xop-scheduler")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except asyncio.TimeoutError:
                self._task.cancel()

    async def tick_once(self) -> None:
        if self.db.is_paused():
            return
        now_ts = time.time()

        # 1. Publish due posts/replies (if ai_live deferred, generate fresh right before publishing)
        try:
            due = self.db.due_posts(self.account, now_ts, limit=3)
            for row in due:
                pid = int(row["id"])
                if row.get("kind") == "post":
                    import json as _json
                    try:
                        meta = _json.loads(row.get("meta") or "{}")
                    except Exception:
                        meta = {}
                    need_gen = bool(meta.get("generate_on_publish")) or not (row.get("text") or "").strip()
                    if need_gen and not meta.get("manual"):
                        slug = str(meta.get("category_slug") or "market_brief")
                        recent = [t for t in self.db.recent_texts(self.account, "post", limit=8) if t]
                        res = await self.autoposter.library.generate_for_category(
                            recent_texts=recent,
                            explicit_slug=slug,
                            commit_usage=True,
                            now_ts=time.time(),
                        )
                        gen_text = str(res.get("text") or "").strip()
                        gen_src = str(res.get("source") or "ai_live")
                        cat_name = str(res.get("category_name") or meta.get("category_name") or slug)
                        if gen_text:
                            meta["generate_on_publish"] = False
                            meta["generator"] = gen_src
                            meta["generated_at"] = time.time()
                            self.db.update_post(
                                pid,
                                text=gen_text,
                                meta=meta,
                                note=f"[{cat_name}] generated fresh via {gen_src}",
                            )
                            self.db.log_event(
                                self.account,
                                f"已为 #{pid} 到点实时生成文案（{cat_name}｜来源 {gen_src}）",
                                category="autopost",
                                detail=gen_text[:180],
                            )
                        else:
                            self.db.update_post(pid, status="failed", note="deferred generation returned empty")
                            continue
                async with self.browser_lock:
                    await self.operator.publish_post(pid, now_ts=time.time())
        except Exception as exc:
            self.db.log_event(self.account, f"调度步骤1(发布)异常：{type(exc).__name__}: {exc}", level="error", category="scheduler")

        # 2. Schedule autopost for current window
        try:
            await self.autoposter.maybe_schedule(now_ts=time.time())
        except Exception as exc:
            self.db.log_event(self.account, f"调度步骤2(排期)异常：{type(exc).__name__}: {exc}", level="error", category="scheduler")

        # 3. Notification polling (every 60s)
        try:
            async with self.browser_lock:
                await self.engage.poll_notifications(now_ts=time.time())
        except Exception as exc:
            self.db.log_event(self.account, f"调度步骤3(通知扫描)异常：{type(exc).__name__}: {exc}", level="error", category="scheduler")

        # 4. Due follow-back queue
        try:
            async with self.browser_lock:
                await self.engage.process_follow_queue(now_ts=time.time())
        except Exception as exc:
            self.db.log_event(self.account, f"调度步骤4(回关队列)异常：{type(exc).__name__}: {exc}", level="error", category="scheduler")

        # 5. Followers-page reconcile scan (explicitly disabled when old_followers_enabled is False)
        if self.cfg.follow.old_followers_enabled and self.cfg.follow.reconcile_every_minutes > 0:
            pass

        # 6. Recent posts reply fallback scan (every 10m)
        try:
            async with self.browser_lock:
                await self.engage.fallback_scan_recent_replies(now_ts=time.time())
        except Exception as exc:
            self.db.log_event(self.account, f"调度步骤6(兜底扫回复)异常：{type(exc).__name__}: {exc}", level="error", category="scheduler")

        # 7. Retry failed replies (every 15m, max 1 retry within 6h)
        try:
            self.engage.retry_failed_replies(now_ts=time.time())
        except Exception as exc:
            self.db.log_event(self.account, f"调度步骤7(失败重排)异常：{type(exc).__name__}: {exc}", level="error", category="scheduler")

        # 8. Low-frequency read-only analytics collection (follower snapshot + post metrics)
        if self.analytics is not None:
            try:
                async with self.browser_lock:
                    await self.analytics.maybe_snapshot_profile(now_ts=time.time())
                    await self.analytics.maybe_collect_metrics(now_ts=time.time())
            except Exception as exc:
                self.db.log_event(self.account, f"调度步骤8(效果回流)异常：{type(exc).__name__}: {exc}", level="error", category="scheduler")

        # 9. Outbound discovery scan (strictly gated by followers < max_followers_gate)
        if self.discovery is not None:
            try:
                async with self.browser_lock:
                    await self.discovery.maybe_scan(now_ts=time.time())
            except Exception as exc:
                self.db.log_event(self.account, f"调度步骤9(主动获客)异常：{type(exc).__name__}: {exc}", level="error", category="scheduler")

        # 10. Self-managed market brief refresh (non-blocking background task, no browser_lock needed)
        if self.brief_gen is not None:
            try:
                self.brief_gen.maybe_trigger_scheduled(now_ts=time.time())
            except Exception as exc:
                self.db.log_event(self.account, f"调度步骤10(内置锦报)异常：{type(exc).__name__}: {exc}", level="error", category="scheduler")

    async def _loop(self) -> None:
        self.db.log_event(
            self.account,
            f"调度器启动（tick={self.cfg.tick_seconds}s，dry_run={self.cfg.dry_run}，ai={self.cfg.ai.provider}）",
            category="scheduler",
        )
        while not self._stop_event.is_set():
            try:
                await self.tick_once()
            except Exception as exc:
                self.db.log_event(self.account, f"调度循环未捕获异常：{type(exc).__name__}: {exc}", level="error", category="scheduler")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.cfg.tick_seconds)
            except asyncio.TimeoutError:
                pass
