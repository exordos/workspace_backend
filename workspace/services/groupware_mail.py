# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import base64
import collections.abc
import contextlib
import dataclasses
import email.message
import email.parser
import email.policy
import imaplib
import itertools
import re
import smtplib
import socket
import ssl
import typing
import uuid

from imapclient import exceptions as imap_exceptions
from imapclient import response_parser

from workspace.services import groupware_network

_LIST_RESPONSE = re.compile(rb'^\(([^)]*)\) (?:NIL|"(?:[^"\\]|\\.)*") (.*)$')
_UTF7_SHIFT = re.compile(rb"&([A-Za-z0-9+,]*)-")
_FETCH_UID = re.compile(rb"\bUID (\d+)\b", re.IGNORECASE)
_FETCH_SIZE = re.compile(rb"\bRFC822\.SIZE (\d+)\b", re.IGNORECASE)
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
MAX_MAIL_FOLDERS = 512
_MAX_RESPONSE_BYTES = MAX_MESSAGE_BYTES + 1024 * 1024
_MAX_RESPONSE_LINES = 4096
_MAX_SESSION_BYTES = 128 * 1024 * 1024
_MAX_SESSION_LINES = 65536
_FOLDER_KINDS = {
    b"\\archive": "archive",
    b"\\drafts": "drafts",
    b"\\junk": "spam",
    b"\\sent": "sent",
    b"\\trash": "trash",
}


@dataclasses.dataclass(frozen=True)
class Folder:
    mailbox: bytes
    name: str
    kind: str


@dataclasses.dataclass(frozen=True)
class Message:
    uid: int
    content: bytes = dataclasses.field(repr=False)
    read: bool
    starred: bool
    attachments_not_loaded: bool = False
    body_sections_only: bool = False


class MessageTooLarge(Exception):
    def __init__(self, downloaded_bytes: int) -> None:
        self.downloaded_bytes = downloaded_bytes
        super().__init__("Mail message exceeds the download limit")


def _quote(value: bytes) -> str:
    if b"\r" in value or b"\n" in value or b"\x00" in value:
        raise ValueError("Invalid IMAP string")
    escaped = value.decode("ascii").replace("\\", "\\\\").replace('"', '\\"')
    return '"' + escaped + '"'


def _decode_name(mailbox: bytes) -> str:
    def decode_shift(match: re.Match[bytes]) -> bytes:
        encoded = match[1].replace(b",", b"/")
        if not encoded:
            return b"&"
        encoded += b"=" * (-len(encoded) % 4)
        return base64.b64decode(encoded, validate=True).decode("utf-16-be").encode()

    return _UTF7_SHIFT.sub(decode_shift, mailbox).decode()


def _parse_folder(row: bytes | tuple[bytes, bytes]) -> Folder | None:
    header, literal = row if isinstance(row, tuple) else (row, None)
    match = _LIST_RESPONSE.fullmatch(header)
    if match is None:
        raise imaplib.IMAP4.error("Invalid mailbox listing")
    flags = set(match[1].lower().split())
    if b"\\noselect" in flags or b"\\nonexistent" in flags:
        return None

    mailbox = match[2] if literal is None else literal
    if literal is None and mailbox.startswith(b'"') and mailbox.endswith(b'"'):
        mailbox = re.sub(rb"\\([\\\"])", rb"\1", mailbox[1:-1])
    if mailbox.upper() == b"INBOX":
        return Folder(mailbox, "INBOX", "inbox")
    kind = next(
        (kind for flag, kind in _FOLDER_KINDS.items() if flag in flags), "custom"
    )
    return Folder(mailbox, _decode_name(mailbox), kind)


def _is_file(parameters: object, disposition: object) -> bool:
    if isinstance(disposition, tuple) and len(disposition) >= 2:
        kind, fields = disposition[:2]
        if isinstance(kind, bytes) and kind.upper() == b"ATTACHMENT":
            return True
        if isinstance(fields, tuple) and any(
            isinstance(key, bytes) and key.upper().split(b"*", 1)[0] == b"FILENAME"
            for key in fields[::2]
        ):
            return True
    return isinstance(parameters, tuple) and any(
        isinstance(key, bytes) and key.upper().split(b"*", 1)[0] == b"NAME"
        for key in parameters[::2]
    )


