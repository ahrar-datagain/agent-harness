"""Value-free errors: one error type, one errno mapping and one renderer that never prints a value.

Every log line, hook error, `doctor --json` field and tool result made from an error carries only:

- a code, ``<area>_<what>`` (for example ``journal_write_short``);
- an optional rule id (for example ``R04``);
- paths, shown only relative to known roots: ``<project>:rel``, ``$STATE/rel``, ``$HOME/rel``;
- enum-like detail tokens (errno names, reasons, counts).

It never carries raw exception text, which can hold a value. A path under no known root is shown as
``<path:xxxxxxxx>``: an HMAC-SHA256 of the path, keyed by a random per-install salt, so the token is stable on one
machine for correlation but cannot be dictionary-checked anywhere else. Without the salt it is ``<path:redacted>``,
never an unkeyed hash.

`render`, `to_dict` and `value_free_main` never raise, whatever the state of the process or the exception. They never
read an exception's message, ``args``, notes, cause or context.
"""

import errno as _errno
import hashlib
import hmac
import math
import os
import re
import stat
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Final, NamedTuple, TextIO, TypeGuard, cast
from urllib.parse import quote

if TYPE_CHECKING:
    from harness_core.paths import HarnessPaths

__all__ = [
    "SALT_BYTES",
    "Detail",
    "HarnessError",
    "KeyStatus",
    "Root",
    "Roots",
    "os_error",
    "path_key",
    "path_key_status",
    "relativise",
    "render",
    "to_dict",
    "value_free_main",
]

type Detail = int | float | bool | str
"""A detail value: a number, a flag, or an enum-like token matching ``[A-Za-z0-9_.:-]{1,64}``."""


class Root(NamedTuple):
    """A known root for value-free paths. ``token`` is ``$NAME`` (shown as ``$NAME/rel``) or a project id (``id:rel``)."""

    token: str
    path: str


type Roots = tuple[Root, ...]

SALT_BYTES: Final = 32

_CODE_RE: Final = re.compile(r"[a-z][a-z0-9_]{2,63}")
_AREA_RE: Final = re.compile(r"[a-z][a-z0-9]{1,15}")
_RULE_RE: Final = re.compile(r"[A-Z][A-Za-z0-9.-]{0,15}")
_KEY_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,31}")
_TOKEN_RE: Final = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_CLASS_RE: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_DOLLAR_TOKEN_RE: Final = re.compile(r"\$[A-Z][A-Z0-9_]{0,15}")
_PROJECT_TOKEN_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_RESERVED_KEYS: Final = frozenset({"code", "rule", "path"})
_PATH_SAFE: Final = "/._-~:@+,="
_REDACTED: Final = "redacted"
_FALLBACK_LINE: Final = "error code=internal_error"


def _ok(value: object, pattern: re.Pattern[str]) -> TypeGuard[str]:
    """True only for an exact ``str`` (not a subclass) that fully matches ``pattern``."""
    return type(value) is str and pattern.fullmatch(value) is not None


def _detail_value(value: object) -> Detail:
    """Keep a detail value only if it cannot carry free text; anything else becomes ``redacted``."""
    kind = type(value)
    if kind is bool:
        return cast(bool, value)
    if kind is int:
        return cast(int, value)
    if kind is float:
        real = cast(float, value)
        return real if math.isfinite(real) else _REDACTED
    if _ok(value, _TOKEN_RE):
        return value
    return _REDACTED


def _clean_detail(detail: object) -> dict[str, Detail]:
    """Validate detail keys and values. Bad keys are dropped and counted, so a value can never hide in a key."""
    clean: dict[str, Detail] = {}
    if not isinstance(detail, Mapping):
        return clean
    dropped = 0
    for key, value in cast(Mapping[object, object], detail).items():
        if _ok(key, _KEY_RE) and key not in _RESERVED_KEYS:
            clean[key] = _detail_value(value)
        else:
            dropped += 1
    if dropped:
        clean["redacted_keys"] = dropped
    return clean


