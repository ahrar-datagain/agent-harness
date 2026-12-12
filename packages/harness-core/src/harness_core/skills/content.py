"""Constrained front matter and portable Markdown checks, after the strict leak scan."""

import html
import json
import re
from bisect import bisect_right
from collections.abc import Collection, Iterator
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import NamedTuple
from urllib.parse import unquote, urlsplit

from harness_core import markdown
from harness_core.errors import HarnessError

# Plain scalars deliberately exclude YAML tags, collections, numeric forms,
# time stamps, aliases, comments and implicit booleans. Quote anything else.
_PLAIN = re.compile(r"[^\W\d_][^\r\n\t]*")
_IMPLICIT = frozenset("true false yes no on off null y n".split())


def _scalar(value: str) -> str:
    if value.startswith('"'):
        result: str = json.loads(value)
    elif re.fullmatch(r"'(?:[^']|'')*'", value):
        result = value[1:-1].replace("''", "'")
    elif (
        _PLAIN.fullmatch(value)
        and value.lower() not in _IMPLICIT
        and " #" not in value
        and ": " not in value
        and not value.endswith(":")
        and value.strip() == value
    ):
        result = value
    else:
        raise ValueError
    if not result.strip() or not result.isprintable():
        raise ValueError
    return result


class TextIssue(NamedTuple):
    code: str
    line: int
    field: str = ""


def frontmatter(text: str, name: str) -> tuple[str, int, list[TextIssue]]:
    lines = text.replace("\r\n", "\n").split("\n")
    if lines[0] != "---":
        return "", 0, [TextIssue("skill_frontmatter", 1)]
    try:
        end = lines.index("---", 1)
    except ValueError:
        return "", 0, [TextIssue("skill_frontmatter", 1)]
    fields: dict[str, tuple[str, int]] = {}
    issues: list[TextIssue] = []
    for number, line in enumerate(lines[1:end], 2):
        label, sep, value = line.partition(": ")
        if label not in ("name", "description"):
            key = line.partition(":")[0]
            field = key if ":" in line and re.fullmatch(r"[A-Za-z][\w-]*", key) else ""
            issues.append(TextIssue("skill_frontmatter", number, field))
            continue
        if label in fields or not sep:
            issues.append(TextIssue("skill_frontmatter", number))
            continue
        try:
            fields[label] = _scalar(value), number
        except ValueError:
            fields[label] = "", number
            issues.append(TextIssue("skill_frontmatter", number))
    if set(fields) != {"name", "description"}:
        issues.append(TextIssue("skill_frontmatter", end + 1))
    actual, line_number = fields.get("name", ("", 0))
    if actual and actual != name:
        issues.append(TextIssue("skill_name_mismatch", line_number))
    description, number = fields.get("description", ("", 0))
    return description, number, issues


# Native identifiers and orchestrator families. The adapter catalog may add names.
_IDENTIFIERS = frozenset(
    """
    MultiEdit NotebookEdit WebFetch WebSearch AskUserQuestion TodoWrite ToolSearch
    TaskCreate TaskUpdate TaskGet TaskList TaskStop TaskOutput EnterPlanMode ExitPlanMode
    apply_patch write_file read_file read_many_files replace_file_content
    multi_replace_file_content list_directory list_dir view_file search_file_content
    run_shell_command run_command exec_command write_stdin view_image invoke_subagent
    spawn_agent send_message wait_agent close_agent delegate_task task_status task_cancel
    request_secret request_user_input request_user_input_async send_message_to_user_async
    send_to_user functions.exec functions.wait
    list_mcp_resources read_mcp_resource update_plan list_agents orchestrator_capabilities
    watch_pull_request unwatch_pull_request link_pull_request link_pull_requests
    comment_on_issue create_issue link_issue create_threads schedule_task ci_logs ci_rerun
    html_render html_preview
""".split()
)
_TOKEN = re.compile(r"(?<![\w-])[\w-]+(?![\w-])")
_FAMILIES = (
    "mcp__",
    "t3_thread_",
    "pull_request_",
    "preview_",
    "device_",
    "t3_environment_",
)
_VERB = (
    r"(?:Agent|Read|Write|Bash|Task|Edit|Glob|Grep|Skill|Shell|Fetch|Delegate|Search)"
)
_CONTEXT = re.compile(
    rf"\b{_VERB}\b\s*(?:\(|[Tt]ool\b)|\b(?:[Tt]ool\s*[:=]?|[Ii]nvoke|[Cc]all|[Vv]ia)\s+{_VERB}\b"
    rf"|\|\s*\**{_VERB}\**\s*\||\b(?:functions|tools|claude|codex)\.{_VERB}\b"
)
_CODE = re.compile(rf"\b{_VERB}\b")


