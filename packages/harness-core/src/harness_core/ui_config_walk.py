from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from ast_grep_py import SgNode


class Scope(Protocol):
    functions: dict[str, str]
    constants: dict[str, SgNode]

    def values(self, node: SgNode) -> set[str]: ...
    def hash_call(self, call: SgNode) -> bool: ...


@dataclass(frozen=True)
class Walk:
    recursive: bool
    exclusions: tuple[tuple[str, str], ...]

    def affects(self, parts: tuple[str, ...], modified: bool) -> bool:
        if self.recursive:
            return all(map(self.includes, parts))
        return (len(parts) == 1 or not modified) and self.includes(parts[0])

    def includes(self, name: str) -> bool:
        for op, literal in self.exclusions:
            if op == "==" and name == literal or op == "startsWith" and name.startswith(literal) or op == "endsWith" and name.endswith(literal):
                return False
        return True


class _Unproven(Exception):
    pass


def _expect(condition: bool) -> None:
    if not condition:
        raise _Unproven


def _field(node: SgNode, key: str) -> SgNode:
    value = node.field(key)
    if value is None:
        raise _Unproven
    return value


def _one(node: SgNode) -> SgNode:
    children = node.named_children()
    _expect(len(children) == 1)
    return children[0]


def _expression(node: SgNode) -> SgNode:
    while node.kind() in ("statement_block", "expression_statement", "parenthesized_expression", "non_null_expression"):
        node = _one(node)
    return node


def _call(node: SgNode, method: str, scope: Scope | None = None) -> list[SgNode]:
    call = _expression(node)
    _expect(call.kind() == "call_expression")
    fn = _field(call, "function").text()
    _expect((scope.functions.get(fn) if scope else fn) == method)
    return _field(call, "arguments").named_children()


def _const(node: SgNode) -> tuple[str, SgNode]:
    _expect(node.kind() == "lexical_declaration" and node.children()[0].kind() == "const")
    var = _one(node)
    name = _field(var, "name")
    _expect(name.kind() == "identifier")
    return name.text(), _field(var, "value")


def _each(node: SgNode) -> tuple[str, SgNode, SgNode]:
    _expect(node.kind() == "for_in_statement" and _field(node, "kind").text() == "const" and _field(node, "operator").text() == "of")
    name = _field(node, "left")
    _expect(name.kind() == "identifier")
    return name.text(), _field(node, "right"), _field(node, "body")


def _bind(scope: dict[str, str], name: str, kind: str) -> None:
    _expect(name not in scope and name not in ("Set", "Object", "JSON", "process", "require", "__dirname", "URL"))
    scope[name] = kind


def _projection(node: SgNode, scope: dict[str, str], proven: set[SgNode]) -> str:
    node = _expression(node)
    kind = node.kind()
    if kind in ("string", "number", "true", "false", "null"):
        return "value"
    if kind in ("identifier", "shorthand_property_identifier"):
        _expect(node.text() in scope and scope[node.text()] not in ("set", "function"))
        return scope[node.text()]
    if kind == "member_expression":
        _expect(_field(node, "property").kind() == "property_identifier")
        _projection(_field(node, "object"), scope, proven)
        return "value"
    if kind == "binary_expression":
        _expect(_field(node, "operator").text() in ("??", "||"))
        _projection(_field(node, "left"), scope, proven)
        _projection(_field(node, "right"), scope, proven)
        return "value"
    if kind in ("object", "array"):
        for item in node.named_children():
            if kind == "object" and item.kind() != "shorthand_property_identifier":
                _expect(item.kind() == "pair" and _field(item, "key").kind() in ("property_identifier", "string"))
                item = _field(item, "value")
            _projection(item, scope, proven)
        return kind
    _expect(kind == "call_expression")
    proven.add(node)
    fn = _field(node, "function")
    arg = _one(_field(node, "arguments"))
    if fn.text() in ("Object.entries", "Object.keys", "Object.values"):
        _projection(arg, scope, proven)
        return "array"
    _expect(_field(fn, "property").text() in ("map", "flatMap") and _projection(_field(fn, "object"), scope, proven) == "array")
    _expect(arg.kind() == "arrow_function")
    param = arg.field("parameter") or _one(_field(arg, "parameters"))
    if param.kind() == "required_parameter":
        _expect(not param.field("value"))
        param = _field(param, "pattern")
    names = param.named_children() if param.kind() == "array_pattern" else [param]
    nested = scope.copy()
    for name in names:
        _expect(name.kind() == "identifier")
        _bind(nested, name.text(), "value")
    body = _field(arg, "body")
    if body.kind() == "statement_block":
        ret = _one(body)
        _expect(ret.kind() == "return_statement")
        body = _one(ret)
    _projection(body, nested, proven)
    return "array"


