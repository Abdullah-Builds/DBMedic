import os

import pytest


@pytest.fixture(autouse=True)
def isolate_local_configuration(monkeypatch, tmp_path):
    """Keep a developer's .env and recorded incidents out of unit tests."""
    for name in list(os.environ):
        if name.startswith("DBMEDIC_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("FAULT_INJECTION_RECORD", str(tmp_path / "absent.jsonl"))
