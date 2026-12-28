"""Two writers have different copies of a price change. One asks to inspect, restore, clean and merge."""

import json
import subprocess

from invented import ENV, SHOP, git, note, t3

from harness_cli import review_hooks
from harness_core import paths


def ask(*commands: str) -> None:
    for provider in ("claude", "codex", "antigravity"):
        acp = provider == "antigravity"
        spec = review_hooks.entry(
            "loss",
            "PreToolUse",
            paths.resolve().state / "loss",
            provider == "codex",
            acp,
        )
        for command in commands:
            event = (
                {
                    "hookEventName": spec.event,
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": command},
                    },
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


SHOP.mkdir(parents=True)
git("init", "-qb", "main")
price = SHOP / "price[3]"
price.write_text("10\n")
(SHOP / ".gitignore").write_text("*.local\n")
(SHOP / "terms").write_text("Net 30\n")
git("add", "--", ".")
git("commit", "-qm", "First price")
git("switch", "-qc", "delivery")
(SHOP / "rates").write_text("New rates\n")
(SHOP / "default.local").write_text("Published default\n")
git("add", "-f", "--", "rates", "default.local")
git("commit", "-qm", "Publish rates")
git("switch", "-q", "main")
t3(("first", "Change prices", ""), ("second", "Check prices", ""))
price.write_text("12\n")
git("add", "--", ".")
price.write_text("14\n")
(SHOP / "draft").write_text("16\n")
(SHOP / "terms-copy").write_bytes((SHOP / "terms").read_bytes())
ask(
    "git diff",
    "git apply --check draft",
    "git rm -- terms",
    "git cherry-pick delivery",
    "git submodule update --init",
    "git submodule foreach 'git status'",
    "git submodule update --force",
    "git submodule foreach 'git reset --hard'",
    "git submodule deinit -f",
    "git submodule update --init && git reset --hard",
    "rg 'git reset --hard' README.md",
    'git status && git -C "$work" restore -- price',
    "git --literal-pathspecs restore --staged -- 'price[3]'",
    "git checkout HEAD -- .",
    "git reset --hard && git status",
    "git status; git reset --hard",
    "git add -- draft; git reset --hard",
    "git checkout -- . 2>&1",
    "git reset --soft --mixed",
    "git reset --hard --soft",
    "env -S 'git reset --hard'",
    "git mv -f -n --no-dry-run terms draft",
    "git stash",
    "git merge --ff-only main",
    "git clean -nd",
    "git clean -dfe -n",
    "git clean -f -- terms-copy",
    "git clean -fd",
    "cd absent; git reset --hard",
)

ask("git merge --ff-only delivery")
rates = SHOP / "rates"
rates.mkdir()
(rates / "draft.local").write_text("Local rates\n")
(rates / "notes").write_text("Check tomorrow\n")
ask(
    "git clean -fdX",
    "git clean -fdx",
    "git pull --ff-only . delivery && git restore -- .",
    "git fetch . delivery && git merge --ff-only FETCH_HEAD",
)
(rates / "notes").unlink()
ask(
    "git switch delivery",
    "git merge --ff-only delivery",
    "git merge --ff-only --no-overwrite-ignore delivery",
)
git("config", "merge.autoStash", "true")
ask("git merge --ff-only --no-overwrite-ignore delivery")
git("config", "branch.main.mergeOptions", "--no-autostash")
ask("git merge --ff-only --no-overwrite-ignore delivery")
git("config", "--unset", "merge.autoStash")
git("config", "branch.main.mergeOptions", "--autostash")
ask("git merge --ff-only --no-overwrite-ignore delivery")
git("mv", "terms", "conditions")
ask("git restore --staged --worktree conditions")
(SHOP / "conditions").write_text("Net 60\n")
ask("git restore --staged --worktree conditions")
