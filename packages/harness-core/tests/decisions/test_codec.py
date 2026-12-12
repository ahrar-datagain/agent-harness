"""Frozen answers from the original codec, including the complete publication corpus."""

import hashlib
import json
from collections.abc import Iterator
from dataclasses import replace
from typing import Any, cast
from unittest.mock import patch

from harness_core import decisions as d
from harness_core.decisions import model
from harness_core.errors import HarnessError
from harness_core.publication import CONFORMANCE_CASES, PublicationStamp

from .test_store import checkpoint, claim, event, observation


def variants(data: Any) -> Iterator[Any]:
    choices: tuple[Any, ...] = (None, False, -1, 1.0, "", [], {}, "0" * 64)
    for mutation in choices:
        if type(data) is not type(mutation) or data != mutation:
            yield mutation
    if isinstance(data, dict):
        obj = cast(dict[str, Any], data)
        yield {**obj, "extra": 1}
        for name, value in obj.items():
            yield {k: v for k, v in obj.items() if k != name}
            for item in variants(value):
                yield {**obj, name: item}
    if isinstance(data, list):
        items = cast(list[Any], data)
        for i, value in enumerate(items):
            for item in variants(value):
                yield items[:i] + [item] + items[i + 1 :]


def corpus() -> Iterator[str]:
    root = event()
    v = d.VersionRef(root.ref, 1, root.event_id, 1)
    for value in (
        root,
        event("check", body=checkpoint(v)),
        event("observe", body=observation(v)),
        event("claim", body=claim(v, v)),
        replace(root, body=model.Withdrawal("revoked")),
    ):
        raw = d.encode(value)
        yield raw
        yield raw + " "
        yield '{"schema":null,' + raw[1:]
        yield raw[:-1]
        yield raw.replace('"sequence":1', '"sequence":true')
        yield raw.replace('"sequence":1', '"sequence":999999999999999999999999')
        for variant in variants(json.loads(raw)):
            yield model.canonical(variant)
    for _, wire, _ in CONFORMANCE_CASES:
        item = event("publication", body=observation(v)).to_dict()
        body = cast(dict[str, object], item["body"])
        body.update(subject="publication", publication=wire)
        item["event_id"] = wire.get("event_id")
        yield model.canonical({"schema": model.SCHEMA, **item})


def test_wire_answers_are_frozen() -> None:
    # Each input and its exact canonical output (or refusal code) feeds this
    # digest in sequence. A newly accepted input also changes the answer.
    result = hashlib.sha256()
    accepted = refused = 0
    for raw in corpus():
        try:
            actual = d.decode(raw, stamp_codec=PublicationStamp)
        except HarnessError as exc:
            answer = exc.code
            refused += 1
        else:
            assert type(actual) is d.Event and d.encode(actual) == raw
            answer = repr(actual)
            accepted += 1
        result.update(model.canonical([raw, answer]).encode())
    assert (accepted, refused) == (87, 1983)
    assert (
        result.hexdigest()
        == "dc8eb40ceacf5be73668be9ed42dda8a9d908cc5a72eb789c6e116ef99f6154b"
    )


def test_plain_records_never_probe_the_publication_protocol() -> None:
    # Count protocol probes without timing the test runner.
    raw = d.encode(event())
    original = isinstance
    count = 0

    def spy(value: object, hint: Any) -> bool:
        nonlocal count
        if hint is model.PublicationLike:
            count += 1
        return original(value, hint)

    with patch.object(model, "isinstance", spy, create=True):
        assert d.encode(d.decode(raw)) == raw
    assert count == 0
