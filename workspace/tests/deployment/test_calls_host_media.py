# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

"""Check client access to the advertised media address from its own host."""

import os
import secrets
import socket
import struct

import pytest


@pytest.fixture(scope="module")
def address():
    ip = os.environ.get("WORKSPACE_CALLS_NODE_IP")
    if not ip:
        pytest.skip("Run on the host that owns WORKSPACE_CALLS_NODE_IP")
    return ip


def test_same_host_ice_tcp_connects(address):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.bind((address, 0))
        client.connect((address, 57881))


def test_same_host_ice_udp_is_not_rejected(address):
    # A missing local route returns ICMP port unreachable to the connected
    # socket. Silence is normal for ICE without credentials. Verify actual
    # media in a separate two-client call.
    request = struct.pack("!HHI12s", 1, 0, 0x2112A442, secrets.token_bytes(12))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        client.settimeout(1)
        client.bind((address, 0))
        client.connect((address, 57885))
        client.send(request)
        try:
            client.recv(512)
        except TimeoutError:
            pass
