import json
import re

from invented import HOME, SHOP, harness, note, shop, t3

ABOUT = "Somebody asks what was decided: a note is written, found, replaced and found again, and so is what was said in a conversation."

shop()
t3(("first", "The prices", ""))
# Claude Code makes this folder when it saves its first note about a project.
notes = HOME / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", str(SHOP)) / "memory"
notes.mkdir(parents=True)


def add(name: str, about: str, text: str, *more: str) -> None:
    harness("1-add", "memory", "add", "--type", "project", "--name", name, "--description", about, "--body-file", "-", *more, text=text)  # fmt: skip


add("rounding", "Prices are rounded to two places", "Decided by the owner. Half a cent goes up.\n")  # fmt: skip
add("tax", "Tax comes after the discount", "**Why:** the law wants it so.\n")
add("rounding-up", "Prices are always rounded up", "The owner changed their mind.\n", "--replaces", "rounding.md")  # fmt: skip
harness("2-find", "memory", "find", "How do we round prices?", "cent two places")
harness("2-find", "memory", "find", "discount")
harness("2-find", "memory", "find", "ships")
harness("3-status", "memory", "status")

talk = HOME / ".claude/projects/-shop/0b0e8a4e-1111-4222-8333-444455556666.jsonl"
talk.parent.mkdir(parents=True)
said = [
    ("user", "Round the prices up, and never show three places."),
    ("assistant", "I round up from half a cent and show two places."),
    ("user", "Good. The password is not for you to see."),
]
talk.write_text(
    "".join(
        json.dumps(
            {
                "type": who,
                "sessionId": talk.stem,
                "cwd": str(SHOP),
                "uuid": f"u{n}",
                "timestamp": f"2026-12-20T10:0{n}:00.000Z",
                "message": {"role": who, "content": text},
            }
        )
        + "\n"  # fmt: skip
        for n, (who, text) in enumerate(said)
    )
)
conf = HOME / ".config/agent-harness/history.toml"
conf.parent.mkdir(parents=True, exist_ok=True)
conf.write_text('time_zone = "Asia/Kolkata"\nreaders = ["any"]\n')
conf.chmod(0o600)
harness("4-history", "history", "write")
harness("4-history", "history", "find", "prices")
harness("4-history", "history", "find", "--owner", "three places")
harness("4-history", "history", "status")
for day in sorted(HOME.rglob("history-text/**/*.txt")):
    note("5-day", f"## {day.name}\n{day.read_text()}")
