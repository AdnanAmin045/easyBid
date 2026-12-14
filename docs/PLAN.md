# Worklane upgrade plan

Built on `docs/AUDIT.md`. Each phase goes on its own branch, has its own tests, and stops for your review before the next one starts. Existing features are kept and extended, not rewritten.

## Rules for every phase

- **No real email.** Phase 0 adds a mail dry-run mode before anything else, and the tests keep their mocked transports.
- **No data loss.** Every migration only adds tables or columns. Each one has a working `downgrade()` and is tested up and down on the test database. Before any migration reaches Supabase, I will tell you to take a backup (Supabase → Database → Backups, or `pg_dump`). Nothing is dropped or deleted.
- **Campaigns are not touched.** No campaign is started, resumed or edited by code, by a migration or by me. New columns get defaults that change nothing for existing campaigns.
- **No secrets** are printed, logged or committed. New credentials are stored with the existing Fernet encryption.
- **Same mailbox, always.** A follow-up or reply check uses the mailbox that sent the first email, in its thread. If that mailbox is paused, needs reconnecting, is disconnected or is at its limit, the follow-up waits. Never another mailbox.
- **AI quota is kept for bidding.** Freelancer.com bidding runs on the same free AI keys (Gemini, Groq, Cerebras, Mistral) as outreach, Jobs and LinkedIn. (Contests, the fourth user, has been removed.) Today, nothing stops those other features from using up the daily quota that bidding needs (`app/services/llm.py` has one shared chain and no limit per feature). So:
  - **Nothing new in this upgrade calls AI.** Health checks, the banner, domains, rotation, limits, the Today page, the Inbox, import validation, spam warnings and analytics are all plain rules and database queries.
  - **Replies are sorted by rules first.** These already exist: `stop_request()`, automatic-reply headers, bounce detection. AI reads a reply only when the assistant is on and the rules could not decide, once per message.
  - **AI budget per feature** (Phase 0), described below.

## Phase 0: safety net (small, first)

1. **Commit the open work.** This is the uncommitted per-mailbox pause on a revoked login, the sender shown per recipient, and its test. Then create `feat/worklane-reliability` from this branch.
2. **Mail dry-run.** Setting: `MAIL_MODE` = `live` | `dry_run`.
   - It defaults to `dry_run` unless the process runs on Render (the `RENDER` env var is present).
   - In dry-run, `open_mailbox()` returns a recorder that logs "would send" (recipient and subject, no body) and returns a fake id.
   - The dashboard shows a "Dry run, nothing is sent" bar.
   - Files: `app/config.py`, `app/jobs/mailbox.py`, `app/main.py`, `frontend/src/components/Shell.tsx`, `README.md` (local run section).
3. **Global "Stop all sending" switch.** It is checked before every send of a first email, follow-up or reply, and stored in `app_config`, so no migration is needed. It is a button on the dashboard.
4. **AI budget, bidding first.**
   - Every AI call says what it is for: `bidding`, `outreach`, `replies`, `jobs` or `linkedin`.
   - Each purpose other than bidding gets a daily call limit, set in Settings. Proposed defaults: outreach 60, replies 30, jobs 20, linkedin 6. Bidding has no limit.
   - When a model runs out of quota, the other purposes stop for the day instead of falling through to the backup models, so the backups stay free for bidding.
   - Counts are kept in memory per day, plus one small `app_config` row, so this adds almost no database traffic and needs no migration.
   - The dashboard shows "AI used today" per purpose.
   - Files: `app/services/llm.py`, its callers (`pipeline.py`, `outreach/{writer,replies,api,engine}.py`, `jobs/{api,writer,extract}.py`, `linkedin/{content,research}.py`), and Settings.
   - Test: a capped purpose is refused once its limit is reached, while bidding still gets an answer.

Verify: run the backend locally with no `MAIL_MODE`. The bar shows, and any send attempt is only logged. Set the outreach AI limit to 1: the second AI email is refused, and a bidding test call still answers.

## Phase 1: reliability

**Migration `0022_mailbox_health`** (adds columns only):
- `gmail_accounts`:
  - `status`: `active` | `paused` | `needs_reconnect` | `disconnected`, default `active`
  - `status_reason`
  - `last_error`, `last_error_at`
  - `last_ok_at`
- `outreach_recipients`:
  - `sent_from` (the address, kept even if the mailbox row ever goes)