def _local_data(statements: list[SgNode], scope: dict[str, str], proven: set[SgNode], *, module: bool = False) -> None:
    for node in statements:
        if node.kind() in ("comment", "type_alias_declaration", "interface_declaration"):
            continue
        if module and node.kind() == "export_statement":
            node = _field(node, "declaration")
        if module and node.kind() == "function_declaration":
            _expect(not _field(node, "parameters").named_children())
            _bind(scope, _field(node, "name").text(), "function")
            _local_data(_field(node, "body").named_children(), scope.copy(), proven)
        elif node.kind() == "lexical_declaration":
            name, value = _const(node)
            if not module and value.kind() == "new_expression":
                _expect(_field(value, "constructor").text() == "Set" and not _field(value, "arguments").named_children())
                proven.add(value)
                _bind(scope, name, "set")
            elif not module and value.kind() == "array" and not value.named_children():
                _bind(scope, name, "output")
            else:
                _expect(value.kind() != "identifier")
                _bind(scope, name, _projection(value, scope, proven))
        elif not module and node.kind() == "for_in_statement":
            item, source, body = _each(node)
            _expect(_projection(source, scope, proven) == "array" and body.kind() == "statement_block")
            local = scope.copy()
            _bind(local, item, "value")
            _local_data(body.named_children(), local, proven)
        elif not module and node.kind() == "return_statement":
            _projection(_one(node), scope, proven)
        else:
            _expect(not module)
            if node.kind() == "if_statement":
                _expect(not node.field("alternative") and _expression(_field(node, "consequence")).kind() == "continue_statement")
                call = _expression(_field(node, "condition"))
                actions = {"has": "set"}
            else:
                _expect(node.kind() == "expression_statement")
                call = _expression(node)
                actions = {"add": "set", "push": "output"}
            _expect(call.kind() == "call_expression")
            proven.add(call)
            fn = _field(call, "function")
            target, action = _field(fn, "object"), _field(fn, "property").text()
            _expect(target.kind() == "identifier" and action in actions and scope.get(target.text()) == actions[action])
            _projection(_one(_field(call, "arguments")), scope, proven)


def local_calls(root: SgNode) -> set[SgNode]:
    proven: set[SgNode] = set()
    try:
        _local_data(root.named_children(), {}, proven, module=True)
        return proven
    except _Unproven:
        return set()


def _skip(node: SgNode, name: str) -> list[tuple[str, str]]:
    pending = [node]
    result: list[tuple[str, str]] = []
    while pending:
        test = _expression(pending.pop())
        if test.kind() == "binary_expression":
            op = _field(test, "operator").text()
            left, right = _field(test, "left"), _field(test, "right")
            if op == "||":
                pending.extend((right, left))
                continue
            _expect(op == "===" and left.text() == name and right.kind() == "string")
            result.append(("==", right.text()[1:-1]))
        else:
            method = _field(test, "function")
            op = _field(method, "property").text()
            _expect(op in ("startsWith", "endsWith"))
            args = _call(test, f"{name}.{op}")
            _expect(len(args) == 1 and args[0].kind() == "string")
            result.append((op, args[0].text()[1:-1]))
    return result


def _child(node: SgNode, scope: Scope, folder: str, name: str) -> None:
    args = _call(node, "join", scope)
    _expect(len(args) == 2 and args[0].text() == folder and args[1].text() == name)


def _read(node: SgNode, scope: Scope, digest: str) -> SgNode:
    update = _call(node, f"{digest}.update")
    _expect(len(update) == 1)
    args = _call(update[0], "readFileSync", scope)
    _expect(len(args) == 1 or len(args) == 2 and args[1].kind() == "string")
    return args[0]


