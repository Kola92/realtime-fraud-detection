"""Labels must never reach the scoring path (ADR-002, ADR-012 D2)."""

import ast
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from fraudsvc.producer.truth import Scenario, TruthRecord, TruthStore, group_id_for

SRC = Path(__file__).resolve().parents[1] / "src" / "fraudsvc"
GUARDED = ("core", "scorer", "api")  # packages that must stay blind to labels


def imports_truth(source: str) -> bool:
    """True if the module source imports fraudsvc.producer.truth in any spelling."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            if any(alias.name.startswith("fraudsvc.producer.truth") for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module.endswith("producer.truth"):
                return True
            if module.endswith("producer") and any(a.name == "truth" for a in node.names):
                return True
    return False


@pytest.mark.parametrize(
    "source",
    [
        "import fraudsvc.producer.truth",
        "import fraudsvc.producer.truth as t",
        "from fraudsvc.producer.truth import TruthStore",
        "from fraudsvc.producer import truth",
        "from ..producer.truth import TruthRecord",
        "from ..producer import truth",
        "def f():\n    from fraudsvc.producer.truth import Scenario\n",
    ],
)
def test_checker_catches_every_spelling(source):
    assert imports_truth(source)


@pytest.mark.parametrize(
    "source",
    [
        "import fraudsvc.producer.traffic",
        "from fraudsvc.core.models import TransactionEvent",
        "from fraudsvc.producer import population",
        "truth = 1",
    ],
)
def test_checker_ignores_other_imports(source):
    assert not imports_truth(source)


def test_guarded_packages_never_import_truth_directly():
    offenders = [
        str(path.relative_to(SRC))
        for package in GUARDED
        for path in sorted((SRC / package).rglob("*.py"))
        if imports_truth(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_guarded_packages_never_load_truth_transitively():
    script = (
        "import importlib, pkgutil, sys\n"
        "import fraudsvc\n"
        f"for name in {GUARDED!r}:\n"
        "    package = importlib.import_module('fraudsvc.' + name)\n"
        "    for info in pkgutil.walk_packages(package.__path__, package.__name__ + '.'):\n"
        "        importlib.import_module(info.name)\n"
        "print('fraudsvc.producer.truth' in sys.modules)\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", script], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "False"


def test_truth_record_rejects_inconsistent_labels():
    gid = group_id_for(Scenario.CARD_TESTING, "acc_000001")
    TruthRecord(is_fraud=True, scenario=Scenario.CARD_TESTING, is_twin=False, group_id=gid)
    with pytest.raises(ValueError):
        TruthRecord(is_fraud=False, scenario=Scenario.CARD_TESTING, is_twin=True, group_id=gid)
    with pytest.raises(ValueError):
        TruthRecord(is_fraud=True, scenario=Scenario.RENT_PAYMENT, is_twin=False, group_id=gid)


def test_truth_store_is_read_only():
    key = uuid4()
    record = TruthRecord(True, Scenario.CARD_TESTING, False, "card_testing:acc_000001")
    store = TruthStore({key: record})
    assert store[key] is record and len(store) == 1 and store.get(uuid4()) is None
    with pytest.raises(TypeError):
        store[key] = record  # type: ignore[index]
