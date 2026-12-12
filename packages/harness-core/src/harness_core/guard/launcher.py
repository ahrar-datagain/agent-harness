"""Produce a synchronous command that also works when its checkout disappears."""

import shlex
import sys
from pathlib import Path

from .decision import RULES

MARKER = "agent-harness-guard-v1"
START = "import sys; sys.path.insert(0,sys.argv[1]); from guard.hook import run; run()"


def command(state: Path) -> str:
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
    # Use only builtins before both filters. The provider may send pretty JSON or omit the last LF.
    verbs = "|".join(f"*{word}*" for word in (*RULES, "switch"))
    fault = shlex.quote(str(state / "fault"))
    return f"""# {MARKER}
raw=''
while IFS= read -r line || [ -n "$line" ]; do raw="$raw$line
"; done
case "$raw" in *git*) ;; *) exit 0 ;; esac
case "$raw" in {verbs}) ;; *) exit 0 ;; esac
if reply=$(printf '%s' "$raw" | {shlex.join(argv)} 2>/dev/null); then
    [ -z "$reply" ] || printf '%s\\n' "$reply"
else
    [ -d {fault} ] || (umask 077; /bin/mkdir {fault}) 2>/dev/null || :
fi
exit 0"""
