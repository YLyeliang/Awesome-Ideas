from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any

from playwright.async_api import Page, Response

from xop.browser import BrowserSession

RATE_LIMIT_PHRASES = (
    "unable to follow more people",
    "you are unable to follow",
    "temporarily limited",
    "try again later",
    "操作过于频繁",
    "暂时受限",
    "无法关注更多",
)

AUTH_CHALLENGE_PHRASES = (
    "verify your identity",
    "confirm your email",
    "unusual login activity",
    "are you a robot",
    "authenticate your account",
    "验证你的身份",
    "异常登录活动",
)

STATUS_ID_RE = re.compile(r"/status/(\d+)")
HANDLE_HREF_RE = re.compile(r"^/([A-Za-z0-9_]{1,20})(?:\?.*)?$")
RESERVED_PATHS = {
    "home",
    "explore",
    "notifications",
    "messages",
    "i",
    "compose",
    "search",
    "settings",
    "bookmarks",
    "lists",
    "communities",
    "tos",
    "privacy",
}


@dataclass
class ActionResult:
    outcome: str  # posted | followed | unknown | failed | rate_limited | challenge | skipped
    detail: str = ""
    tweet_id: str = ""
    url: str = ""
    temporary: bool = False


@dataclass
class FollowerEvent:
    username: str
    reason: str


@dataclass
class ReplyEvent:
    source_id: str
    target_user: str
    target_url: str
    comment_text: str
    timestamp_iso: str = ""
    original_post: str = ""


@dataclass
class NotificationScan:
    followers: list[FollowerEvent] = field(default_factory=list)
    replies: list[ReplyEvent] = field(default_factory=list)
    cards_seen: int = 0
    challenge: bool = False
    error: str = ""


@dataclass
class ProfileSnapshot:
    followers_count: int | None = None
    following_count: int | None = None
    posts_count: int | None = None
    is_verified: bool = False
    challenge: bool = False
    error: str = ""


@dataclass
class PostMetricsSnapshot:
    views: int = 0
    likes: int = 0
    replies: int = 0
    reposts: int = 0
    bookmarks: int = 0
    ok: bool = False
    challenge: bool = False
    error: str = ""


@dataclass
class DiscoveryCandidate:
    source_id: str
    author: str
    url: str
    text: str
    timestamp_iso: str = ""
    is_verified: bool = False
    likes: int = 0
    replies: int = 0
    reposts: int = 0
    views: int = 0


_COMPACT_NUM_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:([KMBkmb万亿])(?![A-Za-z0-9_]))?")


def parse_compact_count(raw: str | None) -> int | None:
    if raw is None:
        return None
    s = str(raw).strip().replace(",", "")
    if not s:
        return None
    m = _COMPACT_NUM_RE.search(s)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2) or ""
    mult = {
        "": 1,
        "k": 1_000,
        "K": 1_000,
        "m": 1_000_000,
        "M": 1_000_000,
        "b": 1_000_000_000,
        "B": 1_000_000_000,
        "万": 10_000,
        "亿": 100_000_000,
    }.get(unit, 1)
    return int(round(num * mult))


def _parse_stat_from_aria(aria: str, fallback_text: str) -> int:
    val = parse_compact_count(aria)
    if val is not None:
        return val
    val2 = parse_compact_count(fallback_text)
    return val2 if val2 is not None else 0


def extract_status_id(url: str) -> str:
    m = STATUS_ID_RE.search(url or "")
    return m.group(1) if m else ""


def _parse_create_tweet_id(payload: dict[str, Any]) -> str:
    try:
        res = (
            payload.get("data", {})
            .get("create_tweet", {})
            .get("tweet_results", {})
            .get("result", {})
        )
        rest_id = res.get("rest_id") or res.get("tweet", {}).get("rest_id")
        return str(rest_id) if rest_id else ""
    except Exception:
        return ""


def _has_any_phrase(text: str, phrases: tuple[str, ...]) -> str | None:
    low = (text or "").lower()
    for p in phrases:
        if p in low:
            return p
    return None


