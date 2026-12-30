import argparse
import ast
import os
import re
import shutil
import sys
import tempfile
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Collection
from html import unescape
from pathlib import Path
from typing import cast

from harness_core import (
    board,
    change_models,
    change_pictures,
    colophon_tickets,
    desk,
    leak,
    live,
    machines,
    neighbours_list,
    older_git,
    paths,
    processes,
    readings,
    stopping,
    threads,
    ticket_of,
    walks,
    ways,
    who_has,
    wish_to_live,
)
from harness_core import files as state_files
from harness_core.change_template import STYLE, Pair, date, draw, omitted
from harness_core.neighbours import Row
from harness_core.walk_folder import Stop


def _owners(
    commits: Row,
    versions: dict[str, tuple[str, float]],
    hands: Collection[str],
) -> dict[str, str]:
    owner: dict[str, tuple[int, str]] = {}
    for tip in sorted(hands):
        todo, seen = [tip], set[str]()
        while todo:
            c = todo.pop()
            if c in commits and c not in seen and versions.get(c) == versions[tip]:
                seen.add(c)
                todo.extend(commits[c].parents)
        own = [c for c in seen if len(commits[c].parents) < 2]
        for c in own:
            if c not in owner or len(own) < owner[c][0]:
                owner[c] = len(own), tip
    return {c: tip for c, (_, tip) in owner.items()}


def _changes(owner: dict[str, str], versions: dict[str, tuple[str, float]], runs: Row) -> dict[str, list[Pair]]:
    found = defaultdict[str, dict[Pair, None]](dict)
    ids = sorted(versions)
    for version, rows in runs.items():
        for row in rows.values():
            for one in row.get("differences", []):
                m = re.search(r"\(([0-9a-f]{7,64})\)\s*$", one.get("why") or "")
                tip = ""
                if m and one.get("is") == "meant":
                    i = bisect_left(ids, m[1])
                    if i < len(ids) and ids[i].startswith(m[1]) and (i + 1 == len(ids) or not ids[i + 1].startswith(m[1])):
                        c = ids[i]
                        if versions[c][0] == version and c in owner:
                            tip = owner[c]
                            found[tip][one.get("old") or "", one.get("new") or ""] = None
                row.setdefault("by", set()).add(tip)
    return {tip: sorted(pairs, key=lambda p: any(s.startswith("…") for s in p))[: board.ROWS] for tip, pairs in found.items()}


def histories(config: paths.HarnessPaths, root: Path, repo: str) -> tuple[Path, Path]:
    return config.state / "live" / repo[:16] / "runs.json", config.home / ".local/share" / f"{root.name}-live" / "state.json"


def released(root: Path, releases: Path | None) -> list[live.Run]:
    if releases:
        try:
            rows = cast(Row, state_files.read_state(releases))["last"]
            if not isinstance(rows, list):
                raise ValueError
            found = [x for x in reversed(cast(list[Row], rows)) if x["how"] == "is live"]
            if found and not found[0].get("old"):
                found.pop(0)
            names = [x[k] for x in found for k in ("old", "new")]
            if not all(older_git.COMMIT.fullmatch(word) for word in names):
                raise ValueError
            full = who_has.commits_of(root, names) if names else []
            if not all(full) or not all(isinstance(x["name"], str) and x["name"].strip() for x in found):
                raise ValueError
            if not all(type(x["at"]) in (float, int) and 0 < x["at"] < neighbours_list.LATEST for x in found):
                raise ValueError
            if any(a["at"] > b["at"] for a, b in zip(found, found[1:], strict=False)):
                raise ValueError
            return [live.Run(x["name"], old, new, x["at"], state=live.LIVE, seen_at=x["at"]) for x, old, new in zip(found, full[::2], full[1::2], strict=True)]
        except (KeyError, TypeError, ValueError) as exc:
            raise live.Unseen("live_release", "Cannot read the project's release history.") from exc
    return sorted(
        (x for x in live.runs(paths.resolve(), root) if x.seen_at and x.state == live.LIVE),
        key=lambda x: x.seen_at,
    )


type _Hand = tuple[threads.Address, str, board.Shown]


def by_commit(state: Path, world: desk.World) -> dict[str, _Hand]:
    newest: dict[str, _Hand] = {}
    for (who, unit, tip), hand in board.for_people(state, world).items():
        newest.setdefault(tip, (who, unit, hand))
    return newest


