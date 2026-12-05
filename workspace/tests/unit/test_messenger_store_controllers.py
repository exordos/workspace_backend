# Copyright 2026 Genesis Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

import contextlib
import inspect
import json
import types
import uuid as sys_uuid

import pytest
from restalchemy.common import exceptions as ra_exc

from workspace.messenger_api import project_directory
from workspace.messenger_api.api import controllers, routes
from workspace.messenger_api.api import store as api_store
from workspace.messenger_api.dm import helpers
from workspace.workspace_api.api import routes as workspace_routes

PROJECT_UUID = sys_uuid.UUID("10000000-0000-0000-0000-000000000001")
USER_UUID = sys_uuid.UUID("20000000-0000-0000-0000-000000000002")
PEER_UUID = sys_uuid.UUID("30000000-0000-0000-0000-000000000003")
MESSAGE_UUID = sys_uuid.UUID("40000000-0000-0000-0000-000000000004")


class FakeStore:
    def __init__(self):
        self.calls = []

    def filter_resources(self, resource, filters, order_by=None, limit=None):
        self.calls.append(("filter", resource, filters, order_by, limit))
        return []

    def sync_iam_identity(self, values):
        self.calls.append(("sync_iam_identity", values))
        return values.copy()

    def get_resource(self, resource, resource_uuid):
        self.calls.append(("get", resource, resource_uuid))
        return {"uuid": resource_uuid}

    def create_resource(self, resource, values):
        self.calls.append(("create", resource, values))
        return values.copy()

    def update_resource(self, resource, resource_uuid, values):
        self.calls.append(("update", resource, resource_uuid, values))
        return {"uuid": resource_uuid, **values}

    def delete_resource(self, resource, resource_uuid):
        self.calls.append(("delete", resource, resource_uuid))
        return {"uuid": resource_uuid}

    def perform_action(self, resource, resource_uuid, action, values):
        self.calls.append(("action", resource, resource_uuid, action, values))
        return {"uuid": resource_uuid, **values}

    def create_message(self, values):
        self.calls.append(("create_message", values))
        return values.copy()

    def update_message(self, message_uuid, values):
        self.calls.append(("update_message", message_uuid, values))
        return {"uuid": message_uuid, **values}

    def delete_message(self, message_uuid):
        self.calls.append(("delete_message", message_uuid))
        return {"uuid": message_uuid}

    def filter_draft_page(
        self,
        filters,
        marker_uuid,
        sort_direction,
        limit,
    ):
        self.calls.append(
            (
                "filter_draft_page",
                filters,
                marker_uuid,
                sort_direction,
                limit,
            )
        )
        return []

    def create_draft(self, values):
        self.calls.append(("create_draft", values))
        return {**values, "revision": 1}, True

    def get_draft(self, draft_uuid):
        self.calls.append(("get_draft", draft_uuid))
        return {"uuid": draft_uuid, "revision": 1}

    def update_draft(self, draft_uuid, payload, expected_revision):
        self.calls.append(("update_draft", draft_uuid, payload, expected_revision))
        return {
            "uuid": draft_uuid,
            "payload": payload,
            "revision": expected_revision + 1,
        }

    def delete_draft(self, draft_uuid, expected_revision):
        self.calls.append(("delete_draft", draft_uuid, expected_revision))
        return None

    def events_after(self, filters, order_by=None, **kwargs):
        self.calls.append(("events_after", filters, order_by, kwargs))
        return [{"epoch_version": 2}]

    def current_epoch(self):
        self.calls.append(("current_epoch",))
        return 7

    def event_cursor(self):
        self.calls.append(("event_cursor",))
        return {
            "epoch_generation": "91",
            "current_epoch_version": 7,
            "minimum_epoch_version": 2,
        }


@pytest.fixture
def fake_store(monkeypatch):
    value = FakeStore()
    monkeypatch.setattr(
        project_directory, "event_members", lambda *_: frozenset({USER_UUID})
    )
    api_store.configure_store_factory(
        lambda project_uuid, user_uuid: contextlib.nullcontext(value)
    )
    try:
        yield value
    finally:
        api_store.reset_store_factory()


