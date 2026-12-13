"""Address checks for campaigns: before a person joins a list, and again right before the first email goes to them.

An address that cannot receive mail (bad format, a domain without a mail server or with a "null MX", a throwaway inbox,
a misspelt provider such as gmial.com) is never written to: a bounce costs sending reputation.

These checks cannot tell whether one mailbox at a working domain exists (ann@acme.com when only bob@acme.com does).
The bounce watch in the engine covers that: a bounce suppresses the address and too many pause the campaign.
"""

import asyncio
import time
from collections.abc import Iterable

from app.jobs import extract as extraction
from app.jobs.schemas import EmailCheck

# A domain's answer is reused this long, so a campaign does not look up the same company for every person.
CACHE_SECONDS = 6 * 3600
LOOKUPS_AT_ONCE = 20
UNVERIFIED = "Could not verify the domain right now"

# (lookup, domain) -> (when, can receive mail)
_cache: dict[tuple[object, str], tuple[float, bool]] = {}


def _cached(lookup: extraction.MailServerLookup) -> extraction.MailServerLookup:
    async def look(domain: str) -> bool:
        key = (lookup, domain)
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
            return hit[1]
        ok = await lookup(domain)  # an error is not cached: it is tried again next time
        _cache[key] = (time.monotonic(), ok)
        return ok

    return look


def verified(check: EmailCheck) -> bool:
    """Valid and actually confirmed; a DNS failure returns valid with a reason, which is not good enough to send."""
    return check.valid and not check.reason


def problem(check: EmailCheck) -> str:
    """Why this address is not safe to write to, or "" when it is."""
    if verified(check):
        return ""
    return check.reason if not check.valid else UNVERIFIED


async def check(email: str, lookup: extraction.MailServerLookup) -> EmailCheck:
    return await extraction.check_email(email, _cached(lookup))


async def check_many(emails: Iterable[str], lookup: extraction.MailServerLookup) -> dict[str, EmailCheck]:
    """Every address checked once, a few lookups at a time. Keyed by the address as given."""
    gate = asyncio.Semaphore(LOOKUPS_AT_ONCE)
    look = _cached(lookup)
    unique = list(dict.fromkeys(emails))

    async def one(email: str) -> EmailCheck:
        async with gate:
            return await extraction.check_email(email, look)

    return dict(zip(unique, await asyncio.gather(*(one(e) for e in unique))))
