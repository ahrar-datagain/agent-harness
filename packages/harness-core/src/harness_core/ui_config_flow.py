from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from harness_core.ui_config_source import Unproven as _Unproven
from harness_core.ui_config_source import constant as _const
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


def _elements(value: _Data) -> _Data:
    _expect(bool(value) and all(v.kind == "array" for v in value))
    return frozenset(item for v in value for item in v.items)


def _unwrap(node: SgNode) -> SgNode:
    while node.kind() in ("as_expression", "parenthesized_expression", "non_null_expression"):
        node = node.named_children()[0] if node.kind() == "as_expression" else _one(node)
    return node


def _key(node: SgNode) -> str:
    _expect(node.kind() in ("property_identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern", "string"))
    key = node.text()[1:-1] if node.kind() == "string" else node.text()
    _expect(key not in _UNSAFE and "\\" not in key)
    return key


def _get(data: _Data, key: str) -> _Data:
    if key == "length" and all(v.kind in ("string", "array") for v in data):
        return _NUMBER
    _expect(all(obj.kind == "object" for obj in data))
    return frozenset(member for obj in data for member in obj.fields.get(key, ()))


def _args(node: SgNode) -> list[SgNode]:
    args = _field(node, "arguments")
    _expect(args.kind() == "arguments" and not any(c.kind() in ("?.", "optional_chain") for c in node.children()))
    return [arg for arg in args.named_children() if arg.kind() != "comment"]


@dataclass
class _Module:
    values: _Scope = field(default_factory=dict[str, _Data])
    functions: dict[str, SgNode] = field(default_factory=dict[str, "SgNode"])
    exports: set[str] = field(default_factory=set[str])
    checked: set[SgNode] = field(default_factory=set["SgNode"])
    reached: set[SgNode] = field(default_factory=set["SgNode"])
    active: set[SgNode] = field(default_factory=set["SgNode"])
    results: dict[tuple[SgNode, tuple[_Data, ...]], _Data] = field(default_factory=dict[tuple["SgNode", tuple[_Data, ...]], _Data])

    def invoke(self, name: str, values: tuple[_Data, ...]) -> _Data:
        fn = self.functions.get(name)
        if not fn or fn in self.active:
            raise _Unproven
        key = fn, values
        if key not in self.results:
            self.active.add(fn)
            self.reached.add(fn)
            self.results[key] = _Frame(self, self.values.copy()).run(fn, values)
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
            _expect(statement.children()[1] == node)
        if node.kind() == "function_declaration":
            name, value = _field(node, "name").text(), node
        else:
            name, value = _const(node)
        _expect(name not in self.values and name not in self.functions and name not in _GLOBALS)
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
                _expect(not dormant.isdisjoint(op.ancestors()))
                self.checked.add(op)
        return self.checked


