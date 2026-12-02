import json

import httpx
import pytest_asyncio

from app.contests import service
from app.models import utcnow
from app.services.freelancer import FreelancerClient
from app.services.llm import LLMError
from tests.test_api import client, login  # noqa: F401  (fixture)

SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><circle cx="50" cy="50" r="40"/></svg>'


def contest(contest_id=1, **overrides) -> dict:
    now = int(utcnow().timestamp())
    raw = {
        "id": contest_id,
        "title": "Logo for a coffee shop",
        "description": "We need a flat logo for Bean There.",
        "seo_url": f"contest/Logo-{contest_id}.html",
        "type": "guaranteed",
        "currency": {"code": "CAD", "exchange_rate": 0.7},
        "prize": 100,
        "jobs": [{"id": 20, "name": "Graphic Design", "category": {"name": "Design, Media & Architecture"}}],
        "upgrades": {"urgent": True, "sealed": False},
        "entry_count": 12,
        "time_posted": now - 60,
        "time_ended": now + 86400,
    }
    raw.update(overrides)
    return raw


class FakeContestLLM:
    def __init__(self):
        self.calls: list[dict] = []
        self.answer = {
            "deliverable": "vector",
            "summary": "A logo.",
            "requirements": ["flat"],
            "steps": ["export"],
            "warnings": [],
            "entry_title": "Bean There",
            "entry_description": "A flat mark built around a single bean.",
            "options": [{"name": "Bean", "idea": "simple", "text": "", "svg": SVG}],
        }

    async def complete(self, **kwargs):
        self.calls.append(kwargs)
        return json.dumps(self.answer)


@pytest_asyncio.fixture
async def contests(client, sv):  # noqa: F811
    listing: list[dict] = [contest()]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path.endswith("/contests/0.1/contests/active/")
        offset = int(request.url.params.get("offset", 0))
        limit = int(request.url.params["limit"])
        return httpx.Response(200, json={"status": "success", "result": {"contests": listing[offset : offset + limit]}})

    sv.freelancer = FreelancerClient("t", "https://fl.test/api", transport=httpx.MockTransport(handler))
    sv.llm = FakeContestLLM()
    sent: list[str] = []

    async def send(text):
        sent.append(text)

    sv.notifier.send = send
    client.headers.update(await login(client))
    yield client, sv, listing, sent
    await sv.freelancer.close()


async def test_refresh_stores_contests_once_and_lists_them(contests):
    client, _, listing, sent = contests
    listing.extend(contest(i) for i in range(2, 60))
    assert (await client.post("/api/contests/refresh")).json() == {"fetched": 59, "new": 59}
    assert (await client.post("/api/contests/refresh")).json() == {"fetched": 59, "new": 0}
    assert not sent  # what was already open on the first read is not news
    page = (await client.get("/api/contests?min_prize=60&guaranteed=true&category=Design, Media %26 Architecture")).json()
    assert page["total"] == 59
    first = page["items"][0]
    assert first["prize_usd"] == 70 and first["url"].startswith("https://www.freelancer.com/contest/") and first["upgrades"] == ["urgent"]
    assert (await client.get("/api/contests?min_prize=80")).json()["total"] == 0
    assert (await client.get("/api/contests?mine=true")).json()["total"] == 0


async def test_new_contests_are_announced_and_ended_ones_leave_the_open_list(contests):
    client, _, listing, sent = contests
    await client.post("/api/contests/refresh")
    listing.append(contest(2, title="Big prize", prize=900))
    listing.append(contest(3, prize=5))
    listing.append(contest(4, time_ended=int(utcnow().timestamp()) - 5))
    await client.post("/api/contests/refresh")
    assert len(sent) == 2 and "Big prize" in sent[0]
    assert {c["id"] for c in (await client.get("/api/contests")).json()["items"]} == {1, 2, 3}


async def test_drafting_keeps_only_safe_work_and_tracks_the_entry(contests):
    client, sv, _, _ = contests
    await client.post("/api/contests/refresh")
    sv.llm.answer["options"].append({"name": "Bad", "idea": "", "text": "", "svg": SVG.replace("<circle", "<script/><circle")})
    res = await client.post("/api/contests/1/draft", json={"instructions": "use green"})
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "drafted" and [o["name"] for o in data["draft"]["options"]] == ["Bean"]
    assert "left out" in data["draft"]["warnings"][-1] and "use green" in sv.llm.calls[0]["user"]

    await client.patch("/api/contests/1", json={"status": "won"})
    totals = (await client.get("/api/contests/summary")).json()
    assert totals["won"] == 1 and totals["won_usd"] == 70
    # Reading the list again does not undo what you marked.
    await client.post("/api/contests/refresh")
    assert (await client.get("/api/contests/1")).json()["status"] == "won"


async def test_availability_claims_in_the_work_are_flagged_as_unchecked(contests):
    client, sv, _, _ = contests
    await client.post("/api/contests/refresh")
    sv.llm.answer.update(deliverable="text", options=[{"name": "A", "idea": "", "text": "Nesto - nesto.com (available)", "svg": ""}])
    data = (await client.post("/api/contests/1/draft", json={})).json()
    assert "Nothing was looked up" in data["draft"]["warnings"][0]
    assert data["draft"]["options"][0]["text"] == "Nesto - nesto.com (not checked)"
    assert service.unclaim("Instagram: Taken. Help available 24/7") == "Instagram: not checked. Help available 24/7"


async def test_no_work_is_made_for_a_client_who_forbids_ai(contests):
    client, sv, listing, _ = contests
    listing[0]["description"] = "**NO GEN AI** I need a banner ad."
    await client.post("/api/contests/refresh")
    data = (await client.post("/api/contests/1/draft", json={})).json()
    assert data["ai_forbidden"] and data["draft"]["options"] == [] and data["draft"]["entry_description"] == ""
    assert "does not allow AI" in sv.llm.calls[0]["system"]


async def test_automatic_fetching_is_off_until_turned_on_and_keeps_its_interval(contests):
    client, sv, _, _ = contests
    assert not await service.tick(sv)
    await client.put("/api/contests/settings", json={"auto_fetch": True, "interval_minutes": 30})
    now = utcnow()
    assert await service.tick(sv, now)
    assert not await service.tick(sv, now)


async def test_a_failing_model_is_reported(contests):
    client, sv, _, _ = contests
    await client.post("/api/contests/refresh")

    async def fail(**kwargs):
        raise LLMError("quota")

    sv.llm.complete = fail
    assert (await client.post("/api/contests/1/draft", json={})).status_code == 502


def test_which_briefs_forbid_ai():
    for text in ("NO AI please", "**NO GEN AI**", "AI generated designs will be rejected", "Do not use AI"):
        assert service.AI_FORBIDDEN.search(text), text
    for text in ("An AI trip planner needs a logo", "Send no AI files, only PDF", "We love AI generated art"):
        assert not service.AI_FORBIDDEN.search(text), text


def test_svg_that_could_do_more_than_draw_is_refused():
    assert service.safe_svg(f"```svg\n{SVG}\n```") == SVG
    for bad in (
        SVG.replace("<circle", '<circle onload="x()"'),
        SVG.replace("<circle", '<image href="https://x.test/a.png"/><circle'),
        '<!DOCTYPE svg [<!ENTITY a "b">]>' + SVG,
        "<svg><not closed>",
    ):
        assert service.safe_svg(bad) == ""
