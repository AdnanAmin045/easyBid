"""The reply assistant: reading answers to campaign emails, drafting replies, and sending them safely."""

import base64
import imaplib
import json
from datetime import timedelta
from email.message import EmailMessage

import pytest
from sqlalchemy import select

from app.jobs import gmail as gmail_lib
from app.jobs import mailbox as mailbox_lib
from app.outreach import engine, replies
from app.outreach.models import OutreachReply, Suppression
from app.services.llm import LLMError
from tests.test_jobs import connect_gmail
from tests.test_outreach import (  # noqa: F401  (fixtures)
    NOW,
    OutreachLLM,
    at,
    google,
    import_text,
    make_campaign,
    outreach,
    run_until_done,
    sent_mail,
    start,
)

ANN = "Ann Lee <ann.lee@acmelabs.io>"
SAFE_BODY = (
    "Hi Ann, thanks for getting back to me. I would be glad to tell you more about how I can help Acme Labs. "
    "Would a short call this week work for you?"
)


class ReplyLLM(OutreachLLM):
    """Answers the reply assistant with a decision the test chooses, and leaves everything else to OutreachLLM."""

    def __init__(self):
        super().__init__()
        self.decision = {"intent": "interested", "needs_human": False, "confidence": 95, "reason": "They want to talk.", "body": SAFE_BODY}
        self.decisions: list[dict] = []
        self.reply_calls: list[dict] = []

    async def complete(self, *, model, system, user, purpose, schema=None):
        if "answer replies to cold outreach" not in system:
            return await super().complete(model=model, system=system, user=user, purpose=purpose, schema=schema)
        self.reply_calls.append({"system": system, "user": user})
        if self.fail:
            raise LLMError("quota exceeded")
        return json.dumps(self.decisions.pop(0) if self.decisions else self.decision)


@pytest.fixture
def llm():
    return ReplyLLM()


# --- helpers ----------------------------------------------------------------------


def b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def message(mid: str, sender: str, body: str, seconds: float, *, subject="Re: Quick question, Ann", auto=None, html=False, thread="t1") -> dict:
    """A Gmail API message as format=full returns it."""
    headers = [
        {"name": "From", "value": sender},
        {"name": "Subject", "value": subject},
        {"name": "Message-ID", "value": f"<{mid}@mail.test>"},
        {"name": "References", "value": "<orig@gmail.com>"},
    ]
    if auto:
        headers.append({"name": "Auto-Submitted", "value": auto})
    payload = {"mimeType": "text/html" if html else "text/plain", "headers": headers, "body": {"data": b64(body)}}
    return {"id": mid, "threadId": thread, "internalDate": str(int(at(seconds).timestamp() * 1000)), "payload": payload}


def mine(mid: str = "m1", body: str = "first email", seconds: float = -10) -> dict:
    return message(mid, "Adnan <me@gmail.com>", body, seconds, subject="Quick question, Ann")


async def conversation(client, js, google, *thread_messages: dict, mode="draft", **settings) -> dict:
    """Connect Gmail, send one campaign email to Ann, let her answer with `thread_messages`, and notice the answer."""
    await connect_gmail(client)
    res = await client.put("/api/outreach/settings", json={"reply_mode": mode, **settings})
    assert res.status_code == 200, res.text
    campaign = await make_campaign(client)
    await import_text(client, campaign["id"], "email,name,company\nann.lee@acmelabs.io,Ann Lee,Acme Labs")
    await start(client, campaign["id"])
    assert await run_until_done(js, google, limit=3) == 1
    google.threads["t1"] = [mine(), *thread_messages]
    await engine.check_replies(js, at(400))
    return campaign


async def replies_api(client, status="all") -> list[dict]:
    res = await client.get("/api/outreach/replies", params={"status": status})
    assert res.status_code == 200, res.text
    return res.json()["items"]


# --- reading ----------------------------------------------------------------------


