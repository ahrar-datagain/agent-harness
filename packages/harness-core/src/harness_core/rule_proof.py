"""Whether a rule for code sees a mistake that happened: red before its repair, silent after it."""

import re
import time
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Final, NamedTuple

from harness_core import code_rules, older_git
from harness_core.code_rules import Hit

type Found = dict[str, list[Hit]]
MOST_WRONG: Final = 10
"""One wrong hit in so many is allowed."""
MOST_S: Final = 1.0
_ID: Final = re.compile(r"[a-z0-9][a-z0-9._-]*")
_HEAD: Final = "# Proven on "


class Refused(ValueError):
    """Why a rule isn't taken, in a sentence for whoever wrote it."""


class Proof(NamedTuple):
    id: str
    repair: str
    caught: list[str]
    today: dict[str, str]
    seconds: float


def _lines(found: Found) -> dict[str, str]:
    """Each hit under its place. The second one on a line is called `PATH:LINE#2`."""
    rows: dict[str, str] = {}
    many = Counter[str]()
    for path, hits in sorted(found.items()):
        for hit in sorted(hits, key=lambda hit: (hit.start, hit.end)):
            at = f"{path}:{hit.first}"
            many[at] += 1
            rows[at + f"#{many[at]}" * (many[at] > 1)] = " ".join(hit.text.split())[:140]  # fmt: skip
    return rows


def _read(rule: Path) -> list[dict[str, Any]]:
    import yaml

    try:
        return [one for one in yaml.safe_load_all(rule.read_text("utf-8")) if isinstance(one, dict)]  # fmt: skip
    except yaml.YAMLError as exc:
        raise Refused(f"{rule} is no YAML: {' '.join(str(exc).split())[:200]}") from exc


def _home(repo: Path, id_: str) -> Path:
    """The file that holds this rule already, which the better version replaces, or a new one."""
    its = [one for one in code_rules.rules(repo) if any(part.get("id") == id_ for part in _read(one))]  # fmt: skip
    if len(its) > 1 or its and its[0].parent == code_rules.RULES:
        raise Refused(f"{id_} is there already, in {' and '.join(map(str, its))}. Take another `id`, or leave one file of your own.")  # fmt: skip
    return its[0] if its else repo / code_rules.OWN / f"{id_}.yml"


def name(rule: Path) -> str:
    parts = _read(rule)
    ids = {str(part.get("id", "")) for part in parts}
    if len(ids) != 1 or not _ID.fullmatch(id_ := ids.pop()) or id_.startswith(code_rules.PART):  # fmt: skip
        raise Refused(
            "A file holds one rule under one `id` of small letters, digits, dots and"
            f" dashes, which doesn't begin with `{code_rules.PART}`."
        )
    if not all(str(part.get("note") or "").strip() for part in parts):
        raise Refused("Say in `note` what to do instead. Whoever meets the rule reads it.")  # fmt: skip
    return id_


def _versions(repo: Path, commit: str) -> dict[str, list[str | None]]:
    """The files that a repair changes, each before and after it. Nothing where there was none."""
    paths = older_git.files_of(repo, [commit]).get(commit, [])
    if not paths:
        raise Refused(f"{commit[:12]} changes no file itself. Name the commit that repairs.")  # fmt: skip
    revs = f"{commit}^", commit
    there = dict(older_git.blobs(repo, [(rev, path) for path in paths for rev in revs]))
    return {
        path: [
            body.decode(errors="replace").replace("\r\n", "\n") if (body := there.get((rev, path))) is not None else None
            for rev in revs
        ]
        for path in paths
    }  # fmt: skip


def _scan(texts: Mapping[str, str | None], rules: Sequence[Path]) -> tuple[Found, float]:  # fmt: skip
    with TemporaryDirectory(prefix="harness-rule-") as name_:
        top, its = Path(name_), {path: text for path, text in texts.items() if text is not None}  # fmt: skip
        for path, text in its.items():
            (top / path).parent.mkdir(parents=True, exist_ok=True)
            (top / path).write_text(text, "utf-8", newline="")
        began = time.perf_counter()
        return code_rules.scan(top, [*its], rules), time.perf_counter() - began


def _gone(before: Sequence[Hit], after: Sequence[Hit]) -> list[Hit]:
    left = Counter(hit.text for hit in after)
    gone: list[Hit] = []
    for hit in before:
        if left[hit.text]:
            left[hit.text] -= 1
        else:
            gone.append(hit)
    return gone


def judge(repo: Path, rule: Path, commit: str, places: Collection[str] = ()) -> Proof:  # fmt: skip
    """What a rule finds before and after a repair, and in today's code. `places` are the files that the register names."""
    id_ = name(rule)
    home = _home(repo, id_)
    files = _versions(repo, commit)
    old, new = ({path: two[side] for path, two in files.items()} for side in (0, 1))
    was, _ = _scan(old, [rule])
    now, _ = _scan(new, [rule])
    red = {
        path: list(code_rules.faults(hits, code_rules.change(old[path], new[path] or "")))
        for path, hits in now.items()
    }  # fmt: skip
    if still := _lines(red):
        raise Refused("\n".join(["It is still red on the repaired version:", *(f"  {at}  {text}" for at, text in still.items())]))  # fmt: skip
    caught = {path: _gone(hits, now.get(path, [])) for path, hits in was.items()}
    seen = {path for path, hits in caught.items() if hits}
    if not seen:
        raise Refused(f"It is silent on the version before {commit[:12]}, so it doesn't see this mistake.")  # fmt: skip
    if places and not any(older_git.named(said, [path]) for said in places for path in seen):  # fmt: skip
        raise Refused(f"It sees something that {commit[:12]} took away, but not in {', '.join(sorted(places))}, where the mistake was.")  # fmt: skip
    ours = [one for one in code_rules.rules(repo) if one != home]
    seconds = min(_scan(new, [*ours, rule])[1] for _ in range(2))
    if seconds > MOST_S:
        raise Refused(f"With it a check of these files takes {seconds:.1f} seconds, and {MOST_S:.0f} is the most.")  # fmt: skip
    today = _lines(code_rules.scan(repo, ["."], [rule]))
    return Proof(id_, commit, [*_lines(caught)], today, seconds)


def take(repo: Path, rule: Path, proof: Proof, looked: int, wrong: Collection[str], day: str) -> Path:  # fmt: skip
    """Put a proven rule where every check finds it. Somebody has to have looked at all its hits, and named the wrong ones."""
    many = len(proof.today)
    if looked != many:
        raise Refused(
            f"It has {many} hits in today's code, and you looked at {looked}."
        )
    if odd := sorted(set(wrong) - proof.today.keys()):
        raise Refused(f"It has no hit at {', '.join(odd)}.")
    bad, all_ = len(set(wrong)), len(proof.caught) + many
    if bad * MOST_WRONG > all_:
        raise Refused(f"{bad} of its {all_} hits are wrong, before the repair and today, and one in {MOST_WRONG} is the most. Make it narrower.")  # fmt: skip
    text = rule.read_text("utf-8")
    if text.startswith(_HEAD):
        text = text.partition("\n")[2]
    to = _home(repo, proof.id)
    to.parent.mkdir(parents=True, exist_ok=True)
    to.write_text(f"{_HEAD}{proof.repair[:12]}, {day}: {len(proof.caught)} hits before it, {many} in the code of that day, {bad} wrong.\n{text}", "utf-8")  # fmt: skip
    return to
