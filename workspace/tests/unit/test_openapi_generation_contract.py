# Copyright 2026 Genesis Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

import json
import pathlib
from unittest import mock

import pytest
import webob
import yaml
from restalchemy.api import applications, constants, contexts

from workspace.messenger_api.dm import base as messenger_dm_base
from workspace.workspace_api.api import app as workspace_app

OPENAPI_VERSION = "3.0.3"


def _component_schema(specification, name):
    schemas = specification["components"]["schemas"]
    schema = schemas[name]
    reference = schema.get("$ref")
    if reference is None:
        return schema
    return schemas[reference.removeprefix("#/components/schemas/")]


def _component_parameter(specification, parameter):
    reference = parameter.get("$ref")
    if reference is None:
        return parameter
    name = reference.removeprefix("#/components/parameters/")
    return specification["components"]["parameters"][name]


def _assert_message_pagination_contract(specification, operation):
    resolved_parameters = (
        _component_parameter(specification, parameter)
        for parameter in operation["parameters"]
    )
    parameters = {
        (parameter["in"], parameter["name"]): parameter
        for parameter in resolved_parameters
    }
    assert parameters[("query", "page_marker")]["schema"] == {
        "type": "string",
        "format": "uuid",
    }
    assert parameters[("query", "sort_key")]["schema"]["enum"] == ["created_at"]
    assert parameters[("query", "sort_dir")]["schema"]["enum"] == [
        "asc",
        "desc",
    ]
    headers = operation["responses"][200]["headers"]
    assert headers["X-Pagination-Marker"]["schema"]["format"] == "uuid"


def _assert_message_star_actions(paths, message_path):
    for action in ("star", "unstar"):
        action_path = f"{message_path}/actions/{action}/invoke"
        assert set(paths[action_path]) == {"post"}
        assert "requestBody" not in paths[action_path]["post"]


def _assert_multipart_object(operation, required):
    content = operation["requestBody"]["content"]
    assert set(content) == {"multipart/form-data"}
    schema = content["multipart/form-data"]["schema"]
    assert schema["type"] == "object"
    assert schema["required"] == required
    assert schema["properties"]["file"] == {
        "type": "string",
        "format": "binary",
    }


def _assert_file_upload_contract(operation):
    content = operation["requestBody"]["content"]
    assert set(content) == {"application/json", "multipart/form-data"}
    json_schema = content["application/json"]["schema"]
    assert json_schema["required"] == [
        "stream_uuid",
        "name",
        "content_type",
        "size_bytes",
        "hash",
    ]
    assert "storage_type" not in json_schema["properties"]
    assert json_schema["properties"]["description"]["maxLength"] == 10000
    multipart_schema = content["multipart/form-data"]["schema"]
    assert multipart_schema["required"] == ["file"]
    assert multipart_schema["oneOf"] == [
        {
            "required": ["stream_uuid"],
            "not": {"required": ["acl"]},
        },
        {
            "required": ["acl"],
            "not": {"required": ["stream_uuid"]},
        },
    ]
    assert "storage_type" not in multipart_schema["properties"]
    assert multipart_schema["properties"]["description"]["maxLength"] == 10000


def _assert_collection_pagination_contract(
    specification,
    operation,
    marker_schema,
):
    resolved_parameters = (
        _component_parameter(specification, parameter)
        for parameter in operation["parameters"]
    )
    parameters = {
        (parameter["in"], parameter["name"]): parameter
        for parameter in resolved_parameters
    }
    assert parameters[("query", "page_limit")]["schema"] == {
        "type": "integer",
        "minimum": 0,
    }
    assert parameters[("query", "page_marker")]["schema"] == marker_schema
    headers = operation["responses"][200]["headers"]
    assert headers["X-Pagination-Marker"]["schema"] == marker_schema


def _assert_draft_contract(paths, collection_path):
    for operation in paths[collection_path].values():
        assert "emits no Workspace events" in operation["description"]
    payload_schema = paths[collection_path]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]["properties"]["payload"]
    assert payload_schema["required"] == ["kind", "content"]
    assert payload_schema["properties"]["kind"]["enum"] == ["markdown"]
    assert payload_schema["properties"]["content"]["maxLength"] == 40000
    error_schema = paths[collection_path]["post"]["responses"][409]["content"][
        "application/json"
    ]["schema"]
    assert error_schema["required"] == ["message"]

    resource_path = f"{collection_path}{{WorkspaceDraftUuid}}"
    for operation in paths[resource_path].values():
        assert "emits no Workspace events" in operation["description"]
    update_payload_schema = paths[resource_path]["put"]["requestBody"]["content"][
        "application/json"
    ]["schema"]["properties"]["payload"]
    assert update_payload_schema == payload_schema
    for method in ("put", "delete"):
        response = paths[resource_path][method]["responses"][428]
        assert response["content"]["application/json"]["schema"] == error_schema


def _assert_topic_summary_contract(paths, topic_path):
    assert f"{topic_path}/actions/set_summary/invoke" not in paths

    prompt = paths[f"{topic_path}/actions/set_summary_prompt/invoke"]["post"]
    assert "owner or administrator" in prompt["description"]
    prompt_schema = prompt["requestBody"]["content"]["application/json"]["schema"]
    assert "required" not in prompt_schema
    assert prompt_schema["minProperties"] == 1
    assert prompt_schema["additionalProperties"] is False
    assert prompt_schema["properties"]["summary_system_prompt"]["maxLength"] == 16384
    assert prompt_schema["properties"]["summary_reasoning_effort"] == {
        "type": "string",
        "enum": ["off", "minimal", "low", "medium", "high"],
        "nullable": True,
        "description": (
            "Per-summary reasoning choice. Off explicitly disables reasoning; "
            "null omits the provider option."
        ),
    }
    assert prompt_schema["properties"]["summary_enabled"] == {
        "type": "boolean",
    }
    assert 403 in prompt["responses"]


