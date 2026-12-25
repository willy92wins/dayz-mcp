from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import unquote


@dataclass(frozen=True)
class RuntimeHttpFinding:
    relative_path: str
    line: int
    function: str
    kind: str


@dataclass(frozen=True)
class RuntimeHttpAllowance:
    owner: str
    reason: str


@dataclass(frozen=True)
class ProcessCreationFinding:
    relative_path: str
    line: int
    function: str
    kind: str


RUNTIME_HTTP_ALLOWLIST = {
    (
        "dayz_mcp/accredited_daemon_transport.py",
        "verified_daemon_http_request",
        "http_request",
    ): RuntimeHttpAllowance(
        owner="H10 authenticated daemon transport",
        reason="Canonical sink performs socket-owner accreditation before request bytes.",
    ),
    (
        "dayz_mcp/accredited_daemon_transport.py",
        "verified_daemon_http_request",
        "authenticated_query",
    ): RuntimeHttpAllowance(
        owner="H10 authenticated daemon transport",
        reason="Canonical sink forms the authenticated query only after accreditation.",
    ),
    (
        "dayz_mcp/accredited_keepalive.py",
        "_transmit",
        "http_request",
    ): RuntimeHttpAllowance(
        owner="client accredited keepalive",
        reason=(
            "Sends on a socket the sealed transport already accredited, or on "
            "the first use of that socket after the sealed identity check. "
            "The query key is the same client credential."
        ),
    ),
    (
        "dayz_mcp/orphan_guard.py",
        "probe_listener_responsive",
        "urlopen",
    ): RuntimeHttpAllowance(
        owner="H10 unauthenticated listener probe",
        reason="Nominal liveness probe sends no API key, identity, lease, or body.",
    ),
}

_HTTP_CALLABLES = frozenset(
    {
        "http.client.HTTPConnection",
        "http.client.HTTPSConnection",
        "urllib.parse.urlencode",
        "urllib.request.Request",
        "urllib.request.urlopen",
    }
)
_HTTP_MODULES = frozenset({"http.client", "urllib.parse", "urllib.request"})
_BOUND_HTTP_REQUEST = "http.client.<bound-request>"
_DYNAMIC_HTTP_CALLABLE = "<dynamic-http-callable>"
_POSSIBLE_HTTP_REQUEST = "<possible-http-request>"
_URL_OPENER = "urllib.request.<opener>"
_KEY_MAPPING_TAINT = "\0key-mapping\0"
_AUTHENTICATED_QUERY = re.compile(r"[?&]key(?:=|&|$)", re.IGNORECASE)
_PRODUCTIVE_ROOT_MODULES = frozenset(
    {
        "dayz_mcp.admin_cli",
        "dayz_mcp.doctor",
        "dayz_mcp.lifecycle_cli",
        "dayz_mcp.server",
    }
)


