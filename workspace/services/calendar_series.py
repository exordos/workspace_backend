# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import collections.abc
import copy
import datetime
import hmac
import json
import logging
import typing
import uuid
import zoneinfo

import icalendar
import recurring_ical_events
from gcl_looper.services import basic
from restalchemy.common import exceptions
from restalchemy.dm import filters
from restalchemy.storage.sql import engines

from workspace.calendar_api import models
from workspace.messenger_api import events as workspace_events
from workspace.services import groupware_content


FIELDS = {"RRULE", "RDATE", "EXRULE", "EXDATE", "RECURRENCE-ID"}
SPAN = datetime.timedelta(days=365)
MAX_DURATION = datetime.timedelta(days=366)
MAX_DOCUMENT_BYTES = 1024 * 1024
MAX_OCCURRENCES = 2000
MAX_HISTORY_INTERVALS = 36_525
MAX_PROJECTION_BYTES = 8 * 1024 * 1024
LOG = logging.getLogger(__name__)


def document_master(document: icalendar.Calendar) -> icalendar.Component:
    events = document.walk("VEVENT")
    masters = [event for event in events if "RECURRENCE-ID" not in event]
    if (
        len(masters) != 1
        or "UID" not in masters[0]
        or any(item.get("UID") != masters[0]["UID"] for item in events)
    ):
        raise ValueError("Invalid calendar series")
    return masters[0]


def validate_document_size(data: str | bytes) -> None:
    if len(data) > MAX_DOCUMENT_BYTES or (
        isinstance(data, str) and len(data.encode("utf-8")) > MAX_DOCUMENT_BYTES
    ):
        raise ValueError("Calendar series exceeds the document byte limit")


def recurring_document(data: str) -> icalendar.Calendar | None:
    document = icalendar.Calendar.from_ical(data)
    if any(item.keys() & FIELDS for item in document.walk("VEVENT")):
        validate_document_size(data)
        document_master(document)
        return document
    return None


def series_payload(
    document: icalendar.Calendar, zone: datetime.tzinfo
) -> models.EventPayload | None:
    master = document_master(document)
    payload = groupware_content.event_payload(master, zone)
    if payload is None:
        return None
    rule = master.get("RRULE")
    if rule is not None:
        payload.recurrence_rule = rule.to_ical().decode("ascii")
    if not payload.all_day:
        payload.time_zone = groupware_content.event_timezone(master, zone)
    return payload


def _key(value: datetime.date) -> str:
    if isinstance(value, datetime.datetime) and value.tzinfo is not None:
        value = value.astimezone(datetime.timezone.utc)
    return value.isoformat()


def _projection_document(
    document: icalendar.Calendar,
    master: icalendar.Component,
    start: datetime.datetime,
) -> icalendar.Calendar | None:
    rule = master.get("RRULE")
    if rule is None or rule["FREQ"][0] not in ("DAILY", "WEEKLY"):
        return document
    if not isinstance(master, icalendar.Event):
        raise ValueError("Invalid calendar event")
    stride = int(rule.get("INTERVAL", [1])[0])
    if rule["FREQ"][0] == "WEEKLY":
        stride *= 7
    first = master.decoded("DTSTART")
    # Include overlapping events and civil dates in every supported zone.
    elapsed_days = start.toordinal() - first.toordinal() - master.duration.days - 3
    skip = elapsed_days // stride
    if skip <= MAX_HISTORY_INTERVALS:
        return document
    if (
        rule.keys() - {"FREQ", "INTERVAL", "COUNT", "UNTIL", "WKST"}
        or len(document.walk("VEVENT")) != 1
        or "RDATE" in master
        or "EXDATE" in master
        or any(
            "TZID" in master[field].params
            for field in ("DTSTART", "DTEND")
            if field in master
        )
    ):
        raise ValueError("Calendar rule exceeds the supported recurrence history")
    if "COUNT" in rule and skip >= int(rule["COUNT"][0]):
        return None
    # Only the query copy advances. The stored DTSTART, COUNT and original
    # recurrence identities remain intact for provider writes and later windows.
    projection = copy.deepcopy(document)
    event = document_master(projection)
    shift = datetime.timedelta(days=skip * stride)
    for field in ("DTSTART", "DTEND"):
        if field in event:
            value = event.decoded(field)
            event.pop(field)
            event.add(field, value + shift)
    if (
        "UNTIL" in rule
        and rule["UNTIL"][0].toordinal() < event.decoded("DTSTART").toordinal()
    ):
        return None
    if "COUNT" in rule:
        projected_rule = event.get("RRULE")
        projected_rule["COUNT"] = [int(rule["COUNT"][0]) - skip]
    return projection


