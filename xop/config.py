from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_PATH = os.environ.get("XOP_CONFIG", "config.me.yaml")


@dataclass
class BrowserConfig:
    cdp_url: str = "http://127.0.0.1:46360"
    handle_cache_seconds: int = 300
    navigation_timeout_ms: int = 30000
    action_timeout_ms: int = 20000


@dataclass
class RateLimitConfig:
    post_interval_seconds: int = 120
    reply_interval_seconds: int = 30
    follow_interval_seconds: int = 45
    any_action_interval_seconds: int = 20
    jitter_min_seconds: int = 0
    jitter_max_seconds: int = 45


@dataclass
class AutopostConfig:
    enabled: bool = True
    max_per_day: int = 6
    windows_per_day: int = 6
    edge_padding_seconds: int = 120
    grace_seconds: int = 600
    max_chars: int = 500
    hashtags: list[str] = field(default_factory=list)
    topics: list[str] = field(
        default_factory=lambda: [
            "纳斯达克与纳指100走势与市场广度",
            "Mag7与AI算力半导体产业链最新动态",
            "美联储政策预期与美债收益率变化",
            "重点美股财报、指引与估值复盘",
            "本周关键宏观日程与交易纪律观察",
        ]
    )


@dataclass
class MarketBriefConfig:
    enabled: bool = True
    brief_dir: str = "data/briefs"
    schedule_times: list[str] = field(default_factory=lambda: ["05:30", "08:00", "20:30"])
    max_age_hours: float = 16.0
    max_chars: int = 4000
    timeout_seconds: int = 240
    reasoning_effort: str = "low"
    model: str = ""
    grace_minutes: int = 90


@dataclass
class NewsConfig:
    enabled: bool = True
    investcool_daily_dir: str = ""  # Deprecated: decoupled; briefs now live in market_brief.brief_dir
    brief_max_age_hours: int = 16
    brief_max_chars: int = 4000
    rss_cache_seconds: int = 1200
    rss_timeout_seconds: int = 10
    max_headlines: int = 10
    proxy_url: str = "http://127.0.0.1:20172"
    rss_feeds: list[dict[str, str]] = field(
        default_factory=lambda: [
            {
                "name": "Yahoo Finance",
                "url": "https://feeds.finance.yahoo.com/rss/2.0/headline?s=%5EIXIC,QQQ,NVDA,MSFT,AAPL,TSLA,GOOG,META,AMZN,MU&region=US&lang=en-US",
            },
            {
                "name": "CNBC Markets",
                "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114",
            },
            {
                "name": "CNBC Tech",
                "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=19854910",
            },
        ]
    )


@dataclass
class FollowConfig:
    enabled: bool = True
    old_followers_enabled: bool = False  # Hard guard: only follow back new followers from notifications
    max_per_day: int = 30
    daily_total_stop: int = 500
    poll_every_seconds: int = 60
    reconcile_every_minutes: int = 0  # Disabled when old_followers_enabled is False
    max_per_tick: int = 2
    max_attempts: int = 3
    retry_backoff_seconds: list[int] = field(default_factory=lambda: [600, 1200])
    circuit_breaker_min_seconds: int = 3600
    circuit_breaker_max_seconds: int = 21600
    skip_keywords: list[str] = field(
        default_factory=lambda: [
            "bot",
            "airdrop",
            "空投",
            "返利",
            "crypto giveaway",
            "free mint",
            "dm for promo",
            "私信领",
        ]
    )


@dataclass
class ReplyConfig:
    enabled: bool = True
    max_per_day: int = 20
    max_per_user_per_day: int = 2
    max_age_hours: int = 24
    min_text_length: int = 2
    fallback_scan_every_minutes: int = 10
    fallback_recent_posts: int = 3
    retry_failed_every_minutes: int = 15
    retry_failed_lookback_hours: int = 6
    max_retries: int = 1
    skip_authors: list[str] = field(default_factory=lambda: ["grok"])
    spam_keywords: list[str] = field(
        default_factory=lambda: [
            "telegram",
            "t.me",
            "加微信",
            "vx:",
            "空投",
            "airdrop",
            "返利",
            "带单",
            "稳赚",
            "whatsapp",
            "free crypto",
            "dm me",
            "click link",
        ]
    )


@dataclass
class AIConfig:
    provider: str = "agy"  # agy | codex | anthropic | template
    agy_bin: str = "/root/.local/bin/agy"
    agy_model: str = "gemini-helium-medium"
    agy_timeout_seconds: int = 120
    agy_workdir: str = "/tmp/xop-agy-empty"
    codex_bin: str = "/root/.nvm/versions/node/v24.14.0/bin/codex"
    codex_model: str = ""
    codex_reasoning_effort: str = "low"
    codex_timeout_seconds: int = 90
    codex_search: bool = True
    codex_search_timeout_seconds: int = 150
    codex_search_for_replies: bool = False
    codex_workdir: str = "/tmp/xop-codex-empty"
    proxy_url: str = "http://127.0.0.1:20172"
    anthropic_base_url: str = "https://api.anthropic.com"
    anthropic_model: str = "claude-3-5-haiku-latest"
    anthropic_timeout_seconds: int = 25
    secrets_env_file: str = ".secrets/ai.env"


@dataclass
class AnalyticsConfig:
    enabled: bool = True
    profile_interval_hours: float = 4.0
    metrics_interval_hours: float = 4.0
    metrics_lookback_hours: float = 72.0
    metrics_max_posts_per_run: int = 12


