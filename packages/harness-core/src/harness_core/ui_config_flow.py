from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, LiteralString

from harness_core.ui_config_source import Unproven as _Unproven
from harness_core.ui_config_source import constants as _constants
from harness_core.ui_config_source import expect as _expect
from harness_core.ui_config_source import iteration as _each
from harness_core.ui_config_source import only_child as _one
from harness_core.ui_config_source import parameters as _parameters
from harness_core.ui_config_source import required_field as _field

if TYPE_CHECKING:
    from pathlib import Path

    from ast_grep_py import SgNode

    from harness_core.ui_config_source import Source


@dataclass(eq=False)
class _Shape:
    kind: str
    items: _Data = frozenset()
    shared: bool = False
    fields: dict[str, _Data] = field(default_factory=dict[str, "_Data"])


type _Data = frozenset[_Shape]
type _Scope = dict[str, _Data]
_STRING = frozenset({_Shape("string")})
_NUMBER = frozenset({_Shape("number")})
_BOOL = frozenset({_Shape("boolean")})
_NULLISH = frozenset({_Shape("nullish")})
_EMPTY: _Data = frozenset()
_GLOBALS = {"Set", "Error", "Object", "JSON", "Number", "process", "require", "undefined", "__dirname", "URL"}
_UNSAFE = {
    "__proto__",
    "prototype",
    "constructor",
    "toString",
    "toLocaleString",
    "valueOf",
    "toJSON",
    "then",
    "hasOwnProperty",
    "isPrototypeOf",
    "propertyIsEnumerable",
    "__defineGetter__",
    "__defineSetter__",
    "__lookupGetter__",
    "__lookupSetter__",
}


def _array(items: _Data) -> _Data:
    return frozenset({_Shape("array", items)})


def _elements(value: _Data, node: SgNode) -> _Data:
    _expect(bool(value) and all(v.kind == "array" for v in value), node, "This operation needs a known array receiver.")
    return frozenset(item for v in value for item in v.items)


def _unwrap(node: SgNode) -> SgNode:
    while node.kind() in ("as_expression", "parenthesized_expression", "non_null_expression"):
        node = node.named_children()[0] if node.kind() == "as_expression" else _one(node)
    return node


def _key(node: SgNode) -> str:
    _expect(
        node.kind() in ("property_identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern", "string"),
        node,
        "Use a fixed property name. Computed keys and binding patterns are unsupported here.",
    )
    key = node.text()[1:-1] if node.kind() == "string" else node.text()
    _expect(key not in _UNSAFE and "\\" not in key, node, "The property name is reserved or escaped.")
    return key


def _get(data: _Data, key: str, node: SgNode) -> _Data:
    if key == "length" and all(v.kind in ("string", "array") for v in data):
        return _NUMBER
    _expect(
        all(obj.kind == "object" for obj in data),
        node,
        "The property receiver can still be a string or a record. Narrow the alternatives at this access."
        if _STRING <= data and any(obj.kind == "object" for obj in data)
        else "Property access requires a record receiver.",
    )
    return frozenset(member for obj in data for member in obj.fields.get(key, ()))


def _args(node: SgNode) -> list[SgNode]:
    args = _field(node, "arguments")
    _expect(
        args.kind() == "arguments" and not any(c.kind() in ("?.", "optional_chain") for c in node.children()), node, "Use a direct call with an argument list."
    )
    return [arg for arg in args.named_children() if arg.kind() != "comment"]


