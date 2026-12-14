"""local_mail_client.py - #messages' own local mailbox provider: a folder of
`.eml` files on disk, no account and no secret.

A mailbox is a directory inside the client's own folder (`root` in the
instance config, default `data/messages/<instance>`). Each subdirectory is a
mail folder (`Inbox`, `Archive`, `Receipts/2026`, ...) and each `.eml` file in
it is one message, exactly as a mail client's "Save as" writes it. Drop files
in to "receive" mail. It serves demos, tests, and any client that wants #go's
or #register's sweeps to run against saved mail.

A message id is the file's path relative to the mailbox root, with forward
slashes (`Inbox/0001-welcome.eml`), so the id alone resolves the message,
the same contract every other provider keeps. A move renames the file, so it
returns the new id, as Graph's move does.

What a server would remember beside the message lives in one state file at
the mailbox root, `.jems-mail-state.json`: which ids are read and which tags
each carries. The `.eml` files themselves are never rewritten.

The conversation id is the first Message-ID in the References header (the
thread's root), else In-Reply-To, else the message's own Message-ID, so a
reply groups with the message it answers.
"""

from __future__ import annotations

import base64
import email
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from email.policy import default as default_policy
from email.utils import formatdate, make_msgid, parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from unsubscribe import html_to_text, parse_list_unsubscribe  # noqa: E402

STATE_FILE = ".jems-mail-state.json"
INBOX = "Inbox"
DRAFTS = "Drafts"
TRASH = "Trash"
ARCHIVE = "Archive"
_MESSAGE_ID_RE = re.compile(r"<[^<>\s]+>")


class LocalMailError(Exception):
    """Raised for a message or folder this mailbox doesn't have."""


def _parse_address_list(header_value: str) -> List[str]:
    if not header_value:
        return []
    return [address for _, address in (parseaddr(part) for part in str(header_value).split(",")) if address]


def _received_at(msg: email.message.Message, path: Path) -> str:
    date_header = msg.get("Date", "")
    if date_header:
        try:
            parsed = parsedate_to_datetime(str(date_header))
        except (TypeError, ValueError):
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc).isoformat()
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()


def _conversation_id(msg: email.message.Message) -> str:
    for header in ("References", "In-Reply-To"):
        found = _MESSAGE_ID_RE.findall(str(msg.get(header, "") or ""))
        if found:
            return found[0]
    return str(msg.get("Message-ID", "") or "").strip()


def _body_text(msg: email.message.Message) -> str:
    """The first text/plain part, else a text/html part reduced to text."""
    plain, html = None, None
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_disposition() == "attachment":
            continue
        content_type = part.get_content_type()
        if content_type == "text/plain" and plain is None:
            plain = part
        elif content_type == "text/html" and html is None:
            html = part
    chosen = plain or html
    if chosen is None:
        return ""
    payload = chosen.get_payload(decode=True) or b""
    text = payload.decode(chosen.get_content_charset() or "utf-8", errors="replace")
    return html_to_text(text) if chosen is html else text


@dataclass
class LocalMessage:
    id: str
    folder: str
    message_id_header: str
    subject: str
    from_address: str
    from_name: str = ""
    to_addresses: List[str] = field(default_factory=list)
    cc_addresses: List[str] = field(default_factory=list)
    received_at: str = ""
    is_read: bool = False
    conversation_id: str = ""
    web_link: str = ""
    body_preview: str = ""
    categories: List[str] = field(default_factory=list)


