# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0.

"""Private reports on visible Messenger resources."""

import typing
import uuid

from restalchemy.common import exceptions as ra_exc
from restalchemy.dm import types

from workspace.messenger_api import exceptions


class ReportComment(types.String):
    def validate(self, value: typing.Any) -> bool:
        return super().validate(value) and "\x00" not in value


BODY = types.SoftSchemeDict(
    {
        "report_uuid": types.UUID(),
        "reason": types.Enum(
            ["spam", "fraud", "harassment", "inappropriate_content", "other"]
        ),
        "comment": ReportComment(max_length=2000),
    }
)
REQUIRED = ["report_uuid", "reason"]


def parse_body(values: typing.Any) -> dict:
    if (
        not isinstance(values, dict)
        or not set(REQUIRED).issubset(values)
        or not isinstance(values["report_uuid"], str)
    ):
        raise ra_exc.ValidationErrorException()
    try:
        body = BODY.from_simple_type(values)
    except (KeyError, ValueError) as error:
        raise ra_exc.ValidationErrorException() from error
    if not BODY.validate(body):
        raise ra_exc.ValidationErrorException()
    return body


def record(
    session: typing.Any,
    project_id: uuid.UUID,
    user_uuid: uuid.UUID,
    target_type: str,
    target: dict,
    body: dict,
) -> dict:
    """Store the resolved target only. Never copy or publish its content."""
    key = (project_id, user_uuid, body["report_uuid"])
    # Clients can recreate a deleted stream or topic with its original UUID.
    details = (
        target_type,
        target["uuid"],
        target["created_at"],
        body["reason"],
        body.get("comment"),
    )
    receipt = session.execute(
        """
        INSERT INTO messenger_reports
            (project_id, user_uuid, report_uuid, target_type, target_uuid,
             target_created_at, reason, comment)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (project_id, user_uuid, report_uuid) DO NOTHING
        RETURNING report_uuid, created_at
        """,
        key + details,
    ).fetchone()
    if receipt is None:
        # A separate statement sees a concurrent submission after it commits.
        receipt = session.execute(
            """
            SELECT report_uuid, created_at FROM messenger_reports
            WHERE project_id=%s AND user_uuid=%s AND report_uuid=%s
              AND target_type=%s AND target_uuid=%s AND target_created_at=%s
              AND reason=%s AND comment IS NOT DISTINCT FROM %s
            """,
            key + details,
        ).fetchone()
        if receipt is None:
            raise exceptions.ReportConflictError()
    return dict(receipt)