def _attribute_name(node: ast.AST) -> str | None:
    parts: list[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
        return ".".join(reversed(parts))
    return None


class _HttpVisitor(ast.NodeVisitor):
    def __init__(
        self,
        relative_path: str,
        module: str,
        external_aliases: dict[str, str] | None = None,
    ) -> None:
        self.relative_path = relative_path
        self.module = module
        self.external_aliases = external_aliases or {}
        prefix = f"{module}."
        local_aliases = {
            qualified[len(prefix) :]: value
            for qualified, value in self.external_aliases.items()
            if qualified.startswith(prefix)
            and "." not in qualified[len(prefix) :]
        }
        self.alias_scopes: list[dict[str, str]] = [local_aliases]
        self.text_scopes: list[dict[str, str]] = [{}]
        self.connection_scopes: list[set[str]] = [set()]
        self.class_stack: list[str] = []
        self.function_stack: list[str] = []
        self.findings: list[RuntimeHttpFinding] = []
        self._finding_keys: set[tuple[int, str, str]] = set()
        self._allowance_uses: dict[tuple[str, str, str], int] = {}

    @property
    def function(self) -> str:
        scope = self.class_stack + self.function_stack
        return ".".join(scope) if scope else "<module>"

    @property
    def aliases(self) -> dict[str, str]:
        return self.alias_scopes[-1]

    @property
    def text_bindings(self) -> dict[str, str]:
        return self.text_scopes[-1]

    @property
    def connections(self) -> set[str]:
        return self.connection_scopes[-1]

    def _resolve_name(self, node: ast.AST) -> str | None:
        if isinstance(node, ast.NamedExpr):
            return self._callable_alias_marker(node.value) or self._resolve_name(
                node.value
            )
        name = _attribute_name(node)
        if name is None:
            return None
        head, separator, tail = name.partition(".")
        resolved = self.aliases.get(head, head)
        resolved += separator + tail if separator else ""
        visited: set[str] = set()
        while resolved in self.external_aliases and resolved not in visited:
            visited.add(resolved)
            resolved = self.external_aliases[resolved]
        return resolved

    def _allowed(self, kind: str) -> bool:
        key = (
            self.relative_path,
            self.function,
            kind,
        )
        if key not in RUNTIME_HTTP_ALLOWLIST:
            return False
        uses = self._allowance_uses.get(key, 0)
        self._allowance_uses[key] = uses + 1
        return uses == 0

    def _record(self, node: ast.AST, kind: str, *, force: bool = False) -> None:
        if self._allowed(kind) and not force:
            return
        line = int(getattr(node, "lineno", 0))
        key = (line, self.function, kind)
        if key in self._finding_keys:
            return
        self._finding_keys.add(key)
        self.findings.append(
            RuntimeHttpFinding(self.relative_path, line, self.function, kind)
        )

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.asname:
                self.aliases[alias.asname] = alias.name
            else:
                head = alias.name.split(".", 1)[0]
                self.aliases.setdefault(head, head)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        imported = _import_from_module(
            self.module,
            node,
            is_package=self.relative_path.endswith("/__init__.py"),
        )
        for alias in node.names:
            if alias.name == "*":
                if imported in _HTTP_MODULES or imported.startswith("urllib"):
                    self._record(node, "dynamic_http", force=True)
                continue
            self.aliases[alias.asname or alias.name] = f"{imported}.{alias.name}"

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.class_stack.append(node.name)
        self.alias_scopes.append(dict(self.aliases))
        self.text_scopes.append(dict(self.text_bindings))
        self.generic_visit(node)
        self.text_scopes.pop()
        self.alias_scopes.pop()
        self.class_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.function_stack.append(node.name)
        self.alias_scopes.append(dict(self.aliases))
        self.text_scopes.append(dict(self.text_bindings))
        self.connection_scopes.append(set())
        self._drop_function_local_aliases(node)
        if self._probe_violates_nominal_grammar(node):
            self._record(node, "sensitive_probe", force=True)
        self.generic_visit(node)
        self.connection_scopes.pop()
        self.text_scopes.pop()
        self.alias_scopes.pop()
        self.function_stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.function_stack.append(node.name)
        self.alias_scopes.append(dict(self.aliases))
        self.text_scopes.append(dict(self.text_bindings))
        self.connection_scopes.append(set())
        self._drop_function_local_aliases(node)
        if self._probe_violates_nominal_grammar(node):
            self._record(node, "sensitive_probe", force=True)
        self.generic_visit(node)
        self.connection_scopes.pop()
        self.text_scopes.pop()
        self.alias_scopes.pop()
        self.function_stack.pop()

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self.function_stack.append("<lambda>")
        self.alias_scopes.append(dict(self.aliases))
        self.text_scopes.append(dict(self.text_bindings))
        self.connection_scopes.append(set())
        self._drop_binding_names(self._argument_names(node.args))
        self.generic_visit(node)
        self.connection_scopes.pop()
        self.text_scopes.pop()
        self.alias_scopes.pop()
        self.function_stack.pop()

    @staticmethod
    def _argument_names(arguments: ast.arguments) -> set[str]:
        names = {
            argument.arg
            for argument in (
                list(arguments.posonlyargs)
                + list(arguments.args)
                + list(arguments.kwonlyargs)
            )
        }
        if arguments.vararg is not None:
            names.add(arguments.vararg.arg)
        if arguments.kwarg is not None:
            names.add(arguments.kwarg.arg)
        return names

    def _drop_binding_names(self, names: set[str]) -> None:
        for name in names:
            self.aliases.pop(name, None)
            self.text_bindings.pop(name, None)

    def _drop_function_local_aliases(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> None:
        local_names = self._argument_names(node.args)

        class LocalStoreCollector(ast.NodeVisitor):
            def __init__(self) -> None:
                self.names: set[str] = set()

            def visit_Name(self, child: ast.Name) -> None:
                if isinstance(child.ctx, ast.Store):
                    self.names.add(child.id)

            def visit_FunctionDef(self, child: ast.FunctionDef) -> None:
                return

            def visit_AsyncFunctionDef(self, child: ast.AsyncFunctionDef) -> None:
                return

            def visit_ClassDef(self, child: ast.ClassDef) -> None:
                return

            def visit_Lambda(self, child: ast.Lambda) -> None:
                return

            def _visit_comprehension(self, child: ast.AST) -> None:
                generators = getattr(child, "generators", ())
                if generators:
                    self.visit(generators[0].iter)

            visit_ListComp = _visit_comprehension
            visit_SetComp = _visit_comprehension
            visit_DictComp = _visit_comprehension
            visit_GeneratorExp = _visit_comprehension

        collector = LocalStoreCollector()
        for statement in node.body:
            collector.visit(statement)
        local_names.update(collector.names)
        self._drop_binding_names(local_names)

    @staticmethod
    def _targets(node: ast.Assign | ast.AnnAssign) -> list[ast.expr]:
        if isinstance(node, ast.Assign):
            return list(node.targets)
        return [node.target]

    def _callable_alias_marker(self, value: ast.AST | None) -> str | None:
        if value is None:
            return None
        if isinstance(value, (ast.Starred, ast.NamedExpr)):
            return self._callable_alias_marker(value.value)
        if (
            isinstance(value, ast.Call)
            and self._resolve_name(value.func) == "urllib.request.build_opener"
        ):
            return _URL_OPENER
        if isinstance(value, ast.Call) and self._resolve_name(value.func) == "getattr":
            return _DYNAMIC_HTTP_CALLABLE
        request_attributes = [
            child
            for child in ast.walk(value)
            if isinstance(child, ast.Attribute) and child.attr == "request"
        ]
        if request_attributes:
            definite = any(
                (
                    (owner := _attribute_name(attribute.value)) is not None
                    and owner in self.connections
                )
                or (
                    isinstance(attribute.value, ast.Call)
                    and self._resolve_name(attribute.value.func)
                    in {
                        "http.client.HTTPConnection",
                        "http.client.HTTPSConnection",
                    }
                )
                for attribute in request_attributes
            )
            return _BOUND_HTTP_REQUEST if definite else _POSSIBLE_HTTP_REQUEST
        if not isinstance(value, (ast.Name, ast.Attribute)):
            return None
        resolved = self._resolve_name(value)
        if resolved in _HTTP_CALLABLES | _HTTP_MODULES | {
            _BOUND_HTTP_REQUEST,
            _DYNAMIC_HTTP_CALLABLE,
            _POSSIBLE_HTTP_REQUEST,
            _URL_OPENER,
        }:
            return resolved
        if (
            isinstance(resolved, str)
            and resolved not in _HTTP_MODULES
            and resolved.endswith(".request")
        ):
            return _POSSIBLE_HTTP_REQUEST
        return None

    def _track_callable_alias_assignment(
        self, node: ast.Assign | ast.AnnAssign
    ) -> None:
        marker = self._callable_alias_marker(node.value)
        for target in self._targets(node):
            if isinstance(target, ast.Name):
                if marker is None:
                    self.aliases.pop(target.id, None)
                else:
                    self.aliases[target.id] = marker

    def _track_connection_assignment(
        self, node: ast.Assign | ast.AnnAssign
    ) -> None:
        value = node.value
        if value is None:
            return
        is_connection = (
            isinstance(value, ast.Call)
            and self._resolve_name(value.func)
            in {
                "http.client.HTTPConnection",
                "http.client.HTTPSConnection",
            }
        ) or ((_attribute_name(value) or "") in self.connections)
        if not is_connection:
            return
        for target in self._targets(node):
            target_name = _attribute_name(target)
            if target_name is not None:
                self.connections.add(target_name)

    def _assigned_text(self, value: ast.AST | None) -> str:
        if value is None:
            return ""
        text = self._constant_text_with_bindings(value, self.text_bindings)
        if self._contains_key_mapping(value):
            return _KEY_MAPPING_TAINT
        elif (
            isinstance(value, ast.Call)
            and self._resolve_name(value.func) == "urllib.parse.urlencode"
        ):
            encoded_input = "".join(
                self._constant_text_with_bindings(item, self.text_bindings)
                for item in (
                    list(value.args) + [keyword.value for keyword in value.keywords]
                )
            ).casefold()
            if (
                self._contains_key_mapping(value)
                or _KEY_MAPPING_TAINT in encoded_input
            ):
                return "key="
        return text

    def _bind_text_targets(self, targets: list[ast.expr], text: str) -> None:
        for target in targets:
            if isinstance(target, ast.Name):
                self.text_bindings[target.id] = text
            elif (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name)
                and isinstance(target.slice, ast.Constant)
                and target.slice.value == "key"
            ):
                self.text_bindings[target.value.id] = _KEY_MAPPING_TAINT

    def _track_text_assignment(
        self, node: ast.Assign | ast.AnnAssign
    ) -> None:
        self._bind_text_targets(self._targets(node), self._assigned_text(node.value))

    def visit_Assign(self, node: ast.Assign) -> None:
        self._track_connection_assignment(node)
        self._track_callable_alias_assignment(node)
        self._track_text_assignment(node)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._track_connection_assignment(node)
        self._track_callable_alias_assignment(node)
        self._track_text_assignment(node)
        self.generic_visit(node)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        if isinstance(node.target, ast.Name):
            marker = self._callable_alias_marker(node.value)
            if marker is None:
                self.aliases.pop(node.target.id, None)
            else:
                self.aliases[node.target.id] = marker
            self.text_bindings[node.target.id] = self._assigned_text(node.value)
        self.visit(node.value)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if isinstance(node.target, ast.Name):
            self.aliases.pop(node.target.id, None)
            previous = self.text_bindings.get(node.target.id, "")
            self.text_bindings[node.target.id] = previous + self._assigned_text(
                node.value
            )
        else:
            self._bind_text_targets([node.target], self._assigned_text(node.value))
        self.generic_visit(node)

    @staticmethod
    def _target_names(target: ast.AST) -> set[str]:
        return {
            child.id
            for child in ast.walk(target)
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store)
        }

    def _bind_comprehension_target(
        self,
        target: ast.AST,
        marker: str | None,
        text: str,
    ) -> None:
        names = self._target_names(target)
        self._drop_binding_names(names)
        self.connections.difference_update(names)
        for name in names:
            if marker is not None:
                self.aliases[name] = marker
            if text:
                self.text_bindings[name] = text

    @staticmethod
    def _comprehension_namedexpr_names(node: ast.AST) -> set[str]:
        class NamedExprCollector(ast.NodeVisitor):
            def __init__(self) -> None:
                self.names: set[str] = set()

            def visit_NamedExpr(self, expression: ast.NamedExpr) -> None:
                if isinstance(expression.target, ast.Name):
                    self.names.add(expression.target.id)
                self.visit(expression.value)

            def visit_Lambda(self, expression: ast.Lambda) -> None:
                return

            def visit_FunctionDef(self, statement: ast.FunctionDef) -> None:
                return

            def visit_AsyncFunctionDef(self, statement: ast.AsyncFunctionDef) -> None:
                return

            def visit_ClassDef(self, statement: ast.ClassDef) -> None:
                return

        collector = NamedExprCollector()
        collector.visit(node)
        return collector.names

    def _visit_comprehension(
        self,
        node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp,
        results: tuple[ast.AST, ...],
    ) -> None:
        first = node.generators[0]
        self.visit(first.iter)
        first_marker = self._callable_alias_marker(first.iter)
        first_text = self._constant_text_with_bindings(
            first.iter, self.text_bindings
        )
        self.alias_scopes.append(dict(self.aliases))
        self.text_scopes.append(dict(self.text_bindings))
        self.connection_scopes.append(set(self.connections))
        self._bind_comprehension_target(first.target, first_marker, first_text)
        self.visit(first.target)
        for condition in first.ifs:
            self.visit(condition)
        for generator in node.generators[1:]:
            self.visit(generator.iter)
            marker = self._callable_alias_marker(generator.iter)
            text = self._constant_text_with_bindings(
                generator.iter, self.text_bindings
            )
            self._bind_comprehension_target(generator.target, marker, text)
            self.visit(generator.target)
            for condition in generator.ifs:
                self.visit(condition)
        for result in results:
            self.visit(result)
        export_names = self._comprehension_namedexpr_names(node)
        exported_aliases = {
            name: self.aliases[name] for name in export_names if name in self.aliases
        }
        exported_text = {
            name: self.text_bindings.get(name, "") for name in export_names
        }
        self.connection_scopes.pop()
        self.text_scopes.pop()
        self.alias_scopes.pop()
        for name in export_names:
            if name in exported_aliases:
                self.aliases[name] = exported_aliases[name]
            else:
                self.aliases.pop(name, None)
            self.text_bindings[name] = exported_text[name]

    @staticmethod
    def _merge_alias_states(*states: dict[str, str]) -> dict[str, str]:
        merged: dict[str, str] = {}
        priority = {
            "urllib.request.urlopen": 0,
            "urllib.request.Request": 1,
            _BOUND_HTTP_REQUEST: 2,
            _DYNAMIC_HTTP_CALLABLE: 3,
            _POSSIBLE_HTTP_REQUEST: 4,
            _URL_OPENER: 5,
        }
        for name in set().union(*(state.keys() for state in states)):
            values = [state[name] for state in states if name in state]
            merged[name] = min(values, key=lambda value: (priority.get(value, 6), value))
        return merged

    @staticmethod
    def _merge_text_states(*states: dict[str, str]) -> dict[str, str]:
        merged: dict[str, str] = {}
        for name in set().union(*(state.keys() for state in states)):
            values = list(dict.fromkeys(state[name] for state in states if name in state))
            merged[name] = "\0".join(value for value in values if value)
        return merged

    def visit_If(self, node: ast.If) -> None:
        self.visit(node.test)
        base_aliases = dict(self.alias_scopes[-1])
        base_text = dict(self.text_scopes[-1])
        base_connections = set(self.connection_scopes[-1])

        def visit_branch(statements: list[ast.stmt]) -> tuple[dict[str, str], dict[str, str], set[str]]:
            self.alias_scopes[-1] = dict(base_aliases)
            self.text_scopes[-1] = dict(base_text)
            self.connection_scopes[-1] = set(base_connections)
            for statement in statements:
                self.visit(statement)
            return (
                dict(self.alias_scopes[-1]),
                dict(self.text_scopes[-1]),
                set(self.connection_scopes[-1]),
            )

        body_aliases, body_text, body_connections = visit_branch(node.body)
        if node.orelse:
            else_aliases, else_text, else_connections = visit_branch(node.orelse)
        else:
            else_aliases = base_aliases
            else_text = base_text
            else_connections = base_connections

        self.alias_scopes[-1] = self._merge_alias_states(body_aliases, else_aliases)
        self.text_scopes[-1] = self._merge_text_states(body_text, else_text)
        self.connection_scopes[-1] = body_connections | else_connections

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comprehension(node, (node.elt,))

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comprehension(node, (node.elt,))

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comprehension(node, (node.key, node.value))

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comprehension(node, (node.elt,))

    def _contains_key_mapping(self, node: ast.AST) -> bool:
        for child in ast.walk(node):
            if isinstance(child, ast.Dict) and any(
                isinstance(key, ast.Constant) and key.value == "key"
                for key in child.keys
            ):
                return True
            if (
                isinstance(child, ast.Call)
                and self._resolve_name(child.func) == "dict"
                and any(keyword.arg == "key" for keyword in child.keywords)
            ):
                return True
        return False

    @classmethod
    def _constant_text(cls, node: ast.AST) -> str:
        if isinstance(node, (ast.Starred, ast.NamedExpr)):
            return cls._constant_text(node.value)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.FormattedValue):
            return ""
        if isinstance(node, ast.JoinedStr):
            return "".join(cls._constant_text(value) for value in node.values)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return cls._constant_text(node.left) + cls._constant_text(node.right)
        if isinstance(node, ast.IfExp):
            return cls._constant_text(node.body) + cls._constant_text(node.orelse)
        if isinstance(node, ast.BoolOp):
            return "".join(cls._constant_text(value) for value in node.values)
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return "".join(cls._constant_text(value) for value in node.elts)
        return ""

    @classmethod
    def _constant_text_with_bindings(
        cls, node: ast.AST, bindings: dict[str, str]
    ) -> str:
        if isinstance(node, (ast.Starred, ast.NamedExpr)):
            return cls._constant_text_with_bindings(node.value, bindings)
        if isinstance(node, ast.Name):
            return bindings.get(node.id, "")
        if isinstance(node, ast.JoinedStr):
            return "".join(
                cls._constant_text_with_bindings(value, bindings)
                for value in node.values
            )
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return cls._constant_text_with_bindings(
                node.left, bindings
            ) + cls._constant_text_with_bindings(node.right, bindings)
        if isinstance(node, ast.IfExp):
            return cls._constant_text_with_bindings(
                node.body, bindings
            ) + cls._constant_text_with_bindings(node.orelse, bindings)
        if isinstance(node, ast.BoolOp):
            return "".join(
                cls._constant_text_with_bindings(value, bindings)
                for value in node.values
            )
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return "".join(
                cls._constant_text_with_bindings(value, bindings)
                for value in node.elts
            )
        return cls._constant_text(node)

    def _contains_authenticated_query(self, node: ast.Call) -> bool:
        values = list(node.args) + [keyword.value for keyword in node.keywords]
        static = "".join(
            self._constant_text_with_bindings(value, self.text_bindings)
            for value in values
        )
        return _AUTHENTICATED_QUERY.search(unquote(static)) is not None

    @staticmethod
    def _has_http_call_shape(node: ast.Call) -> bool:
        return (
            len(node.args) >= 2
            or any(isinstance(argument, ast.Starred) for argument in node.args)
            or any(
                keyword.arg is None or keyword.arg in {"method", "url"}
                for keyword in node.keywords
            )
        )

    @staticmethod
    def _has_sensitive_body(node: ast.Call) -> bool:
        if len(node.args) >= 2 and not (
            isinstance(node.args[1], ast.Constant) and node.args[1].value is None
        ):
            return True
        return any(
            keyword.arg in {"body", "data"}
            and not (
                isinstance(keyword.value, ast.Constant)
                and keyword.value.value is None
            )
            for keyword in node.keywords
        )

    @staticmethod
    def _same_scope_nodes(
        node: ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> tuple[ast.AST, ...]:
        nested_scopes = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)

        def descend(current: ast.AST):
            if isinstance(current, nested_scopes):
                return
            yield current
            for child in ast.iter_child_nodes(current):
                yield from descend(child)

        statements = (
            node.body[1:]
            if ast.get_docstring(node, clean=False) is not None
            else node.body
        )
        return tuple(
            child
            for statement in statements
            for child in descend(statement)
        )

    @staticmethod
    def _is_nominal_probe_url(node: ast.AST) -> bool:
        if not isinstance(node, ast.JoinedStr) or len(node.values) != 5:
            return False
        prefix, host, separator, port, suffix = node.values
        if not (
            isinstance(prefix, ast.Constant)
            and prefix.value == "http://"
            and isinstance(separator, ast.Constant)
            and separator.value == ":"
            and isinstance(suffix, ast.Constant)
            and suffix.value == "/status"
        ):
            return False
        if not (
            isinstance(host, ast.FormattedValue)
            and host.conversion == -1
            and host.format_spec is None
            and isinstance(host.value, ast.Name)
            and host.value.id == "host"
        ):
            return False
        return (
            isinstance(port, ast.FormattedValue)
            and port.conversion == -1
            and port.format_spec is None
            and isinstance(port.value, ast.Call)
            and isinstance(port.value.func, ast.Name)
            and port.value.func.id == "int"
            and len(port.value.args) == 1
            and isinstance(port.value.args[0], ast.Name)
            and port.value.args[0].id == "port"
            and not port.value.keywords
        )

    @staticmethod
    def _is_nominal_probe_urlopen(node: ast.Call) -> bool:
        return (
            len(node.args) == 1
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "url"
            and len(node.keywords) == 1
            and node.keywords[0].arg == "timeout"
            and isinstance(node.keywords[0].value, ast.Name)
            and node.keywords[0].value.id == "timeout"
        )

    def _probe_violates_nominal_grammar(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> bool:
        if (
            self.relative_path != "dayz_mcp/orphan_guard.py"
            or node.name != "probe_listener_responsive"
            or self.class_stack
            or self.function_stack != ["probe_listener_responsive"]
        ):
            return False
        if not isinstance(node, ast.FunctionDef):
            return True
        if (
            node.args.posonlyargs
            or [argument.arg for argument in node.args.args] != ["port"]
            or [argument.arg for argument in node.args.kwonlyargs]
            != ["timeout", "host"]
            or node.args.vararg is not None
            or node.args.kwarg is not None
        ):
            return True
        timeout_default, host_default = node.args.kw_defaults
        if (
            node.args.defaults
            or not isinstance(timeout_default, ast.Constant)
            or type(timeout_default.value) is not float
            or timeout_default.value != 1.0
            or not isinstance(host_default, ast.Constant)
            or type(host_default.value) is not str
            or host_default.value != "127.0.0.1"
        ):
            return True
        nodes = self._same_scope_nodes(node)
        assignments = [
            child
            for child in nodes
            if isinstance(child, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr))
        ]
        if len(assignments) != 1 or assignments[0] not in node.body:
            return True
        assignment = assignments[0]
        if not isinstance(assignment, ast.Assign):
            return True
        targets = self._targets(assignment)
        if not (
            len(targets) == 1
            and isinstance(targets[0], ast.Name)
            and targets[0].id == "url"
            and self._is_nominal_probe_url(assignment.value)
        ):
            return True
        if any(
            isinstance(child, (ast.Dict, ast.DictComp, ast.IfExp, ast.BoolOp, ast.Subscript))
            for child in nodes
        ):
            return True
        for child in nodes:
            if not isinstance(child, ast.Constant) or not isinstance(child.value, str):
                continue
            text = child.value.casefold()
            if any(
                marker in text
                for marker in ("?", "&", "#", "key", "token", "identity", "lease")
            ):
                return True
        calls = [child for child in nodes if isinstance(child, ast.Call)]
        urlopens = [
            call
            for call in calls
            if self._resolve_name(call.func) == "urllib.request.urlopen"
        ]
        if len(urlopens) != 1 or not self._is_nominal_probe_urlopen(urlopens[0]):
            return True
        for call in calls:
            name = self._resolve_name(call.func)
            if name in {"dict", "urllib.parse.urlencode", "urllib.request.Request"}:
                return True
            if (
                name in {_BOUND_HTTP_REQUEST, _DYNAMIC_HTTP_CALLABLE}
                and self._has_http_call_shape(call)
            ):
                return True
            if isinstance(call.func, ast.Attribute) and call.func.attr == "request":
                return True
            if (
                isinstance(call.func, ast.Call)
                and self._resolve_name(call.func.func) == "getattr"
                and self._has_http_call_shape(call)
            ):
                return True
            if name == "urllib.request.urlopen" and call in urlopens:
                continue
            if (
                name == "int"
                and len(call.args) == 1
                and not call.keywords
                and (
                    isinstance(call.args[0], ast.Name)
                    and call.args[0].id == "port"
                    or isinstance(call.args[0], ast.Attribute)
                    and isinstance(call.args[0].value, ast.Name)
                    and call.args[0].value.id == "response"
                    and call.args[0].attr == "status"
                )
            ):
                continue
            if (
                isinstance(call.func, ast.Attribute)
                and call.func.attr == "close"
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == "exc"
                and not call.args
                and not call.keywords
            ):
                continue
            return True
        return False

    def visit_Call(self, node: ast.Call) -> None:
        name = self._resolve_name(node.func)
        direct_request = (
            isinstance(node.func, ast.Attribute) and node.func.attr == "request"
        )
        direct_owner = (
            _attribute_name(node.func.value)
            if isinstance(node.func, ast.Attribute)
            else None
        )
        tracked_direct_request = direct_request and direct_owner in self.connections
        resolved_request_alias = (
            not direct_request
            and isinstance(name, str)
            and name.endswith(".request")
        )
        http_shape = self._has_http_call_shape(node)
        dynamic_getattr = (
            isinstance(node.func, ast.Call)
            and self._resolve_name(node.func.func) == "getattr"
            and http_shape
        )
        low_level_http = (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in {"putrequest", "putheader", "endheaders", "send"}
            and direct_owner in self.connections
        )
        embedded_bound_request = any(
            isinstance(child, ast.Attribute)
            and child.attr == "request"
            and (_attribute_name(child.value) or "") in self.connections
            for child in ast.walk(node.func)
        )
        opener_call = name == f"{_URL_OPENER}.open" or (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "open"
            and isinstance(node.func.value, ast.Call)
            and self._resolve_name(node.func.value.func)
            == "urllib.request.build_opener"
        )
        dynamic_import = (
            name == "__import__"
            and bool(node.args)
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and node.args[0].value
            in {"http.client", "urllib", "urllib.parse", "urllib.request"}
        )
        if name == "urllib.request.urlopen":
            self._record(node, "urlopen")
        if name in {"urllib.request.Request", "urllib.request.urlopen"}:
            if self._has_sensitive_body(node):
                self._record(node, "sensitive_body")
        query_sink = (
            name in _HTTP_CALLABLES
            or tracked_direct_request
            or (direct_request and http_shape)
            or (resolved_request_alias and http_shape)
            or dynamic_getattr
            or (
                name
                in {
                    _BOUND_HTTP_REQUEST,
                    _DYNAMIC_HTTP_CALLABLE,
                    _POSSIBLE_HTTP_REQUEST,
                }
                and (name == _BOUND_HTTP_REQUEST or http_shape)
            )
            or low_level_http
            or opener_call
        )
        if query_sink and self._contains_authenticated_query(node):
            self._record(node, "authenticated_query")
        if name == _BOUND_HTTP_REQUEST:
            self._record(node, "http_request")
        elif name == _DYNAMIC_HTTP_CALLABLE and http_shape:
            self._record(node, "dynamic_http")
        elif name == _POSSIBLE_HTTP_REQUEST and http_shape:
            self._record(node, "http_request")
        elif resolved_request_alias and http_shape:
            self._record(node, "http_request")
        elif name == "urllib.parse.urlencode" and self._contains_key_mapping(node):
            self._record(node, "authenticated_query")
        elif tracked_direct_request or (direct_request and http_shape):
            self._record(node, "http_request")
        elif low_level_http or embedded_bound_request:
            self._record(node, "http_request")
        if dynamic_getattr or opener_call or dynamic_import:
            self._record(node, "dynamic_http")
        self.generic_visit(node)


