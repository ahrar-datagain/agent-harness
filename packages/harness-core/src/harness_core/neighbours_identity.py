import os
import sqlite3
import stat
import time
from collections import Counter
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Final, cast

from harness_core import migration_view, own_changes, parity, radar
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID
from harness_core.neighbours import Row
from harness_core.skills import ownership, tree

_PAGE: Final = 4096


def generation(folder: Path) -> str:
    with suppress(OSError, tree.Refused):
        if token := ownership.copy_generation(folder):
            return f"{folder.stat().st_dev}:{token}"
    return ""


def _read(path: Path) -> str:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
        raise ValueError
    return os.fsdecode(tree.read(path, info)).strip()


def _head(git: Path, checkout: Path | None) -> str:
    if not git.is_absolute() or not git.is_dir() or git.is_symlink() or not (git / "objects").is_dir():
        raise ValueError
    if os.path.lexists(git / "shallow") or os.path.lexists(git / "commondir"):
        raise ValueError
    slot = git
    if checkout is not None and checkout / ".git" != git:
        if not registered(checkout, git) or not (slot := radar.git_folder(checkout)):
            raise ValueError
    head = _read(slot / "HEAD")
    if head.startswith("ref: refs/heads/"):
        ref = head.removeprefix("ref: ")
        if ".." in ref or "\0" in ref:
            raise ValueError
        try:
            head = _read(git / ref)
        except FileNotFoundError:
            packed = git / ("reftable/tables.list" if ref == "refs/heads/.invalid" else "packed-refs")
            return f"{ref} {tree.key(packed.lstat())}"
    if not OID.fullmatch(head) or not head.strip("0"):
        raise ValueError
    return head


def _proof(value: object) -> Row:
    if not isinstance(value, dict):
        return {}
    row = cast(Row, value)
    if not all(isinstance(row.get(key), str) for key in ("tip", "head", "root", "store")):
        return {}
    if not OID.fullmatch(row["root"]) or not OID.fullmatch(row["tip"]):
        return {}
    return row if row["head"] == row["tip"] or row["head"].startswith("refs/heads/") else {}


def current(git: Path, proof: Row, root: str, checkout: Path | None = None) -> bool:
    if not root or _proof(proof).get("root") != root:
        return False
    with suppress(OSError, ValueError, HarnessError, tree.Refused):
        return proof["head"] == _head(git, checkout) and proof["store"] == generation(git)
    return False


def observe(git: Path, previous: Row, pending: Row, checkout: Path | None = None) -> Row:
    previous = _proof(previous)
    try:
        head = _head(git, checkout)
    except ValueError, FileNotFoundError, tree.Refused:
        return {}
    store = generation(git)
    if previous.get("head") == head and previous.get("store") == store and previous.get("root"):
        return previous
    tip = head if OID.fullmatch(head) else own_changes.ask(checkout or git, "rev-parse", "--verify", "HEAD^{commit}").strip()
    if not OID.fullmatch(tip):
        return {}
    key = str(checkout or git)
    at = pending.get(key, {})
    cursor = at["cursor"] if at.get("tip") == tip and at.get("store") == store else tip
    until = time.monotonic() + 0.5
    while True:
        size = 16 if previous and cursor == tip else _PAGE
        raw = own_changes.ask(git, "rev-list", "--first-parent", "--parents", f"--max-count={size}", cursor)
        rows = raw.splitlines()
        if not rows or rows[0].split()[0] != cursor:
            raise HarnessError("neighbour_history_unreadable")
        if previous and any(row.partition(" ")[0] == previous["tip"] for row in rows):
            root = previous["root"]
            break
        last, *parents = rows[-1].split()
        if not parents:
            root = last
            break
        cursor = parents[0]
        if time.monotonic() >= until:
            pending[key] = {"tip": tip, "store": store, "cursor": cursor}
            raise HarnessError("neighbour_history_pending")
    pending.pop(key, None)
    proof = {"head": head, "tip": tip, "root": root, "store": store}
    return proof if current(git, proof, root, checkout) else {}


def checked(ids: Mapping[str, str], proofs: Row) -> dict[str, str]:
    return {git: root for git, root in ids.items() if current(Path(git), proofs.get(git, {}), root)}


def registered(checkout: Path, git: Path) -> bool:
    if git == checkout / ".git":
        return git.is_dir() and not git.is_symlink()
    with suppress(HarnessError, OSError, ValueError):
        return git.name == ".git" and parity.checked_checkout(checkout, main=git.parent) == checkout
    return False


