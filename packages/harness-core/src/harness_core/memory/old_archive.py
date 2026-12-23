"""The notes that a one-off script moved out of their folders on 21 December 2026, before the harness kept such notes in place.

They are in ``$STATE/memory/archive/run-<time>/<Claude's name for the project>/notes/``. Until they are back in their
folders, `harness memory find --archived` looks there too. Everything about that archive is in this file, so that it can go
when the archive is no longer needed.
"""

import dataclasses

from harness_core import files, paths
from harness_core.memory import stores


def parts(
    config: paths.HarnessPaths, store: stores.Store
) -> list[tuple[str, stores.Store]]:
    """What that archive has of one project: each run's name, and its folder as a store with the project's own rules."""
    root = config.memory_dir / "archive"
    if store.scope != "project" or not root.is_dir():
        return []
    found: list[tuple[str, stores.Store]] = []
    for run in sorted(root.glob("run-*")):
        folder = run / store.folder.parent.name / "notes"
        with files.open_dir_below(folder, base=config.state) as there:
            if there is not None:
                part = dataclasses.replace(
                    store, folder=folder, base=config.state, present=True
                )
                found.append((run.name, part))
    return found
