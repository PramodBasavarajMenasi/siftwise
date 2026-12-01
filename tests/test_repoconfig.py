from pathlib import Path

import pytest

from siftwise.cli.repoconfig import (
    RepoConfig,
    RepoConfigError,
    load_repo_config,
    loads_repo_config,
    parse_repo_config,
    read_go_module,
)
from siftwise.core.selector import DependsRule

KUBO_CONFIG = """
always_run = ["test/cli/smoke/**"]
generated = ["build/reports/**", "**/*.trace"]

[[depends]]
tests = "test/cli/**"
on = ["**/*.go", "!**/*_test.go"]

[[depends]]
tests = "tests/integration/**"
on = "src/**"
"""


def test_load_repo_config(tmp_path: Path) -> None:
    path = tmp_path / ".siftwise.toml"
    path.write_text(KUBO_CONFIG)

    assert load_repo_config(path) == RepoConfig(
        depends=(
            DependsRule("test/cli/**", ("**/*.go", "!**/*_test.go")),
            DependsRule("tests/integration/**", ("src/**",)),  # a single string is allowed
        ),
        always_run=("test/cli/smoke/**",),
        generated=("build/reports/**", "**/*.trace"),
    )


def test_empty_config() -> None:
    assert parse_repo_config({}) == RepoConfig()


def test_known_flaky() -> None:
    config = parse_repo_config({"known_flaky": ["tests/test_net.py", "**::TestDial"]})

    assert [entry.test for entry in config.known_flaky] == ["tests/test_net.py", "**::TestDial"]
    assert all(entry.until is None for entry in config.known_flaky)  # never expire


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"depend": []}, "unknown key(s): depend"),
        ({"always_run": "x"}, "always_run must be a list of strings"),
        ({"generated": "*.log"}, "generated must be a list of strings"),
        ({"generated": [""]}, "generated must be a list of strings"),
        ({"known_flaky": "a::*"}, "known_flaky must be a list of globs"),
        ({"known_flaky": [1]}, "must be a glob or a { test, until } table"),
        ({"depends": {"tests": "x"}}, "depends must be an array of tables"),
        ({"depends": ["x"]}, "#1 must be a table"),
        ({"depends": [{"tests": "x", "on": ["a"], "when": 1}]}, "only 'tests' and 'on'"),
        ({"depends": [{"on": ["a"]}]}, "'tests' must be a non-empty string"),
        ({"depends": [{"tests": "x", "on": []}]}, "needs at least one non-'!' glob"),
        ({"depends": [{"tests": "x", "on": ["!**/*_test.go"]}]}, "needs at least one non-'!'"),
    ],
)
def test_invalid_config(data: dict[str, object], message: str) -> None:
    with pytest.raises(RepoConfigError, match=message.replace("(", r"\(").replace(")", r"\)")):
        parse_repo_config(data)


def test_invalid_toml(tmp_path: Path) -> None:
    path = tmp_path / ".siftwise.toml"
    path.write_text("[[depends]\n")
    with pytest.raises(RepoConfigError, match=r"\.siftwise\.toml"):
        load_repo_config(path)


@pytest.mark.parametrize(
    ("go_mod", "expected"),
    [
        ("module github.com/ipfs/kubo\n\ngo 1.24\n", "github.com/ipfs/kubo"),
        ('// comment\nmodule "example.com/m" // trailing\n', "example.com/m"),
        ("go 1.24\n", None),
    ],
)
def test_read_go_module(tmp_path: Path, go_mod: str, expected: str | None) -> None:
    (tmp_path / "go.mod").write_text(go_mod)
    assert read_go_module(tmp_path) == expected


def test_read_go_module_without_go_mod(tmp_path: Path) -> None:
    assert read_go_module(tmp_path) is None


def test_python_reexports() -> None:
    assert loads_repo_config("").python_reexports == "module"
    assert loads_repo_config('[python]\nreexports = "resolve"\n').python_reexports == "resolve"
    for bad in ('[python]\nreexports = "maybe"\n', '[python]\nother = 1\n', 'python = 1\n'):
        with pytest.raises(RepoConfigError, match=r"\[python\]"):
            loads_repo_config(bad)


def test_the_cli_builds_the_python_graph_the_config_asks_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from siftwise.cli import main as cli

    modes: list[str] = []

    def fake(root: Path, reexports: str = "module") -> object:
        modes.append(reexports)
        raise OSError("stop")

    monkeypatch.setattr(cli, "build_py_graph", fake)
    assert cli.python_dependents(tmp_path, ["a.py"], "resolve") is None
    assert cli.python_dependents(tmp_path, ["a.py"]) is None
    assert modes == ["resolve", "module"]
