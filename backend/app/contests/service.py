"""Contests: read the open ones from Freelancer and prepare the work for one.

Nothing here enters a contest. Freelancer documents no API for that and its terms forbid automating the website,
so the entry is always submitted by hand.
"""

import json
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contests.models import Contest, ContestStatus
from app.contests.schemas import ContestSettings
from app.models import ProfileItem, utcnow
from app.services import store
from app.services.llm import DATA_GUARD, LLMError, clean_proposal, profile_block
from app.services.pipeline import Services

logger = logging.getLogger("easybid")

SETTINGS_KEY = "contest_settings"
STATE_KEY = "contest_state"
PAGE = 50
MAX_PAGES = 6
MAX_ALERTS = 5
MAX_SVG = 60_000

AI_FORBIDDEN = re.compile(
    r"\bno[\s-]+(?:gen(?:erative)?[\s-]*)?a\.?i\b(?![\s-]*files?\b)"
    r"|\bwithout (?:using |any )?(?:gen(?:erative)?[\s-]*)?ai\b"
    r"|\b(?:do not|don'?t|never) use (?:any )?(?:gen(?:erative)?[\s-]*)?ai\b"
    r"|\bai[\s-]*(?:generated|made|created)?[\s\w]{0,30}?(?:not (?:be )?(?:accepted|allowed|permitted)|will be (?:rejected|disqualified|reported|eliminated))",
    re.I,
)


def normalize(raw: dict) -> dict:
    """Map a Freelancer contest payload onto Contest columns."""
    currency = raw.get("currency") or {}
    jobs = raw.get("jobs") or []
    prize = float(raw.get("prize") or 0)

    def when(key: str) -> datetime | None:
        return datetime.fromtimestamp(raw[key], timezone.utc) if raw.get(key) else None

    title = (raw.get("title") or "")[:500]
    description = raw.get("description") or ""
    seo = raw.get("seo_url") or ""
    return {
        "id": raw["id"],
        "title": title,
        "description": description,
        "url": f"https://www.freelancer.com/{seo.lstrip('/')}" if seo else "",
        "type": (raw.get("type") or "")[:30],
        "currency": currency.get("code") or "USD",
        "prize": prize,
        "prize_usd": round(prize * (currency.get("exchange_rate") or 1.0), 2),
        "skills": [j["name"] for j in jobs],
        "skill_ids": [j["id"] for j in jobs],
        "categories": sorted({(j.get("category") or {}).get("name", "") for j in jobs} - {""}),
        "upgrades": sorted(k for k, v in (raw.get("upgrades") or {}).items() if v is True),
        "entry_count": raw.get("entry_count") or 0,
        "ai_forbidden": bool(AI_FORBIDDEN.search(f"{title}\n{description}")),
        "posted_at": when("time_posted"),
        "ends_at": when("time_ended"),
    }


async def settings(session: AsyncSession) -> ContestSettings:
    return ContestSettings(**await store.get_config(session, SETTINGS_KEY))


# --- fetching ---------------------------------------------------------------------


async def refresh(sv: Services, now: datetime | None = None) -> tuple[int, int]:
    """Read the open contests and store them. Returns (read, new). Raises FreelancerError."""
    now = now or utcnow()
    found: dict[int, dict] = {}
    for page in range(MAX_PAGES):
        batch = await sv.freelancer.active_contests(limit=PAGE, offset=page * PAGE)
        for raw in batch:
            found[raw["id"]] = raw
        if len(batch) < PAGE:
            break

    async with sv.sessions() as session:
        s = await settings(session)
        first_time = not (await store.get_config(session, STATE_KEY)).get("last_fetched_at")
        existing = {c.id: c for c in await session.scalars(select(Contest).where(Contest.id.in_(found)))}
        fresh: list[Contest] = []
        for contest_id, raw in found.items():
            values = normalize(raw)
            row = existing.get(contest_id)
            if row is None:
                row = Contest(**values)
                session.add(row)
                fresh.append(row)
            else:
                for key, value in values.items():
                    setattr(row, key, value)
        await store.set_config(session, STATE_KEY, {"last_fetched_at": now.isoformat(), "last_error": ""})
        if fresh:
            store.log_event(session, "contests_found", f"{len(fresh)} new contest(s)")
        await session.commit()

    # The first read finds everything that is already open; that is not news.
    if s.alerts and not first_time:
        worth = sorted(
            (c for c in fresh if c.prize_usd >= s.alert_min_prize_usd and (c.type == "guaranteed" or not s.alert_guaranteed_only)),
            key=lambda c: c.prize_usd,
            reverse=True,
        )
        for contest in worth[:MAX_ALERTS]:
            note = " (no AI allowed)" if contest.ai_forbidden else ""
            await sv.notifier.send(f"New contest: {contest.title}\n{contest.prize:g} {contest.currency}{note}\n{contest.url}")
    return len(found), len(fresh)


