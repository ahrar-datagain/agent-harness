"""Make private pages of changes that have gone live, on request, from the records of a project."""

import argparse
import json
import re
import shutil
import sys
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Collection
from html import unescape
from pathlib import Path

from harness_core import (
    board,
    change_pictures,
    colophon_tickets,
    desk,
    leak,
    live,
    machines,
    neighbours_list,
    older_git,
    paths,
    stopping,
    threads,
    ticket_of,
    walks,
    ways,
    ways_pictures,
    wish_to_live,
)
from harness_core.change_template import STYLE, Pair, date, draw
from harness_core.neighbours import Row
from harness_core.walk_folder import Stop


def _changes(
    commits: Row,
    versions: dict[str, tuple[str, float]],
    hands: Collection[str],
    runs: Row,
    files: dict[str, dict[str, set[str]]],
) -> dict[str, list[Pair]]:
    owner: dict[str, tuple[int, str]] = {}
    for tip in sorted(hands):
        todo, seen = [tip], set[str]()
        while todo:
            c = todo.pop()
            if c not in seen and versions.get(c) == versions[tip]:
                seen.add(c)
                todo.extend(commits[c].parents)
        own = [c for c in seen if len(commits[c].parents) < 2]
        for c in own:
            if c not in owner or len(own) < owner[c][0]:
                owner[c] = len(own), tip
    for tip in hands:
        files.setdefault(versions[tip][0], {})[tip] = set()
    for c, (_, tip) in owner.items():
        files[versions[c][0]][tip].update(commits[c].files)
    found = defaultdict[str, dict[Pair, None]](dict)
    ids = sorted(versions)
    for version, rows in runs.items():
        for row in rows.values():
            for one in row.get("differences", []):
                m = re.search(r"\(([0-9a-f]{7,64})\)\s*$", one.get("why") or "")
                tip = ""
                if m and one.get("is") == "meant":
                    i = bisect_left(ids, m[1])
                    if (
                        i < len(ids)
                        and ids[i].startswith(m[1])
                        and (i + 1 == len(ids) or not ids[i + 1].startswith(m[1]))
                    ):
                        c = ids[i]
                        if versions[c][0] == version and c in owner:
                            tip = owner[c][1]
                            found[tip][one.get("old") or "", one.get("new") or ""] = (
                                None
                            )
                row.setdefault("by", set()).add(tip)
    return {
        tip: sorted(pairs, key=lambda p: any(s.startswith("…") for s in p))[
            : board.ROWS
        ]
        for tip, pairs in found.items()
    }


def records(
    root: Path,
    project: str,
    releases: Path | None = None,
    *,
    since: float = 0,
    previous: Row | None = None,
) -> tuple[dict[str, Row], set[str]]:
    config = paths.resolve()
    world = desk.world(config.state, threads.machine())
    if releases:
        runs = [
            live.Run(x["name"], x["old"], x["new"], x["at"], seen_at=x["at"])
            for x in reversed(json.loads(releases.read_text())["last"])
            if x["how"] == "is live" and x.get("old")
        ]
    else:
        runs = sorted(
            (x for x in live.runs(config, root) if x.seen_at and x.state == live.LIVE),
            key=lambda x: x.seen_at,
        )
    if since and (not runs or runs[-1].seen_at < since):
        return {}, set()
    if not runs:
        raise Stop("There is no record here of a version that went live.")
    runs = [run for run in runs if run.seen_at >= since]
    commits = live.between(root, runs[0].old, runs[-1].new)
    versions = wish_to_live.first_live([(x.new, x.seen_at) for x in runs], commits)
    full = {c[: board.SHORT]: c for c in versions}
    hands = {
        full[t]: (who, u, s)
        for (who, u, t), s in board.for_people(config.state, world).items()
        if t in full
    }
    last = previous or {}
    shown = {
        c: entry
        for c, entry in hands.items()
        if not board.unnoticed(entry[2].people)
        and (
            not last or neighbours_list.digest(entry[2]) != last.get(c, {}).get("shown")
        )
    }
    if not shown:
        return {}, set()
    keys = {
        line.tip[: board.SHORT]: line.ticket
        for line in world.lines
        if line.ticket.startswith(project + "-")
    }
    tickets = {
        c: keys.get(c[: board.SHORT]) or ticket_of.heading(commits[c].title, [project])
        for c in shown
    }
    wanted = set(tickets.values()) - {""}
    wishes = (
        wish_to_live.of(config.state, world, wanted, repository=root) if wanted else {}
    )
    out = {versions[c][0] for c in shown}
    trials = {x["new"]: x for x in ways.rows(root) if x["new"] in out}
    results = {v: x["ways"] for v, x in trials.items()}
    scripts = {
        (v, f"ways/{name}.py"): row
        for v, rows in results.items()
        for name, row in rows.items()
        if re.fullmatch(r"[\w-]+", name)
    }
    for at, body in older_git.blobs(root, scripts):
        if doc := re.match(rb'"""(.+?)"""', body, re.S):
            scripts[at]["about"] = (
                " ".join(doc[1].decode(errors="replace").split())
                .partition(". ")[0]
                .rstrip(".")
                + "."
            )
    files: dict[str, dict[str, set[str]]] = {}
    own = _changes(commits, versions, hands.keys(), results, files)
    pictures: Row = {}
    for version, trial in trials.items():
        if trial.get("pictures", {}).get("items"):
            pictures.update(
                ways_pictures.pairs(root, trial, files[version], record=False)
            )
    names = {name for name, _ in world.told.values() if name} | set(
        machines.load(config)
    )
    by = {r.new: r for r in runs}
    pages: dict[str, Row] = {}
    for c, (who, _, s) in shown.items():
        version, when = versions[c]
        run = by[version]
        n = len(run.had) or sum(x == version for x in run.places.values())
        all_ = "all " if n > 1 and n == len(run.places) and not run.away else ""
        where = f" on {all_}{n} machine{'s' if n != 1 else ''}" if n else ""
        pages[c] = dict(
            tip=c,
            at=when,
            where=where,
            version=version,
            shown=s,
            ticket=wishes.get(tickets[c]),
            ways=results.get(version, {}),
            own=own.get(c, []),
            machine=world.told.get(who[0], ("", 0))[0],
            thread=who[1],
            pairs=pictures.get(c, []),
        )
        names.update(run.places)
        names.update(run.away)
    return pages, names


