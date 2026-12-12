"""Offline preflight for a commit before it leaves the checkout."""

from pathlib import Path

from harness_core import leak


def resources_match(source: Path, installed: Path) -> bool:
    """Compare packaged data with the release tree, including every input slice."""

    def resources(root: Path) -> dict[Path, bytes]:
        paths = [
            root / "skills/budgets.toml",
            root / "matrix/cases.json",
            root / "matrix/inventory.json",
            *(root / "matrix/inputs").glob("*.json"),
        ]
        result: dict[Path, bytes] = {}
        for path in paths:
            if path.resolve() != path.absolute() or not path.is_file():
                raise ValueError
            result[path.relative_to(root)] = path.read_bytes()
        return result

    try:
        return resources(source) == resources(installed)
    except OSError, ValueError:
        return False


def scan_outputs(
    rules: leak.Ruleset, tree: Path, wheels: tuple[Path, ...]
) -> tuple[leak.Hit, ...]:
    hits = list(leak.scan_tree(rules, tree).hits)
    for wheel in wheels:
        hits.extend(leak.scan_archive(rules, wheel, path=wheel.name).hits)
    return tuple(hits)
