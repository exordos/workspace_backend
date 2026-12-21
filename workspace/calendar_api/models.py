# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import datetime
import typing

import restalchemy.common.exceptions as exceptions
import restalchemy.dm.models as models
import restalchemy.dm.properties as properties
import restalchemy.dm.types as types
import restalchemy.dm.types_dynamic as types_dynamic
from restalchemy.storage.sql import orm

from workspace.common import types as common_types


class EventTimestamp(types.UTCDateTimeZ):
    def from_simple_type(self, value: str | datetime.datetime) -> datetime.datetime:
        if isinstance(value, str) and ("T" not in value or not value.endswith("Z")):
            raise ValueError("Expected a UTC timestamp ending in Z")
        return super().from_simple_type(value)

    def to_simple_type(self, value: datetime.datetime) -> str:
        return self.dump_value(value)


class EventPayload(types_dynamic.AbstractKindModel):
    KIND = "event"

    title = properties.property(
        types.String(min_length=1, max_length=1024), required=True
    )
    description = properties.property(types.AllowNone(types.String()), default=None)
    location = properties.property(
        types.AllowNone(types.String(max_length=2048)), default=None
    )
    starts_at = properties.property(EventTimestamp(), required=True)
    ends_at = properties.property(EventTimestamp(), required=True)

    def validate(self) -> None:
        super().validate()
        if self.ends_at <= self.starts_at:
            raise exceptions.ValidationErrorException()


EVENT_PAYLOAD_TYPE = types_dynamic.KindModelSelectorType(
    types_dynamic.KindModelType(EventPayload),
)


class CalendarResource(
    models.ModelWithUUID, models.ModelWithProject, models.ModelWithTimestamp
):
    pass


class Calendar(CalendarResource, orm.SQLStorableMixin):
    __tablename__ = "m_workspace_internal_calendars"

    owner_user_uuid = properties.property(types.UUID(), required=True, read_only=True)
    name = properties.property(
        types.String(min_length=1, max_length=256), required=True
    )
    primary = properties.property(types.Boolean(), default=False, read_only=True)
    read_only = properties.property(types.Boolean(), default=False, read_only=True)


class CalendarParticipant(
    models.ModelWithUUID, models.ModelWithProject, orm.SQLStorableMixin
):
    __tablename__ = "m_workspace_calendar_participants"


class Participants(types.TypedList):
    def __init__(self) -> None:
        super().__init__(types.UUID())

    def from_simple_type(self, value: typing.Any) -> list:
        if not isinstance(value, list):
            raise exceptions.ValidationErrorException()
        try:
            people = super().from_simple_type(value)
        except (AttributeError, TypeError, ValueError) as error:
            raise exceptions.ValidationErrorException() from error
        if len(people) != len(set(people)):
            raise exceptions.ValidationErrorException()
        return people


class CalendarEvent(CalendarResource, orm.SQLStorableWithJSONFieldsMixin):
    __tablename__ = "m_workspace_internal_calendar_events"
    __jsonfields__ = {"payload"}

    owner_user_uuid = properties.property(types.UUID(), required=True, read_only=True)
    calendar_uuid = properties.property(types.UUID(), required=True)
    participant_uuids = properties.property(Participants(), default=list)
    participants_can_edit = properties.property(
        common_types.StrictBoolean(), default=False
    )
    payload = properties.property(EVENT_PAYLOAD_TYPE, required=True)
    starts_at = properties.property(types.UTCDateTimeZ(), required=True, read_only=True)
    ends_at = properties.property(types.UTCDateTimeZ(), required=True, read_only=True)


class CalendarAgenda(CalendarEvent):
    __tablename__ = "m_workspace_calendar_agenda"

    viewer_uuid = properties.property(types.UUID(), read_only=True, required=True)


def event_times(payload: EventPayload) -> dict[str, typing.Any]:
    return {"starts_at": payload.starts_at, "ends_at": payload.ends_at}
