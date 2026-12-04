from pathlib import Path

import pytest

from agents.state import Workspace

SAMPLE = Path(__file__).resolve().parents[1] / "samples" / "FICTIONAL_payment_hardship_policy.md"


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for name in ("LCG_HOME", "LCG_STATE_DIR", "LCG_FAKE_SCENARIO", "LLM_MODEL", "LLM_EFFORT", "LLM_FALLBACKS"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def workspace(tmp_path):
    return Workspace.default(home=tmp_path)
