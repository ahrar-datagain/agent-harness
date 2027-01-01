from __future__ import annotations

from collections import ChainMap, deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from harness_core import ui_config_source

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


@dataclass(frozen=True)
class _Factory:
    arity: int
    result: str


type _Scope = ChainMap[str, str | _Factory]


@dataclass
class Proof:
    nodes: set[SgNode] = field(default_factory=set["SgNode"])
    builders: set[str] = field(default_factory=set[str])
    spreads: dict[SgNode, str] = field(default_factory=dict["SgNode", str])


def _bind(scope: _Scope, name: str, kind: str | _Factory) -> None:
    _expect(name not in scope and name not in ("Set", "Object", "JSON", "process", "require", "__dirname", "URL", "Number"))
    scope[name] = kind


def _parameters(fn: SgNode) -> list[SgNode]:
    if param := fn.field("parameter"):
        return [param]
    names: list[SgNode] = []
    for arg in _field(fn, "parameters").named_children():
        if arg.kind() == "required_parameter":
            _expect(not arg.field("value"))
            arg = _field(arg, "pattern")
        names.append(arg)
    return names


def _factory(fn: SgNode, scope: _Scope, proof: Proof, arity: int | None = None) -> _Factory:
    _expect(fn.kind() in ("arrow_function", "function_declaration") and fn.children()[0].kind() != "async")
    params = _parameters(fn)
    _expect(arity is None or len(params) == arity)
    nested = scope.new_child()
    for param in params:
        names = param.named_children() if arity == 1 and param.kind() == "array_pattern" else [param]
        for name in names:
            _expect(name.kind() == "identifier")
            _bind(nested, name.text(), "value")
    body = _field(fn, "body")
    if body.kind() == "statement_block":
        ret = _one(body)
        _expect(ret.kind() == "return_statement")
        body = _one(ret)
    return _Factory(len(params), _projection(body, nested, proof))


def _projection(node: SgNode, scope: _Scope, proof: Proof) -> str:
    node = _expression(node)
    kind = node.kind()
    if kind in ("string", "number", "true", "false", "null"):
        return "value"
    if kind in ("identifier", "shorthand_property_identifier"):
        value = scope.get(node.text())
        if not isinstance(value, str) or value in ("set", "function", "import", "argument"):
            raise _Unproven
        return value
    if kind == "member_expression":
        _expect(_field(node, "property").kind() == "property_identifier")
        _projection(_field(node, "object"), scope, proof)
        return "value"
    if kind == "subscript_expression":
        _expect(_field(node, "index").text() == "0" and _projection(_field(node, "object"), scope, proof) == "array")
        return "value"
    if kind == "unary_expression":
        _expect(_field(node, "operator").text() == "!")
        _projection(_field(node, "argument"), scope, proof)
        return "value"
    if kind == "binary_expression":
        _expect(_field(node, "operator").text() in ("??", "||", "!==", "===", "-"))
        _projection(_field(node, "left"), scope, proof)
        _projection(_field(node, "right"), scope, proof)
        return "value"
    if kind in ("object", "array"):
        for item in node.named_children():
            if kind == "object" and item.kind() != "shorthand_property_identifier":
                _expect(item.kind() == "pair" and _field(item, "key").kind() in ("property_identifier", "string"))
                item = _field(item, "value")
            if item.kind() == "spread_element":
                source = _one(item)
                if source.kind() == "new_expression":
                    _expect(_field(source, "constructor").text() == "Set")
                    proof.nodes.add(source)
                    source = _one(_field(source, "arguments"))
                _expect(_projection(source, scope, proof) == "array")
            else:
                _projection(item, scope, proof)
        return kind
    _expect(kind == "call_expression")
    result = _project_call(node, scope, proof)
    proof.nodes.add(node)
    return result


