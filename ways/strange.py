"""Somebody begins in a project of a kind that the harness has no settings for, changes one file and looks at it before the commit."""

from concurrent.futures import ThreadPoolExecutor

from invented import HOME, git, harness

TESTED = '{"scripts": {"test": "vitest", "lint": "eslint ."}}'
KINDS = {
    # What lies there, and the file that is changed. The first ones are in Git.
    "go": ({"go.mod": "module shop\n", "main.go": "package main\n"}, "main.go"),
    "parts": ({f"packages/{one}/package.json": TESTED for one in ("cart", "list", "mail", "tax")} | {"packages/tax/src/tax.ts": "export const tax = 1;\n"}, "packages/tax/src/tax.ts"),
    "rails": ({"db/migrate/20260101000000_orders.rb": "class Orders\nend\n", "app/order.rb": "class Order\nend\n", ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n      - run: bundle exec rspec\n"}, "app/order.rb"),
    "python": ({f".github/workflows/{n}.yml": "on: push\n" for n in range(10, 60)} | {"pyproject.toml": "[tool.ruff]\nline-length = 100\n", "shop.py": "PRICE = 1\n"}, "shop.py"),
    "text": ({"README.md": "# A course\n", "week-1.md": "Read this.\n"}, "week-1.md"),
    "no-git": ({"Makefile": "test:\n\ttrue\n", "main.c": "int main(void) { return 0; }\n"}, "main.c"),
}  # fmt: skip
MORE = {"main.go": "\nfunc main() {}\n", "shop.py": "import os\n"}
STEPS = ("brief", "where the price of an order", "verify-changed FILE", "land-check FILE", "migration status", "migration next", "routes", "reach HEAD~1..HEAD")  # fmt: skip


def go(kind: str) -> None:
    files, changed = KINDS[kind]
    # Side by side they would be one project of several repositories.
    at = HOME / "code" / kind / "shop"
    for name, text in files.items():
        (at / name).parent.mkdir(parents=True, exist_ok=True)
        (at / name).write_text(text)
    if kind != "no-git":
        hub = HOME / f"{kind}.git"
        git("init", "-q", "--bare", "-b", "dev", str(hub), at=HOME)
        git("init", "-qb", "dev", at=at)
        git("add", ".", at=at)
        git("commit", "-qm", "First version", at=at)
        git("remote", "add", "origin", str(hub), at=at)
        git("push", "-qu", "origin", "dev", at=at)
        git("remote", "set-head", "origin", "dev", at=at)
        git("switch", "-qc", "mine", at=at)
    with (at / changed).open("a") as file:
        file.write(MORE.get(changed, "\n"))
    for step in STEPS:
        if step.startswith("reach") and kind != "no-git":
            git("commit", "-qam", "A change", at=at)
        harness(kind, *step.replace("FILE", changed).split(), at=at)


# Each is a project of its own, and nobody in one knows of the others.
with ThreadPoolExecutor() as beside:
    list(beside.map(go, KINDS))
