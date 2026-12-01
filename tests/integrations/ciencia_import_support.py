"""Shared seams for the 22-05 ii(b) private XML import witnesses.

Every request is a real multipart POST to the import form. A seam wraps a function the
route already calls, so a competing change commits at an exact point; nothing sleeps.
`Observed` records every storage save, scan and provider send while a request runs.
"""

from __future__ import annotations

import importlib
import importlib.util
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile

from apps.audit.models import Event
from apps.core.tenancy import tenant_context
from apps.cycles.evidence import DocumentIntake, ExtractedField
from apps.cycles.scanning import FakeScanner
from apps.integrations.call_models import ProviderCall
from apps.integrations.transport import ProviderTransport
from apps.obligations.models import (
    Document,
    FiscalAuthorizationHold,
    FiscalDocument,
    FiscalRevision,
    RevisionArtifact,
)
from tests.integrations.capture_fixtures import key

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from types import ModuleType

    from django.test.client import _MonkeyPatchedWSGIResponse

    from apps.accounts.models import User
    from tests.integrations.ciencia_fixtures import CienciaWorld

ROUTE = "apps.integrations.ciencia_import"
NOTHING_REGISTERED = " Nenhum registro fiscal foi criado."
NOTHING_STORED = " Nenhum arquivo foi guardado."


def route() -> ModuleType:
    """The import route, or an assertion naming what is missing."""
    assert importlib.util.find_spec(ROUTE) is not None, "the private XML import route"
    return importlib.import_module(ROUTE)


def path(world: CienciaWorld, index: int = 1) -> str:
    return f"/ciclos/{world.capture.setup.cycle.pk}/ciencia/{key(index)}/importar-xml/"


@dataclass
class Observed:
    """What one request asked of storage, the scanner and every provider."""

    scanner: FakeScanner
    saves: list[str] = field(default_factory=list)
    sends: list[str] = field(default_factory=list)

    @property
    def scans(self) -> list[int]:
        """The byte counts the test scanner read (the fake records each scan)."""
        return self.scanner.scanned


_OBSERVING: list[Observed] = []


@contextmanager
def observed(*, down: bool = False) -> Iterator[Observed]:
    """Record storage saves, scans and provider sends; a send also fails loudly."""
    seen = Observed(FakeScanner(down=down))
    real_save = default_storage.save

    def save(name: str, content: Any, **kwargs: Any) -> str:  # noqa: ANN401
        seen.saves.append(name)
        return real_save(name, content, **kwargs)

    def send(_transport: object, operation: str, _request: object) -> None:
        seen.sends.append(operation)
        msg = f"provider transport used by the XML import: {operation}"
        raise AssertionError(msg)

    with (
        patch.object(default_storage, "save", save),
        patch.object(ProviderTransport, "send", send),
        patch(
            "apps.obligations.fiscal_ingest.scanner_from_settings",
            return_value=seen.scanner,
        ),
    ):
        _OBSERVING.append(seen)
        try:
            yield seen
        finally:
            _OBSERVING.pop()


def quarantined(seen: Observed) -> list[str]:
    """The originals a request saved into quarantine (a clean scan then promotes)."""
    return [name for name in seen.saves if name.startswith("quarantine/")]


def post(  # noqa: PLR0913 - the multipart shapes each witness varies
    world: CienciaWorld,
    body: bytes | None = None,
    *,
    name: str = "nota.xml",
    data: dict[str, Any] | None = None,
    files: list[SimpleUploadedFile] | None = None,
    user: User | None = None,
    index: int = 1,
) -> _MonkeyPatchedWSGIResponse:
    """POST the real form as the assigned staff accountant (or `user`)."""
    route()
    graph = world.capture.setup.graph
    browser = world.capture.setup.firm(user or graph.staff)
    browser.raise_request_exception = False
    payload: dict[str, Any] = dict(data or {})
    if files is not None:
        payload["xml"] = files
    elif body is not None:
        payload["xml"] = SimpleUploadedFile(name, body, content_type="application/xml")
    if _OBSERVING:
        return browser.post(path(world, index), payload)
    with patch(
        "apps.obligations.fiscal_ingest.scanner_from_settings",
        return_value=FakeScanner(),
    ):
        return browser.post(path(world, index), payload)


def after_scan(monkeypatch: Any, between: Callable[[Any], object]) -> None:  # noqa: ANN401
    """Commit `between(prepared)` after the real scan, before the locked decision."""
    module = route()
    real = module.prepare_fiscal_document

    def scan_then_compete(*args: object, **kwargs: object) -> object:
        prepared = real(*args, **kwargs)
        between(prepared)
        return prepared

    monkeypatch.setattr(module, "prepare_fiscal_document", scan_then_compete)


def journal(world: CienciaWorld) -> list[str]:
    """Every provider call of this client, of any operation."""
    with tenant_context(world.tenant_id):
        return list(
            ProviderCall.objects.filter(
                client_id=world.capture.link.client_id
            ).values_list("operation", flat=True)
        )


def delta(world: CienciaWorld) -> dict[str, Any]:
    """Every row kind an import can write, plus each identity's head and version."""
    with tenant_context(world.tenant_id):
        return {
            "documents": Document.objects.count(),
            "intakes": sorted(
                DocumentIntake.objects.values_list("document_id", "state", "version")
            ),
            "fields": ExtractedField.objects.count(),
            "revisions": FiscalRevision.objects.count(),
            "artifacts": RevisionArtifact.objects.count(),
            "holds": FiscalAuthorizationHold.objects.count(),
            "heads": sorted(
                FiscalDocument.objects.values_list(
                    "pk", "current_revision_id", "version"
                )
            ),
            "events": Event.objects.filter(action__startswith="fiscal.").count(),
        }
