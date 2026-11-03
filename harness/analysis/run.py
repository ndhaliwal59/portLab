import json
from pathlib import Path
from .apimap import api
from .graph import imports, port_order, sources
from .stubs import rust_stub
from .testmap import test_map
from ..runtime import ROOT, assert_upstream, dump


def analyze(root: Path = ROOT):
    assert_upstream(root)
    modules = sources(root / "upstream/netaddr")
    graph = {name: imports(name, path, set(modules)) for name, path in modules.items()}
    apis = {name: {"path": str(path.relative_to(root / "upstream")), "entries": api(path)} for name, path in modules.items()}
    coverage_path = root / "runs/baseline/coverage.json"
    coverage = json.loads(coverage_path.read_text()) if coverage_path.exists() else {"files": {}}
    summaries = {p: data["summary"] for p, data in sorted(coverage["files"].items()) if "/tests/" not in p}
    order = port_order(graph)
    for unit in order:
        unit["coverage"] = {n: summaries.get(apis[n]["path"], {}).get("percent_covered", 0) for n in unit["modules"]}
    output = root / "docs/analysis"
    strategy_units = [u for u in order if all(n.startswith("netaddr.strategy") for n in u["modules"])]
    ranked, remaining = [], list(strategy_units)
    while remaining:
        waiting = {n for u in remaining for n in u["modules"]}
        ready = [u for u in remaining if not waiting.intersection(u["dependencies"])]
        selected = sorted(ready, key=lambda u: (-min(u["coverage"].values()), u["modules"]))[0]
        ranked.append(selected)
        remaining.remove(selected)
    artifacts = {"import_graph": graph, "port_order": order, "api_map": apis,
                 "testmap": test_map(root / "upstream/netaddr", modules, graph), "coverage": summaries,
                 "proof_candidates": {"selection": [u["modules"] for u in ranked[:3]], "ranking": ranked,
                                      "policy": "strategy units, dependencies first, then coverage; core exception classes stay Python"}}
    extra_coverage = root / "runs/characterization/coverage.json"
    if extra_coverage.exists():
        for filename, data in json.loads(extra_coverage.read_text())["files"].items():
            normalized = filename.removeprefix("work/")
            names = [name for name, entry in apis.items() if entry["path"] == normalized]
            for contexts in data.get("contexts", {}).values():
                for context in contexts:
                    test = context.split("::")[0]
                    if test.startswith("tests/characterization/"):
                        entry = artifacts["testmap"].setdefault(test, {"direct": [], "modules": [], "uncertain": False, "source": "coverage contexts"})
                        entry["modules"] = sorted(set(entry["modules"]) | set(names))
    for name, data in artifacts.items():
        dump(output / f"{name}.json", data)
    for name, entry in apis.items():
        path = output / "stubs" / (name.replace(".", "/") + ".rs")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rust_stub(entry["entries"]))
    return {"modules": len(modules), "units": len(order), "cycles": [u["modules"] for u in order if u["cycle"]],
            "artifacts": str(output.relative_to(root))}
