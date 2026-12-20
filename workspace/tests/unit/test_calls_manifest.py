# Copyright 2026 Genesis Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

import pathlib
import re

import jinja2
import yaml


def _manifest():
    root = pathlib.Path(__file__).parents[3]
    return (root / "exordos/manifests/workspace.yaml.j2").read_text()


def test_calls_manifest_supports_element_discovery_and_optional_media():
    source = _manifest()
    # The element builder reads the name as YAML before rendering Jinja.
    assert yaml.safe_load(source)["name"] == "workspace"
    template = jinja2.Template(source)
    images = {"workspace_backend": "backend-image"}
    for options in (
        {},
        {"calls_rtc_url": "wss://rtc.example.org", "calls_node_ip": "192.0.2.1"},
        {
            "calls_rtc_url": "wss://rtc.example.org",
            "calls_node_ip": "192.0.2.1",
            "calls_allow_creation": "false",
        },
        {
            "calls_rtc_url": "wss://rtc.example.org",
            "calls_node_ip": "192.0.2.1",
            "calls_allow_creation": "true",
        },
    ):
        rendered = template.render(version="1.0", images=images, **options)
        resources = yaml.safe_load(rendered)["resources"]
        assert (
            "workspace_livekit_config" in resources["$core.config.configs"]
        ) == bool(options)
        assert (
            "workspace_livekit_secret" in resources["$core.secret.passwords"]
        ) == bool(options)
        assert ("[calls]" in rendered) == bool(options)
        assert ("worker_user = workspace" in rendered) == bool(options)
        assert "default_type = s3" in rendered
        if options:
            assert ("allow_creation = true" in rendered) == (
                options.get("calls_allow_creation") == "true"
            )
            assert ("allow_creation = false" in rendered) == (
                options.get("calls_allow_creation") != "true"
            )
        assert ("location ^~ /rtc" in rendered) == bool(options)


def test_rtc_and_admission_use_the_same_browser_or_sdk_credential():
    rtc = _manifest().split("location ^~ /rtc {", 1)[1]
    signal, admission = rtc.split("location = /allow_call {", 1)
    assert "set $grant $http_authorization;" in signal
    assert 'if ($arg_access_token != "")' in signal
    assert 'set $grant "Bearer $arg_access_token";' in signal
    assert "proxy_set_header Authorization $grant;" in signal
    assert "proxy_set_header Authorization $grant;" in admission.split("}", 1)[0]


def test_nginx_blocks_do_not_look_like_core_resource_links():
    manifest = _manifest()
    nginx = manifest.split("    workspace_backend_nginx:", 1)[1].split(
        "    workspace_backend_nginx_core_trust:", 1
    )[0]
    # Core interpolates every single-line brace pair in an f-string config.
    assert not re.findall(r"\{[^{}\n]*;[^{}\n]*\}", nginx)
    assert "auth_request /allow_call;" in nginx
    assert "proxy_set_header Authorization $grant;" in nginx
