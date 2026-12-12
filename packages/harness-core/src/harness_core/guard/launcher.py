"""Produce a synchronous command that also works when its checkout disappears."""

import shlex
import sys
from pathlib import Path

from .decision import RULES

MARKER = "agent-harness-guard-v1"
START = "import sys; sys.path.append(sys.argv[1]); from guard.hook import run; run()"


def command(state: Path) -> str:
    # Codex trust covers this exact text. Changing it requires a fresh review by every user.
    argv = [
        sys.executable,
        "-I",
        "-S",
        "-B",
        "-c",
        START,
        str(Path(__file__).resolve().parents[1]),
        str(state),
    ]
    # Read in bulk. A POSIX read loop reads large heredocs one byte at a time.
    verbs = "|".join(f"*{word}*" for word in (*RULES, "switch"))
    fault = shlex.quote(str(state / "fault"))
    return f"""# {MARKER}
raw=$(/bin/cat 2>/dev/null) || exit 0
case "$raw" in *[gG][iI][tT]*) ;; *) exit 0 ;; esac
case "$raw" in {verbs}) ;; *) exit 0 ;; esac
if reply=$(printf '%s' "$raw" | {shlex.join(argv)} 2>/dev/null); then
    [ -z "$reply" ] || printf '%s\\n' "$reply"
else
    [ -d {fault} ] || (umask 077; /bin/mkdir -p {fault}) 2>/dev/null || :
fi
exit 0"""
