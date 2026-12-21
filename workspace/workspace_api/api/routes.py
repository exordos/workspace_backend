# Copyright 2026 Genesis Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

from restalchemy.api import routes

from workspace.calendar_api import routes as calendar_routes
from workspace.calls_api import routes as calls_routes
from workspace.mail_api.api import routes as mail_routes
from workspace.messenger_api.api import routes as messenger_routes
from workspace.user_api.api import routes as user_routes
from workspace.workspace_api.api import controllers


class MessengerRoute(routes.Route):
    __controller__ = controllers.MessengerApiEndpointController
    __allow_methods__ = [routes.FILTER]

    # Deprecated: remove these aliases once clients use the shared Workspace routes.
    users = routes.route(messenger_routes.WorkspaceUserRoute)
    me = routes.route(messenger_routes.MeRoute)
    folders = routes.route(messenger_routes.FolderRoute)
    folder_items = routes.route(messenger_routes.FolderItemRoute)
    streams = routes.route(messenger_routes.WorkspaceStreamRoute)
    stream_bindings = routes.route(messenger_routes.WorkspaceStreamBindingRoute)
    stream_topics = routes.route(messenger_routes.WorkspaceStreamTopicRoute)
    messages = routes.route(messenger_routes.WorkspaceMessageRoute)
    message_mutations = routes.route(messenger_routes.WorkspaceMutationStatusRoute)
    drafts = routes.route(messenger_routes.WorkspaceDraftRoute)
    external_accounts = routes.route(messenger_routes.ExternalAccountRoute)
    topic_summary_endpoints = routes.route(
        messenger_routes.TopicSummaryEndpointRoute,
    )
    topic_summary_settings = routes.route(
        messenger_routes.TopicSummarySettingsRoute,
    )
    message_reactions = routes.route(
        messenger_routes.WorkspaceMessageReactionRoute,
    )
    files = routes.route(messenger_routes.WorkspaceFileRoute)
    stickers = routes.route(messenger_routes.StickerRoute)


class ServiceRoute(user_routes.ServiceRoute):
    __allow_methods__ = [routes.FILTER, routes.GET]


class MailRoute(routes.Route):
    __controller__ = controllers.MailApiEndpointController
    __allow_methods__ = [routes.FILTER]

    folders = routes.route(mail_routes.MailFolderRoute)
    messages = routes.route(mail_routes.MailMessageRoute)
    drafts = routes.route(mail_routes.MailDraftRoute)


class CalendarRoute(routes.Route):
    __controller__ = controllers.CalendarApiEndpointController
    __allow_methods__ = [routes.FILTER]

    calendars = routes.route(calendar_routes.CalendarRoute)
    events = routes.route(calendar_routes.CalendarEventRoute)
    participants = routes.route(calendar_routes.CalendarParticipantRoute)


class PublicRoute(routes.Route):
    __controller__ = controllers.PublicApiEndpointController
    __allow_methods__ = [routes.FILTER]

    calls = routes.route(calls_routes.PublicCallsRoute)


class WorkspaceApiEndpointRoute(routes.Route):
    __controller__ = controllers.WorkspaceApiEndpointController
    __allow_methods__ = [routes.FILTER]

    users = routes.route(messenger_routes.WorkspaceUserRoute)
    services = routes.route(ServiceRoute)
    me = routes.route(messenger_routes.MeRoute)
    events = routes.route(messenger_routes.WorkspaceEventRoute)
    epoch = routes.route(messenger_routes.WorkspaceEpochRoute)
    push_devices = routes.route(messenger_routes.PushDeviceRoute)
    external_accounts = routes.route(messenger_routes.ExternalAccountRoute)
    messenger = routes.route(MessengerRoute)
    mail = routes.route(MailRoute)
    calendar = routes.route(CalendarRoute)
    calls = routes.route(calls_routes.CallsRoute)
    public = routes.route(PublicRoute)