class LocalMailClient:
    CAPABILITIES = {
        "list", "get", "get_body", "folders", "mark_read", "attachment_read", "tag_message",
        "move_message", "delete_message", "add_draft", "unsubscribe_info",
    }

    def __init__(self, root: str):
        self._root = Path(root).resolve()
        if not self._root.is_dir():
            raise LocalMailError(f"local mailbox {str(self._root)!r} does not exist")

    # --- paths and state -------------------------------------------------

    def _path(self, relative: str) -> Path:
        """A path inside the mailbox root, never outside it."""
        if not isinstance(relative, str) or not relative.strip() or "\\" in relative:
            raise LocalMailError(f"{relative!r} isn't a local mailbox path")
        candidate = (self._root / relative).resolve()
        if candidate != self._root and self._root not in candidate.parents:
            raise LocalMailError(f"{relative!r} is outside the mailbox")
        return candidate

    def _id_for(self, path: Path) -> str:
        return path.relative_to(self._root).as_posix()

    def _message_path(self, message_id: str) -> Path:
        path = self._path(message_id)
        if path.suffix.lower() != ".eml" or not path.is_file():
            raise LocalMailError(f"message {message_id!r} not found")
        return path

    def _load_state(self) -> Dict[str, Any]:
        path = self._root / STATE_FILE
        if not path.exists():
            return {"read": [], "tags": {}}
        state = json.loads(path.read_text(encoding="utf-8"))
        state.setdefault("read", [])
        state.setdefault("tags", {})
        return state

    def _save_state(self, state: Dict[str, Any]) -> None:
        state["read"] = sorted(set(state["read"]))
        tmp = self._root / (STATE_FILE + ".tmp")
        tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, self._root / STATE_FILE)

    def _parse(self, path: Path) -> email.message.Message:
        with path.open("rb") as handle:
            return email.message_from_binary_file(handle, policy=default_policy)

    def _message(self, path: Path, state: Dict[str, Any]) -> LocalMessage:
        msg = self._parse(path)
        message_id = self._id_for(path)
        from_name, from_address = parseaddr(str(msg.get("From", "") or ""))
        body = _body_text(msg)
        return LocalMessage(
            id=message_id,
            folder=self._id_for(path.parent),
            message_id_header=str(msg.get("Message-ID", "") or "").strip(),
            subject=str(msg.get("Subject", "") or ""),
            from_address=from_address,
            from_name=from_name,
            to_addresses=_parse_address_list(msg.get("To", "")),
            cc_addresses=_parse_address_list(msg.get("Cc", "")),
            received_at=_received_at(msg, path),
            is_read=message_id in state["read"],
            conversation_id=_conversation_id(msg),
            web_link=path.as_uri(),
            body_preview=" ".join(body.split())[:255],
            categories=list(state["tags"].get(message_id, [])),
        )

    def _move_state(self, state: Dict[str, Any], old_id: str, new_id: str) -> None:
        if old_id in state["read"]:
            state["read"] = [i for i in state["read"] if i != old_id] + [new_id]
        if old_id in state["tags"]:
            state["tags"][new_id] = state["tags"].pop(old_id)

    def _free_name(self, folder: Path, name: str) -> Path:
        target = folder / name
        stem, suffix = Path(name).stem, Path(name).suffix
        counter = 2
        while target.exists():
            target = folder / f"{stem}-{counter}{suffix}"
            counter += 1
        return target

    # --- folders ---------------------------------------------------------

    def find_folder_id(self, path_segments: List[str]) -> Optional[str]:
        """The folder's path relative to the mailbox root, matching each
        segment case-insensitively. None when it doesn't exist, the same
        "config ahead of reality is not an error" contract other providers keep."""
        current = self._root
        for segment in path_segments:
            if not current.is_dir():
                return None
            match = next((child for child in current.iterdir()
                          if child.is_dir() and child.name.casefold() == segment.casefold()), None)
            if match is None:
                return None
            current = match
        return self._id_for(current) if current != self._root else None

    def _folder(self, folder_id: str, create: bool = False) -> Path:
        """`inbox` and `archive` are the well-known ids mail_ops and #go pass."""
        if folder_id.casefold() == "inbox":
            folder_id = self.find_folder_id([INBOX]) or INBOX
        elif folder_id.casefold() == "archive":
            folder_id = self.find_folder_id([ARCHIVE]) or ARCHIVE
        path = self._path(folder_id)
        if create:
            path.mkdir(parents=True, exist_ok=True)
        if not path.is_dir():
            raise LocalMailError(f"folder {folder_id!r} not found")
        return path

    # --- reading ---------------------------------------------------------

    def list_messages(self, folder_id: str, unread_only: bool = True, top: int = 50) -> List[LocalMessage]:
        try:
            folder = self._folder(folder_id)
        except LocalMailError:
            return []
        state = self._load_state()
        messages = [self._message(path, state) for path in sorted(folder.glob("*.eml")) if path.is_file()]
        if unread_only:
            messages = [m for m in messages if not m.is_read]
        messages.sort(key=lambda m: m.received_at)
        return messages[-top:] if top else messages

    def get_message(self, message_id: str) -> LocalMessage:
        return self._message(self._message_path(message_id), self._load_state())

    def get_message_body_text(self, message_id: str) -> str:
        return _body_text(self._parse(self._message_path(message_id)))

    def get_message_attachments(self, message_id: str) -> List[Dict[str, Any]]:
        """Every attached file as `name`/`content_type`/`content_base64`,
        the normalized shape the request handler accepts."""
        msg = self._parse(self._message_path(message_id))
        attachments = []
        for part in msg.iter_attachments() if msg.is_multipart() else []:
            content = part.get_payload(decode=True) or b""
            attachments.append({
                "name": part.get_filename() or "attachment",
                "content_type": part.get_content_type(),
                "content_base64": base64.b64encode(content).decode("ascii"),
            })
        return attachments

    def get_unsubscribe_info(self, message_id: str) -> Dict[str, Any]:
        msg = self._parse(self._message_path(message_id))
        return dict(parse_list_unsubscribe(msg.get("List-Unsubscribe"), msg.get("List-Unsubscribe-Post")))

    # --- changing --------------------------------------------------------

    def mark_as_read(self, message_id: str) -> None:
        self._message_path(message_id)
        state = self._load_state()
        if message_id not in state["read"]:
            state["read"].append(message_id)
            self._save_state(state)

    def tag_message(self, message_id: str, categories: List[str]) -> None:
        """Additive, like the other providers: existing tags are kept."""
        self._message_path(message_id)
        state = self._load_state()
        tags = state["tags"].setdefault(message_id, [])
        for name in categories:
            if name not in tags:
                tags.append(name)
        self._save_state(state)

    def move_message(self, message_id: str, destination_folder_id: str) -> str:
        """Moves the file and returns its new id. A missing destination is
        created only for the well-known `archive`; any other folder must exist."""
        source = self._message_path(message_id)
        destination = self._folder(destination_folder_id,
                                   create=destination_folder_id.casefold() == "archive")
        if destination == source.parent:
            return message_id
        target = self._free_name(destination, source.name)
        os.replace(source, target)
        new_id = self._id_for(target)
        state = self._load_state()
        self._move_state(state, message_id, new_id)
        self._save_state(state)
        return new_id

    def delete_message(self, message_id: str) -> None:
        """Reversible, like every provider's delete: the file moves to Trash."""
        self._folder(TRASH, create=True)
        self.move_message(message_id, TRASH)

    def create_draft(self, to_addresses: List[str], subject: str, body_text: str,
                     attachments: Optional[List[Tuple[str, bytes, str]]] = None) -> str:
        if not to_addresses or any(not isinstance(a, str) or not a.strip() for a in to_addresses):
            raise ValueError("create_draft requires at least one non-empty To address")
        message = EmailMessage()
        message["To"] = ", ".join(to_addresses)
        message["Subject"] = subject
        message["Date"] = formatdate(localtime=False, usegmt=True)
        message["Message-ID"] = make_msgid()
        message.set_content(body_text)
        for name, content, content_type in attachments or []:
            maintype, _, subtype = content_type.partition("/")
            message.add_attachment(content, maintype=maintype, subtype=subtype, filename=name)
        drafts = self._folder(DRAFTS, create=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        target = self._free_name(drafts, f"{stamp}-draft.eml")
        target.write_bytes(bytes(message))
        return str(message["Message-ID"])
