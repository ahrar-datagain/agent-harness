"""What travels with a machine's offer. Never exchange login names, commands or provider account details."""

import json
import os
import subprocess
import time
from collections import Counter
from collections.abc import Mapping
from contextlib import suppress
from typing import Any, cast

from harness_core import files, machine_sample, machine_table, neighbours, threads
from harness_core.errors import HarnessError
from harness_core.paths import HarnessPaths

type Row = dict[str, Any]


def _activity(raw: object) -> Row:
    found: Row = {}
    source = machine_table.fields(raw)
    for section in ("agents", "requested"):
        if isinstance(source.get(section), dict):
            counts = machine_table.fields(source[section])
            found[section] = {
                key: counts[key]
                for key in ("Claude", "Codex", "Gemini", "unknown")
                if type(counts.get(key)) is int and 0 <= counts[key] < (1 << 62)
            }
    for key in ("runs", "top"):
        if not isinstance(source.get(key), list):
            continue
        current: list[Row] = []
        for entry in cast(list[object], source[key]):
            row = machine_table.fields(entry)
            if not row:
                continue
            name = threads.one_line(row.get("name"), 80) or "untitled"
            age = machine_table.number(row.get("seconds"))
            current.append(
                {"name": name, **({"seconds": age} if age is not None else {})}
            )
        found[key] = current[:3] if key == "top" else current
    return found


def clean(offer: Mapping[str, Any]) -> Row:
    """Also used on the way out. Bad optional data never invalidates a placement offer."""
    own = machine_table.sample(offer.get("host"))
    result: Row = {}
    if own:
        result["host"] = own
        if activity := _activity(offer.get("activity")):
            result["activity"] = activity
    if helpers := machine_table.fields(offer.get("helpers")):
        from harness_core import machines

        result["helpers"] = {
            name: machine_table.sample(row)
            for name, row in helpers.items()
            if type(name) is str and machines.NAME.fullmatch(name)
        }
    return result


def shifted(offer: Row, shift: float) -> Row:
    def by(row: Row) -> Row:
        return row | {"at": row["at"] + shift} if row.get("at") else row

    if not shift:
        return offer
    result = offer
    if "host" in offer:
        result = result | {"host": by(offer["host"])}
    if "helpers" in offer:
        result = result | {"helpers": {n: by(r) for n, r in offer["helpers"].items()}}
    return result


def remember(config: HarnessPaths, views: Mapping[str, Row]) -> None:
    """Keep the last direct measurements of run-only machines, never the project or command."""
    from harness_core import machines

    with suppress(HarnessError, OSError):
        helpers = machines.only_helpers(config)
        measured = {
            name: row
            for name, view in views.items()
            if name in helpers and (row := machine_table.sample(view.get("host")))
        }
        if measured:
            folder = config.ensure_state_dir(config.state / "room")
            now = time.time()

            def combine(raw: files.JSON) -> files.JSON:
                old = machine_table.fields(raw)
                return {
                    name: newer
                    for name in helpers
                    if (
                        newer := max(
                            machine_table.sample(old.get(name)),
                            measured.get(name, {}),
                            key=lambda s: machine_table.reading_time(s.get("at"), now),
                        )
                    )
                }

            files.update_state(folder / "helpers.json", combine, timeout_s=1)


def sample_only(row: Mapping[str, Any]) -> Row:
    """Ask an inventory-only host for numbers. No checkout, receiver bundle, job or manager call. The time from an old helper is
    limited here once, before the sample can be kept and passed on."""
    from harness_core import machines

    there = machines.reach(row)
    ask = '"$HOME/.local/bin/harness" machines --sample'
    try:
        answer = subprocess.run(
            [*there.reach, there.shell or ask],
            input=ask.encode() if there.shell else b"",
            capture_output=True,
            timeout=10,
            check=True,
        )
        raw = machine_table.fields(json.loads(answer.stdout))
        if sample := machine_table.sample(raw):
            now = time.time()
            if "sent_at" not in raw:
                sample["at"] = machine_table.reading_time(sample["at"], now)
            view = {
                "host": sample,
                "obstacle": "observation_only",
                "sent_at": raw.get("sent_at"),
            }
            return machine_sample.received(view, now)
    except OSError, ValueError, subprocess.SubprocessError, RecursionError:
        return {"unreachable": "no host measurement"}
    return {"unreachable": "empty host measurement"}


