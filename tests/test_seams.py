"""D112: Keep the package's layer boundaries and size limits explicit."""

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "skillm"

FORBIDDEN_BY_LAYER = {
    "core": {"backend", "commands", "dashboard", "app"},
    "backend": {"commands", "dashboard", "app"},
    "dashboard": {"commands", "app"},
}


def _imports(path: Path) -> list[tuple[int, str]]:
    imports = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            imports.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level:
            package_parts = ("skillm", *path.relative_to(PACKAGE).parent.parts)
            base_parts = package_parts[: len(package_parts) - node.level + 1]
            if node.module:
                base_parts = (*base_parts, *node.module.split("."))
            module = ".".join(base_parts)
            imports.append((node.lineno, module))
            if not node.module:
                imports.extend(
                    (node.lineno, f"{module}.{alias.name}") for alias in node.names
                )
        elif isinstance(node, ast.ImportFrom) and node.module == "skillm":
            imports.extend(
                (node.lineno, f"skillm.{alias.name}") for alias in node.names
            )
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append((node.lineno, node.module))
    return imports


def _module_scope_nodes(tree: ast.Module) -> list[ast.AST]:
    pending: list[ast.AST] = list(reversed(tree.body))
    visited: list[ast.AST] = []
    while pending:
        node = pending.pop()
        visited.append(node)
        children: list[ast.AST]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            children = [*node.decorator_list, node.args]
            if node.returns is not None:
                children.append(node.returns)
        elif isinstance(node, ast.Lambda):
            children = [node.args]
        else:
            children = list(ast.iter_child_nodes(node))
        pending.extend(reversed(children))
    return visited


def _dotted_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        if prefix is not None:
            return f"{prefix}.{node.attr}"
    return None


def _record_module_import(alias: ast.alias, module_aliases: dict[str, str]) -> None:
    if alias.name == "importlib":
        module_aliases[alias.asname or "importlib"] = "importlib"
    elif alias.name.startswith("importlib.metadata"):
        bound = alias.asname or alias.name.split(".", maxsplit=1)[0]
        module_aliases[bound] = alias.name if alias.asname else "importlib"


def _record_from_import(
    node: ast.ImportFrom,
    module_aliases: dict[str, str],
    function_aliases: dict[str, str],
) -> None:
    if node.module == "importlib":
        for alias in node.names:
            if alias.name == "metadata":
                module_aliases[alias.asname or alias.name] = "importlib.metadata"
    elif node.module == "importlib.metadata":
        function_aliases.update(
            (alias.asname or alias.name, f"importlib.metadata.{alias.name}")
            for alias in node.names
        )


def _module_metadata_aliases(
    nodes: list[ast.AST],
) -> tuple[dict[str, str], dict[str, str]]:
    module_aliases: dict[str, str] = {}
    function_aliases: dict[str, str] = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                _record_module_import(alias, module_aliases)
        elif isinstance(node, ast.ImportFrom):
            _record_from_import(node, module_aliases, function_aliases)
    return module_aliases, function_aliases


def _metadata_call_target(
    target: str,
    module_aliases: dict[str, str],
    function_aliases: dict[str, str],
) -> str | None:
    if target in function_aliases:
        return function_aliases[target]
    head, _, tail = target.partition(".")
    resolved = module_aliases.get(head, head)
    if tail:
        resolved = f"{resolved}.{tail}"
    return resolved if resolved.startswith("importlib.metadata.") else None


def _module_metadata_calls(tree: ast.Module) -> list[tuple[int, str]]:
    nodes = _module_scope_nodes(tree)
    module_aliases, function_aliases = _module_metadata_aliases(nodes)
    calls = []
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        target = _dotted_name(node.func)
        if target is None:
            continue
        resolved = _metadata_call_target(target, module_aliases, function_aliases)
        if resolved is not None:
            calls.append((node.lineno, resolved))
    return calls


@pytest.mark.parametrize("layer", FORBIDDEN_BY_LAYER)
def test_import_layers(layer: str) -> None:
    """D112: Lower layers and the dashboard do not import upward into the CLI."""
    forbidden = FORBIDDEN_BY_LAYER[layer]
    for path in (PACKAGE / layer).rglob("*.py"):
        for line, name in _imports(path):
            parts = name.split(".")
            if len(parts) > 1 and parts[0] == "skillm":
                assert parts[1] not in forbidden, f"{path}:{line} imports {name}"


def test_package_modules_and_functions_stay_within_size_limits() -> None:
    """D112: Package modules stay under 800 lines and functions under 100."""
    for path in PACKAGE.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        lines = source.splitlines()
        assert len(lines) <= 800, f"{path.relative_to(PACKAGE)} has {len(lines)} lines"
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                start = min(
                    (item.lineno for item in node.decorator_list), default=node.lineno
                )
                size = (node.end_lineno or start) - start + 1
                assert size <= 100, (
                    f"{path.relative_to(PACKAGE)}:{node.name} has {size} lines"
                )


def test_no_module_level_importlib_metadata_call() -> None:
    """R30: Package metadata lookups happen only after the command is invoked."""
    for path in PACKAGE.rglob("*.py"):
        calls = _module_metadata_calls(ast.parse(path.read_text(encoding="utf-8")))
        assert not calls, (
            f"{path.relative_to(PACKAGE)} calls importlib.metadata at module level: {calls}"
        )


def test_rich_is_not_imported_in_product_code() -> None:
    """R30a: Rich stays installed but is not imported by product code yet."""
    for path in PACKAGE.rglob("*.py"):
        for line, name in _imports(path):
            assert name.split(".")[0] != "rich", f"{path}:{line} imports Rich"