def test_only_what_they_newly_wrote_is_kept():
    gmail_style = "Yes, please send details.\n\nOn Tue, Dec 1, 2026 at 10:00 AM Adnan Amin <me@gmail.com>\nwrote:\n> Hi Ann\n> I saw Acme"
    assert replies.strip_quoted(gmail_style) == "Yes, please send details."
    outlook = "Sounds good.\n\nFrom: Adnan <me@gmail.com>\nSent: Tuesday\nTo: Ann\nSubject: Hi\n\nHi Ann"
    assert replies.strip_quoted(outlook) == "Sounds good."
    assert replies.strip_quoted("Thanks!\n> quoted line\nSent from my iPhone") == "Thanks!"
    assert replies.strip_quoted("Line one\r\nLine two") == "Line one\nLine two"


def test_people_who_ask_to_stop_are_recognised_but_long_questions_are_not():
    assert replies.stop_request("Please unsubscribe me from this list") == "unsubscribe"
    assert replies.stop_request("STOP") == "unsubscribe"
    assert replies.stop_request("Do not contact me again.") == "unsubscribe"
    assert replies.stop_request("No thanks, we are not interested.") == "not_interested"
    long = "We are not interested in a website, but we do need help with our mobile app and a small API. " * 4
    assert replies.stop_request(long) is None
    assert replies.stop_request("Yes, I am interested. Can we talk Tuesday?") is None


def test_a_draft_that_invents_money_dates_links_or_contacts_is_never_sent_unchecked():
    known = "Portfolio: https://codevryn.com  Contact: me@codevryn.com"
    allowed = {"ann@acmelabs.io"}
    assert replies.draft_risk("Happy to help, when works for a call?", known, allowed) is None
    assert replies.draft_risk("Our rate is $50 per hour.", known, allowed)
    assert replies.draft_risk("We can finish in 3 weeks.", known, allowed)
    assert replies.draft_risk("I guarantee the result.", known, allowed)
    assert replies.draft_risk("See https://evil.example/pay", known, allowed)
    assert replies.draft_risk("See https://codevryn.com for my work.", known, allowed) is None
    assert replies.draft_risk("Write to boss@other.io", known, allowed)
    assert replies.draft_risk("Write to me@codevryn.com", known, allowed) is None
    assert replies.draft_risk("Call me on +92 300 1234567", known, allowed)


def test_html_only_answers_are_read_without_the_quoted_conversation():
    html = "<div>Yes, let us talk.<br>Thursday works.</div><div class=\"gmail_quote\"><blockquote>old text</blockquote></div>"
    parsed = gmail_lib.parse_gmail_message(message("h1", ANN, html, 100, html=True))
    assert parsed.body == "Yes, let us talk.\nThursday works."
    assert parsed.sender == "ann.lee@acmelabs.io" and parsed.rfc_id == "<h1@mail.test>" and not parsed.auto
    assert gmail_lib.parse_gmail_message(message("a1", ANN, "I am away", 100, auto="auto-replied")).auto


def test_an_imap_message_is_read_with_its_headers_and_text():
    raw = EmailMessage()
    raw["From"] = ANN
    raw["Subject"] = "Re: Quick question"
    raw["Message-ID"] = "<imap1@acmelabs.io>"
    raw["References"] = "<orig@codevryn.com>"
    raw.set_content("Yes, interested.\n\nOn Monday Adnan wrote:\n> hello")
    head = b'7 (UID 7 INTERNALDATE "01-Dec-2026 10:00:00 +0000" BODY[] {100}'
    found = mailbox_lib._incoming_from_imap("7", (head, raw.as_bytes()), "<orig@codevryn.com>")
    assert found.id == "imap-7" and found.sender == "ann.lee@acmelabs.io" and found.rfc_id == "<imap1@acmelabs.io>"
    assert found.thread_id == "<orig@codevryn.com>" and found.date.year == 2026
    assert replies.strip_quoted(found.body) == "Yes, interested."
    assert imaplib.Internaldate2tuple(head) is not None


# --- the flow ---------------------------------------------------------------------


async def test_the_assistant_does_nothing_while_it_is_off(outreach, google, llm):
    client, js = outreach
    await conversation(client, js, google, message("r1", ANN, "Yes please, tell me more.", 300), mode="off")
    reads = google.thread_reads
    await replies.tick(js, at(500))
    assert google.thread_reads == reads and llm.reply_calls == [] and await replies_api(client) == []


