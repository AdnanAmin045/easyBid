"""HTTP API of the contests tab, under /api/contests. Entering a contest is done by hand on Freelancer."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import services
from app.contests import schemas, service
from app.contests.models import Contest, ContestStatus
from app.db import get_session
from app.models import utcnow
from app.pagination import Page, PageParams, contains, paginate
from app.security import require_user
from app.services import store
from app.services.freelancer import FreelancerError
from app.services.llm import LLMError
from app.services.pipeline import Services

router = APIRouter(prefix="/api/contests", dependencies=[Depends(require_user)])

STILL_OPEN = or_(Contest.ends_at.is_(None), Contest.ends_at > func.now())


async def _contest(session: AsyncSession, contest_id: int) -> Contest:
    contest = await session.get(Contest, contest_id)
    if contest is None:
        raise HTTPException(404, "Contest not found")
    return contest


@router.get("", response_model=Page[schemas.ContestOut])
async def list_contests(
    view: Literal["open", "drafted", "entered", "dismissed", "all"] = "open",
    category: str = "",
    guaranteed: bool = False,
    mine: bool = False,
    min_prize: float = 0,
    sort: Literal["new", "prize", "ending", "entries"] = "new",
    params: PageParams = Depends(),
    session: AsyncSession = Depends(get_session),
):
    query = select(Contest)
    if view == "open":
        query = query.where(Contest.status.in_(ContestStatus.OPEN), STILL_OPEN)
    elif view == "drafted":
        query = query.where(Contest.status == ContestStatus.DRAFTED, STILL_OPEN)
    elif view == "entered":
        query = query.where(Contest.status.in_(ContestStatus.ENTERED))
    elif view == "dismissed":
        query = query.where(Contest.status == ContestStatus.DISMISSED)
    if category:
        query = query.where(Contest.categories.contains([category]))
    if guaranteed:
        query = query.where(Contest.type == "guaranteed")
    if min_prize > 0:
        query = query.where(Contest.prize_usd >= min_prize)
    if mine:
        skill_ids = (await store.get_settings(session)).skill_ids
        query = query.where(or_(False, *(Contest.skill_ids.contains([i]) for i in skill_ids)))
    if params.q:
        query = query.where(contains(params.q, Contest.title, Contest.description))
    order = {
        "new": Contest.posted_at.desc().nulls_last(),
        "prize": Contest.prize_usd.desc(),
        "ending": Contest.ends_at.asc().nulls_last(),
        "entries": Contest.entry_count.asc(),
    }[sort]
    return await paginate(session, query.order_by(order, Contest.id.desc()), params)


@router.get("/summary", response_model=schemas.Summary)
async def summary(session: AsyncSession = Depends(get_session)):
    async def count(*where) -> int:
        return await session.scalar(select(func.count()).select_from(Contest).where(*where)) or 0

    state = await store.get_config(session, service.STATE_KEY)
    return schemas.Summary(
        open=await count(Contest.status.in_(ContestStatus.OPEN), STILL_OPEN),
        drafted=await count(Contest.status == ContestStatus.DRAFTED, STILL_OPEN),
        submitted=await count(Contest.status.in_(ContestStatus.ENTERED)),
        won=await count(Contest.status == ContestStatus.WON),
        won_usd=await session.scalar(select(func.coalesce(func.sum(Contest.prize_usd), 0)).where(Contest.status == ContestStatus.WON)) or 0,
        last_fetched_at=state.get("last_fetched_at"),
        last_error=state.get("last_error", ""),
        settings=await service.settings(session),
    )


@router.put("/settings", response_model=schemas.ContestSettings)
async def save_settings(body: schemas.ContestSettings, session: AsyncSession = Depends(get_session)):
    await store.set_config(session, service.SETTINGS_KEY, body.model_dump())
    await session.commit()
    return body


@router.post("/refresh", response_model=schemas.RefreshOut)
async def refresh(sv: Services = Depends(services)):
    try:
        fetched, new = await service.refresh(sv, utcnow())
    except FreelancerError as e:
        raise HTTPException(502, f"Freelancer did not answer: {e}") from e
    return schemas.RefreshOut(fetched=fetched, new=new)


@router.get("/{contest_id}", response_model=schemas.ContestOut)
async def get_contest(contest_id: int, session: AsyncSession = Depends(get_session)):
    return await _contest(session, contest_id)


@router.post("/{contest_id}/draft", response_model=schemas.ContestOut)
async def draft(contest_id: int, body: schemas.DraftIn, sv: Services = Depends(services)):
    try:
        contest = await service.write_draft(sv, contest_id, body.instructions)
    except LLMError as e:
        raise HTTPException(502, f"The AI could not prepare this one: {e}") from e
    if contest is None:
        raise HTTPException(404, "Contest not found")
    return contest


@router.patch("/{contest_id}", response_model=schemas.ContestOut)
async def update_contest(contest_id: int, body: schemas.ContestPatch, session: AsyncSession = Depends(get_session)):
    contest = await _contest(session, contest_id)
    if body.status is not None:
        contest.status = body.status
    if body.notes is not None:
        contest.notes = body.notes
    await session.commit()
    return contest