@dataclass
class DiscoveryConfig:
    enabled: bool = True
    max_followers_gate: int = 1000
    snapshot_max_age_hours: float = 24.0
    require_approval: bool = True
    max_per_day: int = 5
    min_interval_seconds: int = 1800
    scan_every_minutes: int = 60
    active_hours: str = "08:30-23:30"
    seed_accounts: list[str] = field(default_factory=list)
    accounts_per_scan: int = 3
    max_post_age_hours: float = 6.0
    min_likes: int = 5
    min_views: int = 0
    author_cooldown_hours: float = 72.0
    verified_only: bool = True
    circuit_breaker_seconds: int = 86400
    max_consecutive_failures: int = 2
    skip_authors: list[str] = field(default_factory=lambda: ["grok"])
    forbidden_reply_phrases: list[str] = field(
        default_factory=lambda: [
            "互关",
            "回关",
            "关注我",
            "看我主页",
            "点我主页",
            "follow back",
            "follow me",
            "check my profile",
            "dm me",
            "私信",
            "加微信",
            "vx:",
            "telegram",
            "t.me",
            "空投",
            "带单",
            "稳赚",
        ]
    )
    spam_keywords: list[str] = field(
        default_factory=lambda: [
            "telegram",
            "t.me",
            "加微信",
            "vx:",
            "空投",
            "airdrop",
            "返利",
            "带单",
            "稳赚",
            "whatsapp",
            "free crypto",
            "click link",
            "giveaway",
        ]
    )


@dataclass
class CopyLibraryConfig:
    db_path: str = "data/copy_library.db"
    migrate_from_operator_db: bool = True


@dataclass
class WebConfig:
    host: str = "127.0.0.1"
    port: int = 8787
    base_path: str = "/xop"
    token_env: str = "XOP_WEB_TOKEN"
    token_file: str = ".secrets/web_token"


@dataclass
class AppConfig:
    account: str = ""
    dry_run: bool = True
    timezone: str = "Asia/Shanghai"
    tick_seconds: int = 10
    db_path: str = "data/operator.db"
    browser: BrowserConfig = field(default_factory=BrowserConfig)
    rate_limit: RateLimitConfig = field(default_factory=RateLimitConfig)
    autopost: AutopostConfig = field(default_factory=AutopostConfig)
    news: NewsConfig = field(default_factory=NewsConfig)
    market_brief: MarketBriefConfig = field(default_factory=MarketBriefConfig)
    follow: FollowConfig = field(default_factory=FollowConfig)
    reply: ReplyConfig = field(default_factory=ReplyConfig)
    ai: AIConfig = field(default_factory=AIConfig)
    analytics: AnalyticsConfig = field(default_factory=AnalyticsConfig)
    discovery: DiscoveryConfig = field(default_factory=DiscoveryConfig)
    copy_library: CopyLibraryConfig = field(default_factory=CopyLibraryConfig)
    web: WebConfig = field(default_factory=WebConfig)
    config_path: str = DEFAULT_CONFIG_PATH

    @property
    def normalized_account(self) -> str:
        return self.account.strip().lstrip("@")

    def resolve_path(self, rel_or_abs: str) -> Path:
        p = Path(rel_or_abs)
        if p.is_absolute():
            return p
        base = Path(self.config_path).resolve().parent
        return (base / p).resolve()


def _merge_dataclass(cls: type[Any], raw: dict[str, Any] | None) -> Any:
    if not raw:
        return cls()
    valid = {f for f in cls.__dataclass_fields__}
    filtered = {k: v for k, v in raw.items() if k in valid}
    return cls(**filtered)


def load_config(path: str | Path | None = None) -> AppConfig:
    cfg_path = Path(path or DEFAULT_CONFIG_PATH)
    data: dict[str, Any] = {}
    if cfg_path.exists():
        loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded

    cfg = AppConfig(
        account=str(data.get("account", "") or ""),
        dry_run=bool(data.get("dry_run", True)),
        timezone=str(data.get("timezone", "Asia/Shanghai")),
        tick_seconds=max(5, int(data.get("tick_seconds", 10))),
        db_path=str(data.get("db_path", "data/operator.db")),
        browser=_merge_dataclass(BrowserConfig, data.get("browser")),
        rate_limit=_merge_dataclass(RateLimitConfig, data.get("rate_limit")),
        autopost=_merge_dataclass(AutopostConfig, data.get("autopost")),
        news=_merge_dataclass(NewsConfig, data.get("news")),
        market_brief=_merge_dataclass(MarketBriefConfig, data.get("market_brief")),
        follow=_merge_dataclass(FollowConfig, data.get("follow")),
        reply=_merge_dataclass(ReplyConfig, data.get("reply")),
        ai=_merge_dataclass(AIConfig, data.get("ai")),
        analytics=_merge_dataclass(AnalyticsConfig, data.get("analytics")),
        discovery=_merge_dataclass(DiscoveryConfig, data.get("discovery")),
        copy_library=_merge_dataclass(CopyLibraryConfig, data.get("copy_library")),
        web=_merge_dataclass(WebConfig, data.get("web")),
        config_path=str(cfg_path.resolve()),
    )
    # Enforce hard invariant: if old_followers_enabled is False, reconcile scan stays off
    if not cfg.follow.old_followers_enabled:
        cfg.follow.reconcile_every_minutes = 0
    return cfg


def load_env_file(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not path.exists():
        return result
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k:
            result[k] = v
    return result
