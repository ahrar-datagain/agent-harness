import json
import re
import time
import tomllib
import urllib.request
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from harness_core import calm_git, landing, live, paths, version_there, ways, who_hears
from harness_core.leak import repository


def number(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split(".")))


def whole(name: str, version: str) -> tuple[int, ...]:
    return number(version)[: 2 if name == "python" or version.startswith("0.") else 1]


class Newest(landing.Lands):
    def one(self) -> bool:
        if time.time() < self.kept.get("weekly", 0) or not self.check or not (line := self.line()):
            return False
        with TemporaryDirectory() as temp:
            tree = Path(temp, "tree")
            ways.export(self.root, line, tree)
            pins, lock = tree / "runtime.json", tree / "uv.lock"
            tools = json.loads(pins.read_bytes())
            have = {p["name"]: p["version"] for p in tomllib.loads(lock.read_text())["package"] if "registry" in p["source"]}
            resolve = ["uv", "pip", "compile", "-q", "--refresh", "--no-header", "--no-annotate", "--no-deps", "-"]
            code, text, _ = version_there.run(resolve, tree, text="\n".join([*have, "uv"]))
            if code:
                return False
            with urllib.request.urlopen("https://endoflife.date/api/v1/products/full", timeout=30) as reply:
                watch = ("python", "git", "ubuntu", "docker-engine", "postgresql")
                latest = {x["name"]: x["releases"][0]["latest"]["name"] for x in json.load(reply)["result"] if x["name"] in watch}
            have.update(python=tools["python"], uv=tools["uv"])
            offered = dict(re.findall(r"^([\w-]+)==([\d.]+)$", text, re.M), python=latest.pop("python"))
            heard = {name: value.split(".")[0] for name, value in latest.items()}
            old = self.kept.get("heard", heard)
            if news := [f"{k} {latest[k]}" for k in heard if int(heard[k]) > int(old.get(k, "0"))]:
                who_hears.matter(self.state, "versions.other", "NEW VERSIONS", ", ".join(news) + " are available.")
            self.keeps(heard=heard)
            held = self.kept.get("held_versions", {})
            changes = {k: v for k, v in offered.items() if k in have and number(v) > number(have[k]) and held.get(k) != v}
            if not any(whole(k, v) > whole(k, have[k]) for k, v in changes.items()):
                self.keeps(weekly=time.time() + 7 * 86400)
                return False
            env = calm_git.environment(self.root) | {"GIT_INDEX_FILE": f"{temp}/index", "GIT_WORK_TREE": str(tree)}
            git = partial(repository.git, self.root, env=env)
            projects = {f: f.read_text() for f in [tree / "pyproject.toml", *tree.glob("packages/*/pyproject.toml")]}
            before, passed, tip = lock.read_bytes(), dict[str, str](), ""
            groups = [list(changes)]
            while groups:
                group = groups.pop()
                wanted = passed | {k: changes[k] for k in group}
                pins.write_text(json.dumps({k: wanted.get(k, v) for k, v in tools.items()}, indent=2) + "\n")
                for file, body in projects.items():
                    file.write_text(re.sub(r'([\w-]+)(\[[^"]+?\])?==([\d.]+)', lambda m: f"{m[1]}{m[2] or ''}=={wanted.get(m[1].lower(), m[3])}", body))
                lock.write_bytes(before)
                fixed = {k: have[k] for k in held.keys() & have.keys()}
                args = [arg for k, v in (fixed | wanted).items() if k not in tools for arg in ("-P", f"{k}=={v}")]
                status, wrong, _ = version_there.run(["uv", "lock", "-q", *args], tree)
                if not status:
                    git("read-tree", line)
                    git("add", "--", "runtime.json", "uv.lock", *(str(f.relative_to(tree)) for f in projects))
                    commit = git("commit-tree", git("write-tree").decode().strip(), "-p", line, "-m", "Update " + ", ".join(wanted)).decode().strip()
                    wrong, late = self._checked(line, commit)
                    if late:
                        return False
                    if not wrong:
                        tip, passed = commit, wanted
                        continue
                if status and "No solution found" not in wrong or any(self._checked(line, line)):
                    return False
                if len(group) > 1:
                    mid = len(group) // 2
                    groups.extend([group[mid:], group[:mid]])
                else:
                    name = group[0]
                    held[name] = changes[name]
                    who_hears.matter(self.state, f"versions.{name}", "NEW VERSIONS", f"{name} {changes[name]} failed the check. {wrong[:150]}")
                    self.keeps(held_versions=held)
            if tip:
                if line != self.line() or self._forward(line, tip):
                    return False
                live.begin(self.root)
            self.keeps(weekly=time.time() + 7 * 86400)
        return False


if __name__ == "__main__" and (root := version_there.checkout()):
    Newest(paths.resolve(), root).all()
