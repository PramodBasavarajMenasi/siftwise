"""Narrower Python import edges through ``__init__.py`` re-export hubs (#100).

``pygraph.build_py_graph(root, reexports="resolve")`` keeps today's module edges (``edges``)
and adds ``narrow`` edges, where an import of a package (``import cirq``, ``from cirq import
X``) links to the modules that DEFINE the names the importer uses, not to everything the
package's ``__init__.py`` imports. A changed file is traced through the narrow edges, unless
it's in ``wide_only``: then through today's edges.

**Hubs.** Every ``__init__.py`` that parses is a hub, read as exports: ``from .sim import
Simulator as S`` exports ``S`` as ``(pkg.sim, Simulator)``; ``from . import sim`` and ``import
pkg.sim as sim`` export a submodule; a literal assignment exports a constant. Anything the hub
defines itself (a function, a class, a computed value) is a *self* export: using it links to
the hub, i.e. today's edges. A ``__getattr__`` (lazy loading) or a star import makes the hub
*open*: a name it doesn't list can't be resolved and falls back; so does a computed
``__all__`` (only a star import reads ``__all__``, and a star import from a hub falls back).
``if TYPE_CHECKING:`` blocks are skipped (never run); every ``if``/``try`` branch counts. A
hub is always ``wide_only``: a change to what it exports or runs can reach any importer.

**Uses.** In every other module (tests, conftests, source), names bound to a hub are followed
through attribute chains (``cirq.X``, ``cirq.sim.X``, ``c.ops.Y`` after ``import cirq as c``,
``ops.Y`` after ``from cirq import ops``), through chained re-exports and aliases, up to the
first module that isn't a hub, which is linked. **Falls back to today's edge** (the hub and
every package above it) when a name isn't found, the hub is open, the name is a self export,
it's a star import from a hub, the module object is used other than as ``name.attr`` (passed
as a value, ``getattr(cirq, ...)``, ``dir``, ``vars``, rebound), or a string literal names the
hub. ``import a.b.c`` links ``a/b/c.py`` and skips the hubs above it (their imports aren't
uses; their effects are handled below).

**Effects at import** (registration). A module's top-level statements (and class bodies)
other than imports, definitions and assignments to plain names are effects: a call as a
statement (``register(X)``, ``document(X, ...)``), an assignment into a subscript or attribute
(``REGISTRY[k] = v``, ``other.attr = v``), a mutating method call (``LIST.append(x)``), a
decorator on a definition. Each effect's *receivers* are the modules whose state it can
change: the called function's or decorator's module, the root of the assignment target. Then:

* only this module's own data (``_cache[k] = v``, ``_items.append(x)``): nothing to add;
* receivers in the repo: the module itself is ``wide_only`` (a change to the registering
  module keeps today's edges), and each receiver gets narrow edges to every file the
  statement references (the values registered), so whatever uses the registry reaches what
  was put in it;
* an unknown receiver (an external library called as a statement, a local function run at
  import, a repo function that isn't found): this module and every file the statement
  references are ``wide_only``.

Not effects: decorators in a test module (pytest marks and fixtures, ``mock.patch``: they
change how that module's own tests run), calling a class (constructing an object) or a *pure*
function (no ``global`` / ``nonlocal``, no assignment into or mutating call on a name it
doesn't own), external calls inside an assignment's value (``T = TypeVar("T")``,
``x = np.array(...)``), and decorators in ``PURE_DECORATORS`` or defined in the repo as pure
functions.

``wide_only`` also holds every file that didn't parse.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

from siftwise.core.selector import is_python_test_file

# Decorators (by their last name) that return the definition without registering it anywhere.
PURE_DECORATORS = frozenset(
    {"dataclass", "property", "classmethod", "staticmethod", "abstractmethod",
     "abstractproperty", "cached_property", "lru_cache", "cache", "wraps", "total_ordering",
     "overload", "final", "override", "runtime_checkable", "contextmanager",
     "asynccontextmanager", "unique", "singledispatch", "singledispatchmethod", "setter",
     "getter", "deleter", "no_type_check",
     # attrs class decorators: they build the class, register nothing
     "frozen", "define", "mutable"}
)  # fmt: skip
# Method calls that change the object they're called on.
MUTATORS = frozenset(
    {"append", "add", "update", "setdefault", "extend", "insert", "register", "__setitem__",
     "pop", "remove", "clear", "discard", "appendleft", "extendleft"}
)  # fmt: skip
UNSAFE_BUILTINS = frozenset({"setattr", "delattr", "exec", "eval", "__import__", "globals"})

LITERAL = ("literal",)
SELF = ("self",)

Absolute = Callable[[str | None, int], str | None]
# ("module", dotted hub name) | ("files", file, ...) | ("fallback", dotted name)
Resolved = tuple[str, ...]


@dataclass
class Scan:
    """A module's top level: what it exports, and its effects."""

    exports: dict[str, tuple[str, ...]] = field(default_factory=dict)
    open: bool = False
    effects: list[ast.AST] = field(default_factory=list)
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = field(default_factory=dict)
    classes: set[str] = field(default_factory=set)
    local: set[str] = field(default_factory=set)  # names assigned at the top level


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _is_main_guard(test: ast.expr) -> bool:
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and (test.left.id == "__name__")
    )


