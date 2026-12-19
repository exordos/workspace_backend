# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import datetime
import email.message
import imaplib
import socket
import ssl
import uuid
from unittest import mock

import pytest
from oslo_config import cfg

from workspace.common import groupware_opts
from workspace.services import (
    groupware_content,
    groupware_mail,
    groupware_network,
)


def test_mailbox_preserves_wire_names_and_displays_modified_utf7():
    client = mock.Mock()
    client.list.return_value = (
        "OK",
        [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\Junk) "/" "&BCEEPwQwBDw-"',
            (b'() "/" {16}', b"Reports &- US"),
            b'(\\NoSelect) "/" "Public"',
            b'() "/" "Quoted \\"folder\\""',
        ],
    )

    folders = groupware_mail.Mailbox(client).folders()

    assert [(folder.name, folder.kind) for folder in folders] == [
        ("INBOX", "inbox"),
        ("Спам", "spam"),
        ("Reports & US", "custom"),
        ('Quoted "folder"', "custom"),
    ]
    assert folders[1].mailbox == b"&BCEEPwQwBDw-"
    assert folders[3].mailbox == b'Quoted "folder"'


def test_mailbox_reads_without_marking_seen_and_ignores_old_wildcard_match():
    client = mock.Mock()
    client.select.return_value = "OK", [b"1"]
    client.response.return_value = "UIDVALIDITY", [b"200"]
    client.uid.side_effect = [
        ("OK", [b"7"]),
        ("OK", [b"2 (UID 7 RFC822.SIZE 8)"]),
        ("OK", [(b"2 (BODY[] {8}", b"new mail"), b" UID 7 FLAGS (\\Flagged))"]),
        ("OK", [None]),
        ("OK", [None]),
    ]
    mailbox = groupware_mail.Mailbox(client)
    folder = groupware_mail.Folder(b"Inbox", "Inbox", "inbox")

    assert mailbox.select(folder) == 200
    assert mailbox.uids(8) == []
    assert mailbox.fetch(7) == groupware_mail.Message(7, b"new mail", False, True)
    assert mailbox.fetch(9) is None
    client.select.assert_called_once_with('"Inbox"', readonly=True)
    client.uid.assert_any_call(
        "FETCH",
        "7",
        f"(UID FLAGS BODY.PEEK[]<0.{groupware_mail.MAX_MESSAGE_BYTES + 1}>)",
    )


def test_mailbox_skips_messages_beyond_the_download_limit(monkeypatch):
    monkeypatch.setattr(groupware_mail, "MAX_MESSAGE_BYTES", 8)
    client = mock.Mock()
    client.uid.side_effect = [
        ("OK", [b"1 (UID 7 RFC822.SIZE 8)"]),
        ("OK", [(b"1 (UID 7 BODY[]<0>", b"some bytes"), b")"]),
    ]
    with pytest.raises(groupware_mail.MessageTooLarge) as failure:
        groupware_mail.Mailbox(client).fetch(7)
    assert failure.value.downloaded_bytes == len(b"some bytes")


