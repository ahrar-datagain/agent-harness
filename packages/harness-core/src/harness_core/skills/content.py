"""Constrained front matter and portable Markdown checks, after the strict leak scan."""

import html
import json
import re
from collections.abc import Collection
from html.parser import HTMLParser
from pathlib import PurePosixPath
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


def frontmatter(text: str, name: str) -> str:
    lines = text.replace("\r\n", "\n").split("\n", 4)
    if len(lines) < 4 or lines[0] != "---" or lines[3] != "---":
        raise HarnessError("skill_frontmatter")
    fields: dict[str, str] = {}
    try:
        for line in lines[1:3]:
            label, sep, value = line.partition(": ")
            if label not in ("name", "description") or label in fields or not sep:
                raise ValueError
            fields[label] = _scalar(value)
    except ValueError:
        raise HarnessError("skill_frontmatter") from None
    if fields["name"] != name:
        raise HarnessError("skill_name_mismatch")
    return fields["description"]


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


def portable(
    text: str, extra: Collection[str], regions: tuple[markdown.Span, ...]
) -> None:
    previous = None
    for match in _TOKEN.finditer(text):
        token = match[0]
        if token in _IDENTIFIERS or token in extra or token.startswith(_FAMILIES):
            raise HarnessError("skill_tool_reference")
        # Match qualified identifiers without reserving verbs like "wait" in prose.
        if previous and text[previous.end() : match.start()] == ".":
            qualified = text[previous.start() : match.end()]
            if qualified in _IDENTIFIERS or qualified in extra:
                raise HarnessError("skill_tool_reference")
        previous = match
    if _CONTEXT.search(text) or any(
        _CODE.search(text, span.start, span.end)
        for span in regions
        if span.kind in markdown.CODE
    ):
        raise HarnessError("skill_tool_reference")


class _HTML(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.destinations: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if name in ("href", "src") and value is not None:
                self.destinations.append(value)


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
) -> None:
    regions = markdown.spans(text)
    if not re.fullmatch(r"references/hosts/[^/]+\.md", path):
        portable(text, extra, regions)
    refs: set[str] = set()
    definitions: set[str] = set()
    for span in regions:
        if span.kind not in ("link", "reference", "definition"):
            continue
        value = markdown.unescape(text[span.start : span.end])
        if span.kind == "link":
            _check_destination(html.unescape(value), path, files)
        else:
            labels = refs if span.kind == "reference" else definitions
            labels.add(" ".join(value.casefold().split()))
    if refs - definitions:
        raise HarnessError("skill_link_invalid")
    if "<" in text:
        parser = _HTML()
        parser.feed(markdown.mask_code(text))
        parser.close()
        for value in parser.destinations:
            _check_destination(value, path, files)
