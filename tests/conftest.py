"""Shared pytest fixtures, and the network guard (S4-11).

The network guard: tests never leave the machine. Every name lookup and every TCP connect to an
address that is not loopback raises `NetworkBlocked`, from import time on, so a test that would
reach OpenRouter, HuggingFace or any other host fails instead. Code under test may catch the
error (a retry loop, a fallback), so every blocked attempt is also recorded, and the session
fails at the end when there was one. Loopback, Unix sockets and subprocess pipes still work.
"""

import ipaddress
import socket

import pytest

BLOCKED: list[str] = []
LOCAL_NAMES = {"localhost", "localhost.localdomain"}


class NetworkBlocked(RuntimeError):
    """A test tried to reach a host other than this machine."""


def is_local(host) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode()
    if host in LOCAL_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


def check(host, what: str) -> None:
    if not is_local(host):
        BLOCKED.append(f"{what} {host!r}")
        raise NetworkBlocked(f"tests make no network calls: {what} {host!r} was blocked")


_getaddrinfo = socket.getaddrinfo
_connect = socket.socket.connect
_connect_ex = socket.socket.connect_ex


def guarded_getaddrinfo(host, *args, **kwargs):
    check(host, "name lookup")
    return _getaddrinfo(host, *args, **kwargs)


def guarded_connect(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6):
        check(address[0], "connect to")
    return _connect(self, address)


def guarded_connect_ex(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6):
        check(address[0], "connect to")
    return _connect_ex(self, address)


socket.getaddrinfo = guarded_getaddrinfo
socket.socket.connect = guarded_connect
socket.socket.connect_ex = guarded_connect_ex


def pytest_sessionfinish(session, exitstatus):
    if BLOCKED:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter):
    if BLOCKED:
        terminalreporter.section("network calls blocked (tests must make none)", red=True)
        for attempt in sorted(set(BLOCKED)):
            terminalreporter.line(attempt)


@pytest.fixture
def anyio_backend():
    """Async tests (`@pytest.mark.anyio`) run on asyncio only, as the service does (S4-04)."""
    return "asyncio"