async def tick(sv: Services, now: datetime | None = None) -> bool:
    """Fetch and prepare a bounded number of contest drafts when their settings allow it."""
    now = now or utcnow()
    async with sv.sessions() as session:
        s = await settings(session)
        state = await store.get_config(session, STATE_KEY)
    fetched = False
    if s.auto_fetch:
        last = state.get("tried_at") or state.get("last_fetched_at")
        due = not last or now - datetime.fromisoformat(last) >= timedelta(minutes=s.interval_minutes)
        if due:
            try:
                await refresh(sv, now)
                fetched = True
            except Exception as e:
                # Remember the try, so a broken token or an outage is not hammered every minute.
                async with sv.sessions() as session:
                    state = await store.get_config(session, STATE_KEY)
                    await store.set_config(session, STATE_KEY, {**state, "tried_at": now.isoformat(), "last_error": str(e)[:300]})
                    await session.commit()
                raise
    if s.auto_draft:
        await draft_automatically(sv, s, now)
    return fetched


async def draft_automatically(sv: Services, s: ContestSettings, now: datetime) -> bool:
    """Prepare at most one eligible contest per scheduler tick, within a UTC daily cap.

    Failed attempts are recorded for the day so a broken model cannot hammer the same contest every minute.
    """
    day = now.date().isoformat()
    async with sv.sessions() as session:
        state = await store.get_config(session, STATE_KEY)
        attempts = state.get("auto_draft_attempts", 0) if state.get("auto_draft_day") == day else 0
        tried = state.get("auto_draft_tried", []) if state.get("auto_draft_day") == day else []
        if attempts >= s.auto_drafts_per_day:
            return False
        query = select(Contest).where(
            Contest.status == ContestStatus.NEW,
            or_(Contest.ends_at.is_(None), Contest.ends_at > now),
            Contest.prize_usd >= s.auto_draft_min_prize_usd,
        )
        if s.auto_draft_guaranteed_only:
            query = query.where(Contest.type == "guaranteed")
        if tried:
            query = query.where(Contest.id.not_in(tried))
        contest = await session.scalar(query.order_by(Contest.prize_usd.desc(), Contest.posted_at.desc().nulls_last()).limit(1))
        if contest is None:
            return False
        contest_id, title = contest.id, contest.title

    error = ""
    try:
        await write_draft(sv, contest_id)
    except Exception as e:
        error = str(e)[:300]
        logger.warning("Could not automatically prepare contest %s: %s", contest_id, error)

    async with sv.sessions() as session:
        state = await store.get_config(session, STATE_KEY)
        if state.get("auto_draft_day") != day:
            state.update(auto_draft_day=day, auto_draft_attempts=0, auto_draft_tried=[])
        state["auto_draft_attempts"] = state.get("auto_draft_attempts", 0) + 1
        state["auto_draft_tried"] = [*state.get("auto_draft_tried", []), contest_id]
        await store.set_config(session, STATE_KEY, state)
        if error:
            store.log_event(session, "contest_auto_draft_failed", f"Automatic draft failed for '{title}': {error}", "warning")
        await session.commit()
    return not error


# --- preparing the work -----------------------------------------------------------