def _module_name(tools_dir: Path, path: Path) -> str:
    relative = path.relative_to(tools_dir).with_suffix("")
    parts = list(relative.parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _import_from_module(
    module: str,
    node: ast.ImportFrom,
    *,
    is_package: bool = False,
) -> str:
    if not node.level:
        return node.module or ""
    package = module if is_package else module.rpartition(".")[0]
    base_parts = package.split(".") if package else []
    trim = max(0, node.level - 1)
    if trim:
        base_parts = base_parts[:-trim]
    return ".".join(
        part for part in (".".join(base_parts), node.module or "") if part
    )


def _imported_modules(
    tree: ast.Module, module: str, available: frozenset[str]
) -> set[str]:
    dependencies: set[str] = set()
    is_package = any(name.startswith(f"{module}.") for name in available)
    type_checking_names = {
        alias.asname or alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module == "typing"
        for alias in node.names
        if alias.name == "TYPE_CHECKING"
    }
    typing_module_names = {
        alias.asname or alias.name
        for node in tree.body
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == "typing"
    }
    rebound_names = {
        node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    }
    rebound_names.update(
        node.arg for node in ast.walk(tree) if isinstance(node, ast.arg)
    )
    rebound_names.update(
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    )
    trusted_type_checking_names = type_checking_names - rebound_names
    trusted_typing_module_names = typing_module_names - rebound_names

    def is_type_checking_only(node: ast.AST) -> bool:
        return bool(
            isinstance(node, ast.Name)
            and node.id in trusted_type_checking_names
            or isinstance(node, ast.Attribute)
            and node.attr == "TYPE_CHECKING"
            and isinstance(node.value, ast.Name)
            and node.value.id in trusted_typing_module_names
        )

    class RuntimeImportCollector(ast.NodeVisitor):
        def visit_If(self, node: ast.If) -> None:
            if is_type_checking_only(node.test):
                for statement in node.orelse:
                    self.visit(statement)
                return
            self.generic_visit(node)

        def visit_Import(self, node: ast.Import) -> None:
            for alias in node.names:
                if alias.name in available:
                    dependencies.add(alias.name)

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            imported = _import_from_module(module, node, is_package=is_package)
            candidates = [imported]
            candidates.extend(
                f"{imported}.{alias.name}" for alias in node.names if imported
            )
            dependencies.update(
                candidate for candidate in candidates if candidate in available
            )

    RuntimeImportCollector().visit(tree)
    return dependencies


def _runtime_sources(tools_dir: Path) -> tuple[Path, ...]:
    package = tools_dir / "dayz_mcp"
    sources = list(package.rglob("*.py")) if package.is_dir() else []
    modules = {_module_name(tools_dir, path): path for path in sources}
    available = frozenset(modules)
    roots = {name for name in _PRODUCTIVE_ROOT_MODULES if name in modules}
    if not roots:
        selected = set(modules)
    else:
        selected: set[str] = set()
        pending = list(roots)
        while pending:
            name = pending.pop()
            if name in selected:
                continue
            selected.add(name)
            try:
                tree = ast.parse(
                    modules[name].read_text(encoding="utf-8"),
                    filename=str(modules[name]),
                )
            except (OSError, UnicodeError, SyntaxError):
                continue
            pending.extend(_imported_modules(tree, name, available) - selected)
    return tuple(
        sorted(
            (modules[name] for name in selected),
            key=lambda path: path.as_posix().casefold(),
        )
    )


def _module_aliases(
    module: str,
    tree: ast.Module,
    *,
    is_package: bool = False,
) -> dict[str, str]:
    local: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                local[alias.asname or alias.name.split(".", 1)[0]] = (
                    alias.name if alias.asname else alias.name.split(".", 1)[0]
                )
        elif isinstance(node, ast.ImportFrom):
            imported = _import_from_module(
                module, node, is_package=is_package
            )
            for alias in node.names:
                if alias.name != "*":
                    local[alias.asname or alias.name] = f"{imported}.{alias.name}"
    changed = True
    while changed:
        changed = False
        for node in tree.body:
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            value = node.value
            if not isinstance(value, (ast.Name, ast.Attribute)):
                continue
            raw = _attribute_name(value)
            if raw is None:
                continue
            head, separator, tail = raw.partition(".")
            resolved = local.get(head, head) + (separator + tail if separator else "")
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and local.get(target.id) != resolved:
                    local[target.id] = resolved
                    changed = True
    return {f"{module}.{name}": value for name, value in local.items()}


def audit_runtime_http(tools_dir: Path) -> tuple[RuntimeHttpFinding, ...]:
    tools_dir = Path(tools_dir)
    findings: list[RuntimeHttpFinding] = []
    parsed: list[tuple[Path, str, ast.Module]] = []
    for path in _runtime_sources(tools_dir):
        relative = path.relative_to(tools_dir).as_posix()
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
        except (OSError, UnicodeError, SyntaxError):
            findings.append(
                RuntimeHttpFinding(relative, 0, "<module>", "parse_error")
            )
            continue
        parsed.append((path, relative, tree))
    external_aliases: dict[str, str] = {}
    for path, _relative, tree in parsed:
        external_aliases.update(
            _module_aliases(
                _module_name(tools_dir, path),
                tree,
                is_package=path.name == "__init__.py",
            )
        )
    for path, relative, tree in parsed:
        visitor = _HttpVisitor(
            relative,
            _module_name(tools_dir, path),
            external_aliases,
        )
        visitor.visit(tree)
        findings.extend(visitor.findings)
    return tuple(
        sorted(
            findings,
            key=lambda item: (
                item.relative_path.casefold(),
                item.line,
                item.function,
                item.kind,
            ),
        )
    )


# linux_launcher.launch_registered_linux: the relay that replaces the native PE
# off Windows (see _ProcessCreationVisitor._is_canonical_linux_relay_popen).
_LINUX_RELAY_FUNCTIONS = frozenset({"_supervise_worker", "_run_lifecycle_child"})
_LINUX_BUILD_FUNCTIONS = frozenset({"run_addon_builder"})
# Per audited file: the argv builder and the environment builder the one canonical
# Popen must call. Both must be single, undecorated top-level defs of that file.
_LINUX_POPEN_BUILDERS = {
    "dayz_mcp/linux_launcher.py": ("_host_argv", "_child_environment"),
    "dayz_mcp/linux_build.py": ("build_argv", "build_environment"),
}
# The only Popen keywords the canonical calls may pass. Everything that chooses or
# changes what runs (shell, executable, preexec_fn, user/group, process_group, ...)
# is outside this set, and so is a **mapping, whose keys the audit cannot see.
_LINUX_POPEN_KEYWORDS = frozenset(
    {"stdin", "stdout", "stderr", "env", "close_fds", "cwd", "pass_fds", "start_new_session"}
)
_LINUX_CHILD_EXTRA_ENV_KEYS = frozenset(
    {
        "DAYZ_MCP_CANCEL_HANDLE",
        "DAYZ_MCP_CLIENT_ID_JSON",
        "DAYZ_MCP_LEASE_TOKEN",
        "DAYZ_MCP_NORMAL_POLICY_JSON",
    }
)
_HOST_PATHS = frozenset(
    {"dayz_mcp/linux_worker_host.py", "dayz_mcp/windows_worker_host.py"}
)
_HOST_EXEC_FUNCTIONS = frozenset({"_SealedModuleFinder.exec_module", "_load_app_main"})
# Reviewed builder sources (option (a)): each builder and every module-level
# constant it reads must be AST-equal to the text below, so a changed builder
# body or a widened constant is a finding even when the call shape is kept.
_REVIEWED_BUILDERS = {
    ("dayz_mcp/linux_launcher.py", "_host_argv"): (
        "def _host_argv(bundle: VerifiedLinuxBundle, *, lifecycle: bool) -> list[str]:\n"
        "    argv = [sys.executable, '-I', '-S', '-c', bundle.host_source.decode('utf-8'),"
        " '--bundle', str(bundle.root), '--app-sha256', bundle.app_sha256]\n"
        "    if lifecycle:\n"
        "        argv.append('--lifecycle-child')\n"
        "    return argv\n"
    ),
    ("dayz_mcp/linux_launcher.py", "_child_environment"): (
        "def _child_environment(extra: dict[str, str]) -> dict[str, str]:\n"
        "    if not set(extra) <= _CHILD_EXTRA_ENV_KEYS:\n"
        "        raise ValueError('child_environment_extra_key')\n"
        "    env = {key: os.environ[key] for key in _CHILD_ENV_KEYS if os.environ.get(key)}\n"
        "    env.update(extra)\n"
        "    return env\n"
    ),
    ("dayz_mcp/linux_build.py", "build_argv"): (
        "def build_argv(dayzmake: str, payload: dict[str, object], output: str) -> list[str]:\n"
        "    source = str(payload['source'])\n"
        "    argv = [dayzmake, 'pack' if payload['pack_only'] else 'build', '-f']\n"
        "    if not payload['pack_only']:\n"
        "        argv.append('--proton-binarize')\n"
        "    if not os.path.exists(os.path.join(source, MARKER)):\n"
        "        argv += ['-e', f\"prefix={payload['prefix']}\"]\n"
        "    return [*argv, source, output]\n"
    ),
    ("dayz_mcp/linux_build.py", "build_environment"): (
        "def build_environment() -> dict[str, str]:\n"
        "    \"\"\"The daemon's environment limited to what dayzmake and Proton read.\"\"\"\n"
        "    return {key: os.environ[key] for key in _BUILD_ENV_KEYS if os.environ.get(key)}\n"
    ),
    ("dayz_mcp/windows_relay.py", "_child_argv"): (
        '''def _child_argv(bundle: VerifiedWindowsBundle, *, lifecycle: bool) -> list[str]:
    """The host command line: ``-I -S -c <host source> --bundle ...``."""
    interpreter = getattr(sys, '_base_executable', '') or sys.executable
    site_packages = Path(psutil.__file__).resolve().parent.parent
    argv = [interpreter, '-I', '-S', '-c', bundle.host_source.decode('utf-8'), '--bundle', str(bundle.root), '--app-sha256', bundle.app_sha256, '--site-packages', str(site_packages)]
    if lifecycle:
        argv.append('--lifecycle-child')
    return argv
'''
    ),
    ("dayz_mcp/windows_relay.py", "_child_environment"): (
        '''def _child_environment(extra: dict[str, str]) -> dict[str, str]:
    if not set(extra) <= _CHILD_EXTRA_ENV_KEYS:
        raise ValueError('child_environment_extra_key')
    env = {'SystemRoot': os.environ['SystemRoot']}
    env.update(extra)
    return env
'''
    ),
    ("dayz_mcp/windows_relay.py", "_worker_startupinfo"): (
        '''def _worker_startupinfo(handle: int) -> subprocess.STARTUPINFO:
    """Only the cancel pipe's read end is added to the inherited handles."""
    info = subprocess.STARTUPINFO()
    info.lpAttributeList = {'handle_list': [handle]}
    return info
'''
    ),
    ("dayz_mcp/windows_relay.py", "_addon_argv"): (
        '''def _addon_argv(exe: str, source: str, target: str, namespace: str, build_temp: str, include_path: str | None, clear: bool, pack_only: bool) -> str:
    """BuildAddonCommand from launcher.cpp, composed as one command line."""
    values = [exe, source, target, namespace, build_temp]
    if not pack_only:
        values.append(include_path or '')
    if any((character == '"' or character < ' ' for value in values for character in value)):
        raise ValueError('addon_builder_command_invalid')
    command = f'"{exe}" "{source}" "{target}" "-prefix={namespace}" "-temp={build_temp}"'
    if not pack_only:
        command += f' "-include={include_path}"'
    if clear:
        command += ' -clear'
    if pack_only:
        command += ' -packonly'
    return command
'''
    ),
}
_REVIEWED_CONSTANTS = {
    "dayz_mcp/linux_launcher.py": {
        "_CHILD_ENV_KEYS": "_CHILD_ENV_KEYS = ('HOME', 'PATH', 'LANG', 'LC_ALL', 'XDG_STATE_HOME', 'XDG_RUNTIME_DIR', 'LOCALAPPDATA')\n",
        "_CHILD_EXTRA_ENV_KEYS": (
            "_CHILD_EXTRA_ENV_KEYS = frozenset({'DAYZ_MCP_CANCEL_HANDLE', 'DAYZ_MCP_CLIENT_ID_JSON',"
            " 'DAYZ_MCP_LEASE_TOKEN', 'DAYZ_MCP_NORMAL_POLICY_JSON'})\n"
        ),
    },
    "dayz_mcp/linux_build.py": {
        "_BUILD_ENV_KEYS": (
            "_BUILD_ENV_KEYS = ('HOME', 'PATH', 'LANG', 'LC_ALL', 'TMPDIR', 'USER', 'LOGNAME',"
            " 'XDG_RUNTIME_DIR', 'XDG_DATA_HOME', 'XDG_CONFIG_HOME', 'XDG_STATE_HOME', 'PROTON',"
            " 'STEAM_ROOT', 'DAYZ_TOOLS', 'BIOUTPUT', 'STEAM_COMPAT_CLIENT_INSTALL_PATH')\n"
        ),
        "MARKER": "MARKER = '$PBOPREFIX$'\n",
    },
    "dayz_mcp/windows_relay.py": {
        "CREATE_SUSPENDED": "CREATE_SUSPENDED = 4\n",
        "_CHILD_CREATION_FLAGS": (
            "_CHILD_CREATION_FLAGS = subprocess.CREATE_NO_WINDOW | CREATE_SUSPENDED\n"
        ),
        "_CHILD_EXTRA_ENV_KEYS": (
            "_CHILD_EXTRA_ENV_KEYS = frozenset({'TEMP', 'TMP', 'USERPROFILE',"
            " 'DAYZ_MCP_CANCEL_HANDLE', 'DAYZ_MCP_CLIENT_ID_JSON', 'DAYZ_MCP_LEASE_TOKEN',"
            " 'DAYZ_MCP_NORMAL_POLICY_JSON'})\n"
        ),
    },
}

# windows_relay.py: the relay of the Python bundle on Windows (see
# _ProcessCreationVisitor._is_canonical_windows_relay_popen).
_WINDOWS_RELAY_PATH = "dayz_mcp/windows_relay.py"
_WINDOWS_RELAY_FUNCTIONS = frozenset(
    {"_spawn_worker", "_spawn_lifecycle_child", "_spawn_addon_builder"}
)
_WINDOWS_POPEN_BUILDERS = {
    _WINDOWS_RELAY_PATH: ("_child_argv", "_addon_argv", "_child_environment", "_worker_startupinfo"),
}
_WINDOWS_POPEN_KEYWORDS = frozenset(
    {
        "stdin",
        "stdout",
        "stderr",
        "env",
        "close_fds",
        "cwd",
        "creationflags",
        "startupinfo",
        "executable",
    }
)
_WINDOWS_CHILD_EXTRA_ENV_KEYS = frozenset(
    {
        "TEMP",
        "TMP",
        "USERPROFILE",
        "DAYZ_MCP_CANCEL_HANDLE",
        "DAYZ_MCP_CLIENT_ID_JSON",
        "DAYZ_MCP_LEASE_TOKEN",
        "DAYZ_MCP_NORMAL_POLICY_JSON",
    }
)
_WINDOWS_ADDON_ARGUMENTS = 8


def _module_bindings(module: ast.Module, name: str) -> list[ast.AST]:
    """Every statement or node in ``module`` that binds ``name``, at any depth."""
    bindings: list[ast.AST] = []
    for node in ast.walk(module):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == name:
                bindings.append(node)
        elif isinstance(node, ast.Name):
            if node.id == name and isinstance(node.ctx, (ast.Store, ast.Del)):
                bindings.append(node)
        elif isinstance(node, ast.arg):
            if node.arg == name:
                bindings.append(node)
        elif isinstance(node, ast.alias):
            if (node.asname or node.name.split(".", 1)[0]) == name or node.name == "*":
                bindings.append(node)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            if name in node.names:
                bindings.append(node)
        elif isinstance(node, ast.ExceptHandler):
            if node.name == name:
                bindings.append(node)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)):
            if node.name == name:
                bindings.append(node)
        elif isinstance(node, ast.MatchMapping):
            if node.rest == name:
                bindings.append(node)
    return bindings


