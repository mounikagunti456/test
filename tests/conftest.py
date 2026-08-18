import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest  # noqa: E402

from cua.evidence import EvidenceRecorder  # noqa: E402
from cua.guardrails import Guardrails, Policy  # noqa: E402


@pytest.fixture
def policy() -> Policy:
    return Policy.load(ROOT / "config" / "policy.json")


@pytest.fixture
def guardrails(policy) -> Guardrails:
    return Guardrails(policy)


@pytest.fixture
def evidence(guardrails, tmp_path) -> EvidenceRecorder:
    return EvidenceRecorder("test", guardrails, root=tmp_path)
