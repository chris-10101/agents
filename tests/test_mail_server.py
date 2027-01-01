"""The agent's email against a real mail server on this Mac: encrypted SMTP and IMAP, and real email formats.

Everything stays on localhost. The server understands only what the agent uses."""

import base64
import re
import socket
import ssl
import subprocess
import threading
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import make_msgid

import pytest

from sales import outreach
from tests.test_outreach import LEAD, at, start_live
from tools import mailbox as mail
from tools.mailbox import Mailbox

ME, PASSWORD = "chris@send.example", "app password"


class Server:
    def __init__(self, folder):
        cert, key = folder / "cert.pem", folder / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=DNS:localhost", "-keyout", key, "-out", cert], check=True, capture_output=True)
        self.cert, self._tls = cert, ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._tls.load_cert_chain(cert, key)
        self.inbox: list[bytes] = [b"From: old@x.com\r\nSubject: Old\r\n\r\nFrom before the agent\r\n"]
        self.delivered: list[EmailMessage] = []
        self.refuse: dict[str, bytes] = {}
        self.hang_up = ""  # "before" or "after" the email is taken
        self.commands: list[str] = []
        self.smtp, self.imap = self._listen(self._smtp), self._listen(self._imap)

    def _listen(self, talk) -> int:
        listener = socket.create_server(("127.0.0.1", 0))

        def serve():
            while True:
                raw, _ = listener.accept()
                try:
                    with self._tls.wrap_socket(raw, server_side=True) as connection:
                        talk(connection, connection.makefile("rb"))
                except OSError:
                    pass
        threading.Thread(target=serve, daemon=True).start()
        return listener.getsockname()[1]

    def _smtp(self, connection, lines):
        say = lambda text: connection.sendall(text + b"\r\n")  # noqa: E731
        say(b"220 localhost ready")
        for line in lines:
            verb, _, rest = line.strip().decode().partition(" ")
            match verb.upper():
                case "EHLO":
                    say(b"250-localhost\r\n250-8BITMIME\r\n250 AUTH PLAIN")
                case "AUTH":
                    _, user, password = base64.b64decode(rest.split()[1]).decode().split("\0")
                    say(b"235 ok" if (user, password) == (ME, PASSWORD) else b"535 no")
                case "RCPT":
                    say(self.refuse.get(re.search("<(.+?)>", rest)[1], b"250 ok"))
                case "DATA":
                    say(b"354 go on")
                    body = b""
                    while (part := next(lines)) != b".\r\n":
                        body += part[1:] if part.startswith(b"..") else part
                    if self.hang_up == "before":
                        return
                    self.delivered.append(message_from_bytes(body, policy=policy.default))
                    if self.hang_up == "after":
                        return
                    say(b"250 taken")
                case "QUIT":
                    say(b"221 bye")
                    return
                case _:
                    say(b"250 ok")

    def _imap(self, connection, lines):
        connection.sendall(b"* OK IMAP4rev1 ready\r\n")
        for line in lines:
            text = line.strip().decode()
            tag, _, command = text.partition(" ")
            self.commands.append(command)
            word, reply, done = command.split()[0].upper(), b"", "OK done"
            if word == "CAPABILITY":
                reply = b"* CAPABILITY IMAP4rev1\r\n"
            elif word == "LOGIN":
                done = "OK in" if PASSWORD in command else "NO wrong password"
            elif word in ("EXAMINE", "SELECT"):
                reply = f"* {len(self.inbox)} EXISTS\r\n* OK [UIDVALIDITY 7] x\r\n* OK [UIDNEXT {len(self.inbox) + 1}] x\r\n".encode()
            elif command.upper().startswith("UID SEARCH"):
                start = min(int(re.search(r"UID (\d+):\*", command)[1]), len(self.inbox))  # as real servers do
                reply = f"* SEARCH {' '.join(str(uid) for uid in range(start, len(self.inbox) + 1))}\r\n".encode()
            elif command.upper().startswith("UID FETCH"):
                uid = int(command.split()[2])
                raw = self.inbox[uid - 1]
                reply = f"* {uid} FETCH (UID {uid} BODY[]<0> {{{len(raw)}}}\r\n".encode() + raw + b")\r\n"
            connection.sendall(reply + f"{tag} {done}\r\n".encode())

    def answer(self, text="", html="", sender=LEAD, subject=None, thread=True, charset="utf-8", **headers):
        """Someone writes back to the last email delivered."""
        sent, email = self.delivered[-1], EmailMessage(policy=policy.SMTP)
        email["From"], email["To"] = f"Sam Jones <{sender}>", ME
        email["Subject"] = f"Re: {sent['Subject']}" if subject is None else subject
        email["Message-ID"] = make_msgid(domain="lead.com")
        if thread:
            email["In-Reply-To"] = email["References"] = str(sent["Message-ID"])
        for name, value in headers.items():
            email[name.replace("_", "-")] = value
        if text:
            email.set_content(text, charset=charset)
        if html:
            email.add_alternative(html, subtype="html") if text else email.set_content(html, subtype="html")
        self.inbox.append(email.as_bytes())
        return email["Message-ID"]


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    return tmp_path_factory.mktemp("mail")


