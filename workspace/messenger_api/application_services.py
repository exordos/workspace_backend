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
from workspace.messenger_api.dm import external_models
from workspace.services import groupware_accounts, groupware_credentials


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
        account.delete(session=session)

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
                session,
                account.uuid,
                groupware_accounts.PROVIDERS[account.provider],
                password,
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
        account.update_dm(values=spec)
        account.update_status(
            account.status, error_description=account.error_description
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
                    session,
                    account.uuid,
                    groupware_accounts.PROVIDERS[account.provider],
                    password,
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
