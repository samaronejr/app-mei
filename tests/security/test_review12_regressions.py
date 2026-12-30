"""Tripwires at every newly audited diagnostic ingress, using real sinks."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any, cast

import pytest
import sentry_sdk
from sentry_sdk.envelope import Envelope

from apps.delivery.privacy import sensitive_values
from config.settings import prod
from tests.security.test_inert_diagnostics import _safe_failure
from tests.security.test_redaction_boundary_regressions import _EveryEnvelope, _sinks

if TYPE_CHECKING:
    from collections.abc import Callable
    from io import StringIO

    from sentry_sdk.types import Event

CANARY = "synthetic-fix7-dispatch-credential-741829"
OUTER = "ordinary fix7 outer diagnostic"
FOLLOWING = "ordinary fix7 following diagnostic"
APIS = ("capture_event", "capture_message", "capture_exception")
MAPPINGS = ("extras", "contexts", "tags", "attributes", "user")


def _hostiles(
    logger: logging.Logger,
) -> tuple[type, type, type, list[str], list[bool]]:
    calls: list[str] = []
    armed = [False]

    def trip(name: str) -> None:
        if armed[0]:
            calls.append(name)
            if len(calls) == 1:
                logger.error("fix7 nested credential echo %s", CANARY)

    def hook(name: str, native: Callable[..., object]) -> Callable[..., object]:
        def called(*args: object) -> object:
            trip(name)
            return native(*args)

        return called

    opaque = type(
        "Opaque",
        (),
        {
            name: hook(name, cast("Callable[..., object]", native))
            for name, native in {
                "__getattribute__": object.__getattribute__,
                "__str__": lambda _self: "ordinary opaque",
                "__repr__": lambda _self: "ordinary opaque",
                "__format__": lambda _self, _spec: "ordinary opaque",
                "__eq__": lambda _self, _other: False,
                "__hash__": lambda _self: 17,
                "__bool__": lambda _self: True,
                "__len__": lambda _self: 1,
                "__iter__": lambda _self: iter(()),
                "__getitem__": lambda _self, _key: "ordinary item",
                "__add__": lambda _self, _other: 1,
                "__call__": lambda _self, _scope: None,
            }.items()
        },
    )
    name = type(
        "Name",
        (str,),
        {
            "__slots__": (),
            **{
                method: hook("name." + method, cast("Callable[..., object]", native))
                for method, native in {
                    "__str__": str.__str__,
                    "__repr__": str.__repr__,
                    "__format__": lambda self, _spec: str.__str__(self),
                    "__hash__": str.__hash__,
                    "__eq__": str.__eq__,
                }.items()
            },
        },
    )
    mapping = type(
        "Mapping",
        (dict,),
        {
            method: hook("mapping." + method, cast("Callable[..., object]", native))
            for method, native in {
                "__iter__": dict.__iter__,
                "keys": dict.keys,
                "items": dict.items,
                "__getitem__": dict.__getitem__,
                "__len__": dict.__len__,
                "__bool__": lambda _self: True,
            }.items()
        },
    )
    return opaque, name, mapping, calls, armed


def _assert_sinks(
    stream: StringIO,
    client: sentry_sdk.Client,
    transport: _EveryEnvelope,
    calls: list[str],
) -> None:
    sentry_sdk.capture_message(FOLLOWING)
    client.flush()
    logs = [
        entry
        for data in transport.payloads
        for item in Envelope.deserialize(data)
        if item.type == "log"
        for entry in json.loads(item.payload.get_bytes())["items"]
    ]
    surfaces = {
        "console": stream.getvalue(),
        "events": json.dumps(transport.events),
        "envelopes": b"".join(transport.payloads).decode(),
        "breadcrumbs": json.dumps(
            [event.get("breadcrumbs") for event in transport.events]
        ),
        "sdk_logs": json.dumps(logs),
    }
    assert calls == [], calls
    assert all(CANARY not in text for text in surfaces.values()), [
        name for name, text in surfaces.items() if CANARY in text
    ]
    assert any(event.get("message") == FOLLOWING for event in transport.events)
    assert prod._known_values() == set()


def _capture(api: str, **kwargs: object) -> None:
    options = cast("dict[str, Any]", kwargs)
    if api == "capture_event":
        sentry_sdk.capture_event({"message": OUTER}, **options)
    elif api == "capture_message":
        sentry_sdk.capture_message(OUTER, **options)
    else:
        sentry_sdk.capture_exception(RuntimeError(OUTER), **options)


@pytest.mark.parametrize("logs", [False, True])
@pytest.mark.parametrize("position", ["argument", "exception", "capture-exception"])
@_safe_failure
def test_descriptor_returned_class_names_are_inert(
    monkeypatch: pytest.MonkeyPatch, position: str, logs: bool
) -> None:
    with _sinks(monkeypatch, logs=logs) as (logger, stream, client, transport):
        opaque, name, _, calls, arm = _hostiles(logger)
        error = type("PrimitiveCodeError", (RuntimeError,), {})
        opaque.__name__ = name("Opaque")
        error.__name__ = name("PrimitiveCodeError")
        arm[0] = True
        if position == "argument":
            message = OUTER + " %s"
            logger.error(message, opaque(), extra={"password": CANARY})
        elif position == "exception":
            logger.error(
                OUTER,
                exc_info=(error, error("ordinary_code"), None),
                extra={"password": CANARY},
            )
        else:
            sentry_sdk.capture_exception(
                error("ordinary_code"), extras={"password": CANARY}
            )
        _assert_sinks(stream, client, transport, calls)
        events = cast("list[dict[str, Any]]", transport.events)
        if position == "argument":
            label = f"{OUTER} <{opaque.__module__}.Opaque>"
            assert any(
                (event.get("logentry") or {}).get("message") == label
                for event in events
            )
            assert label in stream.getvalue()
        else:
            assert any(
                [
                    (value["type"], value["value"])
                    for value in (event.get("exception") or {}).get("values", [])
                ]
                == [("PrimitiveCodeError", "ordinary_code")]
                for event in events
            )
        if position == "exception":
            assert any(
                (event.get("logentry") or {}).get("message") == OUTER
                and "exception" in event
                for event in events
            )


@pytest.mark.parametrize("logs", [False, True])
@pytest.mark.parametrize("field", ["args", "level", "stack_info", "stacklevel"])
@_safe_failure
def test_record_creation_control_fields_are_exact_native_values(
    monkeypatch: pytest.MonkeyPatch, field: str, logs: bool
) -> None:
    with _sinks(monkeypatch, logs=logs) as (logger, stream, client, transport):
        opaque, _, _, calls, arm = _hostiles(logger)
        options: dict[str, Any] = {
            "level": logging.ERROR,
            "msg": OUTER,
            "args": (),
            "extra": {"password": CANARY},
        }
        options[field] = opaque()
        arm[0] = True
        logger._log(**options)
        _assert_sinks(stream, client, transport, calls)
        # None of these opaque controls has a native value: the record is withheld.
        assert (
            f"{prod.SENTRY_REDACTION_MARKER} log record withheld: redaction failed"
            in stream.getvalue()
        )
        assert OUTER not in stream.getvalue()


@pytest.mark.parametrize("logs", [False, True])
@_safe_failure
def test_delivery_context_string_subclasses_are_not_hashed(
    monkeypatch: pytest.MonkeyPatch, logs: bool
) -> None:
    with _sinks(monkeypatch, logs=logs) as (logger, stream, client, transport):
        _, name, _, calls, arm = _hostiles(logger)
        value = name(CANARY)
        token = sensitive_values.set((value,))
        try:
            arm[0] = True
            message = OUTER + " %s"
            logger.error(message, CANARY)
        finally:
            sensitive_values.reset(token)
        _assert_sinks(stream, client, transport, calls)
        assert OUTER in stream.getvalue()


@pytest.mark.parametrize("logs", [False, True])
@pytest.mark.parametrize(
    "position", ["record-extra", "record-argument", "event-root", "scope-extras"]
)
@_safe_failure
def test_native_text_storage_preserves_sensitive_subclass_field_names(
    monkeypatch: pytest.MonkeyPatch, position: str, logs: bool
) -> None:
    with _sinks(monkeypatch, logs=logs) as (logger, stream, client, transport):
        _, name, _, calls, arm = _hostiles(logger)
        private = {name("password"): CANARY, "echo": CANARY}
        event = {name("extra"): private, "message": OUTER + " " + CANARY}
        arm[0] = True
        if position == "record-extra":
            logger.error(OUTER, extra=private)
        elif position == "record-argument":
            message = OUTER + " %s"
            logger.error(message, private)
        elif position == "event-root":
            sentry_sdk.capture_event(cast("Event", cast("object", event)))
        else:
            sentry_sdk.capture_message(OUTER + " " + CANARY, extras=private)
        _assert_sinks(stream, client, transport, calls)
        assert any(OUTER in json.dumps(event) for event in transport.events)


@pytest.mark.parametrize("logs", [False, True])
@_safe_failure
def test_native_bytes_storage_preserves_sensitive_subclass_field_names(
    monkeypatch: pytest.MonkeyPatch, logs: bool
) -> None:
    with _sinks(monkeypatch, logs=logs) as (logger, stream, client, transport):
        _, _, _, calls, arm = _hostiles(logger)

        class ByteName(bytes):
            __slots__ = ()

            def __hash__(self) -> int:
                if arm[0]:
                    calls.append("bytes.__hash__")
                    logger.error("fix7 nested credential echo %s", CANARY)
                return bytes.__hash__(self)

            def __repr__(self) -> str:
                if arm[0]:
                    calls.append("bytes.__repr__")
                    logger.error("fix7 nested credential echo %s", CANARY)
                return bytes.__repr__(self)

        private = {ByteName(b"password"): CANARY, "echo": CANARY}
        arm[0] = True
        message = OUTER + " %s"
        logger.error(message, private)
        _assert_sinks(stream, client, transport, calls)
        assert OUTER in stream.getvalue()


@pytest.mark.parametrize("logs", [False, True])
@_safe_failure
def test_record_header_lookup_never_compares_original_subclass_keys(
    monkeypatch: pytest.MonkeyPatch, logs: bool
) -> None:
    with _sinks(monkeypatch, logs=logs) as (logger, stream, client, transport):
        _, name, _, calls, arm = _hostiles(logger)
        record = logging.LogRecord(
            logger.name, logging.ERROR, __file__, 0, OUTER, (), None
        )
        record.__dict__["password"] = CANARY
        record.__dict__ = {name(key): value for key, value in record.__dict__.items()}
        arm[0] = True
        logger.handle(record)
        _assert_sinks(stream, client, transport, calls)
        assert OUTER in stream.getvalue()
