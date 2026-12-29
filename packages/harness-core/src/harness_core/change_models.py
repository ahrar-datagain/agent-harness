import ast
import json
import re
import tomllib
import zlib
from collections import defaultdict
from pathlib import Path
from typing import Any, NamedTuple, cast

from harness_core import live, neighbours_list, reach
from harness_core.neighbours import Row


class Example(NamedTuple):
    promise: str
    question: str
    given: str
    before: str
    now: str


def _model(program: str) -> tuple[str, ...]:
    tree = ast.parse(program)
    declared = [node for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id == "MODEL" and isinstance(node.ctx, ast.Store)]
    if len(declared) != 1:
        return ()
    for node in tree.body:
        match node:
            case ast.Assign(targets=[ast.Tuple(elts=[ast.Name(id="MODEL"), _])], value=ast.Tuple(elts=[files, _])):
                pass
            case ast.Assign(targets=[ast.Name(id="MODEL")], value=files):
                pass
            case _:
                continue
        if isinstance(files, ast.Tuple):
            names = tuple(x.value for x in files.elts if isinstance(x, ast.Constant) and isinstance(x.value, str))
            if len(names) == len(files.elts) and names in {
                ("Readers.lean",),
                ("YesToLive.tla", "Answers.cfg"),
                ("Promotion.tla", "Answers.tla", "Answers.cfg"),
                ("Pair.tla", "Pair.cfg"),
            }:
                return names
    return ()


def _answers(files: dict[str, str], names: tuple[str, ...]) -> list[Any]:
    mark, data = files["answers.txt"].split()
    source = "".join(files[name] for name in names).encode()
    if mark != f"{zlib.crc32(source):08x}":
        raise ValueError
    rows = neighbours_list.unpacked(bytes.fromhex(data))
    if not isinstance(rows, list) or not rows:
        raise ValueError
    return cast(list[Any], rows)


_PARTS = {"piece-1": "first part", "piece-2": "second part", "top-1": "dependent change"}
_STATE = {"open": "awaiting review", "no": "refused", "yes": "approved", "mended": "repaired"}
_QUESTIONS = {
    "What may go onto the main line?",
    "What comes off the main line?",
    "What is on the main line?",
    "How far does the next version go?",
    "When may all of it be sent?",
}


def _decision(model: str, row: list[Any]) -> tuple[str, str, str]:
    match model, row:
        case "YesToLive.tla", [str(q), parts, top, line, current, result] if q in _QUESTIONS:
            if not all(isinstance(x, list) for x in (parts, top, line, result)) or len(parts) > 2 or len(top) > 1:
                raise ValueError
            given = [f"{name} {_STATE[state]}" for name, state in zip(("First part", "second part"), parts)]
            if top:
                given.append(f"dependent change {_STATE[top[0]]}")
            for piece, number, action in line:
                if action == "on":
                    given.append(_PARTS[f"{piece}-{number}"] + " added")
                elif action == "off":
                    given.append(("dependent change" if piece == "top" else "piece") + " rolled back")
                else:
                    raise ValueError
            if current:
                given.append(f"Live through step {current}")
            if q.startswith("How far"):
                if result and (len(result) != 1 or type(result[0]) is not int):
                    raise ValueError
                answer = f"Through step {result[0]}" if result else "No new release"
            elif q.startswith("When"):
                if len(result) != 1 or result[0] not in ("at once", "once the no has ended", "never again"):
                    raise ValueError
                answer = result[0].capitalize()
            else:
                answer = " and ".join(sorted(_PARTS[x] for x in result)).capitalize() or "Nothing"
            return q, ", ".join(given) or "No hand-ins", answer
        case "Pair.tla", ["choose", str(shape), int(a), int(b), bool(yes_a), bool(yes_b), bool(used), bool(answer)]:
            approvals = ["Neither approved", "One approved", "Both approved"][yes_a + yes_b]
            landed = sum(x in (1, 3) for x in (a, b))
            return (
                "Can staging start?",
                f"{shape.capitalize()} hand-in, {landed} landed, {approvals.lower()}, {'used' if used else 'unused'}",
                "Yes" if answer else "No",
            )
        case "Pair.tla", ["observe", trial, _, step, bool(stage), bool(production), _]:
            targets = " and ".join(place for place, on in (("staging", stage), ("production", production)) if on)
            scenario = {"waiting": "Refused while waiting", "late": "Refused after promotion", "unrelated": "Unrelated changes"}[trial]
            return "Where is the pair running?", f"{scenario}, {step}", (targets or "neither").capitalize()
        case "Promotion.tla", ["back", history, int(answer)]:
            given = [
                " ".join(word for word, yes in zip(("proven", "safe", "refused"), entry, strict=True) if yes) or "unproven and unsafe" for entry in history
            ]
            return "Which release comes back?", " then ".join(given) or "No earlier release", f"Release {answer}" if answer else "None"
        case "Promotion.tla", ["predict", int(n), int(v), bool(matched), bool(authorized), int(count), _, bool(auto)]:
            context = f"{n} correct, version {v} {'matched' if matched else 'missed'}, {'authorized' if authorized else 'no authorization'}"
            return "Can releases go out automatically?", context, f"{'Yes' if auto else 'No'}, {count} correct"
        case "Promotion.tla", ["parts", int(commits), int(builds), bool(answer)]:
            return "Is the pair complete?", f"{commits} commits and {builds} builds", "Yes" if answer else "No"
        case "Promotion.tla", ["votes", int(base), int(version), str(no), bool(answer)]:
            return "Is the release refused?", f"From {base} to {version}, refusal for {no or 'neither'}", "Yes" if answer else "No"
        case "Promotion.tla", ["recover", bool(complete), bool(failed), str(report), str(action)]:
            return "What happens after a restart?", f"Report {report}, complete {complete}, failed {failed}", action.capitalize()
        case "Promotion.tla", ["send", checked, put, seen, age, healthy, report, current, approved, held, bool(answer)]:
            status = [
                name
                for name, ok in zip(
                    ("checks", "staging", "sighting", "health", "request", "approval"), (checked, put, seen, healthy, current, approved), strict=True
                )
                if not ok
            ]
            missing = "Missing " + ", ".join(status) if status else "All checks passed"
            return "Can production start?", f"{missing}, {age}s, report {report}, {'held' if held else 'no hold'}", "Yes" if answer else "No"
        case _:
            raise ValueError


