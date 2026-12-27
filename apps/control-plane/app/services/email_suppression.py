"""Recipient policy shared by SMTP delivery and Listmonk sync."""

from collections.abc import Sequence
from fnmatch import fnmatchcase

_TEST_EMAIL_PATTERNS = (
    "smoke-test-*@*",
    "*.invalid",
)


def is_suppressed_test_email(email: str, extra_patterns: Sequence[str] = ()) -> bool:
    """Match built-in and deployment-specific test recipients."""
    email = email.strip().lower()
    return any(fnmatchcase(email, pattern) for pattern in _TEST_EMAIL_PATTERNS) or any(
        fnmatchcase(email, pattern.strip().lower()) for pattern in extra_patterns
    )
