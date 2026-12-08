# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import contextlib
import datetime
import email.message
import smtplib
import uuid
import xml.etree.ElementTree as xml
from unittest import mock

import icalendar
import pytest
import requests
from cryptography import exceptions
from cryptography.hazmat.primitives.ciphers import aead
from oslo_config import cfg
from restalchemy.common import exceptions as ra_exceptions
from restalchemy.dm import filters
from restalchemy.storage.sql import engines

from workspace.calendar_api import models as calendar_models
from workspace.common import groupware_opts
from workspace.mail_api.dm import models as mail_models
from workspace.messenger_api import file_storage
from workspace.messenger_api.dm import external_models
from workspace.services import calendar_series
from workspace.services import groupware_caldav_write
from workspace.services import groupware_calendar
from workspace.services import groupware_content
from workspace.services import groupware_credentials
from workspace.services import groupware_delivery
from workspace.services import groupware_mail
from workspace.services import groupware_network
from workspace.services import groupware_projection
from workspace.services import groupware_sync


ACCOUNT_PERMISSIONS = ("workspace.external_account.create",)


def _account(api, address):
    response = api.post(
        "/v1/external_accounts/",
        json={
            "provider": "google",
            "settings": {
                "email": address,
                "smtp": {"host": "smtp.example.test", "port": 465},
            },
            "status": "active",
        },
        permissions=ACCOUNT_PERMISSIONS,
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(response.json()["uuid"])


def _event(calendar, title):
    return groupware_calendar.Event(
        calendar.path + "same.ics",
        '"1"',
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:event\r\n"
        "DTSTART:20261125T120000Z\r\nDURATION:PT45M\r\n"
        f"SUMMARY:{title}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n",
    )


def test_two_mailboxes_and_multiple_calendars_are_visible_and_keep_distinct_ids(
    workspace_api, db, tmp_path, monkeypatch
):
    monkeypatch.setenv(file_storage.ENV_STORAGE_PATH, str(tmp_path))
    work = _account(workspace_api, "first@example.test")
    home = _account(workspace_api, "second@example.test")
    inbox = groupware_mail.Folder(b"INBOX", "Inbox", "inbox")
    source = email.message.EmailMessage()
    source["From"] = "sender@example.test"
    source["Subject"] = "sample"
    source.set_content("hello")
    source.add_alternative(
        '<p><img src="cid:picture@example.test"></p>', subtype="html"
    )
    source.get_body(preferencelist=("html",)).add_related(
        b"inline-image", "image", "png", cid="<picture@example.test>"
    )
    source.add_attachment(
        b"attachment", "application", "octet-stream", filename="sample.bin"
    )
    mail = groupware_mail.Message(3, source.as_bytes(), False, True)
    first = groupware_calendar.Calendar("/calendars/first/", "First", True)
    second = groupware_calendar.Calendar("/calendars/second/", "Second", False)

    engine = engines.engine_factory.get_engine()
    for _ in range(2):
        with engine.session_manager() as session:
            account = external_models.ExternalAccount.objects.get_one(
                filters={"uuid": work}, session=session
            )
            projection = groupware_projection.AccountProjection(session, account)
            folder = projection.mail_folder(inbox)
            first_message = projection.mail_message(folder, 42, mail)
            for calendar in (first, second):
                projection.calendar_event(
                    projection.calendar(calendar),
                    _event(calendar, calendar.name),
                    datetime.timezone.utc,
                )

            account = external_models.ExternalAccount.objects.get_one(
                filters={"uuid": home}, session=session
            )
            projection = groupware_projection.AccountProjection(session, account)
            folder = projection.mail_folder(inbox)
            second_message = projection.mail_message(folder, 42, mail)
            projection.calendar_event(
                projection.calendar(first),
                _event(first, "Other"),
                datetime.timezone.utc,
            )

            assert first_message.uuid != second_message.uuid

    messages = workspace_api.get("/v1/mail/messages/").json()
    assert len(messages) == 2
    assert {item["external_account_uuid"] for item in messages} == {
        str(work),
        str(home),
    }
    assert {item["subject"] for item in messages} == {"sample"}
    assert all("provider_identity" not in item for item in messages)
    attachments = {}
    for item in messages:
        inline_urn = item["payload"]["inline_images"]["picture@example.test"]
        attachment_urns = set(item["attachment_urns"])
        assert len(attachment_urns) == 2
        assert inline_urn in attachment_urns
        for urn in attachment_urns:
            attachment = urn.removeprefix("urn:file:")
            assert attachment not in attachments
            attachments[attachment] = (
                b"inline-image" if urn == inline_urn else b"attachment"
            )
    assert len(attachments) == 4
    other_user = uuid.uuid4()
    for attachment, expected_bytes in attachments.items():
        assert workspace_api.get(f"/v1/messenger/files/{attachment}").status_code == 200
        assert (
            workspace_api.get(
                f"/v1/messenger/files/{attachment}", user=other_user
            ).status_code
            == 404
        )
        download = workspace_api.get(
            f"/v1/messenger/files/{attachment}/actions/download"
        )
        assert download.status_code == 200, download.text
        assert download.content == expected_bytes
    assert db.execute(
        "SELECT count(*) FROM m_workspace_events "
        "WHERE project_id=%s AND object_type='file' AND payload->>'uuid'=ANY(%s)",
        (workspace_api.project_id, list(attachments)),
    ).fetchone() == (0,)
    calendars = workspace_api.get("/v1/calendar/calendars/").json()
    assert len(calendars) == 3
    assert sum(item["external_account_uuid"] == str(work) for item in calendars) == 2
    events = workspace_api.get("/v1/calendar/events/").json()
    assert {item["payload"]["title"] for item in events} == {"First", "Second", "Other"}
    assert workspace_api.get("/v1/calendar/events/", user=other_user).json() == []


def test_credentials_are_encrypted_and_bound_to_the_account_and_service(
    workspace_api, db
):
    first = _account(workspace_api, "first@example.test")
    second = _account(workspace_api, "second@example.test")
    store = groupware_credentials.CredentialStore(
        aead.AESGCM.generate_key(bit_length=256)
    )
    engine = engines.engine_factory.get_engine()
    password = "fixture-application-password"

    with engine.session_manager() as session:
        store.save(session, first, "mail", password)
        assert store.load(session, first, "mail") == password
        assert store.load(session, first, "calendar") is None
        assert store.load(session, second, "mail") is None

    encrypted = db.execute(
        "SELECT encrypted_password FROM groupware_account_credentials "
        "WHERE external_account_uuid = %s AND service = 'mail'",
        (first,),
    ).fetchone()[0]
    assert password.encode() not in encrypted

    db.execute(
        "INSERT INTO groupware_account_credentials (external_account_uuid, service, encrypted_password) VALUES (%s, 'calendar', %s)",
        (second, encrypted),
    )
    with engine.session_manager() as session:
        with pytest.raises(exceptions.InvalidTag):
            store.load(session, second, "calendar")
        store.remove(session, first)
        assert store.load(session, first, "mail") is None

    removed = workspace_api.delete(
        f"/v1/external_accounts/{second}",
        permissions=("workspace.external_account.delete",),
    )
    assert removed.status_code == 204, removed.text
    assert not db.execute(
        "SELECT 1 FROM groupware_account_credentials WHERE external_account_uuid = %s",
        (second,),
    ).fetchone()


@pytest.mark.parametrize("delivery", ["accepted", "disconnected", "interrupted"])
def test_outbox_sends_from_the_selected_account_once(
    workspace_api, db, monkeypatch, delivery
):
    accepted = delivery == "accepted"
    other = _account(workspace_api, "other@example.test")
    sender = "sender@example.test"
    receiver = "receiver@example.test"
    bcc = "blind@example.test"
    account_uuid = _account(workspace_api, sender)
    sent_folder = workspace_api.post(
        "/v1/mail/folders/",
        json={
            "name": "Sent",
            "kind": "sent",
            "external_account_uuid": str(account_uuid),
        },
    ).json()
    drafts = workspace_api.post(
        "/v1/mail/folders/",
        json={
            "name": "Drafts",
            "kind": "drafts",
            "external_account_uuid": str(account_uuid),
        },
    ).json()
    draft = workspace_api.post(
        "/v1/mail/drafts/",
        json={
            "folder_uuid": drafts["uuid"],
            "subject": "queued",
            "to_addresses": [receiver],
            "bcc_addresses": [bcc],
            "payload": {
                "kind": "multipart",
                "parts": [{"kind": "text", "content": "body"}],
            },
        },
    ).json()
    queued = workspace_api.post(
        f"/v1/mail/drafts/{draft['uuid']}/actions/send/invoke", json={}
    )
    assert queued.status_code == 200, queued.text
    engine = engines.engine_factory.get_engine()
    store = groupware_credentials.CredentialStore(
        aead.AESGCM.generate_key(bit_length=256)
    )
    with engine.session_manager() as session:
        store.save(session, other, "mail", "other-fixture-password")
        store.save(session, account_uuid, "mail", "sender-fixture-password")
        account = external_models.ExternalAccount.objects.get_one(
            filters={"uuid": account_uuid}, session=session
        )
        projection = groupware_projection.AccountProjection(session, account)
        provider_sent = projection.mail_folder(
            groupware_mail.Folder(b"ProviderSent", "Provider Sent", "sent")
        )
        assert sent_folder["uuid"] == str(provider_sent.uuid)
        assert (
            projection.mail_folder(
                groupware_mail.Folder(b"ProviderSent", "Provider Sent", "sent")
            ).uuid
            == provider_sent.uuid
        )
        alternate = projection.mail_folder(
            groupware_mail.Folder(b"OlderSent", "Older Sent", "sent")
        )
        assert alternate.kind == "custom"

    transport = mock.Mock()
    transport.send_message.return_value = {}
    if delivery == "disconnected":
        transport.send_message.side_effect = smtplib.SMTPServerDisconnected(
            "provider details"
        )
    if delivery == "interrupted":
        db.execute(
            """
            UPDATE mail_outgoing_intents SET status = 'checking', attempts = 1, updated_at = now() - interval '11 minutes'
            WHERE message_uuid = %s
            """,
            (draft["uuid"],),
        )
    opened = mock.Mock(return_value=contextlib.nullcontext(transport))
    monkeypatch.setattr(groupware_mail, "open_smtp", opened)
    outbox = groupware_delivery.Sender(engine, store)
    assert outbox.send_next(other) is False
    assert outbox.send_next(account_uuid) is (delivery != "interrupted")
    assert outbox.send_next(account_uuid) is False

    if delivery == "interrupted":
        opened.assert_not_called()
    else:
        opened.assert_called_once_with(
            groupware_network.Endpoint("smtp.example.test", 465),
            sender,
            "sender-fixture-password",
        )
        transport.send_message.assert_called_once()
        mime, envelope_sender, recipients = transport.send_message.call_args.args
        assert mime["From"] == envelope_sender == sender
        assert mime["Bcc"] is None
        assert recipients == [receiver, bcc]
        if accepted:
            sent = workspace_api.get(f"/v1/mail/messages/{draft['uuid']}").json()
            assert sent["folder_uuid"] == str(provider_sent.uuid)
            with engine.session_manager() as session:
                account = external_models.ExternalAccount.objects.get_one(
                    filters={"uuid": account_uuid}, session=session
                )
                folder = mail_models.MailFolder.objects.get_one(
                    filters={"uuid": provider_sent.uuid}, session=session
                )
                projection = groupware_projection.AccountProjection(session, account)
                copy = groupware_mail.Message(10, mime.as_bytes(), True, False)
                for _ in range(2):
                    projected = projection.mail_message(folder, 51, copy)
                    assert str(projected.uuid) == draft["uuid"]
    response = workspace_api.get(f"/v1/mail/messages/{draft['uuid']}")
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["delivery_status"] == ("sent" if accepted else "failed")
    assert bool(result.get("sent_at")) is accepted
    assert result["folder_uuid"] == (
        str(provider_sent.uuid) if accepted else drafts["uuid"]
    )
    row = db.execute(
        "SELECT status, attempts, error FROM mail_outgoing_intents WHERE message_uuid = %s",
        (draft["uuid"],),
    ).fetchone()
    assert row[:2] == ("done" if accepted else "error", 1)
    assert "provider details" not in str(row[2])


@pytest.fixture
def groupware_store(workspace_api, db):
    groupware_opts.register_opts()
    key = aead.AESGCM.generate_key(bit_length=256)
    cfg.CONF.set_override(
        "secret_encryption_key", key.hex(), group=groupware_opts.DOMAIN
    )
    try:
        yield groupware_credentials.CredentialStore(key)
    finally:
        cfg.CONF.clear_override("secret_encryption_key", group=groupware_opts.DOMAIN)
        db.execute(
            """
            DELETE FROM groupware_account_credentials credentials USING m_external_accounts_v2 account
            WHERE credentials.external_account_uuid = account.uuid
              AND account.owner_user_uuid = %s AND account.project_id = %s
            """,
            (workspace_api.user_uuid, workspace_api.project_id),
        )


@pytest.mark.parametrize("smtp_available", (True, False))
def test_groupware_connect_sync_disconnect_and_reconnect_api(
    workspace_api, db, groupware_store, monkeypatch, smtp_available
):
    permissions = tuple(
        f"workspace.external_account.{action}"
        for action in ("create", "read", "update")
    )
    secret = "fixture-provider-password"
    mail = workspace_api.post(
        "/v1/external_accounts/",
        permissions=permissions,
        json={
            "provider": "imap_smtp",
            "settings": {
                "email": "mail@example.test",
                "imap": {"host": "imap.example.test", "port": 993},
                "smtp": {"host": "smtp.example.test", "port": 587, "tls": "starttls"},
                "password": secret,
            },
        },
    )
    assert mail.status_code == 201, mail.text
    calendar = workspace_api.post(
        "/v1/external_accounts/",
        permissions=permissions,
        json={
            "provider": "caldav",
            "settings": {
                "url": "https://calendar.example.test/dav/",
                "username": "calendar-login",
                "password": secret,
            },
        },
    )
    assert calendar.status_code == 201, calendar.text
    assert mail.json()["capabilities"] == ["mail"]
    assert calendar.json()["capabilities"] == ["calendar"]
    assert mail.json()["status"] == calendar.json()["status"] == "new"
    assert all(
        secret not in response.text and "password" not in response.json()["settings"]
        for response in (mail, calendar)
    )

    imap = mock.Mock()
    imap.folders.return_value = [groupware_mail.Folder(b"Inbox", "Inbox", "inbox")]
    imap.select.return_value = 52
    imap.uids.return_value = [1]
    imap.fetch.return_value = groupware_mail.Message(
        1,
        b"Subject: private\r\n\r\nbody",
        True,
        False,
        attachments_not_loaded=smtp_available,
    )
    imap_open = mock.Mock(return_value=contextlib.nullcontext(imap))
    smtp_open = mock.Mock(return_value=contextlib.nullcontext(mock.Mock()))
    if not smtp_available:
        smtp_open.side_effect = smtplib.SMTPServerDisconnected("fixture")
    monkeypatch.setattr(groupware_mail, "open_imap", imap_open)
    monkeypatch.setattr(groupware_mail, "open_smtp", smtp_open)
    caldav = mock.Mock()
    calendar_source = groupware_calendar.Calendar("/dav/home/", "Personal", True)
    caldav.calendars.return_value = [calendar_source]
    caldav.events.return_value = [_event(calendar_source, "Imported")]
    monkeypatch.setattr(groupware_calendar, "Client", mock.Mock(return_value=caldav))
    engine = engines.engine_factory.get_engine()
    sync = groupware_sync.Synchronizer(engine, groupware_store, interval=300)
    assert sync.sync_next() is True
    assert sync.sync_next() is True
    assert sync.sync_next() is False
    imap_open.assert_called_once_with(
        groupware_network.Endpoint("imap.example.test", 993),
        "mail@example.test",
        secret,
    )
    smtp_open.assert_called_once_with(
        groupware_network.Endpoint("smtp.example.test", 587, "starttls"),
        "mail@example.test",
        secret,
    )
    (imported,) = workspace_api.get("/v1/mail/messages/").json()
    assert imported["subject"] == "private"
    assert imported["payload"]["parts"] == [{"kind": "text", "content": "body"}]
    assert imported["attachment_urns"] == []
    assert imported["attachments_not_loaded"] is smtp_available
    (created_event,) = [
        item["payload"]
        for item in workspace_api.get("/v1/events/", params={"page_limit": 100}).json()
        if item["payload"]["kind"] == "mail.message.created"
    ]
    assert created_event["snapshot"]["attachments_not_loaded"] is smtp_available
    assert [
        entry["payload"]["title"]
        for entry in workspace_api.get("/v1/calendar/events/").json()
    ] == ["Imported"]

    mail_uuid = mail.json()["uuid"]
    mail_path = f"/v1/external_accounts/{mail_uuid}"
    mail_state = workspace_api.get(mail_path, permissions=permissions).json()
    assert mail_state["status"] == ("active" if smtp_available else "error")
    if not smtp_available:
        assert "SMTP" in mail_state["error_description"]
    assert (
        workspace_api.delete(
            mail_path, permissions=("workspace.external_account.delete",)
        ).status_code
        == 400
    )
    forbidden = workspace_api.put(
        mail_path,
        permissions=permissions,
        json={"settings": {"email": "another@example.test"}},
    )
    assert forbidden.status_code == 400
    disabled = workspace_api.put(
        mail_path, permissions=permissions, json={"disabled": True}
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["disabled"]
    assert not db.execute(
        "SELECT 1 FROM groupware_account_credentials WHERE external_account_uuid = %s",
        (mail_uuid,),
    ).fetchone()
    assert len(workspace_api.get("/v1/mail/messages/").json()) == 1
    assert (
        workspace_api.put(
            mail_path, permissions=permissions, json={"disabled": False}
        ).status_code
        == 400
    )
    reconnected = workspace_api.put(
        mail_path,
        permissions=permissions,
        json={"disabled": False, "settings": {"password": "fixture-replacement"}},
    )
    assert reconnected.status_code == 200, reconnected.text
    assert not reconnected.json()["disabled"]
    assert "fixture-replacement" not in reconnected.text
    events = workspace_api.get("/v1/events/", params={"page_limit": 100})
    assert events.status_code == 200
    assert secret not in events.text and "fixture-replacement" not in events.text


@pytest.mark.parametrize("oversized", (False, True))
def test_mail_import_resumes_after_a_bounded_batch(
    workspace_api, db, groupware_store, monkeypatch, oversized
):
    created = workspace_api.post(
        "/v1/external_accounts/",
        permissions=ACCOUNT_PERMISSIONS,
        json={
            "provider": "imap_smtp",
            "settings": {
                "email": "mail@example.test",
                "imap": {"host": "imap.example.test", "port": 993},
                "smtp": {"host": "smtp.example.test", "port": 465},
                "password": "fixture",
            },
        },
    )
    assert created.status_code == 201
    source = b"Subject: imported\r\n\r\nbody"
    monkeypatch.setattr(groupware_mail, "MAX_MESSAGE_BYTES", len(source))
    mailbox = mock.Mock()
    mailbox.folders.return_value = [groupware_mail.Folder(b"Inbox", "Inbox", "inbox")]
    mailbox.select.return_value = 40
    if oversized:
        amount = len(source) + 1
        monkeypatch.setattr(groupware_sync, "MAIL_BYTES_PER_SYNC", 2 * amount)
        mailbox.uids.side_effect = {1: [1, 2, 3], 3: [3]}.__getitem__
        mailbox.fetch.side_effect = [
            groupware_mail.MessageTooLarge(amount),
            groupware_mail.MessageTooLarge(amount),
            groupware_mail.Message(3, source, False, False),
        ]
    else:
        mailbox.uids.side_effect = {1: [1, 2], 2: [2]}.__getitem__
        mailbox.fetch.side_effect = lambda uid: groupware_mail.Message(
            uid, source, False, False
        )
    monkeypatch.setattr(
        groupware_mail, "open_imap", lambda *args: contextlib.nullcontext(mailbox)
    )
    monkeypatch.setattr(
        groupware_mail, "open_smtp", lambda *args: contextlib.nullcontext()
    )
    sync = groupware_sync.Synchronizer(
        engines.engine_factory.get_engine(), groupware_store, interval=300
    )
    account_uuid = created.json()["uuid"]
    progress = """
        SELECT last_uid FROM groupware_mailbox_progress
        JOIN m_mail_folders ON m_mail_folders.uuid = groupware_mailbox_progress.folder_uuid
        WHERE m_mail_folders.external_account_uuid = %s
    """
    assert sync.sync_next()
    assert len(workspace_api.get("/v1/mail/messages/").json()) == (
        0 if oversized else 1
    )
    assert db.execute(progress, (account_uuid,)).fetchone() == (2 if oversized else 1,)
    db.execute(
        "UPDATE groupware_account_credentials SET next_sync_at = now() WHERE external_account_uuid = %s",
        (account_uuid,),
    )
    assert sync.sync_next()
    assert len(workspace_api.get("/v1/mail/messages/").json()) == (
        1 if oversized else 2
    )
    assert db.execute(progress, (account_uuid,)).fetchone() == (3 if oversized else 2,)


def test_mail_import_saves_bodies_with_nul_and_advances_checkpoint(
    workspace_api, db, groupware_store, monkeypatch
):
    created = workspace_api.post(
        "/v1/external_accounts/",
        permissions=ACCOUNT_PERMISSIONS,
        json={
            "provider": "imap_smtp",
            "settings": {
                "email": "mail@example.test",
                "imap": {"host": "imap.example.test", "port": 993},
                "smtp": {"host": "smtp.example.test", "port": 465},
                "password": "fixture",
            },
        },
    )
    assert created.status_code == 201
    account_uuid = created.json()["uuid"]
    source = email.message.EmailMessage()
    source["Subject"] = "Message with NUL"
    source.set_content("Before\x00after é", cte="base64")
    source.add_alternative("<p>Before\x00after é</p>", subtype="html", cte="base64")
    mailbox = mock.Mock()
    mailbox.folders.return_value = [groupware_mail.Folder(b"INBOX", "Inbox", "inbox")]
    mailbox.select.return_value = 40
    mailbox.uids.return_value = [1, 2]
    mailbox.fetch.side_effect = [
        groupware_mail.Message(1, source.as_bytes(), False, False),
        groupware_mail.Message(
            2, b"Subject: Following message\r\n\r\nUntouched", False, False
        ),
    ]
    monkeypatch.setattr(
        groupware_mail, "open_imap", lambda *args: contextlib.nullcontext(mailbox)
    )
    monkeypatch.setattr(
        groupware_mail, "open_smtp", lambda *args: contextlib.nullcontext()
    )
    sync = groupware_sync.Synchronizer(
        engines.engine_factory.get_engine(), groupware_store, interval=300
    )

    assert sync.sync_next()

    response = workspace_api.get("/v1/mail/messages/")
    assert response.status_code == 200
    messages = {
        message["subject"]: message["payload"]["parts"] for message in response.json()
    }
    assert messages == {
        "Message with NUL": [
            {"kind": "text", "content": "Beforeafter é\n"},
            {"kind": "html", "content": "<p>Beforeafter é</p>\n"},
        ],
        "Following message": [{"kind": "text", "content": "Untouched"}],
    }
    assert db.execute(
        """SELECT uid_validity, last_uid
           FROM groupware_mailbox_progress JOIN m_mail_folders
             ON m_mail_folders.uuid = groupware_mailbox_progress.folder_uuid
           WHERE external_account_uuid = %s""",
        (account_uuid,),
    ).fetchone() == (40, 2)


@pytest.mark.parametrize(
    "create_result", ("etag", "read_failed", "rolled_back", "imported")
)
def test_calendar_api_writes_provider_events_and_protects_against_conflicts(
    workspace_api, db, groupware_store, monkeypatch, create_result
):
    created_account = workspace_api.post(
        "/v1/external_accounts/",
        permissions=ACCOUNT_PERMISSIONS,
        json={
            "provider": "caldav",
            "settings": {
                "url": "https://calendar.example.test/remote.php/dav/",
                "username": "login",
                "password": "fixture",
            },
        },
    )
    assert created_account.status_code == 201, created_account.text
    client = mock.Mock()
    source = groupware_calendar.Calendar(
        "/remote.php/dav/calendars/login/test/", "Personal", True
    )
    server = {}

    def put(path, data, *, etag):
        old = server.get(path)
        if (old.etag if old is not None else None) != etag:
            raise groupware_calendar.CalendarHTTPError(412)
        tag = f'"{uuid.uuid4()}"'
        server[path] = groupware_calendar.Event(path, tag, data)
        if etag is None and create_result == "read_failed":
            return None
        return tag

    def delete(path, *, etag):
        assert server[path].etag == etag
        del server[path]

    client.calendars.return_value = [source]
    client.events.side_effect = lambda *args: list(server.values())
    client.get.side_effect = lambda path: server[path]
    client.put.side_effect = put
    client.delete.side_effect = delete
    monkeypatch.setattr(groupware_calendar, "Client", mock.Mock(return_value=client))
    sync = groupware_sync.Synchronizer(
        engines.engine_factory.get_engine(), groupware_store, interval=300
    )
    assert sync.sync_next()
    (calendar,) = workspace_api.get("/v1/calendar/calendars/").json()
    assert calendar["read_only"] is False
    event_payload = {
        "kind": "event",
        "title": "Created in Workspace",
        "starts_at": "2026-11-25T13:00:00Z",
        "ends_at": "2026-11-25T13:15:00Z",
    }
    request = {"calendar_uuid": calendar["uuid"], "payload": event_payload}
    if create_result in ("rolled_back", "imported"):
        request["uuid"] = str(uuid.uuid4())
        with monkeypatch.context() as patch:
            patch.setattr(
                groupware_caldav_write,
                "write_event_binding",
                mock.Mock(side_effect=ra_exceptions.ValidationErrorException),
            )
            failed = workspace_api.post("/v1/calendar/events/", json=request)
        assert failed.status_code == 400
        assert len(server) == 1
        assert workspace_api.get("/v1/calendar/events/").json() == []
        if create_result == "imported":
            db.execute(
                "UPDATE groupware_account_credentials SET next_sync_at = now() WHERE external_account_uuid = %s",
                (created_account.json()["uuid"],),
            )
            assert sync.sync_next()
    if create_result == "read_failed":
        client.get.side_effect = groupware_calendar.CalendarError(
            "fixture read failure"
        )
    event = workspace_api.post("/v1/calendar/events/", json=request)
    assert event.status_code == 201, event.text
    if "uuid" in request:
        assert event.json()["uuid"] == request["uuid"]
        replay = workspace_api.post("/v1/calendar/events/", json=request)
        assert replay.status_code == 201
        assert replay.json() == event.json()
    event_path = f"/v1/calendar/events/{event.json()['uuid']}"
    (remote_path,) = server
    assert (
        groupware_content.parse_event(
            server[remote_path].data, datetime.timezone.utc
        ).title
        == event_payload["title"]
    )
    if create_result == "read_failed":
        assert workspace_api.delete(event_path).status_code == 400
        db.execute(
            "UPDATE groupware_account_credentials SET next_sync_at = now() WHERE external_account_uuid = %s",
            (created_account.json()["uuid"],),
        )
        assert sync.sync_next()
    updated = workspace_api.put(
        event_path, json={"payload": {**event_payload, "title": "Edited in Workspace"}}
    )
    assert updated.status_code == 200, updated.text
    assert (
        groupware_content.parse_event(
            server[remote_path].data, datetime.timezone.utc
        ).title
        == "Edited in Workspace"
    )

    remote = server[remote_path]
    server[remote_path] = groupware_calendar.Event(
        remote_path,
        '"changed"',
        remote.data.replace("Edited in Workspace", "Edited at provider"),
    )
    conflict = workspace_api.put(
        event_path, json={"payload": {**event_payload, "title": "Conflict"}}
    )
    assert conflict.status_code == 400
    assert (
        workspace_api.get(event_path).json()["payload"]["title"]
        == "Edited in Workspace"
    )
    db.execute(
        "UPDATE groupware_account_credentials SET next_sync_at = now() WHERE external_account_uuid = %s",
        (created_account.json()["uuid"],),
    )
    assert sync.sync_next()
    assert (
        workspace_api.get(event_path).json()["payload"]["title"] == "Edited at provider"
    )
    assert len(workspace_api.get("/v1/calendar/events/").json()) == 1
    assert workspace_api.delete(event_path).status_code == 204
    assert workspace_api.get(event_path).status_code == 404
    assert not server


def _series_payload():
    start = datetime.datetime.now(datetime.timezone.utc).replace(
        hour=12,
        minute=0,
        second=0,
        microsecond=0,
    )
    return {
        "kind": "event",
        "title": "Weekly plan",
        "starts_at": start.isoformat().replace("+00:00", "Z"),
        "ends_at": (start + datetime.timedelta(hours=1))
        .isoformat()
        .replace("+00:00", "Z"),
        "recurrence_rule": "FREQ=WEEKLY;COUNT=3",
    }


def _revision(event):
    return {"If-Match": f'"{event["updated_at"]}"'}


def test_workspace_series_keeps_a_moved_occurrence_identity(
    workspace_api, db, monkeypatch
):
    client = mock.Mock(
        side_effect=AssertionError("Local calendars do not connect to CalDAV")
    )
    monkeypatch.setattr(groupware_calendar, "Client", client)
    calendars = "/v1/calendar/calendars/"
    events = "/v1/calendar/events/"
    calendar = workspace_api.post(calendars, json={"name": "Local"}).json()
    payload = _series_payload()
    created = workspace_api.post(
        events, json={"calendar_uuid": calendar["uuid"], "payload": payload}
    )
    assert created.status_code == 201, created.text
    root = created.json()
    occurrences = sorted(
        workspace_api.get(events).json(), key=lambda event: event["recurrence_id"]
    )
    assert len(occurrences) == 3
    assert {event["series_uuid"] for event in occurrences} == {root["uuid"]}
    assert "series_data" not in workspace_api.get(events + root["uuid"]).json()

    moved = occurrences[1]
    moved_payload = {**moved["payload"], "title": "Moved"}
    for field in ("starts_at", "ends_at"):
        time = datetime.datetime.fromisoformat(
            moved_payload[field].replace("Z", "+00:00")
        )
        moved_payload[field] = (
            (time + datetime.timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        )
    response = workspace_api.put(
        events + moved["uuid"],
        json={"payload": moved_payload},
        headers=_revision(moved),
    )
    assert response.status_code == 200, response.text
    assert response.json()["uuid"] == moved["uuid"]
    assert datetime.datetime.fromisoformat(
        response.json()["payload"]["starts_at"].replace("Z", "+00:00")
    ) == datetime.datetime.fromisoformat(
        moved_payload["starts_at"].replace("Z", "+00:00")
    )
    assert (
        workspace_api.delete(
            events + moved["uuid"], headers=_revision(moved)
        ).status_code
        == 412
    )
    assert (
        workspace_api.delete(
            events + moved["uuid"], headers=_revision(response.json())
        ).status_code
        == 204
    )
    assert {event["uuid"] for event in workspace_api.get(events).json()} == {
        occurrences[0]["uuid"],
        occurrences[2]["uuid"],
    }
    # Refresh the local projection without connecting any external account.
    db.execute(
        "UPDATE m_workspace_calendar_events SET series_refresh_at=now() WHERE uuid=%s",
        (root["uuid"],),
    )
    calendar_series.LocalCalendarSeriesAgent()._refresh_next()
    assert db.execute(
        "SELECT series_refresh_at > now() FROM m_workspace_calendar_events WHERE uuid=%s",
        (root["uuid"],),
    ).fetchone()[0]
    client.assert_not_called()


@pytest.fixture
def caldav_series_account(workspace_api, db, groupware_store, monkeypatch):
    account = workspace_api.post(
        "/v1/external_accounts/",
        permissions=ACCOUNT_PERMISSIONS,
        json={
            "provider": "caldav",
            "settings": {
                "url": "https://calendar.example.test/dav/",
                "username": "login",
                "password": "fixture",
            },
        },
    ).json()
    client = mock.Mock()
    source = groupware_calendar.Calendar("/dav/personal/", "Personal", True)
    provider = {}

    def put(path, data, *, etag):
        existing = provider.get(path)
        if etag != (existing.etag if existing is not None else None):
            raise groupware_calendar.CalendarHTTPError(412)
        tag = f'"{uuid.uuid4()}"'
        provider[path] = groupware_calendar.Event(path, tag, data)
        return tag

    def delete(path, *, etag):
        assert provider[path].etag == etag
        del provider[path]

    client.put.side_effect = put
    client.delete.side_effect = delete
    client.calendars.return_value = [source]
    client.events.side_effect = lambda *args: list(provider.values())

    def retained_series(calendar, known):
        return (
            [
                provider[path]
                for path, etag in known.items()
                if path in provider and provider[path].etag != etag
            ],
            set(known) - set(provider),
        )

    client.retained_series.side_effect = retained_series
    client.get.side_effect = provider.__getitem__
    monkeypatch.setattr(groupware_calendar, "Client", mock.Mock(return_value=client))
    synchronizer = groupware_sync.Synchronizer(
        engines.engine_factory.get_engine(),
        groupware_store,
        interval=300,
    )

    def sync():
        db.execute(
            "UPDATE groupware_account_credentials SET next_sync_at = now() WHERE external_account_uuid = %s",
            (account["uuid"],),
        )
        assert synchronizer.sync_next()

    sync()
    return account, client, provider, put, sync


def test_caldav_series_round_trips_without_overwriting_provider_changes(
    workspace_api, db, caldav_series_account, monkeypatch
):
    account, client, provider, put, sync = caldav_series_account
    calendar = workspace_api.get("/v1/calendar/calendars/").json()[0]
    events = "/v1/calendar/events/"
    input_payload = _series_payload()
    initial_request = {
        "uuid": str(uuid.uuid4()),
        "calendar_uuid": calendar["uuid"],
        "payload": input_payload,
    }
    created = workspace_api.post(events, json=initial_request)
    assert created.status_code == 201, created.text
    assert workspace_api.post(events, json=initial_request).status_code == 201
    root = created.json()
    (path,) = provider
    original = provider[path]
    original_occurrences = {event["uuid"] for event in workspace_api.get(events).json()}
    assert len(original_occurrences) == 3
    provider[path] = groupware_calendar.Event(
        path,
        '"provider-change"',
        original.data.replace("Weekly plan", "Provider change"),
    )
    edit = {"payload": {**input_payload, "title": "Workspace change"}}
    assert (
        workspace_api.put(
            events + root["uuid"], headers=_revision(root), json=edit
        ).status_code
        == 412
    )
    sync()
    fresh = workspace_api.get(events + root["uuid"]).json()
    assert fresh["payload"]["title"] == "Provider change"
    assert (
        workspace_api.put(
            events + root["uuid"], headers=_revision(root), json=edit
        ).status_code
        == 412
    )

    def commit_with_lost_reply(path, data, *, etag):
        put(path, data, etag=etag)
        raise requests.Timeout("Lost acknowledgement")

    client.put.side_effect = commit_with_lost_reply
    updated = workspace_api.put(
        events + root["uuid"], headers=_revision(fresh), json=edit
    )
    assert updated.status_code == 200, updated.text

    # The provider acknowledges the PUT but omits an ETag, then the
    # immediate read fails. The next edit must work before another sync.
    def acknowledge_without_tag(path, data, *, etag):
        put(path, data, etag=etag)
        return None

    client.put.side_effect = acknowledge_without_tag
    client.get.side_effect = groupware_calendar.CalendarError(
        "Read temporarily unavailable"
    )
    acknowledged = workspace_api.put(
        events + root["uuid"],
        headers=_revision(updated.json()),
        json={"payload": dict(input_payload, title="Acknowledged")},
    )
    assert acknowledged.status_code == 200
    assert "SUMMARY:Acknowledged" in provider[path].data
    saved_revision = provider[path]
    provider[path] = groupware_calendar.Event(
        path,
        '"concurrent"',
        saved_revision.data.replace("SUMMARY:Acknowledged", "SUMMARY:Provider edit"),
    )
    client.get.side_effect = provider.__getitem__
    assert (
        workspace_api.delete(
            events + root["uuid"], headers=_revision(acknowledged.json())
        ).status_code
        == 412
    )
    assert (
        workspace_api.put(
            events + root["uuid"], headers=_revision(acknowledged.json()), json=edit
        ).status_code
        == 412
    )
    assert "SUMMARY:Provider edit" in provider[path].data
    provider[path] = saved_revision
    # The read before retry sees the acknowledged body. The follow-up
    # after PUT already sees another provider edit and cannot supply its ETag.
    client.get.side_effect = [
        saved_revision,
        groupware_calendar.Event(
            path,
            '"another-edit"',
            saved_revision.data.replace("SUMMARY:Acknowledged", "SUMMARY:Remote edit"),
        ),
    ]
    updated = workspace_api.put(
        events + root["uuid"], headers=_revision(acknowledged.json()), json=edit
    )
    assert updated.status_code == 200
    assert "SUMMARY:Workspace change" in provider[path].data
    assert (
        db.execute(
            "SELECT etag FROM groupware_calendar_event_bindings WHERE event_uuid = %s",
            (root["uuid"],),
        ).fetchone()[0]
        == ""
    )
    client.get.side_effect = provider.__getitem__
    sync()
    assert {
        event["uuid"] for event in workspace_api.get(events).json()
    } == original_occurrences
    # Cancelling a resource at the provider must remove all visible rows,
    # even when calendar-query still returns the path.
    saved = provider[path]
    provider[path] = groupware_calendar.Event(
        path,
        '"cancelled"',
        saved.data.replace("BEGIN:VEVENT", "BEGIN:VEVENT\r\nSTATUS:CANCELLED"),
    )
    sync()
    assert workspace_api.get(events).json() == []
    assert workspace_api.get(events + root["uuid"]).status_code == 404
    provider[path] = saved
    # One malformed resource must not undo the valid imports beside it.
    provider["/dav/personal/unsupported.ics"] = groupware_calendar.Event(
        "/dav/personal/unsupported.ics",
        '"invalid"',
        saved.data.replace("FREQ=WEEKLY", "FREQ=SECONDLY"),
    )
    sync()
    assert {
        event["uuid"] for event in workspace_api.get(events).json()
    } == original_occurrences
    assert (
        "1 unsupported"
        in db.execute(
            "SELECT error_description FROM m_external_accounts_v2 WHERE uuid=%s",
            (account["uuid"],),
        ).fetchone()[0]
    )
    # A provider edit that exceeds the byte limit must preserve both the
    # last imported series and the ETag that protects subsequent writes.
    with monkeypatch.context() as limited:
        limited.setattr(calendar_series, "MAX_PROJECTION_BYTES", 800)
        provider[path] = groupware_calendar.Event(
            path,
            '"over-limit"',
            saved.data.replace(
                "BEGIN:VEVENT", "BEGIN:VEVENT\r\nDESCRIPTION:" + "Calendar note " * 16
            ),
        )
        expected = workspace_api.get(events + root["uuid"]).json()
        sync()
        assert workspace_api.get(events + root["uuid"]).json() == expected
        assert {
            event["uuid"] for event in workspace_api.get(events).json()
        } == original_occurrences
        assert (
            db.execute(
                "SELECT etag FROM groupware_calendar_event_bindings WHERE event_uuid = %s",
                (root["uuid"],),
            ).fetchone()[0]
            == saved.etag
        )
    provider[path] = saved
    del provider["/dav/personal/unsupported.ics"]
    # When a finite series falls outside calendar-query, remove expired
    # tiles while retaining the series for direct reads and later edits.
    db.execute(
        "UPDATE m_workspace_calendar_events SET starts_at = now() - interval '367 days', "
        "ends_at = now() - interval '366 days' WHERE series_uuid = %s",
        (root["uuid"],),
    )
    client.events.side_effect = lambda *args: []
    sync()
    assert workspace_api.get(events).json() == []
    assert workspace_api.get(events + root["uuid"]).status_code == 200
    removed = provider.pop(path)
    with monkeypatch.context() as unavailable:
        unavailable.setattr(
            client.retained_series,
            "side_effect",
            groupware_calendar.CalendarHTTPError(503),
        )
        sync()
        assert workspace_api.get(events + root["uuid"]).status_code == 200
    sync()
    assert workspace_api.get(events + root["uuid"]).status_code == 404
    provider[path] = removed
    client.events.side_effect = lambda *args: list(provider.values())
    sync()
    current = workspace_api.get(events + root["uuid"]).json()

    def stale_report(*args):
        snapshot = list(provider.values())
        assert (
            workspace_api.delete(
                events + root["uuid"], headers=_revision(current)
            ).status_code
            == 204
        )
        return snapshot

    client.events.side_effect = stale_report
    sync()
    assert provider == {}
    assert workspace_api.get(events).json() == []


def test_local_refresh_advances_past_invalid_series(workspace_api, db):
    calendar = workspace_api.post(
        "/v1/calendar/calendars/", json={"name": "Local"}
    ).json()
    events = "/v1/calendar/events/"
    roots = [
        workspace_api.post(
            events,
            json={"calendar_uuid": calendar["uuid"], "payload": _series_payload()},
        ).json()["uuid"]
        for _ in range(2)
    ]
    db.execute(
        "UPDATE m_workspace_calendar_events SET series_data = 'invalid', series_refresh_at = now() - interval '1 day' WHERE uuid = %s",
        (roots[0],),
    )
    db.execute(
        "UPDATE m_workspace_calendar_events SET series_refresh_at = now() WHERE uuid = %s",
        (roots[1],),
    )
    before = workspace_api.get(events).json()
    agent = calendar_series.LocalCalendarSeriesAgent()
    agent._iteration()
    agent._iteration()
    assert (
        db.execute(
            "SELECT COUNT(*) FROM m_workspace_calendar_events WHERE calendar_uuid = %s AND series_refresh_at > now()",
            (calendar["uuid"],),
        ).fetchone()[0]
        == 2
    )
    assert sorted(
        workspace_api.get(events).json(), key=lambda event: event["uuid"]
    ) == sorted(before, key=lambda event: event["uuid"])


def test_series_projection_byte_limit_is_atomic(workspace_api, db, monkeypatch):
    calendar = workspace_api.post(
        "/v1/calendar/calendars/", json={"name": "Local"}
    ).json()
    monkeypatch.setattr(calendar_series, "MAX_PROJECTION_BYTES", 800)
    payload = dict(_series_payload(), description="Calendar note " * 16)
    response = workspace_api.post(
        "/v1/calendar/events/",
        json={"calendar_uuid": calendar["uuid"], "payload": payload},
    )
    assert response.status_code == 400
    assert (
        db.execute(
            "SELECT count(*) FROM m_workspace_calendar_events WHERE calendar_uuid = %s",
            (calendar["uuid"],),
        ).fetchone()[0]
        == 0
    )


@pytest.mark.parametrize("all_day", [False, True])
def test_custom_collection_zone_survives_series_edits(
    workspace_api, db, groupware_store, monkeypatch, all_day
):
    account = workspace_api.post(
        "/v1/external_accounts/",
        permissions=ACCOUNT_PERMISSIONS,
        json={
            "provider": "caldav",
            "settings": {
                "url": "https://calendar.example.test/dav/",
                "username": "login",
                "password": "fixture",
            },
        },
    ).json()
    zone_data = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VTIMEZONE
TZID:Custom/Office
BEGIN:STANDARD
DTSTART:19700101T000000
TZOFFSETFROM:+0330
TZOFFSETTO:+0330
END:STANDARD
END:VTIMEZONE
END:VCALENDAR
"""
    client = groupware_calendar.Client(
        mock.Mock(), "https://calendar.example.test/dav/", "login", "fixture"
    )
    monkeypatch.setattr(client, "_property_hrefs", lambda *args: ["/dav/"])

    def properties(*args):
        ns = groupware_calendar.CALDAV
        dav = groupware_calendar.DAV
        zone = xml.Element(ns + "calendar-timezone")
        zone.text = zone_data
        resource = xml.Element(dav + "resourcetype")
        xml.SubElement(resource, ns + "calendar")
        privileges = xml.Element(dav + "current-user-privilege-set")
        xml.SubElement(xml.SubElement(privileges, dav + "privilege"), dav + "all")
        return {
            "/dav/personal/": {
                ns + "calendar-timezone": zone,
                dav + "resourcetype": resource,
                dav + "current-user-privilege-set": privileges,
            }
        }

    monkeypatch.setattr(client, "_propfind", properties)
    today = datetime.datetime.now(datetime.timezone.utc).date()
    local_start = today.strftime("%Y%m%d")
    tomorrow = (today + datetime.timedelta(days=1)).strftime("%Y%m%d")
    bounds = (
        f"DTSTART;VALUE=DATE:{local_start}\nDTEND;VALUE=DATE:{tomorrow}"
        if all_day
        else f"DTSTART:{local_start}T090000\nDURATION:PT1H"
    )
    original = f"BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nUID:custom\n{bounds}\nRRULE:FREQ=DAILY;COUNT=2\nSUMMARY:Original\nEND:VEVENT\nEND:VCALENDAR"
    remote = groupware_calendar.Event("/dav/personal/custom.ics", '"1"', original)

    def put(path, data, *, etag):
        nonlocal remote
        assert etag == remote.etag
        remote = groupware_calendar.Event(path, '"2"', data)
        return remote.etag

    monkeypatch.setattr(client, "put", put)
    monkeypatch.setattr(client, "events", lambda *args: [remote])
    monkeypatch.setattr(groupware_calendar, "Client", lambda *args: client)
    synchronizer = groupware_sync.Synchronizer(
        engines.engine_factory.get_engine(), groupware_store, interval=300
    )

    def sync():
        db.execute(
            "UPDATE groupware_account_credentials SET next_sync_at = now() WHERE external_account_uuid = %s",
            (account["uuid"],),
        )
        assert synchronizer.sync_next()

    sync()
    events = "/v1/calendar/events/"
    rows = sorted(
        workspace_api.get(events).json(), key=lambda event: event["recurrence_id"]
    )
    assert len(rows) == 2
    first = rows[0]
    with monkeypatch.context() as limited:
        limited.setattr(
            calendar_series, "MAX_DOCUMENT_BYTES", len(original.encode()) + 64
        )
        rejected = workspace_api.put(
            events + first["uuid"],
            headers=_revision(first),
            json={"payload": dict(first["payload"], title="Updated")},
        )
        assert rejected.status_code == 400
        assert workspace_api.get(events + first["uuid"]).json() == first
        assert remote.data == original
    response = workspace_api.put(
        events + first["uuid"],
        headers=_revision(first),
        json={"payload": dict(first["payload"], title="Updated")},
    )
    assert response.status_code == 200, response.text
    sync()
    after = workspace_api.get(events + first["uuid"]).json()
    assert after["payload"] == dict(first["payload"], title="Updated")
    components = icalendar.Calendar.from_ical(remote.data).walk("VEVENT")
    override = next(item for item in components if "RECURRENCE-ID" in item)
    assert override.decoded("DTSTART") == (
        today if all_day else datetime.datetime.combine(today, datetime.time(9))
    )


def test_local_all_day_series_accepts_new_time_zone(workspace_api):
    calendar = workspace_api.post(
        "/v1/calendar/calendars/", json={"name": "Local"}
    ).json()
    events = "/v1/calendar/events/"
    start = datetime.datetime.now(datetime.timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    payload = dict(
        _series_payload(),
        time_zone="UTC",
        all_day=True,
        starts_at=start.isoformat().replace("+00:00", "Z"),
        ends_at=(start + datetime.timedelta(days=1)).isoformat().replace("+00:00", "Z"),
    )
    root = workspace_api.post(
        events, json={"calendar_uuid": calendar["uuid"], "payload": payload}
    ).json()
    local_midnight = start - datetime.timedelta(hours=9)
    updated = dict(
        payload,
        time_zone="Asia/Tokyo",
        starts_at=local_midnight.isoformat().replace("+00:00", "Z"),
        ends_at=(local_midnight + datetime.timedelta(days=1))
        .isoformat()
        .replace("+00:00", "Z"),
    )
    response = workspace_api.put(
        events + root["uuid"], headers=_revision(root), json={"payload": updated}
    )
    assert response.status_code == 200
    assert response.json()["payload"]["time_zone"] == "Asia/Tokyo"
    rows = sorted(
        workspace_api.get(events).json(), key=lambda event: event["recurrence_id"]
    )
    assert len(rows) == 3
    assert (
        datetime.datetime.fromisoformat(
            rows[0]["payload"]["starts_at"].replace("Z", "+00:00")
        )
        == local_midnight
    )


def test_all_day_zones_round_trip_on_a_different_caldav_collection(
    workspace_api, caldav_series_account
):
    _, _, provider, _, sync = caldav_series_account
    calendar = workspace_api.get("/v1/calendar/calendars/").json()[0]
    events = "/v1/calendar/events/"
    today = datetime.datetime.now(datetime.timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )

    def payload(zone, offset):
        start = today - datetime.timedelta(hours=offset)
        return {
            "kind": "event",
            "title": "Day",
            "all_day": True,
            "time_zone": zone,
            "starts_at": start.isoformat().replace("+00:00", "Z"),
            "ends_at": (start + datetime.timedelta(days=1))
            .isoformat()
            .replace("+00:00", "Z"),
        }

    tokyo = payload("Asia/Tokyo", 9)
    for rule in ({}, {"recurrence_rule": "FREQ=DAILY;COUNT=2"}):
        created = workspace_api.post(
            events,
            json={"calendar_uuid": calendar["uuid"], "payload": dict(tokyo, **rule)},
        )
        assert created.status_code == 201, created.text
        root = created.json()
        sync()
        fresh = workspace_api.get(events + root["uuid"]).json()
        assert fresh["payload"]["time_zone"] == "Asia/Tokyo"
        assert datetime.datetime.fromisoformat(
            fresh["payload"]["starts_at"].replace("Z", "+00:00")
        ) == today - datetime.timedelta(hours=9)
        path = next(path for path in provider if root["uuid"] in path)
        document = icalendar.Calendar.from_ical(provider[path].data)
        assert document.walk("VEVENT")[0].decoded("DTSTART") == today.date()
    first = min(
        (
            row
            for row in workspace_api.get(events).json()
            if row.get("series_uuid") == root["uuid"]
        ),
        key=lambda row: row["recurrence_id"],
    )
    changed = workspace_api.put(
        events + first["uuid"],
        json={"payload": payload("Pacific/Honolulu", -10)},
        headers=_revision(first),
    )
    assert changed.status_code == 200
    sync()
    fresh = workspace_api.get(events + first["uuid"]).json()
    assert fresh["payload"]["time_zone"] == "Pacific/Honolulu"
    assert datetime.datetime.fromisoformat(
        fresh["payload"]["starts_at"].replace("Z", "+00:00")
    ) == today + datetime.timedelta(hours=10)


def test_local_refresh_skips_calendar_locked_by_an_editor(workspace_api, db):
    roots = []
    for name in ("Editing", "Available"):
        calendar = workspace_api.post(
            "/v1/calendar/calendars/", json={"name": name}
        ).json()
        event = workspace_api.post(
            "/v1/calendar/events/",
            json={"calendar_uuid": calendar["uuid"], "payload": _series_payload()},
        ).json()
        roots.append((calendar["uuid"], event["uuid"]))

    def pending(event_uuid):
        return db.execute(
            "SELECT series_refresh_at <= now() FROM m_workspace_calendar_events WHERE uuid=%s",
            (event_uuid,),
        ).fetchone()[0]

    db.execute(
        "UPDATE m_workspace_calendar_events SET series_refresh_at=now() - interval '1 day' WHERE uuid=%s",
        (roots[0][1],),
    )
    db.execute(
        "UPDATE m_workspace_calendar_events SET series_refresh_at=now() WHERE uuid=%s",
        (roots[1][1],),
    )
    worker = calendar_series.LocalCalendarSeriesAgent()
    with engines.engine_factory.get_engine().session_manager() as editor:
        calendar_models.Calendar.objects.get_one(
            filters={"uuid": filters.EQ(uuid.UUID(roots[0][0]))},
            session=editor,
            locked=True,
        )
        assert not db.execute(
            "SELECT 1 FROM m_workspace_calendars WHERE uuid=%s FOR KEY SHARE SKIP LOCKED",
            (roots[0][0],),
        ).fetchone()
        worker._refresh_next()
        assert pending(roots[0][1])
        assert not pending(roots[1][1])
    worker._refresh_next()
    assert not pending(roots[0][1])


def test_occurrence_ids_remain_reserved_when_a_series_is_hidden(
    workspace_api, caldav_series_account
):
    _, _, provider, _, sync = caldav_series_account
    calendar = workspace_api.get("/v1/calendar/calendars/").json()[0]
    events = "/v1/calendar/events/"
    root = workspace_api.post(
        events, json={"calendar_uuid": calendar["uuid"], "payload": _series_payload()}
    ).json()
    before = {
        item["recurrence_id"]: item["uuid"] for item in workspace_api.get(events).json()
    }
    assert len(before) == 3 and all(
        uuid.UUID(value).version == 8 for value in before.values()
    )
    (path,) = provider
    original = provider[path]
    provider[path] = groupware_calendar.Event(
        path,
        '"cancelled"',
        original.data.replace("BEGIN:VEVENT", "BEGIN:VEVENT\r\nSTATUS:CANCELLED"),
    )
    sync()
    assert workspace_api.get(events).json() == []
    old_id = next(iter(before.values()))
    payload = _series_payload()
    payload.pop("recurrence_rule")
    assert (
        workspace_api.post(
            events,
            json={
                "uuid": old_id,
                "calendar_uuid": calendar["uuid"],
                "payload": payload,
            },
        ).status_code
        == 400
    )
    assert len(provider) == 1
    provider[path] = original
    sync()
    assert {
        item["recurrence_id"]: item["uuid"] for item in workspace_api.get(events).json()
    } == before
    assert workspace_api.get(events + root["uuid"]).status_code == 200


def test_retried_create_preserves_new_provider_exceptions(
    workspace_api, caldav_series_account, monkeypatch
):
    _, _, provider, _, sync = caldav_series_account
    calendar = workspace_api.get("/v1/calendar/calendars/").json()[0]
    events = "/v1/calendar/events/"
    payload = _series_payload()
    request = {
        "uuid": str(uuid.uuid4()),
        "calendar_uuid": calendar["uuid"],
        "payload": payload,
    }
    with monkeypatch.context() as failed:
        failed.setattr(
            groupware_caldav_write,
            "write_event_binding",
            mock.Mock(side_effect=ra_exceptions.ValidationErrorException),
        )
        assert workspace_api.post(events, json=request).status_code == 400
    (path,) = provider
    original = provider[path]
    excluded = datetime.datetime.fromisoformat(
        payload["starts_at"].replace("Z", "+00:00")
    ).strftime("%Y%m%dT%H%M%SZ")
    edited = groupware_calendar.Event(
        path,
        '"excepted"',
        original.data.replace("BEGIN:VEVENT", "BEGIN:VEVENT\r\nEXDATE:" + excluded),
    )
    provider[path] = edited
    assert workspace_api.post(events, json=request).status_code == 412
    assert provider[path] == edited
    assert workspace_api.get(events).json() == []
    sync()
    assert len(workspace_api.get(events).json()) == 2


def test_local_series_ids_can_be_restored_from_the_calendar_seed(workspace_api, db):
    calendar = workspace_api.post(
        "/v1/calendar/calendars/", json={"name": "Local"}
    ).json()
    assert "occurrence_seed" not in calendar
    seed = db.execute(
        "SELECT occurrence_seed FROM m_workspace_calendars WHERE uuid=%s",
        (calendar["uuid"],),
    ).fetchone()[0]
    # Other application-defined UUIDv8 subtypes remain available to clients.
    root_id = uuid.UUID("abcd0000-0000-8000-8000-000000000001")
    events = "/v1/calendar/events/"
    request = {
        "uuid": str(root_id),
        "calendar_uuid": calendar["uuid"],
        "payload": _series_payload(),
    }
    for _ in range(2):
        response = workspace_api.post(events, json=request)
        assert response.status_code == 201
        rows = workspace_api.get(events).json()
        assert len(rows) == 3
        assert all(
            uuid.UUID(row["uuid"])
            == calendar_series._occurrence_id(seed, root_id, row["recurrence_id"])
            for row in rows
        )
        assert (
            workspace_api.delete(
                events + str(root_id), headers=_revision(response.json())
            ).status_code
            == 204
        )
        assert (
            db.execute(
                "SELECT count(*) FROM m_workspace_calendar_events WHERE calendar_uuid=%s",
                (calendar["uuid"],),
            ).fetchone()[0]
            == 0
        )


def test_moving_occurrence_beyond_window_commits_provider_override(
    workspace_api, caldav_series_account
):
    _, _, provider, _, sync = caldav_series_account
    calendar = workspace_api.get("/v1/calendar/calendars/").json()[0]
    events = "/v1/calendar/events/"
    root = workspace_api.post(
        events, json={"calendar_uuid": calendar["uuid"], "payload": _series_payload()}
    ).json()
    original = min(
        workspace_api.get(events).json(), key=lambda event: event["recurrence_id"]
    )
    moved = dict(original["payload"], title="Next year")
    for field in ("starts_at", "ends_at"):
        time = datetime.datetime.fromisoformat(moved[field].replace("Z", "+00:00"))
        moved[field] = (
            (time + datetime.timedelta(days=400))
            .isoformat(timespec="microseconds")
            .replace("+00:00", "Z")
        )
    response = workspace_api.put(
        events + original["uuid"], headers=_revision(original), json={"payload": moved}
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["uuid"] == original["uuid"] and result["series_uuid"] == root["uuid"]
    assert result["recurrence_id"] == original["recurrence_id"]
    assert result["payload"] == moved
    assert result["updated_at"] != original["updated_at"]
    sync()
    assert len(workspace_api.get(events).json()) == 2
    assert workspace_api.get(events + original["uuid"]).status_code == 404
    (remote,) = provider.values()
    override = next(
        item
        for item in icalendar.Calendar.from_ical(remote.data).walk("VEVENT")
        if "RECURRENCE-ID" in item
    )
    assert override.decoded("DTSTART") == datetime.datetime.fromisoformat(
        moved["starts_at"].replace("Z", "+00:00")
    )


@pytest.mark.parametrize("series", [False, True])
def test_inherited_all_day_edit_rejects_non_midnight_bounds(
    workspace_api, caldav_series_account, series
):
    _, _, provider, _, sync = caldav_series_account
    calendar = workspace_api.get("/v1/calendar/calendars/").json()[0]
    events = "/v1/calendar/events/"
    start = datetime.datetime.now(datetime.timezone.utc).replace(
        hour=15, minute=0, second=0, microsecond=0
    )
    payload = {
        "kind": "event",
        "title": "Tokyo day",
        "time_zone": "Asia/Tokyo",
        "all_day": True,
        "starts_at": start.isoformat().replace("+00:00", "Z"),
        "ends_at": (start + datetime.timedelta(days=1))
        .isoformat()
        .replace("+00:00", "Z"),
    }
    if series:
        payload["recurrence_rule"] = "FREQ=DAILY;COUNT=2"
    root = workspace_api.post(
        events, json={"calendar_uuid": calendar["uuid"], "payload": payload}
    ).json()
    sync()
    before = workspace_api.get(events + root["uuid"]).json()
    source = dict(provider)
    edit = dict(payload)
    del edit["all_day"]
    del edit["time_zone"]
    edit["title"] = "Edited"
    invalid = dict(
        edit,
        starts_at=(start + datetime.timedelta(hours=2))
        .isoformat()
        .replace("+00:00", "Z"),
    )
    response = workspace_api.put(
        events + root["uuid"], headers=_revision(before), json={"payload": invalid}
    )
    assert response.status_code == 400
    assert provider == source
    assert workspace_api.get(events + root["uuid"]).json() == before
    response = workspace_api.put(
        events + root["uuid"], headers=_revision(before), json={"payload": edit}
    )
    assert response.status_code == 200
    assert response.json()["payload"]["all_day"] is True
    assert response.json()["payload"]["time_zone"] == "Asia/Tokyo"
    sync()
    current = workspace_api.get(events + root["uuid"]).json()
    assert current["payload"]["title"] == "Edited"
    assert (
        current["payload"]["time_zone"] == "Asia/Tokyo"
        and current["payload"]["all_day"]
    )
    assert current["payload"]["starts_at"] == before["payload"]["starts_at"]