def test_mailbox_imports_text_and_html_of_oversized_mail_without_files():
    client = mock.Mock()
    oversized = 32 * 1024 * 1024
    headers = b"From: sender@example.test\r\nSubject: Large mail\r\n\r\n"
    plain = b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
    html = b"Content-Type: text/html; charset=utf-8\r\n\r\n"
    structure = (
        b'(("APPLICATION" "OCTET-STREAM" NIL NIL NIL "BASE64" 33554432 NIL '
        b'("ATTACHMENT" ("FILENAME" "sample.bin")))'
        b'(("TEXT" "PLAIN" NIL NIL NIL "7BIT" 8 1)'
        b'("TEXT" "HTML" NIL NIL NIL "7BIT" 15 1)'
        b'("TEXT" "PLAIN" NIL NIL NIL "7BIT" 14 1) "ALTERNATIVE")'
        b'("TEXT" "PLAIN" NIL NIL NIL "7BIT" 11 1) "MIXED")'
    )

    def literal(label, data):
        return "OK", [(label + b" {%d}" % len(data), data), b")"]

    def fetch(command, uid, attributes):
        assert command == "FETCH"
        if attributes == "(UID RFC822.SIZE)":
            oversized_row = f"1 (RFC822.SIZE {oversized} UID 7)".encode()
            if uid == "7":
                return "OK", [oversized_row]
            return "OK", [oversized_row, b"2 (UID 8 RFC822.SIZE 8)"]
        if uid == "7":
            if "BODYSTRUCTURE" in attributes:
                return literal(
                    b"1 (UID 7 FLAGS (\\Seen) BODYSTRUCTURE "
                    + structure
                    + b" BODY[HEADER]",
                    headers,
                )
            for section, data in (
                ("2.1.MIME", plain),
                ("2.2.MIME", html),
                ("2.1", b"the body"),
                ("2.2", b"<p>the body</p>"),
                ("3.MIME", plain),
                ("3", b"second part"),
            ):
                if f"BODY.PEEK[{section}]" in attributes:
                    return literal(f"1 (UID 7 BODY[{section}]".encode(), data)
            raise imaplib.IMAP4.abort("IMAP response exceeds the configured limit")
        return "OK", [(b"2 (UID 8 FLAGS () BODY[]<0> {8}", b"new mail"), b")"]

    client.uid.side_effect = fetch
    mailbox = groupware_mail.Mailbox(client)
    message = mailbox.fetch(7)
    assert message.attachments_not_loaded
    assert message.read
    parsed = groupware_content.parse_mail(
        message.content, body_sections_only=message.body_sections_only
    )
    assert parsed.subject == "Large mail"
    assert parsed.from_address == "sender@example.test"
    assert [(part.KIND, part.content) for part in parsed.payload.parts] == [
        ("text", "the body"),
        ("html", "<p>the body</p>"),
        ("text", "second part"),
    ]
    assert not parsed.attachments
    assert all(
        "BODY.PEEK[1" not in call.args[2]
        and "BODY.PEEK[]" not in call.args[2]
        and "BODY.PEEK[2.3" not in call.args[2]
        for call in client.uid.call_args_list
    )
    assert mailbox.fetch(8) == groupware_mail.Message(8, b"new mail", False, False)


def test_mailbox_rejects_more_folders_than_the_limit(monkeypatch):
    monkeypatch.setattr(groupware_mail, "MAX_MAIL_FOLDERS", 1)
    client = mock.Mock()
    client.list.return_value = "OK", [b'() "/" "Inbox"', b'() "/" "Sent"']
    with pytest.raises(imaplib.IMAP4.error, match="folder count"):
        groupware_mail.Mailbox(client).folders()


@pytest.mark.parametrize("command_budget, session_budget", ((4, 10), (10, 4)))
def test_imap_response_budget_is_checked_before_reading_the_body(
    monkeypatch, command_budget, session_budget
):
    connection = object.__new__(groupware_mail._IMAPConnection)
    connection._remaining_bytes = command_budget
    connection._remaining_lines = 5
    connection._remaining_session_bytes = session_budget
    connection._remaining_session_lines = 10
    stopped = mock.Mock()
    read = mock.Mock(return_value=b"body")
    monkeypatch.setattr(groupware_mail._IMAPConnection, "shutdown", stopped)
    monkeypatch.setattr(imaplib.IMAP4, "read", read)
    assert connection.read(4) == b"body"
    with pytest.raises(imaplib.IMAP4.abort, match="response exceeds"):
        connection.read(1)
    read.assert_called_once_with(4)
    stopped.assert_called_once_with()


def test_mailbox_does_not_accept_an_unexpected_message_uid():
    client = mock.Mock()
    client.uid.side_effect = [
        ("OK", [b"1 (UID 7 RFC822.SIZE 4)"]),
        ("OK", [(b"1 (UID 8 BODY[] {4}", b"mail"), b")"]),
    ]

    with pytest.raises(imaplib.IMAP4.error, match="Unexpected mail message UID"):
        groupware_mail.Mailbox(client).fetch(7)


