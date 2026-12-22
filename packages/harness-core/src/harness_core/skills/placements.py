"""What every provider home holds for each skill the harness knows. Reads only.

Nothing here creates a folder, takes a lock, probes a volume or makes a key.
One pass lists each home and one pass lists the receipts. A link that leads
somewhere unrelated is reported and never opened.
"""

import os
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from harness_core.errors import HarnessError
from harness_core.paths import safe_name

from . import bundle, manifest, ownership, tree
from .manifest import DIGEST, Manifest
from .ownership import Destination, Receipt, identify
from .report import Home
from .snapshot import Visit

SCHEMA = "agent-harness/skill-inventory/1"

type Kind = Literal[
    "checkout_link",
    "release_link",
    "other_link",
    "copy",
    "directory",
    "other",
    "missing",
]
type Match = Literal[
    "match",
    "differs",
    "no_reference",
    "not_shipped",
    "not_compared",
    "target_missing",
    "absent",
    "unreadable",
]
# "current": the object is the recorded one, proven by a generation only that object has.
# "equal_unproven": it equals its record, and the record holds nothing that would
# tell it from an equal object made later. Every link's record is like that today.
type Record = Literal[
    "none", "current", "equal_unproven", "identity_changed", "pending", "invalid"
]
type HomeState = Literal["ok", "absent", "unreadable"]
type Show = Callable[[Path], str]
type Label = Callable[[str], str]


@dataclass(frozen=True)
class Placement:
    home: int
    skill: str
    kind: Kind
    target: Path | None
    resolves_to: Path | None
    release_id: str | None
    match: Match
    reason: str | None
    record: Record
    record_reason: str | None
    receipt: Receipt | None

    def to_dict(self, pin: str | None, show: Show, label: Label) -> dict[str, object]:
        held = self.receipt
        return {
            "home": self.home,
            "skill": label(self.skill),
            "kind": self.kind,
            "target": show(self.target) if self.target else None,
            "resolves_to": show(self.resolves_to) if self.resolves_to else None,
            "release_id": self.release_id,
            "bundle": self.match,
            "reason": self.reason,
            "receipt": {
                "state": self.record,
                "reason": self.record_reason,
                "mode": held.identity.mode if held else None,
                "checkout": held.checkout if held else None,
                "release_id": held.release_id if held else None,
                "pins_reference": held.release_id == pin if held and pin else None,
            },
        }


@dataclass(frozen=True)
class HomeView:
    home: Home
    state: HomeState
    reason: str | None = None
    placements: int = 0
    # None where the folder was not listed, so nothing in it was counted.
    unnamed: int | None = 0

    def to_dict(self, label: Label) -> dict[str, object]:
        return {
            "provider": label(self.home.provider),
            "mode": self.home.mode,
            "state": self.state,
            "reason": self.reason,
            "placements": self.placements,
            "unnamed": self.unnamed,
        }


@dataclass(frozen=True)
class Inventory:
    reference: bundle.Reference
    homes: tuple[HomeView, ...]
    placements: tuple[Placement, ...]
    records_reason: str | None
    hashed_files: int
    # What a census cost: every entry of every listed folder and every record
    # read. None where only the release's skills were asked about.
    entries_listed: int | None = None
    records_read: int | None = None

    def to_dict(self, show: Show, label: Label) -> dict[str, object]:
        pin = self.reference.release_id if self.reference.manifest else None
        rows = self.placements
        return {
            "schema": SCHEMA,
            "reference": self.reference.to_dict(),
            "records_reason": self.records_reason,
            "homes": [view.to_dict(label) for view in self.homes],
            "placements": [row.to_dict(pin, show, label) for row in rows],
            "summary": {
                "placements": len(rows),
                "kinds": dict(sorted(Counter(row.kind for row in rows).items())),
                "bundle": dict(sorted(Counter(row.match for row in rows).items())),
                "receipts": dict(sorted(Counter(row.record for row in rows).items())),
            },
            "census": None
            if self.entries_listed is None
            else {
                "entries_listed": self.entries_listed,
                "records_read": self.records_read,
            },
            "hashed_files": self.hashed_files,
        }


def _listing(folder: Path, *, names: bool = True) -> dict[str, bool] | None:
    """The one pass over a home: each name and whether it is a link. None if the folder is not there.

    Names and listed types only, so an entry the harness does not know costs no
    further look. With ``names=False`` the folder is only opened, to tell an
    absent home from one that is there.
    """
    with ExitStack() as stack:
        try:
            fd = stack.enter_context(tree.directory(folder))
        except FileNotFoundError:
            return None
        if not names:
            return {}
        with os.scandir(fd) as entries:
            return {entry.name: entry.is_symlink() for entry in entries}


