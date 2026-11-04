"""Real compiler and test execution under the same OS restrictions as workers."""
from harness.runtime import ROOT
from harness.sandbox import Checks, MacSandbox


def test_sandboxed_check_clippy_build_and_mapped_tests():
    sandbox = MacSandbox(ROOT, [ROOT / p for p in ["rust", "work", "tests", "harness", "upstream", "pyproject.toml", "rust-toolchain.toml"]],
                         [], ROOT / "runs/sandbox-integration")
    sandbox.preflight()
    checks = Checks(ROOT, sandbox, ["work/netaddr/tests/strategy/test_ipv4_strategy.py"])
    for command in ("check", "clippy", "build", "mapped_tests"):
        result = checks.run(command)
        assert result["returncode"] == 0, (command, result["output"])
    extra = {"PYTHONPATH": f"{ROOT / 'work'}:{ROOT}", "PORTLAB_WORK": str(ROOT / "work")}
    argv = [str(ROOT / ".venv/bin/python"), "-m", "pytest", "-p", "hypothesis.extra.pytestplugin", "--import-mode=importlib",
            "-q", "tests/differential", "tests/characterization", "work", "--doctest-modules", "--doctest-glob=*.rst",
            "--ignore=work/netaddr/_orig", "-o", f"cache_dir={sandbox.scratch / 'pytest_cache'}"]
    result = sandbox.run(argv, extra_env=extra, log=sandbox.scratch / "regression.log")
    assert result.returncode == 0, result.output
