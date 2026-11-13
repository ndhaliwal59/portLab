from pathlib import Path
import tomllib


DEFAULTS = {"samples": 9, "sample_seconds": .015, "max_rounds": 3,
            "min_speedup": 1.03, "max_case_slowdown": 1.10}


def load_config(path: Path | None = None) -> dict:
    config = tomllib.loads((path or Path(__file__).with_name("config.toml")).read_text())
    config["models"].setdefault("performance", config["models"]["porter"])
    config["performance"] = {**DEFAULTS, **config.get("performance", {})}
    if config.get("api", {}).get("thinking", "disabled") not in ("enabled", "disabled"):
        raise ValueError("invalid API thinking mode")
    for role, model in config["models"].items():
        if model not in config["pricing"]:
            raise ValueError(f"missing pricing for {role}: {model}")
    for name, value in config["limits"].items():
        if not isinstance(value, (int, float)) or value <= 0:
            raise ValueError(f"invalid limit: {name}")
    perf = config["performance"]
    if (not isinstance(perf["samples"], int) or perf["samples"] < 5 or
            not isinstance(perf["max_rounds"], int) or perf["max_rounds"] < 1 or
            not .001 <= perf["sample_seconds"] <= 1 or
            perf["min_speedup"] <= 1 or perf["max_case_slowdown"] <= 1):
        raise ValueError("invalid performance measurement or gate policy")
    return config
