"""One way to send and to look for answers, whether the account is a Gmail (API) or any other mailbox (SMTP and IMAP).

The rest of the app asks an account for a `Mailbox` and never needs to know which kind it is.

SMTP has no threads. The Message-ID of the first email stands in for the thread id: follow-ups reply to it, and
answers are found through the headers (References, In-Reply-To) or by sender, in the IMAP inbox.
"""

import asyncio
import imaplib
import smtplib
import socket
import ssl
from dataclasses import dataclass
from datetime import datetime, timezone
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import parseaddr

from app.config import get_env
from app.jobs import gmail as gmail_lib
from app.jobs.gmail import Answer, GmailError, Incoming, html_to_text, is_automatic, pick_answer
from app.jobs.models import GmailAccount

TIMEOUT = 30
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
HEADERS = "FROM AUTO-SUBMITTED PRECEDENCE LIST-UNSUBSCRIBE"
DRY_RUN = "Dry run: nothing was sent. Email is only sent by the live server on Render."


class Mailbox:
    async def send(self, message: EmailMessage, thread_id: str | None = None) -> dict:
        """Send. Returns {'id': ..., 'threadId': ...}."""
        raise NotImplementedError

    async def thread(self, thread_id: str) -> list[dict]:
        """The other messages of a conversation, with their From and Auto-Submitted headers, as Gmail returns them."""
        raise NotImplementedError

    async def answer_from(self, address: str, since: datetime, domain: str = "") -> Answer | None:
        """What `address` (or anyone at `domain`) wrote to this mailbox after `since`, in any conversation, or None."""
        raise NotImplementedError

    async def answered_by(self, address: str, since: datetime) -> bool:
        """Whether a person at `address` wrote to this mailbox after `since` (automatic mail does not count)."""
        found = await self.answer_from(address, since)
        return found is not None and not found.auto

    async def incoming(self, thread_id: str, address: str, since: datetime) -> list[Incoming]:
        """The messages of a conversation with their text, oldest first: what `address` wrote in it or after `since`.

        Gmail also returns what the account itself wrote in the thread. Other mailboxes only show their inbox."""
        raise NotImplementedError


class GmailMailbox(Mailbox):
    def __init__(self, client: gmail_lib.GmailClient, refresh_token: str):
        self.client, self.refresh = client, refresh_token

    async def send(self, message, thread_id=None):
        if not get_env().mail_live:
            raise GmailError(DRY_RUN)
        return await self.client.send(self.refresh, message, thread_id=thread_id)

    async def thread(self, thread_id):
        return await self.client.thread(self.refresh, thread_id)

    async def answer_from(self, address, since, domain=""):
        return await self.client.answer_from(self.refresh, address, since, domain)

    async def incoming(self, thread_id, address, since):
        return await self.client.incoming(self.refresh, thread_id, address, since)


@dataclass
class SmtpSettings:
    host: str
    port: int
    secure: bool  # True: TLS from the start (port 465). False: STARTTLS (port 587)
    user: str
    password: str
    imap_host: str
    imap_port: int
    imap_user: str = ""  # blank: the SMTP login
    imap_password: str = ""


def connect(host: str, port: int, timeout: float) -> socket.socket:
    """Open a connection, trying IPv4 addresses before IPv6, and say what happened with each address if all fail.

    Many hosts (Render, for one) have no IPv6 route, and Python only reports the last address it tried: a plain
    "Network is unreachable" then hides that the IPv4 address timed out or was refused.
    """
    errors = []
    for family, kind, proto, _, address in sorted(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM), key=lambda i: i[0] != socket.AF_INET):
        sock = socket.socket(family, kind, proto)
        sock.settimeout(timeout)
        try:
            sock.connect(address)
            return sock
        except OSError as e:
            sock.close()
            errors.append(f"{'IPv4' if family == socket.AF_INET else 'IPv6'} {address[0]}: {e.strerror or e!r}")
    raise OSError("; ".join(errors) or "no address found")