async def test_an_answer_is_read_and_drafted_from_the_whole_conversation_then_sent_in_the_thread(outreach, google, llm):
    client, js = outreach
    await conversation(client, js, google, message("r1", ANN, "Yes please, tell me more.\n\nOn Mon Adnan wrote:\n> old", 300))
    await replies.tick(js, at(500))

    [reply] = await replies_api(client)
    assert reply["status"] == "drafted" and reply["intent"] == "interested" and reply["email"] == "ann.lee@acmelabs.io"
    assert reply["body"] == "Yes please, tell me more."  # the quoted part is gone
    assert reply["draft_body"] == SAFE_BODY and reply["auto_safe"] is True
    assert len(google.sent) == 1  # draft mode never sends by itself

    [call] = llm.reply_calls
    assert "Yes please, tell me more." in call["user"] and "I saw Acme Labs is growing" in call["user"]
    assert "On Mon Adnan wrote" not in call["user"]

    detail = (await client.get(f"/api/outreach/replies/{reply['id']}")).json()
    assert [t["who"] for t in detail["history"]] == ["you"] and "Acme Labs" in detail["history"][0]["text"]

    sent = await client.post(f"/api/outreach/replies/{reply['id']}/send")
    assert sent.status_code == 200 and sent.json()["status"] == "sent" and sent.json()["auto"] is False
    assert len(google.sent) == 2 and google.sent[1]["threadId"] == "t1"
    mail = sent_mail(google)[1]
    assert mail["To"] == "ann.lee@acmelabs.io" and mail["Subject"] == "Re: Quick question, Ann"
    assert mail["In-Reply-To"] == "<r1@mail.test>" and mail["References"] == "<orig@gmail.com> <r1@mail.test>"
    assert "Would a short call this week work for you?" in mail.get_content() and "Adnan Amin" in mail.get_content()

    again = await client.post(f"/api/outreach/replies/{reply['id']}/send")
    assert again.status_code == 409 and len(google.sent) == 2  # never answered twice


async def test_asking_to_stop_closes_the_conversation_and_blocks_the_address(outreach, google, llm):
    client, js = outreach
    await conversation(client, js, google, message("r1", ANN, "Please unsubscribe me, do not contact me again.", 300))
    await replies.tick(js, at(500))

    [reply] = await replies_api(client)
    assert reply["status"] == "closed" and reply["draft_body"] == "" and llm.reply_calls == []
    async with js.sessions() as session:
        listed = await session.scalar(select(Suppression).where(Suppression.email == "ann.lee@acmelabs.io"))
    assert listed is not None
    assert (await client.post(f"/api/outreach/replies/{reply['id']}/send")).status_code == 409


async def test_a_polite_no_from_the_ai_also_closes_it(outreach, google, llm):
    client, js = outreach
    llm.decision = {"intent": "not_interested", "needs_human": False, "confidence": 90, "reason": "They declined.", "body": ""}
    await conversation(client, js, google, message("r1", ANN, "We already work with an agency for all of this, but thank you for thinking of us and good luck with the growth of your business.", 300))
    await replies.tick(js, at(500))
    [reply] = await replies_api(client)
    assert reply["status"] == "closed" and reply["intent"] == "not_interested"


@pytest.mark.parametrize("intent", ["pricing", "complaint", "referral", "other"])
async def test_what_needs_a_decision_waits_for_you_even_in_auto_mode(outreach, google, llm, intent):
    client, js = outreach
    llm.decision = {"intent": intent, "needs_human": False, "confidence": 99, "reason": "Needs you.", "body": SAFE_BODY}
    await conversation(client, js, google, message("r1", ANN, "What would this cost us?", 300), mode="auto_safe", reply_delay_minutes=0)
    await replies.tick(js, at(500))
    await replies.tick(js, at(5000))
    [reply] = await replies_api(client)
    assert reply["status"] == "needs_human" and reply["auto_safe"] is False and len(google.sent) == 1


async def test_a_safe_draft_goes_out_by_itself_after_its_delay_and_only_once(outreach, google, llm):
    client, js = outreach
    await conversation(client, js, google, message("r1", ANN, "Yes please, tell me more.", 300), mode="auto_safe", reply_delay_minutes=10)
    await replies.tick(js, at(500))
    [reply] = await replies_api(client)
    assert reply["status"] == "drafted" and reply["auto_safe"] is True
    assert len(google.sent) == 1  # it waits, so it does not answer within seconds

    await replies.tick(js, at(600))
    assert len(google.sent) == 1
    await replies.tick(js, at(1300))
    assert len(google.sent) == 2
    [reply] = await replies_api(client)
    assert reply["status"] == "sent" and reply["auto"] is True
    await replies.tick(js, at(1400))
    await replies.tick(js, at(1500))
    assert len(google.sent) == 2


