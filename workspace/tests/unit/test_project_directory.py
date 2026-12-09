# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

import uuid

import requests
from oslo_config import cfg

from workspace.messenger_api import project_directory


def test_directory_reads_uuid_projection_from_core_members(monkeypatch):
    project_id = uuid.uuid4()
    user_id = uuid.uuid4()
    endpoint = "https://iam.example/v1/iam"
    conf = cfg.ConfigOpts()
    conf.register_opt(
        cfg.StrOpt("iam_endpoint", default=f"{endpoint}/clients/test"), group="iam"
    )
    monkeypatch.setattr(cfg, "CONF", conf)

    def get(url, *, params, headers, allow_redirects, timeout):
        assert url == f"{endpoint}/projects/{project_id}/members/"
        assert params == {"fields": "uuid"}
        assert headers == {"Authorization": "Bearer test-token"}
        assert allow_redirects is False
        assert timeout == 5
        response = requests.Response()
        response.status_code = 200
        response._content = f'[{{"uuid":"{user_id}"}}]'.encode()
        return response

    monkeypatch.setattr(project_directory.requests, "get", get)
    assert project_directory.get_members("test-token", project_id) == frozenset(
        {user_id}
    )
