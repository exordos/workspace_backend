#    Copyright 2026 Genesis Corporation.
#
#    All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

import datetime
import inspect
import uuid as sys_uuid

import webob
from restalchemy.api import routes as ra_routes

from workspace.messenger_api import events
from workspace.messenger_api.api import (
    controllers,
    middlewares,
    routes,
    sticker_controllers,
)
from workspace.messenger_api.dm import models
from workspace.workspace_api.api import app
from workspace.workspace_api.api import routes as workspace_routes

ROUTE_MANIFEST = {
    "stickers": (
        routes.StickerRoute,
        sticker_controllers.StickerController,
        {
            ra_routes.FILTER,
            ra_routes.GET,
            ra_routes.UPDATE,
            ra_routes.DELETE,
        },
    ),
    "message_mutations": (
        routes.WorkspaceMutationStatusRoute,
        controllers.WorkspaceMutationStatusController,
        {ra_routes.GET},
    ),
    "folders": (
        routes.FolderRoute,
        controllers.FolderController,
        {
            ra_routes.CREATE,
            ra_routes.FILTER,
            ra_routes.GET,
            ra_routes.UPDATE,
            ra_routes.DELETE,
        },
    ),
    "folder_items": (
        routes.FolderItemRoute,
        controllers.FolderItemController,
        {ra_routes.CREATE, ra_routes.FILTER, ra_routes.GET, ra_routes.DELETE},
    ),
    "streams": (
        routes.WorkspaceStreamRoute,
        controllers.WorkspaceStreamController,
        {
            ra_routes.CREATE,
            ra_routes.FILTER,
            ra_routes.GET,
            ra_routes.UPDATE,
            ra_routes.DELETE,
        },
    ),
    "stream_bindings": (
        routes.WorkspaceStreamBindingRoute,
        controllers.WorkspaceStreamBindingController,
        {ra_routes.FILTER, ra_routes.GET, ra_routes.UPDATE, ra_routes.DELETE},
    ),
    "stream_topics": (
        routes.WorkspaceStreamTopicRoute,
        controllers.WorkspaceStreamTopicController,
        {
            ra_routes.CREATE,
            ra_routes.FILTER,
            ra_routes.GET,
            ra_routes.UPDATE,
            ra_routes.DELETE,
        },
    ),
    "messages": (
        routes.WorkspaceMessageRoute,
        controllers.WorkspaceMessageController,
        {
            ra_routes.CREATE,
            ra_routes.FILTER,
            ra_routes.GET,
            ra_routes.UPDATE,
            ra_routes.DELETE,
        },
    ),
    "drafts": (
        routes.WorkspaceDraftRoute,
        controllers.WorkspaceDraftController,
        {
            ra_routes.CREATE,
            ra_routes.FILTER,
            ra_routes.GET,
            ra_routes.UPDATE,
            ra_routes.DELETE,
        },
    ),
    "external_accounts": (
        routes.ExternalAccountRoute,
        controllers.ExternalAccountController,
        {
            ra_routes.CREATE,
            ra_routes.FILTER,
            ra_routes.GET,
            ra_routes.UPDATE,
            ra_routes.DELETE,
        },
    ),
    "topic_summary_endpoints": (
        routes.TopicSummaryEndpointRoute,
        controllers.TopicSummaryEndpointController,
        {
            ra_routes.CREATE,
            ra_routes.FILTER,
            ra_routes.GET,
            ra_routes.UPDATE,
            ra_routes.DELETE,
        },
    ),
    "topic_summary_settings": (
        routes.TopicSummarySettingsRoute,
        controllers.TopicSummarySettingsController,
        {ra_routes.GET, ra_routes.UPDATE},
    ),
    "message_reactions": (
        routes.WorkspaceMessageReactionRoute,
        controllers.WorkspaceMessageReactionController,
        {
            ra_routes.CREATE,
            ra_routes.FILTER,
            ra_routes.GET,
            ra_routes.DELETE,
        },
    ),
    "files": (
        routes.WorkspaceFileRoute,
        controllers.WorkspaceFileController,
        {
            ra_routes.CREATE,
            ra_routes.FILTER,
            ra_routes.GET,
            ra_routes.UPDATE,
            ra_routes.DELETE,
        },
    ),
    "users": (
        routes.WorkspaceUserRoute,
        controllers.WorkspaceUserController,
        {ra_routes.FILTER, ra_routes.GET},
    ),
    "me": (
        routes.MeRoute,
        controllers.MeController,
        {ra_routes.FILTER},
    ),
}