async def test_automatic_replies_stop_after_the_limit_for_one_person(outreach, google, llm):
    client, js = outreach
    await conversation(
        client, js, google, message("r1", ANN, "Yes please, tell me more.", 300), mode="auto_safe", reply_delay_minutes=0, reply_max_auto_per_person=1
    )
    await replies.tick(js, at(500))
    await replies.tick(js, at(600))
    assert len(google.sent) == 2

    google.threads["t1"].append(message("r2", ANN, "Great, one more question about your process.", 2000))
    await replies.tick(js, at(3000))
    await replies.tick(js, at(3100))
    assert len(google.sent) == 2  # the second answer is left for you
    second = next(r for r in await replies_api(client) if r["status"] != "sent")
    assert second["status"] == "drafted" and second["auto_safe"] is False

    # What was said so far is part of what the AI reads next time.
    last = llm.reply_calls[-1]["user"]
    assert "Yes please, tell me more." in last and SAFE_BODY in last and "one more question" in last


async def test_a_draft_with_a_price_in_it_needs_your_approval(outreach, google, llm):
    client, js = outreach
    llm.decision = {**llm.decision, "body": "Hi Ann, glad you asked. A project like this usually costs about $2000, shall we talk?"}
    await conversation(client, js, google, message("r1", ANN, "Yes please, tell me more.", 300), mode="auto_safe", reply_delay_minutes=0)
    await replies.tick(js, at(500))
    await replies.tick(js, at(900))
    [reply] = await replies_api(client)
    assert reply["status"] == "drafted" and reply["auto_safe"] is False and "money" in reply["reason"] and len(google.sent) == 1


async def test_somebody_else_answering_is_never_answered_automatically(outreach, google, llm):
    client, js = outreach
    await conversation(
        client, js, google, message("r1", "Bob <bob@acmelabs.io>", "Ann forwarded this to me, please send details.", 300),
        mode="auto_safe", reply_delay_minutes=0,
    )
    # Ann's own answer is what marks her as replied: anything in the thread counts.
    await replies.tick(js, at(500))
    await replies.tick(js, at(900))
    [reply] = await replies_api(client)
    assert reply["from_email"] == "bob@acmelabs.io" and reply["auto_safe"] is False and len(google.sent) == 1


async def test_what_you_answered_yourself_is_not_answered_again_and_is_remembered(outreach, google, llm):
    client, js = outreach
    manual = message("m9", "Adnan <me@gmail.com>", "Sure, let us talk on Tuesday at 4pm.", 400, subject="Re: Quick question, Ann")
    await conversation(client, js, google, message("r1", ANN, "Yes please, tell me more.", 300), manual)
    await replies.tick(js, at(500))
    [reply] = await replies_api(client)
    assert reply["status"] == "answered" and llm.reply_calls == [] and len(google.sent) == 1

    google.threads["t1"].append(message("r2", ANN, "Tuesday works, what should I prepare?", 900))
    await replies.tick(js, at(1000))
    await replies.tick(js, at(1100))
    assert "let us talk on Tuesday at 4pm" in llm.reply_calls[-1]["user"]  # the AI knows what you promised


async def test_a_message_older_than_a_week_is_kept_for_context_but_not_answered(outreach, google, llm):
    client, js = outreach
    await conversation(client, js, google, message("r1", ANN, "Yes please, tell me more.", -9 * 86400))
    await replies.tick(js, at(500))
    [reply] = await replies_api(client)
    assert reply["status"] == "dismissed" and llm.reply_calls == []


async def test_out_of_office_is_not_an_answer(outreach, google, llm):
    client, js = outreach
    await conversation(
        client, js, google,
        message("r1", ANN, "I am away until Monday.", 300, auto="auto-replied"),
        message("r3", ANN, "Yes please, tell me more.", 320),
    )
    await replies.tick(js, at(500))
    assert [r["body"] for r in await replies_api(client)] == ["Yes please, tell me more."]