def test_smtp_exposes_partial_recipient_refusal_without_provider_error_text():
    client = mock.Mock()
    client.send_message.return_value = {"refused@example.org": (550, b"rejected")}
    outgoing = email.message.EmailMessage()
    recipients = ["accepted@example.org", "refused@example.org"]

    assert groupware_mail.send(client, outgoing, "sender@example.net", recipients) == {
        "refused@example.org"
    }
    client.send_message.assert_called_once_with(
        outgoing, "sender@example.net", recipients
    )


def test_multipart_mail_preserves_text_html_and_attachment_bytes():
    fixture = email.message.EmailMessage()
    fixture["From"] = "Sender <sender@example.org>"
    fixture["To"] = "Receiver <receiver@example.net>"
    fixture["Date"] = "Wed, 25 Nov 2026 09:30:00 +0300"
    fixture["Subject"] = "Отчёт"
    fixture.set_content("Plain body")
    fixture.add_alternative("<p>HTML body</p>", subtype="html")
    fixture.add_attachment(b"%PDF-data", "application", "pdf", filename="report.pdf")

    parsed = groupware_content.parse_mail(fixture.as_bytes())
    assert parsed.from_address == "sender@example.org"
    assert parsed.to_addresses == ["receiver@example.net"]
    assert parsed.sent_at == datetime.datetime(
        2026, 11, 25, 6, 30, tzinfo=datetime.timezone.utc
    )
    assert parsed.subject == "Отчёт"
    assert [part.KIND for part in parsed.payload.parts] == ["text", "html"]
    assert parsed.attachments == [
        groupware_content.Attachment("report.pdf", "application/pdf", b"%PDF-data")
    ]

    sent = groupware_content.compose_mail(
        uuid.UUID("00112233-4455-4677-8899-aabbccddeeff"),
        parsed.from_address,
        parsed.to_addresses,
        [],
        parsed.subject,
        parsed.payload,
        parsed.attachments,
    )
    assert sent["Message-ID"] == "<00112233-4455-4677-8899-aabbccddeeff@example.org>"
    assert sent["Bcc"] is None
    assert (
        groupware_content.parse_mail(sent.as_bytes()).attachments == parsed.attachments
    )


def test_multipart_mail_preserves_unnamed_inline_image_from_related_body():
    message = email.message.EmailMessage()
    message.set_content("Plain message")
    message.add_alternative('<p><img src="cid:image@example.org"></p>', subtype="html")
    html = message.get_body(preferencelist=("html",))
    html.add_related(b"image-data", "image", "png", cid="<image@example.org>")
    message.add_attachment(
        b"regular-image",
        "image",
        "png",
        filename="other.png",
        cid="<other@example.org>",
    )

    parsed = groupware_content.parse_mail(message.as_bytes())
    assert len(parsed.attachments) == 2
    assert parsed.attachments[0].body == b"image-data"
    assert parsed.attachments[0].content_id == "image@example.org"
    assert parsed.attachments[1].name == "other.png"
    assert parsed.attachments[1].content_id is None


def _address(ip, port, family=socket.AF_INET):
    return family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port)


@pytest.mark.parametrize(
    "invalid",
    [
        "127.0.0.1",
        "169.254.169.254",
        "10.0.0.1",
        "::1",
        "::ffff:192.168.0.1",
        "64:ff9b::a9fe:a9fe",
    ],
)
def test_external_protocols_reject_mixed_public_and_internal_dns(monkeypatch, invalid):
    lookup = mock.Mock(return_value=[_address("8.8.8.8", 993), _address(invalid, 993)])
    dial = mock.Mock()
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "create_connection", dial)

    endpoint = groupware_network.Endpoint("mixed.example.test", 993)
    with pytest.raises(groupware_network.EndpointError):
        endpoint.connect(10, ssl.create_default_context())

    dial.assert_not_called()