**Migration `0023_outreach_messages`** (new table): one row per email sent or being sent.
- Columns: `id`, `recipient_id` / `application_id`, `step` (0 = first email, 1..n = follow-ups), `account_id`, `status` (`sending` / `sent` / `unknown` / `failed`), `provider_message_id`, `thread_id`, `created_at`, `sent_at`.
- **Unique `(recipient_id, step)` and `(application_id, step)`.**
- The row is inserted before the send. A second insert for the same step fails, so a restart or retry can never send that step again.
- Backfill: one row per first email and per follow-up already counted on existing recipients and applications. Read-only on the old data; downgrade drops the table.

**Work:**
1. **Find the token cause.**
   - `gmail.access_token()` keeps Google's error code (`invalid_grant`, `invalid_client`, ...) and stores it in `last_error`.
   - You check the Google Cloud publishing status (Testing → In production) and tell me what it says. No code fixes a Testing-status app.
2. **Mailbox health.**
   - Every send, reply check and refresh updates `last_ok_at` or `last_error`.
   - An auth failure sets the mailbox to `needs_reconnect`. That holds all its sends, follow-ups and reply checks. It no longer pauses campaigns one by one.
   - A daily light check (token refresh, or an SMTP/IMAP login) runs per mailbox.
   - Big banner on every page with a one-click **Reconnect** (Gmail OAuth, or the SMTP form pre-filled). After reconnecting, the mailbox returns to `active` and everything it was holding carries on.
   - Telegram notice once per failure, not per row.
3. **Disconnect keeps the row** (`status = disconnected`, secrets cleared) instead of deleting it. Its follow-ups wait, and resume if the same address is connected again. A separate, explicit "Delete mailbox" is offered only when it has nothing waiting.
4. **Follow-up needs a fresh, successful reply check.** It already reads the thread first. Now a failed read marks the mailbox, and the follow-up waits for the mailbox to be healthy instead of retrying every 15 minutes. The "Could not check" text moves off each row and into the banner.
5. **Follow-up gate uses its own mailbox.**
   - A follow-up is held only by *its* mailbox (status, limit, gap), not by the campaign's current one.
   - Due follow-ups across all campaigns go before any first email on the same mailbox.
6. **Replies are read even with the assistant off, without AI.**
   - Use the existing rule-based `stop_request()` plus automatic-reply detection. No AI call is involved.
   - Bounces, unsubscribe requests and plain "no" replies go to Do not contact. Auto-replies are labelled apart and never count as human replies.
   - AI intent and drafting stay behind the assistant setting.
7. **Jobs: an application with an unknown outcome** can only be sent again after you confirm, and only from the same mailbox.
8. **Limits count real emails.** Each mailbox's sent count for the last 24 hours comes from `outreach_messages` (first emails + follow-ups + assistant replies + Jobs applications).

**Tests (new):**
- same-mailbox follow-up, even after the campaign switches mailbox
- follow-up waits while its mailbox is `needs_reconnect`, `paused`, `disconnected` or at its limit, and resumes on the same mailbox after reconnect
- no duplicate send of a step after a crash mid-send (unique key)
- follow-up held when the reply check fails
- limits count follow-ups and replies
- opt-out reply → Do not contact, with the assistant off
- auto-reply ≠ human reply
- dry-run sends nothing

**Files:** `app/jobs/{models,accounts,gmail,mailbox,api,followups}.py`, `app/outreach/{models,engine,replies,leads}.py`, `alembic/versions/0022_*.py`, `0023_*.py`, `frontend/src/components/Shell.tsx` (banner), `frontend/src/app/(app)/email-settings/page.tsx`, `frontend/src/lib/api.ts`, tests in `tests/test_mailbox_health.py`, `tests/test_followups.py`, `tests/test_outreach.py`.

## Phase 2: domains and mailboxes

**Migration `0024_domains_and_rotation`:**
- New table `domains`: `id`, `name` (unique), `active`, `spf`, `dkim`, `dmarc` (each: result + detail, JSONB), `checked_at`.
- `gmail_accounts`: `daily_limit` (nullable: blank uses the global one), `min_gap_seconds` (nullable), `warmup_started_at`, `domain_id`.
- New table `campaign_mailboxes`: `campaign_id`, `account_id` (rotation pool), unique pair.

