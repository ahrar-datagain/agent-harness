"""One ownership-preserving hook exchange for project guard registrations."""

from collections.abc import Callable
from pathlib import Path

from harness_core import files, fs, inbox, paths
from harness_core.guard import codex, settings

from . import hooks
from .guard import recovery_order
from .probes import Check


def exchange(
    config: paths.HarnessPaths,
    doc: hooks.Object,
    action: str,
    *,
    label_name: str,
    policy: Path,
    base: Path,
    targets: list[hooks.Destination],
    event_names: Callable[[hooks.Destination], tuple[str, ...]],
    spec: Callable[[Path, hooks.Object, hooks.Destination, str], settings.Registration],
) -> tuple[list[Check], list[str]]:
    remove = action == "remove"
    removal = fs.plan_removal(policy, root=config.config) if remove else None
    root, *extra = map(Path, doc["roots"])

    def inspect(t: hooks.Destination, ev: str) -> settings.Change:
        return settings.plan(
            t.path,
            base / "receipts" / ev,
            remove=remove,
            registration=spec(policy, doc, t, ev),
        )

    orders: dict[hooks.Destination, tuple[str, ...]] = {}
    for target in targets:
        events = event_names(target)
        todo = {
            event: inspect(target, event)
            for event in (reversed(events) if remove else events)
        }
        orders[target] = recovery_order(target.path, todo)
        if not remove and any(c.disabled or c.status == "moved" for c in todo.values()):
            raise ValueError
    applied: list[str] = []
    checks: list[Check] = []
    if action in ("add", "sync"):
        config.ensure_config_dir(policy.parent)
        raw = hooks.encode({"policy": doc, "sha256": hooks.sha(hooks.encode(doc))})
        if not policy.exists() or inbox.read_source(policy) != raw:
            files.atomic_write(policy, raw)
            applied.append(f"Saved the reviewed {label_name} requirement.")
    for target, order in orders.items():
        if action != "status":
            for event in order:
                change = inspect(target, event)
                if (
                    change.before != change.after
                    or change.receipt
                    or change.forget
                    or change.planned_stage
                ):
                    config.ensure_state_dir(change.state)
                    change.save()
                    applied.append(
                        f"{target.name} {event} {label_name} check "
                        + ("removed." if remove else "synchronized.")
                    )
        if remove:
            continue
        ok = all(
            (current := inspect(target, event)).status == "current"
            and not current.planned_stage
            for event in order
        )
        label = "registered" if ok else "missing or changed"
        if ok and target.provider == "codex":
            try:
                rows = codex.listings(target.path.parent, [root, *extra])
                expected = {ev: spec(policy, doc, target, ev).entry for ev in order}

                def trusted(row: hooks.Object, event: str) -> bool:
                    matched = [
                        h
                        for h in row["hooks"]
                        if h.get("command") == expected[event]["hooks"][0]["command"]
                    ]
                    if len(matched) != 1 or row.get("errors") or row.get("disabled"):
                        return False
                    item = matched[0]
                    return (
                        item["enabled"] is True
                        and item["trustStatus"] == "trusted"
                        and item["eventName"] == event[0].lower() + event[1:]
                        and item["source"] == "user"
                        and (item.get("matcher") or "")
                        == expected[event].get("matcher", "")
                        and item["handlerType"] == "command"
                        and item["async"] is False
                        and target.path.samefile(item["sourcePath"])
                    )

                ok = (
                    len(rows) == len(doc["roots"])
                    and {row["cwd"] for row in rows} == set(doc["roots"])
                    and all(trusted(r, e) for r in rows for e in order)
                )
                label = "enabled and trusted" if ok else "requires native trust review"
            except hooks.ERRORS:
                ok = False
                label = "native verification unavailable"
        checks.append(
            Check(
                "hooks",
                f"hooks.{label_name}." + target.provider,
                "ok" if ok else "you",
                f"{target.name} {label_name} check {label} across {len(doc['roots'])} roots.",
                ""
                if ok
                else "Check the profile, then review the matching command in the provider.",
            )
        )
    if removal:
        removal.apply()
    return checks, applied
