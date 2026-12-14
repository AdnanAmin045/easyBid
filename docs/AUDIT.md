# Worklane audit

Date: 14 Dec 2026. Branch: `feat/outreach-leads`. No code was changed for this audit. Database figures come from read-only queries against the live Supabase database.

## 1. What exists

| Part | Tech | Where it runs |
|---|---|---|
| API and all email loops | FastAPI, SQLAlchemy (async), Alembic | Render web service (`render.yaml`) |
| Freelance poller | arq worker + Upstash Redis (web process takes over if it goes quiet) | Render worker |
| Database | PostgreSQL | Supabase (session pooler) |
| Dashboard | Next.js (a newer major version, see `frontend/AGENTS.md`) | Netlify |

The Netlify site is only the dashboard. Every email is sent by the Render web process.

**Loops** (`backend/app/main.py`). The web process always runs the outreach loop (every 10 s: campaign sender, Jobs follow-ups, reply checks, reply assistant, lead reminders), and the LinkedIn loop (60 s). (The Contests feature was removed on 14 Dec 2026. Its `contests` table and migration `0018` stay, unused.) The Freelancer poller runs in the arq worker (`app/worker.py`), with the web process as a standby.

**Auth.** One admin login from env vars, HS256 JWT (`app/security.py`). There are no user accounts.

**Mailboxes** (`gmail_accounts`, `app/jobs/models.py`, `app/jobs/accounts.py`).
- `gmail`: Gmail API with an encrypted refresh token.
- `alias`: a "send as" address of a Gmail. It shares that Gmail's login, limits and inbox.
- `smtp`: SMTP to send and IMAP to read, with an encrypted password.
- Secrets are encrypted with Fernet, with the key derived from `SECRET_KEY` (`app/jobs/gmail.py`).
- Reconnecting the same address reuses its row, so its conversations stay attached.

**Outreach** (`app/outreach/`).
- Campaigns can use a template or an AI-written email per person, plus sheet rows that carry their own text.
- Each campaign has a send window, weekdays-only option, per-campaign daily limit with ramp-up, and up to 5 follow-ups.
- Before sending: suppression list, address check, contacted-in-the-last-30-days check, empty-variable check.
- After sending: replies and bounces are read from the thread, bounces are suppressed, and a campaign pauses itself at 8% bounces.
- Also included: AI reply assistant (`replies.py`, modes `off`/`draft`/`auto_safe`), leads with stages and reminders (`leads.py`), templates, do-not-contact list, and address verification (`verify.py`).

**Jobs** (`app/jobs/`). Application emails are drafted from a pasted job post, sent by hand, and followed up automatically (`followups.py`) in the same thread and from the same mailbox.

**Tests.** 210 tests in 21 files, run against an embedded PostgreSQL with mocked Gmail, SMTP, IMAP and LLM transports. No test sends real mail.

## 2. The same-mailbox rule today

- **Already correct:**
  - Campaign follow-ups (`engine._deliver_followup`), Jobs follow-ups (`jobs/followups.py`) and assistant replies (`replies.send_reply`) all use the mailbox stored on the recipient or application when the first email went out.
  - They stay in the same thread (`thread_id` plus `In-Reply-To`/`References`).
  - The conversation is read before every follow-up. If it cannot be read, nothing is sent and the follow-up is retried 15 minutes later.
- **Where it breaks the rule "the follow-up waits":**
  - **Disconnect deletes the mailbox row** (`jobs/api.py gmail_disconnect`). Recipients' `gmail_account_id` becomes NULL (`ondelete=SET NULL`), and their follow-ups are cancelled for good. Reconnecting the same address later does not bring them back.
- **Where it is only partly enforced:**
  - A follow-up is gated by the *campaign's current* mailbox (`waiting_reason`), and also by its own mailbox only when the two differ (`_claim_followup`).
  - So if a campaign was switched to another mailbox and that mailbox is at its limit or disconnected, follow-ups from the original mailbox wait too. They still go from the right mailbox, just late.

## 3. Bugs and risks, most important first

1. **Development can send real email.** There is no dry-run mode. README tells you to run the backend locally against the live Supabase database, which starts the outreach loop on your real running campaigns and mailboxes. Only the tests use mocked transports.
2. **Gmail logins expire about every 7–10 days.** The code asks for offline access with `prompt=consent` (`gmail.py auth_url`), which is correct for a refresh token that lasts. The live event log shows "revoked or expired" on 14 Oct, 24 Oct, 1 Nov, 4 Nov, 14 Nov, 23 Nov, 10 Dec and 11 Dec, each time followed by a reconnect within minutes. That spacing matches Google expiring refresh tokens after 7 days while the OAuth consent screen is in **Testing** status. The most likely cause is the Google OAuth app setup, not the code. Confirm in Google Cloud Console → OAuth consent screen → Publishing status. The two current Gmail mailboxes were connected on 10 and 11 Dec, so expect them to expire around 17–18 Dec if this is the cause.
   - The code also makes this hard to see: `access_token()` turns *any* 400/401 from Google into "revoked or expired" and drops Google's own error code (`invalid_grant`, `invalid_client`, ...).
