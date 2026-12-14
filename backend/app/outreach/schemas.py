from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.jobs.schemas import FollowUp, ResumeOut
from app.outreach.importer import normalize_followups

Mode = Literal["template", "ai"]


class OutreachSettings(BaseModel):
    """Stored as one JSON document in app_config under 'outreach_settings'. They cover every campaign."""

    # Gmail allows 500 a day for a personal account; this stays well below it. Job applications count too.
    daily_limit: int = Field(60, ge=1)
    # Seconds between any two sends from the account, whatever campaign they belong to.
    min_gap_seconds: int = Field(20, ge=5, le=600)
    # Do not write again to an address that was sent something within this many days (0 turns it off).
    skip_recent_days: int = Field(30, ge=0, le=365)
    # A campaign pauses itself when this share of what it sent bounced (checked from 10 emails on).
    bounce_pause_percent: int = Field(8, ge=1, le=100)
    model: str = "gemini-3.5-flash"

    # What a new campaign starts with. Each campaign keeps its own copy, so changing these never touches a running one.
    default_min_delay_seconds: int = Field(45, ge=15, le=3600)
    default_max_delay_seconds: int = Field(150, ge=15, le=7200)
    default_campaign_daily_limit: int = Field(40, ge=1)
    default_window_start_hour: int = Field(0, ge=0, le=23)
    default_window_end_hour: int = Field(24, ge=1, le=24)
    default_timezone: str = "UTC"
    default_weekdays_only: bool = False
    default_ramp_up: bool = True
    # When the follow-ups written in a recipient sheet go out: days after the first email, then days after the first follow-up.
    default_first_followup_days: int = Field(3, ge=1, le=60)
    default_next_followup_days: int = Field(4, ge=1, le=60)

    # The reply assistant: reads what people answer to a campaign and writes the reply from the whole conversation.
    # off: does nothing. draft: writes a reply and waits for you to send it. auto_safe: also sends the plainly safe
    # ones by itself (interest, simple questions, a call request); prices, complaints and anything unclear still wait for you.
    reply_mode: Literal["off", "draft", "auto_safe"] = "off"
    # Facts the assistant may use that are not in your profile: when you are free, a calendar link, how you work.
    reply_instructions: str = Field("", max_length=3000)
    # Replies sent without approval, per 24 hours, and at most this many to the same person.
    reply_daily_limit: int = Field(20, ge=1, le=200)
    reply_max_auto_per_person: int = Field(2, ge=1, le=5)
    # An automatic reply waits this long after the message arrived, so it does not answer in seconds.
    reply_delay_minutes: int = Field(10, ge=0, le=1440)

    @field_validator("default_timezone")
    @classmethod
    def known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"Unknown time zone '{value}'. Use a name such as Asia/Karachi or Europe/London") from None
        return value

    @model_validator(mode="after")
    def consistent(self):
        if self.default_max_delay_seconds < self.default_min_delay_seconds:
            raise ValueError("The longest wait must not be shorter than the shortest wait")
        if self.default_window_end_hour <= self.default_window_start_hour:
            raise ValueError("The sending window must end after it starts")
        if self.default_first_followup_days + self.default_next_followup_days > 60:
            raise ValueError("The follow-ups must all be sent within 60 days of the first email")
        return self


def check_sheet_days(days: list[int]) -> list[int]:
    if len(days) != 2 or any(not 1 <= d <= 60 for d in days):
        raise ValueError("Give two delays of 1 to 60 days: after the first email, and after the first follow-up")
    if sum(days) > 60:
        raise ValueError("The follow-ups must all be sent within 60 days of the first email")
    return days


