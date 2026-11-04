from pathlib import Path
import tomllib


def load_config(path: Path | None = None) -> dict:
    config = tomllib.loads((path or Path(__file__).with_name("config.toml")).read_text())
    for role, model in config["models"].items():
        if model not in config["pricing"]:
            raise ValueError(f"missing pricing for {role}: {model}")
    for name, value in config["limits"].items():
        if not isinstance(value, (int, float)) or value <= 0:
            raise ValueError(f"invalid limit: {name}")
    return config