def _controller(controller_class):
    request = types.SimpleNamespace(
        context=types.SimpleNamespace(
            project_id=PROJECT_UUID,
            user_uuid=USER_UUID,
            iam_context=types.SimpleNamespace(
                token_info=types.SimpleNamespace(token="test-token")
            ),
        ),
        headers={},
    )
    return controller_class(request)


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        "text",
        1,
        True,
        {"resource": None},
        {"self": None},
        {"controller": None},
    ],
)
def test_message_json_rejects_non_objects_and_reserved_arguments(body):
    with pytest.raises(ra_exc.ValidationErrorException):
        controllers.ObjectJSONPacker(None, None).unpack(json.dumps(body))


def test_message_mutations_use_dedicated_canonical_store_operations(fake_store):
    controller = _controller(controllers.WorkspaceMessageController)

    created = controller.create(
        uuid=MESSAGE_UUID,
        stream_uuid=sys_uuid.uuid4(),
        topic_uuid=sys_uuid.uuid4(),
        payload={"kind": "markdown", "content": "hello"},
    )
    updated = controller.update(
        MESSAGE_UUID,
        payload={"kind": "markdown", "content": "edited"},
    )
    deleted = controller.delete(MESSAGE_UUID)

    assert created["source_name"] == "native"
    assert created.get("provider_uuid") is None
    assert "provider" not in created
    assert "delivery" not in created
    assert updated["uuid"] == MESSAGE_UUID
    assert deleted == {"uuid": MESSAGE_UUID}
    assert [call[0] for call in fake_store.calls] == [
        "create_message",
        "update_message",
        "delete_message",
    ]


def test_message_star_actions_use_store_boundary(fake_store):
    controller = _controller(controllers.WorkspaceMessageController)
    resource = {"uuid": MESSAGE_UUID}

    assert controllers.WorkspaceMessageController.star._post(controller, resource) == {
        "uuid": MESSAGE_UUID
    }
    assert controllers.WorkspaceMessageController.unstar._post(
        controller,
        resource,
    ) == {"uuid": MESSAGE_UUID}
    assert fake_store.calls == [
        ("action", "messages", MESSAGE_UUID, "star", {}),
        ("action", "messages", MESSAGE_UUID, "unstar", {}),
    ]
    assert routes.WorkspaceMessageRoute.star.get_controller_class() is (
        controllers.WorkspaceMessageController
    )
    assert routes.WorkspaceMessageRoute.unstar.get_controller_class() is (
        controllers.WorkspaceMessageController
    )


def test_direct_chat_is_an_ordinary_stream_with_deterministic_pair_uuid(fake_store):
    controller = _controller(controllers.WorkspaceStreamController)

    result = controller.create(
        name="Direct chat",
        direct_user_uuid=PEER_UUID,
        invite_only=False,
    )

    expected_uuid = helpers.deterministic_direct_stream_uuid(
        PROJECT_UUID,
        USER_UUID,
        PEER_UUID,
    )
    assert result["uuid"] == expected_uuid
    assert result["private"] is True
    assert result["direct_user_uuid"] == PEER_UUID
    assert fake_store.calls[0][0:2] == ("create", "streams")

    self_result = controller.create(name="Self", direct_user_uuid=USER_UUID)
    assert self_result["uuid"] == helpers.deterministic_direct_stream_uuid(
        PROJECT_UUID,
        USER_UUID,
        USER_UUID,
    )
    assert self_result["private"] is True
    assert self_result["direct_user_uuid"] == USER_UUID


