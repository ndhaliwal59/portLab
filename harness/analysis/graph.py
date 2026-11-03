"""Static dependencies and strongly connected, dependency-first units."""
import ast
import importlib.util
from pathlib import Path


def sources(package: Path) -> dict[str, Path]:
    return {".".join((package.name, *p.relative_to(package).with_suffix("").parts)).removesuffix(".__init__"): p
            for p in sorted(package.rglob("*.py")) if not {"tests", "_orig", "__pycache__"}.intersection(p.relative_to(package).parts)}


def imports(module: str, path: Path, known: set[str]) -> list[str]:
    dependencies = set()
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            dependencies.update(n.name for n in node.names if n.name in known)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                base = importlib.util.resolve_name("." * node.level + base, package)
            for alias in node.names:
                target = base + "." + alias.name
                if target in known:
                    dependencies.add(target)
                elif base in known:
                    dependencies.add(base)
    return sorted(dependencies - {module})


def port_order(graph: dict[str, list[str]]) -> list[dict]:
    index, stack, active, indices, low, components = 0, [], set(), {}, {}, []

    def visit(node):
        nonlocal index
        indices[node] = low[node] = index
        index += 1
        stack.append(node)
        active.add(node)
        for dep in graph[node]:
            if dep not in indices:
                visit(dep)
                low[node] = min(low[node], low[dep])
            elif dep in active:
                low[node] = min(low[node], indices[dep])
        if low[node] == indices[node]:
            unit = []
            while True:
                member = stack.pop()
                active.remove(member)
                unit.append(member)
                if member == node:
                    break
            components.append(sorted(unit))

    for node in sorted(graph):
        if node not in indices:
            visit(node)
    return [{"modules": unit, "cycle": len(unit) > 1,
             "dependencies": sorted({d for n in unit for d in graph[n]} - set(unit))}
            for unit in components]
