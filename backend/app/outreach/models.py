"""Tables of bulk outreach: campaigns, their recipients, saved templates and the do-not-contact list."""

from datetime import datetime

from sqlalchemy import Boolean, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.jobs.models import JobResume
from app.models import Base, UTCDateTime, utcnow


class CampaignStatus:
    DRAFT = "draft"  # being set up, nothing is sent
    RUNNING = "running"
    PAUSED = "paused"  # by the user, or by a safety rule (see pause_reason)
    COMPLETED = "completed"  # every recipient has an outcome
    CANCELLED = "cancelled"


class RecipientStatus:
    PENDING = "pending"
    SENDING = "sending"  # claimed by the sender
    SENT = "sent"
    REPLIED = "replied"  # a person answered in the thread
    BOUNCED = "bounced"  # Gmail could not deliver it
    FAILED = "failed"
    SKIPPED = "skipped"  # held back: suppressed, contacted recently, bad domain, cancelled

    # A message left Gmail for these.
    DELIVERED = (SENT, REPLIED, BOUNCED)


class LeadStage:
    """Where a conversation with someone who answered stands. "" means they are not a lead (yet)."""

    NEW = "new"  # answered, not looked at yet
    INTERESTED = "interested"
    MEETING = "meeting"  # a call or meeting is asked for or booked
    PROPOSAL = "proposal"  # a quote or proposal went out
    WON = "won"
    LOST = "lost"

    ALL = (NEW, INTERESTED, MEETING, PROPOSAL, WON, LOST)
    ACTIVE = (NEW, INTERESTED, MEETING, PROPOSAL)


class Campaign(Base):
    __tablename__ = "outreach_campaigns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(20), default=CampaignStatus.DRAFT, index=True)
    pause_reason: Mapped[str] = mapped_column(String(300), default="")
    # template: one subject/body with {{variables}} for everyone. ai: the model writes each email from ai_brief.
    mode: Mapped[str] = mapped_column(String(10), default="template")
    subject_template: Mapped[str] = mapped_column(String(300), default="")
    body_template: Mapped[str] = mapped_column(Text, default="")
    ai_brief: Mapped[str] = mapped_column(Text, default="")
    footer: Mapped[str] = mapped_column(Text, default="")  # e.g. an opt-out line
    append_signature: Mapped[bool] = mapped_column(Boolean, default=True)
    resume_id: Mapped[int | None] = mapped_column(ForeignKey("job_resumes.id", ondelete="SET NULL"))
    # Which Gmail the campaign sends from; None means the default account.
    gmail_account_id: Mapped[int | None] = mapped_column(ForeignKey("gmail_accounts.id", ondelete="SET NULL"))
    attach_first: Mapped[bool] = mapped_column(Boolean, default=True)  # attach the CV to the first email

    # Pacing: a random wait between two emails, inside a daily window, never more than daily_limit in 24 hours.
    min_delay_seconds: Mapped[int] = mapped_column(Integer, default=45)
    max_delay_seconds: Mapped[int] = mapped_column(Integer, default=150)
    daily_limit: Mapped[int] = mapped_column(Integer, default=40)
    window_start_hour: Mapped[int] = mapped_column(Integer, default=9)
    window_end_hour: Mapped[int] = mapped_column(Integer, default=18)
    timezone: Mapped[str] = mapped_column(String(60), default="UTC")
    weekdays_only: Mapped[bool] = mapped_column(Boolean, default=True)
    ramp_up: Mapped[bool] = mapped_column(Boolean, default=True)  # 10 emails on day one, 10 more each day
    # Follow-ups: [{"days": 3, "subject": "", "body": "..."}], each sent `days` after the previous email to
    # everyone who has not replied. An empty subject means "Re: <the first subject>", in the same thread.
    followups: Mapped[list] = mapped_column(JSONB, default=list)
    # Days before the follow-ups written in the recipient sheet: [after the first email, after the first follow-up].
    # A step of `followups` brings its own days and wins over these.
    sheet_followup_days: Mapped[list] = mapped_column(JSONB, default=lambda: [3, 4])

    next_send_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    resume: Mapped[JobResume | None] = relationship(lazy="selectin")


