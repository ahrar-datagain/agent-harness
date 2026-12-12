"""Read skill front matter as YAML nodes, without constructing tagged values."""

from typing import TYPE_CHECKING, NamedTuple, Protocol, cast

if TYPE_CHECKING:
    from yaml import SafeLoader
    from yaml.nodes import Node

    class _Reader(Protocol):
        # The bundled PyYAML stub leaves compose input and result untyped.
        def compose(self, stream: str, Loader: type[SafeLoader]) -> Node | None: ...


class DescriptionSource(NamedTuple):
    """The description's physical Markdown and zero-based starting line."""

    start: int = 0
    text: str = ""


class TextIssue(NamedTuple):
    code: str
    line: int
    field: str = ""
    reason: str = ""


def closing_marker(lines: list[str]) -> int | None:
    if lines[0].removeprefix("\ufeff").rstrip(" ") != "---":
        return None
    return next(
        (i for i in range(1, len(lines)) if lines[i].rstrip(" ") == "---"), None
    )


def _fields(root: Node | None, issues: list[TextIssue]) -> dict[str, Node]:
    """Visit only top-level mappings and their merges. Aliases share a node."""
    import yaml

    fields: dict[str, Node] = {}
    seen: set[Node] = set()
    visiting: set[Node] = set()

    def visit(mapping: Node | None) -> None:
        if not isinstance(mapping, yaml.MappingNode) or mapping in visiting:
            line = mapping.start_mark.line + 2 if mapping else 2
            issues.append(TextIssue("skill_frontmatter", line, reason="syntax"))
            return
        if mapping in seen:
            return
        visiting.add(mapping)
        names: set[str] = set()
        merges: list[Node] = []
        for key, value in mapping.value:
            line = key.start_mark.line + 2
            if not isinstance(key, yaml.ScalarNode):
                issues.append(TextIssue("skill_frontmatter", line, reason="syntax"))
                continue
            field: str = key.value
            if field in names:
                if field in ("name", "description"):
                    issues.append(
                        TextIssue("skill_frontmatter", line, field, "repeated")
                    )
                else:
                    issues.append(
                        TextIssue("skill_frontmatter", line, reason="duplicate")
                    )
                continue
            names.add(field)
            if key.tag == "tag:yaml.org,2002:merge":
                if isinstance(value, yaml.SequenceNode):
                    merges.extend(value.value)
                else:
                    merges.append(value)
            elif field in ("allowed-tools", "hooks"):
                issues.append(TextIssue("skill_automatic_action", line, field))
            elif field in ("name", "description"):
                fields.setdefault(field, value)
        # Explicit keys win, followed by earlier mappings in a merge sequence.
        for child in merges:
            visit(child)
        visiting.remove(mapping)
        seen.add(mapping)

    visit(root)
    return fields


def _syntax(body: str, index: int) -> TextIssue:
    # A continuation after an inline comment fails on the *next* line.
    # Point back to the cut and never print the parser's source excerpt.
    lines = body.splitlines()
    if (
        0 < index < len(lines)
        and lines[index].startswith(" ")
        and " #" in lines[index - 1]
    ):
        return TextIssue("skill_frontmatter", index + 1, "description", "scalar")
    if index < len(lines) and lines[index].lstrip().startswith("description:"):
        return TextIssue("skill_frontmatter", index + 2, "description", "scalar")
    return TextIssue("skill_frontmatter", index + 2, reason="syntax")


def frontmatter(text: str, name: str) -> tuple[str, DescriptionSource, list[TextIssue]]:
    lines = text.replace("\r\n", "\n").split("\n")
    if text.startswith("\ufeff"):
        return (
            "",
            DescriptionSource(),
            [TextIssue("skill_frontmatter", 1, reason="bom")],
        )
    end = closing_marker(lines)
    if end is None:
        reason = "closing" if lines[0].rstrip(" ") == "---" else ""
        return (
            "",
            DescriptionSource(),
            [TextIssue("skill_frontmatter", 1, reason=reason)],
        )

    import yaml

    body = "\n".join(lines[1:end]) + "\n"
    issues: list[TextIssue] = []
    try:
        reader = cast("_Reader", yaml)
        fields = _fields(reader.compose(body, Loader=yaml.SafeLoader), issues)
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        return "", DescriptionSource(), [_syntax(body, mark.line if mark else 0)]
    except ValueError, OverflowError, RecursionError:
        return (
            "",
            DescriptionSource(),
            [TextIssue("skill_frontmatter", 2, reason="syntax")],
        )

    description = ""
    source = DescriptionSource()
    for field in ("name", "description"):
        node = fields.get(field)
        if node is None:
            issues.append(TextIssue("skill_frontmatter", end + 1, field, "missing"))
            continue
        start = node.start_mark.line + 1
        if (
            not isinstance(node, yaml.ScalarNode)
            or not node.value.strip()
            or any(0xD800 <= ord(c) <= 0xDFFF for c in node.value)
        ):
            issues.append(TextIssue("skill_frontmatter", start + 1, field, "scalar"))
            continue
        if field == "name":
            if node.value != name and not any(i.field == field for i in issues):
                issues.append(TextIssue("skill_name_mismatch", start + 1))
            continue
        description = node.value
        stop = node.end_mark
        # A folded scalar loses its line breaks. Keep only the node's span,
        # excluding comments and neighbouring fields, for physical locations.
        value = description
        if stop.line > node.start_mark.line:
            raw = body[node.start_mark.index : stop.index]
            # Only double-quoted YAML decodes escapes. The decoded text
            # decides which Markdown delimiters the agent will actually see.
            if node.style != '"' or "\\" not in raw:
                value = "\n".join(line.lstrip() for line in raw.splitlines())
        source = DescriptionSource(start, value)
        if node.style is None and body[stop.index :].lstrip(" \t").startswith("#"):
            issues.append(TextIssue("skill_description_comment", stop.line + 2))
    return description, source, issues
