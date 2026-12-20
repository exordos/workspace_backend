# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import restalchemy.common.exceptions as exceptions
import restalchemy.dm.models as models
import restalchemy.dm.properties as properties
import restalchemy.dm.types as types
from restalchemy.storage.sql import orm


class Meet(
    models.ModelWithRequiredUUID,
    models.ModelWithProject,
    models.ModelWithTimestamp,
    orm.SQLStorableMixin,
):
    __tablename__ = "calls_visible_meets"

    topic_uuid = properties.property(types.AllowNone(types.UUID()), default=None)
    user_uuid = properties.property(types.UUID(), required=True)


class Link(
    models.ModelWithRequiredUUID,
    models.ModelWithProject,
    models.ModelWithTimestamp,
    orm.SQLStorableMixin,
):
    __tablename__ = "calls_visible_links"

    owner_user_uuid = properties.property(types.UUID(), required=True)
    allow_guests = properties.property(types.Boolean(), default=False)


class UUIDConflict(exceptions.RestAlchemyException):
    code = 409
    message = "The call UUID is already in use."


class GrantLimitReached(exceptions.RestAlchemyException):
    code = 429
    message = "No more call connections are available for this user or project."


class MissingGrant(exceptions.RestAlchemyException):
    code = 428
    message = "Leaving a call requires If-Match."


class ReplacedGrant(exceptions.RestAlchemyException):
    code = 412
    message = "The device has rejoined the call."


class MediaUnavailable(exceptions.RestAlchemyException):
    code = 503
    message = "The media server is unavailable."


class InviteData(
    models.ModelWithRequiredUUID,
    models.ModelWithProject,
    models.ModelWithTimestamp,
):
    meet_uuid = properties.property(types.UUID(), required=True)
    inviter_uuid = properties.property(types.UUID(), required=True)
    invitee_uuid = properties.property(types.UUID(), required=True)
    status = properties.property(
        types.Enum(("ringing", "accepted", "missed", "declined", "cancelled")),
        required=True,
    )
    ring_until = properties.property(types.UTCDateTimeZ(), required=True)
    can_join = properties.property(types.Boolean(), required=True)


class Invite(InviteData, orm.SQLStorableMixin):
    __tablename__ = "calls_visible_invites"

    viewer_uuid = properties.property(types.UUID(), required=True)


class InviteConflict(exceptions.RestAlchemyException):
    code = 409
    message = "The invitation conflicts with an existing invitation or connection."


class InviteLimitReached(exceptions.RestAlchemyException):
    code = 429
    message = "Too many calls to this user. Try again later."