def _entries(loop: SgNode, scope: Scope, reserved: set[str], folder: str, stack: str, digest: str, collected: str) -> Walk:
    item, listing, body = _each(loop)
    _expect(item not in reserved)
    args = _call(listing, "readdirSync", scope)
    _expect(len(args) in (1, 2) and args[0].text() == folder)
    typed = len(args) == 2
    if typed:
        option = _one(args[1])
        _expect(args[1].kind() == "object" and _field(option, "key").text() == "withFileTypes" and _field(option, "value").kind() == "true")
    name = f"{item}.name" if typed else item
    steps = deque(body.named_children() if body.kind() == "statement_block" else [body])
    excluded: list[tuple[str, str]] = []
    while steps and steps[0].kind() == "if_statement" and _expression(_field(steps[0], "consequence")).kind() == "continue_statement":
        check = steps.popleft()
        _expect(not check.field("alternative") and not _expression(_field(check, "consequence")).named_children())
        excluded.extend(_skip(_field(check, "condition"), name))
    info = item
    child = ""
    if steps and steps[0].kind() == "lexical_declaration":
        child, joined = _const(steps.popleft())
        _expect(child not in reserved and child != item)
        _child(joined, scope, folder, name)
    if not typed:
        _expect(bool(child) and len(steps) >= 2)
        info, stat = _const(steps.popleft())
        _expect(info not in reserved and info not in (item, child))
        _expect([p.text() for p in _call(stat, "lstatSync", scope)] == [child])
        link = steps.popleft()
        _expect(link.kind() == "if_statement" and not link.field("alternative") and not _call(_field(link, "condition"), f"{info}.isSymbolicLink"))
        stop = _expression(_field(link, "consequence"))
        _expect(stop.kind() == "throw_statement" and _one(stop).kind() == "string")
    _expect(len(steps) == 1 and steps[0].kind() == "if_statement")
    check = steps[0]
    recursive = bool(check.field("alternative"))
    if recursive:
        _expect(not _call(_field(check, "condition"), f"{info}.isDirectory"))
        push = _call(_field(check, "consequence"), f"{stack}.push")
        _expect(len(push) == 1)
        if child:
            _expect(push[0].text() == child)
        else:
            _child(push[0], scope, folder, name)
        check = _expression(_one(_field(check, "alternative")))
    _expect(check.kind() == "if_statement" and not check.field("alternative") and not _call(_field(check, "condition"), f"{info}.isFile"))
    action = _field(check, "consequence")
    if collected:
        _expect(bool(child) and [p.text() for p in _call(action, f"{collected}.push")] == [child])
    else:
        path = _read(action, scope, digest)
        if child:
            _expect(path.text() == child)
        else:
            _child(path, scope, folder, name)
    return Walk(recursive, tuple(excluded))


def recognize(body: SgNode, scope: Scope) -> tuple[set[str], Walk, set[SgNode]] | None:
    try:
        if body.find(kind="ternary_expression"):
            return None
        steps = deque(body.named_children())
        proven: set[SgNode] = set()
        reserved = set(scope.constants) | {key.partition(".")[0] for key in scope.functions} | {"process", "__dirname", "require", "URL"}
        digest = stack = collected = ""
        roots: set[str] = set()
        while steps and steps[0].kind() == "lexical_declaration":
            name, value = _const(steps[0])
            _expect(name not in reserved)
            if value.kind() == "array":
                seeds = value.named_children()
                if seeds:
                    _expect(not stack and all(part.kind() != "," for part in value.children()[1:-1:2]))
                    stack = name
                    for seed in seeds:
                        paths = scope.values(seed)
                        _expect(len(paths) == 1)
                        roots.update(paths)
                    _expect(len(roots) == len(seeds))
                else:
                    _expect(not collected and len(value.children()) == 2)
                    collected = name
            elif scope.hash_call(value):
                _expect(not digest and len(_call(value, "createHash", scope)) == 1)
                digest = name
                proven.add(value)
            elif len(scope.values(value)) == 1:
                scope.constants[name] = value
            else:
                break
            reserved.add(name)
            steps.popleft()
        _expect(bool(digest and stack and steps))
        repeat = steps[0].kind() == "while_statement"
        if repeat:
            loop = steps.popleft()
            _expect(_expression(_field(loop, "condition")).text() == f"{stack}.length")
            pair = _field(loop, "body").named_children()
        else:
            _expect(len(roots) == 1 and len(steps) >= 2)
            pair = [steps.popleft(), steps.popleft()]
        _expect(len(pair) == 2)
        folder, popped = _const(pair[0])
        _expect(folder not in reserved and not _call(popped, f"{stack}.pop"))
        proven.add(_expression(popped))
        walk = _entries(pair[1], scope, reserved | {folder}, folder, stack, digest, collected)
        proven.update(pair[1].find_all(kind="call_expression"))
        _expect(repeat or not walk.recursive)
        if collected:
            _expect(len(steps) == 2)
            consumption = steps.popleft()
            file, listing, action = _each(consumption)
            _expect(file not in reserved and not _call(listing, f"{collected}.sort"))
            _expect(_read(action, scope, digest).text() == file)
            proven.update(consumption.find_all(kind="call_expression"))
        _expect(len(steps) == 1 and steps[0].kind() == "return_statement")
        args = _call(_one(steps[0]), f"{digest}.digest")
        _expect(len(args) == 1 and args[0].kind() == "string")
        proven.add(_expression(_one(steps[0])))
        return roots, walk, proven
    except _Unproven:
        return None
