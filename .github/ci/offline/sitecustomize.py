"""Refuse outbound network connections in CI test runs.

Loaded automatically when this directory is on PYTHONPATH. It also applies to
Python subprocesses that inherit the environment. Loopback stays allowed for
tests that start local servers. Anything else raises OSError, so a test that
tries to reach a real provider, webhook or package index fails loudly instead
of sending traffic.
"""

import socket

_ALLOWED_HOSTS = {"127.0.0.1", "::1", "localhost"}
_connect = socket.socket.connect
_connect_ex = socket.socket.connect_ex


def _check(sock, address):
    if sock.family in (socket.AF_INET, socket.AF_INET6):
        host = address[0] if isinstance(address, tuple) and address else address
        if host not in _ALLOWED_HOSTS:
            raise OSError(f"network access is disabled in CI tests: {host!r}")


def _guarded_connect(self, address):
    _check(self, address)
    return _connect(self, address)


def _guarded_connect_ex(self, address):
    _check(self, address)
    return _connect_ex(self, address)


socket.socket.connect = _guarded_connect
socket.socket.connect_ex = _guarded_connect_ex
