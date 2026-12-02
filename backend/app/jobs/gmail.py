"""Sending from the user's own Gmail through the Gmail API, authorised with OAuth.

The refresh token is the only secret kept; it is stored encrypted with a key derived from SECRET_KEY.
"""

import base64
import hashlib
import html
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr
from urllib.parse import urlencode

import httpx
import jwt
from cryptography.fernet import Fernet, InvalidToken

from app.models import utcnow

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
# send: to send applications. readonly: to see replies and bounces in the threads it started.
SCOPES = ["https://www.googleapis.com/auth/gmail.send", "https://www.googleapis.com/auth/gmail.readonly"]
STATE_TTL = timedelta(minutes=10)


class GmailError(Exception):
    def __init__(self, message: str, status_code: int | None = None, outcome_unknown: bool = False, unreachable: bool = False):
        super().__init__(message)
        self.status_code = status_code
        # True when the mail server could not be reached at all. Nothing was sent, and every other email would fail the same way.
        self.unreachable = unreachable
        # True when the request may have reached Gmail, so sending again could deliver the email twice.
        self.outcome_unknown = outcome_unknown


@dataclass
class Attachment:
    filename: str
    content_type: str
    data: bytes


@dataclass
class Incoming:
    """One message of a conversation as read from a mailbox, whoever wrote it."""

    id: str  # the mailbox's own id
    thread_id: str
    rfc_id: str  # its Message-ID header
    references: str  # its References header
    sender: str  # the address it came from, lowercase
    subject: str
    date: datetime
    body: str  # plain text, quoted conversation included
    auto: bool = False  # out-of-office and other automatic mail


@dataclass
class Answer:
    """Mail that came back from someone who was written to."""

    sender: str  # the address it came from, lowercase
    auto: bool  # written by a machine: an out-of-office or an "we received your message"


def pick_answer(messages: list[dict[str, str]], address: str, domain: str = "") -> Answer | None:
    """The answer among messages given as lowercase header names, a person's before a machine's. Bounces are not answers.

    With `domain`, anyone writing from it counts too: companies often answer from a colleague or a help desk. Newsletters
    from such another address are treated as automatic.
    """
    automatic = None
    for headers in messages:
        sender = parseaddr(headers.get("from", ""))[1].lower()
        if "mailer-daemon" in sender or "postmaster" in sender:
            continue
        auto = headers.get("auto-submitted", "no").strip().lower() not in ("", "no")
        if domain and sender != address.lower():
            if sender.rpartition("@")[2] != domain:
                continue
            auto = auto or "list-unsubscribe" in headers or headers.get("precedence", "").strip().lower() in ("bulk", "list", "junk")
        if not auto:
            return Answer(sender, False)
        automatic = automatic or Answer(sender, True)
    return automatic


AUTO_SUBJECT = re.compile(r"^\s*(automatic reply|auto[- ]?reply|autoreply|out of office|undeliverable|delivery status)", re.I)


def is_automatic(headers: dict[str, str], subject: str) -> bool:
    """Whether a message was written by a machine: out-of-office replies, mailing-list and bounce mail."""
    if headers.get("auto-submitted", "no").strip().lower() not in ("", "no"):
        return True
    if headers.get("precedence", "").strip().lower() in ("bulk", "junk", "auto_reply", "auto-reply"):
        return True
    if headers.get("x-autoreply") or headers.get("x-autorespond"):
        return True
    return bool(AUTO_SUBJECT.match(subject))


def html_to_text(markup: str) -> str:
    """Readable text from an HTML email, without the quoted conversation Gmail and Outlook put under a reply."""
    markup = re.sub(r"(?is)<div[^>]+class=[\"']?gmail_quote.*", "", markup)
    markup = re.sub(r"(?is)<blockquote.*?</blockquote>", "", markup)
    markup = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", "", markup)
    markup = re.sub(r"(?i)<br\s*/?>|</(p|div|li|tr|h[1-6])>", "\n", markup)
    text = html.unescape(re.sub(r"<[^>]+>", "", markup))
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t\xa0]+", " ", text)).strip()


def _gmail_text(part: dict, found: dict[str, list[str]]) -> None:
    if part.get("filename"):
        return  # an attachment
    for child in part.get("parts") or []:
        _gmail_text(child, found)
    mime = part.get("mimeType", "")
    data = (part.get("body") or {}).get("data")
    if not data or mime not in ("text/plain", "text/html"):
        return
    charset = "utf-8"
    for header in part.get("headers") or []:
        if header.get("name", "").lower() == "content-type":
            match = re.search(r"charset=\"?([\w-]+)", header.get("value", ""), re.I)
            charset = match.group(1) if match else charset
    try:
        raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
        try:
            text = raw.decode(charset, errors="replace")
        except LookupError:
            text = raw.decode("utf-8", errors="replace")
    except ValueError:
        return
    found.setdefault(mime, []).append(text)


