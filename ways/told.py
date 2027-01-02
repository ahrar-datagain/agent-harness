import http.client
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlunsplit

from invented import ENV, HOME, SHOP, git, harness, migration, note, put, shop, t3

shop()
skills = HOME / ".agents/skills"
skills.mkdir(parents=True, exist_ok=True)
(skills / "centaur").symlink_to(Path(__file__).resolve().parents[1] / "skills/centaur")
store = t3(
    ("lead", "LEAD · the shop", ""),
    ("orders", "CAPTAIN · Orders · dispatch", "lead"),
    *((f"{one}-one", f"ORDERS {one} · the list loads at once", "lead") for one in ("claude", "codex", "gemini")),
)
notes = HOME / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", str(SHOP)) / "memory"
notes.mkdir(parents=True)
file = str(migration(21))
harness("before", "migration", "status")
harness("before", "radar", "claim", "src/prices.py", "--goal", "The list", me="mcp:other")
for name in ("prices", "taxes"):
    harness("before", "memory", "add", "--type", "project", "--name", name, "--description", f"What we know of {name}", "--body-file", "-", text="A fact.\n")
conf = HOME / ".config/agent-harness/host.toml"
conf.parent.mkdir(parents=True, exist_ok=True)
conf.write_text('[listener]\nclock = "Asia/Kolkata"\n')
conf.chmod(0o600)
rules = conf.with_name("rules.md")
rules.write_text("""# Shop

- **Visible project threads.** Show the person who checks each order.
  <!-- why: the shop needs a record | whose: the owner -->
- Send the question to the subject desk.
  <!-- why: orders and prices have different desks | whose: the owner | for: leads | when: routed -->
- Check the result against the order.
  <!-- why: a helper can miss part of an order | whose: the owner | for: leads | when: delegate -->
- Try the changed bill in the shop.
  <!-- why: prices change the total | whose: the owner | when: edit -->

<!-- end -->
""")
rules.chmod(0o600)

(SHOP / "src/bills.py").write_text('"""Bills, and what they come to."""\n\nfrom prices import price\n\n\ndef bill(n: int) -> int:\n    return price(n) + 1\n')
git("add", "--", "src/bills.py")
git("commit", "-qm", "Bills")
git("push", "-q", "origin", "HEAD:main")
harness("before", "where", "--parts")

os.environ.clear()
os.environ.update(ENV)
from harness_core import listener, neighbours_look, paths  # noqa: E402

ABOUT = (
    "What an agent hears from the harness: at the start, at a turn, after an edit, after a break and after a summary, as Claude, Codex and Gemini ask for it."
)

state = paths.resolve().state
assert state.is_relative_to(HOME), state
errors = HOME / "errors"
with errors.open("w") as said:
    runs = subprocess.Popen([sys.executable, "-c", "from harness_core import listener; listener.stay()"], env=ENV, start_new_session=True, stderr=said)


def asks(provider: str, event: str, talk: str, **more: Any) -> str:
    if provider == "antigravity":
        body = {"hookEventName": event, "conversationId": talk, "rootConversationId": talk, "workspacePaths": [str(SHOP)]}
    else:
        body = {"session_id": talk, "hook_event_name": event}
    text = json.dumps({**body, "cwd": str(SHOP), **more})
    me = f"mcp:{talk}"
    if provider == "claude" and event in listener.LIMITS:
        at = listener.address(state)
        assert at, "nobody answers"
        line = http.client.HTTPConnection("127.0.0.1", at.port, timeout=30)
        line.request("POST", f"/{listener.MARK}/{event}", text, {listener.KEY: at.key, listener.header("T3CODE_THREAD_ID"): me})
        answer = line.getresponse().read().decode()
    else:
        call = ["bash", str(listener.client(state)), provider, event]
        answer = subprocess.run(call, input=text, text=True, env=ENV | {"T3CODE_THREAD_ID": me}, capture_output=True, timeout=40).stdout
    got = json.loads(answer or "{}")
    steps = [one["systemMessage"]["systemMessage"] for one in got.get("injectSteps", [])]
    return got.get("hookSpecificOutput", {}).get("additionalContext", "") or "\n\n".join(steps)


