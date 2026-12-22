"""What a printed command is about is said at the function that prints it."""

from __future__ import annotations

from pathlib import Path

from harness_core import sensors

MARKED = """\
# harness: commands-about item
def again(wid: str) -> str:
    return f"Run `harness work verify {wid}`."
"""
NEW = """\


def save(name: str) -> str:
    first = f"harness work config --project {name}"
    return first + " or `harness work sync`"
"""


def _found(tmp_path: Path, source: str) -> list[sensors.SensorFinding]:
    (tmp_path / "lines.py").write_text(source)
    found = sensors.scan_paths(tmp_path, ["lines.py"])
    return [f for f in found if f.rule == "arch.unmarked_command"]


def test_a_new_function_that_names_a_command_is_asked_what_it_is_about(
    tmp_path: Path,
) -> None:
    # One line for the function, at its first command, and it says what to write.
    (finding,) = _found(tmp_path, MARKED + NEW)
    assert (finding.path, finding.line) == ("lines.py", 7)
    assert finding.message.startswith("save names a harness command")
    assert "`# harness: commands-about item` on the line above" in finding.fix
    # The mark is the whole answer, above other comments and decorators too.
    for above in ("", "# Why it is here.\n", "@cached\n"):
        marked = f"# harness: commands-about ticket\n{above}def save("
        assert _found(tmp_path, MARKED + NEW.replace("def save(", marked)) == []


def test_a_word_that_is_none_of_the_marks_is_named_with_the_ones_that_are(
    tmp_path: Path,
) -> None:
    # The line that asks for a mark names every word, so each of them can be typed.
    (asked,) = _found(tmp_path, MARKED + NEW)
    for word in sensors.COMMANDS_ABOUT:
        assert word in asked.fix
        assert _found(tmp_path, MARKED.replace("item", word)) == []
    # A word that is none of them is no answer, above a command or not.
    for wrong in ("itme", "item, ticket", ""):
        for below in (MARKED.split("\n", 1)[1], "def quiet() -> None: ...\n"):
            source = f"# About it.\n# harness: commands-about {wrong}\n{below}"
            (finding,) = _found(tmp_path, source)
            assert finding.line == 2 and f"`commands-about {wrong}`" in finding.message
            assert all(f"`{word}`" in finding.fix for word in sensors.COMMANDS_ABOUT)


def test_a_module_without_a_mark_is_asked_nothing(tmp_path: Path) -> None:
    assert _found(tmp_path, NEW) == []
    assert sensors.named_commands(NEW) == ()


def test_the_text_of_a_command_is_read_as_a_whole_and_a_docstring_is_not() -> None:
    documented = MARKED.replace(
        "    return", '    """Prints `harness work verify`."""\n    return'
    )
    (said,) = sensors.named_commands(documented)
    assert (said.about, said.function) == ("item", "again")
    assert said.parts == ("Run `harness work verify ", None, "`.")


def test_a_command_put_together_from_words_is_read_like_one_in_a_text(
    tmp_path: Path,
) -> None:
    """The three ways the code does it: with values, with more words later, and spread."""
    source = """\
import shlex

# harness: commands-about item
def close(wid: str, repo: str, more: list[str]) -> str:
    typed = ["harness", "work", "land", wid, "--sha", "HEAD", f"--repo={repo}"]
    return shlex.join(typed + more)


# harness: commands-about run
def alone(typed: tuple[str, ...]) -> str:
    return shlex.join(["harness", "land", *typed, "--check"])


# harness: commands-about run
def spread(more: list[str]) -> str:
    return shlex.join([*("harness", "ui", "capture"), *more])
"""
    said = {found.function: found for found in sensors.named_commands(source)}
    assert {name: found.about for name, found in said.items()} == {
        "close": "item",
        "alone": "run",
        "spread": "run",
    }

    def as_text(name: str) -> str:
        return "".join("…" if part is None else part for part in said[name].parts)

    # What comes after the list is not known here, and neither is what is spread in it.
    assert as_text("close") == "harness work land … --sha HEAD --repo=……"
    assert as_text("alone") == "harness land… --check…"
    assert as_text("spread") == "harness ui capture…"
    # Without its mark each of them is asked what it is about.
    for name, found in said.items():
        mark = f"# harness: commands-about {found.about}\ndef {name}("
        (finding,) = _found(tmp_path, source.replace(mark, f"def {name}("))
        assert finding.message.startswith(f"{name} names a harness command")
    # Words of another program, and a list that is only about words, are no command.
    others = (
        '[["git", "log"], ["harness"], ["harness", "doctor"], [], [wid, "harness"]]'
    )
    quiet = f"{MARKED}\n\ndef other(wid: str) -> object:\n    return {others}\n"
    assert _found(tmp_path, quiet) == []