@pytest.fixture
def server(certificate, monkeypatch):
    server = Server(certificate)
    monkeypatch.setattr(mail, "SMTP_HOST", "localhost")
    monkeypatch.setattr(mail, "IMAP_HOST", "localhost")
    monkeypatch.setattr(mail.smtplib.SMTP_SSL, "default_port", server.smtp)
    monkeypatch.setattr(mail.imaplib.IMAP4_SSL.__init__, "__defaults__", ("", server.imap))
    monkeypatch.setenv("SSL_CERT_FILE", str(server.cert))
    return server


@pytest.fixture
def live(db, settings, monkeypatch, server):
    settings["mode"] = "live"
    monkeypatch.setattr(outreach, "datetime", at(10))
    world = start_live(db, Mailbox(ME, PASSWORD, "Chris Smith"))
    world.press("approve")
    world.tick()
    return world


def received(world):
    return [row["body"] for row in world.db.execute("SELECT body FROM messages WHERE direction = 'in' ORDER BY id")]


def test_an_email_arrives_as_written_and_only_once(live, server):
    live.tick()
    [email] = server.delivered
    assert email["To"] == LEAD and email["From"] == f"Chris Smith <{ME}>" and email["Date"]
    assert email.get_content().replace("\r\n", "\n").strip() == live.db.execute(
        "SELECT body FROM messages WHERE status = 'sent'").fetchone()["body"].strip()


def test_old_email_is_left_alone_and_nothing_is_marked_read(live, server):
    server.answer("Sounds good")
    live.tick()
    assert received(live) == ["Sounds good"]
    assert not any(word in " ".join(server.commands) for word in ("STORE", "SELECT", "EXPUNGE", "BODY[]"))


GMAIL = ('<div dir="ltr">Yes, how much is it?<br><br>Sam</div><br><div class="gmail_quote gmail_quote_container">'
         '<div class="gmail_attr">On Wed, 6 Jan 2027 at 10:00, Chris wrote:<br></div><blockquote>Hi Sam, stop</blockquote></div>')
OUTLOOK = ('<html><head><style>p {margin:0}</style></head><body><p>Yes, how much is it?</p><p>Sam</p>'
           '<div id="divRplyFwdMsg"><b>From:</b> Chris &lt;chris@send.example&gt;<br><b>Sent:</b> 06 January 2027 10:00<br>'
           '<b>To:</b> Sam<br><b>Subject:</b> roles in Leeds</div><div>Hi Sam, unsubscribe</div></body></html>')


@pytest.mark.parametrize("written", [
    {"text": "Yes, how much is it?\n\nSam\n\nOn Wed, 6 Jan 2027 at 10:00, Chris Smith <chris@send.example>\nwrote:\n\n> Hi Sam,\n> unsubscribe",
     "html": GMAIL},
    {"html": GMAIL},
    {"html": OUTLOOK},
    {"text": "Yes, how much is it?\n\nSam\n\nFrom: Chris <chris@send.example>\nSent: 06 January 2027 10:00\nTo: Sam\nSubject: x\n\nunsubscribe"},
    {"text": "Yes, how much is it?\n\nSam\n\nSent from my iPhone\n\n> On 6 Jan 2027, at 10:00, Chris wrote:\n> \n> unsubscribe"},
    {"text": "Yes, how much is it?\n\nSam – “ok”", "charset": "windows-1252"},
])
def test_replies_from_real_email_apps_keep_only_what_they_wrote(live, server, written):
    server.answer(**written)
    live.tick()
    [text] = received(live)
    assert text.startswith("Yes, how much is it?") and "Sam" in text
    assert "unsubscribe" not in text and "stop" not in text and "margin" not in text
    assert live.sequence()["stop_reason"] != "opted out"