def _is_sole_top_level_def(module: ast.Module | None, name: str) -> bool:
    """``name`` is bound exactly once in the file: by an undecorated top-level ``def``."""
    if module is None:
        return False
    bindings = _module_bindings(module, name)
    return (
        len(bindings) == 1
        and isinstance(bindings[0], ast.FunctionDef)
        and bindings[0] in module.body
        and not bindings[0].decorator_list
    )
def _top_level_def(module: ast.Module | None, name: str) -> ast.FunctionDef | None:
    if module is None:
        return None
    for node in module.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    return None


def _top_level_assign(module: ast.Module | None, name: str) -> ast.Assign | None:
    if module is None:
        return None
    for node in module.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            return node
    return None


def _reviewed_dump(source: str) -> str:
    return ast.dump(ast.parse(source).body[0], include_attributes=False)


_REVIEWED_SEALED_DAYZMAKE = (
    "def _sealed_dayzmake() -> tuple[int | None, str | None, str]:\n"
    "    \"\"\"A sealed memfd holding the pinned dayzmake, its ``/proc`` path, or a refusal.\n"
    "\n"
    "    Returns ``(descriptor, argv0, \"\")`` on success; the caller owns the\n"
    "    descriptor and closes it once the child has started.\n"
    "    \"\"\"\n"
    "    found = shutil.which('dayzmake')\n"
    "    if found is None:\n"
    "        return None, None, f'dayzmake not found on PATH (install the {DAYZMAKE_VERSION} release)\\n'\n"
    "    absolute = os.path.realpath(os.path.abspath(found))\n"
    "    if not hasattr(os, 'memfd_create'):\n"
    "        return None, None, 'dayzmake_sealed_image_unavailable: memfd_create is unavailable\\n'\n"
    "    source_fd: int | None = None\n"
    "    sealed_fd: int | None = None\n"
    "    try:\n"
    "        source_fd = os.open(absolute, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)\n"
    "        info = os.fstat(source_fd)\n"
    "        if not stat.S_ISREG(info.st_mode):\n"
    "            return None, None, f'dayzmake at {absolute} is not a regular file\\n'\n"
    "        flags = getattr(os, 'MFD_CLOEXEC', 0) | getattr(os, 'MFD_ALLOW_SEALING', 0)\n"
    "        sealed_fd = os.memfd_create('dayzmake', flags)\n"
    "        digest = hashlib.sha256()\n"
    "        while True:\n"
    "            block = os.read(source_fd, 1024 * 1024)\n"
    "            if not block:\n"
    "                break\n"
    "            digest.update(block)\n"
    "            view = memoryview(block)\n"
    "            while view:\n"
    "                written = os.write(sealed_fd, view)\n"
    "                view = view[written:]\n"
    "        actual = digest.hexdigest()\n"
    "        expected = expected_sha256()\n"
    "        if actual != expected:\n"
    "            os.close(sealed_fd)\n"
    "            sealed_fd = None\n"
    "            return None, None, (\n"
    "                f'dayzmake_pin_mismatch: {absolute} is sha256 {actual}, expected {expected} '\n"
    "                f'({DAYZMAKE_VERSION}); set {PIN_OVERRIDE_ENV} to pin a development build\\n'\n"
    "            )\n"
    "        import fcntl\n"
    "        seals = (\n"
    "            getattr(fcntl, 'F_SEAL_SHRINK', 2)\n"
    "            | getattr(fcntl, 'F_SEAL_GROW', 4)\n"
    "            | getattr(fcntl, 'F_SEAL_WRITE', 8)\n"
    "            | getattr(fcntl, 'F_SEAL_SEAL', 1)\n"
    "        )\n"
    "        fcntl.fcntl(sealed_fd, getattr(fcntl, 'F_ADD_SEALS', 1033), seals)\n"
    "    except OSError as error:\n"
    "        if sealed_fd is not None:\n"
    "            os.close(sealed_fd)\n"
    "        return None, None, f'dayzmake_sealed_image_unavailable: {absolute}: {error}\\n'\n"
    "    finally:\n"
    "        if source_fd is not None:\n"
    "            os.close(source_fd)\n"
    "    return sealed_fd, f'/proc/self/fd/{sealed_fd}', ''\n"
)