def _key(folder: Path, state: Path, name: str) -> str:
    return Destination(folder / name, state, folder / name, None, "link").key


def _standing(held: Receipt, obj: ownership.Identity | None) -> Record:
    """What a readable record says about the object in its place."""
    if held.pending is not None:
        return "pending"
    if obj is None or held.identity != obj:
        return "identity_changed"
    return "current" if held.identity.copy_id is not None else "equal_unproven"


def _named(written: Path) -> Path:
    """The place a link's text names, found as the system finds it.

    Every step before the last is followed, and ``..`` goes up from where a
    step led. Tidying a path by its letters is not that: after a step that is a
    link it names another place. The last name is kept as written, so a place
    that is itself a link can be told from the place it leads on to.
    """
    if written.name in ("", ".."):
        return Path(os.path.realpath(written))
    return Path(os.path.realpath(written.parent)) / written.name


def _plain(name: str) -> bool:
    try:
        safe_name(name, what="skill")
    except HarnessError:
        return False
    return True


class _Survey:
    """One inventory run: the comparison cache and the two file walks it may need."""

    def __init__(
        self,
        folders: set[Path],
        state: Path,
        store: bundle.Store,
        reference: bundle.Reference,
    ) -> None:
        self.folders = folders
        self.state = state
        self.store = store
        self.reference = reference
        # None until the one pass over the receipts has succeeded.
        self.index: Mapping[str, Receipt] | None = None
        self.unread: set[str] = set()
        self.spec: Manifest | None = reference.manifest
        self.visits = {False: Visit(), True: Visit(checkout=True)}
        self.compared: dict[tuple[Path, str, bool], tuple[Match, str | None]] = {}
        # Per digest: the manifest of the store's bundle of that name, or why the
        # folder of that name is not that bundle.
        self.bundles: dict[str, Manifest | str] = {}
        # The real place of each tree root that a recorded link's text names.
        self.roots: dict[Path, Path] = {}
        if (
            reference.manifest is not None
            and reference.release_id is not None
            and reference.root == store.root(reference.release_id)
        ):
            # The reference was verified whole before this run began.
            self.bundles[reference.release_id] = reference.manifest

    def bundle_of(self, path: Path, name: str) -> str | None:
        """The digest a path names, if it has the form of a bundle's folder for this skill.

        Only the form is judged here: a digest directly under the store's root
        and the expected name. `bundle` says whether the folder is that bundle.
        """
        version = path.parent.parent
        if (
            path.name == name
            and path.parent.name == "skills"
            and version.parent == self.store.releases
            and DIGEST.fullmatch(version.name)
        ):
            return version.name
        return None

    def bundle(self, release_id: str) -> Manifest | str:
        """The manifest of the store's bundle under this digest, or why the folder is not that bundle.

        A bundle is what its manifest says, and its manifest must hash to the
        folder's name. One small read per digest and run, through handles that
        follow no link.
        """
        if release_id not in self.bundles:
            try:
                self.bundles[release_id] = manifest.load(
                    self.store.root(release_id), release_id
                )
            except HarnessError as failure:
                self.bundles[release_id] = failure.code
        return self.bundles[release_id]

    def shipped_by(self, release_id: str, name: str) -> str | None:
        """Why this skill's folder under that digest is not part of that bundle, else None.

        A folder that merely lies inside a verified bundle's folder is not one
        of its skills: the manifest has to list it.
        """
        found = self.bundle(release_id)
        if isinstance(found, str):
            return found
        return None if name in found.skills else "skill_not_in_bundle"

    def previewed(self, where: Path, name: str) -> bool:
        """True for this skill's folder in the tree given as the reference with ``--release-root``."""
        found = self.reference
        return (
            found.source == "candidate"
            and found.root is not None
            and where == found.root / "skills" / name
        )

    def named_place(self, written: Path) -> tuple[Path | None, str | None]:
        """The folder a recorded link's text names, or why nothing there is read.

        ``written`` is the text as the system reads it, from the link's own
        folder. A record names a link by its text, so it vouches for the place
        the text names and not for wherever that place leads on to. The tree
        the text names may itself be reached through links: its root, the
        folder above ``skills``, is found as the system finds it and resolved
        once. Below the root, ``skills`` and the skill's folder must be the
        folders themselves.
        """
        tree_root = (
            written.parent.parent if written.parent.name == "skills" else written.parent
        )
        if tree_root not in self.roots:
            self.roots[tree_root] = Path(os.path.realpath(tree_root))
        at = self.roots[tree_root]
        for part in written.relative_to(tree_root).parts:
            at = at / part
            if os.path.islink(at):
                return None, "skill_target_relinked"
        return at, None

    def origin(
        self,
        where: Path,
        written: Path,
        name: str,
        text: str,
        held: Receipt | None,
        present: bool,
    ) -> tuple[Kind, str | None, str | None, Path | None]:
        """Where a link comes from, decided before anything it leads to is opened.

        ``where`` is the place the link finally leads to and ``written`` its
        text as the system reads it. Returns the kind, the bundle's digest, for a link
        that is not read the reason, and the folder to read if there is one. A
        release link leads into a verified bundle of the store. A checkout link
        is one that a record for this very destination names by its text, or one
        into the tree given as the reference. What a place looks like proves
        nothing, so every other link is some other link.
        """
        release_id = self.bundle_of(where, name)
        if release_id is not None:
            # A bundle that is gone altogether is named by the link's text alone.
            # While the bundle is there its manifest is asked, also for a link
            # whose own folder in it is missing.
            there = present or os.path.lexists(self.store.root(release_id))
            issue = self.shipped_by(release_id, name) if there else None
            if issue is None:
                return "release_link", release_id, None, where
            return "other_link", None, issue, None
        if where.parent in self.folders:
            # Another listed folder's own entry. Under this skill's name it is a
            # placement the listing compares in its own right.
            return "other_link", None, None, where if where.name == name else None
        if written.name == name and held is not None:
            if held.identity.target == text or (
                held.pending is not None
                and held.pending.old is not None
                and held.pending.old.target == text
            ):
                at, issue = self.named_place(written)
                return "checkout_link", None, issue, at
        if self.previewed(where, name):
            return "checkout_link", None, None, where
        return "other_link", None, None, None

    def known_link(self, path: Path, name: str) -> bool:
        """True if a link under a name nothing else knows leads to that skill in a verified bundle or the reference tree."""
        where = Path(os.path.realpath(path))
        release_id = self.bundle_of(where, name)
        if release_id is not None:
            return self.shipped_by(release_id, name) is None
        return self.previewed(where, name)

    def compare(
        self, real: Path, name: str, checkout: bool
    ) -> tuple[Match, str | None]:
        spec = self.spec
        assert spec is not None
        key = real, name, checkout
        if key not in self.compared:
            self.compared[key] = self._compare(real, spec, name, checkout)
        return self.compared[key]

    def _compare(
        self, real: Path, spec: Manifest, name: str, checkout: bool
    ) -> tuple[Match, str | None]:
        try:
            with tree.directory(real, owned=True):
                pass
        except FileNotFoundError:
            return "target_missing", None
        except NotADirectoryError:
            return "not_compared", "skill_tree_type"
        except HarnessError as failure:
            return "not_compared", failure.code
        except OSError:
            return "unreadable", "skill_tree_unreadable"
        # Bounded: a folder larger than the release stops the walk where that is certain.
        issue = self.visits[checkout].compare(
            real, spec.release_id, spec.skills[name], bounded=True
        )
        if issue is None:
            return "match", None
        if issue == "skill_tree_unreadable":
            return "unreadable", issue
        if issue == "skill_tree_leftovers":
            # Stopped before the end, so whether it matches is not known.
            return "not_compared", issue
        return "differs", issue

    def held(self, dest: Destination) -> tuple[Receipt | None, str | None]:
        """The receipt of a destination from the one pass, or why it cannot be used.

        The file is read again only where the pass left a receipt out, for the
        reason, and where the pass itself could not run.
        """
        if self.index is None or dest.key in self.unread:
            try:
                return dest.read({}), None
            except HarnessError as failure:
                return None, failure.code
        found = self.index.get(dest.key)
        if found is not None and found.skill != dest.path.name:
            return None, "skill_receipt_invalid"
        return found, None

    def place(
        self, index: int, home: Home, folder: Path, name: str, present: bool
    ) -> Placement:
        dest = Destination(
            folder / name, self.state, folder / name, self.store.releases, home.mode
        )
        unreadable = False
        try:
            obj = identify(dest.path) if present else None
        except OSError:
            obj, unreadable = None, True
        receipt, record_reason = self.held(dest)
        record: Record = "invalid" if record_reason else "none"
        if receipt is not None:
            record = _standing(receipt, obj)

        kind: Kind
        target: Path | None = None
        real: Path | None = None
        release_id: str | None = None
        unread: str | None = None
        # The folder to compare, where the link or folder may be read at all.
        at: Path | None = None
        if unreadable:
            kind = "other"
        elif obj is None:
            kind = "missing"
        elif obj.target is not None:
            written = folder / obj.target
            target = _named(written)
            resolved = Path(os.path.realpath(dest.path))
            real = resolved if os.path.lexists(resolved) else None
            kind, release_id, unread, at = self.origin(
                real or target, written, name, obj.target, receipt, real is not None
            )
            if at is not None and real is not None and at != real:
                # The folder compared is exactly the folder the link leads to.
                # The two were looked up apart. Where they disagree, something
                # changed between the looks, and neither place is opened.
                at, unread = None, "skill_tree_changed"
        elif obj.mode == "copy":
            real = at = dest.path
            kind = (
                "copy" if receipt and receipt.identity.mode == "copy" else "directory"
            )
        else:
            kind = "other"

        match: Match
        reason: str | None = None
        spec = self.spec
        if unreadable:
            match, reason = "unreadable", "skill_tree_unreadable"
        elif spec is None:
            match, reason = "no_reference", self.reference.reason
        elif name not in spec.skills:
            match = "not_shipped"
        elif kind == "missing":
            match = "absent"
        elif kind == "other":
            match, reason = "not_compared", "skill_tree_type"
        elif real is None:
            match, reason = "target_missing", unread
        elif at is None:
            # Not ours to open, and the reason says why.
            match, reason = "not_compared", unread or "skill_target_foreign"
        else:
            match, reason = self.compare(at, name, kind == "checkout_link")
        return Placement(
            index,
            name,
            kind,
            target,
            real if target is not None else None,
            release_id,
            match,
            reason,
            record,
            record_reason,
            receipt,
        )


