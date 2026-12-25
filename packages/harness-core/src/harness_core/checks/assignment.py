"""Check that every selected resource belongs to the claimed tenant, project and unit."""

import re
from dataclasses import dataclass
from typing import Literal


def _opaque(value: object) -> bool:
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


@dataclass(frozen=True)
class Resource:
    """One opaque resource selected by the claims index, with its owner."""

    ref: str
    tenant: str
    project: str
    unit: str


@dataclass(frozen=True)
class Claims:
    """The complete selected claim set from the adapter. No repository inference."""

    tenant: str
    project: str
    unit: str
    group: str
    revision: int
    resources: tuple[Resource, ...]


@dataclass(frozen=True)
class Result:
    verdict: Literal["hold", "allow"]


def check_claims(claims: Claims) -> Result:
    """Check selected claim ownership locally. Freshness needs independent authority."""
    if (
        type(claims) is not Claims
        or type(claims.resources) is not tuple
        or not claims.resources
        or type(claims.revision) is not int
        or claims.revision < 1
        or not all(
            map(_opaque, (claims.tenant, claims.project, claims.unit, claims.group))
        )
    ):
        return Result("hold")
    owner = claims.tenant, claims.project, claims.unit
    for resource in claims.resources:
        if (
            type(resource) is not Resource
            or not _opaque(resource.ref)
            or (resource.tenant, resource.project, resource.unit) != owner
        ):
            return Result("hold")
    return Result("allow")
