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
    live,
    neighbours_list,
    older,
    paths,
    threads,
    ticket_facts,
    ticket_writer,
    who_hears,
)
from harness_core.neighbours import Row
from harness_core.threads import Address
from harness_core.walk_folder import Stop

KEY = "\tchanges"
_PAGE = re.compile(r"changes-([a-z0-9_]+)-\d{4}-\d\d/[a-z0-9-]+-([0-9a-f]{7})\.html")


def _page(address: str, base: str) -> re.Match[str] | None:
    return (
        _PAGE.fullmatch(address, len(base))
        if base and address.startswith(base)
        else None
    )


def link(known: Row, tip: str, project: str = "") -> str:
    address = known.get("urls", {}).get(tip[: board.SHORT], "")
    match = _page(address, known.get("base", ""))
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
    hidden = {
        c[: board.SHORT]
        for c, row in known.get("pages", {}).items()
        if row.get("hide_text")
    }
    return {
        tip: change_template.mask(names, {}, f"Before\n{row.before}\nNow\n{row.now}")
        for (_, _, tip), row in board.for_people(state, world).items()
        if tip in known["urls"]
        and tip not in hidden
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
    base: str,
    confirmed: Row | None = None,
    runs: list[live.Run] | None = None,
) -> tuple[Row, list[str]]:
    chosen, names = change_page.records(
        root,
        project,
        releases,
        since=since,
        previous=kept,
        confirmed=confirmed,
        observed=runs,
    )
    if not chosen:
        return {}, []
    pictures = change_pictures.pictures(
        root,
        {
            c: row
            for c, row in chosen.items()
            if not row["expired"] and not board.unnoticed(row["shown"].people)
        },
    )
    missing = [
        c
        for c, row in chosen.items()
        if row.get("missing") and not row["earlier"].get("url")
    ]
    for c in missing:
        del chosen[c]
    sites = change_page.make(project, chosen, names, pictures)
    published: Row = {}
    if len({c[:7] for c in chosen}) != len(chosen):
        raise Stop(
            "Two hand-ins share the start of their commit number. Check the page addresses."
        )
    for site, group in sites.items():
        # harness: allow-loop-io one send per monthly site in the ticket writer's 60 days
        for address in change_page.publish(config.state / "changes", site, group, base):
            if not (m := _page(address, base)) or m[1] != project.lower():
                raise Stop("The change page has an unexpected address.")
            published[m[2]] = address
    return {
        tip: dict(
            url=published.get(tip[:7], ""),
            omitted=row.get("omitted", ""),
            shown=neighbours_list.digest(row["shown"]),
            title=row.get("title", ""),
            writer=row["writer"],
            rows=row["earlier"].get("rows", False)
            if row["expired"]
            else bool(getattr(row["shown"], "rows", ())),
            words=row["words"],
            receipt=row.get("receipt", row["earlier"].get("receipt")),
            replaced=row.get("replaced"),
            hide_text=row.get("hide_text", False),
            at=row["at"],
            version=row["version"],
        )
        for tip, row in chosen.items()
        if tip[:7] in published or row.get("omitted") or row.get("withdrawn")
    }, missing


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
    base = change_page.workspace()
    kept = ticket_writer.kept(state, KEY, ticket_facts.RUNS)
    saved = kept.get(KEY, {})
    if not saved or saved.get("base", base) != base:
        ticket_writer.keeps(state, {KEY: {"since": now, "base": base}}, now)
        return
    since = max(saved["since"], now - ticket_facts.KEPT_S)
    homes = older.repositories(state)
    key_of, _ = project_views.project_keys(state, homes)
    confirmed = defaultdict[str, Row](dict)
    active = set[str]()
    for key, answer in kept.get(ticket_facts.RUNS, {}).items():
        repo, _, tip = key.partition(" ")
        if said := answer.get("said"):
            active.add(tip[: board.SHORT])
            confirmed[repo][tip] = said
    stamps: Row = dict(saved.get("stamps", {}))
    published: Row = {
        c: r for c, r in saved.get("pages", {}).items() if r["at"] >= since
    }
    policy = config.leak_denylist.stat().st_mtime_ns
    if saved.get("policy") != policy:
        published = {c: row | {"shown": ""} for c, row in published.items()}
    all_shown = board.for_people(state, world)
    digest = neighbours_list.digest(
        [
            sorted(
                (c, shown) for (_, _, c), shown in all_shown.items() if shown.people
            ),
            world.verdicts,
        ]
    )
    for repo, root in homes.items():
        source = state / "live" / repo[:16] / "runs.json"
        external = config.home / ".local/share" / f"{root.name}-live" / "state.json"
        releases = external if not source.exists() and external.is_file() else None
        if not (source.is_file() or releases) or not (project := key_of([repo])):
            continue
        try:
            runs = change_page.released(root, releases)
            stamp = [
                neighbours_list.digest([(r.new, r.seen_at) for r in runs]),
                digest,
                policy,
                project,
                neighbours_list.digest(confirmed[repo]),
            ]
            if stamps.get(repo) == stamp:
                continue
            sent, missing = _one(
                config,
                root,
                project,
                releases,
                {
                    c: row
                    for c, row in published.items()
                    if row.get("repo", repo) == repo
                },
                since,
                base,
                confirmed[repo],
                runs,
            )
            published.update({c: row | {"repo": repo} for c, row in sent.items()})
            if missing:
                raise Stop(f"Commit {missing[0][:12]} is missing from this checkout.")
        except (OSError, sqlite3.Error, *ticket_writer.BROKEN) as exc:
            reason = (
                " ".join(exc.lines) if isinstance(exc, Stop) else type(exc).__name__
            )
            who_hears.matter(
                state,
                "changes." + repo[:16],
                "PAGE",
                f"The page of a change could not go out. {reason}"[: desk.LETTERS],
                folder=root,
            )
            continue
        who_hears.matter(state, "changes." + repo[:16], "", "")
        stamps[repo] = stamp
    urls = {c: url for c, url in saved.get("urls", {}).items() if c in active}
    for c, row in published.items():
        urls[c[: board.SHORT]] = row["url"]
    found = {
        "base": base,
        "since": saved["since"],
        "pages": published,
        "policy": policy,
        "urls": {c: url for c, url in urls.items() if url},
        "stamps": stamps,
    }
    if found != saved:
        ticket_writer.keeps(state, {KEY: found}, now)
    lines = defaultdict[Address, dict[str, tuple[str, float]]](dict)
    for c, row in published.items():
        if not row.get("omitted") or not row.get("writer"):
            continue
        machine, thread = row["writer"]
        writer = machine, thread
        tip = c[: board.SHORT]
        reason = row["omitted"]
        if "pictures" in reason:
            reason = (
                "Hand in changed words with the new pair to redraw the page. " + reason
            )
        for to in (world.now(writer), who_hears.leads(world, writer)):
            if to:
                lines[to]["PAGE " + tip] = (f"{reason} See change {tip}.", row["at"])
    desk.tell_each(state, world, now, desk.NOTICED + "changes:", lines)


def before_tickets(config: paths.HarnessPaths, now: float) -> None:
    try:
        follow(config, now)
    except (OSError, sqlite3.Error, *ticket_writer.BROKEN) as exc:
        print(
            f"Could not publish change pages ({type(exc).__name__}). The tickets go on.",
            file=sys.stderr,
        )
