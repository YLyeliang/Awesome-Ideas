from __future__ import annotations

from contextlib import asynccontextmanager

from xop.ai import ContentGenerator
from xop.analytics import AnalyticsEngine
from xop.autopost import Autoposter
from xop.browser import BrowserSession
from xop.config import load_config
from xop.db import Database
from xop.discovery import DiscoveryEngine
from xop.engage import EngageEngine
from xop.library import build_copy_library
from xop.market_brief import MarketBriefGenerator
from xop.publisher import Publisher
from xop.scheduler import Scheduler
from xop.service import Operator
from xop.web import create_web_app

cfg = load_config()
db = Database(cfg.resolve_path(cfg.db_path), tz_name=cfg.timezone)
session = BrowserSession(cfg)
publisher = Publisher(session)
ai = ContentGenerator(cfg)
library = build_copy_library(cfg, db, ai)
if library.store.migrated_from_legacy:
    db.log_event(
        cfg.normalized_account,
        f"文案库已独立迁移至 {library.store.path.name}：{library.store.migration_summary}",
        category="system",
    )
operator = Operator(cfg, db, session, publisher)
autoposter = Autoposter(cfg, db, ai, operator, library=library)
engage = EngageEngine(cfg, db, ai, publisher, operator)
analytics = AnalyticsEngine(cfg, db, publisher)
discovery = DiscoveryEngine(cfg, db, ai, publisher, analytics)
brief_gen = MarketBriefGenerator(cfg, db)
scheduler = Scheduler(
    cfg,
    db,
    operator,
    autoposter,
    engage,
    analytics=analytics,
    discovery=discovery,
    brief_gen=brief_gen,
)

app = create_web_app(cfg, db, scheduler)


@asynccontextmanager
async def _lifespan(_app):
    scheduler.start()
    try:
        yield
    finally:
        await scheduler.stop()
        await session.close()
        library.close()
        db.close()


app.router.lifespan_context = _lifespan
