from __future__ import annotations

import json
import random
import re
import time
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from xop.ai import ContentGenerator
from xop.analytics import AnalyticsEngine
from xop.config import AppConfig
from xop.db import Database
from xop.publisher import DiscoveryCandidate, Publisher


ICEBREAKER_KEYWORDS = (
    "#蓝v互关",
    "蓝v互关",
    "#互关",
    "蓝v报到",
    "交朋友",
    "交个朋友",
    "扩扩圈",
    "扩圈",
    "同频",
    "follow4follow",
    "f4f",
)


def detect_outbound_reply_style(post_text: str) -> str:
    low = (post_text or "").lower()
    if any(k in low for k in ICEBREAKER_KEYWORDS):
        return "icebreaker"
    return "insight"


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


def is_within_active_hours(active_hours: str, tz_name: str, now_ts: float | None = None) -> bool:
    """Checks HH:MM-HH:MM window in configured timezone (supports overnight spans)."""
    spec = (active_hours or "").strip()
    if not spec or "-" not in spec:
        return True
    try:
        start_s, end_s = spec.split("-", 1)
        sh, sm = (int(x) for x in start_s.strip().split(":"))
        eh, em = (int(x) for x in end_s.strip().split(":"))
        tz = ZoneInfo(tz_name)
        dt = datetime.fromtimestamp(now_ts if now_ts is not None else time.time(), tz=tz)
        cur = dt.hour * 60 + dt.minute
        start = sh * 60 + sm
        end = eh * 60 + em
        if start <= end:
            return start <= cur <= end
        return cur >= start or cur <= end
    except Exception:
        return True


HANDLE_VALID_RE = re.compile(r"^[A-Za-z0-9_]{1,20}$")
X_URL_HANDLE_RE = re.compile(r"(?:x\.com|twitter\.com)/([A-Za-z0-9_]{1,20})(?:[/?#]|$)", re.IGNORECASE)


def parse_seed_handles(raw: str | list[str]) -> list[str]:
    tokens = raw if isinstance(raw, list) else re.split(r"[\s,，;；]+", str(raw or "").strip())
    out: list[str] = []
    seen: set[str] = set()
    for t in tokens:
        s = (t or "").strip()
        if not s:
            continue
        m = X_URL_HANDLE_RE.search(s)
        if m:
            s = m.group(1)
        s = s.lstrip("@")
        if HANDLE_VALID_RE.match(s) and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