def _assert_topic_summary_management_contract(specification, root):
    paths = specification["paths"]
    collection_path = f"{root}topic_summary_endpoints/"
    collection = paths[collection_path]
    assert set(collection) == {"get", "post"}
    create_schema = collection["post"]["requestBody"]["content"]["application/json"][
        "schema"
    ]
    assert create_schema["required"] == [
        "uuid",
        "name",
        "base_url",
        "model",
        "api_key",
    ]
    assert create_schema["properties"]["api_key"]["writeOnly"] is True
    assert create_schema["properties"]["supports_vision"]["default"] is False
    assert create_schema["properties"]["max_output_tokens"]["maximum"] == 32768

    endpoint_path = next(
        path for path in paths if path.startswith(f"{collection_path}{{")
    )
    assert set(paths[endpoint_path]) == {"get", "put", "delete"}
    update_schema = paths[endpoint_path]["put"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert update_schema["minProperties"] == 1
    assert update_schema["properties"]["api_key"]["writeOnly"] is True
    for schema_name in (
        "WorkspaceLLMEndpoint_Filter",
        "WorkspaceLLMEndpoint_Get",
        "WorkspaceLLMEndpoint_Create",
        "WorkspaceLLMEndpoint_Update",
    ):
        response_properties = _component_schema(specification, schema_name)[
            "properties"
        ]
        assert "api_key" not in response_properties
        assert "claim_token" not in response_properties
        assert "revision" not in response_properties
        assert "supports_vision" in response_properties

    settings_path = next(
        path for path in paths if path.startswith(f"{root}topic_summary_settings/{{")
    )
    for operation in paths[settings_path].values():
        assert operation["parameters"][0]["in"] == "path"
        assert operation["parameters"][0]["schema"]["format"] == "uuid"
    settings_schema = paths[settings_path]["put"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert settings_schema["required"] == [
        "global_enabled",
        "project_enabled",
    ]


def _build_openapi(app_module):
    application = applications.OpenApiApplication(
        route_class=app_module.get_api_application(),
        openapi_engine=app_module.get_openapi_engine(),
    )
    request = webob.Request.blank(f"/specifications/{OPENAPI_VERSION}")
    request.application = application
    request.api_context = contexts.RequestContext(request)
    request.api_context.set_active_method(constants.GET)

    specification = application.openapi_engine.build_openapi_specification(
        OPENAPI_VERSION,
        request,
    )

    assert isinstance(request.api_context, contexts.RequestContext)
    assert specification["openapi"] == OPENAPI_VERSION
    json.dumps(specification)
    return specification


def test_published_poll_state_schema_matches_the_generated_response():
    specification = _build_openapi(workspace_app)
    published = yaml.safe_load(
        (
            pathlib.Path(__file__).resolve().parents[3]
            / "docs/public_workspace_api.yaml"
        ).read_text()
    )
    assert (
        _component_schema(published, "WorkspaceUserMessage_Get")["properties"][
            "poll_state"
        ]
        == _component_schema(specification, "WorkspaceUserMessage_Get")["properties"][
            "poll_state"
        ]
    )


def test_channel_avatar_openapi_matches_the_published_contract():
    generated = _build_openapi(workspace_app)
    published = yaml.safe_load(
        (
            pathlib.Path(__file__).resolve().parents[3]
            / "docs/public_workspace_api.yaml"
        ).read_text()
    )
    schema = _component_schema(generated, "WorkspaceUserStream_Get")
    assert schema["properties"]["avatar"]["nullable"] is True
    assert schema["properties"]["avatar"]["readOnly"] is True
    assert (
        _component_schema(published, "WorkspaceUserStream_Get")["properties"]["avatar"]
        == schema["properties"]["avatar"]
    )
    for name in ("avatar_upload", "avatar_reset"):
        path = (
            f"/v1/messenger/streams/{{WorkspaceUserStreamUuid}}/actions/{name}/invoke"
        )
        operation = generated["paths"][path]["post"]
        assert operation["responses"][200]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/WorkspaceUserStream_Get"
        }
        assert (
            published["paths"][path]["post"]["requestBody"] == operation["requestBody"]
        )


def test_external_account_password_is_write_only_in_the_published_contract():
    specification = _build_openapi(workspace_app)
    published = yaml.safe_load(
        (
            pathlib.Path(__file__).resolve().parents[3]
            / "docs/public_workspace_api.yaml"
        ).read_text()
    )
    generated = _component_schema(specification, "ExternalAccount_Get")["properties"][
        "settings"
    ]
    assert generated["properties"]["password"] == {"type": "string", "writeOnly": True}
    assert (
        _component_schema(published, "ExternalAccount_Get")["properties"]["settings"]
        == generated
    )


def _assert_all_local_references_resolve(specification):
    pending = [specification]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if isinstance(value.get("required"), list):
                assert value["required"], "OpenAPI 3.0 forbids an empty required array"
            reference = value.get("$ref")
            if reference is not None:
                assert reference.startswith("#/")
                target = specification
                for token in reference[2:].split("/"):
                    token = token.replace("~1", "/").replace("~0", "~")
                    assert token in target, f"Unresolved OpenAPI reference: {reference}"
                    target = target[token]
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)


