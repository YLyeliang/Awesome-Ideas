from __future__ import annotations

import random
from typing import Any, Callable

from xop.content import normalize_for_dedup, sanitize_post
from xop.copy_library.models import CopyTextGenerator, parse_hashtags
from xop.copy_library.store import CopyLibraryStore

SELECTION_MODE_KEY = "autopost_selection_mode"
LAST_CATEGORY_KEY = "last_post_category"
RR_INDEX_KEY = "autopost_rr_index"

UsageCounterFn = Callable[[float | None], dict[str, int]]


class CopyLibraryService:
    """Decoupled copy library domain service with its own SQLite store and pluggable AI generator."""

    def __init__(
        self,
        *,
        store: CopyLibraryStore,
        generator: CopyTextGenerator,
        account: str,
        max_chars: int = 500,
        default_hashtags: list[str] | None = None,
        ai_enabled: bool = True,
        usage_counter: UsageCounterFn | None = None,
    ) -> None:
        self.store = store
        self.generator = generator
        self.account = account.strip().lstrip("@")
        self.max_chars = max_chars
        self.default_hashtags = list(default_hashtags or [])
        self.ai_enabled = ai_enabled
        self._usage_counter = usage_counter or (lambda _now_ts: {})
        self._rng = random.Random()

    def close(self) -> None:
        self.store.close()

    def _today_usage(self, now_ts: float | None = None) -> dict[str, int]:
        try:
            return dict(self._usage_counter(now_ts) or {})
        except Exception:
            return {}

    def get_selection_mode(self) -> str:
        return (
            self.store.get_meta(f"{SELECTION_MODE_KEY}:{self.account}", "random_weighted")
            or "random_weighted"
        ).strip()

    def set_selection_mode(self, mode: str) -> str:
        m = (mode or "random_weighted").strip()
        if m not in ("random_weighted", "round_robin") and not m.startswith("single:"):
            raise ValueError(f"Unsupported selection mode: {m}")
        self.store.set_meta(f"{SELECTION_MODE_KEY}:{self.account}", m)
        return m

    def get_category(self, slug: str) -> dict[str, Any] | None:
        return self.store.get_category(slug)

    def resolve_hashtags(self, category_slug: str) -> list[str]:
        cat_obj = self.store.get_category(category_slug)
        cat_tags = parse_hashtags(cat_obj.get("hashtags")) if cat_obj else []
        return cat_tags if cat_tags else list(self.default_hashtags)

    def list_items(self, category_slug: str | None = None) -> list[dict[str, Any]]:
        items = self.store.list_copy_items(category_slug)
        for i in items:
            i["enabled"] = bool(i["enabled"])
        return items

    def upsert_category(self, **kwargs: Any) -> None:
        self.store.upsert_category(**kwargs)

    def update_category(self, slug: str, fields: dict[str, Any]) -> bool:
        return self.store.update_category(slug, fields)

    def add_item(self, category_slug: str, text: str, *, enabled: bool = True) -> int:
        return self.store.add_copy_item(category_slug, text, enabled=enabled)

    def update_item(
        self, item_id: int, *, text: str | None = None, enabled: bool | None = None
    ) -> bool:
        return self.store.update_copy_item(item_id, text=text, enabled=enabled)

    def delete_item(self, item_id: int) -> bool:
        return self.store.delete_copy_item(item_id)

    def apply_performance_weights(self, weights_by_slug: dict[str, int]) -> int:
        """Extension hook for Phase 2 analytics feedback to tune category weights."""
        updated = 0
        for slug, weight in weights_by_slug.items():
            if self.store.update_category(slug, {"weight": max(1, int(weight))}):
                updated += 1
        return updated

    def select_category(
        self,
        *,
        remaining_windows_today: int = 1,
        now_ts: float | None = None,
        explicit_slug: str | None = None,
    ) -> dict[str, Any] | None:
        cats = self.store.list_categories()
        if not cats:
            return None

        by_slug = {c["slug"]: c for c in cats}
        if explicit_slug:
            return by_slug.get(explicit_slug)

        enabled = [c for c in cats if c["enabled"]]
        if not enabled:
            return None

        eligible_pool: list[dict[str, Any]] = []
        counts = self._today_usage(now_ts)
        for c in enabled:
            if c["mode"] in ("library", "hybrid") and int(c.get("active_item_count") or 0) == 0:
                continue
            max_day = int(c.get("max_per_day") or 0)
            used = counts.get(c["slug"], 0)
            if max_day > 0 and used >= max_day:
                continue
            eligible_pool.append(c)

        if not eligible_pool:
            ai_live = [c for c in enabled if c["mode"] == "ai_live"]
            return ai_live[0] if ai_live else enabled[0]

        sel_mode = self.get_selection_mode()
        if sel_mode.startswith("single:"):
            target = sel_mode.split(":", 1)[1].strip()
            for c in eligible_pool:
                if c["slug"] == target:
                    return c
            return eligible_pool[0]

        # Enforce min_per_day catch-up so guaranteed categories hit daily quota
        urgent: list[dict[str, Any]] = []
        total_needed = 0
        for c in eligible_pool:
            min_day = int(c.get("min_per_day") or 0)
            used = counts.get(c["slug"], 0)
            need = max(0, min_day - used)
            if need > 0:
                urgent.append(c)
                total_needed += need
        if urgent and total_needed >= max(1, remaining_windows_today):
            urgent.sort(key=lambda x: (int(x.get("sort_order") or 100), x["slug"]))
            return urgent[0]

        if sel_mode == "round_robin":
            idx = self.store.get_meta_int(f"{RR_INDEX_KEY}:{self.account}", 0)
            chosen = eligible_pool[idx % len(eligible_pool)]
            self.store.set_meta(f"{RR_INDEX_KEY}:{self.account}", idx + 1)
            return chosen

        last_slug = self.store.get_meta(f"{LAST_CATEGORY_KEY}:{self.account}", "")
        candidates = eligible_pool
        if len(eligible_pool) > 1 and last_slug:
            filtered = [c for c in eligible_pool if c["slug"] != last_slug]
            if filtered:
                candidates = filtered

        weights = [max(1, int(c.get("weight") or 1)) for c in candidates]
        return self._rng.choices(candidates, weights=weights, k=1)[0]

    def pick_library_item(
        self, category_slug: str, avoid_texts: list[str] | None = None
    ) -> dict[str, Any] | None:
        items = [i for i in self.store.list_copy_items(category_slug) if i["enabled"]]
        if not items:
            return None
        avoid_norm = {normalize_for_dedup(t) for t in (avoid_texts or []) if t}
        fresh = [i for i in items if normalize_for_dedup(i["text"]) not in avoid_norm]
        pool = fresh if fresh else items
        min_uses = min(int(i["use_count"] or 0) for i in pool)
        least_used = [i for i in pool if int(i["use_count"] or 0) == min_uses]
        return self._rng.choice(least_used)

    async def generate_for_category(
        self,
        *,
        recent_texts: list[str],
        explicit_slug: str | None = None,
        remaining_windows_today: int = 1,
        commit_usage: bool = True,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        cat = self.select_category(
            remaining_windows_today=remaining_windows_today,
            now_ts=now_ts,
            explicit_slug=explicit_slug,
        )
        if not cat:
            meta = await self.generator.generate_post_with_meta(recent_texts)
            return {
                **meta,
                "category_slug": "market_brief",
                "category_name": "实时市场锦报",
                "library_item_id": None,
            }

        slug = str(cat["slug"])
        name = str(cat["name"])
        mode = str(cat["mode"])
        hint = str(cat.get("prompt_hint") or "")
        cat_tags = parse_hashtags(cat.get("hashtags"))
        effective_tags = cat_tags if cat_tags else self.default_hashtags

        if mode == "ai_live":
            meta = await self.generator.generate_post_with_meta(
                recent_texts, extra_hint=hint, hashtags_override=effective_tags
            )
            if commit_usage:
                self.store.set_meta(f"{LAST_CATEGORY_KEY}:{self.account}", slug)
            return {
                **meta,
                "category_slug": slug,
                "category_name": name,
                "category_mode": mode,
                "hashtags": " ".join(effective_tags),
                "library_item_id": None,
            }

        item = self.pick_library_item(slug, avoid_texts=recent_texts)
        if not item:
            meta = await self.generator.generate_post_with_meta(
                recent_texts, extra_hint=hint, hashtags_override=effective_tags
            )
            if commit_usage:
                self.store.set_meta(f"{LAST_CATEGORY_KEY}:{self.account}", slug)
            return {
                **meta,
                "category_slug": slug,
                "category_name": name,
                "category_mode": mode,
                "hashtags": " ".join(effective_tags),
                "library_item_id": None,
            }

        if commit_usage:
            self.store.mark_copy_item_used(int(item["id"]))
            self.store.set_meta(f"{LAST_CATEGORY_KEY}:{self.account}", slug)

        base_text = sanitize_post(item["text"], effective_tags, max_chars=self.max_chars)
        if mode == "hybrid" and self.ai_enabled:
            rewritten, src = await self.generator.rewrite_library_copy(
                seed_text=base_text,
                category_name=name,
                extra_hint=hint,
                hashtags_override=effective_tags,
            )
            return {
                "text": rewritten,
                "source": f"hybrid:{src}",
                "chars": len(rewritten),
                "brief_date": "",
                "brief_title": "",
                "headlines": [],
                "errors": [],
                "category_slug": slug,
                "category_name": name,
                "category_mode": mode,
                "hashtags": " ".join(effective_tags),
                "library_item_id": int(item["id"]),
            }

        return {
            "text": base_text,
            "source": f"library:{slug}#{item['id']}",
            "chars": len(base_text),
            "brief_date": "",
            "brief_title": "",
            "headlines": [],
            "errors": [],
            "category_slug": slug,
            "category_name": name,
            "category_mode": mode,
            "hashtags": " ".join(effective_tags),
            "library_item_id": int(item["id"]),
        }

    def category_summary(self, now_ts: float | None = None) -> dict[str, Any]:
        counts = self._today_usage(now_ts)
        cats = self.store.list_categories()
        for c in cats:
            c["used_today"] = counts.get(c["slug"], 0)
            c["enabled"] = bool(c["enabled"])
        return {
            "selection_mode": self.get_selection_mode(),
            "db_path": str(self.store.path),
            "categories": cats,
        }
