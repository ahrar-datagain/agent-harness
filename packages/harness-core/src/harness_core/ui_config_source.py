from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, LiteralString, NamedTuple

if TYPE_CHECKING:
    from ast_grep_py import SgNode


class Unproven(Exception):
    def __init__(self, node: SgNode | None = None, reason: LiteralString = "") -> None:
        super().__init__()
        self.line = node.range().start.line + 1 if node else 0
        self.reason: LiteralString = reason


def expect(condition: bool, node: SgNode | None = None, reason: LiteralString = "") -> None:
    if not condition:
        raise Unproven(node, reason)


def required_field(node: SgNode, key: str) -> SgNode:
    value = node.field(key)
    if value is None:
        raise Unproven(node, "This expression is missing a required part.")
    return value


def only_child(node: SgNode) -> SgNode:
    children = node.named_children()
    expect(len(children) == 1, node, "This form requires exactly one child.")
    return children[0]


def _named_data(var: SgNode) -> bool:
    name, value = var.field("name"), var.field("value")
    return bool(name and value and name.kind() == "identifier" and value.kind() != "arrow_function")


def constants(node: SgNode, *, pair: bool = False) -> list[tuple[str, SgNode]]:
    expect(node.kind() == "lexical_declaration" and node.children()[0].kind() == "const", node, "Expected a constant declaration.")
    declarations = node.named_children()
    both = pair and len(declarations) == 2 and all(map(_named_data, declarations))
    expect(len(declarations) == 1 or both, node, "Declare one constant per statement.")
    found: list[tuple[str, SgNode]] = []
    for var in declarations:
        name = required_field(var, "name")
        expect(name.kind() == "identifier", name, "The constant requires a single identifier.")
        found.append((name.text(), required_field(var, "value")))
    return found


def constant(node: SgNode) -> tuple[str, SgNode]:
    return constants(node)[0]


def iteration(node: SgNode, *, three_fields: bool = False) -> tuple[str, SgNode, SgNode]:
    expect(
        node.kind() == "for_in_statement" and required_field(node, "kind").text() == "const" and required_field(node, "operator").text() == "of",
        node,
        "Expected a constant binding in a for-of loop.",
    )
    name = required_field(node, "left")
    fields = [part.kind() for part in name.named_children()] if three_fields and name.kind() == "object_pattern" else []
    expect(
        name.kind() == "identifier" or fields == ["shorthand_property_identifier_pattern"] * 3,
        name,
        "The for-of loop requires a single identifier. Destructuring is unsupported here.",
    )
    return name.text(), required_field(node, "right"), required_field(node, "body")


def parameters(fn: SgNode) -> list[SgNode]:
    if param := fn.field("parameter"):
        return [param]
    names: list[SgNode] = []
    for arg in required_field(fn, "parameters").named_children():
        if arg.kind() == "required_parameter":
            expect(not arg.field("value"), arg, "The parameter must have no default value.")
            arg = required_field(arg, "pattern")
        names.append(arg)
    return names


class Problem(NamedTuple):
    operation: str
    line: int = 0


def _changes_binding(node: SgNode) -> bool:
    match node.kind():
        case "for_in_statement":
            return not node.field("kind")
        case "assignment_expression":
            left = node.field("left")
            return not left or left.text() != "module.exports"
        case "unary_expression":
            op = node.field("operator")
            return bool(op and op.kind() == "delete")
        case "augmented_assignment_expression" | "update_expression":
            return True
        case _:
            return False


def _shadows_global(name: str, parent: SgNode, node: SgNode) -> bool:
    if name in ("Object", "JSON"):
        return parent.kind() != "member_expression" or parent.field("object") != node
    if name in ("URL", "process", "__dirname", "require"):
        if parent.kind() == "variable_declarator" and parent.field("value") == node:
            return False
        return parent.kind() not in ("new_expression", "member_expression", "arguments", "call_expression")
    if name == "Error":
        return parent.kind() != "new_expression" or parent.field("constructor") != node
    if name in ("String", "RegExp"):
        return parent.kind() != "call_expression" or parent.field("function") != node
    return False


