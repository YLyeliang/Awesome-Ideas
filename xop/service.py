from __future__ import annotations

import json
import time
from typing import Any

from xop.browser import BrowserSession
from xop.config import AppConfig
from xop.db import Database
from xop.publisher import ActionResult, Publisher, extract_status_id


class Operator:
    """Enforces account checks, daily limits, rate limits, dry-run mode, and stop rules."""

    def __init__(
        self,
        cfg: AppConfig,
        db: Database,
        session: BrowserSession,
        publisher: Publisher,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.session = session
        self.publisher = publisher

    @property
    def account(self) -> str:
        return self.cfg.normalized_account

    def is_daily_follow_stopped(self, now_ts: float | None = None) -> bool:
        stop_at = self.cfg.follow.daily_total_stop
        if stop_at <= 0:
            return False
        followed = self.db.count_follows_today(self.account, ("followed",), now_ts=now_ts)
        return followed >= stop_at

    def _kv_last(self, name: str) -> float:
        return self.db.kv_get_float(f"last_{name}:{self.account}", 0.0)

    def _post_channel(self, row: dict[str, Any]) -> str:
        try:
            meta = json.loads(row.get("meta") or "{}")
        except Exception:
            meta = {}
        ch = str(meta.get("channel") or "").strip()
        if ch:
            return ch
        return "autopost" if row.get("kind") == "post" else "inbound_reply"

    def _is_outbound_discovery(self, row: dict[str, Any]) -> bool:
        return self._post_channel(row) == "outbound_discovery"

    def _trip_discovery_circuit(self, now_ts: float, detail: str) -> None:
        dur = max(3600, int(self.cfg.discovery.circuit_breaker_seconds))
        until = now_ts + dur
        self.db.kv_set(f"discovery_pause_until:{self.account}", until)
        hours = dur / 3600.0
        self.db.log_event(
            self.account,
            f"主动获客通道触发独立熔断，暂停 {hours:.1f} 小时（主号发帖与回关不受影响）",
            level="warn",
            category="discovery",
            detail=detail,
        )

    def _is_discovery_gate_open(self, now_ts: float) -> tuple[bool, str]:
        dc = self.cfg.discovery
        if not dc.enabled:
            return False, "discovery disabled"
        if self.db.kv_get(f"discovery_manual_off:{self.account}", "0") == "1":
            return False, "discovery manually paused"
        if now_ts < self.db.kv_get_float(f"discovery_pause_until:{self.account}", 0.0):
            return False, "discovery circuit open"
        snap = self.db.latest_account_snapshot(self.account)
        if not snap or snap.get("followers_count") is None:
            return False, "no follower snapshot (fail-closed)"
        age_h = (now_ts - float(snap["captured_at"])) / 3600.0
        if age_h > dc.snapshot_max_age_hours:
            return False, "follower snapshot stale (fail-closed)"
        if int(snap["followers_count"]) >= dc.max_followers_gate:
            return False, f"followers >= {dc.max_followers_gate}"
        return True, ""

    def _mark_last(self, name: str, now_ts: float) -> None:
        self.db.kv_set(f"last_{name}:{self.account}", now_ts)
        self.db.kv_set(f"last_any:{self.account}", now_ts)

    def check_rate_limit(self, kind: str, now_ts: float) -> tuple[bool, str]:
        rl = self.cfg.rate_limit
        last_any = self._kv_last("any")
        if last_any and (now_ts - last_any) < rl.any_action_interval_seconds:
            wait = int(rl.any_action_interval_seconds - (now_ts - last_any))
            return False, f"global cooldown ({wait}s left)"

        interval = {
            "post": rl.post_interval_seconds,
            "reply": rl.reply_interval_seconds,
            "follow": rl.follow_interval_seconds,
            "outbound": self.cfg.discovery.min_interval_seconds,
        }.get(kind, 30)
        last_kind = self._kv_last(kind)
        if last_kind and (now_ts - last_kind) < interval:
            wait = int(interval - (now_ts - last_kind))
            return False, f"{kind} cooldown ({wait}s left)"
        return True, ""

    async def verify_account(self) -> tuple[bool, str]:
        expected = self.account
        if not expected:
            return False, "config account is empty — set your X @handle before live actions"
        actual = await self.session.read_handle()
        if not actual:
            return False, "browser is not logged in to X (missing handle on /home)"
        if actual.lower() != expected.lower():
            return False, f"浏览器登录的是 @{actual}，配置写的是 @{expected}，拒绝操作"
        return True, actual

    async def publish_post(self, post_id: int, now_ts: float | None = None) -> tuple[bool, str]:
        ts = now_ts if now_ts is not None else time.time()
        row = self.db.get_post(post_id)
        if not row:
            return False, f"post {post_id} not found"
        kind = row["kind"]
        is_outbound = self._is_outbound_discovery(row)
        rl_kind = "outbound" if is_outbound else kind

        # Daily follow stop rule also halts posting
        if self.is_daily_follow_stopped(now_ts=ts):
            self.db.update_post(post_id, status="skipped", note="daily_total_stop reached")
            self.db.log_event(
                self.account,
                f"达到每日回关停发上限 ({self.cfg.follow.daily_total_stop})，跳过 #{post_id}",
                level="warn",
                category="limit",
            )
            return False, "daily_total_stop reached"

        # Independent risk guards for outbound discovery replies
        if is_outbound:
            ok_gate, gate_msg = self._is_discovery_gate_open(ts)
            if not ok_gate:
                self.db.update_post(post_id, status="skipped", note=f"discovery gate closed: {gate_msg}")
                return False, gate_msg
            statuses = ("posted", "dry_run") if self.cfg.dry_run else ("posted",)
            used_out = self.db.count_posts_by_channel_today(
                self.account, "outbound_discovery", statuses, now_ts=ts
            )
            if used_out >= self.cfg.discovery.max_per_day:
                self.db.update_post(post_id, status="skipped", note="discovery daily cap reached")
                return False, "discovery daily cap reached"
        else:
            # Daily limits (in dry_run count dry_run + posted so test runs don't loop infinitely)
            statuses = ("posted", "dry_run") if self.cfg.dry_run else ("posted",)
            if kind == "post":
                used = self.db.count_posts_today(self.account, "post", statuses, now_ts=ts)
                if used >= self.cfg.autopost.max_per_day:
                    self.db.update_post(post_id, status="skipped", note="post daily cap reached")
                    return False, "post daily cap reached"
            else:
                used = self.db.count_replies_today_inbound(self.account, statuses, now_ts=ts)
                if used >= self.cfg.reply.max_per_day:
                    self.db.update_post(post_id, status="skipped", note="reply daily cap reached")
                    return False, "reply daily cap reached"

        ok_rl, rl_msg = self.check_rate_limit(rl_kind, ts)
        if not ok_rl:
            return False, rl_msg

        # Dry-run mode: full flow recorded, zero mutations on X
        if self.cfg.dry_run:
            self.db.update_post(
                post_id,
                status="dry_run",
                posted_at=ts,
                note=f"[dry_run] simulated {rl_kind}",
            )
            self._mark_last(rl_kind, ts)
            label = "主动评论" if is_outbound else ("发帖" if kind == "post" else "回复")
            self.db.log_event(
                self.account,
                f"[试运行] 模拟{label} #{post_id}",
                category="discovery" if is_outbound else kind,
                detail=row["text"][:200],
            )
            return True, "dry_run"

        ok_acc, acc_msg = await self.verify_account()
        if not ok_acc:
            self.db.log_event(self.account, acc_msg, level="error", category="account")
            return False, acc_msg

        self.db.update_post(post_id, status="posting", note="sending")
        if kind == "post":
            result = await self.publisher.post_tweet(row["text"], own_handle=self.account)
        else:
            sid = str(row.get("source_id") or extract_status_id(row.get("target_url") or ""))
            result = await self.publisher.reply_to_tweet(
                target_url=str(row.get("target_url") or ""),
                status_id=sid,
                target_user=str(row.get("target_user") or ""),
                text=row["text"],
                own_handle=self.account,
            )

        self._mark_last(rl_kind, time.time())
        self._apply_post_result(post_id, kind, result, is_outbound=is_outbound)
        return result.outcome == "posted", result.detail

    def _apply_post_result(
        self, post_id: int, kind: str, result: ActionResult, *, is_outbound: bool = False
    ) -> None:
        cat = "discovery" if is_outbound else kind
        label = "主动评论" if is_outbound else ("发帖" if kind == "post" else "回复")
        if result.outcome == "posted":
            if is_outbound:
                self.db.kv_set(f"discovery_fail_streak:{self.account}", 0)
            self.db.update_post(
                post_id,
                status="posted",
                posted_at=time.time(),
                tweet_id=result.tweet_id,
                note=result.url or result.detail,
            )
            self.db.log_event(
                self.account,
                f"{label}成功 #{post_id}",
                category=cat,
                detail=result.url or result.detail,
            )
        elif result.outcome == "unknown":
            self.db.update_post(post_id, status="unknown", note=result.detail)
            self.db.log_event(
                self.account,
                f"{label}回执不确定 #{post_id}（不会自动重发）",
                level="warn",
                category=cat,
                detail=result.detail,
            )
        elif result.outcome == "challenge":
            self.db.update_post(post_id, status="failed", note=result.detail)
            self.db.set_paused(True)
            if is_outbound:
                self._trip_discovery_circuit(time.time(), result.detail)
            self.db.log_event(
                self.account,
                f"检测到登录/验证挑战，已自动暂停：{result.detail}",
                level="error",
                category="security",
            )
        elif result.outcome == "rate_limited":
            self.db.update_post(post_id, status="failed", note=result.detail)
            if is_outbound:
                self._trip_discovery_circuit(time.time(), result.detail)
            self.db.log_event(
                self.account,
                f"触发平台限流 #{post_id}：{result.detail}",
                level="warn",
                category="discovery" if is_outbound else "limit",
            )
        else:
            row = self.db.get_post(post_id) or {}
            try:
                meta = json.loads(row.get("meta") or "{}")
            except Exception:
                meta = {}
            self.db.update_post(post_id, status="failed", meta=meta, note=result.detail)
            if is_outbound:
                streak = self.db.kv_get_int(f"discovery_fail_streak:{self.account}", 0) + 1
                self.db.kv_set(f"discovery_fail_streak:{self.account}", streak)
                if streak >= max(1, self.cfg.discovery.max_consecutive_failures):
                    self._trip_discovery_circuit(
                        time.time(), f"连续失败 {streak} 次：{result.detail}"
                    )
            self.db.log_event(
                self.account,
                f"{label}失败 #{post_id}：{result.detail}",
                level="error",
                category=cat,
            )
