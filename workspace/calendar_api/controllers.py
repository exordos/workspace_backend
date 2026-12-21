# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import typing
import uuid as sys_uuid

import restalchemy.api.actions as actions
import restalchemy.api.resources as resources
import restalchemy.common.contexts as contexts
import restalchemy.common.exceptions as exceptions
import restalchemy.dm.filters as dm_filters
import restalchemy.openapi.constants as constants
import restalchemy.openapi.utils as utils
from webob import multidict

from workspace.calendar_api import models
from workspace.messenger_api import events
from workspace.messenger_api.api import controllers as messenger_controllers


class CalendarResourceController(messenger_controllers.ExternalResourceController):
    event_prefix: str
    hidden_fields: tuple[str, ...] = ()

    def _get_project_id(self) -> typing.Any:
        project = super()._get_project_id()
        if project is None or self._get_user_uuid() is None:
            raise exceptions.ValidationErrorException()
        return project

    def _owner_filters(self, filters: typing.Any) -> typing.Any:
        return {
            **super()._owner_filters(filters),
            "project_id": dm_filters.EQ(self._get_project_id()),
        }

    def get(self, uuid: object, **kwargs: typing.Any) -> typing.Any:
        return self.model.objects.get_one(
            filters=self._owner_filters({"uuid": dm_filters.EQ(uuid)}),
            session=contexts.Context().get_session(),
            locked=self.request.method in ("POST", "PUT", "DELETE"),
        )

    def _emit(
        self,
        resource: typing.Any,
        action: str,
        session: typing.Any,
        *,
        removed: set | None = None,
    ) -> None:
        hidden_fields = self.hidden_fields
        if action == "deleted":
            hidden_fields = tuple(
                name
                for name in resource.properties
                if name not in {"uuid", "calendar_uuid"}
            )
        recipients = removed
        calendars = {}
        if isinstance(resource, models.CalendarEvent):
            if recipients is None:
                recipients = {resource.owner_user_uuid, *resource.participant_uuids}
            invited = recipients - {resource.owner_user_uuid}
            if invited:
                rows = session.execute(
                    """
                    SELECT c.owner_user_uuid, c.uuid,
                           e.invitation_generations->>c.owner_user_uuid::text AS invitation
                    FROM m_workspace_internal_calendars c
                    LEFT JOIN m_workspace_calendar_events e
                      ON e.project_id = c.project_id AND e.uuid = %s
                    WHERE c.project_id = %s AND c."primary" AND NOT c.read_only
                      AND c.owner_user_uuid = ANY(%s::uuid[])
                """,
                    (resource.uuid, resource.project_id, list(invited)),
                ).fetchall()
                calendars = {
                    str(r["owner_user_uuid"]): (str(r["uuid"]), r["invitation"])
                    for r in rows
                }
        events.create_external_resource_event(
            resource.project_id,
            self._get_user_uuid(),
            resource,
            f"{self.event_prefix}.{action}",
            hidden_fields=hidden_fields,
            recipients=recipients,
            recipient_calendars=calendars,
            session=session,
        )


class CalendarController(CalendarResourceController):
    event_prefix = "calendar.calendar"
    __resource__ = resources.ResourceByRAModel(
        model_class=models.Calendar,
        hidden_fields=list(CalendarResourceController.hidden_fields),
        convert_underscore=False,
        process_filters=True,
    )

    def filter(self, filters: typing.Any, order_by: typing.Any = None) -> typing.Any:
        contexts.Context().get_session().execute(
            "SELECT workspace_ensure_personal_calendars(%s, ARRAY[%s::uuid])",
            (self._get_project_id(), self._get_user_uuid()),
        )
        return super().filter(filters, order_by)

    def create(self, **kwargs: typing.Any) -> typing.Any:
        allowed = {"uuid", "name"}
        if kwargs.keys() - allowed:
            raise exceptions.ValidationErrorException()
        session = contexts.Context().get_session()
        calendar = models.Calendar(
            **kwargs,
            project_id=self._get_project_id(),
            owner_user_uuid=self._get_user_uuid(),
        )
        calendar.insert(session=session)
        self._emit(calendar, "created", session)
        return calendar

    def update(self, uuid: object, **kwargs: typing.Any) -> typing.Any:
        calendar = self.get(uuid)
        if calendar.primary or calendar.read_only or kwargs.keys() != {"name"}:
            raise exceptions.ValidationErrorException()
        session = contexts.Context().get_session()
        calendar.update_dm(values=kwargs)
        calendar.update(session=session)
        self._emit(calendar, "updated", session)
        return calendar

    def delete(self, uuid: object) -> None:
        calendar = self.get(uuid)
        if calendar.primary or calendar.read_only:
            raise exceptions.ValidationErrorException()
        session = contexts.Context().get_session()
        if models.CalendarEvent.objects.get_all(
            filters=self._owner_filters(
                {"calendar_uuid": dm_filters.EQ(calendar.uuid)}
            ),
            session=session,
            limit=1,
        ):
            raise exceptions.ValidationErrorException()
        calendar.delete(session=session)
        self._emit(calendar, "deleted", session)


