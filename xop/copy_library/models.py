from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol


def parse_hashtags(raw: str | list[str] | None) -> list[str]:
    if not raw:
        return []
    tokens = raw if isinstance(raw, list) else re.split(r"[\s,，]+", str(raw).strip())
    result: list[str] = []
    seen: set[str] = set()
    for t in tokens:
        s = (t or "").strip()
        if not s:
            continue
        if not s.startswith("#"):
            s = f"#{s}"
        if s.lower() not in seen:
            seen.add(s.lower())
            result.append(s)
    return result[:5]


class CopyTextGenerator(Protocol):
    """Minimal protocol required by the standalone copy library for AI-backed modes."""

    async def generate_post_with_meta(
        self,
        recent_texts: list[str],
        *,
        extra_hint: str = "",
        hashtags_override: list[str] | None = None,
    ) -> dict[str, Any]: ...

    async def rewrite_library_copy(
        self,
        *,
        seed_text: str,
        category_name: str,
        extra_hint: str = "",
        hashtags_override: list[str] | None = None,
    ) -> tuple[str, str]: ...


@dataclass
class CopyCategory:
    slug: str
    name: str
    description: str = ""
    mode: str = "library"
    enabled: bool = True
    weight: int = 10
    min_per_day: int = 0
    max_per_day: int = 0
    hashtags: str = ""
    prompt_hint: str = ""
    sort_order: int = 100
    updated_at: float = 0.0
    item_count: int = 0
    active_item_count: int = 0


@dataclass
class CopyItem:
    id: int
    category_slug: str
    text: str
    enabled: bool = True
    use_count: int = 0
    last_used_at: float | None = None
    created_at: float = 0.0


@dataclass
class GenerationResult:
    text: str
    source: str
    chars: int
    category_slug: str
    category_name: str
    category_mode: str = "ai_live"
    hashtags: str = ""
    library_item_id: int | None = None
    brief_date: str = ""
    brief_title: str = ""
    headlines: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "source": self.source,
            "chars": self.chars,
            "brief_date": self.brief_date,
            "brief_title": self.brief_title,
            "headlines": self.headlines,
            "errors": self.errors,
            "category_slug": self.category_slug,
            "category_name": self.category_name,
            "category_mode": self.category_mode,
            "hashtags": self.hashtags,
            "library_item_id": self.library_item_id,
        }
