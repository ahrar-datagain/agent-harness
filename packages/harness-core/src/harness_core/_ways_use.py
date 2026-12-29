import ctypes
import json
import os
import struct
import sys
from pathlib import Path
from typing import Final

_RULES, _FREE, _KEEP = 444, 445, 446
_KINDS: Final = (0b1_1111_1111_0010, 0b11_1111_1111_0010, 0b111_1111_1111_0010)


def can() -> int:
    if sys.platform != "linux":
        return 0
    return max(0, ctypes.CDLL(None).syscall(_RULES, None, 0, 1))


def keep_in(*free: str) -> None:
    call, kinds = ctypes.CDLL(None).syscall, _KINDS[min(can(), len(_KINDS)) - 1]
    rules = call(_RULES, struct.pack("Q", kinds), 8, 0)
    bad = rules < 0
    for one in free:
        at = os.open(one, os.O_PATH | os.O_CLOEXEC)
        bad |= call(_FREE, rules, 1, struct.pack("=Qi", kinds, at), 0) != 0
        os.close(at)
    if bad or ctypes.CDLL(None).prctl(38, 1, 0, 0, 0) or call(_KEEP, rules, 0):
        sys.exit("This program can't be kept inside of its folder, so it wasn't started.")  # fmt: skip


def main(folder: str, which: str, *words: str) -> None:
    its = json.loads(Path(folder, "use.json").read_text())[which]
    os.utime(folder)
    if can():
        keep_in(folder, "/dev")
    if not Path.cwd().is_relative_to(folder):
        os.chdir(its["at"])
    try:
        os.execvpe(words[0], words, its["env"])
    except OSError as error:
        sys.exit(f"{words[0]}: {error.strerror}")


if __name__ == "__main__":
    if len(sys.argv) < 4 or sys.argv[2] not in ("old", "new", "after"):
        sys.exit("use old|new|after COMMAND ...")
    main(*sys.argv[1:])
