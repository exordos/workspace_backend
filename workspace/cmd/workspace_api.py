# Copyright 2026 Genesis Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

import logging
import sys
import typing

import gcl_looper.services.basic as basic
import gcl_looper.services.bjoern_service as bjoern_service
import gcl_looper.services.hub as hub
from gcl_iam import drivers
from gcl_iam import opts as iam_opts
from oslo_config import cfg
from restalchemy.common import config_opts as ra_config_opts

from workspace.calls_api import media
from workspace.calls_api import store as calls_store
from workspace.common import (
    config,
    database,
    file_storage_opts,
    groupware_opts,
    messenger_reaction_opts,
    mutation_journal_opts,
    topic_summary_opts,
)
from workspace.common import log as infra_log
from workspace.messenger_api.api import store as api_store
from workspace.messenger_api.api import store_factory
from workspace.workspace_api.api import app

DOMAIN = "workspace_api"

api_cli_opts = [
    cfg.StrOpt("bind-host", default="127.0.0.1"),
    cfg.IntOpt("bind-port", default=21084),
    cfg.IntOpt("workers", default=16),
    cfg.StrOpt("worker-user", default="nobody", choices=("nobody", "workspace")),
]

CONF = cfg.CONF
CONF.register_cli_opts(api_cli_opts, DOMAIN)
ra_config_opts.register_posgresql_db_opts(CONF)
mutation_journal_opts.register_opts(CONF)
iam_opts.register_iam_cli_opts(CONF)
file_storage_opts.register_opts(CONF)
groupware_opts.register_opts(CONF)
messenger_reaction_opts.register_opts(CONF)
media.register_opts(CONF)
topic_summary_opts.register_opts(CONF)


def build_http_services(iam_driver: typing.Any) -> tuple[typing.Any, ...]:
    services = []
    for _ in range(CONF[DOMAIN].workers):
        service = bjoern_service.BjoernService(
            wsgi_app=app.build_wsgi_application(iam_driver),
            host=CONF[DOMAIN].bind_host,
            port=CONF[DOMAIN].bind_port,
            bjoern_kwargs=dict(reuse_port=True),
        )
        # Local attachments are private to the original worker UID.
        service.__mp_downgrade_user__ = CONF[DOMAIN].worker_user
        service.add_setup(
            lambda: database.configure_postgresql(
                "workspace-api",
                conf=CONF,
            )
        )
        services.append(service)
    return tuple(services)


class CallAccessWorker(basic.BasicService):
    __mp_downgrade_user__ = "workspace"

    def _iteration(self) -> None:
        calls_store.revoke_invisible()
        calls_store.expire_invites()


class CallAttendanceWorker(basic.BasicService):
    __mp_downgrade_user__ = "workspace"

    def _iteration(self) -> None:
        calls_store.reconcile_attendance()


def main() -> None:
    config.parse(sys.argv[1:])
    infra_log.configure()
    log = logging.getLogger(__name__)
    log.info(
        "Start service on %s:%s",
        CONF[DOMAIN].bind_host,
        CONF[DOMAIN].bind_port,
    )
    service_hub = hub.ProcessHubService()
    iam_driver = drivers.HttpDriver(
        CONF.iam.iam_endpoint,
        CONF.iam.audience,
        CONF.iam.hs256_jwks_decryption_key,
    )
    api_store.configure_store_factory(store_factory.build_store_factory())
    for service in build_http_services(iam_driver):
        service_hub.add_service(service)
    if CONF.calls.rtc_url:
        for worker_type in (CallAccessWorker, CallAttendanceWorker):
            worker = worker_type(iter_min_period=1, iter_pause=0)
            worker.add_setup(
                lambda: database.configure_postgresql("workspace-calls", conf=CONF)
            )
            service_hub.add_service(worker)
    service_hub.start()
    log.info("Bye!!!")


if __name__ == "__main__":
    main()
