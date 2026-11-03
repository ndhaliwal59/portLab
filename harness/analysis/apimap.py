"""Conservative syntax-derived API descriptions; never imports target code."""
import ast


def api(path):
    tree = ast.parse(path.read_text())
    entries = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and not node.name.startswith("_"):
            entry = {"name": node.name, "line": node.lineno,
                     "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                     "doc": ast.get_docstring(node) or ""}
            if isinstance(node, ast.ClassDef):
                entry["bases"] = [ast.unparse(b) for b in node.bases]
                entry["methods"] = [{"name": n.name, "signature": ast.unparse(n.args)} for n in node.body if isinstance(n, ast.FunctionDef)]
            else:
                entry["signature"] = ast.unparse(node.args)
                entry["raises"] = sorted({ast.unparse(n.exc) for n in ast.walk(node) if isinstance(n, ast.Raise) and n.exc})
                entry["inference"] = "static only; called code may raise additional exceptions"
            entries.append(entry)
        elif isinstance(node, ast.Assign):
            for name in node.targets:
                if isinstance(name, ast.Name) and not name.id.startswith("_"):
                    entries.append({"name": name.id, "kind": "constant", "line": node.lineno,
                                    "expression": ast.unparse(node.value)})
        elif isinstance(node, ast.ImportFrom):
            for name in node.names:
                public = name.asname or name.name
                if not public.startswith("_"):
                    entries.append({"name": public, "kind": "reexport", "from": node.module, "line": node.lineno})
    return entries
