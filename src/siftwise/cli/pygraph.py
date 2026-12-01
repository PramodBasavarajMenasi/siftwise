"""Static Python import graph of a checkout, for selecting tests that import changed code.

``siftwise select`` builds it at the repo root (like ``go list`` for Go) and sends
``PyGraph.affected(changed_files)`` as ``affected_files``: every test file that imports a
changed module, directly or transitively. The eval also uses it to explain misses.

Edges are file -> files it imports (repo-relative paths). ``import a.b.c`` also loads ``a`` and
``a.b``, so those packages' ``__init__.py`` files are edges too. A test file is also treated
as importing every ``conftest.py`` in its directory and above, since pytest loads them.
A file's module names are its path from the repo root and from every package root above it
(a directory with ``pyproject.toml``, ``setup.py`` or ``setup.cfg``, and that root's ``src/``),
so ``import cirq`` in a monorepo reaches ``cirq-core/cirq/__init__.py``. A name more than one
file has (two packages' ``tests/helpers.py``) links to all of them.
Imports are read statically with ``ast``. A string literal that is exactly the dotted name of
a module in the repo (``"pkg.plugins.json"``) also counts as importing it, since plugin
registries and ``importlib.import_module`` load modules by name. Other dynamic imports (names
built at runtime, entry points) are invisible; the selector's other signals and fallbacks
still apply.
"""

from __future__ import annotations

import ast
import os
import posixpath
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from siftwise.core.selector import is_python_test_file

# A directory holding one of these is a package root: its contents import from there.
PACKAGE_MANIFESTS = frozenset({"pyproject.toml", "setup.py", "setup.cfg"})

SKIP_DIRS = frozenset(
    {".git", ".venv", "venv", ".tox", ".nox", "build", "dist", "node_modules", ".eggs",
     "site-packages", "__pycache__", ".mypy_cache", ".pytest_cache"}
)  # fmt: skip


REEXPORT_MODES = ("module", "resolve")


@dataclass(frozen=True)
class PyGraph:
    """``edges``: file -> files it imports (today's module edges). With re-exports resolved
    (``build_py_graph(reexports="resolve")``, cli/pyreexports.py) also ``narrow``: the same
    with imports of ``__init__.py`` hubs replaced by the modules defining the names used; a
    changed file is traced through ``narrow`` unless it's in ``wide_only``."""

    edges: Mapping[str, frozenset[str]]
    narrow: Mapping[str, frozenset[str]] | None = None
    wide_only: frozenset[str] = frozenset()

    def _importers(self) -> tuple[dict[str, set[str]], dict[str, set[str]] | None]:
        wide: dict[str, set[str]] = defaultdict(set)
        for file, imports in self.edges.items():
            for imported in imports:
                wide[imported].add(file)
        if self.narrow is None:
            return wide, None
        narrow: dict[str, set[str]] = defaultdict(set)
        for file, imports in self.narrow.items():
            for imported in imports:
                narrow[imported].add(file)
        return wide, narrow

    def _distances(
        self, changed_files: Iterable[str], wide_only: bool = False
    ) -> dict[str, dict[str, int]]:
        """Changed module -> {file that imports it, directly or not: distance}."""
        wide, narrow = self._importers()
        out: dict[str, dict[str, int]] = {}
        for changed in sorted({p for p in changed_files if p in self.edges}):
            distance = _reverse_bfs(changed, wide)
            if not (wide_only or narrow is None or changed in self.wide_only):
                # Never more than today: the registry edges can reach files today's can't.
                reached = _reverse_bfs(changed, narrow)
                distance = {f: d for f, d in distance.items() if f in reached}
            out[changed] = distance
        return out

    def import_chain(self, test_file: str, targets: set[str]) -> list[str] | None:
        """Shortest import chain from ``test_file`` (plus its conftests) to any target."""
        if test_file not in self.edges:
            return None  # unknown (e.g. deleted) test file: nothing to claim
        starts = [test_file, *conftests_for(test_file, self.edges)]
        parent: dict[str, str | None] = {s: None for s in starts if s in self.edges}
        queue = deque(parent)
        while queue:
            current = queue.popleft()
            if current in targets:
                chain = [current]
                while (previous := parent[chain[-1]]) is not None:
                    chain.append(previous)
                return chain[::-1]
            for nxt in self.edges.get(current, ()):
                if nxt not in parent:
                    parent[nxt] = current
                    queue.append(nxt)
        return None

    def affected(self, changed_files: Iterable[str]) -> dict[str, list[str]]:
        """Test file -> the changed modules it imports (itself excluded), for every test file
        that imports one: directly, transitively, through a parent package's ``__init__.py``
        or through a ``conftest.py`` pytest loads for it."""
        reached_by: dict[str, set[str]] = defaultdict(set)  # file -> changed modules it reaches
        for changed, distance in self._distances(changed_files).items():
            for file in distance:
                reached_by[file].add(changed)
        affected = {}
        for file in sorted(self.edges):
            if not is_python_test_file(file):
                continue
            modules = set(reached_by.get(file, ()))
            for conftest in conftests_for(file, self.edges):
                modules |= reached_by.get(conftest, set())
            modules.discard(file)
            if modules:
                affected[file] = sorted(modules)
        return affected

    def depths(self, changed_files: Iterable[str]) -> dict[str, int]:
        """Test file -> the shortest import depth from it to a changed module other than
        itself (1 = it imports one: by name, or as a parent package's ``__init__.py``), for
        the test files ``affected`` returns. A ``conftest.py`` pytest loads for the test is one
        hop: a changed conftest is depth 1, a module it imports depth 2."""
        # file -> [(distance, changed module)], over every changed module (reverse BFS each).
        # Always today's edges: the narrow graph drops test files, never reorders the rest.
        affected = set(self.affected(changed_files)) if self.narrow is not None else None
        reach: dict[str, list[tuple[int, str]]] = defaultdict(list)
        for changed, distance in self._distances(changed_files, wide_only=True).items():
            for file, d in distance.items():
                reach[file].append((d, changed))
        depths: dict[str, int] = {}
        for file in sorted(self.edges):
            if not is_python_test_file(file):
                continue
            found = [d for d, changed in reach.get(file, ()) if changed != file]
            for conftest in conftests_for(file, self.edges):
                found += [d + 1 for d, changed in reach.get(conftest, ()) if changed != file]
            if found and (affected is None or file in affected):
                depths[file] = min(found)
        return depths

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {"edges": {f: sorted(e) for f, e in self.edges.items()}}
        if self.narrow is not None:
            data["narrow"] = {f: sorted(e) for f, e in self.narrow.items()}
            data["wide_only"] = sorted(self.wide_only)
        return data

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> PyGraph:
        narrow = data.get("narrow")
        return cls(
            {f: frozenset(e) for f, e in data["edges"].items()},
            None if narrow is None else {f: frozenset(e) for f, e in narrow.items()},
            frozenset(data.get("wide_only", ())),
        )


