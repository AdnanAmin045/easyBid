"""The sender: works through running campaigns slowly and safely, one email at a time.

`tick` is called every few seconds. Each call sends at most one email, and only when every rule allows it:
the campaign's sending window and pace, its daily limit (with warm-up), and the account-wide limit and gap.
Every claim is a compare-and-set in the database, so two server instances can run `tick` without sending twice.
"""

import logging
import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.jobs import accounts
from app.jobs import gmail as gmail_lib
from app.jobs.mailbox import Mailbox, open_mailbox
from app.jobs.gmail import Attachment, GmailError
from app.jobs.models import ApplicationStatus, GmailAccount, JobApplication, JobResume
from app.jobs.schemas import JobSettings
from app.models import utcnow
from app.outreach import leads, render, verify, writer
from app.outreach.models import Campaign, CampaignStatus, Recipient, RecipientStatus, Suppression
from app.outreach.schemas import OutreachSettings
from app.services import store
from app.services.llm import AILimitReached, LLMError

logger = logging.getLogger("easybid")

SETTINGS_KEY = "outreach_settings"
JOBS_SETTINGS_KEY = "jobs_settings"

MAX_ATTEMPTS = 3
STUCK_AFTER = timedelta(minutes=10)  # a recipient stuck in "sending" means the server stopped mid-send
REPLY_WINDOW = timedelta(days=75)  # how long after the first email a thread is watched: the longest follow-up plan plus a margin
WARMUP_STEP = 10  # emails more per day while a campaign warms up
GENERATE_PER_TICK = 2
CHECKS_PER_TICK = 5
MIN_SENT_FOR_BOUNCE_RATE = 10
UNVERIFIED_RETRY = timedelta(minutes=30)  # an address whose domain could not be looked up waits this long
DEFAULT_SHEET_DAYS = [3, 4]
AUTO_REPLY = "auto_reply"  # an outcome, not a status: only a machine answered. Follow-ups stop, nobody counts as replied.
SENDING_KEY = "sending"  # {"stopped": true}: the "Stop all sending" switch. Campaigns keep their own status.
STOPPED = "All sending is stopped. Press Resume sending to send again."
# Domains many unrelated senders share: an answer from "someone else at this domain" means nothing there.
SHARED_DOMAINS = frozenset(
    "gmail.com googlemail.com yahoo.com yahoo.co.uk ymail.com outlook.com hotmail.com live.com msn.com icloud.com me.com "
    "aol.com proton.me protonmail.com pm.me gmx.de gmx.net gmx.com web.de t-online.de freenet.de posteo.de mailbox.org "
    "mail.com mail.ru yandex.com yandex.ru zoho.com qq.com 163.com personio.de m.personio.de greenhouse.io lever.co "
    "workable.com recruitee.com zendesk.com".split()
)


async def sending_stopped(session: AsyncSession) -> bool:
    return bool((await store.get_config(session, SENDING_KEY)).get("stopped"))


async def outreach_settings(session: AsyncSession) -> OutreachSettings:
    settings = OutreachSettings(**await store.get_config(session, SETTINGS_KEY))
    # Applications and campaigns use one writing-model setting from Email settings.
    jobs = await jobs_settings(session)
    return settings.model_copy(update={"model": jobs.model})


async def jobs_settings(session: AsyncSession) -> JobSettings:
    return JobSettings(**await store.get_config(session, JOBS_SETTINGS_KEY))


async def campaign_identity(session: AsyncSession, campaign: Campaign) -> JobSettings:
    """The Jobs settings with the name and signature of the Gmail this campaign sends from, as the emails will carry them."""
    jobs = await jobs_settings(session)
    account = await accounts.resolve(session, campaign.gmail_account_id)
    return accounts.identity(jobs, account) if account else jobs


# --- rules ------------------------------------------------------------------------


def next_window_open(campaign: Campaign, now: datetime) -> datetime:
    local = now.astimezone(ZoneInfo(campaign.timezone))
    for days in range(9):
        opens = (local + timedelta(days=days)).replace(hour=campaign.window_start_hour, minute=0, second=0, microsecond=0)
        if opens > local and (not campaign.weekdays_only or opens.weekday() < 5):
            return opens
    return local


def window_reason(campaign: Campaign, now: datetime) -> str | None:
    local = now.astimezone(ZoneInfo(campaign.timezone))
    if (not campaign.weekdays_only or local.weekday() < 5) and campaign.window_start_hour <= local.hour < campaign.window_end_hour:
        return None
    days = "weekdays only, " if campaign.weekdays_only else ""
    return (
        f"Outside the sending window ({campaign.window_start_hour:02d}:00 to {campaign.window_end_hour:02d}:00 "
        f"{campaign.timezone}, {days}it is {local:%a %H:%M} there now). Next send {next_window_open(campaign, now):%a %H:%M}. "
        "Change the window under Pace and schedule on this campaign"
    )


def daily_allowance(campaign: Campaign, now: datetime) -> int:
    """The campaign's daily limit, lowered while it is warming up."""
    if campaign.ramp_up and campaign.started_at:
        days = max((now - campaign.started_at).days, 0)
        return min(campaign.daily_limit, WARMUP_STEP * (days + 1))
    return campaign.daily_limit


async def delivered_since(
    session: AsyncSession, since: datetime, now: datetime, campaign_id: int | None = None, account_id: int | None = None
) -> int:
    """Emails sent in the window by one campaign, or by one Gmail account (campaigns and applications together)."""
    query = select(func.count()).select_from(Recipient).where(Recipient.last_contact_at > since, Recipient.last_contact_at <= now)
    if campaign_id is not None:
        return await session.scalar(query.where(Recipient.campaign_id == campaign_id)) or 0
    applications = select(func.count()).where(
        JobApplication.status == ApplicationStatus.SENT, JobApplication.last_contact_at > since, JobApplication.last_contact_at <= now
    )
    if account_id is not None:
        ids = await accounts.family(session, account_id)
        query, applications = query.where(Recipient.gmail_account_id.in_(ids)), applications.where(JobApplication.gmail_account_id.in_(ids))
    # One Gmail account sends both, so both count against its limit.
    return (await session.scalar(query) or 0) + (await session.scalar(applications) or 0)


