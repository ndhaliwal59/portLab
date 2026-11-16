"""Harness-owned, secret-free subprocess template for one ranking batch."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 3:
        raise ValueError("ranking worker requires context, batch, and output files")
    context_path, batch_path, output_path = map(Path, argv)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from harness.discovery import _score_packet

    context = json.loads(context_path.read_text())
    batch = json.loads(batch_path.read_text())
    results = []
    for item in batch:
        unit = (item["kind"], [context["members"][key] for key in item["members"]], item["label"])
        results.append({"position": item["position"], "packet": _score_packet(unit, context)})
    output_path.write_text(json.dumps(results))
    print(f"pid={os.getpid()} completed={len(results)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
