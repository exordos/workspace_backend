# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").
"""SDK topic events; preview preparation and device delivery run off the counter path."""

import datetime
import json
import logging
import typing
import uuid as sys_uuid

import bazooka
import requests
from gcl_sdk.events import clients as event_clients
from gcl_sdk.events.dm import models as event_models
from gcl_sdk.events.services import senders as event_senders
from oslo_config import cfg
from restalchemy.common import contexts
from restalchemy.dm import filters as dm_filters
from restalchemy.storage.sql import sessions

from workspace.common import mobile_push_opts
from workspace.messenger_api import push_notifications
from workspace.messenger_api.dm import push_devices, schema
from workspace.messenger_api.dm import push_events as event_payloads

LOG = logging.getLogger(__name__)
RETENTION_SECONDS = 3600


def _devices(
    session: sessions.PgSQLSession, project_id: sys_uuid.UUID, user_uuid: sys_uuid.UUID
) -> list[push_devices.PushDevice]:
    owner = {
        "project_id": dm_filters.EQ(project_id),
        "user_uuid": dm_filters.EQ(user_uuid),
    }
    devices = push_devices.PushDevice.objects.get_all(
        filters=dict(
            owner, platform=dm_filters.EQ("android"), transport=dm_filters.EQ("fcm")
        ),
        session=session,
    )
    if mobile_push_opts.apns_enabled():
        ios_devices = push_devices.PushDevice.objects.get_all(
            filters=dict(
                owner,
                platform=dm_filters.EQ("ios"),
                transport=dm_filters.In(tuple(push_devices.APNS_ENVIRONMENTS)),
            ),
            session=session,
        )
        devices.extend(
            device
            for device in ios_devices
            if device.app_id != push_devices.IOS_APNS_APP
            or cfg.CONF.mobile_push.apns_ios_app_enabled
        )
    return devices


def _insert(
    event: dict[str, typing.Any],
    user_uuid: sys_uuid.UUID,
) -> None:
    # Reuse the RA transaction, as Core does through AsyncEventClient.
    stored = event_models.Event(
        uuid=sys_uuid.UUID(event["uuid"]),
        event_type=event_models.UserEvent(
            uuid=sys_uuid.UUID(event["event_type"].rsplit("/", 1)[1]),
            user_id=user_uuid,
        ),
        event_data=event_payloads.WorkspacePushEventPayload(body=event),
    )
    event_clients.AsyncEventClient({}).send_event(stored)


def enqueue_topic(
    project_id: sys_uuid.UUID,
    user_uuid: sys_uuid.UUID,
    stream_uuid: sys_uuid.UUID,
    topic_uuid: sys_uuid.UUID,
    source_uuid: sys_uuid.UUID,
    previous_active: int,
) -> None:
    """Save only a signal; the independent handler reads current topic state."""
    if not mobile_push_opts.enabled():
        return
    event_clients.AsyncEventClient({}).send_event(
        event_models.Event(
            uuid=sys_uuid.uuid5(source_uuid, f"topic-push:{user_uuid}"),
            event_type=event_models.UserEvent(
                uuid=push_notifications.EVENT_TYPES[push_notifications.TOPIC_UPDATE],
                user_id=user_uuid,
            ),
            event_data=event_payloads.WorkspaceTopicSignal(
                body={
                    "project_id": str(project_id),
                    "user_uuid": str(user_uuid),
                    "stream_uuid": str(stream_uuid),
                    "topic_uuid": str(topic_uuid),
                    "source_uuid": str(source_uuid),
                    "previous_active_count": previous_active,
                }
            ),
        )
    )


def fetch_events(status: str | tuple[str, ...], kind: str) -> list[event_models.Event]:
    return event_models.Event.objects.get_all(
        filters={
            "status": dm_filters.In((status,) if isinstance(status, str) else status),
            "event_data": dm_filters.JSONFields({"kind": kind}),
        },
        limit=100,
        order_by={"created_at": "ASC", "uuid": "ASC"},
    )


class NotificationHttpSession(bazooka.Client.SESSION):
    def _sanitize_body(self, body: typing.Any) -> str:
        return "[REDACTED]"

    @staticmethod
    def _response_body_for_log(response: requests.Response) -> str:
        return "[REDACTED]"


class NotificationHttpClient(bazooka.Client):
    SESSION = NotificationHttpSession

    def __init__(self, ca_file: str = "") -> None:
        super().__init__(default_timeout=10)
        self._ca_file = ca_file

    def request(self, method: str, url: str, **kwargs: typing.Any) -> requests.Response:
        kwargs["allow_redirects"] = False
        if self._ca_file:
            kwargs["verify"] = self._ca_file
        response = super().request(method, url, **kwargs)
        if 300 <= response.status_code < 400:
            raise ValueError("notification_redirect")
        return response


class PushDeliveryError(RuntimeError):
    """A provider failure whose text cannot disclose credentials or payloads."""


