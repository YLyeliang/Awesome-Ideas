from __future__ import annotations

import re
from typing import Any, Callable

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from xop.content import sanitize_post
from xop.copy_library.service import CopyLibraryService


class SelectionModeBody(BaseModel):
    mode: str


class CategoryCreateBody(BaseModel):
    slug: str
    name: str
    description: str = ""
    mode: str = "library"
    enabled: bool = True
    weight: int = 10
    min_per_day: int = 0
    max_per_day: int = 1
    hashtags: str = ""
    prompt_hint: str = ""


class CategoryUpdateBody(BaseModel):
    name: str | None = None
    description: str | None = None
    mode: str | None = None
    enabled: bool | None = None
    weight: int | None = None
    min_per_day: int | None = None
    max_per_day: int | None = None
    hashtags: str | None = None
    prompt_hint: str | None = None


class CopyItemCreateBody(BaseModel):
    category_slug: str
    text: str
    enabled: bool = True


class CopyItemUpdateBody(BaseModel):
    text: str | None = None
    enabled: bool | None = None


def create_library_router(
    library: CopyLibraryService,
    *,
    require_auth: Callable[..., None],
    log_event: Callable[..., None] | None = None,
) -> APIRouter:
    """Standalone FastAPI router for copy library CRUD and strategy endpoints."""
    router = APIRouter()
    _log = log_event or (lambda *_args, **_kwargs: None)

    @router.get("/api/library", dependencies=[Depends(require_auth)])
    async def api_library(category: str = "") -> JSONResponse:
        summary = library.category_summary()
        items = library.list_items(category.strip() or None)
        return JSONResponse({**summary, "items": items})

    @router.post("/api/library/mode", dependencies=[Depends(require_auth)])
    async def api_library_mode(body: SelectionModeBody) -> JSONResponse:
        try:
            mode = library.set_selection_mode(body.mode)
        except ValueError as exc:
            return JSONResponse({"ok": False, "message": str(exc)}, status_code=400)
        _log(f"切换文案选择策略为：{mode}", category="control")
        return JSONResponse({"ok": True, "selection_mode": mode})

    @router.post("/api/library/categories", dependencies=[Depends(require_auth)])
    async def api_library_create_category(body: CategoryCreateBody) -> JSONResponse:
        slug = body.slug.strip().lower()
        if not re.match(r"^[a-z][a-z0-9_]{1,31}$", slug):
            return JSONResponse(
                {"ok": False, "message": "slug 需为小写字母/数字/下划线（2-32位）"},
                status_code=400,
            )
        if body.mode not in ("ai_live", "library", "hybrid"):
            return JSONResponse(
                {"ok": False, "message": "mode 仅支持 ai_live / library / hybrid"},
                status_code=400,
            )
        library.upsert_category(
            slug=slug,
            name=body.name.strip() or slug,
            description=body.description,
            mode=body.mode,
            enabled=body.enabled,
            weight=body.weight,
            min_per_day=body.min_per_day,
            max_per_day=body.max_per_day,
            hashtags=body.hashtags,
            prompt_hint=body.prompt_hint,
        )
        return JSONResponse({"ok": True, "slug": slug})

    @router.put("/api/library/categories/{slug}", dependencies=[Depends(require_auth)])
    async def api_library_update_category(slug: str, body: CategoryUpdateBody) -> JSONResponse:
        fields: dict[str, Any] = {k: v for k, v in body.model_dump().items() if v is not None}
        if "mode" in fields and fields["mode"] not in ("ai_live", "library", "hybrid"):
            return JSONResponse({"ok": False, "message": "invalid mode"}, status_code=400)
        ok = library.update_category(slug, fields)
        if not ok:
            return JSONResponse({"ok": False, "message": "category not found"}, status_code=404)
        _log(f"更新文案分类 {slug}", category="control", detail=str(fields))
        return JSONResponse({"ok": True})

    @router.post("/api/library/items", dependencies=[Depends(require_auth)])
    async def api_library_add_item(body: CopyItemCreateBody) -> JSONResponse:
        if not library.get_category(body.category_slug):
            return JSONResponse({"ok": False, "message": "分类不存在"}, status_code=404)
        cleaned = sanitize_post(
            body.text, library.default_hashtags, max_chars=library.max_chars
        )
        if len(cleaned) < 4:
            return JSONResponse({"ok": False, "message": "文案过短"}, status_code=400)
        iid = library.add_item(body.category_slug, cleaned, enabled=body.enabled)
        return JSONResponse({"ok": True, "id": iid, "text": cleaned})

    @router.put("/api/library/items/{item_id}", dependencies=[Depends(require_auth)])
    async def api_library_update_item(item_id: int, body: CopyItemUpdateBody) -> JSONResponse:
        text = (
            sanitize_post(body.text, library.default_hashtags, max_chars=library.max_chars)
            if body.text is not None
            else None
        )
        ok = library.update_item(item_id, text=text, enabled=body.enabled)
        if not ok:
            return JSONResponse({"ok": False, "message": "item not found"}, status_code=404)
        return JSONResponse({"ok": True})

    @router.delete("/api/library/items/{item_id}", dependencies=[Depends(require_auth)])
    async def api_library_delete_item(item_id: int) -> JSONResponse:
        ok = library.delete_item(item_id)
        if not ok:
            return JSONResponse({"ok": False, "message": "item not found"}, status_code=404)
        return JSONResponse({"ok": True})

    return router