class Publisher:
    def __init__(self, session: BrowserSession) -> None:
        self.session = session

    async def _check_auth_or_challenge(self, page: Page) -> str | None:
        url = (page.url or "").lower()
        if "/i/flow/login" in url or "/login" in url or "/account/access" in url:
            return f"redirected to {page.url}"
        try:
            body = await page.locator("body").inner_text(timeout=4000)
            hit = _has_any_phrase(body, AUTH_CHALLENGE_PHRASES)
            if hit:
                return f"verification/challenge detected: {hit}"
        except Exception:
            pass
        return None

    async def _submit_and_wait_create_tweet(
        self, page: Page, button_selector: str, author_hint: str = ""
    ) -> ActionResult:
        clicked = False
        receipt_fut: asyncio.Future[tuple[int, str]] = asyncio.get_running_loop().create_future()

        async def on_response(resp: Response) -> None:
            if receipt_fut.done():
                return
            if resp.request.method != "POST" or "CreateTweet" not in resp.url:
                return
            tid = ""
            try:
                body = await resp.json()
                tid = _parse_create_tweet_id(body)
            except Exception:
                tid = ""
            if not receipt_fut.done():
                receipt_fut.set_result((resp.status, tid))

        page.on("response", on_response)
        try:
            btn = page.locator(button_selector)
            if await btn.count() > 1:
                vis_btn = page.locator(f"{button_selector} >> visible=true").first
                if await vis_btn.count() > 0:
                    btn = vis_btn
                else:
                    btn = btn.last
            else:
                btn = btn.first
            await btn.wait_for(state="visible", timeout=15000)
            aria_dis = (await btn.get_attribute("aria-disabled") or "").lower()
            if await btn.is_disabled() or aria_dis == "true":
                return ActionResult("failed", "send button is disabled (check text length/content)")

            # Dismiss any X #layers transparent backdrop (e.g. from trailing #hashtag autocomplete)
            # only when it actually intercepts the center of the send button.
            try:
                box = await btn.bounding_box()
                if box:
                    cx = box["x"] + box["width"] / 2
                    cy = box["y"] + box["height"] / 2
                    covered = await page.evaluate(
                        """([x, y]) => {
                            const el = document.elementFromPoint(x, y);
                            return el ? !el.closest('[data-testid="tweetButton"]') : false;
                        }""",
                        [cx, cy],
                    )
                    if covered:
                        toolbar_sel = (
                            '[role="dialog"] [data-testid="toolBar"] >> visible=true'
                            if '[role="dialog"]' in button_selector
                            else '[data-testid="toolBar"] >> visible=true'
                        )
                        tb = page.locator(toolbar_sel).first
                        tb_box = await tb.bounding_box() if await tb.count() > 0 else None
                        if tb_box:
                            await page.mouse.click(
                                tb_box["x"] + tb_box["width"] * 0.65,
                                tb_box["y"] + tb_box["height"] * 0.5,
                            )
                            await page.wait_for_timeout(400)
            except Exception:
                pass

            try:
                await btn.click(timeout=15000)
                clicked = True
            except Exception as click_exc:
                # Click did not complete (e.g. pointer intercepted or detached).
                # Only treat as unknown if a CreateTweet response already arrived/started.
                if receipt_fut.done():
                    status_code, tweet_id = receipt_fut.result()
                    if status_code == 200 and tweet_id:
                        url = (
                            f"https://x.com/{author_hint}/status/{tweet_id}"
                            if author_hint
                            else f"https://x.com/i/web/status/{tweet_id}"
                        )
                        return ActionResult("posted", "CreateTweet 200", tweet_id=tweet_id, url=url)
                    return ActionResult("unknown", f"click error after CreateTweet HTTP {status_code}")
                return ActionResult(
                    "failed",
                    f"send button click failed (not sent): {type(click_exc).__name__}: {str(click_exc)[:140]}",
                    temporary=True,
                )

            try:
                status_code, tweet_id = await asyncio.wait_for(receipt_fut, timeout=25)
            except asyncio.TimeoutError:
                return ActionResult(
                    "unknown",
                    "clicked send but did not receive CreateTweet receipt (never auto-retry)",
                )

            if status_code == 200 and tweet_id:
                url = (
                    f"https://x.com/{author_hint}/status/{tweet_id}"
                    if author_hint
                    else f"https://x.com/i/web/status/{tweet_id}"
                )
                return ActionResult("posted", "CreateTweet 200", tweet_id=tweet_id, url=url)
            if status_code == 200:
                return ActionResult("unknown", "CreateTweet 200 but missing rest_id")
            if status_code in (429,):
                return ActionResult("rate_limited", f"CreateTweet HTTP {status_code}")
            return ActionResult("failed", f"CreateTweet HTTP {status_code}")
        except Exception as exc:
            if clicked:
                return ActionResult(
                    "unknown",
                    f"post-click exception (no retry): {type(exc).__name__}: {str(exc)[:140]}",
                )
            return ActionResult(
                "failed",
                f"{type(exc).__name__}: {str(exc)[:140]}",
                temporary=True,
            )
        finally:
            try:
                page.remove_listener("response", on_response)
            except Exception:
                pass

    async def post_tweet(self, text: str, own_handle: str) -> ActionResult:
        page = await self.session.open_page()
        try:
            await page.goto("https://x.com/compose/post", wait_until="domcontentloaded")
            await page.wait_for_timeout(2500)
            challenge = await self._check_auth_or_challenge(page)
            if challenge:
                return ActionResult("challenge", challenge)

            editor = page.locator('[data-testid="tweetTextarea_0"]').first
            await editor.wait_for(state="visible", timeout=25000)
            await editor.click()
            await page.keyboard.insert_text(text)
            await page.wait_for_timeout(600)

            return await self._submit_and_wait_create_tweet(
                page, '[data-testid="tweetButton"]', author_hint=own_handle
            )
        except Exception as exc:
            return ActionResult("failed", f"{type(exc).__name__}: {str(exc)[:140]}", temporary=True)
        finally:
            try:
                await page.close()
            except Exception:
                pass

    async def reply_to_tweet(
        self, *, target_url: str, status_id: str, target_user: str, text: str, own_handle: str
    ) -> ActionResult:
        sid = status_id or extract_status_id(target_url)
        if not sid:
            return ActionResult("failed", "missing target status_id")
        want_user = target_user.strip().lstrip("@").lower()
        own_low = own_handle.strip().lstrip("@").lower()

        page = await self.session.open_page()
        try:
            await page.goto(target_url, wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)
            challenge = await self._check_auth_or_challenge(page)
            if challenge:
                return ActionResult("challenge", challenge)

            articles = page.locator('article[data-testid="tweet"], article')
            await articles.first.wait_for(state="visible", timeout=25000)
            count = await articles.count()

            reply_btn = None
            for i in range(count):
                art = articles.nth(i)
                if await art.locator(f'a[href*="/status/{sid}"]').count() > 0:
                    cand = art.locator('[data-testid="reply"]').first
                    if await cand.count() > 0:
                        reply_btn = cand
                        break

            if reply_btn is None:
                return ActionResult("failed", f"could not locate article/reply button for status {sid}", temporary=True)

            await reply_btn.scroll_into_view_if_needed()
            await reply_btn.click()

            # X renders two nested [role="dialog"] nodes where dialog[0] is a zero-size hidden
            # wrapper and dialog[1] is the visible modal. Select the visible dialog explicitly.
            dialog = page.locator('[role="dialog"]:visible').first
            await dialog.wait_for(state="visible", timeout=20000)
            await page.wait_for_timeout(800)

            # Safeguard: ensure modal says Replying to @target_user (not only replying to self)
            dialog_text = (await dialog.inner_text(timeout=5000)).lower()
            if want_user and f"@{want_user}" not in dialog_text:
                await page.keyboard.press("Escape")
                return ActionResult(
                    "failed",
                    f"reply dialog header mismatch: expected @{want_user}, aborted to avoid replying to wrong tweet",
                )
            if own_low and want_user != own_low and f"replying to @{own_low}" in dialog_text and f"@{want_user}" not in dialog_text:
                await page.keyboard.press("Escape")
                return ActionResult("failed", "reply dialog targets self instead of comment author")

            editor = dialog.locator('[data-testid="tweetTextarea_0"]').first
            await editor.wait_for(state="visible", timeout=15000)
            await editor.click()
            await page.keyboard.insert_text(text)
            await page.wait_for_timeout(600)

            return await self._submit_and_wait_create_tweet(
                page, '[role="dialog"] [data-testid="tweetButton"]', author_hint=own_handle
            )
        except Exception as exc:
            return ActionResult("failed", f"{type(exc).__name__}: {str(exc)[:140]}", temporary=True)
        finally:
            try:
                await page.close()
            except Exception:
                pass

    async def follow_user(self, username: str) -> ActionResult:
        u = username.strip().lstrip("@")
        if not u:
            return ActionResult("failed", "empty username")
        page = await self.session.open_page()
        try:
            await page.goto(f"https://x.com/{u}", wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)
            challenge = await self._check_auth_or_challenge(page)
            if challenge:
                return ActionResult("challenge", challenge)

            primary = page.locator('[data-testid="primaryColumn"]').first
            try:
                await primary.wait_for(state="visible", timeout=20000)
            except Exception:
                return ActionResult("failed", "primaryColumn not rendered", temporary=True)
            await page.wait_for_timeout(1200)

            # Check already following
            if await primary.locator('[data-testid$="-unfollow"]').count() > 0:
                return ActionResult("skipped", "already following")

            # Priority: placementTracking follow button in profile header, then text fallback
            btn = primary.locator('[data-testid="placementTracking"] [data-testid$="-follow"]').first
            if await btn.count() == 0:
                btn = primary.locator('[data-testid="userActions"] ~ button, [data-testid$="-follow"]').first
            if await btn.count() == 0:
                for label in ("Follow back", "Follow", "回关", "关注"):
                    cand = primary.locator(f'button:has-text("{label}")').first
                    if await cand.count() > 0:
                        btn = cand
                        break

            if await btn.count() == 0:
                return ActionResult("failed", "follow button not found", temporary=True)

            await btn.click()
            await page.wait_for_timeout(2000)

            body_text = await page.locator("body").inner_text(timeout=5000)
            hit = _has_any_phrase(body_text, RATE_LIMIT_PHRASES)
            if hit:
                return ActionResult("rate_limited", f"rate limit banner detected: {hit}")

            return ActionResult("followed", f"followed @{u}")
        except Exception as exc:
            return ActionResult("failed", f"{type(exc).__name__}: {str(exc)[:140]}", temporary=True)
        finally:
            try:
                await page.close()
            except Exception:
                pass

    async def scan_notifications(self, own_handle: str) -> NotificationScan:
        own_low = own_handle.strip().lstrip("@").lower()
        res = NotificationScan()
        page = await self.session.open_page()
        try:
            await page.goto("https://x.com/notifications", wait_until="domcontentloaded")
            try:
                await page.locator('[data-testid="cellInnerDiv"]').first.wait_for(
                    state="visible", timeout=15000
                )
            except Exception:
                pass

            challenge = await self._check_auth_or_challenge(page)
            if challenge:
                res.challenge = True
                res.error = challenge
                return res

            # Scroll twice to capture more recent cards (read-only)
            for _ in range(2):
                await page.mouse.wheel(0, 900)
                await page.wait_for_timeout(1200)

            cards = page.locator('[data-testid="cellInnerDiv"]')
            count = await cards.count()
            res.cards_seen = count

            seen_followers: set[str] = set()
            seen_replies: set[str] = set()

            for i in range(min(count, 80)):
                card = cards.nth(i)
                try:
                    raw_text = (await card.inner_text(timeout=2000)).strip()
                except Exception:
                    continue
                if not raw_text:
                    continue
                low = raw_text.lower()

                # New followers
                if any(k in low for k in ("followed you", "关注了你", "开始关注你")):
                    anchors = card.locator('a[href^="/"]')
                    a_count = await anchors.count()
                    for j in range(min(a_count, 8)):
                        href = await anchors.nth(j).get_attribute("href")
                        if not href:
                            continue
                        m = HANDLE_HREF_RE.match(href)
                        if not m:
                            continue
                        uname = m.group(1)
                        if uname.lower() in RESERVED_PATHS or uname.lower() == own_low:
                            continue
                        if uname.lower() not in seen_followers:
                            seen_followers.add(uname.lower())
                            res.followers.append(
                                FollowerEvent(username=uname, reason=f"通知：{raw_text.replace(chr(10), ' ')[:80]}")
                            )
                        break
                    continue

                # Replies (explicitly exclude like/follow/repost cards)
                is_like_follow = any(
                    k in low
                    for k in (
                        "liked your",
                        "reposted your",
                        "retweeted your",
                        "赞了你的",
                        "喜欢了你的",
                        "转帖了你的",
                        "转发了你的",
                        "followed you",
                        "关注了你",
                    )
                )
                is_reply = (
                    any(
                        k in low
                        for k in (
                            "replied to your",
                            "回复了你的帖子",
                            "评论了你的帖子",
                            "回复了你",
                        )
                    )
                    or ("replying to" in low and own_low and f"@{own_low}" in low)
                    or ("回复" in raw_text and own_low and f"@{own_low}" in low)
                )
                if not is_reply or is_like_follow:
                    continue

                status_links = card.locator('a[href*="/status/"]')
                if await status_links.count() == 0:
                    continue
                status_href = await status_links.first.get_attribute("href")
                if not status_href:
                    continue
                sid = extract_status_id(status_href)
                if not sid or sid in seen_replies:
                    continue

                # Author from status link /<author>/status/<sid>
                parts = status_href.strip("/").split("/")
                author = parts[0] if len(parts) >= 3 and parts[1] == "status" else ""
                if not author or author.lower() == own_low:
                    continue

                tweet_text = ""
                txt_loc = card.locator('[data-testid="tweetText"]').first
                if await txt_loc.count() > 0:
                    try:
                        tweet_text = (await txt_loc.inner_text(timeout=1500)).strip()
                    except Exception:
                        pass
                ts_iso = ""
                t_loc = card.locator("time").first
                if await t_loc.count() > 0:
                    try:
                        ts_iso = await t_loc.get_attribute("datetime") or ""
                    except Exception:
                        pass

                seen_replies.add(sid)
                res.replies.append(
                    ReplyEvent(
                        source_id=sid,
                        target_user=author,
                        target_url=f"https://x.com/{author}/status/{sid}",
                        comment_text=tweet_text,
                        timestamp_iso=ts_iso,
                    )
                )
            return res
        except Exception as exc:
            res.error = f"{type(exc).__name__}: {str(exc)[:180]}"
            return res
        finally:
            try:
                await page.close()
            except Exception:
                pass

    async def scan_recent_replies(
        self, post_url: str, own_handle: str, original_text: str = ""
    ) -> list[ReplyEvent]:
        own_low = own_handle.strip().lstrip("@").lower()
        post_sid = extract_status_id(post_url)
        events: list[ReplyEvent] = []
        page = await self.session.open_page()
        try:
            await page.goto(post_url, wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)
            if await self._check_auth_or_challenge(page):
                return []

            articles = page.locator('article[data-testid="tweet"], article')
            count = await articles.count()
            for i in range(min(count, 25)):
                art = articles.nth(i)
                links = art.locator('a[href*="/status/"]')
                if await links.count() == 0:
                    continue
                href = await links.first.get_attribute("href")
                if not href:
                    continue
                sid = extract_status_id(href)
                if not sid or sid == post_sid:
                    continue
                parts = href.strip("/").split("/")
                author = parts[0] if len(parts) >= 3 and parts[1] == "status" else ""
                if not author or author.lower() == own_low:
                    continue

                comment_text = ""
                txt_loc = art.locator('[data-testid="tweetText"]').first
                if await txt_loc.count() > 0:
                    try:
                        comment_text = (await txt_loc.inner_text(timeout=1500)).strip()
                    except Exception:
                        pass
                ts_iso = ""
                t_loc = art.locator("time").first
                if await t_loc.count() > 0:
                    try:
                        ts_iso = await t_loc.get_attribute("datetime") or ""
                    except Exception:
                        pass
                events.append(
                    ReplyEvent(
                        source_id=sid,
                        target_user=author,
                        target_url=f"https://x.com/{author}/status/{sid}",
                        comment_text=comment_text,
                        timestamp_iso=ts_iso,
                        original_post=original_text,
                    )
                )
            return events
        except Exception:
            return []
        finally:
            try:
                await page.close()
            except Exception:
                pass

    async def _extract_article_metrics(self, art: Any) -> dict[str, int]:
        out = {"views": 0, "likes": 0, "replies": 0, "reposts": 0, "bookmarks": 0}
        for key, testid in (
            ("replies", "reply"),
            ("reposts", "retweet"),
            ("likes", "like"),
            ("bookmarks", "bookmark"),
        ):
            try:
                loc = art.locator(f'[data-testid="{testid}"]').first
                if await loc.count() > 0:
                    aria = await loc.get_attribute("aria-label") or ""
                    txt = (await loc.inner_text(timeout=1000)) or ""
                    out[key] = _parse_stat_from_aria(aria, txt)
            except Exception:
                continue
        try:
            analytics_link = art.locator('a[href*="/analytics"]').first
            if await analytics_link.count() > 0:
                aria = await analytics_link.get_attribute("aria-label") or ""
                txt = (await analytics_link.inner_text(timeout=1000)) or ""
                out["views"] = _parse_stat_from_aria(aria, txt)
            else:
                full = (await art.inner_text(timeout=1500)) or ""
                m = re.search(r"(\d[\d.,]*\s*[KMBkmb万亿]?)\s*(?:Views|views|次查看)", full)
                if m:
                    v = parse_compact_count(m.group(1))
                    if v is not None:
                        out["views"] = v
        except Exception:
            pass
        return out

    async def fetch_account_profile(self, username: str) -> ProfileSnapshot:
        """Read-only fetch of followers, following, and posts counts for a profile."""
        u = username.strip().lstrip("@")
        snap = ProfileSnapshot()
        if not u:
            snap.error = "empty username"
            return snap
        page = await self.session.open_page()
        try:
            await page.goto(f"https://x.com/{u}", wait_until="domcontentloaded")
            await page.wait_for_timeout(2800)
            challenge = await self._check_auth_or_challenge(page)
            if challenge:
                snap.challenge = True
                snap.error = challenge
                return snap

            primary = page.locator('[data-testid="primaryColumn"]').first
            await primary.wait_for(state="visible", timeout=20000)
            await page.wait_for_timeout(1000)

            # Following count
            for sel in (
                f'a[href="/{u}/following"]',
                'a[href$="/following"]',
            ):
                loc = primary.locator(sel).first
                if await loc.count() > 0:
                    val = parse_compact_count(await loc.inner_text(timeout=1500))
                    if val is not None:
                        snap.following_count = val
                        break

            # Followers count
            for sel in (
                f'a[href="/{u}/verified_followers"]',
                f'a[href="/{u}/followers"]',
                'a[href$="/verified_followers"]',
                'a[href$="/followers"]',
            ):
                loc = primary.locator(sel).first
                if await loc.count() > 0:
                    val = parse_compact_count(await loc.inner_text(timeout=1500))
                    if val is not None:
                        snap.followers_count = val
                        break

            # Posts count from header subtitle (e.g., "128 posts" / "128 帖子")
            try:
                header_text = (await primary.inner_text(timeout=2000))[:400]
                m = re.search(r"(\d[\d.,]*\s*[KMBkmb万亿]?)\s*(?:posts|Posts|帖子|推文)", header_text)
                if m:
                    snap.posts_count = parse_compact_count(m.group(1))
            except Exception:
                pass

            # Verified badge
            try:
                snap.is_verified = (
                    await primary.locator('[data-testid="UserName"] [data-testid="icon-verified"]').count()
                    > 0
                )
            except Exception:
                pass

            if snap.followers_count is None:
                snap.error = "could not parse followers_count from profile DOM"
            return snap
        except Exception as exc:
            snap.error = f"{type(exc).__name__}: {str(exc)[:160]}"
            return snap
        finally:
            try:
                await page.close()
            except Exception:
                pass

    async def fetch_post_metrics(self, post_url: str, tweet_id: str) -> PostMetricsSnapshot:
        """Read-only fetch of views/likes/replies/reposts/bookmarks for one of our own tweets."""
        res = PostMetricsSnapshot()
        sid = (tweet_id or extract_status_id(post_url)).strip()
        if not sid or not post_url:
            res.error = "missing tweet_id or url"
            return res
        page = await self.session.open_page()
        try:
            await page.goto(post_url, wait_until="domcontentloaded")
            await page.wait_for_timeout(2800)
            challenge = await self._check_auth_or_challenge(page)
            if challenge:
                res.challenge = True
                res.error = challenge
                return res

            articles = page.locator('article[data-testid="tweet"], article')
            await articles.first.wait_for(state="visible", timeout=20000)
            count = await articles.count()
            target_art = None
            for i in range(min(count, 10)):
                art = articles.nth(i)
                if await art.locator(f'a[href*="/status/{sid}"]').count() > 0:
                    target_art = art
                    break
            if target_art is None:
                res.error = f"article {sid} not found"
                return res

            stats = await self._extract_article_metrics(target_art)
            res.views = stats["views"]
            res.likes = stats["likes"]
            res.replies = stats["replies"]
            res.reposts = stats["reposts"]
            res.bookmarks = stats["bookmarks"]
            res.ok = True
            return res
        except Exception as exc:
            res.error = f"{type(exc).__name__}: {str(exc)[:160]}"
            return res
        finally:
            try:
                await page.close()
            except Exception:
                pass

    async def scan_author_recent_posts(
        self, author: str, *, max_posts: int = 5
    ) -> tuple[list[DiscoveryCandidate], bool, str]:
        """Read-only scan of a seed creator profile for recent original posts."""
        u = author.strip().lstrip("@")
        u_low = u.lower()
        candidates: list[DiscoveryCandidate] = []
        if not u:
            return candidates, False, "empty author"
        page = await self.session.open_page()
        try:
            await page.goto(f"https://x.com/{u}", wait_until="domcontentloaded")
            await page.wait_for_timeout(2800)
            challenge = await self._check_auth_or_challenge(page)
            if challenge:
                return candidates, True, challenge

            primary = page.locator('[data-testid="primaryColumn"]').first
            await primary.wait_for(state="visible", timeout=20000)
            await page.wait_for_timeout(1200)

            profile_verified = (
                await primary.locator('[data-testid="UserName"] [data-testid="icon-verified"]').count()
                > 0
            )
            articles = primary.locator('article[data-testid="tweet"], article')
            count = await articles.count()
            seen_sids: set[str] = set()

            for i in range(min(count, max_posts * 2)):
                if len(candidates) >= max_posts:
                    break
                art = articles.nth(i)
                try:
                    social_ctx = ""
                    sc_loc = art.locator('[data-testid="socialContext"]').first
                    if await sc_loc.count() > 0:
                        social_ctx = (await sc_loc.inner_text(timeout=1000)).lower()
                    # Skip reposts/retweets
                    if any(k in social_ctx for k in ("reposted", "retweeted", "已转帖", "已转发")):
                        continue

                    status_links = art.locator('a[href*="/status/"]')
                    if await status_links.count() == 0:
                        continue
                    href = await status_links.first.get_attribute("href")
                    if not href:
                        continue
                    sid = extract_status_id(href)
                    if not sid or sid in seen_sids:
                        continue
                    parts = href.strip("/").split("/")
                    post_author = parts[0] if len(parts) >= 3 and parts[1] == "status" else ""
                    if not post_author or post_author.lower() != u_low:
                        continue

                    tweet_text = ""
                    txt_loc = art.locator('[data-testid="tweetText"]').first
                    if await txt_loc.count() > 0:
                        tweet_text = (await txt_loc.inner_text(timeout=1500)).strip()
                    if not tweet_text:
                        continue

                    ts_iso = ""
                    t_loc = art.locator("time").first
                    if await t_loc.count() > 0:
                        ts_iso = await t_loc.get_attribute("datetime") or ""

                    art_verified = profile_verified or (
                        await art.locator('[data-testid="icon-verified"]').count() > 0
                    )
                    stats = await self._extract_article_metrics(art)
                    seen_sids.add(sid)
                    candidates.append(
                        DiscoveryCandidate(
                            source_id=sid,
                            author=post_author,
                            url=f"https://x.com/{post_author}/status/{sid}",
                            text=tweet_text,
                            timestamp_iso=ts_iso,
                            is_verified=art_verified,
                            likes=stats["likes"],
                            replies=stats["replies"],
                            reposts=stats["reposts"],
                            views=stats["views"],
                        )
                    )
                except Exception:
                    continue
            return candidates, False, ""
        except Exception as exc:
            return candidates, False, f"{type(exc).__name__}: {str(exc)[:160]}"
        finally:
            try:
                await page.close()
            except Exception:
                pass