def test_stream_name_limit_is_2048_in_requests_responses_and_filters():
    specification = _build_openapi(workspace_app)
    for name in (
        "WorkspaceUserStream_Get",
        "WorkspaceUserStream_Create",
        "WorkspaceUserStream_Update",
    ):
        assert (
            _component_schema(specification, name)["properties"]["name"]["maxLength"]
            == 2048
        )
    paths = specification["paths"]
    for path, method in (
        ("/v1/messenger/streams/", "post"),
        ("/v1/messenger/streams/{WorkspaceUserStreamUuid}", "put"),
    ):
        schema = paths[path][method]["requestBody"]["content"]["application/json"][
            "schema"
        ]
        assert schema["properties"]["name"]["maxLength"] == 2048
    assert (
        specification["components"]["parameters"]["WorkspaceUserStream_name"]["schema"][
            "maxLength"
        ]
        == 2048
    )


def test_files_do_not_expose_provider_metadata():
    specification = _build_openapi(workspace_app)
    properties = _component_schema(specification, "WorkspaceFile_Get")["properties"]
    assert not {
        "provider_identity",
        "provider_uuid",
        "source_name",
        "status",
    }.intersection(properties)
    assert (
        "WorkspaceFile_provider_identity"
        not in specification["components"]["parameters"]
    )


def test_generated_openapi_references_are_self_contained():
    specification = _build_openapi(workspace_app)
    schemas = specification["components"]["schemas"]
    assert schemas["WorkspaceUser_AvatarUpload"] == schemas["WorkspaceUser_Get"]
    _assert_all_local_references_resolve(specification)


def test_generated_openapi_color_defaults_are_deterministic():
    with mock.patch.object(
        messenger_dm_base.random,
        "randint",
        side_effect=AssertionError("OpenAPI generation must not select a color"),
    ):
        first_specification = _build_openapi(workspace_app)
        second_specification = _build_openapi(workspace_app)

    assert first_specification == second_specification
    color_schemas = {
        name: schema["properties"]["color"]
        for name, schema in first_specification["components"]["schemas"].items()
        if "color" in schema.get("properties", {})
    }
    assert color_schemas
    assert all("default" not in schema for schema in color_schemas.values())


def test_generated_openapi_message_payload_uses_markdown_content_limit():
    specification = _build_openapi(workspace_app)
    payload_schema = _component_schema(
        specification,
        "WorkspaceUserMessage_Create",
    )["properties"]["payload"]

    assert payload_schema["oneOf"][0]["properties"]["content"]["maxLength"] == 40000


