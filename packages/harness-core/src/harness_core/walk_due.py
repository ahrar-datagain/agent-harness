"""Which old walks at Colophon may go. This only reads and names them: it deletes nothing.

A version is due when Colophon published it more than 14 days ago, no walk declared it as proof of an outcome
and a newer version is live that came back whole. The site ID identifies the subject. A recording in the
bucket is due when only versions that are due, or gone already, ever showed it. Colophon lists the files of
the live version only, so which version showed what comes from our record. Where that has a gap, no recording
is named.
"""

from __future__ import annotations

from collections.abc import Generator, Mapping, Sequence
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, Final

from harness_core.walk_recordings import stored

if TYPE_CHECKING:
    from harness_core.walks import Service

AGE: Final = timedelta(days=14)

type Rows = Sequence[Mapping[str, Any]]


def day(moment: str) -> str:
    return datetime.fromisoformat(moment).astimezone().strftime("%m/%d/%Y %H:%M %Z")


def number(site: Mapping[str, Any], version: str) -> int:
    ids = [one["id"] for one in reversed(site["versions"])]
    return ids.index(version) + 1


def _shown(rows: Rows) -> dict[str, str]:
    """The recordings in the bucket that these runs name, by their id."""
    return {
        one["id"]: name
        for row in rows
        for name, one in row.get("recordings", {}).items()
    }


def _one(service: Service, subject: str, rows: Rows) -> dict[str, Any]:
    """What is due of one subject. Its ``rows`` are the runs recorded here, the oldest first."""
    found: dict[str, Any] = {"subject": subject, "url": "", "versions": []}
    found |= {"live": None, "recordings": {}, "before": None, "why": ""}
    rows = [row for row in rows if row["workspace"] == service.workspace]
    site_id = next((row["site_id"] for row in reversed(rows) if row["site_id"]), "")
    site = service.json(f"sites/{site_id}") if site_id else {}
    if not site:
        return found | {"why": "Its page is not in this workspace at Colophon."}
    found["url"] = site["url"]
    proven = {row["version_id"] for row in rows if row["state"] == "proven"}
    if (live := site["live_version_id"]) not in proven:
        why = "The live version is not one that was proven from here, so nothing is called due."
        return found | {"why": why}
    # By Colophon's clock at both ends. This machine's may be wrong.
    before = parsedate_to_datetime(service.date) - AGE
    # A later declaration need not have reached the ticket. A repeat of the same
    # version without --shows does not cancel its earlier declaration either.
    pinned = {row["version_id"] for row in rows if row["state"] == "proven" and row.get("shows")}  # fmt: skip
    old = {
        one["id"]: one["created_at"]
        for one in site["versions"][len(site["versions"]) - number(site, live) + 1 :]
        if one["id"] not in pinned
        and datetime.fromisoformat(one["created_at"]) < before
    }
    found |= {"before": before, "live": number(site, live)}
    found["versions"] = [
        {"id": one, "number": number(site, one), "published": published}
        for one, published in reversed(old.items())
    ]
    stay = [one["id"] for one in site["versions"] if one["id"] not in old]
    # Those of the newest run stay too: it may be going on right now.
    kept = set(stay)
    in_use = _shown([row for row in rows if row["state"] == "proven" and row["version_id"] in kept] + [rows[-1]])  # fmt: skip
    named = _shown(rows)
    left = {one: named[one] for one in named.keys() - in_use.keys()}
    unknown = [number(site, one) for one in reversed(stay) if one not in proven]
    if left and unknown:
        numbers = ", ".join(map(str, unknown))
        why = f"What version {numbers} shows is not recorded here, so no recording is called due."
        return found | {"why": why}
    return found | {"recordings": left}


def look(service: Service, walks: Mapping[str, Rows]) -> list[dict[str, Any]]:
    """What is due of each subject. The list of the stored files is read once for all of them, if at all."""
    found = [_one(service, subject, rows) for subject, rows in sorted(walks.items())]
    asked = {number for one in found for number in one["recordings"]}
    there = stored(service, asked)
    for one in found:
        before = one.pop("before")
        one["recordings"] = [
            {"id": file["id"], "name": name, "published": file["created_at"]}
            for id_, name in sorted(one["recordings"].items(), key=lambda pair: pair[1])
            if (file := there.get(id_))
            and datetime.fromisoformat(file["created_at"]) < before
        ]
    return found


def lines(found: Sequence[Mapping[str, Any]]) -> Generator[str]:
    """The same for a person. A subject of which nothing is due gets one line."""
    for one in found:
        due = [
            f"  version {this['number']}, {day(this['published'])}, {this['id']}"
            for this in one["versions"]
        ]
        due += [
            f"  recording {this['name']}, {day(this['published'])}, its site is media-{this['id']}"
            for this in one["recordings"]
        ]
        if due:
            yield f"{one['subject']}: due at Colophon. Live is version {one['live']}."
            yield from due
        elif not one["why"]:
            yield f"{one['subject']}: nothing is due."
        if one["why"]:
            yield f"{'  ' if due else one['subject'] + ': '}{one['why']}"
    if any(one["versions"] or one["recordings"] for one in found):
        yield (
            "Due means: older than 14 days, and a newer walk is live and proven. Nothing was deleted. "
            "Colophon has no command yet that deletes a single version, or the file of a recording in the "
            "bucket. The site of a recording can be deleted there, and then nobody can open it any more."
        )