def _text_sections(
    structure: tuple[typing.Any, ...],
    prefix: str = "",
    alternatives: tuple[tuple[str, int], ...] = (),
) -> collections.abc.Iterator[
    tuple[str, bytes | None, int, tuple[tuple[str, int], ...]]
]:
    if isinstance(structure[0], tuple):
        children = tuple(itertools.takewhile(lambda p: isinstance(p, tuple), structure))
        parameters, disposition = (structure[len(children) + 1 :] + (None, None))[:2]
        if _is_file(parameters, disposition):
            yield prefix, None, 0, alternatives
            return
        is_alternative = structure[len(children)].upper() == b"ALTERNATIVE"
        for index, child in enumerate(children, start=1):
            section = f"{prefix}.{index}" if prefix else str(index)
            choices = (
                alternatives + ((prefix, index),) if is_alternative else alternatives
            )
            yield from _text_sections(child, section, choices)
        return
    kind, subtype = structure[0].upper(), structure[1].upper()
    disposition = (structure[9:] + (None,))[0]
    if kind != b"TEXT" or _is_file(structure[2], disposition):
        yield prefix, None, 0, alternatives
    elif subtype in (b"PLAIN", b"HTML") and isinstance(structure[6], int):
        yield prefix, subtype, structure[6], alternatives


class _IMAPConnection(imaplib.IMAP4):
    def __init__(
        self, endpoint: groupware_network.Endpoint, context: ssl.SSLContext
    ) -> None:
        self._endpoint = endpoint
        self._context = context
        self._remaining_bytes = _MAX_RESPONSE_BYTES
        self._remaining_lines = _MAX_RESPONSE_LINES
        self._remaining_session_bytes = _MAX_SESSION_BYTES
        self._remaining_session_lines = _MAX_SESSION_LINES
        super().__init__(
            endpoint.host, endpoint.port, timeout=groupware_network.TIMEOUT
        )

    def _create_socket(self, timeout: float | None) -> socket.socket:
        return self._endpoint.connect(timeout, self._context)

    def _command(self, name: str, *args: typing.Any) -> bytes:
        self._remaining_bytes = _MAX_RESPONSE_BYTES
        self._remaining_lines = _MAX_RESPONSE_LINES
        return super()._command(name, *args)  # type: ignore[misc]

    def _check_response_budget(self, size: int) -> None:
        if (
            size > min(self._remaining_bytes, self._remaining_session_bytes)
            or min(self._remaining_lines, self._remaining_session_lines) < 0
        ):
            self.state = "LOGOUT"
            with contextlib.suppress(OSError):
                self.shutdown()
            raise self.abort("IMAP response exceeds the configured limit")
        self._remaining_bytes -= size
        self._remaining_session_bytes -= size

    def read(self, size: int) -> bytes:
        self._check_response_budget(size)
        return super().read(size)

    def readline(self) -> bytes:
        self._remaining_lines -= 1
        self._remaining_session_lines -= 1
        line = super().readline()
        self._check_response_budget(len(line))
        return line


@contextlib.contextmanager
def open_imap(
    endpoint: groupware_network.Endpoint, login: str, password: str
) -> collections.abc.Iterator["Mailbox"]:
    quoted_login = _quote(login.encode("ascii"))
    if not password.isascii() or any(char in password for char in "\r\n\x00"):
        raise ValueError("Invalid IMAP password")
    context = ssl.create_default_context()
    with _IMAPConnection(endpoint, context) as client:
        if endpoint.tls == "starttls":
            client.starttls(context)
        client.login(quoted_login, password)
        yield Mailbox(client)