def _fspath(value: object) -> str | None:
    """A path object as text, or ``None``. Never raises."""
    try:
        if isinstance(value, str):
            return value
        if isinstance(value, bytes):
            return os.fsdecode(value)
        if isinstance(value, os.PathLike):
            path = cast(object, os.fspath(cast(os.PathLike[str], value)))
            if isinstance(path, bytes):
                return os.fsdecode(path)
            return path if isinstance(path, str) else None
    except Exception:
        return None
    return None


class HarnessError(Exception):
    """The one harness error. Its text is always value-free: ``str()`` and ``repr()`` are `render`.

    ``code`` matches ``[a-z][a-z0-9_]{2,63}`` and is ``<area>_<what>``. ``rule`` is a rule id such as ``R04`` or
    ``R12``. ``paths`` are kept raw (`raw_paths`) and only ever shown relativised. ``detail`` keys match
    ``[a-z][a-z0-9_]{0,31}``; values are numbers, flags or enum-like tokens. Any other string becomes ``redacted``,
    so detail must never be used for names or messages.

    Raise it ``from None`` when wrapping another exception: Python's own traceback printer shows the cause's text.
    Entry points run under `value_free_main`, which prints only `render`.
    """

    code: str
    rule: str | None
    detail: dict[str, Detail]

    def __init__(
        self,
        code: str,
        *,
        rule: str | None = None,
        paths: Iterable[str | os.PathLike[str]] = (),
        detail: Mapping[str, object] | None = None,
    ) -> None:
        safe_code = code if _ok(code, _CODE_RE) else "invalid_error_code"
        super().__init__(safe_code)
        self.code = safe_code
        self.rule = rule if rule is None or _ok(rule, _RULE_RE) else _REDACTED
        raw: list[str] = []
        try:
            for item in paths:
                text = _fspath(item)
                raw.append(text if text is not None else "")
        except Exception:
            raw.append("")
        self._raw_paths: tuple[str, ...] = tuple(raw)
        self.detail = _clean_detail(detail)

    @property
    def raw_paths(self) -> tuple[str, ...]:
        """The paths as given. For programs only (a fix hint, a test); never print them: use `render`."""
        return self._raw_paths

    def __str__(self) -> str:
        return render(self)

    def __repr__(self) -> str:
        return f"HarnessError({render(self)})"

    def __reduce__(self) -> tuple[Callable[..., HarnessError], tuple[object, ...]]:
        return (
            _rebuild,
            (type(self), self.code, self.rule, self._raw_paths, dict(self.detail)),
        )


def _rebuild(
    cls: type[HarnessError],
    code: str,
    rule: str | None,
    paths: tuple[str, ...],
    detail: dict[str, Detail],
) -> HarnessError:
    error = HarnessError.__new__(cls)
    HarnessError.__init__(error, code, rule=rule, paths=paths, detail=detail)
    return error


_ERRNO_SUFFIX: Final[dict[int, str]] = {
    code: suffix
    for code, suffix in (
        (_errno.ENOSPC, "no_space"),
        (getattr(_errno, "EDQUOT", -1), "no_space"),
        (_errno.EACCES, "permission_denied"),
        (_errno.EPERM, "permission_denied"),
        (_errno.EROFS, "permission_denied"),
        (_errno.ENOENT, "not_found"),
        (_errno.ELOOP, "unsafe"),
    )
    if code >= 0
}


def _errno_number(exc: BaseException) -> int | None:
    try:
        number = getattr(exc, "errno", None)
    except Exception:
        return None
    return number if type(number) is int else None


def _errno_name(number: int | None) -> str | None:
    if number is None:
        return None
    try:
        name = _errno.errorcode.get(number, f"E{number}")
    except ValueError:  # over the decimal digit limit
        return _REDACTED
    return name if _ok(name, _TOKEN_RE) else _REDACTED


