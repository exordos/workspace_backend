# Copyright 2026 Genesis Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

import copy
import typing

from restalchemy.openapi import utils as oa_utils

from workspace.messenger_api.dm import message_payloads, polls
from workspace.messenger_api.dm import reports as messenger_reports

PAGINATION_LIMIT_PARAMETER = {
    "name": "page_limit",
    "in": "query",
    "description": "Maximum resources returned in this page.",
    "schema": {"type": "integer", "minimum": 0},
}

MESSAGE_PAGINATION_PARAMETERS = (
    {**PAGINATION_LIMIT_PARAMETER, "description": "Maximum messages returned."},
    {
        "name": "page_marker",
        "in": "query",
        "description": (
            "UUID of the last message from the previous page in the same IAM "
            "and filter scope."
        ),
        "schema": {"type": "string", "format": "uuid"},
    },
    {
        "name": "sort_key",
        "in": "query",
        "description": "Messages are keyset-paginated by created_at and uuid.",
        "schema": {"type": "string", "enum": ["created_at"]},
    },
    {
        "name": "sort_dir",
        "in": "query",
        "schema": {"type": "string", "enum": ["asc", "desc"]},
    },
)

MESSAGE_PAGINATION_HEADERS = {
    "X-Pagination-Limit": {
        "description": "Requested page limit.",
        "schema": {"type": "integer"},
    },
    "X-Pagination-Marker": {
        "description": (
            "UUID continuation marker. Present only when another message exists."
        ),
        "schema": {"type": "string", "format": "uuid"},
    },
}

DRAFT_PAGINATION_PARAMETERS = (
    {**PAGINATION_LIMIT_PARAMETER, "description": "Maximum drafts returned."},
    {
        "name": "page_marker",
        "in": "query",
        "description": (
            "UUID of the last draft from the previous page in the same owner "
            "and filter scope."
        ),
        "schema": {"type": "string", "format": "uuid"},
    },
    {
        "name": "sort_key",
        "in": "query",
        "description": "Drafts are keyset-paginated by updated_at and uuid.",
        "schema": {"type": "string", "enum": ["updated_at"]},
    },
    {
        "name": "sort_dir",
        "in": "query",
        "schema": {"type": "string", "enum": ["asc", "desc"]},
    },
    {
        "name": "stream_uuid",
        "in": "query",
        "schema": {"type": "string", "format": "uuid"},
    },
    {
        "name": "topic_uuid",
        "in": "query",
        "schema": {"type": "string", "format": "uuid"},
    },
)

DRAFT_ETAG_HEADER = {
    "ETag": {
        "description": "Strong entity tag containing the current draft revision.",
        "schema": {"type": "string", "pattern": '^"[1-9][0-9]*"$'},
    }
}

DRAFT_IF_MATCH_PARAMETER = {
    "name": "If-Match",
    "in": "header",
    "required": True,
    "description": "Strong ETag returned by the latest draft response.",
    "schema": {"type": "string", "pattern": '^"[1-9][0-9]*"$'},
}

DRAFT_PAYLOAD_SCHEMA = {
    "type": "object",
    "required": ["kind", "content"],
    "additionalProperties": False,
    "properties": {
        "kind": {"type": "string", "enum": ["markdown"]},
        "content": {
            "type": "string",
            "minLength": 1,
            "maxLength": message_payloads.MARKDOWN_CONTENT_MAX_LENGTH,
        },
    },
}

DRAFT_ERROR_SCHEMA = {
    "type": "object",
    "required": ["message"],
    "additionalProperties": False,
    "properties": {"message": {"type": "string"}},
}

TOPIC_SUMMARY_ERROR_SCHEMA = {
    "type": "object",
    "required": ["message"],
    "additionalProperties": True,
    "properties": {"message": {"type": "string"}},
}

RESTALCHEMY_ERROR_SCHEMA = {
    "type": "object",
    "required": ["type", "code", "message"],
    "additionalProperties": False,
    "properties": {
        "type": {"type": "string"},
        "code": {"type": "integer"},
        "message": {"type": "string"},
    },
}


def _restalchemy_error_response(description: str) -> dict[str, typing.Any]:
    return {
        "description": description,
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/RestAlchemyError"},
            }
        },
    }


DRAFT_SIDE_EFFECTS_DESCRIPTION = (
    "Drafts are PostgreSQL-only client state. This operation emits no Workspace "
    "events, websocket or desktop notifications, or messages. Other clients "
    "observe changes after reload or an explicit API "
    "refetch."
)


EVENT_CURSOR_SCHEMA = {
    "type": "object",
    "required": [
        "epoch_version",
        "epoch_generation",
        "current_epoch_version",
        "minimum_epoch_version",
    ],
    "properties": {
        "epoch_version": {"type": "integer", "minimum": 0},
        "epoch_generation": {"type": "string"},
        "current_epoch_version": {"type": "integer", "minimum": 0},
        "minimum_epoch_version": {"type": "integer", "minimum": 1},
    },
}

EVENT_CURSOR_EXPIRED_SCHEMA = {
    "type": "object",
    "required": [
        "type",
        "code",
        "error",
        "message",
        "reason",
        "epoch_generation",
        "current_epoch_version",
        "minimum_epoch_version",
    ],
    "properties": {
        "type": {"type": "string", "enum": ["EventsCursorExpiredError"]},
        "code": {"type": "integer", "enum": [410]},
        "error": {"type": "string", "enum": ["epoch_pruned"]},
        "message": {"type": "string"},
        "reason": {
            "type": "string",
            "enum": [
                "epoch_generation_required",
                "epoch_generation_changed",
                "future_epoch",
                "epoch_pruned",
            ],
        },
        "epoch_generation": {"type": "string"},
        "current_epoch_version": {"type": "integer", "minimum": 0},
        "minimum_epoch_version": {"type": "integer", "minimum": 1},
    },
}


def _component_schema(
    schemas: dict[str, typing.Any],
    name: str,
) -> dict[str, typing.Any]:
    schema = schemas[name]
    reference = schema.get("$ref")
    if reference is None:
        return schema
    return schemas[reference.removeprefix("#/components/schemas/")]


def _component_parameter(
    components: dict[str, typing.Any],
    parameter: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    reference = parameter.get("$ref")
    if reference is None:
        return parameter
    name = reference.removeprefix("#/components/parameters/")
    return components["components"]["parameters"][name]


def _object_schema(
    properties: dict[str, typing.Any],
    required: list[str],
) -> dict[str, typing.Any]:
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": copy.deepcopy(properties),
    }
    if required:
        schema["required"] = required
    return schema


def _request_body(schema: dict[str, typing.Any]) -> dict[str, typing.Any]:
    return {
        "required": True,
        "content": {"application/json": {"schema": schema}},
    }


def _external_response(
    reference: str,
    *,
    etag: bool = False,
) -> dict[str, typing.Any]:
    response = {
        "description": reference.rsplit("/", 1)[-1],
        "content": {"application/json": {"schema": {"$ref": reference}}},
    }
    if etag:
        response["headers"] = copy.deepcopy(DRAFT_ETAG_HEADER)
    return response