def _reverse_bfs(start: str, importers: Mapping[str, set[str]]) -> dict[str, int]:
    distance = {start: 0}
    queue = deque([start])
    while queue:
        current = queue.popleft()
        for importer in importers.get(current, ()):
            if importer not in distance:
                distance[importer] = distance[current] + 1
                queue.append(importer)
    return distance


def conftests_for(test_file: str, edges: Mapping[str, Any]) -> list[str]:
    directory = posixpath.dirname(test_file)
    found = []
    while True:
        candidate = posixpath.join(directory, "conftest.py") if directory else "conftest.py"
        if candidate in edges and candidate != test_file:
            found.append(candidate)
        if not directory:
            return found
        directory = posixpath.dirname(directory)


def module_of_test(test_id: str) -> str | None:
    """A pytest test ID's module: ``test.test_graph.TestX::t`` -> ``test/test_graph.py``."""
    parts = test_id.partition("::")[0].split(".")
    modules = [i for i, p in enumerate(parts) if p.startswith("test_") or p.endswith("_test")]
    if not modules:
        return None
    return "/".join(parts[: modules[-1] + 1]) + ".py"


def _skipped_dir(path: Path) -> bool:
    """Directories pytest never collects from (its default ``norecursedirs``: dot-dirs,
    ``*.egg``, virtualenvs), plus build and tool output. Pruned while walking: descending into
    a ``.venv`` or a cache first and filtering after took 14 s on one checkout."""
    name = path.name
    return (
        name in SKIP_DIRS
        or name.startswith(".")
        or name.endswith(".egg")
        or (path / "pyvenv.cfg").is_file()
    )


def _python_files(root: Path) -> tuple[list[str], list[str]]:
    """``(.py files, package roots)`` under ``root``, as sorted repo-relative paths."""
    files: list[str] = []
    package_roots: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        directory = Path(dirpath)
        dirnames[:] = [d for d in dirnames if not _skipped_dir(directory / d)]
        rel = directory.relative_to(root)
        files.extend((rel / name).as_posix() for name in filenames if name.endswith(".py"))
        if rel.parts and PACKAGE_MANIFESTS.intersection(filenames):
            package_roots.add(rel.as_posix())
    return sorted(files), sorted(package_roots)