def _occurrences(
    document: icalendar.Calendar,
    zone: datetime.tzinfo,
    start: datetime.datetime,
    end: datetime.datetime,
) -> dict[str, models.EventPayload]:
    master = document_master(document)
    if master.get("STATUS") == "CANCELLED":
        return {}
    for component in document.walk("VEVENT"):
        if isinstance(component, icalendar.Event):
            if ("DTSTART" in component and component.duration > MAX_DURATION) or any(
                end is not None and end - start > MAX_DURATION
                for start, end in component.rdates
            ):
                raise ValueError("Recurring event duration exceeds the supported limit")
        if "EXRULE" in component:
            raise ValueError("Legacy EXRULE is unsupported")
        rule = component.get("RRULE")
        if rule is not None:
            models.validate_recurrence_rule(rule)
    projection = _projection_document(document, master, start)
    if projection is None:
        return {}
    query = recurring_ical_events.of(projection)
    result: dict[str, models.EventPayload] = {}
    remaining_bytes = MAX_PROJECTION_BYTES
    # Use calendar-local bounds for floating times and dates. Chunk the
    # query so its memory use is independent of the full two-year window.
    cursor = start.astimezone(zone)
    stop = end.astimezone(zone)
    if any(groupware_content.ALL_DAY_ZONE in item for item in document.walk("VEVENT")):
        # The query compares DATEs in the collection zone. Two civil zones
        # can differ by more than a day; filter on actual UTC bounds below.
        cursor -= datetime.timedelta(days=2)
        stop += datetime.timedelta(days=2)
    while cursor < stop:
        boundary = min(cursor + datetime.timedelta(days=28), stop)
        for component in query.between(cursor, boundary):
            payload = groupware_content.event_payload(component, zone)
            if payload is None or payload.starts_at >= end or payload.ends_at <= start:
                continue
            key = _key(component.decoded("RECURRENCE-ID"))
            if key in result:
                continue
            if len(result) >= MAX_OCCURRENCES:
                raise ValueError("Too many occurrences in the calendar window")
            if len(payload.description or "") <= remaining_bytes:
                data = models.EVENT_PAYLOAD_TYPE.to_simple_type(payload)
                remaining_bytes -= len(
                    json.dumps(data, ensure_ascii=False).encode("utf-8")
                )
            else:
                remaining_bytes = -1
            if remaining_bytes < 0:
                raise ValueError("Calendar series exceeds the projection byte limit")
            result[key] = payload
        cursor = boundary
    return result


def event_zone(event: models.CalendarEvent) -> datetime.tzinfo:
    return (
        zoneinfo.ZoneInfo(event.payload.time_zone)
        if event.payload.time_zone
        else datetime.timezone.utc
    )


def apply_payload(event: models.CalendarEvent, payload: models.EventPayload) -> bool:
    if models.EVENT_PAYLOAD_TYPE.to_simple_type(
        event.payload
    ) == models.EVENT_PAYLOAD_TYPE.to_simple_type(payload):
        return False
    event.payload = payload
    for name, value in models.event_times(payload).items():
        event.properties[name].set_value_force(value)
    return True


def children(
    session: typing.Any, series: models.CalendarEvent
) -> list[models.CalendarEvent]:
    return models.CalendarEvent.objects.get_all(
        filters={
            "project_id": filters.EQ(series.project_id),
            "owner_user_uuid": filters.EQ(series.owner_user_uuid),
            "series_uuid": filters.EQ(series.uuid),
        },
        session=session,
    )


# RFC 9562 UUIDv8 leaves the application layout to its issuer. Only this
# subtype is reserved; other client-supplied UUIDs retain their meaning.
_OCCURRENCE_PREFIX = b"WS"


def _occurrence_id(
    seed: uuid.UUID, series_uuid: uuid.UUID, recurrence_id: str
) -> uuid.UUID:
    digest = hmac.digest(
        seed.bytes, series_uuid.bytes + recurrence_id.encode("ascii"), "sha256"
    )
    raw = bytearray(digest[:16])
    raw[:2] = _OCCURRENCE_PREFIX
    raw[6] = (raw[6] & 0x0F) | 0x80  # UUIDv8
    raw[8] = (raw[8] & 0x3F) | 0x80  # RFC variant
    return uuid.UUID(bytes=bytes(raw))


def reserved_occurrence_id(event_uuid: uuid.UUID) -> bool:
    return event_uuid.version == 8 and event_uuid.bytes.startswith(_OCCURRENCE_PREFIX)


def replace_occurrences(
    session: typing.Any,
    series: models.CalendarEvent,
    document: icalendar.Calendar | None,
    zone: datetime.tzinfo,
    emit: collections.abc.Callable[[models.CalendarEvent, str], None],
    now: datetime.datetime | None = None,
) -> None:
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    desired = (
        _occurrences(document, zone, now - SPAN, now + SPAN)
        if document is not None
        else {}
    )
    existing = {event.recurrence_id: event for event in children(session, series)}
    new_keys = desired.keys() - existing.keys()
    new_ids = {}
    if new_keys:
        row = session.execute(
            "SELECT occurrence_seed FROM m_workspace_calendars WHERE uuid = %s",
            (series.calendar_uuid,),
        ).fetchone()
        new_ids = {
            key: _occurrence_id(row["occurrence_seed"], series.uuid, key)
            for key in new_keys
        }
    for key, payload in desired.items():
        event = existing.pop(key, None)
        if event is None:
            event = models.CalendarEvent(
                uuid=new_ids[key],
                owner_user_uuid=series.owner_user_uuid,
                project_id=series.project_id,
                calendar_uuid=series.calendar_uuid,
                series_uuid=series.uuid,
                recurrence_id=key,
                payload=payload,
                **models.event_times(payload),
            )
            event.insert(session=session)
            emit(event, "created")
        elif apply_payload(event, payload):
            event.update(session=session)
            emit(event, "updated")
    for event in existing.values():
        event.delete(session=session)
        emit(event, "deleted")