class PushEventHttpClient(event_clients.HttpEventClient):
    """Use SDK transport with the prepared Workspace payload and managed token."""

    def __init__(
        self, endpoint: str, token: str, apns_token: str = "", *, ca_file: str = ""
    ) -> None:
        super().__init__(
            event_type_mapping={},
            endpoint=endpoint.rstrip("/"),
            version="v1",
            auth_token=token,
            project_id=None,
            http_client=NotificationHttpClient(ca_file),
        )
        self._apns_client = (
            PushEventHttpClient(endpoint, apns_token, ca_file=ca_file)
            if apns_token
            else None
        )

    def _build_event_body(self, event: event_models.Event) -> dict[str, typing.Any]:
        if isinstance(event.event_data, event_payloads.WorkspaceTopicSignal):
            raise PushDeliveryError("Topic signal has not been encrypted")
        if isinstance(event.event_data, event_payloads.WorkspacePushEventPayload):
            body = {
                key: value
                for key, value in event.event_data.body.items()
                if key not in (
                    "_membership_generation",
                    "_registration_public_key",
                    "_registration_updated_at",
                )
            }
            if _is_apns(body):
                params = body["event_params"]
                body["event_params"] = dict(
                    params,
                    payload=push_notifications.apns_payload(
                        params["payload"], params["priority"]
                    ),
                )
            return body
        return super()._build_event_body(event)

    def send_event(self, event: event_models.Event) -> event_models.Event:
        if isinstance(
            event.event_data, event_payloads.WorkspacePushEventPayload
        ) and _is_apns(event.event_data.body):
            if self._apns_client is None:
                raise PushDeliveryError("APNs IAM token is unavailable")
            return self._apns_client._submit_event(event)
        return self._submit_event(event)

    def _submit_event(self, event: event_models.Event) -> event_models.Event:
        try:
            return super().send_event(event)
        except Exception:
            raise PushDeliveryError("Notification request failed") from None

    def get_event(self, event_uuid: str) -> dict[str, typing.Any]:
        try:
            return super().get_event(event_uuid)
        except event_clients.EventNotFound:
            raise
        except Exception:
            raise PushDeliveryError("Notification result request failed") from None

    def get_apns_event(self, event_uuid: str) -> dict[str, typing.Any]:
        if self._apns_client is None:
            raise PushDeliveryError("APNs delivery is disabled")
        return self._apns_client.get_event(event_uuid)


def _is_apns(body: dict[str, typing.Any]) -> bool:
    return "apns_environment" in body["event_params"]


def _registration_matches(
    device: push_devices.PushDevice,
    body: dict[str, typing.Any],
    payload: dict[str, typing.Any],
) -> bool:
    params = body["event_params"]
    if (
        device.registration_token != params["registration_token"]
        or str(device.encryption.key_uuid) != payload["content"]["key_uuid"]
    ):
        return False
    if _is_apns(body):
        route = push_notifications.apns_event_type(device)
        if (
            body["event_type"]
            != f"/v1/event_types/{push_notifications.EVENT_TYPES[route]}"
        ):
            return False
        public_key = body.get("_registration_public_key")
        if public_key is None:
            # Older queued snapshots only carry the registration timestamp.
            same_key = device.updated_at.isoformat() == body["_registration_updated_at"]
        else:
            same_key = device.encryption.public_key == public_key
        return (
            same_key
            and push_devices.APNS_ENVIRONMENTS.get(device.transport)
            == params["apns_environment"]
        )
    return device.transport == push_devices.PushDeviceTransport.FCM.value


def _clear_delivery(event: event_models.Event) -> None:
    body = dict(event.event_data.body)
    body["event_params"] = dict(
        body["event_params"],
        registration_token="",
        payload="",
    )
    event.event_data = event_payloads.WorkspacePushEventPayload(body=body)


def _suppression_reason(body: dict[str, typing.Any]) -> str | None:
    if datetime.datetime.fromisoformat(body["last_retry_at"]) <= datetime.datetime.now(
        datetime.timezone.utc
    ):
        return "expired"
    params = body["event_params"]
    if not params["payload"]:
        return "device_registration_changed"
    if _is_apns(body):
        ios_event = push_notifications.EVENT_TYPES[
            push_notifications.APNS_IOS_TOPIC_UPDATE
        ]
        if not mobile_push_opts.apns_enabled() or (
            body["event_type"] == f"/v1/event_types/{ios_event}"
            and not cfg.CONF.mobile_push.apns_ios_app_enabled
        ):
            return "apns_disabled"
    return None


