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

import typing

from restalchemy.common import exceptions as ra_exc


class MutationQueueFullError(ra_exc.RestAlchemyException):
    message = "Too many pending message mutations. Retry after processing completes."
    code = 429


class OnlyOneAllFolderPerUserError(ra_exc.ValidationErrorException):
    message = "Only one 'all' folder is allowed per user"
    code = 400001001


class PrivateIndexIsTechnicalFieldError(ra_exc.ValidationErrorException):
    message = "'private_index' is a technical field and cannot be provided"
    code = 400001002


class InvalidStreamBindingRoleError(ra_exc.ValidationErrorException):
    message = "Invalid stream binding role '%(role)s'"
    code = 400001004


class StreamKeySharingUpdateForbiddenError(ra_exc.RestAlchemyException):
    message = "Only the stream owner can change its key sharing setting"
    code = 403


class StreamAvatarForbiddenError(ra_exc.RestAlchemyException):
    message = "Channel avatars require an active channel owner or administrator"
    code = 403


class StreamAvatarFileMutationForbiddenError(ra_exc.RestAlchemyException):
    message = "Channel avatar files must be changed through the stream avatar actions"
    code = 403


class StreamBindingUsersPayloadError(ra_exc.ValidationErrorException):
    message = "Stream binding action expects role values to be user UUID lists"
    code = 400001005


class InvalidTopicNotificationModeError(ra_exc.ValidationErrorException):
    message = (
        "Topic notification mode '%(mode)s' is not allowed for current stream "
        "notification mode"
    )
    code = 400001006


class StreamDefaultTopicNotConfiguredError(ra_exc.ValidationErrorException):
    message = "Stream default topic is not configured"
    code = 400001007


class SelfChatDeleteNotAllowedError(ra_exc.ValidationErrorException):
    message = "Self chat cannot be deleted"
    code = 400001009


class StreamIdentityImmutableError(ra_exc.ValidationErrorException):
    message = "Stream identity fields cannot be updated: %(fields)s"
    code = 400001011


class InvalidTopicSummaryBoundaryError(ra_exc.ValidationErrorException):
    message = "Summary boundary must identify a message in this topic"
    code = 400001012


class InvalidTopicSummaryStateError(ra_exc.ValidationErrorException):
    message = "A summary boundary cannot be stored without a summary"
    code = 400001013


class TopicSummaryConflictError(ra_exc.RestAlchemyException):
    message = "A newer topic summary has already been stored"
    code = 409


class TopicSummaryPromptForbiddenError(ra_exc.RestAlchemyException):
    message = "Topic summary prompt updates require an owner or administrator role"
    code = 403


class EventsCursorExpiredError(ra_exc.RestAlchemyException):
    """The saved events cursor can no longer produce a complete delta."""

    message = "The saved events cursor is outside the retained event journal"
    code = 410

    def __init__(
        self,
        *,
        reason: str,
        epoch_generation: str,
        current_epoch_version: int,
        minimum_epoch_version: int,
    ) -> None:
        super().__init__()
        self.reason = reason
        self.epoch_generation = epoch_generation
        self.current_epoch_version = current_epoch_version
        self.minimum_epoch_version = minimum_epoch_version

    def as_dict(self) -> dict[str, typing.Any]:
        return {
            "type": self.__class__.__name__,
            "code": self.code,
            "error": "epoch_pruned",
            "message": self.msg,
            "reason": self.reason,
            "epoch_generation": self.epoch_generation,
            "current_epoch_version": self.current_epoch_version,
            "minimum_epoch_version": self.minimum_epoch_version,
        }


class DatabaseDeadlockRetryExhaustedError(ra_exc.RestAlchemyException):
    """A retryable read-state transaction could not acquire a safe lock order."""

    message = "The read-state update could not be completed due to concurrent activity"
    code = 503

    def as_dict(self) -> dict[str, typing.Any]:
        return {
            "type": self.__class__.__name__,
            "code": self.code,
            "error": "concurrent_update_retry_exhausted",
            "message": self.msg,
            "retryable": True,
        }


class DraftConflictError(ra_exc.RestAlchemyException):
    message = "Draft UUID already exists with different canonical fields"
    code = 409


class DraftPreconditionRequiredError(ra_exc.RestAlchemyException):
    message = "Draft mutation requires If-Match"
    code = 428


class DraftPreconditionFailedError(ra_exc.RestAlchemyException):
    message = "Draft revision does not match If-Match"
    code = 412

    def __init__(self, current: dict[str, typing.Any]) -> None:
        super().__init__()
        self.current = current


class ExternalResourceForbiddenError(ra_exc.RestAlchemyException):
    message = "External resource access is forbidden"
    code = 403


class PollForbiddenError(ra_exc.RestAlchemyException):
    message = "This poll operation is forbidden"
    code = 403


class PollConflictError(ra_exc.RestAlchemyException):
    message = "The operation conflicts with the current poll configuration"
    code = 409


class PollClosedError(PollConflictError):
    message = "The poll is closed"


class PollRevoteForbiddenError(PollConflictError):
    message = "The poll does not allow changing this vote"


class ReportConflictError(ra_exc.RestAlchemyException):
    message = "Report UUID already used for a different target or report body"
    code = 409
