"""What every provider home holds for each skill the harness knows. Reads only.

Nothing here creates a folder, takes a lock, probes a volume or makes a key.
One pass lists each home and one pass lists each folder of receipts. A link
that leads somewhere unrelated is reported and never opened.

Receipts live in two folders: one for placements made from a checkout and one
for placements made from an installed release. A placement can have a receipt
in both only while it is being moved from the first kind to the second, and
`phase` reads from the two where that move stands.

The same pass says which bundles in the store are needed. A step that prunes
bundles takes its list from `Inventory.bundles` and from nowhere else.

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
import time
from collections import Counter, OrderedDict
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
# Folders reached by a walk from the top stay open while rows need them, the
# most recently used last. A fifth closes the oldest, so a thousand trees
# never hold a thousand descriptors. It is a cache and no limit: a tree whose
# folder was closed is walked again.
KEPT = 4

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
type Phase = Literal[
    "none", "stopped", "open", "closing", "undoing", "conflict", "leftover"
]
type Writer = Literal["repair", "move", "person", "nobody"]
type Show = Callable[[Path], str]
type Label = Callable[[str], str]
# A link's text and the place it names, made fit to show.
type Written = Callable[[str, Path], str]
type Identity = tuple[int, int]
type Verdict = tuple[Match, str | None]
# Where to walk to prove a place: a tree's root with the root the system found
# for the text (None where no text names it), or a listed home's folder. Then
# the name to open there.
type Proposal = tuple[Literal["tree", "home"], Path, Identity | None, str]


# A record that names the very object in its place, whether or not it can prove that.
EQUAL: frozenset[Record] = frozenset(("current", "equal_unproven"))
# A move in one of these is not closed: its home gets no other write meanwhile.
UNFINISHED: frozenset[Phase] = frozenset(
    ("stopped", "open", "closing", "undoing", "conflict")
)


def phase(
    obj: ownership.Identity | None, old: Receipt | None, new: Receipt | None
) -> Phase:
    """Where a placement stands in a move from a checkout to a release.

    Read from the object in the home and its two receipts, and from nothing
    else: ``old`` is the receipt of the checkout placement, ``new`` the one in
    the release folder. This is the one definition. The inventory shows it, a
    repair keeps out of a home where a move is unfinished, and the move decides
    its next step by it.

    An unfinished receipt belongs to a move if it displaces an object and names
    no earlier release. An ordinary placement from a release displaces nothing
    or something an earlier release placed, and then it names that release. No
    path is read for this, and no link's text.

    stopped   the release receipt is prepared and the home still shows the
              object that was there
    open      moved, and the way back is whole: the displaced object is parked
    closing   the parked object is being discarded
    undoing   the way back was taken, and what the move had placed is still parked
    conflict  the home shows neither object
    leftover  closed, with the checkout receipt still to be removed
    """
    if new is None:
        return "none"
    plan = new.pending
    if plan is None:
        if old is None or old.pending is not None:
            return "none"
        return "leftover" if obj == new.identity else "none"
    if plan.old is None or plan.previous_pin is not None:
        return "none"
    if plan.aborting:
        return "undoing"
    if obj == new.identity:
        return "open" if plan.quarantine is None else "closing"
    if obj == plan.old and plan.quarantine is None:
        return "undoing" if plan.phase == "returning" else "stopped"
    return "conflict"


def whose(now: Phase, there: bool, record: Record, release_record: Record) -> Writer:
    """Who alone may write in a place in an agent's folder. Every writer asks this and nothing else.

    ``there`` is whether anything stands in the place. The two words are what
    the checkout's record and the release's record say about it.

    move     it is in a move that is not closed, or its record says that it
             was made from a checkout
    repair   its record says that it was made from a release, also where that
             was interrupted, or nothing stands there
    nobody   the record that would say it cannot be read
    person   something stands there that no record proves is the harness's own
    """
    if now in UNFINISHED:
        return "move"
    if release_record == "invalid":
        return "nobody"
    if not there or release_record in EQUAL or release_record == "pending":
        return "repair"
    if record == "invalid":
        return "nobody"
    return "move" if record in EQUAL else "person"


def stamp(seconds: float | None) -> str | None:
    """A time for a document: UTC to the second."""
    if seconds is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def _document(
    state: Record, reason: str | None, held: Receipt | None, pin: str | None
) -> dict[str, object]:
    return {
        "state": state,
        "reason": reason,
        "mode": held.identity.mode if held else None,
        "checkout": held.checkout if held else None,
        "release_id": held.release_id if held else None,
        "pins_reference": held.release_id == pin if held and pin else None,
    }


@dataclass(frozen=True)
class Placement:
    home: int
    skill: str
    kind: Kind
    # The place the link's text names, as written from the link's own folder.
    target: Path | None
    # The folder the system finds through the link. None where it finds none.
    resolves_to: Path | None
    release_id: str | None
    match: Match
    reason: str | None
    record: Record
    record_reason: str | None
    receipt: Receipt | None
    # The link's text, letter for letter.
    text: str | None = None
    # The same three for the receipt of a placement made from a release.
    release_record: Record = "none"
    release_reason: str | None = None
    release_receipt: Receipt | None = None
    # The name of this placement's folder in either folder of receipts.
    key: str = ""
    move: Phase = "none"
    # When the release receipt of an unfinished move was written. A receipt
    # carries no time of its own, so this is the time of its file.
    moved_at: float | None = None

    @property
    def writer(self) -> Writer:
        return whose(
            self.move, self.kind != "missing", self.record, self.release_record
        )

    def to_dict(
        self, pin: str | None, show: Show, label: Label, written: Written | None = None
    ) -> dict[str, object]:
        literal: str | None = None
        if self.text is not None and self.target is not None:
            # Without a screen for the text itself, the place it names is shown instead.
            literal = written(self.text, self.target) if written else show(self.target)
        return {
            "home": self.home,
            "skill": label(self.skill),
            "kind": self.kind,
            "target": show(self.target) if self.target else None,
            "link_text": literal,
            "resolves_to": show(self.resolves_to) if self.resolves_to else None,
            "release_id": self.release_id,
            "bundle": self.match,
            "reason": self.reason,
            "receipt": _document(self.record, self.record_reason, self.receipt, pin),
            "release_receipt": _document(
                self.release_record, self.release_reason, self.release_receipt, pin
            ),
            "move": {"phase": self.move, "since": stamp(self.moved_at)},
        }


@dataclass(frozen=True)
class BundleUse:
    """One bundle's place in the store and everything known to need it."""

    release_id: str
    installed: bool
    # Links in the listed homes that lead into it.
    links: int
    # Settled receipts that need it, whichever homes are listed: a release
    # receipt that pins it, and any receipt whose link leads into it.
    receipts: int
    # Unfinished receipts that name it: a placement in flight, or a move not yet
    # closed, whose way on and way back both need the bundle.
    pending: int
    # False where that name in the store is a link or a file: no bundle at all.
    folder: bool = True

    @property
    def in_use(self) -> bool:
        return self.installed or bool(self.links or self.receipts or self.pending)

    def to_dict(self) -> dict[str, object]:
        return {
            "release_id": self.release_id,
            "installed": self.installed,
            "links": self.links,
            "receipts": self.receipts,
            "pending": self.pending,
            "folder": self.folder,
            "in_use": self.in_use,
        }


