"""Each command of `harness` works once from beginning to end, in an invented repository and an empty home.

Whoever adds a command writes one line for it here. A new test file is hardly ever needed for one."""

import json
import os
import re
import signal
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Final

import pytest
from tests import limits
from tests.copies_repo import skip_copy_sync

import harness_cli
from harness_cli import gone
from harness_core import (
    anywhere,
    ask,
    content,
    machines,
    paths,
    run_service,
    trip,
    ways_compare,
)
from harness_core.run_service import Outcome

HELP: Final = "usage"
# What is typed one after the other, how it ends, and words that have to stand in the answer.
_Step = tuple[str, int, str]
STEPS: Final[dict[str, list[_Step]]] = {
    "brief": [("", 0, "Harness brief (shop)")],
    "radar": [
        ("", 0, "Workspace:"),
        ("claim src/shop.py", 0, "Claimed 1 path(s)"),
        ("who src/shop.py", 0, "src/shop.py"),
        ("threads", 0, "No T3 here."),
    ],
    "work": [
        ("start shelf --offline --files src/shop.py", 0, "shelf"),
        ("status", 0, "shelf"),
        ("sync", 3, "OFFLINE"),
    ],
    # The change has no test, and nobody asks for one.
    "verify": [("src/shop.py", 0, "verify: OK")],
    "lock": [
        ("acquire deploy", 0, "Acquired lock 'deploy'"),
        ("status", 0, "deploy"),
        ("release deploy --force", 0, "deploy"),
        ("status", 0, "none active"),
    ],
    "migration": [("status", 0, "no folder of migrations here")],
    "doctor": [("", 3, "checkout")],
    "desk": [("", 3, "The desk belongs to threads of T3")],
    "handed": [("", 3, "The desk belongs to threads of T3")],
    "older": [("", 0, "0 open, 0 critical")],
    "ui": [
        ("status", 0, "none recorded yet"),
        ("routes src/shop.py", 0, "0 affected route(s)"),
    ],
    "consult": [("src/shop.py", 1, "consult_unknown_author")],
    "roster": [("", 1, "settings_missing")],
    "run": [("--limit 20s -- true", 70, "room_not_set")],
    "machines": [("", 0, "[room]")],
    "disk": [("", 0, "GB are free")],
    "move": [("", 0, "names no other machine")],
    "copies": [
        ("status", 1, "There is no copy"),
        ("write", 0, "Everything is in it."),
        ("write --gives-way", 0, "Everything is in it."),
        ("status", 0, ""),
    ],
    "where": [
        ("the prices", 0, "src/app.py\n 1. 6-8 prices"),
        ("--show src/shop.py:price", 0, "def price() -> int:\n    return 1"),
        ("elephants", 1, "Nothing in this program has one of these words"),
    ],
    "reach": [("HEAD~1..HEAD", 0, "")],
    "bench": [
        ("label", 0, "0 moments sorted"),
        ("try no.such:part", 1, "There is no such function"),
        ("check-the-judge", 1, "There is no such trial"),
        ("halves reader --since 2026-12-27", 0, "Objections for 100 answers"),
    ],
    "numbers": [
        ("", 0, "Nothing has been counted yet"),
        ("count", 0, "Worse than before on two days: 0."),
        ("--json", 0, '"projects": []'),
        ("why", 0, "Nothing was worse"),
        ("did hours smaller", 0, "Noted for: Hours"),
    ],
    "routes": [("", 0, "/prices")],
    "stats": [("", 0, "Harness Scoreboard (shop")],
    "eval": [("list", 1, "evals_cases_not_found")],
    "vault": [("list", 3, "This machine has no sign-in to the vault.")],
    "creds": [("list", 0, '"credentials": []')],
    "leak": [("scan --tree", 0, ""), ("status", 3, "Protection is not active")],
    "scale": [("show", 3, "No agent home.")],
    "skills": [("validate", 1, "skill_checkout_missing")],
    "gc": [("", 0, "Harness GC (shop)")],
    "sensors": [
        ("src/shop.py", 0, "sensors: OK"),
        ("src/swallows.py", 3, "arch.silent_except"),
    ],
    "onboard": [("--help", 0, HELP)],
    "readings": [("--days 1", 0, "")],
    "rules": [("", 0, "Nobody keeps general rules here."), ("why price", 1, "")],
    "history": [("status", 1, "history_zone_unset")],
    "commits": [("status", 1, "No machine is the place")],
    "ways": [("", 0, "This project names no ways yet")],
    "tickets": [
        ("", 0, "Nobody writes the tickets"),
        ("leave shop", 0, "SHOP are left alone"),
        ("show SHOP-1", 1, "Nobody works on SHOP-1"),
    ],
    "listener": [
        ("status", 1, "The listener does not answer"),
        ("texts", 0, "No day is over yet"),
    ],
    "reader": [("", 0, "no turn has ended here")],
    "memory": [("find price", 0, "No note matched."), ("status", 0, "project notes")],
    "verify-changed": [("src/shop.py", 0, "verify: OK")],
    "land-check": [("src/shop.py", 0, "land-check: OK")],
    "tk": [("projects", 3, "tickets_unconfigured")],
    "project": [("nothing", 2, "usage: harness project add")],
    "release": [("--help", 0, HELP)],
    "live": [
        ("", 0, "doesn't say how it goes live"),
        ("go", 2, "doesn't say how it goes live"),
    ],
    "hooks": [("status", 3, "No approved workspace hooks found.")],
    "compact": [
        ("status", 3, "Claude Code"),
        ("packets", 0, "with a packet: 0 pieces"),
    ],
    "neighbours": [("", 0, "")],
    "handed-there": [("", 0, '"code": "handed_failed"')],
    "rules-there": [("", 0, "no answer")],
}


