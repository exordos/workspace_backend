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

from restalchemy.api import constants, routes
from restalchemy.common import exceptions as ra_exc

from workspace.messenger_api import sticker_catalog
from workspace.messenger_api.api import (
    controllers,
    permission_guards,
    sticker_controllers,
)


class FolderItemPinAction(routes.Action):
    __controller__ = controllers.FolderItemController


class FolderItemUnpinAction(routes.Action):
    __controller__ = controllers.FolderItemController


class WorkspaceStreamBindingsAction(routes.Action):
    __controller__ = controllers.WorkspaceStreamBindingController


class WorkspaceMessageReadAction(routes.Action):
    __controller__ = controllers.WorkspaceMessageController


class WorkspaceMessageReadUpToAction(routes.Action):
    __controller__ = controllers.WorkspaceMessageController


class WorkspaceMessageStarAction(routes.Action):
    __controller__ = controllers.WorkspaceMessageController


class WorkspaceMessageUnstarAction(routes.Action):
    __controller__ = controllers.WorkspaceMessageController


class WorkspaceAvatarUploadAction(routes.Action):
    def do(
        self,
        resource: typing.Any,
        **kwargs: typing.Any,
    ) -> typing.Any:
        if constants.CONTENT_TYPE_MULTIPART in self._req.content_type:
            controller = self.get_controller(self._req)
            packer = controller.get_packer(self._req.content_type)
            packer._rt = None
            kwargs.update(packer.unpack(value=self._req.body))
        return super().do(resource, **kwargs)


class WorkspaceStreamAvatarUploadAction(WorkspaceAvatarUploadAction):
    __controller__ = controllers.WorkspaceStreamController


class WorkspaceStreamAvatarResetAction(routes.Action):
    __controller__ = controllers.WorkspaceStreamController


class WorkspaceStreamArchiveAction(routes.Action):
    __controller__ = controllers.WorkspaceStreamController


class WorkspaceStreamUnarchiveAction(routes.Action):
    __controller__ = controllers.WorkspaceStreamController


class WorkspaceStreamNotificationsAction(routes.Action):
    __controller__ = controllers.WorkspaceStreamController


class WorkspaceStreamReadAction(routes.Action):
    __controller__ = controllers.WorkspaceStreamController


class WorkspaceFileDownloadAction(routes.Action):
    __controller__ = controllers.WorkspaceFileController


class FolderItemRoute(routes.Route):
    __controller__ = controllers.FolderItemController
    __allow_methods__ = [
        routes.CREATE,
        routes.FILTER,
        routes.GET,
        routes.DELETE,
    ]

    pin = routes.action(FolderItemPinAction, invoke=True)
    unpin = routes.action(FolderItemUnpinAction, invoke=True)


class WorkspaceFileRoute(routes.Route):
    __controller__ = controllers.WorkspaceFileController
    __allow_methods__ = [
        routes.CREATE,
        routes.FILTER,
        routes.GET,
        routes.UPDATE,
        routes.DELETE,
    ]

    download = routes.action(WorkspaceFileDownloadAction)


class PushDeviceRoute(routes.Route):
    __controller__ = controllers.PushDeviceController
    __allow_methods__ = [
        routes.UPDATE,
        routes.DELETE,
    ]


class FolderRoute(routes.Route):
    __controller__ = controllers.FolderController
    __allow_methods__ = [
        routes.CREATE,
        routes.FILTER,
        routes.GET,
        routes.UPDATE,
        routes.DELETE,
    ]


class RequiredJSONAction(routes.Action):
    def do(self, resource: typing.Any, **kwargs: typing.Any) -> typing.Any:
        if self._req.method == "POST":
            if (
                self._req.content_type != constants.DEFAULT_CONTENT_TYPE
                or not self._req.body
            ):
                raise ra_exc.ValidationErrorException()
            # RESTAlchemy selects JSON action arguments by exact media type.
            self._req.headers["Content-Type"] = constants.DEFAULT_CONTENT_TYPE
        return super().do(resource, **kwargs)


class MessageReportAction(RequiredJSONAction):
    __controller__ = controllers.MessageReportController


class StreamReportAction(RequiredJSONAction):
    __controller__ = controllers.StreamReportController


class TopicReportAction(RequiredJSONAction):
    __controller__ = controllers.TopicReportController


