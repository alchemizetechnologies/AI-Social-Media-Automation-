"""Shared isolation for process-local security controls in offline tests."""
import pytest

from rate_limiting import limiter


@pytest.fixture(autouse=True)
def reset_process_local_rate_limits():
    limiter.reset()
    yield
    limiter.reset()
