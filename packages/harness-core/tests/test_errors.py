"""Value-free errors: a planted value never reaches any rendered output, and the renderers never raise."""

import errno
import hashlib
import hmac
import io
import json
import os
import pickle
import random
import secrets
import subprocess
import sys
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

from harness_core import errors
from harness_core.errors import (
    HarnessError,
    Root,
    os_error,
    relativise,
    render,
    to_dict,
    value_free_main,
)
from harness_core.paths import HarnessPaths

KEY = bytes(range(32))


def planted() -> str:
    """A value built at test time, so the repository never holds it."""
    return "zq" + secrets.token_hex(10)


@pytest.fixture(autouse=True)
def fixed_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the path key, so these tests never touch the real state directory."""
    monkeypatch.setattr(errors, "_key_cache", KEY)
    monkeypatch.setattr(errors, "_key_failed_at", None)
    monkeypatch.setattr(errors, "_key_status", errors.KeyStatus("not_created"))


class LeakError(HarnessError):
    """A subclass with no new fields, as the leak engine declares one."""


class ClassRaises(Exception):
    @property
    def __class__(self) -> type:  # pyright: ignore[reportIncompatibleMethodOverride, reportIncompatibleVariableOverride]
        raise RuntimeError("class " + os.environ.get("PLANTED", ""))


class NameRaisesMeta(type):
    @property
    def __name__(cls) -> str:  # pyright: ignore[reportIncompatibleVariableOverride]
        raise RuntimeError("name " + os.environ.get("PLANTED", ""))


class NameRaises(Exception, metaclass=NameRaisesMeta):
    pass


class ErrnoRaises(OSError):
    @property
    def errno(self) -> int:  # pyright: ignore[reportIncompatibleVariableOverride]
        raise RuntimeError("errno " + os.environ.get("PLANTED", ""))


class GroupRaises(ExceptionGroup[Exception]):
    @property
    def exceptions(self) -> tuple[Exception, ...]:  # pyright: ignore[reportIncompatibleVariableOverride]
        raise RuntimeError("members " + os.environ.get("PLANTED", ""))


class GroupOfItself(ExceptionGroup[Exception]):
    @property
    def exceptions(self) -> tuple[Exception, ...]:  # pyright: ignore[reportIncompatibleVariableOverride]
        return (self,)


def chained(secret: str) -> HarnessError:
    try:
        try:
            raise ValueError(secret)
        except ValueError as inner:
            raise HarnessError("demo_failed", paths=["/" + secret]) from inner
    except HarnessError as outer:
        return outer


def hostile_exceptions(secret: str, home: Path) -> list[BaseException]:
    """Every shape of exception the renderers must survive, each carrying the planted value."""
    noted = ValueError(secret)
    noted.add_note(secret)
    mutated = HarnessError("demo_failed")
    mutated.code = secret + " text"
    mutated.rule = secret
    setattr(mutated, "detail", {"reason": secret + " x"})
    broken_paths = HarnessError("demo_failed")
    setattr(broken_paths, "_raw_paths", secret)
    no_detail = HarnessError("demo_failed")
    setattr(no_detail, "detail", None)
    return [
        ValueError(secret),
        noted,
        OSError(errno.ENOSPC, secret, "/" + secret, "/x/" + secret),
        FileNotFoundError(errno.ENOENT, secret, str(home / secret)),
        ExceptionGroup(secret, [ValueError(secret), OSError(secret)]),
        GroupRaises(secret, [ValueError(secret)]),
        GroupOfItself(secret, [ValueError(secret)]),
        ClassRaises(secret),
        NameRaises(secret),
        ErrnoRaises(errno.EIO, secret),
        chained(secret),
        HarnessError(
            "demo_failed",
            paths=["/opt/" + secret, Path("/srv") / secret],
            detail={"reason": "a " + secret},
        ),
        HarnessError(
            secret + " x",
            rule=secret + "!",
            detail={secret + " key": 1, "code": secret, "big": 10**5000},
        ),
        LeakError(
            "leak_input_unreadable",
            rule="R04",
            detail={"line": 12, "member_kind": "zip"},
        ),
        mutated,
        broken_paths,
        no_detail,
        KeyboardInterrupt(secret),
        SystemExit(secret),
    ]


def outputs(exc: BaseException, roots: errors.Roots | None) -> list[str]:
    stream = io.StringIO()

    def main() -> int:
        raise exc

    status = value_free_main(main, stream=stream)
    assert isinstance(status, int)
    text = [
        render(exc, roots=roots),
        json.dumps(to_dict(exc, roots=roots)),
        stream.getvalue(),
    ]
    if type(exc) is HarnessError or type(exc) is LeakError:
        text += [str(exc), repr(exc), repr(exc.args)]
    return text


def test_planted_value_never_rendered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = planted()
    monkeypatch.setenv("PLANTED", secret)
    monkeypatch.setenv("HOME", str(tmp_path))
    roots = (Root("$HOME", str(tmp_path)), Root("acme", str(tmp_path / "proj")))
    for exc in hostile_exceptions(secret, tmp_path / "outside-home"):
        for text in outputs(exc, roots) + outputs(exc, None):
            assert secret not in text, type(exc).__mro__[0].__qualname__


def test_naive_rendering_leaks_the_planted_value() -> None:
    """Red calibration: the inputs above do carry the value, and the obvious renderings print it."""
    secret = planted()
    exc = chained(secret)
    assert secret in "".join(traceback.format_exception(exc))
    assert secret in f"{OSError(errno.ENOSPC, secret, '/' + secret)}"
    assert secret in f"{ValueError(secret)}"


def test_render_fields_and_shape() -> None:
    error = HarnessError(
        "journal_write_short",
        rule="R04",
        detail={"written": 12, "expected": 40, "fsync": False, "ratio": 0.5},
    )
    assert error.args == ("journal_write_short",)
    assert render(error, roots=()) == (
        "error code=journal_write_short rule=R04 written=12 expected=40 fsync=false ratio=0.5"
    )
    assert to_dict(error, roots=()) == {
        "code": "journal_write_short",
        "rule": "R04",
        "written": "12",
        "expected": "40",
        "fsync": "false",
        "ratio": "0.5",
    }
    assert str(error) == render(error)
    assert repr(error) == f"HarnessError({render(error)})"


def test_detail_and_codes_are_validated() -> None:
    error = HarnessError(
        "Bad Code",
        rule="lowercase",
        detail={
            "Bad": 1,
            "code": "x",
            "ok": "token-1.2:3",
            "spaced": "a b",
            "n": 10**5000,
        },
    )
    line = render(error, roots=())
    assert line.startswith("error code=invalid_error_code rule=redacted ")
    assert "ok=token-1.2:3" in line
    assert "spaced=redacted" in line
    assert "n=redacted" in line
    assert "redacted_keys=2" in line


def test_os_error_mapping_keeps_only_names() -> None:
    cases = [
        (errno.ENOSPC, "journal_no_space"),
        (errno.EACCES, "journal_permission_denied"),
        (errno.EPERM, "journal_permission_denied"),
        (errno.EROFS, "journal_permission_denied"),
        (errno.ENOENT, "journal_not_found"),
        (errno.ELOOP, "journal_unsafe"),
        (errno.EIO, "journal_io_error"),
    ]
    for number, code in cases:
        exc = OSError(number, "message text", "/some/file")
        mapped = os_error("journal", exc)
        assert mapped.code == code
        assert mapped.detail["errno"] == errno.errorcode[number]
        assert mapped.detail["class"] == type(exc).__name__
        assert "message" not in render(mapped, roots=())
    assert os_error("journal", OSError(errno.ELOOP, "x")).detail["reason"] == "symlink"
    plain = os_error("file", ValueError("x"))
    assert plain.code == "file_io_error"
    assert "errno" not in plain.detail
    assert os_error("Bad Area", OSError(errno.EIO, "x")).code == "unknown_io_error"


def test_relativise_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    state = home / ".local" / "state" / "agent-harness"
    project = home / "work" / "acme"
    roots = (
        Root("$HOME", str(home)),
        Root("$STATE", str(state)),
        Root("acme", str(project)),
    )
    project.mkdir(parents=True)
    assert (
        relativise(state / "journal" / "s1" / "2026-01-01.jsonl", roots)
        == "$STATE/journal/s1/2026-01-01.jsonl"
    )
    assert relativise(project / "docs" / "a.md", roots) == "acme:docs/a.md"
    assert relativise(project, roots) == "acme:"
    assert relativise(home, roots) == "$HOME"
    assert relativise(home / "x y\nz", roots) == "$HOME/x%20y%0Az"
    assert relativise(Path(str(home) + "other") / "f", roots) == "<path:redacted>"
    monkeypatch.chdir(project)
    assert relativise("docs/b.md", roots) == "acme:docs/b.md"
    assert relativise(cast(Any, b"/elsewhere"), roots) == "<path:redacted>"
    assert relativise(cast(Any, 42), roots) == "<path:redacted>"
    assert (
        relativise(
            project, cast(Any, ((1, 2), ("not a token", "/x"), Root("$OK", "relative")))
        )
        == "<path:redacted>"
    )


def test_relativise_follows_symlinked_roots(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    assert relativise(link / "f", (Root("$STATE", str(real)),)) == "$STATE/f"


def test_outside_paths_are_keyed_never_plain(tmp_path: Path) -> None:
    secret = planted()
    target = f"/tmp/{secret}/file"
    token = relativise(target, (), key=KEY)
    expected = hmac.new(KEY, target.encode(), hashlib.sha256).hexdigest()[:8]
    assert token == f"<path:{expected}>"
    assert hashlib.sha256(target.encode()).hexdigest()[:8] not in token
    assert relativise(target, (), key=bytes(32)) != token
    assert relativise(target, ()) == "<path:redacted>"
    rendered = render(HarnessError("demo_failed", paths=[target]), roots=())
    assert rendered == f"error code=demo_failed path=<path:{expected}>"


def test_no_key_means_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(errors, "_key_cache", None)

    def no_paths() -> HarnessPaths:
        raise RuntimeError("unavailable")

    monkeypatch.setattr(errors, "_harness_paths", no_paths)
    assert errors.path_key() is None
    assert (
        render(HarnessError("demo_failed", paths=["/srv/x"]), roots=())
        == "error code=demo_failed path=<path:redacted>"
    )


def test_value_free_main_statuses() -> None:
    stream = io.StringIO()
    assert value_free_main(lambda: None, stream=stream) == 0
    assert value_free_main(lambda: 3, stream=stream) == 3
    assert value_free_main(lambda: "text", stream=stream) == 1  # pyright: ignore[reportArgumentType, reportReturnType]
    assert stream.getvalue() == ""

    def exits(code: object) -> Callable[[], int]:
        def main() -> int:
            raise SystemExit(code)

        return main

    assert value_free_main(exits(0), stream=stream) == 0
    assert value_free_main(exits(None), stream=stream) == 0
    assert value_free_main(exits(4), stream=stream) == 4
    assert value_free_main(exits("a message"), stream=stream) == 1
    assert stream.getvalue() == ""

    def interrupted() -> int:
        raise KeyboardInterrupt

    assert value_free_main(interrupted, stream=stream) == 130
    assert stream.getvalue() == "error code=interrupted\n"


def test_value_free_main_survives_a_broken_stream() -> None:
    class Broken(io.StringIO):
        def write(self, s: str, /) -> int:
            raise BrokenPipeError(errno.EPIPE, "closed")

    def fails() -> int:
        raise ValueError("x")

    assert value_free_main(fails, stream=Broken()) == 1


def test_pickle_round_trip_keeps_fields_and_class() -> None:
    error = HarnessError(
        "leak_cache_unavailable", rule="R12", paths=["/srv/x"], detail={"line": 3}
    )
    copy = pickle.loads(pickle.dumps(error))
    assert type(copy) is HarnessError
    assert copy.raw_paths == ("/srv/x",)
    assert render(copy, roots=()) == render(error, roots=())
    sub_error = LeakError("leak_cache_unavailable", detail={"line": 3})
    rebuild, args = sub_error.__reduce__()
    rebuilt = rebuild(*args)
    assert type(rebuilt) is LeakError
    assert render(rebuilt, roots=()) == render(sub_error, roots=())


def test_renderers_never_raise_fuzz(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Property test (addition B): random exceptions x random environment states x random roots."""
    secret = planted()
    monkeypatch.setenv("PLANTED", secret)
    rng = random.Random(20261212)
    exceptions = hostile_exceptions(secret, tmp_path)

    def paths_fail() -> HarnessPaths:
        raise RuntimeError(secret)

    real_paths = errors._harness_paths  # pyright: ignore[reportPrivateUsage]
    root_choices: list[errors.Roots | None] = [
        None,
        (),
        (Root("$HOME", str(tmp_path)),),
        ((secret + " bad", "/"),),  # pyright: ignore[reportAssignmentType]
        (Root("$HOME", "relative/path"), Root("acme", str(tmp_path))),
    ]
    for _ in range(400):
        with monkeypatch.context() as patch:
            state = rng.randrange(6)
            if state == 0:
                patch.delenv("HOME", raising=False)
            elif state == 1:
                patch.setenv("HOME", "relative/" + secret)
            elif state == 2:
                patch.setenv("XDG_STATE_HOME", "relative")
            elif state == 3:
                patch.setattr(errors, "_harness_paths", paths_fail)
            elif state == 4:
                patch.setattr(errors, "_key_cache", None)
                patch.setattr(errors, "_harness_paths", paths_fail)
            else:
                patch.setattr(errors, "_harness_paths", real_paths)
            exc = rng.choice(exceptions)
            roots = rng.choice(root_choices)
            assert render(exc, roots=roots).startswith("error code=")
            assert "code" in to_dict(exc, roots=roots)
            for text in outputs(exc, roots):
                assert secret not in text


