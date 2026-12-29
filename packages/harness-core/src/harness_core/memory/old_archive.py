import dataclasses

from harness_core import files, paths
from harness_core.memory import stores


def parts(
    config: paths.HarnessPaths, store: stores.Store
) -> list[tuple[str, stores.Store]]:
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