def _class_name(exc: BaseException) -> str:
    try:
        name = type(exc).__name__
    except Exception:
        return _REDACTED
    return name if _ok(name, _CLASS_RE) else _REDACTED


def os_error(
    area: str,
    exc: BaseException,
    *,
    paths: Iterable[str | os.PathLike[str]] = (),
    rule: str | None = None,
    detail: Mapping[str, object] | None = None,
) -> HarnessError:
    """Map an `OSError` (or any exception) to ``<area>_no_space``, ``_permission_denied``, ``_not_found``,
    ``_unsafe`` or ``_io_error``. Keeps only the errno name and the class name, never ``strerror`` or a filename."""
    safe_area = area if _ok(area, _AREA_RE) else "unknown"
    number = _errno_number(exc)
    errno_name = _errno_name(number)
    suffix = _ERRNO_SUFFIX.get(number, "io_error") if number is not None else "io_error"
    extra: dict[str, object] = {}
    if errno_name is not None:
        extra["errno"] = errno_name
    extra["class"] = _class_name(exc)
    if suffix == "unsafe":
        extra["reason"] = "symlink"
    if detail is not None:
        extra.update(detail)
    return HarnessError(f"{safe_area}_{suffix}", rule=rule, paths=paths, detail=extra)


class KeyStatus(NamedTuple):
    """Why path tokens look the way they do, for ``doctor``. ``state`` is one of ``ok``, ``not_created`` (nothing
    tried yet in this process), ``unreadable``, ``unsafe``, ``create_failed`` or ``paths_unavailable``; ``errno`` is the
    errno name when there is one."""

    state: str
    errno: str | None = None


# The key is cached for the process once loaded. A failure is cached for KEY_RETRY_S, so a permanent failure costs
# one attempt a minute instead of an import and a salt creation on every render. No lock: concurrent first loads agree,
# because the salt is created by an exclusive link and then read back.
KEY_RETRY_S: Final = 60.0
_monotonic: Callable[[], float] = time.monotonic
_key_cache: bytes | None = None
_key_status: KeyStatus = KeyStatus("not_created")
_key_failed_at: float | None = None


def _errno_status(state: str, exc: OSError) -> KeyStatus:
    return KeyStatus(state, _errno_name(_errno_number(exc)))


def _read_salt(path: str) -> tuple[bytes | None, KeyStatus]:
    """Read the salt only if it is a 32-byte regular file, owned by us, mode 0600, not a symlink."""
    flags = (
        os.O_RDONLY
        | os.O_NOFOLLOW
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None, KeyStatus("not_created")
    except OSError as exc:
        return None, _errno_status(
            "unsafe" if exc.errno == _errno.ELOOP else "unreadable", exc
        )
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size != SALT_BYTES
        ):
            return None, KeyStatus("unsafe")
        data = os.read(fd, SALT_BYTES + 1)
    except OSError as exc:
        return None, _errno_status("unreadable", exc)
    finally:
        os.close(fd)
    if len(data) != SALT_BYTES:
        return None, KeyStatus("unreadable")
    return data, KeyStatus("ok")


def _harness_paths() -> HarnessPaths:
    from harness_core import paths  # lazy: paths imports this module

    return paths.resolve()


def _load_key() -> tuple[bytes | None, KeyStatus]:
    try:
        harness = _harness_paths()
        salt = os.fspath(harness.salt_file)
    except Exception:
        return None, KeyStatus("paths_unavailable")
    key, status = _read_salt(salt)
    if status.state != "not_created":
        return key, status
    try:
        from harness_core import files  # lazy: files imports this module

        files.ensure_private_dir(harness.salt_file.parent, base=harness.state)
        files.atomic_write(salt, os.urandom(SALT_BYTES), mode=0o600, replace=False)
    except HarnessError as exc:
        found = exc.detail.get("errno")
        return None, KeyStatus("create_failed", found if type(found) is str else None)
    except Exception:
        return None, KeyStatus("create_failed")
    return _read_salt(salt)