def fresh_key(
    monkeypatch: pytest.MonkeyPatch, home: Path, state: Path | str | None = None
) -> None:
    """Forget the pinned key and point the harness at a home and state directory under tmp_path."""
    monkeypatch.setattr(errors, "_key_cache", None)
    monkeypatch.setattr(errors, "_key_failed_at", None)
    monkeypatch.setattr(errors, "_key_status", errors.KeyStatus("not_created"))
    monkeypatch.setenv("HOME", str(home))
    if state is None:
        monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    else:
        monkeypatch.setenv("XDG_STATE_HOME", str(state))


def test_salt_is_created_private_and_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fresh_key(monkeypatch, tmp_path / "home", tmp_path / "state")
    assert errors.path_key_status(load=False) == ("not_created", None)
    key = errors.path_key()
    assert key is not None and len(key) == errors.SALT_BYTES
    salt = tmp_path / "state" / "agent-harness" / "salt"
    assert salt.read_bytes() == key
    assert salt.stat().st_mode & 0o777 == 0o600
    assert salt.parent.stat().st_mode & 0o777 == 0o700
    assert errors.path_key_status() == ("ok", None)
    expected = hmac.new(key, b"/srv/x", hashlib.sha256).hexdigest()[:8]
    assert render(HarnessError("demo_failed", paths=["/srv/x"]), roots=()) == (
        f"error code=demo_failed path=<path:{expected}>"
    )
    fresh_key(monkeypatch, tmp_path / "home", tmp_path / "state")
    assert errors.path_key() == key