async def last_send(session: AsyncSession, now: datetime, account_id: int | None = None) -> datetime | None:
    """When this Gmail account last sent anything (a campaign email or a Jobs application)."""
    recipients = select(func.max(Recipient.last_contact_at)).where(Recipient.last_contact_at <= now)
    applications = select(func.max(JobApplication.last_contact_at)).where(JobApplication.last_contact_at <= now)
    if account_id is not None:
        ids = await accounts.family(session, account_id)
        recipients, applications = recipients.where(Recipient.gmail_account_id.in_(ids)), applications.where(JobApplication.gmail_account_id.in_(ids))
    return max(filter(None, [await session.scalar(recipients), await session.scalar(applications)]), default=None)


async def account_reason(session: AsyncSession, account_id: int, now: datetime, s: OutreachSettings) -> str | None:
    """Why this Gmail account cannot send right now (its own daily limit and the gap between two emails), or None."""
    if await delivered_since(session, now - timedelta(hours=24), now, account_id=account_id) >= s.daily_limit:
        return f"Account limit reached ({s.daily_limit} emails in 24 hours from this Gmail)"
    last = await last_send(session, now, account_id)
    if last and (now - last).total_seconds() < s.min_gap_seconds:
        return "Waiting for the gap between two emails from this Gmail"
    return None


async def waiting_reason(session: AsyncSession, campaign: Campaign, now: datetime, s: OutreachSettings) -> str | None:
    """Why a running campaign cannot send right now, or None."""
    reason = window_reason(campaign, now)
    if reason:
        return reason
    day = now - timedelta(hours=24)
    if await delivered_since(session, day, now, campaign.id) >= daily_allowance(campaign, now):
        return f"Daily limit reached ({daily_allowance(campaign, now)} in 24 hours)"
    account = await accounts.resolve(session, campaign.gmail_account_id)
    if account is None:
        return "The Gmail this campaign sends from is no longer connected"
    if await delivered_since(session, day, now, account_id=account.id) >= s.daily_limit:
        return f"Account limit reached ({s.daily_limit} emails in 24 hours from {account.email}, across all its campaigns)"
    return None


# --- composing --------------------------------------------------------------------


@dataclass
class Composed:
    subject: str
    body: str
    missing: list[str]


def with_signature(text: str, jobs: JobSettings) -> str:
    """The text with the user's signature under it, unless it already ends with one.

    Emails written by hand often carry their own sign-off; adding the saved signature as well would sign twice.
    """
    signature = jobs.signature.strip() or jobs.sender_name.strip()
    if not signature or not text:
        return text
    name = jobs.sender_name.strip().lower()
    tail = " ".join(text[-600:].lower().split())
    marks = [
        " ".join(line.lower().split())
        for line in signature.splitlines()
        if "@" in line or "http" in line or (name and name in line.lower())
    ]
    marks.append(name)
    if any(mark and mark in tail for mark in marks):
        return text
    return f"{text}\n\n{signature}"


def compose(campaign: Campaign, recipient: Recipient, jobs: JobSettings) -> Composed:
    """The exact email for this recipient. Used by previews, test sends and the sender, so they always agree."""
    ctx = render.context(recipient.email, recipient.name, recipient.company, recipient.fields)
    subject = render.render(recipient.subject or campaign.subject_template, ctx, f"{recipient.id}s")
    body = render.render(recipient.body or campaign.body_template, ctx, f"{recipient.id}b")
    footer = render.render(campaign.footer, ctx, f"{recipient.id}f")
    text = body.text.rstrip()
    if campaign.append_signature:
        text = with_signature(text, jobs)
    if footer.text.strip() and text:
        text += f"\n\n{footer.text.strip()}"
    missing = list(dict.fromkeys(subject.missing + body.missing + footer.missing))
    return Composed(subject=" ".join(subject.text.split()), body=text, missing=missing)


# --- contact history --------------------------------------------------------------


async def recent_contacts(
    session: AsyncSession, emails: list[str], days: int, exclude_recipient: int | None = None
) -> dict[str, str]:
    """For each address written to within `days`, a sentence saying when. Campaign mail and Jobs applications both count."""
    if days <= 0 or not emails:
        return {}
    since = utcnow() - timedelta(days=days)
    found: dict[str, str] = {}
    for i in range(0, len(emails), 1000):
        chunk = emails[i : i + 1000]
        query = (
            select(Recipient.email, func.max(Recipient.sent_at))
            .where(Recipient.email.in_(chunk), Recipient.sent_at >= since)
            .group_by(Recipient.email)
        )
        if exclude_recipient is not None:
            query = query.where(Recipient.id != exclude_recipient)
        for email, sent_at in (await session.execute(query)).all():
            found[email] = f"Already written to on {sent_at:%d %b %Y}"
        applications = (
            select(func.lower(JobApplication.to_email), func.max(JobApplication.sent_at))
            .where(
                JobApplication.status == ApplicationStatus.SENT,
                func.lower(JobApplication.to_email).in_(chunk),
                JobApplication.sent_at >= since,
            )
            .group_by(func.lower(JobApplication.to_email))
        )
        for email, sent_at in (await session.execute(applications)).all():
            found.setdefault(email, f"Already applied to on {sent_at:%d %b %Y} (Jobs)")
    return found