def test_our_answer_joins_their_thread(live, server):
    theirs = server.answer("Yes please, how much is it?")
    live.tick()
    live.press("approve")
    live.db.execute("UPDATE messages SET handled_at = datetime(handled_at, '-1 hour') WHERE status = 'sent'")
    live.tick()
    first, answer = server.delivered
    assert answer["In-Reply-To"] == theirs and str(first["Message-ID"]) in str(answer["References"])
    assert answer["Subject"].lower().startswith("re:")


@pytest.mark.parametrize("written", [
    {"text": "unsubscribe"}, {"text": "Please remove me from your list"}, {"text": "STOP", "thread": False},
    {"text": " ", "subject": "Unsubscribe"}, {"text": "unsubscribe", "sender": "boss@lead.com", "thread": False}])
def test_asking_to_stop_by_email_stops_everything(live, server, written):
    server.answer(**written)
    live.tick()
    assert live.sequence()["stop_reason"] == "opted out"
    live.wait()
    live.tick()
    assert len(server.delivered) == 1
    assert live.db.execute("SELECT 1 FROM opt_outs WHERE value = 'lead.com'").fetchone()


def test_a_bounce_from_gmail_stops_the_conversation(live, server):
    original = str(server.delivered[-1]["Message-ID"])
    server.inbox.append(f"""From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>
To: {ME}
Subject: Delivery Status Notification (Failure)
Message-ID: <b@mx.google.com>
Auto-Submitted: auto-replied
Content-Type: multipart/report; boundary="b"; report-type=delivery-status

--b
Content-Type: text/plain

Address not found

--b
Content-Type: message/delivery-status

Final-Recipient: rfc822; {LEAD}
Action: failed
Status: 5.1.1

--b
Content-Type: message/rfc822

Message-ID: {original}
Subject: roles in Leeds

Hi
--b--
""".replace("\n", "\r\n").encode())
    live.tick()
    assert live.sequence()["stop_reason"] == "bounced" and not received(live)


def test_out_of_office_does_not_count_as_an_answer(live, server):
    server.answer("I'm away until Monday", subject="Automatic reply: roles", Auto_Submitted="auto-replied")
    live.tick()
    assert live.sequence()["status"] == "active" and live.sequence()["outcome"] in (None, "")


def another(live):
    """A second conversation waiting to be sent from the same mailbox."""
    live.db.execute("UPDATE messages SET handled_at = datetime(handled_at, '-1 hour')")
    world = start_live(live.db, live.mailbox, "two.com", "ann@two.com")
    world.press("approve")
    return world


def test_a_refused_address_is_not_tried_again(live, server):
    server.refuse["ann@two.com"] = b"550 5.1.1 no such user"
    world = another(live)
    world.tick()
    world.tick()
    assert world.sequence()["stop_reason"] == "bounced" and len(server.delivered) == 1


def test_a_temporary_refusal_is_tried_again(live, server):
    server.refuse["ann@two.com"] = b"451 4.7.1 later"
    world = another(live)
    world.tick()
    server.refuse.clear()
    world.tick()
    assert [email["To"] for email in server.delivered] == [LEAD, "ann@two.com"]


@pytest.mark.parametrize("moment, copies", [("before", 1), ("after", 2)])
def test_a_dropped_connection_never_sends_twice(live, server, moment, copies):
    server.hang_up = moment
    world = another(live)
    world.tick()
    server.hang_up = ""
    world.tick()
    assert len(server.delivered) == copies and world.last()["status"] == "failed"


def test_a_wrong_password_sends_nothing_and_says_so_without_showing_it(live, server):
    world = another(live)
    world.mailbox = Mailbox(ME, "hunter2", "Chris Smith")
    world.tick()
    assert len(server.delivered) == 1 and "mailbox" in world.telegram.text and "hunter2" not in world.telegram.text


def test_an_untrusted_server_is_refused(live, server, monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE")
    world = another(live)
    world.tick()
    assert len(server.delivered) == 1 and "I won't send live emails" in world.telegram.text


@pytest.mark.parametrize("password, used", [("abcd efgh ijkl mnop", True), ("abcdefghijklmnop", True), ("Passw0rd!", False)])
def test_only_an_app_password_is_ever_tried(monkeypatch, password, used):
    monkeypatch.setattr("tools.mailbox.get_secret", lambda name: password if name.endswith("password") else "a@b.com")
    assert (mail.Mailbox.from_secrets("gohire", "Chris") is not None) == used
