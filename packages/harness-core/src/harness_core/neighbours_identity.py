import os
import sqlite3
import stat
import time
from collections import Counter
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Final, cast

from harness_core import migration_view, own_changes, parity, radar, threads
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID, within
from harness_core.neighbours import Row
from harness_core.skills import ownership, tree

_PAGE: Final = 4096
_HISTORY_S: Final = 0.5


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


def checkout_head(git: Path, checkout: Path | None) -> str:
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
        return proof["head"] == checkout_head(git, checkout) and proof["store"] == generation(git)
    return False


def observe(git: Path, previous: Row, pending: Row, checkout: Path | None = None) -> Row:
    previous = _proof(previous)
    try:
        head = checkout_head(git, checkout)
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
    until = time.monotonic() + _HISTORY_S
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


def _row(value: object) -> Row:
    return cast(Row, value) if isinstance(value, dict) else {}


def offer_proofs(offer: object) -> Row:
    return _row(_row(offer).get("proofs"))


class Read:
    def __init__(self) -> None:
        self.proofs: dict[Path, Row] = {}

    def match(self, git: Path, root: object, previous: Row | None, checkout: Path | None = None) -> Row:
        if not isinstance(root, str) or not OID.fullmatch(root) or previous is not None and _proof(previous).get("root") != root:
            return {}
        key = checkout / ".git" if checkout else git
        if key in self.proofs:
            proof = self.proofs[key]
            if not current(git, proof, root, checkout):
                return {}
        else:
            proof = {}
            with suppress(HarnessError, OSError, ValueError, tree.Refused), within(_HISTORY_S):
                proof = observe(git, previous or self.proofs.get(git, {}), {}, checkout)
            self.proofs[key] = proof
        if proof.get("root") != root or previous and proof["store"] != previous["store"]:
            return {}
        if key != git and not current(git, self.proofs.get(git, {}), root):
            return {}
        return proof

    def published_in(self, checkout: Path, git: Path, repo: Row) -> bool:
        root = repo.get("id", "")
        legacy = "proof" not in repo and "members" not in repo
        if not self.match(git, root, None if legacy else _row(repo.get("proof"))):
            return False
        if checkout / ".git" == git:
            return True
        previous = _row(_row(repo.get("members")).get(str(checkout)))
        return bool(self.match(git, root, None if legacy else previous, checkout))


def _members(folder: Path, scope: Row | None, valid: Mapping[str, str], read: Read | None) -> Row | None:
    with suppress(HarnessError, OSError, TypeError, ValueError, KeyError, RuntimeError):
        if not folder.is_absolute() or not folder.is_dir():
            return None
        with within(_HISTORY_S):
            inside = own_changes.around(folder)
        entries = _row(scope.get("checkouts")) if scope is not None else {}
        if scope is not None and (entries is not scope.get("checkouts") or entries.keys() != {str(at) for at, _ in inside}):
            return None
        checked: Row = {}
        for checkout, git in inside:
            at = str(checkout)
            root = valid[str(git)]
            registration = _registration(checkout, git)
            member = _row(entries.get(at))
            if scope is not None and (member["git"] != str(git) or member["registration"] != registration):
                return None
            previous = _row(member.get("proof"))
            if read:
                proof = read.match(git, root, previous if scope is not None else None, checkout)
                if not proof or registration != _registration(checkout, git):
                    return None
            else:
                proof = previous
                if not current(git, proof, root, checkout):
                    return None
            checked[at] = {"git": str(git), "registration": registration, "proof": proof}
        return checked
    return None


def checked_offer(offer: Row, read: Read | None = None) -> Row:
    offer = _row(offer)
    ids = _row(offer.get("ids"))
    proofs = offer_proofs(offer)
    said = _row(offer.get("said"))
    members = _row(offer.get("members"))
    legacy = read is not None and "members" not in offer and "proofs" not in offer
    folders = dict(threads.for_work()[0]) if legacy and ids else {}
    if read:
        proofs = {git: read.match(Path(git), root, None if legacy else _row(proofs.get(git))) for git, root in ids.items()}
        valid = {git: ids[git] for git, proof in proofs.items() if proof}
    else:
        valid = {git: root for git, root in ids.items() if current(Path(git), proofs.get(git, {}), root)}
    projects: list[Row] = []
    verified: dict[str, str] = {}
    scopes: Row = {}
    seen: dict[str, tuple[Row | None, Row | None]] = {}
    saved = said.get("projects")
    rows = [_row(item) for item in cast(list[object], saved)] if isinstance(saved, list) else []
    counts = Counter(p["id"] for p in rows if isinstance(p.get("id"), str))
    for project in rows:
        name = project.get("id")
        if not isinstance(name, str) or not name or counts[name] != 1:
            continue
        scope = None if legacy else _row(members.get(name))
        folder = folders.get(name) if scope is None else scope.get("folder")
        if not isinstance(folder, str):
            continue
        if folder not in seen or seen[folder][0] != scope:
            seen[folder] = scope, _members(Path(folder), scope, valid, read)
        entries = seen[folder][1]
        if entries is None:
            continue
        stores = [entry["git"] for entry in entries.values()]
        if sorted(valid[git] for git in stores) == project.get("repos"):
            projects.append(project)
            scopes[name] = {"folder": folder, "checkouts": entries}
            verified.update((git, valid[git]) for git in stores)
    missing = ids.keys() - verified.keys()
    if read:
        offer = {**offer, "proofs": proofs, "members": scopes, "unverified": sorted(missing)}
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
        "unread": unread if read else sorted(set(cast(list[str], unread)) | (ids.keys() - valid.keys())),
        "said": {**said, "projects": projects} if said else {},
    }


def kept(db: sqlite3.Connection, *names: str, read: Read | None = None) -> Row:
    read = read or Read()
    data = migration_view.kept(db, *names, *(("repos",) if "ids" in names and "repos" not in names else ()))
    if "offer" in data:
        data["offer"] = checked_offer(data["offer"], read)
    if "ids" in data:
        repos = _row(data.get("repos"))
        data["ids"] = {
            git: root
            for git, root in _row(data["ids"]).items()
            if (repo := _row(repos.get(git))) and repo.get("id") == root and read.published_in(Path(git).parent, Path(git), repo)
        }
        if "repos" not in names:
            data.pop("repos", None)
    return data
