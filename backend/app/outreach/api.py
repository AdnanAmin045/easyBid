"""HTTP API of the Outreach service, under /api/outreach."""

import csv
import io
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from pydantic import ValidationError
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_env
from app.db import get_session
from app.jobs import gmail as gmail_lib
from app.jobs import accounts
from app.jobs.api import JobServices, job_services
from app.jobs.gmail import Attachment, GmailError
from app.jobs.mailbox import DRY_RUN, open_mailbox
from app.jobs.models import GmailAccount, JobResume
from app.models import utcnow
from app.outreach import engine, importer, leads, render, replies, sample, verify, writer
from app.outreach import schemas
from app.outreach.models import (
    Campaign,
    CampaignStatus,
    LeadStage,
    OutreachReply,
    OutreachTemplate,
    Recipient,
    RecipientStatus,
    ReplyStatus,
    Suppression,
)
from app.pagination import Page, PageParams, contains, paginate
from app.security import require_user
from app.services import store
from app.services.llm import LLMError

MAX_IMPORT = 5000
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_RECIPIENTS = 20000
EDITABLE_RECIPIENT = (RecipientStatus.PENDING, RecipientStatus.FAILED, RecipientStatus.SKIPPED)

router = APIRouter(prefix="/api/outreach", dependencies=[Depends(require_user)])


def _log(session: AsyncSession, event: str, message: str, level: str = "info") -> None:
    store.log_event(session, f"outreach_{event}", message, level)


async def _campaign(session: AsyncSession, campaign_id: int) -> Campaign:
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(404, "Campaign not found")
    return campaign


async def _recipient(session: AsyncSession, campaign_id: int, recipient_id: int) -> Recipient:
    recipient = await session.get(Recipient, recipient_id)
    if recipient is None or recipient.campaign_id != campaign_id:
        raise HTTPException(404, "Recipient not found")
    return recipient


def _reopen(campaign: Campaign, why: str = "there are new recipients") -> None:
    """A finished or cancelled campaign that gets someone new to write to waits, paused, for the user to resume it."""
    if campaign.status in (CampaignStatus.COMPLETED, CampaignStatus.CANCELLED):
        campaign.status, campaign.finished_at = CampaignStatus.PAUSED, None
        campaign.pause_reason = f"Reopened: {why}. Resume to send."


async def _counts(session: AsyncSession, campaign_id: int) -> dict[str, int]:
    rows = await session.execute(select(Recipient.status, func.count()).where(Recipient.campaign_id == campaign_id).group_by(Recipient.status))
    return dict(rows.all())


async def _scheduled(session: AsyncSession, campaign: Campaign) -> int:
    """People written to who still have a follow-up ahead of them."""
    query = select(func.count()).select_from(Recipient).where(
        Recipient.campaign_id == campaign.id,
        Recipient.status == RecipientStatus.SENT,
        Recipient.followups_sent < engine.followups_due(campaign),
    )
    return await session.scalar(query) or 0


async def _columns(session: AsyncSession, campaign_id: int) -> list[str]:
    rows = await session.scalars(select(func.jsonb_object_keys(Recipient.fields)).where(Recipient.campaign_id == campaign_id).distinct())
    return sorted(rows)


async def _out(session: AsyncSession, campaign: Campaign) -> schemas.CampaignOut:
    now = utcnow()
    s = await engine.outreach_settings(session)
    waiting = None
    if campaign.status == CampaignStatus.RUNNING:
        waiting = await engine.waiting_reason(session, campaign, now, s)
    elif campaign.status == CampaignStatus.PAUSED:
        waiting = campaign.pause_reason or "Paused"
    out = schemas.CampaignOut.model_validate(campaign)
    return out.model_copy(
        update={
            "counts": await _counts(session, campaign.id),
            "sent_24h": await engine.delivered_since(session, now - timedelta(hours=24), now, campaign.id),
            "waiting": waiting,
            "columns": await _columns(session, campaign.id),
            "followups_sent": await session.scalar(select(func.coalesce(func.sum(Recipient.followups_sent), 0)).where(Recipient.campaign_id == campaign.id)) or 0,
            "followups_scheduled": await _scheduled(session, campaign),
        }
    )


# --- overview and settings --------------------------------------------------------


@router.get("/overview")
async def overview(session: AsyncSession = Depends(get_session), js: JobServices = Depends(job_services)) -> dict:
    now = utcnow()
    s = await engine.outreach_settings(session)
    account = await accounts.default_account(session)
    campaigns = dict((await session.execute(select(Campaign.status, func.count()).group_by(Campaign.status))).all())
    recipients = dict((await session.execute(select(Recipient.status, func.count()).group_by(Recipient.status))).all())
    recent = list(await session.scalars(select(Campaign).order_by(Campaign.created_at.desc()).limit(5)))
    return {
        "gmail": {"configured": js.gmail.configured, "connected": account is not None, "email": account.email if account else None},
        "ai_problem": js.llm.model_problem(s.model),
        "sent_24h": await engine.delivered_since(session, now - timedelta(hours=24), now),
        "daily_limit": s.daily_limit,
        "campaigns": campaigns,
        "recipients": recipients,
        "suppressed": await session.scalar(select(func.count()).select_from(Suppression)) or 0,
        "replies_waiting": await session.scalar(
            select(func.count()).select_from(OutreachReply).where(
                OutreachReply.direction == "in",
                OutreachReply.status.in_([ReplyStatus.DRAFTED, ReplyStatus.NEEDS_HUMAN, ReplyStatus.FAILED]),
            )
        )
        or 0,
        "recent": [schemas.CampaignListItem(**schemas.CampaignBrief.model_validate(c).model_dump(), counts=await _counts(session, c.id)) for c in recent],
    }


@router.get("/settings", response_model=schemas.OutreachSettings)
async def read_settings(session: AsyncSession = Depends(get_session)):
    return await engine.outreach_settings(session)


@router.put("/settings", response_model=schemas.OutreachSettings)
async def write_settings(body: schemas.OutreachSettings, session: AsyncSession = Depends(get_session)):
    await store.set_config(session, engine.SETTINGS_KEY, body.model_dump())
    _log(session, "settings", "Outreach settings saved")
    await session.commit()
    return body


# --- templates --------------------------------------------------------------------


@router.get("/templates", response_model=list[schemas.TemplateOut])
async def list_templates(session: AsyncSession = Depends(get_session)):
    return list(await session.scalars(select(OutreachTemplate).order_by(OutreachTemplate.name)))


@router.post("/templates", response_model=schemas.TemplateOut)
async def create_template(body: schemas.TemplateIn, session: AsyncSession = Depends(get_session)):
    template = OutreachTemplate(**body.model_dump())
    session.add(template)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, f"A template named '{body.name}' already exists") from None
    return template


@router.put("/templates/{template_id}", response_model=schemas.TemplateOut)
async def update_template(template_id: int, body: schemas.TemplateIn, session: AsyncSession = Depends(get_session)):
    template = await session.get(OutreachTemplate, template_id)
    if template is None:
        raise HTTPException(404, "Template not found")
    for field, value in body.model_dump().items():
        setattr(template, field, value)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, f"A template named '{body.name}' already exists") from None
    return template


@router.delete("/templates/{template_id}", status_code=204)
async def delete_template(template_id: int, session: AsyncSession = Depends(get_session)):
    template = await session.get(OutreachTemplate, template_id)
    if template is None:
        raise HTTPException(404, "Template not found")
    await session.delete(template)
    await session.commit()