class CalendarParticipantController(CalendarResourceController):
    __resource__ = resources.ResourceByRAModel(
        model_class=models.CalendarParticipant,
        hidden_fields=["project_id"],
        convert_underscore=False,
        process_filters=True,
    )

    def _owner_filters(self, filters: typing.Any) -> typing.Any:
        return {**(filters or {}), "project_id": dm_filters.EQ(self._get_project_id())}


class CalendarEventController(CalendarResourceController):
    event_prefix = "calendar.event"
    hidden_fields = ("starts_at", "ends_at")
    __resource__ = resources.ResourceByRAModel(
        model_class=models.CalendarEvent,
        hidden_fields=list(hidden_fields),
        convert_underscore=False,
        process_filters=True,
    )

    @property
    def model(self) -> typing.Any:
        return models.CalendarAgenda

    def _owner_filters(self, filters: typing.Any) -> typing.Any:
        return {
            **(filters or {}),
            "project_id": dm_filters.EQ(self._get_project_id()),
            "viewer_uuid": dm_filters.EQ(self._get_user_uuid()),
        }

    def get(self, uuid: object, **kwargs: typing.Any) -> typing.Any:
        if self.request.method == "GET":
            return super().get(uuid)
        # Lock the canonical row, checking rights again on the current version.
        actor = sys_uuid.UUID(str(self._get_user_uuid()))
        permitted: typing.Any = {"owner_user_uuid": dm_filters.EQ(actor)}
        if self.request.method in ("PUT", "DELETE"):
            permitted = dm_filters.OR(
                permitted,
                dm_filters.AND(
                    {"participant_uuids": dm_filters.ContainsAll([actor])},
                    {"participants_can_edit": dm_filters.EQ(True)},
                ),
            )
        return models.CalendarEvent.objects.get_one(
            filters=dm_filters.AND(
                {
                    "project_id": dm_filters.EQ(self._get_project_id()),
                    "uuid": dm_filters.EQ(uuid),
                },
                permitted,
            ),
            session=contexts.Context().get_session(),
            locked=True,
        )

    def _prepare_filters(self, params: typing.Any) -> typing.Any:
        bounds = {
            "starts_before": ("starts_at", dm_filters.LT),
            "ends_after": ("ends_at", dm_filters.GT),
        }
        result = super()._prepare_filters(
            multidict.MultiDict(
                (key, value) for key, value in params.items() if key not in bounds
            )
        )
        timestamp = models.EventTimestamp()
        for key, (field, clause) in bounds.items():
            values = params.getall(key)
            if not values:
                continue
            if len(values) != 1:
                raise exceptions.ValidationErrorException()
            try:
                result[field] = clause(timestamp.from_simple_type(values[0]))
            except ValueError as error:
                raise exceptions.ValidationErrorException() from error
        return result

    def _require_writable_calendar(
        self,
        uuid: object,
        session: typing.Any,
        owner: object | None = None,
    ) -> models.Calendar:
        calendar = models.Calendar.objects.get_one(
            filters={
                "project_id": dm_filters.EQ(self._get_project_id()),
                "owner_user_uuid": dm_filters.EQ(owner or self._get_user_uuid()),
                "uuid": dm_filters.EQ(uuid),
            },
            session=session,
        )
        if calendar.read_only:
            raise exceptions.ValidationErrorException()
        return calendar

    def _check_participants(self, participants: list, session: typing.Any) -> None:
        if not participants:
            return
        rows = session.execute(
            """
            SELECT uuid FROM m_workspace_calendar_participants
            WHERE project_id = %s AND uuid = ANY(%s::uuid[])
            FOR KEY SHARE
            """,
            (self._get_project_id(), participants),
        ).fetchall()
        if len(rows) != len(participants):
            raise exceptions.ValidationErrorException()
        session.execute(
            "SELECT workspace_ensure_personal_calendars(%s, %s::uuid[])",
            (self._get_project_id(), participants),
        )

    def create(self, **kwargs: typing.Any) -> typing.Any:
        if kwargs.keys() - {
            "uuid",
            "calendar_uuid",
            "payload",
            "participant_uuids",
            "participants_can_edit",
        } or not ({"calendar_uuid", "payload"} <= kwargs.keys()):
            raise exceptions.ValidationErrorException()
        session = contexts.Context().get_session()
        self._require_writable_calendar(kwargs["calendar_uuid"], session)
        event = models.CalendarEvent(
            **kwargs,
            **models.event_times(kwargs["payload"]),
            owner_user_uuid=self._get_user_uuid(),
            project_id=self._get_project_id(),
        )
        self._check_participants(event.participant_uuids, session)
        event.insert(session=session)
        self._emit(event, "created", session)
        return event

    def update(self, uuid: object, **kwargs: typing.Any) -> typing.Any:
        if "payload" not in kwargs or kwargs.keys() - {
            "payload",
            "participant_uuids",
            "participants_can_edit",
        }:
            raise exceptions.ValidationErrorException()
        event = self.get(uuid)
        session = contexts.Context().get_session()
        self._require_writable_calendar(
            event.calendar_uuid, session, event.owner_user_uuid
        )
        organizer = str(event.owner_user_uuid) == str(self._get_user_uuid())
        if not organizer and kwargs.keys() != {"payload"}:
            raise exceptions.ValidationErrorException()
        previous = set(event.participant_uuids)
        event.update_dm(values=kwargs)
        if "participant_uuids" in kwargs:
            self._check_participants(event.participant_uuids, session)
        removed = previous.difference(event.participant_uuids, [event.owner_user_uuid])
        if removed:
            self._emit(event, "deleted", session, removed=removed)
        for field, value in models.event_times(event.payload).items():
            event.properties[field].set_value_force(value)
        event.update(session=session)
        self._emit(event, "updated", session)
        if organizer:
            return event
        return models.CalendarAgenda.objects.get_one(
            filters=self._owner_filters({"uuid": dm_filters.EQ(uuid)}),
            session=session,
        )

    def delete(self, uuid: object) -> None:
        event = self.get(uuid)
        session = contexts.Context().get_session()
        self._require_writable_calendar(
            event.calendar_uuid, session, event.owner_user_uuid
        )
        event.delete(session=session)
        self._emit(event, "deleted", session)

    @actions.post
    def move(self, resource: typing.Any, **kwargs: typing.Any) -> typing.Any:
        if kwargs.keys() != {"calendar_uuid"}:
            raise exceptions.ValidationErrorException()
        try:
            calendar_uuid = sys_uuid.UUID(kwargs["calendar_uuid"])
        except (AttributeError, TypeError, ValueError) as error:
            raise exceptions.ValidationErrorException() from error
        session = contexts.Context().get_session()
        self._require_writable_calendar(resource.calendar_uuid, session)
        if resource.calendar_uuid != calendar_uuid:
            self._require_writable_calendar(calendar_uuid, session)
            resource.calendar_uuid = calendar_uuid
            resource.update(session=session)
            self._emit(resource, "updated", session)
        return resource


CalendarEventController.move.openapi_schema = utils.Schema(
    summary="Move a calendar event",
    parameters=(),
    responses=constants.build_openapi_get_update_response("CalendarEvent_Get"),
    request_body=constants.build_openapi_req_body(
        "Destination calendar",
        "application/json",
        {
            "type": "object",
            "required": ["calendar_uuid"],
            "additionalProperties": False,
            "properties": {"calendar_uuid": {"type": "string", "format": "uuid"}},
        },
    ),
)
