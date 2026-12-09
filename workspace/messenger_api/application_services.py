# Copyright 2026 Genesis Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

"""Session-oriented Messenger application services.

The caller owns the RESTAlchemy request or worker transaction.  Services in
this module deliberately accept that session instead of opening another one.
"""

import dataclasses
import typing
import uuid as sys_uuid

from restalchemy.common import exceptions

from workspace.messenger_api import events as messenger_events
from workspace.messenger_api.dm import helpers
from workspace.messenger_api.dm import external_models
from workspace.messenger_api.dm import models as messenger_models
from workspace.services import groupware_accounts
from workspace.services import groupware_credentials


SELECT_PROVIDER_MEMBERSHIPS_SQL = """
    SELECT member.uuid, stream.uuid AS stream_uuid,
           stream.direct_chat AND EXISTS (
               SELECT 1 FROM messenger_user_topic_bindings binding
               JOIN messenger_topics topic
                 ON (topic.project_id, topic.uuid) = (binding.project_id, binding.topic_uuid)
               WHERE binding.project_id = member.project_id
                 AND binding.user_uuid = member.user_uuid AND topic.stream_uuid = stream.uuid
                 AND topic.deleted_at IS NULL AND topic.provider_uuid IS DISTINCT FROM stream.provider_uuid
           ) AS keep_membership
    FROM messenger_stream_bindings member
    JOIN messenger_zulip_streams_v1 stream
      ON stream.project_id = member.project_id AND stream.uuid = member.stream_uuid
    WHERE member.project_id = %s AND member.user_uuid = %s AND member.active
      AND stream.provider_uuid = %s
"""

REMOVE_PROVIDER_TOPIC_ACCESS_SQL = """
    WITH removed_topics AS (
        DELETE FROM messenger_user_topic_bindings binding
        USING messenger_topics topic
        WHERE (topic.project_id, topic.uuid) = (binding.project_id, binding.topic_uuid)
          AND topic.project_id = %s AND binding.user_uuid = %s
          AND topic.stream_uuid = %s AND topic.provider_uuid = %s
        RETURNING topic.uuid, topic.source_name, topic.provider_identity,
                  binding.project_id, binding.user_uuid
    ), removed_messages AS (
        DELETE FROM messenger_user_message_bindings binding
        USING messenger_message_placements placement, removed_topics topic
        WHERE (placement.project_id, placement.uuid) = (binding.project_id, binding.placement_uuid)
          AND (placement.project_id, placement.topic_uuid) = (topic.project_id, topic.uuid)
          AND binding.user_uuid = topic.user_uuid
    )
    SELECT uuid, source_name, provider_identity FROM removed_topics
"""


@dataclasses.dataclass(frozen=True)
class ExternalAccountActor:
    user_uuid: sys_uuid.UUID
    project_id: sys_uuid.UUID | None