def test_key_failures_are_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    salt_dir = state / "agent-harness"
    salt_dir.mkdir(parents=True, mode=0o700)
    salt = salt_dir / "salt"
    cases: list[tuple[Callable[[], None], tuple[str, str | None]]] = []

    def wide() -> None:
        salt.write_bytes(bytes(32))
        salt.chmod(0o644)

    def short() -> None:
        salt.write_bytes(bytes(31))
        salt.chmod(0o600)

    def linked() -> None:
        target = tmp_path / "elsewhere"
        target.write_bytes(bytes(32))
        target.chmod(0o600)
        salt.symlink_to(target)

    def unreadable() -> None:
        salt.write_bytes(bytes(32))
        salt.chmod(0o000)

    cases = [
        (wide, ("unsafe", None)),
        (short, ("unsafe", None)),
        (linked, ("unsafe", "ELOOP")),
        (
            unreadable,
            ("unreadable", "EACCES") if os.geteuid() != 0 else ("unsafe", None),
        ),
    ]
    for make, expected in cases:
        if salt.is_symlink() or salt.exists():
            salt.chmod(0o600) if not salt.is_symlink() else None
            salt.unlink()
        make()
        fresh_key(monkeypatch, tmp_path / "home", state)
        assert errors.path_key() is None
        assert errors.path_key_status(load=False) == expected
        assert render(HarnessError("demo_failed", paths=["/srv/x"]), roots=()).endswith(
            "path=<path:redacted>"
        )
    salt.chmod(0o600)

    not_a_dir = tmp_path / "state-file"
    not_a_dir.write_text("x", encoding="utf-8")
    fresh_key(monkeypatch, tmp_path / "home", not_a_dir)
    assert errors.path_key() is None
    assert errors.path_key_status(load=False) == ("unreadable", "ENOTDIR")

    read_only = tmp_path / "read-only"
    read_only.mkdir(mode=0o500)
    try:
        fresh_key(monkeypatch, tmp_path / "home", read_only / "state")
        key = errors.path_key()
        if os.geteuid() != 0:
            assert key is None
            assert errors.path_key_status(load=False) == ("create_failed", "EACCES")
    finally:
        read_only.chmod(0o700)

    fresh_key(monkeypatch, tmp_path / "home", None)
    monkeypatch.setenv("HOME", "relative/home")
    assert errors.path_key() is None
    assert errors.path_key_status(load=False) == ("paths_unavailable", None)