@dataclass
class _Module:
    values: _Scope = field(default_factory=dict[str, _Data])
    functions: dict[str, SgNode] = field(default_factory=dict[str, "SgNode"])
    exports: set[str] = field(default_factory=set[str])
    checked: set[SgNode] = field(default_factory=set["SgNode"])
    reached: set[SgNode] = field(default_factory=set["SgNode"])
    active: set[SgNode] = field(default_factory=set["SgNode"])
    results: dict[tuple[SgNode, tuple[_Data, ...], frozenset[int]], _Data] = field(
        default_factory=dict[tuple["SgNode", tuple[_Data, ...], frozenset[int]], _Data]
    )

    def invoke(self, name: str, values: tuple[_Data, ...], site: SgNode, empty: frozenset[int] = frozenset()) -> _Data:
        fn = self.functions.get(name)
        if not fn or fn in self.active:
            raise _Unproven(site, "The call needs a known, non-recursive local function.")
        key = fn, values, empty
        if key not in self.results:
            self.active.add(fn)
            self.reached.add(fn)
            try:
                self.results[key] = _Frame(self, self.values.copy()).run(fn, values, empty)
            finally:
                self.active.remove(fn)
        return self.results[key]

    def declare(self, statement: SgNode) -> None:
        exported = statement.kind() == "export_statement"
        if exported and statement.children()[1].kind() == "type":
            return
        node = _field(statement, "declaration") if exported else statement
        if node.kind() in ("comment", "import_statement", "type_alias_declaration", "interface_declaration", "empty_statement"):
            return
        if exported:
            _expect(statement.children()[1] == node, statement, "Use a direct named export.")
        if node.kind() == "function_declaration":
            found = [(_field(node, "name").text(), node)]
        else:
            found = _constants(node, pair=not exported)
        for name, value in found:
            _expect(name not in self.values and name not in self.functions and name not in _GLOBALS, node, "This declaration shadows an existing binding.")
            if value.kind() in ("function_declaration", "arrow_function"):
                self.functions[name] = value
            else:
                self.values[name] = _Frame(self, self.values).data(value)
            if exported:
                self.exports.add(name)

    def proof(self, source: Source) -> set[SgNode]:
        dormant = set(self.functions.values()) - self.reached
        for op in source.calls + source.constructors + source.mutations:
            if op not in self.checked:
                _expect(not dormant.isdisjoint(op.ancestors()), op, "This operation was not verified and is outside an unused function.")
                self.checked.add(op)
        return self.checked