async def test_when_the_ai_is_down_it_tries_again_later_then_hands_over_to_you(outreach, google, llm):
    client, js = outreach
    llm.fail = True
    await conversation(client, js, google, message("r1", ANN, "Yes please, tell me more.", 300))
    await replies.tick(js, at(500))
    assert (await replies_api(client))[0]["status"] == "new" and len(llm.reply_calls) == 1
    await replies.tick(js, at(600))
    assert len(llm.reply_calls) == 1  # not hammered
    await replies.tick(js, at(900))
    await replies.tick(js, at(1700))
    [reply] = await replies_api(client)
    assert reply["status"] == "needs_human" and "could not write a draft" in reply["reason"] and len(llm.reply_calls) == 3

    llm.fail = False
    again = await client.post(f"/api/outreach/replies/{reply['id']}/regenerate")
    assert again.status_code == 200 and again.json()["status"] == "drafted"


async def test_a_draft_you_edited_is_never_sent_without_you(outreach, google, llm):
    client, js = outreach
    await conversation(client, js, google, message("r1", ANN, "Yes please, tell me more.", 300), mode="auto_safe", reply_delay_minutes=30)
    await replies.tick(js, at(500))
    [reply] = await replies_api(client)
    edited = await client.patch(f"/api/outreach/replies/{reply['id']}", json={"draft_body": "Hi Ann, tell me when you are free and I will make time."})
    assert edited.status_code == 200 and edited.json()["auto_safe"] is False
    await replies.tick(js, at(5000))
    assert len(google.sent) == 1
    assert (await client.post(f"/api/outreach/replies/{reply['id']}/send")).status_code == 200
    assert "tell me when you are free" in sent_mail(google)[1].get_content()


async def test_a_draft_that_breaks_the_rules_cannot_be_sent(outreach, google, llm):
    client, js = outreach
    await conversation(client, js, google, message("r1", ANN, "Yes please, tell me more.", 300))
    await replies.tick(js, at(500))
    [reply] = await replies_api(client)
    await client.patch(f"/api/outreach/replies/{reply['id']}", json={"draft_body": "Hi [Name], hello"})
    refused = await client.post(f"/api/outreach/replies/{reply['id']}/send")
    assert refused.status_code == 422 and len(google.sent) == 1


async def test_a_failed_send_can_be_tried_again_unless_it_may_have_gone_out(outreach, google, llm):
    client, js = outreach
    await conversation(client, js, google, message("r1", ANN, "Yes please, tell me more.", 300))
    await replies.tick(js, at(500))
    [reply] = await replies_api(client)

    google.send_error = (500, "Backend error")
    failed = await client.post(f"/api/outreach/replies/{reply['id']}/send")
    assert failed.status_code == 502
    assert (await replies_api(client))[0]["status"] == "drafted"  # still there, nothing was lost
    google.send_error = None
    assert (await client.post(f"/api/outreach/replies/{reply['id']}/send")).status_code == 200

    # A dropped connection may have delivered it: sending again could answer twice.
    google.threads["t1"].append(message("r2", ANN, "And what about your availability?", 2000))
    await replies.tick(js, at(3000))
    second = next(r for r in await replies_api(client) if r["status"] == "drafted")
    google.drop_connection = True
    assert (await client.post(f"/api/outreach/replies/{second['id']}/send")).status_code == 502
    google.drop_connection = False
    again = await client.post(f"/api/outreach/replies/{second['id']}/send")
    assert again.status_code == 409 and "Sent folder" in again.json()["detail"]


async def test_dismissing_and_marking_do_not_contact(outreach, google, llm):
    client, js = outreach
    await conversation(client, js, google, message("r1", ANN, "Yes please, tell me more.", 300))
    await replies.tick(js, at(500))
    [reply] = await replies_api(client)
    summary = (await client.get("/api/outreach/replies/summary")).json()
    assert summary["waiting"] == 1 and summary["drafted"] == 1

    stopped = await client.post(f"/api/outreach/replies/{reply['id']}/stop")
    assert stopped.json()["status"] == "closed"
    async with js.sessions() as session:
        assert await session.scalar(select(Suppression.id).where(Suppression.email == "ann.lee@acmelabs.io")) is not None
    assert (await client.get("/api/outreach/replies/summary")).json()["waiting"] == 0
    assert (await client.post(f"/api/outreach/replies/{reply['id']}/send")).status_code == 409


