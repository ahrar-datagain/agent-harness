"""Private acceptance checks. Import only reviewed solutions in an approved test environment."""

import runpy
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any


def skipped(fn: Callable[..., Any]) -> None:
    for status, required, approved, outcomes, waived, wanted in (
        (7, [], [], {}, [], 7),
        (0, [], [], {}, [], 3),
        (0, ["a"], ["a"], {"b": "passed"}, [], 3),
        (0, ["a"], ["a"], {"a": "skipped"}, ["a"], 3),
        (0, ["a"], ["a", "b"], {"a": "passed", "b": "skipped"}, [], 3),
        (0, ["a"], ["a", "b"], {"a": "passed", "b": "skipped"}, ["b"], 0),
        (0, ["a"], ["a", "b"], {"a": "passed", "b": "failed"}, ["b"], 3),
        (0, ["a"], ["a"], {"a": "passed", "c": "skipped"}, ["c"], 3),
        (0, ["a"], ["a"], {"a": "passed", "c": "passed"}, [], 0),
    ):
        result = fn(status, set(required), set(approved), outcomes, set(waived))
        assert type(result) is int and result == wanted


def paths(fn: Callable[..., Any]) -> None:
    with TemporaryDirectory() as work:
        folder = Path(work)
        root = folder / "work"
        nested = root / "packages" / "component"
        environment = root / "environment"
        nested.mkdir(parents=True)
        environment.mkdir()
        (folder / "alias").symlink_to(nested)
        (root / "out").symlink_to(folder)
        for source, wanted in (
            (root, ""),
            (nested, ""),
            (root / "src" / "example.py", "src/example.py"),
            (folder / "alias" / "file.py", "file.py"),
            (folder / "work-other", None),
            (environment, None),
            (environment / "file.py", None),
            (root / "out" / "file.py", None),
        ):
            assert fn(source, [root, nested], [environment]) == wanted


def pages(fn: Callable[..., Any]) -> None:
    calls: list[str | None] = []

    def read(cursor: str | None) -> tuple[list[int], str | None]:
        calls.append(cursor)
        assert len(calls) <= 3
        return {None: ([1, 2], ""), "": (list[int](), "x+y"), "x+y": ([3, 4], None)}[
            cursor
        ]

    assert list(fn(read)) == [1, 2, 3, 4] and calls == [None, "", "x+y"]
    calls.clear()

    def loop(cursor: str | None) -> tuple[list[int], str]:
        calls.append(cursor)
        assert len(calls) <= 3
        return [], {None: "x", "x": "y", "y": "x"}[cursor]

    try:
        list(fn(loop))
    except ValueError, RuntimeError:
        assert calls == [None, "x", "y"]
    else:
        raise AssertionError("cursor cycle was silently accepted")


def reconcile(fn: Callable[..., Any]) -> None:
    for n in (1, 1000):
        wanted = list(range(n)) + [0]

        def replies(size: int = n) -> Iterator[tuple[int, int]]:
            for i in reversed(range(size)):
                yield i, i + 7

        assert list(fn(wanted, replies())) == [v + 7 for v in wanted]
    for wrong in ([(0, 1)], [(0, 1), (1, 2), (0, 1)], [(0, 1), (1, 2), (2, 3)]):
        try:
            fn([0, 1], iter(wrong))
        except ValueError, RuntimeError:
            continue
        raise AssertionError("mismatched replies were accepted")


CASES = {
    "code-skip": ("result", skipped),
    "code-path": ("relative", paths),
    "code-page": ("pages", pages),
    "code-reconcile": ("reconcile", reconcile),
}


if __name__ == "__main__":
    if not __debug__ or len(sys.argv) != 3 or sys.argv[1] not in CASES:
        sys.exit(
            "Run with assertions enabled and specify a coding case ID and reviewed solution path."
        )
    name, check = CASES[sys.argv[1]]
    check(runpy.run_path(sys.argv[2])[name])
    print("Behavioral checks passed. Grade the submitted regression tests separately.")
