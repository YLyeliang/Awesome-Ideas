from __future__ import annotations

import asyncio
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx

from xop.config import AppConfig

MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
DATE_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")


@dataclass
class NewsHeadline:
    title: str
    source: str
    published: str = ""


@dataclass
class MarketContext:
    brief_date: str = ""
    brief_title: str = ""
    brief_excerpt: str = ""
    brief_age_hours: float | None = None
    headlines: list[NewsHeadline] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def sources_label(self) -> str:
        parts: list[str] = []
        if self.headlines:
            parts.append(f"rss({len(self.headlines)})")
        if self.brief_date:
            age_tag = f",{self.brief_age_hours:.0f}h" if self.brief_age_hours is not None else ""
            parts.append(f"brief({self.brief_date}{age_tag})")
        return "+".join(parts)

    def to_prompt_block(self) -> str:
        blocks: list[str] = []
        # Put live RSS headlines FIRST so the model prioritizes the freshest facts over older briefs
        if self.headlines:
            lines = ["【最新实时财经快讯标题（Yahoo Finance / CNBC RSS，优先级最高）】"]
            for h in self.headlines:
                prefix = f"[{h.source}] " if h.source else ""
                ts = f" ({h.published})" if h.published else ""
                lines.append(f"- {prefix}{h.title}{ts}")
            blocks.append("\n".join(lines))
        if self.brief_excerpt:
            age_str = ""
            if self.brief_age_hours is not None:
                age_str = f" · 距生成已 {self.brief_age_hours:.1f} 小时"
                if self.brief_age_hours >= 16:
                    age_str += "（⚠️ 较旧，仅作背景参考，严禁当成最新交易日收盘）"
            header = f"【内置实时市场锦报参考：{self.brief_date}{age_str}"
            if self.brief_title:
                header += f"｜{self.brief_title}"
            header += "】"
            blocks.append(f"{header}\n{self.brief_excerpt}")
        return "\n\n".join(blocks).strip()


def _strip_markdown_links(text: str) -> str:
    return MD_LINK_RE.sub(r"\1", text)


def _extract_frontmatter_field(fm: str, key: str) -> str:
    m = re.search(rf"^{re.escape(key)}\s*:\s*['\"]?(.+?)['\"]?\s*$", fm, re.MULTILINE)
    return m.group(1).strip() if m else ""


def _clean_brief_body(body: str, max_chars: int = 2000) -> str:
    # Drop reference links / empty X.com placeholder sections to keep prompt dense
    kept_sections: list[str] = []
    parts = re.split(r"(?=^##\s+)", body, flags=re.MULTILINE)
    for part in parts:
        first_line = part.strip().splitlines()[0] if part.strip() else ""
        if any(skip in first_line for skip in ("参考信源", "X.com 市场热议")):
            continue
        cleaned = _strip_markdown_links(part).strip()
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        if cleaned:
            kept_sections.append(cleaned)
    joined = "\n\n".join(kept_sections).strip()
    if len(joined) > max_chars:
        joined = joined[:max_chars].rstrip() + "…"
    return joined


def load_latest_investcool_brief(
    daily_dir: str | Path,
    *,
    max_age_hours: float = 36.0,
    max_chars: int = 2000,
    now_ts: float | None = None,
) -> tuple[str, str, str]:
    """Returns (brief_date, title, cleaned_excerpt), or ('', '', '') if none fresh."""
    d = Path(daily_dir)
    if not d.exists() or not d.is_dir():
        return "", "", ""

    candidates: list[tuple[str, Path]] = []
    for p in d.iterdir():
        m = DATE_FILE_RE.match(p.name)
        if m and p.is_file():
            candidates.append((m.group(1), p))
    if not candidates:
        return "", "", ""

    candidates.sort(key=lambda x: x[0], reverse=True)
    brief_date, latest = candidates[0]
    ts = now_ts if now_ts is not None else time.time()
    age_hours = max(0.0, (ts - latest.stat().st_mtime) / 3600.0)
    if max_age_hours > 0 and age_hours > max_age_hours:
        return "", "", ""

    raw = latest.read_text(encoding="utf-8", errors="ignore")
    title = ""
    body = raw
    fm_match = FRONTMATTER_RE.match(raw)
    if fm_match:
        fm = fm_match.group(1)
        title = _extract_frontmatter_field(fm, "title")
        desc = _extract_frontmatter_field(fm, "description")
        body = raw[fm_match.end() :]
        excerpt = _clean_brief_body(body, max_chars=max_chars)
        if desc and desc not in excerpt:
            excerpt = f"摘要：{desc}\n\n{excerpt}"[:max_chars]
    else:
        excerpt = _clean_brief_body(body, max_chars=max_chars)

    return brief_date, title, excerpt


def _parse_pubdate(raw: str) -> str:
    if not raw:
        return ""
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%m-%d %H:%MZ")
    except Exception:
        return raw[:16]


