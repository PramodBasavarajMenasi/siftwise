"""Narrow Python edges through __init__.py re-export hubs (#100, cli/pyreexports.py)."""

from pathlib import Path

import pytest

from siftwise.cli.pygraph import PyGraph, build_py_graph
from siftwise.cli.pyreexports import function_is_pure

PACKAGE = {
    "pkg/__init__.py": (
        '"""A hub: re-exports, a constant, a submodule, and an import that registers."""\n'
        "from .sim import Simulator, simulate\n"
        "from . import ops\n"
        "from .registry import read_json, RESOLVERS\n"
        "from . import plugin, decorated\n"
        "from .lazy_ok import *\n"
        "VERSION = '1.0'\n"
        "def helper():\n"
        "    return simulate()\n"
    ),
    "pkg/sim/__init__.py": "from .simulator import Simulator, simulate\n",
    "pkg/sim/simulator.py": (
        "from pkg.ops.gates import H\ndef simulate():\n    return H\nclass Simulator:\n    pass\n"
    ),
    "pkg/ops/__init__.py": (
        "from .gates import H, HGate\nfrom .other import Other as Alias\n"
        "try:\n    from .fast import Fast\nexcept ImportError:\n    Fast = None\n"
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n    from .typing_only import T\n"
    ),
    "pkg/ops/gates.py": (
        "from pkg.marks import mark\n@mark\nclass HGate:\n    pass\nH = HGate()\n"
    ),
    "pkg/ops/other.py": "class Other:\n    pass\n",
    "pkg/ops/fast.py": "class Fast:\n    pass\n",
    "pkg/ops/typing_only.py": "T = int\n",
    "pkg/marks.py": "def mark(cls):\n    cls.marked = True\n    return cls\n",
    # A registry, and modules that fill it at import time.
    "pkg/registry.py": (
        "RESOLVERS = {}\n"
        "def register(name, cls):\n    RESOLVERS[name] = cls\n"
        "def register_cls(cls):\n    RESOLVERS[cls.__name__] = cls\n    return cls\n"
        "def read_json(name):\n    return RESOLVERS[name]()\n"
    ),
    "pkg/thing.py": "class Thing:\n    pass\n",
    "pkg/plugin.py": (
        "from pkg.registry import register\nfrom pkg.thing import Thing\nregister('thing', Thing)\n"
    ),
    "pkg/decorated.py": (
        "from pkg.registry import register_cls\n@register_cls\nclass Decorated:\n    pass\n"
    ),
    "pkg/lazy_ok.py": "class Starred:\n    pass\n",
    # A lazy hub and one with a computed __all__.
    "lazy/__init__.py": "def __getattr__(name):\n    import importlib\n    return 1\n",
    "lazy/heavy.py": "class Heavy:\n    pass\n",
    "dyn/__init__.py": "from .a import A\n__all__ = ['A'] + []\n",
    "dyn/a.py": "class A:\n    pass\n",
    # Tests.
    "tests/test_sim.py": "import pkg\n\ndef test_sim():\n    pkg.Simulator()\n",
    "tests/test_chain.py": "import pkg\n\ndef test_chain():\n    pkg.ops.H\n",
    "tests/test_ops.py": "from pkg import ops\n\ndef test_ops():\n    ops.H\n",
    "tests/test_alias.py": "import pkg as p\n\ndef test_alias():\n    p.ops.Alias()\n",
    "tests/test_sub.py": "from pkg.sim import simulate\n\ndef test_sub():\n    simulate()\n",
    "tests/test_try.py": "from pkg.ops import Fast\n\ndef test_try():\n    Fast()\n",
    "tests/test_json.py": "from pkg import read_json\n\ndef test_json():\n    read_json('thing')\n",
    "tests/test_bare.py": "import pkg\n\ndef test_bare():\n    print(pkg)\n",
    "tests/test_getattr.py": ("import pkg\n\ndef test_getattr():\n    getattr(pkg, 'Simulator')\n"),
    "tests/test_star.py": "from pkg import *\n\ndef test_star():\n    Simulator()\n",
    "tests/test_missing.py": "from pkg import Missing\n\ndef test_missing():\n    Missing\n",
    "tests/test_self.py": "import pkg\n\ndef test_self():\n    pkg.helper()\n",
    "tests/test_string.py": (
        "import importlib\n\ndef test_string():\n    importlib.import_module('pkg.sim')\n"
    ),
    "tests/test_lazy.py": "from lazy import Heavy\n\ndef test_lazy():\n    Heavy\n",
    "tests/test_dyn.py": "import dyn\n\ndef test_dyn():\n    dyn.A, dyn.B\n",
    "tests/test_rebound.py": ("import pkg\npkg = None\n\ndef test_rebound():\n    pass\n"),
    "tests/fixtures_dir/conftest.py": "import pkg\nOP = pkg.ops.Alias\n",
    "tests/fixtures_dir/test_uses_fixture.py": "def test_fixture():\n    pass\n",
}
EVERYTHING = "pkg/sim/simulator.py"  # a module that today's edges reach from every `import pkg`