def add_avatar_upload_schema(
    specification: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    schemas = specification["components"]["schemas"]
    schemas.setdefault(
        "WorkspaceUser_AvatarUpload",
        copy.deepcopy(schemas["WorkspaceUser_Get"]),
    )
    return specification


def add_public_projection_contract(
    specification: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    schemas = specification["components"]["schemas"]
    _component_schema(schemas, "ExternalAccount_Get")["properties"]["capabilities"] = {
        "type": "array",
        "items": {"type": "string", "enum": ["mail", "messenger"]},
        "readOnly": True,
    }
    # Draft persistence only supports markdown.
    draft = _component_schema(schemas, "WorkspaceDraft_Get")["properties"]
    draft["payload"] = copy.deepcopy(DRAFT_PAYLOAD_SCHEMA)
    specification["components"]["parameters"]["WorkspaceDraft_payload"]["schema"] = (
        copy.deepcopy(DRAFT_PAYLOAD_SCHEMA)
    )
    specification["components"]["parameters"].pop(
        "WorkspaceUserMessage_poll_state", None
    )
    schemas["PollVoter_Filter"]["required"] = ["uuid"]
    for name in schemas:
        schema = _component_schema(schemas, name)
        if name.startswith("WorkspaceUserMessage_"):
            payload = schema["properties"]["payload"]
            payload.pop("example", None)
            payload["description"] = (
                "Fixed message payload selected by kind. Only markdown is "
                "interpreted as Markdown and used for mentions and summaries. "
                "Other kinds remain opaque in history and realtime."
            )
            for variant in payload["oneOf"]:
                variant["required"] = list(variant["properties"])
                variant["additionalProperties"] = False
                variant.pop("example", None)
            schema["properties"]["poll_state"]["readOnly"] = True
            if "poll_state" not in schema["required"]:
                schema["required"].append("poll_state")
            schema["properties"]["reaction_users"] = {
                "type": "object",
                "readOnly": True,
                "default": {},
                "description": (
                    "Complete user UUID lists persisted on reaction writes. "
                    "An empty object or missing emoji key means count-only; "
                    "lists are never partial."
                ),
                "example": {
                    "heart": [
                        "11111111-1111-1111-1111-111111111111",
                        "33333333-3333-3333-3333-333333333333",
                    ]
                },
                "additionalProperties": {
                    "type": "array",
                    "minItems": 1,
                    "uniqueItems": True,
                    "items": {"type": "string", "format": "uuid"},
                },
            }
        if name.startswith("WorkspaceUserStream_"):
            schema["properties"]["encryption"].update(
                {
                    "readOnly": True,
                    "description": (
                        "Shared stream encryption flag, immutable after creation. "
                    ),
                }
            )
            schema["properties"]["current_encryption_key_uuid"].update(
                {
                    "readOnly": True,
                    "description": (
                        "Current symmetric key UUID, or null before a key is set. "
                        "Changes only through an owner key_announced message; "
                        "no stream key material is stored."
                    ),
                }
            )
            schema["properties"]["allow_key_sharing_by_holders"]["description"] = (
                "Client key sharing policy. When true, any stream participant "
                "holding the requested key may share it. Only the stream owner "
                "may change this setting."
            )
            for field in (
                "encryption",
                "current_encryption_key_uuid",
                "allow_key_sharing_by_holders",
            ):
                if field not in schema["required"]:
                    schema["required"].append(field)
    return specification


def add_message_encryption_contract(
    specification: dict[str, typing.Any],
    root: str,
    components: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    schemas = components["components"]["schemas"]
    stream_properties = _component_schema(schemas, "WorkspaceUserStream_Create")[
        "properties"
    ]
    create_properties = copy.deepcopy(
        {
            name: stream_properties[name]
            for name in (
                "uuid",
                "name",
                "description",
                "invite_only",
                "announce",
                "direct_user_uuid",
                "private",
                "color",
                "encryption",
                "current_encryption_key_uuid",
            )
        }
    )
    for property_schema in create_properties.values():
        property_schema.pop("readOnly", None)
    create_properties["source_name"] = {
        "type": "string",
        "enum": ["native"],
        "deprecated": True,
        "writeOnly": True,
        "description": "Ignored on creation for older Android clients. Omit in new requests.",
    }
    create_schema = _object_schema(create_properties, ["name"])
    create_schema["oneOf"] = [
        {
            "properties": {
                "encryption": {"enum": [False]},
                "current_encryption_key_uuid": {
                    "type": "string",
                    "nullable": True,
                    "enum": [None],
                },
            },
        },
        {
            "required": ["encryption", "current_encryption_key_uuid"],
            "properties": {
                "encryption": {"enum": [True]},
                "current_encryption_key_uuid": {
                    "type": "string",
                    "format": "uuid",
                    "nullable": False,
                },
            },
        },
    ]
    streams = specification["paths"][f"{root}streams/"]
    streams["post"]["requestBody"] = _request_body(create_schema)
    streams["post"]["description"] = (
        "Create a native stream. encryption defaults to false and cannot "
        "change after creation. True requires current_encryption_key_uuid; "
        "false accepts only an absent or null key UUID."
    )
    stream_update = specification["paths"][
        f"{root}streams/{{WorkspaceUserStreamUuid}}"
    ]["put"]
    update_schema = _object_schema(
        {
            name: stream_properties[name]
            for name in (
                "name",
                "description",
                "invite_only",
                "announce",
                "color",
                "allow_key_sharing_by_holders",
            )
        },
        [],
    )
    update_schema["minProperties"] = 1
    stream_update["requestBody"] = _request_body(update_schema)
    stream_update["description"] = (
        "Update stream metadata. encryption and current_encryption_key_uuid "
        "are forbidden, including unchanged values. Only an owner "
        "key_announced message may change the current key UUID. Only the stream "
        "owner can update allow_key_sharing_by_holders."
    )
    stream_update["responses"][403] = {
        "description": "The caller is not the stream owner."
    }
    message_properties = _component_schema(schemas, "WorkspaceUserMessage_Create")[
        "properties"
    ]
    message_create = specification["paths"][f"{root}messages/"]["post"]
    message_create_schema = _object_schema(
        {
            name: message_properties[name]
            for name in ("uuid", "stream_uuid", "topic_uuid", "payload")
        },
        ["stream_uuid", "payload"],
    )
    for property_schema in message_create_schema["properties"].values():
        property_schema.pop("readOnly", None)
    message_create_schema["properties"]["uuid"]["description"] = (
        "Optional canonical creation UUID for retries; the response UUID "
        "identifies the placement."
    )
    message_create_schema["properties"]["topic_uuid"].update(
        {
            "nullable": True,
            "description": "An absent or null topic UUID selects the default topic.",
        }
    )
    payload = message_create_schema["properties"]["payload"]
    payload["oneOf"] = [
        variant
        for variant in payload["oneOf"]
        if variant["properties"]["kind"]["enum"] != ["call"]
    ]
    for variant in payload["oneOf"]:
        if variant["properties"]["kind"]["enum"] == [polls.PollCreatePayload.KIND]:
            fields = polls.PollCreatePayload.properties.properties
            variant.update(
                _object_schema(
                    polls.POLL_CREATE_TYPE.to_openapi_spec({})["properties"],
                    [
                        name
                        for name, prop in fields.items()
                        if prop.get_kwargs().get("required")
                    ],
                )
            )
    message_create["requestBody"] = _request_body(message_create_schema)
    message_create["description"] = (
        "Send a message; an absent or null topic_uuid selects the stream's "
        "default topic. Creating a new poll requires an unencrypted stream. "
        "Only the owner role may send key_announced; saving the message and "
        "updating current_encryption_key_uuid is atomic. Old e2ee key UUIDs "
        "are accepted. The backend does not validate Base64, encrypt, or store "
        "plaintext private or symmetric keys."
    )
    editable_payload = copy.deepcopy(message_properties["payload"])
    editable_payload["oneOf"] = [
        variant
        for variant in editable_payload["oneOf"]
        if variant["properties"]["kind"]["enum"][0]
        not in {"key_announced", "poll", "call"}
    ]
    message_update = specification["paths"][
        f"{root}messages/{{WorkspaceUserMessageUuid}}"
    ]["put"]
    message_update["requestBody"] = _request_body(
        _object_schema({"payload": editable_payload}, ["payload"])
    )
    message_update["description"] = (
        "Replace a message payload as its author. PUT cannot create or edit "
        "poll, call or key_announced messages."
    )
    message_update["responses"] = {
        **message_update["responses"],
        409: {"description": "Published polls cannot be edited with PUT."},
    }
    for operation in (streams["post"], stream_update, message_create, message_update):
        operation["responses"][400] = {
            "description": "Invalid payload, encryption metadata, kind, or stream role.",
        }
    return specification


def report_schema() -> oa_utils.Schema:
    body = messenger_reports.BODY.to_openapi_spec({})
    body["required"] = messenger_reports.REQUIRED
    body["additionalProperties"] = False
    receipt = _object_schema(
        {
            "report_uuid": {"type": "string", "format": "uuid"},
            "created_at": {"type": "string", "format": "date-time"},
        },
        ["report_uuid", "created_at"],
    )
    return oa_utils.Schema(
        summary="Report a visible item privately",
        request_body=_request_body(body),
        responses={
            200: {
                "description": "Receipt for a new report or an identical retry.",
                "content": {"application/json": {"schema": receipt}},
            },
            400: _restalchemy_error_response("Invalid report body."),
            404: _restalchemy_error_response("The target is missing or inaccessible."),
            409: _restalchemy_error_response("Report UUID reused with different data."),
        },
    )


def add_poll_contract(specification: dict, root: str) -> dict:
    message_path = f"{root}messages/{{WorkspaceUserMessageUuid}}"
    for action, body in polls.ACTION_BODIES.items():
        operation = specification["paths"][f"{message_path}/actions/{action}/invoke"][
            "post"
        ]
        operation["requestBody"] = _request_body(body.to_openapi_spec({}))
        operation["responses"] = {
            200: _external_response("#/components/schemas/WorkspaceUserMessage_Get"),
            400: {"description": "Invalid action body, question, or option."},
            403: {"description": "The current member cannot perform this action."},
            404: {"description": "The message is unavailable."},
            409: {
                "description": "The poll is closed or its configuration does not allow this change."
            },
            "default": {"$ref": "#/components/responses/Error"},
        }
    operation = specification["paths"][f"{message_path}/poll_voters/"]["get"]
    operation["description"] = (
        "List voters of one option in an accessible non-anonymous poll in ascending user UUID order."
    )
    operation["parameters"] = [
        {"$ref": "#/components/parameters/WorkspaceUserMessageUuid"},
        *[
            {
                "name": name,
                "in": "query",
                "required": True,
                "schema": {"type": "string", "format": "uuid"},
            }
            for name in ("question_uuid", "option_uuid")
        ],
        {
            "name": "page_limit",
            "in": "query",
            "schema": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
        },
        {
            "name": "page_marker",
            "in": "query",
            "schema": {"type": "string", "format": "uuid"},
            "description": "Exclusive UUID boundary, including when that user has withdrawn their vote.",
        },
    ]
    operation["responses"] = {
        **operation["responses"],
        400: {"description": "Invalid question, option, or pagination parameters."},
        403: {"description": "This poll is anonymous."},
        404: {"description": "The message is unavailable."},
    }
    return specification


def _pagination_marker_schema(path: str) -> dict[str, typing.Any]:
    if path.endswith("/events/"):
        return {"type": "integer", "minimum": 0}
    return {"type": "string", "format": "uuid"}


def add_collection_pagination_contract(
    specification: dict[str, typing.Any],
    components: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    for path, path_item in specification["paths"].items():
        operation = path_item.get("get")
        if operation is None:
            continue
        response = operation.get("responses", {}).get(200, {})
        schema = (
            response.get("content", {}).get("application/json", {}).get("schema", {})
        )
        if schema.get("type") != "array":
            continue
        marker_schema = _pagination_marker_schema(path)
        parameters = operation.setdefault("parameters", [])
        resolved_parameters = (
            _component_parameter(components, parameter) for parameter in parameters
        )
        existing = {
            (parameter["in"], parameter["name"]) for parameter in resolved_parameters
        }
        for parameter in (
            PAGINATION_LIMIT_PARAMETER,
            {
                "name": "page_marker",
                "in": "query",
                "description": "Last resource identifier from the previous page.",
                "schema": marker_schema,
            },
        ):
            if (parameter["in"], parameter["name"]) not in existing:
                parameters.append(copy.deepcopy(parameter))
        operation["responses"][200]["headers"] = {
            "X-Pagination-Limit": {
                "description": "Requested page limit.",
                "schema": {"type": "integer"},
            },
            "X-Pagination-Marker": {
                "description": (
                    "Continuation marker. Present only when another resource exists."
                ),
                "schema": copy.deepcopy(marker_schema),
            },
        }
    return specification


def add_message_pagination_contract(
    specification: dict[str, typing.Any],
    path: str,
    components: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    operation = specification["paths"][path]["get"]
    parameters = operation.setdefault("parameters", [])
    resolved_parameters = (
        _component_parameter(components, parameter) for parameter in parameters
    )
    existing = {
        (parameter["in"], parameter["name"]) for parameter in resolved_parameters
    }
    parameters.extend(
        copy.deepcopy(parameter)
        for parameter in MESSAGE_PAGINATION_PARAMETERS
        if (parameter["in"], parameter["name"]) not in existing
    )
    operation["responses"][200]["headers"] = copy.deepcopy(MESSAGE_PAGINATION_HEADERS)
    return specification


def add_draft_contract(
    specification: dict[str, typing.Any],
    path: str,
    components: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    schemas = components["components"]["schemas"]
    collection = specification["paths"][path]
    operation = collection["get"]
    operation["description"] = DRAFT_SIDE_EFFECTS_DESCRIPTION
    operation["parameters"] = copy.deepcopy(DRAFT_PAGINATION_PARAMETERS)
    operation["responses"][200]["headers"] = copy.deepcopy(MESSAGE_PAGINATION_HEADERS)

    create = collection["post"]
    create["description"] = DRAFT_SIDE_EFFECTS_DESCRIPTION
    create_schema = _component_schema(schemas, "WorkspaceDraft_Create")
    create["requestBody"]["content"]["application/json"]["schema"] = {
        "type": "object",
        "required": ["uuid", "stream_uuid", "topic_uuid", "payload"],
        "properties": {
            name: {
                key: value
                for key, value in copy.deepcopy(
                    create_schema["properties"][name]
                ).items()
                if key != "readOnly"
            }
            for name in ("uuid", "stream_uuid", "topic_uuid", "payload")
        },
    }
    create["requestBody"]["content"]["application/json"]["schema"]["properties"][
        "payload"
    ] = copy.deepcopy(DRAFT_PAYLOAD_SCHEMA)
    create["responses"][200] = copy.deepcopy(create["responses"][201])
    create["responses"][200]["description"] = (
        "Existing draft returned for an identical idempotent create."
    )
    for status in (200, 201):
        create["responses"][status]["headers"] = copy.deepcopy(DRAFT_ETAG_HEADER)
    create["responses"][409] = {
        "description": "The UUID exists with different canonical create fields.",
        "content": {
            "application/json": {
                "schema": copy.deepcopy(DRAFT_ERROR_SCHEMA),
            }
        },
    }

    resource_path = f"{path}{{WorkspaceDraftUuid}}"
    resource = specification["paths"][resource_path]
    resource["get"]["description"] = DRAFT_SIDE_EFFECTS_DESCRIPTION
    resource["get"]["responses"][200]["headers"] = copy.deepcopy(DRAFT_ETAG_HEADER)
    for method in ("put", "delete"):
        mutation = resource[method]
        mutation["description"] = DRAFT_SIDE_EFFECTS_DESCRIPTION
        mutation.setdefault("parameters", []).append(
            copy.deepcopy(DRAFT_IF_MATCH_PARAMETER)
        )
        mutation["responses"][412] = {
            "description": "Revision mismatch; body and ETag contain current draft.",
            "headers": copy.deepcopy(DRAFT_ETAG_HEADER),
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["current"],
                        "properties": {
                            "current": {
                                "$ref": "#/components/schemas/WorkspaceDraft_Get"
                            }
                        },
                    }
                }
            },
        }
        mutation["responses"][428] = {
            "description": "If-Match is required.",
            "content": {
                "application/json": {
                    "schema": copy.deepcopy(DRAFT_ERROR_SCHEMA),
                }
            },
        }
    resource["put"]["responses"][200]["headers"] = copy.deepcopy(DRAFT_ETAG_HEADER)
    resource["put"]["requestBody"]["content"]["application/json"]["schema"] = {
        "type": "object",
        "required": ["payload"],
        "additionalProperties": False,
        "properties": {"payload": copy.deepcopy(DRAFT_PAYLOAD_SCHEMA)},
    }
    return specification


def add_topic_summary_contract(
    specification: dict[str, typing.Any],
    root: str,
    components: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    schemas = components["components"]["schemas"]
    summary_properties = {
        "summary": {
            "type": "string",
            "minLength": 1,
            "maxLength": 4096,
            "nullable": True,
            "readOnly": True,
            "description": "Latest LLM-generated topic summary.",
        },
        "summary_last_message_uuid": {
            "type": "string",
            "format": "uuid",
            "nullable": True,
            "readOnly": True,
            "description": "Latest topic message included in the summary.",
        },
        "summary_has_new_messages": {
            "type": "boolean",
            "nullable": True,
            "readOnly": True,
            "description": (
                "Null without a summary; otherwise whether the current latest "
                "message differs from the stored summary boundary."
            ),
        },
        "summary_enabled": {
            "type": "boolean",
            "readOnly": True,
            "description": (
                "Whether the server-side worker may generate summaries for "
                "this topic. Existing summary text remains readable when false."
            ),
        },
        "summary_system_prompt": {
            "type": "string",
            "minLength": 1,
            "maxLength": 16384,
            "nullable": True,
            "readOnly": True,
            "description": (
                "Topic-specific LLM system prompt, or null for the default."
            ),
        },
        "summary_reasoning_effort": {
            "type": "string",
            "enum": ["off", "minimal", "low", "medium", "high"],
            "nullable": True,
            "readOnly": True,
            "description": (
                "Per-summary reasoning choice. Off explicitly disables "
                "reasoning; null omits the provider option."
            ),
        },
    }
    for name in schemas:
        if name.startswith("WorkspaceUserTopic_"):
            schema = _component_schema(schemas, name)
            schema["properties"].update(copy.deepcopy(summary_properties))

    topic_path = f"{root}stream_topics/{{WorkspaceUserTopicUuid}}"
    response = _external_response(
        "#/components/schemas/WorkspaceUserTopic_Get",
    )
    prompt_action = specification["paths"][
        f"{topic_path}/actions/set_summary_prompt/invoke"
    ]["post"]
    prompt_action["description"] = (
        "Update topic-specific summary configuration. A null prompt restores "
        "the default; summary_enabled controls whether the worker may refresh "
        "this topic. The caller must be a stream owner or administrator."
    )
    prompt_schema = _object_schema(
        {
            "summary_system_prompt": {
                "type": "string",
                "minLength": 1,
                "maxLength": 16384,
                "nullable": True,
            },
            "summary_reasoning_effort": {
                "type": "string",
                "enum": ["off", "minimal", "low", "medium", "high"],
                "nullable": True,
                "description": (
                    "Per-summary reasoning choice. Off explicitly disables "
                    "reasoning; null omits the provider option."
                ),
            },
            "summary_enabled": {"type": "boolean"},
        },
        [],
    )
    prompt_schema["minProperties"] = 1
    prompt_action["requestBody"] = _request_body(prompt_schema)
    prompt_action["responses"][200] = copy.deepcopy(response)
    prompt_action["responses"][403] = {
        "description": "The stream role cannot update summary configuration.",
        "content": {
            "application/json": {
                "schema": copy.deepcopy(TOPIC_SUMMARY_ERROR_SCHEMA),
            }
        },
    }
    return specification


def add_topic_summary_management_contract(
    specification: dict[str, typing.Any],
    root: str,
    components: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    del components
    endpoint_properties = {
        "name": {"type": "string", "minLength": 1, "maxLength": 255},
        "base_url": {
            "type": "string",
            "format": "uri",
            "maxLength": 2048,
            "description": "OpenAI-compatible API base URL.",
        },
        "model": {"type": "string", "minLength": 1, "maxLength": 255},
        "enabled": {"type": "boolean", "default": True},
        "priority": {
            "type": "integer",
            "minimum": 0,
            "maximum": 1000000,
            "default": 100,
            "description": "Lower values are selected first; UUID breaks ties.",
        },
        "supports_vision": {"type": "boolean", "default": False},
        "supports_reasoning": {"type": "boolean", "default": False},
        "temperature": {
            "type": "number",
            "minimum": 0.0,
            "maximum": 2.0,
            "default": 0.2,
        },
        "max_output_tokens": {
            "type": "integer",
            "minimum": 1,
            "maximum": 32768,
            "default": 512,
        },
        "top_p": {
            "type": "number",
            "minimum": 0.0,
            "maximum": 1.0,
            "default": 1.0,
        },
        "presence_penalty": {
            "type": "number",
            "minimum": -2.0,
            "maximum": 2.0,
            "default": 0.0,
        },
        "frequency_penalty": {
            "type": "number",
            "minimum": -2.0,
            "maximum": 2.0,
            "default": 0.0,
        },
        "api_key": {
            "type": "string",
            "minLength": 1,
            "maxLength": 8192,
            "writeOnly": True,
            "description": (
                "Stored encrypted by the server and never returned by any API."
            ),
        },
    }
    collection = specification["paths"][f"{root}topic_summary_endpoints/"]
    collection["get"]["parameters"] = []
    collection["get"]["description"] = (
        "List global endpoints in deterministic priority and UUID order. "
        "Requires workspace.topic_summary_endpoint.manage."
    )
    collection["post"]["description"] = (
        "Create a global OpenAI-compatible LLM endpoint. Requires "
        "workspace.topic_summary_endpoint.manage."
    )
    collection["post"]["requestBody"] = _request_body(
        _object_schema(
            {
                "uuid": {"type": "string", "format": "uuid"},
                **copy.deepcopy(endpoint_properties),
            },
            ["uuid", "name", "base_url", "model", "api_key"],
        )
    )
    endpoint_path = next(
        path
        for path in specification["paths"]
        if path.startswith(f"{root}topic_summary_endpoints/{{")
    )
    resource = specification["paths"][endpoint_path]
    resource["get"]["description"] = (
        "Read a global endpoint. Requires workspace.topic_summary_endpoint.manage."
    )
    resource["put"]["description"] = (
        "Update, enable, disable, or reprioritize a global endpoint. "
        "Requires workspace.topic_summary_endpoint.manage."
    )
    update_schema = _object_schema(copy.deepcopy(endpoint_properties), [])
    update_schema["minProperties"] = 1
    resource["put"]["requestBody"] = _request_body(update_schema)
    resource["delete"]["description"] = (
        "Delete a global endpoint. Requires workspace.topic_summary_endpoint.manage."
    )

    settings_path = next(
        path
        for path in specification["paths"]
        if path.startswith(f"{root}topic_summary_settings/{{")
    )
    settings = specification["paths"][settings_path]
    settings_parameter_name = settings_path.rsplit("{", 1)[1].removesuffix("}")
    settings_parameter = {
        "name": settings_parameter_name,
        "in": "path",
        "required": True,
        "description": "Current Workspace project UUID.",
        "schema": {"type": "string", "format": "uuid"},
    }
    for operation in settings.values():
        operation["parameters"] = [copy.deepcopy(settings_parameter)]
    settings["get"]["description"] = (
        "Read the global and current-project topic summarization gates."
    )
    settings["put"]["description"] = (
        "Set both topic summarization gates. The worker runs only when both "
        "are enabled. Requires workspace.topic_summary_settings.manage."
    )
    settings["put"]["requestBody"] = _request_body(
        _object_schema(
            {
                "global_enabled": {"type": "boolean"},
                "project_enabled": {"type": "boolean"},
            },
            ["global_enabled", "project_enabled"],
        )
    )
    return specification


def add_current_user_contract(
    specification: dict[str, typing.Any],
    path: str,
) -> dict[str, typing.Any]:
    operation = specification["paths"][path]["get"]
    operation["parameters"] = []
    operation["responses"][200] = {
        "description": "WorkspaceUser_Get",
        "content": {
            "application/json": {
                "schema": {
                    "$ref": "#/components/schemas/WorkspaceUser_Get",
                },
            },
        },
    }
    return specification


def _write_fields(
    schemas: dict[str, typing.Any],
    name: str,
    action: str,
    fields: tuple[str, ...],
    required: list[str] | None = None,
) -> None:
    public_fields = schemas[f"{name}_Get"]["properties"]
    properties = {field: copy.deepcopy(public_fields[field]) for field in fields}
    for schema in properties.values():
        schema.pop("readOnly", None)
    schemas[f"{name}_{action}"] = _object_schema(properties, required or [])
    if action == "Update":
        schemas[f"{name}_{action}"]["minProperties"] = 1


def _kind_schema(schema: dict[str, typing.Any], required: tuple[str, ...]) -> None:
    schema["required"] = ["kind", *required]
    schema["additionalProperties"] = False
    schema.pop("example", None)


def add_external_account_contract(
    specification: dict[str, typing.Any],
    components: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    schemas = components["components"]["schemas"]
    settings = _component_schema(schemas, "ExternalAccount_Get")["properties"][
        "settings"
    ]
    settings["description"] = (
        "Provider-specific settings. IMAP/SMTP uses email, optional username, and imap/smtp "
        "objects with host, port, and tls (implicit or starttls). "
        "Password is required to connect or reconnect and is never returned."
    )
    settings["properties"] = {"password": {"type": "string", "writeOnly": True}}
    for path in ("/v1/external_accounts/", "/v1/messenger/external_accounts/"):
        operation = specification["paths"][path]["get"]
        operation["parameters"] = [
            parameter
            for parameter in operation["parameters"]
            if parameter.get("$ref")
            != "#/components/parameters/ExternalAccount_settings"
        ]
    return specification


def add_mail_contract(
    specification: dict[str, typing.Any],
    components: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    schemas = components["components"]["schemas"]
    folders = ("external_account_uuid", "name", "kind")
    _write_fields(schemas, "MailFolder", "Create", ("uuid", *folders), ["name"])
    _write_fields(schemas, "MailFolder", "Update", folders)

    for name in ("MailMessage", "MailDraft"):
        fields = schemas[f"{name}_Get"]["properties"]
        payload = fields["payload"]
        payload.pop("example", None)
        multipart = payload["oneOf"][0]
        _kind_schema(multipart, ("parts",))
        for part in multipart["properties"]["parts"]["items"]["oneOf"]:
            _kind_schema(part, ("content",))
        fields["attachment_urns"]["items"]["description"] = (
            "Visible Workspace urn:file identifier. Bytes remain in S3."
        )

    draft_fields = (
        "from_address",
        "to_addresses",
        "cc_addresses",
        "bcc_addresses",
        "reply_to_uuid",
        "subject",
        "payload",
        "attachment_urns",
    )
    _write_fields(
        schemas,
        "MailDraft",
        "Create",
        ("uuid", "folder_uuid", *draft_fields),
        ["folder_uuid"],
    )
    _write_fields(schemas, "MailDraft", "Update", draft_fields)
    paths = specification["paths"]
    paths["/v1/mail/drafts/{MailDraftUuid}/actions/send/invoke"]["post"][
        "description"
    ] = "Atomically publish a queued message and record one durable send intent."
    return specification


def add_calendar_contract(
    specification: dict[str, typing.Any],
    components: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    schemas = components["components"]["schemas"]
    payload = schemas["CalendarEvent_Get"]["properties"]["payload"]
    payload.pop("example", None)
    _kind_schema(payload["oneOf"][0], ("title", "starts_at", "ends_at"))
    _write_fields(
        schemas,
        "Calendar",
        "Create",
        ("uuid", "name"),
        ["name"],
    )
    _write_fields(schemas, "Calendar", "Update", ("name",), ["name"])
    _write_fields(
        schemas,
        "CalendarEvent",
        "Create",
        (
            "uuid",
            "calendar_uuid",
            "participant_uuids",
            "participants_can_edit",
            "payload",
        ),
        ["calendar_uuid", "payload"],
    )
    _write_fields(
        schemas,
        "CalendarEvent",
        "Update",
        ("participant_uuids", "participants_can_edit", "payload"),
        ["payload"],
    )
    operation = specification["paths"]["/v1/calendar/events/"]["get"]
    operation["parameters"].extend(
        {
            "name": name,
            "in": "query",
            "description": description,
            "schema": {"type": "string", "format": "date-time"},
        }
        for name, description in (
            ("starts_before", "Return events starting strictly before this UTC time."),
            ("ends_after", "Return events ending strictly after this UTC time."),
        )
    )
    return specification


def add_events_cursor_contract(
    specification: dict[str, typing.Any],
    events_path: str,
    epoch_path: str,
    components: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    operation = specification["paths"][events_path]["get"]
    parameters = operation.setdefault("parameters", [])
    if not any(
        _component_parameter(components, parameter)["name"] == "epoch_generation"
        for parameter in parameters
    ):
        parameters.append(
            {
                "name": "epoch_generation",
                "in": "query",
                "description": "Generation paired with a non-zero epoch cursor.",
                "schema": {"type": "string"},
            }
        )
    operation["responses"][410] = {
        "description": "The retained event journal cannot satisfy the cursor.",
        "headers": {
            "Cache-Control": {
                "schema": {"type": "string", "enum": ["no-store"]},
            }
        },
        "content": {
            "application/json": {"schema": copy.deepcopy(EVENT_CURSOR_EXPIRED_SCHEMA)}
        },
    }
    specification["paths"][epoch_path]["get"]["responses"][200]["content"] = {
        "application/json": {"schema": copy.deepcopy(EVENT_CURSOR_SCHEMA)}
    }
    return specification


def add_sticker_catalog_contract(
    specification: dict[str, typing.Any],
    root: str,
    components: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    """Replace technical Sticker model paths with the public catalog contract."""

    component_values = components["components"]
    component_values.setdefault("securitySchemes", {})["bearerAuth"] = {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "JWT",
    }
    schemas = component_values["schemas"]
    schemas.setdefault(
        "RestAlchemyError",
        copy.deepcopy(RESTALCHEMY_ERROR_SCHEMA),
    )
    schemas["StickerMedia"] = _object_schema(
        {
            "format": {"type": "string", "enum": ["gif", "webp", "png"]},
            "width": {"type": "integer", "minimum": 1},
            "height": {"type": "integer", "minimum": 1},
            "url": {"type": "string", "minLength": 1},
        },
        ["format", "url"],
    )
    schemas["StickerCard"] = _object_schema(
        {
            "id": {"type": "string", "format": "uuid"},
            "title": {"type": "string", "minLength": 1, "maxLength": 200},
            "alt_text": {"type": "string", "maxLength": 500},
            "emoji": {
                "type": "array",
                "maxItems": 5,
                "items": {"type": "string", "minLength": 1, "maxLength": 128},
            },
            "tags": {
                "type": "array",
                "maxItems": 64,
                "items": {"type": "string", "minLength": 1, "maxLength": 64},
            },
            "category": {"type": "string", "enum": ["gif", "sticker"]},
            "media": {"$ref": "#/components/schemas/StickerMedia"},
            "is_favorite": {
                "type": "boolean",
                "description": "Whether the current user has starred this sticker.",
            },
        },
        [
            "id",
            "title",
            "alt_text",
            "emoji",
            "tags",
            "category",
            "media",
            "is_favorite",
        ],
    )
    schemas["StickerImportResult"] = _object_schema(
        {
            "created": {"type": "integer", "minimum": 0},
            "duplicates": {"type": "integer", "minimum": 0},
            "items": {
                "type": "array",
                "items": _object_schema(
                    {
                        "client_id": {"type": "string", "format": "uuid"},
                        "file": {"type": "string", "minLength": 1},
                        "status": {
                            "type": "string",
                            "enum": ["created", "duplicate"],
                        },
                        "sticker_uuid": {"type": "string", "format": "uuid"},
                    },
                    ["client_id", "file", "status", "sticker_uuid"],
                ),
            },
        },
        ["created", "duplicates", "items"],
    )
    for name in ("Sticker_Filter", "Sticker_Get", "Sticker_Update"):
        schemas.pop(name, None)
    generated_item_path = f"{root}stickers/{{StickerUuid}}"
    for path in tuple(specification["paths"]):
        if path == generated_item_path or path.startswith(f"{generated_item_path}/"):
            specification["paths"].pop(path)

    security: list[dict[str, list[str]]] = [{"bearerAuth": []}]

    json_card = {
        "description": "Public sticker card.",
        "content": {
            "application/json": {"schema": {"$ref": "#/components/schemas/StickerCard"}}
        },
    }
    json_list = {
        "description": "Sticker catalog page.",
        "headers": {
            "ETag": {"schema": {"type": "string"}},
            "Cache-Control": {"schema": {"type": "string"}},
            "X-Pagination-Limit": {"schema": {"type": "integer"}},
            "X-Pagination-Marker": {
                "schema": {"type": "string"},
                "description": "Opaque continuation marker, when another page exists.",
            },
        },
        "content": {
            "application/json": {
                "schema": {
                    "type": "array",
                    "items": {"$ref": "#/components/schemas/StickerCard"},
                }
            }
        },
    }
    collection_path = f"{root}stickers/"
    item_path = f"{root}stickers/{{sticker_uuid}}"
    sticker_uuid_parameter = {
        "name": "sticker_uuid",
        "in": "path",
        "required": True,
        "schema": {"type": "string", "format": "uuid"},
    }
    specification["paths"][collection_path] = {
        "get": {
            "operationId": "ListStickers",
            "security": security,
            "parameters": [
                {
                    "name": "q",
                    "in": "query",
                    "schema": {"type": "string", "maxLength": 200},
                },
                {
                    "name": "favorite",
                    "in": "query",
                    "schema": {"type": "boolean", "default": False},
                },
                {
                    "name": "uuid",
                    "in": "query",
                    "style": "form",
                    "explode": True,
                    "schema": {
                        "type": "array",
                        "maxItems": 100,
                        "items": {"type": "string", "format": "uuid"},
                    },
                },
                {
                    "name": "category",
                    "in": "query",
                    "schema": {"type": "string", "enum": ["gif", "sticker"]},
                },
                {
                    "name": "format",
                    "in": "query",
                    "schema": {"type": "string", "enum": ["gif", "webp", "png"]},
                },
                {
                    "name": "page_limit",
                    "in": "query",
                    "schema": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 100,
                        "default": 50,
                    },
                },
                {
                    "name": "page_marker",
                    "in": "query",
                    "description": "Opaque base64url continuation marker.",
                    "schema": {"type": "string"},
                },
                {
                    "name": "If-None-Match",
                    "in": "header",
                    "schema": {"type": "string"},
                },
            ],
            "responses": {
                200: json_list,
                400: _restalchemy_error_response(
                    "Invalid catalog query or continuation marker."
                ),
                304: {
                    "description": "The private catalog representation is unchanged.",
                    "headers": copy.deepcopy(json_list["headers"]),
                },
            },
        }
    }
    specification["paths"][item_path] = {
        "get": {
            "operationId": "GetSticker",
            "security": security,
            "parameters": [copy.deepcopy(sticker_uuid_parameter)],
            "responses": {
                200: copy.deepcopy(json_card),
                400: _restalchemy_error_response("Invalid sticker UUID."),
                404: _restalchemy_error_response("Sticker is not available."),
            },
        },
        "put": {
            "operationId": "UpdateSticker",
            "security": security,
            "x-required-permission": "workspace.sticker_catalog.manage",
            "parameters": [copy.deepcopy(sticker_uuid_parameter)],
            "requestBody": _request_body(
                {
                    "type": "object",
                    "minProperties": 1,
                    "additionalProperties": False,
                    "properties": {
                        key: copy.deepcopy(value)
                        for key, value in schemas["StickerCard"]["properties"].items()
                        if key
                        in {
                            "title",
                            "alt_text",
                            "emoji",
                            "tags",
                            "category",
                        }
                    },
                }
            ),
            "responses": {
                200: copy.deepcopy(json_card),
                400: _restalchemy_error_response(
                    "Invalid sticker UUID or request body."
                ),
                403: _restalchemy_error_response(
                    "Sticker catalog management is forbidden."
                ),
                404: _restalchemy_error_response("Sticker was not found."),
            },
        },
        "delete": {
            "operationId": "DeleteSticker",
            "security": security,
            "x-required-permission": "workspace.sticker_catalog.manage",
            "parameters": [copy.deepcopy(sticker_uuid_parameter)],
            "responses": {
                204: {"description": "Sticker deleted."},
                400: _restalchemy_error_response("Invalid sticker UUID."),
                403: _restalchemy_error_response(
                    "Sticker catalog management is forbidden."
                ),
                404: _restalchemy_error_response("Sticker was not found."),
            },
        },
    }
    download_path = f"{item_path}/actions/download"
    specification["paths"][download_path] = {
        "get": {
            "operationId": "DownloadSticker",
            "security": security,
            "parameters": [
                copy.deepcopy(sticker_uuid_parameter),
                {
                    "name": "If-None-Match",
                    "in": "header",
                    "schema": {"type": "string"},
                },
            ],
            "responses": {
                200: {
                    "description": "Raw sticker media bytes.",
                    "headers": {
                        "ETag": {"schema": {"type": "string"}},
                        "Cache-Control": {"schema": {"type": "string"}},
                    },
                    "content": {
                        content_type: {"schema": {"type": "string", "format": "binary"}}
                        for content_type in ("image/gif", "image/webp", "image/png")
                    },
                },
                304: {
                    "description": "Media is unchanged and still downloadable.",
                    "headers": {
                        "ETag": {"schema": {"type": "string"}},
                        "Cache-Control": {"schema": {"type": "string"}},
                    },
                },
                400: _restalchemy_error_response("Invalid sticker UUID."),
                404: _restalchemy_error_response(
                    "Sticker or media object is not available."
                ),
            },
        }
    }
    for action in ("star", "unstar"):
        specification["paths"][f"{item_path}/actions/{action}/invoke"] = {
            "post": {
                "operationId": f"{action.title()}Sticker",
                "security": security,
                "parameters": [copy.deepcopy(sticker_uuid_parameter)],
                "responses": {
                    200: {"description": "Success."},
                    400: _restalchemy_error_response("Invalid sticker UUID."),
                    404: _restalchemy_error_response("Sticker was not found."),
                },
            }
        }
    specification["paths"][f"{root}stickers/actions/import_archive/invoke"] = {
        "post": {
            "operationId": "ImportStickerArchive",
            "security": security,
            "x-required-permission": "workspace.sticker_catalog.manage",
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": _object_schema(
                            {
                                "archive": {
                                    "type": "string",
                                    "format": "binary",
                                }
                            },
                            ["archive"],
                        )
                    }
                },
            },
            "responses": {
                200: {
                    "description": "Archive import result.",
                    "content": {
                        "application/json": {
                            "schema": {
                                "$ref": "#/components/schemas/StickerImportResult"
                            }
                        }
                    },
                },
                400: _restalchemy_error_response("Invalid sticker archive."),
                403: _restalchemy_error_response(
                    "Sticker catalog management is forbidden."
                ),
            },
        }
    }
    return specification


def add_calls_contract(specification: dict, components: dict) -> dict:
    paths = specification["paths"]
    messages = "/v1/messenger/messages/"
    message = messages + "{WorkspaceUserMessageUuid}"
    for path in ("/v1/events/", messages, message):
        paths[path]["get"].setdefault("parameters", []).append(
            {
                "name": "X-Workspace-Call-Cards",
                "in": "header",
                "required": False,
                "description": "Set to 1 to receive call cards. Other clients receive Markdown.",
                "schema": {"type": "string", "enum": ["1"]},
            }
        )
    collection = "/v1/calls/meets/"
    item = collection + "{MeetUuid}"
    schemas = components["components"]["schemas"]
    meet = schemas["Meet_Get"]
    meet["properties"]["topic_uuid"].pop("nullable", None)
    meet["required"] = list(meet["properties"])
    schemas["Meet_Create"] = {"$ref": "#/components/schemas/Meet_Get"}
    components["components"]["parameters"].pop("Meet_user_uuid", None)
    listing = paths[collection]["get"]
    listing["parameters"] = [
        parameter
        for parameter in listing["parameters"]
        if parameter.get("$ref") != "#/components/parameters/Meet_user_uuid"
    ]
    for parameter in listing["parameters"]:
        if parameter.get("name") == "q":
            parameter["x-ra-filter-fields"] = sorted(meet["properties"])
            parameter["example"] = 'topic_uuid = "10000000-0000-4000-8000-000000000001"'
    listing["description"] = (
        "Active calls in readable topics. Empty rooms expire after 60 seconds."
    )
    identifier = {"type": "string", "format": "uuid"}
    create = paths[collection]["post"]
    create["requestBody"] = _request_body(
        _object_schema(
            {"uuid": identifier, "topic_uuid": identifier}, ["uuid", "topic_uuid"]
        )
    )
    create["responses"][201]["headers"] = {"Location": {"schema": {"type": "string"}}}
    create["responses"][409] = _restalchemy_error_response("Reused call UUID.")
    create["description"] = (
        "Start a call and post one server-generated call card in an unencrypted topic."
    )
    join = paths[item + "/actions/join/invoke"]["post"]
    leave = paths[item + "/actions/leave/invoke"]["post"]
    for action in (join, leave):
        action["requestBody"] = _request_body(
            _object_schema({"device_uuid": identifier}, ["device_uuid"])
        )
        action["responses"] = {}
    for operation in (join, leave, create, paths[item]["get"]):
        operation["responses"][404] = _restalchemy_error_response(
            "No visible topic or active call."
        )
        operation["responses"][400] = _restalchemy_error_response("Invalid input.")
    for operation in (join, leave, create):
        operation["responses"][503] = _restalchemy_error_response(
            "Media server unavailable."
        )
    join["requestBody"] = _request_body(
        _object_schema(
            {"device_uuid": identifier, "invite_uuid": identifier}, ["device_uuid"]
        )
    )
    join["responses"][409] = _restalchemy_error_response(
        "Invite declined or cancelled."
    )
    grant_tag = {"type": "string", "pattern": '^"[0-9a-f-]{36}"$'}
    join["responses"][429] = _restalchemy_error_response(
        "The device, user or project limit for call connections was reached."
    )
    join["responses"][200] = {
        "description": "Short-lived credentials for this device only. Replaces its previous connection.",
        "headers": {
            "Cache-Control": {"schema": {"type": "string", "enum": ["no-store"]}},
            "ETag": {
                "description": "Strong tag for this admission.",
                "schema": grant_tag,
            },
        },
        "content": {
            "application/json": {
                "schema": _object_schema(
                    {
                        "rtc_url": {"type": "string", "format": "uri"},
                        "access_token": {"type": "string"},
                    },
                    ["rtc_url", "access_token"],
                )
            }
        },
    }
    leave["parameters"].append(
        {
            "name": "If-Match",
            "in": "header",
            "required": True,
            "description": "Copy the ETag from the join response, including quotes.",
            "schema": dict(grant_tag),
        }
    )
    leave["responses"][204] = {"description": "This device has left the call."}
    leave["responses"][412] = _restalchemy_error_response(
        "This admission was replaced."
    )
    leave["responses"][428] = _restalchemy_error_response("If-Match is required.")
    links = "/v1/calls/links/"
    link = links + "{LinkUuid}"
    schema = schemas["Link_Get"]
    schema["required"] = list(schema["properties"])
    schemas["Link_Create"] = {"$ref": "#/components/schemas/Link_Get"}
    paths[links]["get"]["description"] = (
        "My reusable call links, excluding revoked links."
    )
    make_link = paths[links]["post"]
    make_link["requestBody"] = _request_body(
        _object_schema({"allow_guests": {"type": "boolean", "default": False}}, [])
    )
    make_link["responses"][201]["headers"] = {
        "Location": {"schema": {"type": "string"}}
    }
    make_link["responses"][503] = copy.deepcopy(create["responses"][503])
    paths[link]["delete"]["description"] = (
        "Owner only. Block new admissions and disconnect unregistered guests."
    )
    for root in ("/v1/public/", "/v1/public/calls/"):
        paths[root]["get"]["security"] = []
    public_link = "/v1/public/calls/links/{LinkUuid}"
    preview = paths[public_link + "/actions/preview/invoke"]["get"]
    preview.pop("requestBody", None)
    preview["security"] = [{"bearerAuth": []}, {}]
    preview["responses"] = {
        200: {
            "description": "Guest policy and, for members only, the link project. Does not start a meeting.",
            "content": {
                "application/json": {
                    "schema": _object_schema(
                        {"allow_guests": {"type": "boolean"}, "project_id": identifier},
                        ["allow_guests"],
                    )
                }
            },
        }
    }
    enter = paths[public_link + "/actions/join/invoke"]["post"]
    enter["description"] = (
        "Atomically start or join the current call. Send a device UUID with a project bearer. "
        "Use increasing join_order values across tabs to protect member re-entry. "
        "Only anonymous guests supply a display name. Keep guest_token in memory for leave."
    )
    enter["security"] = [{"bearerAuth": []}, {}]
    enter["requestBody"] = _request_body(
        {
            "oneOf": [
                _object_schema(
                    {
                        "device_uuid": identifier,
                        "join_order": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 2**53 - 1,
                        },
                    },
                    ["device_uuid"],
                ),
                _object_schema(
                    {
                        "device_uuid": identifier,
                        "name": {"type": "string", "minLength": 1, "maxLength": 64},
                    },
                    ["device_uuid", "name"],
                ),
            ]
        }
    )
    enter["responses"] = copy.deepcopy(join["responses"])
    enter["responses"].pop(409)
    enter["responses"][412] = _restalchemy_error_response(
        "An equal or newer ordered member admission is active on this device."
    )
    enter["responses"][200]["description"] = (
        "Media credentials and a separate leave token for each guest admission."
    )
    grant = enter["responses"][200]["content"]["application/json"]["schema"]
    grant["properties"].update(
        meet_uuid=identifier, identity={"type": "string"}, can_end={"type": "boolean"}
    )
    grant["required"] = list(grant["properties"])
    grant["properties"]["guest_token"] = {
        "type": "string",
        "pattern": "^wsg_[A-Za-z0-9_-]{43}$",
        "description": "Returned only to guests. Authorizes leave for this admission only.",
    }
    components["components"]["securitySchemes"]["guestBearer"] = {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "opaque",
    }
    public_leave = paths["/v1/public/calls/meets/{MeetUuid}/actions/leave/invoke"][
        "post"
    ]
    for field in ("parameters", "responses", "requestBody"):
        public_leave[field] = copy.deepcopy(leave[field])
    public_leave["security"] = [{"bearerAuth": []}, {"guestBearer": []}]
    public_leave["responses"][401] = {"description": "Invalid guest bearer format."}
    public_leave["description"] = (
        "Send the project bearer or guest_token as Bearer, device UUID and admission ETag."
    )
    end = paths[item + "/actions/end/invoke"]["post"]
    end["requestBody"] = _request_body(_object_schema({}, []))
    end["responses"] = {
        204: {
            "description": "Link owner ended this meeting. The link can be used again."
        }
    }
    for operation in (paths[link]["get"], paths[link]["delete"], preview, enter, end):
        operation["responses"][404] = _restalchemy_error_response(
            "Unavailable link or meeting."
        )
        operation["responses"][400] = _restalchemy_error_response("Invalid input.")
    invites = "/v1/calls/invites/"
    invite = invites + "{InviteUuid}"
    schema = schemas["Invite_Get"]
    schema["required"] = list(schema["properties"])
    schemas["Invite_Create"] = {"$ref": "#/components/schemas/Invite_Get"}
    components["components"]["parameters"].pop("Invite_viewer_uuid", None)
    listing = paths[invites]["get"]
    listing["description"] = (
        "Personal history and ringing invitations visible to connected members."
    )
    listing["parameters"] = [
        p
        for p in listing["parameters"]
        if p.get("$ref") != "#/components/parameters/Invite_viewer_uuid"
    ]
    for parameter in listing["parameters"]:
        if parameter.get("name") == "q":
            parameter["x-ra-filter-fields"] = sorted(schema["properties"])
            parameter["example"] = 'status = "missed"'
    send = paths[invites]["post"]
    fields = {key: dict(identifier) for key in ("uuid", "meet_uuid", "invitee_uuid")}
    send["requestBody"] = _request_body(_object_schema(fields, list(fields)))
    send["responses"][201]["headers"] = {"Location": {"schema": {"type": "string"}}}
    send["responses"][409] = _restalchemy_error_response(
        "Duplicate UUID or connected user."
    )
    send["responses"][429] = _restalchemy_error_response("Invitation rate exceeded.")
    for action_name in ("cancel", "decline"):
        operation = paths[invite + f"/actions/{action_name}/invoke"]["post"]
        operation["requestBody"] = _request_body(_object_schema({}, []))
        operation["responses"] = {
            204: {"description": "Ringing stopped."},
            409: _restalchemy_error_response("Invitation is no longer ringing."),
        }
    for operation in (
        send,
        paths[invite]["get"],
        paths[invite + "/actions/cancel/invoke"]["post"],
        paths[invite + "/actions/decline/invoke"]["post"],
    ):
        operation["responses"][400] = _restalchemy_error_response("Invalid input.")
        operation["responses"][404] = _restalchemy_error_response(
            "Unavailable invitation, user or call."
        )
    return specification