@router.post("/templates/generate", response_model=schemas.GeneratedEmail)
async def generate_template(
    body: schemas.GenerateIn, session: AsyncSession = Depends(get_session), js: JobServices = Depends(job_services)
):
    """Write a template from a short description. The result is returned for editing, nothing is saved."""
    s = await engine.outreach_settings(session)
    problem = js.llm.model_problem(s.model)
    if problem:
        raise HTTPException(409, problem)
    try:
        subject, text = await writer.generate_template(js.llm, s.model, body.brief, body.tone, body.language, body.variables)
    except LLMError as e:
        raise HTTPException(502, f"The AI could not write the template: {e}") from e
    return schemas.GeneratedEmail(subject=subject, body=text)


# --- campaigns --------------------------------------------------------------------


async def _check_account(session: AsyncSession, account_id: int | None) -> None:
    if account_id is not None and await session.get(GmailAccount, account_id) is None:
        raise HTTPException(404, "Gmail account not found")


async def _resume_for(session: AsyncSession, resume_id: int | None) -> JobResume | None:
    if resume_id is None:
        return None
    resume = await session.get(JobResume, resume_id)
    if resume is None:
        raise HTTPException(404, "CV not found")
    return resume


def _validated(data: dict) -> schemas.CampaignIn:
    try:
        return schemas.CampaignIn(**data)
    except ValidationError as e:
        first = e.errors()[0]
        raise HTTPException(422, f"{'.'.join(str(p) for p in first['loc'])}: {first['msg'].removeprefix('Value error, ')}") from None


@router.post("/campaigns", response_model=schemas.CampaignOut)
async def create_campaign(body: schemas.CampaignIn, session: AsyncSession = Depends(get_session)):
    resume = await _resume_for(session, body.resume_id)
    await _check_account(session, body.gmail_account_id)
    campaign = Campaign(**body.model_dump(), resume=resume)
    session.add(campaign)
    await session.flush()
    _log(session, "campaign", f"Campaign created: {campaign.name}")
    await session.commit()
    return await _out(session, campaign)


@router.get("/campaigns", response_model=Page[schemas.CampaignListItem])
async def list_campaigns(
    status: Literal["draft", "running", "paused", "completed", "cancelled"] | None = None,
    params: PageParams = Depends(),
    session: AsyncSession = Depends(get_session),
):
    query = select(Campaign).order_by(Campaign.created_at.desc(), Campaign.id.desc())
    if status:
        query = query.where(Campaign.status == status)
    if params.q:
        query = query.where(contains(params.q, Campaign.name))
    page = await paginate(session, query, params)
    page["items"] = [
        schemas.CampaignListItem(**schemas.CampaignBrief.model_validate(c).model_dump(), counts=await _counts(session, c.id))
        for c in page["items"]
    ]
    return page


@router.get("/campaigns/{campaign_id}", response_model=schemas.CampaignOut)
async def get_campaign(campaign_id: int, session: AsyncSession = Depends(get_session)):
    return await _out(session, await _campaign(session, campaign_id))


@router.patch("/campaigns/{campaign_id}", response_model=schemas.CampaignOut)
async def update_campaign(campaign_id: int, body: schemas.CampaignPatch, session: AsyncSession = Depends(get_session)):
    campaign = await _campaign(session, campaign_id)
    changes = body.model_dump(exclude_unset=True, exclude={"clear_resume"})
    if "mode" in changes and changes["mode"] != campaign.mode and campaign.status == CampaignStatus.RUNNING:
        raise HTTPException(409, "Pause the campaign before changing how its emails are written")
    current = schemas.CampaignIn.model_validate(campaign, from_attributes=True).model_dump()
    merged = _validated({**current, **{k: v for k, v in changes.items() if v is not None or k in ("resume_id", "gmail_account_id")}})
    if body.clear_resume:
        merged.resume_id = None
    resume = await _resume_for(session, merged.resume_id)
    await _check_account(session, merged.gmail_account_id)
    if merged.model_dump()["followups"] != campaign.followups:
        _reopen(campaign, "a follow-up was added")  # a finished campaign with a new follow-up has more to send
    for field, value in merged.model_dump().items():
        setattr(campaign, field, value)
    campaign.resume = resume
    await session.commit()
    return await _out(session, campaign)


@router.delete("/campaigns/{campaign_id}", status_code=204)
async def delete_campaign(campaign_id: int, session: AsyncSession = Depends(get_session)):
    campaign = await _campaign(session, campaign_id)
    if campaign.status == CampaignStatus.RUNNING:
        raise HTTPException(409, "Pause the campaign before deleting it")
    if await session.scalar(select(func.count()).select_from(Recipient).where(Recipient.campaign_id == campaign_id, Recipient.sent_at.is_not(None))):
        # The send history is what stops the same person being written to twice, so it is kept.
        raise HTTPException(409, "This campaign has sent emails. Cancel it instead, the history is kept.")
    await session.delete(campaign)
    await session.commit()


async def _pending(session: AsyncSession, campaign_id: int) -> list[Recipient]:
    return list(
        await session.scalars(
            select(Recipient)
            .where(Recipient.campaign_id == campaign_id, Recipient.status == RecipientStatus.PENDING)
            .order_by(Recipient.position, Recipient.id)
            .limit(MAX_IMPORT)
        )
    )


