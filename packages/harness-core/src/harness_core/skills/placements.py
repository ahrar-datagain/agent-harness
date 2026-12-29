"""What every provider home holds for each skill the harness knows. Reads only.

Nothing here creates a folder, takes a lock, probes a volume or makes a key.
One pass lists each home and one pass lists each folder of receipts. A link
that leads somewhere unrelated is reported and never opened.

Receipts live in two folders: one for placements made from a checkout and one
for placements made from an installed release. A placement that was moved from the
first kind to the second has a receipt in both, and each says for itself whether
the object in the place is the one it names.

Where a link leads is the system's answer and is never worked out here. One
look through the link says what is there, or why nothing can be reached. A
folder is compared only after it was reached again without following any
link, from a root that was walked from the top, and found to be the very
folder the system saw. A path worked out from a link's text or by resolving
it here only proposes where to walk: a wrong proposal ends as not compared.
"""

import errno
import os
import stat
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from harness_core.errors import HarnessError

from . import bundle, manifest, ownership, tree
from .manifest import DIGEST, Manifest
from .ownership import Destination, Receipt, identify
from .report import Home
from .snapshot import Visit

KEPT = 4
"""So many folders stay open, as a cache. A further one closes the oldest, which is then walked again."""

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
type Record = Literal[
    "none", "current", "equal_unproven", "identity_changed", "pending", "invalid"
]
"""equal_unproven: equal to its record, which can't tell it from an equal one made later. Every link."""
type HomeState = Literal["ok", "absent", "unreadable"]
type Writer = Literal["repair", "checkout", "person", "nobody"]
type Identity = tuple[int, int]
type Verdict = tuple[Match, str | None]
type Proposal = tuple[Literal["tree", "home"], Path, Identity | None, str]
"""Where the walk begins, that root as the system finds it (None: no text names one), and the name."""


# A record that names the very object in its place, whether or not it can prove that.
EQUAL: frozenset[Record] = frozenset(("current", "equal_unproven"))


@dataclass(frozen=True)
class Placement:
    home: int
    skill: str
    kind: Kind
    match: Match
    reason: str | None
    record: Record
    record_reason: str | None
    text: str | None = None
    """The link's text, letter for letter."""
    release_record: Record = "none"
    """The receipt of a placement made from a release, and the next two are about it as well."""
    release_receipt: Receipt | None = None
    key: str = ""
    """The name of its folder in both folders of receipts."""

    @property
    def writer(self) -> Writer:
        if self.release_record == "invalid":
            return "nobody"
        if (
            self.kind == "missing"
            or self.release_record in EQUAL
            or self.release_record == "pending"
        ):
            return "repair"
        if self.record == "invalid":
            return "nobody"
        return "checkout" if self.record in EQUAL else "person"


@dataclass(frozen=True)
class HomeView:
    state: HomeState
    reason: str | None = None


@dataclass(frozen=True)
class Inventory:
    homes: tuple[HomeView, ...]
    placements: tuple[Placement, ...]
    records_reason: str | None
    release_records_reason: str | None = None
    """Why the receipts of placements made from a release can't be read."""


def _ident(info: os.stat_result) -> Identity:
    return info.st_dev, info.st_ino


def standing(
    held: Receipt | None, reason: str | None, obj: ownership.Identity | None
) -> Record:
    """What a record says about the object in its place. The one place this is judged."""
    if held is None:
        return "invalid" if reason else "none"
    if held.pending is not None:
        return "pending"
    if obj is None or held.identity != obj:
        return "identity_changed"
    return "current" if held.identity.copy_id is not None else "equal_unproven"


def _names(text: str) -> list[str]:
    """The names in a link's text, as the system counts them: empty ones between slashes are none."""
    return [part for part in text.split("/") if part]


def _without(text: str, count: int) -> str:
    """A link's text without its last ``count`` names, letter for letter.

    What is left is handed to the system as it stands. Nothing in it is tidied.
    """
    rest = text.rstrip("/")
    for _ in range(count):
        rest = rest[: rest.rfind("/") + 1].rstrip("/") if "/" in rest else ""
    return rest or ("/" if text.startswith("/") else ".")


def _own_form(text: str, name: str) -> bool:
    """True for a text in the form the harness writes: ``<tree>/skills/<name>``.

    After the first ``skills`` nothing may go back up. The system would then
    go up from wherever ``skills`` led, and the tree would no longer be the
    one the text seems to name.
    """
    names = _names(text)
    return (
        len(names) >= 2
        and names[-1] == name
        and names[-2] == "skills"
        and ".." not in names[names.index("skills") :]
    )