@pytest.fixture
def shop(
    tmp_path: Path,
    isolated_agent_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    root, home = tmp_path / "shop", tmp_path / "home"
    (root / "src").mkdir(parents=True)
    home.mkdir()
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", str(tmp_path / "no-program"))
    (home / ".gitconfig").write_text(
        "[user]\nname = Writer\nemail = writer@example.org\n[init]\ndefaultBranch = main\n"
    )

    def git(*words: str) -> None:
        subprocess.run(["git", *words], cwd=root, check=True, capture_output=True)

    git("init", "-q")
    (root / "pyproject.toml").write_text('[project]\nname = "shop"\nversion = "1"\n')
    (root / "src/shop.py").write_text("def price() -> int:\n    return 1\n")
    (root / "src/swallows.py").write_text(
        "try:\n    import shop\nexcept Exception:\n    pass\n"
    )
    git("add", "--", "pyproject.toml", "src")
    git("commit", "-qm", "at first")
    (root / "src/app.py").write_text(
        "from fastapi import FastAPI\n\napp = FastAPI()\n\n\n"
        '@app.get("/prices")\ndef prices() -> list[int]:\n    return [1]\n'
    )
    git("add", "--", "src/app.py")
    git("commit", "-qm", "the prices")
    monkeypatch.chdir(root)
    return root


@pytest.mark.parametrize("command", STEPS)
def test_it_works_from_beginning_to_end(
    shop: Path,
    command: str,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    if command == "copies":
        skip_copy_sync(monkeypatch)
    for words, code, says in STEPS[command]:
        with open(os.devnull) as nothing:
            monkeypatch.setattr(sys, "stdin", nothing)
            ended = harness_cli.main([command, *words.split()])
        # A reader in the background limits itself by one. Left behind, it would end all tests two minutes later.
        signal.alarm(0)
        out, err = capfd.readouterr()
        assert (ended, "Traceback" in err) == (code, False), (words, out, err)
        assert says.lower() in (out + err).lower(), (words, out, err)


def test_no_command_is_left_out(capsys: pytest.CaptureFixture[str]) -> None:
    """Asked for a command that is not there, it names those that people type."""
    assert harness_cli.main(["no-such-command"]) == 2
    named = capsys.readouterr().err.split("{")[1].split("}")[0].split(",")
    assert harness_cli.main(["--help"]) == 0
    older = capsys.readouterr().out.rsplit("{", 1)[1].split("}")[0].split(",")
    assert {*STEPS} == {*named, *older, "neighbours", "handed-there", "rules-there"}


def test_a_command_that_is_gone_says_what_does_its_job_now(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    there = harness_cli._COMMANDS  # pyright: ignore[reportPrivateUsage]
    for words in gone._GONE:  # pyright: ignore[reportPrivateUsage]
        assert harness_cli.main([words[0], "--workspace", "x", *words[1:], "-h"]) == 2
        out, err = capsys.readouterr()
        was, now = err.split(" is gone: ")
        assert (out, was) == ("", f"`harness {' '.join(words)}`")
        named = [one.split() for one in now.split("`")[1::2]]
        assert all(one[1] in there for one in named if one[0] == "harness"), now
    # A hook of an older version that is left somewhere disturbs nobody.
    event = tmp_path / "event"
    event.write_text('{"session_id": "x", "hook_event_name": "PreToolUse"}')
    with event.open() as asked, monkeypatch.context() as given:
        given.setattr(sys, "stdin", asked)
        assert harness_cli.main(["team", "brief"]) == 0
    assert capsys.readouterr() == ("", "")
    # The check that people also type like this is no landing, and stays.
    assert not gone.said(["land-check", "src"])
    assert harness_cli.main(["land", "check", "--help"]) == 0
    assert "usage: harness land-check" in capsys.readouterr().out
    assert harness_cli.main(["--version"]) == 0
    assert "which is not an installed version" in capsys.readouterr().out


def test_a_ticket_is_printed_as_its_own_program_prints_it(
    shop: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    program = shop.parent / "tickets"
    program.write_text(
        '#!/bin/sh\n[ "$1 $2 $3" = "issue view EX-12" ] || { echo no such ticket >&2; exit 1; }\n'
        '[ -n "$4" ] && echo "{}" || printf "EX-12  Shelf\\nTo do\\n"\n'
    )
    program.chmod(0o755)
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", str(program))
    for words in ("show EX-12", "show ex-12", "context EX-12"):
        assert harness_cli.main(["work", *words.split()]) == 0
        assert capfd.readouterr().out == "EX-12  Shelf\nTo do\n", words
    assert harness_cli.main(["work", "show", "EX-12", "--json"]) == 0
    assert capfd.readouterr().out == "{}\n"
    assert harness_cli.main(["work", "show", "EX-13"]) == 1
    assert "no such ticket" in capfd.readouterr().out
    # With a file of that name it is about the file, as before.
    (shop / "EX-12").touch()
    assert harness_cli.main(["work", "context", "EX-12"]) == 0
    assert "Shelf" not in capfd.readouterr().out


def _commit(said: str) -> None:
    subprocess.run(["git", "add", "--", ".harness.toml", "src"], check=True)
    subprocess.run(["git", "commit", "-qm", said], check=True)


@pytest.fixture
def two_more(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Two other machines that have room. What travels is laid out as a trip does it, and has nothing but what a trip gives it."""
    those = {name: trip.Machine((), "", "", name) for name in ("two", "three")}

    def travel(machine: trip.Machine, *, repo: Path, tree: str, argv: list[str], back: Path, take: Callable[[], bool], **_: object) -> trip.Arrival:  # fmt: skip
        assert take()
        own = tmp_path / machine.folder / tree
        for name in ("home", "tmp", "out"):
            (own / name).mkdir(parents=True)
        with content.pack(repo, tree) as pack:
            assert pack.stdout
            content.unpack(pack.stdout, own / "src", tree)
        env = {"HOME": own / "home", "TMPDIR": own / "tmp", "HARNESS_OUT": own / "out", "UV_PYTHON": sys.executable, "USER": machine.folder}  # fmt: skip
        done = subprocess.run(argv, cwd=own / "src", env={"PATH": os.environ["PATH"], **env}, check=False)  # fmt: skip
        (own / "out").rename(back)
        return trip.Arrival(Outcome("finished", done.returncode), brought=True)

    def everyone(*_: object) -> dict[str, trip.Machine]:
        return {machines.HERE: trip.Machine((), "", "", "here"), **those}

    def look(asked: dict[str, trip.Machine], *_: object) -> dict[str, anywhere.Seen]:
        free = {name: anywhere.Seen("", 9, idle=1) for name in those if name in asked}
        return free | {machines.HERE: anywhere.Seen("cores_taken")}

    # These tests can hold a place themselves, and then nothing goes on to another machine.
    monkeypatch.setattr(run_service, "outside", lambda: None)
    monkeypatch.setattr(machines, "unasked", everyone)
    monkeypatch.setattr(anywhere, "look", look)
    monkeypatch.setattr(trip, "together", dict)
    monkeypatch.setattr(trip, "travel", travel)


@pytest.mark.parametrize("where", ["here", "elsewhere"])
def test_no_way_that_differs_passes_without_a_word(
    where: str, request: pytest.FixtureRequest, shop: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:  # fmt: skip
    """One difference is asked for, one only by the word of the model, and one way fails. Times are no difference. On other machines it
    comes out in the same way, and both of them have to say so."""
    if away := where != "here":
        request.getfixturevalue("two_more")
    ways = {
        "prices": "date +%N > $OUT/now.txt; grep return src/shop.py > $OUT/prices.txt",
        "taxes": "cp src/taxes.txt $OUT; echo at $(date +%N) of $PWD >> $OUT/taxes.txt",
        "opens": "test ! -e src/broken",
        "home": "ls -A $HOME > $OUT/home.txt",
    }
    lines = "".join(f"{name} = {json.dumps(said)}\n" for name, said in ways.items())
    (shop / ".harness.toml").write_text(f"[ways]\n{lines}")
    (shop / "src/taxes.txt").write_text("19 %\n")
    _commit("the ways")
    (shop / "src/shop.py").write_text("def price() -> int:\n    return 2\n")
    (shop / "src/taxes.txt").write_text("7 %\n")
    (shop / "src/broken").touch()
    _commit("A thing costs 2 from now on")

    def model(_system: str, text: str, **_limits: object) -> ask.Reply:
        rows = re.findall(r"^(\d+)\. (\w+):", text, re.M)
        words = {"prices": "costs 2 from now on", "taxes": "taxes are 7 % now"}
        said = [{"n": int(n), "is": "meant", "words": words[at]} for n, at in rows]
        return ask.Reply({"answers": said}, "", 90, 10, 0.1)

    monkeypatch.setattr(ask, "ask", model)
    assert harness_cli.main(["ways", "run", "--old", "HEAD~1"]) == 1
    out, err = capfd.readouterr()
    assert (" s, on two and three, " in out, bool(err)) == (away, away), err
    assert "prices: different, as asked · “costs 2 from now on”" in out
    assert "taxes: DIFFERENT, NOBODY ASKED FOR IT" in out and "19 %" in out
    assert "opens: FAILS NOW, DIDN'T BEFORE" in out and "home: same" in out
    assert harness_cli.main(["ways"]) == 0
    assert "taxes: DIFFERENT" in capfd.readouterr().out
    left = (paths.resolve().state / "ways/now").iterdir()
    assert not [one for one in left if one.is_dir()]


@pytest.mark.usefixtures("two_more")
def test_what_is_wrong_on_one_machine_alone_stops_nothing_and_is_said(
    shop: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """The first machine lacks a program, somebody keeps it busy, and the new version doesn't get along with it. What was asked for is
    different on both, and that makes nothing else of the first one true."""

    def model(_system: str, text: str, **_limits: object) -> ask.Reply:
        rows = re.findall(r"^(\d+)\. asked: price", text, re.M)
        said = [{"n": int(n), "is": "meant", "words": "costs 2 from now on"} for n in rows]  # fmt: skip
        return ask.Reply({"answers": said}, "", 0, 0, 0)

    monkeypatch.setattr(ask, "ask", model)
    ways = {
        "asked": "cp src/shop.py $OUT/price; if [ x$USER = xtwo ]; then cp src/taxes.txt $OUT; fi",
        "lacks": "test x$USER != xtwo && cp src/taxes.txt $OUT",
        "busy": "if [ x$USER = xtwo ]; then cp src/taxes.txt $OUT; fi",
        "breaks": "test x$USER != xtwo || test ! -e src/new",
    }
    lines = "".join(f"{name} = {json.dumps(said)}\n" for name, said in ways.items())
    (shop / ".harness.toml").write_text(f"[ways]\n{lines}")
    (shop / "src/taxes.txt").write_text("19 %\n")
    _commit("the ways")
    (shop / "src/new").touch()
    _commit("Something else")
    (shop / "src/taxes.txt").write_text("7 %\n")
    (shop / "src/shop.py").write_text("def price() -> int:\n    return 2\n")
    _commit("A thing costs 2 from now on")
    assert harness_cli.main(["ways", "run", "--old", "HEAD~2", *ways]) == 1
    out, _ = capfd.readouterr()
    assert (
        "breaks: same" in out and "fails now, didn't before on two, and not on" in out
    )
    assert "busy: same" in out and "nobody asked for it on two, and not on" in out
    assert "asked: different, as asked · “costs 2 from now on”" in out
    assert "lacks: DIFFERENT, NOBODY ASKED FOR IT" in out, (
        "what the first one can't see"
    )


@pytest.mark.parametrize(
    ("name", "runs", "shown"),
    [
        ("a.txt", ["done 12:01 ok", "done 12:02 ok", "done 12:44 ok"], 0),
        ("a.txt", ["done 12:01 ok", "done 12:02 ok", "done 12:44 failed"], 1),
        ("a.txt", ["id 41", "id 42", "id"], 1),
        ("a.txt", ["a\nid 41\nb", "a\nid 42\nb", "a\nid 43"], 1),
        ("a.txt", ["a\ntry 1\nb", "a\nb", "a\nlost it\nb"], 1),
        ("a.csv", ["n,at\n5,1:01", "n,at\n5,1:02", "n,at\n6,1:03"], 1),
        ("a.json", ['{"id":1,"n":5}', '{"id":2,"n":5}', '{"id":3,"n":6}'], 1),
        ("a.json", ['{"id":1,"n":5}', '{"id":2,"n":5}', '{"id":null,"n":5}'], 1),
        ("a.json", ['["b","a"]', '["a","b"]', '["a"]'], 1),
        ("a.png", ["\0a", "\0a", "\0b"], 1),
        ("a.json", ['{"cents":1000000}', '{"cents":1000000}', '{"cents":2000000}'], 1),
        ("a.txt", ["id 1a2b3c4", "id 1a2b3c4", "id 9f8e7d6"], 1),
        ("a.txt", ["a\nmaybe\nsum 5\nb", "a\nsum 5\nb", "a\nb"], 1),
        ("a.txt", ["a\nstatus 200\nb", "a\nb", "a\nstatus 500\nb"], 1),
        ("a.csv", ["n,t\na,100\nb,200", "n,t\na,100\nb,200", "n,t\na,105\nb,99999"], 2),
        ("a.csv", ["n,t\na,0\nb,0", "n,t\na,0\nb,0", "n,t\na,5\nb,99999"], 2),
        ("a.json", ['{"o":{"a-1":5}}', '{"o":{"a-2":5}}', '{"o":{"a-3":5}}'], 0),
        ("a.json", ['{"o":{"a-1":5}}', '{"o":{"a-2":5}}', '{"o":{"a-3":6}}'], 1),
    ],
)
def test_noise_hides_nothing_else(name: str, runs: list[str], shown: int) -> None:
    """Two runs of the old version and one of the new one: only what differs between the first two is left out."""
    one, two, new = ({name: said.encode()} for said in runs)
    seen = ways_compare.compare([one, two], [new], [str] * 3)
    assert len(seen.differences) == shown, seen


@pytest.mark.parametrize(
    ("old", "new", "shown"),
    [
        (["ok", "ok"], ["ok, 3 rows were left out", "ok, nobody came"], True),
        (["ok", "ok"], ["ok", "no"], False),
        (["a\nb\nc\nd"] * 2, ["a\nlost\nb\nc\nd", "a\nb\nc\nlost\nd"], True),
        # It comes at a moment that is another one each time, and did so before.
        (["lost\na\nb\nc", "a\nb\nc\nlost"], ["a\nlost\nb\nc", "a\nb\nlost\nc"], False),
        # A line that is there only sometimes, and says the same then.
        (["a\nb", "a\nok\nb", "a\nok\nb"], ["a\nfailed\nb"] * 2, True),
        (
            ["a\nb", "a\n200 in 1:02\nb", "a\n200 in 1:07\nb"],
            ["a\n500 in 1:03\nb", "a\n500 in 1:09\nb"],
            True,
        ),
        (
            ["a\nb", "a\n200 in 1:02\nb", "a\n200 in 1:07\nb"],
            ["a\n200 in 1:03\nb", "a\n200 in 1:09\nb"],
            False,
        ),
    ],
)
def test_what_comes_a_second_time_counts_wherever_it_is(
    old: list[str], new: list[str], shown: bool
) -> None:
    olds, news = ([{"a.txt": said.encode()} for said in side] for side in (old, new))
    plain = [str] * (len(olds) + len(news))
    seen = ways_compare.compare(olds, news, plain)
    assert (len(seen.differences) > 0) == shown, seen
    # A new file is one, whatever number is in its name.
    lost = [one | {f"lost-{i}.log": b"x"} for i, one in enumerate(news)]
    seen = ways_compare.compare(olds, lost, plain)
    assert any(one.file == "lost-0.log" for one in seen.differences), seen


def test_it_starts_as_a_program_of_its_own(shop: Path) -> None:
    """The others run in this process, which has long loaded what a new one still has to find."""
    ran = subprocess.run(
        [sys.executable, "-m", "harness_cli", "lock", "status", "--json"],
        cwd=shop, env={**os.environ, "PYTHONWARNINGS": "error"}, capture_output=True, text=True,
    )  # fmt: skip
    assert ran.returncode == 0, ran.stderr
    assert json.loads(ran.stdout) is not None and not ran.stderr


def test_a_command_that_is_gone_stops_no_step_of_an_agent(shop: Path) -> None:
    """A machine can still have its hook. The event of a large edit comes in pieces, with its name at the end."""
    large = {"tool_input": {"content": "x" * 300_000}}
    for said, code in (
        (json.dumps({**large, "hook_event_name": "PreToolUse"}), 0),
        (json.dumps({"hookEventName": "PreInvocation", **large}), 0),
        (json.dumps({"asks": "hook_event_name"}), 2),
        (json.dumps(["hook_event_name"]), 2),
        ('{"hook_event_name": "PreToolUse", ', 2),
        ("", 2),
    ):
        ran = subprocess.run(
            [sys.executable, "-m", "harness_cli", "team", "brief"],
            cwd=shop, input=said, capture_output=True, text=True, timeout=30,
        )  # fmt: skip
        assert ran.returncode == code, (said[-60:], ran.stderr)
        assert ("`harness team` is gone" in ran.stderr) == bool(code)


def test_the_101st_test_file_is_refused_and_one_that_is_too_long(
    tmp_path: Path,
) -> None:
    """Also a helper, and one that lies elsewhere. This repository itself keeps to it."""
    for path in ("tests/helper.py", "web/shelf.test.mjs", "src/test_shelf.py"):
        (tmp_path / path).parent.mkdir(exist_ok=True)
        (tmp_path / path).write_text("x\n" * limits.MOST_LINES)
    (tmp_path / "src/shelf.py").write_text("x\n" * 5000)
    for number in range(limits.MOST_FILES - 3):
        (tmp_path / f"tests/test_{number}.py").touch()
    assert not limits.wrong(tmp_path)
    (tmp_path / "tests/helper.py").write_text("x\n" * (limits.MOST_LINES + 1))
    (tmp_path / "tests/one_more.py").touch()
    many, long = limits.wrong(tmp_path)
    assert many.startswith("101 test files") and "Write the case into a file" in many
    assert long.startswith("tests/helper.py has 1001 lines")
    here = Path(limits.__file__).parents[1]
    assert not limits.wrong(here)
    ci = (here / ".github/workflows/ci.yml").read_text()
    assert f"timeout -k 10 {limits.MOST_MINUTES}m uv run --no-sync pytest\n" in ci