@dataclass
class _Frame:
    module: _Module
    scope: _Scope
    owned: dict[str, _Shape] = field(default_factory=dict[str, _Shape])

    def bind(self, pattern: SgNode, value: _Data) -> None:
        kind = pattern.kind()
        if kind == "array_pattern":
            items = _elements(value)
            for child in pattern.named_children():
                self.bind(child, items)
        elif kind == "object_pattern":
            _expect(all(item.kind == "object" for item in value))
            keys: set[str] = set()
            for child in pattern.named_children():
                if child.kind() == "rest_pattern":
                    rest = frozenset(_Shape("object", fields={k: v for k, v in obj.fields.items() if k not in keys}) for obj in value)
                    self.bind(_one(child), rest)
                else:
                    key = _key(child)
                    self.bind(child, _get(value, key))
                    keys.add(key)
        elif kind == "assignment_pattern":
            self.bind(_field(pattern, "left"), value | self.data(_field(pattern, "right")))
        else:
            _expect(kind in ("identifier", "shorthand_property_identifier_pattern"))
            name = pattern.text()
            _expect(name not in _GLOBALS and name not in self.scope and name not in self.module.functions)
            self.scope[name] = value

    def run(self, fn: SgNode, args: tuple[_Data, ...]) -> _Data:
        _expect(fn.kind() in ("arrow_function", "function_declaration") and fn.children()[0].kind() != "async")
        params = _parameters(fn)
        _expect(len(params) == len(args))
        for pattern, value in zip(params, args, strict=True):
            self.bind(pattern, value)
        body = _field(fn, "body")
        if body.kind() != "statement_block":
            return self.data(body)
        statements = [s for s in body.named_children() if s.kind() != "comment"]
        _expect(bool(statements) and statements[-1].kind() == "return_statement")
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
            _expect(node.children()[0].kind() == "const")
            var = _one(node)
            pattern, value = _field(var, "name"), _field(var, "value")
            _expect(_unwrap(value).kind() != "identifier")
            if value.kind() == "new_expression":
                _expect(pattern.kind() == "identifier")
                shape = self.new_set(value)
                self.bind(pattern, _EMPTY)
                self.owned[pattern.text()] = shape
            else:
                data = self.data(value)
                self.bind(pattern, data)
                if pattern.kind() == "identifier" and (value.kind() == "object" or value.kind() == "array" and not value.named_children()):
                    self.owned[pattern.text()] = next(iter(data))
        elif kind == "if_statement":
            _expect(not node.field("alternative"))
            self.data(_field(node, "condition"))
            nested = _Frame(self.module, self.scope.copy(), self.owned.copy())
            return nested.step(_field(node, "consequence"))
        elif kind == "for_in_statement":
            _, iterable, body = _each(node)
            nested = _Frame(self.module, self.scope.copy(), self.owned.copy())
            nested.bind(_field(node, "left"), _elements(self.data(iterable)))
            _expect(not nested.step(body))
        elif kind == "expression_statement":
            self.action(_one(node))
        elif kind == "return_statement":
            return self.data(_one(node))
        elif kind == "throw_statement":
            error = _one(node)
            _expect(error.kind() == "new_expression" and _field(error, "constructor").text() == "Error")
            args = _args(error)
            _expect(len(args) == 1 and self.data(args[0]) == _STRING)
            self.module.checked.add(error)
        else:
            _expect(kind in ("continue_statement", "comment", "interface_declaration", "type_alias_declaration"))
        return _EMPTY

    def new_set(self, node: SgNode) -> _Shape:
        _expect(_field(node, "constructor").text() == "Set")
        args = _args(node)
        _expect(len(args) <= 1)
        self.module.checked.add(node)
        return _Shape("set", _elements(self.data(args[0])) if args else _EMPTY)

    def action(self, node: SgNode) -> None:
        assignment = node.kind() == "assignment_expression"
        _expect(assignment or node.kind() == "call_expression")
        target = _field(node, "left" if assignment else "function")
        _expect(target.kind() == "member_expression")
        receiver, key = _field(target, "object"), _key(_field(target, "property"))
        owner = self.owned.get(receiver.text())
        if not owner or owner.shared or receiver.kind() != "identifier":
            raise _Unproven
        if assignment:
            _expect(owner.kind == "object")
            owner.fields[key] = owner.fields.get(key, _EMPTY) | self.data(_field(node, "right"))
        else:
            args = _args(node)
            _expect(len(args) == 1)
            arg = args[0]
            if key == "push" and owner.kind == "array":
                owner.items |= _elements(self.data(_one(arg))) if arg.kind() == "spread_element" else self.data(arg)
            else:
                _expect(key == "add" and owner.kind == "set")
                self.data(arg)
        _expect(not owner.shared)
        self.module.checked.add(node)

    def data(self, node: SgNode) -> _Data:
        node = _unwrap(node)
        kind = node.kind()
        if kind in ("identifier", "shorthand_property_identifier"):
            name = node.text()
            if name not in self.scope:
                raise _Unproven
            if name in self.owned:
                _expect(self.owned[name].kind != "set")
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
                if member.kind() == "spread_element":
                    for record in self.data(_one(member)):
                        _expect(record.kind == "object")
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
                if element.kind() == "spread_element":
                    child = _one(element)
                    items.update(self.new_set(child).items if child.kind() == "new_expression" else _elements(self.data(child)))
                else:
                    items.update(self.data(element))
            return _array(frozenset(items))
        if kind == "member_expression":
            return _get(self.data(_field(node, "object")), _key(_field(node, "property")))
        if kind == "subscript_expression":
            _expect(_field(node, "index").kind() == "number")
            data = self.data(_field(node, "object"))
            if data == _STRING:
                return data
            return _elements(data)
        if kind == "ternary_expression":
            condition = _unwrap(_field(node, "condition"))
            self.data(condition)
            yes, no = self, self
            if condition.kind() == "binary_expression" and _field(condition, "operator").text() == "===":
                left, right = _field(condition, "left"), _field(condition, "right")
                if left.kind() == "unary_expression" and _field(left, "operator").text() == "typeof" and right.text() in ('"string"', "'string'"):
                    arg = _field(left, "argument")
                    if arg.kind() == "identifier" and (name := arg.text()) in self.scope:
                        yes = _Frame(self.module, self.scope | {name: self.scope[name] & _STRING}, self.owned)
                        no = _Frame(self.module, self.scope | {name: self.scope[name] - _STRING}, self.owned)
            return yes.data(_field(node, "consequence")) | no.data(_field(node, "alternative"))
        if kind == "unary_expression":
            op = _field(node, "operator").text()
            _expect(op in ("!", "typeof"))
            self.data(_field(node, "argument"))
            return _STRING if op == "typeof" else _BOOL
        if kind == "binary_expression":
            op = _field(node, "operator").text()
            left, right = self.data(_field(node, "left")), self.data(_field(node, "right"))
            if op in ("??", "||"):
                return (left - _NULLISH) | right
            if op == "&&":
                return left | right
            if op in ("+", "-"):
                return _STRING if op == "+" and (left == _STRING or right == _STRING) else _NUMBER
            _expect(op in ("===", "!==", "<", ">", "<=", ">="))
            return _BOOL
        _expect(kind == "call_expression")
        self.module.checked.add(node)
        return self.call(node)

    def call(self, node: SgNode) -> _Data:
        fn, args = _field(node, "function"), _args(node)
        if fn.kind() == "identifier" and fn.text() != "Number":
            return self.module.invoke(fn.text(), tuple(self.data(arg) for arg in args))
        if fn.text() in ("Number", "JSON.stringify", "Object.entries", "Object.keys", "Object.values"):
            _expect(len(args) == 1)
            data = self.data(args[0])
            if fn.text() == "Number":
                return _NUMBER
            if fn.text() == "JSON.stringify":
                return _STRING
            _expect(bool(data) and all(obj.kind == "object" for obj in data))
            values = frozenset(v for obj in data for field in obj.fields.values() for v in field)
            if fn.text() == "Object.entries":
                return _array(_array(_STRING | values))
            return _array(_STRING if fn.text() == "Object.keys" else values)
        _expect(fn.kind() == "member_expression")
        obj, method = _field(fn, "object"), _key(_field(fn, "property"))
        if method == "has":
            _expect(obj.kind() == "identifier" and (owner := self.owned.get(obj.text())) is not None and owner.kind == "set" and len(args) == 1)
            self.data(args[0])
            return _BOOL
        data = self.data(obj)
        if method == "map" and fn.field("optional_chain"):
            data = (data - _NULLISH) or _array(_EMPTY)
        if method in ("split", "startsWith"):
            _expect(data == _STRING and len(args) == 1)
            if method == "split":
                _expect(args[0].kind() in ("string", "regex"))
                return _array(_STRING)
            _expect(args[0].kind() == "string")
            return _BOOL
        items = _elements(data)
        if method == "slice":
            _expect(len(args) in (1, 2) and all(arg.kind() == "number" for arg in args))
            return _array(items)
        _expect(len(args) == 1)
        if method == "join":
            _expect(args[0].kind() == "string")
            return _STRING
        _expect(method in ("map", "filter", "flatMap", "sort") and args[0].kind() == "arrow_function")
        callback = _Frame(self.module, self.scope.copy())
        if method == "sort":
            owned = self.owned.get(obj.text())
            fresh = obj.kind() == "call_expression" and (producer := obj.field("function")) and producer.kind() == "member_expression"
            _expect(bool(owned and owned.kind == "array" or fresh))
            _expect(callback.run(args[0], (items, items)) == _NUMBER)
            return data
        values = (items, _NUMBER) if len(_parameters(args[0])) == 2 else (items,)
        projected = callback.run(args[0], values)
        if method == "filter":
            return _array(items)
        return _array(_elements(projected) if method == "flatMap" else projected)