async def _check(session: AsyncSession, js: JobServices, campaign: Campaign) -> schemas.Check:
    s = await engine.outreach_settings(session)
    jobs = await engine.campaign_identity(session, campaign)
    pending = await _pending(session, campaign.id)
    blockers: list[str] = []
    warnings: list[str] = []

    account = await accounts.resolve(session, campaign.gmail_account_id)
    if account is None:
        blockers.append(
            "Connect Gmail in Email settings first."
            if campaign.gmail_account_id is None
            else "The Gmail this campaign sends from was disconnected. Choose another one in the campaign."
        )
    if not pending and not await _scheduled(session, campaign):
        blockers.append("There is nobody left to send to. Add recipients first.")

    missing_examples: list[schemas.MissingVariables] = []
    with_missing = 0
    if campaign.mode == "ai":
        if not campaign.ai_brief.strip():
            blockers.append("Describe what the AI should write about (the brief).")
        problem = js.llm.model_problem(s.model)
        if problem:
            blockers.append(f"The AI model is unavailable: {problem}")
    else:
        without_content = [r for r in pending if not r.body.strip()]
        if without_content and not campaign.body_template.strip():
            blockers.append(f"{len(without_content)} recipient(s) have no message and the campaign has no template.")
        if not campaign.subject_template.strip() and any(not r.subject.strip() for r in pending):
            blockers.append("Some recipients have no subject and the campaign has no subject line.")
    if not blockers:
        for r in pending:
            if campaign.mode == "ai" and not r.body:
                continue
            missing = engine.compose(campaign, r, jobs).missing
            if missing:
                with_missing += 1
                if len(missing_examples) < 20:
                    missing_examples.append(schemas.MissingVariables(id=r.id, email=r.email, missing=missing))
    broken_followups = 0
    for r in pending:
        steps = engine.followup_count(campaign, r)
        if any(engine.compose_followup(campaign, r, i, jobs).missing for i in range(steps)):
            broken_followups += 1
    if broken_followups:
        warnings.append(f"{broken_followups} recipient(s) lack a value used by their follow-up. That follow-up is skipped instead of being sent broken.")
    if with_missing:
        warnings.append(f"{with_missing} recipient(s) lack a value used by the template. They will be marked failed instead of being sent a broken email.")

    now = utcnow()
    reason = engine.window_reason(campaign, now)
    if reason and campaign.status != CampaignStatus.RUNNING:
        warnings.append(reason + ".")
    wants_cv = [i + 1 for i, f in enumerate(campaign.followups) if f.get("attach_resume")]
    if wants_cv and not campaign.resume_id:
        blockers.append(f"Follow-up {', '.join(map(str, wants_cv))} should carry the CV, but no CV is chosen for the campaign.")
    own = sum(1 for r in pending if r.followup_bodies)
    if own:
        first, nxt = campaign.sheet_followup_days
        warnings.append(
            f"{own} recipient(s) have follow-ups written in the sheet: the first {first} day(s) after the first email, the next {nxt} day(s) after that."
        )
    if campaign.followups:
        days = [f["days"] for f in campaign.followups]
        warnings.append(
            f"{len(days)} follow-up(s), {', '.join(str(d) for d in days)} day(s) after the previous email. Anyone who replies (automatic replies included) or bounces is left alone."
        )
    if campaign.ramp_up:
        warnings.append(f"Warm-up is on: {engine.WARMUP_STEP} emails on day one, {engine.WARMUP_STEP} more each day up to {campaign.daily_limit}.")

    average = (campaign.min_delay_seconds + campaign.max_delay_seconds) / 2
    hours = campaign.window_end_hour - campaign.window_start_hour
    per_day = max(min(campaign.daily_limit, s.daily_limit, int(hours * 3600 / average)), 1)
    days = len(pending) / per_day * (7 / 5 if campaign.weekdays_only else 1)
    return schemas.Check(
        ready=not blockers,
        blockers=blockers,
        warnings=warnings,
        pending=len(pending),
        with_missing=with_missing,
        missing_examples=missing_examples,
        estimated_days=round(days, 1),
    )


@router.get("/campaigns/{campaign_id}/check", response_model=schemas.Check)
async def check_campaign(campaign_id: int, session: AsyncSession = Depends(get_session), js: JobServices = Depends(job_services)):
    return await _check(session, js, await _campaign(session, campaign_id))


async def _requeue(session: AsyncSession, campaign: Campaign) -> None:
    """Running a finished or cancelled campaign again gives back whoever it never reached: people skipped by the cancel
    and failures that are safe to retry. Anyone who may already have been emailed is left alone."""
    await session.execute(
        update(Recipient)
        .where(Recipient.campaign_id == campaign.id, Recipient.status == RecipientStatus.SKIPPED, Recipient.error == "Campaign cancelled")
        .values(status=RecipientStatus.PENDING, error=None, attempts=0, retry_at=None)
    )
    await session.execute(
        update(Recipient)
        .where(
            Recipient.campaign_id == campaign.id,
            Recipient.status == RecipientStatus.FAILED,
            ~func.coalesce(Recipient.error, "").contains("Outcome unknown"),
            ~func.coalesce(Recipient.error, "").contains("stopped while sending"),
        )
        .values(status=RecipientStatus.PENDING, error=None, attempts=0, retry_at=None)
    )
    campaign.finished_at = None


@router.post("/campaigns/{campaign_id}/start", response_model=schemas.CampaignOut)
async def start_campaign(campaign_id: int, session: AsyncSession = Depends(get_session), js: JobServices = Depends(job_services)):
    campaign = await _campaign(session, campaign_id)
    if campaign.status == CampaignStatus.RUNNING:
        return await _out(session, campaign)
    if campaign.status in (CampaignStatus.COMPLETED, CampaignStatus.CANCELLED):
        await _requeue(session, campaign)
    check = await _check(session, js, campaign)
    if check.blockers:
        raise HTTPException(409, " ".join(check.blockers))
    campaign.status, campaign.pause_reason, campaign.next_send_at = CampaignStatus.RUNNING, "", None
    campaign.started_at = campaign.started_at or utcnow()
    _log(session, "started", f"Campaign started: {campaign.name} ({check.pending} to send)")
    await session.commit()
    return await _out(session, campaign)


@router.post("/campaigns/{campaign_id}/pause", response_model=schemas.CampaignOut)
async def pause_campaign(campaign_id: int, session: AsyncSession = Depends(get_session)):
    campaign = await _campaign(session, campaign_id)
    if campaign.status != CampaignStatus.RUNNING:
        raise HTTPException(409, f"This campaign is {campaign.status}, not running")
    campaign.status, campaign.pause_reason, campaign.next_send_at = CampaignStatus.PAUSED, "Paused by you", None
    _log(session, "paused", f"Campaign paused: {campaign.name}")
    await session.commit()
    return await _out(session, campaign)


@router.post("/campaigns/{campaign_id}/cancel", response_model=schemas.CampaignOut)
async def cancel_campaign(campaign_id: int, session: AsyncSession = Depends(get_session)):
    campaign = await _campaign(session, campaign_id)
    await session.execute(
        update(Recipient)
        .where(Recipient.campaign_id == campaign_id, Recipient.status == RecipientStatus.PENDING)
        .values(status=RecipientStatus.SKIPPED, error="Campaign cancelled")
    )
    campaign.status, campaign.finished_at, campaign.next_send_at = CampaignStatus.CANCELLED, utcnow(), None
    _log(session, "cancelled", f"Campaign cancelled: {campaign.name}")
    await session.commit()
    return await _out(session, campaign)


# --- recipients -------------------------------------------------------------------


