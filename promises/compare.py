import json
import os
import runpy
import subprocess
import sys
import tempfile
import traceback
import zlib
from pathlib import Path


def compare(folder: Path, anew: dict[str, str]) -> list[str]:
    asks, kept = folder / "program.py", folder / "answers.txt"
    its = runpy.run_path(str(asks))
    mark = f"{zlib.crc32(b''.join((folder / x).read_bytes() for x in its['MODEL'])):08x}"  # fmt: skip
    if anew:
        new = subprocess.run(its["ANEW"], shell=True, cwd=folder, env=anew, input="\n".join(its["gives"]()), capture_output=True, text=True, timeout=600)  # fmt: skip
        lines = its["read"](new.stdout.splitlines())
        if new.returncode or not lines:
            return [f"{folder.name}: its answers stay as they were. `{its['ANEW']}` ended with {new.returncode} and gave {len(lines)}. {(new.stderr or new.stdout)[-400:].strip()}"]  # fmt: skip
        kept.write_text(f"{mark} {zlib.compress(json.dumps(lines).encode(), 9).hex()}\n")  # fmt: skip
    model, said = kept.read_text().split()
    if model != mark:
        return [f"{folder.name}: the model has changed since it was asked. `uv run python promises/compare.py {folder.name}` asks it again."]  # fmt: skip
    try:
        asked = [*its["ask"](json.loads(zlib.decompress(bytes.fromhex(said))))]
    except (AttributeError, ImportError, TypeError, ValueError) as exc:
        at = [x for x in traceback.extract_tb(exc.__traceback__) if x.filename == str(asks)][-1]  # fmt: skip
        return [f"{exc}. A function has another name now, or takes something else. Enter that in {asks}, line {at.lineno}."]  # fmt: skip
    wrong = [f"{what} The model says {a}, the program says {b}." for what, a, b in asked if a != b]  # fmt: skip
    wrong += ["No answer of the model is there, so nothing was compared."] * (not asked)
    print(f"{folder.name}: {len(asked)} questions, {len(wrong)} answers differ")
    return wrong[:5] + ["What to do then stands in docs/promises.md."] * bool(wrong)


name = "".join(sys.argv[1:])
with tempfile.TemporaryDirectory() as home:
    mine = os.environ | {"AT": home}
    os.environ.clear()
    os.environ.update(PATH=mine["PATH"], HOME=home)
    some = sorted(Path(__file__).parent.resolve().glob(f"{name or '*'}/program.py"))
    red = [x for one in some for x in compare(one.parent, mine if name else {})]
raise SystemExit("\n".join(red) or 0 if some else f"There is no model {name} here.")
