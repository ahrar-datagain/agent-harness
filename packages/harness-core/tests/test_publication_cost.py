"""CPU cost of each publication and Markdown regex at 1x and 4x input.

A linear scan costs about 4x, quadratic backtracking about 16x. The <10x
bound leaves room for allocator and cache effects. Pair repeated CPU samples
so time spent waiting for other processes cannot count as detector work.
"""

import ast
import inspect
import re
from collections.abc import Callable, Iterator
from statistics import median
from time import process_time_ns
from types import ModuleType
from typing import NamedTuple

import pytest

from harness_core import markdown, publication


class Run(NamedTuple):
    operation: str
    left: str
    unit: str
    right: str
    n: int = 1024


# Exercise the compiled patterns themselves, including the failure path after
# a long candidate. The record matcher receives the suffix after "At 06:19".
PUBLISH = {
    "_OFFSET": Run("sub", "UTC (", " ", "+25:60)"),
    "_TIME": Run("finditer", "06:19:00.", "1", "x"),
    "_CURRENT": Run("search", "", "it is ", "done 06:19.", 500),
    "_IT_IS": Run("finditer", "", "it is ", "done 06:19.", 500),
    "_DOT_LABEL": Run("search", "status", " ", "end"),
    "_SPOKEN": Run("search", "current time is sixteen forty", " ", "!"),
    "_EXAMPLE": Run("search", "sample", " header", " extra"),
    "_TOPIC": Run("search", "and status", " ", "x"),
    "_BY_CLOCK": Run("match", "", "!", "utc by my timer"),
    "_NONCURRENT": Run("search", "The row called line", " ", "contains 06:19.", 1500),
    "_AFTER": Run("match", " of ", "cpu ", "times"),
    "_PAST_EVENT": Run("search", "terminó a las", " ", "x"),
    "_ATTRIBUTION": Run("match", " UTC", " ", "segun x"),
    "_RECORD": Run("match", "", " ", "review candidates exist.", 1000),
    "_PATH": Run("sub", "", "a", "/x"),
    "_CLAUSE": Run("split", "", "...a;and ", "x"),
    "_CONTINUATION": Run("fullmatch", "", "and ", "never"),
    "_GENERATED": Run("search", "now 06:19:00 ", "a", " 2000----"),
    "_EVENT": Run("match", " [event ", "d", "]"),
    "_FRAME": Run(
        "fullmatch", "<!-- publication " + "a" * 32 + " UTC UTC ", "9", " --x\n"
    ),
}
MARKDOWN = {
    "_QUOTE": Run("match", "", ">   ", "x"),
    "_LIST": Run("match", "12.", " ", "x"),
    "_FENCE": Run("fullmatch", "", "~", "info"),
    "_RUN": Run("finditer", "", "\\```", "`"),
    "_ESCAPED": Run("sub", "", "\\!", "\\"),
    "_COMMENT": Run("finditer", "", "<!--", "<"),
    "_REF": Run("finditer", "[", "a", "][missing"),
    "_ANGLE": Run("match", "", " ", "<missing"),
    "_AUTO": Run("match", "<https:", "a", " "),
    "_TITLE": Run("fullmatch", ' "', "\\x", "x"),
    "_DEF": Run("finditer", "[", "a", "]x"),
    "_ENTITY": Run("sub", "&", "a", "!"),
}

# Short identifying fragments bind the inputs to inline expressions without
# pinning source line numbers. Reused expressions are timed at each site.
INLINE = {
    "{32}": ("a", "1", "x"),
    "{64}": ("b", "1", "x"),
    "UTC|GMT": ("", " ", "UZX"),
    "[ >": ("", "> ", "!"),
    "log|info": ("", "] ", "words"),
    r"\w+ed": ("] one ", "a", "x"),
    r"\bat": ("at", " ", "x"),
    "my|your": ("his", " ", "x"),
    "words|approval": ("", " ", "wordy"),
    "#{1,6}": ("###", " ", "x"),
    "=+|-+": ("", "-", "x"),
    r"[^\r\n]": ("", "xy\r\n", ""),
    r"\r?\n[ \t]*\r?\n": ("\n", " ", "x"),
}
type Pattern = re.Pattern[str] | re.Pattern[bytes]


def sites(
    module: ModuleType, named: dict[str, Run]
) -> Iterator[tuple[str, Pattern, Run]]:
    assert {
        k for k, v in vars(module).items() if isinstance(v, re.Pattern)
    } == named.keys()
    for name, run in named.items():
        yield name, getattr(module, name), run
    for node in ast.walk(ast.parse(inspect.getsource(module))):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        op = node.func.attr
        if ast.unparse(node.func.value) != "re" or op in {"compile", "escape"}:
            continue
        expr = ast.literal_eval(node.args[0])
        assert isinstance(expr, str)
        (shape,) = [v for k, v in INLINE.items() if k in expr]
        flags = node.args[3 if op == "sub" else 2 :]
        assert not node.keywords and [ast.unparse(f) for f in flags] in ([], ["re.I"])
        yield (
            f"{module.__name__}:{node.lineno}",
            re.compile(expr, re.I if flags else 0),
            Run(op, *shape),
        )


def prepare(pattern: Pattern, run: Run, scale: int) -> Callable[[], object]:
    text = run.left + run.unit * (run.n * scale) + run.right
    value = text.encode() if isinstance(pattern.pattern, bytes) else text
    method = getattr(pattern, run.operation)
    if run.operation == "finditer":
        return lambda: list(method(value))
    if run.operation == "sub":
        return lambda: method(" ", value)
    return lambda: method(value)


def cpu(call: Callable[[], object]) -> float:
    loops = 1
    while True:
        start = process_time_ns()
        for _ in range(loops):
            call()
        elapsed = process_time_ns() - start
        if elapsed >= 3_000_000:
            return elapsed / loops / 1000
        loops *= min(32, max(2, 4_000_000 // max(1, elapsed)))


@pytest.mark.parametrize(
    ("name", "pattern", "run"),
    [
        pytest.param(name, pattern, run, id=name)
        for module, named in [(publication, PUBLISH), (markdown, MARKDOWN)]
        for name, pattern, run in sites(module, named)
    ],
)
def test_regex_cpu(name: str, pattern: Pattern, run: Run) -> None:
    small = prepare(pattern, run, 1)
    large = prepare(pattern, run, 4)
    pairs = [(cpu(small), cpu(large)) for _ in range(5)]
    ratio = median(b / a for a, b in pairs)
    print(
        name,
        "us",
        round(median(a for a, _ in pairs), 3),
        round(median(b for _, b in pairs), 3),
        "ratio",
        round(ratio, 2),
    )
    assert ratio < 10, (name, pairs)


@pytest.mark.parametrize(
    ("text", "action"),
    [
        ("Example: it is it is 06:19.", "allow"),
        ("Example: now it is it is 06:19.", "allow"),
        ("Example: it is done, it is 06:19.", "hold"),
        ("Example: it is local time 06:19.", "hold"),
        ("The log recorded it is it is 06:19.", "hold"),
        ("The log recorded it is done 06:19.", "allow"),
        ("Line    :    06:19.", "allow"),
        ("Column    #    06:19.", "allow"),
        ("At 06:19 UTC   ,   the log recorded a timeout.", "allow"),
    ],
)
def test_preserve_cue_context(text: str, action: str) -> None:
    assert publication.check_author_time(text).action == action