def write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


@pytest.fixture
def graphs(tmp_path: Path) -> tuple[PyGraph, PyGraph]:
    root = write(tmp_path, PACKAGE)
    return build_py_graph(root), build_py_graph(root, reexports="resolve")


def selected_by(graph: PyGraph, changed: str) -> set[str]:
    return set(graph.affected([changed]))


def test_module_mode_is_todays_graph(tmp_path: Path) -> None:
    root = write(tmp_path, PACKAGE)
    old, new = build_py_graph(root), build_py_graph(root, reexports="resolve")
    assert old.narrow is None and old.wide_only == frozenset()
    assert new.edges == old.edges  # today's edges are kept as they are
    with pytest.raises(ValueError):
        build_py_graph(root, reexports="maybe")


def test_names_resolve_through_hubs_chains_and_aliases(graphs: tuple[PyGraph, PyGraph]) -> None:
    old, new = graphs
    # Today every `import pkg` reaches the simulator.
    assert {"tests/test_sim.py", "tests/test_ops.py", "tests/test_alias.py"} <= selected_by(
        old, EVERYTHING
    )
    sim = selected_by(new, EVERYTHING)
    assert "tests/test_sim.py" in sim  # pkg.Simulator -> pkg.sim -> simulator.py
    assert "tests/test_sub.py" in sim  # from pkg.sim import simulate
    for narrow in ("test_ops", "test_alias", "test_chain", "test_try", "test_json"):
        assert f"tests/{narrow}.py" not in sim
    # pkg.ops.H (chain), ops.H (from pkg import ops), and the simulator (which imports H).
    gates = selected_by(new, "pkg/ops/gates.py")
    assert {"tests/test_chain.py", "tests/test_ops.py", "tests/test_sim.py"} <= gates
    assert "tests/test_alias.py" not in gates
    # p.ops.Alias: an alias, through two hubs.
    assert "tests/test_alias.py" in selected_by(new, "pkg/ops/other.py")
    assert "tests/test_alias.py" not in selected_by(new, "pkg/ops/fast.py")
    # A name imported in a try block resolves; one under TYPE_CHECKING is never imported.
    assert "tests/test_try.py" in selected_by(new, "pkg/ops/fast.py")
    assert "tests/test_try.py" not in selected_by(new, "pkg/ops/typing_only.py")


@pytest.mark.parametrize(
    "test",
    [
        "test_bare",
        "test_getattr",
        "test_star",
        "test_missing",
        "test_self",
        "test_string",
        "test_rebound",
    ],
)
def test_unsure_uses_fall_back_to_todays_edge(graphs: tuple[PyGraph, PyGraph], test: str) -> None:
    old, new = graphs
    assert f"tests/{test}.py" in selected_by(old, EVERYTHING)
    assert f"tests/{test}.py" in selected_by(new, EVERYTHING)


def test_lazy_hubs_and_a_computed_all_fall_back(graphs: tuple[PyGraph, PyGraph]) -> None:
    old, new = graphs
    # __getattr__ (lazy loading): today's edge, the hub itself (which can't see heavy.py).
    assert "lazy/__init__.py" in new.narrow["tests/test_lazy.py"]  # type: ignore[index]
    assert selected_by(new, "lazy/heavy.py") == selected_by(old, "lazy/heavy.py")
    # dyn.A is listed; dyn.B isn't, and __all__ is computed: the whole hub (today's edge).
    assert "tests/test_dyn.py" in selected_by(new, "dyn/a.py")
    assert "dyn/__init__.py" in new.narrow["tests/test_dyn.py"]  # type: ignore[index]