@pytest.mark.parametrize(
    "app_module,root",
    [(workspace_app, "/v1/messenger/")],
)
def test_generated_openapi_describes_encryption_requests_and_fixed_payloads(
    app_module, root
):
    specification = _build_openapi(app_module)
    paths = specification["paths"]
    expected_fields = {
        "markdown": {"kind", "content"},
        "e2ee": {"kind", "key_uuid", "content"},
        "key_request": {"kind", "key_uuid", "device_id", "device_name", "public_key"},
        "key_grant": {
            "kind",
            "key_uuid",
            "request_message_uuid",
            "sender_device_id",
            "recipient_device_id",
            "content",
        },
        "key_reject": {
            "kind",
            "key_uuid",
            "request_message_uuid",
            "sender_device_id",
            "recipient_device_id",
        },
        "key_announced": {"kind", "key_uuid"},
        "call": {"kind", "meet_uuid"},
        "poll": {
            "kind",
            "multiple_answers",
            "questions",
            "is_anonymous",
            "allow_revote",
            "results_visibility",
            "allow_adding_options",
            "closes_at",
            "closed_at",
        },
    }
    for name in (
        "WorkspaceUserMessage_Filter",
        "WorkspaceUserMessage_Get",
        "WorkspaceUserMessage_Create",
        "WorkspaceUserMessage_Update",
    ):
        payload = _component_schema(specification, name)["properties"]["payload"]
        variants = {
            variant["properties"]["kind"]["enum"][0]: variant
            for variant in payload["oneOf"]
        }
        assert set(variants) == set(expected_fields)
        for kind, fields in expected_fields.items():
            assert set(variants[kind]["required"]) == fields
            assert set(variants[kind]["properties"]) == fields
            assert variants[kind]["additionalProperties"] is False
        assert variants["e2ee"]["properties"]["content"]["maxLength"] == 213336
        assert variants["key_request"]["properties"]["public_key"]["maxLength"] == 2048
        assert variants["key_grant"]["properties"]["content"]["maxLength"] == 40000
    create_stream = paths[f"{root}streams/"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert create_stream["required"] == ["name"]
    source = create_stream["properties"]["source_name"]
    assert source["enum"] == ["native"]
    assert source["deprecated"] is True
    assert source["writeOnly"] is True
    assert not any(
        field.get("readOnly") for field in create_stream["properties"].values()
    )
    assert create_stream["properties"]["encryption"]["default"] is False
    assert "allow_key_sharing_by_holders" not in create_stream["properties"]
    assert "readOnly" not in create_stream["properties"]["encryption"]
    assert create_stream["oneOf"][0]["properties"]["current_encryption_key_uuid"][
        "enum"
    ] == [None]
    assert create_stream["oneOf"][1]["required"] == [
        "encryption",
        "current_encryption_key_uuid",
    ]
    update_stream = paths[f"{root}streams/{{WorkspaceUserStreamUuid}}"]["put"][
        "requestBody"
    ]["content"]["application/json"]["schema"]
    assert "source_name" not in update_stream["properties"]
    assert "encryption" not in update_stream["properties"]
    assert "current_encryption_key_uuid" not in update_stream["properties"]
    assert (
        update_stream["properties"]["allow_key_sharing_by_holders"]["type"] == "boolean"
    )
    assert "allow_key_sharing_by_holders" not in update_stream.get("required", [])
    for name in (
        "WorkspaceUserStream_Filter",
        "WorkspaceUserStream_Get",
        "WorkspaceUserStream_Create",
        "WorkspaceUserStream_Update",
    ):
        schema = _component_schema(specification, name)
        assert "source_name" not in schema["properties"]
        assert {"encryption", "current_encryption_key_uuid"} <= set(schema["required"])
        assert schema["properties"]["encryption"]["readOnly"] is True
        assert schema["properties"]["current_encryption_key_uuid"]["nullable"] is True
        assert "allow_key_sharing_by_holders" in schema["required"]
        assert schema["properties"]["allow_key_sharing_by_holders"]["default"] is False
        assert "current_encryption_key" not in schema["properties"]
    create_message = paths[f"{root}messages/"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert create_message["required"] == ["stream_uuid", "payload"]
    assert not any(
        field.get("readOnly") for field in create_message["properties"].values()
    )
    assert create_message["properties"]["topic_uuid"]["nullable"] is True
    update_message = paths[f"{root}messages/{{WorkspaceUserMessageUuid}}"]["put"][
        "requestBody"
    ]["content"]["application/json"]["schema"]
    assert update_message["required"] == ["payload"]
    assert {
        variant["properties"]["kind"]["enum"][0]
        for variant in update_message["properties"]["payload"]["oneOf"]
    } == set(expected_fields) - {"key_announced", "poll", "call"}
    _assert_draft_contract(paths, f"{root}drafts/")


def test_generated_openapi_exposes_persisted_complete_reaction_user_lists():
    specification = _build_openapi(workspace_app)

    for schema_name in (
        "WorkspaceUserMessage_Filter",
        "WorkspaceUserMessage_Get",
        "WorkspaceUserMessage_Create",
        "WorkspaceUserMessage_Update",
    ):
        reaction_users_schema = _component_schema(specification, schema_name)[
            "properties"
        ]["reaction_users"]
        assert reaction_users_schema["readOnly"] is True
        assert reaction_users_schema["default"] == {}
        assert reaction_users_schema["example"] == {
            "heart": [
                "11111111-1111-1111-1111-111111111111",
                "33333333-3333-3333-3333-333333333333",
            ]
        }
        assert reaction_users_schema["additionalProperties"] == {
            "type": "array",
            "minItems": 1,
            "uniqueItems": True,
            "items": {"type": "string", "format": "uuid"},
        }
        assert "never partial" in reaction_users_schema["description"]


def test_workspace_openapi_exposes_messenger_actions():
    specification = _build_openapi(workspace_app)
    paths = specification["paths"]

    assert "/v1/messenger/messages/" in paths
    assert "/v1/messenger/streams/" in paths
    assert "/v1/messages/" not in paths
    assert "/v1/events/" in paths
    assert "/v1/epoch/" in paths
    _assert_message_pagination_contract(
        specification,
        paths["/v1/messenger/messages/"]["get"],
    )
    _assert_message_star_actions(
        paths,
        "/v1/messenger/messages/{WorkspaceUserMessageUuid}",
    )

    add_users_path = (
        "/v1/messenger/streams/{WorkspaceUserStreamUuid}/actions/add_users/invoke"
    )
    assert set(paths[add_users_path]) == {"post"}
    assert paths[add_users_path]["post"]["operationId"].startswith("Add_users_")

    avatar_upload_path = "/v1/users/{WorkspaceUserUuid}/actions/avatar_upload/invoke"
    avatar_reset_path = "/v1/users/{WorkspaceUserUuid}/actions/avatar_reset/invoke"
    assert set(paths[avatar_upload_path]) == {"post"}
    assert set(paths[avatar_reset_path]) == {"post"}
    me_operation = paths["/v1/me/"]["get"]
    assert me_operation["parameters"] == []
    assert me_operation["responses"][200]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/WorkspaceUser_Get"
    }
    _assert_multipart_object(paths[avatar_upload_path]["post"], ["file"])
    _assert_file_upload_contract(paths["/v1/messenger/files/"]["post"])
    _assert_collection_pagination_contract(
        specification,
        paths["/v1/messenger/folders/"]["get"],
        {"type": "string", "format": "uuid"},
    )
    _assert_draft_contract(paths, "/v1/messenger/drafts/")
    _assert_topic_summary_contract(
        paths,
        "/v1/messenger/stream_topics/{WorkspaceUserTopicUuid}",
    )
    _assert_topic_summary_management_contract(specification, "/v1/messenger/")


@pytest.mark.parametrize(
    "suffix",
    (
        "me/",
        "users/",
        "users/{WorkspaceUserUuid}",
        "users/{WorkspaceUserUuid}/actions/presence/invoke",
        "users/{WorkspaceUserUuid}/actions/avatar_upload/invoke",
        "users/{WorkspaceUserUuid}/actions/avatar_reset/invoke",
    ),
)
def test_deprecated_messenger_user_aliases_keep_the_shared_openapi_contract(suffix):
    specification = _build_openapi(workspace_app)
    paths = specification["paths"]
    canonical = paths[f"/v1/{suffix}"]
    alias = paths[f"/v1/messenger/{suffix}"]

    assert set(alias) == set(canonical)
    for method, operation in canonical.items():
        alias_operation = alias[method]
        assert alias_operation["deprecated"] is True
        assert not operation.get("deprecated", False)
        assert alias_operation["operationId"] != operation["operationId"]
        assert {
            key: value
            for key, value in alias_operation.items()
            if key not in {"operationId", "deprecated"}
        } == {key: value for key, value in operation.items() if key != "operationId"}


def test_workspace_openapi_exposes_messenger_and_rest_events():
    specification = _build_openapi(workspace_app)
    paths = specification["paths"]

    assert "/v1/messenger/messages/" in paths
    _assert_message_star_actions(
        paths,
        "/v1/messenger/messages/{WorkspaceUserMessageUuid}",
    )
    assert "/v1/mail/folders/" in paths
    assert "/v1/mail/messages/" in paths
    mail_message = "/v1/mail/messages/{MailMessageUuid}"
    send_path = "/v1/mail/drafts/{MailDraftUuid}/actions/send/invoke"
    assert set(paths[send_path]) == {"post"}
    assert set(paths["/v1/mail/messages/"]) == {"get"}
    assert set(paths["/v1/mail/drafts/"]) == {"get", "post"}
    for action in ("read", "unread", "star", "unstar", "trash", "restore"):
        assert set(paths[f"{mail_message}/actions/{action}/invoke"]) == {"post"}
    move = paths[f"{mail_message}/actions/move/invoke"]["post"]
    move_schema = move["requestBody"]["content"]["application/json"]["schema"]
    assert move_schema["required"] == ["folder_uuid"]
    assert move_schema["additionalProperties"] is False
    folder_create = _component_schema(specification, "MailFolder_Create")
    assert folder_create["required"] == ["name"]
    assert folder_create["additionalProperties"] is False
    assert set(folder_create["properties"]) == {
        "uuid",
        "external_account_uuid",
        "name",
        "kind",
    }
    folder_update = _component_schema(specification, "MailFolder_Update")
    assert "required" not in folder_update
    assert folder_update["minProperties"] == 1
    assert folder_update["additionalProperties"] is False
    assert "uuid" not in folder_update["properties"]
    create = _component_schema(specification, "MailDraft_Create")
    assert create["required"] == ["folder_uuid"]
    assert create["additionalProperties"] is False
    assert set(create["properties"]) == {
        "uuid",
        "folder_uuid",
        "from_address",
        "to_addresses",
        "cc_addresses",
        "bcc_addresses",
        "reply_to_uuid",
        "subject",
        "payload",
        "attachment_urns",
    }
    multipart = create["properties"]["payload"]["oneOf"][0]
    assert multipart["properties"]["kind"]["enum"] == ["multipart"]
    assert multipart["required"] == ["kind", "parts"]
    parts = multipart["properties"]["parts"]["items"]["oneOf"]
    assert [part["properties"]["kind"]["enum"] for part in parts] == [
        ["text"],
        ["html"],
    ]
    assert all(part["required"] == ["kind", "content"] for part in parts)
    assert all(set(part["properties"]) == {"kind", "content"} for part in parts)
    update = _component_schema(specification, "MailDraft_Update")
    assert "required" not in update
    assert update["minProperties"] == 1
    assert update["additionalProperties"] is False
    assert "folder_uuid" not in update["properties"]
    calendar_root = "/v1/calendar"
    assert set(paths[f"{calendar_root}/calendars/"]) == {"get", "post"}
    assert set(paths[f"{calendar_root}/participants/"]) == {"get"}
    event_collection = paths[f"{calendar_root}/events/"]
    assert set(event_collection) == {"get", "post"}
    assert set(
        paths[f"{calendar_root}/events/{{CalendarEventUuid}}/actions/move/invoke"]
    ) == {"post"}
    calendar = _component_schema(specification, "Calendar_Get")
    assert "timezone" not in calendar["properties"]
    assert "external_account_uuid" not in calendar["properties"]
    assert set(_component_schema(specification, "Calendar_Create")["properties"]) == {
        "uuid",
        "name",
    }
    calendar_event = _component_schema(specification, "CalendarEvent_Create")
    for operation in ("Get", "Create", "Update"):
        schema = _component_schema(specification, "CalendarEvent_" + operation)
        field = schema["properties"]["participant_uuids"]
        assert field["type"] == "array"
        assert field["items"]["format"] == "uuid"
        assert "participant_uuids" not in schema.get("required", [])
        assert schema["properties"]["participants_can_edit"]["type"] == "boolean"
        assert "participants_can_edit" not in schema.get("required", [])
    event = calendar_event["properties"]["payload"]["oneOf"][0]
    assert set(event["properties"]) == {
        "kind",
        "title",
        "description",
        "location",
        "starts_at",
        "ends_at",
    }
    assert event["required"] == ["kind", "title", "starts_at", "ends_at"]
    assert (
        "starts_at"
        not in _component_schema(specification, "CalendarEvent_Get")["properties"]
    )
    assert paths["/v1/messenger/external_accounts/"]["get"]["deprecated"] is True
    assert "/v1/external_accounts/" in paths
    capabilities = _component_schema(specification, "ExternalAccount_Get")[
        "properties"
    ]["capabilities"]
    assert capabilities["readOnly"] is True
    assert "calendar" not in capabilities["items"]["enum"]
    assert "/v1/providers/" not in paths
    push_device_path = "/v1/push_devices/{PushDeviceUuid}"
    assert set(paths[push_device_path]) == {"put", "delete"}
    push_device_put = paths[push_device_path]["put"]
    request_reference = push_device_put["requestBody"]["content"]["application/json"][
        "schema"
    ]["$ref"]
    assert request_reference == "#/components/schemas/PushDevice_Update"
    push_device_request = _component_schema(specification, "PushDevice_Update")
    assert push_device_request["properties"]["app_id"]["enum"] == [
        "com.exordos.workspace",
        "com.exordos.workspace.desktop",
    ]
    assert push_device_request["required"] == [
        "transport",
        "platform",
        "registration_token",
        "encryption",
    ]
    request_encryption = push_device_request["properties"]["encryption"]["oneOf"][0]
    assert request_encryption["properties"]["kind"]["enum"] == ["HPKE"]
    assert request_encryption["properties"]["algorithm"]["enum"] == [
        "HPKE-v1-BASE-X25519-HKDF-SHA256-AES-256-GCM",
    ]
    request_key = request_encryption["properties"]["public_key"]
    assert (request_key["minLength"], request_key["maxLength"]) == (43, 44)
    assert request_key["pattern"] == r"^[A-Za-z0-9_-]{43}=?$"
    for status in (200, 201):
        response_schema = push_device_put["responses"][status]["content"][
            "application/json"
        ]["schema"]
        assert {"user_uuid", "project_id"} <= set(
            response_schema["properties"],
        )
        assert "registration_token" in response_schema["properties"]
        response_encryption = response_schema["properties"]["encryption"]["oneOf"][0][
            "properties"
        ]
        response_key = response_encryption["public_key"]
        assert (response_key["minLength"], response_key["maxLength"]) == (43, 43)
    assert set(paths[push_device_path]["delete"]["responses"]) == {
        204,
        "default",
    }
    assert set(paths["/v1/events/"]) == {"get"}
    assert "/v1/events/ws" not in paths
    assert "/v1/events/ws/" not in paths
    event_operation = paths["/v1/events/"]["get"]
    assert any(
        _component_parameter(specification, parameter)["name"] == "epoch_generation"
        for parameter in event_operation["parameters"]
    )
    assert event_operation["responses"][410]["content"]["application/json"]["schema"][
        "properties"
    ]["error"]["enum"] == ["epoch_pruned"]
    epoch_schema = paths["/v1/epoch/"]["get"]["responses"][200]["content"][
        "application/json"
    ]["schema"]
    assert "epoch_generation" in epoch_schema["required"]
    assert not any("/commands/" in path for path in paths)
    assert not any("/blobs/" in path for path in paths)
    me_operation = paths["/v1/me/"]["get"]
    assert me_operation["parameters"] == []
    assert me_operation["responses"][200]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/WorkspaceUser_Get"
    }
    _assert_message_pagination_contract(
        specification,
        paths["/v1/messenger/messages/"]["get"],
    )
    _assert_file_upload_contract(paths["/v1/messenger/files/"]["post"])
    _assert_collection_pagination_contract(
        specification,
        event_operation,
        {"type": "integer", "minimum": 0},
    )
    _assert_draft_contract(paths, "/v1/messenger/drafts/")
    _assert_topic_summary_contract(
        paths,
        "/v1/messenger/stream_topics/{WorkspaceUserTopicUuid}",
    )
    _assert_topic_summary_management_contract(specification, "/v1/messenger/")
    avatar_upload_path = "/v1/users/{WorkspaceUserUuid}/actions/avatar_upload/invoke"
    _assert_multipart_object(paths[avatar_upload_path]["post"], ["file"])

    raw_provider_fields = {
        "external_account_uuid",
        "provider_external_id",
    }
    user_properties = _component_schema(specification, "WorkspaceUser_Get")[
        "properties"
    ]
    assert raw_provider_fields.isdisjoint(user_properties)
    assert {"provider", "identity_kind", "display_name"}.isdisjoint(user_properties)
    assert raw_provider_fields.isdisjoint(
        _component_schema(specification, "WorkspaceFile_Filter")["properties"],
    )
    for schema_name in (
        "WorkspaceUserStream_Filter",
        "WorkspaceUserTopic_Filter",
        "WorkspaceUserMessage_Filter",
        "WorkspaceMessageReactions_Filter",
    ):
        projection_properties = _component_schema(specification, schema_name)[
            "properties"
        ]
        assert raw_provider_fields.isdisjoint(projection_properties)
        assert {"provider", "delivery"}.isdisjoint(projection_properties)
        assert "identity_kind" not in projection_properties
    topic_properties = _component_schema(
        specification,
        "WorkspaceUserTopic_Get",
    )["properties"]
    assert topic_properties["summary"]["maxLength"] == 4096
    assert topic_properties["summary_last_message_uuid"]["format"] == "uuid"
    assert topic_properties["summary_has_new_messages"]["readOnly"] is True
    assert topic_properties["summary_enabled"]["readOnly"] is True
    assert topic_properties["summary_system_prompt"]["maxLength"] == 16384
    event_properties = _component_schema(
        specification,
        "WorkspaceEvent_Filter",
    )["properties"]
    assert event_properties["object_type"]["enum"] == [
        "calendar",
        "calendar_event",
        "call_invite",
        "external_account",
        "file",
        "folder",
        "folder_item",
        "mail_draft",
        "mail_folder",
        "mail_message",
        "message",
        "message_reaction",
        "stream",
        "stream_binding",
        "topic",
        "user",
    ]


