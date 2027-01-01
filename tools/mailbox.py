"""Sends and reads email through an ordinary mailbox (SMTP and IMAP), Google Workspace by default.

Reading never marks, moves or deletes anything, so the mailbox still works normally for a person.
"""

import imaplib
import logging
import re
import smtplib
import ssl
from dataclasses import dataclass, field
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import formataddr, localtime, make_msgid, parseaddr

from bs4 import BeautifulSoup

from core.secrets import MissingSecret, get_secret

log = logging.getLogger(__name__)
SMTP_HOST, IMAP_HOST = "smtp.gmail.com", "imap.gmail.com"
MAX_BYTES = 500_000
MAX_CHARS = 5000
TIMEOUT = 30


class MailboxError(RuntimeError):
    """The email was definitely not sent, or the inbox could not be read."""


class AddressRefused(RuntimeError):
    """The recipient's address was permanently refused, so trying again won't help."""


class SendUnclear(RuntimeError):
    """The connection dropped while sending, so the email may or may not have gone."""


@dataclass
class Incoming:
    cursor: str  # save this once the email has been dealt with
    email_id: str
    refers_to: list[str]  # Message-IDs, the email being answered first
    sender: str
    subject: str
    text: str
    bulk: bool = False  # a newsletter or mailing list
    automatic: bool = False
    bounce: bool = False


@dataclass
class Mailbox:
    address: str
    password: str = field(repr=False)
    sender_name: str = ""

    @classmethod
    def from_secrets(cls, name: str, sender_name: str) -> "Mailbox | None":
        try:
            address, password = get_secret(f"{name}_email_address"), get_secret(f"{name}_email_password")
        except MissingSecret:
            return None
        # Google always refuses an ordinary password here, and repeated failures can lock the account.
        if not re.fullmatch(r"[a-z]{16}", password.replace(" ", "")):
            log.warning("Not using the %s mailbox: its password isn't a Google app password", name)
            return None
        return cls(address, password, sender_name)

    def new_id(self) -> str:
        return make_msgid(domain=self.address.split("@")[-1])

    def send(self, to: str, subject: str, body: str, email_id: str, thread: list[str]) -> None:
        email = EmailMessage(policy=policy.SMTP)
        email["From"] = formataddr((self.sender_name, self.address))
        email["To"] = to
        email["Subject"] = subject
        email["Date"] = localtime()  # missing dates look like spam
        email["Message-ID"] = email_id
        if thread:
            email["In-Reply-To"] = thread[-1]
            email["References"] = " ".join(thread)
        email.set_content(body)
        try:
            server = smtplib.SMTP_SSL(
                SMTP_HOST, timeout=TIMEOUT, context=ssl.create_default_context())  # Python's default checks nothing
        except OSError as error:
            raise MailboxError(f"Could not reach {SMTP_HOST}: {type(error).__name__}") from None
        try:
            try:
                server.login(self.address, self.password)
            except (OSError, smtplib.SMTPServerDisconnected) as error:
                if isinstance(error, smtplib.SMTPResponseException):
                    raise
                raise MailboxError(f"Could not sign in to {SMTP_HOST}: {type(error).__name__}") from None
            server.send_message(email)
        except smtplib.SMTPRecipientsRefused as error:
            codes = [code for code, _ in error.recipients.values()]
            if codes and all(code >= 500 for code in codes):
                raise AddressRefused(f"The address was refused ({codes[0]})") from None
            raise MailboxError("The address was refused for now") from None
        except smtplib.SMTPServerDisconnected:
            raise SendUnclear("The connection dropped while sending") from None
        except smtplib.SMTPException as error:
            # Only the type and code: some errors repeat the login details.
            raise MailboxError(f"Email refused: {type(error).__name__} {getattr(error, 'smtp_code', '')}") from None
        except OSError:
            raise SendUnclear("The connection dropped while sending") from None
        finally:
            server.close()

    def fetch(self, cursor: str) -> tuple[list[Incoming], str]:
        """New emails since `cursor`, oldest first. An empty cursor starts from now, not from old email."""
        try:
            server = imaplib.IMAP4_SSL(IMAP_HOST, timeout=TIMEOUT,
                                       ssl_context=ssl.create_default_context())
            try:
                server.login(self.address, self.password)
                _ok(server.select("INBOX", readonly=True))
                validity = _number(server.response("UIDVALIDITY"))
                saved_validity, _, last = cursor.partition(":")
                if saved_validity != str(validity):
                    upcoming = _number(server.response("UIDNEXT"))
                    return [], f"{validity}:{upcoming - 1}"
                found = _ok(server.uid("SEARCH", f"UID {int(last) + 1}:*"))
                # "n:*" always returns the newest email, even when it is older than n.
                uids = sorted(int(uid) for uid in (found[0] or b"").split() if int(uid) > int(last))
                emails = []
                for uid in uids:
                    parts = _ok(server.uid("FETCH", str(uid), f"(BODY.PEEK[]<0.{MAX_BYTES}>)"))
                    raw = next((part[1] for part in parts if isinstance(part, tuple)), None)
                    if raw is None:  # deleted since the search
                        continue
                    try:
                        emails.append(parse(raw, f"{validity}:{uid}"))
                    except Exception:  # one broken email must never block the rest
                        log.exception("Skipped email %d, which could not be read", uid)
                return emails, f"{validity}:{uids[-1] if uids else last}"
            finally:
                server.shutdown()
        except (imaplib.IMAP4.error, OSError, ValueError) as error:
            raise MailboxError(f"Could not read the inbox: {type(error).__name__}") from None