def _project_call(node: SgNode, scope: _Scope, proof: Proof) -> str:
    fn = _field(node, "function")
    args = _field(node, "arguments")
    _expect(args.kind() == "arguments")
    params = args.named_children()
    if fn.text() in ("Object.entries", "Object.keys", "Object.values", "Number"):
        _projection(_one(args), scope, proof)
        return "value" if fn.text() == "Number" else "array"
    if fn.kind() == "identifier":
        factory = scope.get(fn.text())
        if not isinstance(factory, _Factory) or len(params) != factory.arity:
            raise _Unproven
        for param in params:
            _projection(param, scope, proof)
        return factory.result
    method = _field(fn, "property").text()
    source = _projection(_field(fn, "object"), scope, proof)
    if method == "split":
        _expect(source == "value" and _one(args).kind() in ("string", "regex"))
        return "array"
    if method == "sort":
        _expect(source == "output")
        _factory(_one(args), scope, proof, 2)
        return "array"
    _expect(source == "array")
    if method == "slice":
        _expect(len(params) in (1, 2) and all(p.kind() == "number" for p in params))
    elif method == "join":
        _expect(_one(args).kind() == "string")
        return "value"
    else:
        _expect(method in ("map", "flatMap", "filter"))
        _factory(_one(args), scope, proof, 1)
    return "array"


def _updated_options(target: SgNode, value: SgNode) -> bool:
    parts = value.named_children()
    if value.kind() != "object" or len(parts) != 2 or parts[0].kind() != "spread_element":
        return False
    fallback = _expression(_one(parts[0]))
    option = parts[1]
    if fallback.kind() != "binary_expression" or option.kind() != "pair":
        return False
    right, key = _field(fallback, "right"), _field(option, "key")
    return (
        _field(fallback, "operator").text() == "??"
        and _field(fallback, "left").text() == target.text()
        and right.kind() == "object"
        and not right.named_children()
        and key.kind() == "property_identifier"
        and key.text() not in ("__proto__", "prototype", "constructor")
        and _field(option, "value").kind() in ("true", "false")
    )


def _write(node: SgNode, scope: _Scope, proof: Proof) -> None:
    target = _field(node, "left")
    _expect(target.kind() == "member_expression")
    direct = _field(target, "object")
    while target.kind() == "member_expression":
        name = _field(target, "property")
        _expect(name.kind() == "property_identifier" and name.text() not in ("__proto__", "prototype", "constructor"))
        target = _field(target, "object")
    _expect(target.kind() == "identifier")
    owner = scope.get(target.text())
    _expect(owner == "argument" or owner == "record" and target == direct)
    right = _field(node, "right")
    if owner == "argument":
        _expect(right.kind() in ("string", "number", "true", "false", "null", "array", "object"))
    if owner != "argument" or not _updated_options(_field(node, "left"), right):
        _projection(right, scope, proof)
    proof.nodes.add(node)


def _action(call: SgNode, scope: _Scope, proof: Proof, *, check: bool = False) -> None:
    _expect(call.kind() == "call_expression")
    fn = _field(call, "function")
    target, action = _field(fn, "object"), _field(fn, "property").text()
    actions = {"has": "set"} if check else {"add": "set", "push": "output"}
    _expect(target.kind() == "identifier" and action in actions and scope.get(target.text()) == actions[action])
    arg = _one(_field(call, "arguments"))
    if arg.kind() == "spread_element":
        source = _one(arg)
        method = _field(source, "function")
        _expect(action == "push" and method.kind() == "identifier" and source.kind() == "call_expression")
        if scope.get(method.text()) == "import":
            args = _field(source, "arguments")
            _expect(args.kind() == "arguments" and not args.named_children())
            proof.spreads[call] = method.text()
        else:
            _expect(_projection(source, scope, proof) == "array")
    else:
        _projection(arg, scope, proof)
    proof.nodes.add(call)


def _local_data(statements: list[SgNode], scope: _Scope, proof: Proof) -> str:
    result = ""
    for node in statements:
        if node.kind() in ("comment", "type_alias_declaration", "interface_declaration"):
            continue
        _expect(not result)
        if node.kind() == "lexical_declaration":
            name, value = _const(node)
            if value.kind() == "new_expression":
                _expect(_field(value, "constructor").text() == "Set" and not _field(value, "arguments").named_children())
                proof.nodes.add(value)
                _bind(scope, name, "set")
            elif value.kind() == "array" and not value.named_children():
                _bind(scope, name, "output")
            else:
                _expect(_expression(value).kind() != "identifier")
                kind = _projection(value, scope, proof)
                _bind(scope, name, "record" if value.kind() == "object" else kind)
        elif node.kind() == "for_in_statement":
            item, source, body = _each(node)
            _expect(_projection(source, scope, proof) == "array")
            local = scope.new_child()
            _bind(local, item, "value")
            _expect(not _local_data(body.named_children() if body.kind() == "statement_block" else [body], local, proof))
        elif node.kind() == "return_statement":
            result = _projection(_one(node), scope, proof)
        elif node.kind() == "if_statement":
            _expect(not node.field("alternative"))
            condition = _expression(_field(node, "condition"))
            body = _expression(_field(node, "consequence"))
            if body.kind() == "continue_statement":
                _action(condition, scope, proof, check=True)
            else:
                _expect(body.kind() == "assignment_expression")
                _projection(condition, scope, proof)
                _write(body, scope, proof)
        else:
            _expect(node.kind() == "expression_statement")
            call = _expression(node)
            if call.kind() == "assignment_expression":
                _write(call, scope, proof)
            else:
                _action(call, scope, proof)
    return result