def test_a_conftest_links_its_tests_by_the_names_it_uses(graphs: tuple[PyGraph, PyGraph]) -> None:
    _, new = graphs
    assert "tests/fixtures_dir/test_uses_fixture.py" in selected_by(new, "pkg/ops/other.py")
    assert "tests/fixtures_dir/test_uses_fixture.py" not in selected_by(new, EVERYTHING)


def test_a_registering_module_keeps_todays_wide_edges(graphs: tuple[PyGraph, PyGraph]) -> None:
    """plugin.py calls register('thing', Thing) at import: read_json('thing') (a test that
    never names plugin.py or thing.py) relies on it."""
    old, new = graphs
    assert new.wide_only >= {"pkg/plugin.py", "pkg/decorated.py"}
    assert selected_by(new, "pkg/plugin.py") == selected_by(old, "pkg/plugin.py")
    assert selected_by(new, "pkg/decorated.py") == selected_by(old, "pkg/decorated.py")
    # What was registered reaches the registry's users, though they never name it.
    assert "tests/test_json.py" in selected_by(new, "pkg/thing.py")
    assert "tests/test_json.py" in selected_by(new, "pkg/decorated.py")
    # A decorator that only sets an attribute on the class registers nothing.
    assert "pkg/ops/gates.py" not in new.wide_only
    # Hubs are always wide: a change to what they export can reach anyone.
    assert {"pkg/__init__.py", "pkg/ops/__init__.py"} <= new.wide_only
    assert selected_by(new, "pkg/__init__.py") == selected_by(old, "pkg/__init__.py")


@pytest.mark.parametrize(
    ("module", "wide"),
    [
        ("import warnings\nwarnings.filterwarnings('ignore')\n", True),  # external, at import
        ("from pkg import registry\nregistry.RESOLVERS['x'] = 1\n", True),  # another's dict
        ("from pkg.registry import RESOLVERS\nRESOLVERS.update(x=1)\n", True),  # mutating call
        # A local function run at import that fills another module's registry.
        (
            "from pkg import registry\ndef _setup():\n    registry.RESOLVERS['y'] = 2\n_setup()\n",
            True,
        ),
        ("def _setup():\n    return 1\n_setup()\n", False),  # one that changes nothing
        ("for i in range(3):\n    pass\n", True),  # a loop at import
        ("_cache = {}\n_cache['k'] = 1\n_items = []\n_items.append(2)\n", False),  # own data
        ("import typing\nT = typing.TypeVar('T')\n", False),  # an external call in a value
        ("from pkg.ops.gates import HGate\nH2 = HGate()\n", False),  # constructing an object
        ("from dataclasses import dataclass\n@dataclass\nclass P:\n    x: int\n", False),
    ],
)
def test_what_registers_at_import(tmp_path: Path, module: str, wide: bool) -> None:
    root = write(tmp_path, {**PACKAGE, "pkg/extra.py": module})
    graph = build_py_graph(root, reexports="resolve")
    assert ("pkg/extra.py" in graph.wide_only) is wide


def test_a_registry_assignment_links_the_registry_users(tmp_path: Path) -> None:
    extra = (
        "from pkg import registry\nfrom pkg.ops.other import Other\n"
        "registry.RESOLVERS['o'] = Other\n"
    )
    root = write(tmp_path, {**PACKAGE, "pkg/__init__.py": PACKAGE["pkg/__init__.py"]
                            + "from . import extra\n", "pkg/extra.py": extra})  # fmt: skip
    graph = build_py_graph(root, reexports="resolve")
    assert "pkg/extra.py" in graph.narrow["pkg/registry.py"]  # type: ignore[index]
    assert "tests/test_json.py" in selected_by(graph, "pkg/ops/other.py")


