from pathlib import Path
import tomllib


DEFAULTS = {"samples": 9, "sample_seconds": .015, "max_rounds": 3,
            "min_speedup": 1.03, "max_case_slowdown": 1.10}
FLASH_MODEL = "deepseek-flash"
DEEPSEEK_ENDPOINT = "https://api.deepseek.com/anthropic"


def require_flash_model(model, role="request"):
    if model != FLASH_MODEL:
        raise ValueError(f"{role} must use {FLASH_MODEL}; received {model!r}")


def deepseek_endpoint(value=None):
    if value not in (None, DEEPSEEK_ENDPOINT, DEEPSEEK_ENDPOINT + "/"):
        raise ValueError(f"DeepSeek API base_url must be {DEEPSEEK_ENDPOINT}")
    return DEEPSEEK_ENDPOINT


def load_config(path: Path | None = None) -> dict:
    config = tomllib.loads((path or Path(__file__).with_name("config.toml")).read_text())
    cumulative = config.setdefault("cumulative", {})
    for key, default in (("repair_attempts", 2), ("review_repair_attempts", 2)):
        value = cumulative.setdefault(key, default)
        if type(value) is not int or value < 0:
            raise ValueError(f"invalid cumulative limit: {key}")
    if set(cumulative) - {"repair_attempts", "review_repair_attempts"}:
        raise ValueError("unknown cumulative configuration key")
    models = config.get("models", {})
    api = config.setdefault("api", {})
    if set(api) - {'base_url', 'thinking', 'timeout_restarts'}:
        raise ValueError('unknown API configuration key; credentials belong in the controller environment')
    api["base_url"] = deepseek_endpoint(api.get("base_url"))
    timeout_restarts = api.setdefault("timeout_restarts", 2)
    if type(timeout_restarts) is not int or not 0 <= timeout_restarts <= 5:
        raise ValueError("api.timeout_restarts must be an integer between 0 and 5")
    config["performance"] = {**DEFAULTS, **config.get("performance", {})}
    config["policy_warnings"] = [
        "Cumulative repair budgets use [cumulative].repair_attempts and review_repair_attempts; "
        "legacy limits.fix_rounds, cumulative_repair_attempts and review_fix_rounds do not govern cumulative runs."]
    if config.get("api", {}).get("thinking", "disabled") not in ("enabled", "disabled"):
        raise ValueError("invalid API thinking mode")
    for role in dict.fromkeys(("porter", "fixer", "reviewer", "performance", *models)):
        model = models.get(role)
        require_flash_model(model, role)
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