class Recipient(Base):
    __tablename__ = "outreach_recipients"
    __table_args__ = (
        UniqueConstraint("campaign_id", "email"),
        Index("ix_outreach_recipients_queue", "campaign_id", "status", "position"),
        Index("ix_outreach_recipients_email_sent_at", "email", "sent_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("outreach_campaigns.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(Integer, default=0)
    email: Mapped[str] = mapped_column(String(320))
    name: Mapped[str] = mapped_column(String(200), default="")
    company: Mapped[str] = mapped_column(String(200), default="")
    fields: Mapped[dict] = mapped_column(JSONB, default=dict)  # every other column of the imported sheet
    # Their own content, from the sheet or the AI. Empty means "use the campaign template".
    subject: Mapped[str] = mapped_column(String(300), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default=RecipientStatus.PENDING)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    # Set when the user chose to write to an address that was held back as recently contacted.
    allow_recent: Mapped[bool] = mapped_column(Boolean, default=False)
    retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    error: Mapped[str | None] = mapped_column(Text)
    # The mailbox the first email went from; the thread, the follow-ups and the reply checks all belong to it.
    gmail_account_id: Mapped[int | None] = mapped_column(ForeignKey("gmail_accounts.id", ondelete="SET NULL"))
    gmail_message_id: Mapped[str | None] = mapped_column(String(100))
    gmail_thread_id: Mapped[str | None] = mapped_column(String(100))
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # the first email
    auto_reply_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # only a machine answered: no follow-ups
    # Follow-up bookkeeping. last_contact_at is the latest email of any kind and drives the limits and the delays.
    last_contact_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)
    followups_sent: Mapped[int] = mapped_column(Integer, default=0)  # steps done or skipped
    # The follow-up texts of this person's own sheet row (at most two, the last one is never empty). A step
    # without a text here uses the campaign's follow-up of the same number.
    followup_bodies: Mapped[list] = mapped_column(JSONB, default=list)
    followup_errors: Mapped[int] = mapped_column(Integer, default=0)
    sent_subject: Mapped[str] = mapped_column(String(300), default="")
    rfc_id: Mapped[str] = mapped_column(String(300), default="")  # Message-ID header of the latest email
    checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # last look for a reply or bounce
    # The lead, once they answered (see LeadStage). The assistant moves the stage from what they write; once you
    # set it yourself ("you"), it is never changed for you.
    lead_stage: Mapped[str] = mapped_column(String(20), default="", index=True)
    lead_stage_by: Mapped[str] = mapped_column(String(3), default="")  # "ai" or "you"
    lead_stage_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    lead_notes: Mapped[str] = mapped_column(Text, default="")
    lead_value: Mapped[float | None] = mapped_column(Float)  # what the deal is worth, in USD
    last_reply_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # when they last wrote
    remind_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)  # when to be reminded to follow up
    reminded_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # when that reminder went out
    reply_scan_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # when the reply assistant reads this thread next
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class OutreachTemplate(Base):
    __tablename__ = "outreach_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(160), unique=True)
    subject: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class Suppression(Base):
    """Addresses that must never be written to again."""

    __tablename__ = "outreach_suppressions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    reason: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class ReplyStatus:
    NEW = "new"  # arrived, the AI has not read it yet
    DRAFTED = "drafted"  # an answer is written and waits for approval (or for its send time in auto mode)
    NEEDS_HUMAN = "needs_human"  # the assistant is not sure enough, or the person asked for something only you can decide
    CLOSED = "closed"  # asked to stop, or not interested: nothing is sent and the address is never written to again
    SENDING = "sending"  # claimed by a sender
    SENT = "sent"
    FAILED = "failed"
    ANSWERED = "answered"  # you already answered it yourself
    DISMISSED = "dismissed"  # nothing to do: old, automatic, or set aside by you
    LOGGED = "logged"  # a message of yours from the conversation, kept so later answers know what was said

    # Waiting for you or for the assistant.
    OPEN = (NEW, DRAFTED, NEEDS_HUMAN, FAILED)


class OutreachReply(Base):
    """One message of a conversation after the first reply: what they wrote, and the answer being prepared."""

    __tablename__ = "outreach_replies"
    __table_args__ = (UniqueConstraint("recipient_id", "message_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    recipient_id: Mapped[int] = mapped_column(ForeignKey("outreach_recipients.id", ondelete="CASCADE"), index=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("outreach_campaigns.id", ondelete="CASCADE"), index=True)
    direction: Mapped[str] = mapped_column(String(3), default="in")  # in: they wrote it. out: you wrote it yourself.
    message_key: Mapped[str] = mapped_column(String(400))  # the mailbox's id for the message
    thread_id: Mapped[str] = mapped_column(String(400), default="")
    rfc_id: Mapped[str] = mapped_column(String(400), default="")  # its Message-ID header
    references: Mapped[str] = mapped_column(Text, default="")
    from_email: Mapped[str] = mapped_column(String(320), default="")
    subject: Mapped[str] = mapped_column(String(500), default="")
    body: Mapped[str] = mapped_column(Text, default="")  # only what was newly written, without the quoted conversation under it
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)

    status: Mapped[str] = mapped_column(String(20), default=ReplyStatus.NEW, index=True)
    intent: Mapped[str] = mapped_column(String(30), default="")
    reason: Mapped[str] = mapped_column(Text, default="")  # why the assistant decided as it did
    confidence: Mapped[int] = mapped_column(Integer, default=0)
    draft_subject: Mapped[str] = mapped_column(String(500), default="")
    draft_body: Mapped[str] = mapped_column(Text, default="")
    auto_safe: Mapped[bool] = mapped_column(Boolean, default=False)  # may go out without approval when auto mode is on
    auto: Mapped[bool] = mapped_column(Boolean, default=False)  # it was sent without approval
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)  # tries at writing the draft
    send_attempts: Mapped[int] = mapped_column(Integer, default=0)
    retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    send_after: Mapped[datetime | None] = mapped_column(UTCDateTime)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    sent_message_key: Mapped[str] = mapped_column(String(400), default="")
    sent_rfc_id: Mapped[str] = mapped_column(String(400), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    recipient: Mapped[Recipient] = relationship(lazy="selectin")
    campaign: Mapped[Campaign] = relationship(lazy="selectin")

    @property
    def email(self) -> str:
        return self.recipient.email

    @property
    def recipient_name(self) -> str:
        return self.recipient.name

    @property
    def company(self) -> str:
        return self.recipient.company

    @property
    def campaign_name(self) -> str:
        return self.campaign.name