def test_function_purity() -> None:
    import ast

    def pure(src: str) -> bool:
        func = ast.parse(src).body[0]
        assert isinstance(func, ast.FunctionDef)
        return function_is_pure(func)

    assert pure("def f(cls):\n    cls.x = 1\n    return cls\n")
    assert pure(
        "def f(n):\n    def deco(fn):\n        fn.n = n\n        return fn\n    return deco\n"
    )
    assert pure("def f(x):\n    out = []\n    out.append(x)\n    return out\n")
    assert not pure("def f(cls):\n    REG[cls.__name__] = cls\n    return cls\n")
    assert not pure("def f(cls):\n    REG.append(cls)\n    return cls\n")
    assert not pure("def f(cls):\n    global N\n    N = 1\n")
    assert not pure("def f(cls):\n    setattr(other, 'x', cls)\n")


def test_the_narrow_graph_never_selects_more_than_today(graphs: tuple[PyGraph, PyGraph]) -> None:
    old, new = graphs
    for file in old.edges:
        assert set(new.affected([file])) <= set(old.affected([file])), file
        # Depths (risk order) stay today's: the narrow graph only drops test files.
        assert new.depths([file]) == {
            t: d for t, d in old.depths([file]).items() if t in new.affected([file])
        }


def test_the_graph_survives_json(graphs: tuple[PyGraph, PyGraph]) -> None:
    old, new = graphs
    assert PyGraph.from_json(new.to_json()) == new
    assert PyGraph.from_json(old.to_json()) == old
    assert "narrow" not in old.to_json()


def test_a_lazy_loader_binds_the_module_it_names(tmp_path: Path) -> None:
    lazy = (
        "from pkg.loader import LazyLoader\n"
        'ops = LazyLoader("ops", globals(), "pkg.ops")\n'
        "def use():\n    return ops.Alias\n"
    )
    root = write(tmp_path, {
        **PACKAGE,
        "pkg/loader.py": "class LazyLoader:\n    def __init__(self, *a):\n        pass\n",
        "pkg/uses_lazy.py": lazy,
        "tests/test_lazy_use.py": "from pkg.uses_lazy import use\n\ndef test_lazy_use():\n"
                                  "    use()\n",
    })  # fmt: skip
    graph = build_py_graph(root, reexports="resolve")
    # ops.Alias -> pkg.ops -> other.py; not the whole package (the string alone would be).
    assert "tests/test_lazy_use.py" in selected_by(graph, "pkg/ops/other.py")
    assert "tests/test_lazy_use.py" not in selected_by(graph, EVERYTHING)
    assert "pkg/uses_lazy.py" not in graph.wide_only


def test_test_modules_and_module_level_objects_register_nothing(tmp_path: Path) -> None:
    root = write(tmp_path, {
        **PACKAGE,
        "tests/test_params.py": "import pytest\nfrom pkg.ops import H\nCASES = [H(), H]\n\n"
                                "@pytest.mark.parametrize('g', CASES)\ndef test_p(g):\n"
                                "    pass\n",
        "pkg/uses_h.py": "from pkg.ops.gates import H\nH2 = H()\n",
    })  # fmt: skip
    graph = build_py_graph(root, reexports="resolve")
    assert "tests/test_params.py" not in graph.wide_only
    assert "pkg/uses_h.py" not in graph.wide_only
    assert "tests/test_params.py" not in graph.narrow["pkg/ops/gates.py"]  # type: ignore[index]


def test_a_registry_never_selects_more_than_today(tmp_path: Path) -> None:
    """A module nothing imports registers into a registry: the registry's users reach it in
    the narrow edges, but today's edges don't, and selection never grows."""
    root = write(tmp_path, {
        **PACKAGE,
        "pkg/contrib.py": "from pkg.registry import register\nclass C:\n    pass\n"
                          "register('c', C)\n",
    })  # fmt: skip
    old, new = build_py_graph(root), build_py_graph(root, reexports="resolve")
    assert "pkg/contrib.py" in new.narrow["pkg/registry.py"]  # type: ignore[index]
    assert "tests/test_json.py" not in selected_by(old, "pkg/contrib.py")
    assert selected_by(new, "pkg/contrib.py") <= selected_by(old, "pkg/contrib.py")