class DiscoveryEngine:
    """Risk-first outbound discovery engine gated by followers_count < max_followers_gate."""

    def __init__(
        self,
        cfg: AppConfig,
        db: Database,
        ai: ContentGenerator,
        publisher: Publisher,
        analytics: AnalyticsEngine,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.ai = ai
        self.publisher = publisher
        self.analytics = analytics
        self._rng = random.Random()

    @property
    def account(self) -> str:
        return self.cfg.normalized_account

    def is_manually_disabled(self) -> bool:
        return self.db.kv_get(f"discovery_manual_off:{self.account}", "0") == "1"

    def set_manually_disabled(self, disabled: bool) -> None:
        self.db.kv_set(f"discovery_manual_off:{self.account}", "1" if disabled else "0")

    def circuit_open_until(self) -> float:
        return self.db.kv_get_float(f"discovery_pause_until:{self.account}", 0.0)

    def reset_circuit_breaker(self) -> None:
        self.db.kv_set(f"discovery_pause_until:{self.account}", 0.0)
        self.db.kv_set(f"discovery_fail_streak:{self.account}", 0)

    def _seeds_kv_key(self) -> str:
        return f"discovery_seed_accounts:{self.account}"

    def get_seed_accounts(self) -> list[str]:
        raw = self.db.kv_get(self._seeds_kv_key(), None)
        if raw is not None:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return parse_seed_handles(parsed)
            except Exception:
                pass
        return parse_seed_handles(self.cfg.discovery.seed_accounts)

    def _save_seed_accounts(self, handles: list[str]) -> list[str]:
        cleaned = parse_seed_handles(handles)
        self.db.kv_set(self._seeds_kv_key(), json.dumps(cleaned, ensure_ascii=False))
        return cleaned

    def add_seed_accounts(self, raw_handles: str | list[str]) -> tuple[list[str], list[str]]:
        current = self.get_seed_accounts()
        existing_low = {h.lower() for h in current}
        incoming = parse_seed_handles(raw_handles)
        added: list[str] = []
        for h in incoming:
            if h.lower() == self.account.lower() or h.lower() in existing_low:
                continue
            current.append(h)
            existing_low.add(h.lower())
            added.append(h)
        saved = self._save_seed_accounts(current)
        return saved, added

    def remove_seed_account(self, handle: str) -> tuple[list[str], bool]:
        target = handle.strip().lstrip("@").lower()
        current = self.get_seed_accounts()
        filtered = [h for h in current if h.lower() != target]
        removed = len(filtered) != len(current)
        if removed:
            self._save_seed_accounts(filtered)
        return filtered, removed

    def status(self, now_ts: float | None = None) -> dict[str, Any]:
        ts = now_ts if now_ts is not None else time.time()
        dc = self.cfg.discovery
        gate = self.analytics.compute_gate_status(now_ts=ts)
        pause_until = self.circuit_open_until()
        circuit_open = ts < pause_until
        manual_off = self.is_manually_disabled()
        in_hours = is_within_active_hours(dc.active_hours, self.cfg.timezone, ts)
        used_posted = self.db.count_posts_by_channel_today(
            self.account, "outbound_discovery", ("posted",), now_ts=ts
        )
        used_dry = self.db.count_posts_by_channel_today(
            self.account, "outbound_discovery", ("dry_run",), now_ts=ts
        )
        used_queued = self.db.count_posts_by_channel_today(
            self.account,
            "outbound_discovery",
            ("scheduled", "approved", "posting"),
            now_ts=ts,
        )
        drafts = self.db.list_discovery_drafts(self.account, limit=30)
        last_out = self.db.kv_get_float(f"last_outbound:{self.account}", 0.0)
        cooldown_left = max(0, int(dc.min_interval_seconds - (ts - last_out))) if last_out else 0
        seeds = self.get_seed_accounts()
        active = bool(
            dc.enabled
            and not manual_off
            and not circuit_open
            and gate["allowed"]
            and in_hours
            and bool(seeds)
        )
        return {
            "enabled": dc.enabled,
            "manual_off": manual_off,
            "active": active,
            "require_approval": dc.require_approval,
            "active_hours": dc.active_hours,
            "in_active_hours": in_hours,
            "circuit_open": circuit_open,
            "pause_until": pause_until,
            "fail_streak": self.db.kv_get_int(f"discovery_fail_streak:{self.account}", 0),
            "cooldown_left_seconds": cooldown_left,
            "min_interval_seconds": dc.min_interval_seconds,
            "max_per_day": dc.max_per_day,
            "used_posted_today": used_posted,
            "used_dry_run_today": used_dry,
            "used_queued_today": used_queued,
            "draft_count": len(drafts),
            "drafts": drafts,
            "seed_accounts": seeds,
            "gate": gate,
            "last_scan_at": self.db.kv_get_float(f"last_discovery_scan:{self.account}", 0.0),
        }

    def _contains_any(self, text: str, phrases: list[str]) -> str | None:
        low = (text or "").lower()
        for p in phrases:
            k = (p or "").strip().lower()
            if k and k in low:
                return p
        return None

    def validate_candidate(
        self, cand: DiscoveryCandidate, *, now_ts: float
    ) -> tuple[bool, str]:
        dc = self.cfg.discovery
        author = cand.author.strip().lstrip("@")
        author_low = author.lower()
        if not author or author_low == self.account.lower():
            return False, "self_or_empty"
        if author_low in {a.strip().lstrip("@").lower() for a in dc.skip_authors}:
            return False, "skip_author"
        if dc.verified_only and not cand.is_verified:
            return False, "not_verified"
        if not cand.source_id or self.db.has_source(self.account, cand.source_id):
            return False, "duplicate"
        if len("".join((cand.text or "").split())) < 10:
            return False, "too_short"
        if self._contains_any(cand.text, dc.spam_keywords):
            return False, "spam_keyword"
        if cand.likes < dc.min_likes:
            return False, "low_likes"
        if dc.min_views > 0 and cand.views < dc.min_views:
            return False, "low_views"
        post_ts = _parse_iso_ts(cand.timestamp_iso)
        if post_ts and (now_ts - post_ts) > dc.max_post_age_hours * 3600.0:
            return False, "too_old"
        last_for_author = self.db.last_outbound_time_for_author(self.account, author)
        if last_for_author and (now_ts - last_for_author) < dc.author_cooldown_hours * 3600.0:
            return False, "author_cooldown"
        return True, "ok"

    def validate_reply_text(self, text: str) -> tuple[bool, str]:
        cleaned = (text or "").strip()
        if len(cleaned) < 12:
            return False, "reply_too_short"
        hit = self._contains_any(cleaned, self.cfg.discovery.forbidden_reply_phrases)
        if hit:
            return False, f"forbidden_phrase:{hit}"
        return True, "ok"

    def _pick_seed_batch(self) -> list[str]:
        dc = self.cfg.discovery
        seeds = self.get_seed_accounts()
        if not seeds:
            return []
        batch_size = max(1, min(len(seeds), dc.accounts_per_scan))
        cursor = self.db.kv_get_int(f"discovery_seed_cursor:{self.account}", 0)
        picked = [seeds[(cursor + i) % len(seeds)] for i in range(batch_size)]
        self.db.kv_set(f"discovery_seed_cursor:{self.account}", (cursor + batch_size) % len(seeds))
        return picked

    async def maybe_scan(
        self, *, force: bool = False, now_ts: float | None = None
    ) -> dict[str, Any]:
        ts = now_ts if now_ts is not None else time.time()
        dc = self.cfg.discovery
        if not dc.enabled or self.is_manually_disabled():
            return {"ok": False, "reason": "disabled", "enqueued": 0}
        if not self.account:
            return {"ok": False, "reason": "no_account", "enqueued": 0}
        if ts < self.circuit_open_until():
            return {"ok": False, "reason": "circuit_open", "enqueued": 0}

        gate = self.analytics.compute_gate_status(now_ts=ts)
        if not gate["allowed"]:
            return {"ok": False, "reason": gate["reason"], "message": gate["message"], "enqueued": 0}

        if not force and not is_within_active_hours(dc.active_hours, self.cfg.timezone, ts):
            return {"ok": False, "reason": "outside_active_hours", "enqueued": 0}

        interval = max(300.0, dc.scan_every_minutes * 60.0)
        last = self.db.kv_get_float(f"last_discovery_scan:{self.account}", 0.0)
        if not force and last and (ts - last) < interval:
            return {"ok": True, "reason": "cooldown", "enqueued": 0}

        seeds = self._pick_seed_batch()
        if not seeds:
            return {"ok": False, "reason": "no_seed_accounts", "enqueued": 0}

        # Check remaining budget (drafts capped at 2x max_per_day to avoid backlog)
        committed_statuses = ("scheduled", "approved", "posting", "posted", "dry_run")
        used_committed = self.db.count_posts_by_channel_today(
            self.account, "outbound_discovery", committed_statuses, now_ts=ts
        )
        existing_drafts = len(self.db.list_discovery_drafts(self.account, limit=50))
        if dc.require_approval:
            if existing_drafts >= dc.max_per_day * 2:
                return {"ok": True, "reason": "draft_cap_reached", "enqueued": 0}
        elif used_committed >= dc.max_per_day:
            return {"ok": True, "reason": "daily_cap_reached", "enqueued": 0}

        self.db.kv_set(f"last_discovery_scan:{self.account}", ts)
        try:
            has_auth = await self.publisher.session.has_auth_token()
        except Exception:
            return {"ok": False, "reason": "browser_unavailable", "enqueued": 0}
        if not has_auth:
            return {"ok": False, "reason": "missing_auth", "enqueued": 0}

        recent_replies = self.db.recent_texts(self.account, "reply", hours=72, limit=20)
        scanned = 0
        enqueued = 0

        for seed in seeds:
            if dc.require_approval and (existing_drafts + enqueued) >= dc.max_per_day * 2:
                break
            if not dc.require_approval and (used_committed + enqueued) >= dc.max_per_day:
                break

            cands, challenge, err = await self.publisher.scan_author_recent_posts(seed, max_posts=5)
            scanned += 1
            if challenge:
                self.db.set_paused(True)
                self.db.log_event(
                    self.account,
                    f"主动获客扫描出现登录/验证挑战，已自动暂停：{err}",
                    level="error",
                    category="security",
                )
                return {"ok": False, "reason": "challenge", "error": err, "enqueued": enqueued}
            if err:
                self.db.log_event(
                    self.account,
                    f"主动获客扫描 @{seed} 失败：{err}",
                    level="warn",
                    category="discovery",
                )
                continue

            for cand in cands:
                ok_c, _ = self.validate_candidate(cand, now_ts=ts)
                if not ok_c:
                    continue
                reply_style = detect_outbound_reply_style(cand.text)
                reply_text, src = await self.ai.generate_outbound_reply(
                    target_post=cand.text,
                    author=cand.author,
                    recent_texts=recent_replies,
                    reply_style=reply_style,
                )
                ok_r, r_reason = self.validate_reply_text(reply_text)
                if not ok_r:
                    if reply_text:
                        self.db.log_event(
                            self.account,
                            f"主动评论被风控红线拦截（@{cand.author}）：{r_reason}",
                            level="warn",
                            category="discovery",
                        )
                    continue

                status = "draft" if dc.require_approval else "scheduled"
                jitter = self._rng.uniform(
                    self.cfg.rate_limit.jitter_min_seconds,
                    max(self.cfg.rate_limit.jitter_min_seconds, self.cfg.rate_limit.jitter_max_seconds),
                )
                sched_at = ts + jitter + (enqueued * dc.min_interval_seconds)
                pid = self.db.insert_post(
                    account=self.account,
                    kind="reply",
                    text=reply_text,
                    status=status,
                    scheduled_at=sched_at,
                    target_url=cand.url,
                    target_user=cand.author,
                    source_id=cand.source_id,
                    meta={
                        "channel": "outbound_discovery",
                        "reply_style": reply_style,
                        "generator": src,
                        "target_excerpt": cand.text[:160],
                        "target_likes": cand.likes,
                        "target_views": cand.views,
                        "verified": cand.is_verified,
                        "retries": 0,
                    },
                    note=f"[主动获客] @{cand.author} ({'待人工审核' if dc.require_approval else '自动排期'})",
                )
                if pid:
                    enqueued += 1
                    recent_replies.insert(0, reply_text)
                    self.db.log_event(
                        self.account,
                        f"主动获客已{'生成草稿' if dc.require_approval else '排期'} #{pid} → @{cand.author}（赞 {cand.likes}）",
                        category="discovery",
                        detail=f"原帖：{cand.text[:90]} | 评论：{reply_text[:110]}",
                    )
                    # At most 1 candidate per seed author per scan to stay natural
                    break

        self.db.log_event(
            self.account,
            f"主动获客轮询完成：访问 {scanned} 个种子蓝V，新增 {enqueued} 条{'草稿' if dc.require_approval else '排期'}",
            category="discovery",
        )
        return {"ok": True, "scanned": scanned, "enqueued": enqueued}
