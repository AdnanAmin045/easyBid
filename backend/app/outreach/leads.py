"""Leads: everyone who answered a campaign, where each conversation stands, and reminders to follow up.

The stage moves by itself from what people write (see INTENT_STAGE), only forward, and never once you set it yourself.
A reminder you set goes out as a notification (Telegram) when it is due, once.
"""

import logging
from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.outreach.models import Campaign, LeadStage, Recipient
from app.services import store

logger = logging.getLogger("easybid")

# What the reply assistant reads in a message, and the stage that puts the lead at.
INTENT_STAGE = {
    "interested": LeadStage.INTERESTED,
    "question": LeadStage.INTERESTED,
    "pricing": LeadStage.INTERESTED,
    "meeting_request": LeadStage.MEETING,
    "not_interested": LeadStage.LOST,
    "unsubscribe": LeadStage.LOST,
}
# Forward order of the open stages; won and lost close a lead.
RANK = {LeadStage.NEW: 0, LeadStage.INTERESTED: 1, LeadStage.MEETING: 2, LeadStage.PROPOSAL: 3, LeadStage.WON: 4}
REMINDERS_PER_PASS = 20

STAGE_LABEL = {
    LeadStage.NEW: "New",
    LeadStage.INTERESTED: "Interested",
    LeadStage.MEETING: "Meeting",
    LeadStage.PROPOSAL: "Proposal sent",
    LeadStage.WON: "Won",
    LeadStage.LOST: "Lost",
}


def _set(recipient: Recipient, stage: str, by: str, now: datetime) -> None:
    if recipient.lead_stage != stage:
        recipient.lead_stage, recipient.lead_stage_at = stage, now
    recipient.lead_stage_by = by


def on_reply(recipient: Recipient, at: datetime) -> None:
    """They wrote: they are a lead from now on, and the latest message time is kept for sorting."""
    if not recipient.last_reply_at or at > recipient.last_reply_at:
        recipient.last_reply_at = at
    if not recipient.lead_stage:
        _set(recipient, LeadStage.NEW, "ai", at)


def on_intent(recipient: Recipient, intent: str, now: datetime) -> None:
    """Move the stage from what the assistant read in their message. Your own choice always wins."""
    if not recipient.lead_stage:
        on_reply(recipient, now)
    if recipient.lead_stage_by == "you":
        return
    target = INTENT_STAGE.get(intent)
    current = recipient.lead_stage
    if target is None or current == target or current in (LeadStage.WON, LeadStage.LOST):
        return
    if target != LeadStage.LOST and RANK[target] < RANK.get(current, 0):
        return  # a question after a meeting request does not move the lead back
    _set(recipient, target, "ai", now)


def set_by_you(recipient: Recipient, stage: str, now: datetime) -> None:
    _set(recipient, stage, "you" if stage else "", now)


async def send_reminders(js, now: datetime) -> int:
    """Notify every reminder that is due and was not sent yet. Returns how many went out."""
    async with js.sessions() as session:
        rows = (
            await session.execute(
                select(Recipient, Campaign.name)
                .join(Campaign, Campaign.id == Recipient.campaign_id)
                .where(
                    Recipient.remind_at.is_not(None),
                    Recipient.remind_at <= now,
                    or_(Recipient.reminded_at.is_(None), Recipient.reminded_at < Recipient.remind_at),
                )
                .order_by(Recipient.remind_at)
                .limit(REMINDERS_PER_PASS)
                .with_for_update(of=Recipient, skip_locked=True)
            )
        ).all()
        messages = []
        for recipient, campaign in rows:
            recipient.reminded_at = now
            who = " ".join(x for x in (recipient.name, f"<{recipient.email}>", f"at {recipient.company}" if recipient.company else "") if x)
            note = f"\n\nYour note: {recipient.lead_notes[:500]}" if recipient.lead_notes.strip() else ""
            stage = STAGE_LABEL.get(recipient.lead_stage, "not a lead yet")
            messages.append(f"Reminder: follow up with {who} ({stage}, campaign '{campaign}').{note}")
        if rows:
            store.log_event(session, "outreach_lead_reminder", f"{len(rows)} lead reminder(s) sent")
        await session.commit()
    for text in messages:
        await js.notify(text)
    return len(messages)


async def lead_of(session: AsyncSession, recipient_id: int) -> tuple[Recipient, str] | None:
    row = (
        await session.execute(select(Recipient, Campaign.name).join(Campaign, Campaign.id == Recipient.campaign_id).where(Recipient.id == recipient_id))
    ).first()
    return (row[0], row[1]) if row else None