def _helpers(config: HarnessPaths) -> Row:
    from harness_core import anywhere, machines

    with suppress(HarnessError, OSError, ValueError):
        known = machines.only_helpers(config)
        if not known:
            return {}
        last = machine_table.fields(
            files.read_state(config.state / "room" / "helpers.json")
        )
        result: Row = {}
        now = time.time()
        for name, dest in known.items():
            hint = anywhere.observed_host(config, machines.reach(dest))
            result[name] = max(
                (machine_table.sample(hint), machine_table.sample(last.get(name))),
                key=lambda row: machine_table.reading_time(row.get("at"), now),
            )
        return result
    return {}


def _fit(config: HarnessPaths, sample: Row, activity: Row) -> None:
    """A lead can read the list without a manager call. Active reservations need a direct view. The reading of the whole machine
    can't stand in for a run that has only some of its cores."""
    from harness_core import machine_fit, room, run_service

    if config.platform != "linux":
        return
    try:
        limits = room.ceiling(config)
    except HarnessError as error:
        if error.code == "room_not_set":
            machine_fit.attach(config, sample)
        return
    if activity.get("runs") != []:
        return
    cores = None
    if (
        not limits.only_on
        and sample.get("load") is not None
        and sample.get("disk_wait") is not None
        and sample.get("disk_free_gb") is not None
        and sample.get("cores") == len(os.sched_getaffinity(0))
    ):
        cores = max(0, min(limits.size.cores, limits.max_load - sample["load"]))
        if (
            sample["disk_wait"] > limits.disk_wait
            or sample["disk_free_gb"] * run_service.GIB < limits.keep_disk
            or limits.pause
            and not run_service.unheld(limits.pause)
        ):
            cores = 0
    machine_fit.attach(
        config,
        sample,
        promised=limits.keep_idle,
        reserved=limits.keep_memory,
        run_cores=cores,
        run_bytes=limits.size.memory,
    )


def local(config: HarnessPaths) -> Row:
    """One minute look with the existing offer, outside the listener's fast sampling pass."""
    from harness_core import machine_activity

    result: Row = {"helpers": _helpers(config)}
    with suppress(*neighbours.broken(), LookupError, TypeError, OverflowError):
        if sample := machine_sample.cached(config):
            result["host"] = sample
            result["activity"] = machine_activity.summary(config, time.time())
            _fit(config, sample, result["activity"])
    return clean(result)


def snapshots(
    config: HarnessPaths, now: float, *, private: bool = False
) -> dict[str, Row] | None:
    """Read the shared list locally. None means unavailable, {} means a successful empty read.

    Keep known machines without recent samples so the table can show them as away.
    An old offer counted starts as agents. Its graph still has the state of each thread, but can't say which provider it is
    with.
    An old ID of an environment can go on after a new installation under the same name, so the latest reading counts.
    Of a report that can't be read only that is said, never the words of the decoder or the report itself. A quiet machine keeps
    its own name, even if a helper saw the same boot.
    """
    from harness_core import migration_view, neighbours_list

    try:
        with neighbours.opened(config.state, 0.1) as db:
            if db is None:
                return None
            world = neighbours_list.placement(db)
            keys = ("refused", "here") if private else ("refused",)
            kept = migration_view.kept(db, *keys)
    except neighbours.broken():
        return None
    here = machine_table.fields(kept.get("here")).get("id")
    refused = machine_table.fields(kept.get("refused"))
    legacy = {
        machine: Counter[str]()
        for machine, offer in world.offers.items()
        if "agents" in (info := offer.get("activity", {})) and "requested" not in info
    }
    if legacy:
        for (machine, _), thread in world.people.items():
            if machine in legacy:
                legacy[machine][thread["state"]] += 1
    result: dict[str, Row] = {}
    latest: dict[str, tuple[float, float, float]] = {}
    for machine, (label, _, heard) in world.machines.items():
        if not label:
            continue
        offer = world.offers.get(machine, {})
        sample = offer.get("host", {})
        view: Row = {"host": sample, "t3": offer}
        at = machine_table.current_at(sample, now)
        rank = (
            at,
            machine_table.reading_time(heard, now),
            machine_table.reading_time(sample.get("at"), now),
        )
        if label in latest and rank <= latest[label]:
            continue
        latest[label] = rank
        if private and machine == here:
            view["here"] = True
        if at:
            activity = dict(offer.get("activity", {}))
            if machine in legacy:
                states = legacy[machine]
                combined = activity.pop("agents")
                if states or not combined:
                    running = states[threads.RUNNING]
                    requested = sum(states[k] for k in threads.REQUESTED)
                    activity["agents"] = {"unknown": running} if running else {}
                    activity["requested"] = {"unknown": requested} if requested else {}
            if private:
                from harness_core import machine_activity

                activity["providers"] = machine_activity.providers(offer, now)
            view["activity"] = activity
        elif machine in world.unread or neighbours_list.THREADS in machine_table.fields(
            refused.get(machine)
        ):
            view["report_unreadable"] = True
        result[label] = view
    direct = {v["host"].get("id") for v in result.values()} - {None}
    for offer in world.offers.values():
        for label, row in offer.get("helpers", {}).items():
            if row.get("id") in direct:
                continue
            if label not in result or (
                "t3" not in result[label]
                and machine_table.reading_time(row.get("at"), now)
                > machine_table.reading_time(result[label]["host"].get("at"), now)
            ):
                result[label] = {"host": row}
    return result