ACTION_MANIFEST = {
    (routes.StickerRoute, "download"): (
        sticker_controllers.StickerController,
        False,
    ),
    (routes.StickerRoute, "star"): (
        sticker_controllers.StickerController,
        True,
    ),
    (routes.StickerRoute, "unstar"): (
        sticker_controllers.StickerController,
        True,
    ),
    (routes.FolderItemRoute, "pin"): (
        controllers.FolderItemController,
        True,
    ),
    (routes.FolderItemRoute, "unpin"): (
        controllers.FolderItemController,
        True,
    ),
    (routes.WorkspaceStreamRoute, "add_users"): (
        controllers.WorkspaceStreamBindingController,
        True,
    ),
    (routes.WorkspaceStreamRoute, "archive"): (
        controllers.WorkspaceStreamController,
        True,
    ),
    (routes.WorkspaceStreamRoute, "unarchive"): (
        controllers.WorkspaceStreamController,
        True,
    ),
    (routes.WorkspaceStreamRoute, "notifications"): (
        controllers.WorkspaceStreamController,
        True,
    ),
    (routes.WorkspaceStreamRoute, "read"): (
        controllers.WorkspaceStreamController,
        True,
    ),
    (routes.WorkspaceStreamTopicRoute, "toggle_done"): (
        controllers.WorkspaceStreamTopicController,
        True,
    ),
    (routes.WorkspaceStreamTopicRoute, "notifications"): (
        controllers.WorkspaceStreamTopicController,
        True,
    ),
    (routes.WorkspaceStreamTopicRoute, "set_default"): (
        controllers.WorkspaceStreamTopicController,
        True,
    ),
    (routes.WorkspaceStreamTopicRoute, "set_summary_prompt"): (
        controllers.WorkspaceStreamTopicController,
        True,
    ),
    (routes.WorkspaceStreamTopicRoute, "read"): (
        controllers.WorkspaceStreamTopicController,
        True,
    ),
    (routes.WorkspaceMessageRoute, "read"): (
        controllers.WorkspaceMessageController,
        True,
    ),
    (routes.WorkspaceMessageRoute, "read_up_to"): (
        controllers.WorkspaceMessageController,
        True,
    ),
    (routes.WorkspaceFileRoute, "download"): (
        controllers.WorkspaceFileController,
        False,
    ),
    (routes.WorkspaceUserRoute, "presence"): (
        controllers.WorkspaceUserController,
        True,
    ),
    (routes.WorkspaceUserRoute, "avatar_upload"): (
        controllers.WorkspaceUserController,
        True,
    ),
    (routes.WorkspaceUserRoute, "avatar_reset"): (
        controllers.WorkspaceUserController,
        True,
    ),
}


def test_messenger_v1_route_and_method_manifest_is_preserved():
    assert app.WorkspaceApiApp.v1 is workspace_routes.WorkspaceApiEndpointRoute
    assert set(workspace_routes.MessengerRoute.__allow_methods__) == {ra_routes.FILTER}

    root_routes = {
        name
        for name, value in workspace_routes.MessengerRoute.__dict__.items()
        if inspect.isclass(value) and issubclass(value, ra_routes.Route)
    }
    assert root_routes == set(ROUTE_MANIFEST)

    for name, (route_class, controller_class, methods) in ROUTE_MANIFEST.items():
        assert getattr(workspace_routes.MessengerRoute, name) is route_class
        if name in {"users", "me"}:
            assert (
                getattr(workspace_routes.WorkspaceApiEndpointRoute, name) is route_class
            )
        assert route_class.__controller__ is controller_class
        assert set(route_class.__allow_methods__) == methods


