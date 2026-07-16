from __future__ import annotations

import ast
from pathlib import Path


PACKAGE_ROOT = Path(__file__).parents[1] / "src" / "shared_context"


def _forbidden_imports(root: Path, forbidden: str) -> list[str]:
    violations: list[str] = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == forbidden or alias.name.startswith(
                        forbidden + "."
                    ):
                        violations.append(f"{path.name}:{node.lineno}:{alias.name}")
            elif isinstance(node, ast.ImportFrom):
                module = str(node.module or "")
                absolute_forbidden = f"shared_context.{forbidden}"
                if (
                    module == absolute_forbidden
                    or module.startswith(absolute_forbidden + ".")
                    or (
                        node.level >= 2
                        and (
                            module == forbidden
                            or module.startswith(forbidden + ".")
                        )
                    )
                ):
                    violations.append(f"{path.name}:{node.lineno}:{module}")
    return violations


def test_central_and_plugin_implementations_are_deployment_independent() -> None:
    assert _forbidden_imports(PACKAGE_ROOT / "central", "plugin") == []
    assert _forbidden_imports(PACKAGE_ROOT / "plugin", "central") == []
    assert _forbidden_imports(PACKAGE_ROOT / "contracts", "plugin") == []
    assert _forbidden_imports(PACKAGE_ROOT / "contracts", "central") == []
    assert _forbidden_imports(PACKAGE_ROOT / "mcp", "central") == []
