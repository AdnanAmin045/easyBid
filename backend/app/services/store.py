"""Small helpers over the app_config and event_logs tables."""

import copy
import logging
import time

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.models import AppConfig, EventLog
from app.schemas import AppSettings

logger = logging.getLogger("easybid")

SETTINGS = "settings"
ACCOUNT = "account"
RUNTIME = "runtime"
RESTRICTIONS = "restrictions"
AI_USAGE = "ai_usage"  # {"day": "2026-12-14", "used": {"outreach": 12, ...}}: AI calls today per purpose


# Settings the loops read many times a minute but people change rarely. Each read is sent from the database, and that
# traffic (egress) is billed, so they are kept here for a little while. A change made in this process is seen at once;
# one made by another process within CACHE_SECONDS. State the loops coordinate through (runtime, claims) is never kept.
CACHED_KEYS = {SETTINGS, ACCOUNT, "outreach_settings", "jobs_settings"}
CACHE_SECONDS = 30.0
_cache: dict[str, tuple[float, dict]] = {}
_generation = 0  # moves on every change, so a read that raced a save does not keep the old value


def _forget(keys) -> None:
    global _generation
    _generation += 1
    for key in keys:
        _cache.pop(key, None)


def clear_config_cache() -> None:
    _forget(list(_cache))


@event.listens_for(Session, "after_commit")
def _forget_committed(session: Session) -> None:
    if keys := session.info.pop("config_changed", None):
        _forget(keys)


async def get_config(session: AsyncSession, key: str) -> dict:
    # A key this session has changed is read from the session itself, and not kept until it is committed.
    cacheable = key in CACHED_KEYS and key not in session.info.get("config_changed", ())
    hit = _cache.get(key) if cacheable else None
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return copy.deepcopy(hit[1])
    generation = _generation
    row = await session.get(AppConfig, key)
    value = dict(row.value) if row else {}
    if cacheable and generation == _generation:
        _cache[key] = (time.monotonic(), copy.deepcopy(value))
    return value


async def set_config(session: AsyncSession, key: str, value: dict) -> None:
    _forget([key])
    session.info.setdefault("config_changed", set()).add(key)
    row = await session.get(AppConfig, key)
    if row:
        row.value = value
    else:
        session.add(AppConfig(key=key, value=value))


async def get_settings(session: AsyncSession) -> AppSettings:
    return AppSettings(**await get_config(session, SETTINGS))


async def save_settings(session: AsyncSession, settings: AppSettings) -> None:
    await set_config(session, SETTINGS, settings.model_dump())


async def sync_ai_usage(session: AsyncSession, llm, saved: dict | None) -> dict:
    """Give the AI client today's limits from Settings, and save its counts when they changed.

    `saved` is what this process last saved (None at start, when the saved counts are read back instead),
    so a restart does not reset them. Returns what is saved now.
    """
    llm.limits = (await get_settings(session)).ai_limits()
    if saved is None:
        llm.restore(await get_config(session, AI_USAGE))
        return llm.usage()
    usage = llm.usage()
    if usage != saved:
        await set_config(session, AI_USAGE, usage)
        await session.commit()
    return usage


def log_event(session: AsyncSession, event: str, message: str, level: str = "info", project_id: int | None = None):
    logger.log(logging.getLevelName(level.upper()), "%s: %s", event, message)
    session.add(EventLog(event=event, message=message, level=level, project_id=project_id))