def records(
    root: Path,
    project: str,
    releases: Path | None = None,
    *,
    since: float = 0,
    previous: Row | None = None,
    confirmed: Row | None = None,
    observed: list[live.Run] | None = None,
) -> tuple[dict[str, Row], set[str]]:
    config = paths.resolve()
    world = desk.world(config.state, threads.machine())
    runs = released(root, releases) if observed is None else observed
    if not runs and not since:
        raise Stop("There is no record here of a version that went live.")
    runs = [run for run in runs if run.seen_at >= since]
    commits = live.between(root, runs[0].old, runs[-1].new) if runs else {}
    versions = wish_to_live.first_live([(x.new, x.seen_at) for x in runs], commits)
    for tip, (_, version) in (confirmed or {}).items():
        if version in versions:
            versions.setdefault(tip, versions[version])
    last = previous or {}
    for tip, row in last.items():
        if row.get("version") and row["at"] >= since:
            versions.setdefault(tip, (row["version"], row["at"]))
    if not versions:
        return {}, set()
    full = {c[: board.SHORT]: c for c in versions}
    latest: set[tuple[threads.Address, str, str]] = set()
    hands: dict[str, _Hand] = {}
    for short, (who, unit, shown_one) in by_commit(config.state, world).items():
        if tip := full.get(short):
            key = world.now(who), unit, versions[tip][0]
            if key not in latest or last.get(tip, {}).get("url"):
                hands[tip] = who, unit, shown_one
            latest.add(key)
    for c, row in last.items():
        if c in versions and row.get("title") and not row.get("shown"):
            machine, thread = row["writer"]
            hands.setdefault(c, ((machine, thread), "", board.Shown()))
    shown: dict[str, _Hand] = {}
    for c, (who, unit, hand) in hands.items():
        earlier = last.get(c, {})
        if not hand.people:
            if not earlier.get("title") or (not hand.now and earlier.get("shown")):
                continue
            if hand.now:
                hand = hand._replace(people=earlier["title"])
        elif board.unnoticed(hand.people):
            if not earlier:
                continue
        elif not earlier.get("url") and world.verdicts.get(c) == readings.FIX:
            continue
        if earlier.get("at") != versions[c][1] or neighbours_list.digest(hand) != earlier.get("shown"):
            shown[c] = who, unit, hand
    if not shown:
        return {}, set()
    keys = {line.tip[: board.SHORT]: line.ticket for line in world.lines if line.ticket.startswith(project + "-")}
    tickets = {c: keys.get(c[: board.SHORT]) or (ticket_of.heading(commits[c].title, [project]) if c in commits else "") for c in shown}
    wanted = set(tickets.values()) - {""}
    wishes = wish_to_live.of(config.state, world, wanted, repository=root) if wanted else {}
    out = {versions[c][0] for c in shown}
    history = ways.rows(root)
    trials = {x["new"]: x for x in history if x["new"] in out}
    pictures = change_pictures.match(history, runs, commits, versions, hands)
    results = {v: x["ways"] for v, x in trials.items()}
    scripts = {(v, f"ways/{name}.py"): row for v, rows in results.items() for name, row in rows.items() if re.fullmatch(r"[\w-]+", name)}
    for at, body in older_git.blobs(root, scripts):
        if doc := re.match(rb'"""(.+?)"""', body, re.S):
            scripts[at]["about"] = " ".join(doc[1].decode(errors="replace").split()).partition(". ")[0].rstrip(".") + "."
        elif b"ABOUT" in body:
            module = ast.parse(body)
            for node in module.body:
                match node:
                    case ast.Assign(
                        targets=[ast.Name(id="ABOUT")],
                        value=ast.Constant(value=str(about)),
                    ):
                        scripts[at]["about"] = about
                        break
                    case _:
                        continue
    owners = _owners(commits, versions, hands.keys())
    own = _changes(owners, versions, results)
    names = {name for name, _ in world.told.values() if name} | set(machines.load(config))
    by = {r.new: r for r in runs}
    pages: dict[str, Row] = {}
    for c, (who, _, s) in shown.items():
        version, when = versions[c]
        earlier = last.get(c, {})
        run = by.get(version)
        n = (len(run.had) or sum(x == version for x in run.places.values())) if run else 0
        all_ = "all " if run and n > 1 and n == len(run.places) and not run.away else ""
        where = f" on {all_}{n} machine{'s' if n != 1 else ''}" if n else ""
        pages[c] = dict(
            tip=c,
            at=when,
            where=where,
            version=version,
            shown=s if s.people else board.Shown(earlier["title"]),
            ticket=wishes.get(tickets[c]),
            ways=results.get(version, {}),
            own=own.get(c, []),
            machine="" if who[0] == world.here else world.told.get(who[0], ("", 0))[0],
            picture=pictures.get(c),
            writer=who,
            earlier=earlier,
            expired=not s.people,
            words=earlier["words"] if not s.now and earlier.get("words") else neighbours_list.digest([s.before, s.now]),
        )
        if run:
            names.update(run.places)
            names.update(run.away)
    change_models.match(root, pages, commits, owners, versions, by)
    return pages, names


