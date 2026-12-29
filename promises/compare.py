import json
import os
import runpy
import sys
import tempfile
import traceback
import zlib
from pathlib import Path


def compare(folder: Path, keep: bool) -> list[str]:
    asks, kept = folder / "program.py", folder / "answers.txt"
    its = runpy.run_path(str(asks))
    mark = f"{zlib.crc32(b''.join((folder / x).read_bytes() for x in its['MODEL'])):08x}"  # fmt: skip
    if keep:
        lines = its["read"](x.strip() for x in sys.stdin)
        kept.write_text(f"{mark} {zlib.compress(json.dumps(lines).encode(), 9).hex()}\n")  # fmt: skip
    model, said = kept.read_text().split()
    if model != mark:
        return [f"{folder.name}: the model has changed since it was asked. Take in its new answers there: {its['ANEW']}"]  # fmt: skip
    try:
        asked = [*its["ask"](json.loads(zlib.decompress(bytes.fromhex(said))))]
    except (AttributeError, ImportError, TypeError, ValueError) as exc:
        at = [x for x in traceback.extract_tb(exc.__traceback__) if x.filename == str(asks)][-1]  # fmt: skip
        return [f"{exc}. A function has another name now, or takes something else. Enter that in {asks}, line {at.lineno}."]  # fmt: skip
    wrong = [f"{what} The model says {a}, the program says {b}." for what, a, b in asked if a != b]  # fmt: skip
    print(f"{folder.name}: {len(asked)} questions, {len(wrong)} answers differ")
    return wrong[:5] + ["What to do then stands in docs/promises.md."] * bool(wrong)


name, red, path = "".join(sys.argv[1:]), 0, os.environ["PATH"]
with tempfile.TemporaryDirectory() as home:
    os.environ.clear()
    os.environ.update(PATH=path, HOME=home)
    for one in sorted(Path(__file__).parent.resolve().glob(f"{name or '*'}/program.py")):  # fmt: skip
        if found := compare(one.parent, bool(name)):
            print(*found, sep="\n")
            red = 1
raise SystemExit(red)
