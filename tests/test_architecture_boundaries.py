"""Protect dependency directions that have caused production ownership leaks."""

import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
FORBIDDEN = {
    "api": {"local_workbench"},
    "investigation": {"agents", "api", "product", "executor"},
    "product": {"executor"},
    "semantic": {"knowledge", "superagent"},
}


def import_targets(tree, package):
    """Find regular imports, including function-local imports and literal dynamic imports."""
    module_aliases = {"importlib"}
    function_aliases = {"__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "importlib":
                    module_aliases.add(alias.asname or alias.name)
                yield node, alias.name
        if isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                if base == "importlib" and alias.name == "import_module":
                    function_aliases.add(alias.asname or alias.name)
                yield node, f"{base}.{alias.name}"

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        importer = (isinstance(func, ast.Name) and func.id in function_aliases
                    or isinstance(func, ast.Attribute) and func.attr == "import_module"
                    and isinstance(func.value, ast.Name) and func.value.id in module_aliases)
        arg = node.args[0]
        if importer and isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            if arg.value.startswith(".") and len(node.args) > 1:
                context = node.args[1]
                if isinstance(context, ast.Constant) and isinstance(context.value, str):
                    yield node, resolve_name(arg.value, context.value)
                elif isinstance(context, ast.Name) and context.id == "__package__":
                    yield node, resolve_name(arg.value, package)
            else:
                yield node, arg.value


@pytest.mark.parametrize("consumer", FORBIDDEN)
def test_business_dependency_direction(consumer):
    violations = []
    for file in sorted((SRC / "forgeflow" / consumer).rglob("*.py")):
        relative = file.relative_to(SRC)
        package = ".".join(relative.parent.parts)
        tree = ast.parse(file.read_text(encoding="utf-8"), filename=str(relative))
        for node, target in import_targets(tree, package):
            # Installed continuation workbenches can still import their old public entry.
            if (relative.as_posix() == "forgeflow/investigation/runtime.py"
                    and isinstance(node, ast.ImportFrom)
                    and node.module == "forgeflow.api.continuation_workbench"):
                continue
            parts = target.split(".")
            if len(parts) > 1 and parts[0] == "forgeflow" and parts[1] in FORBIDDEN[consumer]:
                violations.append(f"{relative}:{node.lineno} imports {target}")
    assert not violations, "\n" + "\n".join(violations)