def _unwrapped(node: SgNode) -> SgNode:
    while node.kind() in ("parenthesized_expression", "as_expression"):
        parts = node.named_children()
        if not parts or node.kind() == "parenthesized_expression" and len(parts) != 1:
            break
        node = parts[0]
    return node


def _receiver_method(node: SgNode) -> str:
    parent = node.parent()
    while parent and parent.kind() in ("parenthesized_expression", "as_expression"):
        node, parent = parent, parent.parent()
    if not parent or parent.kind() != "member_expression" or parent.field("object") != node:
        return ""
    method, call = parent.field("property"), parent.parent()
    return method.text() if method and call and call.kind() == "call_expression" and call.field("function") == parent else ""


def setting(value: SgNode) -> bool:
    return value.kind() == "member_expression" and bool(re.fullmatch(r"process\.env\.[a-zA-Z_$][\w$]*", value.text()))


def string_input(value: SgNode) -> bool:
    value = _unwrapped(value)
    if value.kind() == "string":
        return True
    if value.kind() == "binary_expression":
        left, right, op = value.field("left"), value.field("right"), value.field("operator")
        if not (left and right and right.kind() == "string" and op and op.text() in ("||", "??")):
            return False
        value = left
    return setting(value)


def _data_use(node: SgNode, proven: set[SgNode]) -> bool:
    for parent in node.ancestors():
        if parent in proven:
            return True
        kind = parent.kind()
        if kind == "pair":
            return parent.field("value") == node
        if kind in ("expression_statement", "return_statement", "throw_statement", "array", "object"):
            return True
        if kind not in ("parenthesized_expression", "binary_expression", "arguments", "template_substitution", "template_string", "member_expression"):
            return False
        node = parent
    return False


def _unverified_escape(literal: SgNode, uses: dict[str, list[SgNode]], proven: set[SgNode]) -> SgNode | None:
    parent = literal.parent()
    if parent and parent.kind() == "variable_declarator" and parent.field("value") == literal:
        name = parent.field("name")
        if not name or name.kind() != "identifier":
            return literal
        return next((use for use in uses[name.text()] if use != name and not _data_use(use, proven)), None)
    return None if _data_use(literal, proven) else literal


def _branch(statement: SgNode, kind: str, value: str) -> bool:
    node = statement.field("consequence")
    if node and node.kind() == "statement_block":
        children = [c for c in node.named_children() if c.kind() != "comment"]
        node = children[0] if len(children) == 1 else None
    return bool(node and node.kind() == kind and [v.kind() for v in node.named_children()] == [value])


def _empty_guard(statement: SgNode, name: str) -> bool:
    if not (condition := statement.field("condition")):
        return False
    test = _unwrapped(condition)
    if test.kind() == "unary_expression":
        op, arg = test.field("operator"), test.field("argument")
        return bool(op and op.text() == "!" and arg and arg.text() == name)
    if test.kind() != "binary_expression" or not (op := test.field("operator")) or op.text() != "||":
        return False
    for side, expected in (("left", ("undefined",)), ("right", ('""', "''"))):
        part = test.field(side)
        if not part or part.kind() != "binary_expression" or not (operator := part.field("operator")) or operator.text() != "===":
            return False
        left, right = part.field("left"), part.field("right")
        if not left or left.text() != name or not right or right.text() not in expected:
            return False
    return True