def parse_rss_xml(xml_text: str, source_name: str, limit: int = 8) -> list[NewsHeadline]:
    root = ET.fromstring(xml_text)
    items: list[NewsHeadline] = []
    # Standard RSS 2.0 <item>
    for el in root.findall(".//item")[: limit * 2]:
        title = (el.findtext("title") or "").strip()
        pub = (el.findtext("pubDate") or "").strip()
        if not title:
            continue
        title = re.sub(r"\s+", " ", title)
        items.append(NewsHeadline(title=title, source=source_name, published=_parse_pubdate(pub)))
        if len(items) >= limit:
            break
    return items


class MarketContextFetcher:
    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self._rss_cache: tuple[float, list[NewsHeadline]] = (0.0, [])

    async def _fetch_one_rss(
        self, client: httpx.AsyncClient, feed: dict[str, Any], limit: int
    ) -> list[NewsHeadline]:
        name = str(feed.get("name") or "RSS")
        url = str(feed.get("url") or "").strip()
        if not url:
            return []
        resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0 XOperator/1.0"})
        resp.raise_for_status()
        return parse_rss_xml(resp.text, name, limit=limit)

    async def fetch_headlines(self) -> tuple[list[NewsHeadline], list[str]]:
        nc = self.cfg.news
        now = time.time()
        cached_at, cached_items = self._rss_cache
        if cached_items and (now - cached_at) < nc.rss_cache_seconds:
            return cached_items[: nc.max_headlines], []

        if not nc.rss_feeds:
            return [], []

        proxy = nc.proxy_url or self.cfg.ai.proxy_url or None
        errors: list[str] = []
        merged: list[NewsHeadline] = []
        seen_titles: set[str] = set()

        async with httpx.AsyncClient(
            timeout=nc.rss_timeout_seconds,
            proxy=proxy,
            follow_redirects=True,
        ) as client:
            tasks = [
                self._fetch_one_rss(client, feed, limit=max(4, nc.max_headlines))
                for feed in nc.rss_feeds
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)

        per_feed: list[list[NewsHeadline]] = []
        for feed, res in zip(nc.rss_feeds, results):
            if isinstance(res, Exception):
                errors.append(f"{feed.get('name', 'rss')}:{type(res).__name__}")
                continue
            deduped: list[NewsHeadline] = []
            for item in res:
                key = re.sub(r"[\s\W_]+", "", item.title.lower())
                if not key or key in seen_titles:
                    continue
                seen_titles.add(key)
                deduped.append(item)
            if deduped:
                per_feed.append(deduped)

        # Round-robin interleave across feeds so one feed doesn't crowd out the others
        idx = 0
        while True:
            added = False
            for bucket in per_feed:
                if idx < len(bucket):
                    merged.append(bucket[idx])
                    added = True
            if not added:
                break
            idx += 1

        if merged:
            self._rss_cache = (now, merged)
        return merged[: nc.max_headlines], errors

    async def gather(self) -> MarketContext:
        ctx = MarketContext()
        nc = self.cfg.news
        if not nc.enabled:
            return ctx

        # Prefer self-managed internal briefs (data/briefs); ignore InvestCool unless explicitly set and internal missing
        internal_loaded = False
        if self.cfg.market_brief.brief_dir:
            try:
                from xop.market_brief import load_latest_brief_file

                b_dir = self.cfg.resolve_path(self.cfg.market_brief.brief_dir)
                b_date, b_title, b_excerpt, age_h, _fname = load_latest_brief_file(
                    b_dir,
                    max_age_hours=self.cfg.market_brief.max_age_hours,
                    max_chars=self.cfg.market_brief.max_chars,
                )
                if b_date and b_excerpt:
                    ctx.brief_date = b_date
                    ctx.brief_title = b_title
                    ctx.brief_excerpt = b_excerpt
                    ctx.brief_age_hours = age_h
                    internal_loaded = True
            except Exception as exc:
                ctx.errors.append(f"brief:{type(exc).__name__}")

        if not internal_loaded and nc.investcool_daily_dir:
            try:
                b_date, b_title, b_excerpt = load_latest_investcool_brief(
                    nc.investcool_daily_dir,
                    max_age_hours=nc.brief_max_age_hours,
                    max_chars=nc.brief_max_chars,
                )
                ctx.brief_date = b_date
                ctx.brief_title = b_title
                ctx.brief_excerpt = b_excerpt
                if b_date:
                    brief_path = Path(nc.investcool_daily_dir) / f"{b_date}.md"
                    if brief_path.exists():
                        ctx.brief_age_hours = max(0.0, (time.time() - brief_path.stat().st_mtime) / 3600.0)
            except Exception as exc:
                ctx.errors.append(f"legacy_brief:{type(exc).__name__}")

        if nc.rss_feeds:
            try:
                headlines, errs = await self.fetch_headlines()
                ctx.headlines = headlines
                ctx.errors.extend(errs)
            except Exception as exc:
                ctx.errors.append(f"rss:{type(exc).__name__}")

        return ctx