def _recorded(known: Sequence[Receipt], text: str) -> bool:
    """True if a record of this very placement names a link by this text."""
    return any(
        held.identity.target == text
        or (
            held.pending is not None
            and held.pending.old is not None
            and held.pending.old.target == text
        )
        for held in known
    )


def _lost(failure: OSError) -> Verdict:
    """What the row says where the system itself finds nothing through a link."""
    if isinstance(failure, FileNotFoundError):
        return "target_missing", None
    if failure.errno in (errno.ENOTDIR, errno.ENAMETOOLONG):
        return "target_missing", "skill_target_path"
    if failure.errno == errno.ELOOP:
        return "target_missing", "skill_target_loop"
    return "unreadable", "skill_tree_unreadable"


def _unproved(failure: BaseException) -> Verdict:
    """What the row says where the walk without links did not reach the folder."""
    if isinstance(failure, tree.Refused):
        steps: dict[str, Verdict] = {
            "link": ("not_compared", "skill_target_relinked"),
            "not_folder": ("not_compared", "skill_tree_type"),
            "missing": ("not_compared", "skill_tree_changed"),
            "owner": ("not_compared", "skill_tree_owner"),
            "name": ("not_compared", "skill_tree_path"),
        }
        return steps.get(failure.why, ("unreadable", "skill_tree_unreadable"))
    if isinstance(failure, HarnessError):
        return "not_compared", failure.code
    if isinstance(failure, FileNotFoundError | NotADirectoryError):
        return "not_compared", "skill_tree_changed"
    return "unreadable", "skill_tree_unreadable"


# What the folders are stays so for this run. A failure of the system may pass.
def _lasts(verdict: Verdict) -> bool:
    return verdict[0] == "not_compared"


class _Unproved(Exception):
    def __init__(self, verdict: Verdict) -> None:
        super().__init__(*verdict)
        self.verdict = verdict


def records_linked(state_dir: Path) -> bool:
    """True if the records folder is reached through a link.

    The writers refuse such a folder (`presence.check`). The walk that follows
    no link must reach the folder the system finds at that path.
    """
    state = state_dir.absolute()
    top = os.open("/", tree.DIR)
    try:
        with tree.below(top, state.parts[1:]) as fd:
            walked = _ident(os.fstat(fd))
    except tree.Refused as refusal:
        return refusal.why in ("link", "name")
    finally:
        os.close(top)
    try:
        return _ident(os.stat(state_dir)) != walked
    except OSError:
        return True


class _Records:
    """The receipts of one folder. No folder means no receipts.

    The writers refuse a records folder that is reached through a link
    (`presence.check`). The listing keeps that rule: it follows no link to the
    records, reads none there and says so.
    """

    def __init__(self, state: Path, *, whole: bool) -> None:
        """``whole`` reads every receipt in one pass. Without it each is read by its own key."""
        self.state = state.absolute()
        self.reason: str | None = None
        self.index: Mapping[str, Receipt] | None = None
        """None: the receipts haven't been read yet."""
        self.unread: set[str] = set()
        try:
            if records_linked(self.state):
                self.reason = "skill_locations_invalid"
            elif whole:
                self.index = ownership.records(self.state, unread=self.unread)
        except HarnessError as failure:
            self.reason = failure.code
        except OSError:
            self.reason = "skill_io_error"

    @property
    def names(self) -> set[str]:
        return {record.skill for record in (self.index or {}).values()}

    def knows(self, key: str) -> bool:
        return key in (self.index or {}) or key in self.unread

    def held(self, path: Path) -> tuple[Receipt | None, str | None]:
        """The receipt of a destination from the one pass, or why it cannot be used.

        The file is read again only where the pass left a receipt out, for the
        reason, and where the pass itself could not run.
        """
        dest = Destination(path, self.state, path, None, "link")
        if self.index is None or dest.key in self.unread:
            try:
                return dest.read(), None
            except HarnessError as failure:
                return None, failure.code
        found = self.index.get(dest.key)
        if found is not None and found.skill != path.name:
            return None, "skill_receipt_invalid"
        return found, None