@dataclass
class Source:
    root: SgNode
    calls: list[SgNode] = field(default_factory=list["SgNode"])
    constructors: list[SgNode] = field(default_factory=list["SgNode"])
    mutations: list[SgNode] = field(default_factory=list["SgNode"])
    shadow: SgNode | None = None
    constants: dict[str, SgNode] = field(default_factory=dict[str, "SgNode"])
    ambiguous: set[str] = field(default_factory=set[str])
    used_outside_tuple: set[str] = field(default_factory=set[str])
    used_outside_test: set[str] = field(default_factory=set[str])
    uses: dict[str, list[SgNode]] = field(default_factory=dict[str, list["SgNode"]])

    def identifier(self, node: SgNode) -> None:
        parent = node.parent()
        if not parent or node.kind() == "type_identifier" and parent.kind() not in ("class_declaration", "abstract_class_declaration", "class"):
            return
        name = node.text()
        if not self.shadow and _shadows_global(name, parent, node):
            self.shadow = node
        if parent.kind() == "variable_declarator" and parent.field("name") == node:
            declaration = parent.parent()
            if (
                declaration
                and declaration.children()[0].kind() == "const"
                and (scope := declaration.parent())
                and scope.kind() in ("program", "statement_block", "export_statement")
            ):
                if name not in self.constants:
                    self.constants[name] = parent
                    return
            self.ambiguous.add(name)
            return
        if parent.kind() == "type_query":
            return
        method = _receiver_method(node)
        if method not in ("includes", "join"):
            self.used_outside_tuple.add(name)
        if method == "test":
            return
        self.used_outside_test.add(name)
        if parent.kind() == "arrow_function" and parent.field("body") == node and (params := parent.field("parameters")) and not params.named_children():
            return
        if parent.kind() == "export_statement" and parent.field("value") == node:
            return
        if parent.kind() not in (
            "member_expression",
            "arguments",
            "binary_expression",
            "unary_expression",
            "parenthesized_expression",
            "as_expression",
            "template_substitution",
            "return_statement",
            "ternary_expression",
            "pair",
            "array",
            "object",
            "variable_declarator",
        ):
            self.ambiguous.add(name)

    def value(self, node: SgNode) -> SgNode:
        node = _unwrapped(node)
        if node.kind() != "identifier" or (name := node.text()) in self.ambiguous or not (var := self.constants.get(name)):
            return node
        declaration, value = var.parent(), var.field("value")
        scope = declaration.parent() if declaration else None
        if scope and scope.kind() == "export_statement":
            scope = scope.parent()
        if not value or scope not in node.ancestors() or var.range().end.index > node.range().start.index:
            return node
        value = _unwrapped(value)
        if value.kind() == "regex" and name in self.used_outside_test:
            return node
        if value.kind() == "array" and name in self.used_outside_tuple:
            return node
        return value

    def config_value(self, node: SgNode) -> SgNode:
        if node.kind() != "identifier" or len(self.uses[node.text()]) == 2:
            return self.value(node)
        name = node.text()
        var = self.constants.get(name)
        if not var or not (decl := var.parent()) or decl.parent() != self.root or var.range().end.index > node.range().start.index:
            return node
        value = var.field("value")
        if not value or value.kind() != "object":
            return node
        hidden: set[SgNode] = set()
        for prop in value.named_children():
            fn = prop.field("value") if prop.kind() == "pair" else prop
            if not fn or fn.kind() not in ("arrow_function", "method_definition"):
                continue
            params = fn.field("parameters")
            args = params.named_children() if params else [fn.field("parameter")]
            if len(args) != 1 or not (arg := args[0]) or arg.field("value"):
                continue
            param = arg.field("pattern") or arg
            if param.kind() == "identifier" and param.text() == name and (body := fn.field("body")):
                hidden.update((param, body))
        if all(use == node or use == var.field("name") or use in hidden or not hidden.isdisjoint(use.ancestors()) for use in self.uses[name]):
            return value
        return node

    def direct_calls(self, name: SgNode, *, builder: bool = False) -> list[SgNode]:
        calls: list[SgNode] = []
        for use in self.uses.get(name.text(), ()):
            if name == use:
                continue
            call = use.parent()
            if not call or call.kind() != "call_expression" or call.field("function") != use:
                if builder:
                    raise Unproven(use, "This use of the imported builder must be a direct call.")
                return []
            calls.append(call)
        return calls

    def setting_calls(self, name: SgNode) -> str | None:
        key = None
        for call in self.direct_calls(name):
            if call.field("optional_chain"):
                return None
            var = call.parent()
            declaration = var.parent() if var and var.kind() == "variable_declarator" and var.field("value") == call else None
            if not declaration or declaration.children()[0].kind() != "const" or not (scope := declaration.parent()):
                return None
            if scope != self.root and not (scope.kind() == "export_statement" and scope.parent() == self.root):
                return None
            args = call.field("arguments")
            if not args or args.kind() != "arguments" or len(values := args.named_children()) != 1 or not setting(values[0]):
                return None
            if key and key != values[0].text():
                return None
            key = values[0].text()
        return key

    def check_builder_calls(self, name: SgNode, sites: set[SgNode]) -> None:
        calls = self.direct_calls(name, builder=True)
        if set(calls) != sites:
            extra = next((call for call in calls if call not in sites), name)
            raise Unproven(extra, "Every use of this import must be a direct builder call in a supported spread.")
        for call in calls:
            args = call.field("arguments")
            expect(
                bool(args and args.kind() == "arguments" and not args.named_children() and not call.field("optional_chain")),
                call,
                "The builder requires a direct call with no arguments.",
            )

    @cached_property
    def validators(self) -> dict[str, tuple[str, set[SgNode]]]:
        found: dict[str, tuple[str, set[SgNode]]] = {}
        for export in self.root.named_children():
            fn = export.field("declaration")
            if (
                export.kind() != "export_statement"
                or not fn
                or fn.kind() != "function_declaration"
                or export.children()[1] != fn
                or fn.children()[0].kind() != "function"
            ):
                continue
            name, params, body = fn.field("name"), fn.field("parameters"), fn.field("body")
            if not name or not params or not body or len(args := params.named_children()) != 1:
                continue
            arg = args[0]
            param = arg.field("pattern") if arg.kind() == "required_parameter" else arg
            if not param or param.kind() != "identifier" or arg.field("value") or not (key := self.setting_calls(name)):
                continue
            steps = [s for s in body.named_children() if s.kind() != "comment"]
            if [s.kind() for s in steps] != ["if_statement", "if_statement", "return_statement"]:
                continue
            first, check, result = steps
            if first.field("alternative") or check.field("alternative") or [n.text() for n in result.named_children()] != [param.text()]:
                continue
            if (
                not _empty_guard(first, param.text())
                or not _branch(first, "return_statement", "null")
                or not _branch(check, "throw_statement", "new_expression")
            ):
                continue
            nested = ("arrow_function", "function_expression", "generator_function", "class", "method_definition")
            if check.find(any=[{"kind": k} for k in nested]):
                continue
            found[name.text()] = key, {n for n in check.find_all(kind="identifier") if n.text() == param.text()}
        return found

    def accepts_validators(self, statement: SgNode, validators: dict[str, tuple[str, set[SgNode]]]) -> bool:
        if statement.kind() != "import_statement" or statement.children()[1].kind() == "type":
            return False
        if statement.find(kind="namespace_import") or self.shadow:
            return False
        for item in statement.find_all(kind="import_specifier"):
            name = item.field("name")
            if name and (validator := validators.get(name.text())):
                if item.field("alias") or item.children()[0].kind() == "type" or self.setting_calls(name) != validator[0]:
                    return False
        return True

    @cached_property
    def validation(self) -> set[SgNode]:
        parameters = {node for _, uses in self.validators.values() for node in uses}
        tuples: dict[SgNode, bool] = {}
        strings: set[SgNode] = set()
        tests: set[SgNode] = set()
        for call in reversed(self.calls):
            fn, args = call.field("function"), call.field("arguments")
            if not fn or fn.kind() != "member_expression" or not args or args.kind() != "arguments":
                continue
            obj, method = fn.field("object"), fn.field("property")
            if not obj or not method:
                continue
            params = [p for p in args.named_children() if p.kind() != "comment"]
            if (
                method.text() == "test"
                and len(params) == 1
                and self.value(obj).kind() == "regex"
                and (params[0] in parameters or string_input(self.value(params[0])))
            ):
                tests.add(call)
            elif method.text() in ("includes", "join") and len(params) == 1:
                items = self.value(obj)
                if items.kind() != "array":
                    continue
                if items not in tuples:
                    parts = items.named_children()
                    tuples[items] = bool(parts) and all(part.kind() == "string" for part in parts) and all(c.kind() != "," for c in items.children()[1:-1:2])
                if not tuples[items]:
                    continue
                if method.text() == "includes" and string_input(self.value(params[0])):
                    tests.add(call)
                elif method.text() == "join" and params[0].kind() == "string":
                    strings.add(call)
            elif (
                method.text() == "slice"
                and len(params) in (1, 2)
                and all(p.kind() == "number" for p in params)
                and (obj in parameters or string_input(self.value(obj)))
            ):
                strings.add(call)
            elif fn.text() == "JSON.stringify" and len(params) == 1 and (params[0] in strings or string_input(self.value(params[0]))):
                strings.add(call)
        proven = tests | strings
        for obj in self.constructors:
            parent, ctor, args = obj.parent(), obj.field("constructor"), obj.field("arguments")
            if not parent or parent.kind() != "throw_statement" or not ctor or ctor.text() != "Error" or not args:
                continue
            params = [p for p in args.named_children() if p.kind() != "comment"]
            if len(params) == 1 and self.message(params[0], strings):
                proven.add(obj)
        return proven

    def message(self, node: SgNode, strings: set[SgNode]) -> bool:
        node = _unwrapped(node)
        if node.kind() == "template_string":
            return all(
                len(parts := part.named_children()) == 1 and self.message(parts[0], strings)
                for part in node.named_children()
                if part.kind() == "template_substitution"
            )
        if node.kind() == "binary_expression" and (op := node.field("operator")) and op.text() == "+":
            return all(self.message(part, strings) for part in node.named_children())
        return node in strings or string_input(self.value(node))