3. **A dead mailbox is not visible anywhere useful.**
   - A failed reply check only logs a warning and moves on (`engine.check_replies`, `jobs/followups.check_replies`). It does not pause the mailbox, raise a banner or notify you.
   - The follow-up path retries every 15 minutes, writes "Could not check for a reply…" on the row, and tries again forever. Live: **100 recipients** carry that text.
   - There is no mailbox status, last error or last success anywhere.
4. **Opt-outs and "no" replies are only acted on while the reply assistant is on.** `replies.tick` returns at once when `reply_mode == "off"`, and the live setting is `off`. Then nothing reads what people wrote:
   - every lead stays in **New** (live: 70 of 70),
   - "unsubscribe" and "not interested" replies never reach Do not contact.
   - Follow-ups to that person still stop, because a reply stops them, and the 30-day recent-contact check covers new campaigns for 30 days. After that, the person can be emailed again.
5. **Sending is idempotent only through row state, not through the database schema.**
   - A first email or follow-up is claimed by a compare-and-set on `outreach_recipients.status` (`sending`). An interrupted follow-up is skipped, and a send with an unknown outcome is marked failed and never retried. This works.
   - But there is no record of each email sent, so nothing in the schema forbids a second send of the same step. Limits and "sent today" are estimated from `last_contact_at`, one value per person, which does not count each email.
6. **Limits are global, not per mailbox.**
   - `OutreachSettings.daily_limit` and `min_gap_seconds` apply to every mailbox alike. README says each account keeps its own daily limit and gap, which is not true in the code.
   - Warm-up exists per campaign (`ramp_up`), not per mailbox.
   - Bounce rate is per campaign, never per mailbox or domain.
7. **Follow-ups do not always go first.** Inside one campaign, a due follow-up beats a new first email. Across campaigns on the same mailbox, the loop walks campaigns by id and sends one email per mailbox per pass. So a new first email in campaign 1 can go out before a due follow-up in campaign 2.
8. **Job applications and client campaigns are one list.** A campaign has no purpose field. Job-hunting campaigns, which attach a CV, sit beside client campaigns everywhere: lists, leads, replies, limits.
9. **A Jobs application with an unknown outcome can be sent again from another mailbox.** It is marked `failed`, and `failed` applications can be sent again with any mailbox picked. That can email one person twice from two addresses.
10. **Supabase egress.** The free 5 GB plan was exceeded (11.7 GB). Fixes are on this branch: LinkedIn image deferred, settings cache, lean follow-up and bid-sync queries. They are not deployed until merged.
11. **Uncommitted work on this branch:** per-mailbox pause on a revoked login, the sender address shown per recipient, the clearer "Send from" hint, and a new test. All tests passed when they were made.

## 4. Duplicates and confusion

- There are two reply surfaces, `/outreach/replies` and `/outreach/leads`, showing the same people from two angles.
- Settings are spread over four pages: `/email-settings` (595 lines: mailboxes, limits, Jobs limits, signatures, follow-up defaults), `/outreach/settings`, `/jobs/settings` and `/settings` (Freelance).
- The campaign form (`components/campaign-form.tsx`, 367 lines) is one long page. Audience, message, follow-ups, CV, mailbox, pacing and window are all expanded at once.
- `check_replies` is written twice, once for campaigns and once for Jobs, with the same schedule and error handling.
- Sidebar: 5 groups and 23 links (`components/Shell.tsx`).

## 5. Missing pieces asked for

- Mailbox health: status, last error, last success, one-click reconnect, a banner, and pausing a single mailbox.
- Domains: SPF, DKIM and DMARC checks, and active/paused per domain.
- Per-mailbox daily limit, warm-up stage, sent today (first emails plus follow-ups) and bounce rate.
- Rotation across several mailboxes for new recipients.
- A global "Stop all sending" switch.
- A record of every email sent, with a unique key per recipient and step.
- A purpose for each campaign: Jobs or Clients.
- Lead stages "Later" and "Not interested", plus a Today page.
- Import validation summary and spam-risk warnings. Partly there: address checks and the recent-contact check run before sending, but not as a summary at import time.
- Analytics per campaign, mailbox and domain.
- A mail dry-run mode for development.

## 6. Live state (read only, 14 Dec 2026)

| Item | Value |
|---|---|
| Mailboxes | 2 Gmail (connected 10 and 11 Dec), 2 SMTP |
| Campaigns | 5 paused, 3 completed, 1 cancelled, none running |
| Leads | 70, all "New" |
| Reply assistant | off |
| Recipients showing a failed reply check | 100 |