class CampaignIn(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    mode: Mode = "template"
    subject_template: str = Field("", max_length=300)
    body_template: str = Field("", max_length=20000)
    ai_brief: str = Field("", max_length=4000)
    footer: str = Field("", max_length=1000)
    append_signature: bool = True
    resume_id: int | None = None
    attach_first: bool = True
    # The Gmail the campaign sends from; None means the default account.
    gmail_account_id: int | None = None
    min_delay_seconds: int = Field(45, ge=15, le=3600)
    max_delay_seconds: int = Field(150, ge=15, le=7200)
    daily_limit: int = Field(40, ge=1)
    window_start_hour: int = Field(0, ge=0, le=23)
    window_end_hour: int = Field(24, ge=1, le=24)
    timezone: str = "UTC"
    weekdays_only: bool = False
    ramp_up: bool = True
    followups: list[FollowUp] = Field(default=[], max_length=5)
    # Days before the follow-ups written in the recipient sheet: [after the first email, after the first follow-up].
    sheet_followup_days: list[int] = [3, 4]

    _sheet_days = field_validator("sheet_followup_days")(check_sheet_days)

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"Unknown time zone '{value}'. Use a name such as Asia/Karachi or Europe/London") from None
        return value

    @model_validator(mode="after")
    def consistent(self):
        if self.max_delay_seconds < self.min_delay_seconds:
            raise ValueError("The longest wait must not be shorter than the shortest wait")
        if self.window_end_hour <= self.window_start_hour:
            raise ValueError("The sending window must end after it starts")
        if sum(f.days for f in self.followups) > 60:
            raise ValueError("The follow-ups must all be sent within 60 days of the first email")
        return self


class CampaignPatch(BaseModel):
    """Any subset of CampaignIn; the result is validated as a whole."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    mode: Mode | None = None
    subject_template: str | None = None
    body_template: str | None = None
    ai_brief: str | None = None
    footer: str | None = None
    append_signature: bool | None = None
    resume_id: int | None = None
    gmail_account_id: int | None = None
    attach_first: bool | None = None
    clear_resume: bool = False
    min_delay_seconds: int | None = None
    max_delay_seconds: int | None = None
    daily_limit: int | None = None
    window_start_hour: int | None = None
    window_end_hour: int | None = None
    timezone: str | None = None
    weekdays_only: bool | None = None
    ramp_up: bool | None = None
    followups: list[FollowUp] | None = None
    sheet_followup_days: list[int] | None = None


class CampaignBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    status: str
    pause_reason: str
    mode: str
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime


class CampaignListItem(CampaignBrief):
    counts: dict[str, int] = {}


class CampaignOut(CampaignBrief):
    subject_template: str
    body_template: str
    ai_brief: str
    footer: str
    append_signature: bool
    resume_id: int | None
    gmail_account_id: int | None = None
    attach_first: bool = True
    resume: ResumeOut | None
    min_delay_seconds: int
    max_delay_seconds: int
    daily_limit: int
    window_start_hour: int
    window_end_hour: int
    timezone: str
    weekdays_only: bool
    ramp_up: bool
    next_send_at: datetime | None
    followups: list[FollowUp] = []
    sheet_followup_days: list[int] = [3, 4]
    followups_sent: int = 0  # follow-up emails that went out
    followups_scheduled: int = 0  # people still waiting for a follow-up
    counts: dict[str, int] = {}
    sent_24h: int = 0
    # Why nothing is going out right now (outside the window, daily limit, ...), or None when it is on its way.
    waiting: str | None = None
    columns: list[str] = []


class RecipientOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    name: str
    company: str
    fields: dict
    subject: str
    body: str
    status: str
    attempts: int
    error: str | None
    sent_at: datetime | None
    last_contact_at: datetime | None
    followups_sent: int
    followup_bodies: list[str] = []
    gmail_account_id: int | None = None  # the mailbox the first email went from; follow-ups and replies use it too
    gmail_thread_id: str | None
    created_at: datetime


class RecipientPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str | None = None
    name: str | None = Field(None, max_length=200)
    company: str | None = Field(None, max_length=200)
    subject: str | None = Field(None, max_length=300)
    body: str | None = None
    fields: dict[str, str] | None = None
    # The follow-up texts of this person (at most two); an empty list goes back to the campaign's follow-ups.
    followup_bodies: list[str] | None = None

    @field_validator("followup_bodies")
    @classmethod
    def clean_followups(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else normalize_followups(value)


class ImportIn(BaseModel):
    text: str = Field(min_length=3, max_length=3_000_000)
    # Hold back addresses written to recently (see settings) instead of adding them as pending.
    skip_recent: bool = True


class RejectedRow(BaseModel):
    line: int
    value: str
    reason: str


class RemovedRecipient(BaseModel):
    campaign_id: int
    campaign: str
    email: str
    reason: str


class ValidateOut(BaseModel):
    """What checking the waiting addresses found: the ones that would bounce are removed, the rest stay in the queue."""

    checked: int
    removed: int
    unverified: int  # the domain could not be looked up now; checked again right before sending
    removed_list: list[RemovedRecipient]


class ImportOut(BaseModel):
    added: int
    updated: int = 0  # already in the campaign, not written to yet, and given the new content
    held_back: int  # added as "skipped" with the reason shown on the row
    rejected: list[RejectedRow]
    rejected_total: int
    with_own_content: int  # rows that bring their own subject and body
    with_followups: int = 0  # rows that bring their own follow-up text
    warnings: list[str] = []
    columns: list[str]


class TemplateIn(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    subject: str = Field(min_length=1, max_length=300)
    body: str = Field(min_length=1, max_length=20000)


class TemplateOut(TemplateIn):
    model_config = ConfigDict(from_attributes=True)

    id: int
    updated_at: datetime


class GenerateIn(BaseModel):
    brief: str = Field(min_length=10, max_length=4000)
    tone: str = Field("friendly and direct", max_length=100)
    language: str = Field("English", max_length=40)
    # Extra columns of the list, so the model knows which {{variables}} it may use.
    variables: list[str] = Field(default=[], max_length=30)


class GeneratedEmail(BaseModel):
    subject: str
    body: str


class Preview(BaseModel):
    recipient_id: int
    email: str
    subject: str
    body: str
    missing: list[str]
    own_content: bool
    step: int = 0  # 0 is the first email, 1 the first follow-up, ...


class SendingIn(BaseModel):
    stopped: bool


class TestSendIn(BaseModel):
    recipient_id: int | None = None


class MissingVariables(BaseModel):
    id: int
    email: str
    missing: list[str]


class Check(BaseModel):
    ready: bool
    blockers: list[str]
    warnings: list[str]
    pending: int
    with_missing: int
    missing_examples: list[MissingVariables]
    # Roughly how long the pending recipients take at the current pacing, in days.
    estimated_days: float


class SuppressionIn(BaseModel):
    emails: str = Field(min_length=3, max_length=200_000)  # any text with addresses in it
    reason: str = Field("", max_length=300)


class SuppressionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    reason: str
    created_at: datetime


class ReplyOut(BaseModel):
    """A message somebody wrote back to a campaign email, with the answer the assistant prepared."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    recipient_id: int
    campaign_id: int
    campaign_name: str
    email: str
    recipient_name: str
    company: str
    from_email: str
    subject: str
    body: str
    received_at: datetime
    status: str
    intent: str
    reason: str
    confidence: int
    draft_subject: str
    draft_body: str
    auto_safe: bool
    auto: bool
    error: str | None
    send_after: datetime | None
    sent_at: datetime | None
    created_at: datetime