def parse(path: Path, text: str) -> Source | Problem:
    if not text:
        return Problem("source")
    if invalid := re.search("[\0\ufffd]", text):
        return Problem("encoding", text.count("\n", 0, invalid.start()) + 1)
    try:
        from ast_grep_py import SgRoot

        language = {".tsx": "tsx", ".ts": "typescript"}.get(path.suffix, "javascript")
        root = SgRoot(text, language).root()
    except ImportError:
        return Problem("parser")
    source = Source(root)
    escaped = "\\" in text
    literals: dict[SgNode, None] = {}
    pending = [root]
    while pending:
        node = pending.pop()
        kind, span = node.kind(), node.range()
        if kind == "ERROR" or span.start.index == span.end.index:
            return Problem("syntax", span.start.line + 1)
        if kind in ("with_statement", "decorator"):
            return Problem("source", span.start.line + 1)
        if kind == "call_expression":
            source.calls.append(node)
        elif kind == "new_expression":
            source.constructors.append(node)
        elif kind in ("identifier", "shorthand_property_identifier_pattern", "shorthand_property_identifier", "type_identifier"):
            source.identifier(node)
            source.uses.setdefault(node.text(), []).append(node)
        elif _changes_binding(node):
            source.mutations.append(node)
        children = node.children()
        if escaped and not children and kind not in ("comment", "regex_pattern") and "\\" in node.text():
            if kind != "escape_sequence" or not (literal := node.parent()) or literal.kind() not in ("string", "template_string"):
                return Problem("escape", span.start.line + 1)
            literals[literal] = None
        pending.extend(reversed(children))
    for literal in literals:
        if unsafe := _unverified_escape(literal, source.uses, source.validation):
            return Problem("escape", unsafe.range().start.line + 1)
    return source
