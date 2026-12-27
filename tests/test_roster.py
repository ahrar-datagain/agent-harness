"""A new decision always reads the current, instance-local T3 snapshot."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import harness_cli

type Row = dict[str, Any]
type Capture = pytest.CaptureFixture[str]


def stamp(hours: int = 0) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat()


def model(slug: str, key: str = "effort", *tiers: str, **fields: Any) -> Row:
    descriptor: Row = {
        "type": "select",
        "id": key,
        "options": [{"id": t} for t in tiers or ("low", "high", "max")],
    }
    if key == "new_control":
        descriptor["role"] = "reasoning"
    return {
        "slug": slug,
        "name": "OMITTED_METADATA",
        "capabilities": {"optionDescriptors": [descriptor] if key else []},
        **fields,
    }


def configure(home: Path, **instances: Row) -> None:
    providers = {
        key: {"driver": key, "enabled": False} for key in ("codex", "claudeAgent")
    }
    providers.update(instances)
    (home / "userdata").mkdir(parents=True, exist_ok=True)
    (home / "userdata/settings.json").write_text(
        json.dumps({"providerInstances": providers})
    )


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path))
    configure(tmp_path, north={"driver": "lab", "enabled": True})
    (tmp_path / "caches").mkdir()
    return tmp_path


def snapshot(home: Path, *models: Row, name: str = "north", **changes: Any) -> Path:
    data = {
        "driver": "lab",
        "instanceId": name,
        "enabled": True,
        "installed": True,
        "status": "ready",
        "checkedAt": stamp(),
        "models": models,
        **changes,
    }
    path = home / "caches" / f"{name}.json"
    temp = path.with_suffix(".new")
    temp.write_text(json.dumps(data))
    temp.replace(path)
    return path


def cli(cap: Capture, *args: str, rc: int = 0) -> Row:
    status = harness_cli.main(["roster", *args, "--json"])
    out, err = cap.readouterr()
    assert "OMITTED_METADATA" not in out + err
    assert status == rc, (out, err)
    assert not err
    return json.loads(out)


def test_history_and_advice_share_the_resolver_contract() -> None:
    from harness_core import catalog, roster_contract

    assert catalog.model_line("vendor/sky-2.1-fast") == "vendor/sky-fast"
    assert catalog.model_line("plain") == "plain"
    assert {
        "reasoningEffort",
        "thought_level",
        "reasoning_effort",
        "effort",
    } == catalog.EFFORT_IDS
    assert (
        "evaluate" in roster_contract.KINDS and "hard_change" in roster_contract.KINDS
    )
    assert "same_thread_continuity" in roster_contract.REASONS
    assert len(set(roster_contract.KINDS)) == len(roster_contract.KINDS)
    assert len(set(roster_contract.REASONS)) == len(roster_contract.REASONS)


@pytest.mark.parametrize(
    ("identifier", "accepted"),
    [
        ("a" * 64, True),
        ("a" * 65, False),
        ("a" * 64 + "/b", True),
        ("a" * 65 + "/b", False),
        ("a/" + "b" * 65, False),
        ("a" * 31 + "/" + "b" * 64, True),
        ("a" * 32 + "/" + "b" * 64, False),
        ("vendor/sky-2.1-fast", True),
        ("org/vendor/sky", False),
        ("src/example/package/file.py", False),
        pytest.param("x" * 5000, False, id="oversized"),
    ],
)
def test_model_identifier_boundaries(identifier: str, accepted: bool) -> None:
    from harness_core import catalog

    assert catalog.valid_selector("north", identifier) is accepted


@pytest.mark.parametrize("as_alias", [False, True])
def test_invalid_catalog_identifier_is_not_returned(
    home: Path, capsys: Capture, as_alias: bool
) -> None:
    invalid = "src/example/package/file.py"
    snapshot(home, model("sky", aliases=[invalid]) if as_alias else model(invalid))
    result = cli(capsys, "resolve", "north/sky", rc=1)
    assert result["code"] == "catalog_invalid" and result["target"] is None
    assert invalid not in json.dumps(result)


def test_next_invocation_uses_new_version_descriptor_and_ceiling(
    home: Path, capsys: Capture
) -> None:
    args = ("resolve", "north/sky-pro", "--effort", "max")
    old = model("sky-1.9-pro", "reasoningEffort")
    snapshot(home, old)
    before = cli(capsys, *args)
    assert before["target"] == {
        "providerInstanceId": "north",
        "model": "sky-1.9-pro",
        "options": {"reasoningEffort": "max"},
    }
    assert before["applied_effort"] == "max" and not before["warnings"]
    snapshot(home, old, model("sky-1.10-pro", "new_control", "high", "low"))
    after = cli(capsys, *args)
    assert after["target"] == {
        "providerInstanceId": "north",
        "model": "sky-1.10-pro",
        "options": {"new_control": "high"},
    }
    assert after["matched_via"] == "version"
    assert after["requested_effort"] == "max" and after["applied_effort"] == "high"
    assert after["warnings"] and 0 <= after["age_seconds"] < 60
    assert harness_cli.main(["roster", *args]) == 0
    text = capsys.readouterr().out
    assert all(
        x in text
        for x in ("north", "sky-1.10-pro", "max", "high", "new_control", "version")
    )
    snapshot(home, old)
    assert cli(capsys, *args)["target"] == before["target"]


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("default", "aqua-2-1"),
        ("aqua", "aqua-2-1"),
        ("blue", "aqua-2-1"),
        ("plain", "plain"),
        ("aqua-fast", "aqua-3-fast"),
        ("space/kite-k-pro", "space/kite-k2.3-pro"),
    ],
)
def test_lines_aliases_modifiers_and_provider_default(
    home: Path, capsys: Capture, line: str, expected: str
) -> None:
    snapshot(
        home,
        model("aqua-9", isLegacy=True),
        model("aqua-2.0"),
        model("plain", ""),
        model("aqua-2-1", aliases=["blue"], isDefault=True),
        model("aqua-3-fast"),
        model("space/kite-k2.3-pro"),
    )
    result = cli(capsys, "resolve", f"north/{line}")
    assert result["target"] == {"providerInstanceId": "north", "model": expected}
    if line in ("blue", "default"):
        assert result["matched_via"] == ("alias" if line == "blue" else "default")


@pytest.mark.parametrize(
    ("line", "models"),
    [
        ("lost", [model("renamed-2")]),
        ("sky", [model("sky-1", isLegacy=True)]),
        ("sky", [model("sky-2.0"), model("sky-2", isDefault=True)]),
        ("sky", [model("sky-2-1"), model("sky-2.1")]),
        ("sky", [model("sky-2"), model("sky")]),
        ("sky", [model("other", aliases=["sky"]), model("sky-1")]),
        ("blue", [model("one", aliases=["blue"]), model("two", aliases=["blue"])]),
        ("default", [model("one", isDefault=True), model("two", isDefault=True)]),
        ("default", [model("one")]),
        ("sky-1", [model("sky-2")]),
    ],
)
def test_no_guessing(home: Path, capsys: Capture, line: str, models: list[Row]) -> None:
    snapshot(home, *models)
    result = cli(capsys, "resolve", f"north/{line}", rc=1)
    assert (
        not result["ok"]
        and result["code"]
        and result["hint"]
        and not result.get("target")
    )
    for candidate in result["candidates"]:
        assert cli(capsys, "resolve", f"north/{candidate}")["ok"]
    if result["code"] == "line_ambiguous":
        assert set(result["conflicting_models"]) == {m["slug"] for m in models}


@pytest.mark.parametrize("selector", ["sky-2.1-pro", "sky-1-pro", "missing"])
def test_suggest_lines_instead_of_exact_ids(
    home: Path, capsys: Capture, selector: str
) -> None:
    snapshot(
        home,
        model("sky-1-pro", isLegacy=True),
        model("sky-2.1-pro", aliases=["blue"], isDefault=True),
        model("other-2"),
        model("plain"),
        model("retired-1", isLegacy=True),
        model("tied-1"),
        model("tied-1.0"),
    )
    result = cli(capsys, "resolve", f"north/{selector}", rc=1)
    assert result["target"] is None
    assert result["candidates"] == ["default", "other", "plain", "sky-pro"]
    if selector == "missing":
        assert result["code"] == "line_not_found"
    else:
        assert result["code"] == "version_id_not_line"
        assert result["model_line"] == "sky-pro"
        assert result["legacy"] is (selector == "sky-1-pro")
        assert result["current_model"] == "sky-2.1-pro"
        assert "north/sky-pro" in result["hint"]
        assert harness_cli.main(["roster", "resolve", f"north/{selector}"]) == 1
        text = capsys.readouterr().out
        assert "north/sky-pro" in text
        if result["legacy"]:
            assert "legacy" in text and "sky-2.1-pro" in text
    alias = cli(capsys, "resolve", "north/blue")
    assert alias["matched_via"] == "alias"
    assert alias["target"]["model"] == "sky-2.1-pro"


def test_no_current_member_does_not_invent_one(home: Path, capsys: Capture) -> None:
    snapshot(home, model("retired-1", isLegacy=True), model("active-2"))
    result = cli(capsys, "resolve", "north/retired-1", rc=1)
    assert result["model_line"] == "retired" and result["current_model"] is None
    assert result["candidates"] == ["active"] and "north/retired" not in result["hint"]


@pytest.mark.parametrize("sources", [1, 3])
def test_ten_simultaneous_starts_do_not_share_one_free_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sources: int
) -> None:
    """The three receivers have exactly one, three and six places. No network or real T3 start."""
    import threading
    import time
    from collections.abc import Callable
    from concurrent.futures import ThreadPoolExecutor

    from harness_core import (
        machines,
        neighbours,
        neighbours_list,
        paths,
        places,
        places_trip,
        threads,
    )

    def fixed(value: object) -> Callable[..., object]:
        def result(*_: object) -> object:
            return value

        return result

    now = time.time()
    names = ("one", "two", "three", "red", "blue", "green")
    configs = {m: paths.resolve({"HOME": str(tmp_path / m)}) for m in names}
    hosts = {m: (m, now - 60, now) for m in names}
    world = neighbours_list.World(hosts)
    limits: dict[str, Any] = {
        "providers": ["codex"],
        "read": {"codex": now},
        "capacity": {"codex": {"model": [[20, now + 600]]}},
    }
    for m, cores, busy in zip(
        names, (2, 2, 2, 2, 2, 3), (100, 100, 100, 80, 47, 25), strict=True
    ):
        world.offers[m] = {
            "cores": cores,
            "busy": busy,
            "memory": 30,
            "disk": 40,
            "links": names,
            "takes": True,
            "projects": [{"id": "project", "repos": ["repo"]}],
            **limits,
        }
        with neighbours.writing(configs[m].state) as db:
            neighbours_list.keep(db, now, here={"id": m})
            db.executemany(
                "INSERT INTO lines VALUES(?, 0, 0, '', '', ?)",
                [(other, other) for other in names if other != m],
            )

    def offers(_db: object) -> neighbours_list.World:
        return neighbours_list.World(hosts, offers=world.offers.copy())

    def transfer(
        _config: object, name: str, _way: object, asked: dict[str, Any], *_: object
    ) -> dict[str, str]:
        places.admit(
            configs[name],
            asked["target"],
            time.time(),
            reservation=asked["reservation"],
            expected=asked["destination"],
            allow_busy=asked["allow_busy"],
        )
        time.sleep(0.02)
        return {"home": str(tmp_path)}

    monkeypatch.setattr(neighbours_list, "placement", offers)
    monkeypatch.setattr(places, "_local_limits", fixed(limits))
    monkeypatch.setattr(
        threads,
        "about",
        fixed(("project", {"instanceId": "codex", "model": "model"})),
    )
    monkeypatch.setattr(
        threads, "for_work", fixed(([("project", str(tmp_path))], list[str]()))
    )
    monkeypatch.setattr(places_trip, "repositories", fixed({"repo": tmp_path}))
    monkeypatch.setattr(places_trip, "go", transfer)
    monkeypatch.setattr(machines, "load", fixed({m: {"ssh": m} for m in names}))
    monkeypatch.setattr(machines, "reach", fixed(None))
    barrier = threading.Barrier(10)

    def start(index: int, *, again: bool = False) -> str:
        call = {
            "environmentId": "auto",
            "message": "Open the list",
            "clientRequestId": str(index),
        }
        if not again:
            barrier.wait(5)
        payload = {"tool_name": "mcp__t3-code__t3_thread_launch", "tool_input": call}
        result = places.decide(
            configs[names[index % sources]], payload, "parent", time.time()
        )
        assert result and call["environmentId"] == "auto"
        inside = result["hookSpecificOutput"]
        if "updatedInput" not in inside:
            assert (
                "retry" in inside["additionalContext"].lower()
                or "choose another" in inside["additionalContext"]
            )
            return ""
        if index == 10:
            assert "busy processors" in inside["additionalContext"]
        return str(inside["updatedInput"]["environmentId"])

    with ThreadPoolExecutor(max_workers=10) as pool:
        result = list(pool.map(start, range(10)))
    assert sorted(result) == sorted(["red"] + ["blue"] * 3 + ["green"] * 6)
    assert start(0, again=True) == result[0]
    assert start(10, again=True) == "green"
    for m in names[3:]:
        with neighbours.opened(configs[m].state) as db:
            assert len(places.reservations(db, time.time())) == result.count(m) + (
                m == "green"
            )
            assert not places.reservations(db, time.time() + 61)


def test_the_peer_clock_changes_only_local_reading_times() -> None:
    from harness_core import neighbours_list

    offer: Row = {
        "read": {"north": 103, "south": 0},
        "used": {"north": {"week": [34, 400]}},
    }
    for shift in (-3, 2, -3):
        adjusted = neighbours_list._by_our_clock(offer, shift)  # pyright: ignore[reportPrivateUsage]
        assert adjusted["read"] == {"north": 103 + shift, "south": 0}
        assert offer["read"]["north"] == 103 and adjusted["used"]["north"]["week"] == [
            34,
            400,
        ]
    assert not neighbours_list._by_our_clock({}, 2)  # pyright: ignore[reportPrivateUsage]


def test_placement_and_resume_share_the_live_windows(home: Path) -> None:
    from harness_core import catalog, limits_read, places, roster_advice

    def offer(checked: str, windows: list[Row]) -> tuple[catalog.Catalog, Row]:
        snapshot(
            home,
            model("sky-1"),
            model("sky-2"),
            auth={"status": "ok"},
            usageLimits={"checkedAt": checked, "windows": windows},
        )
        cat = catalog.Catalog()
        return cat, {"providers": cat.ready(), **limits_read.said(cat, cat.ready())}

    fresh: Row = {"kind": "session", "usedPercent": 20, "resetsAt": stamp(-1)}
    scoped: Row = {"kind": "weekly", "modelIds": ["sky-2"], "usedPercent": 100}
    cat, said = offer(stamp(), [fresh, scoped])
    now = cat.now.timestamp()
    assert places.used(said, "north", "sky-1", now) == 20
    assert places.used(said, "north", "sky-2", now) == 100
    assert places.used(said, "north", "absent", now) is None
    assert roster_advice.has_room(cat, "north", "sky-1", 80, 0)
    assert not roster_advice.has_room(cat, "north", "sky-2", 80, 0)
    assert not roster_advice.has_room(cat, "north", "absent", 80, 0)
    assert not roster_advice.has_room(cat, "north", "sky-1", 80, now)
    for checked, windows in (
        (stamp(), []),
        (stamp(2), [fresh]),
        (stamp(), [dict(fresh, resetsAt=stamp(1))]),
    ):
        cat, said = offer(checked, windows)
        assert places.used(said, "north", "sky-1", cat.now.timestamp()) is None
        assert not roster_advice.has_room(cat, "north", "sky-1", 80, 0)


def test_usage_is_separate_and_instance_scoped(home: Path, capsys: Capture) -> None:
    configure(
        home,
        north={"driver": "lab"},
        south={"driver": "lab", "enabled": True},
        west={"driver": "lab", "enabled": True, "config": {"enabled": False}},
    )
    snapshot(
        home,
        model("sky-1"),
        usageLimits={
            "checkedAt": stamp(30),
            "windows": [
                {
                    "kind": "weekly",
                    "id": "primary",
                    "usedPercent": 45,
                    "label": "OMITTED_METADATA",
                }
            ],
        },
        message="OMITTED_METADATA",
    )
    snapshot(home, model("sky-1", "thought_level", "low", "high"), name="south")
    snapshot(home, model("sky-3"), name="west")
    (home / "caches/unrelated.json").write_text("{")
    roster = cli(capsys)
    north, south = roster["providers"]
    assert (
        north["providerInstanceId"] == "north"
        and south["providerInstanceId"] == "south"
    )
    assert north["usage"]["age_seconds"] >= 30 * 3600 and north["age_seconds"] < 60
    assert north["usage"]["windows"][0]["usedPercent"] == 45
    assert south["usage"] is None
    assert cli(capsys, "resolve", "west/sky", rc=1)["code"] == "provider_disabled"
    assert cli(capsys, "resolve", "south/sky", "--effort", "max")["target"][
        "options"
    ] == {"thought_level": "high"}
    assert harness_cli.main(["roster"]) == 0
    text = capsys.readouterr().out
    assert all(
        x in text
        for x in (
            "north",
            "south",
            "sky-1",
            "effort",
            "thought_level",
            "45%",
            "weekly",
            "low",
            "high",
            "max",
        )
    )
    assert "OMITTED_METADATA" not in text and "west" not in text


def test_stale_warns_for_inventory_and_resolve_without_hiding_clamp(
    home: Path, capsys: Capture
) -> None:
    snapshot(
        home,
        model("sky-1", "effort", "high", isDefault=True),
        model("reef-2"),
        checkedAt=stamp(25),
        usageLimits={"checkedAt": stamp(), "windows": []},
    )
    args = ("resolve", "north/default", "--effort", "max")
    result = cli(capsys, *args)
    assert result["target"] == {
        "providerInstanceId": "north",
        "model": "sky-1",
        "options": {"effort": "high"},
    }
    assert result["age_seconds"] >= 90000 and result["max_age_hours"] == 24
    assert not result["age_enforced"]
    stale, clamp = result["warnings"]
    assert all(
        word in stale for word in ("north", "25h", "stale", "Refresh provider status")
    )
    assert "max" in clamp and "high" in clamp
    listed = cli(capsys)["providers"][0]
    assert listed["warnings"] == [stale] and len(listed["lines"]) == 2
    for cmd in ([], list(args)):
        assert harness_cli.main(["roster", *cmd]) == 0
        text = capsys.readouterr().out
        assert text.count("Refresh provider status") == 1 and "sky-1" in text
    unresolved = cli(capsys, "resolve", "north/unknown", rc=1)
    assert unresolved["code"] == "line_not_found" and unresolved["warnings"] == [stale]
    snapshot(home, model("sky-2", isDefault=True))
    assert cli(capsys, "resolve", "north/default")["warnings"] == []


def test_explicit_age_limit_fails_even_when_equal_to_default(
    home: Path, capsys: Capture
) -> None:
    snapshot(
        home,
        model("sky-1"),
        checkedAt=stamp(25),
        usageLimits={"checkedAt": stamp(), "windows": []},
    )
    stale = cli(capsys, "resolve", "north/sky", "--max-age-hours", "24", rc=1)
    assert stale["age_enforced"]
    assert stale["code"] == "catalog_stale" and stale["age_seconds"] >= 90000
    assert stale["candidates"] == ["sky"] and stale["hint"] and not stale.get("target")
    assert harness_cli.main(["roster", "--max-age-hours", "24"]) == 1
    text = capsys.readouterr().out
    assert "sky" in text and "sky-1" not in text and "stale" in text and "24" in text
    assert cli(capsys, "--max-age-hours", "26")["ok"]
    assert cli(capsys, "resolve", "north/sky", "--max-age-hours", "26")["ok"]
    snapshot(home, model("sky-1"), checkedAt=stamp(2))
    assert (
        cli(capsys, "resolve", "north/sky", "--max-age-hours", "1", rc=1)["code"]
        == "catalog_stale"
    )
    assert not cli(capsys, "resolve", "north/sky")["warnings"]


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"enabled": False}, "provider_disabled"),
        ({"models": []}, "catalog_empty"),
        ({"models": [None]}, "catalog_invalid"),
    ],
)
def test_old_invalid_and_disabled_snapshots_stay_unusable(
    home: Path, capsys: Capture, changes: Row, code: str
) -> None:
    snapshot(home, model("sky-1"), checkedAt=stamp(50), **changes)
    refused = cli(capsys, "resolve", "north/sky", rc=1)
    assert refused["code"] == code and not refused.get("target")


@pytest.mark.parametrize(
    "changes",
    [
        {"instanceId": "elsewhere"},
        {"driver": "other"},
        {"enabled": False},
        {"installed": False},
        {"status": "error"},
        {"availability": "unavailable"},
        {"checkedAt": None},
        {"checkedAt": stamp(-3)},
        {"checkedAt": "yesterday"},
        {"models": []},
        {"models": {}},
        {"models": [model("sky-1"), {}]},
        {"models": [model("sky-1", isLegacy="false")]},
        {"models": [model("sky-1"), model("sky-1")]},
    ],
)
def test_invalid_snapshot_never_returns_a_target(
    home: Path, capsys: Capture, changes: Row
) -> None:
    snapshot(home, model("sky-1"), **changes)
    result = cli(capsys, "resolve", "north/sky", rc=1)
    assert result["hint"] and result["code"] and not result.get("target")


def test_partial_inventory_and_refill(home: Path, capsys: Capture) -> None:
    configure(home, north={"driver": "lab"}, south={"driver": "lab"})
    snapshot(home, model("sky-1"), name="south")
    assert cli(capsys, "resolve", "north/sky", rc=1)["code"] == "catalog_missing"
    path = home / "caches/north.json"
    path.write_text('{"OMITTED_METADATA":')
    result = cli(capsys, rc=1)
    assert not result["ok"] and len(result["providers"]) == 2
    assert cli(capsys, "resolve", "south/sky")["ok"]
    path.unlink()
    path.symlink_to(home / "caches/south.json")
    assert cli(capsys, "resolve", "north/sky", rc=1)["code"] == "catalog_unreadable"
    snapshot(home, model("sky-2"))
    assert cli(capsys)["ok"]


def test_no_t3_or_broken_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Capture
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("T3CODE_HOME", raising=False)
    assert cli(capsys, rc=1)["hint"]
    assert not (tmp_path / ".t3").exists()
    configure(tmp_path / ".t3", north={"driver": "lab"})
    (tmp_path / ".t3/userdata/settings.json").write_text("[")
    assert cli(capsys, "resolve", "north/sky", rc=1)["hint"]


@pytest.mark.parametrize(
    "args",
    [
        ["resolve", "../bad"],
        ["resolve", "north/"],
        ["resolve", "north/sky", "--max-age-hours", "0"],
        ["--max-age-hours", "-1"],
        ["--effort", "high"],
    ],
)
def test_usage_errors(args: list[str], home: Path) -> None:
    assert harness_cli.main(["roster", *args]) == 2


@pytest.mark.parametrize(
    ("key", "effort"),
    [("", "high"), ("effort", "medium"), ("effort", "typo"), ("mode", "max")],
)
def test_effort_is_never_silently_ignored(
    home: Path, capsys: Capture, key: str, effort: str
) -> None:
    snapshot(home, model("sky-1", key))
    result = cli(capsys, "resolve", "north/sky", "--effort", effort, rc=1)
    assert result["hint"] and not result.get("target")


@pytest.mark.parametrize("size", [1, 1000])
def test_one_snapshot_read_per_instance(
    home: Path, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    from harness_core import catalog, files

    # A skewed line and many unrelated lines must not cause another file read.
    snapshot(
        home,
        *(model(f"sky-{n}") for n in range(size)),
        *(model(f"cloud{n}") for n in range(size - 1)),
    )
    records: list[Path] = []
    read = files.read_bytes

    def counted(path: str | Path, **more: Any) -> bytes | None:
        records.append(Path(path))
        return read(path, **more)

    monkeypatch.setattr(files, "read_bytes", counted)
    one_call = catalog.Catalog(home=home)
    actual = one_call.resolve("north", "sky")
    assert actual["target"]["model"] == f"sky-{size - 1}"
    assert len(json.dumps(actual)) < 1000
    assert len(one_call.roster()["providers"][0]["lines"]) == size
    assert records == [
        home / "userdata/settings.json",
        home / "caches/north.json",
    ]


def test_snapshot_boundaries_and_same_instance_in_two_homes(home: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from harness_core.catalog import Catalog

    sibling = home / "sibling"
    configure(sibling, north={"driver": "lab"})
    (sibling / "caches").mkdir()
    now = datetime.now(UTC)
    for n, folder in enumerate((home, sibling)):
        snapshot(
            folder, model(f"sky-{n}"), checkedAt=(now - timedelta(hours=24)).isoformat()
        )

    def read(folder: Path) -> str:
        return Catalog(home=folder, now=now).resolve("north", "sky")["target"]["model"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(read, [home, sibling])) == ["sky-0", "sky-1"]
    assert Catalog(home=home, now=now, max_age_hours=24).resolve("north", "sky")["ok"]
    assert not Catalog(home=home, now=now).resolve("north", "sky")["warnings"]
    later = now + timedelta(microseconds=1)
    assert Catalog(home=home, now=later).resolve("north", "sky")["warnings"]
    assert (
        Catalog(home=home, now=later, max_age_hours=24).resolve("north", "sky")["code"]
        == "catalog_stale"
    )
    configure(home, north={"driver": "lab", "enabled": False})
    assert (
        Catalog(home=home, now=now).resolve("north", "sky")["code"]
        == "provider_disabled"
    )
    assert read(sibling) == "sky-1"


def test_invalid_usage_and_ambiguous_descriptor(home: Path, capsys: Capture) -> None:
    sky = model("sky-1")
    snapshot(
        home,
        sky,
        usageLimits={"checkedAt": stamp(), "windows": [{"usedPercent": True}]},
    )
    assert cli(capsys, rc=1)["providers"][0]["usage"]["code"] == "usage_invalid"
    assert cli(capsys, "resolve", "north/sky")["ok"]
    sky["capabilities"]["optionDescriptors"] += model("sky-1", "new_control")[
        "capabilities"
    ]["optionDescriptors"]
    snapshot(home, sky)
    assert (
        cli(capsys, "resolve", "north/sky", "--effort", "high", rc=1)["code"]
        == "catalog_invalid"
    )


def test_legacy_settings_are_not_unchecked_implicit_defaults(
    home: Path, capsys: Capture
) -> None:
    snapshot(home, model("sky-1"), name="codex", driver="codex")
    settings = home / "userdata/settings.json"
    settings.write_text(json.dumps({"providers": {"codex": {"enabled": False}}}))
    blocked = cli(capsys, "resolve", "codex/sky", rc=1)
    assert not blocked.get("target") and blocked["code"] == "settings_legacy"
    assert "Open T3 once" in blocked["hint"] and "migrat" in blocked["hint"]
    assert cli(capsys, rc=1)["code"] == "settings_legacy"
    settings.write_text("{}")
    assert cli(capsys, "resolve", "codex/sky")["ok"]


def test_unreadable_data_and_unsupported_shapes_are_value_free(
    home: Path, capsys: Capture
) -> None:
    path = snapshot(home, model("sky-1"))
    for data in (b"\x80", b"[" * 4000, b"null", b'{"OMITTED_METADATA":0}'):
        path.write_bytes(data)
        assert not cli(capsys, "resolve", "north/sky", rc=1).get("target")
    path.unlink()
    assert harness_cli.main(["roster", "resolve", "north/sky"]) == 1
    text = capsys.readouterr().out
    assert "catalog_missing" in text and "T3" in text and "candidates" in text


def test_help_discovers_roster_and_override(capsys: Capture) -> None:
    assert harness_cli.main(["--help"]) == 0
    assert "roster" in capsys.readouterr().out
    assert harness_cli.main(["roster", "--help"]) == 0
    help_text = capsys.readouterr().out
    assert "--max-age-hours" in help_text
    assert "Codex" in help_text and "demand" in help_text and "24" in help_text


@pytest.mark.parametrize(
    ("line", "older", "winner"),
    [
        ("claude-opus", "claude-opus-4-20250514", "claude-opus-4-6"),
        ("gpt", "gpt-5-20250807", "gpt-5.4"),
        ("claude-sonnet", "claude-sonnet-5-5-20260101", "claude-sonnet-5-5"),
        ("sky-pro", "sky-2-pro-2025-12-30", "sky-2-pro"),
        ("sky-pro", "sky-2-pro-2025-10-30", "sky-2-pro-20251101"),
        ("sky", "sky-1", "sky-2-2025-10-30"),
        ("sky", "sky-20250320", "sky"),
    ],
)
def test_snapshot_dates_never_promote_release_numbers(
    home: Path, line: str, older: str, winner: str
) -> None:
    from harness_core.catalog import Catalog

    for a, b in [(older, winner), (winner, older)]:
        snapshot(home, model(a), model(b))
        result = Catalog(home=home).resolve("north", line)
        assert result["ok"] and result["target"]["model"] == winner


def test_unique_current_line_alias_precedes_inference(
    home: Path, capsys: Capture
) -> None:
    snapshot(
        home,
        model("sky-1", aliases=["sky"], isLegacy=True),
        model("sky-2", aliases=["sky"]),
        model("sky-3", isDefault=True),
    )
    result = cli(capsys, "resolve", "north/sky")
    assert result["target"]["model"] == "sky-2" and result["matched_via"] == "alias"
    assert cli(capsys, "resolve", "north/default")["target"]["model"] == "sky-3"
    snapshot(home, model("sky-2", aliases=["sky"]), model("sky-3", aliases=["sky"]))
    assert cli(capsys, "resolve", "north/sky", rc=1)["code"] == "line_ambiguous"


@pytest.mark.parametrize(
    ("slug", "line"),
    [
        ("claude-3-5-sonnet-20241022", "claude-sonnet"),
        ("gpt-6-mini-2026-03-01", "gpt-mini"),
        ("gemini-2.5-pro-exp-03-25", "gemini-pro-exp"),
        ("lab/sky-2-1-fast-2026-01-15", "lab/sky-fast"),
        ("sky-2026-03-25", "sky"),
    ],
)
def test_dated_id_is_never_an_accepted_line(
    home: Path, capsys: Capture, slug: str, line: str
) -> None:
    snapshot(home, model(slug))
    result = cli(capsys, "resolve", "north/" + slug, rc=1)
    assert result["code"] == "version_id_not_line"
    assert result["model_line"] == line and result["candidates"] == [line]
    assert cli(capsys, "resolve", "north/" + line)["target"]["model"] == slug


def test_version_aliases_explain_line_but_never_become_pins(
    home: Path, capsys: Capture
) -> None:
    snapshot(
        home,
        model("sky-2.1", aliases=["sky-2", "blue"]),
        model("sky-1", aliases=["old-1-20250301"], isLegacy=True),
    )
    for alias in ("sky-2", "old-1-20250301"):
        result = cli(capsys, "resolve", "north/" + alias, rc=1)
        assert result["code"] == "version_id_not_line" and result["target"] is None
        assert result["model_line"] == "sky" and result["current_model"] == "sky-2.1"
        assert result["candidates"] == ["sky"] and alias in result["hint"]
    assert cli(capsys, "resolve", "north/blue")["target"]["model"] == "sky-2.1"


def test_retired_and_reserved_lines_are_informational(
    home: Path, capsys: Capture
) -> None:
    snapshot(home, model("sky-1"), model("retired-2", isLegacy=True), model("default"))
    provider = cli(capsys)["providers"][0]
    rows = {r["line"]: r for r in provider["lines"]}
    assert provider["ok"] and rows["sky"]["target"]["model"] == "sky-1"
    assert rows["retired"]["status"] == "retired" and rows["retired"]["target"] is None
    assert rows["default"]["status"] == "reserved" and rows["default"]["target"] is None
    assert harness_cli.main(["roster"]) == 0
    text = capsys.readouterr().out
    assert "retired" in text and "reserved" in text
    assert cli(capsys, "resolve", "north/default", rc=1)["code"] == "default_missing"
    assert cli(capsys, "resolve", "north/retired", rc=1)["code"] == "line_legacy"
    snapshot(home, model("default"), model("sky-2", isDefault=True))
    assert cli(capsys, "resolve", "north/default")["target"]["model"] == "sky-2"
    assert cli(capsys)["providers"][0]["lines"][0]["status"] == "reserved"


@pytest.mark.parametrize(
    ("unavailable", "expected"),
    [
        (False, False),
        (None, False),
        (True, True),
        ({"reason": "probeFailed", "message": "OMITTED_METADATA"}, True),
    ],
)
def test_optional_usage_values(
    home: Path, capsys: Capture, unavailable: object, expected: bool
) -> None:
    snapshot(
        home,
        model("sky-1"),
        usageLimits={
            "checkedAt": stamp(),
            "windows": [
                {"kind": "monthly", "id": None, "resetsAt": None, "usedPercent": 0}
            ],
            "unavailable": unavailable,
            "zeroSpendCap": None,
            "needsUsageAccess": None,
        },
    )
    usage = cli(capsys)["providers"][0]["usage"]
    assert usage["windows"] == [{"kind": "monthly", "usedPercent": 0}]
    assert not usage["needs_access"] and not usage["zero_spend_cap"]
    assert usage["unavailable"] is expected
    assert harness_cli.main(["roster"]) == 0
    text = capsys.readouterr().out
    assert "0% used" in text and ("usage probe unavailable" in text) is expected


@pytest.mark.parametrize(
    ("tiers", "requested", "applied"),
    [
        (("low", "high", "ultrathink"), "MAX", "high"),
        (("low", "high", "max", "persistent"), "HIGH", "high"),
        (("low", "High", "max", "ultra"), "high", "High"),
        (("low", "high", "ultrathink"), "ultrathink", "ultrathink"),
        (("high", "max", "persistent"), "persistent", "persistent"),
        (("high", "max", "ultra"), "ultra", "ultra"),
        (("low", "high", "max", "ultra"), "ultrathink", None),
        (("high", "ultrathink"), "persistent", None),
        (("low", "high", "max"), "ultra", None),
        (("low", "high", "max"), "persistent", None),
        (("low", "high"), "ultrathink", None),
        (("ultrathink",), "max", None),
        (("ultrathink",), "ULTRATHINK", None),
    ],
)
def test_shared_tiers_ignore_native_modes(
    home: Path,
    capsys: Capture,
    tiers: tuple[str, ...],
    requested: str,
    applied: str | None,
) -> None:
    snapshot(home, model("sky-1", "effort", *tiers))
    result = cli(
        capsys,
        "resolve",
        "north/sky",
        "--effort",
        requested,
        rc=1 if applied is None else 0,
    )
    if applied is None:
        assert result["code"] == "effort_unsupported" and result["target"] is None
        return
    assert result["target"]["options"] == {"effort": applied}
    assert (
        result["requested_effort"] == requested and result["applied_effort"] == applied
    )
    assert bool(result["warnings"]) == (applied.lower() != requested.lower())


def test_unknown_provider_lists_only_enabled_instances(
    home: Path, capsys: Capture
) -> None:
    configure(
        home,
        north={"driver": "lab"},
        west={"driver": "lab", "enabled": True},
        east={"driver": "lab", "config": {"enabled": False}},
    )
    result = cli(capsys, "resolve", "typo/sky", rc=1)
    assert result["code"] == "provider_unknown" and result["candidates"] == [
        "north",
        "west",
    ]
    assert harness_cli.main(["roster", "resolve", "typo/sky"]) == 1
    text = capsys.readouterr().out
    assert "north" in text and "west" in text and "east" not in text


def test_strict_age_failure_names_the_flag_and_refresh(
    home: Path, capsys: Capture
) -> None:
    snapshot(home, model("sky-1"), checkedAt=stamp(6))
    result = cli(capsys, "resolve", "north/sky", "--max-age-hours", "3", rc=1)
    assert (
        "--max-age-hours" in result["hint"]
        and "Refresh provider status" in result["hint"]
    )
