"""TypeScript 7, which finds who uses something in the screens: one version, in a folder of the harness and in nobody's path.

Each installation ends with fetching it (`harness_cli.always`), and nothing else does. No package index for Python has it, so it comes
from its makers: the one program for this kind of machine, which needs nothing else, and exactly the one that was tried here."""

import platform
import shutil
import tarfile
import tempfile
from pathlib import Path
from typing import Final

from harness_core import fetched, paths
from harness_core.errors import HarnessError

VERSION: Final = "7.1.2"
_FROM: Final = "https://registry.npmjs.org/@typescript/typescript-{0}/-/typescript-{0}-{1}.tgz"  # fmt: skip
# harness: allow-secret these are checksums that anybody can read in the package's own page
_SUMS: Final = {
    ("Linux", "x86_64"): ("linux-x64", "2d2bff26d3793961426e9b51381525aa019a605d5fee817c8c30afad988621440965911f09623a40f5735772ffa3c6add0f6af3d2ceb8d585f50f76926f83472"),
    ("Linux", "aarch64"): ("linux-arm64", "cead246047890b6dc37e01aa87c9aec4e2440213716d6a6c1e98f3d6249ec7bb0eee65f9b4666c2cf9881903bb22424f41834bc524115f8147a6f1f4f78b93d7"),
    ("Darwin", "arm64"): ("darwin-arm64", "44e56087c76d8a9a1910f17ff624f42978e649862a12f264134959d38842397b8933b69a664fdcaa8ae48d34f14e0e5f94d3668139229c830a2eca3bc6ca9000"),
    ("Darwin", "x86_64"): ("darwin-x64", "33a958a8ffd1464fd1eea842d7fd70e76f536bd8fec4f98f0b4ed556a25f7cf443712795ea06a916edf3ea4a63bfca6de43dee9238e89c6ece67eea569ae00f5"),
}  # fmt: skip


def _folder(config: paths.HarnessPaths) -> Path:
    return config.data / f"typescript-{VERSION}"


def program(config: paths.HarnessPaths) -> Path | None:
    there = _folder(config) / "lib/tsc"
    return there if there.is_file() else None


def fetch(config: paths.HarnessPaths) -> None:
    """Fetched if it isn't there yet, and refused if one bit of it is another. An older version goes afterwards."""
    if program(config):
        return
    if (platform.system(), platform.machine()) not in _SUMS:
        raise HarnessError("typescript_not_for_this_machine")
    kind, digest = _SUMS[platform.system(), platform.machine()]
    config.data.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=config.data, prefix="typescript-new-") as made:
        archive = Path(made, "archive")
        try:
            good = fetched.genuine(_FROM.format(kind, VERSION), archive, "sha512", digest)  # fmt: skip
        except OSError:
            raise HarnessError("typescript_not_fetched") from None
        if not good:
            raise HarnessError("typescript_not_genuine")
        with tarfile.open(archive) as packed:
            packed.extractall(made, filter="data")
        Path(made, "package").rename(_folder(config))
    for old in config.data.glob("typescript-7.*"):
        if old != _folder(config):
            shutil.rmtree(old, ignore_errors=True)
