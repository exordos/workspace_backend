# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import contextlib
import datetime
import http
import typing
import uuid
import zoneinfo

import icalendar
import requests
from restalchemy.common import exceptions

from workspace.calendar_api import models
from workspace.services import calendar_series
from workspace.services import groupware_calendar
from workspace.services import groupware_content
from workspace.services import groupware_credentials


_CALDAV_ERRORS = (
    groupware_calendar.CalendarError,
    requests.RequestException,
    ValueError,
    OSError,
)


class CalendarRevisionConflict(exceptions.RestAlchemyException):
    message = "Calendar event changed; reload it before retrying"
    code = 412


def created_event_uuid(remote: groupware_calendar.Event) -> uuid.UUID | None:
    name = remote.path.rsplit("/", 1)[-1]
    if not name.startswith("workspace-") or not name.endswith(".ics"):
        return None
    try:
        event_uuid = uuid.UUID(name[len("workspace-") : -len(".ics")])
        item = calendar_series.document_master(
            icalendar.Calendar.from_ical(remote.data)
        )
    except ValueError:
        return None
    if (
        name == f"workspace-{event_uuid}.ics"
        and str(item.get("UID")) == f"workspace-{event_uuid}"
    ):
        return event_uuid
    return None


def binding(session: typing.Any, calendar_uuid: uuid.UUID) -> typing.Any:
    return session.execute(
        "SELECT remote_path, timezone_data FROM groupware_calendar_bindings WHERE calendar_uuid = %s",
        (calendar_uuid,),
    ).fetchone()


def calendar_zone(
    session: typing.Any,
    event: models.CalendarEvent,
    requested_timezone: str | None = None,
) -> datetime.tzinfo:
    location = binding(session, event.calendar_uuid)
    if location is None:
        if requested_timezone:
            return zoneinfo.ZoneInfo(requested_timezone)
        return calendar_series.event_zone(event)
    return groupware_calendar.collection_timezone(location["timezone_data"])


def _mark_written(session: typing.Any, calendar: models.Calendar) -> None:
    session.execute(
        "UPDATE groupware_calendar_bindings SET last_write_at = clock_timestamp() WHERE calendar_uuid = %s",
        (calendar.uuid,),
    )


def write_event_binding(
    session: typing.Any, event: models.CalendarEvent, remote: groupware_calendar.Event
) -> None:
    session.execute(
        """
        INSERT INTO groupware_calendar_event_bindings (event_uuid, calendar_uuid, remote_path, etag, data)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (event_uuid) DO UPDATE SET etag = excluded.etag, data = excluded.data
        """,
        (event.uuid, event.calendar_uuid, remote.path, remote.etag, remote.data),
    )


@contextlib.contextmanager
def _client(
    session: typing.Any, calendar: models.Calendar, *, report_conflict: bool = False
) -> typing.Iterator[groupware_calendar.Client]:
    row = session.execute(
        """
        SELECT settings FROM m_external_accounts_v2
        WHERE uuid = %s AND project_id = %s AND owner_user_uuid = %s
          AND provider = 'caldav' AND NOT disabled AND status = 'active'
        """,
        (calendar.external_account_uuid, calendar.project_id, calendar.owner_user_uuid),
    ).fetchone()
    store = groupware_credentials.configured_store()
    if row is None or store is None:
        raise exceptions.ValidationErrorException()
    password = store.load(session, calendar.external_account_uuid, "calendar")
    if password is None:
        raise exceptions.ValidationErrorException()
    settings = row["settings"]
    try:
        with requests.Session() as http_session:
            yield groupware_calendar.Client(
                http_session, settings["url"], settings["username"], password
            )
    except groupware_calendar.CalendarHTTPError as error:
        if report_conflict and error.status == http.HTTPStatus.PRECONDITION_FAILED:
            raise CalendarRevisionConflict() from None
        raise exceptions.ValidationErrorException() from None
    except _CALDAV_ERRORS:
        raise exceptions.ValidationErrorException() from None


def _acknowledged_event(
    client: groupware_calendar.Client, path: str, data: str, tag: str | None
) -> groupware_calendar.Event:
    if not tag:
        with contextlib.suppress(*_CALDAV_ERRORS):
            remote = client.get(path)
            if _event_components(remote.data) == _event_components(data):
                return remote
    return groupware_calendar.Event(path, tag or "", data)


