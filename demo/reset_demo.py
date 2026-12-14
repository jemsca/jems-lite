"""Reset the acme demo: fresh sample mail, an empty drive and calendar, and
the starting task board. Every name, address, and amount is invented.

    python demo/reset_demo.py              # resets demo/acme
    python demo/reset_demo.py <clients>    # writes acme into another clients root
"""

from __future__ import annotations

import shutil
import sys
from email.message import EmailMessage
from pathlib import Path

ACME = Path(__file__).resolve().parent / "acme"

TASKS_MD = """# Acme tasks

## Inbox

## Doing

- [ ] Plan the spring picnic

## To Do

- [ ] Renew the club membership

## Done

- [x] Set up the demo
"""

INVITE = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//jems-lite demo//EN
METHOD:REQUEST
BEGIN:VEVENT
UID:club-meeting-2027-01-14@example.net
DTSTAMP:20261210T120000Z
DTSTART:20270114T230000Z
DTEND:20270115T003000Z
SUMMARY:Club planning meeting
LOCATION:Community hall
ORGANIZER:mailto:secretary@example.net
END:VEVENT
END:VCALENDAR
"""


def message(subject, sender, body, date, message_id, references=None, attachment=None):
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "Alex Acme <alex@example.com>"
    msg["Subject"] = subject
    msg["Date"] = date
    msg["Message-ID"] = message_id
    if references:
        msg["In-Reply-To"] = references
        msg["References"] = references
    msg.set_content(body)
    if attachment:
        name, content, content_type = attachment
        maintype, _, subtype = content_type.partition("/")
        msg.add_attachment(content, maintype=maintype, subtype=subtype, filename=name)
    return bytes(msg)


SAMPLES = {
    "0001-picnic.eml": message(
        "Spring picnic ideas", "Sam Family <sam@example.org>",
        "Hi Alex,\n\nCould you pick a date for the spring picnic? The park is free most weekends in May.\n\nSam",
        "Mon, 07 Dec 2026 09:15:00 -0500", "<picnic-1@example.org>"),
    "0002-receipt.eml": message(
        "Your receipt", "Example Shop <orders@example.com>",
        "Order 1001: one picnic blanket, $42.00 paid by card.\n\nYour receipt is attached.",
        "Tue, 08 Dec 2026 14:02:00 -0500", "<order-1001@example.com>",
        attachment=("receipt-1001.pdf", b"%PDF-1.4\n% invented demo receipt\n", "application/pdf")),
    "0003-meeting.eml": message(
        "Club planning meeting", "Club Secretary <secretary@example.net>",
        "Please join us for the January planning meeting. The invitation is attached.",
        "Wed, 09 Dec 2026 18:30:00 -0500", "<meeting-2027-01@example.net>",
        attachment=("invite.ics", INVITE.encode("utf-8"), "text/calendar")),
    "0004-picnic-reply.eml": message(
        "Re: Spring picnic ideas", "Sam Family <sam@example.org>",
        "Also, Robin can bring the big blanket.\n\nOn Mon, Dec 7, 2026, Sam wrote:\n> Could you pick a date?",
        "Thu, 10 Dec 2026 08:00:00 -0500", "<picnic-2@example.org>",
        references="<picnic-1@example.org>"),
}


def main(acme: Path = ACME) -> None:
    if acme != ACME:
        acme.mkdir(parents=True, exist_ok=True)
        for name in ("jems.json", "go.json", "tasks.json"):
            shutil.copy2(ACME / name, acme / name)
    for folder in ("mail", "drive", "calendar"):
        target = acme / folder
        if target.exists():
            shutil.rmtree(target)
    inbox = acme / "mail" / "Inbox"
    inbox.mkdir(parents=True)
    (acme / "mail" / "Archive").mkdir()
    for name, content in SAMPLES.items():
        (inbox / name).write_bytes(content)
    (acme / "drive").mkdir()
    (acme / "calendar").mkdir()
    (acme / "tasks.md").write_text(TASKS_MD, encoding="utf-8")
    print(f"Reset the acme demo: {len(SAMPLES)} messages in {inbox}")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve() / "acme" if len(sys.argv) > 1 else ACME)