def _sealed_dayzmake_ok(module: ast.Module | None) -> bool:
    """``_sealed_dayzmake`` is AST-equal to its reviewed source, bound once."""
    if module is None or not _is_sole_top_level_def(module, "_sealed_dayzmake"):
        return False
    node = _top_level_def(module, "_sealed_dayzmake")
    if node is None:
        return False
    return ast.dump(node, include_attributes=False) == _reviewed_dump(_REVIEWED_SEALED_DAYZMAKE)


_REVIEWED_HOST_FUNCTIONS = {
    "_read_app": (
        "def _read_app(bundle: Path, expected_sha256: str) -> dict[str, bytes]:\n"
        "    path = bundle / 'app.pyz'\n"
        "    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)\n"
        "    try:\n"
        "        info = os.fstat(descriptor)\n"
        "        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_APP_BYTES:\n"
        "            raise RuntimeError('app_invalid')\n"
        "        with os.fdopen(os.dup(descriptor), 'rb') as stream:\n"
        "            raw = stream.read(_MAX_APP_BYTES + 1)\n"
        "    finally:\n"
        "        os.close(descriptor)\n"
        "    if hashlib.sha256(raw).hexdigest().upper() != expected_sha256.upper():\n"
        "        raise RuntimeError('app_hash_mismatch')\n"
        "    with zipfile.ZipFile(io.BytesIO(raw)) as archive:\n"
        "        return {item.filename: archive.read(item) for item in archive.infolist()}\n"
    ),
    "_load_app_main": (
        "def _load_app_main(members: dict[str, bytes], bundle: Path) -> types.ModuleType:\n"
        "    \"\"\"Execute the sealed ``__main__.py`` as a module, with an ``msvcrt`` for its import.\n"
        "\n"
        "    The shim is in ``sys.modules`` only while that module body runs: a module\n"
        "    named ``msvcrt`` makes ``subprocess`` (and so ``asyncio``) take its Windows\n"
        "    branch, so everything else must already be imported and it is removed again.\n"
        "    \"\"\"\n"
        "    module = types.ModuleType('dayz_test_app_main')\n"
        "    module.__file__ = str(bundle / 'app.pyz' / '__main__.py')\n"
        "    shim = types.ModuleType('msvcrt')\n"
        "    shim.open_osfhandle = lambda handle, _flags: int(handle)\n"
        "    if 'msvcrt' in sys.modules:\n"
        "        raise RuntimeError('msvcrt_present')\n"
        "    sys.modules['msvcrt'] = shim\n"
        "    sys.modules[module.__name__] = module\n"
        "    try:\n"
        "        exec(compile(members['__main__.py'], module.__file__, 'exec', dont_inherit=True), module.__dict__)\n"
        "    finally:\n"
        "        del sys.modules['msvcrt']\n"
        "    module._bundle_root = lambda: bundle\n"
        "    return module\n"
    ),
    "_venv_root": (
        "def _venv_root() -> Path | None:\n"
        "    \"\"\"The venv root named by the ``pyvenv.cfg`` next to or above the executable.\n"
        "\n"
        "    With ``-S``, ``site`` never runs, and on Python before 3.14 the venv is\n"
        "    only detected by ``site``: ``sys.prefix`` (and so ``sysconfig``) still\n"
        "    names the base installation, whose site-packages does not hold the\n"
        "    venv's ``psutil``. Locate the venv the way ``site`` does, from\n"
        "    ``pyvenv.cfg`` beside ``sys.executable`` or in its parent directory,\n"
        "    without importing ``site`` or processing any ``.pth`` file.\n"
        "    \"\"\"\n"
        "    executable = Path(sys.executable)\n"
        "    for directory in (executable.parent, executable.parent.parent):\n"
        "        if (directory / 'pyvenv.cfg').is_file():\n"
        "            return directory\n"
        "    return None\n"
    ),
    "_add_site_packages": (
        "def _add_site_packages() -> None:\n"
        "    \"\"\"Add site-packages for ``psutil`` without running any ``.pth`` hook.\"\"\"\n"
        "    candidates: list[str] = []\n"
        "    venv = _venv_root()\n"
        "    if venv is not None:\n"
        "        version = f'python{sys.version_info.major}.{sys.version_info.minor}'\n"
        "        candidates.extend(\n"
        "            str(venv / relative)\n"
        "            for relative in (\n"
        "                Path('lib') / version / 'site-packages',\n"
        "                Path('lib64') / version / 'site-packages',\n"
        "                Path('Lib') / 'site-packages',\n"
        "            )\n"
        "        )\n"
        "        try:\n"
        "            candidates.extend(\n"
        "                str(path) for path in sorted(venv.glob('lib/python*/site-packages'))\n"
        "            )\n"
        "        except OSError:\n"
        "            pass\n"
        "    else:\n"
        "        paths = sysconfig.get_paths()\n"
        "        for key in ('purelib', 'platlib'):\n"
        "            candidate = paths.get(key)\n"
        "            if candidate:\n"
        "                candidates.append(candidate)\n"
        "    for candidate in candidates:\n"
        "        if candidate not in sys.path and os.path.isdir(candidate):\n"
        "            sys.path.append(candidate)\n"
    ),
    "main": (
        "def main(argv: list[str] | None = None) -> int:\n"
        "    parser = argparse.ArgumentParser(prog='dayz_mcp.linux_worker_host', allow_abbrev=False)\n"
        "    parser.add_argument('--bundle', required=True)\n"
        "    parser.add_argument('--app-sha256', required=True)\n"
        "    parser.add_argument('--lifecycle-child', action='store_true')\n"
        "    args = parser.parse_args(argv)\n"
        "    bundle = Path(args.bundle)\n"
        "    if not bundle.is_absolute() or os.path.normpath(args.bundle) != args.bundle:\n"
        "        return 2\n"
        "    members = _read_app(bundle, args.app_sha256)\n"
        "    sealed = _SealedModuleFinder(members, str(bundle / 'app.pyz'))\n"
        "    already = [name for name in sealed._sources if name in sys.modules]\n"
        "    if already:\n"
        "        raise RuntimeError('sealed_module_preloaded')\n"
        "    sys.meta_path.insert(0, sealed)\n"
        "    import dayz_mcp\n"
        "    _add_site_packages()\n"
        "    import asyncio\n"
        "    import subprocess\n"
        "    from dayz_mcp import linux_compat\n"
        "    linux_compat.install()\n"
        "    app_main = _load_app_main(members, bundle)\n"
        "    sys.argv = [sys.argv[0], *(['--lifecycle-child'] if args.lifecycle_child else [])]\n"
        "    return app_main.main()\n"
    ),
}
_REVIEWED_WINDOWS_HOST_FUNCTIONS = {
    "_read_app": (
        '''def _read_app(bundle: Path, expected_sha256: str) -> dict[str, bytes]:
    path = bundle / "app.pyz"
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_APP_BYTES:
            raise RuntimeError("app_invalid")
        with os.fdopen(os.dup(descriptor), "rb") as stream:
            raw = stream.read(_MAX_APP_BYTES + 1)
    finally:
        os.close(descriptor)
    if hashlib.sha256(raw).hexdigest().upper() != expected_sha256.upper():
        raise RuntimeError("app_hash_mismatch")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        return {item.filename: archive.read(item) for item in archive.infolist()}
'''
    ),
    "_load_app_main": (
        '''def _load_app_main(members: dict[str, bytes], bundle: Path) -> types.ModuleType:
    """Execute the sealed ``__main__.py`` as a module; it runs only on ``main()``."""
    module = types.ModuleType("dayz_test_app_main")
    module.__file__ = str(bundle / "app.pyz" / "__main__.py")
    sys.modules[module.__name__] = module
    exec(compile(members["__main__.py"], module.__file__, "exec", dont_inherit=True), module.__dict__)
    module._bundle_root = lambda: bundle
    return module
'''
    ),
    "_normalized_directory": (
        '''def _normalized_directory(value: str) -> bool:
    return Path(value).is_absolute() and os.path.normpath(value) == value and os.path.isdir(value)
'''
    ),
    "main": (
        '''def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dayz_mcp.windows_worker_host", allow_abbrev=False)
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--app-sha256", required=True)
    parser.add_argument("--site-packages", required=True)
    parser.add_argument("--lifecycle-child", action="store_true")
    args = parser.parse_args(argv)
    bundle = Path(args.bundle)
    if not bundle.is_absolute() or os.path.normpath(args.bundle) != args.bundle:
        return 2
    if not _normalized_directory(args.site_packages):
        return 2

    members = _read_app(bundle, args.app_sha256)
    sealed = _SealedModuleFinder(members, str(bundle / "app.pyz"))
    already = [name for name in sealed._sources if name in sys.modules]
    if already:
        raise RuntimeError("sealed_module_preloaded")
    sys.meta_path.insert(0, sealed)

    import dayz_mcp

    sys.path.append(args.site_packages)

    app_main = _load_app_main(members, bundle)
    sys.argv = [sys.argv[0], *(["--lifecycle-child"] if args.lifecycle_child else [])]
    return app_main.main()
'''
    ),
}
_REVIEWED_HOST_CLASS = (
    "class _SealedModuleFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):\n"
    "    \"\"\"Serve ``dayz_mcp`` and ``dayz_mcp.<name>`` from the verified archive.\"\"\"\n"
    "    def __init__(self, members: dict[str, bytes], origin: str) -> None:\n"
    "        self._sources = {\n"
    "            'dayz_mcp.' + name[len(_PACKAGE_PREFIX):-3]: data\n"
    "            for name, data in members.items()\n"
    "            if name.startswith(_PACKAGE_PREFIX)\n"
    "            and name.endswith('.py')\n"
    "            and name != _PACKAGE_PREFIX + '__init__.py'\n"
    "            and '/' not in name[len(_PACKAGE_PREFIX):]\n"
    "        }\n"
    "        init = members.get(_PACKAGE_PREFIX + '__init__.py')\n"
    "        if init is None:\n"
    "            raise RuntimeError('package_init_missing')\n"
    "        self._sources['dayz_mcp'] = init\n"
    "        self._origin = origin\n"
    "    def find_spec(self, fullname, path=None, target=None):\n"
    "        if fullname not in self._sources:\n"
    "            return None\n"
    "        if fullname == 'dayz_mcp':\n"
    "            spec = importlib.util.spec_from_loader(\n"
    "                fullname, self, origin=f'{self._origin}/dayz_mcp/__init__.py', is_package=True\n"
    "            )\n"
    "            spec.submodule_search_locations = []\n"
    "            return spec\n"
    "        return importlib.util.spec_from_loader(\n"
    "            fullname, self, origin=f\"{self._origin}/{fullname.replace('.', '/')}.py\"\n"
    "        )\n"
    "    def create_module(self, spec):\n"
    "        return None\n"
    "    def exec_module(self, module: types.ModuleType) -> None:\n"
    "        source = self._sources[module.__name__]\n"
    "        module.__file__ = module.__spec__.origin\n"
    "        exec(compile(source, module.__spec__.origin, 'exec', dont_inherit=True), module.__dict__)\n"
)