def _cases(model: str, rows: list[Any]) -> dict[str, tuple[str, str, str]]:
    cases: dict[str, tuple[str, str, str]] = {}
    for i, row in enumerate(rows):
        if model == "Readers.lean":
            key = str(i)
            decision = {"false false": "No approval", "true false": "Approved for reporting only", "true true": "Approved for release"}[row]
            case = "What does the review allow?", f"Review history {i + 1}", decision
        else:
            end = -3 if row[0] in ("observe", "predict") else -1
            key = json.dumps(row[:end])
            case = _decision(model, row)
        if key in cases:
            raise ValueError
        cases[key] = case
    return cases


def _example(old: dict[str, str], new: dict[str, str], names: tuple[str, ...]) -> Example | None:
    promise = tomllib.loads(new["promise.toml"])["promise"]
    if not isinstance(promise, str) or not promise.strip() or not tomllib.loads(old["promise.toml"])["promise"]:
        return None
    before, now = (_cases(names[0], _answers(files, names)) for files in (old, new))
    if names[0] == "Readers.lean" and (old["program.py"] != new["program.py"] or len(before) != len(now)):
        return None
    changes = [
        Example(promise, q, given, before[k][2], result)
        for k, (q, given, result) in now.items()
        if k in before and before[k][:2] == (q, given) and before[k][2] != result
    ]
    return min(changes, key=lambda x: (len(x.given), x.given), default=None)


def match(root: Path, pages: dict[str, Row], commits: Row, owners: dict[str, str], versions: dict[str, tuple[str, float]], runs: dict[str, live.Run]) -> None:
    changed = defaultdict[tuple[str, str, str], set[str]](set)
    for commit, info in commits.items():
        if commit not in versions:
            continue
        version = versions[commit][0]
        for file in info.files:
            if found := re.fullmatch(r"(promises/[\w-]+)/(answers\.txt|[\w-]+\.(?:tla|lean|cfg))", file):
                changed[version, found[1], found[2]].add(owners.get(commit, ""))
    pairs: dict[tuple[str, str], live.Run] = {}
    for (version, folder, name), tips in changed.items():
        if name == "answers.txt" and len(tips) == 1 and (tip := next(iter(tips))) in pages and version in runs:
            pairs[tip, folder] = runs[version]
    if not pairs:
        return
    places = {(rev, folder) for (tip, folder), run in pairs.items() for rev in (run.old, run.new, tip)}

    def read(requests: set[str]) -> dict[str, str]:
        return {at: text for at, text in reach.texts(root, [(x, x) for x in sorted(requests)]) if "\ufffd" not in text}

    programs = read({f"{rev}:{folder}/program.py" for rev, folder in places})
    models: dict[str, tuple[str, ...]] = {}
    for at, program in programs.items():
        try:
            if names := _model(program):
                models[at.removesuffix("/program.py")] = names
        except SyntaxError, TypeError, ValueError, RecursionError:
            continue
    texts = read({f"{at}/{name}" for at, names in models.items() for name in (*names, "answers.txt", "promise.toml")})
    for (tip, folder), run in sorted(pairs.items()):
        locations = [f"{rev}:{folder}" for rev in (run.old, run.new, tip)]
        names = models.get(locations[0])
        if not names or any(models.get(at) != names for at in locations):
            continue
        if any(changed.get((run.new, folder, name), set()) - {tip} for name in names):
            continue
        try:
            old, new, hand = (
                {k: texts[f"{at}/{k}"] for k in (*names, "answers.txt", "promise.toml")} | {"program.py": programs[f"{at}/program.py"]} for at in locations
            )
            if all(old[k] == new[k] for k in names) or any(new[k] != hand[k] for k in (*names, "answers.txt", "promise.toml")):
                continue
            if example := _example(old, new, names):
                pages[tip].setdefault("models", []).append(example)
        except ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError, zlib.error:
            continue