@dataclass
class _Frame:
    module: _Module
    scope: _Scope
    owned: dict[str, _Shape] = field(default_factory=dict[str, _Shape])
    empty: frozenset[str] = frozenset()

    def bind(self, pattern: SgNode, value: _Data) -> None:
        kind = pattern.kind()
        if kind == "array_pattern":
            items = _elements(value, pattern)
            for child in pattern.named_children():
                self.bind(child, items)
        elif kind == "object_pattern":
            _expect(all(item.kind == "object" for item in value), pattern, "The binding pattern requires record values.")
            keys: set[str] = set()
            for child in pattern.named_children():
                if child.kind() == "rest_pattern":
                    rest = frozenset(_Shape("object", fields={k: v for k, v in obj.fields.items() if k not in keys}) for obj in value)
                    self.bind(_one(child), rest)
                else:
                    key = _key(child)
                    self.bind(child, _get(value, key, child))
                    keys.add(key)
        elif kind == "assignment_pattern":
            self.bind(_field(pattern, "left"), value | self.data(_field(pattern, "right")))
        else:
            _expect(kind in ("identifier", "shorthand_property_identifier_pattern"), pattern, "Use a simple parameter binding.")
            name = pattern.text()
            _expect(name not in _GLOBALS and name not in self.scope and name not in self.module.functions, pattern, "The local name shadows another binding.")
            self.scope[name] = value

    def run(self, fn: SgNode, args: tuple[_Data, ...], empty: frozenset[int] = frozenset()) -> _Data:
        _expect(fn.kind() in ("arrow_function", "function_declaration") and fn.children()[0].kind() != "async", fn, "Use a synchronous function or arrow.")
        params = _parameters(fn)
        _expect(len(params) == len(args), fn, "The parameter count does not match the call.")
        for pattern, value in zip(params, args, strict=True):
            self.bind(pattern, value)
        self.empty |= {params[i].text() for i in empty if params[i].kind() == "identifier"}
        body = _field(fn, "body")
        if body.kind() != "statement_block":
            return self.data(body)
        statements = [s for s in body.named_children() if s.kind() != "comment"]
        _expect(bool(statements) and statements[-1].kind() == "return_statement", body, "The function must end with a return statement.")
        result = _EMPTY
        for step in statements[:-1]:
            result |= self.step(step)
        return result | self.data(_one(statements[-1]))

    def step(self, node: SgNode) -> _Data:
        kind = node.kind()
        if kind == "statement_block":
            result = _EMPTY
            for step in node.named_children():
                result |= self.step(step)
            return result
        if kind == "lexical_declaration":
            _expect(node.children()[0].kind() == "const", node, "Use a local constant.")
            var = _one(node)
            pattern, value = _field(var, "name"), _field(var, "value")
            _expect(_unwrap(value).kind() != "identifier", value, "A local constant cannot alias another binding. Use the original binding directly.")
            if value.kind() == "new_expression":
                _expect(pattern.kind() == "identifier", pattern, "A new set needs a single local binding.")
                shape = self.new_set(value)
                self.bind(pattern, _EMPTY)
                self.owned[pattern.text()] = shape
            else:
                data = self.data(value)
                self.bind(pattern, data)
                if pattern.kind() == "identifier" and (value.kind() == "object" or value.kind() == "array" and not value.named_children()):
                    self.owned[pattern.text()] = next(iter(data))
        elif kind == "if_statement":
            _expect(not node.field("alternative"), node, "This guard cannot have an else branch.")
            condition, result = _unwrap(_field(node, "condition")), _field(node, "consequence")
            self.data(condition)
            nested = _Frame(self.module, self.scope.copy(), self.owned.copy(), self.empty)
            name = self.text_test(condition)
            if name and _STRING < self.scope[name] and result.kind() == "return_statement" and _one(result).kind() == "object":
                nested.scope[name] = _STRING
                self.scope[name] -= _STRING
            return nested.step(result)
        elif kind == "for_in_statement":
            _, iterable, body = _each(node, three_fields=True)
            nested = _Frame(self.module, self.scope.copy(), self.owned.copy(), self.empty)
            nested.bind(_field(node, "left"), _elements(self.data(iterable), iterable))
            _expect(not nested.step(body), body, "The loop body must not return a value.")
        elif kind == "expression_statement":
            self.action(_one(node))
        elif kind == "return_statement":
            return self.data(_one(node))
        elif kind == "throw_statement":
            error = _one(node)
            _expect(error.kind() == "new_expression" and _field(error, "constructor").text() == "Error", error, "Throw a directly constructed Error.")
            args = _args(error)
            _expect(len(args) == 1 and self.data(args[0]) == _STRING, error, "The error message must be one string.")
            self.module.checked.add(error)
        else:
            _expect(
                kind in ("continue_statement", "comment", "interface_declaration", "type_alias_declaration"),
                node,
                "Unsupported statement in a reached function.",
            )
        return _EMPTY

    def new_set(self, node: SgNode) -> _Shape:
        _expect(_field(node, "constructor").text() == "Set", node, "Expected construction of a local set.")
        args = _args(node)
        _expect(len(args) <= 1, node, "The set takes at most one array.")
        self.module.checked.add(node)
        return _Shape("set", _elements(self.data(args[0]), args[0]) if args else _EMPTY)

    def action(self, node: SgNode) -> None:
        assignment = node.kind() == "assignment_expression"
        _expect(assignment or node.kind() == "call_expression", node, "Expected a local assignment or collection update.")
        target = _field(node, "left" if assignment else "function")
        _expect(target.kind() == "member_expression", target, "Update a property of a fresh local value.")
        receiver, key = _field(target, "object"), _key(_field(target, "property"))
        owner = self.owned.get(receiver.text())
        if not owner or owner.shared or receiver.kind() != "identifier":
            raise _Unproven(receiver, "The write receiver must be a fresh, unshared local value.")
        if assignment:
            _expect(owner.kind == "object", target, "Property writes require a fresh local record.")
            owner.fields[key] = owner.fields.get(key, _EMPTY) | self.data(_field(node, "right"))
        else:
            args = _args(node)
            _expect(len(args) == 1, node, "The collection update needs one argument.")
            arg = args[0]
            if key == "push" and owner.kind == "array":
                owner.items |= _elements(self.data(_one(arg)), arg) if arg.kind() == "spread_element" else self.data(arg)
            else:
                _expect(key == "add" and owner.kind == "set", target, "Only a local array push or set addition is supported here.")
                self.data(arg)
        _expect(not owner.shared, target, "The updated collection cannot also be shared by the new value.")
        self.module.checked.add(node)

    def text_test(self, condition: SgNode) -> str:
        if condition.kind() == "binary_expression" and _field(condition, "operator").text() == "===":
            left, right = _field(condition, "left"), _field(condition, "right")
            if left.kind() == "unary_expression" and _field(left, "operator").text() == "typeof" and right.text() in ('"string"', "'string'"):
                arg = _field(left, "argument")
                if arg.kind() == "identifier" and arg.text() in self.scope:
                    return arg.text()
        return ""

    def scaled_length(self, node: SgNode) -> _Data:
        left, right = _field(node, "left"), _field(node, "right")
        counted = left.kind() == "member_expression" and _field(left, "property").text() == "length" and not left.field("optional_chain")
        items = self.data(_field(left, "object") if counted else left)
        if counted:
            _get(items, "length", left)
        self.data(right)
        _expect(
            counted and bool(items) and all(v.kind == "array" for v in items) and bool(re.fullmatch("[1-9][0-9]*", right.text())),
            _field(node, "operator"),
            "Multiplication is unsupported in a reached data expression.",
        )
        return _NUMBER

    def data(self, node: SgNode) -> _Data:
        node = _unwrap(node)
        kind = node.kind()
        if kind in ("identifier", "shorthand_property_identifier"):
            name = node.text()
            if name not in self.scope:
                raise _Unproven(node, "This reference has no verified data binding in scope.")
            if name in self.owned:
                _expect(self.owned[name].kind != "set", node, "A local set cannot be used as data.")
                self.owned[name].shared = True
            return self.scope[name]
        if kind in ("string", "template_string"):
            for part in node.named_children():
                if part.kind() == "template_substitution":
                    self.data(_one(part))
            return _STRING
        if kind == "number":
            return _NUMBER
        if kind in ("true", "false"):
            return _BOOL
        if kind in ("null", "undefined"):
            return _NULLISH
        if kind == "object":
            fields: _Scope = {}
            for member in node.named_children():
                if member.kind() == "comment":
                    continue
                if member.kind() == "spread_element":
                    for record in self.data(_one(member)):
                        _expect(record.kind == "object", member, "The spread requires a record.")
                        for key, value in record.fields.items():
                            fields[key] = fields.get(key, _EMPTY) | value
                elif member.kind() == "pair":
                    fields[_key(_field(member, "key"))] = self.data(_field(member, "value"))
                else:
                    fields[_key(member)] = self.data(member)
            return frozenset({_Shape("object", fields=fields)})
        if kind == "array":
            items: set[_Shape] = set()
            for element in node.named_children():
                if element.kind() == "comment":
                    continue
                if element.kind() == "spread_element":
                    child = _one(element)
                    items.update(self.new_set(child).items if child.kind() == "new_expression" else _elements(self.data(child), child))
                else:
                    items.update(self.data(element))
            return _array(frozenset(items))
        if kind == "member_expression":
            return _get(self.data(_field(node, "object")), _key(_field(node, "property")), node)
        if kind == "subscript_expression":
            _expect(_field(node, "index").kind() == "number", node, "Use a numeric literal as the index.")
            data = self.data(_field(node, "object"))
            if data == _STRING:
                return data
            return _elements(data, node)
        if kind == "ternary_expression":
            condition = _unwrap(_field(node, "condition"))
            self.data(condition)
            yes, no = self, self
            if name := self.text_test(condition):
                yes = _Frame(self.module, self.scope | {name: self.scope[name] & _STRING}, self.owned, self.empty)
                no = _Frame(self.module, self.scope | {name: self.scope[name] - _STRING}, self.owned, self.empty)
            return yes.data(_field(node, "consequence")) | no.data(_field(node, "alternative"))
        if kind == "unary_expression":
            op = _field(node, "operator").text()
            _expect(op in ("!", "typeof"), node, "Only negation and type checks are supported here.")
            self.data(_field(node, "argument"))
            return _STRING if op == "typeof" else _BOOL
        if kind == "binary_expression":
            operator = _field(node, "operator")
            op = operator.text()
            if op == "*":
                return self.scaled_length(node)
            left, right = self.data(_field(node, "left")), self.data(_field(node, "right"))
            if op in ("??", "||"):
                return (left - _NULLISH) | right
            if op == "&&":
                return left | right
            if op in ("+", "-"):
                return _STRING if op == "+" and (left == _STRING or right == _STRING) else _NUMBER
            _expect(op in ("===", "!==", "<", ">", "<=", ">="), operator, "Unsupported binary operator in a data expression.")
            return _BOOL
        _expect(kind == "call_expression", node, "Expected a data expression or a direct call.")
        self.module.checked.add(node)
        return self.call(node)

    def call(self, node: SgNode) -> _Data:
        fn, args = _field(node, "function"), _args(node)
        if fn.kind() == "identifier" and fn.text() != "Number":
            empty = frozenset(i for i, arg in enumerate(args) if arg.text() in self.empty or arg.kind() == "array" and len(arg.children()) == 2)
            return self.module.invoke(fn.text(), tuple(self.data(arg) for arg in args), node, empty)
        if fn.text() in ("Number", "JSON.stringify", "Object.entries", "Object.keys", "Object.values"):
            _expect(len(args) == 1, node, "The data conversion needs one argument.")
            data = self.data(args[0])
            if fn.text() == "Number":
                return _NUMBER
            if fn.text() == "JSON.stringify":
                return _STRING
            _expect(bool(data) and all(obj.kind == "object" for obj in data), args[0], "Enumeration needs a known record.")
            values = frozenset(v for obj in data for field in obj.fields.values() for v in field)
            if fn.text() == "Object.entries":
                return _array(_array(_STRING | values))
            return _array(_STRING if fn.text() == "Object.keys" else values)
        _expect(fn.kind() == "member_expression", fn, "Use a direct method on a known receiver.")
        obj, method = _field(fn, "object"), _key(_field(fn, "property"))
        if method == "has":
            _expect(
                obj.kind() == "identifier" and (owner := self.owned.get(obj.text())) is not None and owner.kind == "set" and len(args) == 1,
                node,
                "Membership requires a local set and one argument.",
            )
            self.data(args[0])
            return _BOOL
        data = self.data(obj)
        if method == "map" and fn.field("optional_chain"):
            data = (data - _NULLISH) or _array(_EMPTY)
        if method in ("split", "startsWith"):
            _expect(data == _STRING and len(args) == 1, obj, "This method requires a string receiver and one argument.")
            if method == "split":
                _expect(args[0].kind() in ("string", "regex"), args[0], "Split on a literal string or regular expression.")
                return _array(_STRING)
            _expect(args[0].kind() == "string", args[0], "The prefix must be a string literal.")
            return _BOOL
        items = _elements(data, obj)
        if method == "slice":
            _expect(len(args) in (1, 2) and all(arg.kind() == "number" for arg in args), node, "Slice indices must be one or two numeric literals.")
            return _array(items)
        _expect(len(args) == 1, node, "This array operation needs one argument.")
        if method == "join":
            _expect(args[0].kind() == "string", args[0], "The separator must be a string literal.")
            return _STRING
        _expect(method in ("map", "filter", "flatMap", "sort"), fn, "Unsupported array method.")
        _expect(args[0].kind() == "arrow_function", args[0], "Use an inline arrow callback.")
        callback = _Frame(self.module, self.scope.copy(), empty=self.empty)
        if method == "sort":
            owned = self.owned.get(obj.text())
            fresh = obj.kind() == "call_expression" and (producer := obj.field("function")) and producer.kind() == "member_expression"
            _expect(bool(owned and owned.kind == "array" or fresh), obj, "Sort requires a fresh array receiver.")
            _expect(callback.run(args[0], (items, items)) == _NUMBER, args[0], "The sort callback must return a number.")
            return data
        params = _parameters(args[0])
        if method == "map" and obj.text() in self.empty and not fn.field("optional_chain") and len(params) == 1:
            if [part.kind() for part in params[0].children()] == ["[", "identifier", ",", "identifier", "]"]:
                nothing = _array(_NULLISH)
                callback.run(args[0], (nothing,))
                return nothing
        values = (items, _NUMBER) if len(params) == 2 else (items,)
        projected = callback.run(args[0], values)
        if method == "filter":
            return _array(items)
        return _array(_elements(projected, args[0]) if method == "flatMap" else projected)