def _ok(response: tuple) -> list:
    status, data = response
    if status != "OK":
        raise imaplib.IMAP4.error(status)
    return data


def _number(response: tuple) -> int:
    return int(response[1][0])


def parse(raw: bytes, cursor: str) -> Incoming:
    email = message_from_bytes(raw, policy=policy.default)
    sender = parseaddr(str(email.get("From", "")))[1].lower()
    report = (email.get_content_type() == "multipart/report"
              or sender.split("@")[0] in ("mailer-daemon", "postmaster"))
    content = raw.decode("utf-8", "replace")
    # "Still trying" notices look like bounces, but the email may yet arrive.
    delayed = report and bool(re.search(r"^Action:\s*(delayed|relayed|delivered)", content, re.MULTILINE | re.IGNORECASE))
    # A bounce names the original email somewhere in its body rather than in its headers.
    ids = re.compile(r"<[^<>\s]+@[^<>\s]+>")
    refers_to = ids.findall(content) if report else (
        ids.findall(str(email.get("In-Reply-To", ""))) + ids.findall(str(email.get("References", "")))[::-1])
    auto = str(email.get("Auto-Submitted", "no")).lower()
    return Incoming(
        cursor=cursor,
        email_id=str(email.get("Message-ID", "")).strip() or f"<no-id-{cursor}>",
        refers_to=[] if delayed else list(dict.fromkeys(refers_to)),
        sender=sender,
        subject=str(email.get("Subject", "")),
        text=_new_text(_body(email)),
        bulk=any(name in email for name in ("List-Unsubscribe", "List-Id")) or str(
            email.get("Precedence", "")).lower() in ("bulk", "list", "junk"),
        automatic=auto != "no" or "X-Autoreply" in email,
        bounce=report and not delayed,
    )


def _body(email: EmailMessage) -> str:
    try:
        part = email.get_body(("plain", "html"))
        content = part.get_content() if part else ""
    except (KeyError, LookupError, ValueError, AttributeError):
        return ""
    if part and part.get_content_type() == "text/html":
        soup = BeautifulSoup(content, "html.parser")
        # Outlook puts the old email after this header, not inside it.
        if header := soup.select_one("#divRplyFwdMsg, #appendonsend, #mail-editor-reference-message-container"):
            for old in [*header.find_all_next(string=True), header]:
                old.extract()
        for quoted in soup.select("blockquote, .gmail_quote, style, script"):
            quoted.decompose()
        content = soup.get_text("\n")
    return content


def _new_text(text: str) -> str:
    """Only what they wrote, without the quoted email. Some people write below it, so keep that too."""
    text = text.replace("\r\n", "\n").strip()
    # Outlook copies the old email without marking it, so everything after its header goes.
    new = re.split(r"^\s*(?:-+ ?Original Message ?-+|From:\s.{1,300}?\n\s*(?:Sent|Date):\s)", text, maxsplit=1,
                   flags=re.MULTILINE | re.DOTALL)[0]
    # "On ... wrote:" can wrap onto a second line.
    new = re.sub(r"^On [^\n]{5,200}(?:\n[^\n]{0,200})?wrote:[ \t]*$", "", new, flags=re.MULTILINE)
    new = "\n".join(line for line in new.split("\n") if not line.startswith(">"))
    new = re.sub(r"\n{3,}", "\n\n", new).strip()
    return (new or text)[:MAX_CHARS]