def tool_positions(
    text: str, extra: Collection[str], regions: tuple[markdown.Span, ...]
) -> Iterator[int]:
    previous = None
    for match in _TOKEN.finditer(text):
        token = match[0]
        if token in _IDENTIFIERS or token in extra or token.startswith(_FAMILIES):
            yield match.start()
        if previous and text[previous.end() : match.start()] == ".":
            qualified = text[previous.start() : match.end()]
            if qualified in _IDENTIFIERS or qualified in extra:
                yield previous.start()
        previous = match
    for match in _CONTEXT.finditer(text):
        yield match.start()
    for span in regions:
        if span.kind in markdown.CODE:
            for match in _CODE.finditer(text, span.start, span.end):
                yield match.start()


class _HTML(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.destinations: list[tuple[str, int]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if name in ("href", "src") and value is not None:
                self.destinations.append((value, self.getpos()[0]))


def _check_destination(value: str, path: str, files: Collection[str]) -> None:
    try:
        url = urlsplit(value)
        if url.scheme in ("https", "http", "mailto"):
            return
        target = unquote(url.path, errors="strict")
        if (
            url.scheme
            or url.netloc
            or target.startswith("/")
            or "\\" in target
            or not target.isprintable()
        ):
            raise ValueError
        if not target:
            return
        parts = list(PurePosixPath(path).parent.parts)
        for part in target.split("/"):
            if part == "..":
                if not parts:
                    raise ValueError
                parts.pop()
            elif part not in ("", "."):
                parts.append(part)
        if "/".join(parts) not in files:
            raise ValueError
    except ValueError:
        raise HarnessError("skill_link_invalid") from None


def check_text(
    path: str, text: str, files: Collection[str], extra: Collection[str]
) -> list[TextIssue]:
    regions = markdown.spans(text)
    newlines = [m.start() for m in re.finditer("\n", text)]
    issues: list[TextIssue] = []

    def line(offset: int) -> int:
        return bisect_right(newlines, offset) + 1

    def link(value: str, number: int) -> None:
        try:
            _check_destination(value, path, files)
        except HarnessError as failure:
            issues.append(TextIssue(failure.code, number))

    if not re.fullmatch(r"references/hosts/[^/]+\.md", path):
        issues.extend(
            TextIssue("skill_tool_reference", line(pos))
            for pos in tool_positions(text, extra, regions)
        )
    refs: list[tuple[str, int]] = []
    definitions: set[str] = set()
    for span in regions:
        if span.kind not in ("link", "reference", "definition"):
            continue
        value = markdown.unescape(text[span.start : span.end])
        if span.kind == "link":
            link(html.unescape(value), line(span.start))
        elif span.kind == "reference":
            refs.append((" ".join(value.casefold().split()), line(span.start)))
        else:
            definitions.add(" ".join(value.casefold().split()))
    for label, number in refs:
        if label not in definitions:
            issues.append(TextIssue("skill_link_invalid", number))
    if "<" in text:
        parser = _HTML()
        parser.feed(markdown.mask_code(text))
        parser.close()
        for value, number in parser.destinations:
            link(value, number)
    return issues