def test_external_account_status_contract():
    specification = _build_openapi(workspace_app)
    schema = _component_schema(specification, "ExternalAccount_Get")

    assert set(schema["properties"]["status"]["enum"]) == {
        "new",
        "syncing",
        "active",
        "error",
    }
    assert schema["properties"]["status"]["default"] == "new"
    assert "status" not in schema["required"]
    assert schema["properties"]["error_description"]["type"] == "string"
    assert schema["properties"]["error_description"]["nullable"] is True
    assert "revision" not in schema["properties"]
    assert schema["properties"]["project_id"]["format"] == "uuid"
    assert schema["properties"]["project_id"]["readOnly"] is True
    assert "project_id" in schema["required"]
    resource = specification["paths"][
        "/v1/messenger/external_accounts/{ExternalAccountUuid}"
    ]
    assert all(
        _component_parameter(specification, parameter)["name"] != "If-Match"
        for parameter in resource["put"]["parameters"]
    )
    for method in ("get", "put"):
        assert "ETag" not in resource[method]["responses"][200].get("headers", {})


def test_poll_creation_does_not_advertise_removed_feature_switch():
    spec = _build_openapi(workspace_app)
    responses = spec["paths"]["/v1/messenger/messages/"]["post"]["responses"]
    descriptions = [response.get("description", "") for response in responses.values()]
    assert "New poll creation is disabled." not in descriptions