class Mailbox:
    def __init__(self, client: imaplib.IMAP4) -> None:
        self._client = client

    def folders(self) -> list[Folder]:
        status, rows = self._client.list()
        if status != "OK":
            raise imaplib.IMAP4.error("Unable to list mail folders")
        if len(rows) > MAX_MAIL_FOLDERS:
            raise imaplib.IMAP4.error("IMAP folder count exceeds the configured limit")
        folders = []
        for row in rows:
            if row:
                folder = _parse_folder(row)
                if folder is not None:
                    folders.append(folder)
        return folders

    def select(self, folder: Folder) -> int:
        status, _ = self._client.select(_quote(folder.mailbox), readonly=True)
        _, values = self._client.response("UIDVALIDITY")
        if status != "OK" or not values or not values[0]:
            raise imaplib.IMAP4.error("Unable to select mail folder")
        return int(values[0])

    def uids(self, first_uid: int) -> list[int]:
        if first_uid < 1:
            raise ValueError("IMAP UIDs start at 1")
        status, rows = self._client.uid("SEARCH", "UID", f"{first_uid}:*")
        if status != "OK":
            raise imaplib.IMAP4.error("Unable to find mail messages")
        # The wildcard can include the last existing UID even below first_uid.
        return sorted(
            uid for uid in map(int, (rows[0] or b"").split()) if uid >= first_uid
        )

    def fetch(self, uid: int) -> Message | None:
        # Some servers send more than the requested BODY.PEEK range.
        status, sizes = self._client.uid("FETCH", str(uid), "(UID RFC822.SIZE)")
        if status != "OK":
            raise imaplib.IMAP4.error("Unable to fetch mail message size")
        for row in sizes:
            if not isinstance(row, bytes):
                continue
            identity = _FETCH_UID.search(row)
            if identity is None or int(identity[1]) != uid:
                continue
            size = _FETCH_SIZE.search(row)
            if size is not None and int(size[1]) > MAX_MESSAGE_BYTES:
                return self._fetch_without_attachments(uid)

        status, rows = self._client.uid(
            "FETCH", str(uid), f"(UID FLAGS BODY.PEEK[]<0.{MAX_MESSAGE_BYTES + 1}>)"
        )
        if status != "OK":
            raise imaplib.IMAP4.error("Unable to fetch mail message")
        for index, row in enumerate(rows):
            if isinstance(row, tuple):
                header, content = row
                # FLAGS and UID can be present after the message literal.
                if index + 1 < len(rows) and isinstance(rows[index + 1], bytes):
                    header += b" " + rows[index + 1]
                identity = _FETCH_UID.search(header)
                if identity is None or int(identity[1]) != uid:
                    raise imaplib.IMAP4.error("Unexpected mail message UID")
                if len(content) > MAX_MESSAGE_BYTES:
                    raise MessageTooLarge(len(content))
                flags = tuple(flag.lower() for flag in imaplib.ParseFlags(header))
                return Message(uid, content, b"\\seen" in flags, b"\\flagged" in flags)
        return None

    def _fetch_fields(self, uid: int, attributes: str) -> dict[bytes, typing.Any]:
        status, rows = self._client.uid("FETCH", str(uid), f"(UID {attributes})")
        if status != "OK":
            raise imaplib.IMAP4.error("Unable to fetch mail message sections")
        try:
            decoded = response_parser.parse_response(rows)
        except (imap_exceptions.ProtocolError, RecursionError):
            raise imaplib.IMAP4.error("Invalid mail message sections") from None
        result = {}
        for items in decoded[1::2]:
            if not isinstance(items, tuple):
                raise imaplib.IMAP4.error("Invalid mail message sections")
            fields = {
                key.upper(): value
                for key, value in zip(items[::2], items[1::2], strict=False)
                if isinstance(key, bytes)
            }
            if fields.get(b"UID") == uid:
                result.update(fields)
        return result

    def _fetch_without_attachments(self, uid: int) -> Message | None:
        fields = self._fetch_fields(uid, "FLAGS BODYSTRUCTURE BODY.PEEK[HEADER]")
        if not fields:
            return None
        headers = fields.get(b"BODY[HEADER]")
        structure = fields.get(b"BODYSTRUCTURE")
        if not isinstance(headers, bytes) or not isinstance(structure, tuple):
            raise imaplib.IMAP4.error("Missing mail message headers or structure")
        parser = email.parser.BytesParser(policy=email.policy.SMTP)
        message = parser.parsebytes(headers, headersonly=True)
        for name in tuple(message.keys()):
            if name.lower().startswith("content-") or name.lower() == "mime-version":
                del message[name]
        boundary = uuid.uuid4().hex
        message.set_type("multipart/mixed")
        message.set_boundary(boundary)
        opening = b"--" + boundary.encode() + b"\r\n"
        closing = b"--" + boundary.encode() + b"--\r\n"
        header_block = message.as_bytes().partition(b"\r\n\r\n")[0] + b"\r\n\r\n"
        remaining = MAX_MESSAGE_BYTES - len(header_block) - len(closing)
        if remaining < 0:
            raise MessageTooLarge(len(headers))
        parts = [header_block]
        chosen_alternatives: dict[tuple[str, bytes], int] = {}
        omitted = False
        try:
            sections = list(_text_sections(structure))
        except (AttributeError, IndexError, RecursionError):
            raise imaplib.IMAP4.error("Invalid mail body structure") from None
        for section, subtype, size, alternatives in sections:
            if subtype is None:
                omitted = True
                continue
            if not 0 <= size <= remaining or any(
                chosen_alternatives.get((group, subtype), branch) != branch
                for group, branch in alternatives
            ):
                continue
            mime = headers
            if section:
                response = self._fetch_fields(uid, f"BODY.PEEK[{section}.MIME]")
                part_headers = response.get(f"BODY[{section}.MIME]".encode())
                if not isinstance(part_headers, bytes):
                    continue
                mime = part_headers
            part = parser.parsebytes(mime, headersonly=True)
            if part.is_attachment() or part.get_filename() is not None:
                omitted = True
                continue
            if part.get_content_type().encode() != b"text/" + subtype.lower():
                continue
            part_header = opening + mime
            budget = remaining - len(part_header) - 2
            if size > budget:
                continue
            key = f"BODY[{section or '1'}]".encode()
            response = self._fetch_fields(
                uid, f"BODY.PEEK[{section or '1'}]<0.{budget + 1}>"
            )
            content = response.get(key + b"<0>", response.get(key))
            if isinstance(content, bytes) and len(content) <= budget:
                parts.extend((part_header, content, b"\r\n"))
                remaining = budget - len(content)
                chosen_alternatives.update(
                    ((group, subtype), branch) for group, branch in alternatives
                )
        flags = {flag.lower() for flag in fields.get(b"FLAGS", ())}
        parts.append(closing)
        return Message(
            uid,
            b"".join(parts),
            b"\\seen" in flags,
            b"\\flagged" in flags,
            attachments_not_loaded=omitted,
            body_sections_only=True,
        )