def _literal(node: ast.expr) -> bool:
    try:
        ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return False
    return True


def _has_call(node: ast.AST) -> bool:
    return any(isinstance(n, ast.Call) for n in ast.walk(node))


def _mutates(node: ast.AST) -> bool:
    return any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in MUTATORS
        for n in ast.walk(node)
    )


def scan(tree: ast.Module, absolute: Absolute) -> Scan:
    """Read a module's top level (``absolute(module, level)``: a relative import's base)."""
    out = Scan()

    def name_export(name: str, value: ast.expr | None) -> None:
        out.local.add(name)
        new = LITERAL if value is None or _literal(value) else SELF
        old = out.exports.get(name)
        if old is not None and old[0] == "import" and new == LITERAL:
            return  # `except ImportError: X = None` after `from .x import X`: the import
        out.exports[name] = new if old is None or old in (new, LITERAL) else SELF

    def import_export(name: str, export: tuple[str, ...]) -> None:
        old = out.exports.get(name)
        # Two different imports of one name (in `try`/`except` or `if` branches): unsure.
        out.exports[name] = export if old in (None, LITERAL, export) else SELF

    def visit(body: Iterable[ast.stmt]) -> None:
        for node in body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        import_export(alias.asname, ("import", alias.name, ""))
                    else:
                        top = alias.name.split(".")[0]
                        import_export(top, ("import", top, ""))
            elif isinstance(node, ast.ImportFrom):
                base = absolute(node.module, node.level)
                for alias in node.names:
                    if alias.name == "*":
                        out.open = True
                    elif base is not None:
                        import_export(alias.asname or alias.name, ("import", base, alias.name))
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in targets:
                    for leaf in ast.walk(t):
                        if isinstance(leaf, ast.Name) and isinstance(leaf.ctx, ast.Store):
                            name_export(leaf.id, node.value if t is leaf else None)
                            if leaf.id == "__all__" and (node.value is None
                                                         or not _literal(node.value)):  # fmt: skip
                                out.open = True  # a computed __all__: unsure what's exported
                plain = all(isinstance(t, (ast.Name, ast.Tuple, ast.List)) for t in targets)
                if not plain or (node.value is not None and (_has_call(node.value))):
                    out.effects.append(node)
            elif isinstance(node, ast.AugAssign):
                if isinstance(node.target, ast.Name):
                    out.local.add(node.target.id)
                    if node.target.id != "__all__":
                        out.exports[node.target.id] = SELF
                    elif not _literal(node.value):
                        out.open = True
                if not isinstance(node.target, ast.Name) or _has_call(node.value):
                    out.effects.append(node)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.exports[node.name] = SELF
                out.functions[node.name] = node
                if node.name == "__getattr__":
                    out.open = True
                if node.decorator_list:
                    out.effects.append(node)
            elif isinstance(node, ast.ClassDef):
                out.exports[node.name] = SELF
                out.classes.add(node.name)
                if node.decorator_list:
                    out.effects.append(node)
                _class_effects(node, out)
            elif isinstance(node, ast.Expr):
                if not isinstance(node.value, ast.Constant):
                    out.effects.append(node)
            elif isinstance(node, ast.If):
                if _is_type_checking(node.test):
                    visit(node.orelse)
                    continue
                if _is_main_guard(node.test):
                    continue
                if _has_call(node.test):
                    out.effects.append(node.test)
                visit(node.body)
                visit(node.orelse)
            elif isinstance(node, ast.Try):
                visit(node.body)
                for handler in node.handlers:
                    visit(handler.body)
                visit(node.orelse)
                visit(node.finalbody)
            elif isinstance(node, (ast.Pass, ast.Delete, ast.Global, ast.Nonlocal)):
                continue
            else:  # for, while, with, match, assert, raise, try*: all run at import
                out.effects.append(node)
                for leaf in ast.walk(node):
                    if isinstance(leaf, ast.Name) and isinstance(leaf.ctx, ast.Store):
                        out.local.add(leaf.id)
                        out.exports.setdefault(leaf.id, SELF)

    visit(tree.body)
    return out