def test_poll_openapi_matches_the_create_actions_and_voter_page():
    spec = _build_openapi(workspace_app)
    paths = spec["paths"]
    root = "/v1/messenger/messages/{WorkspaceUserMessageUuid}"
    create = paths["/v1/messenger/messages/"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    variant = next(
        v
        for v in create["properties"]["payload"]["oneOf"]
        if v["properties"]["kind"]["enum"] == ["poll"]
    )
    assert "closed_at" not in variant["properties"]
    assert {"closes_at", "allow_adding_options"}.isdisjoint(variant["required"])
    assert "multiple_answers" in variant["required"]
    assert variant["properties"]["multiple_answers"]["type"] == "boolean"
    question = variant["properties"]["questions"]["items"]
    assert question["additionalProperties"] is False
    assert "multiple_answers" not in question["properties"]
    assert "multiple_answers" not in question["required"]
    vote = paths[f"{root}/actions/vote/invoke"]["post"]
    body = vote["requestBody"]["content"]["application/json"]["schema"]
    assert set(body["required"]) == {"question_uuid", "option_uuid", "selected"}
    assert vote["responses"][200]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/WorkspaceUserMessage_Get"
    }
    response = _component_schema(spec, "WorkspaceUserMessage_Get")["properties"]
    parameter = spec["components"]["parameters"]["WorkspaceUserMessage_payload"][
        "schema"
    ]
    parameter_poll = next(
        v for v in parameter["oneOf"] if v["properties"]["kind"]["enum"] == ["poll"]
    )
    assert "closed_at" in parameter_poll["properties"]
    state = response["poll_state"]
    assert state["nullable"] and state["readOnly"]
    assert set(state["required"]) == {
        "revision",
        "is_closed",
        "voter_count",
        "questions",
        "my_votes",
    }
    question_state = state["properties"]["questions"]["items"]
    assert "option_voter_previews" not in question_state["required"]
    preview = question_state["properties"]["option_voter_previews"]
    assert preview["type"] == "object"
    uuid_list = preview["additionalProperties"]
    assert uuid_list["type"] == "array"
    assert uuid_list["minItems"] == 1 and uuid_list["maxItems"] == 20
    assert uuid_list["items"]["format"] == "uuid"
    voters = paths[f"{root}/poll_voters/"]["get"]
    assert {p["name"] for p in voters["parameters"] if p.get("required")} == {
        "question_uuid",
        "option_uuid",
    }
    assert "X-Pagination-Marker" in voters["responses"][200]["headers"]


