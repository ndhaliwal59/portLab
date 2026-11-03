"""Command line entry point: python -m harness.cli."""
import argparse
import json

from .runtime import baseline


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["baseline", "analyze"])
    args = parser.parse_args()
    if args.command == "baseline":
        result = baseline()
        print(json.dumps(result, indent=2))
        return int(result["command"]["returncode"] != 0)
    if args.command == "analyze":
        from .analysis.run import analyze
        print(json.dumps(analyze(), indent=2))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