def _class_effects(node: ast.ClassDef, out: Scan) -> None:
    """A class body runs at import: its calls and its methods' decorators are effects."""
    for item in node.body:
        if isinstance(item, ast.Expr) and not isinstance(item.value, ast.Constant):
            out.effects.append(item)
        elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if item.decorator_list:
                out.effects.append(item)
        elif isinstance(item, ast.ClassDef):
            if item.decorator_list:
                out.effects.append(item)
            _class_effects(item, out)
        elif isinstance(item, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = item.targets if isinstance(item, ast.Assign) else [item.target]
            if not all(isinstance(t, ast.Name) for t in targets) or (
                item.value is not None and _mutates(item.value)
            ):
                out.effects.append(item)


def _root(node: ast.expr) -> ast.Name | None:
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Call)):
        node = node.func if isinstance(node, ast.Call) else node.value
    return node if isinstance(node, ast.Name) else None


def _chain(node: ast.expr) -> tuple[str, list[str]] | None:
    """``a.b.c`` -> ("a", ["b", "c"]); None if it isn't a plain dotted name."""
    attrs: list[str] = []
    while isinstance(node, ast.Attribute):
        attrs.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        return node.id, attrs[::-1]
    return None


def _decorator_name(node: ast.expr) -> str | None:
    target = node.func if isinstance(node, ast.Call) else node
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return None