async def contacted_recently(session: AsyncSession, email: str, days: int, exclude_recipient: int | None = None) -> str | None:
    return (await recent_contacts(session, [email], days, exclude_recipient)).get(email)


async def replied_before(session: AsyncSession, emails: list[str], exclude_recipient: int | None = None) -> dict[str, str]:
    """For each address that has already answered us, in any campaign or Jobs application, a sentence saying so.

    An answer is a reason to stop writing, wherever it came in, so this is not limited to a time window.
    """
    found: dict[str, str] = {}
    for i in range(0, len(emails), 1000):
        chunk = emails[i : i + 1000]
        query = select(Recipient.email).where(Recipient.email.in_(chunk), Recipient.status == RecipientStatus.REPLIED)
        if exclude_recipient is not None:
            query = query.where(Recipient.id != exclude_recipient)
        for email in await session.scalars(query):
            found[email] = "Already replied to an earlier email"
        applications = select(func.lower(JobApplication.to_email)).where(
            func.lower(JobApplication.to_email).in_(chunk), JobApplication.outcome == RecipientStatus.REPLIED
        )
        for email in await session.scalars(applications):
            found.setdefault(email, "Already replied to a job application (Jobs)")
    return found


def company_domain(address: str, my_email: str) -> str:
    """The domain of a company address, or "" for shared mail providers and the sender's own domain."""
    domain = address.rpartition("@")[2].lower()
    return "" if domain in SHARED_DOMAINS or domain == my_email.rpartition("@")[2].lower() else domain


async def thread_outcome(
    mailbox: Mailbox, my_email: str, thread_id: str, sent_id: str | None, to: str, since: datetime, company: bool = False
) -> tuple[str | None, str]:
    """(outcome, sender) for a sent email: REPLIED, AUTO_REPLY, BOUNCED, FAILED or None.

    The answer may be in its thread, or in a new conversation from the same address, or with `company` from anyone at
    its domain. `sender` is who wrote, when the answer was found outside the thread. Raises GmailError when the mailbox
    cannot be read, so callers never act on a guess.
    """
    outcome = classify_thread(await mailbox.thread(thread_id), my_email, sent_id)
    if outcome in (None, AUTO_REPLY):
        found = await mailbox.answer_from(to, since, company_domain(to, my_email) if company else "")
        if found and not found.auto:
            return RecipientStatus.REPLIED, found.sender
        if found:
            return AUTO_REPLY, found.sender
    return outcome, ""


def _answered_from(recipient: Recipient, sender: str) -> str | None:
    return f"Answered from {sender}" if sender and sender != recipient.email else None


def _stop_for_auto_reply(session: AsyncSession, recipient: Recipient, sender: str, now: datetime) -> None:
    """Only a machine answered: the address stays as sent, and no follow-up goes to it."""
    if recipient.auto_reply_at is not None:
        return
    recipient.auto_reply_at = now
    other = _answered_from(recipient, sender)
    recipient.error = "Automatic reply received" + (f" from {sender}" if other else "") + ", no follow-ups"
    store.log_event(session, "outreach_auto_reply", f"{recipient.email} sent an automatic reply, no follow-ups")


async def is_suppressed(session: AsyncSession, email: str) -> bool:
    return await session.scalar(select(Suppression.id).where(Suppression.email == email)) is not None


# --- sending ----------------------------------------------------------------------


def _fail(recipient: Recipient, message: str) -> None:
    recipient.status, recipient.error, recipient.retry_at = RecipientStatus.FAILED, message, None


def _release(campaign: Campaign) -> None:
    """Nothing went out, so the next recipient does not have to wait for a pacing delay."""
    campaign.next_send_at = None


async def _pause(session: AsyncSession, campaign_ids: list[int], reason: str, notify) -> None:
    await session.execute(
        update(Campaign)
        .where(Campaign.id.in_(campaign_ids), Campaign.status == CampaignStatus.RUNNING)
        .values(status=CampaignStatus.PAUSED, pause_reason=reason[:300], next_send_at=None)
    )
    store.log_event(session, "outreach_paused", reason, "warning")
    if notify:
        await notify(f"Outreach paused: {reason}")


async def finish_if_done(session: AsyncSession, campaign: Campaign, now: datetime, notify=None) -> bool:
    waiting = Recipient.status.in_([RecipientStatus.PENDING, RecipientStatus.SENDING])
    # someone who has been written to and still has follow-ups ahead is not finished
    waiting = or_(waiting, (Recipient.status == RecipientStatus.SENT) & (Recipient.followups_sent < followups_due(campaign)))
    open_left = await session.scalar(select(func.count()).select_from(Recipient).where(Recipient.campaign_id == campaign.id, waiting))
    if open_left:
        return False
    campaign.status, campaign.finished_at, campaign.next_send_at = CampaignStatus.COMPLETED, now, None
    store.log_event(session, "outreach_completed", f"Campaign '{campaign.name}' finished")
    if notify:
        await notify(f"Outreach campaign '{campaign.name}' finished.")
    return True


def followups_due(campaign: Campaign):
    """SQL: how many follow-ups each recipient of the campaign is due, see followup_count(). None after an automatic reply."""
    planned = func.greatest(len(campaign.followups or []), func.jsonb_array_length(Recipient.followup_bodies))
    return case((Recipient.auto_reply_at.is_not(None), 0), else_=planned)