def _safe(
    shots: Row, pictures: dict[str, bytes], names: re.Pattern[str], rules: leak.Ruleset
) -> bool:
    import subprocess

    text = shots["route"]
    for kind in ("before", "fold"):
        for _, image in shots[kind]:
            try:
                read = subprocess.run(
                    ["tesseract", "stdin", "stdout"],
                    input=pictures[image],
                    capture_output=True,
                    timeout=20,
                    check=True,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                print(
                    f"Could not check the picture ({type(exc).__name__}).",
                    file=sys.stderr,
                )
                return False
            text += "\n" + read.stdout.decode()
    return not names.search(text) and not leak.scan_text(rules, text).hits


def machine_names(names: set[str]) -> re.Pattern[str]:
    aliases = (names | {n.split("-", 1)[1] for n in names if n.count("-") > 1}) - {""}
    return re.compile(
        r"(?<![\w-])(?:"
        + "|".join(map(re.escape, sorted(aliases, key=len, reverse=True)))
        + r")(?![\w-])"
        if aliases
        else r"(?!)",
        re.I,
    )


def make(
    project: str, pages: dict[str, Row], names: set[str], pictures: dict[str, bytes]
) -> dict[str, dict[str, bytes]]:
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", project):
        raise Stop("Give the project key in Colophon.")
    rules = leak.Ruleset.local(
        leak.Denylist.load_optional(paths.resolve().leak_denylist)
    )
    pattern = machine_names(names)
    sites: dict[str, dict[str, bytes]] = {}
    for c, row in pages.items():
        if row.get("pairs"):
            change_pictures.from_way(row, pictures)
        if shots := row.get("shots"):
            if not _safe(shots, pictures, pattern, rules):
                row["omitted"] = (
                    "The pictures did not pass the check for private text or machine names."
                )
                print(
                    f"{c[:12]}: check the picture for private text and machine names. Tell the writer and lead.",
                    file=sys.stderr,
                )
                row = dict(row)
                row.pop("shots")
        html = draw(row, rules, pattern)
        if not html:
            continue
        title = (
            unescape(html.partition("<title>")[2].partition("</title>")[0])
            .replace("'", "")
            .replace("’", "")
        )
        slug = re.sub("[^a-z0-9]+", "-", title.lower()).strip("-")
        slug = slug if len(slug) <= 60 else slug[:61].rpartition("-")[0] or slug[:60]
        slug = slug or "change"
        site = f"changes-{project.lower()}-{date(row['at'], '%Y-%m')}"
        group = sites.setdefault(site, {})
        name = f"{slug}-{c[:7]}.html"
        if name in group or leak.scan_text(rules, html).hits:
            raise Stop(
                f"Check the name and content of the page for {c[:12]} before publication."
            )
        group[name] = html.encode()
        if shots := row.get("shots"):
            for kind in ("before", "fold"):
                for _, image in shots[kind]:
                    group[image] = pictures[image]
    for group in sites.values():
        group["change.css"] = (STYLE / "tokens.css").read_bytes() + (
            STYLE / "change.css"
        ).read_bytes()
        group["fonts.css"] = (STYLE / "fonts.css").read_bytes()
    return sites


def publish(folder: Path, site: str, changes: dict[str, bytes]) -> list[str]:
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    stage = folder / f".{site}.sending"
    try:
        stage.mkdir(mode=0o700)
    except FileExistsError:
        raise Stop(
            f"Another send of {site} has not finished. Check its version before retrying."
        ) from None
    try:
        return _send(folder / site, stage, changes)
    finally:
        shutil.rmtree(stage)


def _evidence(html: bytes) -> int:
    if b'class="shots"' in html:
        return 2
    return int(b"<table>" in html or b'class="lines"' in html)


def _send(saved: Path, stage: Path, changes: dict[str, bytes]) -> list[str]:
    site = saved.name

    def there() -> Row:
        return next(
            (s for s in colophon_tickets.list_sites(timeout=30) if s["slug"] == site),
            dict[str, str](),
        )

    if colophon_tickets.whoami().workspace_subdomain != "cloud-ahrar":
        raise Stop("Sign in to the cloud-ahrar workspace to publish these pages.")
    old = there()
    if old and (old["visibility"] != "private" or not (saved / "index.html").is_file()):
        raise Stop(
            "The private site's original folder is missing or its access has changed."
        )
    current = {p.name[-12:]: p.name for p in saved.glob("*-???????.html")}
    updates = {
        current.get(k[-12:], k) if k.endswith(".html") else k: v
        for k, v in changes.items()
    }
    pages = [k for k in updates if k.endswith(".html")]
    for name in pages:
        path = saved / name
        if path.is_file():
            before = path.read_bytes()
            images = re.search(
                rb'<section class="shots-section">.*?</section>', before, re.S
            )
            if images and _evidence(updates[name]) < 2:
                updates[name] = re.sub(
                    rb"<section>.*?</section>",
                    lambda _, section=images[0]: section,
                    updates[name],
                    count=1,
                    flags=re.S,
                )
            if _evidence(before) > _evidence(updates[name]):
                print(
                    f"{name}: the new page loses its example. Keeping the earlier page.",
                    file=sys.stderr,
                )
                updates[name] = before
    if not (saved / "index.html").exists():
        updates["index.html"] = (
            f'<!doctype html><meta http-equiv="refresh" content="0; url={pages[0]}">'.encode()
        )
    if not old or any(
        not (saved / k).exists() or (saved / k).read_bytes() != b
        for k, b in updates.items()
    ):
        with stopping.listening() as stop:
            if saved.exists():
                for path in saved.iterdir():
                    if (
                        path.name not in updates
                        and not path.is_symlink()
                        and path.is_file()
                    ):
                        (stage / path.name).hardlink_to(path)
            for k, b in updates.items():
                (stage / k).write_bytes(b)
            done = colophon_tickets.publish_folder(
                stage,
                site,
                name="" if old else site,
                visibility="private",
                key="",
                timeout=120,
                stopping=stop,
            )
            if done.returncode:
                raise Stop(colophon_tickets.ticket_reason(done.stderr or done.stdout))
            saved.mkdir(mode=0o700, exist_ok=True)
            for k in updates:
                (stage / k).replace(saved / k)
            latest = there()
            if (
                latest.get("visibility") != "private"
                or old
                and old["url"] != latest["url"]
            ):
                raise Stop(
                    "Check the private site in Colophon before sending anything else."
                )
            old = latest
    else:
        print("Nothing changed. Nothing sent.", file=sys.stderr)
    links = [old["url"].rstrip("/") + "/" + name for name in pages]
    with stopping.listening() as stop:
        walks.Service(paths.resolve(), stop, signed_out=True).door(
            links[0], pages[0], (0, ""), "", everyone=False
        )
    return links


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project")
    parser.add_argument("commit", nargs="+")
    parser.add_argument("--releases", type=Path)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    root = Path.cwd()
    pages, names = records(root, args.project, args.releases)
    chosen: dict[str, Row] = {}
    for token in args.commit:
        hits = [c for c in pages if c.startswith(token)]
        if len(hits) != 1:
            raise Stop(
                "Name one live hand-in with a sentence for people by its commit."
            )
        chosen[hits[0]] = pages[hits[0]]
    pictures = change_pictures.pictures(root, chosen)
    for site, group in make(args.project, chosen, names, pictures).items():
        if args.publish:
            print(*publish(paths.resolve().state / "changes", site, group), sep="\n")
        else:
            for k, v in group.items():
                if k.endswith(".html"):
                    print(v.decode())


if __name__ == "__main__":
    try:
        main()
    except Stop as exc:
        sys.exit("\n".join(exc.lines))
