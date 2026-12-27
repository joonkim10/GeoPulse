"""Regression coverage for production environment leakage into unit tests."""

import os


# Capture these at module import time. This verifies conftest ran before test
# collection, rather than merely checking a fixture applied after imports.
_COLLECTED_ENV = {
    "GEOPULSE_BACKEND_API_ONLY": os.environ.get("GEOPULSE_BACKEND_API_ONLY"),
    "GEOPULSE_ADMIN_AUTH_REQUIRED": os.environ.get("GEOPULSE_ADMIN_AUTH_REQUIRED"),
    "GEOPULSE_LOCAL_LLM_BASE_URL": os.environ.get("GEOPULSE_LOCAL_LLM_BASE_URL"),
    "GEOPULSE_STOCK_LOCAL_LLM": os.environ.get("GEOPULSE_STOCK_LOCAL_LLM"),
    "GEOPULSE_LOCAL_LLM_GPU_MANAGEMENT": os.environ.get(
        "GEOPULSE_LOCAL_LLM_GPU_MANAGEMENT"
    ),
    "GEOPULSE_LOCAL_LLM_API_KEY": os.environ.get("GEOPULSE_LOCAL_LLM_API_KEY"),
    "OPENAI_API_KEY": os.environ.get("OPENAI_API_KEY"),
    "XAI_API_KEY": os.environ.get("XAI_API_KEY"),
}


def test_runpod_environment_is_isolated_before_test_collection():
    assert _COLLECTED_ENV == {
        "GEOPULSE_BACKEND_API_ONLY": "0",
        "GEOPULSE_ADMIN_AUTH_REQUIRED": "0",
        "GEOPULSE_LOCAL_LLM_BASE_URL": "",
        "GEOPULSE_STOCK_LOCAL_LLM": "0",
        "GEOPULSE_LOCAL_LLM_GPU_MANAGEMENT": "0",
        "GEOPULSE_LOCAL_LLM_API_KEY": "",
        "OPENAI_API_KEY": "",
        "XAI_API_KEY": "",
    }