async def _claim_recipient(session: AsyncSession, campaign: Campaign, now: datetime) -> Recipient | None:
    query = (
        select(Recipient)
        .where(
            Recipient.campaign_id == campaign.id,
            Recipient.status == RecipientStatus.PENDING,
            or_(Recipient.retry_at.is_(None), Recipient.retry_at <= now),
        )
        .order_by(Recipient.position, Recipient.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if campaign.mode == "ai":
        query = query.where(Recipient.body != "")  # the AI writes ahead of the sender
    recipient = await session.scalar(query)
    if recipient:
        recipient.status = RecipientStatus.SENDING
        recipient.attempts += 1
    return recipient


def followup_count(campaign: Campaign, recipient: Recipient) -> int:
    """How many follow-ups this person is due: the campaign's, or more when their sheet row wrote more."""
    return max(len(campaign.followups or []), len(recipient.followup_bodies or []))


def followup_plan(campaign: Campaign, recipient: Recipient, step: int) -> dict:
    """Follow-up `step` (0 based) of this person: {days, subject, body, attach_resume}.

    The text is the one in their sheet row, else the campaign's follow-up of the same number (empty when neither has
    one). The delay is the campaign step's own, else the one chosen in the settings for follow-ups of the sheet.
    """
    own = recipient.followup_bodies or []
    steps = campaign.followups or []
    base = steps[step] if step < len(steps) else {}
    sheet_days = campaign.sheet_followup_days or DEFAULT_SHEET_DAYS
    return {
        "days": base.get("days") or sheet_days[min(step, len(sheet_days) - 1)],
        "subject": base.get("subject", ""),
        "body": (own[step] if step < len(own) else "") or base.get("body", ""),
        "attach_resume": bool(base.get("attach_resume")),
    }


def compose_followup(campaign: Campaign, recipient: Recipient, step: int, jobs: JobSettings) -> Composed:
    """Follow-up number `step` (0 based) for this recipient, in the same conversation as the first email."""
    plan = followup_plan(campaign, recipient, step)
    ctx = render.context(recipient.email, recipient.name, recipient.company, recipient.fields)
    body = render.render(plan["body"], ctx, f"{recipient.id}f{step}b")
    own_subject = render.render(plan.get("subject", ""), ctx, f"{recipient.id}f{step}s")
    # What was actually sent, or for a preview of someone not written to yet, what the first email will say.
    first = recipient.sent_subject or compose(campaign, recipient, jobs).subject
    subject = own_subject.text.strip() or (first if first.lower().startswith("re:") else f"Re: {first}")
    text = body.text.rstrip()
    if campaign.append_signature:
        text = with_signature(text, jobs)
    footer = render.render(campaign.footer, ctx, f"{recipient.id}f{step}t").text.strip()
    if footer and text:
        text += f"\n\n{footer}"
    return Composed(subject=" ".join(subject.split()), body=text, missing=list(dict.fromkeys(body.missing + own_subject.missing)))


async def _claim_followup(
    session: AsyncSession, campaign: Campaign, now: datetime, s: OutreachSettings, gated_account_id: int
) -> tuple[Recipient, int] | None:
    """The next person whose follow-up is due, marked as being sent. (recipient, step index).

    A follow-up goes from the Gmail the first email went from. `gated_account_id` is the account whose limits were
    already checked; anyone from another account (the campaign was switched) has that account checked here.
    """
    steps = campaign.followups or []
    sheet_days = campaign.sheet_followup_days or DEFAULT_SHEET_DAYS
    soonest = min([step["days"] for step in steps] + sheet_days)
    # Most of these are not due yet and are read again every tick: only what decides that is read (the rest of the
    # row is egress the database bills), and the one picked is then read in full.
    rows = await session.execute(
        select(Recipient.id, Recipient.last_contact_at, Recipient.followups_sent, Recipient.followup_bodies, Recipient.gmail_account_id)
        .where(
            Recipient.campaign_id == campaign.id,
            Recipient.status == RecipientStatus.SENT,
            Recipient.followups_sent < followups_due(campaign),
            Recipient.gmail_thread_id.is_not(None),
            Recipient.last_contact_at <= now - timedelta(days=soonest),
            or_(Recipient.retry_at.is_(None), Recipient.retry_at <= now),
        )
        .order_by(Recipient.last_contact_at)
        .limit(50)
        .with_for_update(skip_locked=True)
    )
    for row in rows.all():
        step = row.followups_sent
        if row.last_contact_at + timedelta(days=followup_plan(campaign, row, step)["days"]) <= now:
            if row.gmail_account_id not in (None, gated_account_id) and await account_reason(
                session, row.gmail_account_id, now, s
            ):
                continue
            recipient = await session.get(Recipient, row.id)  # locked by the query above
            recipient.status = RecipientStatus.SENDING
            return recipient, step
    return None


async def _deliver_followup(js, session: AsyncSession, campaign: Campaign, recipient: Recipient, step: int, now: datetime) -> bool:
    """Send follow-up `step`, after making sure the person has not answered and the address is still fine."""

    def settle(error: str | None = None, skip: bool = False, retry_in: timedelta | None = None) -> bool:
        recipient.status, recipient.error = RecipientStatus.SENT, error
        recipient.retry_at = now + retry_in if retry_in else None
        if skip:  # give up on this step, the next one (if any) follows its own delay
            recipient.followups_sent, recipient.followup_errors = step + 1, 0
        _release(campaign)
        return False

    if await is_suppressed(session, recipient.email):
        recipient.followups_sent = followup_count(campaign, recipient)
        settle("On the do-not-contact list, no follow-ups")
        await session.commit()
        return False

    if await replied_before(session, [recipient.email], exclude_recipient=recipient.id):
        # They answered another email of ours (another campaign, or a job application): no more follow-ups.
        settle()
        recipient.status = RecipientStatus.REPLIED
        await session.commit()
        return False

    # The conversation lives in the mailbox the first email went from, so the follow-up goes from there too.
    account = await accounts.resolve(session, recipient.gmail_account_id) if recipient.gmail_account_id else None
    if account is None:
        recipient.followups_sent = followup_count(campaign, recipient)
        settle("Sent from a Gmail account that is no longer connected, no follow-ups")
        await session.commit()
        return False
    try:
        mailbox = open_mailbox(js, account)
        # Never follow up blind: look at the conversation, and at anything else they have written, first.
        outcome, sender = await thread_outcome(
            mailbox, account.email, recipient.gmail_thread_id, recipient.gmail_message_id, recipient.email, recipient.sent_at, company=True
        )
    except GmailError as e:
        settle(f"Could not check for a reply, will try again: {e}", retry_in=timedelta(minutes=15))
        await session.commit()
        return False
    if outcome == RecipientStatus.FAILED:
        settle()
        recipient.status, recipient.error = RecipientStatus.FAILED, SENDAS_FAILED.format(address=account.email)
        await _pause(session, [campaign.id], recipient.error, js.notify)
        await session.commit()
        return False
    if outcome == AUTO_REPLY:
        settle(recipient.error)
        _stop_for_auto_reply(session, recipient, sender, now)
        await session.commit()
        return False
    if outcome:
        settle(_answered_from(recipient, sender))
        recipient.status = outcome
        if outcome == RecipientStatus.BOUNCED:
            recipient.error = "Gmail could not deliver this email"
            if not await is_suppressed(session, recipient.email):
                session.add(Suppression(email=recipient.email, reason="Bounced"))
        await session.commit()
        return False

    jobs = accounts.identity(await jobs_settings(session), account)
    composed = compose_followup(campaign, recipient, step, jobs)
    if composed.missing or not composed.body.strip():
        settle("Follow-up %d skipped: missing value for %s" % (step + 1, ", ".join(composed.missing) or "the message"), skip=True)
        await session.commit()
        return False

    attachment = None
    if followup_plan(campaign, recipient, step)["attach_resume"] and campaign.resume_id and campaign.resume:
        data = await session.scalar(select(JobResume.data).where(JobResume.id == campaign.resume_id))
        attachment = Attachment(campaign.resume.filename, campaign.resume.content_type, data)
    message = gmail_lib.build_message(
        sender_email=account.email,
        sender_name=jobs.sender_name,
        to=recipient.email,
        cc=[],
        subject=composed.subject,
        body=composed.body,
        attachment=attachment,
        in_reply_to=recipient.rfc_id or None,
    )
    try:
        await mailbox.send(message, thread_id=recipient.gmail_thread_id)
    except GmailError as e:
        text = str(e)
        code = e.status_code
        store.log_event(session, "outreach_send_failed", f"{recipient.email} (follow-up {step + 1}): {text}", "error")
        if e.outcome_unknown:
            settle(f"Follow-up {step + 1}: {text}", skip=True)  # it may have gone, so it is not repeated
        elif code == 401 or (code == 400 and ("revoked" in text or "expired" in text)):
            settle()
            await _pause(session, await _campaigns_of_mailbox(session, account, campaign.id), _revoked_reason(account, text), js.notify)
        elif code == 429 or (code == 403 and any(w in text.lower() for w in ("rate", "quota", "limit"))):
            settle()
            await _pause(session, [campaign.id], _limited_reason(account, text), js.notify)
        elif e.unreachable:
            settle(text, retry_in=timedelta(minutes=15))  # nothing was sent, so this try is not counted
        elif code is None or code >= 500:
            recipient.followup_errors += 1
            if recipient.followup_errors >= MAX_ATTEMPTS:
                settle(f"Follow-up {step + 1} failed: {text}", skip=True)
            else:
                settle(text, retry_in=timedelta(minutes=5 * recipient.followup_errors))
        else:
            settle(f"Follow-up {step + 1} refused: {text}", skip=True)
        await session.commit()
        return False

    recipient.status, recipient.error, recipient.retry_at = RecipientStatus.SENT, None, None
    recipient.followups_sent, recipient.followup_errors = step + 1, 0
    recipient.last_contact_at = now
    recipient.rfc_id = str(message["Message-ID"])
    store.log_event(session, "outreach_followup", f"Follow-up {step + 1} sent to {recipient.email} ({campaign.name})")
    await session.commit()
    return True


async def send_next(js, campaign_id: int, now: datetime) -> bool:
    """Send one email of this campaign if it is allowed to. True when an email went out."""
    async with js.sessions() as session:
        s = await outreach_settings(session)
        campaign = await session.get(Campaign, campaign_id, populate_existing=True)
        if campaign is None or campaign.status != CampaignStatus.RUNNING:
            return False
        if await waiting_reason(session, campaign, now, s):
            return False
        account = await accounts.resolve(session, campaign.gmail_account_id)
        if account is None:
            return False
        last = await last_send(session, now, account.id)
        if last and (now - last).total_seconds() < s.min_gap_seconds:
            return False

        # Reserve the next slot. Whoever wins this update sends; any other instance sees zero rows.
        delay = random.uniform(campaign.min_delay_seconds, campaign.max_delay_seconds)
        slot = await session.execute(
            update(Campaign)
            .where(
                Campaign.id == campaign_id,
                Campaign.status == CampaignStatus.RUNNING,
                or_(Campaign.next_send_at.is_(None), Campaign.next_send_at <= now),
            )
            .values(next_send_at=now + timedelta(seconds=delay))
        )
        if slot.rowcount != 1:
            await session.rollback()
            return False

        # Follow-ups that are due go first: those people are already warm.
        due = await _claim_followup(session, campaign, now, s, account.id)
        if due:
            await session.commit()
            return await _deliver_followup(js, session, campaign, due[0], due[1], now)

        recipient = await _claim_recipient(session, campaign, now)
        if recipient is None:
            await session.refresh(campaign)
            if not await finish_if_done(session, campaign, now, js.notify):
                campaign.next_send_at = None  # nothing ready yet (retries waiting, AI still writing)
            await session.commit()
            return False
        await session.commit()

        return await _deliver(js, session, campaign, recipient, now)


async def _deliver(js, session: AsyncSession, campaign: Campaign, recipient: Recipient, now: datetime) -> bool:
    s = await outreach_settings(session)
    jobs = await jobs_settings(session)

    if await is_suppressed(session, recipient.email):
        recipient.status, recipient.error = RecipientStatus.SKIPPED, "On the do-not-contact list"
        _release(campaign)
        await session.commit()
        return False
    # The address is checked again right before the first email: it may have been added before the checks
    # existed, or its domain may have stopped taking mail since. Never risk a bounce on it.
    why = verify.problem(await verify.check(recipient.email, js.lookup))
    if why == verify.UNVERIFIED:
        recipient.status, recipient.attempts = RecipientStatus.PENDING, recipient.attempts - 1
        recipient.retry_at, recipient.error = now + UNVERIFIED_RETRY, f"{why}, trying again later"
        _release(campaign)
        await session.commit()
        return False
    if why:
        recipient.status, recipient.error = RecipientStatus.SKIPPED, f"Not sent, would bounce: {why}"
        _release(campaign)
        await session.commit()
        return False
    if not recipient.allow_recent:
        reason = (await replied_before(session, [recipient.email], exclude_recipient=recipient.id)).get(recipient.email)
        reason = reason or await contacted_recently(session, recipient.email, s.skip_recent_days, exclude_recipient=recipient.id)
        if reason:
            recipient.status, recipient.error = RecipientStatus.SKIPPED, reason
            _release(campaign)
            await session.commit()
            return False

    account = await accounts.resolve(session, campaign.gmail_account_id)
    if account is None:
        recipient.status, recipient.attempts = RecipientStatus.PENDING, recipient.attempts - 1
        await _pause(session, [campaign.id], "The Gmail this campaign sends from is not connected", js.notify)
        await session.commit()
        return False
    jobs = accounts.identity(jobs, account)

    composed = compose(campaign, recipient, jobs)
    problem = None
    if composed.missing:
        problem = "Missing value for: " + ", ".join(composed.missing) + ". Fill it in and retry."
    elif not composed.subject:
        problem = "No subject"
    elif not composed.body.strip():
        problem = "No message body"
    if problem:
        _fail(recipient, problem)
        _release(campaign)
        await session.commit()
        return False

    attachment = None
    if campaign.attach_first and campaign.resume_id and campaign.resume:
        data = await session.scalar(select(JobResume.data).where(JobResume.id == campaign.resume_id))
        attachment = Attachment(campaign.resume.filename, campaign.resume.content_type, data)
    message = gmail_lib.build_message(
        sender_email=account.email,
        sender_name=jobs.sender_name,
        to=recipient.email,
        cc=[],
        subject=composed.subject,
        body=composed.body,
        attachment=attachment,
    )
    try:
        result = await open_mailbox(js, account).send(message)
    except GmailError as e:
        await _handle_send_error(js, session, campaign, recipient, e, now, account)
        await session.commit()
        return False

    recipient.status, recipient.error, recipient.retry_at = RecipientStatus.SENT, None, None
    recipient.sent_at = recipient.last_contact_at = now
    recipient.sent_subject, recipient.rfc_id = composed.subject, str(message["Message-ID"])
    recipient.gmail_message_id, recipient.gmail_thread_id = result.get("id"), result.get("threadId")
    recipient.gmail_account_id = account.id
    store.log_event(session, "outreach_sent", f"Sent to {recipient.email} ({campaign.name})")
    await session.commit()
    return True


def _limited_reason(account: GmailAccount, text: str) -> str:
    return f"{account.email} is being limited by its mail server. {text}" if account.kind == "smtp" else f"Gmail is limiting this account. {text}"


def _revoked_reason(account: GmailAccount, text: str) -> str:
    if account.kind == "smtp":
        return f"{account.email}: {text} Fix the mailbox in Email settings, then resume."
    return f"Gmail access for {account.email} was revoked. Connect it again, then resume."


async def _campaigns_of_mailbox(session: AsyncSession, account: GmailAccount, campaign_id: int) -> list[int]:
    """Running campaigns that send from this mailbox (a Gmail and its "send as" aliases share one login), with the
    campaign that hit the error. Campaigns on other mailboxes carry on: their login is fine."""
    ids = await accounts.family(session, account.id)
    default = await accounts.default_account(session)
    uses = Campaign.gmail_account_id.in_(ids)
    if default is not None and default.id in ids:
        uses = or_(uses, Campaign.gmail_account_id.is_(None))  # no Gmail chosen: they send from the default one
    running = await session.scalars(select(Campaign.id).where(Campaign.status == CampaignStatus.RUNNING, uses))
    return sorted({*running, campaign_id})


async def _handle_send_error(
    js, session: AsyncSession, campaign: Campaign, recipient: Recipient, e: GmailError, now: datetime, account: GmailAccount
) -> None:
    text = str(e)
    code = e.status_code
    store.log_event(session, "outreach_send_failed", f"{recipient.email}: {text}", "error")
    if e.outcome_unknown:
        # Gmail may have sent it. Retrying could email the person twice, so a human decides.
        _fail(recipient, text)
        return
    if code == 401 or (code == 400 and ("revoked" in text or "expired" in text)):
        recipient.status, recipient.attempts = RecipientStatus.PENDING, recipient.attempts - 1
        await _pause(session, await _campaigns_of_mailbox(session, account, campaign.id), _revoked_reason(account, text), js.notify)
        return
    if code == 429 or (code == 403 and any(w in text.lower() for w in ("rate", "quota", "limit"))):
        recipient.status, recipient.attempts, recipient.error = RecipientStatus.PENDING, recipient.attempts - 1, text
        await _pause(session, [campaign.id], _limited_reason(account, text), js.notify)
        return
    if e.unreachable:
        # The mail server could not be reached, so nothing was sent and nobody is marked failed. A connection that only
        # fails now and then is tried again a little later; one that keeps failing pauses the campaign.
        recipient.status, recipient.error = RecipientStatus.PENDING, text
        if recipient.attempts < MAX_ATTEMPTS:
            recipient.retry_at = now + timedelta(minutes=2 * recipient.attempts)
            return
        recipient.attempts = 0
        await _pause(session, [campaign.id], f"{text} Nothing was sent. Fix the connection, then resume.", js.notify)
        return
    if (code is None or code >= 500) and recipient.attempts < MAX_ATTEMPTS:
        recipient.status, recipient.error = RecipientStatus.PENDING, text
        recipient.retry_at = now + timedelta(minutes=5 * recipient.attempts)
        return
    _fail(recipient, text)


# --- AI writing ahead of the sender -----------------------------------------------


async def generate_ahead(js, now: datetime) -> None:
    """For running AI campaigns, write the next few emails so the sender always has one ready."""
    async with js.sessions() as session:
        s = await outreach_settings(session)
        jobs = await jobs_settings(session)
        campaigns = list(
            await session.scalars(
                select(Campaign).where(Campaign.status == CampaignStatus.RUNNING, Campaign.mode == "ai").order_by(Campaign.id)
            )
        )
        if not campaigns:
            return
        problem = js.llm.model_problem(s.model)
        if problem:
            await _pause(session, [c.id for c in campaigns], f"The AI model is unavailable: {problem}", js.notify)
            await session.commit()
            return
        jobs_for = []
        for campaign in campaigns:
            rows = await session.scalars(
                select(Recipient)
                .where(
                    Recipient.campaign_id == campaign.id,
                    Recipient.status == RecipientStatus.PENDING,
                    Recipient.body == "",
                    or_(Recipient.retry_at.is_(None), Recipient.retry_at <= now),
                )
                .order_by(Recipient.position, Recipient.id)
                .limit(GENERATE_PER_TICK)
            )
            jobs_for += [(campaign.ai_brief, r.id, r.email, r.name, r.company, r.fields) for r in rows]

    for brief, recipient_id, email, name, company, fields in jobs_for:
        ctx = render.context(email, name, company, fields)
        try:
            subject, body = await writer.write_for_recipient(js.llm, s.model, brief, ctx, jobs.sender_name)
            error = None
        except AILimitReached:
            break  # the rest wait, untouched, until the limit starts again
        except LLMError as e:
            subject = body = ""
            error = f"The AI could not write this email: {e}"
        async with js.sessions() as session:
            recipient = await session.get(Recipient, recipient_id, populate_existing=True)
            if recipient is None or recipient.status != RecipientStatus.PENDING or recipient.body:
                continue  # edited or sent by someone else in the meantime
            if error:
                recipient.attempts += 1
                recipient.error = error
                if recipient.attempts >= MAX_ATTEMPTS:
                    _fail(recipient, error)
                else:
                    recipient.retry_at = now + timedelta(minutes=5 * recipient.attempts)
            else:
                recipient.subject, recipient.body, recipient.error = subject, body, None
            await session.commit()


# --- replies and bounces ----------------------------------------------------------


SENDAS_FAILED = (
    "Gmail could not send this email as {address}: the 'Send mail as' settings in Gmail are wrong or out of date. "
    "Fix them in Gmail (Settings, Accounts and Import, Send mail as, edit info), then retry."
)


def classify_thread(messages: list[dict], my_email: str, sent_id: str | None) -> str | None:
    """BOUNCED, REPLIED, AUTO_REPLY, or FAILED when something other than our own message is in the thread.

    FAILED is Gmail telling us it could not send as a "Send mail as" address. The email never left, and the address
    it was meant for did nothing wrong, so it is neither a bounce nor a reason to stop writing to them."""
    outcome = None
    for message in messages:
        if message.get("id") == sent_id:
            continue
        headers = {h["name"].lower(): h["value"] for h in message.get("payload", {}).get("headers", [])}
        sender = headers.get("from", "").lower()
        if "mailer-daemon" in sender or "postmaster" in sender:
            if "send mail as" in message.get("snippet", "").lower():
                return RecipientStatus.FAILED
            return RecipientStatus.BOUNCED
        if my_email.lower() in sender:
            continue  # our own follow-up
        if headers.get("auto-submitted", "no").strip().lower() not in ("", "no"):
            outcome = outcome or AUTO_REPLY  # out-of-office and other automatic answers
            continue
        outcome = RecipientStatus.REPLIED
    return outcome


async def check_replies(js, now: datetime) -> None:
    async with js.sessions() as session:
        if not await accounts.any_connected(session):
            return
        s = await outreach_settings(session)
        recent = now - timedelta(days=1)
        rows = list(
            await session.scalars(
                select(Recipient)
                .where(
                    Recipient.status == RecipientStatus.SENT,
                    Recipient.gmail_thread_id.is_not(None),
                    Recipient.gmail_account_id.is_not(None),
                    Recipient.sent_at > now - REPLY_WINDOW,
                    # Fresh sends are looked at often, older ones every few hours.
                    or_(
                        Recipient.checked_at.is_(None),
                        # Just sent: a bounce or a Gmail "Send mail as" failure arrives within minutes, and the campaign should stop at once.
                        (Recipient.sent_at > now - timedelta(minutes=30)) & (Recipient.checked_at < now - timedelta(minutes=2)),
                        (Recipient.sent_at > recent) & (Recipient.checked_at < now - timedelta(minutes=15)),
                        Recipient.checked_at < now - timedelta(hours=3),
                    ),
                )
                .order_by(Recipient.checked_at.asc().nulls_first())
                .limit(CHECKS_PER_TICK)
            )
        )
        if not rows:
            return
        found = await session.scalars(select(GmailAccount).where(GmailAccount.id.in_({r.gmail_account_id for r in rows})).execution_options(populate_existing=True))
        mailboxes = {a.id: a for a in await accounts.with_parents(session, list(found))}
        touched: set[int] = set()
        broken: dict[int, str] = {}  # campaigns whose Gmail could not send as its address
        for recipient in rows:
            recipient.checked_at = now
            account = mailboxes.get(recipient.gmail_account_id)
            if account is None:
                continue  # its Gmail was disconnected, there is nothing left to read
            try:
                outcome, sender = await thread_outcome(
                    open_mailbox(js, account),
                    account.email,
                    recipient.gmail_thread_id,
                    recipient.gmail_message_id,
                    recipient.email,
                    recipient.sent_at,
                    company=True,
                )
            except GmailError as e:
                logger.warning("Could not look for answers from %s: %s", recipient.email, e)
                continue
            if outcome == RecipientStatus.FAILED:
                recipient.status, recipient.error = RecipientStatus.FAILED, SENDAS_FAILED.format(address=account.email)
                broken[recipient.campaign_id] = recipient.error
            elif outcome == RecipientStatus.BOUNCED:
                recipient.status, recipient.error = RecipientStatus.BOUNCED, "The email could not be delivered"
                if not await is_suppressed(session, recipient.email):
                    session.add(Suppression(email=recipient.email, reason="Bounced"))
                touched.add(recipient.campaign_id)
            elif outcome == AUTO_REPLY:
                _stop_for_auto_reply(session, recipient, sender, now)
            elif outcome == RecipientStatus.REPLIED:
                recipient.status, recipient.error = RecipientStatus.REPLIED, _answered_from(recipient, sender)
                leads.on_reply(recipient, now)
                store.log_event(session, "outreach_reply", f"{recipient.email} replied")
        await session.flush()
        for campaign_id, reason in broken.items():
            await _pause(session, [campaign_id], reason, js.notify)
        for campaign_id in touched:
            await _pause_on_bounces(js, session, campaign_id, s)
        await session.commit()


async def _pause_on_bounces(js, session: AsyncSession, campaign_id: int, s: OutreachSettings) -> None:
    counts = dict(
        (await session.execute(select(Recipient.status, func.count()).where(Recipient.campaign_id == campaign_id).group_by(Recipient.status))).all()
    )
    delivered = sum(counts.get(status, 0) for status in RecipientStatus.DELIVERED)
    bounced = counts.get(RecipientStatus.BOUNCED, 0)
    if delivered >= MIN_SENT_FOR_BOUNCE_RATE and bounced * 100 >= s.bounce_pause_percent * delivered:
        await _pause(
            session,
            [campaign_id],
            f"{bounced} of {delivered} emails bounced. Check the list before continuing, bad addresses hurt your Gmail reputation.",
            js.notify,
        )


# --- the loop ---------------------------------------------------------------------


async def recover_stuck(js, now: datetime) -> None:
    async with js.sessions() as session:
        old = Recipient.status == RecipientStatus.SENDING, Recipient.updated_at < now - STUCK_AFTER
        stuck = await session.execute(
            update(Recipient)
            .where(*old, Recipient.sent_at.is_(None))
            .values(
                status=RecipientStatus.FAILED,
                error="The server stopped while sending this. Check Gmail's Sent folder before retrying.",
            )
        )
        # A follow-up that was interrupted is skipped, never repeated: it may already have gone.
        interrupted = await session.execute(
            update(Recipient)
            .where(*old, Recipient.sent_at.is_not(None))
            .values(
                status=RecipientStatus.SENT,
                followups_sent=Recipient.followups_sent + 1,
                error="A follow-up was interrupted by a server stop and skipped. Check Gmail's Sent folder.",
            )
        )
        if stuck.rowcount or interrupted.rowcount:
            store.log_event(session, "outreach_recovered", f"{stuck.rowcount + interrupted.rowcount} email(s) were left half-sent", "warning")
        await session.commit()


async def tick(js, now: datetime | None = None) -> int:
    """One pass of the sender. Returns how many emails went out: at most one per Gmail account."""
    now = now or utcnow()
    await recover_stuck(js, now)
    async with js.sessions() as session:
        running = list(await session.scalars(select(Campaign.id).where(Campaign.status == CampaignStatus.RUNNING).order_by(Campaign.id)))
        if await sending_stopped(session):
            running = []  # nothing goes out; reply checks below carry on
    sent = 0
    busy: set[int] = set()  # Gmail accounts that already sent this pass; the gap between two emails forbids a second
    for campaign_id in running:
        async with js.sessions() as session:
            campaign = await session.get(Campaign, campaign_id)
            account = await accounts.resolve(session, campaign.gmail_account_id) if campaign else None
        if account is None or accounts.root_id(account) in busy:
            continue
        if await send_next(js, campaign_id, now):
            sent += 1
            busy.add(accounts.root_id(account))
    await generate_ahead(js, now)
    await check_replies(js, now)
    try:
        # Imported here because the reply assistant builds on this module.
        from app.outreach import replies

        await replies.tick(js, now)
    except Exception:  # whatever goes wrong there, the sender above keeps working
        logger.exception("The reply assistant failed")
    try:
        await leads.send_reminders(js, now)
    except Exception:
        logger.exception("Lead reminders failed")
    return sent