def test_events_and_epoch_are_read_through_store_boundary(fake_store):
    events = _controller(controllers.WorkspaceEventController).filter(
        {"epoch_version": 1},
        {"epoch_version": "asc"},
    )
    epoch = _controller(controllers.WorkspaceEpochController).filter({})

    assert events == [{"epoch_version": 2}]
    assert epoch == {
        "epoch_version": 7,
        "epoch_generation": "91",
        "current_epoch_version": 7,
        "minimum_epoch_version": 2,
    }
    assert fake_store.calls == [
        (
            "events_after",
            {"epoch_version": 1},
            {"epoch_version": "asc"},
            {
                "limit": None,
                "epoch_generation": None,
                "directory_member_uuids": {USER_UUID},
            },
        ),
        ("event_cursor",),
    ]


def test_generic_pagination_only_marks_a_proven_next_page():
    controller = _controller(controllers.FolderController)
    controller._pagination_limit = 2
    first = {"uuid": sys_uuid.uuid4()}
    second = {"uuid": sys_uuid.uuid4()}
    third = {"uuid": sys_uuid.uuid4()}

    assert controller._paginate_result([first, second]) == [first, second]
    assert controller._pagination_has_more is False
    assert controller._paginate_result([first, second, third]) == [first, second]
    assert controller._pagination_has_more is True


def test_generic_pagination_pushes_limit_plus_one_into_store(fake_store):
    controller = _controller(controllers.FolderController)
    controller._pagination_limit = 2

    assert controller.filter({}) == []
    assert controller.filter({}, {}) == []
    assert fake_store.calls == [
        ("filter", "folders", {}, {"uuid": "asc"}, 3),
        ("filter", "folders", {}, {"uuid": "asc"}, 3),
    ]


def test_event_pagination_pushes_limit_plus_one_into_visible_event_query(fake_store):
    controller = _controller(controllers.WorkspaceEventController)
    controller._pagination_limit = 2

    assert controller.filter({"epoch_version": 1}) == [{"epoch_version": 2}]
    assert fake_store.calls == [
        (
            "events_after",
            {"epoch_version": 1},
            {"epoch_version": "asc"},
            {
                "limit": 3,
                "epoch_generation": None,
                "directory_member_uuids": {USER_UUID},
            },
        ),
    ]


def test_draft_mutations_use_postgres_only_store_operations_and_if_match(fake_store):
    draft_uuid = sys_uuid.uuid4()
    stream_uuid = sys_uuid.uuid4()
    topic_uuid = sys_uuid.uuid4()
    controller = _controller(controllers.WorkspaceDraftController)

    created = controller.create(
        uuid=draft_uuid,
        stream_uuid=stream_uuid,
        topic_uuid=topic_uuid,
        payload={"kind": "markdown", "content": "draft"},
    )
    controller.request.headers["If-Match"] = '"1"'
    updated = controller.update(
        draft_uuid,
        payload={"kind": "markdown", "content": "updated"},
    )
    controller.request.headers["If-Match"] = '"2"'
    deleted = controller.delete(draft_uuid)

    assert created["revision"] == 1
    assert updated["revision"] == 2
    assert deleted is None
    assert [call[0] for call in fake_store.calls] == [
        "create_draft",
        "update_draft",
        "delete_draft",
    ]
    assert fake_store.calls[0][1]["project_id"] == PROJECT_UUID
    assert fake_store.calls[0][1]["user_uuid"] == USER_UUID
    assert fake_store.calls[1][-1] == 1
    assert fake_store.calls[2][-1] == 2


def test_draft_mutations_require_if_match(fake_store):
    controller = _controller(controllers.WorkspaceDraftController)

    with pytest.raises(Exception):
        controller.update(
            sys_uuid.uuid4(),
            payload={"kind": "markdown", "content": "updated"},
        )
    with pytest.raises(Exception):
        controller.delete(sys_uuid.uuid4())

    assert fake_store.calls == []


def test_external_accounts_are_part_of_messenger_routes():
    assert (
        workspace_routes.MessengerRoute.external_accounts is routes.ExternalAccountRoute
    )


def test_controllers_do_not_access_sql_objects_or_deleted_provider_api():
    source = inspect.getsource(controllers)

    assert "provider_api" not in source
    assert "messenger_dm_helpers" not in source
