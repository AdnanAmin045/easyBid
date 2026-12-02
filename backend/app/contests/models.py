from datetime import datetime

from sqlalchemy import BigInteger, Boolean, Float, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base, UTCDateTime, utcnow


class ContestStatus:
    NEW = "new"  # found, nothing prepared yet
    DRAFTED = "drafted"  # the work or its plan is prepared
    SUBMITTED = "submitted"  # you entered it on Freelancer yourself
    WON = "won"
    LOST = "lost"
    DISMISSED = "dismissed"  # not for you

    OPEN = (NEW, DRAFTED)
    ENTERED = (SUBMITTED, WON, LOST)


class Contest(Base):
    __tablename__ = "contests"

    # Freelancer contest id
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    title: Mapped[str] = mapped_column(String(500))
    description: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str] = mapped_column(String(500), default="")
    type: Mapped[str] = mapped_column(String(30), default="")  # guaranteed, prepaid, ...
    currency: Mapped[str] = mapped_column(String(10), default="USD")
    prize: Mapped[float] = mapped_column(Float, default=0)
    prize_usd: Mapped[float] = mapped_column(Float, default=0, index=True)
    skills: Mapped[list] = mapped_column(JSONB, default=list)
    skill_ids: Mapped[list] = mapped_column(JSONB, default=list)
    categories: Mapped[list] = mapped_column(JSONB, default=list)
    upgrades: Mapped[list] = mapped_column(JSONB, default=list)
    entry_count: Mapped[int] = mapped_column(Integer, default=0)
    ai_forbidden: Mapped[bool] = mapped_column(Boolean, default=False)  # the brief rules out AI-made work
    posted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    ends_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)

    status: Mapped[str] = mapped_column(String(20), default=ContestStatus.NEW, index=True)
    draft: Mapped[dict | None] = mapped_column(JSONB)  # see service.Draft
    drafted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)