def test_messenger_action_manifest_is_preserved():
    for (route_class, name), (controller_class, invoke) in ACTION_MANIFEST.items():
        action_class = getattr(route_class, name)
        assert issubclass(action_class, ra_routes.Action)
        assert action_class.__controller__ is controller_class
        assert action_class.is_invoke() is invoke


def test_server_settings_origin_path_and_fields_are_preserved():
    assert middlewares.SERVER_SETTINGS_PATH == "/v1/messenger/server_settings"
    request = webob.Request.blank(
        middlewares.SERVER_SETTINGS_PATH,
        base_url="http://127.0.0.1:3000",
    )

    settings = middlewares.build_server_settings(request)

    assert settings["realm_icon"] == "urn:url:https://127.0.0.1:3000/logo-512x512.png"

    assert set(settings) == {
        "result",
        "msg",
        "authentication_methods",
        "push_notifications_enabled",
        "apns_push_notifications_enabled",
        "apns_app_ids",
        "organization_uuid",
        "email_auth_enabled",
        "require_email_format_usernames",
        "realm_url",
        "realm_name",
        "realm_icon",
        "realm_description",
        "realm_web_public_access_enabled",
        "meet_url",
        "external_authentication_methods",
        "realm_uri",
    }
    assert set(settings["authentication_methods"]) == {
        "password",
        "dev",
        "email",
        "ldap",
        "remoteuser",
        "github",
        "azuread",
        "gitlab",
        "google",
        "apple",
        "saml",
        "openid connect",
    }


def test_apns_discovery_is_independent_of_firebase(monkeypatch):
    request = webob.Request.blank(
        middlewares.SERVER_SETTINGS_PATH, base_url="http://workspace.example"
    )
    monkeypatch.setattr(middlewares.mobile_push_opts, "enabled", lambda: True)
    monkeypatch.setattr(middlewares.mobile_push_opts, "apns_enabled", lambda: False)
    settings = middlewares.build_server_settings(request)
    assert settings["push_notifications_enabled"] is True
    assert settings["apns_push_notifications_enabled"] is False
    assert settings["apns_app_ids"] == []

    monkeypatch.setattr(middlewares.mobile_push_opts, "apns_enabled", lambda: True)
    assert middlewares.build_server_settings(request)["apns_app_ids"] == [
        "com.exordos.workspace"
    ]
    middlewares.cfg.CONF.set_override("apns_ios_app_enabled", True, group="mobile_push")
    try:
        assert middlewares.build_server_settings(request)["apns_app_ids"] == [
            "com.exordos.workspace",
            "com.exordos.workspace.desktop",
        ]
    finally:
        middlewares.cfg.CONF.clear_override("apns_ios_app_enabled", group="mobile_push")
    assert (
        middlewares.build_server_settings(request)["apns_push_notifications_enabled"]
        is True
    )


def test_file_upload_openapi_keeps_required_multipart_contract():
    request_body = (
        controllers.WorkspaceFileController.create.openapi_schema.request_body
    )

    assert request_body["required"] is True
    assert set(request_body["content"]) == {
        "application/json",
        "multipart/form-data",
    }
    json_schema = request_body["content"]["application/json"]["schema"]
    assert json_schema["required"] == [
        "stream_uuid",
        "name",
        "content_type",
        "size_bytes",
        "hash",
    ]
    assert "storage_type" not in json_schema["properties"]
    schema = request_body["content"]["multipart/form-data"]["schema"]
    assert schema["type"] == "object"
    assert schema["required"] == ["file"]
    assert schema["oneOf"] == [
        {
            "required": ["stream_uuid"],
            "not": {"required": ["acl"]},
        },
        {
            "required": ["acl"],
            "not": {"required": ["stream_uuid"]},
        },
    ]
    properties = schema["properties"]
    assert properties == {
        "file": {"format": "binary", "type": "string"},
        "stream_uuid": {"format": "uuid", "type": "string"},
        "acl": {
            "description": (
                "JSON ACL object. Use owner for a private mail attachment or "
                "public for a realm-wide file."
            ),
            "pattern": ('^\\s*\\{\\s*"mode"\\s*:\\s*"(?:owner|public)"\\s*\\}\\s*$'),
            "type": "string",
        },
        "name": {"type": "string"},
        "description": {"type": "string", "maxLength": 10000},
    }