def inventory(
    homes: Sequence[Home],
    *,
    state_dir: Path,
    store: bundle.Store,
    reference: bundle.Reference,
    census: bool = True,
) -> Inventory:
    """List every placement of every known skill in the given homes, changing nothing.

    A skill is known if the reference release ships it, if a receipt names it,
    or if a home entry links to it in a verified bundle or in the tree given as
    the reference. Everything else in a home is counted and never named.

    That is a census: it lists each home and reads every record once, and says
    how many of each. With ``census=False`` only the skills the reference ships
    are asked about, each by its own name in each home and its record by its
    own key. No folder is listed and no pass over the records is made, so the
    work is that of the release's skills whatever else lies in a home or among
    the records. Nothing else is named or counted then.
    """
    # The writers refuse a records folder that is reached through a link
    # (`presence.check`). The listing keeps that rule: it follows no link to the
    # records, reads none there and says so.
    state = state_dir.absolute()
    records_reason: str | None = None
    passed: Mapping[str, Receipt] | None = None
    unread: set[str] = set()
    try:
        linked = state != state_dir.resolve()
    except OSError, RuntimeError:
        linked = True
    if linked:
        records_reason = "skill_locations_invalid"
    elif census:
        try:
            passed = ownership.records(state, unread=unread)
        except HarnessError as failure:
            records_reason = failure.code
        except OSError:
            records_reason = "skill_io_error"
    index: Mapping[str, Receipt] = passed or {}
    recorded = {record.skill for record in index.values()}
    shipped = set(reference.manifest.skills) if reference.manifest else set[str]()

    located: list[tuple[Home, Path | None, str | None]] = []
    for home in homes:
        try:
            located.append((home, home.skills_dir.resolve(), None))
        except OSError, RuntimeError:
            located.append((home, None, "skill_tree_path"))
    survey = _Survey(
        {folder for _, folder, _ in located if folder is not None},
        state,
        store,
        reference,
    )
    survey.index, survey.unread = passed, unread

    views: list[HomeView] = []
    rows: list[Placement] = []
    listed = 0
    for position, (home, folder, issue) in enumerate(located):
        if folder is None:
            views.append(HomeView(home, "unreadable", issue))
            continue
        try:
            entries = _listing(folder, names=census)
        except HarnessError as failure:
            views.append(HomeView(home, "unreadable", failure.code))
            continue
        except OSError:
            views.append(HomeView(home, "unreadable", "skill_tree_unreadable"))
            continue
        if entries is None:
            views.append(HomeView(home, "absent"))
            continue
        if not census:
            for name in sorted(shipped):
                rows.append(survey.place(position, home, folder, name, True))
            views.append(HomeView(home, "ok", None, len(shipped), None))
            continue
        listed += len(entries)
        names = set(shipped)
        names.update(name for name in recorded if _key(folder, state, name) in index)
        for name, link in entries.items():
            if name in names or not _plain(name):
                continue
            key = _key(folder, state, name)
            if (
                name in recorded
                or key in index
                or key in unread
                or (link and survey.known_link(folder / name, name))
            ):
                names.add(name)
        for name in sorted(names):
            rows.append(survey.place(position, home, folder, name, name in entries))
        named = sum(1 for name in names if name in entries)
        views.append(HomeView(home, "ok", None, len(names), len(entries) - named))
    hashed = sum(visit.hashed_files for visit in survey.visits.values())
    return Inventory(
        reference,
        tuple(views),
        tuple(rows),
        records_reason,
        hashed,
        listed if census else None,
        len(index) + len(unread) if census else None,
    )