_REVIEWED_HOSTS: dict[str, tuple[dict[str, str], str]] = {
    "dayz_mcp/linux_worker_host.py": (_REVIEWED_HOST_FUNCTIONS, _REVIEWED_HOST_CLASS),
    "dayz_mcp/windows_worker_host.py": (
        _REVIEWED_WINDOWS_HOST_FUNCTIONS,
        _REVIEWED_HOST_CLASS,
    ),
}


def _host_contract_ok(module: ast.Module | None, relative_path: str) -> bool:
    """Every definition on the host's app.pyz-to-exec path is AST-equal to reviewed text.

    Pinning the whole path (not only a no-rebinding rule at the exec site) is
    what makes a subscript store, ``del``, augmented assignment or mutating
    call on ``members`` or ``self._sources`` in any of these definitions a
    finding: the mutated definition no longer matches its reviewed AST.
    """
    reviewed = _REVIEWED_HOSTS.get(relative_path)
    if module is None or reviewed is None:
        return False
    functions, host_class = reviewed
    for name, source in functions.items():
        node = _top_level_def(module, name)
        bindings = _module_bindings(module, name)
        if (
            node is None
            or len(bindings) != 1
            or bindings[0] is not node
            or node.decorator_list
            or ast.dump(node, include_attributes=False) != _reviewed_dump(source)
        ):
            return False
    classes = [
        node
        for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "_SealedModuleFinder"
    ]
    bindings = _module_bindings(module, "_SealedModuleFinder")
    return (
        len(classes) == 1
        and len(bindings) == 1
        and bindings[0] is classes[0]
        and not classes[0].decorator_list
        and ast.dump(classes[0], include_attributes=False) == _reviewed_dump(host_class)
    )


def _builder_contract_ok(module: ast.Module | None, relative_path: str) -> bool:
    # Pins compare docstrings too: the reviewed texts above carry them.
    if module is None:
        return False
    for (path, name), source in _REVIEWED_BUILDERS.items():
        if path != relative_path:
            continue
        node = _top_level_def(module, name)
        bindings = _module_bindings(module, name)
        if (
            node is None
            or len(bindings) != 1
            or bindings[0] is not node
            or ast.dump(node, include_attributes=False) != _reviewed_dump(source)
        ):
            return False
    for name, source in _REVIEWED_CONSTANTS.get(relative_path, {}).items():
        assigns = [
            node
            for node in module.body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)
        ]
        bindings = _module_bindings(module, name)
        if (
            len(assigns) != 1
            or len(bindings) != 1
            or ast.dump(assigns[0], include_attributes=False) != _reviewed_dump(source)
        ):
            return False
    if relative_path == "dayz_mcp/linux_build.py" and not _sealed_dayzmake_ok(module):
        return False
    return True


_PROCESS_AUDIT_PATHS = frozenset(
    {
        "dayz_mcp/native_launcher_backend.py",
        "dayz_mcp/secure_launcher.py",
        # Off Windows linux_compat installs it under the backend's name.
        "dayz_mcp/linux_launcher.py",
        "dayz_mcp/linux_worker_host.py",
        "dayz_mcp/windows_worker_host.py",
        # The Python launcher for Windows when no compiled launcher is approved.
        "dayz_mcp/windows_relay.py",
    }
)
_PROCESS_CALLABLES = frozenset(
    {
        "_posixsubprocess.fork_exec",
        "asyncio.create_subprocess_exec",
        "asyncio.create_subprocess_shell",
        "os.fork",
        "os.forkpty",
        "os.popen",
        "os.posix_spawn",
        "os.posix_spawnp",
        "os.startfile",
        "os.system",
        "pty.fork",
        "pty.spawn",
        "subprocess.call",
        "subprocess.check_call",
        "subprocess.check_output",
        "subprocess.getoutput",
        "subprocess.getstatusoutput",
        "subprocess.Popen",
        "subprocess.run",
    }
)
_PROCESS_MODULES = frozenset({"_posixsubprocess", "asyncio", "os", "pty", "subprocess"})
_DYNAMIC_PROCESS_CALLABLES = frozenset(
    {
        "__import__",
        "builtins.__import__",
        "builtins.compile",
        "builtins.eval",
        "builtins.exec",
        "builtins.getattr",
        "compile",
        "eval",
        "exec",
        "getattr",
        "importlib.import_module",
    }
)
_SHADOWED_PROCESS_NAME = "\0shadowed-process-name\0"
_PROCESS_TERMINALS = frozenset(
    {
        "createprocess",
        "createprocessa",
        "createprocessw",
        "shellexecute",
        "shellexecutea",
        "shellexecutew",
        "winexec",
    }
)


