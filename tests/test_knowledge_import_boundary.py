"""Reading knowledge scope must not initialize the worker and dispatcher runtime."""
import subprocess
import sys
from pathlib import Path


def test_knowledge_storage_loads_without_the_superagent_runtime():
    # Pytest imports both sides during collection; only a fresh interpreter
    # exercises the actual import graph a standalone knowledge reader sees.
    source_root = Path(__file__).resolve().parents[1] / "src"
    subprocess.run(
        [sys.executable, "-c", """
import sys
from forgeflow.knowledge import catalog, documents_catalog, scope, semantic_answer

assert "forgeflow.control.store" in sys.modules
assert "forgeflow.superagent" not in sys.modules
"""],
        cwd=source_root,
        check=True,
    )
