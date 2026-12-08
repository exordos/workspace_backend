# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import datetime
import typing
import zoneinfo

import icalendar
from restalchemy.common import exceptions
from restalchemy.dm import models
from restalchemy.dm import properties
from restalchemy.dm import types
from restalchemy.dm import types_dynamic
from restalchemy.storage.sql import orm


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

    recurrence_rule = properties.property(
        types.AllowNone(types.String(min_length=1, max_length=1024)), default=None
    )
    time_zone = properties.property(
        types.AllowNone(types.String(min_length=1, max_length=128)), default=None
    )
    all_day = properties.property(types.AllowNone(types.Boolean()), default=None)

    def validate(self) -> None:
        super().validate()
        if self.ends_at <= self.starts_at:
            raise exceptions.ValidationErrorException()
        try:
            if self.time_zone:
                self.validate_day_bounds(zoneinfo.ZoneInfo(self.time_zone))
            if self.recurrence_rule is not None:
                if "\n" in self.recurrence_rule or "\r" in self.recurrence_rule:
                    raise ValueError("Invalid recurrence rule")
                rule = icalendar.vRecur.from_ical(self.recurrence_rule)
                validate_recurrence_rule(rule)
        except (ValueError, zoneinfo.ZoneInfoNotFoundError):
            raise exceptions.ValidationErrorException() from None

    def validate_day_bounds(self, zone: datetime.tzinfo) -> None:
        if self.all_day and any(
            value.astimezone(zone).time() != datetime.time()
            for value in (self.starts_at, self.ends_at)
        ):
            raise exceptions.ValidationErrorException()


def validate_recurrence_rule(rule: icalendar.vRecur) -> None:
    if not isinstance(rule, icalendar.vRecur) or rule.get("FREQ") not in (
        ["DAILY"],
        ["WEEKLY"],
        ["MONTHLY"],
        ["YEARLY"],
    ):
        raise ValueError("Unsupported recurrence frequency")
    if any(
        int(value) <= 0
        for field in ("INTERVAL", "COUNT")
        for value in rule.get(field, [])
    ):
        raise ValueError("Recurrence interval and count must be positive")
    # Keep expansion per date bounded, including for imported rules.
    if any(
        len(rule.get(field, [])) > 1 for field in ("BYHOUR", "BYMINUTE", "BYSECOND")
    ):
        raise ValueError("Multiple times per day are unsupported")


EVENT_PAYLOAD_TYPE = types_dynamic.KindModelSelectorType(
    types_dynamic.KindModelType(EventPayload),
)


class OwnedResource(
    models.ModelWithUUID, models.ModelWithProject, models.ModelWithTimestamp
):
    owner_user_uuid = properties.property(types.UUID(), required=True, read_only=True)


class Calendar(OwnedResource, orm.SQLStorableMixin):
    __tablename__ = "m_workspace_calendars"

    external_account_uuid = properties.property(
        types.AllowNone(types.UUID()),
        default=None,
    )
    name = properties.property(
        types.String(min_length=1, max_length=256), required=True
    )
    primary = properties.property(types.Boolean(), default=False, read_only=True)
    read_only = properties.property(types.Boolean(), default=False, read_only=True)


class CalendarEvent(OwnedResource, orm.SQLStorableWithJSONFieldsMixin):
    __tablename__ = "m_workspace_calendar_events"
    __jsonfields__ = {"payload"}

    calendar_uuid = properties.property(types.UUID(), required=True)
    payload = properties.property(EVENT_PAYLOAD_TYPE, required=True)
    starts_at = properties.property(types.UTCDateTimeZ(), required=True, read_only=True)
    ends_at = properties.property(types.UTCDateTimeZ(), required=True, read_only=True)
    series_data = properties.property(
        types.AllowNone(types.String()), default=None, read_only=True
    )
    series_refresh_at = properties.property(
        types.AllowNone(types.UTCDateTimeZ()), default=None, read_only=True
    )
    series_uuid = properties.property(
        types.AllowNone(types.UUID()), default=None, read_only=True
    )
    recurrence_id = properties.property(
        types.AllowNone(types.String()), default=None, read_only=True
    )


def event_times(payload: EventPayload) -> dict[str, typing.Any]:
    return {"starts_at": payload.starts_at, "ends_at": payload.ends_at}
