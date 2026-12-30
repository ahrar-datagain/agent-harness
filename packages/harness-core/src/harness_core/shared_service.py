from typing import Final

from harness_core.user_timer import Stays

UNIT: Final = "harness-commits.service"
COMMITS: Final = Stays(
    unit=UNIT,
    mark="# Written by `harness commits service`. A change here is overwritten.",
    about="bring every commit to one place",
    command="commits stay",
    memory="4G",
    not_ours="commits_unit_foreign",
    not_installed="commits_not_installed",
    still_on="commits_service_on",
)
unit, state = COMMITS.text, COMMITS.state
apply, remove = COMMITS.apply, COMMITS.remove
