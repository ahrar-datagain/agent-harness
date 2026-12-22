"""host.toml: what one machine says about itself. Each part belongs to the module that reads it."""

import tomllib
from typing import Any, Final

from harness_core import paths, project
from harness_core.errors import HarnessError

# Whoever adds a part to the file adds its name here. A name that is not known is most likely a misspelled one,
# and passing over it would mean the defaults without a word.
PARTS: Final = ("machines", "report", "room")


def settings(config: paths.HarnessPaths) -> dict[str, Any]:
    """Every part of the file by its name. Empty without the file."""
    source = project.regular(config.host_toml)
    if source is None:
        return {}
    try:
        found = tomllib.loads(source.raw.decode("utf-8"))
    except UnicodeDecodeError, tomllib.TOMLDecodeError:
        why = {"reason": "not_readable_as_toml"}
        raise HarnessError("host_settings_invalid", detail=why) from None
    if found.keys() - set(PARTS):
        why = {"reason": "unknown_part", "known": ".".join(PARTS)}
        raise HarnessError("host_settings_invalid", detail=why)
    return found
