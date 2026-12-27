"""Keep production RunPod settings out of the unit-test process.

Pytest loads this file before collecting test modules, which matters for
application modules such as ``admin_server`` that read environment variables
while they are imported.
"""

from __future__ import annotations

import os

import pytest


# These defaults describe an offline, non-GPU unit-test process. Individual
# tests can opt into a behavior with monkeypatch or patch.dict and get the
# isolated defaults back when they finish.
UNIT_TEST_ENV = {
    "GEOPULSE_BACKEND_API_ONLY": "0",
    "GEOPULSE_ADMIN_AUTH_REQUIRED": "0",
    "GEOPULSE_LOCAL_LLM_BASE_URL": "",
    "GEOPULSE_STOCK_LOCAL_LLM": "0",
    "GEOPULSE_LOCAL_LLM_GPU_MANAGEMENT": "0",
    "GEOPULSE_LOCAL_LLM_API_KEY": "",
    # Prevent accidental real service calls if a test forgets to patch a
    # client. Tests that exercise provider selection set their own fake keys.
    "OPENAI_API_KEY": "",
    "XAI_API_KEY": "",
    "GEONAMES_USERNAME": "",
}

# Retain the exact process environment so pytest can restore it on completion.
# Set the baseline now, before test modules are imported during collection.
_ORIGINAL_ENV = {key: os.environ.get(key) for key in UNIT_TEST_ENV}
os.environ.update(UNIT_TEST_ENV)


@pytest.fixture(autouse=True)
def isolate_unit_test_environment(monkeypatch):
    """Reapply safe defaults per test; pytest restores test-local mutations."""
    for key, value in UNIT_TEST_ENV.items():
        monkeypatch.setenv(key, value)


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    """Restore values in the pytest process after the suite has completed."""
    for key, value in _ORIGINAL_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
