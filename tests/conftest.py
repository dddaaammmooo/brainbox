"""Shared pytest configuration."""

import pytest

# Give the helper module the same detailed assertion messages as the tests themselves.
pytest.register_assert_rewrite("device_contract")