def create_document(
    event: models.CalendarEvent, zone: datetime.tzinfo
) -> icalendar.Calendar:
    document = icalendar.Calendar.from_ical(
        groupware_content.compose_event(event.uuid, event.payload, zone=zone)
    )
    master = document_master(document)
    master.add("RRULE", icalendar.vRecur.from_ical(event.payload.recurrence_rule))
    return document


def edit_document(
    series: models.CalendarEvent,
    occurrence: models.CalendarEvent | None,
    payload: models.EventPayload | None,
    zone: datetime.tzinfo,
) -> tuple[icalendar.Calendar, icalendar.Component]:
    document = icalendar.Calendar.from_ical(series.series_data)
    master = document_master(document)
    if occurrence is None:
        if payload is None:
            raise ValueError("Missing series payload")
        groupware_content.write_event_payload(master, payload, zone)
        if payload.recurrence_rule is not None:
            master["RRULE"] = icalendar.vRecur.from_ical(payload.recurrence_rule)
        groupware_content.add_timezone(document, master)
        return document, master

    if payload is not None and payload.recurrence_rule is not None:
        raise exceptions.ValidationErrorException()
    moved = next(
        (
            component
            for component in document.walk("VEVENT")
            if "RECURRENCE-ID" in component
            and _key(component.decoded("RECURRENCE-ID")) == occurrence.recurrence_id
        ),
        None,
    )
    if moved is None:
        moved = copy.deepcopy(master)
        for field in FIELDS:
            moved.pop(field, None)
        if len(occurrence.recurrence_id) == 10:
            original_start = datetime.date.fromisoformat(occurrence.recurrence_id)
        else:
            original_start = datetime.datetime.fromisoformat(occurrence.recurrence_id)
            if master["DTSTART"].params.get("TZID") and original_start.tzinfo:
                original_start = original_start.astimezone(
                    master.decoded("DTSTART").tzinfo
                )
        moved.add("RECURRENCE-ID", original_start)
        document.add_component(moved)
    if payload is None:
        groupware_content.write_event_payload(moved, occurrence.payload, zone)
        moved["STATUS"] = icalendar.vText("CANCELLED")
    else:
        groupware_content.write_event_payload(moved, payload, zone)
        groupware_content.add_timezone(document, moved)
    return document, moved


def next_refresh() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)


class LocalCalendarSeriesAgent(basic.BasicService):
    def _iteration(self) -> None:
        try:
            self._refresh_next()
        except Exception as error:
            LOG.error("Local calendar series refresh failed (%s)", type(error).__name__)

    def _refresh_next(self) -> None:
        with engines.engine_factory.get_engine().session_manager() as session:
            # An editor locks the calendar before the series. Inserting a
            # new occurrence needs a key-share lock on that same calendar.
            row = session.execute("""
                SELECT series.uuid FROM m_workspace_calendar_events series
                JOIN m_workspace_calendars calendar ON calendar.uuid = series.calendar_uuid
                WHERE series.series_refresh_at <= now()
                ORDER BY series.series_refresh_at, series.uuid
                LIMIT 1
                FOR KEY SHARE OF calendar SKIP LOCKED
                FOR UPDATE OF series SKIP LOCKED
                """).fetchone()
            if row is None:
                return

            def emit(event: models.CalendarEvent, action: str) -> None:
                workspace_events.create_external_resource_event(
                    event.project_id,
                    event.owner_user_uuid,
                    event,
                    f"calendar.event.{action}",
                    hidden_fields=(
                        "owner_user_uuid",
                        "starts_at",
                        "ends_at",
                        "series_data",
                        "series_refresh_at",
                    ),
                    session=session,
                )

            session.execute("SAVEPOINT refresh_series")
            try:
                series = models.CalendarEvent.objects.get_one(
                    filters={"uuid": filters.EQ(row["uuid"])}, session=session
                )
                document = icalendar.Calendar.from_ical(series.series_data)
                replace_occurrences(session, series, document, event_zone(series), emit)
            except Exception as error:
                session.execute("ROLLBACK TO SAVEPOINT refresh_series")
                refresh_at = datetime.datetime.now(
                    datetime.timezone.utc
                ) + datetime.timedelta(hours=1)
                LOG.error(
                    "Deferring calendar series %s (%s)",
                    row["uuid"],
                    type(error).__name__,
                )
            else:
                refresh_at = next_refresh()
            session.execute("RELEASE SAVEPOINT refresh_series")
            session.execute(
                """
                UPDATE m_workspace_calendar_events SET series_refresh_at = %s WHERE uuid = %s
                """,
                (refresh_at, row["uuid"]),
            )