class _ProcessCreationVisitor(ast.NodeVisitor):
    def __init__(self, relative_path: str) -> None:
        self.relative_path = relative_path
        self.alias_scopes: list[dict[str, str]] = [{}]
        self.class_stack: list[str] = []
        self.function_stack: list[str] = []
        self.findings: list[ProcessCreationFinding] = []
        self.direct_create_process_calls = 0
        self.canonical_create_flags_definitions = 0
        self.linux_relay_popen_calls: dict[str, int] = {}
        self.windows_relay_popen_calls: dict[str, int] = {}
        self.module: ast.Module | None = None

    def visit_Module(self, node: ast.Module) -> None:
        self.module = node
        self.generic_visit(node)

    @property
    def aliases(self) -> dict[str, str]:
        return self.alias_scopes[-1]

    @property
    def function(self) -> str:
        scope = self.class_stack + self.function_stack
        return ".".join(scope) if scope else "<module>"

    def _record(self, node: ast.AST, kind: str) -> None:
        self.findings.append(
            ProcessCreationFinding(
                self.relative_path,
                int(getattr(node, "lineno", 0)),
                self.function,
                kind,
            )
        )

    @staticmethod
    def _is_name(node: ast.AST, expected: str) -> bool:
        return isinstance(node, ast.Name) and node.id == expected

    @staticmethod
    def _is_none(node: ast.AST) -> bool:
        return isinstance(node, ast.Constant) and node.value is None

    @staticmethod
    def _is_true(node: ast.AST) -> bool:
        return isinstance(node, ast.Constant) and node.value is True

    @classmethod
    def _creation_flag_names(cls, node: ast.AST) -> tuple[str, ...] | None:
        if isinstance(node, ast.Name):
            return (node.id,)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            left = cls._creation_flag_names(node.left)
            right = cls._creation_flag_names(node.right)
            if left is not None and right is not None:
                return left + right
        return None

    @staticmethod
    def _is_byref(node: ast.AST, expected: str) -> bool:
        return (
            isinstance(node, ast.Call)
            and not node.keywords
            and len(node.args) == 1
            and _attribute_name(node.func) == "ctypes.byref"
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == expected
        )

    def _keyword(self, node: ast.Call, name: str) -> ast.expr | None:
        for keyword in node.keywords:
            if keyword.arg == name:
                return keyword.value
        return None

    def _is_subprocess_attr(self, node: ast.AST | None, attr: str) -> bool:
        return node is not None and self._resolve(node) == f"subprocess.{attr}"

    def _enclosing_def(self) -> ast.FunctionDef | None:
        return _top_level_def(self.module, self.function)

    def _env_call_ok(self, node: ast.Call, expected_env: str) -> bool:
        env_call = self._keyword(node, "env")
        if not isinstance(env_call, ast.Call) or not self._is_name(env_call.func, expected_env):
            return False
        if not _is_sole_top_level_def(self.module, expected_env):
            return False
        if self.relative_path == "dayz_mcp/linux_build.py":
            return not env_call.args and not env_call.keywords
        if len(env_call.args) != 1 or env_call.keywords:
            return False
        argument = env_call.args[0]
        if isinstance(argument, ast.Dict):
            return all(
                isinstance(key, ast.Constant)
                and isinstance(key.value, str)
                and key.value in _LINUX_CHILD_EXTRA_ENV_KEYS
                for key in argument.keys
            )
        if isinstance(argument, ast.Name):
            enclosing = self._enclosing_def()
            if enclosing is None:
                return False
            params = {
                arg.arg
                for arg in (
                    list(enclosing.args.posonlyargs)
                    + list(enclosing.args.args)
                    + list(enclosing.args.kwonlyargs)
                )
            }
            if argument.id not in params:
                return False
            rebound = {
                child.id
                for child in ast.walk(enclosing)
                if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store)
            }
            return argument.id not in rebound
        return False

    def _find_function(self, qualified: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
        if self.module is None:
            return None

        def search(body: list[ast.stmt], prefix: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
            for item in body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    name = prefix + item.name
                    if name == qualified:
                        return item
                    found = search(item.body, prefix)
                    if found is not None:
                        return found
                elif isinstance(item, ast.ClassDef):
                    found = search(item.body, prefix + item.name + ".")
                    if found is not None:
                        return found
            return None

        return search(self.module.body, "")

    @staticmethod
    def _parameters(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
        return {
            argument.arg
            for argument in (
                list(node.args.posonlyargs) + list(node.args.args) + list(node.args.kwonlyargs)
            )
        } | ({node.args.vararg.arg} if node.args.vararg is not None else set()) | (
            {node.args.kwarg.arg} if node.args.kwarg is not None else set()
        )

    @staticmethod
    def _stores(
        node: ast.FunctionDef | ast.AsyncFunctionDef, name: str
    ) -> list[ast.Name]:
        return [
            child
            for child in ast.walk(node)
            if isinstance(child, ast.Name)
            and child.id == name
            and isinstance(child.ctx, ast.Store)
        ]

    def _stores_before(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        name: str,
        call: ast.Call,
    ) -> list[ast.Name]:
        position = (call.lineno, call.col_offset)
        return [
            child
            for child in self._stores(node, name)
            if (child.lineno, child.col_offset) < position
        ]

    @staticmethod
    def _assignment_of(
        node: ast.FunctionDef | ast.AsyncFunctionDef, store: ast.Name
    ) -> ast.Assign | ast.AnnAssign | ast.AugAssign | None:
        parents: dict[ast.AST, ast.AST] = {}
        for parent in ast.walk(node):
            for child in ast.iter_child_nodes(parent):
                parents[child] = parent
        current: ast.AST = store
        while current in parents:
            current = parents[current]
            if isinstance(current, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                return current
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                return None
        return None

    def _sealed_origin_ok(
        self, enclosing: ast.FunctionDef | None, call: ast.Call
    ) -> bool:
        if enclosing is None or not _sealed_dayzmake_ok(self.module):
            return False
        assignments: list[ast.Assign | ast.AnnAssign | ast.AugAssign | None] = []
        for name in ("sealed_fd", "dayzmake"):
            stores = self._stores_before(enclosing, name, call)
            if len(stores) != 1:
                return False
            assignments.append(self._assignment_of(enclosing, stores[0]))
        first, second = assignments
        if first is None or first is not second or not isinstance(first, ast.Assign):
            return False
        if len(first.targets) != 1 or not isinstance(first.targets[0], ast.Tuple):
            return False
        if [elt.id if isinstance(elt, ast.Name) else "" for elt in first.targets[0].elts] != [
            "sealed_fd",
            "dayzmake",
            "refusal",
        ]:
            return False
        value = first.value
        return (
            isinstance(value, ast.Call)
            and self._is_name(value.func, "_sealed_dayzmake")
            and not value.args
            and not value.keywords
        )

    def _cancel_origin_ok(
        self, enclosing: ast.FunctionDef | None, call: ast.Call
    ) -> bool:
        if enclosing is None:
            return False
        stores = self._stores_before(enclosing, "cancel_read", call)
        if len(stores) != 1:
            return False
        assignment = self._assignment_of(enclosing, stores[0])
        if not isinstance(assignment, ast.Assign) or len(assignment.targets) != 1:
            return False
        target = assignment.targets[0]
        if not isinstance(target, ast.Tuple) or [
            elt.id if isinstance(elt, ast.Name) else "" for elt in target.elts
        ] != ["cancel_read", "cancel_write"]:
            return False
        value = assignment.value
        return (
            isinstance(value, ast.Call)
            and _attribute_name(value.func) == "os.pipe"
            and not value.args
            and not value.keywords
        )

    def _is_canonical_host_dynamic(self, node: ast.Call, resolved: str | None) -> bool:
        if self.relative_path not in _HOST_PATHS or self.function not in _HOST_EXEC_FUNCTIONS:
            return False
        if not _host_contract_ok(self.module, self.relative_path):
            return False
        if resolved == "exec":
            return (
                len(node.args) == 2
                and not node.keywords
                and isinstance(node.args[0], ast.Call)
                and self._is_name(node.args[0].func, "compile")
                and isinstance(node.args[1], ast.Attribute)
                and node.args[1].attr == "__dict__"
            )
        if resolved == "compile":
            if len(node.args) < 3 or not isinstance(node.args[2], ast.Constant) or node.args[2].value != "exec":
                return False
            if not any(
                keyword.arg == "dont_inherit" and self._is_true(keyword.value) for keyword in node.keywords
            ):
                return False
            first = node.args[0]
            function = self._find_function(self.function)
            if function is None:
                return False
            if isinstance(first, ast.Name) and first.id == "source":
                if self.function != "_SealedModuleFinder.exec_module":
                    return False
                stores = self._stores(function, "source")
                if len(stores) != 1:
                    return False
                assignment = self._assignment_of(function, stores[0])
                if not isinstance(assignment, ast.Assign) or len(assignment.targets) != 1:
                    return False
                if not self._is_name(assignment.targets[0], "source"):
                    return False
                value = assignment.value
                return (
                    isinstance(value, ast.Subscript)
                    and isinstance(value.value, ast.Attribute)
                    and value.value.attr == "_sources"
                    and self._is_name(value.value.value, "self")
                    and isinstance(value.slice, ast.Attribute)
                    and value.slice.attr == "__name__"
                    and self._is_name(value.slice.value, "module")
                )
            if not (
                isinstance(first, ast.Subscript)
                and self._is_name(first.value, "members")
                and isinstance(first.slice, ast.Constant)
                and first.slice.value == "__main__.py"
            ):
                return False
            return (
                self.function == "_load_app_main"
                and "members" in self._parameters(function)
                and not self._stores(function, "members")
            )
        return False

    def _is_canonical_linux_relay_popen(self, node: ast.Call, resolved: str) -> bool:
        """The Linux counterpart of the canonical CreateProcessW boundary.

        Accepted: exactly one ``subprocess.Popen`` in each relay function and in
        ``run_addon_builder``, argv from the file's argv builder, a required
        ``env`` from its environment builder, ``close_fds=True``, the pinned
        streams and ``cwd``, ``start_new_session=True`` only in the build, and
        ``pass_fds`` only as ``(cancel_read,)`` in ``_supervise_worker`` or
        ``(sealed_fd,)`` in the build. Both builders and every constant they
        read must be AST-equal to the reviewed sources above.
        """
        builders = _LINUX_POPEN_BUILDERS.get(self.relative_path)
        if resolved != "subprocess.Popen" or builders is None:
            return False
        expected_argv, expected_env = builders
        is_relay = self.relative_path == "dayz_mcp/linux_launcher.py"
        allowed_functions = _LINUX_RELAY_FUNCTIONS if is_relay else _LINUX_BUILD_FUNCTIONS
        if (
            self.function not in allowed_functions
            or len(node.args) != 1
            or not isinstance(node.args[0], ast.Call)
            or not self._is_name(node.args[0].func, expected_argv)
            or not _is_sole_top_level_def(self.module, expected_argv)
            or not _is_sole_top_level_def(self.module, expected_env)
            or not _builder_contract_ok(self.module, self.relative_path)
            or any(keyword.arg not in _LINUX_POPEN_KEYWORDS for keyword in node.keywords)
            or any(keyword.arg is None for keyword in node.keywords)
        ):
            return False
        if not self._env_call_ok(node, expected_env):
            return False
        argv_call = node.args[0]
        enclosing = self._enclosing_def()
        if is_relay:
            lifecycle = self._keyword(argv_call, "lifecycle")
            if (
                len(argv_call.args) != 1
                or len(argv_call.keywords) != 1
                or not isinstance(argv_call.args[0], ast.Name)
                or enclosing is None
                or argv_call.args[0].id not in self._parameters(enclosing)
                or self._stores_before(enclosing, argv_call.args[0].id, node)
                or not isinstance(lifecycle, ast.Constant)
                or lifecycle.value is not (self.function == "_run_lifecycle_child")
            ):
                return False
            if self.function == "_supervise_worker" and not self._cancel_origin_ok(enclosing, node):
                return False
        else:
            if (
                len(argv_call.args) != 3
                or argv_call.keywords
                or not self._is_name(argv_call.args[0], "dayzmake")
                or not self._sealed_origin_ok(enclosing, node)
            ):
                return False
        close_fds = self._keyword(node, "close_fds")
        if close_fds is None or not self._is_true(close_fds):
            return False
        start_new_session = self._keyword(node, "start_new_session")
        pass_fds = self._keyword(node, "pass_fds")
        cwd = self._keyword(node, "cwd")
        if is_relay:
            if start_new_session is not None:
                return False
            if self.function == "_supervise_worker":
                if not (
                    isinstance(pass_fds, ast.Tuple)
                    and len(pass_fds.elts) == 1
                    and self._is_name(pass_fds.elts[0], "cancel_read")
                ):
                    return False
                streams = ("PIPE", "PIPE", "PIPE")
            else:
                if pass_fds is not None:
                    return False
                streams = ("PIPE", "PIPE", "DEVNULL")
            if not (isinstance(cwd, ast.Constant) and cwd.value == "/"):
                return False
        else:
            if start_new_session is None or not self._is_true(start_new_session):
                return False
            if not (
                isinstance(pass_fds, ast.Tuple)
                and len(pass_fds.elts) == 1
                and self._is_name(pass_fds.elts[0], "sealed_fd")
            ):
                return False
            streams = ("DEVNULL", None, "STDOUT")
            if not (
                isinstance(cwd, ast.Call)
                and self._is_name(cwd.func, "str")
                and len(cwd.args) == 1
                and self._is_name(cwd.args[0], "temp")
                and not cwd.keywords
            ):
                return False
        for name, expected in zip(("stdin", "stdout", "stderr"), streams):
            value = self._keyword(node, name)
            if expected is None:
                if not self._is_name(value, "stream"):
                    return False
            elif not self._is_subprocess_attr(value, expected):
                return False
        count = self.linux_relay_popen_calls.get(self.function, 0) + 1
        self.linux_relay_popen_calls[self.function] = count
        return count == 1

    def _windows_env_call_ok(
        self, node: ast.Call, enclosing: ast.FunctionDef | ast.AsyncFunctionDef | None
    ) -> bool:
        env_call = self._keyword(node, "env")
        if (
            not isinstance(env_call, ast.Call)
            or not self._is_name(env_call.func, "_child_environment")
            or not _is_sole_top_level_def(self.module, "_child_environment")
            or len(env_call.args) != 1
            or env_call.keywords
        ):
            return False
        argument = env_call.args[0]
        if isinstance(argument, ast.Dict):
            return all(
                isinstance(key, ast.Constant)
                and isinstance(key.value, str)
                and key.value in _WINDOWS_CHILD_EXTRA_ENV_KEYS
                for key in argument.keys
            )
        if isinstance(argument, ast.Name) and enclosing is not None:
            return (
                argument.id in self._parameters(enclosing)
                and not self._stores_before(enclosing, argument.id, node)
            )
        return False

    def _is_canonical_windows_relay_popen(self, node: ast.Call, resolved: str) -> bool:
        """The Windows counterpart of the canonical CreateProcessW boundary.

        Accepted: exactly one ``subprocess.Popen`` in each of the three spawn
        functions; argv from the reviewed argv builder (the host argv for the
        worker and the lifecycle child, the AddonBuilder command line for the
        build); a required, reviewed ``env``; ``close_fds=True``; the suspended,
        windowless creation flags; the private folder as ``cwd``; the pinned
        streams; and a ``handle_list`` startup info only for the worker, whose
        cancel handle comes from the spawn function's own parameter. Every
        builder and every constant they read must be AST-equal to the reviewed
        sources above.
        """
        if resolved != "subprocess.Popen":
            return False
        builders = _WINDOWS_POPEN_BUILDERS.get(self.relative_path)
        if builders is None or self.function not in _WINDOWS_RELAY_FUNCTIONS:
            return False
        if (
            len(node.args) != 1
            or not isinstance(node.args[0], ast.Call)
            or any(keyword.arg not in _WINDOWS_POPEN_KEYWORDS for keyword in node.keywords)
            or any(keyword.arg is None for keyword in node.keywords)
            or any(not _is_sole_top_level_def(self.module, name) for name in builders)
            or not _builder_contract_ok(self.module, self.relative_path)
        ):
            return False
        enclosing = self._enclosing_def()
        if enclosing is None or not self._windows_env_call_ok(node, enclosing):
            return False
        parameters = self._parameters(enclosing)

        def from_parameter(value: ast.AST | None) -> bool:
            return (
                isinstance(value, ast.Name)
                and value.id in parameters
                and not self._stores_before(enclosing, value.id, node)
            )

        argv_call = node.args[0]
        startupinfo = self._keyword(node, "startupinfo")
        executable = self._keyword(node, "executable")
        if self.function == "_spawn_addon_builder":
            if (
                not self._is_name(argv_call.func, "_addon_argv")
                or len(argv_call.args) != _WINDOWS_ADDON_ARGUMENTS
                or argv_call.keywords
                or not all(from_parameter(argument) for argument in argv_call.args)
                or startupinfo is not None
                or not self._is_name(executable, "exe")
                or not from_parameter(executable)
            ):
                return False
            streams = ("DEVNULL", None, "STDOUT")
        else:
            if executable is not None:
                return False
            lifecycle = self.function == "_spawn_lifecycle_child"
            lifecycle_value = self._keyword(argv_call, "lifecycle")
            if (
                not self._is_name(argv_call.func, "_child_argv")
                or len(argv_call.args) != 1
                or len(argv_call.keywords) != 1
                or not from_parameter(argv_call.args[0])
                or not isinstance(lifecycle_value, ast.Constant)
                or lifecycle_value.value is not lifecycle
            ):
                return False
            if lifecycle:
                if startupinfo is not None:
                    return False
                streams = ("PIPE", "PIPE", "DEVNULL")
            else:
                if not (
                    isinstance(startupinfo, ast.Call)
                    and self._is_name(startupinfo.func, "_worker_startupinfo")
                    and len(startupinfo.args) == 1
                    and not startupinfo.keywords
                    and from_parameter(startupinfo.args[0])
                ):
                    return False
                streams = ("PIPE", "PIPE", "PIPE")
        close_fds = self._keyword(node, "close_fds")
        if close_fds is None or not self._is_true(close_fds):
            return False
        if not self._is_name(self._keyword(node, "creationflags"), "_CHILD_CREATION_FLAGS"):
            return False
        if not from_parameter(self._keyword(node, "cwd")):
            return False
        for name, expected in zip(("stdin", "stdout", "stderr"), streams):
            value = self._keyword(node, name)
            if expected is None:
                if not from_parameter(value):
                    return False
            elif not self._is_subprocess_attr(value, expected):
                return False
        count = self.windows_relay_popen_calls.get(self.function, 0) + 1
        self.windows_relay_popen_calls[self.function] = count
        return count == 1

    @classmethod
    def _is_canonical_create_process_call(cls, node: ast.Call) -> bool:
        return bool(
            _attribute_name(node.func) == "_kernel32.CreateProcessW"
            and not node.keywords
            and len(node.args) == 10
            and cls._is_name(node.args[0], "application_name")
            and cls._is_name(node.args[1], "command_line")
            and cls._is_none(node.args[2])
            and cls._is_none(node.args[3])
            and cls._is_true(node.args[4])
            and cls._is_name(node.args[5], "CREATE_FLAGS")
            and cls._is_name(node.args[6], "environment_block")
            and cls._is_name(node.args[7], "current_directory")
            and cls._is_byref(node.args[8], "startup_info")
            and cls._is_byref(node.args[9], "process_info")
        )

    @staticmethod
    def _contains_windows_process_loader(node: ast.AST) -> bool:
        for child in ast.walk(node):
            name = _attribute_name(child)
            if name is not None and (
                name.startswith("ctypes.WinDLL")
                or name.startswith("ctypes.CDLL")
                or name.startswith("ctypes.windll")
                or name.startswith("ctypes.cdll")
                or name.startswith("_winapi")
            ):
                return True
        return False

    def _is_dynamic_process_lookup(self, node: ast.Call) -> bool:
        if len(node.args) < 2:
            return False
        owner = self._resolve(node.args[0]) or _attribute_name(node.args[0])
        name_node = node.args[1]
        member = name_node.value if isinstance(name_node, ast.Constant) else None
        if isinstance(member, str):
            if member.casefold() in _PROCESS_TERMINALS:
                return True
            resolved_member = f"{owner}.{member}" if owner else member
            return bool(
                resolved_member in _PROCESS_CALLABLES
                or resolved_member.startswith("os.spawn")
            )
        return bool(
            owner is not None
            and (
                owner in _PROCESS_MODULES
                or owner.startswith(tuple(module + "." for module in _PROCESS_MODULES))
                or owner.startswith("ctypes")
                or owner.startswith("_winapi")
            )
            or self._contains_windows_process_loader(node.args[0])
        )

    def _resolve(self, node: ast.AST) -> str | None:
        if isinstance(node, ast.NamedExpr):
            return self._resolve(node.value)
        raw = _attribute_name(node)
        if raw is None:
            return None
        head, separator, tail = raw.partition(".")
        return self.aliases.get(head, head) + (separator + tail if separator else "")

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.aliases[alias.asname or alias.name.split(".", 1)[0]] = (
                alias.name if alias.asname else alias.name.split(".", 1)[0]
            )

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        for alias in node.names:
            if alias.name == "*":
                if module in _PROCESS_MODULES:
                    self._record(node, "process_star_import")
                continue
            self.aliases[alias.asname or alias.name] = f"{module}.{alias.name}"

    @staticmethod
    def _argument_names(arguments: ast.arguments) -> set[str]:
        names = {
            argument.arg
            for argument in (
                list(arguments.posonlyargs)
                + list(arguments.args)
                + list(arguments.kwonlyargs)
            )
        }
        if arguments.vararg is not None:
            names.add(arguments.vararg.arg)
        if arguments.kwarg is not None:
            names.add(arguments.kwarg.arg)
        return names

    @staticmethod
    def _function_local_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
        class LocalStoreCollector(ast.NodeVisitor):
            def __init__(self) -> None:
                self.names: set[str] = set()

            def visit_Name(self, child: ast.Name) -> None:
                if isinstance(child.ctx, ast.Store):
                    self.names.add(child.id)

            def visit_FunctionDef(self, child: ast.FunctionDef) -> None:
                return

            visit_AsyncFunctionDef = visit_FunctionDef
            visit_ClassDef = visit_FunctionDef
            visit_Lambda = visit_FunctionDef

            def _visit_comprehension(self, child: ast.AST) -> None:
                generators = getattr(child, "generators", ())
                for generator in generators:
                    self.visit(generator.iter)
                    for condition in generator.ifs:
                        self.visit(condition)
                for field in ("elt", "key", "value"):
                    value = getattr(child, field, None)
                    if value is not None:
                        self.visit(value)

            visit_ListComp = _visit_comprehension
            visit_SetComp = _visit_comprehension
            visit_DictComp = _visit_comprehension
            visit_GeneratorExp = _visit_comprehension

        collector = LocalStoreCollector()
        for statement in node.body:
            collector.visit(statement)
        return collector.names

    def _is_process_marker(self, resolved: str | None) -> bool:
        return bool(
            resolved in _PROCESS_MODULES
            or resolved in _PROCESS_CALLABLES
            or resolved in _DYNAMIC_PROCESS_CALLABLES
            or (
                resolved is not None
                and resolved.rsplit(".", 1)[-1].casefold() in _PROCESS_TERMINALS
            )
        )

    def _record_process_carrier(self, node: ast.AST, resolved: str | None) -> None:
        if resolved in _PROCESS_CALLABLES or resolved in _DYNAMIC_PROCESS_CALLABLES:
            self._record(node, "process_callable_alias")
        elif (
            resolved is not None
            and resolved.rsplit(".", 1)[-1].casefold() in _PROCESS_TERMINALS
        ):
            self._record(node, "process_callable_alias")

    def _bind_target(self, target: ast.AST, value: ast.AST | None) -> None:
        if isinstance(target, (ast.Tuple, ast.List)):
            values = list(value.elts) if isinstance(value, (ast.Tuple, ast.List)) else []
            for index, child in enumerate(target.elts):
                self._bind_target(child, values[index] if index < len(values) else None)
            return
        if not isinstance(target, ast.Name):
            return
        resolved = self._resolve(value) if value is not None else None
        if self._is_process_marker(resolved):
            self.aliases[target.id] = resolved or _SHADOWED_PROCESS_NAME
            self._record_process_carrier(value or target, resolved)
        else:
            self.aliases[target.id] = _SHADOWED_PROCESS_NAME

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for base in node.bases:
            self.visit(base)
        self.class_stack.append(node.name)
        self.alias_scopes.append(dict(self.aliases))
        for statement in node.body:
            self.visit(statement)
        self.alias_scopes.pop()
        self.class_stack.pop()

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        defaults = list(node.args.defaults) + [
            default for default in node.args.kw_defaults if default is not None
        ]
        for default in defaults:
            resolved = self._resolve(default)
            if self._is_process_marker(resolved):
                self._record(default, "process_callable_default")
            self.visit(default)
        self.function_stack.append(node.name)
        self.alias_scopes.append(dict(self.aliases))
        local_names = self._argument_names(node.args) | self._function_local_names(node)
        for name in local_names:
            self.aliases[name] = _SHADOWED_PROCESS_NAME
        for statement in node.body:
            self.visit(statement)
        self.alias_scopes.pop()
        self.function_stack.pop()

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self.function_stack.append("<lambda>")
        self.alias_scopes.append(dict(self.aliases))
        self.generic_visit(node)
        self.alias_scopes.pop()
        self.function_stack.pop()

    def _assignment_targets(self, node: ast.Assign | ast.AnnAssign) -> list[ast.expr]:
        return list(node.targets) if isinstance(node, ast.Assign) else [node.target]

    def _visit_assignment(self, node: ast.Assign | ast.AnnAssign) -> None:
        value = node.value
        targets = self._assignment_targets(node)
        if (
            self.relative_path == "dayz_mcp/native_launcher_backend.py"
            and self.function == "<module>"
            and any(isinstance(target, ast.Name) and target.id == "CREATE_FLAGS" for target in targets)
        ):
            required = {
                "CREATE_UNICODE_ENVIRONMENT",
                "DEBUG_PROCESS",
                "EXTENDED_STARTUPINFO_PRESENT",
            }
            names = self._creation_flag_names(value) if value is not None else None
            if names is not None and len(names) == 3 and set(names) == required:
                self.canonical_create_flags_definitions += 1
            else:
                self._record(node, "create_flags_contract_invalid")
        for target in targets:
            self._bind_target(target, value)
        self.generic_visit(node)

    visit_Assign = _visit_assignment
    visit_AnnAssign = _visit_assignment

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self._bind_target(node.target, node.value)
        self.visit(node.value)

    def visit_Call(self, node: ast.Call) -> None:
        resolved = self._resolve(node.func)
        terminal = (
            resolved.rsplit(".", 1)[-1].casefold()
            if resolved
            else node.func.attr.casefold()
            if isinstance(node.func, ast.Attribute)
            else ""
        )
        if terminal in _PROCESS_TERMINALS:
            if (
                terminal == "createprocessw"
                and isinstance(node.func, ast.Attribute)
                and resolved is not None
            ):
                self.direct_create_process_calls += 1
                if not (
                    self.relative_path == "dayz_mcp/native_launcher_backend.py"
                    and self.function == "_create_registered_launcher"
                    and self.direct_create_process_calls == 1
                    and self._is_canonical_create_process_call(node)
                ):
                    self._record(node, "create_process_wrong_boundary")
            else:
                self._record(node, "forbidden_windows_process_surface")
        elif resolved in _PROCESS_CALLABLES or (
            resolved is not None
            and resolved.startswith("os.spawn")
        ):
            if not (
                self._is_canonical_linux_relay_popen(node, resolved)
                or self._is_canonical_windows_relay_popen(node, resolved)
            ):
                self._record(node, "forbidden_python_process_surface")
        elif resolved in _DYNAMIC_PROCESS_CALLABLES and not self._is_canonical_host_dynamic(
            node, resolved
        ) and not (
            resolved in {"getattr", "builtins.getattr"}
            and not self._is_dynamic_process_lookup(node)
        ):
            kind = (
                "dynamic_process_lookup"
                if resolved in {"getattr", "builtins.getattr"}
                else "dynamic_process_import"
                if resolved in {"__import__", "builtins.__import__", "importlib.import_module"}
                else "dynamic_code_execution"
            )
            self._record(node, kind)
        elif isinstance(node.func, ast.Subscript):
            owner = self._resolve(node.func.value)
            if owner is not None and (
                owner.startswith("ctypes.") or owner.startswith("_winapi")
            ):
                self._record(node, "dynamic_process_lookup")
        self.generic_visit(node)


def audit_process_creation(tools_dir: Path) -> tuple[ProcessCreationFinding, ...]:
    tools_dir = Path(tools_dir)
    findings: list[ProcessCreationFinding] = []
    package = tools_dir / "dayz_mcp"
    sources = list(package.rglob("*.py")) if package.is_dir() else []
    modules = {_module_name(tools_dir, path): path for path in sources}
    available = frozenset(modules)
    pending = [
        _module_name(tools_dir, tools_dir / PurePosixPath(relative))
        for relative in sorted(_PROCESS_AUDIT_PATHS)
        if (tools_dir / PurePosixPath(relative)).is_file()
    ]
    selected: set[str] = set()
    parsed: dict[str, ast.Module] = {}
    while pending:
        module = pending.pop()
        if module in selected or module not in modules:
            continue
        selected.add(module)
        path = modules[module]
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, UnicodeError, SyntaxError):
            relative = path.relative_to(tools_dir).as_posix()
            findings.append(ProcessCreationFinding(relative, 0, "<module>", "parse_error"))
            continue
        parsed[module] = tree
        pending.extend(_imported_modules(tree, module, available) - selected)
    for module in sorted(selected):
        if module not in parsed:
            continue
        path = modules[module]
        relative = path.relative_to(tools_dir).as_posix()
        visitor = _ProcessCreationVisitor(relative)
        visitor.visit(parsed[module])
        findings.extend(visitor.findings)
        if (
            relative == "dayz_mcp/native_launcher_backend.py"
            and visitor.direct_create_process_calls == 0
        ):
            findings.append(
                ProcessCreationFinding(
                    relative,
                    0,
                    "_create_registered_launcher",
                    "create_process_call_missing",
                )
            )
        if relative == "dayz_mcp/linux_build.py" and not _sealed_dayzmake_ok(parsed[module]):
            findings.append(
                ProcessCreationFinding(
                    relative,
                    0,
                    "<module>",
                    "sealed_dayzmake_contract_invalid",
                )
            )
        if relative in _HOST_PATHS and not _host_contract_ok(parsed[module], relative):
            findings.append(
                ProcessCreationFinding(
                    relative,
                    0,
                    "<module>",
                    "host_exec_path_contract_invalid",
                )
            )
        if (
            relative == "dayz_mcp/native_launcher_backend.py"
            and visitor.direct_create_process_calls == 1
            and visitor.canonical_create_flags_definitions != 1
        ):
            findings.append(
                ProcessCreationFinding(
                    relative,
                    0,
                    "_create_registered_launcher",
                    "create_flags_contract_invalid",
                )
            )
    return tuple(
        sorted(
            findings,
            key=lambda finding: (
                finding.relative_path.casefold(),
                finding.line,
                finding.function,
                finding.kind,
            ),
        )
    )