SCHEMA = {
    "type": "object",
    "properties": {
        "deliverable": {"type": "string", "enum": ["text", "vector", "plan"]},
        "summary": {"type": "string", "description": "What the client wants, in two or three sentences."},
        "requirements": {"type": "array", "items": {"type": "string"}, "description": "Every requirement of the brief, one each."},
        "steps": {"type": "array", "items": {"type": "string"}, "description": "How to finish and submit a winning entry."},
        "warnings": {"type": "array", "items": {"type": "string"}, "description": "Anything that could get the entry rejected."},
        "entry_title": {"type": "string"},
        "entry_description": {"type": "string", "description": "The note to the client that goes with the entry."},
        "options": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "idea": {"type": "string", "description": "Why this option fits the brief."},
                    "text": {"type": "string", "description": "The finished text, or an empty string."},
                    "svg": {"type": "string", "description": "A complete SVG document, or an empty string."},
                },
                "required": ["name", "idea", "text", "svg"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["deliverable", "summary", "requirements", "steps", "warnings", "entry_title", "entry_description", "options"],
    "additionalProperties": False,
}

SYSTEM = (
    "You help a freelancer prepare an entry for a contest on Freelancer.com. Read the whole brief and prepare the work "
    "the client asked for.\n\n"
    "Choose deliverable:\n"
    "- text: the client wants words (a name, slogan, article, post, copy). Put finished work in options[].text.\n"
    "- vector: the client wants a flat graphic that can be drawn well as SVG (logo, banner, social card, simple "
    "t-shirt or flyer layout). Put each design in options[].svg.\n"
    "- plan: anything else (video, photo editing or retouching, 3D, CAD, code, work that needs the client's files). "
    "Leave options empty and make steps detailed enough to do the work.\n\n"
    "When the brief asks for several things and a logo or another flat graphic is among them, choose vector, design the "
    "main one and list the rest in steps.\n\n"
    "Rules:\n"
    "- You have no internet access and have checked nothing. Never write that a name, domain, handle or trademark is "
    "available, free or taken, or that you searched for anything.\n"
    "- Give 3 options for text and 2 clearly different designs for vector.\n"
    "- Each SVG is one self-contained document with xmlns and a viewBox, at the size the brief asks for when it gives "
    "one. Use only shapes, paths, gradients and text with common fonts. No scripts, no images, no external links, no "
    "foreignObject. Keep every element inside the viewBox, make sure text does not overlap, and keep it under 12000 "
    "characters.\n"
    "- Spell every name and every line of copy exactly as the brief writes it.\n"
    "- Never invent facts about the client, and never claim experience that is not in <freelancer_profile>.\n"
    "- Say in warnings when the brief needs attached files you cannot see, asks for source formats an SVG does not "
    "cover, or asks for something that has to be checked by hand, such as whether a name or domain is already taken.\n"
    "- entry_description is short, specific to this brief, plain text, with no contact details and no placeholders."
)

NO_AI = (
    "\n\nThis client does not allow AI-made work. Do not write or design anything for the entry: set deliverable to plan, "
    "leave options, entry_title and entry_description empty, and give requirements, steps and warnings so the freelancer "
    "can make the work by hand."
)


# The AI cannot look anything up, so a statement like these in its work is made up.
UNCHECKED = re.compile(r"\b(?:available|unavailable|taken|unregistered|no (?:matching|existing|conflicting)\b)", re.I)


# "(Available)" or ".com: taken": a verdict on a lookup that never happened. Ordinary copy ("help available 24/7") is left alone.
VERDICT = re.compile(r"(\(\s*|[:=–—]\s*)(?:all\s+)?(?:un)?(?:available|taken|unregistered)\b", re.I)


def unclaim(text: str) -> str:
    return VERDICT.sub(r"\1not checked", text)


def safe_svg(svg: str) -> str:
    """The SVG when it is well formed and only draws, otherwise an empty string."""
    svg = re.sub(r"^```(?:svg|xml)?\s*|\s*```$", "", (svg or "").strip())
    svg = re.sub(r"^<\?xml[^>]*\?>\s*", "", svg)
    if not svg.startswith("<svg") or len(svg) > MAX_SVG or "<!" in svg.replace("<!--", ""):
        return ""
    try:
        root = ET.fromstring(svg)
    except ET.ParseError:
        return ""
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1].lower() in ("script", "foreignobject", "iframe", "image"):
            return ""
        for name, value in element.attrib.items():
            name = name.rsplit("}", 1)[-1].lower()
            if name.startswith("on") or (name == "href" and not value.startswith("#")):
                return ""
    if root.tag != "{http://www.w3.org/2000/svg}svg":
        return ""
    return svg


