from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

PromptKind = Literal["selection", "proposal"]
Mode = Literal["manual", "semi", "auto"]


class AppSettings(BaseModel):
    """Everything the dashboard can change at runtime. Stored as one JSON document."""

    # Control
    paused: bool = True  # kill switch: nothing is fetched or sent while true
    mode: Mode = "manual"
    poll_interval_seconds: int = Field(300, ge=30, le=3600)
    max_projects_per_cycle: int = Field(15, ge=1, le=50)
    daily_bid_cap: int = Field(10, ge=0, le=500)
    semi_auto_min_score: int = Field(75, ge=0, le=100)

    # Skills: projects tagged with any of `skill_ids` are fetched
    skill_ids: list[int] = []
    skill_names: list[str] = []
    # How many of a project's skill tags must be mine, so one loose tag is not enough
    min_skill_matches: int = Field(2, ge=0, le=20)
    # Share of a project's skill tags that must be mine, so a few matches among many foreign tags are not enough
    min_skill_match_percent: int = Field(40, ge=0, le=100)
    # A project tagged with any of these is dropped
    blocked_skill_ids: list[int] = []
    blocked_skill_names: list[str] = []

    # Hard rules
    project_types: list[Literal["fixed", "hourly"]] = ["fixed", "hourly"]
    currencies: list[str] = []  # empty = any
    languages: list[str] = ["en"]  # empty = any
    exclude_countries: list[str] = []  # empty = any
    min_fixed_budget: float = Field(50, ge=0)
    min_hourly_rate: float = Field(10, ge=0)
    max_bid_count: int = Field(40, ge=0)
    max_age_minutes: int = Field(60, ge=1)
    min_score: int = Field(0, ge=0, le=100)
    exclude_keywords: list[str] = []
    skip_upgrades: list[str] = ["NDA"]

    @model_validator(mode="before")
    @classmethod
    def handle_country_alias(cls, values):
        if isinstance(values, dict):
            if "excluded_countries" in values and "exclude_countries" not in values:
                values["exclude_countries"] = values["excluded_countries"]
        return values

    # Client qualifications (Freelancer.com employer verification & track record)
    client_payment_verified: bool = False
    client_min_hires: int = Field(0, ge=0)
    client_min_rating: float = Field(0.0, ge=0.0, le=5.0)
    client_identity_verified: bool = False
    client_email_verified: bool = False
    client_deposit_made: bool = False

    # Pricing
    fixed_budget_position: float = Field(0.6, ge=0, le=1)  # 0 = budget minimum, 1 = maximum
    hourly_rate: float = Field(25, ge=1)
    default_period_days: int = Field(7, ge=1, le=365)
    hourly_weekly_hours: int = Field(40, ge=1, le=168)
    milestone_percentage: int = Field(100, ge=1, le=100)

    # Proposal writing
    selection_model: str = "claude-opus-5-5"
    proposal_model: str = "claude-opus-5-5"
    # Tried in order when the model above is out of quota or busy. Models without an API key are skipped.
    # Groq comes first so that Gemini's free quota stays free for the LinkedIn posts.
    selection_fallback_models: list[str] = ["groq/openai/gpt-oss-120b", "gemini-flash-lite-latest"]
    proposal_fallback_models: list[str] = ["groq/openai/gpt-oss-120b", "gemini-flash-lite-latest"]
    proposal_min_chars: int = Field(100, ge=1)
    proposal_max_chars: int = Field(1500, ge=100)

    # AI calls a day for everything other than bidding, so the free AI quota stays for bids. Bidding has no limit.
    ai_limit_outreach: int = Field(60, ge=0, le=1000)
    ai_limit_replies: int = Field(30, ge=0, le=1000)
    ai_limit_jobs: int = Field(20, ge=0, le=1000)
    ai_limit_linkedin: int = Field(6, ge=0, le=1000)

    def ai_limits(self) -> dict[str, int]:
        return {
            "outreach": self.ai_limit_outreach,
            "replies": self.ai_limit_replies,
            "jobs": self.ai_limit_jobs,
            "linkedin": self.ai_limit_linkedin,
        }


class LoginIn(BaseModel):
    email: str
    password: str


class TokenOut(BaseModel):
    token: str


class ProposalOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    project_id: int
    prompt_id: int | None
    text: str
    amount: float
    period: int
    model: str
    status: str
    auto: bool
    error: str | None
    freelancer_bid_id: int | None
    bid_status: str | None
    created_at: datetime
    sent_at: datetime | None


class ProjectBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    description: str
    url: str
    type: str
    currency: str
    budget_min: float | None
    budget_max: float | None
    weekly_hours: int | None
    bid_count: int
    bid_avg: float | None
    skills: list[str]
    skill_ids: list[int]
    language: str | None
    upgrades: list[str]
    client_info: dict = Field(default_factory=dict)
    submitted_at: datetime | None
    status: str
    score: int | None
    reason: str | None
    created_at: datetime


class ProjectOut(ProjectBrief):
    proposal: ProposalOut | None = None


class ProposalWithProject(ProposalOut):
    project: ProjectBrief


class ProposalUpdate(BaseModel):
    text: str | None = Field(None, min_length=1)
    amount: float | None = Field(None, gt=0)
    period: int | None = Field(None, ge=1)


class PromptIn(BaseModel):
    kind: PromptKind
    content: str = Field(min_length=1)
    note: str = Field("", max_length=300)
    activate: bool = True


class PromptOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    kind: str
    version: int
    content: str
    note: str
    is_active: bool
    created_at: datetime


class PromptTestIn(BaseModel):
    kind: PromptKind
    content: str = Field(min_length=1)
    project_id: int


class PromptTestOut(BaseModel):
    apply: bool | None = None
    reason: str | None = None
    text: str | None = None
    chars: int | None = None
    amount: float | None = None
    period: int | None = None


class ProfileItemIn(BaseModel):
    kind: Literal["bio", "skill", "project", "link"]
    title: str = Field(min_length=1, max_length=300)
    content: str = ""
    is_active: bool = True


class ProfileItemOut(ProfileItemIn):
    model_config = ConfigDict(from_attributes=True)

    id: int
    kind: str


class SkillOut(BaseModel):
    id: int
    name: str


class LogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    level: str
    event: str
    message: str
    project_id: int | None
    created_at: datetime