def _read(pictures: dict[str, bytes]) -> dict[str, str]:
    import subprocess

    if not pictures:
        return {}
    unique = list(dict.fromkeys(pictures.values()))
    text: dict[bytes, str] = {}
    with tempfile.TemporaryDirectory() as path:
        for index, image in enumerate(unique):
            (Path(path) / f"{index}.png").write_bytes(image)

        def check(indices: range) -> None:
            try:
                read = subprocess.run(
                    ["tesseract", "stdin", "stdout", "-c", "stream_filelist=1"],
                    cwd=path,
                    input="".join(f"{index}.png\n" for index in indices).encode(),
                    capture_output=True,
                    timeout=20 * len(indices),
                    check=True,
                )
                pages = read.stdout.decode().split("\f")
                if len(pages) == len(indices):
                    text.update((unique[i], page) for i, page in zip(indices, pages, strict=True))
                    return
            except subprocess.CalledProcessError:
                pass
            except OSError, UnicodeError, subprocess.TimeoutExpired:
                return
            if len(indices) > 1:
                half = len(indices) // 2
                check(indices[:half])
                check(indices[half:])

        check(range(len(unique)))
    return {name: text[image] for name, image in pictures.items() if image in text}


def _files(shots: Row) -> list[str]:
    return [name for kind in ("before", "fold") for _, name in shots[kind]]


def _safe(row: Row, label: str, images: Collection[str], text: dict[str, str], names: re.Pattern[str], rules: leak.Ruleset, *, saved: bool = False) -> bool:
    what = "The saved pictures" if saved else "The pictures"
    if not all(image in text for image in images):
        omitted(row, f"{what} could not be read.")
        return False
    words = "\n".join([label, *(text[image] for image in images)])
    if names.search(words) or leak.scan_text(rules, words).hits:
        omitted(row, f"{what} contained private text or machine names.")
        return False
    return True


def machine_names(names: set[str]) -> re.Pattern[str]:
    aliases = (names | {n.split("-", 1)[1] for n in names if n.count("-") > 1}) - {""}
    return re.compile(
        r"(?<![\w-])(?:" + "|".join(map(re.escape, sorted(aliases, key=len, reverse=True))) + r")(?![\w-])" if aliases else r"(?!)",
        re.I,
    )