@dataclass(frozen=True)
class HomeView:
    home: Home
    state: HomeState
    reason: str | None = None
    placements: int = 0
    # None where the folder was not listed, so nothing in it was counted.
    unnamed: int | None = 0
    # The folder itself, reached without a link and proven to be the one the
    # system finds at the home's path. None where it was not.
    folder: Path | None = None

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
    # Why the receipts of placements made from a release could not be read.
    release_records_reason: str | None = None
    # Every bundle's name in the store. None where only the release's skills were asked about.
    bundles: tuple[BundleUse, ...] | None = None
    bundles_reason: str | None = None
    # False when a receipt, a folder of receipts or a home could not be read:
    # a bundle listed as not in use may then still be needed.
    bundles_certain: bool = True

    @property
    def open_moves(self) -> tuple[int, float | None]:
        """How many placements are in a move that is not closed, and since when the oldest."""
        times = [row.moved_at for row in self.placements if row.move in UNFINISHED]
        known = [at for at in times if at is not None]
        return len(times), min(known, default=None)

    def to_dict(
        self, show: Show, label: Label, written: Written | None = None
    ) -> dict[str, object]:
        pin = self.reference.release_id if self.reference.manifest else None
        rows = self.placements
        count, oldest = self.open_moves
        return {
            "schema": SCHEMA,
            "reference": self.reference.to_dict(),
            "records_reason": self.records_reason,
            "release_records_reason": self.release_records_reason,
            "homes": [view.to_dict(label) for view in self.homes],
            "placements": [row.to_dict(pin, show, label, written) for row in rows],
            "summary": {
                "placements": len(rows),
                "kinds": dict(sorted(Counter(row.kind for row in rows).items())),
                "bundle": dict(sorted(Counter(row.match for row in rows).items())),
                "receipts": dict(sorted(Counter(row.record for row in rows).items())),
                "release_receipts": dict(
                    sorted(Counter(row.release_record for row in rows).items())
                ),
            },
            "open_moves": {"count": count, "oldest": stamp(oldest)},
            "bundles": None
            if self.bundles is None
            else {
                "reason": self.bundles_reason,
                "certain": self.bundles_certain,
                "listed": [use.to_dict() for use in self.bundles],
            },
            "census": None
            if self.entries_listed is None
            else {
                "entries_listed": self.entries_listed,
                "records_read": self.records_read,
            },
            "hashed_files": self.hashed_files,
        }