def _imports(statement: SgNode) -> list[SgNode]:
    _expect(statement.kind() == "import_statement")
    clause = statement.named_children()[0]
    _expect(clause.kind() == "import_clause")
    named = _one(clause)
    _expect(named.kind() == "named_imports")
    items = [item for item in named.named_children() if item.children()[0].kind() != "type"]
    _expect(bool(items) and all(item.kind() == "import_specifier" and not item.field("alias") for item in items))
    return [_field(item, "name") for item in items]


def prove(
    config: Path,
    sources: dict[Path, Source],
    consumers: list[tuple[Path, Path, Source, SgNode]],
    roots: dict[SgNode, tuple[Path, str]],
    mapped: dict[SgNode, SgNode],
) -> dict[Path, set[SgNode]]:
    if not roots:
        return {}
    edges: dict[Path, dict[SgNode, Path]] = defaultdict(dict)
    for importer, target, _, statement in consumers:
        edges[importer][statement] = target
    modules: dict[Path, _Module] = {}
    visiting: set[Path] = set()

    def load(path: Path) -> _Module:
        if path in modules:
            return modules[path]
        if path == config or path in visiting or path not in sources:
            raise _Unproven
        visiting.add(path)
        module = _Module()
        for statement in sources[path].root.named_children():
            if statement.kind() != "import_statement" or statement.children()[1].kind() == "type":
                continue
            if statement not in edges[path]:
                raise _Unproven
            target = load(edges[path][statement])
            for binding in _imports(statement):
                name = binding.text()
                if name in module.values or name not in target.exports or name not in target.values:
                    raise _Unproven
                module.values[name] = target.values[name]
        for statement in sources[path].root.named_children():
            module.declare(statement)
        visiting.remove(path)
        modules[path] = module
        return module

    try:
        for site, (path, name) in roots.items():
            module = load(path)
            fn = module.functions.get(name)
            if name not in module.exports or not fn or fn.kind() != "function_declaration":
                raise _Unproven
            items = _elements(module.invoke(name, ()))
            if outer := mapped.get(site):
                args = _args(outer)
                _expect(len(args) == 1 and args[0].kind() == "arrow_function")
                projection = _Module()
                _Frame(projection, {}).run(args[0], (items,))
                _expect(not projection.checked)
        allowed = set(roots.values())
        for importer, target, _, statement in consumers:
            if target not in modules:
                continue
            if importer == config:
                for binding in _imports(statement):
                    _expect((target, binding.text()) in allowed)
            else:
                _expect(importer in modules and statement.kind() == "import_statement")
        return {path: module.proof(sources[path]) for path, module in modules.items()}
    except _Unproven:
        return {}