class _SMTPConnection(smtplib.SMTP):
    def __init__(
        self, endpoint: groupware_network.Endpoint, context: ssl.SSLContext
    ) -> None:
        self._endpoint = endpoint
        self._context = context
        super().__init__(
            endpoint.host, endpoint.port, timeout=groupware_network.TIMEOUT
        )

    def _get_socket(self, host: str, port: int, timeout: float | None) -> socket.socket:
        if (host, port) != (self._endpoint.host, self._endpoint.port):
            raise ValueError("Unexpected SMTP endpoint")
        return self._endpoint.connect(timeout, self._context)


@contextlib.contextmanager
def open_smtp(
    endpoint: groupware_network.Endpoint, login: str, password: str
) -> collections.abc.Iterator[smtplib.SMTP]:
    context = ssl.create_default_context()
    client = _SMTPConnection(endpoint, context)
    try:
        if endpoint.tls == "starttls":
            client.starttls(context=context)
        client.login(login, password)
        yield client
    finally:
        # Closing a connection cannot change acceptance of an earlier DATA command.
        with contextlib.suppress(OSError):
            client.close()


def send(
    client: smtplib.SMTP,
    outgoing: email.message.EmailMessage,
    sender: str,
    recipients: collections.abc.Sequence[str],
) -> frozenset[str]:
    """Return refused recipients after accepting mail for all remaining recipients."""
    return frozenset(client.send_message(outgoing, sender, recipients))
