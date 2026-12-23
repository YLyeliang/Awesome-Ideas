from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from xop.ai import ContentGenerator
from xop.autopost import Autoposter
from xop.browser import is_allowed_cookie_domain
from xop.config import load_config
from xop.content import classify_comment, sanitize_post, sanitize_reply
from xop.db import Database
from xop.engage import EngageEngine, NOTIF_REASON_PREFIX
from xop.import_cookies import load_and_filter_cookies
from xop.publisher import ActionResult, FollowerEvent, ReplyEvent
from xop.scheduler import Scheduler
from xop.service import Operator
from xop.web import create_web_app


class FakeSession:
    def __init__(self, handle: str | None = "myhandle", auth: bool = True) -> None:
        self.handle = handle
        self.auth = auth

    async def read_handle(self, force: bool = False) -> str | None:
        return self.handle

    async def has_auth_token(self) -> bool:
        return self.auth

    async def health(self) -> dict:
        return {
            "cdp_url": "http://127.0.0.1:46360",
            "connected": True,
            "has_auth_token": self.auth,
            "actual_handle": self.handle,
            "account_match": self.handle == "myhandle",
        }


class XopCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.cfg_path = self.tmp_path / "config.me.yaml"
        self.cfg_path.write_text(
            "account: myhandle\ndry_run: true\nai:\n  provider: template\n",
            encoding="utf-8",
        )
        self.cfg = load_config(self.cfg_path)
        self.db = Database(self.tmp_path / "operator.db", tz_name=self.cfg.timezone)
        self.session = FakeSession("myhandle")
        self.publisher = AsyncMock()
        self.ai = ContentGenerator(self.cfg)
        self.op = Operator(self.cfg, self.db, self.session, self.publisher)
        self.autoposter = Autoposter(self.cfg, self.db, self.ai, self.op)
        self.engage = EngageEngine(self.cfg, self.db, self.ai, self.publisher, self.op)

    def tearDown(self) -> None:
        self.autoposter.library.close()
        self.db.close()
        self.tmp.cleanup()

    def test_cookie_domain_filter_and_auth_token(self) -> None:
        self.assertTrue(is_allowed_cookie_domain(".x.com"))
        self.assertTrue(is_allowed_cookie_domain("x.com"))
        self.assertTrue(is_allowed_cookie_domain("twitter.com"))
        self.assertFalse(is_allowed_cookie_domain("evil-x.com"))
        self.assertFalse(is_allowed_cookie_domain("google.com"))

        cfile = self.tmp_path / "cookies.json"
        cfile.write_text(
            json.dumps(
                [
                    {"name": "auth_token", "value": "secret1", "domain": ".x.com", "sameSite": "no_restriction"},
                    {"name": "ct0", "value": "secret2", "domain": ".x.com", "sameSite": "lax"},
                    {"name": "other", "value": "nope", "domain": ".example.com"},
                ]
            ),
            encoding="utf-8",
        )
        cookies, names = load_and_filter_cookies(cfile)
        self.assertEqual(names, ["auth_token", "ct0"])
        self.assertEqual(cookies[0]["sameSite"], "None")
        self.assertEqual(cookies[1]["sameSite"], "Lax")

    def test_sanitize_post_and_reply(self) -> None:
        p = sanitize_post(
            '"**美股财报观察**\n- 看看现金流 https://spam.test @someone [Reuters](https://reuters.com)\n利润率更关键\n#美股 #AI科技"',
            [],
            max_chars=200,
        )
        self.assertNotIn("https://", p)
        self.assertNotIn("@someone", p)
        self.assertNotIn("**", p)
        self.assertNotIn("#", p)
        self.assertIn("Reuters", p)

        p_tags = sanitize_post("英伟达指引温和增长\n#旧标签", ["#美股", "#纳指"], max_chars=200)
        self.assertIn("#美股", p_tags)
        self.assertNotIn("#旧标签", p_tags)

        r = sanitize_reply("感谢分享 @alice https://x.com/test #tag\n第二行", max_chars=90)
        self.assertNotIn("@alice", r)
        self.assertNotIn("https://", r)
        self.assertNotIn("#tag", r)
        self.assertNotIn("\n", r)
        self.assertEqual(classify_comment("请问怎么看估值？"), "question")

    def test_news_brief_and_rss_and_codex_search_flag(self) -> None:
        from xop.news import load_latest_investcool_brief, parse_rss_xml

        bdir = self.tmp_path / "daily"
        bdir.mkdir()
        (bdir / "2026-12-21.md").write_text(
            "---\ntitle: '纳指每日锦报 - 2026-12-21：反弹延续'\ndescription: '纳指反弹，美光承压。'\n---\n\n"
            "## 📊 核心数据\n纳指涨1.2% [Reuters](https://example.com)\n\n"
            "## 📎 参考信源\n- [某来源](https://example.com)\n",
            encoding="utf-8",
        )
        d, t, ex = load_latest_investcool_brief(bdir, max_age_hours=36)
        self.assertEqual(d, "2026-12-21")
        self.assertIn("反弹延续", t)
        self.assertIn("Reuters", ex)
        self.assertNotIn("https://", ex)
        self.assertNotIn("参考信源", ex)

        rss = """<?xml version="1.0"?><rss><channel><item><title>Nasdaq climbs on AI chips</title><pubDate>Mon, 21 Dec 2026 15:00:00 GMT</pubDate></item></channel></rss>"""
        items = parse_rss_xml(rss, "Yahoo Finance", limit=5)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "Nasdaq climbs on AI chips")

        cmd = self.ai._build_codex_cmd(workdir=self.tmp_path, out_path="/tmp/o.txt", enable_search=True)
        self.assertLess(cmd.index("--search"), cmd.index("exec"))

    def test_autopost_single_window_unique(self) -> None:
        now = time.time()
        pid1 = asyncio.run(self.autoposter.maybe_schedule(now_ts=now))
        pid2 = asyncio.run(self.autoposter.maybe_schedule(now_ts=now + 30))
        self.assertIsNotNone(pid1)
        self.assertIsNone(pid2)

    def test_dry_run_and_wrong_account_guard(self) -> None:
        pid = self.db.insert_post(
            account="myhandle", kind="post", text="测试内容", status="scheduled", scheduled_at=0
        )
        ok, msg = asyncio.run(self.op.publish_post(pid))
        self.assertTrue(ok)
        self.assertEqual(msg, "dry_run")
        self.assertEqual(self.db.get_post(pid)["status"], "dry_run")
        self.publisher.post_tweet.assert_not_called()

        # Switch to live mode with mismatched handle -> must refuse
        self.cfg.dry_run = False
        self.session.handle = "other_account"
        pid2 = self.db.insert_post(
            account="myhandle", kind="post", text="测试内容2", status="scheduled", scheduled_at=0
        )
        ok2, msg2 = asyncio.run(self.op.publish_post(pid2, now_ts=time.time() + 500))
        self.assertFalse(ok2)
        self.assertIn("拒绝", msg2)
        self.publisher.post_tweet.assert_not_called()

    def test_hard_guard_new_followers_only(self) -> None:
        # Insert non-notification row directly; follow_one must refuse it
        fid = self.db.enqueue_follow(
            account="myhandle", username="oldfan", reason="粉丝页扫描", due_at=0
        )
        row = self.db.get_follow("myhandle", "oldfan")
        ok = asyncio.run(self.engage.follow_one(row, now_ts=time.time()))
        self.assertFalse(ok)
        self.assertEqual(self.db.get_follow("myhandle", "oldfan")["status"], "skipped")

        # Notification source passes guard (dry_run)
        fid2 = self.engage.enqueue_follower(FollowerEvent(username="newfan", reason="followed you"))
        self.assertIsNotNone(fid2)
        row2 = self.db.get_follow("myhandle", "newfan")
        self.assertTrue(row2["reason"].startswith(NOTIF_REASON_PREFIX))
        ok2 = asyncio.run(self.engage.follow_one(row2, now_ts=time.time() + 100))
        self.assertTrue(ok2)
        self.assertEqual(self.db.get_follow("myhandle", "newfan")["status"], "dry_run")

    def test_reply_filters_and_per_user_cap(self) -> None:
        # Spam keyword filtered
        p_spam = asyncio.run(
            self.engage.enqueue_reply(
                ReplyEvent(source_id="1", target_user="alice", target_url="https://x.com/alice/status/1", comment_text="加微信领空投")
            )
        )
        self.assertIsNone(p_spam)
        # Grok filtered
        p_grok = asyncio.run(
            self.engage.enqueue_reply(
                ReplyEvent(source_id="2", target_user="grok", target_url="https://x.com/grok/status/2", comment_text="很好的分析")
            )
        )
        self.assertIsNone(p_grok)
        # Valid 2 replies allowed, 3rd blocked by per-user daily cap (2)
        p1 = asyncio.run(
            self.engage.enqueue_reply(
                ReplyEvent(source_id="10", target_user="bob", target_url="https://x.com/bob/status/10", comment_text="请问估值怎么看？")
            )
        )
        p2 = asyncio.run(
            self.engage.enqueue_reply(
                ReplyEvent(source_id="11", target_user="bob", target_url="https://x.com/bob/status/11", comment_text="谢谢回复很受启发")
            )
        )
        p3 = asyncio.run(
            self.engage.enqueue_reply(
                ReplyEvent(source_id="12", target_user="bob", target_url="https://x.com/bob/status/12", comment_text="再来一条讨论")
            )
        )
        self.assertIsNotNone(p1)
        self.assertIsNotNone(p2)
        self.assertIsNone(p3)

    def test_daily_follow_stop_halts_posting(self) -> None:
        self.cfg.follow.daily_total_stop = 2
        for u in ("u1", "u2"):
            fid = self.db.enqueue_follow(account="myhandle", username=u, reason="通知：followed you", due_at=0)
            self.db.update_follow(fid, status="followed", followed_at=time.time())
        self.assertTrue(self.op.is_daily_follow_stopped())
        pid = self.db.insert_post(
            account="myhandle", kind="post", text="should skip", status="scheduled", scheduled_at=0
        )
        ok, _ = asyncio.run(self.op.publish_post(pid))
        self.assertFalse(ok)
        self.assertEqual(self.db.get_post(pid)["status"], "skipped")

    def test_web_auth_and_routes(self) -> None:
        sec_dir = self.tmp_path / ".secrets"
        sec_dir.mkdir()
        (sec_dir / "web_token").write_text("tok-secret-123", encoding="utf-8")
        scheduler = Scheduler(self.cfg, self.db, self.op, self.autoposter, self.engage)
        app = create_web_app(
            self.cfg,
            self.db,
            scheduler,
            templates_dir=Path(__file__).resolve().parent.parent / "templates",
        )
        client = TestClient(app)
        self.assertEqual(client.get("/healthz").status_code, 200)
        self.assertEqual(client.get("/xop/").status_code, 401)
        self.assertEqual(client.get("/xop/api/status").status_code, 401)

        r = client.get("/xop/?token=tok-secret-123")
        self.assertEqual(r.status_code, 200)
        self.assertIn("X 自动化运营看板", r.text)

        st = client.get("/xop/api/status")
        self.assertEqual(st.status_code, 200)
        self.assertEqual(st.json()["account"], "myhandle")

        pr = client.post("/xop/api/pause", json={"paused": True})
        self.assertEqual(pr.status_code, 200)
        self.assertTrue(pr.json()["paused"])

        # Preview must NOT insert into posts table
        before_cnt = len(self.db.list_posts("myhandle", limit=50))
        pv = client.post("/xop/api/preview-post", json={"avoid_texts": []})
        self.assertEqual(pv.status_code, 200)
        self.assertTrue(pv.json()["ok"])
        self.assertIn("text", pv.json())
        self.assertEqual(len(self.db.list_posts("myhandle", limit=50)), before_cnt)

        # Manual enqueue from preview DOES insert as approved
        eq = client.post("/xop/api/enqueue-post", json={"text": pv.json()["text"], "source": "preview-test"})
        self.assertEqual(eq.status_code, 200)
        self.assertTrue(eq.json()["ok"])
        self.assertEqual(len(self.db.list_posts("myhandle", limit=50)), before_cnt + 1)

        # Copy library APIs
        lib = client.get("/xop/api/library")
        self.assertEqual(lib.status_code, 200)
        slugs = [c["slug"] for c in lib.json()["categories"]]
        self.assertIn("market_brief", slugs)
        self.assertIn("community_growth", slugs)

        add = client.post("/xop/api/library/items", json={"category_slug": "community_growth", "text": "蓝V互关测试文案 #忽略"})
        self.assertEqual(add.status_code, 200)
        self.assertNotIn("#", add.json()["text"])
        item_id = add.json()["id"]
        self.assertEqual(client.delete(f"/xop/api/library/items/{item_id}").status_code, 200)

    def test_copy_library_min_max_quota_for_growth(self) -> None:
        lib = self.autoposter.library
        # When remaining_windows_today == 1 and community_growth hasn't posted yet, min_per_day=1 guarantees selection
        chosen = lib.select_category(remaining_windows_today=1)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["slug"], "community_growth")

        # After 1 community_growth post today, max_per_day=1 blocks it from being picked again
        pid = self.db.insert_post(
            account="myhandle",
            kind="post",
            text="蓝V互关一条",
            status="posted",
            scheduled_at=time.time(),
            meta={"category_slug": "community_growth", "category_name": "蓝V互关增长"},
        )
        self.db.update_post(pid, posted_at=time.time())
        for _ in range(10):
            nxt = lib.select_category(remaining_windows_today=1)
            self.assertIsNotNone(nxt)
            self.assertNotEqual(nxt["slug"], "community_growth")

        # Preview with explicit category_slug must NOT increment use_count, and community_growth carries hashtags
        items_before = lib.list_items("community_growth")
        pv = asyncio.run(lib.generate_for_category(recent_texts=[], explicit_slug="community_growth", commit_usage=False))
        self.assertEqual(pv["category_slug"], "community_growth")
        self.assertIn("#蓝V互关", pv["text"])
        items_after = lib.list_items("community_growth")
        self.assertEqual(sum(i["use_count"] for i in items_before), sum(i["use_count"] for i in items_after))

        # Discipline note keeps zero hashtags
        pv_disc = asyncio.run(lib.generate_for_category(recent_texts=[], explicit_slug="discipline_note", commit_usage=False))
        self.assertNotIn("#", pv_disc["text"])

        # Extension hook for Phase 2 performance weights works independently
        self.assertEqual(lib.apply_performance_weights({"qa_prompt": 25}), 1)
        self.assertEqual(lib.get_category("qa_prompt")["weight"], 25)

        # agy command construction checks
        agy_cmd = self.ai._build_agy_cmd(prompt="hello", timeout=60)
        self.assertIn("--model", agy_cmd)
        self.assertIn("gemini-helium-medium", agy_cmd)
        self.assertIn("--sandbox", agy_cmd)
        self.assertIn("--no-server", agy_cmd)
        self.assertIn("--print=hello", agy_cmd)

    def test_copy_library_legacy_migration_readonly(self) -> None:
        import sqlite3
        from xop.copy_library import CopyLibraryStore

        legacy_path = self.tmp_path / "legacy_operator.db"
        conn = sqlite3.connect(str(legacy_path))
        conn.executescript(
            """
            CREATE TABLE copy_categories (
                slug TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                mode TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, weight INTEGER NOT NULL DEFAULT 10,
                min_per_day INTEGER NOT NULL DEFAULT 0, max_per_day INTEGER NOT NULL DEFAULT 0,
                hashtags TEXT NOT NULL DEFAULT '', prompt_hint TEXT NOT NULL DEFAULT '',
                sort_order INTEGER NOT NULL DEFAULT 100, updated_at REAL NOT NULL
            );
            CREATE TABLE copy_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT, category_slug TEXT NOT NULL,
                text TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, use_count INTEGER NOT NULL DEFAULT 0,
                last_used_at REAL, created_at REAL NOT NULL
            );
            CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL);
            INSERT INTO copy_categories VALUES ('custom_cat', '自定义', 'desc', 'library', 1, 33, 0, 2, '#测试', '', 1, 1000.0);
            INSERT INTO copy_items VALUES (7, 'custom_cat', '迁移保留的一条文案', 1, 4, 1001.0, 999.0);
            INSERT INTO kv VALUES ('autopost_selection_mode:myhandle', 'round_robin', 1000.0);
            """
        )
        conn.commit()
        conn.close()

        new_db_path = self.tmp_path / "standalone_copy_library.db"
        store = CopyLibraryStore(new_db_path, legacy_db_path=legacy_path)
        try:
            self.assertTrue(store.migrated_from_legacy)
            self.assertEqual(store.migration_summary, {"categories": 1, "items": 1, "meta_keys": 1})
            cat = store.get_category("custom_cat")
            self.assertIsNotNone(cat)
            self.assertEqual(cat["hashtags"], "#测试")
            items = store.list_copy_items("custom_cat")
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["id"], 7)
            self.assertEqual(items[0]["use_count"], 4)
            self.assertEqual(store.get_meta("autopost_selection_mode:myhandle"), "round_robin")
        finally:
            store.close()

        # Legacy operator.db stays intact as read-only backup
        chk = sqlite3.connect(str(legacy_path))
        self.assertEqual(chk.execute("SELECT COUNT(*) FROM copy_items").fetchone()[0], 1)
        chk.close()

    def test_analytics_snapshots_and_channel_attribution(self) -> None:
        from xop.publisher import parse_compact_count

        self.assertEqual(parse_compact_count("1.2K"), 1200)
        self.assertEqual(parse_compact_count("3.5万"), 35000)
        self.assertEqual(parse_compact_count("1,234 Views"), 1234)
        self.assertIsNone(parse_compact_count("no number"))

        now = time.time()
        self.db.record_account_snapshot(account="myhandle", followers_count=120, following_count=80, posts_count=10, captured_at=now - 30 * 3600)
        self.db.record_account_snapshot(account="myhandle", followers_count=145, following_count=85, posts_count=14, captured_at=now)
        self.assertEqual(self.db.follower_delta("myhandle", 24.0, now_ts=now), 25)
        self.assertEqual(self.db.follower_delta("myhandle", 48.0, now_ts=now), 25)

        pid = self.db.insert_post(
            account="myhandle", kind="post", text="纳指复盘", status="posted",
            scheduled_at=now - 3600, meta={"category_slug": "market_brief", "category_name": "实时市场锦报"},
        )
        self.db.update_post(pid, posted_at=now - 3600, tweet_id="9001")
        self.db.record_post_metric(
            account="myhandle", post_id=pid, tweet_id="9001", channel="autopost",
            category_slug="market_brief", views=1000, likes=30, replies=8, reposts=4, bookmarks=12, captured_at=now,
        )
        summary = self.db.analytics_summary("myhandle", days=14, now_ts=now)
        self.assertEqual(summary["followers_count"], 145)
        self.assertEqual(summary["tracked_posts"], 1)
        self.assertEqual(summary["by_channel"][0]["key"], "autopost")
        self.assertEqual(summary["by_channel"][0]["engagement_rate"], 5.4)

    def test_discovery_gate_approval_and_risk_guards(self) -> None:
        from xop.analytics import AnalyticsEngine
        from xop.discovery import DiscoveryEngine, detect_outbound_reply_style, is_within_active_hours
        from xop.publisher import DiscoveryCandidate

        self.assertEqual(detect_outbound_reply_style("蓝V报个到，#蓝V互关 一起交流AI和美股"), "icebreaker")
        self.assertEqual(detect_outbound_reply_style("纳指100跌破关键均线，看今晚美债拍卖"), "insight")

        now = time.time()
        ana = AnalyticsEngine(self.cfg, self.db, self.publisher)
        disc = DiscoveryEngine(self.cfg, self.db, self.ai, self.publisher, ana)

        # Fail-closed when no snapshot exists
        g0 = ana.compute_gate_status(now_ts=now)
        self.assertFalse(g0["allowed"])
        self.assertEqual(g0["reason"], "no_snapshot")

        # Stale snapshot (> 24h) stays closed
        self.db.record_account_snapshot(account="myhandle", followers_count=200, captured_at=now - 30 * 3600)
        self.assertFalse(ana.compute_gate_status(now_ts=now)["allowed"])

        # Recent snapshot < 1000 opens cold-start gate
        self.db.record_account_snapshot(account="myhandle", followers_count=320, captured_at=now - 60)
        self.assertTrue(ana.compute_gate_status(now_ts=now)["allowed"])

        # Candidate validation & forbidden phrase check
        ok_c, _ = disc.validate_candidate(
            DiscoveryCandidate(source_id="501", author="blue_v", url="https://x.com/blue_v/status/501", text="纳指本周波动放大，主要看美债收益率", is_verified=True, likes=25),
            now_ts=now,
        )
        self.assertTrue(ok_c)
        ok_unv, why_unv = disc.validate_candidate(
            DiscoveryCandidate(source_id="502", author="nov", url="https://x.com/nov/status/502", text="纳指本周波动放大，主要看美债收益率", is_verified=False, likes=25),
            now_ts=now,
        )
        self.assertFalse(ok_unv)
        self.assertEqual(why_unv, "not_verified")
        self.assertFalse(disc.validate_reply_text("写得很好，蓝V互关交个朋友吧")[0])
        self.assertTrue(disc.validate_reply_text("补充一点，这次云厂资本开支指引上调幅度超出预期，可以继续盯下季度折旧压力")[0])

        # Outbound draft approve -> dry_run publish with independent cooldown and breaker
        pid = self.db.insert_post(
            account="myhandle", kind="reply", text="补充一个数据观察点，自由现金流比利润表标题更有参考意义",
            status="draft", target_url="https://x.com/blue_v/status/501", target_user="blue_v", source_id="501",
            meta={"channel": "outbound_discovery"},
        )
        self.assertEqual(len(self.db.list_discovery_drafts("myhandle")), 1)
        self.assertTrue(self.db.approve_draft_post("myhandle", pid, scheduled_at=now - 1))
        ok_pub, msg_pub = asyncio.run(self.op.publish_post(pid, now_ts=now))
        self.assertTrue(ok_pub)
        self.assertEqual(msg_pub, "dry_run")

        # Author 72h cooldown blocks re-commenting same author
        ok_cd, why_cd = disc.validate_candidate(
            DiscoveryCandidate(source_id="503", author="blue_v", url="https://x.com/blue_v/status/503", text="半导体设备订单继续观察", is_verified=True, likes=30),
            now_ts=now + 60,
        )
        self.assertFalse(ok_cd)
        self.assertEqual(why_cd, "author_cooldown")

        # Reached 1000 followers automatically closes gate and skips queued outbound posts
        self.db.record_account_snapshot(account="myhandle", followers_count=1000, captured_at=now + 10)
        self.assertFalse(ana.compute_gate_status(now_ts=now + 20)["allowed"])
        pid2 = self.db.insert_post(
            account="myhandle", kind="reply", text="应被门控跳过的主动评论",
            status="approved", target_url="https://x.com/other/status/601", target_user="other", source_id="601",
            meta={"channel": "outbound_discovery"},
        )
        ok2, _ = asyncio.run(self.op.publish_post(pid2, now_ts=now + 3600))
        self.assertFalse(ok2)
        self.assertEqual(self.db.get_post(pid2)["status"], "skipped")

        # Outbound circuit breaker isolates discovery without pausing global scheduler
        self.op._trip_discovery_circuit(now, "rate limited")
        self.assertFalse(self.db.is_paused())
        self.assertFalse(self.op._is_discovery_gate_open(now + 60)[0])
        self.assertTrue(is_within_active_hours("00:00-23:59", "Asia/Shanghai", now))
        self.assertFalse(is_within_active_hours("08:30-23:30", "Asia/Shanghai", 1766343600.0))  # 03:00 CST

        # Seed accounts dashboard CRUD (supports @handle and full x.com URLs)
        from xop.discovery import parse_seed_handles
        self.assertEqual(parse_seed_handles("@alice, https://x.com/bob/status/123 bob"), ["alice", "bob"])
        saved, added = disc.add_seed_accounts("@seed_a\nhttps://x.com/seed_b @myhandle")
        self.assertEqual(added, ["seed_a", "seed_b"])
        self.assertEqual(saved, ["seed_a", "seed_b"])
        saved2, removed = disc.remove_seed_account("@seed_a")
        self.assertTrue(removed)
        self.assertEqual(saved2, ["seed_b"])

    def test_market_context_freshness_ordering(self) -> None:
        from xop.news import MarketContext, NewsHeadline

        ctx = MarketContext(
            brief_date="2026-12-22",
            brief_title="旧锦报",
            brief_excerpt="美东12月21日数据",
            brief_age_hours=21.5,
            headlines=[NewsHeadline(title="Nasdaq closes higher on Dec 22", source="CNBC Markets", published="12-22 21:05Z")],
        )
        block = ctx.to_prompt_block()
        self.assertLess(block.index("最新实时财经快讯"), block.index("内置实时市场锦报"))
        self.assertIn("较旧", block)
        self.assertIn("21.5 小时", block)

    def test_builtin_market_brief_generator_and_slots(self) -> None:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from xop.market_brief import MarketBriefGenerator, load_latest_brief_file
        from xop.market_brief.generator import _clean_markdown_output

        raw = (
            "```markdown\n"
            "---\n"
            "title: '纳指实时锦报 - 2026-12-23 05:30：芯片回调'\n"
            "description: '美东12月22日纳指100收跌1.33%，SOXX放量跌4.58%。'\n"
            "date: '2026-12-23'\n"
            "---\n\n"
            "# 纳指实时锦报\n\n"
            "## 盘面速览\n美东12月22日纳指跌1.08%，纳指100跌1.33%，QQQ收于668.86美元。\n\n"
            + ("详细数据补充与市场情绪观察。" * 25)
            + "\n\n## 参考信源\n- [Reuters](https://example.com)\n```"
        )
        full_md, title, _desc = _clean_markdown_output(
            raw, target_date="2026-12-23", slot_label="05:30", generated_at_str="2026-12-23 05:32 CST"
        )
        self.assertIn("芯片回调", title)
        self.assertTrue(full_md.startswith("---\n"))

        bdir = self.tmp_path / "briefs"
        bdir.mkdir()
        (bdir / "2026-12-23-0532.md").write_text(full_md, encoding="utf-8")
        d, t, ex, age_h, fname = load_latest_brief_file(bdir, max_age_hours=16.0)
        self.assertEqual(d, "2026-12-23")
        self.assertEqual(fname, "2026-12-23-0532.md")
        self.assertIn("668.86", ex)
        self.assertNotIn("参考信源", ex)
        self.assertIsNotNone(age_h)

        # Schedule slot matching and dedup
        self.cfg.market_brief.brief_dir = str(bdir)
        self.cfg.market_brief.schedule_times = ["05:30", "08:00"]
        gen = MarketBriefGenerator(self.cfg, self.db)
        ts_0545 = datetime(2026, 12, 23, 5, 45, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        due = gen.find_due_slot(now_ts=ts_0545)
        self.assertEqual(due, ("05:30", "2026-12-23#05:30"))
        self.db.kv_set("brief_slot_done:2026-12-23#05:30", ts_0545)
        self.assertIsNone(gen.find_due_slot(now_ts=ts_0545))
        # Path traversal protection
        self.assertIsNone(gen.read_brief("../operator.db"))
        self.assertIsNotNone(gen.read_brief("2026-12-23-0532.md"))



if __name__ == "__main__":
    unittest.main()
