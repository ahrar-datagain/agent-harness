"""What may be machine-wide: only a note that passes the leak scan with the private list.

Machine-wide notes go to every caller in every project, so the gate is the same when a note is written and each
time it is returned, against the private list as it is at that moment. A workspace that allows private names in
its own files (``[leak] private_names = "allow"``) does not widen it. Without a private list nothing can be
vouched for, so nothing is machine-wide.
"""

from typing import TYPE_CHECKING

from harness_core import paths

if TYPE_CHECKING:
    from harness_core import leak


def rules(config: paths.HarnessPaths) -> leak.Ruleset | None:
    """The scan every machine-wide note must pass, or ``None`` when there is no private list to screen with. A
    list that exists but cannot be read is an error, never an empty list."""
    from harness_core import leak

    try:
        private = leak.Denylist.load(config.leak_denylist)
    except leak.LeakError as exc:
        if exc.code != "leak_denylist_missing":
            raise
        return None
    if private.literal_count + private.regex_count == 0:
        return None
    return leak.Ruleset.local(private)


def hits(ruleset: leak.Ruleset, rel: str, data: bytes) -> list[leak.Hit]:
    """Findings in a note and in its file name. Line 1 is the name; the note's own lines follow from 2."""
    from harness_core import leak

    named = rel.encode("utf-8", "surrogateescape") + b"\n"
    return list(leak.scan_text(ruleset, named + data, path="note").hits)