class ExternalAccountApplicationService:
    @staticmethod
    def _groupware_store() -> groupware_credentials.CredentialStore:
        store = groupware_credentials.configured_store()
        if store is None:
            raise exceptions.ValidationErrorException()
        return store

    @staticmethod
    def _detach_streams(
        session: typing.Any,
        account: external_models.ExternalAccount,
        provider_uuid: object,
    ) -> None:
        # Serialize revocation with incoming direct messages that grant access.
        session.execute(
            "SELECT uuid FROM m_external_accounts_v2 WHERE uuid=%s FOR UPDATE",
            (account.uuid,),
        )
        bindings = session.execute(
            SELECT_PROVIDER_MEMBERSHIPS_SQL,
            (
                account.project_id,
                account.owner_user_uuid,
                provider_uuid,
            ),
        ).fetchall()
        previous = session.execute(
            "SELECT current_setting('workspace.outgoing_actor', true) AS actor"
        ).fetchone()["actor"]
        session.execute("SELECT set_config('workspace.outgoing_actor', '', true)")
        for binding in bindings:
            if binding["keep_membership"]:
                topics = session.execute(
                    REMOVE_PROVIDER_TOPIC_ACCESS_SQL,
                    (
                        account.project_id,
                        account.owner_user_uuid,
                        binding["stream_uuid"],
                        provider_uuid,
                    ),
                ).fetchall()
                for topic in topics:
                    messenger_events.create_topic_deleted_event(
                        account.project_id,
                        account.owner_user_uuid,
                        topic["uuid"],
                        binding["stream_uuid"],
                        topic["source_name"],
                        provider_uuid,
                        topic["provider_identity"],
                        session=session,
                    )
                continue
            helpers.delete_workspace_stream_binding(
                account.project_id,
                binding["uuid"],
                session=session,
            )
        session.execute(
            "SELECT set_config('workspace.outgoing_actor', %s, true)", (previous or "",)
        )

    @staticmethod
    def delete(
        session: typing.Any,
        actor: ExternalAccountActor,
        account: external_models.ExternalAccount,
    ) -> None:
        if groupware_accounts.is_groupware(account.provider):
            resources = session.execute(
                """
                SELECT EXISTS (
                    SELECT 1 FROM m_mail_folders WHERE external_account_uuid = %s
                    UNION ALL
                    SELECT 1 FROM m_workspace_calendars WHERE external_account_uuid = %s
                ) AS present
                """,
                (account.uuid, account.uuid),
            ).fetchone()
            if resources["present"]:
                raise exceptions.ValidationErrorException()
        messenger_events.create_external_resource_event(
            actor.project_id,
            actor.user_uuid,
            account,
            messenger_events.EXTERNAL_ACCOUNT_DELETED_EVENT,
            hidden_fields=("owner_user_uuid",),
            session=session,
        )
        if account.provider != "zulip" or account.external_account_id is None:
            account.delete(session=session)
            return
        ExternalAccountApplicationService._detach_streams(
            session, account, account.provider_uuid
        )
        hostname, user_id = account.get_host(), account.external_account_id
        namespace = sys_uuid.uuid5(sys_uuid.NAMESPACE_DNS, hostname)
        user_uuid = sys_uuid.uuid5(namespace, f"user:{user_id}")
        user = messenger_models.WorkspaceUser.objects.get_one_or_none(
            filters={"uuid": user_uuid},
            session=session,
        )
        if user is None:
            user = messenger_models.WorkspaceUser(
                uuid=user_uuid,
                username=f"zulip-{user_uuid}",
                source=messenger_models.WorkspaceUserSource.ZULIP.value,
                status=messenger_models.WorkspaceUserStatus.OFFLINE.value,
                disabled=account.disabled,
                email=account.settings.get("email"),
            )
            user.insert(session=session)
        else:
            user.source = messenger_models.WorkspaceUserSource.ZULIP.value
            user.update(session=session)
        account.properties["owner_user_uuid"].set_value_force(user.uuid)
        account.settings = {
            name: account.settings[name]
            for name in ("server_url", "email")
            if name in account.settings
        }
        account.status = external_models.ExternalAccountStatus.NEW.value
        account.error_description = None
        account.update(session=session)

    @staticmethod
    def create(
        session: typing.Any,
        actor: ExternalAccountActor,
        spec: dict[str, typing.Any],
    ) -> external_models.ExternalAccount:
        provider = spec.get("provider")
        password = None
        if groupware_accounts.is_groupware(provider):
            if spec.keys() - {"uuid", "provider", "settings"} or "settings" not in spec:
                raise exceptions.ValidationErrorException()
            settings, password = groupware_accounts.normalize(
                typing.cast(str, provider), spec["settings"], require_password=True
            )
            spec = {**spec, "settings": settings}
        spec = {**spec, "project_id": actor.project_id}
        account = external_models.ExternalAccount(
            owner_user_uuid=actor.user_uuid,
            **spec,
        )
        account.insert(session=session)
        if password is not None:
            ExternalAccountApplicationService._groupware_store().save(
                session, account.uuid, groupware_accounts.PROVIDERS[account.provider], password
            )
        messenger_events.create_external_resource_event(
            actor.project_id,
            actor.user_uuid,
            account,
            messenger_events.EXTERNAL_ACCOUNT_CREATED_EVENT,
            hidden_fields=("owner_user_uuid",),
            session=session,
        )
        return account

    @staticmethod
    def update(
        session: typing.Any,
        actor: ExternalAccountActor,
        account: external_models.ExternalAccount,
        spec: dict[str, typing.Any],
    ) -> external_models.ExternalAccount:
        if groupware_accounts.is_groupware(account.provider):
            return ExternalAccountApplicationService._update_groupware(
                session, actor, account, spec
            )
        if groupware_accounts.is_groupware(spec.get("provider")):
            raise exceptions.ValidationErrorException()
        connection = (
            account.provider,
            account.provider_uuid,
            account.connection_settings(),
        )
        account.update_dm(values=spec)
        verify_connection = account.provider == "zulip" and connection != (
            account.provider,
            account.provider_uuid,
            account.connection_settings(),
        )
        status = account.status
        error_description = account.error_description
        if verify_connection:
            status = external_models.ExternalAccountStatus.NEW.value
            error_description = None
        account.update_status(
            status,
            error_description=error_description,
        )
        if connection[1] != account.provider_uuid:
            ExternalAccountApplicationService._detach_streams(
                session, account, connection[1]
            )
        return account

    @staticmethod
    def _update_groupware(
        session: typing.Any,
        actor: ExternalAccountActor,
        account: external_models.ExternalAccount,
        spec: dict[str, typing.Any],
    ) -> external_models.ExternalAccount:
        if spec.keys() - {"settings", "disabled"}:
            raise exceptions.ValidationErrorException()
        updates = spec.get("settings", {})
        if not isinstance(updates, dict) or updates.keys() - {"label", "password"}:
            raise exceptions.ValidationErrorException()
        disabled = spec.get("disabled", account.disabled)
        settings, password = groupware_accounts.normalize(
            account.provider,
            {**account.settings, **updates},
            require_password=account.disabled and not disabled,
        )
        if disabled and password is not None:
            raise exceptions.ValidationErrorException()
        if disabled != account.disabled or password is not None:
            store = ExternalAccountApplicationService._groupware_store()
            if disabled:
                active = session.execute(
                    """
                    SELECT 1 FROM mail_outgoing_intents
                    WHERE project_id = %s AND external_account_uuid = %s
                      AND status IN ('new', 'checking') LIMIT 1
                    """,
                    (account.project_id, account.uuid),
                ).fetchone()
                if active is not None:
                    raise exceptions.ValidationErrorException()
                store.remove(session, account.uuid)
            elif password is not None:
                store.save(
                    session, account.uuid, groupware_accounts.PROVIDERS[account.provider], password
                )
            account.status = external_models.ExternalAccountStatus.NEW.value
            account.error_description = None
        account.disabled = disabled
        account.settings = settings
        if account.is_dirty():
            account.update(session=session)
            messenger_events.create_external_resource_event(
                actor.project_id,
                actor.user_uuid,
                account,
                messenger_events.EXTERNAL_ACCOUNT_UPDATED_EVENT,
                hidden_fields=("owner_user_uuid",),
                session=session,
            )
        return account