class TurnOut(BaseModel):
    who: Literal["them", "you"]
    at: datetime | None
    subject: str
    text: str


class ReplyDetail(ReplyOut):
    # The conversation before this message: your first email, follow-ups and everything said since.
    history: list[TurnOut] = []


class ReplyPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    draft_subject: str | None = Field(None, max_length=500)
    draft_body: str | None = Field(None, max_length=5000)


class ReplySummary(BaseModel):
    waiting: int  # needs a decision or a click from you
    drafted: int
    needs_human: int
    failed: int
    sent_24h: int


# --- leads -------------------------------------------------------------------------

LeadStageName = Literal["new", "interested", "meeting", "proposal", "won", "lost"]


class LeadOut(BaseModel):
    """Someone who answered a campaign, and where the conversation stands."""

    id: int  # the recipient's id
    campaign_id: int
    campaign_name: str
    email: str
    name: str
    company: str
    stage: str
    stage_by: str
    stage_at: datetime | None
    notes: str
    value: float | None
    last_reply_at: datetime | None
    remind_at: datetime | None
    reminder_due: bool
    gmail_thread_id: str | None
    # Their latest message, what the assistant read in it, and whether an answer is waiting for you.
    last_message: str = ""
    last_intent: str = ""
    open_replies: int = 0


class LeadMessage(BaseModel):
    direction: str  # in: they wrote it. out: you did.
    from_email: str
    subject: str
    body: str
    at: datetime
    reply_id: int | None = None
    status: str = ""


class LeadDetail(LeadOut):
    first_subject: str
    first_sent_at: datetime | None
    messages: list[LeadMessage]


class LeadPatch(BaseModel):
    stage: LeadStageName | None = None
    notes: str | None = Field(None, max_length=10000)
    value: float | None = Field(None, ge=0, le=100_000_000)
    remind_at: datetime | None = None


class LeadSummary(BaseModel):
    counts: dict[str, int]
    active: int
    due: int  # reminders that are due now
    pipeline_value: float  # what the open leads are worth
    won_value: float
