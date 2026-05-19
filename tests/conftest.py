"""Shared pytest fixtures for necmesmailer test suite."""

from __future__ import annotations

import pytest


@pytest.fixture
def pennylane_test_token() -> str:
    """Distinct token string for token-never-leaks regression tests (T-05-01-01, T-05-02-03).

    Used by every Pennylane test that asserts the token does NOT appear in
    __repr__ / __str__ / error messages / stdout / stderr. Distinct enough that
    a grep across the source tree returns ZERO matches outside the test files.
    """
    return "pnly-test-token-DO-NOT-LEAK"


@pytest.fixture
def mailbox_with_pennylane():
    """Per-mailbox MailboxConfig with Pennylane env-source enabled."""
    from necmesmailer.config import MailboxConfig

    return MailboxConfig(
        name="boite1",
        email="alice@gmail.com",
        password_source="env",
        pennylane_token_source="env",
    )
