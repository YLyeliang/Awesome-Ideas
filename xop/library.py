"""Backward-compatible wrapper around the decoupled `xop.copy_library` package."""

from __future__ import annotations

from xop.ai import ContentGenerator
from xop.config import AppConfig
from xop.copy_library import (
    DEFAULT_CATEGORIES,
    DEFAULT_GROWTH_HASHTAGS,
    DEFAULT_ITEMS,
    LAST_CATEGORY_KEY as LAST_CATEGORY_KV,
    RR_INDEX_KEY as RR_INDEX_KV,
    SELECTION_MODE_KEY as SELECTION_MODE_KV,
    CopyLibraryService,
    CopyLibraryStore,
    parse_hashtags,
)
from xop.db import Database


def build_copy_library(
    cfg: AppConfig,
    db: Database,
    ai: ContentGenerator,
) -> CopyLibraryService:
    legacy_path = db.path if cfg.copy_library.migrate_from_operator_db else None
    store = CopyLibraryStore(
        cfg.resolve_path(cfg.copy_library.db_path),
        legacy_db_path=legacy_path,
    )
    account = cfg.normalized_account
    return CopyLibraryService(
        store=store,
        generator=ai,
        account=account,
        max_chars=cfg.autopost.max_chars,
        default_hashtags=cfg.autopost.hashtags,
        ai_enabled=cfg.ai.provider.lower().strip() in ("agy", "codex", "anthropic"),
        usage_counter=lambda now_ts=None: db.count_posts_by_category_today(
            account, now_ts=now_ts
        ),
    )


class CopyLibrary(CopyLibraryService):
    """Compatibility alias constructing a standalone CopyLibraryStore automatically."""

    def __init__(self, cfg: AppConfig, db: Database, ai: ContentGenerator) -> None:
        legacy_path = db.path if cfg.copy_library.migrate_from_operator_db else None
        store = CopyLibraryStore(
            cfg.resolve_path(cfg.copy_library.db_path),
            legacy_db_path=legacy_path,
        )
        account = cfg.normalized_account
        super().__init__(
            store=store,
            generator=ai,
            account=account,
            max_chars=cfg.autopost.max_chars,
            default_hashtags=cfg.autopost.hashtags,
            ai_enabled=cfg.ai.provider.lower().strip() in ("agy", "codex", "anthropic"),
            usage_counter=lambda now_ts=None: db.count_posts_by_category_today(
                account, now_ts=now_ts
            ),
        )


__all__ = [
    "CopyLibrary",
    "CopyLibraryService",
    "CopyLibraryStore",
    "DEFAULT_CATEGORIES",
    "DEFAULT_GROWTH_HASHTAGS",
    "DEFAULT_ITEMS",
    "LAST_CATEGORY_KV",
    "RR_INDEX_KV",
    "SELECTION_MODE_KV",
    "build_copy_library",
    "parse_hashtags",
]