def make(project: str, pages: dict[str, Row], names: set[str], pictures: dict[str, bytes]) -> dict[str, dict[str, bytes]]:
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", project):
        raise Stop("Give the project key in Colophon.")
    rules = leak.Ruleset.local(leak.Denylist.load_optional(paths.resolve().leak_denylist))
    pattern = machine_names(names)
    sites: dict[str, dict[str, bytes]] = {}
    pending: dict[str, bytes] = {}
    previous: dict[str, list[str]] = {}
    locations: dict[str, tuple[str, str]] = {}
    for c, row in pages.items():
        shown = row["shown"]
        earlier = row.get("earlier", {})
        site = f"changes-{project.lower()}-{date(row['at'], '%Y-%m')}"
        old_title = ""
        if url := earlier.get("url"):
            _, saved, address = str(url).rsplit("/", 2)
            if not re.fullmatch(rf"changes-{project.lower()}-\d{{4}}-\d\d", saved):
                raise Stop("The saved change page belongs to another project.")
            site = saved
            old_title = address.removesuffix(f"-{c[:7]}.html").replace("-", " ")
        row["replaced"] = earlier.get("replaced")
        if earlier.get("receipt") and earlier.get("words") != row.get("words"):
            row["replaced"] = earlier["receipt"]
        if board.unnoticed(shown.people) or (shown.now and not shown.before) or (row.get("receipt") and row["receipt"] == row["replaced"]):
            row.pop("shots", None)
        locations[c] = site, old_title
        if row.get("unreadable"):
            omitted(row, "The pictures could not be read.")
        if row.get("shots"):
            pending.update((name, pictures[name]) for shots in row["shots"] for name in _files(shots))
        elif (
            earlier.get("url")
            and earlier.get("words") == row.get("words")
            and not (row.get("omitted") or getattr(shown, "rows", ()) or board.unnoticed(shown.people))
            and row.get("receipt", earlier.get("receipt")) == earlier.get("receipt")
        ):
            previous[c] = _saved(paths.resolve().state / "changes" / site, row, pending)
    text = _read(pending)
    for c, row in pages.items():
        site, old_title = locations[c]
        if shots := row.get("shots"):
            row["shots"] = [s for s in shots if _safe(row, s["route"], _files(s), text, pattern, rules)]
        html = draw(row, rules, pattern)
        if html and old_title and leak.scan_text(rules, old_title).hits:
            omitted(
                row,
                "The previous page address contains private text. Hand in a new title.",
            )
            html = ""
        if not html:
            row["withdrawn"] = True
            if row.get("earlier", {}).get("url"):
                sites.setdefault(site, {})[f"change-{c[:7]}.html"] = b""
            continue
        if previous.get(c) and not row.get("omitted"):
            html = _retain(previous[c], row, html, text, pattern, rules)
        if row.get("private_model"):
            omitted(row, "Private text in the model comparison was left out.")
        row["title"] = unescape(html.partition("<title>")[2].partition("</title>")[0])
        title = row["title"].replace("'", "").replace("’", "")
        slug = re.sub("[^a-z0-9]+", "-", title.lower()).strip("-")
        slug = slug if len(slug) <= 60 else slug[:61].rpartition("-")[0] or slug[:60]
        slug = slug or "change"
        group = sites.setdefault(site, {})
        name = f"{slug}-{c[:7]}.html"
        if name in group or leak.scan_text(rules, html).hits:
            raise Stop(f"Check the name and content of the page for {c[:12]} before publication.")
        group[name] = html.encode()
        for shots in row.get("shots", ()):
            group.update((image, pictures[image]) for image in _files(shots))
    for group in sites.values():
        group["change.css"] = (STYLE / "tokens.css").read_bytes() + (STYLE / "change.css").read_bytes()
        group["fonts.css"] = (STYLE / "fonts.css").read_bytes()
    return sites


def workspace() -> str:
    name = colophon_tickets.whoami().workspace_subdomain
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", name):
        raise Stop("Sign in to the ticket workspace before publishing a change page.")
    return f"https://{name}.colophon.fyi/"


def publish(folder: Path, site: str, changes: dict[str, bytes], base: str = "") -> list[str]:
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    prefix = f".{site}.sending."
    with state_files.exclusive_lock(folder / f".{site}.lock", timeout_s=0):
        for old in folder.glob(prefix + "*"):
            pid = old.name.removeprefix(prefix).partition(".")[0]
            if not pid.isdecimal() or processes.alive(int(pid)):
                raise Stop(f"Another send of {site} has not finished.")
            shutil.rmtree(old)
        stage = tempfile.TemporaryDirectory(dir=folder, prefix=f"{prefix}{os.getpid()}.")
    with stage as path:
        return _send(folder / site, Path(path), changes, base or workspace())


def _images(html: str) -> set[str]:
    return set(re.findall(r'(?:src|srcset)="([a-zA-Z0-9_.-]+\.png)"', html))


def _saved(folder: Path, row: Row, pending: dict[str, bytes]) -> list[str]:
    name = row["earlier"]["url"].rsplit("/", 1)[-1]
    if not re.fullmatch(r"[a-z0-9-]+-" + row["tip"][:7] + r"\.html", name):
        return []
    path = folder / name
    if not path.is_file():
        return []
    sections = re.findall(r'<section(?: class="shots-section")?>.*?</section>', path.read_text(), re.S)
    for section in sections:
        for image in _images(section):
            file = folder / image
            if file.is_file(follow_symlinks=False):
                pending[image] = file.read_bytes()
    return sections