def parse_draft(raw: str, ai_forbidden: bool) -> dict:
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise TypeError("not an object")
    except (ValueError, TypeError) as e:
        raise LLMError(f"The AI's answer was not valid JSON: {raw[:200]}") from e

    def lines(key: str) -> list[str]:
        value = data.get(key)
        return [str(x).strip() for x in value if str(x).strip()][:30] if isinstance(value, list) else []

    deliverable = data.get("deliverable") if data.get("deliverable") in ("text", "vector", "plan") else "plan"
    draft = {
        "deliverable": deliverable,
        "summary": str(data.get("summary") or "").strip(),
        "requirements": lines("requirements"),
        "steps": lines("steps"),
        "warnings": lines("warnings"),
        "entry_title": " ".join(str(data.get("entry_title") or "").split())[:200],
        "entry_description": clean_proposal(str(data.get("entry_description") or "")),
        "options": [],
    }
    if ai_forbidden:
        draft.update(deliverable="plan", entry_title="", entry_description="")
        draft["warnings"].insert(0, "The client does not allow AI-made work, so nothing was written or designed. Make it yourself.")
        return draft
    broken = 0
    for option in (data.get("options") or [])[:4]:
        if not isinstance(option, dict):
            continue
        svg = safe_svg(str(option.get("svg") or ""))
        text = str(option.get("text") or "").strip()
        broken += bool(option.get("svg")) and not svg
        if svg or text:
            draft["options"].append(
                {"name": str(option.get("name") or "Option")[:120], "idea": str(option.get("idea") or "").strip(), "text": text, "svg": svg}
            )
    if any(UNCHECKED.search(f"{o['text']} {o['idea']}") for o in draft["options"]):
        draft["warnings"].insert(0, "The text speaks about availability. Nothing was looked up: check domains, handles, apps and trademarks yourself.")
    for option in draft["options"]:
        option["text"], option["idea"] = unclaim(option["text"]), unclaim(option["idea"])
    draft["entry_description"] = unclaim(draft["entry_description"])
    if broken:
        draft["warnings"].append(f"{broken} design(s) came out broken and were left out. Press New draft to try again.")
    if deliverable != "plan" and not draft["options"]:
        raise LLMError("The AI returned no usable work")
    return draft


def contest_block(contest: Contest) -> str:
    return (
        f"<contest>\nTitle: {contest.title}\nPrize: {contest.prize:g} {contest.currency}\n"
        f"Skills: {', '.join(contest.skills) or '(none)'}\nEntries so far: {contest.entry_count}\n\n"
        f"{contest.description[:12000]}\n</contest>"
    )


async def write_draft(sv: Services, contest_id: int, instructions: str = "") -> Contest | None:
    """Prepare the work for one contest. Raises LLMError."""
    async with sv.sessions() as session:
        contest = await session.get(Contest, contest_id)
        if contest is None:
            return None
        s = await store.get_settings(session)
        profile = list(await session.scalars(select(ProfileItem).where(ProfileItem.is_active).order_by(ProfileItem.id)))
        system = f"{SYSTEM}{NO_AI if contest.ai_forbidden else ''}\n\n{DATA_GUARD}"
        parts = [profile_block(profile), contest_block(contest)]
        if instructions.strip():
            parts.append(f"<freelancer_instructions>\n{instructions.strip()}\n</freelancer_instructions>")
        forbidden = contest.ai_forbidden

    user = "\n\n".join(p for p in parts if p)
    draft = None
    for attempt in range(2):
        raw = await sv.llm.complete(model=s.proposal_model, fallbacks=s.proposal_fallback_models, system=system, user=user, schema=SCHEMA)
        try:
            draft = parse_draft(raw, forbidden)
            break
        except LLMError:
            if attempt:
                raise

    async with sv.sessions() as session:
        contest = await session.get(Contest, contest_id)
        contest.draft, contest.drafted_at = draft, utcnow()
        if contest.status == ContestStatus.NEW:
            contest.status = ContestStatus.DRAFTED
        store.log_event(session, "contest_drafted", f"Prepared work for contest '{contest.title}'")
        await session.commit()
        return contest