def test_reports_have_one_write_only_contract_for_each_visible_target():
    spec = _build_openapi(workspace_app)
    published = yaml.safe_load(
        (
            pathlib.Path(__file__).resolve().parents[3]
            / "docs/public_workspace_api.yaml"
        ).read_text()
    )
    assert _component_schema(published, "RestAlchemyError") == _component_schema(
        spec, "RestAlchemyError"
    )
    for target in (
        "messages/{WorkspaceUserMessageUuid}",
        "streams/{WorkspaceUserStreamUuid}",
        "stream_topics/{WorkspaceUserTopicUuid}",
    ):
        url = f"/v1/messenger/{target}/actions/report/invoke"
        path = spec["paths"][url]
        assert published["paths"][url] == path
        assert set(path) == {"post"}
        operation = path["post"]
        assert operation["security"] == [{"bearerAuth": []}]
        assert operation["requestBody"]["required"] is True
        body = operation["requestBody"]["content"]["application/json"]["schema"]
        assert body["additionalProperties"] is False
        assert set(body["required"]) == {"report_uuid", "reason"}
        fields = body["properties"]
        assert set(fields) == {"report_uuid", "reason", "comment"}
        assert fields["report_uuid"]["format"] == "uuid"
        assert set(fields["reason"]["enum"]) == {
            "spam",
            "fraud",
            "harassment",
            "inappropriate_content",
            "other",
        }
        assert fields["comment"]["maxLength"] == 2000
        responses = operation["responses"]
        assert {200, 400, 404, 409} <= responses.keys()
        receipt = responses[200]["content"]["application/json"]["schema"]
        assert (
            set(receipt["properties"])
            == set(receipt["required"])
            == {
                "report_uuid",
                "created_at",
            }
        )
        assert receipt["properties"]["created_at"]["format"] == "date-time"