@router.get("/recipients/sample.xlsx")
async def sample_recipient_sheet():
    """A ready-made Excel sheet with every column the import reads, filled with examples."""
    return Response(
        sample.sample_sheet(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="recipients-sample.xlsx"'},
    )


@router.post("/campaigns/{campaign_id}/recipients/import", response_model=schemas.ImportOut)
async def import_recipients(
    campaign_id: int,
    body: schemas.ImportIn,
    session: AsyncSession = Depends(get_session),
    js: JobServices = Depends(job_services),
):
    campaign = await _campaign(session, campaign_id)
    return await _add_recipients(session, js, campaign, importer.parse(body.text), body.skip_recent)


@router.post("/campaigns/{campaign_id}/recipients/import-file", response_model=schemas.ImportOut)
async def import_recipients_file(
    campaign_id: int,
    file: UploadFile = File(...),
    skip_recent: bool = Form(True),
    session: AsyncSession = Depends(get_session),
    js: JobServices = Depends(job_services),
):
    """An Excel (.xlsx) file, or a CSV/TSV/text file, read exactly like pasted text."""
    campaign = await _campaign(session, campaign_id)
    data = await file.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise HTTPException(413, "The file is larger than 5 MB. Split it and import in parts.")
    if (file.filename or "").lower().endswith(".xlsx"):
        try:
            sheet = importer.parse_xlsx(data)
        except ValueError as e:
            raise HTTPException(415, str(e)) from None
    else:
        try:
            sheet = importer.parse(data.decode("utf-8-sig"))
        except UnicodeDecodeError:
            raise HTTPException(415, "Save the file as .xlsx or as UTF-8 CSV") from None
    return await _add_recipients(session, js, campaign, sheet, skip_recent)


def _rewrite_recipient(recipient: Recipient, row: importer.Row) -> int:
    """Replace what the import brings (a blank cell keeps what is there). 1 when something changed."""
    changes = {
        "name": row.name,
        "company": row.company,
        "subject": row.subject,
        "body": row.body,
    }
    changed = False
    for key, value in changes.items():
        if value and getattr(recipient, key) != value:
            setattr(recipient, key, value)
            changed = True
    merged = {**recipient.fields, **{k: v for k, v in row.fields.items() if v}}
    if merged != recipient.fields:
        recipient.fields, changed = merged, True
    if row.followups and row.followups != recipient.followup_bodies:
        recipient.followup_bodies, changed = row.followups, True
    # A failure caused by the old content gets another go. One that may have gone out is left for a person to check.
    unsafe = ("Outcome unknown", "stopped while sending")
    if changed and recipient.status == RecipientStatus.FAILED and not any(w in (recipient.error or "") for w in unsafe):
        recipient.status, recipient.error, recipient.attempts, recipient.retry_at = RecipientStatus.PENDING, None, 0, None
    return int(changed)


def _followup_warnings(sheet: importer.Sheet) -> list[str]:
    """Follow-up texts that use a {{variable}} no column of the sheet provides would always come out empty."""
    known = set(sheet.columns)
    unknown: dict[str, int] = {}
    for row in sheet.rows:
        for text in row.followups:
            for name in render.unknown_variables(text, known):
                unknown[name] = unknown.get(name, 0) + 1
    return [
        f"Follow-up texts use {{{{{name}}}}} but the sheet has no such column ({count} row(s)). Those follow-ups will be skipped instead of sent broken."
        for name, count in unknown.items()
    ]


def _import_warnings(sheet: importer.Sheet) -> list[str]:
    """A column full of long text that was not taken as the message is almost always a message with an unexpected name."""
    found = _followup_warnings(sheet)
    if any(row.body for row in sheet.rows):
        return found
    for column in sheet.columns:
        cells = [row.fields[column] for row in sheet.rows if row.fields.get(column)]
        if cells and sum(len(c) for c in cells) / len(cells) > 200:
            found.append(
                f"The column '{column}' holds long text but was not used as the message, so those emails will use the campaign template. "
                "Rename the column to 'body' (or 'email body') and import the list again to send its text as written."
            )
    return found


async def _add_recipients(
    session: AsyncSession, js: JobServices, campaign: Campaign, sheet: importer.Sheet, skip_recent: bool
) -> schemas.ImportOut:
    campaign_id = campaign.id
    if len(sheet.rows) > MAX_IMPORT:
        raise HTTPException(413, f"{len(sheet.rows)} addresses in one go is too many. Import at most {MAX_IMPORT} at a time.")
    existing_count = await session.scalar(select(func.count()).select_from(Recipient).where(Recipient.campaign_id == campaign_id)) or 0

    rejected = [schemas.RejectedRow(line=r.line, value=r.value, reason=r.reason) for r in sheet.rejected]
    existing = {r.email: r for r in await session.scalars(select(Recipient).where(Recipient.campaign_id == campaign_id))}
    rows = []
    updated = 0
    for row in sheet.rows:
        known = existing.get(row.email)
        if known is None:
            rows.append(row)
        elif known.status in EDITABLE_RECIPIENT:
            # Not written to yet, so importing the list again with better content corrects them. Anyone emailed is never touched.
            if _rewrite_recipient(known, row):
                updated += 1
            else:
                rejected.append(schemas.RejectedRow(line=row.line, value=row.email, reason="Already in this campaign"))
        else:
            rejected.append(
                schemas.RejectedRow(line=row.line, value=row.email, reason=f"Already {known.status}, left unchanged and not written to again")
            )

    # Only addresses that can receive mail join the campaign: the others are left out, each with the reason.
    checks = await verify.check_many([r.email for r in rows], js.lookup) if rows else {}
    deliverable = []
    for row in rows:
        why = verify.problem(checks[row.email])
        if why == verify.UNVERIFIED:
            why = f"{why}, add it again later"
        if why:
            rejected.append(schemas.RejectedRow(line=row.line, value=row.email, reason=f"Not added, would bounce: {why}"))
        else:
            deliverable.append(row)
    rows = deliverable
    if existing_count + len(rows) > MAX_RECIPIENTS:
        raise HTTPException(413, f"A campaign holds at most {MAX_RECIPIENTS} recipients")

    s = await engine.outreach_settings(session)
    suppressed = set(await session.scalars(select(Suppression.email).where(Suppression.email.in_([r.email for r in rows])))) if rows else set()
    recent = {}
    if skip_recent:
        addresses = [r.email for r in rows]
        recent = await engine.recent_contacts(session, addresses, s.skip_recent_days)
        recent.update(await engine.replied_before(session, addresses))  # an answer outweighs "written to recently"

    position = (await session.scalar(select(func.max(Recipient.position)).where(Recipient.campaign_id == campaign_id))) or 0
    held_back = with_own_content = with_followups = 0
    held_emails: set[str] = set()
    for row in rows:
        position += 1
        hold = "On the do-not-contact list" if row.email in suppressed else recent.get(row.email)
        held_back += bool(hold)
        if hold:
            held_emails.add(row.email)
        with_own_content += bool(row.body)
        with_followups += bool(row.followups)
        session.add(
            Recipient(
                campaign_id=campaign_id,
                position=position,
                email=row.email,
                name=row.name,
                company=row.company,
                fields=row.fields,
                subject=row.subject,
                body=row.body,
                followup_bodies=row.followups,
                status=RecipientStatus.SKIPPED if hold else RecipientStatus.PENDING,
                error=hold or None,
            )
        )
    if updated or any(r for r in rows if r.email not in held_emails):
        _reopen(campaign)
    _log(
        session,
        "import",
        f"{len(rows)} recipient(s) added to '{campaign.name}', {updated} updated, {held_back} held back, {len(rejected)} rejected",
    )
    await session.commit()
    return schemas.ImportOut(
        added=len(rows),
        updated=updated,
        held_back=held_back,
        rejected=rejected[:100],
        rejected_total=len(rejected),
        with_own_content=with_own_content,
        with_followups=with_followups,
        warnings=_import_warnings(sheet),
        columns=sheet.columns,
    )


@router.get("/campaigns/{campaign_id}/recipients", response_model=Page[schemas.RecipientOut])
async def list_recipients(
    campaign_id: int,
    status: Literal["pending", "sending", "sent", "replied", "bounced", "failed", "skipped"] | None = None,
    params: PageParams = Depends(),
    session: AsyncSession = Depends(get_session),
):
    await _campaign(session, campaign_id)
    query = select(Recipient).where(Recipient.campaign_id == campaign_id).order_by(Recipient.position, Recipient.id)
    if status:
        query = query.where(Recipient.status == status)
    if params.q:
        query = query.where(contains(params.q, Recipient.email, Recipient.name, Recipient.company))
    return await paginate(session, query, params)


def _editable_recipient(recipient: Recipient) -> None:
    if recipient.status not in EDITABLE_RECIPIENT:
        raise HTTPException(409, f"This recipient is {recipient.status} and can no longer be changed")


@router.patch("/campaigns/{campaign_id}/recipients/{recipient_id}", response_model=schemas.RecipientOut)
async def update_recipient(
    campaign_id: int,
    recipient_id: int,
    body: schemas.RecipientPatch,
    session: AsyncSession = Depends(get_session),
    js: JobServices = Depends(job_services),
):
    recipient = await _recipient(session, campaign_id, recipient_id)
    _editable_recipient(recipient)
    changes = body.model_dump(exclude_unset=True)
    if changes.get("email") is not None:
        address = importer.clean_address(changes["email"])
        if not address:
            raise HTTPException(422, f"{changes['email']} is not a valid email address")
        changes["email"] = address[0]
        taken = await session.scalar(
            select(Recipient.id).where(Recipient.campaign_id == campaign_id, Recipient.email == address[0], Recipient.id != recipient_id)
        )
        if taken:
            raise HTTPException(409, "That address is already in this campaign")
        if address[0] != recipient.email and (why := verify.problem(await verify.check(address[0], js.lookup))):
            raise HTTPException(422, f"{address[0]} would bounce: {why}")
    if "subject" in changes:
        changes["subject"] = " ".join((changes["subject"] or "").split())
    for field, value in changes.items():
        if value is not None:
            setattr(recipient, field, value)
    await session.commit()
    return recipient


@router.post("/campaigns/{campaign_id}/recipients/{recipient_id}/retry", response_model=schemas.RecipientOut)
async def retry_recipient(
    campaign_id: int,
    recipient_id: int,
    allow_recent: bool = False,
    session: AsyncSession = Depends(get_session),
):
    """Put a failed or held-back recipient back in the queue. allow_recent overrides the 'written to recently' hold."""
    campaign = await _campaign(session, campaign_id)
    recipient = await _recipient(session, campaign_id, recipient_id)
    _editable_recipient(recipient)
    if await engine.is_suppressed(session, recipient.email):
        raise HTTPException(409, "This address is on the do-not-contact list. Remove it there first.")
    recipient.status, recipient.error, recipient.attempts, recipient.retry_at = RecipientStatus.PENDING, None, 0, None
    recipient.allow_recent = recipient.allow_recent or allow_recent
    _reopen(campaign)
    await session.commit()
    return recipient


@router.delete("/campaigns/{campaign_id}/recipients/{recipient_id}", status_code=204)
async def delete_recipient(campaign_id: int, recipient_id: int, session: AsyncSession = Depends(get_session)):
    recipient = await _recipient(session, campaign_id, recipient_id)
    _editable_recipient(recipient)
    await session.delete(recipient)
    await session.commit()


async def _remove_undeliverable(session: AsyncSession, js: JobServices, campaign_id: int | None) -> schemas.ValidateOut:
    """Check every address still waiting for its first email and remove the ones that would bounce.

    Only "pending" rows are touched: nobody was written to yet, so nothing is lost. One being sent right now is "sending"
    and stays. An address whose domain cannot be looked up at the moment stays too; it is checked again before sending.
    """
    query = select(Recipient.id, Recipient.email, Recipient.campaign_id, Campaign.name).join(Campaign).where(Recipient.status == RecipientStatus.PENDING)
    if campaign_id is not None:
        query = query.where(Recipient.campaign_id == campaign_id)
    waiting = (await session.execute(query)).all()
    checks = await verify.check_many([w.email for w in waiting], js.lookup)
    bad, ids, unverified = [], [], 0
    for w in waiting:
        why = verify.problem(checks[w.email])
        if why == verify.UNVERIFIED:
            unverified += 1
        elif why:
            ids.append(w.id)
            bad.append(schemas.RemovedRecipient(campaign_id=w.campaign_id, campaign=w.name, email=w.email, reason=why))
    removed = 0
    if ids:
        for start in range(0, len(ids), 1000):
            result = await session.execute(
                delete(Recipient).where(Recipient.id.in_(ids[start : start + 1000]), Recipient.status == RecipientStatus.PENDING)
            )
            removed += result.rowcount or 0
    _log(session, "validate", f"Checked {len(waiting)} waiting address(es), removed {removed} that would bounce, {unverified} not verifiable now")
    await session.commit()
    return schemas.ValidateOut(checked=len(waiting), removed=removed, unverified=unverified, removed_list=bad[:200])


@router.post("/campaigns/{campaign_id}/recipients/validate", response_model=schemas.ValidateOut)
async def validate_campaign_recipients(campaign_id: int, session: AsyncSession = Depends(get_session), js: JobServices = Depends(job_services)):
    """Remove this campaign's waiting addresses that cannot receive mail."""
    await _campaign(session, campaign_id)
    return await _remove_undeliverable(session, js, campaign_id)


@router.post("/recipients/validate", response_model=schemas.ValidateOut)
async def validate_all_recipients(session: AsyncSession = Depends(get_session), js: JobServices = Depends(job_services)):
    """The same for every campaign at once."""
    return await _remove_undeliverable(session, js, None)


@router.post("/campaigns/{campaign_id}/recipients/{recipient_id}/generate", response_model=schemas.RecipientOut)
async def generate_for_recipient(
    campaign_id: int, recipient_id: int, session: AsyncSession = Depends(get_session), js: JobServices = Depends(job_services)
):
    """Have the AI write (or rewrite) this one email from the campaign's brief, so it can be read before it is sent."""
    campaign = await _campaign(session, campaign_id)
    recipient = await _recipient(session, campaign_id, recipient_id)
    _editable_recipient(recipient)
    if not campaign.ai_brief.strip():
        raise HTTPException(409, "Add a brief to the campaign first")
    s = await engine.outreach_settings(session)
    jobs = await engine.campaign_identity(session, campaign)
    problem = js.llm.model_problem(s.model)
    if problem:
        raise HTTPException(409, problem)
    ctx = render.context(recipient.email, recipient.name, recipient.company, recipient.fields)
    try:
        recipient.subject, recipient.body = await writer.write_for_recipient(js.llm, s.model, campaign.ai_brief, ctx, jobs.sender_name)
    except LLMError as e:
        raise HTTPException(502, f"The AI could not write the email: {e}") from e
    recipient.error = None
    await session.commit()
    return recipient


@router.get("/campaigns/{campaign_id}/preview", response_model=schemas.Preview)
async def preview(
    campaign_id: int, recipient_id: int | None = None, step: int = 0, session: AsyncSession = Depends(get_session)
):
    """The email exactly as it will be sent to a recipient (the first in the queue by default).

    step 0 is the first email, 1 the first follow-up, and so on."""
    campaign = await _campaign(session, campaign_id)
    if recipient_id is not None:
        recipient = await _recipient(session, campaign_id, recipient_id)
    else:
        recipient = await session.scalar(
            select(Recipient).where(Recipient.campaign_id == campaign_id).order_by(Recipient.status != RecipientStatus.PENDING, Recipient.position, Recipient.id).limit(1)
        )
        if recipient is None:
            raise HTTPException(404, "Add recipients to see a preview")
    jobs = await engine.campaign_identity(session, campaign)
    if step > 0:
        if step > engine.followup_count(campaign, recipient):
            raise HTTPException(404, "This recipient has no such follow-up")
        composed = engine.compose_followup(campaign, recipient, step - 1, jobs)
    else:
        composed = engine.compose(campaign, recipient, jobs)
    return schemas.Preview(
        recipient_id=recipient.id,
        email=recipient.email,
        subject=composed.subject,
        body=composed.body,
        missing=composed.missing,
        own_content=bool(recipient.body),
        step=step,
    )


@router.get("/sending")
async def sending(session: AsyncSession = Depends(get_session)) -> dict:
    return {"stopped": await engine.sending_stopped(session)}


@router.put("/sending")
async def set_sending(body: schemas.SendingIn, session: AsyncSession = Depends(get_session)) -> dict:
    """The "Stop all sending" switch: no campaign email, follow-up or reply goes out while it is on."""
    await store.set_config(session, engine.SENDING_KEY, {"stopped": body.stopped})
    store.log_event(session, "sending", "All sending stopped" if body.stopped else "Sending resumed")
    await session.commit()
    return {"stopped": body.stopped}


@router.post("/campaigns/{campaign_id}/test-send")
async def test_send(
    campaign_id: int,
    body: schemas.TestSendIn,
    session: AsyncSession = Depends(get_session),
    js: JobServices = Depends(job_services),
) -> dict:
    """Send one rendered email to your own Gmail address, to see it as the recipient will."""
    if not get_env().mail_live:
        raise HTTPException(409, DRY_RUN)
    if await engine.sending_stopped(session):
        raise HTTPException(409, engine.STOPPED)
    campaign = await _campaign(session, campaign_id)
    account = await accounts.resolve(session, campaign.gmail_account_id)
    if account is None:
        raise HTTPException(409, "Connect Gmail in Email settings first")
    preview_ = await preview(campaign_id, body.recipient_id, 0, session)
    if preview_.missing:
        raise HTTPException(422, "Missing value for: " + ", ".join(preview_.missing))
    if not preview_.subject or not preview_.body.strip():
        raise HTTPException(422, "The email has no subject or no message yet")
    jobs = accounts.identity(await engine.jobs_settings(session), account)
    attachment = None
    if campaign.attach_first and campaign.resume_id and campaign.resume:
        data = await session.scalar(select(JobResume.data).where(JobResume.id == campaign.resume_id))
        attachment = Attachment(campaign.resume.filename, campaign.resume.content_type, data)
    message = gmail_lib.build_message(
        sender_email=account.email,
        sender_name=jobs.sender_name,
        to=account.email,
        cc=[],
        subject=f"[TEST] {preview_.subject}",
        body=preview_.body,
        attachment=attachment,
    )
    try:
        await open_mailbox(js, account).send(message)
    except GmailError as e:
        raise HTTPException(502, str(e)) from e
    return {"sent_to": account.email}


def _cell(value) -> str:
    """CSV cells that start with = + - @ would run as formulas in Excel, so they are made plain text."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _csv_response(text: str, name: str) -> Response:
    safe = "".join(c if c.isalnum() else "-" for c in name)[:60] or "export"
    return Response(
        text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{safe}.csv"'},
    )


def _iso(value) -> str:
    return value.isoformat() if value else ""


@router.get("/campaigns/{campaign_id}/export")
async def export_campaign(campaign_id: int, session: AsyncSession = Depends(get_session)):
    """Every recipient with its outcome, plus the extra columns of the imported sheet (company, city, ...)."""
    campaign = await _campaign(session, campaign_id)
    extra = await _columns(session, campaign_id)
    out = io.StringIO()
    writer_ = csv.writer(out)
    writer_.writerow(["email", "name", "company", "status", "sent_at", "last_contact_at", "follow_ups_sent", "subject", "error", *extra])
    rows = await session.stream_scalars(select(Recipient).where(Recipient.campaign_id == campaign_id).order_by(Recipient.position, Recipient.id))
    async for r in rows:
        values = (r.email, r.name, r.company, r.status, _iso(r.sent_at), _iso(r.last_contact_at), r.followups_sent, r.sent_subject or r.subject, r.error)
        writer_.writerow([_cell(v) for v in (*values, *(r.fields.get(k, "") for k in extra))])
    return _csv_response(out.getvalue(), campaign.name)


@router.get("/contacted/export")
async def export_contacted(
    include_unsent: bool = False,
    session: AsyncSession = Depends(get_session),
):
    """One row per address across all campaigns, so a new lead sheet can be checked against it before importing.

    By default only addresses an email actually left for are listed; include_unsent adds the ones still waiting
    or held back. Addresses on the do-not-contact list are always added.
    """
    query = select(Recipient, Campaign.name).join(Campaign, Campaign.id == Recipient.campaign_id)
    if not include_unsent:
        query = query.where(Recipient.status.in_(RecipientStatus.DELIVERED))
    # Latest contact first, so the first row seen for an address is the freshest one.
    query = query.order_by(Recipient.last_contact_at.desc().nulls_last(), Recipient.id.desc())

    seen: dict[str, dict] = {}
    for recipient, campaign_name in (await session.execute(query)).all():
        row = seen.get(recipient.email)
        if row is None:
            seen[recipient.email] = {"recipient": recipient, "campaigns": [campaign_name]}
        elif campaign_name not in row["campaigns"]:
            row["campaigns"].append(campaign_name)

    out = io.StringIO()
    writer_ = csv.writer(out)
    writer_.writerow(["email", "name", "company", "status", "first_sent_at", "last_contact_at", "follow_ups_sent", "campaigns", "note"])
    for email, row in seen.items():
        r = row["recipient"]
        writer_.writerow([_cell(v) for v in (email, r.name, r.company, r.status, _iso(r.sent_at), _iso(r.last_contact_at), r.followups_sent, "; ".join(row["campaigns"]), r.error)])
    for sup in await session.scalars(select(Suppression).order_by(Suppression.email)):
        if sup.email not in seen:
            writer_.writerow([_cell(v) for v in (sup.email, "", "", "do-not-contact", "", _iso(sup.created_at), "", "", sup.reason)])
    return _csv_response(out.getvalue(), "contacted-addresses")


# --- leads ------------------------------------------------------------------------

LEAD_FILTERS = {"active": LeadStage.ACTIVE, "all": LeadStage.ALL}


def _leads_query(stage: str, campaign_id: int | None, due: bool, q: str):
    query = select(Recipient, Campaign.name).join(Campaign, Campaign.id == Recipient.campaign_id)
    query = query.where(Recipient.lead_stage.in_(LEAD_FILTERS.get(stage, (stage,))))
    if campaign_id is not None:
        query = query.where(Recipient.campaign_id == campaign_id)
    if due:
        query = query.where(Recipient.remind_at.is_not(None), Recipient.remind_at <= utcnow())
    if q:
        query = query.where(contains(q, Recipient.email, Recipient.name, Recipient.company, Recipient.lead_notes, Campaign.name))
    return query


async def _lead_out(session: AsyncSession, rows: list[tuple[Recipient, str]]) -> list[schemas.LeadOut]:
    """Each lead with their latest message and how many of their messages still wait for an answer."""
    ids = [r.id for r, _ in rows]
    latest: dict[int, OutreachReply] = {}
    waiting: dict[int, int] = {}
    if ids:
        for reply in await session.scalars(
            select(OutreachReply)
            .where(OutreachReply.recipient_id.in_(ids), OutreachReply.direction == "in")
            .order_by(OutreachReply.recipient_id, OutreachReply.received_at.desc())
            .distinct(OutreachReply.recipient_id)
        ):
            latest[reply.recipient_id] = reply
        waiting = dict(
            (
                await session.execute(
                    select(OutreachReply.recipient_id, func.count())
                    .where(OutreachReply.recipient_id.in_(ids), OutreachReply.direction == "in", OutreachReply.status.in_(ReplyStatus.OPEN))
                    .group_by(OutreachReply.recipient_id)
                )
            ).all()
        )
    now = utcnow()
    out = []
    for r, campaign_name in rows:
        last = latest.get(r.id)
        out.append(
            schemas.LeadOut(
                id=r.id, campaign_id=r.campaign_id, campaign_name=campaign_name, email=r.email, name=r.name, company=r.company,
                stage=r.lead_stage, stage_by=r.lead_stage_by, stage_at=r.lead_stage_at, notes=r.lead_notes, value=r.lead_value,
                last_reply_at=r.last_reply_at, remind_at=r.remind_at, reminder_due=bool(r.remind_at and r.remind_at <= now),
                gmail_thread_id=r.gmail_thread_id, last_message=(last.body[:300] if last else ""), last_intent=(last.intent if last else ""),
                open_replies=waiting.get(r.id, 0),
            )
        )
    return out


@router.get("/leads", response_model=Page[schemas.LeadOut])
async def list_leads(
    stage: Literal["active", "all", "new", "interested", "meeting", "proposal", "won", "lost"] = "active",
    campaign_id: int | None = None,
    due: bool = False,
    params: PageParams = Depends(),
    session: AsyncSession = Depends(get_session),
):
    """Everyone who answered, the ones with a due reminder first, then the latest conversation first."""
    query = _leads_query(stage, campaign_id, due, params.q)
    now = utcnow()
    is_due = (Recipient.remind_at.is_not(None)) & (Recipient.remind_at <= now)
    query = query.order_by(is_due.desc(), Recipient.last_reply_at.desc().nulls_last(), Recipient.id.desc())
    total = await session.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0
    rows = (await session.execute(query.limit(params.page_size).offset((params.page - 1) * params.page_size))).all()
    return {
        "items": await _lead_out(session, [(r, n) for r, n in rows]),
        "total": total,
        "page": params.page,
        "page_size": params.page_size,
        "pages": max(-(-total // params.page_size), 1),
    }


@router.get("/leads/summary", response_model=schemas.LeadSummary)
async def leads_summary(session: AsyncSession = Depends(get_session)):
    counts = dict(
        (await session.execute(select(Recipient.lead_stage, func.count()).where(Recipient.lead_stage != "").group_by(Recipient.lead_stage))).all()
    )
    values = dict(
        (
            await session.execute(
                select(Recipient.lead_stage, func.coalesce(func.sum(Recipient.lead_value), 0)).where(Recipient.lead_stage != "").group_by(Recipient.lead_stage)
            )
        ).all()
    )
    due = await session.scalar(
        select(func.count()).select_from(Recipient).where(Recipient.lead_stage != "", Recipient.remind_at.is_not(None), Recipient.remind_at <= utcnow())
    )
    return schemas.LeadSummary(
        counts={stage: counts.get(stage, 0) for stage in LeadStage.ALL},
        active=sum(counts.get(stage, 0) for stage in LeadStage.ACTIVE),
        due=due or 0,
        pipeline_value=float(sum(values.get(stage, 0) for stage in LeadStage.ACTIVE)),
        won_value=float(values.get(LeadStage.WON, 0)),
    )


@router.get("/leads/export")
async def export_leads(stage: str = "all", session: AsyncSession = Depends(get_session)):
    query = _leads_query(stage if stage in LEAD_FILTERS or stage in LeadStage.ALL else "all", None, False, "")
    rows = (await session.execute(query.order_by(Recipient.last_reply_at.desc().nulls_last(), Recipient.id.desc()))).all()
    out = io.StringIO()
    writer_ = csv.writer(out)
    writer_.writerow(["email", "name", "company", "stage", "value_usd", "last_reply_at", "remind_at", "campaign", "notes"])
    for r, campaign_name in rows:
        writer_.writerow(
            [_cell(v) for v in (r.email, r.name, r.company, r.lead_stage, r.lead_value, _iso(r.last_reply_at), _iso(r.remind_at), campaign_name, r.lead_notes)]
        )
    return _csv_response(out.getvalue(), "leads")


@router.get("/leads/{recipient_id}", response_model=schemas.LeadDetail)
async def get_lead(recipient_id: int, session: AsyncSession = Depends(get_session)):
    found = await leads.lead_of(session, recipient_id)
    if found is None:
        raise HTTPException(404, "Lead not found")
    recipient, campaign_name = found
    base = (await _lead_out(session, [found]))[0]
    thread = list(await session.scalars(select(OutreachReply).where(OutreachReply.recipient_id == recipient_id).order_by(OutreachReply.received_at, OutreachReply.id)))
    logged = {m.message_key for m in thread if m.direction == "out"}
    messages = [
        schemas.LeadMessage(
            direction=m.direction, from_email=m.from_email, subject=m.subject, body=m.body, at=m.received_at,
            reply_id=m.id if m.direction == "in" else None, status=m.status if m.direction == "in" else "",
        )
        for m in thread
    ]
    # Answers sent through the assistant are kept on the message they answer, unless the mailbox copy is logged already.
    for m in thread:
        if m.direction != "in" or m.sent_at is None or (m.sent_message_key and m.sent_message_key in logged):
            continue
        messages.append(
            schemas.LeadMessage(direction="out", from_email="", subject=m.draft_subject, body=m.draft_body, at=m.sent_at, status="sent")
        )
    messages.sort(key=lambda m: m.at)
    return schemas.LeadDetail(**base.model_dump(), first_subject=recipient.sent_subject, first_sent_at=recipient.sent_at, messages=messages)


@router.patch("/leads/{recipient_id}", response_model=schemas.LeadOut)
async def update_lead(recipient_id: int, body: schemas.LeadPatch, session: AsyncSession = Depends(get_session)):
    """Change the stage, notes, value or reminder. Anyone written to can be made a lead by hand, for example after a call."""
    found = await leads.lead_of(session, recipient_id)
    if found is None:
        raise HTTPException(404, "Lead not found")
    recipient, _ = found
    changes = body.model_dump(exclude_unset=True)
    if not recipient.lead_stage and recipient.status not in RecipientStatus.DELIVERED:
        raise HTTPException(409, "Nothing was sent to this person yet, so they cannot be a lead")
    if not recipient.lead_stage and not changes.get("stage"):
        raise HTTPException(409, "Choose a stage first to make this person a lead")
    now = utcnow()
    if changes.get("stage"):
        leads.set_by_you(recipient, changes["stage"], now)
    if "notes" in changes:
        recipient.lead_notes = (changes["notes"] or "").strip()
    if "value" in changes:
        recipient.lead_value = changes["value"]
    if "remind_at" in changes:
        recipient.remind_at, recipient.reminded_at = changes["remind_at"], None
    _log(session, "lead", f"{recipient.email}: lead updated ({', '.join(sorted(changes)) or 'nothing'})")
    await session.commit()
    return (await _lead_out(session, [found]))[0]


# --- do-not-contact list ----------------------------------------------------------


@router.get("/suppressions", response_model=Page[schemas.SuppressionOut])
async def list_suppressions(params: PageParams = Depends(), session: AsyncSession = Depends(get_session)):
    query = select(Suppression).order_by(Suppression.created_at.desc(), Suppression.id.desc())
    if params.q:
        query = query.where(contains(params.q, Suppression.email, Suppression.reason))
    return await paginate(session, query, params)


@router.post("/suppressions", response_model=dict)
async def add_suppressions(body: schemas.SuppressionIn, session: AsyncSession = Depends(get_session)):
    """Add every address found in the text. Pending emails to them are held back."""
    sheet = importer.parse(body.emails)
    emails = [r.email for r in sheet.rows]
    known = set(await session.scalars(select(Suppression.email).where(Suppression.email.in_(emails)))) if emails else set()
    new = [e for e in emails if e not in known]
    for email in new:
        session.add(Suppression(email=email, reason=body.reason))
    if new:
        await session.execute(
            update(Recipient)
            .where(Recipient.email.in_(new), Recipient.status == RecipientStatus.PENDING)
            .values(status=RecipientStatus.SKIPPED, error="On the do-not-contact list")
        )
        _log(session, "suppressed", f"{len(new)} address(es) added to the do-not-contact list")
    await session.commit()
    return {"added": len(new), "already_listed": len(known), "ignored": len(sheet.rejected)}


@router.delete("/suppressions/{suppression_id}", status_code=204)
async def delete_suppression(suppression_id: int, session: AsyncSession = Depends(get_session)):
    row = await session.get(Suppression, suppression_id)
    if row is None:
        raise HTTPException(404, "Not found")
    await session.delete(row)
    await session.commit()


# --- replies ----------------------------------------------------------------------

REPLY_FILTERS = {
    "open": ReplyStatus.OPEN,
    "done": (ReplyStatus.SENT, ReplyStatus.CLOSED, ReplyStatus.ANSWERED, ReplyStatus.DISMISSED),
}


def _reply_error(e: replies.ReplyError) -> HTTPException:
    return HTTPException(e.status, str(e))


async def _reply(session: AsyncSession, reply_id: int) -> OutreachReply:
    reply = await session.get(OutreachReply, reply_id)
    if reply is None or reply.direction != "in":
        raise HTTPException(404, "Reply not found")
    return reply


@router.get("/replies/summary", response_model=schemas.ReplySummary)
async def replies_summary(session: AsyncSession = Depends(get_session)):
    counts = dict(
        (
            await session.execute(
                select(OutreachReply.status, func.count()).where(OutreachReply.direction == "in").group_by(OutreachReply.status)
            )
        ).all()
    )
    sent = await session.scalar(
        select(func.count()).select_from(OutreachReply).where(
            OutreachReply.status == ReplyStatus.SENT, OutreachReply.sent_at > utcnow() - timedelta(hours=24)
        )
    )
    drafted, human, failed = (counts.get(s, 0) for s in (ReplyStatus.DRAFTED, ReplyStatus.NEEDS_HUMAN, ReplyStatus.FAILED))
    return schemas.ReplySummary(waiting=drafted + human + failed, drafted=drafted, needs_human=human, failed=failed, sent_24h=sent or 0)


@router.get("/replies", response_model=Page[schemas.ReplyOut])
async def list_replies(
    status: Literal["open", "done", "all", "new", "drafted", "needs_human", "closed", "sent", "failed", "answered", "dismissed"] = "open",
    campaign_id: int | None = None,
    params: PageParams = Depends(),
    session: AsyncSession = Depends(get_session),
):
    query = select(OutreachReply).where(OutreachReply.direction == "in").order_by(OutreachReply.received_at.desc(), OutreachReply.id.desc())
    if status in REPLY_FILTERS:
        query = query.where(OutreachReply.status.in_(REPLY_FILTERS[status]))
    elif status != "all":
        query = query.where(OutreachReply.status == status)
    if campaign_id is not None:
        query = query.where(OutreachReply.campaign_id == campaign_id)
    if params.q:
        query = query.where(contains(params.q, OutreachReply.from_email, OutreachReply.subject, OutreachReply.body))
    return await paginate(session, query, params)


@router.get("/replies/{reply_id}", response_model=schemas.ReplyDetail)
async def get_reply(reply_id: int, session: AsyncSession = Depends(get_session)):
    reply = await _reply(session, reply_id)
    account = await accounts.resolve(session, reply.recipient.gmail_account_id)
    jobs = accounts.identity(await engine.jobs_settings(session), account) if account else await engine.jobs_settings(session)
    turns = await replies.history(session, reply, jobs)
    detail = schemas.ReplyDetail.model_validate(reply)
    detail.history = [schemas.TurnOut(who=t.who, at=t.at, subject=t.subject, text=t.text) for t in turns]
    return detail


@router.patch("/replies/{reply_id}", response_model=schemas.ReplyOut)
async def update_reply(reply_id: int, body: schemas.ReplyPatch, session: AsyncSession = Depends(get_session)):
    reply = await _reply(session, reply_id)
    if reply.status not in (ReplyStatus.DRAFTED, ReplyStatus.NEEDS_HUMAN, ReplyStatus.FAILED):
        raise HTTPException(409, "This reply can no longer be edited")
    if body.draft_subject is not None:
        reply.draft_subject = " ".join(body.draft_subject.split())
    if body.draft_body is not None:
        reply.draft_body = body.draft_body.strip()
        # Something you changed yourself is never sent without you pressing Send.
        reply.auto_safe, reply.send_after = False, None
    await session.commit()
    return reply


@router.post("/replies/{reply_id}/send", response_model=schemas.ReplyOut)
async def send_reply(reply_id: int, js: JobServices = Depends(job_services), session: AsyncSession = Depends(get_session)):
    if not get_env().mail_live:
        raise HTTPException(409, DRY_RUN)
    if await engine.sending_stopped(session):
        raise HTTPException(409, engine.STOPPED)
    await _reply(session, reply_id)
    try:
        return await replies.send_reply(js, reply_id)
    except replies.ReplyError as e:
        raise _reply_error(e) from e


@router.post("/replies/{reply_id}/regenerate", response_model=schemas.ReplyOut)
async def regenerate_reply(reply_id: int, js: JobServices = Depends(job_services), session: AsyncSession = Depends(get_session)):
    await _reply(session, reply_id)
    try:
        reply = await replies.draft_reply(js, reply_id, force=True)
    except replies.ReplyError as e:
        raise _reply_error(e) from e
    if reply is None:
        raise HTTPException(404, "Reply not found")
    return reply


@router.post("/replies/{reply_id}/dismiss", response_model=schemas.ReplyOut)
async def dismiss_reply(reply_id: int, session: AsyncSession = Depends(get_session)):
    reply = await _reply(session, reply_id)
    if reply.status in (ReplyStatus.SENT, ReplyStatus.SENDING):
        raise HTTPException(409, f"This reply is {reply.status}")
    reply.status, reply.auto_safe, reply.send_after, reply.error = ReplyStatus.DISMISSED, False, None, None
    reply.reason = "Set aside by you"
    await session.commit()
    return reply


@router.post("/replies/{reply_id}/stop", response_model=schemas.ReplyOut)
async def stop_writing(reply_id: int, session: AsyncSession = Depends(get_session)):
    """The person does not want more mail: nothing is sent and the address joins the do-not-contact list."""
    reply = await _reply(session, reply_id)
    if reply.status in (ReplyStatus.SENT, ReplyStatus.SENDING):
        raise HTTPException(409, f"This reply is {reply.status}")
    await replies.close_reply(session, reply, "unsubscribe", "You marked this person as do not contact")
    await session.commit()
    return reply