def _registration(checkout: Path, git: Path) -> str:
    if checkout / ".git" == git:
        return "main"
    return f"{parity.registration(checkout)}:{generation(checkout)}"


def for_checkout(checkout: Path, git: Path, previous: Row, pending: Row, *, member: Row | None = None) -> Row:
    registration = _registration(checkout, git) if member is not None else ""
    proof = observe(git, previous, pending)
    if not proof:
        return {}
    actual = proof if checkout / ".git" == git else observe(git, proof, pending, checkout)
    if actual.get("root") != proof["root"]:
        return {}
    if member is not None:
        if registration != _registration(checkout, git):
            return {}
        member.update(registration=registration, proof=actual)
    return proof


def published_in(checkout: Path, git: Path, repo: Row) -> bool:
    root = repo.get("id", "")
    if not current(git, repo.get("proof", {}), root):
        return False
    return checkout / ".git" == git or current(git, repo.get("members", {}).get(str(checkout), {}), root, checkout)


def _row(value: object) -> Row:
    return cast(Row, value) if isinstance(value, dict) else {}


def offer_proofs(offer: object) -> Row:
    return _row(_row(offer).get("proofs"))


def _layout(folder: Path) -> set[Path]:
    if not folder.is_absolute() or not folder.is_dir():
        raise ValueError
    root = folder.resolve(strict=True)
    top = next((at for at in (root, *root.parents) if os.path.lexists(at / ".git")), None)
    inside = {top} if top else set(radar.discover_repos(root))
    return {repo for repo in inside if (owner := radar.repo_owner(repo)) == repo or owner not in inside} | set(map(Path, own_changes.linked(folder)))


def _members(scope: Row, valid: Mapping[str, str]) -> list[str] | None:
    with suppress(HarnessError, OSError, TypeError, ValueError, KeyError, RuntimeError):
        folder = Path(scope["folder"])
        entries = _row(scope.get("checkouts"))
        if entries is not scope.get("checkouts") or entries.keys() != set(map(str, _layout(folder))):
            return None
        stores: list[str] = []
        for at, entry in entries.items():
            member = _row(entry)
            checkout, git = Path(at), Path(member["git"])
            root = valid[str(git)]
            if member["registration"] != _registration(checkout, git) or not current(git, member["proof"], root, checkout):
                return None
            stores.append(str(git))
        return stores
    return None


def checked_offer(offer: Row) -> Row:
    offer = _row(offer)
    ids = _row(offer.get("ids"))
    valid = checked(ids, offer_proofs(offer))
    said = _row(offer.get("said"))
    members = _row(offer.get("members"))
    projects: list[Row] = []
    verified: dict[str, str] = {}
    seen: dict[str, tuple[Row, list[str] | None]] = {}
    saved = said.get("projects")
    rows = [_row(item) for item in cast(list[object], saved)] if isinstance(saved, list) else []
    counts = Counter(p["id"] for p in rows if isinstance(p.get("id"), str))
    for project in rows:
        name = project.get("id")
        if not isinstance(name, str) or not name or counts[name] != 1:
            continue
        scope = _row(members.get(name))
        folder = scope.get("folder")
        if not isinstance(folder, str):
            continue
        if folder not in seen or seen[folder][0] != scope:
            seen[folder] = scope, _members(scope, valid)
        stores = seen[folder][1]
        if stores is not None and sorted(valid[git] for git in stores) == project.get("repos"):
            projects.append(project)
            verified.update((git, valid[git]) for git in stores)
    missing = ids.keys() - verified.keys()
    unread = offer.get("unread", [])
    if not isinstance(unread, list) or not all(isinstance(item, str) for item in cast(list[object], unread)):
        unread = []
    elif not missing and projects == saved and ids is offer.get("ids"):
        return offer
    retry = sum(bool(p.get("repos")) for p in rows) != sum(bool(p.get("repos")) for p in projects)
    return {
        **offer,
        "ids": verified,
        "retry": retry,
        "unread": sorted(set(cast(list[str], unread)) | (ids.keys() - valid.keys())),
        "said": {**said, "projects": projects} if said else {},
    }


def kept(db: sqlite3.Connection, *names: str) -> Row:
    data = migration_view.kept(db, *names, *(("repos",) if "ids" in names else ()))
    if "ids" in data:
        proofs = {git: repo.get("proof", {}) for git, repo in data.pop("repos", {}).items() if repo.get("id") == data["ids"].get(git)}
        data["ids"] = checked(data["ids"], proofs)
    if "offer" in data:
        data["offer"] = checked_offer(data["offer"])
    return data