class ReportableRoute(routes.Route):
    @classmethod
    def get_actions_by_names(
        cls,
        names: typing.Iterable[str],
    ) -> list[typing.Any]:
        return [
            getattr(cls.get_action(name).get_controller_class(), name) for name in names
        ]


class WorkspaceStreamRoute(ReportableRoute):
    __controller__ = controllers.WorkspaceStreamController
    __allow_methods__ = [
        routes.CREATE,
        routes.FILTER,
        routes.GET,
        routes.UPDATE,
        routes.DELETE,
    ]

    add_users = routes.action(WorkspaceStreamBindingsAction, invoke=True)
    avatar_upload = routes.action(WorkspaceStreamAvatarUploadAction, invoke=True)
    avatar_reset = routes.action(WorkspaceStreamAvatarResetAction, invoke=True)
    archive = routes.action(WorkspaceStreamArchiveAction, invoke=True)
    unarchive = routes.action(WorkspaceStreamUnarchiveAction, invoke=True)
    notifications = routes.action(
        WorkspaceStreamNotificationsAction,
        invoke=True,
    )
    read = routes.action(WorkspaceStreamReadAction, invoke=True)
    report = routes.action(StreamReportAction, invoke=True)


class WorkspaceStreamBindingRoute(routes.Route):
    __controller__ = controllers.WorkspaceStreamBindingController
    __allow_methods__ = [
        routes.FILTER,
        routes.GET,
        routes.UPDATE,
        routes.DELETE,
    ]


class PollVoterRoute(routes.Route):
    __controller__ = controllers.PollVoterController
    __allow_methods__ = [routes.FILTER]


class PollAction(RequiredJSONAction):
    __controller__ = controllers.WorkspaceMessageController


class WorkspaceMessageRoute(ReportableRoute):
    __controller__ = controllers.WorkspaceMessageController
    __allow_methods__ = [
        routes.CREATE,
        routes.FILTER,
        routes.GET,
        routes.UPDATE,
        routes.DELETE,
    ]

    poll_voters = routes.route(PollVoterRoute, resource_route=True)
    vote = routes.action(PollAction, invoke=True)
    close_poll = routes.action(PollAction, invoke=True)
    update_settings = routes.action(PollAction, invoke=True)
    add_poll_option = routes.action(PollAction, invoke=True)
    read = routes.action(WorkspaceMessageReadAction, invoke=True)
    report = routes.action(MessageReportAction, invoke=True)
    read_up_to = routes.action(WorkspaceMessageReadUpToAction, invoke=True)
    star = routes.action(WorkspaceMessageStarAction, invoke=True)
    unstar = routes.action(WorkspaceMessageUnstarAction, invoke=True)


class WorkspaceDraftRoute(routes.Route):
    __controller__ = controllers.WorkspaceDraftController
    __allow_methods__ = [
        routes.CREATE,
        routes.FILTER,
        routes.GET,
        routes.UPDATE,
        routes.DELETE,
    ]


class ExternalAccountRoute(routes.Route):
    __controller__ = controllers.ExternalAccountController
    __allow_methods__ = [
        routes.CREATE,
        routes.FILTER,
        routes.GET,
        routes.UPDATE,
        routes.DELETE,
    ]


class TopicSummaryEndpointRoute(routes.Route):
    __controller__ = controllers.TopicSummaryEndpointController
    __allow_methods__ = [
        routes.CREATE,
        routes.FILTER,
        routes.GET,
        routes.UPDATE,
        routes.DELETE,
    ]


class TopicSummarySettingsRoute(routes.Route):
    __controller__ = controllers.TopicSummarySettingsController
    __allow_methods__ = [routes.GET, routes.UPDATE]


class WorkspaceMessageReactionRoute(routes.Route):
    __controller__ = controllers.WorkspaceMessageReactionController
    __allow_methods__ = [
        routes.CREATE,
        routes.FILTER,
        routes.GET,
        routes.DELETE,
    ]


class WorkspaceEventRoute(routes.Route):
    __controller__ = controllers.WorkspaceEventController
    __allow_methods__ = [
        routes.FILTER,
    ]


class WorkspaceEpochRoute(routes.Route):
    __controller__ = controllers.WorkspaceEpochController
    __allow_methods__ = [
        routes.FILTER,
    ]


class WorkspaceStreamTopicToggleDoneAction(routes.Action):
    __controller__ = controllers.WorkspaceStreamTopicController


class WorkspaceStreamTopicNotificationsAction(routes.Action):
    __controller__ = controllers.WorkspaceStreamTopicController