def test_key_failure_is_cached_for_a_minute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fresh_key(monkeypatch, tmp_path / "home", None)
    monkeypatch.setenv("HOME", "relative/home")
    now = [1000.0]
    monkeypatch.setattr(errors, "_monotonic", lambda: now[0])
    calls = [0]
    original = errors._load_key  # pyright: ignore[reportPrivateUsage]

    def counting() -> tuple[bytes | None, errors.KeyStatus]:
        calls[0] += 1
        return original()

    monkeypatch.setattr(errors, "_load_key", counting)
    error = HarnessError("demo_failed", paths=["/srv/x"])
    for _ in range(5):
        render(error, roots=())
    assert calls[0] == 1
    now[0] += errors.KEY_RETRY_S - 1
    render(error, roots=())
    assert calls[0] == 1
    now[0] += 2
    render(error, roots=())
    assert calls[0] == 2
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    now[0] += errors.KEY_RETRY_S + 1
    assert errors.path_key() is not None
    assert errors.path_key_status(load=False) == ("ok", None)
    render(error, roots=())
    assert calls[0] == 3


def test_concurrent_first_use_agrees_on_one_salt(tmp_path: Path) -> None:
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
    }
    code = "from harness_core import errors; key = errors.path_key(); print(key.hex() if key else 'none')"
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", code], env=env, stdout=subprocess.PIPE, text=True
        )
        for _ in range(10)
    ]
    try:
        keys = {proc.communicate(timeout=60)[0].strip() for proc in procs}
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    assert len(keys) == 1 and "none" not in keys
    salt = tmp_path / "state" / "agent-harness" / "salt"
    assert salt.read_bytes().hex() in keys
    assert sorted(p.name for p in salt.parent.iterdir()) == ["salt"]


