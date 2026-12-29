import os
import subprocess
from pathlib import Path

from invented import ENV, HOME, OUT, ROOT, SHOP, note, shop

ABOUT = "A version is built, installed into an empty home from its packages alone, and answers there."

built, place = Path(os.environ["DATA"]) / "built", HOME / "installed"


def run(*words: str) -> str:
    done = subprocess.run(words, cwd=ROOT, env=ENV, capture_output=True, text=True, timeout=240)  # fmt: skip
    if done.returncode:
        raise SystemExit(done.stderr[-2000:])
    return done.stdout


run("uv", "build", "-q", "--all-packages", "--wheel", "-o", str(built))
run("uv", "venv", "-q", "--python", "3.15", str(place))
run("uv", "pip", "install", "-q", "--python", str(place / "bin/python"), *map(str, sorted(built.glob("*.whl"))))  # fmt: skip
site = next(place.glob("lib/python*/site-packages"))
kept = sorted(str(one.relative_to(site)) for one in site.rglob("harness*/**/*") if one.is_file() and one.suffix not in (".pyc", ".py"))  # fmt: skip
(OUT / "files.txt").write_text("\n".join(one for one in kept if ".dist-info" not in one) + "\n")  # fmt: skip
note("answers", run(str(place / "bin/harness"), "skills", "validate"))
shop()
for words in ("--help", "brief", "memory status", "leak scan --tree", "machines", "ways"):  # fmt: skip
    done = subprocess.run([str(place / "bin/harness"), *words.split()], cwd=SHOP, env=ENV, capture_output=True, text=True, timeout=90)  # fmt: skip
    note("answers", f"$ harness {words}\n{done.stdout}{done.stderr}[{done.returncode}]\n")  # fmt: skip