class _Survey:
    """One inventory run: what the system was asked, the folders kept open and the comparison cache."""

    def __init__(
        self,
        folders: set[Path],
        records: _Records,
        release_records: _Records,
        store: bundle.Store,
        reference: bundle.Reference,
    ) -> None:
        self.folders = folders
        self.records = records
        self.release_records = release_records
        self.store = store
        self.reference = reference
        self.spec: Manifest | None = reference.manifest
        self.visits = {False: Visit(), True: Visit(checkout=True)}
        self.compared: dict[tuple[int, int, str, bool], Verdict] = {}
        """By folder, skill and kind of source. However many placements reach a folder, it is compared once."""
        self.bundles: dict[str, Manifest | str] = {}
        """By its digest, the manifest of a bundle in the store, or why the folder isn't one."""
        self.kept: OrderedDict[
            tuple[str, Path], tuple[int, ExitStack, Identity | None]
        ] = OrderedDict()
        """Open folders, each with what closes it and the root that was walked. One can be here in both ways."""
        self.refused: dict[tuple[str, Path], Verdict] = {}
        """Why a walk refused a folder, so that it isn't walked again for each row."""
        self.found: dict[tuple[Path | None, str], Identity | None] = {}
        """What the system finds for a piece of a link's text, from the link's folder."""
        self.proposed: dict[tuple[Path | None, str], Path | None] = {}
        """The root of a tree that a text proposes for the walk."""
        self.releases: Identity | None | Literal[False] = False
        if (
            reference.manifest is not None
            and reference.release_id is not None
            and reference.root == store.root(reference.release_id)
        ):
            self.bundles[reference.release_id] = reference.manifest

    def close(self) -> None:
        while self.kept:
            _, (_, closing, _) = self.kept.popitem()
            closing.close()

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
        folder's name. A release's folder is a real folder: one that is a link
        is no bundle, whatever it leads to. One look and one small read per
        digest and run, through handles that follow no link.
        """
        if release_id not in self.bundles:
            root = self.store.root(release_id)
            try:
                if stat.S_ISLNK(os.lstat(root).st_mode):
                    raise HarnessError("skill_bundle_linked")
                self.bundles[release_id] = manifest.load(root, release_id)
            except HarnessError as failure:
                self.bundles[release_id] = failure.code
            except OSError:
                self.bundles[release_id] = "skill_manifest_missing"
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

    def finds(self, fd: int, folder: Path, piece: str) -> Identity | None:
        """The folder the system finds for a piece of a link's text, from the link's own folder."""
        key = (None if piece.startswith("/") else folder, piece)
        if key not in self.found:
            try:
                self.found[key] = _ident(os.stat(piece, dir_fd=fd))
            except OSError:
                self.found[key] = None
        return self.found[key]

    def store_at(self) -> Identity | None:
        """The store's releases folder as the system finds it. None while there is none."""
        if self.releases is False:
            try:
                self.releases = _ident(os.stat(self.store.releases))
            except OSError:
                self.releases = None
        return self.releases

    def proposes(self, folder: Path, root: str) -> Path | None:
        """The path to walk for the tree root a text names. A proposal: the walk and the system decide."""
        key = (None if root.startswith("/") else folder, root)
        if key not in self.proposed:
            try:
                self.proposed[key] = Path(
                    os.path.realpath(os.path.join(folder, root), strict=True)
                )
            except OSError:
                self.proposed[key] = None
        return self.proposed[key]

    @staticmethod
    def names(written: Path) -> Path:
        """The place the text of a link that leads nowhere names: its folder where that is found, then its last name."""
        try:
            return Path(os.path.realpath(written.parent, strict=True)) / written.name
        except OSError:
            return written

    @staticmethod
    def leads(path: Path) -> Path | None:
        """Where a link leads, as a path to show and to propose from. Asked only where the system found a folder."""
        try:
            return Path(os.path.realpath(path, strict=True))
        except OSError:
            return None

    def by_text(
        self, written: Path, name: str, text: str, known: Sequence[Receipt]
    ) -> tuple[Kind, str | None]:
        """The kind of a link that leads nowhere: read from its text and its record alone.

        Nothing is opened for it and it never reads as matching. Its folder may
        still be found, so the text is read from there.
        """
        named = self.names(written)
        release_id = self.bundle_of(named, name)
        if release_id is not None:
            if not os.path.lexists(self.store.root(release_id)):
                return "release_link", None
            issue = self.shipped_by(release_id, name)
            if issue is None:
                return "release_link", None
            return "other_link", issue
        if named.parent in self.folders:
            return "other_link", None
        if _recorded(known, text):
            if _own_form(text, name):
                return "checkout_link", None
            return "other_link", "skill_target_form"
        return "other_link", None

    def origin(
        self,
        fd: int,
        folder: Path,
        name: str,
        text: str,
        known: Sequence[Receipt],
    ) -> tuple[Kind, str | None, Proposal | None]:
        if _own_form(text, name):
            names = _names(text)
            piece = _without(text, 2)
            root: Path | None = None
            if len(names) >= 3 and DIGEST.fullmatch(names[-3]):
                store = self.store_at()
                if store is not None and store == self.finds(
                    fd, folder, _without(text, 3)
                ):
                    root = self.store.root(names[-3])
            if root is None and _recorded(known, text):
                root = self.proposes(folder, piece)
                if root is None:
                    return "checkout_link", "skill_tree_changed", None
            if root is not None:
                seen = self.finds(fd, folder, piece)
                if seen is None:
                    return "checkout_link", "skill_tree_changed", None
                proposal: Proposal = ("tree", root, seen, name)
                if root.parent == self.store.releases and DIGEST.fullmatch(root.name):
                    issue = self.shipped_by(root.name, name)
                    if issue is not None:
                        return "other_link", issue, None
                    return "release_link", None, proposal
                if root / "skills" in self.folders:
                    return "other_link", None, proposal
                return "checkout_link", None, proposal
        where = self.leads(folder / name)
        if where is not None:
            release_id = self.bundle_of(where, name)
            if release_id is not None:
                issue = self.shipped_by(release_id, name)
                if issue is not None:
                    return "other_link", issue, None
                root = self.store.root(release_id)
                return "release_link", None, ("tree", root, None, name)
            if where.parent in self.folders:
                if where.name != name:
                    return "other_link", None, None
                return "other_link", None, ("home", where.parent, None, name)
        if _recorded(known, text):
            return "other_link", "skill_target_form", None
        return "other_link", None, None

    def keeps(
        self, kind: Literal["tree", "home"], at: Path, root_seen: Identity | None
    ) -> int:
        """The open folder to step down from: a tree's ``skills`` or a listed home, walked from the top.

        Every folder on the way is the user's or root's and none is a link. A
        tree's root has to be the root the system finds for the text that
        names it, and nothing below a root that is not is opened.
        Room is made only once the folder is reached, so a refused walk closes no folder that a later row needs. That the root
        isn't the one of this text is no refusal of the folder: another text may name it rightly.
        """
        key = kind, at
        changed: Verdict = ("not_compared", "skill_tree_changed")
        if key in self.kept:
            self.kept.move_to_end(key)
            fd, _, passed = self.kept[key]
            if root_seen is not None and passed != root_seen:
                raise _Unproved(changed)
            return fd
        if key in self.refused:
            raise _Unproved(self.refused[key])
        closing = ExitStack()
        passed: Identity | None = None
        try:
            if kind == "home":
                fd = closing.enter_context(tree.directory(at, owned=True))
            else:
                with tree.directory(at, owned=True) as root:
                    passed = _ident(os.fstat(root))
                    if root_seen is not None and passed != root_seen:
                        raise _Unproved(changed)
                    fd = closing.enter_context(tree.below(root, ["skills"], owned=True))
        except (tree.Refused, HarnessError, OSError) as failure:
            closing.close()
            verdict = _unproved(failure)
            if _lasts(verdict):
                self.refused[key] = verdict
            raise _Unproved(verdict) from None
        while len(self.kept) >= KEPT:
            _, (_, oldest, _) = self.kept.popitem(last=False)
            oldest.close()
        self.kept[key] = fd, closing, passed
        return fd

    def proves(
        self, proposal: Proposal, seen: Identity, name: str, checkout: bool
    ) -> Verdict:
        kind, at, root_seen, leaf = proposal
        try:
            parent = self.keeps(kind, at, root_seen)
            with tree.below(parent, [leaf], owned=True) as folder:
                if _ident(os.fstat(folder)) != seen:
                    return "not_compared", "skill_tree_changed"
                place = (at / "skills" if kind == "tree" else at) / leaf
                return self.compare(folder, place, name, checkout)
        except _Unproved as failure:
            return failure.verdict
        except (tree.Refused, HarnessError, OSError) as failure:
            return _unproved(failure)

    def compare(self, at: int, place: Path, name: str, checkout: bool) -> Verdict:
        """Compare the folder that is open at ``at``. Everything is read below that descriptor.
        A failure of the system may pass, so that one isn't kept."""
        spec = self.spec
        assert spec is not None
        key = (*_ident(os.fstat(at)), name, checkout)
        if key in self.compared:
            return self.compared[key]
        issue = self.visits[checkout].compare(
            place, spec.release_id, spec.skills[name], bounded=True, at=at
        )
        verdict: Verdict
        if issue is None:
            verdict = "match", None
        elif issue == "skill_tree_unreadable":
            return "unreadable", issue
        elif issue == "skill_tree_leftovers":
            verdict = "not_compared", issue
        else:
            verdict = "differs", issue
        self.compared[key] = verdict
        return verdict

    def place(
        self, index: int, folder: Path, name: str, present: bool, fd: int
    ) -> Placement:
        path = folder / name
        unreadable = False
        try:
            obj = identify(path, dir_fd=fd) if present else None
        except OSError:
            obj, unreadable = None, True
        receipt, record_reason = self.records.held(path)
        record = standing(receipt, record_reason, obj)
        release_receipt, release_reason = self.release_records.held(path)
        release_record = standing(release_receipt, release_reason, obj)
        known = tuple(held for held in (receipt, release_receipt) if held is not None)

        spec = self.spec
        kind: Kind
        text: str | None = None
        verdict: Verdict | None = None
        proposal: Proposal | None = None
        seen: Identity | None = None
        if unreadable:
            kind = "other"
        elif obj is None:
            kind = "missing"
        elif obj.target is not None:
            text = obj.target
            target = folder / text
            issue: str | None
            try:
                found = os.stat(name, dir_fd=fd)
            except OSError as failure:
                kind, issue = self.by_text(target, name, text, known)
                lost = _lost(failure)
                verdict = lost[0], lost[1] or issue
            else:
                kind, issue, proposal = self.origin(fd, folder, name, text, known)
                seen = _ident(found)
                if proposal is None:
                    verdict = "not_compared", issue or "skill_target_foreign"
                elif not stat.S_ISDIR(found.st_mode):
                    verdict = "not_compared", "skill_tree_type"
        elif obj.mode == "copy":
            kind = (
                "copy"
                if any(held.identity.mode == "copy" for held in known)
                else "directory"
            )
            seen = obj.dev, obj.ino
            proposal = ("home", folder, None, name)
        else:
            kind = "other"

        match: Match
        reason: str | None = None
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
        elif verdict is not None:
            match, reason = verdict
        else:
            assert proposal is not None and seen is not None
            match, reason = self.proves(proposal, seen, name, kind == "checkout_link")
        return Placement(
            index,
            name,
            kind,
            match,
            reason,
            record,
            record_reason,
            text,
            release_record,
            release_receipt,
            ownership.key(path),
        )