def _retain(sections: list[str], row: Row, html: str, text: dict[str, str], names: re.Pattern[str], rules: leak.Ruleset) -> str:
    keep: list[str] = []
    for section in sections:
        label = unescape(re.sub("<[^>]+>", " ", section))
        if images := _images(section):
            if _safe(row, label, images, text, names, rules, saved=True):
                keep.append(section)
        elif (
            (row["earlier"].get("rows") and not row.get("expired"))
            or (row["shown"].now and not ("<table>" in section or 'class="lines"' in section))
            or "<table>" in html
            or 'class="lines"' in html
        ):
            continue
        elif names.search(label) or leak.scan_text(rules, label).hits:
            omitted(row, "Private text in the saved comparison was left out.")
        else:
            keep.append(section)
    if not keep:
        return html
    previous = "".join(keep)
    if "<section>" not in html and (_images(previous) or "<table>" in previous or 'class="lines"' in previous):
        return html.replace("<section ", previous + "<section ", 1)
    return re.sub(r"<section>.*?</section>", lambda _: previous, html, count=1, flags=re.S)


def _send(saved: Path, stage: Path, changes: dict[str, bytes], base: str) -> list[str]:
    site = saved.name

    def there() -> Row:
        found = next(
            (s for s in colophon_tickets.list_sites(timeout=30) if s["slug"] == site),
            dict[str, str](),
        )
        if found and found["url"].rstrip("/") != base + site:
            raise Stop("The change site is outside the ticket workspace.")
        return found

    old = there()
    index = saved / "index.html"
    if not old and saved.exists():
        raise Stop("The saved change site is missing from the ticket workspace.")
    if old and (old["visibility"] != "private" or not index.is_file()):
        raise Stop("The private site's original folder is missing or its access has changed.")
    home = base + site + "/"
    redirect = index.read_text() if old else ""
    if "https://" in redirect and f"url={home}" not in redirect:
        raise Stop("This month's saved pages belong to another workspace.")
    current = {p.name[-12:]: p.name for p in saved.glob("*-???????.html")}
    updates = {current.get(k[-12:], k) if k.endswith(".html") else k: v for k, v in changes.items()}
    removed: set[str] = set()
    pages: list[str] = []
    for name in list(updates):
        if not name.endswith(".html"):
            continue
        path = saved / name
        if path.is_file():
            removed.update(_images(path.read_text()) - _images(updates[name].decode()))
        if updates[name]:
            pages.append(name)
        else:
            del updates[name]
            if path.exists():
                removed.add(name)
    if not old and not pages:
        return []
    if removed or not old or any(not (saved / k).exists() or (saved / k).read_bytes() != b for k, b in updates.items()):
        if "url=" not in redirect or any(name in redirect for name in removed):
            first = next(iter(pages or sorted(set(current.values()) - removed)), "")
            redirect = f'<!doctype html><meta http-equiv="refresh" content="0; url={first}">' if first else "<!doctype html><title>Changes</title>"
        if "https://" not in redirect:
            updates["index.html"] = redirect.replace("url=", f"url={home}", 1).encode()
        with stopping.listening() as stop:
            if saved.exists():
                for path in saved.iterdir():
                    if path.name not in updates and path.name not in removed and not path.is_symlink() and path.is_file():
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
            for k in removed:
                (saved / k).unlink(missing_ok=True)
            for k in updates:
                (stage / k).replace(saved / k)
            if there().get("visibility") != "private":
                raise Stop("Check the private site in Colophon before sending anything else.")
    else:
        print("Nothing changed. Nothing sent.", file=sys.stderr)
    links = [home + name for name in pages]
    with stopping.listening() as stop:
        walks.Service(paths.resolve(), stop, signed_out=True).door(
            links[0] if links else home + "index.html",
            pages[0] if pages else "index.html",
            (0, ""),
            "",
            everyone=False,
        )
    return links


def main() -> None:
    parser = argparse.ArgumentParser(description="Make private pages of changes that have gone live, on request, from the records of a project.")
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
            raise Stop("Name one live hand-in with a sentence for people by its commit.")
        chosen[hits[0]] = pages[hits[0]]
    pictures = change_pictures.pictures(root, chosen)
    base = workspace() if args.publish else ""
    for site, group in make(args.project, chosen, names, pictures).items():
        if args.publish:
            print(*publish(paths.resolve().state / "changes", site, group, base), sep="\n")
        else:
            for k, v in group.items():
                if k.endswith(".html"):
                    print(v.decode())


if __name__ == "__main__":
    try:
        main()
    except Stop as exc:
        sys.exit("\n".join(exc.lines))