def create(
    session: typing.Any, calendar: models.Calendar, event: models.CalendarEvent
) -> None:
    location = binding(session, calendar.uuid)
    if location is None:
        return
    with _client(session, calendar) as client:
        path = location["remote_path"].rstrip("/") + f"/workspace-{event.uuid}.ics"
        zone = groupware_calendar.collection_timezone(location["timezone_data"])
        data = event.series_data or groupware_content.compose_event(
            event.uuid, event.payload, zone=zone
        )
        try:
            tag = client.put(path, data, etag=None)
        except (
            groupware_calendar.CalendarHTTPError,
            requests.RequestException,
            OSError,
        ) as error:
            if isinstance(error, groupware_calendar.CalendarHTTPError) and (
                error.status != http.HTTPStatus.PRECONDITION_FAILED
            ):
                raise
            remote = client.get(path)
            if created_event_uuid(remote) != event.uuid:
                raise error
            if event.series_data is not None:
                if _event_components(remote.data) != _event_components(data):
                    raise CalendarRevisionConflict()
            else:
                parsed = groupware_content.parse_event(remote.data, zone)
                if parsed is None or models.EVENT_PAYLOAD_TYPE.to_simple_type(
                    parsed
                ) != models.EVENT_PAYLOAD_TYPE.to_simple_type(event.payload):
                    raise error
        else:
            remote = _acknowledged_event(client, path, data, tag)
    write_event_binding(session, event, remote)
    _mark_written(session, calendar)


def _event_binding(
    session: typing.Any, event: models.CalendarEvent, client: groupware_calendar.Client
) -> groupware_calendar.Event:
    row = session.execute(
        """
        SELECT remote_path, etag, data FROM groupware_calendar_event_bindings
        WHERE event_uuid = %s AND calendar_uuid = %s
        """,
        (event.uuid, event.calendar_uuid),
    ).fetchone()
    if row is None:
        raise exceptions.ValidationErrorException()
    if row["etag"]:
        return groupware_calendar.Event(row["remote_path"], row["etag"], row["data"])
    # The last PUT succeeded but its ETag could not be read. Only adopt
    # a fresh validator if the server still has the acknowledged version.
    remote = client.get(row["remote_path"])
    if _event_components(remote.data) != _event_components(row["data"]):
        raise groupware_calendar.CalendarHTTPError(http.HTTPStatus.PRECONDITION_FAILED)
    return remote


def _check_scheduling(data: str) -> None:
    if any(
        "ATTENDEE" in item for item in icalendar.Calendar.from_ical(data).walk("VEVENT")
    ):
        raise ValueError("Editing invitations requires scheduling support")


def _event_components(data: str) -> list[bytes]:
    document = icalendar.Calendar.from_ical(data)
    for event in document.walk("VEVENT"):
        for field in ("DTSTAMP", "LAST-MODIFIED", "CREATED"):
            event.pop(field, None)
    parts = sorted(item.to_ical() for item in document.subcomponents)
    document.subcomponents = []
    return [document.to_ical(), *parts]


def update(
    session: typing.Any,
    calendar: models.Calendar,
    event: models.CalendarEvent,
    *,
    report_conflict: bool = False,
) -> None:
    location = binding(session, calendar.uuid)
    if location is None:
        return
    with _client(session, calendar, report_conflict=report_conflict) as client:
        source = _event_binding(session, event, client)
        _check_scheduling(source.data)
        path = source.path
        data = event.series_data or groupware_content.compose_event(
            event.uuid,
            event.payload,
            source.data,
            zone=groupware_calendar.collection_timezone(location["timezone_data"]),
        )
        try:
            tag = client.put(path, data, etag=source.etag)
        except (requests.RequestException, OSError):
            remote = client.get(path)
            if _event_components(remote.data) != _event_components(data):
                raise
        else:
            remote = _acknowledged_event(client, path, data, tag)
    write_event_binding(session, event, remote)
    _mark_written(session, calendar)


def delete(
    session: typing.Any,
    calendar: models.Calendar,
    event: models.CalendarEvent,
    *,
    report_conflict: bool = False,
) -> None:
    if binding(session, calendar.uuid) is None:
        return
    with _client(session, calendar, report_conflict=report_conflict) as client:
        source = _event_binding(session, event, client)
        _check_scheduling(source.data)
        if event.series_data is None:
            groupware_content.editable_event(source.data)
        client.delete(source.path, etag=source.etag)
    _mark_written(session, calendar)


def rename_calendar(session: typing.Any, calendar: models.Calendar, name: str) -> None:
    location = binding(session, calendar.uuid)
    if location is not None:
        with _client(session, calendar) as client:
            client.rename_calendar(location["remote_path"], name)
        _mark_written(session, calendar)
