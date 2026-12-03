import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def example_config_path() -> Path:
    return ROOT / "config" / "prism.example.yaml"


@pytest.fixture
def redis_url() -> str:
    url = os.environ.get("PRISM_TEST_REDIS_URL")
    if url is None:
        pytest.skip("Set PRISM_TEST_REDIS_URL to run the Redis integration tests.")
    return url
