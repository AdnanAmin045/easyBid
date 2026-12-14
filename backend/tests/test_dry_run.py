"""Dry run: a backend that is not the live server (a laptop on the live database) never sends email and changes nothing."""

from email.message import EmailMessage

import pytest

from app.config import get_env
from app.jobs.gmail import GmailError
from app.jobs.mailbox import GmailMailbox
from tests.test_jobs import JD, connect_gmail, google, jobs  # noqa: F401  (fixtures)


@pytest.fixture
def dry_run(monkeypatch):
    monkeypatch.setattr(get_env(), "mail_mode", "dry_run")


def test_mail_is_live_on_render_unless_mail_mode_says_otherwise(monkeypatch):
    env = get_env()
    for mode, render, live in [("", "", False), ("", "true", True), ("dry_run", "true", False), ("live", "", True)]:
        monkeypatch.setattr(env, "mail_mode", mode)
        monkeypatch.setattr(env, "render", render)
        assert env.mail_live is live, (mode, render)


async def test_a_dry_run_refuses_to_send_and_leaves_the_application_as_it_was(jobs, google, dry_run):
    client, _ = jobs
    await connect_gmail(client)
    details = (await client.post("/api/jobs/extract", json={"text": JD})).json()
    draft = (await client.post("/api/jobs/applications", json={"source_text": JD, "details": details, "to_email": "hr@acmelabs.io"})).json()
    res = await client.post(f"/api/jobs/applications/{draft['id']}/send", json={})
    assert res.status_code == 409 and "Dry run" in res.json()["detail"]
    assert (await client.get(f"/api/jobs/applications/{draft['id']}")).json()["status"] == "draft"
    assert google.sent == []


async def test_a_mailbox_never_sends_in_a_dry_run(jobs, google, dry_run):
    _, js = jobs
    with pytest.raises(GmailError, match="Dry run"):
        await GmailMailbox(js.gmail, "rt-secret").send(EmailMessage())
    assert google.sent == []