class _Smtp(smtplib.SMTP):
    def _get_socket(self, host, port, timeout):
        return connect(host, port, timeout)


class _SmtpSsl(smtplib.SMTP_SSL):
    def _get_socket(self, host, port, timeout):
        return self.context.wrap_socket(connect(host, port, timeout), server_hostname=self._host)


class _ImapSsl(imaplib.IMAP4_SSL):
    def _create_socket(self, timeout):
        return self.ssl_context.wrap_socket(connect(self.host, self.port, timeout), server_hostname=self.host)


class SmtpDriver:
    """The sockets behind SMTP and IMAP. Tests replace the three classes with fakes."""

    smtp_ssl = _SmtpSsl
    smtp_plain = _Smtp
    imap_ssl = _ImapSsl

    def smtp(self, s: SmtpSettings):
        context = ssl.create_default_context()
        if s.secure:
            return self.smtp_ssl(s.host, s.port, timeout=TIMEOUT, context=context)
        conn = self.smtp_plain(s.host, s.port, timeout=TIMEOUT)
        conn.ehlo()
        conn.starttls(context=context)
        conn.ehlo()
        return conn

    def imap(self, s: SmtpSettings):
        conn = self.imap_ssl(s.imap_host, s.imap_port, timeout=TIMEOUT, ssl_context=ssl.create_default_context())
        conn.login(s.imap_user or s.user, s.imap_password or s.password)
        return conn


def _imap_date(when: datetime) -> str:
    when = when.astimezone(timezone.utc)
    return f"{when.day:02d}-{MONTHS[when.month - 1]}-{when.year}"


def _headers(raw: bytes) -> dict[str, str]:
    parsed = message_from_bytes(raw)
    return {k.lower(): str(v) for k, v in parsed.items()}


def _incoming_from_imap(uid: str, part: tuple, thread_id: str) -> Incoming:
    """An IMAP FETCH answer (INTERNALDATE and the message itself) as an Incoming."""
    stamp = imaplib.Internaldate2tuple(part[0])
    arrived = datetime(*stamp[:6], tzinfo=timezone.utc) if stamp else datetime.now(timezone.utc)
    parsed = message_from_bytes(part[1], policy=policy.default)
    headers = {k.lower(): str(v) for k, v in parsed.items()}
    body = ""
    chosen = parsed.get_body(preferencelist=("plain", "html"))
    if chosen is not None:
        content = chosen.get_content()
        body = html_to_text(content) if chosen.get_content_subtype() == "html" else content.strip()
    subject = " ".join(headers.get("subject", "").split())
    return Incoming(
        id=f"imap-{uid}",
        thread_id=thread_id,
        rfc_id=headers.get("message-id", "").strip(),
        references=" ".join(headers.get("references", "").split()),
        sender=parseaddr(headers.get("from", ""))[1].lower(),
        subject=subject,
        date=arrived,
        body=body,
        auto=is_automatic(headers, subject),
    )


