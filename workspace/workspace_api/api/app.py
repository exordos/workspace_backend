# Copyright 2026 Genesis Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

import typing
import urllib.parse

from gcl_iam import middlewares as iam_mw
from restalchemy.api import applications, middlewares, routes
from restalchemy.api.middlewares import logging as logging_mw
from restalchemy.openapi import constants as openapi_constants
from restalchemy.openapi import engines as openapi_engines
from restalchemy.openapi import structures as openapi_structures

from workspace import version as app_version
from workspace.calls_api import gateway
from workspace.messenger_api.api import context as auth_context
from workspace.messenger_api.api import middlewares as app_middlewares
from workspace.messenger_api.api import openapi_contract
from workspace.workspace_api.api import routes as app_routes


class WorkspaceApiApp(routes.RootRoute):
    pass


WorkspaceApiApp.v1 = routes.route(app_routes.WorkspaceApiEndpointRoute)


class WorkspaceOpenApiComponents(openapi_structures.OpenApiComponents):
    def build(self, request: typing.Any) -> dict[str, typing.Any]:
        specification = super().build(request)
        specification["components"]["securitySchemes"] = {
            "bearerAuth": {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "JWT",
            },
        }
        specification = openapi_contract.add_public_projection_contract(specification)
        return openapi_contract.add_avatar_upload_schema(specification)


class WorkspaceOpenApiPaths(openapi_structures.OpenApiPaths):
    def build(
        self, request: typing.Any, components: typing.Any
    ) -> dict[str, typing.Any]:
        specification = super().build(request, components)
        for path, operations in specification["paths"].items():
            for operation in operations.values():
                if isinstance(operation, dict) and "responses" in operation:
                    operation["security"] = [{"bearerAuth": []}]
                    if (
                        path == "/v1/messenger/me/"
                        or path.startswith("/v1/messenger/users/")
                        or path.startswith("/v1/messenger/external_accounts/")
                    ):
                        operation["deprecated"] = True
        specification = openapi_contract.add_collection_pagination_contract(
            specification,
            components,
        )
        specification = openapi_contract.add_message_pagination_contract(
            specification,
            "/v1/messenger/messages/",
            components,
        )
        specification = openapi_contract.add_message_encryption_contract(
            specification,
            "/v1/messenger/",
            components,
        )
        specification = openapi_contract.add_draft_contract(
            specification,
            "/v1/messenger/drafts/",
            components,
        )
        specification = openapi_contract.add_mail_contract(
            specification,
            components,
        )
        specification = openapi_contract.add_calls_contract(specification, components)
        specification = openapi_contract.add_calendar_contract(
            specification,
            components,
        )
        specification = openapi_contract.add_external_account_contract(
            specification, components
        )
        specification = openapi_contract.add_topic_summary_contract(
            specification,
            "/v1/messenger/",
            components,
        )
        specification = openapi_contract.add_topic_summary_management_contract(
            specification,
            "/v1/messenger/",
            components,
        )
        specification = openapi_contract.add_sticker_catalog_contract(
            specification,
            "/v1/messenger/",
            components,
        )
        specification = openapi_contract.add_events_cursor_contract(
            specification,
            "/v1/events/",
            "/v1/epoch/",
            components,
        )
        specification = openapi_contract.add_current_user_contract(
            specification,
            "/v1/me/",
        )
        specification = openapi_contract.add_poll_contract(
            specification, "/v1/messenger/"
        )
        return openapi_contract.add_current_user_contract(
            specification,
            "/v1/messenger/me/",
        )


def get_api_application() -> type[WorkspaceApiApp]:
    return WorkspaceApiApp


def get_openapi_engine() -> openapi_engines.OpenApiEngine:
    return openapi_engines.OpenApiEngine(
        info=openapi_structures.OpenApiInfo(
            title="Workspace v1 API",
            version=app_version.version_info,
            description="IAM-authenticated Workspace API",
        ),
        paths=WorkspaceOpenApiPaths(),
        components=WorkspaceOpenApiComponents(
            openapi_constants.OPENAPI_SPECIFICATION_3_0_3,
        ),
    )


class MetadataOnlyLoggingMiddleware(logging_mw.LoggingMiddleware):
    SENSITIVE_HEADERS = logging_mw.LoggingMiddleware.SENSITIVE_HEADERS | {
        "COOKIE",
        "SET-COOKIE",
    }

    def process_request(self, req: typing.Any) -> typing.Any:
        # A reusable guest link also grants admission. Never log its path or Location.
        if (
            "/calls/links/" in urllib.parse.unquote(req.url).lower()
            or "/calls/links/" in (req.referer or "").lower()
            or "%" in (req.referer or "")
        ):
            return req.get_response(self.application)
        return super().process_request(req)

    def _truncate_body(
        self, body: typing.Any, max_size: int | None = None
    ) -> str | None:
        # API payloads can contain registration tokens and private messages.
        return "[REDACTED]" if body is not None else None


def build_wsgi_application(iam_engine_driver: typing.Any) -> typing.Any:
    return middlewares.attach_middlewares(
        applications.OpenApiApplication(
            route_class=get_api_application(),
            openapi_engine=get_openapi_engine(),
        ),
        [
            middlewares.configure_middleware(
                iam_mw.GenesisCoreAuthMiddleware,
                iam_engine_driver=iam_engine_driver,
                context_class=auth_context.WorkspaceMessengerAuthContext,
            ),
            gateway.MediaGateway,
            app_middlewares.ServerSettingsMiddleware,
            app_middlewares.MutationResponseMiddleware,
            app_middlewares.DatabaseDeadlockRetryMiddleware,
            app_middlewares.ErrorsHandlerMiddleware,
            MetadataOnlyLoggingMiddleware,
        ],
    )
