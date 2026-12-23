from __future__ import annotations

import asyncio
import time
from typing import Any
from urllib.parse import urlparse

from playwright.async_api import Browser, BrowserContext, Page, async_playwright

from xop.config import AppConfig

ALLOWED_COOKIE_DOMAINS = ("x.com", "twitter.com")


def is_allowed_cookie_domain(domain: str) -> bool:
    d = (domain or "").strip().lower().lstrip(".")
    return any(d == allowed or d.endswith(f".{allowed}") for allowed in ALLOWED_COOKIE_DOMAINS)


class BrowserSession:
    """Attaches to a persistent Chromium instance over CDP without creating a new browser."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self._pw = None
        self._browser: Browser | None = None
        self._handle_cache: tuple[str, float] | None = None
        self._conn_lock = asyncio.Lock()

    async def _ensure_context(self) -> BrowserContext:
        async with self._conn_lock:
            if self._browser is not None and self._browser.is_connected():
                if self._browser.contexts:
                    return self._browser.contexts[0]
            await self.close()
            self._pw = await async_playwright().start()
            self._browser = await self._pw.chromium.connect_over_cdp(
                self.cfg.browser.cdp_url,
                timeout=15000,
            )
            if not self._browser.contexts:
                raise RuntimeError("CDP connected, but no default browser context exists")
            return self._browser.contexts[0]

    async def close(self) -> None:
        browser, self._browser = self._browser, None
        pw, self._pw = self._pw, None
        # For connect_over_cdp, disconnecting the Playwright client leaves Chromium running.
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                pass
        if pw is not None:
            try:
                await pw.stop()
            except Exception:
                pass

    async def open_page(self) -> Page:
        ctx = await self._ensure_context()
        page = await ctx.new_page()
        page.set_default_navigation_timeout(self.cfg.browser.navigation_timeout_ms)
        page.set_default_timeout(self.cfg.browser.action_timeout_ms)
        return page

    async def add_cookies(self, cookies: list[dict[str, Any]]) -> None:
        ctx = await self._ensure_context()
        await ctx.add_cookies(cookies)

    async def cookie_names(self) -> list[str]:
        ctx = await self._ensure_context()
        cookies = await ctx.cookies(["https://x.com", "https://twitter.com"])
        return sorted({c.get("name", "") for c in cookies if c.get("name")})

    async def has_auth_token(self) -> bool:
        return "auth_token" in set(await self.cookie_names())

    def invalidate_handle_cache(self) -> None:
        self._handle_cache = None

    async def read_handle(self, *, force: bool = False) -> str | None:
        now = time.time()
        if (
            not force
            and self._handle_cache is not None
            and (now - self._handle_cache[1]) < self.cfg.browser.handle_cache_seconds
        ):
            return self._handle_cache[0]

        page = await self.open_page()
        try:
            await page.goto("https://x.com/home", wait_until="domcontentloaded")
            # Wait up to 20s for X SPA sidebar to render (cold loads over proxy can exceed 3s)
            deadline = time.time() + 20.0
            while time.time() < deadline:
                url = page.url.lower()
                if "/login" in url or "/i/flow/login" in url or "/account/access" in url:
                    return None
                handle = await self._extract_handle_from_page(page)
                if handle:
                    self._handle_cache = (handle, time.time())
                    return handle
                await page.wait_for_timeout(1500)
            return None
        finally:
            try:
                await page.close()
            except Exception:
                pass

    async def _extract_handle_from_page(self, page: Page) -> str | None:
        selectors = [
            'a[data-testid="AppTabBar_Profile_Link"]',
            'header a[role="link"][href^="/"]',
        ]
        for sel in selectors:
            loc = page.locator(sel).first
            try:
                if await loc.count() == 0:
                    continue
                href = await loc.get_attribute("href", timeout=3000)
                if not href:
                    continue
                path = urlparse(href).path.strip("/")
                if path and "/" not in path and path.lower() not in (
                    "home",
                    "explore",
                    "notifications",
                    "messages",
                    "i",
                    "compose",
                    "search",
                    "settings",
                ):
                    return path
            except Exception:
                continue

        # Fallback: account switcher text containing @handle
        try:
            switcher = page.locator('[data-testid="SideNav_AccountSwitcher_Button"]').first
            if await switcher.count() > 0:
                txt = await switcher.inner_text(timeout=3000)
                for token in txt.split():
                    if token.startswith("@") and len(token) > 1:
                        return token[1:].strip()
        except Exception:
            pass
        return None

    async def health(self, *, close_after: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = {
            "cdp_url": self.cfg.browser.cdp_url,
            "connected": False,
            "has_auth_token": False,
            "actual_handle": None,
            "configured_account": self.cfg.normalized_account,
            "account_match": False,
            "error": "",
        }
        try:
            names = await self.cookie_names()
            result["connected"] = True
            result["has_auth_token"] = "auth_token" in names
            result["cookie_count"] = len(names)
            if result["has_auth_token"]:
                handle = await self.read_handle(force=True)
                result["actual_handle"] = handle
                if handle and self.cfg.normalized_account:
                    result["account_match"] = handle.lower() == self.cfg.normalized_account.lower()
        except Exception as exc:
            result["error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
        finally:
            if close_after:
                await self.close()
        return result
