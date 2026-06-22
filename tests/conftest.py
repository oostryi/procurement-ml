"""Shared pytest helpers — loads Stage 0 JSON fixtures for offline testing."""
import json
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def tender_active():
    return load_fixture("tender_active.json")


@pytest.fixture
def tender_signed_with_funders():
    return load_fixture("tender_signed_with_funders.json")


@pytest.fixture
def monitoring_addressed():
    return load_fixture("monitoring_addressed.json")


@pytest.fixture
def monitoring_declined():
    return load_fixture("monitoring_declined.json")
