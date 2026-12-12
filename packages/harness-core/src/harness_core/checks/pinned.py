"""Bind exact decision pins and identify uninterrupted scope endings."""

from harness_core import decisions as d


def bound_fate(pin: d.VersionRef, view: d.View | d.PinFate) -> d.PinFate | None:
    if isinstance(view, d.View):
        if view.gaps or view.status == "missing":
            return None
        fate = view.fate
    else:
        fate = view
    if fate is None or fate.pin != pin:
        return None
    original = fate.original
    if (
        original.ref != pin.ref
        or original.event_id != pin.event_id
        or original.parents != tuple(parent.pin for parent in fate.parents)
    ):
        return None
    return fate


def scope_ended(pin: d.VersionRef, view: d.View | d.PinFate) -> bool:
    """Accept an exact view or a parent proof from a gap-free, bound snapshot."""
    fate = bound_fate(pin, view)
    return (
        fate is not None
        and pin.ref.kind == "scope"
        and fate.original.provenance.source in ("person", "policy", "delegation")
        and fate.interruption is None
        and fate.scope_ended
    )
