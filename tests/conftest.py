"""Shared pytest fixtures."""

import pytest


@pytest.fixture
def anyio_backend():
    """Async tests (`@pytest.mark.anyio`) run on asyncio only, as the service does (S4-04)."""
    return "asyncio"
