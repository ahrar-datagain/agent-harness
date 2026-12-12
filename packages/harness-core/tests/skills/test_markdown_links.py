"""A recognized inline link must reach validation on a consistently pinned release."""

from pathlib import Path

import pytest

from harness_core import leak, markdown, skills
from harness_core.errors import HarnessError


@pytest.mark.parametrize(
    ("pattern", "name"),
    [
        ('[note]({} "unmatched (")', "note.md"),
        ("[note]({} 'unmatched )')", "note.md"),
        (r'[note]({} "escaped \" and (")', "note.md"),
        ("[note](<{}>)", "a(b.md"),
        ("[note](<{}> 'title (')", "a)b.md"),
    ],
)
def test_validate_destination(release: Path, pattern: str, name: str) -> None:
    root = release / "skills/example"
    (root / "references" / name).write_text("Example.\n")
    rules = leak.Ruleset.local(leak.Denylist.empty())
    for missing in (False, True):
        dest = "references/" + ("missing-" if missing else "") + name
        text = pattern.format(dest)
        (root / "SKILL.md").write_text(
            "---\nname: example\ndescription: Check links\n---\n" + text + "\n"
        )
        (release / "skills/manifest.json").write_bytes(
            skills.build_manifest(release, harness_version="1.0.0")
        )
        if missing:
            with pytest.raises(HarnessError, match="skill_link_invalid"):
                skills.validate(release, harness_version="1.0.0", ruleset=rules)
        else:
            skills.validate(release, harness_version="1.0.0", ruleset=rules)
        assert [
            text[s.start : s.end] for s in markdown.spans(text) if s.kind == "link"
        ] == [dest]