def parse_gmail_message(message: dict) -> Incoming:
    """Gmail API message (format=full) as an Incoming."""
    payload = message.get("payload") or {}
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
    subject = headers.get("subject", "")
    found: dict[str, list[str]] = {}
    _gmail_text(payload, found)
    body = "\n".join(found.get("text/plain", [])).strip() or html_to_text("\n".join(found.get("text/html", [])))
    stamp = message.get("internalDate")
    try:
        date = datetime.fromtimestamp(int(stamp) / 1000, timezone.utc) if stamp else utcnow()
    except (TypeError, ValueError, OverflowError):
        date = utcnow()
    return Incoming(
        id=message.get("id", ""),
        thread_id=message.get("threadId", ""),
        rfc_id=headers.get("message-id", "").strip(),
        references=headers.get("references", "").strip(),
        sender=parseaddr(headers.get("from", ""))[1].lower(),
        subject=subject.strip(),
        date=date,
        body=body,
        auto=is_automatic(headers, subject),
    )


def _fernet(secret_key: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(f"gmail-token:{secret_key}".encode()).digest()))


def encrypt(value: str, secret_key: str) -> str:
    return _fernet(secret_key).encrypt(value.encode()).decode()


def decrypt(value: str, secret_key: str) -> str:
    try:
        return _fernet(secret_key).decrypt(value.encode()).decode()
    except InvalidToken:
        raise GmailError("The saved Gmail connection cannot be read (SECRET_KEY changed?). Connect Gmail again.") from None


def make_state(secret_key: str) -> str:
    """Signed, short-lived value that ties Google's callback to a request started from the dashboard."""
    return jwt.encode({"purpose": "gmail", "exp": utcnow() + STATE_TTL}, secret_key, algorithm="HS256")


def check_state(state: str, secret_key: str) -> bool:
    try:
        return jwt.decode(state, secret_key, algorithms=["HS256"]).get("purpose") == "gmail"
    except jwt.PyJWTError:
        return False


