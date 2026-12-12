"""CPU cost of each publication and Markdown regex at 1x and 4x input.

A linear scan costs about 4x, quadratic backtracking about 16x. The <10x
bound leaves room for allocator and cache effects. Compare each size's
minimum CPU time so a slow sample on either side cannot skew a pair.
"""

import ast
import gc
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
    # Materializing matches can trigger collection of the whole pytest heap.
    # Settle it first and keep unrelated collection out of the CPU samples.
    enabled = gc.isenabled()
    gc.collect()
    gc.disable()
    try:
        pairs = [(cpu(small), cpu(large)) for _ in range(5)]
    finally:
        if enabled:
            gc.enable()

    short, long = zip(*pairs, strict=True)
    ratio = min(long) / min(short)
    print(
        name,
        "min_us",
        round(min(short), 3),
        round(min(long), 3),
        "ratio",
        round(ratio, 2),
        "median_us",
        round(median(short), 3),
        round(median(long), 3),
        "median_ratio",
        round(median(b / a for a, b in pairs), 2),
    )
    assert ratio < 10, (name, pairs)


def replay_cpu(
    monkeypatch: pytest.MonkeyPatch, pairs: list[tuple[float, float]]
) -> None:
    samples = iter(value for pair in pairs for value in pair)

    def sample(_: Callable[[], object]) -> float:
        return next(samples)

    monkeypatch.setitem(globals(), "cpu", sample)


def test_recorded_cpu_samples(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Replay a false hold on the linear backtick scan from a loaded suite."""
    pairs = [
        (555.7688333333334, 5586.705),
        (1168.6395, 19922.2995),
        (572.3598333333334, 3759.7595),
        (1371.929, 176960.441),
        (515.6033333333334, 2835.9725),
    ]
    assert median(b / a for a, b in pairs) > 10
    replay_cpu(monkeypatch, pairs)
    test_regex_cpu("_RUN", getattr(markdown, "_RUN"), MARKDOWN["_RUN"])
    assert "ratio 5.5" in capsys.readouterr().out


def test_independent_minima_at_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    # Pairing any large sample with a slow small sample would mask this failure.
    replay_cpu(monkeypatch, [(1, 14), (4, 10), (4, 13), (4, 12), (4, 11)])
    with pytest.raises(AssertionError, match="boundary"):
        test_regex_cpu("boundary", getattr(markdown, "_RUN"), MARKDOWN["_RUN"])


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("fail", [True, False])
def test_measurement_gc_state(
    monkeypatch: pytest.MonkeyPatch, enabled: bool, fail: bool
) -> None:
    original = gc.isenabled()
    try:
        (gc.enable if enabled else gc.disable)()
        before = gc.get_stats()[-1]["collections"]

        def sample(_: Callable[[], object]) -> float:
            assert not gc.isenabled()
            assert gc.get_stats()[-1]["collections"] > before
            if fail:
                raise RuntimeError("interrupted sample")
            return 1.0

        monkeypatch.setitem(globals(), "cpu", sample)
        if fail:
            with pytest.raises(RuntimeError, match="interrupted sample"):
                test_regex_cpu("_RUN", getattr(markdown, "_RUN"), MARKDOWN["_RUN"])
        else:
            test_regex_cpu("_RUN", getattr(markdown, "_RUN"), MARKDOWN["_RUN"])
        assert gc.isenabled() == enabled
    finally:
        (gc.enable if original else gc.disable)()


def test_reject_quadratic_cpu() -> None:
    # With no comma, every split of the padding retries the failing tail.
    with pytest.raises(AssertionError, match="quadratic"):
        test_regex_cpu(
            "quadratic", re.compile(r"\s*,?\s*end"), Run("match", "", " ", "!", 512)
        )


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