def _imports(statement: SgNode) -> list[SgNode]:
    _expect(statement.kind() == "import_statement", statement, "Use a static named import.")
    clause = statement.named_children()[0]
    _expect(clause.kind() == "import_clause", statement, "This import needs a named binding.")
    named = _one(clause)
    _expect(named.kind() == "named_imports", named, "Use named imports for local data.")
    items = [item for item in named.named_children() if item.children()[0].kind() != "type"]
    _expect(bool(items), statement, "At least one named value import is required.")
    for item in items:
        _expect(item.kind() == "import_specifier" and not item.field("alias"), item, "Use a named import without an alias.")
    return [_field(item, "name") for item in items]


@dataclass(frozen=True)
class Failure:
    path: Path
    stage: LiteralString
    line: int
    reason: LiteralString
    via: tuple[Path, int] | None = None


def prove(
    config: Path,
    sources: dict[Path, Source],
    consumers: list[tuple[Path, Path, Source, SgNode]],
    roots: dict[SgNode, tuple[Path, str]],
    mapped: dict[SgNode, SgNode],
    causes: dict[Failure, int],
    source_lines: dict[Path, int],
    unbound: dict[tuple[Path, str], int],
) -> dict[Path, set[SgNode]]:
    if not roots:
        return {}
    edges: dict[Path, dict[SgNode, Path]] = defaultdict(dict)
    for importer, target, _, statement in consumers:
        edges[importer][statement] = target
    modules: dict[Path, _Module] = {}
    rejected: dict[Path, Failure] = {}
    callers: dict[Path, int] = {}
    visiting: set[Path] = set()

    def load(path: Path, caller: int, via: tuple[Path, int] | None = None) -> _Module | Failure:
        if path in modules:
            return modules[path]
        if path in rejected:
            return rejected[path]
        if path == config or path in visiting:
            importer, line = via or (config, caller)
            return Failure(importer, "import", line, "The import chain returns to a module already being checked.")
        if path not in sources:
            return Failure(path, "import", source_lines.get(path) or 1, "The imported module has no readable, parsed source.", via)
        callers[path] = caller
        visiting.add(path)
        module = _Module()
        stage: LiteralString = "import"
        statements = sources[path].root.named_children()
        try:
            for statement in statements:
                if statement.kind() != "import_statement" or statement.children()[1].kind() == "type":
                    continue
                if statement not in edges[path]:
                    raise _Unproven(statement, "The import must resolve to one local data module.")
                target = load(edges[path][statement], caller, (path, statement.range().start.line + 1))
                if isinstance(target, Failure):
                    rejected[path] = target
                    return target
                for binding in _imports(statement):
                    name = binding.text()
                    if name in module.values or name not in target.exports or name not in target.values:
                        raise _Unproven(binding, "The import requires a distinct binding to an exported data value.")
                    module.values[name] = target.values[name]
            stage = "initializer"
            for statement in statements:
                module.declare(statement)
        except _Unproven as exc:
            rejected[path] = Failure(path, stage, exc.line, exc.reason, via)
            return rejected[path]
        finally:
            visiting.remove(path)
        modules[path] = module
        return module

    first_call: dict[tuple[Path, str], int] = {}
    for site, builder in roots.items():
        line = site.range().start.line + 1
        first_call[builder] = min(first_call.get(builder, line), line)

    failed: dict[tuple[Path, str], tuple[SgNode, Failure]] = {}
    for site, builder in roots.items():
        if previous := failed.get(builder):
            rejected_site, failure = previous
            if failure.stage != "projection" or site not in mapped or site.range().start.index >= rejected_site.range().start.index:
                continue
        path, name = builder
        stage: LiteralString = "operation"
        try:
            module = load(path, first_call[builder])
            if isinstance(module, Failure):
                failed[builder] = site, module
                continue
            fn = module.functions.get(name)
            if name not in module.exports or not fn or fn.kind() != "function_declaration":
                raise _Unproven(fn or sources[path].root, "The builder must be a named, exported function declaration.")
            items = _elements(module.invoke(name, (), fn), fn)
            if outer := mapped.get(site):
                path, stage = config, "projection"
                args = _args(outer)
                _expect(len(args) == 1 and args[0].kind() == "arrow_function", outer, "Map the result with one inline arrow.")
                projection = _Module()
                _Frame(projection, {}).run(args[0], (items,))
                if projection.checked:
                    first = min(projection.checked, key=lambda node: node.range().start.index)
                    raise _Unproven(first, "The returned projection cannot contain calls or writes.")
        except _Unproven as exc:
            failed[builder] = site, Failure(path, stage, exc.line, exc.reason)
        except IndexError, RuntimeError, ValueError:
            if not failed:
                raise
            break
    if failed:
        for builder, (site, failure) in failed.items():
            caller = site.range().start.line + 1 if failure.stage == "projection" else first_call[builder]
            causes.setdefault(failure, caller)
        return {}
    allowed = set(roots.values())

    def invalid_consumer(presumed_bound: dict[tuple[Path, str], int]) -> tuple[Failure, int] | None:
        known = callers.copy()
        unchecked: tuple[Failure, int] | None = None
        for (root, _), caller in presumed_bound.items():
            pending = [root]
            while pending:
                path = pending.pop()
                if path != config and path not in known:
                    known[path] = caller
                    pending.extend(target for statement, target in edges[path].items() if statement.kind() == "import_statement")
        for importer, target, _, statement in consumers:
            if target not in known:
                continue
            try:
                if importer == config:
                    for binding in _imports(statement):
                        builder = target, binding.text()
                        _expect(builder in allowed or builder in presumed_bound, binding, "Only verified builder imports may consume this module here.")
                    continue
                _expect(importer in known and statement.kind() == "import_statement", statement, "Use a named import within the verified data modules.")
                if importer not in modules:
                    module = modules.get(target)
                    for binding in _imports(statement):
                        name = binding.text()
                        if module and (name not in module.exports or name not in module.values):
                            raise _Unproven(binding, "The import requires a distinct binding to an exported data value.")
            except _Unproven as exc:
                found = Failure(importer, "consumer", exc.line, exc.reason), known[target]
                if target in modules:
                    return found
                unchecked = unchecked or found
            except IndexError:
                if not presumed_bound:
                    raise
        return unchecked

    refused = invalid_consumer(presumed_bound={})
    cause = invalid_consumer(presumed_bound=unbound) if refused and unbound else refused
    if cause:
        causes.setdefault(*cause)
        return {}
    checked: dict[Path, set[SgNode]] = {}
    for path, module in modules.items():
        try:
            checked[path] = module.proof(sources[path])
        except _Unproven as exc:
            causes.setdefault(Failure(path, "operation", exc.line, exc.reason), callers[path])
            return {}
    return {} if refused else checked