def details(
    config: HarnessPaths,
    views: Mapping[str, Row],
    now: float,
    *,
    warnings: list[str] | None = None,
) -> list[Row]:
    """Match private activity to direct answers by boot identity, never by login or address. The shared list says where T3 is
    signed in, and a direct answer can confirm that even for a machine that gets no runs from this checkout. It replaces only
    what the same manager has said. Another lead may know a helper that can't be reached from here. Its measurements say nothing
    about where this checkout may send something. One manager can answer under several names, and the ID of a run never leaves
    here."""
    from harness_core import machine_activity, machines

    remember(config, views)
    shared = snapshots(config, now, private=True)
    if shared is None:
        if warnings is not None:
            warnings.append(
                "Could not read the shared machine list. Only direct answers are shown. "
                "Helpers, agent counts and provider availability may be missing."
            )
        shared = {}
    known: dict[str, dict[str, Row]] = {}
    siblings: dict[str, list[Row]] = {}
    for label, view in shared.items():
        if view.get("report_unreadable") and warnings is not None:
            warnings.append(f"Could not read the shared report from {label}.")
        if "t3" not in view and "activity" not in view:
            continue
        direct_view = views.get(machines.HERE if view.get("here") else label, {})
        host = direct_view.get("host", {})
        direct_id = host.get("id") if machine_table.current_at(host, now) else None
        sample = view["host"]
        identity = sample.get("id") if machine_table.current_at(sample, now) else None
        if direct_id and direct_id != identity:
            known.setdefault(direct_id, {})[label] = {}
            if warnings is not None and not view.get("report_unreadable"):
                warnings.append(
                    f"{label} answered directly, but its shared counts are unavailable."
                )
        if not identity:
            continue
        same = direct_id == identity
        if not same:
            siblings.setdefault(identity, []).append(view)
        if view.get("activity"):
            activity = dict(view["activity"])
            if same and "runs" in direct_view:
                activity.pop("runs", None)
            known.setdefault(identity, {})[label] = activity
    all_views = dict(views)
    direct = {v.get("host", {}).get("id") for v in views.values()} - {None}
    for name, shared_view in shared.items():
        if shared_view["host"].get("id") in direct:
            continue
        if "t3" not in shared_view and name not in views:
            all_views[name] = {**shared_view, "obstacle": "observation_only"}
    table = machine_table.rows(all_views, now, siblings=siblings)
    for row in table:
        if row["state"] == "away":
            continue
        sources = [
            all_views[name]
            for name in row["aliases"]
            if machine_table.current_at(all_views[name].get("host", {}), now)
        ]
        identity = sources[0]["host"].get("id")
        detail = machine_table.activity(known.get(identity, {}))
        if any("runs" in source for source in sources):
            active = {
                item["run"]: item
                for source in sources
                for item in source.get("runs", [])
            }
            detail.setdefault("runs", []).extend(
                machine_activity.observed(config, list(active.values()))
            )
        if detail:
            row["activity"] = detail
    return table