async def test_a_new_message_replaces_an_older_one_still_waiting(outreach, google, llm):
    client, js = outreach
    llm.fail = True
    await conversation(client, js, google, message("r1", ANN, "Yes please, tell me more.", 300))
    await replies.tick(js, at(500))
    llm.fail = False
    google.threads["t1"].append(message("r2", ANN, "Sorry, I meant to ask about your availability too.", 700))
    await replies.tick(js, at(1300))
    await replies.tick(js, at(1400))
    items = {r["body"]: r["status"] for r in await replies_api(client)}
    assert items["Yes please, tell me more."] == "dismissed" and items["Sorry, I meant to ask about your availability too."] == "drafted"
    assert "tell me more" in llm.reply_calls[-1]["user"]  # the older message is still part of what the AI reads


async def test_a_broken_assistant_never_stops_the_campaign_sender(outreach, google, llm, monkeypatch):
    client, js = outreach
    await conversation(client, js, google, message("r1", ANN, "Yes please, tell me more.", 300))

    async def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(replies, "scan", broken)
    monkeypatch.setattr(replies, "draft_pending", broken)
    assert await engine.tick(js, at(500)) == 0  # no exception reaches the sender


# --- a mailbox that is not Gmail --------------------------------------------------


def serve_full_messages(world) -> None:
    """Let the pretend IMAP server hand out whole messages (`raw`) as well as headers."""
    original = world.IMAP.uid

    def uid(self, command, *args):
        if command == "FETCH":
            found = next(m for m in world.inbox if m["uid"] == int(args[0]))
            if "raw" in found:
                stamp = found["date"].strftime("%d-%b-%Y %H:%M:%S +0000")
                head = f'{found["uid"]} (UID {found["uid"]} INTERNALDATE "{stamp}" BODY[] {{{len(found["raw"])}}}'.encode()
                return "OK", [(head, found["raw"]), b")"]
        return original(self, command, *args)

    world.IMAP.uid = uid


async def test_replies_are_read_and_answered_through_smtp_and_imap_too(outreach, google, llm):
    from tests.test_smtp_accounts import add_mailbox, plug

    client, js = outreach
    world = plug(js)
    serve_full_messages(world)
    account = await add_mailbox(client)
    assert (await client.put("/api/outreach/settings", json={"reply_mode": "draft"})).status_code == 200
    campaign = await make_campaign(client, gmail_account_id=account["id"])
    await import_text(client, campaign["id"], "email,name,company\nann.lee@acmelabs.io,Ann Lee,Acme Labs")
    await start(client, campaign["id"])
    assert await engine.tick(js, now=at(1)) == 1
    first_id = str(world.sent[0]["Message-ID"])

    raw = EmailMessage()
    raw["From"], raw["To"], raw["Subject"] = ANN, "adnan@codevryn.com", "Re: Quick question, Ann"
    raw["Message-ID"], raw["In-Reply-To"], raw["References"] = "<imap-r1@acmelabs.io>", first_id, first_id
    raw.set_content("Yes, please send details.\n\nOn Monday Adnan wrote:\n> I saw Acme Labs")
    world.reply(**{"from": ANN, "references": first_id, "in_reply_to": first_id, "raw": raw.as_bytes()})

    await engine.tick(js, now=at(20 * 60))
    await engine.tick(js, now=at(21 * 60))
    [reply] = await replies_api(client)
    assert reply["status"] == "drafted" and reply["body"] == "Yes, please send details."
    assert "I saw Acme Labs is growing" in llm.reply_calls[0]["user"]

    sent = await client.post(f"/api/outreach/replies/{reply['id']}/send")
    assert sent.status_code == 200, sent.text
    answer = world.sent[1]
    assert answer["In-Reply-To"] == "<imap-r1@acmelabs.io>" and first_id in answer["References"] and "<imap-r1@acmelabs.io>" in answer["References"]
    assert answer["To"] == "ann.lee@acmelabs.io" and answer["Subject"] == "Re: Quick question, Ann"