def _leads_nowhere(path: Path) -> bool:
    """True where a link on the way is there and what it names is not, as on a volume that is not mounted."""
    first = next((at for at in (path, *path.parents) if os.path.lexists(at)), path)
    return first.is_symlink() and not first.exists()


def inventory(
    homes: Sequence[Home],
    *,
    state_dir: Path,
    store: bundle.Store,
    reference: bundle.Reference,
    release_state_dir: Path,
) -> Inventory:
    records = _Records(state_dir, whole=False)
    releases = _Records(release_state_dir, whole=True)
    recorded = releases.names
    shipped = set(reference.manifest.skills) if reference.manifest else set[str]()

    located: list[tuple[Home, Path | None, str | None]] = []
    for home in homes:
        try:
            located.append((home, home.skills_dir.resolve(), None))
        except OSError, RuntimeError:
            located.append((home, None, "skill_tree_path"))
    survey = _Survey(
        {folder for _, folder, _ in located if folder is not None},
        records,
        releases,
        store,
        reference,
    )

    views: list[HomeView] = []
    rows: list[Placement] = []
    try:
        for position, (home, folder, issue) in enumerate(located):
            if folder is None:
                views.append(HomeView("unreadable", issue))
                continue
            with ExitStack() as opened:
                names = set(shipped)
                names.update(
                    name
                    for name in recorded
                    if releases.knows(ownership.key(folder / name))
                )
                try:
                    seen = _ident(os.stat(home.skills_dir))
                except FileNotFoundError:
                    if _leads_nowhere(home.skills_dir):
                        lost = "skill_home_target_missing"
                        views.append(HomeView("unreadable", lost))
                        continue
                    for name in sorted(names):
                        rows.append(survey.place(position, folder, name, False, -1))
                    views.append(HomeView("absent"))
                    continue
                except OSError:
                    views.append(HomeView("unreadable", "skill_tree_unreadable"))
                    continue
                try:
                    fd = opened.enter_context(tree.directory(folder))
                    if _ident(os.fstat(fd)) != seen:
                        raise HarnessError("skill_tree_changed")
                except FileNotFoundError:
                    views.append(HomeView("unreadable", "skill_tree_changed"))
                    continue
                except HarnessError as failure:
                    views.append(HomeView("unreadable", failure.code))
                    continue
                except OSError:
                    views.append(HomeView("unreadable", "skill_tree_unreadable"))
                    continue
                for name in sorted(names):
                    rows.append(survey.place(position, folder, name, True, fd))
                views.append(HomeView("ok"))
    finally:
        survey.close()
    return Inventory(tuple(views), tuple(rows), records.reason, releases.reason)
