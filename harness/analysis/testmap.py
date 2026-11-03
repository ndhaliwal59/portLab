"""Map test files conservatively through imports and transitive dependencies."""
import ast
from .graph import imports


def test_map(package, modules, graph):
    result = {}
    for path in sorted((package / "tests").rglob("test*.py")):
        module = ".".join((package.name, *path.relative_to(package).with_suffix("").parts))
        direct = imports(module, path, set(modules))
        seen, pending = set(), list(direct)
        while pending:
            item = pending.pop()
            if item not in seen:
                seen.add(item)
                pending.extend(graph.get(item, []))
        dynamic = any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in {"__import__", "eval", "exec"}
                      for n in ast.walk(ast.parse(path.read_text())))
        result[str(path.relative_to(package.parent))] = {"direct": direct, "modules": sorted(seen),
                                                       "uncertain": dynamic or not direct}
    return result
