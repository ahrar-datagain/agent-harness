"""The usage document: the JSON any usage tool serves or prints for the harness.

```json
{
  "schema": "agent-harness/usage/1",
  "read_at": "2030-01-01T00:00:00Z",
  "accounts": [
    {
      "account": "acct-a@example.invalid",
      "in_use": false,
      "status": "ok",
      "asked": true,
      "cause": null,
      "read_at": "2030-01-01T00:00:00Z",
      "retry_after_s": null,
      "limit_reached": false,
      "windows": [
        {"kind": "weekly", "used_pct": 40.0, "resets_at": "2030-01-08T00:00:00Z", "scope": null}
      ]
    }
  ]
}
```

- `account`: the account as the tool names it; matched to the policy's `account`, ignoring case.
- `in_use`: true for the account the tool has in use, if it knows one. A tool that lists only saved accounts leaves
  the one in use out.
- `status`: `ok`, `no_reading`, `auth_broken` (the sign-in no longer works), `rate_limited`, `unknown_outcome` (a
  refresh whose outcome is not known: never retried blindly), or `in_use_unreadable` (the account in use cannot be
  read now, for example its access token ran out while idle).
- `asked`: for `no_reading`, false when the tool did not ask (nothing cached yet, an expired token it will not
  refresh). Only asked readings count toward "no reading twice".
- `cause`: a short code (`[a-z0-9_]`, at most 64 characters), never a value. Any other text is replaced.
- `read_at`: when this account's reading was taken. Defaults to the document's `read_at`.
- `windows[].kind`: `five_hour`, `weekly` or `other`. `scope` names a model-scoped limit, which is logged and not
  planned on. `used_pct` is 0–100.

A document that does not fit is refused as a whole (`usage_document_shape`), with its shape (schema fields and types
only) kept for the log.
"""

import json
import string
from dataclasses import dataclass, field

from harness_host.accounts._jsonish import arr, num, obj, text
from harness_host.accounts.readings import Status, Window
from harness_host.accounts.sources.t3cache import parse_time, safe_metadata, shape_of

SCHEMA = "agent-harness/usage/1"
KINDS = frozenset({"five_hour", "weekly", "other"})
_CAUSE_CHARS = frozenset(string.ascii_lowercase + string.digits + "_")
# A usage document lists one person's accounts, a dozen or so. This bounds what the parser holds, and a larger
# answer is refused, never cut.
MAX_DOCUMENT_BYTES = 1024 * 1024


@dataclass(frozen=True, slots=True)
class DocAccount:
    identity: str = field(
        repr=False
    )  # the tool's name for the account: memory only, never logged
    in_use: bool
    status: Status
    asked: bool
    cause: str | None
    read_at: float
    retry_after_s: float | None
    limit_reached: bool
    windows: tuple[Window, ...]


@dataclass(frozen=True, slots=True)
class UsageDoc:
    read_at: float
    accounts: tuple[DocAccount, ...]


@dataclass(frozen=True, slots=True)
class DocProblem:
    code: str
    shape: str | None = None


def _shape(data: object) -> DocProblem:
    return DocProblem("usage_document_shape", json.dumps(shape_of(data))[:4000])


def parse_usage_doc(raw: bytes) -> UsageDoc | DocProblem:
    if len(raw) > MAX_DOCUMENT_BYTES:
        return DocProblem("usage_document_too_large")
    try:
        data: object = json.loads(raw)
    except ValueError:
        return DocProblem("usage_document_not_json")
    o = obj(data)
    if o is None or o.get("schema") != SCHEMA:
        return _shape(data)
    read_at = parse_time(o.get("read_at"))
    items = arr(o.get("accounts"))
    if read_at is None or items is None:
        return _shape(data)
    accounts: list[DocAccount] = []
    for item in items:
        a = obj(item)
        identity = text(a.get("account")) if a is not None else None
        status_text = text(a.get("status")) if a is not None else None
        if a is None or not identity or status_text is None:
            return _shape(data)
        try:
            status = Status(status_text)
        except ValueError:
            return _shape(data)
        windows: list[Window] = []
        for w_raw in arr(a.get("windows")) or []:
            w = obj(w_raw)
            kind = text(w.get("kind")) if w is not None else None
            used = num(w.get("used_pct")) if w is not None else None
            if w is None or kind not in KINDS or used is None or not 0 <= used <= 100:
                return _shape(data)
            scope = w.get("scope")
            if scope is not None and not isinstance(scope, str):
                return _shape(data)
            windows.append(
                Window(
                    str(kind),
                    used,
                    parse_time(w.get("resets_at")),
                    safe_metadata(scope),
                )
            )
        cause = text(a.get("cause"))
        if cause is not None and not (
            0 < len(cause) <= 64 and set(cause) <= _CAUSE_CHARS
        ):
            cause = "unspecified"
        retry = num(a.get("retry_after_s"))
        accounts.append(
            DocAccount(
                identity.strip().casefold(),
                a.get("in_use") is True,
                status,
                a.get("asked") is not False,
                safe_metadata(cause),
                parse_time(a.get("read_at")) or read_at,
                retry if retry is not None and retry >= 0 else None,
                a.get("limit_reached") is True,
                tuple(windows),
            )
        )
    return UsageDoc(read_at, tuple(accounts))