@pytest.fixture
def private_endpoints():
    groupware_opts.register_opts()
    yield lambda entries: cfg.CONF.set_override(
        "private_endpoints", entries, group=groupware_opts.DOMAIN
    )
    cfg.CONF.clear_override("private_endpoints", group=groupware_opts.DOMAIN)


@pytest.mark.parametrize("port", (993, 587))
def test_mail_connects_to_an_explicitly_configured_private_endpoint(
    monkeypatch, private_endpoints, port
):
    private_endpoints([f"mail.example.test:{port}=192.168.10.5"])
    host = "Mail.Example.Test"
    lookup = mock.Mock(return_value=[_address("192.168.10.5", port)])
    dial = mock.Mock()
    context = mock.Mock()
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "create_connection", dial)

    tls = "implicit" if port == 993 else "starttls"
    result = groupware_network.Endpoint(host, port, tls).connect(10, context)

    lookup.assert_called_once_with(host, port, type=socket.SOCK_STREAM)
    dial.assert_called_once_with(("192.168.10.5", port), 10)
    if tls == "implicit":
        context.wrap_socket.assert_called_once_with(
            dial.return_value, server_hostname=host
        )
        assert result is context.wrap_socket.return_value
    else:
        context.wrap_socket.assert_not_called()
        assert result is dial.return_value


@pytest.mark.parametrize(
    "host,port,addresses",
    (
        ("other.example.test", 993, ["192.168.10.5"]),
        ("mail.example.test", 587, ["192.168.10.5"]),
        ("mail.example.test", 993, ["192.168.10.5", "192.168.10.6"]),
        ("mail.example.test", 993, ["127.0.0.1"]),
        ("mail.example.test", 993, ["169.254.10.5"]),
    ),
)
def test_private_endpoint_rule_does_not_authorize_other_destinations(
    monkeypatch, private_endpoints, host, port, addresses
):
    private_endpoints(
        [
            "mail.example.test:993=192.168.10.5",
            "mail.example.test:993=127.0.0.1",
            "mail.example.test:993=169.254.10.5",
        ]
    )
    lookup = mock.Mock(return_value=[_address(address, port) for address in addresses])
    dial = mock.Mock()
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "create_connection", dial)

    with pytest.raises(groupware_network.EndpointError):
        groupware_network.Endpoint(host, port).connect(10, mock.Mock())

    dial.assert_not_called()


def test_protocol_connect_pins_the_validated_ip_and_keeps_tls_hostname(monkeypatch):
    lookup = mock.Mock(return_value=[_address("8.8.8.8", 993)])
    dial = mock.Mock()
    context = mock.Mock()
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "create_connection", dial)

    result = groupware_network.Endpoint("mail.example.test", 993).connect(10, context)

    dial.assert_called_once_with(("8.8.8.8", 993), 10)
    context.wrap_socket.assert_called_once_with(
        dial.return_value, server_hostname="mail.example.test"
    )
    assert result is context.wrap_socket.return_value


def test_starttls_is_completed_before_authenticating_for_both_protocols(monkeypatch):
    endpoint = groupware_network.Endpoint("mail.example.test", 1587, "starttls")
    smtp = mock.Mock()
    imap = mock.MagicMock()
    imap.__enter__.return_value = imap
    monkeypatch.setattr(groupware_mail, "_SMTPConnection", mock.Mock(return_value=smtp))
    monkeypatch.setattr(groupware_mail, "_IMAPConnection", mock.Mock(return_value=imap))

    with groupware_mail.open_imap(endpoint, "login", "password"):
        pass
    with groupware_mail.open_smtp(endpoint, "login", "password"):
        pass

    assert [call[0] for call in smtp.mock_calls] == ["starttls", "login", "close"]
    assert [call[0] for call in imap.mock_calls] == [
        "__enter__",
        "starttls",
        "login",
        "__exit__",
    ]
