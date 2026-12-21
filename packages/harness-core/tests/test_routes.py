"""Compatibility and work bounds for backend caller lookups."""

import re
from collections.abc import Iterator
from itertools import product

import pytest

from harness_core import routes
from harness_core.routes import (
    _join_paths,  # pyright: ignore[reportPrivateUsage]
    _route_template_regex,  # pyright: ignore[reportPrivateUsage]
    _RouteIndex,  # pyright: ignore[reportPrivateUsage]
)


@pytest.mark.parametrize("size", [1, 1000, 10_000])
def test_shared_prefix_work(size: int, monkeypatch: pytest.MonkeyPatch) -> None:
    builds = calls = 0

    class CountedPattern:
        def __init__(self, path: str) -> None:
            nonlocal builds
            builds += 1
            self.pattern = _route_template_regex(path)

        def match(self, path: str) -> re.Match[str] | None:
            nonlocal calls
            calls += 1
            return self.pattern.match(path)

    monkeypatch.setattr(routes, "_route_template_regex", CountedPattern)
    paths = {f"/api/v1/res{i}/{{id}}/items": {"GET"} for i in range(size)}
    index = _RouteIndex(paths)
    assert builds == size
    for i in range(min(size, 1000)):
        assert index.match(f"/api/v1/res{i}/42/items") == (True, {"GET"})
    assert calls == min(size, 1000)
    calls = 0
    assert index.match(f"/api/v1/res{size}/42/items") == (False, set())
    assert calls == 0

    # A parameter in front, different names for the same shape, and a
    # literal star used to send every route through a global list.
    paths = {f"/{{org}}/v1/:id/res{i}/*": {"GET"} for i in range(size)}
    paths["/[team]/v1/{identifier}/res0/*"] = {"POST"}
    builds = calls = 0
    index = _RouteIndex(paths)
    assert builds == size
    assert index.match("/one/v1/42/res0/*") == (True, {"GET", "POST"})
    assert calls == 1
    assert index.match("/one/v1/42/res0/anything") == (False, set())
    assert calls == 1


def test_overlapping_templates_visit_only_compatible_nodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core.routes import _RouteNode  # pyright: ignore[reportPrivateUsage]

    depth = 7
    paths = {
        "/:root/" + "/".join(parts): {str(i)}
        for i, parts in enumerate(product(("x", "{id}", "other"), repeat=depth))
    }
    index = _RouteIndex(paths)
    children = _RouteNode.matching_children
    visited = {id(index.dynamic)}

    def counted(node: _RouteNode, segment: str, last: bool) -> Iterator[_RouteNode]:
        for child in children(node, segment, last):
            assert id(child) not in visited
            visited.add(id(child))
            yield child

    monkeypatch.setattr(_RouteNode, "matching_children", counted)
    matched, methods = index.match("/org" + "/x" * depth)
    assert matched and len(methods) == 2**depth
    # Root, the shared parameter, then two compatible choices at each level.
    assert len(visited) == 1 + sum(2**i for i in range(depth + 1))


def _original_match(paths: dict[str, set[str]], call: str) -> tuple[bool, set[str]]:
    """Reference the original exact, first-segment bucket and fallback rules."""
    norm = _join_paths(call)
    parts = tuple(filter(None, norm.split("/")))
    matched = False
    methods: set[str] = set()
    for path, verbs in paths.items():
        template = _join_paths(path)
        segments = tuple(filter(None, template.split("/")))
        dynamic = [
            s.startswith(":")
            or (s.startswith("{") and s.endswith("}"))
            or (s.startswith("[") and s.endswith("]"))
            or "*" in s
            for s in segments
        ]
        if not any(dynamic):
            if norm != template:
                continue
        else:
            fallback = dynamic[0] or "*" in template or "..." in template
            if not fallback and (
                len(segments) != len(parts) or segments[0] != parts[0]
            ):
                continue
            if not _route_template_regex(template).match(norm):
                continue
        matched = True
        methods.update(verbs)
    return matched, methods


def test_generated_routes_match_original_rules() -> None:
    paths: dict[str, set[str]] = {
        "/": set(),
        "/api/v1/Items/": {"GET", "PUT"},
        "api/v1/Items": {"PATCH"},
        "/api//literal": {"ALL"},
        "/api//{value}": {"POST"},
        "/{org}/v1/Items": {"DELETE"},
        "/api/v1/[...rest]": {"ANY"},
        "/empty/:id": set(),
        "/space/:id/ /": {"POST"},
        "/{org}/tail /": {"GET"},
        "/{org}/[id] /": {"PUT"},
    }
    for i, segments in enumerate(
        product(
            ("api", "{org}", "[scope]", ":team"),
            ("v1", "{version}", "v.1"),
            ("items", "[id]", ":x", "*", "x*y", "[...path]", "a+b"),
        )
    ):
        paths["/" + "/".join(segments)] = {f"M{i}"}
    index = _RouteIndex(paths)
    calls = [
        "",
        "/",
        "/empty/x",
        "/api//literal",
        "/api/literal",
        "/api//x",
        "/api/v1/x/y",
        "/space/x",
        "/space/x/\n/",
        "/org/tail\n/",
        "/org/tail/\n/",
    ]
    calls.extend(
        "/" + "/".join(parts)
        for parts in product(
            ("api", "API", "tenant", ""),
            ("v1", "v.1", "v2", ""),
            ("Items", "items/", "*", "x*y", "a+b", "42", "${id}", "x?", "#x", ""),
        )
    )
    for call in calls:
        expected = _original_match(paths, call)
        actual = index.match(call)
        assert actual == expected, call
        actual[1].clear()
        assert index.match(call) == expected
