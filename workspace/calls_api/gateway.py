# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

"""Route call-specific credentials before IAM handles Workspace sessions."""

import base64
import hashlib
import hmac
import json
import re

import jwt
import restalchemy.api.middlewares as middlewares
import restalchemy.common.contexts as contexts
import webob

import workspace.calls_api.media as media
import workspace.calls_api.store as store


class MediaGateway(middlewares.Middleware):
    def process_request(self, req: webob.Request) -> webob.Response | None:
        scheme, _, bearer = req.headers.get("Authorization", "").partition(" ")
        if scheme.lower() == "bearer" and bearer.startswith("wsg_"):
            # Never send guest credentials to IAM or turn them into a project session.
            if (
                req.method != "POST"
                or not re.fullmatch(
                    r"/v1/public/calls/meets/[0-9a-fA-F-]{36}/actions/leave/invoke",
                    req.path_info,
                )
                or not re.fullmatch(r"wsg_[A-Za-z0-9_-]{43}", bearer)
            ):
                return webob.Response(status=401)
            req.environ["workspace.guest_token"] = bearer
            del req.headers["Authorization"]
            return None
        if req.path_info not in ("/internal/calls/authorize", "/internal/calls/events"):
            return None
        try:
            token = req.headers["Authorization"].removeprefix("Bearer ")
            claims = media.decode(token)
            # These server requests arrive outside the IAM transaction.
            if req.path_info == "/internal/calls/authorize":
                with contexts.Context().session_manager() as session:
                    if not store.admitted(session, claims):
                        return webob.Response(status=403)
            else:
                if (
                    req.method != "POST"
                    or not req.content_length
                    or req.content_length > 1048576
                ):
                    return webob.Response(status=400)
                digest = base64.b64encode(hashlib.sha256(req.body).digest()).decode()
                if not hmac.compare_digest(digest, claims["sha256"]):
                    return webob.Response(status=401)
                event = json.loads(req.body)
                with contexts.Context().session_manager() as session:
                    store.observe(session, event)
        except (jwt.InvalidTokenError, KeyError, TypeError, ValueError):
            return webob.Response(status=401)
        return webob.Response(status=204, headers={"Cache-Control": "no-store"})
