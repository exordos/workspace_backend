# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0.

import uuid

import pytest
import webob
from restalchemy.common import exceptions as ra_exc

from workspace.messenger_api.api import routes
from workspace.messenger_api.dm import reports


@pytest.mark.parametrize(
    "route",
    [
        routes.WorkspaceMessageRoute,
        routes.WorkspaceStreamRoute,
        routes.WorkspaceStreamTopicRoute,
    ],
)
def test_report_is_discoverable_on_parent_route(route):
    assert route.get_actions_by_names(["report"]) == [
        route.get_action("report").get_controller_class().report
    ]


@pytest.mark.parametrize(
    "reason", ["spam", "fraud", "harassment", "inappropriate_content", "other"]
)
def test_accepts_all_report_reasons_without_comment(reason):
    report_uuid = uuid.uuid4()
    body = reports.parse_body({"report_uuid": str(report_uuid), "reason": reason})
    assert body == {"report_uuid": report_uuid, "reason": reason}


@pytest.mark.parametrize("value", [None, 42, False, {}, [], "invalid"])
def test_invalid_report_uuid_is_a_client_error(value):
    with pytest.raises(ra_exc.ValidationErrorException):
        reports.parse_body({"report_uuid": value, "reason": "other"})


@pytest.mark.parametrize("name", ["fn", "self", "resource", "controller"])
def test_report_rejects_reserved_fields_before_action_dispatch(name):
    request = webob.Request.blank(
        "/report/invoke",
        method="POST",
        content_type="application/json",
        json_body={"report_uuid": str(uuid.uuid4()), "reason": "other", name: "extra"},
    )
    with pytest.raises(ra_exc.ValidationErrorException):
        routes.MessageReportAction(request).do(resource={"uuid": uuid.uuid4()})