def build_py_graph(root: Path, reexports: str = "module") -> PyGraph:
    """The checkout's import graph. ``reexports="resolve"`` adds the narrow edges through
    ``__init__.py`` re-export hubs (cli/pyreexports.py)."""
    if reexports not in REEXPORT_MODES:
        raise ValueError(f"reexports must be one of {', '.join(REEXPORT_MODES)}")
    files, package_roots = _python_files(root)

    modules: dict[str, set[str]] = defaultdict(set)  # dotted module name -> files
    for file in files:
        for name in _module_names(file, package_roots):
            modules[name].add(file)

    edges: dict[str, frozenset[str]] = {}
    trees: dict[str, ast.Module | None] = {}
    for file in files:
        try:
            tree = ast.parse((root / file).read_bytes(), filename=file)
        except (SyntaxError, ValueError, RecursionError, OSError):
            edges[file] = frozenset()  # unreadable or unparsable: no edges
            trees[file] = None
            continue
        trees[file] = tree
        targets: set[str] = set()
        package = _package_of(file)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    targets.update(_resolve(alias.name, modules))
            elif isinstance(node, ast.ImportFrom):
                base = _absolute(node.module, node.level, package)
                if base is None:
                    continue
                targets.update(_resolve(base, modules))
                for alias in node.names:  # `from pkg import submodule`
                    if alias.name != "*":
                        targets.update(_resolve(f"{base}.{alias.name}" if base else alias.name,
                                                modules, ancestors=False))  # fmt: skip
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and "." in node.value
                and node.value in modules
            ):
                # A dotted module name in a string: a plugin registry or importlib call
                # loads it at runtime (rdflib registers its parsers/serializers this way).
                targets.update(modules[node.value])
        targets.discard(file)
        edges[file] = frozenset(targets)
    if reexports == "module":
        return PyGraph(edges)
    from siftwise.cli.pyreexports import Resolver, narrow_graph

    resolver = Resolver(modules, trees, edges, absolute_for, lambda name: _resolve(name, modules))
    narrow, wide_only = narrow_graph(resolver)
    return PyGraph(edges, narrow, wide_only)


def absolute_for(file: str) -> Callable[[str | None, int], str | None]:
    """``(module, level) -> absolute module`` for the imports of ``file``."""
    package = _package_of(file)
    return lambda module, level: _absolute(module, level, package)


def _module_names(file: str, package_roots: Iterable[str] = ()) -> Iterable[str]:
    """The dotted names ``file`` can be imported as: from the repo root (and its ``src/`` or
    ``lib/``), and from each package root above it (and that root's ``src/``)."""
    parts = file[: -len(".py")].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts:
        return []
    names = [".".join(parts)]
    if parts[0] in ("src", "lib") and len(parts) > 1:  # src layout
        names.append(".".join(parts[1:]))
    for package_root in package_roots:
        prefix = package_root.split("/")
        if parts[: len(prefix)] != prefix or len(parts) == len(prefix):
            continue
        inside = parts[len(prefix) :]
        names.append(".".join(inside))
        if inside[0] == "src" and len(inside) > 1:
            names.append(".".join(inside[1:]))
    return names


def _package_of(file: str) -> str:
    parts = file[: -len(".py")].split("/")
    package = parts[:-1]  # a module's package; __init__.py's package is its directory
    if parts[0] in ("src", "lib") and len(package) > 1:
        package = package[1:]
    return ".".join(package)


def _absolute(module: str | None, level: int, package: str) -> str | None:
    if level == 0:
        return module
    pieces = package.split(".") if package else []
    if level - 1 > len(pieces):
        return None
    base = pieces[: len(pieces) - (level - 1)]
    if module:
        base.append(module)
    return ".".join(base)


def _resolve(name: str, modules: Mapping[str, set[str]], ancestors: bool = True) -> set[str]:
    """Files loaded by importing ``name``: the module and (optionally) its parent packages."""
    found: set[str] = set()
    parts = name.split(".")
    for i in range(len(parts), 0, -1):
        files = modules.get(".".join(parts[:i]))
        if files:
            found.update(files)
            if not ancestors:
                break
        elif not ancestors and i == len(parts):
            break
    return found
