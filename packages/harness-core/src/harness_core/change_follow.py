"""Put new live hand-ins on their monthly site before the ticket writer reports them."""

import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

from harness_core import (
    board,
    change_page,
    change_pictures,
    change_template,
    desk,
    leak,
    neighbours_list,
    older,
    paths,
    threads,
    ticket_writer,
    who_hears,
)
from harness_core.neighbours import Row
from harness_core.threads import Address
from harness_core.walk_folder import Stop

KEY = "\tchanges"
_URL = re.compile(
    r"https://cloud-ahrar\.colophon\.fyi/changes-([a-z0-9_]+)-\d{4}-\d\d/[a-z0-9-]+-([0-9a-f]{7})\.html"
)


def link(known: Row, tip: str, project: str = "") -> str:
    address = known.get("urls", {}).get(tip[: board.SHORT], "")
    match = _URL.fullmatch(address)
    return (
        address
        if match
        and match[2] == tip[:7]
        and (not project or match[1] == project.lower())
        else ""
    )


def comparisons(state: Path, world: desk.World, known: Row) -> dict[str, str]:
    if not known.get("urls"):
        return {}
    names = change_page.machine_names({name for name, _ in world.told.values()})
    return {
        tip: change_template.mask(names, {}, f"Before\n{row.before}\nNow\n{row.now}")
        for (_, _, tip), row in board.for_people(state, world).items()
        if tip in known["urls"]
        and row.before
        and row.now
        and max(len(row.before.splitlines()), len(row.now.splitlines())) > 4
    }


def _one(
    config: paths.HarnessPaths,
    root: Path,
    project: str,
    releases: Path | None,
    kept: Row,
    since: float,
) -> Row:
    chosen, names = change_page.records(
        root, project, releases, since=since, previous=kept
    )
    if not chosen:
        return {}
    pictures = change_pictures.pictures(
        root, {c: row for c, row in chosen.items() if not row["pairs"]}
    )
    sites = change_page.make(project, chosen, names, pictures)
    published: Row = {}
    if len({c[:7] for c in chosen}) != len(chosen):
        raise Stop(
            "Two hand-ins share the start of their commit number. Check the page addresses."
        )
    for site, group in sites.items():
        # harness: allow-loop-io one send per monthly site, at most two in the 14 days of hand-ins
        for address in change_page.publish(config.state / "changes", site, group):
            if not (m := _URL.fullmatch(address)) or m[1] != project.lower():
                raise Stop("The change page has an unexpected address.")
            published[m[2]] = address
    return {
        tip: dict(
            url=published.get(tip[:7], ""),
            omitted=row.get("omitted", ""),
            shown="" if row.get("retry") else neighbours_list.digest(row["shown"]),
            at=row["at"],
        )
        for tip, row in chosen.items()
        if tip[:7] in published or row.get("omitted")
    }


def follow(config: paths.HarnessPaths, now: float) -> None:
    if "rows" not in board.Shown._fields:
        return
    from harness_core import project_views

    state = config.state
    world = desk.world(state, threads.machine())
    if not ticket_writer.writes(state, world):
        return
    names = leak.Denylist.load_optional(config.leak_denylist)
    if not names or not (names.literals() or names.regexes()):
        raise Stop(
            "This machine has no list of private names. No change page was sent."
        )
    saved = ticket_writer.kept(state, KEY).get(KEY, {})
    if not saved:
        ticket_writer.keeps(state, {KEY: {"since": now}}, now)
        return
    since = max(saved["since"], now - board.KEPT_S)
    homes = older.repositories(state)
    key_of, _ = project_views.project_keys(state, homes)
    stamps: Row = dict(saved.get("stamps", {}))
    published: Row = {
        c: r for c, r in saved.get("pages", {}).items() if r["at"] >= now - board.KEPT_S
    }
    all_shown = board.for_people(state, world)
    digest = neighbours_list.digest(
        sorted((c, shown) for (_, _, c), shown in all_shown.items() if shown.people)
    )
    for repo, root in homes.items():
        source = state / "live" / repo[:16] / "runs.json"
        external = config.home / ".local/share" / f"{root.name}-live" / "state.json"
        releases = None if source.exists() else external
        if not (source := releases or source).is_file() or not (
            project := key_of([repo])
        ):
            continue
        stamp = [source.stat().st_mtime_ns, digest, project]
        if stamps.get(repo) == stamp:
            continue
        try:
            sent = _one(config, root, project, releases, published, since)
        except (OSError, sqlite3.Error, *ticket_writer.BROKEN) as exc:
            who_hears.matter(
                state,
                "changes." + repo[:16],
                "PAGE",
                f"The page of a change could not go out ({type(exc).__name__}). It will be tried again.",
                folder=root,
            )
            continue
        published.update(sent)
        who_hears.matter(state, "changes." + repo[:16], "", "")
        if all(v["shown"] for v in sent.values()):
            stamps[repo] = stamp
    found = {
        "since": saved["since"],
        "pages": published,
        "urls": {c[: board.SHORT]: r["url"] for c, r in published.items() if r["url"]},
        "stamps": stamps,
    }
    if found != saved:
        ticket_writer.keeps(state, {KEY: found}, now)
    lines = defaultdict[Address, dict[str, tuple[str, float]]](dict)
    by_tip = {
        tip[: board.SHORT]: row for tip, row in published.items() if row.get("omitted")
    }
    for writer, _, tip in all_shown:
        if row := by_tip.get(tip):
            for to in (world.now(writer), who_hears.leads(world, writer)):
                if to:
                    lines[to]["PAGE " + tip] = (
                        f"{row['omitted']} Check what was shown for {tip} and give a safe example.",
                        row["at"],
                    )
    desk.tell_each(state, world, now, desk.NOTICED + "changes:", lines)


def before_tickets(config: paths.HarnessPaths, now: float) -> None:
    try:
        follow(config, now)
    except (OSError, sqlite3.Error, *ticket_writer.BROKEN) as exc:
        print(
            f"Could not publish change pages ({type(exc).__name__}). The tickets go on.",
            file=sys.stderr,
        )