def test_unreadable_exit_code_is_a_value_free_failure() -> None:
    marker = planted()

    class BadExit(SystemExit):
        @property
        def code(self) -> int:  # pyright: ignore[reportIncompatibleVariableOverride]
            raise RuntimeError(marker)

    def fail() -> int:
        raise BadExit()

    stream = io.StringIO()
    assert value_free_main(fail, stream=stream) == 1
    assert marker not in stream.getvalue()


@pytest.mark.parametrize("status", [-256, -1, 255, 256, 512])
def test_out_of_range_status_cannot_become_success(status: int) -> None:
    def stop() -> int:
        raise SystemExit(status)

    expected = 255 if status == 255 else 1
    assert value_free_main(stop) == expected
    assert value_free_main(lambda: status) == expected


def test_huge_errno_is_safe_to_render() -> None:
    marker = planted()
    error = OSError(10**5000, marker)
    mapped = os_error("file", error)
    assert mapped.code == "file_io_error"
    assert marker not in render(mapped)
    assert len(render(error)) < 100


def test_value_free_boundary_survives_base_exception_in_output() -> None:
    class Broken(io.StringIO):
        def write(self, s: str, /) -> int:
            raise SystemExit(planted())

    class ErrnoExit(OSError):
        @property
        def errno(self) -> int:  # pyright: ignore[reportIncompatibleVariableOverride]
            raise SystemExit(planted())

    def fail() -> int:
        raise ValueError(planted())

    assert render(ErrnoExit()).startswith("error code=internal_error")
    assert to_dict(ErrnoExit())["code"] == "internal_error"
    assert value_free_main(fail, stream=Broken()) == 1
