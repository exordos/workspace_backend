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

    topic_uuid = properties.property(types.UUID(), required=True)
    user_uuid = properties.property(types.UUID(), required=True)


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