class WorkspacePushSender(event_senders.EventSenderService):
    """Only push policy; persistence, scheduling and retries belong to the SDK."""

    def __init__(self, **kwargs: typing.Any) -> None:
        options = cfg.CONF.mobile_push
        super().__init__(
            notification_client=PushEventHttpClient(
                options.notification_endpoint,
                options.notification_token,
                options.apns_notification_token,
                ca_file=options.notification_ca_file,
            ),
            enabled=mobile_push_opts.enabled() and bool(options.notification_token),
            **kwargs,
        )

    def _fetch_new_events(self) -> list[event_models.Event]:
        return fetch_events("NEW", event_payloads.WorkspacePushEventPayload.KIND)

    def _fetch_in_progress_events(self) -> list[event_models.Event]:
        return fetch_events(
            "IN_PROGRESS", event_payloads.WorkspacePushEventPayload.KIND
        )

    def _prepare_event(self, event: event_models.Event) -> bool:
        if not isinstance(event.event_data, event_payloads.WorkspacePushEventPayload):
            return True
        body = event.event_data.body
        with contexts.Context().session_manager() as session:
            schema.lock_shared(session)
            reason = _suppression_reason(body)
            if (
                reason is None
                and body["event_params"]["kind"] == push_notifications.TOPIC_UPDATE
            ):
                membership = session.execute(
                    """SELECT 1 FROM messenger_stream_bindings WHERE project_id=%s AND user_uuid=%s
                    AND stream_uuid=%s AND active AND membership_generation=%s""",
                    (
                        body["project_id"],
                        body["exchange"]["user_uuid"],
                        body["event_params"]["stream_uuid"],
                        body["_membership_generation"],
                    ),
                ).fetchone()
                if membership is None:
                    reason = "membership_changed"
            params = body["event_params"]
            payload = json.loads(params["payload"]) if reason is None else None
            current = (
                push_devices.PushDevice.objects.get_one_or_none(
                    filters={
                        "uuid": dm_filters.EQ(params["device_uuid"]),
                        "project_id": dm_filters.EQ(body["project_id"]),
                        "user_uuid": dm_filters.EQ(body["exchange"]["user_uuid"]),
                    },
                    session=session,
                )
                if reason is None
                else None
            )
            if (
                current is None
                or payload is None
                or not _registration_matches(current, body, payload)
            ):
                reason = "device_registration_changed"
        if reason is not None:
            _clear_delivery(event)
            event.status = event_models.Event.STATUS.ERROR.value
            return False
        return True

    def _get_event_status(self, event: event_models.Event) -> typing.Any:
        if not isinstance(event.event_data, event_payloads.WorkspacePushEventPayload):
            return super()._get_event_status(event)
        reason = _suppression_reason(event.event_data.body)
        if reason:
            return {
                "status": "ERROR",
                "errors": [{"code": reason, "permanent": True}],
            }
        if _is_apns(event.event_data.body):
            return self._notification_client.get_apns_event(str(event.uuid))
        return self._notification_client.get_event(str(event.uuid))

    def _apply_event_status(
        self, event: event_models.Event, result: typing.Any
    ) -> None:
        if not isinstance(event.event_data, event_payloads.WorkspacePushEventPayload):
            super()._apply_event_status(event, result)
            return
        errors = result.get("errors", [])
        params = event.event_data.body["event_params"]
        inactive = any(
            error.get("code") == "registration_token_inactive"
            and error.get("device_uuid") == params["device_uuid"]
            for error in errors
        )
        if inactive:
            body = event.event_data.body
            payload = json.loads(params["payload"])
            with contexts.Context().session_manager() as session:
                schema.lock_shared(session)
                device = push_devices.PushDevice.objects.get_one_or_none(
                    filters={
                        "uuid": dm_filters.EQ(params["device_uuid"]),
                        "project_id": dm_filters.EQ(body["project_id"]),
                        "user_uuid": dm_filters.EQ(body["exchange"]["user_uuid"]),
                    },
                    session=session,
                    locked=True,
                )
                if (
                    device is not None
                    and _registration_matches(device, body, payload)
                    and (
                        not _is_apns(body)
                        or device.updated_at.isoformat()
                        == body["_registration_updated_at"]
                    )
                ):
                    device.delete(session=session)
        terminal = result["status"] == "ACTIVE" or (
            result["status"] == "ERROR"
            and bool(errors)
            and all(
                error.get(
                    "permanent", error.get("code") == "registration_token_inactive"
                )
                for error in errors
            )
        )
        event.status = (
            result["status"]
            if terminal
            else event_models.Event.STATUS.IN_PROGRESS.value
        )
        if terminal:
            _clear_delivery(event)


def prune(session: sessions.PgSQLSession) -> None:
    """Discard old terminal delivery results and clear terminal ciphertext."""
    session.execute(
        """DELETE FROM gcl_sdk_events WHERE uuid IN (
        SELECT uuid FROM gcl_sdk_events
        WHERE event_data->>'kind' IN ('WorkspacePush','WorkspaceTopicSignal') AND status IN ('ACTIVE','ERROR')
          AND created_at<NOW()-INTERVAL '1 hour'
        LIMIT 500 FOR UPDATE SKIP LOCKED)""",
        (),
    )
    session.execute(
        """UPDATE gcl_sdk_events SET event_data=jsonb_set(
          jsonb_set(event_data,'{body,event_params,payload}','""'::jsonb),
          '{body,event_params,registration_token}','""'::jsonb)
        WHERE uuid IN (SELECT uuid FROM gcl_sdk_events WHERE event_data->>'kind'='WorkspacePush'
          AND status IN ('ACTIVE','ERROR') AND event_data->'body'->'event_params'->>'payload'<>''
        LIMIT 500 FOR UPDATE SKIP LOCKED)""",
        (),
    )
