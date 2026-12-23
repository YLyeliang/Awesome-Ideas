from __future__ import annotations

import hmac
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from xop.config import AppConfig
from xop.copy_library.router import create_library_router
from xop.db import Database
from xop.scheduler import Scheduler

SESSION_COOKIE_NAME = "xop_session"


def resolve_web_token(cfg: AppConfig) -> str:
    env_val = os.environ.get(cfg.web.token_env, "").strip()
    if env_val:
        return env_val
    tf = cfg.resolve_path(cfg.web.token_file)
    if tf.exists():
        return tf.read_text(encoding="utf-8").strip()
    return ""


class PauseBody(BaseModel):
    paused: bool


class PreviewBody(BaseModel):
    avoid_texts: list[str] = []
    category_slug: str = ""


class EnqueuePostBody(BaseModel):
    text: str
    source: str = "preview"
    category_slug: str = "market_brief"
    category_name: str = ""


class DiscoveryToggleBody(BaseModel):
    enabled: bool


class DiscoverySeedsAddBody(BaseModel):
    handles: str


def create_web_app(
    cfg: AppConfig,
    db: Database,
    scheduler: Scheduler,
    templates_dir: Path | None = None,
) -> FastAPI:
    app = FastAPI(title="X Operator Dashboard", docs_url=None, redoc_url=None, openapi_url=None)
    t_dir = templates_dir or (Path(__file__).resolve().parent.parent / "templates")
    templates = Jinja2Templates(directory=str(t_dir))
    base_prefix = cfg.web.base_path.rstrip("/")

    def expected_token() -> str:
        return resolve_web_token(cfg)

    def check_token(request: Request) -> bool:
        want = expected_token()
        if not want:
            return False
        candidates = [
            request.query_params.get("token", ""),
            request.headers.get("X-XOP-Token", ""),
            request.cookies.get(SESSION_COOKIE_NAME, ""),
        ]
        for c in candidates:
            if c and hmac.compare_digest(c, want):
                return True
        return False

    def require_auth(request: Request) -> None:
        if not check_token(request):
            raise HTTPException(status_code=401, detail="Unauthorized: missing or invalid token")

    router = APIRouter()

    @router.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request) -> Response:
        if not check_token(request):
            return HTMLResponse(
                content=(
                    "<!doctype html><meta charset='utf-8'>"
                    "<body style='font-family:system-ui;background:#0f172a;color:#e2e8f0;padding:48px'>"
                    "<h2>401 未授权</h2><p>请使用带 <code>?token=...</code> 的看板链接访问。</p></body>"
                ),
                status_code=401,
            )
        # Render page and set HttpOnly SameSite=Strict cookie if query token was supplied
        resp = templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "base_path": base_prefix,
                "account": cfg.normalized_account or "未配置",
                "dry_run": cfg.dry_run,
                "ai_provider": (
                    f"{cfg.ai.provider} ({cfg.ai.agy_model})"
                    if cfg.ai.provider.lower() == "agy"
                    else cfg.ai.provider
                ),
                "limits": {
                    "posts": cfg.autopost.max_per_day,
                    "replies": cfg.reply.max_per_day,
                    "follows": cfg.follow.max_per_day,
                    "daily_total_stop": cfg.follow.daily_total_stop,
                },
            },
        )
        q_tok = request.query_params.get("token", "")
        if q_tok and hmac.compare_digest(q_tok, expected_token()):
            resp.set_cookie(
                key=SESSION_COOKIE_NAME,
                value=q_tok,
                httponly=True,
                samesite="strict",
                secure=request.url.scheme == "https",
                max_age=7 * 86400,
                path=base_prefix or "/",
            )
        return resp

    @router.get("/api/status", dependencies=[Depends(require_auth)])
    async def api_status() -> JSONResponse:
        acct = cfg.normalized_account
        stats = db.stats(acct)
        ai_label = (
            f"{cfg.ai.provider} ({cfg.ai.agy_model})"
            if cfg.ai.provider.lower() == "agy"
            else cfg.ai.provider
        )
        return JSONResponse(
            {
                "account": acct,
                "dry_run": cfg.dry_run,
                "ai_provider": ai_label,
                "old_followers_enabled": cfg.follow.old_followers_enabled,
                "limits": {
                    "posts": cfg.autopost.max_per_day,
                    "replies": cfg.reply.max_per_day,
                    "follows": cfg.follow.max_per_day,
                    "daily_total_stop": cfg.follow.daily_total_stop,
                    "reply_per_user": cfg.reply.max_per_user_per_day,
                    "discovery": cfg.discovery.max_per_day,
                    "followers_gate": cfg.discovery.max_followers_gate,
                },
                "stats": stats,
                "posts": db.list_posts(acct, limit=25),
                "follows": db.list_follows(acct, limit=25),
                "events": db.list_events(acct, limit=50),
            }
        )

    @router.get("/api/health", dependencies=[Depends(require_auth)])
    async def api_health() -> JSONResponse:
        async with scheduler.browser_lock:
            h = await scheduler.operator.session.health()
        return JSONResponse(h)

    @router.post("/api/pause", dependencies=[Depends(require_auth)])
    async def api_pause(body: PauseBody) -> JSONResponse:
        db.set_paused(body.paused)
        db.log_event(
            cfg.normalized_account,
            "看板操作：已暂停调度器" if body.paused else "看板操作：已恢复调度器",
            level="warn" if body.paused else "info",
            category="control",
        )
        return JSONResponse({"paused": db.is_paused()})

    @router.post("/api/scan", dependencies=[Depends(require_auth)])
    async def api_scan() -> JSONResponse:
        async with scheduler.browser_lock:
            scan = await scheduler.engage.poll_notifications(force=True)
        if scan is None:
            return JSONResponse({"ok": False, "message": "未执行扫描（账号未配置或浏览器未登录）"})
        return JSONResponse(
            {
                "ok": not scan.error and not scan.challenge,
                "cards_seen": scan.cards_seen,
                "followers_found": len(scan.followers),
                "replies_found": len(scan.replies),
                "error": scan.error,
                "challenge": scan.challenge,
            }
        )

    @router.post("/api/clear-dry-run", dependencies=[Depends(require_auth)])
    async def api_clear_dry_run() -> JSONResponse:
        res = db.clear_dry_run(cfg.normalized_account)
        db.log_event(
            cfg.normalized_account,
            f"已清空试运行记录：帖子 {res['posts_deleted']} 条，回关 {res['follows_deleted']} 条",
            category="control",
        )
        return JSONResponse(res)

    @router.post("/api/preview-post", dependencies=[Depends(require_auth)])
    async def api_preview_post(body: PreviewBody | None = None) -> JSONResponse:
        recent = db.recent_texts(cfg.normalized_account, "post", limit=8)
        if body and body.avoid_texts:
            recent = list(body.avoid_texts[:4]) + recent
        explicit = (body.category_slug or "").strip() if body else ""
        meta = await scheduler.autoposter.library.generate_for_category(
            recent_texts=recent[:8],
            explicit_slug=explicit or None,
            commit_usage=False,
        )
        return JSONResponse({"ok": True, **meta})

    @router.post("/api/enqueue-post", dependencies=[Depends(require_auth)])
    async def api_enqueue_post(body: EnqueuePostBody) -> JSONResponse:
        from xop.content import sanitize_post

        cat_slug = (body.category_slug or "market_brief").strip()
        library = scheduler.autoposter.library
        cat_obj = library.get_category(cat_slug)
        cat_name = body.category_name or (cat_obj["name"] if cat_obj else cat_slug)
        effective_tags = library.resolve_hashtags(cat_slug)
        text = sanitize_post(
            body.text or "",
            effective_tags,
            max_chars=cfg.autopost.max_chars,
        )
        if len(text) < 8:
            return JSONResponse({"ok": False, "message": "文案过短"}, status_code=400)
        pid = db.insert_post(
            account=cfg.normalized_account,
            kind="post",
            text=text,
            status="approved",
            meta={
                "generator": body.source,
                "manual": True,
                "category_slug": cat_slug,
                "category_name": cat_name,
            },
            note=f"[{cat_name}] queued from preview ({body.source})",
        )
        if not pid:
            return JSONResponse({"ok": False, "message": "入队失败"}, status_code=500)
        db.log_event(
            cfg.normalized_account,
            f"预览文案已手动加入待发队列 #{pid}（{cat_name}｜来源 {body.source}）",
            category="control",
            detail=text[:180],
        )
        return JSONResponse({"ok": True, "id": pid, "text": text, "category_name": cat_name})

    @router.post("/api/trigger-post", dependencies=[Depends(require_auth)])
    async def api_trigger_post() -> JSONResponse:
        recent = db.recent_texts(cfg.normalized_account, "post", limit=8)
        meta = await scheduler.autoposter.library.generate_for_category(
            recent_texts=recent,
            commit_usage=True,
        )
        text = str(meta["text"])
        src = str(meta["source"])
        cat_slug = str(meta.get("category_slug") or "market_brief")
        cat_name = str(meta.get("category_name") or cat_slug)
        pid = db.insert_post(
            account=cfg.normalized_account,
            kind="post",
            text=text,
            status="approved",
            meta={
                "generator": src,
                "manual": True,
                "category_slug": cat_slug,
                "category_name": cat_name,
                "library_item_id": meta.get("library_item_id"),
            },
            note=f"[{cat_name}] manual trigger via {src}",
        )
        if not pid:
            return JSONResponse({"ok": False, "message": "入队失败"}, status_code=500)
        db.log_event(
            cfg.normalized_account,
            f"看板触发生成帖子 #{pid}（{cat_name}｜来源 {src}，{'dry_run' if cfg.dry_run else 'live'}）",
            category="control",
            detail=text[:180],
        )
        return JSONResponse({"ok": True, "id": pid, "source": src, "category_name": cat_name, "text": text})

    # ---------- analytics (Phase 2) ----------

    @router.get("/api/analytics", dependencies=[Depends(require_auth)])
    async def api_analytics(days: int = 14) -> JSONResponse:
        safe_days = max(1, min(90, int(days)))
        data = db.analytics_summary(cfg.normalized_account, days=safe_days)
        if scheduler.analytics is not None:
            data["gate"] = scheduler.analytics.compute_gate_status()
        return JSONResponse(data)

    @router.post("/api/analytics/collect", dependencies=[Depends(require_auth)])
    async def api_analytics_collect() -> JSONResponse:
        if scheduler.analytics is None:
            return JSONResponse({"ok": False, "message": "analytics engine not enabled"}, status_code=400)
        async with scheduler.browser_lock:
            prof = await scheduler.analytics.maybe_snapshot_profile(force=True)
            metrics = await scheduler.analytics.maybe_collect_metrics(force=True)
        return JSONResponse({"ok": True, "profile": prof, "metrics": metrics})

    # ---------- outbound discovery (Phase 3) ----------

    @router.get("/api/discovery", dependencies=[Depends(require_auth)])
    async def api_discovery() -> JSONResponse:
        if scheduler.discovery is None:
            return JSONResponse({"enabled": False, "active": False, "drafts": [], "seed_accounts": []})
        return JSONResponse(scheduler.discovery.status())

    @router.post("/api/discovery/scan", dependencies=[Depends(require_auth)])
    async def api_discovery_scan() -> JSONResponse:
        if scheduler.discovery is None:
            return JSONResponse({"ok": False, "message": "discovery engine not enabled"}, status_code=400)
        async with scheduler.browser_lock:
            res = await scheduler.discovery.maybe_scan(force=True)
        return JSONResponse(res)

    @router.post("/api/discovery/toggle", dependencies=[Depends(require_auth)])
    async def api_discovery_toggle(body: DiscoveryToggleBody) -> JSONResponse:
        if scheduler.discovery is None:
            return JSONResponse({"ok": False, "message": "discovery engine not enabled"}, status_code=400)
        scheduler.discovery.set_manually_disabled(not body.enabled)
        db.log_event(
            cfg.normalized_account,
            f"看板操作：主动获客已{'恢复（仍受粉丝<1000门控约束）' if body.enabled else '手动暂停'}",
            level="info" if body.enabled else "warn",
            category="discovery",
        )
        return JSONResponse({"ok": True, "status": scheduler.discovery.status()})

    @router.post("/api/discovery/reset-breaker", dependencies=[Depends(require_auth)])
    async def api_discovery_reset_breaker() -> JSONResponse:
        if scheduler.discovery is None:
            return JSONResponse({"ok": False, "message": "discovery engine not enabled"}, status_code=400)
        scheduler.discovery.reset_circuit_breaker()
        db.log_event(cfg.normalized_account, "看板操作：已解除主动获客独立熔断", category="discovery")
        return JSONResponse({"ok": True, "status": scheduler.discovery.status()})

    @router.post("/api/discovery/seeds", dependencies=[Depends(require_auth)])
    async def api_discovery_add_seeds(body: DiscoverySeedsAddBody) -> JSONResponse:
        if scheduler.discovery is None:
            return JSONResponse({"ok": False, "message": "discovery engine not enabled"}, status_code=400)
        saved, added = scheduler.discovery.add_seed_accounts(body.handles)
        if added:
            db.log_event(
                cfg.normalized_account,
                f"看板新增种子蓝V账号 {len(added)} 个（共 {len(saved)} 个）",
                category="discovery",
                detail=", ".join(f"@{h}" for h in added),
            )
        return JSONResponse({"ok": True, "added": added, "seed_accounts": saved})

    @router.delete("/api/discovery/seeds/{handle}", dependencies=[Depends(require_auth)])
    async def api_discovery_remove_seed(handle: str) -> JSONResponse:
        if scheduler.discovery is None:
            return JSONResponse({"ok": False, "message": "discovery engine not enabled"}, status_code=400)
        saved, removed = scheduler.discovery.remove_seed_account(handle)
        if not removed:
            return JSONResponse({"ok": False, "message": "账号不在种子列表中"}, status_code=404)
        db.log_event(
            cfg.normalized_account,
            f"看板移除种子蓝V账号：@{handle.strip().lstrip('@')}（剩余 {len(saved)} 个）",
            category="discovery",
        )
        return JSONResponse({"ok": True, "seed_accounts": saved})

    @router.post("/api/discovery/drafts/{post_id}/approve", dependencies=[Depends(require_auth)])
    async def api_discovery_approve(post_id: int) -> JSONResponse:
        ok = db.approve_draft_post(cfg.normalized_account, post_id)
        if not ok:
            return JSONResponse({"ok": False, "message": "draft not found"}, status_code=404)
        db.log_event(cfg.normalized_account, f"已审核通过主动获客草稿 #{post_id}", category="discovery")
        return JSONResponse({"ok": True, "id": post_id})

    @router.post("/api/discovery/drafts/{post_id}/dismiss", dependencies=[Depends(require_auth)])
    async def api_discovery_dismiss(post_id: int) -> JSONResponse:
        ok = db.dismiss_draft_post(cfg.normalized_account, post_id)
        if not ok:
            return JSONResponse({"ok": False, "message": "draft not found"}, status_code=404)
        db.log_event(cfg.normalized_account, f"已丢弃主动获客草稿 #{post_id}", category="discovery")
        return JSONResponse({"ok": True, "id": post_id})

    # ---------- built-in market briefs (decoupled from InvestCool) ----------

    @router.get("/api/briefs", dependencies=[Depends(require_auth)])
    async def api_briefs() -> JSONResponse:
        if scheduler.brief_gen is None:
            return JSONResponse({"enabled": False, "running": False, "briefs": [], "latest": None})
        return JSONResponse(scheduler.brief_gen.status())

    @router.get("/api/briefs/{filename}", dependencies=[Depends(require_auth)])
    async def api_brief_detail(filename: str) -> JSONResponse:
        if scheduler.brief_gen is None:
            return JSONResponse({"ok": False, "message": "market brief not enabled"}, status_code=400)
        content = scheduler.brief_gen.read_brief(filename)
        if content is None:
            return JSONResponse({"ok": False, "message": "brief not found"}, status_code=404)
        return JSONResponse({"ok": True, "filename": filename, "content": content})

    @router.post("/api/briefs/generate", dependencies=[Depends(require_auth)])
    async def api_briefs_generate() -> JSONResponse:
        if scheduler.brief_gen is None:
            return JSONResponse({"ok": False, "message": "market brief not enabled"}, status_code=400)
        started = scheduler.brief_gen.trigger_background(slot_label="手动")
        if not started:
            return JSONResponse({"ok": False, "message": "已有锦报任务正在生成中，请稍候"}, status_code=409)
        return JSONResponse({"ok": True, "message": "已启动后台生成最新市场锦报，完成后自动更新"})

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"ok": True}

    lib_router = create_library_router(
        scheduler.autoposter.library,
        require_auth=require_auth,
        log_event=lambda msg, category="control", detail="": db.log_event(
            cfg.normalized_account, msg, category=category, detail=detail
        ),
    )

    # Mount at both root and configured base_path so direct localhost access and nginx /xop/ both work
    app.include_router(router)
    app.include_router(lib_router)
    if base_prefix:
        app.include_router(router, prefix=base_prefix)
        app.include_router(lib_router, prefix=base_prefix)
    return app