def build_message(
    *,
    sender_email: str,
    sender_name: str,
    to: str,
    cc: list[str],
    subject: str,
    body: str,
    attachment: Attachment | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> EmailMessage:
    """A plain-text email: no HTML, no tracking, the way a person writes one."""
    message = EmailMessage()
    message["From"] = formataddr((sender_name, sender_email)) if sender_name else sender_email
    message["To"] = to
    if cc:
        message["Cc"] = ", ".join(cc)
    message["Subject"] = subject
    if in_reply_to:
        # With the same subject and threadId on send, this keeps a follow-up in the original conversation.
        message["In-Reply-To"] = in_reply_to
        message["References"] = references or in_reply_to
    message["Message-ID"] = make_msgid(domain=sender_email.rsplit("@", 1)[-1])
    message.set_content(body)
    if attachment:
        maintype, _, subtype = attachment.content_type.partition("/")
        message.add_attachment(
            attachment.data, maintype=maintype or "application", subtype=subtype or "octet-stream", filename=attachment.filename
        )
    return message


class GmailClient:
    def __init__(self, client_id: str, client_secret: str, redirect_uri: str, transport: httpx.AsyncBaseTransport | None = None):
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self._http = httpx.AsyncClient(timeout=30, transport=transport)
        self._access: dict[str, tuple[str, float]] = {}  # refresh token -> (access token, expiry timestamp)

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret and self.redirect_uri)

    async def close(self) -> None:
        await self._http.aclose()

    def auth_url(self, state: str) -> str:
        params = {
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            # offline + consent: Google returns a refresh token every time, so reconnecting always works.
            # select_account: always ask which Google account, so a second address can be connected.
            "access_type": "offline",
            "prompt": "select_account consent",
            "include_granted_scopes": "true",
            "state": state,
        }
        return f"{AUTH_URL}?{urlencode(params)}"

    async def _json(self, res: httpx.Response) -> dict:
        try:
            body = res.json()
        except ValueError:
            body = {}
        if res.status_code >= 400:
            error = body.get("error")
            message = (error.get("message") if isinstance(error, dict) else body.get("error_description") or error) or res.text[:200]
            raise GmailError(f"Google error {res.status_code}: {message}", res.status_code)
        return body

    async def exchange_code(self, code: str) -> dict:
        """Returns Google's token response, including refresh_token."""
        try:
            res = await self._http.post(
                TOKEN_URL,
                data={
                    "code": code,
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "redirect_uri": self.redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
        except httpx.HTTPError as e:
            raise GmailError(f"Could not reach Google: {e!r}") from e
        tokens = await self._json(res)
        if not tokens.get("refresh_token"):
            raise GmailError("Google did not return a refresh token. Remove the app's access in your Google account and connect again.")
        return tokens

    async def access_token(self, refresh_token: str) -> str:
        cached = self._access.get(refresh_token)
        if cached and cached[1] > utcnow().timestamp() + 60:
            return cached[0]
        try:
            res = await self._http.post(
                TOKEN_URL,
                data={
                    "refresh_token": refresh_token,
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "grant_type": "refresh_token",
                },
            )
        except httpx.HTTPError as e:
            raise GmailError(f"Could not reach Google: {e!r}") from e
        if res.status_code in (400, 401):
            raise GmailError("Gmail access was revoked or has expired. Connect Gmail again.", res.status_code)
        tokens = await self._json(res)
        self._access[refresh_token] = (tokens["access_token"], utcnow().timestamp() + int(tokens.get("expires_in", 3600)))
        return tokens["access_token"]

    async def profile_email(self, access_token: str) -> str:
        res = await self._http.get(f"{API}/profile", headers={"Authorization": f"Bearer {access_token}"})
        return (await self._json(res))["emailAddress"]

    async def send(self, refresh_token: str, message: EmailMessage, thread_id: str | None = None) -> dict:
        """Send the message. Returns {'id': ..., 'threadId': ...}."""
        token = await self.access_token(refresh_token)
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        try:
            res = await self._http.post(f"{API}/messages/send", headers={"Authorization": f"Bearer {token}"}, json={"raw": raw, **({"threadId": thread_id} if thread_id else {})})
        except httpx.HTTPError as e:
            # The request may or may not have reached Gmail; never retry blindly.
            raise GmailError(f"Outcome unknown, check Gmail's Sent folder before retrying: {e!r}", outcome_unknown=True) from e
        return await self._json(res)

    async def thread(self, refresh_token: str, thread_id: str) -> list[dict]:
        """The messages of a thread with their From and Auto-Submitted headers only; [] when it was deleted."""
        token = await self.access_token(refresh_token)
        try:
            res = await self._http.get(
                f"{API}/threads/{thread_id}",
                headers={"Authorization": f"Bearer {token}"},
                params=[("format", "metadata"), ("metadataHeaders", "From"), ("metadataHeaders", "Auto-Submitted")],
            )
        except httpx.HTTPError as e:
            raise GmailError(f"Could not reach Google: {e!r}") from e
        if res.status_code == 404:
            return []
        return (await self._json(res)).get("messages", [])

    async def answer_from(self, refresh_token: str, address: str, since: datetime, domain: str = "") -> Answer | None:
        """What `address` (or anyone at `domain`) wrote to this mailbox after `since`, in any conversation, or None.

        Catches answers that start a new thread or come from a forwarded conversation, which the thread alone misses.
        Spam is searched too: an answer that landed there is still an answer.
        """
        token = await self.access_token(refresh_token)
        headers = {"Authorization": f"Bearer {token}"}
        query = f"from:{domain or address} after:{int(since.timestamp())}"
        wanted = ("From", "Auto-Submitted", "Precedence", "List-Unsubscribe")
        found: list[dict[str, str]] = []
        try:
            res = await self._http.get(f"{API}/messages", headers=headers, params={"q": query, "maxResults": 25, "includeSpamTrash": "true"})
            for item in (await self._json(res)).get("messages", []):
                res = await self._http.get(
                    f"{API}/messages/{item['id']}",
                    headers=headers,
                    params=[("format", "metadata"), *(("metadataHeaders", name) for name in wanted)],
                )
                message = await self._json(res)
                found.append({h["name"].lower(): h["value"] for h in message.get("payload", {}).get("headers", [])})
        except httpx.HTTPError as e:
            raise GmailError(f"Could not reach Google: {e!r}") from e
        return pick_answer(found, address, domain)

    async def incoming(self, refresh_token: str, thread_id: str, address: str, since: datetime) -> list[Incoming]:
        """Every message of the thread, plus anything `address` wrote since `since` in other conversations, oldest first."""
        token = await self.access_token(refresh_token)
        headers = {"Authorization": f"Bearer {token}"}
        found: dict[str, dict] = {}
        try:
            res = await self._http.get(f"{API}/threads/{thread_id}", headers=headers, params={"format": "full"})
            if res.status_code != 404:
                for message in (await self._json(res)).get("messages", []):
                    found[message["id"]] = message
            query = f"from:{address} after:{int(since.timestamp())}"
            res = await self._http.get(f"{API}/messages", headers=headers, params={"q": query, "maxResults": 10})
            for item in (await self._json(res)).get("messages", []):
                if item["id"] in found:
                    continue
                res = await self._http.get(f"{API}/messages/{item['id']}", headers=headers, params={"format": "full"})
                found[item["id"]] = await self._json(res)
        except httpx.HTTPError as e:
            raise GmailError(f"Could not reach Google: {e!r}") from e
        return sorted((parse_gmail_message(m) for m in found.values()), key=lambda m: m.date)

    async def send_as(self, refresh_token: str) -> list[dict]:
        """The addresses this Gmail may send as: [{'email', 'name', 'primary', 'verified'}]."""
        token = await self.access_token(refresh_token)
        try:
            res = await self._http.get(f"{API}/settings/sendAs", headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError as e:
            raise GmailError(f"Could not reach Google: {e!r}") from e
        return [
            {
                "email": item["sendAsEmail"].lower(),
                "name": item.get("displayName", ""),
                "primary": bool(item.get("isPrimary")),
                # Gmail replaces the From address of anything sent as an address that is not verified.
                "verified": item.get("verificationStatus", "accepted") == "accepted",
            }
            for item in (await self._json(res)).get("sendAs", [])
        ]

    async def revoke(self, refresh_token: str) -> None:
        try:
            await self._http.post(REVOKE_URL, data={"token": refresh_token})
        except httpx.HTTPError:
            pass  # disconnecting locally matters more than telling Google