def path_key() -> bytes | None:
    """The per-install HMAC key for path tokens, created lazily as ``<state>/salt`` (32 random bytes, 0600).

    Created with an exclusive link, so concurrent first users agree on one salt. Returns ``None`` (paths then show as
    ``<path:redacted>``) if the salt cannot be read or created; `path_key_status` says why. Never raises."""
    global _key_cache, _key_status, _key_failed_at
    if _key_cache is not None:
        return _key_cache
    try:
        if _key_failed_at is not None and _monotonic() - _key_failed_at < KEY_RETRY_S:
            return None
        key, status = _load_key()
        _key_status = status
        if key is None:
            _key_failed_at = _monotonic()
            return None
        _key_cache = key
        _key_failed_at = None
        return key
    except Exception:
        return None


def path_key_status(*, load: bool = True) -> KeyStatus:
    """The last outcome of loading the path key (loading it first unless ``load=False``). Never raises."""
    if load:
        path_key()
    return _key_status


def _default_roots() -> Roots:
    try:
        return _harness_paths().roots()
    except Exception:
        pass
    try:
        home = os.environ.get("HOME", "")
        if home and os.path.isabs(home):
            return (Root("$HOME", os.path.normpath(home)),)
    except Exception:
        pass
    return ()


def _join(token: str, rel: str) -> str:
    rel_text = quote(rel, safe=_PATH_SAFE)
    if token.startswith("$"):
        return token if not rel_text else f"{token}/{rel_text}"
    return f"{token}:{rel_text}"


def _under(path: str, root: str) -> str | None:
    """The path relative to root, ``""`` for the root itself, or ``None``. Compares whole components."""
    if not root or not os.path.isabs(root):
        return None
    root = os.path.normpath(root)
    if path == root:
        return ""
    prefix = root if root.endswith(os.sep) else root + os.sep
    return path[len(prefix) :] if path.startswith(prefix) else None


def relativise(
    path: str | os.PathLike[str], roots: Roots, *, key: bytes | None = None
) -> str:
    """Show a path relative to the longest matching root: ``id:rel``, ``$NAME/rel``. Under no root, an HMAC token
    ``<path:xxxxxxxx>`` when ``key`` is given, else ``<path:redacted>``. Never raises."""
    try:
        text = _fspath(path)
        if not text:
            return "<path:redacted>"
        absolute = os.path.normpath(
            text if os.path.isabs(text) else os.path.join(os.getcwd(), text)
        )
        candidates = [absolute]
        real = os.path.realpath(absolute)
        if real != absolute:
            candidates.append(real)
        valid: list[Root] = []
        for root in roots:
            token, root_path = cast(tuple[object, object], root)
            if (_ok(token, _DOLLAR_TOKEN_RE) or _ok(token, _PROJECT_TOKEN_RE)) and type(
                root_path
            ) is str:
                valid.append(Root(token, root_path))
        valid.sort(key=lambda root: len(root.path), reverse=True)
        for candidate in candidates:
            for root in valid:
                rel = _under(candidate, root.path)
                if rel is not None:
                    return _join(root.token, rel)
        if key is None:
            return "<path:redacted>"
        digest = hmac.new(
            key, absolute.encode("utf-8", "surrogateescape"), hashlib.sha256
        ).hexdigest()
        return f"<path:{digest[:8]}>"
    except Exception:
        return "<path:redacted>"


def _harness_fields(exc: BaseException, roots: Roots | None) -> list[tuple[str, str]]:
    # Every attribute is re-validated here: they are public and may have been changed after construction.
    code: object = getattr(exc, "code", None)
    fields: list[tuple[str, str]] = [
        ("code", code if _ok(code, _CODE_RE) else "invalid_error_code")
    ]
    rule: object = getattr(exc, "rule", None)
    if rule is not None:
        fields.append(("rule", rule if _ok(rule, _RULE_RE) else _REDACTED))
    raw: object = getattr(exc, "_raw_paths", ())
    if type(raw) is tuple and raw:
        known = roots if roots is not None else _default_roots()
        key = path_key()
        for item in cast(tuple[object, ...], raw):
            fields.append(
                (
                    "path",
                    relativise(item, known, key=key)
                    if type(item) is str
                    else "<path:redacted>",
                )
            )
    for name, value in _clean_detail(getattr(exc, "detail", None)).items():
        fields.append((name, _value_text(value)))
    return fields


