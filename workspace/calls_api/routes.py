# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import restalchemy.api.routes as routes

import workspace.calls_api.controllers as controllers


class MeetAction(routes.Action):
    __controller__ = controllers.MeetController


class MeetRoute(routes.Route):
    __controller__ = controllers.MeetController
    __allow_methods__ = [routes.CREATE, routes.FILTER, routes.GET]

    join = routes.action(MeetAction, invoke=True)
    leave = routes.action(MeetAction, invoke=True)


class InviteAction(routes.Action):
    __controller__ = controllers.InviteController


class InviteRoute(routes.Route):
    __controller__ = controllers.InviteController
    __allow_methods__ = [routes.CREATE, routes.FILTER, routes.GET]

    decline = routes.action(InviteAction, invoke=True)
    cancel = routes.action(InviteAction, invoke=True)


class CallsRoute(routes.Route):
    __controller__ = controllers.CallsController
    __allow_methods__ = [routes.FILTER]

    meets = routes.route(MeetRoute)
    invites = routes.route(InviteRoute)