class SmtpMailbox(Mailbox):
    def __init__(self, driver: SmtpDriver, settings: SmtpSettings):
        self.driver, self.s = driver, settings

    # --- sending ---

    def _send(self, message: EmailMessage) -> None:
        s = self.s
        try:
            conn = self.driver.smtp(s)
        except (OSError, smtplib.SMTPException) as e:
            raise GmailError(f"Could not reach {s.host}:{s.port}: {e!r}", unreachable=True) from e  # nothing was sent
        try:
            try:
                conn.login(s.user, s.password)
            except smtplib.SMTPAuthenticationError as e:
                raise GmailError(f"{s.user}: the mailbox refused the login ({e.smtp_code}). Check the password in Email settings.", 401) from e
            except (OSError, smtplib.SMTPException) as e:
                raise GmailError(f"Could not log in to {s.host}: {e!r}", unreachable=True) from e
            try:
                conn.send_message(message)
            except smtplib.SMTPRecipientsRefused as e:
                reasons = "; ".join(f"{r}: {code} {msg.decode(errors='replace') if isinstance(msg, bytes) else msg}" for r, (code, msg) in e.recipients.items())
                raise GmailError(f"The mail server refused the recipient. {reasons}", 400) from e
            except smtplib.SMTPResponseException as e:
                text = e.smtp_error.decode(errors="replace") if isinstance(e.smtp_error, bytes) else str(e.smtp_error)
                # 4xx is the server slowing us down (limits, greylisting); 5xx is a refusal that will not change.
                raise GmailError(f"The mail server answered {e.smtp_code}: {text}", 429 if 400 <= e.smtp_code < 500 else 400) from e
            except Exception as e:
                # The connection broke after the message may have been handed over: never send it again blindly.
                raise GmailError(f"Outcome unknown, check the Sent folder before retrying: {e!r}", outcome_unknown=True) from e
        finally:
            try:
                conn.quit()
            except Exception:
                pass

    async def send(self, message, thread_id=None):
        if not get_env().mail_live:
            raise GmailError(DRY_RUN)
        await asyncio.to_thread(self._send, message)
        message_id = str(message["Message-ID"])
        return {"id": message_id, "threadId": thread_id or message_id}

    # --- looking for answers ---

    def _search(self, *criteria: str, since: datetime | None = None) -> list[dict]:
        """Messages in the inbox matching IMAP search criteria: {'headers': {...}, 'date': datetime}."""
        try:
            conn = self.driver.imap(self.s)
        except (OSError, imaplib.IMAP4.error) as e:
            raise GmailError(f"Could not read the inbox of {self.s.user}: {e!r}") from e
        try:
            conn.select("INBOX", readonly=True)
            kind, data = conn.uid("SEARCH", None, *criteria)
            if kind != "OK" or not data or not data[0]:
                return []
            found = []
            for uid in data[0].split()[-50:]:
                kind, parts = conn.uid("FETCH", uid, f"(INTERNALDATE BODY.PEEK[HEADER.FIELDS ({HEADERS})])")
                if kind != "OK":
                    continue
                for part in parts:
                    if not isinstance(part, tuple):
                        continue
                    stamp = imaplib.Internaldate2tuple(part[0])
                    arrived = datetime(*stamp[:6], tzinfo=timezone.utc) if stamp else None
                    found.append({"id": f"imap-{uid.decode()}", "headers": _headers(part[1]), "date": arrived})
            return found
        except imaplib.IMAP4.error as e:
            raise GmailError(f"Could not search the inbox of {self.s.user}: {e!r}") from e
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    def _read(self, *criteria: str, since: datetime | None = None, thread_id: str = "") -> list[Incoming]:
        """The newest inbox messages matching the IMAP criteria, with their text."""
        try:
            conn = self.driver.imap(self.s)
        except (OSError, imaplib.IMAP4.error) as e:
            raise GmailError(f"Could not read the inbox of {self.s.user}: {e!r}") from e
        try:
            conn.select("INBOX", readonly=True)
            kind, data = conn.uid("SEARCH", None, *criteria)
            if kind != "OK" or not data or not data[0]:
                return []
            found = []
            for uid in data[0].split()[-20:]:
                kind, parts = conn.uid("FETCH", uid, "(INTERNALDATE BODY.PEEK[]<0.300000>)")
                if kind != "OK":
                    continue
                for part in parts:
                    if not isinstance(part, tuple):
                        continue
                    try:
                        found.append(_incoming_from_imap(uid.decode(), part, thread_id))
                    except Exception:  # one unreadable message must not hide the others
                        continue
            return [m for m in found if since is None or m.date >= since]
        except imaplib.IMAP4.error as e:
            raise GmailError(f"Could not search the inbox of {self.s.user}: {e!r}") from e
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    def _incoming(self, thread_id: str, address: str, since: datetime) -> list[Incoming]:
        quoted = '"' + thread_id.replace('"', "") + '"'
        in_thread = self._read("OR", "HEADER", "References", quoted, "HEADER", "In-Reply-To", quoted, thread_id=thread_id)
        by_sender = self._read("FROM", '"' + address.replace('"', "") + '"', "SINCE", _imap_date(since), since=since, thread_id=thread_id)
        merged: dict[str, Incoming] = {}
        for message in in_thread + by_sender:
            merged.setdefault(message.rfc_id or message.id, message)
        return sorted(merged.values(), key=lambda m: m.date)

    async def incoming(self, thread_id, address, since):
        return await asyncio.to_thread(self._incoming, thread_id, address, since)

    @staticmethod
    def _as_message(found: dict) -> dict:
        return {"id": found["id"], "payload": {"headers": [{"name": k, "value": v} for k, v in found["headers"].items()]}}

    def _thread(self, thread_id: str) -> list[dict]:
        quoted = '"' + thread_id.replace('"', "") + '"'
        replies = self._search("OR", "HEADER", "References", quoted, "HEADER", "In-Reply-To", quoted)
        # A bounce does not reply in the thread, but it quotes the original message, Message-ID included.
        bounces = self._search("TEXT", quoted, "OR", "FROM", '"mailer-daemon"', "FROM", '"postmaster"')
        return [self._as_message(m) for m in replies + bounces]

    async def thread(self, thread_id):
        return await asyncio.to_thread(self._thread, thread_id)

    def _answer_from(self, address: str, since: datetime, domain: str) -> Answer | None:
        wanted = f"@{domain}" if domain else address
        found = self._search("FROM", '"' + wanted.replace('"', "") + '"', "SINCE", _imap_date(since))
        # SINCE works in whole days: something from earlier that day is not an answer
        return pick_answer([m["headers"] for m in found if m["date"] is None or m["date"] >= since], address, domain)

    async def answer_from(self, address, since, domain=""):
        return await asyncio.to_thread(self._answer_from, address, since, domain)

    # --- checking the settings before they are saved ---

    def check(self) -> None:
        """Log in to SMTP and to IMAP. Raises GmailError saying which one failed."""
        s = self.s
        try:
            conn = self.driver.smtp(s)
        except (OSError, smtplib.SMTPException) as e:
            raise GmailError(f"Could not reach the SMTP server {s.host}:{s.port}: {e!r}") from e
        try:
            conn.login(s.user, s.password)
        except smtplib.SMTPAuthenticationError as e:
            raise GmailError(f"SMTP login refused ({e.smtp_code}). Check the mailbox email and password.", 401) from e
        except (OSError, smtplib.SMTPException) as e:
            raise GmailError(f"SMTP login failed: {e!r}") from e
        finally:
            try:
                conn.quit()
            except Exception:
                pass
        try:
            self.driver.imap(s).logout()
        except imaplib.IMAP4.error as e:
            raise GmailError(f"IMAP login refused ({s.imap_host}). Replies cannot be read without it: {e}") from e
        except OSError as e:
            raise GmailError(f"Could not reach the IMAP server {s.imap_host}:{s.imap_port}: {e!r}") from e


def smtp_settings(account: GmailAccount) -> SmtpSettings:
    return SmtpSettings(
        host=account.smtp_host,
        port=account.smtp_port,
        secure=account.smtp_secure,
        user=account.smtp_user or account.email,
        password=gmail_lib.decrypt(account.smtp_password, get_env().secret_key),
        imap_host=account.imap_host,
        imap_port=account.imap_port,
        imap_user=account.imap_user,
        imap_password=gmail_lib.decrypt(account.imap_password, get_env().secret_key) if account.imap_password else "",
    )


def open_mailbox(js, account: GmailAccount) -> Mailbox:
    """The mailbox of an account. Raises GmailError when the saved secret can no longer be read."""
    if account.kind == "smtp":
        return SmtpMailbox(js.smtp, smtp_settings(account))
    owner = getattr(account, "gmail_owner", None) or account  # an alias sends through its Gmail (see accounts.with_parents)
    if account.kind == "alias" and owner is account:
        raise GmailError(f"The Gmail behind {account.email} is no longer connected.")
    return GmailMailbox(js.gmail, gmail_lib.decrypt(owner.refresh_token, get_env().secret_key))