def shows(provider: str, what: str, said: str) -> None:
    note(provider, f"## {what}\n{said}\n")


try:
    until = time.monotonic() + 40
    while True:
        there = listener.address(state)
        its = listener.answers(there) if there else None
        if its and its["idle"] == listener.WORKERS:
            break
        assert time.monotonic() < until and runs.poll() is None, errors.read_text()
        time.sleep(0.1)
    says = asks("claude", "SessionStart", "the-first", source="startup")
    until = time.monotonic() + 40
    while "What this program" not in says and time.monotonic() < until:
        time.sleep(0.5)
        says += "\n" + asks("claude", "PostToolBatch", "the-first", tool_calls=[{"tool_name": "Bash", "tool_input": {"command": "ls"}}])
    shows("claude", "who began before there was a picture", "\n".join(line for line in says.split("\n") if not line.startswith("now ")))
    says = asks("claude", "UserPromptSubmit", "somebody-else", prompt="Go on")
    while "What this program" not in says and time.monotonic() < until:
        time.sleep(0.5)
        says += "\n" + asks("claude", "PostToolBatch", "somebody-else", tool_calls=[{"tool_name": "Bash", "tool_input": {"command": "ls"}}])
    shows("claude", "who was there before the picture", "\n".join(line for line in says.split("\n") if not line.startswith("now ")))
    for provider in ("claude", "codex"):
        talk = f"{provider}-one"
        step = "PostToolBatch" if provider == "claude" else "PostToolUse"

        def after(tool: str, given: dict[str, str]) -> dict[str, Any]:
            one = {"tool_name": tool, "tool_input": given}
            return {"tool_calls": [one]} if provider == "claude" else one

        opens = after("Read", {"file_path": file}) if provider == "claude" else after("Bash", {"command": f"sed -n 1,20p {file}"})
        shows(provider, "start", asks(provider, "SessionStart", talk, source="startup"))
        shows(provider, "first turn", asks(provider, "UserPromptSubmit", talk, prompt="Go on"))
        shows(provider, "a step", asks(provider, step, talk, **after("Bash", {"command": "ls"})))
        shows(provider, "opens a migration", asks(provider, step, talk, **opens))
        shows(provider, "opens it again", asks(provider, step, talk, **opens))
        harness("before", "radar", "claim", f"src/{provider}.py", "--goal", "Another list", me="mcp:other")
        git("switch", "-qc", f"{provider}-other")
        shows(provider, "goes on, on another branch", asks(provider, "SessionStart", talk, source="resume"))
        shows(provider, "after a summary", asks(provider, "SessionStart", talk, source="compact"))
        shows(provider, "opens the migration again", asks(provider, step, talk, **opens))
        change = after("Edit", {"file_path": file}) if provider == "claude" else after("apply_patch", {"patch": f"*** Update File: {file}"})
        shows(provider, "changes a migration", asks(provider, step, talk, **change))
        shows(provider, "changes it again", asks(provider, step, talk, **change))
        shows(
            provider,
            "before asking for review",
            asks(provider, "PreToolUse", talk, tool_name="mcp__t3_code_direct__delegate_task", tool_input={"role": "review", "task": "Check the bill."}),
        )
        task = after("mcp__t3_code__delegate_task", {"task": "Read the bill."})
        shows(provider, "asks for a reading", asks(provider, step, talk, **task))
        excuse = SHOP / "src/wait.py"
        excuse.write_text("def wait() -> int:\n    # The other side is slow today.\n    return 1\n")
        says, until = "", time.monotonic() + 20
        while "can't stay" not in says and time.monotonic() < until:
            says = asks(provider, step, talk, **after("Bash", {"command": "tee src/wait.py"}))
            time.sleep(0.5)
        excuse.unlink()
        shows(provider, "has written a comment that can't stay", next((one for one in says.split("\n\n") if "can't stay" in one), "nothing"))
        shows(provider, "the end of its turn", asks(provider, "Stop", talk, stop_hook_active=False, last_assistant_message="Done."))
    says = asks(
        "claude",
        "UserPromptSubmit",
        "somebody-else",
        prompt="Why does src/bills.py add 1 to it?",
    )
    until = time.monotonic() + 20
    while "Named in this" not in says and time.monotonic() < until:
        time.sleep(0.2)
        says += "\n" + asks("claude", "PostToolBatch", "somebody-else", tool_calls=[{"tool_name": "Bash", "tool_input": {"command": "ls"}}])
    shows("claude", "a person names a file", "\n".join(line for line in says.split("\n") if not line.startswith("now ")))
    talk, provider = "gemini-one", "antigravity"
    write = {"toolCall": {"name": "write_file", "args": {"file_path": file}}}
    shows("gemini", "start", asks(provider, "SessionStart", talk))
    shows("gemini", "first step", asks(provider, "PreInvocation", talk, invocationNum=0))
    shows("gemini", "resumes", asks(provider, "SessionStart", talk, source="resume"))
    shows("gemini", "first prompt without a start", asks(provider, "PreInvocation", "another-shop", invocationNum=0))
    shows("gemini", "writes a migration", asks(provider, "PostToolUse", talk, **write))
    shows("gemini", "the step after it", asks(provider, "PreInvocation", talk, invocationNum=1))
    rules = SHOP / "AGENTS.md"
    rules.write_text("An old rule.\n" * 2000)
    edit = {"name": "write_file", "args": {"file_path": str(rules)}}
    asks(provider, "PostToolUse", talk, toolCall=edit)
    shows(
        "gemini",
        "writes a long AGENTS.md",
        asks(provider, "PreInvocation", talk, invocationNum=2),
    )
    rules.unlink()
    asks(
        provider,
        "PreToolUse",
        talk,
        toolCall={
            "name": "mcp_t3-code_delegate_task",
            "args": {"task": "Read the bill."},
        },
    )
    shows(
        "gemini",
        "asks for a reading",
        asks(provider, "PreInvocation", talk, invocationNum=3),
    )
    neighbours_look.look(paths.resolve(), asked=())
    harness("before", "desk", "take-over", "project", me="mcp:lead")
    harness("before", "desk", "say", "Checking dispatch times.", me="mcp:orders")
    neighbours_look.look(paths.resolve(), asked=())
    order = "Show when an order leaves the shop."
    header = '[T3 Code: the agent in T3 thread "mcp:orders" on linked environment "away" sent this message, not the user. You are running on "here", not on that environment.]'
    report = "The list shows the dispatch time."
    linked = {
        "createdBy": "agent",
        "creationSource": "mcp",
        "linkedSender": {"threadId": "mcp:orders", "environmentId": "away"},
    }
    owner = {"createdBy": "user", "creationSource": "web"}
    first = "Fix the SQL queries in src/prices.py."
    quoted = f"{header}\n\n{report}\n\n{order}"
    subject = "Start a visible captain for Returns. Show when each refund reaches the customer."
    notice = "The background command has finished."
    diagram = {"id": "diagram", "type": "image", "name": "diagram.png"}
    url = urlunsplit(("t3-citation", "v1", "here/notes/m1", "text=Draft&start=0&end=5&prefix=&suffix=", ""))
    reply_to = f"[Assistant quote]({url})"
    follow_up = "Does this diagram match the note?"
    citation = {
        "version": 1,
        "environmentId": "here",
        "threadId": "notes",
        "messageId": "m1",
        "text": "Draft",
        "start": 0,
        "end": 5,
        "prefix": "",
        "suffix": "",
    }
    citations = json.dumps([{"id": "assistant-quote-1", "citation": citation}])
    expanded = (
        f"[assistant-quote-1] {follow_up}\n\n<assistant_citations>\n{citations}\n</assistant_citations>"
        f'\n\n[Attached image "diagram.png" is saved at: {HOME}/diagram.png]'
    )
    with sqlite3.connect(store) as db:
        db.execute("UPDATE orchestration_v2_projection_runs SET payload_json=json_set(payload_json, '$.userMessageId', 'first-lead') WHERE run_id='run-lead'")
        db.execute(
            "UPDATE orchestration_v2_projection_messages SET run_id='run-lead', payload_json=? WHERE message_id='first-lead'",
            (json.dumps({**owner, "text": first}),),
        )
        lead = {"thread_id": "mcp:lead", "run_id": "run-lead"}
        for n, (who, text) in enumerate(
            (
                (linked, report),
                (owner, quoted),
                ({**owner, "attachments": [diagram]}, f"{reply_to} {follow_up}"),
                (owner, subject),
            ),
            2,
        ):
            message = f"steer-{n}"
            data = json.dumps({**who, "text": text, "messageId": message})
            put(
                db,
                "orchestration_v2_projection_messages",
                **lead,
                message_id=message,
                role="user",
                payload_json=data,
            )
            put(
                db,
                "orchestration_v2_projection_turn_items",
                **lead,
                turn_item_id=message,
                ordinal=n,
                type="user_message",
                status="pending",
                payload_json=data,
            )
        put(
            db,
            "orchestration_v2_projection_turn_items",
            **lead,
            turn_item_id="notice",
            ordinal=6,
            type="notification",
            status="pending",
            payload_json=json.dumps({"text": notice}),
        )
    for provider in ("claude", "codex", "antigravity"):
        shows(provider, "the project lead starts", asks(provider, "SessionStart", "lead", source="startup"))
        for prompt in (first, f"{header}\n\n{report}", quoted, expanded, notice, subject):
            if provider == "antigravity":
                reply = asks(
                    provider,
                    "PreInvocation",
                    "lead",
                    invocationNum=0,
                    lastUserInput=prompt,
                )
            else:
                reply = asks(provider, "UserPromptSubmit", "lead", prompt=prompt)
            shows(provider, follow_up if prompt == expanded else prompt, reply)
        shows(provider, "the same request after a summary", asks(provider, "SessionStart", "lead", source="compact"))
    page = HOME / "page"
    page.mkdir()
    (HOME / ".local/bin").mkdir(parents=True, exist_ok=True)
    colophon = HOME / ".local/bin/colophon"
    colophon.write_text(f"""#!{sys.executable}
import shutil, sys
match sys.argv[1:]:
    case ["project", "view", "put", _, kind, "--file", file, *_]: print("{{}}", shutil.copy(file, {str(page)!r} + "/" + kind) and "")
    case ["issue", "list", *_]: print("[]")
    case _: sys.exit("no answer")
""")
    colophon.chmod(0o755)
    ENV["HARNESS_COLOPHON_BIN"] = str(colophon)
    paths.resolve().leak_denylist.write_text("A name that nobody may read\n")
    git("switch", "-qc", "taxes", "origin/main")
    (SHOP / ".harness.toml").write_text('[work]\nproject = "SHOP"\n')
    (SHOP / "src/taxes.py").write_text('"""Taxes on a bill."""\n\nfrom bills import bill\n\n\ndef tax(n: int) -> int:\n    return bill(n) // 5\n')
    git("add", "--", ".harness.toml", "src/taxes.py")
    git("commit", "-qm", "Taxes")
    git("push", "-q", "origin", "HEAD:main")
    harness("page", "where", "--parts")
    for _ in range(2):
        harness("page", "desk", "graph", "--send")
    there = {one.name: json.loads(one.read_text()) for one in page.iterdir()}
    drawn = [
        subprocess.run(["git", "log", "-1", "--format=%s", commit], cwd=SHOP, env=ENV, capture_output=True, text=True).stdout.strip()
        for commit in there.get("map", {}).get("commits", {}).values()
    ]
    note(
        "page",
        f"On the page: {', '.join(sorted(there)) or 'nothing'}\nIts map is of: {', '.join(drawn) or 'nothing'}\nIts work: {', '.join(sorted(one['name'] for one in there.get('work', {}).get('units', []))) or 'nothing'}",
    )
    note("errors", errors.read_text() or "none")
finally:
    os.killpg(runs.pid, signal.SIGTERM)
    try:
        runs.wait(10)
    except subprocess.TimeoutExpired:
        os.killpg(runs.pid, signal.SIGKILL)
