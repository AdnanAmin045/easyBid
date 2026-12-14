"""One switch stops every email from going out, without touching any campaign; reply checks carry on."""

from app.outreach import engine
from tests.test_outreach import at, google, llm, outreach, recipients, running_with  # noqa: F401  (fixtures)


async def test_stop_all_sending_holds_every_send_and_resume_carries_on(outreach, google):
    client, js = outreach
    campaign = await running_with(client, text="a@acmelabs.io")
    assert (await client.put("/api/outreach/sending", json={"stopped": True})).json() == {"stopped": True}

    assert await engine.tick(js, now=at(0)) == 0 and google.sent == []
    state = (await client.get(f"/api/outreach/campaigns/{campaign['id']}")).json()
    assert state["status"] == "running"  # the campaign itself is left as it was
    assert (await recipients(client, campaign["id"]))[0]["status"] == "pending"
    res = await client.post(f"/api/outreach/campaigns/{campaign['id']}/test-send", json={})
    assert res.status_code == 409 and "stopped" in res.json()["detail"]

    assert (await client.put("/api/outreach/sending", json={"stopped": False})).json() == {"stopped": False}
    assert (await client.get("/api/outreach/sending")).json() == {"stopped": False}
    assert await engine.tick(js, now=at(61)) == 1 and len(google.sent) == 1
