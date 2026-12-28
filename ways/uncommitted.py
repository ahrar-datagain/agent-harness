"""Two writers have different copies of a price change. One asks to inspect, unstage, restore and clean."""

import json
import subprocess

from invented import ENV, SHOP, git, note, t3

from harness_cli import review_hooks
from harness_core import paths

SHOP.mkdir(parents=True)
git("init", "-qb", "main")
price = SHOP / "price[3]"
price.write_text("10\n")
git("add", "--", ".")
git("commit", "-qm", "First price")
t3(("first", "Change prices", ""), ("second", "Check prices", ""))
price.write_text("12\n")
git("add", "--", ".")
price.write_text("14\n")
(SHOP / "draft").write_text("16\n")
for provider in ("claude", "codex", "antigravity"):
    acp = provider == "antigravity"
    spec = review_hooks.entry(
        "loss", "PreToolUse", paths.resolve().state / "loss", provider == "codex", acp
    )
    for command in (
        "git diff",
        "rg 'git reset --hard' README.md",
        'git status && git -C "$work" restore -- price',
        "git --literal-pathspecs restore --staged -- 'price[3]'",
        "git checkout HEAD -- .",
        "git reset --hard && git status",
        "git checkout -- . 2>&1",
        "git stash",
        "git merge --ff-only main",
        "git clean -nd",
        "git clean -fd",
        "cd absent; git reset --hard",
    ):
        event = (
            {
                "hookEventName": spec.event,
                "toolCall": {"name": "run_command", "args": {"CommandLine": command}},
            }
            if acp
            else {
                "hook_event_name": spec.event,
                "tool_name": "Bash",
                "tool_input": {"command": command},
            }
        )
        result = subprocess.run(
            ["/bin/sh", "-c", spec.entry["hooks"][0]["command"]],
            cwd=SHOP,
            env=ENV | {"T3CODE_THREAD_ID": "mcp:first"},
            input=json.dumps(event | {"cwd": str(SHOP)}),
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        note(provider, f"$ {command}\n{result.stdout}{result.stderr}")