def _value_text(value: Detail) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    if type(value) is int:
        try:
            return str(value)
        except ValueError:  # over the int-to-str digit limit
            return _REDACTED
    if type(value) is float:
        return f"{value:.6g}"
    return value if _ok(value, _TOKEN_RE) else _REDACTED


def _fields(exc: BaseException, roots: Roots | None) -> list[tuple[str, str]]:
    kind = type(
        exc
    )  # never `isinstance`: it reads `__class__`, which an exception may override to raise
    if issubclass(kind, HarnessError):
        return _harness_fields(exc, roots)
    if issubclass(kind, KeyboardInterrupt):
        return [("code", "interrupted")]
    fields: list[tuple[str, str]] = [
        ("code", "internal_error"),
        ("class", _class_name(exc)),
    ]
    if issubclass(kind, OSError):
        errno_name = _errno_name(_errno_number(exc))
        if errno_name is not None:
            fields.append(("errno", errno_name))
    if issubclass(kind, BaseExceptionGroup):
        try:
            members: object = getattr(exc, "exceptions", None)
            if type(members) is tuple:
                fields.append(("count", str(len(cast(tuple[object, ...], members)))))
        except Exception:
            pass
    return fields


def render(exc: BaseException, *, roots: Roots | None = None) -> str:
    """One value-free line for any exception: ``error code=<code>[ rule=..][ path=..][ key=value..]``.

    `HarnessError` gives its fields. Any other exception gives ``code=internal_error class=<Class>``, plus
    ``errno=<NAME>`` for an `OSError` and ``count=N`` for an exception group. ``roots`` default to the harness's own
    (`paths.HarnessPaths.roots`); pass project roots to show ``<project>:rel``. Never raises."""
    try:
        return "error " + " ".join(
            f"{name}={value}" for name, value in _fields(exc, roots)
        )
    except BaseException:
        return _FALLBACK_LINE


def to_dict(exc: BaseException, *, roots: Roots | None = None) -> dict[str, object]:
    """The same fields as `render`, as a dict for ``doctor --json``. Paths are a list. Never raises."""
    try:
        result: dict[str, object] = {}
        found_paths: list[str] = []
        for name, value in _fields(exc, roots):
            if name == "path":
                found_paths.append(value)
            else:
                result[name] = value
        if found_paths:
            result["paths"] = found_paths
        return result
    except BaseException:
        return {"code": "internal_error"}


def _write(stream: TextIO | None, line: str) -> None:
    try:
        target = stream if stream is not None else sys.stderr
        target.write(line + "\n")
        target.flush()
    except BaseException:
        pass


def value_free_main(
    main: Callable[[], int | None], *, stream: TextIO | None = None
) -> int:
    """Run an entry point so that only `render` output can reach the terminal.

    Returns ``main()``'s exit status (``None`` is 0). Any exception prints one `render` line to ``stream`` (default
    stderr) and returns 1. Ctrl-C returns 130. A return or SystemExit status outside 0 through 255
    (including a message) gives 1, so a failure can never wrap to success. Never raises."""
    try:
        status: object = main()
    except SystemExit as stop:
        try:
            status = stop.code
        except BaseException:
            return 1
    except KeyboardInterrupt as interrupt:
        _write(stream, render(interrupt))
        return 130
    except BaseException as failure:
        _write(stream, render(failure))
        return 1
    if status is None:
        return 0
    return status if type(status) is int and 0 <= status <= 255 else 1
