"""One-off: send adnan@codevryn.tech over Titan's own SMTP instead of the Brevo relay (Brevo refused to activate the account).

Titan uses the same mailbox login for SMTP and IMAP, so the IMAP password already saved is reused. Nothing is printed
about the password. The login is tested first; the account is changed only if it works.

    python -m scripts.switch_to_titan_smtp           # test only
    python -m scripts.switch_to_titan_smtp --apply   # test, then switch
"""

import asyncio
import smtplib
import ssl
import sys

from sqlalchemy import select

from app.config import get_env
from app.db import SessionLocal
from app.jobs import gmail as gmail_lib
from app.jobs.models import GmailAccount

EMAIL = "adnan@codevryn.tech"
HOST, PORT = "smtp.titan.email", 465


async def main(apply: bool) -> None:
    key = get_env().secret_key
    async with SessionLocal() as session:
        account = await session.scalar(select(GmailAccount).where(GmailAccount.email == EMAIL))
        if account is None or not account.imap_password:
            print("No saved mailbox password for", EMAIL, "- enter it in Email Settings instead.")
            return
        password = gmail_lib.decrypt(account.imap_password, key)
        try:
            with smtplib.SMTP_SSL(HOST, PORT, context=ssl.create_default_context(), timeout=30) as smtp:
                smtp.login(EMAIL, password)
        except Exception as e:  # noqa: BLE001 - report any failure, never the password
            print(f"Titan SMTP login FAILED: {type(e).__name__}: {e}")
            return
        print("Titan SMTP login works.")
        if not apply:
            print("Test only: nothing changed. Run again with --apply.")
            return
        account.smtp_host, account.smtp_port, account.smtp_secure = HOST, PORT, True
        account.smtp_user = EMAIL
        account.smtp_password = gmail_lib.encrypt(password, key)
        account.imap_user = ""  # same login as SMTP now
        account.imap_password = ""
        await session.commit()
        print("Switched", EMAIL, "to", HOST, PORT)


if __name__ == "__main__":
    asyncio.run(main("--apply" in sys.argv))
