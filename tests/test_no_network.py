"""The network guard of conftest.py (S4-11): an outside address is blocked, loopback is not."""

import socket

import conftest
import httpx
import pytest


@pytest.fixture
def blocked_log(monkeypatch):
    """These tests block on purpose, so their attempts must not fail the session."""
    log: list[str] = []
    monkeypatch.setattr(conftest, "BLOCKED", log)
    return log


@pytest.mark.parametrize("host", ["192.0.2.1", "2001:db8::1"])  # documentation-only addresses
def test_a_connect_to_an_outside_address_is_blocked_and_recorded(host, blocked_log):
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        with pytest.raises(conftest.NetworkBlocked):
            sock.connect((host, 443))
    assert blocked_log == [f"connect to {host!r}"]


def test_a_name_lookup_is_blocked(blocked_log):
    with pytest.raises(conftest.NetworkBlocked):
        socket.getaddrinfo("openrouter.ai", 443)
    assert blocked_log == ["name lookup 'openrouter.ai'"]


def test_an_http_client_cannot_reach_the_model_provider(blocked_log):
    """Even when the client turns the error into its own, the attempt is recorded."""
    with pytest.raises((conftest.NetworkBlocked, httpx.HTTPError)):
        httpx.get("https://openrouter.ai/api/v1/models", timeout=1)
    assert blocked_log


def test_loopback_still_works(blocked_log):
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=1):
            pass
    assert blocked_log == []
