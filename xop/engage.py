from __future__ import annotations

import json
import random
import time
from datetime import datetime, timezone

from xop.ai import ContentGenerator
from xop.config import AppConfig
from xop.content import normalize_for_dedup
from xop.db import Database
from xop.publisher import FollowerEvent, NotificationScan, Publisher, ReplyEvent
from xop.service import Operator

NOTIF_REASON_PREFIX = "通知："


def _parse_iso_ts(ts_iso: str) -> float | None:
    if not ts_iso:
        return None
    try:
        dt = datetime.fromisoformat(ts_iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


class EngageEngine:
    """Handles notification polling, new-follower follow-back queue, and reply automation."""

    def __init__(
        self,
        cfg: AppConfig,
        db: Database,
        ai: ContentGenerator,
        publisher: Publisher,
        operator: Operator,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.ai = ai
        self.publisher = publisher
        self.operator = operator
        self._rng = random.Random()

    @property
    def account(self) -> str:
        return self.cfg.normalized_account

    def _random_jitter(self) -> float:
        rl = self.cfg.rate_limit
        return self._rng.uniform(rl.jitter_min_seconds, max(rl.jitter_min_seconds, rl.jitter_max_seconds))

    def _is_follow_circuit_open(self, now_ts: float) -> bool:
        until = self.db.kv_get_float(f"follow_pause_until:{self.account}", 0.0)
        return now_ts < until

    def _trip_follow_circuit(self, now_ts: float, detail: str) -> float:
        fc = self.cfg.follow
        duration = self._rng.uniform(
            fc.circuit_breaker_min_seconds,
            max(fc.circuit_breaker_min_seconds, fc.circuit_breaker_max_seconds),
        )
        until = now_ts + duration
        self.db.kv_set(f"follow_pause_until:{self.account}", until)
        hours = duration / 3600.0
        self.db.log_event(
            self.account,
            f"触发回关熔断，暂停 {hours:.1f} 小时（队列保留）",
            level="warn",
            category="follow",
            detail=detail,
        )
        return until

    def _contains_keyword(self, text: str, keywords: list[str]) -> str | None:
        low = (text or "").lower()
        for kw in keywords:
            k = (kw or "").strip().lower()
            if k and k in low:
                return kw
        return None

    async def poll_notifications(self, *, force: bool = False, now_ts: float | None = None) -> NotificationScan | None:
        ts = now_ts if now_ts is not None else time.time()
        last = self.db.kv_get_float(f"last_notif_scan:{self.account}", 0.0)
        if not force and last and (ts - last) < self.cfg.follow.poll_every_seconds:
            return None

        if not self.account:
            return None

        # Even in dry_run we only scan notifications when logged in; if browser has no session, skip silently after updating timer.
        self.db.kv_set(f"last_notif_scan:{self.account}", ts)

        has_auth = False
        try:
            has_auth = await self.publisher.session.has_auth_token()
        except Exception as exc:
            self.db.log_event(
                self.account,
                f"通知轮询跳过（浏览器未就绪）：{type(exc).__name__}",
                level="warn",
                category="scan",
            )
            return None

        if not has_auth:
            self.db.kv_set(f"last_notif_scan_note:{self.account}", "missing auth_token")
            return None

        scan = await self.publisher.scan_notifications(self.account)
        if scan.challenge:
            self.db.set_paused(True)
            self.db.log_event(
                self.account,
                f"通知页出现登录/验证挑战，已自动暂停：{scan.error}",
                level="error",
                category="security",
            )
            return scan

        if scan.error:
            self.db.log_event(
                self.account,
                f"通知扫描出错：{scan.error}",
                level="warn",
                category="scan",
            )
            return scan

        if scan.cards_seen == 0:
            empties = self.db.kv_get_int(f"empty_notif_scans:{self.account}", 0) + 1
            self.db.kv_set(f"empty_notif_scans:{self.account}", empties)
            if empties >= 3:
                self.db.log_event(
                    self.account,
                    f"通知页连续 {empties} 次解析为 0，可能页面结构变化或网络慢",
                    level="warn",
                    category="scan",
                )
        else:
            self.db.kv_set(f"empty_notif_scans:{self.account}", 0)

        enq_f = 0
        if self.cfg.follow.enabled:
            for fe in scan.followers:
                if self.enqueue_follower(fe, now_ts=ts):
                    enq_f += 1

        enq_r = 0
        if self.cfg.reply.enabled:
            for re_ev in scan.replies:
                if await self.enqueue_reply(re_ev, now_ts=ts):
                    enq_r += 1

        self.db.log_event(
            self.account,
            f"通知扫描完成：卡片 {scan.cards_seen}，新入队回关 {enq_f}，新入队回复 {enq_r}",
            category="scan",
        )
        return scan

    def enqueue_follower(self, fe: FollowerEvent, now_ts: float | None = None) -> int | None:
        ts = now_ts if now_ts is not None else time.time()
        uname = fe.username.strip().lstrip("@")
        if not uname:
            return None
        if uname.lower() == self.account.lower():
            return None
        if self.db.get_follow(self.account, uname) is not None:
            return None
        if self._contains_keyword(f"{uname} {fe.reason}", self.cfg.follow.skip_keywords):
            return None
        if self.operator.is_daily_follow_stopped(now_ts=ts):
            return None
        statuses = ("followed", "dry_run") if self.cfg.dry_run else ("followed",)
        used = self.db.count_follows_today(self.account, statuses, now_ts=ts)
        if used >= self.cfg.follow.max_per_day:
            return None

        reason = fe.reason if fe.reason.startswith(NOTIF_REASON_PREFIX) else f"{NOTIF_REASON_PREFIX}{fe.reason}"
        due_at = ts + self._random_jitter()
        fid = self.db.enqueue_follow(account=self.account, username=uname, reason=reason, due_at=due_at)
        if fid:
            self.db.log_event(self.account, f"新粉丝入队回关：@{uname}", category="follow", detail=reason)
        return fid

    async def process_follow_queue(self, now_ts: float | None = None) -> int:
        if not self.cfg.follow.enabled:
            return 0
        ts = now_ts if now_ts is not None else time.time()
        if self.operator.is_daily_follow_stopped(now_ts=ts):
            return 0
        if self._is_follow_circuit_open(ts):
            return 0

        items = self.db.due_follows(self.account, ts, limit=self.cfg.follow.max_per_tick)
        done = 0
        for row in items:
            if await self.follow_one(row, now_ts=time.time()):
                done += 1
        return done

    async def follow_one(self, row: dict, now_ts: float | None = None) -> bool:
        ts = now_ts if now_ts is not None else time.time()
        fid = int(row["id"])
        uname = str(row["username"])
        reason = str(row.get("reason") or "")

        if self.operator.is_daily_follow_stopped(now_ts=ts):
            return False

        # HARD GUARD: never follow old/non-notification records when old_followers_enabled is False
        if not self.cfg.follow.old_followers_enabled and not reason.startswith(NOTIF_REASON_PREFIX):
            self.db.update_follow(fid, status="skipped", reason=f"仅回关新粉丝规则拦截：{reason}")
            return False

        ok_rl, _ = self.operator.check_rate_limit("follow", ts)
        if not ok_rl:
            return False

        statuses = ("followed", "dry_run") if self.cfg.dry_run else ("followed",)
        if self.db.count_follows_today(self.account, statuses, now_ts=ts) >= self.cfg.follow.max_per_day:
            self.db.update_follow(fid, status="skipped", reason="daily follow cap reached")
            return False

        if self.cfg.dry_run:
            self.db.update_follow(fid, status="dry_run", followed_at=ts, reason=f"[dry_run] {reason}")
            self.operator._mark_last("follow", ts)
            self.db.log_event(self.account, f"[试运行] 模拟回关 @{uname}", category="follow", detail=reason)
            return True

        ok_acc, acc_msg = await self.operator.verify_account()
        if not ok_acc:
            self.db.log_event(self.account, acc_msg, level="error", category="account")
            return False

        res = await self.publisher.follow_user(uname)
        self.operator._mark_last("follow", time.time())

        if res.outcome == "followed":
            self.db.update_follow(fid, status="followed", followed_at=time.time(), reason=reason)
            self.db.log_event(self.account, f"回关成功：@{uname}", category="follow")
            return True
        if res.outcome == "skipped":
            self.db.update_follow(fid, status="skipped", reason=res.detail)
            return False
        if res.outcome == "rate_limited":
            self._trip_follow_circuit(time.time(), res.detail)
            # Keep pending with notification prefix intact
            self.db.update_follow(fid, status="pending", reason=reason, due_at=time.time() + 3600)
            return False
        if res.outcome == "challenge":
            self.db.set_paused(True)
            self.db.log_event(
                self.account,
                f"回关时出现登录/验证挑战，已自动暂停：{res.detail}",
                level="error",
                category="security",
            )
            return False

        # Temporary failure backoff retry (10m / 20m, max attempts)
        attempts = int(row.get("attempts") or 0) + 1
        prefix = NOTIF_REASON_PREFIX if reason.startswith(NOTIF_REASON_PREFIX) else ""
        if res.temporary and attempts < self.cfg.follow.max_attempts:
            backoffs = self.cfg.follow.retry_backoff_seconds
            wait = backoffs[min(attempts - 1, len(backoffs) - 1)]
            self.db.update_follow(
                fid,
                status="pending",
                attempts=attempts,
                due_at=time.time() + wait,
                reason=f"{prefix}{res.detail}" if prefix and not res.detail.startswith(prefix) else res.detail,
            )
            self.db.log_event(
                self.account,
                f"回关 @{uname} 临时失败（第 {attempts} 次），{int(wait/60)} 分钟后重试",
                level="warn",
                category="follow",
                detail=res.detail,
            )
        else:
            self.db.update_follow(fid, status="failed", attempts=attempts, reason=res.detail)
            self.db.log_event(
                self.account,
                f"回关 @{uname} 失败：{res.detail}",
                level="error",
                category="follow",
            )
        return False

    async def enqueue_reply(self, ev: ReplyEvent, now_ts: float | None = None) -> int | None:
        ts = now_ts if now_ts is not None else time.time()
        rc = self.cfg.reply
        author = ev.target_user.strip().lstrip("@")
        author_low = author.lower()
        comment = (ev.comment_text or "").strip()

        # 8-layer filter chain
        if not author or author_low == self.account.lower():
            return None
        if not ev.source_id or self.db.has_source(self.account, ev.source_id):
            return None
        if len("".join(comment.split())) < rc.min_text_length:
            return None
        if self._contains_keyword(comment, rc.spam_keywords):
            return None
        if author_low in {a.strip().lstrip("@").lower() for a in rc.skip_authors}:
            return None
        comment_ts = _parse_iso_ts(ev.timestamp_iso)
        if comment_ts and (ts - comment_ts) > rc.max_age_hours * 3600:
            return None

        statuses = ("posted", "scheduled", "approved", "posting", "dry_run")
        if (
            self.db.count_replies_today_inbound(self.account, statuses, target_user=author, now_ts=ts)
            >= rc.max_per_user_per_day
        ):
            return None
        if self.db.count_replies_today_inbound(self.account, statuses, now_ts=ts) >= rc.max_per_day:
            return None

        # Dedup reply text (24h window, up to 2 regenerations, then @author prefix fallback)
        recent_24h = self.db.recent_texts(self.account, "reply", hours=24, limit=100)
        recent_norm = {normalize_for_dedup(x) for x in recent_24h}

        reply_text = ""
        gen_source = ""
        for attempt in range(3):
            hint = "" if attempt == 0 else "请换一种完全不同的句式表达，避免与近期回复雷同。"
            cand, src = await self.ai.generate_reply(
                original_post=ev.original_post,
                comment_text=comment,
                author=author,
                recent_texts=recent_24h,
                attempt_hint=hint,
            )
            gen_source = src
            if normalize_for_dedup(cand) not in recent_norm:
                reply_text = cand
                break
            reply_text = cand

        if normalize_for_dedup(reply_text) in recent_norm:
            reply_text = f"@{author} {reply_text}"[:120]

        due_at = ts + self._random_jitter()
        pid = self.db.insert_post(
            account=self.account,
            kind="reply",
            text=reply_text,
            status="scheduled",
            scheduled_at=due_at,
            target_url=ev.target_url,
            target_user=author,
            source_id=ev.source_id,
            meta={"generator": gen_source, "comment_preview": comment[:140], "retries": 0},
            note=f"reply scheduled via {gen_source}",
        )
        if pid:
            self.db.log_event(
                self.account,
                f"评论回复已入队 #{pid} → @{author}",
                category="reply",
                detail=f"原评：{comment[:80]} | 回复：{reply_text[:100]}",
            )
        return pid

    async def fallback_scan_recent_replies(self, now_ts: float | None = None) -> int:
        if not self.cfg.reply.enabled:
            return 0
        ts = now_ts if now_ts is not None else time.time()
        interval = self.cfg.reply.fallback_scan_every_minutes * 60
        last = self.db.kv_get_float(f"last_recent_reply_scan:{self.account}", 0.0)
        if last and (ts - last) < interval:
            return 0
        self.db.kv_set(f"last_recent_reply_scan:{self.account}", ts)

        posts = self.db.recent_posted_urls(self.account, limit=self.cfg.reply.fallback_recent_posts)
        if not posts:
            return 0

        enqueued = 0
        for p in posts:
            tid = str(p.get("tweet_id") or "")
            if not tid:
                continue
            post_url = f"https://x.com/{self.account}/status/{tid}"
            events = await self.publisher.scan_recent_replies(
                post_url=post_url,
                own_handle=self.account,
                original_text=str(p.get("text") or ""),
            )
            for ev in events:
                if await self.enqueue_reply(ev, now_ts=time.time()):
                    enqueued += 1
        return enqueued

    def retry_failed_replies(self, now_ts: float | None = None) -> int:
        ts = now_ts if now_ts is not None else time.time()
        rc = self.cfg.reply
        interval = rc.retry_failed_every_minutes * 60
        last = self.db.kv_get_float(f"last_reply_retry:{self.account}", 0.0)
        if last and (ts - last) < interval:
            return 0
        self.db.kv_set(f"last_reply_retry:{self.account}", ts)

        rows = self.db.list_failed_replies_for_retry(self.account, rc.retry_failed_lookback_hours, now_ts=ts)
        requeued = 0
        for row in rows:
            try:
                meta = json.loads(row.get("meta") or "{}")
            except Exception:
                meta = {}
            if str(meta.get("channel") or "") == "outbound_discovery":
                continue
            retries = int(meta.get("retries", 0))
            if retries >= rc.max_retries:
                continue
            meta["retries"] = retries + 1
            self.db.update_post(
                int(row["id"]),
                status="scheduled",
                scheduled_at=ts + self._random_jitter(),
                meta=meta,
                note=f"auto-retry #{retries + 1}",
            )
            self.db.log_event(
                self.account,
                f"失败回复自动重排 #{row['id']}（第 {retries + 1} 次）",
                category="reply",
            )
            requeued += 1
        return requeued
