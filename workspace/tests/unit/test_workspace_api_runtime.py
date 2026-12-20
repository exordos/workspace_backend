# Copyright 2026 Genesis Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

import concurrent.futures
import threading
import urllib.parse
import uuid
from unittest import mock

import psycopg.conninfo
import pytest
import webob

from workspace.cmd import workspace_api
from workspace.common import database
from workspace.messenger_api import file_storage


def test_api_starts_sixteen_workers_by_default():
    assert workspace_api.CONF[workspace_api.DOMAIN].workers == 16


@pytest.mark.parametrize(
    "options",
    ("", "-c work_mem=32MB -c jit=off", "-c timezone=Europe/Moscow"),
)
def test_database_connection_uses_utc_and_preserves_process_options(options):
    connection_url = "postgresql://user:pass@db/workspace?" + urllib.parse.urlencode(
        {"options": options, "application_name": "old"}
    )

    result = database.connection_url_for_process(
        connection_url,
        "workspace-api",
    )

    query = urllib.parse.parse_qs(urllib.parse.urlsplit(result).query)
    expected_options = f"{options} -c timezone=UTC".strip()
    assert query == {
        "options": [expected_options],
        "application_name": ["workspace-api"],
    }
    assert psycopg.conninfo.conninfo_to_dict(result)["options"] == expected_options


def test_free_workspace_worker_serves_settings_while_peer_is_delayed(monkeypatch):
    delayed_started = threading.Event()
    release_delayed = threading.Event()
    settings_finished = threading.Event()
    built_apps = []

    def build_application(iam_driver):
        worker_index = len(built_apps)

        def application(environ, start_response):
            path = environ["PATH_INFO"]
            if worker_index == 0 and path == "/delayed":
                delayed_started.set()
                assert release_delayed.wait(timeout=5)
            if path == "/v1/messenger/server_settings":
                settings_finished.set()
            start_response("200 OK", [("Content-Type", "application/json")])
            return [b"{}"]

        built_apps.append(application)
        return application

    class FakeService:
        def __init__(self, **kwargs):
            self.wsgi_app = kwargs["wsgi_app"]
            self.setups = []

        def add_setup(self, setup):
            self.setups.append(setup)

    monkeypatch.setattr(
        workspace_api.app,
        "build_wsgi_application",
        build_application,
    )
    monkeypatch.setattr(
        workspace_api.bjoern_service,
        "BjoernService",
        FakeService,
    )
    workspace_api.CONF.set_override("workers", 2, group=workspace_api.DOMAIN)
    try:
        services = workspace_api.build_http_services(object())
    finally:
        workspace_api.CONF.clear_override("workers", group=workspace_api.DOMAIN)

    def request(application, path):
        statuses = []
        result = application(
            {"PATH_INFO": path},
            lambda status, headers: statuses.append(status),
        )
        return statuses, result

    assert len(services) == 2
    assert services[0].wsgi_app is not services[1].wsgi_app
    assert all(len(service.setups) == 1 for service in services)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        delayed = executor.submit(request, services[0].wsgi_app, "/delayed")
        assert delayed_started.wait(timeout=1)
        settings = executor.submit(
            request,
            services[1].wsgi_app,
            "/v1/messenger/server_settings",
        )
        assert settings_finished.wait(timeout=1)
        assert settings.result(timeout=1) == (["200 OK"], [b"{}"])
        release_delayed.set()
        assert delayed.result(timeout=1) == (["200 OK"], [b"{}"])


@pytest.mark.parametrize(
    "path",
    (
        "/v1/messenger/server_settings",
        "/v1/messenger/server_settings/",
        "/v1/server_settings",
        "/v1/server_settings/",
    ),
)
def test_unified_app_serves_public_settings_without_iam(path):
    iam_driver = mock.Mock()
    application = workspace_api.app.build_wsgi_application(iam_driver)

    response = webob.Request.blank(path).get_response(application)

    assert response.status_code == 200
    assert response.json["result"] == "success"
    assert not iam_driver.mock_calls


def test_enabling_calls_preserves_local_attachment_owner(monkeypatch, tmp_path):
    monkeypatch.setattr(
        workspace_api.app, "build_wsgi_application", lambda driver: mock.Mock()
    )
    monkeypatch.setenv(file_storage.ENV_STORAGE_PATH, str(tmp_path))
    storage = file_storage.LocalWorkspaceFileStorage()
    identifier = uuid.uuid4()
    storage.save(identifier, b"private attachment")
    assert (
        file_storage.get_workspace_file_path(identifier).stat().st_mode & 0o777 == 0o600
    )
    before = workspace_api.build_http_services(object())[0].__mp_downgrade_user__
    workspace_api.CONF.set_override("rtc_url", "wss://rtc.invalid", group="calls")
    try:
        after = workspace_api.build_http_services(object())[0].__mp_downgrade_user__
    finally:
        workspace_api.CONF.clear_override("rtc_url", group="calls")
    assert after == before == "nobody"
    assert storage.read(identifier) == b"private attachment"


@pytest.mark.parametrize("enabled", (True, False))
def test_workers_can_use_private_livekit_control_port(monkeypatch, enabled):
    monkeypatch.setattr(
        workspace_api.app, "build_wsgi_application", lambda driver: mock.Mock()
    )
    workspace_api.CONF.set_override(
        "rtc_url", "wss://rtc.invalid" if enabled else "", group="calls"
    )
    if enabled:
        workspace_api.CONF.set_override(
            "worker_user", "workspace", group="workspace_api"
        )
    try:
        workers = workspace_api.build_http_services(object())
    finally:
        workspace_api.CONF.clear_override("rtc_url", group="calls")
        workspace_api.CONF.clear_override("worker_user", group="workspace_api")
    if enabled:
        workers += (
            workspace_api.CallAccessWorker(),
            workspace_api.CallAttendanceWorker(),
        )
    assert {worker.__mp_downgrade_user__ for worker in workers} == {
        "workspace" if enabled else "nobody"
    }
