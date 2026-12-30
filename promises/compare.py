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
    if not asks.is_file():
        return [f"{folder.name}: missing program.py. Nothing compares this promise with the program."]
    its = runpy.run_path(str(asks))
    if not callable(its.get("complete")):
        return [f"{folder.name}: define complete(rows) in {asks} to check the model's answers."]
    mark = f"{zlib.crc32(b''.join((folder / x).read_bytes() for x in its['MODEL'])):08x}"
    advice = "Its answers stay as they were." if anew else f"`uv run python promises/compare.py {folder.name}` asks it again."
    try:
        if anew:
            new = subprocess.run(its["ANEW"], shell=True, cwd=folder, env=anew, input="\n".join(its["gives"]()), capture_output=True, text=True, timeout=600)
            lines = its["read"](new.stdout.splitlines())
            if new.returncode or not lines:
                return [
                    f"{folder.name}: its answers stay as they were. `{its['ANEW']}` ended with {new.returncode} and gave {len(lines)}. {(new.stderr or new.stdout)[-400:].strip()}"
                ]
        else:
            saved = kept.read_text().split()
            if len(saved) != 2:
                return [f"{folder.name}: answers.txt is empty or incomplete. {advice}"]
            model, said = saved
            if model != mark:
                return [f"{folder.name}: the model has changed since it was asked. {advice}"]
            lines = json.loads(zlib.decompress(bytes.fromhex(said)))
        if not isinstance(lines, list) or not lines or not its["complete"](lines):
            return [f"{folder.name}: the model has no answers or they are incomplete. {advice}"]
    except (OSError, ValueError, TypeError, IndexError, KeyError, zlib.error, subprocess.TimeoutExpired) as exc:
        return [f"{folder.name}: could not read the model's answers ({exc}). {advice}"]
    try:
        asked = [*its["ask"](lines)]
    except (AttributeError, ImportError, TypeError, ValueError) as exc:
        at = [x for x in traceback.extract_tb(exc.__traceback__) if x.filename == str(asks)]
        where = f"{asks}, line {at[-1].lineno}" if at else str(asks)
        return [f"{exc}. A function has another name now, or takes something else. Enter that in {where}."]
    if not asked:
        return [f"{folder.name}: ask() in {asks} compared no answers."]
    wrong = [f"{what} The model says {a}, the program says {b}." for what, a, b in asked if a != b]
    if anew and not wrong:
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            written = Path(tmp) / kept.name
            written.write_text(f"{mark} {zlib.compress(json.dumps(lines).encode(), 9).hex()}\n")
            written.replace(kept)
    print(f"{folder.name}: {len(asked)} questions, {len(wrong)} answers differ")
    return wrong[:5] + ["Fix the program unless the rule changed. If it did, update the model in the same change."] * bool(wrong)


name = "".join(sys.argv[1:])
with tempfile.TemporaryDirectory() as home:
    mine = os.environ | {"AT": home}
    os.environ.clear()
    os.environ.update(PATH=mine["PATH"], HOME=home)
    root = Path(__file__).resolve().parent
    folders = {file.parent for pattern in ("*/promise.toml", "*/program.py") for file in root.glob(pattern)}
    some = sorted(folder for folder in folders if not name or folder.name == name)
    red = [x for folder in some for x in compare(folder, mine if name else {})]
raise SystemExit("\n".join(red) or 0 if some else f"There is no model {name} here.")