def _ident(info: os.stat_result) -> Identity:
    return info.st_dev, info.st_ino


def _key(folder: Path, name: str) -> str:
    """The receipt folder name of a destination. It depends on the path alone."""
    path = folder / name
    return Destination(path, path, path, None, "link").key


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


def _plain(name: str) -> bool:
    try:
        safe_name(name, what="skill")
    except HarnessError:
        return False
    return True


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
            # The system saw a folder there a moment ago.
            "missing": ("not_compared", "skill_tree_changed"),
            "owner": ("not_compared", "skill_tree_owner"),
            "name": ("not_compared", "skill_tree_path"),
        }
        return steps.get(failure.why, ("unreadable", "skill_tree_unreadable"))
    if isinstance(failure, HarnessError):
        return "not_compared", failure.code
    if isinstance(failure, FileNotFoundError | NotADirectoryError):
        # The path proposed for the walk is not made of the folders themselves.
        return "not_compared", "skill_tree_changed"
    return "unreadable", "skill_tree_unreadable"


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
        # Missing, or something that is no folder: the pass over the records says so itself.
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

    def __init__(self, state: Path | None, *, whole: bool) -> None:
        """``whole`` reads every receipt in one pass. Without it each is read by its own key."""
        self.state = state.absolute() if state is not None else None
        self.reason: str | None = None
        # None until the one pass over the receipts has succeeded.
        self.index: Mapping[str, Receipt] | None = {} if state is None else None
        self.unread: set[str] = set()
        if self.state is None:
            return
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

    @property
    def read(self) -> int:
        return len(self.index or {}) + len(self.unread)

    def knows(self, key: str) -> bool:
        return key in (self.index or {}) or key in self.unread

    def held(self, path: Path) -> tuple[Receipt | None, str | None]:
        """The receipt of a destination from the one pass, or why it cannot be used.

        The file is read again only where the pass left a receipt out, for the
        reason, and where the pass itself could not run.
        """
        if self.state is None:
            return None, None
        dest = Destination(path, self.state, path, None, "link")
        if self.index is None or dest.key in self.unread:
            try:
                return dest.read({}), None
            except HarnessError as failure:
                return None, failure.code
        found = self.index.get(dest.key)
        if found is not None and found.skill != path.name:
            return None, "skill_receipt_invalid"
        return found, None

    def written(self, path: Path) -> float | None:
        """When the receipt of a destination was last written, if it can be told."""
        if self.state is None:
            return None
        dest = Destination(path, self.state, path, None, "link")
        try:
            with ownership.receipt_folder(dest.private) as fd:
                if fd is None:
                    return None
                return os.stat(
                    dest.receipt.name, dir_fd=fd, follow_symlinks=False
                ).st_mtime
        except OSError, HarnessError:
            return None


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
        # One comparison per folder, however many placements reach it.
        self.compared: dict[tuple[int, int, str, bool], Verdict] = {}
        # Per digest: the manifest of the store's bundle of that name, or why the
        # folder of that name is not that bundle.
        self.bundles: dict[str, Manifest | str] = {}
        # Folders walked from the top and kept open, with what closes each and
        # the identity of the tree root the walk passed.
        # A folder may be reached both ways, as a listed home and as the
        # ``skills`` of a tree. Each way is walked and kept on its own.
        self.kept: OrderedDict[
            tuple[str, Path], tuple[int, ExitStack, Identity | None]
        ] = OrderedDict()
        # Why a walk refused a folder, so it is not walked again for every row.
        self.refused: dict[tuple[str, Path], Verdict] = {}
        # What the system finds for a piece of a link's text, from the link's folder.
        self.found: dict[tuple[Path | None, str], Identity | None] = {}
        # The tree root each root text proposes for the walk.
        self.proposed: dict[tuple[Path | None, str], Path | None] = {}
        self.releases: Identity | None | Literal[False] = False
        if (
            reference.manifest is not None
            and reference.release_id is not None
            and reference.root == store.root(reference.release_id)
        ):
            # The reference was verified whole before this run began.
            self.bundles[reference.release_id] = reference.manifest

    def close(self) -> None:
        while self.kept:
            _, (_, closing, _) = self.kept.popitem()
            closing.close()

    # --- what the harness knows, by name -------------------------------------------------------------------------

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

    def previewed(self, where: Path, name: str) -> bool:
        """True for this skill's folder in the tree given as the reference with ``--release-root``."""
        found = self.reference
        return (
            found.source == "candidate"
            and found.root is not None
            and where == found.root / "skills" / name
        )

    # --- what the system is asked ----------------------------------------------------------------------------------

    def finds(self, fd: int | None, folder: Path, piece: str) -> Identity | None:
        """The folder the system finds for a piece of a link's text, from the link's own folder.

        ``fd`` is that folder, open. A piece that starts at the root needs none.
        """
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

    # --- which kind of link, and where to walk to prove it --------------------------------------------------------

    def by_text(
        self, written: Path, name: str, text: str, known: Sequence[Receipt]
    ) -> tuple[Kind, str | None, str | None]:
        """The kind of a link that leads nowhere: read from its text and its record alone.

        Nothing is opened for it and it never reads as matching. Its folder may
        still be found, so the text is read from there.
        """
        named = self.names(written)
        release_id = self.bundle_of(named, name)
        if release_id is not None:
            # A bundle that is gone altogether is named by the link's text alone.
            # While its folder is there its manifest is asked.
            if not os.path.lexists(self.store.root(release_id)):
                return "release_link", release_id, None
            issue = self.shipped_by(release_id, name)
            if issue is None:
                return "release_link", release_id, None
            return "other_link", None, issue
        if named.parent in self.folders:
            return "other_link", None, None
        if _recorded(known, text):
            if _own_form(text, name):
                return "checkout_link", None, None
            return "other_link", None, "skill_target_form"
        if self.previewed(named, name):
            return "checkout_link", None, None
        return "other_link", None, None

    def origin(
        self,
        fd: int,
        folder: Path,
        name: str,
        text: str,
        known: Sequence[Receipt],
    ) -> tuple[Kind, str | None, str | None, Proposal | None]:
        """Where a link comes from, and where to walk to prove it, before anything it leads to is opened.

        Returns the kind, the bundle's digest, for a link that is not read the
        reason, and the proposal to prove. A text that names the store's own
        folder for a release is judged first, by that name. Then the record of
        this very placement, by the text it names. Then where the link leads:
        a verified bundle, the tree given as the reference, another listed
        folder. What a place looks like proves nothing, so every other link is
        some other link.
        """
        if _own_form(text, name):
            names = _names(text)
            piece = _without(text, 2)
            root: Path | None = None
            if len(names) >= 3 and DIGEST.fullmatch(names[-3]):
                store = self.store_at()
                if store is not None and store == self.finds(
                    fd, folder, _without(text, 3)
                ):
                    # The text names the store's folder for that release, however
                    # it gets to the store. That folder has to be the release itself.
                    root = self.store.root(names[-3])
            if root is None and _recorded(known, text):
                root = self.proposes(folder, piece)
                if root is None:
                    return "checkout_link", None, "skill_tree_changed", None
            if root is not None:
                seen = self.finds(fd, folder, piece)
                if seen is None:
                    # The system found the folder through the link and not its tree.
                    return "checkout_link", None, "skill_tree_changed", None
                proposal: Proposal = ("tree", root, seen, name)
                # The kind follows the folders the walk will pass, not the letters of the text.
                if root.parent == self.store.releases and DIGEST.fullmatch(root.name):
                    issue = self.shipped_by(root.name, name)
                    if issue is not None:
                        return "other_link", None, issue, None
                    return "release_link", root.name, None, proposal
                if root / "skills" in self.folders:
                    return "other_link", None, None, proposal
                return "checkout_link", None, None, proposal
        where = self.leads(folder / name)
        if where is not None:
            release_id = self.bundle_of(where, name)
            if release_id is not None:
                issue = self.shipped_by(release_id, name)
                if issue is not None:
                    return "other_link", None, issue, None
                root = self.store.root(release_id)
                return "release_link", release_id, None, ("tree", root, None, name)
            if where.parent in self.folders:
                # Another listed folder's own entry. Under this skill's name it is a
                # placement the listing compares in its own right.
                if where.name != name:
                    return "other_link", None, None, None
                return "other_link", None, None, ("home", where.parent, None, name)
            if self.previewed(where, name):
                root = where.parent.parent
                return "checkout_link", None, None, ("tree", root, None, name)
        if _recorded(known, text):
            return "other_link", None, "skill_target_form", None
        return "other_link", None, None, None

    def known_link(self, fd: int, folder: Path, name: str) -> bool:
        """True if a link under a name nothing else knows leads to that skill in a verified bundle or the reference tree.

        The system is asked first. A manifest is read only for a bundle whose
        folder is there.
        """
        try:
            text = os.readlink(name, dir_fd=fd)
        except OSError:
            return False
        there = True
        try:
            os.stat(name, dir_fd=fd)
        except OSError:
            there = False
        where = self.leads(folder / name) if there else self.names(folder / text)
        if where is None:
            return False
        release_id = self.bundle_of(where, name)
        if release_id is not None:
            if not there and not os.path.lexists(self.store.root(release_id)):
                return False
            return self.shipped_by(release_id, name) is None
        return self.previewed(where, name)

    # --- the walk without links, and the comparison through it -----------------------------------------------------

    def keeps(
        self, kind: Literal["tree", "home"], at: Path, root_seen: Identity | None
    ) -> int:
        """The open folder to step down from: a tree's ``skills`` or a listed home, walked from the top.

        Every folder on the way is the user's or root's and none is a link. A
        tree's root has to be the root the system finds for the text that
        names it, and nothing below a root that is not is opened.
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
                        # This text's own matter: another text may name this root rightly.
                        raise _Unproved(changed)
                    fd = closing.enter_context(tree.below(root, ["skills"], owned=True))
        except (tree.Refused, HarnessError, OSError) as failure:
            closing.close()
            verdict = _unproved(failure)
            if verdict[0] == "not_compared":
                # What the folders are stays so for this run. A failure of the
                # system may pass, so the next row tries again.
                self.refused[key] = verdict
            raise _Unproved(verdict) from None
        # Room is made only once the folder is reached, so a walk that is refused
        # closes no folder that a later row steps down from.
        while len(self.kept) >= KEPT:
            _, (_, oldest, _) = self.kept.popitem(last=False)
            oldest.close()
        self.kept[key] = fd, closing, passed
        return fd

    def proves(
        self, proposal: Proposal, seen: Identity, name: str, checkout: bool
    ) -> tuple[Verdict, Path | None]:
        """Reach the proposed folder without following a link, and compare it if it is the folder that was seen.

        Returns what the row says and, where the folder was reached and is the
        one seen, its place.
        """
        kind, at, root_seen, leaf = proposal
        try:
            parent = self.keeps(kind, at, root_seen)
            with tree.below(parent, [leaf], owned=True) as folder:
                if _ident(os.fstat(folder)) != seen:
                    # Not the folder the system finds through the link.
                    return ("not_compared", "skill_tree_changed"), None
                place = (at / "skills" if kind == "tree" else at) / leaf
                return self.compare(folder, place, name, checkout), place
        except _Unproved as failure:
            return failure.verdict, None
        except (tree.Refused, HarnessError, OSError) as failure:
            return _unproved(failure), None

    def compare(self, at: int, place: Path, name: str, checkout: bool) -> Verdict:
        """Compare the folder that is open at ``at``. Everything is read below that descriptor."""
        spec = self.spec
        assert spec is not None
        key = (*_ident(os.fstat(at)), name, checkout)
        if key in self.compared:
            return self.compared[key]
        # Bounded: a folder larger than the release stops the walk where that is certain.
        issue = self.visits[checkout].compare(
            place, spec.release_id, spec.skills[name], bounded=True, at=at
        )
        verdict: Verdict
        if issue is None:
            verdict = "match", None
        elif issue == "skill_tree_unreadable":
            # A failure of the system may pass, so the next placement that
            # reaches this folder has it read again, as `keeps` does for a walk.
            return "unreadable", issue
        elif issue == "skill_tree_leftovers":
            # Stopped before the end, so whether it matches is not known.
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
        move = phase(obj, receipt, release_receipt)
        moved_at = self.release_records.written(path) if move in UNFINISHED else None

        spec = self.spec
        compared = spec is not None and name in spec.skills
        kind: Kind
        target: Path | None = None
        text: str | None = None
        where: Path | None = None
        release_id: str | None = None
        # What the row says where nothing is compared, and the folder to prove where something is.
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
                # The system follows the link. Its answer stands, whatever the text looks like.
                found = os.stat(name, dir_fd=fd)
            except OSError as failure:
                kind, release_id, issue = self.by_text(target, name, text, known)
                lost = _lost(failure)
                verdict = lost[0], lost[1] or issue
            else:
                kind, release_id, issue, proposal = self.origin(
                    fd, folder, name, text, known
                )
                seen = _ident(found)
                if proposal is None:
                    # Not ours to open, and the reason says why.
                    verdict = "not_compared", issue or "skill_target_foreign"
                elif not stat.S_ISDIR(found.st_mode):
                    verdict = "not_compared", "skill_tree_type"
                if verdict is not None or not compared:
                    where = self.leads(path)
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
            (match, reason), proved = self.proves(
                proposal, seen, name, kind == "checkout_link"
            )
            if text is not None:
                where = proved or self.leads(path)
        return Placement(
            index,
            name,
            kind,
            target,
            where,
            release_id,
            match,
            reason,
            record,
            record_reason,
            receipt,
            text,
            release_record,
            release_reason,
            release_receipt,
            _key(folder, name),
            move,
            moved_at,
        )

    # --- what still needs a bundle --------------------------------------------------------------------------------

    def names_bundle(self, target: str, name: str) -> str | None:
        """The bundle a recorded link leads into, by its text: the store's folder for it, however the text gets there.

        The harness writes a text from the root. One that starts elsewhere
        belongs to a folder a receipt does not name, and is no text of ours.
        """
        names = _names(target)
        if (
            not target.startswith("/")
            or not _own_form(target, name)
            or len(names) < 3
            or not DIGEST.fullmatch(names[-3])
        ):
            return None
        store = self.store_at()
        found = self.finds(None, Path("/"), _without(target, 3))
        return names[-3] if store is not None and store == found else None

    def needed(self, record: Receipt, pins: bool) -> set[str]:
        """Every bundle a receipt needs: the one it pins, the one its link leads
        into and, while it is unfinished, what going back would restore.

        ``pins``: the receipt was made from a release. One made from a checkout
        carries that checkout's digest, which names no bundle even when equal.
        """
        ids = {record.release_id} if pins else set[str]()
        targets = [record.identity.target]
        plan = record.pending
        if plan is not None:
            if pins and plan.previous_pin is not None:
                ids.add(plan.previous_pin)
            for earlier in (plan.old, plan.previous_identity):
                if earlier is not None:
                    targets.append(earlier.target)
        for target in targets:
            found = self.names_bundle(target, record.skill) if target else None
            if found is not None:
                ids.add(found)
        return ids

    def uses(
        self, rows: Sequence[Placement], installed: str | None
    ) -> tuple[tuple[BundleUse, ...], str | None]:
        """Each bundle in the store with what needs it. One listing of the store."""
        try:
            with (
                tree.directory(self.store.releases, owned=True) as fd,
                os.scandir(fd) as found,
            ):
                folders = {
                    entry.name: entry.is_dir(follow_symlinks=False)
                    for entry in found
                    if DIGEST.fullmatch(entry.name)
                }
        except FileNotFoundError:
            return (), None
        except HarnessError as failure:
            return (), failure.code
        except OSError:
            return (), "skill_tree_unreadable"
        links = Counter(row.release_id for row in rows if row.release_id)
        settled: Counter[str] = Counter()
        pending: Counter[str] = Counter()
        for records, pins in ((self.records, False), (self.release_records, True)):
            for record in (records.index or {}).values():
                (pending if record.pending else settled).update(
                    self.needed(record, pins)
                )
        return tuple(
            BundleUse(
                name,
                name == installed,
                links[name],
                settled[name],
                pending[name],
                folders[name],
            )
            for name in sorted(folders)
        ), None


def inventory(
    homes: Sequence[Home],
    *,
    state_dir: Path,
    store: bundle.Store,
    reference: bundle.Reference,
    release_state_dir: Path | None = None,
    installed: str | None = None,
    census: bool = True,
) -> Inventory:
    """List every placement of every known skill in the given homes, changing nothing.

    A skill is known if the reference release ships it, if a receipt in either
    folder names it, or if a home entry links to it in a verified bundle or in
    the tree given as the reference. Everything else in a home is counted and
    never named.

    That is a census: it lists each home and reads every record once, and says
    how many of each. With ``census=False`` only the skills the reference ships
    are asked about, and those a release placed here before. Each is asked for
    by its own name in each home, and its checkout record by its own key. No
    home is listed and no pass over the checkout records is made. The records
    in ``release_state_dir`` are read whole, because they alone tell of a skill
    that a later release dropped: that folder holds one for each placement the
    harness made from a release and nothing else. So the work is that of the
    release's skills and of those placements, whatever else lies in a home.
    Nothing else is named or counted then, and the store is not listed.

    ``installed`` is the digest of the installed release's bundle when the
    reference is another tree. It only marks that bundle as in use.
    """
    both = (
        _Records(state_dir, whole=census),
        _Records(release_state_dir, whole=True),
    )
    recorded = both[0].names | both[1].names
    shipped = set(reference.manifest.skills) if reference.manifest else set[str]()

    located: list[tuple[Home, Path | None, str | None]] = []
    for home in homes:
        try:
            located.append((home, home.skills_dir.resolve(), None))
        except OSError, RuntimeError:
            located.append((home, None, "skill_tree_path"))
    survey = _Survey(
        {folder for _, folder, _ in located if folder is not None},
        *both,
        store,
        reference,
    )

    views: list[HomeView] = []
    rows: list[Placement] = []
    listed = 0
    uses: tuple[BundleUse, ...] | None = None
    uses_reason: str | None = None
    try:
        for position, (home, folder, issue) in enumerate(located):
            if folder is None:
                views.append(HomeView(home, "unreadable", issue))
                continue
            with ExitStack() as opened:
                # The folder's place was worked out above, once. That is a
                # proposal too: the walk without links has to reach the folder
                # the system finds at the home's own path.
                try:
                    seen = _ident(os.stat(home.skills_dir))
                except FileNotFoundError:
                    views.append(HomeView(home, "absent"))
                    continue
                except OSError:
                    views.append(HomeView(home, "unreadable", "skill_tree_unreadable"))
                    continue
                try:
                    fd = opened.enter_context(tree.directory(folder))
                    if _ident(os.fstat(fd)) != seen:
                        raise HarnessError("skill_tree_changed")
                except FileNotFoundError:
                    # The system finds the home and the walk does not: not the same place.
                    views.append(HomeView(home, "unreadable", "skill_tree_changed"))
                    continue
                except HarnessError as failure:
                    views.append(HomeView(home, "unreadable", failure.code))
                    continue
                except OSError:
                    views.append(HomeView(home, "unreadable", "skill_tree_unreadable"))
                    continue
                names = set(shipped)
                names.update(
                    name
                    for name in recorded
                    if any(records.knows(_key(folder, name)) for records in both)
                )
                if not census:
                    for name in sorted(names):
                        rows.append(survey.place(position, folder, name, True, fd))
                    views.append(HomeView(home, "ok", None, len(names), None, folder))
                    continue
                # The one pass over a home: each name and whether it is a link.
                # Names and listed types only, so an entry the harness does not
                # know costs no further look.
                try:
                    with os.scandir(fd) as found:
                        entries = {entry.name: entry.is_symlink() for entry in found}
                except OSError:
                    # Opened and not listed, as when no descriptor is left for the listing.
                    views.append(HomeView(home, "unreadable", "skill_tree_unreadable"))
                    continue
                listed += len(entries)
                for name, link in entries.items():
                    if name in names or not _plain(name):
                        continue
                    key = _key(folder, name)
                    if (
                        name in recorded
                        or any(records.knows(key) for records in both)
                        or (link and survey.known_link(fd, folder, name))
                    ):
                        names.add(name)
                for name in sorted(names):
                    rows.append(
                        survey.place(position, folder, name, name in entries, fd)
                    )
                named = sum(1 for name in names if name in entries)
                views.append(
                    HomeView(home, "ok", None, len(names), len(entries) - named, folder)
                )
        if census:
            if installed is None and reference.source == "installed":
                installed = reference.release_id
            uses, uses_reason = survey.uses(rows, installed)
    finally:
        survey.close()
    hashed = sum(visit.hashed_files for visit in survey.visits.values())
    return Inventory(
        reference,
        tuple(views),
        tuple(rows),
        both[0].reason,
        hashed,
        listed if census else None,
        both[0].read + both[1].read if census else None,
        both[1].reason,
        uses,
        uses_reason,
        uses_reason is None
        and all(records.index is not None and not records.unread for records in both)
        and all(view.state != "unreadable" for view in views),
    )
