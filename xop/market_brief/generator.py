from __future__ import annotations

import asyncio
import os
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from xop.config import AppConfig
from xop.db import Database

BRIEF_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:-(\d{4}))?\.md$")
FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.DOTALL)
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")


def _yaml_single_quote(val: str) -> str:
    return "'" + str(val or "").replace("'", "''").replace("\n", " ").strip() + "'"


def _extract_fm_field(fm: str, key: str) -> str:
    m = re.search(rf"^{re.escape(key)}\s*:\s*['\"]?(.+?)['\"]?\s*$", fm, re.MULTILINE)
    return m.group(1).strip() if m else ""


def _clean_markdown_output(raw_text: str, *, target_date: str, slot_label: str, generated_at_str: str) -> tuple[str, str, str]:
    """Normalizes codex markdown output into valid frontmatter + body. Returns (full_md, title, desc)."""
    text = (raw_text or "").strip()
    fence = re.match(r"^```(?:markdown|md)?\s*\n(.*?)\n```\s*$", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    if not text.startswith("---"):
        idx = text.find("\n---\n")
        if idx != -1 and idx < 400:
            text = text[idx + 1 :].strip()

    if len(text) < 300:
        raise ValueError(f"Generated brief too short ({len(text)} chars)")

    meta: dict[str, str] = {}
    fm_match = FRONTMATTER_RE.match(text)
    if fm_match:
        fm_block, body = fm_match.group(1), fm_match.group(2).strip()
        for line in fm_block.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                v = v.strip()
                if (v.startswith("'") and v.endswith("'")) or (v.startswith('"') and v.endswith('"')):
                    v = v[1:-1].replace("''", "'")
                meta[k.strip()] = v.strip()
    else:
        body = text

    title = meta.get("title") or f"纳指实时锦报 - {target_date} {slot_label}"
    desc = meta.get("description") or meta.get("summary") or f"{target_date} {slot_label} 纳斯达克与纳指100重点动态、权重科技股与宏观追踪。"

    normalized_fm = "\n".join(
        [
            "---",
            f"title: {_yaml_single_quote(title)}",
            f"description: {_yaml_single_quote(desc)}",
            f"date: {_yaml_single_quote(target_date)}",
            f"slot: {_yaml_single_quote(slot_label)}",
            f"generated_at: {_yaml_single_quote(generated_at_str)}",
            "---",
            "",
        ]
    )
    return normalized_fm + "\n" + body + "\n", title, desc


def _clean_brief_body_for_prompt(body: str, max_chars: int = 4000) -> str:
    kept: list[str] = []
    for part in re.split(r"(?=^##\s+)", body, flags=re.MULTILINE):
        first = part.strip().splitlines()[0] if part.strip() else ""
        if any(skip in first for skip in ("参考信源", "X.com 市场热议")):
            continue
        cleaned = MD_LINK_RE.sub(r"\1", part).strip()
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        if cleaned:
            kept.append(cleaned)
    joined = "\n\n".join(kept).strip()
    if len(joined) > max_chars:
        joined = joined[:max_chars].rstrip() + "…"
    return joined


def load_latest_brief_file(
    brief_dir: str | Path,
    *,
    max_age_hours: float = 16.0,
    max_chars: int = 4000,
    now_ts: float | None = None,
) -> tuple[str, str, str, float | None, str]:
    """Loads the newest brief by mtime. Returns (date, title, excerpt, age_hours, filename)."""
    d = Path(brief_dir)
    if not d.exists() or not d.is_dir():
        return "", "", "", None, ""

    candidates: list[tuple[float, str, Path]] = []
    for p in d.iterdir():
        if not p.is_file():
            continue
        m = BRIEF_FILE_RE.match(p.name)
        if not m:
            continue
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        candidates.append((mtime, m.group(1), p))

    if not candidates:
        return "", "", "", None, ""

    candidates.sort(key=lambda x: (x[0], x[2].name), reverse=True)
    mtime, brief_date, latest = candidates[0]
    ts = now_ts if now_ts is not None else time.time()
    age_hours = max(0.0, (ts - mtime) / 3600.0)
    if max_age_hours > 0 and age_hours > max_age_hours:
        return "", "", "", age_hours, latest.name

    raw = latest.read_text(encoding="utf-8", errors="ignore")
    title = ""
    fm_match = FRONTMATTER_RE.match(raw)
    if fm_match:
        fm, body = fm_match.group(1), fm_match.group(2)
        title = _extract_fm_field(fm, "title")
        desc = _extract_fm_field(fm, "description")
        excerpt = _clean_brief_body_for_prompt(body, max_chars=max_chars)
        if desc and desc not in excerpt:
            excerpt = f"摘要：{desc}\n\n{excerpt}"[:max_chars]
    else:
        excerpt = _clean_brief_body_for_prompt(raw, max_chars=max_chars)

    return brief_date, title, excerpt, age_hours, latest.name


class MarketBriefGenerator:
    """Self-contained Nasdaq/Tech market brief generator owned by x-operator."""

    def __init__(self, cfg: AppConfig, db: Database) -> None:
        self.cfg = cfg
        self.db = db
        self._lock = asyncio.Lock()
        self._running = False
        self._last_error = ""
        self._bg_task: asyncio.Task[dict[str, Any]] | None = None

    @property
    def account(self) -> str:
        return self.cfg.normalized_account

    @property
    def brief_dir(self) -> Path:
        return self.cfg.resolve_path(self.cfg.market_brief.brief_dir)

    def is_running(self) -> bool:
        return self._running or (self._bg_task is not None and not self._bg_task.done())

    def _build_proxy_env(self) -> dict[str, str]:
        env = os.environ.copy()
        proxy = self.cfg.ai.proxy_url or self.cfg.news.proxy_url
        if proxy:
            for k in ("https_proxy", "http_proxy", "all_proxy", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
                env[k] = proxy
        return env

    def _build_prompt(self, *, target_date: str, slot_label: str, now_local: str) -> str:
        return (
            f"你是资深美股与纳斯达克市场主编。当前北京时间是 {now_local}（Asia/Shanghai），本期时段：{slot_label}。\n\n"
            "请使用你的实时网络搜索工具（web_search），全面检索**截至当前时刻最近 18 小时内**"
            "（若为周末/美股休市日，则覆盖最近一个已收盘交易日及本周关键日程）关于以下主题的最新权威信息：\n"
            "- 核心关键词：**纳斯达克（Nasdaq / IXIC）**、**纳指100（Nasdaq 100 / NDX / QQQ）**、**费城半导体指数（SOX / SOXX）**\n"
            "- 信息来源优先级：Reuters、Bloomberg、CNBC、WSJ、AP News、Yahoo Finance、MarketWatch、财联社、华尔街见闻。\n\n"
            "请严格遵守以下事实、时效与格式要求：\n"
            "1. **时效第一**：务必先确认美东最新一个交易日的收盘/盘前/盘中状态，明确写出对应美东交易日日期（绝不能拿前一个旧交易日的涨跌幅冒充最新）。\n"
            "2. **严禁编造数据**：所有指数点位、涨跌幅、个股动态、美债收益率、宏观数据必须来自本次实时搜索；未查到则写“暂无最新公开数据”。\n"
            "3. **直接输出纯 Markdown 文档**（不要在最外层包裹 ```markdown 代码块，直接以 --- YAML Frontmatter 开头）：\n"
            "---\n"
            f"title: '纳指实时锦报 - {target_date} {slot_label}：<8-18字凝练核心主线>'\n"
            "description: '<60-110字精炼摘要，涵盖纳指100表现、核心驱动与重点科技股>'\n"
            f"date: '{target_date}'\n"
            f"slot: '{slot_label}'\n"
            "---\n"
            "4. **正文结构**（总字数 900–1800 字，数据密集、克制专业）：\n"
            f"   - `# 纳指实时锦报 ({target_date} {slot_label})`\n"
            "   - `> 核心摘要：...`（2-3 句话浓缩最新主线）\n"
            "   - `## 盘面速览`（附简洁表格：IXIC、NDX、QQQ、SOX/SOXX 最新点位与涨跌幅，标注美东交易日）\n"
            "   - `## 权重科技股重点动态`（3-5 家核心股如 NVDA、AMD、AVGO、AAPL、MSFT、META、GOOGL、AMZN、TSLA）\n"
            "   - `## 宏观、利率与日程`（10年期美债收益率、美联储/PCE/CPI/非农等关键数据与下一交易节点）\n"
            "   - `## 后续关注与风险提示`\n"
            "   - `## 参考信源`（4-8 个真实来源标题与 URL）\n"
        )

    async def _run_codex(self, prompt: str) -> str:
        mb = self.cfg.market_brief
        ai = self.cfg.ai
        codex_bin = ai.codex_bin
        if not codex_bin or not Path(codex_bin).exists():
            raise RuntimeError(f"codex binary not found: {codex_bin}")

        workdir = Path(ai.codex_workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        os.chmod(workdir, 0o700)

        fd, out_path = tempfile.mkstemp(prefix="xop-brief-out-", suffix=".md")
        os.close(fd)
        try:
            cmd = [
                codex_bin,
                "--search",
                "exec",
                "--ephemeral",
                "--skip-git-repo-check",
                "--ignore-rules",
                "--sandbox",
                "read-only",
                "--no-subagents",
                "--color",
                "never",
                "-C",
                str(workdir),
                "-c",
                f'model_reasoning_effort="{mb.reasoning_effort}"',
                "-o",
                out_path,
            ]
            model = (mb.model or ai.codex_model or "").strip()
            if model:
                cmd.extend(["-m", model])
            cmd.append("-")

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                env=self._build_proxy_env(),
            )
            try:
                _, stderr_b = await asyncio.wait_for(
                    proc.communicate(input=prompt.encode("utf-8")),
                    timeout=mb.timeout_seconds,
                )
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                raise RuntimeError(f"codex brief timed out after {mb.timeout_seconds}s")

            if proc.returncode != 0:
                tail = (stderr_b.decode("utf-8", errors="ignore") or "").splitlines()
                hint = tail[-1][:140] if tail else ""
                raise RuntimeError(f"codex brief rc={proc.returncode} {hint}".strip())

            out_text = Path(out_path).read_text(encoding="utf-8", errors="ignore").strip()
            if not out_text:
                raise RuntimeError("codex brief returned empty output")
            return out_text
        finally:
            try:
                os.remove(out_path)
            except OSError:
                pass

    async def generate_now(self, *, slot_label: str = "手动", slot_key: str = "") -> dict[str, Any]:
        if self._lock.locked():
            return {"ok": False, "reason": "already_running"}

        async with self._lock:
            self._running = True
            self._last_error = ""
            try:
                tz = ZoneInfo(self.cfg.timezone)
                now_dt = datetime.now(tz)
                target_date = now_dt.strftime("%Y-%m-%d")
                hhmm = now_dt.strftime("%H%M")
                now_local = now_dt.strftime("%Y-%m-%d %H:%M %Z")

                self.db.log_event(
                    self.account,
                    f"开始生成内置市场锦报（时段：{slot_label}）",
                    category="brief",
                )
                prompt = self._build_prompt(
                    target_date=target_date,
                    slot_label=slot_label,
                    now_local=now_local,
                )
                raw = await self._run_codex(prompt)
                full_md, title, desc = _clean_markdown_output(
                    raw,
                    target_date=target_date,
                    slot_label=slot_label,
                    generated_at_str=now_local,
                )

                bdir = self.brief_dir
                bdir.mkdir(parents=True, exist_ok=True)
                filename = f"{target_date}-{hhmm}.md"
                target_path = bdir / filename
                tmp_path = bdir / f".{filename}.tmp"
                tmp_path.write_text(full_md, encoding="utf-8")
                os.replace(tmp_path, target_path)

                latest_tmp = bdir / ".latest.md.tmp"
                latest_tmp.write_text(full_md, encoding="utf-8")
                os.replace(latest_tmp, bdir / "latest.md")

                if slot_key:
                    self.db.kv_set(f"brief_slot_done:{slot_key}", time.time())
                self.db.kv_set(f"brief_last_generated:{self.account}", time.time())
                self.db.log_event(
                    self.account,
                    f"内置市场锦报生成成功：{filename}（{title}）",
                    category="brief",
                    detail=desc[:200],
                )
                return {
                    "ok": True,
                    "filename": filename,
                    "date": target_date,
                    "slot": slot_label,
                    "title": title,
                    "description": desc,
                    "bytes": len(full_md.encode("utf-8")),
                }
            except Exception as exc:
                self._last_error = f"{type(exc).__name__}: {str(exc)[:180]}"
                self.db.log_event(
                    self.account,
                    f"内置市场锦报生成失败：{self._last_error}",
                    level="warn",
                    category="brief",
                )
                return {"ok": False, "error": self._last_error}
            finally:
                self._running = False

    def trigger_background(self, *, slot_label: str = "手动", slot_key: str = "") -> bool:
        if self.is_running():
            return False
        self._bg_task = asyncio.create_task(
            self.generate_now(slot_label=slot_label, slot_key=slot_key),
            name=f"xop-brief-{slot_label}",
        )
        return True

    def find_due_slot(self, now_ts: float | None = None) -> tuple[str, str] | None:
        mb = self.cfg.market_brief
        if not mb.enabled or not mb.schedule_times:
            return None
        tz = ZoneInfo(self.cfg.timezone)
        dt = datetime.fromtimestamp(now_ts if now_ts is not None else time.time(), tz=tz)
        day_str = dt.strftime("%Y-%m-%d")
        cur_min = dt.hour * 60 + dt.minute

        for spec in mb.schedule_times:
            s = str(spec or "").strip()
            if ":" not in s:
                continue
            try:
                hh, mm = (int(x) for x in s.split(":", 1))
            except ValueError:
                continue
            target_min = hh * 60 + mm
            diff = cur_min - target_min
            if 0 <= diff <= mb.grace_minutes:
                slot_key = f"{day_str}#{hh:02d}:{mm:02d}"
                if self.db.kv_get(f"brief_slot_done:{slot_key}") is None:
                    return f"{hh:02d}:{mm:02d}", slot_key
        return None

    def maybe_trigger_scheduled(self, now_ts: float | None = None) -> bool:
        if not self.cfg.market_brief.enabled or self.is_running():
            return False
        due = self.find_due_slot(now_ts=now_ts)
        if not due:
            return False
        slot_label, slot_key = due
        return self.trigger_background(slot_label=slot_label, slot_key=slot_key)

    def list_briefs(self, limit: int = 12) -> list[dict[str, Any]]:
        bdir = self.brief_dir
        if not bdir.exists() or not bdir.is_dir():
            return []
        rows: list[tuple[float, dict[str, Any]]] = []
        now = time.time()
        for p in bdir.iterdir():
            if not p.is_file() or p.name == "latest.md":
                continue
            m = BRIEF_FILE_RE.match(p.name)
            if not m:
                continue
            try:
                st = p.stat()
                raw = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            title, desc, slot = p.stem, "", ""
            fm = FRONTMATTER_RE.match(raw)
            if fm:
                title = _extract_fm_field(fm.group(1), "title") or title
                desc = _extract_fm_field(fm.group(1), "description")
                slot = _extract_fm_field(fm.group(1), "slot")
            rows.append(
                (
                    st.st_mtime,
                    {
                        "filename": p.name,
                        "date": m.group(1),
                        "slot": slot or (f"{m.group(2)[:2]}:{m.group(2)[2:]}" if m.group(2) else ""),
                        "title": title,
                        "description": desc,
                        "bytes": st.st_size,
                        "mtime": st.st_mtime,
                        "age_hours": round(max(0.0, (now - st.st_mtime) / 3600.0), 2),
                    },
                )
            )
        rows.sort(key=lambda x: (x[0], x[1]["filename"]), reverse=True)
        return [item for _, item in rows[:limit]]

    def read_brief(self, filename: str) -> str | None:
        safe_name = Path(filename).name
        if safe_name != filename or not (safe_name == "latest.md" or BRIEF_FILE_RE.match(safe_name)):
            return None
        p = self.brief_dir / safe_name
        if not p.exists() or not p.is_file():
            return None
        return p.read_text(encoding="utf-8", errors="ignore")

    def status(self) -> dict[str, Any]:
        mb = self.cfg.market_brief
        items = self.list_briefs(limit=12)
        return {
            "enabled": mb.enabled,
            "running": self.is_running(),
            "brief_dir": str(self.brief_dir),
            "schedule_times": list(mb.schedule_times),
            "max_age_hours": mb.max_age_hours,
            "last_error": self._last_error,
            "latest": items[0] if items else None,
            "briefs": items,
        }
