"""Leads: everyone who answered a campaign, the stage the assistant and you give them, notes, value and reminders.
Also the ready-made Excel sheet of the import form."""

from datetime import timedelta

from app.models import utcnow
from app.outreach import importer, leads, replies, sample
from app.outreach.models import LeadStage, Recipient
from tests.test_outreach import at, google, outreach  # noqa: F401  (fixtures)
from tests.test_replies import ANN, conversation, llm, message, replies_api  # noqa: F401  (fixtures)


def lead(stage: str = "", by: str = "") -> Recipient:
    return Recipient(email="ann@acmelabs.io", lead_stage=stage, lead_stage_by=by)


def test_the_stage_follows_what_they_write_only_forward_and_never_over_your_choice():
    now = utcnow()
    r = lead()
    leads.on_reply(r, now)
    assert r.lead_stage == LeadStage.NEW and r.last_reply_at == now
    leads.on_intent(r, "meeting_request", now)
    assert r.lead_stage == LeadStage.MEETING
    leads.on_intent(r, "question", now)  # a question after asking for a call does not move it back
    assert r.lead_stage == LeadStage.MEETING
    leads.on_intent(r, "not_interested", now)
    assert r.lead_stage == LeadStage.LOST
    leads.on_intent(r, "interested", now)  # lost stays lost unless you change it
    assert r.lead_stage == LeadStage.LOST

    mine = lead(LeadStage.PROPOSAL, "you")
    leads.on_intent(mine, "not_interested", now)
    assert mine.lead_stage == LeadStage.PROPOSAL
    won = lead(LeadStage.WON, "ai")
    leads.on_intent(won, "not_interested", now)
    assert won.lead_stage == LeadStage.WON


async def test_someone_who_answers_becomes_a_lead_with_the_stage_the_assistant_read(outreach, google, llm):
    client, js = outreach
    llm.decision = {**llm.decision, "intent": "meeting_request"}
    campaign = await conversation(client, js, google, message("r1", ANN, "Sounds good, can we talk on Thursday?", 300))
    listed = (await client.get("/api/outreach/leads")).json()
    assert listed["total"] == 1 and listed["items"][0]["stage"] == "new"  # noticed before the assistant read it

    await replies.tick(js, at(500))
    [item] = (await client.get("/api/outreach/leads")).json()["items"]
    assert item["stage"] == "meeting" and item["stage_by"] == "ai" and item["campaign_name"] == campaign["name"]
    assert item["last_message"] == "Sounds good, can we talk on Thursday?" and item["last_intent"] == "meeting_request"
    assert item["open_replies"] == 1  # the drafted answer waits for you

    detail = (await client.get(f"/api/outreach/leads/{item['id']}")).json()
    assert detail["first_subject"] == "Quick question, Ann" and [m["direction"] for m in detail["messages"]] == ["in"]

    # Your stage, notes and value stick; the assistant never moves it again.
    res = await client.patch(f"/api/outreach/leads/{item['id']}", json={"stage": "proposal", "notes": "Sent the quote on Friday", "value": 2500})
    assert res.status_code == 200 and res.json()["stage"] == "proposal" and res.json()["stage_by"] == "you"
    summary = (await client.get("/api/outreach/leads/summary")).json()
    assert summary["counts"]["proposal"] == 1 and summary["active"] == 1 and summary["pipeline_value"] == 2500

    export = await client.get("/api/outreach/leads/export")
    assert export.status_code == 200 and "Sent the quote on Friday" in export.text and "proposal" in export.text

    won = await client.patch(f"/api/outreach/leads/{item['id']}", json={"stage": "won"})
    assert won.json()["stage"] == "won"
    assert (await client.get("/api/outreach/leads")).json()["total"] == 0  # closed leads leave the active list
    assert (await client.get("/api/outreach/leads", params={"stage": "won"})).json()["total"] == 1
    assert (await client.get("/api/outreach/leads/summary")).json()["won_value"] == 2500


async def test_a_reminder_is_sent_once_when_it_is_due(outreach, google, llm):
    client, js = outreach
    sent: list[str] = []

    class Notes:
        async def send(self, text):
            sent.append(text)

    js.notifier = Notes()
    await conversation(client, js, google, message("r1", ANN, "Interesting, write me next month.", 300))
    [item] = (await client.get("/api/outreach/leads")).json()["items"]
    when = utcnow() + timedelta(days=30)
    res = await client.patch(f"/api/outreach/leads/{item['id']}", json={"remind_at": when.isoformat(), "notes": "Budget opens in January"})
    assert res.status_code == 200 and res.json()["reminder_due"] is False

    assert await leads.send_reminders(js, utcnow()) == 0
    assert await leads.send_reminders(js, when + timedelta(minutes=1)) == 1
    assert await leads.send_reminders(js, when + timedelta(minutes=2)) == 0  # only once
    [reminder] = [t for t in sent if t.startswith("Reminder")]
    assert "ann.lee@acmelabs.io" in reminder and "Budget opens in January" in reminder and "Agencies" in reminder

    # Moving the reminder arms it again; clearing it stops it.
    later = when + timedelta(days=7)
    await client.patch(f"/api/outreach/leads/{item['id']}", json={"remind_at": later.isoformat()})
    assert await leads.send_reminders(js, later + timedelta(minutes=1)) == 1
    await client.patch(f"/api/outreach/leads/{item['id']}", json={"remind_at": None})
    assert (await client.get(f"/api/outreach/leads/{item['id']}")).json()["remind_at"] is None


async def test_only_someone_written_to_can_be_made_a_lead_by_hand(outreach, google, llm):
    client, js = outreach
    campaign = await conversation(client, js, google)  # sent, no answer yet
    [person] = (await client.get(f"/api/outreach/campaigns/{campaign['id']}/recipients")).json()["items"]
    assert (await client.patch(f"/api/outreach/leads/{person['id']}", json={"notes": "x"})).status_code == 409
    made = await client.patch(f"/api/outreach/leads/{person['id']}", json={"stage": "interested", "notes": "Answered by phone"})
    assert made.status_code == 200 and made.json()["stage"] == "interested"
    assert (await client.get("/api/outreach/leads/99999")).status_code == 404


async def test_the_sample_sheet_downloads_and_imports_exactly_as_described(outreach):
    client, js = outreach
    res = await client.get("/api/outreach/recipients/sample.xlsx")
    assert res.status_code == 200 and res.headers["content-type"].startswith("application/vnd.openxmlformats")

    sheet = importer.parse_xlsx(res.content)
    assert not sheet.rejected and [r.email for r in sheet.rows] == [row[0] for row in sample.ROWS]
    ann = sheet.rows[0]
    assert (ann.name, ann.company, ann.subject) == ("Ann Lee", "Acme Labs", sample.ROWS[0][4])
    assert ann.body.startswith("Hi Ann,") and len(ann.followups) == 2 and ann.fields["role"] == "CTO"
    assert sheet.rows[1].body == "" and sheet.rows[1].fields["role"] == "Head of Product"
    assert "role" in sheet.columns

    # Imported without editing, it adds nobody: example.com publishes a "null MX" and takes no mail.
    from tests.test_outreach import make_campaign

    async def real_answer_for_example_com(domain):
        return domain != "example.com"

    js.lookup = real_answer_for_example_com

    campaign = await make_campaign(client)
    upload = await client.post(
        f"/api/outreach/campaigns/{campaign['id']}/recipients/import-file",
        files={"file": ("recipients-sample.xlsx", res.content, "application/octet-stream")},
    )
    assert upload.status_code == 200 and upload.json()["added"] == 0