class WorkspaceStreamTopicSetDefaultAction(routes.Action):
    __controller__ = controllers.WorkspaceStreamTopicController


class WorkspaceStreamTopicSetSummaryPromptAction(routes.Action):
    __controller__ = controllers.WorkspaceStreamTopicController


class WorkspaceStreamTopicReadAction(routes.Action):
    __controller__ = controllers.WorkspaceStreamTopicController


class WorkspaceUserPresenceAction(routes.Action):
    __controller__ = controllers.WorkspaceUserController


class WorkspaceUserAvatarUploadAction(WorkspaceAvatarUploadAction):
    __controller__ = controllers.WorkspaceUserController


class WorkspaceUserAvatarResetAction(routes.Action):
    __controller__ = controllers.WorkspaceUserController


class WorkspaceStreamTopicRoute(ReportableRoute):
    __controller__ = controllers.WorkspaceStreamTopicController
    __allow_methods__ = [
        routes.CREATE,
        routes.FILTER,
        routes.GET,
        routes.UPDATE,
        routes.DELETE,
    ]

    toggle_done = routes.action(
        WorkspaceStreamTopicToggleDoneAction,
        invoke=True,
    )
    notifications = routes.action(
        WorkspaceStreamTopicNotificationsAction,
        invoke=True,
    )
    set_default = routes.action(
        WorkspaceStreamTopicSetDefaultAction,
        invoke=True,
    )
    set_summary_prompt = routes.action(
        WorkspaceStreamTopicSetSummaryPromptAction,
        invoke=True,
    )
    read = routes.action(WorkspaceStreamTopicReadAction, invoke=True)
    report = routes.action(TopicReportAction, invoke=True)


class WorkspaceUserRoute(routes.Route):
    __controller__ = controllers.WorkspaceUserController
    __allow_methods__ = [
        routes.FILTER,
        routes.GET,
    ]

    presence = routes.action(WorkspaceUserPresenceAction, invoke=True)
    avatar_upload = routes.action(
        WorkspaceUserAvatarUploadAction,
        invoke=True,
    )
    avatar_reset = routes.action(
        WorkspaceUserAvatarResetAction,
        invoke=True,
    )


class MeRoute(routes.Route):
    """Handler for the current IAM user endpoint."""

    __controller__ = controllers.MeController
    __allow_methods__ = [routes.FILTER]


class WorkspaceMutationStatusRoute(routes.Route):
    __controller__ = controllers.WorkspaceMutationStatusController
    __allow_methods__ = [routes.GET]


class StickerDownloadAction(routes.Action):
    __controller__ = sticker_controllers.StickerController


class StickerStarAction(routes.Action):
    __controller__ = sticker_controllers.StickerController


class StickerUnstarAction(routes.Action):
    __controller__ = sticker_controllers.StickerController


class StickerImportArchiveAction(routes.Action):
    __controller__ = sticker_controllers.StickerController


StickerImportArchiveActionRoute = routes.action(
    StickerImportArchiveAction,
    invoke=True,
)


class StickerRoute(routes.Route):
    """Sticker resource plus the one explicit collection command."""

    __controller__ = sticker_controllers.StickerController
    __allow_methods__ = [routes.FILTER, routes.GET, routes.UPDATE, routes.DELETE]

    download = routes.action(StickerDownloadAction)
    star = routes.action(StickerStarAction, invoke=True)
    unstar = routes.action(StickerUnstarAction, invoke=True)

    def do(
        self,
        parent_resource: typing.Any = None,
        **kwargs: typing.Any,
    ) -> typing.Any:
        if self._req.path_info_peek() != "actions":
            return super().do(parent_resource=parent_resource, **kwargs)

        self._req.path_info_pop()
        action_name = self._req.path_info_peek()
        request_parts = self._req.path_info.strip("/").split("/")
        if self._req.method != routes.POST:
            raise ra_exc.UnsupportedHttpMethod(method=self._req.method)
        if (
            action_name != "import_archive"
            or len(request_parts) != 2
            or request_parts[1] != "invoke"
        ):
            raise ra_exc.UnsupportedMethod(
                method=request_parts[-1] if request_parts else None,
                object_name=action_name,
            )
        permission_guards.require_iam_permission(
            self._req.context,
            sticker_catalog.STICKER_CATALOG_MANAGE_PERMISSION,
        )
        return StickerImportArchiveActionRoute(self._req).do(
            resource=None,
            **kwargs,
        )