**Work:**
1. **Domains page.**
   - SPF, DKIM and DMARC are looked up over DNS with the existing resolver. DKIM selectors are tried from a list (`google`, `default`, `selector1/2`, `hostingermail1/2`, ...) plus one you can type in.
   - Active/paused per domain. Pausing a domain holds its mailboxes.
2. **Mailboxes page**, one row per mailbox:
   - status, warm-up stage, daily limit, sent today (first emails + follow-ups), bounce rate (7 and 30 days), last error, last success
   - actions: pause / resume / reconnect
3. **Per-mailbox limits and warm-up.** The global numbers stay as the default.
4. **Rotation, opt-in per campaign.** Pick several mailboxes. A *new* recipient gets the least used healthy mailbox when the first email is sent, and that assignment never changes. Follow-ups follow the recipient (Phase 1 rule).
5. **Auto-pause a mailbox** when its bounce rate goes past the threshold (default 5% over its last 50 emails), with the reason shown.

**Tests:**
- rotation picks the least used healthy mailbox and never reassigns
- rotation skips paused and needs-reconnect mailboxes
- per-mailbox limit counts follow-ups
- bounce auto-pause
- domain check parsing (mocked DNS)

## Phase 3: simple UI

1. **Sidebar:** Today, Campaigns, Inbox, Contacts, Settings. Freelance and LinkedIn move under a small "More" group, so nothing is lost.
2. **Today:**
   - sending errors and unhealthy mailboxes
   - human replies waiting for you
   - follow-ups due today
   - mailbox health
   - lead reminders due
3. **Jobs vs Clients.** Migration `0025_campaign_audience` adds `outreach_campaigns.audience` (`clients` | `jobs`). Existing campaigns are set from their data: a campaign that attaches a CV becomes `jobs`, the rest `clients`. Every list gets a Jobs / Clients filter.
4. **Inbox** merges Replies and Leads.
   - Stages: Interested, Later, Not interested, Proposal sent, Won, Lost.
   - Existing values are mapped: `new` → shown as "Needs reply", `meeting` → Interested, `proposal` → Proposal sent. The mapping is done in code; old values stay readable.
   - Reminders stay as they are.
5. **New campaign in 3 steps:** Audience → Message → Schedule.
   - Advanced options are collapsed.
   - A preview of a real recipient's email.
   - A final summary before **Start**: who, how many, from which mailbox(es), when, follow-ups.
6. **Settings tabs:** Accounts (mailboxes, domains), Limits, AI (assistant, models), Templates.
7. Every screen gets loading, empty and error states, and is checked at 375 px.

## Phase 4: campaign quality

1. **Import report** before anything is saved: duplicates (in the file and across campaigns), invalid addresses, missing variables per row, already contacted (by any mailbox), on Do not contact.
2. **Spam-risk warnings:**
   - no opt-out line in a cold campaign
   - an attachment on the first cold email
   - more than 2 links
   - a link shortener
   - all-caps subject
   - an image-only body
3. **Analytics** per campaign, mailbox and domain: sent, human replies, auto-replies, bounces, opt-outs, reply rate. Built from `outreach_messages`, so the counts are exact.

## Done means

- Tests cover: same-mailbox follow-up, no duplicate send, hold on a failed reply check, limits including follow-ups, rotation, opt-out suppression.
- `pytest`, `pnpm lint`, `pnpm build` and the CI workflow all pass.

## Decisions I need from you

1. **Google OAuth publishing status.** Is the consent screen in Testing? If so, publishing it to Production is the real fix for the 7-day expiry. With only `gmail.send` + `gmail.readonly` you will see an "unverified app" warning; for your own accounts that is fine.
2. **Disconnect.** OK to change "disconnect" so it keeps the mailbox row (follow-ups wait) and add a separate "Delete mailbox"?
3. **"No" replies to Do not contact.** Permanent, as written in the brief, or a cool-off (for example 180 days)?
4. **Lead stages.** OK with the mapping in Phase 3 (Meeting folds into Interested)?
5. **Dry-run default.** `dry_run` everywhere except on Render, as proposed?
6. **Order.** Phase 0 → 1 → 2 → 3 → 4 as above? Phase 3 is the largest, about the size of Phases 1 and 2 together.
7. **AI daily limits.** Are the defaults in Phase 0 step 4 right? Lower them if bidding often runs short.
