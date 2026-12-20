# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

"""Check the media listener in a fresh network namespace, never on the host."""

import os
import pathlib
import shutil
import subprocess

import pytest


def test_only_gateway_and_api_can_reach_livekit():
    images = pathlib.Path(__file__).resolve().parents[3] / "exordos/images"
    unit = (images / "workspace-livekit.service").read_text()
    assert "ExecStartPre=+/usr/sbin/nft -f /etc/workspace/livekit.nft" in unit
    installer = (images / "backend-install.sh").read_text()
    assert (
        '"$GC_PATH/exordos/images/livekit.nft" /etc/workspace/livekit.nft' in installer
    )
    assert 'include "/etc/workspace/livekit.nft"' in installer
    rules = (images / "livekit.nft").read_text()

    namespace = ["unshare", "-Urn"]
    if os.environ.get("WORKSPACE_PRIVILEGED_NAMESPACE_TEST") == "1":
        namespace = [
            "sudo",
            "-n",
            "unshare",
            "-n",
            "setpriv",
            f"--reuid={os.getuid()}",
            f"--regid={os.getgid()}",
            "--clear-groups",
            "--inh-caps=+net_admin",
            "--ambient-caps=+net_admin",
        ]
    if not all(shutil.which(tool) for tool in ("nft", "ip", "unshare")):
        if os.environ.get("WORKSPACE_REQUIRE_INTEGRATION_TESTS") == "1":
            pytest.fail("The listener check requires nft, ip and unshare")
        pytest.skip("The listener check requires nft, ip and unshare")

    # Map the namespace's one available UID to each role in turn. Loading
    # twice also checks that restarting the service preserves the boundary.
    script = """
import os
import socket
import subprocess
import sys


subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
rules = sys.stdin.read()
with socket.socket() as listener:
    listener.bind(("127.0.0.1", 57882))
    listener.listen()
    for role in ("other", "workspace", "www-data", "other"):
        config = rules
        for user in ("workspace", "www-data"):
            config = config.replace('"' + user + '"', str(os.getuid() if user == role else 33))
        subprocess.run(["nft", "-f", "-"], input=config, text=True, check=True)
        with socket.socket() as client:
            client.settimeout(2)
            result = client.connect_ex(listener.getsockname())
            assert (result == 0) == (role != "other"), (role, result)
            if not result:
                listener.accept()[0].close()
"""
    subprocess.run(
        [*namespace, "python3", "-I", "-c", script],
        input=rules,
        text=True,
        check=True,
        timeout=15,
    )