def test_public_calls_contract_matches_restalchemy():
    generated = _build_openapi(workspace_app)
    published = yaml.safe_load(
        (
            pathlib.Path(__file__).resolve().parents[3]
            / "docs/public_workspace_api.yaml"
        ).read_text()
    )
    collection = "/v1/calls/meets/"
    item = collection + "{MeetUuid}"
    join = item + "/actions/join/invoke"
    leave = item + "/actions/leave/invoke"
    end = item + "/actions/end/invoke"
    expected = {collection, item, join, leave, end}
    for spec in (generated, published):
        paths = spec["paths"]
        assert {k for k in paths if k.startswith(collection)} == expected
        for read in (
            "/v1/events/",
            "/v1/messenger/messages/",
            "/v1/messenger/messages/{WorkspaceUserMessageUuid}",
        ):
            assert any(
                item.get("name") == "X-Workspace-Call-Cards" and item["in"] == "header"
                for item in paths[read]["get"]["parameters"]
            )
        assert set(paths[collection]) == {"post", "get"}
        assert set(paths[item]) == {"get"}
        assert 409 in paths[collection]["post"]["responses"]
        assert 204 in paths[leave]["post"]["responses"]
        headers = paths[join]["post"]["responses"][200]["headers"]
        assert headers["Cache-Control"]["schema"]["enum"] == ["no-store"]
        assert "ETag" in headers
        assert 429 in paths[join]["post"]["responses"]
        close = paths[leave]["post"]
        assert {412, 428} <= close["responses"].keys()
        assert any(
            p.get("name") == "If-Match" and p["in"] == "header" and p["required"]
            for p in close["parameters"]
        )
        variants = _component_schema(spec, "WorkspaceUserMessage_Get")["properties"][
            "payload"
        ]["oneOf"]
        assert any(set(v["properties"]) == {"kind", "meet_uuid"} for v in variants)
    for spec in (generated, published):
        paths = spec["paths"]
        links = "/v1/calls/links/"
        link = links + "{LinkUuid}"
        public = "/v1/public/calls/"
        enter = public + "links/{LinkUuid}/actions/join/invoke"
        preview = public + "links/{LinkUuid}/actions/preview/invoke"
        exit_call = public + "meets/{MeetUuid}/actions/leave/invoke"
        assert {k for k in paths if k.startswith("/v1/public/")} == {
            "/v1/public/",
            public,
            enter,
            preview,
            exit_call,
        }
        assert all(paths[p]["get"]["security"] == [] for p in ("/v1/public/", public))
        assert paths[leave]["post"]["security"] == [{"bearerAuth": []}]
        assert paths[exit_call]["post"]["security"] == [
            {"bearerAuth": []},
            {"guestBearer": []},
        ]
        assert (
            spec["components"]["securitySchemes"]["guestBearer"]["scheme"] == "bearer"
        )
        assert 412 in paths[enter]["post"]["responses"]
        member, guest = paths[enter]["post"]["requestBody"]["content"][
            "application/json"
        ]["schema"]["oneOf"]
        assert member["properties"]["join_order"]["maximum"] == 2**53 - 1
        assert "join_order" not in guest["properties"]
        admission = paths[enter]["post"]["responses"][200]["content"][
            "application/json"
        ]["schema"]
        assert "guest_token" in admission["properties"]
        assert "guest_token" not in admission["required"]
        assert (
            paths[exit_call]["post"]["parameters"] == paths[leave]["post"]["parameters"]
        )
        assert link + "/actions/join/invoke" not in paths
        assert link + "/actions/preview/invoke" not in paths
        expected.update(("/v1/public/", public, exit_call))
        assert set(paths[link]) == {"get", "delete"}
        assert paths[preview]["get"]["security"] == [{"bearerAuth": []}, {}]
        policy = paths[preview]["get"]["responses"][200]["content"]["application/json"][
            "schema"
        ]
        assert policy["required"] == ["allow_guests"]
        assert policy["properties"]["project_id"] == {
            "type": "string",
            "format": "uuid",
        }
        assert paths[enter]["post"]["security"] == [{"bearerAuth": []}, {}]
        assert 204 in paths[end]["post"]["responses"]
        expected.update((links, link, enter, preview))
        invites = "/v1/calls/invites/"
        invited = invites + "{InviteUuid}"
        assert set(paths[invites]) == {"post", "get"}
        assert set(paths[invited]) == {"get"}
        body = paths[invites]["post"]["requestBody"]["content"]["application/json"][
            "schema"
        ]
        assert set(body["required"]) == {"uuid", "meet_uuid", "invitee_uuid"}
        assert "viewer_uuid" not in str(paths[invites]["get"])
        assert (
            "viewer_uuid"
            not in spec["components"]["schemas"]["Invite_Get"]["properties"]
        )
        grant = paths[join]["post"]["requestBody"]["content"]["application/json"][
            "schema"
        ]
        assert grant["required"] == ["device_uuid"]
        assert set(grant["properties"]) == {"device_uuid", "invite_uuid"}
        for action in ("cancel", "decline"):
            target = invited + f"/actions/{action}/invoke"
            assert {204, 409} <= paths[target]["post"]["responses"].keys()
            expected.add(target)
        expected.update((invites, invited))
    for path in expected:
        assert published["paths"][path] == generated["paths"][path]
    for kind in ("schemas", "parameters"):
        for name, value in generated["components"][kind].items():
            if name.startswith(("Meet", "Invite", "Link")):
                assert published["components"][kind][name] == value