def test_messenger_response_model_keeps_original_fields():
    original_fields = {
        models.WorkspaceUserStream: {
            "uuid",
            "user_uuid",
            "name",
            "description",
            "project_id",
            "created_at",
            "updated_at",
            "owner",
            "role",
            "notification_mode",
            "unread_count",
            "invite_only",
            "announce",
            "private",
            "is_archived",
            "direct_user_uuid",
            "color",
            "last_message_uuid",
            "default_topic_uuid",
        },
        models.WorkspaceUserTopic: {
            "uuid",
            "user_uuid",
            "project_id",
            "created_at",
            "updated_at",
            "name",
            "stream_uuid",
            "color",
            "last_message_uuid",
            "unread_count",
            "is_default",
            "is_done",
            "notification_mode",
            "summary",
            "summary_last_message_uuid",
            "summary_has_new_messages",
            "summary_enabled",
            "summary_system_prompt",
        },
        models.WorkspaceUserMessage: {
            "uuid",
            "user_uuid",
            "project_id",
            "created_at",
            "updated_at",
            "stream_uuid",
            "topic_uuid",
            "payload",
            "author_uuid",
            "read",
            "pinned",
            "starred",
            "is_own",
            "reactions",
        },
        models.WorkspaceMessageReactions: {
            "uuid",
            "project_id",
            "created_at",
            "updated_at",
            "message_uuid",
            "user_uuid",
            "emoji_name",
        },
    }

    for model_class, fields in original_fields.items():
        assert fields <= set(model_class.properties.properties)
        assert not {
            "source_name",
            "provider_uuid",
            "provider_identity",
            "status",
        }.intersection(model_class.properties.properties)


def test_messenger_event_keeps_original_flat_envelope_and_payload():
    created_at = datetime.datetime(
        2026,
        6,
        24,
        10,
        0,
        tzinfo=datetime.timezone.utc,
    )
    payload = {
        "kind": "message.created",
        "uuid": str(sys_uuid.uuid4()),
        "project_id": str(sys_uuid.uuid4()),
        "user_uuid": str(sys_uuid.uuid4()),
        "stream_uuid": str(sys_uuid.uuid4()),
        "topic_uuid": str(sys_uuid.uuid4()),
        "author_uuid": str(sys_uuid.uuid4()),
        "payload": {"kind": "markdown", "content": "hello"},
        "read": False,
        "pinned": False,
        "starred": False,
        "is_own": False,
        "reactions": {},
        "created_at": "2026-06-24T10:00:00.000000Z",
        "updated_at": "2026-06-24T10:00:00.000000Z",
    }
    row = {
        "schema_version": 1,
        "uuid": sys_uuid.uuid4(),
        "epoch_version": 7,
        "project_id": sys_uuid.uuid4(),
        "user_uuid": sys_uuid.uuid4(),
        "object_type": "message",
        "action": "created",
        "payload": payload,
        "created_at": created_at,
        "updated_at": created_at,
    }

    event = events.event_row_to_messenger_event(row)

    assert set(event) == {
        "schema_version",
        "uuid",
        "epoch_version",
        "project_id",
        "user_uuid",
        "object_type",
        "action",
        "payload",
        "created_at",
        "updated_at",
    }
    assert event["payload"] == payload
