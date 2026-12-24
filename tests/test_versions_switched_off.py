"""A machine that does not follow model versions answers as if there were no record."""

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import (
    consult,
    history_night,
    line_versions,
    paths,
    radar,
    selection,
    version_trials,
)
from harness_core.errors import HarnessError

from .test_line_versions import A, B, Host, state
from .test_line_versions import host as host
from .test_version_upgrade import Ledger, advance, at
from .test_version_upgrade import bare as bare
from .test_version_upgrade import ledger as ledger

type Capture = pytest.CaptureFixture[str]


def switch(text: str | None) -> None:
    path = paths.resolve().host_toml
    path.unlink(missing_ok=True)
    if text is not None:
        path.write_text(text)


def answers(host: Host, tmp_path: Path, cap: Capture) -> dict[str, Any]:
    """What everybody who asks for a model gets."""
    workspace = tmp_path / "repo"
    workspace.mkdir(exist_ok=True)
    (workspace / ".harness.toml").write_text("""
[review]
cross_provider_review = false
[[review.allowed_models]]
providerInstanceId = "north"
line = "sky-astra"
effort = "xhigh"
""")
    found: dict[str, Any] = {
        "consult": consult.pick_reviewer_target(
            workspace, author_provider="claude", lookup_author=False
        ),
        "copied": host.catalog().current("north", B),
        "trial": host.model(trial=True),
    }
    for args in (
        ("resolve", "north/sky-astra", "--effort", "xhigh"),
        ("resolve", f"north/{B}"),
        ("advise", "--kind", "review"),
        ("advise", "--kind", "docs"),
        (),
    ):
        status = harness_cli.main(["roster", *args[:1], "--json", *args[1:]])
        found[" ".join(args)] = (status, json.loads(cap.readouterr().out))
    return found


@pytest.mark.parametrize(
    "off",
    [None, "", "[room]\ncores = 1\n", "[model_versions]\non = false\nx = 1\n"],
)
def test_nobody_reads_or_says_anything(
    host: Host,
    ledger: Ledger,
    tmp_path: Path,
    capsys: Capture,
    monkeypatch: pytest.MonkeyPatch,
    off: str | None,
) -> None:
    from harness_cli import onboarding

    ledger.add(B, hours=1, clean=True)
    at(host, 25)
    host.say("back", B, "owner")
    kept = line_versions.store().read_bytes()
    # The owner sent B back, so everybody gets another one than without a record.
    on = answers(host, tmp_path, capsys)
    assert on["consult"]["target"]["model"] == A == on["copied"]
    switch(off)
    with monkeypatch.context() as patch:
        # Nobody even looks where it is kept.
        patch.setattr(line_versions, "store", lambda: pytest.fail("read"))
        found = answers(host, tmp_path, capsys)
    assert found["consult"]["target"]["model"] == B == found["copied"]
    session, _ = radar.build_brief(paths.resolve(), tmp_path, shm_root=tmp_path / "no")
    assert "odel version" not in session and onboarding.line_versions_check() is None
    # Nobody can write either, whichever way they come.
    with pytest.raises(HarnessError, match="line_versions_off"):
        version_trials.advance(host.catalog())
    with pytest.raises(HarnessError, match="line_versions_off"):
        host.say("use", A, "owner")
    assert line_versions.store().read_bytes() == kept
    # It is what a machine gives that follows them and has nothing on record yet.
    shutil.rmtree(line_versions.store().parent)
    assert answers(host, tmp_path, capsys) == found
    switch("[model_versions]\non = true\n")
    assert answers(host, tmp_path, capsys) == found
    assert not line_versions.store().parent.exists()


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("[rooom]\n\n[model_versions]\non = true\n", "(unknown part, known are"),
        ("[model_versions\non = true\n", "(not readable as toml)"),
        ("[model_versions]\nonn = true\n", "([model_versions] needs on = true or"),
        ('[model_versions]\non = "true"\n', "([model_versions] needs on = true or"),
        ("[model_versions]\non = 1\n", "([model_versions] needs on = true or"),
        ("[model_versions]\n", "([model_versions] needs on = true or"),
        ("model_versions = true\n", "([model_versions] needs on = true or"),
        (None, "(not a plain file)"),
    ],
)
def test_a_file_that_nobody_can_read_is_said_everywhere(
    host: Host,
    ledger: Ledger,
    tmp_path: Path,
    capsys: Capture,
    monkeypatch: pytest.MonkeyPatch,
    text: str | None,
    why: str,
) -> None:
    """One slip in it must not end what people decided without a word."""
    from harness_cli import onboarding

    at(host, 1)
    host.say("back", B, "owner")
    kept = line_versions.store().read_bytes()
    file = paths.resolve().host_toml
    switch(text)
    if text is None:
        file.mkdir()
    # It gives what a machine gives that follows nothing. But now that is said.
    assert host.model() == B and not line_versions.switched_on()
    monkeypatch.setattr(history_night, "line", lambda: "Some news.")
    said = f"{file} is not valid {why}"
    brief, _ = radar.build_brief(paths.resolve(), tmp_path, shm_root=tmp_path / "no")
    first, warning, *rest = brief.splitlines()
    assert first.startswith("Harness brief") and warning.startswith(said)
    assert "no choice and no trial holds" in warning and "Some news." in rest
    check = onboarding.line_versions_check()
    assert check and check.state == "you" and check.message == warning
    for args in (
        (),
        ("resolve", "north/sky-astra"),
        ("advise", "--kind", "docs"),
        ("versions",),
        ("use", f"north/{A}", "--by", "owner", "--reason", "x"),
    ):
        harness_cli.main(["roster", *args])
        assert warning in capsys.readouterr().out, args
    assert line_versions.store().read_bytes() == kept


@pytest.mark.parametrize(
    "args",
    [
        ("versions",),
        ("upgrade",),
        ("use", f"north/{B}", "--by", "owner", "--reason", "x"),
        ("back", f"north/{B}", "--by", "owner", "--reason", "x"),
        ("pin", f"north/{B}", "--by", "owner", "--reason", "x"),
        ("release", "north/sky-astra", "--by", "owner", "--reason", "x"),
        ("allow", f"north/{B}", "--by", "owner", "--reason", "x"),
        ("noted", "0123abcd"),
    ],
)
def test_every_command_says_that_it_is_switched_off(
    host: Host,
    bare: Ledger,
    capsys: Capture,
    args: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def never(*_: object) -> None:
        raise AssertionError("no sync either")

    monkeypatch.setattr(selection, "drain", never)
    switch(None)
    assert harness_cli.main(["roster", *args]) == 1
    said = capsys.readouterr().out
    assert said.startswith("line_versions_off · This machine does not follow model")
    assert len(said.splitlines()) == 1
    assert not line_versions.store().parent.exists()


def test_what_was_recorded_holds_again_when_it_is_switched_on(
    host: Host, ledger: Ledger
) -> None:
    at(host, 1)
    host.say("back", B, "owner")
    switch(None)
    assert host.model() == B and line_versions.load().lines == {}
    switch("[model_versions]\non = true\n")
    assert host.model() == A and state().left[B].by == "owner"
    assert advance(host, 2) == []
