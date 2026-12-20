# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import typing

import restalchemy.api.actions as actions
import restalchemy.api.constants as constants
import restalchemy.api.controllers as controllers
import restalchemy.api.field_permissions as field_permissions
import restalchemy.api.resources as resources
import restalchemy.common.contexts as contexts
import restalchemy.common.exceptions as exceptions
import restalchemy.dm.filters as filters
import restalchemy.dm.types as types

import workspace.calls_api.media as media
import workspace.calls_api.models as models
import workspace.calls_api.store as store
from workspace.messenger_api.api import store as messenger
from workspace.messenger_api.dm import message_payloads


class CallsController(controllers.RoutesListController):
    __TARGET_PATH__ = "/v1/calls/"


def _device(values: dict[str, typing.Any]) -> typing.Any:
    if values.keys() != {"device_uuid"}:
        raise exceptions.ValidationErrorException()
    try:
        return types.UUID().from_simple_type(values["device_uuid"])
    except (TypeError, AttributeError, ValueError) as exc:
        raise exceptions.ValidationErrorException() from exc


class MeetController(controllers.BaseResourceControllerPaginated):
    __resource__ = resources.ResourceByRAModel(
        models.Meet,
        convert_underscore=False,
        process_filters=True,
        fields_permissions=field_permissions.FieldsPermissions(
            {
                "user_uuid": {constants.ALL: field_permissions.Permissions.HIDDEN},
                "project_id": {constants.ALL: field_permissions.Permissions.RO},
                "created_at": {constants.ALL: field_permissions.Permissions.RO},
                "updated_at": {constants.ALL: field_permissions.Permissions.RO},
            }
        ),
    )

    def get_autofilters(self) -> dict[str, typing.Any]:
        context = self.get_context()
        return {
            "project_id": filters.EQ(context.project_id),
            "user_uuid": filters.EQ(context.user_uuid),
        }

    def create(self, **kwargs: typing.Any) -> models.Meet:
        if kwargs.keys() != {"uuid", "topic_uuid"}:
            raise exceptions.ValidationErrorException()
        context = self.get_context()
        meet = models.Meet(
            **kwargs, project_id=context.project_id, user_uuid=context.user_uuid
        )
        with messenger.open_store(meet.project_id, meet.user_uuid) as db:
            topic = db.get_resource("stream_topics", meet.topic_uuid)
            stream = db.get_resource("streams", topic["stream_uuid"])
            store.create(contexts.Context().get_session(), meet)
            if not media.settings().allow_creation:
                raise models.MediaUnavailable()
            if not stream["encryption"]:
                db.create_message(
                    {
                        "stream_uuid": topic["stream_uuid"],
                        "topic_uuid": meet.topic_uuid,
                        "payload": {
                            "kind": message_payloads.CallPayload.KIND,
                            "meet_uuid": str(meet.uuid),
                        },
                    }
                )
        return self.get(meet.uuid)

    @actions.post
    def join(self, resource: models.Meet, **kwargs: typing.Any) -> tuple:
        device = _device(kwargs)
        generation = store.join(contexts.Context().get_session(), resource, device)
        return (
            media.credentials(resource, device, generation),
            200,
            {"Cache-Control": "no-store", "ETag": f'"{generation}"'},
        )

    @actions.post
    def leave(self, resource: models.Meet, **kwargs: typing.Any) -> tuple:
        device = _device(kwargs)
        match = self.request.headers.get("If-Match")
        if not match:
            raise models.MissingGrant()
        store.leave(contexts.Context().get_session(), resource, device, match)
        return None, 204