def function_is_pure(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """A function (a decorator, a factory) that changes nothing outside itself: no ``global``
    or ``nonlocal``, no assignment into and no mutating call on a name it doesn't own (its
    parameters and the names it assigns, nested functions included), no ``setattr`` & co. on
    one."""
    local: set[str] = set()
    for node in ast.walk(func):
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            return False
        if isinstance(node, ast.arg):
            local.add(node.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            local.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            local.add(node.name)

    def owned(expr: ast.expr) -> bool:
        root = _root(expr)
        return root is not None and root.id in local

    for node in ast.walk(func):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            targets = [node.target]
        if any(isinstance(t, (ast.Subscript, ast.Attribute)) and not owned(t) for t in targets):
            return False
        if isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in MUTATORS
                and not owned(node.func.value)
            ):
                return False
            if (
                isinstance(node.func, ast.Name)
                and node.func.id in UNSAFE_BUILTINS
                and not (
                    node.func.id in {"setattr", "delattr"} and node.args and owned(node.args[0])
                )
            ):
                return False
    return True


class Resolver:
    """Narrow edges for a parsed checkout (see the module docstring)."""

    def __init__(
        self,
        modules: Mapping[str, set[str]],
        trees: Mapping[str, ast.Module | None],
        wide: Mapping[str, frozenset[str]],
        absolute_for: Callable[[str], Absolute],
        resolve_wide: Callable[[str], set[str]],
    ) -> None:
        self.modules = modules
        self.trees = trees
        self.wide = wide
        self.absolute_for = absolute_for
        self.resolve_wide = resolve_wide  # dotted name -> the files today's edge adds
        self.scans = {f: scan(t, absolute_for(f)) for f, t in trees.items() if t is not None}
        # A dotted name is a hub if every file it names is a parsed __init__.py.
        self.hubs = frozenset(
            name
            for name, files in modules.items()
            if files and all(f.endswith("__init__.py") and f in self.scans for f in files)
        )
        self._bindings: dict[str, dict[str, Resolved]] = {}
        self._string_bound: set[int] = set()
        self._symbols: dict[tuple[str, str], Resolved] = {}
        self._walked: dict[str, tuple[list[ast.AST], dict[int, ast.AST]]] = {}
        self._wide: dict[str, frozenset[str]] = {}  # module-name strings bound to a name (above)

    # --- resolving names ----------------------------------------------------------------------

    def module(self, name: str) -> Resolved:
        if name in self.hubs:
            return ("module", name)
        return ("files", *sorted(self.modules.get(name, ())))

    def symbol(self, module: str, attr: str, depth: int = 0) -> Resolved:
        """What ``module.attr`` is: a hub module, the files defining it, or a fallback."""
        key = (module, attr)
        if depth == 0 and key in self._symbols:
            return self._symbols[key]
        found = self._symbol(module, attr, depth)
        if depth == 0:
            self._symbols[key] = found
        return found

    def _symbol(self, module: str, attr: str, depth: int) -> Resolved:
        if depth > 40:
            return ("fallback", module)
        sub = f"{module}.{attr}"
        if module not in self.hubs:
            if sub in self.hubs:
                return ("module", sub)
            return ("files", *sorted(set(self.modules.get(module, ()))
                                     | set(self.modules.get(sub, ()))))  # fmt: skip
        results = [self._export(f, module, attr, depth) for f in sorted(self.modules[module])]
        if any(r[0] == "fallback" for r in results):
            return ("fallback", module)
        if all(r == results[0] for r in results):
            return results[0]
        return ("files", *sorted({f for r in results for f in self.files_of(r)}))

    def _export(self, file: str, module: str, attr: str, depth: int) -> Resolved:
        s = self.scans[file]
        export = s.exports.get(attr)
        sub = f"{module}.{attr}"
        if export is None:
            if sub in self.modules:  # a submodule, loaded by whoever imports it
                return self.module(sub)
            return ("fallback", module)
        if export == LITERAL:
            return ("files",)  # the hub's own constant: a change to it is wide (the hub)
        if export == SELF:
            return ("fallback", module)
        _, base, name = export
        if not name:  # `import x` / `import x.y as z` in the hub
            return self.module(base)
        if base == module:  # `from . import sub` in the hub: the submodule, or unsure
            return self.module(sub) if sub in self.modules else ("fallback", module)
        return self.symbol(base, name, depth + 1)

    def files_of(self, r: Resolved) -> set[str]:
        if r[0] == "files":
            return set(r[1:])
        return set(self.wide_of(r[1]))  # a hub used whole, or a fallback: today's edge

    def wide_of(self, name: str) -> frozenset[str]:
        if name not in self._wide:
            self._wide[name] = frozenset(self.resolve_wide(name))
        return self._wide[name]

    def follow(self, start: Resolved, attrs: list[str]) -> set[str]:
        """The files a use ``<start>.a.b...`` links to."""
        current = start
        for attr in attrs:
            if current[0] != "module":
                break
            current = self.symbol(current[1], attr)
        return self.files_of(current)

    def _walk(self, file: str) -> tuple[list[ast.AST], dict[int, ast.AST]]:
        """Every node of the file's tree, and each node's parent: one walk per file."""
        if file not in self._walked:
            tree = self.trees[file]
            assert tree is not None
            nodes: list[ast.AST] = [tree]
            parents: dict[int, ast.AST] = {}
            i = 0
            while i < len(nodes):
                node = nodes[i]
                for child in ast.iter_child_nodes(node):
                    parents[id(child)] = node
                    nodes.append(child)
                i += 1
            self._walked[file] = (nodes, parents)
        return self._walked[file]

    def nodes(self, file: str) -> list[ast.AST]:
        return self._walk(file)[0]

    def parents(self, file: str) -> dict[int, ast.AST]:
        return self._walk(file)[1]

    def bindings(self, file: str) -> dict[str, Resolved]:
        """Every name an import binds in ``file`` (anywhere in it: a superset of the uses)."""
        if file in self._bindings:
            return self._bindings[file]
        out: dict[str, Resolved] = {}
        tree = self.trees[file]
        assert tree is not None
        absolute = self.absolute_for(file)
        for node in self.nodes(file):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        out.setdefault(alias.asname, self.module(alias.name))
                    else:
                        top = alias.name.split(".")[0]
                        out.setdefault(top, self.module(top))
            elif isinstance(node, ast.ImportFrom):
                base = absolute(node.module, node.level)
                if base is None:
                    continue
                for alias in node.names:
                    if alias.name != "*":
                        out.setdefault(alias.asname or alias.name, self.symbol(base, alias.name))
            elif (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Call)
            ):
                # `ops = LazyLoader("ops", globals(), "pkg.ops")`, `m = importlib.import_module(
                # "pkg.m")`: the name is that module (its uses resolve like an import's).
                named = [a for a in node.value.args if isinstance(a, ast.Constant)
                         and isinstance(a.value, str) and a.value in self.modules]  # fmt: skip
                if len(named) == 1:
                    out.setdefault(node.targets[0].id, self.module(str(named[0].value)))
                    self._string_bound.update((id(named[0]), id(node.targets[0])))
        self._bindings[file] = out
        return out

    # --- a module's narrow edges ----------------------------------------------------------------

    def narrow_targets(self, file: str) -> set[str]:
        tree = self.trees.get(file)
        if tree is None or file.endswith("__init__.py"):
            # Unparsed, or a hub (reached only by a fallback): today's edges.
            return set(self.wide.get(file, ()))
        absolute = self.absolute_for(file)
        binds = self.bindings(file)
        targets: set[str] = set()
        for node in self.nodes(file):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    r = self.module(alias.name)
                    if r[0] == "files":
                        targets.update(r[1:])
            elif isinstance(node, ast.ImportFrom):
                base = absolute(node.module, node.level)
                if base is None:
                    continue
                if any(alias.name == "*" for alias in node.names):
                    targets.update(self.wide_of(base) if base in self.hubs
                                   else self.modules.get(base, ()))  # fmt: skip
                    continue
                if base not in self.hubs:
                    targets.update(self.modules.get(base, ()))
                for alias in node.names:
                    r = self.symbol(base, alias.name)
                    if r[0] != "module":
                        targets |= self.files_of(r)
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and "." in node.value
                and node.value in self.modules
                and id(node) not in self._string_bound
            ):
                # A module named in a string (a plugin registry, importlib): today's edge.
                targets.update(self.wide_of(node.value) if node.value in self.hubs
                               else self.modules[node.value])  # fmt: skip
        for name, bound in binds.items():
            if bound[0] == "files" and name in self.scans[file].local:
                targets.update(bound[1:])  # a string-bound module that isn't a hub
        targets |= self._uses(file, binds)
        targets.discard(file)
        return targets

    def _uses(self, file: str, binds: Mapping[str, Resolved]) -> set[str]:
        """Attribute chains on names bound to a hub; any other use of such a name falls back
        to today's edge."""
        hubs = {n: r for n, r in binds.items() if r[0] == "module"}
        if not hubs:
            return set()
        parents = self.parents(file)
        targets: set[str] = set()
        for node in self.nodes(file):
            if not isinstance(node, ast.Name) or node.id not in hubs:
                continue
            start = hubs[node.id]
            if not isinstance(node.ctx, ast.Load):
                if id(node) in self._string_bound:
                    continue  # the assignment that binds it (`ops = LazyLoader(...)`)
                targets |= self.wide_of(start[1])  # rebound or deleted: unsure
                continue
            attrs: list[str] = []
            current: ast.AST = node
            parent = parents.get(id(current))
            while isinstance(parent, ast.Attribute) and parent.value is current:
                attrs.append(parent.attr)
                current = parent
                parent = parents.get(id(current))
            if not attrs:
                targets |= self.wide_of(start[1])  # the module object used as a value
                continue
            targets |= self.follow(start, attrs)
        return targets

    # --- effects ------------------------------------------------------------------------------

    def effects(self) -> tuple[dict[str, set[str]], set[str]]:
        """Extra narrow edges (receiver -> what it was given), and the wide-only files."""
        extra: dict[str, set[str]] = defaultdict(set)
        wide_only: set[str] = set()
        for file, s in self.scans.items():
            for effect in s.effects:
                receivers, unknown = self.receivers(file, effect)
                if not receivers and not unknown:
                    continue
                refs = self.references(file, effect)
                wide_only.add(file)  # a module that registers at import: today's edges
                if unknown:
                    wide_only |= refs
                for receiver in receivers:
                    extra[receiver] |= refs - {receiver}
        return extra, wide_only

    def _target(self, file: str, expr: ast.expr) -> tuple[str, set[str], str] | None:
        """What a name expression is: ("local-function"|"local-class"|"local"|"repo"|
        "external", the files defining it, its last name); None if it isn't a name."""
        s = self.scans[file]
        chain = _chain(expr)
        if chain is None:
            root = _root(expr)
            if root is None:
                return None
            chain = (root.id, ["?"])  # a call result or subscript: its root decides
        name, attrs = chain
        if not attrs and name in s.functions:
            return ("local-function", {file}, name)
        if not attrs and name in s.classes:
            return ("local-class", {file}, name)
        if name in s.local or name in s.functions or name in s.classes:
            return ("local", {file}, attrs[-1] if attrs else name)
        bound = self.bindings(file).get(name)
        if bound is None:
            return ("external", set(), name)  # a builtin or an unknown name
        files = self.follow(bound, attrs) if bound[0] == "module" else self.files_of(bound)
        last = attrs[-1] if attrs else self._original_name(file, name)
        return ("repo", files, last) if files else ("external", set(), last)

    def _original_name(self, file: str, bound: str) -> str:
        export = self.scans[file].exports.get(bound)
        if export is not None and export[0] == "import" and export[2]:
            return export[2]
        return bound

    def _definition(self, files: Iterable[str], name: str) -> str | None:
        """ "class", "pure" or "impure" for a top-level definition in those files; None if
        it isn't found."""
        kinds = set()
        for f in files:
            s = self.scans.get(f)
            if s is None:
                return None
            if name in s.classes:
                kinds.add("class")
            elif name in s.functions:
                kinds.add("pure" if function_is_pure(s.functions[name]) else "impure")
            elif name in s.local:
                kinds.add("class")  # a module-level object: calling it is like constructing
            else:
                return None
        if not kinds:
            return None
        return "impure" if "impure" in kinds else ("class" if kinds == {"class"} else "pure")

    def receivers(self, file: str, effect: ast.AST) -> tuple[set[str], bool]:
        """The repo files whose state the effect can change, and whether any receiver is
        unknown. Only this module's own data -> nothing."""
        s = self.scans[file]
        receivers: set[str] = set()
        unknown = False

        def call(func: ast.expr, statement: bool) -> None:
            nonlocal unknown
            found = self._target(file, func)
            if found is None:
                unknown = unknown or statement
                return
            kind, files, name = found
            if kind == "local-class":
                return
            if kind == "local-function":
                if not function_is_pure(s.functions[name]):
                    unknown = True
                return
            if kind == "local":  # a method of this module's own object
                return
            if kind == "external":
                unknown = unknown or statement
                return
            definition = self._definition(files, name)
            if definition in ("class", "pure"):
                return
            if isinstance(func, ast.Attribute) and func.attr in MUTATORS:
                owner = self._target(file, func.value)
                if owner is not None and owner[0] in ("local", "local-class"):
                    return
            receivers.update(files)

        def into(target: ast.expr) -> None:
            nonlocal unknown
            found = self._target(file, target)
            if found is None or found[0] == "external":
                unknown = True
            elif found[0] == "repo":
                receivers.update(found[1])

        if isinstance(effect, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if is_python_test_file(file):
                # A test module's decorators (pytest marks and fixtures, mock.patch) change
                # how its own tests run, nothing another module reads.
                return set(), False
            for deco in effect.decorator_list:
                if _decorator_name(deco) in PURE_DECORATORS:
                    continue
                call(deco.func if isinstance(deco, ast.Call) else deco, statement=True)
                if isinstance(deco, ast.Call):
                    for arg in [*deco.args, *(k.value for k in deco.keywords)]:
                        for node in ast.walk(arg):
                            if isinstance(node, ast.Call):
                                call(node.func, statement=False)
            return receivers - {file}, unknown
        if is_python_test_file(file):
            # A test module's own top-level code (parametrize lists, constants) registers
            # nothing, unless it writes into another module: an assignment into one, or a
            # mutating call on one of its objects.
            if isinstance(effect, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = effect.targets if isinstance(effect, ast.Assign) else [effect.target]
                for t in targets:
                    if isinstance(t, (ast.Subscript, ast.Attribute)):
                        into(t)
            for node in ast.walk(effect):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr in MUTATORS):  # fmt: skip
                    call(node.func, statement=False)
            return receivers - {file}, unknown
        statement = isinstance(effect, ast.Expr)
        if isinstance(effect, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = effect.targets if isinstance(effect, ast.Assign) else [effect.target]
            for t in targets:
                if isinstance(t, (ast.Subscript, ast.Attribute)):
                    into(t)
        elif not isinstance(effect, ast.Expr) and not isinstance(effect, ast.expr):
            unknown = True  # a loop, `with`, ... at import time: unsure
        for node in ast.walk(effect):
            if isinstance(node, ast.Call):
                call(node.func, statement=statement and node is getattr(effect, "value", None))
        return receivers - {file}, unknown

    def references(self, file: str, effect: ast.AST) -> set[str]:
        """Every repo file the effect's names refer to, and this module."""
        refs = {file}
        binds = self.bindings(file)
        chained: set[int] = set()  # Name nodes that start an attribute chain
        for node in ast.walk(effect):
            if isinstance(node, ast.Attribute) and not isinstance(node.value, ast.Attribute):
                chain = _chain(node)
                if chain and chain[0] in binds and binds[chain[0]][0] == "module":
                    chained.add(id(node.value))
        for node in ast.walk(effect):
            if isinstance(node, ast.Attribute):
                chain = _chain(node)
                if chain and id(_root(node)) in chained:
                    refs |= self.follow(binds[chain[0]], chain[1])
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                bound = binds.get(node.id)
                if bound is None:
                    continue
                if bound[0] != "module":
                    refs |= self.files_of(bound)
                elif id(node) not in chained:
                    refs |= self.wide_of(bound[1])  # a hub module passed whole
        return refs


def narrow_graph(resolver: Resolver) -> tuple[dict[str, frozenset[str]], frozenset[str]]:
    """``(narrow edges, wide_only)`` for every file the resolver read."""
    extra, wide_only = resolver.effects()
    narrow: dict[str, frozenset[str]] = {}
    for file in resolver.trees:
        targets = resolver.narrow_targets(file) | extra.get(file, set())
        targets.discard(file)
        narrow[file] = frozenset(targets)
    for file, tree in resolver.trees.items():
        if tree is None or file.endswith("__init__.py"):
            wide_only.add(file)
    return narrow, frozenset(wide_only)
