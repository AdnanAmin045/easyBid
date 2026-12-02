from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ContestSettings(BaseModel):
    """Stored as one JSON document under "contest_settings"."""

    auto_fetch: bool = False  # look for new contests by itself
    interval_minutes: int = Field(30, ge=10, le=1440)
    auto_draft: bool = False  # prepare a draft for eligible open contests
    auto_draft_min_prize_usd: float = Field(100, ge=0)
    auto_draft_guaranteed_only: bool = True
    auto_drafts_per_day: int = Field(3, ge=1, le=20)
    alerts: bool = True  # Telegram message for new contests that pass the two rules below
    alert_min_prize_usd: float = Field(50, ge=0)
    alert_guaranteed_only: bool = True


class ContestOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    description: str
    url: str
    type: str
    currency: str
    prize: float
    prize_usd: float
    skills: list[str]
    categories: list[str]
    upgrades: list[str]
    entry_count: int
    ai_forbidden: bool
    posted_at: datetime | None
    ends_at: datetime | None
    status: str
    draft: dict | None
    drafted_at: datetime | None
    notes: str


class ContestPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["new", "drafted", "submitted", "won", "lost", "dismissed"] | None = None
    notes: str | None = Field(None, max_length=5000)


class DraftIn(BaseModel):
    instructions: str = Field("", max_length=2000)


class Summary(BaseModel):
    open: int
    drafted: int
    submitted: int
    won: int
    won_usd: float
    last_fetched_at: datetime | None
    last_error: str
    settings: ContestSettings


class RefreshOut(BaseModel):
    fetched: int
    new: int