def local_calls(root: SgNode) -> Proof:
    proof = Proof()
    scope: _Scope = ChainMap()
    try:
        for statement in root.named_children():
            exported = statement.kind() == "export_statement"
            node = _field(statement, "declaration") if exported else statement
            if node.kind() in ("comment", "type_alias_declaration", "interface_declaration"):
                continue
            if node.kind() == "function_declaration":
                name = _field(node, "name").text()
                if _parameters(node):
                    _expect(not exported)
                    _bind(scope, name, _factory(node, scope, proof))
                    continue
                _bind(scope, name, "function")
                result = _local_data(_field(node, "body").named_children(), scope.new_child(), proof)
                if exported and result in ("output", "array") and node.children()[0].kind() != "async" and statement.children()[1] == node:
                    proof.builders.add(name)
            else:
                name, value = _const(node)
                _expect(_expression(value).kind() != "identifier")
                _bind(scope, name, _factory(value, scope, proof) if value.kind() == "arrow_function" else _projection(value, scope, proof))
        return proof
    except _Unproven:
        return Proof()


def _returned_spreads(statement: SgNode, imports: set[str], proof: Proof) -> None:
    if statement.kind() != "return_statement" or (result := _one(statement)).kind() != "array":
        return
    for spread in result.named_children():
        if spread.kind() != "spread_element" or (call := _one(spread)).kind() != "call_expression":
            continue
        method = _field(call, "function")
        if method.kind() == "identifier" and method.text() in imports:
            proof.spreads[call] = method.text()


def config_methods(source: ui_config_source.Source, imports: set[str]) -> Proof:
    proof = Proof()
    imported: _Scope = ChainMap({name: "import" for name in imports})
    for statement in source.root.named_children():
        value = statement.field("value")
        if statement.kind() != "export_statement" or not value:
            continue
        if value.kind() == "identifier" and len(source.uses[value.text()]) != 2:
            continue
        value = source.value(value)
        if value.kind() != "object":
            continue
        for method in value.named_children():
            if method.kind() == "pair" and (arrow := method.field("value")) and arrow.kind() == "arrow_function" and arrow.children()[0].kind() != "async":
                method = arrow
            elif method.kind() != "method_definition":
                continue
            part = Proof()
            try:
                params = _parameters(method)
                body = _field(method, "body").named_children()
                scope = imported.new_child()
                if body:
                    _returned_spreads(body[-1], imports, proof)
                if params:
                    _expect(len(params) == 1 and params[0].kind() == "identifier" and bool(body))
                    name = params[0].text()
                    _bind(scope, name, "argument")
                    _expect(body[-1].kind() == "return_statement" and _one(body[-1]).text() == name)
                    for step in body[:-1]:
                        if step.kind() == "if_statement":
                            condition = _expression(_field(step, "condition"))
                            _expect(not step.field("alternative") and condition.kind() == "identifier" and condition.text() != name)
                            _expect(ui_config_source.setting(source.value(condition)))
                            step = _field(step, "consequence")
                        write = _expression(step)
                        _expect(write.kind() == "assignment_expression")
                        _write(write, scope, part)
                    proof.nodes.update(n for n in part.nodes if n.kind() == "assignment_expression")
                else:
                    _local_data(body, scope, part)
                    proof.nodes.update(part.spreads)
                    proof.spreads.update(part.spreads)
            except _Unproven:
                continue
    return proof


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
